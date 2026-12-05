"""Offline tests for session_login.py: a local HTTP server stands in for the app,
and the Keychain lookup is replaced, so no real credential is ever used.

unittest only (no pytest), so it runs with the repo's other guards on /usr/bin/python3 3.9:
    python3 -m unittest agent-tooling.scripts.tests.test_session_login
"""
import contextlib
import http.server
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
import session_login as sl  # noqa: E402

PASSWORD = "pw-that-must-never-be-printed-123"  # pragma: allowlist secret (test fixture, not a credential)
COOKIE = "s%3A42.signaturevalue"


class _App(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep test output quiet
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        ok = body.get("username") == "agent@example.org" and body.get("password") == PASSWORD
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if ok:
            self.send_header("Set-Cookie", f"userId={COOKIE}; Path=/")
        self.end_headers()
        self.wfile.write(json.dumps({"status": "ok"} if ok else
                                    {"status": "error", "error": "invalid_credentials"}).encode())

    def do_GET(self):
        if self.path == "/api/check" and f"userId={COOKIE}" in (self.headers.get("Cookie") or ""):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"[]")
        elif self.path == "/api/check":
            self.send_response(302)
            self.send_header("Location", "/admin/login")
            self.end_headers()
        else:  # the login page itself
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<html>login</html>")


class SessionLoginTests(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _App)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name) / "sessions"
        self.dir.mkdir()
        self._old_env = os.environ.get("AGENT_SESSIONS_DIR")
        os.environ["AGENT_SESSIONS_DIR"] = str(self.dir)
        (self.dir / "profiles.json").write_text(json.dumps({"demo": {
            "base_url": f"http://127.0.0.1:{self.srv.server_port}",
            "login_path": "/admin/login",
            "account": "agent@example.org",
            "keychain_service": "agent-demo",
            "check_path": "/api/check",
        }}))

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self._old_env is None:
            os.environ.pop("AGENT_SESSIONS_DIR", None)
        else:
            os.environ["AGENT_SESSIONS_DIR"] = self._old_env
        self.tmp.cleanup()

    def _login(self, password):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = sl.login("demo", get_password=lambda s, a: password)
        return rc, out.getvalue(), err.getvalue()

    def test_login_saves_private_state_and_never_prints_secrets(self):
        rc, out, err = self._login(PASSWORD)
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("ok: demo signed in"), out)
        for text in (out, err):
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn(COOKIE, text)
        state = self.dir / "demo.state.json"
        self.assertEqual(stat.S_IMODE(os.stat(state).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        data = json.loads(state.read_text())
        self.assertEqual([c["name"] for c in data["cookies"]], ["userId"])
        self.assertEqual(data["cookies"][0]["domain"], "127.0.0.1")
        self.assertEqual(data["origins"], [])

    def test_wrong_password_reports_code_and_saves_nothing(self):
        rc, out, err = self._login("wrong")
        self.assertEqual(rc, 1)
        self.assertIn("invalid_credentials", err)
        self.assertIn("Not retrying", err)
        self.assertNotIn("wrong", out + err)  # the tried password is never echoed
        self.assertFalse((self.dir / "demo.state.json").exists())

    def test_missing_keychain_item_is_a_config_problem(self):
        rc, _, err = self._login(None)
        self.assertEqual(rc, 2)
        self.assertIn("security add-generic-password", err)
        self.assertFalse((self.dir / "demo.state.json").exists())

    def test_unknown_profile_and_plain_http_are_refused(self):
        with self.assertRaises(sl.ConfigError):
            sl.load_profile("nope")
        (self.dir / "profiles.json").write_text(json.dumps({"bad": {
            "base_url": "http://staging.example.org", "login_path": "/l", "account": "a",
            "keychain_service": "s", "check_path": "/c"}}))
        with self.assertRaisesRegex(sl.ConfigError, "https"):
            sl.load_profile("bad")


TOKEN = "devtoken-that-must-never-be-printed-456"  # pragma: allowlist secret (test fixture)
DEV_COOKIE = "devsession-cookie-value-789"
GRANT_DATE = "2026-12-05"
GRANT_LINE = f"- dev-login sign-in as listed test users on stg ({GRANT_DATE}, Lodewijk in chat)"


class _DevApp(http.server.BaseHTTPRequestHandler):
    redirect_to = "/"      # tests override to probe off-host redirects
    status = 302           # tests set 200 to probe "answered but did not redirect"
    set_cookie = True      # tests clear it to probe "redirected but set no cookie"
    session_user = None    # tests set it to probe "the session names someone else"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/dev/login/"):
            user, _, query = self.path[len("/dev/login/"):].partition("?")
            if user not in ("dev-user-1", "dev-user-2"):
                self.send_response(404)
                self.end_headers()
                return
            if query != f"token={TOKEN}":
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(type(self).status)
            self.send_header("Location", type(self).redirect_to)
            if type(self).set_cookie:
                self.send_header("Set-Cookie", f"session={DEV_COOKIE}.{user}; Path=/; HttpOnly")
            self.end_headers()
        elif self.path == "/api/v1/session":
            cookie = self.headers.get("Cookie") or ""
            user = cookie.rsplit(".", 1)[-1] if DEV_COOKIE in cookie else None
            if user and type(self).session_user:
                user = type(self).session_user
            data = {"state": "authenticated" if user else "anonymous", "gitVersion": "abc1234"}
            if user:
                data["user"] = {"username": user}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": data}).encode())
        else:  # the redirect target "/" — must not be followed
            self.send_response(500)
            self.end_headers()


class DevLoginTests(unittest.TestCase):
    def setUp(self):
        _DevApp.redirect_to, _DevApp.status = "/", 302
        _DevApp.set_cookie, _DevApp.session_user = True, None
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _DevApp)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name) / "sessions"
        self.dir.mkdir()
        self._old_env = os.environ.get("AGENT_SESSIONS_DIR")
        os.environ["AGENT_SESSIONS_DIR"] = str(self.dir)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self._write_targets()
        self.notes = pathlib.Path(self.tmp.name) / "notes"
        (self.notes / "proj").mkdir(parents=True)
        self.state_md = self.notes / "proj" / "STATE.md"
        self._old_notes = os.environ.get("AGENT_NOTES_DIR")
        os.environ["AGENT_NOTES_DIR"] = str(self.notes)
        self._write_state(GRANT_LINE)
        self._write_users()

    def _write_state(self, standing_lines, other="## Open\n- something else\n"):
        self.state_md.write_text(f"# State\n\n{other}\n## Standing permissions\n{standing_lines}\n"
                                 "## Waiting on Lodewijk\n- nothing\n")

    def _standing(self, **over):
        sp = {"sign_in": True, "granted_on": GRANT_DATE, "target": "stg", "state_md": str(self.state_md)}
        sp.update(over)
        return {k: v for k, v in sp.items() if v is not None}

    def _write_users(self, standing="default"):
        entry = {
            "login": {"kind": "dev-login", "path": "/dev/login/{username}?token={secret}",
                      "keychain_service": "agent-devlogin-stg", "check_path": "/api/v1/session",
                      "check_user_field": "data.user.username", "version_field": "data.gitVersion"},
            "users": [{"username": "dev-user-1"}, {"username": "dev-user-2"}, {"username": "dev-user-9"}],
        }
        if standing == "default":
            standing = self._standing()
        if standing is not None:
            entry["standing_permission"] = standing
        (self.dir / "test-users.json").write_text(json.dumps({"targets": {"stg": entry}}))

    def _write_targets(self, **over):
        doc = {"production_hosts": ["prod.example.org"], "label_pattern": "^127$",
               "targets": {"stg": {"base_url": self.base, "kind": "shared"}}}
        doc.update(over)
        (self.dir / "staging-targets.json").write_text(json.dumps(doc))

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self._old_env is None:
            os.environ.pop("AGENT_SESSIONS_DIR", None)
        else:
            os.environ["AGENT_SESSIONS_DIR"] = self._old_env
        if self._old_notes is None:
            os.environ.pop("AGENT_NOTES_DIR", None)
        else:
            os.environ["AGENT_NOTES_DIR"] = self._old_notes
        self.tmp.cleanup()

    def _run(self, spec, token=TOKEN, get_secret=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = sl.login_dev(spec, get_secret=get_secret or (lambda s, a: token))
            except sl.ConfigError as e:
                print(f"config: {e}", file=sys.stderr)
                rc = 2
        return rc, out.getvalue(), err.getvalue()

    def _state(self, user):
        return self.dir / "devlogin" / "stg" / f"{user}.state.json"

    def test_signs_in_saves_private_state_and_never_prints_token_or_cookie(self):
        rc, out, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 0, err)
        self.assertIn("ok: dev-user-1 signed in on stg; version abc1234", out)
        self.assertIn(f"relied on standing permission of {GRANT_DATE}", out)
        for text in (out, err):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn(DEV_COOKIE, text)
        st = self._state("dev-user-1")
        self.assertEqual(stat.S_IMODE(os.stat(st).st_mode), 0o600)
        cookies = json.loads(st.read_text())["cookies"]
        self.assertEqual([c["name"] for c in cookies], ["session"])

    def test_wrong_token_is_403_with_hint_and_nothing_saved(self):
        rc, out, err = self._run("stg/dev-user-2", token="wrong-token")
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 403", err)
        self.assertIn("wrong token", err)
        self.assertNotIn("wrong-token", out + err)
        self.assertFalse(self._state("dev-user-2").exists())

    def test_user_the_app_does_not_know_is_404(self):
        rc, _, err = self._run("stg/dev-user-9")
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 404", err)

    def test_unlisted_user_and_bad_spec_are_refused_before_any_request(self):
        for spec in ("stg/dev-user-3", "stg", "stg/../x", "other/dev-user-1"):
            rc, _, err = self._run(spec)
            self.assertEqual(rc, 2, spec)
            self.assertIn("config:", err)

    def test_production_host_and_label_mismatch_are_refused(self):
        self._write_targets(production_hosts=["127.0.0.1"])
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 2)
        self.assertIn("production host", err)
        self._write_targets(label_pattern="^stg-dev$")
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 2)
        self.assertIn("label_pattern", err)

    def test_redirect_off_the_target_host_is_refused(self):
        _DevApp.redirect_to = "https://elsewhere.example.org/"
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 1)
        self.assertIn("off the target host", err)
        self.assertFalse(self._state("dev-user-1").exists())

    def test_missing_keychain_item_is_a_config_problem(self):
        rc, _, err = self._run("stg/dev-user-1", token=None)
        self.assertEqual(rc, 2)
        self.assertIn("security add-generic-password", err)

    # The next three are the guards mutation testing showed untested (review defect 8).

    def test_session_naming_another_user_is_refused(self):
        _DevApp.session_user = "dev-user-2"
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 1)
        self.assertIn("does not show dev-user-1", err)
        self.assertFalse(self._state("dev-user-1").exists())

    def test_answer_without_redirect_is_refused(self):
        _DevApp.status = 200
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 200", err)
        self.assertIn("expected a redirect", err)
        self.assertFalse(self._state("dev-user-1").exists())

    def test_redirect_without_cookie_is_refused(self):
        _DevApp.set_cookie = False
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 1)
        self.assertIn("set no cookie", err)
        self.assertFalse(self._state("dev-user-1").exists())

    def test_default_label_pattern_applies_when_doc_has_none(self):
        # Review defect 5: with no label_pattern in the doc there used to be no check at all.
        self._write_targets(label_pattern=None)
        rc, _, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 2)
        self.assertIn("label_pattern", err)

    def test_invalid_url_error_never_prints_the_link(self):
        import http.client
        from unittest import mock

        def boom(self_, req, *a, **k):
            raise http.client.InvalidURL(f"bad url {req.full_url}")
        with mock.patch.object(sl.urllib.request.OpenerDirector, "open", boom):
            rc, out, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 1)
        self.assertIn("InvalidURL", err)
        self.assertNotIn(TOKEN, out + err)

    # Standing permission, option B for review defect 4 (Lodewijk, 2026-12-05): a dev-login
    # sign-in on a shared target needs the grant in STATE.md plus a dated mirror in
    # test-users.json. Each refusal must come before the Keychain is read.

    def _refused(self, needle):
        def no_keychain(s, a):
            raise AssertionError("Keychain read before the standing-permission check")
        rc, out, err = self._run("stg/dev-user-1", get_secret=no_keychain)
        self.assertEqual(rc, 2, out + err)
        self.assertIn(needle, err)
        self.assertFalse(self._state("dev-user-1").exists())

    def test_no_block_is_refused(self):
        self._write_users(standing=None)
        self._refused("no standing_permission block")

    def test_block_claiming_more_than_sign_in_is_refused(self):
        self._write_users(standing=self._standing(writes=True))
        self._refused("covers sign-in only")

    def test_sign_in_not_true_is_refused(self):
        self._write_users(standing=self._standing(sign_in="yes"))
        self._refused("sign_in is not true")

    def test_block_for_another_target_is_refused(self):
        self._write_users(standing=self._standing(target="other"))
        self._refused("must name this target")

    def test_missing_bad_or_future_date_is_refused(self):
        for d in (None, "05-12-2026", "2999-01-01"):
            self._write_users(standing=self._standing(granted_on=d))
            self._refused("granted_on")

    def test_state_md_outside_the_notes_dir_or_misnamed_is_refused(self):
        stray = pathlib.Path(self.tmp.name) / "STATE.md"
        stray.write_text(self.state_md.read_text())
        self._write_users(standing=self._standing(state_md=str(stray)))
        self._refused("must be a STATE.md under")
        other = self.notes / "proj" / "NOTES.md"
        other.write_text(self.state_md.read_text())
        self._write_users(standing=self._standing(state_md=str(other)))
        self._refused("must be a STATE.md under")
        self._write_users(standing=self._standing(state_md=None))
        self._refused("state_md must name")

    def test_grant_gone_from_state_md_is_drift_and_refused(self):
        self._write_state("- read-only GitHub access")
        self._refused("drifted")

    def test_grant_with_another_date_is_refused(self):
        self._write_state(GRANT_LINE.replace(GRANT_DATE, "2026-11-01"))
        self._refused("drifted")

    def test_grant_line_outside_the_standing_section_does_not_count(self):
        self._write_state("- read-only GitHub access", other="## Open\n" + GRANT_LINE + "\n")
        self._refused("drifted")

    def test_sandbox_target_needs_no_block(self):
        self._write_users(standing=None)
        self._write_targets(targets={"stg": {"base_url": self.base, "kind": "sandbox"}})
        rc, out, err = self._run("stg/dev-user-1")
        self.assertEqual(rc, 0, err)
        self.assertIn("sandbox target, no standing permission needed", out)

    def test_check_target_report_shows_the_grant_or_its_absence(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sl.check_target_report("stg")
        self.assertIn(f"dev-login       standing permission of {GRANT_DATE}", out.getvalue())
        self._write_users(standing=None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sl.check_target_report("stg")
        self.assertIn("NO standing permission, ask in chat", out.getvalue())


class TargetTests(unittest.TestCase):
    """Profile sign-in with --target, and the read-only --check-target report (defect 6)."""

    def setUp(self):
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _App)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name) / "sessions"
        self.dir.mkdir()
        self._old_env = os.environ.get("AGENT_SESSIONS_DIR")
        os.environ["AGENT_SESSIONS_DIR"] = str(self.dir)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        (self.dir / "profiles.json").write_text(json.dumps({"demo": {
            "base_url": self.base, "login_path": "/admin/login", "account": "agent@example.org",
            "keychain_service": "agent-demo", "check_path": "/api/check"}}))
        self.write(accounts=[{"profile": "demo", "role": "participant", "purpose": "agent testing"}])

    def write(self, production=(), **entry):
        doc = {"production_hosts": list(production), "label_pattern": "^(127|staging)$",
               "targets": {"stg": dict({"base_url": self.base}, **entry)}}
        (self.dir / "staging-targets.json").write_text(json.dumps(doc))

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self._old_env is None:
            os.environ.pop("AGENT_SESSIONS_DIR", None)
        else:
            os.environ["AGENT_SESSIONS_DIR"] = self._old_env
        self.tmp.cleanup()

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = sl.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_listed_profile_on_the_target_signs_in(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = sl.login("demo", target="stg", get_password=lambda s, a: PASSWORD)
        self.assertEqual(rc, 0, err.getvalue())

    def test_profile_not_listed_under_accounts_is_refused(self):
        self.write(accounts=[{"profile": "someone-else"}])
        with self.assertRaisesRegex(sl.TargetRefused, "not listed under accounts"):
            sl.login("demo", target="stg", get_password=lambda s, a: PASSWORD)
        self.assertFalse((self.dir / "demo.state.json").exists())

    def test_profile_on_another_host_is_refused(self):
        self.write(accounts=["demo"], base_url="https://staging.example.org")
        with self.assertRaisesRegex(sl.TargetRefused, "not on target"):
            sl.login("demo", target="stg", get_password=lambda s, a: PASSWORD)

    def test_profile_on_a_production_host_is_refused_even_without_target(self):
        self.write(production=["127.0.0.1"], accounts=["demo"])
        with self.assertRaisesRegex(sl.TargetRefused, "production"):
            sl.login("demo", get_password=lambda s, a: PASSWORD)

    def test_target_flag_needs_a_profile(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                sl.main(["--check-target", "stg", "--target", "stg"])

    def test_check_target_report_is_read_only_and_says_refused(self):
        rc, out, _ = self._main("--check-target", "stg")
        self.assertEqual(rc, 0)
        self.assertIn("target stg: ok", out)
        self.assertIn("demo (role participant; purpose agent testing)", out)
        self.assertIn("kind            shared", out)
        self.write(production=["127.0.0.1"])
        rc, out, _ = self._main("--check-target", "stg")
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED", out)
        rc, _, err = self._main("--check-target", "nope")
        self.assertEqual(rc, 1)
        self.assertFalse(any(self.dir.glob("*.state.json")))


if __name__ == "__main__":
    unittest.main()
