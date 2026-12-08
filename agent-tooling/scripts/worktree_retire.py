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
VENV_DIRS = ("bin", "lib", "lib64", "include", "share")
# Never a dependency cache, whatever folder holds it (V4 re-check R4). A real venv that ships such
# files (a package's sample data) keeps the worktree: remove the venv first, which the hook allows.
DATA_EXT = (".csv", ".tsv", ".parquet", ".feather", ".arrow", ".pkl", ".pickle", ".jsonl", ".ndjson",
            ".xlsx", ".xls", ".sqlite", ".sqlite3", ".db", ".h5", ".hdf5", ".npz", ".npy", ".zst", ".bz2",
            ".xz", ".gz", ".zip", ".tar", ".dta", ".sav", ".rds", ".rdata", ".mat", ".nc", ".pt", ".ckpt",
            ".safetensors")
SLACK = 2.0                      # seconds of clock slack for "created after the lease" (as custody.py)
GIT_HARDENING = ("--no-optional-locks", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                 "-c", "diff.external=", "-c", "core.pager=cat", "-c", "credential.helper=")
HERE = os.path.dirname(os.path.abspath(__file__))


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


def dep_cache(wt, rel):
    """A file a dependency tool made and can make again. A marker file is only a hint, since an agent
    can write one (V4 re-check R4), so a file with a data extension is never a cache, and the cache
    must have its tool's own layout: a .pyc directly in __pycache__/; a file under bin/, lib/,
    include/ or share/ of a top-level .venv/ or venv/ whose pyvenv.cfg names a home (and that file); a file inside a
    package folder of node_modules/ that holds its own package.json, with a package.json beside
    node_modules/; anything in a top-level uv-cache/ holding CACHEDIR.TAG."""
    if rel.lower().endswith(DATA_EXT):
        return False
    parts = rel.split("/")
    if len(parts) >= 2 and parts[-2] == "__pycache__" and parts[-1].endswith((".pyc", ".pyo")):
        return True
    if parts[0] in (".venv", "venv") and (parts[1:] == ["pyvenv.cfg"] or (len(parts) >= 3 and parts[1] in VENV_DIRS)):
        try:
            with open(os.path.join(wt, parts[0], "pyvenv.cfg")) as f:
                return any(line.split("=")[0].strip() == "home" for line in f)
        except (OSError, UnicodeDecodeError):
            return False
    if len(parts) >= 2 and parts[0] == "uv-cache" and os.path.isfile(os.path.join(wt, "uv-cache", "CACHEDIR.TAG")):
        return True
    if "node_modules" in parts[:-1]:
        i = parts.index("node_modules")
        pkg = parts[:i + 3] if i + 1 < len(parts) and parts[i + 1].startswith("@") else parts[:i + 2]
        return (len(parts) > len(pkg) and os.path.isfile(os.path.join(wt, *(pkg + ["package.json"])))
                and os.path.isfile(os.path.join(wt, *(parts[:i] + ["package.json"]))))
    return False


def leftovers(wt):
    out = git_out(wt, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    return [e for e in out.split("\0") if e and not e.startswith(".claude/") and not dep_cache(wt, e)]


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
        left = leftovers(wt)
        if left:
            raise Refused("ignored leftover keeps the worktree: %s" % ", ".join(left[:5]))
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
