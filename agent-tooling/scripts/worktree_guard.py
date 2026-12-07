#!/usr/bin/python3 -I
"""Worktree guard: report ignored data in checkouts and worktrees (storage policy v5, M6;
Annex C step 7). Reads only; writes nothing but its own baseline of each worktree's .claude/.

Usage:
  worktree_guard.py report          every repo under the repo parents, its worktrees, marked
                                    scratch, and the data root; exit 1 when anything is found
  worktree_guard.py session [PATH]  the checkout holding PATH (default: the working folder), for
                                    SessionStart; prints findings, always exits 0

What it reports:
- ignored files over 50 MB in a checkout or worktree, leaving out dependency caches and marked
  scratch (`.claude/scratch/` holding the root marker `.custody-scratch-root`);
- marked scratch, counted: over 1 GiB per session, over 5 GiB in total on the home disk
  (worktree scratch plus `~/agent/scratch`);  (public-text: ok)
- F5, the app's silent copy: in a worktree, a file under `.claude/` whose bytes equal main's file
  at the same path is a copy of main (a T8 duplicate, the director removes it), not the
  worktree's own data. A file the worktree had at the last run whose bytes now equal main's is
  reported OVERWRITTEN: the app's pool reuse replaced the worktree's own version;
- a worktree holding its own ignored files outside marked scratch: not to be reused (P013);
- folders in the data root `~/agent/data/<repo>/` with no register row, and in-progress folders  (public-text: ok)
  with their age.

The baseline (path, size, mtime, sha256 of each worktree's own `.claude/` files) is kept in
`~/agent/notes/data-locations/worktree-guard/`. Without a baseline an overwrite cannot be seen;  (public-text: ok)
the copy of main still is. Stdlib only; git runs with the repo's command-running config off.
"""
import csv
import fnmatch
import hashlib
import json
import os
import stat
import subprocess
import sys
import time

MB = 10 ** 6
GIB = 1 << 30
WORKTREE_LIMIT = 50 * MB         # M6
SESSION_SCRATCH = 1 * GIB        # T15, D23
TOTAL_SCRATCH = 5 * GIB          # T15, D23
SESSION_HASH_BUDGET = 32 * MB    # session start hashes at most this much (V1-A11); the daily run hashes all
ROOT_MARKER = ".custody-scratch-root"
IN_PROGRESS = "_in-progress"
CLAUDE_REL = ".claude/"
SCRATCH_REL = ".claude/scratch/"
WORKTREES_REL = ".claude/worktrees/"
DEP_CACHE_DIRS = ("uv-cache", ".venv", "venv*", "node_modules", "__pycache__")
REGISTER_COLUMNS = ["dataset_id", "project", "owner", "what", "class", "location", "path", "bytes",
                    "sha256_manifest", "verified_at", "verified_how", "keep_register", "rebuild",
                    "status", "updated_at", "updated_by", "note"]
GIT_HARDENING = ("--no-optional-locks", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                 "-c", "diff.external=", "-c", "core.pager=cat", "-c", "credential.helper=")


class Cfg:
    def __init__(self, home, **kw):
        notes = os.path.join(home, "agent", "notes", "data-locations")
        self.home = home
        self.repo_parents = [os.path.join(home, p) for p in ("dev", "GitHub",
                                                              os.path.join("Documents", "GitHub"))]
        self.data_root = os.path.join(home, "agent", "data")
        self.mac_scratch = os.path.join(home, "agent", "scratch")
        self.register = os.path.join(notes, "DATA-LOCATIONS.tsv")
        self.state = os.path.join(notes, "worktree-guard")
        self.now = time.time
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Cfg field %s" % k)
            setattr(self, k, v)


def under(path, top):
    path, top = os.path.normpath(path), os.path.normpath(top)
    return path == top or path.startswith(top.rstrip("/") + "/")


def human(n):
    for unit, size in (("GiB", GIB), ("MB", MB)):
        if n >= size:
            return "%.1f %s" % (n / size, unit)
    return "%d bytes" % n


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def dep_cache(rel):
    return any(fnmatch.fnmatchcase(part, p) for part in rel.split("/")[:-1] for p in DEP_CACHE_DIRS)


def ignored_files(top):
    r = subprocess.run(["git"] + list(GIT_HARDENING) + ["-C", top, "ls-files", "--others", "--ignored",
                                                        "--exclude-standard", "-z"],
                       capture_output=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError("git ls-files failed in %s: %s" % (top, r.stderr.decode(errors="replace").strip()))
    return [e for e in r.stdout.decode("utf-8", "surrogateescape").split("\0") if e and not e.endswith("/")]


def main_of(top):
    """The main checkout of a linked worktree, from its .git file; None if not a worktree."""
    p = os.path.join(top, ".git")
    if not os.path.isfile(p):
        return None
    with open(p) as f:
        line = f.readline().strip()
    if not line.startswith("gitdir:"):
        return None
    gitdir = os.path.normpath(os.path.join(top, line[len("gitdir:"):].strip()))
    marker = os.sep + os.path.join(".git", "worktrees") + os.sep
    if marker not in gitdir + os.sep:
        return None
    return gitdir.split(marker)[0]


def state_path(cfg, top):
    return os.path.join(cfg.state, hashlib.sha256(top.encode()).hexdigest()[:24] + ".json")


def load_state(cfg, top):
    try:
        with open(state_path(cfg, top)) as f:
            data = json.load(f)
        return data.get("files", {}), data.get("main", {})
    except (OSError, ValueError):
        return {}, {}


def save_state(cfg, top, files, main_cache):
    os.makedirs(cfg.state, exist_ok=True)
    p = state_path(cfg, top)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"path": top, "time": cfg.now(), "files": files, "main": main_cache}, f, sort_keys=True)
    os.replace(tmp, p)


class Hasher:
    def __init__(self, budget):
        self.left = budget
        self.short = False

    def sha(self, path, size):
        if self.left is not None:
            if size > self.left:
                self.short = True
                return None
            self.left -= size
        return sha256_file(path)


def main_hash(main, rel, size, cache, new_cache, hasher):
    """sha256 of main's file at the same path, or None when absent or of another size."""
    p = os.path.join(main, rel)
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        return None
    old = cache.get(rel)
    sha = old[2] if old and old[0] == size and old[1] == st.st_mtime_ns else hasher.sha(p, size)
    if sha is not None:
        new_cache[rel] = [size, st.st_mtime_ns, sha]
    return sha


def scan_checkout(cfg, top, hash_budget=None):
    top = os.path.realpath(top)
    is_main = os.path.isdir(os.path.join(top, ".git"))
    main = top if is_main else main_of(top)
    rep = {"path": top, "main": main, "own_bytes": 0, "copy_of_main": [], "copy_of_main_bytes": 0,
           "overwritten": [], "scratch_bytes": 0, "own_outside_scratch": [], "findings": [],
           "over_limit": False, "partial": False}
    scratch_marked = os.path.isfile(os.path.join(top, SCRATCH_REL, ROOT_MARKER))
    base, main_cache = ({}, {}) if is_main else load_state(cfg, top)
    files, new_main = {}, {}
    hasher = Hasher(hash_budget)
    for rel in ignored_files(top):
        # Real worktrees under .claude/worktrees/ are nested repositories, which git does not
        # list; a leftover folder there without .git is main's data and is counted.
        if dep_cache(rel):
            continue
        full = os.path.join(top, rel)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        size = st.st_size
        if scratch_marked and rel.startswith(SCRATCH_REL):
            rep["scratch_bytes"] += size
            continue
        sha = main_sha = None
        if main and not is_main and rel.startswith(CLAUDE_REL):
            old = base.get(rel)
            sha = old[2] if old and old[0] == size and old[1] == st.st_mtime_ns else hasher.sha(full, size)
            if sha is not None:
                files[rel] = [size, st.st_mtime_ns, sha]
                main_sha = main_hash(main, rel, size, main_cache, new_main, hasher)
            if old and old[2] != sha and sha == main_sha:
                rep["overwritten"].append(rel)
                rep["findings"].append(
                    "OVERWRITTEN (F5 pool reuse): %s now equals main's file; the worktree's own "
                    "version (sha256 %s, %d bytes) is gone from %s" % (rel, old[2][:16], old[0], top))
        if main_sha is not None and main_sha == sha:
            rep["copy_of_main"].append(rel)
            rep["copy_of_main_bytes"] += size
            continue
        rep["own_bytes"] += size
        rep["own_outside_scratch"].append(rel)
    rep["partial"] = hasher.short
    if not is_main and main:
        save_state(cfg, top, files, new_main)
    rep["over_limit"] = rep["own_bytes"] + rep["copy_of_main_bytes"] > WORKTREE_LIMIT
    if rep["over_limit"]:
        rep["findings"].append("ignored data %s in %s outside marked scratch and dependency caches "
                               "(limit 50 MB; of it %s a copy of main)" % (
                                   human(rep["own_bytes"] + rep["copy_of_main_bytes"]), top,
                                   human(rep["copy_of_main_bytes"])))
    if rep["copy_of_main"]:
        rep["findings"].append("copy of main's .claude/ (F5): %d files, %s in %s; a T8 duplicate, "
                               "its director removes it" % (len(rep["copy_of_main"]),
                                                            human(rep["copy_of_main_bytes"]), top))
    if rep["scratch_bytes"] > SESSION_SCRATCH:
        rep["findings"].append("scratch over 1 GiB: %s in %s" % (human(rep["scratch_bytes"]),
                                                                os.path.join(top, SCRATCH_REL)))
    if not is_main and rep["own_outside_scratch"]:
        rep["findings"].append("%s holds %d own ignored files outside marked scratch: not to be "
                               "reused (P013)" % (top, len(rep["own_outside_scratch"])))
    if rep["partial"]:
        rep["findings"].append("not all of %s was hashed at session start; the daily report "
                               "checks the rest" % top)
    return rep


def scan_worktree(cfg, wt, hash_budget=None):
    return scan_checkout(cfg, wt, hash_budget)


def tree_bytes(top):
    total = 0
    for d, dirs, files in os.walk(top):
        for n in files:
            try:
                st = os.lstat(os.path.join(d, n))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def read_register(cfg):
    try:
        with open(cfg.register, newline="") as f:
            return list(csv.DictReader(f, delimiter="\t"))
    except OSError:
        return None


def data_root_check(cfg, rep):
    rows = read_register(cfg)
    if rows is None:
        rep["findings"].append("register not readable at %s: every data-root folder is listed" % cfg.register)
        rows = []
    paths = [r.get("path") or "" for r in rows if r.get("status") != "removed"]
    paths = [p for p in paths if os.path.isabs(p)]
    try:
        repos = sorted(os.listdir(cfg.data_root))
    except OSError:
        return
    for repo in repos:
        rdir = os.path.join(cfg.data_root, repo)
        if not os.path.isdir(rdir) or os.path.islink(rdir):
            continue
        for name in sorted(os.listdir(rdir)):
            folder = os.path.join(rdir, name)
            if name == IN_PROGRESS and os.path.isdir(folder):
                for job in sorted(os.listdir(folder)):
                    jp = os.path.join(folder, job)
                    age = (cfg.now() - os.lstat(jp).st_mtime) / 86400
                    rep["in_progress"].append(jp)
                    rep["findings"].append("in progress: %s (%.1f days)" % (jp, age))
                continue
            if not any(under(p, folder) or under(folder, p) for p in paths):
                rep["unregistered"].append(folder)
                rep["findings"].append("unregistered in the data root: %s" % folder)


def checkouts(cfg):
    for parent in cfg.repo_parents:
        try:
            names = sorted(os.listdir(parent))
        except OSError:
            continue
        for n in names:
            repo = os.path.join(parent, n)
            if not os.path.isdir(os.path.join(repo, ".git")):
                continue
            yield repo, True
            wdir = os.path.join(repo, ".claude", "worktrees")
            try:
                wts = sorted(os.listdir(wdir))
            except OSError:
                continue
            for w in wts:
                if os.path.isfile(os.path.join(wdir, w, ".git")):
                    yield os.path.join(wdir, w), False


def report(cfg):
    rep = {"findings": [], "scratch_total": 0, "unregistered": [], "in_progress": [], "checkouts": []}
    for top, _ in checkouts(cfg):
        try:
            r = scan_checkout(cfg, top)
        except (RuntimeError, OSError) as e:
            rep["findings"].append("could not check %s: %s" % (top, e))
            continue
        rep["checkouts"].append(r)
        rep["scratch_total"] += r["scratch_bytes"]
        rep["findings"] += r["findings"]
    if os.path.isfile(os.path.join(cfg.mac_scratch, ROOT_MARKER)):
        rep["scratch_total"] += tree_bytes(cfg.mac_scratch)
    total = rep["scratch_total"]
    if total > TOTAL_SCRATCH:
        rep["findings"].append("home-disk scratch %s over the 5 GiB total (T15)" % human(total))
    data_root_check(cfg, rep)
    return rep


def checkout_of(path):
    d = os.path.realpath(path)
    while True:
        if os.path.lexists(os.path.join(d, ".git")):
            return d
        if d == os.path.dirname(d):
            return None
        d = os.path.dirname(d)


def main(argv):
    if not argv or argv[0] in ("-h", "--help") or argv[0] not in ("report", "session"):
        print(__doc__)
        return 2
    home = os.path.expanduser("~")
    cfg = Cfg(home)
    if argv[0] == "session":
        try:
            top = checkout_of(argv[1] if len(argv) > 1 else os.getcwd())
            if top:
                for line in scan_checkout(cfg, top, SESSION_HASH_BUDGET)["findings"]:
                    print("worktree_guard: " + line)
        except Exception as e:   # never fail a session start
            print("worktree_guard: could not check: %s" % e)
        return 0
    rep = report(cfg)
    for line in rep["findings"]:
        print(line)
    print("scratch on the home disk: %s" % human(rep["scratch_total"]))
    return 1 if rep["findings"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
