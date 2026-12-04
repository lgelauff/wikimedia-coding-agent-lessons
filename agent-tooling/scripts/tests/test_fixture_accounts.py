"""Offline tests for fixture_accounts.py and session_login.py --fixture.

The Keychain is replaced by a dict and the app by a local HTTP server, so no real
credential is created or read. The central assertion, as for session-login: the generated
password never reaches stdout, stderr, the fixtures file or a command line.

unittest only, so it runs on /usr/bin/python3 3.9:
    python3 -m unittest agent-tooling.scripts.tests.test_fixture_accounts
"""
import contextlib
import datetime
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
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
import fixture_accounts as fa  # noqa: E402
import session_login as sl  # noqa: E402

COOKIE = "s%3A7.fixturesignature"
DAY = datetime.date(2026, 11, 29)
USER = "agent-test-20261129-facilitator2"


class FakeKeychain:
    def __init__(self):
        self.items = {}

    def store(self, service, account, password):
        self.items[(service, account)] = password
        return True

    def get(self, service, account):
        return self.items.get((service, account))

    def delete(self, service, account):
        return self.items.pop((service, account), None) is not None


class FakePage:
    def __init__(self):
        self.filled = {}

    def fill(self, selector, value):
        self.filled[selector] = value


def run(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = fn(*a, **kw)
        except (fa.ConfigError, fa.Refused, sl.ConfigError) as e:
            code = e
    return code, out.getvalue(), err.getvalue()


class _Base(unittest.TestCase):
    targets = {"sandbox1": {"base_url": "https://sandbox1.example.org", "fixture_accounts": True,
                            "fixture_max": 2},
               "shared1": {"base_url": "https://staging.example.org"}}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name) / "sessions"
        self.dir.mkdir()
        self._env = mock.patch.dict(os.environ, {"AGENT_SESSIONS_DIR": str(self.dir)})
        self._env.start()
        self.write_targets(self.targets)
        self.kc = FakeKeychain()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def write_targets(self, targets, **doc):
        # No label_pattern by default: the playbook's default applies (sandbox1, staging pass).
        doc["targets"] = targets
        (self.dir / "staging-targets.json").write_text(json.dumps(doc))

    def new(self, label="facilitator2", target="sandbox1"):
        return run(fa.new, target, label, role="participant", run="r1", today=DAY, store=self.kc.store)

    def password(self, target="sandbox1", user=USER):
        return self.kc.items[(fa.keychain_service(target), user)]


class NewTests(_Base):
    def test_new_stores_password_only_in_keychain(self):
        code, out, err = self.new()
        self.assertEqual(code, 0, err)
        pw = self.password()
        self.assertGreaterEqual(len(pw), 32)
        self.assertNotIn(pw, out + err)
        self.assertIn(USER, out)
        self.assertIn(f"{USER}@example.org", out)
        f = fa.fixtures_file("sandbox1")
        self.assertNotIn(pw, f.read_text())
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        entry = json.loads(f.read_text())["accounts"][0]
        self.assertEqual(entry["username"], USER)
        self.assertIsNone(entry["retired_at"])
        self.assertNotIn("password", entry)

    def test_passwords_differ_between_accounts(self):
        self.new("a1")
        self.new("a2")
        pws = list(self.kc.items.values())
        self.assertEqual(len(set(pws)), 2)

    def test_refused_without_doc_unlisted_or_not_allowed(self):
        code, _, _ = self.new(target="shared1")
        self.assertIsInstance(code, fa.Refused)            # listed, but fixtures not allowed
        code, _, _ = self.new(target="unlisted")
        self.assertIsInstance(code, fa.Refused)            # not pre-agreed
        (self.dir / "staging-targets.json").unlink()
        code, _, _ = self.new()
        self.assertIsInstance(code, fa.ConfigError)        # no doc at all
        self.assertEqual(self.kc.items, {})

    def test_bad_names_are_refused_before_any_file_access(self):
        code, _, _ = run(fa.new, "../etc", "x", today=DAY, store=self.kc.store)
        self.assertIsInstance(code, fa.ConfigError)
        code, _, _ = self.new(label="Bad Label")
        self.assertIsInstance(code, fa.ConfigError)
        self.assertEqual(self.kc.items, {})

    def test_cap_and_duplicates(self):
        self.assertEqual(self.new("a1")[0], 0)
        self.assertIsInstance(self.new("a1")[0], fa.Refused)   # duplicate live username
        self.assertEqual(self.new("a2")[0], 0)
        self.assertIsInstance(self.new("a3")[0], fa.Refused)   # fixture_max 2
        self.assertEqual(len(self.kc.items), 2)

    def test_doc_is_never_written(self):
        doc = self.dir / "staging-targets.json"
        before = doc.read_bytes()
        self.new()
        run(fa.retire, "sandbox1", USER, delete=self.kc.delete)
        self.assertEqual(doc.read_bytes(), before)


class KeychainStoreTests(unittest.TestCase):
    def test_password_goes_on_stdin_never_argv(self):
        pw = "Zx_9-" + "q" * 27
        with mock.patch.object(fa.subprocess, "run") as r:
            r.return_value = mock.Mock(returncode=0)
            self.assertTrue(fa.keychain_store("agent-fixture-s", "agent-test-1-a", pw))
        args, kwargs = r.call_args
        self.assertNotIn(pw, " ".join(args[0]))
        self.assertIn(pw, kwargs["input"])
        self.assertEqual(args[0], ["/usr/bin/security", "-i"])

    def test_values_that_need_quoting_are_refused(self):
        with mock.patch.object(fa.subprocess, "run") as r:
            with self.assertRaises(ValueError):
                fa.keychain_store("svc", "acct", "pw with space")
            with self.assertRaises(ValueError):
                fa.keychain_store("svc; delete", "acct", "pw")
        r.assert_not_called()


class FillRetireTests(_Base):
    def test_fill_types_password_without_returning_or_printing_it(self):
        self.new()
        page = FakePage()
        code, out, err = run(fa.fill, page, "#password", "sandbox1", USER, get_password=self.kc.get)
        self.assertIsNone(code)
        self.assertEqual(page.filled["#password"], self.password())
        self.assertEqual(out + err, "")

    def test_fill_refuses_unknown_and_retired(self):
        self.new()
        code, _, _ = run(fa.fill, FakePage(), "#p", "sandbox1", "agent-test-20261129-nobody",
                         get_password=self.kc.get)
        self.assertIsInstance(code, fa.Refused)
        run(fa.retire, "sandbox1", USER, app_removed=True, delete=self.kc.delete)
        page = FakePage()
        code, _, _ = run(fa.fill, page, "#p", "sandbox1", USER, get_password=self.kc.get)
        self.assertIsInstance(code, fa.Refused)
        self.assertEqual(page.filled, {})

    def test_retired_account_cannot_fill_even_if_keychain_delete_failed(self):
        # The live check must stand on its own, not lean on the Keychain item being gone.
        self.new()
        run(fa.retire, "sandbox1", USER, app_removed=True, delete=lambda s, a: False)
        self.assertIn((fa.keychain_service("sandbox1"), USER), self.kc.items)
        page = FakePage()
        code, _, _ = run(fa.fill, page, "#p", "sandbox1", USER, get_password=self.kc.get)
        self.assertIsInstance(code, fa.Refused)
        self.assertEqual(page.filled, {})

    def test_retire_removes_keychain_and_state_and_flags_leftovers(self):
        self.new()
        sp = fa.state_path("sandbox1", USER)
        sp.parent.mkdir(parents=True)
        sp.write_text("{}")
        code, out, _ = run(fa.retire, "sandbox1", USER, delete=self.kc.delete)
        self.assertEqual(code, 0)
        self.assertEqual(self.kc.items, {})
        self.assertFalse(sp.exists())
        self.assertIn("LEFTOVER", out)                       # app removal not confirmed
        code, out, _ = run(fa.list_entries, "sandbox1")
        self.assertIn("app account may remain", out)
        self.assertEqual(run(fa.retire, "sandbox1", USER, delete=self.kc.delete)[0], 1)

    def test_retire_frees_a_slot_under_the_cap(self):
        self.new("a1")
        self.new("a2")
        run(fa.retire, "sandbox1", "agent-test-20261129-a1", app_removed=True, delete=self.kc.delete)
        self.assertEqual(self.new("a3")[0], 0)

    def test_leftover_keeps_its_slot_and_is_flagged(self):
        # Review defect 7: retire without --app-removed used to free the slot silently.
        self.new("a1")
        self.new("a2")
        run(fa.retire, "sandbox1", "agent-test-20261129-a1", delete=self.kc.delete)
        code, _, _ = self.new("a3")
        self.assertIsInstance(code, fa.Refused)
        self.assertIn("leftover", str(code))
        _, out, _ = run(fa.list_entries, "sandbox1")
        self.assertIn("LEFTOVER", out)

    def test_leftover_can_be_marked_app_removed_later(self):
        self.new("a1")
        self.new("a2")
        user = "agent-test-20261129-a1"
        run(fa.retire, "sandbox1", user, delete=self.kc.delete)
        code, out, _ = run(fa.retire, "sandbox1", user, app_removed=True, delete=self.kc.delete)
        self.assertEqual(code, 0)
        self.assertIn("marked removed", out)
        _, out, _ = run(fa.list_entries, "sandbox1")
        self.assertNotIn("LEFTOVER", out)
        self.assertEqual(self.new("a3")[0], 0)                # the slot is free again
        # a leftover is not retired twice without --app-removed
        run(fa.retire, "sandbox1", "agent-test-20261129-a2", delete=self.kc.delete)
        code, _, err = run(fa.retire, "sandbox1", "agent-test-20261129-a2", delete=self.kc.delete)
        self.assertEqual(code, 1)
        self.assertIn("LEFTOVER", err)

    def test_username_is_never_reused_even_after_retirement(self):
        self.new()
        run(fa.retire, "sandbox1", USER, app_removed=True, delete=self.kc.delete)
        code, _, _ = self.new()
        self.assertIsInstance(code, fa.Refused)
        self.assertIn("already used", str(code))

    def test_fixtures_file_that_is_not_an_object_is_a_config_error(self):
        f = fa.fixtures_file("sandbox1")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("[]")
        code, _, _ = self.new()
        self.assertIsInstance(code, fa.ConfigError)


class StepZeroTests(_Base):
    """Review defects 5/6: fixtures used to skip the production and label checks."""

    def test_production_host_is_refused_for_new_and_fill(self):
        self.write_targets(self.targets, production_hosts=["sandbox1.example.org"])
        code, _, _ = self.new()
        self.assertIsInstance(code, fa.Refused)
        self.assertIn("production", str(code))
        self.assertEqual(self.kc.items, {})

    def test_also_in_env_production_host_is_refused(self):
        t = {"sandbox1": dict(self.targets["sandbox1"], also_in_env=["api.example.org"])}
        self.write_targets(t, production_hosts=["api.example.org"])
        self.assertIsInstance(self.new()[0], fa.Refused)

    def test_default_label_pattern_applies_when_doc_has_none(self):
        self.write_targets({"prod1": {"base_url": "https://www.example.org", "fixture_accounts": True}})
        code, _, _ = self.new(target="prod1")
        self.assertIsInstance(code, fa.Refused)
        self.assertIn("label_pattern", str(code))

    def test_a_later_label_counts_but_the_tld_does_not(self):
        self.assertTrue(sl.staging_label_ok("app.staging.example.org", sl.DEFAULT_LABEL_PATTERN))
        self.assertTrue(sl.staging_label_ok("test2.example.org", sl.DEFAULT_LABEL_PATTERN))
        self.assertFalse(sl.staging_label_ok("example.dev", sl.DEFAULT_LABEL_PATTERN))
        self.assertFalse(sl.staging_label_ok("www.example.org", sl.DEFAULT_LABEL_PATTERN))
        self.assertFalse(sl.staging_label_ok("staging", sl.DEFAULT_LABEL_PATTERN))
        self.assertFalse(sl.staging_label_ok("staging-prod.example.org", sl.DEFAULT_LABEL_PATTERN))


class _App(http.server.BaseHTTPRequestHandler):
    password = None

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        ok = body.get("username") == USER and body.get("password") == _App.password
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if ok:
            self.send_header("Set-Cookie", f"sid={COOKIE}; Path=/")
        self.end_headers()
        self.wfile.write(json.dumps({"status": "ok"} if ok else {"status": "error", "error": "bad"}).encode())

    def do_GET(self):
        ok = f"sid={COOKIE}" in (self.headers.get("Cookie") or "")
        self.send_response(200 if ok else 302)
        if not ok:
            self.send_header("Location", "/login")
        self.end_headers()
        self.wfile.write(b"[]")


class SessionLoginFixtureTests(_Base):
    def setUp(self):
        super().setUp()
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _App)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.local1 = {"local1": {
            "base_url": f"http://127.0.0.1:{self.srv.server_port}", "fixture_accounts": True,
            "fixture_login": {"login_path": "/login", "check_path": "/api/me"}}}
        self.write_targets(self.local1, label_pattern="^127$")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def test_fixture_login_saves_state_in_fixtures_dir_and_prints_no_secret(self):
        self.assertEqual(self.new(target="local1")[0], 0)
        _App.password = self.password("local1")
        code, out, err = run(sl.login_fixture, f"local1/{USER}", get_password=self.kc.get)
        self.assertEqual(code, 0, err)
        self.assertNotIn(_App.password, out + err)
        self.assertNotIn(COOKIE, out + err)
        sp = fa.state_path("local1", USER)
        self.assertEqual(stat.S_IMODE(sp.stat().st_mode), 0o600)
        self.assertFalse(sl.state_path("local1").exists())
        # retiring removes the session file too
        run(fa.retire, "local1", USER, app_removed=True, delete=self.kc.delete)
        self.assertFalse(sp.exists())

    def test_fixture_login_refuses_retired_unknown_and_missing_login_block(self):
        self.new(target="local1")
        code, _, _ = run(sl.login_fixture, "local1/agent-test-20261129-nobody", get_password=self.kc.get)
        self.assertIsInstance(code, sl.ConfigError)
        code, _, _ = run(sl.login_fixture, "local1", get_password=self.kc.get)
        self.assertIsInstance(code, sl.ConfigError)
        run(fa.retire, "local1", USER, app_removed=True, delete=self.kc.delete)
        code, _, _ = run(sl.login_fixture, f"local1/{USER}", get_password=self.kc.get)
        self.assertIsInstance(code, sl.ConfigError)
        self.write_targets({"local1": {"base_url": "https://staging.example.org", "fixture_accounts": True}})
        self.new("b1", target="local1")
        code, _, _ = run(sl.login_fixture, "local1/agent-test-20261129-b1", get_password=self.kc.get)
        self.assertIsInstance(code, sl.ConfigError)
        self.assertIn("fixture_login", str(code))

    def test_fixture_login_refuses_a_target_that_became_production(self):
        # The account was made while the target was fine; the sign-in checks step 0 again.
        self.assertEqual(self.new(target="local1")[0], 0)
        _App.password = self.password("local1")
        self.write_targets(self.local1, label_pattern="^127$", production_hosts=["127.0.0.1"])
        code, _, _ = run(sl.login_fixture, f"local1/{USER}", get_password=self.kc.get)
        self.assertIsInstance(code, sl.ConfigError)
        self.assertIn("production", str(code))
        self.write_targets(self.local1)                       # default label pattern: 127.0.0.1 fails
        code, _, _ = run(sl.login_fixture, f"local1/{USER}", get_password=self.kc.get)
        self.assertIn("label_pattern", str(code))
        self.assertFalse(fa.state_path("local1", USER).exists())


if __name__ == "__main__":
    unittest.main()
