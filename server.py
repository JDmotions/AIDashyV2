#!/usr/bin/env python3
"""Cluster dashboard: aggregates the telemetry of Maya, Basalt and Strata.

Queries /metrics and /v1/status per node (Maya also /api/savings), normalizes
to a common schema and serves it at /api/all. The API keys stay here.
Stdlib only.
"""
import gzip
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Test run: --config <file> and/or --port <n>. Without --config the production config.json is used.
CLI_CONFIG = None
CLI_PORT = None
for i, arg in enumerate(sys.argv):
    if arg == "--config" and i + 1 < len(sys.argv):
        CLI_CONFIG = Path(sys.argv[i + 1])
    elif arg == "--port" and i + 1 < len(sys.argv):
        try:
            CLI_PORT = int(sys.argv[i + 1])
        except ValueError:
            raise SystemExit("--port needs a number")
CFG_PATH = CLI_CONFIG or (ROOT / "config.json")
if not CFG_PATH.exists():
    # New system: create the default config as a starting point (then adjust in the browser at /config)
    if CLI_CONFIG is None:
        CFG_PATH.write_text((ROOT / "config.default.json").read_text())
        CFG_PATH.chmod(0o600)
    print("config.json was missing - created from config.default.json", flush=True)
CFG = json.loads(CFG_PATH.read_text())

# Error log in the config folder (rotates at 1 MB). Test runs with --config do not write into the repo.
LOG_PATH = ROOT / "dashboard.log" if CLI_CONFIG is None else CFG_PATH.parent / "dashboard.log"
# History DB in the same folder, for the same reason. CD_HISTORY_DB is what store.py reads, so a second
# instance of store.py (health.py loads it by path) resolves to the same file instead of opening its own.
DB_PATH = Path(os.environ.get("CD_HISTORY_DB") or (CFG_PATH.parent / "history.db"))
os.environ["CD_HISTORY_DB"] = str(DB_PATH)
LOG_LOCK = threading.Lock()      # ThreadingHTTPServer: log_error runs from several threads at once
_LOG_FH = None                   # kept open, reopened after a rotation so writes never hit the renamed inode


def log_error(msg):
    """Append one line to the rotating error log. Never a secret or a full config payload.
    Size check, rotation and append happen under one lock; the handle is reopened after a rotation."""
    global _LOG_FH
    try:
        with LOG_LOCK:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 1_000_000:
                LOG_PATH.replace(LOG_PATH.with_name("dashboard.log.1"))
                if _LOG_FH:
                    _LOG_FH.close()
                _LOG_FH = None
            elif _LOG_FH and not LOG_PATH.exists():    # removed from outside (logrotate, rm): reopen
                _LOG_FH.close()
                _LOG_FH = None
            if _LOG_FH is None:
                _LOG_FH = open(LOG_PATH, "a")
            _LOG_FH.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}\n')
            _LOG_FH.flush()
    except Exception:
        pass


def host_key(value):
    """Host part of a Host or Origin value: drop the scheme, strip the port, strip IPv6 brackets, lowercase."""
    h = str(value or "").strip().lower()
    if "://" in h:                             # Origin comes as http://host:port
        h = h.split("://", 1)[1]
    if h.startswith("["):                      # bracketed IPv6 literal: [::1]:8095
        end = h.find("]")
        return h[1:end] if end > 0 else h
    # more than one colon without brackets = an IPv6 address, so anything after ":" is not a port
    return h if h.count(":") > 1 else h.split(":", 1)[0]


def local_host_names():
    """Names and addresses of this machine, computed once at import.
    getfqdn() is trusted only when it resolves to the configured bind address: the search domain it
    appends comes from the resolver (resolv.conf/DHCP), so a bare FQDN is a name an attacker can own."""
    names = {"localhost", "127.0.0.1", "::1"}
    host = str(socket.gethostname() or "").strip().lower()
    bind = str(CFG.get("host", "0.0.0.0")).strip().lower()
    if host:
        names.add(host)
    try:
        names.update(str(i).lower() for i in socket.gethostbyname_ex(host)[2])
    except Exception as ex:
        log_error(f"local_host_names: {type(ex).__name__}: {ex}")
    if bind not in ("", "0.0.0.0", "::"):      # a specific bind address is allowed as well
        names.add(bind)
        fqdn = str(socket.getfqdn() or "").strip().lower()
        if fqdn:                               # strict: only the FQDN that actually points at the bind address
            try:
                if bind in {str(i).lower() for i in socket.gethostbyname_ex(fqdn)[2]}:
                    names.add(fqdn)
            except Exception as ex:
                log_error(f"local_host_names fqdn: {type(ex).__name__}: {ex}")
    return names


LOCAL_NAMES = local_host_names()
LOCAL_REFRESH_S = 30
_LOCAL_AT = time.time()


def refresh_local_names():
    """Recompute this machine's names when a Host is not known, at most every LOCAL_REFRESH_S seconds.
    An interface that comes up after the start (seen live: Tailscale after a reboot, its 100.x address was then
    refused as 'host not allowed' until a restart) is accepted without one. Names are only added, never dropped,
    and only the resolver's own answer for this machine is used - a request cannot add a name. True when new."""
    global LOCAL_NAMES, _LOCAL_AT
    if time.time() - _LOCAL_AT < LOCAL_REFRESH_S:
        return False
    _LOCAL_AT = time.time()
    new = local_host_names() - LOCAL_NAMES
    if new:
        LOCAL_NAMES = LOCAL_NAMES | new
        log_error(f"local names: added {sorted(new)} (interface came up after the start)")
    return bool(new)
ALLOWED_EXACT = set()
ALLOWED_CIDRS = []


def cidr_network(value):
    """CIDR network from an allowed_hosts entry; bracketed IPv6 literals ([2001:db8::]/32) are accepted too."""
    s = str(value).strip().lower()
    if s.startswith("["):
        end = s.find("]")
        if end > 0:
            s = s[1:end] + s[end + 1:]
    try:
        return ipaddress.ip_network(s, strict=False)
    except ValueError:
        return None


def clean_allowed_hosts(values):
    """Normalize allowed_hosts (list of non-empty strings). CIDR networks stay networks,
    everything else must be a plain hostname or IP. Returns (clean list, error or None)."""
    if not isinstance(values, list):
        return None, "list expected"
    out = []
    for e in values:
        s = str(e).strip().lower()
        if not s:
            return None, "empty entry"
        if cidr_network(s) is not None:
            out.append(s)
            continue
        if re.fullmatch(r"[a-z0-9._-]+", host_key(s)):
            out.append(s)
        else:
            return None, f'not a hostname/IP or CIDR: "{e}"'
    return out, None


def compile_allowed_hosts(values=None):
    """Build the allow list: exact host strings plus CIDR networks. Recomputed when the config changes."""
    global ALLOWED_EXACT, ALLOWED_CIDRS
    exact, cidrs = set(), []
    for e in (values if values is not None else (CFG.get("allowed_hosts") or [])):
        s = str(e).strip().lower()
        if not s:
            continue
        net = cidr_network(s)
        if net is not None:
            cidrs.append(net)
            continue
        exact.add(host_key(s))
    ALLOWED_EXACT, ALLOWED_CIDRS = exact, cidrs
    return exact


ALLOWED_EXACT = compile_allowed_hosts()


def host_allowed(value):
    """True when the Host/Origin host is this machine, a local address, or an allowed_hosts entry."""
    h = host_key(value)
    if not h:
        return False
    if h in LOCAL_NAMES or h in ALLOWED_EXACT:
        return True
    if refresh_local_names() and h in LOCAL_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    for net in ALLOWED_CIDRS:
        if net.version == ip.version and ip in net:     # an IP inside a configured CIDR
            return True
    return False


CFG.pop("_comment", None)
CFG.pop("_kommentar", None)

# Adapters for third-party engines (llama.cpp, vLLM, SGLang, Ollama ...). Load explicitly by path:
# the service runs with `python3 -I`, so its own directory is not on the search path.
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("engines", ROOT / "engines.py")
engines = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(engines)

# H1/H2 (store.py) + H3/H4 (read-only exposure in /api/all): the storage seam, rule-based health
# states and transition alerts. Loaded by path like engines.py; absent modules just mean no data.
# store is registered in sys.modules, so health.py and engines.py reuse this instance (one connection,
# the _opts set by store.init()) instead of loading their own copy by path.
for _name in ("store", "health", "alerts", "insights"):
    try:
        _hspec = _ilu.spec_from_file_location(_name, ROOT / f"{_name}.py")
        globals()[_name] = _ilu.module_from_spec(_hspec)
        _hspec.loader.exec_module(globals()[_name])
        if _name == "store":
            sys.modules["store"] = globals()[_name]
    except Exception:
        globals()[_name] = None

# One resolution point for the history DB: DB_PATH (config folder or CD_HISTORY_DB) and the history
# options go into store.py at load time, not only when the sampler starts - with history disabled, or
# before the first sampler round, the read routes would otherwise use store.py's own default and options.
# Applied after CFG is known; history_cfg() is defined further down, so the block is read inline here.
if store is not None:
    try:
        _h = {k: v for k, v in (CFG.get("history") or {}).items()
              if k in ("max_points", "raw_retention_s", "retention_s", "check_writes", "p95_min_n")}
        store.init(DB_PATH, **{k: int(v) for k, v in _h.items()})
    except Exception as _ex:
        print(f"store.init: {type(_ex).__name__}: {_ex}", flush=True)

# B1 (bench.py): the benchmark core, loaded by path like the modules above, so a missing or broken
# bench.py cannot break the request path. bench.py writes nothing and calls nothing: server.py is the
# runner and the only writer of the bench tables.
try:
    _bspec = _ilu.spec_from_file_location("bench", ROOT / "bench.py")
    globals()["bench"] = _ilu.module_from_spec(_bspec)
    _bspec.loader.exec_module(globals()["bench"])
except Exception:
    globals()["bench"] = None

# S2 (suite.py): the std-v1 measurement, loaded by path exactly like bench.py and gate.py, so a missing or
# broken suite.py cannot break the request path. suite.py stores nothing and controls nothing: server.py is
# the runner and the only writer of the suite table. When it is missing the suite routes answer their reason
# instead of measuring.
try:
    _suespec = _ilu.spec_from_file_location("suite", ROOT / "suite.py")
    globals()["suite"] = _ilu.module_from_spec(_suespec)
    _suespec.loader.exec_module(globals()["suite"])
    # One bench instance only: suite.py's own `import bench` would load a second copy of bench.py (this file loads
    # bench.py by path, not through sys.modules). Two copies split the seam - a fake or a setting applied to one is
    # invisible to the other (that made the suite tests call the real network and hang).
    if globals().get("bench") is not None:
        globals()["suite"].bench = globals()["bench"]
except Exception:
    globals()["suite"] = None

# wallet.py: balance of the configured miner address and its fiat value, loaded by path like bench.py, so a
# missing or broken wallet.py cannot break the request path.
try:
    _wspec = _ilu.spec_from_file_location("wallet", ROOT / "wallet.py")
    globals()["wallet"] = _ilu.module_from_spec(_wspec)
    _wspec.loader.exec_module(globals()["wallet"])
except Exception:
    globals()["wallet"] = None

# modes.py: GPU mode switch per machine (e.g. pc-76: GLM crosscheck OR Qwen4). The commands come only from the
# config file (key "modes"); a request names a host and an option id. Missing or broken modes.py cannot break
# the request path - the feature is then simply absent.
try:
    _mspec = _ilu.spec_from_file_location("modes", ROOT / "modes.py")
    globals()["modes"] = _ilu.module_from_spec(_mspec)
    _mspec.loader.exec_module(globals()["modes"])
except Exception:
    globals()["modes"] = None

# gate.py: the miner gate inside the project. Local miners get SIGSTOP/SIGCONT without sudo (the miner runs as
# the dashboard user); ssh miners run their configured commands. A failed action is reported with its cause
# instead of claiming a pause. Missing or broken gate.py cannot break the request path.
try:
    _gspec = _ilu.spec_from_file_location("gate", ROOT / "gate.py")
    globals()["gate"] = _ilu.module_from_spec(_gspec)
    _gspec.loader.exec_module(globals()["gate"])
except Exception:
    globals()["gate"] = None
else:
    gate.REMOTE = lambda host, cfg, what: _miner_run(host, cfg, what)
    gate.STATE_FILE = str(Path(CFG_PATH).parent / "gate-state.json")


I18N_DIR = ROOT / "i18n"
_I18N = {}


def i18n_langs():
    out = []
    for f in sorted(I18N_DIR.glob("*.json")):
        try:
            out.append({"code": f.stem, "name": json.loads(f.read_text()).get("_meta.name", f.stem)})
        except Exception:
            pass
    return out


def T(lang, key, **p):
    """Text in language lang (fallback English, then the key)."""
    for code in (lang, "en"):
        if code not in _I18N:
            try:
                _I18N[code] = json.loads((I18N_DIR / f"{code}.json").read_text())
            except Exception:
                _I18N[code] = {}
        if key in _I18N[code]:
            s = _I18N[code][key]
            for k, v in p.items():
                s = s.replace("{" + k + "}", str(v))
            return s
    return key


def M(key, **p):
    """Message as (key, params) - translated into the client's language only when responding."""
    return (key, p)


def all_keys():
    keys = list(CFG.get("keys") or [])
    for f in CFG.get("key_files") or []:
        try:
            k = json.loads(Path(f).read_text()).get("api_key")
            if k and k not in keys:
                keys.append(k)
        except Exception:
            pass
    return keys


def http_json(url, key=None, timeout=None):
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=timeout or CFG.get("timeout_s", 4)) as r:
        return json.loads(r.read())


def get(node, path):
    return http_json(node["url"] + path, node.get("key"))


def parse_ports(spec):
    """"8080-8099,1234" -> [8080, ..., 8099, 1234]; empty -> []."""
    out = []
    for part in str(spec or "").replace(" ", "").split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        a, b = int(a), int(b or a)
        if not (0 < a <= b <= 65535):
            raise ValueError(part)
        out += list(range(a, b + 1))
    return out


def enabled_engines(cfg=None):
    """Config step "Other engines": enabled third-party engines -> {service: ports}."""
    e = (cfg or CFG).get("engines") or {}
    return {k: v.get("ports", "") for k, v in e.items() if isinstance(v, dict) and v.get("enabled")}


def scan_ports(cfg=None):
    """Port range of our own engines plus the ports of enabled third-party engines."""
    cfg = cfg or CFG
    ports = parse_ports(cfg.get("scan_ports", "8080-8099"))
    for spec in enabled_engines(cfg).values():
        ports += parse_ports(spec)
    return sorted(set(ports))


def port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def private_host(host):
    """LAN/Tailscale targets only: API keys are sent there (like the v28 proxy: RFC1918)."""
    import ipaddress
    try:
        ips = {ai[4][0] for ai in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    return bool(ips) and all(ipaddress.ip_address(i).is_private or ipaddress.ip_address(i) in cgnat for i in ips)


NEG = {}             # (host, port) -> time: no engine was running there (don't re-probe every round)
NEG_S = 600          # Ports that answer but are not an engine (gateways, websites): 10 min back-off
_GATEWAY = __import__("re").compile(r"gateway|proxy|router|balancer", __import__("re").I)


def probe(host, port):
    """Own engine (/health with max_context + /v1/status), otherwise a known third-party engine."""
    if time.time() - NEG.get((host, port), 0) < NEG_S:
        return None
    base = f"http://{host}:{port}"
    try:
        h = http_json(base + "/health", timeout=1.5)
    except Exception:
        h = None
    if isinstance(h, dict) and "max_context" not in h and (
            "backends" in h or _GATEWAY.search(str(h.get("service") or h.get("name") or ""))):
        NEG[(host, port)] = time.time()          # Gateway/proxy in front of other engines: no card of its own
        return None
    if not isinstance(h, dict) or "max_context" not in h:
        try:
            found = engines.detect(base, all_keys(), set(enabled_engines()))
        except Exception:
            found = None
        if not found:
            NEG[(host, port)] = time.time()
            return None
        return {"host": host, "port": port, "url": base, "key": found[1], "service": found[0], "adapter": True}
    for key in [None] + all_keys():
        try:
            st = http_json(base + "/v1/status", key, timeout=2)
        except Exception:
            continue
        service = (st.get("service") or h.get("service") or "llm").lower()
        return {"host": host, "port": port, "url": base, "key": key, "service": service}
    return {"host": host, "port": port, "url": base, "key": None, "service": (h.get("service") or "llm").lower(),
            "auth_error": "no matching API key (config.json: keys / key_files)", "auth_code": "err.no_key"}


DISC = {}            # host -> {"at": t, "servers": [...]}
DISC_LOCK = threading.Lock()
# B1: last discovery entry per node id (service@host:port), also after a poll error dropped the host
# from DISC. A loaded engine that times out once falls out of discovery, and the benchmark route must
# still reach the idle check so it can refuse (bench.not_idle / bench.engine_busy) instead of answering
# "no data". Bounded: one entry per host and scanned port, replaced on every successful scan.
SRV_SEEN = {}


DISC_BUSY = set()


def discover(machine, force=False):
    """Engines of a host. A stale result is returned immediately and refreshed in the background,
    so a slow scan (e.g. gateways with timeouts) does not hold up the query."""
    host = machine["host"]
    with DISC_LOCK:
        d = DISC.get(host)
        if d and not force:
            if time.time() - d["at"] >= CFG.get("rediscover_s", 30) and host not in DISC_BUSY:
                DISC_BUSY.add(host)
                threading.Thread(target=_rediscover, args=(machine,), daemon=True).start()
            return d["servers"]
    return _scan(machine, d["servers"] if d else [])


def _rediscover(machine):
    try:
        with DISC_LOCK:
            old = (DISC.get(machine["host"]) or {}).get("servers", [])
        _scan(machine, old)
    finally:
        DISC_BUSY.discard(machine["host"])


def _scan(machine, known):
    host = machine["host"]
    if not private_host(host):
        with DISC_LOCK:
            DISC[host] = {"at": time.time(), "servers": []}
        return []
    ports = scan_ports()
    keep = {s["port"]: s for s in known if not s.get("auth_error")}     # don't re-identify already known engines
    with ThreadPoolExecutor(16) as ex:
        open_ports = [p for p, ok in zip(ports, ex.map(lambda p: port_open(host, p), ports)) if ok]
        servers = [s for s in ex.map(lambda p: keep.get(p) or probe(host, p), open_ports) if s]
    with DISC_LOCK:
        DISC[host] = {"at": time.time(), "servers": servers}
        for s in servers:
            if not s.get("auth_error"):
                SRV_SEEN[f'{s["service"]}@{host}:{s["port"]}'] = dict(s)
    return servers


def query_params(q):
    """The query string of a GET route as a dict, URL-decoded (%40 -> @, %3A -> :, + -> space). A node id
    always contains @ and :, and the UI sends it through encodeURIComponent, so a plain split would keep
    "maya%40127.0.0.1%3A8080" and find no engine. One parser for /api/history, /api/insights and the bench
    routes, so all of them read the same value; the last occurrence of a key wins, like before."""
    try:
        return dict(urllib.parse.parse_qsl(q or "", keep_blank_values=True))
    except ValueError:
        return {}


def num(v, default=None):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def gpus_of(m, st):
    """Per-GPU list in one format: Maya/Basalt provide hardware.gpus, Strata only flat fields."""
    hw = m.get("hardware") or {}
    hs = m.get("hardware_static") or {}
    names = {}
    for g in hs.get("gpus") or []:
        names[g.get("index")] = g.get("name")
    for g in m.get("gpu_map") or []:
        names.setdefault(g.get("index"), g.get("name"))
    out = []
    if hw.get("gpus"):
        for g in hw["gpus"]:
            i = g.get("index", len(out))
            out.append({
                "index": i,
                "name": names.get(i) or (hs.get("gpu_name") or "").split(" + ")[0] or "GPU",
                "util": num(g.get("util")), "mem_used": num(g.get("mem_used")),
                "mem_total": num(g.get("mem_total")), "temp": num(g.get("temp")),
                "power": num(g.get("power")), "power_limit": num(g.get("power_limit")),
                "pcie": f"Gen{g.get('pcie_gen')} x{g.get('pcie_width')}" if g.get("pcie_gen") else None,
                "pcie_max": g.get("pcie_gen_max"),
            })
    elif "gpu_util" in hw:
        out.append({
            "index": 0, "name": hs.get("gpu_name") or "GPU",
            "util": num(hw.get("gpu_util")), "mem_used": num(hw.get("gpu_mem_used")),
            "mem_total": num(hw.get("gpu_mem_total")), "temp": num(hw.get("gpu_temp")),
            "power": num(hw.get("gpu_power")), "power_limit": num(hw.get("gpu_power_limit")),
            "pcie": f"Gen{hw.get('gpu_pcie_gen')} x{hw.get('gpu_pcie_width')}" if hw.get("gpu_pcie_gen") else None,
            "pcie_max": hw.get("gpu_pcie_gen_max"),
        })
    elif (st.get("machine") or {}).get("gpu"):
        g = st["machine"]["gpu"]
        out.append({"index": 0, "name": g.get("name"), "util": g.get("util_pct"),
                    "mem_used": (g.get("used_mib") or 0) * 2**20, "mem_total": (g.get("total_mib") or 0) * 2**20,
                    "temp": g.get("temp_c"), "power": g.get("power_w"), "power_limit": None, "pcie": None})
    return out


def history_of(m):
    h = m.get("history") or {}
    res = {"tok_s": h.get("tok_s") or [], "prefill": h.get("prefill_tok_s_mean") or [],
           "cpu": h.get("cpu") or [], "gpu_util": h.get("gpu_util") or [],
           "gpu_temp": h.get("gpu_temp") or [], "gpu_power": h.get("gpu_power") or []}
    if not res["gpu_util"] and h.get("gpus"):          # Basalt: per GPU
        gs = h["gpus"]
        n = min(len(g.get("util") or []) for g in gs)
        res["gpu_util"] = [sum(g["util"][i] for g in gs) / len(gs) for i in range(n)]
        res["gpu_temp"] = [max(g["temp"][i] for g in gs) for i in range(n)]
        res["gpu_power"] = [sum(g["power"][i] for g in gs) for i in range(n)]
    return res


# A per-request decode rate is a speed only when enough tokens were written over enough time: a reply of one
# token in 0.2 ms reads as 5000 tok/s (seen live on GLM/Maya, kept as the all-time peak). Requests below either
# floor are left out of the peak; when an engine reports neither field, nothing is dropped.
PEAK_MIN_TOKENS = 32
PEAK_MIN_DECODE_MS = 250


def decode_rate_counts(r):
    """True when this request's decode_tok_s may count toward the decode peak."""
    n_out = num(r.get("output_tokens"), None)
    if n_out is None:
        n_out = num(r.get("engine_generated"), None)
    ms = num(r.get("decode_ms"), None)
    if n_out is not None and n_out < PEAK_MIN_TOKENS:
        return False
    return not (ms is not None and ms < PEAK_MIN_DECODE_MS)


def normalize(node, m, st, sav):
    e = m.get("engine") or {}
    live = m.get("live") or {}
    hw = m.get("hardware") or {}
    hs = m.get("hardware_static") or {}
    t = m.get("totals") or {}
    prompt = num(t.get("prompt_tokens"), num(t.get("prompt"), 0))
    reused = num(t.get("reused"), 0)
    output = num(t.get("output_tokens"), num(t.get("written"), 0))
    pms, dms = num(t.get("prompt_ms"), 0), num(t.get("decode_ms"), 0)
    reqs = m.get("requests") or []
    # Drafts: Strata has totals; otherwise from the last requests
    d_off = num(t.get("drafts_offered"))
    d_acc = num(t.get("drafts_accepted"))
    drafts_scope = "gesamt"
    if d_off is None:
        d_off = sum(num(r.get("drafts_offered"), 0) for r in reqs)
        d_acc = sum(num(r.get("drafts_accepted"), 0) for r in reqs)
        drafts_scope = f"letzte {len(reqs)}"
    drafts_n = None if drafts_scope == "gesamt" else len(reqs)
    hits = [r["hit_rate"] for r in reqs if num(r.get("hit_rate")) is not None]
    tiers = (m.get("tiers") or {}).get("now") or {}
    peak = (t.get("peak_decode") or {}).get("tok_s")
    peak_scope = "seit Start" if peak is not None else "beobachtet"
    # Peaks as in Strata Fleet Monitor v28: only directly observed rates.
    # Prefill: prefill_tok_s_mean (live + history) or what the server itself reports as best/prefill_tok_s
    # - not derived as prompt_tokens minus reused.
    hist = m.get("history") or {}
    pf_obs = [num(live.get("prefill_tok_s_mean"), 0), num(((m.get("best") or {}).get("prefill") or {}).get("tok_s"), 0)]
    pf_obs += [num(x, 0) for x in hist.get("prefill_tok_s_mean") or []]
    pf_obs += [num(r.get("prefill_tok_s"), 0) for r in reqs]
    best_pf = max(pf_obs) or None
    dec_obs = [num(peak, 0), num(live.get("tok_s"), 0)] + [num(x, 0) for x in hist.get("tok_s") or []]
    dec_obs += [num(r.get("decode_tok_s"), 0) for r in reqs if decode_rate_counts(r)]
    peak = max(dec_obs) or None
    lt = st.get("last_timings") or {}
    cc = m.get("conversation_cache") or {}
    return {
        "id": node["id"], "name": node["name"], "role": node.get("role"), "host": node.get("host"),
        "ui": node.get("ui"), "online": True,
        "service": st.get("service"), "model": e.get("model") or st.get("model"),
        "model_label": e.get("model_label"), "engine": e.get("maya_version") or e.get("engine") or e.get("version") or st.get("engine"),
        "quant": e.get("quant"), "kv": e.get("kv"), "context": e.get("context") or e.get("max_context"),
        "speculation": e.get("speculation") or ([f"MTP ≤{e['mtp_max']}"] if e.get("mtp_max") else []),
        "expert_cache_mib": e.get("expert_cache_mib"), "experts": e.get("experts") or e.get("expert_total"),
        "vision": (st.get("vision") or {}).get("available"),
        "uptime_s": st.get("uptime_s"), "started": st.get("started"),
        "state": live.get("state") or ("loaded" if st.get("loaded") else "?"),
        "phase": live.get("phase"), "live_tok_s": num(live.get("tok_s")),
        "live_prefill": num(live.get("prefill_tok_s_mean")),
        "live_prompt": [live.get("prompt_read"), live.get("prompt_total") or live.get("prompt_tokens")],
        "live_generated": live.get("generated"),
        "queued": num(live.get("queued"), 0), "in_flight": (st.get("activity") or {}).get("in_flight", 0),
        "last_request_at": (st.get("activity") or {}).get("last_request_at"),
        "gpus": gpus_of(m, st),
        "cpu": num(hw.get("cpu")), "cpu_name": hs.get("cpu_name"), "threads": hs.get("threads"),
        "driver": hs.get("driver"), "cuda": hs.get("cuda"),
        "ram_used": num(hw.get("ram_used")), "ram_total": num(hw.get("ram_total")),
        "storage": m.get("storage"),
        "history": history_of(m),
        "totals": {
            "since": t.get("since"), "requests": num(t.get("requests"), 0),
            "prompt": prompt, "reused": reused, "output": output,
            "reuse_pct": reused / prompt * 100 if prompt else None,
            "decode_avg": output / dms * 1000 if dms else None,
            "prefill_avg": (prompt - reused) / pms * 1000 if pms else None,
            "drafts_offered": d_off, "drafts_accepted": d_acc,
            "draft_acc_pct": d_acc / d_off * 100 if d_off else None, "drafts_scope": drafts_scope, "drafts_n": drafts_n,
            "peak_decode": peak, "peak_scope": peak_scope, "best_prefill": best_pf,
        },
        "expert_hit": tiers.get("vram_hit") if tiers else (sum(hits) / len(hits) if hits else None),
        "expert_hit_scope": "jetzt (Tiers)" if tiers else f"Ø letzte {len(hits)}",
        "expert_hit_n": None if tiers else len(hits),
        "tiers": ({"vram_used": tiers.get("vram_used"), "vram_slots": tiers.get("vram_slots"),
                   "ram_used": tiers.get("ram_used"), "ram_slots": tiers.get("ram_slots"),
                   "ram_fetch": tiers.get("ram_fetch"), "disk": tiers.get("disk"),
                   "history_hit": (m.get("tiers") or {}).get("history", {}).get("vram_hit", [])[-60:]}
                  if tiers else None),
        "conv_cache": ({"requests": cc.get("requests"), "reused": cc.get("requests_reused")} if cc else None),
        "loop_guard": m.get("loop_guard"),
        "last": {"prompt_n": lt.get("prompt_n"), "cache_n": lt.get("cache_n"),
                 "prefill": lt.get("prompt_per_second"), "decode": lt.get("predicted_per_second"),
                 "at": lt.get("at")},
        "requests": [{
            "time": r.get("time"), "duration_s": r.get("duration_s"), "finish": r.get("finish"),
            "prompt": r.get("prompt_tokens"), "reused": r.get("reused"), "output": r.get("output_tokens"),
            "decode": r.get("decode_tok_s"),
            "prefill": r.get("prefill_tok_s") or (
                round((num(r.get("prompt_tokens"), 0) - num(r.get("reused"), 0)) / r["prompt_ms"] * 1000, 1)
                if num(r.get("prompt_ms")) else None),
            "hit": r.get("hit_rate"),
            "drafts": [r.get("drafts_accepted"), r.get("drafts_offered")],
        } for r in reqs[:8]],
        "savings": ({"usd": sav.get("usd"), "since": sav.get("since"),
                     "start_usd": (sav.get("start") or {}).get("usd"),
                     "prices": sav.get("prices")} if sav else None),
    }


NODE_ERRORS = {}          # node id -> {"count": int, "at": unix ts}; reported as error_count / last_error_at
NODE_ERR_LOCK = threading.Lock()


def node_ok(node_id):
    """Poll without an error: reset the per-node counter."""
    with NODE_ERR_LOCK:
        e = NODE_ERRORS.setdefault(node_id, {"count": 0, "at": 0})
        e["count"] = 0
    return {"error_count": 0, "last_error_at": None}


def node_error(node_id, msg):
    """Poll failed: count it and write one line to the error log (node id + message only, no secrets)."""
    with NODE_ERR_LOCK:
        e = NODE_ERRORS.setdefault(node_id, {"count": 0, "at": 0})
        e["count"] += 1
        e["at"] = time.time()
        r = {"error_count": e["count"], "last_error_at": e["at"]}
    log_error(f"node {node_id}: {msg}")
    return r


def collect(machine, srv):
    t0 = time.time()
    svc = (CFG.get("services") or {}).get(srv["service"], {})
    dn, dc, du = engines.DEFAULTS.get(srv["service"], (srv["service"].title(), "#9d9daa", "/"))
    node = {"id": f'{srv["service"]}@{srv["host"]}:{srv["port"]}', "name": svc.get("name") or dn,
            "machine": machine.get("name"), "role": machine.get("role"), "host": srv["host"], "port": srv["port"],
            "color": svc.get("color") or dc, "ui": srv["url"] + svc.get("ui", du),
            "url": srv["url"], "key": srv["key"], "service": srv["service"]}
    pub = {k: v for k, v in node.items() if k not in ("url", "key")}
    if srv.get("auth_error"):
        return {**pub, "online": False, "error": srv["auth_error"], "error_code": "err.no_key", "latency_ms": 0,
                **node_error(node["id"], "no matching API key")}
    if srv.get("adapter"):
        try:
            d = {**engines.poll(srv, pub), **{k: pub[k] for k in ("machine", "port", "color", "service")}}
            d.update(node_ok(node["id"]))
        except Exception as ex:
            d = {**pub, "online": False, "error": f"{type(ex).__name__}: {ex}"}
            d.update(node_error(node["id"], f"{type(ex).__name__}: {ex}"))
        d["latency_ms"] = round((time.time() - t0) * 1000)
        return d
    try:
        with ThreadPoolExecutor(3) as ex:
            fm = ex.submit(get, node, "/metrics")
            fs = ex.submit(get, node, "/v1/status")
            fv = ex.submit(get, node, "/api/savings")
            m, st = fm.result(), fs.result()
            try:
                sav = fv.result()
                sav = sav if isinstance(sav, dict) and "usd" in sav else None
            except Exception as ex:
                sav = None
                log_error(f'node {node["id"]}: /api/savings {type(ex).__name__}: {ex}')
        d = {**normalize(pub, m, st, sav), **{k: pub[k] for k in ("machine", "port", "color", "service")}}
        d.update(node_ok(node["id"]))
    except Exception as ex:
        d = {**pub, "online": False, "error": f"{type(ex).__name__}: {ex}"}
        d.update(node_error(node["id"], f"{type(ex).__name__}: {ex}"))
    d["latency_ms"] = round((time.time() - t0) * 1000)
    return d


def collect_machine(machine):
    servers = discover(machine)
    if not servers or not all(_alive(s) for s in servers):
        servers = discover(machine, force=True)
    if not servers:
        d = {"id": "none@" + machine["host"], "name": machine.get("name"), "machine": machine.get("name"),
             "role": machine.get("role"), "host": machine["host"], "color": "#9d9daa", "ui": None,
             "online": False, "latency_ms": 0,
             "error": (f'no LLM server found (ports {CFG.get("scan_ports", "8080-8099")})'
                       if private_host(machine["host"]) else "not a private LAN/Tailscale address - not queried"),
             "error_code": "err.no_server" if private_host(machine["host"]) else "err.not_private",
             "error_params": {"ports": CFG.get("scan_ports", "8080-8099")}}
        d.update(node_error(d["id"], d["error"]))
        return [d]
    with ThreadPoolExecutor(len(servers)) as ex:
        out = list(ex.map(lambda s: collect(machine, s), servers))
    fill_hardware(machine, out)
    if any(not d["online"] and not d.get("error_code") for d in out):
        with DISC_LOCK:
            DISC.pop(machine["host"], None)        # rescan on the next tick
    return out


AGENT = {}           # host -> {"at": t, "data": {...} | None}


def gpu_agent(host):
    """Optional GPU agent (bin/gpu-agent.py) on the host; remember a failure for 30 s."""
    port = CFG.get("gpu_agent_port", 9835)
    a = AGENT.get(host)
    if a and time.time() - a["at"] < (1.5 if a["data"] else CFG.get("rediscover_s", 30)):
        return a["data"]
    try:
        data = http_json(f"http://{host}:{port}/gpu", timeout=1.5)
    except Exception:
        data = None
    AGENT[host] = {"at": time.time(), "data": data if isinstance(data, dict) else None}
    return AGENT[host]["data"]


def fill_hardware(machine, nodes):
    """Third-party engines report no hardware. Take values from our own engine server on the same host,
    otherwise from the GPU agent.

    When the machine runs the GPU agent, its host RAM and CPU win on every node of the machine: an engine
    in a VM or container (Basalt in WSL 2, a Docker engine) reports the guest's RAM limit and CPU load,
    the agent measures the host OS. GPU values stay the engine's own (a guest sees the real cards)."""
    online = [d for d in nodes if d.get("online")]
    if not online:
        return
    a = gpu_agent(machine["host"])
    ah = None
    if a:
        g = a.get("gpus") or []
        ah = engines.push_hist("agent@" + machine["host"], cpu=a.get("cpu"),
                               gpu_util=sum(x.get("util") or 0 for x in g) / len(g) if g else 0,
                               gpu_temp=max((x.get("temp") or 0) for x in g) if g else 0,
                               gpu_power=sum(x.get("power") or 0 for x in g))
    need = [d for d in online if d.get("adapter") and not d.get("gpus")]
    if need:
        donor = next((d for d in online if not d.get("adapter") and d.get("gpus")), None)
        hw = hist = src = None
        if donor:
            hw = {k: donor.get(k) for k in ("gpus", "cpu", "cpu_name", "threads", "driver", "cuda", "ram_used", "ram_total")}
            hist = {k: (donor.get("history") or {}).get(k, []) for k in ("cpu", "gpu_util", "gpu_temp", "gpu_power")}
            src = donor.get("name")
        elif a:
            hw = {k: a.get(k) for k in ("gpus", "cpu", "cpu_name", "threads", "driver", "cuda", "ram_used", "ram_total")}
            hist = {k: ah[k] for k in ("cpu", "gpu_util", "gpu_temp", "gpu_power")}
            src = "gpu-agent"
        if hw:
            for d in need:
                d.update(hw)
                d["history"] = {**d.get("history", {}), **hist}
                d["hw_source"] = src
    if a:
        host = {k: a[k] for k in ("cpu", "ram_used", "ram_total") if a.get(k) is not None}
        for d in online:
            d.update(host)
            if "cpu" in host:
                d["history"] = {**d.get("history", {}), "cpu": ah["cpu"]}
            d["host_source"] = "gpu-agent"


def _alive(srv):
    return port_open(srv["host"], srv["port"])


# Next to this instance's config, like the history DB: two instances (8095, 8096) must not share one file,
# or one rewrites the other's peaks from memory after a reset.
PEAKS_FILE = CFG_PATH.parent / "peaks.json"
try:
    PEAKS = json.loads(PEAKS_FILE.read_text())
except Exception:
    PEAKS = {}


def remember_peaks(d):
    """Persist observed peaks per node (like v28 in localStorage, here server-side).
    A server restart (different `started`) resets nothing - these are the dashboard's all-time peaks."""
    if not d.get("online"):
        return
    t = d["totals"]
    p = PEAKS.setdefault(f'{d["host"]}:{d.get("port")}|{d.get("model")}', {})
    changed = False
    # After a reset (PEAKS["_reset_at"]) the engine's own peaks and request lists are older than the reset and
    # carry no timestamp, so only what is measured live from then on counts.
    after_reset = bool(PEAKS.get("_reset_at"))
    for k in ("peak_decode", "best_prefill"):
        v = (d.get("live_tok_s") if k == "peak_decode" else d.get("live_prefill")) if after_reset else t.get(k)
        if v and v > (p.get(k) or 0):
            p[k], p[k + "_at"], changed = v, time.time(), True
    t["peak_decode_all"] = p.get("peak_decode")
    t["best_prefill_all"] = p.get("best_prefill")
    if changed:
        try:
            PEAKS_FILE.write_text(json.dumps(PEAKS, indent=1))
        except Exception:
            pass


COLLECT = {"at": 0, "data": None}
COLLECT_LOCK = threading.Lock()


# ---------------------------------------------------------------- hardware labels per machine
# A graph about a resource is labelled with that resource, not with the whole machine name: VRAM and GPU power by
# "2× RTX 3090", CPU by "i9-9900K", system RAM by "128 GB". Each label is derived from what the machine reports
# (one definition, here) and can be overridden per machine in the config (machines[].labels.gpu/cpu/ram; an empty
# field means automatic). Nothing is guessed: a machine that reports no GPU names gets no GPU label, and the UI
# falls back to the machine name.
LABEL_KINDS = ("gpu", "cpu", "ram")
LABEL_MAX = 40
LABELS_AUTO = {}          # host -> derived labels without overrides (the config page shows them as placeholders)
LABELS_LOCK = threading.Lock()   # written by the collect (sampler/request thread), read by /api/config
RAM_SIZES_GB = (4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512, 768, 1024, 1536, 2048)


def gpu_short(name):
    """'NVIDIA GeForce RTX 3090' -> 'RTX 3090', 'AMD Radeon RX 7900 XTX' -> 'RX 7900 XTX',
    'Intel(R) Arc(TM) A770 Graphics' -> 'Arc A770'. Vendor and marketing words go, the model stays."""
    s = re.sub(r"\((R|TM|C)\)", "", str(name or ""))
    s = re.sub(r"\b(NVIDIA|AMD|Intel|GeForce|Radeon)\b", "", s, flags=re.I)
    s = re.sub(r"\bGraphics\b", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def cpu_short(name):
    """'Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz' -> 'i9-9900K', 'AMD Ryzen 9 7945HX with Radeon Graphics' ->
    'Ryzen 9 7945HX', 'AMD EPYC 7763 64-Core Processor' -> 'EPYC 7763'."""
    s = re.sub(r"\((R|TM|C)\)", "", str(name or ""))
    s = re.sub(r"@.*$", "", s)
    s = re.sub(r"(\bwith\b|\bw/).*$", "", s, flags=re.I)          # 'with Radeon Graphics', 'w/ Radeon 780M'
    s = re.sub(r"\b\d+-Cores?\b|\bProcessor\b|\bCPU\b", "", s, flags=re.I)
    s = re.sub(r"\b\d+(st|nd|rd|th)\s+Gen\b", "", s, flags=re.I)      # '13th Gen Intel(R) Core(TM) i7-13700K'
    s = re.sub(r"\b(Intel|AMD)\b", "", s, flags=re.I)
    s = re.sub(r"\bCore\s+(?=i\d)", "", s, flags=re.I)                  # 'Core i9' -> 'i9', 'Core Ultra' stays
    return re.sub(r"\s+", " ", s).strip()


def gpu_label(gpus):
    """'2× RTX 3090', mixed cards in reporting order: 'RTX 3090 + RTX 3060'. None without GPU names."""
    # "GPU" is the placeholder the collector puts in when a machine reports no name - not a model, not a label
    names = [n for n in (gpu_short(g.get("name")) for g in gpus or [] if isinstance(g, dict))
             if n and n.upper() != "GPU"]
    if not names:
        return None
    order, count = [], {}
    for nm in names:
        if nm not in count:
            order.append(nm)
        count[nm] = count.get(nm, 0) + 1
    return " + ".join((f"{count[nm]}× {nm}" if count[nm] > 1 else nm) for nm in order)


def ram_label(total_bytes):
    """Installed size, not the size the OS reports: the OS keeps a few GiB for itself (124.7 GiB visible on a
    128 GB machine). The next usual module size within 15 % is the label; otherwise the rounded GiB."""
    try:
        gib = float(total_bytes) / 2 ** 30
    except (TypeError, ValueError):
        return None
    if gib < 0.5:
        return None
    # 25 %: reserved memory (iGPU, IOMMU, firmware) shows a 16 GB machine as ~13.5 GiB
    size = next((g for g in RAM_SIZES_GB if gib <= g <= gib * 1.25), None)
    return f"{size if size else int(gib + 0.5)} GB"


def _model_token(label):
    """The shortest part of a label that names the model: 'RTX 5090' -> '5090', '2× RTX 3090' -> '2×3090',
    'Ryzen 9 7945HX' -> '7945HX', '128 GB' -> '128 GB'. None when nothing in it carries a digit."""
    text = str(label or "")
    count = re.match(r"^(\d+)×\s*", text)
    tok = next((t for t in reversed(text.split()) if re.search(r"\d", t) and "×" not in t), None)
    if tok is None:
        return None
    if text.endswith(" GB"):
        return text                               # a RAM size is already short
    return (count.group(1) + "×" if count else "") + tok


def hw_labels(nodes, machines_cfg):
    """Set node["labels"] = {gpu, cpu, ram} for every node, per machine. A config override wins over the derived
    label. A label is one resource only; machines that share a label get a short tag in node["label_tags"] (shown
    small next to it). A kind without data stays None; the UI shows the machine name then."""
    by_host = {}
    for d in nodes:
        h = d.get("host")
        if h and (h not in by_host or (d.get("online") and not by_host[h].get("online"))):
            by_host[h] = d                         # one source per machine: an online engine reports the hardware
    over = {str(m.get("host")): (m.get("labels") or {}) for m in machines_cfg or [] if isinstance(m, dict)}
    names = {str(m.get("host")): str(m.get("name") or m.get("host")) for m in machines_cfg or [] if isinstance(m, dict)}
    out, autos = {}, {}
    for h, d in by_host.items():
        auto = {"gpu": gpu_label(d.get("gpus")), "cpu": cpu_short(d.get("cpu_name")) or None,
                "ram": ram_label(d.get("ram_total"))}
        autos[h] = dict(auto)
        lab = {}
        for k in LABEL_KINDS:
            o = str((over.get(h) or {}).get(k) or "").strip()[:LABEL_MAX]
            lab[k] = o or auto[k]
        out[h] = lab
    # Ties: the label stays one resource ("96 GB"); a short tag tells the machines apart and is shown small next
    # to it - the model number of a resource that differs ("5090"), else that resource's full label, else a short
    # machine name, else a number. The tag is a separate field (label_tags), never mixed into the label text.
    tags = {h: {} for h in out}
    for k in LABEL_KINDS:
        seen = {}
        for h, lab in out.items():
            if lab[k]:
                seen.setdefault(lab[k], []).append(h)
        for hosts in (v for v in seen.values() if len(v) > 1):
            tag = None
            for o_k in ("gpu", "cpu", "ram"):
                if o_k == k or not all(out[h][o_k] for h in hosts):
                    continue
                short = {h: _model_token(out[h][o_k]) for h in hosts}
                if all(short.values()) and len(set(short.values())) == len(hosts):
                    tag = short
                    break
                full = {h: out[h][o_k] for h in hosts}
                if len(set(full.values())) == len(hosts):
                    tag = full
                    break
            if tag is None:
                nm = {h: str(names.get(h) or by_host[h].get("machine") or "")[:12] for h in hosts}
                tag = nm if all(nm.values()) and len(set(nm.values())) == len(hosts) else \
                    {h: f"#{i}" for i, h in enumerate(sorted(hosts), 1)}
            for h in hosts:
                tags[h][k] = tag[h]
    with LABELS_LOCK:
        # replaced, not updated: a machine removed from the config disappears from the placeholders
        LABELS_AUTO.clear()
        LABELS_AUTO.update(autos)
    for d in nodes:
        d["labels"] = dict(out.get(d.get("host")) or {k: None for k in LABEL_KINDS})
        d["label_tags"] = dict(tags.get(d.get("host")) or {})
    return out


def collect_all(sampler=False):
    """Query all hosts in parallel. The result is cached briefly so several open browsers
    (phone, desktop, tunnel) don't each trigger their own query wave to all nodes.

    sampler=True marks the background wave (H1): hosts that failed SKIP_AFTER rounds in a row are not
    queried until their next rediscover window, and the per-host counters are updated. The request path
    always queries every host, so a viewer still sees an unreachable machine as a card with an error.

    Decision on the gated wave, no behaviour change here: the cache is deliberately the last known truth,
    so a request inside the cache window gets the sampler's snapshot - the gated hosts are not marked as a
    separate column in the cache, because the gate is a cost decision of the sampler round, not a property
    of the data, and the next request wave outside the cache window queries those hosts again; if the UI
    needs to show them, the already existing SAMPLER["skipped"] counter is the place to read it from."""
    with COLLECT_LOCK:
        if COLLECT["data"] and time.time() - COLLECT["at"] < min(1.5, CFG.get("poll_s", 2) * 0.75):
            return json.loads(json.dumps(COLLECT["data"]))
        machines = CFG["machines"]
        if sampler:
            machines = [m for m in machines if host_gate(m["host"])]
            if not machines:
                # nothing to poll this round: serve the last snapshot, do not write an empty one
                return json.loads(json.dumps(COLLECT["data"] or {"time": time.time(), "nodes": []}))
        with ThreadPoolExecutor(max(1, min(64, len(machines)))) as ex:
            nodes = [d for lst in ex.map(collect_machine, machines) for d in lst]
        # OpenAI fallback whose model a properly detected engine already serves = proxy in front -> no card
        known = {str(d.get("model") or "").lower() for d in nodes if d.get("online") and d.get("service") != "openai"}
        nodes = [d for d in nodes if not (d.get("service") == "openai" and d.get("online")
                                          and str(d.get("model") or "").lower() in known)]
        for d in nodes:
            remember_peaks(d)
        try:
            hw_labels(nodes, CFG.get("machines"))
        except Exception as ex:                    # a label is display only: never break the collect for it
            log_error(f"hw labels: {type(ex).__name__}: {ex}")
        for host in sorted({d.get("host") for d in nodes if d.get("host")}):
            with HIST_FAIL_LOCK:      # taken inside COLLECT_LOCK; no path takes them in the other order
                f = HIST_FAIL.setdefault(host, {"n": 0, "at": time.time()})
                f["at"] = time.time()
                f["n"] = 0 if any(d.get("host") == host and d.get("online") for d in nodes) else f["n"] + 1
        COLLECT.update(at=time.time(), data={"time": time.time(), "nodes": nodes})
        return json.loads(json.dumps(COLLECT["data"]))


# ---------------------------------------------------------------- H1 + H2: sampler and history storage
HIST_DEFAULTS = {"enabled": True, "max_points": 500, "raw_retention_s": 86400,
                 "retention_s": 2592000, "check_writes": 200,
                 "p95_min_n": 20}     # T1: minimum samples for a p95, configurable (config.json history)
BENCH_DEFAULTS = {"enabled": True, "max_rows": 500, "timeout_s": 60}   # B1: the benchmark page and its runs
HIST_RANGES = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}
SKIP_AFTER = 5             # cost control: an unreachable host is not polled every interval

HIST_FAIL = {}             # host -> {"n": consecutive rounds with no answer, "at": ts of the last one}
HIST_FAIL_LOCK = threading.Lock()
SAMPLER = {"rounds": 0, "rows": 0, "skipped": 0, "last_round_s": 0.0, "thread": None}
STORE_OK = True            # storage state; one log line when it flips, not one per interval


def history_cfg():
    """History options from config.json, defaults for anything missing or unparseable."""
    out = dict(HIST_DEFAULTS)
    for k, v in (CFG.get("history") or {}).items():
        if k not in out:
            continue
        try:
            out[k] = bool(v) if k == "enabled" else int(v)
        except (TypeError, ValueError):
            pass
    return out


def gate_cfg(cfg=None):
    """Gate options, defaults for anything missing or unparseable. Rules and bounds live in gate.py
    (one definition), so this reader cannot disagree with the module that acts on them."""
    return gate.cfg_gate(cfg or CFG) if gate is not None else dict({"enabled": False, "resume_after_s": 60,
                                                                    "pause_flag": "/run/miner.paused"})


def bench_cfg():
    """Benchmark options from config.json, defaults for anything missing or unparseable. `enabled` decides
    both the page on the main view and whether a run is allowed; it is not a display filter, so a disabled
    benchmark must also refuse a run instead of measuring anyway."""
    out = dict(BENCH_DEFAULTS)
    for k, v in (CFG.get("bench") or {}).items():
        if k not in out:
            continue
        try:
            out[k] = bool(v) if k == "enabled" else int(v)
        except (TypeError, ValueError):
            pass
    # same bounds as apply_config: config.json can be edited by hand, the read path must not trust it
    out["max_rows"] = min(BENCH_DEFAULTS["max_rows"], max(10, out["max_rows"]))
    out["timeout_s"] = max(1, min(300, out["timeout_s"]))
    return out


def host_gate(host):
    """May this host be polled in this round? A host that failed SKIP_AFTER rounds in a row is skipped
    until the next rediscover window (rediscover_s); a round where it answers clears the counter."""
    with HIST_FAIL_LOCK:
        f = HIST_FAIL.get(host)
        if not f or f["n"] < SKIP_AFTER:
            return True
        if time.time() - f["at"] >= CFG.get("rediscover_s", 30):
            f["n"] = 0          # the next rediscover is due: try it again
            return True
        return False


def store_wave(d, now=None):
    """Write the samples of one wave to SQLite. If storage is unavailable, the dashboard keeps the last
    in-memory snapshot and one line is logged - only when the state changes, so a broken DB does not
    fill the log every interval."""
    global STORE_OK
    if store is None or not history_cfg()["enabled"]:
        return 0
    try:
        t = int(now or d.get("time") or time.time())
        rows = 0
        for node in d.get("nodes") or []:
            s = store.sample_from_node(node, t)
            if health is not None:
                s["gpu_bad_n"] = health.gpu_bad_n(node)   # every GPU, not only gpus[0] (H3 degraded rule)
            rows += store.record(node.get("id"), s)
        if not STORE_OK:
            STORE_OK = True
            log_error(f"history storage: ok again ({DB_PATH.name})")
        return rows
    except Exception as ex:
        if STORE_OK:
            STORE_OK = False
            log_error(f"history storage: {type(ex).__name__}: {ex}")
        return 0


def sampler_loop():
    """H1: collect on the poll_s interval even when no browser is open, then store the samples.
    A node is polled at most once per interval: a round that falls inside the cache window is served
    from the cache instead of starting a second query wave. All shared state goes through the locks."""
    while True:
        t0 = time.time()
        try:
            d = collect_all(sampler=True)
            SAMPLER["rounds"] += 1
            SAMPLER["rows"] += store_wave(d, now=t0)
            if gate is not None:
                # held miners are released when the gate is off or the miner left the config (never stuck paused)
                for h, ok, note in gate.release(CFG.get("miners"), gate_cfg(CFG)["enabled"]):
                    log_error(f"gate release {h}: {'ok' if ok else note}")
            if gate is not None and gate_cfg(CFG)["enabled"]:
                # one decision per host per round, in the single sampler thread. A failed action keeps its
                # cause in the state and clears the idle run, so it does not retry on every poll.
                # Per machine, not per engine: two engines on one host share the GPU, so the host is busy when
                # any of them has a request in flight. Per-engine calls let an idle engine overwrite a busy one.
                hosts = {}
                for node in d.get("nodes") or []:
                    h = node.get("host")
                    busy = bool(node.get("online")) and int(node.get("in_flight") or 0) > 0
                    hosts[h] = hosts.get(h, False) or busy
                for h, busy in hosts.items():
                    with MINER_LOCK:
                        running = (MINER.get(h) or {}).get("running")
                        hand = (MINER.get(h) or {}).get("pending")
                    if hand:
                        continue                   # a hand start/stop is running: one actor per miner
                    try:
                        act, info = gate.evaluate({"host": h, "busy": busy, "miner_running": running},
                                                  CFG.get("miners"), gate_cfg(CFG))
                        if act in ("pause", "resume", "failed"):
                            log_error(f"gate {act} {h}: {info['key']} {info.get('params', {})}")
                    except Exception as ex:
                        log_error(f"gate: {type(ex).__name__}: {ex}")
            SAMPLER["last_round_s"] = time.time() - t0
        except Exception as ex:
            log_error(f"sampler: {type(ex).__name__}: {ex}")
        nap = CFG.get("poll_s", 2) - (time.time() - t0)
        if nap > 0:
            time.sleep(nap)


def start_sampler():
    """The single sampler thread. The store is pointed at the DB in the config folder before the first write."""
    o = history_cfg()
    if store is None or not o["enabled"]:
        return None
    store.init(DB_PATH, **{k: v for k, v in o.items() if k != "enabled"})
    t = threading.Thread(target=sampler_loop, daemon=True)
    t.start()
    SAMPLER["thread"] = t
    return t


# ---------------------------------------------------------------- B1: benchmark (sequential, stored)
# Rows per response come from bench_cfg()["max_rows"] (config.json, clamped), applied in bench_run.
BENCH_LOCK = threading.Lock()   # short mutex around BENCH_ACTIVE only - never held during a run
# Active runs by node id: {node_id: {"host", "profile", "started", "runs"}}. Runs on different hosts run in
# parallel; one run per host at a time. Per host, not per node: two engines on the same machine share
# GPU/CPU/memory bandwidth, and a run next to another run there measures the neighbour too. Parallel load on
# ONE engine is the agentic extra (bench.py, profile agentic-xN), which is still one claimed run per host.
BENCH_ACTIVE = {}


def bench_current(rows):
    """Keep only rows measured under today's conditions (prompt set, concurrency, measurement method). The best
    values already compare against today's conditions; the comparison view must too, otherwise a series of an
    old method (method 1: thinking counted into TTFT, decode inflated) stands next to the new one."""
    if bench is None:
        return rows
    cur = {}
    out = []
    for r in rows:
        prof = r.get("profile")
        if prof not in cur:
            try:
                cur[prof] = bench.prompt_hash(prof)
            except Exception:
                cur[prof] = None
        if r.get("prompt_hash") == cur[prof]:
            out.append(r)
    return out


def bench_best_current(best):
    """Keep only best rows of today's conditions. store.bench_best marks a single row as not comparable, but with
    several profiles of one node it returned comparable=True and old-method bests appeared next to today's runs
    (Opus final pass). Checked per row against the prompt hash of that row's profile."""
    if bench is None or not isinstance(best, dict):
        return best
    rows = best.get("rows") or []
    keep = []
    for r in rows:
        try:
            if r.get("prompt_hash") == bench.prompt_hash(r.get("profile")):
                keep.append(r)
        except Exception:
            pass
    out = dict(best, rows=keep)
    if rows and not keep:
        out.update(comparable=False, message_key="bench.not_comparable")
    elif keep:
        out.update(comparable=True)
    return out


def bench_host(node_id):
    """Host part of a node id (service@host:port) - the slot key: one run per host at a time."""
    return str(node_id).split("@", 1)[-1].rsplit(":", 1)[0]


def bench_claim(node_id, profile):
    """Check and claim a run slot in one block under the lock (read-check-write as one unit, otherwise two
    requests could both see a free slot). Returns None when claimed, else the active run that blocks it."""
    host = bench_host(node_id)
    with BENCH_LOCK:
        block = next(((n, a) for n, a in BENCH_ACTIVE.items() if a["host"] == host), None)
        if block:
            return {"node": block[0], "profile": block[1]["profile"], "runs": block[1]["runs"]}
        BENCH_ACTIVE[node_id] = {"host": host, "profile": str(profile or ""), "started": time.time(), "runs": 0}
        return None


def bench_resolve(node_id):
    """Node id -> the engine it runs on, through the existing discovery layer (the same id collect()
    builds: service@host:port). No second way to reach an engine, no new HTTP client.
    When the live discovery has lost the engine (a poll error makes collect_machine drop the host and
    rescan, which is exactly what happens on a loaded engine), the last discovery entry for that id is
    used, so the run still reaches the idle check and is refused there instead of answering no data."""
    node_id = str(node_id or "").strip()
    for machine in CFG.get("machines") or []:
        host = machine["host"]
        for s in discover(machine) or []:
            if f'{s["service"]}@{host}:{s["port"]}' == node_id:
                return _bench_srv(node_id, s, machine)
    with DISC_LOCK:
        s = SRV_SEEN.get(node_id)
    if s:
        machine = next((m for m in CFG.get("machines") or [] if m["host"] == s["host"]), None)
        if machine is not None:          # a host removed from the config is not benchmarked
            return _bench_srv(node_id, s, machine, stale=True)
    return None


def _bench_srv(node_id, s, machine, stale=False):
    return {"id": node_id, "url": s["url"], "key": s.get("key"), "service": s["service"],
            "adapter": bool(s.get("adapter")), "host": s["host"], "port": s["port"],
            "name": machine.get("name") or s["host"], "stale": stale}


def bench_in_flight(srv, exclude_self=False):
    """Requests in flight on that engine, from a FRESH poll right before the run - not from the sampler
    snapshot. The snapshot can be up to one cache window old, and a run started on it was measured while
    two requests were running (refused only 2.6 s later): a benchmark on a loaded engine measures the
    load, not the engine. The poll goes through the existing engine layer (engines.poll for third-party
    adapters, /v1/status for our own engine), under a separate state id (<id>#bench-idle), so it does not
    shorten the sampler's rate window or consume its TTFT bucket deltas.
    `counts_self` says whether the source being read already includes the caller's own request. It is true for
    our engine, whose /v1/status activity counter counts the caller; an adapter poll does not count it. When a
    caller is inside its own request and passes exclude_self, a self-counting source reports 1 for that run, so
    only > 1 is a competing load; on a source that does not count the caller, any value >= 1 refuses. A stub or
    mock source counts itself by definition — the value it returns is the caller's own claim — so tests mark it
    with srv["counts_self"]. Nothing is subtracted on a source that does not count the caller: that would hide a
    real competing load.
    Returns None when the engine does not answer or reports nothing - None is not treated as idle
    (nothing is guessed), the run is then refused with bench.not_idle. No nvidia-smi, no shell, no miner."""
    probe = {"id": srv["id"] + "#bench-idle", "name": srv.get("name") or srv["id"], "host": srv.get("host"),
             "port": srv.get("port"), "service": srv["service"]}
    try:
        counts_self = bool(srv.get("counts_self"))   # injected by a test stub; real sources set it below
        if srv.get("adapter"):
            if engines is None or srv["service"] not in getattr(engines, "POLL", {}):
                return None
            d = engines.poll(srv, probe)
            if not d.get("online", True):
                return None
            v = num(d.get("in_flight"))
        else:
            st = get({"url": srv["url"], "key": srv.get("key")}, "/v1/status")
            act = (st or {}).get("activity") if isinstance(st, dict) else None
            v = num((act or {}).get("in_flight")) if isinstance(act, dict) else None
            counts_self = True   # our own activity counter includes the caller's request
        if v is None:
            return None
        n = int(v)
        # exclude_self applies only to a source that counts the caller, so on any other source every value
        # >= 1 refuses; on a self-counting source 1 is the caller's own run. Nothing is guessed as idle.
        if exclude_self and counts_self and n >= 1:
            return n - 1
        return n
    except Exception as ex:
        log_error(f"bench idle check {srv['id']}: {type(ex).__name__}: {ex}")
        return None


def miner_gate_state(node):
    """The miner-gate state for a node's host, read from the existing miner cache only. Returns None when
    the host has no miner config or nothing is known about it - that is not treated as "not paused", because
    nothing is guessed. Never starts or stops anything: miner control belongs to the dashboard."""
    host = node.get("host")
    if not (CFG.get("miners") or {}).get(host):
        return None
    st = miner_status().get(host) or {}
    if st.get("paused"):
        return {"key": "bench.gate_paused", "params": {"host": host}}
    return None


def bench_gate_warning(node, runs):
    """Miner-gate pauses caused by the load are only reported here, never acted on (no miner start/stop,
    no sudo): a benchmark on a production engine can trigger a gate pause, and the reader must see that
    the numbers may have been measured while the gate changed. Read from the existing miner cache."""
    host = node.get("host")
    st = (miner_status().get(host) or {}) if (CFG.get("miners") or {}).get(host) else {}
    if st.get("paused"):
        return {"key": "bench.warn_gate", "params": {"host": host, "runs": int(runs)}}
    return None


def bench_run(node_id, profile, max_runs=None):
    """One sequential benchmark set against one engine, in a claimed run slot (bench_claim).
    Runs on different hosts may run in parallel; a request for a host that already has an active run gets 429
    with bench.busy. The agentic profile (agentic-xN) puts N concurrent requests on the ONE engine of this
    run; that is the measurement, not a second run. Before every run the engine must be idle.
    Runs are written to bench_runs and (only when the conditions match the stored series) to bench_best;
    nothing is written to samples or the rollups, so a benchmark run cannot change a health state.
    Returns (http_code, payload)."""
    # bench.max_rows caps the whole benchmark namespace here, as the single place - not only in the response
    # reader. Whatever the request asks for, a run never produces more rows than the config allows.
    max_runs = min(int(max_runs or 500), bench_cfg()["max_rows"])
    if not bench_cfg()["enabled"]:
        # Disabled in config: no run, nothing measured, nothing stored. The refusal is the same shape as the
        # other bench refusals so the client shows one message key for it.
        return 403, {"ok": False, "node": node_id, "message_key": "bench.disabled",
                     "errors": [M("bench.disabled")]}
    blocked = bench_claim(node_id, profile)
    if blocked:
        return 429, {"ok": False, "node": node_id, "busy": True, "message_key": "bench.busy",
                     "errors": [M("bench.busy")], "active": blocked}
    try:
        srv = bench_resolve(node_id)
        if not srv:
            return 200, {"ok": True, "node": node_id, "runs": [], "count": 0,
                         "nodes": store.bench_nodes(), "message_key": "bench.no_data",
                         "error": M("bench.no_data")}
        # The gate is checked before the first prompt, not after. A benchmark on a production engine can
        # trigger a miner-gate pause; running it while the gate is already paused measures the load around a
        # frozen GPU. Refuse with bench.gate_paused instead of measuring - read-only from the existing cache,
        # nothing is started or stopped here (miner control belongs to the dashboard). The check is reached
        # through a seam so a test can inject a gate state without SSH.
        warn = miner_gate_state(srv)
        if warn:
            return 409, {"ok": False, "node": node_id, "profile": str(profile or ""),
                         "message_key": warn["key"], "errors": [M(warn["key"], host=warn["params"]["host"])],
                         "gate": warn}
        # The generation timeout comes from config (bench.timeout_s); bench.TIMEOUT is only _post's fallback.
        res = bench.run_set(srv, profile, bench_in_flight, max_runs=max_runs, timeout=bench_cfg()["timeout_s"])
        stored, refused = [], []
        for run in res["runs"]:
            if run.get("refused"):
                refused.append(run)
                continue
            out = store.record_run(run, replace_stale=True)   # a run of this code carries today's conditions
            stored.append({**run, "stored": out["best"]})
            if out.get("message_key") == "bench.series_replaced":
                res["message_key"] = "bench.series_replaced"
            if not out["comparable"]:
                res["message_key"] = "bench.not_comparable"
                res["not_comparable"] = {"stored": out["best"].get("conditions"),
                                         "run": {k: run.get(k) for k in ("prompt_hash", "max_tokens",
                                                                        "temperature")}}
        best = store.bench_best(node_id, res["profile"], {"prompt_hash": res["prompt_hash"],
                                                          "max_tokens": res["max_tokens"],
                                                          "temperature": res["temperature"]})
        warn = bench_gate_warning(srv, len(res["runs"]))
        payload = {"ok": True, "node": node_id, "profile": res["profile"],
                   "conditions": {"prompt_hash": res["prompt_hash"], "max_tokens": res["max_tokens"],
                                  "temperature": res["temperature"]},
                   "count": len(res["runs"]), "runs": res["runs"],
                   "stored": len(stored), "best": best.get("rows") or [],
                   "comparable": best.get("comparable", True),
                   "not_comparable": res.get("not_comparable"),
                   "message_key": res.get("message_key"),
                   "warning_key": warn["key"] if warn else None,
                   "warning_params": warn["params"] if warn else None,
                   # Only the agentic profile carries these (N per round, aggregate tok/s per round); a
                   # sequential result has neither, they stay None and the client tolerates their absence.
                   "concurrency": res.get("concurrency"),
                   "rounds": res.get("rounds")}
        if refused:
            payload["refused"] = refused
        with BENCH_LOCK:
            if node_id in BENCH_ACTIVE:
                BENCH_ACTIVE[node_id]["runs"] = len(res["runs"])
        return 200, payload
    except Exception as ex:
        log_error(f"bench run {node_id}: {type(ex).__name__}: {ex}")
        return 500, {"ok": False, "errors": [M("bench.failed", e=f"{type(ex).__name__}: {ex}")]}
    finally:
        with BENCH_LOCK:
            BENCH_ACTIVE.pop(node_id, None)


def _cond_text(c):
    """Conditions of a series as one short line (prompt_hash/max_tokens/temperature) for a refusal text."""
    if not isinstance(c, dict):
        return "?"
    return f'{c.get("prompt_hash")}/{c.get("max_tokens")}/{c.get("temperature")}'


def bench_csv(rows, columns):
    """CSV with an English header and raw numbers, no formatting: this is the file that is compared
    across machines. None stays an empty field instead of becoming 0. Values are quoted by the stdlib csv
    writer, so an error text with a comma stays one field (a plain join would split the row)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(columns)
    for r in rows:
        w.writerow(["" if r.get(c) is None else str(r.get(c)) for c in columns])
    return buf.getvalue()


# -------------------------------------------------- S2: std-v1 suite runs (measurement lives in suite.py)
# suite.py measures; this section is the runner and the writer, the same split as bench.py in B1. The claim
# rules are bench_run's: one run per host at a time, so a suite run and a plain benchmark cannot overlap on
# the same machine (they share the GPU, and a run next to another run measures the neighbour). The request
# answers 202 and the run continues in a background thread, so every shared job dict is only touched under
# SUITE_LOCK and every reader copies what it returns out of the lock - a job dict the run thread is mutating
# is never serialised while it is being mutated.
SUITE_LOCK = threading.Lock()
SUITE_JOBS = {}     # job id -> job dict. A map that holds state over time needs a bound: finished jobs are
                    # dropped from the oldest end (suite_prune_jobs), a running job is never dropped.
SUITE_MAX_JOBS = 40
SUITE_MINER_WAIT_S = 30      # gate ON: how long to wait for the gate's own pause before running anyway
SUITE_BUDGET_DEFAULT, SUITE_BUDGET_MIN, SUITE_BUDGET_MAX = 300, 60, 1800


def suite_flag(v):
    """A request flag: the extended flag is a query parameter, so only an explicit true counts. An empty
    value is not an error, it is "not set" (the core set), and "0" stays false."""
    return str(v if v is not None else "").strip().lower() in ("1", "true", "yes", "on")


def suite_budget(q, body=None):
    """Time budget of a request in seconds, clamped to 60..1800, default 300. A missing or unparseable value
    falls back to the default instead of being trusted (the same rule as bench_cfg() against a hand-set
    value); a value outside the range is clamped, not silently accepted - this is the number the measurement
    will stop at, so an out-of-range budget must not decide the run.
    Both places are read: the route documents the query form, and the JSON body form is what the page sends."""
    raw = (body or {}).get("budget")
    if raw is None:
        raw = query_params(q).get("budget") if q else None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return SUITE_BUDGET_DEFAULT
    return min(SUITE_BUDGET_MAX, max(SUITE_BUDGET_MIN, v))


def suite_test_names(extended):
    """The tests a request runs: core only, or core plus extended. For core the answer is None, so suite.py's
    own default decides - this reader does not know the shape of the definition table and does not guess it.
    For extended the names come from suite.TESTS in the order suite.py defines them, keeping entries whose `set`
    is core or extended. If the shape is neither a dict of definitions nor a list of definition dicts, the
    answer is None and the run stays on the core set instead of inventing an order - the response then says the
    extended request could not be resolved. Nothing is invented here.
    A request that asks for extended and gets None is not silently narrowed: the caller keeps the flag and the
    status payload reports what was actually run."""
    if suite is None or not extended:
        return None
    defs = getattr(suite, "TESTS", None)
    if isinstance(defs, dict):
        names = [k for k, d in defs.items() if isinstance(d, dict) and d.get("set") in ("core", "extended")]
    elif isinstance(defs, list):
        names = [d.get("test") for d in defs if isinstance(d, dict) and d.get("set") in ("core", "extended")]
    else:
        return None
    return names or None


def suite_hash_now():
    """Today's suite_hash, through suite.py: the definitions live there, so the store filter and the client
    read the same hash the measurement produces. None when suite.py is missing or the hash cannot be built -
    the read route then answers its reason instead of returning rows of an unknown hash."""
    if suite is None:
        return None
    try:
        return suite.suite_hash(suite.TESTS)
    except Exception as ex:
        log_error(f"suite_hash: {type(ex).__name__}: {ex}")
        return None


def suite_prune_jobs():
    """Bound for the job map, called on every new run: drop the oldest finished jobs. A running job is never
    dropped, so a client that polls the status of a live run still sees it."""
    with SUITE_LOCK:
        if len(SUITE_JOBS) <= SUITE_MAX_JOBS:
            return len(SUITE_JOBS)
        finished = sorted((j for j in SUITE_JOBS.values() if not j.get("running")),
                          key=lambda j: j.get("ended") or j.get("started") or 0)
        for j in finished[:len(SUITE_JOBS) - SUITE_MAX_JOBS]:
            SUITE_JOBS.pop(j["job"], None)
        return len(SUITE_JOBS)


def suite_job_for(node_id, job_id=None):
    """One job as a plain dict copy: by id when given, otherwise the newest job of that node. The copy leaves
    the lock, not the live dict, so the run thread and the reader never touch the same object."""
    with SUITE_LOCK:
        if job_id:
            j = SUITE_JOBS.get(str(job_id))
        else:
            jobs = [j for j in SUITE_JOBS.values() if j.get("node") == node_id]
            j = max(jobs, key=lambda x: x.get("started") or 0) if jobs else None
        return dict(j) if j else None


def suite_progress(job_id, p):
    """The progress callback suite.py calls after every test (progress may be None). It runs in the run thread,
    so the write goes through the lock and only a copy of the dict is stored - the seam may reuse one dict."""
    with SUITE_LOCK:
        job = SUITE_JOBS.get(job_id)
        if job is not None:
            job["progress"] = dict(p) if isinstance(p, dict) else {}


def suite_miner_refresh(host):
    """Synchronous status read for one miner (seam, so a test replaces it - no ssh in tests)."""
    miner_refresh(host)


def suite_miner_source(host):
    """Where the runner reads the miner state from: the existing miner cache through miner_status(), which
    refreshes a stale entry in the background, so the wait window has something to wait on. Seam, so a test
    replaces it and nothing is polled or ssh'd. Nothing here starts or stops a miner: the action path is
    gate._act, and miner control belongs to the dashboard."""
    return dict((miner_status().get(host) or {}))


def suite_miner_prepare(host, wait_s=None):
    """Miner state at the start of one suite run. Returns (state, acted, note).

    state is "paused" | "running" | "none":
      - "none": no miner configured for this host, the miner is disabled, or a configured miner is neither
        running nor paused (stopped by hand) - nothing on that host draws power during the run. The note says
        which of these it is.
      - "paused": the miner is paused when the first test starts, by the gate or by this run.
      - "running": a configured miner is still running when the first test starts (the gate is on but did not
        pause inside the wait window, or the pause here failed).

    gate ON: nothing is acted on here - the gate pauses by itself when the engine goes busy, and acting on the
    miner outside the gate would make the gate own a miner it did not pause. Wait up to SUITE_MINER_WAIT_S for
    the cache to report paused, then continue with what is true. A gate that does not pause in that window is
    reported, not forced.
    gate OFF and the miner running: pause it with gate._act(host, mcfg, pause=True) before the first test.
    `acted` is True only when this call really paused it, so the caller resumes exactly what it paused: a failed
    pause or a miner someone else stopped is not resumed here.

    A failed pause is recorded with its cause and the suite still runs - the result is then measured next to a
    running miner, and the stored row says so. Nothing is estimated: a state that is not known is not treated as
    "not paused".
    """
    mcfg = (CFG.get("miners") or {}).get(host)
    if not mcfg:
        return "none", False, "no miner config for this host"
    if mcfg.get("enabled") is False:
        return "none", False, "miner disabled in config"
    st = suite_miner_source(host)
    if not st.get("at"):
        # Never polled yet (the cache fills lazily after a start): an empty entry is no state. Read it once now,
        # synchronously - the live run right after a restart read {} as "not running" and measured next to a
        # mining GPU.
        suite_miner_refresh(host)
        st = suite_miner_source(host)
    if not st.get("at") or (st.get("running") is None and not st.get("paused")):
        # still unknown (ssh failed, no answer): nothing is acted on - pausing could stop a miner that was off,
        # and resuming it later would start it against the operator's decision. Recorded as unknown.
        return "unknown", False, "miner state unknown - not paused"
    if not st.get("running") and not st.get("paused"):
        return "none", False, "miner configured but not running"
    g = gate_cfg(CFG)
    if not g["enabled"] and st.get("paused"):
        # gate off and already paused by someone else (an operator): not ours, so finally must not resume it
        return "paused", False, "already paused before the run"
    if g["enabled"]:
        # the gate decides per host in the sampler round; the first test makes the engine busy, so the pause
        # can only arrive after that round. Waiting is the only correct action here - pausing by hand would
        # make the gate claim a miner it never paused.
        # wait_s is what a test passes to skip the wait; production uses the constant. Same deadline rule,
        # so the test exercises the real branch instead of a different one.
        deadline = time.time() + (SUITE_MINER_WAIT_S if wait_s is None else wait_s)
        while not st.get("paused"):
            if time.time() >= deadline:
                return "running", False, "gate on, not paused within the wait window"
            time.sleep(1)
            st = suite_miner_source(host)
        return "paused", False, "paused by the gate"
    if gate is None:
        return ("running", False, "gate.py missing - cannot pause the miner")
    ok, note = gate._act(host, mcfg, pause=True)
    if not ok:
        # recorded with its cause; the suite runs anyway, so the number is comparable and the condition next
        # to it is visible
        return "running", False, f"pause failed: {note}"
    return "paused", True, "paused for the suite run"


def suite_live_power(node_id):
    """Fallback when no sample exists for a test window: the GPU power the live collect has for that node.
    This is the last known value, not a measurement of the test window, so the caller stores the origin as
    "live_collect" - where a number came from has to stay visible. None when the node reports no GPU data.
    Seam, so a test replaces it and no collection runs in a test."""
    try:
        d = collect_all()
        node = next((x for x in (d.get("nodes") or []) if x.get("id") == node_id), None)
        gpus = (node or {}).get("gpus") or []
        return num((gpus[0] or {}).get("power")) if gpus else None
    except Exception as ex:
        log_error(f"suite live power {node_id}: {type(ex).__name__}: {ex}")
        return None


def suite_power(node_id, test):
    """(power_w, power_reason) for one test: the average GPU power of the host inside that test's own window
    (t_start..t_end), read from the stored samples; the live collect only when nothing is stored there.
    Nothing is guessed - no samples and no live value is (None, reason), and the reason says which of the two
    it is, so the reader can tell "no samples", "this node reports no GPU metric" and "the caller supplied
    nothing" apart. The reason strings are store.py's constants (the S2 block), never re-typed here.
    store is guaranteed: the run route refuses with 503 when store.py is missing, so a reason can always be
    written here."""
    avg, n_key, n_any = store.power_average(node_id, test.get("t_start") or 0, test.get("t_end") or 0)
    if avg is not None:
        return avg, None
    live = suite_live_power(node_id)
    if live is not None:
        return live, store.POWER_LIVE
    if n_any == 0:
        return None, store.POWER_NO_SAMPLES
    if n_key == 0:
        return None, store.POWER_NO_GPU_DATA
    return None, store.POWER_NO_SAMPLES   # rows of the key exist but none is a usable number


def suite_spawn(job_id):
    """Start one run. Seam: the production path starts the daemon thread, a test replaces this function with a
    direct call so the run is deterministic and no thread is left running after the test."""
    threading.Thread(target=suite_run_job, args=(job_id,), daemon=True).start()


def suite_start(node_id, extended=False, q="", body=None):
    """Claim the host slot and start one suite run in a background thread. Same rules as bench_run: one run
    per host at a time, a request for a host that already has an active run is 429 with bench.busy - a plain
    benchmark run blocks a suite run and the other way round, because both measure the same GPU.
    Returns (code, payload); the 202 payload is the one the route documents: {"ok", "node", "job"}.
    The slot is claimed here and released when the run finishes, not when this request answers, because the
    run is longer than the request."""
    if store is None or suite is None:
        return 503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py or suite.py missing")]}
    if not bench_cfg()["enabled"]:
        # Disabled in config: no run, nothing measured, nothing stored - the same refusal shape as the other
        # bench routes, so the client shows one message key for it.
        return 403, {"ok": False, "node": node_id, "message_key": "bench.disabled", "errors": [M("bench.disabled")]}
    node_id = str(node_id or "").strip()[:120]
    if not node_id:
        return 400, {"ok": False, "message_key": "suite.no_node", "errors": [M("suite.no_node")],
                     "nodes": store.suite_nodes()}
    budget = suite_budget(q, body)
    blocked = bench_claim(node_id, suite.SUITE)
    if blocked:
        return 429, {"ok": False, "node": node_id, "busy": True, "message_key": "bench.busy",
                     "errors": [M("bench.busy")], "active": blocked}
    job_id = secrets.token_hex(8)
    with SUITE_LOCK:
        SUITE_JOBS[job_id] = {"job": job_id, "node": node_id, "host": bench_host(node_id),
                              "suite": suite.SUITE, "extended": bool(extended),
                              "budget_s": budget, "started": time.time(), "running": True,
                              "progress": None, "result": None, "miner": None, "miner_note": None,
                              "error": None, "stored": None}
    suite_prune_jobs()
    try:
        suite_spawn(job_id)
    except Exception as ex:
        # The run never began: release the slot here, otherwise the host stays blocked for the process.
        log_error(f"suite start {node_id}: {type(ex).__name__}: {ex}")
        with BENCH_LOCK:
            BENCH_ACTIVE.pop(node_id, None)
        with SUITE_LOCK:
            j = SUITE_JOBS.get(job_id)
            if j:
                j["running"] = False
                j["error"] = f"{type(ex).__name__}: {ex}"
        return 500, {"ok": False, "node": node_id, "errors": [M("suite.failed", e=f"{type(ex).__name__}: {ex}")]}
    return 202, {"ok": True, "node": node_id, "job": job_id, "suite": suite.SUITE,
                 "budget_s": budget, "extended": bool(extended)}


def suite_run_job(job_id):
    """Body of one suite run in a background thread. The slot claimed by the request is held until the run
    finishes and released in `finally` - the same rule as bench_run, so a second request for that host gets
    429 while the suite is running. The miner is never left paused: whatever this function paused is resumed
    in `finally`, and the release is attempted even when the run itself fails.
    Only the seam contract of suite.py is used here; nothing is measured in this function."""
    with SUITE_LOCK:
        job = SUITE_JOBS.get(job_id)
    if job is None:
        return
    node_id, host = job["node"], job["host"]
    paused_by_run = False
    mcfg = (CFG.get("miners") or {}).get(host)
    try:
        srv = bench_resolve(node_id)
        if not srv:
            with SUITE_LOCK:
                job["error"] = "engine not found for this node id"
            return
        state, acted, note = suite_miner_prepare(host)
        paused_by_run = acted
        with SUITE_LOCK:
            job["miner"], job["miner_note"] = state, note
        res = suite.run_suite(srv, bench_in_flight, tests=suite_test_names(job["extended"]),
                              timeout=bench_cfg()["timeout_s"],
                              progress=lambda p: suite_progress(job_id, p),
                              budget_s=job["budget_s"])
        # Power per test, from the samples of that test's own window (or the live collect). The store keeps
        # the value and its reason; nothing here estimates a power.
        # a skipped or refused test sent no request: its power is "not run", not "no samples"
        power = {str(t.get("test") or ""): (suite_power(node_id, t) if t.get("status") == "ok" else (None, "not_run"))
                 for t in (res.get("tests") or [])}
        # miner is not part of run_suite's shape: the runner adds it to the result before recording, so the
        # store can keep the condition the run was measured under. A result that already carries it (the seam
        # may grow the field later) is not overwritten here.
        if res.get("miner") is None:            # a key present but empty must not hide the job's own state
            res["miner"] = job["miner"]
        stored = store.record_suite(res, power=power)
        with SUITE_LOCK:
            job["result"], job["stored"] = res, stored
    except Exception as ex:
        log_error(f"suite run {node_id}: {type(ex).__name__}: {ex}")
        with SUITE_LOCK:
            job["error"] = f"{type(ex).__name__}: {ex}"
    finally:
        with SUITE_LOCK:
            job["ended"] = time.time()
            job["running"] = False
        if paused_by_run and gate is not None and mcfg:
            ok, note = gate._act(host, mcfg, pause=False)
            with SUITE_LOCK:
                job["miner_resumed"] = bool(ok)
                job["miner_note"] = note or job.get("miner_note")
            if not ok:
                # never leave the miner paused: this is the line that reports it when the resume failed
                log_error(f"suite miner resume {host}: {note}")
        with BENCH_LOCK:
            BENCH_ACTIVE.pop(node_id, None)


def suite_status(node_id, job_id=None):
    """GET payload for one node: running, progress, result. The job is read under the lock and a copy is
    returned, so a run that writes its progress at the same moment is not serialised while it is mutated."""
    if suite is None:
        return 503, {"ok": False, "errors": [M("hist.storage_error", msg="suite.py missing")]}
    j = suite_job_for(node_id, job_id)
    if j is None:
        return 200, {"ok": True, "node": node_id, "job": None, "running": False,
                     "progress": None, "result": None, "message_key": "suite.no_data"}
    return 200, {"ok": True, "node": j["node"], "job": j["job"], "running": bool(j.get("running")),
                 "progress": dict(j.get("progress") or {}) if j.get("progress") else None,
                 "result": j.get("result"), "miner": j.get("miner"), "miner_note": j.get("miner_note"),
                 **({"miner_resumed": j["miner_resumed"]} if j.get("miner_resumed") is not None else {}),
                 "error": j.get("error"), "stored": j.get("stored")}


def suite_compare_payload(rng, max_rows=None):
    """Compare payload for one range: only rows of today's suite_hash, the same rule as bench_current() -
    a stored run measured under an older definition table is not mixed into the comparison."""
    if store is None or suite is None:
        return 503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py or suite.py missing")]}
    sh = suite_hash_now()
    if not sh:
        return 503, {"ok": False, "errors": [M("hist.storage_error", msg="suite_hash failed")]}
    # the route calls this without a row cap; None reached int() in store.suite_nodes and every compare was a 503
    # at least 200: a small bench.max_rows (it can be 1) must not cut the comparison below one row per test
    max_rows = max(200, int(max_rows or bench_cfg()["max_rows"]))
    try:
        rows = store.suite_compare(HIST_RANGES.get(rng, 3600), sh, max_rows)
    except Exception as ex:
        log_error(f"suite compare: {type(ex).__name__}: {ex}")
        return 503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")],
                     "message_key": "hist.storage_error"}
    return 200, {"ok": True, "range": rng, "rows": rows, "suite": suite.SUITE, "suite_hash": sh,
                 "nodes": store.suite_nodes(max_rows),
                 "message_key": None if rows else "suite.no_data"}



# ---------------------------------------------------------------- Miner (SRBMiner)
import subprocess
SHOT_LOCK = threading.Lock()   # only one headless Chrome at a time

MINER = {}             # host -> status
MINER_LOCK = threading.Lock()
MINER_BUSY = set()     # hosts with a refresh/action in progress
MINER_SHARES = {}      # host -> last accepted/total share counters, for the per-poll delta


def _share_count(v):
    """The share counter as an int, or None when the API sent something unusable. A string version must
    not raise out of the poll path: the caller sits inside miner_refresh's try, and one bad counter would
    turn the whole status into available=False - a data shape becoming an error state."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def miner_share_delta(host, shares):
    """Shares accepted since the previous status poll. None when nothing is known yet - the first poll is a
    baseline, not evidence of mining, and a counter that never moves must not be filled with 0. A restart
    resets the counters, so the delta after a restart is negative: that is reported as unknown, not as proof
    that shares were lost."""
    cur = _share_count((shares or {}).get("accepted"))
    if cur is None:
        return None
    now = time.time()
    old = MINER_SHARES.get(host) or {}
    prev = _share_count(old.get("accepted"))
    d = None if prev is None else cur - prev
    # grew_at: the last poll where the counter went up; the first poll and a restart (counter fell) start a new
    # baseline at "now", so the age measures how long the miner has gone without a share since we know it
    grew_at = now if (prev is None or d is None or d != 0) else old.get("grew_at", now)
    MINER_SHARES[host] = {"accepted": cur, "at": now, "grew_at": grew_at}
    if prev is None:
        return None
    return d if d >= 0 else None


def miner_share_age(host):
    """Seconds since the share counter last grew (or since the baseline). None when nothing is known."""
    e = MINER_SHARES.get(host)
    return None if not e or e.get("grew_at") is None else max(0.0, time.time() - e["grew_at"])


def _miner_run(host, cfg, what):
    """Run a command: systemd locally (polkit rule), otherwise via SSH key. Returns (rc, stdout)."""
    if cfg["kind"] == "systemd":
        if what == "status":
            try:
                with urllib.request.urlopen(cfg.get("api", "http://127.0.0.1:21550/"), timeout=3) as r:
                    return 0, r.read().decode("utf-8", "replace")
            except Exception:
                return 1, ""
        if what == "start":   # frozen by miner-gate? thaw first
            # the same rule as the SIGSTOP check: the name comes from the config, not one hard-coded
            # name. Without a configured name there is no thaw here - guessing a process name and
            # sending signals to it would be the one thing this rule was built to avoid.
            name = cfg.get("process")
            if name:
                subprocess.run(["pkill", "-CONT", "-x", name], capture_output=True)
        # sudo -n: sudoers entry /etc/sudoers.d/miner-dashboard; if missing, fail instead of
        # asking for a password on the desktop (as polkit would)
        r = subprocess.run(["sudo", "-n", "/usr/bin/systemctl", what, cfg["unit"]], capture_output=True, text=True,
                           timeout=30)
        return r.returncode, r.stdout + r.stderr
    key = cfg.get("key", "")
    key = str(ROOT / key) if key and not key.startswith("/") else key
    cmd = ["ssh", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
           "-o", "StrictHostKeyChecking=accept-new", f'{cfg.get("user", "user")}@{host}', cfg[what]]
    r = subprocess.run(cmd, capture_output=True, timeout=30)
    return r.returncode, r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")


def _miner_parse(out):
    i = out.find("{")
    if i < 0:
        return None
    try:
        d = json.loads(out[i:out.rfind("}") + 1])
    except Exception:
        return None
    a = (d.get("algorithms") or [{}])[0]
    hr = a.get("hashrate") or {}
    return {"running": True, "algo": a.get("name"), "hashrate": hr.get("1min") or hr.get("now"),
            "hashrate_5m": hr.get("5min"), "shares": a.get("shares"),
            "pool": (a.get("pool") or {}).get("pool"), "latency": (a.get("pool") or {}).get("latency"),
            "uptime": d.get("mining_time"), "rig": d.get("rig_name"), "version": d.get("miner_version"),
            "gpus": [{"model": g.get("model"), "temp": g.get("temperature"), "power": g.get("asic_power"),
                      "fan": g.get("fan_speed_percent")} for g in d.get("gpu_devices") or []]}


class _MinerUnreachable(Exception):
    """ssh itself failed (rc 255): the miner's state is unknown, not off."""


def miner_refresh(host):
    cfg = (CFG.get("miners") or {}).get(host)
    if not cfg:
        # a host removed from the config: its share memory goes too, so the map is bounded by the config
        MINER_SHARES.pop(host, None)
        return
    if cfg.get("enabled") is False:
        st = {"available": False, "note": cfg.get("note") or "deaktiviert", **({} if cfg.get("note") else {"note_code": "miner.disabled"})}
    else:
        try:
            rc, out = _miner_run(host, cfg, "status")
            if cfg["kind"] != "systemd" and rc == 255:
                # rc 255 is ssh's own failure (connection refused, timeout, key rejected). Its error text is a
                # non-empty answer without the process name, which the listing rule below would read as "off";
                # a network blip is an unknown state (stale), not a stopped miner. curl's own rc (7 = API down)
                # is still read as before, because then the listing did answer.
                raise _MinerUnreachable(out.strip()[-120:])
            p = _miner_parse(out)
            st = {"available": True, **(p or {"running": False})}
            # An empty answer is not a miner state: rc=0 with no body comes from the API path returning ""
            # when the request fails, so "available" here would only mean "the call did not throw". A JSON
            # body that contains no algorithm block is also not proof of mining - both keep running unset.
            if not out.strip() or not p:
                st["running"] = None
                st["note_code"] = "miner.no_answer"
            else:
                d = miner_share_delta(host, p.get("shares"))
                if d is not None:
                    st["shares_delta"] = d
                age = miner_share_age(host)
                if age is not None:
                    st["share_age_s"] = round(age, 1)
            # process running, API not up yet (SRBMiner needs a few seconds to start)
            # the process listing proves the process exists, not that it mines: with the API silent this
            # is the starting state (health gives no verdict on a transition), never a running verdict
            if not p and cfg.get("process") and cfg["process"].lower() in out.lower():
                st.update(starting=True)
            elif not p and cfg.get("process") and out.strip() and cfg["kind"] != "systemd":
                # The process listing answered and the configured process is not in it: that is a known
                # state (off), not an unknown one - "status answer empty" would name the wrong cause.
                st["running"] = False
                st.pop("note_code", None)
            if cfg["kind"] == "systemd":
                r = subprocess.run(["systemctl", "is-active", cfg["unit"]], capture_output=True, text=True)
                st["service"] = r.stdout.strip()
                # The unit alone is weaker evidence than the miner's own answer: an active unit with a silent
                # API means "starting", not "running" - health treats starting as a transition and gives no
                # verdict, and the UI says starting instead of showing the running line with no data.
                if st["service"] in ("active", "activating") and not p:
                    st["running"] = True
                    st["starting"] = True
                elif st["service"] in ("inactive", "failed") and not p:
                    # The unit is stopped and the API is silent: a known state (off), not "unknown" - the same rule
                    # as a process listing without the process on an ssh host. Read live as unknown on .76.
                    st["running"] = False
                    st.pop("note_code", None)
                # miner-gate freezes the miner via SIGSTOP (unit stays 'active'): report as paused.
                # The process name comes from the config, not from one hard-coded name: a machine running a
                # differently named miner (here pearlminer under pearl-miner.service) was read as running even
                # while frozen, because ps -C only matched SRBMiner-MULTI. When no name is configured nothing
                # is guessed: paused stays None and the reader says the process state is unknown.
                name = cfg.get("process") or ""
                if name:
                    r = subprocess.run(["ps", "-o", "stat=", "-C", name], capture_output=True, text=True)
                    stat = r.stdout.strip()
                    if stat.startswith("T"):
                        st.update(running=False, paused=True, paused_by="process:" + name)
                    elif stat:
                        st["process_state"] = stat.split()[0]
        except _MinerUnreachable as ex:
            log_error(f"miner {host}: ssh failed: {ex}")
            st = {"available": False, "note_code": "miner.ssh_failed"}
        except Exception as ex:
            log_error(f"miner {host}: {type(ex).__name__}: {ex}")
            st = {"available": False, "note": f"{type(ex).__name__}: {ex}"}
    if gate is not None and gate.paused_by_gate(host) and st.get("running") is not True:
        # stopped or frozen by the gate on purpose: a state, not an error (health shows "paused", no alarm)
        st.update(running=False, paused=True, paused_by="gate")
    st["at"] = time.time()
    with MINER_LOCK:
        # "detected": the miner gave a usable status at least once since start (running, paused or starting).
        # Sticky on purpose: one ssh blip must not make the miner UI disappear and come back. A disabled or never
        # reachable miner stays undetected, and the UI hides everything miner-related until one is detected.
        seen = bool(MINER.get(host, {}).get("detected")) or (
            st.get("available") is True and (st.get("running") is not None or st.get("paused") or st.get("starting")))
        MINER[host] = {**st, "detected": seen, "pending": MINER.get(host, {}).get("pending")}
        MINER_BUSY.discard(host)


def miner_status():
    """Return the cache, refresh stale entries in the background (SSH takes ~0.5-1 s)."""
    now = time.time()
    for host in CFG.get("miners") or {}:
        with MINER_LOCK:
            st = MINER.get(host)
            stale = not st or now - st.get("at", 0) > 8
            if stale and host not in MINER_BUSY:
                MINER_BUSY.add(host)
                threading.Thread(target=miner_refresh, args=(host,), daemon=True).start()
    with MINER_LOCK:
        return {h: v for h, v in MINER.items() if h in (CFG.get("miners") or {})}


def miner_action(host, action):
    cfg = (CFG.get("miners") or {}).get(host)
    if not cfg or action not in ("start", "stop", "status"):
        return False, M("srv.unknown_miner")
    # 'paused' is a real state here: the miner process can be frozen by SIGSTOP while the unit is
    # still active. gate needs to tell that apart from 'stopped', so it is reported explicitly.
    def st():
        with MINER_LOCK:
            return dict(MINER.get(host, {}))
    if action == "status":                       # read-only: never a state change, always 200
        miner_refresh(host)
        return True, st()
    if cfg.get("enabled") is False:
        return False, cfg.get("note") or M("miner.disabled")
    with MINER_LOCK:
        MINER.setdefault(host, {})["pending"] = action
    if gate is not None:
        gate.forget(host)                  # a hand switch wins over the gate (no resume/re-pause against it)
    try:
        rc, out = _miner_run(host, cfg, action)
    except Exception as ex:
        rc, out = 1, str(ex)
        log_error(f"miner {host} {action}: {type(ex).__name__}: {ex}")
    want = action == "start"
    for _ in range(15 if want else 6):                       # up to 30 s (start) or 12 s (stop)
        time.sleep(2)
        miner_refresh(host)
        with MINER_LOCK:
            if bool(MINER[host].get("running")) == want:
                break
    with MINER_LOCK:
        MINER[host]["pending"] = None
    ok = st().get("running") == (action == "start")
    if not ok:
        log_error(f"miner {host} {action} failed: rc={rc} {out.strip()[-200:]}")
    return ok, ("" if ok else f"rc={rc} {out.strip()[-300:]}")



def modes_cfg():
    """The validated "modes" block of the config file ({} when absent or modes.py is missing)."""
    if modes is None or not CFG.get("modes"):
        return {}
    clean, errs = modes.validate(CFG.get("modes"))
    if errs:
        log_error(f"modes config: {errs}")
    return clean
def mode_target_busy(host):
    """Any node of this machine with work in flight or queued: a mode switch would kill it.
    Read from the collector's last snapshot (COLLECT_LOCK) - a long prompt keeps in_flight at 1 for its
    whole read and answer, an idle machine has 0/0. Offline nodes never block: there is nothing to kill."""
    with COLLECT_LOCK:
        snap = COLLECT["data"] or {}
    for n in snap.get("nodes") or []:
        if n.get("host") != host or not n.get("online"):
            continue
        t = n.get("totals") or {}
        if (num(t.get("in_flight"), 0) or 0) > 0 or (num(t.get("queued"), 0) or 0) > 0:
            return True
    return False



# ---------------------------------------------------------------- Login (for the Cloudflare tunnel)
import hashlib
import hmac
from http.cookies import SimpleCookie

FAILS = {}          # client -> [timestamps]
FAIL_LOCK = threading.Lock()
TUNNEL_URL_FILE = ROOT / "tunnel.url"


def _sign(user, exp):
    msg = f"{user}|{exp}".encode()
    return hmac.new(bytes.fromhex(CFG["auth"]["secret"]), msg, hashlib.sha256).hexdigest()


def make_session(user):
    exp = int(time.time() + 3600 * CFG["auth"].get("session_h", 168))
    return f"{user}|{exp}|{_sign(user, exp)}"


def check_session(val):
    try:
        user, exp, sig = val.split("|")
        return (hmac.compare_digest(sig, _sign(user, int(exp))) and int(exp) > time.time()
                and user == CFG["auth"]["user"])
    except Exception:
        return False


def check_password(user, pw):
    a = CFG["auth"]
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(a["salt"]), int(a["iterations"])).hex()
    return hmac.compare_digest(h, a["hash"]) and hmac.compare_digest(user.encode(), a["user"].encode())


def locked(client):
    now = time.time()
    with FAIL_LOCK:
        f = [t for t in FAILS.get(client, []) if now - t < 600]
        FAILS[client] = f
        return len(f) >= 5          # 5 failed attempts in 10 min -> locked


def fail(client):
    with FAIL_LOCK:
        FAILS.setdefault(client, []).append(time.time())


LOGIN_HTML = """<!doctype html><html lang="%LANG%"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%T:login.title%</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#19191d;color:#ececf1;font:14px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
form{background:#222227;border:1px solid #2e2e35;border-radius:16px;padding:28px;width:min(340px,90vw);display:grid;gap:12px}
h1{margin:0 0 4px;font-size:18px;font-weight:600} input{background:#1b1b20;border:1px solid #3d3d46;border-radius:8px;color:#ececf1;padding:9px 11px;font-size:14px}
input:focus{outline:none;border-color:#8b7cff} button{background:#8b7cff;color:#0b0c18;border:0;border-radius:999px;padding:9px;font-weight:600;font-size:14px;cursor:pointer}
.e{color:#fb7185;font-size:13px;min-height:1em} .l{text-align:center;font-size:12px} .l a{color:#9d9daa;margin:0 6px}</style></head><body>
<form method="post" action="login"><h1>%T:app.title%</h1>
<input name="user" placeholder="%T:login.user%" autocomplete="username" autofocus required>
<input name="password" type="password" placeholder="%T:login.password%" autocomplete="current-password" required>
<div class="e">%ERR%</div><button>%T:login.submit%</button><div class="l">%LANGS%</div></form></body></html>"""


def mask(k):
    k = str(k)
    return "•" * max(0, min(len(k), 12) - 2) + k[-2:] if len(k) > 2 else "•" * len(k)


def public_config():
    c = json.loads(json.dumps(CFG))
    c["keys"] = [{"index": i, "mask": mask(k)} for i, k in enumerate(CFG.get("keys") or [])]
    c.pop("auth", None)
    c.pop("miners", None)
    # GPU modes: one command line per field for the config page; the request handler blanks the commands
    # through the tunnel (_pubcfg), where they are neither shown nor editable.
    c.pop("modes", None)
    if modes is not None:
        c["modes"] = modes.to_form(modes_cfg())
    with MINER_LOCK:
        conf = CFG.get("miners") or {}
        c["miners_detected"] = sum(1 for h, m in MINER.items() if m.get("detected") and h in conf)
    c["allowed_hosts"] = list(CFG.get("allowed_hosts") or [])
    # all known third-party engines with default ports (for the config step "Other engines")
    c["engine_catalog"] = [{"id": k, "name": engines.DEFAULTS[k][0], "ports": engines.PORTS[k]} for k in engines.ORDER]
    c.setdefault("engines", {})
    # derived hardware labels per host, so an empty override field can show what "automatic" means right now
    with LABELS_LOCK:
        c["labels_auto"] = {h: dict(v) for h, v in LABELS_AUTO.items()}
    c["rev"] = config_rev()
    return c


def config_rev():
    """Version of config.json - the config page sends it back on save (guards against stale tabs)."""
    import hashlib as _hl
    return _hl.sha256(CFG_PATH.read_bytes()).hexdigest()[:16]


EXPORT_VERSION = 1


def export_config(secrets):
    """Configuration as a file. Without secrets: no API keys, no login (password hash/secret).
    SSH keys themselves are never included, only their paths."""
    c = json.loads(json.dumps(CFG))
    if not secrets:
        c["keys"] = []
        c.pop("auth", None)
    c = {"_export": {"version": EXPORT_VERSION, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "secrets": bool(secrets), "source": "cluster-dashboard"}, **c}
    return c


def check_miners(miners):
    """Validate miner entries (they run commands - allow only known forms)."""
    import re
    out, err = {}, []
    if not isinstance(miners, dict):
        return {}, [M("srv.miners_obj")]
    for host, m in miners.items():
        if not isinstance(m, dict):
            err.append(M("srv.miner_obj", host=host)); continue
        kind = m.get("kind")
        if kind == "systemd":
            if not re.fullmatch(r"[\w@.-]+\.service", str(m.get("unit", ""))):
                err.append(M("srv.miner_unit", host=host)); continue
        elif kind == "ssh":
            miss = [k for k in ("user", "start", "stop", "status") if not str(m.get(k, "")).strip()]
            if miss:
                err.append(M("srv.miner_missing", host=host, fields=", ".join(miss))); continue
        else:
            err.append(M("srv.miner_kind", host=host)); continue
        out[str(host)] = m
    return out, err


def import_config(data, allow_privileged):
    """Apply an export file. Missing keys -> keep existing ones. Login (auth) is never imported,
    so you can't lock yourself out. Miner commands only from the LAN (not via the tunnel)."""
    if not isinstance(data, dict) or not isinstance(data.get("machines"), list):
        return False, [M("srv.no_config")], []
    notes = []
    new = {k: data.get(k, CFG.get(k)) for k in ("port", "host", "timeout_s", "poll_s", "rediscover_s",
                                                  "scan_ports", "key_files", "machines", "services", "engines",
                                                  "allowed_hosts", "alert_webhook_url", "alert_command",
                                                  "alert_debounce_s", "history", "bench", "wallet", "gate")}
    imp_keys = [k for k in data.get("keys") or [] if isinstance(k, str) and k.strip()]
    if imp_keys:
        new["keys"] = [{"value": k} for k in imp_keys]
    else:
        new["keys"] = [{"keep": i} for i in range(len(CFG.get("keys") or []))]
        notes.append(M("srv.keys_kept"))
    miners = None
    if "miners" in data:
        if allow_privileged:
            miners, merr = check_miners(data["miners"])
            if merr:
                return False, merr, []
        else:
            notes.append(M("srv.miners_tunnel"))
    mnew = None
    if "modes" in data and modes is not None:      # GPU-mode commands: like the miner commands, LAN only
        if allow_privileged:
            mnew, merr = modes.validate(data["modes"])
            if merr:
                return False, [M(k, **p) for k, p in merr], []
        else:
            notes.append(M("mode.tunnel"))
    if "auth" in data:
        notes.append(M("srv.auth_never"))
    new["machines"] = [m for m in new.get("machines") or [] if isinstance(m, dict)]
    new["services"] = {k: v for k, v in (new.get("services") or {}).items() if isinstance(v, dict)} \
        if isinstance(new.get("services"), dict) else {}
    new["key_files"] = [f for f in new.get("key_files") or [] if isinstance(f, str)]
    try:
        ok, msgs = apply_config(new, miners=miners, modes_new=mnew)
    except (TypeError, ValueError) as ex:
        return False, [M("srv.invalid_value", e=ex)], []
    return ok, msgs, notes + (msgs if ok else [])


def apply_config(new, miners=None, modes_new=None):
    """Validate, assemble keys ({"keep": i} = old key i, {"value": "..."} = new), write, reload."""
    err = []
    machines = []
    for m in new.get("machines") or []:
        host = str(m.get("host", "")).strip()
        if not host:
            continue
        # labels: optional per-resource overrides (gpu/cpu/ram), trimmed and capped; empty means automatic and is
        # not stored, so the config only carries what the user actually set
        lab = m.get("labels") if isinstance(m.get("labels"), dict) else {}
        lab = {k: str(lab.get(k) or "").strip()[:LABEL_MAX] for k in LABEL_KINDS}
        lab = {k: v for k, v in lab.items() if v}
        machines.append({"host": host, "name": str(m.get("name") or host).strip(), "role": str(m.get("role") or "").strip(),
                         **({"labels": lab} if lab else {})})
    if not machines:
        err.append(M("srv.min_machine"))
    ports = str(new.get("scan_ports", "")).replace(" ", "")
    eng = {}
    for sid, ev in (new.get("engines") or {}).items():
        if sid in engines.PORTS and isinstance(ev, dict):
            eng[sid] = {"enabled": bool(ev.get("enabled")), "ports": str(ev.get("ports", "")).replace(" ", "")}
    try:
        n = len(scan_ports({"scan_ports": ports, "engines": eng}))
        if not 0 < n <= 2000:
            err.append(M("srv.port_range"))
    except Exception:
        err.append(M("srv.port_invalid"))
    # import_config passes None for a key missing in both the file and CFG: treat it as "not set".
    _ah = new.get("allowed_hosts")
    hosts, herr = clean_allowed_hosts(_ah if _ah is not None else (CFG.get("allowed_hosts") or []))
    if herr:
        err.append(M("srv.allowed_hosts", e=herr))
    keys = []
    for k in new.get("keys") or []:
        if isinstance(k, dict) and "keep" in k and 0 <= int(k["keep"]) < len(CFG.get("keys") or []):
            keys.append(CFG["keys"][int(k["keep"])])
        elif isinstance(k, dict) and str(k.get("value", "")).strip():
            keys.append(str(k["value"]).strip())
    services = {}
    for sid, sv in (new.get("services") or {}).items():
        sid = str(sid).strip().lower()
        if sid:
            services[sid] = {"name": str(sv.get("name") or sid.title()), "color": str(sv.get("color") or "#9d9daa"),
                             "ui": str(sv.get("ui") or "/")}
    # H4 keys: webhook (http/https URL), command hook (absolute executable path, called as
    # a list - never a shell), debounce seconds 5..3600. Empty = keep/default, like before.
    webhook = str(new.get("alert_webhook_url", CFG.get("alert_webhook_url")) or "").strip()
    if webhook:
        import urllib.parse as _up
        _u = _up.urlsplit(webhook)
        if _u.scheme not in ("http", "https") or not _u.netloc:
            err.append(M("srv.alert_webhook_invalid"))
    acmd = str(new.get("alert_command", CFG.get("alert_command")) or "").strip()
    if acmd:
        _p = Path(acmd)
        if not _p.is_absolute() or not _p.is_file() or not os.access(str(_p), os.X_OK):
            err.append(M("srv.alert_command_invalid"))
    try:
        # Empty (or missing) falls back to the default, so an exported config with "" stays importable.
        _raw = new.get("alert_debounce_s", CFG.get("alert_debounce_s"))
        _raw = "" if _raw is None else str(_raw).strip()
        adeb = int(_raw) if _raw else getattr(alerts, "DEFAULT_DEBOUNCE", 120)
        if not 5 <= adeb <= 3600:
            raise ValueError
    except (TypeError, ValueError):
        err.append(M("srv.alert_debounce_invalid"))
    # H2 history block: sane bounds, missing or unparsable values fall back to the default. Unknown keys
    # are ignored (the config page does not edit this block yet), so a save cannot break the sampler.
    hist = dict(HIST_DEFAULTS)
    for k, v in (new.get("history") or CFG.get("history") or {}).items():
        if k == "enabled":
            hist[k] = bool(v)
        elif k in HIST_DEFAULTS:
            try:
                hist[k] = int(v)
            except (TypeError, ValueError):
                pass
    hist["max_points"] = min(HIST_DEFAULTS["max_points"], max(10, hist["max_points"]))
    hist["check_writes"] = max(1, min(10000, hist["check_writes"]))
    hist["retention_s"] = max(60, hist["retention_s"])
    hist["raw_retention_s"] = max(60, min(hist["retention_s"], hist["raw_retention_s"]))
    hist["p95_min_n"] = max(1, min(10000, hist["p95_min_n"]))
    # B1 bench block: enabled is a switch, not a display filter, so it is validated here and the run route
    # refuses when it is off. Same rule as history: unknown keys are ignored, unparsable values fall back.
    bench = dict(BENCH_DEFAULTS)
    for k, v in (new.get("bench") or CFG.get("bench") or {}).items():
        if k == "enabled":
            bench[k] = bool(v)
        elif k in BENCH_DEFAULTS:
            try:
                bench[k] = int(v)
            except (TypeError, ValueError):
                pass
    # The clamps are the cap on the stored value, not a fallback to the default: an out-of-range number is
    # pulled to the boundary instead of being replaced. A test that asserted "unparsable falls back to the
    # default" for max_rows was wrong - only an unparsable value keeps the default, and clamping is what makes
    # a hand-typed 99999 become 500 here. Same rule as the history block above.
    bench["max_rows"] = min(BENCH_DEFAULTS["max_rows"], max(10, bench["max_rows"]))
    bench["timeout_s"] = max(1, min(300, bench["timeout_s"]))
    # wallet block: address, pool API and coin id are validated by wallet.py (one definition of the rules);
    # an empty address is a valid value and switches the feature off, it is not an error.
    wal = new.get("wallet") if "wallet" in new else CFG.get("wallet")
    if wallet is not None:
        wal, werrs = wallet.validate(wal)
        err += [M(k) for k in werrs]
    # gate block: the switch and the resume window. Signals are only sent for a process named in the miner
    # config, so a gate entry without a process name stays readable but does nothing (reported as such).
    gt = new.get("gate") if "gate" in new else CFG.get("gate")
    if gate is not None:
        gt, gerrs = gate.validate(gt)
        err += [M(k) for k in gerrs]
    if err:
        return False, err
    restart = int(new.get("port", CFG["port"])) != CFG["port"] or str(new.get("host", CFG["host"])) != CFG["host"]
    cfg = {**CFG, "port": int(new.get("port", CFG["port"])), "host": str(new.get("host", CFG["host"])),
           "timeout_s": max(1, min(30, float(new.get("timeout_s", CFG.get("timeout_s", 4))))),
           "poll_s": max(1, min(60, float(new.get("poll_s", CFG.get("poll_s", 2))))),
           "rediscover_s": max(5, min(3600, int(new.get("rediscover_s", CFG.get("rediscover_s", 30))))),
           "scan_ports": ports, "keys": keys, "engines": eng,
           "allowed_hosts": hosts,
           "key_files": [str(f).strip() for f in new.get("key_files") or [] if str(f).strip()],
           "machines": machines, "services": services,
           "alert_webhook_url": webhook, "alert_command": acmd, "alert_debounce_s": adeb,
           "history": hist, "bench": bench, **({"wallet": wal} if wal else {}),
           **({"gate": gt} if gt else {}),
           "miners": miners if miners is not None else (CFG.get("miners") or {}),
           **({"modes": modes_new} if modes_new is not None else {}),
           **({"auth": CFG["auth"]} if CFG.get("auth") else {})}
    # CFG_PATH, not ROOT/config.json: a test run with --config must never overwrite the production
    # config (same file in production, so no change there; set_password already writes CFG_PATH).
    path = CFG_PATH
    try:   # backup contains keys + password hash -> readable by the owner only
        bak = CFG_PATH.with_name(CFG_PATH.name + ".bak")
        bak.write_text(path.read_text())
        bak.chmod(0o600)
    except Exception:
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(path)
    CFG.clear(); CFG.update(cfg)
    compile_allowed_hosts(CFG.get("allowed_hosts") or [])      # the allow list is live from now on
    with DISC_LOCK:
        DISC.clear()
    return True, ([M("srv.restart")] if restart else [])


# ---------------------------------------------------------------- Custom backgrounds (stored on the server)
BG_DIR = ROOT / "backgrounds"                                          # created on demand
BG_RE = re.compile(r"^bg-[0-9a-f]{12}\.(png|jpg|webp)$")              # server-generated names only
BG_MAX = 8 << 20                                                       # 8 MB per upload
BG_TYPE = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}


def sniff_image(data):
    """Type from the magic bytes only: PNG, JPEG, WebP. The extension follows the content, not the client."""
    if data[:4] == b"\x89PNG":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _screenshot(self, q):
        """Full page as PNG: bin/shot.mjs (headless Chrome via CDP) measures the page height in the
        rendered layout itself and captures everything. Phone: real width, all tabs stacked."""
        import shutil
        import tempfile
        import urllib.parse
        a = urllib.parse.parse_qs(q)

        def num(k, d, lo, hi):
            v = (a.get(k) or [str(d)])[0]
            return max(lo, min(hi, int(v))) if v.isdigit() else d
        w = num("w", 1600, 320, 3840)
        dpr = num("dpr", 1, 1, 3)
        stil, hide = num("stil", 0, 0, 3), num("hideip", 0, 0, 1)   # 3 = bridge theme
        mobile = 1 if w <= 640 else 0
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        node = shutil.which("node")
        if not chrome or not node:
            log_error("screenshot: chrome or node missing")
            return self._send(500, T(self._lang(), "srv.shot_missing").encode(), "text/plain; charset=utf-8")
        with SHOT_LOCK, tempfile.TemporaryDirectory(prefix="cd-shot-") as tmp:
            out = Path(tmp) / "shot.png"
            url = f"http://127.0.0.1:{CFG.get('port', 8095)}/?stil={stil}&hideip={hide}&shot=1&alle=1&kopf=1"
            try:
                r = subprocess.run([node, str(ROOT / "bin" / "shot.mjs"), url, str(w), str(dpr), str(mobile), str(out)],
                                   capture_output=True, text=True, timeout=90, env={**os.environ, "CHROME": chrome})
            except subprocess.TimeoutExpired:
                log_error("screenshot: timeout")
                return self._send(504, T(self._lang(), "srv.shot_timeout").encode(), "text/plain; charset=utf-8")
            except Exception as ex:
                log_error(f"screenshot: {type(ex).__name__}: {ex}")
                return self._send(500, T(self._lang(), "srv.shot_failed", e=str(ex)).encode(), "text/plain; charset=utf-8")
            if r.returncode or not out.is_file():
                log_error(f"screenshot failed: rc={r.returncode} {(r.stderr or '').strip()[-200:]}")
                return self._send(500, T(self._lang(), "srv.shot_failed", e=r.stderr[-300:]).encode(), "text/plain; charset=utf-8")
            body = out.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Disposition",
                         f'attachment; filename="cluster-dashboard-{time.strftime("%Y-%m-%d_%H-%M-%S")}.png"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send(self, code, body, ctype, extra=None):
        extra = extra or {}
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-cache"))
        for k, v in extra.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _log_cfg(self, what, ok):
        try:
            with open(ROOT / "config-changes.log", "a") as f:
                f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {what} ok={ok} from={self._client()}'
                        f'{" (Tunnel)" if self._via_tunnel() else ""} {self.headers.get("User-Agent", "")[:80]}\n')
        except Exception:
            pass

    def _lang(self):
        """Client language: ?lang= > cookie cd_lang > Accept-Language > English."""
        import re as _re
        codes = {l["code"] for l in i18n_langs()}
        q = query_params(self.path.partition("?")[2])
        c = SimpleCookie(self.headers.get("Cookie") or "")
        for cand in [q.get("lang"), c["cd_lang"].value if c.get("cd_lang") else None,
                     *_re.findall(r"([a-z]{2})", (self.headers.get("Accept-Language") or "").lower())]:
            if cand in codes:
                return cand
        return "en" if "en" in codes else (sorted(codes) or ["en"])[0]

    def _tr(self, x):
        if isinstance(x, (tuple, list)) and len(x) == 2 and isinstance(x[0], str) and isinstance(x[1], dict):
            return T(self._lang(), x[0], **x[1])
        return str(x)

    def _accepts_gzip(self):
        """RFC 9110 12.5.3: gzip listed with q > 0 (an explicit gzip entry beats *); q=0 means "not acceptable"."""
        qs = {}
        for part in (self.headers.get("Accept-Encoding") or "").split(","):
            coding, *params = [x.strip() for x in part.split(";")]
            coding = "gzip" if coding.lower() == "x-gzip" else coding.lower()
            q = 1.0
            for prm in params:
                k, _, v = prm.partition("=")
                if k.strip().lower() == "q":
                    try:
                        q = float(v)
                    except ValueError:
                        q = 0.0
            qs[coding] = q
        return qs.get("gzip", qs.get("*", 0.0)) > 0

    def _json(self, code, obj, compress=False):
        if isinstance(obj, dict):   # messages (key + params) into the client's language
            for k in ("errors", "notes"):
                if isinstance(obj.get(k), list):
                    obj[k] = [self._tr(x) for x in obj[k]]
            if isinstance(obj.get("error"), (tuple, list)):
                obj["error"] = self._tr(obj["error"])
        body = json.dumps(obj, ensure_ascii=False).encode()
        # gzip only where the client asked for it and only where it pays off (the /api/all call site);
        # q=0 means "do not use this encoding", so a plain substring match would be RFC-wrong
        if compress:
            headers = {"Vary": "Accept-Encoding"}
            if len(body) > 2048 and self._accepts_gzip():
                body = gzip.compress(body)
                headers["Content-Encoding"] = "gzip"
            return self._send(code, body, "application/json; charset=utf-8", headers)
        self._send(code, body, "application/json; charset=utf-8")

    def _history(self, q):
        """GET /api/history?node=<id>&range=1h|24h|7d|30d - rollups for the range switch, max 500 points
        per node. Stays language-independent: the client renders message_key in its own language, like
        auth_state in /api/discover. Without a node the stored node ids are listed so the UI can pick one.
        An unknown range falls back to 1h instead of erroring, so an old link keeps working."""
        params = query_params(q)
        node = str(params.get("node") or "").strip()[:120]
        rng = str(params.get("range") or "1h").strip().lower()
        if rng not in HIST_RANGES:
            rng = "1h"
        try:
            max_points = min(HIST_DEFAULTS["max_points"], max(1, int(params.get("max_points") or
                                                                HIST_DEFAULTS["max_points"])))
        except (TypeError, ValueError):
            max_points = HIST_DEFAULTS["max_points"]
        if store is None:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py missing")]})
        try:
            if not node:
                return self._json(200, {"ok": True, "nodes": store.nodes(), "count": 0, "points": [],
                                        "message_key": "hist.no_data"})
            level, pts = store.points(node, HIST_RANGES[rng], max_points)
        except Exception as ex:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")]})
        return self._json(200, {"ok": True, "node": node, "range": rng, "level": level,
                                "window_s": HIST_RANGES[rng], "max_points": max_points,
                                "count": len(pts), "points": pts,
                                "message_key": "hist.no_data" if not pts else None})

    # --- B1: benchmark (run, history, export)
    def _bench_params(self, q):
        """Shared parsing for the three bench routes: the same URL-decoding parser (query_params) and the
        same node/range handling and 500-row cap as /api/history, same parameter binding in the store
        queries. An unknown range falls back to 1h."""
        params = query_params(q)
        node = str(params.get("node") or "").strip()[:120]
        rng = str(params.get("range") or "1h").strip().lower()
        if rng not in HIST_RANGES:
            rng = "1h"
        try:
            max_rows = min(HIST_DEFAULTS["max_points"], max(1, int(params.get("max_points") or
                                                               HIST_DEFAULTS["max_points"])))
        except (TypeError, ValueError):
            max_rows = HIST_DEFAULTS["max_points"]
        # bench.max_rows caps the whole benchmark namespace, the read routes included: an operator who
        # set 50 in the config gets at most 50 rows out of /api/bench*, not 500 from the history default.
        max_rows = min(max_rows, bench_cfg()["max_rows"])
        # An empty profile stays empty here: the read routes then show every stored profile, while the
        # run route falls back to the default set (bench.py), because a run needs a defined prompt set.
        profile = str(params.get("profile") or "").strip()[:40]
        return node, rng, max_rows, profile

    def _bench_conditions(self, profile):
        """The fixed conditions of the prompt set as it is defined in code today. A stored run is only
        comparable with a stored run when all three match, so this is what the read routes compare against."""
        if bench is None:
            return None
        pr = bench.norm_profile(profile)
        return {"prompt_hash": bench.prompt_hash(pr), "max_tokens": int(bench.MAX_TOKENS),
                "temperature": float(bench.TEMPERATURE)}

    def _bench(self, q):
        """GET /api/bench?node=<id>&profile=<name> - one sequential benchmark set against one engine.
        Without a node the nodes that have stored results are listed, like /api/history. A second request
        while a run is active is 429 with bench.busy, never a parallel run."""
        node, _, max_rows, profile = self._bench_params(q)
        if store is None or bench is None:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py or bench.py missing")]})
        try:
            if not node:
                return self._json(200, {"ok": True, "enabled": bench_cfg()["enabled"], "nodes": store.bench_nodes(),
                                        "count": 0, "runs": [], "message_key": "bench.no_data"})
            code, payload = bench_run(node, profile or bench.DEFAULT_PROFILE, max_runs=max_rows)
        except Exception as ex:
            log_error(f"bench: {type(ex).__name__}: {ex}")
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")],
                                    "message_key": "hist.storage_error"})
        return self._json(code, payload)

    def _bench_history(self, q):
        """GET /api/bench/history?node=&range=1h|24h|7d|30d - the stored runs through the same range
        switch as H2, max 500 rows per response, same cap and same parameter binding as /api/history."""
        node, rng, max_rows, profile = self._bench_params(q)
        if store is None:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py missing")]})
        try:
            if not node:
                return self._json(200, {"ok": True, "nodes": store.bench_nodes(), "count": 0, "runs": [],
                                        "message_key": "bench.no_data"})
            rows = store.bench_rows(node, profile, HIST_RANGES[rng], max_rows)
            # The comparison is against the conditions the fixed set uses today: a stored best from a
            # different set is a different series, so it is refused instead of being mixed in.
            best = bench_best_current(store.bench_best(node, profile or None, self._bench_conditions(profile)))
        except Exception as ex:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")],
                                    "message_key": "hist.storage_error"})
        return self._json(200, {"ok": True, "node": node, "range": rng, "window_s": HIST_RANGES[rng],
                                "max_rows": max_rows,
                                "conditions": best.get("stored") or best.get("requested"),
                                "count": len(rows), "runs": rows, "best": best.get("rows") or [],
                                "comparable": best.get("comparable", True),
                                "stored": best.get("stored"), "requested": best.get("requested"),
                                "message_key": best.get("message_key") or ("bench.no_data" if not rows else None)})

    def _bench_export(self, q):
        """GET /api/bench/export?node=&format=csv|json - stored runs and bests. CSV header in English,
        raw numbers, no formatting, so the file is comparable across machines. Same 500-row cap and the
        same bound parameters as the history route. Read-only: an export never runs a benchmark."""
        node, rng, max_rows, profile = self._bench_params(q)
        fmt = str(query_params(q).get("format") or "csv").strip().lower()
        if fmt not in ("csv", "json"):
            fmt = "csv"
        if store is None:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py missing")]})
        if not node:
            # The export is per node (the CSV compares one engine across months and machines), so a
            # request without one is refused with its reason instead of answering JSON that the
            # client would save under a .csv name. 400 + i18n key; the node list says what to pick.
            return self._json(400, {"ok": False, "message_key": "bench.export_no_node",
                                    "errors": [M("bench.export_no_node")], "nodes": store.bench_nodes()})
        try:
            rows = store.bench_rows(node, profile or None, HIST_RANGES[rng], max_rows)
            best = bench_best_current(store.bench_best(node, profile or None, self._bench_conditions(profile)))
            best_rows = best.get("rows") or []
            comparable = best.get("comparable", True)
        except Exception as ex:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")],
                                    "message_key": "hist.storage_error"})
        if fmt == "json":
            return self._json(200, {"ok": True, "node": node, "range": rng, "count": len(rows),
                                    "runs": rows, "best": best_rows, "comparable": comparable,
                                    "message_key": best.get("message_key") or ("bench.no_data" if not rows else None)})
        # The best block is separated by a blank line: one header per block keeps every row comparable
        # across machines, and no value is formatted or rounded here.
        body = (bench_csv(rows, store.BENCH_COLUMNS["bench_runs"]) + "\n" +
                bench_csv(best_rows, store.BENCH_COLUMNS["bench_best"])).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if not comparable:
            # The refusal is a comment line, not a value: the numbers in the file stay what they are.
            # English like the header, with both condition sets, so the file explains itself.
            note = T("en", "bench.not_comparable", stored=_cond_text(best.get("stored")),
                     requested=_cond_text(best.get("requested")))
            body = b"# " + note.replace("\n", " ").encode() + b"\n" + body
        self.send_header("Content-Disposition", f'attachment; filename="cluster-dashboard-bench'
                         f'-{time.strftime("%Y-%m-%d")}.csv"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _export_all(self, q):
        """GET /api/export - exportiert alle Performance/History-Daten als JSON."""
        if store is None:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py missing")]})
        try:
            # history (rollups für alle Nodes)
            hist = {}
            for node_id in store.nodes():
                hist[node_id] = store.rollup(node_id, HIST_RANGES["30d"], 500)
            # peaks
            peaks = dict(PEAKS)
            # config (ohne secrets)
            cfg = public_config()
            body = json.dumps({"ok": True, "history": hist, "peaks": peaks, "config": cfg}, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", f'attachment; filename="cluster-export-{time.strftime("%Y-%m-%d")}.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as ex:
            return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")]})

    def _reset_all(self, body):
        """POST /api/reset - body {"what": ["history", "peaks"]}. The body is the one do_POST already read
        (reading rfile a second time blocks until the client gives up). history = samples, rollups, bench runs,
        bench bests and suite results in one transaction of this instance's DB; peaks = the in-memory map and
        its file, after which only live observations count. The config is never reset here."""
        what = body.get("what") if isinstance(body, dict) else None
        if not isinstance(what, list) or not what or not set(what) <= {"history", "peaks"}:
            return self._json(400, {"ok": False, "errors": ['what: ["history"], ["peaks"] or both']})
        results = []
        if "history" in what:
            try:
                if store is None:
                    raise RuntimeError("store.py missing")
                n = {}
                with store._db() as c:
                    for tbl in ("samples", "rollups", "bench_runs", "bench_best", "suite_results"):
                        n[tbl] = c.execute(f"DELETE FROM {tbl}").rowcount
                with COLLECT_LOCK:
                    COLLECT["at"] = 0
                results.append({"what": "history", "ok": True, "deleted": n})
            except Exception as ex:
                log_error(f"reset history: {type(ex).__name__}: {ex}")
                results.append({"what": "history", "ok": False, "error": f"{type(ex).__name__}: {ex}"})
        if "peaks" in what:
            try:
                PEAKS.clear()
                PEAKS["_reset_at"] = time.time()
                PEAKS_FILE.write_text(json.dumps(PEAKS, indent=1))
                with COLLECT_LOCK:
                    COLLECT["at"] = 0
                results.append({"what": "peaks", "ok": True})
            except Exception as ex:
                log_error(f"reset peaks: {type(ex).__name__}: {ex}")
                results.append({"what": "peaks", "ok": False, "error": f"{type(ex).__name__}: {ex}"})
        log_error(f"reset {what} from={self._client()}: " + json.dumps(results))
        ok = all(r["ok"] for r in results)
        return self._json(200 if ok else 500, {"ok": ok, "results": results,
                                               "errors": [r["error"] for r in results if not r["ok"]]})

    # --- Login
    def _client(self):
        return self.headers.get("Cf-Connecting-IP") or self.client_address[0]

    def _via_tunnel(self):
        return bool(self.headers.get("Cf-Ray") or self.headers.get("Cf-Connecting-IP"))

    def _host_allowed(self, host_header):
        """(a) tunnel requests are never host-checked, (b) this machine, (c) an allowed_hosts entry."""
        return self._via_tunnel() or host_allowed(host_header)

    def _deny_host(self, key):
        """421 Misdirected Request: Host or Origin is not this machine (DNS rebinding protection)."""
        log_error(f'421 {key}: host={self.headers.get("Host", "")} origin={self.headers.get("Origin", "")}'
                  f' from={self._client()}')
        # both shapes: index.html/fetch callers read "error", config.html reads the "errors" list
        return self._json(421, {"ok": False, "error": M(key), "errors": [M(key)]})

    def _multipart_file(self, limit):
        """The single file field of a multipart/form-data body (stdlib parsing, no cgi module)."""
        m = re.search(r'boundary="?([^";]+)"?', self.headers.get("Content-Type") or "")
        if not m:
            return None
        raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), limit))
        bound = ("--" + m.group(1)).encode()
        for part in raw.split(bound):
            head, _, data = part.partition(b"\r\n\r\n")
            if b'name="file"' in head:
                return data[:-2] if data.endswith(b"\r\n") else data
        return None

    def _need_login(self):
        a = CFG.get("auth")
        if not a:
            return False
        if a.get("require_for", "tunnel") == "tunnel" and not self._via_tunnel():
            return False
        c = SimpleCookie(self.headers.get("Cookie") or "")
        return not (c.get("cd_session") and check_session(c["cd_session"].value))

    def _deny(self, p):
        if p.startswith("/api/"):
            return self._json(401, {"ok": False, "errors": [M("srv.login_required")],
                                    "message_key": "srv.login_required"})
        self.send_response(302)
        self.send_header("Location", "login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _login_page(self, err=""):
        import html as _h
        import re as _re
        lang = self._lang()
        page = _re.sub(r"%T:([\w.]+)%", lambda m: _h.escape(T(lang, m.group(1))), LOGIN_HTML)
        langs = " ".join(f'<a href="login?lang={l["code"]}">{_h.escape(l["name"])}</a>' for l in i18n_langs())
        page = page.replace("%LANG%", lang).replace("%LANGS%", langs).replace("%ERR%", _h.escape(T(lang, err)) if err else "")
        self.send_response(200 if not err else 401)
        if "lang=" in (self.path.partition("?")[2]):
            self.send_header("Set-Cookie", f"cd_lang={lang}; Path=/; Max-Age=31536000; SameSite=Lax")
        body = page.encode()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _login_post(self):
        import urllib.parse
        n = int(self.headers.get("Content-Length") or 0)
        f = urllib.parse.parse_qs(self.rfile.read(min(n, 4096)).decode("utf-8", "replace"))
        client = self._client()
        if locked(client):
            return self._login_page("login.locked")
        if not check_password((f.get("user") or [""])[0], (f.get("password") or [""])[0]):
            fail(client)
            time.sleep(1)
            return self._login_page("login.wrong")
        self.send_response(302)
        secure = "; Secure" if self._via_tunnel() else ""
        self.send_header("Set-Cookie", f"cd_session={make_session(CFG['auth']['user'])}; Path=/; HttpOnly; SameSite=Lax; "
                                       f"Max-Age={3600 * CFG['auth'].get('session_h', 168)}{secure}")
        self.send_header("Location", "./")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._host_allowed(self.headers.get("Host", "")):
            return self._deny_host("srv.host_denied")
        p, _, q = self.path.partition("?")
        # CSRF hardening for read routes: a form GET cannot carry an Origin, but fetch/XHR does,
        # so a foreign Origin is rejected here too - otherwise the allow list alone would let a
        # rebound name read data while Host matches it. No Origin stays ok (curl, plain navigation).
        origin = self.headers.get("Origin")
        if origin and (origin.split("://", 1)[-1] != self.headers.get("Host", "") or not self._host_allowed(origin)):
            return self._deny_host("srv.foreign_origin")
        if p == "/login":
            return self._login_page()
        if p == "/logout":
            self.send_response(302)
            self.send_header("Set-Cookie", "cd_session=; Path=/; Max-Age=0")
            self.send_header("Location", "login")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p == "/i18n.js":
            return self._send(200, (ROOT / "i18n.js").read_bytes(), "text/javascript; charset=utf-8")
        if p == "/i18n/index.json":
            return self._json(200, i18n_langs())
        if p.startswith("/i18n/") and p.endswith(".json"):
            import re as _re
            code = p[6:-5]
            f = I18N_DIR / f"{code}.json"
            if _re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", code) and f.is_file():
                return self._send(200, f.read_bytes(), "application/json; charset=utf-8")
            return self._send(404, b"not found", "text/plain")
        if p.startswith("/bg/"):
            # Names are generated by the server, so the strict pattern is the whole path check - no user path is joined
            name = p[4:]
            f = BG_DIR / name if BG_RE.fullmatch(name) else None
            if not f or not f.is_file():
                return self._send(404, b"not found", "text/plain")
            return self._send(200, f.read_bytes(), BG_TYPE[name.rsplit(".", 1)[1]],
                              {"Cache-Control": "public, max-age=86400"})
        if self._need_login():
            return self._deny(p)
        if p == "/api/screenshot":
            return self._screenshot(q)
        if p == "/api/bg":
            return self._json(200, sorted(n.name for n in BG_DIR.glob("*") if BG_RE.fullmatch(n.name)))
        if p == "/api/history":
            return self._history(q)
        # B1: bench runs, stored history and export. Read routes: no shell, no miner, no sudo. The run
        # route is the only one that sends a request to an engine, and only under the bench lock.
        if p == "/api/bench":
            # When the benchmark is disabled in config the list route still answers (the client needs to know
            # why nothing shows), with message_key bench.disabled instead of a run. No run is possible here.
            if not bench_cfg()["enabled"] and not query_params(q).get("node"):
                return self._json(200, {"ok": True, "enabled": False,
                                        "nodes": store.bench_nodes() if store else [], "count": 0,
                                        "runs": [], "message_key": "bench.disabled",
                                        "errors": [M("bench.disabled")]})
            return self._bench(q)
        if p == "/api/bench/compare":
            # Comparison across all systems: one row per (node, profile) in the range. Read-only, same range
            # switch as the history; works while the benchmark is disabled too (stored data stays readable).
            if store is None:
                return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py missing")]})
            _, rng, _, _ = self._bench_params(q)
            try:
                rows = bench_current(store.bench_compare(HIST_RANGES[rng]))
            except Exception as ex:
                log_error(f"bench compare: {type(ex).__name__}: {ex}")
                return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")],
                                        "message_key": "hist.storage_error"})
            return self._json(200, {"ok": True, "range": rng, "rows": rows,
                                    "message_key": None if rows else "bench.no_data"})
        if p == "/api/bench/suite/status":
            # The run itself happens in a background thread; this route reads the job map under SUITE_LOCK
            # and returns copies, so a run writing its progress at the same moment is not serialised while it
            # is mutated. Same login and host guards as every other bench route (they are at the top of do_GET).
            qp = query_params(q)
            code, payload = suite_status(str(qp.get("node") or "").strip()[:120], qp.get("job"))
            return self._json(code, payload)
        if p == "/api/bench/suite/compare":
            # Only rows of today's suite_hash: a run measured under an older definition table is a different
            # series, the same rule as bench_current() for the profile comparison.
            _, rng, max_rows, _ = self._bench_params(q)
            code, payload = suite_compare_payload(rng, max_rows)
            return self._json(code, payload)
        if p == "/api/bench/history":
            return self._bench_history(q)
        if p == "/api/bench/export":
            return self._bench_export(q)
        if p == "/api/export":
            return self._export_all(q)
        # B3 (read-only): rule-based insights from stored history. Guarded so a broken insights.py
        # cannot break the request path; insights.py writes nothing and fires nothing.
        if p == "/api/insights":
            try:
                params = query_params(q)
                node = str(params.get("node") or "").strip()[:120]
                rng = str(params.get("range") or "1h").strip().lower()
                if rng not in HIST_RANGES:
                    rng = "1h"
                if insights is None or store is None:
                    return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="insights.py missing")]})
                d = insights.evaluate(node, rng)
                return self._json(200, {"ok": True, "title": M("ins.title"), "insights": d})
            except Exception as ex:
                log_error(f"insights: {type(ex).__name__}: {ex}")
                return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")]})
        if p == "/api/all":
            d = collect_all()
            d["poll_s"] = CFG.get("poll_s", 2)
            d["miners"] = miner_status()
            if modes is not None and CFG.get("modes"):
                d["modes"] = modes.status(modes_cfg(), ROOT, log_error)
            if gate is not None:
                d["gate"] = {h: gate.status(h, gate_cfg(CFG), m) for h, m in (CFG.get("miners") or {}).items()}
            if wallet is not None:
                try:
                    d["wallet"] = wallet.status(CFG.get("wallet"), log=log_error)
                except Exception as ex:
                    log_error(f"wallet: {type(ex).__name__}: {ex}")
                    d["wallet"] = {"enabled": True, "errors": ["wallet.pool_failed"]}
            d["remote"] = self._via_tunnel()
            # H3/H4 (read-only): states from the rollup window; alerts fire on transitions
            # only and are delivered in a daemon thread (never delay this response).
            if health and alerts:
                try:
                    d["health"] = health.evaluate(d, CFG)
                    d["health"]["alerts"] = alerts.process(d, CFG, log=log_error,
                                                           msg=lambda k, **p: T("en", k, **p))
                except Exception as ex:
                    log_error(f"health/alerts: {type(ex).__name__}: {ex}")
            self._json(200, d, compress=True)
        elif p == "/api/config":
            self._json(200, self._pubcfg())
        elif p == "/api/config/export":
            secrets = "secrets=1" in q
            if secrets and self._via_tunnel():
                return self._json(403, {"ok": False, "errors": [M("srv.export_lan")]})
            body = json.dumps(export_config(secrets), indent=2, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", f'attachment; filename="cluster-dashboard-config'
                             f'{"-WITH-SECRETS" if secrets else ""}-{time.strftime("%Y-%m-%d")}.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif p in ("/", "/index.html"):
            self._send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif p in ("/config", "/config.html"):
            self._send(200, (ROOT / "config.html").read_bytes(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def _pubcfg(self):
        """public_config() for this request: through the tunnel the GPU-mode commands are neither shown nor editable."""
        c = public_config()
        if self._via_tunnel():
            c["modes_locked"] = True
            for m in (c.get("modes") or {}).values():
                m["status"] = ""
                for o in m.get("options") or []:
                    o["cmd"] = ""
        return c

    def do_POST(self):
        if not self._host_allowed(self.headers.get("Host", "")):
            return self._deny_host("srv.host_denied")
        p = self.path.split("?")[0]
        if p == "/login":
            return self._login_post()
        if self._need_login():
            return self._deny(p)
        # CSRF: only from this page (reject foreign origins; curl without Origin is ok).
        # The Origin host must also pass the allow list, so a rebound name fails even when Host equals it.
        origin = self.headers.get("Origin")
        if origin and (origin.split("://", 1)[-1] != self.headers.get("Host", "") or not self._host_allowed(origin)):
            return self._deny_host("srv.foreign_origin")
        if p == "/api/bg":            # multipart upload, so no JSON body is read here
            if int(self.headers.get("Content-Length") or 0) > BG_MAX:
                return self._json(400, {"ok": False, "errors": [M("srv.bg_too_large")]})
            data = self._multipart_file(BG_MAX)
            if data is None:
                return self._json(400, {"ok": False, "errors": [M("srv.bg_no_file")]})
            kind = sniff_image(data)
            if not kind:
                return self._json(400, {"ok": False, "errors": [M("srv.bg_type")]})
            name = f"bg-{secrets.token_hex(6)}.{kind}"      # server-generated name, never the client's
            try:
                BG_DIR.mkdir(exist_ok=True)
                (BG_DIR / name).write_bytes(data)
            except Exception as ex:
                log_error(f"bg upload: {type(ex).__name__}: {ex}")
                return self._json(500, {"ok": False, "errors": [M("srv.bg_write")]})
            return self._json(200, {"ok": True, "name": name})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
        except Exception:
            return self._json(400, {"ok": False, "errors": [M("srv.no_json")]})
        if p == "/api/bg/delete":
            name = str(body.get("name", ""))
            if not BG_RE.fullmatch(name):
                return self._json(400, {"ok": False, "errors": [M("srv.bg_name")]})
            f = BG_DIR / name
            if not f.is_file():
                return self._json(404, {"ok": False, "errors": [M("srv.bg_missing")]})
            try:
                f.unlink()
            except Exception as ex:
                log_error(f"bg delete: {type(ex).__name__}: {ex}")
                return self._json(500, {"ok": False, "errors": [M("srv.bg_write")]})
            return self._json(200, {"ok": True, "name": name})
        if p == "/api/bench/suite":
            # One std-v1 run on one engine, in a claimed slot (the same rules as the bench run route: one run
            # per host, 429 bench.busy for a second request). The run itself is a background thread, so this
            # answers 202 with the job id and the client reads the progress through the status route. The host
            # allow list, the login and the Origin check are the guards already applied at the top of do_POST -
            # nothing here adds its own check, and nothing here measures a token itself.
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            qp = query_params(qs)
            node = str((body.get("node") or qp.get("node") or "").strip())[:120]
            code, payload = suite_start(node, suite_flag(body.get("extended") or qp.get("extended")), qs, body)
            return self._json(code, payload)
        if p == "/api/reset":
            return self._reset_all(body)
        if p == "/api/bench/clear":
            # Deleting stored runs is a write, so it goes through the same guards as every other POST route:
            # host allow list, login, Origin. Node is optional - without one the whole bench namespace is
            # cleared. A confirmation is on the client; nothing here runs a benchmark or touches samples.
            if store is None:
                return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg="store.py missing")]})
            node = str((body.get("node") or "").strip())[:120]
            try:
                out = store.clear_bench(node or None)
            except Exception as ex:
                log_error(f"bench clear: {type(ex).__name__}: {ex}")
                return self._json(503, {"ok": False, "errors": [M("hist.storage_error", msg=f"{type(ex).__name__}: {ex}")],
                                        "message_key": "hist.storage_error"})
            return self._json(200, {"ok": True, "node": node or None, "deleted": out,
                                    "message_key": "bench.cleared"})
        if p == "/api/config":
            if body.get("rev") and body["rev"] != config_rev():
                return self._json(409, {"ok": False, "errors": [M("srv.stale")], "config": self._pubcfg()})
            # GPU modes run commands: changed from the LAN only. Through the tunnel the block is dropped from the
            # request, so the stored commands stay exactly as they are.
            mnew = None
            if modes is not None and "modes" in body:
                if self._via_tunnel():
                    body.pop("modes", None)
                else:
                    mnew, merrs = modes.validate(body.get("modes"))
                    if merrs:
                        return self._json(400, {"ok": False, "errors": [M(k, **p) for k, p in merrs],
                                                "config": self._pubcfg()})
            ok, msgs = apply_config(body, modes_new=mnew)
            self._log_cfg("save", ok)
            return self._json(200 if ok else 400, {"ok": ok, ("notes" if ok else "errors"): msgs,
                                                   "config": self._pubcfg()})
        if p == "/api/config/import":
            ok, msgs, notes = import_config(body, allow_privileged=not self._via_tunnel())
            self._log_cfg("import", ok)
            return self._json(200 if ok else 400, {"ok": ok, ("notes" if ok else "errors"): (notes if ok else msgs),
                                                   "config": self._pubcfg()})
        if p == "/api/mode":
            # GPU mode switch (modes.py). Same guards as every POST route above (host allow list, login, Origin);
            # host and mode are only looked up in the config file, never passed to a command.
            host, mode = str(body.get("host", ""))[:120], str(body.get("mode", ""))[:40]
            if modes is None:
                return self._json(503, {"ok": False, "error": self._tr(M("mode.unknown"))})
            # A switch stops the machine's model: refuse while requests run (a long prompt keeps in_flight at 1),
            # the client retries once with force after its own confirmation.
            if not body.get("force") and mode_target_busy(host):
                return self._json(409, {"ok": False, "error": self._tr(M("mode.node_busy", host=host)),
                                        "modes": modes.status(modes_cfg(), ROOT, log_error), "busy_node": True})
            if modes is None:
                return self._json(503, {"ok": False, "error": self._tr(M("mode.unknown"))})
            ok, key = modes.switch(host, mode, modes_cfg(), ROOT, log_error)
            try:
                with open(ROOT / "mode-actions.log", "a") as f:
                    f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {mode} {host} ok={ok} {key} from={self._client()}'
                            f' force={bool(body.get("force"))}'
                            f'{" (Tunnel)" if self._via_tunnel() else ""}\n')
            except Exception:
                pass
            return self._json(202 if ok else (409 if key == "mode.busy" else 400),
                              {"ok": ok, "error": "" if ok else self._tr(M(key)),
                               "modes": modes.status(modes_cfg(), ROOT, log_error)})
        if p == "/api/miner":
            host, action = str(body.get("host", "")), str(body.get("action", ""))
            ok, res = miner_action(host, action)
            err = self._tr(res) if isinstance(res, tuple) else ("" if isinstance(res, dict) else res)
            payload = {"ok": ok, "error": err, "miners": miner_status()}
            if isinstance(res, dict):
                payload["miner"] = res
            # status is a read-only poll: log it only when it fails, so the log keeps actions, not polling
            if action != "status" or not ok:
                try:
                    with open(ROOT / "miner-actions.log", "a") as f:
                        f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {action} {host} ok={ok} from={self._client()}'
                                f'{" (Tunnel)" if self._via_tunnel() else ""} {err[:120]}\n')
                except Exception:
                    pass
            return self._json(200 if ok else 500, payload)
        if p == "/api/discover":
            host = str(body.get("host", "")).strip()
            if not host:
                return self._json(400, {"ok": False, "errors": [M("srv.host_missing")]})
            m = next((x for x in CFG["machines"] if x["host"] == host), {"host": host, "name": host})
            t0 = time.time()
            for key in [k for k in NEG if k[0] == host]:     # "Scan now" = really scan afresh
                NEG.pop(key, None)
            with DISC_LOCK:
                DISC.pop(host, None)
            srv = discover(m, force=True)
            return self._json(200, {"ok": True, "host": host, "ms": round((time.time() - t0) * 1000),
                                    "servers": [{"port": s["port"], "service": s["service"],
                                                 # language-independent API: no display text here, the client
                                                 # renders i18n from auth_state. key_mask stays for other clients.
                                                 "auth": mask(s["key"]) if s.get("key") else None,
                                                 "auth_state": "missing" if s.get("auth_error") else ("none" if not s["key"] else "ok"),
                                                 "key_mask": mask(s["key"]) if s.get("key") else None,
                                                 "error": s.get("auth_error")} for s in srv]})
        self._json(404, {"ok": False})


def set_password(user):
    """Create/change the login for tunnel access: python3 server.py --set-password USER"""
    import getpass
    import secrets as _s
    pw = getpass.getpass("New password: ")
    if len(pw) < 10 or pw != getpass.getpass("Repeat: "):
        raise SystemExit("aborted: password too short (min. 10) or mismatch")
    salt = _s.token_bytes(16)
    it = 310000
    CFG["auth"] = {**(CFG.get("auth") or {"session_h": 168, "require_for": "tunnel"}), "user": user,
                   "salt": salt.hex(), "iterations": it,
                   "hash": hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it).hex(),
                   "secret": _s.token_hex(32)}          # new secret = old sessions invalid
    tmp = CFG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(CFG, indent=2, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(CFG_PATH)
    print(f"Login for '{user}' saved. Restart the service: systemctl --user restart cluster-dashboard")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--set-password":
        set_password(sys.argv[2])
        raise SystemExit(0)
    t = start_sampler()          # H1: collect and store even when no browser is open
    srv = ThreadingHTTPServer((CFG.get("host", "0.0.0.0"), CLI_PORT or CFG.get("port", 8095)), H)
    print(f"cluster-dashboard on :{CLI_PORT or CFG.get('port', 8095)}"
          f"{' + sampler' if t else ''} db={DB_PATH}", flush=True)
    srv.serve_forever()
