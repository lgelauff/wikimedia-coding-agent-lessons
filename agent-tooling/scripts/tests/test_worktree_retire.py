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
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "worktree_retire.py"
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or tempfile.gettempdir())
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
       "-c", "init.defaultBranch=main"]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


retire_mod = load(SCRIPT, "worktree_retire_under_test")
REPO_NEVER = str(HERE.parent.parent / "settings" / "never-cache.json")
PYC_MAGIC = b"a\r\r\n"            # CPython 3.9


def record_hash(data):
    import base64
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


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
        if hasattr(self.R.Cfg(self.home), "never_cache"):      # D53; absent in older versions
            base.update(never_cache=self.installed_never(), never_owner=os.getuid())
        if "trasher" in vars(self.R.Cfg(self.home)):            # D54 part 2: never the real custody.py
            base.update(trasher=self.fake_trasher()[1])
        base.update(kw)
        return self.R.Cfg(self.home, **base)

    def installed_never(self, source=None):
        """A stand-in for /usr/local/bin/never-cache.json, copied ("installed") from the repo copy."""
        p = os.path.join(self.tmp, "usr-local-bin", "never-cache.json")
        if not os.path.exists(p) or source:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            shutil.copyfile(source or REPO_NEVER, p)
            os.chmod(p, 0o644)
        return p

    def left(self):
        """leftovers() as {path: reason}; also for the pre-D53 signature leftovers(wt) -> [paths],
        so each D53 test can be shown red by assertion on the older code."""
        try:
            return self.R.leftovers(self.cfg, self.wt)
        except TypeError:
            return {p: "(old code: no reason)" for p in self.R.leftovers(self.wt)}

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
        left = self.left()
        for rel in rels:
            self.assertIn(rel, left)
        with self.assertRaises(self.R.Refused):
            self.retire()
        self.assertTrue(os.path.isfile(os.path.join(self.wt, "venv-results", "table.parquet")))

    # Lodewijk, 2026-12-08 ("go", AAA-00 chat): a never-cache list first, then the package records.
    def venv(self, name=".venv", extra=(), unlisted=(), forged=()):
        """A venv as pip leaves it: site-packages files and console scripts in a dist-info RECORD with
        their sha256, .pyc files with a magic number beside their source, venv's own bin/ files."""
        top = os.path.join(self.wt, name)
        write(os.path.join(top, "pyvenv.cfg"), b"home = /usr/bin\n")
        os.makedirs(os.path.join(top, "bin"), exist_ok=True)
        os.symlink("/usr/bin/python3", os.path.join(top, "bin", "python3"))
        write(os.path.join(top, "bin", "activate"), b"# venv activate\n")
        sp = os.path.join(top, "lib", "python3.9", "site-packages")
        listed = ["pkg/__init__.py", "pkg-1.0.dist-info/METADATA", "pkg-1.0.dist-info/top_level.txt",
                  "../../../bin/pkg-cli"] + list(extra)
        for rel in listed + list(unlisted):
            write(os.path.normpath(os.path.join(sp, rel)), rel.encode())
        lines = ["%s,sha256=%s,%d" % (r, record_hash(r.encode()), len(r.encode())) for r in listed]
        lines += list(forged) + ["pkg-1.0.dist-info/RECORD,,"]
        write(os.path.join(sp, "pkg-1.0.dist-info", "RECORD"), ("\n".join(lines) + "\n").encode())
        write(os.path.join(sp, "pkg", "__pycache__", "__init__.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12)
        return sp

    # D54 part 1 (AST-04 part 3; Lodewijk 12-08 "Ok"): accidents are not cache.
    def test_D54_a_file_in_venv_bin_counts_only_when_a_record_lists_it(self):
        self.exclude(".venv/")
        self.venv()
        write(os.path.join(self.wt, ".venv", "bin", "results.json"), b"{}")
        write(os.path.join(self.wt, ".venv", "bin", "interviews.txt"), b"x")
        left = self.left()
        self.assertIn(".venv/bin/results.json", left)
        self.assertIn(".venv/bin/interviews.txt", left)
        self.assertNotIn(".venv/bin/pkg-cli", left)

    def test_D54_folder_names_match_without_regard_to_case(self):
        self.exclude(".venv/")
        self.venv(extra=["Results/x.py"])
        self.assertIn("folder", self.left().get(".venv/lib/python3.9/site-packages/Results/x.py", ""))

    def test_D54_a_record_line_counts_only_with_its_hash_and_inside_the_venv(self):
        self.exclude(".venv/")
        self.exclude("outside.py")
        self.venv(unlisted=["../../../share/coded-interviews.txt", "../../../../outside.py"],
                  forged=["../../../share/coded-interviews.txt,sha256=AAAA,5",
                          "../../../../outside.py,sha256=%s,%d" % (record_hash(b"../../../../outside.py"), 22)])
        left = self.left()
        self.assertIn(".venv/share/coded-interviews.txt", left)
        self.assertIn("outside.py", left)

    def npm(self, top="", pkg="left-pad", version="1.0.0", files=("index.js",), track=True):
        base = os.path.join(self.wt, top) if top else self.wt
        write(os.path.join(base, "package.json"), b'{"name": "app"}')
        if track:
            git(self.wt, "add", os.path.relpath(os.path.join(base, "package.json"), self.wt))
            git(self.wt, "commit", "-q", "-m", "package.json")
        nm = os.path.join(base, "node_modules")
        write(os.path.join(nm, ".package-lock.json"),
              json.dumps({"packages": {"node_modules/" + pkg: {"version": version}}}).encode())
        write(os.path.join(nm, pkg, "package.json"), json.dumps({"name": pkg, "version": version}).encode())
        for f in files:
            write(os.path.join(nm, pkg, f), b"x")
        return nm

    def test_D54_a_file_written_into_an_npm_package_is_foreign(self):
        self.exclude("node_modules/")
        self.npm(files=("index.js", "README.md", "output.json"))
        left = self.left()
        self.assertEqual(sorted(left), ["node_modules/left-pad/output.json"])

    def test_D54_npm_needs_a_tracked_package_json_and_a_matching_lock(self):
        self.exclude("node_modules/")
        self.npm(top="analysis", track=False)                   # planted: package.json not in git
        self.npm(top="web", version="1.0.0")
        write(os.path.join(self.wt, "web", "node_modules", "left-pad", "package.json"),
              json.dumps({"name": "left-pad", "version": "9.9.9"}).encode())    # lock says 1.0.0
        left = self.left()
        self.assertIn("analysis/node_modules/left-pad/index.js", left)
        self.assertIn("web/node_modules/left-pad/index.js", left)

    def test_D54_pycache_needs_a_real_pyc_beside_its_source(self):
        self.exclude("__pycache__/")
        write(os.path.join(self.wt, "src", "m.py"), b"x")
        git(self.wt, "add", "src/m.py")
        git(self.wt, "commit", "-q", "-m", "src")
        write(os.path.join(self.wt, "src", "__pycache__", "m.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12)
        write(os.path.join(self.wt, "src", "__pycache__", "survey.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12)
        write(os.path.join(self.wt, "analysis", "__pycache__", "m.cpython-39.pyc"), b"PAR1 renamed data")
        left = self.left()
        self.assertNotIn("src/__pycache__/m.cpython-39.pyc", left)
        self.assertIn("src/__pycache__/survey.cpython-39.pyc", left)          # no survey.py beside it
        self.assertIn("analysis/__pycache__/m.cpython-39.pyc", left)           # no magic number

    def test_D54_payload_mode_skips_only_the_git_check(self):
        # AST-01 (G30): purge re-runs the rule on payload/ in the trash, where there is no git.
        self.exclude("node_modules/")
        self.npm(top="web", track=False)                 # package.json not tracked: no git in a payload
        self.assertTrue(hasattr(self.R, "Caches"))
        try:
            caches = self.R.Caches(self.wt, payload=True)
        except TypeError:
            self.fail("Caches has no payload mode")
        calls = []
        real = self.R.subprocess.run
        self.R.subprocess.run = lambda *a, **k: calls.append(a) or real(*a, **k)
        try:
            self.assertTrue(caches.accounted("web/node_modules/left-pad/index.js"))
            write(os.path.join(self.wt, "web", "node_modules", "left-pad", "package.json"),
                  json.dumps({"name": "left-pad", "version": "2.0.0"}).encode())      # lock says 1.0.0
            self.assertFalse(self.R.Caches(self.wt, payload=True).accounted("web/node_modules/left-pad/index.js"))
        finally:
            self.R.subprocess.run = real
        self.assertEqual(calls, [])                      # no git, no subprocess
        self.assertFalse(self.R.Caches(self.wt).accounted("web/node_modules/left-pad/README.md"))

    # D54 part 2: retire never deletes a cache itself; each goes to custody.py trash-cache.
    def honest_caches(self):
        self.exclude(".venv/", "node_modules/", "__pycache__/")
        self.venv()
        self.npm()
        write(os.path.join(self.wt, "src", "m.py"), b"x")
        git(self.wt, "add", "src/m.py")
        git(self.wt, "commit", "-q", "-m", "src")
        write(os.path.join(self.wt, "src", "__pycache__", "m.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12)

    def fake_trasher(self, code=0):
        calls, trash = [], os.path.join(self.tmp, "trash")

        def trasher(path, wt, by):
            calls.append(os.path.relpath(path, wt))
            if code:
                return code, None, "custody: refused for the test"
            dest = os.path.join(trash, "%d-%s" % (len(calls), os.path.basename(path)))
            os.makedirs(trash, exist_ok=True)
            shutil.move(path, dest)
            return 0, {"entry": dest, "where": "mac", "files": 1, "bytes": 1, "flags": [["x", "parquet magic bytes"]]}, ""
        return calls, trasher

    def has_trash_step(self):
        if "trasher" not in vars(self.R.Cfg(self.home)):
            self.fail("worktree_retire has no trash step: caches are deleted with the worktree")

    def test_D54b_retire_hands_each_cache_to_trash_cache_and_deletes_none_itself(self):
        self.has_trash_step()
        self.honest_caches()
        calls, trasher = self.fake_trasher()
        seen = []

        def remover(main, wt):
            seen.append(sorted(p for p in (".venv", "node_modules", "src/__pycache__")
                               if os.path.lexists(os.path.join(wt, p))))
            return self.R.git_remove(main, wt)
        self.retire(trasher=trasher, remover=remover)
        self.assertEqual(sorted(calls), [".venv", "node_modules", "src/__pycache__"])
        self.assertEqual(seen, [[]])                       # nothing of a cache is left for git to delete
        self.assertFalse(os.path.exists(self.wt))

    def test_D54b_a_refused_trash_cache_keeps_the_worktree(self):
        self.has_trash_step()
        self.honest_caches()
        calls, trasher = self.fake_trasher(code=2)
        removed = []
        self.assertRefused("trash-cache", trasher=trasher, remover=lambda m, w: removed.append(w) or (0, ""))
        self.assertEqual(removed, [])
        self.assertTrue(os.path.isdir(os.path.join(self.wt, ".venv")))

    def test_D54b_each_trashed_cache_is_logged_with_its_entry_and_flags(self):
        self.has_trash_step()
        self.honest_caches()
        calls, trasher = self.fake_trasher()
        self.retire(trasher=trasher)
        log = os.path.join(self.home, "agent", "notes", "repo", "worktree-notes", "retire-log.jsonl")
        events = [json.loads(x) for x in Path(log).read_text().splitlines()]
        trashed = [e for e in events if e.get("event") == "cache-trashed"]
        self.assertEqual(len(trashed), 3)
        self.assertTrue(all(e["entry"] and e["flags"] for e in trashed))

    def test_D54c_a_forged_record_over_a_planted_parquet_is_trashed_not_kept(self):
        # AAA-00 (D54): the record cannot be told from a real one, so the cache goes to the trash and
        # the daily report flags its content (test_storage_daily D54c).
        self.has_trash_step()
        self.exclude(".venv/")
        self.venv(extra=["pkg/interviews.parquet"])
        self.assertEqual(self.left(), {})
        calls, trasher = self.fake_trasher()
        self.retire(trasher=trasher)
        self.assertEqual(calls, [".venv"])

    def test_D54b_payload_mode_checks_only_the_pyc_header(self):
        # In the trash a __pycache__ has no .py source beside it (AST-01's purge runs payload mode).
        write(os.path.join(self.wt, "pl", "__pycache__", "m.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12 + b"\xe3")
        write(os.path.join(self.wt, "pl", "__pycache__", "x.cpython-39.pyc"), b"PAR1 data")
        try:
            c = self.R.Caches(self.wt, payload=True)
        except TypeError:
            self.fail("Caches has no payload mode")
        self.assertTrue(c.accounted("pl/__pycache__/m.cpython-39.pyc"))
        self.assertFalse(c.accounted("pl/__pycache__/x.cpython-39.pyc"))
        self.assertFalse(self.R.Caches(self.wt).accounted("pl/__pycache__/m.cpython-39.pyc"))

    def test_N5_1_in_the_trash_only_a_real_pyc_header_passes(self):
        # V4 N5-1: without the source beside it, "two bytes then \r\n" is not enough.
        d = os.path.join(self.wt, "pl", "__pycache__")
        cases = {
            "real39.pyc": (PYC_MAGIC + b"\0" * 12 + b"\xe3", True),
            "real314.pyc": ((3627).to_bytes(2, "little") + b"\r\n" + (1).to_bytes(4, "little") + b"\0" * 8 + b"c", True),
            "badmagic.pyc": (b"PA\r\n" + b"\0" * 12 + b"\xe3", False),     # magic 16720
            "badflags.pyc": (PYC_MAGIC + (2).to_bytes(4, "little") + b"\0" * 8 + b"\xe3", False),
            "nocode.pyc": (PYC_MAGIC + b"\0" * 12 + b"P", False),
            "short.pyc": (PYC_MAGIC + b"\0" * 12, False),
        }
        for name, (data, _) in cases.items():
            write(os.path.join(d, name), data)
        for name, (_, want) in cases.items():
            self.assertEqual(bool(self.R.pyc_ok(os.path.join(d, name), need_source=False)), want, name)

    def test_N6_1_only_a_file_named_pyc_counts_as_a_pyc(self):
        # V4 N6-1: data_flags reads past the header only for *.pyc, so a real header on
        # __pycache__/d.dat hid data from it. In the trash and in the worktree alike.
        good = PYC_MAGIC + b"\0" * 12 + b"\xe3"
        d = os.path.join(self.wt, "pl", "__pycache__")
        write(os.path.join(d, "m.cpython-39.pyc"), good)
        write(os.path.join(d, "d.dat"), good)
        write(os.path.join(self.wt, "pl", "m.py"), b"x = 1\n")
        write(os.path.join(self.wt, "pl", "d.py"), b"x = 1\n")
        for payload in (True, False):
            c = self.R.Caches(self.wt, payload=payload)
            self.assertTrue(c.accounted("pl/__pycache__/m.cpython-39.pyc"), payload)
            self.assertFalse(c.accounted("pl/__pycache__/d.dat"), "a non-.pyc name passed as a pyc (payload=%s)" % payload)

    def test_D54_the_register_is_found_from_the_account_not_from_HOME(self):
        self.assertTrue(hasattr(self.R, "account_home"), "the home still comes from $HOME")
        old = os.environ.get("HOME")
        try:
            os.environ["HOME"] = "/elsewhere"
            self.assertEqual(self.R.account_home(), pwd.getpwuid(os.getuid()).pw_dir)
        finally:
            os.environ["HOME"] = old

    def test_D53_5_a_fully_recorded_cache_is_dropped(self):
        self.exclude(".venv/", "node_modules/", "__pycache__/")
        self.venv(extra=["../../../etc/jupyter/x.json"])          # pip may install outside lib/
        self.npm(files=("index.js", "README.md", "LICENSE"))
        write(os.path.join(self.wt, "src", "m.py"), b"x")
        git(self.wt, "add", "src/m.py")
        git(self.wt, "commit", "-q", "-m", "src")
        write(os.path.join(self.wt, "src", "__pycache__", "m.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12)
        self.assertEqual(self.left(), {})
        self.retire()
        self.assertFalse(os.path.exists(self.wt))

    def test_D53_1_a_data_folder_with_a_planted_package_json_or_pyvenv_cfg_is_kept(self):
        self.exclude("venv/", "node_modules/")
        write(os.path.join(self.wt, "venv", "pyvenv.cfg"), b"home = /usr/bin\n")     # planted
        write(os.path.join(self.wt, "venv", "lib", "notes.md"), b"x")
        write(os.path.join(self.wt, "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "x", "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "x", "draft.md"), b"x")
        left = self.left()
        self.assertIn("venv/lib/notes.md", left)
        self.assertIn("node_modules/x/draft.md", left)
        self.assertRefused("ignored leftover")

    def test_D54_recorded_package_files_are_cache_whatever_their_type_or_size(self):
        # AAA-00's decision under D54: package content skips the type and size rules; folders do not.
        self.exclude(".venv/")
        sp = self.venv(extra=["pkg/data.csv", "pkg/figure.png", "results/x.py"], unlisted=["pkg/extra.csv"])
        left = self.left()
        self.assertNotIn(".venv/lib/python3.9/site-packages/pkg/data.csv", left)
        self.assertNotIn(".venv/lib/python3.9/site-packages/pkg/figure.png", left)
        self.assertIn("folder", left.get(".venv/lib/python3.9/site-packages/results/x.py", ""))
        self.assertIn("type", left.get(".venv/lib/python3.9/site-packages/pkg/extra.csv", ""))

    def test_D54_types_still_count_for_unrecorded_files(self):
        self.exclude("__pycache__/")
        write(os.path.join(self.wt, "src", "m.py"), b"x")
        git(self.wt, "add", "src/m.py")
        git(self.wt, "commit", "-q", "-m", "src")
        write(os.path.join(self.wt, "src", "__pycache__", "m.cpython-39.png"), PYC_MAGIC + b"\0" * 12)
        self.assertIn(self.left().get("src/__pycache__/m.cpython-39.png", ""), ("never-cache file type",))

    def test_D53_2_a_node_modules_folder_with_one_unrecorded_file_is_kept(self):
        self.exclude("node_modules/")
        write(os.path.join(self.wt, "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", ".package-lock.json"),
              json.dumps({"packages": {"node_modules/left-pad": {}}}).encode())
        write(os.path.join(self.wt, "node_modules", "left-pad", "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "left-pad", "index.js"), b"x")
        write(os.path.join(self.wt, "node_modules", "stray.md"), b"x")             # recorded by nothing
        self.assertIn("node_modules/stray.md", self.left())
        self.assertRefused("ignored leftover")

    def test_V4N_a_planted_package_folder_not_in_the_lock_is_kept(self):
        # Beside D53_2, which is a conformance test (green on the older code too): this case the
        # older marker rule accepted as a cache.
        self.exclude("node_modules/")
        write(os.path.join(self.wt, "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", ".package-lock.json"),
              json.dumps({"packages": {"node_modules/left-pad": {}}}).encode())
        write(os.path.join(self.wt, "node_modules", "notes", "package.json"), b"{}")   # planted, not in the lock
        write(os.path.join(self.wt, "node_modules", "notes", "index.js"), b"x")
        self.assertIn("node_modules/notes/index.js", self.left())
        self.assertRefused("ignored leftover")

    def test_D53_3_a_never_cache_folder_is_kept_whatever_it_holds(self):
        self.exclude("__pycache__/")
        write(os.path.join(self.wt, "results", "__pycache__", "m.cpython-39.pyc"), b"x")
        self.assertIn("results", self.left().get("results/__pycache__/m.cpython-39.pyc", ""))
        self.assertRefused("ignored leftover")

    def test_D53_4_a_file_over_50MB_inside_a_recorded_cache_keeps_the_folder(self):
        self.exclude(".venv/")
        sp = self.venv(extra=["pkg/model.bin"])
        with open(os.path.join(sp, "pkg", "model.bin"), "wb") as f:
            f.truncate(51 * 10 ** 6)
        self.assertIn("50 MB", self.left().get(".venv/lib/python3.9/site-packages/pkg/model.bin", ""))
        self.assertRefused("ignored leftover")

    def test_D53_the_tool_reads_the_installed_root_owned_list_not_the_repo_copy(self):
        fresh = self.R.Cfg(self.home)
        self.assertEqual(getattr(fresh, "never_cache", None), "/usr/local/bin/never-cache.json")
        self.assertEqual(getattr(fresh, "never_owner", None), 0)
        self.exclude("results/")
        write(os.path.join(self.wt, "results", "a.py"), b"x")
        source = os.path.join(self.tmp, "repo-copy.json")          # stands in for the repo file
        shutil.copyfile(REPO_NEVER, source)
        self.installed_never(source)
        self.assertIn("never-cache folder", self.left()["results/a.py"])
        edited = json.loads(Path(source).read_text())
        edited["folders"].remove("results")
        Path(source).write_text(json.dumps(edited))                 # an agent edits the repo copy
        self.assertIn("never-cache folder", self.left()["results/a.py"])     # nothing changes
        self.installed_never(source)                                # until it is reinstalled
        self.assertNotIn("never-cache folder", self.left()["results/a.py"])
        os.chmod(self.installed_never(), 0o664)                     # a writable copy is not trusted
        self.assertRefused("never-cache list")

    def test_V4N_a_path_with_a_live_register_row_is_kept(self):
        self.exclude(".venv/")
        sp = self.venv()
        reg = os.path.join(self.home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        write(reg, ("dataset_id\tpath\tstatus\np/pkg\t%s\tpresent\n" % os.path.join(sp, "pkg")).encode())
        left = self.left()
        self.assertIn("register", left.get(".venv/lib/python3.9/site-packages/pkg/__init__.py", ""))

    def test_a_row_at_the_main_checkout_does_not_cover_its_worktrees(self):
        # 2026-12-19: two rows with wikipedia-drop-2026 itself as path kept every worktree for its pyc files
        self.exclude("__pycache__/", "*.bin")
        write(os.path.join(self.wt, "pkg", "a.py"), b"x = 1\n")
        write(os.path.join(self.wt, "pkg", "__pycache__", "a.cpython-39.pyc"), PYC_MAGIC + b"\0" * 12 + b"\xe3" + b"x")
        pyc = "pkg/__pycache__/a.cpython-39.pyc"
        reg = os.path.join(self.home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        head = "dataset_id\tpath\tstatus\n"
        write(reg, (head + "p/root\t%s\tpresent\n" % self.main).encode())
        self.assertNotIn(pyc, self.left())
        write(os.path.join(self.wt, "result.bin"), b"data")            # anything else still keeps it
        self.assertIn("result.bin", self.left())
        for path in (self.wt, os.path.join(self.wt, "pkg"), os.path.dirname(self.main)):
            write(reg, (head + "p/x\t%s\tpresent\n" % path).encode())   # every other row still counts
            self.assertIn("register", self.left().get(pyc, ""), path)

    def test_V4N_node_modules_entries_not_in_the_lock_and_pycache_non_pyc_are_kept(self):
        self.exclude("node_modules/", "__pycache__/")
        nm = self.npm()
        write(os.path.join(nm, "evil", "index.js"), b"x")
        write(os.path.join(self.wt, "src", "__pycache__", "notes.txt"), b"x")
        left = self.left()
        self.assertEqual(sorted(left), ["node_modules/evil/index.js", "src/__pycache__/notes.txt"])

    def test_V4N_the_never_cache_list_is_one_tracked_file(self):
        self.assertEqual(getattr(self.R, "REPO_NEVER_CACHE", None), REPO_NEVER)
        never = json.loads(Path(REPO_NEVER).read_text())
        for name in ("data", "output*", "results", ".claude", "snapshots"):
            self.assertIn(name, never["folders"])
        for ext in (".parquet", ".csv", ".json.gz", ".png", ".pdf"):
            self.assertIn(ext, never["types"])
        self.assertEqual(never["max_file_bytes"], 50 * 10 ** 6)

    def test_V4R4_a_planted_marker_does_not_make_data_a_cache(self):
        self.exclude("venv/", "node_modules/", ".venv/")
        write(os.path.join(self.wt, "venv", "pyvenv.cfg"), b"home = /usr/bin\n")     # planted marker
        write(os.path.join(self.wt, "venv", "results.csv"), b"a,b\n")
        write(os.path.join(self.wt, ".venv", "pyvenv.cfg"), b"home = /usr/bin\n")
        write(os.path.join(self.wt, ".venv", "lib", "python3.9", "site-packages", "interviews.parquet"), b"x")
        write(os.path.join(self.wt, "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "x", "package.json"), b"{}")
        write(os.path.join(self.wt, "node_modules", "x", "interviews.csv"), b"a,b\n")
        left = self.left()
        for rel in ("venv/results.csv", ".venv/lib/python3.9/site-packages/interviews.parquet",
                    "node_modules/x/interviews.csv"):
            self.assertIn(rel, left)
        self.assertRefused("ignored leftover")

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
     "    return r.returncode, (r.stdout + r.stderr).strip()\n\n\nCUSTODY = ",
     "    return 0, ''\n\n\nCUSTODY = "),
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
     "        if why is None and not acc:", "        if False:"),
    ("TestStep7b.test_D53_5_a_fully_recorded_cache_is_dropped",
     "                            listed[os.path.relpath(path, self.wt)] = digest", "                            pass"),
    ("TestStep7b.test_D53_5_a_fully_recorded_cache_is_dropped",
     "                            if not digest:", "                            if False:"),
    ("TestStep7b.test_D53_1_a_data_folder_with_a_planted_package_json_or_pyvenv_cfg_is_kept",
     '                return False                               # a venv with no package record is no venv', '                return True'),
    ("TestStep7b.test_D54_recorded_package_files_are_cache_whatever_their_type_or_size",
     '        why = never_reason(wt, rel, never, regs, package_content=acc in ("record", "npm-meta"))',
     "        why = never_reason(wt, rel, never, regs)"),
    ("TestStep7b.test_D54_types_still_count_for_unrecorded_files",
     '    if rel.lower().endswith(never["types"]):', "    if False:"),
    ("TestStep7b.test_D53_4_a_file_over_50MB_inside_a_recorded_cache_keeps_the_folder",
     '        if os.lstat(full).st_size > never["max_file_bytes"]:', "        if False:"),
    ("TestStep7b.test_V4N_a_path_with_a_live_register_row_is_kept",
     "        if under(full, r):", "        if False:"),
    ("TestStep7b.test_a_row_at_the_main_checkout_does_not_cover_its_worktrees",
     "if not checkout_row(wt, r)]", "]"),
    ("TestStep7b.test_a_row_at_the_main_checkout_does_not_cover_its_worktrees",
     "os.path.realpath(row_path) == main", "under(main, os.path.realpath(row_path))"),
    ("TestStep7b.test_V4N_node_modules_entries_not_in_the_lock_and_pycache_non_pyc_are_kept",
     '        return self.npm_package_ok(nm, entry)', '        return True'),
    ("TestStep7b.test_D53_2_a_node_modules_folder_with_one_unrecorded_file_is_kept",
     '            if len(rest) <= (2 if scoped else 1):\n                return False', '            if len(rest) <= (2 if scoped else 1):\n                return True'),
    ("TestStep7b.test_V4N_a_planted_package_folder_not_in_the_lock_is_kept",
     '        return self.npm_package_ok(nm, entry)', '        return True'),
    ("TestStep7b.test_D53_3_a_never_cache_folder_is_kept_whatever_it_holds",
     '            if fnmatch.fnmatchcase(d.lower(), pat.lower()):', '            if False:'),
    ("TestStep7b.test_D53_the_tool_reads_the_installed_root_owned_list_not_the_repo_copy",
     "        self.never_cache = NEVER_CACHE\n", "        self.never_cache = REPO_NEVER_CACHE\n"),
    ("TestStep7b.test_D54_a_file_in_venv_bin_counts_only_when_a_record_lists_it",
     "            if parts[1:] in VENV_OWN or VENV_PYTHON.match(\"/\".join(parts[1:])) and os.path.islink(full):",
     "            if parts[1] == \"bin\":"),
    ("TestStep7b.test_D54_folder_names_match_without_regard_to_case",
     "            if fnmatch.fnmatchcase(d.lower(), pat.lower()):", "            if fnmatch.fnmatchcase(d, pat):"),
    ("TestStep7b.test_D54_a_record_line_counts_only_with_its_hash_and_inside_the_venv",
     '            return rel in rec and not os.path.islink(full) and record_hash_of(full) == rec[rel]',
     '            return rel in rec'),
    ("TestStep7b.test_D54_a_file_written_into_an_npm_package_is_foreign",
     "        if not (name.endswith(NPM_CODE) or NPM_META.match(name)):\n            return False",
     "        if False:\n            return False"),
    ("TestStep7b.test_D54_npm_needs_a_tracked_package_json_and_a_matching_lock",
     "                ok = (self.payload or self.tracked(project)) and all(", "                ok = True or all("),
    ("TestStep7b.test_D54_pycache_needs_a_real_pyc_beside_its_source",
     "            return pyc_ok(os.path.join(self.wt, rel), need_source=not self.payload) and \"pyc\"",
     "            return parts[-1].endswith(\".pyc\") and \"pyc\""),
    ("TestStep7b.test_D54_the_register_is_found_from_the_account_not_from_HOME",
     "    return pwd.getpwuid(os.getuid()).pw_dir", "    return os.path.expanduser(\"~\")"),
    ("TestStep7b.test_D54_payload_mode_skips_only_the_git_check",
     "                ok = (self.payload or self.tracked(project)) and all((",
     "                ok = self.tracked(project) and all(("),
    ("TestStep7b.test_D54_payload_mode_skips_only_the_git_check",
     'own.get("name") == entry, own.get("version") == info.get("version"),',
     'own.get("name") == entry, (self.payload or own.get("version") == info.get("version")),'),
    ("TestStep7b.test_D54b_retire_hands_each_cache_to_trash_cache_and_deletes_none_itself",
     "        trashed = trash_caches(cfg, wt, by, repo)\n", "        trashed = []\n"),
    ("TestStep7b.test_D54b_a_refused_trash_cache_keeps_the_worktree",
     "        if code != 0:\n            raise Refused(\"trash-cache refused", "        if False:\n            raise Refused(\"trash-cache refused"),
    ("TestStep7b.test_D54b_each_trashed_cache_is_logged_with_its_entry_and_flags",
     "        log(cfg, repo, event=\"cache-trashed\"", "        dict(cfg=cfg, repo=repo, event=\"cache-trashed\""),
    ("TestStep7b.test_D54b_payload_mode_checks_only_the_pyc_header",
     "            return pyc_ok(os.path.join(self.wt, rel), need_source=not self.payload) and \"pyc\"",
     "            return pyc_ok(os.path.join(self.wt, rel)) and \"pyc\""),
    ("TestStep7b.test_D54c_a_forged_record_over_a_planted_parquet_is_trashed_not_kept",
     "        code, info, err = cfg.trasher(os.path.join(wt, root), wt, by)",
     "        code, info, err = 2, None, 'mutant'"),
    ("TestStep7b.test_N5_1_in_the_trash_only_a_real_pyc_header_passes",
     "    return (len(head) == 17 and any(lo <= magic <= hi for lo, hi in PYC_MAGIC)",
     "    return (len(head) == 17 and True"),
    ("TestStep7b.test_N5_1_in_the_trash_only_a_real_pyc_header_passes",
     "            and int.from_bytes(head[4:8], \"little\") in PYC_FLAGS and head[16] in PYC_CODE)",
     "            and head[16] in PYC_CODE)"),
    ("TestStep7b.test_N5_1_in_the_trash_only_a_real_pyc_header_passes",
     "            and int.from_bytes(head[4:8], \"little\") in PYC_FLAGS and head[16] in PYC_CODE)",
     "            and int.from_bytes(head[4:8], \"little\") in PYC_FLAGS)"),
    ("TestStep7b.test_N5_1_in_the_trash_only_a_real_pyc_header_passes",
     "            head = f.read(17)", "            head = f.read(16)"),
    ("TestStep7b.test_N6_1_only_a_file_named_pyc_counts_as_a_pyc",
     '        if len(parts) >= 2 and parts[-2] == "__pycache__" and parts[-1].endswith(".pyc"):',
     '        if len(parts) >= 2 and parts[-2] == "__pycache__":'),
    ("TestStep7b.test_V4N_the_never_cache_list_is_one_tracked_file",
     'REPO_NEVER_CACHE = os.path.join(os.path.dirname(HERE), "settings", "never-cache.json")',
     'REPO_NEVER_CACHE = os.path.join(os.path.dirname(HERE), "settings", "other.json")'),
    ("TestStep7b.test_V4W2_a_lease_planted_in_an_older_scratch_job_blocks",
     "        old = older_than(job, created - SLACK)\n", "        old = None\n"),
    ("TestStep7b.test_V4R4_a_planted_marker_does_not_make_data_a_cache",
     "        if why:\n            left[rel] = why", "        if False:\n            left[rel] = why"),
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
