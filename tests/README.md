# tests/ — engine adapter and server tests (cluster-dashboard)

## Running

```bash
cd ~/tools/cluster-dashboard
python3 -m unittest discover tests -v                      # whole suite (308 tests)
python3 -m unittest tests.test_engines -v                  # adapter suite only (42 tests)
```

| Module | Tests | Scope |
|--------|------:|-------|
| `test_engines.py` | 42 | detection + two polls per engine against the HTTP mocks |
| `test_miner_state.py` | 25 | miner state rules: process name from config (a differently named miner was read as running while frozen), `running` is not taken from one status answer, share delta and GPU work decide mining, anti-flapping memory per host |
| `test_wallet.py` | 21 | wallet balance (pool + chain explorer) + fiat value: validation, atomic units to coins, the address goes to the pool only, each source fails on its own, last good value kept with its age, status never carries the address, apply_config seam |
| `test_prom.py` | 27 | pure Prometheus helpers, `rates()`, `_finish()` |
| `test_server_misc.py` | 18 | server.py helpers: port-range parsing, enabled engines, scan ports |
| `test_i18n_parity.py` | 4 | de/en key and placeholder parity |
| `test_modes.py` | 17 | GPU mode switch (modes.py): commands only from the config (editable on the config page from the LAN only), lines split like a shell line but never run by one, unbalanced quotes and reserved ids refused, lossless form round trip, unload command (one mode + off), a status answer from before a switch is dropped, unknown host/option refused without running anything, one switch per host, failed switch reported, status parsing, public status without commands, ssh argv |
| `test_health_alerts.py` | 24 | health.py rules (offline/degraded/stuck, window cut), alerts.py transitions/delivery, import_config alert keys |
| `test_bench_t1.py` | 43 | T1: p95 over 30 samples vs. hand-computed nearest rank, burst storage (UNIQUE incl. idx) and migration of an old DB, configurable p95_min_n, clamp, throttle codes; store seam points_between/p95_between, close/stats defined once; B1/B2: idle refusal, 429 on a parallel run, CSV round trip, export without node (400 + i18n), URL-decoded node ids on /api/bench*, /api/history, fresh idle poll instead of the cached snapshot, engine lost from discovery still refused |
| `test_gate.py` | 22 | miner gate: busy pauses, sustained idle resumes, stop/start for ssh miners with the 300 s window, only own pauses resumed, operator stop not taken over, hand switch wins, held state survives a restart, release when the gate is off or the miner left the config, config save seam |
| `test_bench_method.py` | 7 | measurement method 2: reasoning deltas end the prefill (fails under method 1), method in the stored conditions, comparison and best panel only for today's conditions, outdated best series replaced |
| `test_suite.py` | 28 | std-v1 measurement: fixed conditions in the payload, per-kind exceptions, budget projection and skips, cheapest first, deep tests 3 runs, concurrency really parallel (barrier), cache pairs cold/warm, ctx skip, empty answer is no data, JSON validity, loads under `python3 -I` |
| `test_suite_store.py` | 37 | std-v1 storage and runner: one row per run and test (dedup), latest stable median, tok/W only for tok/s, power with its reason, run slot shared with benchmarks, miner paused and always resumed, unknown miner state never acted on, budget clamp, route payloads, i18n keys |
| `test_labels.py` | 15 | hardware labels: GPU/CPU name shortening (vendor words, generations, `w/`), installed RAM size, counted and mixed GPUs, the collector's placeholder is no label, config override and empty = automatic, a label is one resource, ties get a short tag (model number of a differing resource, then a short name, then a number), online engine as the source, removed machines leave the placeholders, apply_config stores trimmed non-empty overrides |

Requirements: Python ≥ 3.12, no external packages (stdlib + `engines.py` from the project root;
`tests/engines.py` registers one shared module instance, so start from the root).
All mocks bind to `127.0.0.1` on a free random port; no real engine host is needed.
`engines.TIMEOUT` is pinned (DT = 2.0 s) and the clock is faked between two polls, so rates are
exactly `advance / DT`. `ResourceWarning`s on stderr (unclosed sockets) are unittest noise.

Expected result: **308 tests, OK, 1 expectedFailure** (`test_prom.py`, `_finish`). An ERROR, a plain FAIL or an
Unexpected Success (marker outdated) must be reported. The three T1 adapter bugs that were pinned here as
expectedFailure are fixed now — the markers were removed when the patch was applied, so they must stay green.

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

Fixed by the patch that was prepared in finalpass2 (`/tmp/opencode/finalpass2/engines-t1-open.patch`) and applied
afterwards — the three markers were removed because the tests pass:

| Location | Test | What the fix does |
|----------|------|-------------------|
| `ttft_samples` | `test_requests_in_the_first_bucket_become_samples` | The first finite bucket was skipped (`lo is None -> continue`) and cumulative `le` counts were not differenced per bucket, so 3 requests under 0.1 s became 3 samples of 0.3 s (p95 too high). |
| `poll_triton` -> `fill_t1` | `test_triton_first_response_histogram_is_stored_in_seconds` | `nv_inference_first_response_histogram_ms` is milliseconds but was stored under the seconds key `ttft`; Triton's p95 was 1000x too high. Now scaled by 0.001. |
| `TTFT_KEY` | `test_ttft_key_is_defined_once` | The key literal was defined in engines.py and store.py; now one definition, reached through the seam. |

## History

The seven hard cases of the earlier 87-test run were all test or mock mistakes (inverted counter
scaling in `mock_engines.advance`, a `service="vllm"` placeholder in the TGI/Aphrodite tests, the
un-advanced Triton metrics mock, and a wrong assumption about detection without `/metrics`); they
were fixed in the tests, not in `engines.py`.
