"""Tests for clone_dedup.py: dry run by default; only byte-identical files >= 64 KiB are replaced
by `cp -c` clones; nothing is ever deleted.  Run: python3 -m unittest agent-tooling.scripts.tests.test_clone_dedup"""
import importlib.util
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("cd", os.path.join(HERE, "..", "clone_dedup.py"))
cd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cd)
BIG = b"x" * (128 * 1024)


def w(p, b):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(b)


class T(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.k = os.path.join(self.t.name, "keep")
        self.d = os.path.join(self.t.name, "dup")
        for root in (self.k, self.d):
            w(os.path.join(root, "same.bin"), BIG)
            w(os.path.join(root, "small.bin"), b"y" * 100)
        w(os.path.join(self.k, "diff.bin"), BIG)
        w(os.path.join(self.d, "diff.bin"), BIG[:-1] + b"z")      # same size, one byte differs
        w(os.path.join(self.d, "only-dup.bin"), BIG)
        self.ino = lambda r, n: os.stat(os.path.join(r, n)).st_ino

    def tearDown(self):
        self.t.cleanup()

    def files(self):
        return sorted(os.listdir(self.d))

    def test_dry_run_is_default_and_changes_nothing(self):
        before = self.files()
        self.assertEqual(cd.main([self.k, self.d]), 0)
        self.assertEqual(self.files(), before)
        self.assertEqual(open(os.path.join(self.d, "same.bin"), "rb").read(), BIG)

    def test_apply_clones_only_identical_big_files_and_deletes_nothing(self):
        before = self.files()
        mtime = os.stat(os.path.join(self.d, "same.bin")).st_mtime_ns
        self.assertEqual(cd.main([self.k, self.d, "--apply"]), 0)
        self.assertEqual(self.files(), before)                    # no file added or removed
        for n in ("same.bin", "small.bin", "only-dup.bin"):
            self.assertTrue(os.path.exists(os.path.join(self.d, n)))
        self.assertEqual(open(os.path.join(self.d, "diff.bin"), "rb").read(), BIG[:-1] + b"z")
        self.assertEqual(open(os.path.join(self.d, "same.bin"), "rb").read(), BIG)
        self.assertEqual(os.stat(os.path.join(self.d, "same.bin")).st_mtime_ns, mtime)

    def test_exclude_and_same_dir_refused(self):
        self.assertEqual(cd.main([self.k, self.d, "--exclude", "same.bin", "--apply"]), 0)
        with self.assertRaises(SystemExit):
            cd.main([self.k, self.k])


if __name__ == "__main__":
    unittest.main()
