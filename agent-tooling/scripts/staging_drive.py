#!/usr/bin/env python3
"""staging_drive.py: drive a staging target in a fenced headless browser, signed in as a
test account, from a JSON list of steps. staging-verify's one way to act signed in.

Why a script and not the interactive browser tools: the Browser pane and the Chrome
extension cannot load a Playwright storage_state, the extension acts as the user's own
account, and injecting the session cookie by hand is an "edited cookie" that would also put
the cookie in the transcript. Neither has a host fence. This script loads the session file
that session_login.py saved (the agent never opens it), fences every request to the
target's test environment, and takes STEPS AS DATA, not code: the agent writes a steps
file, the script runs it, and one approval of this script covers the whole run.

Usage (Playwright must be importable; see the staging-verify skill for the interpreter):
    staging_drive.py <target> --as <who> --steps <steps.json> --out <dir> [--check]

    <who>   anon | profile:<name> | fixture:<username> | dev-login:<username>
    --check validate everything (target, account, session file, steps) and exit; no browser,
            no network.
    --out   a folder inside a `.claude` directory (the run record lives there, gitignored).

Before the browser starts, with no network: session_login.check_target(<target>) (step 0:
pre-agreed, https, not production, staging label); the account is allowed there (a profile
listed under the target's accounts and on its host; a live fixture account; a dev-login user
listed in test-users.json); its session file exists; every step is valid.

Steps file: a JSON list, or {"viewport": {"width": W, "height": H}, "locale": "en-US",
"steps": [...]}. One op per step, plus optional "name":

    {"goto": "/path"}                       path on the target, or a full URL on an env host
    {"click": "<selector>"}
    {"fill": "<selector>", "value": "text"} refused on a password field
    {"fill_fixture_password": "<selector>", "username": "<fixture user>"}
                                            types a fixture password from the Keychain, in
                                            this process (fixture_accounts.fill)
    {"select": "<selector>", "value": "v"}  {"check": "<selector>"}  {"uncheck": "<selector>"}
    {"press": "Enter", "selector": "<selector>"}   (selector optional)
    {"wait_for": "<selector>"}              {"expect_visible": "<selector>"}
    {"expect_text": "<selector>", "text": "substring"}
    {"expect_url": "substring of the path"}
    {"dialogs": "accept" | "dismiss"}       how later confirm()/alert() dialogs are answered;
                                            the default is dismiss, and every dialog is logged
    {"api": "GET /path"}                    only an entry of the target's api_shortcuts
                                            ({id}-style segments match one path segment)
    {"screenshot": "name"}                  password fields masked
    {"snapshot": "name"}                    the page's text and ARIA tree, for the agent to read
    {"note": "text"}                        recorded only

Selectors are Playwright selectors (CSS, `text=`, `role=button[name="Join"]`). A step that
fails stops the run. The fence, from the targets doc (base_url host plus also_in_env):
  - navigation to any other host is aborted: COULD-NOT-RUN, left the test environment;
  - other requests to other hosts are allowed only as GET/HEAD (fonts, a CDN), and logged;
  - any other method to another host is aborted and logged as a finding.
The dev-login link (from test-users.json) and any URL carrying a token are refused as goto
targets: signing in is session_login.py's job.

Pacing: actions are spaced 60/max_requests_per_minute seconds (default 30/min). A 429 or 503
from the test environment waits Retry-After (at least 60 s); a second one stops the run.

Output in --out: log.json (every step, URL, status, console errors, page errors, failed and
fenced requests, dialogs) plus the screenshots and snapshots. Prints one line per step.
Never prints a cookie, a password or a token.

Exit codes: 0 every step passed and no console/page errors; 1 a step failed or errors were
seen; 2 configuration or step-0 refusal; 3 COULD-NOT-RUN (left the environment,
rate-limited twice).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import re
import sys
import time
import urllib.parse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import session_login as sl  # noqa: E402

DEFAULT_RPM = 30
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SELECTOR_OPS = ("click", "fill", "fill_fixture_password", "select", "check", "uncheck",
                "wait_for", "expect_visible", "expect_text")
OPS = SELECTOR_OPS + ("goto", "press", "expect_url", "dialogs", "api", "screenshot",
                      "snapshot", "note")
ACTION_OPS = ("goto", "click", "fill", "fill_fixture_password", "select", "check", "uncheck",
              "press", "api")
TIMEOUT_MS = 15000


class Refused(sl.ConfigError):
    pass


class CouldNotRun(Exception):
    pass


# ── pure checks (tested offline, no Playwright) ─────────────────────────────────────────

def env_hosts(t: dict) -> set[str]:
    return {t["host"], *t["also_in_env"]}


def fence(method: str, url: str, is_navigation: bool, hosts: set[str]) -> tuple[bool, str]:
    """(allow, reason) for one browser request."""
    u = urllib.parse.urlparse(url)
    if u.scheme in ("data", "blob", "about"):
        return True, ""
    host = (u.hostname or "").lower()
    if host in hosts:
        return True, ""
    if is_navigation:
        return False, f"navigation to {host} left the test environment"
    if method.upper() in ("GET", "HEAD"):
        return True, "outside read"
    return False, f"{method.upper()} to {host} is outside the test environment"


def _shortcut_matches(call: str, shortcuts: list[str]) -> bool:
    method, _, path = call.partition(" ")
    path = path.split("?", 1)[0]
    for s in shortcuts:
        sm, _, sp = str(s).partition(" ")
        if sm.upper() != method.upper():
            continue
        rx = "^" + re.sub(r"\\\{[^}/]+\\\}", "[^/]+", re.escape(sp)) + "$"
        if re.match(rx, path):
            return True
    return False


def dev_login_prefix(target: str) -> str | None:
    """The fixed part of the target's dev-login path ("/dev/login/"), if it has one."""
    try:
        t = ((sl._read_doc("test-users.json").get("targets") or {}).get(target) or {})
    except sl.ConfigError:
        return None
    path = ((t.get("login") or {}).get("path") or "") if isinstance(t, dict) else ""
    prefix = path.split("{", 1)[0]
    return prefix if len(prefix) > 1 else None


def _goto_url(value: str, t: dict) -> str:
    if value.startswith("/"):
        return t["base_url"] + value
    return value


def validate_steps(steps: list, t: dict, *, who: str, fixture_ok: bool) -> list[str]:
    """Every problem with the steps, before anything runs. Empty list means valid."""
    errs: list[str] = []
    if not isinstance(steps, list) or not steps:
        return ["steps must be a non-empty list"]
    hosts = env_hosts(t)
    shortcuts = t["entry"].get("api_shortcuts") or []
    devlogin = dev_login_prefix(t["target"])
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict):
            errs.append(f"step {i}: must be an object")
            continue
        ops = [k for k in s if k in OPS]
        unknown = [k for k in s if k not in OPS and k not in ("name", "value", "text", "username",
                                                                "selector")]
        if len(ops) != 1:
            errs.append(f"step {i}: needs exactly one op (have: {', '.join(ops) or 'none'})")
            continue
        if unknown:
            errs.append(f"step {i}: unknown keys {', '.join(unknown)}")
        op, v = ops[0], s[ops[0]]
        if not isinstance(v, str) or not v:
            errs.append(f"step {i}: {op} takes a non-empty string")
            continue
        if op == "goto":
            url = _goto_url(v, t)
            u = urllib.parse.urlparse(url)
            if u.scheme != urllib.parse.urlparse(t["base_url"]).scheme or (u.hostname or "").lower() not in hosts:
                errs.append(f"step {i}: goto {v!r} is not on the test environment's hosts")
            if re.search(r"(?i)(token|secret|password|passwd|key)=", u.query) or "{secret}" in v:
                errs.append(f"step {i}: goto carries a credential; sign in with session_login.py")
            if devlogin and u.path.startswith(devlogin):
                errs.append(f"step {i}: goto opens the dev-login route; sign in with "
                            f"session_login.py --dev-login instead")
        elif op in ("fill", "select") and not isinstance(s.get("value"), str):
            errs.append(f"step {i}: {op} needs a string \"value\"")
        elif op == "fill_fixture_password":
            if not fixture_ok:
                errs.append(f"step {i}: fill_fixture_password needs a target with fixture_accounts")
            if not isinstance(s.get("username"), str):
                errs.append(f"step {i}: fill_fixture_password needs \"username\"")
        elif op == "expect_text" and not isinstance(s.get("text"), str):
            errs.append(f"step {i}: expect_text needs a string \"text\"")
        elif op == "dialogs" and v not in ("accept", "dismiss"):
            errs.append(f"step {i}: dialogs is accept or dismiss")
        elif op == "api":
            m = re.fullmatch(r"(GET|HEAD|POST|PUT|PATCH|DELETE) (/\S*)", v)
            if not m:
                errs.append(f"step {i}: api takes \"METHOD /path\"")
            elif not _shortcut_matches(v, shortcuts):
                errs.append(f"step {i}: {v!r} is not in the target's api_shortcuts")
        elif op in ("screenshot", "snapshot") and not NAME_RE.match(v):
            errs.append(f"step {i}: {op} name must be letters, digits, _ or -")
    return errs


def resolve_session(t: dict, who: str) -> pathlib.Path | None:
    """The session file for `who`, after checking the account is allowed on this target."""
    kind, _, name = who.partition(":")
    target = t["target"]
    if kind == "anon" and not name:
        return None
    if not name:
        raise sl.ConfigError("--as takes anon, profile:<name>, fixture:<username> or dev-login:<username>")
    if kind == "profile":
        sl.load_profile_for(name, target)
        path = sl.state_path(name)
        hint = f"session_login.py {name} --target {target}"
    elif kind == "fixture":
        import fixture_accounts as fa
        try:
            fa.load_target(target)
            live = [e for e in fa.load_entries(target) if e["username"] == name and not e.get("retired_at")]
        except fa.Refused as e:
            raise Refused(str(e))
        except fa.ConfigError as e:
            raise sl.ConfigError(str(e))
        if not live:
            raise Refused(f"{name} is not a live fixture account on {target}")
        path = fa.state_path(target, name)
        hint = f"session_login.py --fixture {target}/{name}"
    elif kind == "dev-login":
        sl.load_dev_login(f"{target}/{name}")
        path = sl.dev_login_state_path(target, name)
        hint = f"session_login.py --dev-login {target}/{name}"
    else:
        raise sl.ConfigError(f"unknown account kind {kind!r}")
    if not path.exists():
        raise sl.ConfigError(f"no session for {who} on {target}; sign in first: {hint}")
    return path


def check_out_dir(out: pathlib.Path) -> pathlib.Path:
    out = out.expanduser().resolve()
    if ".claude" not in out.parts:
        raise sl.ConfigError("--out must be inside a .claude directory (gitignored run records)")
    return out


def load_steps(path: pathlib.Path) -> tuple[list, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise sl.ConfigError(f"no steps file at {path}")
    except json.JSONDecodeError as e:
        raise sl.ConfigError(f"{path} is not valid JSON: {e}")
    if isinstance(data, list):
        return data, {}
    if isinstance(data, dict):
        opts = {k: data[k] for k in ("viewport", "locale") if k in data}
        return data.get("steps"), opts
    raise sl.ConfigError("the steps file holds a list, or an object with \"steps\"")


def prepare(target: str, who: str, steps_path: pathlib.Path, out: pathlib.Path) -> dict:
    t = sl.check_target(target)
    session = resolve_session(t, who)
    steps, opts = load_steps(steps_path)
    errs = validate_steps(steps, t, who=who, fixture_ok=t["entry"].get("fixture_accounts") is True)
    if errs:
        raise sl.ConfigError("invalid steps:\n  " + "\n  ".join(errs))
    rpm = t["entry"].get("max_requests_per_minute", DEFAULT_RPM)
    if not isinstance(rpm, (int, float)) or rpm <= 0:
        raise sl.ConfigError("max_requests_per_minute must be a positive number")
    return {"t": t, "who": who, "session": session, "steps": steps, "opts": opts,
            "out": check_out_dir(out), "interval": 60.0 / rpm}


# ── the browser run ─────────────────────────────────────────────────────────────────────

def run(p: dict) -> int:
    from playwright.sync_api import expect, sync_playwright  # lazy: tests need no Playwright

    t, out = p["t"], p["out"]
    out.mkdir(parents=True, exist_ok=True)
    hosts = env_hosts(t)
    log = {"target": t["target"], "kind": t["kind"], "as": p["who"],
           "started": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
           "steps": [], "console_errors": [], "page_errors": [], "failed_requests": [],
           "fenced": [], "outside_reads": [], "dialogs": [], "throttled": []}
    state = {"dialogs": "dismiss", "left": None, "last_action": 0.0}

    def on_route(route):
        req = route.request
        ok, why = fence(req.method, req.url, req.is_navigation_request(), hosts)
        if not ok:
            log["fenced"].append({"method": req.method, "host": urllib.parse.urlparse(req.url).hostname,
                                  "reason": why})
            if req.is_navigation_request():
                state["left"] = why
            return route.abort()
        if why:
            log["outside_reads"].append(urllib.parse.urlparse(req.url).hostname)
        return route.continue_()

    def on_response(resp):
        host = (urllib.parse.urlparse(resp.url).hostname or "").lower()
        if host in hosts and resp.status in (429, 503):
            log["throttled"].append({"status": resp.status, "path": urllib.parse.urlparse(resp.url).path,
                                     "retry_after": resp.headers.get("retry-after")})

    def on_dialog(d):
        log["dialogs"].append({"type": d.type, "message": d.message[:200], "answer": state["dialogs"]})
        d.accept() if state["dialogs"] == "accept" else d.dismiss()

    rc = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        kw = {"base_url": t["base_url"]}
        if p["session"] is not None:
            kw["storage_state"] = str(p["session"])
        kw.update(p["opts"])
        context = browser.new_context(**kw)
        context.route("**/*", on_route)
        page = context.new_page()
        page.set_default_timeout(TIMEOUT_MS)
        page.on("console", lambda m: m.type == "error" and log["console_errors"].append(m.text[:300]))
        page.on("pageerror", lambda e: log["page_errors"].append(str(e)[:300]))
        page.on("requestfailed", lambda r: log["failed_requests"].append(
            f"{r.method} {urllib.parse.urlparse(r.url).path} :: {r.failure}"))
        page.on("response", on_response)
        page.on("dialog", on_dialog)

        for i, s in enumerate(p["steps"], 1):
            op = next(k for k in s if k in OPS)
            v = s[op]
            rec = {"i": i, "op": op, "name": s.get("name", ""), "ok": False}
            if op in ACTION_OPS:
                wait = state["last_action"] + p["interval"] - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                state["last_action"] = time.monotonic()
            throttled_before = len(log["throttled"])
            try:
                if op == "goto":
                    r = page.goto(_goto_url(v, t), wait_until="domcontentloaded")
                    rec["status"] = r.status if r else None
                elif op == "click":
                    page.locator(v).click()
                elif op == "fill":
                    if page.locator(v).get_attribute("type") == "password":
                        raise Refused("fill refuses a password field; use fill_fixture_password")
                    page.locator(v).fill(s["value"])
                elif op == "fill_fixture_password":
                    import fixture_accounts as fa
                    fa.fill(page, v, t["target"], s["username"])
                elif op == "select":
                    page.locator(v).select_option(s["value"])
                elif op == "check":
                    page.locator(v).check()
                elif op == "uncheck":
                    page.locator(v).uncheck()
                elif op == "press":
                    (page.locator(s["selector"]) if s.get("selector") else page.keyboard).press(v)
                elif op == "wait_for":
                    page.locator(v).wait_for()
                elif op == "expect_visible":
                    expect(page.locator(v)).to_be_visible()
                elif op == "expect_text":
                    expect(page.locator(v)).to_contain_text(s["text"])
                elif op == "expect_url":
                    if v not in urllib.parse.urlparse(page.url).path:
                        raise AssertionError(f"path {urllib.parse.urlparse(page.url).path!r} lacks {v!r}")
                elif op == "dialogs":
                    state["dialogs"] = v
                elif op == "api":
                    method, _, path = v.partition(" ")
                    r = context.request.fetch(t["base_url"] + path, method=method)
                    rec["status"] = r.status
                    (out / f"api-{i}.json").write_text(r.text()[:200000], encoding="utf-8")
                    if r.status >= 400:
                        raise AssertionError(f"{v} answered HTTP {r.status}")
                elif op == "screenshot":
                    page.screenshot(path=str(out / f"{v}.png"), full_page=True,
                                    mask=[page.locator("input[type=password]")])
                elif op == "snapshot":
                    body = page.locator("body")
                    text = body.inner_text()
                    try:
                        aria = body.aria_snapshot()
                    except AttributeError:  # Playwright before 1.49
                        aria = ""
                    (out / f"{v}.txt").write_text(f"URL {page.url}\n\n{text}\n\n--- ARIA ---\n{aria}",
                                                  encoding="utf-8")
                rec["ok"] = True
            except Exception as e:  # noqa: BLE001 — record and stop, the log carries the reason
                rec["error"] = f"{type(e).__name__}: {str(e)[:300]}"
            rec["url"] = page.url
            if state["left"]:
                rec["ok"] = False
                rec["error"] = f"COULD-NOT-RUN: {state['left']}"
            log["steps"].append(rec)
            # Fallback label: the op's own value (selector, path, check), never a typed "value".
            label = rec.get("name") or str(s[op])[:60]
            print(f"[{'PASS' if rec['ok'] else 'FAIL'}] {i} {op} {label}"
                  + (f" — {rec['error']}" if rec.get("error") else ""))
            if state["left"]:
                rc = 3
                break
            if (urllib.parse.urlparse(page.url).hostname or "").lower() not in hosts | {""}:
                rec["ok"], rc = False, 3
                rec["error"] = "COULD-NOT-RUN: the page is no longer on the test environment"
                break
            if len(log["throttled"]) > throttled_before:
                if len(log["throttled"]) >= 2:
                    rec["error"] = (rec.get("error") or "") + " COULD-NOT-RUN: rate-limited twice"
                    rc = 3
                    break
                ra = log["throttled"][-1].get("retry_after")
                time.sleep(max(60, int(ra)) if ra and ra.isdigit() else 60)
            if not rec["ok"]:
                rc = 1
                break
        browser.close()

    if rc == 0 and (log["console_errors"] or log["page_errors"]):
        rc = 1
    log["ended"] = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    log["exit"] = rc
    (out / "log.json").write_text(json.dumps(log, indent=2), encoding="utf-8")
    print(f"console errors {len(log['console_errors'])}; page errors {len(log['page_errors'])}; "
          f"fenced {len(log['fenced'])}; dialogs {len(log['dialogs'])}; log {out / 'log.json'}")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target")
    ap.add_argument("--as", dest="who", required=True)
    ap.add_argument("--steps", required=True, type=pathlib.Path)
    ap.add_argument("--out", required=True, type=pathlib.Path)
    ap.add_argument("--check", action="store_true", help="validate only; no browser, no network")
    a = ap.parse_args(argv)
    try:
        p = prepare(a.target, a.who, a.steps, a.out)
    except sl.TargetRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except sl.ConfigError as e:
        print(f"config: {e}", file=sys.stderr)
        return 2
    if a.check:
        print(f"ok: {len(p['steps'])} steps valid for {a.target} as {a.who}; "
              f"pacing {p['interval']:.1f} s between actions")
        return 0
    return run(p)


if __name__ == "__main__":
    sys.exit(main())
