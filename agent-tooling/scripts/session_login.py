#!/usr/bin/env python3
"""session_login.py — sign an agent in to a test environment without the password
ever reaching the agent.

The password lives in the macOS Keychain. This script reads it, posts the login,
checks that the session works, and saves the session cookie as a Playwright
`storage_state` file. It prints only ok / fail lines: never the password, and
never the cookie value. Agents then open browsers with that file
(`browser.new_context(storage_state=path)`), so they act signed in without
having seen any credential.

What this does and does not protect (be honest with the user about it):
  - It keeps the password out of transcripts BY CONVENTION. Any agent running as
    the same user could still run `security find-generic-password -w` itself.
    This is not containment.
  - The saved session file is itself a credential (a session token). Mode 600,
    outside every repo. Whether it can be revoked depends on the app: a plain
    signed cookie with no server-side session stays valid until the account is
    removed or demoted, or the app's signing key changes.

Profiles live OUTSIDE the repo (this repo is public: no hostnames or account
names in it): `$AGENT_SESSIONS_DIR/profiles.json`, default
`~/.config/agent-sessions/profiles.json`:

    {
      "<profile>": {
        "base_url": "https://staging.example.org",
        "login_path": "/admin/login",
        "account": "agent-test@example.org",
        "keychain_service": "agent-<profile>",
        "check_path": "/api/some-endpoint-that-needs-login"
      }
    }

Optional per profile: "user_field" (default "username"), "password_field"
(default "password"), "success_field"/"success_value" (default "status"/"ok":
the login answers JSON and this field must have this value).

The user stores the password once, in their own terminal (prompts, no echo):

    security add-generic-password -s agent-<profile> -a <account> -w

Usage:
    session_login.py <profile>           # log in, verify, save session
    session_login.py --check <profile>   # is everything in place? (no network, no values)
    session_login.py --list              # profile names and their session files
    session_login.py --fixture <target>/<username>
                                         # sign in as a temporary fixture account
    session_login.py --dev-login <target>/<username>
                                         # sign in through a signed dev-login link

Fixture accounts (staging-verify) are made by fixture_accounts.py, not listed in
profiles.json. --fixture builds the profile from the user's pre-agreed
`staging-targets.json` (the target's base_url and its "fixture_login" block: login_path,
check_path and the optional fields above) plus the live entry in
`fixtures/<target>.json`, and saves the session to
`fixtures/<target>/<username>.state.json`. It refuses a target whose doc entry does not
set "fixture_accounts": true, and a username that is not a live fixture account.

Dev-login (staging-verify): some staging apps let a fixed set of test users sign in by
opening a signed link, `/dev/login/<username>?token=<secret>`, instead of the real
(often third-party OAuth) sign-in. The token is a per-user secret that works like a
password, so it lives in the Keychain the same way (service from the doc, account =
username). `--dev-login <target>/<username>` reads two docs the user wrote, both in
$AGENT_SESSIONS_DIR:

  staging-targets.json   the target's base_url; refused if its host is a production host
                         or its first label does not match label_pattern
  test-users.json        {"targets": {"<target>": {
                            "login": {"kind": "dev-login",
                                      "path": "/dev/login/{username}?token={secret}",
                                      "keychain_service": "...",
                                      "check_path": "/api/v1/session",
                                      "check_user_field": "data.user.username",
                                      "version_field": "data.gitVersion"},   (optional)
                            "users": [{"username": "..."}, ...]}}}

It opens the link without following the redirect, requires a 302/303 that stays on the
target and sets a cookie, then requires `check_path` to answer JSON whose
`check_user_field` equals the username. The session goes to
`devlogin/<target>/<username>.state.json`. The link is never printed, not even on failure.

Exit codes: 0 ok, 1 login or check failed, 2 configuration problem.

Stdlib only; runs on /usr/bin/python3 (3.9).
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_S = 30


def sessions_dir() -> pathlib.Path:
    d = os.environ.get("AGENT_SESSIONS_DIR")
    return pathlib.Path(d).expanduser() if d else pathlib.Path.home() / ".config" / "agent-sessions"


def state_path(profile: str) -> pathlib.Path:
    return sessions_dir() / f"{profile}.state.json"


class ConfigError(Exception):
    pass


def load_profile(name: str) -> dict:
    f = sessions_dir() / "profiles.json"
    try:
        profiles = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no profiles file at {f}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{f} is not valid JSON: {e}")
    if name not in profiles:
        raise ConfigError(f"no profile {name!r} in {f} (have: {', '.join(sorted(profiles)) or 'none'})")
    return _check_url(dict(profiles[name]), f"profile {name!r}")


def keychain_password(service: str, account: str) -> str | None:
    """The password, or None if there is no such Keychain item. Never logged."""
    r = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return None
    return r.stdout.rstrip("\n")


def keychain_has(service: str, account: str) -> bool:
    """Presence only: without -w the value is not printed (we discard output anyway)."""
    r = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account],
        capture_output=True, text=True,
    )
    return r.returncode == 0


def _opener(jar: http.cookiejar.CookieJar) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _storage_state(jar: http.cookiejar.CookieJar, host: str) -> dict:
    cookies = []
    for c in jar:
        # CookieJar files a dotless host such as localhost under "localhost.local".
        domain = host if c.domain == host + ".local" else c.domain
        cookies.append({
            "name": c.name,
            "value": c.value,
            "domain": domain,
            "path": c.path or "/",
            "expires": float(c.expires) if c.expires else -1,
            "httpOnly": bool(c.has_nonstandard_attr("HttpOnly") or c.has_nonstandard_attr("httponly")),
            "secure": bool(c.secure),
            "sameSite": "Lax",
        })
    return {"cookies": cookies, "origins": []}


def _write_private(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _check_url(p: dict, label: str) -> dict:
    missing = [k for k in ("base_url", "login_path", "account", "keychain_service", "check_path") if not p.get(k)]
    if missing:
        raise ConfigError(f"{label} is missing: {', '.join(missing)}")
    p["base_url"] = p["base_url"].rstrip("/")
    u = urllib.parse.urlparse(p["base_url"])
    if not (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1"))):
        raise ConfigError(f"{label}: base_url must be https (plain http only for localhost)")
    return p


def load_fixture_profile(spec: str) -> tuple[dict, pathlib.Path]:
    """Profile and session path for `<target>/<username>`, from the targets doc + fixtures file."""
    import fixture_accounts as fa  # local import: fixture_accounts imports this module
    target, sep, username = spec.partition("/")
    if not sep or not username:
        raise ConfigError("--fixture takes <target>/<username>")
    try:
        entry = fa.load_target(target)
        live = [e for e in fa.load_entries(target) if e["username"] == username and not e.get("retired_at")]
    except (fa.ConfigError, fa.Refused) as e:
        raise ConfigError(str(e))
    if not live:
        raise ConfigError(f"{username} is not a live fixture account on {target}")
    fl = entry.get("fixture_login")
    if not isinstance(fl, dict):
        raise ConfigError(f"target {target!r} has no fixture_login block in the targets doc")
    p = dict(fl)
    p.update(base_url=entry.get("base_url", ""), account=username,
             keychain_service=live[0]["keychain_service"])
    return _check_url(p, f"fixture {spec!r}"), fa.state_path(target, username)


def login(name: str, *, get_password=keychain_password) -> int:
    return _login(load_profile(name), name, state_path(name), get_password=get_password)


def login_fixture(spec: str, *, get_password=keychain_password) -> int:
    p, out = load_fixture_profile(spec)
    return _login(p, spec, out, get_password=get_password)


def _login(p: dict, name: str, out: pathlib.Path, *, get_password=keychain_password) -> int:
    password = get_password(p["keychain_service"], p["account"])
    if not password:
        print(f"fail: no Keychain item for service {p['keychain_service']!r} and the profile's account. "
              f"Store it in your own terminal: security add-generic-password "
              f"-s {p['keychain_service']} -a <account> -w", file=sys.stderr)
        return 2

    jar = http.cookiejar.CookieJar()
    op = _opener(jar)
    body = json.dumps({p.get("user_field", "username"): p["account"],
                       p.get("password_field", "password"): password}).encode()
    del password
    req = urllib.request.Request(p["base_url"] + p["login_path"], data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with op.open(req, timeout=TIMEOUT_S) as r:
            answer = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        print(f"fail: login answered HTTP {e.code}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"fail: could not reach the login ({type(e).__name__})", file=sys.stderr)
        return 1
    except json.JSONDecodeError:
        print("fail: login did not answer JSON", file=sys.stderr)
        return 1
    finally:
        del body

    field, want = p.get("success_field", "status"), p.get("success_value", "ok")
    if answer.get(field) != want:
        # The app's error code (e.g. invalid_credentials) is safe to show; nothing else is.
        code = answer.get("error")
        code = code if isinstance(code, str) and len(code) <= 64 else "unknown"
        print(f"fail: login refused ({code}). Not retrying: repeated failures can lock the account.",
              file=sys.stderr)
        return 1
    if not any(True for _ in jar):
        print("fail: login said ok but set no cookie", file=sys.stderr)
        return 1

    check_url = p["base_url"] + p["check_path"]
    try:
        with op.open(urllib.request.Request(check_url, headers={"Accept": "application/json"}),
                     timeout=TIMEOUT_S) as r:
            final = r.geturl()
            status = r.status
            r.read()
    except urllib.error.HTTPError as e:
        print(f"fail: signed in, but {p['check_path']} answered HTTP {e.code}; session not saved",
              file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"fail: signed in, but the check request failed ({type(e).__name__}); session not saved",
              file=sys.stderr)
        return 1
    if p["login_path"] in urllib.parse.urlparse(final).path:
        print(f"fail: {p['check_path']} redirected to the login page; session not saved", file=sys.stderr)
        return 1

    _write_private(out, _storage_state(jar, urllib.parse.urlparse(p["base_url"]).hostname or ""))
    print(f"ok: {name} signed in; {p['check_path']} -> {status}; session saved to {out} (mode 600)")
    return 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # surface the 3xx as an HTTPError instead
        return None


def _read_doc(name: str) -> dict:
    f = sessions_dir() / name
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no {name} at {f}; the user writes it, not an agent")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{f} is not valid JSON: {e}")
    if not isinstance(data, dict):
        raise ConfigError(f"{f} must hold a JSON object")
    return data


def _dig(obj, dotted: str):
    for part in dotted.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


def dev_login_state_path(target: str, username: str) -> pathlib.Path:
    return sessions_dir() / "devlogin" / target / f"{username}.state.json"


def load_dev_login(spec: str) -> dict:
    """Everything --dev-login needs, from the two user-written docs. Raises ConfigError."""
    import re
    target, sep, username = spec.partition("/")
    if not sep or not re.fullmatch(r"[A-Za-z0-9_.-]+", target or "") \
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", username or ""):
        raise ConfigError("--dev-login takes <target>/<username> (letters, digits, _ . - only)")

    targets = _read_doc("staging-targets.json")
    entry = (targets.get("targets") or {}).get(target)
    if not isinstance(entry, dict):
        raise ConfigError(f"target {target!r} is not in the pre-agreed staging-targets.json")
    base = _check_url({"base_url": entry.get("base_url", ""), "login_path": "-", "account": "-",
                       "keychain_service": "-", "check_path": "-"}, f"target {target!r}")["base_url"]
    host = (urllib.parse.urlparse(base).hostname or "").lower()
    prod = {h.lower() for h in targets.get("production_hosts", []) if isinstance(h, str)}
    if host in prod:
        raise ConfigError(f"target {target!r} points at a production host; refused")
    pat = targets.get("label_pattern")
    if pat and not re.search(pat, host.split(".")[0]):
        raise ConfigError(f"target {target!r}: host label does not match label_pattern; refused")

    users_doc = _read_doc("test-users.json")
    t = (users_doc.get("targets") or {}).get(target)
    if not isinstance(t, dict):
        raise ConfigError(f"target {target!r} is not in test-users.json")
    lg = t.get("login")
    if not isinstance(lg, dict) or lg.get("kind") != "dev-login":
        raise ConfigError(f"test-users.json: {target!r} has no login block of kind dev-login")
    missing = [k for k in ("path", "keychain_service", "check_path", "check_user_field") if not lg.get(k)]
    if missing:
        raise ConfigError(f"test-users.json: {target!r} login block is missing: {', '.join(missing)}")
    path = lg["path"]
    if not path.startswith("/") or "{username}" not in path or "{secret}" not in path:
        raise ConfigError("test-users.json: login path must start with / and contain {username} and {secret}")
    if not str(lg["check_path"]).startswith("/"):
        raise ConfigError("test-users.json: check_path must start with /")
    names = [u.get("username") for u in t.get("users", []) if isinstance(u, dict)]
    if username not in names:
        raise ConfigError(f"{username!r} is not a listed test user for {target!r} (have: {', '.join(map(str, names)) or 'none'})")
    return {"target": target, "username": username, "base_url": base, "host": host,
            "path": path, "keychain_service": lg["keychain_service"],
            "check_path": lg["check_path"], "check_user_field": lg["check_user_field"],
            "version_field": lg.get("version_field")}


def login_dev(spec: str, *, get_secret=keychain_password) -> int:
    c = load_dev_login(spec)
    secret = get_secret(c["keychain_service"], c["username"])
    if not secret:
        print(f"fail: no Keychain item for service {c['keychain_service']!r}, account {c['username']!r}. "
              f"Store it in your own terminal: security add-generic-password -U "
              f"-s {c['keychain_service']} -a {c['username']} -w", file=sys.stderr)
        return 2
    url = c["base_url"] + c["path"].format(username=urllib.parse.quote(c["username"], safe=""),
                                            secret=urllib.parse.quote(secret, safe=""))
    del secret

    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect())
    try:
        with op.open(urllib.request.Request(url), timeout=TIMEOUT_S) as r:
            code, location = r.status, None
    except urllib.error.HTTPError as e:
        code, location = e.code, e.headers.get("Location")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"fail: could not reach the dev-login route ({type(e).__name__})", file=sys.stderr)
        return 1
    finally:
        del url

    hint = {403: "wrong token (the route is on)", 404: "route off, or unknown user",
            429: "rate-limited; wait before trying again"}.get(code, "")
    if code not in (302, 303):
        print(f"fail: dev-login answered HTTP {code}{' — ' + hint if hint else ''}; "
              f"expected a redirect. Not retrying.", file=sys.stderr)
        return 1
    dest = urllib.parse.urlparse(urllib.parse.urljoin(c["base_url"] + "/", location or ""))
    if (dest.hostname or "").lower() != c["host"]:
        print("fail: dev-login redirected off the target host; session not saved", file=sys.stderr)
        return 1
    if not any(True for _ in jar):
        print("fail: dev-login redirected but set no cookie", file=sys.stderr)
        return 1

    try:
        with op.open(urllib.request.Request(c["base_url"] + c["check_path"],
                                            headers={"Accept": "application/json"}), timeout=TIMEOUT_S) as r:
            answer = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        print(f"fail: signed in, but {c['check_path']} answered HTTP {e.code}; session not saved", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"fail: signed in, but the check request failed ({type(e).__name__}); session not saved",
              file=sys.stderr)
        return 1
    except json.JSONDecodeError:
        print(f"fail: {c['check_path']} did not answer JSON; session not saved", file=sys.stderr)
        return 1
    if _dig(answer, c["check_user_field"]) != c["username"]:
        print(f"fail: {c['check_path']} does not show {c['username']} as signed in; session not saved",
              file=sys.stderr)
        return 1

    out = dev_login_state_path(c["target"], c["username"])
    _write_private(out, _storage_state(jar, c["host"]))
    version = _dig(answer, c["version_field"]) if c.get("version_field") else None
    vtxt = f"; version {version}" if isinstance(version, str) and len(version) <= 64 else ""
    print(f"ok: {c['username']} signed in on {c['target']}{vtxt}; session saved to {out} (mode 600)")
    return 0


def check(name: str) -> int:
    p = load_profile(name)
    has_key = keychain_has(p["keychain_service"], p["account"])
    sp = state_path(name)
    print(f"profile {name}: Keychain item {'present' if has_key else 'MISSING'}; "
          f"session file {'present' if sp.exists() else 'absent'} ({sp})")
    return 0 if has_key else 1


def list_profiles() -> int:
    f = sessions_dir() / "profiles.json"
    try:
        profiles = json.loads(f.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        print(f"no readable profiles file at {f}")
        return 2
    for n in sorted(profiles):
        sp = state_path(n)
        print(f"{n}\t{sp}\t{'session present' if sp.exists() else 'no session'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("profile", nargs="?", help="log in with this profile")
    g.add_argument("--check", metavar="PROFILE", help="report what is in place, without values or network")
    g.add_argument("--list", action="store_true", help="list profiles and their session files")
    g.add_argument("--fixture", metavar="TARGET/USERNAME", help="sign in as a temporary fixture account")
    g.add_argument("--dev-login", metavar="TARGET/USERNAME",
                   help="sign in through a staging app's signed dev-login link")
    a = ap.parse_args(argv)
    try:
        if a.dev_login:
            return login_dev(a.dev_login)
        if a.list:
            return list_profiles()
        if a.check:
            return check(a.check)
        if a.fixture:
            return login_fixture(a.fixture)
        return login(a.profile)
    except ConfigError as e:
        print(f"config: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
