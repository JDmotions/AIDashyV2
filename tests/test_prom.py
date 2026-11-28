"""Unit tests for the pure Prometheus helpers in engines.py.

Everything here is deterministic: synthetic timestamps and hand-written exposition text, no
HTTP, no real engine. Tests that document a real bug are `expectedFailure` (never skip) with
the bug in the reason; the bug list is also in tests/README.md.

Python 3.12 note: `@unittest.expectedFailure(reason)` does not exist - expectedFailure takes the
test item only, so the bug is written as a comment line directly above each decorated test.
"""
import unittest

import engines                          # the shared instance registered by tests/engines.py


def prom(lines):
    return "\n".join(["# HELP x y", "# TYPE x counter"] + lines) + "\n"


class ParsePromTests(unittest.TestCase):
    def test_labels_and_value(self):
        P = engines.parse_prom(prom([
            'vllm:num_requests_running{model_name="Qwen3-8B",le="+Inf"} 2.0',
            "tgi_queue_size 0",
        ]))
        self.assertEqual(P["vllm:num_requests_running"], [({"model_name": "Qwen3-8B", "le": "+Inf"}, 2.0)])
        self.assertEqual(P["tgi_queue_size"], [({}, 0.0)])

    def test_escaped_quotes_in_labels_are_unescaped(self):
        # Fixed: parse_prom unescapes \" \\ \n in label values (exposition format).
        P = engines.parse_prom(prom(['x{a="he said \\"hi\\"",b="c"} 1']))
        self.assertEqual(P["x"][0][0], {"a": 'he said "hi"', "b": "c"})

    def test_escaped_backslash_and_newline_in_labels(self):
        P = engines.parse_prom(prom(['x{p="C:\\\\models",m="a\\nb"} 1']))
        self.assertEqual(P["x"][0][0], {"p": "C:\\models", "m": "a\nb"})

    def test_nan_skipped(self):
        # A NaN gauge must not enter the parsed map (documented as "NaN/Inf skipped").
        P = engines.parse_prom(prom(["y NaN", 'z{a="b"} NaN']))
        self.assertEqual(sorted(P), [])

    def test_nan_skipped_keeps_valid_samples(self):
        P = engines.parse_prom(prom(["x 1", "y NaN", 'z{a="b"} NaN']))
        self.assertEqual(sorted(P), ["x"])

    def test_inf_is_skipped_as_documented(self):
        # Fixed: parse_prom drops every non-finite sample, so Infinity never reaches the /api/all JSON.
        P = engines.parse_prom(prom(["x 1", "y inf", "z -inf", "w +Inf"]))
        self.assertEqual(sorted(P), ["x"], "expected Inf samples to be skipped as documented")

    def test_inf_bucket_label_is_kept(self):
        # Only the sample value is filtered; a histogram bucket labelled le="+Inf" stays.
        P = engines.parse_prom(prom(['h_bucket{le="+Inf"} 7']))
        self.assertEqual(P["h_bucket"], [({"le": "+Inf"}, 7.0)])

    def test_empty_text(self):
        self.assertEqual(engines.parse_prom(""), {})
        self.assertEqual(engines.parse_prom(None), {})

    def test_comment_and_unparseable_lines(self):
        P = engines.parse_prom("# HELP x y\n# TYPE x counter\nnot a line\nx 3\n")
        self.assertEqual(P, {"x": [({}, 3.0)]})


class PAuxTests(unittest.TestCase):
    def setUp(self):
        self.P = {
            "a_sum": [({"l": "1"}, 10.0), ({"l": "2"}, 5.0)],
            "a_count": [({}, 3.0)],
            "b": [({"model_name": "m1"}, 1.0)],
        }

    def test_psum_first_present_metric(self):
        self.assertEqual(engines.psum(self.P, "a_sum"), 15.0)
        # first name present wins, no mixing across metrics
        self.assertEqual(engines.psum(self.P, "missing", "a_count"), 3.0)
        self.assertIsNone(engines.psum(self.P, "nope", "nothing"))

    def test_plabel(self):
        self.assertEqual(engines.plabel(self.P, "model_name", "b", "a_sum"), "m1")
        self.assertIsNone(engines.plabel(self.P, "model_name", "a_sum"))

    def test_pmean(self):
        self.assertEqual(engines.pmean(self.P, "a"), 5.0)
        self.assertIsNone(engines.pmean(self.P, "missing"))
        # zero count must not divide
        self.assertIsNone(engines.pmean({"x_sum": [({}, 4.0)], "x_count": [({}, 0)]}, "x"))

    def test_pmean_guards_non_finite_values(self):
        # Fixed: pmean returns None for a non-finite result (defence in depth behind parse_prom).
        self.assertIsNone(engines.pmean({"x_sum": [({}, float("inf"))], "x_count": [({}, 5)]}, "x"))

    def test_pmean_nan_values_are_dropped_before_reaching_it(self):
        # pmean has no NaN guard (line 121), but parse_prom drops NaN first, so a NaN _sum can only
        # arrive from a hand-built map - through the adapters this path is unreachable.
        P = engines.parse_prom(prom(["x_sum NaN", "x_count 5"]))
        self.assertIsNone(engines.pmean(P, "x"))


class RatesTests(unittest.TestCase):
    """rates() maths with synthetic timestamps - the coalescing window and counter resets."""

    def setUp(self):
        engines._STATE.clear()
        self.node = "test-rates"

    def tearDown(self):
        engines._STATE.clear()

    def test_first_call_no_rate(self):
        self.assertEqual(engines.rates(self.node, {"gen": 100}), {})

    def test_delta_over_dt(self):
        # rates() reads time.time(), so drive it with a controllable fake clock.
        real = engines.time.time
        try:
            clock = {"t": 1_000_000.0}
            engines.time.time = lambda: clock["t"]
            self.assertEqual(engines.rates(self.node, {"gen": 100, "pt": 50}), {})
            clock["t"] += 10.0
            r = engines.rates(self.node, {"gen": 200, "pt": 60})
            self.assertAlmostEqual(r["gen"], 10.0)
            self.assertAlmostEqual(r["pt"], 1.0)
        finally:
            engines.time.time = real

    def test_coalescing_window(self):
        # A second call inside the 0.8 s window returns the cached rates, not a fresh division.
        real = engines.time.time
        try:
            clock = {"t": 1_000_000.0}
            engines.time.time = lambda: clock["t"]
            engines.rates(self.node, {"gen": 100})
            clock["t"] += 0.5
            self.assertEqual(engines.rates(self.node, {"gen": 200}), {})      # cached empty dict
            clock["t"] += 10.0
            r = engines.rates(self.node, {"gen": 400})
            # dt is the fake-clock delta from the last *stored* state (10.5 s), not 10.0 s:
            # the coalesced call did not store a new state, so the window spans both calls.
            self.assertAlmostEqual(r["gen"], 300 / 10.5)
        finally:
            engines.time.time = real

    def test_coalescing_returns_cached_rates(self):
        real = engines.time.time
        try:
            clock = {"t": 1_000_000.0}
            engines.time.time = lambda: clock["t"]
            first = engines.rates(self.node, {"gen": 100})
            self.assertEqual(first, {})
            clock["t"] += 20.0
            first = engines.rates(self.node, {"gen": 300})
            self.assertAlmostEqual(first["gen"], 10.0)
            clock["t"] += 0.5
            self.assertIs(engines.rates(self.node, {"gen": 900}), first)       # same cached dict
        finally:
            engines.time.time = real

    def test_counter_reset_no_rate_and_no_exception(self):
        # Lower counter on the second sample = engine restarted -> no rate for that counter.
        real = engines.time.time
        try:
            clock = {"t": 1_000_000.0}
            engines.time.time = lambda: clock["t"]
            engines.rates(self.node, {"gen": 500, "pt": 200})
            clock["t"] += 10.0
            r = engines.rates(self.node, {"gen": 10, "pt": 250})
            self.assertNotIn("gen", r)
            self.assertAlmostEqual(r["pt"], 5.0)
        finally:
            engines.time.time = real

    def test_missing_counter_on_one_side_is_skipped(self):
        real = engines.time.time
        try:
            clock = {"t": 1_000_000.0}
            engines.time.time = lambda: clock["t"]
            engines.rates(self.node, {"gen": None})
            clock["t"] += 10.0
            self.assertEqual(engines.rates(self.node, {"gen": 5}), {})
        finally:
            engines.time.time = real


class HistoryTests(unittest.TestCase):
    def setUp(self):
        engines._HIST.clear()

    def tearDown(self):
        engines._HIST.clear()

    def test_push_hist_keys_and_none_becomes_zero(self):
        h = engines.push_hist("n1", tok_s=5, prefill=None)
        self.assertEqual(sorted(h), sorted(engines.HIST_KEYS))
        self.assertEqual(h["tok_s"], [5])
        self.assertEqual(h["prefill"], [0])

    def test_unknown_key_ignored(self):
        h = engines.push_hist("n2", tok_s=1, whatever=9)
        self.assertNotIn("whatever", h)

    def test_maxlen_60(self):
        h = engines.push_hist("n3", **{"tok_s": 0})
        for i in range(120):
            h = engines.push_hist("n3", tok_s=i)
        self.assertEqual(len(h["tok_s"]), 60)
        self.assertEqual(h["tok_s"][0], 60)          # oldest kept value is the 61st push
        self.assertEqual(h["tok_s"][-1], 119)

    def test_blank_history_is_seeded_from_push_hist(self):
        engines._HIST.clear()
        d = engines.blank({"id": "n4", "name": "x"})
        h = engines.push_hist("n4", tok_s=1)
        self.assertEqual(d["history"], {k: [] for k in engines.HIST_KEYS})
        self.assertEqual(h["tok_s"], [1])


class SchemaTests(unittest.TestCase):
    def test_blank_is_the_schema(self):
        d = engines.blank({"id": "n5", "name": "Node"})
        for key in ("id", "service", "adapter", "model", "context", "state", "history", "totals", "last"):
            self.assertIn(key, d)
        self.assertEqual(d["state"], "idle")
        self.assertEqual(d["live_prompt"], [None, None])
        self.assertTrue(d["online"])

    def test_finish_sets_live_state_and_peaks(self):
        engines._HIST.clear()
        d = engines.blank({"id": "n6", "name": "Node"})
        engines._finish(d, True, 12.0, 40.0)
        self.assertEqual(d["state"], "busy")
        self.assertEqual(d["phase"], "decode")
        self.assertEqual(d["live_tok_s"], 12.0)
        self.assertEqual(d["live_prefill"], 40.0)
        self.assertEqual(d["totals"]["peak_decode"], 12.0)
        engines._finish(d, False, None)
        self.assertEqual(d["state"], "idle")
        self.assertIsNone(d["phase"])
        # peaks stay observed across polls
        self.assertEqual(d["totals"]["peak_decode"], 12.0)

    # KNOWN BUG, deliberately open - engines.py:197 (_finish): a busy node without any rate gets
    # phase='prefill', so an adapter that never measures decode (Triton) always shows "prefill" while
    # busy. Not fixed yet because for vLLM/llama.cpp "busy, no decode rate yet" is exactly the real
    # prefill window (prompt counters only move after prefill), and dropping the phase would hide it;
    # a fix needs a per-adapter "can measure decode" flag. Listed in tests/README.md.
    @unittest.expectedFailure
    def test_finish_busy_without_rate_has_no_phase(self):
        engines._HIST.clear()
        d = engines.blank({"id": "n7", "name": "Node"})
        engines._finish(d, True, None)
        self.assertEqual(d["state"], "busy")
        self.assertIsNone(d["phase"])


if __name__ == "__main__":
    unittest.main()
