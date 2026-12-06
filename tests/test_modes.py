"""Tests for modes.py (GPU mode switch per machine, e.g. a crosscheck model OR two instances of another model).

Nothing is executed: the command runner is a fake that records the argument lists and answers with canned
output. Addresses are RFC 5737 (192.0.2.x). Rules under test: the config is the only source of commands (a
request names a host and an option id, nothing else), lines from the config page are split like a shell line but
never run through a shell, unknown ids are refused, one switch at a time per host, the status output is parsed
into an option id / "off" / unknown, the public status carries no commands, and the form round trip is lossless.
"""
import pathlib
import unittest
from types import SimpleNamespace

import modes

ROOT = pathlib.Path("/tmp")
RAW = {"192.0.2.76": {"label": "pc-76 GPU", "status": ["/opt/llm-mode.sh", "status"],
                      "options": [{"id": "glm", "label": "GLM", "cmd": ["/opt/llm-mode.sh", "glm"]},
                                  {"id": "qwen4", "label": "Qwen4", "cmd": ["/opt/llm-mode.sh", "qwen4"]}]}}
KEYS = lambda errs: sorted({k for k, _ in errs})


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

    def test_validate_drops_bad_entries_with_a_reason_per_host(self):
        bad = {"192.0.2.1": {"status": ["x"], "options": [{"id": "a", "cmd": ["a"]}]},             # one option only
               "192.0.2.2": {"status": "", "options": RAW["192.0.2.76"]["options"]},               # no status command
               "192.0.2.3": {"status": ["s"], "options": [{"id": "A B", "cmd": ["a"]}, {"id": "b", "cmd": ["b"]}]},
               "bad host!": RAW["192.0.2.76"],
               "192.0.2.5": {**RAW["192.0.2.76"], "status_re": "("}}
        clean, errs = modes.validate(bad)
        self.assertEqual(clean, {})
        self.assertEqual(KEYS(errs), ["mode.cfg_host", "mode.cfg_id", "mode.cfg_options", "mode.cfg_re", "mode.cfg_status"])
        self.assertIn(("mode.cfg_options", {"host": "192.0.2.1"}), errs)
        self.assertEqual(modes.validate(None), ({}, []))
        self.assertEqual(modes.validate({}), ({}, []))

    def test_lines_are_split_like_a_shell_but_never_run_by_one(self):
        clean, errs = modes.validate({"192.0.2.7": {"status": "/opt/m.sh status",
            "options": [{"id": "a", "cmd": "/opt/m.sh 'two words'; rm -rf /"}, {"id": "b", "cmd": "/opt/m.sh b"}]}})
        self.assertEqual(errs, [])
        # ';' and 'rm' are plain arguments of /opt/m.sh - there is no shell that would read them
        self.assertEqual(clean["192.0.2.7"]["options"][0]["cmd"], ["/opt/m.sh", "two words;", "rm", "-rf", "/"])
        run = FakeRun()
        modes.switch("192.0.2.7", "a", clean, ROOT, run=run, background=False)
        self.assertEqual(run.calls[0][0], "/opt/m.sh")

    def test_unbalanced_quotes_and_reserved_ids_are_refused(self):
        _, errs = modes.validate({"192.0.2.8": {"status": "s", "options": [{"id": "a", "cmd": "x 'open"}, {"id": "b", "cmd": "y"}]}})
        self.assertIn(("mode.cfg_cmd", {"host": "192.0.2.8", "id": "a"}), errs)
        _, errs = modes.validate({"192.0.2.9": {"status": "s", "options": [{"id": "off", "cmd": "x"}, {"id": "b", "cmd": "y"}]}})
        self.assertEqual(KEYS(errs), ["mode.cfg_id"])

    def test_form_round_trip_is_lossless(self):
        form = modes.to_form(self.cfg)
        self.assertEqual(form["192.0.2.76"]["status"], "/opt/llm-mode.sh status")
        self.assertEqual(form["192.0.2.76"]["status_re"], "")            # default pattern shown as empty
        again, errs = modes.validate(form)
        self.assertEqual((again, errs), (self.cfg, []))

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

    def test_unload_needs_its_command_and_runs_exactly_it(self):
        run = FakeRun("modus=off\n")
        # without off_cmd there is no unload: "off" is refused and nothing runs
        self.assertEqual(modes.switch("192.0.2.76", "off", self.cfg, ROOT, run=run, background=False), (False, "mode.unknown"))
        self.assertEqual(run.calls, [])
        cfg, errs = modes.validate({"192.0.2.76": {**RAW["192.0.2.76"], "off_cmd": "/opt/llm-mode.sh off"}})
        self.assertEqual(errs, [])
        self.assertEqual(modes.switch("192.0.2.76", "off", cfg, ROOT, run=run, background=False), (True, "mode.started"))
        self.assertEqual(run.calls[0], ["/opt/llm-mode.sh", "off"])
        st = modes.status(cfg, ROOT, now=modes._STATE["192.0.2.76"]["at"])["192.0.2.76"]
        self.assertEqual((st["current"], st["can_off"], st["last"]["mode"]), ("off", True, "off"))

    def test_one_mode_is_enough_with_an_unload_command(self):
        one = {"status": "/opt/m.ps1 status", "options": [{"id": "basalt", "cmd": "/opt/m.ps1 basalt"}]}
        self.assertEqual(modes.validate({"192.0.2.6": one})[1], [("mode.cfg_options", {"host": "192.0.2.6"})])
        clean, errs = modes.validate({"192.0.2.6": {**one, "off_cmd": "/opt/m.ps1 off"}})
        self.assertEqual(errs, [])
        self.assertEqual(clean["192.0.2.6"]["off_cmd"], ["/opt/m.ps1", "off"])

    def test_unload_round_trip_and_bad_unload_line(self):
        cfg, _ = modes.validate({"192.0.2.76": {**RAW["192.0.2.76"], "off_cmd": ["/opt/llm-mode.sh", "off"]}})
        form = modes.to_form(cfg)
        self.assertEqual(form["192.0.2.76"]["off_cmd"], "/opt/llm-mode.sh off")
        self.assertEqual(modes.validate(form), (cfg, []))
        _, errs = modes.validate({"192.0.2.76": {**RAW["192.0.2.76"], "off_cmd": "x 'open"}})
        self.assertEqual(errs, [("mode.cfg_cmd", {"host": "192.0.2.76", "id": "off"})])

    def test_status_answer_from_before_a_switch_is_dropped(self):
        # live bug: a background status started before an unload answered "basalt" after it and overwrote "off"
        modes.refresh("192.0.2.76", self.cfg["192.0.2.76"], ROOT, run=FakeRun("modus=qwen4\n"))
        def slow_old_answer(argv, **kw):
            st = modes._STATE["192.0.2.76"]                # a switch starts while this status command runs
            st["gen"] = st.get("gen", 0) + 1
            return SimpleNamespace(returncode=0, stdout="modus=glm\n", stderr="")
        modes.refresh("192.0.2.76", self.cfg["192.0.2.76"], ROOT, run=slow_old_answer)
        self.assertEqual(modes._STATE["192.0.2.76"]["current"], "qwen4")      # the stale "glm" was not stored
        self.assertNotIn("192.0.2.76", modes._REFRESHING)

    def test_public_status_without_unload(self):
        self.assertFalse(modes.status(self.cfg, ROOT, now=0)["192.0.2.76"]["can_off"])

    def test_ssh_variant_builds_argv_with_key(self):
        cfg, _ = modes.validate({"192.0.2.60": {**RAW["192.0.2.76"], "user": "u", "key": "keys/k"}})
        argv = modes._argv("192.0.2.60", cfg["192.0.2.60"], ["/opt/llm-mode.sh", "glm"], ROOT)
        self.assertEqual(argv[0], "ssh")
        self.assertIn(str(ROOT / "keys/k"), argv)
        self.assertEqual(argv[-2:], ["u@192.0.2.60", "/opt/llm-mode.sh glm"])


if __name__ == "__main__":
    unittest.main()
