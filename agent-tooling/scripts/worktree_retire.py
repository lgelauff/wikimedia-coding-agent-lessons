#!/usr/bin/python3 -I
"""Remove a worktree after checks, keeping its notes (storage policy v5, M6; Annex C step 7b; T14).

Usage:
  worktree_retire.py WORKTREE --by DIRECTOR

The owning director decides (T14); the run is by someone other than the worktree's own session,
so a run from inside the worktree is refused. In order, any refusal keeps the worktree:
  1. it is a linked worktree under <main>/.claude/worktrees/;
  2. no KEEP lease in it (a `KEEP` file anywhere in it) and no `git worktree lock`;
  3. no receipts waiting in the main checkout's `.claude/receipts/` (D41), none in the worktree;
  4. no nested repository or `.claude/worktrees/` folder inside its `.claude/` (V1-A1), no
     ignored leftover outside `.claude/` (dependency caches excepted), and no marked scratch
     whose lease has not expired or loose file in it (S1b);
  5. its `.claude/` notes (files not equal to main's at the same path, scratch left out) are at
     most 50 MB; more is data, which moves through custody.py first;
  6. `pre_archive_check.py --whole-tree` says PASS (exit 0). FAIL, or "could not check", keeps it;
  7. the notes are copied to ~/agent/notes/<repo>/worktree-notes/<name>/ with SHA256SUMS and  (public-text: ok)
     re-hashed there; the destination never exists beforehand (no overwrite);
  8. `git worktree remove` (no --force). If it refuses, every note it deleted or changed is
     put back from the copy and checked by hash (A5), and the worktree stays.
Every run is logged in ~/agent/notes/<repo>/worktree-notes/retire-log.jsonl.  (public-text: ok)
"""
import csv
import fnmatch
import glob
import hashlib
import json
import base64
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time

MB = 10 ** 6
NOTES_LIMIT = 50 * MB
KEEP_LEASE = "KEEP"
LEASE_FILE = ".custody-lease"
ROOT_MARKER = ".custody-scratch-root"
SLACK = 2.0                      # seconds of clock slack for "created after the lease" (as custody.py)
GIT_HARDENING = ("--no-optional-locks", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                 "-c", "diff.external=", "-c", "core.pager=cat", "-c", "credential.helper=")
HERE = os.path.dirname(os.path.abspath(__file__))
# D53: the tool reads the INSTALLED, root-owned copy, never the repo copy, which agents can write.
# storage_root_install installs the repo copy there with its hash in the manifest.
NEVER_CACHE = "/usr/local/bin/never-cache.json"
# D54: what a venv makes itself (not in any RECORD), npm package files allowed by name, the pyc header.
VENV_OWN = (["pyvenv.cfg"], ["bin", "activate"], ["bin", "activate.csh"], ["bin", "activate.fish"],
            ["bin", "Activate.ps1"])
VENV_PYTHON = re.compile(r"^(bin/python(\d+(\.\d+)?)?|lib64)$")      # symlinks only
NPM_CODE = (".js", ".cjs", ".mjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".map", ".css", ".node", ".wasm")
NPM_META = re.compile(r"^(package\.json|(license|licence|readme|changelog|history|authors|notice)(\.[a-z]+)?|\.npmignore)$", re.I)
REPO_NEVER_CACHE = os.path.join(os.path.dirname(HERE), "settings", "never-cache.json")


class Refused(Exception):
    pass


def run_pre_archive_check(wt):
    r = subprocess.run(["/usr/bin/python3", os.path.join(HERE, "pre_archive_check.py"), "--path", wt,
                        "--whole-tree"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout + r.stderr).strip()


CUSTODY = "/usr/local/bin/custody.py"


def run_trash_cache(path, wt, by):
    """`custody.py trash-cache PATH --worktree W --by NAME` (AST-01, D54): (exit code, its JSON
    line or None, stderr). It moves the cache to the 7-day trash staging; it deletes nothing."""
    r = subprocess.run(["/usr/bin/python3", "-I", CUSTODY, "trash-cache", path, "--worktree", wt, "--by", by],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    info = None
    if r.returncode == 0:
        try:
            info = json.loads(r.stdout.splitlines()[1])
        except (IndexError, ValueError):
            return 1, None, "trash-cache printed no entry line: %s" % r.stdout[-300:]
    return r.returncode, info, r.stderr.strip()


def git_remove(main, wt):
    r = subprocess.run(["git"] + list(GIT_HARDENING[1:]) + ["-C", main, "worktree", "remove", wt],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout + r.stderr).strip()


class Cfg:
    def __init__(self, home, **kw):
        self.home = home
        self.notes_root = os.path.join(home, "agent", "notes")
        self.check = run_pre_archive_check
        self.remover = git_remove
        self.trasher = run_trash_cache
        self.now = time.time
        self.cwd = os.getcwd
        self.register = os.path.join(home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        self.never_cache = NEVER_CACHE
        self.never_owner = 0
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Cfg field %s" % k)
            setattr(self, k, v)


def under(path, top):
    path, top = os.path.normpath(path), os.path.normpath(top)
    return path == top or path.startswith(top.rstrip("/") + "/")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def git_out(top, *args):
    r = subprocess.run(["git"] + list(GIT_HARDENING) + ["-C", top] + list(args),
                       capture_output=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise Refused("git %s failed in %s: %s" % (args[0], top, r.stderr.decode(errors="replace").strip()))
    return r.stdout.decode("utf-8", "surrogateescape")


def main_of(wt):
    p = os.path.join(wt, ".git")
    if not os.path.isfile(p):
        raise Refused("%s is not a linked worktree (no .git file)" % wt)
    with open(p) as f:
        line = f.readline().strip()
    gitdir = os.path.normpath(os.path.join(wt, line[len("gitdir:"):].strip())) if line.startswith("gitdir:") else ""
    marker = os.sep + os.path.join(".git", "worktrees") + os.sep
    if marker not in gitdir + os.sep:
        raise Refused("%s: .git file does not point into a main checkout" % wt)
    main = gitdir.split(marker)[0]
    if os.path.dirname(wt) != os.path.join(main, ".claude", "worktrees"):
        raise Refused("%s is not under %s/.claude/worktrees/" % (wt, main))
    return main


def keep_lease(wt):
    for d, dirs, files in os.walk(wt):
        if KEEP_LEASE in files or KEEP_LEASE in dirs:
            return os.path.join(d, KEEP_LEASE)
    return None


def git_locked(main, wt):
    block = None
    for line in git_out(main, "worktree", "list", "--porcelain").splitlines() + [""]:
        if line.startswith("worktree "):
            block = os.path.realpath(line[len("worktree "):])
        elif line.startswith("locked") and block == wt:
            return line
    return None


def waiting_receipts(folder):
    try:
        return sorted(n for n in os.listdir(folder) if not n.startswith("."))
    except OSError:
        return []


def load_never(path, owner=0):
    """The never-cache list (D53), from the installed copy: a regular file owned by `owner` (root)
    and closed to group and others. Anything else refuses, so the retire keeps the worktree."""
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


def register_paths(cfg):
    """Paths of live register rows. An unreadable register keeps every worktree (fails closed)."""
    try:
        with open(cfg.register, newline="") as f:
            return [r["path"] for r in csv.DictReader(f, delimiter="\t")
                    if r.get("status") != "removed" and os.path.isabs(r.get("path") or "")]
    except FileNotFoundError:
        return []
    except (OSError, KeyError, ValueError, csv.Error) as e:
        raise Refused("register %s not readable (%s): every leftover counts" % (cfg.register, e))


def checkout_row(wt, row_path):
    """True for a register row whose path is the main checkout that WT belongs to. Such a row is
    about folders of that checkout (it names them in its text), not about the other checkouts
    that happen to lie inside it under .claude/worktrees/. Without this, one row at a repository
    root kept every worktree of that repository for its *.pyc files (2026-12-19)."""
    main, sep, _ = os.path.realpath(wt).rpartition("/.claude/worktrees/")
    return bool(sep) and os.path.realpath(row_path) == main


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
    such caches to the trash and the daily report flags data-looking content."""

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


def ignored_files(wt):
    out = git_out(wt, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    return [rel for rel in out.split("\0") if rel and not rel.startswith(".claude/")]


def cache_roots(wt):
    """The cache folders that hold the worktree's accounted ignored files: a top-level venv, the
    first node_modules on a path, or a __pycache__; a root inside another root is left out."""
    caches, roots = Caches(wt), set()
    for rel in ignored_files(wt):
        if not caches.accounted(rel):
            continue
        parts = rel.split("/")
        if parts[0] in (".venv", "venv"):
            roots.add(parts[0])
        elif "node_modules" in parts[:-1]:
            roots.add("/".join(parts[:parts.index("node_modules") + 1]))
        elif len(parts) >= 2 and parts[-2] == "__pycache__":
            roots.add("/".join(parts[:-1]))
    return sorted(r for r in roots if not any(r != o and under(r, o) for o in roots))


def trash_caches(cfg, wt, by, repo):
    """D54 part 2: each cache folder goes to the 7-day trash through custody.py trash-cache; retire
    deletes none itself. A refusal stops the retire; caches already trashed stay in the trash, where
    `custody.py restore ENTRY` gives them back."""
    done = []
    for root in cache_roots(wt):
        code, info, err = cfg.trasher(os.path.join(wt, root), wt, by)
        if code != 0:
            raise Refused("trash-cache refused %s (exit %d): %s; the worktree is kept%s" % (
                root, code, err[-300:], "; already in the trash: %s" % [d["entry"] for d in done] if done else ""))
        log(cfg, repo, event="cache-trashed", worktree=wt, cache=root, entry=info.get("entry"),
            where=info.get("where"), bytes=info.get("bytes"), flags=info.get("flags"), by=by)
        done.append(info)
    return done


def leftovers(cfg, wt):
    """{path: reason} for every ignored file outside .claude/ that keeps the worktree: a file on the
    never-cache list, or one no package record accounts for (V4-W1, R4; Lodewijk, 2026-12-08)."""
    never, caches = load_never(cfg.never_cache, cfg.never_owner), Caches(wt)
    regs = [r for r in register_paths(cfg) if not checkout_row(wt, r)]
    left = {}
    for rel in ignored_files(wt):
        acc = caches.accounted(rel)
        why = never_reason(wt, rel, never, regs, package_content=acc in ("record", "npm-meta"))
        if why is None and not acc:
            why = ("data type, not covered by a package record" if rel.lower().endswith(never["data_types"])
                   else "not accounted for by a package record")
        if why:
            left[rel] = why
    return left


def nested_repos(wt):
    """Nested repositories and worktree folders inside the worktree's .claude/ (V1-A1): the notes
    copy skips them and `git worktree remove` would delete them with the worktree."""
    top = os.path.join(wt, ".claude")
    out = []
    for d, dirs, files in os.walk(top):
        for x in list(dirs) + list(files):
            p = os.path.join(d, x)
            if x == ".git":
                out.append(d)
            elif x == "worktrees" and d == top and os.path.isdir(p) and os.listdir(p):
                out.append(p)
        dirs[:] = [x for x in dirs if x != ".git"]
    return sorted(set(out))


def live_scratch(cfg, wt):
    """Jobs in the worktree's marked scratch whose lease has not expired, is unreadable, or was
    added to a folder older than itself (V4-W2)."""
    scratch = os.path.join(wt, ".claude", "scratch")
    if not os.path.isdir(scratch):
        return []
    out = []
    for n in sorted(os.listdir(scratch)):
        job = os.path.join(scratch, n)
        if n == ROOT_MARKER:
            continue
        if not os.path.isdir(job) or os.path.islink(job):
            out.append(job + " (loose file, no lease)")
            continue
        try:
            with open(os.path.join(job, LEASE_FILE)) as f:
                lease = json.load(f)
            expires = float(lease["expires"])
        except (OSError, ValueError, KeyError, TypeError):
            out.append(job + " (no readable lease)")
            continue
        if cfg.now() < expires:
            out.append(job)
            continue
        created = lease_created(job)
        old = older_than(job, created - SLACK)
        if old:
            out.append(job + " (%s is older than its lease: not temporary, the director decides)" % old)
    return out


def lease_created(job):
    """The lease file's ctime: the system sets it and an agent cannot set it back. Never the
    "created" value written inside the file (V4 re-check R2), nor the birth time, which follows a
    backdated mtime on APFS."""
    return os.lstat(os.path.join(job, LEASE_FILE)).st_ctime


def older_than(job, created):
    """The first entry in the job folder born before the lease was written (V4-W2; the same rule
    as custody.py gate_temporary). Birth time follows a backdated mtime on APFS, so the earlier
    of the two counts."""
    for d, dirs, files in os.walk(job, followlinks=False):
        for n in [""] + dirs + files:
            if n == LEASE_FILE and d == job:
                continue
            q = os.path.join(d, n) if n else d
            st = os.lstat(q)
            if min(getattr(st, "st_birthtime", st.st_mtime), st.st_mtime) < created:
                return q
    return None


def notes_of(main, wt):
    """{rel: sha256} of files under the worktree's .claude/ that are not main's at the same path;
    scratch and nested worktrees left out."""
    top = os.path.join(wt, ".claude")
    notes = {}
    for d, dirs, files in os.walk(top):
        rel_d = os.path.relpath(d, top)
        if rel_d == ".":
            dirs[:] = [x for x in dirs if x not in ("scratch", "worktrees")]
        dirs[:] = [x for x in dirs if not os.path.lexists(os.path.join(d, x, ".git"))]
        for n in files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode):
                raise Refused("not a plain file in the notes: %s" % p)
            rel = os.path.normpath(os.path.join(rel_d, n))
            sha = sha256_file(p)
            m = os.path.join(main, ".claude", rel)
            if os.path.isfile(m) and not os.path.islink(m) and os.path.getsize(m) == st.st_size \
                    and sha256_file(m) == sha:
                continue
            notes[rel] = sha
    return notes


def copy_notes(wt, notes, dest):
    if os.path.lexists(dest):
        raise Refused("notes destination exists, never overwritten: %s" % dest)
    os.makedirs(dest)
    for rel, sha in sorted(notes.items()):
        src, dst = os.path.join(wt, ".claude", rel), os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
        if sha256_file(dst) != sha:
            raise Refused("note copy does not hash equal: %s" % dst)
    with open(os.path.join(dest, "SHA256SUMS"), "w") as f:
        for rel, sha in sorted(notes.items()):
            f.write("%s  %s\n" % (sha, rel))


def restore_notes(wt, notes, dest):
    """Put back every note the failed removal deleted or changed; check each by hash."""
    restored, bad = [], []
    for rel, sha in sorted(notes.items()):
        p = os.path.join(wt, ".claude", rel)
        if os.path.isfile(p) and sha256_file(p) == sha:
            continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        shutil.copyfile(os.path.join(dest, rel), p)
        (restored if sha256_file(p) == sha else bad).append(rel)
    return restored, bad


def log(cfg, repo, **kw):
    p = os.path.join(cfg.notes_root, repo, "worktree-notes", "retire-log.jsonl")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(dict(kw, time=time.strftime("%Y-%m-%d %H:%M:%S",
                                                       time.localtime(cfg.now()))), sort_keys=True) + "\n")


def retire(cfg, wt, by):
    if not by:
        raise Refused("--by DIRECTOR is required: the owning director decides (T14)")
    wt = os.path.normpath(os.path.abspath(wt))
    if os.path.realpath(wt) != wt:
        raise Refused("%s is or passes through a symlink" % wt)
    main = main_of(wt)
    repo = os.path.basename(main)
    try:
        if under(os.path.realpath(cfg.cwd()), wt):
            raise Refused("run from inside the worktree: the check is by someone other than its own session (T14)")
        k = keep_lease(wt)
        if k:
            raise Refused("KEEP lease: %s" % k)
        lock = git_locked(main, wt)
        if lock:
            raise Refused("git worktree lock: %s" % lock)
        rc = waiting_receipts(os.path.join(main, ".claude", "receipts")) + \
            waiting_receipts(os.path.join(wt, ".claude", "receipts"))
        if rc:
            raise Refused("receipts wait for ingest: %s" % ", ".join(rc[:5]))
        nested = nested_repos(wt)
        if nested:
            raise Refused("nested repository or worktrees folder inside .claude/ keeps the worktree: %s"
                          % ", ".join(nested[:5]))
        left = leftovers(cfg, wt)
        if left:
            raise Refused("ignored leftover keeps the worktree: %s" % "; ".join(
                "%s (%s)" % (k, left[k]) for k in sorted(left)[:5]))
        live = live_scratch(cfg, wt)
        if live:
            raise Refused("scratch with an unexpired lease, or a lease that does not hold: %s" % ", ".join(live[:5]))
        notes = notes_of(main, wt)
        size = sum(os.path.getsize(os.path.join(wt, ".claude", r)) for r in notes)
        if size > NOTES_LIMIT:
            raise Refused(".claude/ holds %d bytes of its own: data, not notes; move it with custody.py first" % size)
        code, text = cfg.check(wt)
        if code != 0:
            raise Refused("pre_archive_check.py --whole-tree did not PASS (exit %d): %s" % (code, text[-500:]))
        dest = os.path.join(cfg.notes_root, repo, "worktree-notes", os.path.basename(wt))
        trashed = trash_caches(cfg, wt, by, repo)
        rest = ignored_files(wt)
        if rest:
            raise Refused("ignored files remain after the caches went to the trash, so git would delete "
                          "them: %s" % ", ".join(rest[:5]))
        copy_notes(wt, notes, dest)
        code, text = cfg.remover(main, wt)
        if code != 0 or os.path.lexists(wt):
            restored, bad = restore_notes(wt, notes, dest)
            log(cfg, repo, event="remove-refused", worktree=wt, by=by, notes=dest, restored=restored, bad=bad)
            raise Refused("git worktree remove refused (%s); worktree kept; %d notes restored%s"
                          % (text[-300:], len(restored), "; NOT restored: %s" % bad if bad else ""))
    except Refused as e:
        log(cfg, repo, event="refused", worktree=wt, by=by, why=str(e))
        raise
    log(cfg, repo, event="removed", worktree=wt, by=by, notes=dest, files=len(notes))
    return dest, notes


def account_home():
    """The caller's home from the account database, not $HOME (D54: the register is found there)."""
    return pwd.getpwuid(os.getuid()).pw_dir


def main(argv):
    if len(argv) != 3 or argv[1] != "--by":
        print(__doc__)
        return 2
    try:
        dest, notes = retire(Cfg(account_home()), argv[0], argv[2])
    except Refused as e:
        print("worktree_retire: REFUSED: %s" % e, file=sys.stderr)
        return 1
    print("REMOVED %s; %d notes kept in %s" % (argv[0], len(notes), dest))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
