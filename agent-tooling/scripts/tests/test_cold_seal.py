"""Tests for cold_seal.py (storage policy v5, Annex C step 4). Each test names the naive behaviour
it would catch.

A real 20 MB APFS disk image is attached for the class, so the volume and device checks run on a
real mounted volume, not a stub. Sealing with schg needs root, so the positive seal paths are
exercised with the user flag (uchg) through the same code; the CLI only ever uses schg.

Run: /usr/bin/python3 -m unittest agent-tooling.scripts.tests.test_cold_seal
"""
import hashlib
import importlib.util
import io
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock
import inspect
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "cold_seal.py"
spec = importlib.util.spec_from_file_location("cold_seal", SCRIPT)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)
spec2 = importlib.util.spec_from_file_location("dlc", HERE.parent / "data_locations_check.py")
dlc = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(dlc)

LATER = time.time() + 3 * 86400  # "now" for checks that are not about the 24 h rule


def sha(b):
    return hashlib.sha256(b).hexdigest()


def reg_row(**kw):
    r = {c: "" for c in dlc.COLUMNS}
    r.update({"dataset_id": "proj/ds", "project": "proj", "owner": "X", "what": "w",
              "class": "irreplaceable", "status": "present", "verified_at": "2026-11-29",
              "verified_how": "shasum -a 256 -c 2/2 OK", "updated_at": "2026-11-29 10:00",
              "bytes": "10"})
    r.update(kw)
    return r


class ImageCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cold-seal-test-"))
        img = os.path.join(cls.tmp, "vol.dmg")
        subprocess.run(["/usr/bin/hdiutil", "create", "-size", "20m", "-fs", "APFS", "-volname",
                        "ColdSealTest", img], check=True, capture_output=True)
        cls.mnt = os.path.join(cls.tmp, "mnt")
        os.mkdir(cls.mnt)
        att = plistlib.loads(subprocess.run(
            ["/usr/bin/hdiutil", "attach", "-nobrowse", "-mountpoint", cls.mnt, "-plist", img],
            check=True, capture_output=True).stdout)
        cls.dev = [e["dev-entry"] for e in att["system-entities"] if e.get("mount-point")][0]
        cls.uuid = cs.diskutil_info(cls.mnt)["VolumeUUID"]
        cls.datasets = os.path.join(cls.mnt, "datasets")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["/usr/bin/chflags", "-R", "nouchg", cls.mnt], capture_output=True)
        subprocess.run(["/usr/bin/hdiutil", "detach", "-force", cls.dev], capture_output=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def vol(self, **kw):
        d = {"volume": self.mnt, "uuid": self.uuid, "datasets": self.datasets, "allow_image": True}
        d.update(kw)
        return d

    def make_ds(self, name="ds", files=None, extra=None):
        """datasets/proj/<name>/{MANIFEST.sha256, data/...}; returns (seal_path, list entry)."""
        top = os.path.join(self.datasets, "proj", name)
        subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], capture_output=True)
        shutil.rmtree(top, ignore_errors=True)
        os.makedirs(os.path.join(top, "data"))
        files = files or {"a.txt": b"alpha\n", "b.txt": b"beta\n"}
        lines = []
        for n, b in files.items():
            with open(os.path.join(top, "data", n), "wb") as f:
                f.write(b)
            lines.append("%s  %s\n" % (sha(b), n))
        man = "".join(lines).encode()
        with open(os.path.join(top, "MANIFEST.sha256"), "wb") as f:
            f.write(man)
        for n, b in (extra or {}).items():
            with open(os.path.join(top, n), "wb") as f:
                f.write(b)
        entry = {"dataset_id": "proj/" + name, "seal_path": top, "manifest": "MANIFEST.sha256",
                 "manifest_base": "data", "manifest_sha256": sha(man), "closed_by": "WDR-00",
                 "closed_on": "2026-12-01"}
        return top, entry

    def rows_for(self, entry, other_hash="same", **kw):
        msha = entry["manifest_sha256"]
        other = {"same": msha, "prefix": msha[:16] + "…", "none": "", "diff": "0" * 64}[other_hash]
        return [reg_row(dataset_id=entry["dataset_id"], location="drive", path=entry["seal_path"],
                        sha256_manifest="MANIFEST.sha256", **kw),
                reg_row(dataset_id=entry["dataset_id"], location="hague",
                        path="/srv/x/" + entry["dataset_id"], sha256_manifest="sha " + other, **kw)]

    def check(self, entry, rows, **kw):
        args = dict(self.vol(), now=LATER, writers=lambda top: [])
        args.update(kw)
        return cs.check_entry(entry, rows, **args)


class TestManifestAndRegister(ImageCase):
    def test_good_entry_passes(self):
        _, e = self.make_ds()
        r = self.check(e, self.rows_for(e))
        self.assertEqual(r["files"], 2)

    def test_seal_data_folder_with_manifest_beside_it(self):
        # the common layout: MANIFEST.sha256 + PROVENANCE.md beside data/; only data/ is sealed
        top, e = self.make_ds(extra={"PROVENANCE.md": b"p"})
        e.update(seal_path=os.path.join(top, "data"), manifest="../MANIFEST.sha256",
                 manifest_base=".")
        rows = self.rows_for(e)
        rows[0]["path"] = e["seal_path"]
        self.assertEqual(self.check(e, rows)["files"], 2)

    def test_row_on_the_folder_above_the_seal_is_accepted_with_a_note(self):
        top, e = self.make_ds()
        e.update(seal_path=os.path.join(top, "data"), manifest="../MANIFEST.sha256",
                 manifest_base=".")
        rows = self.rows_for(e)
        rows[0]["path"] = top + "/"  # the drive row registers the folder above data/
        r = self.check(e, rows)
        self.assertTrue(any("must become" in n for n in r["notes"]), r["notes"])

    def test_manifest_outside_dataset_folder_refused(self):
        top, e = self.make_ds()
        other, _ = self.make_ds("other")
        e["manifest"] = "../other/MANIFEST.sha256"
        with self.assertRaisesRegex(cs.Refused, "outside the dataset folder"):
            self.check(e, self.rows_for(e))

    def test_prefix_hash_on_other_row_counts(self):
        _, e = self.make_ds()
        self.check(e, self.rows_for(e, "prefix"))

    def test_manifest_hash_differs_from_other_row_refused(self):
        # naive: seals because the bytes match the manifest in the folder (H6)
        _, e = self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "differs"):
            self.check(e, self.rows_for(e, "diff"))

    def test_no_comparable_hash_refused(self):
        _, e = self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "no other counting row"):
            self.check(e, self.rows_for(e, "none"))

    def test_list_hash_differs_from_manifest_refused(self):
        _, e = self.make_ds()
        rows = self.rows_for(e)
        e["manifest_sha256"] = "1" * 64
        with self.assertRaisesRegex(cs.Refused, "the list says"):
            self.check(e, rows)

    def test_not_irreplaceable_refused(self):
        _, e = self.make_ds()
        rows = self.rows_for(e)
        rows[1]["class"] = "derived"
        with self.assertRaisesRegex(cs.Refused, "D21"):
            self.check(e, rows)

    def test_paper_output_is_sealable_unknown_is_not(self):
        # D49-1, D50(b); naive (c6c764e): only class irreplaceable could ever be sealed, so the
        # gate asked paper-output for a seal no tool could make
        _, e = self.make_ds()
        rows = self.rows_for(e)
        for r in rows:
            r["class"] = "paper-output"
        self.check(e, rows)                                             # no Refused
        rows[1]["class"] = "irreplaceable"
        self.check(e, rows)                                             # mixed nr classes: fine
        rows[1]["class"] = "input"
        with self.assertRaisesRegex(cs.Refused, "D21"):
            self.check(e, rows)

    def test_no_drive_row_refused(self):
        _, e = self.make_ds()
        rows = self.rows_for(e)[1:]
        with self.assertRaisesRegex(cs.Refused, "no present drive row"):
            self.check(e, rows)

    def test_director_confirmation_required(self):
        _, e = self.make_ds()
        e["closed_on"] = ""
        with self.assertRaisesRegex(cs.Refused, "not confirmed"):
            self.check(e, self.rows_for(e))


class TestContents(ImageCase):
    def test_unlisted_file_refused(self):
        # naive: verifies the manifest's files and seals the extra one unchecked (P026)
        _, e = self.make_ds(extra={"notes.txt": b"x"})
        with self.assertRaisesRegex(cs.Refused, "not in the manifest"):
            self.check(e, self.rows_for(e))

    def test_bytes_differ_refused(self):
        top, e = self.make_ds()
        with open(os.path.join(top, "data", "a.txt"), "wb") as f:
            f.write(b"ALPHA\n")
        with self.assertRaisesRegex(cs.Refused, "bytes differ"):
            self.check(e, self.rows_for(e))

    def test_missing_listed_file_refused(self):
        top, e = self.make_ds()
        os.unlink(os.path.join(top, "data", "b.txt"))
        with self.assertRaisesRegex(cs.Refused, "listed but missing"):
            self.check(e, self.rows_for(e))

    def test_recent_change_refused(self):
        # naive: seals a folder a job finished writing a minute ago
        _, e = self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "last 24 h"):
            self.check(e, self.rows_for(e), now=time.time())

    def test_open_writer_refused(self):
        _, e = self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "open for writing"):
            self.check(e, self.rows_for(e), writers=lambda top: [top + "/data/a.txt (pid 1)"])

    def test_lsof_sees_a_real_writer(self):
        top, _ = self.make_ds()
        with open(os.path.join(top, "data", "a.txt"), "ab"):
            found = cs.open_writers(top)
        self.assertTrue(any("a.txt" in f for f in found), found)
        self.assertEqual(cs.open_writers(top), [])


class TestPaths(ImageCase):
    def test_outside_datasets_refused(self):
        top = os.path.join(self.mnt, "elsewhere", "x")
        os.makedirs(top, exist_ok=True)
        with self.assertRaisesRegex(cs.Refused, "not a dataset folder"):
            cs.check_seal_path(top, **self.vol())

    def test_project_folder_itself_refused(self):
        self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "not a dataset folder"):
            cs.check_seal_path(os.path.join(self.datasets, "proj"), **self.vol())

    def test_dotdot_escape_refused(self):
        self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "not a dataset folder"):
            cs.check_seal_path(self.datasets + "/proj/../../elsewhere", **self.vol())

    def test_symlink_entry_refused(self):
        # naive: realpath() is followed and the target, anywhere on the disk, gets sealed
        top, _ = self.make_ds()
        link = os.path.join(self.datasets, "proj", "link")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(top, link)
        with self.assertRaisesRegex(cs.Refused, "symlink"):
            cs.check_seal_path(link, **self.vol())

    def test_contains_symlink_refused(self):
        top, e = self.make_ds()
        os.symlink("/etc/hosts", os.path.join(top, "data", "c"))
        with self.assertRaisesRegex(cs.Refused, "symlink"):
            self.check(e, self.rows_for(e))

    def test_plain_folder_on_internal_disk_refused_by_volume_check(self):
        # naive: trusts that a path under /Volumes/<name> is that volume; here even the UUID
        # reader is made to answer "right", and the device check must still refuse
        fake = os.path.realpath(tempfile.mkdtemp(prefix="Volumes-Research-"))
        try:
            os.makedirs(os.path.join(fake, "datasets", "proj", "ds"))
            with self.assertRaisesRegex(cs.Refused, "plain folder|internal disk"):
                cs.check_seal_path(os.path.join(fake, "datasets", "proj", "ds"),
                                   volume=fake, uuid="U", info_reader=lambda v: {"VolumeUUID": "U"},
                                   datasets=os.path.join(fake, "datasets"))
        finally:
            shutil.rmtree(fake)

    def test_plain_subfolder_of_another_volume_refused(self):
        # a folder that is not a mount point, on an external device: only the mount check
        # catches it (the internal-disk check does not)
        sub = os.path.join(self.mnt, "not-a-volume")
        os.makedirs(os.path.join(sub, "datasets", "proj", "ds"), exist_ok=True)
        with self.assertRaisesRegex(cs.Refused, "plain folder"):
            cs.check_seal_path(os.path.join(sub, "datasets", "proj", "ds"), volume=sub,
                               uuid=self.uuid, datasets=os.path.join(sub, "datasets"),
                               allow_image=True)

    def test_wrong_uuid_refused(self):
        self.make_ds()
        with self.assertRaisesRegex(cs.Refused, "UUID"):
            cs.check_seal_path(os.path.join(self.datasets, "proj", "ds"),
                               **self.vol(uuid="00000000-0000-0000-0000-000000000000"))

    def test_unmounted_volume_cannot_verify(self):
        with self.assertRaisesRegex(cs.Refused, "not mounted"):
            cs.check_volume(volume="/Volumes/does-not-exist-cold-seal", uuid="U")


class TestProofAtDeleteTime(ImageCase):
    def test_row_marked_sealed_without_flag_does_not_count(self):
        # naive: counts keep_register=sealed from the register as a sealed copy
        top, e = self.make_ds()
        rows = self.rows_for(e, keep_register="sealed")
        ok, why = cs.seal_proven(top, **self.vol())
        self.assertFalse(ok)
        self.assertIn("no seal flag", why)
        items = cs.unsealed(rows, today="2026-12-06",
                            proven=lambda p: cs.seal_proven(p, **self.vol()))
        self.assertEqual([i[0] for i in items], [e["dataset_id"]])
        self.assertIn("marked sealed, not proven", items[0][3])

    def test_unsealed_lists_paper_output_too(self):
        # D49-1; naive: the unsealed list showed class irreplaceable only
        top, e = self.make_ds()
        rows = self.rows_for(e)
        for r in rows:
            r["class"] = "paper-output"
        items = cs.unsealed(rows, today="2026-12-06",
                            proven=lambda p: cs.seal_proven(p, **self.vol()))
        self.assertEqual([i[0] for i in items], [e["dataset_id"]])

    def test_flag_on_folder_but_not_inside_does_not_count(self):
        top, _ = self.make_ds()
        os.chflags(top, os.lstat(top).st_flags | stat.UF_IMMUTABLE)
        try:
            ok, why = cs.seal_proven(top, flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertFalse(ok)
            self.assertIn("not sealed:", why)
        finally:
            os.chflags(top, os.lstat(top).st_flags & ~stat.UF_IMMUTABLE)

    def test_apply_then_proven(self):
        # the seal code path, with the user flag in place of schg (schg needs root)
        top, e = self.make_ds("ds2")
        cs.apply_seal(top, flag=stat.UF_IMMUTABLE)
        try:
            ok, why = cs.seal_proven(top, flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertTrue(ok, why)
            rows = self.rows_for(e, keep_register="sealed")
            items = cs.unsealed(rows, today="2026-12-06", proven=lambda p: cs.seal_proven(
                p, flag=stat.UF_IMMUTABLE, **self.vol()))
            self.assertEqual(items, [])
        finally:
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], check=True)

    def test_stray_flag_and_gone_path_listed(self):
        top, e = self.make_ds("ds3")
        os.chflags(top, os.lstat(top).st_flags | stat.UF_IMMUTABLE)
        try:
            rows = [reg_row(location="drive", keep_register="sealed",
                            path=os.path.join(self.datasets, "proj", "renamed-away"))]
            gone, stray = cs.stray_flags(rows, datasets=self.datasets, flag=stat.UF_IMMUTABLE)
            self.assertEqual(gone, [os.path.join(self.datasets, "proj", "renamed-away")])
            self.assertEqual(stray, [top])
        finally:
            os.chflags(top, os.lstat(top).st_flags & ~stat.UF_IMMUTABLE)


def flag_tree(top, flag=stat.UF_IMMUTABLE):
    for d, dirs, files in os.walk(top):
        for n in dirs + files:
            q = os.path.join(d, n)
            os.lchflags(q, os.lstat(q).st_flags | flag)
    os.lchflags(top, os.lstat(top).st_flags | flag)


class TestReviewFixes(ImageCase):
    """Panel review of 2930b6b (S1-S6, M1-M7): each test fails on the code it names."""

    def test_unreadable_folder_refused_not_skipped(self):
        # S1 naive: os.walk without onerror skips the folder and its unlisted file
        top, e = self.make_ds("ds-locked")
        locked = os.path.join(top, "data", "locked")
        os.mkdir(locked)
        with open(os.path.join(locked, "hidden.txt"), "w") as f:
            f.write("x")
        os.chmod(locked, 0)
        try:
            with self.assertRaises(OSError):
                self.check(e, self.rows_for(e))
            ok, _, _ = cs.run_checks([e], self.rows_for(e), now=cs.time.time() + 3 * 86400,
                                     writers=lambda t: [], proven=lambda p: (False, ""),
                                     **self.vol())
            self.assertEqual(ok, [])
            with self.assertRaises(OSError):
                cs.apply_seal(top, flag=stat.UF_IMMUTABLE)
        finally:
            os.lchflags(locked, os.lstat(locked).st_flags & ~stat.UF_IMMUTABLE)
            os.chmod(locked, 0o755)
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], capture_output=True)

    def test_unreadable_folder_is_not_proven(self):
        top, _ = self.make_ds("ds-locked2")
        locked = os.path.join(top, "data", "locked")
        os.mkdir(locked)
        with open(os.path.join(locked, "f"), "w") as f:
            f.write("x")
        flag_tree(top)
        os.lchflags(locked, os.lstat(locked).st_flags & ~stat.UF_IMMUTABLE)
        os.chmod(locked, 0)
        os.lchflags(locked, os.lstat(locked).st_flags | stat.UF_IMMUTABLE)
        try:
            ok, why = cs.seal_proven(top, flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertFalse(ok)
            self.assertIn("cannot read", why)
        finally:
            os.lchflags(locked, os.lstat(locked).st_flags & ~stat.UF_IMMUTABLE)
            os.chmod(locked, 0o755)
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], capture_output=True)

    def test_entry_on_another_device_refused(self):
        # S5 naive: only the top folder's device is compared. A normal user cannot mount inside
        # the volume (hdiutil: Permission denied), so the per-entry comparison is tested by
        # telling the check the top folder is on another device than its entries.
        top, e = self.make_ds("ds-mount")
        e = dict(e, _datasets=self.datasets)
        with self.assertRaisesRegex(cs.Refused, "another file system"):
            cs.check_contents(e, now=LATER, writers=None, dev=os.lstat(top).st_dev + 1)

    def test_disk_image_refused_without_test_hook(self):
        # S6 naive: the UUID alone identifies the drive
        with self.assertRaisesRegex(cs.Refused, "disk image"):
            cs.check_volume(volume=self.mnt, uuid=self.uuid)

    def test_volume_properties_checked(self):
        good_vol = {"VolumeUUID": "V", "BusProtocol": "USB", "Internal": False,
                    "Encryption": True, "APFSPhysicalStores": [{"APFSPhysicalStore": "diskS"}]}  # pragma: allowlist secret
        good_store = {"DiskUUID": "S", "BusProtocol": "USB"}

        def reader(vol, store):
            return lambda w: store if w == "diskS" else vol

        args = dict(volume=self.mnt, uuid="V", store_uuid="S")
        self.assertTrue(cs.check_volume(info_reader=reader(good_vol, good_store), **args))
        for change, msg in (({"Internal": True}, "external encrypted"),
                            ({"Encryption": False}, "external encrypted"),
                            ({"BusProtocol": "Disk Image"}, "disk image"),
                            ({"APFSPhysicalStores": []}, "physical stores")):  # pragma: allowlist secret
            with self.assertRaisesRegex(cs.Refused, msg):
                cs.check_volume(info_reader=reader(dict(good_vol, **change), good_store), **args)
        with self.assertRaisesRegex(cs.Refused, "physical store"):
            cs.check_volume(info_reader=reader(good_vol, dict(good_store, DiskUUID="X")), **args)

    def test_manifest_read_once(self):
        # S2 naive: hash the manifest, then open it again to parse (it can change in between)
        top, e = self.make_ds("ds-once")
        man = os.path.join(top, "MANIFEST.sha256")
        real_open, opened = os.open, []

        def counting_open(path, *a, **k):
            opened.append(os.path.normpath(path) if isinstance(path, str) else path)
            return real_open(path, *a, **k)

        with mock.patch.object(cs.os, "open", side_effect=counting_open):
            self.check(e, self.rows_for(e))
        self.assertEqual(opened.count(man), 1, opened)

    def test_list_read_once(self):
        # S2 naive: hash the list's bytes, then re-read the file to parse it
        with tempfile.TemporaryDirectory() as home:
            d = os.path.join(home, "agent", "notes", "storage-policy", "seal-lists")
            os.makedirs(d)
            lp = os.path.join(d, "b.tsv")
            with open(lp, "w") as f:
                f.write("\t".join(cs.LIST_COLUMNS) + "\n" + "\t".join("x" * 7) + "\n")
            real_open, calls = open, []

            def counting(path, *a, **k):
                calls.append(path)
                return real_open(path, *a, **k)

            with mock.patch("builtins.open", side_effect=counting):
                _, digest, rows = cs.load_list("b", home)
            self.assertEqual(calls.count(lp), 1)
            self.assertEqual(len(rows), 1)

    def test_proven_needs_dataset_structure(self):
        # S4 naive: any flagged folder anywhere proves the seal
        out = os.path.join(self.mnt, "elsewhere2", "x")
        os.makedirs(out, exist_ok=True)
        flag_tree(out)
        proj = os.path.join(self.datasets, "projF")
        os.makedirs(proj, exist_ok=True)
        f = os.path.join(self.datasets, "projF", "file")
        with open(f, "w") as h:
            h.write("x")
        try:
            for p in (out, proj, f):
                os.lchflags(p, os.lstat(p).st_flags | stat.UF_IMMUTABLE)
                ok, why = cs.seal_proven(p, flag=stat.UF_IMMUTABLE, **self.vol())
                self.assertFalse(ok, p)
        finally:
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", out, proj], capture_output=True)

    def test_content_proven_ties_the_hash(self):
        # S4: a flagged folder with other content is not proven for the expected manifest
        top, e = self.make_ds("ds-content")
        data = os.path.join(top, "data")
        flag_tree(data)
        try:
            ok, why = cs.content_proven(data, "../MANIFEST.sha256", e["manifest_sha256"],
                                        flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertTrue(ok, why)
            ok, why = cs.content_proven(data, "../MANIFEST.sha256", "0" * 64,
                                        flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertFalse(ok)
            self.assertIn("manifest sha256", why)
        finally:
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], capture_output=True)

    def test_hard_link_refused(self):
        top, e = self.make_ds("ds-hl")
        os.link(os.path.join(top, "data", "a.txt"), os.path.join(top, "a-link"))
        with self.assertRaisesRegex(cs.Refused, "hard-linked"):
            self.check(e, self.rows_for(e))

    def test_swapped_parent_refused_and_nothing_outside_flagged(self):
        # S3 naive: root follows a path string; a parent swapped for a symlink redirects it
        top, e = self.make_ds("ds-swap")
        data = os.path.join(top, "data")
        ident = (os.lstat(data).st_dev, os.lstat(data).st_ino)
        decoy = os.path.join(self.mnt, "decoy", "data")
        os.makedirs(decoy, exist_ok=True)
        victim = os.path.join(decoy, "victim.txt")
        with open(victim, "w") as f:
            f.write("v")
        os.rename(top, top + "-real")
        os.symlink(os.path.dirname(decoy), top)
        try:
            with self.assertRaisesRegex(cs.Refused, "not the folder that was checked"):
                cs.apply_seal(data, flag=stat.UF_IMMUTABLE, expect=ident)
            self.assertFalse(os.lstat(victim).st_flags & stat.UF_IMMUTABLE)
            self.assertFalse(os.lstat(decoy).st_flags & stat.UF_IMMUTABLE)
        finally:
            os.unlink(top)
            os.rename(top + "-real", top)

    def test_apply_flags_top_first_and_everything(self):
        top, _ = self.make_ds("ds-apply")
        os.makedirs(os.path.join(top, "data", "d1", "d2"))
        with open(os.path.join(top, "data", "d1", "d2", "deep"), "w") as f:
            f.write("x")
        try:
            cs.apply_seal(top, flag=stat.UF_IMMUTABLE,
                          expect=(os.lstat(top).st_dev, os.lstat(top).st_ino))
            ok, why = cs.seal_proven(top, flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertTrue(ok, why)
        finally:
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], check=True)

    def test_verify_after_seal_catches_a_change_before_the_seal(self):
        # S2 naive: the receipt reports the earlier check, not the frozen tree
        top, e = self.make_ds("ds-verify")
        r = self.check(e, self.rows_for(e))
        with open(os.path.join(top, "data", "a.txt"), "wb") as f:
            f.write(b"changed\n")
        cs.apply_seal(top, flag=stat.UF_IMMUTABLE, expect=(r["dev"], r["ino"]))
        try:
            ok, why = cs.verify_after_seal(r, flag=stat.UF_IMMUTABLE, **self.vol())
            self.assertFalse(ok)
            self.assertIn("content changed", why)
        finally:
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", top], check=True)

    def test_stray_flag_found_below_level_two(self):
        # cr-5 naive: only datasets/<project>/<name> is scanned; batch-1 sealed data/ below it
        top, _ = self.make_ds("ds-stray3")
        data = os.path.join(top, "data")
        os.lchflags(data, os.lstat(data).st_flags | stat.UF_IMMUTABLE)
        try:
            _, stray = cs.stray_flags([], datasets=self.datasets, flag=stat.UF_IMMUTABLE)
            self.assertIn(data, stray)
            rows = [reg_row(location="drive", keep_register="sealed", path=data)]
            _, stray = cs.stray_flags(rows, datasets=self.datasets, flag=stat.UF_IMMUTABLE)
            self.assertNotIn(data, stray)
        finally:
            os.lchflags(data, os.lstat(data).st_flags & ~stat.UF_IMMUTABLE)

    def test_drive_row_hash_mismatch_refused(self):
        _, e = self.make_ds("ds-drv")
        rows = self.rows_for(e)
        rows[0]["sha256_manifest"] = "sha " + "0" * 64
        with self.assertRaisesRegex(cs.Refused, "drive row states"):
            self.check(e, rows)

    def test_trailing_whitespace_in_list_refused(self):
        _, e = self.make_ds("ds-ws")
        e["seal_path"] += " "
        with self.assertRaisesRegex(cs.Refused, "whitespace"):
            self.check(e, self.rows_for(e))

    def test_lsof_finds_writer_on_spaced_name_and_failure_refuses(self):
        top, e = self.make_ds("ds-lsof", files={"a b é.txt": b"x\n"})
        with open(os.path.join(top, "data", "a b é.txt"), "ab"):
            self.assertTrue(cs.open_writers(top))
        fake = subprocess.CompletedProcess([], 2, stdout="", stderr="boom")
        with mock.patch.object(cs.subprocess, "run", return_value=fake):
            with self.assertRaisesRegex(cs.Refused, "cannot list open files"):
                cs.open_writers(top)


class TestSealFlow(unittest.TestCase):
    """M1/M2: the seal branch, without root: apply and verify are injected."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.rp = os.path.join(self.d, "r.jsonl")
        self.ok = [{"dataset_id": "p/a", "seal_path": "/x/a", "manifest_sha256": "m" * 64,
                    "files": 1, "bytes": 1, "notes": [], "dev": 1, "ino": 2},
                   {"dataset_id": "p/b", "seal_path": "/x/b", "manifest_sha256": "m" * 64,
                    "files": 1, "bytes": 1, "notes": [], "dev": 1, "ino": 3}]
        self.digest = "0123456789abcdef" + "0" * 48
        self.applied = []

    def tearDown(self):
        shutil.rmtree(self.d)

    def flow(self, typed, refused=(), apply=None, verify=None):
        apply = apply or (lambda r: self.applied.append(r["dataset_id"]))
        verify = verify or (lambda r: (True, ""))
        return cs.seal_flow(self.ok, list(refused), self.digest, typed, "b", self.rp,
                            apply, verify, out=lambda *a: None)

    def receipts(self):
        with open(self.rp) as f:
            return [json.loads(x) for x in f]

    def test_wrong_or_short_digest_seals_nothing(self):
        self.assertEqual(self.flow("01234567"), 1)   # the old 8 characters are not enough
        self.assertEqual(self.applied, [])
        self.assertFalse(os.path.exists(self.rp))

    def test_digest_spaces_and_case_ignored(self):
        self.assertEqual(self.flow("0123 4567 89AB CDEF\n"), 0)
        self.assertEqual(self.applied, ["p/a", "p/b"])
        ev = [(x["dataset_id"], x["event"]) for x in self.receipts()]
        self.assertEqual(ev, [("p/a", "start"), ("p/a", "done"), ("p/b", "start"), ("p/b", "done")])
        self.assertTrue(all(x["sealed"] for x in self.receipts() if x["event"] == "done"))

    def test_partial_refusal_exits_one(self):
        self.assertEqual(self.flow("0123456789abcdef", refused=[("p/c", "/x/c", "no")]), 1)

    def test_failure_on_first_entry_still_receipted_and_second_attempted(self):
        def apply(r):
            if r["dataset_id"] == "p/a":
                raise OSError("disk went away")
            self.applied.append(r["dataset_id"])
        self.assertEqual(self.flow("0123456789abcdef", apply=apply), 1)
        self.assertEqual(self.applied, ["p/b"])
        done = [x for x in self.receipts() if x["event"] == "done"]
        self.assertEqual([(x["dataset_id"], x["sealed"]) for x in done],
                         [("p/a", False), ("p/b", True)])
        self.assertIn("disk went away", done[0]["why"])

    def test_failed_verify_is_not_receipted_as_sealed(self):
        self.flow("0123456789abcdef", verify=lambda r: (False, "content changed"))
        self.assertFalse(any(x.get("sealed") for x in self.receipts()))

    def test_already_sealed_is_reported_not_rechecked(self):
        ok, refused, already = cs.run_checks([{"dataset_id": "p/a", "seal_path": "/x/a"}], [],
                                             proven=lambda p: (True, ""))
        self.assertEqual((ok, refused, [e["dataset_id"] for e in already]), ([], [], ["p/a"]))


class TestParsingAndOutput(unittest.TestCase):
    def test_seal_flag_pinned(self):
        # M6 naive: SEAL_FLAG = UF_IMMUTABLE survives every test that passes uchg explicitly
        self.assertEqual(cs.SEAL_FLAG, stat.SF_IMMUTABLE)
        for fn in (cs.seal_proven, cs.content_proven, cs.apply_seal, cs.verify_after_seal,
                   cs.stray_flags):
            self.assertEqual(inspect.signature(fn).parameters["flag"].default, stat.SF_IMMUTABLE)

    def test_counting_matches_checker(self):
        # M5 naive: present + verified_at counts, even if verified by size only
        cases = [reg_row(), reg_row(verified_how="size matches"), reg_row(verified_at=""),
                 reg_row(status="deleted"), reg_row(location="toolforge", keep_register="no"),
                 reg_row(location="toolforge", keep_register="yes"),
                 reg_row(verified_how="rsync -a --checksum src dst")]
        for r in cases:
            self.assertEqual(cs.counting(r), dlc.counts(r), r)
        self.assertEqual(cs.BYTE_CHECK.pattern, dlc.BYTE_CHECK.pattern)

    def test_a_toolforge_row_never_counts(self):
        # E2775 (main 6bcfcab), naive (e134370): keep_register=yes made a toolforge row a copy
        for keep in ("yes", "no", ""):
            self.assertFalse(cs.counting(reg_row(location="toolforge", keep_register=keep)), keep)
        self.assertTrue(cs.counting(reg_row()))

    def test_list_header_must_be_exact(self):
        good = "\t".join(cs.LIST_COLUMNS) + "\n"
        cs.parse_tsv(good.encode(), "l", cs.LIST_COLUMNS)
        with self.assertRaisesRegex(cs.Refused, "header"):
            cs.parse_tsv((good.rstrip("\n") + "\textra\n").encode(), "l", cs.LIST_COLUMNS)
        with self.assertRaisesRegex(cs.Refused, "extra fields"):
            cs.parse_tsv((good + "\t".join("x" * 8) + "\n").encode(), "l", cs.LIST_COLUMNS)

    def test_manifest_duplicate_and_escaped_lines_refused(self):
        h = "a" * 64
        with self.assertRaisesRegex(cs.Refused, "twice"):
            cs.parse_manifest(("%s  x\n%s  ./x\n" % (h, "b" * 64)).encode())
        with self.assertRaisesRegex(cs.Refused, "escaped"):
            cs.parse_manifest(("\\%s  a\\nb\n" % h).encode())

    def test_hex_run_ignores_embedded_and_refuses_overlong(self):
        self.assertEqual(cs.stated_hashes({"sha256_manifest": "MANIFEST v2, 54719bc2 ok"}),
                         ["54719bc2"])
        self.assertEqual(cs.stated_hashes({"sha256_manifest": "x54719bc2y"}), [])
        with self.assertRaisesRegex(cs.Refused, "unreadable"):
            cs.stated_hashes({"sha256_manifest": "a" * 128})

    def test_control_characters_not_printed_raw(self):
        # M4 naive: a file name with ESC repaints the operator's terminal before the prompt
        lines = []
        cs.report([], [("p/\x1b[2Jx", "/x/\x1b]0;t\x07", "bad \x1b[1A")], out=lines.append)
        self.assertNotIn("\x1b", "".join(lines))

    def test_bad_register_rows_do_not_crash(self):
        # cr-9 naive: a missing path column gives path=None and a TypeError traceback
        head = "\t".join(dlc.COLUMNS)
        bodies = ["drive\tshort", "\t".join(["x"] * (len(dlc.COLUMNS) + 2)),
                  "\t".join(reg_row(verified_at="2026-02-30")[c] for c in dlc.COLUMNS)]
        # a register without a path column: a present, sealed drive row has path None
        nopath = [c for c in dlc.COLUMNS if c != "path"]
        row = reg_row(location="drive", keep_register="sealed")
        raws = [("\t".join(nopath) + "\n" + "\t".join(row[c] for c in nopath) + "\n").encode()]
        for body in bodies:
            raws += [(head + "\n" + body + "\n").encode(), b"\xff\xfe" + head.encode()]
        for raw in raws:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "reg.tsv")
                with open(p, "wb") as f:
                    f.write(raw)
                with redirect_stdout(io.StringIO()), mock.patch(
                        "sys.stderr", new=io.StringIO()), mock.patch.object(
                        cs, "check_volume", side_effect=cs.Refused("not mounted")):
                    self.assertIn(cs.main(["unsealed", p]), (0, 2))

    def test_probe_and_tool_agree_on_the_drive(self):
        spec3 = importlib.util.spec_from_file_location("seal_probe", HERE.parent / "seal_probe.py")
        sp = importlib.util.module_from_spec(spec3)
        spec3.loader.exec_module(sp)
        self.assertEqual(sp.VOLUME_UUID, cs.VOLUME_UUID)


class TestUnsealedListIsNotAnError(unittest.TestCase):
    def test_list_prints_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "reg.tsv")
            with open(p, "w") as f:
                f.write("\t".join(dlc.COLUMNS) + "\n")
                f.write("\t".join(reg_row(location="drive", path="/Volumes/nope/x",
                                          keep_register="sealed")[c] for c in dlc.COLUMNS) + "\n")
            buf = io.StringIO()
            with redirect_stdout(buf), mock.patch.object(
                    cs, "check_volume", side_effect=cs.Refused("not mounted (test)")):
                rc = cs.main(["unsealed", p])
        self.assertEqual(rc, 0)
        self.assertIn("irreplaceable, not sealed: 1", buf.getvalue())

    def test_checker_raises_no_error_for_sealed_drive_row(self):
        rows = [reg_row(location="drive", path="/x", keep_register="sealed"),
                reg_row(location="hague", path="/y")]
        errors, _ = dlc.check(rows, dlc.parse_date("2026-12-06"), check_fs=False)
        self.assertFalse([e for e in errors if "keep_register" in e], errors)


class TestInvocation(unittest.TestCase):
    def run_script(self, script, args, cwd):
        return subprocess.run([str(script)] + args, cwd=cwd, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def test_bare_invocation_refused_with_usage(self):
        r = self.run_script(SCRIPT, [], cwd="/")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Usage:", r.stdout)

    def test_list_name_is_not_a_path(self):
        with self.assertRaises(cs.Refused):
            cs.seal_list_path("../../etc/x", "/nonexistent-home")

    def test_planted_module_is_not_imported(self):
        # naive: '#!/usr/bin/python3' puts the script's folder first on sys.path, so a planted
        # hashlib.py next to it runs (as root, under sudo). The control proves the plant works.
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "PLANTED-RAN")
            with open(os.path.join(d, "hashlib.py"), "w") as f:
                f.write("open(%r, 'w').write('x')\nraise SystemExit(9)\n" % marker)
            body = SCRIPT.read_text()
            for name, text in (("cold_seal.py", body),
                               ("naive.py", body.replace("#!/usr/bin/python3 -IS",
                                                         "#!/usr/bin/python3", 1))):
                p = os.path.join(d, name)
                with open(p, "w") as f:
                    f.write(text)
                os.chmod(p, 0o755)
            r = self.run_script(os.path.join(d, "cold_seal.py"), [], cwd=d)
            self.assertFalse(os.path.exists(marker), "planted module ran: " + r.stderr)
            self.assertEqual(r.returncode, 2)
            r = self.run_script(os.path.join(d, "naive.py"), [], cwd=d)
            self.assertTrue(os.path.exists(marker), "control: the plant did not run")


if __name__ == "__main__":
    unittest.main()
