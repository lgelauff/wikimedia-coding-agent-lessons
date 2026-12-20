#!/usr/bin/env python3
"""PreToolUse adapter: block shell commands that touch a path agents may not touch.

Thin Claude adapter over `policies/is_protected_path.py`, which holds the decision. The user's
settings deny the same paths for the Read and Edit tools; a shell command is not covered by those
rules, which is why this hook exists (R21, R23). Fails CLOSED if the event cannot be parsed; wired
behind fail_closed.sh, so a crash blocks too.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "policies"))
from is_protected_path import judge  # noqa: E402


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except (ValueError, EOFError):
        sys.stderr.write("BLOCKED: the protected-path guard could not read the hook input; failing closed.\n")
        return 2
    if event.get("tool_name") != "Bash":
        return 0
    command = (event.get("tool_input") or {}).get("command", "")
    why = judge(command, event.get("cwd") or os.getcwd(), os.path.expanduser("~"))
    if not why:
        return 0
    sys.stderr.write("BLOCKED: %s.\nDo not retry this another way. Say what you needed it for, and let the "
                     "user decide.\n" % why)
    return 2


if __name__ == "__main__":
    sys.exit(main())
