#!/usr/bin/env python3
"""fixture_accounts.py: temporary test accounts for a staging run, with the password
never reaching the agent.

staging-verify builds the circumstances a test needs, and some tests need extra users (a
second facilitator, three participants). Those are FIXTURE accounts: created in a run's
setup, destroyed in the same run's teardown, never reused. This helper keeps their
passwords out of the agent's transcript, the way session_login.py does for the
purpose-made accounts the user creates:

  new     makes the username and email, generates a password inside this process and
          stores it straight in the macOS Keychain (on stdin to `security -i`, so it is
          never on a command line), and records the account in the fixtures file. Prints
          the username and email (not secret) and never the password.
  fill    (a Python function, for probes) types the password into a form field from
          inside the probe's own process: `fill(page, selector, target, username)`.
  retire  deletes the Keychain item and the session file and marks the entry retired.
          Removing the account in the app is a UI step the agent does first; say so
          with --app-removed, or the entry stays a LEFTOVER: it keeps its slot under
          fixture_max and `list` flags it. Run `retire --app-removed` again on a leftover
          once the app account is gone. A username is never reused, retired or not.
  list    the entries for a target, live first. Never a value.

The target must pass session_login.check_target (step 0: pre-agreed, not production,
staging label) before anything is created or filled.

Files, all under $AGENT_SESSIONS_DIR (default ~/.config/agent-sessions):
  staging-targets.json     the user's pre-agreed targets doc. READ ONLY here: an entry is
                           usable only if it sets "fixture_accounts": true; "fixture_max"
                           caps live accounts (default 10). This script never writes it.
  fixtures/<target>.json   written by this script, mode 600: username, email, role, run,
                           created/retired timestamps, Keychain service. Never a password
                           or a cookie. It grants nothing on its own.

Keychain item: service "agent-fixture-<target>", account = the username.
Username: agent-test-<YYYYMMDD>-<label>; email: <username>@example.org.

Honest limit, as for session-login: this keeps passwords out of transcripts by
convention. An agent running as the same user could read the Keychain itself. Never do so.

Usage:
    fixture_accounts.py new <target> <label> [--role ROLE] [--run RUN_ID]
    fixture_accounts.py retire <target> <username> [--app-removed]
    fixture_accounts.py list <target>

Exit codes: 0 ok, 1 refused or failed, 2 configuration problem.
Stdlib only; runs on /usr/bin/python3 (3.9).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import re
import secrets
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import session_login as _sl  # noqa: E402  (sessions_dir, _write_private, keychain_*)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
LABEL_RE = re.compile(r"^[a-z0-9]{1,24}$")
EMAIL_DOMAIN = "example.org"
DEFAULT_MAX = 10
PASSWORD_BYTES = 24  # token_urlsafe(24) -> 32 characters from [A-Za-z0-9_-]


class ConfigError(Exception):
    pass


class Refused(Exception):
    pass


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def keychain_service(target: str) -> str:
    return f"agent-fixture-{target}"


def fixtures_file(target: str) -> pathlib.Path:
    return _sl.sessions_dir() / "fixtures" / f"{target}.json"


def state_path(target: str, username: str) -> pathlib.Path:
    return _sl.sessions_dir() / "fixtures" / target / f"{username}.state.json"


def load_target(target: str) -> dict:
    """The target's entry in the user's pre-agreed doc; refuses unless fixtures are allowed."""
    if not NAME_RE.match(target):
        raise ConfigError(f"target name {target!r} must match {NAME_RE.pattern}")
    try:
        entry = _sl.check_target(target)["entry"]  # step 0: same check as every sign-in path
    except _sl.TargetRefused as e:
        raise Refused(str(e))
    except _sl.ConfigError as e:
        raise ConfigError(str(e))
    if entry.get("fixture_accounts") is not True:
        raise Refused(f"target {target!r} does not allow fixture accounts (fixture_accounts is not true)")
    return entry


def load_entries(target: str) -> list[dict]:
    f = fixtures_file(target)
    if not f.exists():
        return []
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{f} is not valid JSON: {e}")
    accounts = data.get("accounts", []) if isinstance(data, dict) else None
    if not isinstance(accounts, list) or not all(isinstance(e, dict) and "username" in e for e in accounts):
        raise ConfigError(f"{f} must hold {{\"accounts\": [{{\"username\": ...}}, ...]}}")
    return list(accounts)


def is_leftover(e: dict) -> bool:
    """Retired here, but nobody confirmed the account is gone from the app."""
    return bool(e.get("retired_at")) and not e.get("app_removed")


def save_entries(target: str, entries: list[dict]) -> None:
    _sl._write_private(fixtures_file(target), {"target": target, "accounts": entries})


def keychain_store(service: str, account: str, password: str) -> bool:
    """Store via `security -i` on stdin: the password never appears in argv or the output.

    Service, account and password are all from [A-Za-z0-9_-] (checked by the callers and by
    token_urlsafe), so no quoting is needed inside the interactive command line.
    """
    for v in (service, account, password):
        if not re.match(r"^[A-Za-z0-9_-]+$", v):
            raise ValueError("refusing to pass a value that would need quoting to security -i")
    cmd = f"add-generic-password -U -s {service} -a {account} -w {password}\n"
    r = subprocess.run(["/usr/bin/security", "-i"], input=cmd, capture_output=True, text=True)
    del cmd
    return r.returncode == 0


def keychain_delete(service: str, account: str) -> bool:
    r = subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", service, "-a", account],
                       capture_output=True, text=True)
    return r.returncode == 0


def new(target: str, label: str, *, role: str = "lowest", run: str = "",
        today: _dt.date | None = None, store=keychain_store) -> int:
    entry = load_target(target)
    if not LABEL_RE.match(label):
        raise ConfigError(f"label {label!r} must match {LABEL_RE.pattern}")
    username = f"agent-test-{(today or _dt.date.today()).strftime('%Y%m%d')}-{label}"
    entries = load_entries(target)
    if any(e["username"] == username for e in entries):
        # Never reuse a username, even a retired one: an app account under that name may
        # still exist, and the new run would inherit its state.
        raise Refused(f"{username} was already used on {target}; use another label")
    # Leftovers (retired here, not confirmed gone from the app) still occupy a slot.
    held = [e for e in entries if not e.get("retired_at") or is_leftover(e)]
    cap = entry.get("fixture_max", DEFAULT_MAX)
    if len(held) >= cap:
        raise Refused(f"{target} already has {len(held)} live or leftover fixture accounts "
                      f"(fixture_max {cap}); remove leftovers in the app, then "
                      f"`retire --app-removed`")
    service = keychain_service(target)
    password = secrets.token_urlsafe(PASSWORD_BYTES)
    ok = store(service, username, password)
    del password
    if not ok:
        print(f"fail: could not store the password in the Keychain (service {service})", file=sys.stderr)
        return 1
    email = f"{username}@{EMAIL_DOMAIN}"
    entries.append({"username": username, "email": email, "role": role, "run": run,
                    "keychain_service": service, "created_at": _now(), "retired_at": None,
                    "app_removed": False})
    save_entries(target, entries)
    print(f"ok: {username} <{email}> on {target}; password in Keychain service {service} "
          f"(not shown). Create it in the app through the UI, typing the password only with fill().")
    return 0


def fill(page, selector: str, target: str, username: str, *, get_password=_sl.keychain_password) -> None:
    """For probes: type a fixture account's password into a form field. Returns nothing.

    `page` is anything with Playwright's `.fill(selector, value)` (a Page, Frame or Locator's
    owner). The password stays inside the probe process: never print, log or screenshot it
    (mask password fields before any capture).
    """
    load_target(target)
    if not any(e["username"] == username and not e.get("retired_at") for e in load_entries(target)):
        raise Refused(f"{username} is not a live fixture account on {target}")
    password = get_password(keychain_service(target), username)
    if not password:
        raise Refused(f"no Keychain item for {username} on {target}")
    try:
        page.fill(selector, password)
    finally:
        del password


def retire(target: str, username: str, *, app_removed: bool = False, delete=keychain_delete) -> int:
    if not NAME_RE.match(target):
        raise ConfigError(f"target name {target!r} must match {NAME_RE.pattern}")
    entries = load_entries(target)
    leftover = [e for e in entries if e["username"] == username and is_leftover(e)]
    if leftover and app_removed:
        # A leftover whose app account was removed later: record that, nothing else to do.
        leftover[0]["app_removed"] = True
        leftover[0]["app_removed_at"] = _now()
        save_entries(target, entries)
        print(f"ok: {username} on {target} marked removed from the app")
        return 0
    match = [e for e in entries if e["username"] == username and not e.get("retired_at")]
    if not match:
        why = ("already retired; it is a LEFTOVER until you remove it in the app and pass "
               "--app-removed" if leftover else "not a live fixture account")
        print(f"fail: {username} on {target}: {why}", file=sys.stderr)
        return 1
    e = match[0]
    deleted = delete(e["keychain_service"], username)
    sp = state_path(target, username)
    if sp.exists():
        sp.unlink()
    e["retired_at"] = _now()
    e["app_removed"] = bool(app_removed)
    save_entries(target, entries)
    notes = []
    if not deleted:
        notes.append("Keychain item was already gone")
    if not app_removed:
        notes.append("LEFTOVER: the account may still exist in the app; remove it through the UI "
                     "or report it to the user")
    print(f"ok: {username} retired on {target}" + (f" ({'; '.join(notes)})" if notes else ""))
    return 0


def list_entries(target: str) -> int:
    if not NAME_RE.match(target):
        raise ConfigError(f"target name {target!r} must match {NAME_RE.pattern}")
    entries = load_entries(target)
    for e in sorted(entries, key=lambda x: (bool(x.get("retired_at")), x["username"])):
        if not e.get("retired_at"):
            state = "LIVE"
        elif e.get("app_removed"):
            state = "retired"
        else:
            state = "LEFTOVER: retired locally; app account may remain"
        print(f"{e['username']}\t{e['email']}\t{e.get('role', '')}\trun={e.get('run', '')}\t{state}")
    if not entries:
        print(f"no fixture accounts recorded for {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new")
    n.add_argument("target")
    n.add_argument("label")
    n.add_argument("--role", default="lowest")
    n.add_argument("--run", default="")
    r = sub.add_parser("retire")
    r.add_argument("target")
    r.add_argument("username")
    r.add_argument("--app-removed", action="store_true")
    li = sub.add_parser("list")
    li.add_argument("target")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "new":
            return new(a.target, a.label, role=a.role, run=a.run)
        if a.cmd == "retire":
            return retire(a.target, a.username, app_removed=a.app_removed)
        return list_entries(a.target)
    except ConfigError as e:
        print(f"config: {e}", file=sys.stderr)
        return 2
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
