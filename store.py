#!/usr/bin/env python3
"""H2: SQLite history for the cluster dashboard - stdlib only (sqlite3), no daemon, no DB server.

Schema, in one sentence: the raw table is narrow (`samples(ts, node_id, key, value)`) instead of
wide because a node reports only the metrics it actually has (third-party adapters report no GPU
data), so a wide table would need one NULL column per metric and a migration for every new key,
while the narrow table writes one row per reported metric and both the rollups and the range query
aggregate with a single GROUP BY.

Tables:
  samples (ts, node_id, key, value, idx)                           one row per poll, metric and list index
  rollups (level, bucket, node_id, key, n, avg, vmin, vmax, p95)  minute / hour / day, built on write
  bench_runs (B1, see bench.py)                                    one row per benchmark run
  bench_best (B1)                                                  best per node+profile, never pruned
  suite_results (S2, see suite.py)                                 one row per (run_id, test) of the std-v1 suite

B1 (bench): benchmark runs are not telemetry samples. They get their own tables and are never written
into samples or the rollups, so a benchmark run cannot move a rollup, a health state or an alert. The
best values are kept in their own table that the retention prune never touches - that is what makes them
comparable over months, while the raw runs age out under the same retention as the rollups. Every run
carries its conditions (prompt_hash, max_tokens, temperature): a comparison between runs that differ in
one of them is refused (bench.not_comparable) instead of being mixed into the best, so the best column
always describes one comparable series.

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
import hashlib
import json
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
    -- idx is the position inside a list-valued key (T1's ttft carries every request of one poll); a
    -- scalar key is always idx 0. UNIQUE makes the "INSERT OR IGNORE" dedup in record() real: without
    -- it rowcount is always 1 and a second write with the same ts would double the rollup counters.
    -- idx is part of the key so a burst of requests inside one second keeps every sample, while a
    -- re-poll of the same second (same ts, same list) is still ignored.
    idx INTEGER NOT NULL DEFAULT 0,
    UNIQUE (ts, node_id, key, idx)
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

# B1: the benchmark tables. Not telemetry, so nothing here is written by record() and nothing here is
# read by health.py. bench_best is deliberately outside the retention prune (see _prune): a best value
# that survived the pruning of its own runs is still the value the series is compared against.
# The three condition columns of bench_best are an addition to the documented column list: without them
# the store could not tell whether a stored best belongs to the same series as the run it is compared
# with, and "refuse instead of mixing" (bench.not_comparable) would not be enforceable.
BENCH_COLUMNS = {
    "bench_runs": ["id", "ts", "node_id", "profile", "prompt_hash", "max_tokens", "temperature",
                   "ttft_s", "prefill_tok_s", "decode_tok_s", "tokens", "wall_s", "ok", "error"],
    "bench_best": ["node_id", "profile", "best_prefill_tok_s", "best_decode_tok_s", "runs", "last_ts",
                   "prompt_hash", "max_tokens", "temperature"],
}

BENCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS bench_runs (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    max_tokens INTEGER NOT NULL,
    temperature REAL NOT NULL,
    ttft_s REAL,
    prefill_tok_s REAL,
    decode_tok_s REAL,
    tokens INTEGER,
    wall_s REAL,
    ok INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_bench_node_ts ON bench_runs (node_id, ts);

CREATE TABLE IF NOT EXISTS bench_best (
    node_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    best_prefill_tok_s REAL,
    best_decode_tok_s REAL,
    runs INTEGER NOT NULL,
    last_ts INTEGER NOT NULL,
    prompt_hash TEXT,
    max_tokens INTEGER,
    temperature REAL,
    PRIMARY KEY (node_id, profile)
) WITHOUT ROWID;
"""

# S2 (std-v1): the suite table lives in the S2 block at the end of this file (rule: every S2 name of store.py
# is one contiguous section after stats(), so the schema constants are defined there too). _ensure_schema
# resolves SUITE_SCHEMA and SUITE_COLUMNS at call time, which is after the module has finished loading.


def init(path=None, **opts):
    """Point the store at a DB file and/or set the retention options (called by server.py at start).
    Reopening is only needed when the path changes; the module stays usable without init.
    The path also goes into CD_HISTORY_DB, so an instance of this module created later (health.py loads
    store.py by path) resolves to the same file instead of opening its own."""
    global DB_PATH, _conn, _lock_fh, _writes, _opts, P95_MIN_N
    with STORE_LOCK:
        for k in ("max_points", "raw_retention_s", "retention_s", "check_writes", "p95_min_n"):
            if k in opts and opts[k] is not None:
                _opts[k] = int(opts[k])
        # The configured minimum is also the module value engines.p95_min_n() reads (it looks up
        # store.P95_MIN_N), so config.json history.p95_min_n reaches every p95 path, not only the
        # calls that pass no min_n. Never below 1: a percentile of zero samples is not a number.
        _opts["p95_min_n"] = max(1, int(_opts["p95_min_n"]))
        P95_MIN_N = _opts["p95_min_n"]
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


# Migration of a samples table created before idx existed. A UNIQUE constraint cannot be changed with
# ALTER TABLE, so the table is rebuilt once inside one transaction (executescript commits before it
# starts, BEGIN/COMMIT make the copy atomic). Existing rows keep their id and get idx 0, which is what
# they were: one row per (ts, node_id, key).
SAMPLES_IDX_MIGRATION = """
BEGIN;
ALTER TABLE samples RENAME TO samples_pre_idx;
DROP INDEX IF EXISTS ix_samples_node_ts;
CREATE TABLE samples (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value REAL NOT NULL,
    idx INTEGER NOT NULL DEFAULT 0,
    UNIQUE (ts, node_id, key, idx)
);
INSERT INTO samples (id, ts, node_id, key, value, idx)
    SELECT id, ts, node_id, key, value, 0 FROM samples_pre_idx;
DROP TABLE samples_pre_idx;
CREATE INDEX IF NOT EXISTS ix_samples_node_ts ON samples (node_id, ts);
COMMIT;
"""


def _ensure_schema(c):
    """Create what is missing, then add the percentile column to a table that is already there.
    PRAGMA table_info is the check, because CREATE TABLE IF NOT EXISTS cannot change an existing
    table; the column is nullable, so old rows read as NULL and the old file stays usable.
    The same rule is applied to the B1 bench tables and the S2 suite table: an existing DB that was
    created before bench.py gets its tables and any missing column through ALTER TABLE, never through
    a rebuild. A DB created before the two added suite columns (miner, power_reason) is covered by the
    same loop, so an old file does not need a migration script."""
    c.executescript(SCHEMA)
    # The check is the actual structure of the table, not the CREATE statement: an old file still has
    # UNIQUE (ts, node_id, key) and would keep collapsing a burst to one sample per second.
    if "idx" not in {r[1] for r in c.execute("PRAGMA table_info(samples)")}:
        c.executescript(SAMPLES_IDX_MIGRATION)
    if "p95" not in {r[1] for r in c.execute("PRAGMA table_info(rollups)")}:
        c.execute("ALTER TABLE rollups ADD COLUMN p95 REAL")
    c.executescript(BENCH_SCHEMA)
    c.executescript(SUITE_SCHEMA)
    for table, cols in dict(BENCH_COLUMNS, **SUITE_COLUMNS).items():
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}   # table name from the module, never user input
        for col in cols:
            if col not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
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


def percentile(values, q=P95_Q, min_n=None):
    """Public form of the same nearest-rank percentile with the min_n rule: None below min_n samples,
    so the UI can say "not enough data". This is the only percentile definition in the project:
    engines.percentile() is a thin seam to it, so both sides of the store agree by construction.
    min_n None means the configured minimum (init(p95_min_n=...)), not the module default."""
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
        # a percentile key. A list value gets idx 0..n-1, a scalar idx 0, and UNIQUE (ts, node_id, key,
        # idx) keeps every request of a burst inside one second - the percentile is built from all of
        # them, the same as the in-memory fallback - while a re-poll of the same second never double counts.
        for key, vs in list(vals.items()) + list(lists.items()):
            for idx, v in enumerate(vs if isinstance(vs, list) else [vs]):
                if not c.execute("INSERT OR IGNORE INTO samples (ts, node_id, key, value, idx) VALUES (?,?,?,?,?)",
                                 (ts, node_id, key, v, idx)).rowcount:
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
    """Delete under the already held lock: raw rows older than raw_retention_s, rollups older than
    retention_s. The bench tables are a separate namespace: the raw runs age out under the same retention
    as the rollups, but bench_best is never deleted here - a best value is the reference a series is
    compared against months later, when the runs that produced it are long gone. The suite table ages out
    under the same retention as the rollups (spec: "Retention like bench_runs"); there is no separate
    suite-best table, so the newest stable row inside the window is the reference - once the window is
    pruned the comparison starts from the runs that are still stored."""
    now = int(now or time.time())
    raw = c.execute("DELETE FROM samples WHERE ts < ?", (now - _opts["raw_retention_s"],)).rowcount
    roll = c.execute("DELETE FROM rollups WHERE bucket < ?", (now - _opts["retention_s"],)).rowcount
    bench = c.execute("DELETE FROM bench_runs WHERE ts < ?", (now - _opts["retention_s"],)).rowcount
    suite = c.execute("DELETE FROM suite_results WHERE ts < ?", (now - _opts["retention_s"],)).rowcount
    return {"raw": raw, "rollups": roll, "bench": bench, "suite": suite}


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


def points_between(node_id, start, end, max_points=None):
    """(level, points) for one node inside the half-open window [start, end). The level is chosen from
    the window length exactly like points(): raw for RAW_WINDOW_S or less, else the finest rollup level
    that stays inside max_points. A rollup bucket belongs to the window when its start lies inside it,
    a raw row when its ts does - so two adjacent windows that share a boundary never read the same
    bucket or row twice (insights.py compares two windows of the same size).
    The upper bound is also clamped to the wall clock (+1 s, the bound is open): the sampler writes with
    the round-start clock, so a bucket can be ahead of the query clock and must not show up.
    A point is {ts, n, <key>: value}; on the raw level n is the number of key rows of that second, on a
    rollup level the sample count of the bucket."""
    max_points = int(max_points or _opts["max_points"])
    start = int(start)
    end = min(int(end), int(time.time()) + 1)
    level = _level_for(max(0, end - start), max_points)
    cap = max_points * max(len(SAMPLE_KEYS), len(P95_KEYS) + 1)
    with _db() as c:
        if level == "raw":
            rows = c.execute("SELECT ts, key, value FROM samples WHERE node_id=? AND ts>=? AND ts<? AND idx=0 "
                             "ORDER BY ts, key LIMIT ?", (node_id, start, end, cap)).fetchall()
            seen = {}
            for ts, key, val in rows:
                p = seen.setdefault(ts, {"ts": ts, "n": 0})
                p[key] = val
                p["n"] += 1
            pts = [seen[t] for t in sorted(seen)]
            if len(pts) > max_points:
                pts = pts[-max_points:]
        else:
            rows = c.execute("SELECT bucket, key, n, avg FROM rollups WHERE level=? AND node_id=? AND bucket>=? "
                             "AND bucket<? ORDER BY bucket, key LIMIT ?",
                             (level, node_id, start, end, cap)).fetchall()
            seen = {}
            for bucket, key, n, val in rows:
                p = seen.setdefault(bucket, {"ts": bucket, "n": n})
                p[key] = val
            pts = [seen[b] for b in sorted(seen)][:max_points]
    return level, pts


def points(node_id, window_s, max_points=None, now=None):
    """(level, points) for one node over window_s, i.e. the closed window [now - window_s, now] -
    points_between(now - window_s, now + 1). The finest level that stays inside max_points: raw for a
    window of RAW_WINDOW_S or less (health needs the per-poll samples there, otherwise a single bucket
    would never reach its anti-flapping minimum), else minute, else hour, else day.
    `now` is clamped to the wall clock, see points_between()."""
    now = min(int(now or time.time()), int(time.time()))
    return points_between(node_id, now - int(window_s), now + 1, max_points)


def rollup(node_id, window_s, max_points=None, now=None):
    """The seam health.py documents: rollup(node_id, window_s) -> list of dicts with "ts" plus the
    keys of health._sample_from_node. health can read it without change because a window of
    RAW_WINDOW_S or less comes from the raw samples."""
    return points(node_id, window_s, max_points, now)[1]


def p95_between(node_id, key, start, end, min_samples=None):
    """(p95, n, exact) for one key inside the half-open window [start, end) - the same window rule as
    points_between(), so a caller that counts with one and computes the percentile with the other sees
    the same rows. n always counts samples of THIS key (rows, every idx), never key rows of other metrics.
    Exact while the samples are still inside raw retention; for an older window the stored per-bucket
    percentiles are combined weighted by their counts (exact False), the best the store can do after
    the raw rows were pruned. None below min_samples (default: the configured p95_min_n)."""
    n_min = int(min_samples or _opts.get("p95_min_n") or P95_MIN_N)
    start = int(start)
    end = min(int(end), int(time.time()) + 1)
    with _db() as c:
        vals = sorted(r[0] for r in c.execute(
            "SELECT value FROM samples WHERE node_id=? AND key=? AND ts>=? AND ts<?",
            (node_id, key, start, end)))
        # exact says how the number was built: from the values (a real distribution) or from weighted
        # bucket percentiles. It is not the min_samples threshold - a window inside raw retention that read
        # every value is exact even when it stays below min_samples and answers None. The UI shows "≈" only
        # when something was actually approximated, so this flag must not carry the threshold meaning.
        level = _level_for(max(0, end - start), _opts["max_points"])
        if len(vals) >= n_min:
            return _quantile(vals, P95_Q), len(vals), True
        if level == "raw":
            return None, len(vals), True
        rows = c.execute("SELECT p95, n FROM rollups WHERE level=? AND node_id=? AND key=? AND bucket>=? AND bucket<?",
                         (level, node_id, key, start, end)).fetchall()
    n = sum(r[1] for r in rows)
    if n < n_min:
        return None, max(n, len(vals)), False
    w = [(r[0], r[1]) for r in rows if r[0] is not None]
    wn = sum(k for _, k in w)
    return (sum(v * k for v, k in w) / wn if wn else None), n, False


def p95(node_id, key, window_s, min_samples=None, now=None):
    """(p95, n) for one key over the closed window [now - window_s, now] - what T1 needs; a thin form
    of p95_between(now - window_s, now + 1). None below min_samples (default: the configured
    p95_min_n), so the UI can say "not enough data" instead of showing a single-sample number.
    stdlib only: a sorted pick, no numpy."""
    now = min(int(now or time.time()), int(time.time()))
    val, n, _ = p95_between(node_id, key, now - int(window_s), now + 1, min_samples)
    return val, n


def options():
    """A copy of the live store options (retention, max_points, p95_min_n) - side-effect free, so a
    reader such as insights.py does not have to reach into the private _opts dict."""
    return dict(_opts)


# ---------------------------------------------------------------- B1: benchmark storage
# The S2 suite functions are further down, after stats(): every S2 name sits inside the S2 block, so the
# file order is the block order (B1 reads, then stats, then S2) and no S2 definition is placed in B1's area.
BENCH_COND_KEYS = ("prompt_hash", "max_tokens", "temperature")


def _conditions(row):
    """The comparable conditions of a run or a best row as a tuple. Two runs are only compared when all
    three match; that is what makes a number from a different set meaningless and worth refusing."""
    return (str(row.get("prompt_hash") or ""), int(row.get("max_tokens") or 0),
            float(row.get("temperature") or 0.0))


def _best_row(c, node_id, profile):
    """One bench_best row as a dict, or None. Read through the same connection as the write, so the
    caller sees the state the write left."""
    r = c.execute("SELECT " + ", ".join(BENCH_COLUMNS["bench_best"]) +
                  " FROM bench_best WHERE node_id=? AND profile=?", (node_id, profile)).fetchone()
    if r is None:
        return None
    row = dict(zip(BENCH_COLUMNS["bench_best"], r))
    row["conditions"] = {k: row[k] for k in BENCH_COND_KEYS}
    return row


def record_run(run, now=None, replace_stale=False):
    """Write one benchmark run to bench_runs. This is not a telemetry sample: nothing here touches
    samples or the rollups, so a benchmark cannot move a health state or fire an alert.

    bench_best is updated only when the run's conditions match the stored best. A run with a different
    prompt set, max_tokens or temperature is stored as itself - the measurement is real - but it is never
    mixed into the best: the caller gets comparable=False and the i18n key bench.not_comparable. The best
    row always describes one comparable series. Refused instead of mixed is the point of the table.

    The best columns are MAX() over COALESCE because a run can measure one side and not the other (a
    non-streamed engine has no phase split); without COALESCE SQLite's two-argument MAX returns NULL when
    either side is NULL and would erase the stored best. Runs count only comparable runs.
    replace_stale: the caller is the benchmark of the running code, so the run's conditions ARE today's
    conditions. A stored best under other conditions is then an outdated series (old prompt set or an older
    measurement method) and is replaced by a new series instead of refusing every new run for good - without
    this, a method change froze the best at the old method's numbers forever. Default False keeps the refusal.
    Returns {written, comparable, best, message_key}.
    """
    node_id, profile = str(run.get("node_id") or ""), str(run.get("profile") or "")
    if not node_id or not profile:
        return {"written": 0, "comparable": False, "best": None, "message_key": "bench.no_data"}
    ts = int(run.get("ts") or now or time.time())
    cnd = _conditions(run)
    out = {"written": 0, "comparable": True, "best": None, "message_key": None}
    with _db() as c:
        out["written"] = c.execute(
            "INSERT INTO bench_runs (ts, node_id, profile, prompt_hash, max_tokens, temperature, "
            "ttft_s, prefill_tok_s, decode_tok_s, tokens, wall_s, ok, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, node_id, profile, cnd[0], cnd[1], cnd[2], _num(run.get("ttft_s")),
             _num(run.get("prefill_tok_s")), _num(run.get("decode_tok_s")),
             int(run.get("tokens") or 0), _num(run.get("wall_s")),
             1 if run.get("ok") else 0, str(run.get("error") or ""))).rowcount
        stored = _best_row(c, node_id, profile)
        if stored and _conditions(stored) != cnd and replace_stale:
            c.execute("DELETE FROM bench_best WHERE node_id=? AND profile=?", (node_id, profile))
            out["message_key"] = "bench.series_replaced"
            stored = None
        if stored and _conditions(stored) != cnd:
            out["comparable"] = False
            out["best"] = stored
            out["message_key"] = "bench.not_comparable"
            return out
        pf, dec = _num(run.get("prefill_tok_s")), _num(run.get("decode_tok_s"))
        c.execute("INSERT INTO bench_best (node_id, profile, best_prefill_tok_s, best_decode_tok_s, runs, "
                  "last_ts, prompt_hash, max_tokens, temperature) VALUES (?,?,?,?,1,?,?,?,?)"
                  " ON CONFLICT (node_id, profile) DO UPDATE SET "
                  "best_prefill_tok_s = COALESCE(MAX(best_prefill_tok_s, excluded.best_prefill_tok_s), best_prefill_tok_s, excluded.best_prefill_tok_s), "
                  "best_decode_tok_s = COALESCE(MAX(best_decode_tok_s, excluded.best_decode_tok_s), best_decode_tok_s, excluded.best_decode_tok_s), "
                  "runs = runs + 1, last_ts = excluded.last_ts",
                  (node_id, profile, pf, dec, ts, cnd[0], cnd[1], cnd[2]))
        out["best"] = _best_row(c, node_id, profile)
    return out


def bench_rows(node_id=None, profile=None, window_s=None, max_rows=None, now=None):
    """Stored runs for one node, oldest first (the order a CSV reader expects), at most max_rows - the
    same cap as /api/history. Every value is a bound parameter, the same rule as the history query.
    window_s None reads the whole stored range. The upper bound is `now`, the same guard points() uses
    against a clock ahead of the query. Refused runs are not stored, so every row here is a measurement."""
    max_rows = int(max_rows or MAX_POINTS)
    now = min(int(now or time.time()), int(time.time()))
    sql = "SELECT " + ", ".join(BENCH_COLUMNS["bench_runs"]) + " FROM bench_runs WHERE node_id=?"
    args = [str(node_id or "")]
    if profile:
        sql += " AND profile=?"
        args.append(str(profile))
    if window_s:
        sql += " AND ts>=? AND ts<=?"
        args += [now - int(window_s), now]
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    args.append(max_rows)
    with _db() as c:
        rows = c.execute(sql, args).fetchall()
    return [dict(zip(BENCH_COLUMNS["bench_runs"], r)) for r in reversed(rows)]


def bench_best(node_id=None, profile=None, conditions=None):
    """Best values for one node+profile, or for every node when node_id is None. `conditions` is the
    caller's set: when it differs from the stored series the answer is not a number but the refusal
    (comparable False, message_key bench.not_comparable) with both condition sets next to each other, so
    the UI can say why nothing is shown. Nothing here mixes two series."""
    sql = "SELECT " + ", ".join(BENCH_COLUMNS["bench_best"]) + " FROM bench_best"
    args = []
    if node_id:
        sql += " WHERE node_id=?"
        args.append(str(node_id))
        if profile:
            sql += " AND profile=?"
            args.append(str(profile))
    sql += " ORDER BY node_id, profile LIMIT ?"
    args.append(int(MAX_POINTS))
    with _db() as c:
        # The SELECT returns the columns in BENCH_COLUMNS order, so node_id is r[0] and profile r[1].
        rows = [_best_row(c, r[0], r[1]) for r in c.execute(sql, args).fetchall()]
    if not rows:
        return {"rows": [], "comparable": True, "message_key": "bench.no_data"}
    if conditions and len(rows) == 1 and _conditions(rows[0]) != _conditions(conditions):
        return {"rows": rows, "comparable": False, "message_key": "bench.not_comparable",
                "stored": {k: rows[0][k] for k in BENCH_COND_KEYS},
                "requested": {k: conditions.get(k) for k in BENCH_COND_KEYS}}
    return {"rows": rows, "comparable": True, "message_key": None}


def clear_bench(node_id=None):
    """Delete stored benchmark rows. With a node only that node's runs and its best row go; without one the
    whole bench namespace goes. The bench tables are a separate namespace, so this never touches samples or
    rollups and cannot change a health state. Returns the counts it deleted. Not called by the sampler:
    an explicit call only, from the config page through the route."""
    with _db() as c:
        if node_id:
            runs = c.execute("DELETE FROM bench_runs WHERE node_id=?", (str(node_id),)).rowcount
            best = c.execute("DELETE FROM bench_best WHERE node_id=?", (str(node_id),)).rowcount
        else:
            runs = c.execute("DELETE FROM bench_runs").rowcount
            best = c.execute("DELETE FROM bench_best").rowcount
    return {"runs": runs, "bests": best}


def _median(vals):
    """Median of the given numbers (stdlib only), None for none. Used for the comparison because one outlier
    run must not move the value two systems are compared by - a mean would."""
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def bench_compare(window_s=None, now=None, limit=200):
    """One row per (node, profile) over the stored runs in the window: run counts, median and best of
    decode/prefill, median and best (lowest) TTFT, last run. Only successful runs carry measurements; failed
    runs are counted (n_failed) so an unstable engine is visible instead of hidden. Profiles stay apart: a
    sequential series and an agentic-xN series are different measurements, the caller groups by profile.
    prompt_hash comes with the row: rows of one profile with different hashes are different series."""
    now = min(int(now or time.time()), int(time.time()))
    sql = ("SELECT node_id, profile, prompt_hash, ts, ttft_s, prefill_tok_s, decode_tok_s, ok FROM bench_runs")
    args = []
    if window_s:
        sql += " WHERE ts>=? AND ts<=?"
        args += [now - int(window_s), now]
    sql += " ORDER BY ts"
    with _db() as c:
        rows = c.execute(sql, args).fetchall()
    groups = {}
    for node, prof, ph, ts, ttft, pre, dec, ok in rows:
        g = groups.setdefault((node, prof, ph), {"node_id": node, "profile": prof, "prompt_hash": ph,
                                                 "n": 0, "n_failed": 0, "last_ts": 0,
                                                 "_ttft": [], "_pre": [], "_dec": []})
        g["last_ts"] = max(g["last_ts"], int(ts))
        if not ok:
            g["n_failed"] += 1
            continue
        g["n"] += 1
        g["_ttft"].append(ttft); g["_pre"].append(pre); g["_dec"].append(dec)
    out = []
    for g in groups.values():
        dec = [x for x in g.pop("_dec") if x is not None]
        pre = [x for x in g.pop("_pre") if x is not None]
        ttft = [x for x in g.pop("_ttft") if x is not None]
        g.update(decode_med=_median(dec), decode_best=max(dec) if dec else None,
                 prefill_med=_median(pre), prefill_best=max(pre) if pre else None,
                 ttft_med=_median(ttft), ttft_best=min(ttft) if ttft else None)
        out.append(g)
    out.sort(key=lambda r: (r["profile"], -(r["decode_med"] or 0), r["node_id"]))
    return out[:int(limit)]


def bench_nodes(limit=200):
    """Node ids that have stored benchmark runs (newest first). Kept apart from store.nodes(), which
    lists telemetry nodes: a node with benchmarks but no samples is a benchmark node, and the benchmark
    page must not read the telemetry list."""
    with _db() as c:
        rows = c.execute("SELECT node_id, MAX(ts) AS m FROM bench_runs GROUP BY node_id "
                         "ORDER BY m DESC LIMIT ?", (int(limit),)).fetchall()
    return [r[0] for r in rows]


def stats(now=None):
    """Row counts per table, for the verification run."""
    with _db() as c:
        raw = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        roll = c.execute("SELECT COUNT(*) FROM rollups").fetchone()[0]
        by_level = {r[0]: r[1] for r in c.execute("SELECT level, COUNT(*) FROM rollups GROUP BY level")}
        cols = [r[1] for r in c.execute("PRAGMA table_info(rollups)")]
        bench_rows_n = c.execute("SELECT COUNT(*) FROM bench_runs").fetchone()[0]
        bench_best_n = c.execute("SELECT COUNT(*) FROM bench_best").fetchone()[0]
        bench_cols = {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in BENCH_COLUMNS}
        # S2: the suite table is a separate namespace; its actual columns are reported the same way, so a
        # verification run can see whether an old DB file got the two added columns through ALTER.
        suite_rows_n = c.execute("SELECT COUNT(*) FROM suite_results").fetchone()[0]
        suite_cols = {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in SUITE_COLUMNS}
    return {"db": str(DB_PATH), "raw": raw, "rollups": roll, "by_level": by_level,
            "rollup_columns": cols, "opts": dict(_opts),
            "bench_runs": bench_rows_n, "bench_best": bench_best_n, "bench_columns": bench_cols,
            "suite_results": suite_rows_n, "suite_columns": suite_cols}


# -------------------------------------------------- S2: std-v1 suite storage (measurement in suite.py)
# One row per (run_id, test) of one suite run. Like the bench tables this is not telemetry: nothing here is
# written by record() and nothing here is read by health.py, so a suite run cannot move a rollup, a health
# state or an alert. Retention is the same as bench_runs (see _prune); there is no suite "best" table, so
# the reference a comparison shows is the newest qualifying stored run, not a value that survives its own
# pruning. This whole section is the S2 block: every S2 name of store.py is here, after stats().

# Two columns are an addition to the documented column list, both needed by the read path: `miner` records
# the miner state the run was measured under (paused / running / none) - without it the comparison could not
# say what conditions a number was taken in; `power_reason` carries the reason for a NULL power instead of a
# filled-in value, so "nothing was measured here" stays visible as a reason and not as a number.
SUITE_COLUMNS = {
    "suite_results": ["id", "ts", "run_id", "node_id", "suite", "suite_hash", "test", "status", "reason",
                      "median", "p95", "cv", "stable", "runs", "n_failed", "unit", "better", "extra_json",
                      "power_w", "tok_per_w", "power_reason", "miner"],
}

# Reasons a stored power can be NULL. They are recorded at write time, not recomputed at read time, because
# the value is either measured from the samples or it is not - the reader has to see which of the two it is
# looking at, and a NULL without a reason is not an answer.
POWER_NO_SAMPLES = "no_samples"       # no raw sample of the power key inside the test window
POWER_NO_GPU_DATA = "no_gpu_data"     # samples exist, but this node reports no GPU metric
POWER_LIVE = "live_collect"           # the value came from the live collect, not from stored samples
POWER_NO_SOURCE = "no_source"         # the caller supplied nothing for this test
GPU_POWER_KEY = "gpu_power"           # the samples key that carries the host GPU power

SUITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS suite_results (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    suite TEXT NOT NULL,
    suite_hash TEXT NOT NULL,
    test TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    median REAL,
    p95 REAL,
    cv REAL,
    stable INTEGER,
    runs INTEGER,
    n_failed INTEGER,
    unit TEXT,
    better TEXT,
    extra_json TEXT,
    power_w REAL,
    tok_per_w REAL,
    power_reason TEXT,
    miner TEXT,
    -- run_id is derived from node_id + started (see _suite_run_id), so the same suite run written twice is
    -- the same run. Without this UNIQUE the "INSERT OR IGNORE" in record_suite is not a dedup at all:
    -- rowcount would always be 1 and a re-recorded run would double every test row.
    UNIQUE (run_id, test)
);
CREATE INDEX IF NOT EXISTS ix_suite_node_ts ON suite_results (node_id, ts);
CREATE INDEX IF NOT EXISTS ix_suite_hash_ts ON suite_results (suite_hash, ts);
"""


def _suite_run_id(result):
    """Stable id of one suite run: sha256 over node_id + started, 16 hex. Derived from the data, not from a
    counter, so a caller that records the same result twice hits the same key and the UNIQUE dedup works."""
    raw = f"{result.get('node_id')}|{result.get('started')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _power_value(power, test):
    """(value, reason) for one test from what the caller measured. `power` is either a callable
    power(test_dict) -> (value, reason) or a dict keyed by the test name whose value is a number or a
    (value, reason) pair. A value that is not a storable number becomes NULL with its reason: nothing here
    estimates a power or fills a gap with 0, and a NULL with no reason says the caller supplied nothing."""
    if callable(power):
        v = power(test)
    elif isinstance(power, dict):
        v = power.get(str(test.get("test") or ""))
    else:
        v = None
    if isinstance(v, (tuple, list)) and len(v) == 2:
        val, reason = v[0], v[1]
    else:
        val, reason = v, None
    n = _num(val)
    if n is None:
        return None, str(reason or POWER_NO_SOURCE)
    return n, (str(reason) if reason else None)


def _extra_obj(text):
    """extra_json back into a dict, or {} when the stored text is not a JSON object. A row written by an
    older version cannot make the comparison read fail; the reader then sees an empty extra instead of a
    crash, and the number columns are still there."""
    try:
        v = json.loads(text or "{}")
    except (ValueError, TypeError):
        return {}
    return v if isinstance(v, dict) else {}


def record_suite(result, power=None):
    """Write one suite run: one row per test of the run_suite result, under the shape the seam documents.
    This is not a telemetry sample - nothing here touches samples or the rollups, so a suite run cannot move
    a health state or fire an alert.

    `power` is the per-test GPU power the caller measured (see _power_value): the average power of the host
    inside that test's own window, from the raw samples, or the live collect when no sample is stored.
    tok_per_w is median / power for a tok/s test and NULL for every other unit, because a latency or a ratio
    is not a rate per watt. `miner` is not part of run_suite's shape: the caller puts the state the run was
    measured under into the result before recording it, and a run recorded without it stores NULL rather than
    assuming "none".

    Returns {run_id, written, rows}. written counts the rows actually inserted, so a re-recorded run reports
    0 and the caller can tell a duplicate from new data - that is what the UNIQUE in the schema makes real.
    The values are stored as they came from run_suite: the median is not recomputed here.
    """
    node_id = str(result.get("node_id") or "")
    suite = str(result.get("suite") or "")
    sh = str(result.get("suite_hash") or "")
    if not node_id or not suite or not sh:
        return {"run_id": None, "written": 0, "rows": [], "message_key": "bench.no_data"}
    if result.get("started") is None:
        # run_id is node_id + started: a fallback time would give every start-less result the same id within a
        # second, and the UNIQUE dedup would drop the second run silently. No start time, no record.
        return {"run_id": None, "written": 0, "rows": [], "message_key": "bench.no_data"}
    run_id = _suite_run_id(result)
    ts = int(result["started"])
    cols = [c for c in SUITE_COLUMNS["suite_results"] if c != "id"]
    out = {"run_id": run_id, "written": 0, "rows": [], "message_key": None}
    with _db() as c:
        for test in result.get("tests") or []:
            name = str(test.get("test") or "")
            if not name:
                continue
            pw, reason = _power_value(power, test)
            med = _num(test.get("median"))
            row = {
                "ts": ts, "run_id": run_id, "node_id": node_id, "suite": suite, "suite_hash": sh,
                "test": name, "status": str(test.get("status") or ""),
                "reason": str(test.get("reason")) if test.get("reason") is not None else None,
                "median": med, "p95": _num(test.get("p95")), "cv": _num(test.get("cv")),
                "stable": _num(test.get("stable")),          # bool becomes 1/0 through _num, None stays None
                "runs": int(test.get("runs") or 0), "n_failed": int(test.get("n_failed") or 0),
                "unit": str(test.get("unit") or ""), "better": str(test.get("better") or ""),
                "extra_json": json.dumps(test.get("extra") or {}, ensure_ascii=False),
                "power_w": pw,
                "power_reason": None if pw is not None else reason,
                # only a rate per watt is meaningful: a latency (s) or a ratio divided by watts is an invented number
                "tok_per_w": (med / pw) if med is not None and pw and test.get("unit") == "tok/s" else None,
                "miner": str(result.get("miner") or "") or None,
            }
            out["rows"].append(row)
            out["written"] += c.execute(
                "INSERT OR IGNORE INTO suite_results (" + ", ".join(cols) + ") VALUES (" +
                ", ".join("?" * len(cols)) + ")", tuple(row[k] for k in cols)).rowcount
    return out


def power_average(node_id, start, end, key=GPU_POWER_KEY):
    """(average, n_key_rows, n_any_rows) of one key's raw samples inside the half-open window [start, end) -
    the same window rule as points_between(). Raw rows only: a rollup average cannot be attributed to one test,
    so the power of a test is read from the samples of that test's own window.

    The three counts are what makes the reason honest. n_key_rows counts rows of THIS key, n_any_rows counts
    every row of that node in the window: "no rows at all" and "rows that report no GPU metric" are different
    states (a third-party adapter reports no GPU data), and both must be stored as a reason instead of being
    filled with an estimate. The caller reads (value, n_key, n_any) and writes NULL plus the reason when the
    value is None.
    The upper bound is clamped to the wall clock (+1 s, the bound is open) exactly like points(): the sampler
    writes with the round-start clock, so a bucket can be ahead of the query clock and must not be read as
    part of a test that already finished."""
    start, end = int(start), int(end)
    if end < start:
        return None, 0, 0
    end = min(end, int(time.time()) + 1)
    with _db() as c:
        rows = c.execute("SELECT key, value FROM samples WHERE node_id=? AND ts>=? AND ts<?",
                         (str(node_id or ""), start, end)).fetchall()
    vals = [_num(r[1]) for r in rows if r[0] == key and _num(r[1]) is not None]
    if not vals:
        return None, 0, len(rows)
    return sum(vals) / len(vals), len(vals), len(rows)


def suite_compare(window_s=None, suite_hash=None, limit=200, now=None):
    """One row per (node, test) inside the window. The value shown is the newest row that is status "ok" AND
    stable, because stability is what makes a median comparable - an unstable run must not become the number
    the table compares by. When the window has no stable run for a test, the newest ok row is used and
    from_stable is False, so the caller shows the cv marker instead of treating the value as comparable. When
    the window has only skipped or refused rows, the newest of them is returned with its reason: a test that
    was skipped for ctx or budget has no number, and the reader must see the reason instead of an empty cell.

    `runs` counts the stored suite runs of this (node, test) inside the window; `test_runs` is the number of
    measured runs inside the chosen row (5, or 3 for a deep-context test), so the two counts are not mixed up.
    `n_failed` is summed over the window, so an engine with failing runs stays visible instead of vanishing.
    Nothing here averages across runs: the stored median of one run is the measurement the suite made.
    `extra` is the parsed extra_json so the reader sees projected_s, thinking_not_disabled and valid without
    parsing JSON in the route. Every value is a bound parameter, the same rule as the history query."""
    now = min(int(now or time.time()), int(time.time()))
    sql = "SELECT " + ", ".join(SUITE_COLUMNS["suite_results"]) + " FROM suite_results"
    args, where = [], []
    if window_s:
        where.append("ts>=? AND ts<=?")
        args += [now - int(window_s), now]
    if suite_hash:
        where.append("suite_hash=?")
        args.append(str(suite_hash))
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts, id LIMIT ?"
    args.append(int(limit or 200) * 200)   # bound: rows, not groups, so a window cannot read without a cap
    with _db() as c:
        rows = [dict(zip(SUITE_COLUMNS["suite_results"], r)) for r in c.execute(sql, args).fetchall()]
    groups = {}
    for r in rows:
        g = groups.setdefault((r["node_id"], r["test"]), {"rows": 0, "n_failed": 0, "last_ts": 0,
                                                          "any": None, "ok": None, "stable": None})
        g["rows"] += 1
        g["n_failed"] += int(r.get("n_failed") or 0)
        g["last_ts"] = max(g["last_ts"], int(r.get("ts") or 0))
        # rows arrive oldest first, so the last assignment is the newest row of each class
        g["any"] = r
        if r.get("status") == "ok":
            g["ok"] = r
            if r.get("stable"):
                g["stable"] = r
    out = []
    for (node, test), g in groups.items():
        chosen = g["stable"] or g["ok"] or g["any"]
        out.append({"node_id": node, "test": test, "suite": chosen.get("suite"),
                    "suite_hash": chosen.get("suite_hash"), "unit": chosen.get("unit"),
                    "better": chosen.get("better"), "status": chosen.get("status"),
                    "reason": chosen.get("reason"), "median": chosen.get("median"),
                    "p95": chosen.get("p95"), "cv": chosen.get("cv"), "stable": chosen.get("stable"),
                    "runs": g["rows"], "n_failed": g["n_failed"], "test_runs": int(chosen.get("runs") or 0),
                    "last_ts": g["last_ts"], "miner": chosen.get("miner"),
                    "power_w": chosen.get("power_w"), "power_reason": chosen.get("power_reason"),
                    "tok_per_w": chosen.get("tok_per_w"), "extra": _extra_obj(chosen.get("extra_json")),
                    "from_stable": g["stable"] is chosen})
    out.sort(key=lambda r: (r["node_id"], r["test"]))
    return out[:int(limit)]


def suite_nodes(limit=200):
    """Node ids that have stored suite results (newest first). Kept apart from store.nodes() (telemetry) and
    store.bench_nodes() (bench runs): a node with suite rows but no samples is a suite node, and the suite
    table must not read the other two lists."""
    with _db() as c:
        rows = c.execute("SELECT node_id, MAX(ts) AS m FROM suite_results GROUP BY node_id "
                         "ORDER BY m DESC LIMIT ?", (int(limit),)).fetchall()
    return [r[0] for r in rows]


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
