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
import os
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
REPO_NEVER_CACHE = os.path.join(os.path.dirname(HERE), "settings", "never-cache.json")


class Refused(Exception):
    pass


def run_pre_archive_check(wt):
    r = subprocess.run(["/usr/bin/python3", os.path.join(HERE, "pre_archive_check.py"), "--path", wt,
                        "--whole-tree"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout + r.stderr).strip()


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


def never_reason(wt, rel, never, regs):
    """Why rel is never a dependency cache, or None. Checked first (Lodewijk, 2026-12-08)."""
    parts = rel.split("/")
    for d in parts[:-1]:
        for pat in never["folders"]:
            if fnmatch.fnmatchcase(d, pat):
                return "never-cache folder %s" % d
    if rel.lower().endswith(never["types"]):
        return "never-cache file type"
    full = os.path.join(wt, rel)
    try:
        if os.lstat(full).st_size > never["max_file_bytes"]:
            return "a file over %d MB" % (never["max_file_bytes"] // MB)
    except OSError:
        pass
    for r in regs:
        if under(full, r):
            return "a live register row covers it: %s" % r
    return None


class Caches:
    """Package records of the worktree's dependency caches. A file is a cache file only when its
    tool accounts for it: a Python venv's dist-info RECORD (or bin/, or a .pyc in __pycache__),
    node_modules' .package-lock.json, or a .pyc in __pycache__. A marker alone proves nothing."""

    def __init__(self, wt):
        self.wt, self._records, self._locks = wt, {}, {}

    def records(self, venv):
        if venv not in self._records:
            listed = set()
            top = os.path.join(self.wt, venv)
            for rec in glob.glob(os.path.join(top, "lib*", "python*", "site-packages", "*.dist-info", "RECORD")):
                if os.path.islink(rec):
                    continue
                sp = os.path.dirname(os.path.dirname(rec))
                try:
                    with open(rec, newline="") as f:
                        for row in csv.reader(f):
                            if row:
                                listed.add(os.path.relpath(os.path.normpath(os.path.join(sp, row[0])), self.wt))
                except (OSError, UnicodeDecodeError, csv.Error):
                    continue
            self._records[venv] = listed
        return self._records[venv]

    def lock(self, nm):
        if nm not in self._locks:
            try:
                with open(os.path.join(self.wt, nm, ".package-lock.json")) as f:
                    self._locks[nm] = set(json.load(f).get("packages", {}))
            except (OSError, ValueError, AttributeError):
                self._locks[nm] = set()
        return self._locks[nm]

    def accounted(self, rel):
        parts = rel.split("/")
        if len(parts) >= 2 and parts[-2] == "__pycache__":
            return parts[-1].endswith(".pyc")
        if parts[0] in (".venv", "venv") and len(parts) >= 2:
            if rel in self.records(parts[0]):
                return True
            if parts[1:] == ["pyvenv.cfg"] or parts[1] == "bin":
                return bool(self.records(parts[0]))      # a venv with no package record is no venv
            return False
        if "node_modules" in parts[:-1]:
            i = parts.index("node_modules")
            nm = "/".join(parts[:i + 1])
            rest = parts[i + 1:]
            if rest == [".package-lock.json"] or rest[0] == ".bin":
                return bool(self.lock(nm))
            entry = "/".join(rest[:2]) if rest[0].startswith("@") else rest[0]
            return len(rest) > (2 if rest[0].startswith("@") else 1) and "node_modules/" + entry in self.lock(nm)
        return False


def leftovers(cfg, wt):
    """{path: reason} for every ignored file outside .claude/ that keeps the worktree: a file on the
    never-cache list, or one no package record accounts for (V4-W1, R4; Lodewijk, 2026-12-08)."""
    out = git_out(wt, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    never, regs, caches = load_never(cfg.never_cache, cfg.never_owner), register_paths(cfg), Caches(wt)
    left = {}
    for rel in out.split("\0"):
        if not rel or rel.startswith(".claude/"):
            continue
        why = never_reason(wt, rel, never, regs)
        if why is None and not caches.accounted(rel):
            why = "not accounted for by a package record"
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


def main(argv):
    if len(argv) != 3 or argv[1] != "--by":
        print(__doc__)
        return 2
    try:
        dest, notes = retire(Cfg(os.path.expanduser("~")), argv[0], argv[2])
    except Refused as e:
        print("worktree_retire: REFUSED: %s" % e, file=sys.stderr)
        return 1
    print("REMOVED %s; %d notes kept in %s" % (argv[0], len(notes), dest))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
