"""Tests for data_locations_check.py: each rule is shown to catch the failure it exists for.

Run: python3 -m unittest agent-tooling.scripts.tests.test_data_locations_check
"""
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("dlc", HERE.parent / "data_locations_check.py")
dlc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dlc)

TODAY = date(2026, 10, 26)


TESTED = "tested 2026-10-01: rerun job 49, 3/3 sha256 equal"


def row(**kw):
    base = {c: "" for c in dlc.COLUMNS}
    base.update(dataset_id="p/ds", project="p", owner="X", what="w", **{"class": "input"},
                location="hague", path="/x", bytes="100", verified_at="2026-10-20", verified_how="sha256sum -c 3/3 OK",
                status="present", updated_at="2026-10-26 10:00", rebuild="none")
    base.update(kw)
    return base


def run(rows):
    return dlc.check(rows, TODAY, check_fs=False)


def tmpdir(tc):
    """A temporary folder removed when the test ends (panel nit: mkdtemp leaked one per test)."""
    t = tempfile.TemporaryDirectory()
    tc.addCleanup(t.cleanup)
    return Path(t.name)


def main_on(tsv, *args):
    """Run main() on a fixture register, injected as the canonical one (P047: no flag for this)."""
    with mock.patch.object(dlc, "CANONICAL_TSV", tsv):
        return dlc.main([tsv] + list(args))


class Rules(unittest.TestCase):
    def test_clean_two_copies(self):
        e, w = run([row(), row(location="hf-private")])
        self.assertEqual((e, w), ([], []))

    def test_hf_public_counts_unknown_location_refused(self):
        e, w = run([row(location="drive"), row(location="hf-public")])
        self.assertEqual((e, w), ([], []))
        e, _ = run([row(), row(location="hf-bucket")])
        self.assertTrue(any("unknown location 'hf-bucket'" in x for x in e))

    def test_drive_alone_by_tier(self):
        # storage-rules 2026-11-26: the drive alone is enough for 1-copy data.
        e, w = run([row(location="drive", rebuild=TESTED), row(location="mac", status="removed")])
        self.assertEqual((e, w), ([], []))
        # tier unknown (no recipe): warned, not an error in the overview
        e, w = run([row(location="drive")])
        self.assertEqual(e, [])
        self.assertTrue(any("tier unknown" in x for x in w))
        # not recreatable: drive alone is an error
        e, _ = run([row(location="drive", **{"class": "irreplaceable"})])
        self.assertTrue(any("needs two counting copies, has 1 (drive)" in x for x in e))

    def test_hf_private_and_public_are_one_location(self):
        e, _ = run([row(location="hf-private", **{"class": "irreplaceable"}),
                    row(location="hf-public", **{"class": "irreplaceable"})])
        self.assertTrue(any("needs two counting copies, has 1 (hf)" in x for x in e))
        e, _ = run([row(location="hf-public", **{"class": "irreplaceable"}),
                    row(location="drive", **{"class": "irreplaceable"})])
        self.assertEqual(e, [])

    def test_drive_plus_hague_ok(self):
        e, _ = run([row(location="drive"), row(location="hague")])
        self.assertEqual(e, [])

    def test_toolforge_off_register_does_not_count(self):
        e, _ = run([row(location="drive", **{"class": "irreplaceable"}),
                    row(location="toolforge", keep_register="no", **{"class": "irreplaceable"})])
        self.assertTrue(any("has 1 (drive)" in x for x in e))

    def test_toolforge_never_counts_even_on_register(self):
        # Lodewijk 2026-12-07 (E2775): Toolforge is scratch only. A verified, keep_register=yes
        # toolforge row must not make the second copy of not-recreatable data...
        e, _ = run([row(location="drive", **{"class": "irreplaceable"}),
                    row(location="toolforge", keep_register="yes", **{"class": "irreplaceable"})])
        self.assertTrue(any("needs two counting copies, has 1 (drive)" in x for x in e))
        # ...nor be the only copy.
        e, _ = run([row(location="toolforge", keep_register="yes")])
        self.assertTrue(any("no counting copy" in x and "scratch" in x for x in e))
        # and before-delete does not count it as remaining.
        self.assertFalse(dlc.counts(row(location="toolforge", keep_register="yes")))

    def test_toolforge_needs_register_field(self):
        e, _ = run([row(location="toolforge")])
        self.assertTrue(any("keep_register" in x for x in e))

    def test_paper_output_single_copy_is_error(self):
        e, _ = run([row(**{"class": "paper-output"})])
        self.assertTrue(any("needs two counting copies" in x for x in e))

    def test_size_check_is_not_verification(self):
        # P017: du -sb was recorded as verification and made copies count.
        for how in ("du -sb", "ls -la pasted", "docker system df", ""):
            e, _ = run([row(verified_how=how), row(location="hf-private")])
            self.assertEqual(len([x for x in e if "no byte-level check" in x]), 1, how)
        # and such a copy does not count: alone it leaves the dataset with no counting copy
        e, _ = run([row(verified_how="du -sb")])
        self.assertTrue(any("p/ds: no counting copy" in x for x in e))

    def test_byte_checks_accepted(self):
        for how in ("sha256sum -c 4/4 OK", "shasum -a 1 -c 13/13 OK", "md5 vs FILES.tsv 7/7 OK",
                    "rsync -a --checksum dry run clean", "hub lfs.sha256", "diff -rq vs source", "cmp OK"):
            e, w = run([row(verified_how=how), row(location="hf-private")])
            self.assertEqual(e, [], how)

    def test_bucket_deposit_verify_accepted_only_with_its_pass_line(self):
        ok = "t5_bucket_deposit.py verify: BUCKET VERIFIED 13/13 by content 20:19:40Z"
        e, _ = run([row(verified_how=ok), row(location="hf-private")])
        self.assertEqual(e, [], ok)
        for how in ("t5_bucket_deposit.py verify", "t5_bucket_deposit.py upload: BUCKET VERIFIED",
                    "BUCKET VERIFIED", "verified OK", "t5_bucket_deposit.py verify; BUCKET VERIFIED"):
            e, _ = run([row(verified_how=how), row(location="hf-private")])
            self.assertEqual(len([x for x in e if "no byte-level check" in x]), 1, how)

    def test_cday_ship_accepted_only_with_its_pass_line(self):
        ok = "t5_cday_ship.py BUCKET.VERIFIED: 733 files sha256 OK manifest d0e27c831fb0"
        e, _ = run([row(verified_how=ok), row(location="hf-private")])
        self.assertEqual(e, [], ok)
        for how in ("t5_cday_ship.py", "t5_cday_ship.py shipped 733 files",
                    "733 files sha256 OK manifest d0e27c831fb0",
                    "t5_cday_ship.py; 733 files sha256 OK manifest d0e27c831fb0"):
            e, _ = run([row(verified_how=how), row(location="hf-private")])
            self.assertEqual(len([x for x in e if "no byte-level check" in x]), 1, how)

    def test_public_deposit_verify_accepted_only_with_full_pass_line(self):
        ok = "verify_public_deposit.py (S027 package): downloaded back, 5/5 verified by sha256, exit 0"
        e, _ = run([row(verified_how=ok), row(location="hf-private")])
        self.assertEqual(e, [], ok)
        for how in ("verify_public_deposit.py", "verify_public_deposit.py: 4/5 verified by sha256",
                    "verify_public_deposit.py: 5/5 verified by sha256, 1 problem(s)",
                    "5/5 verified by sha256", "verify_public_deposit.py; 5/5 verified by sha256"):
            e, _ = run([row(verified_how=how), row(location="hf-private")])
            self.assertEqual(len([x for x in e if "no byte-level check" in x]), 1, how)

    def test_unverified_copy_does_not_count(self):
        e, w = run([row(verified_at="")])
        self.assertTrue(any("no counting copy" in x for x in e))
        self.assertTrue(any("never verified" in x for x in w))

    def test_rebuildable_cache_needs_no_copy(self):
        e, _ = run([row(**{"class": "cache"}, verified_at="", rebuild="tested 2026-10-01: script.py from p/in, output identical")])
        self.assertEqual(e, [])

    def test_untested_recipe_does_not_count(self):
        # D-1201-14 (2026-12-02): any rebuild text used to count as a recipe, so an untested
        # "rerun job 49" put single copies in the 1-copy tier and let the gate free them.
        for text in ("rerun job 49", "rebuild from sources (not tested)", "untested: tested 2026-10-01 idea"):
            e, w = run([row(location="drive", rebuild=text), row(location="mac", status="removed")])
            self.assertEqual(e, [], text)
            self.assertTrue(any("tier unknown (rebuild text is not a tested recipe" in x for x in w), text)
            self.assertFalse(dlc.has_recipe([row(rebuild=text)]), text)
        # an untested cache recipe no longer excuses a cache with no counting copy
        e, _ = run([row(**{"class": "cache"}, verified_at="", rebuild="script.py from p/in")])
        self.assertTrue(any("no counting copy" in x for x in e))
        # a dated test counts
        self.assertTrue(dlc.has_recipe([row(rebuild=TESTED)]))
        self.assertTrue(dlc.has_recipe([row(rebuild="Tested 2026-11-30: refetch 280/280 EXACT")]))
        self.assertFalse(dlc.has_recipe([row(rebuild="spot-tested EXACT on sample")]))

    def test_stale_verification_warns(self):
        _, w = run([row(verified_at="2026-08-01"), row(location="hf-private")])
        self.assertTrue(any("> 30 days" in x for x in w))

    def test_stuck_moving_warns(self):
        _, w = run([row(), row(location="drive", status="moving", updated_at="2026-10-20 09:00")])
        self.assertTrue(any("'moving' since" in x for x in w))

    def test_single_input_without_rebuild_warns(self):
        _, w = run([row()])
        self.assertTrue(any("single copy" in x for x in w))

    def test_malformed_rows_are_errors(self):
        e, _ = run([row(location="nas"), row(dataset_id="p/b", bytes="1.5 GB"),
                    row(dataset_id="p/c", verified_at="26-10-2026")])
        self.assertEqual(len(e), 3)

    def test_retired_dataset_is_quiet(self):
        e, w = run([row(status="removed", note="retired: D-1119-03")])
        self.assertEqual((e, w), ([], []))

    def test_missing_mac_path_warns(self):
        r = row(location="mac", path="/nonexistent/definitely/not/here")
        _, w = dlc.check([r, row(location="hague")], TODAY, check_fs=True)
        self.assertTrue(any("path missing" in x for x in w))


class Cli(unittest.TestCase):
    def write(self, header, rows):
        f = tmpdir(self) / "t.tsv"
        lines = ["\t".join(header)] + ["\t".join(r[c] for c in dlc.COLUMNS) for r in rows]
        f.write_text("\n".join(lines) + "\n")
        return str(f)

    def test_exit_codes(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main_on(self.write(dlc.COLUMNS, [row(), row(location="hf-private")]), "--no-fs", "--today", "2026-10-26"), 0)
            self.assertEqual(main_on(self.write(dlc.COLUMNS, [row(location="drive", **{"class": "pii"})]), "--no-fs", "--today", "2026-10-26"), 1)
            self.assertEqual(main_on(self.write(dlc.COLUMNS[:-1], []), "--no-fs"), 2)
            self.assertEqual(main_on("/nonexistent/x.tsv"), 2)

    def test_empty_record_is_clean(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main_on(self.write(dlc.COLUMNS, []), "--no-fs"), 0)


class Links(unittest.TestCase):
    """2026-11-08: 9 laptop copies were links into a failing drive and were counted as live."""
    def test_broken_link_is_an_error_and_not_a_copy(self):
        d = tmpdir(self)
        (d / "gone").symlink_to("/nonexistent/drive/folder")
        e, _ = dlc.check([row(location="mac", path=str(d / "gone")), row(location="hague")], TODAY, check_fs=True)
        self.assertTrue(any("broken link" in x for x in e), e)
        self.assertFalse(any("no counting copy" in x for x in e))
        e, _ = dlc.check([row(location="mac", path=str(d / "gone") + "/")], TODAY, check_fs=True)
        self.assertTrue(any("no counting copy" in x for x in e), e)

    def test_missing_mac_path_does_not_count(self):
        e, w = dlc.check([row(location="mac", path="/nonexistent/x")], TODAY, check_fs=True)
        self.assertTrue(any("path missing" in x for x in w))
        self.assertTrue(any("no counting copy" in x for x in e), e)

    def test_live_link_counts(self):
        d = tmpdir(self)
        (d / "real").mkdir()
        (d / "ok").symlink_to(d / "real")
        e, _ = dlc.check([row(location="mac", path=str(d / "ok")), row(location="hague")], TODAY, check_fs=True)
        self.assertEqual(e, [])


class Registry(unittest.TestCase):
    def repo(self, artifacts):
        import json
        root = tmpdir(self)
        (root / ".git").mkdir()
        (root / "data").mkdir()
        (root / "data" / "here").mkdir()
        (root / "data" / "gone").symlink_to("/nonexistent/drive/gone")
        reg = root / "scripts" / "registry.json"
        reg.parent.mkdir()
        reg.write_text(json.dumps({"artifacts": artifacts}))
        return str(reg)

    def test_broken_laptop_link_in_registry_is_an_error(self):
        reg = self.repo({"ds": {"status": "local", "copies": [{"host": "laptop", "path": "data/gone/"}]}})
        e, _ = dlc.registry_check(reg, [row(dataset_id="p/ds")])
        self.assertEqual(len(e), 1, e)
        self.assertIn("broken link", e[0])
        e, _ = dlc.registry_check(reg, [row(dataset_id="p/ds")], check_fs=False)
        self.assertEqual(e, [])

    def test_missing_laptop_copy_warns(self):
        reg = self.repo({"ds": {"status": "local", "copies": [{"host": "laptop", "path": "data/nothere/"}]}})
        _, w = dlc.registry_check(reg, [row(dataset_id="p/ds")])
        self.assertTrue(any("listed but missing" in x for x in w), w)

    def test_artifact_without_row_is_flagged_once(self):
        reg = self.repo({"has-row": {"status": "local"}, "no_row_a": {"status": "local"},
                         "no-row-b": {"status": "deposited"}, "old": {"status": "retired"},
                         "by-path": {"status": "local", "folder": "/Volumes/X/by-path/"},
                         "live": {"status": "local", "copies": [{"host": "laptop", "path": "data/here"}]}})
        rows = [row(dataset_id="p/has_row"), row(dataset_id="p/other", path="/Volumes/X/by-path"),
                row(dataset_id="p/live")]
        e, w = dlc.registry_check(reg, rows)
        self.assertEqual(e, [])
        self.assertEqual(len(w), 1, w)
        self.assertIn("2 artifacts", w[0])
        self.assertIn("no-row-b, no_row_a", w[0])
        for k in ("has-row", "old", "by-path", "live,"):
            self.assertNotIn(k, w[0].split(": ", 1)[1] + ",")

    def test_cli_registry_flag(self):
        reg = self.repo({"ds": {"status": "local", "copies": [{"host": "laptop", "path": "data/gone"}]}})
        f = tmpdir(self) / "t.tsv"
        r = row(dataset_id="p/ds")
        f.write_text("\t".join(dlc.COLUMNS) + "\n" + "\t".join(r[c] for c in dlc.COLUMNS) + "\n"
                     + "\t".join(row(dataset_id="p/ds", location="hf-private")[c] for c in dlc.COLUMNS) + "\n")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main_on(str(f), "--today", "2026-10-26", "--no-fs"), 0)
            self.assertEqual(main_on(str(f), "--today", "2026-10-26", "--registry", reg), 1)
            self.assertEqual(main_on(str(f), "--registry", "/nonexistent/registry.json"), 2)

    def test_copies_marked_removed_or_not_usable_are_not_checked(self):
        reg = self.repo({
            "a": {"status": "local", "copies": [{"host": "laptop", "path": "data/gone", "status": "NOT USABLE"}]},
            "b": {"status": "local", "copies": [{"host": "laptop", "path": "data/nothere", "removed": "2026-11-06"}]},
            "c": {"status": "local", "copies": [{"host": "laptop", "path": "data/nothere2",
                                                 "partially_removed": "2026-11-06"}]}})
        e, w = dlc.registry_check(reg, [row(dataset_id="p/a"), row(dataset_id="p/b"), row(dataset_id="p/c")])
        self.assertEqual((e, w), ([], []))

    def test_worktree_registry_reads_data_from_main_checkout(self):
        import json
        main = tmpdir(self)
        (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
        (main / "data" / "here").mkdir(parents=True)
        wt = main / ".claude" / "worktrees" / "wt"
        (wt / "scripts").mkdir(parents=True)
        (wt / ".git").write_text("gitdir: %s/.git/worktrees/wt\n" % main)
        reg = wt / "scripts" / "registry.json"
        reg.write_text(json.dumps({"artifacts": {"ds": {"status": "local",
                                                        "copies": [{"host": "laptop", "path": "data/here"}]}}}))
        self.assertEqual(dlc.registry_check(str(reg), [row(dataset_id="p/ds")]), ([], []))
        _, w = dlc.registry_check(str(reg), [row(dataset_id="p/ds")], data_root=str(wt))
        self.assertTrue(any("listed but missing" in x for x in w), w)

    def test_brace_paths_are_expanded(self):
        self.assertEqual(dlc.expand_braces("d/{a, b}/x{1,2}"), ["d/a/x1", "d/a/x2", "d/b/x1", "d/b/x2"])
        reg = self.repo({"ds": {"status": "local", "copies": [{"host": "laptop", "path": "data/{here,gone}"}]}})
        e, _ = dlc.registry_check(reg, [row(dataset_id="p/ds")])
        self.assertEqual(len(e), 1, e)
        self.assertIn("data/gone", e[0])


class BeforeDelete(unittest.TestCase):
    """WDR-00 2026-11-19: the hague delete guard checked "verified elsewhere", left 9 items drive-only."""

    def gate(self, rows, *targets, today=TODAY, fs=False):
        dlc.check(rows, today, check_fs=fs)
        return dlc.before_delete(rows, list(targets), today=today, check_fs=fs)

    def test_the_cold_case_is_blocked(self):
        # hague + drive, delete hague: only the drive would remain (the 2026-11-19 failure)
        [(ok, line)] = self.gate([row(**{"class": "irreplaceable"}), row(location="drive", **{"class": "irreplaceable"})], "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("remaining verified copies: drive (1)", line)
        self.assertIn("1 would remain, needs 2 (not recreatable", line)

    def test_two_remaining_ok_and_count_printed(self):
        [(ok, line)] = self.gate([row(), row(location="drive"), row(location="mac")], "p/ds@hague")
        self.assertTrue(ok)
        self.assertIn("remaining verified copies: drive, mac (2)", line)

    def test_unverified_or_removed_copies_do_not_remain(self):
        rows = [row(**{"class": "irreplaceable"}), row(location="drive", **{"class": "irreplaceable"}),
                row(location="mac", verified_how="ls -l sizes match", **{"class": "irreplaceable"}),
                row(location="hf-private", status="removed", **{"class": "irreplaceable"})]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("(1)", line)

    def test_duplicate_rows_at_one_location_count_once(self):
        # P025 (2026-11-25): panel_78d had two mac rows; "remaining: hague, mac, mac (3)".
        rows = [row(), row(location="mac"), row(location="mac", path="/y")]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("remaining verified copies: mac (1)", line)
        [(ok, line)] = self.gate(rows + [row(location="drive")], "p/ds@drive")
        self.assertIn("remaining verified copies: hague, mac (2)", line)

    def test_paper_output_two_rows_one_location_is_error(self):
        e, _ = run([row(**{"class": "paper-output"}), row(**{"class": "paper-output"}, path="/y")])
        self.assertTrue(any("needs two counting copies, has 1" in x for x in e))

    def test_targets_deleted_together(self):
        rows = [row(**{"class": "irreplaceable"}), row(location="mac", **{"class": "irreplaceable"}), row(location="drive", **{"class": "irreplaceable"})]
        res = self.gate(rows, "p/ds@hague", "p/ds@mac")
        self.assertFalse(any(ok for ok, _ in res))

    def test_recorded_exception_and_rebuildable_cache(self):
        rows = [row(**{"class": "irreplaceable"}), row(location="drive", note="delete-exception: D-1119-03 superseded", **{"class": "irreplaceable"})]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertTrue(ok)
        self.assertIn("D-1119-03", line)
        [(ok, _)] = self.gate([row(**{"class": "cache"}, rebuild="tested 2026-10-01: make cache, identical")], "p/ds@hague")
        self.assertTrue(ok)
        # a cache with rebuild=none (articletopic-cache) is tier unknown: blocked while only the Mac would hold it
        [(ok, _)] = self.gate([row(**{"class": "cache"}), row(**{"class": "cache"}, location="mac")], "p/ds@hague")
        self.assertFalse(ok)

    def test_two_repos_at_one_location_are_told_apart(self):
        # P047 (2026-12-05): old private HF repo + v2 repo are both hf-private; deleting the
        # old repo by location also "deleted" v2, so the gate could not see v2 would remain.
        old = row(location="hf-private", path="hf private owner/workdata @d5d11600 : item", **{"class": "irreplaceable"})
        v2 = row(location="hf-private", path="hf://datasets/owner/workdata-v2/ item", **{"class": "irreplaceable"})
        rows = [old, v2, row(location="drive", **{"class": "irreplaceable"})]
        # without a selector the target is ambiguous: refuse, and say how to name it
        [(ok, line)] = self.gate(rows, "p/ds@hf-private")
        self.assertFalse(ok)
        self.assertIn("2 live copies at hf-private", line)
        self.assertIn("p/ds@hf-private#", line)
        # naming the old repo by its exact path: v2 (hf) + drive remain, which is 2 locations
        [(ok, line)] = self.gate(rows, "p/ds@hf-private#" + old["path"])
        self.assertTrue(ok, line)
        self.assertIn("remaining verified copies: drive, hf (2)", line)
        # if v2 is unverified, deleting the old repo leaves only the drive
        rows2 = [old, row(location="hf-private", path=v2["path"], verified_how="ls sizes", **{"class": "irreplaceable"}),
                 row(location="drive", **{"class": "irreplaceable"})]
        [(ok, line)] = self.gate(rows2, "p/ds@hf-private#" + old["path"])
        self.assertFalse(ok)
        self.assertIn("remaining verified copies: drive (1)", line)
        # a selector matching nothing is refused
        [(ok, line)] = self.gate(rows, "p/ds@hf-private#no-such-repo")
        self.assertFalse(ok)
        self.assertIn("whose exact path is", line)

    def test_unknown_target_blocked(self):
        self.assertFalse(self.gate([row()], "p/other@hague")[0][0])
        self.assertFalse(self.gate([row()], "p/ds@mac")[0][0])
        self.assertFalse(self.gate([row()], "p/ds")[0][0])

    def test_one_copy_tier_may_leave_the_drive_alone(self):
        rows = [row(rebuild=TESTED), row(location="drive", rebuild=TESTED)]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertTrue(ok, line)
        self.assertIn("1-copy tier", line)

    def test_untested_recipe_is_tier_unknown_one_copy_off_the_mac(self):
        # D50 (Lodewijk 2026-12-08): tier unknown may lose a copy while one counting copy off the Mac remains
        rows = [row(rebuild="rerun job 49"), row(location="drive", rebuild="rerun job 49")]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertTrue(ok, line)
        self.assertIn("tier unknown: 1 copy off the Mac (D50)", line)
        # ...but never its last copy without a recorded exception
        [(ok, line)] = self.gate(rows, "p/ds@hague", "p/ds@drive")[-1:]
        self.assertFalse(ok, line)

    def test_unknown_tier_mac_copy_may_go_when_drive_holds_it(self):
        # the D50 case: free the Mac, the verified drive copy stays (file system checked, no KEEP lease)
        with tempfile.TemporaryDirectory() as d:
            f, g = os.path.join(d, "x.bin"), os.path.join(d, "drive-x.bin")
            for p_ in (f, g):
                with open(p_, "wb") as fh:
                    fh.write(b"\0" * 100)
            [(ok, line)] = self.gate([row(location="mac", path=f), row(location="drive", path=g)],
                                     "p/ds@mac", fs=True)
        self.assertTrue(ok, line)
        self.assertIn("tier unknown: 1 copy off the Mac (D50)", line)

    def test_unknown_tier_needs_a_copy_off_the_mac(self):
        [(ok, line)] = self.gate([row(), row(location="mac")], "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("no counting copy off the Mac would remain (only: mac)", line)

    def test_hf_counts_once_at_delete(self):
        rows = [row(**{"class": "irreplaceable"}), row(location="hf-private", **{"class": "irreplaceable"}),
                row(location="hf-public", **{"class": "irreplaceable"})]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("remaining verified copies: hf (1)", line)

    def test_stale_remaining_copy_means_ask(self):
        # storage-rules: remaining checks under 7 days; older -> ask; over 30 -> ask with a warning
        rows = [row(**{"class": "irreplaceable"}), row(location="drive", verified_at="2026-10-12", **{"class": "irreplaceable"}), row(location="mac", **{"class": "irreplaceable"})]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertFalse(ok)
        self.assertTrue(line.startswith("ASK"), line)
        self.assertIn("14 days", line)
        self.assertNotIn("WARNING", line)
        rows[1]["verified_at"] = "2026-09-01"
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertIn("WARNING", line)
        # a fresh spare copy is enough: the freshest two decide
        rows.append(row(location="github", **{"class": "irreplaceable"}))
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertTrue(ok, line)

    def test_unverified_target_is_blocked(self):
        # P026 (2026-11-25): the gate approved deleting an object nobody had checked.
        rows = [row(verified_at="", verified_how=""), row(location="drive"), row(location="mac")]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("target copy is not verified", line)

    def test_target_size_must_match_disk(self):
        d = tmpdir(self)
        (d / "a").write_bytes(b"x" * 60)
        (d / "b").write_bytes(b"x" * 40)
        rows = [row(location="mac", path=str(d)), row(location="drive", path=str(d)), row(location="hague")]
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertTrue(ok, line)
        rows[0]["bytes"] = "999"
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertFalse(ok)
        self.assertIn("on disk 100 B, register 999 B", line)

    def test_agent_denied_paths_are_not_touched(self):
        # ~/Data_pii: Lodewijk's own check counts; agents never stat it.
        r = row(location="mac", path=dlc.AGENT_DENIED[0] + "/polis/x", **{"class": "pii"})
        e, w = dlc.check([r, row(location="hague", **{"class": "pii"})], TODAY, check_fs=True)
        self.assertEqual(e, [])
        self.assertFalse(any("path missing" in x for x in w))
        self.assertTrue(any("not agent-readable" in x for x in w))

    def test_cli_exit_reflects_only_the_gate(self):
        f = Cli.write(self, dlc.COLUMNS, [row(), row(location="drive"), row(location="mac"),
                                          row(dataset_id="p/bad", location="drive", **{"class": "pii"})])
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(main_on(f, "--no-fs", "--today", "2026-10-26", "--before-delete", "p/ds@hague"), 0)
            self.assertEqual(main_on(f, "--no-fs", "--today", "2026-10-26", "--before-delete", "p/ds@hague",
                                     "--before-delete", "p/ds@mac"), 1)
        self.assertIn("1 errors elsewhere", buf.getvalue())


class CheckerGaps(unittest.TestCase):
    """Storage policy v4.1, section 8 step 3 (approved 2026-12-06): each test fails on 389c0e0."""

    gate = BeforeDelete.gate

    # (a) E2651 (2026-12-06): "#wikipedia-drop-workdata" also matched "...workdata-v2", so both
    # copies counted as deleted and the gate gave 21 false BLOCKs. A selector names one row's
    # path exactly; text that is part of several paths BLOCKs and lists every one of them.
    OLD = "hf://datasets/owner/wikipedia-drop-workdata/ item"
    V2 = "hf://datasets/owner/wikipedia-drop-workdata-v2/ item"

    def hf_rows(self):
        return [row(location="hf-private", path=self.OLD), row(location="hf-private", path=self.V2),
                row(location="drive")]

    def test_a_substring_of_sibling_paths_blocks_and_lists_both(self):
        [(ok, line)] = self.gate(self.hf_rows(), "p/ds@hf-private#wikipedia-drop-workdata")
        self.assertFalse(ok, line)
        self.assertIn(self.OLD, line)
        self.assertIn(self.V2, line)
        self.assertIn("exact path", line)

    def test_a_exact_path_selects_one_row_only(self):
        [(ok, line)] = self.gate(self.hf_rows(), "p/ds@hf-private#" + self.OLD)
        self.assertTrue(ok, line)
        self.assertIn("remaining verified copies: drive, hf (2)", line)
        self.assertIn(self.OLD, line)

    def test_a_substring_of_one_path_is_not_a_selector_either(self):
        # M3 item 1: no substring match at all, even when only one path contains the text.
        [(ok, line)] = self.gate(self.hf_rows(), "p/ds@hf-private#workdata-v2")
        self.assertFalse(ok, line)
        self.assertIn(self.V2, line)
        self.assertNotIn("remaining verified copies", line)

    # (b) P044: the copy on hague was deleted without the gate; the row went to "removed" and the
    # daily check stayed quiet, because a dataset with no live row was treated as history.
    def test_b_last_present_row_removed_is_an_error(self):
        e, _ = run([row(location="drive", status="removed"), row(status="removed")])
        self.assertTrue(any("p/ds" in x and "every row is removed" in x for x in e), e)

    def test_b_recorded_retirement_or_rebuildable_cache_is_quiet(self):
        e, w = run([row(status="removed", note="hague copy deleted | retired: E1781")])
        self.assertEqual((e, w), ([], []))
        e, w = run([row(status="removed", **{"class": "cache"}, rebuild=TESTED)])
        self.assertEqual((e, w), ([], []))
        # a reference that names no decision is not a record
        e, _ = run([row(status="removed", note="retired: yes")])
        self.assertTrue(e)

    # (c) P047 part 2: a stale DATA-LOCATIONS.tsv on the drive had the same row count as the
    # canonical one, so a count comparison could not tell them apart. Only the canonical path is read.
    def test_c_tsv_at_another_path_is_refused_even_with_equal_row_count(self):
        rows = [row(), row(location="drive"), row(location="mac")]
        canonical = Cli.write(self, dlc.COLUMNS, rows)
        other = Cli.write(self, dlc.COLUMNS, rows)  # same content, same row count
        buf = io.StringIO()
        with mock.patch.object(dlc, "CANONICAL_TSV", canonical, create=True), redirect_stdout(buf):
            self.assertEqual(dlc.main([canonical, "--no-fs", "--today", "2026-10-26"]), 0)
            self.assertEqual(dlc.main([other, "--no-fs", "--today", "2026-10-26"]), 2)
            self.assertEqual(dlc.main([other, "--no-fs", "--today", "2026-10-26",
                                       "--before-delete", "p/ds@hague"]), 2)
        self.assertIn("not the canonical register", buf.getvalue())

    # (d) E1728: KEEP marks on rows were checked by a separate grep that was skipped (P044).
    def keep_rows(self, note, owner="X"):
        return [row(note=note, owner=owner), row(location="drive"), row(location="mac")]

    def test_d_keep_mark_on_the_target_row_blocks(self):
        for note in ("KEEP: vintage comparison (E1742)",
                     "laptop copy | KEEP: vintage comparison (E1742)",
                     "repo 1.58 GB (ADR-02). KEEP (DDR-00). Commits not on GitHub",
                     "SAFETY COPY, KEEP until a third copy exists",
                     # hague's own list (E2093, E2730): ADR-02 greps it on the host
                     "E2093 ADR-02: present 12-01, 6 files, on KEEP-NO-FREE (names only)"):
            [(ok, line)] = self.gate(self.keep_rows(note), "p/ds@hague")
            self.assertFalse(ok, note)
            self.assertIn("KEEP mark", line)
        # the same data without the mark passes: the mark is what blocks
        [(ok, line)] = self.gate(self.keep_rows("kept on the ADR-02 keep list"), "p/ds@hague")
        self.assertTrue(ok, line)

    def test_d_keep_mark_on_another_row_does_not_block(self):
        rows = [row(), row(location="drive", note="KEEP: vintage"), row(location="mac")]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertTrue(ok, line)

    def test_d_only_the_setter_lifts_a_mark(self):
        # D42 (Lodewijk, 2026-12-06): a mark set on his instruction is lifted only by him; a mark
        # a director set itself, by that director; logged, and the row records who set it.
        # The lift is written as "KEEP-LIFTED YYYY-MM-DD by <lifter> (set by <setter>)".
        # PROVISIONAL: the match rule for the mark itself is still open (v5 section 7 point 3).
        def lift(text, owner="WDR-00"):
            return self.gate(self.keep_rows("laptop copy | " + text, owner=owner), "p/ds@hague")[0]
        ok, line = lift("KEEP-LIFTED 2026-10-06 by WDR-00 (set by WDR-00): E2700")
        self.assertTrue(ok, line)
        ok, line = lift("KEEP-LIFTED 2026-10-06 by Lodewijk (set by Lodewijk): D42")
        self.assertTrue(ok, line)
        # the owning director cannot lift a mark set on Lodewijk's instruction
        ok, line = lift("KEEP-LIFTED 2026-10-06 by WDR-00 (set by Lodewijk)")
        self.assertFalse(ok, line)
        self.assertIn("not lifted by the one who set it", line)
        # being the row's owner is not enough: a mark set by another director stays
        ok, line = lift("KEEP-LIFTED 2026-10-06 by WDR-00 (set by WWK-05)")
        self.assertFalse(ok, line)
        # setter not recorded: it may have been his instruction, so only Lodewijk lifts it
        ok, line = lift("KEEP-LIFTED 2026-10-06 by WDR-00")
        self.assertFalse(ok, line)
        self.assertIn("setter not recorded", line)
        ok, line = lift("KEEP-LIFTED 2026-10-06 by Lodewijk")
        self.assertTrue(ok, line)
        # no date: not a logged lift
        ok, line = lift("KEEP-LIFTED by WDR-00 (set by WDR-00)")
        self.assertFalse(ok, line)

    def test_d_keep_lease_file_in_the_folder_blocks(self):
        d = tmpdir(self)
        (d / "data").mkdir()
        (d / "data" / "a").write_bytes(b"x" * 100)
        rows = [row(location="mac", path=str(d / "data")), row(location="drive", path=str(d / "data")),
                row(location="hague")]
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertTrue(ok, line)
        (d / "KEEP").write_text("job wdrop-pull, holder WDR-00\n")  # a lease on the parent covers it
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertFalse(ok, line)
        self.assertIn("KEEP lease", line)
        # without the file system the lease cannot be seen: say so, do not pass silently
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=False)
        self.assertFalse(ok, line)
        self.assertIn("KEEP lease not checked", line)


class LeaseFailClosed(unittest.TestCase):
    """Panel review of 17f09f7 (2026-12-06, M1-M4): the lease check said OK where it never looked.
    Every case here returned OK on 17f09f7. Fail-closed: a lease it could not look for BLOCKs."""

    gate = BeforeDelete.gate

    def tmp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        return Path(t.name)

    def rows_for(self, loc, path):
        # two other verified copies, so only the lease check can block
        return [row(location=loc, path=path, bytes=""), row(location="hague"),
                row(location="hf-private", path="org/x")]

    def assert_blocks(self, rows, target, fs, *phrases):
        [(ok, line)] = self.gate(rows, target, fs=fs)
        self.assertFalse(ok, line)
        for p in phrases:
            self.assertIn(p, line)

    def test_m1_drive_not_mounted_blocks(self):
        # the lease lives on the drive; with the drive away it cannot be seen
        root = self.tmp() / "Research"  # never created: the drive is not mounted
        with mock.patch.object(dlc, "DRIVE_ROOT", str(root)):
            self.assert_blocks(self.rows_for("drive", str(root / "data")), "p/ds@drive", True,
                               "KEEP lease not checked", "not reachable")

    def test_m1_missing_mac_path_blocks(self):
        self.assert_blocks(self.rows_for("mac", str(self.tmp() / "gone")), "p/ds@mac", True,
                           "KEEP lease not checked", "not reachable")

    def test_m1_relative_path_blocks_wherever_it_runs(self):
        self.assert_blocks(self.rows_for("mac", "rel/data"), "p/ds@mac", True,
                           "KEEP lease not checked", "not absolute")

    def test_m1_home_path_is_expanded_before_the_walk(self):
        home = self.tmp()
        (home / "data").mkdir()
        (home / "KEEP").write_text("lease\n")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assert_blocks(self.rows_for("mac", "~/data"), "p/ds@mac", True, "KEEP lease %s" % (home / "KEEP"))

    def test_m2_lease_in_a_subfolder_blocks(self):
        # rm -r on the target takes the leased subfolder with it
        d = self.tmp()
        (d / "data" / "raw").mkdir(parents=True)
        rows = self.rows_for("mac", str(d / "data"))
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertTrue(ok, line)  # no lease anywhere yet
        (d / "data" / "raw" / "KEEP").write_text("lease\n")
        self.assert_blocks(rows, "p/ds@mac", True, "KEEP lease %s" % (d / "data" / "raw" / "KEEP"))

    def test_m4_agent_denied_target_blocks_with_and_without_fs(self):
        d = self.tmp()
        (d / "x").mkdir()
        with mock.patch.object(dlc, "AGENT_DENIED", (str(d),)):
            for fs in (True, False):
                self.assert_blocks(self.rows_for("mac", str(d / "x")), "p/ds@mac", fs,
                                   "KEEP lease not checked", "not agent-readable")

    def test_m3_the_multi_copy_hint_round_trips(self):
        # the BLOCK told the operator to use "#<text from its path>", which (a) now refuses
        paths = ["org/a", "org/a-v2"]
        rows = [row(location="hf-private", path=p) for p in paths] + [row(location="hague"), row(location="drive")]
        [(ok, line)] = self.gate(rows, "p/ds@hf-private")
        self.assertFalse(ok, line)
        self.assertNotIn("text from its path", line)
        self.assertIn("exact path", line)
        for p in paths:
            [(ok, line)] = self.gate(rows, "p/ds@hf-private#" + p)
            self.assertNotIn("no live row", line)

    def test_m3_no_stale_selector_wording_left(self):
        src = (HERE.parent / "data_locations_check.py").read_text()
        for stale in ("PATH_TEXT", "text from its path", "<path text>"):
            self.assertNotIn(stale, src)


class PanelFollowUps(unittest.TestCase):
    """Panel review of 17f09f7 (2026-12-06), M6-M10 and nits. Every test here fails on 1d470fa."""

    gate = BeforeDelete.gate
    keep_rows = CheckerGaps.keep_rows

    def tmp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        return Path(t.name)

    def blocked(self, note):
        [(ok, line)] = self.gate(self.keep_rows(note), "p/ds@hague")
        return not ok, line

    def test_m6_keep_word_boundaries_fail_closed(self):
        # the match rule itself is provisional; these are tokenising accidents that let a mark pass
        for note in ("on NO-FREE-KEEP", "MUST-KEEP", "WDR-00-KEEP list", "KEEP_NO_FREE", "KEEP_UNTIL_2027",
                     "X_KEEP", "KEEPS until 2027", "ÜKEEP", "ＫＥＥＰ (full width)", "KEEP-LIFTED-X 2026-10-01 by Lodewijk"):
            b, line = self.blocked(note)
            self.assertTrue(b, "%s: %s" % (note, line))
        for note in ("keep it for now", "Keep: lower case is no mark", "SAFEKEEPING is no mark",
                     "KEEP-LIFTED 2026-10-01 by Lodewijk"):
            b, line = self.blocked(note)
            self.assertFalse(b, "%s: %s" % (note, line))

    def test_m6_a_prefixed_lift_is_not_a_silent_pass(self):
        b, line = self.blocked("NOT-KEEP-LIFTED")
        self.assertTrue(b, line)

    def test_m7_keep_reason_comes_before_verify_reasons(self):
        rows = [row(verified_at="", verified_how="", note="KEEP: vintage"), row(location="drive"), row(location="mac")]
        [(ok, line)] = self.gate(rows, "p/ds@hague")
        self.assertFalse(ok)
        self.assertIn("KEEP mark", line)
        self.assertNotIn("verify it first", line)
        d = self.tmp()
        (d / "a").write_bytes(b"x" * 100)
        (d / "KEEP").write_text("lease\n")  # the lease file itself changes the size on disk
        rows = [row(location="mac", path=str(d)), row(location="drive", path=str(d)), row(location="hague")]
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertFalse(ok)
        self.assertIn("KEEP lease", line)
        self.assertNotIn("re-verify", line)

    def test_m8_no_fs_lease_line_once_and_no_lift_text(self):
        rows = [row(location="mac", path="/m/a"), row(location="mac", path="/m/a", verified_at="2026-10-21"),
                row(location="drive"), row(location="hague")]
        [(ok, line)] = self.gate(rows, "p/ds@mac")
        self.assertFalse(ok)
        self.assertEqual(line.count("KEEP lease not checked"), 1, line)
        self.assertNotIn("KEEP-LIFTED", line)

    def test_m9_lease_above_a_symlinks_real_folder_blocks(self):
        d = self.tmp()
        (d / "real" / "data").mkdir(parents=True)
        (d / "real" / "KEEP").write_text("lease\n")
        (d / "links").mkdir()
        (d / "links" / "data").symlink_to(d / "real" / "data")
        rows = [row(location="mac", path=str(d / "links" / "data"), bytes=""), row(location="hague"),
                row(location="hf-private", path="org/x")]
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertFalse(ok, line)
        self.assertIn("KEEP lease", line)

    def test_m10_retired_must_start_a_note_segment(self):
        e, _ = run([row(status="removed", note="NOT retired: E1781")])
        self.assertTrue(any("every row is removed" in x for x in e), e)
        for note in ("Retired: E1781", "retired: D42", "moved | retired: P047"):
            e, _ = run([row(status="removed", note=note)])
            self.assertFalse(any("every row is removed" in x for x in e), (note, e))

    def test_lift_date_must_be_a_real_past_date(self):
        for note in ("KEEP-LIFTED 2026-99-99 by Lodewijk", "KEEP-LIFTED 2099-01-01 by Lodewijk"):
            b, line = self.blocked(note)
            self.assertTrue(b, note)
            self.assertIn("date", line)

    def test_selector_matching_nothing_lists_the_live_paths(self):
        rows = [row(location="drive", path="/v/a"), row(location="drive", path="/v/b"), row(location="hague")]
        [(ok, line)] = self.gate(rows, "p/ds@drive#zzz")
        self.assertFalse(ok)
        self.assertIn("/v/a", line)
        self.assertIn("/v/b", line)

    def test_trailing_slash_is_one_path(self):
        rows = [row(location="drive", path="/v/a"), row(location="drive", path="/v/a/", verified_at="2026-10-21"),
                row(location="hague"), row(location="mac")]
        [(ok, line)] = self.gate(rows, "p/ds@drive")
        self.assertNotIn("live copies at", line)

    def test_lease_that_is_a_folder_blocks(self):
        d = self.tmp()
        (d / "data").mkdir()
        (d / "KEEP").mkdir()
        rows = [row(location="mac", path=str(d / "data"), bytes=""), row(location="hague"),
                row(location="hf-private", path="org/x")]
        [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertFalse(ok, line)
        self.assertIn("KEEP lease", line)

    def test_lease_that_cannot_be_looked_at_blocks(self):
        d = self.tmp()
        (d / "data").mkdir()
        rows = [row(location="mac", path=str(d / "data"), bytes=""), row(location="hague"),
                row(location="hf-private", path="org/x")]
        real = os.lstat

        def lstat(p, *a, **kw):
            if os.path.basename(str(p)) == "KEEP" and str(p).startswith(str(d)):
                raise PermissionError(13, "Permission denied", str(p))
            return real(p, *a, **kw)
        with mock.patch.object(dlc.os, "lstat", lstat):
            [(ok, line)] = self.gate(rows, "p/ds@mac", fs=True)
        self.assertFalse(ok, line)
        self.assertIn("KEEP lease not checked", line)


if __name__ == "__main__":
    unittest.main()
