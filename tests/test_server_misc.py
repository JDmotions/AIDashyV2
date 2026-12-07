"""Tests for the pure parts of server.py (parse_ports, enabled_engines, scan_ports).

The real server is never started. Importing server.py reads config.json at import time
(server.py:18-24), so we load it with `--config <temp file>`: CLI_CONFIG then points into a temp
directory, no real config.json is read and no config.default.json copy is written into the repo.

server.py exposes its helpers as module attributes (not subscriptable), so everything here goes
through getattr(). The engines module server.py loads by path is injected from the repo so the
tests never execute a second copy of it.
"""
import importlib.util as ilu
import json
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Minimal config in tests/_artifacts/ (gitignored) rather than /tmp, so test artifacts stay inside
# the tests tree. server.py resolves CFG_PATH from CLI_CONFIG, so this file is the config the module
# reads. sys.argv is patched only for the import and restored afterwards.
TMP = os.path.join(REPO, "tests", "_artifacts")
os.makedirs(TMP, exist_ok=True)
CFG_FILE = os.path.join(TMP, "config.json")
CFG_MIN = {
    "port": 8095,
    "host": "127.0.0.1",
    "scan_ports": "8080-8099",
    "keys": [],
    "key_files": [],
    "machines": [{"host": "127.0.0.1", "name": "local"}],
    "engines": {},
}
with open(CFG_FILE, "w") as f:
    json.dump(CFG_MIN, f)

import sys

# Importing tests.engines registers the shared engines module under the name "engines", so the
# importlib call inside server.py (server.py:129-132) reuses it instead of executing a second copy
# with its own _STATE/_HIST dicts. The test package must be imported before server.py for this.
import tests  # noqa: F401  - registers sys.modules["engines"]
from tests import engines

_saved_argv = list(sys.argv)
sys.argv = ["server.py", "--config", CFG_FILE]
try:
    spec = ilu.spec_from_file_location("cdp_server", os.path.join(REPO, "server.py"))
    server = ilu.module_from_spec(spec)
    spec.loader.exec_module(server)
finally:
    sys.argv = _saved_argv

server.engines = engines


CFG = server.CFG


def with_cfg(cfg):
    """Temporarily replace the module CFG so the pure helpers can be tested with a given config."""
    saved = dict(CFG)
    CFG.clear()
    CFG.update(cfg)
    return saved


class ParsePortsTests(unittest.TestCase):
    def test_range_and_single(self):
        self.assertEqual(server.parse_ports("8080-8099,1234"), list(range(8080, 8100)) + [1234])

    def test_empty(self):
        self.assertEqual(server.parse_ports(""), [])
        self.assertEqual(server.parse_ports(None), [])

    def test_spaces_and_single_value(self):
        self.assertEqual(server.parse_ports(" 8080 , 9000-9002 "), [8080, 9000, 9001, 9002])

    def test_out_of_range(self):
        for bad in ("70000", "0", "-1", "65536"):
            with self.assertRaises(ValueError):
                server.parse_ports(bad)

    def test_reversed_range(self):
        # "999-998" must not silently produce an empty list: the code raises ValueError.
        with self.assertRaises(ValueError):
            server.parse_ports("999-998")

    def test_non_numeric_raises(self):
        with self.assertRaises(ValueError):
            server.parse_ports("abc")


class EnabledEnginesTests(unittest.TestCase):
    def test_enabled_and_disabled(self):
        cfg = {"engines": {
            "vllm": {"enabled": True, "ports": "8000"},
            "ollama": {"enabled": False, "ports": "11434"},
            "tgi": {"enabled": True},                      # no ports key -> ""
        }}
        self.assertEqual(server.enabled_engines(cfg), {"vllm": "8000", "tgi": ""})

    def test_non_dict_entries_ignored(self):
        cfg = {"engines": {"vllm": "8000", "sglang": {"enabled": True, "ports": "30000"}}}
        self.assertEqual(server.enabled_engines(cfg), {"sglang": "30000"})

    def test_empty_config(self):
        self.assertEqual(server.enabled_engines({}), {})


class ScanPortsTests(unittest.TestCase):
    def setUp(self):
        self.saved = with_cfg({"scan_ports": "8080-8099", "engines": {}})

    def tearDown(self):
        CFG.clear()
        CFG.update(self.saved)

    def test_own_range_only(self):
        self.assertEqual(server.scan_ports(), list(range(8080, 8100)))

    def test_default_when_missing(self):
        self.assertEqual(server.scan_ports({"engines": {}}), list(range(8080, 8100)))

    def test_merge_and_dedupe(self):
        cfg = {"scan_ports": "8080-8082", "engines": {
            "vllm": {"enabled": True, "ports": "8081,8000"},
            "ollama": {"enabled": True, "ports": "11434"},
            "tgi": {"enabled": False, "ports": "3000"},    # disabled -> not merged
        }}
        self.assertEqual(server.scan_ports(cfg), [8000, 8080, 8081, 8082, 11434])

    def test_empty_engine_ports_contribute_nothing(self):
        cfg = {"scan_ports": "1234", "engines": {"openai": {"enabled": True, "ports": ""}}}
        self.assertEqual(server.scan_ports(cfg), [1234])


class FillHardwareHostTests(unittest.TestCase):
    """The GPU agent's host RAM/CPU win over an engine that runs in a VM (Basalt in WSL 2)."""

    AGENT = {"gpus": [{"index": 0, "name": "RTX 5090", "util": 10, "temp": 40, "power": 100,
                       "mem_used": 1, "mem_total": 2}],
             "cpu": 20.0, "cpu_name": "Ryzen", "ram_used": 70e9, "ram_total": 95e9}

    def setUp(self):
        self.saved = server.gpu_agent, server.engines
        server.engines = sys.modules["engines"]          # the real module (push_hist), not the tests shim

    def tearDown(self):
        server.gpu_agent, server.engines = self.saved

    def native(self, host):
        return {"id": f"basalt@{host}:8085", "online": True, "adapter": None,
                "gpus": [{"name": "RTX 5090 (engine)"}], "cpu": 0.1, "ram_used": 30e9, "ram_total": 46e9,
                "history": {"cpu": [0.1], "tok_s": [5]}}

    def test_agent_host_values_override_a_guest_engine(self):
        server.gpu_agent = lambda host: self.AGENT
        d = self.native("10.0.0.6")
        server.fill_hardware({"host": "10.0.0.6"}, [d])
        self.assertEqual((d["ram_used"], d["ram_total"], d["cpu"]), (70e9, 95e9, 20.0))
        self.assertEqual(d["gpus"], [{"name": "RTX 5090 (engine)"}])     # GPUs stay the engine's
        self.assertEqual(d["history"]["tok_s"], [5])                     # other series untouched
        self.assertEqual(d["history"]["cpu"][-1], 20.0)
        self.assertEqual(d["host_source"], "gpu-agent")

    def test_without_agent_the_engine_values_stay(self):
        server.gpu_agent = lambda host: None
        d = self.native("10.0.0.7")
        server.fill_hardware({"host": "10.0.0.7"}, [d])
        self.assertEqual((d["ram_used"], d["ram_total"], d["cpu"]), (30e9, 46e9, 0.1))
        self.assertNotIn("host_source", d)

    def test_adapter_without_hardware_still_gets_the_agent(self):
        server.gpu_agent = lambda host: self.AGENT
        d = {"id": "llamacpp@10.0.0.8:8082", "online": True, "adapter": "llamacpp", "gpus": [], "history": {}}
        server.fill_hardware({"host": "10.0.0.8"}, [d])
        self.assertEqual(d["gpus"], self.AGENT["gpus"])
        self.assertEqual(d["hw_source"], "gpu-agent")
        self.assertEqual(d["ram_total"], 95e9)

    def test_agent_without_cpu_keeps_the_engine_cpu(self):
        server.gpu_agent = lambda host: {**self.AGENT, "cpu": None}
        d = self.native("10.0.0.9")
        server.fill_hardware({"host": "10.0.0.9"}, [d])
        self.assertEqual(d["cpu"], 0.1)
        self.assertEqual(d["ram_total"], 95e9)



class LocalNamesRefreshTests(unittest.TestCase):
    """An address that appears after the start (Tailscale after a reboot) is accepted without a restart,
    the resolver is asked at most every LOCAL_REFRESH_S seconds, and names are only added."""

    def setUp(self):
        self.saved = (server.local_host_names, server.LOCAL_NAMES, server._LOCAL_AT)
        self.calls = 0

    def tearDown(self):
        server.local_host_names, server.LOCAL_NAMES, server._LOCAL_AT = self.saved

    def fake(self, names):
        def f():
            self.calls += 1
            return set(names)
        return f

    def test_late_interface_is_accepted_after_a_refresh(self):
        server.LOCAL_NAMES = {"localhost", "127.0.0.1", "192.0.2.76"}
        server.local_host_names = self.fake({"localhost", "127.0.0.1", "192.0.2.76", "100.64.0.7"})
        server._LOCAL_AT = 0                                   # last refresh long ago
        self.assertTrue(server.host_allowed("100.64.0.7:8096"))
        self.assertIn("192.0.2.76", server.LOCAL_NAMES)        # nothing dropped

    def test_refresh_is_rate_limited_and_foreign_hosts_stay_refused(self):
        server.LOCAL_NAMES = {"localhost", "127.0.0.1"}
        server.local_host_names = self.fake({"localhost", "127.0.0.1"})
        server._LOCAL_AT = 0
        self.assertFalse(server.host_allowed("evil.example:8096"))
        self.assertFalse(server.host_allowed("evil2.example:8096"))
        self.assertEqual(self.calls, 1)                        # second miss within the window: no new lookup


class DecodePeakFloorTests(unittest.TestCase):
    """A per-request decode rate from a handful of tokens is noise, not a peak (live: 5000.00 tok/s on GLM)."""

    def test_tiny_replies_do_not_count(self):
        self.assertFalse(server.decode_rate_counts({"decode_tok_s": 5000.0, "output_tokens": 1, "decode_ms": 0.2}))
        self.assertFalse(server.decode_rate_counts({"decode_tok_s": 900.0, "output_tokens": 200, "decode_ms": 120}))
        self.assertFalse(server.decode_rate_counts({"decode_tok_s": 30.1, "output_tokens": 6, "decode_ms": 199.6}))

    def test_real_replies_and_unknown_fields_count(self):
        self.assertTrue(server.decode_rate_counts({"decode_tok_s": 46.3, "output_tokens": 174, "decode_ms": 3759.2}))
        self.assertTrue(server.decode_rate_counts({"decode_tok_s": 150.0}))           # engine reports no counts

    def test_num_handles_missing_values(self):
        self.assertTrue(server.decode_rate_counts({"decode_tok_s": 80.0, "output_tokens": None, "engine_generated": 64, "decode_ms": 800}))

if __name__ == "__main__":
    unittest.main()
