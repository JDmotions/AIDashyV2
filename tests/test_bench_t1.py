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
        res = self.bench.run_set({"id": "x", "url": "http://127.0.0.1:1"}, "long", lambda s: 2)
        self.assertEqual(res["message_key"], "bench.engine_busy")
        self.assertEqual(len(res["runs"]), 1)
        self.assertTrue(res["runs"][0]["refused"])
        self.assertEqual(res["runs"][0]["in_flight"], 2)

    def test_unknown_idle_state_is_refused(self):
        self.bench.run_once = self._no_run
        res = self.bench.run_set({"id": "x", "url": "http://127.0.0.1:1"}, "long", lambda s: None)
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
        self.assertTrue(server.BENCH_LOCK.acquire(blocking=False))
        try:
            code, payload = server.bench_run("vllm@127.0.0.1:1", "long")
        finally:
            server.BENCH_LOCK.release()
        self.assertEqual(code, 429)
        self.assertEqual(payload["message_key"], "bench.busy")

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


if __name__ == "__main__":
    unittest.main()
