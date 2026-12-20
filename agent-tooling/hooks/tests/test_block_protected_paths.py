"""Tests for the block_protected_paths hook: event in, exit code out, and the plugin wiring."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent.parent


class Hook(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name

    def run_hook(self, event):
        raw = event if isinstance(event, str) else json.dumps(event)
        return subprocess.run([sys.executable, str(HOOKS / "block_protected_paths.py")], input=raw, text=True,
                              capture_output=True, env=dict(os.environ, HOME=self.home), timeout=30)

    def bash(self, command):
        return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": self.home}

    def test_blocks_with_a_reason(self):
        r = self.run_hook(self.bash("cat ~/Data_pii/x"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("off limits", r.stderr)

    def test_lets_ordinary_work_through(self):
        for e in (self.bash("ls"), {"tool_name": "Read", "tool_input": {"file_path": "/x"}}):
            r = self.run_hook(e)
            self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_unreadable_event_fails_closed(self):
        self.assertEqual(self.run_hook("{not json").returncode, 2)

    def test_wired_once_for_bash_behind_the_wrapper(self):
        cfg = json.loads((HOOKS / "hooks.json").read_text(encoding="utf-8"))
        mine = [(e.get("matcher"), h["command"]) for e in cfg["hooks"]["PreToolUse"] for h in e["hooks"]
                if "/block_protected_paths.py" in h["command"]]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0][0], "Bash")
        self.assertIn("fail_closed.sh", mine[0][1])


if __name__ == "__main__":
    unittest.main()
