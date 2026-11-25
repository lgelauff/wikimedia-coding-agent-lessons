#!/usr/bin/env python3
"""Run the Wikimedia `mw` CLI the way agents may: read-only, paced, inside the boundary.

    python3 mw_agent.py codesearch search --output json onPageSaveComplete

- HOME is pointed at mwcli-home in the agent hub, so mw's config (it writes one on every
  run) stays inside the agent boundary instead of ~/Library/Application Support.
- --no-interaction is always added: no telemetry consent or login prompt is
  ever answered by an agent.
- Calls are spaced >= 1 s apart across processes (Wikimedia Robot policy,
  "Rules for other resources": concurrency 1, >= 1 s between requests), and
  Codesearch calls >= 30 s apart (its robots.txt `Crawl-delay: 30`; the Robot
  policy says to honour every robots.txt directive).
- Absolute URLs given to `mw api` must pass the Mandated Services Registry
  (policies/webfetch_mandated.decide), hosts and paths, so this wrapper never
  reaches further than the registry does.
- Command groups and verbs that write, authenticate, or open SSH are refused
  (see the wikimedia-dev-cli skill, tier C). Exit 2 with the reason.

Environment: MW_BIN (default bin/mw in the agent hub), MW_AGENT_HOME (default
mwcli-home in the agent hub). The agent hub is AGENT_HUB, else the folder
`agent` in the home directory.
"""
import fcntl
import json
import os
import sys
import time

AGENT = os.environ.get("AGENT_HUB") or os.path.join(os.path.expanduser("~"), "agent")
MW_BIN = os.environ.get("MW_BIN", os.path.join(AGENT, "bin", "mw"))
MW_HOME = os.environ.get("MW_AGENT_HOME", os.path.join(AGENT, "mwcli-home"))
SPACING_S = 1.0
# Per-group minimum spacing on top of SPACING_S (codesearch.wmcloud.org robots.txt).
GROUP_SPACING_S = {"codesearch": 30.0}

# gerrit, gitlab, phabricator: their robots.txt files disallow the API paths, but the
# Robot policy names these services under its automated-access rules, so read APIs are
# permitted (Lodewijk, 2026-11-24); robots.txt still governs their HTML pages.
ALLOWED_GROUPS = {"codesearch", "gerrit", "gitlab", "phabricator", "tools",
                  "analytics", "version", "help", "wiki", "api", "events"}
# `mw wiki`: only these second words; always anonymous (--anon is added).
WIKI_ALLOWED = {"page", "api", "rest"}
WIKI_PAGE_READS = {"categories", "diff", "get", "history", "info", "list"}
# Any of these tokens anywhere in the command path refuses it.
DENY_TOKENS = {
    # auth and secrets
    "auth", "login", "logout", "secrets", "token", "password", "oauthtoken",
    "ssh-key", "gpg-key", "sshkeys", "gpgkeys",
    # writes and state changes
    "create", "edit", "delete", "set", "assign", "mv", "move", "setprio",
    "setstatus", "priority", "status", "rmtag", "abandon", "restore", "rebase",
    "revert", "revert-submission", "submit", "merge", "publish", "ready",
    "private", "star", "unstar", "sign", "attention", "hashtags", "update",
    "approve", "close", "reopen", "note", "retry", "cancel", "run", "trigger",
    "upload", "fork", "clone", "archive", "transfer", "index",
    # generic write verbs in nested groups, and Gerrit change verbs that can set state
    # (refused even where a read form exists; use `gerrit api` GET for those reads)
    "add", "remove", "put", "post", "review", "vote", "reply", "comment",
    "wip", "message", "topic", "patch", "dotgitreview", "put", "bulk",
    # interactive / ssh
    "shell", "browse", "ssh", "mcp", "duo",
}
DENY_FLAGS = {"--password", "--auth-password", "--auth-user", "--password-stdin"}
# `mw wiki …` and `mw api …`: no request bodies, custom headers, tokens or saved logins.
WIKI_API_DENY_FLAGS = {"--input", "-H", "--header", "--token", "--profile",
                       "--username", "--password-file", "--realm"}
# `mw gerrit api` paths that are pages, not API (robots.txt governs them): the query UI,
# login, gitiles, and patch and archive downloads.
GERRIT_API_DENY_PREFIXES = ("q/", "login/", "plugins/gitiles")
GERRIT_API_DENY_PARTS = ("/patch?", "/archive?")

POLICIES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "policies")


def registry_block(url):
    """Block reason from the Mandated Services Registry for an absolute URL, or None."""
    sys.path.insert(0, POLICIES)
    try:
        import webfetch_mandated
    finally:
        sys.path.pop(0)
    registry = webfetch_mandated.load_registry()
    if registry is None:
        return "the Mandated Services Registry is unreadable"
    return webfetch_mandated.decide(url, registry)


def refuse(reason):
    print(f"mw_agent: REFUSED: {reason}", file=sys.stderr)
    sys.exit(2)


def check(args):
    words = [a for a in args if not a.startswith("-")]
    if not words:
        refuse("no command given")
    if words[0] not in ALLOWED_GROUPS:
        refuse(f"command group {words[0]!r} is not agent-allowed")
    if words[0] == "wiki" and (len(words) < 2 or words[1] not in WIKI_ALLOWED):
        refuse("mw wiki: only page/api/rest reads are agent-allowed")
    # (flag values count as words here, so a flag before the verb refuses: safe side)
    if words[0] == "wiki" and words[1] == "page" and (len(words) < 3 or words[2] not in WIKI_PAGE_READS):
        refuse(f"mw wiki page: only {sorted(WIKI_PAGE_READS)}; put the verb before any flags")
    if words[0] == "wiki" and words[1] == "rest" and (len(words) < 3 or words[2].lower() != "get"):
        refuse("mw wiki rest: GET only (mw wiki rest get PATH)")
    # only the command path is checked, not search terms or API paths
    path = words[:2] if words[0] in ("codesearch", "help", "version") else words[:4]
    if words[0] in ("gerrit", "gitlab") and len(words) > 1 and words[1] == "api":
        path = words[:2]
    for w in path:
        if w in DENY_TOKENS:
            refuse(f"{w!r} writes, authenticates or opens a shell (tier C)")
    for a in args:
        if a.split("=", 1)[0] in DENY_FLAGS:
            refuse(f"{a.split('=', 1)[0]} would put a credential on the command line")
    if words[0] in ("wiki", "api"):
        for a in args:
            name = a.split("=", 1)[0]
            if name in WIKI_API_DENY_FLAGS:
                refuse(f"{name} would send a body, a header, a token or a saved login")
    if words[0] == "api":
        method_get = False
        for i, a in enumerate(args):
            if a in ("-X", "--method") and i + 1 < len(args):
                method_get = args[i + 1].upper() == "GET"
            elif a.startswith("--method="):
                method_get = a.split("=", 1)[1].upper() == "GET"
        has_fields = any(a in ("-f", "--field") or a.startswith("--field=") for a in args)
        if has_fields and not method_get:
            refuse("mw api: fields select POST unless -X GET is given")
        target = words[1] if len(words) > 1 else ""
        if "://" in target:
            reason = registry_block(target)
            if reason:
                refuse(f"mw api: {target!r} is not an approved route: {reason}")
    if words[0] == "gerrit" and len(words) > 2 and words[1] == "api":
        gpath = words[2].lstrip("/")
        if gpath.startswith("r/"):
            gpath = gpath[2:]
        if gpath.startswith(GERRIT_API_DENY_PREFIXES) or any(p in gpath for p in GERRIT_API_DENY_PARTS):
            refuse(f"mw gerrit api: {words[2]!r} is a Gerrit page or download, not a read API path")
    if words[0] == "events" and len(words) > 1 and words[1] not in ("list", "info"):
        refuse("mw events: only list/info (tail is an unbounded stream)")
    # `mw gerrit api` / `mw gitlab api` / `mw api` / `mw wiki api`: GET only
    if "api" in words[:3]:
        for i, a in enumerate(args):
            if a in ("-X", "--method") and i + 1 < len(args) and args[i + 1].upper() != "GET":
                refuse("api calls are GET only")
            if a.startswith("--method=") and a.split("=", 1)[1].upper() != "GET":
                refuse("api calls are GET only")


def read_stamps(raw):
    """Last-call times from the lock file: {"*": t, "<group>": t}. Old files hold a float."""
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {}
    if isinstance(data, (int, float)):
        return {"*": float(data)}
    return {k: float(v) for k, v in data.items()} if isinstance(data, dict) else {}


def wait_for(stamps, group, now):
    """Seconds to wait before a call in `group`, given the last-call stamps. Pure."""
    wait = stamps.get("*", 0.0) + SPACING_S - now
    if group in GROUP_SPACING_S:
        wait = max(wait, stamps.get(group, 0.0) + GROUP_SPACING_S[group] - now)
    return max(wait, 0.0)


def pace(group):
    os.makedirs(MW_HOME, exist_ok=True)
    lock_path = os.path.join(MW_HOME, ".mw_agent.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # one mw call at a time across processes
    stamps = read_stamps(os.read(fd, 4096))
    wait = wait_for(stamps, group, time.time())
    if wait > 0:
        time.sleep(wait)
    return fd, stamps


def main():
    args = sys.argv[1:]
    check(args)
    if not os.access(MW_BIN, os.X_OK):
        refuse(f"{MW_BIN} not installed")
    group = next((a for a in args if not a.startswith("-")), "")
    fd, stamps = pace(group)
    env = dict(os.environ, HOME=MW_HOME)
    pid = os.fork()
    if pid == 0:
        first = next((a for a in args if not a.startswith("-")), "")
        extra = ["--anon"] if first == "wiki" and "--anon" not in args else []
        os.execve(MW_BIN, [MW_BIN, *args, "--no-interaction", *extra], env)
    _, status = os.waitpid(pid, 0)
    os.lseek(fd, 0, 0)
    os.ftruncate(fd, 0)
    now = time.time()
    stamps["*"] = now
    if group in GROUP_SPACING_S:
        stamps[group] = now
    os.write(fd, json.dumps(stamps).encode())
    os.close(fd)  # releases the lock
    sys.exit(os.waitstatus_to_exitcode(status))


if __name__ == "__main__":
    main()
