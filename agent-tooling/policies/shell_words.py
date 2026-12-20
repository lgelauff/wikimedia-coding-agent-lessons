#!/usr/bin/env python3
"""Split a shell command into its simple commands, for the policies that judge command shapes.

Why not shlex: with punctuation_chars it glues neighbouring operators together, so in
`echo $(date);rm -rf X` the `);` came back as one word and the `rm` was never seen; it also cannot
tell a quoted or escaped operator (`find \\( ... \\)`, `grep ';'`) from a real one (2026-12-19).

commands(text) -> [Command] in the order they run, or None when a quote or bracket is not closed.
  words    the words, quotes removed; a substitution stays in its word as written: "$(date)"
  redirs   [(operator, target)]; file-descriptor copies such as 2>&1 are left out
  sep      the operator before it: ";" (also for a newline), "&&", "||", "|", "|&", "&", "(", ")", None
  group    the subshells it is in, as a tuple of ids; a `cd` there does not reach the outside
The commands inside $(...), `...`, <(...) and >(...) come out as commands too, before the command that
uses them. Heredoc bodies must be cut out by the caller first. It does not expand anything.
"""
from __future__ import annotations

import re
from collections import namedtuple

Command = namedtuple("Command", "words redirs sep group")
OPERATOR = re.compile(r"&&|\|\||;;|\|&|&>>|&>|<<<|<<-?|>>|>\||>&|<&|<>|[;&|()<>\n]")
SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "|&", ";;", "\n"}


class _Unclosed(Exception):
    pass


def _until(text, i, close):
    """Index just after the CLOSE that matches an opening bracket before i; quotes are skipped."""
    opener = {")": "(", "}": "{"}[close]
    depth = 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            i = text.find("'", i + 1)
            if i < 0:
                raise _Unclosed
        elif c == '"':
            i = _double(text, i + 1)[0] - 1
        elif c == opener:
            depth += 1
        elif c == close:
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    raise _Unclosed


def _backtick(text, i):
    while i < len(text):
        if text[i] == "\\":
            i += 1
        elif text[i] == "`":
            return i + 1
        i += 1
    raise _Unclosed


def _dollar(text, i):
    """(end, raw text, inner command or None) of the $ or ` that starts at i."""
    if text[i] == "`":
        end = _backtick(text, i + 1)
        return end, text[i:end], text[i + 1:end - 1].replace("\\`", "`")
    if text.startswith("$((", i):
        end = _until(text, i + 2, ")")
        inner = text[i + 3:end - 2]
        return end, text[i:end], "\n".join(re.findall(r"\$\(.*\)|`[^`]*`", inner, re.S)) or None
    if text.startswith("$(", i):
        end = _until(text, i + 2, ")")
        return end, text[i:end], text[i + 2:end - 1]
    if text.startswith("${", i):
        end = _until(text, i + 2, "}")
        return end, text[i:end], "\n".join(re.findall(r"\$\(.*\)|`[^`]*`", text[i:end], re.S)) or None
    return i + 1, "$", None


def _double(text, i):
    """(end, value, inner commands) of a double-quoted string whose text starts at i."""
    out, subs = [], []
    while i < len(text):
        c = text[i]
        if c == '"':
            return i + 1, "".join(out), subs
        if c == "\\" and i + 1 < len(text):
            n = text[i + 1]
            out.append("" if n == "\n" else n if n in '$`"\\' else c + n)
            i += 2
        elif c in "$`":
            i, raw, inner = _dollar(text, i)
            out.append(raw)
            if inner:
                subs.append(inner)
        else:
            out.append(c)
            i += 1
    raise _Unclosed


def commands(text, _group=(), _ids=None):
    ids = _ids if _ids is not None else [0]
    try:
        return _commands(text, _group, ids)
    except _Unclosed:
        return None


def _commands(text, group, ids):
    out, stack = [], []
    words, redirs, inner, sep, op = [], [], [], None, None

    def flush():
        nonlocal words, redirs, inner
        for sub in inner:
            ids[0] += 1
            out.extend(_commands(sub, group + (ids[0],), ids))
        if words or redirs:
            out.append(Command(words, redirs, sep, group))
        words, redirs, inner = [], [], []

    i = 0
    while i < len(text):
        c = text[i]
        if c in " \t\r":
            i += 1
            continue
        if c == "\\" and text[i + 1:i + 2] == "\n":
            i += 2
            continue
        if c == "#":
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        if text.startswith(("<(", ">("), i):
            end = _until(text, i + 2, ")")
            inner.append(text[i + 2:end - 1])
            words.append(text[i:end])
            i, op = end, None
            continue
        m = OPERATOR.match(text, i)
        if m:
            i, tok = m.end(), m.group(0)
            if tok in SEPARATORS:
                flush()
                op = None
                if tok == "(":
                    stack.append(group)
                    ids[0] += 1
                    group = group + (ids[0],)
                elif tok == ")" and stack:
                    group = stack.pop()
                sep = ";" if tok == "\n" else tok
            else:
                op = tok
            continue
        start, value, quoted = i, [], False        # one word
        while i < len(text):
            c = text[i]
            if c in " \t\r" or (c != "\\" and OPERATOR.match(text, i)):
                break
            if c == "\\":
                if text[i + 1:i + 2] != "\n":
                    value.append(text[i + 1:i + 2])
                i, quoted = i + 2, True
            elif c == "'":
                end = text.find("'", i + 1)
                if end < 0:
                    raise _Unclosed
                value.append(text[i + 1:end])
                i, quoted = end + 1, True
            elif c == '"':
                i, s, subs = _double(text, i + 1)
                value.append(s)
                inner += subs
                quoted = True
            elif c in "$`":
                i, raw, sub = _dollar(text, i)
                value.append(raw)
                if sub:
                    inner.append(sub)
            else:
                value.append(c)
                i += 1
        word = "".join(value)
        if op is not None:
            if not (op in (">&", "<&") and re.match(r"^(\d+-?|-)$", word)):
                redirs.append((op, word))
            op = None
        elif not quoted and word.isdigit() and i < len(text) and text[i] in "<>" and start < i:
            continue                                # the 2 of 2>file
        else:
            words.append(word)
    flush()
    return out
