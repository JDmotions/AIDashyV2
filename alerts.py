#!/usr/bin/env python3
"""H4: alerts only on transitions into stuck / offline (plus miner stuck).

- A stable state never re-alerts: alerts fire when the state CHANGES into stuck/offline,
  not while it stays.
- The first observation of an object only records its state as the baseline and never alerts:
  a node that is already offline when the server starts does not produce a startup alarm for
  every dead node. It alerts on its next transition into stuck/offline.
- Debounce (alert_debounce_s, default 120 s): transitions of the same object within the
  window stay silent. Minimum dwell: a new state must have held at least dwell_s() before
  it alerts, so a 2-poll flap stays silent. The dwell is measured from the first poll on which
  alerts saw the new state (health.py already applies its own minimum span before it reports it).
- Delivery through two optional hooks, both stdlib only, no shell:
  - alert_webhook_url: POST the alert as JSON (urllib, timeout 5 s)
  - alert_command: absolute path to an executable (validated in apply_config); the alert
    JSON is passed as a single argv entry (subprocess list, never a shell string)
  - neither configured: the alert is recorded in the log only, which counts as delivered
    (health.alert_logged), not as a failure.
  The log line is rendered through `msg(key, **params)` (server.py passes its English T()), so
  the placeholders of health.alert_* are filled; `log` is server.py's log_error.
- The delivery thread works on a copy of the alert: the dict returned to /api/all is never
  mutated while the request thread serialises it.
- State is pruned: an object that has not been reported for STALE_S is forgotten.
- Miners are reported only (reason miner.stuck): no miner start/stop, no sudo here.
"""
import json
import subprocess
import threading
import time
import urllib.request

DEFAULT_DEBOUNCE = 120
STALE_S = 3600     # forget an object not reported for this long (node removed from the config)

_LOCK = threading.Lock()
_PREV = {}        # (kind, id) -> last seen state
_ENTERED = {}     # (kind, id) -> ts the current state was first seen
_LAST = {}        # (kind, id) -> ts of the last alert fired
_ALERTED = {}     # (kind, id) -> entered ts of the episode that already alerted (or was the baseline)
_SEEN = {}        # (kind, id) -> ts of the last observation, for pruning


def debounce_s(cfg):
    try:
        return int((cfg or {}).get("alert_debounce_s") or DEFAULT_DEBOUNCE)
    except (TypeError, ValueError):
        return DEFAULT_DEBOUNCE


def dwell_s(cfg):
    """Minimum hold: a quarter of the debounce window, clamped to 5..30 s."""
    return max(5, min(30, debounce_s(cfg) // 4))


def reset():
    """Forget all observed states and past alerts (used by tests)."""
    with _LOCK:
        for d in (_PREV, _ENTERED, _LAST, _ALERTED, _SEEN):
            d.clear()


def _observe(kind, ident, state, now):
    """Track when the current state was first seen. Returns (previous state, entered ts).
    A previous of None = first observation ever (baseline)."""
    k = (kind, ident)
    with _LOCK:
        _SEEN[k] = now
        prev = _PREV.get(k)
        if prev != state or k not in _ENTERED:
            _PREV[k] = state
            _ENTERED[k] = now
        return prev, _ENTERED[k]


def _prune(now):
    """Drop every object not observed for STALE_S, so the dicts do not grow with removed nodes."""
    with _LOCK:
        for k in [k for k, ts in _SEEN.items() if now - ts > STALE_S]:
            for d in (_PREV, _ENTERED, _LAST, _ALERTED, _SEEN):
                d.pop(k, None)


def _deliver(alert, cfg):
    """Run both hooks; each is optional. Returns {webhook: bool|None, command: bool|None}."""
    out = {"webhook": None, "command": None}
    url = str((cfg or {}).get("alert_webhook_url") or "").strip()
    cmd = str((cfg or {}).get("alert_command") or "").strip()
    body = json.dumps(alert).encode()
    if url:
        try:
            req = urllib.request.Request(url, data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as r:
                out["webhook"] = 200 <= r.status < 300
        except Exception:
            out["webhook"] = False
    if cmd:
        try:
            r = subprocess.run([cmd, json.dumps(alert)], capture_output=True, timeout=10,
                               stdin=subprocess.DEVNULL)
            out["command"] = r.returncode == 0
        except Exception:
            out["command"] = False
    return out


def _default_msg(key, **p):
    return key + " " + " ".join(f"{k}={v}" for k, v in p.items())


def _deliver_and_log(alert, cfg, log, msg=None):
    """Deliver and log one alert. `alert` must be a private copy (it is updated in place).
    No hook configured = logged only, which is a success; a configured hook that fails is a failure."""
    alert.update(_deliver(alert, cfg))
    hooks = [alert[h] for h in ("webhook", "command") if alert[h] is not None]
    if not hooks:
        key = "health.alert_logged"
    elif any(hooks):
        key = "health.alert_sent"
    else:
        key = "health.alert_failed"
    alert["delivery"] = key.rsplit("_", 1)[1]
    log((msg or _default_msg)(key, kind=alert["kind"], id=alert["id"], state=alert["state"]))
    return alert


def process(snapshot, cfg=None, now=None, wait=False, log=None, msg=None):
    """Check every health state for a transition into stuck/offline and deliver the alert.
    Returns the alerts that fired. With `wait` (tests) delivery runs synchronously and the returned
    dicts carry webhook/command/delivery; otherwise delivery runs in a daemon thread on a copy and the
    returned dicts keep webhook/command/delivery = None (pending), so they are never mutated while the
    /api/all request thread serialises them."""
    now = now or time.time()
    cfg = cfg or {}
    log = log or (lambda m: None)
    deb, dwl = debounce_s(cfg), dwell_s(cfg)
    fired = []
    health = snapshot.get("health") or {}
    targets = [("node", nid, v) for nid, v in (health.get("nodes") or {}).items()]
    targets += [("miner", h, v) for h, v in (health.get("miners") or {}).items()]
    for kind, ident, v in targets:
        state = v.get("state")
        k = (kind, ident)
        prev, entered = _observe(kind, ident, state, now)   # every state counts as history
        if prev is None:
            with _LOCK:
                _ALERTED[k] = entered    # baseline: the state at first sight never alerts
            continue
        if state not in ("stuck", "offline"):            # only these alert
            continue
        with _LOCK:
            done = _ALERTED.get(k) == entered
            last = _LAST.get(k, 0)
        if done:
            continue                                     # same episode, already alerted (or baseline)
        if now - entered < dwl:
            continue        # minimum dwell not reached; the episode alerts as soon as it has
        if last and now - last < deb:
            continue        # debounced; the episode still alerts once the window has passed
        alert = {"kind": kind, "id": ident, "state": state,
                 "reason": v.get("reason"), "at": now,
                 "webhook": None, "command": None, "delivery": None}
        if wait:
            alert = _deliver_and_log(dict(alert), cfg, log, msg)
        else:
            threading.Thread(target=_deliver_and_log, args=(dict(alert), cfg, log, msg),
                             daemon=True).start()
        fired.append(alert)
        with _LOCK:
            _LAST[k] = now
            _ALERTED[k] = entered
    _prune(now)
    return fired
