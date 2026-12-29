#!/usr/bin/env python3
"""The wake economy (shoal/wake_economy.py): calls deduplicated by message id, the watcher's wake telemetry emitted once
per delivered wake (after delivery) and once per deferral episode, the A/B/C class of a wake read from the ledger, and the
efficiency review's wake rows.

Measured 2026-12-03 (C71): context_cost counted one call per transcript record (one per content block, the reply's usage
repeated: 1.8x to 2.3x high); the watcher emitted `ledger-wake` before delivering, so one role logged 2,176 deferred
attempts as wakes; and §13 "wasted wakes" counted any ledger write as action, flagging 0.8% against a measured 25%.

Synthetic throughout: scratch transcripts, a scratch ledger, fake sessions, no harness CLI, no network."""

import selftest_env  # noqa: F401
import argparse
import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "telemetry")]
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import context_cost  # noqa: E402
import efficiency as ef  # noqa: E402
import efficiency_review as er  # noqa: E402
import ledger_watch as lw  # noqa: E402
import shoal_report  # noqa: E402
import wake_economy as we  # noqa: E402
from ledger import Ledger  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

T0 = dt.datetime(2026, 11, 30, 0, 0, tzinfo=dt.timezone.utc)
DAY = "2026-11-30"


def ts(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def call(t, mid, read, w1h, out=100, cin=2):
    m = {"model": "claude-opus-5-5", "usage": {"input_tokens": cin, "cache_read_input_tokens": read,
                                               "cache_creation_input_tokens": w1h, "output_tokens": out,
                                               "cache_creation": {"ephemeral_1h_input_tokens": w1h,
                                                                  "ephemeral_5m_input_tokens": 0}}}
    if mid:
        m["id"] = mid
    return json.dumps({"type": "assistant", "timestamp": t.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "message": m})


def prompt(t, text="LEDGER-WAKE r@s"):
    return json.dumps({"type": "user", "timestamp": t.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "origin": {"kind": "peer"},
                       "message": {"content": text}})


class Dedupe(unittest.TestCase):
    def test_records_repeating_one_message_id_count_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            t = T0 + dt.timedelta(hours=1)
            lines = [prompt(t)]
            # one reply of thinking, text and two tool uses: four records, one usage (the last carries the final output)
            lines += [call(t + dt.timedelta(seconds=5), "msg_1", 0, 100000, out=o) for o in (10, 10, 10, 400)]
            lines += [call(t + dt.timedelta(seconds=9), "msg_2", 100000, 500)] * 2
            lines += [call(t + dt.timedelta(seconds=12), "", 100500, 100)] * 2  # no id: each record counts
            Path(p).write_text("\n".join(lines) + "\n")
            calls, turns = context_cost.read_session(p, T0, T0 + dt.timedelta(days=1))
            self.assertEqual(len(calls), 4, calls)
            self.assertEqual(len(turns), 1)
            self.assertEqual(calls[0][3], 100000, "the cache write counted once")
            self.assertEqual(calls[0][6], 400, "the reply's largest output is kept")
            s = context_cost.summarize(calls, 1.0, turns)
            self.assertEqual(s["tokens"]["cache_write_1h"], 100000 + 500 + 200)
            self.assertEqual(s["cold_calls"], 1)


class Causes(unittest.TestCase):
    def test_causes_and_channel(self):
        descs = ["HEALTH wait-validity+starved: x", "MSG user->r [request] please", "MSG p->r [info] fyi",
                 "OFFER app#1:fix to=r prio=20 by=user", "BOARD app#2:fix pos=1 - t", "WAIT RESOLVED job:abc (ok): x",
                 "WAIT RESOLVED lease:gpu (gone): x", "CLAIM-LOST app#1: p landed first", "WITHDRAWN app#3 by user: x"]
        self.assertEqual(we.causes(descs), sorted(["wait-validity", "starved", "msg-request", "msg", "offer", "board",
                                                   "job", "lease", "claim-lost", "withdrawn"]))
        self.assertEqual(we.channel("resume (fake)"), "resume")
        self.assertEqual(we.channel("stop+resume"), "stop+resume")
        self.assertEqual(we.channel("deferred (mid-turn)"), "deferred")


def wake(t, causes, channel="resume", slug="r"):
    return {"ts_utc": ts(t), "type": "watch_event", "kind": "ledger-wake", "slug": slug, "note": "X", "n": "1",
            "channel": channel, "causes": "+".join(causes), "session": "cafe0000-0000", "ecosystem": "claude"}


def w(t, typ, slug="r", **kw):
    """A ledger write in telemetry form (ledger.as_telemetry)."""
    if typ == "state":
        return dict(ts_utc=ts(t), type="session_transition", slug=slug, via="ledger", session="cafe0000-0000",
                    to_state=kw.pop("state"), **kw)
    return dict(ts_utc=ts(t), type=f"ledger_{typ}", slug=slug, session="cafe0000-0000", **kw)


def H(h, m=0):
    return T0 + dt.timedelta(hours=h, minutes=m)


LONG = "x" * 80


def synthetic():
    """Wakes 2 h apart, each with what the role wrote after it, and the class each should get."""
    evs = [w(H(0, -30), "state", state="waiting", sub="remote-ci", target="ci:app#5"),
           w(H(0, -30), "queue", active="app#5", next=["app#6"], reason="")]
    want = []

    def at(h, causes, cls, *writes):
        evs.append(wake(H(h), causes))
        evs.extend(writes)
        want.append((ts(H(h)), cls))
    at(1, ["board"], "A")                                                                         # nothing written
    at(3, ["wait-validity"], "B", w(H(3, 2), "state", state="waiting", sub="remote-ci", target="ci:app#5"))
    at(5, ["msg"], "B", w(H(5, 1), "msg", to="p", kind="ack", text=LONG))                       # an ack after info
    at(7, ["msg-request"], "C", w(H(7, 1), "msg", to="p", kind="ack", text=LONG))               # the asked answer
    at(9, ["offer"], "C", w(H(9, 1), "claim", item="app#7"))
    at(11, ["board"], "B", w(H(11, 1), "release", item="app#8", kind="decline"))
    at(13, ["unacked-work"], "B", w(H(13, 1), "queue", active="app#5", next=["app#6"], reason="the same"))
    at(15, ["job"], "C", w(H(15, 1), "queue", active="app#6", next=[], reason="moved on"))
    at(17, ["wait-resolved"], "C", w(H(17, 1), "state", state="waiting", sub="remote-ci", target="ci:app#6"))
    at(19, ["msg"], "B", w(H(19, 1), "msg", to="p", kind="info", text="short"))                 # a short note
    # a wake whose next wake comes 5 min later: the claim at +10 min is the second one's
    at(21, ["board"], "A")
    at(21.1, ["offer"], "C", w(H(21, 10), "claim", item="app#9"))
    # a job started from the turn: work, with nothing else written
    evs.append(wake(H(23), ["msg-request"]))
    evs.append({"ts_utc": ts(H(23, 3)), "type": "watch_event", "kind": "job-start", "slug": "r"})
    want.append((ts(H(23)), "C"))
    # a write beyond the hour is not this wake's
    at(25, ["starved"], "A", w(H(26, 5), "claim", item="app#10"))
    return evs, want


class Classify(unittest.TestCase):
    def test_classes_on_a_synthetic_ledger(self):
        evs, want = synthetic()
        got = [(x["ts"], x["cls"]) for x in we.classify_all(evs)]
        self.assertEqual(got, want)

    def test_legacy_and_health_wakes(self):
        evs = [dict(wake(H(1, m), []), channel="ledger", note="HEALTH,MSG", causes="") for m in (0, 2, 4)]  # one, repeated
        evs.append(dict(wake(H(3), []), channel="ledger", note="OFFER", causes=""))
        evs += [{"ts_utc": ts(H(5)), "type": "watch_event", "kind": "health", "slug": "r",
                 "note": "wait-resolved+starved step1:wake -> resume"},
                {"ts_utc": ts(H(6)), "type": "watch_event", "kind": "health", "slug": "r",
                 "note": "starved step1:wake -> wake-file"},                     # the watcher's to deliver: not counted
                {"ts_utc": ts(H(7)), "type": "watch_event", "kind": "health", "slug": "r",
                 "note": "starved step1:wake -> FAILED (x)"},
                {"ts_utc": ts(H(8)), "type": "watch_event", "kind": "wake-deferred", "slug": "r", "note": "MSG"}]
        ws = we.delivered(evs)
        self.assertEqual([(x["ts"], x["causes"], x["channel"], x["legacy"]) for x in ws],
                         [(ts(H(1)), ["health", "msg"], "ledger", True), (ts(H(3)), ["offer"], "ledger", True),
                          (ts(H(5)), ["wait-resolved", "starved"], "resume", False)])

    def test_shoal_report_section_13_uses_the_classes(self):
        evs, want = synthetic()
        _ws, rows, per = shoal_report.wake_efficiency(evs, None)
        n_ab = sum(1 for _, c in want if c in "AB")
        self.assertEqual((per["r"]["wakes"], per["r"]["wasted"]), (len(want), n_ab))
        sig = dict(shoal_report.ledger_signatures(evs, per, {}, []))
        self.assertEqual(next(v for k, v in sig.items() if k.startswith("§13")), f"{n_ab} of {len(want)}")


class Watcher(unittest.TestCase):
    """The watcher emits `ledger-wake` once per wake that reached the role, after it did; a deferral once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"wake-economy-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.role = Role(slug="r", ecosystem="claude", title="r", doc="/x/r.md", fill="assigned", session="cafe0000-0000")
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role],
                              ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.spec_path = os.path.join(self.root, "spec.json")
        self.spec.save(self.spec_path)
        self.led = Ledger(self.sid, root=self.root, sync=False)
        self.sc = os.path.join(self.root, "watch.state")

    def say(self, text):
        return self.led.append("user", "msg", _commit=False, to="r", text=text, kind="info", wake=True)

    def ticks(self, outcomes):
        """Run one tick per delivery outcome; [(event, ...)] in the order they happened."""
        order, left = [], list(outcomes)

        def sleep(_s):
            if not left:
                raise StopIteration

        def deliver(sid, spec, role, session, text, through=False):
            ch = left.pop(0)
            order.append(("deliver", ch))
            return ch

        def emit(sid, slug, session, eco, reason, n, channel="", causes=(), kind="ledger-wake", timing=None):
            order.append((kind, channel, list(causes)))
        ap = argparse.ArgumentParser()
        lw.add_parser(ap.add_subparsers(dest="cmd"))
        args = ap.parse_args(["ledger-watch", "--shoal", self.sid, "--spec", self.spec_path, "--slug", "r", "--wake",
                              "direct", "--session", self.role.session, "--interval", "0", "--no-sync", "--no-board",
                              "--sidecar", self.sc, "--ledger-dir", self.root])
        with patch.object(lw, "hold_reason", lambda *a, **k: ""), patch.object(lw, "claude_deliver", deliver), \
                patch.object(lw, "emit_wake", emit), patch.object(lw, "code_stamp", lambda: 0.0), \
                patch.object(lw, "_limit_until", lambda *a, **k: ""), \
                patch.object(lw, "time", types.SimpleNamespace(sleep=sleep, time=time.time)), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                lw.cmd_ledger_watch(args)
            except StopIteration:
                pass
        return order

    def test_emit_after_delivery_and_once_per_deferral(self):
        self.say("first")
        order = self.ticks(["deferred (background work in flight)", "deferred (mid-turn)", "deferred (mid-turn)",
                            "resume (fake)"])
        self.assertEqual(order, [("deliver", "deferred (background work in flight)"),
                                 ("wake-deferred", "deferred", ["msg"]),
                                 ("deliver", "deferred (mid-turn)"), ("deliver", "deferred (mid-turn)"),
                                 ("deliver", "resume (fake)"), ("ledger-wake", "resume", ["msg"])])
        self.assertNotIn("deferred_since", lw.load_sidecar(self.sc), "the episode ended with the delivery")
        # a new deferral is a new episode; a failed delivery is no wake
        self.say("second")
        order = self.ticks(["deferred (mid-turn)", "deferred (mid-turn)", "FAILED (x)", "stop+resume"])
        self.assertEqual([o for o in order if o[0] != "deliver"],
                         [("wake-deferred", "deferred", ["msg"]), ("ledger-wake", "stop+resume", ["msg"])])

    def test_emitted_event_shape(self):
        d = os.path.join(self.root, "tele")
        with patch("shoal_telemetry.resolve_dir", lambda _d, _s: d):
            lw.emit_wake(self.sid, "r", "cafe", "claude", "HEALTH,MSG", 2, "resume", ["msg", "starved"])
        e = json.loads(Path(d, os.listdir(d)[0]).read_text().splitlines()[0])
        self.assertEqual((e["kind"], e["channel"], e["causes"], e["note"]), ("ledger-wake", "resume", "msg+starved",
                                                                             "HEALTH,MSG"))
        self.assertEqual(we.delivered([e])[0]["causes"], ["msg", "starved"])

    def test_spec_days_reads_telemetry_and_the_ledger_clone(self):
        d = os.path.join(self.root, "tele")
        with patch("shoal_telemetry.resolve_dir", lambda _d, _s: d):
            lw.emit_wake(self.sid, "r", "cafe0000-0000", "claude", "OFFER", 1, "resume", ["offer"])
        self.led.append("r", "claim", _commit=False, item="app#1", session=self.role.session)
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        with patch("shoal_telemetry.resolve_dir", lambda _d, _s: d), patch.dict(we.COLD_READERS, {}, clear=True):
            b = we.spec_days(self.spec, [today])[today]
        self.assertEqual((b["delivered"], b["C"], b["role_days"], b["uncosted"]), (1, 1, 1, 1), b)
        self.assertEqual(b["startdocs"], {"docs": 0, "over_cap": 0}, "an unreadable doc is not counted")


class HolderMail(unittest.TestCase):
    """A direct msg from the role a session-blocked wait names wakes the waiter (measured 2026-12-10:
    looped-lens's handoff mail never woke jlens-research from its session-blocked wait on it)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"holder-mail-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        roles = [Role(slug=s, ecosystem="claude", title=s, doc=f"/x/{s}.md", fill="assigned", session=f"{s}000000-0000")
                 for s in ("r", "h", "x")]
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=roles, features={"workwake": True},
                              ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.led = Ledger(self.sid, root=self.root, sync=False)

    def actionable_ids(self):
        from ledger import View
        view = View(self.led, self.spec)
        return [i for i, _ in lw.actionable(view, "r", self.spec.role("r"), self.spec, board=False)]

    def test_holder_mail_wakes_and_other_mail_does_not(self):
        self.led.append("r", "state", _commit=False, state="waiting", sub="session-blocked", holder="h", blocked_on="h:app#1")
        holder = self.led.append("h", "msg", _commit=False, to="r", text="take app#2 now", kind="info")
        other = self.led.append("x", "msg", _commit=False, to="r", text="fyi only", kind="info")
        bcast = self.led.append("h", "msg", _commit=False, to="*", text="broadcast", kind="info")
        got = self.actionable_ids()
        self.assertIn(holder["id"], got, "the blocking role's direct mail wakes the waiter whatever its kind")
        self.assertNotIn(other["id"], got, "a third role's plain mail stays mail")
        self.assertNotIn(bcast["id"], got, "the holder's broadcast does not wake")
        self.led.append("h", "msg", _commit=False, to="r", text="ack requested", kind="request", ack=True)
        self.assertEqual(len([i for i in self.actionable_ids() if i in (holder["id"], other["id"], bcast["id"])]), 1)
        # once the wait is no longer session-blocked on h, the holder's plain mail is mail again
        self.led.append("r", "state", _commit=False, state="waiting", sub="research-proto", holder="job fit", target="job:fit")
        got2 = self.actionable_ids()
        self.assertNotIn(holder["id"], got2)
        from ledger import View as _View
        self.assertFalse(lw.holder_mail_wakes(_View(self.led, self.spec), "r",
                                              {"to": "r", "by": "h", "kind": "info"}))


    def test_a_wake_for_a_role_on_another_host_goes_through_the_ledger(self):
        # 2026-12-29: the idle-GPU watch of one host "woke" a lead living on another, and nothing reached it
        import gpu_watch
        import health
        import ledger
        import pool_cli
        import roles
        import subprocess
        for cmd in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", self.root, *cmd], check=True)
        role = self.spec.role("r")
        self.led.append("r", "state", _commit=False, state="waiting", sub="research-window", holder="a window",
                        target="time:2099-01-01T00:00:00Z")
        plain = self.led.append("shoal", "msg", _commit=False, to="r", text="fyi", kind="health")
        real = Ledger
        with patch.object(ledger, "Ledger", lambda sid, root="", **kw: real(self.sid, root=self.root, sync=False)), \
                patch.object(roles.ShoalSpec, "load", return_value=self.spec), patch.object(roles, "find_spec", return_value=""), \
                patch.object(health, "request_wake", return_value="direct") as near:
            role.server = "far-host.example"
            how = gpu_watch.wake_role(self.spec, "r", "2 GPUs idle")
            pool_cli._tell_role(self.sid, "r", "your job was stopped", wake=True)
            pool_cli._tell_role(self.sid, "r", "your request is gone")
            self.assertEqual(near.call_count, 0, "this host does not wake it")
            self.assertIn("far-host.example", how)
            self.led = real(self.sid, root=self.root, sync=False)
            from ledger import View
            view = View(self.led, self.spec)
            woken = [t for i, t in lw.actionable(view, "r", role, self.spec, board=False) if "MSG shoal" in t]
            self.assertEqual(["GPUs idle" in woken[0], "was stopped" in woken[1], len(woken)], [True, True, 2], woken)
            self.assertNotIn(plain["id"], self.actionable_ids())
            # on its own host: the direct wake, and no msg that would wake it a second time
            role.server = ""
            n = len(view.msgs)
            self.assertEqual(gpu_watch.wake_role(self.spec, "r", "2 GPUs idle"), "direct")
            pool_cli._tell_role(self.sid, "r", "stopped again", wake=True)
            self.assertEqual(near.call_count, 2)
            after = View(real(self.sid, root=self.root, sync=False), self.spec).msgs
            self.assertEqual([bool(m.get("wake")) for m in after[n:]], [False])

    def test_mail_from_a_role_the_wait_names_wakes(self):
        # a research wait whose holder text names its sender: that sender's info mail wakes it (measured 2026-12-18)
        self.led.append("r", "state", _commit=False, state="waiting", sub="research-window",
                        holder="h capturing the stores, then x reads them", target="time:2099-01-01T00:00:00Z")
        from ledger import View as _View
        v = _View(self.led, self.spec)
        self.assertEqual(v.wait_holders("r"), ["h", "x"])
        self.assertTrue(lw.holder_mail_wakes(v, "r", {"to": "r", "by": "h", "kind": "info"}))
        self.assertTrue(lw.holder_mail_wakes(v, "r", {"to": "r", "by": "x", "kind": "info"}))
        self.assertFalse(lw.holder_mail_wakes(v, "r", {"to": "*", "by": "h", "kind": "info"}), "a broadcast does not wake")
        # a wait on a run of its own names nobody
        self.led.append("r", "state", _commit=False, state="waiting", sub="research-proto", holder="h's stores, job cap",
                        target="job:cap")
        self.assertEqual(_View(self.led, self.spec).wait_holders("r"), [])

    def test_a_longer_slug_does_not_name_its_prefix(self):
        from ledger import View as _View
        roles = [Role(slug=s, ecosystem="claude", title=s, doc=f"/x/{s}.md", fill="assigned", session=f"{s}000000-0000")
                 for s in ("r", "lens", "lens-data")]
        spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=roles, features={"workwake": True},
                         ledger={"repo": "example.invalid/x.git", "dir": self.root})
        v = _View(self.led, spec)
        self.assertEqual(v.roles_named("lens-data capturing; then lens reads it"), ["lens-data", "lens"])
        self.assertEqual(v.roles_named("lens-data capturing"), ["lens-data"])

    def test_wait_chain_names_a_peer_that_is_not_moving(self):
        from ledger import View as _View
        self.led.append("r", "state", _commit=False, state="waiting", sub="research-window", holder="h's table",
                        target="time:2099-01-01T00:00:00Z")
        self.led.append("h", "state", _commit=False, state="waiting", sub="research-proto", holder="its fit",
                        target="job:fit")
        self.assertIsNone(_View(self.led, self.spec).wait_chain("r"), "a peer running its own job is moving")
        self.led.append("h", "state", _commit=False, state="waiting", sub="research-window", holder="x's answer",
                        target="time:2099-01-01T00:00:00Z")
        ch = _View(self.led, self.spec).wait_chain("r")
        self.assertEqual(ch["peer"], "h")
        self.led.append("h", "state", _commit=False, state="active")
        self.assertIsNone(_View(self.led, self.spec).wait_chain("r"))

    def test_wait_chain_leaves_a_peer_its_own_clock(self):
        from ledger import View as _View
        now = dt.datetime.now(dt.timezone.utc)

        def chain(due_min):
            self.led.append("h", "state", _commit=False, state="waiting", sub="research-window", holder="its check",
                            target="time:" + ts(now + dt.timedelta(minutes=due_min)))
            return _View(self.led, self.spec).wait_chain("r")
        self.led.append("r", "state", _commit=False, state="waiting", sub="research-window", holder="h's table",
                        target="time:2099-01-01T00:00:00Z")
        self.assertIsNone(chain(30), "its own check is due soon: it wakes itself")
        self.assertEqual(chain(600)["peer"], "h", "a check set for much later hides nothing")
        view = _View(self.led, self.spec)
        view.states["h"] = dict(view.states["h"], ts=ts(now - dt.timedelta(minutes=50)),
                                target="time:" + ts(now - dt.timedelta(minutes=7)))
        view.states["r"] = dict(view.states["r"], ts=ts(now - dt.timedelta(minutes=50)))
        view.last_by["h"] = ts(now - dt.timedelta(minutes=50))
        self.assertEqual(view.wait_chain("r")["since"], ts(now - dt.timedelta(minutes=7)), "counted from the due time")
        view.last_by["h"] = ts(now - dt.timedelta(minutes=2))
        self.assertEqual(view.wait_chain("r")["since"], ts(now - dt.timedelta(minutes=2)), "a msg it wrote is movement")
        self.assertIsNone(view.wait_chain("r", {"h"}), "its turn runs, whatever its last state says")
        self.assertEqual(view.wait_chain("r", {"x"})["peer"], "h")

    def test_wait_chain_leaves_a_wait_timed_to_the_peers_clock(self):
        from ledger import View as _View
        now = dt.datetime.now(dt.timezone.utc)

        def chain(own_min, due_min, own="time:"):
            for slug, target in (("r", own + ts(now + dt.timedelta(minutes=own_min))), ("h", "time:" + ts(now + dt.timedelta(minutes=due_min)))):
                self.led.append(slug, "state", _commit=False, state="waiting", sub="research-window",
                                holder="h's table" if slug == "r" else "its check", target=target)
            return _View(self.led, self.spec).wait_chain("r")
        self.assertIsNone(chain(182, 180), "2026-12-26: both wake by themselves, the waiter 2 min after the peer")
        self.assertIsNone(chain(215, 135), "2026-12-22: the waiter reads the result 80 min later")
        self.assertEqual(chain(33, 168)["peer"], "h", "2026-12-20: the waiter's time ends long before the peer looks")
        self.assertEqual(chain(400, 180)["peer"], "h", "not timed to the peer's check")
        self.assertEqual(chain(1500, 1490)["peer"], "h", "a check set for tomorrow is a stall whatever the waiter says")
        self.assertEqual(chain(182, 180, "gh-pr:o/r#1?")["peer"], "h", "the waiter has no clock of its own")

    def test_a_wait_chain_page_leaves_out_a_running_turn_and_counts_from_the_last_write(self):
        import health
        from ledger import View as _View
        now = dt.datetime.now(dt.timezone.utc)
        for slug, holder in (("r", "h's table"), ("h", "its own")):
            self.led.append(slug, "state", _commit=False, state="waiting", sub="research-window", holder=holder,
                            target="time:2099-01-01T00:00:00Z")
        view = _View(self.led, self.spec)

        def found(cbusy, wrote_min):
            for s in ("r", "h"):
                view.states[s] = dict(view.states[s], ts=ts(now - dt.timedelta(minutes=70)))
            view.last_by["h"] = ts(now - dt.timedelta(minutes=wrote_min))
            return [c for c in health.evaluate(self.spec, view, cbusy) if c["condition"] == "wait-chain"]
        sess = self.spec.role("h").session
        self.assertEqual(found({sess: "busy"}, 60), [], "the peer's turn runs")
        for state in ("idle", "blocked"):
            self.assertEqual([c["slug"] for c in found({sess: state}, 60)], ["r"], state)
        ladders: dict = {}

        def counted(wrote_min):
            c, = found({}, wrote_min)
            return health.ladder_of(ladders, "k", c)["since"]
        self.assertEqual(counted(29), ts(now - dt.timedelta(minutes=29)))
        self.assertEqual(counted(5), ts(now - dt.timedelta(minutes=5)), "it wrote again: the 30 minutes start anew")
        ladders["k"]["step"] = 1
        self.assertEqual(counted(1), ts(now - dt.timedelta(minutes=5)), "paged once: later writes do not page again")
        fixed = {"since": ts(now), "step": 0}
        self.assertIs(health.ladder_of({"k": fixed}, "k", {"since": ts(now + dt.timedelta(minutes=9))}), fixed)
        self.assertEqual(fixed["since"], ts(now), "other conditions count from their first sighting")


class Cost(unittest.TestCase):
    def test_cold_wake_cost_reads_the_deduplicated_first_call(self):
        with tempfile.TemporaryDirectory() as cc:
            os.makedirs(os.path.join(cc, "projects", "p"))
            t = H(2)
            lines = [prompt(t + dt.timedelta(seconds=3))]
            lines += [call(t + dt.timedelta(seconds=8), "msg_1", 0, 200000)] * 3      # cold: written fresh, 3 records
            lines += [call(t + dt.timedelta(seconds=20), "msg_2", 200000, 1000)]
            lines += [prompt(H(5))] + [call(H(5, 1), "msg_3", 201000, 500)]          # warm
            Path(cc, "projects", "p", "cafe0000-0000.jsonl").write_text("\n".join(lines) + "\n")
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cc}), patch.object(we, "_PATHS", None):
                self.assertEqual(we.claude_cold_cost("cafe0000-0000", t), 2.0 * 200000)
                self.assertEqual(we.claude_cold_cost("cafe0000-0000", H(5)), 0.0)
                self.assertIsNone(we.claude_cold_cost("beef0000-0000", t))
                self.assertEqual(we.claude_fresh_first_turn("cafe0000-0000"), 200000 + 1000 + 2 * 2)


class Review(unittest.TestCase):
    def test_review_rows(self):
        evs, want = synthetic()
        evs.append({"ts_utc": ts(H(4)), "type": "handover", "phase": "first-turn", "slug": "r", "new_session": "n1"})
        readers = {"claude": (lambda s, t: 1e6 if t.hour == 1 else 0.0, lambda s: 60000.0)}
        with patch.dict(we.COLD_READERS, readers, clear=True):
            b = we.day_block(evs, DAY, {"r": "claude"})
        want = [x for x in want if x[0].startswith(DAY)]  # the last wake falls on the next day
        n_ab = sum(1 for _, c in want if c in "AB")
        self.assertEqual((b["delivered"], b["role_days"], b["A"] + b["B"], b["C"]), (len(want), 1, n_ab, len(want) - n_ab))
        self.assertEqual((b["costed"], b["cold_wakes"], b["cold_cost_eq"]), (len(want), 1, 1e6))
        self.assertEqual((b["incarnations"], b["fresh_measured"], b["fresh_tokens"]), (1, 1, 60000.0))
        self.assertEqual(b["unproductive_causes"]["board"], 3)
        b["startdocs"] = {"docs": 2, "over_cap": 1}
        rows = [ef.shoal_day("s1", DAY, None, set(), [], now=0, wakes=b),
                ef.shoal_day("s1", "2026-11-29", None, set(), [], now=0, wakes=dict(b, delivered=0, A=0, B=0, C=0,
                                                                                    unproductive_causes={}))]
        x = rows[0]["ratios"]
        self.assertEqual(x["wakes_per_role_day"], len(want))
        self.assertEqual(x["unproductive_wakes_per_role_day"], n_ab)
        self.assertEqual(x["cold_wake_cost_m_per_role_day"], 1.0)
        self.assertEqual((x["fresh_first_turn_k"], x["startdocs_over_cap"]), (60.0, 1))
        up = ef.rollup(rows, [DAY, "2026-11-29"])
        r = up["shoals"]["s1"]["ratios"]
        self.assertEqual(r["wakes_per_role_day"], round(len(want) / 2, 3), "two role-days")
        doc = er.review(rows, DAY)
        self.assertEqual(doc["tables"]["shoal:s1"]["unproductive_wakes_per_role_day"]["current"], round(n_ab / 2, 3))
        md = er.render(doc)
        self.assertIn("| unproductive_wakes_per_role_day |", md)
        self.assertIn("## Unproductive wakes by cause (current window)", md)
        self.assertIn("| s1 | board | 3 |", md)
        # a harness with no reader is uncosted, never free
        with patch.dict(we.COLD_READERS, {}, clear=True):
            b2 = we.day_block(evs, DAY, {"r": "codex"})
        self.assertEqual((b2["costed"], b2["uncosted"]), (0, len(want)))
        self.assertIsNone(we.ratios(we.rollup([b2]))["cold_wake_cost_m_per_role_day"])


if __name__ == "__main__":
    unittest.main()
