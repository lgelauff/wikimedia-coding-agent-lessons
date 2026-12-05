"""Offline tests for staging_drive.py: the fence, the step validation and the account and
target checks that run before any browser starts. No Playwright, no network.

    python3 -m unittest agent-tooling.scripts.tests.test_staging_drive
"""
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
import session_login as sl  # noqa: E402
import staging_drive as sd  # noqa: E402

BASE = "https://staging.example.org"


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.dir = root / "sessions"
        self.dir.mkdir()
        self.out = root / "repo" / ".claude" / "staging-verify" / "run1"
        notes = root / "notes" / "proj"
        notes.mkdir(parents=True)
        self.state_md = notes / "STATE.md"
        self.state_md.write_text("## Standing permissions\n"
                                 "- dev-login sign-in as listed test users on stg (2026-12-05)\n")
        self._env = mock.patch.dict(os.environ, {"AGENT_SESSIONS_DIR": str(self.dir),
                                                 "AGENT_NOTES_DIR": str(root / "notes")})
        self._env.start()
        self.write_targets()
        (self.dir / "profiles.json").write_text(json.dumps({"agent": {
            "base_url": BASE, "login_path": "/login", "account": "a@example.org",
            "keychain_service": "agent-agent", "check_path": "/api/me"}}))
        (self.dir / "test-users.json").write_text(json.dumps({"targets": {"stg": {
            "login": {"kind": "dev-login", "path": "/dev/login/{username}?token={secret}",
                      "keychain_service": "k", "check_path": "/api/v1/session",
                      "check_user_field": "data.user.username"},
            "users": [{"username": "dev-user-2"}],
            "standing_permission": {"sign_in": True, "granted_on": "2026-12-05", "target": "stg",
                                    "state_md": str(self.state_md)}}}}))
        self.steps = root / "steps.json"

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def write_targets(self, production=(), **entry):
        e = {"base_url": BASE, "also_in_env": ["assets.staging.example.org"],
             "accounts": [{"profile": "agent", "role": "participant"}],
             "api_shortcuts": ["GET /api/v1/consultations/{id}"]}
        e.update(entry)
        (self.dir / "staging-targets.json").write_text(json.dumps(
            {"production_hosts": list(production), "targets": {"stg": e}}))

    def t(self):
        return sl.check_target("stg")

    def errs(self, steps, fixture_ok=False):
        return sd.validate_steps(steps, self.t(), who="anon", fixture_ok=fixture_ok)


class FenceTests(unittest.TestCase):
    hosts = {"staging.example.org", "assets.staging.example.org"}

    def test_env_hosts_pass_any_method(self):
        self.assertEqual(sd.fence("POST", BASE + "/api/vote", False, self.hosts), (True, ""))
        self.assertTrue(sd.fence("GET", "https://assets.staging.example.org/a.js", True, self.hosts)[0])

    def test_navigation_off_the_environment_is_aborted(self):
        ok, why = sd.fence("GET", "https://login.example.com/oauth", True, self.hosts)
        self.assertFalse(ok)
        self.assertIn("left the test environment", why)

    def test_outside_reads_pass_but_outside_writes_do_not(self):
        self.assertEqual(sd.fence("GET", "https://fonts.example.net/f.woff", False, self.hosts),
                         (True, "outside read"))
        ok, why = sd.fence("POST", "https://analytics.example.net/collect", False, self.hosts)
        self.assertFalse(ok)
        self.assertIn("outside the test environment", why)

    def test_production_lookalike_is_not_an_env_host(self):
        self.assertFalse(sd.fence("GET", "https://example.org/", True, self.hosts)[0])


class StepValidationTests(_Base):
    def test_valid_steps_pass(self):
        self.assertEqual(self.errs([
            {"goto": "/c/agent-test-20261204-room", "name": "open"},
            {"click": "role=button[name=\"Join\"]"},
            {"fill": "#title", "value": "agent-test-20261204-x"},
            {"dialogs": "accept"},
            {"expect_text": "h1", "text": "room"},
            {"api": "GET /api/v1/consultations/23"},
            {"screenshot": "after-join"},
            {"goto": "https://assets.staging.example.org/x"},
        ]), [])

    def test_goto_off_the_environment_is_refused(self):
        e = self.errs([{"goto": "https://example.org/c/1"}])
        self.assertTrue(any("not on the test environment" in x for x in e), e)
        e = self.errs([{"goto": "http://staging.example.org/"}])   # downgraded scheme
        self.assertTrue(e)

    def test_goto_with_a_credential_or_the_dev_login_route_is_refused(self):
        e = self.errs([{"goto": "/x?token=abc"}])
        self.assertTrue(any("credential" in x for x in e), e)
        e = self.errs([{"goto": "/dev/login/dev-user-2"}])
        self.assertTrue(any("dev-login" in x for x in e), e)

    def test_api_must_be_a_listed_shortcut(self):
        e = self.errs([{"api": "DELETE /api/v1/consultations/23"}])
        self.assertTrue(any("api_shortcuts" in x for x in e), e)
        e = self.errs([{"api": "GET /api/v1/consultations/23/votes"}])
        self.assertTrue(any("api_shortcuts" in x for x in e), e)

    def test_malformed_steps_are_refused(self):
        self.assertTrue(self.errs([]))
        self.assertTrue(self.errs([{"click": "#a", "goto": "/"}]))           # two ops
        self.assertTrue(self.errs([{"eval": "document.cookie"}]))            # no such op
        self.assertTrue(self.errs([{"click": "#a", "script": "x"}]))         # unknown key
        self.assertTrue(self.errs([{"fill": "#a"}]))                         # no value
        self.assertTrue(self.errs([{"dialogs": "maybe"}]))
        self.assertTrue(self.errs([{"screenshot": "../x"}]))

    def test_fixture_password_needs_a_fixture_target(self):
        step = [{"fill_fixture_password": "#pw", "username": "agent-test-20261204-a"}]
        self.assertTrue(any("fixture_accounts" in x for x in self.errs(step)))
        self.assertEqual(self.errs(step, fixture_ok=True), [])


class PrepareTests(_Base):
    def prep(self, who="anon", steps=None, out=None):
        self.steps.write_text(json.dumps(steps or [{"goto": "/"}]))
        return sd.prepare("stg", who, self.steps, out or self.out)

    def test_anon_run_prepares_with_pacing_from_the_doc(self):
        self.write_targets(max_requests_per_minute=12)
        p = self.prep()
        self.assertIsNone(p["session"])
        self.assertEqual(p["interval"], 5.0)

    def test_step_zero_runs_first(self):
        self.write_targets(production=["staging.example.org"])
        with self.assertRaisesRegex(sl.TargetRefused, "production"):
            self.prep()
        self.write_targets(base_url="https://www.example.org")
        with self.assertRaisesRegex(sl.TargetRefused, "label_pattern"):
            self.prep()

    def test_profile_must_be_listed_and_signed_in(self):
        self.write_targets(accounts=["someone-else"])
        with self.assertRaisesRegex(sl.TargetRefused, "accounts"):
            self.prep("profile:agent")
        self.write_targets()
        with self.assertRaisesRegex(sl.ConfigError, "sign in first: session_login.py agent --target stg"):
            self.prep("profile:agent")
        sl._write_private(sl.state_path("agent"), {"cookies": [], "origins": []})
        self.assertEqual(self.prep("profile:agent")["session"], sl.state_path("agent"))

    def test_dev_login_user_must_be_listed(self):
        with self.assertRaisesRegex(sl.ConfigError, "not a listed test user"):
            self.prep("dev-login:dev-user-1")
        with self.assertRaisesRegex(sl.ConfigError, "--dev-login stg/dev-user-2"):
            self.prep("dev-login:dev-user-2")

    def test_dev_login_run_refused_once_the_grant_is_gone_from_state_md(self):
        sl._write_private(sl.dev_login_state_path("stg", "dev-user-2"), {"cookies": [], "origins": []})
        self.assertEqual(self.prep("dev-login:dev-user-2")["session"],
                         sl.dev_login_state_path("stg", "dev-user-2"))
        self.state_md.write_text("## Standing permissions\n- read-only GitHub access\n")
        with self.assertRaisesRegex(sl.TargetRefused, "drifted"):
            self.prep("dev-login:dev-user-2")

    def test_fixture_must_be_live_on_a_fixture_target(self):
        with self.assertRaisesRegex(sd.Refused, "fixture_accounts"):
            self.prep("fixture:agent-test-20261204-a")
        self.write_targets(fixture_accounts=True)
        with self.assertRaisesRegex(sd.Refused, "not a live fixture"):
            self.prep("fixture:agent-test-20261204-a")

    def test_bad_who_and_out_dir_are_refused(self):
        for who in ("profile", "root:x", "profile:"):
            with self.assertRaises(sl.ConfigError, msg=who):
                self.prep(who)
        with self.assertRaisesRegex(sl.ConfigError, ".claude"):
            self.prep(out=pathlib.Path(self.tmp.name) / "public")

    def test_main_check_validates_without_a_browser(self):
        self.steps.write_text(json.dumps([{"goto": "/"}]))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sd, "run", side_effect=AssertionError("browser started")):
            rc = sd.main(["stg", "--as", "anon", "--steps", str(self.steps), "--out", str(self.out),
                          "--check"])
            self.assertEqual(rc, 0, err.getvalue())
            self.steps.write_text(json.dumps([{"goto": "https://example.org/"}]))
            rc = sd.main(["stg", "--as", "anon", "--steps", str(self.steps), "--out", str(self.out),
                          "--check"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid steps", err.getvalue())


if __name__ == "__main__":
    unittest.main()
