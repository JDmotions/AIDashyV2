"""std-v1 suite measurement (package S1).

No network, no real engine: bench._post is replaced by a fake SSE stream and bench.time by a controlled clock,
the same pattern as tests/test_bench_method.py. Every test asserts the seam shape S2 stores, the fixed conditions
(thinking off, ignore_eos, cache_prompt false, nonce, max_tokens per test), the idle refusal, warm-up discard,
skipped-with-ctx, and the statistics (median, nearest-rank p95, cv).

The fake engine answers with a scripted latency and token count, so the numbers an assertion checks are known
before the run instead of measured from a live model.
"""
import json
import unittest

from tests.test_server_misc import server

bench = server.bench
suite = server.suite            # the instance the server uses; it shares server.bench (one seam, not two copies)



def sse(delta=None, usage=None):
    obj = {"choices": [{"delta": delta}]} if delta is not None else {"choices": []}
    if usage:
        obj["usage"] = usage
    return "data: " + json.dumps(obj)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t


class FakeEngine:
    """A scripted engine: every request answers with `chunks` content deltas after `ttft`, then usage. The clock
    advances per chunk, so a test knows the wall time it will get. Requests are recorded (path + payload), which is
    how the fixed conditions are asserted without a network."""

    def __init__(self, clock, ttft=0.20, chunks=16, prompt_tokens=None, request_ms=400, thinking=False):
        self.clock = clock
        self.ttft = float(ttft)
        self.chunks = int(chunks)
        self.prompt_tokens = prompt_tokens
        self.request_ms = int(request_ms)
        self.thinking = bool(thinking)
        self.requests = []

    def answer(self, payload):
        """Build the stream for one request. The clock is advanced here, so a later read sees the elapsed time."""
        p = str(((payload.get("messages") or [{}])[0]).get("content") or "")
        pt = self.prompt_tokens if self.prompt_tokens is not None else max(1, len(p) // 4)
        out = int(payload.get("max_tokens") or bench.MAX_TOKENS)
        steps = []
        # ignore_flag: an engine that thinks although enable_thinking is false (the case the suite must report)
        thought = self.thinking and (getattr(self, "ignore_flag", False)
                                     or (payload.get("chat_template_kwargs") or {}).get("enable_thinking", True))
        if thought:
            steps.append((self.ttft, sse({"reasoning_content": "t"})))
            steps.extend([(0.005, sse({"reasoning_content": "t"}))] * (out - 2))
            steps.extend([(0.005, sse({"content": "a"}))] * 1)
        else:
            steps.append((self.ttft, sse({"content": "a"})))
            steps.extend([(0.005, sse({"content": "a"}))] * (out - 1))
        usage = {"prompt_tokens": pt, "completion_tokens": out, "total_tokens": pt + out}
        steps.append((0.0, sse(usage=usage)))
        steps.append((0.0, "data: [DONE]"))
        return steps

    def post(self, srv, path, payload, timeout=None):
        self.requests.append({"path": path, "payload": payload})
        steps = self.answer(payload)
        first = self.clock.t + self.ttft          # the clock advances as the stream is read
        return FakeResp(self.clock, steps), first


class FakeResp:
    def __init__(self, clock, steps):
        self.clock, self.steps = clock, steps

    def __iter__(self):
        for dt, line in self.steps:
            self.clock.t += dt
            yield line.encode()

    def close(self):
        pass


class SuiteTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self._time, self._post = bench.time, bench._post
        bench.time = self.clock
        self.engine = FakeEngine(self.clock)
        bench._post = self.engine.post
        self.srv = {"id": "svc@192.0.2.1:8080", "url": "http://192.0.2.1:8080", "counts_self": False}
        self.idle = lambda srv, exclude_self=False: 0

    def tearDown(self):
        bench.time, bench._post = self._time, self._post

    def _run(self, tests=None, progress=None, budget_s=None):
        return suite.run_suite(self.srv, self.idle, tests=tests, progress=progress, budget_s=budget_s)

    def test_response_shape_is_the_seam(self):
        out = self._run(tests=["tg128"])
        for key in ("suite", "suite_hash", "method", "node_id", "started", "ended", "tests"):
            self.assertIn(key, out)
        self.assertEqual(out["suite"], "std-v1")
        self.assertEqual(out["method"], bench.METHOD)
        self.assertEqual(len(out["suite_hash"]), 16)
        self.assertLess(out["started"], out["ended"])
        entry = out["tests"][0]
        for key in ("test", "kind", "unit", "better", "status", "reason", "runs", "n_failed",
                    "values", "median", "p95", "cv", "stable", "t_start", "t_end", "extra"):
            self.assertIn(key, entry)
        for key in ("prompt_tokens", "exact_len", "reasoning_chunks", "first_content_s", "valid",
                    "per_request_tok_s", "thinking_not_disabled"):
            self.assertIn(key, entry["extra"])
        self.assertEqual(entry["test"], "tg128")
        self.assertEqual(entry["status"], "ok")
        self.assertIsNone(entry["reason"])
        self.assertEqual(entry["runs"], suite.RUNS)

    def test_fixed_conditions_reach_the_request(self):
        """Thinking off, ignore_eos, cache_prompt false, temperature 0, per-test max_tokens - the conditions are
        only standardised if they are actually in the payload."""
        self._run(tests=["tg128"])
        payloads = [r["payload"] for r in self.engine.requests]
        for p in payloads:
            self.assertEqual(p.get("temperature"), 0.0)
            self.assertTrue(p.get("ignore_eos"))
            self.assertFalse(p.get("cache_prompt"))
            self.assertEqual(p.get("max_tokens"), 128)
            self.assertEqual((p.get("chat_template_kwargs") or {}).get("enable_thinking"), False)
        # warm-up + 5 measured runs
        self.assertEqual(len(payloads), suite.WARMUP + suite.RUNS)

    def test_nonce_defeats_the_cache_on_every_measured_request(self):
        self._run(tests=["tg128"])
        prompts = [r["payload"]["messages"][0]["content"] for r in self.engine.requests]
        for p in prompts:
            self.assertTrue(p.startswith("[run "), p)
        self.assertEqual(len(set(p.split("]")[0] for p in prompts)), len(prompts))

    def test_cache_reuse_runs_without_a_nonce_and_measures_the_pair(self):
        self._run(tests=["cache_reuse"])
        prompts = [r["payload"]["messages"][0]["content"] for r in self.engine.requests]
        # Crosscheck (5080): one prefix for all pairs made pairs 2..n hit/hit. Now: the same prompt inside a pair
        # (the second request can hit), a different prompt for every pair (every pair starts cold).
        pairs = [prompts[i:i + 2] for i in range(0, len(prompts), 2)]
        for a, b in pairs:
            self.assertEqual(a, b, "both requests of a pair carry the same prefix")
        self.assertEqual(len({a for a, _ in pairs}), len(pairs), "every pair starts with a new prefix")
        for r in self.engine.requests:
            self.assertTrue(r["payload"].get("cache_prompt"), "cache_reuse must ask for the cache")
        self.engine.requests.clear()                 # count the second run on its own
        entry = self._run(tests=["cache_reuse"])["tests"][0]
        self.assertEqual(entry["kind"], "cache")
        self.assertEqual(entry["unit"], "ratio")
        self.assertEqual(entry["better"], "lower")
        # no warm-up here: the pair is the measurement
        self.assertEqual(len(self.engine.requests), 2 * suite.RUNS)
        self.assertEqual(entry["runs"], suite.RUNS)

    def test_think_test_keeps_thinking_on_and_reports_the_content_time(self):
        self.engine.thinking = True
        out = self._run(tests=["think"])
        entry = out["tests"][0]
        payloads = [r["payload"] for r in self.engine.requests]
        for p in payloads:
            self.assertTrue((p.get("chat_template_kwargs") or {}).get("enable_thinking"))
            self.assertEqual(p.get("max_tokens"), 512)
        # The fake engine thinks, so first_content_s is later than ttft and reasoning_chunks are counted.
        self.assertGreater(entry["extra"]["first_content_s"], 0.0)
        self.assertGreater(entry["extra"]["reasoning_chunks"], 0)

    def test_thinking_not_disabled_is_reported_when_the_engine_ignores_the_flag(self):
        """Reported, not hidden: an engine that thinks although enable_thinking was false is flagged."""
        self.engine.thinking = True
        self.engine.ignore_flag = True
        entry = self._run(tests=["tg128"])["tests"][0]
        self.assertTrue(entry["extra"]["thinking_not_disabled"])
        self.assertGreater(entry["extra"]["reasoning_chunks"], 0)

    def test_tool_json_valid_and_latency(self):
        """The json test keeps the answer text and marks valid when it parses and carries the keys."""
        class JsonEngine(FakeEngine):
            def answer(self, payload):
                obj = {"test": "tool_json", "value": 12.5, "unit": "s"}
                steps = [(self.ttft, sse({"content": json.dumps(obj)})),
                         (0.0, sse(usage={"prompt_tokens": 40, "completion_tokens": int(payload.get("max_tokens") or 128),
                                          "total_tokens": 40 + int(payload.get("max_tokens") or 128)})),
                         (0.0, "data: [DONE]")]
                return steps

        engine = JsonEngine(self.clock)
        bench._post = engine.post
        out = self._run(tests=["tool_json"])
        entry = out["tests"][0]
        payloads = [r["payload"] for r in engine.requests]
        for p in payloads:
            self.assertEqual(p.get("response_format"), {"type": "json_object"})
        self.assertTrue(entry["extra"]["valid"])
        self.assertEqual(entry["unit"], "s")
        self.assertEqual(entry["better"], "lower")

    def test_tool_json_invalid_answer_is_not_marked_valid(self):
        class BadEngine(FakeEngine):
            def answer(self, payload):
                steps = [(self.ttft, sse({"content": "not json"})),
                         (0.0, sse(usage={"prompt_tokens": 30, "completion_tokens": 128})),
                         (0.0, "data: [DONE]")]
                return steps

        engine = BadEngine(self.clock)
        bench._post = engine.post
        entry = self._run(tests=["tool_json"])["tests"][0]
        self.assertFalse(entry["extra"]["valid"])

    def test_refused_test_continues_the_suite(self):
        """The idle seam is the same contract as bench.run_set: a busy engine refuses that test, and the suite
        continues with the next one instead of stopping."""
        seen = []

        def in_flight(srv, exclude_self=False):
            seen.append(srv)
            return 1 if len(seen) == 1 else 0

        out = suite.run_suite(self.srv, in_flight, tests=["tg128", "ttft_short"])
        self.assertEqual(out["tests"][0]["status"], "refused")
        self.assertEqual(out["tests"][0]["reason"], "busy")
        self.assertEqual(out["tests"][1]["status"], "ok")

    def test_nothing_reported_is_not_idle(self):
        out = suite.run_suite(self.srv, lambda srv, exclude_self=False: None, tests=["tg128"])
        entry = out["tests"][0]
        self.assertEqual(entry["status"], "refused")
        self.assertEqual(entry["reason"], "busy")

    def test_prompt_too_large_is_skipped_with_ctx_and_does_not_stop_the_suite(self):
        class CtxEngine(FakeEngine):
            def post(self, srv, path, payload, timeout=None):
                # refuses only prompts larger than its context (here: anything near pp4k), answers short ones
                content = str(payload["messages"][0]["content"])
                if len(content) < 2000:
                    return FakeEngine.post(self, srv, path, payload, timeout)
                self.requests.append({"path": path, "payload": payload})
                text = json.dumps({"error": "prompt exceeds the maximum context size"})
                return FakeResp(self.clock, [(0.0, "data: " + text)]), self.clock.t

        engine = CtxEngine(self.clock)
        bench._post = engine.post
        out = suite.run_suite(self.srv, self.idle, tests=["pp4k", "tg128"])
        by = {e["test"]: e for e in out["tests"]}          # by name: the suite runs cheapest first
        self.assertEqual(by["pp4k"]["status"], "skipped")
        self.assertEqual(by["pp4k"]["reason"], "ctx")
        self.assertEqual(by["tg128"]["status"], "ok")

    def test_progress_is_called_after_every_test(self):
        calls = []
        out = self._run(tests=["tg128", "ttft_short"], progress=lambda d: calls.append(d))
        self.assertEqual([c["test"] for c in calls], ["ttft_short", "tg128"])     # execution order
        self.assertEqual([c["index"] for c in calls], [1, 2])
        self.assertTrue(all(c["total"] == 2 for c in calls))
        # progress may be None
        self._run(tests=["tg128"], progress=None)

    def test_statistics_median_p95_cv_and_stable(self):
        """Values are scripted, so the expected median / nearest-rank p95 / cv are known here."""
        vals = [10.0, 12.0, 11.0, 30.0, 14.0]
        median, p95, cv, stable = suite._stats(vals)
        self.assertAlmostEqual(median, 12.0)
        self.assertAlmostEqual(p95, 30.0)          # nearest rank of 5 values is the largest
        import math as m
        mean = sum(vals) / len(vals)
        expected_cv = m.sqrt(sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)) / mean
        self.assertAlmostEqual(cv, expected_cv, places=6)
        self.assertFalse(stable)                   # cv > 0.10
        stable_vals = [10.0, 10.4, 10.2, 10.1, 10.3]
        _, _, cv2, stable2 = suite._stats(stable_vals)
        self.assertTrue(stable2)
        # one value: no spread, cv None
        median1, p951, cv1, stable1 = suite._stats([7.0])
        self.assertEqual((median1, p951), (7.0, 7.0))
        self.assertIsNone(cv1)
        self.assertIsNone(stable1)                 # one value says nothing about spread: not "stable"

    def test_concurrency_reports_aggregate_and_per_request(self):
        out = self._run(tests=["conc4"])
        entry = out["tests"][0]
        self.assertEqual(entry["kind"], "concurrency")
        self.assertEqual(entry["unit"], "tok/s")
        self.assertGreater(entry["median"], 0)
        self.assertIsNotNone(entry["extra"]["per_request_tok_s"])
        # warm-up (1 request) + 5 rounds of 4 requests, each with its own nonce
        self.assertEqual(len(self.engine.requests), suite.WARMUP + suite.RUNS * 4)
        prompts = [r["payload"]["messages"][0]["content"] for r in self.engine.requests]
        self.assertEqual(len(set(p.split("]")[0] for p in prompts)), len(prompts))

    def test_concurrency_requests_really_overlap(self):
        """Crosscheck (5080): the shared fake clock cannot tell parallel from sequential. Here every request of a
        round waits at a Barrier(4): only four requests in flight at the same time pass it. A sequential round
        would leave the first request waiting alone, the barrier breaks after 2 s and the round fails."""
        import threading
        barrier = threading.Barrier(4, timeout=2)
        base_post = self.engine.post
        seen = {"n": 0}

        def post(srv, path, payload, timeout=None):
            seen["n"] += 1
            if seen["n"] > suite.WARMUP:               # the warm-up is a single request, not a round
                barrier.wait()
            return base_post(srv, path, payload, timeout)
        bench._post = post
        entry = self._run(tests=["conc4"])["tests"][0]
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["n_failed"], 0)
        self.assertEqual(len(entry["values"]), suite.RUNS)

    def test_suite_loads_like_in_production(self):
        """server.py runs with `python3 -I` from any directory and loads suite.py by path; the repo is not on
        sys.path there. suite.py imported `bench` at the top, so the live server set suite = None and every
        suite route answered 503 while all tests (repo on sys.path) were green."""
        import subprocess, sys, os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "suite.py")
        code = ("import importlib.util as u\n"
                f"s = u.spec_from_file_location('suite', {path!r}); m = u.module_from_spec(s)\n"
                "s.loader.exec_module(m); print(m.SUITE)")
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd="/", timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self.assertEqual(r.stdout.strip(), "std-v1")

    def test_synthetic_prompts_are_deterministic(self):
        a = suite.synthetic_prompt(512)
        b = suite.synthetic_prompt(512)
        self.assertEqual(a, b)
        self.assertNotEqual(a, suite.synthetic_prompt(4096))
        # fixed sentence count per size
        self.assertEqual(len(a.split("\n")), suite.SYN_SENTENCES[512])

    def test_suite_hash_covers_the_definitions_and_the_method(self):
        h = suite.suite_hash()
        self.assertEqual(len(h), 16)
        self.assertEqual(h, suite.suite_hash())
        changed = [dict(t, max_tokens=64) for t in suite.TESTS]
        self.assertNotEqual(suite.suite_hash(changed), h)
        # The hash is built from bench.METHOD at call time, so it follows the method as it is set. A plain int
        # assignment does not change it while the module reads its own global, so the read is patched here.
        old = getattr(bench, "METHOD", None)
        try:
            def fake_method():
                return 1
            bench.METHOD = fake_method
            self.assertNotEqual(suite.suite_hash(), h)
        finally:
            bench.METHOD = old

    def test_default_tests_are_the_core_set(self):
        out = self._run()
        names = [t["test"] for t in out["tests"]]
        # core set, in the cheapest-first execution order of EXEC_ORDER
        # the core set, in execution order (cheapest first, so the budget can skip the expensive tail)
        self.assertEqual(names, [t for t in suite.EXEC_ORDER if t in suite.CORE_TESTS])
        self.assertEqual(names, [n for n in suite.EXEC_ORDER if n in suite.CORE_TESTS])
        self.assertNotIn("pp32k", names)      # extended only on request
        out = self._run(tests=suite.CORE_TESTS + ["pp32k"])
        self.assertIn("pp32k", [t["test"] for t in out["tests"]])

    def test_exact_len_and_prompt_tokens_are_recorded(self):
        entry = self._run(tests=["tg128"])["tests"][0]
        self.assertTrue(entry["extra"]["exact_len"])          # every run generated exactly max_tokens
        self.assertGreater(entry["extra"]["prompt_tokens"], 0)

    def test_nothing_measured_is_failed_not_zero(self):
        class EmptyEngine(FakeEngine):
            def answer(self, payload):
                return [(0.0, "data: [DONE]")]

        engine = EmptyEngine(self.clock)
        bench._post = engine.post
        entry = self._run(tests=["ttft_short"])["tests"][0]
        self.assertEqual(entry["status"], "failed")
        self.assertIsNone(entry["median"])
        self.assertIsNone(entry["cv"])

    def test_deep_context_tests_use_three_runs(self):
        out = self._run(tests=["tg128_d16k", "tg128_d64k", "pp32k"])
        for entry in out["tests"]:
            self.assertEqual(entry["runs"], suite.DEEP_RUNS)
        # warm-up + 3 runs per test, and the deep tests are ordered after the cheap ones
        self.assertEqual(len(self.engine.requests), 3 * (suite.WARMUP + suite.DEEP_RUNS))

    def test_execution_order_is_cheapest_first(self):
        out = self._run()
        names = [t["test"] for t in out["tests"]]
        self.assertEqual(names[:6], ["ttft_short", "tg128", "tool_json", "conc1", "conc4", "pp512"])

    def test_budget_is_clamped_and_reported(self):
        self.assertEqual(suite.clamp_budget(None), suite.BUDGET_DEFAULT)
        self.assertEqual(suite.clamp_budget(300), 300)
        self.assertEqual(suite.clamp_budget(10), suite.BUDGET_MIN)       # below the range -> minimum
        self.assertEqual(suite.clamp_budget(5000), suite.BUDGET_MAX)     # above the range -> maximum
        out = self._run(tests=["tg128"])
        self.assertEqual(out["budget_s"], suite.BUDGET_DEFAULT)
        self.assertIsInstance(out["elapsed_s"], float)
        self.assertGreater(out["elapsed_s"], 0.0)
        out = self._run(tests=["tg128"], budget_s=900)
        self.assertEqual(out["budget_s"], 900)

    def test_budget_skip_with_projection_from_measured_rates(self):
        """The projection is built from what was already measured (prefill rate from pp512/pp4k, decode rate from
        tg128), so the projected time is checkable against the fake engine's known rates."""
        out = self._run(tests=["pp512", "tg128", "tg128_d64k"], budget_s=30)
        entries = {e["test"]: e for e in out["tests"]}
        prefill = entries["pp512"]["median"]
        decode = entries["tg128"]["median"]
        self.assertGreater(prefill, 0)
        self.assertGreater(decode, 0)
        deep = entries["tg128_d64k"]
        expected = (suite.WARMUP + suite.DEEP_RUNS) * (65536 / prefill + 128 / decode)
        self.assertEqual(deep["status"], "skipped")
        self.assertEqual(deep["reason"], "budget")
        self.assertAlmostEqual(deep["extra"]["projected_s"], expected, places=4)
        # a skipped test sends no request: only pp512 and tg128 ran
        self.assertEqual(len(self.engine.requests), 2 * (suite.WARMUP + suite.RUNS))
        self.assertIsNone(deep["median"])
        self.assertLess(out["elapsed_s"], 30)

    def test_a_test_that_fits_the_budget_is_not_skipped_and_never_cut_off(self):
        out = self._run(tests=["tg128", "pp512"], budget_s=60)
        for entry in out["tests"]:
            self.assertEqual(entry["status"], "ok")
            self.assertIsNone(entry["extra"]["projected_s"])
        # both tests ran to the end: no test is stopped half way
        self.assertEqual(len(self.engine.requests), 2 * (suite.WARMUP + suite.RUNS))

    def test_projection_without_a_measured_rate_is_not_invented(self):
        """Without a measured prefill or decode rate there is no projection, so nothing is skipped by guess."""
        out = self._run(tests=["tg128_d64k"], budget_s=60)
        entry = out["tests"][0]
        self.assertEqual(entry["status"], "ok")            # ran, not skipped: no base to project from
        self.assertIsNone(entry["extra"]["projected_s"])

    def test_progress_reports_a_budget_skip(self):
        calls = []
        self._run(tests=["pp512", "tg128", "tg128_d64k"], progress=lambda d: calls.append(d), budget_s=30)
        self.assertEqual([c["test"] for c in calls], ["tg128", "pp512", "tg128_d64k"])  # execution order
        self.assertEqual(calls[-1]["index"], 3)


if __name__ == "__main__":
    unittest.main()
