"""Tests for worktree_retire.py (storage policy v5, M6; Annex C step 7b; T14).

Annex C 7b: notes are copied with hashes; they are restored when removal refuses; FAIL keeps the
worktree; a KEEP lease blocks; waiting receipts block. Plus the M6/T14 refusals. MutantControls
removes one check at a time; the named test must fail against it.

Run: python3 -m unittest agent-tooling.scripts.tests.test_worktree_retire
"""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "worktree_retire.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
       "-c", "init.defaultBranch=main"]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


retire_mod = load(SCRIPT, "worktree_retire_under_test")


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def git(cwd, *args):
    subprocess.run(GIT + ["-C", cwd] + list(args), check=True, capture_output=True)


class Base(unittest.TestCase):
    R = retire_mod

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="wtretire-", dir=TEST_ROOT))
        self.home = os.path.join(self.tmp, "home")
        self.main = os.path.join(self.home, "dev", "repo")
        os.makedirs(self.main)
        git(self.main, "init", "-q")
        write(os.path.join(self.main, ".gitignore"), b".claude/\ndata/\nnode_modules/\n")
        git(self.main, "add", ".gitignore")
        git(self.main, "commit", "-q", "-m", "init")
        self.wt = os.path.join(self.main, ".claude", "worktrees", "w1")
        git(self.main, "worktree", "add", "-q", "-b", "w1", self.wt)
        write(os.path.join(self.wt, ".claude", "notes.md"), b"what this session found\n")
        write(os.path.join(self.wt, ".claude", "plans", "p.md"), b"plan\n")
        self.checks = []
        self.cfg = self.mkcfg()
        self.dest = os.path.join(self.home, "agent", "notes", "repo", "worktree-notes", "w1")

    def mkcfg(self, **kw):
        def check(wt):
            self.checks.append(wt)
            return 0, "PASS"
        base = dict(check=check, cwd=lambda: self.tmp)
        base.update(kw)
        return self.R.Cfg(self.home, **base)

    def tearDown(self):
        subprocess.run(["/usr/bin/chflags", "-R", "nouchg", self.tmp], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def retire(self, **kw):
        return self.R.retire(self.mkcfg(**kw) if kw else self.cfg, self.wt, "XDR-00")

    def assertRefused(self, text, **kw):
        with self.assertRaises(self.R.Refused) as c:
            self.retire(**kw)
        self.assertIn(text, str(c.exception))
        self.assertTrue(os.path.isdir(self.wt), "worktree was removed")


class TestStep7b(Base):
    def test_S7b_1_notes_are_copied_with_hashes(self):
        dest, notes = self.retire()
        self.assertFalse(os.path.exists(self.wt))
        self.assertEqual(Path(dest, "notes.md").read_bytes(), b"what this session found\n")
        sums = Path(dest, "SHA256SUMS").read_text()
        self.assertIn(hashlib.sha256(b"plan\n").hexdigest() + "  plans/p.md", sums)

    def test_S7b_2_notes_are_restored_when_removal_refuses(self):
        # naive: copy, remove, and on a refusal leave whatever the half-done removal left.
        def half_remove(main, wt):
            os.remove(os.path.join(wt, ".claude", "notes.md"))
            write(os.path.join(wt, ".claude", "plans", "p.md"), b"truncated")
            return 1, "fatal: cannot remove"
        with self.assertRaises(self.R.Refused) as c:
            self.retire(remover=half_remove)
        self.assertIn("refused", str(c.exception))
        self.assertEqual(Path(self.wt, ".claude", "notes.md").read_bytes(), b"what this session found\n")
        self.assertEqual(Path(self.wt, ".claude", "plans", "p.md").read_bytes(), b"plan\n")

    def test_S7b_3_FAIL_keeps_the_worktree(self):
        self.assertRefused("did not PASS", check=lambda wt: (1, "FAIL uncommitted"))
        self.assertRefused("did not PASS", check=lambda wt: (2, "could not check"))
        self.assertFalse(os.path.exists(self.dest))

    def test_S7b_3b_the_real_pre_archive_check_fails_an_uncommitted_file(self):
        write(os.path.join(self.wt, "new.txt"), b"uncommitted\n")
        self.assertRefused("did not PASS", check=self.R.run_pre_archive_check)

    def test_S7b_4_a_KEEP_lease_blocks(self):
        write(os.path.join(self.wt, ".claude", "job", "KEEP"), b"job=x holder=y\n")
        self.assertRefused("KEEP lease")

    def test_S7b_4b_a_git_worktree_lock_blocks(self):
        git(self.main, "worktree", "lock", "--reason", "job writes here", self.wt)
        self.assertRefused("git worktree lock")

    def test_S7b_5_waiting_receipts_block(self):
        write(os.path.join(self.main, ".claude", "receipts", "r1.json"), b"{}")
        self.assertRefused("receipts wait")

    def test_M6_an_ignored_leftover_outside_claude_keeps_the_worktree(self):
        write(os.path.join(self.wt, "data", "out.csv"), b"a,b\n")
        self.assertRefused("ignored leftover")

    def test_S1b_scratch_with_an_unexpired_lease_blocks(self):
        job = os.path.join(self.wt, ".claude", "scratch", "j1")
        write(os.path.join(job, ".custody-lease"), json.dumps(
            {"owner": "s", "created": time.time(), "expires": time.time() + 3600}).encode())
        write(os.path.join(job, "x.bin"), b"x")
        self.assertRefused("unexpired lease")

    def test_V1A1_an_uncommitted_file_in_a_nested_repo_survives(self):
        nested = os.path.join(self.wt, ".claude", "tools", "lib")
        os.makedirs(nested)
        git(nested, "init", "-q")
        write(os.path.join(nested, "work.py"), b"uncommitted work\n")
        self.assertRefused("nested repository")
        self.assertEqual(Path(nested, "work.py").read_bytes(), b"uncommitted work\n")

    def test_V1A1b_a_worktrees_folder_inside_claude_blocks(self):
        write(os.path.join(self.wt, ".claude", "worktrees", "inner", "f.txt"), b"x")
        self.assertRefused("worktrees folder")

    def test_V1A17_a_loose_file_in_scratch_blocks(self):
        write(os.path.join(self.wt, ".claude", "scratch", "loose.bin"), b"x")
        self.assertRefused("loose file")

    def exclude(self, *patterns):
        with open(os.path.join(self.main, ".git", "info", "exclude"), "a") as f:
            f.write("".join(p + "\n" for p in patterns))

    def test_V4W1_data_in_a_folder_named_like_a_cache_keeps_the_worktree(self):
        self.exclude("venv-results/", "venv_backup/", "__pycache__/", "uv-cache/")
        rels = ("venv-results/table.parquet", "analysis/venv_backup/x.csv", "data2/__pycache__/scores.pkl",
                "node_modules/out.csv", "results/uv-cache/run.parquet", "venv-results/summary.md")
        for rel in rels:
            write(os.path.join(self.wt, rel), b"a,b\n")
        left = self.R.leftovers(self.wt)
        for rel in rels:
            self.assertIn(rel, left)
        with self.assertRaises(self.R.Refused):
            self.retire()
        self.assertTrue(os.path.isfile(os.path.join(self.wt, "venv-results", "table.parquet")))

    def test_V4W1_a_real_dependency_cache_does_not_keep_the_worktree(self):
        self.exclude(".venv/", "__pycache__/", "uv-cache/")
        write(os.path.join(self.wt, ".venv", "pyvenv.cfg"), b"home = /usr/bin\n")
        write(os.path.join(self.wt, ".venv", "bin", "activate"), b"x")
        write(os.path.join(self.wt, ".venv", "lib", "python3.9", "site-packages", "pkg", "__init__.py"), b"x")
        write(os.path.join(self.wt, "web", "package.json"), b"{}")
        git(self.wt, "add", "web/package.json")
        git(self.wt, "commit", "-q", "-m", "pkg")
        write(os.path.join(self.wt, "web", "node_modules", "left-pad", "index.js"), b"x")
        write(os.path.join(self.wt, "web", "node_modules", "left-pad", "package.json"), b"{}")
        write(os.path.join(self.wt, "src", "__pycache__", "m.cpython-39.pyc"), b"x")
        write(os.path.join(self.wt, "uv-cache", "CACHEDIR.TAG"), b"Signature: 8a477f597d28d172789f06886806bc55")
        write(os.path.join(self.wt, "uv-cache", "wheels", "w.whl"), b"x")
        self.retire()
        self.assertFalse(os.path.exists(self.wt))

    def test_V4R4_a_planted_marker_does_not_make_data_a_cache(self):
        self.exclude("venv/", "node_modules/", ".venv/")
        write(os.path.join(self.wt, "venv", "pyvenv.cfg"), b"home = /usr/bin\n")     # planted marker
        write(os.path.join(self.wt, "venv", "results.csv"), b"a,b\n")
        write(os.path.join(self.wt, ".venv", "pyvenv.cfg"), b"home = /usr/bin\n")
        write(os.path.join(self.wt, ".venv", "lib", "python3.9", "site-packages", "interviews.parquet"), b"x")
        write(os.path.join(self.wt, "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "x", "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "x", "interviews.csv"), b"a,b\n")
        with self.assertRaises(self.R.Refused) as c:
            self.retire()
        for rel in ("venv/results.csv", ".venv/lib/python3.9/site-packages/interviews.parquet",
                    "node_modules/x/interviews.csv"):
            self.assertIn(rel, str(c.exception))

    def test_V4R2_a_forged_created_time_in_a_scratch_lease_does_not_help(self):
        job = os.path.join(self.wt, ".claude", "scratch", "j1")
        write(os.path.join(job, "results.parquet"), b"x")
        old = time.time() - 3600
        os.utime(os.path.join(job, "results.parquet"), (old, old))
        write(os.path.join(job, ".custody-lease"), json.dumps(
            {"owner": "s", "created": 0, "expires": time.time() - 60}).encode())
        os.utime(os.path.join(job, ".custody-lease"), (0, 0))
        self.assertRefused("older than its lease")

    def test_V4W2_a_lease_planted_in_an_older_scratch_job_blocks(self):
        job = os.path.join(self.wt, ".claude", "scratch", "j1")
        write(os.path.join(job, "results.parquet"), b"x")
        old = time.time() - 3600
        os.utime(os.path.join(job, "results.parquet"), (old, old))
        write(os.path.join(job, ".custody-lease"), json.dumps(
            {"owner": "s", "created": time.time(), "expires": time.time() - 60}).encode())
        self.assertRefused("older than its lease")
        self.assertTrue(os.path.isfile(os.path.join(job, "results.parquet")))

    def test_T14_a_run_from_inside_the_worktree_is_refused(self):
        self.assertRefused("own session", cwd=lambda: self.wt)

    def test_M6_notes_over_50MB_are_data(self):
        with open(os.path.join(self.wt, ".claude", "dump.bin"), "wb") as f:
            f.truncate(51 * 10 ** 6)
        self.assertRefused("data, not notes")

    def test_M6_the_notes_destination_is_never_overwritten(self):
        write(os.path.join(self.dest, "notes.md"), b"an earlier worktree's notes\n")
        self.assertRefused("never overwritten")
        self.assertEqual(Path(self.dest, "notes.md").read_bytes(), b"an earlier worktree's notes\n")

    def test_F5_files_equal_to_mains_are_not_copied_as_notes(self):
        write(os.path.join(self.main, ".claude", "big.bin"), b"main data" * 1000)
        write(os.path.join(self.wt, ".claude", "big.bin"), b"main data" * 1000)
        dest, notes = self.retire()
        self.assertNotIn("big.bin", notes)

    def test_the_check_runs_before_anything_is_copied(self):
        self.retire()
        self.assertEqual(self.checks, [self.wt])


class TestInvocation(unittest.TestCase):
    def test_bare_invocation_and_missing_by_are_refused(self):
        for args in ([], ["/x"], ["/x", "--by"]):
            r = subprocess.run([sys.executable, str(SCRIPT)] + args, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)
            self.assertIn("Usage:", r.stdout)


MUTANTS = [
    ("TestStep7b.test_S7b_1_notes_are_copied_with_hashes",
     '            f.write("%s  %s\\n" % (sha, rel))', "            pass"),
    ("TestStep7b.test_S7b_2_notes_are_restored_when_removal_refuses",
     "            restored, bad = restore_notes(wt, notes, dest)", "            restored, bad = [], []"),
    ("TestStep7b.test_S7b_3_FAIL_keeps_the_worktree",
     "        if code != 0:\n            raise Refused(\"pre_archive_check", "        if False:\n            raise Refused(\"pre_archive_check"),
    ("TestStep7b.test_S7b_3b_the_real_pre_archive_check_fails_an_uncommitted_file",
     "    return r.returncode, (r.stdout + r.stderr).strip()\n\n\ndef git_remove",
     "    return 0, ''\n\n\ndef git_remove"),
    ("TestStep7b.test_S7b_4_a_KEEP_lease_blocks",
     "        if k:\n            raise Refused(\"KEEP lease", "        if False:\n            raise Refused(\"KEEP lease"),
    ("TestStep7b.test_S7b_4b_a_git_worktree_lock_blocks",
     "        if lock:\n", "        if False:\n"),
    ("TestStep7b.test_S7b_5_waiting_receipts_block",
     "        if rc:\n", "        if False:\n"),
    ("TestStep7b.test_M6_an_ignored_leftover_outside_claude_keeps_the_worktree",
     "        if left:\n", "        if False:\n"),
    ("TestStep7b.test_S1b_scratch_with_an_unexpired_lease_blocks",
     "        if live:\n", "        if False:\n"),
    ("TestStep7b.test_V1A1_an_uncommitted_file_in_a_nested_repo_survives",
     "        if nested:\n", "        if False:\n"),
    ("TestStep7b.test_V1A1b_a_worktrees_folder_inside_claude_blocks",
     '            elif x == "worktrees" and d == top and os.path.isdir(p) and os.listdir(p):',
     "            elif False:"),
    ("TestStep7b.test_V1A17_a_loose_file_in_scratch_blocks",
     '            out.append(job + " (loose file, no lease)")', "            pass"),
    ("TestStep7b.test_V4W1_data_in_a_folder_named_like_a_cache_keeps_the_worktree",
     '    parts = rel.split("/")\n', '    return True\n'),
    ("TestStep7b.test_V4W1_a_real_dependency_cache_does_not_keep_the_worktree",
     'not e.startswith(".claude/") and not dep_cache(wt, e)]', 'not e.startswith(".claude/")]'),
    ("TestStep7b.test_V4W2_a_lease_planted_in_an_older_scratch_job_blocks",
     "        old = older_than(job, created - SLACK)\n", "        old = None\n"),
    ("TestStep7b.test_V4R4_a_planted_marker_does_not_make_data_a_cache",
     "    if rel.lower().endswith(DATA_EXT):\n        return False", "    if False:\n        return False"),
    ("TestStep7b.test_V4R2_a_forged_created_time_in_a_scratch_lease_does_not_help",
     "        created = lease_created(job)\n", "        created = float(lease[\"created\"])\n"),
    ("TestStep7b.test_T14_a_run_from_inside_the_worktree_is_refused",
     "        if under(os.path.realpath(cfg.cwd()), wt):", "        if False:"),
    ("TestStep7b.test_M6_notes_over_50MB_are_data",
     "        if size > NOTES_LIMIT:", "        if False:"),
    ("TestStep7b.test_M6_the_notes_destination_is_never_overwritten",
     "    if os.path.lexists(dest):\n        raise", "    if False:\n        raise"),
    ("TestStep7b.test_F5_files_equal_to_mains_are_not_copied_as_notes",
     "                    and sha256_file(m) == sha:", "                    and False:"),
    ("TestStep7b.test_the_check_runs_before_anything_is_copied",
     "        code, text = cfg.check(wt)\n", "        code, text = 0, ''\n"),
]


def run_mutant(test_id, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, "worktree_retire.py")
        Path(p).write_text(src.replace(old, new))
        mod = load(p, "wtretire_mutant_%d" % abs(hash(test_id)))
        cls_name, meth = test_id.split(".")
        mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {"R": mod})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in MUTANTS if not run_mutant(*m)]
        self.assertEqual(survived, [], "these tests pass against the tool with their check removed")

    def test_every_guard_test_has_a_mutant(self):
        covered = {m[0] for m in MUTANTS}
        missing = ["TestStep7b.%s" % n for n in dir(TestStep7b)
                   if n.startswith("test_") and "TestStep7b.%s" % n not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
