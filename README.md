# AIdashy

🇬🇧 English · 🇩🇪 [Deutsch](README.de.md)

A configurable dashboard for multiple different AI models. For the start, Strata, Project Maya and Basalt are included.

Telemetry for several LLM servers on the LAN: load, VRAM, power, throughput, recent requests and
optional GPU-miner control. A single Python process without dependencies (standard library only).

V2 adds what V1 could not do because collection only ran while a browser was open: a background
sampler that writes history to SQLite, health states with reasons, transition alerts, and percentile
metrics instead of moment values.

<p align="center">
  <img src="docs/screenshot-desktop.png" alt="AIdashy – desktop view" width="80%">
</p>

<p align="center">
  <img src="docs/screenshot-mobile.png" alt="AIdashy – mobile view" width="26%">
  <img src="docs/screenshot-config-mobile.png" alt="AIdashy – configuration on mobile" width="26%">
</p>

<p align="center">
  <img src="docs/screenshot-config.png" alt="AIdashy – configuration page" width="80%">
</p>

<p align="center">
  <img src="docs/screenshot-benchmark.png" alt="AIdashy – benchmark page" width="40%">
</p>

Screenshots taken from a live instance on the LAN (3 machines, 4 GPUs). The health badges show
`ok`/`stuck` with the reason; `no value (the engine does not report it)` is what the dashboard shows
when an engine reports nothing for a field — it never fills a gap with a guess. The benchmark page is
empty here because no run has been executed yet: benchmarks are stored separately from live telemetry
and only appear after a run against an idle engine.

## Setting up a new system

```bash
git clone https://github.com/JDmotions/AIDashyV2.git <DASHBOARD_DIR> && cd <DASHBOARD_DIR>
python3 server.py            # <DASHBOARD_DIR> = any folder you like; creates config.json from config.default.json, listens on :8095
```

Then open `http://<machine>:8095/config` in a browser and enter:

- **Machines** (IP, name, role) – engines are found automatically by port scan (`scan_ports`). Optional
  **labels** per machine for GPU, CPU and RAM: each graph is labelled with its own resource (VRAM and GPU power
  with "2× RTX 3090", CPU with "i9-9900K", RAM with "128 GB") instead of the machine name, which stays in the
  tooltip. Empty fields are derived from the hardware the machine reports (vendor words dropped, identical cards
  counted, RAM rounded to the installed module size); the field shows the derived value as its placeholder.
  A label is always one resource; machines that share one ("96 GB" twice) get a short grey tag next to it -
  the model number of a resource that differs ("5090"), else a short name or a number.
- **API keys** or key files of the engines
- **Engines** (display name, colour, UI path per service type)
- **Other engines (detection)** – which third-party engines to look for (see below)

Alternatively load an exported configuration via **⇧ Import**.

### As a service (systemd, user)

```bash
mkdir -p ~/.config/systemd/user
for f in deploy/*.service; do sed "s#<DASHBOARD_DIR>#$PWD#g" "$f" > ~/.config/systemd/user/$(basename "$f"); done
systemctl --user daemon-reload
systemctl --user enable --now cluster-dashboard.service
loginctl enable-linger $USER          # keeps running without a login session
```

### Remote access (optional)

1. Create a login: `python3 server.py --set-password USER`, then restart the service
2. Put `cloudflared` into `bin/` ([releases](https://github.com/cloudflare/cloudflared/releases))
3. `systemctl --user enable --now cluster-dashboard-tunnel.service` – the URL is written to `tunnel.url`
4. Optional e-mail on a new URL: create `tunnel.env` with `MAIL_CMD=sendmail` and `MAIL_PREFIX="…"`

No login is needed on the LAN; via the tunnel it is always required.

## Other engines

Besides its own engines (Maya, Basalt, Strata) the dashboard detects these engines during the
port scan and shows each as its own card (`engines.py`):

| Engine | Detected via | What is shown | Requirement |
|---|---|---|---|
| llama.cpp (`llama-server`) | `/props` | model, context, slots, running/deferred requests, prefill/decode tok/s, token totals | rates and totals only with `--metrics` |
| vLLM | `/metrics` (`vllm:`) | running/waiting, KV cache %, prefix-cache hits, mean TTFT, tok/s, token and request totals | – |
| SGLang | `/get_server_info` | running/queued, KV usage, cache hit rate, tok/s, TTFT | metrics only with `--enable-metrics` |
| Hugging Face TGI | `/info` | batch/queue, tok/s, token totals, mean time per token | – |
| TabbyAPI (ExLlama) | `/.well-known/serviceinfo` | like llama.cpp, plus cached prompt tokens | `/metrics` with `network.enable_metrics: true`; API key in the configuration |
| Ollama | `/api/version` + `/api/tags` | loaded models, context, quantisation, VRAM | `OLLAMA_HOST=0.0.0.0` (otherwise localhost only); no throughput figures |
| LM Studio | `/api/v0/models` | loaded model, context, quantisation | enable serving on the local network; no throughput figures |
| KoboldCpp | `/api/extra/version` | model, context, last decode tok/s, number of generations | – |
| NVIDIA Triton | `/v2` | requests, queue, GPU data (metrics port 8002) | – |
| Aphrodite | `/metrics` (`aphrodite:`) | like vLLM | – |
| any OpenAI API | `/v1/models` with models | model list | – |

Which engines are searched for is set in the separate configuration step **Other engines
(detection)** under `/config`: one checkbox per engine plus its ports (pre-filled with the default
ports). The dashboard scans `scan_ports` (own engines) plus the ports of the ticked engines; if
nothing is ticked, only the own engines are searched. In `config.json` this is the `engines` section.

- Ports that answer but are not an engine are not probed again for 10 minutes.
- Gateways/proxies (`/health` with `backends`, or `service` containing gateway/proxy/router) and
  OpenAI endpoints whose model is already served by a detected engine get no card of their own.
- Discovery runs in the background and never holds up the display.

The table is based on the engines' documentation. Tested against real servers: llama.cpp
(`llama-server`) and LM Studio; the others against replayed responses in the documented format.
Ollama and LM Studio expose no counters – throughput could only be measured through a proxy.

### GPU data for third-party engines

Third-party engines report no hardware. The dashboard takes the values from an own engine server
on the same machine (note "Hardware: Maya" on the card). If there is none, the GPU agent
`bin/gpu-agent.py` provides them (single file, standard library only, needs `nvidia-smi`):

```bash
python3 bin/gpu-agent.py --port 9835          # Linux and Windows
sed "s#<DASHBOARD_DIR>#$PWD#g" deploy/gpu-agent.service > ~/.config/systemd/user/gpu-agent.service
systemctl --user daemon-reload && systemctl --user enable --now gpu-agent.service
```

The dashboard queries it automatically on port 9835 (`gpu_agent_port` in `config.json`).
On Windows start `pythonw gpu-agent.py` at logon, e.g. with a scheduled task.

## History and the background sampler

V1 only collected data while a browser was open, so nothing survived a reload and no benchmark was
possible. V2 collects on the `poll_s` interval in its own thread whether anyone is watching or not,
and stores every sample in SQLite (`history.db`, next to `config.json`).

- **Tables**: `samples` (one row per poll and metric) plus `rollups` per minute/hour/day. The narrow
  shape is deliberate: a node reports only the metrics it actually has, so a wide table would need one
  NULL column per metric and a migration for every new key.
- **Retention** runs at write time (every `check_writes` writes), never as a cron: raw rows live 24 h,
  rollups 30 d. Both are configurable in the `history` section of `config.json`.
- **Range switch** `1h | 24h | 7d | 30d` over `GET /api/history?node=<id>&range=…`, at most 500 points
  per node; the finest level that stays inside the cap is chosen automatically. An unknown range falls
  back to 1h instead of erroring, so an old link keeps working.
- **Cost control**: a host that fails `SKIP_AFTER` rounds in a row is not polled until the next
  `rediscover_s` window. A round where it answers clears the counter. The cache is deliberately the
  last known truth — the gate is a cost decision of the sampler round, not a property of the data.

## Percentiles, context utilisation, throttle reasons

Moment values are not usable for a latency claim, so V2 computes them from stored samples:

- **TTFT p95** per node over the selected range, nearest rank, standard library only. It needs at
  least `P95_MIN_N` samples (default 20); below that the field stays None with an i18n reason, so the
  UI can say "not enough data" instead of showing a single-sample number. p95 is computed per range,
  not globally. The rollup table carries one nullable `p95` column — `n/avg/vmin/vmax` cannot hold a
  percentile because a percentile needs the values, not a running aggregate.
- **Context utilisation** as a percentage, clamped to [0, 100] with the same rule as `kv_usage`. If the
  engine does not report it, the field stays None and is not guessed.
- **GPU throttle reasons** as short machine-readable codes: `hw`, `sw_power_cap`, `thermal`, `memory`,
  `none`. Read from the metrics fields where present; no shell, no `nvidia-smi` call.

## Health states and alerts

States come from a trailing window (120 s), never from a single sample, with a minimum count **and**
span for every non-ok state — otherwise one failed poll flips the UI. Rules in `health.py`:

| State | Rule |
|---|---|
| `offline` | no answer in `OFFLINE_N` samples with span |
| `degraded` | out-of-range or non-finite metric in `BAD_N` samples with span; or engine answers but metrics are missing `METRICS_GAP_N` rounds in a row |
| `stuck` | rate zero while a request is in flight for more than `STUCK_AFTER_S` |
| `ok` | none of the above |

Miners are only reported, never controlled by this package (`miner.stuck`).

`alerts.py` fires on a **transition** into `stuck` or `offline`, not on a stable state: one alert per
episode, a debounce window (default 120 s) and a minimum dwell (5–30 s). The first observation of an
object only sets the baseline and never alerts, so a node that is already offline at startup does not
alarm. Recovery does not alert. Delivery is optional on both paths — `alert_webhook_url` (http/https,
urllib POST, 5 s timeout) or `alert_command` (absolute executable path, called as an argument list,
never a shell). Without a hook the alert is only logged. Delivery runs in a daemon thread so `/api/all`
is never delayed.

Health evaluation runs when `/api/all` is polled: without a client polling, no alerts are produced.

## Security (V2)

- **Host allow-list** (`allowed_hosts` in `config.json`) against DNS rebinding: a foreign Host header
  gets 421. Empty means all hosts as before.
- **Origin check on GET and POST**: fetch/XHR send an Origin, a form GET does not — so the check is on
  both routes, and no Origin stays accepted.
- gzip only when the client asks for it (`q > 0`), `q=0` is respected.
- Error log rotates at 1 MB with a lock; test runs with `--config` write into their own folder, not
  into the repo.
- **Hide IPs** masks every address on the page - card lines, miner and health reasons, gate and benchmark
  errors - and the wallet value; server-side screenshots always mask the wallet.

## Languages

UI, configuration, login and server messages are translated (German, English).
Switch with `🌐` at the top; the choice is stored in the browser, `?lang=en` forces a language.
Without a choice the browser language is used, otherwise English.

Texts live in `i18n/<code>.json` (flat, `"key": "Text with {placeholder}"`).
New language: copy `i18n/en.json`, e.g. to `i18n/fr.json`, adjust `_meta.name`/`_meta.locale`
and translate – it appears in the switcher automatically. Missing keys fall back to English.

## Exporting the configuration

Under `/config`:

| Button | Contents |
|---|---|
| ⇩ Export | everything except API keys and login – to share or use as a template |
| ⇩ Export + secrets | complete incl. keys and password hash – LAN only, treat it like a password |
| ⇧ Import | applies an export file; missing keys are kept, the login is never overwritten, miner commands only from the LAN |

SSH keys (`keys/`) are never part of an export and must be copied separately.

## Wallet balance (optional)

On the config page, under **Wallet**, you can enter your miner address. The dashboard then shows a tile with the
total of your coins and its current value: EUR when the UI is in German, USD in English. The total is the wallet
balance on the chain (from a block explorer) plus what the pool still owes; the tooltip splits it and shows what
has been paid out so far, the price and how old the data is. Defaults: HeroMiners
(`https://pearl.herominers.com/api`, endpoints `stats` and `stats_address`), the explorer API of
pearlchain.live (`https://pearlchain.live/api/explorer`, balance in base units of 1e8, checked against the
official explorer) and the CoinGecko coin id `pearl-2`; all three can be changed, an empty explorer API turns
the chain source off.

- The address is sent to the pool and the explorer only. CoinGecko receives the coin id, nothing else.
- If one part of the total is missing, no total is shown (a smaller sum must not look complete).
- Both sources are fetched in the background every 5 minutes; a slow source never delays the page.
- A source that does not answer shows "–" and its reason, never an estimated value. The last good value is kept
  with its own timestamp.
- The address never appears in `/api/all` (masked form only, hidden with "Hide IPs"), and the tile is hidden in
  demo mode.

## GPU modes (optional)

Some machines run one of several model sets on the same GPUs - for example a crosscheck model **or** two
instances of another model behind a load balancer. Both need every card, so only one runs at a time. With GPU modes
the dashboard shows a "GPU mode" bar above the cards with the active mode and one button per mode.

Set it up on the config page under **GPU modes**, per machine:

| Field | Meaning |
|---|---|
| Machine | host or IP, as in the machine list |
| Status command | prints a line like `modus=<ID>` (or `modus=off`); run every few seconds, must be quick |
| Status pattern | optional regular expression with one group, default `modus=(\S+)` |
| SSH | optional user and key (path relative to the dashboard folder): the commands then run on that machine; empty = on the dashboard machine as the dashboard user |
| Modes | at least two: ID (`a-z 0-9 - _`), label, switch command |
| Unload command | optional: stops everything and frees the GPUs (e.g. to use the PC for something else); adds an "Unload" button, and one mode is then enough |

The switch command should stop the other side, start its own and return only when it is ready (at most 25 min);
its exit code decides success. Commands are written as one line, split like a shell line and run **without a
shell**. They can only be changed from the LAN: through the tunnel the section is read-only and shows no
commands, and an import through the tunnel skips it. Every switch is written to `mode-actions.log`.

## Miner control (optional)

The dashboard can show one GPU miner per machine (hashrate, shares, temperature) and start/stop it
with a switch. It is designed for SRBMiner-MULTI with its API enabled
(`--api-enable --api-port 21550`); other miners work as long as start, stop and status can be
expressed as commands.

Miners are configured in the `miners` section of `config.json` (not in the web UI, because these
entries execute commands). The key is the IP from `machines`.

Everything miner-related (miner box, "miners active" tile, gate section on the config page) stays hidden
until a configured miner has been **detected** - it answered with a usable state at least once since the
dashboard started (running, off, paused or starting). Detection is sticky, so one SSH hiccup does not make
the controls disappear; a machine without a miner shows nothing miner-related at all.

Placeholders used below – replace them with your own folders:

| Placeholder | Meaning |
|---|---|
| `<MINER_DIR>` | folder of the miner (where `Miner` / `Miner.exe` lives) |
| `<STATE_DIR>` | folder for the watchdog's pause file, counter and log (Windows default `C:\ProgramData\miner`, Linux `/run`) |
| `<DASHBOARD_DIR>` | folder where AIdashy is cloned |

### Linux machine running the dashboard (`kind: systemd`)

```json
"miners": {
  "192.168.0.10": { "kind": "systemd", "unit": "miner.service", "api": "http://127.0.0.1:21550/" }
}
```

1. Set the miner up as a systemd unit: template `deploy/miner/linux/miner.service.example`.
   Run it as a normal user (`User=`) – then a proxy such as miner-gate can pause it with SIGSTOP,
   and the dashboard shows "paused".
2. Allow the dashboard user to switch exactly this unit: `deploy/miner/linux/sudoers.example`
   into `/etc/sudoers.d/` (with `visudo -f`). The dashboard calls `sudo -n /usr/bin/systemctl start|stop <unit>`.
3. Status comes from the miner API (`api`) and `systemctl is-active`.

### Remote machines via SSH (`kind: ssh`, Windows or Linux)

```json
"miners": {
  "192.168.0.20": {
    "kind": "ssh", "user": "miner", "key": "keys/miner_ed25519",
    "start":  "del /q \"<STATE_DIR>\\paused.flag\" 2>nul & schtasks /run /tn MinerStart",
    "stop":   "type nul > \"<STATE_DIR>\\paused.flag\" & taskkill /im Miner.exe /f",
    "status": "tasklist /FI \"IMAGENAME eq Miner.exe\" /NH & curl.exe -s -m 3 http://127.0.0.1:21550/",
    "process": "SRBMiner-MULTI.exe"
  }
}
```

- **SSH access:** create a key pair (`ssh-keygen -t ed25519 -f keys/miner_ed25519 -N ""`) and add the
  public part on the target. Windows: enable the OpenSSH server (Settings → Optional features), put
  the key into `C:\Users\<user>\.ssh\authorized_keys`, for administrators into
  `C:\ProgramData\ssh\administrators_authorized_keys` instead.
- **Commands** run in `cmd.exe` on Windows. `status` must print the process name (`process`) while
  the miner runs; if JSON from the miner API follows, the dashboard shows hashrate and shares.
- **Start via a scheduled task:** GPU miners must run in the logged-in user session, not in the SSH
  session. That is why `start` triggers a task (`schtasks /run`) set to "run only when the user is
  logged on". Create it with `deploy/miner/windows/install-miner-tasks.ps1` (see below).
- **Pause file:** `stop` creates `paused.flag`, `start` deletes it. This tells the watchdog that the
  miner is off on purpose (dashboard switch or miner-gate), so it does not restart it.

`"enabled": false` and `"note": "…"` hide a miner or show a note instead of the switch.

### Miner gate (optional, off by default)

The gate pauses the miner on a machine while an engine on that machine is working, and resumes it after a
continuous idle window - so inference gets the full GPU and mining uses the idle time.

```json
"gate": { "enabled": true, "resume_after_s": 60, "pause_flag": "/run/miner.paused" }
```

- **Pause:** as soon as an engine on the machine has a request in flight (decided once per machine per
  sampler round, over all its engines).
- **Resume:** after `resume_after_s` of continuous idle (10–3600 s). A request in between restarts the window.
- **How a miner is paused** depends on its kind: `systemd` miners get `SIGSTOP`/`SIGCONT` for the process
  named in `"process"` (same user as the dashboard, no sudo; without a name nothing is guessed and the gate
  reports `no_name`); `ssh` miners run their own `"pause"`/`"resume"` commands, or - when those are missing -
  their `stop`/`start` commands, with a resume window of at least 300 s (restart cost, rig watchdog limit).
- The gate only resumes miners it paused itself, never pauses a miner that is not running, gives way to the
  dashboard switch (a manual start/stop makes it forget the machine) and never overrides `pause_flag`.
- Which miners it holds paused survives a dashboard restart (`gate-state.json` next to the config). When the
  gate is switched off, or a held miner is disabled or removed from the config, it is resumed.
- The miner box shows the gate state and the last failed action with its reason.

Limit: a stop done on the rig itself (outside the dashboard) is not seen; the idle window may start that
miner again. A request that bypasses every engine the dashboard polls cannot pause anything.

### Watchdogs

A watchdog restarts the miner when it crashes or hangs (process running, but API silent or hashrate
0). It leaves the miner alone when it was stopped or paused on purpose.

**Linux** (`deploy/miner/linux/`):

```bash
sudo install -m 755 miner-watchdog.sh /usr/local/sbin/
sudo cp miner-watchdog.service miner-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now miner-watchdog.timer
journalctl -t miner-watchdog          # what it did
```

- Crashes are already handled by `Restart=on-failure` of the miner unit; the timer checks the API every 2 min.
- Restart after 3 bad checks in a row, never within the first 180 s after a start.
- No action if the unit is stopped, the process is paused (SIGSTOP) or `/run/miner.paused` (`PAUSE_FLAG`) exists.
- Tunable via `Environment=` in `miner-watchdog.service`: `UNIT`, `API`, `GRACE`, `MAX_BAD`, `PAUSE_FLAG`.

**Windows** (`deploy/miner/windows/`, PowerShell as administrator, as the user the miner should run as):

```powershell
powershell -ExecutionPolicy Bypass -File install-miner-tasks.ps1 `
  -MinerExe "<MINER_DIR>\Miner.exe" `
  -MinerArgs "--algorithm <algo> --pool <pool:port> --wallet <wallet> --api-enable --api-port 21550"
```

- Creates `MinerStart` (at logon, in the user session, restart on failure, never twice) and
  `MinerWatchdog` (every 2 min, hidden).
- Instead of the exe, `-MinerExe` can also be your own launcher or a `.bat`.
- Watchdog: starts `MinerStart` if the process is missing; kills and restarts after 3 checks without
  hashrate. Does nothing while `<STATE_DIR>\paused.flag` exists.
  Log: `<STATE_DIR>\watchdog.log`.
- For the miner to run after a reboot without intervention, Windows needs automatic logon
  (e.g. Sysinternals Autologon) – otherwise `MinerStart` only runs once someone logs on.

> The Windows scripts have not been tested on a Windows machine yet; check them by hand before
> production use (`schtasks /query /tn MinerWatchdog`, look at the log).

## Benchmarks

Benchmarks are stored separately from live telemetry (they never change a health state) and are compared
only when their conditions match. Every request is streamed so TTFT can be measured.

**Measurement method 2.** The first generated token - answer *or* reasoning (`reasoning_content` /
`reasoning`) - ends the prefill. Counting only answer tokens put the whole thinking phase of a thinking model
into TTFT and divided all tokens by the short answer window, which inflated decode (a weaker card showed
twice the decode of a stronger one). The method is part of the stored conditions: runs of an older method are
never compared with new ones, and an outdated best series is replaced by the first run of the current code.

### Standard suite std-v1

One button per engine runs a fixed test matrix under fixed conditions, so machines can be compared:

- **Conditions in every request:** thinking off (`chat_template_kwargs.enable_thinking=false`), fixed output
  length (`ignore_eos` + `max_tokens`), prompt cache off (`cache_prompt=false` plus a unique nonce prefix),
  temperature 0. One discarded warm-up, then 5 measured runs (3 for deep context). Each test reports median,
  p95 and the coefficient of variation; it is *stable* at cv ≤ 10 % with at least 3 values.
- **Tests:** `ttft_short` (latency), `tg128` (decode), `tool_json` (latency + valid JSON with the asked keys),
  `conc1` / `conc4` (requests really in parallel, completion tokens over the round's wall time), `pp512`,
  `pp4k` (prefill), `cache_reuse` (TTFT of a cached vs. a cold request, per pair), `think` (thinking on),
  `tg128_d16k` (decode behind 16k tokens of context). Extended, only on request: `pp32k`, `tg128_d64k`.
- **Time budget:** 5, 15 or 30 minutes per engine (default 5). Tests run cheapest first; each test's duration
  is projected from the rates already measured, and a test that does not fit is skipped with its projected
  time - never started and cut off. Engines on different machines run in parallel.
- **Miner:** with the gate off, a running miner on the machine is paused for the run and resumed afterwards
  (only a pause this run made is undone; an unknown miner state is never acted on). With the gate on, the
  gate handles it. The miner state is stored with every result.
- **Power:** the average GPU power of the machine inside each test's own time window, and tok/W for the
  tok/s tests. Missing samples stay empty with their reason, nothing is filled in.
- The comparison shows the newest stable result per engine and test, marks unstable values, engines that
  ignore "thinking off", invalid JSON and skipped tests with their reason.

Measured on the author's machines (budget 5 min, all three in parallel): RTX 5090 60 s, RTX 5080 75 s,
2× RTX 3090 with a partly offloaded model 195 s (three expensive tests skipped by the budget).

## Limits

- Machines are polled in parallel (up to 64 at once); one round takes as long as the slowest
  machine. The result is cached briefly, so several open browsers cause no extra queries.
- Two configuration pages open at the same time do not overwrite each other: the server rejects
  saving an outdated state. Changes are logged to `config-changes.log`.
- Comfortable up to about 10–12 engines; technically ~50 are possible (~4 KiB per engine and poll).
- A request path can wait on the collect lock while a sampler wave runs; the wait is about as long as
  the slowest machine's timeout. Within one store instance the locks serialise writer and readers —
  WAL only helps across connections, and `busy_timeout` (5 s) covers a transient "database is locked".
- p95 is exact while the samples of its window are inside raw retention; after they are pruned the
  stored per-bucket percentiles are combined weighted by their counts, which is the best the store can
  do.

## Tests

```bash
python3 -m unittest discover tests      # 308 tests, standard library only
```

307 pass, 1 is an expected failure documenting a known open bug (`_finish`: busy without a rate shows
phase prefill, which needs a per-adapter flag). `tests/README.md` lists the open points and what each
suite covers. Test runs use placeholder values in `/tmp/<package>/`, never a copy of the
production config with keys or a password hash, and they do not restart the service.

## License

MIT – see [LICENSE](LICENSE).
