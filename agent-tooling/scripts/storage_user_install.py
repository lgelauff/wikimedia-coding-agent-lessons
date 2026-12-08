#!/usr/bin/python3 -I
"""User part of the storage-policy swap (D48; Annex C, "The swap, in two parts").

Usage:
  storage_user_install.py DIGEST

Run once by Lodewijk, as himself (refused as root), after the root part's self-test passed.
DIGEST is the start (at least 12 hex characters) of the frozen manifest's sha256; the script
prints the full hash before it does anything. Then:
  1. it refuses if any staged file's sha256 differs from the manifest (every line, root ones
     too), or if a destination it would replace no longer has the manifest's base_sha256
     (a new file's destination must not exist);
  2. it saves every file it replaces to ~/agent/backups/storage-swap-<time>/ and installs the  (public-text: ok)
     lines whose destination is not in /usr/local/bin/ (same bytes, the manifest's mode);
  3. it runs the user-level self-tests: every manifest destination, root ones included, hashes
     to the manifest; each tool refuses a bare invocation; the delete policy blocks a data
     delete and passes `ls`; the hook ships log-only; `custody.py selftest` as the user;
  4. on any failed self-test it restores the backup by itself, removes the files it created,
     says so, and exits 1: the set goes back to review. Nothing is fixed in place.
  5. on success it prints the sha256 of everything now in place.
It loads no launchd job: the scheduled jobs' plists (the daily report, the trash offload) are
installed, and one start command per plist is printed for Lodewijk to type.
"""
import csv
import hashlib
import io
import os
import pwd
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
BIN = "/usr/local/bin"


class Refused(Exception):
    pass


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_path(p):
    with open(p, "rb") as f:
        return sha256_bytes(f.read())


def run(argv, **kw):
    r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600, **kw)
    return r.returncode, (r.stdout + r.stderr).strip()


def default_selftests(cfg, rows):
    tests = []

    def hashes():
        bad = [r["destination"] for r in rows
               if not os.path.isfile(cfg.dest(r["destination"])) or sha256_path(cfg.dest(r["destination"])) != r["sha256"]]
        return not bad, "not as in the manifest: %s" % bad if bad else "all destinations match"
    tests.append(("hashes in place", hashes))

    def bare():
        bad = []
        for r in rows:
            d = cfg.dest(r["destination"])
            if os.path.dirname(r["destination"]) == BIN and d.endswith(".py"):
                code, out = run(["/usr/bin/python3", d])
                if code != 2:
                    bad.append(d)
        return not bad, "bare invocation not refused: %s" % bad if bad else "bare invocations refused"
    tests.append(("bare invocation", bare))

    def policy():
        pol = os.path.join(REPO, "agent-tooling", "policies", "is_data_delete.py")
        code1, _ = run(["/usr/bin/python3", pol, "--cwd", "/", "rm -rf ~/agent/data"])  # public-text: ok (documented agent hub)
        code2, _ = run(["/usr/bin/python3", pol, "--cwd", "/", "ls -la"])
        return (code1, code2) == (1, 0), "policy exits %d/%d, want 1/0" % (code1, code2)
    tests.append(("delete policy", policy))

    def log_only():
        with open(os.path.join(REPO, "agent-tooling", "hooks", "data_delete_guard.py")) as f:
            ok = "\nBLOCKING = False " in f.read()
        return ok, "hook ships log-only" if ok else "hook BLOCKING is not False"
    tests.append(("hook log-only", log_only))

    def custody():
        code, out = run([cfg.dest(BIN + "/custody.py"), "selftest"])
        return code == 0, out[-500:]
    tests.append(("custody selftest", custody))
    return tests


class Cfg:
    def __init__(self, home, **kw):
        self.home = home
        self.manifest = os.path.join(home, "agent", "staging", "storage-policy", "MANIFEST.tsv")
        self.backups = os.path.join(home, "agent", "backups")
        self.root = ""                   # prefix for destinations; "" in real use
        self.selftests = default_selftests
        self.now = time.time
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Cfg field %s" % k)
            setattr(self, k, v)

    def dest(self, d):
        return self.root + d


def read_manifest(cfg, digest):
    with open(cfg.manifest, "rb") as f:
        raw = f.read()
    full = sha256_bytes(raw)
    print("manifest sha256 %s" % full)
    if len(digest) < 12 or not full.startswith(digest):
        raise Refused("manifest sha256 does not start with %s" % digest)
    rows = list(csv.DictReader(io.StringIO(raw.decode()), delimiter="\t"))
    for r in rows:
        if os.path.islink(r["path"]) or not os.path.isfile(r["path"]):
            raise Refused("staged file missing or a symlink: %s" % r["path"])
        with open(r["path"], "rb") as f:
            r["data"] = f.read()                 # V1-A13: read once; these bytes are installed
        if sha256_bytes(r["data"]) != r["sha256"]:
            raise Refused("staged file differs from the frozen manifest: %s" % r["path"])
    return rows


def install(cfg, digest):
    if os.geteuid() == 0:
        raise Refused("run as yourself, not as root")
    return install_rows(cfg, read_manifest(cfg, digest))


def install_rows(cfg, rows):
    mine = [r for r in rows if os.path.dirname(r["destination"]) != BIN]
    for r in mine:
        d, base = cfg.dest(r["destination"]), (r.get("base_sha256") or "").strip()
        if not base and os.path.lexists(d):
            raise Refused("destination exists but the manifest says new file: %s" % d)
        if base and (not os.path.isfile(d) or os.path.islink(d) or sha256_path(d) != base):
            raise Refused("destination changed since the manifest was made: %s" % d)
    backup = os.path.join(cfg.backups, "storage-swap-%s" % time.strftime("%Y%m%d-%H%M%S", time.localtime(cfg.now())))
    os.makedirs(backup)
    created, replaced = [], []
    try:
        for r in mine:
            d = cfg.dest(r["destination"])
            if os.path.lexists(d):
                b = backup + r["destination"]
                os.makedirs(os.path.dirname(b), exist_ok=True)
                shutil.copy2(d, b)
                replaced.append((d, b, sha256_path(b)))
            else:
                created.append(d)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            with open(d + ".installing", "wb") as f:
                f.write(r["data"])
            os.chmod(d + ".installing", int(r["mode"], 8))
            os.replace(d + ".installing", d)
        failed = []
        for name, test in cfg.selftests(cfg, rows):
            try:
                ok, text = test()
            except Exception as e:
                ok, text = False, repr(e)
            print("%s %s: %s" % ("PASS" if ok else "FAIL", name, text))
            if not ok:
                failed.append(name)
    except Exception as e:
        failed = ["install: %r" % e]
    if failed:
        undo(created, replaced)
        raise Refused("SELF-TEST FAILED (%s); restored %d files from %s and removed %d new files; "
                      "the set goes back to review" % (", ".join(failed), len(replaced), backup, len(created)))
    for r in rows:
        print("in place %s  sha256 %s" % (cfg.dest(r["destination"]), r["sha256"]))
    starts = start_lines(rows)
    if starts:
        print("OK. To start the scheduled jobs, type (one line each; nothing here runs them):")
        for line in starts:
            print("  " + line)
    return backup


def start_lines(rows):
    """D55: one `launchctl bootstrap` line per LaunchAgents plist in the manifest (the daily
    report and the trash offload), for Lodewijk to type. The installer itself loads no job."""
    out = []
    for r in rows:
        d = r["destination"]
        if os.path.basename(os.path.dirname(d)) == "LaunchAgents" and d.endswith(".plist"):
            out.append("launchctl bootstrap gui/%d %s" % (os.getuid(), d))
    return out


def undo(created, replaced):
    for d in created:
        if os.path.lexists(d):
            os.remove(d)
    for d, b, sha in replaced:
        shutil.copy2(b, d)
        if sha256_path(d) != sha:
            raise Refused("restore of %s does not hash equal to its backup %s" % (d, b))


def main(argv):
    if len(argv) != 1 or argv[0].startswith("-"):
        print(__doc__)
        return 2
    home = pwd.getpwuid(os.getuid()).pw_dir
    try:
        install(Cfg(home), argv[0])
    except (Refused, OSError, KeyError, ValueError) as e:
        print("storage_user_install: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
