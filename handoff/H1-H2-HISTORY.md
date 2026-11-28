# H1 + H2 — Background sampler + SQLite history (P2 foundation)

File ownership: `server.py` (sampler loop, storage module), new `store.py`, `i18n/de.json`,
`i18n/en.json`. Do not touch `index.html` / `config.html` (H3/H4 UI is a separate package).

## H1 — collect without viewers

Problem (W3): collection happens only while a browser polls, so history is empty after every
reload and alerts cannot fire when nobody is looking.

- A sampler thread runs independently of requests: `collect_all()` on the existing `poll_s`
  interval, guarded by a lock so request-time collection and the sampler do not race on `_STATE`
  / `_HIST`.
- Sampler writes to storage (H2), not to memory only. If storage is unavailable, keep the last
  in-memory snapshot and log one line via `log_error()`.
- Cost control: skip engines that are unreachable more than N consecutive times until the next
  rediscover; do not poll a node twice per interval.

## H2 — SQLite history (stdlib only)

- `sqlite3` with `check_same_thread=False` and one connection guarded by a lock; WAL mode.
- One table `samples(ts, node_id, key, value)` or a normalized wide table — your choice, justify in
  one sentence. Rollup table per minute/hour/day; retention 30 days (delete on write, not a cron).
- API: `GET /api/history?node=<id>&range=1h|24h|7d|30d` returns rollups for the range switch.
  Response stays small: max 500 points per node, aggregated.
- No new dependencies, no daemon, no external DB server.

## i18n keys (both files)

`hist.title`, `hist.range_1h`, `hist.range_24h`, `hist.range_7d`, `hist.range_30d`,
`hist.no_data`, `hist.storage_error`. English values in `en.json`, German in `de.json`, parity kept.

## Verification before reporting

- `py_compile` both modules.
- Test run on port 18096 with a copy of the config in `/tmp/opencode/h2-test` (never the production
  config, never restart `cluster-dashboard.service`, no miner start/stop, no sudo).
- Show: sampler writes rows for two mock nodes over 3 intervals; range switch returns rollups;
  retention delete works with a backdated row.
- Existing suite must stay green: `python3 -m unittest discover tests` (86 tests, 1 expectedFailure).

Max 3 identical tool calls. No commit, no push. Answer with diff + verification transcript, no prose.
