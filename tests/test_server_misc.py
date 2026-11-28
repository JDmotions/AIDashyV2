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


if __name__ == "__main__":
    unittest.main()
