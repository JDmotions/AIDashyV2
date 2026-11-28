# Work package F1 — Custom backgrounds (user images + custom gradients) + hidden-tab poll pause

**Project:** AIdashy. You work on a *copy* of the repo you were given, branch `v2`. Reply with
**patches/files only** — you never push.

## Hard rules
- stdlib-only Python, vanilla JS, no build step, no frameworks.
- English comments; user-facing strings via i18n keys added to **both** `i18n/de.json` and `i18n/en.json` (flat keys, see existing `style.*` keys).
- **You own ONLY:** `index.html`, `config.html`, `i18n/de.json`, `i18n/en.json`.
  Another agent is editing `server.py`/`engines.py` **at the same time** on a different branch, so
  you cannot run the patched server. Front the *current unpatched* server for browser tests:
  `python3 server.py --port 18096` (copy of config.json in a temp dir if needed; NEVER the
  production config, NEVER restart the real dashboard service).
- Do not restructure unrelated code. The existing design language must stay intact.

## Feature 1 — Custom backgrounds

**Two storage modes, both required:**
- **Server mode (primary):** the server (a parallel agent adds these endpoints on branch `v2`; code
  to them exactly, do not implement them yourself):
  - `GET /api/bg` → `["bg-ab12cd34ef56.webp", ...]`
  - `POST /api/bg` multipart/form-data, field `file` → `{"name":"bg-ab12cd34ef56.webp"}`
  - `POST /api/bg/delete` JSON `{"name":"..."}`
  - images are served at `GET /bg/<name>`
- **Local mode (fallback, phones without upload):** data-URL in `localStorage.cd_bg` as below.
- Try server mode first: `fetch("api/bg")` — if it answers (200 or 401 or 403), server mode is
  available; if the request fails/errors (404), fall back to local mode. Name custom entries
  `srv:<name>` vs `loc:<n>` so theme keys stay unambiguous.

Current state (verify in `index.html`): themes are body classes cycled by `#bTheme`:
`const THEMES=[["","style.off"],["th-grad","style.grad"],["th-img","style.palms"]]` (~line 485),
`setTheme(i)` (~486), persisted in `localStorage.cd_theme` (~488). The "palms" style draws an inline
SVG (`#vice`, ~196) plus CSS gradients on `body.th-grad::before/.th-img::before` (~173–190).

### Requirements
1. A **background manager** on the config page (`config.html`, new card "Backgrounds"):
   - Upload image from file picker (`<input type=file accept="image/*">`), read with `FileReader`
     as data URL, shrink via `<canvas>` to max 1920 px wide, re-encode JPEG/WebP quality ~0.82,
     store under `localStorage` key `cd_bg` as JSON `[{name, data}]` (name = short user label).
     Reject result > ~1.5 MB (try lower quality first, then error with i18n message).
   - List existing custom backgrounds with rename/delete/use buttons.
   - Add **custom gradient** editor: 2–3 colour inputs + angle slider → stores a CSS gradient string
     as an entry with `kind:"grad"`. Validate the string can only contain the parts you generate.
2. `index.html`: build the theme cycle as built-ins + custom entries (`THEMES` becomes computed).
   `setTheme(i)`: for custom image entries set `document.body.style.background =
   "url(" + dataURL + ") center/cover fixed no-repeat"` on a dedicated fixed overlay element
   (reuse `#vice` pattern: a `#cusbgbg` fixed div with `z-index:-2`), and reuse the existing
   `th-img` translucency rules (glass cards) so text stays readable; for custom gradients set the
   overlay's `background` to the gradient string. Index handling must tolerate the theme list
   changing length (e.g. store the theme **key string**, not the index — with a migration for the
   old numeric `cd_theme`; document this in a comment).
3. Everything stays **browser-local** (per-device look, like today's `cd_theme`).

### XSS/robustness rules you MUST follow
- Stored gradient strings are inserted into `element.style.background`, never `innerHTML`.
- Names are rendered via `textContent` (check how config.html renders names — use `esc()` where
  the file already does).
- Wrap all `localStorage` writes in try/catch (QuotaExceededError → i18n error message).

## Feature 2 — Pause polling in hidden tabs (Q1 part)

`index.html` (~497): `setTimeout(tick,(LAST?.poll_s||2)*1000)` regardless of visibility.
- Add a `visibilitychange` handler: while `document.hidden`, skip scheduling (remember the pending
  delay); on becoming visible, `tick()` immediately. Keep the behaviour for `?demo=1` unchanged.

## Verification (do it, paste evidence — no browser needed for most)
- `node --check` cannot parse HTML; instead: extract the inline `<script>` of index.html into a
  temp file and run `node --check /tmp/x.js` if node is available; otherwise a careful review pass.
- JSON validity: `python3 -c "import json;json.load(open('i18n/de.json'));json.load(open('i18n/en.json'))"`
- Parity: `python3 -c "import json;a=json.load(open('i18n/de.json'));b=json.load(open('i18n/en.json'));print(sorted(set(a)^set(b)))"` → `[]`
- If you have a headless browser available, load `index.html?demo=1`, add a custom gradient via the
  API in JS (localStorage), reload, switch themes, screenshot. Otherwise state so explicitly.

## Deliverable
Unified diff of `index.html`, `config.html`, both i18n files; the verification transcript; a short
"Deferred to main session" list (anything needing `server.py`). No prose instead of diffs.
