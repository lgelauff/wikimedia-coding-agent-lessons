"""Tests for worktree_guard.py (storage policy v5, M6; Annex C step 7).

The first test is the F5 pool-reuse case (Annex C, "Open before the build"): the app hands an old
worktree to a new session and copies every git-ignored file under the main checkout's `.claude/`
into it. Whether that copy overwrites the worktree's own file at the same path is untested on
the app (it could not be triggered on demand), so the guard must catch it either way: a file the
worktree had at the last run, whose bytes now equal main's file at the same path, is reported as
OVERWRITTEN; files equal to main's are reported as a copy of main (a T8 duplicate), not as the
worktree's own data.

"Fails on the old behaviour": MutantControls loads a copy of the guard with exactly one guard
removed and the named test must fail against it (same pattern as test_custody).

Fixtures live under the D48 staging test roots when that folder exists, else the system temp
folder. Large files are sparse (APFS), so a 5 GiB scratch total costs no disk.

Run: python3 -m unittest agent-tooling.scripts.tests.test_worktree_guard
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "worktree_guard.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))
MB = 10 ** 6
GIB = 1 << 30
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
       "-c", "init.defaultBranch=main"]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = load(SCRIPT, "worktree_guard_under_test")


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def sparse(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)


def git(cwd, *args):
    subprocess.run(GIT + ["-C", cwd] + list(args), check=True, capture_output=True)


def pool_copy(main, wt):
    """What the app does when it sets up a session's worktree (F5): copy every git-ignored file
    under main's .claude/ into the worktree, skipping .claude/worktrees/; timestamps not kept."""
    src = os.path.join(main, ".claude")
    for d, dirs, files in os.walk(src):
        rel = os.path.relpath(d, src)
        if rel == "worktrees" or rel.startswith("worktrees" + os.sep):
            dirs[:] = []
            continue
        dirs[:] = [x for x in dirs if not (rel == "." and x == "worktrees")]
        for n in files:
            dst = os.path.join(wt, ".claude", rel, n)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(os.path.join(d, n), dst)


class Base(unittest.TestCase):
    G = guard

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="wtguard-", dir=TEST_ROOT))
        self.home = os.path.join(self.tmp, "home")
        self.dev = os.path.join(self.home, "dev")
        self.main = os.path.join(self.dev, "repo")
        os.makedirs(self.main)
        git(self.main, "init", "-q")
        write(os.path.join(self.main, ".gitignore"), b".claude/\ndata/\nnode_modules/\n")
        write(os.path.join(self.main, "README"), b"r\n")
        git(self.main, "add", ".gitignore", "README")
        git(self.main, "commit", "-q", "-m", "init")
        self.wt = os.path.join(self.main, ".claude", "worktrees", "w1")
        git(self.main, "worktree", "add", "-q", "-b", "w1", self.wt)
        self.cfg = self.mkcfg()

    def mkcfg(self, **kw):
        base = dict(repo_parents=[self.dev])
        base.update(kw)
        return self.G.Cfg(self.home, **base)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def scan(self):
        return self.G.scan_worktree(self.cfg, self.wt)

    def text(self, rep):
        return "\n".join(rep["findings"])


# ============================================================== F5 pool reuse (first test)

class TestF5PoolReuse(Base):
    def test_F5_pool_reuse_overwriting_a_worktrees_own_file_is_reported(self):
        # naive: a guard that only sums ignored bytes sees nothing wrong; the notes are gone.
        write(os.path.join(self.main, ".claude", "note.md"), b"main's notes\n")
        write(os.path.join(self.main, ".claude", "big.bin"), os.urandom(200000))
        write(os.path.join(self.wt, ".claude", "note.md"), b"the worktree's own notes\n")
        first = self.scan()                                   # session start: baseline
        self.assertEqual(first["overwritten"], [])
        pool_copy(self.main, self.wt)                         # the app reuses w1 for a new session
        rep = self.scan()
        self.assertEqual(rep["overwritten"], [".claude/note.md"])
        self.assertIn("OVERWRITTEN", self.text(rep))
        self.assertIn(".claude/note.md", self.text(rep))

    def test_F5_files_equal_to_mains_are_a_copy_of_main_not_the_worktrees_own_data(self):
        write(os.path.join(self.main, ".claude", "big.bin"), os.urandom(300000))
        write(os.path.join(self.main, ".claude", "sub", "x.txt"), b"x\n")
        write(os.path.join(self.wt, ".claude", "mine.md"), b"mine\n")
        pool_copy(self.main, self.wt)
        rep = self.scan()
        self.assertEqual(sorted(rep["copy_of_main"]), [".claude/big.bin", ".claude/sub/x.txt"])
        self.assertEqual(rep["own_bytes"], len(b"mine\n"))
        self.assertIn("copy of main", self.text(rep))

    def test_F5_a_normal_edit_is_not_reported_as_overwritten(self):
        write(os.path.join(self.main, ".claude", "note.md"), b"main's notes\n")
        write(os.path.join(self.wt, ".claude", "note.md"), b"own v1\n")
        self.scan()
        write(os.path.join(self.wt, ".claude", "note.md"), b"own v2, edited by its session\n")
        rep = self.scan()
        self.assertEqual(rep["overwritten"], [])

    def test_F5_a_same_size_file_with_other_bytes_is_not_a_copy_of_main(self):
        write(os.path.join(self.main, ".claude", "a.bin"), b"A" * 1000)
        write(os.path.join(self.wt, ".claude", "a.bin"), b"B" * 1000)
        rep = self.scan()
        self.assertEqual(rep["copy_of_main"], [])
        self.assertEqual(rep["own_bytes"], 1000)


# ============================================================== Annex C step 7

class TestStep7(Base):
    def test_S7_1_a_worktree_with_a_60MB_ignored_file_is_reported_one_with_1MB_is_not(self):
        sparse(os.path.join(self.wt, "data", "big.bin"), 60 * MB)
        rep = self.scan()
        self.assertIn("ignored data", self.text(rep))
        self.assertTrue(rep["over_limit"])
        os.remove(os.path.join(self.wt, "data", "big.bin"))
        sparse(os.path.join(self.wt, "data", "small.bin"), 1 * MB)
        rep = self.scan()
        self.assertFalse(rep["over_limit"])
        self.assertNotIn("ignored data", self.text(rep))

    def test_S7_2_60MB_in_marked_scratch_is_not_reported_but_counted(self):
        scratch = os.path.join(self.wt, ".claude", "scratch")
        write(os.path.join(scratch, self.G.ROOT_MARKER), b"")
        sparse(os.path.join(scratch, "job", "x.bin"), 60 * MB)
        rep = self.scan()
        self.assertFalse(rep["over_limit"])
        self.assertEqual(rep["scratch_bytes"], 60 * MB)
        self.assertEqual(rep["own_bytes"], 0)

    def test_S7_2b_unmarked_scratch_is_ordinary_ignored_data(self):
        sparse(os.path.join(self.wt, ".claude", "scratch", "job", "x.bin"), 60 * MB)
        rep = self.scan()
        self.assertTrue(rep["over_limit"])
        self.assertEqual(rep["scratch_bytes"], 0)

    def test_S7_2c_session_scratch_over_1GiB_is_reported(self):
        scratch = os.path.join(self.wt, ".claude", "scratch")
        write(os.path.join(scratch, self.G.ROOT_MARKER), b"")
        sparse(os.path.join(scratch, "job", "x.bin"), GIB + MB)
        rep = self.scan()
        self.assertIn("scratch over 1 GiB", self.text(rep))

    def test_S7_3_total_home_disk_scratch_over_5GiB_is_reported(self):
        scratch = os.path.join(self.wt, ".claude", "scratch")
        write(os.path.join(scratch, self.G.ROOT_MARKER), b"")
        sparse(os.path.join(scratch, "job", "x.bin"), GIB - MB)
        mac = os.path.join(self.home, "agent", "scratch")
        write(os.path.join(mac, self.G.ROOT_MARKER), b"")
        sparse(os.path.join(mac, "j2", "y.bin"), 4 * GIB + 10 * MB)
        rep = self.G.report(self.cfg)
        self.assertGreater(rep["scratch_total"], 5 * GIB)
        self.assertIn("home-disk scratch", "\n".join(rep["findings"]))

    def test_S7_4_an_unregistered_folder_in_the_data_root_is_listed(self):
        droot = os.path.join(self.home, "agent", "data", "repo")
        os.makedirs(os.path.join(droot, "registered-set"))
        os.makedirs(os.path.join(droot, "stray"))
        os.makedirs(os.path.join(droot, "_in-progress", "job7"))
        reg = os.path.join(self.home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        cols = self.G.REGISTER_COLUMNS
        row = {c: "" for c in cols}
        row.update(dataset_id="repo/set", location="mac", path=os.path.join(droot, "registered-set"),
                   status="present")
        write(reg, ("\t".join(cols) + "\n" + "\t".join(row[c] for c in cols) + "\n").encode())
        rep = self.G.report(self.cfg)
        found = "\n".join(rep["findings"])
        self.assertIn(os.path.join(droot, "stray"), found)
        self.assertNotIn(os.path.join(droot, "registered-set"), found)
        self.assertIn("in progress", found)
        self.assertIn("job7", found)
        self.assertEqual(rep["unregistered"], [os.path.join(droot, "stray")])

    def test_S7_5_dependency_caches_are_not_counted(self):
        sparse(os.path.join(self.wt, "node_modules", "pkg", "blob"), 60 * MB)
        rep = self.scan()
        self.assertFalse(rep["over_limit"])

    def test_S7_main_checkout_does_not_count_its_worktrees_but_counts_a_leftover_folder(self):
        sparse(os.path.join(self.wt, "data", "big.bin"), 60 * MB)
        self.assertFalse(self.G.scan_checkout(self.cfg, self.main)["over_limit"])
        # naive: skipping all of .claude/worktrees/ hides a leftover folder that is no worktree.
        sparse(os.path.join(self.main, ".claude", "worktrees", "gone", "data.bin"), 60 * MB)
        self.assertTrue(self.G.scan_checkout(self.cfg, self.main)["over_limit"])

    def test_V1A11_session_start_hashes_little(self):
        # the 8 GB Mac (D5): a session start reads at most tens of MB
        self.assertLessEqual(self.G.SESSION_HASH_BUDGET, 64 * MB)
        write(os.path.join(self.main, ".claude", "big.bin"), b"A" * (40 * MB))
        write(os.path.join(self.wt, ".claude", "big.bin"), b"A" * (40 * MB))
        rep = self.G.scan_worktree(self.cfg, self.wt, self.G.SESSION_HASH_BUDGET)
        self.assertTrue(rep["partial"])

    def test_S7_report_names_a_worktree_that_must_not_be_reused(self):
        # P013: a worktree holding ignored files outside marked scratch is never reused.
        write(os.path.join(self.wt, "data", "own.csv"), b"a,b\n")
        rep = self.scan()
        self.assertIn("not to be reused", self.text(rep))


class TestInvocation(unittest.TestCase):
    def test_bare_invocation_is_refused_with_usage(self):
        r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Usage:", r.stdout)

    def test_session_mode_never_fails_the_session_start(self):
        d = tempfile.mkdtemp(prefix="wtguard-", dir=TEST_ROOT)
        self.addCleanup(shutil.rmtree, d, True)
        r = subprocess.run([sys.executable, str(SCRIPT), "session", d], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


# ============================================================== mutant controls

MUTANTS = [
    ("TestF5PoolReuse.test_F5_pool_reuse_overwriting_a_worktrees_own_file_is_reported",
     "            if old and old[2] != sha and sha == main_sha:", "            if False:"),
    ("TestF5PoolReuse.test_F5_files_equal_to_mains_are_a_copy_of_main_not_the_worktrees_own_data",
     "        if main_sha is not None and main_sha == sha:", "        if False:"),
    ("TestF5PoolReuse.test_F5_a_normal_edit_is_not_reported_as_overwritten",
     "            if old and old[2] != sha and sha == main_sha:", "            if old and old[2] != sha:"),
    ("TestF5PoolReuse.test_F5_a_same_size_file_with_other_bytes_is_not_a_copy_of_main",
     "        if main_sha is not None and main_sha == sha:", "        if main_sha is not None:"),
    ("TestStep7.test_S7_1_a_worktree_with_a_60MB_ignored_file_is_reported_one_with_1MB_is_not",
     "    rep[\"over_limit\"] = rep[\"own_bytes\"] + rep[\"copy_of_main_bytes\"] > WORKTREE_LIMIT",
     "    rep[\"over_limit\"] = False"),
    ("TestStep7.test_S7_2_60MB_in_marked_scratch_is_not_reported_but_counted",
     "        if scratch_marked and rel.startswith(SCRATCH_REL):", "        if False:"),
    ("TestStep7.test_S7_2b_unmarked_scratch_is_ordinary_ignored_data",
     "    scratch_marked = os.path.isfile(os.path.join(top, SCRATCH_REL, ROOT_MARKER))",
     "    scratch_marked = True"),
    ("TestStep7.test_S7_2c_session_scratch_over_1GiB_is_reported",
     "    if rep[\"scratch_bytes\"] > SESSION_SCRATCH:", "    if False:"),
    ("TestStep7.test_S7_3_total_home_disk_scratch_over_5GiB_is_reported",
     "    if total > TOTAL_SCRATCH:", "    if False:"),
    ("TestStep7.test_S7_4_an_unregistered_folder_in_the_data_root_is_listed",
     "            if not any(under(p, folder) or under(folder, p) for p in paths):",
     "            if False:"),
    ("TestStep7.test_S7_5_dependency_caches_are_not_counted",
     "        if dep_cache(rel):\n            continue", "        if False:\n            continue"),
    ("TestStep7.test_S7_main_checkout_does_not_count_its_worktrees_but_counts_a_leftover_folder",
     "        if dep_cache(rel):\n            continue",
     "        if rel.startswith(WORKTREES_REL) or dep_cache(rel):\n            continue"),
    ("TestStep7.test_V1A11_session_start_hashes_little",
     "SESSION_HASH_BUDGET = 32 * MB ", "SESSION_HASH_BUDGET = 512 * MB "),
    ("TestStep7.test_S7_report_names_a_worktree_that_must_not_be_reused",
     "    if not is_main and rep[\"own_outside_scratch\"]:", "    if False:"),
]


def run_mutant(test_id, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, "worktree_guard.py")
        Path(p).write_text(src.replace(old, new))
        mod = load(p, "wtguard_mutant_%d" % abs(hash(test_id)))
        cls_name, meth = test_id.split(".")
        mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {"G": mod})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in MUTANTS if not run_mutant(*m)]
        self.assertEqual(survived, [], "these tests pass against the guard with their check removed")

    def test_every_guard_test_has_a_mutant(self):
        covered = {m[0] for m in MUTANTS}
        missing = ["%s.%s" % (c.__name__, n) for c in (TestF5PoolReuse, TestStep7)
                   for n in dir(c) if n.startswith("test_") and "%s.%s" % (c.__name__, n) not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
