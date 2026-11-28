# tests/ — engine adapter and server tests (cluster-dashboard)

## Running

```bash
cd ~/tools/cluster-dashboard
python3 -m unittest discover tests -v                      # whole suite (110 tests)
python3 -m unittest tests.test_engines -v                  # adapter suite only (42 tests)
```

| Module | Tests | Scope |
|--------|------:|-------|
| `test_engines.py` | 42 | detection + two polls per engine against the HTTP mocks |
| `test_prom.py` | 27 | pure Prometheus helpers, `rates()`, `_finish()` |
| `test_server_misc.py` | 13 | server.py helpers: port-range parsing, enabled engines, scan ports |
| `test_i18n_parity.py` | 4 | de/en key and placeholder parity |
| `test_health_alerts.py` | 24 | health.py rules (offline/degraded/stuck, window cut), alerts.py transitions/delivery, import_config alert keys |

Requirements: Python ≥ 3.12, no external packages (stdlib + `engines.py` from the project root;
`tests/engines.py` registers one shared module instance, so start from the root).
All mocks bind to `127.0.0.1` on a free random port; no real engine host is needed.
`engines.TIMEOUT` is pinned (DT = 2.0 s) and the clock is faked between two polls, so rates are
exactly `advance / DT`. `ResourceWarning`s on stderr (unclosed sockets) are unittest noise.

Expected result: **110 tests, OK, 1 expectedFailure** (`test_prom.py`, the one deliberately open
bug below). An ERROR, a plain FAIL or an Unexpected Success (marker outdated) must be reported.

## Decisions on the former nine expectedFailures

| Location | Test | Decision |
|----------|------|----------|
| `engines.py:280` (`_vllm_like`) | AphroditeTests `test_kv_usage_is_clamped_to_0_100_percent` | **Fixed** — kv_usage is clamped to [0, 100] (same clamp added to the SGLang path, `engines.py:342`); the pass-through pin was removed. |
| `engines.py:473` (`poll_triton`) | TritonTests `test_gpu_util_is_the_percentage_from_the_metric` | **Not a bug** — Triton documents `nv_gpu_utilization` as 0.0–1.0, so `*100` is correct; the mock sent 65.0 and now sends 0.65. |
| `engines.py:363` (`poll_tgi`) | TgiTests `test_model_name_is_the_basename_like_other_adapters` | **Fixed** — the model is stored as `basename(model_id)` (display only), like sglang/llama.cpp/KoboldCpp. |
| `engines.py:72-76` (`_try`) | DetectionTests `test_poll_with_wrong_key_returns_an_empty_node` | **By design** — one failing endpoint must not fail the whole poll; key problems are caught in detect()/server.py (`auth_error`). Marker test removed, the behaviour is asserted. |
| `engines.py:146` (`rates()` 0.8 s window) | VllmTests `test_second_poll_without_a_fake_clock_returns_the_cached_empty_rate` | **By design** — concurrent viewers must not produce rates over a near-zero dt. Marker test removed, the behaviour is asserted. |
| `engines.py:82-87` (`parse_prom` labels) | ParsePromTests `test_escaped_quotes_in_labels_are_unescaped` | **Fixed** — `\"`, `\\` and `\n` in label values are unescaped. |
| `engines.py:102` (`parse_prom` values) | ParsePromTests `test_inf_is_skipped_as_documented` | **Fixed** — every non-finite sample is dropped, so `Infinity` never reaches the `/api/all` JSON. |
| `engines.py:125-131` (`pmean`) | PAuxTests `test_pmean_guards_non_finite_values` | **Fixed** — a non-finite mean returns None (defence in depth behind parse_prom). |
| `engines.py:197` (`_finish`) | SchemaTests `test_finish_busy_without_rate_has_no_phase` | **Kept open** — see below. |

## Open documented bugs (1 expectedFailure)

| Location | Test | Bug in one sentence |
|----------|------|---------------------|
| `engines.py:197` (`_finish`) | `test_prom.py` `test_finish_busy_without_rate_has_no_phase` | A busy node without any rate gets `phase='prefill'`, so an adapter that never measures decode (Triton) always shows "prefill" while busy; not fixed because for vLLM/llama.cpp "busy, no decode rate yet" is the real prefill window, and a correct fix needs a per-adapter "can measure decode" flag. |

## History

The seven hard cases of the earlier 87-test run were all test or mock mistakes (inverted counter
scaling in `mock_engines.advance`, a `service="vllm"` placeholder in the TGI/Aphrodite tests, the
un-advanced Triton metrics mock, and a wrong assumption about detection without `/metrics`); they
were fixed in the tests, not in `engines.py`.
