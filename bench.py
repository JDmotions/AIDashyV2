#!/usr/bin/env python3
"""B1: sequential benchmark against one engine - fixed prompt set, fixed max_tokens, temperature 0.

Why the conditions are fixed (AUDIT-V2.md line 186, B1): a benchmark on a production engine takes
inference time away from live requests and can trigger miner-gate pauses. The numbers only mean
something when the conditions are the same for every run and across machines, so they are constants
in this file and not query parameters: the prompt set, `max_tokens` and `temperature` are fixed here,
runs are sequential, and the engine must be idle before each run. A run on a loaded engine measures
the load, not the engine, so it is refused (bench.engine_busy) instead of being stored as comparable.

One run = one prompt of the fixed set sent to one engine through the same request path the adapters
use (`urllib.request`, stdlib) - no new HTTP client, no third-party package. Streaming is requested
because TTFT cannot be measured from a non-streamed answer: there the whole wall time is the TTFT and
the phase split stays None (nothing is guessed).

Measured per run: TTFT, prefill tok/s, decode tok/s, total tokens, wall time, error. Token counts come
from the usage object the engine reports; without it, decode tokens are counted as streamed chunks (one
chunk per token for the engines we support) and prefill stays None, because no prompt token count exists.

Nothing here writes to storage, calls health.py or alerts.py, or touches a miner. server.py writes each
run to the bench tables in store.py; a benchmark is not telemetry, so samples/rollups stay untouched and
a health state cannot change because of a benchmark run. Miner-gate pauses caused by the load are only
reported as a warning in the response, never acted on. No sudo, no shell.

Threading: bench.py takes no lock of its own. One run at a time is server.py's global lock
(bench.busy); inside one call the set runs prompt by prompt, so the same engine is never measured twice
at once.
"""
import hashlib
import json
import math
import threading
import time
import urllib.error
import urllib.request

# Fixed conditions. Changing one of them changes what a run can be compared with.
MAX_TOKENS = 256
TEMPERATURE = 0.0
TIMEOUT = 60.0            # a run is a generation, not a metrics poll: longer than CFG.timeout_s
MAX_ROWS = 500            # rows per response, the same cap as /api/history (max_points)

# The fixed prompt set: short, neutral, comparable across machines and months. The first prompt is the
# prefill-dominated one, the rest measure decode. No user-typed prompt on the comparable path.
PROMPT_SETS = {
    "short": [
        "List the three most common reasons an LLM server reports a cache hit.",
    ],
    "long": [
        "Explain in one paragraph what a Prometheus histogram bucket is and why a percentile must be "
        "built from the bucket deltas of two polls instead of from the mean since start.",
        "List five differences between a rate counter and a gauge, one line each.",
        "Summarize the difference between prefill throughput and decode throughput in two sentences.",
    ],
}
DEFAULT_PROFILE = "long"
# Agentic mode: N concurrent requests on ONE engine - the load of N agents working at the same time. Its
# profile is agentic-x<N>, so its runs form their own series and never mix into the sequential best.
AGENTIC_N = (2, 4, 8)
AGENTIC_BASE = "long"


def agentic_n(profile):
    """N of an agentic profile name (agentic-x4 -> 4), None for any other profile or an N outside AGENTIC_N."""
    name = str(profile or "")
    if name.startswith("agentic-x") and name[9:].isdigit() and int(name[9:]) in AGENTIC_N:
        return int(name[9:])
    return None


def agentic_prompt(prompt, k, n):
    """The prompt of agent k: a fixed leading tag so N identical prompts do not collapse into one prefix-cache
    hit (that would measure the cache, not N agents). Deterministic, so the prompt hash stays comparable."""
    return f"Agent {k + 1} of {n}. " + prompt
COMPLETION_PATH = "/v1/chat/completions"


def profile_set(profile):
    """Prompts of one profile. An unknown name falls back to DEFAULT_PROFILE instead of becoming a
    new (uncomparable) condition."""
    if agentic_n(profile):
        return PROMPT_SETS[AGENTIC_BASE]
    return PROMPT_SETS.get(str(profile or DEFAULT_PROFILE)) or PROMPT_SETS[DEFAULT_PROFILE]


def norm_profile(profile):
    """The profile name as it is stored: the name of the set that was actually used, so a stored run
    never carries a profile name whose prompt set only exists as a fallback."""
    name = str(profile or DEFAULT_PROFILE)
    return name if name in PROMPT_SETS or agentic_n(name) else DEFAULT_PROFILE


# Measurement method, part of the stored conditions. 2: reasoning deltas (reasoning_content / reasoning) count as
# generated tokens. Method 1 started TTFT at the first *content* delta, so on an engine that streams its thinking
# separately TTFT held the whole thinking phase, prefill was far too low and decode (all completion tokens over the
# short answer window) far too high - a 5080 showed twice the decode of a 5090. Runs of method 1 are never compared
# with method 2: the hash differs.
METHOD = 2
REASONING_FIELDS = ("reasoning_content", "reasoning")


def prompt_hash(profile):
    """Hash of the fixed prompt set, stored with every run so runs are only compared when the set,
    max_tokens and temperature match. sha256 over the prompts joined with \\n, so the same set gives the
    same hash on every machine; first 16 hex digits, short enough to read in a CSV."""
    text = "\n".join(profile_set(profile))
    n = agentic_n(profile)
    if n:                       # the concurrency is part of the condition: x4 is never compared with x2
        text += f"\nconcurrency={n}"
    text += f"\nmethod={METHOD}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def new_run(node_id, profile, ts=None):
    """Shape of one run - identical to the bench_runs columns, so store.record_run writes it as is. The std-v1
    fields (prompt_tokens, completion_tokens, first_content_s, content) are additions on top: they stay None for a
    run that reports nothing, and the bench_runs columns are untouched by them."""
    return {"ts": int(ts or time.time()), "node_id": node_id, "profile": str(profile or DEFAULT_PROFILE),
            "prompt_hash": prompt_hash(profile), "max_tokens": int(MAX_TOKENS),
            "temperature": float(TEMPERATURE),
            "ttft_s": None, "prefill_tok_s": None, "decode_tok_s": None, "tokens": 0, "wall_s": 0.0,
            "ok": False, "error": None,
            "prompt_tokens": None, "completion_tokens": None, "first_content_s": None, "content": ""}


def _num(v):
    """A storable number (same rule as store._num): non-finite or non-numeric becomes None."""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def _post(srv, path, payload, timeout=None):
    """POST one JSON body and return (response, first_byte_time). The same stdlib urllib request path the
    adapters use, only with the body a completion endpoint needs - no second HTTP client. Returns
    (None, error_string) on any failure, so the caller can report the engine's own message."""
    req = urllib.request.Request(str(srv["url"]) + path, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Accept": "application/json", "Content-Type": "application/json"},
                                 method="POST")
    if srv.get("key"):
        req.add_header("Authorization", "Bearer " + str(srv["key"]))
    try:
        r = urllib.request.urlopen(req, timeout=float(timeout or TIMEOUT))
        return r, time.time()
    except urllib.error.HTTPError as ex:
        try:
            msg = ex.read(4096).decode("utf-8", "replace")[:200]
        except Exception:
            msg = ""
        return None, f"{ex.code} {ex.reason}" + (f": {msg}" if msg else "")
    except Exception as ex:
        return None, f"{type(ex).__name__}: {ex}"


def run_once(srv, prompt, profile=None, node_id=None, timeout=None, stream=True, extra=None,
            keep_content=False):
    """One benchmark run: fixed max_tokens, temperature 0, streamed so TTFT is measurable.
    Returns the run dict. ok=False only on a transport or parse error - an engine that answers with no
    content is not an error, it just has nothing to measure.

    With `stream` the answer is read as it arrives (server-streamed, as the stored values imply): the
    first generated chunk (content or reasoning, measurement method 2) is the TTFT. Without it the whole body arrives at once, so the first byte is the
    first token and the prefill/decode split stays None. `stream=True` is what the fixed conditions
    require for a comparable TTFT; the non-streamed path exists for engines that ignore stream.

    `extra` is merged into the request payload (the std-v1 conditions: thinking flag, ignore_eos,
    cache_prompt, response_format). A non-dict or an empty extra changes nothing, so every existing caller
    keeps the request it sent before. Beyond the stored columns the run dict also carries what suite.py needs:
    prompt_tokens and completion_tokens from usage, first_content_s (time to the first content delta, None when
    the engine never produced content), and content - the answer text, kept only when
    `keep_content` is set (the tool_json path), because a whole suite of answers is not something
    to hold in memory.

    The run's max_tokens is the value actually sent, so an extra that fixes a per-test length shows up in the
    run; temperature stays the constant unless extra overrides it."""
    run = new_run(node_id or srv.get("id"), profile)
    payload = {"messages": [{"role": "user", "content": prompt}],
               "max_tokens": int(MAX_TOKENS), "temperature": float(TEMPERATURE)}
    if isinstance(extra, dict):
        for key, value in extra.items():
            payload[key] = value
        if payload.get("max_tokens") is not None:
            try:
                run["max_tokens"] = int(payload["max_tokens"])
            except (TypeError, ValueError):
                pass
        if payload.get("temperature") is not None:
            try:
                run["temperature"] = float(payload["temperature"])
            except (TypeError, ValueError):
                pass
    if stream:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    t0 = time.time()
    r, first = _post(srv, COMPLETION_PATH, payload, timeout)
    if r is None:
        run["error"] = first
        run["wall_s"] = time.time() - t0
        return run

    usage, pieces, ttft, streamed, reasoning = None, 0, None, False, 0
    content_s, answer = None, []
    try:
        for raw_line in r:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            if not line.startswith("data:"):
                # SSE comment lines (`: keep-alive`) are part of a streamed answer and carry no data;
                # some engines (llama.cpp) send them while prefilling. They are skipped, not parsed.
                if line.startswith(":"):
                    continue
                # Non-streamed answer: the engine ignored stream, so the whole generation happened
                # before this byte. TTFT is the time to the first byte, no phase split possible.
                try:
                    obj = json.loads(line)
                except Exception:
                    run["error"] = "answer is not JSON"
                    run["wall_s"] = time.time() - t0
                    return run
                usage = obj.get("usage") or usage
                # The non-streamed path has one phase: the whole generation happened before this byte, so the
                # first content delta is as late as the first token. Recording it keeps the field meaningful here.
                body = (obj.get("choices") or [{}])[0]
                piece = (body.get("delta") or {}).get("content") or body.get("message", {}).get("content") \
                    or body.get("text") or ""
                if piece:
                    content_s = first - t0
                    answer.append(piece)
                ttft = first - t0
                break
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            if isinstance(chunk, dict) and chunk.get("error"):
                # An error object inside the stream (some engines refuse a too long prompt this way after the
                # 200 OK) is the engine's own refusal: a failed run with its words, never a run with no data.
                err = chunk["error"]
                run["error"] = str(err.get("message") if isinstance(err, dict) else err)[:200]
                run["wall_s"] = time.time() - t0
                return run
            streamed = True
            usage = chunk.get("usage") or usage
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                piece = delta.get("content") or ch.get("text") or ""
                thought = next((delta[f] for f in REASONING_FIELDS if delta.get(f)), "")
                if piece:
                    # Time to the first content delta, separately from TTFT: on a thinking engine the first token of
                    # either kind ends the prefill, so TTFT and first_content_s are different numbers by design.
                    if content_s is None:
                        content_s = time.time() - t0
                    if keep_content:
                        answer.append(piece)
                if piece or thought:
                    # The first generated token of either kind ends the prefill: thinking is decode work too,
                    # and completion_tokens counts it. Only content would put the thinking phase into TTFT.
                    if ttft is None:
                        ttft = time.time() - t0
                    pieces += 1
                    if thought:
                        reasoning += 1
    except Exception as ex:
        run["error"] = f"{type(ex).__name__}: {ex}"
        run["wall_s"] = time.time() - t0
        return run
    finally:
        try:
            r.close()
        except Exception:
            pass

    wall = time.time() - t0
    if ttft is None:
        ttft = first - t0 if first else wall
    run["ok"] = True
    out = (usage or {}).get("completion_tokens")
    if out is None:
        out = pieces                        # streamed chunks as the approximation, documented above
    prompt_tokens = _num((usage or {}).get("prompt_tokens"))
    run["tokens"] = int((usage or {}).get("total_tokens") if (usage or {}).get("total_tokens") is not None
                        else (prompt_tokens or 0) + (out or 0))
    if prompt_tokens and ttft:
        run["prefill_tok_s"] = prompt_tokens / ttft
    # The split needs a decode window: with stream the decode time is wall - ttft; without stream the
    # whole wall time is TTFT, so there is no decode window and the value stays None.
    if out and streamed and wall > ttft:
        run["decode_tok_s"] = out / (wall - ttft)
    run["ttft_s"] = ttft
    run["wall_s"] = wall
    # The new fields are filled from usage when the engine reports it, otherwise from what was streamed.
    # An engine that produced no content at all leaves first_content_s None - nothing is guessed here.
    run["prompt_tokens"] = int(prompt_tokens) if prompt_tokens is not None else None
    run["completion_tokens"] = int(out) if out is not None else None
    run["first_content_s"] = content_s
    run["content"] = "".join(answer)[:4000]
    run["reasoning_chunks"] = reasoning     # >0: the engine thought; in the response (not stored in bench_runs)
    return run


def run_set(srv, profile, in_flight, max_runs=None, node_id=None, timeout=None):
    """Run the fixed prompt set against one engine, one prompt after the other (sequential).
    `in_flight` is a callable the caller supplies: before every run the engine must be idle, otherwise
    the run is refused with bench.engine_busy and nothing is stored. A loaded engine measures the load,
    not the engine, so a measured value from it is not comparable.

    Returns the set result: conditions, the runs, and message_key (bench.engine_busy / bench.error /
    bench.no_data). No storage, no miner action, no health state touched here.
    """
    cap = int(max_runs or MAX_ROWS)
    pr = norm_profile(profile)
    if agentic_n(pr):
        return run_agentic(srv, pr, in_flight, max_runs=cap, node_id=node_id, timeout=timeout)
    out = {"node_id": node_id or srv.get("id"), "profile": pr, "prompt_hash": prompt_hash(pr),
           "max_tokens": int(MAX_TOKENS), "temperature": float(TEMPERATURE),
           "runs": [], "message_key": None}
    for i, prompt in enumerate(profile_set(pr)[:cap]):
        # exclude_self is passed only when the caller knows its own request is counted by the source. Here
        # the check runs inside the benchmark request, so it applies to a source that counts itself
        # (srv["counts_self"], set by bench_in_flight on our engine's activity path or injected by a test).
        # An adapter poll does not count the caller, so nothing is subtracted there and a value of 1 stays a
        # competing load. A stub without this flag is refused as not idle instead of guessed.
        busy = in_flight(srv, exclude_self=bool(srv.get("counts_self"))) if callable(in_flight) else in_flight
        if busy is None:
            # Nothing reported the engine's state. That is not "idle": a value measured on an engine
            # whose load cannot be confirmed is not comparable, so the run is refused with bench.not_idle.
            refused = new_run(out["node_id"], pr)
            refused.update({"error": "bench.not_idle", "refused": True, "in_flight": None,
                            "prompt_index": i})
            out["runs"].append(refused)
            out["message_key"] = "bench.not_idle"
            return out
        busy = int(busy or 0)
        if busy > 0:
            refused = new_run(out["node_id"], pr)
            refused.update({"error": "bench.engine_busy", "refused": True, "in_flight": busy,
                            "prompt_index": i})
            out["runs"].append(refused)
            out["message_key"] = "bench.engine_busy"
            return out
        run = run_once(srv, prompt, profile=pr, node_id=out["node_id"], timeout=timeout)
        run["prompt_index"] = i
        out["runs"].append(run)
        if run["error"]:
            out["message_key"] = "bench.error"
    if not out["runs"]:
        out["message_key"] = "bench.no_data"
    return out


def _idle_refusal(srv, in_flight, node_id, pr, i):
    """The same idle rule as run_set: None from the source is not idle, > 0 is a competing load. Returns a
    refused run (with its message key) or None when the engine is idle."""
    busy = in_flight(srv, exclude_self=bool(srv.get("counts_self"))) if callable(in_flight) else in_flight
    key = "bench.not_idle" if busy is None else ("bench.engine_busy" if int(busy or 0) > 0 else None)
    if not key:
        return None
    refused = new_run(node_id, pr)
    refused.update({"error": key, "refused": True, "in_flight": busy, "prompt_index": i})
    return refused


def run_agentic(srv, profile, in_flight, max_runs=None, node_id=None, timeout=None):
    """Agentic mode: per prompt of the base set one round of N concurrent requests on the one engine.
    The engine must be idle before every round (our own round is finished by then, so nothing of ours is
    in flight). Every request is stored as its own run - TTFT and decode tok/s per stream, which is what an
    agent sees under load. The aggregate throughput of a round (all tokens / round wall time) is returned in
    `rounds`; it is not a bench_runs column, so it is not stored - reported, not invented as a per-run value.
    Threads only (stdlib); no storage, no miner action here."""
    pr = norm_profile(profile)
    n = agentic_n(pr)
    node = node_id or srv.get("id")
    out = {"node_id": node, "profile": pr, "prompt_hash": prompt_hash(pr), "max_tokens": int(MAX_TOKENS),
           "temperature": float(TEMPERATURE), "concurrency": n, "runs": [], "rounds": [], "message_key": None}
    cap = int(max_runs or MAX_ROWS)
    for i, prompt in enumerate(profile_set(pr)):
        if len(out["runs"]) + n > cap:
            break
        refused = _idle_refusal(srv, in_flight, node, pr, i)
        if refused:
            out["runs"].append(refused)
            out["message_key"] = refused["error"]
            return out
        results = [None] * n

        def agent(k):
            try:
                results[k] = run_once(srv, agentic_prompt(prompt, k, n), profile=pr, node_id=node,
                                      timeout=timeout)
            except Exception as ex:      # one failing agent must not lose the others' results
                r = new_run(node, pr)
                r["error"] = f"{type(ex).__name__}: {ex}"
                results[k] = r
        t0 = time.time()
        threads = [threading.Thread(target=agent, args=(k,), daemon=True) for k in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall = time.time() - t0
        for k, run in enumerate(results):
            run["prompt_index"] = i
            run["agent"] = k
            out["runs"].append(run)
            if run.get("error"):
                out["message_key"] = "bench.error"
        toks = sum(int(r.get("tokens") or 0) for r in results if r.get("ok"))
        out["rounds"].append({"prompt_index": i, "wall_s": round(wall, 3), "tokens": toks,
                              "ok": sum(1 for r in results if r.get("ok")),
                              "aggregate_tok_s": round(toks / wall, 2) if wall > 0 and toks else None})
    if not out["runs"]:
        out["message_key"] = "bench.no_data"
    return out
