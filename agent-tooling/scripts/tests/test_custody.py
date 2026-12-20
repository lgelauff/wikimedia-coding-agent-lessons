"""Tests for custody.py (storage policy v5; Annex C steps 5 and 8). Each test names the Annex C
test or incident it covers (S5.x, S8.x) and the naive behaviour it catches.

"Fails on the old behaviour" is shown in two ways. (1) The red run: before custody.py existed,
every test here errors (run with CUSTODY_SCRIPT pointing at an empty file). (2) MutantControls:
for each guard, a copy of the tool with exactly that guard removed is loaded, and the test that
covers the guard must fail against it. A guard whose mutant survives is a finding.

Fixtures live under CUSTODY_TEST_ROOT, by default the user's own temp folder. Not under /tmp: every
folder above the root state must be closed to others, and /tmp is not. A 30 MB APFS disk image is attached once as "the drive", so
the UUID and mount checks run on a real volume. The system-immutable flag needs root, so seals
are made with the user flag (uchg) through the same code (as in test_cold_seal).

Root-only behaviour (privilege drop, apply as root, no root-owned file after a sudo run) is in
`custody.py selftest`. TestSelftest runs its sudo branch with the test user standing in for
root; the real root run is step 4 of the install.

Run: python3 -m unittest agent-tooling.scripts.tests.test_custody
"""
import contextlib
import hashlib
import importlib.util
import io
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
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = Path(os.environ.get("CUSTODY_SCRIPT") or HERE.parent / "custody.py")
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or tempfile.gettempdir())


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


def manifest_of_row(r):
    import re
    m = re.search(r"[0-9a-f]{64}", r.get("sha256_manifest", "").lower())
    return m.group(0) if m else None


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


# The never-cache list as worktree_retire's settings/never-cache.json gives it (AST-02, 05d3c79);
# the installed copy is /usr/local/bin/never-cache.json, root-owned (V4 N5-3).
NEVER_FIXTURE = {
    "folders": ["data", "output*", "out", "results", "figures", "notebooks", "runs", "reports",
                "exports", ".claude", "snapshots"],
    "types": [".parquet", ".csv", ".tsv", ".jsonl", ".json.gz", ".gz", ".zst", ".sqlite", ".db",
              ".npz", ".pkl", ".feather", ".xlsx", ".pdf", ".png"],
    "max_file_bytes": 50000000,
    "types_unless_recorded": [".json", ".txt", ".md", ".html", ".xml", ".log", ".joblib", ".onnx",
                              ".bin", ".wav", ".mp3", ".mp4", ".jpg", ".svg", ".tex"]}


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
        os.makedirs(self.cfg.root_state, mode=0o755, exist_ok=True)   # as storage_root_install
        os.makedirs(os.path.dirname(self.cfg.register))
        self.rows = []
        self.save_rows()

    def mkcfg(self, **kw):
        base = dict(drive=DRIVE, drive_uuid=DRIVE_UUID, seal_flag=stat.UF_IMMUTABLE,
                    writers=lambda p: [], drive_floor=0, mac_floor=0, apply_enabled=True,
                    repo_parents=[os.path.join(self.home, "dev")], session="test-session",
                    tty=lambda prompt: self.typed, trash=os.path.join(self.ddir, ".custody-trash"),
                    denied=[os.path.join(self.home, "Data_pii")],
                    root_uid=os.getuid(),
                    root_state=os.path.join(self.home, "rootstate"))   # the test user stands in for root; tests that
                                            # need "a user, not root" set root_uid = 0
        base.update(kw)
        cfg = self.M.Cfg(self.home, **base)
        cfg.never_cache = os.path.join(self.home, "never-cache.json")   # the test user stands in
        cfg.never_owner = os.getuid()                                    # for root (N5-3)
        if not os.path.exists(cfg.never_cache):
            os.makedirs(self.home, exist_ok=True)
            Path(cfg.never_cache).write_text(json.dumps(NEVER_FIXTURE))
            os.chmod(cfg.never_cache, 0o644)
        return cfg

    def tearDown(self):
        unflag(self.tmp)
        unflag(self.ddir)
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.ddir, ignore_errors=True)

    # -- register helpers
    def row(self, ds, loc, path, cls="derived", evidence=True, **kw):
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
        if evidence and cls not in M.NEEDS_TWO and M.tested_recipe(r["rebuild"]) and manifest_of_row(r):
            self.root_accept("tested", ds, manifest_of_row(r))
        return r

    def sudo_min0(self, ds):
        """Lodewijk's sudo run accepting the min-copies:0 mark, as root records it."""
        self.root_accept("min0", ds)

    def root_accept(self, action, ds, arg=""):
        """A line Lodewijk accepted under sudo, written as root would (D49-3); the test user
        stands in for root."""
        self.cfg.root_uid = os.getuid()
        self.M.write_root_record(self.cfg, "accepted", {"action": action, "dataset": ds, "arg": arg})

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
        self.row("proj/keeper", "mac", keeper)           # a kept copy (D9, V4-A8)
        target = make(os.path.join(self.tmp, "loose", "copy"))
        make(target, {"extra.txt": b"only here\n"})
        self.assertBlocks(self.plan(target, keeper), "file only in the target: extra.txt")

    def test_S8_02_same_size_different_bytes_blocks(self):
        # E2561; naive: compare sizes
        keeper = self.mac("k2", {"a.txt": b"AAAA"})
        self.row("proj/k2", "mac", keeper)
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
        self.assertOK(self.plan(self.scratch_job("new", expires_in=-60)))   # control

    def test_S8_temporary_needs_an_expired_lease_whoever_asks(self):
        # V4-A9; naive: CUSTODY_SESSION naming the lease's owner lifts the block (A12: no
        # environment variable relaxes a check)
        job = self.scratch_job("other", lease_owner="someone-else")
        self.assertBlocks(self.plan(job), "runs until")
        own = self.scratch_job("mine", lease_owner=self.cfg.session)
        self.assertBlocks(self.plan(own), "runs until")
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

        def spy(path, ident=None):
            entries = [e for e, _ in self.M.trash_entries(self.cfg)]
            seen["trash"] = entries
            seen["payload"] = self.M.manifest_of(os.path.join(entries[0], "payload"))[0] if entries else None
            real(path, ident)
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
        self.root_accept("tested", "proj/t16", self.rows[-1]["sha256_manifest"])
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
        self.root_accept("tested", "proj/t16b", self.rows[-1]["sha256_manifest"])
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
        self.sudo_min0("proj/cache0")
        self.assertOK(self.plan(c))
        c1 = self.mac("cache1")
        self.row("proj/cache1", "mac", c1, "cache")
        self.assertBlocks(self.plan(c1), "last copy")

    def test_S8_25b_the_min0_mark_is_refused_when_a_recipe_input_is_not_a_kept_copy(self):
        c = self.mac("cachein")
        self.row("proj/cachein", "mac", c, "cache")
        with self.assertRaises(self.M.Refused) as cm:
            self.M.tier_change(self.cfg, "proj/cachein", "cache", True, ["https://example.org/live"], sudo=True)
        self.assertIn("not a kept copy", str(cm.exception))
        i = self.mac("input")
        self.row("proj/input", "mac", i, "input")
        with self.assertRaises(self.M.Refused) as cm:                   # V4-A5: sudo only
            self.M.tier_change(self.cfg, "proj/cachein", "cache", True, ["proj/input"])
        self.assertIn("sudo", str(cm.exception))
        self.M.tier_change(self.cfg, "proj/cachein", "cache", True, ["proj/input"], sudo=True)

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
        p = self.plan(m)
        self.assertBlocks(p, "last copy")
        self.assertTrue(any("not counted" in n for n in p["notes"]), p["notes"])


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
        # V1-B2, V3b L3, D49-2; naive: a hand-written "sha256sum" or "custody.py verify" receipt
        # dropped into the inbox freshens a hague row
        self.row("proj/b2b", "hague", "/srv/b2b", verified_at="2026-01-01")
        self.shadow()
        os.makedirs(self.cfg.inbox)
        now = time.time()
        rc = {"kind": "verify", "path": "/srv/b2b", "location": "hague", "bytes": 1, "files": 1,
              "manifest_sha256": "c" * 64, "command": "sha256sum -c SUMS", "exit_code": 0,
              "dataset_ids": ["proj/b2b"], "time": TODAY + " 10:00:00", "epoch": now}
        for i, cmd in enumerate(("sha256sum -c SUMS", "custody.py verify /srv/b2b",
                                 "hague_pull.py recheck proj/b2b /srv/b2b")):
            Path(self.cfg.inbox, "hand%d.json" % i).write_text(json.dumps(dict(rc, command=cmd)))
        self.cfg.root_uid = 0                                           # root, as in the field
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), len(refused)), (0, 3))
        self.assertEqual(self.shadow_rows()[0]["verified_at"], "2026-01-01")
        self.root_accept("tested", "x", "")                             # root stand-in on
        self.M.write_root_record(self.cfg, "rechecks", {"location": "hague", "path": "/srv/b2b",
                                                        "manifest": "c" * 64})
        Path(self.cfg.inbox, "recheck.json").write_text(json.dumps(
            dict(rc, command="hague_pull.py recheck proj/b2b /srv/b2b", epoch=time.time())))
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(applied), 1)
        self.assertEqual(self.shadow_rows()[0]["verified_at"], TODAY)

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
        os.unlink(os.path.join(self.cfg.state, "custody-log.jsonl"))     # birth time alone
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
        self.root_accept("tier", "proj/b5", "derived")        # its flag must not raise the tier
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
        self.sudo_min0("proj/b6")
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
        self.cfg.root_uid = os.getuid()               # stands in for root (V4-A3)
        os.makedirs(self.cfg.root_state, mode=0o755, exist_ok=True)
        log = os.path.join(self.cfg.root_state, "rechecks.jsonl")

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


# ============================================================== fix round 2 (V4 of c19b6a1; M3, M9)

class TestFixRound2(Base):
    def shadow(self):
        os.makedirs(os.path.dirname(self.cfg.ingest_target), exist_ok=True)
        shutil.copyfile(self.cfg.register, self.cfg.ingest_target)

    def scratch_root(self):
        root = self.cfg.mac_scratch
        os.makedirs(root, exist_ok=True)
        Path(root, self.M.ROOT_MARKER).write_text("scratch root\n")
        return root

    def reap_twice(self, first=2, second=5):
        rep = None
        for days in (first, second):
            self.cfg.now = lambda d=days: time.time() + d * DAY
            rep = self.M.reaper(self.cfg)
        return rep

    def test_A1_the_reaper_never_works_through_a_symlinked_scratch_root(self):
        # V4-A1; naive: roots compared as unresolved strings, the job removed through the link
        wt = os.path.join(self.home, "dev", "repo", ".claude", "worktrees", "w1", ".claude")
        os.makedirs(wt)
        os.makedirs(self.cfg.data_root, exist_ok=True)
        os.symlink(self.cfg.data_root, os.path.join(wt, "scratch"))
        Path(self.cfg.data_root, self.M.ROOT_MARKER).write_text("planted\n")
        job = os.path.join(self.cfg.data_root, "repo")
        os.makedirs(job)
        Path(job, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time(), "expires": time.time() + 60}))
        make(os.path.join(job, "results"), backdate=False)    # newer than the lease
        rep = self.reap_twice()
        self.assertTrue(os.path.exists(os.path.join(job, "results", "a.txt")))
        self.assertTrue(any("symlink" in why for _, why in rep["refused"]), rep)

    def test_A1_the_reaper_never_removes_flagged_data(self):
        # V4-A1, second layer; naive: clear_and_remove clears uchg and removes
        root = self.scratch_root()
        job = make(os.path.join(root, "flagged"), backdate=False)
        Path(job, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time(), "expires": time.time() + 60}))
        self.seal(os.path.join(job, "sub"))
        rep = self.reap_twice()
        self.assertTrue(os.path.exists(os.path.join(job, "sub", "b.txt")))
        self.assertTrue(os.path.exists(os.path.join(job, "a.txt")))       # the whole job stays
        self.assertTrue(any("protection flag" in why for _, why in rep["refused"]), rep)
        self.assertIn(job, rep["listed"])
        self.assertTrue(self.M.has_flag(os.path.join(job, "sub", "b.txt"), stat.UF_IMMUTABLE))
        self.assertTrue(any(e.get("event") == "reap-refused" for e in self.M.read_log(self.cfg)))

    def test_A1b_the_reaper_never_reaps_a_folder_with_a_lease_planted_later(self):
        # V4-A1b; naive: any expired lease, its 'created' field believed
        root = self.scratch_root()
        job = make(os.path.join(root, "planted"))                  # three days old
        Path(job, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time() - 10 * DAY, "expires": time.time() - 9 * DAY}))
        rep = self.reap_twice(1, 4)
        self.assertTrue(os.path.exists(os.path.join(job, "a.txt")))
        self.assertTrue(any("older than the lease" in why for _, why in rep["refused"]), rep)

    def test_A4_purge_keeps_the_F3_rule(self):
        # V4-A4; naive: purge counts a fresh remote receipt where the gate asked for a recheck
        m = self.mac("a4")
        self.row("proj/a4", "mac", m)
        want = self.rows[0]["sha256_manifest"]
        later = time.strftime("%Y-%m-%d", time.localtime(time.time() + 8 * DAY))
        self.row("proj/a4", "hague", "/srv/a4", sha256_manifest=want, verified_at=later)
        self.cfg.root_uid = os.getuid()
        os.makedirs(self.cfg.root_state, mode=0o755, exist_ok=True)
        self.M.append_line(os.path.join(self.cfg.root_state, "rechecks.jsonl"),
                           {"location": "hague", "path": "/srv/a4", "manifest": want,
                            "epoch": time.time(), "time": "t"})
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        self.M.apply(self.cfg, digest)
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertTrue(any("recheck" in why for _, why in rep["skipped"]), rep["skipped"])

    def test_A6_a_trash_entry_is_never_a_keeper(self):
        # V4-A6; naive: any folder with the same bytes is a keeper (M2: an entry never counts)
        m = self.mac("a6")
        self.row("proj/a6", "mac", m)
        self.row("proj/a6", "drive", self.drv("a6"))
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        entry = self.M.apply(self.cfg, digest)
        loose = make(os.path.join(self.tmp, "loose", "a6"))
        with self.assertRaises(self.M.Refused) as cm:
            self.plan(loose, os.path.join(entry, "payload"))
        self.assertIn("trash entry", str(cm.exception))

    def test_A7_a_backdated_copy_is_young_until_24_h_after_its_first_hash(self):
        # V4-A7; naive: youth from the birth time, which follows a backdated mtime
        m = self.mac("a7")
        self.row("proj/a7", "mac", m)
        d = os.path.join(self.ddir, "datasets", "proj", "a7")
        shutil.copytree(m, d)                                   # cp -R, then backdated
        old = time.time() - 3 * DAY
        for dd, dirs, fs in os.walk(d, topdown=False):
            for n in fs + dirs:
                os.utime(os.path.join(dd, n), (old, old))
        os.utime(d, (old, old))
        self.M.verify(self.cfg, d)
        self.row("proj/a7", "drive", d)
        p = self.plan(m)
        self.assertBlocks(p, "last copy")
        self.assertTrue(any("first hashed by a custody tool" in n for n in p["notes"]), p["notes"])
        self.cfg.now = lambda: time.time() + 2 * DAY
        self.assertOK(self.plan(m))

    def test_A8_a_keeper_must_be_a_kept_copy(self):
        # V4-A8; naive: any unregistered folder with the same bytes (D9: "a kept copy")
        keeper = make(os.path.join(self.tmp, "downloads", "a8"))
        target = make(os.path.join(self.tmp, "loose", "a8"))
        with self.assertRaises(self.M.Refused) as cm:
            self.plan(target, keeper)
        self.assertIn("not a kept copy", str(cm.exception))
        kept = self.mac("a8")
        self.row("proj/a8", "mac", kept)
        self.assertOK(self.plan(target, kept))

    def test_R18_a_parent_swapped_for_a_symlink_after_the_gate_removes_nothing(self):
        # V4-R18; naive: rmtree by name after the trash copy, through whatever the path is now
        m = self.mac("r18")
        self.row("proj/r18", "mac", m)
        self.row("proj/r18", "drive", self.drv("r18"))
        decoy = make(os.path.join(self.tmp, "decoy", "r18"))
        parent = os.path.dirname(m)
        real_copy = self.M.copy_tree_hashing

        def swap(src, dest):
            real_copy(src, dest)
            os.rename(parent, parent + "-moved")
            os.symlink(os.path.dirname(decoy), parent)
        self.M.copy_tree_hashing = swap
        self.addCleanup(setattr, self.M, "copy_tree_hashing", real_copy)
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        with self.assertRaises(self.M.Refused):
            self.M.apply(self.cfg, digest)
        self.assertTrue(os.path.exists(os.path.join(decoy, "a.txt")))
        self.assertTrue(os.path.exists(os.path.join(parent + "-moved", "r18", "a.txt")))
        self.assertEqual(self.M.trash_entries(self.cfg), [])

    def test_scrub_rehashes_sealed_first_and_its_receipts_are_ingested(self):
        # M9, D27; naive: rows in register order, or a receipt ingest refuses
        m = self.mac("sc1")
        self.row("proj/sc1", "mac", m)
        d = self.drv("sc1")
        self.row("proj/sc1", "drive", d)
        self.seal(d)
        self.shadow()
        self.cfg.scrub_budget = self.M.bytes_now(d)           # room for one copy a run
        rep = self.M.scrub(self.cfg)
        self.assertEqual((rep["ok"], rep["later"]), ([d], [m]))
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), refused), (1, []))
        self.assertEqual(self.M.scrub(self.cfg)["ok"], [m])   # d is not due again for 30 days

    def test_scrub_lists_rewritten_apart_from_damaged(self):
        # M1b; naive: every mismatch reported as damage
        a = self.mac("sc2")
        self.row("proj/sc2", "mac", a, verified_at="2026-01-01")
        with open(os.path.join(a, "a.txt"), "ab") as f:         # rewritten after its check
            f.write(b"!")
        b = self.mac("sc3")
        self.row("proj/sc3", "mac", b)
        q = os.path.join(b, "a.txt")
        with open(q, "ab") as f:                               # changed, mtime unchanged
            f.write(b"!")
        old = time.time() - 3 * DAY
        os.utime(q, (old, old))
        rep = self.M.scrub(self.cfg)
        self.assertEqual([p for p, _ in rep["rewritten"]], [a])
        self.assertEqual([p for p, _ in rep["damaged"]], [b])
        self.assertEqual(rep["ok"], [])

    # ---- 12-08 decisions on V4 Q1 (A5) and Q2 (A2, A3, R22)

    def test_A5_register_free_text_never_lowers_protection(self):
        # V4-A5; naive: class, rebuild "tested ..." and a min-copies:0 note, typed into the row,
        # make the last copy of an unknown-tier dataset retirable
        c = self.mac("a5")
        self.row("proj/a5", "mac", c, "cache", evidence=False,
                 note="min-copies:0 set by XDR-00 2026-12-07")
        self.assertBlocks(self.plan(c), "per-dataset list")           # read at its strictest (D50)
        self.M.log(self.cfg, "recipe-test", dataset="proj/a5",           # a log line lowers nothing
                   manifest=self.rows[0]["sha256_manifest"], ok=True)
        self.M.log(self.cfg, "tier", dataset_id="proj/a5", min0=True, sudo=True)
        self.assertBlocks(self.plan(c), "per-dataset list")
        self.root_accept("tested", "proj/a5", self.rows[0]["sha256_manifest"])
        self.assertBlocks(self.plan(c), "last copy")                  # min0 needs the sudo run
        self.sudo_min0("proj/a5")
        self.assertOK(self.plan(c))

    def test_A5_a_typed_keep_lifted_lifts_nothing(self):
        # V4-A5 (D42); naive: the KEEP-LIFTED text alone lifts the mark
        m = self.mac("a5k")
        self.row("proj/a5k", "mac", m, note="KEEP-LIFTED 2026-12-01 by Lodewijk")
        self.row("proj/a5k", "drive", self.drv("a5k"))
        self.assertBlocks(self.plan(m), "keep-lift")
        self.root_accept("keep-lift", "proj/a5k", m + "|2026-11-30")      # another date: no
        self.assertBlocks(self.plan(m), "keep-lift")
        self.root_accept("keep-lift", "proj/a5k", m + "|2026-12-01")
        self.assertOK(self.plan(m))

    def test_A3_an_agent_written_recheck_line_lifts_nothing(self):
        # V4-A3; naive: one appended line in a user-writable rechecks.jsonl lifts the block
        m = self.mac("a3")
        self.row("proj/a3", "mac", m)
        want = self.rows[0]["sha256_manifest"]
        self.row("proj/a3", "hague", "/srv/a3", sha256_manifest=want)
        line = {"location": "hague", "path": "/srv/a3", "manifest": want, "epoch": time.time(), "time": "t"}
        self.cfg.root_uid = 0                                           # root, as in the field
        self.M.append_line(os.path.join(self.cfg.state, "rechecks.jsonl"), line)
        os.makedirs(self.cfg.root_state, mode=0o755, exist_ok=True)
        self.M.append_line(os.path.join(self.cfg.root_state, "rechecks.jsonl"), line)   # user-owned
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        self.cfg.root_uid = os.getuid()                                 # control: as if root wrote it
        self.assertOK(self.plan(m))

    def test_A2_purge_re_derives_what_a_forged_entry_json_hides(self):
        # V4-A2; naive: purge trusts entry.json's targets and bytes
        m, d = self.mac("a2"), self.drv("a2")
        self.row("proj/a2", "mac", m)
        self.row("proj/a2", "drive", d)
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        entry = self.M.apply(self.cfg, digest)
        with open(os.path.join(d, "a.txt"), "ab") as f:                 # the other copy goes bad
            f.write(b"!")
        ej = os.path.join(entry, "entry.json")
        meta = json.loads(Path(ej).read_text())
        meta.update(targets=[], bytes=0, lifted=True, origin="/nowhere")
        Path(ej).write_text(json.dumps(meta))
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])
        self.assertEqual(self.M.purge(self.cfg, sudo=True)["purged"], [])
        self.assertTrue(os.path.exists(entry))

    def test_A2_sudo_lifts_the_minimum_only_for_named_entries(self):
        # V4-A2; naive: sudo purge lifts every entry whose entry.json says "lifted": true
        m, d = self.mac("a2s"), self.drv("a2s")
        self.row("proj/a2s", "mac", m)
        self.row("proj/a2s", "drive", d)
        digest, plan = self.M.retire(self.cfg, m)
        entry = self.M.apply(self.cfg, digest)
        self.rows[1]["status"] = "removed"                              # below the minimum now
        self.save_rows()
        ej = os.path.join(entry, "entry.json")
        Path(ej).write_text(json.dumps(dict(json.loads(Path(ej).read_text()), lifted=True, bytes=0)))
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.assertEqual(self.M.purge(self.cfg, sudo=True)["purged"], [])
        self.cfg.purge_cap = 1                                          # bytes from the payload
        rep = self.M.purge(self.cfg, sudo=True, lift_entries=[entry])
        self.assertEqual((rep["purged"], bool(rep["stopped"])), ([], True))
        self.cfg.purge_cap = 200 * self.M.GIB
        self.assertEqual(self.M.purge(self.cfg, sudo=True, lift_entries=[entry])["purged"], [entry])

    def test_R22_a_folder_planted_in_the_trash_is_never_purged(self):
        # V4-R22; naive: an entry.json and an 'apply' line in the custody log make any folder
        # under the trash purgeable
        planted = os.path.join(self.cfg.trash, "2026-12-01", "abcdef012345-planted")
        make(os.path.join(planted, "payload"))
        Path(planted, "entry.json").write_text(json.dumps(
            {"plan": "x" * 64, "applied": time.time(), "origin": "/nowhere", "location": "mac",
             "class": "registered", "manifest": "", "entries": {}, "is_file": False, "bytes": 1,
             "targets": [], "remaining": [], "keeper": None, "lifted": False}))
        self.M.log(self.cfg, "apply", trash=planted)
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertTrue(os.path.exists(os.path.join(planted, "payload", "a.txt")))

    # ---- 12-08, AAA-00 step 2: every block names its way out

    def test_named_sudo_purge_clears_an_entry_the_tool_cannot_place(self):
        # V3b section 3; naive (round 2, step 2): a named, typed purge removed whatever the entry
        # held, without showing its bytes or checking them against the register
        day = os.path.join(self.cfg.trash, "2026-12-07")
        wikidrop = make(os.path.join(day, "wikidrop"), {"pageviews.tsv": b"titles\n", "SUMS": b"s\n"})
        laptop = make(os.path.join(day, "laptop-awesome-chatterjee"), {"t115/store.bin": b"t\n"})
        holds = make(os.path.join(day, "holds-a-live-row"))           # a live row's only copy
        self.row("proj/inside", "drive", holds)
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg, sudo=True)                       # not named: all stay
        self.assertEqual(rep["purged"], [])
        self.assertTrue(any("sudo custody.py purge" in why for _, why in rep["skipped"]), rep)
        self.typed = "wrong"
        self.assertEqual(self.M.purge(self.cfg, sudo=True, lift_entries=[wikidrop])["purged"], [])
        prompts = []
        self.cfg.tty = lambda q: (prompts.append(q), os.path.basename(q.splitlines()[0]))[1]
        rep = self.M.purge(self.cfg, sudo=True, lift_entries=[wikidrop, laptop, holds])
        self.assertEqual(sorted(rep["purged"]), sorted([wikidrop, laptop]))
        self.assertTrue(os.path.exists(os.path.join(holds, "a.txt")))  # never, named or not
        self.assertTrue(all("manifest" in q and "register rows" in q for q in prompts), prompts)

    def test_lease_extend_keeps_an_extended_job_temporary(self):
        # naive (before): extending meant rewriting the lease, which makes the job look planted
        root = self.scratch_root()
        job = make(os.path.join(root, "long"), backdate=False)
        Path(job, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time(), "expires": time.time() + DAY}))
        self.M.lease_extend(self.cfg, job, 2)
        self.cfg.now = lambda: time.time() + 2 * DAY
        self.assertBlocks(self.plan(job), "runs until")
        self.cfg.now = lambda: time.time() + 4 * DAY
        self.assertOK(self.plan(job))
        old = make(os.path.join(root, "rewritten"))                   # files older than its lease
        Path(old, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time(), "expires": time.time()}))
        self.assertBlocks(self.plan(old), "custody.py lease-extend")
        with self.assertRaises(self.M.Refused):                       # V3b: nothing extended
            self.M.lease_extend(self.cfg, old, 2)

    def test_accept_list_takes_per_dataset_lines_in_one_sudo_run(self):
        # D49-3, D49-5 (12-08); naive (c6c764e): 'tested' and min0 came from the agent-writable
        # log, and unknown data's last copy had no per-dataset way out at all
        m = self.mac("imp")
        self.row("proj/imp", "mac", m, evidence=False)
        self.row("proj/imp", "mac", self.mac("imp-second"), evidence=False)
        self.assertBlocks(self.plan(m), "no counting copy off the Mac")
        lst = os.path.join(self.tmp, "tested.tsv")
        Path(lst).write_text(self.M.accept_candidates(self.cfg))
        self.assertIn("tested\tproj/imp\t", Path(lst).read_text())
        sha = hashlib.sha256(Path(lst).read_bytes()).hexdigest()
        self.cfg.root_uid = os.getuid()
        self.typed = sha[:12]                                           # only sudo is missing
        with self.assertRaises(self.M.Refused):
            self.M.accept_list(self.cfg, lst, sudo=False)
        self.assertEqual(self.M.root_records(self.cfg, "accepted"), [])
        self.typed = "0" * 12
        with self.assertRaises(self.M.Refused):
            self.M.accept_list(self.cfg, lst, sudo=True)
        real = self.rows[0]["sha256_manifest"]
        for bad_line in ("tested\tproj/imp\t" + "e" * 64, "tested\tproj/*\t" + real,
                         "delete-last\tproj/imp\t"):
            bad = os.path.join(self.tmp, "bad.tsv")
            Path(bad).write_text(bad_line + "\n")
            self.typed = hashlib.sha256(Path(bad).read_bytes()).hexdigest()[:12]
            if bad_line.startswith("delete-last"):
                self.M.accept_list(self.cfg, bad, sudo=True)            # unknown tier: allowed
                continue
            with self.assertRaises(self.M.Refused):
                self.M.accept_list(self.cfg, bad, sudo=True)
        self.assertEqual([e["action"] for e in self.M.root_records(self.cfg, "accepted")], ["delete-last"])
        self.typed = sha[:12]
        self.M.accept_list(self.cfg, lst, sudo=True)
        self.assertOK(self.plan(m))
        self.assertEqual(self.M.accept_candidates(self.cfg), "")        # nothing left to accept

    # ---- V3b, released by AAA-00 (12-08)

    def test_R1a_a_stale_remote_receipt_is_not_counted_and_blocks_only_via_the_minimum(self):
        # V3b R1(a); naive: a stale hague row blocks every retire of the dataset's other copies
        m = self.mac("r1a")
        self.row("proj/r1a", "mac", m)
        self.row("proj/r1a", "drive", self.drv("r1a"))
        self.row("proj/r1a", "hague", "/srv/r1a", sha256_manifest=self.rows[0]["sha256_manifest"],
                 verified_at="2026-01-01")
        p = self.plan(m)
        self.assertOK(p)
        self.assertTrue(any("not counted" in n for n in p["notes"]), p["notes"])

    def test_R6_retire_never_clears_a_flag_on_a_scratch_job(self):
        # V3b R6; naive: gate_temporary has no flag check, apply clears uchg and removes
        root = self.scratch_root()
        job = make(os.path.join(root, "flagged-job"), backdate=False)
        Path(job, self.M.LEASE_FILE).write_text(json.dumps(
            {"owner": "x", "created": time.time(), "expires": time.time() - 1}))
        self.seal(os.path.join(job, "sub"))
        self.assertBlocks(self.plan(job), "protection flag")

    def test_R7_keep_release_removes_exactly_one_KEEP_file(self):
        # V3b R7; naive (before): no command; once the hook blocks, a KEEP lease is a dead end
        m = self.mac("r7")
        self.row("proj/r7", "mac", m)
        self.row("proj/r7", "drive", self.drv("r7"))
        Path(m, "KEEP").write_text("set by XDR-00 2026-12-08\n")
        self.assertBlocks(self.plan(m), "KEEP lease")
        with self.assertRaises(self.M.Refused) as cm:
            self.M.keep_release(self.cfg, os.path.join(m, "a.txt"))
        self.assertIn("only a file named", str(cm.exception))
        os.symlink(os.path.join(m, "a.txt"), os.path.join(m, "sub", "KEEP"))
        with self.assertRaises(self.M.Refused):
            self.M.keep_release(self.cfg, os.path.join(m, "sub", "KEEP"))
        os.unlink(os.path.join(m, "sub", "KEEP"))
        self.M.keep_release(self.cfg, os.path.join(m, "KEEP"))
        self.assertTrue(os.path.exists(os.path.join(m, "a.txt")))
        self.assertNotIn("KEEP", os.listdir(m))

    def test_R9_purge_does_not_need_an_apply_line_in_the_log(self):
        # V3b R9; naive: an entry with no 'apply' in the agent-writable log is never purged
        # (D45 pull-first entries); and the cap message names no way out
        m, d = self.mac("r9"), self.drv("r9")
        self.row("proj/r9", "mac", m)
        self.row("proj/r9", "drive", d)
        digest, plan = self.M.retire(self.cfg, m)
        entry = self.M.apply(self.cfg, digest)
        lp = os.path.join(self.cfg.state, "custody-log.jsonl")
        lines = [l for l in Path(lp).read_text().splitlines() if '"event": "apply"' not in l]
        Path(lp).write_text("".join(l + "\n" for l in lines))
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.cfg.purge_cap = 1
        self.assertIn("by itself", self.M.purge(self.cfg)["stopped"])
        self.cfg.purge_cap = 200 * self.M.GIB
        self.assertEqual(self.M.purge(self.cfg)["purged"], [entry])

    # ---- round 3: D50 (2026-12-08), D49

    def accept(self, ds, action):
        """A per-dataset line Lodewijk accepted under sudo, as root records it (D49-5)."""
        self.cfg.root_uid = os.getuid()
        os.makedirs(self.cfg.root_state, mode=0o755, exist_ok=True)
        self.M.append_line(os.path.join(self.cfg.root_state, "accepted.jsonl"),
                           {"dataset": ds, "action": action})

    def test_D50_unknown_tier_needs_one_copy_off_the_mac_and_no_seal(self):
        # D50; naive (c6c764e): unknown counted as irreplaceable: two locations and a seal
        m = self.mac("d50")
        self.row("proj/d50", "mac", m, evidence=False)
        d = self.drv("d50")
        self.row("proj/d50", "drive", d, evidence=False)
        self.assertOK(self.plan(m))                                     # one copy off the Mac
        m2 = self.mac("d50b", {"b.txt": b"b\n"})                      # own bytes: purge checks
        self.row("proj/d50b", "mac", m2, evidence=False)                # every dataset that holds them
        self.row("proj/d50b", "mac", self.mac("d50b-twin", {"b.txt": b"b\n"}), evidence=False)
        self.assertBlocks(self.plan(m2), "no counting copy off the Mac")   # Mac copies don't count
        last = self.mac("d50c", {"c.txt": b"c\n"})
        self.row("proj/d50c", "mac", last, evidence=False)
        self.assertBlocks(self.plan(last, lift=("minimum",), sudo=True), "per-dataset list")
        other = self.mac("d50d", {"d.txt": b"d\n"})                    # another unknown last copy
        self.row("proj/d50d", "mac", other, evidence=False)
        self.accept("proj/d50c", "delete-last")
        self.assertOK(self.plan(last))
        self.assertBlocks(self.plan(other), "per-dataset list")          # the list names d50c only
        tf = self.mac("d50t", {"t.txt": b"t\n"})                       # step 8: Toolforge only
        self.row("proj/d50t", "mac", tf, evidence=False)
        self.row("proj/d50t", "toolforge", "/data/project/x/d50t", evidence=False,
                 sha256_manifest=self.rows[-1]["sha256_manifest"])
        self.assertBlocks(self.plan(tf), "per-dataset list")
        do = self.drv("d50o", {"o.txt": b"o\n"})                        # last copy off the Mac
        self.row("proj/d50o", "drive", do, evidence=False)
        self.row("proj/d50o", "mac", self.mac("d50o", {"o.txt": b"o\n"}), evidence=False)
        self.assertBlocks(self.plan(do), "no counting copy off the Mac")
        digest, plan = self.M.retire(self.cfg, m)                      # purge: no seal asked
        entry = self.M.apply(self.cfg, digest)
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [entry])

    def test_D50_seals_and_two_locations_only_for_irreplaceable_and_paper_output(self):
        # D50(b); control that the strict rule still holds where it belongs
        m = self.mac("po")
        self.row("proj/po", "mac", m, "paper-output")
        self.row("proj/po", "drive", self.drv("po"), "paper-output")
        self.assertBlocks(self.plan(m), "no sealed copy remains")
        self.assertBlocks(self.plan(m), "minimum 2")

    def test_D49_a_hand_lowered_class_on_flagged_copies_lowers_nothing(self):
        # D49-3 under D50: once unknown is lighter than irreplaceable, typing 'derived' over
        # 'irreplaceable' would halve the protection; the copies' own flags keep it 'nr'
        m = self.mac("hl")
        self.row("proj/hl", "mac", m, "derived", evidence=False)
        d = self.drv("hl")
        self.row("proj/hl", "drive", d, "derived", evidence=False)
        self.seal(m)                                                    # verified as irreplaceable
        self.seal(d)
        self.assertBlocks(self.plan(m), "minimum 2")
        self.root_accept("tier", "proj/hl", "derived")                  # Lodewijk's sudo tier run
        self.assertOK(self.plan(m))

    def test_D49_one_sudo_apply_also_authorises_the_purge(self):
        # D49-4 (V3b R4); naive (c6c764e): a below-minimum delete needs a second sudo sitting,
        # 'sudo custody.py purge ENTRY', 7 days after the sudo apply
        m = self.mac("one")
        self.row("proj/one", "mac", m)                                  # its only copy
        digest, plan = self.M.retire(self.cfg, m)
        self.assertBlocks(plan, "only Lodewijk's sudo run lifts it")
        self.cfg.root_uid = os.getuid()                                 # the sudo run, as root
        self.typed = "proj/one"
        entry = self.M.apply(self.cfg, digest, sudo=True)
        self.cfg.now = lambda: time.time() + 8 * DAY
        with open(os.path.join(entry, "payload", "a.txt"), "ab") as f:  # other bytes: no lift
            f.write(b"!")
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])
        with open(os.path.join(entry, "payload", "a.txt"), "wb") as f:
            f.write(b"alpha\n")
        self.assertEqual(self.M.purge(self.cfg)["purged"], [entry])     # no second sudo

    def test_tier_snapshot_keeps_a_retyped_row_at_its_highest_tier(self):
        # D52 (POLICY-v5 M3 item 9, step 8); Lodewijk 12-08, "Add the snapshot (b)"; naive (before): a row retyped from
        # irreplaceable to derived on never-verified, unflagged data read as unknown (D50 floor)
        m = self.mac("snap")
        self.row("proj/snap", "mac", m, "irreplaceable")
        self.row("proj/snap", "drive", self.drv("snap"), "irreplaceable")
        self.assertEqual(self.M.snapshot_tiers(self.cfg), 1)           # a sudo run (root stand-in)
        self.assertEqual(self.M.snapshot_tiers(self.cfg), 0)           # only raises, once
        for r in self.rows:
            r["class"] = "derived"                                      # typed into the register
        self.save_rows()
        self.assertBlocks(self.plan(m), "minimum 2")                    # still irreplaceable
        self.root_accept("tier", "proj/snap", "derived")                # only a sudo tier line
        self.assertOK(self.plan(m))
        for r in self.rows:                                             # D52: raised in the register:
            r["class"] = "paper-output"                                 # the higher tier at once
        self.save_rows()
        self.assertBlocks(self.plan(m), "minimum 2")

    def test_tier_snapshot_is_never_written_outside_a_sudo_run(self):
        # naive: any run (or session) could write or reset the snapshot
        m = self.mac("snap2")
        self.row("proj/snap2", "mac", m, "irreplaceable")
        self.cfg.root_uid = 0                                           # a user, not root
        with self.assertRaises(self.M.Refused):
            self.M.snapshot_tiers(self.cfg)
        self.M.retire(self.cfg, m)
        self.assertFalse(os.path.exists(os.path.join(self.cfg.root_state, "tiers.jsonl")))

    def test_R2_a_lease_saying_created_0_makes_no_old_folder_temporary(self):
        # V4 re-check R2 (12-08); naive (c19b6a1): age judged on the lease JSON's 'created'
        root = self.scratch_root()
        job = make(os.path.join(root, "old-data"))                     # three days old
        Path(job, self.M.LEASE_FILE).write_text(json.dumps({"owner": "x", "created": 0, "expires": 1}))
        self.assertBlocks(self.plan(job), "older than the lease")
        rep = self.reap_twice(1, 4)
        self.assertTrue(os.path.exists(os.path.join(job, "a.txt")))
        self.assertTrue(any("older than the lease" in why for _, why in rep["refused"]), rep)

    def test_snapshot_command_is_a_sudo_run_only(self):
        # D52 install seed; naive (before): no command wrote the snapshot on its own
        import contextlib, io
        err = io.StringIO()
        self.addCleanup(setattr, self.M, "caller", self.M.caller)      # the test home, never the real one
        self.M.caller = lambda: (os.getuid(), os.getgid(), self.home, False)
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = self.M.main(["snapshot"])
        self.assertEqual(rc, 2)
        self.assertIn("sudo custody.py snapshot", err.getvalue())

    # ---- round 4: V4 re-check part 2 (P1-P3)

    def test_P1_purge_never_takes_the_location_from_entry_json(self):
        # V4 P1; naive (a675dea): "location": "hague" in entry.json skipped F3 in purge
        m = self.mac("p1")
        self.row("proj/p1", "mac", m)
        want = self.rows[0]["sha256_manifest"]
        later = time.strftime("%Y-%m-%d", time.localtime(time.time() + 8 * DAY))
        self.row("proj/p1", "hague", "/srv/p1", sha256_manifest=want, verified_at=later)
        self.M.write_root_record(self.cfg, "rechecks", {"location": "hague", "path": "/srv/p1",
                                                        "manifest": want})
        digest, plan = self.M.retire(self.cfg, m)
        self.assertOK(plan)
        entry = self.M.apply(self.cfg, digest)
        ej = os.path.join(entry, "entry.json")
        Path(ej).write_text(json.dumps(dict(json.loads(Path(ej).read_text()), location="hague")))
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertTrue(any("recheck" in why for _, why in rep["skipped"]), rep["skipped"])

    def test_P2_a_moved_or_missing_root_state_fails_closed(self):
        # V4 P2; naive (a675dea): with root/ moved aside the snapshot read as empty: fail open
        m = self.mac("p2")
        self.row("proj/p2", "mac", m, "irreplaceable")
        self.row("proj/p2", "drive", self.drv("p2"), "irreplaceable")
        self.M.snapshot_tiers(self.cfg)
        for r in self.rows:
            r["class"] = "derived"
        self.save_rows()
        self.assertBlocks(self.plan(m), "minimum 2")
        os.rename(self.cfg.root_state, self.cfg.root_state + ".aside")
        os.mkdir(self.cfg.root_state)                                  # the agent's own folder:
        self.cfg.root_uid = 0                                           # not root's
        self.assertBlocks(self.plan(m), "fail closed")
        self.assertBlocks(self.plan(m), "minimum 2")
        os.rmdir(self.cfg.root_state)                                   # missing altogether
        self.assertBlocks(self.plan(m), "fail closed")

    def test_P3_a_root_write_never_follows_a_planted_symlink(self):
        # V4 P3; naive (a675dea): append and chmod 644 through a planted tiers.jsonl symlink
        victim = os.path.join(self.tmp, "victim")
        Path(victim).write_text("secret\n")
        os.chmod(victim, 0o600)
        os.symlink(victim, os.path.join(self.cfg.root_state, "tiers.jsonl"))
        m = self.mac("p3")
        self.row("proj/p3", "mac", m, "irreplaceable")
        with self.assertRaises(self.M.Refused):
            self.M.snapshot_tiers(self.cfg)
        self.assertEqual((Path(victim).read_text(), stat.S_IMODE(os.stat(victim).st_mode)),
                         ("secret\n", 0o600))
        elsewhere = os.path.join(self.tmp, "elsewhere")                 # the folder itself a link
        os.mkdir(elsewhere, 0o755)
        os.rename(self.cfg.root_state, self.cfg.root_state + ".aside")
        os.symlink(elsewhere, self.cfg.root_state)
        with self.assertRaises(self.M.Refused):
            self.M.write_root_record(self.cfg, "accepted", {"action": "min0", "dataset": "x", "arg": ""})
        self.assertEqual(os.listdir(elsewhere), [])

    @unittest.skipUnless(sys.platform == "darwin", "the installed path is the Mac's")
    def test_P2_the_root_state_path_sits_in_a_root_owned_chain_on_this_mac(self):
        # AAA-00 12-08: /usr/local/var belongs to another account and is group-writable, so a
        # root state there would fail closed for ever. Reads only (lstat), changes nothing.
        parent = os.path.dirname(self.M.ROOT_STATE)
        q = ""
        for part in parent.split(os.sep)[1:]:
            q += os.sep + part
            st = os.lstat(q)
            self.assertTrue(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
                            "%s is not a root-owned folder closed to group and others" % q)
        self.assertEqual(os.lstat("/").st_uid, 0)

    def recipe(self, name, body):
        p = os.path.join(self.tmp, "recipes", name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        Path(p).write_text("#!/bin/sh\nset -e\n" + body)
        os.chmod(p, 0o755)
        return p

    def test_recipe_test_writes_a_tested_receipt_only_on_a_match(self):
        # M3 ("tested recipe is a tool receipt"); naive: any recipe that exits 0 counts
        self.scratch_root()
        m = self.mac("rt")
        self.row("proj/rt", "mac", m, rebuild="make.sh, not tested")
        self.shadow()
        bad = self.recipe("bad.sh", 'printf "other\\n" > "$1/a.txt"\n')
        with self.assertRaises(self.M.Refused):
            self.M.recipe_test(self.cfg, "proj/rt", bad)
        self.assertFalse(os.path.isdir(self.cfg.inbox) and any(
            "recipe-test" in n for n in os.listdir(self.cfg.inbox)))
        good = self.recipe("good.sh", 'printf "alpha\\n" > "$1/a.txt"\nmkdir -p "$1/sub"\n'
                                      'printf "beta\\n" > "$1/sub/b.txt"\n')
        self.M.recipe_test(self.cfg, "proj/rt", good)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), refused), (1, []))
        rows = self.M.read_tsv(self.cfg.ingest_target)
        self.assertEqual(self.M.tier(rows, self.cfg), "unknown")        # a user run is not evidence
        man = self.rows[0]["sha256_manifest"]
        self.assertIn("tested\tproj/rt\t" + man, self.M.accept_candidates(self.cfg))
        self.root_accept("tested", "proj/rt", man)
        self.assertEqual(self.M.tier(rows, self.cfg), "1c")


# ============================================================== round 5: D54 caches, D55 offload

class TestRound5(Base):
    """D54 (a cache goes to the 7-day trash; purge recognises it by its bytes, AAA-00 option (a))
    and D55 (Mac trash staging, trash-offload). Naive for all: ce7d771 has no trash-cache, no
    staging, no offload, and purge holds every entry with no register row as UNPLACED."""

    def wt(self, name="wt1"):
        return os.path.join(self.home, "dev", "repo", ".claude", "worktrees", name)

    def venv(self, wt, extra=None, backdate=True):
        """A worktree .venv with one package whose RECORD lists every file with its sha256,
        EXTRA included (paths relative to site-packages: a record forged at creation), and the
        python symlinks venv makes itself."""
        import base64
        sp = ".venv/lib/python3.12/site-packages/"
        extra = extra or {}
        files = {sp + "pkg/__init__.py": b"x = 1\n" + wt.encode(),
                 sp + "pkg-1.0.dist-info/METADATA": b"Name: pkg\n"}
        files.update({sp + k: v for k, v in extra.items()})
        h = lambda b: base64.urlsafe_b64encode(hashlib.sha256(b).digest()).rstrip(b"=").decode()
        lines = ["%s,sha256=%s,%d" % (k[len(sp):], h(v), len(v)) for k, v in files.items()]
        files[sp + "pkg-1.0.dist-info/RECORD"] = "".join(
            l + "\n" for l in lines + ["pkg-1.0.dist-info/RECORD,,"]).encode()
        files[".venv/pyvenv.cfg"] = b"home = /usr/bin\n"
        make(wt, files, backdate=backdate)
        os.makedirs(os.path.join(wt, ".venv", "bin"), exist_ok=True)
        os.symlink("/usr/bin/python3", os.path.join(wt, ".venv", "bin", "python3"))
        os.symlink("python3", os.path.join(wt, ".venv", "bin", "python"))
        os.symlink("lib", os.path.join(wt, ".venv", "lib64"))
        return os.path.join(wt, ".venv")

    def node_modules(self, wt):
        """A worktree node_modules as npm installs it: the project's package.json tracked by
        git, the package at the version the lock gives."""
        make(wt, {"package.json": b'{"name": "proj"}\n',
                  "node_modules/.package-lock.json": json.dumps(
                      {"packages": {"node_modules/left": {"version": "1.0.0"}}}).encode(),
                  "node_modules/left/package.json": b'{"name": "left", "version": "1.0.0"}',
                  "node_modules/left/index.js": b"module.exports = 1\n"})
        subprocess.run(["/usr/bin/git", "-C", wt, "init", "-q"], check=True)
        subprocess.run(["/usr/bin/git", "-C", wt, "add", "package.json"], check=True)
        return os.path.join(wt, "node_modules")

    def drive_away(self):
        self.cfg.drive_uuid = "00000000-0000-0000-0000-000000000000"

    def drive_back(self):
        self.cfg.drive_uuid = DRIVE_UUID

    def test_trash_cache_always_goes_to_staging_and_restores_from_either_place(self):
        # D54 (b), D55, AAA-00 12-08 (staging only); naive: no command; worktree_retire could
        # only delete a cache outright
        v = self.venv(self.wt())
        want = {rel: self.M.sha256_file(f) for rel, f in self.M.cache_walk(v)[0]}
        r = self.M.trash_cache(self.cfg, v, self.wt(), by="XDR-00")   # drive mounted: still staging
        self.assertEqual((r["where"], r["flags"]), ("mac", []))
        self.assertTrue(self.M.strictly_under(r["entry"], self.cfg.trash_staging), r)
        self.assertFalse(os.path.lexists(v))
        got, _ = self.M.manifest_of(os.path.join(r["entry"], "payload", ".venv"))
        self.assertEqual(got, want)
        meta = json.loads(Path(r["entry"], "entry.json").read_text())
        self.assertEqual((meta["kind"], meta["by"], meta["files"], meta["origin"]),
                         ("worktree-cache", "XDR-00", 4, v))
        self.assertEqual(meta["links"], {"bin/python3": "/usr/bin/python3", "bin/python": "python3",
                                         "lib64": "lib"})
        self.assertEqual(meta["reasons"][".venv/pyvenv.cfg"], "own")
        self.assertEqual(meta["reasons"][".venv/lib/python3.12/site-packages/pkg/__init__.py"], "record")
        self.M.trash_offload(self.cfg)
        on_drive = os.path.join(self.cfg.trash, *r["entry"].split(os.sep)[-2:])
        self.M.restore(self.cfg, on_drive)                              # restore from the drive
        self.assertEqual(os.readlink(os.path.join(v, "bin", "python3")), "/usr/bin/python3")
        os.unlink(os.path.join(v, "bin", "python3")); os.unlink(os.path.join(v, "bin", "python"))
        os.unlink(os.path.join(v, "lib64"))
        self.assertEqual(self.M.manifest_of(v)[0], want)
        self.drive_away()
        v2 = self.venv(self.wt("wt2"))
        want2 = {rel: self.M.sha256_file(f) for rel, f in self.M.cache_walk(v2)[0]}
        r2 = self.M.trash_cache(self.cfg, v2, self.wt("wt2"))
        self.assertEqual(r2["where"], "mac")
        self.assertTrue(self.M.strictly_under(r2["entry"], self.cfg.trash_staging), r2)
        self.assertFalse(os.path.lexists(v2))
        self.M.restore(self.cfg, r2["entry"])                           # restore from the Mac
        self.assertEqual({rel: self.M.sha256_file(f) for rel, f in self.M.cache_walk(v2)[0]}, want2)
        Path(v2, "lib", "stray.txt").write_text("mine\n")              # no record lists it
        with self.assertRaises(self.M.Refused):
            self.M.trash_cache(self.cfg, v2, self.wt("wt2"))
        self.assertTrue(os.path.exists(os.path.join(v2, "lib", "stray.txt")))
        os.unlink(os.path.join(v2, "lib", "stray.txt"))
        os.symlink(self.home, os.path.join(v2, "bin", "data"))         # a link venv never makes
        with self.assertRaises(self.M.Refused):
            self.M.trash_cache(self.cfg, v2, self.wt("wt2"))
        os.unlink(os.path.join(v2, "bin", "data"))
        with self.assertRaises(self.M.Refused):                         # outside the worktree
            self.M.trash_cache(self.cfg, self.mac("notwt"), os.path.dirname(self.mac("notwt")))
        self.row("proj/v2", "mac", os.path.join(v2, "lib"))             # a registered folder inside
        with self.assertRaises(self.M.Refused):
            self.M.trash_cache(self.cfg, v2, self.wt("wt2"))

    def test_offload_moves_staging_to_the_drive_and_waits_7_days_there(self):
        # D55; naive: Mac trash had nowhere to go, and a copy's new ctime restarted the 7 days
        pii = make(os.path.join(self.home, "agent", "pii-trash", "x"))  # not staging: untouched
        self.drive_away()
        r = self.M.trash_cache(self.cfg, self.venv(self.wt()), self.wt())
        held = self.M.held_manifest(r["entry"])
        flagged = os.path.join(r["entry"], "payload", ".venv", "pyvenv.cfg")
        self.M.set_flags(flagged, stat.UF_IMMUTABLE, True)
        rep = self.M.trash_offload(self.cfg)                            # drive away: waits
        self.assertIn("waiting for drive: 1 entries", rep["waiting"])
        self.assertTrue(os.path.isdir(r["entry"]))
        self.drive_back()
        self.cfg.drive_floor = 1 << 50
        rep = self.M.trash_offload(self.cfg)                            # short of the floor: waits
        self.assertIn("waiting for drive space", rep["waiting"])
        self.assertTrue(os.path.isdir(r["entry"]))
        self.cfg.drive_floor = 0
        rep = self.M.trash_offload(self.cfg)
        self.assertEqual([e for e, _ in rep["moved"]], [r["entry"]])
        day, name = r["entry"].split(os.sep)[-2:]
        dest = os.path.join(self.cfg.trash, day, name)
        self.assertFalse(os.path.lexists(r["entry"]))
        self.assertEqual(self.M.held_manifest(dest), held)
        self.assertFalse(os.lstat(os.path.join(dest, "payload", ".venv", "pyvenv.cfg")).st_flags
                         & stat.UF_IMMUTABLE)                           # no flag copied
        self.assertTrue(os.path.isdir(pii))
        self.assertEqual([e for e, _ in self.M.trash_entries(self.cfg)], [dest])
        real = self.cfg.ctime                                           # the copy is 6 days younger
        self.cfg.ctime = lambda q: real(q) + (6 * DAY if self.M.under(q, self.cfg.trash) else 0)
        self.cfg.now = lambda: time.time() + 7.5 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])          # the copy's 7 days count (N5-2)
        self.cfg.now = lambda: time.time() + 13.5 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [dest])

    def test_offload_never_overwrites_and_leaves_one_listed_entry_when_stopped(self):
        # D55; naive: no offload
        self.drive_away()
        r = self.M.trash_cache(self.cfg, self.venv(self.wt()), self.wt())
        self.drive_back()
        day, name = r["entry"].split(os.sep)[-2:]
        dest = os.path.join(self.cfg.trash, day, name)
        make(dest, {"other.txt": b"not the same\n"})
        rep = self.M.trash_offload(self.cfg)
        self.assertEqual(len(rep["refused"]), 1)
        self.assertTrue(os.path.isdir(r["entry"]))
        self.assertEqual(os.listdir(dest), ["other.txt"])
        shutil.rmtree(dest)
        real_copy = self.M.copy_tree_preserving                         # a bad read-back
        def corrupt(src, d):
            real_copy(src, d)
            with open(os.path.join(d, "payload", ".venv", "pyvenv.cfg"), "ab") as f:
                f.write(b"rot\n")
        self.M.copy_tree_preserving = corrupt
        try:
            rep = self.M.trash_offload(self.cfg)
        finally:
            self.M.copy_tree_preserving = real_copy
        self.assertEqual(len(rep["refused"]), 1)
        self.assertTrue(os.path.isdir(r["entry"]))
        self.assertEqual(os.listdir(os.path.join(self.cfg.trash, day)), [])
        real_copy(r["entry"], dest)                 # a run stopped after rename, before removal
        self.assertEqual([e for e, _ in self.M.trash_entries(self.cfg)], [dest])
        rep = self.M.trash_offload(self.cfg)
        self.assertEqual(rep["already"], [r["entry"]])
        self.assertFalse(os.path.lexists(r["entry"]))
        self.assertEqual([e for e, _ in self.M.trash_entries(self.cfg)], [dest])

    def test_offload_runs_once_and_waits_for_the_global_lock(self):
        # D55; naive: no offload
        import threading
        self.drive_away()
        r = self.M.trash_cache(self.cfg, self.venv(self.wt()), self.wt())
        self.drive_back()
        with self.M.Lock(self.cfg, "offload.lock"):
            self.assertIsNone(self.M.trash_offload(self.cfg))           # a second run exits
        self.assertTrue(os.path.isdir(r["entry"]))
        out = {}
        with self.M.Lock(self.cfg):                                     # a retire or purge runs
            t = threading.Thread(target=lambda: out.update(rep=self.M.trash_offload(self.cfg)))
            t.start()
            time.sleep(0.5)
            self.assertTrue(os.path.isdir(r["entry"]))
        t.join(30)
        self.assertEqual(len(out["rep"]["moved"]), 1)

    def test_purge_removes_a_real_cache_entry_after_7_days_wherever_it_sits(self):
        # AAA-00 (a); naive (ce7d771): an entry no register row holds is UNPLACED for good
        staged = self.M.trash_cache(self.cfg, self.venv(self.wt()), self.wt())["entry"]
        self.M.trash_offload(self.cfg)
        on_drive = os.path.join(self.cfg.trash, *staged.split(os.sep)[-2:])
        nm = self.node_modules(self.wt("wt3"))
        self.drive_away()
        on_mac = self.M.trash_cache(self.cfg, nm, self.wt("wt3"))["entry"]
        self.assertTrue(self.M.strictly_under(on_mac, self.cfg.trash_staging))
        self.drive_back()
        self.cfg.now = lambda: time.time() + 6 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.assertEqual(sorted(self.M.purge(self.cfg)["purged"]), sorted([on_drive, on_mac]))

    def test_a_cache_shape_wrapping_data_stays_unplaced(self):
        # AAA-00 (a) veto, D54 tests; naive: the package record alone would make it a cache
        big = b"".join(b"%d,title %d,%d\n" % (i, i, i * 7) for i in range(80000))
        v = self.venv(self.wt(), extra={"pkg/rows.parquet": b"PAR1" + b"\0" * 64 + b"PAR1",
                                        "pkg/table.csv": big,
                                        "pkg/wheel.whl": b"PK\x03\x04" + b"\0" * 40,
                                        "pkg/blob.zip": b"PK\x03\x04" + b"\1" * 40})
        r = self.M.trash_cache(self.cfg, v, self.wt())                  # trashed, and flagged
        why = dict((a.split("/")[-1], b) for a, b in r["flags"])
        self.assertEqual(sorted(why), ["blob.zip", "rows.parquet", "table.csv"])
        self.assertIn("CSV shape", why["table.csv"])
        v2 = self.venv(self.wt("wt2"))
        rec = os.path.join(v2, "lib/python3.12/site-packages/pkg-1.0.dist-info/RECORD")
        os.utime(rec, None)                                             # rewritten after its folder
        r2 = self.M.trash_cache(self.cfg, v2, self.wt("wt2"))
        self.assertEqual([a.split("/")[-1] for a, _ in r2["flags"]], ["RECORD"])
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        skipped = dict(rep["skipped"])
        self.assertIn(self.M.UNPLACED, skipped[r["entry"]])
        self.assertIn("parquet", skipped[r["entry"]])
        self.assertIn("package record modified", skipped[r2["entry"]])

    def test_a_cache_entry_matching_a_removed_register_row_stays_unplaced(self):
        # AAA-00 (a); naive: a removed row is no live copy, so nothing held the entry
        v = self.venv(self.wt())
        man = self.M.store_manifest(self.cfg, {rel: self.M.sha256_file(f) for rel, f in
                                                self.M.cache_walk(v)[0]})   # a copy that was elsewhere
        self.row("proj/was", "drive", "/Volumes/Gone/was", status="removed", sha256_manifest=man)
        r = self.M.trash_cache(self.cfg, v, self.wt())                  # not live: no refusal
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        why = dict(rep["skipped"])[r["entry"]]
        self.assertIn(self.M.UNPLACED, why)
        self.assertIn("proj/was", why)

    def test_tightened_rule_in_the_trash_pycache_and_tampered_bytes(self):
        # AST-02 05d3c79 in custody.py, payload mode (G30, G33); naive (a489658): a .pyc was any
        # name, a RECORD line needed no hash, and a trashed __pycache__ (no source beside it)
        # could never be judged
        pc = make(os.path.join(self.wt(), "src", "__pycache__"),
                  {"mod.cpython-312.pyc": b"\xcb\x0d\r\n" + b"\0" * 12 + b"code"})
        Path(self.wt(), "src", "mod.py").write_text("x = 1\n")
        r = self.M.trash_cache(self.cfg, pc, self.wt())
        bad = make(os.path.join(self.wt("wt2"), "src", "__pycache__"), {"rows.cpython-312.pyc": b"id,title\n1,a\n"})
        Path(self.wt("wt2"), "src", "rows.py").write_text("x = 1\n")
        with self.assertRaises(self.M.Refused):                         # no pyc header
            self.M.trash_cache(self.cfg, bad, self.wt("wt2"))
        v = self.venv(self.wt("wt3"))
        r3 = self.M.trash_cache(self.cfg, v, self.wt("wt3"))
        init = os.path.join(r3["entry"], "payload", ".venv", "lib", "python3.12", "site-packages", "pkg", "__init__.py")
        os.chmod(init, 0o644)
        Path(init).write_bytes(b"x = 2\n")                             # bytes no longer the RECORD's
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [r["entry"]])
        self.assertIn("no package record accounts for", dict(rep["skipped"])[r3["entry"]])

    def test_offload_job_runs_hourly_and_when_a_volume_mounts(self):
        # D55 "mounting the drive starts a run": the launchd template (conformance; installed by
        # the user install step, not by this module)
        t = Path(SCRIPT).parent.parent / "settings" / "launchd" / "org.agent.custody-trash-offload.plist.in"
        job = plistlib.loads(t.read_bytes())
        self.assertEqual(job["ProgramArguments"], ["/usr/local/bin/custody-drive"])   # E3001: it runs
        for arg in job["ProgramArguments"]:            # the installed, root-owned copy only
            self.assertTrue(not arg.startswith("/") or arg.startswith(("/usr/local/bin/", "/usr/bin/")), arg)
            self.assertNotIn("@REPO@", arg)
        self.assertEqual((job["StartOnMount"], job["StartInterval"]), (True, 3600))

    def test_trash_cache_cli_prints_one_json_line(self):
        # AST-02's interface; naive: no command
        import contextlib, io
        self.addCleanup(setattr, self.M, "caller", self.M.caller)      # the test home, never the real one
        self.M.caller = lambda: (os.getuid(), os.getgid(), self.home, False)
        real_cfg = self.M.Cfg
        self.addCleanup(setattr, self.M, "Cfg", real_cfg)
        self.M.Cfg = lambda home: self.cfg
        v = self.venv(self.wt())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.M.main(["trash-cache", v, "--worktree", self.wt()])
        self.assertEqual(rc, 0)
        r = json.loads(out.getvalue().splitlines()[1])
        self.assertEqual((r["where"], r["files"]), ("mac", 4))


    def test_purge_cli_without_the_drive_says_so(self):
        # 2026-12-19; naive: "free %d" % None, a TypeError after the purge had already run
        self.addCleanup(setattr, self.M, "caller", self.M.caller)
        self.M.caller = lambda: (os.getuid(), os.getgid(), self.home, False)
        self.addCleanup(setattr, self.M, "Cfg", self.M.Cfg)
        self.M.Cfg = lambda home: self.cfg
        self.drive_away()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.M.main(["purge"])
        self.assertEqual(rc, 0)
        self.assertIn("purged 0, skipped 0; drive not mounted", out.getvalue())
        self.drive_back()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.M.main(["purge"]), 0)
        self.assertRegex(out.getvalue(), r"free \d+ -> \d+ bytes")

    def test_a_row_at_the_main_checkout_does_not_stop_a_worktree_cache(self):
        # 2026-12-19: rows with a whole repository as path refused every cache of its worktrees
        v, main = self.venv(self.wt()), self.wt().split("/.claude/worktrees/")[0]
        self.row("proj/x", "mac", "/not/there")
        text = Path(self.cfg.register).read_text()
        for path in (os.path.dirname(main), self.wt(), v):              # every other row still counts
            Path(self.cfg.register).write_text(text.replace("\t/not/there\t", "\t%s\t" % path))
            with self.assertRaises(self.M.Refused):
                self.M.trash_cache(self.cfg, v, self.wt())
        Path(self.cfg.register).write_text(text.replace("\t/not/there\t", "\t%s\t" % main))
        self.assertEqual(self.M.trash_cache(self.cfg, v, self.wt())["where"], "mac")


class TestRound6(Base):
    """V4 re-check part 5 (N5-1 to N5-4). Naive: custody.py 284ddeb."""
    wt, venv, drive_away, drive_back = TestRound5.wt, TestRound5.venv, TestRound5.drive_away, TestRound5.drive_back

    HDR = b"\xcb\x0d\r\n" + b"\0" * 12                 # CPython 3.12 magic, flags 0, time, size

    def pyc(self, name, body):
        pc = make(os.path.join(self.wt(name), "src", "__pycache__"), {"mod.cpython-312.pyc": body})
        Path(self.wt(name), "src", "mod.py").write_text("x = 1\n")      # the source: the worktree accepts it
        return self.M.trash_cache(self.cfg, pc, self.wt(name))["entry"]

    def test_N5_1_a_trashed_pyc_needs_a_real_header_and_data_behind_one_is_flagged(self):
        # naive (284ddeb): bytes 2-3 alone made a pyc, and magic bytes were read at offset 0 only
        real = self.pyc("ok", self.HDR + b"\xe3" + b"\0" * 40)
        forged = self.pyc("nomagic", b"\0\0\r\n" + b"\0" * 12 + b"\xe3" + b"\0" * 40)
        flags2 = self.pyc("flags", b"\xcb\x0d\r\n" + b"\2\0\0\0" + b"\0" * 8 + b"\xe3" + b"\0" * 40)
        nocode = self.pyc("nocode", self.HDR + b"x = 1, 2, 3\n" * 4)
        behind = self.pyc("behind", self.HDR + b"\xe3" + b"PAR1" + b"\0" * 64 + b"PAR1")
        v = self.venv(self.wt("v"), extra={
            "pkg/a.h5": b"\x89HDF\r\n\x1a\n" + b"\0" * 32, "pkg/b.npy": b"\x93NUMPY\x01\x00" + b"\0" * 32,
            "pkg/c.feather": b"ARROW1\0\0" + b"\0" * 32, "pkg/d.pkl": b"\x80\x04\x95" + b"\0" * 32,
            "pkg/e.xz": b"\xfd7zXZ\x00" + b"\0" * 32, "pkg/f.bz2": b"BZh91AY&SY" + b"\0" * 32,
            "pkg/g.7z": b"7z\xbc\xaf\x27\x1c" + b"\0" * 32})
        r = self.M.trash_cache(self.cfg, v, self.wt("v"))
        self.assertEqual(sorted((a.split("/")[-1], b.split()[0]) for a, b in r["flags"]),
                         [("a.h5", "HDF5"), ("b.npy", "npy"), ("c.feather", "feather"), ("d.pkl", "pickle"),
                          ("e.xz", "xz"), ("f.bz2", "bz2"), ("g.7z", "7z")])
        self.cfg.now = lambda: time.time() + 8 * DAY
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [real])
        skipped = dict(rep["skipped"])
        for e in (forged, flags2, nocode):
            self.assertIn("no package record accounts for", skipped[e])
        self.assertIn("parquet magic bytes", skipped[behind])
        self.assertIn("HDF5", skipped[r["entry"]])

    def test_N6_1_a_real_header_under_another_name_is_no_pyc(self):
        # naive (bcea4f0): any name under __pycache__ with a header was a pyc, but data_flags looks
        # past the header of *.pyc only, so data behind a real header named d.dat was purgeable
        pc = make(os.path.join(self.wt(), "src", "__pycache__"),
                  {"d.dat": self.HDR + b"\xe3" + b"PAR1" + b"\0" * 64 + b"PAR1"})
        Path(self.wt(), "src", "d.py").write_text("x = 1\n")
        with self.assertRaisesRegex(self.M.Refused, "no package record accounts for"):
            self.M.trash_cache(self.cfg, pc, self.wt())
        self.assertTrue(os.path.isfile(os.path.join(pc, "d.dat")))
        payload = make(os.path.join(self.tmp, "p", "__pycache__"),
                       {"d.dat": self.HDR + b"\xe3" + b"\0" * 40})          # the purge side
        self.assertFalse(self.M.Caches(os.path.dirname(payload), payload=True).accounted("__pycache__/d.dat"))

    def test_N5_2_an_offloaded_entry_is_never_younger_than_its_drive_ctimes(self):
        # naive (284ddeb): an offload record and the day folder's name replaced the drive ctimes
        staged = self.M.trash_cache(self.cfg, self.venv(self.wt()), self.wt())["entry"]
        self.M.trash_offload(self.cfg)
        on_drive = os.path.join(self.cfg.trash, *staged.split(os.sep)[-2:])
        old = os.path.join(self.cfg.trash, "2000-01-01", os.path.basename(on_drive))
        os.makedirs(os.path.dirname(old))
        os.rename(on_drive, old)                                        # an agent renames the entry,
        ej = os.path.join(old, "entry.json")                            # backdates entry.json
        Path(ej).write_text(json.dumps(dict(json.loads(Path(ej).read_text()), trashed_at=0.0)))
        self.M.log(self.cfg, "offload-entry", entry=old, staged=staged, mac_time=0.0, day="2000-01-01",
                   manifest=self.M.manifest_sha(self.M.held_manifest(old)))
        self.cfg.now = lambda: time.time() + 1 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [])
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.assertEqual(self.M.purge(self.cfg)["purged"], [old])

    def test_N5_3_the_never_cache_list_holds_in_trash_cache_and_in_purge(self):
        # naive (284ddeb): only worktree_retire read never-cache.json
        v = self.venv(self.wt("res"), extra={"pkg/results/run.py": b"x = 1\n"})
        with self.assertRaisesRegex(self.M.Refused, "never-cache folder results"):
            self.M.trash_cache(self.cfg, v, self.wt("res"))
        self.assertTrue(os.path.isdir(v))
        good = self.cfg.never_cache
        self.cfg.never_cache = os.path.join(self.home, "missing.json")
        v2 = self.venv(self.wt("miss"))
        with self.assertRaisesRegex(self.M.Refused, "never-cache list .* not readable"):
            self.M.trash_cache(self.cfg, v2, self.wt("miss"))
        self.assertTrue(os.path.isdir(v2))
        self.cfg.never_cache = good
        e1 = self.M.trash_cache(self.cfg, self.venv(self.wt()), self.wt())["entry"]
        self.cfg.now = lambda: time.time() + 8 * DAY
        self.cfg.never_cache = os.path.join(self.home, "missing.json")  # purge: no list, no purge
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertIn("not readable", dict(rep["skipped"])[e1])
        stricter = os.path.join(self.home, "never2.json")              # the list grew since
        Path(stricter).write_text(json.dumps(dict(NEVER_FIXTURE, folders=NEVER_FIXTURE["folders"] + ["pkg"])))
        self.cfg.never_cache = stricter
        rep = self.M.purge(self.cfg)
        self.assertEqual(rep["purged"], [])
        self.assertIn("never-cache folder pkg", dict(rep["skipped"])[e1])
        self.cfg.never_cache = good
        self.assertEqual(self.M.purge(self.cfg)["purged"], [e1])

    def test_N5_4_restore_makes_only_python_links_into_the_venv_or_a_system_python(self):
        # naive (284ddeb): any target entry.json named was linked, and other names skipped silently
        v = self.venv(self.wt())
        entry = self.M.trash_cache(self.cfg, v, self.wt())["entry"]
        ej = os.path.join(entry, "entry.json")
        meta = json.loads(Path(ej).read_text())
        uv = os.path.join(self.home, ".local", "share", "uv", "python", "cpython-3.12", "bin", "python3.12")
        for bad in ({"lib64": os.path.join(self.home, "agent", "data")},
                    {"bin/python": "../../../../../../agent/data"},
                    {"bin/data": "lib"}):
            Path(ej).write_text(json.dumps(dict(meta, links=dict(meta["links"], **bad))))
            with self.assertRaisesRegex(self.M.Refused, "link restore does not make"):
                self.M.restore(self.cfg, entry)
            self.assertFalse(os.path.lexists(v))
            self.assertTrue(os.path.isdir(entry))
        Path(ej).write_text(json.dumps(dict(meta, links=dict(meta["links"], **{"bin/python3.12": uv}))))
        self.M.restore(self.cfg, entry)
        self.assertEqual(os.readlink(os.path.join(v, "bin", "python3.12")), uv)
        self.assertEqual(os.readlink(os.path.join(v, "lib64")), "lib")


class TestSelftest(Base):
    """SELFTEST-1 (E2986). Naive: custody.py 15832dd. Root is simulated: the test user stands in
    for root, and root_state_ok accepts only folders in a stand-in ROOT_STATE, as on the Mac,
    where the caller's home is not root-owned."""

    def as_sudo(self, ok=None):
        parent = os.path.join(self.tmp, "usr-local-custody")
        os.mkdir(parent, 0o755)
        real = self.M.root_state_ok
        within = lambda cfg: (os.path.dirname(os.path.normpath(cfg.root_state)) == parent
                              and real(cfg))
        for name, value in (("ROOT_STATE", parent), ("root_state_ok", ok or within)):
            p = mock.patch.object(self.M, name, value)
            p.start()
            self.addCleanup(p.stop)
        return parent

    def selftest(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.M.selftest(self.home, sudo=True, uid=os.getuid())
        return rc, out.getvalue()

    def test_SELFTEST_1_a_sudo_selftest_keeps_its_root_state_in_ROOT_STATE_and_removes_it(self):
        # naive (15832dd): the scratch root state sat under the caller's home: Refused in setup
        parent = self.as_sudo()
        rc, out = self.selftest()
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS root part: effective user dropped to the caller", out)
        self.assertIn("PASS root part: apply as root removes, leaves no root-owned file", out)
        self.assertNotIn("FAIL", out)
        self.assertEqual(os.listdir(parent), [])                       # removed again

    def test_SELFTEST_1_a_setup_failure_is_a_FAIL_line_and_a_non_zero_exit(self):
        # naive (15832dd): setup died with a bare Refused, or ran on and reported success
        parent = self.as_sudo(ok=lambda cfg: False)                   # root state not root-owned
        rc, out = self.selftest()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL setup: scratch root state in %s (run storage_root_install first)" % parent, out)
        self.assertNotIn("PASS", out)
        self.assertEqual(out.count("FAIL"), 1, out)                    # one failure, one line
        self.assertEqual(os.listdir(parent), [])                       # removed even so
        os.rmdir(parent)                                               # ROOT_STATE missing
        rc, out = self.selftest()
        self.assertEqual(rc, 1, out)
        self.assertIn("FileNotFoundError", out)
        with mock.patch.object(self.M, "store_manifest", side_effect=OSError("disk full")):
            rc, out = self.selftest()                                  # any other setup step
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL setup  (OSError: disk full)", out)
        self.assertEqual([n for n in os.listdir(os.path.join(self.home, "agent"))
                          if n.startswith(".custody-selftest-")], [])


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
     '        elif short_msg:\n            if "minimum" in lift:',
     '        elif short_msg:\n            if "minimum" in lift or any("delete-exception:" in r["note"] for r in ds_rows):'),
    ("TestStep8.test_S8_07_below_minimum_without_sudo_is_refused",
     "    if len(enough) >= minimum:", "    if len(enough) >= 1 or not minimum:"),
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
     "            why = purge_gate(cfg, rows, meta, False, held, entry)", "            why = None"),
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
     '    return 0 if min0(rows, cfg) and all(r["class"] == "cache" for r in rows) else 1',
     "    return 0"),
    ("TestStep8.test_S8_25b_the_min0_mark_is_refused_when_a_recipe_input_is_not_a_kept_copy",
     "                if not in_rows:", "                if False:"),
    ("TestStep8.test_S8_26_a_purge_above_the_weekly_cap_stops",
     "            if week + meta[\"bytes\"] > cfg.purge_cap:", "            if False:"),
    ("TestStep8.test_S8_27_a_plan_older_than_7_days_is_refused",
     '    if cfg.now() - plan["created"] >= PLAN_DAYS * DAY:\n        raise Refused("plan %s is older',
     '    if False:\n        raise Refused("plan %s is older'),
    ("TestStep8.test_S8_28_personal_data_is_refused_by_retire",
     "    if pii:\n        raise Refused(\"personal data has no tool", "    if False:\n        raise Refused(\"personal data has no tool"),
    ("TestStep8.test_S8_apply_refuses_when_a_listed_fact_changed",
     "        if facts_digest(now_plan) != facts_digest(old_facts):", "        if False:"),
    ("TestStep8.test_S8_irreplaceable_happy_path_needs_a_sealed_remaining_copy",
     "    if t == \"nr\" and not [r for r in good if r[\"location\"] == \"drive\" and seal_proven(r[\"path\"], cfg)[0]]:",
     "    if False:"),
    ("TestStep8.test_S8_apply_is_switched_off_in_the_installed_tool",
     "APPLY_ENABLED = False ", "APPLY_ENABLED = True "),
    ("TestStep8.test_S8_only_the_canonical_register_is_read",
     "    if path is not None and os.path.realpath(path) != os.path.realpath(cfg.register):",
     "    if False:"),
    ("TestStep8.test_S8_toolforge_never_counts_even_on_the_keep_register",
     '    if row["location"] == "toolforge":     # scratch space only',
     '    if row["location"] == "toolforge" and row["keep_register"] != "yes":     # scratch space only'),
    ("TestFixRound.test_B1_copy_and_pull_receipts_pass_the_byte_check",
     'TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "copy"), ("custody.py", "scrub"),\n              ("hague_pull.py", "run")}',
     'TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "scrub"),\n              ("hague_pull.py", "zzz")}'),
    ("TestFixRound.test_B2a_a_receipt_from_the_future_is_refused",
     '    if float(rc.get("epoch", 0)) > cfg.now() + FUTURE_SLACK:', "    if False:"),
    ("TestFixRound.test_B2b_a_remote_receipt_counts_only_from_custody_verify",
     '        return (tool, verb) == ("hague_pull.py", "recheck")', "        pass"),
    ("TestFixRound.test_B2c_a_remote_receipt_alone_never_frees_the_last_local_copy",
     '    return ("%s: every remaining copy is remote', '    return None and ("%s: every remaining copy is remote'),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",   # the old gate
     '    if rechecked:\n        for r, when in rechecked:', '    if False:\n        for r, when in rechecked:'),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",
     '                    and c.get("manifest") == want', "                    and True"),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",
     "                    and -FUTURE_SLACK <= cfg.now() - epoch < RECHECK_SECONDS):",
     "                    and -FUTURE_SLACK <= cfg.now() - epoch):"),
    ("TestFixRound.test_F3_a_fresh_matching_recheck_lets_a_remote_copy_stand_in",
     "                    and -FUTURE_SLACK <= cfg.now() - epoch < RECHECK_SECONDS):",
     "                    and cfg.now() - epoch < RECHECK_SECONDS):"),
    ("TestStep8.test_S8_temporary_needs_an_expired_lease_whoever_asks",
     '    if now < lease["expires"]:          # no session name or env var lifts it (A12, V4-A9)',
     '    if now < lease["expires"] and lease["owner"] != cfg.session:'),
    ("TestFixRound2.test_A1_the_reaper_never_works_through_a_symlinked_scratch_root",
     "                check_reaper_root(cfg, root)\n            except", "            except"),
    ("TestFixRound2.test_A1_the_reaper_never_removes_flagged_data",
     "                flagged = any_flag(job, REAPER_FLAGS | cfg.seal_flag)", "                flagged = False"),
    ("TestFixRound2.test_A1_the_reaper_never_removes_flagged_data",     # c19b6a1: clears, removes
     [("                flagged = any_flag(job, REAPER_FLAGS | cfg.seal_flag)", "                flagged = False"),
      ("                        remove_unflagged(job, identity(job))", "                        clear_and_remove(job)")]),
    ("TestFixRound2.test_A1b_the_reaper_never_reaps_a_folder_with_a_lease_planted_later",
     "                old = older_than_lease(job)\n                if old:\n                    report",
     "                old = None\n                if old:\n                    report"),
    ("TestFixRound2.test_A1b_the_reaper_never_reaps_a_folder_with_a_lease_planted_later",
     "    created = os.lstat(lp).st_ctime - SLACK      # never the JSON's 'created' (V4 re-check R2)",
     '    created = lease["created"] - SLACK'),
    ("TestFixRound2.test_A4_purge_keeps_the_F3_rule",
     '        msg = remote_only(cfg, ds, "mac", good, notes)     # every entry is a local copy (P1)',
     "        msg = None"),
    ("TestFixRound2.test_A6_a_trash_entry_is_never_a_keeper",
     "    if in_trash(cfg, keeper):\n        raise Refused(", "    if False:\n        raise Refused("),
    ("TestFixRound2.test_A7_a_backdated_copy_is_young_until_24_h_after_its_first_hash",
     "    if manifest:\n        first = first_hashed(cfg, path, manifest)",
     "    if False:\n        first = first_hashed(cfg, path, manifest)"),
    ("TestFixRound2.test_A8_a_keeper_must_be_a_kept_copy",
     "    if not kept:\n        raise Refused(", "    if False:\n        raise Refused("),
    ("TestFixRound2.test_R18_a_parent_swapped_for_a_symlink_after_the_gate_removes_nothing",
     [("    ident = identity(path) if ident is None else ident\n    pfd = open_dir_nofollow(os.path.dirname(path))",
       "    ident = identity(path) if ident is None else ident\n    pfd = os.open(os.path.dirname(path), os.O_RDONLY)"),
      ("        if (st.st_dev, st.st_ino) != tuple(ident):\n            raise Refused(\"%s is not the object the gate",
       "        if False:\n            raise Refused(\"%s is not the object the gate"),
      ("        set_flags(path, stat.UF_IMMUTABLE, False)\n        _remove_at(pfd, name)",
       "        set_flags(path, stat.UF_IMMUTABLE, False)\n        shutil.rmtree(path)")]),
    ("TestFixRound2.test_scrub_rehashes_sealed_first_and_its_receipts_are_ingested",
     "            due.append((not sealed, float(state.get(key, 0)), key, r))",
     "            due.append((sealed, float(state.get(key, 0)), key, r))"),
    ("TestFixRound2.test_scrub_rehashes_sealed_first_and_its_receipts_are_ingested",
     'TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "copy"), ("custody.py", "scrub"),',
     'TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "copy"),'),
    ("TestFixRound2.test_scrub_lists_rewritten_apart_from_damaged",
     '            kind = "rewritten" if newest_mtime(path) > checked_epoch(r) else "damaged"',
     '            kind = "damaged"'),
    ("TestFixRound2.test_recipe_test_writes_a_tested_receipt_only_on_a_match",
     "    ok = sha in wants", "    ok = True"),
    ("TestFixRound2.test_A5_register_free_text_never_lowers_protection",
     '    return "1c" if recipe_tested(cfg, ds_rows) else "unknown"',
     '    return "1c" if recipe_tested(cfg, ds_rows) or any(tested_recipe(r["rebuild"]) for r in ds_rows) else "unknown"'),
    ("TestFixRound2.test_A5_register_free_text_never_lowers_protection",
     '    return bool({r["dataset_id"] for r in ds_rows} & evidence(cfg)["min0"])', "    return True"),
    ("TestFixRound2.test_A5_a_typed_keep_lifted_lifts_nothing",
     '            if (r["dataset_id"], os.path.normpath(r["path"]), m.group(1)) not in lifted:',
     '            if not lifted:'),
    ("TestFixRound2.test_A3_an_agent_written_recheck_line_lifts_nothing",
     '    if not want or not root_written(cfg, p):', "    if not want or not os.path.exists(p):"),
    ("TestFixRound2.test_A2_purge_re_derives_what_a_forged_entry_json_hides",
     [('    ds_ids |= {r["dataset_id"] for r in rows if manifest_hash(r) == sha',
       '    ds_ids |= {r["dataset_id"] for r in [] if manifest_hash(r) == sha'),
      ('    if meta.get("class") == "duplicate" or not ds_ids:',
       '    if not ds_ids:\n        return None\n    if meta.get("class") == "duplicate":')]),
    ("TestFixRound2.test_A2_sudo_lifts_the_minimum_only_for_named_entries",
     "            elif why and (named or lift_recorded(cfg, entry, held)):",
     '            elif why and (named or lift_recorded(cfg, entry, held) or (sudo and meta.get("lifted"))):'),
    ("TestFixRound2.test_A2_sudo_lifts_the_minimum_only_for_named_entries",
     '            meta = dict(meta, bytes=size, plan=meta.get("plan"))', '            meta = dict(meta, plan=meta.get("plan"))'),
    ("TestFixRound2.test_R22_a_folder_planted_in_the_trash_is_never_purged",
     '    if meta.get("class") == "duplicate" or not ds_ids:',
     '    if not ds_ids:\n        return None\n    if meta.get("class") == "duplicate":'),
    ("TestFixRound2.test_named_sudo_purge_clears_an_entry_the_tool_cannot_place",
     "            if why == UNPLACED and named:", "            if False:"),
    ("TestFixRound2.test_named_sudo_purge_clears_an_entry_the_tool_cannot_place",
     "    if inside:\n        sudo = False", "    pass"),
    ("TestFixRound2.test_named_sudo_purge_clears_an_entry_the_tool_cannot_place",
     "                typed = cfg.tty(unplaced_prompt(cfg, rows, entry, held, size))",
     "                typed = cfg.tty(entry)"),
    ("TestFixRound2.test_R1a_a_stale_remote_receipt_is_not_counted_and_blocks_only_via_the_minimum",
     '                notes.append("remote copy %s:%s: receipt is %d days old, not counted',
     '                blocks.append("remote copy %s:%s: receipt is %d days old, not counted'),
    ("TestFixRound2.test_R6_retire_never_clears_a_flag_on_a_scratch_job",
     "    if any_flag(path, REAPER_FLAGS | cfg.seal_flag):", "    if False:"),
    ("TestFixRound2.test_R7_keep_release_removes_exactly_one_KEEP_file",
     "    if os.path.basename(path) != KEEP_LEASE:", "    if False:"),
    ("TestFixRound2.test_R7_keep_release_removes_exactly_one_KEEP_file",
     "    if not stat.S_ISREG(st.st_mode):", "    if False:"),
    ("TestFixRound2.test_R9_purge_does_not_need_an_apply_line_in_the_log",
     "            applied = applied_at(cfg, entry)     # the custody log can only delay (R9)",
     "            applied = applied_at(cfg, entry)\n            if applied is None:\n                continue"),
    ("TestFixRound2.test_lease_extend_keeps_an_extended_job_temporary",
     "    old = older_than_lease(job)\n    if old:\n        raise Refused(\"%s is older than the job's lease",
     "    old = None\n    if old:\n        raise Refused(\"%s is older than the job's lease"),
    ("TestFixRound2.test_lease_extend_keeps_an_extended_job_temporary",
     '                lease["expires"] = max(lease["expires"], float(json.load(f)["expires"]))',
     "                pass"),
    ("TestFixRound2.test_D50_unknown_tier_needs_one_copy_off_the_mac_and_no_seal",
     "    if t == \"nr\" and not [r for r in good if r[\"location\"] == \"drive\" and seal_proven(r[\"path\"], cfg)[0]]:",
     "    if t in (\"nr\", \"unknown\") and not [r for r in good if r[\"location\"] == \"drive\" and seal_proven(r[\"path\"], cfg)[0]]:"),
    ("TestFixRound2.test_D50_unknown_tier_needs_one_copy_off_the_mac_and_no_seal",
     '    enough = [r for r in good if r["location"] != "mac"] if t == "unknown" else good',
     "    enough = good"),
    ("TestFixRound2.test_D50_unknown_tier_needs_one_copy_off_the_mac_and_no_seal",
     '            if accepted(cfg, ds, "delete-last"):', "            if True:"),
    ("TestFixRound2.test_D50_unknown_tier_needs_one_copy_off_the_mac_and_no_seal",
     "    if t == \"unknown\":\n        return 1", "    if t == \"unknown\":\n        return 2"),
    ("TestFixRound2.test_D50_seals_and_two_locations_only_for_irreplaceable_and_paper_output",
     "    if t == \"nr\":\n        return 2", "    if t == \"nr\":\n        return 1"),
    ("TestFixRound2.test_accept_list_takes_per_dataset_lines_in_one_sudo_run",
     '    if (typed or "").strip() != sha[:12]:\n        raise Refused("not confirmed; nothing accepted")',
     '    if False:\n        raise Refused("not confirmed; nothing accepted")'),
    ("TestFixRound2.test_accept_list_takes_per_dataset_lines_in_one_sudo_run",
     "        if arg not in {manifest_hash(r) for r in rs}:", "        if False:"),
    ("TestFixRound2.test_accept_list_takes_per_dataset_lines_in_one_sudo_run",
     '    if not sudo:\n        raise Refused("accept is', '    if False:\n        raise Refused("accept is'),
    ("TestFixRound2.test_accept_list_takes_per_dataset_lines_in_one_sudo_run",
     '    rs = by.get(ds)\n    if not rs:', '    rs = by.get(ds) or by.get("proj/imp")\n    if not rs:'),
    ("TestFixRound2.test_A5_register_free_text_never_lowers_protection",
     '    ev = {"recipe": {}, "min0": set(), "keep_lifted": set(), "tier": {}}\n    for e in root_records(cfg, "accepted"):', '    ev = {"recipe": {}, "min0": set(), "keep_lifted": set(), "tier": {}}\n    for e in root_records(cfg, "accepted") + [\n            dict(x, action="tested", dataset=x.get("dataset"), arg=x.get("manifest")) for x in read_log(cfg)\n            if x.get("event") == "recipe-test"]:'),
    ("TestFixRound2.test_D49_a_hand_lowered_class_on_flagged_copies_lowers_nothing",
     "    if cfg is not None and flagged_as_kept(cfg, ds_rows):\n        return \"nr\"",
     "    if False:\n        return \"nr\""),
    ("TestFixRound2.test_D49_a_hand_lowered_class_on_flagged_copies_lowers_nothing",
     '            if lowered.get(r["dataset_id"]) != r["class"]:', "            if True:"),
    ("TestFixRound2.test_D49_one_sudo_apply_also_authorises_the_purge",
     "            elif why and (named or lift_recorded(cfg, entry, held)):", "            elif why and named:"),
    ("TestFixRound2.test_D49_one_sudo_apply_also_authorises_the_purge",
     "               and e.get(\"manifest\") == sha for e in root_records(cfg, \"lifts\"))",
     "               for e in root_records(cfg, \"lifts\"))"),
    ("TestFixRound.test_B2b_a_remote_receipt_counts_only_from_custody_verify",
     '        if remote and not any(', '        if False and not any('),
    ("TestFixRound2.test_tier_snapshot_keeps_a_retyped_row_at_its_highest_tier",
     '    if cfg is not None and snapshot_nr(cfg, {r["dataset_id"] for r in ds_rows}):',
     "    if False:"),
    ("TestFixRound2.test_tier_snapshot_keeps_a_retyped_row_at_its_highest_tier",
     "    return any(ds in snap and low.get(ds, -1) <= snap[ds] for ds in ds_ids)",
     "    return any(ds in snap for ds in ds_ids)"),
    ("TestFixRound2.test_tier_snapshot_is_never_written_outside_a_sudo_run",
     [('    if os.getuid() != cfg.root_uid:\n        raise Refused("only Lodewijk',
       '    if False:\n        raise Refused("only Lodewijk'),
      ("    if not root_state_ok(cfg):\n        raise Refused(\"root state %s is missing or not root-owned all the way down: run \"",
       "    if False:\n        raise Refused(\"root state %s is missing or not root-owned all the way down: run \"")]),
    ("TestFixRound2.test_R2_a_lease_saying_created_0_makes_no_old_folder_temporary",
     "    created = os.lstat(lp).st_ctime - SLACK      # never the JSON's 'created' (V4 re-check R2)",
     '    created = lease["created"] - SLACK'),
    ("TestFixRound2.test_snapshot_command_is_a_sudo_run_only",
     "            if not sudo:\n                raise Refused(\"snapshot is a sudo run",
     "            if False:\n                raise Refused(\"snapshot is a sudo run"),
    ("TestFixRound2.test_P1_purge_never_takes_the_location_from_entry_json",
     '        msg = remote_only(cfg, ds, "mac", good, notes)     # every entry is a local copy (P1)',
     '        msg = remote_only(cfg, ds, meta.get("location") or "mac", good, notes)'),
    ("TestFixRound2.test_P2_a_moved_or_missing_root_state_fails_closed",
     [('    if cfg is not None and not root_state_ok(cfg):\n        return "nr"', "    if False:\n        return \"nr\""),
      ("    if not root_state_ok(cfg):\n        blocks.append(ROOT_MISSING % cfg.root_state)",
       "    if False:\n        blocks.append(ROOT_MISSING % cfg.root_state)")]),
    ("TestFixRound2.test_P3_a_root_write_never_follows_a_planted_symlink",
     "                fd = os.open(fn, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, dir_fd=dfd)",
     "                fd = os.open(fn, os.O_WRONLY | os.O_APPEND, dir_fd=dfd)"),
    ("TestFixRound2.test_P3_a_root_write_never_follows_a_planted_symlink",
     [("    if not root_state_ok(cfg):\n        raise Refused(\"root state %s is missing or not root-owned all the way down: run \"",
       "    if False:\n        raise Refused(\"root state %s is missing or not root-owned all the way down: run \""),
      ("        dfd = open_dir_nofollow(cfg.root_state)\n        try:\n            fn = name",
       "        dfd = os.open(cfg.root_state, os.O_RDONLY)\n        try:\n            fn = name")]),
    ("TestFixRound2.test_P2_the_root_state_path_sits_in_a_root_owned_chain_on_this_mac",
     'ROOT_STATE = "/usr/local/custody"', 'ROOT_STATE = "/usr/local/var/custody"'),
    ("TestFixRound.test_A10_a_removed_row_carries_the_full_plan_digest",
     '"removed by custody.py apply %s" % rc["plan"]', '"removed by custody.py apply %s" % rc["plan"][:12]'),
    ("TestFixRound.test_A19_a_young_copy_stays_young_when_the_copies_log_is_gone",
     "    if born is not None and cfg.now() - born < FRESH_SECONDS:", "    if False:"),
    ("TestFixRound.test_B4_restore_re_registers_and_re_flags",
     '            if ds_ids and tier(ds_rows, cfg) == "nr":                # M1b, V1-B4, D50(b)',
     "            if False:"),
    ("TestFixRound.test_B4_restore_re_registers_and_re_flags",
     '            if ds_ids:\n                write_receipt(cfg, {"kind": "restored"',
     '            if False:\n                write_receipt(cfg, {"kind": "restored"'),
    ("TestFixRound.test_B5_a_drive_copy_that_cannot_move_keeps_its_flag",
     "        try:\n            rename_flagged(path, payload)",
     "        try:\n            set_flags(path, stat.UF_IMMUTABLE, False)\n            os.rename(path, payload)"),
    ("TestFixRound.test_B6_purge_needs_class_cache_for_the_min0_mark",
     '    return 0 if min0(rows, cfg) and all(r["class"] == "cache" for r in rows) else 1',
     "    return 0 if min0(rows, cfg) else 1"),
    ("TestFixRound.test_B7_copy_never_creates_folders_through_a_symlink",
     '        raise Refused("%s is or passes through a symlink, or is not a folder; nothing created" % a)',
     "        pass"),
    ("TestFixRound.test_B8_a_touched_entry_json_does_not_shorten_the_undo",
     '            age = cfg.now() - max([applied or 0, float(meta.get("applied") or 0),\n'
     '                                   float(meta.get("trashed_at") or 0)] + times)',
     '            age = cfg.now() - min([os.lstat(os.path.join(entry, "entry.json")).st_mtime] + times)'),
    ("TestStep8.test_S8_remote_copies_count_only_on_a_receipt_under_7_days",
     "            if age >= REMOTE_FRESH_DAYS:", "            if False:"),
]


MUTANTS += [
    ("TestRound5.test_purge_cli_without_the_drive_says_so",
     "                    if rep[\"df_before\"] is not None and rep[\"df_after\"] is not None",
     "                    if True"),
    ("TestRound5.test_a_row_at_the_main_checkout_does_not_stop_a_worktree_cache",
     " and os.path.realpath(r[\"path\"]) != main\n", "\n"),
    ("TestRound5.test_trash_cache_always_goes_to_staging_and_restores_from_either_place",
     "    bad = [rel for rel, why in sorted(reasons.items()) if not why]",
     "    bad = []"),
    ("TestRound5.test_trash_cache_always_goes_to_staging_and_restores_from_either_place",
     "    if hit:\n        raise Refused(\"register row %s %s:%s covers this path",
     "    if False:\n        raise Refused(\"register row %s %s:%s covers this path"),
    ("TestRound6.test_N5_2_an_offloaded_entry_is_never_younger_than_its_drive_ctimes",
     "                times += [float(off.get(\"mac_time\") or 0), day_start(entry)]",
     "                times = [float(off.get(\"mac_time\") or 0), day_start(entry)]"),
    ("TestRound5.test_offload_moves_staging_to_the_drive_and_waits_7_days_there",
     "                times += [float(off.get(\"mac_time\") or 0), day_start(entry)]",
     "                times = [float(off.get(\"mac_time\") or 0), day_start(entry)]"),
    ("TestRound6.test_N5_1_a_trashed_pyc_needs_a_real_header_and_data_behind_one_is_flagged",
     "    return (len(head) == 17 and any(lo <= magic <= hi for lo, hi in PYC_MAGIC)",
     "    return (len(head) == 17 and True"),
    ("TestRound6.test_N5_1_a_trashed_pyc_needs_a_real_header_and_data_behind_one_is_flagged",
     "            and int.from_bytes(head[4:8], \"little\") in PYC_FLAGS and head[16] in PYC_CODE)",
     "            and head[16] in PYC_CODE)"),
    ("TestRound6.test_N5_1_a_trashed_pyc_needs_a_real_header_and_data_behind_one_is_flagged",
     "            and int.from_bytes(head[4:8], \"little\") in PYC_FLAGS and head[16] in PYC_CODE)",
     "            and int.from_bytes(head[4:8], \"little\") in PYC_FLAGS)"),
    ("TestRound6.test_N5_1_a_trashed_pyc_needs_a_real_header_and_data_behind_one_is_flagged",
     "            heads += [head[PYC_HEADER:], head[PYC_HEADER + 1:]]",
     "            pass"),
    ("TestRound6.test_N5_1_a_trashed_pyc_needs_a_real_header_and_data_behind_one_is_flagged",
     "              (b\"\\x89HDF\\r\\n\\x1a\\n\", \"HDF5\"), ", "              "),
    ("TestRound6.test_N5_3_the_never_cache_list_holds_in_trash_cache_and_in_purge",
     "    kept = never_hits(cfg, wt, reasons)            # the installed never-cache list (V4 N5-3)\n    if kept:",
     "    kept = never_hits(cfg, wt, reasons)            # the installed never-cache list (V4 N5-3)\n    if False:"),
    ("TestRound6.test_N5_3_the_never_cache_list_holds_in_trash_cache_and_in_purge",
     "    if kept:\n        return \"never-cache list: %s\"",
     "    if False:\n        return \"never-cache list: %s\""),
    ("TestRound6.test_N5_3_the_never_cache_list_holds_in_trash_cache_and_in_purge",
     "    except Refused as e:\n        return str(e)\n    if kept:",
     "    except Refused as e:\n        kept = []\n    if kept:"),
    ("TestRound6.test_N5_4_restore_makes_only_python_links_into_the_venv_or_a_system_python",
     "                and (strictly_under(aim, origin) or any(under(aim, s) for s in system_pythons(cfg)))):",
     "                and True):"),
    ("TestSelftest.test_SELFTEST_1_a_sudo_selftest_keeps_its_root_state_in_ROOT_STATE_and_removes_it",
     "dir=ROOT_STATE if sudo else base)",
     "dir=base)"),
    ("TestSelftest.test_SELFTEST_1_a_sudo_selftest_keeps_its_root_state_in_ROOT_STATE_and_removes_it",
     "            as_uid(root_uid, lambda: shutil.rmtree(scratch_root, ignore_errors=True))",
     "            pass"),
    ("TestSelftest.test_SELFTEST_1_a_setup_failure_is_a_FAIL_line_and_a_non_zero_exit",
     "            raise SetupFailed()",
     "            raise"),
    ("TestSelftest.test_SELFTEST_1_a_setup_failure_is_a_FAIL_line_and_a_non_zero_exit",
     "    except Exception as e:   # noqa: any other setup failure is a FAIL line too, never a bare exit\n"
     "        results.append((\"FAIL\", \"setup\", \"%s: %s\" % (type(e).__name__, e)))\n",
     ""),
    ("TestRound6.test_N6_1_a_real_header_under_another_name_is_no_pyc",
     '        if len(parts) >= 2 and parts[-2] == "__pycache__" and parts[-1].endswith(".pyc"):',
     '        if len(parts) >= 2 and parts[-2] == "__pycache__":'),
    ("TestRound6.test_N5_4_restore_makes_only_python_links_into_the_venv_or_a_system_python",
     "                and VENV_PYTHON.match(os.path.relpath(q, origin))",
     "                and True"),
    ("TestRound5.test_offload_moves_staging_to_the_drive_and_waits_7_days_there",
     "                if cfg.free(cfg.drive) - size < cfg.drive_floor:",
     "                if False:"),
    ("TestRound5.test_offload_moves_staging_to_the_drive_and_waits_7_days_there",
     "                shutil.copyfile(q, os.path.join(dest, rel))",
     "                shutil.copy2(q, os.path.join(dest, rel))"),
    ("TestRound5.test_offload_never_overwrites_and_leaves_one_listed_entry_when_stopped",
     "        if theirs != whole:\n            raise Refused(",
     "        if False:\n            raise Refused("),
    ("TestRound5.test_offload_never_overwrites_and_leaves_one_listed_entry_when_stopped",
     "    if got != whole:\n        clear_and_remove(tmp)",
     "    if False:\n        clear_and_remove(tmp)"),
    ("TestRound5.test_offload_never_overwrites_and_leaves_one_listed_entry_when_stopped",
     "                if n.startswith(\".\") or (day, n) in seen:",
     "                if n.startswith(\".\"):"),
    ("TestRound5.test_offload_runs_once_and_waits_for_the_global_lock",
     "                with Lock(cfg):\n                    try:\n                        how = offload_one(cfg, e)",
     "                if True:\n                    try:\n                        how = offload_one(cfg, e)"),
    ("TestRound5.test_offload_runs_once_and_waits_for_the_global_lock",
     '    lk = Lock(cfg, "offload.lock", wait=False)', '    lk = Lock(cfg, "offload-%d.lock" % os.getpid() + str(time.time()), wait=False)'),
    ("TestRound5.test_purge_removes_a_real_cache_entry_after_7_days_wherever_it_sits",
     "        for entry, meta in trash_entries(cfg, drive=drive_ok):",
     "        for entry, meta in trash_entries(cfg, drive=drive_ok, staging=False):"),
    ("TestRound5.test_a_cache_shape_wrapping_data_stays_unplaced",
     "    flags = data_flags(payload, held)\n    if flags:",
     "    flags = data_flags(payload, held)\n    if False:"),
    ("TestRound5.test_a_cache_shape_wrapping_data_stays_unplaced",
     "            if os.lstat(full).st_mtime > born(folder) + RECORD_SLACK:",
     "            if False:"),
    ("TestRound5.test_a_cache_shape_wrapping_data_stays_unplaced",
     '                if kind == "zip" and (rel.endswith(".whl") or "numpy" in parts[:-1]):',
     '                if kind == "zip":'),
    ("TestRound5.test_a_cache_shape_wrapping_data_stays_unplaced",
     '                if kind == "zip" and (rel.endswith(".whl") or "numpy" in parts[:-1]):',
     '                if False:'),
    ("TestRound5.test_a_cache_shape_wrapping_data_stays_unplaced",
     "                shape = table_shape(h)", "                shape = None"),
    ("TestRound5.test_a_cache_entry_matching_a_removed_register_row_stays_unplaced",
     "    for depth in (1, 2):", "    for depth in (2,):"),
    ("TestRound5.test_trash_cache_cli_prints_one_json_line",
     '        if cmd == "trash-cache" and len(args) in (3, 5) and args[1] == "--worktree" and (',
     '        if cmd == "trash-cache" and len(args) in (3, 5) and args[1] == "--wt" and ('),
    ("TestRound5.test_purge_removes_a_real_cache_entry_after_7_days_wherever_it_sits",
     "    caches = Caches(payload, payload=True)         # no git in the trash; every hash still checked",
     "    caches = Caches(payload)"),
    ("TestRound5.test_tightened_rule_in_the_trash_pycache_and_tampered_bytes",
     '            return pyc_ok(os.path.join(self.wt, rel), need_source=not self.payload) and "pyc"',
     '            return pyc_ok(os.path.join(self.wt, rel)) and "pyc"'),
    ("TestRound5.test_tightened_rule_in_the_trash_pycache_and_tampered_bytes",
     '    if len(head) < 4 or head[2:4] != b"\\r\\n":',
     '    if len(head) < 4:'),
    ("TestRound5.test_tightened_rule_in_the_trash_pycache_and_tampered_bytes",
     '            return rel in rec and not os.path.islink(full) and record_hash_of(full) == rec[rel] and "record"',
     '            return rel in rec and not os.path.islink(full) and "record"'),
    ("TestRound5.test_trash_cache_always_goes_to_staging_and_restores_from_either_place",
     '        if caches.accounted(os.path.relpath(os.path.join(path, rel), wt)) != "own":',
     '        if False:'),
    ("TestRound5.test_trash_cache_always_goes_to_staging_and_restores_from_either_place",
     "                    os.symlink(target, q)          # only venv's own python links (D54, N5-4)",
     "                    pass"),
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
            "TestStep8.test_S8_purge_removes_an_old_entry_whose_copies_are_good",
            "TestStep8.test_S8_tier_lowering_with_a_sealed_copy_is_the_directors",
            "TestStep8.test_S8_22_selftest_holds_the_root_checks_and_skips_them_as_a_user",
            "TestRound5.test_offload_job_runs_hourly_and_when_a_volume_mounts",
        }
        missing = []
        for cls in (TestStep5, TestStep8, TestFixRound, TestFixRound2, TestRound5, TestRound6,
                    TestSelftest):
            for name in dir(cls):
                tid = "%s.%s" % (cls.__name__, name)
                if name.startswith("test_") and tid not in covered and tid not in exempt:
                    missing.append(tid)
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
