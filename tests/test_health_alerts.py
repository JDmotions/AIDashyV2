"""Tests for health.py (H3 rules), alerts.py (H4 transitions/delivery) and the alert keys of
server.import_config.

health.py and alerts.py are loaded by path, like server.py does. The health store seam is replaced
by the in-memory fallback in every test (or by a fake store where the window cut is tested), so no
DB is opened. import_config runs against the temp config of test_server_misc (tests/_artifacts/),
never against the production config.json.
"""
import importlib.util as ilu
import json
import os
import threading
import time
import unittest
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name):
    spec = ilu.spec_from_file_location(f"cdp_{name}", os.path.join(REPO, f"{name}.py"))
    mod = ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


health = _load("health")
alerts = _load("alerts")

T0 = 1_700_000_000.0


def node(online=True, gpus=None, in_flight=0, tok_s=5.0, nid="n1"):
    return {"id": nid, "host": "h", "port": 1, "online": online, "in_flight": in_flight,
            "live_tok_s": tok_s, "cpu": 10, "gpus": gpus if gpus is not None else [{"util": 50, "temp": 60, "power": 200}],
            "history": {"cpu": [10]}, "error": None if online else "timeout"}


def snap(*nodes):
    return {"nodes": list(nodes)}


class HealthBase(unittest.TestCase):
    def setUp(self):
        self._seam = health._store_rollup
        health._store_rollup = lambda node_id, window_s: (None, "fallback")
        with health._WIN_LOCK:
            health._WINDOW.clear()

    def tearDown(self):
        health._store_rollup = self._seam

    def run_polls(self, states, step=2.0, start=T0, **kw):
        """Evaluate one snapshot per entry (True = online, False = offline); returns the last result."""
        out = None
        for i, on in enumerate(states):
            out = health.evaluate(snap(node(online=on, **kw)), now=start + i * step)
        return out


class HealthOfflineTests(HealthBase):
    def test_single_failed_poll_does_not_flip_to_offline(self):
        r = self.run_polls([True] * 10 + [False])
        self.assertEqual(r["nodes"]["n1"]["state"], "ok")

    def test_failed_polls_below_min_span_keep_previous_state(self):
        r = self.run_polls([True] * 10 + [False] * 3)          # 2 samples apart = 4 s < MIN_SPAN
        self.assertEqual(r["nodes"]["n1"]["state"], "ok")

    def test_confirmed_offline_run_is_offline(self):
        r = self.run_polls([True] * 10 + [False] * 7)          # 6 steps = 12 s >= MIN_SPAN
        self.assertEqual(r["nodes"]["n1"]["state"], "offline")
        self.assertEqual(r["nodes"]["n1"]["reason"]["key"], "health.reason_offline")
        self.assertEqual(r["nodes"]["n1"]["reason"]["params"]["error"], "timeout")

    def test_offline_from_the_start_has_no_verdict_until_confirmed(self):
        r = self.run_polls([False])
        self.assertNotIn("n1", r["nodes"])
        r = self.run_polls([False] * 7)
        self.assertEqual(r["nodes"]["n1"]["state"], "offline")


class HealthWindowTests(HealthBase):
    def test_fallback_window_is_cut_to_window_s(self):
        # 300 samples 2 s apart = 600 s of history; only WINDOW_S of it may be judged.
        for i in range(300):
            health._remember_sample("n1", {"ts": T0 + i * 2, "online": True})
        now = T0 + 299 * 2
        samples, level = health._window("n1", health.WINDOW_S, now)
        self.assertEqual(level, "raw")
        self.assertTrue(samples)
        self.assertGreaterEqual(min(s["ts"] for s in samples), now - health.WINDOW_S)
        self.assertLessEqual(len(samples), health.WINDOW_S // 2 + 1)

    def test_store_points_are_cut_to_the_same_window(self):
        pts = [{"ts": T0 + i * 2, "online": True} for i in range(300)]
        health._store_rollup = lambda node_id, window_s: (list(pts), "raw")
        now = T0 + 299 * 2
        a, _ = health._window("n1", health.WINDOW_S, now)
        health._store_rollup = lambda node_id, window_s: (None, "fallback")
        for p in pts:
            health._remember_sample("n1", dict(p))
        b, _ = health._window("n1", health.WINDOW_S, now)
        self.assertEqual([s["ts"] for s in a], [s["ts"] for s in b])

    def test_in_memory_window_drops_old_samples(self):
        for i in range(400):
            health._remember_sample("n1", {"ts": T0 + i * 2, "online": True})
        with health._WIN_LOCK:
            w = health._WINDOW["n1"]
            self.assertGreaterEqual(w[0]["ts"], w[-1]["ts"] - 2 * health.WINDOW_S)


class HealthDegradedTests(HealthBase):
    def test_second_gpu_out_of_range_is_degraded(self):
        gpus = [{"util": 50, "temp": 60, "power": 200}, {"util": 50, "temp": 400, "power": 200}]
        self.assertEqual(health.gpu_bad_n({"gpus": gpus}), 1)
        r = self.run_polls([True] * 8, gpus=gpus)
        self.assertEqual(r["nodes"]["n1"]["state"], "degraded")
        self.assertEqual(r["nodes"]["n1"]["reason"]["params"]["key"], "gpu")

    def test_non_finite_gpu_value_counts(self):
        self.assertEqual(health.gpu_bad_n({"gpus": [{"util": float("nan")}, {"util": 10}]}), 1)

    def test_single_bad_sample_is_not_degraded(self):
        good = [{"util": 50, "temp": 60, "power": 200}]
        bad = [{"util": 50, "temp": 60, "power": 200}, {"util": 500}]
        for i in range(8):
            health.evaluate(snap(node(gpus=good)), now=T0 + i * 2)
        r = health.evaluate(snap(node(gpus=bad)), now=T0 + 16)
        self.assertEqual(r["nodes"]["n1"]["state"], "ok")

    def test_stuck(self):
        r = self.run_polls([True] * 40, in_flight=1, tok_s=0)  # 78 s, rate zero, request in flight
        self.assertEqual(r["nodes"]["n1"]["state"], "stuck")


def hsnap(state, nid="n1", kind="nodes"):
    return {"health": {kind: {nid: {"state": state, "reason": {"key": "k", "params": {}}}}}}


class AlertTests(unittest.TestCase):
    CFG = {"alert_debounce_s": 120}      # dwell = 30 s

    def setUp(self):
        alerts.reset()
        self.logs = []

    def proc(self, state, t, cfg=None, wait=True, **kw):
        return alerts.process(hsnap(state, **kw), cfg or self.CFG, now=T0 + t, wait=wait,
                              log=self.logs.append, msg=lambda k, **p: f"{k}|{p['kind']}|{p['id']}|{p['state']}")

    def test_first_observation_never_alerts(self):
        self.assertEqual(self.proc("offline", 0), [])
        self.assertEqual(self.proc("offline", 100), [])       # stays offline: still the baseline episode
        self.assertEqual(self.logs, [])

    def test_transition_alerts_once_after_dwell(self):
        self.proc("ok", 0)
        self.assertEqual(self.proc("offline", 10), [])        # entered, dwell not reached
        self.assertEqual(self.proc("offline", 20), [])
        fired = self.proc("offline", 41)                      # 31 s >= dwell 30 s
        self.assertEqual(len(fired), 1)
        self.assertEqual(self.proc("offline", 60), [])        # same episode
        self.assertEqual(len(self.logs), 1)

    def test_two_poll_flap_is_silent(self):
        self.proc("ok", 0)
        self.proc("offline", 10)
        self.proc("ok", 12)
        self.assertEqual(self.proc("ok", 60), [])
        self.assertEqual(self.logs, [])

    def test_debounce_delays_the_second_episode(self):
        self.proc("ok", 0)
        self.proc("offline", 10)
        self.assertEqual(len(self.proc("offline", 41)), 1)
        self.proc("ok", 50)
        self.proc("offline", 60)
        self.assertEqual(self.proc("offline", 100), [])       # 59 s after the last alert < 120
        self.assertEqual(len(self.proc("offline", 170)), 1)   # window passed, the episode alerts

    def test_no_hook_is_logged_as_success_with_filled_placeholders(self):
        self.proc("ok", 0)
        self.proc("stuck", 10)
        fired = self.proc("stuck", 45)
        self.assertEqual(fired[0]["delivery"], "logged")
        self.assertEqual(self.logs, ["health.alert_logged|node|n1|stuck"])

    def test_failing_command_is_a_failure(self):
        cfg = dict(self.CFG, alert_command="/bin/false")
        self.proc("ok", 0, cfg)
        self.proc("offline", 10, cfg)
        fired = self.proc("offline", 45, cfg)
        self.assertIs(fired[0]["command"], False)
        self.assertEqual(self.logs, ["health.alert_failed|node|n1|offline"])

    def test_working_command_is_sent(self):
        cfg = dict(self.CFG, alert_command="/bin/true")
        self.proc("ok", 0, cfg)
        self.proc("offline", 10, cfg)
        self.assertIs(self.proc("offline", 45, cfg)[0]["command"], True)
        self.assertEqual(self.logs, ["health.alert_sent|node|n1|offline"])

    def test_threaded_delivery_never_mutates_the_returned_dict(self):
        """The returned alert is serialised by the request thread while delivery runs: the
        delivery thread must work on a copy, so the response dict keeps its key set."""
        cfg = dict(self.CFG, alert_command="/bin/true")
        done = threading.Event()
        self.logs = []
        log = lambda m: (self.logs.append(m), done.set())
        all_fired = []
        for i in range(40):
            nid = f"n{i}"
            alerts.process(hsnap("ok", nid), cfg, now=T0, log=log)
            alerts.process(hsnap("offline", nid), cfg, now=T0 + 10, log=log)
            fired = alerts.process(hsnap("offline", nid), cfg, now=T0 + 45, log=log)
            keys = [set(a) for a in fired]
            for _ in range(200):                                # serialise while threads deliver
                json.dumps({"alerts": fired})
            all_fired.append((fired, keys))
        deadline = time.time() + 10
        while len(self.logs) < 40 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.logs), 40)
        for fired, keys in all_fired:
            self.assertEqual([set(a) for a in fired], keys)
            self.assertIsNone(fired[0]["command"])              # pending in the response, not mutated

    def test_state_is_pruned(self):
        self.proc("ok", 0)
        self.proc("ok", alerts.STALE_S + 10, nid="other")
        with alerts._LOCK:
            self.assertNotIn(("node", "n1"), alerts._PREV)
            self.assertIn(("node", "other"), alerts._PREV)

    def test_miner_kind(self):
        self.proc("ok", 0, kind="miners")
        self.proc("stuck", 10, kind="miners")
        self.assertEqual(self.proc("stuck", 45, kind="miners")[0]["kind"], "miner")


class ImportConfigAlertKeysTests(unittest.TestCase):
    """import_config writes CFG_PATH; test_server_misc points it at tests/_artifacts/config.json."""

    @classmethod
    def setUpClass(cls):
        from tests.test_server_misc import server
        cls.server = server
        assert Path(server.CFG_PATH).resolve() != Path(REPO, "config.json").resolve(), "production config"

    def setUp(self):
        self.saved_cfg = dict(self.server.CFG)
        self.saved_file = Path(self.server.CFG_PATH).read_text()

    def tearDown(self):
        self.server.CFG.clear()
        self.server.CFG.update(self.saved_cfg)
        Path(self.server.CFG_PATH).write_text(self.saved_file)
        bak = Path(str(self.server.CFG_PATH) + ".bak")
        if bak.exists():
            bak.unlink()

    def export(self, **kw):
        return {"machines": [{"host": "127.0.0.1", "name": "local"}], "scan_ports": "8080-8081",
                "engines": {}, "timeout_s": 4.0, "poll_s": 2.0, "rediscover_s": 30,
                "allowed_hosts": [], **kw}

    def test_empty_debounce_falls_back_to_default(self):
        ok, msgs, _ = self.server.import_config(
            self.export(alert_debounce_s="", alert_webhook_url="", alert_command=""), True)
        self.assertTrue(ok, msgs)
        self.assertEqual(self.server.CFG["alert_debounce_s"], alerts.DEFAULT_DEBOUNCE)

    def test_missing_alert_keys_are_importable(self):
        self.server.CFG.pop("alert_webhook_url", None)
        self.server.CFG.pop("alert_command", None)
        self.server.CFG.pop("alert_debounce_s", None)
        ok, msgs, _ = self.server.import_config(self.export(), True)
        self.assertTrue(ok, msgs)
        self.assertEqual(self.server.CFG["alert_webhook_url"], "")

    def test_invalid_debounce_is_rejected(self):
        ok, msgs, _ = self.server.import_config(self.export(alert_debounce_s="abc"), True)
        self.assertFalse(ok)
        self.assertIn("srv.alert_debounce_invalid", [m[0] for m in msgs])


if __name__ == "__main__":
    unittest.main()
