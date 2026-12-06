"""Mode switch per machine: which model set occupies a machine's GPUs (e.g. a crosscheck model OR two instances of
another model behind a load balancer). Both sides need every card, so a machine runs exactly one mode at a time.

Config (key "modes"). Editable on the config page from the LAN only; through the tunnel the block is read-only and
its commands are not shown, and the import takes it only from the LAN - the same rule as the miner commands,
because these are commands that run on a machine:

    "modes": {
      "192.168.0.76": {
        "label": "pc-76 GPU",
        "status": ["/home/user/llm-mode.sh", "status"],     # prints a line like "modus=<id>" (or modus=off)
        "status_re": "modus=(\\S+)",                       # optional, this is the default
        "options": [
          {"id": "glm",   "label": "GLM (Crosscheck)", "cmd": ["/home/user/llm-mode.sh", "glm"]},
          {"id": "qwen4", "label": "Qwen4 2x + LB",    "cmd": ["/home/user/llm-mode.sh", "qwen4"]}
        ]
        # optional "off_cmd": unload command (frees the GPUs, e.g. to use the PC for something else); with it one
        # mode is enough (a machine with only "on" and "off"), and the mode id "off" runs it
        # optional "user" + "key": the commands run over ssh on that host (as the miner ssh commands do);
        # without them they run on this machine as argument lists (no shell).
      }
    }

Commands may be given as argument lists or as one line (the config page sends lines); a line is split like a POSIX
shell line (shlex) and stored as a list, so it never runs through a shell. A request names only a host and an
option id, both looked up here. A switch takes minutes (an engine stops, another loads), so it runs in a background
thread and the status reports it as busy until the command returns. The status command is cached for STATUS_TTL
seconds and refreshed in the background, so /api/all never waits for it.
"""
import re
import shlex
import subprocess
import threading
import time

STATUS_TTL = 8            # s: a cached status older than this is refreshed in the background
STATUS_TIMEOUT = 20       # s: one status command
SWITCH_TIMEOUT = 1500     # s: one switch command (stop one side, load the other)
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-:\[\]]{0,252}$")
USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
DEFAULT_STATUS_RE = r"modus=(\S+)"

_STATE = {}               # host -> {"current", "busy", "last", "at", "error"}
_LOCK = threading.Lock()
_REFRESHING = set()


def _argv_of(v):
    """A command as an argument list: a list of non-empty strings, or one line split like a shell line.
    Returns None for anything else (including unbalanced quotes)."""
    if isinstance(v, str):
        try:
            v = shlex.split(v)
        except ValueError:
            return None
    if isinstance(v, list) and v and all(isinstance(x, str) and x for x in v):
        return list(v)
    return None


def validate(cfg):
    """Clean the "modes" block. Returns (clean, errors); errors are (message_key, params) pairs, one entry with
    an error is dropped as a whole (a half-valid switch is worse than none)."""
    if cfg in (None, {}, ""):
        return {}, []
    if not isinstance(cfg, dict):
        return {}, [("mode.cfg_invalid", {})]
    clean, errs = {}, []
    for host, m in cfg.items():
        h = str(host).strip()
        if not HOST_RE.match(h) or not isinstance(m, dict):
            errs.append(("mode.cfg_host", {"host": h[:60]})); continue
        bad = []
        status = _argv_of(m.get("status"))
        if status is None:
            bad.append(("mode.cfg_status", {"host": h}))
        try:
            sre = re.compile(str(m.get("status_re") or DEFAULT_STATUS_RE))
            if sre.groups < 1:
                raise re.error("no group")
        except re.error:
            bad.append(("mode.cfg_re", {"host": h})); sre = None
        opts, seen = [], set()
        for o in m.get("options") or []:
            if not isinstance(o, dict):
                bad.append(("mode.cfg_invalid", {})); continue
            oid = str(o.get("id") or "").strip()
            if not ID_RE.match(oid) or oid in seen or oid in ("off", "aus", "none"):
                bad.append(("mode.cfg_id", {"host": h, "id": oid[:40]})); continue
            cmd = _argv_of(o.get("cmd"))
            if cmd is None:
                bad.append(("mode.cfg_cmd", {"host": h, "id": oid})); continue
            seen.add(oid)
            opts.append({"id": oid, "label": str(o.get("label") or oid).strip()[:60], "cmd": cmd})
        off_cmd = None
        if str(m.get("off_cmd") or "").strip() or isinstance(m.get("off_cmd"), list):
            off_cmd = _argv_of(m.get("off_cmd"))
            if off_cmd is None:
                bad.append(("mode.cfg_cmd", {"host": h, "id": "off"}))
        # two modes to switch between, or one mode plus the unload command (a machine with only "on" and "off")
        if len(opts) < (1 if off_cmd else 2) and not any(k in ("mode.cfg_id", "mode.cfg_cmd") for k, _ in bad):
            bad.append(("mode.cfg_options", {"host": h}))
        user = str(m.get("user") or "").strip()
        if user and not USER_RE.match(user):
            bad.append(("mode.cfg_host", {"host": h}))
        if bad:
            errs += bad; continue
        e = {"label": str(m.get("label") or h).strip()[:60], "status": status, "status_re": sre.pattern, "options": opts}
        if off_cmd:
            e["off_cmd"] = off_cmd
        if user:
            e["user"], e["key"] = user, str(m.get("key") or "").strip()
        clean[h] = e
    uniq = []
    for x in errs:
        if x not in uniq:
            uniq.append(x)
    return clean, uniq


def to_form(clean):
    """The cleaned block as the config page edits it: commands as one shell line each."""
    out = {}
    for h, m in (clean or {}).items():
        out[h] = {"label": m["label"], "status": shlex.join(m["status"]),
                  "status_re": "" if m["status_re"] == DEFAULT_STATUS_RE else m["status_re"],
                  "user": m.get("user", ""), "key": m.get("key", ""),
                  "off_cmd": shlex.join(m["off_cmd"]) if m.get("off_cmd") else "",
                  "options": [{"id": o["id"], "label": o["label"], "cmd": shlex.join(o["cmd"])} for o in m["options"]]}
    return out


def _argv(host, m, cmd, root):
    """Argument list for a configured command: local without a shell, or over ssh with the configured key."""
    if not m.get("user"):
        return list(cmd)
    key = m.get("key", "")
    key = str(root / key) if key and not key.startswith("/") else key
    return ["ssh", *(["-i", key, "-o", "IdentitiesOnly=yes"] if key else []), "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=4", "-o", "StrictHostKeyChecking=accept-new", f'{m["user"]}@{host}', shlex.join(cmd)]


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
    """Run the status command once and store the answer (blocking; status() calls it in a thread).
    An answer from a status command that started before a switch began or ended is dropped: it describes the
    machine before the switch and would overwrite the fresh state (seen live: "basalt" after an unload)."""
    with _LOCK:
        gen = _STATE.setdefault(host, {}).get("gen", 0)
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
        _REFRESHING.discard(host)
        if st.get("gen", 0) != gen:
            return
        st.update(current=cur, error=err, at=time.time())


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
                     "can_off": bool(m.get("off_cmd")), "current": st.get("current"), "busy": st.get("busy"), "last": st.get("last"),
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
        st.update(busy=None, gen=st.get("gen", 0) + 1,
                  last={"mode": opt["id"], "ok": ok, "at": time.time(), "secs": round(time.time() - t0), "out": tail[-160:]})
    refresh(host, m, root, log, run)


def switch(host, mode, cfg, root, log=None, run=subprocess.run, background=True):
    """Start a switch. Returns (ok, message_key). Unknown host/option -> mode.unknown; one at a time per host."""
    m = (cfg or {}).get(host)
    opt = next((o for o in (m or {}).get("options", []) if o["id"] == mode), None)
    if m and mode == "off" and m.get("off_cmd"):        # unload: frees every GPU of the machine
        opt = {"id": "off", "label": "off", "cmd": m["off_cmd"]}
    if not m or not opt:
        return False, "mode.unknown"
    with _LOCK:
        st = _STATE.setdefault(host, {})
        if st.get("busy"):
            return False, "mode.busy"
        st["busy"] = opt["id"]
        st["gen"] = st.get("gen", 0) + 1      # a status command already running describes the old state
    if background:
        threading.Thread(target=_do_switch, args=(host, m, opt, root, log, run), daemon=True).start()
    else:
        _do_switch(host, m, opt, root, log, run)
    return True, "mode.started"


def reset():
    """Tests: forget every cached state."""
    with _LOCK:
        _STATE.clear(); _REFRESHING.clear()
