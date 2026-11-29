# B3 — Insights (rule-based, from history only)

Depends on H2 (history) which is done. Read-only analysis package: `insights.py` (new), plus the
i18n files. Do not touch `bench.py`, `store.py`, `health.py`, `alerts.py`, `engines.py`, `index.html`,
`config.html`. If a rule needs a store function that does not exist, report it as a fund instead of
editing store.py.

File ownership: `insights.py` (new), `i18n/de.json`, `i18n/en.json`.

## What to add

Rule-based insights computed from stored history only — no ML, no thresholds invented from thin air.
Every rule states its window and its minimum sample count; below the minimum it returns None with an
i18n reason (`ins.insufficient_data`), not a number.

- **Trend per node** over the range switch: prefill and decode tok/s as median of the rollups, with the
  change against the previous window of the same size (percent). Report direction only when both windows
  have at least `MIN_N` points.
- **Degradation detection**: a node whose p95 TTFT in the current window is more than `P95_FACTOR` times
  its p95 in the previous window, with enough samples in both. Rule text as i18n key with placeholders.
- **Idle-vs-load split**: separate rollup buckets where `in_flight > 0` from buckets where it is zero, so
  a benchmark number and a live number are not averaged together. This is the point that makes B1
  comparable — report it as data, do not decide anything.
- **Retention honesty**: a window larger than raw retention can only use bucket averages; every insight
  must say whether its values came from raw samples or from rollups (`ins.from_rollup`).
- **No guessing**: if an engine reports nothing for a metric, the field stays None. Never fill with 0.

## Rules

- stdlib only, English comments, i18n keys in both files: `ins.title`, `ins.trend_prefill`,
  `ins.trend_decode`, `ins.degraded_p95`, `ins.idle_split`, `ins.from_rollup`, `ins.insufficient_data`,
  `ins.no_history`.
- Insights must not change health states or fire alerts. Read-only, no side effects, no writes to the DB.
- Endpoint `GET /api/insights?node=&range=…` in `server.py` — this is the one exception to the file
  ownership: only the route and the call to `insights.evaluate()`, nothing else in server.py. Guarded by
  try/except so a broken insights module cannot break the request path.

## Verification before reporting

- `py_compile` all touched modules.
- Test run on port 18103 with a mock engine in `tests/mock_engines.py` (placeholder keys, never the
  production config, never restart `cluster-dashboard.service`, no miner start/stop, no sudo). Show:
  - trend over two synthetic windows matches a hand-computed median and percent change
  - p95 degradation rule fires on a synthetic step and stays silent on noise
  - idle/load split separates the buckets correctly
  - a window larger than raw retention reports `ins.from_rollup`
  - below MIN_N the field is None with `ins.insufficient_data`
- Existing suite must stay green: `python3 -m unittest discover tests` (110 tests, 1 expectedFailure).

Max 3 identical tool calls. No commit, no push. Answer with diff + verification transcript, no prose.
