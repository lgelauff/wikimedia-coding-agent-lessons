"""Tests for the data-delete hook adapter (storage policy v5; Annex C step 9; switch 3 of the swap).

It ships log-only: a would-block is recorded and the command runs; nothing it does can stop a
session. Blocking is one constant that must be False in the shipped file. With blocking on, a
block exits 2 and an unreadable event fails closed. Scripts and the app are not covered (see
the policy's tests).

Run: python3 -m unittest agent-tooling.hooks.tests.test_data_delete_guard
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "data_delete_guard.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    SCRIPT = SCRIPT
    HOOKS_JSON = HERE.parent / "hooks.json"

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="hook-", dir=TEST_ROOT))
        self.home = os.path.join(self.tmp, "home")
        self.data = os.path.join(self.home, "agent", "data", "repo", "set")
        os.makedirs(self.data)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_hook(self, event, raw=None):
        env = dict(os.environ, HOME=self.home)
        return subprocess.run([sys.executable, str(self.SCRIPT)], input=raw if raw is not None else json.dumps(event),
                              env=env, capture_output=True, text=True)

    def event(self, cmd):
        return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.tmp, "session_id": "s1"}

    def log_lines(self):
        d = os.path.join(self.home, "agent", "notes", "data-locations", "hook-log")
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            out += [json.loads(x) for x in Path(d, n).read_text().splitlines()]
        return out


class TestHook(Base):
    def test_S9_log_only_records_a_would_block_and_lets_it_run(self):
        r = self.run_hook(self.event("rm -rf %s" % self.data))
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.log_lines()
        self.assertEqual([x["decision"] for x in lines], ["block"])
        self.assertEqual(lines[0]["mode"], "log-only")
        self.assertIn("data root", lines[0]["reason"])

    def test_S9_blocking_ships_off(self):
        self.assertIs(load(self.SCRIPT, "hook_shipped").BLOCKING, False)

    def test_S9_with_blocking_on_a_block_exits_2(self):
        mod = load(self.SCRIPT, "hook_blocking")
        mod.BLOCKING = True
        code, msg = mod.decide(self.event("rm -rf %s" % self.data), self.home)
        self.assertEqual(code, 2)
        self.assertIn("custody.py retire", msg)

    def test_S9_a_delete_shape_that_passes_is_logged_as_pass(self):
        self.run_hook(self.event("rm -rf %s/elsewhere" % self.tmp))
        self.assertEqual([x["decision"] for x in self.log_lines()], ["pass"])

    def test_V1A14_values_and_tokens_are_not_logged(self):
        tok = "ghp_" + "a1B2" * 10
        self.run_hook(self.event("API_KEY=s3cr3tvalue rm -rf %s --header 'Authorization: Bearer %s'" % (self.data, tok)))
        line = json.dumps(self.log_lines())
        self.assertNotIn("s3cr3tvalue", line)
        self.assertNotIn(tok, line)
        self.assertIn("API_KEY=<redacted>", line)

    def test_V1A15_the_hooks_run_on_the_system_python_isolated(self):
        cfg = json.loads(Path(self.HOOKS_JSON).read_text())
        cmds = [h["command"] for v in cfg["hooks"].values() for e in v for h in e["hooks"]]
        for name in ("data_delete_guard.py", "worktree_guard.py"):
            mine = [c for c in cmds if name in c]
            self.assertEqual(len(mine), 1, name)
            self.assertTrue(mine[0].startswith("/usr/bin/python3 -I "), mine[0])

    def test_commands_without_a_delete_shape_are_not_logged(self):
        self.run_hook(self.event("ls -la"))
        self.run_hook({"tool_name": "Read", "tool_input": {"file_path": "/x"}})
        self.assertEqual(self.log_lines(), [])

    def test_log_only_never_stops_a_session_on_bad_input(self):
        r = self.run_hook(None, raw="not json")
        self.assertEqual(r.returncode, 0)


MUTANTS = [
    ("test_S9_log_only_records_a_would_block_and_lets_it_run", "    if shape:\n        record(", "    if False:\n        record("),
    ("test_S9_blocking_ships_off", "BLOCKING = False ", "BLOCKING = True "),
    ("test_S9_with_blocking_on_a_block_exits_2", "    if why and BLOCKING:", "    if False:"),
    ("test_S9_a_delete_shape_that_passes_is_logged_as_pass", "    if shape:\n        record(", "    if why:\n        record("),
    ("test_V1A14_values_and_tokens_are_not_logged", '"command": redact(command)[:2000],', '"command": command[:2000],'),
]


def run_mutant(meth, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (meth, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        hooks = os.path.join(d, "hooks")
        os.makedirs(hooks)
        shutil.copytree(str(HERE.parent.parent / "policies"), os.path.join(d, "policies"),
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
        p = os.path.join(hooks, "data_delete_guard.py")
        Path(p).write_text(src.replace(old, new))
        mutant_cls = type("MutantHook", (TestHook,), {"SCRIPT": Path(p)})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in MUTANTS if not run_mutant(*m)]
        self.assertEqual(survived, [])

    def test_V1A15_mutant_a_python3_on_path_registration_fails_its_test(self):
        d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
        try:
            p = Path(d, "hooks.json")
            p.write_text((HERE.parent / "hooks.json").read_text().replace("/usr/bin/python3 -I ", "python3 "))
            cls = type("MutantHookJson", (TestHook,), {"HOOKS_JSON": p})
            result = unittest.TestResult()
            cls("test_V1A15_the_hooks_run_on_the_system_python_isolated").run(result)
            self.assertFalse(result.wasSuccessful())
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_every_guard_test_has_a_mutant(self):
        covered = {m[0] for m in MUTANTS} | {"test_V1A15_the_hooks_run_on_the_system_python_isolated"}
        exempt = {"test_commands_without_a_delete_shape_are_not_logged",
                  "test_log_only_never_stops_a_session_on_bad_input"}
        missing = [n for n in dir(TestHook) if n.startswith("test_") and n not in covered | exempt]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
