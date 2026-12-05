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
    session_login.py <profile> --target <target>
                                         # the same, after staging-verify's step 0 for <target>
    session_login.py --check <profile>   # is everything in place? (no network, no values)
    session_login.py --check-target <target>
                                         # step-0 report for a staging target (no network)
    session_login.py --list              # profile names and their session files
    session_login.py --fixture <target>/<username>
                                         # sign in as a temporary fixture account
    session_login.py --dev-login <target>/<username>
                                         # sign in through a signed dev-login link

Step 0 (staging-verify), one function for every path (check_target): the target is in the
user's staging-targets.json, its base_url is https, neither it nor an also_in_env host is in
production_hosts, and some host label other than the top-level domain matches
label_pattern (default DEFAULT_LABEL_PATTERN below). --fixture, --dev-login and
<profile> --target all run it; a plain <profile> sign-in still refuses a production host.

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

  staging-targets.json   the target's base_url; refused unless step 0 holds (above)
  test-users.json        {"targets": {"<target>": {
                            "login": {"kind": "dev-login",
                                      "path": "/dev/login/{username}?token={secret}",
                                      "keychain_service": "...",
                                      "check_path": "/api/v1/session",
                                      "check_user_field": "data.user.username",
                                      "version_field": "data.gitVersion"},   (optional)
                            "users": [{"username": "..."}, ...],
                            "standing_permission": {             (shared targets only)
                              "sign_in": true, "granted_on": "YYYY-MM-DD",
                              "target": "<target>",
                              "state_md": "$AGENT_NOTES_DIR/<project>/STATE.md"}}}}

On a shared target (`kind` not "sandbox" in the targets doc) dev-login is refused unless
the standing_permission block is present, dated, names this target, holds no other keys
(it covers sign-in only), and the STATE.md it names has a line under a "## Standing"
heading with the target, the date, "dev-login" and "sign-in". The grant itself is
Lodewijk's, typed in a chat; the block only mirrors it. Passing this check is never
approval for anything after sign-in.

It opens the link without following the redirect, requires a 302/303 that stays on the
target and sets a cookie, then requires `check_path` to answer JSON whose
`check_user_field` equals the username. The session goes to
`devlogin/<target>/<username>.state.json`. The link is never printed, not even on failure.

Exit codes: 0 ok, 1 login or check failed, 2 configuration problem.

Stdlib only; runs on /usr/bin/python3 (3.9).
"""
from __future__ import annotations

import argparse
import datetime
import http.cookiejar
import json
import os
import pathlib
import re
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


class TargetRefused(ConfigError):
    """The target fails a step-0 check (not pre-agreed, production, label, account)."""


# The playbook's default; the targets doc may override it with "label_pattern".
DEFAULT_LABEL_PATTERN = r"^(staging|stage|test|dev|qa|sandbox|preview)[0-9-]*$"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def staging_label_ok(host: str, pattern: str) -> bool:
    """True if ANY dot-separated label of `host`, not counting the top-level domain, matches.

    `test2.example.org` and `app.staging.example.org` pass the default; `example.dev` does
    not (only the TLD says dev), and neither does a bare `localhost` (it has no label
    besides the last one).
    """
    labels = host.lower().split(".")[:-1]
    return any(re.search(pattern, label) for label in labels)


def _account_roles(entry: dict) -> dict[str, dict]:
    """The target's `accounts`, as {profile: {purpose, role, ...}}. Accepts a dict keyed by
    profile, or a list of profile names or of objects with a "profile" field."""
    acc = entry.get("accounts") or []
    if isinstance(acc, dict):
        return {str(k): (v if isinstance(v, dict) else {}) for k, v in acc.items()}
    out: dict[str, dict] = {}
    for a in acc if isinstance(acc, list) else []:
        if isinstance(a, str):
            out[a] = {}
        elif isinstance(a, dict) and a.get("profile"):
            out[str(a["profile"])] = a
    return out


def _account_names(entry: dict) -> list[str]:
    return list(_account_roles(entry))


def check_target(target: str, *, profile: str | None = None) -> dict:
    """Step 0 of staging-verify, shared by every sign-in path and the drive script.

    Refuses (TargetRefused) unless `target` is in the user's staging-targets.json with an
    https base_url whose host is not a production host and has a label matching
    label_pattern (default DEFAULT_LABEL_PATTERN). With `profile`, the profile must also be
    listed under the target's `accounts`. Returns the facts the callers need.
    """
    if not _NAME_RE.fullmatch(target or "") or ".." in target:
        raise ConfigError(f"target name {target!r} must be letters, digits, _ . - only")
    doc = _read_doc("staging-targets.json")
    entry = (doc.get("targets") or {}).get(target)
    if not isinstance(entry, dict):
        raise TargetRefused(f"target {target!r} is not in the pre-agreed staging-targets.json")
    base = _check_url({"base_url": entry.get("base_url", ""), "login_path": "-", "account": "-",
                       "keychain_service": "-", "check_path": "-"}, f"target {target!r}")["base_url"]
    host = (urllib.parse.urlparse(base).hostname or "").lower()
    prod = {h.lower() for h in doc.get("production_hosts", []) if isinstance(h, str)}
    also = [str(h).lower() for h in entry.get("also_in_env", []) if isinstance(h, str)]
    for h in [host, *also]:
        if h in prod:
            raise TargetRefused(f"target {target!r} includes a production host; refused")
    pattern = doc.get("label_pattern") or DEFAULT_LABEL_PATTERN
    if not staging_label_ok(host, pattern):
        raise TargetRefused(f"target {target!r}: no host label matches label_pattern; refused")
    if profile is not None and profile not in _account_names(entry):
        raise TargetRefused(f"profile {profile!r} is not listed under accounts for target {target!r}")
    return {"target": target, "entry": entry, "base_url": base, "host": host,
            "also_in_env": also, "kind": entry.get("kind") or "shared",
            "production_hosts": sorted(prod)}


def production_hosts() -> set[str]:
    """The doc's production_hosts, or an empty set when there is no targets doc."""
    try:
        doc = _read_doc("staging-targets.json")
    except ConfigError:
        return set()
    return {h.lower() for h in doc.get("production_hosts", []) if isinstance(h, str)}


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
        entry = fa.load_target(target)  # runs check_target: step 0 holds here too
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


def load_profile_for(name: str, target: str | None = None) -> dict:
    """The profile, refused if its host is a production host; with `target`, step 0 as well:
    the target passes check_target, lists this profile under `accounts`, and the profile's
    host is the target's host or one of its also_in_env hosts."""
    p = load_profile(name)
    host = (urllib.parse.urlparse(p["base_url"]).hostname or "").lower()
    if host in production_hosts():
        raise TargetRefused(f"profile {name!r} points at a production host; refused")
    if target is not None:
        t = check_target(target, profile=name)
        if host != t["host"] and host not in t["also_in_env"]:
            raise TargetRefused(f"profile {name!r} is not on target {target!r}'s host; refused")
    return p


def login(name: str, *, target: str | None = None, get_password=keychain_password) -> int:
    return _login(load_profile_for(name, target), name, state_path(name), get_password=get_password)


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


def notes_dir() -> pathlib.Path:
    d = os.environ.get("AGENT_NOTES_DIR")
    return pathlib.Path(d).expanduser() if d else pathlib.Path.home() / "agent" / "notes"


STANDING_KEYS = {"sign_in", "granted_on", "target", "state_md", "note"}


def check_standing(target: str, users_entry: dict, kind: str) -> dict | None:
    """Option B (Lodewijk, 2026-12-05): a dev-login sign-in on a shared target needs a
    standing permission that lives in STATE.md and is mirrored, dated, in test-users.json.

    This is a floor, never approval. It refuses when the mirror is missing or malformed,
    when it claims more than sign-in, or when the STATE.md it names has no matching grant
    line under a "## Standing" heading. test-users.json sits outside the agent write
    boundary, so an agent cannot grant itself the mirror. Sandbox targets need none.
    Returns the block (with the date relied on) or None for a sandbox. Raises TargetRefused."""
    if kind != "shared":
        return None
    sp = users_entry.get("standing_permission")
    how = ("dev-login on a shared target needs a standing permission: Lodewijk's grant in "
           "STATE.md (## Standing) plus a dated standing_permission block in test-users.json")
    if not isinstance(sp, dict):
        raise TargetRefused(f"{target}: no standing_permission block. {how}. Until then, ask in chat.")
    extra = sorted(set(sp) - STANDING_KEYS)
    if extra:
        raise TargetRefused(f"{target}: standing_permission has keys it may not have ({', '.join(extra)}); "
                            "it covers sign-in only, every write after sign-in needs per-item approval")
    if sp.get("sign_in") is not True:
        raise TargetRefused(f"{target}: standing_permission.sign_in is not true. {how}.")
    if sp.get("target") != target:
        raise TargetRefused(f"{target}: standing_permission.target must name this target ({target!r})")
    try:
        granted = datetime.date.fromisoformat(str(sp.get("granted_on")))
    except ValueError:
        raise TargetRefused(f"{target}: standing_permission.granted_on is missing or not YYYY-MM-DD")
    if granted > datetime.date.today():
        raise TargetRefused(f"{target}: standing_permission.granted_on {granted} is in the future")
    raw = sp.get("state_md")
    if not isinstance(raw, str) or not raw:
        raise TargetRefused(f"{target}: standing_permission.state_md must name the STATE.md holding the grant")
    f = pathlib.Path(raw).expanduser()
    root = notes_dir().resolve()
    try:
        real = f.resolve(strict=True)
    except (FileNotFoundError, RuntimeError):
        raise TargetRefused(f"{target}: standing_permission.state_md {raw} does not exist")
    if f.name != "STATE.md" or root not in real.parents:
        raise TargetRefused(f"{target}: standing_permission.state_md must be a STATE.md under {root}")
    section, found = False, False
    for line in real.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            section = line[3:].strip().lower().startswith("standing")
            continue
        low = line.lower()
        if section and target in line and granted.isoformat() in line and "sign-in" in low \
                and "dev-login" in low:
            found = True
            break
    if not found:
        raise TargetRefused(f"{target}: {real} has no grant line under '## Standing' naming {target}, "
                            f"{granted}, dev-login and sign-in; the mirror in test-users.json has "
                            "drifted from STATE.md or the grant was never written")
    return {"granted_on": granted.isoformat(), "state_md": str(real)}


def dev_login_state_path(target: str, username: str) -> pathlib.Path:
    return sessions_dir() / "devlogin" / target / f"{username}.state.json"


def load_dev_login(spec: str) -> dict:
    """Everything --dev-login needs, from the two user-written docs. Raises ConfigError."""
    target, sep, username = spec.partition("/")
    if not sep or not re.fullmatch(r"[A-Za-z0-9_.-]+", target or "") \
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", username or ""):
        raise ConfigError("--dev-login takes <target>/<username> (letters, digits, _ . - only)")

    t0 = check_target(target)
    base, host = t0["base_url"], t0["host"]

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
    standing = check_standing(target, t, t0["kind"])
    return {"standing": standing, "target": target, "username": username, "base_url": base, "host": host,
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
    except Exception as e:  # noqa: BLE001 — deliberately broad, see below
        # Anything else raised while opening the link (http.client.InvalidURL, a ValueError
        # from a malformed URL, ...) can carry the link, and so the token, in its message or
        # traceback. Print the type only and drop the exception.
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
    st = c.get("standing")
    stxt = (f"; relied on standing permission of {st['granted_on']} ({st['state_md']}), sign-in only"
            if st else "; sandbox target, no standing permission needed")
    print(f"ok: {c['username']} signed in on {c['target']}{vtxt}{stxt}; session saved to {out} (mode 600)")
    return 0


def check(name: str) -> int:
    p = load_profile(name)
    has_key = keychain_has(p["keychain_service"], p["account"])
    sp = state_path(name)
    print(f"profile {name}: Keychain item {'present' if has_key else 'MISSING'}; "
          f"session file {'present' if sp.exists() else 'absent'} ({sp})")
    return 0 if has_key else 1


def check_target_report(target: str) -> int:
    """Read-only step-0 report for a target, so an agent never reads ~/.config itself.
    No network, no secret values (the docs hold none: tokens and passwords are in the
    Keychain)."""
    try:
        t = check_target(target)
    except TargetRefused as e:
        print(f"REFUSED: {e}")
        return 1
    e = t["entry"]
    print(f"target {target}: ok (pre-agreed; not a production host; host label matches)")
    print(f"  base_url        {t['base_url']}")
    print(f"  also_in_env     {', '.join(t['also_in_env']) or 'none'}")
    print(f"  kind            {t['kind']}" + ("" if t["kind"] == "shared" else
                                             f" (sandbox_basis lines: {len(e.get('sandbox_basis') or [])})"))
    roles = _account_roles(e)
    for name, r in roles.items():
        print(f"  account         {name} (role {r.get('role', '?')}; purpose {r.get('purpose', '?')})")
    if not roles:
        print("  account         none listed")
    print(f"  version         {e.get('version_url') or 'not set'}"
          + (f" field {e['version_field']}" if e.get("version_field") else ""))
    print(f"  api_shortcuts   {', '.join(e.get('api_shortcuts') or []) or 'none'}")
    print(f"  fixtures        {'allowed, max ' + str(e.get('fixture_max', 10)) if e.get('fixture_accounts') is True else 'not allowed'}")
    print(f"  pacing          {e.get('max_requests_per_minute', 30)}/min, concurrency {e.get('concurrency', 1)}")
    print(f"  approved_on     {e.get('approved_on') or 'not recorded'}")
    try:
        users = ((_read_doc("test-users.json").get("targets") or {}).get(target) or {})
    except ConfigError:
        users = {}
    names = [u.get("username") for u in users.get("users", []) if isinstance(u, dict)]
    if names:
        try:
            st = check_standing(target, users, t["kind"])
            stxt = (f"standing permission of {st['granted_on']} ({st['state_md']}), sign-in only"
                    if st else "sandbox, no standing permission needed")
        except TargetRefused as err:
            stxt = f"NO standing permission, ask in chat before each sign-in ({err})"
        print(f"  dev-login users {', '.join(map(str, names))}")
        print(f"  dev-login       {stxt}")
    return 0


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
    g.add_argument("--check-target", metavar="TARGET",
                   help="read-only step-0 report for a staging target (no network, no values)")
    ap.add_argument("--target", metavar="TARGET",
                    help="with a profile: also require step 0 for this staging target "
                         "(pre-agreed, not production, label, profile listed under accounts)")
    a = ap.parse_args(argv)
    if a.target and not a.profile:
        ap.error("--target goes with a profile sign-in")
    try:
        if a.dev_login:
            return login_dev(a.dev_login)
        if a.check_target:
            return check_target_report(a.check_target)
        if a.list:
            return list_profiles()
        if a.check:
            return check(a.check)
        if a.fixture:
            return login_fixture(a.fixture)
        return login(a.profile, target=a.target)
    except ConfigError as e:
        print(f"config: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
