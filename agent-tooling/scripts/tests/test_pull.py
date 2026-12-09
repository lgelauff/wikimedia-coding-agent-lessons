"""Tests for hague_pull.py (storage policy v5, M5b; Annex C step 5b). Each test names the naive
behaviour it catches. hague is a local folder behind a stand-in transport that records every
remote call, so "hague untouched" is checked as: no write call, and the same bytes before and
after. The real rsync runs locally with the shipped argv (E3022: local source, local
destination, /bin/sh for the remote shell); ssh to hague itself is not tested here.

MutantControls: each guard removed must make its test fail (see test_custody).

Run: python3 -m unittest agent-tooling.scripts.tests.test_pull
"""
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
sys.path.insert(0, str(HERE))
import test_custody as tc  # noqa: E402  (the drive image, helpers, run_mutant)

PULL = HERE.parent / "hague_pull.py"
hp = tc.load(PULL, "hague_pull_under_test")


def setUpModule():
    tc.setUpModule()


def tearDownModule():
    tc.tearDownModule()


class FakeHague:
    """Stand-in for SshTransport: remote paths live under root. Records every call."""

    def __init__(self, root, corrupt=None, extra=None):
        self.root, self.corrupt, self.extra, self.calls = root, corrupt, extra, []

    def p(self, rp):
        return os.path.join(self.root, rp.lstrip("/"))

    def hashes(self, rp):
        self.calls.append(("hashes", rp))
        return tc.custody.manifest_of(self.p(rp))[0]

    def is_dir(self, rp):
        self.calls.append(("is_dir", rp))
        return os.path.isdir(self.p(rp))

    def exists(self, rp):
        self.calls.append(("exists", rp))
        return os.path.lexists(self.p(rp))

    def fetch(self, rp, rels, transit, single):
        self.calls.append(("fetch", rp))
        os.mkdir(transit)
        for rel in rels:
            src = self.p(rp) if single else os.path.join(self.p(rp), rel)
            dst = os.path.join(transit, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
            if rel == self.corrupt:
                with open(dst, "ab") as f:
                    f.write(b"!")
        if self.extra:
            Path(transit, self.extra).write_bytes(b"not in the plan")

    def put(self, local, rels, rtransit, single):
        self.calls.append(("put", rtransit))
        os.makedirs(self.p(rtransit))
        for rel in rels:
            src = local if single else os.path.join(local, rel)
            dst = os.path.join(self.p(rtransit), rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
            if rel == self.corrupt:
                with open(dst, "ab") as f:
                    f.write(b"!")

    def rename(self, a, b):
        self.calls.append(("rename", a, b))
        assert not os.path.lexists(self.p(b))
        os.rename(self.p(a), self.p(b))

    def writes(self):
        return [c for c in self.calls if c[0] in ("put", "rename")]

    def snapshot(self):
        out = {}
        for d, dirs, files in os.walk(self.root):
            for n in files:
                q = os.path.join(d, n)
                out[os.path.relpath(q, self.root)] = Path(q).read_bytes()
        return out


def local_transport(P):
    """The real SshTransport with only the remote reach made local: rsync gets plain local paths,
    and the remote shell is /bin/sh on this Mac. fetch() and put() and their argv are the
    shipped ones, run with the real /usr/bin/rsync (E3022)."""
    class LocalShell(P.SshTransport):
        def remote(self, path):
            return path

        def _ssh(self, command):
            r = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True)
            if r.returncode != 0:
                raise P.C.Refused("sh failed (%d): %s" % (r.returncode, r.stderr.strip()[:300]))
            return r.stdout
    return LocalShell(host="")


class PullBase(tc.Base):
    P = hp

    def setUp(self):
        self.M = self.P.C
        super().setUp()
        self.hague = tc.make(os.path.join(self.tmp, "hague", "srv", "proj", "ds"))
        self.row("proj/ds", "hague", "/srv/proj/ds", "derived",
                 sha256_manifest=self.M.manifest_sha(self.M.manifest_of(self.hague)[0]))

    def fake(self, **kw):
        return FakeHague(os.path.join(self.tmp, "hague"), **kw)

    def dest(self, name="ds"):
        return os.path.join(self.cfg.data_root, "proj", "pulled", name)

    def planned(self, t, dest=None, ds="proj/ds", remote="/srv/proj/ds"):
        plan = self.P.plan_pull(self.cfg, ds, remote, dest or self.dest(), t)
        return self.P.save(self.cfg, plan)[0]


class TestPull(PullBase):
    def test_pull_happy_path_verifies_and_writes_a_receipt(self):
        t = self.fake()
        digest = self.planned(t)
        dest = self.P.run(self.cfg, digest, t)
        self.assertEqual(self.M.manifest_of(dest)[0], self.M.manifest_of(self.hague)[0])
        self.assertEqual(t.writes(), [])
        self.assertEqual(len([n for n in os.listdir(self.cfg.inbox) if "-verify-" in n]), 1)

    def test_5b_1_a_wrong_hash_on_arrival_leaves_hague_untouched(self):
        # naive: rsync and trust it; or "repair" by re-sending
        t = self.fake(corrupt="a.txt")
        digest = self.planned(t)
        before = t.snapshot()
        with self.assertRaises(self.M.Refused) as cm:
            self.P.run(self.cfg, digest, t)
        self.assertIn("wrong hash: a.txt", str(cm.exception))
        self.assertEqual(t.snapshot(), before)
        self.assertEqual(t.writes(), [])
        self.assertFalse(os.path.exists(self.dest()))
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.dest()))], [])
        self.assertFalse(os.path.isdir(self.cfg.inbox) and os.listdir(self.cfg.inbox))

    def test_5b_2_a_file_outside_the_plan_is_refused(self):
        # naive: accept whatever arrived
        t = self.fake(extra="stowaway.bin")
        digest = self.planned(t)
        with self.assertRaises(self.M.Refused) as cm:
            self.P.run(self.cfg, digest, t)
        self.assertIn("not in the plan: stowaway.bin", str(cm.exception))
        self.assertFalse(os.path.exists(self.dest()))

    def test_5b_2b_a_tampered_plan_or_a_free_path_is_refused(self):
        # naive: the script reads paths from the plan file or the command line as given
        t = self.fake()
        digest = self.planned(t)
        p = os.path.join(self.cfg.state, "plans", digest + ".json")
        plan = json.loads(Path(p).read_text())
        plan["remote_path"] = "/etc"
        Path(p).write_text(json.dumps(plan))
        with self.assertRaises(self.M.Refused):
            self.P.run(self.cfg, digest[:12], t)
        self.assertNotIn("fetch", [c[0] for c in t.calls])               # nothing fetched
        r = subprocess.run([str(PULL), "run", digest[:12], "/srv/other"], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2)

    def test_5b_3_personal_data_is_refused_without_a_card(self):
        # naive: transfers do not look at sensitivity
        self.rows[0]["class"] = "pii"
        self.save_rows()
        t = self.fake()
        with self.assertRaises(self.M.Refused) as cm:
            self.planned(t)
        self.assertIn("no confirmed data card", str(cm.exception))
        os.makedirs(self.cfg.cards)
        Path(self.cfg.cards, "proj.card").write_text(
            "sensitivity: personal\nmay_live: mac\nconfirmed_by: Lodewijk\nconfirmed_on: 2026-12-07\n")
        self.planned(t)                                                 # the card allows the Mac

    def test_5b_4_nothing_is_overwritten(self):
        # naive: rsync into the destination
        t = self.fake()
        tc.make(self.dest(), {"a.txt": b"mine\n"})
        with self.assertRaises(self.M.Refused):
            self.planned(t)
        shutil.rmtree(self.dest())
        digest = self.planned(t)
        tc.make(self.dest(), {"a.txt": b"appeared later\n"})
        with self.assertRaises(self.M.Refused):
            self.P.run(self.cfg, digest, t)
        self.assertEqual(Path(self.dest(), "a.txt").read_bytes(), b"appeared later\n")

    def test_push_happy_path_and_no_overwrite_on_hague(self):
        t = self.fake()
        src = self.mac("topush")
        self.row("proj/ds", "mac", src)
        plan = self.P.plan_push(self.cfg, "proj/ds", src, "/srv/proj/pushed", t)
        digest = self.P.save(self.cfg, plan)[0]
        self.assertEqual(self.P.run(self.cfg, digest, t), "/srv/proj/pushed")
        self.assertEqual(self.M.manifest_of(t.p("/srv/proj/pushed"))[0], self.M.manifest_of(src)[0])
        with self.assertRaises(self.M.Refused):
            self.P.plan_push(self.cfg, "proj/ds", src, "/srv/proj/pushed", t)

    def test_push_with_a_wrong_hash_renames_nothing_and_deletes_nothing_on_hague(self):
        t = self.fake(corrupt="a.txt")
        src = self.mac("topush2")
        self.row("proj/ds", "mac", src)
        digest = self.P.save(self.cfg, self.P.plan_push(self.cfg, "proj/ds", src, "/srv/proj/p2", t))[0]
        with self.assertRaises(self.M.Refused):
            self.P.run(self.cfg, digest, t)
        self.assertFalse(os.path.exists(t.p("/srv/proj/p2")))
        self.assertEqual([c[0] for c in t.writes()], ["put"])

    def test_E3022_the_real_rsync_runs_the_exact_argv_of_a_pull_and_a_push(self):
        # naive (main 32f105f): --protect-args, which openrsync (/usr/bin/rsync) does not know
        t = local_transport(self.P)
        rels = sorted(self.M.manifest_of(self.hague)[0])
        Path(self.hague, "not-listed.txt").write_text("stays behind\n")
        transit = os.path.join(self.tmp, "pull-transit")
        t.fetch(self.hague, rels, transit, False)                          # a folder
        self.assertEqual(self.M.manifest_of(transit)[0], {r: h for r, h in self.M.manifest_of(self.hague)[0].items()
                                                          if r in rels})
        one = os.path.join(self.tmp, "pull-one")
        t.fetch(os.path.join(self.hague, "a.txt"), ["a.txt"], one, True)    # a single file
        self.assertEqual(sorted(os.listdir(one)), ["a.txt"])
        src = self.mac("topush-real")
        rtransit = os.path.join(self.tmp, "hague-side", "pushed.push-transit-0123456789ab")
        os.makedirs(os.path.dirname(rtransit))
        t.put(src, sorted(self.M.manifest_of(src)[0]), rtransit, False)    # mkdir runs in /bin/sh
        self.assertEqual(self.M.manifest_of(rtransit)[0], self.M.manifest_of(src)[0])
        argv = self.P.fetch_argv(self.P.SshTransport().remote, "/srv/proj/ds", "/l", "/t", False)
        self.assertEqual(argv, ["/usr/bin/rsync", "-rt", "--files-from=/l", "hague:/srv/proj/ds/", "/t/"])
        self.assertEqual(self.P.remote_arg("hague", "/srv/a b"), "hague:'/srv/a b'")

    def test_E3022_names_unsafe_for_hagues_shell_are_refused(self):
        # naive (main 32f105f): --protect-args carried such names; without it the shell on hague
        # would split or expand them
        t = self.fake()
        src = self.mac("topush-names")
        self.row("proj/ds", "mac", src)
        for bad in ("/srv/proj/a b", "/srv/proj/x;rm", "/srv/proj/$(id)", "/srv/proj/*", "/srv/proj/q'"):
            with self.assertRaisesRegex(self.M.Refused, "cannot pass safely", msg=bad):
                self.P.plan_push(self.cfg, "proj/ds", src, bad, t)
        Path(self.hague, "c d.txt").write_text("spaced\n")                 # a remote file name
        with self.assertRaisesRegex(self.M.Refused, "cannot pass safely"):
            self.planned(t)
        os.remove(os.path.join(self.hague, "c d.txt"))
        plan = self.P.plan_pull(self.cfg, "proj/ds", "/srv/proj/ds", self.dest("ok"), t)
        plan["files"]["e f.txt"] = "0" * 64                                # a plan made before the check
        digest = self.P.save(self.cfg, plan)[0]
        with self.assertRaisesRegex(self.M.Refused, "cannot pass safely"):
            self.P.run(self.cfg, digest, t)
        self.assertEqual([c for c in t.calls if c[0] == "fetch"], [])
        self.P.plan_push(self.cfg, "proj/ds", src, "/srv/proj/ok-name_1.2", t)   # a plain name passes

    def test_B3_a_pull_or_push_path_must_belong_to_the_named_dataset(self):
        # V1-B3; naive: the card of the named dataset decides for any path
        other = tc.make(os.path.join(self.tmp, "hague", "srv", "other", "raw"))
        t = self.fake()
        with self.assertRaises(self.M.Refused) as cm:
            self.planned(t, remote="/srv/other/raw")
        self.assertIn("V1-B3", str(cm.exception))
        loose = self.mac("not-registered")
        with self.assertRaises(self.M.Refused):
            self.P.plan_push(self.cfg, "proj/ds", loose, "/srv/proj/elsewhere", t)

    def test_B7_a_pull_never_lands_through_a_symlink(self):
        # V1-B7; naive: makedirs of the destination's parent, wherever it points
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        os.makedirs(self.cfg.data_root, exist_ok=True)
        os.symlink(elsewhere, os.path.join(self.cfg.data_root, "linked"))
        t = self.fake()
        digest = self.planned(t, dest=os.path.join(self.cfg.data_root, "linked", "sub", "ds"))
        with self.assertRaises(self.M.Refused):
            self.P.run(self.cfg, digest, t)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_B1_a_pull_receipt_is_ingested(self):
        # V1-B1; naive: "hague_pull.py run ... (sha256 on arrival)" was refused by ingest
        t = self.fake()
        dest = self.P.run(self.cfg, self.planned(t), t)
        self.row("proj/ds", "mac", dest, sha256_manifest="", verified_how="")
        os.makedirs(os.path.dirname(self.cfg.ingest_target), exist_ok=True)
        shutil.copyfile(self.cfg.register, self.cfg.ingest_target)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), refused), (1, []))

    def test_F3_recheck_reads_the_bytes_and_only_a_match_frees_the_last_local_copy(self):
        # F3 (option 3); naive: a recheck that records whatever the remote lists
        self.cfg.root_uid = os.getuid()              # stands in for root: sudo hague_pull.py recheck
        m = self.mac("f3")
        self.row("proj/ds", "mac", m, "derived")
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        before = self.fake().snapshot()
        with open(os.path.join(self.hague, "a.txt"), "ab") as f:      # the hague copy drifted
            f.write(b"!")
        t = self.fake()
        with self.assertRaises(self.M.Refused):
            self.P.recheck(self.cfg, "proj/ds", "/srv/proj/ds", t)
        self.assertBlocks(self.plan(m), "remote receipt never makes the last local copy retirable")
        with open(os.path.join(self.hague, "a.txt"), "wb") as f:       # put right again
            f.write(b"alpha\n")
        self.assertEqual(self.fake().snapshot(), before)
        with self.assertRaises(self.M.Refused):                         # not a row's exact path
            self.P.recheck(self.cfg, "proj/ds", "/srv/proj", t)
        self.P.recheck(self.cfg, "proj/ds", "/srv/proj/ds", t)
        self.assertEqual(t.writes(), [])                                # read-only on hague
        self.assertOK(self.plan(m))

    def test_D49_a_sudo_recheck_is_the_hague_rows_verify_receipt(self):
        # D49-2 (V3b R1b); naive (c6c764e): a recheck wrote no receipt, so a hague row's receipt
        # could never be freshened after the handover (U6)
        self.rows[0]["verified_at"] = "2026-01-01"
        self.save_rows()
        os.makedirs(os.path.dirname(self.cfg.ingest_target), exist_ok=True)
        shutil.copyfile(self.cfg.register, self.cfg.ingest_target)
        t = self.fake()
        self.cfg.root_uid = 0                                           # run as the user: ignored
        self.P.recheck(self.cfg, "proj/ds", "/srv/proj/ds", t)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual((len(applied), len(refused)), (0, 1))
        self.cfg.root_uid = os.getuid()                                 # sudo recheck (root stand-in)
        self.P.recheck(self.cfg, "proj/ds", "/srv/proj/ds", t)
        applied, refused, waiting = self.M.ingest(self.cfg)
        self.assertEqual(len(applied), 1)
        row = [r for r in self.M.read_tsv(self.cfg.ingest_target) if r["location"] == "hague"][0]
        self.assertEqual(row["verified_at"], tc.TODAY)
        self.assertEqual(t.writes(), [])

    def test_a_transfer_plan_older_than_7_days_is_refused(self):
        t = self.fake()
        digest = self.planned(t)
        self.cfg.now = lambda: time.time() + 8 * tc.DAY
        with self.assertRaises(self.M.Refused):
            self.P.run(self.cfg, digest, t)


class TestPullInvocation(unittest.TestCase):
    def test_bare_invocation_is_refused_with_usage(self):
        r = subprocess.run([str(PULL)], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Usage:", r.stdout)

    def test_run_beside_a_planted_module_it_does_not_import_it(self):
        d = tempfile.mkdtemp(prefix="plant-", dir=tc.TEST_ROOT)
        self.addCleanup(shutil.rmtree, d, True)
        marker = os.path.join(d, "PLANTED-RAN")
        Path(d, "shlex.py").write_text("open(%r, 'w').write('x')\nraise SystemExit(9)\n" % marker)
        shutil.copyfile(tc.SCRIPT, os.path.join(d, "custody.py"))
        body = PULL.read_text()
        for name, text in (("hague_pull.py", body),
                           ("naive.py", body.replace("#!/usr/bin/python3 -I", "#!/usr/bin/python3", 1))):
            Path(d, name).write_text(text)
            os.chmod(os.path.join(d, name), 0o755)
        subprocess.run([os.path.join(d, "hague_pull.py")], cwd=d, capture_output=True, stdin=subprocess.DEVNULL)
        self.assertFalse(os.path.exists(marker))
        subprocess.run([os.path.join(d, "naive.py")], cwd=d, capture_output=True, stdin=subprocess.DEVNULL)
        self.assertTrue(os.path.exists(marker), "control: the plant did not run")


PULL_MUTANTS = [
    ("TestPull.test_E3022_the_real_rsync_runs_the_exact_argv_of_a_pull_and_a_push",
     '    return [RSYNC, "-rt", "--files-from=" + lst, remote(src_dir), transit + "/"]',
     '    return [RSYNC, "-rt", "--protect-args", "--files-from=" + lst, remote(src_dir), transit + "/"]'),
    ("TestPull.test_E3022_the_real_rsync_runs_the_exact_argv_of_a_pull_and_a_push",
     '    return [RSYNC, "-rt", "--files-from=-", src_dir, remote(remote_transit + "/")]',
     '    return [RSYNC, "-rt", "--protect-args", "--files-from=-", src_dir, remote(remote_transit + "/")]'),
    ("TestPull.test_E3022_the_real_rsync_runs_the_exact_argv_of_a_pull_and_a_push",
     '    return "%s:%s" % (host, shlex.quote(path))', '    return "%s:%s" % (host, path)'),
    ("TestPull.test_E3022_names_unsafe_for_hagues_shell_are_refused",
     'SAFE_NAME = re.compile(r"^[A-Za-z0-9._/+=,@%-]+$")', 'SAFE_NAME = re.compile(r"^.+$")'),
    ("TestPull.test_E3022_names_unsafe_for_hagues_shell_are_refused",
     '    check_names(remote_path, files)\n', ''),
    ("TestPull.test_E3022_names_unsafe_for_hagues_shell_are_refused",
     '    check_names(plan["remote_path"] if plan["kind"] == "pull" else plan["remote_dest"], plan["files"])\n', ''),
    ("TestPull.test_5b_1_a_wrong_hash_on_arrival_leaves_hague_untouched",
     "        if extra or missing or wrong:", "        if extra or missing:"),
    ("TestPull.test_5b_2_a_file_outside_the_plan_is_refused",
     "        if extra or missing or wrong:", "        if missing or wrong:"),
    ("TestPull.test_5b_2b_a_tampered_plan_or_a_free_path_is_refused",
     "    full, plan = C.load_plan(cfg, digest)",
     "    import glob; _f = glob.glob(os.path.join(cfg.state, 'plans', digest + '*.json'))[0]; "
     "full, plan = os.path.basename(_f)[:-5], json.load(open(_f))"),
    ("TestPull.test_5b_3_personal_data_is_refused_without_a_card",
     "    why = allowed_personal(cfg, ds_rows, None, dloc)\n    if why:", "    why = None\n    if why:"),
    ("TestPull.test_5b_4_nothing_is_overwritten",
     [('    if os.path.lexists(dest):\n        raise Refused("destination exists; nothing is overwritten: %s" % dest)\n    if C.under',
       "    if C.under"),
      ("        if os.path.lexists(dest):\n            raise Refused(\"destination appeared during the pull",
       "        if False:\n            raise Refused(\"destination appeared during the pull")]),
    ("TestPull.test_push_happy_path_and_no_overwrite_on_hague",
     "    if transport.exists(remote_dest):", "    if False:"),
    ("TestPull.test_push_with_a_wrong_hash_renames_nothing_and_deletes_nothing_on_hague",
     "    if got != plan[\"files\"]:", "    if False:"),
    ("TestPull.test_B3_a_pull_or_push_path_must_belong_to_the_named_dataset",
     [('    if not any(r["location"] == "hague" and os.path.isabs(r["path"]) and C.under(remote_path, r["path"])\n               for r in ds_rows):',
       "    if False:"),
      ('    if not any(r["location"] in C.LOCAL and os.path.isabs(r["path"]) and C.under(local_path, r["path"])\n               for r in ds_rows):',
       "    if False:")]),
    ("TestPull.test_B7_a_pull_never_lands_through_a_symlink",
     "    C.safe_makedirs(os.path.dirname(dest))          # never through a symlink (V1-B7)",
     "    os.makedirs(os.path.dirname(dest), exist_ok=True)"),
    ("TestPull.test_F3_recheck_reads_the_bytes_and_only_a_match_frees_the_last_local_copy",
     [("    if got != want:", "    if False:"),
      ('    record = {"location": "hague", "path": remote_path, "dataset_id": dataset, "manifest": got,',
       '    record = {"location": "hague", "path": remote_path, "dataset_id": dataset, "manifest": want,')]),
    ("TestPull.test_D49_a_sudo_recheck_is_the_hague_rows_verify_receipt",
     "    C.write_receipt(cfg, {\"kind\": \"verify\", \"path\": remote_path, \"location\": \"hague\",",
     "    (lambda *a, **k: None)(cfg, {\"kind\": \"verify\", \"path\": remote_path, \"location\": \"hague\","),
    ("TestPull.test_a_transfer_plan_older_than_7_days_is_refused",
     '    if cfg.now() - plan["created"] >= TRANSFER_DAYS * C.DAY:', "    if False:"),
]


class MutantControls(unittest.TestCase):
    def test_every_pull_mutant_is_killed_by_its_test(self):
        survived = []
        for entry in PULL_MUTANTS:
            test_id, pairs = entry[0], entry[1] if len(entry) == 2 else [entry[1:]]
            src = PULL.read_text()
            for old, new in pairs:
                self.assertEqual(src.count(old), 1, test_id)
                src = src.replace(old, new)
            d = tempfile.mkdtemp(prefix="mutant-", dir=tc.TEST_ROOT)
            try:
                shutil.copyfile(tc.SCRIPT, os.path.join(d, "custody.py"))
                p = os.path.join(d, "hague_pull.py")
                Path(p).write_text(src)
                mod = tc.load(p, "pull_mutant_%d" % abs(hash(test_id)))
                cls_name, meth = test_id.split(".")
                mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {"P": mod})
                result = unittest.TestResult()
                mutant_cls(meth).run(result)
                if result.wasSuccessful():
                    survived.append(test_id)
            finally:
                shutil.rmtree(d, ignore_errors=True)
        self.assertEqual(survived, [])


if __name__ == "__main__":
    unittest.main()
