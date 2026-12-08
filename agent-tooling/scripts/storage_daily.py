#!/usr/bin/python3 -I
"""The daily storage job (storage policy v5, M4, M9; Annex C step 9 remote check).

Usage:
  storage_daily.py run       run the steps below once and write the daily report
  storage_daily.py remote    print only the remote check (reads the register; changes nothing)

Scheduled by launchd once a day (the plist is staged with the swap). At most one background
custody job runs at a time (M9): this job takes its own lock, runs only on mains power and when
the Mac slot is free, and runs its steps one after another:
  1. `custody.py ingest`      receipts into the shadow register (the trial; A1)
  2. `data_locations_check.py` on the canonical register, read-only (it refuses any other TSV)
  3. `custody.py purge`       trash entries older than 7 days, gate re-run for each
  4. `custody.py reaper`      expired scratch leases: listed first, removed after 48 h
  5. `worktree_guard.py report`
  6. the remote check:
     - a remote row (hague, hf-private, hf-public, other) that turned `removed` in the last 14
       days without a plan digest that the custody log knows: an incident (M3, remote route);
     - a present remote row whose last verification is over 14 days old (M9).
     Toolforge rows are left out: Toolforge is scratch space only and never counts as a copy
     (Lodewijk, 2026-12-07).
The report goes to ~/agent/notes/data-locations/daily/<date>.md; each director's daily report  (public-text: ok)
reads it. A step that fails is reported and the next step still runs.
"""
import csv
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, timedelta

REMOTE = ("hague", "hf-private", "hf-public", "other")
SCRATCH_ONLY = ("toolforge",)
REMOTE_RECEIPT_DAYS = 14
TURNED_DAYS = 14
HEX64 = re.compile(r"\b[0-9a-f]{64}\b")
HERE = os.path.dirname(os.path.abspath(__file__))


class Cfg:
    def __init__(self, home, **kw):
        notes = os.path.join(home, "agent", "notes", "data-locations")
        self.home = home
        self.register = os.path.join(notes, "DATA-LOCATIONS.tsv")
        self.custody_log = os.path.join(notes, "custody", "custody-log.jsonl")
        self.reports = os.path.join(notes, "daily")
        self.lock = os.path.join(home, "agent", "run", "storage-daily.lock")
        self.slot_lock = os.path.join(home, "agent", "run", "mac-slot.json")
        self.today = date.today
        self.on_power = on_power
        custody = "/usr/local/bin/custody.py"
        self.steps = [
            ("ingest", [custody, "ingest"]),
            ("checker", ["/usr/bin/python3", os.path.join(HERE, "data_locations_check.py")]),
            ("purge", [custody, "purge"]),
            ("reaper", [custody, "reaper"]),
            ("worktree guard", ["/usr/bin/python3", os.path.join(HERE, "worktree_guard.py"), "report"]),
        ]
        self.runner = run_step
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Cfg field %s" % k)
            setattr(self, k, v)


def on_power():
    out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True).stdout
    return "AC Power" in out


def run_step(argv):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=6 * 3600)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def read_rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def known_digests(log_path):
    out = set()
    try:
        with open(log_path) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "plan" and e.get("digest"):
                    out.add(e["digest"])
    except OSError:
        pass
    return out


def parse_day(text):
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def remote_check(rows, digests, today):
    """Findings for remote rows. Toolforge rows are scratch only and never looked at."""
    findings = []
    for r in rows:
        loc = r.get("location", "")
        if loc in SCRATCH_ONLY or loc not in REMOTE:
            continue
        name = "%s %s:%s" % (r.get("dataset_id", ""), loc, r.get("path", ""))
        if r.get("status") == "removed":
            changed = parse_day(r.get("updated_at"))
            if changed is None or today - changed <= timedelta(days=TURNED_DAYS):
                cited = set(HEX64.findall(r.get("note", "")))
                if not cited & digests:
                    findings.append("INCIDENT: remote row turned removed without a plan digest: %s" % name)
            continue
        if r.get("status") == "present":
            seen = parse_day(r.get("verified_at"))
            if seen is None or today - seen > timedelta(days=REMOTE_RECEIPT_DAYS):
                findings.append("remote receipt over %d days old (%s): %s; its custodian runs verify"
                                % (REMOTE_RECEIPT_DAYS, r.get("verified_at") or "never", name))
    return findings


def remote_findings(cfg):
    try:
        rows = read_rows(cfg.register)
    except OSError as e:
        return ["register not readable: %s" % e]
    return remote_check(rows, known_digests(cfg.custody_log), cfg.today())


def slot_busy(cfg):
    return os.path.exists(cfg.slot_lock)


def run(cfg):
    today = cfg.today().isoformat()
    os.makedirs(os.path.dirname(cfg.lock), exist_ok=True)
    fd = os.open(cfg.lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1, ["another storage_daily run holds the lock; skipped"]
        lines = ["# Storage daily report %s" % today, ""]
        if not cfg.on_power():
            return 0, write_report(cfg, today, lines + ["Deferred: the Mac is on battery (M9)."])
        if slot_busy(cfg):
            return 0, write_report(cfg, today, lines + ["Deferred: the Mac slot is held; the slot holder goes first (M9)."])
        failed = 0
        for name, argv in cfg.steps:
            code, out = cfg.runner(argv)
            failed += code not in (0, 1)
            lines += ["## %s (exit %d)" % (name, code), "", "```", out[-20000:], "```", ""]
        rf = remote_findings(cfg)
        lines += ["## remote check", ""] + (["- " + f for f in rf] or ["nothing to report"]) + [""]
        return (1 if failed or rf else 0), write_report(cfg, today, lines)
    finally:
        os.close(fd)


def write_report(cfg, today, lines):
    os.makedirs(cfg.reports, exist_ok=True)
    p = os.path.join(cfg.reports, "%s.md" % today)
    with open(p, "a") as f:
        f.write("\n".join(lines) + "\n")
    return lines


def main(argv):
    if argv not in (["run"], ["remote"]):
        print(__doc__)
        return 2
    cfg = Cfg(os.path.expanduser("~"))
    if argv == ["remote"]:
        out = remote_findings(cfg)
        for line in out:
            print(line)
        return 1 if out else 0
    code, lines = run(cfg)
    print("\n".join(lines[:3]))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
