"""Adapters for third-party inference engines (standard library only).

Each engine is detected during the port scan (detect) and on every query translated into the same
node format that our own engines (Maya/Basalt/Strata) provide (poll). Prometheus counters become
rates (tok/s) between two queries; a decreasing counter means the engine restarted.

Supported: llama.cpp (llama-server), vLLM, SGLang, Hugging Face TGI, TabbyAPI, Ollama, LM Studio,
KoboldCpp, NVIDIA Triton, Aphrodite (vLLM-like) and, as a fallback, any OpenAI-compatible API (/v1/models).
Sources for endpoints and metric names: see README, section "Other engines".
"""
import importlib.util
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from os.path import basename
from pathlib import Path

TIMEOUT = 1.5

# display name if nothing is set in config.json -> services
DEFAULTS = {
    "llamacpp": ("llama.cpp", "#f59e0b", "/"),
    "vllm": ("vLLM", "#60a5fa", "/docs"),
    "sglang": ("SGLang", "#f472b6", "/docs"),
    "tgi": ("TGI", "#facc15", "/docs"),
    "tabbyapi": ("TabbyAPI", "#a78bfa", "/docs"),
    "ollama": ("Ollama", "#e5e7eb", "/"),
    "lmstudio": ("LM Studio", "#818cf8", "/"),
    "koboldcpp": ("KoboldCpp", "#fb923c", "/"),
    "triton": ("Triton", "#76b900", "/v2"),
    "aphrodite": ("Aphrodite", "#2dd4bf", "/docs"),
    "openai": ("OpenAI-API", "#9d9daa", "/v1/models"),
}


# default ports of the engines (prefill for the config step "Other engines")
PORTS = {
    "llamacpp": "8080-8099", "vllm": "8000", "sglang": "30000", "tgi": "3000,8080", "tabbyapi": "5000",
    "ollama": "11434", "lmstudio": "1234", "koboldcpp": "5001", "triton": "8000", "aphrodite": "2242",
    "openai": "",
}
ORDER = list(PORTS)


# ------------------------------------------------------------------ HTTP
def _get(base, path, key=None, raw=False, timeout=TIMEOUT):
    req = urllib.request.Request(base + path, headers={"Accept": "application/json, text/plain"})
    if key:
        req.add_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read(4_000_000).decode("utf-8", "replace")
    return body if raw else json.loads(body)


def get_any(base, path, keys, raw=False, timeout=TIMEOUT):
    """First without a key, on 401/403 try the keys in order. -> (response, key used)."""
    last = None
    for k in [None] + list(keys or []):
        try:
            return _get(base, path, k, raw, timeout), k
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (401, 403):
                continue
            raise
    raise last


def _try(base, path, keys=(), raw=False, timeout=TIMEOUT):
    try:
        return get_any(base, path, keys, raw, timeout)
    except Exception:
        return None, None


# ------------------------------------------------------------------ Prometheus
_LINE = re.compile(r'^([a-zA-Z_:][\w:]*)(\{.*\})?\s+(\S+)')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_UNESC = re.compile(r'\\(["\\n])')     # exposition-format escapes inside label values: \" \\ \n


def _unescape(v):
    return _UNESC.sub(lambda m: "\n" if m.group(1) == "n" else m.group(1), v)


def parse_prom(text):
    """{name: [(labels_dict, value), ...]} - values only, no types."""
    out = {}
    for ln in (text or "").splitlines():
        if not ln or ln[0] == "#":
            continue
        m = _LINE.match(ln)
        if not m:
            continue
        try:
            v = float(m.group(3))
        except ValueError:
            continue
        if not math.isfinite(v):        # NaN/+Inf/-Inf would leak into the JSON as bare tokens
            continue
        labels = {k: _unescape(x) for k, x in _LABEL.findall(m.group(2) or "")}
        out.setdefault(m.group(1), []).append((labels, v))
    return out


def psum(P, *names):
    """Sum over all label combinations of the first metric present."""
    for n in names:
        if n in P:
            return sum(v for _, v in P[n])
    return None


def plabel(P, label, *names):
    for n in names:
        for lab, _ in P.get(n, []):
            if lab.get(label):
                return lab[label]
    return None


def pmean(P, base):
    """Mean of a histogram/summary since start: _sum/_count."""
    s, c = psum(P, base + "_sum"), psum(P, base + "_count")
    if s is None or not c:
        return None
    r = s / c
    return r if math.isfinite(r) else None


def pbucket(P, base):
    """Histogram buckets as {le: cumulative count}. Nothing to aggregate here: a bucket is one point
    of the distribution, so it is read as it is (the percentile maths lives in p95())."""
    out = {}
    for lab, v in P.get(base + "_bucket", []):
        le = lab.get("le")
        if le is None:
            continue
        out[le] = v
    return out


# ------------------------------------------------------------------ Rates + history
_STATE = {}
_HIST = {}
_TTFT = {}         # node id -> deque of (ts, sample in seconds) - window used when no store is set
_TTFT_PREV = {}    # node id -> {le: cumulative count} of the last poll, for the bucket deltas
_LOCK = threading.Lock()
HIST_KEYS = ("tok_s", "prefill", "cpu", "gpu_util", "gpu_temp", "gpu_power")
TTFT_MAX = 500     # size of the fallback window, same as the store's max_points


# ------------------------------------------------------------------ T1: p95, context utilisation, throttle codes
# The percentile definition (nearest rank, q = store.P95_Q, min_n = store.P95_MIN_N) lives only in
# store.py; engines.py reaches it through _store_module(), see percentile() below.
P95_WINDOW_S = 3600     # default window = the 1h range of the range switch (p95 is per range, not global)
THROTTLE_CODES = ("hw", "sw_power_cap", "thermal", "memory", "none")

# Single flag per series, the code read from the metric name (dcgm-exporter / nvidia-exporter style).
_THROTTLE_NAME = (
    ("hw", ("hw_slowdown", "hw_throttle", "power_brake")),
    ("sw_power_cap", ("sw_power_cap", "power_cap", "power_scaling")),
    ("thermal", ("thermal",)),
    ("memory", ("memory", "mem_busy")),
)
# DCGM field 112 is one bitmask per GPU (1:1 with NVML); only the flags that map to a code above.
_THROTTLE_BITS = ((0x08, "hw"), (0x04, "sw_power_cap"), (0x20, "thermal"), (0x40, "thermal"),
                  (0x80, "hw"))


def clamp_pct(v):
    """Percentage clamped to [0, 100] - the same rule as kv_usage (tests/README.md): a gauge can
    skew after a restart, and a non-finite value is never reported as a number."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return max(0.0, min(100.0, float(v)))


def context_util(used, total):
    """used / max_context as a percentage, clamped to [0, 100]. None when the engine does not report
    both numbers - the field is never guessed."""
    if isinstance(used, (int, float)) and not isinstance(used, bool) and total:
        return clamp_pct(used / total * 100)
    return None


_STORE_MOD = None


def _store_module():
    """store.py as a module, without opening a DB (importing it has no side effects; the connection
    is opened on the first query). The instance server.py registered in sys.modules wins, so the
    service runs one store instance; otherwise it is loaded once by path and cached - never per call.
    None when store.py is missing or fails to load."""
    global _STORE_MOD
    m = sys.modules.get("store")
    if m is not None:
        return m
    if _STORE_MOD is None:
        f = Path(__file__).resolve().parent / "store.py"
        if not f.exists():
            return None
        try:
            spec = importlib.util.spec_from_file_location("store", f)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
        except Exception:
            return None
        _STORE_MOD = m
    return _STORE_MOD


# The key of the raw per-request TTFT samples (seconds) is store.TTFT_KEY - one definition, read through
# the same seam as the percentile; "ttft" only when store.py is missing (then nothing is stored anyway).
TTFT_KEY = getattr(_store_module(), "TTFT_KEY", None) or "ttft"


def p95_min_n():
    """Minimum sample count for a p95 (store.P95_MIN_N); None without store.py."""
    m = _store_module()
    return getattr(m, "P95_MIN_N", None) if m is not None else None


def percentile(values, q=None, min_n=None):
    """Seam to store.percentile, the single definition of the nearest-rank percentile with the
    min_n rule. Without store.py there is no percentile at all (None -> t1.no_data)."""
    m = _store_module()
    if m is None:
        return None
    return m.percentile(values, m.P95_Q if q is None else q, min_n)


def ttft_samples(node_id, P, base, now=None, scale=1.0):
    """Per-request TTFT samples in seconds from the histogram bucket deltas between two polls.
    Buckets are cumulative counts, so a percentile needs the delta of the last poll, not the mean:
    pmean() would report one number for all requests since start. Each new request in a bucket is
    recorded at the midpoint of that bucket - the resolution of the histogram. A lower count than
    the last poll means the engine restarted (like rates()), so that poll contributes nothing.
    Returns the samples of this poll, capped so a burst cannot grow the window unbounded."""
    cur = pbucket(P, base)
    if not cur:
        return []
    prev = _TTFT_PREV.get(node_id)
    out = []
    if prev:
        # le counts are cumulative: requests of one bucket = its count minus the count of the bucket
        # below, taken as the delta between two polls. The first finite bucket starts at 0; the open
        # +Inf bucket has no upper bound and cannot give a midpoint. `scale` converts the histogram's
        # unit to seconds (Triton reports milliseconds).
        order = sorted(cur, key=lambda le: math.inf if le == "+Inf" else float(le))
        lo, below_cur, below_prev = 0.0, 0, 0
        for le in order:
            if le == "+Inf":
                break
            hi = float(le)
            d = (cur[le] - below_cur) - (prev.get(le, 0) - below_prev)
            below_cur, below_prev = cur[le], prev.get(le, 0)
            for _ in range(min(max(0, int(d)), TTFT_MAX - len(out))):
                out.append((lo + hi) / 2 * scale)
            lo = hi
            if len(out) >= TTFT_MAX:
                break
    _TTFT_PREV[node_id] = cur
    now = now or time.time()
    with _LOCK:
        h = _TTFT.setdefault(node_id, deque(maxlen=TTFT_MAX))
        for v in out:
            h.append((now, v))
    return out


def ttft_window(node_id, window_s=None, now=None):
    """Samples of one node inside window_s, newest last."""
    now = now or time.time()
    with _LOCK:
        h = list(_TTFT.get(node_id) or [])
    return [v for ts, v in h if ts >= now - (window_s or P95_WINDOW_S)]


def _store():
    """Store seam, same pattern as health.py: use the store only when the service points it at a DB
    (server.py exports CD_HISTORY_DB); engines.py never opens a DB of its own, so tests stay clean."""
    if not os.environ.get("CD_HISTORY_DB"):
        return None
    return _store_module()


def ttft_p95(node_id, window_s=None, min_n=None, q=None, now=None):
    """p95 of the stored TTFT samples for one node over the history window - per range, not globally.
    The store when the service has one (store.p95), else the in-memory window of this module.
    exact is True when the window is inside the raw retention, so the value is the percentile of the
    stored samples themselves; beyond it the store can only combine the per-bucket percentiles, which
    is an approximation. Returns {p95, n, min_n, exact, window_s, key, message_key}."""
    min_n = min_n or p95_min_n()
    window_s = int(window_s or P95_WINDOW_S)
    m = _store()
    if m is not None:
        try:
            val, n = m.p95(node_id, TTFT_KEY, window_s, min_n, now)
            raw = int(getattr(m, "_opts", {}).get("raw_retention_s", 86400))
            return {"p95": val, "n": n, "min_n": min_n, "exact": window_s <= raw,
                    "window_s": window_s, "key": TTFT_KEY,
                    "message_key": None if val is not None else "t1.no_data"}
        except Exception:
            pass
    v = ttft_window(node_id, window_s, now)
    val = percentile(v, q, min_n)
    return {"p95": val, "n": len(v), "min_n": min_n, "exact": True, "window_s": window_s,
            "key": TTFT_KEY, "message_key": None if val is not None else "t1.no_data"}


def _throttle_code(name):
    """Short code of a single-flag series: the code comes from the metric name or from the label value
    (dcgm-exporter spellings such as hw_slowdown, sw_power_cap, thermal, memory)."""
    for code, pats in _THROTTLE_NAME:
        if any(p in name for p in pats):
            return code
    return None


def throttle_codes(P):
    """GPU throttle reasons as a list of short machine-readable codes (THROTTLE_CODES). Reads only the
    fields the exporter actually reports - no shell, no nvidia-smi call. Accepts one series per flag
    (name or clock_event label) and the single clock-event bitmask field. None when the engine reports
    no throttle data at all; ["none"] when it reports flags and none of them is active."""
    active, seen = set(), False
    for name, series in (P or {}).items():
        n = name.lower()
        if "throttle" not in n and "clock_event" not in n:
            continue
        bitmask = "reasons" in n or "mask" in n
        for lab, v in series:
            raw = (lab.get("clock_event") or lab.get("throttle_reason") or lab.get("reason") or "").lower()
            code = (raw if raw in THROTTLE_CODES else _throttle_code(raw)) or (_throttle_code(n) if not bitmask else None)
            seen = True
            if bitmask and not code:
                for bit, c in _THROTTLE_BITS:
                    if int(v) & bit:
                        active.add(c)
            elif code in THROTTLE_CODES and v > 0:
                active.add(code)
    if not seen:
        return None
    return [c for c in THROTTLE_CODES if c in active] or ["none"]


def rates(node_id, counters):
    """Per-second rates since the last query; counter reset = restart -> no rate."""
    now = time.time()
    with _LOCK:
        prev = _STATE.get(node_id)
        if prev and now - prev["t"] < 0.8:          # repeated call in quick succession
            return prev.get("r", {})
        r = {}
        if prev:
            dt = now - prev["t"]
            for k, v in counters.items():
                pv = prev["c"].get(k)
                if v is not None and pv is not None and v >= pv:
                    r[k] = (v - pv) / dt
        _STATE[node_id] = {"t": now, "c": counters, "r": r}
        return r


def push_hist(node_id, **vals):
    with _LOCK:
        h = _HIST.setdefault(node_id, {k: deque(maxlen=60) for k in HIST_KEYS})
        for k, v in vals.items():
            if k in h:
                h[k].append(v if v is not None else 0)
        return {k: list(v) for k, v in h.items()}


# ------------------------------------------------------------------ empty node skeleton
def blank(pub, engine=None):
    return {
        "id": pub["id"], "name": pub["name"], "role": pub.get("role"), "host": pub.get("host"),
        "ui": pub.get("ui"), "online": True, "service": pub.get("service"), "adapter": pub.get("service"),
        "model": None, "model_label": None, "engine": engine, "quant": None, "kv": None, "context": None,
        "speculation": [], "expert_cache_mib": None, "experts": None, "vision": None,
        "uptime_s": None, "started": None, "state": "idle", "phase": None,
        "live_tok_s": None, "live_prefill": None, "live_prompt": [None, None], "live_generated": None,
        "queued": 0, "in_flight": 0, "last_request_at": None,
        "gpus": [], "cpu": None, "cpu_name": None, "threads": None, "driver": None, "cuda": None,
        "ram_used": None, "ram_total": None, "storage": None,
        "history": {k: [] for k in HIST_KEYS},
        "totals": {"since": None, "requests": None, "prompt": None, "reused": None, "output": None,
                   "reuse_pct": None, "decode_avg": None, "prefill_avg": None,
                   "drafts_offered": None, "drafts_accepted": None, "draft_acc_pct": None,
                   "drafts_scope": "gesamt", "drafts_n": None,
                   "peak_decode": None, "peak_scope": "beobachtet", "best_prefill": None},
        "expert_hit": None, "expert_hit_scope": "", "expert_hit_n": None, "tiers": None,
        "conv_cache": None, "loop_guard": None,
        "last": {"prompt_n": None, "cache_n": None, "prefill": None, "decode": None, "at": None},
        "requests": [], "savings": None,
        "kv_usage": None, "ttft_ms": None, "models_loaded": None,
        # T1: p95 over the stored samples, context utilisation, GPU throttle codes
        "ttft_p95_ms": None, "ttft_p95_n": 0, "ttft_p95_min_n": p95_min_n(), "ttft_p95_exact": None,
        "ttft_p95_reason": None, "ttft_samples": [], "context_util": None, "throttle": None,
    }


def fill_t1(d, P, base=None, used=None, window_s=None, scale=1.0):
    """T1 fields of one node: p95 over the stored TTFT samples, context utilisation, throttle codes.
    Only what the engine actually reports is filled; a field the adapter cannot measure stays None,
    and p95 stays None below min_n samples with the i18n reason (t1.no_data) next to it."""
    if P:
        if base:
            d["ttft_samples"] = ttft_samples(d["id"], P, base, scale=scale)
        d["throttle"] = throttle_codes(P)
    r = ttft_p95(d["id"], window_s)
    d["ttft_p95_ms"] = None if r["p95"] is None else round(r["p95"] * 1000, 1)
    d["ttft_p95_n"], d["ttft_p95_min_n"], d["ttft_p95_exact"] = r["n"], r["min_n"], r["exact"]
    d["ttft_p95_reason"] = None if r["p95"] is not None else {
        "key": "t1.no_data", "params": {"n": r["n"], "min": r["min_n"]}}
    if used is not None:
        d["context_util"] = context_util(used, d.get("context"))
    return d


def _finish(d, busy, dec_rate, pf_rate=None):
    """Set live state, history and observed peaks."""
    d["state"] = "busy" if busy else "idle"
    d["phase"] = "decode" if busy and dec_rate else ("prefill" if busy else None)
    d["live_tok_s"] = dec_rate if busy and dec_rate else None
    d["live_prefill"] = pf_rate if busy and pf_rate else None
    h = push_hist(d["id"], tok_s=dec_rate or 0, prefill=pf_rate or 0)
    d["history"].update({k: h[k] for k in ("tok_s", "prefill")})
    d["totals"]["peak_decode"] = max(h["tok_s"]) or None
    d["totals"]["best_prefill"] = max(h["prefill"]) or None
    return d


def _counter_totals(d, prompt, output, requests=None, p_sec=None, o_sec=None, reused=None):
    t = d["totals"]
    t.update(prompt=prompt, output=output, requests=requests, reused=reused)
    if reused is not None and prompt:
        t["reuse_pct"] = reused / prompt * 100
    if o_sec:
        t["decode_avg"] = (output or 0) / o_sec
    if p_sec:
        t["prefill_avg"] = (prompt or 0) / p_sec


# ------------------------------------------------------------------ Engines
def _prom_family(d, P, srv, pre):
    """llama.cpp and TabbyAPI share this counter scheme (prefix llamacpp: / tabbyapi:)."""
    pt, gen = psum(P, pre + "prompt_tokens_total"), psum(P, pre + "tokens_predicted_total")
    ps, gs = psum(P, pre + "prompt_seconds_total"), psum(P, pre + "tokens_predicted_seconds_total")
    cached = psum(P, pre + "prompt_tokens_cached_total")
    # llama.cpp: prompt_tokens_total EXCLUDES cached tokens ("excluding cached tokens" in its HELP text),
    # so the prompt total is processed + cached and reuse is cached / (processed + cached).
    # prefill_avg stays processed tokens per prompt second (cached tokens cost no compute).
    excl_cached = pre == "llamacpp:" and cached is not None and pt is not None
    total = pt + cached if excl_cached else pt
    _counter_totals(d, total, gen, psum(P, pre + "requests_total"), ps, gs, cached)
    if excl_cached and ps:
        d["totals"]["prefill_avg"] = pt / ps
    acc, off = psum(P, pre + "spec_decode_accepted_tokens_total", pre + "spec_decode_num_accepted_tokens_total",
                    pre + "n_drafted_accepted_total"), \
        psum(P, pre + "spec_decode_draft_tokens_total", pre + "spec_decode_num_draft_tokens_total",
             pre + "n_drafted_total")
    if off:
        d["totals"].update(drafts_offered=off, drafts_accepted=acc, draft_acc_pct=(acc or 0) / off * 100)
    r = rates(d["id"], {"gen": gen, "pt": pt, "gs": gs, "ps": ps})
    # pure compute rate (tokens per compute second) instead of wall-clock rate, if available
    dec = r["gen"] / r["gs"] if r.get("gs") else r.get("gen")
    pf = r["pt"] / r["ps"] if r.get("ps") else r.get("pt")
    running = psum(P, pre + "requests_processing") or 0
    d["queued"] = psum(P, pre + "requests_deferred") or 0
    return running, dec, pf


SLOT_TRACK = {}      # server key -> {"slots": {slot_id: state}, "done": deque of finished requests}
SLOT_LOCK = threading.Lock()
SLOT_KEEP = 20


def _slot_requests(key, slots, now):
    """Estimated per-request rows for llama.cpp, which keeps no request log of its own.

    /slots shows the running task of each slot (id_task, prompt/cache/processed tokens, n_decoded) and
    resets the counters when the slot goes idle. Followed across polls, a task ends when its slot goes
    idle or shows another id_task. Exact: prompt and cached tokens. Estimated (poll granularity, about
    one poll interval): duration, output tokens, prefill and decode rates. Tasks shorter than one poll
    are not seen at all. Rows carry est=True. Returns the finished rows, newest first."""
    with SLOT_LOCK:
        st = SLOT_TRACK.setdefault(key, {"slots": {}, "done": deque(maxlen=SLOT_KEEP)})
        seen = set()
        for s in slots if isinstance(slots, list) else []:
            if not isinstance(s, dict) or s.get("id") is None:
                continue
            sid, task, busy = s["id"], s.get("id_task"), bool(s.get("is_processing"))
            seen.add(sid)
            cur = st["slots"].get(sid)
            if cur and (not busy or cur["task"] != task):
                st["done"].appendleft(_slot_row(st["slots"].pop(sid)))
                cur = None
            if not busy:
                continue
            nt = (s.get("next_token") or [{}])[0] or {}
            dec = nt.get("n_decoded") or 0
            if cur is None:
                cur = st["slots"][sid] = {"task": task, "t0": now, "t_dec": None, "dec0": 0,
                                          "prompt": 0, "cache": 0, "processed": 0, "dec": 0, "last": now}
            # n_prompt_tokens grows with every generated token (prompt + output so far), so the prompt
            # length is processed + cached, matching the server's own timings (prompt_n + cache_n).
            cur["cache"] = max(cur["cache"], s.get("n_prompt_tokens_cache") or 0)
            cur["processed"] = max(cur["processed"], s.get("n_prompt_tokens_processed") or 0)
            cur["prompt"] = cur["processed"] + cur["cache"]
            if dec and cur["t_dec"] is None:
                cur["t_dec"], cur["dec0"] = now, dec
            cur["dec"] = max(cur["dec"], dec)
            cur["last"] = now
        for sid in [x for x in st["slots"] if x not in seen]:       # slot vanished (restart, fewer slots)
            st["done"].appendleft(_slot_row(st["slots"].pop(sid)))
        return list(st["done"])


def _slot_row(c):
    dur = max(c["last"] - c["t0"], 0.0)
    pre_s = (c["t_dec"] - c["t0"]) if c["t_dec"] is not None else None
    dec_s = (c["last"] - c["t_dec"]) if c["t_dec"] is not None else None
    new = c["processed"]
    return {"time": c["t0"], "duration_s": round(dur, 1), "finish": None, "est": True,
            "prompt": c["prompt"] or None, "reused": c["cache"], "output": c["dec"],
            "prefill": round(new / pre_s, 1) if pre_s and pre_s > 0 and new else None,
            "decode": round((c["dec"] - c["dec0"]) / dec_s, 1) if dec_s and dec_s > 0 and c["dec"] > c["dec0"] else None,
            "hit": None, "drafts": [None, None]}


def poll_llamacpp(srv, pub):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, "llama.cpp")
    props = _get(u, "/props", k)
    dgs = props.get("default_generation_settings") or {}
    d["context"] = dgs.get("n_ctx") or props.get("n_ctx")
    name = str(props.get("model_alias") or props.get("model_path") or "")
    d["model"] = basename(name.replace("\\", "/")) or None          # alias is often the full path
    if props.get("build_info"):
        d["engine"] = "llama.cpp " + str(props["build_info"])
    slots, _ = _try(u, "/slots", [k] if k else [])
    busy_slots = sum(1 for s in slots if isinstance(s, dict) and s.get("is_processing")) if isinstance(slots, list) else 0
    if isinstance(slots, list):
        d["speculation"] = [f"{len(slots)} Slots"]
        d["requests"] = _slot_requests(pub["id"], slots, time.time())
        if d["requests"]:
            d["last_request_at"] = d["requests"][0]["time"]
    text, _ = _try(u, "/metrics", [k] if k else [], raw=True)
    P = parse_prom(text) if text else {}
    running, dec, pf = _prom_family(d, P, srv, "llamacpp:") if P else (0, None, None)
    # T1: llama.cpp has no per-request TTFT histogram, so p95 stays None; the throttle codes come
    # from whatever the exporter reports.
    fill_t1(d, P)
    d["in_flight"] = max(int(running), busy_slots)
    return _finish(d, d["in_flight"] > 0, dec, pf)


def poll_tabbyapi(srv, pub):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, "TabbyAPI")
    m, _ = _try(u, "/v1/model", [k] if k else [])
    if isinstance(m, dict):
        d["model"] = m.get("id")
        p = m.get("parameters") or {}
        d["context"] = p.get("max_seq_len")
        d["kv"] = p.get("cache_mode")
    st, _ = _try(u, "/v1/status", [k] if k else [])
    if isinstance(st, dict) and isinstance(st.get("backend"), dict):
        d["engine"] = "TabbyAPI · " + str(st["backend"].get("name", ""))
    text, _ = _try(u, "/metrics", [k] if k else [], raw=True)
    P = parse_prom(text) if text else {}
    running, dec, pf = _prom_family(d, P, srv, "tabbyapi:") if P else (0, None, None)
    # T1: TabbyAPI has no per-request TTFT histogram either, so only the throttle codes can be read.
    fill_t1(d, P)
    d["in_flight"] = int(running)
    return _finish(d, running > 0, dec, pf)


def _vllm_like(d, P, pre):
    running = psum(P, pre + "num_requests_running") or 0
    d["queued"] = psum(P, pre + "num_requests_waiting") or 0
    kv = psum(P, pre + "kv_cache_usage_perc", pre + "gpu_cache_usage_perc")
    d["kv_usage"] = clamp_pct(kv * 100) if kv is not None else None   # gauge can skew after a restart
    pt, gen = psum(P, pre + "prompt_tokens_total"), psum(P, pre + "generation_tokens_total")
    hits = psum(P, pre + "prefix_cache_hits_total", pre + "gpu_prefix_cache_hits_total")
    q = psum(P, pre + "prefix_cache_queries_total", pre + "gpu_prefix_cache_queries_total")
    _counter_totals(d, pt, gen, psum(P, pre + "request_success_total"))
    if hits is not None and q:
        d["totals"]["reuse_pct"] = hits / q * 100
    ttft = pmean(P, pre + "time_to_first_token_seconds")
    d["ttft_ms"] = ttft * 1000 if ttft is not None else None
    # T1: p95 of the same histogram, but over the stored samples of the window, not since start.
    fill_t1(d, P, pre + "time_to_first_token_seconds")
    acc, drafts = psum(P, pre + "spec_decode_num_accepted_tokens_total"), psum(P, pre + "spec_decode_num_draft_tokens_total")
    if drafts:
        d["totals"].update(drafts_offered=drafts, drafts_accepted=acc, draft_acc_pct=(acc or 0) / drafts * 100)
    d["model"] = plabel(P, "model_name", pre + "num_requests_running", pre + "generation_tokens_total")
    r = rates(d["id"], {"gen": gen, "pt": pt})
    d["in_flight"] = int(running)
    return running, r.get("gen"), r.get("pt")


def _openai_model(d, u, k):
    m, _ = _try(u, "/v1/models", [k] if k else [])
    if isinstance(m, dict) and m.get("data"):
        first = m["data"][0]
        d["model"] = d["model"] or first.get("id")
        d["context"] = d["context"] or first.get("max_model_len") or first.get("context_length")
        if len(m["data"]) > 1:
            d["models_loaded"] = [x.get("id") for x in m["data"]][:8]


def poll_vllm(srv, pub, pre="vllm:", label="vLLM"):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, label)
    text, _ = get_any(u, "/metrics", [k] if k else [], raw=True)
    P = parse_prom(text)
    running, dec, pf = _vllm_like(d, P, pre)
    _openai_model(d, u, k)
    v, _ = _try(u, "/version")
    if isinstance(v, dict) and v.get("version"):
        d["engine"] = f"{label} {v['version']}"
    return _finish(d, running > 0, dec, pf)


def poll_aphrodite(srv, pub):
    return poll_vllm(srv, pub, "aphrodite:", "Aphrodite")


def poll_sglang(srv, pub):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, "SGLang")
    info, _ = _try(u, "/get_server_info", [k] if k else [])
    if isinstance(info, dict):
        d["model"] = basename(str(info.get("served_model_name") or info.get("model_path") or "")) or None
        d["context"] = info.get("context_length")
        if info.get("version"):
            d["engine"] = f"SGLang {info['version']}"
        d["kv"] = info.get("kv_cache_dtype")
    text, _ = _try(u, "/metrics", [k] if k else [], raw=True)
    running = dec = pf = 0
    if text:
        P = parse_prom(text)
        running = psum(P, "sglang:num_running_reqs") or 0
        d["queued"] = psum(P, "sglang:num_queue_reqs") or 0
        tu = psum(P, "sglang:token_usage")
        d["kv_usage"] = clamp_pct(tu * 100) if tu is not None else None
        pt, gen = psum(P, "sglang:prompt_tokens_total"), psum(P, "sglang:generation_tokens_total")
        _counter_totals(d, pt, gen, psum(P, "sglang:num_requests_total"))
        chr_ = psum(P, "sglang:cache_hit_rate")
        if chr_ is not None:
            d["totals"]["reuse_pct"] = chr_ * 100
        ttft = pmean(P, "sglang:time_to_first_token_seconds")
        d["ttft_ms"] = ttft * 1000 if ttft is not None else None
        # T1: SGLang reports used tokens and the context length, so context utilisation is measured
        # here and not guessed; the p95 comes from the stored samples of the window.
        fill_t1(d, P, "sglang:time_to_first_token_seconds", used=psum(P, "sglang:num_used_tokens"))
        r = rates(d["id"], {"gen": gen, "pt": pt})
        dec = psum(P, "sglang:gen_throughput") or r.get("gen")
        pf = r.get("pt")
    _openai_model(d, u, k)
    d["in_flight"] = int(running)
    return _finish(d, running > 0, dec, pf)


def poll_tgi(srv, pub):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, "TGI")
    info, _ = _try(u, "/info", [k] if k else [])
    if isinstance(info, dict):
        d["model"] = basename(str(info.get("model_id") or "")) or None    # HF id "org/Model" -> "Model"
        d["context"] = info.get("max_total_tokens") or info.get("max_input_tokens")
        if info.get("version"):
            d["engine"] = f"TGI {info['version']}"
        d["quant"] = info.get("model_dtype")
    text, _ = _try(u, "/metrics", [k] if k else [], raw=True)
    running = dec = pf = 0
    if text:
        P = parse_prom(text)
        running = psum(P, "tgi_batch_current_size") or 0
        d["queued"] = psum(P, "tgi_queue_size") or 0
        gen = psum(P, "tgi_request_generated_tokens_sum")
        pt = psum(P, "tgi_request_input_length_sum")
        _counter_totals(d, pt, gen, psum(P, "tgi_request_success", "tgi_request_count"))
        tpt = pmean(P, "tgi_request_mean_time_per_token_duration")
        if tpt:
            d["totals"]["decode_avg"] = 1 / tpt
        r = rates(d["id"], {"gen": gen, "pt": pt})
        dec, pf = r.get("gen"), r.get("pt")
        # T1: TGI reports no per-request TTFT histogram, so p95 stays None; the throttle codes come
        # from the exporter fields that are actually present.
        fill_t1(d, P)
    d["in_flight"] = int(running)
    return _finish(d, running > 0, dec, pf)


def poll_ollama(srv, pub):
    u = srv["url"]
    d = blank(pub, "Ollama")
    v, _ = _try(u, "/api/version")
    if isinstance(v, dict) and v.get("version"):
        d["engine"] = f"Ollama {v['version']}"
    ps = _get(u, "/api/ps")
    models = ps.get("models") or []
    if models:
        m0 = models[0]
        d["model"] = m0.get("name") or m0.get("model")
        d["context"] = m0.get("context_length")
        det = m0.get("details") or {}
        d["quant"] = det.get("quantization_level")
        d["models_loaded"] = [m.get("name") for m in models][:8]
        vram = sum((m.get("size_vram") or 0) for m in models)
        d["speculation"] = [f"VRAM {vram / 2**30:.1f} GiB"] if vram else []
        d["state"] = "loaded"
    # Ollama has no counters (no /metrics) - throughput only measurable via a proxy
    _finish(d, False, None)
    d["state"] = "loaded" if models else "idle"
    return d


def poll_lmstudio(srv, pub):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, "LM Studio")
    m, _ = get_any(u, "/api/v0/models", [k] if k else [])
    loaded = [x for x in (m.get("data") or []) if x.get("state") == "loaded"]
    if loaded:
        x = loaded[0]
        d["model"] = x.get("id")
        d["context"] = x.get("loaded_context_length") or x.get("max_context_length")
        d["quant"] = x.get("quantization")
        d["models_loaded"] = [y.get("id") for y in loaded][:8]
    _finish(d, False, None)
    d["state"] = "loaded" if loaded else "idle"
    return d


def poll_koboldcpp(srv, pub):
    u, k = srv["url"], srv.get("key")
    d = blank(pub, "KoboldCpp")
    v, _ = _try(u, "/api/extra/version", [k] if k else [])
    if isinstance(v, dict) and v.get("version"):
        d["engine"] = f"KoboldCpp {v['version']}"
    m, _ = _try(u, "/api/v1/model", [k] if k else [])
    if isinstance(m, dict):
        d["model"] = str(m.get("result") or "").replace("koboldcpp/", "") or None
    c, _ = _try(u, "/api/extra/true_max_context_length", [k] if k else [])
    if isinstance(c, dict):
        d["context"] = c.get("value")
    perf, _ = _try(u, "/api/extra/perf", [k] if k else [])
    busy, dec = False, None
    if isinstance(perf, dict):
        busy = perf.get("idle") in (0, False)
        d["queued"] = perf.get("queue") or 0
        d["totals"]["requests"] = perf.get("total_gens")
        if perf.get("last_eval") and perf.get("last_token_count"):
            d["last"]["decode"] = perf["last_token_count"] / perf["last_eval"] if perf["last_eval"] > 0 else None
        d["uptime_s"] = perf.get("uptime")
        dec = d["last"]["decode"] if busy else None
    d["in_flight"] = 1 if busy else 0
    return _finish(d, busy, dec)


def poll_triton(srv, pub):
    u = srv["url"]
    d = blank(pub, "Triton")
    v, _ = _try(u, "/v2")
    if isinstance(v, dict):
        d["engine"] = f"Triton {v.get('version', '')}".strip()
    host = srv["host"]
    text, _ = _try(f"http://{host}:{srv.get('metrics_port', 8002)}", "/metrics", raw=True)
    running = dec = 0
    if text:
        P = parse_prom(text)
        running = psum(P, "nv_inference_pending_request_count") or 0
        _counter_totals(d, None, None, psum(P, "nv_inference_request_success"))
        r = rates(d["id"], {"req": psum(P, "nv_inference_request_success")})
        d["last"]["decode"] = None
        gpus = {}
        for name, field in (("nv_gpu_utilization", "util"), ("nv_gpu_memory_used_bytes", "mem_used"),
                            ("nv_gpu_memory_total_bytes", "mem_total"), ("nv_gpu_power_usage", "power"),
                            ("nv_gpu_power_limit", "power_limit")):
            for lab, val in P.get(name, []):
                g = gpus.setdefault(lab.get("gpu_uuid", "0"), {"index": len(gpus), "name": "GPU", "pcie": None})
                g[field] = val * 100 if field == "util" else val   # Triton reports utilization as 0.0-1.0
        d["gpus"] = list(gpus.values())
        d["speculation"] = [f"{r.get('req', 0):.1f} req/s"] if r.get("req") else []
        # T1: Triton's first-response histogram is per request, so it can feed the percentile; the
        # throttle codes are read from the same exposition when the exporter reports them.
        fill_t1(d, P, "nv_inference_first_response_histogram_ms", scale=0.001)   # ms -> s
    d["in_flight"] = int(running)
    return _finish(d, running > 0, dec)


def poll_openai(srv, pub):
    d = blank(pub, "OpenAI-API")
    _openai_model(d, srv["url"], srv.get("key"))
    _finish(d, False, None)
    d["state"] = "loaded"
    return d


POLL = {"llamacpp": poll_llamacpp, "vllm": poll_vllm, "sglang": poll_sglang, "tgi": poll_tgi,
        "tabbyapi": poll_tabbyapi, "ollama": poll_ollama, "lmstudio": poll_lmstudio,
        "koboldcpp": poll_koboldcpp, "triton": poll_triton, "aphrodite": poll_aphrodite, "openai": poll_openai}


# ------------------------------------------------------------------ Detection
def detect(base, keys, allowed=None):
    """Which engine runs at base? -> (service, key) or None. GET requests only, short timeouts.
    allowed: set of enabled engines (None = all). Order: unambiguous endpoints first,
    metric prefix and /v1/models last."""
    on = (lambda svc: True) if allowed is None else (lambda svc: svc in allowed)
    if allowed is not None and not allowed:
        return None

    def j(path, use_keys=True):
        return _try(base, path, keys if use_keys else (), timeout=1.0)

    v, k = j("/get_server_info") if on("sglang") else (None, None)
    if isinstance(v, dict) and ("model_path" in v or "tp_size" in v or "served_model_name" in v):
        return "sglang", k
    v, k = j("/.well-known/serviceinfo") if on("tabbyapi") else (None, None)
    if isinstance(v, dict) and re.search(r"tabby|exllama", json.dumps(v), re.I):
        return "tabbyapi", k
    v, k = j("/props") if on("llamacpp") else (None, None)
    if isinstance(v, dict) and "default_generation_settings" in v:
        return "llamacpp", k
    v, k = j("/info") if on("tgi") else (None, None)
    if isinstance(v, dict) and ("router" in v or ("model_id" in v and "max_total_tokens" in v)):
        return "tgi", k
    v, k = j("/api/extra/version") if on("koboldcpp") else (None, None)
    if isinstance(v, dict) and str(v.get("result", "")).lower() == "koboldcpp":
        return "koboldcpp", k
    v, _ = j("/api/version", False) if on("ollama") else (None, None)
    if isinstance(v, dict) and "version" in v and len(v) <= 3:
        t, _ = j("/api/tags", False)
        if isinstance(t, dict) and "models" in t:
            return "ollama", None
    v, k = j("/api/v0/models") if on("lmstudio") else (None, None)
    if isinstance(v, dict) and isinstance(v.get("data"), list) and \
            all(isinstance(x, dict) and ("state" in x or "compatibility_type" in x) for x in v["data"]):
        return "lmstudio", k
    v, _ = j("/v2", False) if on("triton") else (None, None)
    if isinstance(v, dict) and str(v.get("name", "")).lower() == "triton":
        return "triton", None
    text, k = _try(base, "/metrics", keys, raw=True, timeout=1.0) \
        if any(on(x) for x in ("vllm", "sglang", "llamacpp", "tabbyapi", "aphrodite", "tgi")) else (None, None)
    if isinstance(text, str):
        for prefix, svc in (("vllm:", "vllm"), ("sglang:", "sglang"), ("llamacpp:", "llamacpp"),
                            ("tabbyapi:", "tabbyapi"), ("aphrodite:", "aphrodite"), ("tgi_", "tgi")):
            if on(svc) and re.search(r"^" + re.escape(prefix), text, re.M):
                return svc, k
    v, k = j("/v1/models") if on("openai") else (None, None)
    # fallback only with at least one model - gateways/proxies with an empty list are not an engine
    if isinstance(v, dict) and v.get("object") == "list" and isinstance(v.get("data"), list) and v["data"]:
        return "openai", k
    return None


def poll(srv, pub):
    return POLL[srv["service"]](srv, pub)
