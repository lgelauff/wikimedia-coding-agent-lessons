"""open_waits must catch each kind of forgotten message, and stay quiet about the handled ones."""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import open_waits as ow  # noqa: E402

NOW = time.time()


def ts(minutes_ago):
    return dt.datetime.fromtimestamp(NOW - minutes_ago * 60, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def send(ago, text, to="local_b", id_="t1"):
    return {"type": "assistant", "timestamp": ts(ago), "message": {"content": [
        {"type": "tool_use", "id": id_, "name": "SendMessage", "input": {"to": to, "message": text}}]}}


def result(ago, text, id_="t1"):
    return {"type": "user", "timestamp": ts(ago), "message": {"content": [
        {"type": "tool_result", "tool_use_id": id_, "content": text}]}}


def peer(text, name="A-name"):
    return f'<cross-session-message from="local_x" from-name="{name}">\n{text}\n</cross-session-message>'


def got(ago, text):
    return {"type": "user", "timestamp": ts(ago), "message": {"content": peer(text)}}


def got_midturn(ago, text):
    return {"type": "queue-operation", "timestamp": ts(ago), "content": peer(text)}


def work(ago):
    return {"type": "assistant", "timestamp": ts(ago), "message": {"content": [{"type": "text", "text": "working"}]}}


class OpenWaits(unittest.TestCase):
    def run_on(self, *args, **sessions):
        with tempfile.TemporaryDirectory() as root:
            for sid, recs in sessions.items():
                os.makedirs(os.path.join(root, "p"), exist_ok=True)
                with open(os.path.join(root, "p", sid + ".jsonl"), "w") as f:
                    f.writelines(json.dumps(r) + "\n" for r in recs)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = ow.main(["--root", root, "--json", *args])
            return rc, json.loads(out.getvalue())

    def states(self, *args, **sessions):
        return [w["state"] for w in self.run_on(*args, **sessions)[1]]

    def test_read_and_not_answered_is_silent(self):
        rc, found = self.run_on(a=[send(300, "Is the store on hague?")],
                                b=[got(299, "Is the store on hague?"), work(200)])
        self.assertEqual((rc, [w["state"] for w in found]), (1, ["SILENT"]))
        self.assertEqual(found[0]["from"], "A-name")

    def test_received_and_no_work_since_is_idle(self):
        self.assertEqual(self.states(a=[send(300, "Ready?")], b=[got(299, "Ready?")]), ["IDLE"])

    def test_answered_is_quiet(self):
        rc, found = self.run_on(a=[send(300, "Ready?"), got(250, "Yes, ready.")],
                                b=[got(299, "Ready?"), send(251, "Yes, ready.", "local_a", "t2")])
        self.assertEqual((rc, found), (0, []))

    def test_an_answer_sent_before_the_question_does_not_close_it(self):
        self.assertEqual(self.states(a=[got(400, "Hello."), send(300, "Ready?")],
                                     b=[send(401, "Hello.", "local_a", "t2"), got(299, "Ready?"), work(100)]),
                         ["SILENT"])

    def test_arrival_in_the_middle_of_a_turn_counts_as_received(self):
        self.assertEqual(self.states(a=[send(300, "Ready?")], b=[got_midturn(299, "Ready?"), work(100)]), ["SILENT"])

    def test_question_that_never_arrived_is_unread(self):
        self.assertEqual(self.states(a=[send(300, "Ready?")], b=[work(100)]), ["UNREAD"])

    def test_refused_send_is_listed_even_without_a_question(self):
        self.assertEqual(self.states(a=[send(300, "Job is done."), result(300, "Message not delivered: session is archived")]),
                         ["FAILED"])

    def test_refused_then_sent_again_is_quiet(self):
        self.assertEqual(self.states(a=[send(300, "Job is done."), result(300, "No agent named 'X' is reachable"),
                                        send(299, "Job is done.", "local_b", "t2")], b=[got(298, "Job is done.")]), [])

    def test_a_report_without_a_question_is_quiet(self):
        self.assertEqual(self.states(a=[send(300, "Job is done.")], b=[got(299, "Job is done."), work(100)]), [])

    def test_recent_question_waits_for_min_age(self):
        s = dict(a=[send(30, "Ready?")], b=[got(29, "Ready?"), work(5)])
        self.assertEqual(self.states(**s), [])
        self.assertEqual(self.states("--min-age", "10", **s), ["SILENT"])

    def test_session_filter(self):
        s = dict(a=[send(300, "Ready?")], b=[got(299, "Ready?"), work(100)])
        self.assertEqual(self.states("--session", "a-NAME", **s), ["SILENT"])
        self.assertEqual(self.states("--session", "nobody", **s), [])

    def test_missing_root_is_an_error_not_a_clean_result(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ow.main(["--root", "/nonexistent-open-waits"]), 2)


if __name__ == "__main__":
    unittest.main()
