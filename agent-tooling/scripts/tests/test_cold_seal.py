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
        cls.uuid = cs.diskutil_uuid(cls.mnt)
        cls.datasets = os.path.join(cls.mnt, "datasets")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["/usr/bin/chflags", "-R", "nouchg", cls.mnt], capture_output=True)
        subprocess.run(["/usr/bin/hdiutil", "detach", "-force", cls.dev], capture_output=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def vol(self, **kw):
        d = {"volume": self.mnt, "uuid": self.uuid, "datasets": self.datasets}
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
                                   volume=fake, uuid="U", uuid_reader=lambda v: "U",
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
                               uuid=self.uuid, datasets=os.path.join(sub, "datasets"))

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
        ok, why = cs.seal_proven(top, volume=self.mnt, uuid=self.uuid)
        self.assertFalse(ok)
        self.assertIn("no seal flag", why)
        items = cs.unsealed(rows, today="2026-12-06",
                            proven=lambda p: cs.seal_proven(p, volume=self.mnt, uuid=self.uuid))
        self.assertEqual([i[0] for i in items], [e["dataset_id"]])
        self.assertIn("marked sealed, not proven", items[0][3])

    def test_flag_on_folder_but_not_inside_does_not_count(self):
        top, _ = self.make_ds()
        os.chflags(top, os.lstat(top).st_flags | stat.UF_IMMUTABLE)
        try:
            ok, why = cs.seal_proven(top, flag=stat.UF_IMMUTABLE, volume=self.mnt, uuid=self.uuid)
            self.assertFalse(ok)
            self.assertIn("not sealed:", why)
        finally:
            os.chflags(top, os.lstat(top).st_flags & ~stat.UF_IMMUTABLE)

    def test_apply_then_proven(self):
        # the seal code path, with the user flag in place of schg (schg needs root)
        top, e = self.make_ds("ds2")
        cs.apply_seal(top, flag=stat.UF_IMMUTABLE)
        try:
            ok, why = cs.seal_proven(top, flag=stat.UF_IMMUTABLE, volume=self.mnt, uuid=self.uuid)
            self.assertTrue(ok, why)
            rows = self.rows_for(e, keep_register="sealed")
            items = cs.unsealed(rows, today="2026-12-06", proven=lambda p: cs.seal_proven(
                p, flag=stat.UF_IMMUTABLE, volume=self.mnt, uuid=self.uuid))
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


class TestUnsealedListIsNotAnError(unittest.TestCase):
    def test_list_prints_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "reg.tsv")
            with open(p, "w") as f:
                f.write("\t".join(dlc.COLUMNS) + "\n")
                f.write("\t".join(reg_row(location="drive", path="/Volumes/nope/x",
                                          keep_register="sealed")[c] for c in dlc.COLUMNS) + "\n")
            buf = io.StringIO()
            with redirect_stdout(buf):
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
                               ("naive.py", body.replace("#!/usr/bin/python3 -I",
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
