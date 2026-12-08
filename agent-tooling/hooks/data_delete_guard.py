#!/usr/bin/python3 -I
"""PreToolUse adapter for the data-delete policy (storage policy v5, M2 hook; Annex C step 9).

Thin Claude adapter: read the PreToolUse event, ask `policies/is_data_delete.py`, record.

**Ships log-only** (Annex C, "Three switches stay off at the swap"). It records every command
with a delete shape, with what it would have decided, in
~/agent/notes/data-locations/hook-log/<date>.jsonl, and always lets the command run. AAA-00  (public-text: ok)
compares the log with what actually ran for 3-5 days; then Lodewijk switches blocking on by
changing BLOCKING below to True (one setting). With BLOCKING on, a block exits 2 and an event it
cannot read fails closed. In log-only mode nothing this hook does can stop a session: its own
errors are logged, never raised.

Not covered: scripts that delete through their own code, and the app's buttons (M1, M1b).
"""
import json
import os
import re
import sys
import time

BLOCKING = False   # switch 3 of the swap; Lodewijk turns it on after the log-only days

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "policies"))


_ASSIGN = re.compile(r"(?<![\w-])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S+)")
_SECRETISH = re.compile(r"(?i)(bearer\s+|token[=: ]+|authorization:\s*)\S+|\b[A-Za-z0-9_\-]{32,}\b")


def redact(command):
    """No values of assignments and no token-like strings in the log (V1-A14)."""
    command = _ASSIGN.sub(lambda m: m.group(1) + "=<redacted>", command)
    return _SECRETISH.sub(lambda m: (m.group(1) or "") + "<redacted>", command)


def log_path(home):
    return os.path.join(home, "agent", "notes", "data-locations", "hook-log",
                        time.strftime("%Y-%m-%d") + ".jsonl")


def record(home, entry):
    p = log_path(home)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(dict(entry, time=time.strftime("%Y-%m-%d %H:%M:%S"),
                                mode="blocking" if BLOCKING else "log-only"), sort_keys=True) + "\n")


def decide(event, home, ctx=None):
    """(exit code, message). Pure apart from the log line."""
    import is_data_delete as policy
    if event.get("tool_name") != "Bash":
        return 0, ""
    command = (event.get("tool_input") or {}).get("command", "")
    cwd = event.get("cwd") or os.getcwd()
    why, shape = policy.judge(command, cwd, ctx or policy.Ctx(home))
    if shape:
        record(home, {"session": event.get("session_id", ""), "cwd": cwd, "command": redact(command)[:2000],
                      "decision": "block" if why else "pass", "reason": why or ""})
    if why and BLOCKING:
        return 2, ("BLOCKED by the data-delete guard (storage policy, M2): %s\n"
                   "Deletes of data go through custody.py retire; worktrees through "
                   "worktree_retire.py. Do not retry this another way; tell the user.\n" % why)
    return 0, ""


def main():
    home = os.path.expanduser("~")
    try:
        event = json.load(sys.stdin)
    except (ValueError, EOFError):
        if BLOCKING:
            sys.stderr.write("BLOCKED: data-delete guard could not parse the hook input; failing closed.\n")
            return 2
        return 0
    try:
        code, msg = decide(event, home)
    except Exception as e:          # log-only must never stop a session
        if BLOCKING:
            sys.stderr.write("BLOCKED: data-delete guard error (%s); failing closed.\n" % e)
            return 2
        try:
            record(home, {"decision": "error", "reason": repr(e)[:500]})
        except OSError:
            pass
        return 0
    if msg:
        sys.stderr.write(msg)
    return code


if __name__ == "__main__":
    sys.exit(main())
