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


class _DevApp(http.server.BaseHTTPRequestHandler):
    redirect_to = "/"  # tests override to probe off-host redirects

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
            self.send_response(302)
            self.send_header("Location", type(self).redirect_to)
            self.send_header("Set-Cookie", f"session={DEV_COOKIE}.{user}; Path=/; HttpOnly")
            self.end_headers()
        elif self.path == "/api/v1/session":
            cookie = self.headers.get("Cookie") or ""
            user = cookie.rsplit(".", 1)[-1] if DEV_COOKIE in cookie else None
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
        _DevApp.redirect_to = "/"
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _DevApp)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name) / "sessions"
        self.dir.mkdir()
        self._old_env = os.environ.get("AGENT_SESSIONS_DIR")
        os.environ["AGENT_SESSIONS_DIR"] = str(self.dir)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self._write_targets()
        (self.dir / "test-users.json").write_text(json.dumps({"targets": {"stg": {
            "login": {"kind": "dev-login", "path": "/dev/login/{username}?token={secret}",
                      "keychain_service": "agent-devlogin-stg", "check_path": "/api/v1/session",
                      "check_user_field": "data.user.username", "version_field": "data.gitVersion"},
            "users": [{"username": "dev-user-1"}, {"username": "dev-user-2"}, {"username": "dev-user-9"}],
        }}}))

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
        self.tmp.cleanup()

    def _run(self, spec, token=TOKEN):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = sl.login_dev(spec, get_secret=lambda s, a: token)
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


if __name__ == "__main__":
    unittest.main()
