# B1 — Benchmark (fixed prompt set, sequential, on demand, stored)

B1 was scored P3 in AUDIT-V2.md and never implemented. It is now required. The dependency H2
(SQLite history) is done, so B1 can be built on top of it.

File ownership: `bench.py` (new), `store.py` (benchmark tables + write path), `server.py`
(endpoint + runner), `i18n/de.json`, `i18n/en.json`. Do not touch `index.html` / `config.html` —
the UI for benchmarks is a separate package. Read `store.py`, `health.py`, `alerts.py` first; they
must keep working unchanged.

## Why it was deferred, and what must be respected anyway

AUDIT-V2.md line 186: running a benchmark on production engines steals inference time and triggers
miner-gate pauses; results are only comparable with fixed prompt, fixed max_tokens, temperature 0,
sequential runs and an idle engine. Those constraints are not dropped because the feature is now
wanted — they are the reason the numbers mean anything. So:

- **Sequential, one run at a time.** A single global lock; a second request while a benchmark runs
  gets 429 with an i18n reason, never a parallel run.
- **Fixed prompt set** defined in code (a small list of prompts), fixed `max_tokens`,
  `temperature: 0`. No random or user-typed prompts for the comparable path.
- **Idle check before each run**: if the engine reports requests in flight, the run is refused with
  an i18n reason (`bench.engine_busy`), not silently measured on a loaded engine.
- **No miner control, no sudo, no shell.** B1 does not start or stop anything. Miner-gate pauses
  caused by load are reported as a warning in the response, not acted on.

## What to add

- `bench.py`: run one prompt against one engine through the existing engine layer (reuse `engines.py`
  request path, no new HTTP client). Measure per run: TTFT, prefill tok/s, decode tok/s, total tokens,
  wall time, error. Standard library only, `urllib` or the existing adapter — no numpy, no new deps.
- **Storage**: benchmark runs are not telemetry samples, so they get their own tables in `store.py`:
  `bench_runs (id, ts, node_id, profile, prompt_hash, max_tokens, temperature, ttft_s, prefill_tok_s,
  decode_tok_s, tokens, wall_s, ok, error)` and `bench_best (node_id, profile, best_prefill_tok_s,
  best_decode_tok_s, runs, last_ts)`. Best values are stored separately from live telemetry and
  survive the retention prune — that is what makes them comparable over months. Use `PRAGMA table_info`
  + `ALTER TABLE` for existing DBs, same rule as the p95 column.
- **Endpoint** `GET /api/bench?node=<id>&profile=<name>` runs one sequential benchmark set; without a
  node it lists nodes with stored results. `GET /api/bench/history?node=&range=1h|24h|7d|30d` reads the
  stored runs through the same range switch as H2. Max 500 rows per response, same cap and same
  parameter binding as `/api/history`.
- **CSV export** of stored runs and bests: `GET /api/bench/export?node=&format=csv|json`. CSV header in
  English, values raw numbers, no formatting. This is the file that can be compared across machines.

## Rules

- stdlib only, English comments, i18n keys in both files: `bench.title`, `bench.run`, `bench.busy`,
  `bench.engine_busy`, `bench.no_data`, `bench.best_prefill`, `bench.best_decode`, `bench.runs`,
  `bench.export`, `bench.not_idle`.
- Comparable numbers require the same conditions: store `prompt_hash`, `max_tokens`, `temperature` with
  every run, so a comparison between runs that differ in these is refused with `bench.not_comparable`
  instead of silently mixing them.
- Benchmark runs must not be written into `samples` or the rollups — telemetry and benchmark are
  separate namespaces. Health states must not change because of a benchmark run.

## Verification before reporting

- `py_compile` all touched modules.
- Test run on port 18101 with a mock engine in `tests/mock_engines.py` (placeholder keys, never the
  production config, never restart `cluster-dashboard.service`, no miner start/stop, no sudo). Show:
  - one sequential run against the mock produces TTFT/prefill/decode and lands in `bench_runs`
  - a second request during a run gets 429 with `bench.busy`
  - a loaded engine (in_flight > 0) is refused with `bench.engine_busy`
  - best values survive a retention prune
  - mixing runs with different max_tokens reports `bench.not_comparable`
  - CSV export matches the stored rows exactly
- Existing suite must stay green: `python3 -m unittest discover tests` (110 tests, 1 expectedFailure).

Max 3 identical tool calls. No commit, no push. Answer with diff + verification transcript, no prose.
