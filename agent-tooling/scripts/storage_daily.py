#!/usr/bin/python3 -I
"""The daily storage job (storage policy v5, M4, M9; Annex C step 9 remote check).

Usage:
  storage_daily.py run       run the steps below once and write the daily report
  storage_daily.py remote    print only the remote check (reads the register; changes nothing)
  storage_daily.py baseline-remote-removed
                             one time: list the remote rows already removed, so the remote
                             check does not report them; refuses if the list exists (E2995)

Scheduled by launchd once a day (the plist is staged with the swap). At most one background
custody job runs at a time (M9): this job takes its own lock, runs only on mains power and when
the Mac slot is free, and runs its steps one after another:
  1. `custody.py ingest`      receipts into the shadow register (the trial; A1)
  2. `data_locations_check.py` on the canonical register, read-only (it refuses any other TSV)
  3. `custody.py reaper`      expired scratch leases: listed first, removed after 48 h
  4. `worktree_guard.py report`
  `custody.py purge` is not run here: it reads the drive's trash, which macOS (TCC) refuses to a
  launchd job's python. /usr/local/bin/custody-drive runs it, then `custody.py trash-offload`,
  from the offload job, and holds the one Full Disk Access grant (E3001); this report reads its
  log, notes/data-locations/custody/custody-drive.log, and never lists the drive itself.
  5. the remote check:
     - a remote row (hague, hf-private, hf-public, other) that turned `removed` in the last 14
       days without a plan digest that the custody log knows: an incident (M3, remote route);
       A removed row listed in custody/remote-removed-baseline.tsv, with the same updated_at,
       is a removal from before custody existed and is skipped; a later removal, or an edit to
       a listed row, is checked whatever date it carries. With no baseline every row is checked;
     - a present remote row whose last verification is over 14 days old (M9).
     Toolforge rows are left out: Toolforge is scratch space only and never counts as a copy
     (Lodewijk, 2026-12-07).
  6. the balance report (Lodewijk, 2026-12-08, E2865: space must not fill faster than it is freed):
     - everything blocked for more than 7 days, by reason, with the one command that clears it, or
       "no command: Lodewijk" where none exists (never an invented one). Sources: blocked
       `custody.py` plans and purge skips in the custody log, and worktree_retire refusals. Not
       covered: reaper refusals, which custody.py does not log;
     - the space balance over the last 7 days for the Mac and the drive: registered bytes added and
       freed, free disk, and the trend of the blocked list, from a daily snapshot in
       daily/balance/<date>.json;
     - unknown-tier datasets older than 14 days, by owner (reported, not enforced). A dataset has a
       tier when a row's class is irreplaceable, paper-output or pii, or `custody.py tier` set one;
       a "tested" note in the register does not count (12-08). Age is its oldest row's updated_at;
     - every worktree that worktree_retire kept, with its reason, from its latest refusal;
     - two backlog counts: live Mac/drive rows without a sha256 manifest (the verify queue), and
       irreplaceable, personal or paper-output datasets without a sealed drive row (the seal
       queue, D50(b)).
Exit code (R10): 0 when every part ran, also when it has findings; 1 only when a part did not do its
work (a step crashed or could not start, the register was unreadable, a report section failed, or
another run held the lock). The report's second line names the parts with findings and the parts
that failed, so launchd's "last exit" means something.
The report goes to ~/agent/notes/data-locations/daily/<date>.md; each director's daily report  (public-text: ok)
reads it. A step that fails is reported and the next step still runs.
"""
import csv
import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import date, timedelta

REMOTE = ("hague", "hf-private", "hf-public", "other")
SCRATCH_ONLY = ("toolforge",)
REMOTE_RECEIPT_DAYS = 14
TURNED_DAYS = 14
HEX64 = re.compile(r"\b[0-9a-f]{64}\b")
HEX64_FULL = re.compile(r"^[0-9a-f]{64}$")
DRIVE_END = re.compile(r"^(\S+) end purge=(-?\d+) trash-offload=(-?\d+)$")
DAY = 86400.0
STUCK_DAYS = 7
UNTIERED_DAYS = 14
BALANCE_KEEP_DAYS = 21
LOCAL = ("mac", "drive")
TIERED = {"irreplaceable", "paper-output", "pii"}
SEAL_CLASSES = {"irreplaceable", "pii", "paper-output"}   # D50(b): only these are sealed
NO_COMMAND = "no command: Lodewijk"
NOT_ON_DISK = "  (path not on disk: taken from the log, not checked)"
SNAPSHOT_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
# (pattern on the block text, reason, the command that clears it or NO_COMMAND). Commands only where
# one exists at this build and clears the block by itself (V3b section 2); {0} is the pattern's
# group, {target} the blocked path, {digest} the plan.
CLEARS = [
    (r"register row at a parent path covers the target: (\S+)", "a parent row covers the target", "custody.py retire {0}"),
    (r"rows? (?:lies |lie )?(?:only )?under the target", "register rows lie under the target", NO_COMMAND),
    (r"already in another plan", "the target is in another plan", "custody.py cancel <the other plan's digest>"),
    (r"KEEP lease", "a KEEP lease", NO_COMMAND),
    (r"\bKEEP\b", "a KEEP mark", NO_COMMAND),
    (r"receipt is \d+ days old", "a remote receipt is stale (no working verify on hague)", NO_COMMAND),
    (r"remaining copy (?:(?:mac|drive):)?(/[^:\s]+).*(?:is not there|changed since|cannot be checked)",
     "a remaining copy is missing or changed", "custody.py verify {0}"),
    (r"not mounted", "the drive is not mounted", NO_COMMAND),
    (r"sealed", "needs a sealed copy", NO_COMMAND),
    (r"below the minimum", "below the minimum", "sudo custody.py apply {digest}  (Lodewijk)"),
    (r"older than the lease", "a lease added to an existing folder", NO_COMMAND),
    (r"no manifest|differs from its manifest|unlisted file|changed since", "the target needs a fresh manifest",
     "custody.py verify {target}"),
    (r"no apply of this entry", "a trash entry with no apply in the log", NO_COMMAND),
    (r"receipts wait for ingest", "receipts wait for ingest", "custody.py ingest"),
]
HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(os.path.dirname(HERE), "settings", "storage-daily.json")
CUSTODY = "/usr/local/bin/custody.py"


class Cfg:
    def __init__(self, home, **kw):
        notes = os.path.join(home, "agent", "notes", "data-locations")
        self.home = home
        self.register = os.path.join(notes, "DATA-LOCATIONS.tsv")
        self.custody_log = os.path.join(notes, "custody", "custody-log.jsonl")
        self.drive_log = os.path.join(notes, "custody", "custody-drive.log")   # custody-drive (E3001)
        self.remote_baseline = os.path.join(notes, "custody", "remote-removed-baseline.tsv")
        self.reports = os.path.join(notes, "daily")
        self.lock = os.path.join(home, "agent", "run", "storage-daily.lock")
        self.slot_lock = os.path.join(home, "agent", "run", "mac-slot.json")
        self.today = date.today
        self.on_power = on_power
        custody = "/usr/local/bin/custody.py"
        self.steps = [
            ("ingest", [custody, "ingest"]),
            ("checker", ["/usr/bin/python3", os.path.join(HERE, "data_locations_check.py")]),
            ("reaper", [custody, "reaper"]),
            ("worktree guard", ["/usr/bin/python3", os.path.join(HERE, "worktree_guard.py"), "report"]),
        ]
        self.runner = run_step
        self.notes = os.path.join(home, "agent", "notes")
        self.drive = "/Volumes/Research"
        self.now = time.time
        self.free = lambda p: shutil.disk_usage(p).free
        self.staging = os.path.join(home, "agent", "trash-staging")
        self.flagger = installed_data_flags          # D54: custody.py's data-content check
        self.accounted = payload_accounted           # D54: worktree_retire's package-record rule
        self.limits = None                           # D55: None reads SETTINGS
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


BASELINE_COLS = ["dataset_id", "location", "path", "updated_at"]


def baseline_key(r):
    return tuple(r.get(c, "") for c in BASELINE_COLS)


def remote_removed(rows):
    """The remote removed rows, Toolforge left out, in register order."""
    return [r for r in rows if r.get("location") in REMOTE and r.get("location") not in SCRATCH_ONLY
            and r.get("status") == "removed"]


def read_baseline(path):
    """The keys of the removals from before custody (E2995); an empty set when there is no
    list, so every row is checked. A list with another header raises ValueError."""
    try:
        with open(path, newline="") as f:
            rd = csv.reader(f, delimiter="\t")
            if next(rd, None) != BASELINE_COLS:
                raise ValueError("%s: header is not %s" % (path, "\t".join(BASELINE_COLS)))
            return {tuple(x) for x in rd if len(x) == len(BASELINE_COLS)}
    except FileNotFoundError:
        return set()


def write_baseline(cfg):
    """One time: write the remote rows removed now to cfg.remote_baseline. Never overwrites:
    refuses with FileExistsError if the list is there. Returns (rows, sha256)."""
    keys = [baseline_key(r) for r in remote_removed(read_rows(cfg.register))]
    text = "".join("\t".join(k) + "\n" for k in [tuple(BASELINE_COLS)] + keys)
    if any("\t" in v or "\n" in v for k in keys for v in k):
        raise ValueError("a register value holds a tab or a newline; nothing written")
    fd = os.open(cfg.remote_baseline, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return len(keys), hashlib.sha256(text.encode()).hexdigest()


def remote_check(rows, digests, today, baseline=frozenset()):
    """Findings for remote rows. Toolforge rows are scratch only and never looked at. A removed
    row in BASELINE (same id, location, path and updated_at) predates custody: skipped."""
    findings = []
    for r in rows:
        loc = r.get("location", "")
        if loc in SCRATCH_ONLY or loc not in REMOTE:
            continue
        name = "%s %s:%s" % (r.get("dataset_id", ""), loc, r.get("path", ""))
        if r.get("status") == "removed":
            if baseline_key(r) in baseline:
                continue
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
    try:
        baseline, note = read_baseline(cfg.remote_baseline), []
    except (OSError, ValueError) as e:
        baseline, note = set(), ["remote baseline not readable, every removed row checked: %s" % e]
    return note + remote_check(rows, known_digests(cfg.custody_log), cfg.today(), baseline)


def read_jsonl(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def shown(value, exists=os.path.lexists):
    """A path from the agent-writable log, as a shell word that cannot run anything (V4 re-check R6),
    with a note when it is not on disk."""
    return shlex.quote(value) + ("" if exists(value) else NOT_ON_DISK)


def classify(text, target, digest, exists=os.path.lexists):
    """(reason, command). Values from the log are quoted; a digest that is not hex is not printed.
    Anything after two spaces in the command is a note, not part of it."""
    digest = digest if re.match(r"^[0-9a-f]{8,64}$", digest or "") else "<digest>"
    for pattern, reason, command in CLEARS:
        m = re.search(pattern, text or "")
        if m:
            vals = [shown(g, exists) for g in m.groups()]
            note = ""
            for v in vals + [shown(target, exists)]:
                if v.endswith(NOT_ON_DISK):
                    note = NOT_ON_DISK
            vals = [v[:-len(NOT_ON_DISK)] if v.endswith(NOT_ON_DISK) else v for v in vals]
            tgt = shlex.quote(target or "")
            out = command.format(*vals, target=tgt, digest=digest)
            return reason, out + (note if note and "{" in command else "")
    return "unclassified", NO_COMMAND


def parse_time(text):
    try:
        return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return None


def stuck(events, retire_events, now, exists=os.path.lexists):
    """Blocks that have held for more than STUCK_DAYS: [{kind, what, since, reason, command, text}]."""
    first, info, by_digest = {}, {}, {}
    for e in events:
        ev, ep = e.get("event"), float(e.get("epoch") or 0)
        if ev == "plan":
            t = ("plan", e.get("target"))
            if e.get("digest"):
                by_digest[e["digest"]] = t
            if e.get("blocks"):
                first.setdefault(t, ep)
                info[t] = (e["blocks"][0], e.get("digest", ""))
            else:
                first.pop(t, None)
        elif ev in ("apply", "cancel"):
            first.pop(("plan", e.get("target")) if e.get("target") else by_digest.get(e.get("digest")), None)
        elif ev == "purge-skip":
            t = ("purge", e.get("entry"))
            first.setdefault(t, ep)
            info[t] = (e.get("why", ""), "")
        elif ev == "purge-entry":
            first.pop(("purge", e.get("entry")), None)
    for e in retire_events:
        t = ("worktree", e.get("worktree"))
        if e.get("event") in ("refused", "remove-refused"):
            ep = parse_time(e.get("time"))
            if ep is not None:
                first.setdefault(t, ep)
                info[t] = (e.get("why") or "git worktree remove refused", "")
        elif e.get("event") == "removed":
            first.pop(t, None)
    items = []
    for t, since in first.items():
        kind, what = t
        if kind != "plan" and not exists(what):
            continue
        text, digest = info[t]
        reason, command = classify(text, what, digest, exists)
        items.append({"kind": kind, "what": what, "since": since, "reason": reason, "command": command,
                      "text": text})
    return [i for i in items if now - i["since"] > STUCK_DAYS * DAY]


def stuck_lines(items):
    if not items:
        return ["nothing blocked for more than %d days" % STUCK_DAYS]
    out = []
    for reason in sorted({i["reason"] for i in items}):
        mine = sorted((i for i in items if i["reason"] == reason), key=lambda i: i["since"])
        out += ["### %s (%d)" % (reason, len(mine)), ""]
        for i in mine:
            cmd, _, note = i["command"].partition("  ")
            out.append("- %s %s, blocked since %s: `%s`%s" % (
                i["kind"], shlex.quote(i["what"] or ""), time.strftime("%Y-%m-%d", time.localtime(i["since"])),
                cmd.replace("`", "'\\`'"), "  " + note if note else ""))
        out.append("")
    return out


def kept_worktrees(retire_events, exists=os.path.lexists):
    """Worktrees whose latest worktree_retire run refused and that still exist: [(path, why, time)].
    Whatever retire keeps is listed every day with its reason (Lodewijk, 2026-12-08)."""
    kept = {}
    for e in retire_events:
        if e.get("event") in ("refused", "remove-refused"):
            kept[e.get("worktree")] = (e.get("why") or "git worktree remove refused", e.get("time", ""))
        elif e.get("event") == "removed":
            kept.pop(e.get("worktree"), None)
    return [(w, why, t) for w, (why, t) in sorted(kept.items()) if w and exists(w)]


def kept_lines(kept):
    if not kept:
        return ["none"]
    return ["- %s (refused %s): %s" % (shlex.quote(w), t, why.replace("`", "'").replace("\n", " ")[:600])
            for w, why, t in kept]


def as_int(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def hb(n):
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if n >= size:
            return "%.1f %s" % (n / size, unit)
    return "%d B" % n


def snapshot(cfg, rows, stuck_count):
    snap = {"date": cfg.today().isoformat(), "rows": {loc: {} for loc in LOCAL}, "stuck": stuck_count,
            "free": {"mac": cfg.free(cfg.home),
                     "drive": cfg.free(cfg.drive) if cfg.drive and os.path.ismount(cfg.drive) else None}}
    for r in rows:
        if r.get("status") == "present" and r.get("location") in LOCAL:
            key = "%s\t%s" % (r.get("dataset_id", ""), r.get("path", ""))
            snap["rows"][r["location"]][key] = as_int(r.get("bytes"))
    return snap


def week_old(folder, today):
    want = (today - timedelta(days=7)).isoformat()
    low = (today - timedelta(days=10)).isoformat()
    try:
        names = sorted(n[:-5] for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        return None
    pick = want if want in names else max([d for d in names if low <= d <= want] or [None], key=lambda d: d or "")
    if not pick:
        return None
    with open(os.path.join(folder, pick + ".json")) as f:
        return json.load(f)


def balance_lines(old, new):
    lines = ["Last 7 days, since %s (registered bytes on present rows; free disk as measured):" % old["date"], ""]
    for loc in LOCAL:
        o, n = old["rows"].get(loc, {}), new["rows"].get(loc, {})
        added = freed = 0
        for k in n:
            if n[k] > o.get(k, 0):
                added += n[k] - o.get(k, 0)
        for k in o:
            if o[k] > n.get(k, 0):
                freed += o[k] - n.get(k, 0)
        net = added - freed
        a, b = old["free"].get(loc), new["free"].get(loc)
        disk = "free disk %s -> %s" % (hb(a), hb(b)) if a is not None and b is not None else "free disk: not measured on both dates"
        lines.append("- %s: added %s, freed %s, net %s%s; %s" % (loc, hb(added), hb(freed), "+" if net >= 0 else "-",
                                                                 hb(abs(net)), disk))
    lines.append("- stuck list: %d -> %d" % (old.get("stuck", 0), new.get("stuck", 0)))
    return lines


def save_snapshot(cfg, snap):
    """Write today's snapshot and remove this job's own old ones: only date-named regular files,
    never through a symlink (V4 re-check R5)."""
    folder = os.path.join(cfg.reports, "balance")
    os.makedirs(folder, exist_ok=True)
    if os.path.islink(folder) or os.path.realpath(folder) != os.path.abspath(folder):
        raise OSError("%s is or passes through a symlink: nothing written or removed" % folder)
    with open(os.path.join(folder, snap["date"] + ".json"), "w") as f:
        json.dump(snap, f, sort_keys=True)
    cutoff = (cfg.today() - timedelta(days=BALANCE_KEEP_DAYS)).isoformat()
    for n in os.listdir(folder):
        q = os.path.join(folder, n)
        if SNAPSHOT_NAME.match(n) and n[:-5] < cutoff:
            if os.path.isfile(q) and not os.path.islink(q):
                os.remove(q)


def untiered(rows, tiered, today):
    """{owner: [(dataset, oldest updated_at or None, largest row bytes)]} for datasets with no tier
    older than UNTIERED_DAYS. Reported, not enforced."""
    by = {}
    for r in rows:
        if r.get("status") != "removed":
            by.setdefault(r.get("dataset_id", ""), []).append(r)
    out = {}
    for ds, rs in sorted(by.items()):
        classes = {r.get("class", "") for r in rs}
        if classes & TIERED or ds in tiered:
            continue
        dates = [d for d in (parse_day(r.get("updated_at")) for r in rs) if d]
        first = min(dates) if dates else None
        if first is not None and (today - first).days <= UNTIERED_DAYS:
            continue
        owner = next((r.get("owner") for r in rs if r.get("owner")), "(no owner)")
        out.setdefault(owner, []).append((ds, first, max(as_int(r.get("bytes")) for r in rs)))
    return out


def untiered_lines(out):
    if not out:
        return ["none"]
    lines = []
    for owner in sorted(out):
        mine = out[owner]
        lines.append("- %s: %d datasets, %s (largest copy each): %s" % (
            owner, len(mine), hb(sum(b for _, _, b in mine)), ", ".join(d for d, _, _ in mine[:20])
            + (" and %d more" % (len(mine) - 20) if len(mine) > 20 else "")))
    return lines


def backlog(rows):
    lv = [r for r in rows if r.get("status") != "removed"]
    verify = [r for r in lv if r.get("location") in LOCAL and not HEX64_FULL.match(r.get("sha256_manifest", ""))]
    sealed = {r["dataset_id"] for r in lv if r.get("location") == "drive" and r.get("keep_register") == "sealed"}
    need = {r["dataset_id"] for r in lv if r.get("class") in SEAL_CLASSES} - sealed
    return {"verify": len(verify), "verify_bytes": sum(as_int(r.get("bytes")) for r in verify),
            "seal": len(need), "seal_bytes": sum(max(as_int(r.get("bytes")) for r in lv if r["dataset_id"] == d)
                                                 for d in need)}


def balance_report(cfg):
    out = []
    try:
        rows = read_rows(cfg.register)
    except OSError as e:
        return ["## balance report", "", "register not readable: %s" % e, ""]
    events = read_jsonl(cfg.custody_log)
    retire = [e for p in sorted(glob.glob(os.path.join(cfg.notes, "*", "worktree-notes", "retire-log.jsonl")))
              for e in read_jsonl(p)]
    items = []
    try:
        items = stuck(events, retire, cfg.now())
        out += ["## blocked more than 7 days", ""] + stuck_lines(items) + [""]
    except Exception as e:                   # one section failing must not stop the report
        out += ["## blocked more than 7 days", "", "section failed: %r" % e, ""]
    try:
        snap = snapshot(cfg, rows, len(items))
        old = week_old(os.path.join(cfg.reports, "balance"), cfg.today())
        out += ["## space balance", ""] + (balance_lines(old, snap) if old else
                                           ["no snapshot from 7 days ago yet; today's is saved"]) + [""]
        save_snapshot(cfg, snap)
    except Exception as e:
        out += ["## space balance", "", "section failed: %r" % e, ""]
    try:
        tiered = {e.get("dataset_id") for e in events if e.get("event") == "tier"}
        out += ["## unknown tier, over %d days, by owner (reported, not enforced)" % UNTIERED_DAYS, ""] + \
            untiered_lines(untiered(rows, tiered, cfg.today())) + [""]
    except Exception as e:
        out += ["## unknown tier", "", "section failed: %r" % e, ""]
    try:
        out += ["## worktrees kept by worktree_retire", ""] + kept_lines(kept_worktrees(retire)) + [""]
    except Exception as e:
        out += ["## worktrees kept by worktree_retire", "", "section failed: %r" % e, ""]
    try:
        b = backlog(rows)
        out += ["## backlog", "", "- verify queue: %d Mac/drive rows without a sha256 manifest (%s)" % (b["verify"], hb(b["verify_bytes"])),
                "- seal queue: %d irreplaceable, personal or paper-output datasets without a sealed drive row (%s)"
                % (b["seal"], hb(b["seal_bytes"])), ""]
    except Exception as e:
        out += ["## backlog", "", "section failed: %r" % e, ""]
    try:
        caches, off = trash_report(cfg)
        out += ["## caches in the trash", ""] + caches + ["", "## trash offload", ""] + off + [""]
    except Exception as e:
        out += ["## caches in the trash", "", "section failed: %r" % e, "", "## trash offload", "",
                "section failed: %r" % e, ""]
    return out


# ---------------------------------------------------------------- D54 part 3 and D55: the trash

def installed_data_flags(root, rels):
    """data_flags from the installed custody.py, loaded only when root owns it and nobody else can
    write it (the repo copy is agent-writable and is never trusted for a check)."""
    import importlib.util
    if not locked(os.lstat(CUSTODY)):
        raise RuntimeError("%s is not a root-owned file nobody else can write; no flag check" % CUSTODY)
    spec = importlib.util.spec_from_file_location("custody_installed", CUSTODY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.data_flags(root, rels)


def locked(st):
    """True only for a regular file owned by root that neither group nor others can write."""
    import stat as S
    return S.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022


def payload_accounted(root):
    sys.path.insert(0, HERE)
    try:
        import worktree_retire
    finally:
        sys.path.remove(HERE)
    return worktree_retire.Caches(root, payload=True).accounted


def read_limits(cfg):
    if cfg.limits is not None:
        return cfg.limits
    with open(SETTINGS) as f:
        return json.load(f)


def trash_list(top):
    """(entry, meta) under TOP/<day>/<name>; a name starting with '.' is a half-made copy."""
    out = []
    if not os.path.isdir(top):
        return out
    for day in sorted(os.listdir(top)):
        dd = os.path.join(top, day)
        if day.startswith(".") or not os.path.isdir(dd) or os.path.islink(dd):
            continue
        for n in sorted(os.listdir(dd)):
            e = os.path.join(dd, n)
            if n.startswith(".") or os.path.islink(e) or not os.path.isdir(e):
                continue
            try:
                with open(os.path.join(e, "entry.json")) as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                meta = None
            out.append((e, meta if isinstance(meta, dict) else None))
    return out


def payload_files(payload):
    """Files and symlinks under PAYLOAD, relative to it; links are listed, never followed."""
    rels = []
    for d, dirs, files in os.walk(payload):
        rels += [os.path.relpath(os.path.join(d, n), payload) for n in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]]
    return sorted(rels)


def tree_bytes(path):
    return sum(os.lstat(os.path.join(d, n)).st_size for d, _, files in os.walk(path) for n in files)


def cache_flags(cfg, entry):
    """[(rel, why)]: data-looking content, and files no package record accounts for."""
    payload = os.path.join(entry, "payload")
    rels = payload_files(payload)
    try:
        flags = list(cfg.flagger(payload, rels))
    except Exception as e:
        flags = [("*", "content check failed: %s" % e)]
    try:
        ok = cfg.accounted(payload)
        flags += [(r, "not accounted for by a package record") for r in rels if not ok(r)]
    except Exception as e:
        flags += [("*", "package-record check failed: %s" % e)]
    return flags


DRIVE_STEPS_DAYS = 7
DRIVE_LOG_TAIL = 1 << 20
DRIVE_RUN_LINES = 60


def drive_run(path):
    """The last complete custody-drive run in its log: (end epoch, {step: exit}, lines), or None.
    A run is the lines from a 'start' line to its 'end purge=N trash-offload=M' line."""
    from datetime import datetime
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - DRIVE_LOG_TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for i in range(len(lines) - 1, -1, -1):
        m = DRIVE_END.match(lines[i])
        if not m:
            continue
        start = max((j for j in range(i) if lines[j].endswith(" start")), default=None)
        if start is None:
            return None
        try:
            end = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except ValueError:
            return None
        return end, {"purge": int(m.group(2)), "trash-offload": int(m.group(3))}, lines[start:i + 1]
    return None


def drive_lines(cfg, now):
    """D55 with E3001: when the drive steps last ran, their exit codes, and their output."""
    run = drive_run(cfg.drive_log)
    if run is None:
        return ["- FLAG: drive steps (custody-drive: purge, trash-offload) never ran; no log at %s"
                % cfg.drive_log], []
    end, codes, lines = run
    days = (now - end) / DAY
    head = ["- %sdrive steps last ran %.1f days ago (%s): purge exit %d, trash-offload exit %d" % (
        "FLAG: " if days > DRIVE_STEPS_DAYS or any(codes.values()) else "", days,
        time.strftime("%Y-%m-%d %H:%M", time.localtime(end)), codes["purge"], codes["trash-offload"])]
    body = ["    " + l for l in lines[-DRIVE_RUN_LINES:]]
    return head, body


def trash_report(cfg):
    """(caches lines, offload lines). D54 part 3: every worktree cache in the Mac trash staging,
    with owner, origin, size, the content flags re-derived from its payload (entry.json is not
    trusted for them) and the one restore command; the drive's trash is shown as custody-drive's
    last run (E3001), never listed here. D55: Mac trash still waiting, the offload's pulse, and
    when the drive steps last ran."""
    now, lim = cfg.now(), read_limits(cfg)
    caches = []
    staged = trash_list(cfg.staging)
    for entry, meta in staged:
        if not meta or meta.get("kind") != "worktree-cache":
            continue
        flags = cache_flags(cfg, entry)
        caches.append("- %s %s (%s, %s), owner %s: %s" % (
            "FLAG" if flags else "ok", meta.get("origin", "?"), "mac", hb(tree_bytes(entry)),
            meta.get("owner", "?"), "%d file(s) flagged" % len(flags) if flags else "nothing flagged"))
        caches += ["    - %s: %s" % (r, why) for r, why in flags[:20]]
        if len(flags) > 20:
            caches.append("    - ... and %d more" % (len(flags) - 20))
        caches.append("    restore: %s restore %s" % (CUSTODY, shlex.quote(entry)))
    if not caches:
        caches = ["no worktree caches in the Mac trash staging"]
    head, body = drive_lines(cfg, now)
    caches += ["drive trash: not read by this job (TCC); custody-drive's last run:"] + (body or ["    none"])

    waiting = sum(tree_bytes(e) for e, _ in staged)
    oldest = min((os.lstat(e).st_mtime for e, _ in staged), default=None)
    off = ["- Mac trash staging: %d entr%s waiting, %s" % (len(staged), "y" if len(staged) == 1 else "ies", hb(waiting))]
    if waiting > lim["offload_wait_bytes"] or (oldest is not None and now - oldest > lim["offload_wait_days"] * DAY):
        off.append("- FLAG: Mac trash waits over %s or older than %d days (oldest %.1f days)"
                   % (hb(lim["offload_wait_bytes"]), lim["offload_wait_days"],
                      (now - oldest) / DAY if oldest is not None else 0))
    last = max((e["epoch"] for e in read_jsonl(cfg.custody_log)
                if e.get("event") == "trash-offload" and isinstance(e.get("epoch"), (int, float))), default=None)
    if last is None or now - last > lim["offload_silence_hours"] * 3600:
        off.append("- FLAG: the trash offload has not run in %d h (last: %s)" % (
            lim["offload_silence_hours"], "never" if last is None else time.strftime("%Y-%m-%d %H:%M", time.localtime(last))))
    else:
        off.append("- trash offload last ran %.1f h ago" % ((now - last) / 3600))
    return caches, off + head


NO_MARKER = re.compile(r"^refused\s+(\S.*?): scratch root .* has no root marker \S+$")


def collapse_no_marker(out):
    """The reaper refuses every worktree scratch folder that has no root marker, every day, and twice
    when a folder is reachable by two paths. Nothing is wrong with them: one line with the count and
    the folders by their real path (R16). Every other refusal keeps its own line."""
    keep, folders, at = [], {}, None
    for line in out.split("\n"):
        m = NO_MARKER.match(line)
        if not m:
            keep.append(line)
            continue
        at = len(keep) if at is None else at
        folders[os.path.realpath(m.group(1))] = True
    if folders:
        names = ", ".join(p.split("/.claude/worktrees/")[-1].split("/")[0] for p in folders)
        keep.insert(at, "not looked at: %d worktree scratch folder(s) without a root marker (nothing to do): %s"
                    % (len(folders), names))
    return "\n".join(keep)


def step_result(code, out):
    """'ok', 'findings' or 'failed'. The steps exit 1 for findings, but so does a Python crash."""
    if code == 0:
        return "ok"
    return "findings" if code == 1 and "Traceback (most recent call last)" not in out else "failed"


def last_full_run(cfg):
    """When the job last really ran: a job that is put off every morning (travelling, on battery at
    06:30) must not look like a quiet one. A full run leaves a snapshot in daily/balance/."""
    try:
        days = [d for d in (parse_day(n[:-5]) for n in os.listdir(os.path.join(cfg.reports, "balance"))
                            if SNAPSHOT_NAME.match(n)) if d]
    except OSError:
        days = []
    if not days:
        return "FLAG: no full run on record."
    ago = (cfg.today() - max(days)).days
    return "%sLast full run %d day(s) ago (%s)." % ("FLAG: " if ago > 3 else "", ago, max(days).isoformat())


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
            return 0, write_report(cfg, today, lines + ["Deferred: the Mac is on battery (M9). " + last_full_run(cfg)])
        if slot_busy(cfg):
            return 0, write_report(cfg, today, lines + ["Deferred: the Mac slot is held; the slot holder goes first (M9). " + last_full_run(cfg)])
        parts = {"findings": [], "failed": []}
        for name, argv in cfg.steps:
            code, out = cfg.runner(argv)
            result = step_result(code, out)
            parts.setdefault(result, []).append(name)
            lines += ["## %s (%s, exit %d)" % (name, result, code), "", "```", collapse_no_marker(out)[-20000:], "```", ""]
        rf = remote_findings(cfg)
        if rf:
            parts["failed" if rf[0].startswith(("register not readable", "remote baseline not readable"))
                  else "findings"].append("remote check")
        lines += ["## remote check", ""] + (["- " + f for f in rf] or ["nothing to report"]) + [""]
        balance = balance_report(cfg)
        if any(l.startswith(("section failed: ", "register not readable: ")) for l in balance):
            parts["failed"].append("balance report")
        lines += balance
        lines.insert(1, "Findings: %s. Failed: %s." % (", ".join(parts["findings"]) or "none",
                                                      ", ".join(parts["failed"]) or "none"))
        return (1 if parts["failed"] else 0), write_report(cfg, today, lines)
    finally:
        os.close(fd)


def write_report(cfg, today, lines):
    os.makedirs(cfg.reports, exist_ok=True)
    p = os.path.join(cfg.reports, "%s.md" % today)
    with open(p, "a") as f:
        f.write("\n".join(lines) + "\n")
    return lines


def main(argv):
    if argv not in (["run"], ["remote"], ["baseline-remote-removed"]):
        print(__doc__)
        return 2
    cfg = Cfg(os.path.expanduser("~"))
    if argv == ["baseline-remote-removed"]:
        try:
            n, sha = write_baseline(cfg)
        except FileExistsError:
            print("refused: %s exists; nothing is overwritten" % cfg.remote_baseline, file=sys.stderr)
            return 2
        except (OSError, ValueError) as e:
            print("refused: %s" % e, file=sys.stderr)
            return 2
        print("wrote %d rows to %s, sha256 %s" % (n, cfg.remote_baseline, sha))
        return 0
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
