"""Tests for storage_daily.py (storage policy v5, M9; Annex C step 9 "Remote check").

Annex C 9: the daily check flags a remote row that turned `removed` with no plan digest, and a
remote row with a receipt over 14 days. Toolforge is scratch space only (Lodewijk, 2026-12-07):
its rows are never flagged. M9: one background job at a time, on mains power, after the slot
holder. MutantControls: each check removed, its test must fail.

Run: python3 -m unittest agent-tooling.scripts.tests.test_storage_daily
"""
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "storage_daily.py"
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or tempfile.gettempdir())
COLS = ["dataset_id", "project", "owner", "what", "class", "location", "path", "bytes", "sha256_manifest",
        "verified_at", "verified_how", "keep_register", "rebuild", "status", "updated_at", "updated_by", "note"]
TODAY = date(2026, 12, 20)
D = "ab" * 32


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


daily = load(SCRIPT, "storage_daily_under_test")


def row(loc, status="present", verified="2026-12-18", updated="2026-12-18", note="", ds="p/d"):
    r = {c: "" for c in COLS}
    r.update(dataset_id=ds, location=loc, path="/srv/x", status=status, verified_at=verified,
             updated_at=updated, note=note)
    return r


class Base(unittest.TestCase):
    M = daily

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="daily-", dir=TEST_ROOT))
        self.ran = []
        self.power = True
        self.cfg = self.M.Cfg(self.tmp, today=lambda: TODAY, on_power=lambda: self.power,
                              steps=[("a", ["a"]), ("b", ["b"])],
                              runner=lambda argv: (self.ran.append(argv[0]) or (0, "ok")))
        os.makedirs(os.path.dirname(self.cfg.register))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def check(self, rows, digests=()):
        return self.M.remote_check(rows, set(digests), TODAY)


class TestStep9Remote(Base):
    def test_S9_remote_row_turned_removed_without_a_plan_digest_is_flagged(self):
        out = self.check([row("hague", status="removed", updated="2026-12-19")])
        self.assertEqual(len(out), 1)
        self.assertIn("INCIDENT", out[0])
        self.assertEqual(self.check([row("hague", status="removed", note="plan " + D)], [D]), [])

    def test_S9_a_digest_the_custody_log_does_not_know_does_not_count(self):
        out = self.check([row("hague", status="removed", note="plan " + D)], [])
        self.assertIn("INCIDENT", out[0])

    def test_S9_remote_row_with_a_receipt_over_14_days_is_flagged(self):
        out = self.check([row("hf-private", verified="2026-12-01")])
        self.assertIn("over 14 days", out[0])
        self.assertEqual(self.check([row("hf-private", verified="2026-12-10")]), [])

    def test_toolforge_is_scratch_only_and_never_flagged(self):
        rows = [row("toolforge", verified="2025-01-01", note="keep_register yes"),
                row("toolforge", status="removed", updated="2026-12-19")]
        rows[0]["keep_register"] = "yes"
        self.assertEqual(self.check(rows), [])

    def test_mac_and_drive_rows_are_not_remote(self):
        self.assertEqual(self.check([row("mac", verified="2025-01-01"), row("drive", status="removed")]), [])

    def baseline_of(self, rows):
        Path(self.cfg.register).write_text("\t".join(COLS) + "\n" + "".join(
            "\t".join(r[c] for c in COLS) + "\n" for r in rows))
        os.makedirs(os.path.dirname(self.cfg.remote_baseline), exist_ok=True)
        return self.M.write_baseline(self.cfg)

    def test_E2995_removals_from_before_custody_are_baselined_and_later_ones_still_flagged(self):
        # naive (main 1311cbd): every remote removal of the last 14 days was an INCIDENT
        old = [row("hague", status="removed", updated="2026-12-08", ds="p/old"),
               row("hf-private", status="removed", updated="2026-12-01", ds="p/old2")]
        n, sha = self.baseline_of(old + [row("hague", ds="p/live"), row("mac", status="removed", ds="p/mac"),
                                         row("toolforge", status="removed", ds="p/tf")])
        self.assertEqual(n, 2)
        self.assertEqual(len(sha), 64)
        base = self.M.read_baseline(self.cfg.remote_baseline)
        today = lambda rows, d=(): self.M.remote_check(rows, set(d), TODAY, base)
        self.assertEqual(today(old), [])
        new = row("hague", status="removed", updated="2026-12-19", ds="p/new")
        self.assertIn("INCIDENT", today([new])[0])                       # a removal after the baseline
        self.assertEqual(today([dict(new, note="plan " + D)], [D]), [])  # one with its plan digest
        backdated = row("hague", status="removed", updated="2026-12-08", ds="p/back")
        self.assertIn("INCIDENT", today([backdated])[0])                 # not listed: its date does not help
        edited = dict(old[0], updated_at="2026-12-19")
        self.assertIn("INCIDENT", today([edited])[0])                    # a listed row edited since
        self.assertEqual(self.M.remote_findings(self.cfg), [])           # read from the file in a run

    def test_E2995_the_baseline_is_written_once_and_a_missing_one_checks_every_row(self):
        # naive (main 1311cbd): no baseline, no one-time writer
        old = [row("hague", status="removed", updated="2026-12-08", ds="p/old")]
        self.baseline_of(old)
        before = Path(self.cfg.remote_baseline).read_bytes()
        with self.assertRaises(FileExistsError):
            self.M.write_baseline(self.cfg)                              # never overwrites
        self.assertEqual(Path(self.cfg.remote_baseline).read_bytes(), before)
        os.remove(self.cfg.remote_baseline)
        self.assertIn("INCIDENT", self.M.remote_findings(self.cfg)[0])   # missing: checked as before
        Path(self.cfg.remote_baseline).write_text("dataset_id\tpath\np/old\t/srv/x\n")
        out = self.M.remote_findings(self.cfg)                           # wrong header: said, and checked
        self.assertIn("remote baseline not readable", out[0])
        self.assertIn("INCIDENT", out[1])

    def test_the_digest_is_read_from_the_custody_log(self):
        os.makedirs(os.path.dirname(self.cfg.custody_log))
        with open(self.cfg.custody_log, "w") as f:
            f.write(json.dumps({"event": "plan", "digest": D}) + "\nnot json\n")
        self.assertEqual(self.M.known_digests(self.cfg.custody_log), {D})


class TestM9(Base):
    def test_M9_on_battery_the_job_is_deferred(self):
        self.power = False
        code, lines = self.M.run(self.cfg)
        self.assertEqual(self.ran, [])
        self.assertIn("battery", "\n".join(lines))

    def test_a_job_put_off_for_days_says_so(self):
        self.power = False
        os.makedirs(os.path.join(self.cfg.reports, "balance"))
        for day, text in (("2026-12-18", "Last full run 2 day(s) ago"), (None, "FLAG: no full run")):
            snap = os.path.join(self.cfg.reports, "balance", "%s.json" % day)
            if day:
                Path(snap).write_text("{}")
            self.assertIn(text, self.M.run(self.cfg)[1][-1])
            if day:
                os.rename(snap, snap.replace("12-18", "12-11"))
                self.assertIn("FLAG: Last full run 9 day(s) ago", self.M.run(self.cfg)[1][-1])
                os.remove(snap.replace("12-18", "12-11"))

    def test_M9_the_slot_holder_goes_first(self):
        os.makedirs(os.path.dirname(self.cfg.slot_lock), exist_ok=True)
        Path(self.cfg.slot_lock).write_text("{}")
        self.M.run(self.cfg)
        self.assertEqual(self.ran, [])

    def test_M9_one_run_at_a_time(self):
        os.makedirs(os.path.dirname(self.cfg.lock), exist_ok=True)
        fd = os.open(self.cfg.lock, os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            code, lines = self.M.run(self.cfg)
        finally:
            os.close(fd)
        self.assertEqual(self.ran, [])
        self.assertEqual(code, 1)

    def test_steps_run_in_order_and_the_report_is_written(self):
        Path(self.cfg.register).write_text("\t".join(COLS) + "\n")
        code, lines = self.M.run(self.cfg)
        self.assertEqual(self.ran, ["a", "b"])
        self.assertTrue(os.path.exists(os.path.join(self.cfg.reports, "2026-12-20.md")))

    def run_with(self, rows=(), **codes):
        """run() with the named steps answering (exit code, output)."""
        Path(self.cfg.register).write_text("\t".join(COLS) + "\n" + "".join(
            "\t".join(r.get(c, "") for c in COLS) + "\n" for r in rows))
        self.cfg.runner = lambda argv: codes.get(argv[0], (0, "ok"))
        return self.M.run(self.cfg)

    def test_R10_findings_exit_0_and_are_named_on_the_second_line(self):
        old = drow("p/x", "hague", updated="2026-10-01")              # a stale remote receipt: a finding
        code, lines = self.run_with([old], a=(1, "refused 3"))
        self.assertEqual((code, lines[1]), (0, "Findings: a, remote check. Failed: none."))

    def test_R10_a_part_that_did_not_do_its_work_exits_1(self):
        crash = "Traceback (most recent call last):\n  ...\nTypeError: x"
        for answer in ((1, crash), (2, "usage"), (127, "no such file")):
            code, lines = self.run_with(a=(1, "refused 3"), b=answer)
            self.assertEqual((code, lines[1]), (1, "Findings: a. Failed: b."), answer)
        os.remove(self.cfg.register)
        self.cfg.runner = lambda argv: (0, "ok")
        code, lines = self.M.run(self.cfg)
        self.assertEqual((code, lines[1]), (1, "Findings: none. Failed: remote check, balance report."))

    def test_R16_scratch_folders_without_a_marker_become_one_line(self):
        real = os.path.join(self.tmp, "repos", "r", ".claude", "worktrees")
        for n in ("w1", "w2"):
            os.makedirs(os.path.join(real, n, ".claude", "scratch"))
        os.symlink(os.path.join(self.tmp, "repos"), os.path.join(self.tmp, "same"))
        out = ["custody.py sha256 x"]
        for top in ("repos", "same"):
            for n in ("w1", "w2"):
                p = os.path.join(self.tmp, top, "r", ".claude", "worktrees", n, ".claude", "scratch")
                out.append("refused  %s: scratch root %s has no root marker .custody-scratch-root" % (p, p))
        out.append("refused  /x/job: a register row lies at or under it")
        _, lines = self.run_with(a=(0, "\n".join(out)))
        text = "\n".join(lines)
        self.assertEqual(text.count("no root marker"), 0)
        self.assertIn("not looked at: 2 worktree scratch folder(s) without a root marker (nothing to do): w1, w2", text)
        self.assertIn("refused  /x/job: a register row lies at or under it", text)


NOW = 1797163200.0          # 2026-12-13 12:00 UTC; fixtures only use differences
DAY = 86400.0


def drow(ds, loc, cls="derived", owner="O1", status="present", manifest="", keep="", updated="2026-11-01",
         rebuild="", bytes_="0", path=None):
    r = {c: "" for c in COLS}
    r.update(dataset_id=ds, location=loc, path=path or "/x/" + ds + "/" + loc, status=status, owner=owner,
             sha256_manifest=manifest, keep_register=keep, updated_at=updated, rebuild=rebuild,
             bytes=bytes_, verified_at=updated)
    r["class"] = cls
    return r


class TestBalance(Base):
    """Lodewijk, 2026-12-08 (E2865), via AAA-00: report what is stuck and whether space keeps up."""

    def stuck_fixture(self, wt_exists=True):
        parent = "a register row at a parent path covers the target: /data/p (p/x)"
        keep = "KEEP lease: /data/k/KEEP"
        ev = [
            {"event": "plan", "target": "/t1", "blocks": [parent], "epoch": NOW - 8 * DAY, "digest": "d1"},
            {"event": "plan", "target": "/t1", "blocks": [parent], "epoch": NOW - 1 * DAY, "digest": "d1b"},
            {"event": "plan", "target": "/t2", "blocks": [keep], "epoch": NOW - 9 * DAY, "digest": "d2"},
            {"event": "plan", "target": "/t3", "blocks": [keep], "epoch": NOW - 2 * DAY, "digest": "d3"},
            {"event": "plan", "target": "/t4", "blocks": [keep], "epoch": NOW - 9 * DAY, "digest": "d4"},
            {"event": "plan", "target": "/t4", "blocks": [], "epoch": NOW - 3 * DAY, "digest": "d4b"},
            {"event": "plan", "target": "/t5", "blocks": ["something new nobody mapped"], "epoch": NOW - 8 * DAY},
            {"event": "purge-skip", "entry": "/trash/e1", "why": "no apply of this entry in the custody log",
             "epoch": NOW - 10 * DAY},
        ]
        wt = os.path.join(self.tmp, "repo", ".claude", "worktrees", "w1")
        if wt_exists:
            os.makedirs(wt)
        retire = [{"event": "refused", "worktree": wt, "why": "receipts wait for ingest: r1.json",
                   "time": __import__("time").strftime("%Y-%m-%d %H:%M:%S",
                                                       __import__("time").localtime(NOW - 8 * DAY))}]
        exists = lambda p: p == "/trash/e1" or os.path.lexists(p)
        return self.M.stuck(ev, retire, NOW, exists=exists)

    def test_B1_blocks_older_than_7_days_are_listed_by_reason(self):
        items = self.stuck_fixture()
        whats = sorted(i["what"] for i in items)
        self.assertIn("/t1", whats)
        self.assertIn("/t2", whats)
        self.assertIn("/trash/e1", whats)
        self.assertTrue(any("w1" in w for w in whats))
        self.assertNotIn("/t3", whats)                     # blocked 2 days only
        lines = "\n".join(self.M.stuck_lines(items))
        self.assertIn("### ", lines)                       # grouped by reason

    def test_B1_a_block_that_cleared_is_not_listed(self):
        whats = [i["what"] for i in self.stuck_fixture(wt_exists=False)]
        self.assertNotIn("/t4", whats)                     # a later plan had no block
        self.assertFalse(any("w1" in w for w in whats))    # the worktree is gone

    def test_B1_each_block_names_the_command_that_clears_it_or_no_command(self):
        by = {i["what"]: i["command"] for i in self.stuck_fixture()}
        self.assertEqual(by["/t1"].split("  ")[0], "custody.py retire /data/p")
        self.assertEqual(by["/t2"], "no command: Lodewijk")
        self.assertEqual(by["/t5"], "no command: Lodewijk")       # unmapped: never invented
        self.assertEqual(by["/trash/e1"], "no command: Lodewijk")
        self.assertEqual([c for w, c in by.items() if "w1" in w], ["custody.py ingest"])

    def test_B2_weekly_balance_freed_vs_added_per_location(self):
        old = {"rows": {"mac": {"a": 100, "b": 50}, "drive": {"c": 10}}, "free": {"mac": 1000, "drive": 5000},
               "stuck": 3, "date": "2026-12-13"}
        new = {"rows": {"mac": {"a": 100, "d": 30}, "drive": {"c": 10, "e": 5}}, "free": {"mac": 900, "drive": None},
               "stuck": 5, "date": "2026-12-20"}
        text = "\n".join(self.M.balance_lines(old, new))
        self.assertIn("mac: added 30 B, freed 50 B, net -20 B", text)
        self.assertIn("drive: added 5 B, freed 0 B, net +5 B", text)
        self.assertIn("stuck list: 3 -> 5", text)

    def test_B2_the_balance_compares_with_the_snapshot_from_a_week_ago(self):
        Path(self.cfg.register).write_text("\t".join(COLS) + "\n")
        days = [date(2026, 12, 1), date(2026, 12, 3), date(2026, 12, 8)]
        for d in days:
            cfg = self.M.Cfg(self.tmp, today=lambda d=d: d, on_power=lambda: True, steps=[],
                             runner=lambda argv: (0, ""), free=lambda p: 10 ** 9, drive=None)
            code, lines = self.M.run(cfg)
        text = "\n".join(lines)
        self.assertIn("since 2026-12-01", text)
        rep3 = Path(self.cfg.reports, "2026-12-03.md").read_text()
        self.assertIn("no snapshot from 7 days ago yet", rep3)

    def test_B3_unknown_tier_over_14_days_is_listed_by_owner(self):
        rows = [drow("p/old", "mac", owner="A", updated="2026-11-01"),
                drow("p/young", "mac", owner="B", updated="2026-12-15"),
                drow("p/tested-text", "drive", owner="B", updated="2026-10-01", rebuild="tested 2026-11-01")]
        out = self.M.untiered(rows, set(), TODAY)
        self.assertEqual(sorted(out), ["A", "B"])
        self.assertEqual([d for d, _, _ in out["A"]], ["p/old"])
        self.assertEqual([d for d, _, _ in out["B"]], ["p/tested-text"])   # free text is no tier (12-08)

    def test_B3_a_tiered_class_or_a_tier_set_by_the_tool_is_not_listed(self):
        rows = [drow("p/irr", "mac", cls="irreplaceable"), drow("p/paper", "drive", cls="paper-output"),
                drow("p/set", "mac")]
        self.assertEqual(self.M.untiered(rows, {"p/set"}, TODAY), {})

    def test_B4_the_verify_queue_counts_local_rows_without_a_manifest(self):
        rows = [drow("p/a", "mac"), drow("p/b", "drive", manifest=D), drow("p/c", "hague"),
                drow("p/d", "mac", status="removed"), drow("p/e", "drive", manifest="SHA256SUMS (in folder)")]
        self.assertEqual(self.M.backlog(rows)["verify"], 2)

    def test_B4_the_seal_queue_counts_irreplaceable_personal_and_paper_output_without_a_sealed_drive_row(self):
        rows = [drow("p/s", "drive", cls="irreplaceable", keep="sealed"), drow("p/s", "mac", cls="irreplaceable"),
                drow("p/u", "drive", cls="irreplaceable"), drow("p/w", "mac", cls="paper-output"),
                drow("p/x", "drive", cls="derived"), drow("p/pii", "mac", cls="pii")]
        self.assertEqual(self.M.backlog(rows)["seal"], 3)          # D50(b): personal data is sealed too

    def test_V4R5_old_snapshots_are_removed_only_by_date_name_and_never_through_a_symlink(self):
        folder = os.path.join(self.cfg.reports, "balance")
        os.makedirs(folder)
        for n in ("2000-01-01.json", "123.json", "notes.json"):
            Path(folder, n).write_text("{}")
        snap = {"date": "2026-12-20", "rows": {}, "free": {}, "stuck": 0}
        self.M.save_snapshot(self.cfg, snap)
        self.assertEqual(sorted(os.listdir(folder)), ["123.json", "2026-12-20.json", "notes.json"])
        shutil.rmtree(folder)
        data = os.path.join(self.tmp, "datafolder")
        os.makedirs(data)
        Path(data, "2000-01-01.json").write_text("{}")
        os.symlink(data, folder)
        with self.assertRaises(Exception):
            self.M.save_snapshot(self.cfg, snap)
        self.assertEqual(sorted(os.listdir(data)), ["2000-01-01.json"])

    def test_V4R6_commands_quote_values_from_the_log(self):
        evil = "/x`; rm -rf ~/precious; `"
        ev = [{"event": "plan", "target": evil, "blocks": ["the row has no manifest"], "epoch": NOW - 9 * DAY,
               "digest": "zz"}]
        items = self.M.stuck(ev, [], NOW)
        import shlex
        self.assertEqual(items[0]["command"].split("  ")[0], "custody.py verify " + shlex.quote(evil))
        self.assertIn("not on disk", items[0]["command"])
        text = "\n".join(self.M.stuck_lines(items))
        self.assertNotIn("`; rm", text.replace(shlex.quote(evil), ""))
        ev = [{"event": "plan", "target": "/t", "blocks": ["below the minimum"], "epoch": NOW - 9 * DAY,
               "digest": "x; rm -rf /"}]
        self.assertNotIn("rm -rf", self.M.stuck(ev, [], NOW)[0]["command"])

    def test_D53_6_everything_kept_shows_up_in_the_daily_report(self):
        kept = os.path.join(self.tmp, "wt-kept")
        gone = os.path.join(self.tmp, "wt-gone")
        later = os.path.join(self.tmp, "wt-removed")
        os.makedirs(kept)
        os.makedirs(later)
        ev = [{"event": "refused", "worktree": kept, "why": "ignored leftover keeps the worktree: a.csv (never-cache file type)",
               "time": "2026-12-19 10:00:00"},
              {"event": "refused", "worktree": gone, "why": "x", "time": "2026-12-19 10:00:00"},
              {"event": "refused", "worktree": later, "why": "y", "time": "2026-12-18 10:00:00"},
              {"event": "removed", "worktree": later, "time": "2026-12-19 10:00:00"}]
        self.assertTrue(hasattr(self.M, "kept_worktrees"), "the daily report has no kept-worktree list")
        lines = self.M.kept_lines(self.M.kept_worktrees(ev))
        text = "\n".join(lines)
        self.assertIn("wt-kept", text)
        self.assertIn("never-cache file type", text)
        self.assertNotIn("wt-gone", text)
        self.assertNotIn("wt-removed", text)

    # D54 part 3 and D55: the trash, its flags, and the offload job.
    def staged_entry(self, name="1-.venv", files=None, owner="WDR-00", origin="/w/.venv", age_days=0):
        entry = os.path.join(self.cfg.staging, "2026-12-20", name)
        payload = os.path.join(entry, "payload", os.path.basename(origin))
        for rel, data in (files or {"lib/ok.py": b"x"}).items():
            p = os.path.join(payload, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            Path(p).write_bytes(data)
        Path(entry, "entry.json").write_text(json.dumps({"kind": "worktree-cache", "origin": origin,
                                                         "owner": owner, "worktree": "/w"}))
        t = NOW - age_days * DAY
        os.utime(entry, (t, t))
        return entry

    def trash_cfg(self, **kw):
        if not hasattr(self.M, "trash_report"):
            self.fail("storage_daily has no trash report")
        flagger = lambda root, rels: [(r, "parquet magic bytes") for r in rels
                                      if Path(root, r).read_bytes()[:4] == b"PAR1"]
        accounted = lambda root: (lambda rel: not rel.endswith(".unrecorded"))
        base = dict(today=lambda: TODAY, now=lambda: NOW, flagger=flagger, accounted=accounted,
                    limits={"offload_wait_bytes": 10, "offload_wait_days": 2, "offload_silence_hours": 24})
        base.update(kw)
        cfg = self.M.Cfg(self.tmp, **base)
        cfg.drive_trash = os.path.join(self.tmp, "no-drive")   # older code listed the real drive here
        return cfg

    def drive_log(self, *runs, tail=""):
        """Write custody-drive's log: each run is (end epoch, purge exit, offload exit, output)."""
        stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t))
        text = ""
        for end, p, o, out in runs:
            text += "%s start\n%s step purge\n%s%s exit purge %d\n%s step trash-offload\n%s exit trash-offload %d\n" \
                    "%s end purge=%d trash-offload=%d\n" % (stamp(end - 60), stamp(end - 59), out, stamp(end - 30), p,
                                                           stamp(end - 29), stamp(end), o, stamp(end), p, o)
        os.makedirs(os.path.dirname(self.cfg.drive_log), exist_ok=True)
        Path(self.cfg.drive_log).write_text(text + tail)

    def test_E3001_the_daily_run_has_no_purge_step(self):
        # naive (main 5db6a33): the launchd job's python ran purge and met EPERM on the drive (12-09)
        steps = self.M.Cfg(self.tmp).steps
        self.assertNotIn("purge", [n for n, _ in steps])
        self.assertFalse([a for _, argv in steps for a in argv if a == "purge"])
        self.assertEqual([n for n, _ in steps], ["ingest", "checker", "reaper", "worktree guard"])

    def test_E3001_the_drive_trash_is_never_listed_only_the_launcher_log_is_read(self):
        # naive (main 5db6a33): trash_report listed /Volumes/Research/.custody-trash itself
        self.cfg = self.trash_cfg()
        os.makedirs(os.path.join(self.cfg.drive_trash, "2026-12-01", "1-.venv"))
        Path(self.cfg.drive_trash, "2026-12-01", "1-.venv", "entry.json").write_text(
            json.dumps({"kind": "worktree-cache", "origin": "/w/on-drive", "owner": "X"}))
        seen = []
        real = self.M.trash_list
        self.M.trash_list = lambda top: seen.append(top) or real(top)
        try:
            self.drive_log((NOW - DAY, 0, 0, "purged 1, skipped 0; free 1 -> 2 bytes\n"))
            caches, off = self.M.trash_report(self.cfg)
        finally:
            self.M.trash_list = real
        self.assertEqual(seen, [self.cfg.staging])
        text = "\n".join(caches)
        self.assertNotIn("/w/on-drive", text)
        self.assertIn("custody-drive's last run", text)
        self.assertIn("purged 1, skipped 0", text)

    def test_E3001_drive_steps_last_ran_is_reported_and_flagged_over_7_days_or_on_a_failed_step(self):
        # naive (main 5db6a33): no such line
        self.cfg = self.trash_cfg()
        line = lambda: [l for l in self.M.trash_report(self.cfg)[1] if "drive steps" in l][0]
        self.assertIn("FLAG: drive steps (custody-drive: purge, trash-offload) never ran", line())
        self.drive_log((NOW - 9 * DAY, 2, 0, ""), (NOW - DAY, 0, 0, ""), tail="x start\n")   # a run in progress
        self.assertTrue(line().startswith("- drive steps last ran 1.0 days ago"), line())
        self.drive_log((NOW - 8 * DAY, 0, 0, ""))
        self.assertIn("FLAG: drive steps last ran 8.0 days ago", line())
        self.drive_log((NOW - DAY, 0, 0, ""), (NOW - 3600, 0, 3, ""))
        self.assertIn("FLAG: drive steps last ran 0.0 days ago", line())
        self.assertIn("trash-offload exit 3", line())

    def test_D54c_a_trashed_cache_with_data_content_is_flagged_with_owner_and_restore(self):
        self.cfg = self.trash_cfg()
        e = self.staged_entry(files={"lib/pkg/interviews.parquet": b"PAR1....", "lib/pkg/ok.py": b"x"})
        text = "\n".join(self.M.trash_report(self.cfg)[0])
        self.assertIn("/w/.venv", text)
        self.assertIn("WDR-00", text)
        self.assertIn("FLAG", text)
        self.assertIn("parquet", text)
        self.assertIn("custody.py restore %s" % e, text)

    def test_D54c_a_payload_file_no_record_accounts_for_is_flagged(self):
        self.cfg = self.trash_cfg()
        self.staged_entry(files={"lib/notes.unrecorded": b"x"})
        text = "\n".join(self.M.trash_report(self.cfg)[0])
        self.assertIn("FLAG", text)
        self.assertIn("not accounted for", text)

    def test_D55_mac_trash_waiting_over_the_limits_is_flagged(self):
        self.cfg = self.trash_cfg()
        self.staged_entry(files={"lib/a.py": b"12345678901"})              # 11 bytes > 10
        self.assertIn("FLAG", "\n".join(self.M.trash_report(self.cfg)[1]))
        self.cfg = self.trash_cfg(limits={"offload_wait_bytes": 10 ** 9, "offload_wait_days": 2,
                                          "offload_silence_hours": 24})
        self.assertNotIn("FLAG: ", "\n".join(l for l in self.M.trash_report(self.cfg)[1] if "waiting" in l))
        self.staged_entry(name="2-old", age_days=3)
        self.assertIn("older than 2 days", "\n".join(self.M.trash_report(self.cfg)[1]))

    def test_D55_an_offload_that_has_not_run_in_24h_is_flagged(self):
        self.cfg = self.trash_cfg()
        os.makedirs(os.path.dirname(self.cfg.custody_log), exist_ok=True)
        Path(self.cfg.custody_log).write_text(json.dumps({"event": "trash-offload", "epoch": NOW - 30 * 3600}) + "\n")
        self.assertIn("has not run in 24 h", "\n".join(self.M.trash_report(self.cfg)[1]))
        Path(self.cfg.custody_log).write_text(json.dumps({"event": "trash-offload", "epoch": NOW - 3600}) + "\n")
        self.assertNotIn("has not run", "\n".join(self.M.trash_report(self.cfg)[1]))

    def test_D54c_only_a_root_owned_locked_custody_py_is_trusted_for_the_flags(self):
        import stat
        st = lambda mode, uid: os.stat_result((mode, 0, 0, 1, uid, 0, 1, 0, 0, 0))
        self.assertTrue(self.M.locked(st(stat.S_IFREG | 0o755, 0)))
        self.assertFalse(self.M.locked(st(stat.S_IFREG | 0o755, 501)), "a user-owned custody.py was trusted")
        self.assertFalse(self.M.locked(st(stat.S_IFREG | 0o775, 0)), "a group-writable custody.py was trusted")
        self.assertFalse(self.M.locked(st(stat.S_IFREG | 0o757, 0)), "an other-writable custody.py was trusted")
        self.assertFalse(self.M.locked(st(stat.S_IFLNK | 0o755, 0)), "a symlinked custody.py was trusted")

    def test_D54c_an_untrusted_custody_py_is_never_run_and_the_cache_is_flagged(self):
        planted = Path(self.tmp, "custody.py")
        ran = Path(self.tmp, "ran")
        planted.write_text("open(%r, 'w').close()\ndef data_flags(root, rels):\n    return []\n" % str(ran))
        old = self.M.CUSTODY
        self.M.CUSTODY = str(planted)                # owned by this user, not root
        try:
            self.cfg = self.trash_cfg(flagger=self.M.installed_data_flags)
            self.staged_entry(files={"lib/interviews.parquet": b"PAR1...."})
            text = "\n".join(self.M.trash_report(self.cfg)[0])
        finally:
            self.M.CUSTODY = old
        self.assertFalse(ran.exists(), "storage_daily ran a custody.py it cannot trust")
        self.assertIn("FLAG", text)
        self.assertIn("content check failed", text)
        self.assertNotIn("nothing flagged", text)

    def test_D55_the_limits_are_settings(self):
        p = HERE.parent.parent / "settings" / "storage-daily.json"
        self.assertTrue(p.exists(), "no settings file for the report's limits")
        s = json.loads(p.read_text())
        self.assertEqual((s["offload_wait_bytes"], s["offload_wait_days"], s["offload_silence_hours"]),
                         (2 * 10 ** 9, 2, 24))
        self.assertEqual(os.path.realpath(getattr(self.M, "SETTINGS", "")), os.path.realpath(p),
                         "the report does not read its limits from the settings file")
        self.assertEqual(self.M.read_limits(self.M.Cfg(self.tmp)), s)

    def test_the_report_has_the_four_sections(self):
        Path(self.cfg.register).write_text("\t".join(COLS) + "\n")
        code, lines = self.M.run(self.cfg)
        text = "\n".join(lines)
        for h in ("## blocked more than 7 days", "## space balance", "## unknown tier", "## backlog",
                  "## worktrees kept by worktree_retire", "## caches in the trash", "## trash offload"):
            self.assertIn(h, text)


CLANG = "/usr/bin/clang"
DRIVE_SRC = HERE.parent / "custody_drive.c"


@unittest.skipUnless(os.path.exists(CLANG), "no clang: the launcher is not built here")
class TestCustodyDrive(unittest.TestCase):
    """E3001: custody-drive takes no arguments and runs exactly the two fixed commands. The test
    build points PYTHON at a recorder and HOME at a test folder with -D; the shipped build
    defines none of them."""
    src = DRIVE_SRC

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="drive-", dir=TEST_ROOT))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, "agent", "notes", "data-locations", "custody"))
        self.rec = os.path.join(self.tmp, "calls.jsonl")
        self.codes = os.path.join(self.tmp, "codes.json")
        fake = os.path.join(self.tmp, "fake-python")
        Path(fake).write_text(
            "#!/usr/bin/python3 -I\nimport json, os, sys\n"
            "open(%r, 'a').write(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}) + '\\n')\n"
            "print('ran', sys.argv[-1])\n"
            "sys.exit(json.load(open(%r)).get(sys.argv[-1], 0) if os.path.exists(%r) else 0)\n"
            % (self.rec, self.codes, self.codes))
        os.chmod(fake, 0o755)
        self.fake = fake
        self.bin = self.build(Path(self.src).read_text(), "-DRUN_UID=%d" % os.getuid())

    def build(self, text, *defs, shipped=False):
        """A test build always runs the recorder, never /usr/bin/python3 with the installed
        custody.py, whatever a mutant does to the uid check (12-09 15:20: one did, and ran the
        real purge and trash-offload against the real home). Only the shipped build has the
        real paths, and it is never run."""
        if not shipped:
            defs = ("-DPYTHON=\"%s\"" % self.fake, "-DCUSTODY=\"/fixed/custody.py\"",
                    "-DTEST_HOME=\"%s\"" % self.home) + defs
        c = os.path.join(self.tmp, "custody_drive_%d.c" % len(os.listdir(self.tmp)))
        Path(c).write_text(text)
        out = c[:-2]
        subprocess.run([CLANG, "-O2", "-Wall", "-Wextra", "-Werror", *defs, "-o", out, c], check=True,
                       capture_output=True)
        return out

    def run_bin(self, *args, binary=None):
        return subprocess.run([binary or self.bin, *args], capture_output=True, text=True,
                              env={"LEAK": "1", "PATH": "/tmp/evil", "PYTHONPATH": "/tmp/evil"})

    def calls(self):
        if not os.path.exists(self.rec):
            return []
        return [json.loads(l) for l in Path(self.rec).read_text().splitlines()]

    def log(self):
        return Path(self.home, "agent", "notes", "data-locations", "custody", "custody-drive.log").read_text()

    def test_it_refuses_any_argument_and_runs_nothing(self):
        for args in (["purge"], ["--help"], [""]):
            r = self.run_bin(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("takes no arguments", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_it_runs_exactly_the_two_commands_with_a_cleared_environment_and_logs_both_exits(self):
        r = self.run_bin()
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual([c["argv"] for c in calls], [["-I", "/fixed/custody.py", "purge"],
                                                     ["-I", "/fixed/custody.py", "trash-offload"]])
        for c in calls:
            self.assertEqual(c["env"].get("HOME"), self.home)
            self.assertEqual(c["env"].get("PATH"), "/usr/bin:/bin:/usr/sbin:/sbin")
            self.assertNotIn("LEAK", c["env"])
            self.assertNotIn("PYTHONPATH", c["env"])
        log = self.log()
        self.assertIn("ran purge", log)
        self.assertRegex(log, r"(?m)^\S+ end purge=0 trash-offload=0$")
        Path(self.codes).write_text(json.dumps({"purge": 3}))               # a failed step: both still run
        r = self.run_bin()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(self.calls()), 4)
        self.assertRegex(self.log(), r"(?m)^\S+ end purge=3 trash-offload=0$")

    def test_it_runs_only_as_its_user(self):
        other = self.build(Path(self.src).read_text(), "-DRUN_UID=%d" % (os.getuid() + 1))
        r = self.run_bin(binary=other)
        self.assertEqual(r.returncode, 2)
        self.assertIn("runs only as uid", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_the_shipped_build_has_the_fixed_paths_and_no_test_hook(self):
        shipped = self.build(Path(self.src).read_text(), shipped=True)
        data = Path(shipped).read_bytes()
        for want in (b"/usr/bin/python3", b"/usr/local/bin/custody.py", b"/agent/notes/data-locations/custody/custody-drive.log",
                     b"PATH=/usr/bin:/bin:/usr/sbin:/sbin"):
            self.assertIn(want, data)
        self.assertNotIn(self.tmp.encode(), data)
        self.assertNotIn(b"/fixed/", data)

    def test_mutants_of_the_launcher_are_caught(self):
        text = Path(self.src).read_text()
        for old, new, test in (
                ("    if (argc != 1) {", "    if (0) {", "test_it_refuses_any_argument_and_runs_nothing"),
                ("rc = posix_spawn(&pid, PYTHON, &fa, NULL, argv, envp);",
                 "extern char **environ; rc = posix_spawn(&pid, PYTHON, &fa, NULL, argv, environ);",
                 "test_it_runs_exactly_the_two_commands_with_a_cleared_environment_and_logs_both_exits"),
                ('    offload = run(logfd, envp, "trash-offload");', '    offload = purge ? 0 : run(logfd, envp, "trash-offload");',
                 "test_it_runs_exactly_the_two_commands_with_a_cleared_environment_and_logs_both_exits"),
                ("    if (getuid() != RUN_UID) {", "    if (0) {", "test_it_runs_only_as_its_user")):
            with self.subTest(old):
                self.assertEqual(text.count(old), 1)
                d = os.path.realpath(tempfile.mkdtemp(prefix="drive-mutant-", dir=TEST_ROOT))
                try:
                    Path(d, "custody_drive.c").write_text(text.replace(old, new))
                    cls = type("MutantDrive", (TestCustodyDrive,), {"src": os.path.join(d, "custody_drive.c")})
                    res = unittest.TestResult()
                    cls(test).run(res)
                    self.assertFalse(res.wasSuccessful(), "mutant survived: %s" % new)
                finally:
                    shutil.rmtree(d, ignore_errors=True)


class TestInvocation(unittest.TestCase):
    def test_the_launchd_template_runs_the_daily_job(self):
        import plistlib
        tpl = HERE.parent.parent / "settings" / "launchd" / "org.agent.storage-daily.plist.in"
        text = tpl.read_text().replace("@HOME@", "/h").replace("@REPO@", "/r")
        plist = plistlib.loads(text.encode())
        self.assertEqual(plist["Label"], "org.agent.storage-daily")
        self.assertEqual(plist["ProgramArguments"],
                         ["/usr/bin/python3", "-I", "/r/agent-tooling/scripts/storage_daily.py", "run"])
        self.assertNotIn("@", text)

    def test_bare_invocation_is_refused_with_usage(self):
        r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Usage:", r.stdout)


MUTANTS = [
    ("TestM9.test_a_job_put_off_for_days_says_so", '"FLAG: " if ago > 3 else ""', '""'),
    ("TestM9.test_R10_findings_exit_0_and_are_named_on_the_second_line",
     "        return (1 if parts[\"failed\"] else 0), write_report(cfg, today, lines)",
     "        return (1 if parts[\"failed\"] or rf else 0), write_report(cfg, today, lines)"),
    ("TestM9.test_R10_a_part_that_did_not_do_its_work_exits_1",
     " and \"Traceback (most recent call last)\" not in out", ""),
    ("TestM9.test_R16_scratch_folders_without_a_marker_become_one_line",
     "        folders[os.path.realpath(m.group(1))] = True", "        folders[m.group(1)] = True"),
    ("TestBalance.test_E3001_the_daily_run_has_no_purge_step",
     '            ("reaper", [custody, "reaper"]),',
     '            ("purge", [custody, "purge"]),\n            ("reaper", [custody, "reaper"]),'),
    ("TestBalance.test_E3001_the_drive_trash_is_never_listed_only_the_launcher_log_is_read",
     "    for entry, meta in staged:",
     "    for entry, meta in staged + trash_list(cfg.drive_trash):"),
    ("TestBalance.test_E3001_the_drive_trash_is_never_listed_only_the_launcher_log_is_read",
     '    caches += ["drive trash: not read by this job (TCC); custody-drive\'s last run:"] + (body or ["    none"])',
     "    pass"),
    ("TestBalance.test_E3001_drive_steps_last_ran_is_reported_and_flagged_over_7_days_or_on_a_failed_step",
     "DRIVE_STEPS_DAYS = 7", "DRIVE_STEPS_DAYS = 70"),
    ("TestBalance.test_E3001_drive_steps_last_ran_is_reported_and_flagged_over_7_days_or_on_a_failed_step",
     '"FLAG: " if days > DRIVE_STEPS_DAYS or any(codes.values()) else ""',
     '"FLAG: " if days > DRIVE_STEPS_DAYS else ""'),
    ("TestBalance.test_E3001_drive_steps_last_ran_is_reported_and_flagged_over_7_days_or_on_a_failed_step",
     "    for i in range(len(lines) - 1, -1, -1):", "    for i in range(len(lines)):"),
    ("TestBalance.test_E3001_drive_steps_last_ran_is_reported_and_flagged_over_7_days_or_on_a_failed_step",
     "    return caches, off + head", "    return caches, off"),
    ("TestStep9Remote.test_E2995_removals_from_before_custody_are_baselined_and_later_ones_still_flagged",
     "            if baseline_key(r) in baseline:\n                continue\n", ""),
    ("TestStep9Remote.test_E2995_removals_from_before_custody_are_baselined_and_later_ones_still_flagged",
     'BASELINE_COLS = ["dataset_id", "location", "path", "updated_at"]',
     'BASELINE_COLS = ["dataset_id", "location", "path"]'),
    ("TestStep9Remote.test_E2995_removals_from_before_custody_are_baselined_and_later_ones_still_flagged",
     "    return note + remote_check(rows, known_digests(cfg.custody_log), cfg.today(), baseline)",
     "    return note + remote_check(rows, known_digests(cfg.custody_log), cfg.today())"),
    ("TestStep9Remote.test_E2995_the_baseline_is_written_once_and_a_missing_one_checks_every_row",
     "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW", "os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW"),
    ("TestStep9Remote.test_E2995_the_baseline_is_written_once_and_a_missing_one_checks_every_row",
     '        baseline, note = set(), ["remote baseline not readable, every removed row checked: %s" % e]',
     "        baseline, note = set(), []"),
    ("TestStep9Remote.test_S9_remote_row_turned_removed_without_a_plan_digest_is_flagged",
     "                if not cited & digests:", "                if False:"),
    ("TestStep9Remote.test_S9_a_digest_the_custody_log_does_not_know_does_not_count",
     "                if not cited & digests:", "                if not cited:"),
    ("TestStep9Remote.test_S9_remote_row_with_a_receipt_over_14_days_is_flagged",
     "            if seen is None or today - seen > timedelta(days=REMOTE_RECEIPT_DAYS):", "            if False:"),
    ("TestStep9Remote.test_toolforge_is_scratch_only_and_never_flagged",
     'REMOTE = ("hague", "hf-private", "hf-public", "other")\nSCRATCH_ONLY = ("toolforge",)',
     'REMOTE = ("hague", "hf-private", "hf-public", "other", "toolforge")\nSCRATCH_ONLY = ()'),
    ("TestStep9Remote.test_mac_and_drive_rows_are_not_remote",
     "        if loc in SCRATCH_ONLY or loc not in REMOTE:", "        if loc in SCRATCH_ONLY:"),
    ("TestM9.test_M9_on_battery_the_job_is_deferred", "        if not cfg.on_power():", "        if False:"),
    ("TestM9.test_M9_the_slot_holder_goes_first", "        if slot_busy(cfg):", "        if False:"),
    ("TestM9.test_M9_one_run_at_a_time", "            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)", "            pass"),
]
MUTANTS += [
    ("TestBalance.test_B1_blocks_older_than_7_days_are_listed_by_reason",
     "    return [i for i in items if now - i[\"since\"] > STUCK_DAYS * DAY]", "    return items"),
    ("TestBalance.test_B1_a_block_that_cleared_is_not_listed",
     "            else:\n                first.pop(t, None)", "            else:\n                pass"),
    ("TestBalance.test_B1_each_block_names_the_command_that_clears_it_or_no_command",
     '    return "unclassified", NO_COMMAND', '    return "unclassified", "custody.py retire " + target'),
    ("TestBalance.test_B2_weekly_balance_freed_vs_added_per_location",
     "                freed += o[k] - n.get(k, 0)", "                pass"),
    ("TestBalance.test_B2_the_balance_compares_with_the_snapshot_from_a_week_ago",
     "    want = (today - timedelta(days=7)).isoformat()", "    want = (today - timedelta(days=2)).isoformat()"),
    ("TestBalance.test_B3_unknown_tier_over_14_days_is_listed_by_owner",
     "        if first is not None and (today - first).days <= UNTIERED_DAYS:", "        if False:"),
    ("TestBalance.test_B3_a_tiered_class_or_a_tier_set_by_the_tool_is_not_listed",
     "        if classes & TIERED or ds in tiered:", "        if False:"),
    ("TestBalance.test_B4_the_verify_queue_counts_local_rows_without_a_manifest",
     '    verify = [r for r in lv if r.get("location") in LOCAL and not HEX64_FULL.match(r.get("sha256_manifest", ""))]',
     '    verify = [r for r in lv if not HEX64_FULL.match(r.get("sha256_manifest", ""))]'),
    ("TestBalance.test_B4_the_seal_queue_counts_irreplaceable_personal_and_paper_output_without_a_sealed_drive_row",
     '    sealed = {r["dataset_id"] for r in lv if r.get("location") == "drive" and r.get("keep_register") == "sealed"}',
     "    sealed = set()"),
]
MUTANTS += [
    ("TestBalance.test_D53_6_everything_kept_shows_up_in_the_daily_report",
     "            kept.pop(e.get(\"worktree\"), None)", "            pass"),
    ("TestBalance.test_D54c_a_trashed_cache_with_data_content_is_flagged_with_owner_and_restore",
     "        flags = list(cfg.flagger(payload, rels))", "        flags = []"),
    ("TestBalance.test_D54c_a_payload_file_no_record_accounts_for_is_flagged",
     '        flags += [(r, "not accounted for by a package record") for r in rels if not ok(r)]', "        pass"),
    ("TestBalance.test_D54c_only_a_root_owned_locked_custody_py_is_trusted_for_the_flags",
     "    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022",
     "    return S.S_ISREG(st.st_mode) and not st.st_mode & 0o022"),
    ("TestBalance.test_D54c_only_a_root_owned_locked_custody_py_is_trusted_for_the_flags",
     "    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022",
     "    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o002"),
    ("TestBalance.test_D54c_only_a_root_owned_locked_custody_py_is_trusted_for_the_flags",
     "    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022",
     "    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o020"),
    ("TestBalance.test_D54c_only_a_root_owned_locked_custody_py_is_trusted_for_the_flags",
     "    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022",
     "    return st.st_uid == 0 and not st.st_mode & 0o022"),
    ("TestBalance.test_D54c_an_untrusted_custody_py_is_never_run_and_the_cache_is_flagged",
     "    if not locked(os.lstat(CUSTODY)):", "    if False:"),
    ("TestBalance.test_D54c_an_untrusted_custody_py_is_never_run_and_the_cache_is_flagged",
     '        flags = [("*", "content check failed: %s" % e)]', "        flags = []"),
    ("TestBalance.test_D55_mac_trash_waiting_over_the_limits_is_flagged",
     '    if waiting > lim["offload_wait_bytes"] or (oldest is not None and now - oldest > lim["offload_wait_days"] * DAY):',
     "    if False:"),
    ("TestBalance.test_D55_an_offload_that_has_not_run_in_24h_is_flagged",
     '    if last is None or now - last > lim["offload_silence_hours"] * 3600:', "    if False:"),
    ("TestBalance.test_D55_the_limits_are_settings",
     'SETTINGS = os.path.join(os.path.dirname(HERE), "settings", "storage-daily.json")',
     'SETTINGS = os.path.join(os.path.dirname(HERE), "settings", "missing.json")'),
    ("TestBalance.test_V4R5_old_snapshots_are_removed_only_by_date_name_and_never_through_a_symlink",
     "        if SNAPSHOT_NAME.match(n) and n[:-5] < cutoff:", "        if n.endswith(\".json\") and n[:-5] < cutoff:"),
    ("TestBalance.test_V4R6_commands_quote_values_from_the_log",
     "            tgt = shlex.quote(target or \"\")", "            tgt = target"),
]
EXEMPT = {"TestStep9Remote.test_the_digest_is_read_from_the_custody_log",
          "TestBalance.test_the_report_has_the_four_sections",
          "TestM9.test_steps_run_in_order_and_the_report_is_written"}


def run_mutant(test_id, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, "storage_daily.py")
        Path(p).write_text(src.replace(old, new))
        mod = load(p, "daily_mutant_%d" % abs(hash(test_id)))
        cls_name, meth = test_id.split(".")
        mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {"M": mod})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in MUTANTS if not run_mutant(*m)]
        self.assertEqual(survived, [])

    def test_every_guard_test_has_a_mutant(self):
        covered = {m[0] for m in MUTANTS} | EXEMPT
        missing = ["%s.%s" % (c.__name__, n) for c in (TestStep9Remote, TestM9, TestBalance)
                   for n in dir(c) if n.startswith("test_") and "%s.%s" % (c.__name__, n) not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
