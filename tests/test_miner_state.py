"""Tests for the miner reading path: the process state must come from the configured process name,
and `running` must not be decided by a single status answer.

health._miner_state is called directly here (the rule under test), server.miner_share_delta is tested as
a function. The anti-flapping memory of health.MINER_STATE is cleared in setUp so each test starts from a
baseline - the first observation never alerts, which is itself asserted. No production config is read: the
miner config here is a dict literal with RFC 5737 addresses (192.0.2.x), and nothing is executed.
"""
import unittest

import health


T0 = 1_700_000_000.0
CFG_MINER = {"unit": "pearl-miner.service"}


class MinerStateTests(unittest.TestCase):
    def setUp(self):
        health.MINER_STATE.clear()

    def tearDown(self):
        health.MINER_STATE.clear()

    def _verdict(self, st, now=T0):
        return health._miner_state("192.0.2.76", st, CFG_MINER, now)

    def test_first_observation_is_a_baseline_not_an_event(self):
        # a miner that is not mining on the very first poll must not alert yet
        self.assertEqual(self._verdict({"available": True, "running": False}), (None, None))

    def test_second_observation_after_min_span_alerts(self):
        self._verdict({"available": True, "running": False}, T0)
        state, reason = self._verdict({"available": True, "running": False}, T0 + health.MIN_SPAN)
        self.assertEqual(state, "stuck")
        self.assertEqual(reason[0], "miner.stuck")

    def test_flap_between_two_polls_stays_silent(self):
        self._verdict({"available": True, "running": False}, T0)
        # a single poll claiming mining resets the run: no verdict on the flip
        # mining itself is not a flapping state: it needs no span, so this poll says ok and clears the run
        self.assertEqual(self._verdict({"available": True, "running": True, "shares_delta": 1}, T0 + 3),
                         ("ok", ("health.ok", {})))
        # back to not mining: still a fresh baseline, span starts at 0
        self.assertEqual(self._verdict({"available": True, "running": False}, T0 + 6), (None, None))

    def test_answers_but_produces_nothing_is_not_ok(self):
        """The old reading took running from the status answer alone. A frozen process still answers its
        HTTP endpoint, so this is the case that hid a gate pause on .76."""
        st = {"available": True, "running": True, "shares_delta": 0, "gpus": [{"util": 0}],
              "share_age_s": health.SHARE_GRACE_S + 1}
        self.assertEqual(self._verdict(st, T0), (None, None))
        state, reason = self._verdict(st, T0 + health.MIN_SPAN)
        self.assertEqual(state, "stuck")
        self.assertEqual(reason[0], "miner.no_shares")

    def test_share_growth_is_mining(self):
        st = {"available": True, "running": True, "shares_delta": 1}
        self._verdict(st, T0)
        self.assertEqual(self._verdict(st, T0 + health.MIN_SPAN), ("ok", ("health.ok", {})))

    def test_gpu_work_without_share_growth_is_mining(self):
        # util comes from the miner status answer itself (SRBMiner reports asic power/fan per GPU), so it is
        # known on the first poll and no second baseline is needed
        st = {"available": True, "running": True, "shares_delta": 0, "gpus": [{"util": 98}]}
        self.assertEqual(self._verdict(st, T0 + health.MIN_SPAN), ("ok", ("health.ok", {})))

    def test_gate_pause_is_reported_when_the_process_state_was_read(self):
        st = {"available": True, "running": False, "paused": True}
        self._verdict(st, T0)
        state, reason = self._verdict(st, T0 + health.MIN_SPAN)
        self.assertEqual(state, "paused")          # a pause is a state, not an error
        self.assertEqual(reason[0], "miner.paused")

    def test_silent_status_source_is_stale_not_stuck(self):
        # span_s is the silence of the source measured at verdict time (now - at), not at the baseline call
        st = {"available": False, "note_code": "miner.no_answer", "at": T0 + health.MIN_SPAN - 45}
        self._verdict(st, T0)
        state, reason = self._verdict(st, T0 + health.MIN_SPAN)
        self.assertEqual(state, "stale")           # silence is unknown, not an error
        self.assertEqual(reason[0], "miner.stale")
        self.assertEqual(reason[1]["span_s"], 45)

    def test_disabled_miner_is_expected_inactive(self):
        self.assertEqual(health._miner_state("192.0.2.76", {"available": True, "running": False},
                                             {"enabled": False}, T0), ("ok", ("health.ok", {})))

    def test_never_polled_has_no_verdict(self):
        self.assertEqual(self._verdict(None), (None, None))

    def test_poll_between_two_shares_is_mining(self):
        """Found live: SRBMiner sends no GPU util and a share lands every 20-100 s, so most polls see no new
        share. That is mining, not stuck."""
        st = {"available": True, "running": True, "shares_delta": 0, "share_age_s": 40,
              "shares": {"avg_find_time": 97}}
        self._verdict(st, T0)
        self.assertEqual(self._verdict(st, T0 + health.MIN_SPAN), ("ok", ("health.ok", {})))

    def test_grace_follows_the_pools_find_time(self):
        st = {"available": True, "running": True, "shares_delta": 0, "share_age_s": 350,
              "shares": {"avg_find_time": 97}}          # 4 x 97 = 388 s grace: still mining
        self._verdict(st, T0)
        self.assertEqual(self._verdict(st, T0 + health.MIN_SPAN)[0], "ok")

    def test_no_share_evidence_yet_gives_no_verdict(self):
        st = {"available": True, "running": True}
        self._verdict(st, T0)
        self.assertEqual(self._verdict(st, T0 + health.MIN_SPAN), (None, None))


class ShareDeltaTests(unittest.TestCase):
    def setUp(self):
        from tests.test_server_misc import server
        self.server = server
        server.MINER_SHARES.clear()

    def tearDown(self):
        self.server.MINER_SHARES.clear()

    def test_first_poll_is_unknown_not_zero(self):
        # nothing is filled with 0: the first poll has no previous counter to compare with
        self.assertIsNone(self.server.miner_share_delta("192.0.2.76", {"accepted": 3}))

    def test_growth_between_polls_is_a_delta(self):
        self.server.miner_share_delta("192.0.2.76", {"accepted": 3})
        self.assertEqual(self.server.miner_share_delta("192.0.2.76", {"accepted": 4}), 1)

    def test_counter_reset_after_restart_is_unknown_not_negative(self):
        self.server.miner_share_delta("192.0.2.76", {"accepted": 500})
        self.assertIsNone(self.server.miner_share_delta("192.0.2.76", {"accepted": 1}))

    def test_missing_counter_stays_unknown(self):
        self.server.miner_share_delta("192.0.2.76", {"accepted": 5})
        self.assertIsNone(self.server.miner_share_delta("192.0.2.76", {}))


class MinerRefreshTests(unittest.TestCase):
    """The reading path itself: miner_refresh on a stubbed systemd host. The SIGSTOP check must use the
    configured process name - the bug was a hard-coded SRBMiner-MULTI, so a pause on a machine whose miner
    is named pearlminer was read as running. No network: _miner_run returns the API body directly, and
    every subprocess call is answered by a fake."""

    HOST = "192.0.2.99"
    CFG_MINER = {"kind": "systemd", "unit": "pearl-miner.service", "process": "pearlminer"}

    def setUp(self):
        from tests.test_server_misc import server
        self.server = server
        self.calls = []
        self._cfg = server.CFG.get("miners")
        self._run = server.subprocess.run
        self._miner_run = server._miner_run
        server.CFG["miners"] = {self.HOST: dict(self.CFG_MINER)}
        server.MINER.pop(self.HOST, None)
        self.server.subprocess.run = self._fake_run

    def tearDown(self):
        self.server.CFG["miners"] = self._cfg
        self.server.MINER.pop(self.HOST, None)
        self.server.subprocess.run = self._run
        self.server._miner_run = self._miner_run

    def _fake_run(self, cmd, capture_output=False, text=False, timeout=None):
        self.calls.append(tuple(cmd))
        return type("R", (), {"stdout": "", "stderr": "", "returncode": 0})()

    def _api_body(self):
        return '{"algorithms": [{"name": "pearlhash", "hashrate": {"1min": 100}, "shares":' \
               ' {"accepted": 3, "total": 3, "rejected": 0}}],' \
               ' "gpu_devices": [], "mining_time": 12, "rig_name": "r", "miner_version": "3.8.9"}' 

    def test_pause_detected_with_the_configured_process_name(self):
        from tests.test_server_misc import server
        server._miner_run = lambda host, cfg, what: (0, self._api_body())
        state = {"stat": "T"}                          # ps reports the frozen process

        def run_fake(cmd, capture_output=False, text=False, timeout=None):
            self.calls.append(tuple(cmd))
            out = ""
            if cmd[:2] == ["systemctl", "is-active"]:
                out = "active"
            elif cmd[:3] == ["ps", "-o", "stat="]:
                self.assertEqual(cmd[-1], "pearlminer")   # the configured name, not SRBMiner-MULTI
                out = state["stat"]
            return type("R", (), {"stdout": out, "stderr": "", "returncode": 0})()

        server.subprocess.run = run_fake
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertTrue(st["paused"])
        self.assertFalse(st.get("starting"))          # the API answered: not a transition
        self.assertEqual(st["paused_by"], "process:pearlminer")

    def test_no_configured_name_guesses_nothing(self):
        from tests.test_server_misc import server
        server.CFG["miners"][self.HOST] = {**self.CFG_MINER, "process": None}
        server._miner_run = lambda host, cfg, what: (0, self._api_body())
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertIsNone(st.get("paused"))             # unknown, not "not paused"
        self.assertFalse(any(c[:1] == ("ps",) for c in self.calls))   # no ps call at all

    def test_unit_active_with_silent_api_is_starting_not_running(self):
        from tests.test_server_misc import server
        server._miner_run = lambda host, cfg, what: (0, "")       # the API gives nothing
        server.subprocess.run = lambda cmd, capture_output=False, text=False, timeout=None: \
            type("R", (), {"stdout": "active" if cmd[:2] == ["systemctl", "is-active"] else "",
                           "stderr": "", "returncode": 0})()
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertIs(st["running"], True)
        self.assertTrue(st["starting"])
        self.assertEqual(st.get("note_code"), "miner.no_answer")  # the answer is still named as silent
        self.assertEqual(st.get("shares_delta"), None)

    def test_process_listing_without_the_process_is_off_not_unknown(self):
        from tests.test_server_misc import server
        server.CFG["miners"][self.HOST] = {"kind": "ssh", "process": "SRBMiner-MULTI.exe"}
        server._miner_run = lambda host, cfg, what: (7, "INFO: No tasks are running which match the criteria.\r\n")
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertIs(st["running"], False)
        self.assertIsNone(st.get("note_code"))

    def test_ssh_failure_is_unknown_not_off(self):
        """Crosscheck (Maya) bug: ssh's own error text is a non-empty answer without the process name, and was
        read as "off" - a network blip raised a stuck alarm. rc 255 means ssh failed: state unknown (stale)."""
        from tests.test_server_misc import server
        import health
        server.CFG["miners"][self.HOST] = {"kind": "ssh", "process": "SRBMiner-MULTI.exe"}
        server._miner_run = lambda host, cfg, what: (255, "ssh: connect to host 192.0.2.99 port 22: Connection refused\r\n")
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertIs(st["available"], False)
        self.assertNotIn("running", st)
        self.assertEqual(st["note_code"], "miner.ssh_failed")

    def test_detected_is_sticky_and_unreachable_stays_hidden(self):
        """The miner UI is only shown for detected miners. One good answer detects it; a later ssh blip keeps it
        detected (no flicker); a miner that never answered usably stays undetected (UI hidden)."""
        from tests.test_server_misc import server
        server.CFG["miners"][self.HOST] = {"kind": "ssh", "process": "SRBMiner-MULTI.exe"}
        server._miner_run = lambda host, cfg, what: (255, "ssh: connect to host: Connection timed out")
        server.miner_refresh(self.HOST)
        self.assertIs(server.MINER[self.HOST]["detected"], False)
        server._miner_run = lambda host, cfg, what: (7, "INFO: No tasks are running which match the criteria.")
        server.miner_refresh(self.HOST)                          # a known state (off) counts as detected
        self.assertIs(server.MINER[self.HOST]["detected"], True)
        server._miner_run = lambda host, cfg, what: (255, "ssh: connect to host: Connection timed out")
        server.miner_refresh(self.HOST)
        self.assertIs(server.MINER[self.HOST]["detected"], True)

    def test_unit_inactive_with_silent_api_is_off_not_unknown(self):
        from tests.test_server_misc import server
        server._miner_run = lambda host, cfg, what: (1, "")              # API silent
        self.server.subprocess.run = lambda cmd, **kw: type("R", (), {"stdout": "inactive\n" if "is-active" in cmd else "",
                                                                       "stderr": "", "returncode": 3})()
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertIs(st["running"], False)
        self.assertIsNone(st.get("note_code"))
        self.assertTrue(st["detected"])                                   # a known off counts as detected

    def test_unit_active_with_answering_api_is_not_starting(self):
        """An answering API on an active unit is a normal running miner. Setting starting here kept health
        from ever giving a verdict on this host (found live on the systemd miner after f68f5e6)."""
        from tests.test_server_misc import server
        server._miner_run = lambda host, cfg, what: (0, self._api_body())
        server.subprocess.run = lambda cmd, capture_output=False, text=False, timeout=None: \
            type("R", (), {"stdout": "active" if cmd[:2] == ["systemctl", "is-active"] else "S",
                           "stderr": "", "returncode": 0})()
        server.miner_refresh(self.HOST)
        st = server.MINER[self.HOST]
        self.assertIs(st["running"], True)
        self.assertFalse(st.get("starting"))


if __name__ == "__main__":
    unittest.main()
