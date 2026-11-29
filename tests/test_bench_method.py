"""Benchmark measurement with thinking models (method 2).

The bug: run_once started TTFT at the first *content* delta. An engine that streams its thinking as
reasoning_content (seen live on a 5080) then had the whole thinking phase in TTFT, prefill far too low, and decode
= all completion tokens over the short answer window, far too high - the weaker card showed twice the decode of the
stronger one. These tests feed a fake SSE stream with a controlled clock: no network, no engine.
"""
import json
import unittest

from tests.test_server_misc import server

bench = server.bench


class Clock:
    def __init__(self):
        self.t = 100.0

    def time(self):
        return self.t


class FakeResp:
    """Yields SSE lines; each line advances the clock by its own step before it is read."""

    def __init__(self, clock, steps):
        self.clock, self.steps = clock, steps

    def __iter__(self):
        for dt, line in self.steps:
            self.clock.t += dt
            yield line.encode()

    def close(self):
        pass


def sse(delta=None, usage=None):
    obj = {"choices": [{"delta": delta}]} if delta is not None else {"choices": []}
    if usage:
        obj["usage"] = usage
    return "data: " + json.dumps(obj)


class ThinkingStreamTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self._time, self._post = bench.time, bench._post
        bench.time = self.clock

    def tearDown(self):
        bench.time, bench._post = self._time, self._post

    def _run(self, steps):
        bench._post = lambda srv, path, payload, timeout=None: (FakeResp(self.clock, steps), self.clock.t)
        return bench.run_once({"id": "x@192.0.2.1:1", "url": "http://192.0.2.1:1"}, "p")

    def test_reasoning_starts_the_decode_window(self):
        # prompt 60 tokens, first reasoning token after 0.4 s, 100 thinking + 100 answer chunks over 1.0 s
        steps = [(0.4, sse({"reasoning_content": "t"}))] + [(0.005, sse({"reasoning_content": "t"}))] * 99 \
            + [(0.005, sse({"content": "a"}))] * 100 \
            + [(0.0, sse(usage={"prompt_tokens": 60, "completion_tokens": 200, "total_tokens": 260})),
               (0.0, "data: [DONE]")]
        run = self._run(steps)
        self.assertTrue(run["ok"])
        self.assertAlmostEqual(run["ttft_s"], 0.4, places=3)            # method 1 gave 0.9 (first content)
        self.assertAlmostEqual(run["prefill_tok_s"], 150.0, places=1)    # 60 / 0.4
        self.assertAlmostEqual(run["decode_tok_s"], 200 / 0.995, places=1)   # not 200 / 0.5
        self.assertEqual(run["reasoning_chunks"], 100)

    def test_engine_without_thinking_is_unchanged(self):
        steps = [(0.3, sse({"content": "a"}))] + [(0.01, sse({"content": "a"}))] * 79 \
            + [(0.0, sse(usage={"prompt_tokens": 30, "completion_tokens": 80})), (0.0, "data: [DONE]")]
        run = self._run(steps)
        self.assertAlmostEqual(run["ttft_s"], 0.3, places=3)
        self.assertAlmostEqual(run["decode_tok_s"], 80 / 0.79, places=1)
        self.assertEqual(run["reasoning_chunks"], 0)


class MethodConditionTests(unittest.TestCase):
    def test_method_is_part_of_the_condition(self):
        """Runs of the old method must never be compared with the new one: the hash carries the method."""
        old_method = bench.METHOD
        try:
            h2 = bench.prompt_hash("long")
            bench.METHOD = 1
            self.assertNotEqual(bench.prompt_hash("long"), h2)
        finally:
            bench.METHOD = old_method

    def test_comparison_keeps_only_todays_conditions(self):
        cur = bench.prompt_hash("long")
        rows = [{"node_id": "a", "profile": "long", "prompt_hash": cur},
                {"node_id": "a", "profile": "long", "prompt_hash": "0123456789abcdef"}]   # old method
        self.assertEqual(server.bench_current(rows), rows[:1])


class StaleSeriesTests(unittest.TestCase):
    """Crosscheck (5080) bug: bench_best is keyed by (node, profile); after the method change every new run was
    refused as not comparable and the best stayed at the old method's numbers for good."""

    def setUp(self):
        from tests.test_bench_t1 import StoreBase
        self.base = StoreBase()
        self.base.setUp()
        self.store = self.base.store

    def tearDown(self):
        self.base.tearDown()

    def run_(self, ph, decode, ts):
        return {"node_id": "n@192.0.2.1:1", "profile": "long", "prompt_hash": ph, "max_tokens": 256,
                "temperature": 0.0, "ok": True, "decode_tok_s": decode, "prefill_tok_s": 10.0, "ts": ts}

    def test_run_of_todays_code_replaces_an_outdated_series(self):
        self.store.record_run(self.run_("old0000000000000", 742.0, 1000))
        out = self.store.record_run(self.run_("new0000000000000", 150.0, 2000), replace_stale=True)
        self.assertTrue(out["comparable"])
        self.assertEqual(out["message_key"], "bench.series_replaced")
        self.assertEqual(out["best"]["best_decode_tok_s"], 150.0)      # not the old method's 742
        self.assertEqual(out["best"]["runs"], 1)

    def test_without_the_flag_the_refusal_stays(self):
        self.store.record_run(self.run_("old0000000000000", 742.0, 1000))
        out = self.store.record_run(self.run_("new0000000000000", 150.0, 2000))
        self.assertFalse(out["comparable"])
        self.assertEqual(out["best"]["best_decode_tok_s"], 742.0)


class BestPanelTests(unittest.TestCase):
    def test_outdated_best_rows_are_dropped_per_row(self):
        """Opus final pass: with several profiles bench_best answered comparable=True and old-method bests showed
        next to today's runs. Each row is checked against today's hash of its own profile."""
        cur = bench.prompt_hash("long")
        best = {"rows": [{"profile": "long", "prompt_hash": cur, "best_decode_tok_s": 150.0},
                         {"profile": "short", "prompt_hash": "old0000000000000", "best_decode_tok_s": 742.0}],
                "comparable": True}
        out = server.bench_best_current(best)
        self.assertEqual([r["profile"] for r in out["rows"]], ["long"])
        self.assertTrue(out["comparable"])
        only_old = server.bench_best_current({"rows": best["rows"][1:], "comparable": True})
        self.assertEqual(only_old["rows"], [])
        self.assertFalse(only_old["comparable"])


if __name__ == "__main__":
    unittest.main()
