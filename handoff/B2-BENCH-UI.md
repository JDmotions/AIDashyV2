# B2 — Benchmark UI (badges, range switch, benchmark page)

The benchmark engine (B1, `bench.py`) is a separate package and must not be touched here. This
package is only the display layer: `index.html`, `config.html`, `i18n.js`. Read `bench.py` and
`store.py` first for the response shape — do not change them.

File ownership: `index.html`, `config.html`, `i18n.js`. Do not touch any `.py` file, no handoff
files, no tests. i18n keys already exist in both files (`bench.*`, `hist.*`, `health.*`, `t1.*`) —
use them, do not invent new ones unless a key is genuinely missing; then add it to **both** files.

## What to add

- **Benchmark page** reachable from the existing page switcher: table of stored runs (node, profile,
  TTFT, prefill, decode, tokens, wall time, ok/error), best values per node+profile kept visibly
  separate from live telemetry, snapshot count by load if present. Use `GET /api/bench` and
  `GET /api/bench/history?node=&range=…`.
- **Range switch** `1h | 24h | 7d | 30d` using the existing `hist.range_*` keys; a click re-reads only
  the history endpoint, no full page reload.
- **Health badges** on each node card from `/api/all` → `health.nodes`: state as a small badge with the
  reason rendered through `T()` so it works in both languages (reason is `{key, params}` — fill the
  placeholders, do not print the raw key). Miner states use `miner.stuck`.
- **T1 fields** on the card: TTFT p95, context utilisation, throttle codes. When a value is None show
  `t1.no_data`, not an empty cell or a guessed number.
- **Export button** that calls `/api/bench/export?format=csv` and downloads the response as a file; no
  server-side state change.

## Rules

- XSS: existing `esc()` for every value inserted into HTML, delegation instead of inline handlers —
  same pattern as F1. No new inline `onclick`.
- Hidden-tab pause must keep working: polling stops when the tab is hidden, resumes on show. The
  benchmark page must not start a poll loop of its own; it reads what `/api/all` already provides.
- No new dependencies, no build step, no framework. Plain DOM as in the rest of `index.html`.
- Both languages: every visible string through `T()`/i18n keys. If a key is missing, add it to both
  `i18n/de.json` and `i18n/en.json` with identical placeholders.

## Verification before reporting

- Test run on port 18102 with a mock engine in `tests/mock_engines.py` (placeholder keys, never the
  production config, never restart `cluster-dashboard.service`, no miner start/stop, no sudo).
- Show: badges render for ok/degraded/stuck/offline with the reason text filled in both languages;
  p95 shows `t1.no_data` when below min samples; range switch re-reads history without reload; export
  downloads a CSV; hidden-tab pause still stops polling.
- Existing suite must stay green: `python3 -m unittest discover tests` (110 tests, 1 expectedFailure).
  If the i18n parity test fails because of a key added to one file only, fix it, do not skip the test.

Max 3 identical tool calls. No commit, no push. Answer with diff + verification transcript, no prose.
