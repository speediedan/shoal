#!/usr/bin/env python3
"""A request that asks for an ack reaches a role in the middle of a turn: the watcher's file, the session's hook that shows it,
and the launch options that carry the hook. Synthetic throughout: a scratch ledger and state root, no harness CLI, no network."""

import selftest_env  # noqa: F401
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path.insert(0, str(PACKAGE))
SCRATCH = tempfile.TemporaryDirectory()
os.environ["SHOAL_STATE_ROOT"] = os.path.join(SCRATCH.name, "state")
os.environ.setdefault("SHOAL_CONFIG", os.path.join(SCRATCH.name, "host.toml"))
import request_nudge as rn  # noqa: E402
import roles  # noqa: E402

SID = "nudge-selftest"


def ts(minutes_ago=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60 * minutes_ago))


class FakeView:
    """The two readings of `ledger.View` the nudge uses, over a plain list."""

    def __init__(self, msgs):
        self.msgs = msgs

    def msgs_to(self, slug, since_ts=""):
        return [m for m in self.msgs if m["to"] in (slug, "*") and m["ts"] > since_ts and m["by"] != slug]

    def acknowledged(self, req):
        return any(m.get("re") == req["id"] and m["by"] == req["to"] for m in self.msgs)


def msg(i, by="peer", to="alpha", kind="request", ack=True, text="stop the job", ago=1.0, **kw):
    return dict({"id": i, "by": by, "to": to, "kind": kind, "ack": ack, "text": text, "ts": ts(ago)}, **kw)


class Nudge(unittest.TestCase):
    def setUp(self):
        self.dir = roles.state_dir(SID)
        os.makedirs(self.dir, exist_ok=True)
        for f in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, f))
        self.path = rn.path(SID, "alpha")

    def read_mail(self, at):
        Path(self.dir, "mail-read-alpha").write_text(at + "\n")

    def run_hook(self, event=None):
        cmd = rn.hook(SID, "alpha")["PostToolUse"][0]["hooks"][0]["command"]
        r = subprocess.run(["sh", "-c", cmd], input=json.dumps(event or {"tool_name": "Bash"}), capture_output=True, text=True,
                           timeout=20, env=dict(os.environ))
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""

    def test_only_an_unread_unanswered_request_with_an_ack_is_written(self):
        msgs = [msg("aaaaaaaaaa"), msg("bbbbbbbbbb", kind="info"), msg("cccccccccc", ack=None), msg("dddddddddd", to="beta"),
                msg("eeeeeeeeee", to="*"), msg("ffffffffff", by="user"), msg("0000000001", ago=30),
                msg("0000000002"), msg("0000000003", by="alpha", to="peer", kind="ack", ack=None, re="0000000002")]
        self.read_mail(ts(10))
        self.assertEqual(rn.write(FakeView(msgs), SID, "alpha"), 2)
        self.assertEqual([r.split("\t")[0] for r in Path(self.path).read_text().splitlines()], ["aaaaaaaaaa", "ffffffffff"])

    def test_shown_once_then_again_after_a_while_and_gone_when_read(self):
        view = FakeView([msg("aaaaaaaaaa", text="DO NOT ARM\nthe file\tserver is down " + "x" * 400)])
        rn.write(view, SID, "alpha")
        got = self.run_hook()
        self.assertIn("[aaaaaaaaaa]", got)
        self.assertIn("from peer: DO NOT ARM the file server is down", got)
        self.assertLess(len(got), 600)
        self.assertEqual(self.run_hook(), "", "shown twice")
        rn.write(view, SID, "alpha")
        self.assertEqual(self.run_hook(), "", "the watcher's next tick shows it again")
        self.assertIn("aaaaaaaaaa", rn.note(SID, "alpha", now=time.time() + rn.REPEAT_S + 1))
        self.read_mail(ts())  # read since the watcher's tick: the file still names it, the hook does not
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(rn.note(SID, "alpha", now=time.time() + 3 * rn.REPEAT_S), "")
        rn.write(view, SID, "alpha")
        self.assertEqual(os.listdir(self.dir), ["mail-read-alpha"], "nothing waits: no file is left")

    def test_a_second_request_is_shown_while_the_first_is_not_repeated(self):
        rn.write(FakeView([msg("aaaaaaaaaa")]), SID, "alpha")
        self.run_hook()
        rn.write(FakeView([msg("aaaaaaaaaa"), msg("bbbbbbbbbb")]), SID, "alpha")
        got = self.run_hook()
        self.assertIn("bbbbbbbbbb", got)
        self.assertNotIn("aaaaaaaaaa", got)

    def test_a_subagents_call_shows_nothing_and_uses_nothing_up(self):
        rn.write(FakeView([msg("aaaaaaaaaa")]), SID, "alpha")
        self.assertEqual(self.run_hook({"agent_id": "a1", "tool_name": "Bash"}), "")
        self.assertIn("aaaaaaaaaa", self.run_hook())

    def test_the_hook_never_fails_a_tool_call(self):
        self.assertEqual(self.run_hook(), "", "no file")
        Path(self.path).write_text("not a row\n")
        self.assertEqual(self.run_hook(), "")
        rn.write(FakeView([msg("aaaaaaaaaa")]), SID, "alpha")
        Path(self.path + ".shown").write_text("[broken")
        self.assertIn("aaaaaaaaaa", self.run_hook())

    def test_a_failed_job_is_shown_once_beside_a_request_and_reading_mail_does_not_hide_it(self):
        failed = [("shoal-u-alpha-fit@2026-12-25T11:54:51Z", ts(3), "job:fit (exit 1, ended 11:55Z; log /x.log)")]
        self.read_mail(ts())
        self.assertEqual(rn.write(FakeView([]), SID, "alpha", failed), 1)
        got = self.run_hook()
        self.assertIn("your own job failed: job:fit (exit 1, ended 11:55Z; log /x.log)", got)
        self.assertNotIn("unread request", got)
        rn.write(FakeView([]), SID, "alpha", failed)
        self.assertEqual(rn.note(SID, "alpha", now=time.time() + 3 * rn.REPEAT_S), "", "a failure is shown once")
        again = [("shoal-u-alpha-fit@2026-12-25T12:11:10Z", ts(), "job:fit (exit 2, ended 12:12Z; log /x.log)")]
        rn.write(FakeView([msg("aaaaaaaaaa", ago=-1)]), SID, "alpha", again)
        got = self.run_hook()
        self.assertIn("[aaaaaaaaaa]", got)
        self.assertIn("exit 2", got, "a second run that fails is news")
        rn.write(FakeView([]), SID, "alpha", [])
        self.assertEqual(os.listdir(self.dir), ["mail-read-alpha"])

    def test_a_stopped_job_is_shown_once_and_not_when_read_or_delivered(self):
        text = "GUARD-STOP shoal-u-alpha-fit on hosta: stopped by the memory guard " + "x" * 600
        stop = msg("aaaaaaaaaa", by="shoal", kind="health", ack=None, wake=True, text=text)
        others = [msg("bbbbbbbbbb", by="shoal", kind="health", ack=None, text="UNIT-CAP shoal-u-alpha-fit: raised"),
                  msg("cccccccccc", by="peer", kind="info", ack=None, text="GUARD-STOP told by a peer"),
                  msg("dddddddddd", by="shoal", to="beta", kind="health", ack=None, text="HOST-OOM shoal-u-beta-fit")]
        self.assertEqual(rn.write(FakeView([stop, *others]), SID, "alpha"), 1)
        got = self.run_hook()
        self.assertIn("a job of yours was STOPPED while this turn runs: GUARD-STOP shoal-u-alpha-fit on hosta", got)
        self.assertNotIn("unread request", got)
        self.assertLess(len(got), 700)
        rn.write(FakeView([stop]), SID, "alpha")
        self.assertEqual(rn.note(SID, "alpha", now=time.time() + 3 * rn.REPEAT_S), "", "a stop is shown once")
        self.assertEqual(rn.write(FakeView([stop]), SID, "alpha", (), {"aaaaaaaaaa"}), 0, "its wake was delivered")
        killed = msg("eeeeeeeeee", by="shoal", kind="health", ack=None, wake=True, text="HOST-OOM shoal-u-alpha-b on hosta: x")
        rn.write(FakeView([stop, killed]), SID, "alpha")
        self.assertIn("HOST-OOM shoal-u-alpha-b", self.run_hook())
        self.read_mail(ts())
        self.assertEqual(rn.write(FakeView([stop, killed]), SID, "alpha"), 0, "read")

    def test_launch_options(self):
        hooks = rn.hook(SID, "alpha")
        self.assertEqual(rn.add_to_flags(["--no-chrome"], None), ["--no-chrome"])
        self.assertEqual(json.loads(rn.add_to_flags([], hooks)[1]), {"hooks": hooks})
        got = rn.add_to_flags(["--settings", '{"allowedMcpServers": []}', "--no-chrome"], hooks)
        self.assertEqual((got[0], got[2], json.loads(got[1])), ("--settings", "--no-chrome", {"allowedMcpServers": [], "hooks": hooks}))


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], "-q"])
