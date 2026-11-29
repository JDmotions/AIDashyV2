#!/usr/bin/env python3
"""H3: rule-based health states per node, computed from rollups instead of single samples.

States: ok, degraded, stuck, offline. Every state carries a reason as (i18n key, params),
so the UI can render it in any language; the API itself stays language-independent
(same pattern as auth_state in /api/discover). Explicit small rules, no ML:

- offline: the node did not answer in OFFLINE_N samples in a row spanning at least MIN_SPAN.
- stuck: rate zero while a request is in flight for more than STUCK_AFTER_S.
- degraded: a metric (any GPU, not only the first) is non-finite or out of range in BAD_N
  samples in a row, or the engine answers but metrics are missing in METRICS_GAP_N samples in
  a row; both runs must also span at least MIN_SPAN.
- ok: everything else.

States come from the trailing window, never from one sample, so a single bad poll cannot
flap the state: every non-ok state needs a minimum count AND a minimum span of trailing
samples (see _node_state). A trailing offline run that is not confirmed yet is ignored and the
state is decided from the samples before it, so one failed poll keeps the previous state.
The window is the same in both paths: store points and the fallback are both cut to window_s.

Store seam (H1/H2): if store.py exists, samples come from store.points(node_id, window_s)
(list of dicts with "ts" plus the keys of _sample_from_node()). Without store.py, without
points for the node yet, or on any error, the fallback is a small in-memory window built from
the snapshots this module evaluated, so it stays importable and testable on its own.
Stdlib only. Miners are only reported here - no miner start/stop, no sudo.
"""
import importlib.util
import math
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent

WINDOW_S = 120         # trailing window that decides the state. Must be > STUCK_AFTER_S: a span can
                       # only reach window_s when a sample sits exactly on the inclusive edge, so with
                       # WINDOW_S == STUCK_AFTER_S a real lasting "stuck" state would never alarm.
STUCK_AFTER_S = 60     # rule: rate zero while a request is in flight for more than this
METRICS_GAP_N = 3      # rule: engine answers but metrics are missing N samples in a row
BAD_N = 2              # rule: out-of-range/non-finite metric in N samples in a row
SHARE_GRACE_S = 300    # miner: no share growth for at least this long (or 4x avg find time) before "no shares"
SHARE_GRACE_MAX_S = 3600   # upper bound: a reported avg_find_time cannot postpone a verdict for longer
MIN_SPAN = 10          # minimum span of a trailing run before offline/degraded wins (anti-flapping)
OFFLINE_N = 2          # rule: no answer in N samples in a row (plus MIN_SPAN) before "offline"
# Miner states are keyed by host and live in their own dict, so they cannot collide with the node
# windows. They hold one entry per configured miner (bounded by the config size), and each entry has
# its own minimum span before a verdict - a single poll never flips a state.

# Plausible ranges; anything non-finite or outside -> degraded (reason_bad_metric).
_METRIC_RANGES = {
    "cpu": (0, 100), "gpu_util": (0, 100), "gpu_temp": (-20, 150),
    "gpu_power": (0, 5000), "tok_s": (0, 1e7), "prefill": (0, 1e7),
}
_METRIC_KEYS = ("cpu", "gpu_util", "gpu_temp", "gpu_power", "tok_s", "prefill")

SEVERITY = {"ok": 0, "degraded": 1, "stuck": 2, "offline": 3, "paused": 1, "stale": 1}


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _store_rollup(node_id, window_s):
    """Seam to the H1/H2 store (store.py, schema as landed): points(node_id, window_s,
    max_points) -> (level, [point, ...]) with points {"ts", "n", plus the metric keys}
    (identical key set to _sample_from_node; store.sample_from_node documents the contract).
    A short window reads the raw level, so health gets the per-poll samples it needs for
    the stuck span. server.py's registered instance (sys.modules["store"]) is reused, otherwise it is
loaded lazily by path (the service runs python3 -I); a missing module,
    another schema or any error falls back to the in-memory window, never breaks the caller."""
    global _STORE, _STORE_FAILED
    if not (ROOT / "store.py").exists():
        return None, "fallback"
    if _STORE_FAILED:
        # A broken store is not repaired by retrying on every call for every node - that would be a
        # hot loop inside the request path. Retry only after RETRY_S, otherwise use the fallback window.
        if time.time() - _STORE_FAILED < RETRY_S:
            return None, "fallback"
        _STORE_FAILED = 0
    try:
        if _STORE is None and sys.modules.get("store") is not None:
            _STORE = sys.modules["store"]       # server.py's instance: same connection and _opts
        if _STORE is None:
            spec = importlib.util.spec_from_file_location("store", ROOT / "store.py")
            _STORE = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_STORE)
        # window_s can exceed the raw window, in which case points() returns bucket averages; a
        # level-aware caller must not read an average as a single sample. Keep the level.
        level, pts = _STORE.points(node_id, window_s, max_points=MAX_POINTS)
        if not pts:
            return None, level
        out = []
        for p in pts:
            if not isinstance(p, dict) or "ts" not in p:
                continue
            s = dict(p)
            s["online"] = bool(p.get("online"))     # store keeps online as 0/1
            out.append(s)
        # level is returned so the caller knows whether these are samples or bucket averages
        return out, level
    except Exception:
        _STORE_FAILED = time.time()
        return None, "fallback"


_STORE = None
_STORE_FAILED = 0                # timestamp of the last failed store load; retry is throttled
RETRY_S = 300                    # do not exec_module per call per node when store.py is broken
MAX_POINTS = 500                 # same cap as store.MAX_POINTS and the config clamp in server.py
_WINDOW = {}                     # node id -> [sample, ...] (in-memory fallback window)
_WIN_LOCK = threading.Lock()


def _sample_from_node(node, now):
    """One sample of the current snapshot. The keys here are the expected rollup schema."""
    gpus = node.get("gpus") or []
    s = {
        "ts": now,
        "online": bool(node.get("online")),
        "in_flight": _num(node.get("in_flight")) or 0,
        "tok_s": _num(node.get("live_tok_s")),
        "prefill": _num(node.get("live_prefill")),
        "cpu": _num(node.get("cpu")),
        "gpu_util": _num(gpus[0].get("util")) if gpus and gpus[0].get("util") is not None else None,
        "gpu_temp": _num(gpus[0].get("temp")) if gpus and gpus[0].get("temp") is not None else None,
        "gpu_power": _num(gpus[0].get("power")) if gpus and gpus[0].get("power") is not None else None,
        "err_n": _num(node.get("error_count")) or 0,
        "gpu_bad_n": gpu_bad_n(node),
    }
    s["metric_n"] = _metric_n(node)
    return s


_GPU_FIELDS = (("util", "gpu_util"), ("temp", "gpu_temp"), ("power", "gpu_power"))


def gpu_bad_n(node):
    """Number of GPUs of the node with a non-finite or out-of-range util/temp/power value. The
    per-metric keys only carry gpus[0] (the history schema), so this count is what lets the
    degraded rule see every GPU of a multi-GPU node. server.py adds it to the stored sample too,
    so the store path and the fallback path judge the same thing."""
    n = 0
    for g in node.get("gpus") or []:
        if not isinstance(g, dict):
            continue
        for field, key in _GPU_FIELDS:
            v = _num(g.get(field))
            lo, hi = _METRIC_RANGES[key]
            if v is not None and (not math.isfinite(v) or not lo <= v <= hi):
                n += 1
                break
    return n


def _metric_n(node):
    """How many distinct metrics this sample carries (0 = engine answered without metrics)."""
    h = node.get("history") or {}
    n = 0
    for k in _METRIC_KEYS:
        a = h.get(k)
        if isinstance(a, list) and a and _num(a[-1]) is not None:
            n += 1
    live = _num(node.get("live_tok_s")) is not None or _num(node.get("live_prefill")) is not None
    if live:
        n += 1
    return n


def _remember_sample(node_id, sample):
    with _WIN_LOCK:
        w = _WINDOW.setdefault(node_id, [])
        w.append(sample)
        if len(w) > 600:                       # hard cap; _window() cuts to window_s anyway
            del w[:len(w) - 600]
        cut = sample["ts"] - 2 * WINDOW_S     # keep only what a window can still read
        while w and w[0]["ts"] < cut:
            w.pop(0)


def _window(node_id, window_s, now=None):
    """Trailing samples for the node inside window_s: store.py points if available, else the
    fallback window - cut to the same window_s, so the rule gives the same answer in both paths."""
    now = now or time.time()
    out, level = _store_rollup(node_id, window_s)
    if out is None:
        level = "raw"
        with _WIN_LOCK:
            out = list(_WINDOW.get(node_id) or [])
    start = now - window_s
    return [s for s in out if isinstance(s, dict) and "ts" in s and s["ts"] >= start], level


def _bad_metric(sample):
    for k, (lo, hi) in _METRIC_RANGES.items():
        v = _num(sample.get(k))
        if v is None:
            continue
        if not math.isfinite(v) or not (lo <= v <= hi):
            return k
    if (_num(sample.get("gpu_bad_n")) or 0) > 0:     # a GPU other than gpus[0] is out of range
        return "gpu"
    return None


def _trailing_run(samples, pred):
    """Length and time span of the run of samples satisfying pred at the END of the list."""
    n = 0
    for s in reversed(samples):
        if not pred(s):
            break
        n += 1
    if not n:
        return 0, 0.0
    run = samples[-n:]
    return n, run[-1]["ts"] - run[0]["ts"]


def _node_state(samples, now, level="raw", error=None):
    """(state, reason) from the trailing window. A state wins only if its trailing run has a
    minimum count and span - that is the anti-flapping rule; one bad sample never flips the state.
    An unconfirmed trailing offline run is dropped and the state comes from the samples before it
    (None when there are none yet: no verdict instead of a guess)."""
    if not samples:
        return None, None
    n_off, span_off = _trailing_run(samples, lambda s: not s.get("online"))
    if n_off:
        if n_off >= OFFLINE_N and span_off >= MIN_SPAN:           # no answer, confirmed -> offline
            err = error or samples[-1].get("error") or "no answer"
            return "offline", ("health.reason_offline", {"error": str(err)[:80]})
        return _node_state(samples[:-n_off], now, level)          # one failed poll keeps the state
    n_gap, span_gap = _trailing_run(samples, lambda s: s.get("metric_n") == 0)
    n_bad, span_bad = _trailing_run(samples, lambda s: _bad_metric(s) is not None)
    if n_bad >= BAD_N and span_bad >= MIN_SPAN and level == "raw":   # single-sample rule, only on raw points
        return "degraded", ("health.reason_bad_metric", {"key": _bad_metric(samples[-1])})
    if n_gap >= METRICS_GAP_N and span_gap >= MIN_SPAN:           # engine answers, metrics missing
        return "degraded", ("health.reason_metrics_gap", {"count": n_gap})
    n_stuck, span_stuck = _trailing_run(
        samples, lambda s: s.get("in_flight", 0) > 0 and not _num(s.get("tok_s")) and s.get("online"))
    if n_stuck >= 2 and span_stuck >= STUCK_AFTER_S:              # rate zero, request in flight
        return "stuck", ("health.reason_stuck", {"seconds": round(span_stuck)})
    return "ok", ("health.ok", {})


MINER_STATE = {}       # host -> {state, span_s, at}, the anti-flapping memory for miner rules
_MIN_MEM_LOCK = threading.Lock()   # evaluate runs in the request path: parallel clients mutate this map


def _miner_memory(host, state, now):
    """Trailing run for one miner. A single observation is a baseline, not an event: the first state seen
    never alerts, and a verdict needs MIN_SPAN in the same state - the same rule as the node path, so a
    flap between two polls stays silent. Bounded by the number of configured miners (one entry each)."""
    with _MIN_MEM_LOCK:
        e = MINER_STATE.get(host)
        if not e or e["state"] != state:
            MINER_STATE[host] = {"state": state, "span_s": 0.0, "at": now}
            return 0.0
        e["span_s"] = now - e["at"]
        return e["span_s"]


def _miner_state(host, st, mcfg, now=None):
    """Miners are only reported: the dashboard expects an enabled miner to be active.

    `running` is not taken from a single status answer any more, because an API that answers does not
    prove mining: a frozen process (SIGSTOP by the gate) still answers its HTTP endpoint, and the same
    is true for a miner that stopped writing shares. A miner counts as mining when either the share
    counter grows between two polls or the GPU telemetry shows work. A state needs MIN_SPAN before it
    wins, so one poll never flips the display. Nothing is guessed: an unknown source keeps the last
    known truth and says why."""
    if mcfg.get("enabled") is False:
        return "ok", ("health.ok", {})                       # expected inactive
    if not st:
        return None, None                                    # never polled yet -> no verdict
    now = now or time.time()

    def out(state, key, params):
        span = _miner_memory(host, state, now)
        if span < MIN_SPAN:
            return None, None                                # first observation is a baseline
        return state, (key, params)

    if st.get("pending") or st.get("starting"):
        return None, None                                    # transition in progress, no verdict

    unit = str(mcfg.get("unit") or host)
    host_name = str(st.get("rig") or host)

    # The status source stopped answering: the state is not known, and that must be said instead of a
    # bare "not running", because a connection error and an idle miner look identical otherwise.
    if st.get("available") is not True:
        # an unknown source is its own state (severity 1), not "stuck": silence is not an error
        return out("stale", "miner.stale", {"host": host_name, "unit": unit,
                                            "span_s": int(round(now - st.get("at", now)))})

    # Gate pause is only reported when the process state was actually read for THIS miner. The old check
    # hard-coded one process name, so a pause on a machine with a differently named miner was read as
    # running; server.py now passes the state from the configured process name and says whether it was read.
    if st.get("paused") is True:
        # a gate pause is a state, not an error: its own state at severity 1, no alert (alerts fire on
        # transitions into stuck/offline only)
        return out("paused", "miner.paused", {"host": host_name, "unit": unit})

    # gpu_util comes from the miner's own status answer (asic power / fan readings), not from the node
    # sample: a miner that answers with work on the GPU is mining even when no share landed yet.
    gpus = st.get("gpus") or []
    util = max((_num(g.get("util")) or 0 for g in gpus if g.get("util") is not None), default=None)
    # A poll without a new share is the normal case: shares land every 20-100 s, the status is polled every 8 s.
    # So "no share growth" only counts after a grace window: max(SHARE_GRACE_S, 4 x the pool's avg find time).
    # SRBMiner reports no GPU utilisation, so share age is the evidence; util is used where a miner sends it.
    avg = _num((st.get("shares") or {}).get("avg_find_time"))
    grace = min(SHARE_GRACE_MAX_S, max(SHARE_GRACE_S, 4 * avg)) if avg else SHARE_GRACE_S
    age = _num(st.get("share_age_s"))
    mining = bool((util and util > 0) or st.get("shares_delta") or (age is not None and age < grace))
    if st.get("running") and not mining and age is None:
        return None, None                                    # no share evidence yet: no verdict, nothing guessed
    if st.get("running") and not mining:
        # Answers, but no share growth and no GPU work: either the process is frozen by the gate while its
        # API stays up, or it stopped producing. Reported as stuck because an enabled miner is expected to mine.
        return out("stuck", "miner.no_shares", {"host": host_name, "unit": unit})
    if st.get("running"):
        return "ok", ("health.ok", {})
    # service says not active and nothing mines: the miner is off while it is expected to run
    return out("stuck", "miner.stuck", {"host": host_name, "unit": unit})


def evaluate(snapshot, cfg=None, now=None):
    """Per node (and miner) state + reason, computed from the rollup window.
    Read-only: the snapshot is not modified. Returns {at, nodes: {id: ...}, miners: {host: ...}}."""
    now = now or time.time()
    window_s = WINDOW_S
    nodes_out = {}
    for node in snapshot.get("nodes") or []:
        nid = node.get("id") or f'{node.get("host")}:{node.get("port")}'
        s = _sample_from_node(node, now)
        if not s["online"]:
            s["error"] = str(node.get("error") or "")[:120]
        _remember_sample(nid, s)
        samples, level = _window(nid, window_s, now)
        state, reason = _node_state(samples, now, level, s.get("error"))
        if state:
            nodes_out[nid] = {"state": state, "reason": {"key": reason[0], "params": reason[1]}, "at": now}
    miners_out = {}
    mcg = (cfg or {}).get("miners") or {}
    for host, st in (snapshot.get("miners") or {}).items():
        if host not in mcg:
            continue
        state, reason = _miner_state(host, st, mcg.get(host) or {}, now)
        if state:
            miners_out[host] = {"state": state, "reason": {"key": reason[0], "params": reason[1]}, "at": now}
    return {"at": now, "nodes": nodes_out, "miners": miners_out}
