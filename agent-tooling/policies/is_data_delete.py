#!/usr/bin/python3 -I
"""Policy: does a shell command delete, move away or unflag data? (storage policy v5, M2 hook;
Annex C step 9; D37.)

Agent-agnostic decision executable; it knows no agent's event format.

  is_data_delete.py --cwd DIR "COMMAND"    -> prints the reason, exit 1 (block)
  echo "COMMAND" | is_data_delete.py --cwd DIR   -> exit 0 (allow)

Blocks, on a data path: `rm` (any form; `unlink` too), `rsync --delete*` and
`--remove-source-files`, `find -delete`, `find -exec|-execdir|-ok rm`, `xargs rm`, `mv` out of
a data path, and `chflags` (including `chflags nouchg`). Anywhere: `git clean` (except a dry
run), `git worktree remove`, `mv` of anything from outside into a scratch root, and the erase
shapes (`diskutil erase*|zeroDisk|randomDisk|secureErase|reformat|partitionDisk|apfs delete*`,
`newfs*`, `dd of=/dev/...`, and `hdiutil` naming the drive or a disk device).
`bash|sh|zsh -c "..."` and `eval` are judged by their inner command.

V4 (2026-12-08). H1: reserved words (`{`, `if/then/else`, `do`, `!`, ...), `-c` inside an option
cluster (`bash -ec`), a herestring or an echo/printf piped into a shell (any other upstream
piped into a shell is treated as a delete), a command word from a variable or substitution,
wrapper options with values (`exec -a`, `sudo -u`, `env -S`), `xargs sh -c '... rm ...'`, `find`
options before the start path, and `grm`/`gunlink`/Finder delete through `osascript` are seen.
H3: writing over an existing file or folder on a data path is a delete: `mv`/`cp`/`ln -f`/
`install`/`ditto` onto it (not `-n`), `>`/`>|`/`&>` onto it, `tee` without `-a`, `truncate`,
`dd of=`, `sed -i`, `rsync` onto it without `--ignore-existing`; and `git stash --all` anywhere.
H4: a scratch job whose lease is younger than anything in it is not allowed.

Data paths: every path at or under a live register row on the Mac or the drive, the data root
(~/agent/data), the drive (/Volumes/Research), a worktree's `.claude/`, and any `data/` folder in  (public-text: ok)
a checkout under the repo parents. A target that contains a data path counts too (`rm -r ~/agent`  (public-text: ok)
holds the data root). A target that cannot be resolved (a variable, a substitution, stdin for
`xargs`) counts as a data path: the hook fails closed.

Allowed, and nothing else: `rm` inside a scratch root (~/agent/scratch, a worktree's  (public-text: ok)
`.claude/scratch/` with the root marker) when the job folder holds a lease file and no register
row lies beneath. A build folder (node_modules, .venv, __pycache__, dist, build) has no allow
list of its own: off a data path `rm` passes anyway, and on one it blocks like any other
target (V4-H2; Lodewijk, 2026-12-08: data-path protection wins).

2026-12-19, after the first log-only day: commands are split by shell_words (shlex hid the command after
`);`, and read an option after `$(...)` or `\\(` as a program); a variable set once, earlier in the same
command, to plain text or to `$(mktemp ...)` is filled in; a `cd` in a subshell stays there; a register row
whose path is a whole checkout does not cover the other worktrees inside it.

Honest limit: it matches command shapes. A script that calls shutil.rmtree, and the app's
buttons, are not seen (hence M1 and M1b).
"""
import csv
import json
import os
import re
import shlex
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shell_words import commands  # noqa: E402

LEASE_FILE = ".custody-lease"
ROOT_MARKER = ".custody-scratch-root"
DRIVE = "/Volumes/Research"
STICK = "/Volumes/Ontheroad"      # the travel copy of the data, since 2026-12-19
WRAPPERS = {"sudo", "doas", "env", "time", "nohup", "command", "exec", "builtin", "nice", "ionice",
            "stdbuf", "setsid", "timeout", "caffeinate", "gtimeout"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
RESERVED = {"{", "}", "!", "if", "then", "else", "elif", "do", "while", "until", "fi", "done"}   # V4-H1
RM_WORDS = {"rm", "unlink", "grm", "gunlink"}                                                    # V4-H1
# Wrapper options that take a value (V4-H1: `exec -a NAME rm`, `sudo -u USER rm`, ...).
WRAPPER_ARGS = {"exec": {"-a"}, "env": {"-u", "-C", "-P"}, "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"},
                "doas": {"-u", "-C"}, "nice": {"-n"}, "timeout": {"-s", "-k"}, "gtimeout": {"-s", "-k"},
                "ionice": {"-c", "-n", "-p"}, "stdbuf": {"-i", "-o", "-e"}}
TRUNCATING = {">", ">|", "&>"}     # redirections that empty their target (V4-H3); kept with their target
KEPT_REDIRS = TRUNCATING | {"<<<"}
SCRATCH_WALK_LIMIT = 20000
ERASE_DISKUTIL = re.compile(r"^(erase\w*|zerodisk|randomdisk|securerase|secureerase|reformat|partitiondisk)$", re.I)
APFS_DELETE = re.compile(r"^(delete\w*|erase\w*)$", re.I)
DEVICE = re.compile(r"(^|/)(r?disk\d+(s\d+)*)$")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1.*?^\s*\2\s*$", re.M | re.S)
_HEREDOC_BODY = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)^\s*\2\s*$", re.M | re.S)
UNRESOLVED = object()
MKTEMP = re.compile(r"^\$\((?:/usr/bin/)?mktemp(?: -[dq]+)*(?: -t [\w.-]+)?\)")
SET_ELSEWHERE = r"\b(?:read|for|local|typeset|declare|unset|getopts|mapfile|select|printf)\b[^;&|\n]*\b%s\b"


class Ctx:
    """Where the data lives. The CLI builds it from the caller's home; tests build their own."""

    def __init__(self, home, **kw):
        self.home = home
        self.register = os.path.join(home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        self.data_root = os.path.join(home, "agent", "data")
        self.mac_scratch = os.path.join(home, "agent", "scratch")
        self.scratch_volume = None
        self.drive = DRIVE
        self.stick = STICK
        self.repo_parents = [os.path.join(home, p) for p in ("dev", "GitHub", os.path.join("Documents", "GitHub"))]
        self._rows = None
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError("unknown Ctx field %s" % k)
            setattr(self, k, v)

    def rows(self):
        """Live rows on the Mac or the drive with an absolute path. Unreadable: fail closed."""
        if self._rows is None:
            try:
                with open(self.register, newline="") as f:
                    self._rows = [r for r in csv.DictReader(f, delimiter="\t")
                                  if r.get("status") != "removed" and r.get("location") in ("mac", "drive")
                                  and os.path.isabs(r.get("path") or "")]
            except OSError:
                self._rows = None
                return None
        return self._rows


def under(path, top):
    path, top = os.path.normpath(path), os.path.normpath(top)
    return path == top or path.startswith(top.rstrip("/") + "/")


def overlaps(path, top):
    return under(path, top) or under(top, path)


def resolve(token, cwd, home):
    """Absolute real path of a command-line path, UNRESOLVED when it holds a variable or a
    substitution. A glob counts as the folder it expands in."""
    t = token
    if t.startswith("~"):
        t = home + t[1:] if t == "~" or t.startswith("~/") else t
    t = t.replace("${HOME}", home).replace("$HOME", home)
    if "$" in t or "`" in t or t.startswith("~"):
        return UNRESOLVED
    if any(c in t for c in "*?["):
        t = os.path.dirname(re.split(r"[*?\[]", t, 1)[0] + "x")
    p = t if os.path.isabs(t) else os.path.join(cwd, t)
    return os.path.realpath(p)


def scratch_root(ctx, path):
    roots = [ctx.mac_scratch] + ([ctx.scratch_volume] if ctx.scratch_volume else [])
    m = re.match(r"^(.*/\.claude/worktrees/[^/]+/\.claude/scratch)(/|$)", path)
    if m:
        roots.append(m.group(1))
    for r in roots:
        if under(path, r) and os.path.normpath(path) != os.path.normpath(r):
            return r
    return None


def other_worktree(path, row_path):
    """PATH lies in a worktree and the row's path is the main checkout around it: such a row is about
    folders of the main checkout. The worktree's own .claude/ and data/ have their own rules."""
    m = re.match(r"^(.*)/\.claude/worktrees/[^/]+(/|$)", path)
    return bool(m) and os.path.realpath(row_path) == m.group(1)


def data_path(ctx, path):
    """The reason path is a data path, or None."""
    if path is UNRESOLVED:
        return "target cannot be resolved (variable, substitution or stdin); treated as data"
    rows = ctx.rows()
    if rows is None:
        if os.path.exists(ctx.register):
            return "register %s not readable; every path is treated as data" % ctx.register
        rows = []
    for r in rows:
        if other_worktree(path, r["path"]):
            continue
        if overlaps(path, r["path"]):
            return "registered: %s (%s)" % (r["path"], r.get("dataset_id", ""))
    for top, what in ((ctx.data_root, "the data root"), (ctx.drive, "the Research drive"),
                      (ctx.stick, "the travel stick")):
        if overlaps(path, top):
            return "%s: %s" % (what, top)
    custody = os.path.join(ctx.home, "agent", "notes", "data-locations")
    if overlaps(path, custody):
        return "the register, custody state and logs (V1-A7): %s" % custody
    staging = os.path.join(ctx.home, "agent", "trash-staging")
    if overlaps(path, staging):
        return "the custody trash staging (D54/D55): %s" % staging
    if re.search(r"/\.claude/worktrees/[^/]+/\.claude(/|$)", path + "/"):
        return "a worktree's .claude/"
    for parent in ctx.repo_parents:
        if under(path, parent):
            rel = os.path.relpath(path, parent).split(os.sep)
            if "data" in rel[1:]:
                return "a data/ folder in a checkout"
            if rel[1:3] == [".claude", "receipts"]:
                return "receipts waiting for ingest (D41, V1-A7)"
            if rel[1:] in ([], [".claude"], [".claude", "worktrees"]) or (
                    len(rel) == 4 and rel[1:3] == [".claude", "worktrees"]):
                return "a whole checkout, worktree or .claude/ folder, which holds data"
    for parent in ctx.repo_parents:
        if under(parent, path):
            return "contains the checkouts under %s" % parent
    return None


def scratch_job(ctx, path):
    root = scratch_root(ctx, path)
    return os.path.join(root, os.path.relpath(path, root).split(os.sep)[0]) if root else None


def lease_created(job):
    """When the lease file came to be, as far as an agent cannot change it: its ctime (V4 re-check
    R2). The "created" value inside the file is the agent's own word, and the birth time follows a
    backdated mtime on APFS; the ctime is set by the system on every change. Rewriting a lease
    makes it younger, which only blocks more."""
    return os.lstat(os.path.join(job, LEASE_FILE)).st_ctime


def planted_lease(job):
    """What in the job folder is older than its lease, or None (V4-H4; the rule of custody.py
    gate_temporary: a lease added to an existing folder does not make it temporary)."""
    try:
        with open(os.path.join(job, LEASE_FILE)) as f:
            lease = json.load(f)
        float(lease["expires"])
    except (OSError, ValueError, KeyError, TypeError):
        return "the lease file (unreadable, or no expiry)"
    created = lease_created(job) - 2.0
    seen = 0
    for d, dirs, files in os.walk(job, followlinks=False):
        for n in [""] + dirs + files:
            if n == LEASE_FILE and d == job:
                continue
            seen += 1
            if seen > SCRATCH_WALK_LIMIT:
                return "more than %d entries, not checked" % SCRATCH_WALK_LIMIT
            q = os.path.join(d, n) if n else d
            try:
                st = os.lstat(q)
            except OSError:
                continue
            if min(getattr(st, "st_birthtime", st.st_mtime), st.st_mtime) < created:
                return q
    return None


def allowed_scratch(ctx, path):
    root = scratch_root(ctx, path)
    if not root or not os.path.isfile(os.path.join(root, ROOT_MARKER)):
        return False
    job = os.path.join(root, os.path.relpath(path, root).split(os.sep)[0])
    if not os.path.isfile(os.path.join(job, LEASE_FILE)):
        return False
    if planted_lease(job):
        return False
    return not any(under(r["path"], job) for r in (ctx.rows() or []))


def segments_ops(command):
    """Simple commands as (tokens, separator before it, subshell); None when the command cannot be
    parsed. Truncating redirections and herestrings stay in the tokens with their target (V4-H1,
    H3); other redirections are dropped with their target."""
    cmds = commands(_HEREDOC.sub(" ", command))
    if cmds is None:
        return None
    return [(c.words + [t for op, target in c.redirs if op in KEPT_REDIRS for t in (op, target)], c.sep, c.group)
            for c in cmds]


def split_redirs(words):
    """(words without kept redirections, [(operator, target)])."""
    out, redirs, i = [], [], 0
    while i < len(words):
        if words[i] in KEPT_REDIRS:
            if i + 1 < len(words):
                redirs.append((words[i], words[i + 1]))
            i += 2
        else:
            out.append(words[i])
            i += 1
    return out, redirs


def strip_wrappers(words):
    words, i = list(words), 0
    while i < len(words):
        w = words[i]
        base = w.rsplit("/", 1)[-1]
        if w in RESERVED or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
        elif base in WRAPPERS:
            takes = WRAPPER_ARGS.get(base, set())
            i += 1
            while i < len(words) and (words[i].startswith("-") or re.match(r"^\d+(\.\d+)?[smhd]?$", words[i])):
                a = words[i]
                split = None
                if base == "env" and a in ("-S", "--split-string") and i + 1 < len(words):
                    split, n = words[i + 1], 2
                elif base == "env" and (a.startswith("-S") or a.startswith("--split-string=")):
                    split, n = a[2:] if a.startswith("-S") else a.split("=", 1)[1], 1
                if split is not None:             # V4-H1: env -S 'rm -rf X' is rm -rf X
                    try:
                        words[i:i + n] = shlex.split(split)
                    except ValueError:
                        words[i:i + n] = [split]
                    break
                i += 2 if a in takes else 1
        else:
            break
    return words[i:]


def operands(args):
    out, end = [], False
    for a in args:
        if a == "--" and not end:
            end = True
        elif a.startswith("-") and not end:
            continue
        else:
            out.append(a)
    return out


class Judge:
    def __init__(self, ctx, cwd):
        self.ctx, self.cwd = ctx, cwd
        self.shape = False
        self.rm_vars = set()
        self.vars = {}

    def learn(self, words, command, certain):
        """Remember NAME=value words at the start of a command (V4-H1: r=rm; $r -rf X). The value is
        filled in later only when it is sure to hold: NAME is set once in the whole command, by a
        command of its own (not `NAME=x rm $NAME`, not after && or ||, not in a subshell), to plain
        text or a fresh temp folder."""
        certain = certain and all(w == "export" or re.match(r"^[A-Za-z_]\w*=", w) for w in words)
        for w in words:
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", w, re.S)
            if not m:
                if w == "export":
                    continue
                break
            name, value = m.group(1), m.group(2)
            if value.rsplit("/", 1)[-1] in RM_WORDS:
                self.rm_vars.add(name)
            self.vars.pop(name, None)
            if (not certain or len(re.findall(r"(?<![\w$])%s\+?=" % name, command)) != 1
                    or re.search(SET_ELSEWHERE % name, command)):
                continue
            value = MKTEMP.sub(lambda _: os.path.join(tempfile.gettempdir(), "mktemp"), self.fill(value))
            if "$" not in value and "`" not in value and not any(c in value for c in "*?[ \n"):
                self.vars[name] = self.ctx.home + value[1:] if value == "~" or value.startswith("~/") else value

    def fill(self, token):
        return re.sub(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))",
                      lambda m: self.vars.get(m.group(1) or m.group(2), m.group(0)), token)

    def overwrite(self, what, tokens):
        """Writing over an existing file or folder on a data path is a delete (V4-H3). A target that
        does not exist yet is a new file, not an overwrite; an unresolved one is not judged."""
        for t in tokens:
            p = self.res(t)
            if p is UNRESOLVED or not os.path.lexists(p):
                continue
            why = self.on_data(what, [p])
            if why:
                self.shape = True
                return why
        return None

    def landing(self, srcs, dst):
        """Where sources copied or moved to dst end up."""
        d = self.res(dst)
        if d is UNRESOLVED:
            return []
        if os.path.isdir(d) and not os.path.islink(d):
            return [os.path.join(d, os.path.basename(s.rstrip("/"))) for s in srcs]
        return [d]

    def piped_shell(self, words, prev, depth):
        """A shell reading its script from a pipe (V4-H1): judge an echo or printf upstream; an
        upstream the hook cannot read is treated as a delete."""
        if prev:
            up = strip_wrappers(split_redirs(prev)[0])
            cmd = up[0].rsplit("/", 1)[-1] if up else ""
            if cmd == "echo":
                return self.judge(" ".join(a for a in up[1:] if a not in ("-n", "-e", "-E")), depth=depth + 1)
            if cmd == "printf" and len(up) > 1:
                return self.judge(up[1].replace("\\n", "\n") + " " + " ".join(up[2:]), depth=depth + 1)
        self.shape = True
        return "%s reads a script from a pipe the hook cannot see; treated as a delete" % words[0]

    def res(self, tok):
        tok = self.fill(tok)
        if self.cwd is UNRESOLVED:     # after a cd the hook cannot follow, relative targets are unknown
            if not tok.startswith(("/", "~", "$HOME", "${HOME}")):
                return UNRESOLVED
            return resolve(tok, "/", self.ctx.home)
        return resolve(tok, self.cwd, self.ctx.home)

    def change_dir(self, words):
        """Follow cd/pushd/popd across the command (V1-A3)."""
        cmd = words[0].rsplit("/", 1)[-1]
        ops = operands(words[1:])
        if cmd == "popd" or (ops and ops[0] == "-"):
            self.cwd = UNRESOLVED
        elif not ops:
            self.cwd = self.ctx.home if cmd == "cd" else UNRESOLVED
        else:
            self.cwd = self.res(ops[0])

    def heredoc_shells(self, command, depth):
        """A heredoc read by a shell is a script: judge its body (V1-A5)."""
        for m in _HEREDOC_BODY.finditer(command):
            head = command[command.rfind("\n", 0, m.start()) + 1:m.start()]
            head = re.split(r"\|\||&&|[;|&(]", head)[-1]
            try:
                words = strip_wrappers(shlex.split(head))
            except ValueError:
                words = []
            if words and words[0].rsplit("/", 1)[-1] in SHELLS and "-c" not in words:
                why = self.judge(m.group(3), depth=depth + 1)
                if why:
                    return "heredoc run by %s: %s" % (words[0], why)
        return None

    def on_data(self, what, tokens):
        if not tokens:
            return "%s with no target it can see; treated as data" % what
        for t in tokens:
            p = self.res(t)
            if p is not UNRESOLVED and scratch_root(self.ctx, p):
                if not allowed_scratch(self.ctx, p):
                    job = scratch_job(self.ctx, p)
                    old = planted_lease(job) if job and os.path.isfile(os.path.join(job, LEASE_FILE)) else None
                    return "%s on %s: scratch job without the root marker or a lease file, or with a " \
                           "register row beneath%s" % (what, t, "; %s is older than its lease (V4-H4)" % old if old else "")
                continue
            why = data_path(self.ctx, p)
            if why:
                return "%s on %s: %s" % (what, t, why)
        return None

    def judge(self, command, depth=0):
        outer, self.vars = self.vars, {}        # an inner shell does not see variables that are not exported
        try:
            return self.judge_in(command, depth)
        finally:
            self.vars = outer

    def judge_in(self, command, depth):
        segs = segments_ops(command)
        if segs is None:
            if re.search(r"\b(rm|unlink|find|rsync|xargs|mv|chflags|git|diskutil|newfs\w*|hdiutil|dd)\b", command):
                self.shape = True
                return "command cannot be parsed and has a delete word; treated as a delete"
            return None
        if depth < 5:
            why = self.heredoc_shells(command, depth)
            if why:
                return why
        every = [t for s in segs for t in s[0] if t not in KEPT_REDIRS]
        prev, cwds = None, {(): self.cwd}
        for seg, sep, group in segs:
            if group not in cwds:               # a subshell starts where its parent is now
                cwds[group] = next(cwds[group[:n]] for n in range(len(group), -1, -1) if group[:n] in cwds)
            self.cwd = cwds[group]
            seg, redirs = split_redirs(seg)
            self.learn(seg, command, sep not in ("&&", "||", "|", "|&") and not group)
            for op, target in redirs:           # V4-H3: > onto existing data
                if op in TRUNCATING:
                    why = self.overwrite("redirection %s" % op, [target])
                    if why:
                        return why
            words = strip_wrappers(seg)
            here = [t for op, t in redirs if op == "<<<"]
            if words and words[0].rsplit("/", 1)[-1] in ("cd", "pushd", "popd"):
                self.change_dir(words)
                cwds[group] = self.cwd
            elif words and words[0].rsplit("/", 1)[-1] in SHELLS and depth < 5 and not self.shell_c(words[1:]):
                script = [a for a in words[1:] if not a.startswith(("-", "+"))]
                if here:                        # V4-H1: bash <<< 'rm -rf X'
                    why = self.judge(here[0], depth=depth + 1)
                elif sep in ("|", "|&") and not script:
                    why = self.piped_shell(words, prev, depth)
                else:
                    why = None
                if why:
                    return why
            else:
                why = self.simple(words, every, depth)
                if why:
                    return why
            prev = seg
        return None

    @staticmethod
    def shell_c(args):
        """The command string of `sh -c`, or None. A -c (or a cluster such as -ec, V4-H1) anywhere
        in the arguments counts, so an option with a value (--rcfile F, -O name) cannot hide it
        (V4 re-check R1); the command is the first argument after it that is not an option."""
        for i, a in enumerate(args):
            if a == "-c" or re.match(r"^-[A-Za-z]*c[A-Za-z]*$", a):
                rest = [x for x in args[i + 1:] if x != "--" and not re.match(r"^[-+][A-Za-z]+$", x)]
                return rest[0] if rest else ""
        return None

    def simple(self, w, every, depth):
        if not w:
            return None
        first = w[0] = self.fill(w[0])
        if "$" in first or "`" in first or first.startswith("-"):
            return self.hidden(w)
        cmd = first.rsplit("/", 1)[-1]
        args = w[1:]
        if cmd in SHELLS and depth < 5:
            inner = self.shell_c(args)
            return self.judge(inner, depth=depth + 1) if inner else None
        if cmd == "eval" and depth < 5:
            return self.judge(" ".join(args), depth=depth + 1)
        if cmd == "osascript":
            text = " ".join(args)
            if "finder" in text.lower() and re.search(r"\b(delete|empty)\b", text, re.I):
                self.shape = True
                return self.on_data("osascript Finder delete", re.findall(r'POSIX file "([^"]+)"', text))
            return None
        if cmd in RM_WORDS:
            self.shape = True
            return self.on_data("rm", operands(args))
        if cmd == "rsync" and any(a.startswith("--delete") or a in ("--del", "--remove-source-files") for a in args):
            self.shape = True
            return self.on_data("rsync --delete", operands(args))
        if cmd == "rsync":
            ops = operands(args)
            if len(ops) < 2 or "--ignore-existing" in args or re.match(r"^[^/]*:", ops[-1]):
                return None
            return self.overwrite("rsync onto", [ops[-1]])
        if cmd == "find":
            ex = [i for i, a in enumerate(args) if a in ("-exec", "-execdir", "-ok", "-okdir")]
            deleting = "-delete" in args or any(i + 1 < len(args) and args[i + 1].rsplit("/", 1)[-1] in RM_WORDS
                                                for i in ex)
            for i in ex:                       # V1-A6: -exec sh -c '... rm ...'
                if (i + 3 < len(args) and args[i + 1].rsplit("/", 1)[-1] in SHELLS and args[i + 2] == "-c"
                        and depth < 5):
                    inner = Judge(self.ctx, self.cwd)
                    inner.judge(args[i + 3], depth=depth + 1)
                    deleting = deleting or inner.shape
            if deleting:
                self.shape = True
                starts, i = [], 0
                while i < len(args) and args[i] in ("-L", "-H", "-P", "-E", "-X", "-d", "-s", "-x", "-f"):
                    if args[i] == "-f" and i + 1 < len(args):     # V4-H1: options before the start path
                        starts.append(args[i + 1])
                        i += 1
                    i += 1
                for a in args[i:]:
                    if a.startswith("-") or a in ("(", "!"):
                        break
                    starts.append(a)
                return self.on_data("find -delete/-exec rm", starts or ["."])
            return None
        if cmd == "xargs":
            shell = [i for i, a in enumerate(args) if a.rsplit("/", 1)[-1] in SHELLS]
            removes = False
            if shell and depth < 5:              # V4-H1: xargs sh -c 'rm -rf "$@"'
                inner = Judge(self.ctx, self.cwd)
                inner.judge(" ".join(shlex.quote(a) for a in args[shell[0]:]), depth=depth + 1)
                removes = inner.shape
            if removes or any(a.rsplit("/", 1)[-1] in RM_WORDS for a in args):   # V1-A4: any option form
                self.shape = True
                paths = [t for t in every if t.startswith(("/", "~", "./", "../")) or "/" in t]
                return self.on_data("xargs rm", paths)
            return None
        if cmd == "mv":
            self.shape = True
            ops = operands(args)
            if len(ops) < 2:
                return None
            srcs, dst = ops[:-1], self.res(ops[-1])
            why = self.on_data("mv out of", srcs)
            if why:
                return why
            if not self.no_clobber(args):
                why = self.overwrite("mv onto", self.landing(srcs, ops[-1]))
                if why:
                    return why
            if dst is UNRESOLVED or scratch_root(self.ctx, dst) or any(
                    under(dst, r) for r in [self.ctx.mac_scratch] + ([self.ctx.scratch_volume] if self.ctx.scratch_volume else [])):
                for s in srcs:
                    sp = self.res(s)
                    if sp is UNRESOLVED or not scratch_root(self.ctx, sp):
                        return "mv from outside into a scratch root: %s -> %s" % (s, ops[-1])
            return None
        if cmd in ("cp", "gcp", "ln", "install", "ditto"):
            ops = operands(args)
            forced = any(a.startswith("-") and not a.startswith("--") and "f" in a for a in args)
            if len(ops) < 2 or (cmd == "ln" and not forced) or (cmd != "ln" and self.no_clobber(args)):
                return None
            return self.overwrite("%s onto" % cmd, self.landing(ops[:-1], ops[-1]))
        if cmd == "tee":
            if any(a in ("-a", "--append") for a in args):
                return None
            return self.overwrite("tee onto", operands(args))
        if cmd == "truncate":
            files, i = [], 0
            while i < len(args):
                if args[i] in ("-s", "-r"):
                    i += 2
                    continue
                if not args[i].startswith("-"):
                    files.append(args[i])
                i += 1
            return self.overwrite("truncate", files)
        if cmd in ("sed", "gsed") and any(a.startswith("-i") or a.startswith("--in-place") for a in args):
            return self.overwrite("sed -i", self.sed_files(args))
        if cmd == "chflags":
            self.shape = True
            ops = operands(args)
            return self.on_data("chflags", ops[1:] if ops else [])
        if cmd == "git":
            sub = self.git_sub(args)
            if sub[:1] == ["clean"] and not any(a in ("-n", "--dry-run") or (a.startswith("-") and not a.startswith("--") and "n" in a)
                                                for a in sub[1:]):
                self.shape = True
                return "git clean deletes ignored and untracked files in a worktree"
            if sub[:1] == ["stash"] and any(a in ("-a", "--all") for a in sub[1:]):
                self.shape = True
                return "git stash --all moves ignored files (a worktree's .claude/) into a stash (V4-H3)"
            if sub[:2] == ["worktree", "remove"] or sub[:2] == ["worktree", "prune"]:
                self.shape = True
                return "git worktree %s: worktrees are removed only by worktree_retire.py (T14)" % sub[1]
            return None
        if cmd == "diskutil":
            ops = [a for a in args if not a.startswith("-")]
            if ops and (ERASE_DISKUTIL.match(ops[0]) or
                        (ops[0].lower() in ("apfs", "cs", "ar") and len(ops) > 1 and APFS_DELETE.match(ops[1]))):
                self.shape = True
                return "diskutil %s: erase shape (M1)" % " ".join(ops[:2])
            return None
        if cmd.startswith("newfs"):
            self.shape = True
            return "%s: erase shape (M1)" % cmd
        if cmd == "dd" and any(a.startswith("of=/dev/") for a in args):
            self.shape = True
            return "dd onto a device: erase shape (M1)"
        if cmd == "dd":
            return self.overwrite("dd of=", [a[3:] for a in args if a.startswith("of=")])
        if cmd == "hdiutil":
            for a in args:
                p = "/-" if a.startswith("-") else self.res(a)
                if DEVICE.search(a) or p is not UNRESOLVED and under(p, self.ctx.drive):
                    self.shape = True
                    return "hdiutil on the drive or a disk device: erase shape (M1)"
            return None
        return None

    def hidden(self, w):
        """A command word built from a variable or a substitution (V4-H1): a variable known to hold
        rm is rm; otherwise any operand on a data path blocks."""
        m = re.match(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$", w[0])
        if m and m.group(1) in self.rm_vars:
            self.shape = True
            return self.on_data("rm (through $%s)" % m.group(1), operands(w[1:]))
        for t in operands(w[1:]):
            p = self.res(t)
            if p is UNRESOLVED:
                continue
            why = self.on_data("hidden command %s" % w[0], [t])
            if why:
                self.shape = True
                return why
        return None

    @staticmethod
    def no_clobber(args):
        return any(a == "--no-clobber" or (a.startswith("-") and not a.startswith("--") and "n" in a) for a in args)

    @staticmethod
    def sed_files(args):
        files, script_given, i = [], False, 0
        while i < len(args):
            a = args[i]
            if a in ("-e", "-f", "--expression", "--file"):
                script_given, i = True, i + 2
                continue
            if a == "-i" and i + 1 < len(args) and (args[i + 1] == "" or args[i + 1].startswith(".")):
                i += 2                            # BSD sed: -i SUFFIX
                continue
            if not a.startswith("-"):
                files.append(a)
            i += 1
        return files if script_given else files[1:]

    @staticmethod
    def git_sub(args):
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
                i += 2
            elif a.startswith("-"):
                i += 1
            else:
                return args[i:]
        return []


def judge(command, cwd, ctx):
    """(reason to block or None, whether the command has a delete shape at all)."""
    j = Judge(ctx, os.path.realpath(cwd))
    why = j.judge(command or "")
    return why, j.shape or why is not None


def main(argv):
    if len(argv) < 2 or argv[0] != "--cwd":
        print(__doc__)
        return 2
    command = " ".join(argv[2:]) if len(argv) > 2 else sys.stdin.read()
    why, _ = judge(command, argv[1], Ctx(os.path.expanduser("~")))
    if why:
        print(why)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
