# T1 — p95, context utilisation, GPU throttle reasons (P2 last block)

File ownership: `engines.py` (metrics extraction), `store.py` (rollup columns for p95),
`i18n/de.json`, `i18n/en.json`. Do not touch `index.html` / `config.html` — the UI for these
fields is a separate package. Read `health.py` and `alerts.py` first; they consume rollups and
must keep working unchanged.

## What to add

- **TTFT p95** per node over the history window, computed from stored samples (not from a single
  request). Rollup table needs a percentile-friendly column: store raw per-request TTFT samples in
  seconds plus count; compute p95 with stdlib only (`statistics.quantiles` or a manual sorted
  pick — no numpy).
- **Context utilisation**: `used / max_context` as a percentage, clamped to [0, 100] (same clamp
  rule as kv_usage — see tests/README.md). Source: engine status endpoint where available; if the
  engine does not report it, the field stays None and is not guessed.
- **GPU throttle reasons**: parse the reason flags from `/metrics` or nvidia-exporter fields where
  present; report as a list of short machine-readable codes (`hw`, `sw_power_cap`, `thermal`,
  `memory`, `none`). No shell, no nvidia-smi call from this package.

## Rules

- stdlib only, English comments, i18n keys in both files:
  `t1.ttft_p95`, `t1.context_util`, `t1.throttle`, `t1.no_data`.
- p95 needs at least N samples (configurable, default 20); below that the field is None with an
  i18n reason, so the UI can say "not enough data" instead of showing a single-sample number.
- Range switch stays as in H2 (`1h|24h|7d|30d`); p95 is computed per range, not globally.

## Verification before reporting

- `py_compile` all touched modules.
- Test run on port 18098 with a copy of the config (placeholder keys, never the production config,
  never restart `cluster-dashboard.service`, no miner start/stop, no sudo).
- Show: p95 over 30 synthetic samples matches a hand-computed value; clamp behaviour for context
  utilisation out of range; throttle codes for a mock with flags and one without.
- Existing suite must stay green: `python3 -m unittest discover tests` (86 tests, 1 expectedFailure).

Max 3 identical tool calls. No commit, no push. Answer with diff + verification transcript, no prose.
