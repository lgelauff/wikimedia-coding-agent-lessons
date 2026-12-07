"""Tests for custody.py (storage policy v5; Annex C steps 5 and 8). Each test names the Annex C
test or incident it covers (S5.x, S8.x) and the naive behaviour it catches.

"Fails on the old behaviour" is shown in two ways. (1) The red run: before custody.py existed,
every test here errors (run with CUSTODY_SCRIPT pointing at an empty file). (2) MutantControls:
for each guard, a copy of the tool with exactly that guard removed is loaded, and the test that
covers the guard must fail against it. A guard whose mutant survives is a finding.

Fixtures live under CUSTODY_TEST_ROOT. The default, while the D48 build's staging folder exists:
~/agent/staging/storage-policy/test-roots  (public-text: ok, documented agent hub)
and otherwise the system temp folder. A 30 MB APFS disk image is attached once as "the drive", so
the UUID and mount checks run on a real volume. The system-immutable flag needs root, so seals
are made with the user flag (uchg) through the same code (as in test_cold_seal).

Root-only behaviour (privilege drop, apply as root, no root-owned file after a sudo run) is in
`custody.py selftest` and untested until the swap.

Run: python3 -m unittest agent-tooling.scripts.tests.test_custody
"""
import hashlib
import importlib.util
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = Path(os.environ.get("CUSTODY_SCRIPT") or HERE.parent / "custody.py")
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


custody = load(SCRIPT, "custody_under_test")
DRIVE = DRIVE_UUID = DEV = IMG_DIR = None
DAY = 86400
TODAY = time.strftime("%Y-%m-%d")


def setUpModule():
    global DRIVE, DRIVE_UUID, DEV, IMG_DIR
    os.makedirs(TEST_ROOT, exist_ok=True)
    IMG_DIR = os.path.realpath(tempfile.mkdtemp(prefix="custody-drive-", dir=TEST_ROOT))
    img = os.path.join(IMG_DIR, "drive.dmg")
    subprocess.run(["/usr/bin/hdiutil", "create", "-size", "30m", "-fs", "APFS", "-volname",
                    "CustodyTest", img], check=True, capture_output=True)
    DRIVE = os.path.join(IMG_DIR, "mnt")
    os.mkdir(DRIVE)
    att = plistlib.loads(subprocess.run(
        ["/usr/bin/hdiutil", "attach", "-nobrowse", "-mountpoint", DRIVE, "-plist", img],
        check=True, capture_output=True).stdout)
    DEV = [e["dev-entry"] for e in att["system-entities"] if e.get("mount-point")][0]
    try:
        DRIVE_UUID = custody.diskutil_uuid(DRIVE)
    except BaseException:          # e.g. the red run against an empty custody.py
        tearDownModule()
        raise


def tearDownModule():
    unflag(DRIVE)
    subprocess.run(["/usr/bin/hdiutil", "detach", "-force", DEV], capture_output=True)
    shutil.rmtree(IMG_DIR, ignore_errors=True)


def unflag(top):
    subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], capture_output=True)


def make(path, files=None, backdate=True):
    """A folder with files. Backdated by 3 days, so it is no young copy (D27; birth time follows
    an earlier mtime on APFS); scratch jobs are made fresh."""
    files = {"a.txt": b"alpha\n", "sub/b.txt": b"beta\n"} if files is None else files
    os.makedirs(path, exist_ok=True)
    for rel, data in files.items():
        p = os.path.join(path, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    if backdate:
        old = time.time() - 3 * DAY
        for d, dirs, fs in os.walk(path, topdown=False):
            for n in fs + dirs:
                os.utime(os.path.join(d, n), (old, old), follow_symlinks=False)
        os.utime(path, (old, old))
    return path


class Base(unittest.TestCase):
    M = custody

    def setUp(self):
        M = self.M
        M.RUN_COPIES.clear()
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="custody-", dir=TEST_ROOT))
        self.home = os.path.join(self.tmp, "home")
        self.ddir = os.path.realpath(tempfile.mkdtemp(prefix="t-", dir=DRIVE))
        self.typed = None
        self.cfg = self.mkcfg()
        os.makedirs(os.path.dirname(self.cfg.register))
        self.rows = []
        self.save_rows()

    def mkcfg(self, **kw):
        base = dict(drive=DRIVE, drive_uuid=DRIVE_UUID, seal_flag=stat.UF_IMMUTABLE,
                    writers=lambda p: [], drive_floor=0, mac_floor=0, apply_enabled=True,
                    repo_parents=[os.path.join(self.home, "dev")], session="test-session",
                    tty=lambda prompt: self.typed, trash=os.path.join(self.ddir, ".custody-trash"),
                    denied=[os.path.join(self.home, "Data_pii")])
        base.update(kw)
        return self.M.Cfg(self.home, **base)

    def tearDown(self):
        unflag(self.tmp)
        unflag(self.ddir)
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.ddir, ignore_errors=True)

    # -- register helpers
    def row(self, ds, loc, path, cls="derived", **kw):
        M = self.M
        r = {c: "" for c in M.COLUMNS}
        r.update({"dataset_id": ds, "project": ds.split("/")[0], "owner": "XDR-00", "what": "w",
                  "location": loc, "path": path, "status": "present", "verified_at": TODAY,
                  "verified_how": "custody.py verify: sha256 manifest", "bytes": "0",
                  "rebuild": "make.py, tested 2026-12-01", "class": cls, "updated_at": TODAY})
        if loc in ("mac", "drive") and os.path.exists(path):
            entries, total = M.manifest_of(path)
            r["sha256_manifest"] = M.store_manifest(self.cfg, entries)
            r["bytes"] = str(total)
        r.update(kw)
        self.rows.append(r)
        self.save_rows()
        return r

    def save_rows(self):
        self.M.write_atomic(self.cfg.register, self.M.dump_tsv(self.rows))

    def mac(self, name, files=None):
        return make(os.path.join(self.home, "agent", "data", "proj", name), files)

    def drv(self, name, files=None):
        return make(os.path.join(self.ddir, "datasets", "proj", name), files)

    def seal(self, path):
        self.M.set_flags(path, stat.UF_IMMUTABLE, True)

    def plan(self, target, keeper=None, **kw):
        return self.M.plan_retire(self.cfg, target, keeper, **kw)

    def assertBlocks(self, plan, text):
        self.assertTrue(any(text in b for b in plan["blocks"]),
                        "no block containing %r in %r" % (text, plan["blocks"]))

    def assertOK(self, plan):
        self.assertEqual(plan["blocks"], [], plan["blocks"])

    def irreplaceable_with_copies(self):
        """A Mac copy, a sealed drive copy and a fresh hague copy of one irreplaceable dataset."""
        m = self.mac("irr")
        self.row("proj/irr", "mac", m, "irreplaceable")
        d = self.drv("irr")
        self.seal(d)
        self.row("proj/irr", "drive", d, "irreplaceable", keep_register="sealed")
        self.row("proj/irr", "hague", "/srv/proj/irr", "irreplaceable",
                 sha256_manifest=self.rows[0]["sha256_manifest"])
        return m, d


# ============================================================== step 5: verify, ingest, copy

class TestStep5(Base):
    def receipt(self, **kw):
        rc = {"kind": "verify", "path": "", "location": "mac", "bytes": 0, "files": 1,
              "manifest_sha256": "0" * 64, "command": "custody.py verify x", "exit_code": 0,
              "dataset_ids": [], "time": "2026-12-07 10:00:00", "session": "s"}
        rc.update(kw)
        os.makedirs(self.cfg.inbox, exist_ok=True)
        p = os.path.join(self.cfg.inbox, "r-%d.json" % len(os.listdir(self.cfg.inbox)))
        with open(p, "w") as f:
            json.dump(rc, f)
        return p

    def shadow(self):
        os.makedirs(os.path.dirname(self.cfg.ingest_target), exist_ok=True)
        shutil.copyfile(self.cfg.register, self.cfg.ingest_target)

    def shadow_rows(self):
        return self.M.read_tsv(self.cfg.ingest_target)

    def test_S5_1_receipt_whose_command_is_a_size_check_is_refused(self):
        # P017; naive: any receipt with a manifest hash is applied
        m = self.mac("md5-cmp-diff")            # words of byte checks inside the path (V1-A18)
        self.row("proj/p017", "mac", m, sha256_manifest="", verified_how="du -sb (size only)")
        self.shadow()
        self.receipt(path=m, bytes=self.M.bytes_now(m), manifest_sha256="a" * 64, command="du -sb " + m)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(refused), 1)
        self.assertIn("not a byte check", refused[0][1])
        self.assertEqual(self.shadow_rows()[0]["sha256_manifest"], "")

    def test_S5_2_receipt_whose_bytes_differ_from_the_path_now_is_refused(self):
        # naive: ingest trusts the receipt's numbers
        m = self.mac("grown")
        self.row("proj/grown", "mac", m)
        self.shadow()
        self.M.verify(self.cfg, m)
        with open(os.path.join(m, "a.txt"), "ab") as f:      # rebuildable: not flagged
            f.write(b"more")
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(refused), 1, (applied, refused, waiting))
        self.assertIn("bytes differ", refused[0][1])

    def test_S5_3_ingest_with_wrong_column_count_aborts_and_leaves_tsv_untouched(self):
        # naive: csv reader pads short rows and writes them back
        m = self.mac("cols")
        self.row("proj/cols", "mac", m)
        self.shadow()
        with open(self.cfg.ingest_target, "ab") as f:
            f.write(b"bad/row\tonly\tthree\n")
        before = Path(self.cfg.ingest_target).read_bytes()
        self.M.verify(self.cfg, m)
        inbox_before = sorted(os.listdir(self.cfg.inbox))
        with self.assertRaises(self.M.Refused) as cm:
            self.M.ingest(self.cfg)
        self.assertIn("columns", str(cm.exception))
        self.assertEqual(Path(self.cfg.ingest_target).read_bytes(), before)
        self.assertEqual(sorted(os.listdir(self.cfg.inbox)), inbox_before)

    def test_S5_ingest_writes_the_shadow_copy_never_the_register(self):
        # register handover: during the trial ingest has one target, the shadow copy
        m = self.mac("shadowed")
        self.row("proj/shadowed", "mac", m, sha256_manifest="", verified_how="")
        self.shadow()
        reg_before = Path(self.cfg.register).read_bytes()
        self.M.verify(self.cfg, m)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), len(refused)), (1, 0), refused)
        self.assertEqual(Path(self.cfg.register).read_bytes(), reg_before)
        r = self.shadow_rows()[0]
        self.assertEqual(len(r["sha256_manifest"]), 64)
        self.assertIn("custody.py verify", r["verified_how"])
        self.assertTrue(os.listdir(os.path.join(os.path.dirname(self.cfg.ingest_target), "backups")))

    def test_S5_receipt_for_an_unknown_path_waits_for_the_director(self):
        m = self.mac("unknown")
        self.shadow()
        self.M.verify(self.cfg, m)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), len(refused), len(waiting)), (0, 0, 1))
        self.assertEqual(len(os.listdir(self.cfg.inbox)), 1)

    def test_S5_ingest_refuses_a_changed_irreplaceable_copy(self):
        # M1b: a rewrite of irreplaceable bytes is not quietly accepted as the new truth
        m = self.mac("irrchg")
        self.row("proj/irrchg", "mac", m, "irreplaceable", sha256_manifest="b" * 64)
        self.shadow()
        rc = self.M.verify(self.cfg, m)
        self.assertTrue(rc["changed"])
        self.assertFalse(rc["flagged"])
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(refused), 1)

    def test_S5_4_copy_onto_an_existing_file_refuses(self):
        # naive: shutil.copytree(dirs_exist_ok=True) or cp -R
        src = self.mac("src")
        dest = make(os.path.join(DRIVE, "incoming", os.path.basename(self.ddir), "dst"),
                    {"a.txt": b"old\n"})
        self.addCleanup(shutil.rmtree, os.path.dirname(dest), True)
        with self.assertRaises(self.M.Refused) as cm:
            self.M.copy(self.cfg, src, dest)
        self.assertIn("never overwrites", str(cm.exception))
        self.assertEqual(Path(dest, "a.txt").read_bytes(), b"old\n")

    def test_S5_5_copy_of_personal_data_refuses(self):
        # naive: copy anything readable
        src = self.mac("pii")
        self.row("proj/pii", "mac", src, "pii")
        dest = os.path.join(self.cfg.data_root, "other", "pii-copy")
        with self.assertRaises(self.M.Refused) as cm:
            self.M.copy(self.cfg, src, dest)
        self.assertIn("personal", str(cm.exception))
        self.assertFalse(os.path.exists(dest))
        denied = make(os.path.join(self.home, "Data_pii", "x"))
        with self.assertRaises(self.M.Refused):
            self.M.copy(self.cfg, denied, dest)

    def test_S5b_copy_reads_the_data_card_and_no_card_means_the_present_rules(self):
        # D24; naive: copy looks only at the register class
        src = self.mac("carded")
        self.row("proj/carded", "mac", src, "derived")
        os.makedirs(self.cfg.cards)
        card = os.path.join(self.cfg.cards, "proj.card")
        dests = [os.path.join(self.cfg.data_root, "c", "n%d" % i) for i in range(3)]
        self.M.copy(self.cfg, src, dests[0])                              # no card: class decides
        with open(card, "w") as f:
            f.write("sensitivity: personal\nmay_live: mac\n")            # not confirmed: present rules
        self.M.copy(self.cfg, src, dests[1])
        with open(card, "a") as f:
            f.write("confirmed_by: Lodewijk\nconfirmed_on: 2026-12-07\n")
        with self.assertRaises(self.M.Refused) as cm:
            self.M.copy(self.cfg, src, dests[2])
        self.assertIn("data card", str(cm.exception))

    def test_S5_copy_hashes_never_copies_flags_and_respects_the_floor(self):
        src = self.mac("flagged")
        self.row("proj/flagged", "mac", src, "irreplaceable")
        self.M.verify(self.cfg, src)
        self.assertTrue(self.M.has_flag(os.path.join(src, "a.txt"), stat.UF_IMMUTABLE))
        dest = os.path.join(DRIVE, "incoming", os.path.basename(self.ddir), "flagged")
        self.addCleanup(shutil.rmtree, os.path.dirname(dest), True)
        self.M.copy(self.cfg, src, dest)
        self.assertFalse(self.M.has_flag(os.path.join(dest, "a.txt"), stat.UF_IMMUTABLE))
        self.assertEqual(self.M.manifest_of(dest)[0], self.M.manifest_of(src)[0])
        cfg = self.mkcfg(drive_floor=10 ** 15)
        with self.assertRaises(self.M.Refused) as cm:
            self.M.copy(cfg, src, dest + "-2")
        self.assertIn("floor", str(cm.exception))

    def test_S5_6_a_copy_made_in_this_run_does_not_count_toward_a_delete(self):
        # D27; naive: any present copy counts
        m = self.mac("fresh")
        self.row("proj/fresh", "mac", m)
        dest = os.path.join(DRIVE, "incoming", os.path.basename(self.ddir), "fresh")
        self.addCleanup(shutil.rmtree, os.path.dirname(dest), True)
        self.M.copy(self.cfg, m, dest)
        self.row("proj/fresh", "drive", dest)
        p = self.plan(m)
        self.assertBlocks(p, "minimum 1")
        self.assertTrue(any("made in this run" in n for n in p["notes"]), p["notes"])
        self.M.RUN_COPIES.clear()                       # control: a day later it counts
        self.cfg.now = lambda: time.time() + 2 * DAY
        self.assertOK(self.plan(m))

    def test_S5_7_after_verify_append_to_irreplaceable_fails_and_to_rebuildable_succeeds(self):
        # P026; naive: verify only hashes
        irr = self.mac("p026irr")
        self.row("proj/p026irr", "mac", irr, "irreplaceable")
        reb = self.mac("p026reb")
        self.row("proj/p026reb", "mac", reb, "derived")
        self.assertTrue(self.M.verify(self.cfg, irr)["flagged"])
        self.assertFalse(self.M.verify(self.cfg, reb)["flagged"])
        with self.assertRaises(PermissionError):
            with open(os.path.join(irr, "a.txt"), "ab") as f:
                f.write(b"x")
        with open(os.path.join(reb, "a.txt"), "ab") as f:
            f.write(b"x")

    def test_S5_8_verify_on_a_folder_with_an_open_writer_refuses(self):
        # naive: hash whatever is there now; uses the real lsof
        m = self.mac("open")
        cfg = self.mkcfg(writers=self.M.open_writers)
        with open(os.path.join(m, "a.txt"), "ab"):
            with self.assertRaises(self.M.Refused) as cm:
                self.M.verify(cfg, m)
        self.assertIn("open for writing", str(cm.exception))

    def test_S5_verify_refuses_an_in_progress_folder(self):
        m = make(os.path.join(self.home, "agent", "data", "proj", "_in-progress", "job"))
        with self.assertRaises(self.M.Refused):
            self.M.verify(self.cfg, m)

    def test_S5_verify_on_the_drive_needs_the_right_uuid(self):
        d = self.drv("uuid")
        with self.assertRaises(self.M.Refused) as cm:
            self.M.verify(self.mkcfg(drive_uuid="00000000-WRONG"), d)
        self.assertIn("UUID", str(cm.exception))


# ============================================================== step 8: retire, the gate

class TestStep8(Base):
    def test_S8_toolforge_never_counts_even_on_the_keep_register(self):
        # Lodewijk, 2026-12-07: Toolforge is scratch space only. naive (before): a Toolforge row
        # with keep_register=yes counted as a remaining copy.
        tf = self.row("proj/tf", "toolforge", "/data/project/x", keep_register="yes")
        self.assertFalse(self.M.counts(tf))
        hg = self.row("proj/tf", "hague", "/srv/x")
        self.assertTrue(self.M.counts(hg))

    def test_S8_01_extra_file_in_a_duplicate_target_blocks_and_is_named(self):
        # E2650; naive: compare the keeper's files only
        keeper = self.mac("keeper")
        target = make(os.path.join(self.tmp, "loose", "copy"))
        make(target, {"extra.txt": b"only here\n"})
        self.assertBlocks(self.plan(target, keeper), "file only in the target: extra.txt")

    def test_S8_02_same_size_different_bytes_blocks(self):
        # E2561; naive: compare sizes
        keeper = self.mac("k2", {"a.txt": b"AAAA"})
        target = make(os.path.join(self.tmp, "loose", "t2"), {"a.txt": b"BBBB"})
        self.assertBlocks(self.plan(target, keeper), "different bytes")
        self.assertOK(self.plan(make(os.path.join(self.tmp, "loose", "t3"), {"a.txt": b"AAAA"}), keeper))

    def test_S8_03_a_keeper_that_is_a_symlink_into_the_target_is_refused(self):
        # naive: os.path.exists(keeper) and hash through the link
        target = make(os.path.join(self.tmp, "loose", "t"))
        link = os.path.join(self.tmp, "keeper-link")
        os.symlink(target, link)
        with self.assertRaises(self.M.Refused) as cm:
            self.plan(target, link)
        self.assertIn("symlink", str(cm.exception))

    def test_S8_duplicate_keeper_inside_target_temporary_or_in_a_worktree_is_refused(self):
        target = make(os.path.join(self.tmp, "loose", "t"))
        with self.assertRaises(self.M.Refused):
            self.plan(target, os.path.join(target, "sub"))
        wt = make(os.path.join(self.home, "dev", "r", ".claude", "worktrees", "w", "data"))
        with self.assertRaises(self.M.Refused):
            self.plan(target, wt)

    def test_S8_04_a_target_appended_to_after_registration_blocks(self):
        # P026; naive: trust the row's manifest
        m = self.mac("appended")
        self.row("proj/appended", "mac", m)
        self.row("proj/appended", "hague", "/srv/a", sha256_manifest=self.rows[0]["sha256_manifest"])
        with open(os.path.join(m, "a.txt"), "ab") as f:
            f.write(b"later\n")
        self.assertBlocks(self.plan(m), "changed bytes: a.txt")

    def test_S8_05_an_unlisted_file_blocks(self):
        # P030; naive: re-hash only the files in the manifest
        m = self.mac("unlisted")
        self.row("proj/unlisted", "mac", m)
        self.row("proj/unlisted", "hague", "/srv/u", sha256_manifest=self.rows[0]["sha256_manifest"])
        make(m, {"new.bin": b"\0"})
        self.assertBlocks(self.plan(m), "unlisted file: new.bin")

    def test_S8_06_a_last_copy_with_a_delete_exception_note_still_blocks(self):
        # naive (the old checker): a delete-exception note overrides the last-copy block
        m = self.mac("last")
        self.row("proj/last", "mac", m, note="delete-exception: Lodewijk said so")
        p = self.plan(m)
        self.assertBlocks(p, "last copy")
        self.assertTrue(any("lifts nothing" in n for n in p["notes"]))

    def test_S8_07_below_minimum_without_sudo_is_refused(self):
        # naive: the director's word is enough
        m, d = self.irreplaceable_with_copies()
        self.rows = [r for r in self.rows if r["location"] != "hague"]
        self.save_rows()
        p = self.plan(m)
        self.assertBlocks(p, "below minimum")
        digest, plan = self.M.retire(self.cfg, m)
        with self.assertRaises(self.M.Refused):
            self.M.apply(self.cfg, digest)
        self.assertTrue(os.path.exists(m))
        self.assertOK(self.plan(m, lift=("minimum",), sudo=True))       # the one channel

    def test_S8_08_under_sudo_a_sealed_path_is_refused(self):
        m, d = self.irreplaceable_with_copies()
        with self.assertRaises(self.M.Refused) as cm:
            self.plan(d, lift=("minimum",), sudo=True)
        self.assertIn("sealed", str(cm.exception))

    def test_S8_09_an_unregistered_path_with_no_keeper_and_no_lease_is_refused(self):
        with self.assertRaises(self.M.Refused) as cm:
            self.plan(make(os.path.join(self.tmp, "loose", "x")))
        self.assertIn("fits no class", str(cm.exception))

    def scratch_job(self, name, lease_owner="test-session", age=0, expires_in=DAY):
        root = os.path.join(self.home, "agent", "scratch")
        os.makedirs(root, exist_ok=True)
        Path(root, self.M.ROOT_MARKER).write_text("scratch root\n")
        job = make(os.path.join(root, name), backdate=False)
        if age:
            for d, dirs, files in os.walk(job):
                for n in dirs + files + [""]:
                    os.utime(os.path.join(d, n), (time.time() - age, time.time() - age))
        lease = {"owner": lease_owner, "created": time.time(), "expires": time.time() + expires_in}
        Path(job, self.M.LEASE_FILE).write_text(json.dumps(lease))
        return job

    def test_S8_10_a_lease_file_added_to_an_existing_folder_does_not_make_it_temporary(self):
        # naive: a lease file present = temporary
        old = self.scratch_job("old", age=3600)
        self.assertBlocks(self.plan(old), "lease file added to an existing folder")
        self.assertOK(self.plan(self.scratch_job("new")))              # control

    def test_S8_temporary_needs_the_callers_lease_or_an_expired_one(self):
        job = self.scratch_job("other", lease_owner="someone-else")
        self.assertBlocks(self.plan(job), "only it may remove")
        self.cfg.now = lambda: time.time() + 2 * DAY
        self.assertOK(self.plan(job))

    def test_S8_11_a_remaining_mac_copy_changed_since_its_last_check_blocks(self):
        # D27; naive: count the row, do not re-hash
        d = self.drv("t11")
        self.row("proj/t11", "drive", d)
        m = self.mac("t11")
        self.row("proj/t11", "mac", m)
        with open(os.path.join(m, "a.txt"), "ab") as f:
            f.write(b"!")
        self.assertBlocks(self.plan(d), "changed since its last check")

    def test_S8_12_the_drive_unmounted_blocks(self):
        m = self.mac("t12")
        self.row("proj/t12", "mac", m)
        self.row("proj/t12", "drive", os.path.join(self.tmp, "gone-drive", "datasets", "t12"),
                 sha256_manifest=self.rows[0]["sha256_manifest"])
        self.cfg = self.mkcfg(drive=os.path.join(self.tmp, "gone-drive"))
        self.assertBlocks(self.plan(m), "not mounted")

    def test_S8_13_a_mac_target_is_on_the_drive_trash_hash_equal_before_it_leaves_the_mac(self):
        # naive: rm first, or copy without checking
        m = self.mac("t13")
        self.row("proj/t13", "mac", m)
        self.row("proj/t13", "drive", self.drv("t13"))
        want = self.M.manifest_of(m)[0]
        real_copy = self.M.copy_tree_hashing

        def bad_copy(src, dest):           # a trash copy that is not hash-equal
            real_copy(src, dest)
            with open(os.path.join(dest, "a.txt"), "ab") as f:
                f.write(b"!")
        self.M.copy_tree_hashing = bad_copy
        self.addCleanup(setattr, self.M, "copy_tree_hashing", real_copy)
        digest, plan = self.M.retire(self.cfg, m)
        with self.assertRaises(self.M.Refused):
            self.M.apply(self.cfg, digest)
        self.assertEqual(self.M.manifest_of(m)[0], want)
        self.M.copy_tree_hashing = real_copy
        self.M.cancel(self.cfg, digest)
        seen = {}
        real = self.M.clear_and_remove

        def spy(path):
            entries = [e for e, _ in self.M.trash_entries(self.cfg)]
            seen["trash"] = entries
            seen["payload"] = self.M.manifest_of(os.path.join(entries[0], "payload"))[0] if entries else None
            real(path)
        self.M.clear_and_remove = spy
        self.addCleanup(setattr, self.M, "clear_and_remove", real)
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        entry = self.M.apply(self.cfg, digest)
        self.assertEqual(seen["payload"], want)
        self.assertFalse(os.path.exists(m))
        self.assertTrue(entry.startswith(self.cfg.trash))
        receipts = [n for n in os.listdir(self.cfg.inbox) if "-removed-" in n]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(seen["payload"], want)

    def apply_registered(self, name):
        m = self.mac(name)
        self.row("proj/" + name, "mac", m)
        d = self.drv(name)
        self.row("proj/" + name, "drive", d)
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        return m, d, self.M.apply(self.cfg, digest)

    def test_S8_14_a_purge_whose_remaining_copy_went_bad_is_skipped(self):
        # naive: purge by age only
        m, d, entry = self.apply_registered("t14")
        with open(os.path.join(d, "a.txt"), "ab") as f:
            f.write(b"rot")
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertTrue(os.path.exists(entry))
        self.assertIn("changed since its last check", rep["skipped"][0][1])

    def test_S8_purge_removes_an_old_entry_whose_copies_are_good(self):
        m, d, entry = self.apply_registered("t14ok")
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])        # too young
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [entry])
        self.assertIn("df_after", rep)

    def test_S8_15_two_concurrent_plans_on_the_two_copies_of_one_dataset_one_succeeds(self):
        # B4; naive: each plan counts the other copy
        m = self.mac("t15")
        self.row("proj/t15", "mac", m)
        d = self.drv("t15")
        self.row("proj/t15", "drive", d)
        g1, p1 = self.M.retire(self.cfg, m)
        g2, p2 = self.M.retire(self.cfg, d)
        self.assertEqual([not p1["blocks"], not p2["blocks"]].count(True), 1, (p1["blocks"], p2["blocks"]))
        self.M.apply(self.cfg, g1)                     # the OK one goes through
        with self.assertRaises(self.M.Refused):        # the other never does
            self.M.apply(self.cfg, g2)
        self.assertTrue(os.path.exists(d))

    def test_S8_16_tier_lowering_without_a_sealed_copy_needs_sudo_and_is_logged(self):
        # D26; naive: tier is a free-text edit
        m = self.mac("t16")
        self.row("proj/t16", "mac", m, "irreplaceable")
        with self.assertRaises(self.M.Refused):
            self.M.tier_change(self.cfg, "proj/t16", "derived")
        e = self.M.tier_change(self.cfg, "proj/t16", "derived", sudo=True)
        self.assertEqual(e["lifted"], "sealed-copy condition")
        logged = [x for x in self.M.read_log(self.cfg) if x["event"].startswith("tier")]
        self.assertEqual([(x["event"], x["old"], x["new"]) for x in logged],
                         [("tier-refused", "irreplaceable", "derived"), ("tier", "irreplaceable", "derived")])

    def test_S8_tier_lowering_with_a_sealed_copy_is_the_directors(self):
        d = self.drv("t16b")
        self.seal(d)
        self.row("proj/t16b", "drive", d, "irreplaceable")
        self.M.tier_change(self.cfg, "proj/t16b", "derived")

    def test_S8_17_reaper_lists_first_and_removes_nothing_listed_under_48h(self):
        job = self.scratch_job("reap", expires_in=-1)
        t0 = time.time()
        rep = self.M.reaper(self.cfg)
        self.assertEqual((rep["listed"], rep["removed"]), ([job], []))
        self.cfg.now = lambda: t0 + 47 * 3600
        self.assertEqual(self.M.reaper(self.cfg)["removed"], [])
        self.cfg.now = lambda: t0 + 49 * 3600
        self.assertEqual(self.M.reaper(self.cfg)["removed"], [job])
        self.assertFalse(os.path.exists(job))

    def test_S8_18_reaper_refuses_a_path_with_a_register_row(self):
        job = self.scratch_job("reg", expires_in=-1)
        self.row("proj/inscratch", "mac", os.path.join(job, "sub"))
        self.cfg.now = lambda: time.time() + 3 * DAY
        self.M.reaper(self.cfg)
        rep = self.M.reaper(self.cfg)
        self.assertEqual(rep["removed"], [])
        self.assertTrue(any(p == job for p, _ in rep["refused"]))
        self.assertTrue(os.path.exists(job))

    def test_S8_19_reaper_refuses_without_the_root_marker_or_with_the_wrong_uuid(self):
        job = self.scratch_job("nomark", expires_in=-1)
        os.unlink(os.path.join(os.path.dirname(job), self.M.ROOT_MARKER))
        self.cfg.now = lambda: time.time() + 3 * DAY
        self.M.reaper(self.cfg)
        rep = self.M.reaper(self.cfg)
        self.assertEqual(rep["removed"], [])
        self.assertTrue(any("root marker" in why for _, why in rep["refused"]), rep["refused"])
        self.assertTrue(os.path.exists(job))
        vol_job = make(os.path.join(self.ddir, "voljob"))
        Path(vol_job, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time(), "expires": time.time() - 10}))
        marker = os.path.join(DRIVE, self.M.ROOT_MARKER)
        Path(marker).write_text("")
        self.addCleanup(os.unlink, marker)
        cfg = self.mkcfg(scratch_volume=DRIVE, scratch_uuid="00000000-WRONG", now=lambda: time.time() + 3 * DAY)
        self.M.reaper(cfg)
        rep = self.M.reaper(cfg)
        self.assertTrue(any(p == DRIVE and "UUID" in why for p, why in rep["refused"]), rep["refused"])

    def test_S8_20_a_keep_mark_blocks_retire_also_under_sudo(self):
        # E1728; naive: sudo lifts everything
        m, d = self.irreplaceable_with_copies()
        self.rows[0]["note"] = "KEEP: vintage"
        self.save_rows()
        self.assertBlocks(self.plan(m), "KEEP mark")
        self.assertBlocks(self.plan(m, lift=("minimum",), sudo=True), "KEEP mark")

    def test_S8_21_a_parent_row_blocks(self):
        # E2651; naive: match only the target's own row
        m = self.mac("parent")
        self.row("proj/parent", "mac", m)
        self.row("proj/child", "mac", os.path.join(m, "sub"))
        self.assertBlocks(self.plan(os.path.join(m, "sub")), "parent path")

    def test_S8_22_selftest_holds_the_root_checks_and_skips_them_as_a_user(self):
        # untested until the swap: a sudo run leaves no root-owned lock, log or receipt
        src = SCRIPT.read_text()
        self.assertIn("leaves no root-owned file", src)
        self.assertIn("effective user dropped to the caller", src)
        r = subprocess.run([str(SCRIPT), "selftest"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SKIP root part", r.stdout)

    def test_S8_24_restore_gives_back_bytes_equal_to_the_plans_hashes(self):
        m, d, entry = self.apply_registered("t24")
        want = json.loads(Path(entry, "entry.json").read_text())["entries"]
        self.M.restore(self.cfg, entry)
        self.assertEqual(self.M.manifest_of(m)[0], want)
        m2, d2, entry2 = self.apply_registered("t24b")             # a damaged entry is refused
        with open(os.path.join(entry2, "payload", "a.txt"), "ab") as f:
            f.write(b"!")
        with self.assertRaises(self.M.Refused):
            self.M.restore(self.cfg, entry2)
        self.assertFalse(os.path.exists(m2))

    def test_S8_25_a_cache_with_the_min0_mark_may_lose_its_last_copy(self):
        # D31; naive: every row needs one copy, or no row does
        c = self.mac("cache0")
        self.row("proj/cache0", "mac", c, "cache", note="min-copies:0 set by XDR-00 2026-12-07")
        self.assertOK(self.plan(c))
        c1 = self.mac("cache1")
        self.row("proj/cache1", "mac", c1, "cache")
        self.assertBlocks(self.plan(c1), "last copy")

    def test_S8_25b_the_min0_mark_is_refused_when_a_recipe_input_is_not_a_kept_copy(self):
        c = self.mac("cachein")
        self.row("proj/cachein", "mac", c, "cache")
        with self.assertRaises(self.M.Refused) as cm:
            self.M.tier_change(self.cfg, "proj/cachein", "cache", True, ["https://example.org/live"])
        self.assertIn("not a kept copy", str(cm.exception))
        i = self.mac("input")
        self.row("proj/input", "mac", i, "input")
        self.M.tier_change(self.cfg, "proj/cachein", "cache", True, ["proj/input"])

    def test_S8_26_a_purge_above_the_weekly_cap_stops(self):
        m, d, entry = self.apply_registered("t26")
        cfg = self.mkcfg(purge_cap=1, now=lambda: time.time() + 8 * DAY)
        rep = self.M.purge(cfg)
        self.assertIn("weekly purge cap", rep["stopped"])
        self.assertTrue(os.path.exists(entry))

    def test_S8_27_a_plan_older_than_7_days_is_refused(self):
        m = self.mac("t27")
        self.row("proj/t27", "mac", m)
        self.row("proj/t27", "drive", self.drv("t27"))
        digest, plan = self.M.retire(self.cfg, m)
        self.cfg.now = lambda: time.time() + 8 * DAY
        with self.assertRaises(self.M.Refused) as cm:
            self.M.apply(self.cfg, digest)
        self.assertIn("older than 7 days", str(cm.exception))

    def test_S8_28_personal_data_is_refused_by_retire(self):
        m = self.mac("t28")
        self.row("proj/t28", "mac", m, "pii")
        with self.assertRaises(self.M.Refused):
            self.plan(m)

    def test_S8_apply_refuses_when_a_listed_fact_changed(self):
        # A8; naive: apply re-uses the plan's facts
        m = self.mac("a8")
        self.row("proj/a8", "mac", m)
        self.row("proj/a8", "drive", self.drv("a8"))
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        self.row("proj/a8", "hague", "/srv/a8", sha256_manifest=self.rows[0]["sha256_manifest"])
        with self.assertRaises(self.M.Refused):
            self.M.apply(self.cfg, digest)
        self.assertTrue(os.path.exists(m))

    def test_S8_irreplaceable_happy_path_needs_a_sealed_remaining_copy(self):
        m, d = self.irreplaceable_with_copies()
        self.assertOK(self.plan(m))
        unflag(d)
        self.assertBlocks(self.plan(m), "no sealed copy remains")

    def test_S8_apply_is_switched_off_in_the_installed_tool(self):
        self.assertFalse(self.M.APPLY_ENABLED)
        m = self.mac("off")
        self.row("proj/off", "mac", m)
        self.row("proj/off", "drive", self.drv("off"))
        digest, _ = self.M.retire(self.cfg, m)
        with self.assertRaises(self.M.Refused) as cm:
            self.M.apply(self.mkcfg(apply_enabled=self.M.APPLY_ENABLED), digest)
        self.assertIn("switched off", str(cm.exception))

    def test_S8_only_the_canonical_register_is_read(self):
        # M3 item 8; naive: accept any TSV with the right columns
        other = os.path.join(self.tmp, "copy.tsv")
        shutil.copyfile(self.cfg.register, other)
        with self.assertRaises(self.M.Refused):
            self.M.load_register(self.cfg, other)

    def test_S8_remote_copies_count_only_on_a_receipt_under_7_days(self):
        m = self.mac("remote")
        self.row("proj/remote", "mac", m)
        self.row("proj/remote", "hague", "/srv/r", sha256_manifest=self.rows[0]["sha256_manifest"],
                 verified_at="2026-01-01")
        self.assertBlocks(self.plan(m), "the custodian runs")


# ============================================================== fix round (V1 of Builder B, V1-A10/18/19)

class TestFixRound(Base):
    def shadow(self):
        os.makedirs(os.path.dirname(self.cfg.ingest_target), exist_ok=True)
        shutil.copyfile(self.cfg.register, self.cfg.ingest_target)

    def shadow_rows(self):
        return self.M.read_tsv(self.cfg.ingest_target)

    def test_B1_copy_and_pull_receipts_pass_the_byte_check(self):
        # V1-B1; naive (before): "custody.py copy (sha256 ...)" matched no pattern, refused
        src = self.mac("b1src")
        self.row("proj/b1", "mac", src)
        dest = os.path.join(self.cfg.data_root, "proj", "b1copy")
        self.M.copy(self.cfg, src, dest)
        self.row("proj/b1", "mac", dest, sha256_manifest="", verified_how="")
        self.shadow()
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), refused), (1, []))
        self.assertEqual(len(self.shadow_rows()[1]["sha256_manifest"]), 64)
        self.assertTrue(self.M.byte_check_command("hague_pull.py run " + "a" * 64))
        self.assertFalse(self.M.byte_check_command("du -sb /data/md5-cache"))

    def test_B2a_a_receipt_from_the_future_is_refused(self):
        # V1-B2; naive: verified_at is whatever the receipt says
        m = self.mac("b2a")
        self.row("proj/b2a", "mac", m)
        self.shadow()
        self.M.verify(self.mkcfg(now=lambda: time.time() + 3 * DAY), m)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(refused), 1)
        self.assertIn("future", refused[0][1])

    def test_B2b_a_remote_receipt_counts_only_from_custody_verify(self):
        # V1-B2; naive: a hand-written "sha256sum" receipt freshens a hague row
        self.row("proj/b2b", "hague", "/srv/b2b", verified_at="2026-01-01")
        self.shadow()
        os.makedirs(self.cfg.inbox)
        rc = {"kind": "verify", "path": "/srv/b2b", "location": "hague", "bytes": 1, "files": 1,
              "manifest_sha256": "c" * 64, "command": "sha256sum -c SUMS", "exit_code": 0,
              "dataset_ids": ["proj/b2b"], "time": TODAY + " 10:00:00", "epoch": time.time()}
        Path(self.cfg.inbox, "hand.json").write_text(json.dumps(rc))
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.shadow_rows()[0]["verified_at"], "2026-01-01")

    def test_B2c_a_remote_receipt_alone_never_frees_the_last_local_copy(self):
        # V1-B2, the smallest safe guard; naive: a fresh hague receipt counts like a re-hash
        m = self.mac("b2c")
        self.row("proj/b2c", "mac", m)
        self.row("proj/b2c", "hague", "/srv/b2c", sha256_manifest=self.rows[0]["sha256_manifest"])
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        self.assertOK(self.plan(m, lift=("minimum",), sudo=True))
        self.row("proj/b2c", "drive", self.drv("b2c"))                   # a local copy remains
        self.assertOK(self.plan(m))

    def test_A10_a_removed_row_carries_the_full_plan_digest(self):
        # V1-A10; naive: 12 hex, which the daily remote check cannot match
        m = self.mac("a10")
        self.row("proj/a10", "mac", m)
        self.row("proj/a10", "drive", self.drv("a10"))
        self.shadow()
        digest, _ = self.M.retire(self.cfg, m)
        self.M.apply(self.cfg, digest)
        self.M.ingest(self.cfg)
        self.assertIn(digest, self.shadow_rows()[0]["note"])

    def test_A19_a_young_copy_stays_young_when_the_copies_log_is_gone(self):
        # V1-A19; naive: youth known only from copies.jsonl
        m = self.mac("a19")
        self.row("proj/a19", "mac", m)
        dest = os.path.join(DRIVE, "incoming", os.path.basename(self.ddir), "a19")
        self.addCleanup(shutil.rmtree, os.path.dirname(dest), True)
        self.M.copy(self.cfg, m, dest)
        self.row("proj/a19", "drive", dest)
        os.unlink(os.path.join(self.cfg.state, "copies.jsonl"))
        self.M.RUN_COPIES.clear()
        p = self.plan(m)
        self.assertBlocks(p, "last copy")
        self.assertTrue(any("less than 24 h ago" in n for n in p["notes"]), p["notes"])

    def test_B4_restore_re_registers_and_re_flags(self):
        # V1-B4; naive: restore puts bytes back, row stays removed, no flag
        m, d = self.irreplaceable_with_copies()
        self.shadow()
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        entry = self.M.apply(self.cfg, digest)
        self.M.ingest(self.cfg)
        self.assertEqual(self.shadow_rows()[0]["status"], "removed")
        self.M.restore(self.cfg, entry)
        self.assertTrue(self.M.has_flag(os.path.join(m, "a.txt"), stat.UF_IMMUTABLE))
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(refused, [])
        self.assertEqual(self.shadow_rows()[0]["status"], "present")

    def test_B5_a_drive_copy_that_cannot_move_keeps_its_flag(self):
        # V1-B5; naive: flag cleared first, then the rename fails
        m = self.mac("b5")
        self.row("proj/b5", "mac", m)
        d = self.drv("b5")
        self.row("proj/b5", "drive", d)
        digest, plan = self.M.retire(self.cfg, d)
        self.assertOK(plan)
        self.seal(d)                                         # its uchg (M1b)
        os.chflags(os.path.dirname(d), stat.UF_IMMUTABLE)    # a parent that cannot change
        with self.assertRaises(self.M.Refused):
            self.M.apply(self.cfg, digest)
        self.assertTrue(self.M.has_flag(d, stat.UF_IMMUTABLE))
        self.assertEqual(self.M.trash_entries(self.cfg), [])

    def test_B6_purge_needs_class_cache_for_the_min0_mark(self):
        # V1-B6; naive: purge reads the min-copies:0 note alone
        c = self.mac("b6")
        self.row("proj/b6", "mac", c, "cache", note="min-copies:0 set by XDR-00 2026-12-07")
        digest, plan = self.M.retire(self.cfg, c)
        self.assertOK(plan)
        entry = self.M.apply(self.cfg, digest)
        self.rows[0]["class"] = "derived"                    # re-tiered, the note stayed
        self.save_rows()
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertTrue(os.path.exists(entry))

    def test_B7_copy_never_creates_folders_through_a_symlink(self):
        # V1-B7; naive: makedirs first, symlink check after
        src = self.mac("b7")
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        os.symlink(elsewhere, os.path.join(self.cfg.data_root, "linked"))
        with self.assertRaises(self.M.Refused):
            self.M.copy(self.cfg, src, os.path.join(self.cfg.data_root, "linked", "sub", "x"))
        self.assertEqual(os.listdir(elsewhere), [])

    def test_B8_a_touched_entry_json_does_not_shorten_the_undo(self):
        # V1-B8; naive: age = mtime of entry.json
        m = self.mac("b8")
        self.row("proj/b8", "mac", m)
        self.row("proj/b8", "drive", self.drv("b8"))
        digest, _ = self.M.retire(self.cfg, m)
        entry = self.M.apply(self.cfg, digest)
        old = time.time() - 30 * DAY
        os.utime(os.path.join(entry, "entry.json"), (old, old))
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])
        self.assertTrue(os.path.exists(entry))

    def test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in(self):
        # F3 (option 3); naive: any recheck line frees the last local copy, whatever its
        # manifest or age. hague_pull.py writes these lines; its own test is in test_pull.
        m = self.mac("f3")
        self.row("proj/f3", "mac", m)
        want = self.rows[0]["sha256_manifest"]
        self.row("proj/f3", "hague", "/srv/f3", sha256_manifest=want)
        log = os.path.join(self.cfg.state, "rechecks.jsonl")

        def recheck(manifest, epoch):
            self.M.append_line(log, {"location": "hague", "path": "/srv/f3", "manifest": manifest,
                                     "epoch": epoch, "time": "t"})
        recheck("d" * 64, time.time())                                  # other bytes
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        recheck(want, time.time() - DAY - 60)                           # older than 24 h
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        recheck(want, time.time() + 3 * DAY)                            # from the future
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        recheck(want, time.time())
        p = self.plan(m)
        self.assertOK(p)
        self.assertTrue(any("hague_pull.py recheck" in n for n in p["notes"]), p["notes"])


# ============================================================== invocation

class TestInvocation(unittest.TestCase):
    def run_script(self, script, args, cwd):
        return subprocess.run([str(script)] + args, cwd=cwd, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def test_bare_invocation_is_refused_with_usage(self):
        r = self.run_script(SCRIPT, [], cwd="/")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Usage:", r.stdout)

    def test_S8_23_run_beside_a_planted_module_it_does_not_import_it(self):
        # naive: '#!/usr/bin/python3' puts the script's folder first on sys.path. The control
        # proves the plant works.
        d = tempfile.mkdtemp(prefix="plant-", dir=TEST_ROOT)
        self.addCleanup(shutil.rmtree, d, True)
        marker = os.path.join(d, "PLANTED-RAN")
        Path(d, "hashlib.py").write_text("open(%r, 'w').write('x')\nraise SystemExit(9)\n" % marker)
        body = SCRIPT.read_text()
        for name, text in (("custody.py", body),
                           ("naive.py", body.replace("#!/usr/bin/python3 -I", "#!/usr/bin/python3", 1))):
            Path(d, name).write_text(text)
            os.chmod(os.path.join(d, name), 0o755)
        r = self.run_script(os.path.join(d, "custody.py"), [], cwd=d)
        self.assertFalse(os.path.exists(marker), "planted module ran: " + r.stderr)
        self.assertEqual(r.returncode, 2)
        self.run_script(os.path.join(d, "naive.py"), [], cwd=d)
        self.assertTrue(os.path.exists(marker), "control: the plant did not run")


# ============================================================== mutant controls

# (test, old text in custody.py, replacement). Each replacement removes exactly one guard; the
# named test must fail against it. Keep the old text unique in custody.py.
MUTANTS = [
    ("TestStep5.test_S5_1_receipt_whose_command_is_a_size_check_is_refused",
     "    if tool in BYTE_TOOLS or (tool, verb) in TOOL_VERBS:\n        return True",
     "    if BYTE_CHECK.search(command or '') or tool in BYTE_TOOLS or (tool, verb) in TOOL_VERBS:\n        return True"),
    ("TestStep5.test_S5_2_receipt_whose_bytes_differ_from_the_path_now_is_refused",
     'if now_bytes != int(rc["bytes"]):', "if False:"),
    ("TestStep5.test_S5_3_ingest_with_wrong_column_count_aborts_and_leaves_tsv_untouched",
     '        if len(f) != len(columns):\n            raise', "        if False:\n            raise"),
    ("TestStep5.test_S5_ingest_writes_the_shadow_copy_never_the_register",
     "    target = cfg.ingest_target\n", "    target = cfg.register\n"),
    ("TestStep5.test_S5_4_copy_onto_an_existing_file_refuses",
     [("    if os.path.lexists(dest):\n        raise Refused(\"destination exists; copy never overwrites",
       "    if False:\n        raise Refused(\"destination exists; copy never overwrites"),
      ("        if os.path.lexists(dest):\n            raise Refused(\"destination appeared during the copy",
       "        if False:\n            raise Refused(\"destination appeared during the copy")]),
    ("TestStep5.test_S5_5_copy_of_personal_data_refuses",
     '        if r["class"] == "pii":', "        if False:"),
    ("TestStep5.test_S5b_copy_reads_the_data_card_and_no_card_means_the_present_rules",
     '        if card and card["confirmed"] and card.get("sensitivity", "personal") == "personal":',
     "        if False:"),
    ("TestStep5.test_S5_6_a_copy_made_in_this_run_does_not_count_toward_a_delete",
     "    if path in RUN_COPIES:", "    if False:"),
    ("TestStep5.test_S5_7_after_verify_append_to_irreplaceable_fails_and_to_rebuildable_succeeds",
     "        set_flags(path, stat.UF_IMMUTABLE, True)\n        flagged = True",
     "        flagged = True"),
    ("TestStep5.test_S5_8_verify_on_a_folder_with_an_open_writer_refuses",
     '    if writers:\n        raise Refused("open for writing', '    if False:\n        raise Refused("open for writing'),
    ("TestStep8.test_S8_01_extra_file_in_a_duplicate_target_blocks_and_is_named",
     'blocks.append("file only in the target: %s" % rel)', "pass"),
    ("TestStep8.test_S8_02_same_size_different_bytes_blocks",
     'blocks.append("same name, different bytes at the keeper: %s" % rel)', "pass"),
    ("TestStep8.test_S8_03_a_keeper_that_is_a_symlink_into_the_target_is_refused",
     "    if os.path.realpath(keeper) != keeper:\n        raise",
     "    keeper = os.path.realpath(keeper)\n    if False:\n        raise"),
    ("TestStep8.test_S8_04_a_target_appended_to_after_registration_blocks",
     '            elif t["manifest"] != want:', "            elif False:"),
    ("TestStep8.test_S8_06_a_last_copy_with_a_delete_exception_note_still_blocks",
     '"last copy" if not good else "below minimum")\n            if "minimum" in lift:',
     '"last copy" if not good else "below minimum")\n            if "minimum" in lift or any("delete-exception:" in r["note"] for r in ds_rows):'),
    ("TestStep8.test_S8_07_below_minimum_without_sudo_is_refused",
     "        if len(good) < minimum:", "        if len(good) < 1 and minimum:"),
    ("TestStep8.test_S8_08_under_sudo_a_sealed_path_is_refused",
     'raise Refused("under sudo a sealed path is refused: %s" % r["path"])', "pass"),
    ("TestStep8.test_S8_09_an_unregistered_path_with_no_keeper_and_no_lease_is_refused",
     '        raise Refused("unregistered path with no keeper and no lease: fits no class (M3)")',
     '        cls = "duplicate"\n        keeper = path + "-none"'),
    ("TestStep8.test_S8_10_a_lease_file_added_to_an_existing_folder_does_not_make_it_temporary",
     "            if born < created:", "            if False:"),
    ("TestStep8.test_S8_11_a_remaining_mac_copy_changed_since_its_last_check_blocks",
     '            if manifest_sha(entries) != want:', "            if False:"),
    ("TestStep8.test_S8_12_the_drive_unmounted_blocks",
     '                    blocks.append("remaining copy %s cannot be checked: %s" % (r["path"], e))\n                    continue',
     '                    pass'),
    ("TestStep8.test_S8_13_a_mac_target_is_on_the_drive_trash_hash_equal_before_it_leaves_the_mac",
     "        if got != want:\n            shutil.rmtree(entry)", "        if False:\n            shutil.rmtree(entry)"),
    ("TestStep8.test_S8_05_an_unlisted_file_blocks",
     '        out.append("unlisted file: %s" % k)', "        pass"),
    ("TestStep8.test_S8_14_a_purge_whose_remaining_copy_went_bad_is_skipped",
     "            why = purge_gate(cfg, rows, meta, sudo)", "            why = None"),
    ("TestStep8.test_S8_15_two_concurrent_plans_on_the_two_copies_of_one_dataset_one_succeeds",
     "        if key in retiring_paths:", "        if False:"),
    ("TestStep8.test_S8_16_tier_lowering_without_a_sealed_copy_needs_sudo_and_is_logged",
     "                if not sudo:\n                    raise", "                if False:\n                    raise"),
    ("TestStep8.test_S8_17_reaper_lists_first_and_removes_nothing_listed_under_48h",
     "if remove and cfg.now() - first >= REAPER_SECONDS:", "if remove:"),
    ("TestStep8.test_S8_18_reaper_refuses_a_path_with_a_register_row",
     '                    report["refused"].append((job, "a register row lies at or under it"))\n                    continue',
     "                    pass"),
    ("TestStep8.test_S8_19_reaper_refuses_without_the_root_marker_or_with_the_wrong_uuid",
     "    if not os.path.isfile(os.path.join(root, ROOT_MARKER)):", "    if False:"),
    ("TestStep8.test_S8_20_a_keep_mark_blocks_retire_also_under_sudo",
     '            blocks.append("%s: %s" % (r["dataset_id"], why))', "            pass"),
    ("TestStep8.test_S8_21_a_parent_row_blocks",
     '        blocks.append("a register row at a parent path covers the target: %s (%s)" % (r["path"], r["dataset_id"]))',
     "        pass"),
    ("TestStep8.test_S8_24_restore_gives_back_bytes_equal_to_the_plans_hashes",
     "    if held != meta[\"entries\"]:", "    if False:"),
    ("TestStep8.test_S8_25_a_cache_with_the_min0_mark_may_lose_its_last_copy",
     '    return 0 if min0(rows) and all(r["class"] == "cache" for r in rows) else 1',
     "    return 0"),
    ("TestStep8.test_S8_25b_the_min0_mark_is_refused_when_a_recipe_input_is_not_a_kept_copy",
     "                if not in_rows:", "                if False:"),
    ("TestStep8.test_S8_26_a_purge_above_the_weekly_cap_stops",
     "            if week + meta[\"bytes\"] > cfg.purge_cap:", "            if False:"),
    ("TestStep8.test_S8_27_a_plan_older_than_7_days_is_refused",
     '    if cfg.now() - plan["created"] >= PLAN_DAYS * DAY:\n        raise Refused("plan %s is older',
     '    if False:\n        raise Refused("plan %s is older'),
    ("TestStep8.test_S8_28_personal_data_is_refused_by_retire",
     "    if pii:\n        raise Refused(\"personal data is not retired", "    if False:\n        raise Refused(\"personal data is not retired"),
    ("TestStep8.test_S8_apply_refuses_when_a_listed_fact_changed",
     "        if facts_digest(now_plan) != facts_digest(old_facts):", "        if False:"),
    ("TestStep8.test_S8_irreplaceable_happy_path_needs_a_sealed_remaining_copy",
     "            if not sealed:\n                blocks.append", "            if False:\n                blocks.append"),
    ("TestStep8.test_S8_apply_is_switched_off_in_the_installed_tool",
     "APPLY_ENABLED = False ", "APPLY_ENABLED = True "),
    ("TestStep8.test_S8_only_the_canonical_register_is_read",
     "    if path is not None and os.path.realpath(path) != os.path.realpath(cfg.register):",
     "    if False:"),
    ("TestStep8.test_S8_toolforge_never_counts_even_on_the_keep_register",
     '    if row["location"] == "toolforge":     # scratch space only',
     '    if row["location"] == "toolforge" and row["keep_register"] != "yes":     # scratch space only'),
    ("TestFixRound.test_B1_copy_and_pull_receipts_pass_the_byte_check",
     'TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "copy"), ("hague_pull.py", "run")}',
     'TOOL_VERBS = {("custody.py", "verify")}'),
    ("TestFixRound.test_B2a_a_receipt_from_the_future_is_refused",
     '    if float(rc.get("epoch", 0)) > cfg.now() + FUTURE_SLACK:', "    if False:"),
    ("TestFixRound.test_B2b_a_remote_receipt_counts_only_from_custody_verify",
     '        return (tool, verb) == ("custody.py", "verify")', "        pass"),
    ("TestFixRound.test_B2c_a_remote_receipt_alone_never_frees_the_last_local_copy",
     '        elif loc in LOCAL and good and not [r for r in good if r["location"] in LOCAL]:', "        elif False:"),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",   # the old gate
     '        if loc in LOCAL and good and not [r for r in good if r["location"] in LOCAL] and rechecked:',
     "        if False:"),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",
     '                    and c.get("manifest") == want', "                    and True"),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",
     "                    and -FUTURE_SLACK <= cfg.now() - epoch < RECHECK_SECONDS):",
     "                    and -FUTURE_SLACK <= cfg.now() - epoch):"),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",
     "                    and -FUTURE_SLACK <= cfg.now() - epoch < RECHECK_SECONDS):",
     "                    and cfg.now() - epoch < RECHECK_SECONDS):"),
    ("TestFixRound.test_A10_a_removed_row_carries_the_full_plan_digest",
     '"removed by custody.py apply %s" % rc["plan"]', '"removed by custody.py apply %s" % rc["plan"][:12]'),
    ("TestFixRound.test_A19_a_young_copy_stays_young_when_the_copies_log_is_gone",
     "    if born is not None and cfg.now() - born < FRESH_SECONDS:", "    if False:"),
    ("TestFixRound.test_B4_restore_re_registers_and_re_flags",
     '            if ds_ids and tier(ds_rows) in ("nr", "unknown"):        # M1b, V1-B4',
     "            if False:"),
    ("TestFixRound.test_B4_restore_re_registers_and_re_flags",
     '            if ds_ids:\n                write_receipt(cfg, {"kind": "restored"',
     '            if False:\n                write_receipt(cfg, {"kind": "restored"'),
    ("TestFixRound.test_B5_a_drive_copy_that_cannot_move_keeps_its_flag",
     "        try:\n            rename_flagged(path, payload)",
     "        try:\n            set_flags(path, stat.UF_IMMUTABLE, False)\n            os.rename(path, payload)"),
    ("TestFixRound.test_B6_purge_needs_class_cache_for_the_min0_mark",
     '    return 0 if min0(rows) and all(r["class"] == "cache" for r in rows) else 1',
     "    return 0 if min0(rows) else 1"),
    ("TestFixRound.test_B7_copy_never_creates_folders_through_a_symlink",
     '        raise Refused("%s is or passes through a symlink, or is not a folder; nothing created" % a)',
     "        pass"),
    ("TestFixRound.test_B8_a_touched_entry_json_does_not_shorten_the_undo",
     '            age = cfg.now() - max(applied, float(meta.get("applied") or 0),',
     '            age = cfg.now() - min(applied, float(meta.get("applied") or 0),'),
    ("TestStep8.test_S8_remote_copies_count_only_on_a_receipt_under_7_days",
     "            if age >= REMOTE_FRESH_DAYS:", "            if False:"),
]


def run_mutant(test_id, old, new=None, script=SCRIPT, prefix="custody"):
    """Load script with old replaced by new (or each (old, new) pair of a list) and run one test
    against it. True if the test failed."""
    src = Path(script).read_text()
    for o, n in (old if isinstance(old, list) else [(old, new)]):
        if src.count(o) != 1:
            raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(o)))
        src = src.replace(o, n)
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, os.path.basename(str(script)))
        Path(p).write_text(src)
        mod = load(p, "%s_mutant_%d" % (prefix, abs(hash(test_id))))
        cls_name, meth = test_id.split(".")
        cls = globals()[cls_name]
        mutant_cls = type("Mutant" + cls_name, (cls,), {"M": mod})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    """Each test above fails on the old behaviour: the tool with its guard removed."""

    def test_every_mutant_is_killed_by_its_test(self):
        survived = []
        for entry in MUTANTS:
            test_id = entry[0]
            with self.subTest(test_id):
                if not run_mutant(*entry):
                    survived.append(test_id)
        self.assertEqual(survived, [], "these tests pass against the tool with their guard removed")

    def test_every_step_test_has_a_mutant(self):
        covered = {e[0] for e in MUTANTS}
        exempt = {  # positive controls and fixtures, not guards
            "TestStep5.test_S5_receipt_for_an_unknown_path_waits_for_the_director",
            "TestStep5.test_S5_ingest_refuses_a_changed_irreplaceable_copy",
            "TestStep5.test_S5_copy_hashes_never_copies_flags_and_respects_the_floor",
            "TestStep5.test_S5_verify_refuses_an_in_progress_folder",
            "TestStep5.test_S5_verify_on_the_drive_needs_the_right_uuid",
            "TestStep8.test_S8_duplicate_keeper_inside_target_temporary_or_in_a_worktree_is_refused",
            "TestStep8.test_S8_temporary_needs_the_callers_lease_or_an_expired_one",
            "TestStep8.test_S8_purge_removes_an_old_entry_whose_copies_are_good",
            "TestStep8.test_S8_tier_lowering_with_a_sealed_copy_is_the_directors",
            "TestStep8.test_S8_22_selftest_holds_the_root_checks_and_skips_them_as_a_user",
        }
        missing = []
        for cls in (TestStep5, TestStep8, TestFixRound):
            for name in dir(cls):
                tid = "%s.%s" % (cls.__name__, name)
                if name.startswith("test_") and tid not in covered and tid not in exempt:
                    missing.append(tid)
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
