#!/usr/bin/env python3
"""std-v1: the standardised benchmark suite - fixed conditions plus a test matrix.

Why (handoff std-v1.md): one profile ("long") under changing conditions is not comparable across machines.
Thinking on or off per engine, prompt-cache hits, a miner on the same GPU, and a free output length
(speculative decoding changes it) all move the numbers. std-v1 fixes them: thinking off (except `think`),
temperature 0, ignore_eos with a fixed max_tokens per test so every engine generates the same number of tokens,
the prompt cache defeated (cache_prompt false plus a unique nonce prefix per request), one discarded warm-up run
per test, then RUNS = 5 measured runs. Measurement method 2 is bench.METHOD: reasoning deltas count as generated
tokens.

Per test the result is median, p95 (nearest rank, same definition as store.percentile) and the coefficient of
variation cv = stdev/mean; stable when cv <= 0.10. A single run's value is the metric named in TESTS: prefill is
prompt_tokens / ttft, decode is completion_tokens / (wall - ttft), latency tests are wall time or ttft, concurrency
is the aggregate throughput of the round (sum tokens / round wall).

The synthetic prompts are deterministic (the same text on every machine). Every request gets a unique nonce
prefix so the prompt cache cannot answer it; `cache_reuse` uses one nonce per pair (cold first request, cached
second request), because the cache is what it measures. A test whose prompt does not fit the engine context is `skipped` with reason "ctx", never an
error that stops the suite - the context limit is an engine condition, not something the suite can fix.

Nothing here writes to storage, imports server.py, calls health/alerts or touches a miner; S2 stores the result and
decides what to do about the miner. `in_flight(srv)` is the existing idle-check seam (the same contract as
bench.run_set): before each test the engine must be idle, otherwise that test is `refused` with reason "busy" and
the suite continues with the next one - a refusal on one test does not lose the rest of the matrix.

Tests use no network: bench._post is replaced by a fake SSE stream and bench.time by a controlled clock, as in
tests/test_bench_method.py. Python stdlib only.

Time budget (handoff "Time budget", added 2026-11-29 after the user's limit of ideal 5 min / max 30 min per suite):
the tests run cheapest first, and before each test its duration is projected from what was already measured - the
prefill rate from pp4k or pp512, the decode rate from tg128. When elapsed + projected exceeds the budget the test is
skipped with reason "budget" and its projected time in extra.projected_s. A test is never cut off half way, and a
projection is only ever reported as a projection: it is not stored as a result. The deep-context tests use 3
measured runs instead of 5 because they are the expensive ones.
"""
import hashlib
import json
import math
import random
import statistics
import threading
import time

try:
    import bench
except ImportError:
    # server.py runs with `python3 -I` and loads this file by path: the repo directory is not on sys.path then, so
    # `import bench` fails in production while it works in the tests. server.py sets suite.bench to its own
    # instance right after loading (one seam), so a failed import here is not an error.
    bench = None

SUITE = "std-v1"
RUNS = 5                    # measured runs per test; the warm-up run is not counted
DEEP_RUNS = 3               # deep-context tests: 3 measured runs instead of 5 (handoff Time budget)
WARMUP = 1                  # one discarded run per test, so the first request does not decide the result
STABLE_CV = 0.10            # cv <= 0.10 -> stable

# Time budget per suite: default 300 s (the user's ideal of 5 min), allowed 60..1800 (max 30 min).
BUDGET_DEFAULT = 300
BUDGET_MIN = 60
BUDGET_MAX = 1800

# Execution order, cheapest first, so a short budget still delivers the cheap tests. A test whose duration cannot
# be projected (no prefill/decode rate measured yet) is not skipped by guess: it runs while budget is left. Once
# the elapsed time reaches the budget nothing more starts - those tests are skipped with reason "budget".
EXEC_ORDER = ["ttft_short", "tg128", "tool_json", "conc1", "conc4", "pp512", "pp4k", "cache_reuse", "think",
              "tg128_d16k", "pp32k", "tg128_d64k"]

# Neutral sentence pool for the synthetic prompts: fixed text, no machine-dependent wording, so the prompt is the
# same on every machine and the stored prompt_tokens can be compared. Length comes from a fixed sentence count.
SENTENCES = [
    "The sensor reports its value once per second.",
    "Each sample carries a timestamp and a source identifier.",
    "A counter only increases while a gauge can go down.",
    "The bucket of a histogram holds the observations of one interval.",
    "A percentile must be built from the samples, not from a mean.",
    "The cache stores a prefix until the server evicts it.",
    "Prefill work happens before the first token is produced.",
    "Decode work happens for every token after the first one.",
    "A worker thread writes its result into a shared list.",
    "The lock protects one process and not another instance.",
    "A row is written when the transaction is committed.",
    "An ignored insert does not deduplicate without a unique index.",
    "The threshold has to be larger than the window it checks.",
    "A baseline state at startup does not trigger an action.",
    "The log line records the package and the endpoint that ran it.",
    "A summary sentence is not the same as the list behind it.",
    "The answer from a service is checked before it is reported.",
    "A stale process can serve answers from code that no longer exists.",
    "The test writes its values into a temporary directory.",
    "A production configuration is never used by a test run.",
]
# Fixed sentence counts per synthetic size, chosen so the text lands near the nominal token size. The real size is
# usage.prompt_tokens, stored per test; a projection uses that measured size when it exists, otherwise this estimate.
# The count is fixed on purpose: the same text on every machine, so a projection built from it is reproducible.
SYN_SENTENCES = {512: 34, 4096: 272, 16384: 1088, 32768: 2176, 65536: 4352}

SHORT_PROMPT = "List the three most common reasons an LLM server reports a cache hit."
QUESTION = "\nAnswer with one word: yes or no."
THINK_QUESTION = ("A train travels 60 km in 40 minutes and then 40 km in 30 minutes. "
                  "What is the average speed over the whole trip? Show the steps briefly.")
# tool_json asks for exactly these keys; `valid` is true when the answer parses AND carries all of them.
JSON_KEYS = ["test", "value", "unit"]
JSON_PROMPT = ("Reply with exactly one JSON object that has the keys test, value and unit, "
               "no text around it.")

# Test definitions: kind, prompt (or size key), max_tokens, metric, set. `prompt` is a string or an int size of
# the synthetic pool; `metric` names how one run produces its value. The table is hashed by suite_hash, so a
# changed condition changes the hash and old rows are never compared with new ones.
TESTS = [
    {"test": "pp512", "kind": "prefill", "prompt": 512, "max_tokens": 1,
     "metric": "prefill_tok_s", "unit": "tok/s", "better": "higher", "set": "core"},
    {"test": "pp4k", "kind": "prefill", "prompt": 4096, "max_tokens": 1,
     "metric": "prefill_tok_s", "unit": "tok/s", "better": "higher", "set": "core"},
    {"test": "pp32k", "kind": "prefill", "prompt": 32768, "max_tokens": 1,
     "metric": "prefill_tok_s", "unit": "tok/s", "better": "higher", "set": "extended", "deep": True},
    {"test": "tg128", "kind": "decode", "prompt": SHORT_PROMPT, "max_tokens": 128,
     "metric": "decode_tok_s", "unit": "tok/s", "better": "higher", "set": "core"},
    {"test": "tg128_d16k", "kind": "decode", "prompt": 16384, "max_tokens": 128,
     "metric": "decode_tok_s", "unit": "tok/s", "better": "higher", "set": "core", "deep": True},
    {"test": "tg128_d64k", "kind": "decode", "prompt": 65536, "max_tokens": 128,
     "metric": "decode_tok_s", "unit": "tok/s", "better": "higher", "set": "extended", "deep": True},
    {"test": "ttft_short", "kind": "latency", "prompt": SHORT_PROMPT, "max_tokens": 16,
     "metric": "ttft_s", "unit": "s", "better": "lower", "set": "core"},
    {"test": "conc1", "kind": "concurrency", "prompt": SHORT_PROMPT, "max_tokens": 128,
     "metric": "aggregate_tok_s", "unit": "tok/s", "better": "higher", "set": "core", "concurrency": 1},
    {"test": "conc4", "kind": "concurrency", "prompt": SHORT_PROMPT, "max_tokens": 128,
     "metric": "aggregate_tok_s", "unit": "tok/s", "better": "higher", "set": "core", "concurrency": 4},
    {"test": "cache_reuse", "kind": "cache", "prompt": 4096, "max_tokens": 16,
     "metric": "cache_ratio", "unit": "ratio", "better": "lower", "set": "core", "no_nonce": True},
    {"test": "think", "kind": "think", "prompt": THINK_QUESTION, "max_tokens": 512,
     "metric": "decode_tok_s", "unit": "tok/s", "better": "higher", "set": "core"},
    {"test": "tool_json", "kind": "json", "prompt": JSON_PROMPT, "max_tokens": 128,
     "metric": "wall_s", "unit": "s", "better": "lower", "set": "core"},
]

CORE_TESTS = [t["test"] for t in TESTS if t["set"] == "core"]

# The fixed request conditions of every std-v1 request. Without these in the payload the suite is not standardised:
# thinking off (same work on every engine), ignore_eos (same number of generated tokens, speculative decoding cannot
# shorten the answer), prompt cache off (prefill measures prefill, not the cache), temperature 0.
CONDITIONS = {"temperature": 0.0, "ignore_eos": True, "cache_prompt": False,
              "chat_template_kwargs": {"enable_thinking": False}}
# Per-kind exceptions, each the point of its test: think measures thinking, cache_reuse measures the cache,
# tool_json asks for a JSON object.
KIND_CONDITIONS = {"think": {"chat_template_kwargs": {"enable_thinking": True}},
                   "cache": {"cache_prompt": True},
                   "json": {"response_format": {"type": "json_object"}}}


def request_conditions(defn):
    """The payload fields of one test: CONDITIONS, the per-kind exception, then the test's own extra."""
    out = json.loads(json.dumps(CONDITIONS))
    out.update(json.loads(json.dumps(KIND_CONDITIONS.get(defn["kind"], {}))))
    out.update(dict(defn.get("extra") or {}))
    return out


def suite_hash(tests=None):
    """sha256 over the test definitions plus bench.METHOD, first 16 hex digits. The conditions are part of the
    identity: a different matrix or a different measurement method gives a different hash, so stored results of
    two matrices are never compared with each other."""
    table = tests if tests is not None else TESTS
    lines = [f"{t['test']}|{t['kind']}|{_size_key(t['prompt'])}|{t['max_tokens']}|{t['metric']}|"
             f"{t['unit']}|{t['better']}|{t.get('concurrency', '')}|"
             f"{json.dumps(request_conditions(t), sort_keys=True)}" for t in table]
    text = "\n".join(lines) + f"\nmethod={bench.METHOD}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _size_key(prompt):
    """The prompt of a test as it enters the hash: the size key for a synthetic prompt, otherwise the text itself."""
    if isinstance(prompt, int):
        return f"synthetic:{prompt}"
    return str(prompt)


def synthetic_prompt(size):
    """Deterministic synthetic prompt of one size: fixed sentence count from the pool. The real token size is what
    the engine reports (usage.prompt_tokens), and that is what gets stored - this text only fixes the condition."""
    n = SYN_SENTENCES.get(int(size))
    if not n:
        return None
    lines = [SENTENCES[i % len(SENTENCES)] for i in range(n - 1)]
    return "\n".join(lines) + QUESTION


def nonce(rng=None):
    """Unique prefix per request (8 hex digits), so the prompt cache cannot answer a measured run. A caller may
    pass its own rng - tests do, to keep the stream reproducible."""
    src = rng if rng is not None else random.Random()
    return f"[run {src.randbytes(4).hex()}] "


MIN_STABLE_N = 3


def _stats(values):
    """median, p95 (nearest rank), cv = stdev/mean. A single value has no spread: cv stays None and stable is
    decided as True on it, because one measurement cannot be unstable. Nothing is filled with 0 here."""
    vals = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not vals:
        return None, None, None, None
    median = statistics.median(vals)
    # Nearest rank, the same definition as store._quantile: ceil(q * n) - 1 is the index of the p95 sample. The
    # interpolation of statistics.quantiles would give a value between two samples, which is not the project's rule.
    svals = sorted(vals)
    p95 = svals[min(len(svals) - 1, int(math.ceil(0.95 * len(svals))) - 1)]
    cv = None
    if len(vals) > 1:
        mean = sum(vals) / len(vals)
        if mean:
            cv = statistics.stdev(vals) / mean
    # Stability needs at least MIN_STABLE_N values: one survivor of five runs (four failed) is not a stable
    # result, it is no spread information at all - stable stays None then, never True.
    stable = None if (cv is None or len(vals) < MIN_STABLE_N) else cv <= STABLE_CV
    return median, p95, cv, stable


def _test_def(name):
    for t in TESTS:
        if t["test"] == name:
            return t
    return None


def _ordered_defs(names):
    """The requested definitions in the execution order of EXEC_ORDER (cheapest first). A name outside the matrix is
    dropped; a definition not in EXEC_ORDER keeps its position at the end, so an added test is never lost."""
    defs = [_test_def(str(n)) for n in names]
    defs = [d for d in defs if d]
    order = {name: i for i, name in enumerate(EXEC_ORDER)}
    return sorted(defs, key=lambda d: order.get(d["test"], len(order)))


def clamp_budget(budget_s):
    """The budget as it is used: default 300, allowed 60..1800. Anything outside the range or not a number falls
    back to the default instead of becoming an unusable limit."""
    try:
        v = int(budget_s)
    except (TypeError, ValueError):
        return BUDGET_DEFAULT
    return max(BUDGET_MIN, min(BUDGET_MAX, v))


def _runs_for(defn):
    """Measured runs of one test: DEEP_RUNS for the deep-context tests, RUNS for everything else."""
    if defn.get("deep"):
        return DEEP_RUNS
    return RUNS


def _prompt_size(defn, rates):
    """Prompt tokens a test will send. A size key is the nominal size; when the same test already measured its real
    prompt_tokens (a synthetic prompt can land off the nominal size), the measured value is used - nothing guessed."""
    prompt = defn["prompt"]
    if isinstance(prompt, int):
        return rates.get("prompt_tokens", {}).get(defn["test"]) or int(prompt)
    return rates.get("prompt_tokens", {}).get(defn["test"]) or len(str(prompt)) // 4


def _projected_s(defn, rates):
    """Expected duration of one test from what was already measured:

        projected = (warm-up + runs) x (prompt_tokens / prefill_rate + max_tokens / decode_rate)

    The prefill rate comes from pp4k or pp512, the decode rate from tg128. Concurrency rounds are sequential
    requests here, so one round is n times one request; cache_reuse is two requests per iteration. A rate that was
    not measured yet gives no projection - None, not an invented number."""
    prefill = rates.get("prefill", {}).get("pp4k") or rates.get("prefill", {}).get("pp512")
    decode = rates.get("decode", {}).get("tg128")
    if not prefill or not decode:
        return None
    tokens = _prompt_size(defn, rates)
    if defn["kind"] == "cache":
        requests = 2 * _runs_for(defn)                 # one pair = two requests, and no warm-up before the pairs
    else:
        # a concurrency round runs its N requests at the same time: one round ~ one request, not N of them
        requests = (WARMUP if not defn.get("no_nonce") else 0) + _runs_for(defn)
    per_request = tokens / float(prefill) + int(defn["max_tokens"]) / float(decode)
    return round(requests * per_request, 6)


def _record_rates(rates, defn, entry):
    """What a finished test contributes to the projection base: its prefill or decode rate, and its measured prompt
    size. Only a test that actually produced those numbers adds anything."""
    if entry["status"] != "ok":
        return
    extra = entry.get("extra") or {}
    kind = defn["kind"]
    if kind == "prefill" and entry.get("median"):
        rates.setdefault("prefill", {})[defn["test"]] = float(entry["median"])
    elif kind in ("decode", "think") and entry.get("median"):
        rates.setdefault("decode", {})[defn["test"]] = float(entry["median"])
    if extra.get("prompt_tokens"):
        rates.setdefault("prompt_tokens", {})[defn["test"]] = int(extra["prompt_tokens"])


def _extra(defn, runs, values):
    """The per-test extra block. Every field is the aggregate of the measured runs; a field with nothing behind it
    stays None instead of becoming a guess."""
    prompt_tokens = [r.get("prompt_tokens") for r in runs if r.get("prompt_tokens") is not None]
    exact = [bool(r.get("exact_len")) for r in runs]
    reasoning = sum(int(r.get("reasoning_chunks") or 0) for r in runs)
    first_content = [r.get("first_content_s") for r in runs if r.get("first_content_s") is not None]
    valid = [bool(r["valid"]) for r in runs if "valid" in r]      # only json runs carry it; others stay null
    per_request = [r.get("decode_tok_s") for r in runs if r.get("decode_tok_s") is not None]
    return {
        "prompt_tokens": int(sum(prompt_tokens) / len(prompt_tokens)) if prompt_tokens else None,
        # exact_len of a test: every measured run generated exactly max_tokens. A run without usage reports the
        # streamed-chunk approximation, so its exact_len is False rather than unknown-by-default.
        "exact_len": all(exact) if exact else None,
        "reasoning_chunks": reasoning,
        "first_content_s": statistics.median(first_content) if first_content else None,   # median, the per-test rule
        "valid": all(valid) if valid else None,
        "per_request_tok_s": (sum(per_request) / len(per_request)) if per_request else None,
        # Reported, not hidden: reasoning deltas arrived although enable_thinking was asked off - the engine
        # ignores the flag, so its numbers are not comparable with a thinking-off engine.
        "thinking_not_disabled": bool(request_conditions(defn).get("chat_template_kwargs", {}).get(
            "enable_thinking") is False and reasoning > 0),
        # Set by run_suite for a test skipped before it ran: the projection that caused the skip, so the UI can
        # show why the test did not fit the budget. None on every other test.
        "projected_s": None,
    }


def _run_test(srv, defn, in_flight, timeout, rng, node_id):
    """One test of the matrix: idle check, warm-up run, RUNS measured runs. Returns the entry for one test."""
    name = defn["test"]
    entry = {"test": name, "kind": defn["kind"], "unit": defn["unit"], "better": defn["better"],
            "status": "ok", "reason": None, "runs": _runs_for(defn), "n_failed": 0,
            "values": [], "median": None, "p95": None, "cv": None, "stable": None,
            "t_start": None, "t_end": None, "extra": _extra(defn, [], [])}
    busy = in_flight(srv, exclude_self=bool(srv.get("counts_self"))) if callable(in_flight) else in_flight
    if busy is None or int(busy or 0) > 0:
        # Same idle rule as bench.run_set: nothing reported is not idle. The suite continues with the next test.
        entry["status"] = "refused"
        entry["reason"] = "busy"
        return entry

    base_extra = request_conditions(defn)
    def one(prompt, measure, add_nonce=True):
        extra = dict(base_extra)
        extra["max_tokens"] = int(defn["max_tokens"])
        # The nonce is what defeats the cache. Callers that set their own (concurrency: one per agent, drawn before
        # the threads start; cache pairs: one per pair) pass add_nonce=False, so no prompt gets two prefixes and rng
        # is never used from several threads.
        if add_nonce and not defn.get("no_nonce") and prompt is not None:
            prompt = nonce(rng) + prompt
        run = bench.run_once(srv, prompt, profile=SUITE, node_id=node_id, timeout=timeout, extra=extra,
                             keep_content=(defn["kind"] == "json"))
        if measure:
            run["exact_len"] = bool(run.get("completion_tokens") == int(defn["max_tokens"]))
        if defn["kind"] == "json":
            run["valid"] = json_valid(run.get("content"))
        return run

    # The warm-up is discarded on purpose: the first request on an engine carries cold-cache and scheduling effects.
    # A cache test measures exactly that first-hit difference, so it gets no warm-up run before its pair.
    # A budget skip happens before any request, so a skipped test never sends one.
    if WARMUP > 0 and not defn.get("no_nonce"):
        for _ in range(WARMUP):
            one(_prompt_for(defn, rng), measure=False)

    if defn["kind"] == "cache":
        # cache_reuse is not RUNS independent runs - it is one pair: the same prefix twice, so the second answer
        # can be a cache hit. The value of a measured iteration is the ratio ttft(2nd)/ttft(1st). Both requests of
        # a pair carry no nonce (the whole test measures the cache) and no warm-up run before them. A pair is not
        # one run, so `runs` counts pairs while the extra block aggregates every request of those pairs.
        values = []
        all_runs = []
        for _ in range(_runs_for(defn)):
            # Each pair gets its own prefix (nonce), the same for both requests of the pair: the first request is
            # cold, the second can hit. Without it pairs 2..n would be hit/hit (ratio ~1) and only pair 1 measured.
            pair_prompt = nonce(rng) + _prompt_for(defn, rng)
            first = one(pair_prompt, measure=True, add_nonce=False)
            second = one(pair_prompt, measure=True, add_nonce=False)
            runs = [first, second]
            all_runs.extend(runs)
            entry["n_failed"] += sum(1 for r in runs if not r.get("ok"))
            if any(r.get("error") == "ctx" or _is_ctx(r) for r in runs):
                return _skip(entry, defn, runs)
            a, b = first.get("ttft_s"), second.get("ttft_s")
            if a and b is not None:
                values.append(b / a)
        return _finish(entry, defn, values, all_runs)

    if defn["kind"] == "concurrency":
        n = int(defn.get("concurrency") or 1)
        values = []
        runs = []
        for _ in range(_runs_for(defn)):
            base = _prompt_for(defn, rng)
            # Distinct nonces per request: N identical prompts would collapse into one cache hit. The N requests run
            # at the same time (threads) - sequential requests would measure conc1 N times, not N agents. A round is
            # measured as a whole: completion tokens of all N over the round's own wall time.
            prompts = [nonce(rng) + base for _ in range(n)]
            got = [None] * n

            def agent(k):
                got[k] = one(prompts[k], measure=True, add_nonce=False)
            t0 = bench.time.time()
            threads = [threading.Thread(target=agent, args=(k,), daemon=True) for k in range(n)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            round_wall = bench.time.time() - t0
            for k, r in enumerate(got):
                r = r or {"ok": False, "error": "no result"}
                r["agent"] = k
                runs.append(r)
            entry["n_failed"] += sum(1 for r in runs[-n:] if not r.get("ok"))
            if any(_is_ctx(r) for r in runs[-n:]):
                return _skip(entry, defn, runs)
            if any(not r.get("ok") for r in runs[-n:]):
                continue        # a round with a failed agent measured fewer than N agents: no value, n_failed says why
            toks = sum(int(r.get("completion_tokens") or 0) for r in runs[-n:])
            if round_wall > 0 and toks:
                values.append(toks / round_wall)
        return _finish(entry, defn, values, runs)

    values = []
    runs = []
    for _ in range(_runs_for(defn)):
        run = one(_prompt_for(defn, rng), measure=True)
        runs.append(run)
        if _is_ctx(run):
            # checked first: a context refusal comes back as a failed run, and counting it as a failure would turn
            # the documented "skipped, reason ctx" into "failed"
            return _skip(entry, defn, runs)
        if not run.get("ok"):
            entry["n_failed"] += 1
            continue
        value = _metric_value(defn, run)
        if value is not None:
            values.append(value)
    return _finish(entry, defn, values, runs)


def json_valid(text):
    """tool_json: the answer parses as one JSON object AND carries every key of JSON_KEYS. A fenced block
    (```json ... ```) is accepted, any other text around the object is not."""
    t = str(text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[4:] if t[:4].lower() == "json" else t
    try:
        obj = json.loads(t)
    except ValueError:
        return False
    return isinstance(obj, dict) and all(k in obj for k in JSON_KEYS)


def _prompt_for(defn, rng):
    """The prompt of a test for one request. A synthetic size that has no fixed sentence count cannot be built."""
    prompt = defn["prompt"]
    if isinstance(prompt, int):
        text = synthetic_prompt(prompt)
        return text
    return str(prompt)


def _is_ctx(run):
    """The engine refused the prompt because it does not fit its context. That is a skip with reason ctx, not an
    error that stops the suite."""
    err = str(run.get("error") or "")
    if err == "ctx":
        return True
    low = err.lower()
    if any(w in low for w in ("deadline", "timed out", "timeout", "canceled", "cancelled")):
        return False            # "context deadline exceeded" is a proxy timeout, not a prompt that does not fit
    for needle in ("context", "too long", "max_ctx", "maximum context", "exceeds"):
        if needle in low:
            return True
    return False


def _metric_value(defn, run):
    """The value one measured run contributes, per the metric named in the definition."""
    metric = defn["metric"]
    if metric == "cache_ratio":
        return None            # cache tests compute their ratio from the pair, not from a single run
    if not int(run.get("completion_tokens") or 0):
        # nothing was generated: a time measured on an empty answer is not a TTFT or a latency, it is no data
        return None
    v = run.get(metric)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _skip(entry, defn, runs):
    entry["status"] = "skipped"
    entry["reason"] = "ctx"
    entry["extra"] = _extra(defn, runs, [])
    return entry


def _budget_skip(defn, projected):
    """A test skipped before it ran because its projection did not fit the remaining budget. No request is sent,
    no value is invented: the entry carries only the projection that caused the skip."""
    entry = {"test": defn["test"], "kind": defn["kind"], "unit": defn["unit"], "better": defn["better"],
            "status": "skipped", "reason": "budget", "runs": _runs_for(defn), "n_failed": 0,
            "values": [], "median": None, "p95": None, "cv": None, "stable": None,
            "t_start": None, "t_end": None,
            "extra": {"prompt_tokens": None, "exact_len": None, "reasoning_chunks": 0,
                      "first_content_s": None, "valid": None, "per_request_tok_s": None,
                      "thinking_not_disabled": None, "projected_s": projected}}
    return entry


def _finish(entry, defn, values, runs):
    median, p95, cv, stable = _stats(values)
    entry["values"] = [round(float(v), 6) for v in values]
    entry["median"] = round(float(median), 6) if median is not None else None
    entry["p95"] = round(float(p95), 6) if p95 is not None else None
    entry["cv"] = round(float(cv), 6) if cv is not None else None
    entry["stable"] = stable
    entry["extra"] = _extra(defn, runs, values)
    if entry["status"] == "ok" and not values:
        # Nothing measurable came back. That is reported as no data, not as a value of 0.
        entry["status"] = "failed"
        # the engine's own words where a run failed (the seam: reason = "<error text>"), else no data
        errs = [str(r.get("error")) for r in runs if r.get("error")]
        entry["reason"] = errs[0][:200] if errs else "bench.no_data"
    return entry


def run_suite(srv, in_flight, tests=None, timeout=None, progress=None, now=time.time, rng=None, budget_s=None):
    """Run the std-v1 matrix against one engine.

    `in_flight(srv)` is the idle-check seam of bench.run_set (same contract, called with exclude_self). Before each
    test the engine must be idle; otherwise that test is refused with reason "busy" and the next test is attempted.
    `progress(dict)` is called after every test with {"test", "index", "total"} and may be None.

    `budget_s` is the time budget, clamped to 60..1800 (default 300). Tests run cheapest first; before each one its
    duration is projected from already measured rates, and a test whose projection does not fit the remaining budget
    is skipped with reason "budget" and extra.projected_s. A test is never cut off half way: the check runs before
    the test starts, so a started test always finishes.

    Returns the run_suite shape S2 stores - see the handoff. No storage, no server import, no miner control here."""
    # Default is the core set. The extended tests (pp32k, tg128_d64k) only run when asked for: on a slow engine one
    # of them alone exceeds a 30-minute budget.
    names = list(CORE_TESTS) if tests is None else [str(t) for t in tests]
    defs = _ordered_defs(names)
    budget = clamp_budget(BUDGET_DEFAULT if budget_s is None else budget_s)
    node_id = srv.get("id")
    rng = rng if rng is not None else random.Random()
    rates = {}                      # measured projection base: prefill/decode rates and prompt sizes per test
    started = float(now())
    out = {"suite": SUITE, "suite_hash": suite_hash(), "method": int(bench.METHOD),
           "node_id": node_id, "started": round(started, 6), "ended": None,
           "budget_s": int(budget), "elapsed_s": 0.0, "tests": []}
    total = len(defs)
    for i, defn in enumerate(defs):
        projected = _projected_s(defn, rates)
        if projected is None and float(now()) - started >= budget:
            projected = 0.0      # no projection possible, but the budget is already used up: nothing more starts
        if projected is not None and (float(now()) - started) + projected > budget:
            # The test does not fit what is left. It is skipped whole, never started and then cut off.
            entry = _budget_skip(defn, projected)
            entry["t_start"] = round(float(now()), 6)
            entry["t_end"] = round(float(now()), 6)
            out["tests"].append(entry)
            out["elapsed_s"] = round(float(now()) - started, 6)
            if callable(progress):
                progress({"test": entry["test"], "index": i + 1, "total": total})
            continue
        t_start = float(now())                       # before the first request: the power window starts here
        entry = _run_test(srv, defn, in_flight, timeout, rng, node_id)
        entry["t_start"] = round(t_start, 6)
        entry["t_end"] = round(float(now()), 6)
        _record_rates(rates, defn, entry)
        out["tests"].append(entry)
        out["elapsed_s"] = round(float(now()) - started, 6)
        if callable(progress):
            progress({"test": entry["test"], "index": i + 1, "total": total})
    out["ended"] = round(float(now()), 6)
    return out
