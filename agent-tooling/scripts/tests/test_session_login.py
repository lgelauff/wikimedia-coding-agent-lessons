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


if __name__ == "__main__":
    unittest.main()
