#!/usr/bin/env python3
"""An ask the maintainer deferred with no time (`queue --hold-ask <n> --hold-until maintainer`).

Measured 2026-12-02: the maintainer answered a role's question partly with a deferral ("I'll review drafts 2 and 3 and
tell you"). The role recorded a new open ask for it and, not wanting to pester, did not raise it; it went into a CI wait.
The role read Needs you with no question on screen, and asks-unraised would have woken it to re-ask what the maintainer
had said they would come back to. A deferred ask is held with no time: out of Needs you, never raised by asks-unraised
or asks-on-return, listed as held (deferred by the maintainer) with its text, and closed by the maintainer's answer, or
opened again when they ask for it. And a role in Needs you for its asks always shows their text.

Synthetic throughout: a scratch ledger, fake sessions, no harness CLI, no network."""

import selftest_env  # noqa: F401
import argparse
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
os.environ["SHOAL_FAKE_REF_STATE"] = "{}"  # asks never read a PR's state from GitHub here
import ask_answers as AA  # noqa: E402
import blockers  # noqa: E402
import health  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import ui_app  # noqa: E402
import ui_status  # noqa: E402
import worker  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

DRAFTS = ("You said you would review drafts 3 and 2 and tell me. When reviewed: post draft 3 as is / with your edits / "
          "not at all\nDraft 2: the same three choices.")
MERGE = "Merge PR #12 (lane-a: fix the cache key) at head 1a2b3c4d?"


def iso(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class Pure(unittest.TestCase):
    def test_parse_hold_until(self):
        self.assertEqual(worker.parse_hold_until("maintainer"), ("maintainer", ""))
        self.assertEqual(worker.parse_hold_until(" Maintainer "), ("maintainer", ""))
        self.assertEqual(worker.parse_hold_until("")[0], "")
        self.assertIn("passed", worker.parse_hold_until("2020-01-01T00:00Z")[1])

    def test_labels_and_first_line(self):
        self.assertTrue(AA.held_by_maintainer({"until": "maintainer"}))
        self.assertFalse(AA.held_by_maintainer({"until": "2099-01-01T00:00:00Z"}))
        self.assertEqual(AA.held_label({"until": "maintainer"}), "held (deferred by the maintainer)")
        self.assertEqual(AA.held_label({"until": "2099-01-01T00:00:00Z"}), "held until 2099-01-01T00:00:00Z")
        self.assertEqual(AA.first_line("\n  a   b \nc"), "a b")
        self.assertEqual(AA.first_line("x" * 50, 10), "x" * 9 + "…")

    def test_next_lines_name_a_held_ask(self):
        held = [{"ask": DRAFTS, "until": "maintainer"}]
        msg = f're ask 2 [{AA.ask_id(DRAFTS)}] "{AA.ask_lead(DRAFTS)}": post draft 3 as is.'
        lines = AA.next_lines(msg, [MERGE], "s", "r", held)
        self.assertEqual(len(lines), 1)
        self.assertIn("your HELD ask h1", lines[0])
        self.assertIn(f"--answered {AA.ask_id(DRAFTS)}", lines[0])
        self.assertIn("NOT one of your open asks", AA.next_lines(msg, [MERGE], "s", "r")[0], "no held asks: as before")

    def test_blocker_on_a_deferred_ask_stays_live(self):
        st, why = blockers.check(None, None, "r", {"asks": [], "asks_held": [{"ask": "x", "until": "maintainer"}]},
                                 "acme/app#1", "ask", {})
        self.assertEqual((st, why), ("live", "ask held: deferred by the maintainer"))


class Fixture(unittest.TestCase):
    """A scratch shoal with one Claude role `r` that holds two open asks, waiting on its remote CI."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"held-asks-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        env = patch.dict(os.environ, {"SHOAL_FAKE_SESSIONS": json.dumps({"claude": [], "opencode": {}})})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        for cmd in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", self.root, *cmd], check=True)
        self.role = Role(slug="r", ecosystem="claude", title="r", doc="/x/r.md", fill="assigned", session="cafe0000-0000")
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role],
                              ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.spec_path = os.path.join(self.root, "spec.json")
        self.spec.save(self.spec_path)
        self.led = Ledger(self.sid, root=self.root, sync=False)
        self.led.append("r", "queue", _commit=False, version=1, active="", next=[], status="wait",
                        asks=[MERGE, DRAFTS], session=self.role.session)

    def queue(self, *args):
        ap = argparse.ArgumentParser()
        worker.add_parsers(ap.add_subparsers(dest="cmd"))
        a = ap.parse_args(["queue", "--shoal", self.sid, "--spec", self.spec_path, "--slug", "r", "--no-sync", *args])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = a.func(a)
        return rc, out.getvalue()

    def view(self):
        return View(Ledger(self.sid, root=self.root, sync=False), self.spec)

    def q(self):
        return self.view().current_queue("r")

    def next(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            worker.cmd_next(argparse.Namespace(sid=self.sid, slug="r", peek=True, spec=self.spec_path, no_sync=True))
        return out.getvalue()


class Queue(Fixture):
    def test_defer_answer_and_reopen(self):
        rc, out = self.queue("--hold-ask", "2", "--hold-until", "maintainer")
        self.assertEqual(rc, 0, out)
        q = self.q()
        self.assertEqual(q["asks"], [MERGE])
        self.assertEqual([(h["ask"], h["until"]) for h in q["asks_held"]], [(DRAFTS, "maintainer")])
        self.assertTrue(q["asks_held"][0]["at"])
        # never open by itself, however long ago it was held
        view = self.view()
        view.queues["r"] = dict(view.queues["r"], asks_held=[dict(q["asks_held"][0], at="2020-01-01T00:00:00Z")])
        self.assertEqual(view.current_queue("r")["asks"], [MERGE])
        # a later write carries it forward; `next` lists it with its id and label
        self.assertEqual(self.queue()[0], 0)
        text = self.next()
        self.assertIn(f"[h1 {AA.ask_id(DRAFTS)}] {DRAFTS} (held (deferred by the maintainer))", text)
        self.assertIn("--hold-until maintainer", text, "the return protocol names the no-time hold")
        # the maintainer comes back to it: reopened by h<k>, it is open again (to raise), and no longer held
        rc, out = self.queue("--reopen-ask", "h1")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.q()["asks"], self.q().get("asks_held")), ([MERGE, DRAFTS], None))
        # held again, then answered by its id: gone from both lists, recorded as answered
        self.assertEqual(self.queue("--hold-ask", AA.ask_id(DRAFTS), "--hold-until", "maintainer")[0], 0)
        rc, out = self.queue("--answered", AA.ask_id(DRAFTS))
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.q()["asks"], self.q().get("asks_held")), ([MERGE], None))
        self.assertEqual(self.q()["dropped"], [{"ask": DRAFTS, "reason": "answered", "answered": True}])

    def test_a_time_after_all_and_refusals(self):
        self.assertEqual(self.queue("--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        later = iso(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2))
        self.assertEqual(self.queue("--hold-ask", "h1", "--hold-until", later)[0], 0)
        self.assertEqual([h["until"] for h in self.q()["asks_held"]], [later], "re-held to the time they gave")
        rc, out = self.queue("--reopen-ask", "1")
        self.assertEqual(rc, 1, out)
        self.assertIn("not a held ask's h<k>", out, "--reopen-ask takes held asks only")
        rc, out = self.queue("--reopen-ask", "h1", "--answered", "h1")
        self.assertEqual(rc, 1, out)
        rc, out = self.queue("--hold-ask", "1", "--hold-until", "soon")
        self.assertEqual(rc, 1, out)
        self.assertIn("<ISO UTC time | maintainer>", out)

    def test_record_and_defer_in_one_write(self):
        new = "Draft 4: post it once you have read it?"
        rc, out = self.queue("--ask", new, "--hold-ask", new, "--hold-until", "maintainer")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.q()["asks"], [MERGE, DRAFTS], "never open, not even for one write")
        self.assertEqual([h["ask"] for h in self.q()["asks_held"]], [new])
        # asked again: open, no longer held
        self.assertEqual(self.queue("--ask", new)[0], 0)
        self.assertEqual((self.q()["asks"], self.q().get("asks_held")), ([MERGE, DRAFTS, new], None))

    def test_drop_a_held_ask(self):
        self.assertEqual(self.queue("--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        self.assertEqual(self.queue("--drop-ask", "h1", "--drop-reason", "drafts posted by the maintainer")[0], 0)
        self.assertIsNone(self.q().get("asks_held"))
        self.assertIn("DROPPED ASKS", self.next())

    def test_next_maps_an_answer_to_the_held_ask(self):
        self.assertEqual(self.queue("--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        self.led.append("user", "msg", _commit=False, to="r", kind="info", wake=True,
                        text=f're ask 2 [{AA.ask_id(DRAFTS)}] "{AA.ask_lead(DRAFTS)}": post draft 3 with my edits.')
        self.assertIn("your HELD ask h1", self.next())


class Health(Fixture):
    def test_never_raised_again(self):
        self.assertEqual(self.queue("--hold-ask", "1", "--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        view = self.view()
        q = view.current_queue("r")
        self.assertEqual(q.get("asks"), None)
        old = iso(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3))
        view.last_by["r"] = old
        self.assertIsNone(health.unraised_condition(view, "r", q, "waiting", True), "asks-unraised")
        view.modes["user-offline"] = {"state": "off", "by": "user", "ts": old}
        with patch.object(health, "age_min", lambda ts: 30.0):
            self.assertIsNone(health.return_condition(view, "r", q), "asks-on-return")
        # the same asks open: both conditions fire (the control)
        q_open = dict(q, asks=[MERGE])
        self.assertIsNotNone(health.unraised_condition(view, "r", q_open, "waiting", True))

    def test_return_reminder_after_a_day(self):
        self.assertEqual(self.queue("--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        view = self.view()
        self.assertEqual(worker.deferred_reminders(self.spec, view), [], "deferred just now: no reminder")
        later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=worker.HOLD_REMIND_H + 1)
        lines = worker.deferred_reminders(self.spec, view, later)
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("DEFERRED by you since", lines[0])
        self.assertIn("You said you would review drafts 3 and 2", lines[0])
        self.assertNotIn("Draft 2:", lines[0], "first line only")


class SleptBusy(Fixture):
    """A harness that still says busy long after the role's sleep write is no running turn (2026-12-12: an OpenCode role
    sat 14.5 h in a user-auth wait with an open ask under `status:busy`, so it never reached Needs you)."""

    def row(self, after_s):
        self.led.append("r", "state", _commit=False, state="waiting", sub="user-auth", target="gh-issue:acme/app#9",
                        holder="the maintainer")
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=after_s)
        with patch.object(ui_status, "session_state", return_value="working"):
            return ui_status.role_row(self.spec, self.view(), self.role, [], now)

    def test_just_slept_still_reads_its_running_turn(self):
        r = self.row(60)
        self.assertFalse(r["session_stale"])
        self.assertEqual(r["agent"]["group"], "working")
        self.assertFalse(r["needs_you"])

    def test_long_slept_under_busy_needs_you(self):
        r = self.row(ui_status.SLEPT_BUSY_GRACE_S + 60)
        self.assertTrue(r["session_stale"])
        self.assertEqual((r["agent"]["group"], r["agent"]["state"]), ("needs-you", "asked"), r["agent"])
        self.assertTrue(r["needs_you"])
        import ui_herdr
        self.assertEqual(ui_herdr.role_mode(r), "", "no turn mode for a stale busy")

    def test_woken_or_restarted_since_is_a_running_turn(self):
        import context
        import ledger_watch
        late = ui_status.SLEPT_BUSY_GRACE_S + 60
        ahead, before = (iso(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=s)) for s in (30, -30))
        os.makedirs(state_dir(self.sid), exist_ok=True)
        sidecar = ledger_watch.sidecar_path(self.sid, "r")
        for wake, restart, outcome, stale in ((ahead, "", "", False), ("", ahead, "ok", False), ("", ahead, "failed", True),
                                              (before, before, "ok", True)):
            with self.subTest(wake=wake, restart=restart, outcome=outcome):
                ledger_watch.save_sidecar(sidecar, {"last_wake": wake})
                context._save_handover(self.sid, "r", {"restart": restart, "outcome": outcome})
                r = self.row(late)
                self.assertEqual(r["session_stale"], stale)
                self.assertEqual(r["agent"]["group"], "needs-you" if stale else "working", r["agent"])

    def test_rule(self):
        t = "2026-12-12T04:34:27Z"
        at = datetime.datetime(2026, 12, 12, 17, 1, tzinfo=datetime.timezone.utc)
        self.assertTrue(ui_status.sess_slept("working", "waiting", t, at))
        self.assertFalse(ui_status.sess_slept("working", "active", t, at), "an active role is mid-turn")
        self.assertFalse(ui_status.sess_slept("idle", "waiting", t, at), "only a busy harness is in question")
        self.assertFalse(ui_status.sess_slept("working", "waiting", "", at))


def opencode_store(path, layout="v2", status="running", tool="question", question=MERGE):
    """A synthetic OpenCode message store at `path`: one session `ses_x` whose newest assistant message calls `tool`,
    its call in state `status`, in the 2.x layout (session_message/session_part) or the 1.x one (message/part)."""
    import sqlite3
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    call = {"type": "tool", "state": {"status": status, "input": {"questions": [{"question": question}]}}}
    if layout == "v2":
        con.executescript("CREATE TABLE session_v2 (id TEXT); CREATE TABLE session_message (id TEXT, session_id TEXT, "
                          "type TEXT, seq INTEGER, time_created INTEGER, data TEXT); CREATE TABLE session_part "
                          "(message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, call_id TEXT, "
                          "time_created INTEGER, data TEXT);")
        msgs = [("m1", "user", 1), ("m2", "assistant", 2), ("m3", "assistant", 3)]
        con.executemany("INSERT INTO session_message VALUES (?, 'ses_x', ?, ?, 0, '{}')", msgs)
        done = dict(call, name="question", state=dict(call["state"], status="completed"))
        con.execute("INSERT INTO session_part VALUES ('m2', 'ses_x', 0, 'tool', 'c1', 0, ?)", (json.dumps(done),))
        con.execute("INSERT INTO session_part VALUES ('m3', 'ses_x', 0, 'tool', 'c2', 0, ?)",
                    (json.dumps(dict(call, name=tool)),))
    else:
        con.executescript("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT); "
                          "CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);")
        con.executemany("INSERT INTO message VALUES (?, 'ses_x', ?, ?)",
                        [("m1", 1, json.dumps({"role": "user"})), ("m2", 2, json.dumps({"role": "assistant"}))])
        con.execute("INSERT INTO part VALUES ('p1', 'm2', 'ses_x', 2, ?)", (json.dumps(dict(call, tool=tool)),))
    con.commit()
    con.close()


class OpenCodeQuestion(Fixture):
    """An OpenCode role that records an ask, then puts it to the maintainer through OpenCode's question tool. The tool
    holds the turn open, so the server says busy while the question waits (measured 2026-12-13: a role read working,
    `asks you`, for the 6.5 min until the maintainer answered in its client, never Needs you; only a Claude session's
    open question was read). Beside it the role held an ask deferred by the maintainer, which must not matter."""

    def setUp(self):
        super().setUp()
        self.role = Role(slug="r", ecosystem="opencode", title="r", doc="/x/r.md", fill="assigned", session="ses_x")
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role],
                              ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.spec.save(self.spec_path)
        self.led.append("r", "queue", _commit=False, version=2, active="acme/app#5:fix", next=[], status="waiting",
                        asks=[MERGE], asks_held=[{"ask": DRAFTS, "until": "maintainer", "at": "2026-01-01T00:00:00Z"}],
                        session=self.role.session)
        self.led.append("r", "state", _commit=False, state="waiting", sub="user-auth", holder="the maintainer")
        self.db = os.path.join(self.root, "opencode.db")

    def row(self, sess="working", after_s=60, **store):
        opencode_store(self.db, **store)
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=after_s)
        with patch.dict(os.environ, {"OPENCODE_DB": self.db}), patch.object(ui_status, "session_state", return_value=sess):
            return ui_status.role_row(self.spec, self.view(), self.role, [], now)

    def test_open_question_needs_you_at_once(self):
        r = self.row()
        self.assertIn("blocked-on-question", r["can_progress"]["reasons"])
        self.assertFalse(r["session_stale"], "within the busy grace: the question, not the grace, surfaces it")
        self.assertEqual((r["agent"]["group"], r["agent"]["state"]), ("needs-you", "asked"), r["agent"])
        self.assertTrue(r["needs_you"])
        self.assertEqual(r["asks"], [MERGE])
        self.assertEqual(len(r["asks_held"]), 1, "the deferred ask stays listed as held")
        import ui_herdr
        self.assertEqual(ui_herdr.herdr_state(r), "blocked")
        self.assertEqual(ui_app.card_report(r, "t")["kind"], "question")

    def test_a_question_with_no_ledger_ask(self):
        self.led.append("r", "queue", _commit=False, version=3, active="acme/app#5:fix", next=[], status="waiting",
                        session=self.role.session)
        r = self.row()
        self.assertEqual((r["agent"]["group"], r["agent"]["state"]), ("needs-you", "question"), r["agent"])

    def test_answered_question_reads_its_running_turn(self):
        r = self.row(status="completed")
        self.assertNotIn("blocked-on-question", r["can_progress"]["reasons"])
        self.assertEqual(r["agent"]["group"], "working")

    def test_another_tool_or_a_quiet_session_is_no_question(self):
        self.assertEqual(self.row(tool="shell")["agent"]["group"], "working")
        self.assertNotIn("blocked-on-question", self.row(sess="idle")["can_progress"]["reasons"],
                         "a call left open by a session with no turn running is nobody's question")

    def test_store_layouts(self):
        import opencode_store as store
        for layout in ("v2", "v1"):
            path = os.path.join(self.root, f"{layout}.db")
            opencode_store(path, layout=layout)
            self.assertEqual(store.open_question("ses_x", path), MERGE, layout)
            self.assertIsNone(store.open_question("ses_other", path), layout)
        self.assertIsNone(store.open_question("ses_x", os.path.join(self.root, "missing.db")))

    def test_open_ask_beside_a_held_ask_needs_you(self):
        # checked 2026-12-13: an open ask wins over a held one, whatever the session reads
        r = self.row(sess="idle")
        self.assertEqual((r["agent"]["group"], r["agent"]["state"]), ("needs-you", "asked"), r["agent"])
        self.assertTrue(r["needs_you"])


class ReadModel(Fixture):
    def state(self, q, nb=None, sub="remote-ci", reasons=()):
        q = dict(q, next_blocked=nb or {}, next=list((nb or {}).keys()))
        status = "waiting" if sub else "idle"
        return ui_status.agent_state(self.role, status, sub, {"state": status, "sub": sub}, q, list(reasons),
                                     "idle", False)

    def test_needs_you_names_every_ask(self):
        g = self.state(self.q())
        self.assertEqual((g["group"], g["state"]), ("needs-you", "asked"))
        self.assertIn("2 asks: [1] Merge PR #12", g["detail"])
        self.assertIn("[2] You said you would review", g["detail"])
        self.assertNotIn("Draft 2:", g["detail"], "each ask by its first line")
        one = self.state(dict(self.q(), asks=[DRAFTS]))
        self.assertTrue(one["detail"].startswith("also waiting remote-ci; You said you would review"), one)

    def test_a_held_ask_is_held_not_needs_you(self):
        self.assertEqual(self.queue("--hold-ask", "1", "--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        q = self.q()
        g = self.state(q)
        self.assertNotEqual(g["group"], "needs-you", g)
        # a next item blocked on the deferred ask: held, with the ask's text, not needs-you
        g = self.state(q, {"acme/app#5": "ask:drafts"}, sub="", reasons=())
        self.assertEqual((g["group"], g["state"]), ("held", "ask held"), g)
        self.assertIn("held (deferred by the maintainer): Merge PR #12", g["detail"])

    def test_role_view_status_table_and_card(self):
        self.assertEqual(self.queue("--hold-ask", "2", "--hold-until", "maintainer")[0], 0)
        view = self.view()
        role_text = ledger_mod.render_role(view, "r")
        self.assertIn(f"ask [1 {AA.ask_id(MERGE)}]: {MERGE}", role_text)
        self.assertIn(f"held (deferred by the maintainer) [h1 {AA.ask_id(DRAFTS)}]: You said you would", role_text)
        self.assertIn("Draft 2: the same three choices.", role_text, "the role view has the full text")
        table = ledger_mod.render_all(view, self.spec)
        self.assertIn("  r ask [1", table)
        self.assertIn("  r held (deferred by the maintainer) [h1", table)
        self.assertNotIn("Draft 2:", table, "the table shows first lines")
        held = [{"ask": DRAFTS, "until": "maintainer", "id": AA.ask_id(DRAFTS), "label": AA.held_label({"until": "maintainer"})}]
        row = {"slug": "r", "status": "wait", "sub": "remote-ci", "needs_you": False, "asks": [], "asks_held": held,
               "can_progress": {"ok": True, "reasons": []}, "wait": {"sub": "remote-ci", "target": "gh-run:o/r:1"},
               "active": None, "session": "idle", "watcher": "alive", "fill": "assigned", "harness": "claude",
               "agent": {"group": "waiting", "state": "remote-ci"}}
        rep = ui_app.card_report(row, "t")
        self.assertIn("held (deferred by the maintainer): You said you would review", rep["msg"])
        self.assertNotEqual(rep["state"], "blocked")


if __name__ == "__main__":
    unittest.main()
