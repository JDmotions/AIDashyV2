"""Mode switch per machine: which model set occupies a machine's GPUs (e.g. pc-76: GLM crosscheck OR two Qwen4
instances behind a load balancer). Both sides need every card, so a machine runs exactly one mode at a time.

Config (key "modes", read from the config FILE only - the config page and the import never write it, the same
rule as the miner commands, because these are commands that run on a machine):

    "modes": {
      "192.168.0.76": {
        "label": "pc-76 GPU",
        "status": ["/home/jd/ai/llm-mode.sh", "status"],
        "status_re": "modus=(\\S+)",                       # optional, this is the default
        "options": [
          {"id": "glm",   "label": "GLM (Crosscheck)", "cmd": ["/home/jd/ai/llm-mode.sh", "glm"]},
          {"id": "qwen4", "label": "Qwen4 2x + LB",    "cmd": ["/home/jd/ai/llm-mode.sh", "qwen4"]}
        ]
        # optional "user" + "key": the commands run over ssh on that host (as the miner ssh commands do);
        # without them they run on this machine as argument lists (no shell).
      }
    }

A request names only a host and an option id. Both are looked up in the config; nothing from the request reaches
a command line. A switch takes minutes (an engine stops, another loads), so it runs in a background thread and
the status route reports it as busy until the command returns. The status command is cached for STATUS_TTL
seconds and refreshed in the background, so /api/all never waits for it.
"""
import re
import subprocess
import threading
import time

STATUS_TTL = 8            # s: a cached status older than this is refreshed in the background
STATUS_TIMEOUT = 20       # s: one status command
SWITCH_TIMEOUT = 1500     # s: one switch command (stop one side, load the other: llm-mode.sh waits up to 15 min)
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DEFAULT_STATUS_RE = r"modus=(\S+)"

_STATE = {}               # host -> {"current", "busy", "last", "at", "error"}
_LOCK = threading.Lock()
_REFRESHING = set()


def _str_list(v):
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x for x in v)


def validate(cfg):
    """Clean the "modes" block. Returns (clean, errors) with message keys; an invalid host entry is dropped."""
    if cfg in (None, {}):
        return {}, []
    if not isinstance(cfg, dict):
        return {}, ["mode.cfg_invalid"]
    clean, errs = {}, []
    for host, m in cfg.items():
        if not isinstance(host, str) or not isinstance(m, dict):
            errs.append("mode.cfg_invalid"); continue
        opts = []
        for o in m.get("options") or []:
            if isinstance(o, dict) and isinstance(o.get("id"), str) and ID_RE.match(o["id"]) and _str_list(o.get("cmd")):
                opts.append({"id": o["id"], "label": str(o.get("label") or o["id"])[:60], "cmd": list(o["cmd"])})
            else:
                errs.append("mode.cfg_invalid")
        if len(opts) < 2 or len({o["id"] for o in opts}) != len(opts) or not _str_list(m.get("status")):
            errs.append("mode.cfg_invalid"); continue
        try:
            sre = re.compile(m.get("status_re") or DEFAULT_STATUS_RE)
        except re.error:
            errs.append("mode.cfg_invalid"); continue
        e = {"label": str(m.get("label") or host)[:60], "status": list(m["status"]), "status_re": sre.pattern, "options": opts}
        if m.get("user"):
            e["user"], e["key"] = str(m["user"]), str(m.get("key") or "")
        clean[host] = e
    return clean, sorted(set(errs))


def _argv(host, m, cmd, root):
    """Argument list for a configured command: local without a shell, or over ssh with the configured key."""
    if not m.get("user"):
        return list(cmd)
    key = m.get("key", "")
    key = str(root / key) if key and not key.startswith("/") else key
    return ["ssh", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
            "-o", "StrictHostKeyChecking=accept-new", f'{m["user"]}@{host}', " ".join(cmd)]


def parse_current(out, m):
    """Option id named by the status output, "off" for a known off state, or None when it says nothing usable."""
    hit = re.search(m.get("status_re") or DEFAULT_STATUS_RE, out or "")
    if not hit:
        return None
    v = hit.group(1).strip().lower()
    if v in {o["id"] for o in m["options"]}:
        return v
    return "off" if v in ("aus", "off", "none") else None


def refresh(host, m, root, log=None, run=subprocess.run):
    """Run the status command once and store the answer (blocking; status() calls it in a thread)."""
    try:
        r = run(_argv(host, m, m["status"], root), capture_output=True, text=True, timeout=STATUS_TIMEOUT)
        cur = parse_current(r.stdout, m)
        err = None if cur is not None else "mode.no_status"
        if r.returncode == 255 and m.get("user"):
            cur, err = None, "mode.unreachable"
    except Exception as ex:
        cur, err = None, "mode.no_status"
        if log:
            log(f"mode {host} status: {type(ex).__name__}: {ex}")
    with _LOCK:
        st = _STATE.setdefault(host, {})
        st.update(current=cur, error=err, at=time.time())
        _REFRESHING.discard(host)


def status(cfg, root, log=None, now=None):
    """Public state per configured host (no commands in it). Stale entries are refreshed in the background."""
    now = time.time() if now is None else now
    out = {}
    for host, m in (cfg or {}).items():
        with _LOCK:
            st = dict(_STATE.get(host) or {})
            stale = now - st.get("at", 0) > STATUS_TTL and host not in _REFRESHING and not st.get("busy")
            if stale:
                _REFRESHING.add(host)
        if stale:
            threading.Thread(target=refresh, args=(host, m, root, log), daemon=True).start()
        out[host] = {"label": m["label"], "options": [{"id": o["id"], "label": o["label"]} for o in m["options"]],
                     "current": st.get("current"), "busy": st.get("busy"), "last": st.get("last"),
                     "error": st.get("error"), "at": st.get("at")}
    return out


def _do_switch(host, m, opt, root, log, run):
    t0 = time.time()
    try:
        r = run(_argv(host, m, opt["cmd"], root), capture_output=True, text=True, timeout=SWITCH_TIMEOUT)
        ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip()[-300:]
    except Exception as ex:
        ok, tail = False, f"{type(ex).__name__}: {ex}"
    if not ok and log:
        log(f"mode {host} -> {opt['id']} failed: {tail}")
    with _LOCK:
        st = _STATE.setdefault(host, {})
        st.update(busy=None, last={"mode": opt["id"], "ok": ok, "at": time.time(), "secs": round(time.time() - t0),
                                   "out": tail[-160:]})
    refresh(host, m, root, log, run)


def switch(host, mode, cfg, root, log=None, run=subprocess.run, background=True):
    """Start a switch. Returns (ok, message_key). Unknown host/option -> mode.unknown; one at a time per host."""
    m = (cfg or {}).get(host)
    opt = next((o for o in (m or {}).get("options", []) if o["id"] == mode), None)
    if not m or not opt:
        return False, "mode.unknown"
    with _LOCK:
        st = _STATE.setdefault(host, {})
        if st.get("busy"):
            return False, "mode.busy"
        st["busy"] = opt["id"]
    if background:
        threading.Thread(target=_do_switch, args=(host, m, opt, root, log, run), daemon=True).start()
    else:
        _do_switch(host, m, opt, root, log, run)
    return True, "mode.started"


def reset():
    """Tests: forget every cached state."""
    with _LOCK:
        _STATE.clear(); _REFRESHING.clear()
