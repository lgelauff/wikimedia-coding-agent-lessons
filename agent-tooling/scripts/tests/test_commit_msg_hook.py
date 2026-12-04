"""Tests for git-hooks/commit-msg: a Claude co-author trailer is rejected, the agreed
"Prepared with Claude <model>" line and human co-authors pass, and git itself honours the hook.

Run: python3 -m unittest agent-tooling.scripts.tests.test_commit_msg_hook
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HOOK_DIR = Path(__file__).resolve().parent.parent.parent / "git-hooks"
HOOK = HOOK_DIR / "commit-msg"


def run_hook(message):
    with tempfile.NamedTemporaryFile("w", suffix=".msg", delete=False) as f:
        f.write(message)
        path = f.name
    try:
        return subprocess.run([str(HOOK), path], capture_output=True, text=True)
    finally:
        os.unlink(path)


class CommitMsgHook(unittest.TestCase):
    def test_rejects_harness_trailer(self):
        r = run_hook("fix: thing\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Prepared with Claude", r.stderr)

    def test_rejects_case_and_spacing_variants(self):
        for line in ("co-authored-by: claude <x@y>",
                     "  CO-AUTHORED-BY: Someone <noreply@anthropic.com>",
                     "Co-authored-by: Claude Sonnet 5.5 <noreply@anthropic.com>\r"):
            with self.subTest(line=line):
                self.assertEqual(run_hook(f"subject\n\n{line}\n").returncode, 1)

    def test_allows_prepared_with_line(self):
        self.assertEqual(run_hook("subject\n\nbody\n\nPrepared with Claude Opus 5.5\n").returncode, 0)

    def test_allows_human_co_author(self):
        self.assertEqual(run_hook("subject\n\nCo-Authored-By: Ada <ada@example.org>\n").returncode, 0)

    def test_ignores_comment_lines(self):
        msg = "subject\n\n# Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"
        self.assertEqual(run_hook(msg).returncode, 0)

    def test_mentioning_claude_in_body_is_fine(self):
        self.assertEqual(run_hook("docs: explain the Co-Authored-By ruling for Claude sessions\n").returncode, 0)

    def test_git_honours_the_hook(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                   "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}
            g = lambda *a: subprocess.run(["git", "-C", d, *a], capture_output=True, text=True, env=env)
            g("init", "-q")
            g("config", "core.hooksPath", str(HOOK_DIR))
            Path(d, "f").write_text("x")
            g("add", "f")
            # pre-commit (detect-secrets) also lives in HOOK_DIR; opt out so only commit-msg is tested.
            env["ALLOW_MISSING_DETECT_SECRETS"] = "1"
            bad = g("commit", "-q", "-m", "s", "-m", "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("co-author trailer", bad.stderr)
            good = g("commit", "-q", "-m", "s", "-m", "Prepared with Claude Opus 5.5")
            self.assertEqual(good.returncode, 0, good.stderr)


if __name__ == "__main__":
    unittest.main()
