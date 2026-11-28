# AIdashy – Technical Audit & V2 Proposal

State reviewed: `main` @ `1997211` (2026-11-28). Based on the source code and on measurements on the
running instance, not on the README. **No code was changed for this report.**

---

## 1. Executive summary

AIdashy is a small, coherent, dependency-free tool (≈2,650 lines: `server.py` 1,169, `engines.py` 537,
`index.html` 505, `config.html` 190) that already does its core job well: auto-discovery, 3 own + 10
third-party engine types, GPU/CPU/RAM telemetry, miner control, i18n, mobile layout, config
export/import. It is **fast enough** (measured below) and does **not** need a rewrite or a framework.

What it lacks is not features on the screen, but three foundations:

1. **It only knows the present.** Data is collected only while a browser is polling; nothing is
   stored. No history, no trends, no alerts when nobody is looking.
2. **It does not judge.** Cards show values, but there is no health state ("degraded", "stuck",
   "miner should run but doesn't"). Failures are swallowed (22 bare `except Exception` in `server.py`).
3. **One real security hole** (verified): DNS rebinding. A malicious website opened by anyone on the
   LAN can read the full config *including secrets* and switch miners.

V2 = fix 3, add a background sampler + SQLite history (1), build a rule-based health/alert layer
on top (2), plus your pending wish: **custom backgrounds**. Everything else is optional.

---

## 2. Current architecture (verified map)

```
Browser (index.html / config.html, vanilla JS, i18n.js)
   │ GET /api/all every poll_s (2 s), full re-render of all cards
   ▼
server.py  (ThreadingHTTPServer, stdlib only)
   ├─ collect_all()      cached ≤1.5 s, ThreadPool over machines (≤64)
   │    └─ collect_machine → discover() (port scan, background re-scan, NEG cache 10 min)
   │         ├─ own engines: /health + /v1/status + /metrics (+ /api/savings)  → normalize()
   │         └─ third-party: engines.detect()/poll() → same node format, rates from Prometheus deltas
   │    └─ fill_hardware(): GPU data from own engine on same host, else bin/gpu-agent.py
   ├─ miners: systemd (sudo -n) or SSH commands, status cache 8 s
   ├─ config: GET/POST, export (± secrets), import (validated), rev conflict guard, change log
   ├─ auth: PBKDF2 login + HMAC cookie, required only for tunnel requests (Cf-Ray header)
   └─ screenshot: headless Chrome via bin/shot.mjs (CDP)
External, not in repo: miner-gate (inference proxy pausing miners), cloudflared tunnel.
```

Collection is **pull-on-demand**: no browser → no polling → no data, no history.

---

## 3. Strengths (keep as they are)

- **Zero dependencies**, one process, `python3 -I`, runs anywhere. This is the project's best property.
- **Auto-discovery** with background re-scan, negative cache, gateway/proxy suppression, rev guard.
- **Unified node format**: third-party adapters map into the same schema → UI needed almost no changes.
- **Request coalescing**: several browsers cost one collection round.
- **Secret handling is deliberate**: masked keys, export without secrets by default, secrets export
  LAN-only, login never imported, miner commands not importable via tunnel, 0600 files.
- **UI**: dense but readable, mobile tabs, landscape mode, themes, i18n, full-page screenshot.

## 4. Existing features – do not re-propose

Engine support (Maya, Basalt, Strata, llama.cpp, vLLM, SGLang, TGI, TabbyAPI, Ollama, LM Studio,
KoboldCpp, Triton, Aphrodite, generic OpenAI); per-GPU util/VRAM/power/temp/PCIe; CPU/RAM/SSD;
live tok/s, prefill, queue, KV cache %, mean TTFT (vLLM/SGLang); token/request totals; all-time peaks
(`peaks.json`); comparison table; recent requests (own engines); 60-sample sparklines; miner status +
switch + "paused" detection; "LLM idle but GPU busy" warning; GPU agent; config export/import;
multi-language; demo mode; screenshot; watchdog templates.

---

## 5. Technical weaknesses (ranked)

| # | Weakness | Severity |
|---|---|---|
| W1 | **DNS rebinding**: `Host` header is never checked; CSRF check compares `Origin` with `Host`, which an attacker controls after rebinding. Verified: `Host: evil.example` → `GET /api/config/export?secrets=1` = **200**; miner `POST` passes the origin check. | **critical** |
| W2 | LAN is fully unauthenticated (config, secrets export, miner switch, screenshot/Chrome spawn). Fine for a trusted LAN, but there is no documented way to require login on the LAN too (`require_for` supports it, undocumented). | medium |
| W3 | No persistence, collection only while viewed → no history, no alerts, sparklines of third-party engines start empty after every reload. | high (functional) |
| W4 | Silent failures: 22 `except Exception` in `server.py` without logging; a node shows "offline" with a raw exception text, the cause is lost. | medium |
| W5 | No tests. Engine detection and Prometheus parsing are exactly the parts that break with upstream version changes. A mock engine harness already exists (used during development, not in repo). | medium |
| W6 | Miner-gate lives outside the repo and failed once to resume (`rc=1`, miner stopped 5 min). The dashboard cannot tell "paused on purpose" from "stuck stopped". | medium |
| W7 | `server.py` mixes HTTP, auth, miners, discovery, config in one file. | cosmetic – **leave it** until it actually hurts |

## 6. Performance (measured, live instance)

| Metric | Value |
|---|---|
| `/api/all` (cached) | 1–8 ms |
| Payload | ~10 KB per poll (3 engines) |
| Server RSS / CPU | 43 MB / 1.9 % (2 d 21 h uptime) |
| Discovery round | 7–200 ms, in background; never blocks the UI |

**No optimisation needed.** Two cheap improvements with real benefit:
- **Pause polling in hidden tabs** (`visibilitychange`; currently 0 handlers) – phones/tunnel.
- **gzip for `/api/all`** – ~10 KB every 2 s ≈ 18 MB/h on mobile via tunnel; JSON compresses ~80 %.

WebSockets/SSE: **not worth it** at this data rate.

## 7. Monitoring & telemetry

| Metric | Status |
|---|---|
| GPU util/VRAM/power/temp, CPU, RAM, tok/s, prefill, queue, KV %, mean TTFT, totals, model/context/quant | **available** |
| TTFT p50/p95 (histogram buckets vLLM/SGLang) | easy |
| Context utilisation (own engines: live prompt / context) | easy |
| GPU throttle reasons + SM clock (`nvidia-smi clocks_throttle_reasons`) – explains "slower than usual" | easy (agent + own engines' agent fields) |
| Network throughput per host (`/proc/net/dev` in GPU agent) | easy, low value – optional |
| Ollama / LM Studio throughput | hard (needs proxy) – **skip** |
| Per-process VRAM attribution on Windows | hard – **skip** |
| Per-token latency histograms in UI | not worth it |

## 8. Security & reliability

1. **W1 fix (must):** `Host` allow-list = configured bind IPs, `localhost`, `127.0.0.1`, machine
   hostname, tunnel hostname(s), plus optional `allowed_hosts` in config; reject others with 421.
   Also require `Origin` (or `Sec-Fetch-Site: same-origin`) for all state-changing requests.
2. **W2:** document `auth.require_for: "all"`; add a LAN read-only option later only if needed.
3. **Screenshot endpoint** spawns Chrome unauthenticated on LAN – serialised already; add a 1/10 s rate limit.
4. **GPU agent**: unauthenticated, read-only, binds `0.0.0.0` – acceptable; document `--bind <lan-ip>`.
5. **Tunnel detection by `Cf-Ray`**: spoofing it only makes a request *stricter* – no risk.
6. **Reliability:** per-node `last_error` + timestamp + error counter in the payload and a rotating
   `dashboard.log` (W4). Miner "expected running, stopped > N min" detection (W6).

## 9. UI/UX (small, targeted)

- **Health badge** in each card header (replaces the plain dot) with the *reason* on hover/tap.
- **Stale data**: when `/api/all` fails, keep the last values but grey them out + "x s old".
- **Readable errors**: map common exceptions ("Connection refused", timeout, 401) to i18n texts.
- **History range switch** on sparklines (live / 1 h / 24 h) once history exists.
- **Custom backgrounds** (your request): see feature F1.
- No redesign.

---

## 10. Feature evaluation

Scores 1–10. For *effort, complexity, maintenance*: **higher = cheaper/simpler** (so all columns read "higher is better").

| ID | Feature | Benefit | Feasible | Effort | Complexity | Maint. | Strategic | Prio |
|---|---|---|---|---|---|---|---|---|
| S1 | Host allow-list + strict Origin (W1) | 9 | 10 | 9 | 9 | 10 | 9 | **P1** |
| F1 | Custom backgrounds (upload image / own gradients) | 7 | 10 | 8 | 8 | 9 | 5 | **P1** |
| Q1 | Hidden-tab pause + gzip | 6 | 10 | 10 | 10 | 10 | 4 | **P1** |
| Q2 | Error visibility: `last_error`, log, readable messages | 7 | 10 | 8 | 9 | 9 | 6 | **P1** |
| Q3 | Tests: Prometheus parser + detection against mock engines | 6 | 10 | 8 | 9 | 8 | 7 | **P1** |
| H1 | Background sampler (collect without viewers) | 8 | 9 | 8 | 7 | 8 | 9 | **P2** |
| H2 | SQLite history (stdlib), rollups, 30 d retention, range switch | 8 | 9 | 6 | 6 | 7 | 9 | **P2** |
| H3 | Rule-based health states + reasons | 9 | 9 | 7 | 7 | 7 | 9 | **P2** |
| H4 | Alerts (webhook / command hook, debounced) on health transitions incl. miner stuck | 8 | 9 | 7 | 7 | 7 | 8 | **P2** |
| T1 | TTFT p95, context utilisation, GPU throttle reasons | 6 | 8 | 7 | 7 | 7 | 6 | **P2** |
| I1 | Insights (rule-based, from history only) | 6 | 7 | 6 | 6 | 6 | 7 | **P3** |
| B1 | Benchmark (fixed prompt set, sequential, on demand, stored) | 6 | 7 | 5 | 5 | 6 | 6 | **P3** |
| M1 | Move miner-gate into repo as optional component | 5 | 8 | 5 | 6 | 6 | 5 | **P3** |
| R1 | Framework migration (React/Vue), build step | 2 | 8 | 2 | 2 | 2 | 2 | **P4** |
| R2 | Prometheus/Grafana/InfluxDB stack | 3 | 8 | 3 | 3 | 3 | 3 | **P4** |
| R3 | ML anomaly detection | 2 | 5 | 3 | 2 | 2 | 3 | **P4** |
| R4 | Scheduling / load balancing / model placement | 3 | 4 | 2 | 1 | 2 | 3 | **P4** |
| R5 | WebSockets/SSE | 2 | 9 | 6 | 6 | 6 | 2 | **P4** |
| R6 | Multi-user / roles | 2 | 8 | 4 | 4 | 4 | 2 | **P4** |

### Key feature notes

**F1 Custom backgrounds** – Problem: only 3 built-in styles. Implementation: `backgrounds/`
(git-ignored) for uploaded images; upload in `/config` (PNG/JPG/WebP, ≤8 MB, type check by magic bytes,
random file name), served via `/bg/<name>` (whitelist, no path traversal); optional custom gradients as
CSS stops in config. The style button cycles *built-ins + custom*; choice per browser (as now).
Existing milk-glass CSS is reused unchanged. Effort ≈ 3–4 h. Risk: none beyond file upload validation.

**H1+H2 History** – Problem: no trends, no alerts, empty sparklines after reload. Implementation: one
daemon thread calling the existing `collect_all()` every 10 s (cache shared with browsers, so no extra
load while viewed); stdlib `sqlite3`, one table `samples(ts, node_id, metric, value)` + 1-min rollups,
raw 24 h / rollup 30 d → estimated <50 MB for 10 engines. `/api/history?node=&metric=&range=`.
Effort ≈ 1–1.5 days. Disadvantage: a writer thread; keep it optional (`history: {enabled}`).

**H3 Health** – rules, each with a reason string (i18n):
*Offline* (unreachable / auth error), *Error* (discovered but polling fails ≥3×),
*Degraded* (VRAM > 98 % **and** queue > 0; GPU temp > 85 °C; throttling; tok/s < 50 % of the node's own
7-day median for the same model while busy; GPU agent missing for a third-party engine),
*Idle* / *Healthy*. Miner: *expected running* (switch on, no pause flag, no gate pause) but stopped > 5 min.
Statistics = medians from H2, no ML. Effort ≈ 1 day.

**H4 Alerts** – transitions only, debounce 2 polls, cooldown 30 min; channels: generic webhook URL and/or
a local command (e.g. `sendmail`). Effort ≈ 0.5 day.

**B1 Benchmark** – deliberately P3: running it on production engines steals inference time and
*triggers miner-gate pauses*; results are only comparable with fixed prompt, fixed max_tokens,
temperature 0, sequential runs and an idle engine. Worth it only when you actually compare quants/engines.

## 11. Roadmap

| Phase | Item | Effort | Depends on | Complexity | Benefit |
|---|---|---|---|---|---|
| **1 Quick wins** | S1 Host allow-list + Origin | 2 h | – | low | closes verified hole |
| | F1 Custom backgrounds | 3–4 h | – | low | your request |
| | Q1 Hidden-tab pause + gzip | 1 h | – | low | mobile/tunnel traffic |
| | Q2 Error visibility | 3 h | – | low | diagnosability |
| | Q3 Tests (stdlib `unittest`, mock engines) | 3 h | – | low | protects adapters |
| **2 Enhancements** | H1 Background sampler | 3 h | – | low | basis for H2–H4 |
| | H2 SQLite history + range switch | 1–1.5 d | H1 | medium | trends |
| | H3 Health states + reasons | 1 d | H2 (medians), works without with fixed thresholds | medium | diagnosis |
| | H4 Alerts | 0.5 d | H3 | low | unattended operation |
| | T1 TTFT p95, context %, throttle reasons | 0.5 d | – | low | explains slowdowns |
| **3 Strategic** | I1 Insights | 1 d | H2 | medium | only with enough history |
| | B1 Benchmark | 1.5 d | H2 | medium | engine/quant comparison |
| | M1 Miner-gate into repo | 1 d | – | medium | one place for miner logic |
| **4 Rejected** | R1–R6 | – | – | – | complexity without benefit |

## 12. Quick wins
S1, F1, Q1, Q2, Q3 – together ≈ 1.5 days, no new dependencies, no change to existing workflows.

## 13. Strategic features
History → Health → Alerts is the one chain worth building; Insights and Benchmark only on top of it.

## 14. Not recommended
Framework migration, external TSDB/Grafana, ML anomaly detection, scheduling, WebSockets, multi-user,
mandatory Docker. Also: splitting `server.py` into packages before it causes real problems.

## 15. Top five
1. **S1** – close the DNS-rebinding hole (verified, critical, 2 h).
2. **H1+H2** – background sampler + SQLite history (the missing foundation).
3. **H3+H4** – health states with reasons + alerts, including "miner stuck".
4. **F1** – custom backgrounds.
5. **Q2+Q3** – error visibility and adapter tests.

## Honest assessment
AIdashy is a **good, compact project that needs incremental development, not architectural change.**
The pull-on-demand design is the only architectural limit, and it is lifted by adding one background
thread – not by restructuring. Fix the rebinding issue first; then history + health turn a live view
into an infrastructure monitor. Everything beyond that should wait for a concrete need.
