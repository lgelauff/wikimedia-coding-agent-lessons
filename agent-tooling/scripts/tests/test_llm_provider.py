"""Offline tests for llm_provider dispatch and the LiftWing 5xx pause (no real LLM calls)."""
import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import llm_provider as lp  # noqa: E402
import rate_budget as rb  # noqa: E402

PAUSE = 900


class Base(unittest.TestCase):
    """Clean provider environment, rate state in a temp dir, no network, no real sleep."""

    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AGENT_LLM_", "AGENT_RATE_")) and not k.endswith("_API_KEY")}
        env["AGENT_RATE_STATE_DIR"] = self.state.name
        self.patch(mock.patch.dict(os.environ, env, clear=True))

        # One fake clock for both modules: sleeping advances it.
        self.now = 1_800_000_000.0
        self.slept = []

        def sleep(s):
            self.slept.append(s)
            self.now += s

        self.patch(mock.patch.object(lp.time, "sleep", sleep))
        self.patch(mock.patch.object(lp.time, "time", lambda: self.now))
        self.urlopen = self.patch(mock.patch.object(
            lp.urllib.request, "urlopen", side_effect=AssertionError("unexpected request")))
        self.patch(mock.patch.object(sys, "stderr", io.StringIO()))

    def patch(self, p):
        self.addCleanup(p.stop)
        return p.start()


def reply(text="ok"):
    body = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
    r = mock.MagicMock()
    r.__enter__.return_value.read.return_value = body
    return r


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://example.invalid", code, "x", headers or {}, None)


class Dispatch(Base):
    def test_default_provider_is_claude_code(self):
        self.assertEqual(lp._provider(), "claude-code")

    def test_global_var_selects_provider(self):
        os.environ["AGENT_LLM_PROVIDER"] = "OpenRouter"      # case-insensitive
        self.assertEqual(lp._provider(), "openrouter")

    def test_unknown_provider_raises_without_retry(self):
        os.environ["AGENT_LLM_PROVIDER"] = "bogus"
        with self.assertRaisesRegex(ValueError, "bogus"):
            lp.query_llm("hi")
        self.assertEqual(self.slept, [])

    def test_http_provider_requires_key(self):
        os.environ["AGENT_LLM_PROVIDER"] = "mistral"
        os.environ["AGENT_SECRETS_FILE"] = os.path.join(self.state.name, "none")
        with self.assertRaisesRegex(RuntimeError, "MISTRAL_API_KEY"):
            lp.query_llm("hi")

    def test_liftwing_needs_no_key_and_puts_model_in_url(self):
        os.environ["AGENT_LLM_PROVIDER"] = "liftwing"
        with mock.patch.object(lp, "_http_chat", return_value="ok") as http:
            self.assertEqual(lp.query_llm("hi"), "ok")
        url, key_env, model = http.call_args.args[:3]
        self.assertIsNone(key_env)                           # keyless: no Bearer at all
        self.assertEqual(model, lp.LIFTWING_DEFAULT_MODEL)
        self.assertTrue(url.startswith("https://api.wikimedia.org/"))
        self.assertTrue(url.endswith("/models/llm-qwen3-14b/openai/v1/chat/completions"))

    def test_liftwing_model_override_flows_into_url(self):
        os.environ.update(AGENT_LLM_PROVIDER="liftwing", AGENT_LLM_MODEL="llm-qwen36-27b")
        with mock.patch.object(lp, "_http_chat", return_value="ok") as http:
            lp.query_llm("hi")
        self.assertEqual(http.call_args.args[2], "llm-qwen36-27b")
        self.assertIn("/models/llm-qwen36-27b/openai/", http.call_args.args[0])

    def test_strip_reasoning_removes_only_leading_think_block(self):
        self.assertEqual(lp.strip_reasoning("<think>weighing it</think>Answer: 42"), "Answer: 42")
        self.assertEqual(lp.strip_reasoning("  <think>a\nb</think>\n\nfinal"), "final")
        self.assertEqual(lp.strip_reasoning("plain answer"), "plain answer")
        # a later </think> is content, not a reasoning wrapper
        self.assertEqual(lp.strip_reasoning("Answer mentions </think> inline"),
                         "Answer mentions </think> inline")

    def test_http_chat_sets_user_agent_and_omits_auth_when_keyless(self):
        self.urlopen.side_effect = [reply("<think>x</think>hi")]
        self.assertEqual(
            lp._http_chat("https://example.invalid/v1/chat", None, "m", "p", None, 10), "hi")
        hdrs = {k.lower(): v for k, v in self.urlopen.call_args.args[0].headers.items()}
        self.assertNotIn("authorization", hdrs)
        self.assertEqual(hdrs["user-agent"], lp.USER_AGENT)

    def test_claude_code_strips_routing_env_keeps_oauth(self):
        routing = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
                   "AWS_SECRET_ACCESS_KEY", "CLAUDE_CODE_USE_BEDROCK", "HTTPS_PROXY")
        os.environ.update({k: "x" for k in routing}, CLAUDE_CODE_OAUTH_TOKEN="tok")
        done = types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(lp.subprocess, "run", return_value=done) as run:
            self.assertEqual(lp._claude_code("hi", None, None, 10), "ok")
        env = run.call_args.kwargs["env"]
        for k in routing:
            self.assertNotIn(k, env)
        self.assertEqual(env.get("CLAUDE_CODE_OAUTH_TOKEN"), "tok")

    def test_dispatch_routes_to_claude_code(self):
        with mock.patch.object(lp, "_claude_code", return_value="ok") as cc:
            self.assertEqual(lp.query_llm("prompt", system="sys"), "ok")
        self.assertEqual(cc.call_args.args[:2], ("prompt", "sys"))

    def test_query_llm_retries_then_succeeds(self):
        with mock.patch.object(lp, "_claude_code",
                               side_effect=[RuntimeError("429 rate limit"), "ok"]) as cc:
            self.assertEqual(lp.query_llm("x", retries=2), "ok")
        self.assertEqual(cc.call_count, 2)
        self.assertEqual(self.slept, [1])


class LiftwingServerError(Base):
    def setUp(self):
        super().setUp()
        os.environ["AGENT_LLM_PROVIDER"] = "liftwing"

    def fail_once(self, code=503, headers=None):
        self.urlopen.side_effect = [http_error(code, headers), reply("late")]
        with self.assertRaises(RuntimeError) as cm:
            lp.query_llm("x")
        return cm.exception

    def test_5xx_is_not_retried(self):
        for code in (500, 502, 503, 504):
            with self.subTest(code=code):
                self.now += 10 * PAUSE
                self.urlopen.reset_mock()
                exc = self.fail_once(code)
                self.assertEqual(self.urlopen.call_count, 1)
                self.assertEqual(self.slept, [])             # and the caller is not blocked
                self.assertIn(str(code), str(exc))
                self.assertIsInstance(exc, rb.RateBudgetExceeded)

    def test_refused_within_the_pause_and_allowed_after_it(self):
        self.fail_once()
        self.now += PAUSE - 1
        with self.assertRaisesRegex(RuntimeError, "paused"):
            lp.query_llm("y")
        self.assertEqual(self.urlopen.call_count, 1)         # refused without a request
        self.now += 2
        self.assertEqual(lp.query_llm("y"), "late")

    def test_pause_holds_for_another_process(self):
        self.fail_once()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import rate_budget as r\n"
                "r.time.time = lambda: float(sys.argv[2])\n"
                "try: r.RateBudget('liftwing').acquire()\n"
                "except r.ServicePaused: print('paused')\n")
        out = lp.subprocess.run(
            [sys.executable, "-c", code, os.path.dirname(os.path.abspath(lp.__file__)),
             str(self.now + 60)], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "paused", out.stderr)

    def test_pause_holds_when_the_request_budget_is_disabled(self):
        os.environ["AGENT_RATE_DISABLE"] = "1"
        self.fail_once()
        with self.assertRaisesRegex(RuntimeError, "paused"):
            lp.query_llm("y")
        self.assertEqual(self.urlopen.call_count, 1)

    def test_explicit_wait_retries_only_after_the_pause(self):
        os.environ["AGENT_RATE_WAIT"] = "1"
        self.urlopen.side_effect = [http_error(503), reply("late")]
        start = self.now
        self.assertEqual(lp.query_llm("x"), "late")
        self.assertGreaterEqual(self.now - start, PAUSE)

    def test_explicit_wait_is_bounded_by_retries(self):
        os.environ["AGENT_RATE_WAIT"] = "1"
        self.urlopen.side_effect = [http_error(503) for _ in range(3)]
        with self.assertRaises(rb.RateBudgetExceeded):
            lp.query_llm("x", retries=2)
        self.assertEqual(self.urlopen.call_count, 3)

    def test_longer_retry_after_is_honoured_and_shorter_is_not(self):
        self.assertEqual(self.fail_once(headers={"Retry-After": "5"}).wait_seconds, PAUSE)
        self.now += PAUSE + 1
        self.assertEqual(self.fail_once(headers={"Retry-After": "3600"}).wait_seconds, 3600)
        self.now += PAUSE + 1
        with self.assertRaisesRegex(RuntimeError, "paused"):
            lp.query_llm("y")

    def test_unwritable_pause_still_means_no_quick_retry(self):
        with mock.patch.object(rb.RateBudget, "pause", side_effect=OSError("disk full")):
            self.assertIn("NOT be stored", str(self.fail_once()))
        self.assertEqual(self.urlopen.call_count, 1)

    def test_unwritable_pause_with_wait_still_sleeps_it_out(self):
        os.environ["AGENT_RATE_WAIT"] = "1"
        self.urlopen.side_effect = [http_error(503), reply("late")]
        start = self.now
        with mock.patch.object(rb.RateBudget, "pause", side_effect=OSError("disk full")):
            self.assertEqual(lp.query_llm("x"), "late")
        self.assertGreaterEqual(self.now - start, PAUSE)

    def test_nonsense_retry_after_still_pauses(self):
        for value, want in (("inf", rb.MAX_PAUSE), ("nan", PAUSE), ("soon", PAUSE)):
            with self.subTest(value=value):
                self.now += 2 * rb.MAX_PAUSE
                self.assertEqual(self.fail_once(headers={"Retry-After": value}).wait_seconds, want)

    def test_4xx_does_not_pause(self):
        self.urlopen.side_effect = [http_error(404), reply("fine")]
        self.assertEqual(lp.query_llm("x"), "fine")

    def test_a_429_that_asks_for_a_long_wait_pauses_the_service(self):
        exc = self.fail_once(429, {"Retry-After": "1347"})       # what LiftWing has really asked for
        self.assertEqual((exc.wait_seconds, self.slept, self.urlopen.call_count), (1347, [], 1))
        self.now += 1346
        with self.assertRaisesRegex(RuntimeError, "paused"):
            lp.query_llm("y")
        self.now += 2
        self.assertEqual(lp.query_llm("y"), "late")

    def test_a_429_with_a_short_wait_still_waits_here(self):
        self.urlopen.side_effect = [http_error(429, {"Retry-After": "20"}), reply("ok")]
        self.assertEqual(lp.query_llm("x"), "ok")
        self.assertEqual(self.slept[0], 20)

    def test_other_providers_keep_the_quick_retry(self):
        os.environ.update(AGENT_LLM_PROVIDER="mistral", MISTRAL_API_KEY="test")  # pragma: allowlist secret
        self.urlopen.side_effect = [http_error(503), reply("ok")]
        self.assertEqual(lp.query_llm("x"), "ok")
        self.assertEqual(self.slept, [1])


class PauseState(Base):
    def test_a_later_shorter_pause_does_not_shorten_it(self):
        b = rb.RateBudget("liftwing")
        b.pause(3600, reason="HTTP 503")
        b.pause(900, reason="HTTP 503")
        self.assertEqual(b.status()["paused_seconds"], 3600)

    def test_unreadable_pause_file_still_pauses_then_expires(self):
        b = rb.RateBudget("liftwing")
        with open(b.pause_path, "w") as fh:
            fh.write("{broken")
        os.utime(b.pause_path, (self.now, self.now))
        with self.assertRaises(rb.ServicePaused):
            b.acquire()
        self.now += PAUSE + 1
        self.assertTrue(b.acquire())

    def test_refusal_spends_no_token(self):
        b = rb.RateBudget("liftwing")
        b.pause(900, reason="HTTP 503")
        with self.assertRaises(rb.ServicePaused):
            b.acquire()
        self.assertEqual(b.calls_last_hour(), 0)


class Callers(Base):
    """Batch callers stop, or report it, when LiftWing is paused."""

    def setUp(self):
        super().setUp()
        os.environ["AGENT_LLM_PROVIDER"] = "liftwing"
        self.urlopen.side_effect = lambda *a, **k: (_ for _ in ()).throw(http_error(503))

    def write(self, name, rows):
        p = os.path.join(self.state.name, name)
        with open(p, "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows))
        return p

    def test_bench_raters_stop_and_exit_nonzero(self):
        import bench_agreement
        import bench_prompt_sweep
        import bench_source_extraction
        row = {"prompt": "p", "arm": "bare", "item_id": "a", "gold": "x", "diff": "d",
               "kind": "k", "claim": "c", "candidates": ["s"]}
        for mod in (bench_agreement, bench_prompt_sweep, bench_source_extraction):
            with self.subTest(mod=mod.__name__):
                self.now += 10 * PAUSE
                self.urlopen.reset_mock()
                items = self.write("items.jsonl", [{**row, "id": i} for i in range(5)])
                out = os.path.join(self.state.name, mod.__name__)
                args = types.SimpleNamespace(items=items, out=out, timeout=5, max_chars=100,
                                             rater=["liftwing:llm-qwen3-14b"])
                self.assertEqual(mod.rate(args), 2)
                self.assertEqual(self.urlopen.call_count, 1)
                self.assertEqual(os.path.getsize(out), 0)    # no error rows; resume redoes them

    def test_score_candidates_keep_only_still_reports_the_failure(self):
        import score_candidates
        src = self.write("c.jsonl", [{"title": "a"}, {"title": "b"}])
        out = os.path.join(self.state.name, "scored.jsonl")
        argv = ["x", "--in", src, "--focus", "f", "--keep-only", "--out", out]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(score_candidates.main(), 2)
        self.assertEqual(self.urlopen.call_count, 1)

    def test_standalone_suite_waits_15_minutes(self):
        import liftwing_suite as ls
        self.urlopen.side_effect = [http_error(503), reply("ok")]
        start = self.now
        self.assertEqual(ls.Caller(ls.Rate())("m", "s", "p")["text"], "ok")
        self.assertGreaterEqual(self.now - start, PAUSE)


if __name__ == "__main__":
    unittest.main()
