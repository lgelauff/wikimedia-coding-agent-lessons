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
                                    (from the drive or from the Mac trash staging, D55)
  custody.py trash-cache PATH --worktree W [--by NAME]
                                    move a dependency cache of worktree W to the 7-day trash
                                    (D54), always the Mac trash staging; prints one JSON line
  custody.py trash-offload          move Mac trash staging entries to the drive (D55; its own
                                    single-instance job, keeps each entry's trash day)
  custody.py purge [ENTRY ...]      remove trash entries older than 7 days; re-runs the gate.
                                    Under sudo, named entries may go below the minimum
  custody.py keep-release PATH      remove one KEEP lease file (the director's; logged)
  custody.py accept --list-tested FILE
                                    write the list of 'tested' facts not yet accepted
  sudo custody.py accept FILE       Lodewijk accepts a per-dataset list (ACTION<TAB>DATASET<TAB>ARG:
                                    tested, min0, keep-lift PATH|DATE, tier CLASS, delete-last);
                                    each line re-checked, sha256 typed back, root-recorded
  custody.py lease-extend JOB DAYS  extend a scratch job's lease (at most 30 days a time)
                                    without rewriting the lease file
  custody.py reaper                 list expired scratch leases; remove what stayed listed 48 h
  custody.py scrub                  re-hash Mac and drive rows, sealed first, each at least every
                                    30 days; receipts for matches, mismatches listed (M9, D27)
  custody.py recipe-test DATASET RECIPE
                                    run RECIPE OUTPUT_DIR in a scratch job; a match with the
                                    registered manifest writes a 'tested' receipt (M3)
  custody.py tier DATASET CLASS [--min0 --inputs ID,ID]
                                    the only way to change a tier; logged, applied by ingest
  custody.py selftest               the tool's own checks; the root-only part runs under sudo
  sudo custody.py snapshot          write the root tier snapshot from today's register (D52);
                                    the first step of the install, before anything can delete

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
import fnmatch
import base64
import glob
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
ROOT_STATE = "/usr/local/custody"   # root:wheel 0755, made by storage_root_install (P2, P3);
                                    # not under /usr/local/var, which another account owns
VOLUME_UUID = "A6F9ADD9-3189-41ED-8D98-BC84325C48C0"   # the Research drive (cold_seal.py)
GIB = 1 << 30
DAY = 86400
FRESH_SECONDS = DAY            # D27: a copy younger than 24 h does not count
REMOTE_FRESH_DAYS = 7          # M3 item 6: remote copies count on a receipt under 7 days old
PLAN_DAYS = 7                  # M2: plans expire after 7 days
TRASH_DAYS = 7                 # M2: purge after 7 days
REAPER_SECONDS = 48 * 3600     # M9: remove only what stayed listed 48 h
REAPER_FLAGS = stat.UF_IMMUTABLE | stat.SF_IMMUTABLE | stat.UF_APPEND | stat.SF_APPEND
SCRUB_DAYS = 30                # M9, D27: every Mac and drive row re-hashed at least monthly
SLACK = 2.0                    # seconds of clock slack for "created after the lease"
APPLY_ENABLED = False          # switch 1 of the swap (Annex C): retire stays dry-run only
LEASE_FILE = ".custody-lease"
LEASE_EXT = ".custody-lease-ext"      # written only by lease-extend; can only delay removal
LEASE_MAX_EXTEND = 30 * 86400
ROOT_MARKER = ".custody-scratch-root"
IN_PROGRESS = "_in-progress"
KEEP_LEASE = "KEEP"
MIN0 = re.compile(r"(?:^|\|)\s*min-copies:0\b")
# A receipt's command counts as a byte check by its verb, never by a word inside a path (V1-A18).
BYTE_TOOLS = {"sha1sum", "sha224sum", "sha256sum", "sha384sum", "sha512sum", "shasum", "md5",
              "md5sum", "b3sum", "cmp", "diff"}
TOOL_VERBS = {("custody.py", "verify"), ("custody.py", "copy"), ("custody.py", "scrub"),
              ("hague_pull.py", "run")}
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
        # Records the gate and purge trust (Lodewijk, 12-08, V4 Q2): written only by the root-owned
        # tool running as root. It lives where only root can rename it: every folder from / down
        # is root's (V4 re-check P2); storage_root_install creates it root:wheel 0755.
        self.root_state = ROOT_STATE
        self.root_uid = 0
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
        self.scrub_budget = 500 * GIB     # bytes re-hashed per scrub run; sealed rows go first
        self.recipe_runner = run_recipe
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
        # D55: trash made while the drive is away waits here and is offloaded by its own job
        self.trash_staging = os.path.join(home, "agent", "trash-staging")
        self.ctime = lambda p: os.lstat(p).st_ctime
        self.never_cache = NEVER_CACHE      # D53 list, the installed root-owned copy (V4 N5-3)
        self.never_owner = 0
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


def any_flag(top, flag):
    """Does TOP or anything under it carry FLAG? Never follows a symlink."""
    if has_flag(top, flag):
        return True
    if os.path.isdir(top) and not os.path.islink(top):
        for d, dirs, files in os.walk(top, followlinks=False):
            if any(has_flag(os.path.join(d, n), flag) for n in dirs + files):
                return True
    return False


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


def evidence(cfg):
    """Evidence that may lower protection, read only from lines root wrote in
    ROOT_STATE/accepted.jsonl (D49-3; V3b L1, L2): {'recipe': {ds: {manifest}},
    'min0': {ds}, 'keep_lifted': {(ds, path, date)}, 'tier': {ds: class}}. The register and the
    custody log alone never lower protection."""
    ev = {"recipe": {}, "min0": set(), "keep_lifted": set(), "tier": {}}
    for e in root_records(cfg, "accepted"):
        a, ds, arg = e.get("action"), e.get("dataset"), e.get("arg") or ""
        if a == "tested":
            ev["recipe"].setdefault(ds, set()).add(arg)
        elif a == "min0":
            ev["min0"].add(ds)
        elif a == "keep-lift" and "|" in arg:
            path, day = arg.split("|", 1)
            ev["keep_lifted"].add((ds, os.path.normpath(path), day))
        elif a == "tier":
            ev["tier"][ds] = arg
    return ev


_EVIDENCE = {}


def snapshot_nr(cfg, ds_ids):
    """Was any of DS_IDS ever irreplaceable, personal or paper-output in a root tier snapshot,
    with no later root 'tier' acceptance lowering it? The gate takes the higher of this and the
    register (Lodewijk 2026-12-08: "Add the snapshot (b)")."""
    snap, low = {}, {}
    for e in root_records(cfg, "tiers"):
        if e.get("level") == "nr":
            snap[e.get("dataset")] = max(snap.get(e.get("dataset"), 0), float(e.get("epoch") or 0))
    for e in root_records(cfg, "accepted"):
        if e.get("action") == "tier":
            low[e.get("dataset")] = max(low.get(e.get("dataset"), 0), float(e.get("epoch") or 0))
    return any(ds in snap and low.get(ds, -1) <= snap[ds] for ds in ds_ids)


def snapshot_tiers(cfg):
    """Root-write the tier snapshot: every dataset the register now shows as irreplaceable,
    personal or paper-output and the snapshot does not already hold at that level. Only a sudo
    run can (write_root_record refuses otherwise); it can only raise a level."""
    by = {}
    for r in live(load_register(cfg)):
        by.setdefault(r["dataset_id"], []).append(r)
    n = 0
    for ds, rs in sorted(by.items()):
        if {r["class"] for r in rs} & NEEDS_TWO and not snapshot_nr(cfg, {ds}):
            write_root_record(cfg, "tiers", {"dataset": ds, "level": "nr"})
            n += 1
    return n


def flagged_as_kept(cfg, ds_rows):
    """A Mac or drive copy flagged as irreplaceable (M1b) or sealed, while no root-recorded tier
    change accepts the class the register now shows (D49-3)."""
    flags = stat.UF_IMMUTABLE | cfg.seal_flag
    lowered = evidence(cfg)["tier"]
    for r in ds_rows:
        if r["location"] in LOCAL and os.path.isabs(r["path"]) and has_flag(r["path"], flags):
            if lowered.get(r["dataset_id"]) != r["class"]:
                return True
    return False


def recipe_tested(cfg, ds_rows):
    """A 'tested recipe' is a recipe-test the tool logged for the dataset whose output matched
    one of its current manifests; the rebuild column's free text alone is not (V4-A5)."""
    if cfg is None:
        return False
    ev = evidence(cfg)["recipe"]
    for ds in {r["dataset_id"] for r in ds_rows}:
        if ev.get(ds, set()) & {manifest_hash(r) for r in ds_rows if r["dataset_id"] == ds}:
            return True
    return False


def tier(ds_rows, cfg=None):
    """'nr' (irreplaceable: 2 copies, 1 sealed), '1c' (rebuildable) or 'unknown' (D50: one copy
    off the Mac). Rebuildable needs a root-recorded recipe test; without cfg there is no
    evidence: never '1c'. A copy that carries the irreplaceable flag (uchg) or a seal keeps the
    dataset 'nr' until a root-recorded tier change names its present class: a hand-lowered class
    in the register lowers nothing (D49-3)."""
    classes = {r["class"] for r in ds_rows}
    if classes & NEEDS_TWO:
        return "nr"
    if cfg is not None and not root_state_ok(cfg):
        return "nr"                       # no intact root state: the strictest tier (P2)
    if cfg is not None and flagged_as_kept(cfg, ds_rows):
        return "nr"
    if cfg is not None and snapshot_nr(cfg, {r["dataset_id"] for r in ds_rows}):
        return "nr"                       # the root tier snapshot (Lodewijk 12-08, "(b)")
    return "1c" if recipe_tested(cfg, ds_rows) else "unknown"


def min0(ds_rows, cfg=None):
    """The min-copies:0 mark counts only with a root-recorded acceptance (V4-A5, D49-3)."""
    if cfg is None or not any(MIN0.search(r["note"]) for r in ds_rows):
        return False
    return bool({r["dataset_id"] for r in ds_rows} & evidence(cfg)["min0"])


def minimum_for(ds_rows, cfg=None):
    """Counting copies a dataset must keep: 2 for irreplaceable, personal and paper-output data;
    1 for unknown tier (off the Mac, D50) and rebuildable data; 0 only for a cache whose every row
    is class cache and carries the min-copies:0 mark (D31; V1-B6)."""
    rows = live(ds_rows) or ds_rows
    t = tier(rows, cfg)
    if t == "nr":
        return 2
    if t == "unknown":
        return 1
    return 0 if min0(rows, cfg) and all(r["class"] == "cache" for r in rows) else 1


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
    if remote:      # D49-2, V3b L3: only a recheck over ssh, and ingest also asks for its root record
        return (tool, verb) == ("hague_pull.py", "recheck")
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


def keep_marks(r, today=None, cfg=None):
    """Why the row's note keeps it (E1728, D42), or None. Same rule as data_locations_check, plus:
    a KEEP-LIFTED text counts only with a root-recorded lift bound to row, path and date."""
    note = unicodedata.normalize("NFKC", r["note"])
    if KEEP_MARK.search(note):
        return "KEEP mark in the row's note"
    if KEEP_LIFT.search(note):
        lifted = evidence(cfg)["keep_lifted"] if cfg is not None else set()
        for m in KEEP_LIFT.finditer(note):
            if (r["dataset_id"], os.path.normpath(r["path"]), m.group(1)) not in lifted:
                return ("KEEP-LIFTED %s on %s has no root-recorded lift for this row, path and "
                        "date: 'sudo custody.py accept' a keep-lift line (D42, D49-3)"
                        % (m.group(1) or "(no date)", r["path"]))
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
    if at and tier(ds_rows, cfg) == "nr" and not changed:            # D21, D50(b)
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
                "; a remote receipt counts only from hague_pull.py recheck (D49-2)" if remote else "")
        if remote and not any(
                e.get("location") == rc.get("location")
                and os.path.normpath(e.get("path") or "") == os.path.normpath(rc["path"])
                and e.get("manifest") == rc.get("manifest_sha256")
                and abs(float(e.get("epoch") or 0) - float(rc.get("epoch") or 0)) < 600
                for e in root_records(cfg, "rechecks")):
            return "refused", "no root-written recheck backs this remote receipt (V3b L3, D49-3)"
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
        if rc.get("changed") and tier(ds_rows, cfg) in ("nr", "unknown"):
            return "refused", "irreplaceable copy changed since its row; the director decides"
        for r in match:
            if rc.get("bytes") is not None:
                r["bytes"] = str(rc["bytes"])
            r["sha256_manifest"] = sha
            r["verified_at"] = time.strftime("%Y-%m-%d", time.localtime(float(rc.get("epoch") or 0))) \
                if rc.get("epoch") else rc["time"][:10]
            r["verified_how"] = ("hague_pull.py recheck: sha256 over ssh" if remote else
                                 "custody.py verify: sha256 manifest") + ", %s files (%s)" % (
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
    if kind == "recipe-test":
        argv = shlex.split(rc.get("command", ""))
        if [os.path.basename(a) for a in argv[:2]] != ["custody.py", "recipe-test"]:
            return "refused", "a recipe-test receipt comes only from custody.py recipe-test"
        ids = rc.get("dataset_ids") or []
        match = [r for r in live(rows) if r["dataset_id"] in ids]
        if len(ids) != 1 or not match:
            return "refused", "no live rows for %s" % ids
        if rc.get("manifest_sha256") not in {manifest_hash(r) for r in match if r["location"] in LOCAL}:
            return "refused", "the dataset's registered manifest changed since the recipe test"
        for r in match:
            r["rebuild"] = "%s; tested %s by custody.py recipe-test (recipe sha256 %s)" % (
                rc["recipe"], rc["time"][:10], rc["recipe_sha256"][:16])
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


def young_copy(cfg, path, manifest=None):
    """A copy made in this run or less than 24 h ago does not count (D27, step 5). Its age is the
    earliest of: this run, its birth time, the copies log, and the first time a custody tool
    hashed these bytes at this path (V4-A7: a backdated mtime moves the birth time, not the
    custody log)."""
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
    if manifest:
        first = first_hashed(cfg, path, manifest)
        if first is not None and cfg.now() - first < FRESH_SECONDS:
            return "first hashed by a custody tool %s, less than 24 h ago" % time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(first))
    return None


def first_hashed(cfg, path, manifest):
    """Epoch of the first custody log event that hashed these bytes at this path, or None."""
    first = None
    for e in read_log(cfg):
        if e.get("manifest") != manifest:
            continue
        p = e.get("path") if e.get("event") == "verify" else e.get("dest") \
            if e.get("event") in ("copy", "pull") else None
        if p and os.path.normpath(p) == path:
            t = float(e.get("epoch") or 0)
            first = t if first is None else min(first, t)
    return first


def in_trash(cfg, path):
    return bool(cfg.trash) and (under(path, cfg.trash) or under(path, cfg.trash_staging) or
                                ".custody-trash" in os.path.normpath(path).split(os.sep))


# ---------------------------------------------------------------- the gate (M3)

def remote_rechecked(cfg, r):
    """F3 (Lodewijk, 2026-12-07: option 3). A remote copy may stand in for the last local copy
    only when 'hague_pull.py recheck' read its hash list over ssh less than 24 h ago and the
    list hashed to the row's manifest: the bytes were checked, not a receipt's claim about them.
    Returns the recheck's time, or None."""
    want = manifest_hash(r)
    p = os.path.join(cfg.root_state, "rechecks.jsonl")
    if not want or not root_written(cfg, p):
        return None              # D49-3: written only by a sudo recheck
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


def root_state_ok(cfg):
    """Is cfg.root_state a real folder whose every component from / down is a folder owned by
    root (cfg.root_uid, or uid 0 above it), not a symlink, not writable by group or others? Then
    no user can rename it aside or plant a link in it (V4 re-check P2, P3)."""
    path = os.path.normpath(cfg.root_state)
    if not os.path.isabs(path):
        return False
    parts = path.split(os.sep)
    try:
        for i in range(1, len(parts) + 1):
            q = os.sep.join(parts[:i]) or os.sep
            st = os.lstat(q)
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, cfg.root_uid)
                    or st.st_mode & 0o022):
                return False
        return os.lstat(path).st_uid == cfg.root_uid
    except OSError:
        return False


def root_written(cfg, path):
    """Does PATH lie in an intact root state (root_state_ok) as a regular file root owns, not
    writable by group or others? A user cannot make a file that root owns (V4-A3, 12-08 Q2)."""
    if os.path.dirname(os.path.normpath(path)) != os.path.normpath(cfg.root_state):
        return False
    if not root_state_ok(cfg):
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == cfg.root_uid and not st.st_mode & 0o022


def stored_manifest_matches(cfg, want):
    """The recheck stored the full hash list; it must still hash to the row's manifest."""
    entries = load_manifest(cfg, want)
    return entries is not None and manifest_sha(entries) == want


ROOT_MISSING = ("root state %s is missing, moved or not root-owned all the way down: every "
                "dataset gates as irreplaceable (fail closed, V4 re-check P2); run storage_root_install")


def copies_check(cfg, ds, ds_rows, good, t):
    """(sealed-copy block or None, below-minimum message or None) for one dataset after a delete.
    D50 (2026-12-08): seals and two locations only for irreplaceable, personal and paper-output
    data ('nr'); unknown tier needs one counting copy off the Mac, Mac copies do not count for
    it; rebuildable ('1c') needs one anywhere, or none with the minimum-0 mark."""
    sealed_msg = None
    if t == "nr" and not [r for r in good if r["location"] == "drive" and seal_proven(r["path"], cfg)[0]]:
        sealed_msg = ("%s is irreplaceable and no sealed copy remains (unsealed original or its "
                      "only sealed copy): refused in every case" % ds)
    minimum = minimum_for(ds_rows, cfg)
    enough = [r for r in good if r["location"] != "mac"] if t == "unknown" else good
    if len(enough) >= minimum:
        return sealed_msg, None
    if t == "unknown" and good:
        why = "no counting copy off the Mac after (only: %s)" % ", ".join(sorted({place(r) for r in good}))
    else:
        why = "%d counting cop%s after, minimum %d (%s)" % (
            len(good), "y" if len(good) == 1 else "ies", minimum, "last copy" if not good else "below minimum")
    return sealed_msg, "%s: %s" % (ds, why)


def root_records(cfg, name):
    """Lines of ROOT_STATE/NAME.jsonl, only when root wrote the file (D49-3). Read through the
    folder's descriptor without following a symlink (P3)."""
    p = os.path.join(cfg.root_state, name + ".jsonl")
    if not root_written(cfg, p):
        return []
    out = []
    dfd = open_dir_nofollow(cfg.root_state)
    try:
        fd = os.open(name + ".jsonl", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
    except OSError:
        return []
    finally:
        os.close(dfd)
    with os.fdopen(fd) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def accepted(cfg, ds, action):
    """Did Lodewijk accept ACTION for dataset DS in a per-dataset sudo list (D49-5, D50)?"""
    return any(e.get("dataset") == ds and e.get("action") == action
               for e in root_records(cfg, "accepted"))


def remote_only(cfg, ds, loc, good, notes):
    """F3 for the gate and the purge (V4-A4): when a local copy goes and every remaining copy is
    remote, one of them must have been re-hashed by 'hague_pull.py recheck' in the last 24 h.
    Returns the block message, or None."""
    if loc not in LOCAL or not good or [r for r in good if r["location"] in LOCAL]:
        return None
    rechecked = [(r, remote_rechecked(cfg, r)) for r in good]
    rechecked = [(r, when) for r, when in rechecked if when]
    if rechecked:
        for r, when in rechecked:
            notes.append("%s:%s re-hashed over ssh by hague_pull.py recheck at %s (F3)"
                         % (r["location"], r["path"], when))
        return None
    return ("%s: every remaining copy is remote and counts on a receipt alone; a remote "
            "receipt never makes the last local copy retirable (V1-B2); run "
            "'hague_pull.py recheck %s PATH' first (F3)" % (ds, ds))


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
            young = young_copy(cfg, r["path"], want)
            if young:
                notes.append("%s:%s %s; not counted" % (key[0], key[1], young))
                continue
        else:
            try:
                age = (date.fromtimestamp(cfg.now()) -
                       datetime.strptime(r["verified_at"][:10], "%Y-%m-%d").date()).days
            except ValueError:
                age = 9999
            if age >= REMOTE_FRESH_DAYS:      # not counted; blocks only via the minimum (V3b R1a)
                notes.append("remote copy %s:%s: receipt is %d days old, not counted; the custodian runs "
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
    if not root_state_ok(cfg):
        blocks.append(ROOT_MISSING % cfg.root_state)
    ds_ids = sorted({r["dataset_id"] for r in targets})
    pii = personal(cfg, [r for r in live(rows) if r["dataset_id"] in ds_ids])
    if pii:
        raise Refused("personal data has no tool delete path; Lodewijk deletes it by hand under "
                      "sudo (I2 page, V3b R9). Not retired by this tool (D43: Lodewijk's sudo run, "
                      "root-only trash, not built): %s" % pii)
    if sudo and loc == "drive":
        for r in targets:
            ok, _ = seal_proven(r["path"], cfg)
            if ok or r["keep_register"] == "sealed":
                raise Refused("under sudo a sealed path is refused: %s" % r["path"])
    today = date.fromtimestamp(cfg.now())
    for r in targets:
        why = keep_marks(r, today, cfg)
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
        t = tier(live(ds_rows), cfg)
        sealed_msg, short_msg = copies_check(cfg, ds, ds_rows, good, t)
        if sealed_msg:
            blocks.append(sealed_msg)
        minimum = minimum_for(ds_rows, cfg)
        msg = remote_only(cfg, ds, loc, good, notes)
        if msg:
            if "minimum" in lift:
                notes.append("LIFTED by sudo: " + msg)
            else:
                blocks.append(msg + "; only Lodewijk's sudo run lifts it")
        if short_msg and t == "unknown":
            if accepted(cfg, ds, "delete-last"):
                notes.append("LIFTED by Lodewijk's accepted per-dataset list: " + short_msg)
            else:
                blocks.append(short_msg + "; only a per-dataset list Lodewijk accepts under sudo "
                              "lifts it (D50, T10)")
        elif short_msg:
            if "minimum" in lift:
                notes.append("LIFTED by sudo: " + short_msg)
            else:
                blocks.append(short_msg + "; only Lodewijk's sudo run lifts it")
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
    if in_trash(cfg, keeper):
        raise Refused("the keeper is a trash entry; an entry never counts as a copy (M2, V4-A6)")
    kloc = location_of(keeper, cfg)
    kept = [r for r in live(rows) if r["location"] in LOCAL and r["location"] == kloc
            and os.path.isabs(r["path"]) and under(keeper, r["path"]) and counts(r)]
    if not kept:
        raise Refused("the keeper is not a kept copy: no byte-verified Mac or drive register row "
                      "at or above %s (D9, V4-A8)" % keeper)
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
    young = young_copy(cfg, keeper, manifest_sha(k_entries))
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
    """The job's lease; 'expires' is the later of the lease and any lease-extend record, so an
    extension never touches the lease file (whose change time dates the job)."""
    p = os.path.join(folder, LEASE_FILE)
    if not os.path.isfile(p) or os.path.islink(p):
        return None
    try:
        with open(p) as f:
            lease = json.load(f)
        lease = {"owner": str(lease["owner"]), "created": float(lease["created"]),
                 "expires": float(lease["expires"])}
    except (ValueError, KeyError, TypeError):
        return None
    x = os.path.join(folder, LEASE_EXT)
    if os.path.isfile(x) and not os.path.islink(x):
        try:
            with open(x) as f:
                lease["expires"] = max(lease["expires"], float(json.load(f)["expires"]))
        except (ValueError, KeyError, TypeError):
            pass
    return lease


def lease_extend(cfg, job, days):
    """Extend a scratch job's lease without rewriting the lease file, so the job stays
    temporary (a rewritten lease makes every file look older than it)."""
    job = check_real(job, "job")
    root = cfg_scratch_root(cfg, job)
    if not root or os.path.dirname(job) != root:
        raise Refused("%s is not a job folder directly in a scratch root" % job)
    lease = read_lease(job)
    if lease is None:
        raise Refused("no readable lease in %s" % job)
    old = older_than_lease(job)
    if old:
        raise Refused("%s is older than the job's lease: not temporary, nothing extended "
                      "(V3b section 3)" % old)
    days = float(days)
    if not 0 < days * DAY <= LEASE_MAX_EXTEND:
        raise Refused("extend by more than 0 and at most %d days" % (LEASE_MAX_EXTEND // DAY))
    new = max(lease["expires"], cfg.now()) + days * DAY
    write_atomic(os.path.join(job, LEASE_EXT), json.dumps({"expires": new}).encode())
    log(cfg, "lease-extend", path=job, expires=new)
    return new


def older_than_lease(job):
    """A path in the job older than its lease file, or None (S8_10, V4-A1b). The lease's time is
    the lease file's change time, which no user can set back; the JSON's 'created' field is never
    read for it (V4 re-check R2): a lease written into an old folder never makes it temporary."""
    lp = os.path.join(job, LEASE_FILE)
    lease = read_lease(job)
    if lease is None:
        return job
    created = os.lstat(lp).st_ctime - SLACK      # never the JSON's 'created' (V4 re-check R2)
    for d, dirs, files in os.walk(job, followlinks=False):
        for n in [""] + dirs + files:
            q = os.path.join(d, n) if n else d
            if n in (LEASE_FILE, LEASE_EXT) and d == job:
                continue
            st = os.lstat(q)
            born = min(getattr(st, "st_birthtime", st.st_mtime), st.st_mtime)
            if born < created:
                return q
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
    if any_flag(path, REAPER_FLAGS | cfg.seal_flag):
        blocks.append("carries a protection flag (uchg/schg): kept data, never scratch; as for the "
                      "reaper, no flag is cleared here (V3b R6). Way out: register it as kept data")
    now = cfg.now()
    if now < lease["expires"]:          # no session name or env var lifts it (A12, V4-A9)
        blocks.append("lease of %s runs until %s; the folder is removed after that"
                      % (lease["owner"], time.strftime("%Y-%m-%d %H:%M", time.localtime(lease["expires"]))))
    old = older_than_lease(path)
    if old:
        blocks.append("lease file added to an existing folder, or rewritten (%s is older than "
                      "the lease); not temporary. Way out: the director registers it as kept data "
                      "and retires it as registered (V3b R6). Extend leases only with "
                      "'custody.py lease-extend JOB DAYS'" % old)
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
    if sudo:
        snapshot_tiers(cfg)              # every sudo run renews the root tier snapshot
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
    if sudo and entry and plan_liftable(plan):
        # D49-4: the one sudo run also authorises this entry's purge in 7 days, root-recorded
        write_root_record(cfg, "lifts", {"entry": entry, "manifest": manifest_sha(held_manifest(entry)),
                                         "plan": full})
    log(cfg, "apply", digest=full, target=plan["target"], trash=entry, sudo=sudo)
    return entry


def remove_target(cfg, digest, plan, now_plan, sudo):
    path = plan["target"]
    ident = identity(path)               # the object the gate just hashed (V4-R18)
    if plan["class"] == "temporary":
        clear_and_remove(path, ident)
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
        try:
            clear_and_remove(path, ident)
        except Refused:
            shutil.rmtree(entry)
            raise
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


def identity(path):
    st = os.lstat(path)
    return (st.st_dev, st.st_ino)


def open_dir_nofollow(path):
    """A descriptor of the folder PATH, opened one component at a time from / with O_NOFOLLOW,
    so no component can be a symlink. Raises Refused otherwise."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in [x for x in os.path.normpath(path).split(os.sep) if x]:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except OSError as e:
        os.close(fd)
        raise Refused("%s is or passes through a symlink, or is not a folder (%s); nothing "
                      "removed (V4-R18)" % (path, e.strerror))
    return fd


def _remove_at(dfd, name):
    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    if stat.S_ISDIR(st.st_mode):
        cfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
        try:
            for e in list(os.scandir(cfd)):
                _remove_at(cfd, e.name)
        finally:
            os.close(cfd)
        os.rmdir(name, dir_fd=dfd)
    else:
        os.unlink(name, dir_fd=dfd)


def remove_unflagged(path, ident):
    """The reaper's own removal: as clear_and_remove, but it never clears a flag. A flagged file
    met on the way stops it with Refused (EPERM); nothing flagged is removed."""
    pfd = open_dir_nofollow(os.path.dirname(path))
    try:
        name = os.path.basename(path)
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        if (st.st_dev, st.st_ino) != tuple(ident):
            raise Refused("%s is not the object checked; nothing removed (V4-R18)" % path)
        try:
            _remove_at(pfd, name)
        except PermissionError as e:
            raise Refused("a flagged or protected file stopped the removal (%s); the reaper "
                          "never clears a flag" % e)
    finally:
        os.close(pfd)


def clear_and_remove(path, ident=None):
    """Clear uchg, then remove PATH through descriptors: every component of its parent is opened
    without following symlinks and the object removed must be the one checked (identity), so a
    folder swapped for a symlink between the gate and the removal is refused (V4-R18)."""
    ident = identity(path) if ident is None else ident
    pfd = open_dir_nofollow(os.path.dirname(path))
    try:
        name = os.path.basename(path)
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        if (st.st_dev, st.st_ino) != tuple(ident):
            raise Refused("%s is not the object the gate checked; nothing removed (V4-R18)" % path)
        set_flags(path, stat.UF_IMMUTABLE, False)
        _remove_at(pfd, name)
    finally:
        os.close(pfd)


# ---------------------------------------------------------------- dependency caches (D53, D54)

# D54: what a venv makes itself (not in any RECORD), npm package files allowed by name, the pyc header.
VENV_OWN = (["pyvenv.cfg"], ["bin", "activate"], ["bin", "activate.csh"], ["bin", "activate.fish"],
            ["bin", "Activate.ps1"])
VENV_PYTHON = re.compile(r"^(bin/python(\d+(\.\d+)?)?|lib64)$")      # symlinks only
NPM_CODE = (".js", ".cjs", ".mjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".map", ".css", ".node", ".wasm")
NPM_META = re.compile(r"^(package\.json|(license|licence|readme|changelog|history|authors|notice)(\.[a-z]+)?|\.npmignore)$", re.I)
GIT_HARDENING = ("--no-optional-locks", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                 "-c", "diff.external=", "-c", "core.pager=cat", "-c", "credential.helper=")


def git_out(top, *args):
    r = subprocess.run(["git"] + list(GIT_HARDENING) + ["-C", top] + list(args),
                       capture_output=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise Refused("git %s failed in %s: %s" % (args[0], top, r.stderr.decode(errors="replace").strip()))
    return r.stdout.decode("utf-8", "surrogateescape")


# CPython's pyc magic numbers, 3.9 to 3.14, each release's whole range (alphas to final): a
# pyc in the trash has no source beside it, so its header must be a real one (V4 N5-1).
PYC_MAGIC = ((3400, 3425), (3430, 3439), (3450, 3495), (3500, 3531), (3550, 3571), (3600, 3649))
PYC_FLAGS = (0, 1, 3)          # PEP 552: timestamp; hash, unchecked; hash, checked
PYC_CODE = (0x63, 0xe3)        # marshal's code-object type byte, without and with FLAG_REF


def pyc_ok(path, need_source=True):
    """A .pyc with CPython's header (two magic bytes, then \\r\\n) and its .py source beside the
    __pycache__ folder (D54: a renamed data file is not a pyc). Without the source (a pyc in
    the trash), the header must be a real one: a known CPython magic, a PEP 552 flags word and a
    marshalled code object after the 16 header bytes (V4 N5-1)."""
    try:
        with open(path, "rb") as f:
            head = f.read(17)
    except OSError:
        return False
    src = os.path.join(os.path.dirname(os.path.dirname(path)), os.path.basename(path).split(".")[0] + ".py")
    if len(head) < 4 or head[2:4] != b"\r\n":
        return False
    if need_source:
        return os.path.isfile(src)
    magic = int.from_bytes(head[0:2], "little")
    return (len(head) == 17 and any(lo <= magic <= hi for lo, hi in PYC_MAGIC)
            and int.from_bytes(head[4:8], "little") in PYC_FLAGS and head[16] in PYC_CODE)


def record_hash_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return base64.urlsafe_b64encode(h.digest()).rstrip(b"=").decode()


class Caches:
    """Package records of the worktree's dependency caches (D53, tightened by D54). A file is a cache
    file only when its tool accounts for it:
    - Python venv: a dist-info RECORD lists it with a sha256 that matches its bytes and a path that
      stays inside the venv; or it is one of the files venv makes itself (pyvenv.cfg, the activate
      scripts, python symlinks);
    - node_modules: its project's package.json is tracked by git, the package is in
      .package-lock.json with the version its own package.json gives, and the file is code or
      package metadata by name (an output written into the package folder is foreign);
    - __pycache__: a real .pyc (header checked) beside its .py source.
    A marker alone proves nothing. A forged record with the right hashes still passes; D54 moves
    such caches to the trash and the daily report flags data-looking content.
    Owner: AST-02 (worktree_retire), taken from 05d3c79; custody.py holds the one copy both
    use. Changed here only: in payload mode a .pyc needs its header, not its source (a
    trashed __pycache__ has no source beside it; G33)."""

    def __init__(self, wt, payload=False):
        """payload=True: judge a cache already in the trash (custody.py purge). It skips ONLY the
        "project package.json tracked by git" condition, since there is no git there; it runs no
        git or other subprocess, and reads nothing outside wt. Every hash and version check stays."""
        self.wt, self.payload, self._records, self._locks, self._tracked = wt, payload, {}, {}, {}

    def records(self, venv):
        """{path relative to the worktree: urlsafe sha256} from the venv's RECORD files."""
        if venv not in self._records:
            listed = {}
            top = os.path.join(self.wt, venv)
            for rec in glob.glob(os.path.join(top, "lib*", "python*", "site-packages", "*.dist-info", "RECORD")):
                if os.path.islink(rec):
                    continue
                sp = os.path.dirname(os.path.dirname(rec))
                listed[os.path.relpath(rec, self.wt)] = "RECORD"   # the record itself (listed without a hash)
                try:
                    with open(rec, newline="") as f:
                        for row in csv.reader(f):
                            if not row:
                                continue
                            path = os.path.normpath(os.path.join(sp, row[0]))
                            digest = row[1][len("sha256="):] if len(row) > 1 and row[1].startswith("sha256=") else ""
                            if not digest:            # lines without a hash (RECORD itself, later .pyc)
                                continue                  # a path outside the venv never covers a venv file
                            listed[os.path.relpath(path, self.wt)] = digest
                except (OSError, UnicodeDecodeError, csv.Error):
                    continue
            self._records[venv] = listed
        return self._records[venv]

    def lock(self, nm):
        if nm not in self._locks:
            try:
                with open(os.path.join(self.wt, nm, ".package-lock.json")) as f:
                    packages = json.load(f).get("packages", {})
                self._locks[nm] = packages if isinstance(packages, dict) else {}
            except (OSError, ValueError, AttributeError):
                self._locks[nm] = {}
        return self._locks[nm]

    def tracked(self, rel):
        if rel not in self._tracked:
            try:
                self._tracked[rel] = bool(git_out(self.wt, "ls-files", "--", rel).strip())
            except Refused:
                self._tracked[rel] = False
        return self._tracked[rel]

    def npm_package_ok(self, nm, entry):
        key = (nm, entry)
        if key not in self._tracked:
            project = os.path.join(os.path.dirname(nm), "package.json") if os.path.dirname(nm) else "package.json"
            info = self.lock(nm).get("node_modules/" + entry)
            ok = False
            if isinstance(info, dict):
                try:
                    with open(os.path.join(self.wt, nm, entry, "package.json")) as f:
                        own = json.load(f)
                except (OSError, ValueError):
                    own = {}
                ok = (self.payload or self.tracked(project)) and all((
                    isinstance(own, dict), own.get("name") == entry, own.get("version") == info.get("version"),
                    info.get("version")))
            self._tracked[key] = ok
        return self._tracked[key]

    def accounted(self, rel):
        """False, or how the file is accounted for: 'record' (a RECORD line with a matching sha256, or
        the RECORD itself), 'npm-meta', 'npm-code', 'own' (made by venv) or 'pyc'."""
        parts = rel.split("/")
        full = os.path.join(self.wt, rel)
        if len(parts) >= 2 and parts[-2] == "__pycache__" and parts[-1].endswith(".pyc"):
            return pyc_ok(os.path.join(self.wt, rel), need_source=not self.payload) and "pyc"
        if parts[0] in (".venv", "venv") and len(parts) >= 2:
            rec = self.records(parts[0])
            if not rec:
                return False                               # a venv with no package record is no venv
            if parts[1:] in VENV_OWN or VENV_PYTHON.match("/".join(parts[1:])) and os.path.islink(full):
                return "own"
            if rec.get(rel) == "RECORD":
                return not os.path.islink(full) and "record"
            return rel in rec and not os.path.islink(full) and record_hash_of(full) == rec[rel] and "record"
        if "node_modules" in parts[:-1]:
            i = parts.index("node_modules")
            nm = "/".join(parts[:i + 1])
            rest = parts[i + 1:]
            if rest == [".package-lock.json"]:
                return bool(self.lock(nm)) and "npm-meta"
            scoped = rest[0].startswith("@")
            entry = "/".join(rest[:2]) if scoped else rest[0]
            if len(rest) <= (2 if scoped else 1):
                return False
            return self.npm_file_ok(nm, entry, parts[-1])
        return False

    def npm_file_ok(self, nm, entry, name):
        """'npm-meta' or 'npm-code' when the package is installed as the lock says, else False."""
        if not (name.endswith(NPM_CODE) or NPM_META.match(name)):
            return False
        return self.npm_package_ok(nm, entry) and ("npm-meta" if NPM_META.match(name) else "npm-code")


DATA_MAGIC = ((b"PAR1", "parquet"), (b"\x1f\x8b", "gzip"), (b"\x28\xb5\x2f\xfd", "zstd"),
              (b"SQLite format 3\x00", "SQLite"), (b"PK\x03\x04", "zip"),
              (b"\x89HDF\r\n\x1a\n", "HDF5"), (b"\x93NUMPY", "npy"), (b"ARROW1", "feather"),
              (b"\x80\x02", "pickle"), (b"\x80\x03", "pickle"), (b"\x80\x04", "pickle"),
              (b"\x80\x05", "pickle"), (b"\xfd7zXZ\x00", "xz"), (b"BZh", "bz2"),
              (b"7z\xbc\xaf\x27\x1c", "7z"))          # V4 N5-1: HDF5 to 7z
PYC_HEADER = 16                # data_flags also reads a .pyc's bytes after its header (V4 N5-1)
TABLE_BYTES = 1 << 20          # D54: CSV, TSV or JSONL shape over 1 MB looks like data
RECORD_SLACK = 3600            # a package record written within an hour of its folder is the tool's


def born(path):
    st = os.lstat(path)
    return min(getattr(st, "st_birthtime", st.st_mtime), st.st_mtime)


def table_shape(head):
    """Do the first whole lines of HEAD look like CSV, TSV or JSONL (at least 3 lines)?"""
    lines = [l.strip() for l in head.decode("utf-8", "replace").split("\n")[:-1] if l.strip()]
    if len(lines) < 3 or any("\ufffd" in l for l in lines):     # not text: no table
        return None
    if all(l[0] in "{[" and l[-1] in "}]" for l in lines):
        return "JSONL"
    for d, name in (("\t", "TSV"), (",", "CSV")):
        n = {l.count(d) for l in lines}
        if len(n) == 1 and min(n) >= 1:
            return name
    return None


def data_flags(root, rels):
    """D54's data-content flag: [(rel, why)] for every file under ROOT (rels relative to it)
    that looks like data whatever the package records say: parquet, gzip, zstd or SQLite magic
    bytes; zip outside a wheel or numpy; CSV, TSV or JSONL shape over 1 MB; or a RECORD or
    .package-lock.json modified more than an hour after its own folder was created."""
    out = []
    for rel in sorted(rels):
        full = os.path.join(root, rel)
        parts = rel.split("/")
        try:
            fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as e:
            out.append((rel, "unreadable (%s)" % e.strerror))
            continue
        with os.fdopen(fd, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            head = f.read(1 << 16)
        record = (parts[-1] == "RECORD" and len(parts) >= 2 and parts[-2].endswith(".dist-info")) or \
                 (parts[-1] == ".package-lock.json" and len(parts) >= 2 and parts[-2] == "node_modules")
        heads = [head]
        if rel.endswith(".pyc"):                   # past the header, and past the code-type byte
            heads += [head[PYC_HEADER:], head[PYC_HEADER + 1:]]
        why = None
        for h in heads:
            for magic, kind in DATA_MAGIC:
                if h.startswith(magic):
                    if kind == "zip" and (rel.endswith(".whl") or "numpy" in parts[:-1]):
                        continue
                    why = "%s magic bytes" % kind
                    break
            if why:
                break
        if why:
            out.append((rel, why))
        elif size > TABLE_BYTES and not record:
            for h in heads:
                shape = table_shape(h)
                if shape:
                    out.append((rel, "%s shape, %d bytes" % (shape, size)))
                    break
        if record:
            folder = os.path.dirname(full)
            if os.lstat(full).st_mtime > born(folder) + RECORD_SLACK:
                out.append((rel, "package record modified after its folder was created"))
    return out


NEVER_CACHE = "/usr/local/bin/never-cache.json"
MB = 1000 * 1000


def load_never(path, owner=0):
    """The never-cache list (D53), from the installed copy: a regular file owned by `owner` (root)
    and closed to group and others. Anything else refuses, so the retire keeps the worktree.
    Copy of worktree_retire's (AST-02, 05d3c79); custody.py applies it in trash-cache and in
    purge's cache gate too (V4 N5-3)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise Refused("installed never-cache list %s not readable (%s); storage_root_install installs it" % (path, e))
    with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
            raise Refused("never-cache list %s is not a root-owned file closed to others (uid %d, mode %o); "
                          "reinstall it" % (path, st.st_uid, st.st_mode & 0o777))
        try:
            never = json.load(f)
        except ValueError as e:
            raise Refused("never-cache list %s is not valid JSON: %s" % (path, e))
    return {"folders": list(never["folders"]), "types": tuple(t.lower() for t in never["types"]),
            "data_types": tuple(t.lower() for t in never.get("types_unless_recorded", [])),
            "max_file_bytes": int(never["max_file_bytes"])}


def never_reason(wt, rel, never, regs, package_content=False):
    """Why rel is never a dependency cache, or None. Folder names and register rows always count.
    File types and the size cap do not count for package content, a file a hash-matching RECORD or
    an npm metadata name accounts for (AAA-00's decision under D54, 2026-12-08: nothing is deleted
    outright, caches go to the 7-day trash, and the data-content flag catches data under a forged
    record)."""
    parts = rel.split("/")
    for d in parts[:-1]:
        for pat in never["folders"]:
            if fnmatch.fnmatchcase(d.lower(), pat.lower()):
                return "never-cache folder %s" % d
    full = os.path.join(wt, rel)
    for r in regs:
        if under(full, r):
            return "a live register row covers it: %s" % r
    if package_content:
        return None
    if rel.lower().endswith(never["types"]):
        return "never-cache file type"
    try:
        if os.lstat(full).st_size > never["max_file_bytes"]:
            return "a file over %d MB" % (never["max_file_bytes"] // MB)
    except OSError:
        pass
    return None


def never_hits(cfg, top, reasons):
    """[(rel, why)] for files of TOP (rels relative to it, with how Caches accounts for each) that
    the installed never-cache list keeps (V4 N5-3). Refused when the list cannot be read."""
    never = load_never(cfg.never_cache, cfg.never_owner)
    out = []
    for rel, acc in sorted(reasons.items()):
        why = never_reason(top, rel, never, [], package_content=acc in ("record", "npm-meta"))
        if why:
            out.append((rel, why))
    return out


def cache_walk(top):
    """(files [(rel, full)], links {rel: target}) under TOP; a symlink is listed, never
    followed; anything else that is not a plain file or folder is refused."""
    files, links = [], {}
    for d, dirs, names in os.walk(top, followlinks=False):
        dirs.sort()
        for n in sorted(dirs + names):
            q = os.path.join(d, n)
            st = os.lstat(q)
            rel = os.path.relpath(q, top)
            if stat.S_ISLNK(st.st_mode):
                links[rel] = os.readlink(q)
            elif stat.S_ISREG(st.st_mode):
                files.append((rel, q))
            elif not stat.S_ISDIR(st.st_mode):
                raise Refused("%s contains a special file: %s" % (top, q))
    return files, links


def copy_tree_preserving(src, dest, skip=frozenset()):
    """Copy the folder SRC to the new folder DEST: plain files and folders only, no flags,
    each mtime and birth time kept (APFS takes an earlier mtime as the birth time), so the
    record-age flag reads the same on the copy as on the original. Paths in SKIP (relative)
    are left out; any other symlink is refused."""
    os.mkdir(dest)
    for d, dirs, files in os.walk(src, followlinks=False):
        for n in sorted(dirs + files):
            q = os.path.join(d, n)
            rel = os.path.relpath(q, src)
            if rel in skip:
                continue
            if os.path.islink(q):
                raise Refused("%s contains a symlink: %s" % (src, q))
            if os.path.isdir(q):
                os.mkdir(os.path.join(dest, rel))
            elif os.path.isfile(q):
                shutil.copyfile(q, os.path.join(dest, rel))
            else:
                raise Refused("%s contains a special file: %s" % (src, q))
    for d, dirs, files in os.walk(src, topdown=False, followlinks=False):
        for n in files + dirs:
            q = os.path.join(d, n)
            rel = os.path.relpath(q, src)
            if rel not in skip and not os.path.islink(q):
                _keep_times(q, os.path.join(dest, rel))
    _keep_times(src, dest)


def _keep_times(a, b):
    st = os.lstat(a)
    os.utime(b, (st.st_atime, born(a)), follow_symlinks=False)
    os.utime(b, (st.st_atime, st.st_mtime), follow_symlinks=False)


def trash_cache(cfg, path, worktree, by=None):
    """D54: move a dependency cache of WORKTREE, every file of which its package records
    account for, to the 7-day trash: always the Mac trash staging (AAA-00, 12-08); only
    trash-offload writes the drive's trash. Data-looking content does not stop it; it is
    flagged, and purge holds such an entry until Lodewijk names it. Never deletes outright: the
    cache leaves the worktree only by a rename on the same volume, or once its copy reads back
    hash-equal. entry.json serves restore and the report; purge trusts none of it."""
    wt = check_real(worktree, "worktree")
    path = check_real(path, "cache")
    if not in_worktree(wt) or not strictly_under(path, wt):
        raise Refused("%s is not inside the worktree %s; trash-cache is for worktree caches only" % (path, wt))
    if not os.path.isdir(path):
        raise Refused("%s is not a folder" % path)
    if is_denied(path, cfg):
        raise Refused("denied path: %s" % path)
    files, links = cache_walk(path)                # refuses a special file; symlinks listed
    if not files:
        raise Refused("%s holds no files; nothing to trash" % path)
    caches = Caches(wt)
    reasons = {os.path.relpath(full, wt): caches.accounted(os.path.relpath(full, wt)) for _, full in files}
    bad = [rel for rel, why in sorted(reasons.items()) if not why]
    for rel in sorted(links):                      # only the python links venv makes itself
        if caches.accounted(os.path.relpath(os.path.join(path, rel), wt)) != "own":
            bad.append("%s (a symlink)" % os.path.relpath(os.path.join(path, rel), wt))
    if bad:
        raise Refused("%d file(s) no package record accounts for (%s); not a cache, kept (D53)"
                      % (len(bad), ", ".join(bad[:5])))
    kept = never_hits(cfg, wt, reasons)            # the installed never-cache list (V4 N5-3)
    if kept:
        raise Refused("%d file(s) on the never-cache list (%s); kept (D53)"
                      % (len(kept), ", ".join("%s: %s" % k for k in kept[:5])))
    if any_flag(path, cfg.seal_flag | REAPER_FLAGS):
        raise Refused("%s carries a protection flag; kept" % path)
    rows = load_register(cfg)
    main = wt.rpartition("/.claude/worktrees/")[0]  # a row at the main checkout is not about its worktrees
    hit = [r for r in live(rows) if os.path.isabs(r["path"]) and os.path.realpath(r["path"]) != main
           and (under(r["path"], path) or under(path, r["path"]))]
    if hit:
        raise Refused("register row %s %s:%s covers this path; caches only (retire handles data)"
                      % (hit[0]["dataset_id"], hit[0]["location"], hit[0]["path"]))
    name = os.path.basename(path)
    with Lock(cfg):
        entries, total = {}, 0
        for rel, full in files:
            entries[rel] = sha256_file(full)
            total += os.lstat(full).st_size
        held = {name + "/" + k: v for k, v in entries.items()}
        sha = manifest_sha(held)
        where, base = "mac", cfg.trash_staging
        digest = sha256_bytes(("%s\n%s\n%r" % (path, sha, cfg.now())).encode())[:12]
        day = os.path.join(base, today_str(cfg))
        safe_makedirs(day)
        entry = os.path.join(day, "%s-%s" % (digest, name))
        tmp = os.path.join(day, ".tmp-%s-%s" % (digest, name))
        if os.path.lexists(entry) or os.path.lexists(tmp):
            raise Refused("%s exists; nothing is overwritten" % entry)
        ident = identity(path)
        dest = os.path.join(tmp, "payload", name)
        moved = False
        os.makedirs(os.path.dirname(dest))
        try:
            if os.lstat(path).st_dev == os.lstat(day).st_dev:
                os.rename(path, dest)              # same volume: the cache itself moves
                moved = True
                for rel in links:                  # venv's own python links: recorded, not kept
                    os.unlink(os.path.join(dest, rel))
            else:
                copy_tree_preserving(path, dest, skip=frozenset(links))
            got, _ = manifest_of(os.path.join(tmp, "payload"))
            if got != held:
                raise Refused("the trash copy reads back different bytes: %s"
                              % "; ".join(diff_manifest(held, got)[:5]))
            flags = data_flags(os.path.join(tmp, "payload"), sorted(held))
            meta = {"kind": "worktree-cache", "origin": path, "worktree": wt,
                    "repo": wt.split(os.sep + ".claude" + os.sep + "worktrees" + os.sep)[0],
                    "by": by or cfg.session, "owner": owner_of(path), "trashed_at": cfg.now(),
                    "time": stamp(cfg), "location": "mac", "class": "cache", "manifest": sha,
                    "files": len(held), "bytes": total, "entries": held, "is_file": False,
                    "targets": [], "flags": flags, "links": links,
                    "reasons": {name + "/" + os.path.relpath(r, os.path.relpath(path, wt)): w
                                for r, w in reasons.items()},
                    "born": {k: born(os.path.join(tmp, "payload", k)) for k in
                             {os.path.dirname(r) for r in held if r.endswith("/RECORD")
                              or r.endswith("node_modules/.package-lock.json")}}}
            write_atomic(os.path.join(tmp, "entry.json"), json.dumps(meta, sort_keys=True, indent=1).encode())
            os.rename(tmp, entry)
        except BaseException:
            if moved and os.path.lexists(dest) and not os.path.lexists(path):
                for rel, target in links.items():
                    if not os.path.lexists(os.path.join(dest, rel)):
                        os.symlink(target, os.path.join(dest, rel))
                os.rename(dest, path)
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        if not moved:
            now = {rel: sha256_file(full) for rel, full in cache_walk(path)[0]}
            if now != entries:
                log(cfg, "trash-cache", entry=entry, origin=path, ok=False)
                raise Refused("%s changed while it was copied; the cache stays and so does the "
                              "trash copy %s" % (path, entry))
            clear_and_remove(path, ident)
    log(cfg, "trash-cache", entry=entry, origin=path, worktree=wt, where=where, manifest=sha,
        bytes=total, flags=len(flags), ok=True)
    return {"entry": entry, "where": where, "files": len(held), "bytes": total,
            "flags": [list(x) for x in flags]}


def owner_of(path):
    try:
        return pwd.getpwuid(os.lstat(path).st_uid).pw_name
    except (KeyError, OSError):
        return ""


# ---------------------------------------------------------------- trash, restore, purge

def trash_entries(cfg, drive=True, staging=True):
    """(entry, meta) of the drive's trash and the Mac trash staging (D55). A name starting with
    '.' is a half-made copy and no entry; a staging entry whose day and name are already on the
    drive is listed once, as the drive's (an offload interrupted before its Mac removal)."""
    out, seen = [], set()
    for top in ([cfg.trash] if drive else []) + ([cfg.trash_staging] if staging else []):
        if not os.path.isdir(top):
            continue
        for day in sorted(os.listdir(top)):
            dd = os.path.join(top, day)
            if day.startswith(".") or not os.path.isdir(dd):
                continue
            for n in sorted(os.listdir(dd)):
                if n.startswith(".") or (day, n) in seen:
                    continue
                seen.add((day, n))
                e = os.path.join(dd, n)
                try:
                    with open(os.path.join(e, "entry.json")) as f:
                        meta = json.load(f)
                except (OSError, ValueError):
                    meta = None
                out.append((e, meta))
    return out


def system_pythons(cfg):
    return ("/usr/bin", "/Library/Frameworks/Python.framework", "/opt/homebrew",
            os.path.join(cfg.home, ".local", "share", "uv", "python"))


def venv_links(cfg, origin, links):
    """The links restore may make in the venv at ORIGIN, from entry.json (agent-writable): each
    name venv's own python link (VENV_PYTHON), each target inside the venv or in a system python,
    read without following anything. Any other link refuses the restore before it starts (V4 N5-4)."""
    out = {}
    for rel, target in sorted(links.items()):
        q = os.path.normpath(os.path.join(origin, rel))
        aim = os.path.normpath(os.path.join(os.path.dirname(q), target))
        if not (isinstance(target, str) and target and strictly_under(q, origin)
                and VENV_PYTHON.match(os.path.relpath(q, origin))
                and (strictly_under(aim, origin) or any(under(aim, s) for s in system_pythons(cfg)))):
            raise Refused("entry.json names a link restore does not make: %s -> %r; only venv's own "
                          "python links into the venv or a system python (V4 N5-4)" % (rel, target))
        out[os.path.relpath(q, origin)] = target
    return out


def restore(cfg, entry):
    entry = os.path.normpath(entry)
    if strictly_under(entry, cfg.trash):
        check_volume(cfg.drive, cfg.drive_uuid, cfg)
    elif not strictly_under(entry, cfg.trash_staging):
        raise Refused("not a trash entry: %s" % entry)
    with open(os.path.join(entry, "entry.json")) as f:
        meta = json.load(f)
    origin, payload = meta["origin"], os.path.join(entry, "payload")
    pre = ""
    if meta.get("kind") == "worktree-cache":   # payload/<the cache's own name>/ (D54)
        pre = os.path.basename(origin) + "/"
    if os.path.lexists(origin):
        raise Refused("the origin exists again; restore never overwrites: %s" % origin)
    links = venv_links(cfg, origin, meta.get("links") or {}) if pre else {}
    held, _ = manifest_of(payload)
    if meta["is_file"]:
        held = {os.path.basename(origin): held[os.path.basename(payload)]}
    if held != meta["entries"]:
        raise Refused("the trash entry's bytes differ from the plan's hashes: %s"
                      % "; ".join(diff_manifest(meta["entries"], held)[:5]))
    with Lock(cfg):
        src = os.path.join(payload, pre[:-1]) if pre else payload
        if meta["location"] == "mac":
            safe_makedirs(os.path.dirname(origin))
            copy_tree_hashing(src, origin)
        else:
            rename_flagged(src, origin)
        got, total = manifest_of(origin)
        got = {pre + k: v for k, v in got.items()}
        if meta["is_file"]:
            got = {os.path.basename(origin): got[os.path.basename(origin)]}
        ok = got == meta["entries"]
        if ok:
            for rel, target in sorted(links.items()):
                q = os.path.join(origin, rel)
                if not os.path.lexists(q):
                    safe_makedirs(os.path.dirname(q))
                    os.symlink(target, q)          # only venv's own python links (D54, N5-4)
        flagged = False
        if ok:
            shutil.rmtree(entry)
            ds_ids = sorted({t["dataset_id"] for t in meta["targets"] if t["dataset_id"]})
            rows = read_tsv(cfg.register)
            ds_rows = [r for r in rows if r["dataset_id"] in ds_ids]
            if ds_ids and tier(ds_rows, cfg) == "nr":                # M1b, V1-B4, D50(b)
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


def purge(cfg, sudo=False, lift_entries=()):
    """Remove entries older than 7 days after re-running the gate; stop at the weekly cap.
    entry.json and the custody log are agent-writable, so every fact is re-derived from the
    payload on disk and the register; they can only add checks or delay (V4-A2, R22). sudo lifts
    the minimum only for entries named on the command line. Entries in the Mac trash staging
    are purged there under the same gate (D55); with the drive away only those are looked at."""
    try:
        check_volume(cfg.drive, cfg.drive_uuid, cfg)
        drive_ok = True
    except Refused:
        drive_ok = False
    report = {"purged": [], "skipped": [], "stopped": None}
    df_before = cfg.free(cfg.drive) if drive_ok else None
    with Lock(cfg, "background.lock", wait=False), Lock(cfg):
        week = sum(e.get("bytes", 0) for e in read_log(cfg)
                   if e.get("event") == "purge-entry" and cfg.now() - e.get("epoch", 0) < 7 * DAY)
        rows = load_register(cfg)
        named_set = {os.path.normpath(x) for x in lift_entries}
        for entry, meta in trash_entries(cfg, drive=drive_ok):
            named = sudo and os.path.normpath(entry) in named_set
            meta = meta or {}
            payload = os.path.join(entry, "payload")
            if not os.path.lexists(payload):
                payload = entry              # pulled first (D45) or put here by hand (R9)
            applied = applied_at(cfg, entry)     # the custody log can only delay (R9)
            times = [cfg.ctime(q) for q in (entry, os.path.join(entry, "entry.json"), payload)
                     if os.path.lexists(q)]
            off = offloaded(cfg, entry)          # D55: the Mac time can only add to the drive's
            if off and under(entry, cfg.trash):  # ctimes, never replace them (V4 N5-2, V1-B8)
                times += [float(off.get("mac_time") or 0), day_start(entry)]
            age = cfg.now() - max([applied or 0, float(meta.get("applied") or 0),
                                   float(meta.get("trashed_at") or 0)] + times)
            if age < TRASH_DAYS * DAY:       # every time can only delay a purge (V1-B8, R22)
                continue
            try:
                held = held_manifest(entry)
                size = bytes_now(payload)
            except Refused as e:
                report["skipped"].append((entry, str(e)))
                continue
            why = purge_gate(cfg, rows, meta, False, held, entry)
            not_cache = None
            if why == UNPLACED:                  # D54: a plain dependency cache, read from its bytes
                not_cache = cache_gate(cfg, rows, entry, held, meta)
                if not_cache is None:
                    why = None
            if why == UNPLACED and named:
                # V3b section 3: shown from the payload itself, Lodewijk types the name
                typed = cfg.tty(unplaced_prompt(cfg, rows, entry, held, size))
                if (typed or "").strip() != os.path.basename(entry):
                    report["skipped"].append((entry, "not confirmed"))
                    continue
                why = None
            elif why and (named or lift_recorded(cfg, entry, held)):
                why = purge_gate(cfg, rows, meta, True, held, entry)   # lifts minimum and F3 only
            if why:
                if why == UNPLACED:
                    why = "%s; %s; only 'sudo custody.py purge %s' clears it" % (UNPLACED, not_cache, entry)
                report["skipped"].append((entry, why))
                log(cfg, "purge-skip", entry=entry, why=why)
                continue
            meta = dict(meta, bytes=size, plan=meta.get("plan"))
            if week + meta["bytes"] > cfg.purge_cap:
                report["stopped"] = "the weekly purge cap of %d bytes would be crossed; the rest " \
                                    "waits and goes on by itself as the 7-day window frees room " \
                                    "(R9)" % cfg.purge_cap
                break
            clear_and_remove(entry)
            week += meta["bytes"]
            report["purged"].append(entry)
            log(cfg, "purge-entry", entry=entry, bytes=meta["bytes"], plan=meta["plan"], named=named)
    report["df_before"], report["df_after"] = df_before, cfg.free(cfg.drive) if drive_ok else None
    log(cfg, "purge", purged=len(report["purged"]), skipped=len(report["skipped"]),
        stopped=report["stopped"], df_before=df_before, df_after=report["df_after"])
    return report


def applied_at(cfg, entry):
    times = [e["epoch"] for e in read_log(cfg) if e.get("event") == "apply" and e.get("trash") == entry]
    return max(times) if times else None


UNPLACED = "no register row holds these bytes and no keeper is proven"


def unplaced_prompt(cfg, rows, entry, held, size):
    """What Lodewijk sees before a named purge of an entry the tool cannot place: the payload's
    own size and manifest, and every register row (live or removed) whose manifest matches the
    whole or one top-level part, or whose path lies in the entry (V3b section 3)."""
    hits = ["  " + h for h in register_hits(rows, entry, held)]
    return ("%s\n%s\n%d files, %d bytes, manifest %s\nregister rows:\n%s\n"
            "Type its folder name to purge it: " % (
                entry, UNPLACED, len(held), size, manifest_sha(held),
                "\n".join(hits[:20]) if hits else "  none"))


def register_hits(rows, entry, held, origin=None):
    """Register rows, live or removed, whose manifest matches the whole of HELD, one top-level
    part, or one part a level below (a cache entry's payload keeps the cache's own name), or
    whose path lies in the entry or at or under ORIGIN (V3b section 3, D54)."""
    parts = {manifest_sha(held): "the whole entry"}
    for depth in (1, 2):
        tops = {}
        for rel, h in held.items():
            bits = rel.split("/")
            if len(bits) > depth:
                tops.setdefault("/".join(bits[:depth]), {})["/".join(bits[depth:])] = h
            elif depth == 1:
                tops.setdefault(rel, {})[rel] = h
        for top, sub in sorted(tops.items()):
            parts.setdefault(manifest_sha(sub), top)
    hits = ["%s %s:%s (%s) matches %s" % (r["dataset_id"], r["location"], r["path"], r["status"],
                                          parts[manifest_hash(r)])
            for r in rows if manifest_hash(r) in parts]
    hits += ["%s %s:%s (%s) lies in the entry" % (r["dataset_id"], r["location"], r["path"], r["status"])
             for r in rows if os.path.isabs(r["path"]) and under(r["path"], entry)]
    if origin and os.path.isabs(origin):
        hits += ["%s %s:%s (%s) lies at or under the cache's origin" % (
            r["dataset_id"], r["location"], r["path"], r["status"])
            for r in rows if os.path.isabs(r["path"]) and under(r["path"], origin)]
    return hits


def cache_gate(cfg, rows, entry, held, meta):
    """None when the entry is a plain dependency cache by its own bytes (D54, AAA-00 option (a)):
    the payload is a folder; every file in it is accounted for by its package records (the
    worktree_retire rule, Caches, applied to the payload); no file trips the data-content flag;
    and no register row, live or removed, matches it. Else why not. entry.json only adds checks."""
    payload = os.path.join(entry, "payload")
    if not os.path.isdir(payload) or os.path.islink(payload) or not held:
        return "not a cache entry (no payload folder)"
    caches = Caches(payload, payload=True)         # no git in the trash; every hash still checked
    acc = {rel: caches.accounted(rel) for rel in sorted(held)}
    bad = [rel for rel, how in acc.items() if not how]
    if bad:
        return "not a plain cache: %d file(s) no package record accounts for (%s)" % (
            len(bad), ", ".join(bad[:5]))
    try:
        kept = never_hits(cfg, payload, acc)       # the installed never-cache list (V4 N5-3)
    except Refused as e:
        return str(e)
    if kept:
        return "never-cache list: %s" % "; ".join("%s (%s)" % k for k in kept[:5])
    flags = data_flags(payload, held)
    if flags:
        return "data-content flag: %s" % "; ".join("%s (%s)" % f for f in flags[:5])
    hits = register_hits(rows, entry, held, meta.get("origin"))
    if hits:
        return "register rows: %s" % "; ".join(hits[:5])
    return None


def offloaded(cfg, entry):
    """The last offload record of this drive entry in the custody log, or None (D55)."""
    recs = [e for e in read_log(cfg) if e.get("event") == "offload-entry"
            and os.path.normpath(e.get("entry") or "") == os.path.normpath(entry)]
    return recs[-1] if recs else None


def day_start(entry):
    try:
        return time.mktime(time.strptime(os.path.basename(os.path.dirname(entry)), "%Y-%m-%d"))
    except ValueError:
        return 0.0


def lift_recorded(cfg, entry, held):
    """Did Lodewijk's sudo apply of this entry record a lift for exactly these bytes (D49-4)?"""
    sha = manifest_sha(held)
    return any(os.path.normpath(e.get("entry") or "") == os.path.normpath(entry)
               and e.get("manifest") == sha for e in root_records(cfg, "lifts"))


def held_manifest(entry):
    """The manifest of what the trash entry holds, from the payload on disk; a single file is
    named after the entry's folder name '<digest12>-<name>', not after entry.json. An entry with
    no payload (pulled first, or put here by hand) is the folder itself, without entry.json."""
    payload = os.path.join(entry, "payload")
    if not os.path.lexists(payload):
        entries, _ = manifest_of(check_real(entry))
        entries.pop("entry.json", None)
        return entries
    entries, _ = manifest_of(check_real(payload))
    if os.path.isfile(payload):
        name = os.path.basename(entry)[13:]
        entries = {name: entries[os.path.basename(payload)]}
    return entries


def purge_gate(cfg, rows, meta, sudo, held=None, entry=None):
    """Why this entry may not be purged now, or None. entry.json's claims (class, targets,
    keeper, origin) only add checks; the datasets are also found from the payload's own manifest
    (V4-A2, R22). An entry that matches no register row and has no proven keeper stays."""
    if not root_state_ok(cfg):
        return ROOT_MISSING % cfg.root_state
    held = held if held is not None else meta.get("entries") or {}
    sha = manifest_sha(held)
    origin = os.path.normpath(meta.get("origin") or "")
    ds_ids = {t.get("dataset_id") for t in meta.get("targets") or [] if t.get("dataset_id")}
    ds_ids |= {r["dataset_id"] for r in rows if manifest_hash(r) == sha
               or (origin and os.path.normpath(r["path"]) == origin)}
    inside = [r for r in live(rows) if entry and os.path.isabs(r["path"]) and under(r["path"], entry)]
    ds_ids |= {r["dataset_id"] for r in inside}    # a live row in the trash goes with it
    if inside:
        sudo = False                   # a live row's copy in the trash: no lift, named or not (V3b)
    if meta.get("class") == "duplicate" or not ds_ids:
        k = meta.get("keeper")
        if not k:
            return UNPLACED if not ds_ids else "the duplicate's keeper is not recorded"
        if in_trash(cfg, k):
            return "the keeper is a trash entry; an entry never counts as a copy (V4-A6)"
        k = os.path.normpath(k)
        kept = [r for r in live(rows) if r["location"] in LOCAL and os.path.isabs(r["path"])
                and under(k, r["path"]) and counts(r)]
        if not kept:
            return "the keeper is not under a kept, byte-verified register row (V4-A8)"
        try:
            entries, _ = manifest_of(check_real(k))
        except Refused as e:
            return "keeper: %s" % e
        if os.path.isfile(k):
            entries = {next(iter(held)): entries[os.path.basename(k)]}
        bad = [rel for rel, h in held.items() if entries.get(rel) != h]
        if bad:
            return "keeper no longer holds the same bytes: %s" % ", ".join(bad[:5])
        if not ds_ids:
            return None
    exclude = {(t["location"], t["path"]) for t in meta.get("targets") or []}
    exclude |= {(r["location"], os.path.normpath(r["path"])) for r in inside}
    if origin:
        exclude.add((meta.get("location") or "mac", origin))
    for ds in sorted(ds_ids):
        ds_rows = [r for r in rows if r["dataset_id"] == ds]
        notes = []
        good, blocks = remaining_copies(cfg, ds_rows, exclude, set(), notes)
        if blocks:
            return "; ".join(blocks)
        t = tier(live(ds_rows) or ds_rows, cfg)
        sealed_msg, short_msg = copies_check(cfg, ds, ds_rows, good, t)
        if sealed_msg:
            return "%s: no sealed copy remains" % ds
        msg = remote_only(cfg, ds, "mac", good, notes)     # every entry is a local copy (P1)
        if msg and not sudo:
            return msg
        if short_msg and t == "unknown" and not accepted(cfg, ds, "delete-last"):
            return short_msg + "; only a per-dataset list Lodewijk accepts under sudo (D50)"
        if short_msg and t != "unknown" and not sudo:
            return short_msg
    return None


# ---------------------------------------------------------------- trash offload (D55)

def trash_offload(cfg):
    """Move Mac trash staging entries to the drive's trash, each under its own trash day. One
    run at a time (its own lock; a second run exits quietly with None). The global custody lock
    is held for each entry's check-and-remove, so an offload waits for a retire, purge or
    restore. Copy under a '.'-name, read back and compare every hash, rename, then remove the
    Mac entry. Never overwrites; copies no flags; touches nothing outside the staging folder."""
    report = {"moved": [], "already": [], "refused": [], "waiting": None, "bytes": 0}
    lk = Lock(cfg, "offload.lock", wait=False)
    try:
        lk.__enter__()
    except Refused:
        return None
    try:
        staged = trash_entries(cfg, drive=False)
        if staged:
            sizes = {}
            for e, _ in staged:
                try:
                    sizes[e] = bytes_now(e)
                except Refused as x:
                    report["refused"].append((e, str(x)))
            try:
                check_volume(cfg.drive, cfg.drive_uuid, cfg)
                check_real(cfg.drive, "drive")
            except Refused as x:
                report["waiting"] = "waiting for drive: %d entries, %d bytes (%s)" % (
                    len(sizes), sum(sizes.values()), x)
                sizes = {}
            for e, size in sizes.items():
                if cfg.free(cfg.drive) - size < cfg.drive_floor:
                    left = [x for x in sizes if x not in dict(report["moved"]) and x not in report["already"]]
                    report["waiting"] = "waiting for drive space: %d entries, %d bytes; the drive " \
                                        "keeps %d bytes free" % (len(left), sum(sizes[x] for x in left),
                                                                 cfg.drive_floor)
                    break
                with Lock(cfg):
                    try:
                        how = offload_one(cfg, e)
                    except Refused as x:
                        report["refused"].append((e, str(x)))
                        continue
                if how == "moved":
                    report["moved"].append((e, size))
                    report["bytes"] += size
                else:
                    report["already"].append(e)
    finally:
        lk.__exit__()
    log(cfg, "trash-offload", moved=len(report["moved"]), already=len(report["already"]),
        refused=len(report["refused"]), waiting=report["waiting"], bytes=report["bytes"])
    return report


def offload_one(cfg, entry):
    """One staging entry to the drive; 'moved', or 'already' when an equal entry was there
    (an earlier run stopped before removing the Mac copy). Raises Refused, changing nothing on
    the Mac, when the drive copy cannot be proven equal."""
    day, name = os.path.basename(os.path.dirname(entry)), os.path.basename(entry)
    check_real(entry, "staging entry")
    ident = identity(entry)
    whole, _ = manifest_of(entry)                  # entry.json and payload, as on the Mac
    held = held_manifest(entry)
    mac_time = max([cfg.ctime(q) for q in (entry, os.path.join(entry, "entry.json"),
                                           os.path.join(entry, "payload")) if os.path.lexists(q)])
    ddir = os.path.join(cfg.trash, day)
    safe_makedirs(ddir)
    dest, tmp = os.path.join(ddir, name), os.path.join(ddir, ".offload-" + name)
    if os.path.lexists(dest):
        try:
            theirs, _ = manifest_of(check_real(dest))
        except Refused as x:
            raise Refused("%s exists and cannot be read (%s); nothing overwritten" % (dest, x))
        if theirs != whole:
            raise Refused("a different entry %s is already on the drive; neither is touched" % dest)
        if not offloaded(cfg, dest):
            log(cfg, "offload-entry", entry=dest, staged=entry, manifest=manifest_sha(held),
                mac_time=mac_time, day=day)
        clear_and_remove(entry, ident)
        return "already"
    if os.path.lexists(tmp):
        clear_and_remove(tmp)                      # this job's half copy from a stopped run
    copy_tree_preserving(entry, tmp)
    got, _ = manifest_of(tmp)
    if got != whole:
        clear_and_remove(tmp)
        raise Refused("the drive copy reads back different bytes (%s); the Mac entry stays"
                      % "; ".join(diff_manifest(whole, got)[:3]))
    os.rename(tmp, dest)
    log(cfg, "offload-entry", entry=dest, staged=entry, manifest=manifest_sha(held),
        mac_time=mac_time, day=day)
    clear_and_remove(entry, ident)
    return "moved"


# ---------------------------------------------------------------- scrub (M9, D27)

def scrub(cfg):
    """Re-hash Mac and drive rows on a rolling schedule: every row at least every SCRUB_DAYS,
    sealed drive rows first, at most cfg.scrub_budget bytes a run. A match writes a receipt
    (command 'custody.py scrub') that ingest applies like a verify. A mismatch writes none and is
    listed apart: 'rewritten' when a file is newer than the row's last check, else 'damaged'.
    Changes no file and no flag (M1b)."""
    report = {"ok": [], "rewritten": [], "damaged": [], "missing": [], "waiting": [],
              "later": []}
    with Lock(cfg, "background.lock", wait=False):
        state_p = os.path.join(cfg.state, "scrub.json")
        state = {}
        if os.path.exists(state_p):
            with open(state_p) as f:
                state = json.load(f)
        drive_ok = True
        try:
            check_volume(cfg.drive, cfg.drive_uuid, cfg)
        except Refused as e:
            drive_ok = str(e)
        due = []
        for r in live(load_register(cfg)):
            if r["location"] not in LOCAL or not os.path.isabs(r["path"]) or not manifest_hash(r):
                continue
            key = "%s:%s" % (r["location"], os.path.normpath(r["path"]))
            if cfg.now() - float(state.get(key, 0)) < SCRUB_DAYS * DAY:
                continue
            if r["location"] == "drive" and drive_ok is not True:
                report["waiting"].append((r["path"], drive_ok))
                continue
            sealed = r["location"] == "drive" and seal_proven(r["path"], cfg)[0]
            due.append((not sealed, float(state.get(key, 0)), key, r))
        spent = 0
        for _, _, key, r in sorted(due, key=lambda x: x[:3]):
            path, want = os.path.normpath(r["path"]), manifest_hash(r)
            if not os.path.lexists(path):
                report["missing"].append(path)
                log(cfg, "scrub-missing", path=path, dataset=r["dataset_id"])
                continue
            try:
                total = bytes_now(path)
                if spent and spent + total > cfg.scrub_budget:
                    report["later"].append(path)
                    continue
                entries, total = manifest_of(check_real(path))
            except Refused as e:
                report["damaged"].append((path, str(e)))
                log(cfg, "scrub-mismatch", path=path, kind="unreadable", why=str(e))
                continue
            spent += total
            sha = manifest_sha(entries)
            if sha == want:
                write_receipt(cfg, {"kind": "verify", "path": path, "location": r["location"],
                                    "volume_uuid": cfg.drive_uuid if r["location"] == "drive" else "",
                                    "bytes": total, "files": len(entries), "manifest_sha256": sha,
                                    "command": "custody.py scrub", "exit_code": 0,
                                    "dataset_ids": [r["dataset_id"]], "previous_manifest": [want],
                                    "changed": False, "flagged": False, "personal": False})
                state[key] = cfg.now()
                report["ok"].append(path)
                continue
            old = load_manifest(cfg, want)
            detail = diff_manifest(old, entries)[:10] if old is not None else ["row's manifest not stored"]
            kind = "rewritten" if newest_mtime(path) > checked_epoch(r) else "damaged"
            report[kind].append((path, "; ".join(detail)))
            log(cfg, "scrub-mismatch", path=path, kind=kind, dataset=r["dataset_id"],
                manifest=sha, want=want)
        write_atomic(state_p, json.dumps(state, sort_keys=True).encode())
        log(cfg, "scrub", ok=len(report["ok"]), rewritten=len(report["rewritten"]),
            damaged=len(report["damaged"]), missing=len(report["missing"]),
            waiting=len(report["waiting"]), later=len(report["later"]), bytes=spent)
    return report


def newest_mtime(path):
    st = os.lstat(path)
    newest = st.st_mtime
    if stat.S_ISDIR(st.st_mode):
        for d, dirs, files in os.walk(path, followlinks=False):
            for n in dirs + files:
                newest = max(newest, os.lstat(os.path.join(d, n)).st_mtime)
    return newest


def checked_epoch(row):
    """End of the day of the row's last check: a file newer than that was rewritten after it."""
    try:
        return time.mktime(datetime.strptime(row["verified_at"][:10], "%Y-%m-%d").timetuple()) + DAY
    except ValueError:
        return 0.0


# ---------------------------------------------------------------- recipe-test (M3)

def run_recipe(argv, cwd):
    return subprocess.run(argv, cwd=cwd).returncode


def recipe_test(cfg, dataset, recipe):
    """Run a dataset's recipe into a fresh job folder in the Mac scratch root and compare the
    output's manifest with the dataset's registered manifest (M3: "'Tested recipe' is a tool
    receipt, not free text"). The recipe is an executable file, called as RECIPE OUTPUT_DIR with
    no shell. A match writes a 'recipe-test' receipt that ingest records in the rows' rebuild
    column. The job folder carries a one-day lease; the reaper removes it."""
    recipe = check_real(recipe, "recipe")
    if not os.path.isfile(recipe) or not os.access(recipe, os.X_OK):
        raise Refused("the recipe must be an executable file: %s" % recipe)
    rows = [r for r in live(load_register(cfg)) if r["dataset_id"] == dataset]
    if not rows:
        raise Refused("no live register rows for %s" % dataset)
    if personal(cfg, rows):
        raise Refused("personal data: recipe-test does not run on it (D43)")
    wants = sorted({manifest_hash(r) for r in rows if r["location"] in LOCAL and manifest_hash(r)})
    if not wants:
        raise Refused("%s has no Mac or drive row with a sha256 manifest to compare with" % dataset)
    root = cfg.mac_scratch
    check_scratch_root(cfg, root)
    check_reaper_root(cfg, root)
    job = tempfile.mkdtemp(dir=root, prefix="recipe-test-%s-%s-" % (
        re.sub(r"[^\w.-]", "_", dataset), time.strftime("%Y%m%d-%H%M%S", time.localtime(cfg.now()))))
    with open(os.path.join(job, LEASE_FILE), "w") as f:
        json.dump({"owner": "custody.py recipe-test", "created": time.time(),
                   "expires": time.time() + DAY}, f)
    out = os.path.join(job, "output")
    os.mkdir(out)
    code = cfg.recipe_runner([recipe, out], job)
    if code != 0:
        log(cfg, "recipe-test", dataset=dataset, recipe=recipe, exit_code=code, ok=False)
        raise Refused("the recipe exited %d; its output stays in %s for the reaper" % (code, job))
    entries, total = manifest_of(out)
    sha = manifest_sha(entries)
    ok = sha in wants
    log(cfg, "recipe-test", dataset=dataset, recipe=recipe, manifest=sha, ok=ok)
    if not ok:
        old = load_manifest(cfg, wants[0])
        detail = diff_manifest(old, entries)[:10] if old is not None else ["registered manifest not stored"]
        raise Refused("the recipe's output differs from the registered copy: %s" % "; ".join(detail))
    write_receipt(cfg, {"kind": "recipe-test", "dataset_ids": [dataset], "recipe": recipe,
                        "recipe_sha256": sha256_file(recipe), "manifest_sha256": sha,
                        "bytes": total, "files": len(entries), "output": out, "exit_code": 0,
                        "command": "custody.py recipe-test %s %s" % (shlex.quote(dataset),
                                                                     shlex.quote(recipe))})
    return sha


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
                check_reaper_root(cfg, root)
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
                real = os.path.realpath(job)
                if real != job or not strictly_under(real, root):
                    report["refused"].append((job, "the job resolves to %s, outside its root" % real))
                    continue
                if any(os.path.isabs(r["path"]) and (under(os.path.realpath(r["path"]), real)
                                                     or under(real, os.path.realpath(r["path"])))
                       for r in live(rows)):
                    report["refused"].append((job, "a register row lies at or under it"))
                    continue
                old = older_than_lease(job)
                if old:
                    report["refused"].append((job, "%s is older than the lease: a lease added to an "
                                                   "existing folder (V4-A1b). Way out: the director "
                                                   "registers it as kept data (V3b R6)" % old))
                    continue
                first = state.get(job, cfg.now())
                new_state[job] = first
                flagged = any_flag(job, REAPER_FLAGS | cfg.seal_flag)
                if flagged:
                    # A flag in scratch means someone kept it: a finding, never cleaned up. The
                    # reaper has no gate, so it never clears a flag (Lodewijk, 2026-12-08).
                    why = "carries a protection flag (uchg/schg): kept data, never scratch; " \
                          "left in place and listed (V4-A1)"
                    report["refused"].append((job, why))
                    report["listed"].append(job)
                    log(cfg, "reap-refused", path=job, why=why)
                    continue
                if remove and cfg.now() - first >= REAPER_SECONDS:
                    try:
                        remove_unflagged(job, identity(job))
                    except Refused as e:
                        report["refused"].append((job, str(e)))
                        report["listed"].append(job)
                        log(cfg, "reap-refused", path=job, why=str(e))
                        continue
                    new_state.pop(job)
                    report["removed"].append(job)
                    log(cfg, "reap", path=job)
                else:
                    report["listed"].append(job)
        write_atomic(state_p, json.dumps(new_state, sort_keys=True).encode())
    return report


def check_reaper_root(cfg, root):
    """A scratch root the reaper may work in (V4-A1): no symlink in it or its path, and not at,
    above or below the data root, the drive's data folders or a register row."""
    real = os.path.realpath(root)
    if real != os.path.normpath(root):
        raise Refused("scratch root is or passes through a symlink (real path %s)" % real)
    for keep in [cfg.data_root] + ([cfg.drive] if cfg.drive else []):
        if not keep:
            continue
        if under(real, keep) and not (cfg.scratch_volume and under(real, cfg.scratch_volume)):
            raise Refused("scratch root lies in %s" % keep)
        if under(keep, real):
            raise Refused("scratch root holds %s" % keep)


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

def keep_release(cfg, path):
    """Remove exactly one KEEP lease file (V3b R7): a regular file named KEEP, not a symlink, in
    a real folder outside the trash. Logged. Who may run it is the director's (rule only)."""
    path = os.path.normpath(path)
    if os.path.basename(path) != KEEP_LEASE:
        raise Refused("keep-release removes only a file named %s" % KEEP_LEASE)
    folder = check_real(os.path.dirname(path), "folder")
    if in_trash(cfg, folder):
        raise Refused("not in the trash")
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise Refused("%s is not a regular file" % path)
    with open(path, "rb") as f:
        text = f.read(4096).decode("utf-8", "replace")
    fd = open_dir_nofollow(folder)
    try:
        if os.stat(KEEP_LEASE, dir_fd=fd, follow_symlinks=False).st_ino != st.st_ino:
            raise Refused("%s changed while it was checked" % path)
        os.unlink(KEEP_LEASE, dir_fd=fd)
    finally:
        os.close(fd)
    log(cfg, "keep-release", path=path, text=text)
    return text


def write_root_record(cfg, name, obj):
    """Append OBJ to ROOT_STATE/NAME.jsonl as root (D49-3). Only a sudo run can: its
    real user is root and it lifts its effective user back to root for this one write."""
    if os.getuid() != cfg.root_uid:
        raise Refused("only Lodewijk's sudo run writes root records")
    if not root_state_ok(cfg):
        raise Refused("root state %s is missing or not root-owned all the way down: run "
                      "storage_root_install; nothing written (V4 re-check P2, P3)" % cfg.root_state)
    line = (json.dumps(dict(obj, time=stamp(cfg), epoch=cfg.now()), sort_keys=True) + "\n").encode()
    euid = os.geteuid()
    try:
        if euid != cfg.root_uid:
            os.seteuid(cfg.root_uid)
        dfd = open_dir_nofollow(cfg.root_state)
        try:
            fn = name + ".jsonl"
            try:                         # create: O_EXCL, so a planted name is never reused
                fd = os.open(fn, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o644, dir_fd=dfd)
                os.fchmod(fd, 0o644)     # only the file this call just made
            except FileExistsError:
                fd = os.open(fn, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError as e:
            raise Refused("root record %s: %s; nothing written (P3)" % (name, e.strerror))
        finally:
            os.close(dfd)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != cfg.root_uid or st.st_nlink != 1
                    or st.st_mode & 0o022):
                raise Refused("root record %s is not a plain root-owned file; nothing written (P3)" % name)
            os.write(fd, line)
        finally:
            os.close(fd)
    finally:
        if os.geteuid() != euid:
            os.seteuid(euid)


ACCEPT_ACTIONS = ("tested", "min0", "keep-lift", "tier", "delete-last")


def accept_candidates(cfg):
    """Lines for 'sudo custody.py accept': every not yet accepted 'tested' fact, from the
    register's free text (D49: the one-time import) and from recipe-tests the tool logged as ok.
    Lodewijk reads the list before he accepts it; the sudo run re-checks each line."""
    by = {}
    for r in live(load_register(cfg)):
        by.setdefault(r["dataset_id"], []).append(r)
    have = evidence(cfg)["recipe"]
    lines = set()
    for ds, rs in by.items():
        if {r["class"] for r in rs} & NEEDS_TWO:
            continue
        mans = {manifest_hash(r) for r in rs if manifest_hash(r)} - have.get(ds, set())
        if any(tested_recipe(r["rebuild"]) for r in rs):
            lines |= {("tested", ds, m) for m in mans}
    for e in read_log(cfg):
        if e.get("event") == "recipe-test" and e.get("ok") is True and e.get("dataset") in by:
            if e.get("manifest") in {manifest_hash(r) for r in by[e["dataset"]]} - have.get(e["dataset"], set()):
                lines.add(("tested", e["dataset"], e["manifest"]))
    return "".join("%s\t%s\t%s\n" % x for x in sorted(lines))


def check_accept_line(cfg, by, action, ds, arg):
    """Why a list line does not match the register now, or None (D49-5: per dataset, never a
    blanket; re-checked at sudo time)."""
    rs = by.get(ds)
    if not rs:
        return "%s has no live register rows (one dataset id per line, no patterns)" % ds
    classes = {r["class"] for r in rs}
    if "pii" in classes:
        return "personal data is not handled by lists (D43)"
    if action == "tested":
        if classes & NEEDS_TWO:
            return "%s is irreplaceable or paper-output: no recipe makes it rebuildable" % ds
        if arg not in {manifest_hash(r) for r in rs}:
            return "no row of %s has manifest %s" % (ds, arg[:16])
    elif action == "min0":
        if classes != {"cache"} or not any(MIN0.search(r["note"]) for r in rs):
            return "the minimum-0 mark is for a cache whose rows carry min-copies:0 (D31)"
    elif action == "keep-lift":
        path, _, day = arg.partition("|")
        if not [r for r in rs if os.path.normpath(r["path"]) == os.path.normpath(path)
                and day and ("KEEP-LIFTED " + day) in r["note"]]:
            return "no row of %s at %s carries 'KEEP-LIFTED %s'" % (ds, path, day)
    elif action == "tier":
        if arg not in CLASSES or arg == "pii" or classes != {arg}:
            return "the register does not show class %s on every row of %s" % (arg, ds)
    elif action == "delete-last":
        if tier(rs, cfg) != "unknown":
            return "delete-last is for unknown-tier data only (D50, T10)"
    else:
        return "unknown action %s (one of %s)" % (action, ", ".join(ACCEPT_ACTIONS))
    return None


def accept_list(cfg, listfile, sudo):
    """Lodewijk's one sudo run over a per-dataset list (D49-3, D49-5, D50): lines
    ACTION<TAB>DATASET<TAB>ARG, each re-checked against the register now; he sees the list's
    sha256 and types its first 12 characters; then every line becomes a root-written record."""
    if not sudo:
        raise Refused("accept is Lodewijk's sudo run (D49-3)")
    snapshot_tiers(cfg)
    with open(listfile, "rb") as f:
        raw = f.read()
    sha = sha256_bytes(raw)
    by = {}
    for r in live(load_register(cfg)):
        by.setdefault(r["dataset_id"], []).append(r)
    entries = []
    for n, line in enumerate(raw.decode().splitlines(), 1):
        parts = line.split("\t")
        if len(parts) != 3:
            raise Refused("line %d is not ACTION<TAB>DATASET<TAB>ARG" % n)
        why = check_accept_line(cfg, by, *parts)
        if why:
            raise Refused("line %d: %s; nothing accepted" % (n, why))
        entries.append(parts)
    if not entries:
        raise Refused("the list is empty")
    ran = {(e.get("dataset"), e.get("manifest")) for e in read_log(cfg)
           if e.get("event") == "recipe-test" and e.get("ok") is True}
    from_text = sum(1 for a, ds, arg in entries if a == "tested" and (ds, arg) not in ran)
    typed = cfg.tty("%s\n%d lines, %d datasets, list sha256 %s\n%d 'tested' line(s) come from register "
                    "text, not from a recipe-test (V4 N2)\nType the first 12 characters of the hash "
                    "to accept them: " % (listfile, len(entries), len({e[1] for e in entries}), sha, from_text))
    if (typed or "").strip() != sha[:12]:
        raise Refused("not confirmed; nothing accepted")
    for action, ds, arg in entries:
        write_root_record(cfg, "accepted", {"action": action, "dataset": ds, "arg": arg, "list": sha})
    log(cfg, "accept", list=sha, lines=len(entries))
    return len(entries), sha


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
    lowering = tier(ds_rows, cfg) in ("nr", "unknown") and new not in NEEDS_TWO
    entry = {"dataset_id": dataset, "old": old, "new": new, "min0": bool(min0_mark),
             "inputs": list(inputs), "sudo": sudo}
    try:
        if new == "pii" or old == "pii":
            raise Refused("personal data changes tier only by Lodewijk's decision, not this tool")
        if lowering or min0_mark:
            if not recipe_tested(cfg, ds_rows):
                raise Refused("no custody.py recipe-test recorded for %s (D7, D20, V4-A5)" % dataset)
        if lowering:
            sealed = [r for r in ds_rows if r["location"] == "drive" and seal_proven(r["path"], cfg)[0]]
            if not sealed:
                if not sudo:
                    raise Refused("lowering %s from %s without a sealed copy needs Lodewijk's sudo "
                                  "run (D26)" % (dataset, old))
                entry["lifted"] = "sealed-copy condition"
        if min0_mark:
            if not sudo:
                raise Refused("the minimum-0 mark is Lodewijk's sudo run (12-08, V4-A5)")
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
    if sudo and (lowering or min0_mark):                     # D49-3: the sudo run is the evidence
        write_root_record(cfg, "accepted", {"action": "tier", "dataset": dataset, "arg": new})
        if min0_mark:
            write_root_record(cfg, "accepted", {"action": "min0", "dataset": dataset, "arg": ""})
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

def as_uid(uid, fn):
    """Run FN with the effective user UID, then give the effective user back."""
    euid = os.geteuid()
    try:
        if euid != uid:
            os.seteuid(uid)
        return fn()
    finally:
        if os.geteuid() != euid:
            os.seteuid(euid)


class SetupFailed(Exception):
    """The selftest could not set up; its FAIL line is already recorded."""


def selftest_root_state(base, root_uid, sudo):
    """The selftest's scratch root state, made by ROOT_UID. Under sudo it is a fresh folder in
    ROOT_STATE: root_state_ok wants root-owned folders from / down, and the caller's home is
    not one (SELFTEST-1). As a user it stays under BASE, which that user owns."""
    def make():
        p = tempfile.mkdtemp(prefix=".selftest-", dir=ROOT_STATE if sudo else base)
        os.chmod(p, 0o755)               # the caller reads the records; only ROOT_UID writes
        return p
    return as_uid(root_uid, make)


def selftest(home, sudo=False, uid=None):
    """Checks the tool can run on test folders only. The root part (privilege drop, apply as
    root, the one-check rule) runs only under sudo, with its scratch root state in ROOT_STATE,
    which it removes again. A setup failure is a FAIL line and a non-zero exit."""
    results = []

    def check(name, fn):
        try:
            fn()
            results.append(("PASS", name, ""))
        except Exception as e:   # noqa: a selftest reports every failure
            results.append(("FAIL", name, "%s: %s" % (type(e).__name__, e)))

    root_uid, scratch_root = os.getuid(), None    # 0 under sudo; the test user otherwise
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
        cfg.root_uid = root_uid
        try:
            scratch_root = cfg.root_state = selftest_root_state(base, root_uid, sudo)
            write_root_record(cfg, "accepted", {"action": "tested", "dataset": "t/ds", "arg": sha})
        except Exception as e:   # noqa: setup reports, never dies with a bare refusal
            results.append(("FAIL", "setup: scratch root state%s" % (
                " in %s (run storage_root_install first)" % ROOT_STATE if sudo else ""),
                "%s: %s" % (type(e).__name__, e)))
            raise SetupFailed()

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
    except SetupFailed:
        pass                             # its FAIL line is in results
    except Exception as e:   # noqa: any other setup failure is a FAIL line too, never a bare exit
        results.append(("FAIL", "setup", "%s: %s" % (type(e).__name__, e)))
    finally:
        if scratch_root:                 # root-owned under sudo: only root removes it
            as_uid(root_uid, lambda: shutil.rmtree(scratch_root, ignore_errors=True))
        for d, dirs, files in os.walk(base):
            for n in dirs + files:
                try:
                    os.chflags(os.path.join(d, n), 0, follow_symlinks=False)
                except OSError:
                    pass
        shutil.rmtree(base, ignore_errors=True)
    if scratch_root and os.path.lexists(scratch_root):
        results.append(("FAIL", "scratch root state removed", scratch_root))
    return report(results)


def report(results):
    """Print the selftest's lines; non-zero when any line is a FAIL."""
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
        if sudo and cmd not in ("apply", "purge", "tier", "selftest", "accept", "snapshot"):
            raise Refused("%s runs as yourself, not under sudo" % cmd)
        cfg = Cfg(home)
        if cmd == "snapshot" and not args:
            if not sudo:
                raise Refused("snapshot is a sudo run: 'sudo custody.py snapshot' (D52)")
            print("tier snapshot: %d dataset(s) added" % snapshot_tiers(cfg))
            return 0
        if sudo:
            snapshot_tiers(cfg)          # every sudo run renews the root tier snapshot (12-08 (b))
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
        if cmd == "trash-cache" and len(args) in (3, 5) and args[1] == "--worktree" and (
                len(args) == 3 or args[3] == "--by"):
            print(json.dumps(trash_cache(cfg, args[0], args[2], args[4] if len(args) == 5 else None),
                             sort_keys=True))
            return 0
        if cmd == "trash-offload" and not args:
            rep = trash_offload(cfg)
            if rep is None:
                return 0                 # another offload runs; it logs its own line
            print("offload: moved %d (%d bytes), already there %d, refused %d%s" % (
                len(rep["moved"]), rep["bytes"], len(rep["already"]), len(rep["refused"]),
                "; " + rep["waiting"] if rep["waiting"] else ""))
            for e, why in rep["refused"]:
                print("  refused %s: %s" % (e, why))
            return 0 if not rep["refused"] else 1
        if cmd == "restore" and len(args) == 1:
            print("RESTORED %s" % restore(cfg, args[0]))
            return 0
        if cmd == "purge":
            if args and not sudo:
                raise Refused("naming entries lifts the minimum: that is Lodewijk's sudo run")
            rep = purge(cfg, sudo=sudo, lift_entries=args)
            free = ("free %d -> %d bytes" % (rep["df_before"], rep["df_after"])
                    if rep["df_before"] is not None and rep["df_after"] is not None
                    else "drive not mounted, only the Mac staging looked at")
            print("purged %d, skipped %d; %s%s" % (
                len(rep["purged"]), len(rep["skipped"]), free,
                "; STOPPED: " + rep["stopped"] if rep["stopped"] else ""))
            for e, why in rep["skipped"]:
                print("  skipped %s: %s" % (e, why))
            return 0 if not rep["stopped"] else 1
        if cmd == "scrub" and not args:
            rep = scrub(cfg)
            print("scrub: ok %d, rewritten %d, damaged %d, missing %d, waiting %d, later %d" % tuple(
                len(rep[k]) for k in ("ok", "rewritten", "damaged", "missing", "waiting", "later")))
            for k in ("rewritten", "damaged", "waiting"):
                for p, why in rep[k]:
                    print("%-9s %s: %s" % (k, p, why))
            for p in rep["missing"]:
                print("missing   %s" % p)
            return 0 if not (rep["damaged"] or rep["missing"]) else 1
        if cmd == "lease-extend" and len(args) == 2:
            new = lease_extend(cfg, args[0], args[1])
            print("lease of %s runs until %s" % (args[0], time.strftime("%Y-%m-%d %H:%M", time.localtime(new))))
            return 0
        if cmd == "accept" and len(args) == 2 and args[0] == "--list-tested":
            if os.path.lexists(args[1]):
                raise Refused("%s exists; nothing is overwritten" % args[1])
            text = accept_candidates(cfg)
            with open(args[1], "x") as f:
                f.write(text)
            print("wrote %d lines, sha256 %s; read it, then: sudo custody.py accept %s"
                  % (text.count("\n"), sha256_bytes(text.encode()), args[1]))
            return 0
        if cmd == "accept" and len(args) == 1:
            n, sha = accept_list(cfg, args[0], sudo)
            print("ACCEPTED %d lines from list %s (root-recorded)" % (n, sha))
            return 0
        if cmd == "keep-release" and len(args) == 1:
            keep_release(cfg, args[0])
            print("KEEP lease removed: %s" % args[0])
            return 0
        if cmd == "recipe-test" and len(args) == 2:
            print("RECIPE MATCHES manifest %s" % recipe_test(cfg, args[0], args[1]))
            return 0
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
