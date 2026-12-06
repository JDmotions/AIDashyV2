"""Tests for modes.py (GPU mode switch per machine, e.g. pc-76: GLM crosscheck OR Qwen4).

Nothing is executed: the command runner is a fake that records the argument lists and answers with canned
output. Addresses are RFC 5737 (192.0.2.x). Rules under test: the config is the only source of commands (a
request names a host and an option id, nothing else), unknown ids are refused, one switch at a time per host,
the status output is parsed into an option id / "off" / unknown, and the public status carries no commands.
"""
import pathlib
import unittest
from types import SimpleNamespace

import modes

ROOT = pathlib.Path("/tmp")
RAW = {"192.0.2.76": {"label": "pc-76 GPU", "status": ["/opt/llm-mode.sh", "status"],
                      "options": [{"id": "glm", "label": "GLM", "cmd": ["/opt/llm-mode.sh", "glm"]},
                                  {"id": "qwen4", "label": "Qwen4", "cmd": ["/opt/llm-mode.sh", "qwen4"]}]}}


class FakeRun:
    def __init__(self, out="modus=glm\n", rc=0):
        self.calls, self.out, self.rc = [], out, rc

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        return SimpleNamespace(returncode=self.rc, stdout=self.out, stderr="")


class ModesTests(unittest.TestCase):
    def setUp(self):
        modes.reset()
        self.cfg, errs = modes.validate(RAW)
        self.assertEqual(errs, [])

    def tearDown(self):
        modes.reset()

    def test_validate_drops_bad_entries(self):
        bad = {"192.0.2.1": {"status": ["x"], "options": [{"id": "a", "cmd": ["a"]}]},             # one option only
               "192.0.2.2": {"status": "x y", "options": RAW["192.0.2.76"]["options"]},            # status not a list
               "192.0.2.3": {"status": ["s"], "options": [{"id": "A B", "cmd": ["a"]}, {"id": "b", "cmd": ["b"]}]}}
        clean, errs = modes.validate(bad)
        self.assertEqual(clean, {})
        self.assertEqual(errs, ["mode.cfg_invalid"])
        self.assertEqual(modes.validate(None), ({}, []))

    def test_unknown_host_or_option_is_refused_and_runs_nothing(self):
        run = FakeRun()
        self.assertEqual(modes.switch("192.0.2.99", "glm", self.cfg, ROOT, run=run, background=False), (False, "mode.unknown"))
        self.assertEqual(modes.switch("192.0.2.76", "rm -rf /", self.cfg, ROOT, run=run, background=False), (False, "mode.unknown"))
        self.assertEqual(run.calls, [])

    def test_switch_runs_exactly_the_configured_command_then_refreshes(self):
        run = FakeRun("modus=qwen4\n")
        self.assertEqual(modes.switch("192.0.2.76", "qwen4", self.cfg, ROOT, run=run, background=False), (True, "mode.started"))
        self.assertEqual(run.calls[0], ["/opt/llm-mode.sh", "qwen4"])
        self.assertEqual(run.calls[1], ["/opt/llm-mode.sh", "status"])
        st = modes.status(self.cfg, ROOT, now=modes._STATE["192.0.2.76"]["at"])["192.0.2.76"]
        self.assertEqual((st["current"], st["busy"], st["last"]["ok"], st["last"]["mode"]), ("qwen4", None, True, "qwen4"))

    def test_one_switch_at_a_time(self):
        modes._STATE["192.0.2.76"] = {"busy": "glm"}
        self.assertEqual(modes.switch("192.0.2.76", "qwen4", self.cfg, ROOT, run=FakeRun(), background=False), (False, "mode.busy"))

    def test_failed_switch_is_reported_not_claimed(self):
        run = FakeRun("GLM nach 15 min nicht bereit\n", rc=1)
        modes.switch("192.0.2.76", "glm", self.cfg, ROOT, run=run, background=False)
        last = modes._STATE["192.0.2.76"]["last"]
        self.assertFalse(last["ok"])
        self.assertIn("nicht bereit", last["out"])

    def test_parse_current(self):
        m = self.cfg["192.0.2.76"]
        self.assertEqual(modes.parse_current("modus=glm\nglm :8080 200", m), "glm")
        self.assertEqual(modes.parse_current("modus=aus", m), "off")
        self.assertIsNone(modes.parse_current("modus=foo", m))
        self.assertIsNone(modes.parse_current("", m))

    def test_public_status_has_no_commands(self):
        st = modes.status(self.cfg, ROOT, now=0)["192.0.2.76"]
        self.assertNotIn("cmd", str(st))
        self.assertNotIn("/opt/llm-mode.sh", str(st))
        self.assertEqual([o["id"] for o in st["options"]], ["glm", "qwen4"])

    def test_ssh_variant_builds_argv_with_key(self):
        cfg, _ = modes.validate({"192.0.2.60": {**RAW["192.0.2.76"], "user": "u", "key": "keys/k"}})
        argv = modes._argv("192.0.2.60", cfg["192.0.2.60"], ["/opt/llm-mode.sh", "glm"], ROOT)
        self.assertEqual(argv[0], "ssh")
        self.assertIn(str(ROOT / "keys/k"), argv)
        self.assertEqual(argv[-2:], ["u@192.0.2.60", "/opt/llm-mode.sh glm"])


if __name__ == "__main__":
    unittest.main()
