#!/usr/bin/env python3
"""harness_check.py: is what this machine runs the harness that this repo describes? (R14)

install.py --check covers the OpenCode config, one env var and the skill links. This looks at the
rest of the Claude side, where on 2026-12-19 a plugin nine versions old, missing git hooks and two
copies of the same guard had gone unseen for weeks. It only reads; it changes nothing.

Usage: harness_check.py [--home DIR] [--repo DIR]

Checks (one line each, "ok" or "FINDING" with what to do):
  plugin       the installed agent-tooling version is this repo's, and the files are the same; the
               same version with other files means that the version was not bumped, so nobody gets them
  pins         no old project-scope installs of the plugin
  git-hooks    commit-msg, pre-commit and pre-push run in this repo. pre-push finds its guards beside
               itself, so a copy or a link in another folder exits 0 and checks nothing
  duplicates   no hook is wired by hand in settings.json while the plugin wires it too
  attribution  settings.json says how commits are signed ("Prepared with Claude <model>", 2026-10-10)
  deny         ~/Data_pii and ~/.config/voice-samples are denied for the file tools
  allowlist    audit_allowlist.py finds no risky rule in the user's and this repo's settings

Exit 0: all ok. 1: findings. 2: a check could not be made (never reported as ok).
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audit_allowlist  # noqa: E402

PLUGIN = "agent-tooling@wikimedia-agent-tooling"
GIT_HOOKS = ("commit-msg", "pre-commit", "pre-push")
DENY = ("Read(~/Data_pii/**)", "Edit(~/Data_pii/**)",
        "Read(~/.config/voice-samples/**)", "Edit(~/.config/voice-samples/**)")


class CannotCheck(Exception):
    pass


def load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CannotCheck(f"{path}: {e}")


def git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)


class Check:
    def __init__(self, home: Path, repo: Path):
        self.home, self.repo, self.tool = home, repo, repo / "agent-tooling"
        self.env = dict(os.environ, HOME=str(home))

    def settings(self) -> dict:
        return load(self.home / ".claude" / "settings.json")

    def installs(self) -> list:
        data = load(self.home / ".claude" / "plugins" / "installed_plugins.json")
        return (data.get("plugins") or {}).get(PLUGIN) or []

    def plugin(self) -> list[str]:
        user = [e for e in self.installs() if e.get("scope") == "user"]
        if not user:
            return ["the plugin is not installed for the user: claude plugin install " + PLUGIN]
        have, want = user[0].get("version"), load(self.tool / ".claude-plugin" / "plugin.json").get("version")
        if have != want:
            return [f"installed {have}, this repo has {want}: claude plugin update {PLUGIN}, then restart the app"]
        listed = git(self.repo, "ls-files", "--", "agent-tooling")
        if listed.returncode:
            raise CannotCheck("git ls-files: " + listed.stderr.strip())
        cache = Path(user[0].get("installPath") or "")
        if not cache.is_dir():
            raise CannotCheck(f"the installed plugin folder {cache} is missing")
        other = []
        for f in listed.stdout.splitlines():
            rel = Path(f).relative_to("agent-tooling")
            here, there = self.tool / rel, cache / rel
            if here.is_file() and (not there.is_file() or not filecmp.cmp(here, there, shallow=False)):
                other.append(str(rel))
        if other:
            return [f"same version {have}, but {len(other)} file(s) differ ({', '.join(other[:3])}, ...): "
                    "bump the version in plugin.json, or an update brings nothing"]
        return []

    def pins(self) -> list[str]:
        old = [e for e in self.installs() if e.get("scope") != "user"]
        return [f"{len(old)} project-scope install(s), versions "
                f"{', '.join(sorted({str(e.get('version')) for e in old}))}: remove them, the user install is enough"] if old else []

    def git_hooks(self) -> list[str]:
        r = git(self.repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks", env=self.env)
        if r.returncode:
            raise CannotCheck("git rev-parse: " + r.stderr.strip())
        live, source, out = Path(r.stdout.strip()), self.tool / "git-hooks", []
        for name in GIT_HOOKS:
            f = live / name
            if not f.is_file():
                out.append(f"{name} is missing in {live}")
            elif not os.access(f, os.X_OK):
                out.append(f"{f} is not executable, so git skips it")
            elif not filecmp.cmp(f, source / name, shallow=False):
                out.append(f"{f} is not this repo's version")
            elif name == "pre-push" and os.path.realpath(live) != os.path.realpath(source):
                out.append(f"{f} is a copy: it cannot find its guards there and lets every push through")
        if out:
            out[-1] += f"; fix for this repo: git -C {self.repo} config core.hooksPath agent-tooling/git-hooks"
        return out

    @staticmethod
    def hook_names(config: dict) -> set:
        """(event, script name without extension) for every command hook."""
        names = set()
        for event, entries in (config.get("hooks") or {}).items():
            for e in entries:
                for h in e.get("hooks", []):
                    scripts = re.findall(r"([\w-]+)\.(?:py|sh)\b", h.get("command", ""))
                    if scripts:
                        names.add((event, scripts[-1]))    # the last one: fail_closed.sh wraps the gate
        return names

    def duplicates(self) -> list[str]:
        both = self.hook_names(self.settings()) & self.hook_names(load(self.tool / "hooks" / "hooks.json"))
        return [f"wired by hand in settings.json and by the plugin: {', '.join(sorted(n for _, n in both))}; "
                "remove the ones in settings.json"] if both and self.installs() else []

    def attribution(self) -> list[str]:
        commit = (self.settings().get("attribution") or {}).get("commit")
        if commit is None:
            return ['no "attribution" in settings.json, so every session is told to add Co-Authored-By']
        return ["attribution.commit adds a Co-Authored-By line"] if "co-authored-by" in commit.lower() else []

    def deny(self) -> list[str]:
        have = (self.settings().get("permissions") or {}).get("deny") or []
        missing = [d for d in DENY if d not in have]
        return [f"settings.json has no deny rule {', '.join(missing)}"] if missing else []

    def allowlist(self) -> list[str]:
        out = []
        for base in (self.home, self.repo):
            for name in ("settings.json", "settings.local.json"):
                f = base / ".claude" / name
                if f.exists():
                    found, error = audit_allowlist.audit(f)
                    if error and "no permissions block" not in error:
                        raise CannotCheck(error)
                    out += [x.replace("\n    ->", ":") for x in found]
        return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", type=Path, default=Path.home())
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    a = ap.parse_args(argv)
    c, findings, unchecked = Check(a.home, a.repo), 0, 0
    for name in ("plugin", "pins", "git_hooks", "duplicates", "attribution", "deny", "allowlist"):
        label = name.replace("_", "-")
        try:
            found = getattr(c, name)()
        except (CannotCheck, OSError) as e:
            unchecked += 1
            print(f"NOT CHECKED  {label}: {e}")
            continue
        findings += len(found)
        for f in found:
            print(f"FINDING      {label}: {f}")
        if not found:
            print(f"ok           {label}")
    print(f"harness_check: {findings} finding(s), {unchecked} check(s) not made")
    return 2 if unchecked else 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
