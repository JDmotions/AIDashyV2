# H3 + H4 — rule-based health states + alerts (P2)

File ownership: new `health.py`, `alerts.py`, `server.py` (read-only exposure of health state in
`/api/all`), `i18n/de.json`, `i18n/en.json`. Do not touch `index.html` / `config.html`; the UI for
badges is a separate package. Depends on H1/H2 (`store.py`) being present — read its schema first.

## H3 — health states with reasons

Cards show values but do not judge. Add per-node state: `ok`, `degraded`, `stuck`, `offline`.

- Rules are explicit and small, no ML: rate zero while a request is in flight for > X s → `stuck`;
  non-finite or out-of-range metric (see the open `_finish` bug documented in tests/README.md) →
  `degraded`; engine answers but `/metrics` fails N times → `degraded`; no answer → `offline`.
- Each state carries a reason string built from i18n keys, so the UI can render it in both languages.
- States are computed from the history rollups, not from a single sample, to avoid flapping.

## H4 — alerts on transitions

- Alert only on transition into `stuck` / `offline`, not while the state stays; debounce with a
  configurable window (`alert_debounce_s`, default 120) and a minimum dwell time.
- Delivery through two hooks, both optional and stdlib-only: an HTTP webhook (POST JSON) and a
  local command hook (fixed executable path from config, arguments passed as a list, no shell).
  If neither is configured, alerts are recorded in the log only.
- Include "miner stuck": miner unit inactive while the dashboard expects it active → alert with the
  unit name. No sudo, no miner start/stop from this package — report only.

## Config keys (validate in apply_config, list in import_config)

`alert_webhook_url`, `alert_command`, `alert_debounce_s`. Empty defaults; invalid values rejected
with i18n error keys.

## i18n keys (both files)

`health.ok`, `health.degraded`, `health.stuck`, `health.offline`, `health.reason_stuck`,
`health.reason_metrics_gap`, `health.alert_sent`, `health.alert_failed`, `miner.stuck`.

## Verification before reporting

- `py_compile` all modules.
- Test run on port 18096 with a copy of the config in `/tmp/opencode/h3-test` (never the production
  config, never restart `cluster-dashboard.service`, no miner start/stop, no sudo).
- Show one transition per state with reason, and that a stable state does not re-alert.
- Webhook test against a local listener; command hook test with a script under `/tmp/opencode/h3-test`
  that writes to a file. No network beyond localhost.
- Existing suite must stay green: `python3 -m unittest discover tests` (86 tests, 1 expectedFailure).

Max 3 identical tool calls. No commit, no push. Answer with diff + verification transcript, no prose.
