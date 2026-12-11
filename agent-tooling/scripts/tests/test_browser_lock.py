"""Tests for browser_lock.py (per-site lock on the shared Chrome, E3077).

Each test names the failure it catches; removing the matching check in browser_lock.py makes it
fail (mutation controls in MutantControls).

Run: python3 -m unittest agent-tooling.scripts.tests.test_browser_lock
"""
import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "browser_lock.py"


def load(name="browser_lock_under_test", src=None):
    spec = importlib.util.spec_from_file_location(name, str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    if src is None:
        spec.loader.exec_module(mod)
    else:
        exec(compile(src, str(SCRIPT), "exec"), mod.__dict__)
    return mod


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    B = load()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="block-")
        self.clock = Clock()
        self.cfg = self.B.Cfg(self.tmp, now=self.clock)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.B.main(list(argv), cfg=self.cfg)
        return rc, out.getvalue() + err.getvalue()


class TestLock(Base):
    def test_second_session_refused_while_lease_live(self):
        self.assertEqual(self.run_cli("take", "polis-staging", "--holder", "PDR-00", "--minutes", "30")[0], 0)
        rc, msg = self.run_cli("take", "polis-staging", "--holder", "slide-deck", "--minutes", "30")
        self.assertEqual(rc, 1)
        self.assertIn("PDR-00", msg)  # the refused session learns whom to ask

    def test_other_sites_independent(self):
        self.run_cli("take", "polis-staging", "--holder", "PDR-00", "--minutes", "30")
        self.assertEqual(self.run_cli("take", "other-site", "--holder", "slide-deck", "--minutes", "30")[0], 0)

    def test_expired_lease_is_taken_over(self):
        self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.clock.t += 11 * 60
        self.assertEqual(self.run_cli("take", "s", "--holder", "B", "--minutes", "10")[0], 0)
        self.assertTrue(self.B.held_by(self.cfg, "s", "B"))
        self.assertFalse(self.B.held_by(self.cfg, "s", "A"))
        self.assertEqual([n for n in os.listdir(self.cfg.dir)], ["s.json"])  # tombstone cleaned up

    def test_lease_not_expired_one_second_early(self):
        self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.clock.t += 10 * 60 - 1
        self.assertEqual(self.run_cli("take", "s", "--holder", "B", "--minutes", "10")[0], 1)

    def test_check_reports_only_live_own_lease(self):
        self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.assertEqual(self.run_cli("check", "s", "--holder", "A")[0], 0)
        self.assertEqual(self.run_cli("check", "s", "--holder", "B")[0], 1)
        self.clock.t += 601
        self.assertEqual(self.run_cli("check", "s", "--holder", "A")[0], 1)

    def test_release_by_other_refused(self):
        self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.assertEqual(self.run_cli("release", "s", "--holder", "B")[0], 1)
        self.assertTrue(self.B.held_by(self.cfg, "s", "A"))
        self.assertEqual(self.run_cli("release", "s", "--holder", "A")[0], 0)
        self.assertEqual(self.run_cli("check", "s", "--holder", "A")[0], 1)

    def test_renew_only_by_live_holder(self):
        self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.assertEqual(self.run_cli("renew", "s", "--holder", "B", "--minutes", "10")[0], 1)
        self.clock.t += 9 * 60
        self.assertEqual(self.run_cli("renew", "s", "--holder", "A", "--minutes", "10")[0], 0)
        self.clock.t += 9 * 60  # 18 min after take: alive only because of renew
        self.assertTrue(self.B.held_by(self.cfg, "s", "A"))
        self.clock.t += 2 * 60
        self.assertEqual(self.run_cli("renew", "s", "--holder", "A", "--minutes", "10")[0], 1)

    def test_retake_own_live_lease_refused(self):
        self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.assertEqual(self.run_cli("take", "s", "--holder", "A", "--minutes", "10")[0], 1)

    def test_lock_file_created_exclusively(self):
        os.makedirs(self.cfg.dir)
        with open(self.cfg.path("s"), "w") as f:
            f.write("{}")
        with self.assertRaises(self.B.Refused):
            self.B._write_excl(self.cfg, "s", "A", 10)

    def test_unreadable_lock_never_treated_as_free(self):
        os.makedirs(self.cfg.dir)
        with open(self.cfg.path("s"), "w") as f:
            f.write("not json")
        rc, msg = self.run_cli("take", "s", "--holder", "A", "--minutes", "10")
        self.assertEqual(rc, 1)
        self.assertIn("unreadable", msg)

    def test_usage_rejects_traversal_and_long_leases(self):
        for argv in (["take", "../x", "--holder", "A", "--minutes", "10"],
                     ["take", "S", "--holder", "A", "--minutes", "10"],
                     ["take", "s", "--holder", "A", "--minutes", "241"],
                     ["take", "s", "--holder", "A", "--minutes", "0"],
                     ["take", "s", "--minutes", "10"],
                     ["check", "s", "--holder", "A", "--minutes", "5"],
                     ["status", "a/b"]):
            self.assertEqual(self.run_cli(*argv)[0], 2, argv)
        self.assertFalse(os.path.exists(self.cfg.dir))

    def test_status_lists_holders(self):
        self.run_cli("take", "s", "--holder", "PDR-00", "--minutes", "10")
        rc, msg = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("held by PDR-00", msg)


class MutantControls(unittest.TestCase):
    """Remove one check; the named test must fail. Proves the tests can catch."""

    def mutant(self, old, new, test):
        src = SCRIPT.read_text()
        self.assertIn(old, src)
        mod = load("browser_lock_mutant", src.replace(old, new, 1))
        case = type("M", (TestLock,), {"B": mod})
        result = unittest.TestResult()
        case(test).run(result)
        self.assertTrue(result.failures or result.errors, "mutant survived: %s" % test)

    def test_live_lease_check(self):
        self.mutant('if h["until"] > cfg.now():\n            raise Refused(describe',
                    'if False:\n            raise Refused(describe', "test_second_session_refused_while_lease_live")

    def test_release_holder_check(self):
        self.mutant('or h["holder"] != holder:', 'or False:', "test_release_by_other_refused")

    def test_check_expiry(self):
        self.mutant('h["holder"] == holder and h["until"] > cfg.now()\n',
                    'h["holder"] == holder\n', "test_check_reports_only_live_own_lease")

    def test_max_minutes(self):
        self.mutant("not 0 < minutes <= MAX_MIN", "not 0 < minutes", "test_usage_rejects_traversal_and_long_leases")

    def test_site_name_check(self):
        self.mutant("if not rest or not SITE_RE.match(rest[0]):", "if not rest:",
                    "test_usage_rejects_traversal_and_long_leases")

    def test_unreadable(self):
        self.mutant('"until": float("inf")', '"until": 0', "test_unreadable_lock_never_treated_as_free")


if __name__ == "__main__":
    unittest.main()
