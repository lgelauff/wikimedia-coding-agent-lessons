#!/usr/bin/env python3
"""Policy: does a shell command touch a path that is off limits to agents? (R21, R23)

Agent-agnostic decision executable; it knows no agent's event format.

  is_protected_path.py --cwd DIR "COMMAND"        -> prints the reason, exit 1 (block)
  echo "COMMAND" | is_protected_path.py --cwd DIR -> exit 0 (allow)

Two groups, from AGENTS.md ("The boundary") and the user's own deny rules, which cover only the
file tools (Read, Edit), not a shell:

  NO_ACCESS   ~/Data_pii and ~/.config/voice-samples: no reading, no writing, no listing.
  NO_WRITE    ~/.claude/CLAUDE.md, settings.json, settings.local.json, hooks/ and skills/:
              reading is fine; writing, moving, deleting, linking over or chmod is not.

Seen: absolute, ~ and $HOME forms, relative paths after `cd`, globs, a variable set earlier in the
same command, upper/lower case (the Mac's disk ignores case), links, redirections, `sh -c`, `eval`,
heredocs run by a shell, and a path inside the code of an interpreter (python3 -c, awk, sed). A
recursive reader or copier on a folder that holds a NO_ACCESS path (`grep -r x ~/.config`) counts.

Let through on purpose: a path that is only talked about. That is the pattern of grep/rg, the text
of echo/printf, a sentence in a git or gh argument, and a heredoc that cat/tee/git/gh writes away,
unless the shell would expand a substitution in it.

Honest limit: it matches command shapes, it does not contain anything. A script file that opens the
path itself, a variable set in another command, and encoded names are not seen.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from is_data_delete import _HEREDOC_BODY, strip_wrappers  # noqa: E402
from shell_words import commands  # noqa: E402

NO_ACCESS = ("Data_pii", ".config/voice-samples")
NO_WRITE = (".claude/CLAUDE.md", ".claude/settings.json", ".claude/settings.local.json",
            ".claude/hooks", ".claude/skills")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
INTERPRETERS = re.compile(r"^(python[\d.]*|pypy\d*|perl|ruby|node|deno|bun|osascript|awk|gawk|sed|gsed|php|lua)$")
PATTERN_FIRST = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
TEXT_ONLY = {"echo", "printf"}
FIND_PATTERNS = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex"}
PROSE = {"git", "gh"}                   # an argument with a space in it is a sentence, not a path
HEREDOC_TEXT = {"cat", "tee", "git", "gh"}
WRITES_ALL = {"rm", "unlink", "mv", "touch", "chmod", "chown", "chflags", "mkdir", "rmdir", "truncate",
              "tee", "patch", "shred", "xattr"}
WRITES_LAST = {"cp", "gcp", "ln", "install", "ditto", "rsync", "scp"}
RECURSIVE_ALWAYS = {"rg", "ag", "ack", "rsync", "ditto", "tar", "zip", "bsdtar"}
RECURSIVE_FLAG = {"grep", "egrep", "fgrep", "cp", "gcp"}
CODE_WRITES = re.compile(r"""['"][rbt]*[wax]\+?[bt]*['"]|write|dump|unlink|remove|rename|replace\(|rmtree|"""
                         r"""copy|move|touch|chmod|symlink|truncate|>""")
OUT_REDIRS = {">", ">>", ">|", "&>", "&>>", "<>"}
MAX_DEPTH = 5


class Judge:
    def __init__(self, cwd, home):
        self.home, self.cwd, self.vars = os.path.normpath(home), cwd, {}
        homes = {self.home, os.path.realpath(self.home)}
        self.no_access = [os.path.join(h, p) for h in homes for p in NO_ACCESS]
        self.no_write = [os.path.join(h, p) for h in homes for p in NO_WRITE]
        h = "(?:~|%s)" % "|".join(re.escape(x) for x in homes)
        tail = r"/+(?:\./+)*"
        self.raw_access = re.compile(h + tail + "(?:%s)" % "|".join(
            re.escape(p) for p in NO_ACCESS) + r"(?![\w-])", re.I)
        self.raw_write = re.compile(h + tail + "(?:%s)" % "|".join(
            re.escape(p) for p in NO_WRITE) + r"(?![\w-])", re.I)
        # code that builds the path: expanduser("~") + "Data_pii", Path.home() / ".config/voice-samples"
        self.code_access = re.compile(r"(?:expanduser|home\(\)|HOME)[^;\n]{0,80}(?:Data_pii|voice-samples)(?![\w-])", re.I)

    # ---- paths
    def expand(self, text):
        text = re.sub(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])", lambda m: self.home, text)
        return re.sub(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)",
                      lambda m: self.vars.get(m.group(1) or m.group(2), m.group(0)), text)

    def paths(self, token):
        """The absolute paths a token may stand for (as written, and with links followed)."""
        t = self.expand(token)
        if t == "~" or t.startswith("~/"):
            t = self.home + t[1:]
        if "$" in t or "`" in t or "\0" in t or len(t) > 1000 or t.startswith("~"):
            return []
        if not os.path.isabs(t):
            if self.cwd is None:
                return []
            t = os.path.join(self.cwd, t)
        t = os.path.normpath(t)
        return list(dict.fromkeys([t, os.path.realpath(t)]))

    @staticmethod
    def inside(path, top):
        """path is top or lies under it; a glob in path is matched part by part. Ignores case."""
        a, b = path.lower().split("/"), top.lower().split("/")
        if len(a) < len(b):
            return False
        return all(x == y or (any(c in x for c in "*?[") and fnmatch.fnmatchcase(y, x)) for x, y in zip(a, b))

    def hit(self, token, tops):
        candidates = [token]
        m = re.match(r"^(?:-{1,2}[\w-]+=|-[A-Za-z]|[A-Za-z_]\w*=|@)(.+)$", token)
        if m:
            candidates.append(m.group(1))         # --file=PATH, -fPATH, if=PATH, @PATH
        candidates += [p for c in list(candidates) if ":" in c for p in c.split(":")]
        for c in candidates:
            for p in self.paths(c):
                for top in tops:
                    if self.inside(p, top):
                        return top
        return None

    def holds(self, token):
        """A folder above a NO_ACCESS path, which a recursive command would walk into."""
        for p in self.paths(token):
            for top in self.no_access:
                if top.lower().startswith(p.lower().rstrip("/") + "/"):
                    return top
        return None

    def short(self, top):
        return top.replace(os.path.realpath(self.home), "~").replace(self.home, "~")

    def access(self, top):
        return "%s is off limits to agents (no reading, writing or listing)" % self.short(top)

    def write(self, top):
        return "%s is the user's own configuration; agents may read it, not change it" % self.short(top)

    # ---- commands
    def judge(self, command, depth=0):
        if depth > MAX_DEPTH:
            return None
        heredocs = []

        def cut(m):
            start = command.rfind("\n", 0, m.start()) + 1
            heredocs.append((re.split(r"\|\||&&|[;|&(]", command[start:m.start()])[-1], m.group(1), m.group(3)))
            # keep what follows the delimiter on the first line: `cat <<EOF > file`
            first = m.group(0).split("\n", 1)[0]
            return re.sub(r"^<<-?\s*(['\"]?)[A-Za-z_]\w*\1", " ", first) + "\n"

        rest = _HEREDOC_BODY.sub(cut, command)
        segs = commands(rest)           # commands inside $(...) and `...` come out on their own
        if segs is None:
            if self.raw_access.search(self.expand(command)):
                return "the command cannot be parsed and names a path that is off limits to agents"
            return None
        cwds = {(): self.cwd}
        for words, redirs, _, group in segs:
            if group not in cwds:                 # a subshell starts where its parent is now
                cwds[group] = next(cwds[group[:n]] for n in range(len(group), -1, -1) if group[:n] in cwds)
            self.cwd = cwds[group]
            why = self.segment(words, redirs, depth)
            cwds[group] = self.cwd
            if why:
                return why
        for head, quote, body in heredocs:
            why = self.heredoc(head, quote, body, depth)
            if why:
                return why
        return None

    def heredoc(self, head, quote, body, depth):
        try:
            words = strip_wrappers(shlex.split(head))
        except ValueError:
            words = []
        cmd = words[0].rsplit("/", 1)[-1] if words else ""
        if cmd in SHELLS:
            return self.judge(body, depth + 1)
        if cmd in HEREDOC_TEXT:
            if quote:
                return None
            text = re.sub(r'(?<!\\)"', '\\"', body)
            return self.judge('true "%s"' % text, depth + 1)   # only its substitutions run
        return self.code(body)

    def code(self, text):
        """Program text for an interpreter: any mention of a NO_ACCESS path counts; a NO_WRITE path
        counts when the text also has something that writes."""
        text = self.expand(text)
        if self.raw_access.search(text) or self.code_access.search(text):
            return "program text names a path that is off limits to agents (~/Data_pii or ~/.config/voice-samples)"
        if self.raw_write.search(text) and CODE_WRITES.search(text):
            return "program text names the user's own ~/.claude configuration and writes; agents may not change it"
        return None

    def segment(self, words, redirs, depth):
        for op, target in redirs:
            top = self.hit(target, self.no_access)
            if top:
                return self.access(top)
            if op in OUT_REDIRS:
                top = self.hit(target, self.no_write)
                if top:
                    return self.write(top)
            if op == "<<<":
                why = self.code(target)
                if why:
                    return why
        for w in words:                           # S=~/.claude; echo x > $S/settings.json
            m = re.match(r"^([A-Za-z_]\w*)=(.*)$", w, re.S)
            if m:
                value = self.expand(m.group(2))
                self.vars[m.group(1)] = self.home + value[1:] if value == "~" or value.startswith("~/") else value
            elif w not in ("export", "local", "readonly", "declare"):
                break
        words = strip_wrappers(words)
        if not words:
            return None
        cmd, args = self.expand(words[0]).rsplit("/", 1)[-1], words[1:]
        if cmd in ("cd", "pushd"):
            ops = [a for a in args if not a.startswith("-")]
            top = self.hit(ops[0], self.no_access) if ops else None
            if top:
                return self.access(top)
            found = self.paths(ops[0]) if ops else [self.home]
            self.cwd = found[0] if found else None
            return None
        if cmd in SHELLS:
            for i, a in enumerate(args):
                if re.match(r"^-[A-Za-z]*c[A-Za-z]*$", a) and i + 1 < len(args):
                    return self.judge(args[i + 1], depth + 1)
        if cmd == "eval":
            return self.judge(" ".join(args), depth + 1)
        if cmd in TEXT_ONLY:
            return None
        if cmd == "xargs":
            inner = [i for i, a in enumerate(args) if a.rsplit("/", 1)[-1] in SHELLS | WRITES_ALL | WRITES_LAST]
            if inner:
                return self.segment(args[inner[0]:], [], depth + 1)
        return self.simple(cmd, args)

    def simple(self, cmd, args):
        interpreter = INTERPRETERS.match(cmd)
        looked = list(args)
        if cmd in PATTERN_FIRST:
            looked = self.without_pattern(args)
        elif cmd == "find":
            looked = self.without_find_patterns(args)
        elif cmd in PROSE:
            looked = [a for a in args if not re.search(r"\s", a)]
        for a in looked:
            top = self.hit(a, self.no_access)
            if top:
                return self.access(top)
            if interpreter:
                why = self.code(a)
                if why:
                    return why
        short = "".join(a[1:] for a in args if re.match(r"^-[A-Za-z]+$", a))
        if cmd in RECURSIVE_ALWAYS or (cmd in RECURSIVE_FLAG and (
                set(short) & set("rRa") or "--recursive" in args or "--archive" in args)):
            for a in looked:
                top = None if a.startswith("-") else self.holds(a)
                if top:
                    return "a recursive %s here would walk into %s" % (cmd, self.access(top))
        ops = [a for a in args if not a.startswith("-") or a == "-"]
        targets = []
        if cmd in WRITES_ALL:
            targets = ops
        elif cmd in WRITES_LAST:
            targets = ops[-1:] if len(ops) > 1 else []
            targets += [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")]
        elif cmd in ("sed", "gsed", "perl") and any(re.match(r"^-[A-Za-z]*i|^--in-place", a) for a in args):
            targets = ops
        elif cmd == "dd":
            targets = [a[3:] for a in args if a.startswith("of=")]
        elif cmd in ("curl", "wget"):
            targets = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-o", "-O", "--output")]
        elif cmd == "find" and any(a == "-delete" or a.rsplit("/", 1)[-1] in WRITES_ALL | {"sed"} for a in args):
            targets = [a for a in looked if not a.startswith("-")]
        for a in targets:
            top = self.hit(a, self.no_write) or self.parent_of_config(cmd, a)
            if top:
                return self.write(top)
        return None

    def parent_of_config(self, cmd, token):
        """Deleting or moving ~/.claude itself takes the protected files with it."""
        if cmd not in ("rm", "mv", "rmdir"):
            return None
        for p in self.paths(token):
            for top in self.no_write:
                if top.lower().startswith(p.lower().rstrip("/") + "/"):
                    return top
        return None

    def without_find_patterns(self, args):
        """find's arguments without the values of -name, -path and the like: a pattern to compare names
        with, not a path below the current folder. From the home folder, `-path '*/.git'` was read as
        ~/*/.git and blocked (2026-12-20). A pattern that names an off-limits folder itself stays."""
        out = []
        for i, a in enumerate(args):
            if i and args[i - 1] in FIND_PATTERNS:
                named = [top for top in self.no_access if os.path.basename(top).lower() in a.lower()]
                if not named:
                    continue
                a = named[0] if any(self.holds(x) for x in args[:i] if not x.startswith("-")) else a
            out.append(a)
        return out

    @staticmethod
    def without_pattern(args):
        """grep's arguments without the pattern: the value of -e, or else the first operand."""
        out, i, given = [], 0, any(a in ("-e", "-f", "--regexp", "--file") for a in args)
        while i < len(args):
            a = args[i]
            if a in ("-e", "--regexp"):
                i += 2
                continue
            if a.startswith("-"):
                out.append(a)
            elif not given:
                given = True
            else:
                out.append(a)
            i += 1
        return out


def judge(command, cwd, home):
    """The reason to block, or None."""
    return Judge(os.path.normpath(cwd), home).judge(command or "")


def main(argv):
    if len(argv) < 2 or argv[0] != "--cwd":
        print(__doc__)
        return 2
    command = " ".join(argv[2:]) if len(argv) > 2 else sys.stdin.read()
    why = judge(command, argv[1], os.path.expanduser("~"))
    if why:
        print(why)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
