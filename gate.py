"""Miner gate: pause the miner while an engine on the same machine is working.

This was an external component and failed once because it never resumed (rc=1, miner stopped for 5 min). It is
now part of the project. Stdlib only.

Direction (the first in-repo draft had it inverted - it paused on idle):
- an engine with a request in flight (or reported busy) -> PAUSE the miner, so the GPU is free for inference.
  A request in flight is positive evidence, so the pause does not wait for a second poll: inference latency is
  what the gate exists for, and a wrong pause only costs mining time until the idle window resumes it.
- the engine is idle for RESUME window (resume_after_s, continuous) -> RESUME. This is the anti-flapping rule:
  a gap between two requests keeps the miner frozen, only a sustained idle stretch resumes it.

How a pause is done depends on the miner kind:
- systemd (local): SIGSTOP / SIGCONT for the process named in the miner config (`process`). No name, no signal.
- ssh (remote, e.g. Windows): the miner config's own `pause` / `resume` commands, run over SSH like start/stop.
  Windows has no SIGSTOP. Without pause/resume commands the gate uses the miner's own configured `stop` / `start`
  (that is what the earlier external gate did on the Windows rigs). A restart costs DAG build time and the rig's
  watchdog blocks after more than 5 starts in 30 min, so in that mode the resume window is at least STOP_MODE_MIN_S.

Rules this module keeps:
- The first state seen after a restart is a baseline: nothing is acted on.
- A manual pause flag (pause_flag) is the operator's decision and is never overridden.
- The gate only acts on a miner it froze itself when resuming: it never thaws a miner an operator paused.
- A failed action keeps its cause visible (last_error) and is retried at most every RETRY_S, not every poll.
- The gate only resumes (thaws or starts) a miner it paused itself, never one an operator stopped.
- Off by default: the config page shows a missing block as unchecked.
"""
import json
import os
import re
import subprocess
import threading
import time

DEFAULTS = {"enabled": False, "resume_after_s": 60, "pause_flag": "/run/miner.paused"}
RETRY_S = 60               # a failed action is retried at most this often
STOP_MODE_MIN_S = 300      # minimum idle window when pausing means stop/start (restart cost, watchdog limit)
STATE = {}                 # host -> {state, since, idle_since, last_error, retry_at, acted_at, by_gate}
LOCK = threading.Lock()
NAME_RE = re.compile(r"^[\w.+-]{1,64}$")          # process name for pkill -x only, never a shell word
REMOTE = None              # set by server.py: fn(host, miner_cfg, "pause"|"resume") -> (rc, output)
# Which miners the gate holds paused survives a restart: a Windows miner stopped by the gate and forgotten by a
# restarted dashboard would never be started again. Set by server.py next to the config (runtime state, ignored).
STATE_FILE = None


def _held():
    try:
        return set(json.load(open(STATE_FILE))) if STATE_FILE else set()
    except (OSError, ValueError, TypeError):
        return set()


def _save_held():
    """Called under LOCK after every pause/resume/forget. A write error is not fatal, only the restart memory."""
    if not STATE_FILE:
        return
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sorted(h for h, e in STATE.items() if e.get("state") == "paused" and e.get("by_gate")), f)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def cfg_gate(cfg):
    """A bare block is read as the block itself; a full config is read through its "gate" key. One rule, so
    the reader and the module that acts on it cannot disagree."""
    out = dict(DEFAULTS)
    if not isinstance(cfg, dict):
        cfg = {}
    block = cfg.get("gate") if "gate" in cfg else cfg
    if not isinstance(block, dict):
        block = {}
    for k, v in block.items():
        if k not in out:
            continue
        try:
            out[k] = bool(v) if k == "enabled" else (int(v) if k == "resume_after_s" else str(v).strip())
        except (TypeError, ValueError):
            pass
    out["resume_after_s"] = max(10, min(3600, out["resume_after_s"]))
    if not out["pause_flag"].startswith("/"):
        out["pause_flag"] = DEFAULTS["pause_flag"]
    return out


def validate(block):
    """Normalise a gate block for config save/import. Returns (cfg, error_keys).

    The check runs on the raw block, not on the normalised result: cfg_gate replaces an unusable value with
    its default, so a bad flag would already be gone before it could be reported."""
    raw = block.get("gate") if isinstance(block, dict) and "gate" in block else (block or {})
    errs = []
    if not str(raw.get("pause_flag", DEFAULTS["pause_flag"])).strip().startswith("/"):
        errs.append("srv.gate_flag_invalid")
    return cfg_gate({"gate": raw}), errs


def blocked_reason(mcfg):
    """Why the gate cannot act for this miner, or None. Checked before any state exists, so it stays visible."""
    if mcfg.get("kind") == "ssh":
        if not any(str(mcfg.get(k) or "").strip() for k in ("pause", "stop")) or \
           not any(str(mcfg.get(k) or "").strip() for k in ("resume", "start")):
            return "gate.no_pause_cmd"
        return None
    if not NAME_RE.match(str(mcfg.get("process") or "")):
        return "gate.no_name"
    return None


def mode(mcfg):
    """"signal" (SIGSTOP), "command" (pause/resume) or "stop" (stop/start) - what a pause means for this miner."""
    if mcfg.get("kind") != "ssh":
        return "signal"
    return "command" if str(mcfg.get("pause") or "").strip() and str(mcfg.get("resume") or "").strip() else "stop"


def _act(host, mcfg, pause):
    """Pause or resume one miner. Returns (ok, note). Local: signal by configured name; ssh: configured command."""
    if mcfg.get("kind") == "ssh":
        if REMOTE is None:
            return False, "gate.no_remote"
        m = mode(mcfg)
        what = ("pause" if pause else "resume") if m == "command" else ("stop" if pause else "start")
        try:
            rc, out = REMOTE(host, mcfg, what)
        except Exception as ex:
            return False, type(ex).__name__[:60]
        return (True, None) if rc == 0 else (False, f"rc={rc}")
    name = str(mcfg.get("process") or "")
    if not NAME_RE.match(name):
        return False, "gate.no_name"
    try:
        # pkill -x compares with the kernel process name (comm), which is cut to 15 characters: a longer configured
        # name would never match. The cut name is still an exact match, not a pattern.
        r = subprocess.run(["pkill", "-STOP" if pause else "-CONT", "-x", name[:15]], capture_output=True, text=True,
                           timeout=15)
    except Exception as ex:
        return False, type(ex).__name__[:60]
    if r.returncode == 0:
        return True, None
    if r.returncode == 1:
        return False, "gate.no_process"
    return False, f"rc={r.returncode}"          # 2 = no permission (sudo/polkit), 3 = signals unusable


def evaluate(node, miners_cfg, gate_cfg, now=None):
    """One decision for one host. Returns (action, info): action is one of pause / resume / nothing / blocked /
    failed; info = {key, params}. `node` needs host and in_flight (or busy)."""
    now = now or time.time()
    g = cfg_gate(gate_cfg)
    host = node.get("host")
    mcfg = (miners_cfg or {}).get(host)
    if not g["enabled"] or not mcfg or mcfg.get("enabled") is False:
        return "nothing", {"key": "gate.off_or_no_miner", "params": {}}
    why = blocked_reason(mcfg)
    if why:
        return "blocked", {"key": why, "params": {"host": host}}

    with LOCK:
        st = STATE.setdefault(host, {"state": None, "since": now, "idle_since": None, "last_error": None,
                                     "retry_at": 0, "acted_at": None, "by_gate": False})
        busy = bool(node.get("busy")) or int(node.get("in_flight") or 0) > 0

        if os.path.exists(g["pause_flag"]):
            return "blocked", {"key": "gate.manual", "params": {"host": host, "flag": g["pause_flag"]}}

        if st["state"] is None:                    # baseline: what was true at start is not an event
            if host in _held():
                # paused by the gate before a restart: still ours, so the idle window can resume it
                st.update(state="paused", since=now, by_gate=True, idle_since=None if busy else now)
                return "nothing", {"key": "gate.paused", "params": {"host": host}}
            st.update(state="running", since=now, idle_since=None if busy else now)
            return "nothing", {"key": "gate.baseline", "params": {"host": host}}

        if busy:
            st["idle_since"] = None                # the resume window restarts with the next idle poll
            if st["state"] == "paused":
                return "nothing", {"key": "gate.paused", "params": {"host": host}}
            if node.get("miner_running") is False:
                # stopped or paused by someone else: pausing it would make the gate "own" a miner an operator
                # stopped, and the idle window would then start it against that decision
                return "nothing", {"key": "gate.miner_not_running", "params": {"host": host}}
            if now < st["retry_at"]:
                return "nothing", {"key": "gate.retry_wait", "params": {"host": host,
                                                                        "seconds": int(st["retry_at"] - now)}}
            ok, note = _act(host, mcfg, pause=True)
            if not ok:                             # state stays "running": a failed attempt is not the state
                st.update(last_error=note, retry_at=now + RETRY_S)
                return "failed", {"key": "gate.pause_failed", "params": {"host": host, "note": note}}
            st.update(state="paused", since=now, by_gate=True, acted_at=now, last_error=None, retry_at=0,
                      mcfg=dict(mcfg))             # kept so a release still works after the miner left the config
            _save_held()
            return "pause", {"key": "gate.paused_by_gate", "params": {"host": host}}

        # idle
        if st["idle_since"] is None:
            st["idle_since"] = now
        if st["state"] != "paused":
            return "nothing", {"key": "gate.running", "params": {"host": host}}
        if not st["by_gate"]:
            return "nothing", {"key": "gate.paused", "params": {"host": host}}   # not ours: never thawed
        idle_s = now - st["idle_since"]
        window = max(g["resume_after_s"], STOP_MODE_MIN_S) if mode(mcfg) == "stop" else g["resume_after_s"]
        if idle_s < window:
            return "nothing", {"key": "gate.idle_wait", "params": {"host": host, "seconds": int(idle_s),
                                                                   "total": window}}
        if now < st["retry_at"]:
            return "nothing", {"key": "gate.retry_wait", "params": {"host": host, "seconds": int(st["retry_at"] - now)}}
        ok, note = _act(host, mcfg, pause=False)
        if not ok:                                 # stays "paused"; retried after RETRY_S, cause visible
            st.update(last_error=note, retry_at=now + RETRY_S)
            return "failed", {"key": "gate.resume_failed", "params": {"host": host, "note": note}}
        st.update(state="running", since=now, by_gate=False, acted_at=now, last_error=None, retry_at=0)
        _save_held()
        return "resume", {"key": "gate.resumed", "params": {"host": host, "seconds": int(idle_s)}}


def status(host, gate_cfg, mcfg=None):
    """Last known gate state for one host, plus the last error, or the blocked reason when nothing can be done."""
    g = cfg_gate(gate_cfg)
    with LOCK:
        e = dict(STATE.get(host) or {})
    out = {"enabled": g["enabled"], "state": e.get("state"), "since": e.get("since"),
           "acted_at": e.get("acted_at"), "last_error": e.get("last_error"), "by_gate": bool(e.get("by_gate"))}
    if mcfg is not None and g["enabled"]:
        out["blocked"] = blocked_reason(mcfg)
        out["mode"] = mode(mcfg)
    return out


def paused_by_gate(host):
    """True while the gate holds this miner paused (for the miner reading path: paused, not stuck)."""
    with LOCK:
        e = STATE.get(host) or {}
        return e.get("state") == "paused" and bool(e.get("by_gate"))


def release(miners_cfg, enabled, now=None):
    """Resume every miner the gate holds paused when the gate cannot look after it any more: the gate was switched
    off, or the miner was disabled or removed from the config. Without this a paused miner would stay frozen or
    stopped for good, because evaluate() no longer acts for it. Runs every sampler round, gate on or off.
    A failed release keeps the host held and is retried after RETRY_S. Returns [(host, ok, note)]."""
    now = now or time.time()
    out = []
    with LOCK:
        todo = [(h, dict(e)) for h, e in STATE.items() if e.get("state") == "paused" and e.get("by_gate")]
    for h, e in todo:
        cur = (miners_cfg or {}).get(h)
        if enabled and cur and cur.get("enabled") is not False:
            continue                               # still looked after by evaluate()
        if now < e.get("retry_at", 0):
            continue
        mcfg = cur or e.get("mcfg")
        if not mcfg:
            continue
        ok, note = _act(h, mcfg, pause=False)
        with LOCK:
            if ok:
                STATE.pop(h, None)
                _save_held()
            elif h in STATE:
                STATE[h].update(last_error=note, retry_at=now + RETRY_S)
        out.append((h, ok, note))
    return out


def forget(host):
    """An operator switched the miner by hand (dashboard start/stop): the gate drops what it held for this host and
    starts again from a baseline, so it does not resume a miner the operator stopped. A miner the operator started
    is still paused by the next request - that is the gate's job while it is switched on.
    Limit: a stop done on the rig itself (outside the dashboard) is not seen; the idle window may start it again."""
    with LOCK:
        STATE.pop(host, None)
        _save_held()


def reset():
    """Clear the memory (tests and a config change: an old baseline must not decide the next action)."""
    with LOCK:
        STATE.clear()
