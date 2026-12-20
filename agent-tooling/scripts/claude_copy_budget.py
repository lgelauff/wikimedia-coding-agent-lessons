#!/usr/bin/python3 -I
"""Preflight for the app's silent copy (F5): what would the next new worktree cost?

The Claude desktop app, when it gives a session its own worktree, copies every git-ignored file
under the main checkout's `.claude/` into the worktree (nested repos, `.claude/worktrees/` and
`scheduled_tasks.lock` are left out). No setting, hook or `.worktreeinclude` controls it, so the
only lever is the size of that set in main. On 2026-12-15 it was ~14 GiB in wikipedia-drop-2026
and took the Mac from 12 to 5 GiB free in minutes. This reports that size BEFORE a session is
started, and fails when it is too big.

Usage:
  claude_copy_budget.py [REPO] [--limit-gib N] [--floor-gib N] [--json]
Exit 0: the copy would be small and free space stays above the floor. Exit 1: it would not
(message names the biggest top-level folders to move out, per storage-rules M6). Exit 2: error.
Reads only. Stdlib only.
"""
import json
import os
import shutil
import subprocess
import sys

GIB = 1 << 30
DEFAULT_LIMIT = 1 * GIB      # a copy bigger than this is refused
DEFAULT_FLOOR = 20 * GIB     # free space after the copy must stay above this (OPERATING-NOTES)
DATA_VOLUME = "/System/Volumes/Data"
HARDEN = ("--no-optional-locks", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
          "-c", "core.pager=cat", "-c", "credential.helper=")
SKIP_PREFIXES = (".claude/worktrees/",)
SKIP_FILES = (".claude/scheduled_tasks.lock",)


def copied_set(repo):
    """Files the app would copy: git's ignored files under .claude/, minus what the app leaves out."""
    r = subprocess.run(["git", *HARDEN, "-C", repo, "ls-files", "--others", "--ignored",
                        "--exclude-standard", "-z", "--", ".claude"],
                       capture_output=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError("git ls-files failed: " + r.stderr.decode(errors="replace").strip())
    out = []
    for e in r.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not e or e.endswith("/") or e in SKIP_FILES or e.startswith(SKIP_PREFIXES):
            continue
        out.append(e)
    return out


def measure(repo):
    total, by_top = 0, {}
    for rel in copied_set(repo):
        try:
            n = os.lstat(os.path.join(repo, rel)).st_size
        except OSError:
            continue
        total += n
        parts = rel.split("/")
        top = "/".join(parts[:2]) if len(parts) > 2 else rel
        by_top[top] = by_top.get(top, 0) + n
    return total, by_top


def judge(total, free, limit=DEFAULT_LIMIT, floor=DEFAULT_FLOOR):
    """Return a list of reasons the copy must not happen (empty = fine)."""
    why = []
    if total > limit:
        why.append("copy would be %.1f GiB, limit %.1f GiB" % (total / GIB, limit / GIB))
    if free - total < floor:
        why.append("free space would fall to %.1f GiB, floor %.1f GiB" % ((free - total) / GIB, floor / GIB))
    return why


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="size of the app's next .claude/ copy")
    ap.add_argument("repo", nargs="?", default=os.getcwd())
    ap.add_argument("--limit-gib", type=float, default=DEFAULT_LIMIT / GIB)
    ap.add_argument("--floor-gib", type=float, default=DEFAULT_FLOOR / GIB)
    ap.add_argument("--json", action="store_true")
    o = ap.parse_args(argv)
    repo = os.path.realpath(o.repo)
    limit, floor = int(o.limit_gib * GIB), int(o.floor_gib * GIB)
    try:
        total, by_top = measure(repo)
        free = shutil.disk_usage(DATA_VOLUME if os.path.isdir(DATA_VOLUME) else repo).free
    except (RuntimeError, OSError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    why = judge(total, free, limit, floor)
    top = sorted(by_top.items(), key=lambda kv: -kv[1])[:5]
    if o.json:
        print(json.dumps({"copy_bytes": total, "free_bytes": free, "problems": why, "top": top}))
    else:
        print("next new worktree would copy %.2f GiB from %s/.claude; free %.1f GiB" % (total / GIB, repo, free / GIB))
        for k, v in top:
            print("  %8.2f GiB  %s" % (v / GIB, k))
        for w in why:
            print("REFUSE: " + w)
        if why:
            print("Move the big folders out of main's .claude/ (storage-rules M6) or free space first; do not start a worktree session.")
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
