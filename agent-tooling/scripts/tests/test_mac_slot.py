"""Tests for mac_slot.py (storage policy v5, M8; Annex C step 6).

Annex C 6: `take` refuses under the floor; a dead owner is reported as stale. Plus the atomic
take, the memory headroom and `wait`'s deadline. MutantControls: each check removed, its test
must fail.

Run: python3 -m unittest agent-tooling.scripts.tests.test_mac_slot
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
SCRIPT = HERE.parent / "mac_slot.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))
GIB = 1 << 30
MB = 1 << 20


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


slot_mod = load(SCRIPT, "mac_slot_under_test")


def dead_pid():
    p = subprocess.Popen(["/usr/bin/true"])
    p.wait()
    return p.pid


class Base(unittest.TestCase):
    S = slot_mod

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="slot-", dir=TEST_ROOT))
        self.free = 100 * GIB
        self.room = 8 * GIB
        self.cfg = self.S.Cfg(self.tmp, free=lambda p: self.free, headroom=lambda: self.room)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def take(self, job="j1", rss=200 * MB, write=2 * GIB, pid=None):
        return self.S.take(self.cfg, job, rss, write, os.getpid() if pid is None else pid)


class TestStep6Slot(Base):
    def test_S6_3_take_refuses_under_the_floor(self):
        self.free = 12 * GIB
        with self.assertRaises(self.S.Refused) as c:
            self.take(write=3 * GIB)
        self.assertIn("10 GiB floor", str(c.exception))
        self.assertFalse(os.path.exists(self.cfg.lock))
        self.take(write=1 * GIB)                     # 12 - 1 > 10: granted

    def test_S6_4_a_dead_owner_is_reported_as_stale_and_not_broken(self):
        pid = dead_pid()
        self.take(pid=pid)
        with self.assertRaises(self.S.Refused) as c:
            self.take(job="j2")
        self.assertIn("STALE", str(c.exception))
        self.assertEqual(json.loads(Path(self.cfg.lock).read_text())["pid"], pid)   # not broken
        self.S.release(self.cfg, "j1", stale=True)
        self.take(job="j2")

    def test_S6_4b_stale_release_refuses_a_live_owner(self):
        self.take()
        with self.assertRaises(self.S.Refused):
            self.S.release(self.cfg, "j1", stale=True)
        self.assertTrue(os.path.exists(self.cfg.lock))

    def test_V1A16_a_reused_pid_is_not_a_live_owner(self):
        self.take()                                   # our own pid: alive
        lock = json.loads(Path(self.cfg.lock).read_text())
        lock["start"] = "Mon Jan  1 00:00:00 1990"    # the owner that held this pid is long gone
        Path(self.cfg.lock).write_text(json.dumps(lock))
        with self.assertRaises(self.S.Refused) as c:
            self.take(job="j2")
        self.assertIn("STALE", str(c.exception))

    def test_M8_take_is_exclusive(self):
        self.take()
        with self.assertRaises(self.S.Refused) as c:
            self.take(job="j2")
        self.assertIn("running", str(c.exception))

    def test_M8_headroom_must_cover_twice_the_declared_memory(self):
        self.room = 500 * MB
        with self.assertRaises(self.S.Refused) as c:
            self.take(rss=300 * MB)
        self.assertIn("twice", str(c.exception))
        self.take(rss=250 * MB)

    def test_M8_wait_gives_up_at_its_deadline(self):
        self.take()
        t = [0.0]
        calls = []

        def sleep(s):
            calls.append(s)
            if len(calls) > 100:
                raise RuntimeError("wait never reached its deadline")
            t[0] += s
        cfg = self.S.Cfg(self.tmp, free=lambda p: self.free, headroom=lambda: self.room,
                         now=lambda: t[0], sleep=sleep)
        with self.assertRaises(self.S.Refused) as c:
            self.S.wait(cfg, "j2", 100 * MB, GIB, os.getpid(), 120)
        self.assertIn("deadline", str(c.exception))


class TestInvocation(unittest.TestCase):
    def test_bare_invocation_is_refused_with_usage(self):
        r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Usage:", r.stdout)


MUTANTS = [
    ("TestStep6Slot.test_S6_3_take_refuses_under_the_floor",
     "    if free - write < DISK_FLOOR:", "    if False:"),
    ("TestStep6Slot.test_S6_4_a_dead_owner_is_reported_as_stale_and_not_broken",
     '    state = "running" if owner_alive(cfg, h) else', '    state = "running" if True else'),
    ("TestStep6Slot.test_S6_4b_stale_release_refuses_a_live_owner",
     '    if stale and owner_alive(cfg, h):', "    if False:"),
    ("TestStep6Slot.test_V1A16_a_reused_pid_is_not_a_live_owner",
     '    return not h.get("start") or cfg.proc_start(pid) == h["start"]', "    return True"),
    ("TestStep6Slot.test_M8_take_is_exclusive",
     '    if h is not None:\n        raise Refused("slot " + describe(cfg, h))',
     '    if False:\n        raise Refused("slot " + describe(cfg, h))\n    if os.path.exists(cfg.lock):\n        os.remove(cfg.lock)'),
    ("TestStep6Slot.test_M8_headroom_must_cover_twice_the_declared_memory",
     "    if room < 2 * rss:", "    if room < rss:"),
    ("TestStep6Slot.test_M8_wait_gives_up_at_its_deadline",
     "            if cfg.now() >= end:", "            if False:"),
]


def run_mutant(test_id, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, "mac_slot.py")
        Path(p).write_text(src.replace(old, new))
        mod = load(p, "slot_mutant_%d" % abs(hash(test_id)))
        cls_name, meth = test_id.split(".")
        mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {"S": mod})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in MUTANTS if not run_mutant(*m)]
        self.assertEqual(survived, [])

    def test_every_guard_test_has_a_mutant(self):
        covered = {m[0] for m in MUTANTS}
        missing = ["TestStep6Slot.%s" % n for n in dir(TestStep6Slot)
                   if n.startswith("test_") and "TestStep6Slot.%s" % n not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
