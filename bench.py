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
COMPLETION_PATH = "/v1/chat/completions"


def profile_set(profile):
    """Prompts of one profile. An unknown name falls back to DEFAULT_PROFILE instead of becoming a
    new (uncomparable) condition."""
    return PROMPT_SETS.get(str(profile or DEFAULT_PROFILE)) or PROMPT_SETS[DEFAULT_PROFILE]


def norm_profile(profile):
    """The profile name as it is stored: the name of the set that was actually used, so a stored run
    never carries a profile name whose prompt set only exists as a fallback."""
    name = str(profile or DEFAULT_PROFILE)
    return name if name in PROMPT_SETS else DEFAULT_PROFILE


def prompt_hash(profile):
    """Hash of the fixed prompt set, stored with every run so runs are only compared when the set,
    max_tokens and temperature match. sha256 over the prompts joined with \\n, so the same set gives the
    same hash on every machine; first 16 hex digits, short enough to read in a CSV."""
    return hashlib.sha256("\n".join(profile_set(profile)).encode("utf-8")).hexdigest()[:16]


def new_run(node_id, profile, ts=None):
    """Shape of one run - identical to the bench_runs columns, so store.record_run writes it as is."""
    return {"ts": int(ts or time.time()), "node_id": node_id, "profile": str(profile or DEFAULT_PROFILE),
            "prompt_hash": prompt_hash(profile), "max_tokens": int(MAX_TOKENS),
            "temperature": float(TEMPERATURE),
            "ttft_s": None, "prefill_tok_s": None, "decode_tok_s": None, "tokens": 0, "wall_s": 0.0,
            "ok": False, "error": None}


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


def run_once(srv, prompt, profile=None, node_id=None, timeout=None, stream=True):
    """One benchmark run: fixed max_tokens, temperature 0, streamed so TTFT is measurable.
    Returns the run dict. ok=False only on a transport or parse error - an engine that answers with no
    content is not an error, it just has nothing to measure.

    With `stream` the answer is read as it arrives (server-streamed, as the stored values imply): the
    first content chunk is the TTFT. Without it the whole body arrives at once, so the first byte is the
    first token and the prefill/decode split stays None. `stream=True` is what the fixed conditions
    require for a comparable TTFT; the non-streamed path exists for engines that ignore stream."""
    run = new_run(node_id or srv.get("id"), profile)
    payload = {"messages": [{"role": "user", "content": prompt}],
               "max_tokens": int(MAX_TOKENS), "temperature": float(TEMPERATURE)}
    if stream:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    t0 = time.time()
    r, first = _post(srv, COMPLETION_PATH, payload, timeout)
    if r is None:
        run["error"] = first
        run["wall_s"] = time.time() - t0
        return run

    usage, pieces, ttft, streamed = None, 0, None, False
    try:
        for raw_line in r:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            if not line.startswith("data:"):
                # Non-streamed answer: the engine ignored stream, so the whole generation happened
                # before this byte. TTFT is the time to the first byte, no phase split possible.
                try:
                    obj = json.loads(line)
                except Exception:
                    run["error"] = "answer is not JSON"
                    run["wall_s"] = time.time() - t0
                    return run
                usage = obj.get("usage") or usage
                ttft = first - t0
                break
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            streamed = True
            usage = chunk.get("usage") or usage
            for ch in chunk.get("choices") or []:
                piece = (ch.get("delta") or {}).get("content") or ch.get("text") or ""
                if piece:
                    if ttft is None:
                        ttft = time.time() - t0
                    pieces += 1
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
    return run


def run_set(srv, profile, in_flight, max_runs=None, node_id=None):
    """Run the fixed prompt set against one engine, one prompt after the other (sequential).
    `in_flight` is a callable the caller supplies: before every run the engine must be idle, otherwise
    the run is refused with bench.engine_busy and nothing is stored. A loaded engine measures the load,
    not the engine, so a measured value from it is not comparable.

    Returns the set result: conditions, the runs, and message_key (bench.engine_busy / bench.error /
    bench.no_data). No storage, no miner action, no health state touched here.
    """
    cap = int(max_runs or MAX_ROWS)
    pr = norm_profile(profile)
    out = {"node_id": node_id or srv.get("id"), "profile": pr, "prompt_hash": prompt_hash(pr),
           "max_tokens": int(MAX_TOKENS), "temperature": float(TEMPERATURE),
           "runs": [], "message_key": None}
    for i, prompt in enumerate(profile_set(pr)[:cap]):
        busy = in_flight(srv) if callable(in_flight) else in_flight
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
        run = run_once(srv, prompt, profile=pr, node_id=out["node_id"])
        run["prompt_index"] = i
        out["runs"].append(run)
        if run["error"]:
            out["message_key"] = "bench.error"
    if not out["runs"]:
        out["message_key"] = "bench.no_data"
    return out
