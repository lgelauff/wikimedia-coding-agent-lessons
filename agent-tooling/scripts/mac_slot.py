#!/usr/bin/python3 -I
"""The Mac's one job slot (storage policy v5, M8; Annex C step 6; T16, T17).

Usage:
  mac_slot.py take JOB --rss MB --write GB [--pid PID]
  mac_slot.py wait JOB --rss MB --write GB --deadline MINUTES [--pid PID]
  mac_slot.py release JOB [--stale]
  mac_slot.py status

`take` is atomic (the lock file is created exclusively) and grants only when the slot is free,
the memory headroom covers twice the declared memory, and free disk minus the declared bytes
written stays above 10 GiB. The lock holds the owner pid (default: the caller's parent) and the
budget. A dead owner is reported as STALE and never broken silently: `release JOB --stale`
clears it, and only when the owner is dead. `wait` retries until its deadline; launch it
detached (detach_run.py) so it outlives the session (P046). The coordinator keeps the queue and
its order; this tool only refuses what does not fit.

Headroom = free + inactive + speculative memory pages (vm_stat) plus free swap
(sysctl vm.swapusage).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

GIB = 1 << 30
MB = 1 << 20
DISK_FLOOR = 10 * GIB        # M8, Annex B
WAIT_STEP = 30


class Refused(Exception):
    pass


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def proc_start(pid):
    """The process's start time as ps prints it, or None when it is gone (V1-A16: PID reuse)."""
    r = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip() or None


def headroom():
    out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True).stdout
    page = int(re.search(r"page size of (\d+) bytes", out).group(1))
    pages = 0
    for key in ("Pages free", "Pages inactive", "Pages speculative"):
        m = re.search(r"^%s:\s+(\d+)\." % key, out, re.M)
        pages += int(m.group(1)) if m else 0
    swap = subprocess.run(["/usr/sbin/sysctl", "-n", "vm.swapusage"], capture_output=True, text=True).stdout
    m = re.search(r"free = ([\d.]+)M", swap)
    return pages * page + (int(float(m.group(1)) * MB) if m else 0)


class Cfg:
    def __init__(self, home, **kw):
        self.lock = os.path.join(home, "agent", "run", "mac-slot.json")
        self.disk = home
        self.free = lambda p: shutil.disk_usage(p).free
        self.headroom = headroom
        self.alive = alive
        self.proc_start = proc_start
        self.now = time.time
        self.sleep = time.sleep
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Cfg field %s" % k)
            setattr(self, k, v)


def holder(cfg):
    try:
        with open(cfg.lock) as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"job": "?", "pid": -1, "unreadable": True}


def owner_alive(cfg, h):
    pid = int(h["pid"])
    if not cfg.alive(pid):
        return False
    return not h.get("start") or cfg.proc_start(pid) == h["start"]


def describe(cfg, h):
    if h.get("unreadable"):
        return "lock file %s is unreadable; fix by hand" % cfg.lock
    state = "running" if owner_alive(cfg, h) else "STALE: owner pid %d is dead" % int(h["pid"])
    return "held by %s (pid %d, rss %d MB, write %.1f GB, since %s), %s" % (
        h["job"], int(h["pid"]), h["rss"] // MB, h["write"] / 1e9,
        time.strftime("%Y-%m-%d %H:%M", time.localtime(h["since"])), state)


def take(cfg, job, rss, write, pid):
    h = holder(cfg)
    if h is not None:
        raise Refused("slot " + describe(cfg, h))
    room = cfg.headroom()
    if room < 2 * rss:
        raise Refused("memory headroom %d MB does not cover twice the declared %d MB" % (room // MB, rss // MB))
    free = cfg.free(cfg.disk)
    if free - write < DISK_FLOOR:
        raise Refused("free disk %.1f GiB minus the declared %.1f GiB written would cross the 10 GiB floor"
                      % (free / GIB, write / GIB))
    os.makedirs(os.path.dirname(cfg.lock), exist_ok=True)
    try:
        fd = os.open(cfg.lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise Refused("slot taken by another job a moment ago")
    with os.fdopen(fd, "w") as f:
        json.dump({"job": job, "pid": pid, "start": cfg.proc_start(pid), "rss": rss, "write": write,
                   "since": cfg.now()}, f)
    return True


def release(cfg, job, stale=False):
    h = holder(cfg)
    if h is None:
        raise Refused("slot is free")
    if h.get("job") != job:
        raise Refused("slot is held by %s, not %s" % (h.get("job"), job))
    if stale and owner_alive(cfg, h):
        raise Refused("owner pid %d is alive: not stale" % int(h["pid"]))
    os.remove(cfg.lock)


def wait(cfg, job, rss, write, pid, deadline_s):
    end = cfg.now() + deadline_s
    while True:
        try:
            return take(cfg, job, rss, write, pid)
        except Refused as e:
            if cfg.now() >= end:
                raise Refused("deadline passed: %s" % e)
        cfg.sleep(WAIT_STEP)


def opts(args, names):
    out = {}
    i = 0
    while i < len(args):
        if args[i] in names and i + 1 < len(args):
            out[args[i]] = args[i + 1]
            i += 2
        elif args[i] == "--stale":
            out["--stale"] = True
            i += 1
        else:
            raise Refused("unexpected argument %s" % args[i])
    return out


def main(argv):
    if not argv or argv[0] not in ("take", "wait", "release", "status"):
        print(__doc__)
        return 2
    cfg = Cfg(os.path.expanduser("~"))
    try:
        if argv[0] == "status" and len(argv) == 1:
            h = holder(cfg)
            print("slot free" if h is None else "slot " + describe(cfg, h))
            return 0
        if len(argv) < 2:
            raise Refused("JOB is required")
        job = argv[1]
        o = opts(argv[2:], ("--rss", "--write", "--deadline", "--pid"))
        if argv[0] == "release":
            release(cfg, job, bool(o.get("--stale")))
            print("released %s" % job)
            return 0
        if "--rss" not in o or "--write" not in o:
            raise Refused("--rss MB and --write GB are required")
        rss, write = int(float(o["--rss"]) * MB), int(float(o["--write"]) * 1e9)
        pid = int(o.get("--pid", os.getppid()))
        if argv[0] == "take":
            take(cfg, job, rss, write, pid)
        else:
            if "--deadline" not in o:
                raise Refused("--deadline MINUTES is required")
            wait(cfg, job, rss, write, pid, float(o["--deadline"]) * 60)
        print("slot taken by %s (pid %d)" % (job, pid))
        return 0
    except Refused as e:
        print("mac_slot: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
