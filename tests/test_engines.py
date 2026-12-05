"""Engine adapter tests: detection + two successive polls against the mock servers.

Every mock is bound to 127.0.0.1 on a random free port; counters are advanced explicitly so
the rate maths can be asserted exactly (dt comes from engines.TIMEOUT, which we override with
a fixed value so rates = advance / dt without measuring wall time).

Tests that document a real bug in engines.py/server.py are `expectedFailure` with the bug in
the reason; see tests/README.md for the collected bug list. Python 3.12 has no
`@unittest.expectedFailure(reason)`, so the bug is written as a comment line above each test.
"""
import unittest

import engines                          # the shared instance registered by tests/engines.py
from tests import mock_engines as mx

# Fixed "dt" between two polls: the mocks answer instantly, so the measured dt is dominated by
# the request timeout. Pin it to a constant so expected rates are exact.
DT = 2.0
engines.TIMEOUT = DT

SCHEMA_KEYS = set(engines.blank({"id": "schema-probe", "name": "probe"}))


def pub(service, node_id="node-1"):
    """The config entry a poll receives (the shape server.py passes as `pub`)."""
    return {"id": node_id, "name": "Test node", "role": "test", "host": "127.0.0.1",
            "ui": "/", "service": service}


class EngineCase(unittest.TestCase):
    """Base: one mock per test class instance, explicit counter advances, no wall-time maths."""

    engine = None          # name in mock_engines.ENGINES
    service = None         # expected detection result
    key = None             # key to pass in srv (None = no key)

    def setUp(self):
        engines._STATE.clear()
        engines._HIST.clear()
        self.mock = mx.build([self.engine])[self.engine]
        self.srv = {"host": "127.0.0.1", "port": self.mock.port, "url": self.mock.base,
                    "key": self.key, "service": self.service}

    def tearDown(self):
        self.mock.stop()
        engines._STATE.clear()
        engines._HIST.clear()

    def detect(self):
        return engines.detect(self.srv["url"], [self.key] if self.key else [])

    def poll_twice(self, advance=10):
        """Two polls with a fake clock between them.

        rates() uses time.time() and coalesces calls closer than 0.8 s (engines.py:136), so mocks that
        answer instantly would always return the cached empty dict. A fake clock advances DT between
        the two polls, which makes every expected rate exactly advance / DT.
        """
        real = engines.time.time
        clock = {"t": 1_000_000.0}
        engines.time.time = lambda: clock["t"]
        try:
            first = engines.poll(self.srv, pub(self.service))
            self.mock.advance(advance)
            clock["t"] += DT
            second = engines.poll(self.srv, pub(self.service))
        finally:
            engines.time.time = real
        return first, second

    def assert_schema(self, d):
        missing = SCHEMA_KEYS - set(d)
        self.assertFalse(missing, f"node dict is missing schema keys: {sorted(missing)}")
        self.assertEqual(set(d["history"]), set(engines.HIST_KEYS))


class DetectionTests(unittest.TestCase):
    """detect() must name the right service; an empty gateway must not be an engine."""

    def setUp(self):
        # "triton_no_metrics": a Triton whose main port answers /v2 but whose metrics endpoint is
        # empty (node exporter down / --metrics disabled). Built from an inline spec because the
        # shared ENGINES triton spec must keep its working metrics mock for the other tests.
        self.mocks = mx.build()
        self.no_metrics = mx.MockEngine("triton_no_metrics", {
            "/v2": {"name": "triton", "version": "2.61.0", "extensions": []},
            "/metrics": "",
        })

    def tearDown(self):
        mx.stop_all(self.mocks)
        self.no_metrics.stop()

    def test_each_engine_detected(self):
        expected = {
            "vllm": "vllm", "sglang": "sglang", "tgi": "tgi", "ollama": "ollama",
            "lmstudio": "lmstudio", "koboldcpp": "koboldcpp", "tabbyapi": "tabbyapi",
            "triton": "triton", "openai": "openai",
        }
        for name, service in expected.items():
            base = self.mocks[name].base
            found = engines.detect(base, [mx.TEST_KEY] if self.mocks[name].key else [])
            self.assertEqual(found[0], service, f"{name}: detect() -> {found}")

    def test_empty_gateway_not_detected(self):
        # A gateway/proxy that lists zero models is not an engine (engines.py:531).
        found = engines.detect(self.mocks["gateway"].base, [])
        self.assertIsNone(found)

    def test_engine_with_empty_metrics_is_detected_with_null_rate_card(self):
        # Decision (tests/README.md, Fall 7): NOT an engines.py bug. detect() decides per endpoint,
        # and the dashboard already reports metric-less engines (ollama, lmstudio, OpenAI) the same
        # way; Triton's /metrics comes from a separate exporter port that may be down. poll() must
        # deliver a valid card over the telemetry gap - null rates, no GPU rows, no crash.
        m = self.no_metrics
        self.assertEqual(engines.detect(m.base, [])[0], "triton")
        srv = {"host": "127.0.0.1", "port": m.port, "url": m.base, "key": None,
               "metrics_port": m.port, "service": "triton"}
        d = engines.poll(srv, pub("triton"))
        missing = SCHEMA_KEYS - set(d)
        self.assertFalse(missing, f"telemetry gap: node dict is missing schema keys: {sorted(missing)}")
        self.assertEqual(d["engine"], "Triton 2.61.0")
        self.assertIsNone(d["model"])
        self.assertIsNone(d["live_tok_s"])
        self.assertEqual(d["gpus"], [])
        self.assertEqual(d["in_flight"], 0)
        self.assertEqual(d["state"], "idle")
        self.assertEqual(set(d["history"]), set(engines.HIST_KEYS))

    def test_allowed_set_limits_detection(self):
        base = self.mocks["vllm"].base
        self.assertEqual(engines.detect(base, [], {"vllm"})[0], "vllm")
        # vllm is not in the allowed set -> nothing found even though the port answers
        self.assertIsNone(engines.detect(base, [], {"ollama"}))
        self.assertIsNone(engines.detect(base, [], set()))

    def test_auth_required_engine(self):
        """Wrong/no key -> 401 and no detection; the right key -> detected with that key."""
        base = self.mocks["tabbyapi"].base
        self.assertIsNone(engines.detect(base, []), "no key must not detect the guarded engine")
        self.assertIsNone(engines.detect(base, ["wrongkey"]), "wrong key must not detect it")
        found = engines.detect(base, [mx.TEST_KEY])
        self.assertEqual(found, ("tabbyapi", mx.TEST_KEY))

    def test_poll_with_wrong_key_returns_an_empty_node(self):
        # By design: _try (engines.py:72-76) turns every per-endpoint failure, including the 401 that
        # get_any() re-raises, into "no data", so one guarded or broken endpoint never fails the whole
        # poll. Key problems are caught earlier: detect() finds no matching key and server.py marks the
        # node with auth_error before polling (server.py:335, collect()).
        srv = {"host": "127.0.0.1", "port": self.mocks["tabbyapi"].port,
              "url": self.mocks["tabbyapi"].base, "key": "wrongkey", "service": "tabbyapi"}
        d = engines.poll(srv, pub("tabbyapi"))
        self.assertTrue(d["online"])
        self.assertIsNone(d["model"])

    def test_poll_with_right_key_works(self):
        srv = {"host": "127.0.0.1", "port": self.mocks["tabbyapi"].port,
              "url": self.mocks["tabbyapi"].base, "key": mx.TEST_KEY, "service": "tabbyapi"}
        d = engines.poll(srv, pub("tabbyapi"))
        self.assertEqual(d["model"], "Qwen3-32B-exl3")


class VllmTests(EngineCase):
    engine, service = "vllm", "vllm"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "vllm")

    def test_fields_and_rates(self):
        first, second = self.poll_twice(advance=20)
        self.assert_schema(first)
        self.assert_schema(second)
        self.assertEqual(second["model"], "Qwen/Qwen3-8B")
        self.assertEqual(second["context"], 32768)
        self.assertEqual(second["engine"], "vLLM 0.11.0")
        self.assertEqual(second["in_flight"], 2)          # num_requests_running
        self.assertEqual(second["queued"], 1)            # num_requests_waiting
        self.assertAlmostEqual(second["kv_usage"], 37.0)
        self.assertAlmostEqual(second["ttft_ms"], 200.0)  # 3.2 / 16 * 1000
        self.assertEqual(second["state"], "busy")
        # rates: 20 tokens advanced over the fixed dt -> exactly 10 tok/s
        self.assertAlmostEqual(second["live_tok_s"], 20 / DT)
        self.assertAlmostEqual(second["live_prefill"], 20 / DT)
        # totals are absolute counters, not rates
        self.assertEqual(second["totals"]["output"], 500 + 20)
        self.assertEqual(second["totals"]["prompt"], 1000 + 20)
        self.assertAlmostEqual(second["totals"]["reuse_pct"], 30.0)

    def test_second_poll_without_a_fake_clock_returns_the_cached_empty_rate(self):
        # By design: rates() (engines.py:146) coalesces calls closer than 0.8 s and returns the cached
        # result, so several viewers polling at once do not produce rates over a near-zero dt (the
        # dashboard polls every poll_s >= 1 s). Two instant polls therefore report no rate yet.
        first = engines.poll(self.srv, pub("vllm"))
        self.mock.advance(20)
        second = engines.poll(self.srv, pub("vllm"))
        self.assertIsNone(second["live_tok_s"])

    def test_counter_reset(self):
        # Second sample with LOWER counters -> no rate key for that counter, no exception.
        first, second = self.poll_twice(advance=10)
        self.assertAlmostEqual(second["live_tok_s"], 10 / DT)
        # simulate a restart: same node id, the gen counter drops to a lower value. The prefill
        # counter must keep advancing - without an advance its delta is 0 and _finish reports
        # None (that missing advance was the ERROR in the 87-test run, not an engines.py bug).
        self.mock.set_counter("gen", 5)
        self.mock.advance(10)
        d = self.poll_once()
        self.assertEqual(d["live_tok_s"], None)
        self.assertAlmostEqual(d["live_prefill"], 10 / DT)
        self.assert_schema(d)

    def poll_once(self):
        real = engines.time.time
        clock = {"t": 1_000_000.0 + 2 * DT}
        engines.time.time = lambda: clock["t"]
        try:
            return engines.poll(self.srv, pub(self.service))
        finally:
            engines.time.time = real


class SglangTests(EngineCase):
    engine, service = "sglang", "sglang"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "sglang")

    def test_fields_and_rates(self):
        first, second = self.poll_twice(advance=30)
        self.assert_schema(second)
        self.assertEqual(second["model"], "Llama-3.1-8B-Instruct")
        self.assertEqual(second["context"], 131072)
        self.assertEqual(second["engine"], "SGLang 0.5.3")
        self.assertEqual(second["kv"], "auto")
        self.assertEqual(second["in_flight"], 3)
        self.assertAlmostEqual(second["kv_usage"], 52.0)
        # SGLang reports its own throughput gauge, which the adapter prefers over the rate
        self.assertAlmostEqual(second["live_tok_s"], 187.5)
        self.assertAlmostEqual(second["live_prefill"], 30 / DT)
        self.assertAlmostEqual(second["totals"]["reuse_pct"], 61.0)


class TgiTests(EngineCase):
    engine, service = "tgi", "tgi"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "tgi")

    def test_fields_and_rates(self):
        first, second = self.poll_twice(advance=15)
        self.assert_schema(second)
        # Current behaviour: poll_tgi keeps the full HF id, unlike the other adapters.
        self.assertEqual(second["model"], "Mistral-7B-Instruct-v0.3")   # basename of the HF id
        self.assertEqual(second["context"], 8192)
        self.assertEqual(second["quant"], "torch.float16")
        self.assertEqual(second["engine"], "TGI 3.3.4")
        self.assertEqual(second["in_flight"], 1)
        self.assertAlmostEqual(second["totals"]["decode_avg"], 1 / 0.03)   # 1 / (0.15/5)
        self.assertAlmostEqual(second["live_tok_s"], 15 / DT)
        self.assertAlmostEqual(second["live_prefill"], 15 / DT)

    def test_model_name_is_the_basename_like_other_adapters(self):
        # Fixed: poll_tgi stores basename(info.model_id) like sglang/llamacpp/koboldcpp do.
        first, second = self.poll_twice(advance=15)
        self.assertEqual(second["model"], "Mistral-7B-Instruct-v0.3")


class LlamacppTests(EngineCase):
    engine, service = "llamacpp", "llamacpp"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "llamacpp")

    def test_fields_and_rates(self):
        first, second = self.poll_twice(advance=20)
        self.assert_schema(second)
        # model_alias is a full path -> basename
        self.assertEqual(second["model"], "qwen3-8b.Q4_K_M.gguf")
        self.assertEqual(second["context"], 8192)
        self.assertEqual(second["in_flight"], 1)
        self.assertEqual(second["speculation"], ["1 Slots"])
        # _prom_family (engines.py:221-222) divides r["gen"] by r["gs"]; with a correctly scaled
        # seconds counter (advance: n/factor) that ratio IS the engine speed in tokens per compute
        # second: 3.0 decode / 4.0 prefill.
        self.assertAlmostEqual(second["live_tok_s"], 3.0)
        self.assertAlmostEqual(second["live_prefill"], 4.0)

    def test_compute_rate_is_tokens_per_compute_second(self):
        first, second = self.poll_twice(advance=20)
        # mock advances the decode seconds counter by 20/3 s (engine speed 3.0 tok/s) -> expect 3.0
        self.assertAlmostEqual(second["live_tok_s"], 3.0)
        self.assertAlmostEqual(second["live_prefill"], 4.0)   # engine speed 4.0 prefill tok/s

    def test_compute_rate_does_not_collapse_to_one(self):
        # Regression pin for the old 1.0 observation: it came from the inverted mock direction
        # (seconds counter advanced by n*factor instead of n/factor), not from engines.py:221-222.
        first, second = self.poll_twice(advance=20)
        self.assertAlmostEqual(second["live_tok_s"], 3.0)
        # llama.cpp's prompt_tokens_total excludes cached tokens: reuse = cached / (processed + cached)
        self.assertAlmostEqual(second["totals"]["reuse_pct"], (60 + 20) / ((400 + 20) + (60 + 20)) * 100)
        self.assertEqual(second["state"], "busy")

    def test_prompt_total_includes_cached_and_reuse_stays_below_100(self):
        first, second = self.poll_twice(advance=20)
        t = second["totals"]
        self.assertEqual(t["prompt"], (400 + 20) + (60 + 20))
        self.assertEqual(t["reused"], 60 + 20)
        self.assertLessEqual(t["reuse_pct"], 100)

    def test_mtp_draft_counters_use_llamacpp_names(self):
        # llama-server exports spec_decode_num_{draft,accepted}_tokens_total
        first, second = self.poll_twice(advance=20)
        t = second["totals"]
        self.assertEqual(t["drafts_offered"], 200)
        self.assertEqual(t["drafts_accepted"], 144)
        self.assertAlmostEqual(t["draft_acc_pct"], 72.0)


class TabbyapiTests(EngineCase):
    engine, service, key = "tabbyapi", "tabbyapi", mx.TEST_KEY

    def test_detection_with_key(self):
        self.assertEqual(self.detect(), ("tabbyapi", mx.TEST_KEY))

    def test_fields_and_rates(self):
        first, second = self.poll_twice(advance=12)
        self.assert_schema(second)
        self.assertEqual(second["model"], "Qwen3-32B-exl3")
        self.assertEqual(second["context"], 32768)
        self.assertEqual(second["kv"], "Q8")
        self.assertEqual(second["in_flight"], 1)
        # _prom_family (engines.py:221-222): with the corrected seconds counters (n/factor) the
        # ratio is the engine speed - 60 decode / 240 prefill tokens per compute second, not 1.0.
        self.assertAlmostEqual(second["live_tok_s"], 60.0)
        self.assertAlmostEqual(second["live_prefill"], 240.0)

    def test_compute_rate_is_tokens_per_compute_second(self):
        first, second = self.poll_twice(advance=12)
        # mock advances decode seconds by 12/60 s (engine speed 60 tok/s) -> expect 60.0; the old
        # expectedFailure was the inverted mock direction, not a bug in engines.py.
        self.assertAlmostEqual(second["live_tok_s"], 60.0)
        self.assertAlmostEqual(second["live_prefill"], 240.0)   # engine speed 240 prefill tok/s
        self.assertEqual(second["state"], "busy")


class KoboldcppTests(EngineCase):
    engine, service = "koboldcpp", "koboldcpp"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "koboldcpp")

    def test_fields(self):
        first, second = self.poll_twice()
        self.assert_schema(second)
        self.assertEqual(second["model"], "Mistral-Nemo-12B")
        self.assertEqual(second["context"], 16384)
        self.assertEqual(second["engine"], "KoboldCpp 1.101")
        self.assertEqual(second["totals"]["requests"], 33)
        self.assertEqual(second["uptime_s"], 3600)
        self.assertEqual(second["in_flight"], 1)
        # last_eval / last_token_count -> decode rate of the last generation
        self.assertAlmostEqual(second["last"]["decode"], 120 / 4.0)
        self.assertEqual(second["state"], "busy")


class OllamaTests(EngineCase):
    engine, service = "ollama", "ollama"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "ollama")

    def test_fields(self):
        first, second = self.poll_twice()
        self.assert_schema(second)
        self.assertEqual(second["model"], "llama3.2:3b")
        self.assertEqual(second["context"], 4096)
        self.assertEqual(second["quant"], "Q4_K_M")
        self.assertEqual(second["engine"], "Ollama 0.12.6")
        self.assertEqual(second["state"], "loaded")
        self.assertEqual(second["speculation"], ["VRAM 3.2 GiB"])


class LmstudioTests(EngineCase):
    engine, service = "lmstudio", "lmstudio"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "lmstudio")

    def test_fields(self):
        first, second = self.poll_twice()
        self.assert_schema(second)
        # only the loaded model counts; models_loaded holds the loaded ones only (engines.py:410)
        self.assertEqual(second["model"], "qwen3-8b")
        self.assertEqual(second["models_loaded"], ["qwen3-8b"])
        self.assertEqual(second["context"], 32768)
        self.assertEqual(second["quant"], "Q4_K_M")
        self.assertEqual(second["state"], "loaded")


class TritonTests(EngineCase):
    engine, service = "triton", "triton"

    def setUp(self):
        super().setUp()
        self.metrics = mx.build(["triton_metrics"])["triton_metrics"]
        # poll_triton reads metrics from a separate port (default 8002)
        self.srv["metrics_port"] = self.metrics.port
        # poll_twice advances self.mock, but poll_triton reads the metrics mock's counters (separate
        # port) - route the advance to both so the request rate is deterministic. The un-advanced
        # metrics mock was the old totals/request-rate failure, not an engines.py bug.
        main_advance = self.mock.advance

        def _advance(n, _a=main_advance, _m=self.metrics):
            _a(n)
            return _m.advance(n)

        self.mock.advance = _advance

    def tearDown(self):
        self.metrics.stop()
        super().tearDown()

    def test_detection(self):
        self.assertEqual(self.detect()[0], "triton")

    def test_fields_and_gpu_rows(self):
        first, second = self.poll_twice(advance=8)
        self.assert_schema(second)
        self.assertEqual(second["engine"], "Triton 2.61.0")
        self.assertEqual(second["in_flight"], 2)
        # totals["requests"] is the absolute counter (48 = 40 + 8): rates() does not overwrite it
        # (engines.py:454-455 only computes r), the old "rate instead of total" claim came from the
        # un-advanced metrics mock.
        self.assertEqual(second["totals"]["requests"], 48)
        self.assertEqual(len(second["gpus"]), 1)
        g = second["gpus"][0]
        self.assertAlmostEqual(g["util"], 65.0, places=6)    # nv_gpu_utilization 0.65 -> 65 %
        self.assertEqual(g["mem_used"], 12000000000)
        self.assertEqual(second["speculation"], ["4.0 req/s"])

    def test_totals_requests_is_the_absolute_counter(self):
        # Regression pin: the request total is the absolute counter, not the per-second rate; the
        # old "rates() overwrites totals" claim was the un-advanced metrics mock, not engines.py.
        first, second = self.poll_twice(advance=8)
        self.assertEqual(second["totals"]["requests"], 48)

    def test_gpu_util_is_the_percentage_from_the_metric(self):
        # Triton documents nv_gpu_utilization as a rate in 0.0-1.0 (docs/user_guide/metrics.md), so the
        # *100 in poll_triton is correct; the old "6500 %" finding came from a mock that sent 65.0.
        first, second = self.poll_twice()
        self.assertAlmostEqual(second["gpus"][0]["util"], 65.0)


class OpenaiTests(EngineCase):
    engine, service = "openai", "openai"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "openai")

    def test_fields(self):
        first, second = self.poll_twice()
        self.assert_schema(second)
        self.assertEqual(second["model"], "gpt-oss-20b")
        self.assertEqual(second["models_loaded"], ["gpt-oss-20b", "embed-small"])
        self.assertEqual(second["state"], "loaded")


class AphroditeTests(EngineCase):
    engine, service = "aphrodite", "aphrodite"

    def test_detection(self):
        self.assertEqual(self.detect()[0], "aphrodite")

    def test_fields_and_rates(self):
        first, second = self.poll_twice(advance=16)
        self.assert_schema(second)
        self.assertEqual(second["engine"], "Aphrodite 0.9.1")
        # poll_aphrodite calls poll_vllm with pre="aphrodite:" and label="Aphrodite", so plabel()
        # takes the model from num_requests_running's label ("Mixtral-8x7B"), not from /v1/models.
        self.assertEqual(second["model"], "Mixtral-8x7B")
        self.assertAlmostEqual(second["kv_usage"], 25.0)
        self.assertAlmostEqual(second["live_tok_s"], 16 / DT)
        self.assertAlmostEqual(second["totals"]["reuse_pct"], 20.0)

    def test_engine_name_is_aphrodite(self):
        # Regression pin: the /version branch (engines.py:307) keeps the label that poll_aphrodite
        # passed in; the old "vLLM 0.9.1" observation came from the placeholder bug in srv.service
        # (poll_vllm with the generic label), not from engines.py.
        first, second = self.poll_twice(advance=16)
        self.assertEqual(second["engine"], "Aphrodite 0.9.1")

    def test_kv_usage_is_clamped_to_0_100_percent(self):
        # Fixed: _vllm_like clamps the gauge to [0, 100] (skew after a restart rendered "-4 %"/"137 %").
        # The aphrodite spec's /metrics hardcodes 0.25, so this test overrides only the instance's
        # endpoint with an out-of-range gauge; the override stays local to this test instance. The
        # handler treats a plain string as JSON, which parse_prom() would reject, so wrap it as prom().
        self.mock.endpoints["/metrics"] = mx.prom(
            ['aphrodite:kv_cache_usage_perc{model_name="Mixtral-8x7B"} -0.04'])
        d = engines.poll(self.srv, pub(self.service))
        self.assertEqual(d["kv_usage"], 0.0)
        self.mock.endpoints["/metrics"] = mx.prom(
            ['aphrodite:kv_cache_usage_perc{model_name="Mixtral-8x7B"} 1.37'])
        d = engines.poll(self.srv, pub(self.service))
        self.assertEqual(d["kv_usage"], 100.0)


class SchemaInvariantTests(unittest.TestCase):
    """Every adapter must return the complete blank() schema."""

    def setUp(self):
        engines._STATE.clear()
        engines._HIST.clear()
        self.mocks = mx.build()

    def tearDown(self):
        mx.stop_all(self.mocks)
        engines._STATE.clear()
        engines._HIST.clear()

    def test_every_poll_returns_the_full_schema(self):
        for name, service in (("vllm", "vllm"), ("sglang", "sglang"), ("tgi", "tgi"),
                              ("ollama", "ollama"), ("lmstudio", "lmstudio"),
                              ("koboldcpp", "koboldcpp"), ("tabbyapi", "tabbyapi"),
                              ("triton", "triton"), ("openai", "openai")):
            m = self.mocks[name]
            srv = {"host": "127.0.0.1", "port": m.port, "url": m.base,
                   "key": m.key, "service": service}
            d = engines.poll(srv, pub(service))
            missing = SCHEMA_KEYS - set(d)
            self.assertFalse(missing, f"{name}: missing {sorted(missing)}")
            self.assertEqual(set(d["history"]), set(engines.HIST_KEYS))
            self.assertIsInstance(d["totals"], dict)
            self.assertIsInstance(d["last"], dict)

    def test_history_accumulates_across_polls(self):
        m = self.mocks["vllm"]
        srv = {"host": "127.0.0.1", "port": m.port, "url": m.base, "key": None, "service": "vllm"}
        for _ in range(3):
            m.advance(5)
            d = engines.poll(srv, pub("vllm"))
        # push_hist appends on every call, so the history length is independent of the rate window.
        self.assertEqual(len(d["history"]["tok_s"]), 3)

    def test_history_is_capped_at_60(self):
        m = self.mocks["vllm"]
        srv = {"host": "127.0.0.1", "port": m.port, "url": m.base, "key": None, "service": "vllm"}
        for _ in range(61):
            d = engines.poll(srv, pub("vllm"))
        self.assertEqual(len(d["history"]["tok_s"]), 60)


def _slot(sid, task, busy, prompt=0, cache=0, processed=None, dec=0):
    # Real llama-server: n_prompt_tokens = prompt + tokens generated so far (grows while decoding);
    # the prompt length is n_prompt_tokens_processed + n_prompt_tokens_cache.
    if processed is None:
        processed = max(prompt - cache, 0)
    return {"id": sid, "id_task": task, "is_processing": busy, "n_prompt_tokens": prompt + dec,
            "n_prompt_tokens_cache": cache, "n_prompt_tokens_processed": processed,
            "next_token": [{"n_decoded": dec}]}


class SlotRequestTests(unittest.TestCase):
    """llama.cpp has no request log; _slot_requests estimates rows from /slots across polls."""

    def setUp(self):
        self.key = f"test-{self.id()}"
        engines.SLOT_TRACK.pop(self.key, None)

    def run_polls(self, polls):
        out = []
        for t, slots in polls:
            out = engines._slot_requests(self.key, slots, t)
        return out

    def test_task_finishes_when_slot_goes_idle(self):
        rows = self.run_polls([
            (100.0, [_slot(0, 7, True, prompt=1000, cache=800, processed=0)]),     # prefill
            (101.0, [_slot(0, 7, True, prompt=1000, cache=800, processed=200, dec=10)]),
            (103.0, [_slot(0, 7, True, prompt=1000, cache=800, processed=200, dec=110)]),
            (104.0, [_slot(0, 7, False)]),                                           # counters reset
        ])
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertTrue(r["est"])
        self.assertEqual((r["time"], r["duration_s"]), (100.0, 3.0))
        self.assertEqual((r["prompt"], r["reused"], r["output"]), (1000, 800, 110))
        self.assertAlmostEqual(r["prefill"], 200.0)     # 200 new tokens in 1 s
        self.assertAlmostEqual(r["decode"], 50.0)       # 100 tokens in 2 s after the first decode
        self.assertEqual(r["drafts"], [None, None])

    def test_task_change_on_a_busy_slot_finishes_the_old_task(self):
        rows = self.run_polls([
            (10.0, [_slot(0, 1, True, prompt=50, dec=5)]),
            (11.0, [_slot(0, 2, True, prompt=80, dec=3)]),      # next task started between polls
            (12.0, [_slot(0, 2, False)]),
        ])
        self.assertEqual([r["prompt"] for r in rows], [80, 50])  # newest first

    def test_parallel_slots_are_tracked_separately(self):
        rows = self.run_polls([
            (1.0, [_slot(0, 1, True, prompt=10, dec=1), _slot(1, 2, True, prompt=20, dec=1)]),
            (2.0, [_slot(0, 1, False), _slot(1, 2, True, prompt=20, dec=9)]),
        ])
        self.assertEqual([r["prompt"] for r in rows], [10])
        rows = self.run_polls([(3.0, [_slot(0, 1, False), _slot(1, 2, False)])])
        self.assertEqual([r["prompt"] for r in rows], [20, 10])

    def test_idle_slots_alone_produce_no_rows_and_rates_stay_none_without_decode(self):
        self.assertEqual(self.run_polls([(1.0, [_slot(0, 5, False)]), (2.0, [_slot(0, 5, False)])]), [])
        rows = self.run_polls([(3.0, [_slot(0, 6, True, prompt=99)]), (4.0, [_slot(0, 6, False)])])
        self.assertIsNone(rows[0]["decode"])
        self.assertIsNone(rows[0]["prefill"])

    def test_ring_keeps_the_newest_rows(self):
        polls = []
        for i in range(engines.SLOT_KEEP + 5):
            polls += [(2 * i, [_slot(0, i, True, prompt=i + 1)]), (2 * i + 1, [_slot(0, i, False)])]
        rows = self.run_polls(polls)
        self.assertEqual(len(rows), engines.SLOT_KEEP)
        self.assertEqual(rows[0]["prompt"], engines.SLOT_KEEP + 5)

    def test_prompt_is_processed_plus_cached_not_the_growing_n_prompt_tokens(self):
        # values seen on a live llama-server b12977: prompt_n=29, cache_n=13 -> 42 prompt tokens
        rows = self.run_polls([
            (0.0, [_slot(2, 9, True, prompt=42, cache=13, processed=29, dec=65)]),
            (1.0, [_slot(2, 9, True, prompt=42, cache=13, processed=29, dec=634)]),
            (2.0, [_slot(2, 9, False)]),
        ])
        self.assertEqual((rows[0]["prompt"], rows[0]["reused"], rows[0]["output"]), (42, 13, 634))


if __name__ == "__main__":
    unittest.main()
