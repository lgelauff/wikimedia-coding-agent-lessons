"""Tests for harness_check.py: on a made-up home and repo, each kind of drift must be found.

Run: python3 -m unittest agent-tooling.scripts.tests.test_harness_check
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import harness_check as hc  # noqa: E402

GATE = '"${CLAUDE_PLUGIN_ROOT}/hooks/fail_closed.sh" "${CLAUDE_PLUGIN_ROOT}/hooks/block_ssh.py"'


def hooks(command):
    return {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}]}


class HarnessCheck(unittest.TestCase):
    def setUp(self):
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.home, self.repo = Path(tmp, "home"), Path(tmp, "repo")
        self.tool = self.repo / "agent-tooling"
        self.cache = self.home / "cache"
        self.put(self.tool / ".claude-plugin" / "plugin.json", {"version": "1.2.0"})
        self.put(self.tool / "hooks" / "hooks.json", {"hooks": hooks(GATE)})
        for n in hc.GIT_HOOKS:
            self.put(self.tool / "git-hooks" / n, "#!/bin/sh\n# %s\n" % n)
            (self.tool / "git-hooks" / n).chmod(0o755)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.git("add", ".")
        self.git("config", "core.hooksPath", "agent-tooling/git-hooks")
        shutil.copytree(self.tool, self.cache)
        self.entry = {"scope": "user", "version": "1.2.0", "installPath": str(self.cache)}
        self.installed(self.entry)
        self.conf = {"attribution": {"commit": "Prepared with Claude", "pr": ""},
                     "permissions": {"allow": ["Bash(git status)"], "deny": list(hc.DENY)},
                     "hooks": hooks("python3 ~/.claude/hooks/block_db_writes.py")}
        self.save()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def installed(self, *entries):
        self.put(self.home / ".claude" / "plugins" / "installed_plugins.json", {"plugins": {hc.PLUGIN: list(entries)}})

    def save(self):
        self.put(self.home / ".claude" / "settings.json", self.conf)

    def run_check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = hc.main(["--home", str(self.home), "--repo", str(self.repo)])
        return code, out.getvalue()

    def finds(self, label, text):
        code, out = self.run_check()
        lines = [l for l in out.splitlines() if l.startswith("FINDING") and " %s: " % label in l]
        self.assertTrue(any(text in l for l in lines), out)
        self.assertEqual(code, 1, out)

    def test_a_machine_in_order_is_clean(self):
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("ok  "), 7)

    def test_an_old_plugin(self):
        self.installed(dict(self.entry, version="0.22.0"))
        self.finds("plugin", "installed 0.22.0, this repo has 1.2.0")

    def test_same_version_with_other_files(self):
        self.put(self.tool / "hooks" / "hooks.json", {"hooks": hooks(GATE), "x": 1})
        self.finds("plugin", "bump the version")

    def test_project_pins(self):
        self.installed(self.entry, dict(self.entry, scope="project", version="0.10.0"))
        self.finds("pins", "0.10.0")

    def test_git_hooks_missing_stale_or_not_executable(self):
        live = self.home / "hooks"
        shutil.copytree(self.tool / "git-hooks", live)
        self.git("config", "core.hooksPath", str(live))
        (live / "commit-msg").unlink()
        self.put(live / "pre-commit", "#!/bin/sh\n# old\n")
        self.finds("git-hooks", "commit-msg is missing")
        self.finds("git-hooks", "not this repo's version")
        (live / "pre-commit").chmod(0o644)
        self.finds("git-hooks", "not executable")

    def test_a_copied_pre_push_is_a_finding_although_it_is_the_same_file(self):
        live = self.home / "hooks"
        shutil.copytree(self.tool / "git-hooks", live)
        self.git("config", "core.hooksPath", str(live))
        self.finds("git-hooks", "lets every push through")

    def test_a_hook_wired_twice_also_behind_the_wrapper(self):
        self.conf["hooks"] = hooks("python3 ~/.claude/hooks/block_ssh.py")
        self.save()
        self.finds("duplicates", "block_ssh")

    def test_attribution(self):
        self.conf["attribution"] = {"commit": "Co-Authored-By: Claude"}
        self.save()
        self.finds("attribution", "Co-Authored-By")
        del self.conf["attribution"]
        self.save()
        self.finds("attribution", "no \"attribution\"")

    def test_missing_deny_rule(self):
        self.conf["permissions"]["deny"].pop()
        self.save()
        self.finds("deny", "voice-samples")

    def test_risky_allow_rule(self):
        self.conf["permissions"]["allow"].append("Bash(uv run *)")
        self.save()
        self.finds("allowlist", "uv run")

    def test_what_cannot_be_read_is_exit_2_not_ok(self):
        self.put(self.home / ".claude" / "settings.json", "{not json")
        code, out = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("NOT CHECKED  deny", out)


if __name__ == "__main__":
    unittest.main()
