# Work package S1 — Host allow-list, strict Origin, gzip, error log

**Project:** AIdashy (vanilla Python stdlib HTTP dashboard). You work on a *copy* of the repo you
were given. Branch `v2`. Reply with **patches only** (`git diff` / `git format-patch` style text or
full new files) — you never push anywhere.

## Hard rules
- Python 3 stdlib **only**. No new dependencies, no frameworks.
- English comments and English log/error messages.
- User-facing strings go through the existing i18n mechanism: keys are flat (`"srv.host_denied"`),
  files `i18n/de.json` and `i18n/en.json`. **Every key you add must be added to BOTH files.**
- Do not touch: `index.html`, `config.html`, `engines.py`, `i18n.js`, `bin/*`, `tests/`, `README*`.
- Do not reformat unrelated code. Minimal, targeted edits.

## Context you need (verify in code, line numbers from `main` @ 1997211)
- `server.py` (~1170 lines) is one `ThreadingHTTPServer`. Config lives in `config.json`, loaded once
  into `CFG` (line ~24). `public_config()` (~733), `apply_config()` (~824), `import_config()` (~789).
- Requests: `do_GET` (~1030), `do_POST` (~1084), JSON helper `_json()` (~962).
- Tunnel detection: `_via_tunnel()` — true when the Cloudflare `Cf-Ray` header is present. Tunnel
  requests additionally require login; LAN requests are unauthenticated by design.
- Existing CSRF-ish check in `do_POST` (~1091): `if origin and origin.split("://",1)[-1] != self.headers.get("Host","")` → reject.

## Verified vulnerability you are fixing (DNS rebinding)
`Host` is never validated, and the Origin check compares against the *attacker-controlled* Host.
A malicious website that resolves its name to a LAN IP can read everything and control miners:
- `curl -H "Host: evil.example" http://127.0.0.1:8095/api/config/export?secrets=1` → **200 with secrets**
- `POST /api/miner` with `Origin: http://evil.example` + `Host: evil.example` → passes the check.

## Tasks

### 1. `allowed_hosts` config key (optional, default absent)
- List of exact host strings (no port) and/or CIDR networks.
- Add to: `public_config()` (visible), `apply_config()` (validate: list of non-empty strings,
  entries that are not valid CIDRs must be plain hostnames/IPs), `import_config()` key list, and
  `config.default.json` (if the repo has one; otherwise skip) as `"allowed_hosts": []`.
- Document in README is **not** your job (main session does docs).

### 2. `_host_allowed(self, host_header)` in the handler
Allow when ANY holds:
a) `self._via_tunnel()` (Cf-Ray present) — tunnel hostname must not be checked,
b) host part of the `Host` header (strip `:port`, strip IPv6 brackets, lowercase) is one of:
   `localhost`, `127.0.0.1`, `::1`, the machine hostname (`socket.gethostname()`), the FQDN
   (`socket.getfqdn()`), any address of the machine's interfaces
   (`socket.gethostbyname_ex(socket.gethostname())[2]` — guard with try/except), the bind address
   `CFG["host"]` if it is an IP (or `0.0.0.0`/`""` → then resolve nothing extra),
c) it matches an `allowed_hosts` entry (exact string, or IP inside a CIDR via `ipaddress`).
Compute the machine-local set once at module import (helper function), refresh is not needed.

### 3. Enforce for EVERY request
In both `do_GET` and `do_POST`, before routing: if `not _host_allowed(self.headers.get("Host",""))`
→ respond **421** (Misdirected Request) with JSON `{"error": T("srv.host_denied")}` using the
existing i18n `T()`/`M()` pattern (read how other errors do it). Add key `srv.host_denied` to both
i18n files. Log the rejection (see task 5).

### 4. Strict Origin for state-changing requests
Keep the existing same-Host comparison **and** additionally require: if an `Origin` header is
present, its host (same stripping) must pass `_host_allowed` as well. Requests without `Origin`
(curl, scripts, same-origin GET navigations) stay allowed.

### 5. gzip for `/api/all` only
If request has `Accept-Encoding: gzip` and the JSON body for `/api/all` is > 2048 bytes: compress
with the stdlib `gzip` module, set `Content-Encoding: gzip` and `Vary: Accept-Encoding`, correct
`Content-Length`. Implement with minimal churn in `_json()`/send path, parameter like
`compress=True` at the `/api/all` call site. Do not compress HTML/other endpoints.

### 6. Error visibility
- Rotating log `dashboard.log` next to `server.py` (write with `os`/`pathlib`, `fcntl`-free,
  simple: when size > 1 MB, rename to `dashboard.log.1`, overwrite previous `.1`).
  Add `dashboard.log*` to `.gitignore`.
- Add `log_error(msg)` helper; call it from the currently-silent `except Exception` blocks in
  `collect_machine` (~423), engine polling, `miner_action` (~640) failures, and screenshot failures.
  Never log secrets or full config payloads — exception type/message + node id only.
- In the per-node payload built in `collect()`/`collect_machine()`: add `error_count` (int, reset to
  0 on a successful poll) and `last_error_at` (unix ts, only when an error happened). UI ignores
  unknown fields, so this is safe.

### 7. Static background uploads (for the custom-backgrounds feature; keep this section self-contained)
- New directory `backgrounds/` next to `server.py` (create on demand). Server-generated file names
  only: `bg-<12 hex>.<ext>` — the client never chooses names.
- `POST /api/bg` (multipart/form-data, single file field `file`): size limit 8 MB; sniff magic bytes
  for PNG (`89504E47`), JPEG (`FFD8FF`), WebP (`RIFF....WEBP`); extension from sniffed type; reject
  anything else with 400. Return `{"name": "bg-ab12cd34ef56.webp"}`.
- `GET /bg/<name>`: strict regex `^bg-[0-9a-f]{12}\.(png|jpg|webp)$`, then serve from `backgrounds/`
  only (no path joining from user input beyond the regex match), `Content-Type` by extension,
  `Cache-Control: public, max-age=86400`.
- `GET /api/bg` → `["bg-....webp", ...]` (sorted listing matching the regex).
- `POST /api/bg/delete` JSON `{"name": "..."}` → delete if it matches the regex and exists.
- Host allow-list (task 3) applies to all of these too. Login/tunnel rules: treat `/api/bg*` POSTs
  like the other POST routes (`_need_login` pattern), `/bg/*` GETs are public like other static files.
- Add `"backgrounds/"` to `.gitignore`.

## Verification (run yourself, report exact output)
```
python3 -m py_compile server.py
python3 server.py --port 18095 &                      # or however the port is configured for a test run; use a test copy of config.json, NEVER your production config
sleep 2
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: evil.example' 'http://127.0.0.1:18095/api/config/export?secrets=1'   # expect 421
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:18095/api/all'                                                   # expect 200
curl -s -o /dev/null -w '%{http_code}\n' -H 'Origin: http://evil.example' -X POST -H 'Content-Type: application/json' -d '{}' 'http://127.0.0.1:18095/api/miner'  # expect 421
curl -sD- -o /dev/null -H 'Accept-Encoding: gzip' 'http://127.0.0.1:18095/api/all' | grep -i content-encoding           # expect gzip (if body > 2 KB)
kill %1
```
Note: on a machine with no engines configured, `/api/all` still returns a valid JSON payload.

## Deliverable
Reply with: (1) the complete diff of every file you changed, (2) the verification transcript,
(3) a list of anything you could not implement and why. No prose summaries instead of diffs.
