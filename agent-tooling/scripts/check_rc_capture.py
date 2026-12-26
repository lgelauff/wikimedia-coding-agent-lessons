#!/usr/bin/env python3
"""Flag shell code that reads `$?` where it no longer holds the status it means.

The failure class (lessons round, December 2026, item ADR2-9): a job wrapper wrote

    echo "$(date '+%F %T') done rc=$?" >> run.log

Expansions run left to right, so `$(date ...)` finishes first and `$?` is date's
status: always 0. Failed jobs were logged as successes, it read correctly to
every reviewer, and a November fix to one file did not reach the others.

Arguments are expanded before their command runs, so `echo "rc=$?"`,
`log "rc=$?"` and `rcs="$rcs x=$?"` are fine. Two things lose the status, and
both are flagged:

  1. a command substitution ($(...) or backticks) expanded before `$?` in the
     same statement, as above;
  2. reading `$?` in the statement right after a logging command (echo, printf,
     date, logger, :) that is not part of a pipeline: `$?` is then that
     command's status, not the job's.

After `||` or `&&`, only the part after the operator counts.

Waive a line you have checked with a trailing comment `# rc-ok: <reason>`.

Files: paths given; directories are searched for *.sh, *.bash, *.zsh and for
files without an extension whose first line is a sh/bash/zsh shebang. Skips
.git, .claude, node_modules and virtualenv folders.

Exit 0 clean, 1 findings, 2 could not complete (a path could not be read).

Usage:
  check_rc_capture.py path [path ...]
"""
import os
import re
import sys

SKIP_DIRS = {".git", ".claude", "node_modules", ".venv", "venv", "__pycache__"}
SHELL_EXT = (".sh", ".bash", ".zsh")
SHEBANG = re.compile(r"^#!.*\b(ba|z|da|k)?sh\b")

STATUS = re.compile(r"\$\?|\$\{\?\}")
WAIVER = re.compile(r"#\s*rc-ok\b")
LOGGING = re.compile(r"^\s*(?:echo|printf|date|logger|:)\b")


def _strip_single_quoted(line):
    """Single-quoted text is literal in shell: a `$?` there is not read."""
    out, inside = [], False
    for ch in line:
        if ch == "'":
            inside = not inside
            continue
        if not inside:
            out.append(ch)
    return "".join(out)


def _strip_comment(line):
    """Drop a trailing # comment (not inside quotes, not `$#` or `${#`)."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t;"):
            return line[:i]
    return line


def _statements(code):
    """Split a line of code on `;` outside quotes and `$( )`."""
    parts, cur, quote, depth = [], [], None, 0
    i = 0
    while i < len(code):
        ch = code[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur.append(ch)
        elif code.startswith("$(", i):
            depth += 1
            cur.append("$(")
            i += 2
            continue
        elif ch == ")" and depth:
            depth -= 1
            cur.append(ch)
        elif ch == ";" and not depth:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return [p for p in parts if p.strip()]


def _subst_ran_before(before):
    """True if a command substitution finished, in the same statement, before `$?`.

    Tracks nesting, so `$([ $? -eq 0 ] ...)` (the `$?` is inside the substitution,
    which inherits the status) and `$(cmd; echo "rc=$?")` (a new statement inside it)
    are not flagged. Arithmetic `$(( ))` and plain `( )` subshells do not count.
    """
    stack = [{"kind": "top", "ran": False}]
    i, n = 0, len(before)
    while i < n:
        ch = before[i]
        if before.startswith("$((", i):
            stack.append({"kind": "arith", "ran": False})
            i += 3
            continue
        if before.startswith("$(", i):
            stack.append({"kind": "subst", "ran": False})
            i += 2
            continue
        if ch == "`":
            if stack[-1]["kind"] == "tick":
                stack.pop()
                stack[-1]["ran"] = True
            else:
                stack.append({"kind": "tick", "ran": False})
            i += 1
            continue
        if ch == "(":
            stack.append({"kind": "paren", "ran": False})
            i += 1
            continue
        if ch == ")" and len(stack) > 1:
            top = stack.pop()
            if top["kind"] == "arith":
                i += 2 if before.startswith("))", i) else 1
                continue
            if top["kind"] == "subst":
                stack[-1]["ran"] = True
            i += 1
            continue
        if ch == ";" or before.startswith("&&", i) or before.startswith("||", i) or ch == "|":
            stack[-1]["ran"] = False
            i += 2 if before.startswith(("&&", "||"), i) else 1
            continue
        i += 1
    return stack[-1]["ran"]


def check_text(text):
    """Return a list of (line_no, message) findings for one file's text."""
    findings = []
    prev_stmt = ""
    for no, raw in enumerate(text.splitlines(), 1):
        if WAIVER.search(raw):
            prev_stmt = ""
            continue
        code = _strip_comment(raw)
        if not code.strip():
            continue
        stmts = _statements(code)
        for stmt in stmts:
            visible = _strip_single_quoted(stmt)
            m = STATUS.search(visible)
            if m:
                before = visible[: m.start()]
                # Arguments are expanded before their command runs, so `echo "rc=$?"`
                # and `rcs="$rcs x=$?"` still see the previous command's status. What
                # loses it is a command substitution that ran earlier in the same
                # statement.
                if _subst_ran_before(before):
                    findings.append((no, "$? read after a command substitution in the "
                                         "same statement: it holds that substitution's "
                                         "status (usually 0)"))
                elif (not re.search(r"\|\||&&", before) and LOGGING.match(prev_stmt)
                      and not re.search(r"(?<!\|)\|(?!\|)", prev_stmt)):
                    findings.append((no, "$? captured right after a logging command "
                                         "(%s): it holds that command's status"
                                         % prev_stmt.strip().split()[0]))
            prev_stmt = stmt
    return findings


def _is_shell(path):
    if path.endswith(SHELL_EXT):
        return True
    if os.path.splitext(path)[1]:
        return False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return bool(SHEBANG.match(fh.readline()))
    except OSError:
        return False


def _files(paths):
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for f in sorted(files):
                    fp = os.path.join(root, f)
                    if not os.path.islink(fp) and _is_shell(fp):
                        yield fp
        else:
            yield p


def main(argv):
    if not argv:
        print(__doc__.strip().splitlines()[0])
        print("usage: check_rc_capture.py path [path ...]", file=sys.stderr)
        return 2
    total, unreadable = 0, 0
    for fp in _files(argv):
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            print("UNREADABLE  %s: %s" % (fp, exc), file=sys.stderr)
            unreadable += 1
            continue
        for no, msg in check_text(text):
            print("%s:%d: %s" % (fp, no, msg))
            total += 1
    if unreadable:
        print("check_rc_capture: could not read %d path(s); result incomplete" % unreadable,
              file=sys.stderr)
        return 2
    if total:
        print("check_rc_capture: %d finding(s). Capture rc=$? right after the command, "
              "or waive a checked line with '# rc-ok: <reason>'." % total)
        return 1
    print("check_rc_capture: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
