"""Tests for gate.py: pause the miner while the engine on the same machine works, resume after a quiet window.

The first in-repo draft had the direction inverted (it paused on idle) and its tests asserted that inverted
behaviour, so these tests state the direction explicitly: busy -> pause, sustained idle -> resume.
No signal or command is sent: gate._act is replaced by a fake that records what would have happened.
"""
import os
import unittest

import gate

HOST = "192.0.2.99"
LOCAL = {HOST: {"kind": "systemd", "unit": "miner.service", "process": "SRBMiner-MULTI"}}
WIN = {HOST: {"kind": "ssh", "user": "u", "start": "schtasks /run /tn M", "stop": "App.exe stop",
              "status": "tasklist", "process": "SRBMiner-MULTI.exe"}}
CFG = {"enabled": True, "resume_after_s": 60, "pause_flag": "/tmp/opencode/gate-test-absent.flag"}
T0 = 1_700_000_000.0


def node(busy=False):
    return {"host": HOST, "busy": busy}


class GateTests(unittest.TestCase):
    def setUp(self):
        gate.reset()
        self.sent, self.ok = [], True
        self._act = gate._act
        gate._act = self._fake

    def tearDown(self):
        gate._act = self._act
        gate.reset()

    def _fake(self, host, mcfg, pause):
        self.sent.append(("pause" if pause else "resume", gate.mode(mcfg)))
        return (True, None) if self.ok else (False, "rc=2")

    def run_seq(self, miners, seq):
        return [gate.evaluate(node(b), miners, CFG, T0 + t)[0] for t, b in seq]

    def test_first_observation_is_a_baseline(self):
        self.assertEqual(self.run_seq(LOCAL, [(0, True)]), ["nothing"])
        self.assertEqual(self.sent, [])

    def test_busy_engine_pauses_the_miner(self):
        acts = self.run_seq(LOCAL, [(0, False), (2, True)])
        self.assertEqual(acts, ["nothing", "pause"])
        self.assertEqual(self.sent, [("pause", "signal")])

    def test_idle_engine_never_pauses(self):
        """The inverted draft paused here. An idle engine leaves the miner running."""
        self.assertEqual(self.run_seq(LOCAL, [(0, False), (2, False), (4, False), (100, False)]), ["nothing"] * 4)
        self.assertEqual(self.sent, [])

    def test_resume_only_after_a_sustained_idle_window(self):
        acts = self.run_seq(LOCAL, [(0, False), (2, True), (4, False), (30, True), (32, False), (91, False),
                                    (93, False)])
        # the busy poll at 30 restarts the window: 32 + 60 = 92 is the earliest resume
        self.assertEqual(acts, ["nothing", "pause", "nothing", "nothing", "nothing", "nothing", "resume"])
        self.assertEqual(self.sent, [("pause", "signal"), ("resume", "signal")])

    def test_windows_without_pause_command_uses_stop_start_with_a_longer_window(self):
        acts = self.run_seq(WIN, [(0, False), (2, True), (3, False), (100, False), (304, False)])
        self.assertEqual(acts, ["nothing", "pause", "nothing", "nothing", "resume"])
        self.assertEqual(self.sent, [("pause", "stop"), ("resume", "stop")])

    def test_configured_pause_command_is_preferred(self):
        miners = {HOST: dict(WIN[HOST], pause="p.cmd", resume="r.cmd")}
        self.run_seq(miners, [(0, False), (2, True)])
        self.assertEqual(self.sent, [("pause", "command")])

    def test_local_miner_without_process_name_is_blocked(self):
        act, info = gate.evaluate(node(True), {HOST: {"kind": "systemd", "unit": "m.service"}}, CFG, T0)
        self.assertEqual((act, info["key"]), ("blocked", "gate.no_name"))

    def test_bad_process_name_is_blocked_not_passed_on(self):
        act, info = gate.evaluate(node(True), {HOST: {"kind": "systemd", "process": "x; rm -rf /"}}, CFG, T0)
        self.assertEqual((act, info["key"]), ("blocked", "gate.no_name"))

    def test_failed_pause_keeps_the_cause_and_waits_before_retrying(self):
        self.ok = False
        acts = self.run_seq(LOCAL, [(0, False), (2, True), (4, True)])
        self.assertEqual(acts, ["nothing", "failed", "nothing"])          # no retry on every poll
        self.assertEqual(gate.status(HOST, CFG)["last_error"], "rc=2")
        self.assertEqual(gate.STATE[HOST]["state"], "running")             # a failed attempt is not the state
        self.ok = True
        self.assertEqual(self.run_seq(LOCAL, [(2 + gate.RETRY_S + 1, True)]), ["pause"])

    def test_manual_flag_is_never_overridden(self):
        flag = "/tmp/opencode/gate-test.flag"
        os.makedirs("/tmp/opencode", exist_ok=True)
        open(flag, "w").close()
        try:
            act, info = gate.evaluate(node(True), LOCAL, dict(CFG, pause_flag=flag), T0)
            self.assertEqual((act, info["key"]), ("blocked", "gate.manual"))
            self.assertEqual(self.sent, [])
        finally:
            os.unlink(flag)

    def test_gate_off_or_disabled_miner_does_nothing(self):
        self.assertEqual(gate.evaluate(node(True), LOCAL, {"enabled": False}, T0)[0], "nothing")
        off = {HOST: dict(LOCAL[HOST], enabled=False)}
        self.assertEqual(gate.evaluate(node(True), off, CFG, T0)[1]["key"], "gate.off_or_no_miner")

    def test_paused_by_gate_is_reported_for_the_reading_path(self):
        self.run_seq(LOCAL, [(0, False), (2, True)])
        self.assertTrue(gate.paused_by_gate(HOST))

    def test_operator_stopped_miner_is_not_taken_over(self):
        """Crosscheck 5090 #14: a miner stopped by hand must not be "paused" by the gate - the gate would then own
        it and start it again after the idle window."""
        seq = [(0, False), (2, True), (100, False), (500, False)]
        acts = [gate.evaluate(dict(node(b), miner_running=False), LOCAL, CFG, T0 + t)[0] for t, b in seq]
        self.assertEqual(acts, ["nothing"] * 4)
        self.assertEqual(self.sent, [])

    def test_hand_switch_makes_the_gate_forget(self):
        """Crosscheck 5090 #16: after a dashboard start/stop the gate does not resume against the operator."""
        self.run_seq(LOCAL, [(0, False), (2, True)])
        gate.forget(HOST)
        self.assertEqual(self.run_seq(LOCAL, [(100, False), (200, False)]), ["nothing", "nothing"])
        self.assertEqual(self.sent, [("pause", "signal")])

    def test_gate_pause_survives_a_restart(self):
        """Crosscheck 5090 #12: a miner stopped by the gate must be resumed after a dashboard restart."""
        path = "/tmp/opencode/gate-test-state.json"
        os.makedirs("/tmp/opencode", exist_ok=True)
        old, gate.STATE_FILE = gate.STATE_FILE, path
        try:
            self.run_seq(LOCAL, [(0, False), (2, True)])
            gate.STATE.clear()                                   # the restart: memory gone, file stays
            acts = self.run_seq(LOCAL, [(10, False), (80, False)])
            self.assertEqual(acts, ["nothing", "resume"])
            self.assertEqual(self.sent[-1], ("resume", "signal"))
            gate.STATE.clear()
            self.assertEqual(self.run_seq(LOCAL, [(90, False)]), ["nothing"])   # resumed: no longer held
            self.assertEqual(gate.STATE[HOST]["state"], "running")
        finally:
            gate.STATE_FILE = old
            for f in (path, path + ".tmp"):
                if os.path.exists(f):
                    os.unlink(f)

    def test_gate_switched_off_releases_a_held_miner(self):
        """Opus final pass: a miner held paused must be resumed when the gate is switched off or the miner leaves
        the config - otherwise nothing ever resumes it."""
        self.run_seq(LOCAL, [(0, False), (2, True)])
        self.assertEqual(gate.release(LOCAL, True, T0 + 3), [])               # gate on: evaluate looks after it
        self.assertEqual(gate.release(LOCAL, False, T0 + 4), [(HOST, True, None)])
        self.assertEqual(self.sent[-1], ("resume", "signal"))
        self.assertNotIn(HOST, gate.STATE)

    def test_removed_miner_is_released_with_the_stored_config(self):
        self.run_seq(LOCAL, [(0, False), (2, True)])
        self.ok = False
        self.assertEqual(gate.release({}, True, T0 + 4), [(HOST, False, "rc=2")])
        self.assertEqual(gate.release({}, True, T0 + 5), [])                  # retry waits RETRY_S
        self.ok = True
        self.assertEqual(gate.release({}, True, T0 + 5 + gate.RETRY_S), [(HOST, True, None)])

    def test_validate_reports_a_bad_flag_and_clamps(self):
        cfg, errs = gate.validate({"enabled": True, "resume_after_s": 99999, "pause_flag": "relative"})
        self.assertIn("srv.gate_flag_invalid", errs)
        self.assertEqual(cfg["resume_after_s"], 3600)
        self.assertEqual(cfg["pause_flag"], gate.DEFAULTS["pause_flag"])

    def test_state_is_bounded_by_the_configured_miners(self):
        for i in range(120):                      # includes the configured host .99
            gate.evaluate({"host": f"192.0.2.{i}", "busy": True}, LOCAL, CFG, T0 + i)
        self.assertEqual(sorted(gate.STATE), [HOST])


class GateConfigSeamTests(unittest.TestCase):
    """The switch on the config page must survive a save: apply_config writes the gate block to CFG and to the
    file (the user saw "Gate active" lost after saving). Runs against the test config, never the production one."""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        from tests.test_server_misc import server
        cls.server = server
        assert Path(server.CFG_PATH).resolve() != (Path(__file__).resolve().parents[1] / "config.json").resolve()

    def setUp(self):
        from pathlib import Path
        self.saved_cfg = dict(self.server.CFG)
        self.saved_file = Path(self.server.CFG_PATH).read_text()

    def tearDown(self):
        from pathlib import Path
        self.server.CFG.clear()
        self.server.CFG.update(self.saved_cfg)
        Path(self.server.CFG_PATH).write_text(self.saved_file)
        bak = Path(str(self.server.CFG_PATH) + ".bak")
        if bak.exists():
            bak.unlink()

    def _save(self, block):
        import json
        from pathlib import Path
        new = {k: v for k, v in self.server.CFG.items() if k not in ("auth",)}
        new["gate"] = block
        res = self.server.apply_config(new)
        self.assertTrue(res[0], res)
        return json.loads(Path(self.server.CFG_PATH).read_text()).get("gate")

    def test_switch_on_is_stored(self):
        on_disk = self._save({"enabled": True, "resume_after_s": 90})
        self.assertIs(self.server.CFG["gate"]["enabled"], True)
        self.assertEqual(on_disk["enabled"], True)
        self.assertEqual(on_disk["resume_after_s"], 90)

    def test_switch_off_is_stored(self):
        self._save({"enabled": True})
        on_disk = self._save({"enabled": False, "resume_after_s": 60})
        self.assertIs(on_disk["enabled"], False)

    def test_missing_block_means_off(self):
        self.assertIs(gate.cfg_gate({})["enabled"], False)


if __name__ == "__main__":
    unittest.main()
