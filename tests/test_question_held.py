#!/usr/bin/env python3
"""A background Claude session at an open question that its transcript does not show (measured 2026-12-06: a role
called AskUserQuestion, and ten hours later `claude agents` said `waitingFor: "input needed"` while the transcript ended
at the tool call before the question). The watcher held every wake at the question (the row said so), but would not
deliver the maintainer's answer through it (the transcript showed none): nothing was delivered until a person attached.

Covers the row's word for a question (health.claude_row_question, claude_question_id), the watcher's checks agreeing
(claude_session_hold, question_stays, through_question and its token), the delivery with no transcript question id,
and health's `question-held` finding. Synthetic throughout: a scratch ledger, a fake agents row, a scratch transcript
with no AskUserQuestion entry; no harness CLI is run and nothing is stopped."""

import selftest_env  # noqa: F401
import datetime
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import ask_answers as AA  # noqa: E402
import backends  # noqa: E402
import health  # noqa: E402
import ledger_watch as lw  # noqa: E402
import park  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

SESSION = "c0ffee11-2222-4333-8444-555566667777"
ASKS = ["Run the second sweep on the larger graph, or stop at the first?", "Keep the old baseline in the report?"]
STARTED = 1765040000000


def answer(n, choice):
    """The Asks dialog's line for ask n (model.js batchAnswerText)."""
    a = ASKS[n - 1]
    return f"{AA.name({'n': n, 'id': AA.ask_id(a), 'lead': AA.ask_lead(a)})}: {choice}."


def ago(m):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")


# the transcript's last entries: a Bash call and its result, then nothing (the question is open, and not written)
TRANSCRIPT = [
    {"type": "user", "message": {"role": "user", "content": "LEDGER-WAKE r: work on the sweep"}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "id": "b1",
                                                   "input": {"command": "ls"}}]}},
    {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "b1",
                                                              "content": "out"}]}},
]


class RowQuestion(unittest.TestCase):
    def test_what_the_row_says(self):
        self.assertTrue(health.claude_row_question({"waitingFor": "input needed"}))
        self.assertTrue(health.claude_row_question({"waitingFor": " Input  needed "}))
        self.assertTrue(health.claude_row_question({"status": "waiting"}))
        self.assertFalse(health.claude_row_question({"waitingFor": "permission needed", "status": "waiting"}),
                         "another kind of prompt is never closed for an answer")
        self.assertFalse(health.claude_row_question({"state": "blocked"}), "a turn that ended saying it waits")
        self.assertFalse(health.claude_row_question({}))


class Fixture(unittest.TestCase):
    """A scratch shoal with one Claude role `r` whose queue holds ASKS, its session at a question only its row shows."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"question-held-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.role = Role(slug="r", ecosystem="claude", title="r", doc="/x/r.md", fill="assigned", session=SESSION)
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role],
                              ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.led = Ledger(self.sid, root=self.root, sync=False)
        self.led.append("r", "queue", _commit=False, version=1, active="", next=[], status="wait", asks=ASKS,
                        session=SESSION)
        self.row = {"kind": "background", "id": SESSION[:8], "sessionId": SESSION, "pid": 4242, "status": "waiting",
                    "waitingFor": "input needed", "state": "blocked", "startedAt": STARTED}
        self.attached = []
        tp = os.path.join(self.root, f"{SESSION}.jsonl")
        Path(tp).write_text("".join(json.dumps(x) + "\n" for x in TRANSCRIPT))
        for p in (patch.object(backends, "fake_sessions", lambda: None),
                  patch.object(backends, "claude_agents", lambda *a, **k: [dict(self.row)]),
                  patch.object(health, "claude_transcript", lambda s: tp),
                  patch.object(health, "claude_busy", lambda: {SESSION: "blocked"}),
                  patch.object(health, "claude_job_state", lambda r: {}),
                  patch.object(park, "claude_attach_pids", lambda *a: list(self.attached))):
            p.start()
            self.addCleanup(p.stop)

    def say(self, text, wake=True):
        return self.led.append("user", "msg", _commit=False, to="r", text=text, kind="info", wake=True if wake else None)

    def through(self, ev, sc=None):
        view = View(Ledger(self.sid, root=self.root, sync=False), self.spec)
        return lw.through_question(view, "r", [(ev["id"], "MSG")], self.spec, self.role, SESSION, sc or {})


class WatcherAgrees(Fixture):
    def test_the_hold_is_a_question_and_the_answer_goes_through_it(self):
        self.assertEqual(health.claude_open_prompt(SESSION), "", "the transcript shows no question")
        self.assertEqual(health.claude_question_id(self.row, SESSION), f"row:{STARTED}")
        self.assertEqual(lw.claude_session_hold(SESSION), "question")
        self.assertEqual(lw.question_stays(self.spec, self.role, SESSION), "", "nobody attached: it may be closed")
        ev = self.say(answer(1, "Run the second sweep"))
        self.assertEqual(self.through(ev), f"{ev['id']}@row:{STARTED}")
        self.assertEqual(self.through(self.say("carry on when you can")), "", "a woken note answers no ask")
        self.assertEqual(self.through(self.say(answer(1, "Run it"), wake=False)), "", "unwoken mail")

    def test_a_client_attached_or_another_prompt_keeps_it(self):
        ev = self.say(answer(2, "Keep it"))
        self.attached[:] = [5151]
        self.assertTrue(lw.question_stays(self.spec, self.role, SESSION).startswith("a client is attached: pid 5151"))
        self.assertEqual(self.through(ev), "")
        self.attached[:] = []
        self.row["waitingFor"] = "permission needed"
        self.assertEqual(lw.claude_session_hold(SESSION), "question", "it still holds wakes")
        self.assertIn("another kind (waiting for 'permission needed')", lw.question_stays(self.spec, self.role, SESSION))
        self.assertEqual(self.through(ev), "")
        self.row.update(waitingFor=None, status="idle", state="idle")
        self.assertEqual(lw.claude_session_hold(SESSION), "", "closed: delivered as any wake")

    def test_the_token_changes_for_a_new_question_and_one_answer_never_closes_two(self):
        ev = self.say(answer(1, "Run the second sweep"))
        first = self.through(ev)
        self.assertEqual(self.through(ev, {"through": first}), first, "a retry at the same question")
        self.row.update(startedAt=STARTED + 60000, pid=4343)  # resumed with the answer, and at a new question
        second = self.through(ev)
        self.assertNotEqual(second, first)
        self.assertEqual(self.through(ev, {"through": first}), "", "the same answer never closes the next question")
        ev2 = self.say(answer(2, "Drop it"))
        self.assertEqual(self.through(ev2, {"through": first}), f"{ev2['id']}@row:{STARTED + 60000}")
        self.row.pop("startedAt")
        self.assertEqual(health.claude_question_id(self.row, SESSION), "row:4343", "no start time: the worker's pid")

    def test_the_delivery_needs_no_transcript_question_id(self):
        b = backends.ClaudeBackend()
        stopped, resumed = [], []

        def row(*a, **k):
            return dict(self.row, pid=None) if stopped else dict(self.row)
        with patch.object(b, "_row", row), patch.object(b, "stop", lambda job: stopped.append(job)), \
                patch.object(b, "_resume", lambda r, s, text, *a, **k: resumed.append((s, text)) or "resume"), \
                patch.object(health, "claude_liveness", lambda r: "blocked"), \
                patch.object(backends, "RESUME_SETTLE_S", 0):
            ch = b.deliver(self.spec, self.role, SESSION, "WAKE", through_question=True,
                           confirm=lambda: lw.question_stays(self.spec, self.role, SESSION))
        self.assertEqual((ch, stopped), ("stop+resume", [SESSION[:8]]))
        self.assertEqual(resumed, [(SESSION, backends.QUESTION_CLOSED_NOTE + "WAKE")], "the answer is the prompt")
        # a retry after a resume that failed: no worker, the row still says it waits at a question
        resumed.clear()
        self.row["pid"] = None
        with patch.object(b, "_row", lambda *a, **k: dict(self.row)), \
                patch.object(b, "_resume", lambda r, s, text, *a, **k: resumed.append(text) or "resume"):
            self.assertEqual(b.deliver(self.spec, self.role, SESSION, "WAKE"), "resume")
        self.assertTrue(resumed[0].startswith(backends.QUESTION_CLOSED_NOTE), resumed)


class QuestionHeld(Fixture):
    def hold(self, m=45, client_pid=0):
        return {"reason": "question", "since": ago(m), "events": 2, "client": "", "pid": 0, "attached": False,
                "client_pid": client_pid, "client_since": ago(m) if client_pid else ""}

    def held(self, hold, offline=True, sc=None, spec=None):
        view = View(Ledger(self.sid, root=self.root, sync=False), self.spec)
        return health.question_held(spec or self.spec, view, self.role, hold, sc or {}, offline)

    def test_raised_offline_past_its_threshold_with_the_remedy(self):
        c = self.held(self.hold())
        self.assertEqual((c["condition"], c["slug"], c["answer_pending"]), ("question-held", "r", False))
        self.assertEqual(c["key"], f"question-held:{self.hold()['since']}")
        self.assertTrue(c["detail"].startswith("held: its session has sat at an open question for 45 min with no client "
                                               "attached; user offline."), c["detail"])
        self.assertIn("no answer is pending", c["detail"])
        self.assertIn(f"`shoal msg --shoal {self.sid} --to r --wake --text \"re ask <n> [<id>] <answer>\"`", c["detail"])
        self.assertIn(f"`re ask 1 [{AA.ask_id(ASKS[0])}]`", c["detail"])
        self.assertIn("or attach to the session and answer it there", c["detail"])
        self.assertIsNone(self.held(self.hold(), offline=False), "online: the maintainer sees it")
        self.assertIsNone(self.held(self.hold(m=20)), "inside the threshold")
        self.assertIsNone(self.held(self.hold(client_pid=5151)), "a client attached: question-attached says it")
        self.assertIsNone(self.held(dict(self.hold(), reason="busy")))
        slow = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role], features={"health": {
            "question_held_min": 60}}, ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.assertIsNone(self.held(self.hold(), spec=slow), "the config key sets it")
        self.assertIsNotNone(self.held(self.hold(m=61), spec=slow))
        self.assertIn("question-held", health.HOLD_EXEMPT)
        self.assertEqual(health.LADDERS["question-held"], [(0, "page")])

    def test_it_says_an_answer_is_pending(self):
        ev = self.say(answer(1, "Run the second sweep"))
        self.say("thanks")
        c = self.held(self.hold())
        self.assertTrue(c["answer_pending"])
        self.assertIn(f"an answer is pending ({ev['id']}): its watcher delivers it through the question at its next "
                      f"tick.", c["detail"])
        self.assertIn("no answer is pending", self.held(self.hold(), sc={"delivered": ev["id"]})["detail"],
                      "one already delivered is not pending")
        self.attached[:] = [5151]  # the watcher's own check before a stop: said with it
        self.assertIn("but not now: a client is attached", self.held(self.hold())["detail"])


if __name__ == "__main__":
    unittest.main()
