#!/usr/bin/env python3
"""A request answered in a plain message, with no `--re`, pages nobody; a page deferred while the maintainer was offline
is sent at their return only if its condition still holds; and `msg` names the open requests a message leaves unlinked.

Measured 2026-12-16: five pages sent at a return named requests that had all been acknowledged, the last one nine hours
before, and the next two pages named requests whose recipient had answered without the link.

Synthetic throughout: a scratch ledger, fake sessions, no harness CLI, no network."""

import selftest_env  # noqa: F401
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
SCRATCH = tempfile.TemporaryDirectory()  # run on its own, nothing of the host's: not its config, its telemetry or its roster
for k, v in (("SHOAL_CONFIG", "host.toml"), ("SHOAL_DATA_ROOT", "data")):
    os.environ.setdefault(k, os.path.join(SCRATCH.name, v))
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import accounts  # noqa: E402
import health  # noqa: E402
import ledger_cli  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402


def ago(m):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Fixture(unittest.TestCase):
    """Two live roles: `asker` sends requests to `lead`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"unlinked-reply-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        for c in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"]):
            subprocess.run(["git", "-C", self.root, *c], check=True, capture_output=True)
        roles = [Role(slug=s, ecosystem="claude", title=s, doc=f"/x/{s}.md", fill="self", session=f"{n}0ffee11-2222-4333-8444-5")
                 for n, s in enumerate(("lead", "asker"))]
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=roles,
                              ledger={"repo": "example.invalid/x.git", "dir": self.root},
                              features={"health": {"context_snapshot": False}})
        self.spec_path = os.path.join(self.root, "shoal.json")
        self.spec.save(self.spec_path)
        self.led = Ledger(self.sid, root=self.root, sync=False)

    def msg(self, by, to, age, **kw):
        kw.setdefault("text", "x")
        return self.led.append(by, "msg", _commit=False, to=to, ts=ago(age), **kw)

    def request(self, age=70, by="asker", **kw):
        return self.msg(by, "lead", age, kind="request", ack=True, **kw)

    def view(self):
        return View(Ledger(self.sid, root=self.root, sync=False), self.spec)


class Answered(Fixture):
    def test_only_a_later_unlinked_message_back_counts(self):
        r = self.request()
        self.assertFalse(self.view().answered_unlinked(r))
        self.msg("lead", "asker", 90)  # before the request
        self.msg("lead", "user", 20)   # to someone else
        self.msg("asker", "lead", 20)  # the asker's own
        self.msg("lead", "asker", 20, re="0123456789", kind="ack")  # the answer to another request
        self.assertFalse(self.view().answered_unlinked(r))
        self.msg("lead", "asker", 10)
        v = self.view()
        self.assertTrue(v.answered_unlinked(r))
        self.assertIn(r["id"], [m["id"] for m in v.unacked_to("lead")], "still open: it is no acknowledgment")

    def test_the_maintainers_side_and_a_blocked_wait_want_the_link(self):
        for by in ("user", "ext:seat", "shoal"):
            r = {"id": "r1", "ts": ago(70), "by": by, "to": "lead"}
            v = self.view()
            v.msgs.append({"id": "m", "ts": ago(5), "by": "lead", "to": by})
            self.assertFalse(v.answered_unlinked(r), by)
        r = self.request(blocked="app#1")
        self.msg("lead", "asker", 10)
        self.assertFalse(self.view().answered_unlinked(r))


class HealthFixture(Fixture):
    """Health runs over that ledger, with everything but the `unacked-work` ladder stubbed out."""

    def setUp(self):
        super().setUp()
        self.wakes = []
        real = health.evaluate
        for p in (patch.object(health, "evaluate", lambda s, v, b: [c for c in real(s, v, b) if c["condition"] == "unacked-work"]),
                  patch.object(health, "request_wake", lambda s, slug, *a, **k: self.wakes.append(slug) or "wake-file"),
                  patch.object(health, "claude_busy", lambda: {}), patch.object(accounts, "refresh_readings", lambda: None),
                  patch.object(health, "stale_worker_upkeep", lambda *a, **k: None),
                  patch.object(health, "balance_observe", lambda *a, **k: None),
                  patch.object(health, "harness_checks", lambda *a: []), patch.object(health, "host_beats", lambda *a: []),
                  patch.object(health, "claude_daemon_checks", lambda *a: []), patch.object(health, "deliver_page", lambda *a: "")):
            p.start()
            self.addCleanup(p.stop)

    def run_health(self, n=1):
        """n runs, each with no wake gap left from the one before; returns what they printed."""
        out = io.StringIO()
        p = os.path.join(state_dir(self.sid), "health.json")
        for _ in range(n):
            if os.path.exists(p):
                st = json.load(open(p))
                st["last_wake"] = {}
                json.dump(st, open(p, "w"))
            with contextlib.redirect_stdout(out):
                health.run(self.spec, "a", spec_path=self.spec_path)
        return out.getvalue()

    def pages(self):
        return [m["text"] for m in self.view().msgs if m.get("to") == "user" and m.get("kind") == "health"]

    def offline(self, state):
        self.led.append("user", "system", _commit=False, mode="user-offline", state=state)


class Health(HealthFixture):
    def test_an_unanswered_request_pages_and_an_unlinked_answer_only_wakes(self):
        r = self.request()
        self.run_health(4)
        self.assertEqual(len(self.pages()), 1, self.pages())
        self.assertIn(f"operational request {r['id']} from asker", self.pages()[0])
        r2 = self.request()
        self.msg("lead", "asker", 5)
        self.wakes.clear()
        self.run_health(5)
        self.assertEqual(len(self.pages()), 1, "answered without its link: nobody is paged")
        self.assertEqual(self.wakes, ["lead"] * 2, "its recipient is still woken to link it")
        self.assertIn(r2["id"], [m["id"] for m in self.view().unacked_to("lead")])

    def test_the_return_sends_only_what_still_holds(self):
        self.offline("on")
        gone, still = self.request(), self.request(age=69)
        self.run_health(5)
        self.assertEqual(self.pages(), [], "deferred while offline")
        self.msg("lead", "asker", 1, re=gone["id"], kind="ack")
        self.offline("off")
        self.run_health()
        self.assertEqual(len(self.pages()), 1, self.pages())
        self.assertTrue(self.pages()[0].startswith("1 pages deferred while offline (1 more settled meanwhile): "), self.pages())
        self.assertIn(still["id"], self.pages()[0])
        self.assertNotIn(gone["id"], self.pages()[0])
        self.assertNotIn("deferred pages", self.run_health(), "once")

    def test_a_return_with_everything_settled_sends_nothing(self):
        self.offline("on")
        r = self.request()
        self.run_health(4)
        self.msg("lead", "asker", 1, re=r["id"], kind="ack")
        self.offline("off")
        self.assertIn("none sent: 1 deferred, all settled meanwhile", self.run_health())
        self.assertEqual(self.pages(), [])

    def test_a_deferred_page_of_no_ladder_is_always_sent(self):
        os.makedirs(state_dir(self.sid), exist_ok=True)
        with open(os.path.join(state_dir(self.sid), "health.json"), "w") as fh:
            json.dump({"deferred_pages": [{"ts": ago(30), "text": "a sign-in ends tomorrow"}]}, fh)
        self.run_health()
        self.assertEqual(self.pages(), ["1 pages deferred while offline: a sign-in ends tomorrow"])


class Note(Fixture):
    def test_the_writer_is_told_which_requests_stay_open(self):
        ids = [self.request(age=70 - i)["id"] for i in range(6)]
        lead, asker = self.spec.roles

        def note(by="lead", target=asker, **kw):
            return ledger_cli._unlinked_note(self.spec, self.led, target, by, kw)
        n = note(text="go")
        self.assertIn("asker still has 6 request(s) open with you", n)
        self.assertIn("and 1 older", n)
        self.assertNotIn(ids[0], n)
        self.assertIn(ids[-1], n)
        self.assertIn("this message links to none.", n)
        n = note(text="go", re=ids[-1])
        self.assertIn("asker still has 5 request(s) open with you", n)
        self.assertIn("this message links to another one.", n)
        self.assertNotIn(ids[-1], n, "the one it answers")
        self.assertEqual(note(by="user"), "")
        self.assertEqual(note(by="asker", target=lead), "", "the other way round nothing is open")
        self.assertEqual(note(target=None), "")


if __name__ == "__main__":
    unittest.main()
