# Work package Q3 — unittest suite for the engine adapters

**Project:** AIdashy (vanilla Python stdlib dashboard). You work on a *copy* of the repo you were
given, branch `v2`. Reply with **patches/files only** — you never push.

## Hard rules
- Python 3 stdlib **only** (`unittest`, `http.server`, `threading`, `json`). No pytest.
- English comments.
- Create files **only under `tests/`** plus one line in `.gitignore` if you generate artifacts.
- **Do NOT edit `server.py` or `engines.py`.** If a test exposes a real bug there, write the test so
  it documents the bug, mark it `@unittest.expectedFailure` (NOT skip) with the bug in the reason,
  and report the bug separately with file+line.

## What to test (read the sources first — they are the spec)

### `engines.py` (~540 lines) — adapters + Prometheus helpers
Known landmarks: `parse_prom` (~83), `rates(node_id, counters)` (~131, counter-delta rate maths
incl. counter reset handling), `_prom_family`, `poll_llamacpp` (~228), `poll_tabbyapi` (~248),
`poll_vllm` (~298, shared with aphrodite via `pre=`), `poll_aphrodite` (~311), `poll_sglang` (~315),
plus pollers/detectors for: tgi, ollama, lmstudio, koboldcpp, triton, openai-compatible gateway.
There is a `blank()` function defining the node-schema the UI consumes.

A previous developer left a working mock-engine server you may use as a starting point:
`/tmp/opencode/cdp/mock_engines.py` (131 lines) — read it, copy it into `tests/mock_engines.py`
and extend it. If that file is not present on your machine, write the mocks from the pollers' code.

### `server.py` — only these pure parts (do not start the real server)
`parse_ports`, `scan_ports`, `enabled_engines` (locate by grep; import `server` with a temp cwd so
it does not touch a real `config.json` — check how it loads `CFG` at import time (~line 24) and
create a minimal `config.json` in a temp dir first, or import with `unittest.mock.patch` if that is
cleaner while staying stdlib).

## Required files
1. `tests/__init__.py` (may be empty)
2. `tests/mock_engines.py` — `ThreadingHTTPServer` mocks bound to `127.0.0.1` port 0 (random free),
   one instance per engine type: vllm, sglang, tgi, ollama, lmstudio, koboldcpp, tabbyapi, triton,
   openai, plus (a) an OpenAI-compatible gateway whose `/v1/models` lists **zero models** (must not
   be detected as an engine), (b) one engine requiring `Authorization: Bearer <key>` (wrong/no key →
   401, right key → data). Deterministic **monotonically increasing counters** (tokens, requests,
   queue) with a `advance(n)` method so rate tests are exact.
3. `tests/test_engines.py` — for every mock: detection (`detect()` → expected service; empty gateway
   → None); two successive `poll()` calls → assert parsed fields (model, context, busy/idle, rates
   match the counter advance, kv %, ttft where the adapter provides it) and the schema invariant:
   every returned node dict has all keys of `blank()`.
   Plus a counter-reset case: second sample with LOWER counters → no rate key for that counter, no exception.
4. `tests/test_prom.py` — `parse_prom` (labels, NaN/Inf skipped, empty text), `psum`/`pmean` if they
   exist, `rates()` maths with synthetic timestamps (coalescing window, reset), history `push_hist`
   or equivalent maxlen-60 behaviour if present.
5. `tests/test_server_misc.py` — `parse_ports` ("8080-8099,1234", "", "70000", "999-998", single),
   `enabled_engines` with enabled/disabled entries, `scan_ports` merge behaviour.
6. `tests/test_i18n_parity.py` — `i18n/de.json` and `i18n/en.json` (repo root): identical key sets;
   for every `{placeholder}` in a de value, the matching en value has the same placeholder name.
7. `tests/README.md` — how to run: `python3 -m unittest discover tests -v` (must work from repo root).

## Verification (run yourself, paste full output)
```
cd <repo>
python3 -m unittest discover tests -v 2>&1 | tail -30
```
All pass (or `expectedFailure` for documented real bugs). Report: files created, test count,
pass/expectedFailure counts, and the exact bug list (file+line+symptom) for anything you found in
`engines.py`/`server.py`.

## Deliverable
Full file contents (or a single unified diff) of everything under `tests/`, the unittest transcript,
and the bug report. No prose instead of code.
