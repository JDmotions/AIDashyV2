"""Tests for T1 (p95, clamp, throttle codes, burst storage), B1/B2 (benchmark route, idle check, export,
CSV) and B3's store seam (points_between / p95_between, close/stats).

The store tests use their own instance of store.py on a DB in tests/_artifacts/t1/ (gitignored), never
the production history.db. CD_HISTORY_DB is saved and restored around them, because store.init() writes
the path into the environment. The route tests reuse the server module test_server_misc loaded with its
temp config (tests/_artifacts/config.json) and bind a ThreadingHTTPServer to 127.0.0.1 on a free port; the
only engine they reach is the vLLM HTTP mock. No production config, no service restart, no miner call.

Open bugs are pinned with expectedFailure and listed in tests/README.md; they are not skipped.
"""
import ast
import csv
import importlib.util as ilu
import io
import json
import os
import random
import shutil
import sqlite3
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import sys

import tests  # noqa: F401  - registers the shared engines module first
from tests import engines as _engines_wrapper  # noqa: F401  - sys.modules["engines"] is the real module
from tests import mock_engines as mx
from tests import test_server_misc as tsm

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(REPO, "tests", "_artifacts", "t1")
server = tsm.server
engines = sys.modules["engines"]


def _read(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as f:
        return f.read()


def _load(name, alias):
    spec = ilu.spec_from_file_location(alias, os.path.join(REPO, f"{name}.py"))
    mod = ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StoreBase(unittest.TestCase):
    """A private store instance per test on a fresh DB file."""

    def setUp(self):
        self._env = os.environ.get("CD_HISTORY_DB")
        os.makedirs(ART, exist_ok=True)
        self.db = os.path.join(ART, f"{self.id().rsplit('.', 1)[-1]}.db")
        for suffix in ("", "-wal", "-shm", ".lock"):
            if os.path.exists(self.db + suffix):
                os.remove(self.db + suffix)
        self.store = _load("store", "cdp_store_t1")
        self.store.init(self.db)
        self.T = int(time.time()) - 600          # inside raw retention, behind the wall clock

    def tearDown(self):
        self.store.close()
        if self._env is None:
            os.environ.pop("CD_HISTORY_DB", None)
        else:
            os.environ["CD_HISTORY_DB"] = self._env


class P95Tests(StoreBase):
    def test_percentile_of_30_samples_matches_the_hand_computed_nearest_rank(self):
        vals = [round(0.01 * i, 2) for i in range(1, 31)]
        random.Random(7).shuffle(vals)
        # nearest rank: ceil(0.95 * 30) = 29 -> the 29th smallest value = 0.29
        self.assertEqual(self.store.percentile(vals), 0.29)
        self.assertIsNone(self.store.percentile(vals[:19]))          # below min_n 20

    def test_p95_over_stored_samples_matches_the_hand_computation(self):
        vals = [round(0.01 * i, 2) for i in range(1, 31)]
        random.Random(3).shuffle(vals)
        for i, v in enumerate(vals):
            self.assertEqual(self.store.record("n1", {"ts": self.T + i, "ttft": [v]}), 1)
        self.assertEqual(self.store.p95("n1", "ttft", 3600, now=self.T + 29), (0.29, 30))

    def test_burst_in_one_second_keeps_every_sample(self):
        # Three requests finished in the same second: three rows, not one (UNIQUE includes idx).
        self.assertEqual(self.store.record("n1", {"ts": self.T, "ttft": [0.1, 0.2, 0.3], "cpu": 5}), 4)
        # A re-poll of the same second is still ignored (the dedup the UNIQUE exists for).
        self.assertEqual(self.store.record("n1", {"ts": self.T, "ttft": [0.1, 0.2, 0.3], "cpu": 5}), 0)
        with self.store._db() as c:
            rows = c.execute("SELECT idx, value FROM samples WHERE key='ttft' ORDER BY idx").fetchall()
            n = c.execute("SELECT n FROM rollups WHERE level='minute' AND key='ttft'").fetchone()[0]
        self.assertEqual(rows, [(0, 0.1), (1, 0.2), (2, 0.3)])
        self.assertEqual(n, 3)

    def test_burst_p95_equals_the_in_memory_percentile(self):
        vals = [round(0.01 * i, 2) for i in range(1, 31)]
        for sec in range(3):                     # 30 samples in 3 seconds, 10 per second
            self.store.record("n1", {"ts": self.T + sec, "ttft": vals[sec * 10:(sec + 1) * 10]})
        val, n = self.store.p95("n1", "ttft", 3600, now=self.T + 2)
        self.assertEqual(n, 30)
        self.assertEqual(val, self.store.percentile(vals))

    def test_old_db_with_three_column_unique_is_migrated(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.db + suffix):
                os.remove(self.db + suffix)
        c = sqlite3.connect(self.db)
        c.executescript("CREATE TABLE samples (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, node_id TEXT NOT NULL,"
                        " key TEXT NOT NULL, value REAL NOT NULL, UNIQUE (ts, node_id, key));"
                        f"INSERT INTO samples (ts, node_id, key, value) VALUES ({self.T}, 'n1', 'cpu', 7.0);")
        c.commit()
        c.close()
        self.store.init(self.db)
        self.assertEqual(self.store.record("n1", {"ts": self.T + 1, "ttft": [0.1, 0.2]}), 2)
        with self.store._db() as c:
            cols = [r[1] for r in c.execute("PRAGMA table_info(samples)")]
            old = c.execute("SELECT idx, value FROM samples WHERE key='cpu'").fetchall()
        self.assertIn("idx", cols)
        self.assertEqual(old, [(0, 7.0)])

    def test_p95_min_n_is_configurable(self):
        self.store.init(p95_min_n=5)
        self.assertEqual(self.store.P95_MIN_N, 5)               # what engines.p95_min_n() reads
        self.assertEqual(self.store.percentile([0.1, 0.2, 0.3, 0.4, 0.5]), 0.5)
        for i in range(5):
            self.store.record("n1", {"ts": self.T + i, "ttft": [0.1 * (i + 1)]})
        self.assertEqual(self.store.p95("n1", "ttft", 3600, now=self.T + 4)[1], 5)
        self.assertIsNotNone(self.store.p95("n1", "ttft", 3600, now=self.T + 4)[0])
        self.assertEqual(server.HIST_DEFAULTS.get("p95_min_n"), 20)

    def test_close_and_stats_are_defined_once_and_stats_keeps_the_connection(self):
        tree = ast.parse(_read("store.py"))
        names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
        self.assertEqual(names.count("close"), 1)
        self.assertEqual(names.count("stats"), 1)
        self.store.record("n1", {"ts": self.T, "cpu": 1})
        conn = self.store._conn
        st = self.store.stats()
        self.assertIs(self.store._conn, conn)                    # stats() does not close anything
        self.assertEqual(st["raw"], 1)
        self.store.close()
        self.assertIsNone(self.store._conn)


class WindowSeamTests(StoreBase):
    def test_points_between_and_p95_between_use_the_same_half_open_window(self):
        for i in range(20):
            self.store.record("n1", {"ts": self.T + i, "ttft": [0.1], "cpu": 1, "tok_s": 2})
        self.assertEqual(self.store.p95_between("n1", "ttft", self.T, self.T + 20)[1], 20)
        self.assertEqual(self.store.p95_between("n1", "ttft", self.T, self.T + 19)[1], 19)
        level, pts = self.store.points_between("n1", self.T, self.T + 19)
        self.assertEqual((level, len(pts)), ("raw", 19))
        # two adjacent windows never share a row
        a = self.store.points_between("n1", self.T, self.T + 10)[1]
        b = self.store.points_between("n1", self.T + 10, self.T + 20)[1]
        self.assertEqual(len(a) + len(b), 20)

    def test_degradation_counts_samples_of_its_own_key_on_one_read_path(self):
        insights = _load("insights", "cdp_insights_t1")
        insights.store = self.store
        anchor = self.T
        for i in range(20):                      # previous window [anchor-120, anchor-60): p95 0.1
            self.store.record("n1", {"ts": anchor - 100 + i, "ttft": [0.1], "cpu": 1, "tok_s": 1})
        for i in range(20):                      # current window [anchor-59, anchor+1): p95 0.5
            self.store.record("n1", {"ts": anchor - 19 + i, "ttft": [0.5], "cpu": 1, "tok_s": 1})
        out = insights.degradation("n1", 60, now=anchor)
        self.assertEqual(out["current"]["samples"], 20)          # ttft rows, not key rows per second
        self.assertEqual(out["previous"]["samples"], 20)
        self.assertTrue(out["fired"])
        self.assertEqual(out["ratio"], 5.0)


class T1EngineTests(unittest.TestCase):
    def tearDown(self):
        engines._TTFT_PREV.clear()
        engines._TTFT.clear()

    def test_clamp_and_context_util(self):
        self.assertEqual(engines.clamp_pct(-5), 0.0)
        self.assertEqual(engines.clamp_pct(150), 100.0)
        self.assertIsNone(engines.clamp_pct(float("nan")))
        self.assertIsNone(engines.clamp_pct(True))
        self.assertEqual(engines.context_util(50, 200), 25.0)
        self.assertEqual(engines.context_util(300, 200), 100.0)
        self.assertIsNone(engines.context_util(5, None))

    def test_throttle_codes(self):
        self.assertEqual(engines.throttle_codes({"dcgm_fi_dev_clock_throttle_reasons": [({"gpu": "0"}, 0x08 | 0x20)]}),
                         ["hw", "thermal"])
        self.assertEqual(engines.throttle_codes({"gpu_throttle_thermal": [({}, 1.0)],
                                                 "gpu_throttle_sw_power_cap": [({}, 0.0)]}), ["thermal"])
        self.assertEqual(engines.throttle_codes({"gpu_throttle_thermal": [({}, 0.0)]}), ["none"])
        self.assertIsNone(engines.throttle_codes({"vllm:num_requests_running": [({}, 1.0)]}))

    @staticmethod
    def _hist(base, buckets):
        return {base + "_bucket": [({"le": le}, float(v)) for le, v in buckets.items()]}

    def test_requests_in_the_first_bucket_become_samples(self):
        # Open bug (engines.py ttft_samples): the first finite bucket is skipped (lo is None -> continue),
        # and the counts are used cumulatively, so 3 fast requests show up as 3 samples of the NEXT bucket.
        base = "vllm:time_to_first_token_seconds"
        engines.ttft_samples("n", self._hist(base, {"0.1": 0, "0.5": 0, "+Inf": 0}), base)
        out = engines.ttft_samples("n", self._hist(base, {"0.1": 3, "0.5": 3, "+Inf": 3}), base)
        self.assertEqual(out, [0.05, 0.05, 0.05])

    def test_triton_first_response_histogram_is_stored_in_seconds(self):
        # Open bug (engines.py poll_triton -> fill_t1): nv_inference_first_response_histogram_ms is in
        # milliseconds but is stored under the "ttft" key, which is documented as seconds -> p95 1000x.
        # Poll level, through a Triton mock: two requests between 100 and 500 ms must give 0.3 s.
        hist = {"n": 0}

        def metrics(m):
            return mx.prom([f'nv_inference_first_response_histogram_ms_bucket{{model="r",le="100"}} 0',
                            f'nv_inference_first_response_histogram_ms_bucket{{model="r",le="500"}} {hist["n"]}',
                            f'nv_inference_first_response_histogram_ms_bucket{{model="r",le="+Inf"}} {hist["n"]}',
                            'nv_inference_pending_request_count{model="r"} 0'])
        m = mx.MockEngine("triton", {"/v2": {"name": "triton", "version": "2.61.0", "extensions": []},
                                     "/metrics": metrics})
        try:
            srv = {"host": "127.0.0.1", "port": m.port, "url": m.base, "key": None,
                   "metrics_port": m.port, "service": "triton"}
            p = {"id": "triton-unit", "name": "t", "role": "t", "host": "127.0.0.1", "ui": "/", "service": "triton"}
            engines.poll(srv, p)
            hist["n"] = 2
            d = engines.poll(srv, p)
        finally:
            m.stop()
            engines._STATE.pop("triton-unit", None)
            engines._HIST.pop("triton-unit", None)
        self.assertEqual(d["ttft_samples"], [0.3, 0.3])

    def test_ttft_key_is_defined_once(self):
        # Open (engines.py:161): the literal "ttft" is defined in engines.py and store.py instead of one seam.
        n = 0
        for f in ("engines.py", "store.py"):
            for node in ast.parse(_read(f)).body:
                if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "TTFT_KEY" for t in node.targets) \
                        and isinstance(node.value, ast.Constant):
                    n += 1
        self.assertEqual(n, 1)


class BenchCoreTests(unittest.TestCase):
    def setUp(self):
        self.bench = server.bench
        self._run_once = self.bench.run_once

    def tearDown(self):
        self.bench.run_once = self._run_once

    def _no_run(self, *a, **k):
        raise AssertionError("run_once must not be called on a refused set")

    def test_busy_engine_is_refused_before_any_run(self):
        self.bench.run_once = self._no_run
        # The injected value is the test's own claim about the source, so this stub counts itself:
        # run_set is inside its own request here, and exclude_self must be judged against a
        # self-counting source (see bench_in_flight).
        res = self.bench.run_set({"id": "x", "url": "http://127.0.0.1:1", "counts_self": True},
                                 "long", lambda s, exclude_self=False: 2)
        self.assertEqual(res["message_key"], "bench.engine_busy")
        self.assertEqual(len(res["runs"]), 1)
        self.assertTrue(res["runs"][0]["refused"])
        self.assertEqual(res["runs"][0]["in_flight"], 2)

    def test_unknown_idle_state_is_refused(self):
        self.bench.run_once = self._no_run
        res = self.bench.run_set({"id": "x", "url": "http://127.0.0.1:1", "counts_self": True},
                                 "long", lambda s, exclude_self=False: None)
        self.assertEqual(res["message_key"], "bench.not_idle")

    def test_csv_round_trip(self):
        cols = server.store.BENCH_COLUMNS["bench_runs"]
        rows = [{"id": 1, "ts": 1700000000, "node_id": "maya@127.0.0.1:8080", "profile": "long",
                 "prompt_hash": "abc", "max_tokens": 256, "temperature": 0.0, "ttft_s": 0.123456789,
                 "prefill_tok_s": None, "decode_tok_s": 41.5, "tokens": 300, "wall_s": 6.25, "ok": 0,
                 "error": 'HTTPError: 500, "boom"'}]
        back = list(csv.reader(io.StringIO(server.bench_csv(rows, cols))))
        self.assertEqual(back[0], cols)
        got = dict(zip(cols, back[1]))
        self.assertEqual(got["prefill_tok_s"], "")                       # None stays empty, not 0
        self.assertEqual(float(got["ttft_s"]), 0.123456789)              # raw number, no rounding
        self.assertEqual(got["error"], 'HTTPError: 500, "boom"')         # comma and quotes stay one field
        self.assertEqual(got["node_id"], "maya@127.0.0.1:8080")

    def test_second_request_while_a_run_is_active_gets_429(self):
        self.assertIsNone(server.bench_claim("vllm@127.0.0.1:1", "long"))
        try:
            code, payload = server.bench_run("vllm@127.0.0.1:2", "long")
        finally:
            server.BENCH_ACTIVE.clear()
        self.assertEqual(code, 429)
        self.assertEqual(payload["message_key"], "bench.busy")
        self.assertEqual(payload["active"]["node"], "vllm@127.0.0.1:1")

    def test_runs_on_other_hosts_are_parallel_same_host_is_refused(self):
        try:
            self.assertIsNone(server.bench_claim("maya@10.0.0.1:8080", "long"))
            self.assertIsNone(server.bench_claim("strata@10.0.0.2:8080", "long"))       # other machine
            blocked = server.bench_claim("strata@10.0.0.1:8091", "long")                  # same machine
            self.assertEqual(blocked["node"], "maya@10.0.0.1:8080")
        finally:
            server.BENCH_ACTIVE.clear()

    def test_claim_is_atomic_under_concurrent_requests(self):
        # read-check-write as one block: of 20 threads racing for one host's slot exactly one wins
        wins = []
        def go(i):
            if server.bench_claim(f"n{i}@10.0.0.1:{8000 + i}", "long") is None:   # 20 engines, one host
                wins.append(i)
        try:
            ts = [threading.Thread(target=go, args=(i,)) for i in range(20)]
            [t.start() for t in ts]; [t.join() for t in ts]
            self.assertEqual(len(wins), 1)
        finally:
            server.BENCH_ACTIVE.clear()

    def test_query_params_decode_a_node_id(self):
        p = server.query_params("node=maya%40127.0.0.1%3A8080&range=24h&format=csv")
        self.assertEqual(p["node"], "maya@127.0.0.1:8080")
        self.assertEqual((p["range"], p["format"]), ("24h", "csv"))
        self.assertEqual(server.query_params("node=a@b:1")["node"], "a@b:1")   # unencoded still works


class BenchRouteTests(unittest.TestCase):
    """Route level against the loaded server module with its temp config and the vLLM mock."""

    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.mock = mx.build(["vllm"])["vllm"]
        self.node = f"vllm@127.0.0.1:{self.mock.port}"
        self.srv = {"host": "127.0.0.1", "port": self.mock.port, "url": self.mock.base, "key": None,
                    "service": "vllm", "adapter": True}
        self._cfg = tsm.with_cfg({**tsm.CFG, "machines": [{"host": "127.0.0.1", "name": "local"}]})
        self._discover = server.discover
        self._engines = server.engines
        server.engines = engines          # test_server_misc injects the tests.engines wrapper module
        with server.DISC_LOCK:
            server.DISC["127.0.0.1"] = {"at": time.time(), "servers": [dict(self.srv)]}
        server.SRV_SEEN.pop(self.node, None)
        with server.store._db() as c:
            c.execute("DELETE FROM bench_runs WHERE node_id IN (?, ?)", (self.node, "maya@127.0.0.1:8080"))
            c.execute("DELETE FROM bench_best WHERE node_id IN (?, ?)", (self.node, "maya@127.0.0.1:8080"))

    def tearDown(self):
        self.mock.stop()
        server.discover = self._discover
        server.engines = self._engines
        with server.DISC_LOCK:
            server.DISC.pop("127.0.0.1", None)
        server.SRV_SEEN.pop(self.node, None)
        tsm.CFG.clear()
        tsm.CFG.update(self._cfg)
        with server.COLLECT_LOCK:
            server.COLLECT.update(at=0, data=None)

    def get(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     headers={"Host": f"127.0.0.1:{self.port}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as ex:
            return ex.code, dict(ex.headers), ex.read()

    def _seed_run(self, node):
        run = server.bench.new_run(node, "long")
        run.update(ok=True, ttft_s=0.2, prefill_tok_s=500.0, decode_tok_s=40.0, tokens=280, wall_s=6.0)
        server.store.record_run(run)

    def test_export_without_node_is_refused_with_an_i18n_reason(self):
        code, headers, body = self.get("/api/bench/export?format=csv")
        self.assertEqual(code, 400)
        d = json.loads(body)
        self.assertEqual(d["message_key"], "bench.export_no_node")
        self.assertNotIn("Content-Disposition", headers)

    def test_export_with_an_encoded_node_returns_csv(self):
        self._seed_run("maya@127.0.0.1:8080")
        code, headers, body = self.get("/api/bench/export?format=csv&range=24h&node=maya%40127.0.0.1%3A8080")
        self.assertEqual(code, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/csv"))
        self.assertIn("attachment", headers["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(body.decode())))
        self.assertEqual(rows[0], server.store.BENCH_COLUMNS["bench_runs"])
        self.assertEqual(rows[1][2], "maya@127.0.0.1:8080")

    def test_history_with_an_encoded_node_finds_the_runs_and_the_best(self):
        self._seed_run("maya@127.0.0.1:8080")
        code, _, body = self.get("/api/bench/history?node=maya%40127.0.0.1%3A8080&range=1h")
        d = json.loads(body)
        self.assertEqual((code, d["node"], d["count"]), (200, "maya@127.0.0.1:8080", 1))
        self.assertEqual(d["best"][0]["best_decode_tok_s"], 40.0)
        # /api/history goes through the same parser
        d2 = json.loads(self.get("/api/history?node=maya%40127.0.0.1%3A8080")[2])
        self.assertEqual(d2["node"], "maya@127.0.0.1:8080")

    def test_list_route_returns_node_id_strings(self):
        self._seed_run("maya@127.0.0.1:8080")
        d = json.loads(self.get("/api/bench")[2])
        self.assertIn("maya@127.0.0.1:8080", d["nodes"])
        self.assertTrue(all(isinstance(x, str) for x in d["nodes"]))

    def test_encoded_node_id_resolves_the_engine_and_the_fresh_poll_refuses(self):
        # The mock reports vllm:num_requests_running 2; the run must be refused, nothing stored.
        code, _, body = self.get("/api/bench?node=" + urllib.request.quote(self.node, safe=""))
        d = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(d["node"], self.node)
        self.assertEqual(d["message_key"], "bench.engine_busy")
        self.assertEqual(d["stored"], 0)
        self.assertEqual(server.store.bench_rows(self.node), [])

    def test_idle_check_uses_a_fresh_poll_not_the_cached_snapshot(self):
        # The cached snapshot says idle (in_flight 0), the engine right now says 2 -> 2.
        with server.COLLECT_LOCK:
            server.COLLECT.update(at=time.time(), data={"time": time.time(), "nodes": [
                {"id": self.node, "online": True, "in_flight": 0}]})
        srv = server.bench_resolve(self.node)
        self.assertEqual(server.bench_in_flight(srv), 2)
        # separate state id: the sampler's rate window of this node is not touched
        self.assertNotIn(self.node, engines._STATE)

    def test_engine_lost_from_discovery_still_reaches_the_refusal(self):
        server.discover = lambda machine, force=False: []   # the rescan does not find it either
        with server.DISC_LOCK:
            server.DISC.pop("127.0.0.1", None)              # what collect_machine does after a poll error
        code, payload = server.bench_run(self.node, "long")
        self.assertEqual(payload["message_key"], "bench.no_data")   # never seen by any scan: unknown
        with server.DISC_LOCK:
            server.SRV_SEEN[self.node] = dict(self.srv)     # what _scan remembered while it was found
        code, payload = server.bench_run(self.node, "long")
        self.assertEqual(code, 200)
        self.assertEqual(payload["message_key"], "bench.engine_busy")
        with server.DISC_LOCK:                              # engine unreachable: refused, not "no data"
            server.SRV_SEEN[self.node] = {**self.srv, "url": "http://127.0.0.1:1", "port": 1}
        code, payload = server.bench_run(self.node, "long")
        self.assertEqual(payload["message_key"], "bench.not_idle")

    def test_scan_remembers_found_engines(self):
        with server.DISC_LOCK:
            server.SRV_SEEN.pop(self.node, None)
        saved = (server.scan_ports, server.port_open, server.probe, server.private_host)
        server.scan_ports = lambda cfg=None: [self.mock.port]
        server.port_open = lambda h, p: True
        server.probe = lambda h, p: dict(self.srv)
        server.private_host = lambda h: True
        try:
            server._scan({"host": "127.0.0.1"}, [])
        finally:
            server.scan_ports, server.port_open, server.probe, server.private_host = saved
        self.assertEqual(server.SRV_SEEN[self.node]["url"], self.mock.base)

    # --- clear the stored list (config page button, POST /api/bench/clear) ---
    def test_clear_deletes_only_the_bench_namespace(self):
        self._seed_run(self.node)
        with server.store._db() as c:
            mine = c.execute("SELECT COUNT(*) FROM bench_runs").fetchone()[0]
            mine_best = c.execute("SELECT COUNT(*) FROM bench_best").fetchone()[0]
            samples = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
            rollups = c.execute("SELECT COUNT(*) FROM rollups").fetchone()[0]
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/bench/clear",
                                    data=b"{}", headers={"Content-Type": "application/json",
                                                         "Host": f"127.0.0.1:{self.port}"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            code, d = r.status, json.loads(r.read())
        self.assertEqual((code, d["message_key"]), (200, "bench.cleared"))
        # clear without a node deletes the whole namespace, including rows other tests left behind
        self.assertEqual(d["deleted"]["runs"], mine)
        self.assertEqual(d["deleted"]["bests"], mine_best)
        # A benchmark is a separate namespace: clearing it cannot change a health state, so telemetry stays.
        with server.store._db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM samples").fetchone()[0], samples)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM rollups").fetchone()[0], rollups)

    def test_clear_with_a_node_keeps_the_other_nodes(self):
        other = "other@127.0.0.1:9"
        self._seed_run(self.node); self._seed_run(other)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/bench/clear",
                                    data=json.dumps({"node": other}).encode(),
                                    headers={"Content-Type": "application/json",
                                             "Host": f"127.0.0.1:{self.port}"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read())
        self.assertEqual(d["deleted"]["runs"], 1)
        self.assertEqual(server.store.bench_rows(other), [])
        self.assertEqual({r["node_id"] for r in server.store.bench_rows(self.node)}, {self.node})

    # --- the enabled switch: page hidden on the main view, run refused on the route ---
    def test_disabled_bench_answers_with_the_switch_and_refuses_a_run(self):
        cfg = dict(tsm.CFG)
        try:
            tsm.CFG.update({**cfg, "bench": {"enabled": False}})
            code, _, body = self.get("/api/bench")
            d = json.loads(body)
            self.assertEqual((code, d["enabled"], d["message_key"]), (200, False, "bench.disabled"))
            # A run is refused instead of measured: a disabled benchmark must not pull inference time.
            code, _, body = self.get("/api/bench?node=" + urllib.request.quote(self.node, safe=""))
            d = json.loads(body)
            self.assertEqual((code, d["message_key"]), (403, "bench.disabled"))
            self.assertEqual(server.store.bench_rows(self.node), [])
        finally:
            tsm.CFG.clear(); tsm.CFG.update(cfg)

    def test_bench_block_is_validated_and_clamped(self):
        # bench_cfg() reads the config block; unknown keys are ignored, an unparsable value falls back to
        # the default instead of becoming a wrong switch. No file is written here: apply_config would write
        # CFG_PATH, and a test must not touch a config file (rule: test values are placeholders only).
        saved = dict(tsm.CFG)
        try:
            tsm.CFG.update({"bench": {"enabled": False, "max_rows": 99999, "unknown_key": 1}})
            self.assertFalse(server.bench_cfg()["enabled"])
            self.assertEqual(server.bench_cfg()["max_rows"], server.BENCH_DEFAULTS["max_rows"])
            tsm.CFG.update({"bench": {"enabled": "not a bool", "timeout_s": "x"}})
            self.assertTrue(bool(server.bench_cfg()["enabled"]))     # unparsable keeps the default
            self.assertEqual(server.bench_cfg()["timeout_s"], server.BENCH_DEFAULTS["timeout_s"])
        finally:
            tsm.CFG.clear(); tsm.CFG.update(saved)

    def test_clear_route_refuses_without_login_when_auth_is_set(self):
        # A write route is guarded like every other POST route; a read route would not be.
        saved = dict(tsm.CFG)
        try:
            tsm.CFG.update({**saved, "auth": {"user": "u", "salt": "00", "iterations": 1,
                                              "hash": "0" * 64, "secret": "00", "session_h": 1,
                                              "require_for": "always"}})
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/bench/clear", data=b"{}",
                                         headers={"Content-Type": "application/json",
                                                  "Host": f"127.0.0.1:{self.port}"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    code, body = r.status, json.loads(r.read())
            except urllib.error.HTTPError as ex:
                code, body = ex.code, json.loads(ex.read())
            self.assertEqual((code, body["message_key"]), (401, "srv.login_required"))
        finally:
            tsm.CFG.clear(); tsm.CFG.update(saved)

    def test_idle_check_refuses_on_a_source_that_does_not_count_the_caller(self):
        # exclude_self is only true for a source that counts its own request. An adapter poll does not, so a
        # value of 1 there is a competing load, not the caller's run: subtracting would hide it.
        saved = dict(tsm.CFG)
        try:
            tsm.CFG.clear(); tsm.CFG.update(saved)
            srv = {"id": "x", "url": "http://127.0.0.1:1", "service": "vllm", "adapter": True}
            engines._STATE.clear()
            real = engines.POLL.get("vllm")     # restored below: popping it broke every later vLLM test
            engines.POLL["vllm"] = lambda s, pr: {"online": True, "in_flight": 1}
            try:
                # adapter source: nothing subtracted, 1 stays a competing load (refused by run_set)
                self.assertEqual(server.bench_in_flight(srv, exclude_self=True), 1)
                # a stub that declares itself self-counting keeps the caller's run as 0 -> idle
                self.assertEqual(server.bench_in_flight({**srv, "counts_self": True}, exclude_self=True), 0)
                self.assertEqual(server.bench_in_flight(srv), 1)
            finally:
                if real is not None:
                    engines.POLL["vllm"] = real
                else:
                    engines.POLL.pop("vllm", None)
        finally:
            tsm.CFG.clear(); tsm.CFG.update(saved)


class BenchCompareTests(unittest.TestCase):
    """Comparison across systems: grouped per (node, profile), medians, failed runs counted not measured."""
    def setUp(self):
        with server.store._db() as c:
            c.execute("DELETE FROM bench_runs WHERE node_id LIKE 'cmp-%'")

    def tearDown(self):
        self.setUp()

    def _run(self, node, profile, dec, ok=True, ts=None):
        r = server.bench.new_run(node, profile, ts=ts or int(time.time()) - 5)
        r.update(ok=ok, ttft_s=0.1, prefill_tok_s=100.0, decode_tok_s=dec if ok else None,
                 tokens=10, wall_s=1.0, error=None if ok else "x")
        server.store.record_run(r)

    def test_rows_per_node_and_profile_with_median_not_mean(self):
        for d in (10.0, 11.0, 100.0):                    # outlier 100: median 11, mean would be 40
            self._run("cmp-a@1.1.1.1:1", "long", d)
        self._run("cmp-a@1.1.1.1:1", "long", None, ok=False)
        self._run("cmp-b@2.2.2.2:1", "long", 20.0)
        self._run("cmp-b@2.2.2.2:1", "agentic-x4", 5.0)
        rows = [r for r in server.store.bench_compare(3600) if r["node_id"].startswith("cmp-")]
        a = next(r for r in rows if r["node_id"].startswith("cmp-a"))
        self.assertEqual((a["n"], a["n_failed"], a["decode_med"], a["decode_best"]), (3, 1, 11.0, 100.0))
        profiles = {(r["node_id"][:5], r["profile"]) for r in rows}
        self.assertIn(("cmp-b", "agentic-x4"), profiles)          # agentic is its own row, never merged
        self.assertEqual(len(rows), 3)

    def test_compare_route_answers_with_rows(self):
        self._run("cmp-c@3.3.3.3:1", "long", 30.0)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/bench/compare?range=24h",
                                         headers={"Host": f"127.0.0.1:{port}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.loads(r.read())
        finally:
            httpd.shutdown(); httpd.server_close()
        self.assertEqual(d["range"], "24h")
        self.assertTrue(any(r["node_id"] == "cmp-c@3.3.3.3:1" and r["decode_med"] == 30.0 for r in d["rows"]))


class AgenticTests(unittest.TestCase):
    """Agentic extra: N concurrent requests on one engine, its own series."""
    def setUp(self):
        self.b = server.bench
        self._run_once = self.b.run_once

    def tearDown(self):
        self.b.run_once = self._run_once

    def test_profile_and_hash_are_a_separate_series(self):
        b = self.b
        self.assertEqual(b.agentic_n("agentic-x4"), 4)
        self.assertIsNone(b.agentic_n("agentic-x3"))             # outside AGENTIC_N
        self.assertEqual(b.norm_profile("agentic-x8"), "agentic-x8")
        self.assertNotEqual(b.prompt_hash("agentic-x4"), b.prompt_hash("long"))
        self.assertNotEqual(b.prompt_hash("agentic-x4"), b.prompt_hash("agentic-x2"))

    def test_a_round_runs_n_requests_concurrently_with_distinct_prompts(self):
        b, lock, state = self.b, threading.Lock(), {"now": 0, "peak": 0, "prompts": []}
        def fake(srv, prompt, profile=None, node_id=None, **kw):
            with lock:
                state["now"] += 1; state["peak"] = max(state["peak"], state["now"]); state["prompts"].append(prompt)
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            r = b.new_run(node_id, profile); r.update(ok=True, tokens=10, wall_s=0.05); return r
        b.run_once = fake
        out = b.run_set({"id": "x@h:1"}, "agentic-x4", lambda s, exclude_self=False: 0)
        n_prompts = len(b.PROMPT_SETS[b.AGENTIC_BASE])
        self.assertEqual(state["peak"], 4)
        self.assertEqual(len(out["runs"]), 4 * n_prompts)
        self.assertEqual(len(out["rounds"]), n_prompts)
        self.assertEqual(len(set(state["prompts"])), len(state["prompts"]))   # no shared prefix-cache hit
        self.assertTrue(all(r["profile"] == "agentic-x4" for r in out["runs"]))
        self.assertIsNotNone(out["rounds"][0]["aggregate_tok_s"])

    def test_busy_engine_is_refused_before_the_round(self):
        b = self.b
        b.run_once = lambda *a, **k: self.fail("must not run on a busy engine")
        out = b.run_set({"id": "x@h:1"}, "agentic-x2", lambda s, exclude_self=False: 1)
        self.assertEqual(out["message_key"], "bench.engine_busy")


class _BenchRunStubBase(unittest.TestCase):
    """bench_run with every outside seam stubbed: no engine, no gate, no store write. run_set records the
    arguments it was called with and returns whatever self.result holds."""
    node = "stub@127.0.0.1:9"

    def setUp(self):
        self.calls = []
        self.result = None
        self._saved = {"run_set": server.bench.run_set, "bench_resolve": server.bench_resolve,
                       "miner_gate_state": server.miner_gate_state,
                       "bench_gate_warning": server.bench_gate_warning, "bench_best": server.store.bench_best,
                       "record_run": server.store.record_run}
        self._seen = dict(server.SRV_SEEN)
        self._seen_key = self.node
        self._cfg = json.loads(json.dumps(tsm.CFG))
        srv = {"id": self.node, "host": "127.0.0.1", "port": 9, "url": "http://127.0.0.1:9", "service": "stub"}
        server.SRV_SEEN[self.node] = dict(srv)

        def fake_run_set(srv, profile, in_flight, **kw):
            self.calls.append({"profile": profile, **kw})
            return dict(self.result)
        server.bench.run_set = fake_run_set
        server.bench_resolve = lambda node_id: dict(srv)
        server.miner_gate_state = lambda srv: None
        server.bench_gate_warning = lambda srv, n: None
        server.store.bench_best = lambda *a, **k: {"rows": [], "comparable": True}
        server.store.record_run = lambda run: run.get("stored")

    def tearDown(self):
        server.bench.run_set = self._saved["run_set"]
        server.bench_resolve = self._saved["bench_resolve"]
        server.miner_gate_state = self._saved["miner_gate_state"]
        server.bench_gate_warning = self._saved["bench_gate_warning"]
        server.store.bench_best = self._saved["bench_best"]
        server.store.record_run = self._saved["record_run"]
        server.SRV_SEEN.pop(self._seen_key, None)
        server.SRV_SEEN.update(self._seen)
        tsm.CFG.clear()
        tsm.CFG.update(self._cfg)

    @staticmethod
    def _res(profile, **extra):
        # runs stay empty, so no store.record_run is reached
        return {"node_id": _BenchRunStubBase.node, "profile": profile, "prompt_hash": "h", "max_tokens": 64,
                "temperature": 0.0, "runs": [], "message_key": None, **extra}


class BenchPayloadTests(_BenchRunStubBase):
    """GLM crosscheck: the agentic rounds must reach the client, and the timeout comes from config."""

    def test_agentic_rounds_and_concurrency_reach_the_payload(self):
        rounds = [{"round": 0, "aggregate_tok_s": 123.4, "wall_s": 1.0}]
        self.result = self._res("agentic-x4", concurrency=4, rounds=rounds)
        code, payload = server.bench_run(self.node, "agentic-x4")
        self.assertEqual(code, 200)
        self.assertEqual(payload["concurrency"], 4)
        self.assertEqual(payload["rounds"], rounds)
        self.result = self._res("long")                     # sequential: no keys are invented
        code, payload = server.bench_run(self.node, "long")
        self.assertEqual(code, 200)
        self.assertIsNone(payload.get("rounds"))
        self.assertIsNone(payload.get("concurrency"))

    def test_run_set_gets_the_config_timeout(self):
        # a value different from bench.TIMEOUT (60), otherwise the default would pass by coincidence
        tsm.CFG["bench"] = {**(tsm.CFG.get("bench") or {}), "timeout_s": 17}
        self.result = self._res("long")
        server.bench_run(self.node, "long")
        self.assertEqual(self.calls[-1]["timeout"], 17)
        self.assertNotEqual(self.calls[-1]["timeout"], server.bench.TIMEOUT)


class BenchCapTests(_BenchRunStubBase):
    """bench.max_rows is a live cap: a request for more runs is cut to the config value."""

    def test_max_rows_caps_the_requested_runs(self):
        tsm.CFG["bench"] = {"enabled": True, "max_rows": 50, "timeout_s": 60}
        self.result = self._res("long")
        code, _ = server.bench_run(self.node, "long", max_runs=500)
        self.assertEqual(code, 200)
        self.assertEqual(self.calls[-1]["max_runs"], 50)


if __name__ == "__main__":
    unittest.main()
