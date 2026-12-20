#!/usr/bin/env python3
"""A capped handover deferral (`queue --defer-handover job:<name>|time:<ISO UTC> --defer-reason <why>`).

Asked for on 2026-12-03 by a research role whose context handover at its fixed limit could land inside a
decide-and-submit window. A role may defer the handover once at a time, with a reason and an end; it ends at the
earliest of that end resolving, `context_defer_h` hours (6) or the context reaching `context_defer_k` (750k). While it
holds, the automatic handover does not fire and the advisory says so; after it ends, the handover follows at the first
quiet boundary, as without one. It is recorded in the role's handover state and as `handover` telemetry events.

Synthetic throughout: a scratch ledger, a fake session and context size, a stub `job:` provider, no harness CLI, no
systemd, no network."""

import selftest_env  # noqa: F401
import argparse
import contextlib
import datetime
import glob
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
_SCRATCH = tempfile.mkdtemp(prefix="shoal-defer-test-")
os.environ["SHOAL_DATA_ROOT"] = os.path.join(_SCRATCH, "data")  # telemetry lands here, never in a real data root
if not os.environ.get("SHOAL_CONFIG"):
    open(os.path.join(_SCRATCH, "host.toml"), "w").close()
    os.environ["SHOAL_CONFIG"] = os.path.join(_SCRATCH, "host.toml")
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
os.environ["SHOAL_FAKE_REF_STATE"] = "{}"
import context  # noqa: E402
import health  # noqa: E402
import ledger_cli  # noqa: E402
import providers  # noqa: E402
import ui_app  # noqa: E402
import worker  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

DOC = """# r live plan_state (test)

## Mission

Synthetic role `r`.

## Current state

Written by the test.

## grants-needed

- None

## Next

- nothing

Last updated: {ts}
"""


def iso(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class Fixture(unittest.TestCase):
    """A scratch shoal with one Claude role `r` at 400k (limit 300k, `auto`), waiting on its job `fit`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"defer-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        self.ctx = 400000
        self.jobs = {"fit": True}  # name -> pending
        env = patch.dict(os.environ, {"SHOAL_HEALTH_BETWEEN": "r"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SHOAL_FAKE_CONTEXT", None)
        fake = patch.object(context, "tokens", lambda role: self.ctx if role.slug == "r" else None)
        fake.start()
        self.addCleanup(fake.stop)
        reg = patch.dict(providers.REGISTRY, {"job": self._job})
        reg.start()
        self.addCleanup(reg.stop)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        for cmd in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", self.root, *cmd], check=True)
        self.doc = os.path.join(self.root, "r_plan_state.md")
        with open(self.doc, "w") as fh:
            fh.write(DOC.format(ts=iso(now())))
        self.role = Role(slug="r", ecosystem="claude", title="r", doc=self.doc, fill="assigned", session="cafe0000-0000")
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role],
                              ledger={"repo": "example.invalid/x.git", "dir": self.root},
                              features={"health": {"context_restart_k": 300, "context_restart": "auto"}})
        self.spec_path = os.path.join(self.root, "spec.json")
        self.spec.save(self.spec_path)
        self.led = Ledger(self.sid, root=self.root, sync=False)
        self.led.append("r", "queue", _commit=False, version=1, active="", next=[], status="waiting",
                        session=self.role.session)
        self.led.append("r", "state", state="waiting", sub="research-proto", holder="job fit", target="job:fit",
                        session=self.role.session)

    def _job(self, ref, slug, sid):
        pending = self.jobs.get(ref)
        return (pending, f"unit {ref} {'active' if pending else 'exited rc=0'}") if pending is not None \
            else (None, f"unit {ref} not found")

    def queue(self, *args):
        ap = argparse.ArgumentParser()
        worker.add_parsers(ap.add_subparsers(dest="cmd"))
        a = ap.parse_args(["queue", "--shoal", self.sid, "--spec", self.spec_path, "--slug", "r", "--no-sync", *args])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = a.func(a)
        return rc, out.getvalue()

    def wait_args(self, job="fit"):
        return ["--wait", "research-proto", "--holder", f"job {job}", "--target", f"job:{job}", "--idle"]

    def defer(self, end="job:fit", why="the fit's result decides the submission", wait="fit"):
        return self.queue(*self.wait_args(wait), "--defer-handover", end, "--defer-reason", why)

    def conds(self):
        view = View(Ledger(self.sid, root=self.root, sync=False), self.spec)
        return {c["condition"]: c for c in health.evaluate(self.spec, view, {}) if c["slug"] == "r"}

    def next(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            worker.cmd_next(argparse.Namespace(sid=self.sid, slug="r", peek=True, spec=self.spec_path, no_sync=True))
        return out.getvalue()

    def backdate(self, hours):
        h = context._load_handover(self.sid, "r")
        h["deferral"]["set"] = iso(now() - datetime.timedelta(hours=hours))
        context._save_handover(self.sid, "r", h)

    def events(self):
        files = glob.glob(os.path.join(os.environ["SHOAL_DATA_ROOT"], self.sid, "telemetry", "events-*.jsonl"))
        out = []
        for f in sorted(files):
            with open(f) as fh:
                out += [json.loads(ln) for ln in fh if '"handover"' in ln]
        return out


class Set(Fixture):
    def test_set_with_a_job_end(self):
        rc, out = self.defer()
        self.assertEqual(rc, 0, out)
        self.assertIn("HANDOVER DEFERRED: handover deferred until job:fit", out)
        self.assertIn("cold wake pays for", out)
        d = context.deferral(self.spec, self.role)
        self.assertEqual((d["until"], d["why"], d["session"]), ("job:fit", "the fit's result decides the submission",
                                                                self.role.session))
        self.assertEqual((d["cap_h"], d["cap_k"], d["set_k"]), (6.0, 750, 400))
        # the ledger records it on the queue event, and telemetry as a `deferred` handover phase
        q = View(Ledger(self.sid, root=self.root, sync=False), self.spec).current_queue("r")
        self.assertEqual(q["handover_deferral"]["until"], "job:fit")
        ev = [e for e in self.events() if e.get("phase") == "deferred"]
        self.assertEqual(len(ev), 1, self.events())
        self.assertEqual((ev[0]["until"], ev[0]["context_k"], ev[0]["cap_k"]), ("job:fit", "400", "750"))

    def test_set_with_a_time_end(self):
        at = iso(now() + datetime.timedelta(hours=2))
        rc, out = self.defer(f"time:{at[:16]}Z")
        self.assertEqual(rc, 0, out)
        self.assertEqual(context.deferral(self.spec, self.role)["until"], f"time:{at[:16]}:00Z", "normalized")

    def test_refusals(self):
        rc, out = self.queue(*self.wait_args(), "--defer-handover", "job:fit")
        self.assertEqual(rc, 3, out)
        self.assertIn("needs --defer-reason", out)
        rc, out = self.defer("gh-pr:acme/app#1")
        self.assertEqual(rc, 3, out)
        self.assertIn("want job:<name> or time:<ISO UTC>", out)
        rc, out = self.defer(f"time:{iso(now() - datetime.timedelta(hours=1))}")
        self.assertIn("already resolved", out)
        rc, out = self.queue(*self.wait_args(), "--restart-ready", "--defer-handover", "job:fit", "--defer-reason", "x")
        self.assertEqual(rc, 1, out)
        self.ctx = 760000
        rc, out = self.defer()
        self.assertIn("already at the deferral cap (750k)", out)
        self.assertEqual(context.deferral_record(self.sid, "r"), {}, "nothing written on a refusal")
        self.assertEqual(View(Ledger(self.sid, root=self.root, sync=False), self.spec).current_queue("r")["version"], 1)

    def test_a_second_is_refused_and_one_after_the_end_allowed(self):
        self.assertEqual(self.defer()[0], 0)
        rc, out = self.defer(f"time:{iso(now() + datetime.timedelta(hours=1))}", "another path")
        self.assertEqual(rc, 3, out)
        self.assertIn("already active", out)
        self.assertEqual(context.deferral(self.spec, self.role)["until"], "job:fit", "the first one stands")
        self.jobs["fit"] = False
        self.jobs["eval"] = True
        rc, out = self.defer("job:eval", "the eval decides the next fit", wait="eval")
        self.assertEqual(rc, 0, out)
        self.assertEqual(context.deferral(self.spec, self.role)["until"], "job:eval")


class Ends(Fixture):
    def test_ends_when_its_end_resolves(self):
        self.assertEqual(self.defer()[0], 0)
        self.assertIsNotNone(context.deferral(self.spec, self.role))
        self.jobs["fit"] = False
        self.assertIsNone(context.deferral(self.spec, self.role))
        rec = context.deferral_record(self.sid, "r")
        self.assertTrue(rec["ended"])
        self.assertIn("end resolved (unit fit exited rc=0)", rec["end_reason"])
        ended = [e for e in self.events() if e.get("phase") == "deferral-ended"]
        self.assertEqual(len(ended), 1, "recorded once")
        context.deferral(self.spec, self.role)
        self.assertEqual(len([e for e in self.events() if e.get("phase") == "deferral-ended"]), 1, "still once")

    def test_ends_at_the_time_cap(self):
        self.assertEqual(self.defer()[0], 0)
        self.backdate(5.9)
        self.assertIsNotNone(context.deferral(self.spec, self.role))
        self.backdate(6.1)
        self.assertIsNone(context.deferral(self.spec, self.role))
        self.assertEqual(context.deferral_record(self.sid, "r")["end_reason"], "time cap (6 h)")

    def test_time_cap_is_a_config_key(self):
        self.spec.features["health"]["context_defer_h"] = {"*": 6, "r": 2}
        self.spec.save(self.spec_path)
        self.assertEqual(self.defer()[0], 0)
        self.backdate(2.1)
        self.assertIsNone(context.deferral(self.spec, self.role))

    def test_ends_at_the_token_cap(self):
        self.assertEqual(self.defer()[0], 0)
        self.ctx = 749000
        self.assertIsNotNone(context.deferral(self.spec, self.role))
        self.ctx = 750000
        self.assertIsNone(context.deferral(self.spec, self.role))
        self.assertEqual(context.deferral_record(self.sid, "r")["end_reason"], "token cap (750k, cap 750k)")
        self.spec.features["health"]["context_defer_k"] = 900
        self.spec.save(self.spec_path)
        self.jobs["eval"] = True
        self.ctx = 800000
        rc, out = self.defer("job:eval", wait="eval")
        self.assertEqual(rc, 0, out + " (a higher configured cap allows it)")

    def test_restart_ready_ends_it_early(self):
        self.assertEqual(self.defer()[0], 0)
        time.sleep(1.1)  # the proof of refresh: a doc stamped at or after the previous boundary
        with open(self.doc, "w") as fh:
            fh.write(DOC.format(ts=iso(now())))
        rc, out = self.queue(*self.wait_args(), "--restart-ready")
        self.assertEqual(rc, 0, out)
        self.assertEqual(context.deferral_record(self.sid, "r")["end_reason"], "restart-ready")


class Handover(Fixture):
    def test_suppressed_while_active_and_resumed_after(self):
        self.assertIn("context-restart", self.conds(), "past its limit at a quiet boundary in auto: handed over")
        adv = context.advisory(self.spec, self.role)
        self.assertIn("--defer-handover", adv)
        self.assertIn("cold wake pays for", adv)
        self.assertEqual(self.defer()[0], 0)
        c = self.conds()
        self.assertNotIn("context-restart", c)
        self.assertNotIn("context-doc", c)
        self.assertIn("handover-deferred", c)
        self.assertEqual(health.LADDERS["handover-deferred"], [], "a note: never a wake or a page")
        self.assertIn("until job:fit", c["handover-deferred"]["detail"])
        adv = context.advisory(self.spec, self.role)
        self.assertIn("CONTEXT 400k (limit 300k): handover deferred until job:fit (the fit's result decides", adv)
        self.assertIn("(6 h cap) or 750k context", adv)
        self.assertIn("first quiet boundary after it ends", adv)
        self.assertIn("handover deferred until job:fit", self.next())
        # the end comes: the next health run records it and hands the role over at this quiet boundary
        self.jobs["fit"] = False
        c = self.conds()
        self.assertIn("context-restart", c)
        self.assertNotIn("handover-deferred", c)
        self.assertNotIn("deferred", context.advisory(self.spec, self.role).split("--defer-handover")[0])

    def test_show_and_the_status_row(self):
        self.assertEqual(self.defer()[0], 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ledger_cli.cmd_show(argparse.Namespace(sid=self.sid, spec=self.spec_path, slug="r", no_pull=True,
                                                   json=False, board=False, ledger_dir=""))
        self.assertIn("HANDOVER DEFERRED: handover deferred until job:fit", out.getvalue())
        row = {"slug": "r", "status": "wait", "session": "idle", "needs_you": False, "watcher": "alive", "sub": "research-proto", "can_progress": {"ok": True, "reasons": []},
               "wait": {"target": "job:fit"}, "handover_deferred": {"until": "job:fit", "ends_by": "2026-12-04T18:00:00Z",
                                                                    "cap_k": 750}}
        msg = ui_app.card_report(row, "t")["msg"]
        self.assertIn("handover deferred until job:fit (caps 2026-12-04T18:00:00Z, 750k)", msg)
        self.jobs["fit"] = False
        context.deferral(self.spec, self.role)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ledger_cli.cmd_show(argparse.Namespace(sid=self.sid, spec=self.spec_path, slug="r", no_pull=True,
                                                   json=False, board=False, ledger_dir=""))
        self.assertIn("last handover deferral: until job:fit", out.getvalue())
        self.assertIn("end resolved", out.getvalue())


class Persisted(Fixture):
    def test_survives_a_reload_and_other_handover_writes(self):
        self.assertEqual(self.defer()[0], 0)
        # a reload: a fresh spec and role read from disk see the same deferral
        spec2 = ShoalSpec.load(self.spec_path)
        self.assertEqual(context.deferral(spec2, spec2.role("r"))["until"], "job:fit")
        # the handover state's other phases rewrite the file and keep it
        context.mark_advised(spec2, spec2.role("r"))
        context.note_ready(spec2, spec2.role("r"))
        self.assertEqual(context.deferral(spec2, spec2.role("r"))["until"], "job:fit")
        with open(context.handover_path(self.sid, "r")) as fh:
            self.assertEqual(json.load(fh)["deferral"]["why"], "the fit's result decides the submission")
        # a successor session: the deferral has ended (handed over), and it still sees the record
        succ = spec2.role("r")
        succ.session = "beef0000-0000"
        self.assertIsNone(context.deferral(spec2, succ))
        rec = context.deferral_record(self.sid, "r")
        self.assertEqual((rec["until"], rec["end_reason"]), ("job:fit", "handed over"))
        self.assertIn("last handover deferral: until job:fit", context.deferral_line(spec2, succ))


class SleepHandover(Fixture):
    """A waiting role whose next wake will be cold is handed over at the lower sleep limit (measured 2026-12-08: 35 cold
    wakes cost 16% of both hosts' spend)."""

    def test_the_rule(self):
        self.ctx = 250000  # under its 300k limit, past the 200k sleep limit
        t0 = now()
        st = {"state": "waiting", "target": "job:fit", "ts": iso(t0)}
        at = lambda minutes: (t0 + datetime.timedelta(minutes=minutes)).timestamp()  # noqa: E731
        self.assertIsNone(context.sleep_over(self.spec, self.role, st, at(30)), "a job may end and wake it warm")
        got = context.sleep_over(self.spec, self.role, st, at(61))
        self.assertEqual(got[:2], (250, 200))
        self.assertIn("ended 61 min ago", got[2])
        timed = dict(st, target="time:" + iso(t0 + datetime.timedelta(hours=2)))
        self.assertIn("min ahead", context.sleep_over(self.spec, self.role, timed, at(1))[2], "a known long sleep")
        soon = dict(st, target="time:" + iso(t0 + datetime.timedelta(minutes=20)))
        self.assertIsNone(context.sleep_over(self.spec, self.role, soon, at(1)), "a short sleep wakes it warm")
        self.ctx = 150000
        self.assertIsNone(context.sleep_over(self.spec, self.role, st, at(90)), "a small context is cheap to wake")
        self.ctx = 250000
        self.assertIsNone(context.sleep_over(self.spec, self.role, dict(st, state="active"), at(90)), "only a wait")
        self.spec.features["health"]["context_sleep_k"] = 0
        self.assertIsNone(context.sleep_over(self.spec, self.role, st, at(90)), "0 turns the rule off")

    def restarted(self, session: str, start: int) -> None:
        """The quorum restarted the role, and its new session's first queue write lands at `start` tokens."""
        context.note_restart(self.spec, self.role, "restarting on a fresh session")
        self.role.session, self.ctx = session, start
        context.note_first_turn(self.spec, self.role)

    def test_a_fresh_session_past_the_sleep_limit_is_not_handed_over_again(self):
        """Measured 2026-12-15: fresh sessions started at 185k to 258k, past the 200k sleep limit, so a role waiting on a
        far `time:` target was handed over by each new session in turn, five times in an hour."""
        t0 = now()
        st = {"state": "waiting", "target": "time:" + iso(t0 + datetime.timedelta(hours=2)), "ts": iso(t0)}
        at = lambda: context.sleep_over(self.spec, self.role, st, t0.timestamp())  # noqa: E731
        self.ctx = 220000
        self.assertEqual(at()[:2], (220, 200), "no start measured yet: the plain limit")
        self.restarted("beef0000-0001", 220000)
        self.assertIsNone(at(), "handing over again would only pay the same start twice")
        self.assertEqual(context.sleep_limit_k(self.spec, "r"), 440)
        # the measure is the role's, not one phase's or one session's: it outlives every other write of the state
        spec2 = ShoalSpec.load(self.spec_path)
        context.mark_advised(spec2, self.role)
        context.note_ready(spec2, self.role)
        context.note_restart(spec2, self.role, "FAILED (the old session did not stop)")
        self.assertIsNone(at())
        self.ctx = 450000
        self.assertEqual(at()[:2], (450, 440), "twice a fresh start: now it saves")
        # a role whose fresh sessions start small keeps the configured limit
        self.restarted("beef0000-0002", 60000)
        self.ctx = 210000
        self.assertEqual(at()[:2], (210, 200))
        # an unread start keeps the last measure; 0 still turns the rule off
        context.note_restart(self.spec, self.role, "restarting on a fresh session")
        self.role.session, self.ctx = "beef0000-0003", None
        context.note_first_turn(self.spec, self.role)
        self.assertEqual(context._load_handover(self.sid, "r")["fresh_k"], 60)
        self.spec.features["health"]["context_sleep_k"] = 0
        self.assertEqual(context.sleep_limit_k(self.spec, "r"), 0)

    def test_a_fresh_session_is_not_shown_the_old_sessions_size(self):
        """Measured 2026-12-15: a restart launches the new session before the spec names it, so its first `next` read the
        old session's size, told it to hand over, and dropped the restart record its first turn is measured by."""
        def first_next():
            with contextlib.redirect_stdout(io.StringIO()) as out:
                worker.cmd_next(argparse.Namespace(sid=self.sid, slug="r", peek=False, spec=self.spec_path, no_sync=True))
            return out.getvalue()
        self.ctx = 310000
        context.note_restart(self.spec, self.role, "FAILED (the old session did not stop)")
        self.assertIn("CONTEXT 310k", first_next(), "a failed restart leaves the old session in charge")
        context.note_restart(self.spec, self.role, "restarting on a fresh session")
        self.assertNotIn("CONTEXT 310k", first_next(), "the spec still names the old session; this is the new one")
        self.role.session, self.ctx = "beef0000-0001", 180000
        self.spec.save(self.spec_path)
        context.note_first_turn(self.spec, self.role)
        self.assertEqual(context._load_handover(self.sid, "r").get("fresh_k"), 180)
        self.ctx = 320000
        self.assertIn("CONTEXT 320k", first_next(), "its own size, once it has grown")

    def test_the_quorum_hands_a_long_sleeper_over_under_its_own_key(self):
        self.ctx = 250000
        self.assertNotIn("context-restart", self.conds(), "a job wait that just began: left alone")
        self.led.append("r", "state", state="waiting", sub="research-window", holder="the overnight window",
                        target="time:" + iso(now() + datetime.timedelta(hours=3)), session=self.role.session)
        c = self.conds()
        self.assertIn("context-restart", c)
        self.assertEqual(c["context-restart"]["key"], f"sleep:{self.role.session}")
        self.assertIn("sleep handover: context 250k past its 200k sleep limit", c["context-restart"]["detail"])
        # a start doc that fails its contract: no wake to fix it (that would be the cold wake), and no handover
        with open(self.doc, "w") as fh:
            fh.write("# r\n")
        c = self.conds()
        self.assertNotIn("context-restart", c)
        self.assertNotIn("context-doc", c)
        # page mode leaves restarts to the operator: no sleep handover
        with open(self.doc, "w") as fh:
            fh.write(DOC.format(ts=iso(now())))
        self.spec.features["health"]["context_restart"] = "page"
        self.assertNotIn("context-restart", self.conds())


def tearDownModule():
    shutil.rmtree(_SCRATCH, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
