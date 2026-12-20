"""Tests for claude_copy_budget.py: it must refuse the 2026-12-15 failure (a huge main .claude/
copied into a new worktree) and pass a small one.  Run: python3 -m unittest agent-tooling.scripts.tests.test_claude_copy_budget"""
import importlib.util
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("ccb", os.path.join(HERE, "..", "claude_copy_budget.py"))
ccb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ccb)
GIB = ccb.GIB


def make_repo(d):
    subprocess.run(["git", "init", "-q", d], check=True)
    with open(os.path.join(d, ".gitignore"), "w") as f:
        f.write(".claude/\n")
    os.makedirs(os.path.join(d, ".claude", "worktrees", "w1"))
    os.makedirs(os.path.join(d, ".claude", "data"))


def sparse(path, size):
    with open(path, "wb") as f:
        f.truncate(size)


class T(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = self.t.name
        make_repo(self.d)

    def tearDown(self):
        self.t.cleanup()

    def test_big_data_is_measured_and_refused(self):
        sparse(os.path.join(self.d, ".claude", "data", "big.bin"), 14 * GIB)  # the 12-15 case
        total, by_top = ccb.measure(self.d)
        self.assertEqual(total, 14 * GIB)
        self.assertEqual(list(by_top), [".claude/data"])
        self.assertTrue(ccb.judge(total, 12 * GIB))          # 12 GiB free, 14 GiB copy
        self.assertTrue(ccb.judge(total, 100 * GIB))         # limit exceeded even with space

    def test_small_copy_passes(self):
        sparse(os.path.join(self.d, ".claude", "data", "x"), 10 * 1024 * 1024)
        total, _ = ccb.measure(self.d)
        self.assertEqual(ccb.judge(total, 50 * GIB), [])

    def test_floor_applies_to_small_copy(self):
        self.assertTrue(ccb.judge(500 * 1024 * 1024, 20 * GIB))  # 19.5 GiB left < 20

    def test_worktrees_and_lock_not_counted(self):
        sparse(os.path.join(self.d, ".claude", "worktrees", "w1", "huge"), 5 * GIB)
        sparse(os.path.join(self.d, ".claude", "scheduled_tasks.lock"), 5 * GIB)
        self.assertEqual(ccb.measure(self.d)[0], 0)

    def test_cli_exit_codes(self):
        sparse(os.path.join(self.d, ".claude", "data", "big.bin"), 2 * GIB)
        self.assertEqual(ccb.main([self.d]), 1)                      # over 1 GiB limit
        self.assertEqual(ccb.main([self.d, "--limit-gib", "5", "--floor-gib", "0"]), 0)
        self.assertEqual(ccb.main([os.path.join(self.d, "nope")]), 2)


if __name__ == "__main__":
    unittest.main()
