#!/usr/bin/env python3
"""B3: rule-based insights from the stored history only - stdlib only, no ML, no invented thresholds.

Input shape: store.points_between(node_id, start, end) returns (level, points). A point is {ts, n, <key>: value};
on a rollup level "n" is the number of raw samples inside that bucket and every key is the average over
them, so a rule that needs a percentile cannot be computed from those averages - see store.py. On the raw
level one point is one poll, which is why the median rules can use the points directly there.

Read-only by construction: this module only calls store.points_between(), store.p95_between() and
store.options(), never
record(), prune() or any INSERT/DELETE. It does not touch health states and it does not fire alerts - an
insight is a number with its window, not a state change.

Every rule states its window and its minimum sample count. Below the minimum the field is None plus the
i18n reason key "ins.insufficient_data" (never 0, never a guessed number). A metric the engine did not
report for a point stays absent from that point, so a rule that has no values returns None.

Two data sources, and the answer must say which one it used:
  - raw samples, when the window is inside store's raw retention;
  - rollup buckets (bucket averages), when the window is larger than raw retention. The rollups carry
    n = samples per bucket, so "n" here always means samples, not points - that is what a rule counts.

Window arithmetic: a rule works on two windows of the same size, the current one and the previous one, so
the caller passes an anchor `now` (defaulting to the wall clock). Everything inside this module floors it
with int(), because store computes buckets as ts - ts % BUCKET_S and a float anchor would shift every
window boundary by the fraction of a second. Both windows are half-open and read through store's explicit
window form (points_between / p95_between): current = [now - W, now + 1), previous = [now - 2W, now - W),
so the clock second belongs to the current half and no row or bucket is read by both halves. Counting and
the percentile use the same window rule, so a rule cannot count samples on one read path and compute its
value on another.
"""
import statistics
import time

try:
    import store                      # server.py registers its instance in sys.modules
except ImportError:                   # loaded by path from another process (a test run)
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location("store", __file__.rsplit("/", 1)[0] + "/store.py")
    store = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(store)

# Rules and their minimum sample count. A rule that cannot meet its minimum returns None, not a number.
MIN_N = 20                # samples per window for a trend median (rule 1)
P95_MIN_N = None          # samples per window for a p95: None = store's configured p95_min_n (default 20)
P95_FACTOR = 1.5          # rule 2: current p95 must be more than this times the previous window's p95

# Keys of a point that carry the trend values. on / in_flight are state flags, not metrics, so they are
# not medians; "n" is the sample count of the bucket and is never a metric.
TREND_KEYS = ("prefill", "tok_s")
IDLE_KEY = "in_flight"

RANGES = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}
DEFAULT_RANGE = "1h"

# Points this module asks store for. Deliberately larger than store.MAX_POINTS (500): a rule that counts
# samples or classifies buckets needs the whole window, and on a 30 d window store's own cap would return
# one day bucket. store applies a cap only when the bucket count exceeds it, so this is not a widening of
# any existing limit - it is the number of points an insight rule can actually read.
INSIGHT_MAX_POINTS = 100000


def _median(values):
    """Median of the values that exist. None when there is nothing - an engine that reports no value for
    a metric contributes no point, so the median is never built from a filled-in 0."""
    v = [float(x) for x in values if isinstance(x, (int, float)) and not isinstance(x, bool)]
    return statistics.median(v) if v else None


def _opts():
    """store's live options through its public, side-effect-free store.options() (config.json can change
    the retention and the p95 minimum, so module constants would be wrong)."""
    try:
        return store.options() or {}
    except Exception:
        return {}


def _raw_retention():
    """Raw retention as store has it: a rule that hard-codes 86400 would claim raw data it cannot read."""
    try:
        return int(_opts().get("raw_retention_s") or 0)
    except Exception:
        return 0


def _p95_min_n(min_n=None):
    """The p95 minimum: an explicit value wins, else store's configured p95_min_n, else 20."""
    try:
        return int(min_n or _opts().get("p95_min_n") or 20)
    except (TypeError, ValueError):
        return 20


def _source(window_s, now=None):
    """(source, window_s): "raw" or "rollup". A window larger than the raw retention can only read bucket
    averages, so every insight has to report which of the two it used (i18n key ins.from_rollup)."""
    window_s = int(window_s)
    return ("rollup" if window_s > _raw_retention() else "raw"), window_s


def _window(node_id, start, end):
    """Points of one node inside the half-open window [start, end), read through store.points_between().

    max_points comes from this module (INSIGHT_MAX_POINTS), not from store's default: store caps a window at
    its own MAX_POINTS (500), which on a 30 d window is one day bucket - far too few points to classify idle
    against load or to count samples. The cap only bites when the bucket count exceeds it.
    The aggregation itself is still store's single GROUP BY, not a second one here."""
    level, pts = store.points_between(node_id, int(start), int(end), INSIGHT_MAX_POINTS)
    return ("raw" if level == "raw" else "rollup"), sorted(pts, key=lambda p: p["ts"])


def _samples(points, source=None):
    """Sample count of a window. On a rollup level "n" is the number of raw samples inside the bucket, so
    summing it counts samples. On the raw level one point is one poll - one sample - and store's "n" there is
    the number of KEY ROWS written at that second (store builds a raw point by counting rows per ts), not a
    sample count: two metrics seeded in the same second give n = 2 for one poll. So the level decides the
    counting, and it has to be taken from the level store reported, not inferred from "n" being present.
    Counting key rows as samples inflated every raw window by the number of metrics per poll."""
    if not points:
        return 0
    if source == "rollup":
        return sum(int(p.get("n") or 0) for p in points)
    return len(points)


def _median_rule(node_id, key, start, end, min_n=MIN_N):
    """Rule 1 shape: median of one metric over a window. Below min_n samples the value is None with
    ins.insufficient_data, so the caller can show why there is no number.

    The point limit is this module's INSIGHT_MAX_POINTS (see _window), not store's default cap - on a 30 d
    window store's own MAX_POINTS of 500 would leave only one day bucket."""
    source, pts = _window(node_id, start, end)
    n = _samples(pts, source)
    # A median of five values is still a number, but it is not what this rule reports: below min_n the field stays
    # None with its reason, so a small sample cannot be read as a trend. Reporting the number and the reason at the
    # same time would let a caller show a value it has just declared invalid.
    val = _median(p.get(key) for p in pts if key in p) if n >= min_n else None
    return {"source": source, "samples": n, "value": val,
            "message_key": None if val is not None else "ins.insufficient_data"}


def trend(node_id, window_s, min_n=MIN_N, now=None):
    """Trend for one node over the range switch: current window against the previous window of the same
    size. Direction only when both windows have at least min_n samples - otherwise the change is None.

    Returns {prefill: {...}, decode: {...}}, each with value, previous, change_pct, direction and its own
    message_key (insufficient_data per window). Keys follow the i18n names: prefill / decode.
    """
    window_s = int(window_s)
    anchor = int(now or time.time())
    out = {}
    for key, name in (("prefill", "prefill"), ("tok_s", "decode")):
        # Current window [anchor - W, anchor + 1); previous window of the same size [anchor - 2W, anchor - W).
        cur = _median_rule(node_id, key, anchor - window_s, anchor + 1, min_n)
        prev = _median_rule(node_id, key, anchor - 2 * window_s, anchor - window_s, min_n)
        entry = dict(cur)
        entry["previous"] = prev["value"]
        entry["previous_samples"] = prev["samples"]
        if cur["value"] is not None and prev["value"] is not None and \
                cur["samples"] >= min_n and prev["samples"] >= min_n:
            delta = cur["value"] - prev["value"]
            entry["change_pct"] = round(100.0 * delta / prev["value"], 2) if prev["value"] else None
            if entry["change_pct"] is None:
                entry["message_key"] = "ins.insufficient_data"
            else:
                entry["direction"] = "up" if delta > 0 else ("down" if delta < 0 else "flat")
        else:
            entry["change_pct"] = None
            entry["direction"] = None
            # Both windows must be above the minimum before a direction is reported at all.
            if cur["samples"] < min_n or prev["samples"] < min_n:
                entry["message_key"] = "ins.insufficient_data"
        out[name] = entry
    return out




def p95_rule(node_id, key, start, end, min_n=P95_MIN_N):
    """p95 of one key over the half-open window [start, end), through store.p95_between() - store's single
    percentile definition, no SQL of its own. "samples" is the count of THIS key in the same window, taken
    from the same call, so the count and the value can never come from two read paths with different
    bounds. Below min_n the value is None with ins.insufficient_data instead of a single-sample number;
    exact False means the window was answered from per-bucket percentiles (raw rows already pruned)."""
    min_n = _p95_min_n(min_n)
    val, n, exact = store.p95_between(node_id, key, int(start), int(end), min_n)
    source = "raw" if exact else "rollup"
    return {"source": source, "samples": n, "value": val, "exact": exact,
            "message_key": None if (val is not None and n >= min_n) else "ins.insufficient_data"}


def degradation(node_id, window_s, factor=P95_FACTOR, min_n=P95_MIN_N, now=None):
    """Rule 2: p95 TTFT in the current window more than factor times the previous window's p95, with at
    least min_n samples in both windows. On noise (ratio below the factor) nothing is reported - a rule
    that fires on its own noise floor is not a degradation rule."""
    window_s = int(window_s)
    anchor = int(now or time.time())
    min_n = _p95_min_n(min_n)
    # Each window is read over its own half-open [start, end), so the two windows stay separate.
    cur = p95_rule(node_id, store.TTFT_KEY, anchor - window_s, anchor + 1, min_n)
    prev = p95_rule(node_id, store.TTFT_KEY, anchor - 2 * window_s, anchor - window_s, min_n)
    # Source of the rule as a whole: the two windows can sit on different levels when the window straddles raw
    # retention - the current half reads rows, the previous half reads buckets. Say which one was used, and say when
    # the two halves disagree instead of reporting one level as if it covered both.
    out = {"rule": "ins.degraded_p95", "factor": factor, "min_n": min_n,
           # Same rule as _median_rule: below min_n the field is None with its reason. store.p95_between() already returns
           # None below its own minimum; this module's min_n is reported alongside so both numbers are visible.
           "source": cur["source"] if cur["source"] == prev["source"] else "mixed",
           "current": cur, "previous": prev, "ratio": None, "fired": False,
           "message_key": None}
    if cur["value"] is None or prev["value"] is None:
        out["message_key"] = "ins.insufficient_data"
    elif cur["samples"] < min_n or prev["samples"] < min_n:
        out["message_key"] = "ins.insufficient_data"
    else:
        out["ratio"] = round(cur["value"] / prev["value"], 4)
        if out["ratio"] > factor:
            out["fired"] = True
            out["message_key"] = "ins.degraded_p95"
    return out


def idle_split(node_id, window_s, now=None):
    """Rule 3: buckets with in_flight > 0 kept apart from buckets where it is zero. A benchmark number and
    a live number averaged together are not comparable, which is the point B1 needs - so this reports the
    two halves as data and decides nothing about which one is "the" value.

    One limit of the store has to be reported here rather than worked around: in_flight is stored as one row
    per second like every other key, so a raw point carries it only for the seconds where it was written.
    A live poll writes it on every round (server.py's sampler), but a point that has no in_flight row cannot
    be classified - it is counted as `unclassified`, not silently put into the idle half. On a rollup level
    in_flight is the average over the bucket, so a bucket counts as load only when that average is above zero."""
    anchor = int(now or time.time())
    source, pts = _window(node_id, anchor - int(window_s), anchor + 1)
    n = _samples(pts, source)
    out = {"rule": "ins.idle_split", "source": source, "samples": n,
           "load_buckets": 0, "idle_buckets": 0, "unclassified": 0,
           "load_samples": 0, "idle_samples": 0, "metrics": {}, "message_key": None}
    keys = sorted({k for p in pts for k in p if k not in ("ts", "n", IDLE_KEY)})
    for key in keys:
        load = [float(p[key]) for p in pts if isinstance(p.get(key), (int, float)) and p.get(IDLE_KEY)]
        idle = [float(p[key]) for p in pts if isinstance(p.get(key), (int, float)) and not p.get(IDLE_KEY)]
        out["metrics"][key] = {"load": _median(load), "idle": _median(idle),
                               "load_points": len(load), "idle_points": len(idle)}
    for p in pts:
        if IDLE_KEY not in p:
            out["unclassified"] += 1
            continue
        # On the raw level one point is one poll, so its "n" (store's key-row count for that second) is not a
        # sample count; only on a rollup level "n" is the number of samples inside the bucket. Same rule as
        # _samples(): the level decides it, taken from the source store reported.
        count = int(p.get("n") or 1) if source == "rollup" else 1
        if p[IDLE_KEY]:
            out["load_buckets"] += 1
            out["load_samples"] += count
        else:
            out["idle_buckets"] += 1
            out["idle_samples"] += count
    if not pts:
        out["message_key"] = "ins.no_history"
    elif out["load_samples"] < MIN_N and out["idle_samples"] < MIN_N:
        out["message_key"] = "ins.insufficient_data"
    return out


def evaluate(node_id, rng=None, window_s=None, min_n=MIN_N, p95_min_n=P95_MIN_N, factor=P95_FACTOR, now=None):
    """All rules for one node. Returns the insight object the endpoint answers; read-only.

    Every rule reports its own source (raw samples or rollup buckets) plus the module-level source for the
    window as a whole, so a window larger than raw retention is never presented as if it were raw data."""
    node_id = str(node_id or "").strip()[:120]
    if not node_id:
        return {"ok": False, "node": None, "error": "ins.no_history"}

    now = int(now or time.time())
    p95_min_n = _p95_min_n(p95_min_n)
    source, window_s = _source(window_s if window_s is not None else RANGES.get(rng, 3600), now)
    out = {
        "ok": True,
        "node": node_id,
        "range": rng if rng in RANGES else DEFAULT_RANGE,
        "window_s": window_s,
        "min_n": min_n,
        "p95_min_n": p95_min_n,
        "p95_factor": factor,
        # Retention honesty: the whole window is answered from bucket averages when it exceeds raw retention.
        "from_rollup": source == "rollup",
        "source": source,
        "raw_retention_s": _raw_retention(),
        "rules": {},
        "message_key": None,
    }

    lvl, pts = _window(node_id, now - window_s, now + 1)
    total = _samples(pts, lvl)
    if not total:
        out["message_key"] = "ins.no_history"
    out["samples"] = total

    # Rule 1 reports its source per metric (each metric is read through its own window), so the flag has to be set
    # inside the entries, not on the rule object itself. Rules 2 and 3 report one source for their whole window.
    out["rules"]["trend"] = trend(node_id, window_s, min_n, now)
    for entry in out["rules"]["trend"].values():
        entry.setdefault("from_rollup", entry["source"] == "rollup")
    out["rules"]["degradation"] = degradation(node_id, window_s, factor, p95_min_n, now)
    out["rules"]["idle_split"] = idle_split(node_id, window_s, now)
    for rule in (out["rules"]["degradation"], out["rules"]["idle_split"]):
        rule.setdefault("from_rollup", rule["source"] == "rollup")
    return out
