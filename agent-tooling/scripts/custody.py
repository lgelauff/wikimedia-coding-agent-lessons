#!/usr/bin/python3 -I
"""Custody of registered data: receipts, copies, the delete gate (storage policy v5, M1b-M5, M9;
Annex C steps 5 and 8).

Usage:
  custody.py verify PATH            hash PATH, write a receipt; flag (uchg) an irreplaceable
                                    registered copy on the Mac or the drive (M1b)
  custody.py ingest                 apply waiting receipts to the register copy this install
                                    writes (the shadow copy during the trial) (M4)
  custody.py copy SRC DEST          copy to a fixed destination, hashing; never overwrites,
                                    never copies flags, refuses personal data (M5)
  custody.py retire PATH [--keeper K]
                                    the gate (M3): a plan with exact paths, hashes, class and
                                    remaining copies, and its digest. Removes nothing.
  custody.py apply DIGEST           carry out a plan (switched off at the swap: dry-run only)
  custody.py cancel DIGEST          drop a plan
  custody.py trash                  list trash entries with age and bytes
  custody.py restore ENTRY          put a trash entry back, checked against the plan's hashes
  custody.py purge                  remove trash entries older than 7 days; re-runs the gate
  custody.py reaper                 list expired scratch leases; remove what stayed listed 48 h
  custody.py tier DATASET CLASS [--min0 --inputs ID,ID]
                                    the only way to change a tier; logged, applied by ingest
  custody.py selftest               the tool's own checks; the root-only part runs under sudo

The register is read from one fixed path; there is no flag or environment variable that
relaxes a check (A12). Under sudo the tool drops to the calling user at once and lifts exactly
one named check (below the minimum for apply and purge; the sealed-copy condition for a tier
lowering); KEEP marks, the exact path, unlisted files and the re-hash still block. Install
root-owned and self-contained (stdlib only); it runs Python isolated (-I). It prints its own
sha256 first, to compare with the reviewed commit.
"""
import csv
import errno
import fcntl
import hashlib
import io
import json
import os
import platform
import plistlib
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime

# ---------------------------------------------------------------- fixed values

COLUMNS = ["dataset_id", "project", "owner", "what", "class", "location", "path", "bytes",
           "sha256_manifest", "verified_at", "verified_how", "keep_register", "rebuild",
           "status", "updated_at", "updated_by", "note"]
CLASSES = {"paper-output", "irreplaceable", "input", "derived", "cache", "pii"}
NEEDS_TWO = {"paper-output", "irreplaceable", "pii"}
LOCAL = ("mac", "drive")
VOLUME_UUID = "A6F9ADD9-3189-41ED-8D98-BC84325C48C0"   # the Research drive (cold_seal.py)
GIB = 1 << 30
DAY = 86400
FRESH_SECONDS = DAY            # D27: a copy younger than 24 h does not count
REMOTE_FRESH_DAYS = 7          # M3 item 6: remote copies count on a receipt under 7 days old
PLAN_DAYS = 7                  # M2: plans expire after 7 days
TRASH_DAYS = 7                 # M2: purge after 7 days
REAPER_SECONDS = 48 * 3600     # M9: remove only what stayed listed 48 h
SLACK = 2.0                    # seconds of clock slack for "created after the lease"
APPLY_ENABLED = False          # switch 1 of the swap (Annex C): retire stays dry-run only
LEASE_FILE = ".custody-lease"
ROOT_MARKER = ".custody-scratch-root"
IN_PROGRESS = "_in-progress"
KEEP_LEASE = "KEEP"
MIN0 = re.compile(r"(?:^|\|)\s*min-copies:0\b")
# A receipt's command counts as a byte check by its verb, never by a word inside a path (V1-A18).
BYTE_TOOLS = {"sha1sum", "sha224sum", "sha256sum", "sha384sum", "sha512sum", "shasum", "md5",
              "md5sum", "b3sum", "cmp", "diff"}
TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "copy"), ("hague_pull.py", "run")}
FUTURE_SLACK = 300             # a receipt from the future is refused (V1-B2)
RECHECK_SECONDS = DAY          # F3: a remote copy frees the last local copy on a recheck < 24 h old
HEX64 = re.compile(r"\b[0-9a-f]{64}\b")
BYTE_CHECK = re.compile(r"sha\d*sum|shasum|md5|b3sum|rsync\s+[^;]*--checksum|\bdiff\b|\bcmp\b"
                        r"|custody\.py verify", re.I)
TESTED_RECIPE = re.compile(r"(?<![\w-])tested \d{4}-\d{2}-\d{2}\b", re.I)
UNTESTED = re.compile(r"\bnot tested\b|\buntested\b", re.I)
KEEP_MARK = re.compile(r"(?<![A-Za-z0-9])KEEP(?!-LIFTED(?![\w-]))(?![a-z])")
KEEP_LIFT = re.compile(r"(?<![A-Za-z0-9])KEEP-LIFTED(?![\w-])(?:\s+(\d{4}-\d{2}-\d{2})\s+by\s+"
                       r"([^\s:;|,()]+)(?:\s*\(set by\s+([^\s:;|,()]+)\))?)?")
LODEWIJK = "Lodewijk"
INTERNAL = ("/", "/System/Volumes/Data")
CARD_FIELDS = ("sensitivity", "may_live", "confirmed_by", "confirmed_on")

RUN_COPIES = set()   # copies made in this run never count toward a delete (Annex C step 5)


class Refused(Exception):
    pass


class Cfg:
    """Every place the tool reads or writes. The CLI builds the one fixed Cfg from the calling
    user's home; tests build their own inside the test module (M3 item 8)."""

    def __init__(self, home, **kw):
        notes = os.path.join(home, "agent", "notes", "data-locations")
        self.home = home
        self.register = os.path.join(notes, "DATA-LOCATIONS.tsv")
        # Register handover (Annex C): during the trial ingest writes only to the shadow copy.
        self.ingest_target = os.path.join(notes, "shadow", "DATA-LOCATIONS.tsv")
        self.inbox = os.path.join(notes, "receipts", "inbox")
        self.receipts = os.path.join(notes, "receipts")
        self.manifests = os.path.join(notes, "manifests-custody")
        self.cards = os.path.join(notes, "cards")
        self.state = os.path.join(notes, "custody")
        self.drive = "/Volumes/Research"
        self.drive_uuid = VOLUME_UUID
        self.scratch_volume = None        # S3 does not exist yet; set when it is created
        self.scratch_uuid = None
        self.mac_scratch = os.path.join(home, "agent", "scratch")
        self.data_root = os.path.join(home, "agent", "data")
        self.repo_parents = [os.path.join(home, p) for p in ("dev", "GitHub",
                                                              os.path.join("Documents", "GitHub"))]
        self.denied = [os.path.join(home, "Data_pii")]
        self.drive_floor = 100 * GIB
        self.mac_floor = 10 * GIB
        self.purge_cap = 200 * GIB
        self.apply_enabled = APPLY_ENABLED
        self.uuid_reader = diskutil_uuid
        self.internal = INTERNAL
        self.require_mount = True
        self.seal_flag = stat.SF_IMMUTABLE
        self.writers = open_writers
        self.now = time.time
        self.free = lambda p: shutil.disk_usage(p).free
        self.session = os.environ.get("CUSTODY_SESSION", "")
        self.tty = read_tty
        self.trash = None
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Cfg field %s" % k)
            setattr(self, k, v)
        if self.trash is None:
            self.trash = os.path.join(self.drive, ".custody-trash")

    @property
    def dest_roots(self):
        """M5: the fixed list of copy destinations."""
        return [os.path.join(self.drive, "incoming"), os.path.join(self.drive, "datasets"),
                self.data_root]

    def inboxes(self):
        """The notes inbox, plus .claude/receipts/ of every main checkout (D41)."""
        out = [self.inbox]
        for parent in self.repo_parents:
            try:
                names = sorted(os.listdir(parent))
            except OSError:
                continue
            for n in names:
                repo = os.path.join(parent, n)
                if os.path.isdir(os.path.join(repo, ".git")):   # a worktree has a .git file
                    out.append(os.path.join(repo, ".claude", "receipts"))
        return out


# ---------------------------------------------------------------- small helpers

def read_tty(prompt):
    with open("/dev/tty") as tty:
        print(prompt, end="", flush=True)
        return tty.readline().strip()


def diskutil_uuid(path):
    out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", path],
                         capture_output=True, check=True).stdout
    return plistlib.loads(out).get("VolumeUUID")


def open_writers(top):
    """Files under top that a process has open for writing (lsof; as the calling user)."""
    r = subprocess.run(["/usr/sbin/lsof", "-nP", "-F", "pan"], capture_output=True, text=True,
                       errors="surrogateescape")
    found, pid, mode = [], None, ""
    for line in r.stdout.splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p":
            pid = val
        elif tag == "a":
            mode = val
        elif tag == "n":
            if under(val, top) and ("w" in mode or "u" in mode):
                found.append("%s (pid %s)" % (val, pid))
            mode = ""
    return found


def under(path, top):
    """path is top or inside it (string test on normalised paths; no substring match)."""
    path, top = os.path.normpath(path), os.path.normpath(top)
    return path == top or path.startswith(top.rstrip("/") + "/")


def strictly_under(path, top):
    return under(path, top) and os.path.normpath(path) != os.path.normpath(top)


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def self_digest():
    return sha256_file(os.path.realpath(__file__))


def today_str(cfg):
    return time.strftime("%Y-%m-%d", time.localtime(cfg.now()))


def stamp(cfg):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cfg.now()))


def write_atomic(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def append_line(path, obj):
    """Append-only log (M3 item 10)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(obj, sort_keys=True) + "\n")


def log(cfg, event, **kw):
    append_line(os.path.join(cfg.state, "custody-log.jsonl"),
                dict(kw, event=event, time=stamp(cfg), epoch=cfg.now(), session=cfg.session))


def read_log(cfg):
    p = os.path.join(cfg.state, "custody-log.jsonl")
    out = []
    if os.path.exists(p):
        with open(p) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


class Lock:
    """One global lock (fcntl.flock) around check and remove. The file holds the plans whose
    rows are retiring (M2, B4); those rows never count as remaining copies."""

    def __init__(self, cfg, name="custody.lock", wait=True):
        self.path = os.path.join(cfg.state, name)
        self.wait = wait

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            os.close(self.fd)
            raise Refused("another custody job holds %s" % self.path)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)

    def retiring(self):
        os.lseek(self.fd, 0, 0)
        raw = b""
        while True:
            b = os.read(self.fd, 1 << 16)
            if not b:
                break
            raw += b
        try:
            return json.loads(raw.decode() or "{}")
        except ValueError:
            raise Refused("lock file %s is not readable JSON; fix by hand" % self.path)

    def set_retiring(self, data):
        raw = json.dumps(data, sort_keys=True).encode()
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, 0)
        os.write(self.fd, raw)


# ---------------------------------------------------------------- volumes and places

def check_volume(volume, uuid, cfg):
    """The volume is mounted, not an internal-disk folder, and carries the expected UUID."""
    if not uuid:
        raise Refused("%s has no UUID on record: cannot verify" % volume)
    if not os.path.isdir(volume):
        raise Refused("%s is not mounted: cannot verify" % volume)
    if cfg.require_mount:
        if not os.path.ismount(volume):
            raise Refused("%s is a plain folder, not a mounted volume" % volume)
        dev = os.stat(volume).st_dev
        for p in cfg.internal:
            if os.path.exists(p) and os.stat(p).st_dev == dev:
                raise Refused("%s is on the internal disk (%s)" % (volume, p))
    try:
        got = cfg.uuid_reader(volume)
    except (OSError, subprocess.CalledProcessError) as e:
        raise Refused("cannot read the volume UUID of %s: %s" % (volume, e))
    if got != uuid:
        raise Refused("volume UUID of %s is %r, expected %s" % (volume, got, uuid))


def location_of(path, cfg):
    """mac or drive for a local path; the drive's UUID is checked."""
    if under(path, cfg.drive):
        check_volume(cfg.drive, cfg.drive_uuid, cfg)
        return "drive"
    if platform.system() != "Darwin":
        raise Refused("custodian host not configured for this tool: cannot name the location")
    return "mac"


def is_denied(path, cfg):
    return any(under(path, d) for d in cfg.denied)


def in_worktree(path):
    return "/.claude/worktrees/" in os.path.normpath(path) + "/"


def check_real(path, what="path"):
    """Absolute, present, and not passing through a symlink."""
    if not os.path.isabs(path):
        raise Refused("%s is not an absolute path: %s" % (what, path))
    norm = os.path.normpath(path)
    if not os.path.lexists(norm):
        raise Refused("%s not found: %s" % (what, path))
    if os.path.realpath(norm) != norm:
        raise Refused("%s is or passes through a symlink (real path %s)"
                      % (path, os.path.realpath(norm)))
    return norm


# ---------------------------------------------------------------- manifests

def walk_files(top):
    """(relative path, full path) for every file at or under top. Refuses symlinks and
    anything that is not a plain file or folder."""
    st = os.lstat(top)
    if stat.S_ISLNK(st.st_mode):
        raise Refused("%s is a symlink" % top)
    if stat.S_ISREG(st.st_mode):
        return [(os.path.basename(top), top)]
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("%s is not a file or folder" % top)
    out = []
    for d, dirs, files in os.walk(top, followlinks=False):
        dirs.sort()
        for n in sorted(dirs + files):
            q = os.path.join(d, n)
            s = os.lstat(q)
            if stat.S_ISLNK(s.st_mode):
                raise Refused("%s contains a symlink: %s" % (top, q))
            if stat.S_ISREG(s.st_mode):
                out.append((os.path.relpath(q, top), q))
            elif not stat.S_ISDIR(s.st_mode):
                raise Refused("%s contains a special file: %s" % (top, q))
    return sorted(out)


def manifest_of(top):
    """{relative path: sha256}, total bytes."""
    entries, total = {}, 0
    for rel, full in walk_files(top):
        entries[rel] = sha256_file(full)
        total += os.lstat(full).st_size
    return entries, total


def manifest_text(entries):
    return "".join("%s  %s\n" % (entries[k], k) for k in sorted(entries)).encode()


def manifest_sha(entries):
    return sha256_bytes(manifest_text(entries))


def parse_manifest_text(text):
    out = {}
    for line in text.decode("utf-8", "surrogateescape").splitlines():
        m = re.match(r"^([0-9a-f]{64})  (.+)$", line)
        if m:
            out[m.group(2)] = m.group(1)
    return out


def store_manifest(cfg, entries):
    sha = manifest_sha(entries)
    p = os.path.join(cfg.manifests, sha + ".sha256")
    if not os.path.exists(p):
        write_atomic(p, manifest_text(entries))
    return sha


def load_manifest(cfg, sha):
    p = os.path.join(cfg.manifests, sha + ".sha256")
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        raw = f.read()
    if sha256_bytes(raw) != sha:
        return None
    return parse_manifest_text(raw)


def diff_manifest(old, new):
    """What differs between a stored manifest and the tree now (P030, E2561)."""
    out = []
    for k in sorted(set(new) - set(old)):
        out.append("unlisted file: %s" % k)
    for k in sorted(set(old) - set(new)):
        out.append("missing file: %s" % k)
    for k in sorted(set(old) & set(new)):
        if old[k] != new[k]:
            out.append("changed bytes: %s" % k)
    return out


def set_flags(top, flag, on):
    """chflags -R: on adds flag, off removes it; never follows a symlink."""
    paths = [top]
    if os.path.isdir(top) and not os.path.islink(top):
        for d, dirs, files in os.walk(top, followlinks=False):
            paths += [os.path.join(d, n) for n in dirs + files]
    if not on:
        paths = [top] + paths[1:]   # clear from the top down, so children become writable
    for p in (paths if not on else reversed(paths)):
        st = os.lstat(p)
        new = (st.st_flags | flag) if on else (st.st_flags & ~flag)
        if new != st.st_flags:
            os.chflags(p, new, follow_symlinks=False)


def has_flag(top, flag):
    try:
        return bool(os.lstat(top).st_flags & flag)
    except OSError:
        return False


def seal_proven(path, cfg):
    """Sealed now: on the UUID-checked drive, and the folder and everything in it carry the
    system-immutable flag (M1; the same proof cold_seal.py gives)."""
    try:
        check_volume(cfg.drive, cfg.drive_uuid, cfg)
    except Refused as e:
        return False, str(e)
    if not under(path, cfg.drive) or not os.path.lexists(path):
        return False, "not on the drive or not there"
    if os.path.realpath(path) != os.path.normpath(path):
        return False, "passes through a symlink"
    for d, dirs, files in [(os.path.dirname(path), [], [os.path.basename(path)])] + list(
            os.walk(path, followlinks=False)):
        for n in dirs + files:
            q = os.path.join(d, n)
            if not os.lstat(q).st_flags & cfg.seal_flag:
                return False, "no seal flag on %s" % q
    return True, ""


def safe_makedirs(path):
    """Create path's missing folders only below an existing folder reached without a symlink."""
    a = os.path.normpath(path)
    while not os.path.lexists(a):
        a = os.path.dirname(a)
    if os.path.realpath(a) != a or not os.path.isdir(a):
        raise Refused("%s is or passes through a symlink, or is not a folder; nothing created" % a)
    os.makedirs(path, exist_ok=True)


def bytes_now(path):
    total = 0
    for _, full in walk_files(path):
        total += os.lstat(full).st_size
    return total


# ---------------------------------------------------------------- register and cards

def read_tsv(path, columns=COLUMNS):
    """Rows of a TSV whose header is exactly `columns` and whose every line has that many
    fields. Anything else is refused (ingest: column-count assert)."""
    with open(path, "rb") as f:
        raw = f.read()
    return parse_tsv(raw, columns, path)


def parse_tsv(raw, columns, name):
    text = raw.decode("utf-8", "surrogateescape")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0].split("\t") != columns:
        raise Refused("%s: header is not the %d register columns" % (name, len(columns)))
    rows = []
    for n, line in enumerate(lines[1:], 2):
        f = line.split("\t")
        if len(f) != len(columns):
            raise Refused("%s line %d has %d columns, expected %d" % (name, n, len(f), len(columns)))
        rows.append(dict(zip(columns, f)))
    return rows


def dump_tsv(rows, columns=COLUMNS):
    out = ["\t".join(columns)]
    for r in rows:
        vals = [r.get(c, "") for c in columns]
        for v in vals:
            if "\t" in v or "\n" in v:
                raise Refused("a register value holds a tab or newline: %r" % v[:40])
        out.append("\t".join(vals))
    return ("\n".join(out) + "\n").encode("utf-8", "surrogateescape")


def load_register(cfg, path=None):
    """Canonical register only (M3 item 8): a TSV at any other path is refused."""
    if path is not None and os.path.realpath(path) != os.path.realpath(cfg.register):
        raise Refused("only the canonical register %s is read; refused %s" % (cfg.register, path))
    return read_tsv(cfg.register)


def live(rows):
    return [r for r in rows if r["status"] != "removed"]


def place(row):
    return "hf" if row["location"] in ("hf-private", "hf-public") else row["location"]


def tested_recipe(text):
    return bool(TESTED_RECIPE.search(text or "")) and not UNTESTED.search(text or "")


def tier(ds_rows):
    """'nr' (irreplaceable: 2 copies, 1 sealed), '1c' (rebuildable) or 'unknown' (as nr)."""
    classes = {r["class"] for r in ds_rows}
    if classes & NEEDS_TWO:
        return "nr"
    return "1c" if any(tested_recipe(r["rebuild"]) for r in ds_rows) else "unknown"


def min0(ds_rows):
    return any(MIN0.search(r["note"]) for r in ds_rows)


def minimum_for(ds_rows):
    """Counting copies a dataset must keep: 2 for irreplaceable (and unknown), else 1; 0 only for
    a cache whose every row is class cache and carries the min-copies:0 mark (D31; V1-B6)."""
    rows = live(ds_rows) or ds_rows
    if tier(rows) in ("nr", "unknown"):
        return 2
    return 0 if min0(rows) and all(r["class"] == "cache" for r in rows) else 1


def byte_check_command(command, remote=False):
    """Does a receipt's command hash bytes? Judged by its program and verb (V1-A18, V1-B1). A
    remote receipt counts only when custody.py verify wrote it (V1-B2)."""
    try:
        argv = shlex.split(command or "")
    except ValueError:
        return False
    if argv and os.path.basename(argv[0]).startswith("python") and len(argv) > 1:
        argv = argv[1:]
    if not argv:
        return False
    tool = os.path.basename(argv[0])
    verb = argv[1] if len(argv) > 1 else ""
    if remote:
        return (tool, verb) == ("custody.py", "verify")
    if tool in BYTE_TOOLS or (tool, verb) in TOOL_VERBS:
        return True
    return tool == "rsync" and "--checksum" in argv


def manifest_hash(row):
    m = HEX64.search(row["sha256_manifest"].lower())
    return m.group(0) if m else None


def byte_checked(row):
    return bool(row["verified_at"]) and bool(BYTE_CHECK.search(row["verified_how"]))


def counts(row):
    if row["status"] != "present" or not byte_checked(row):
        return False
    if row["location"] == "toolforge":     # scratch space only, never a copy (Lodewijk, 2026-12-07)
        return False
    return True


def keep_marks(r, today=None):
    """Why the row's note keeps it (E1728, D42), or None. Same rule as data_locations_check."""
    note = unicodedata.normalize("NFKC", r["note"])
    if KEEP_MARK.search(note):
        return "KEEP mark in the row's note"
    for m in KEEP_LIFT.finditer(note):
        if not m.group(1):
            return "KEEP-LIFTED without 'YYYY-MM-DD by <lifter> (set by <setter>)'"
        try:
            when = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            return "KEEP-LIFTED date %s is not a real date" % m.group(1)
        if today and when > today:
            return "KEEP-LIFTED date %s is in the future" % m.group(1)
        lifter, setter = m.group(2).rstrip("."), m.group(3) and m.group(3).rstrip(".")
        if setter is None and lifter.lower() != LODEWIJK.lower():
            return "KEEP mark lifted by %s, setter not recorded: only %s lifts it" % (lifter, LODEWIJK)
        if setter is not None and lifter.lower() != setter.lower():
            return "KEEP mark not lifted by the one who set it (by %s, set by %s)" % (lifter, setter)
    return None


def keep_lease(path):
    """A KEEP entry in the target, below it or in any folder above it. Fail-closed."""
    if os.path.isdir(path) and not os.path.islink(path):
        errs = []
        for root, dirs, files in os.walk(path, onerror=errs.append):
            if KEEP_LEASE in files or KEEP_LEASE in dirs:
                return os.path.join(root, KEEP_LEASE)
        if errs:
            return "cannot read under %s" % path
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while True:
        if os.path.lexists(os.path.join(d, KEEP_LEASE)):
            return os.path.join(d, KEEP_LEASE)
        if d == os.path.dirname(d):
            return None
        d = os.path.dirname(d)


def read_card(cfg, project):
    """The project data card (section 4), or None. 'key: value' lines; may_live is a comma
    list of locations. A card counts only when confirmed_by and confirmed_on are filled (D24)."""
    if not project or not re.match(r"^[A-Za-z0-9._-]+$", project):
        return None
    p = os.path.join(cfg.cards, project + ".card")
    if not os.path.exists(p):
        return None
    card = {}
    with open(p, encoding="utf-8") as f:
        for line in f:
            if ":" in line and not line.lstrip().startswith("#"):
                k, v = line.split(":", 1)
                card[k.strip().lower()] = v.strip()
    card["confirmed"] = bool(card.get("confirmed_by")) and bool(card.get("confirmed_on"))
    card["may_live"] = {x.strip() for x in card.get("may_live", "").split(",") if x.strip()}
    return card


def personal(cfg, rows, project=None):
    """Why this is personal data, or None: a pii row, or a confirmed card that says personal.
    No card or an unconfirmed one: the present rules, i.e. the row class (D24)."""
    for r in rows:
        if r["class"] == "pii":
            return "register class pii (%s)" % r["dataset_id"]
    for proj in {r["project"] for r in rows} | ({project} if project else set()):
        card = read_card(cfg, proj)
        if card and card["confirmed"] and card.get("sensitivity", "personal") == "personal":
            return "data card of %s says personal" % proj
    return None


def rows_at_or_above(rows, path, location):
    """Live rows of this location whose path is the path, a parent of it, or under it."""
    at, above, below = [], [], []
    for r in live(rows):
        if r["location"] != location or not os.path.isabs(r["path"]):
            continue
        rp = os.path.normpath(r["path"])
        if rp == path:
            at.append(r)
        elif strictly_under(path, rp):
            above.append(r)
        elif strictly_under(rp, path):
            below.append(r)
    return at, above, below


# ---------------------------------------------------------------- receipts

def write_receipt(cfg, receipt, inbox=None):
    receipt = dict(receipt, time=stamp(cfg), epoch=cfg.now(), session=cfg.session,
                   tool_sha256=self_digest(), host=platform.node().split(".")[0])
    raw = json.dumps(receipt, sort_keys=True, indent=1).encode()
    name = "%s-%s-%s.json" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(cfg.now())),
                              receipt["kind"], sha256_bytes(raw)[:8])
    write_atomic(os.path.join(inbox or cfg.inbox, name), raw)
    return name


# ---------------------------------------------------------------- verify (M4, M1b)

def verify(cfg, path):
    """Hash PATH now, write a receipt, flag an irreplaceable registered copy (M1b)."""
    path = check_real(path)
    if is_denied(path, cfg):
        raise Refused("%s is in a denied folder" % path)
    loc = location_of(path, cfg)
    if IN_PROGRESS in path.split(os.sep):
        raise Refused("%s is in an in-progress folder: close the job first" % path)
    writers = cfg.writers(path)
    if writers:
        raise Refused("open for writing: %s" % "; ".join(writers[:5]))
    rows = read_tsv(cfg.register)
    at, _, _ = rows_at_or_above(rows, path, loc)
    ds_ids = sorted({r["dataset_id"] for r in at})
    ds_rows = [r for r in live(rows) if r["dataset_id"] in ds_ids]
    entries, total = manifest_of(path)
    sha = manifest_sha(entries)
    pii = personal(cfg, at)
    if not pii:
        store_manifest(cfg, entries)       # personal data: the receipt carries only the hash
    previous = sorted({manifest_hash(r) for r in at if manifest_hash(r)})
    changed = bool(previous) and sha not in previous
    flagged = False
    if at and tier(ds_rows) in ("nr", "unknown") and not changed:
        set_flags(path, stat.UF_IMMUTABLE, True)
        flagged = True
    vol_uuid = cfg.drive_uuid if loc == "drive" else ""
    receipt = {"kind": "verify", "path": path, "location": loc, "volume_uuid": vol_uuid,
               "bytes": total, "files": len(entries), "manifest_sha256": sha,
               "command": "custody.py verify %s" % shlex.quote(path), "exit_code": 0,
               "dataset_ids": ds_ids, "previous_manifest": previous, "changed": changed,
               "flagged": flagged, "personal": bool(pii)}
    name = write_receipt(cfg, receipt)
    log(cfg, "verify", path=path, manifest=sha, bytes=total, files=len(entries),
        flagged=flagged, changed=changed, receipt=name)
    return receipt


# ---------------------------------------------------------------- ingest (M4)

def ingest(cfg):
    """Apply receipts to cfg.ingest_target: back-up, column-count assert, write, log."""
    target = cfg.ingest_target
    if not os.path.exists(target):
        raise Refused("register copy %s does not exist; ingest writes nothing" % target)
    with Lock(cfg, "background.lock", wait=False):
        with open(target, "rb") as f:
            raw = f.read()
        rows = parse_tsv(raw, COLUMNS, target)     # aborts before anything is written
        backup = os.path.join(os.path.dirname(target), "backups", "%s.%s" % (
            os.path.basename(target), time.strftime("%Y%m%d-%H%M%S", time.localtime(cfg.now()))))
        write_atomic(backup, raw)
        applied, refused, waiting, moves = [], [], [], []
        for box in cfg.inboxes():
            if not os.path.isdir(box):
                continue
            for name in sorted(os.listdir(box)):
                if not name.endswith(".json"):
                    continue
                p = os.path.join(box, name)
                try:
                    with open(p) as f:
                        rc = json.load(f)
                    outcome, why = apply_receipt(cfg, rows, rc)
                except (ValueError, KeyError, TypeError, Refused) as e:
                    outcome, why = "refused", "unreadable receipt: %s" % e
                (applied if outcome == "applied" else
                 waiting if outcome == "waiting" else refused).append((p, why))
                if outcome != "waiting":
                    moves.append((p, outcome, why))
        new = dump_tsv(rows)
        parse_tsv(new, COLUMNS, target + " (new)")   # assert again on what would be written
        if len(new.split(b"\n")) < len(raw.split(b"\n")):
            raise Refused("ingest would shorten the register; nothing written")
        write_atomic(target, new)
        for p, outcome, why in moves:
            dest = os.path.join(cfg.receipts, "done" if outcome == "applied" else "refused")
            os.makedirs(dest, exist_ok=True)
            os.replace(p, os.path.join(dest, os.path.basename(p)))
            if outcome != "applied":
                write_atomic(os.path.join(dest, os.path.basename(p) + ".why"), why.encode())
        log(cfg, "ingest", target=target, backup=backup, applied=len(applied),
            refused=len(refused), waiting=len(waiting))
        return applied, refused, waiting


def apply_receipt(cfg, rows, rc):
    """('applied'|'refused'|'waiting', why). Changes rows in place only when applied."""
    kind = rc["kind"]
    if float(rc.get("epoch", 0)) > cfg.now() + FUTURE_SLACK:
        return "refused", "receipt time lies in the future (V1-B2)"
    if kind == "verify":
        remote = rc.get("location") not in LOCAL
        if not byte_check_command(rc.get("command", ""), remote=remote):
            return "refused", ("command is not a byte check (P017): %r" % rc.get("command")) + (
                "; a remote receipt counts only from custody.py verify (V1-B2)" if remote else "")
        sha = rc.get("manifest_sha256", "")
        if not re.match(r"^[0-9a-f]{64}$", sha):
            return "refused", "no sha256 manifest hash"
        loc, path = rc["location"], os.path.normpath(rc["path"])
        if loc in LOCAL:
            if loc == "drive":
                try:
                    check_volume(cfg.drive, cfg.drive_uuid, cfg)
                except Refused as e:
                    return "waiting", str(e)
            if not os.path.lexists(path):
                return "refused", "path is not there now: %s" % path
            try:
                now_bytes = bytes_now(path)
            except Refused as e:
                return "refused", str(e)
            if now_bytes != int(rc["bytes"]):
                return "refused", "bytes differ from the path now (%d in receipt, %d now)" % (
                    int(rc["bytes"]), now_bytes)
        match = [r for r in live(rows) if r["location"] == loc
                 and os.path.normpath(r["path"]) == path]
        if not match:
            return "waiting", "no register row at %s:%s; the director names owner and tier" % (loc, path)
        ids = set(rc.get("dataset_ids") or [])
        if ids and ids != {r["dataset_id"] for r in match}:
            return "refused", "receipt names other datasets than the register row"
        ds_rows = [r for r in live(rows) if r["dataset_id"] in {m["dataset_id"] for m in match}]
        if rc.get("changed") and tier(ds_rows) in ("nr", "unknown"):
            return "refused", "irreplaceable copy changed since its row; the director decides"
        for r in match:
            r["bytes"] = str(rc["bytes"])
            r["sha256_manifest"] = sha
            r["verified_at"] = time.strftime("%Y-%m-%d", time.localtime(float(rc.get("epoch") or 0))) \
                if rc.get("epoch") else rc["time"][:10]
            r["verified_how"] = "custody.py verify: sha256 manifest, %s files (%s)" % (
                rc["files"], rc.get("session") or "no session")
            r["updated_at"] = rc["time"][:16]
            r["updated_by"] = "custody.py ingest"
        return "applied", ""
    if kind == "removed":
        match = [r for r in live(rows) if r["location"] == rc["location"]
                 and os.path.normpath(r["path"]) == os.path.normpath(rc["path"])]
        if not match:
            return "refused", "no live row for the removed path"
        for r in match:
            r["status"] = "removed"
            r["note"] = (r["note"] + " | " if r["note"] else "") + \
                "removed by custody.py apply %s" % rc["plan"]
            r["updated_at"] = rc["time"][:16]
            r["updated_by"] = "custody.py ingest"
        return "applied", ""
    if kind == "restored":
        match = [r for r in rows if r["status"] == "removed" and r["location"] == rc["location"]
                 and os.path.normpath(r["path"]) == os.path.normpath(rc["path"])
                 and rc["plan"] in r["note"]]
        if not match:
            return "refused", "no removed row of plan %s at this path" % rc["plan"][:12]
        if os.path.lexists(rc["path"]) and bytes_now(rc["path"]) != int(rc["bytes"]):
            return "refused", "bytes differ from the path now"
        for r in match:
            r["status"] = "present"
            r["sha256_manifest"] = rc["manifest_sha256"]
            r["bytes"] = str(rc["bytes"])
            r["verified_at"] = rc["time"][:10]
            r["verified_how"] = "custody.py restore: sha256 manifest, %s files" % rc["files"]
            r["note"] = r["note"] + " | restored by custody.py restore %s" % rc["plan"]
            r["updated_at"] = rc["time"][:16]
            r["updated_by"] = "custody.py ingest"
        return "applied", ""
    if kind == "tier":
        match = [r for r in live(rows) if r["dataset_id"] == rc["dataset_id"]]
        if not match:
            return "refused", "no live rows for %s" % rc["dataset_id"]
        if {r["class"] for r in match} != {rc["old"]}:
            return "refused", "the register's class changed since the tier command"
        for r in match:
            r["class"] = rc["new"]
            if rc.get("min0") and not MIN0.search(r["note"]):
                r["note"] = (r["note"] + " | " if r["note"] else "") + \
                    "min-copies:0 set by %s %s" % (rc.get("session") or "?", rc["time"][:10])
            r["updated_at"] = rc["time"][:16]
            r["updated_by"] = "custody.py ingest"
        return "applied", ""
    return "refused", "unknown receipt kind %r" % kind


# ---------------------------------------------------------------- copy (M5)

def copy(cfg, src, dest):
    src = check_real(src, "source")
    if is_denied(src, cfg):
        raise Refused("source is in a denied folder (personal data)")
    dest = os.path.normpath(dest)
    if not os.path.isabs(dest):
        raise Refused("destination is not an absolute path")
    if not any(strictly_under(dest, r) for r in cfg.dest_roots):
        raise Refused("destination is not under a fixed destination: %s" % ", ".join(cfg.dest_roots))
    if under(dest, cfg.drive):
        check_volume(cfg.drive, cfg.drive_uuid, cfg)
    if os.path.lexists(dest):
        raise Refused("destination exists; copy never overwrites: %s" % dest)
    parent = os.path.dirname(dest)
    safe_makedirs(parent)
    rows = read_tsv(cfg.register)
    src_loc = location_of(src, cfg)
    at, above, below = rows_at_or_above(rows, src, src_loc)
    why = personal(cfg, at + above + below)
    if why:
        raise Refused("personal data is not copied by this tool: %s" % why)
    writers = cfg.writers(src)
    if writers:
        raise Refused("source open for writing: %s" % "; ".join(writers[:5]))
    files = walk_files(src)
    need = sum(os.lstat(f).st_size for _, f in files)
    floor = cfg.drive_floor if under(dest, cfg.drive) else cfg.mac_floor
    free = cfg.free(parent)
    if free - need < floor:
        raise Refused("copy of %d bytes would leave %d free, under the floor of %d" % (need, free - need, floor))
    tmp = "%s.custody-partial-%d" % (dest, os.getpid())
    if os.path.lexists(tmp):
        raise Refused("a partial copy is in the way: %s" % tmp)
    entries = {}
    try:
        single = os.path.isfile(src)
        if not single:
            os.mkdir(tmp, 0o755)
        for rel, full in files:
            out = tmp if single else os.path.join(tmp, rel)
            if not single:
                os.makedirs(os.path.dirname(out), exist_ok=True)
            h = hashlib.sha256()
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with open(full, "rb") as fi, os.fdopen(fd, "wb") as fo:
                for block in iter(lambda: fi.read(1 << 20), b""):
                    h.update(block)
                    fo.write(block)
            entries[rel] = h.hexdigest()
            os.chmod(out, stat.S_IMODE(os.lstat(full).st_mode) & 0o755)   # mode only, no flags
        back, _ = manifest_of(tmp)
        if single:
            back = {os.path.basename(src): back[os.path.basename(tmp)]}
        if back != entries:
            raise Refused("read-back hash differs from the hash taken while copying")
        if os.path.lexists(dest):
            raise Refused("destination appeared during the copy; copy never overwrites")
        os.rename(tmp, dest)
    except BaseException:
        if os.path.lexists(tmp):
            shutil.rmtree(tmp) if os.path.isdir(tmp) else os.unlink(tmp)
        raise
    sha = manifest_sha(entries)
    store_manifest(cfg, entries)
    RUN_COPIES.add(dest)
    append_line(os.path.join(cfg.state, "copies.jsonl"),
                {"path": dest, "source": src, "manifest": sha, "epoch": cfg.now(), "time": stamp(cfg)})
    dloc = location_of(dest, cfg)
    write_receipt(cfg, {"kind": "verify", "path": dest, "location": dloc,
                        "volume_uuid": cfg.drive_uuid if dloc == "drive" else "",
                        "bytes": need, "files": len(entries), "manifest_sha256": sha,
                        "command": "custody.py copy %s %s" % (shlex.quote(src), shlex.quote(dest)),
                        "method": "sha256 while copying and read back",
                        "exit_code": 0, "dataset_ids": sorted({r["dataset_id"] for r in at}),
                        "previous_manifest": [], "changed": False, "flagged": False,
                        "personal": False, "copied_from": src})
    log(cfg, "copy", source=src, dest=dest, manifest=sha, bytes=need)
    return sha


def young_copy(cfg, path):
    """A copy made in this run or less than 24 h ago does not count (D27, step 5)."""
    path = os.path.normpath(path)
    if path in RUN_COPIES:
        return "made in this run"
    try:
        born = getattr(os.lstat(path), "st_birthtime", None)
    except OSError:
        born = None
    if born is not None and cfg.now() - born < FRESH_SECONDS:
        return "created %s, less than 24 h ago" % time.strftime("%Y-%m-%d %H:%M", time.localtime(born))
    p = os.path.join(cfg.state, "copies.jsonl")
    if os.path.exists(p):
        with open(p) as f:
            for line in f:
                try:
                    c = json.loads(line)
                except ValueError:
                    continue
                if os.path.normpath(c.get("path", "")) == path and cfg.now() - c["epoch"] < FRESH_SECONDS:
                    return "copied %s, less than 24 h ago" % c["time"]
    return None


# ---------------------------------------------------------------- the gate (M3)

def remote_rechecked(cfg, r):
    """F3 (Lodewijk, 2026-12-07: option 3). A remote copy may stand in for the last local copy
    only when 'hague_pull.py recheck' read its hash list over ssh less than 24 h ago and the
    list hashed to the row's manifest: the bytes were checked, not a receipt's claim about them.
    Returns the recheck's time, or None."""
    want = manifest_hash(r)
    p = os.path.join(cfg.state, "rechecks.jsonl")
    if not want or not os.path.exists(p):
        return None
    found = None
    with open(p) as f:
        for line in f:
            try:
                c = json.loads(line)
                epoch = float(c["epoch"])
            except (ValueError, KeyError, TypeError):
                continue
            if (c.get("location") == r["location"]
                    and os.path.normpath(c.get("path", "")) == os.path.normpath(r["path"])
                    and c.get("manifest") == want
                    and stored_manifest_matches(cfg, want)
                    and -FUTURE_SLACK <= cfg.now() - epoch < RECHECK_SECONDS):
                found = c.get("time") or str(epoch)
    return found


def stored_manifest_matches(cfg, want):
    """The recheck stored the full hash list; it must still hash to the row's manifest."""
    entries = load_manifest(cfg, want)
    return entries is not None and manifest_sha(entries) == want


def remaining_copies(cfg, ds_rows, exclude, retiring_paths, notes):
    """Counting copies of a dataset that are not targets: re-hashed now (Mac, drive), receipt
    under 7 days (remote). Returns (counting rows, blocks)."""
    blocks, good, seen = [], [], set()
    for r in live(ds_rows):
        key = (r["location"], os.path.normpath(r["path"]))
        if key in exclude:
            continue
        if key in retiring_paths:
            notes.append("%s:%s is in another plan (retiring); not counted" % key)
            continue
        if not counts(r):
            notes.append("%s:%s is not byte-verified; not counted" % key)
            continue
        if r["location"] in LOCAL:
            if r["location"] == "drive":
                try:
                    check_volume(cfg.drive, cfg.drive_uuid, cfg)
                except Refused as e:
                    blocks.append("remaining copy %s cannot be checked: %s" % (r["path"], e))
                    continue
            want = manifest_hash(r)
            if not want:
                notes.append("%s:%s has no sha256 manifest hash on its row; not counted" % key)
                continue
            if not os.path.lexists(r["path"]):
                blocks.append("remaining copy %s:%s is not there" % key)
                continue
            try:
                entries, _ = manifest_of(check_real(r["path"]))
            except Refused as e:
                blocks.append("remaining copy %s: %s" % (r["path"], e))
                continue
            if manifest_sha(entries) != want:
                blocks.append("remaining copy %s:%s changed since its last check" % key)
                continue
            young = young_copy(cfg, r["path"])
            if young:
                notes.append("%s:%s %s; not counted" % (key[0], key[1], young))
                continue
        else:
            try:
                age = (date.fromtimestamp(cfg.now()) -
                       datetime.strptime(r["verified_at"][:10], "%Y-%m-%d").date()).days
            except ValueError:
                age = 9999
            if age >= REMOTE_FRESH_DAYS:
                blocks.append("remote copy %s:%s: receipt is %d days old; the custodian runs "
                              "'custody.py verify %s' on %s first" % (key + (age, r["path"], r["location"])))
                continue
        if place(r) in seen:
            continue
        seen.add(place(r))
        good.append(r)
    return good, blocks


def plan_retire(cfg, target, keeper=None, lift=(), sudo=False, retiring=None, rows=None):
    """The gate for one target. Returns the plan dict; plan['blocks'] empty means OK."""
    rows = load_register(cfg) if rows is None else rows
    retiring = retiring or {}
    retiring_paths = {(t["location"], t["path"]) for p in retiring.values() for t in p["targets"]}
    remote = re.match(r"^(hague|hf-private|hf-public|toolforge|other):(/.*)$", target)
    blocks, notes = [], []
    if remote:
        loc, path = remote.group(1), os.path.normpath(remote.group(2))
    else:
        path = check_real(target, "target")
        loc = location_of(path, cfg)
    if not remote and is_denied(path, cfg):
        raise Refused("target is in a denied folder")
    at, above, below = rows_at_or_above(rows, path, loc)
    for r in above:
        blocks.append("a register row at a parent path covers the target: %s (%s)" % (r["path"], r["dataset_id"]))
    plan = {"kind": "retire", "target": path, "location": loc, "keeper": keeper,
            "targets": [], "remaining": [], "notes": notes, "blocks": blocks,
            "lift": sorted(lift), "sudo": sudo}
    if (loc, path) in retiring_paths:
        blocks.append("the target is already in another plan")
    if at or below:
        cls = "registered"
        if not at:
            raise Refused("no register row at exactly %s; rows lie under it: retire them one by one" % path)
        if keeper:
            raise Refused("a registered target takes no keeper")
    elif remote:
        raise Refused("a remote target needs a register row at exactly this path")
    elif cfg_scratch_root(cfg, path):
        cls = "temporary"
    elif keeper:
        cls = "duplicate"
    else:
        raise Refused("unregistered path with no keeper and no lease: fits no class (M3)")
    plan["class"] = cls
    if cls == "registered":
        gate_registered(cfg, rows, plan, path, loc, at + below, lift, sudo, retiring_paths)
    elif cls == "duplicate":
        gate_duplicate(cfg, rows, plan, path, loc, keeper, retiring_paths)
    else:
        gate_temporary(cfg, rows, plan, path)
    if not remote and cls != "registered":
        lease = keep_lease(path)
        if lease:
            blocks.append("KEEP lease: %s" % lease)
    plan["facts"] = facts_digest(plan)
    return plan


def gate_registered(cfg, rows, plan, path, loc, targets, lift, sudo, retiring_paths):
    blocks, notes = plan["blocks"], plan["notes"]
    ds_ids = sorted({r["dataset_id"] for r in targets})
    pii = personal(cfg, [r for r in live(rows) if r["dataset_id"] in ds_ids])
    if pii:
        raise Refused("personal data is not retired by this tool (D43: Lodewijk's sudo run, "
                      "root-only trash, not built): %s" % pii)
    if sudo and loc == "drive":
        for r in targets:
            ok, _ = seal_proven(r["path"], cfg)
            if ok or r["keep_register"] == "sealed":
                raise Refused("under sudo a sealed path is refused: %s" % r["path"])
    today = date.fromtimestamp(cfg.now())
    for r in targets:
        why = keep_marks(r, today)
        if why:
            blocks.append("%s: %s" % (r["dataset_id"], why))
    if loc in LOCAL:
        lease = keep_lease(path)
        if lease:
            blocks.append("KEEP lease: %s" % lease)
    for r in targets:
        t = {"location": loc, "path": os.path.normpath(r["path"]), "dataset_id": r["dataset_id"]}
        want = manifest_hash(r)
        if loc in LOCAL:
            try:
                entries, total = manifest_of(check_real(r["path"]))
            except Refused as e:
                blocks.append(str(e))
                continue
            t.update(manifest=manifest_sha(entries), bytes=total, files=len(entries))
            if not want:
                blocks.append("%s has no sha256 manifest hash on its row: run custody.py verify" % r["path"])
            elif t["manifest"] != want:
                old = load_manifest(cfg, want)
                detail = diff_manifest(old, entries) if old is not None else [
                    "the row's manifest %s is not stored; cannot list the difference" % want[:12]]
                blocks.append("%s differs from its registered manifest: %s" % (r["path"], "; ".join(detail[:20])))
        else:
            t.update(manifest=want or "", bytes=int(r["bytes"] or 0), files=None)
            if not want:
                blocks.append("%s has no sha256 manifest hash on its row" % r["path"])
        plan["targets"].append(t)
    exclude = {(t["location"], t["path"]) for t in plan["targets"]}
    for ds in ds_ids:
        ds_rows = [r for r in rows if r["dataset_id"] == ds]
        good, more = remaining_copies(cfg, ds_rows, exclude, retiring_paths, notes)
        blocks.extend(more)
        plan["remaining"] += [{"dataset_id": ds, "location": r["location"], "path": r["path"],
                               "manifest": manifest_hash(r) or ""} for r in good]
        t = tier(live(ds_rows))
        if t in ("nr", "unknown"):
            sealed = [r for r in good if r["location"] == "drive" and seal_proven(r["path"], cfg)[0]]
            if not sealed:
                blocks.append("%s is irreplaceable and no sealed copy remains (unsealed original "
                              "or its only sealed copy): refused in every case" % ds)
        minimum = minimum_for(ds_rows)
        rechecked = [(r, remote_rechecked(cfg, r)) for r in good if r["location"] not in LOCAL]
        rechecked = [(r, when) for r, when in rechecked if when]
        if loc in LOCAL and good and not [r for r in good if r["location"] in LOCAL] and rechecked:
            for r, when in rechecked:
                notes.append("%s:%s re-hashed over ssh by hague_pull.py recheck at %s (F3)"
                             % (r["location"], r["path"], when))
        elif loc in LOCAL and good and not [r for r in good if r["location"] in LOCAL]:
            msg = ("%s: every remaining copy is remote and counts on a receipt alone; a remote "
                   "receipt never makes the last local copy retirable (V1-B2); run "
                   "'hague_pull.py recheck %s PATH' first (F3)" % (ds, ds))
            if "minimum" in lift:
                notes.append("LIFTED by sudo: " + msg)
            else:
                blocks.append(msg + "; only Lodewijk's sudo run lifts it")
        if len(good) < minimum:
            msg = "%s: %d counting cop%s after, minimum %d (%s)" % (
                ds, len(good), "y" if len(good) == 1 else "ies", minimum,
                "last copy" if not good else "below minimum")
            if "minimum" in lift:
                notes.append("LIFTED by sudo: " + msg)
            else:
                blocks.append(msg + "; only Lodewijk's sudo run lifts it")
        for r in ds_rows:
            if re.search(r"delete-exception:", r["note"], re.I):
                notes.append("%s carries a delete-exception note; it lifts nothing" % ds)
                break


def gate_duplicate(cfg, rows, plan, path, loc, keeper, retiring_paths):
    blocks = plan["blocks"]
    keeper = os.path.normpath(keeper)
    if not os.path.isabs(keeper) or not os.path.lexists(keeper):
        raise Refused("keeper not found: %s" % keeper)
    if os.path.realpath(keeper) != keeper:
        raise Refused("the keeper is or passes through a symlink (real path %s)" % os.path.realpath(keeper))
    if under(keeper, path):
        raise Refused("the keeper lies inside the target")
    if under(path, keeper):
        raise Refused("the target lies inside the keeper")
    if cfg_scratch_root(cfg, keeper):
        raise Refused("the keeper is temporary (in a scratch root)")
    if in_worktree(keeper):
        raise Refused("the keeper is in a worktree")
    kloc = location_of(keeper, cfg)
    if (kloc, keeper) in retiring_paths:
        raise Refused("the keeper is itself a target of another plan")
    at, above, below = rows_at_or_above(rows, path, loc)
    if at or above or below:
        raise Refused("the target is registered; class duplicate needs no row at or under it")
    t_entries, total = manifest_of(path)
    k_entries, _ = manifest_of(keeper)        # refuses a symlink inside the keeper
    if os.path.isfile(path) and os.path.isfile(keeper):
        k_entries = {os.path.basename(path): k_entries[os.path.basename(keeper)]}
    for rel in sorted(t_entries):
        if rel not in k_entries:
            blocks.append("file only in the target: %s" % rel)
        elif k_entries[rel] != t_entries[rel]:
            blocks.append("same name, different bytes at the keeper: %s" % rel)
    young = young_copy(cfg, keeper)
    if young:
        blocks.append("the keeper %s %s; it does not count yet" % (keeper, young))
    plan["targets"].append({"location": loc, "path": path, "dataset_id": "",
                            "manifest": manifest_sha(t_entries), "bytes": total,
                            "files": len(t_entries)})
    plan["remaining"].append({"dataset_id": "", "location": kloc, "path": keeper,
                              "manifest": manifest_sha(k_entries)})


def cfg_scratch_root(cfg, path):
    """The scratch root (S1b, S3, S6) the path lies strictly inside, or None. Inside a scratch
    root nothing is ever registered or kept; outside it nothing is temporary."""
    roots = [cfg.mac_scratch]
    if cfg.scratch_volume:
        roots.append(cfg.scratch_volume)
    m = re.match(r"^(.*/\.claude/worktrees/[^/]+/\.claude/scratch)(/|$)", os.path.normpath(path))
    if m:
        roots.append(m.group(1))
    for r in roots:
        if strictly_under(path, r):
            return r
    return None


def read_lease(folder):
    p = os.path.join(folder, LEASE_FILE)
    if not os.path.isfile(p) or os.path.islink(p):
        return None
    try:
        with open(p) as f:
            lease = json.load(f)
        return {"owner": str(lease["owner"]), "created": float(lease["created"]),
                "expires": float(lease["expires"])}
    except (ValueError, KeyError, TypeError):
        return None


def check_scratch_root(cfg, root):
    if not os.path.isfile(os.path.join(root, ROOT_MARKER)):
        raise Refused("scratch root %s has no root marker %s" % (root, ROOT_MARKER))
    if cfg.scratch_volume and under(root, cfg.scratch_volume):
        check_volume(cfg.scratch_volume, cfg.scratch_uuid, cfg)


def gate_temporary(cfg, rows, plan, path):
    blocks = plan["blocks"]
    root = cfg_scratch_root(cfg, path)
    check_scratch_root(cfg, root)
    job = os.path.join(root, os.path.relpath(path, root).split(os.sep)[0])
    if job != path:
        raise Refused("retire the whole job folder %s, not a part of it" % job)
    for r in live(rows):
        if os.path.isabs(r["path"]) and under(r["path"], path):
            raise Refused("a register row lies under a scratch path: %s" % r["path"])
    lease = read_lease(path)
    if not lease:
        raise Refused("no readable lease file %s in %s" % (LEASE_FILE, path))
    now = cfg.now()
    if now < lease["expires"] and (not cfg.session or lease["owner"] != cfg.session):
        blocks.append("lease of %s runs until %s; only it may remove the folder before then"
                      % (lease["owner"], time.strftime("%Y-%m-%d %H:%M", time.localtime(lease["expires"]))))
    created = lease["created"] - SLACK
    olds = []
    for d, dirs, files in os.walk(path, followlinks=False):
        for n in [""] + dirs + files:
            q = os.path.join(d, n) if n else d
            if n == LEASE_FILE and d == path:
                continue
            st = os.lstat(q)
            born = min(getattr(st, "st_birthtime", st.st_mtime), st.st_mtime)
            if born < created:
                olds.append(q)
    if olds:
        blocks.append("lease file added to an existing folder (%s is older than the lease); "
                      "not temporary, the director decides" % olds[0])
    entries, total = manifest_of(path)
    plan["targets"].append({"location": "mac", "path": path, "dataset_id": "",
                            "manifest": manifest_sha(entries), "bytes": total, "files": len(entries)})


def facts_digest(plan):
    facts = {k: plan[k] for k in ("kind", "class", "target", "location", "keeper", "targets",
                                  "remaining", "blocks", "lift")}
    return sha256_bytes(json.dumps(facts, sort_keys=True).encode())


def save_plan(cfg, plan):
    plan = dict(plan, created=cfg.now(), created_at=stamp(cfg), session=cfg.session,
                tool_sha256=self_digest())
    raw = json.dumps(plan, sort_keys=True, indent=1).encode()
    digest = sha256_bytes(raw)
    write_atomic(os.path.join(cfg.state, "plans", digest + ".json"), raw)
    return digest, plan


def load_plan(cfg, digest):
    if not re.match(r"^[0-9a-f]{8,64}$", digest or ""):
        raise Refused("a plan digest is 8 to 64 hex characters")
    d = os.path.join(cfg.state, "plans")
    hits = [n for n in (os.listdir(d) if os.path.isdir(d) else []) if n.startswith(digest)]
    if len(hits) != 1:
        raise Refused("%s plan matches digest %s" % ("no" if not hits else "more than one", digest))
    with open(os.path.join(d, hits[0]), "rb") as f:
        raw = f.read()
    full = hits[0][:-5]
    if sha256_bytes(raw) != full:
        raise Refused("plan file %s does not match its digest" % hits[0])
    return full, json.loads(raw)


def retire(cfg, target, keeper=None):
    """Make a plan under the global lock; record its rows as retiring when it is OK."""
    with Lock(cfg) as lk:
        retiring = drop_expired(cfg, lk.retiring())
        plan = plan_retire(cfg, target, keeper, retiring=retiring)
        digest, plan = save_plan(cfg, plan)
        if not plan["blocks"]:   # a blocked plan holds nothing; its sudo run re-checks under the lock
            retiring[digest] = {"targets": plan["targets"], "created": plan["created"]}
        lk.set_retiring(retiring)
    log(cfg, "plan", digest=digest, target=plan["target"], cls=plan["class"],
        blocks=plan["blocks"], remaining=len(plan["remaining"]))
    return digest, plan


def plan_liftable(plan):
    """A plan whose only blocks are the minimum: it waits for Lodewijk's sudo run and holds its
    rows as retiring meanwhile (they never count for another plan)."""
    return plan["blocks"] and all("only Lodewijk's sudo run lifts it" in b for b in plan["blocks"])


def drop_expired(cfg, retiring):
    return {d: p for d, p in retiring.items() if cfg.now() - p["created"] < PLAN_DAYS * DAY}


def cancel(cfg, digest):
    full, _ = load_plan(cfg, digest)
    with Lock(cfg) as lk:
        r = lk.retiring()
        r.pop(full, None)
        lk.set_retiring(r)
    os.unlink(os.path.join(cfg.state, "plans", full + ".json"))
    log(cfg, "cancel", digest=full)


def apply(cfg, digest, sudo=False):
    """Carry out a plan: re-run the gate, refuse if any fact changed, then trash and remove."""
    if not cfg.apply_enabled:
        raise Refused("apply is switched off (Annex C, swap switch 1): retire is dry-run only")
    full, plan = load_plan(cfg, digest)
    if cfg.now() - plan["created"] >= PLAN_DAYS * DAY:
        raise Refused("plan %s is older than 7 days: make a new one" % full[:12])
    lift = ("minimum",) if sudo else ()
    with Lock(cfg) as lk:
        retiring = drop_expired(cfg, lk.retiring())
        others = {d: p for d, p in retiring.items() if d != full}
        target = plan["target"] if plan["location"] in LOCAL else "%s:%s" % (plan["location"], plan["target"])
        now_plan = plan_retire(cfg, target, plan["keeper"], lift=lift, sudo=sudo, retiring=others)
        if now_plan["blocks"]:
            raise Refused("the gate blocks now: %s" % "; ".join(now_plan["blocks"]))
        old_facts = dict(plan, blocks=[b for b in plan["blocks"]], lift=sorted(lift))
        old_facts["blocks"] = [] if sudo and plan_liftable(plan) else plan["blocks"]
        if facts_digest(now_plan) != facts_digest(old_facts):
            raise Refused("a fact listed in plan %s changed; make a new plan" % full[:12])
        if plan["location"] not in LOCAL:
            raise Refused("a remote target is removed by its custodian with this plan digest (M3)")
        if sudo and plan["class"] != "registered":
            raise Refused("a sudo run is for a registered target below its minimum only")
        if sudo:
            show = "%s  %s  %d bytes; remaining: %s" % (
                ", ".join(sorted({t["dataset_id"] for t in plan["targets"]})) or "-",
                plan["target"], sum(t["bytes"] for t in plan["targets"]),
                ", ".join("%s:%s" % (r["location"], r["path"]) for r in plan["remaining"]) or "none")
            typed = cfg.tty("%s\nType the dataset id to remove it: " % show)
            if typed not in {t["dataset_id"] for t in plan["targets"]}:
                raise Refused("dataset id not typed; nothing removed")
        entry = remove_target(cfg, full, plan, now_plan, sudo)
        retiring.pop(full, None)
        lk.set_retiring(retiring)
    for t in plan["targets"]:
        if t["dataset_id"]:
            write_receipt(cfg, {"kind": "removed", "location": t["location"], "path": t["path"],
                                "dataset_id": t["dataset_id"], "plan": full, "trash": entry})
    log(cfg, "apply", digest=full, target=plan["target"], trash=entry, sudo=sudo)
    return entry


def remove_target(cfg, digest, plan, now_plan, sudo):
    path = plan["target"]
    if plan["class"] == "temporary":
        clear_and_remove(path)
        return None
    check_volume(cfg.drive, cfg.drive_uuid, cfg)        # Mac target: drive not attached, no retire
    total = sum(t["bytes"] for t in plan["targets"])
    if plan["location"] == "mac" and cfg.free(cfg.drive) - total < cfg.drive_floor:
        raise Refused("the trash copy would cross the drive's floor of %d bytes" % cfg.drive_floor)
    day = time.strftime("%Y-%m-%d", time.localtime(cfg.now()))
    entry = os.path.join(cfg.trash, day, "%s-%s" % (digest[:12], os.path.basename(path)))
    if os.path.lexists(entry):
        raise Refused("trash entry exists: %s" % entry)
    os.makedirs(entry)
    payload = os.path.join(entry, "payload")
    want, _ = manifest_of(path)
    if plan["location"] == "mac":
        copy_tree_hashing(path, payload)
        got, _ = manifest_of(payload)
        if os.path.isfile(path):
            got = {os.path.basename(path): got[os.path.basename(payload)]}
        if got != want:
            shutil.rmtree(entry)
            raise Refused("trash copy is not hash-equal to the target; the target stays")
        meta = entry_meta(cfg, plan, digest, want, sudo)
        write_atomic(os.path.join(entry, "entry.json"), json.dumps(meta, indent=1, sort_keys=True).encode())
        clear_and_remove(path)
    else:
        meta = entry_meta(cfg, plan, digest, want, sudo)
        write_atomic(os.path.join(entry, "entry.json"), json.dumps(meta, indent=1, sort_keys=True).encode())
        try:
            rename_flagged(path, payload)
        except OSError as e:
            shutil.rmtree(entry)
            raise Refused("the drive copy could not be moved to the trash (%s); it stays where it "
                          "was, with its flags (V1-B5)" % e)
    return entry


def rename_flagged(src, dst):
    """Rename a folder whose top may carry uchg: lift the flag on the top only, rename, put it
    back. On failure the top gets its flag back and the error is raised (V1-B5)."""
    flags = os.lstat(src).st_flags
    if flags & stat.UF_IMMUTABLE:
        os.chflags(src, flags & ~stat.UF_IMMUTABLE, follow_symlinks=False)
    try:
        os.rename(src, dst)
    except OSError:
        if flags & stat.UF_IMMUTABLE:
            os.chflags(src, flags, follow_symlinks=False)
        raise
    if flags & stat.UF_IMMUTABLE:
        os.chflags(dst, flags, follow_symlinks=False)


def entry_meta(cfg, plan, digest, entries, sudo):
    return {"plan": digest, "applied": cfg.now(), "origin": plan["target"], "location": plan["location"],
            "class": plan["class"], "manifest": manifest_sha(entries), "entries": entries,
            "is_file": len(entries) == 1 and next(iter(entries)) == os.path.basename(plan["target"])
            and os.path.isfile(plan["target"]),
            "bytes": sum(t["bytes"] for t in plan["targets"]), "targets": plan["targets"],
            "remaining": plan["remaining"], "keeper": plan["keeper"], "lifted": bool(sudo)}


def copy_tree_hashing(src, dest):
    if os.path.isfile(src):
        shutil.copyfile(src, dest)
        return
    os.mkdir(dest)
    for rel, full in walk_files(src):
        out = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shutil.copyfile(full, out)


def clear_and_remove(path):
    set_flags(path, stat.UF_IMMUTABLE, False)
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


# ---------------------------------------------------------------- trash, restore, purge

def trash_entries(cfg):
    out = []
    if not os.path.isdir(cfg.trash):
        return out
    for day in sorted(os.listdir(cfg.trash)):
        dd = os.path.join(cfg.trash, day)
        if not os.path.isdir(dd):
            continue
        for n in sorted(os.listdir(dd)):
            e = os.path.join(dd, n)
            try:
                with open(os.path.join(e, "entry.json")) as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                meta = None
            out.append((e, meta))
    return out


def restore(cfg, entry):
    entry = os.path.normpath(entry)
    if not strictly_under(entry, cfg.trash):
        raise Refused("not a trash entry: %s" % entry)
    check_volume(cfg.drive, cfg.drive_uuid, cfg)
    with open(os.path.join(entry, "entry.json")) as f:
        meta = json.load(f)
    origin, payload = meta["origin"], os.path.join(entry, "payload")
    if os.path.lexists(origin):
        raise Refused("the origin exists again; restore never overwrites: %s" % origin)
    held, _ = manifest_of(payload)
    if meta["is_file"]:
        held = {os.path.basename(origin): held[os.path.basename(payload)]}
    if held != meta["entries"]:
        raise Refused("the trash entry's bytes differ from the plan's hashes: %s"
                      % "; ".join(diff_manifest(meta["entries"], held)[:5]))
    with Lock(cfg):
        if meta["location"] == "mac":
            safe_makedirs(os.path.dirname(origin))
            copy_tree_hashing(payload, origin)
        else:
            rename_flagged(payload, origin)
        got, total = manifest_of(origin)
        if meta["is_file"]:
            got = {os.path.basename(origin): got[os.path.basename(origin)]}
        ok = got == meta["entries"]
        flagged = False
        if ok:
            shutil.rmtree(entry)
            ds_ids = sorted({t["dataset_id"] for t in meta["targets"] if t["dataset_id"]})
            rows = read_tsv(cfg.register)
            ds_rows = [r for r in rows if r["dataset_id"] in ds_ids]
            if ds_ids and tier(ds_rows) in ("nr", "unknown"):        # M1b, V1-B4
                set_flags(origin, stat.UF_IMMUTABLE, True)
                flagged = True
            if ds_ids:
                write_receipt(cfg, {"kind": "restored", "location": meta["location"], "path": origin,
                                    "plan": meta["plan"], "manifest_sha256": manifest_sha(got),
                                    "bytes": total, "files": len(got), "dataset_ids": ds_ids,
                                    "command": "custody.py restore %s" % shlex.quote(entry),
                                    "flagged": flagged})
    log(cfg, "restore", entry=entry, origin=origin, ok=ok)
    if not ok:
        raise Refused("restored bytes differ from the plan's hashes; the trash entry stays")
    return origin


def purge(cfg, sudo=False):
    """Remove entries older than 7 days after re-running the gate; stop at the weekly cap."""
    check_volume(cfg.drive, cfg.drive_uuid, cfg)
    report = {"purged": [], "skipped": [], "stopped": None}
    df_before = cfg.free(cfg.drive)
    with Lock(cfg, "background.lock", wait=False), Lock(cfg):
        week = sum(e.get("bytes", 0) for e in read_log(cfg)
                   if e.get("event") == "purge-entry" and cfg.now() - e.get("epoch", 0) < 7 * DAY)
        rows = load_register(cfg)
        for entry, meta in trash_entries(cfg):
            if meta is None:
                report["skipped"].append((entry, "no readable entry.json"))
                continue
            applied = applied_at(cfg, entry)
            if applied is None:
                report["skipped"].append((entry, "no apply of this entry in the custody log"))
                continue
            age = cfg.now() - max(applied, float(meta.get("applied") or 0),
                                  os.lstat(os.path.join(entry, "entry.json")).st_mtime)
            if age < TRASH_DAYS * DAY:       # every time can only delay a purge (V1-B8)
                continue
            why = purge_gate(cfg, rows, meta, sudo)
            if why:
                report["skipped"].append((entry, why))
                log(cfg, "purge-skip", entry=entry, why=why)
                continue
            if week + meta["bytes"] > cfg.purge_cap:
                report["stopped"] = "the weekly purge cap of %d bytes would be crossed; needs " \
                                    "Lodewijk's yes" % cfg.purge_cap
                break
            clear_and_remove(entry)
            week += meta["bytes"]
            report["purged"].append(entry)
            log(cfg, "purge-entry", entry=entry, bytes=meta["bytes"], plan=meta["plan"])
    report["df_before"], report["df_after"] = df_before, cfg.free(cfg.drive)
    log(cfg, "purge", purged=len(report["purged"]), skipped=len(report["skipped"]),
        stopped=report["stopped"], df_before=df_before, df_after=report["df_after"])
    return report


def applied_at(cfg, entry):
    times = [e["epoch"] for e in read_log(cfg) if e.get("event") == "apply" and e.get("trash") == entry]
    return max(times) if times else None


def purge_gate(cfg, rows, meta, sudo):
    """Why this entry may not be purged now, or None."""
    if meta["class"] == "duplicate":
        k = meta["keeper"]
        try:
            entries, _ = manifest_of(check_real(k))
        except Refused as e:
            return "keeper: %s" % e
        if meta["is_file"]:
            entries = {os.path.basename(meta["origin"]): entries[os.path.basename(k)]}
        bad = [rel for rel, h in meta["entries"].items() if entries.get(rel) != h]
        return "keeper no longer holds the same bytes: %s" % ", ".join(bad[:5]) if bad else None
    exclude = {(t["location"], t["path"]) for t in meta["targets"]}
    for ds in {t["dataset_id"] for t in meta["targets"]}:
        ds_rows = [r for r in rows if r["dataset_id"] == ds]
        notes = []
        good, blocks = remaining_copies(cfg, ds_rows, exclude, set(), notes)
        if blocks:
            return "; ".join(blocks)
        t = tier(live(ds_rows) or ds_rows)
        minimum = minimum_for(ds_rows)
        if t in ("nr", "unknown") and not any(
                r["location"] == "drive" and seal_proven(r["path"], cfg)[0] for r in good):
            return "%s: no sealed copy remains" % ds
        if len(good) < minimum and not (sudo and meta["lifted"]):
            return "%s: %d counting copies, minimum %d" % (ds, len(good), minimum)
    return None


# ---------------------------------------------------------------- reaper (M9)

def reaper(cfg, remove=True):
    """List expired scratch leases; remove only what stayed listed for 48 h."""
    report = {"listed": [], "removed": [], "refused": []}
    roots = []
    for root in [cfg.mac_scratch] + ([cfg.scratch_volume] if cfg.scratch_volume else []):
        roots.append(root)
    for parent in cfg.repo_parents:
        for d in sorted_glob_worktrees(parent):
            roots.append(d)
    with Lock(cfg, "background.lock", wait=False):
        state_p = os.path.join(cfg.state, "reaper.json")
        state = {}
        if os.path.exists(state_p):
            with open(state_p) as f:
                state = json.load(f)
        new_state = {}
        rows = load_register(cfg)
        for root in roots:
            if not os.path.isdir(root):
                continue
            try:
                check_scratch_root(cfg, root)
            except Refused as e:
                report["refused"].append((root, str(e)))
                continue
            for n in sorted(os.listdir(root)):
                job = os.path.join(root, n)
                if n == ROOT_MARKER or os.path.islink(job):
                    continue
                lease = read_lease(job) if os.path.isdir(job) else None
                if lease is None or cfg.now() < lease["expires"]:
                    continue
                if any(os.path.isabs(r["path"]) and (under(r["path"], job) or under(job, r["path"]))
                       for r in live(rows)):
                    report["refused"].append((job, "a register row lies at or under it"))
                    continue
                first = state.get(job, cfg.now())
                new_state[job] = first
                if remove and cfg.now() - first >= REAPER_SECONDS:
                    clear_and_remove(job)
                    new_state.pop(job)
                    report["removed"].append(job)
                    log(cfg, "reap", path=job)
                else:
                    report["listed"].append(job)
        write_atomic(state_p, json.dumps(new_state, sort_keys=True).encode())
    return report


def sorted_glob_worktrees(parent):
    out = []
    try:
        repos = sorted(os.listdir(parent))
    except OSError:
        return out
    for r in repos:
        wt = os.path.join(parent, r, ".claude", "worktrees")
        try:
            names = sorted(os.listdir(wt))
        except OSError:
            continue
        out += [os.path.join(wt, n, ".claude", "scratch") for n in names]
    return out


# ---------------------------------------------------------------- tier (M3)

def tier_change(cfg, dataset, new, min0_mark=False, inputs=(), sudo=False):
    rows = load_register(cfg)
    ds_rows = [r for r in live(rows) if r["dataset_id"] == dataset]
    if not ds_rows:
        raise Refused("no live register rows for %s" % dataset)
    if new not in CLASSES:
        raise Refused("unknown class %s" % new)
    olds = {r["class"] for r in ds_rows}
    if len(olds) != 1:
        raise Refused("rows of %s carry different classes %s; the director fixes that first" % (dataset, sorted(olds)))
    old = olds.pop()
    lowering = tier(ds_rows) in ("nr", "unknown") and new not in NEEDS_TWO
    entry = {"dataset_id": dataset, "old": old, "new": new, "min0": bool(min0_mark),
             "inputs": list(inputs), "sudo": sudo}
    try:
        if new == "pii" or old == "pii":
            raise Refused("personal data changes tier only by Lodewijk's decision, not this tool")
        if lowering or min0_mark:
            if not any(tested_recipe(r["rebuild"]) for r in ds_rows):
                raise Refused("no tested recipe recorded for %s (D7, D20)" % dataset)
        if lowering:
            sealed = [r for r in ds_rows if r["location"] == "drive" and seal_proven(r["path"], cfg)[0]]
            if not sealed:
                if not sudo:
                    raise Refused("lowering %s from %s without a sealed copy needs Lodewijk's sudo "
                                  "run (D26)" % (dataset, old))
                entry["lifted"] = "sealed-copy condition"
        if min0_mark:
            if new != "cache":
                raise Refused("the minimum-0 mark is for a cache only (D31)")
            if not inputs:
                raise Refused("name every input of the recipe")
            for i in inputs:
                in_rows = [r for r in live(rows) if r["dataset_id"] == i and counts(r)]
                if not in_rows:
                    raise Refused("recipe input %s is not a kept copy (registered, present, "
                                  "byte-verified)" % i)
    except Refused as e:
        log(cfg, "tier-refused", why=str(e), **entry)
        raise
    write_receipt(cfg, dict(entry, kind="tier"))
    log(cfg, "tier", **entry)
    return entry


# ---------------------------------------------------------------- caller and sudo

def caller(cfg_home=None):
    """(uid, gid, home, sudo). Under sudo the effective user drops to the caller at once, so
    no lock, log or receipt is root-owned (M3)."""
    if os.geteuid() == 0:
        uid = int(os.environ.get("SUDO_UID", "-1"))
        if uid <= 0:
            raise Refused("run with sudo from your own account, not as root directly")
        gid = int(os.environ.get("SUDO_GID", "20"))
        os.setegid(gid)
        os.seteuid(uid)
        return uid, gid, pwd.getpwuid(uid).pw_dir, True
    return os.getuid(), os.getgid(), pwd.getpwuid(os.getuid()).pw_dir, False


# ---------------------------------------------------------------- selftest

def selftest(home, sudo=False, uid=None):
    """Checks the tool can run on test folders only. The root part (privilege drop, apply as
    root, the one-check rule) runs only under sudo; untested until the swap."""
    results = []

    def check(name, fn):
        try:
            fn()
            results.append(("PASS", name, ""))
        except Exception as e:   # noqa: a selftest reports every failure
            results.append(("FAIL", name, "%s: %s" % (type(e).__name__, e)))

    os.makedirs(os.path.join(home, "agent"), exist_ok=True)
    base = tempfile.mkdtemp(prefix=".custody-selftest-", dir=os.path.join(home, "agent"))
    try:
        home = os.path.join(base, "home")
        drive = os.path.join(base, "drive")
        for p in (home, drive, os.path.join(home, "agent", "data", "p"),
                  os.path.join(home, "agent", "notes", "data-locations")):
            os.makedirs(p, exist_ok=True)
        cfg = Cfg(home, drive=drive, require_mount=False, uuid_reader=lambda p: "SELFTEST",
                  drive_uuid="SELFTEST", seal_flag=stat.UF_IMMUTABLE, apply_enabled=True,
                  writers=lambda p: [], free=lambda p: 10 ** 15, tty=lambda prompt: "t/ds",
                  session="selftest")
        data = os.path.join(home, "agent", "data", "p", "ds")
        os.makedirs(data)
        with open(os.path.join(data, "a.txt"), "wb") as f:
            f.write(b"selftest\n")
        entries, total = manifest_of(data)
        sha = manifest_sha(entries)
        store_manifest(cfg, entries)
        row = {c: "" for c in COLUMNS}
        row.update(dataset_id="t/ds", project="t", owner="X", what="w", status="present",
                   verified_at="2026-01-01", verified_how="sha256sum -c OK", bytes=str(total),
                   location="mac", path=data, sha256_manifest=sha, rebuild="tested 2026-01-01",
                   **{"class": "derived"})
        write_atomic(cfg.register, dump_tsv([row]))

        def plan_blocks_below_minimum():
            p = plan_retire(cfg, data)
            assert p["blocks"] and plan_liftable(p), p["blocks"]

        def lift_only_minimum():
            p = plan_retire(cfg, data, lift=("minimum",), sudo=True)
            assert not p["blocks"], p["blocks"]
            r2 = dict(row, note="KEEP: selftest")
            write_atomic(cfg.register, dump_tsv([r2]))
            try:
                p = plan_retire(cfg, data, lift=("minimum",), sudo=True)
                assert any("KEEP" in b for b in p["blocks"]), "KEEP did not block under sudo"
            finally:
                write_atomic(cfg.register, dump_tsv([row]))

        check("a below-minimum plan blocks without sudo", plan_blocks_below_minimum)
        check("sudo lifts the minimum and nothing else", lift_only_minimum)
        if sudo:
            def dropped():
                assert os.geteuid() == uid and os.geteuid() != 0, "effective user is %d" % os.geteuid()

            def apply_as_root():
                digest, _ = retire(cfg, data)
                apply(cfg, digest, sudo=True)
                assert not os.path.exists(data), "target still there"
                for d, dirs, files in os.walk(base):
                    for n in dirs + files:
                        st = os.lstat(os.path.join(d, n))
                        assert st.st_uid != 0, "root-owned file left: %s" % os.path.join(d, n)

            check("root part: effective user dropped to the caller", dropped)
            check("root part: apply as root removes, leaves no root-owned file", apply_as_root)
        else:
            results.append(("SKIP", "root part (privilege drop, apply as root)",
                             "not root; untested until the swap"))
    finally:
        for d, dirs, files in os.walk(base):
            for n in dirs + files:
                try:
                    os.chflags(os.path.join(d, n), 0, follow_symlinks=False)
                except OSError:
                    pass
        shutil.rmtree(base, ignore_errors=True)
    for status, name, why in results:
        print("%-4s %s%s" % (status, name, ("  (%s)" % why) if why else ""))
    return 1 if any(s == "FAIL" for s, _, _ in results) else 0


# ---------------------------------------------------------------- CLI

def print_plan(digest, plan):
    print("plan %s  class %s  target %s:%s" % (digest[:12], plan["class"], plan["location"], plan["target"]))
    if plan["location"] in ("hf-private", "hf-public"):
        print("  HF history deletes cannot be undone; there is no trash folder.")
    for t in plan["targets"]:
        print("  target   %-30s %s  %s bytes  manifest %s" % (t["dataset_id"] or "-", t["path"],
                                                           t["bytes"], (t["manifest"] or "")[:16]))
    for r in plan["remaining"]:
        print("  remains  %-30s %s:%s  manifest %s" % (r["dataset_id"] or "-", r["location"],
                                                     r["path"], r["manifest"][:16]))
    for n in plan["notes"]:
        print("  note     %s" % n)
    for b in plan["blocks"]:
        print("  BLOCK    %s" % b)
    print("OK (dry-run; apply is switched off)" if not plan["blocks"] else "BLOCKED")


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    print("custody.py sha256 %s" % self_digest())
    cmd, args = argv[0], argv[1:]
    try:
        uid, gid, home, sudo = caller()
        if sudo and cmd not in ("apply", "purge", "tier", "selftest"):
            raise Refused("%s runs as yourself, not under sudo" % cmd)
        cfg = Cfg(home)
        if cmd == "verify" and len(args) == 1:
            r = verify(cfg, args[0])
            print("VERIFIED %s  %d files  %d bytes  manifest %s%s" % (
                r["path"], r["files"], r["bytes"], r["manifest_sha256"][:16],
                "  flagged" if r["flagged"] else ""))
            if r["changed"]:
                print("CHANGED since the register row's manifest: the row is stale")
            return 0
        if cmd == "ingest" and not args:
            a, rf, w = ingest(cfg)
            print("applied %d, refused %d, waiting %d" % (len(a), len(rf), len(w)))
            for p, why in rf + w:
                print("  %s: %s" % (os.path.basename(p), why))
            return 0 if not rf else 1
        if cmd == "copy" and len(args) == 2:
            print("COPIED manifest %s" % copy(cfg, args[0], args[1]))
            return 0
        if cmd == "retire" and len(args) in (1, 3):
            keeper = None
            if len(args) == 3:
                if args[1] != "--keeper":
                    raise Refused("usage: retire PATH [--keeper K]")
                keeper = args[2]
            digest, plan = retire(cfg, args[0], keeper)
            print_plan(digest, plan)
            return 0 if not plan["blocks"] else 1
        if cmd == "apply" and len(args) == 1:
            print("trash entry: %s" % apply(cfg, args[0], sudo=sudo))
            return 0
        if cmd == "cancel" and len(args) == 1:
            cancel(cfg, args[0])
            print("cancelled")
            return 0
        if cmd == "trash" and not args:
            for e, meta in trash_entries(cfg):
                print("%s  %s" % (e, "%d bytes, from %s" % (meta["bytes"], meta["origin"]) if meta else "unreadable"))
            return 0
        if cmd == "restore" and len(args) == 1:
            print("RESTORED %s" % restore(cfg, args[0]))
            return 0
        if cmd == "purge" and not args:
            rep = purge(cfg, sudo=sudo)
            print("purged %d, skipped %d; free %d -> %d bytes%s" % (
                len(rep["purged"]), len(rep["skipped"]), rep["df_before"], rep["df_after"],
                "; STOPPED: " + rep["stopped"] if rep["stopped"] else ""))
            for e, why in rep["skipped"]:
                print("  skipped %s: %s" % (e, why))
            return 0 if not rep["stopped"] else 1
        if cmd == "reaper" and not args:
            rep = reaper(cfg)
            for k in ("listed", "removed"):
                for p in rep[k]:
                    print("%-8s %s" % (k, p))
            for p, why in rep["refused"]:
                print("refused  %s: %s" % (p, why))
            return 0
        if cmd == "tier" and len(args) in (2, 5):
            mark, inputs = False, ()
            if len(args) == 5:
                if args[2] != "--min0" or args[3] != "--inputs":
                    raise Refused("usage: tier DATASET CLASS [--min0 --inputs ID,ID]")
                mark, inputs = True, tuple(x for x in args[4].split(",") if x)
            e = tier_change(cfg, args[0], args[1], mark, inputs, sudo=sudo)
            print("TIER %s: %s -> %s (receipt written; ingest applies it)" % (e["dataset_id"], e["old"], e["new"]))
            return 0
        if cmd == "selftest" and not args:
            return selftest(home, sudo=sudo, uid=uid)
    except Refused as e:
        print("custody: %s" % e, file=sys.stderr)
        return 2
    except OSError as e:
        print("custody: %s" % e, file=sys.stderr)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
