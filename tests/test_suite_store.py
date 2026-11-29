"""S2: the std-v1 suite storage and the server side (the measurement itself is S1's suite.py).

No network, no engine, no miner, no thread: the suite result is a stub in exactly the shape the handoff
documents for run_suite (including the Time budget fields), gate._act is replaced by a fake that only records
what would have happened, the live collect and the miner cache are seams replaced by dicts, and the run is
called synchronously instead of in a thread. The store runs on its own test DB under tests/_artifacts - never
the production config.json, never the repo's history.db or dashboard.log.

Two things that look like normal test setup but are not, and why:
- gate is used through server.gate, not through `import gate`. server.py loads gate.py by path and does not
  register it in sys.modules, so a plain import here would be a second instance and patching its _act would
  not reach the code under test.
- log_error is replaced by a list. The runner logs a failed run, and the real log_error appends to the repo's
  dashboard.log - a test must not write there.

Run order and budget as the spec states them: cheapest first, deep-context tests 3 runs, and a test that does
not fit the budget is `skipped` with reason `budget` and extra.projected_s.
"""
import json
import os
import re
import time
import unittest

from tests.test_server_misc import server, with_cfg

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(REPO, "tests", "_artifacts")
TEST_DB = os.path.join(ART, "suite_test.db")
T0 = 1_700_000_000.0
HOST = "192.0.2.77"                       # RFC 5737 documentation range, never a real host
NODE = f"vllm@{HOST}:8000"
NODE2 = f"vllm@{HOST}:8001"
HASH = "a1b2c3d4e5f60718"
MINERS = {HOST: {"kind": "systemd", "unit": "miner.service", "process": "SRBMiner-MULTI"}}
GATE = server.gate                        # the instance the runner actually calls
REFRESHED = []                            # hosts the runner read synchronously (fake: no ssh)
PLACEHOLDER = re.compile("[{]([^{}]+)[}]")   # a {placeholder} inside an i18n string


def make_result(started=T0, miner=None, budget=300, elapsed=42.0, suite_hash=HASH, node=NODE):
    """The run_suite response, exactly as the seam documents it, with the Time budget fields."""
    tests = []
    for i, (name, unit, better, n, ok) in enumerate([
            ("ttft_short", "s", "lower", 5, True), ("tg128", "tok/s", "higher", 5, True),
            ("conc1", "tok/s", "higher", 5, True), ("pp512", "tok/s", "higher", 5, True),
            ("tg128_d16k", "tok/s", "higher", 3, True), ("pp32k", "tok/s", "higher", 3, False)]):
        t_start = started + 10 * i
        tests.append({"test": name, "kind": "latency" if unit == "s" else "prefill", "unit": unit,
                      "better": better, "status": "ok" if ok else "skipped",
                      "reason": None if ok else "budget", "runs": n, "n_failed": 0,
                      "values": [0.4, 0.5, 0.45, 0.46, 0.44][:n],
                      "median": 0.45 if ok else None, "p95": 0.5 if ok else None,
                      "cv": 0.05 if ok else None, "stable": True if ok else None,
                      "t_start": t_start, "t_end": t_start + 6,
                      "extra": {"prompt_tokens": 512, "exact_len": True, "reasoning_chunks": 0,
                                "first_content_s": 0.4, "valid": None, "per_request_tok_s": None,
                                "thinking_not_disabled": False,
                                "projected_s": 180.0 if not ok else None}})
    return {"suite": "std-v1", "suite_hash": suite_hash, "method": 2, "node_id": node,
            "started": started, "ended": started + elapsed, "budget_s": budget, "elapsed_s": elapsed,
            "tests": tests, "miner": miner}


class StoreTests(unittest.TestCase):
    """The storage side: one row per (run_id, test), the dedup, the compare rule, the power columns, the
    retention. Every name used here is store.py's own S2 block."""

    def setUp(self):
        self.saved_db = server.DB_PATH
        server.store.init(TEST_DB)
        # Clean slate for this test. Pruning at "now + retention + 1" is the same delete the sampler runs on
        # write, not a second code path a test could invent.
        server.store.prune(now=int(time.time()) + server.store.options()["retention_s"] + 1)  # real now: deletes T0+offset rows too

    def tearDown(self):
        server.store.init(self.saved_db)

    def test_one_row_per_run_and_test(self):
        out = server.store.record_suite(make_result())
        self.assertEqual(out["written"], 6)
        rows = server.store.suite_compare(None, HASH)
        self.assertEqual(len(rows), 6)
        self.assertEqual({r["test"] for r in rows}, {t["test"] for t in make_result()["tests"]})
        self.assertEqual({r["node_id"] for r in rows}, {NODE})
        r = next(r for r in rows if r["test"] == "ttft_short")
        self.assertEqual((r["unit"], r["better"]), ("s", "lower"))
        self.assertEqual(r["suite_hash"], HASH)

    def test_recording_the_same_run_twice_is_a_dedup(self):
        """run_id is derived from node_id + started, so UNIQUE (run_id, test) makes the INSERT OR IGNORE real.
        Without the UNIQUE rowcount would always be 1 and a re-recorded run would double every test row."""
        first = server.store.record_suite(make_result())
        second = server.store.record_suite(make_result())
        self.assertEqual(first["written"], 6)
        self.assertEqual(second["written"], 0)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(len(server.store.suite_compare(None, HASH)), 6)

    def test_compare_keeps_only_the_requested_hash(self):
        server.store.record_suite(make_result())
        server.store.record_suite(make_result(started=T0 + 5000, suite_hash="ffffffffffffffff"))
        rows = server.store.suite_compare(None, HASH)
        self.assertEqual(len(rows), 6)
        self.assertEqual({r["suite_hash"] for r in rows}, {HASH})

    def test_compare_shows_the_latest_stable_run_not_the_newest(self):
        """An unstable run must not become the number the table compares by. When the newest run is not
        stable, from_stable says so instead of the value being quietly replaced - the reader shows the cv
        marker then."""
        stable = make_result()
        for t in stable["tests"]:
            if t["test"] == "tg128":
                t["median"] = 40.0
        server.store.record_suite(stable)
        newer_unstable = make_result(started=T0 + 1000)
        for t in newer_unstable["tests"]:
            if t["test"] == "tg128":
                t["median"] = 25.0
                t["stable"] = False
        server.store.record_suite(newer_unstable)
        row = next(r for r in server.store.suite_compare(None, HASH) if r["test"] == "tg128")
        self.assertEqual(row["median"], 40.0)
        self.assertTrue(row["from_stable"])
        self.assertEqual(row["runs"], 2)                      # stored suite runs in the window
        self.assertEqual(row["test_runs"], 5)                # measured runs inside the chosen row
        self.assertEqual(row["last_ts"], int(T0 + 1000))

    def test_compare_without_a_stable_run_marks_the_row(self):
        r = make_result()
        for t in r["tests"]:
            if t["status"] == "ok":
                t["stable"] = False                       # no stable run in the window
        server.store.record_suite(r)
        row = next(r for r in server.store.suite_compare(None, HASH)
                   if r["test"] == "tg128" and not r["from_stable"])
        self.assertEqual(row["median"], 0.45)                # the newest ok row, read as not comparable
        self.assertEqual(row["cv"], 0.05)

    def test_result_without_start_time_is_refused_not_merged(self):
        """Crosscheck (5090): run_id is node + started; a time.time() fallback gave start-less results one shared
        id per second and the UNIQUE dedup dropped the second run silently."""
        r = make_result()
        r["started"] = None
        out = server.store.record_suite(r)
        self.assertEqual((out["written"], out["run_id"]), (0, None))
        self.assertEqual(out["message_key"], "bench.no_data")

    def test_deep_context_test_keeps_its_three_runs(self):
        server.store.record_suite(make_result())          # own data: the test must not live on another's rows
        row = next(r for r in server.store.suite_compare(None, HASH) if r["test"] == "tg128_d16k")
        self.assertEqual(row["test_runs"], 3)

    def test_skipped_test_keeps_reason_and_projection(self):
        """A budget skip has no number; the reason and the projected time are what the UI shows."""
        server.store.record_suite(make_result())
        row = next(r for r in server.store.suite_compare(None, HASH) if r["test"] == "pp32k")
        self.assertEqual((row["status"], row["reason"]), ("skipped", "budget"))
        self.assertIsNone(row["median"])
        self.assertEqual(row["extra"]["projected_s"], 180.0)

    def test_refused_test_survives_without_a_number(self):
        r = make_result()
        r["tests"][1] = dict(r["tests"][1], status="refused", reason="busy", median=None, stable=None)
        server.store.record_suite(r)
        row = next(x for x in server.store.suite_compare(None, HASH) if x["test"] == "tg128")
        self.assertEqual((row["status"], row["reason"]), ("refused", "busy"))
        self.assertIsNone(row["median"])

    def test_power_stays_null_with_its_reason(self):
        """Nothing is guessed and nothing is filled with 0: a NULL power carries the reason for the NULL."""
        out = server.store.record_suite(make_result(), power={t["test"]: (None, "no_samples")
                                                              for t in make_result()["tests"]})
        for r in out["rows"]:
            self.assertIsNone(r["power_w"])
            self.assertIsNone(r["tok_per_w"])
            self.assertEqual(r["power_reason"], "no_samples")
        # the caller supplying nothing is its own reason, not a silent 0
        out2 = server.store.record_suite(make_result(started=T0 + 2000), power=None)
        self.assertEqual({r["power_reason"] for r in out2["rows"]}, {"no_source"})

    def test_tok_per_w_only_for_a_rate(self):
        """tok/W is median/power for a tok/s test and NULL for a latency or a ratio - a latency is not a
        rate per watt, so a number here would be an invented one."""
        out = server.store.record_suite(make_result(started=T0 + 4000),
                                        power={t["test"]: 60.0 for t in make_result()["tests"]})
        rows = {r["test"]: r for r in out["rows"]}
        self.assertAlmostEqual(rows["tg128"]["tok_per_w"], 0.45 / 60.0, places=9)
        self.assertIsNone(rows["ttft_short"]["tok_per_w"])
        self.assertEqual(rows["tg128"]["power_w"], 60.0)
        self.assertIsNone(rows["tg128"]["power_reason"])

    def test_power_from_the_samples_of_the_test_window(self):
        """Raw rows only, the test's own window: a rollup average cannot be attributed to one test. The two
        counts are what tells "no samples" from "samples without that GPU metric" apart."""
        self.assertGreaterEqual(server.store.record(NODE, {"ts": int(T0), "node_id": NODE, "gpu_power": 70.0}), 1)
        self.assertEqual(server.store.power_average(NODE, T0, T0 + 1), (70.0, 1, 1))
        server.store.record(NODE, {"ts": int(T0) + 2, "node_id": NODE, "cpu": 12.0})
        self.assertEqual(server.store.power_average(NODE, T0 + 2, T0 + 3), (None, 0, 1))
        self.assertEqual(server.store.power_average(NODE, T0 + 100, T0 + 101), (None, 0, 0))

    def test_retention_prunes_the_suite_like_bench_runs(self):
        """No suite-best table: the reference is the newest qualifying row inside the window, and the window
        itself ages out under the same retention as the rollups."""
        server.store.record_suite(make_result(started=T0 - 40 * 86400))
        server.store.record_suite(make_result())
        out = server.store.prune(now=int(T0))
        self.assertEqual(out["suite"], 6)                     # the aged run's rows go, today's stay
        self.assertEqual(len(server.store.suite_compare(None, HASH)), 6)
        # a window that ends before the newest run reads nothing: the comparison is window-bound
        self.assertEqual(len(server.store.suite_compare(3600, HASH, now=T0 - 7200)), 0)

    def test_suite_nodes_is_its_own_list(self):
        server.store.record_suite(make_result())
        server.store.record(NODE, {"ts": int(T0), "node_id": "telemetry@192.0.2.99:1", "gpu_power": 50.0})
        self.assertEqual(server.store.suite_nodes(), [NODE])


MINER_CACHE = {}
LOG_LINES = []


class ServerTests(unittest.TestCase):
    """The runner: the claim rules, the job map, the miner pause, the budget clamp, the route payloads.
    Every seam is replaced (no resolve, no poll, no signal, no thread) and the real logic is what runs."""

    def setUp(self):
        self.saved_db = server.DB_PATH
        server.store.init(TEST_DB)
        server.store.prune(now=int(time.time()) + server.store.options()["retention_s"] + 1)  # real now: deletes T0+offset rows too
        self.saved_cfg = with_cfg({"machines": [{"host": HOST, "name": "test"}], "miners": MINERS})
        self.saved = {}
        for name, value in (("suite", self.stub_suite()),
                            ("bench_resolve", lambda node_id: {"id": node_id, "host": HOST, "port": 8000,
                                                               "service": "vllm", "adapter": False}),
                            ("bench_in_flight", lambda srv, exclude_self=False: 0),
                            ("suite_live_power", lambda node_id: None),
                            # a cached entry carries "at" (it was polled); a missing entry is "never polled"
                            ("suite_miner_source", lambda host: (dict(MINER_CACHE[host], at=1.0)
                                                                 if host in MINER_CACHE else {})),
                            ("suite_miner_refresh", lambda host: REFRESHED.append(host)),
                            ("suite_spawn", lambda job_id: server.suite_run_job(job_id)),
                            ("log_error", lambda msg: LOG_LINES.append(str(msg))),
                            ("gate_cfg", lambda cfg=None: {"enabled": False, "resume_after_s": 60,
                                                           "pause_flag": "/tmp/opencode/absent.flag"})):
            self.saved[name] = getattr(server, name)
            setattr(server, name, value)
        self.saved_act, self.calls, self.ok = GATE._act, [], True
        GATE._act = self.fake_act
        server.BENCH_ACTIVE.clear()
        server.SUITE_JOBS.clear()
        MINER_CACHE.clear()
        LOG_LINES.clear()
        REFRESHED.clear()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(server, name, value)
        GATE._act = self.saved_act
        server.BENCH_ACTIVE.clear()
        server.SUITE_JOBS.clear()
        MINER_CACHE.clear()
        server.store.init(self.saved_db)
        with_cfg(self.saved_cfg)

    def fake_act(self, host, mcfg, pause):
        self.calls.append(("pause" if pause else "resume", host))
        if self.ok:
            MINER_CACHE[host] = {"running": not pause, "paused": pause}
        return (True, None) if self.ok else (False, "rc=2")

    def stub_suite(self):
        class Stub:
            SUITE = "std-v1"
            TESTS = {"ttft_short": {"set": "core"}, "tg128": {"set": "core"},
                     "tg128_d16k": {"set": "core"}, "pp32k": {"set": "extended"}}

            def suite_hash(self, tests):
                return HASH

            def run_suite(self, srv, in_flight, tests=None, timeout=None, progress=None,
                           now=time.time, budget_s=300):
                if progress:
                    progress({"test": "ttft_short", "index": 1, "total": len(tests or self.TESTS)})
                return make_result(budget=budget_s)
        return Stub()

    def test_empty_cache_is_read_once_and_unknown_stays_unpaused(self):
        """Live bug: right after a restart the miner cache was empty and read as "not running" - the suite measured
        next to a mining GPU. Now the state is read once synchronously; still unknown means: nothing is acted on."""
        state, acted, note = server.suite_miner_prepare(HOST, wait_s=0)
        self.assertEqual(REFRESHED, [HOST])                  # read once, not guessed from {}
        self.assertEqual((state, acted), ("unknown", False))
        self.assertEqual(self.calls, [])                     # no pause on an unknown state

    def test_empty_cache_then_running_is_paused(self):
        server.suite_miner_refresh = lambda host: (REFRESHED.append(host), MINER_CACHE.__setitem__(host, {"running": True}))
        state, acted, _ = server.suite_miner_prepare(HOST, wait_s=0)
        self.assertEqual((state, acted), ("paused", True))
        self.assertEqual(self.calls, [("pause", HOST)])

    def test_miner_paused_by_someone_else_is_not_resumed_by_the_run(self):
        """Opus: gate off and the miner already paused elsewhere - the run must not claim and later resume it."""
        MINER_CACHE[HOST] = {"running": False, "paused": True}
        state, acted, _ = server.suite_miner_prepare(HOST, wait_s=0)
        self.assertEqual((state, acted), ("paused", False))
        self.assertEqual(self.calls, [])

    def test_budget_default_and_clamp(self):
        """Default 300; an out-of-range value is clamped, not trusted; an unparseable one falls back to the
        default. Both the query form the route documents and the JSON body form the page sends are read."""
        self.assertEqual(server.suite_budget("node=x"), 300)
        self.assertEqual(server.suite_budget("budget=600"), 600)
        self.assertEqual(server.suite_budget("budget=30"), 60)
        self.assertEqual(server.suite_budget("budget=9999"), 1800)
        self.assertEqual(server.suite_budget("budget=abc"), 300)
        self.assertEqual(server.suite_budget("", {"budget": 900}), 900)

    def test_post_answers_202_and_stores_the_result(self):
        code, payload = server.suite_start(NODE)
        self.assertEqual(code, 202)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["node"], NODE)
        self.assertTrue(payload["job"])
        self.assertEqual(payload["budget_s"], 300)
        st = server.suite_status(NODE)[1]
        self.assertFalse(st["running"])
        self.assertEqual(st["result"]["budget_s"], 300)
        self.assertEqual(st["result"]["elapsed_s"], 42.0)
        self.assertEqual(st["stored"]["written"], 6)
        self.assertEqual(len(server.store.suite_compare(None, HASH)), 6)

    def test_second_request_for_the_same_host_is_429(self):
        """The same slot rule as bench_run, in both directions: a plain benchmark and a suite cannot overlap
        on one machine because they share the GPU. The slot is claimed by the request and released when the
        run ends - in this test the run is synchronous, so the claim is made by hand to see the state a
        running request holds, and the release is checked afterwards."""
        self.assertIsNone(server.bench_claim(NODE, "std-v1"))           # a run is in flight on this host
        code, payload = server.suite_start(NODE2)
        self.assertEqual(code, 429)
        self.assertTrue(payload["busy"])
        self.assertEqual(payload["message_key"], "bench.busy")
        self.assertEqual(payload["active"]["node"], NODE)
        server.BENCH_ACTIVE.clear()                                     # the run finished, slot released
        self.assertIsNone(server.bench_claim(NODE2, "std-v1"))

    def test_progress_and_status_shape(self):
        server.suite_start(NODE)
        st = server.suite_status(NODE)[1]
        self.assertTrue(st["ok"])
        self.assertEqual(st["progress"]["test"], "ttft_short")
        self.assertEqual(st["progress"]["index"], 1)
        self.assertEqual(st["progress"]["total"], 4)

    def test_miner_paused_before_the_first_test_and_resumed_after(self):
        """Gate OFF: the runner pauses through gate._act and resumes in `finally`. The pause must never
        outlive the run, so the resume is attempted even when the run itself fails."""
        MINER_CACHE[HOST] = {"running": True}
        code, payload = server.suite_start(NODE)
        self.assertEqual(code, 202)
        self.assertEqual(self.calls, [("pause", HOST), ("resume", HOST)])
        st = server.suite_status(NODE)[1]
        self.assertEqual(st["miner"], "paused")
        self.assertTrue(st["miner_resumed"])
        self.assertEqual({r["miner"] for r in server.store.suite_compare(None, HASH)}, {"paused"})

    def test_resume_is_attempted_even_when_the_run_fails(self):
        MINER_CACHE[HOST] = {"running": True}

        def broken(srv, in_flight, tests=None, timeout=None, progress=None, now=time.time, budget_s=300):
            raise RuntimeError("engine dropped the connection")
        server.suite.run_suite = broken
        code, _ = server.suite_start(NODE)
        self.assertEqual(code, 202)
        self.assertEqual(self.calls, [("pause", HOST), ("resume", HOST)])
        st = server.suite_status(NODE)[1]
        self.assertIn("RuntimeError", st["error"])            # the cause stays visible in the payload
        self.assertTrue(any("suite run" in x for x in LOG_LINES))   # and the failure is logged, not swallowed

    def test_gate_on_does_not_act_here_and_reports_what_it_waits_for(self):
        """With the gate enabled nothing is paused by the runner: acting outside the gate would make the gate
        own a miner it never paused. The runner waits for the gate's own pause and reports the state."""
        server.gate_cfg = lambda cfg=None: {"enabled": True, "resume_after_s": 60,
                                            "pause_flag": "/tmp/opencode/absent.flag"}
        MINER_CACHE[HOST] = {"running": True, "paused": True}
        server.suite_start(NODE)
        self.assertEqual(self.calls, [])                      # no pause action by the runner
        st = server.suite_status(NODE)[1]
        self.assertEqual(st["miner"], "paused")
        self.assertIn("paused by the gate", st["miner_note"])

    def test_gate_on_without_a_pause_within_the_window_continues_and_says_so(self):
        """A gate that does not pause inside the wait window is reported, not forced. wait_s=0 is what a test
        passes to reach the deadline branch without sleeping; production uses SUITE_MINER_WAIT_S."""
        server.gate_cfg = lambda cfg=None: {"enabled": True, "resume_after_s": 60,
                                            "pause_flag": "/tmp/opencode/absent.flag"}
        MINER_CACHE[HOST] = {"running": True, "paused": False}
        state, acted, note = server.suite_miner_prepare(HOST, wait_s=0)
        self.assertEqual((state, acted), ("running", False))
        self.assertIn("within the wait window", note)
        self.assertEqual(self.calls, [])

    def test_failed_pause_is_recorded_and_the_suite_still_runs(self):
        self.ok = False
        MINER_CACHE[HOST] = {"running": True}
        server.suite_start(NODE)
        st = server.suite_status(NODE)[1]
        self.assertEqual(st["miner"], "running")
        self.assertIn("pause failed", st["miner_note"])
        self.assertEqual(st["stored"]["written"], 6)          # measured anyway, with the cause stored
        self.assertEqual(self.calls, [("pause", HOST)])       # nothing resumed: the runner paused nothing
        self.assertNotIn("miner_resumed", st)

    def test_no_miner_configured_is_none(self):
        server.CFG["miners"] = {}
        server.suite_start(NODE)
        st = server.suite_status(NODE)[1]
        self.assertEqual(st["miner"], "none")
        self.assertIn("no miner config", st["miner_note"])

    def test_configured_miner_not_running_is_none_with_its_reason(self):
        # a polled, known "off" - not an empty cache (that is "unknown", see the test above)
        MINER_CACHE[HOST] = {"running": False, "paused": False}
        server.suite_start(NODE)
        st = server.suite_status(NODE)[1]
        self.assertEqual((st["miner"], st["miner_note"]), ("none", "miner configured but not running"))
        self.assertEqual(self.calls, [])                      # a stopped miner is not started by the runner

    def test_job_map_is_bounded_and_a_running_job_is_kept(self):
        """A map that holds states over time needs an upper bound or an eviction step."""
        for i in range(server.SUITE_MAX_JOBS + 5):
            server.SUITE_JOBS[f"j{i}"] = {"job": f"j{i}", "node": f"n{i}", "started": T0 + i, "running": i == 0}
        kept = server.suite_prune_jobs()
        self.assertLessEqual(kept, server.SUITE_MAX_JOBS)
        self.assertIn("j0", server.SUITE_JOBS)                # still running, so never dropped

    def test_compare_payload_only_todays_hash(self):
        # rows inside the 1h window: the route's window is relative to the real now, a T0 (2023) row is outside it
        recent = time.time() - 60
        server.store.record_suite(make_result(started=recent))
        server.store.record_suite(make_result(started=recent + 1, suite_hash="ffffffffffffffff"))
        code, payload = server.suite_compare_payload("1h")
        self.assertEqual(code, 200)
        self.assertEqual(payload["suite"], "std-v1")
        self.assertEqual(payload["suite_hash"], HASH)
        self.assertEqual({r["suite_hash"] for r in payload["rows"]}, {HASH})
        self.assertIn("projected_s", next(r for r in payload["rows"] if r["test"] == "pp32k")["extra"])

    def test_power_reason_when_no_sample_exists(self):
        """The live collect is the only fallback; with no sample and no live value the answer is a reason,
        never a number."""
        self.assertEqual(server.suite_power(NODE, {"test": "tg128", "t_start": T0, "t_end": T0 + 1}),
                         (None, "no_samples"))
        server.suite_live_power = lambda node_id: 55.0
        self.assertEqual(server.suite_power(NODE, {"test": "tg128", "t_start": T0, "t_end": T0 + 1}),
                         (55.0, "live_collect"))

    def test_extended_request_uses_the_definition_table_and_core_is_not_guessed(self):
        self.assertEqual(server.suite_test_names(True), ["ttft_short", "tg128", "tg128_d16k", "pp32k"])
        self.assertIsNone(server.suite_test_names(False))     # core is suite.py's own default
        server.suite = type("NoShape", (), {"TESTS": "not a definition table", "SUITE": "std-v1"})
        self.assertIsNone(server.suite_test_names(True))      # not guessed, so the run stays on core

    def test_status_of_an_unknown_node_answers_with_its_reason(self):
        code, payload = server.suite_status("vllm@192.0.2.99:1")
        self.assertEqual(code, 200)
        self.assertFalse(payload["running"])
        self.assertIsNone(payload["result"])

    def test_routes_share_the_existing_guards_and_refuse_a_disabled_benchmark(self):
        """Login and host checks are the shared guards in do_GET/do_POST; the suite routes add no own check.
        A disabled benchmark refuses a run instead of measuring anyway, and nothing is claimed for it."""
        src = open(os.path.join(REPO, "server.py"), encoding="utf-8").read()
        for route in ("/api/bench/suite/status", "/api/bench/suite/compare", "/api/bench/suite"):
            self.assertIn(f'p == "{route}"', src)
        saved = dict(server.CFG)
        server.CFG.update({"bench": {"enabled": False}})
        try:
            code, payload = server.suite_start(NODE)
            self.assertEqual(code, 403)
            self.assertEqual(payload["message_key"], "bench.disabled")
            self.assertEqual(server.BENCH_ACTIVE, {})        # nothing claimed, nothing measured
        finally:
            server.CFG.clear()
            server.CFG.update(saved)

    def test_missing_suite_py_does_not_break_the_request_path(self):
        """suite.py is loaded by path and may be absent; the routes answer with the reason instead of
        raising, the same rule as a missing bench.py."""
        saved = server.suite
        server.suite = None
        try:
            for code, payload in (server.suite_status("x"), server.suite_compare_payload("1h")):
                self.assertEqual(code, 503)
                self.assertFalse(payload["ok"])
            code, payload = server.suite_start(NODE)
            self.assertEqual(code, 503)
        finally:
            server.suite = saved


class UiKeysTests(unittest.TestCase):
    """Every key the suite block reads must exist in en AND de with the same placeholders. The parity test
    covers the whole dictionaries; this one checks that the keys the UI actually uses are among them."""

    KEYS = ["title", "note", "no_data", "no_node", "run", "run_title", "running", "progress", "confirm",
            "budget", "budget_title", "budget_min", "budget_mid", "budget_max", "col_node", "col_miner",
            "col_test", "col_median", "col_cv", "col_tokw", "col_status", "unstable", "thinking",
            "projected", "reason_ctx", "reason_busy", "reason_budget", "miner_paused", "miner_running",
            "miner_none", "power_none", "run_done", "failed", "status_ok", "status_skipped",
            "status_refused", "status_failed"]

    def test_suite_keys_exist_in_both_languages(self):
        en = json.load(open(os.path.join(REPO, "i18n", "en.json"), encoding="utf-8"))
        de = json.load(open(os.path.join(REPO, "i18n", "de.json"), encoding="utf-8"))
        src = open(os.path.join(REPO, "index.html"), encoding="utf-8").read()
        used = sorted({"suite." + k for k in self.KEYS if "suite." + k in src})
        self.assertTrue(used)
        missing = [k for k in used if k not in en or k not in de]
        self.assertFalse(missing, f"keys used by the UI but missing in a dictionary: {missing}")
        self.assertEqual(set(en) - set(de), set())

    def test_placeholders_match_in_both_languages(self):
        en = json.load(open(os.path.join(REPO, "i18n", "en.json"), encoding="utf-8"))
        de = json.load(open(os.path.join(REPO, "i18n", "de.json"), encoding="utf-8"))
        for k in sorted(self.KEYS):
            key = 'suite.' + k
            if key not in en or key not in de:
                continue
            a = sorted(PLACEHOLDER.findall(en[key]))
            b = sorted(PLACEHOLDER.findall(de[key]))
            self.assertEqual(a, b, key)


if __name__ == "__main__":
    unittest.main()
