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

Data paths: every path at or under a live register row on the Mac or the drive, the data root
(~/agent/data), the drive (/Volumes/Research), a worktree's `.claude/`, and any `data/` folder in  (public-text: ok)
a checkout under the repo parents. A target that contains a data path counts too (`rm -r ~/agent`  (public-text: ok)
holds the data root). A target that cannot be resolved (a variable, a substitution, stdin for
`xargs`) counts as a data path: the hook fails closed.

Allowed, and nothing else: `rm` inside a scratch root (~/agent/scratch, a worktree's  (public-text: ok)
`.claude/scratch/` with the root marker) when the job folder holds a lease file and no register
row lies beneath; and `rm -r` of a build folder (node_modules, .venv, __pycache__, dist, build)
outside the data root, the drive and registered paths.

Honest limit: it matches command shapes. A script that calls shutil.rmtree, and the app's
buttons, are not seen (hence M1 and M1b).
"""
import csv
import os
import re
import shlex
import sys

LEASE_FILE = ".custody-lease"
ROOT_MARKER = ".custody-scratch-root"
DRIVE = "/Volumes/Research"
BUILD_DIRS = {"node_modules", ".venv", "__pycache__", "dist", "build"}
WRAPPERS = {"sudo", "doas", "env", "time", "nohup", "command", "exec", "builtin", "nice", "ionice",
            "stdbuf", "setsid", "timeout", "caffeinate", "gtimeout"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "|&", ";;"}
ERASE_DISKUTIL = re.compile(r"^(erase\w*|zerodisk|randomdisk|securerase|secureerase|reformat|partitiondisk)$", re.I)
APFS_DELETE = re.compile(r"^(delete\w*|erase\w*)$", re.I)
DEVICE = re.compile(r"(^|/)(r?disk\d+(s\d+)*)$")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1.*?^\s*\2\s*$", re.M | re.S)
_HEREDOC_BODY = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)^\s*\2\s*$", re.M | re.S)
UNRESOLVED = object()


class Ctx:
    """Where the data lives. The CLI builds it from the caller's home; tests build their own."""

    def __init__(self, home, **kw):
        self.home = home
        self.register = os.path.join(home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        self.data_root = os.path.join(home, "agent", "data")
        self.mac_scratch = os.path.join(home, "agent", "scratch")
        self.scratch_volume = None
        self.drive = DRIVE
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
        if overlaps(path, r["path"]):
            return "registered: %s (%s)" % (r["path"], r.get("dataset_id", ""))
    for top, what in ((ctx.data_root, "the data root"), (ctx.drive, "the Research drive")):
        if overlaps(path, top):
            return "%s: %s" % (what, top)
    custody = os.path.join(ctx.home, "agent", "notes", "data-locations")
    if overlaps(path, custody):
        return "the register, custody state and logs (V1-A7): %s" % custody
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


def allowed_scratch(ctx, path):
    root = scratch_root(ctx, path)
    if not root or not os.path.isfile(os.path.join(root, ROOT_MARKER)):
        return False
    job = os.path.join(root, os.path.relpath(path, root).split(os.sep)[0])
    if not os.path.isfile(os.path.join(job, LEASE_FILE)):
        return False
    return not any(under(r["path"], job) for r in (ctx.rows() or []))


def allowed_build(ctx, path):
    if path is UNRESOLVED or os.path.basename(path) not in BUILD_DIRS:
        return False
    if any(overlaps(path, r["path"]) for r in (ctx.rows() or [])):
        return False
    return not (overlaps(path, ctx.data_root) or overlaps(path, ctx.drive))


def newlines_to_separators(text):
    """A newline outside quotes ends a command (V1-A2); a backslash-newline joins lines."""
    out, quote, i = [], None, 0
    while i < len(text):
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\" and i + 1 < len(text):
            if text[i + 1] == "\n" and quote is None:
                out.append(" ")
                i += 2
                continue
            out.append(text[i:i + 2])
            i += 2
            continue
        elif quote == '"':
            if c == '"':
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "\n":
            out.append(";")
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def segments(command):
    """Simple commands as token lists; None when the command cannot be parsed."""
    text = newlines_to_separators(_HEREDOC.sub(" ", command))
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        return None
    out, cur, skip = [], [], False
    for t in tokens:
        if skip:
            skip = False
            continue
        if t in SEPARATORS:
            if cur:
                out.append(cur)
            cur = []
        elif t and set(t) <= set("<>&"):
            skip = True                      # a redirection and its target
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def strip_wrappers(words):
    i = 0
    while i < len(words):
        w = words[i]
        base = w.rsplit("/", 1)[-1]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
        elif base in WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or re.match(r"^\d+(\.\d+)?[smhd]?$", words[i])):
                i += 1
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

    def res(self, tok):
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

    def on_data(self, what, tokens, allow_build=False):
        if not tokens:
            return "%s with no target it can see; treated as data" % what
        for t in tokens:
            p = self.res(t)
            if allow_build and allowed_build(self.ctx, p):
                continue
            if p is not UNRESOLVED and scratch_root(self.ctx, p):
                if not allowed_scratch(self.ctx, p):
                    return "%s on %s: scratch job without the root marker or a lease file, or with a " \
                           "register row beneath" % (what, t)
                continue
            why = data_path(self.ctx, p)
            if why:
                return "%s on %s: %s" % (what, t, why)
        return None

    def judge(self, command, all_tokens=None, depth=0):
        segs = segments(command)
        if segs is None:
            if re.search(r"\b(rm|unlink|find|rsync|xargs|mv|chflags|git|diskutil|newfs\w*|hdiutil|dd)\b", command):
                self.shape = True
                return "command cannot be parsed and has a delete word; treated as a delete"
            return None
        if depth < 5:
            why = self.heredoc_shells(command, depth)
            if why:
                return why
        every = [t for s in segs for t in s]
        for seg in segs:
            words = strip_wrappers(seg)
            if words and words[0].rsplit("/", 1)[-1] in ("cd", "pushd", "popd"):
                self.change_dir(words)
                continue
            why = self.simple(words, every, depth)
            if why:
                return why
        return None

    def simple(self, w, every, depth):
        if not w:
            return None
        cmd = w[0].rsplit("/", 1)[-1]
        args = w[1:]
        if cmd in SHELLS and "-c" in args and depth < 5:
            i = args.index("-c")
            return self.judge(args[i + 1], depth=depth + 1) if i + 1 < len(args) else None
        if cmd == "eval" and depth < 5:
            return self.judge(" ".join(args), depth=depth + 1)
        if cmd in ("rm", "unlink"):
            self.shape = True
            return self.on_data("rm", operands(args), allow_build=True)
        if cmd == "rsync" and any(a.startswith("--delete") or a in ("--del", "--remove-source-files") for a in args):
            self.shape = True
            return self.on_data("rsync --delete", operands(args))
        if cmd == "find":
            ex = [i for i, a in enumerate(args) if a in ("-exec", "-execdir", "-ok", "-okdir")]
            deleting = "-delete" in args or any(i + 1 < len(args) and args[i + 1].rsplit("/", 1)[-1] in ("rm", "unlink")
                                                for i in ex)
            for i in ex:                       # V1-A6: -exec sh -c '... rm ...'
                if (i + 3 < len(args) and args[i + 1].rsplit("/", 1)[-1] in SHELLS and args[i + 2] == "-c"
                        and depth < 5):
                    inner = Judge(self.ctx, self.cwd)
                    inner.judge(args[i + 3], depth=depth + 1)
                    deleting = deleting or inner.shape
            if deleting:
                self.shape = True
                starts = []
                for a in args:
                    if a.startswith("-") or a in ("(", "!"):
                        break
                    starts.append(a)
                return self.on_data("find -delete/-exec rm", starts or ["."])
            return None
        if cmd == "xargs":
            if any(a.rsplit("/", 1)[-1] in ("rm", "unlink") for a in args):   # V1-A4: any option form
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
            if dst is UNRESOLVED or scratch_root(self.ctx, dst) or any(
                    under(dst, r) for r in [self.ctx.mac_scratch] + ([self.ctx.scratch_volume] if self.ctx.scratch_volume else [])):
                for s in srcs:
                    sp = self.res(s)
                    if sp is UNRESOLVED or not scratch_root(self.ctx, sp):
                        return "mv from outside into a scratch root: %s -> %s" % (s, ops[-1])
            return None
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
        if cmd == "hdiutil":
            for a in args:
                if DEVICE.search(a) or under(self.res(a) if not a.startswith("-") else "/-", self.ctx.drive):
                    self.shape = True
                    return "hdiutil on the drive or a disk device: erase shape (M1)"
            return None
        return None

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
