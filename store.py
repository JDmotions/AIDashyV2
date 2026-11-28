#!/usr/bin/env python3
"""H2: SQLite history for the cluster dashboard - stdlib only (sqlite3), no daemon, no DB server.

Schema, in one sentence: the raw table is narrow (`samples(ts, node_id, key, value)`) instead of
wide because a node reports only the metrics it actually has (third-party adapters report no GPU
data), so a wide table would need one NULL column per metric and a migration for every new key,
while the narrow table writes one row per reported metric and both the rollups and the range query
aggregate with a single GROUP BY.

Tables:
  samples (ts, node_id, key, value)                                one row per poll and metric
  rollups (level, bucket, node_id, key, n, avg, vmin, vmax, p95)  minute / hour / day, built on write

p95, in one sentence: n/avg/vmin/vmax cannot carry a percentile (a percentile needs the values, not a
running aggregate), so the rollup gets one nullable p95 column that is added with ALTER TABLE after
PRAGMA table_info - CREATE TABLE IF NOT EXISTS never changes an existing table, and ALTER keeps the
existing file readable for health.py, alerts.py and /api/history, while a new table would need a
backfill plus a second code path in every reader. The column is filled from the raw rows of its own
bucket at write time (exact), and once those rows are pruned the stored value stays as it is.

Keys: record() stores every numeric key of a sample, not only SAMPLE_KEYS - SAMPLE_KEYS is the
documented shape, but a new key (T1's ttft) must not be dropped silently. P95_KEYS lists the keys
that also get a percentile per bucket.

Retention is enforced when writing, not by a cron: raw rows live RETENTION_RAW_S (24 h), rollup
rows RETENTION_S (30 d); the delete runs at most once every CHECK_WRITES writes.

Sample shape - the seam health.py documents: a dict with "ts" plus online, in_flight, tok_s,
prefill, cpu, gpu_util, gpu_temp, gpu_power, err_n, metric_n (online as 1/0), plus gpu_bad_n,
which server.py adds from health.gpu_bad_n() so the degraded rule sees every GPU. A metric the node
does not report gets no row, so a point only carries the keys it has.

Locking: one connection per module instance under STORE_LOCK, plus a file lock on <db>.lock.
server.py registers its instance as sys.modules["store"] and health.py/engines.py reuse it, so the
service normally runs one instance. Anything that still loads this file by path on its own (a test,
a maintenance script, a second process) gets its own globals: a Python lock cannot be shared between
instances, a file lock can, so the file lock is the shared access. All instances resolve to the same
DB file because init() writes the path into CD_HISTORY_DB. Within one process the file lock is per
descriptor, so STORE_LOCK still serialises the threads.
Every read and write takes both locks, so inside one instance the sampler writer and the request
readers are serialised and WAL buys nothing there. WAL matters only across connections - another
instance or process reading while this one writes. busy_timeout (5 s) covers a transient "database is
locked" from such a connection; there is no separate reconnect path for it, a hard error drops the
connection (see "Error path"). The seam to health.py does not change: points(node_id, window_s,
max_points) keeps its signature.

Error path: every statement goes through _db(), which rolls back when a statement fails - otherwise
record() leaves an open transaction on the shared connection - and drops the connection after a hard
DB error (corrupt image, deleted file, OperationalError), so the next call reopens instead of failing
for the rest of the process.

DB path: CD_HISTORY_DB, else <this folder>/history.db. server.py points it at the config folder so a
test run with --config writes there and not into the repo.
"""
import contextlib
import math
import os
import sqlite3
import threading
import time
from pathlib import Path

try:
    import fcntl               # Linux: the lock that spans module instances and processes
except ImportError:
    fcntl = None

ROOT = Path(__file__).resolve().parent

LEVELS = ("minute", "hour", "day")
BUCKET_S = {"minute": 60, "hour": 3600, "day": 86400}

# Keys of one sample (the health.py seam). online is stored as 1/0, err_n/metric_n as counts.
# Only the documented shape: record() writes any other numeric key as well.
SAMPLE_KEYS = ("online", "in_flight", "tok_s", "prefill", "cpu", "gpu_util", "gpu_temp",
               "gpu_power", "err_n", "metric_n", "gpu_bad_n")   # gpu_bad_n: added by server.py (health.gpu_bad_n)

# T1: the raw per-request TTFT samples (seconds) get one raw row each under this key, because a
# percentile cannot be rebuilt from an average - the rollup needs its own percentile column.
TTFT_KEY = "ttft"
P95_Q = 0.95
P95_MIN_N = 20           # p95 needs at least this many samples, otherwise it stays None (t1.no_data)
P95_KEYS = {TTFT_KEY}    # keys whose rollup carries a percentile; extended from the caller

MAX_POINTS = 500            # points per node in one response
RAW_WINDOW_S = 120          # a window this short reads raw samples, not buckets (health needs them)
RETENTION_RAW_S = 24 * 3600
RETENTION_S = 30 * 86400
CHECK_WRITES = 200          # retention is checked at write time, at most this often

DB_PATH = Path(os.environ.get("CD_HISTORY_DB") or (ROOT / "history.db"))
STORE_LOCK = threading.Lock()
_opts = {"max_points": MAX_POINTS, "raw_retention_s": RETENTION_RAW_S,
         "retention_s": RETENTION_S, "check_writes": CHECK_WRITES, "p95_min_n": P95_MIN_N}
_conn = None
_lock_fh = None
_writes = 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value REAL NOT NULL,
    -- UNIQUE makes the "INSERT OR IGNORE" dedup in record() real: without it rowcount is always 1
    -- and a second write with the same ts would double the rollup counters (n+2, skewed mean).
    UNIQUE (ts, node_id, key)
);
CREATE INDEX IF NOT EXISTS ix_samples_node_ts ON samples (node_id, ts);

CREATE TABLE IF NOT EXISTS rollups (
    level TEXT NOT NULL,
    bucket INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    key TEXT NOT NULL,
    n INTEGER NOT NULL,
    avg REAL NOT NULL,
    vmin REAL NOT NULL,
    vmax REAL NOT NULL,
    p95 REAL,
    PRIMARY KEY (level, bucket, node_id, key)
) WITHOUT ROWID;
"""


def init(path=None, **opts):
    """Point the store at a DB file and/or set the retention options (called by server.py at start).
    Reopening is only needed when the path changes; the module stays usable without init.
    The path also goes into CD_HISTORY_DB, so an instance of this module created later (health.py loads
    store.py by path) resolves to the same file instead of opening its own."""
    global DB_PATH, _conn, _lock_fh, _writes, _opts
    with STORE_LOCK:
        for k in ("max_points", "raw_retention_s", "retention_s", "check_writes", "p95_min_n"):
            if k in opts and opts[k] is not None:
                _opts[k] = int(opts[k])
        if path and str(path) != str(DB_PATH):
            DB_PATH = Path(path)
            os.environ["CD_HISTORY_DB"] = str(DB_PATH)
            if _conn:
                try:
                    _conn.close()
                except Exception:
                    pass
                _conn = None
            if _lock_fh:
                try:
                    _lock_fh.close()
                except Exception:
                    pass
                _lock_fh = None
        _writes = 0


def _lock_file():
    """The sidecar lock file <db>.lock, kept open. Same file for every instance of this module, so the
    lock is really shared; a sidecar instead of the DB file itself because SQLite owns that one."""
    global _lock_fh
    if _lock_fh is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _lock_fh = open(str(DB_PATH) + ".lock", "wb+")
    return _lock_fh


@contextlib.contextmanager
def _lock():
    """Hold the module lock and the file lock. STORE_LOCK is only this instance, the file lock is the one
    health.py's instance takes too - that is the shared access the two instances need. Within one process
    a file lock is per descriptor, so both are needed: threads through STORE_LOCK, instances through flock."""
    fh = _lock_file() if fcntl else None
    with STORE_LOCK:
        if fh is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fh is not None:
                try:
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except OSError:
                    pass


def _reset():
    """Drop the connection after a hard DB error (corrupt image, file deleted, OperationalError). Without
    this the broken handle stays for the life of the process and every later call fails; the rollback is
    the part that also clears an open transaction on the shared connection."""
    global _conn
    if _conn is None:
        return
    try:
        _conn.rollback()
    except Exception:
        pass
    try:
        _conn.close()
    except Exception:
        pass
    _conn = None


def connect():
    """The single connection, opened on first use. WAL + busy_timeout so this connection coexists with
    another instance or process on the same file (inside one instance the locks serialise anyway).
    The schema is re-checked on every open (p95 on an existing table needs ALTER TABLE); an existing
    connection is dropped when the DB file is gone, because the old handle keeps writing to the
    unlinked inode while every new reader opens a different file."""
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=5.0)
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.execute("PRAGMA busy_timeout=5000")
        _ensure_schema(_conn)
        return _conn
    if not DB_PATH.exists():
        _reset()
        return connect()
    return _conn


def _ensure_schema(c):
    """Create what is missing, then add the percentile column to a table that is already there.
    PRAGMA table_info is the check, because CREATE TABLE IF NOT EXISTS cannot change an existing
    table; the column is nullable, so old rows read as NULL and the old file stays usable."""
    c.executescript(SCHEMA)
    if "p95" not in {r[1] for r in c.execute("PRAGMA table_info(rollups)")}:
        c.execute("ALTER TABLE rollups ADD COLUMN p95 REAL")
    c.commit()


@contextlib.contextmanager
def _db(c=None):
    """One guarded access to the store: shared lock, single connection, commit at the end, rollback when
    a statement fails, connection reset after a hard DB error. Both the rollback and the reset are part
    of the fix: without the rollback record() leaves an open transaction on the shared connection,
    without the reset a corrupt or deleted DB breaks the process for good."""
    try:
        with _lock():
            conn = c if c is not None else connect()
            try:
                yield conn
                conn.commit()
            except sqlite3.Error:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
    except sqlite3.Error:
        _reset()
        raise


def _num(v):
    """A storable number: bool becomes 1/0, non-finite or non-numeric becomes None (never stored)."""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def _quantile(vals, q):
    """Percentile of a sorted list, nearest rank, stdlib only (no numpy): the value at ceil(q*n). A
    running mean cannot carry a percentile, so the percentile is always computed from the values."""
    n = len(vals)
    if n == 0:
        return None
    return vals[min(n - 1, int(math.ceil(q * n)) - 1)]


def percentile(values, q=P95_Q, min_n=P95_MIN_N):
    """Public form of the same nearest-rank percentile with the min_n rule: None below min_n samples,
    so the UI can say "not enough data". This is the only percentile definition in the project:
    engines.percentile() is a thin seam to it, so both sides of the store agree by construction."""
    v = sorted(x for x in values if isinstance(x, (int, float)) and not isinstance(x, bool))
    n_min = int(min_n or _opts.get("p95_min_n") or P95_MIN_N)
    if len(v) < n_min:
        return None
    return _quantile(v, q)


def _bucket_p95(c, node_id, key, level, bucket):
    """Exact percentile of one bucket from the raw rows that still exist for it. Once those rows are
    pruned (bucket older than raw_retention_s), None is returned and the stored value is kept."""
    if key not in P95_KEYS:
        return None
    vals = [r[0] for r in c.execute("SELECT value FROM samples WHERE node_id=? AND key=? AND ts>=? AND ts<=?",
                                    (node_id, key, bucket, bucket + BUCKET_S[level] - 1))]
    return _quantile(sorted(vals), P95_Q)


def _rollup(c, node_id, key, level, bucket, v):
    """One rollup row for one value. excluded.avg is the new value: the rollups table has no "value"
    column (the first value of a new bucket IS its average), so "excluded.value" would not resolve. The
    SET expressions all see the pre-update n, so the running average is exact. excluded.p95 is the
    percentile of the bucket as it stands after this write; COALESCE keeps the stored one when the raw
    rows of an old bucket are already pruned and nothing can be recomputed."""
    c.execute("INSERT INTO rollups (level, bucket, node_id, key, n, avg, vmin, vmax, p95) VALUES (?,?,?,?,1,?,?,?,?)"
              " ON CONFLICT (level, bucket, node_id, key) DO UPDATE SET "
              "n = n + 1, avg = (avg * n + excluded.avg) / (n + 1), "
              "vmin = MIN(vmin, excluded.vmin), vmax = MAX(vmax, excluded.vmax), "
              "p95 = COALESCE(excluded.p95, p95)",
              (level, bucket, node_id, key, v, v, v, _bucket_p95(c, node_id, key, level, bucket)))


def _metric_n(node):
    """How many metrics this node actually reported in this round (0 = engine answered, no metrics)."""
    h = node.get("history") or {}
    n = 0
    for k in ("cpu", "gpu_util", "gpu_temp", "gpu_power", "tok_s", "prefill"):
        a = h.get(k)
        if isinstance(a, list) and a and _num(a[-1]) is not None:
            n += 1
    if _num(node.get("live_tok_s")) is not None or _num(node.get("live_prefill")) is not None:
        n += 1
    return n


def sample_from_node(node, now=None):
    """One sample from a node of the current snapshot. Same key set as health.py's _sample_from_node,
    plus the T1 keys: "ttft" is the list of single-request TTFT values in seconds that the adapter read
    from the histogram buckets this round (one raw row per request), "context_util" the clamped percent.
    A list is stored as several raw rows, a single value as one row - see record()."""
    now = int(now or time.time())
    gpus = node.get("gpus") or []
    s = {"ts": now, "node_id": node.get("id"), "online": 1 if node.get("online") else 0,
         "in_flight": _num(node.get("in_flight")) or 0,
         "tok_s": _num(node.get("live_tok_s")), "prefill": _num(node.get("live_prefill")),
         "cpu": _num(node.get("cpu")),
         "gpu_util": _num(gpus[0].get("util")) if gpus and gpus[0].get("util") is not None else None,
         "gpu_temp": _num(gpus[0].get("temp")) if gpus and gpus[0].get("temp") is not None else None,
         "gpu_power": _num(gpus[0].get("power")) if gpus and gpus[0].get("power") is not None else None,
         "err_n": _num(node.get("error_count")) or 0,
         "context_util": _num(node.get("context_util")),
         "ttft": [v for v in (_num(x) for x in (node.get("ttft_samples") or [])) if v is not None]}
    s["metric_n"] = _metric_n(node)
    return s


def record(node_id, sample, now=None):
    """Write one sample: raw rows plus the minute/hour/day rollup for every metric that has a value.
    Every numeric key of the sample is written, not only SAMPLE_KEYS, so a new key such as T1's ttft
    is stored instead of being dropped. Returns the number of raw rows written (0 for a duplicate
    second, so a re-poll never double counts). The retention delete runs here - at most every
    _opts["check_writes"] writes, never as a cron. A statement error rolls back and resets the
    connection, so a hard DB error does not poison the shared connection for the whole process."""
    vals, lists = {}, {}
    for k, v in sample.items():
        if k in ("ts", "node_id"):
            continue
        if isinstance(v, list):        # a percentile key carries the samples of this poll, not one value
            vs = [x for x in (_num(x) for x in v) if x is not None]
            if vs:
                lists[k] = vs
            continue
        n = _num(v)
        if n is not None:
            vals[k] = n
    if not vals and not lists:
        return 0
    ts = int(sample.get("ts") or now or time.time())
    global _writes
    with _db() as c:
        written = 0
        # One raw row per reported value; the same rule for a single metric value and for each value of
        # a percentile key. UNIQUE (ts, node_id, key) keeps only the first value of a key inside one
        # second, so a burst of requests in the same second stores one sample - that is what the
        # percentile of the window is built from, and a re-poll never double counts.
        for key, vs in list(vals.items()) + list(lists.items()):
            for v in (vs if isinstance(vs, list) else [vs]):
                if not c.execute("INSERT OR IGNORE INTO samples (ts, node_id, key, value) VALUES (?,?,?,?)",
                                 (ts, node_id, key, v)).rowcount:
                    continue
                written += 1
                for level in LEVELS:
                    _rollup(c, node_id, key, level, ts - ts % BUCKET_S[level], v)
        _writes += written
        if _writes >= _opts["check_writes"]:
            _writes = 0
            _prune(c)
    return written


def _prune(c, now=None):
    """Delete under the already held lock: raw rows older than raw_retention_s, rollups older than retention_s."""
    now = int(now or time.time())
    raw = c.execute("DELETE FROM samples WHERE ts < ?", (now - _opts["raw_retention_s"],)).rowcount
    roll = c.execute("DELETE FROM rollups WHERE bucket < ?", (now - _opts["retention_s"],)).rowcount
    return {"raw": raw, "rollups": roll}


def prune(c=None, now=None):
    """Retention delete on write (from record) or on an explicit call, so a test or a maintenance round
    can force it without waiting for check_writes. The shared connection is never closed here."""
    with _db(c) as conn:
        return _prune(conn, now)


def nodes(limit=200):
    """Node ids that have data in the store (newest first) - used when /api/history has no node given.
    Read from BOTH sources: raw samples only live raw_retention_s (24 h), so a node whose raw rows have
    aged out but still has rollups up to retention_s (30 d) would otherwise vanish from the list while
    its history is still there."""
    with _db() as c:
        rows = c.execute(
            "SELECT node_id, MAX(m) AS m FROM ("
            "  SELECT node_id, MAX(ts) AS m FROM samples GROUP BY node_id"
            "  UNION ALL"
            "  SELECT node_id, MAX(bucket) AS m FROM rollups GROUP BY node_id"
            ") GROUP BY node_id ORDER BY m DESC LIMIT ?", (int(limit),)).fetchall()
    return [r[0] for r in rows]


def _level_for(window_s, max_points):
    """The finest level that stays inside max_points for this window; a window of RAW_WINDOW_S or less
    reads raw samples, because health needs the per-poll samples there."""
    window_s = int(window_s)
    if window_s <= RAW_WINDOW_S:
        return "raw"
    for name in LEVELS:
        if window_s // BUCKET_S[name] + 1 <= int(max_points):
            return name
    return LEVELS[-1]


def points(node_id, window_s, max_points=None, now=None):
    """(level, points) for one node over window_s. The finest level that stays inside max_points:
    raw for a window of RAW_WINDOW_S or less (health needs the per-poll samples there, otherwise a
    single bucket would never reach its anti-flapping minimum), else minute, else hour, else day.
    A point is {ts, n, <key>: value}; n = samples in the bucket, value = avg over them.
    The upper bound is `now`: the sampler writes with the round-start clock while prune uses
    time.time(), so a bucket can be ahead of the query clock - without the bound those future
    buckets show up in the response."""
    max_points = int(max_points or _opts["max_points"])
    now = min(int(now or time.time()), int(time.time()))
    window_s = int(window_s)
    start = now - window_s
    level = _level_for(window_s, max_points)
    with _db() as c:
        if level == "raw":
            rows = c.execute("SELECT ts, key, value FROM samples WHERE node_id=? AND ts>=? AND ts<=? "
                             "ORDER BY ts, key LIMIT ?",
                             (node_id, start, now, max_points * max(len(SAMPLE_KEYS), len(P95_KEYS) + 1))).fetchall()
            pts, seen = [], {}
            for ts, key, val in rows:
                p = seen.setdefault(ts, {"ts": ts, "n": 0})
                p[key] = val
                seen[ts]["n"] += 1
            pts = [seen[t] for t in sorted(seen)]
            if len(pts) > max_points:
                pts = pts[-max_points:]
        else:
            rows = c.execute("SELECT bucket, key, n, avg FROM rollups WHERE level=? AND node_id=? AND bucket>=? "
                             "AND bucket<=? ORDER BY bucket, key LIMIT ?",
                             (level, node_id, start, now, max_points * max(len(SAMPLE_KEYS), len(P95_KEYS) + 1))).fetchall()
            seen = {}
            for bucket, key, n, val in rows:
                p = seen.setdefault(bucket, {"ts": bucket, "n": n})
                p[key] = val
            pts = [seen[b] for b in sorted(seen)][:max_points]
    return level, pts


def rollup(node_id, window_s, max_points=None, now=None):
    """The seam health.py documents: rollup(node_id, window_s) -> list of dicts with "ts" plus the
    keys of health._sample_from_node. health can read it without change because a window of
    RAW_WINDOW_S or less comes from the raw samples."""
    return points(node_id, window_s, max_points, now)[1]


def p95(node_id, key, window_s, min_samples=None, now=None):
    """(p95, n) for one key over the window - what T1 needs. Exact while the samples of the window are
    still inside raw retention; for an older window the stored per-bucket percentiles are combined
    weighted by their counts, which is the best the store can do after the raw rows were pruned.
    None below min_samples (default P95_MIN_N), so the UI can say "not enough data" instead of
    showing a single-sample number. stdlib only: a sorted pick, no numpy."""
    n_min = int(min_samples or _opts.get("p95_min_n") or P95_MIN_N)
    window_s = int(window_s)
    now = min(int(now or time.time()), int(time.time()))
    start = now - window_s
    with _db() as c:
        vals = sorted(r[0] for r in c.execute(
            "SELECT value FROM samples WHERE node_id=? AND key=? AND ts>=? AND ts<=?",
            (node_id, key, start, now)))
        if len(vals) >= n_min:
            return _quantile(vals, P95_Q), len(vals)
        level = _level_for(window_s, _opts["max_points"])
        rows = c.execute("SELECT p95, n FROM rollups WHERE level=? AND node_id=? AND key=? AND bucket>=? AND bucket<=?",
                         (level, node_id, key, start, now)).fetchall()
        n = sum(r[1] for r in rows)
        if n < n_min:
            return None, n
        tot = sum((r[0] * r[1] for r in rows if r[0] is not None), 0.0)
        return (tot / n if tot else None), n


def stats(now=None):
    """Row counts per table, for the verification run."""
    with _db() as c:
        raw = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        roll = c.execute("SELECT COUNT(*) FROM rollups").fetchone()[0]
        by_level = {r[0]: r[1] for r in c.execute("SELECT level, COUNT(*) FROM rollups GROUP BY level")}
        cols = [r[1] for r in c.execute("PRAGMA table_info(rollups)")]
    return {"db": str(DB_PATH), "raw": raw, "rollups": roll, "by_level": by_level,
            "rollup_columns": cols, "opts": dict(_opts)}


def close():
    global _conn, _lock_fh
    with STORE_LOCK:
        if _conn:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None
        if _lock_fh:
            try:
                _lock_fh.close()
            except Exception:
                pass
            _lock_fh = None
