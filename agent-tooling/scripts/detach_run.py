#!/usr/bin/env python3
"""Start a long job fully detached from the agent session, and record its real exit code.

Usage: detach_run.py --run-dir DIR [--no-caffeinate] -- COMMAND [ARGS...]
       detach_run.py --run-dir DIR --job-type TYPE [--budget rss=300M,write=1G,hours=1]
                     [--output DIR]... [--final PATH] [--no-caffeinate] -- COMMAND [ARGS...]

Why: `caffeinate -i nohup CMD &` launched through an agent's background-task tool stays in
the tool's process group. When the tool or session ends, the group gets SIGTERM, and nohup
only ignores SIGHUP, so the job dies (seen 2026-10-27: exit 143 after ~1h45). A trailing
`echo exit $?` then reported exit 0. This launcher puts the job in its own session (setsid),
so signals to the agent's process group never reach it, and writes the job's own exit code.

Files in DIR:
  run.log     job stdout+stderr (appended), plus 'detach_run: started/ended' lines
  pgid        process-group id of the job; stop it with `kill -TERM -<pgid>`
  exit_code   written only when the job ends: a number, or 128+N when killed by signal N.
              Missing while running. Missing with no live process = the job and this
              launcher were both killed hard (e.g. SIGKILL, reboot): treat as failed.
  breach      (budgeted jobs) why the wrapper stopped the job; absent if it did not

Budgets (storage policy v5, M7; Annex C step 6; T16, T17). With --job-type the job runs in a
process group of its own, and a sampler watches the whole group every half second: memory
(RSS), bytes written (macOS proc_pid_rusage, Linux /proc/<pid>/io; plus the growth of the
declared --output folders, the job's scratch and in-progress folder, measured like `du`) and
wall-clock hours. On a breach it stops the whole group (TERM, then KILL after 5 s) and records
the reason. Classes: light = rss <= 300 MB and write <= 1 GB; writer = rss <= 300 MB, more
written; compute = the rest. Writer and compute jobs take the Mac slot (mac_slot.py) or do not
start.
  trial        temporary output only; light class and at most one hour, enforced
  production   needs --budget and --final PATH: the job writes to $JOB_OUTPUT, inside
               <dir of PATH>/_in-progress/<job>/ with an owner file; the wrapper renames it to
               PATH only when the job exits 0 within budget, and never over an existing file
  transfer     needs --budget
TMPDIR and the cache variables point into a job folder in the marked Mac scratch
(~/agent/scratch, with a 7-day lease) when that root is marked, else into DIR/scratch.  (public-text: ok)

Exit: 0 = job started (printed pgid and paths), 2 = usage error, a live job already uses DIR,
or a budgeted job was refused before it started (reason printed).
"""
import argparse
import ctypes
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime

MB = 10 ** 6
LIGHT_RSS = 300 * MB
LIGHT_WRITE = 10 ** 9
TRIAL_HOURS = 1.0
SAMPLE = 0.5
GRACE = 5.0
LEASE_DAYS = 7
OWNER_FILE = ".in-progress-owner"
ROOT_MARKER = ".custody-scratch-root"
LEASE_FILE = ".custody-lease"
IN_PROGRESS = "_in-progress"
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_VARS = ("XDG_CACHE_HOME", "PIP_CACHE_DIR", "UV_CACHE_DIR", "HF_HUB_CACHE", "HF_DATASETS_CACHE",
              "HF_XET_CACHE")


def stamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def supervise(run_dir, cmd):
    """Runs in the detached child: start the job, wait, record its exit code."""
    # The supervisor shares the job's process group, so `kill -TERM -<pgid>` reaches it too.
    # A no-op handler (not SIG_IGN, which the job would inherit) keeps it alive to record the code.
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: None)
    log_path = os.path.join(run_dir, "run.log")
    with open(log_path, "a", buffering=1) as log:
        log.write("detach_run: started %s pgid=%d cmd=%r\n" % (stamp(), os.getpgrp(), cmd))
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            rc = proc.wait()
        except OSError as exc:
            log.write("detach_run: could not start: %s\n" % exc)
            rc = 127
        code = 128 - rc if rc < 0 else rc
        write_atomic(os.path.join(run_dir, "exit_code"), "%d\n" % code)
        log.write("detach_run: ended %s exit_code=%d\n" % (stamp(), code))


# ---------------------------------------------------------------- budgets (M7)

class Refused(Exception):
    pass


def parse_size(text):
    m = re.match(r"^(\d+(?:\.\d+)?)([KMGT]?)B?$", text.strip(), re.I)
    if not m:
        raise Refused("not a size: %r" % text)
    return int(float(m.group(1)) * {"": 1, "K": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12}[m.group(2).upper()])


def parse_budget(text):
    b = {"rss": None, "write": None, "hours": None}
    for part in (text or "").split(","):
        if not part.strip():
            continue
        k, _, v = part.partition("=")
        k = k.strip()
        if k not in b or not v:
            raise Refused("budget part %r: use rss=,write=,hours=" % part)
        b[k] = float(v) if k == "hours" else parse_size(v)
    return b


def job_class(b):
    rss = b["rss"] if b["rss"] is not None else 0
    write = b["write"] if b["write"] is not None else 0
    if rss <= LIGHT_RSS and write <= LIGHT_WRITE:
        return "light"
    return "writer" if rss <= LIGHT_RSS else "compute"


def plan_job(job_type, budget_text, final, outputs):
    """The checked job spec, or Refused. Fixed rules; no option relaxes them (A12)."""
    if job_type not in ("trial", "production", "transfer"):
        raise Refused("--job-type is trial, production or transfer")
    b = parse_budget(budget_text)
    if job_type == "trial":
        b = {"rss": b["rss"] or LIGHT_RSS, "write": b["write"] or LIGHT_WRITE,
             "hours": b["hours"] or TRIAL_HOURS}
        if job_class(b) != "light" or b["hours"] > TRIAL_HOURS:
            raise Refused("a trial job is light class (rss <= 300M, write <= 1G) and at most one hour")
        if final:
            raise Refused("a trial job writes temporary output only; no --final")
    else:
        if None in (b["rss"], b["write"], b["hours"]):
            raise Refused("a %s job needs --budget rss=,write=,hours=" % job_type)
    if job_type == "production":
        if not final or not os.path.isabs(final):
            raise Refused("a production job needs --final ABSOLUTE_PATH")
        if os.path.lexists(final):
            raise Refused("final path exists; a production job never overwrites: %s" % final)
    elif final:
        raise Refused("--final is for production jobs")
    cls = job_class(b)
    return {"type": job_type, "budget": b, "class": cls, "needs_slot": cls != "light",
            "final": final, "outputs": [os.path.abspath(o) for o in outputs]}


def group_procs(pgid):
    out = subprocess.run(["/bin/ps", "-A", "-o", "pid=,pgid=,rss="], capture_output=True, text=True).stdout
    procs = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == str(pgid):
            procs.append((int(parts[0]), int(parts[2]) * 1024))
    return procs


class _RUsage(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size",
        "resident_size", "phys_footprint", "proc_start_abstime", "proc_exit_abstime",
        "child_user_time", "child_system_time", "child_pkg_idle_wkups", "child_interrupt_wkups",
        "child_pageins", "child_elapsed_abstime", "diskio_bytesread", "diskio_byteswritten")]


_LIBPROC = None


def bytes_written(pid):
    global _LIBPROC
    if sys.platform == "darwin":
        if _LIBPROC is None:
            _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib")
        ru = _RUsage()
        if _LIBPROC.proc_pid_rusage(pid, 2, ctypes.byref(ru)) != 0:   # RUSAGE_INFO_V2
            return None
        return int(ru.diskio_byteswritten)
    try:
        with open("/proc/%d/io" % pid) as f:
            for line in f:
                if line.startswith("write_bytes:"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


class Sampler:
    """(rss of the group now, bytes written by every process seen in the group so far)."""

    def __init__(self):
        self.written = {}

    def __call__(self, pgid):
        rss = 0
        for pid, r in group_procs(pgid):
            rss += r
            w = bytes_written(pid)
            if w is not None:
                self.written[pid] = max(self.written.get(pid, 0), w)
        return rss, sum(self.written.values())


def tree_bytes(paths):
    total = 0
    for top in paths:
        for d, dirs, files in os.walk(top):
            for n in files:
                try:
                    total += os.lstat(os.path.join(d, n)).st_size
                except OSError:
                    pass
    return total


def stop_group(pgid, proc, grace=GRACE):
    """TERM the whole group, KILL what is left after grace; return when no member is left."""
    for sig, wait_s in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        end = time.time() + wait_s
        while time.time() < end:
            proc.poll()
            if not alive(pgid):
                return
            time.sleep(0.05)


def watch(proc, pgid, b, paths, clock=time.time, sampler=None, interval=SAMPLE, sleep=time.sleep):
    """Sample until the job ends or breaches. Returns (exit status, breach or None)."""
    sampler = sampler or Sampler()
    start, base = clock(), tree_bytes(paths)
    breach = None
    while proc.poll() is None:
        rss, w = sampler(pgid)
        w = max(w, tree_bytes(paths) - base)
        if b["rss"] is not None and rss > b["rss"]:
            breach = "memory %d MB over the budget of %d MB" % (rss // MB, b["rss"] // MB)
        elif b["write"] is not None and w > b["write"]:
            breach = "wrote %d MB, over the budget of %d MB" % (w // MB, b["write"] // MB)
        elif b["hours"] is not None and clock() - start > b["hours"] * 3600:
            breach = "ran %.2f h, over the budget of %.2f h" % ((clock() - start) / 3600, b["hours"])
        if breach:
            stop_group(pgid, proc)
            break
        sleep(interval)
    rc = proc.wait()
    if alive(pgid):                            # V1-A9: members outlived the leader
        stop_group(pgid, proc)
        breach = breach or "processes of the job's group outlived it; stopped"
    if breach is None and b["write"] is not None and tree_bytes(paths) - base > b["write"]:
        breach = "wrote %d MB by its end, over the budget of %d MB" % (
            (tree_bytes(paths) - base) // MB, b["write"] // MB)
    return rc, breach


def load_mac_slot():
    spec = importlib.util.spec_from_file_location("mac_slot", os.path.join(HERE, "mac_slot.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def job_scratch(run_dir, job):
    root = os.path.join(os.path.expanduser("~"), "agent", "scratch")
    now = time.time()
    if os.path.isfile(os.path.join(root, ROOT_MARKER)):
        d = os.path.join(root, "%s-%s" % (job, time.strftime("%Y%m%d-%H%M%S")))
        os.makedirs(d)
        owner = os.environ.get("CUSTODY_SESSION") or "detach_run:%s" % job
        write_atomic(os.path.join(d, LEASE_FILE), json.dumps(
            {"owner": owner, "created": now, "expires": now + LEASE_DAYS * 86400}))
        return d
    d = os.path.join(run_dir, "scratch")
    os.makedirs(d, exist_ok=True)
    return d


def finish_production(spec, job_output, ok, log):
    """Rename to the final name only on success; never over an existing file."""
    final = spec["final"]
    folder = os.path.dirname(job_output)
    if not ok:
        log.write("detach_run: not renamed; output stays in %s\n" % folder)
        return
    if not os.path.lexists(job_output):
        log.write("detach_run: the job wrote nothing to $JOB_OUTPUT\n")
        return
    if os.path.lexists(final):
        log.write("detach_run: final path appeared meanwhile; not overwritten: %s\n" % final)
        return
    os.rename(job_output, final)
    os.remove(os.path.join(folder, OWNER_FILE))
    for d in (folder, os.path.dirname(folder)):
        try:
            os.rmdir(d)
        except OSError:
            break
    log.write("detach_run: renamed to %s\n" % final)


def supervise_budget(run_dir, cmd, spec, job):
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: None)
    folder = None
    if spec["type"] == "production":           # V1-A8: before the slot, so a clash holds nothing
        folder = os.path.join(os.path.dirname(spec["final"]), IN_PROGRESS, job)
        try:
            os.makedirs(folder)
        except OSError as e:
            write_atomic(os.path.join(run_dir, "refused"), "in-progress folder: %s\n" % e)
            return
    slot = None
    if spec["needs_slot"]:
        slot = load_mac_slot()
        scfg = slot.Cfg(os.path.expanduser("~"))
        try:
            slot.take(scfg, job, spec["budget"]["rss"], spec["budget"]["write"], os.getpid())
        except slot.Refused as e:
            write_atomic(os.path.join(run_dir, "refused"), "%s job needs the Mac slot: %s\n" % (spec["class"], e))
            if folder:
                os.rmdir(folder)
            return
    env = dict(os.environ)
    scratch = job_scratch(run_dir, job)
    env["TMPDIR"] = scratch
    for var in CACHE_VARS:
        env[var] = os.path.join(scratch, "cache", var.lower())
    paths = list(spec["outputs"]) + [scratch]
    job_output = None
    if folder:
        job_output = os.path.join(folder, os.path.basename(spec["final"]))
        write_atomic(os.path.join(folder, OWNER_FILE), json.dumps(
            {"job": job, "pid": os.getpid(), "started": time.time(), "final": spec["final"]}))
        env["JOB_OUTPUT"] = job_output
        paths.append(folder)
    log_path = os.path.join(run_dir, "run.log")
    with open(log_path, "a", buffering=1) as log:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    env=env, preexec_fn=os.setpgrp)
        except OSError as exc:
            log.write("detach_run: could not start: %s\n" % exc)
            write_atomic(os.path.join(run_dir, "pgid"), "0\n")
            write_atomic(os.path.join(run_dir, "exit_code"), "127\n")
            if slot:
                slot.release(scfg, job)
            return
        pgid = proc.pid
        write_atomic(os.path.join(run_dir, "pgid"), "%d\n" % pgid)
        log.write("detach_run: started %s pgid=%d type=%s class=%s budget=%r cmd=%r\n"
                  % (stamp(), pgid, spec["type"], spec["class"], spec["budget"], cmd))
        rc, breach = watch(proc, pgid, spec["budget"], paths)
        code = 128 - rc if rc < 0 else rc
        if breach:
            write_atomic(os.path.join(run_dir, "breach"), breach + "\n")
            log.write("detach_run: BREACH %s: %s\n" % (stamp(), breach))
        if job_output:
            finish_production(spec, job_output, code == 0 and not breach, log)
        if slot:
            try:
                slot.release(scfg, job)
            except slot.Refused as e:
                log.write("detach_run: slot release: %s\n" % e)
        write_atomic(os.path.join(run_dir, "exit_code"), "%d\n" % code)
        log.write("detach_run: ended %s exit_code=%d\n" % (stamp(), code))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--" not in argv:
        print("usage: detach_run.py --run-dir DIR [--no-caffeinate] -- COMMAND [ARGS...]")
        return 2
    split = argv.index("--")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--no-caffeinate", action="store_true", help="do not wrap in caffeinate -i")
    ap.add_argument("--job-type")
    ap.add_argument("--budget")
    ap.add_argument("--output", action="append", default=[])
    ap.add_argument("--final")
    args = ap.parse_args(argv[:split])
    cmd = argv[split + 1:]
    if not cmd:
        print("ERROR: no command after --")
        return 2
    spec = None
    if args.job_type or args.budget or args.output or args.final:
        if not args.job_type:
            print("ERROR: --budget, --output and --final need --job-type")
            return 2
        try:
            spec = plan_job(args.job_type, args.budget, args.final, args.output)
        except Refused as e:
            print("ERROR: %s" % e)
            return 2
    run_dir = os.path.abspath(args.run_dir)
    if spec and spec["type"] == "production":
        held = os.path.join(os.path.dirname(spec["final"]), IN_PROGRESS, os.path.basename(run_dir))
        if os.path.lexists(held):
            print("ERROR: an earlier run's in-progress folder exists: %s (clear or rename it first)" % held)
            return 2
    os.makedirs(run_dir, exist_ok=True)
    pgid_path = os.path.join(run_dir, "pgid")
    if os.path.exists(pgid_path) and not os.path.exists(os.path.join(run_dir, "exit_code")):
        try:
            old = int(open(pgid_path).read().strip())
        except ValueError:
            old = 0
        if old and alive(old):
            print("ERROR: a job is still running from %s (pgid %d)" % (run_dir, old))
            return 2
    for name in ("exit_code", "pgid", "breach", "refused"):
        if os.path.exists(os.path.join(run_dir, name)):
            os.remove(os.path.join(run_dir, name))
    if not args.no_caffeinate and shutil.which("caffeinate"):
        cmd = ["caffeinate", "-i"] + cmd

    pid = os.fork()
    if pid == 0:  # child: new session, then supervise; never return into the caller's code
        try:
            os.setsid()
            devnull = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(devnull, fd)
            if spec is None:
                write_atomic(pgid_path, "%d\n" % os.getpgrp())
                supervise(run_dir, cmd)
            else:
                supervise_budget(run_dir, cmd, spec, os.path.basename(run_dir))
        finally:
            os._exit(0)
    refused_path = os.path.join(run_dir, "refused")
    for _ in range(100):  # parent: wait for the child to record its pgid (or a refusal)
        if os.path.exists(pgid_path) or os.path.exists(refused_path):
            break
        time.sleep(0.1)
    if os.path.exists(refused_path):
        print("ERROR: not started: %s" % open(refused_path).read().strip())
        return 2
    pgid = open(pgid_path).read().strip() if os.path.exists(pgid_path) else "?"
    print("started: pgid %s (own session)\n  log: %s\n  exit code will be written to: %s\n  stop: kill -TERM -%s"
          % (pgid, os.path.join(run_dir, "run.log"), os.path.join(run_dir, "exit_code"), pgid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
