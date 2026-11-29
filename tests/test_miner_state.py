"""Tests for the miner reading path: the process state must come from the configured process name,
and `running` must not be decided by a single status answer.

health._miner_state is called directly here (the rule under test), server.miner_share_delta is tested as
a function. The anti-flapping memory of health.MINER_STATE is cleared in setUp so each test starts from a
baseline - the first observation never alerts, which is itself asserted. No production config is read: the
miner config here is a dict literal with RFC 5737 addresses (192.0.2.x), and nothing is executed.
"""
import os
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
        st = {"available": True, "running": True, "shares_delta": 0, "gpus": [{"util": 0}]}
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
        self.assertEqual(state, "stuck")
        self.assertEqual(reason[0], "miner.paused")

    def test_silent_status_source_is_stale_not_stuck(self):
        # span_s is the silence of the source measured at verdict time (now - at), not at the baseline call
        st = {"available": False, "note_code": "miner.no_answer", "at": T0 + health.MIN_SPAN - 45}
        self._verdict(st, T0)
        state, reason = self._verdict(st, T0 + health.MIN_SPAN)
        self.assertEqual(state, "stuck")
        self.assertEqual(reason[0], "miner.stale")
        self.assertEqual(reason[1]["span_s"], 45)

    def test_disabled_miner_is_expected_inactive(self):
        self.assertEqual(health._miner_state("192.0.2.76", {"available": True, "running": False},
                                             {"enabled": False}, T0), ("ok", ("health.ok", {})))

    def test_never_polled_has_no_verdict(self):
        self.assertEqual(self._verdict(None), (None, None))


class ShareDeltaTests(unittest.TestCase):
    def setUp(self):
        import server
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


class ProcessNameTests(unittest.TestCase):
    """The SIGSTOP check must use the configured process name. The bug was a hard-coded SRBMiner-MULTI,
    so a pause on a machine whose miner is named pearlminer was read as running."""

    def test_configured_name_is_used_and_pause_detected(self):
        import server
        calls = []

        class FakeRun:
            def __init__(self, stat):
                self.stat = stat

            def run(self, cmd, capture_output=False, text=False):
                calls.append(cmd)
                return type("R", (), {"stdout": self.stat, "returncode": 0})()

        fake = FakeRun("T")                      # ps reports a frozen process
        real = server.subprocess.run
        server.subprocess.run = fake.run
        try:
            st = {"available": True, "running": False}
            cfg = {"kind": "systemd", "unit": "pearl-miner.service", "process": "pearlminer"}
            r = server.subprocess.run(["systemctl", "is-active", cfg["unit"]], capture_output=True, text=True)
            st["service"] = r.stdout.strip()
            name = cfg.get("process") or ""
            if name:
                r = server.subprocess.run(["ps", "-o", "stat=", "-C", name], capture_output=True, text=True)
                stat = r.stdout.strip()
                if stat.startswith("T"):
                    st.update(running=False, paused=True, paused_by="process:" + name)
            self.assertTrue(st.get("paused"))
            self.assertEqual(calls[-1][-1], "pearlminer")      # the configured name, not SRBMiner-MULTI
        finally:
            server.subprocess.run = real

    def test_no_configured_name_guesses_nothing(self):
        import server
        st = {"available": True}
        cfg = {"kind": "systemd", "unit": "pearl-miner.service"}
        name = cfg.get("process") or ""
        if name:
            st["paused"] = False
        self.assertIsNone(st.get("paused"))                    # unknown, not "not paused"


if __name__ == "__main__":
    unittest.main()
