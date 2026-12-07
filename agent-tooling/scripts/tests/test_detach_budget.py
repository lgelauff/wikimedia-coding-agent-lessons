"""Tests for detach_run.py budgets (storage policy v5, M7; Annex C step 6).

Annex C 6: a child with 20 MB of memory that writes 300 MB against write=100M is stopped and the
breach recorded, while the old memory-only guard lets it finish (E2637); after a stop no process
of the group is left (P045); a trial job is stopped at one hour (injected clock); a stopped
production job leaves no file at its final name. The pre-budget behaviour is still covered by
test_detach_run. CLI runs use HOME pointed into the test root, so no real scratch, slot or data
folder is touched.

Run: python3 -m unittest agent-tooling.scripts.tests.test_detach_budget
"""
import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "detach_run.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))
MB = 10 ** 6
WRITER = ("import os, sys, time\n"
          "p = sys.argv[1]\n"
          "os.makedirs(os.path.dirname(p), exist_ok=True)\n"
          "with open(p, 'wb') as f:\n"
          "    for i in range(int(sys.argv[2])):\n"
          "        f.write(b'x' * 1000000); f.flush(); time.sleep(0.01)\n")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


detach = load(SCRIPT, "detach_run_under_test")


def wait_for(path, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if path.exists():
            return path.read_text().strip()
        time.sleep(0.1)
    return None


class Base(unittest.TestCase):
    D = detach
    SCRIPT = SCRIPT

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="budget-", dir=TEST_ROOT)))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.groups = []

    def tearDown(self):
        for g in self.groups:
            try:
                os.killpg(g, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def launch(self, run, args, cmd):
        env = dict(os.environ, HOME=str(self.home))
        r = subprocess.run([sys.executable, str(self.SCRIPT), "--run-dir", str(run), "--no-caffeinate"]
                           + args + ["--"] + cmd, env=env, capture_output=True, text=True, timeout=60)
        pg = wait_for(run / "pgid", 5)
        if pg and pg.isdigit() and int(pg) > 0:
            self.groups.append(int(pg))
        return r

    def spawn(self, cmd):
        p = subprocess.Popen(cmd, preexec_fn=os.setpgrp, stdout=subprocess.DEVNULL)
        self.groups.append(p.pid)
        return p


class TestStep6Budget(Base):
    def test_S6_1_a_job_writing_300MB_against_write_100M_is_stopped_and_recorded(self):
        out = self.tmp / "out"
        run = self.tmp / "run"
        r = self.launch(run, ["--job-type", "trial", "--budget", "rss=300M,write=100M,hours=1",
                              "--output", str(out)], [sys.executable, "-c", WRITER, str(out / "f"), "300"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIsNotNone(wait_for(run / "exit_code"))
        self.assertIn("wrote", (run / "breach").read_text())
        self.assertLess((out / "f").stat().st_size, 300 * MB)

    def test_S6_1_control_the_old_launcher_lets_it_finish(self):
        # E2637: the memory-only view sees a 20 MB process and lets it write everything.
        out = self.tmp / "out"
        run = self.tmp / "run"
        self.launch(run, [], [sys.executable, "-c", WRITER, str(out / "f"), "300"])
        self.assertEqual(wait_for(run / "exit_code"), "0")
        self.assertEqual((out / "f").stat().st_size, 300 * MB)
        self.assertFalse((run / "breach").exists())

    def test_S6_2_after_a_stop_no_process_of_the_group_is_left(self):
        p = self.spawn(["/bin/sh", "-c", "sleep 60 & sleep 60 & sleep 60"])
        t = [0.0]

        def clock():
            t[0] += 1000
            return t[0]
        rc, breach = self.D.watch(p, p.pid, {"rss": None, "write": None, "hours": 1.0}, [],
                                  clock=clock, interval=0.05)
        self.assertIn("h", breach)
        self.assertFalse(self.D.alive(p.pid), "a process of the group is still running")

    def test_S6_5_a_trial_job_is_stopped_at_one_hour(self):
        spec = self.D.plan_job("trial", None, None, [])
        self.assertEqual(spec["budget"]["hours"], 1.0)
        p = self.spawn(["/bin/sleep", "30"])
        t = [0.0]

        def clock():
            t[0] += 600            # ten minutes per sample
            return t[0]
        start = time.time()
        rc, breach = self.D.watch(p, p.pid, spec["budget"], [], clock=clock, interval=0.05)
        self.assertIn("over the budget of 1.00 h", breach)
        self.assertLess(time.time() - start, 20)

    def test_S6_6_a_stopped_production_job_leaves_no_file_at_its_final_name(self):
        final = self.tmp / "data" / "result.bin"
        run = self.tmp / "run"
        r = self.launch(run, ["--job-type", "production", "--budget", "rss=300M,write=20M,hours=1",
                              "--final", str(final)],
                        [sys.executable, "-c", WRITER.replace("sys.argv[1]", "os.environ['JOB_OUTPUT']"),
                         "-", "60"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIsNotNone(wait_for(run / "exit_code"))
        self.assertTrue((run / "breach").exists())
        self.assertFalse(final.exists())
        self.assertTrue((self.tmp / "data" / "_in-progress" / "run" / ".in-progress-owner").exists())

    def test_S6_6b_a_production_job_within_budget_is_renamed_at_the_end(self):
        final = self.tmp / "data" / "result.bin"
        run = self.tmp / "run"
        self.launch(run, ["--job-type", "production", "--budget", "rss=300M,write=50M,hours=1",
                          "--final", str(final)],
                    [sys.executable, "-c", WRITER.replace("sys.argv[1]", "os.environ['JOB_OUTPUT']"), "-", "5"])
        self.assertEqual(wait_for(run / "exit_code"), "0")
        self.assertEqual(final.stat().st_size, 5 * MB)
        self.assertFalse((self.tmp / "data" / "_in-progress").exists())

    def test_T16_a_trial_job_must_be_light_and_one_hour(self):
        for b in ("rss=300M,write=5G,hours=1", "rss=2G,write=1G,hours=1", "rss=300M,write=1G,hours=2"):
            with self.assertRaises(self.D.Refused):
                self.D.plan_job("trial", b, None, [])

    def test_T16_writer_and_compute_jobs_need_the_slot(self):
        self.assertTrue(self.D.plan_job("transfer", "rss=200M,write=5G,hours=2", None, [])["needs_slot"])
        self.assertTrue(self.D.plan_job("transfer", "rss=2G,write=1G,hours=2", None, [])["needs_slot"])
        self.assertFalse(self.D.plan_job("transfer", "rss=200M,write=1G,hours=2", None, [])["needs_slot"])

    def test_V1A8_an_earlier_in_progress_folder_refuses_before_the_slot(self):
        final = self.tmp / "data" / "result.bin"
        (self.tmp / "data" / "_in-progress" / "run").mkdir(parents=True)
        run = self.tmp / "run"
        r = self.launch(run, ["--job-type", "production", "--budget", "rss=300M,write=5G,hours=1",
                              "--final", str(final)], ["/usr/bin/true"])
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("earlier run's in-progress folder", r.stdout)
        self.assertFalse((self.home / "agent" / "run" / "mac-slot.json").exists())

    def test_V1A8b_the_supervisor_makes_the_folder_before_it_takes_the_slot(self):
        final = self.tmp / "data" / "result.bin"
        (self.tmp / "data" / "_in-progress" / "run").mkdir(parents=True)
        run = self.tmp / "run"
        run.mkdir()
        spec = self.D.plan_job("production", "rss=300M,write=5G,hours=1", str(final), [])
        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        try:
            self.D.supervise_budget(str(run), ["/usr/bin/true"], spec, "run")
        finally:
            os.environ["HOME"] = old_home
            for sig, h in saved.items():
                signal.signal(sig, h)
        self.assertIn("in-progress folder", (run / "refused").read_text())
        self.assertFalse((self.home / "agent" / "run" / "mac-slot.json").exists())

    def test_V1A9_group_members_that_outlive_the_leader_are_stopped(self):
        p = self.spawn(["/bin/sh", "-c", "sleep 60 & exit 0"])
        rc, breach = self.D.watch(p, p.pid, {"rss": None, "write": None, "hours": None}, [], interval=0.05)
        self.assertIn("outlived", breach)
        self.assertFalse(self.D.alive(p.pid))

    def test_M7_a_production_job_never_overwrites_its_final_path(self):
        final = self.tmp / "exists.bin"
        final.write_bytes(b"kept")
        with self.assertRaises(self.D.Refused):
            self.D.plan_job("production", "rss=300M,write=1G,hours=1", str(final), [])


MUTANTS = [
    ("TestStep6Budget.test_S6_1_a_job_writing_300MB_against_write_100M_is_stopped_and_recorded",
     '        elif b["write"] is not None and w > b["write"]:', "        elif False:"),
    ("TestStep6Budget.test_S6_2_after_a_stop_no_process_of_the_group_is_left",
     "            os.killpg(pgid, sig)", "            os.kill(proc.pid, sig)"),
    ("TestStep6Budget.test_S6_5_a_trial_job_is_stopped_at_one_hour",
     '        elif b["hours"] is not None and clock() - start > b["hours"] * 3600:', "        elif False:"),
    ("TestStep6Budget.test_S6_6_a_stopped_production_job_leaves_no_file_at_its_final_name",
     'finish_production(spec, job_output, code == 0 and not breach, log)',
     'finish_production(spec, job_output, True, log)'),
    ("TestStep6Budget.test_T16_a_trial_job_must_be_light_and_one_hour",
     '        if job_class(b) != "light" or b["hours"] > TRIAL_HOURS:', "        if False:"),
    ("TestStep6Budget.test_T16_writer_and_compute_jobs_need_the_slot",
     '"needs_slot": cls != "light"', '"needs_slot": False'),
    ("TestStep6Budget.test_V1A8_an_earlier_in_progress_folder_refuses_before_the_slot",
     "        if os.path.lexists(held):\n", "        if False:\n"),
    ("TestStep6Budget.test_V1A8b_the_supervisor_makes_the_folder_before_it_takes_the_slot",
     '    if spec["type"] == "production":           # V1-A8', '    if False:           # V1-A8'),
    ("TestStep6Budget.test_V1A9_group_members_that_outlive_the_leader_are_stopped",
     "    if alive(pgid):                            # V1-A9", "    if False:                            # V1-A9"),
    ("TestStep6Budget.test_M7_a_production_job_never_overwrites_its_final_path",
     "        if os.path.lexists(final):\n            raise Refused", "        if False:\n            raise Refused"),
]
EXEMPT = {  # controls and positive paths, not guards
    "TestStep6Budget.test_S6_1_control_the_old_launcher_lets_it_finish",
    "TestStep6Budget.test_S6_6b_a_production_job_within_budget_is_renamed_at_the_end",
}


def run_mutant(test_id, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (test_id, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, "detach_run.py")
        Path(p).write_text(src.replace(old, new))
        shutil.copy(str(HERE.parent / "mac_slot.py"), d)
        mod = load(p, "detach_mutant_%d" % abs(hash(test_id)))
        cls_name, meth = test_id.split(".")
        mutant_cls = type("Mutant" + cls_name, (globals()[cls_name],), {"D": mod, "SCRIPT": Path(p)})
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
        missing = ["TestStep6Budget.%s" % n for n in dir(TestStep6Budget)
                   if n.startswith("test_") and "TestStep6Budget.%s" % n not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
