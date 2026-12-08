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
import unittest
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "storage_daily.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))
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
EXEMPT = {"TestStep9Remote.test_the_digest_is_read_from_the_custody_log",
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
        missing = ["%s.%s" % (c.__name__, n) for c in (TestStep9Remote, TestM9)
                   for n in dir(c) if n.startswith("test_") and "%s.%s" % (c.__name__, n) not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
