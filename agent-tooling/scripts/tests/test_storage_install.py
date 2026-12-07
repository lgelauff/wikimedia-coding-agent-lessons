"""Tests for the swap's two install scripts (D48; Annex C "The swap, in two parts"; V5 checks).

Root part, `storage_root_install`, run here as the user with --root and --manifest pointed at a
throwaway tree (its rehearsal mode; refused as root): it installs, hashes match the manifest, a
wrong digest is refused, `--restore` brings back every `.prev`. What needs root (owner change,
the real /usr/local/bin) is untested until the swap.

User part, `storage_user_install.py`, run in-process with its destinations under a throwaway
root: it refuses a staged file that differs from the frozen manifest; it installs; on a forced
self-test failure it restores every old file by itself.

MutantControls: each check removed, its test must fail.

Run: python3 -m unittest agent-tooling.scripts.tests.test_storage_install
"""
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT_SCRIPT = HERE.parent / "storage_root_install"
USER_SCRIPT = HERE.parent / "storage_user_install.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))
HEADER = ["path", "sha256", "destination", "owner", "mode", "note", "base_sha256"]


def load(path, name):
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


user_mod = load(USER_SCRIPT, "storage_user_install_under_test")


def sha(b):
    return hashlib.sha256(b).hexdigest()


class Base(unittest.TestCase):
    ROOT = ROOT_SCRIPT
    U = user_mod

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="install-", dir=TEST_ROOT)))
        self.stage = self.tmp / "stage"
        self.stage.mkdir()
        self.root = self.tmp / "root"
        (self.root / "usr/local/bin").mkdir(parents=True)
        self.lines = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def staged(self, name, data, dest, mode="755", base=""):
        p = self.stage / name
        p.write_bytes(data)
        self.lines.append([str(p), sha(data), dest, "root:wheel" if dest.startswith("/usr/local/bin/") else "",
                           mode, "test", base])
        return p

    def manifest(self):
        m = self.tmp / "MANIFEST.tsv"
        m.write_text("\n".join("\t".join(x) for x in [HEADER] + self.lines) + "\n")
        return m, sha(m.read_bytes())

    def root_run(self, *args):
        return subprocess.run([sys.executable, str(self.ROOT)] + list(args), capture_output=True, text=True)

    def bin(self, name):
        return self.root / "usr/local/bin" / name


class TestRootPart(Base):
    def setUp(self):
        super().setUp()
        self.bin("cold_seal.py").write_bytes(b"old seal\n")
        self.staged("custody.py", b"new custody\n", "/usr/local/bin/custody.py")
        self.staged("cold_seal.py", b"new seal\n", "/usr/local/bin/cold_seal.py")
        self.staged("plist", b"<plist/>", "/Users/x/Library/LaunchAgents/a.plist", mode="644")

    def install(self, digest=None):
        m, full = self.manifest()
        return self.root_run("--root", str(self.root), "--manifest", str(m), digest or full[:16])

    def test_V5_root_installs_and_hashes_match_the_manifest(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sha(self.bin("custody.py").read_bytes()), sha(b"new custody\n"))
        self.assertEqual(oct(self.bin("custody.py").stat().st_mode & 0o777), "0o755")
        self.assertEqual(self.bin("cold_seal.py.prev").read_bytes(), b"old seal\n")
        self.assertFalse((self.root / "Users").exists())        # only /usr/local/bin lines

    def test_V5_root_a_wrong_digest_is_refused(self):
        r = self.install("0" * 16)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.bin("custody.py").exists())
        r = self.install(self.manifest()[1][:8])                 # too short to be a check
        self.assertNotEqual(r.returncode, 0)

    def test_V5_root_a_staged_file_that_differs_is_refused_before_anything_is_written(self):
        (self.stage / "cold_seal.py").write_bytes(b"tampered\n")
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.bin("custody.py").exists())
        self.assertEqual(self.bin("cold_seal.py").read_bytes(), b"old seal\n")

    def test_V5_root_restore_brings_back_every_prev_and_removes_new_files(self):
        self.assertEqual(self.install().returncode, 0)
        r = self.root_run("--root", str(self.root), "--restore")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.bin("cold_seal.py").read_bytes(), b"old seal\n")
        self.assertFalse(self.bin("cold_seal.py.prev").exists())
        self.assertFalse(self.bin("custody.py").exists())

    def test_V5_root_a_staged_symlink_is_refused(self):
        real = self.stage / "custody.py"
        moved = self.tmp / "elsewhere.py"
        real.rename(moved)
        real.symlink_to(moved)
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.bin("custody.py").exists())

    def test_V5_root_a_second_install_over_an_uncleared_one_is_refused(self):
        # the state file of an earlier install is still there (its .prev files already cleared)
        self.bin(".storage_root_install.json").write_text('{"created": [], "replaced": []}')
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.bin("custody.py").exists())

    def test_V1A12_a_setuid_mode_or_another_owner_is_refused(self):
        self.lines[0][4] = "4755"
        self.assertNotEqual(self.install().returncode, 0)
        self.lines[0][4], self.lines[0][3] = "755", "lodewijk:staff"
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.bin("custody.py").exists())

    def test_V1A12b_restore_touches_nothing_outside_bin(self):
        victim = self.tmp / "victim.txt"
        victim.write_text("keep me")
        self.bin(".storage_root_install.json").write_text(
            '{"created": ["%s"], "replaced": []}' % victim)
        r = self.root_run("--root", str(self.root), "--restore")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(victim.read_text(), "keep me")

    def test_root_bare_invocation_is_refused(self):
        self.assertEqual(self.root_run().returncode, 2)


class TestUserPart(Base):
    def setUp(self):
        super().setUp()
        self.bin("custody.py").write_bytes(b"new custody\n")       # the root part is done
        self.staged("custody.py", b"new custody\n", "/usr/local/bin/custody.py")
        self.plist = "/Users/x/Library/LaunchAgents/org.agent.storage-daily.plist"
        self.staged("plist", b"<plist v2/>", self.plist, mode="644")
        self.conf = "/Users/x/.config/thing.json"
        old = self.root / self.conf.lstrip("/")
        old.parent.mkdir(parents=True)
        old.write_bytes(b'{"v": 1}')
        self.staged("thing.json", b'{"v": 2}', self.conf, mode="600", base=sha(b'{"v": 1}'))
        self.U.print = lambda *a, **k: None       # keep the test output readable

    def cfg(self, tests=None):
        def selftests(cfg, rows):
            hashes = self.U.default_selftests(cfg, rows)[0]
            return [hashes] + [(n, (lambda ok=ok: (ok, "x"))) for n, ok in (tests or [])]
        return self.U.Cfg(str(self.tmp / "home"), manifest=str(self.manifest()[0]), root=str(self.root),
                          backups=str(self.tmp / "backups"), selftests=selftests)

    def at(self, dest):
        return self.root / dest.lstrip("/")

    def test_V5_user_installs_and_backs_up_what_it_replaces(self):
        backup = self.U.install(self.cfg(), self.manifest()[1][:16])
        self.assertEqual(self.at(self.plist).read_bytes(), b"<plist v2/>")
        self.assertEqual(self.at(self.conf).read_bytes(), b'{"v": 2}')
        self.assertEqual(Path(backup + self.conf).read_bytes(), b'{"v": 1}')

    def test_V5_user_a_staged_file_that_differs_from_the_frozen_manifest_is_refused(self):
        m, full = self.manifest()
        (self.stage / "plist").write_bytes(b"changed after the freeze")
        with self.assertRaises(self.U.Refused):
            self.U.install(self.U.Cfg(str(self.tmp / "home"), manifest=str(m), root=str(self.root),
                                      backups=str(self.tmp / "backups"), selftests=lambda c, r: []), full[:16])
        self.assertFalse(self.at(self.plist).exists())

    def test_V5_user_a_failed_selftest_restores_every_old_file_by_itself(self):
        with self.assertRaises(self.U.Refused) as c:
            self.U.install(self.cfg([("forced", False)]), self.manifest()[1][:16])
        self.assertIn("SELF-TEST FAILED", str(c.exception))
        self.assertEqual(self.at(self.conf).read_bytes(), b'{"v": 1}')
        self.assertFalse(self.at(self.plist).exists())

    def test_V5_user_the_hash_selftest_catches_a_missing_root_part(self):
        self.bin("custody.py").unlink()
        with self.assertRaises(self.U.Refused) as c:
            self.U.install(self.cfg(), self.manifest()[1][:16])
        self.assertIn("hashes in place", str(c.exception))
        self.assertEqual(self.at(self.conf).read_bytes(), b'{"v": 1}')

    def test_V5_user_a_destination_changed_since_the_manifest_is_refused(self):
        self.at(self.conf).write_bytes(b'{"v": "edited by hand"}')
        with self.assertRaises(self.U.Refused):
            self.U.install(self.cfg(), self.manifest()[1][:16])
        self.assertFalse(self.at(self.plist).exists())

    def test_V5_user_a_new_files_destination_must_not_exist(self):
        self.at(self.plist).parent.mkdir(parents=True)
        self.at(self.plist).write_bytes(b"someone else's")
        with self.assertRaises(self.U.Refused):
            self.U.install(self.cfg(), self.manifest()[1][:16])
        self.assertEqual(self.at(self.plist).read_bytes(), b"someone else's")

    def test_V1A13_the_bytes_hashed_are_the_bytes_installed(self):
        cfg = self.cfg()
        rows = self.U.read_manifest(cfg, self.manifest()[1][:16])
        (self.stage / "plist").write_bytes(b"swapped between hash and install")
        self.U.install_rows(cfg, rows)
        self.assertEqual(self.at(self.plist).read_bytes(), b"<plist v2/>")

    def test_V5_user_a_wrong_digest_is_refused(self):
        with self.assertRaises(self.U.Refused):
            self.U.install(self.cfg(), "0" * 16)


ROOT_MUTANTS = [
    ("TestRootPart.test_V5_root_a_wrong_digest_is_refused",
     "    if len(digest) < 12 or not all(c in \"0123456789abcdef\" for c in digest) or not full.startswith(digest):",
     "    if False:"),
    ("TestRootPart.test_V5_root_a_staged_file_that_differs_is_refused_before_anything_is_written",
     '        if hashlib.sha256(data).hexdigest() != r["sha256"]:', "        if False:"),
    ("TestRootPart.test_V5_root_installs_and_hashes_match_the_manifest",
     '            os.rename(dest, dest + ".prev")', "            os.remove(dest)"),
    ("TestRootPart.test_V5_root_restore_brings_back_every_prev_and_removes_new_files",
     '        os.rename(dest + ".prev", dest)', "        pass"),
    ("TestRootPart.test_V5_root_a_staged_symlink_is_refused",
     "    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)", "    fd = os.open(path, os.O_RDONLY)"),
    ("TestRootPart.test_V1A12_a_setuid_mode_or_another_owner_is_refused",
     '        if r["owner"] != OWNER or mode & ~0o755:', "        if False:"),
    ("TestRootPart.test_V1A12b_restore_touches_nothing_outside_bin",
     "        if os.path.dirname(dest) != root + BIN or os.path.islink(dest):", "        if False:"),
    ("TestRootPart.test_V5_root_a_second_install_over_an_uncleared_one_is_refused",
     "    if os.path.lexists(state_p):\n        raise", "    if False:\n        raise"),
]
USER_MUTANTS = [
    ("TestUserPart.test_V5_user_installs_and_backs_up_what_it_replaces",
     "                shutil.copy2(d, b)\n", "                open(b, 'w').close()\n"),
    ("TestUserPart.test_V5_user_a_staged_file_that_differs_from_the_frozen_manifest_is_refused",
     '        if sha256_bytes(r["data"]) != r["sha256"]:', "        if False:"),
    ("TestUserPart.test_V1A13_the_bytes_hashed_are_the_bytes_installed",
     '                f.write(r["data"])', '                f.write(open(r["path"], "rb").read())'),
    ("TestUserPart.test_V5_user_a_failed_selftest_restores_every_old_file_by_itself",
     "        undo(created, replaced)\n", "        pass\n"),
    ("TestUserPart.test_V5_user_the_hash_selftest_catches_a_missing_root_part",
     '               if not os.path.isfile(cfg.dest(r["destination"])) or sha256_path(cfg.dest(r["destination"])) != r["sha256"]]',
     "               if False]"),
    ("TestUserPart.test_V5_user_a_destination_changed_since_the_manifest_is_refused",
     "        if base and (not os.path.isfile(d) or os.path.islink(d) or sha256_path(d) != base):", "        if False:"),
    ("TestUserPart.test_V5_user_a_new_files_destination_must_not_exist",
     "        if not base and os.path.lexists(d):", "        if False:"),
    ("TestUserPart.test_V5_user_a_wrong_digest_is_refused",
     "    if len(digest) < 12 or not full.startswith(digest):", "    if False:"),
]


def run_mutant(test_id, old, new, script, attr):
    src = Path(script).read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = Path(d, Path(script).name)
        p.write_text(src.replace(old, new))
        value = p if attr == "ROOT" else load(p, "install_mutant_%d" % abs(hash(test_id)))
        cls_name, meth = test_id.split(".")
        mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {attr: value})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in ROOT_MUTANTS if not run_mutant(*m, ROOT_SCRIPT, "ROOT")]
        survived += [m[0] for m in USER_MUTANTS if not run_mutant(*m, USER_SCRIPT, "U")]
        self.assertEqual(survived, [])

    def test_every_guard_test_has_a_mutant(self):
        covered = {m[0] for m in ROOT_MUTANTS + USER_MUTANTS} | {"TestRootPart.test_root_bare_invocation_is_refused"}
        missing = ["%s.%s" % (c.__name__, n) for c in (TestRootPart, TestUserPart)
                   for n in dir(c) if n.startswith("test_") and "%s.%s" % (c.__name__, n) not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
