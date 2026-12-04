"""Test harness: mock servers that imitate the documented answers of the third-party
engines (one engine per port). Counters rise on demand so rates can be asserted exactly.

Copied from the harness left by a previous developer (/tmp/opencode/cdp/mock_engines.py) and
extended with: exact `advance(n)` counter steps, an OpenAI-compatible gateway that lists zero
models (must not be detected as an engine), and one engine behind Bearer auth.

Test-only; nothing here is part of the dashboard.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Auth key the guarded mock accepts; wrong or missing key -> 401.
TEST_KEY = "testkey"


def prom(lines):
    """Minimal Prometheus exposition text (HELP/TYPE headers plus samples)."""
    return "\n".join(["# HELP x y", "# TYPE x counter"] + lines) + "\n"


class MockEngine:
    """One mock engine on a random free port.

    `counters` holds the mutable Prometheus counters; every `advance(n)` adds n to each of
    them, which makes the rate maths deterministic instead of time based. Endpoints are
    static dicts or callables (so they can read the current counter values).
    """

    def __init__(self, name, endpoints, counters=None, key=None):
        self.name = name
        self.endpoints = endpoints
        self.counters = dict(counters or {})
        # Key this mock accepts. None -> answers without auth; a key -> 401 unless it matches.
        self.key = key
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def advance(self, n):
        """Add n to every counter (tokens, requests, queue ...) so the next poll sees a delta.

        A seconds counter carries the engine speed as a numeric suffix (e.g. `gen_sec_3.0` = the
        engine decodes 3 tokens per compute second) and advances by `n / factor` compute-seconds,
        so tokens/seconds in the exposition always equals the speed - like a real engine running
        at a constant rate. That keeps the compute-rate maths of _prom_family (llama.cpp /
        TabbyAPI) exact. A name ending in `_rate` is a gauge that reports a rate directly
        (sglang's gen_throughput) and does not advance at all.
        """
        for k, v in self.counters.items():
            if k.endswith("_rate"):
                continue
            factor = 1.0
            tail = k.rsplit("_", 1)[-1]
            if tail.replace(".", "", 1).isdigit():
                factor = float(tail)
            self.counters[k] = v + n / factor
        return dict(self.counters)

    def set_counter(self, name, value):
        """Set one counter - used for the counter-reset case (a lower value = engine restarted)."""
        self.counters[name] = value
        return dict(self.counters)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def _handler(self):
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                p = self.path.split("?")[0]
                # Auth gate: a key-guarded engine answers only for its own key.
                if mock.key and self.headers.get("Authorization") != "Bearer " + mock.key:
                    self.send_response(401)
                    self.end_headers()
                    return
                f = mock.endpoints.get(p)
                if not f:
                    self.send_response(404)
                    self.end_headers()
                    return
                v = f(mock) if callable(f) else f
                body = (v if isinstance(v, str) else json.dumps(v)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain" if isinstance(v, str) else "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return H


# ------------------------------------------------------------------ engine definitions
def _c(mock, name):
    """Current value of a counter."""
    return mock.counters[name]


ENGINES = {
    "vllm": {
        "counters": {"prompt": 1000, "gen": 500, "requests": 12},
        "endpoints": {
            "/metrics": lambda m: prom([
                f'vllm:num_requests_running{{model_name="Qwen/Qwen3-8B"}} 2.0',
                f'vllm:num_requests_waiting{{model_name="Qwen/Qwen3-8B"}} 1.0',
                f'vllm:kv_cache_usage_perc{{model_name="Qwen/Qwen3-8B"}} 0.37',
                f'vllm:prompt_tokens_total{{model_name="Qwen/Qwen3-8B"}} {_c(m, "prompt")}',
                f'vllm:generation_tokens_total{{model_name="Qwen/Qwen3-8B"}} {_c(m, "gen")}',
                f'vllm:request_success_total{{finished_reason="stop",model_name="Qwen/Qwen3-8B"}} {_c(m, "requests")}',
                'vllm:prefix_cache_hits_total{model_name="Qwen/Qwen3-8B"} 300',
                'vllm:prefix_cache_queries_total{model_name="Qwen/Qwen3-8B"} 1000',
                'vllm:time_to_first_token_seconds_sum{model_name="Qwen/Qwen3-8B"} 3.2',
                'vllm:time_to_first_token_seconds_count{model_name="Qwen/Qwen3-8B"} 16',
            ]),
            "/v1/models": {"object": "list", "data": [
                {"id": "Qwen/Qwen3-8B", "object": "model", "owned_by": "vllm", "max_model_len": 32768}]},
            "/version": {"version": "0.11.0"},
        },
    },
    "sglang": {
        # `throughput` is a gauge that reports a rate directly; advance() leaves it untouched.
        "counters": {"prompt": 2000, "gen": 900, "throughput_rate": 187.5},
        "endpoints": {
            "/get_server_info": {"model_path": "meta-llama/Llama-3.1-8B-Instruct", "tp_size": 1,
                                 "context_length": 131072, "version": "0.5.3", "kv_cache_dtype": "auto"},
            "/metrics": lambda m: prom([
                'sglang:num_running_reqs{model_name="llama"} 3',
                'sglang:num_queue_reqs{model_name="llama"} 0',
                'sglang:token_usage{model_name="llama"} 0.52',
                f'sglang:gen_throughput{{model_name="llama"}} {_c(m, "throughput_rate")}',
                'sglang:cache_hit_rate{model_name="llama"} 0.61',
                f'sglang:prompt_tokens_total{{model_name="llama"}} {_c(m, "prompt")}',
                f'sglang:generation_tokens_total{{model_name="llama"}} {_c(m, "gen")}',
            ]),
            "/v1/models": {"object": "list", "data": [{"id": "llama"}]},
        },
    },
    "tgi": {
        # Counters are floats so a single advance(n) gives an exact per-second rate.
        "counters": {"gen_sum": 300.0, "input_sum": 800.0, "requests": 5},
        "endpoints": {
            "/info": {"model_id": "mistralai/Mistral-7B-Instruct-v0.3", "model_dtype": "torch.float16",
                      "max_total_tokens": 8192, "max_input_tokens": 4096,
                      "router": "text-generation-router", "version": "3.3.4"},
            "/metrics": lambda m: prom([
                "tgi_queue_size 0", "tgi_batch_current_size 1",
                f"tgi_request_success {m.counters['requests']}",
                f"tgi_request_generated_tokens_sum {_c(m, 'gen_sum')}", "tgi_request_generated_tokens_count 5",
                f"tgi_request_input_length_sum {_c(m, 'input_sum')}", "tgi_request_input_length_count 5",
                "tgi_request_mean_time_per_token_duration_sum 0.15",
                "tgi_request_mean_time_per_token_duration_count 5",
            ]),
        },
    },
    "ollama": {
        "counters": {},
        "endpoints": {
            "/api/version": {"version": "0.12.6"},
            "/api/tags": {"models": [{"name": "llama3.2:3b"}]},
            "/api/ps": {"models": [{"name": "llama3.2:3b", "model": "llama3.2:3b",
                                    "size": 3_400_000_000, "size_vram": 3_400_000_000,
                                    "context_length": 4096,
                                    "details": {"quantization_level": "Q4_K_M", "parameter_size": "3.2B"}}]},
        },
    },
    "lmstudio": {
        "counters": {},
        "endpoints": {
            "/api/v0/models": {"object": "list", "data": [
                {"id": "qwen3-8b", "type": "llm", "state": "loaded", "max_context_length": 32768,
                 "quantization": "Q4_K_M", "compatibility_type": "gguf"},
                {"id": "nomic-embed", "type": "embeddings", "state": "not-loaded",
                 "max_context_length": 2048, "compatibility_type": "gguf"}]},
        },
    },
    "koboldcpp": {
        "counters": {},
        "endpoints": {
            "/api/extra/version": {"result": "KoboldCpp", "version": "1.101"},
            "/api/v1/model": {"result": "koboldcpp/Mistral-Nemo-12B"},
            "/api/extra/true_max_context_length": {"value": 16384},
            "/api/extra/perf": {"last_process": 1.2, "last_eval": 4.0, "last_token_count": 120,
                                "total_gens": 33, "queue": 0, "idle": 0, "uptime": 3600},
        },
    },
    "tabbyapi": {
        # Key-guarded engine: wrong or missing key -> 401, the right key -> data.
        "key": TEST_KEY,
        # Float counters keep the compute rates (tokens per compute second) exact.
        # Factor prefixes: compute time grows like a real engine at 240 prefill tok/s and 60 decode
        # tok/s, so the compute rates of _prom_family are exact.
        "counters": {"prompt": 500.0, "gen": 200.0, "prompt_sec_240.0": 1.0, "gen_sec_60.0": 2.0,
                     "cached": 100.0, "requests": 7},
        "endpoints": {
            "/.well-known/serviceinfo": {"software": {"name": "TabbyAPI", "backend": "exllamav3"}},
            "/v1/model": {"id": "Qwen3-32B-exl3", "parameters": {"max_seq_len": 32768, "cache_mode": "Q8"}},
            "/metrics": lambda m: prom([
                f"tabbyapi:prompt_tokens_total {_c(m, 'prompt')}",
                f"tabbyapi:prompt_seconds_total {_c(m, 'prompt_sec_240.0')}",
                f"tabbyapi:tokens_predicted_total {_c(m, 'gen')}",
                f"tabbyapi:tokens_predicted_seconds_total {_c(m, 'gen_sec_60.0')}",
                f"tabbyapi:prompt_tokens_cached_total {_c(m, 'cached')}",
                "tabbyapi:requests_processing 1",
                f"tabbyapi:requests_total {m.counters['requests']}",
            ]),
        },
    },
    # llama.cpp (llama-server): shares the counter scheme with TabbyAPI, prefix llamacpp:
    "llamacpp": {
        # Factor prefixes: the compute-time counters grow like a real engine at 4.0 prefill tok/s and
        # 3.0 decode tok/s, so the compute rates of _prom_family are exact.
        "counters": {"prompt": 400.0, "gen": 150.0, "prompt_sec_4.0": 0.5, "gen_sec_3.0": 1.5,
                     "cached": 60.0, "requests": 4},
        "endpoints": {
            "/props": {"model_alias": "/models/qwen3-8b.Q4_K_M.gguf",
                       "default_generation_settings": {"n_ctx": 8192}},
            "/slots": [{"is_processing": True}],
            "/metrics": lambda m: prom([
                f"llamacpp:prompt_tokens_total {_c(m, 'prompt')}",
                f"llamacpp:prompt_seconds_total {_c(m, 'prompt_sec_4.0')}",
                f"llamacpp:tokens_predicted_total {_c(m, 'gen')}",
                f"llamacpp:tokens_predicted_seconds_total {_c(m, 'gen_sec_3.0')}",
                f"llamacpp:prompt_tokens_cached_total {m.counters['cached']}",
                "llamacpp:requests_processing 1",
                f"llamacpp:requests_total {m.counters['requests']}",
                "llamacpp:spec_decode_num_draft_tokens_total 200",
                "llamacpp:spec_decode_num_accepted_tokens_total 144",
            ]),
        },
    },
    # Aphrodite is polled with the vLLM adapter, prefix aphrodite:
    "aphrodite": {
        "counters": {"prompt": 700, "gen": 300},
        "endpoints": {
            "/metrics": lambda m: prom([
                # A running instance (running > 0 keeps _finish busy, so the rate assertions hold);
                # plabel() takes the label of the first present metric, which carries the same model
                # name as the fall-through target generation_tokens_total below.
                'aphrodite:num_requests_running{model_name="Mixtral-8x7B"} 2.0',
                'aphrodite:num_requests_waiting{model_name="Mixtral-8x7B"} 1.0',
                'aphrodite:kv_cache_usage_perc{model_name="Mixtral-8x7B"} 0.25',
                f'aphrodite:prompt_tokens_total{{model_name="Mixtral-8x7B"}} {_c(m, "prompt")}',
                f'aphrodite:generation_tokens_total{{model_name="Mixtral-8x7B"}} {_c(m, "gen")}',
                'aphrodite:prefix_cache_hits_total{model_name="Mixtral-8x7B"} 10',
                'aphrodite:prefix_cache_queries_total{model_name="Mixtral-8x7B"} 50',
            ]),
            "/v1/models": {"object": "list", "data": [{"id": "Mixtral-8x7B", "max_model_len": 32768}]},
            "/version": {"version": "0.9.1"},
        },
    },
    "triton": {
        # Metrics come from a separate port (metrics_port), so this mock serves only /v2 and
        # the metrics mock is registered as triton_metrics.
        "counters": {"success": 40},
        "endpoints": {
            "/v2": {"name": "triton", "version": "2.61.0", "extensions": []},
        },
    },
    # The Triton metrics endpoint lives on port 8002 by default; the mock is bound to a random
    # port and the test passes it as srv["metrics_port"].
    "triton_metrics": {
        "counters": {"success": 40},
        "endpoints": {
            "/metrics": lambda m: prom([
                'nv_inference_pending_request_count{model="resnet"} 2.0',
                f'nv_inference_request_success{{model="resnet"}} {_c(m, "success")}',
                'nv_gpu_utilization{gpu_uuid="uuid-a"} 0.65',   # Triton: rate 0.0-1.0
                'nv_gpu_memory_used_bytes{gpu_uuid="uuid-a"} 12000000000',
                'nv_gpu_memory_total_bytes{gpu_uuid="uuid-a"} 24000000000',
                'nv_gpu_power_usage{gpu_uuid="uuid-a"} 180',
            ]),
        },
    },
    "openai": {
        "counters": {},
        "endpoints": {
            "/v1/models": {"object": "list", "data": [{"id": "gpt-oss-20b"}, {"id": "embed-small"}]},
        },
    },
    # OpenAI-compatible gateway: answers /v1/models with an EMPTY list -> must not be detected.
    "gateway": {
        "counters": {},
        "endpoints": {
            "/v1/models": {"object": "list", "data": []},
        },
    },
}


def build(names=None):
    """Create one mock per name -> {name: MockEngine}. Callers must stop them."""
    out = {}
    for name in (names or ENGINES):
        spec = ENGINES[name]
        out[name] = MockEngine(name, spec["endpoints"], spec.get("counters"), spec.get("key"))
    return out


def stop_all(mocks):
    for m in mocks.values():
        m.stop()
