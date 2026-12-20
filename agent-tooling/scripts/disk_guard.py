#!/usr/bin/python3 -I
"""Disk and swap guard: warn when the Mac is about to run out (2026-12-15: 12 -> 0.6 GiB free).

Warns when free space on /System/Volumes/Data is below 20 GiB, or swap in use (`sysctl
vm.swapusage`) is above 8 GiB. Prints one line per problem and appends it to the log
(~/agent/notes/disk-guard.log unless --log). Exit 1 when it warned, 0 when fine, 2 on error.  (public-text: ok)
--notify also raises a macOS notification. Reads only, apart from the log. Stdlib only.

Usage: disk_guard.py [--free-gib 20] [--swap-gib 8] [--log PATH] [--notify]
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import time

GIB = 1 << 30
MIB = 1 << 20
DATA_VOLUME = "/System/Volumes/Data"
UNITS = {"K": 1 << 10, "M": MIB, "G": GIB, "T": 1 << 40}


def parse_swap_used(text):
    """`vm.swapusage: total = 14336.00M  used = 13180.81M  free = ...` -> bytes used."""
    m = re.search(r"used\s*=\s*([\d.]+)\s*([KMGT])", text)
    if not m:
        raise ValueError("cannot parse swap usage: %r" % text)
    return int(float(m.group(1)) * UNITS[m.group(2)])


def problems(free, swap_used, free_gib=20.0, swap_gib=8.0):
    out = []
    if free < free_gib * GIB:
        out.append("LOW DISK: %.1f GiB free on %s, floor %.0f GiB" % (free / GIB, DATA_VOLUME, free_gib))
    if swap_used > swap_gib * GIB:
        out.append("HIGH SWAP: %.1f GiB in use, limit %.0f GiB; archive idle Claude sessions"
                   % (swap_used / GIB, swap_gib))
    return out


def read_system():
    free = shutil.disk_usage(DATA_VOLUME if os.path.isdir(DATA_VOLUME) else "/").free
    r = subprocess.run(["/usr/sbin/sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=10)
    return free, parse_swap_used(r.stdout)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--free-gib", type=float, default=20.0)
    ap.add_argument("--swap-gib", type=float, default=8.0)
    ap.add_argument("--log", default=os.path.expanduser("~/agent/notes/disk-guard.log"))  # public-text: ok
    ap.add_argument("--notify", action="store_true")
    o = ap.parse_args(argv)
    try:
        free, swap = read_system()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    probs = problems(free, swap, o.free_gib, o.swap_gib)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    for p in probs:
        print(p)
    if probs:
        try:
            os.makedirs(os.path.dirname(o.log), exist_ok=True)
            with open(o.log, "a") as f:
                for p in probs:
                    f.write("%s %s\n" % (stamp, p))
        except OSError as e:
            print("log not written: %s" % e, file=sys.stderr)
        if o.notify:
            subprocess.run(["/usr/bin/osascript", "-e",
                            'display notification "%s" with title "disk_guard"' % probs[0].replace('"', "'")],
                           check=False)
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main())
