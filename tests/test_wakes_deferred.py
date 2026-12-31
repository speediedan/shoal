#!/usr/bin/env python3
"""Wakes held for a Claude session's own background work (found 2026-12-06: a role got no wake for 9 h, an operator's
request among them, while its watcher logged `delivered via deferred (background work in flight)` every 2 minutes; it had
started no background task, only published an Artifact page, whose watch Claude Code counts in flight).

Covers the artifact watch left out of the work in flight (backends.in_flight) and nothing else with it, the delivery once
every listed task is proven over (work_is_over) and never before, the watcher's record and log of an episode
(ledger_watch.note_deferral), and health's `wakes-deferred` finding and its one page. Synthetic throughout: a scratch
ledger, a fake agents row, scratch task files; no harness CLI is run and nothing is stopped.

The artifact-watch state is built from how Claude Code 2.1.332 writes it (`artifact_watch` in `kinds`, the watch in both
`tasks` and `drainableMonitors`, no `fan` entry), not copied from a job's state file: the session's own was pruned before
it could be read."""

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
import time
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
SCRATCH = tempfile.TemporaryDirectory()  # run on its own, nothing of the host's: not its config, its telemetry or its roster
for k, v in (("SHOAL_CONFIG", "host.toml"), ("SHOAL_DATA_ROOT", "data")):
    os.environ.setdefault(k, os.path.join(SCRATCH.name, v))
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import accounts  # noqa: E402
import backends  # noqa: E402
import config  # noqa: E402
import health  # noqa: E402
import ledger_watch as lw  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

SESSION = "c0ffee11-2222-4333-8444-555566667777"
HELD = "deferred (background work in flight)"
WATCH = {"tasks": 1, "queued": 0, "kinds": ["artifact_watch"], "drainableMonitors": 1}
OLD = backends.QUEUED_STALE_S + 60


def ago(m):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")


def shell(tid, label="bash suite.sh", **kw):
    return dict({"id": tid, "kind": "shell", "label": label, "startedAt": (time.time() - 5 * 3600) * 1000}, **kw)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.sid = f"wakes-deferred-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.role = Role(slug="r", ecosystem="claude", title="r", doc="/x/r.md", fill="assigned", session=SESSION)
        self.spec = self.spec_with()
        self.spec_path = os.path.join(self.root, "spec.json")
        self.spec.save(self.spec_path)
        self.led = Ledger(self.sid, root=self.root, sync=False)
        # Claude's task files: <tmp root>/<cwd>/<session>/tasks/<id>.output
        self.tasks = os.path.join(self.root, "claude-tmp", "-work", SESSION, "tasks")
        os.makedirs(self.tasks)
        self.writers, self.shells = set(), None
        for p in (patch.dict(os.environ, {}),
                  patch.object(backends, "claude_tmp_root", lambda: os.path.join(self.root, "claude-tmp")),
                  patch.object(backends, "task_writers", lambda dirs: set(self.writers)),
                  patch.object(backends, "live_task_commands", lambda pid: self.shells)):
            p.start()
            self.addCleanup(p.stop)

    def spec_with(self, **h):
        return ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[self.role], features={"health": h},
                         ledger={"repo": "example.invalid/x.git", "dir": self.root})

    def row(self, fl, fan=(), age_s=0.0, pid=os.getpid()):
        r = {"id": SESSION[:8], "sessionId": SESSION, "pid": pid, "tempo": "idle", "inFlight": fl, "fan": list(fan),
             "age_s": age_s}
        os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [r], "opencode": {}})
        return r

    def deliver(self, *a):
        self.row(*a)
        return backends.get("claude").deliver(self.spec, self.role, SESSION, "w")

    def output(self, tid):
        Path(self.tasks, f"{tid}.output").touch()

    def agent(self, tid, finished):
        j = os.path.join(self.root, f"agent-{tid}.jsonl")
        Path(j).touch()
        Path(j[:-len(".jsonl")] + ".meta.json").write_text(
            json.dumps({"finished": True} if finished else {"description": "x"}))
        os.symlink(j, os.path.join(self.tasks, f"{tid}.output"))


class ArtifactWatch(Fixture):
    def test_it_is_not_work_in_flight(self):
        self.assertEqual(self.deliver(WATCH), "stop+resume (fake)")
        r = self.row(WATCH)
        st = health.claude_job_state(r)
        self.assertFalse(backends.work_in_flight(st))
        self.assertEqual(backends.live_tasks(r, st)["total"], 0, "a seat does not read working on it")
        with patch.object(health, "_CLAUDE_ROWS", [r]):
            self.assertEqual(health.claude_background(self.role), 0)

    def test_everything_else_still_counts(self):
        both = {"tasks": 2, "queued": 0, "kinds": ["local_bash", "artifact_watch"], "drainableMonitors": 1}
        self.assertEqual(backends.in_flight({"inFlight": both})["tasks"], 1)
        self.assertEqual(self.deliver(both, [shell("b1")]), HELD, "a suite beside the watch")
        wait = shell("b1", f"shoal job wait --shoal {self.sid} --slug r --name t1")
        self.assertEqual(self.deliver(both, [wait]), "stop+resume (fake)", "its own waiter beside the watch")
        self.assertEqual(self.deliver(dict(WATCH, queued=1)), HELD, "a fresh queued count")
        for kinds in (["monitor"], ["session_cron"], ["monitor_ws"], ["some_new_kind"]):
            self.assertEqual(self.deliver({"tasks": 1, "queued": 0, "kinds": kinds}), HELD, kinds)
        self.assertEqual(self.deliver(dict(WATCH, kinds=["artifact_watch", "session_cron"], tasks=2)), HELD)
        self.assertEqual(self.deliver(dict(WATCH, drainableMonitors=0)), HELD, "a watch Claude would not carry over")
        self.assertEqual(self.deliver(dict(WATCH, kinds=["monitor"])), HELD, "the count alone names no artifact watch")

    def test_odd_states(self):
        for st in (None, {}, {"inFlight": None}, {"inFlight": "x"}, {"inFlight": []}):
            self.assertEqual(backends.in_flight(st), {}, st)
        odd = dict(WATCH, drainableMonitors="many")
        self.assertEqual(backends.in_flight({"inFlight": odd}), odd)


class ProvenOver(Fixture):
    ONE = {"tasks": 1, "queued": 0, "kinds": ["local_bash"], "drainableMonitors": 0}

    def test_delivered_once_nothing_listed_is_alive(self):
        self.output("b1")
        self.assertEqual(self.deliver(self.ONE, [shell("b1")], OLD), "stop+resume (fake)")
        self.agent("a1", True)
        two = {"tasks": 2, "queued": 0, "kinds": ["local_bash", "local_agent"]}
        self.assertEqual(self.deliver(two, [shell("b1"), {"id": "a1", "kind": "agent", "label": "x"}], OLD),
                         "stop+resume (fake)")

    def test_live_or_unknown_work_is_never_stopped(self):
        self.assertEqual(self.deliver(self.ONE, [shell("b1")], OLD), HELD, "no output file: nothing says it ended")
        self.output("b1")
        self.assertEqual(self.deliver(self.ONE, [shell("b1")], 60), HELD, "just written: the end is Claude's to report")
        self.assertEqual(self.deliver(self.ONE, [], OLD), HELD, "not itemised")
        self.assertEqual(self.deliver(dict(self.ONE, tasks=2), [shell("b1")], OLD), HELD, "a task the list does not name")
        self.assertEqual(self.deliver(dict(self.ONE, queued=1), [shell("b1")], OLD), HELD, "one queued")
        self.assertEqual(self.deliver(dict(self.ONE, kinds=["monitor"]), [shell("b1", kind="monitor")], OLD), HELD)
        self.writers = {"b1"}
        self.assertEqual(self.deliver(self.ONE, [shell("b1")], OLD), HELD, "a process holds its output")
        self.writers, self.shells = set(), []
        self.assertEqual(self.deliver(self.ONE, [shell("b1")], OLD), HELD, "a shell still runs under the worker")
        self.shells = None
        self.assertEqual(self.deliver(self.ONE, [shell("b1")], OLD, 999999999), HELD, "a worker this host cannot see")
        self.agent("a1", False)
        self.assertEqual(self.deliver(dict(self.ONE, kinds=["local_agent"], tasks=2),
                                      [shell("b1"), {"id": "a1", "kind": "agent", "label": "x"}], OLD),
                         "deferred (mid-turn)", "a subagent that runs")

    def test_the_session_is_told_its_tasks_had_ended(self):
        self.output("b1")
        r = self.row(self.ONE, [shell("b1")], OLD)
        b, stopped, sent = backends.ClaudeBackend(), [], []
        with patch.object(backends, "fake_sessions", lambda: None), patch.object(backends, "RESUME_SETTLE_S", 0), \
                patch.object(b, "_row", lambda *a, **k: dict(r, pid=None) if stopped else dict(r)), \
                patch.object(b, "stop", lambda job: stopped.append(job)), \
                patch.object(b, "_resume", lambda row, s, text, *a, **k: sent.append(text) or "resume"), \
                patch.object(health, "claude_prompt_open", lambda *a: False):
            self.assertEqual(b.deliver(self.spec, self.role, SESSION, "WAKE"), "stop+resume")
        self.assertEqual((stopped, sent), ([SESSION[:8]], [backends.WORK_OVER_NOTE + "WAKE"]))


class OutlivedItsWorker(Fixture):
    """A background shell that survived the stop for an earlier wake: Claude Code still counts it, and none of it runs
    under the new worker (2026-12-17). Real processes, found by the output file they hold open."""
    ONE = {"tasks": 1, "queued": 0, "kinds": ["local_bash"], "drainableMonitors": 0}

    def start(self, tid, script, runs):
        """Start it and wait until `runs` is what it runs (not the shell before its exec)."""
        with open(os.path.join(self.tasks, f"{tid}.output"), "w") as out:
            p = subprocess.Popen(["bash", "-c", script], stdout=out, stderr=out, start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(os.killpg, p.pid, 9)  # not reaped before this, so the group is there
        until = time.time() + 10
        while time.time() < until and backends.orphan_task_commands([self.tasks]).get(tid) != [runs]:
            time.sleep(0.05)
        self.assertEqual(backends.orphan_task_commands([self.tasks]), {tid: [runs]})

    def test_a_polling_script_holds_no_wake(self):
        self.start("b1", "bash -c 'for k in 1 2; do sleep 30; done; echo NONE'; exit 1", "sleep 30")
        poll = shell("b1", "bash /x/wait_plain.sh")
        self.assertEqual(self.deliver(self.ONE, [poll]), "stop+resume (fake)")
        self.assertEqual(self.deliver(self.ONE, []), "stop+resume (fake)", "Claude's list need not name it")
        self.assertEqual(self.deliver(dict(self.ONE, tasks=2), [poll]), HELD, "a task no process accounts for")
        self.assertEqual(self.deliver(dict(self.ONE, tasks=2), [poll, shell("b2")]), HELD)
        self.assertEqual(self.deliver(dict(self.ONE, queued=1), [poll]), HELD, "one queued")
        self.assertEqual(self.deliver(dict(self.ONE, kinds=["local_bash", "monitor"]), [poll]), HELD)
        self.shells = ["python3 train.py"]
        self.assertEqual(self.deliver(self.ONE, [poll]), HELD, "work under the worker decides")

    def test_real_work_still_holds_it(self):
        self.start("b1", "exec -a 'python3 train.py' sleep 30", "python3 train.py 30")
        self.assertEqual(self.deliver(self.ONE, [shell("b1")]), HELD)

    def test_another_roles_job_wait_holds_no_wake(self):
        wait = f"shoal job wait --shoal {self.sid} --slug other --name t1"
        self.start("b1", f"exec -a '{wait}' sleep 30", f"{wait} 30")
        self.assertEqual(self.deliver(self.ONE, [shell("b1")]), "stop+resume (fake)")

    def test_a_loop_that_polls_another_host_holds_no_wake(self):
        poll = "ssh far until grep -q DONE /x/a.log; do sleep 5; done; tail -3 /x/a.log"
        self.start("b1", f"exec -a '{poll}' sleep 30", f"{poll} 30")
        self.assertEqual(self.deliver(self.ONE, [shell("b1", "ssh far '..'")]), "stop+resume (fake)")

    def test_a_remote_command_that_works_still_holds_it(self):
        run = "ssh far until grep -q DONE /x/a.log; do sleep 5; done; bash /x/next.sh"
        self.start("b1", f"exec -a '{run}' sleep 30", f"{run} 30")
        self.assertEqual(self.deliver(self.ONE, [shell("b1", "ssh far '..'")]), HELD)


class RemoteWaits(unittest.TestCase):
    def check(self, want, scripts):
        for s in scripts:
            self.assertEqual(backends.remote_waits(f"ssh far {s}"), want, s)

    def test_a_script_that_waits_and_reads(self):
        self.check(True, (
            "until grep -qE \"DONE|rror:\" $J; do sleep 5; done; grep -v null $J | tail -n 8; date -u +%T",
            "J=/x/a.log; while systemctl --user is-active --quiet u.service; do sleep 15; done; tail -30 $J",
            "for i in $(seq 1 60); do [ $(grep -c \"^A\\|B\" $L) -ge 2 ] && break; sleep 4; done; cat $L 2>/dev/null",
            "L=$(ls -t /x/*.log | head -1); until [ -s $L ]; do sleep 1; done\ncut -c1-9 $L 2>&1",
            "if ! grep -q A f; then sleep 3; fi; n=$(wc -l < f); echo $n",
            "sleep 5; echo \"=== $n ended $(date -u +%H:%M:%SZ)\"; tail -n 1 $E/$n.wait",  # it held wakes on 2026-12-31
            "until [ \"$(tail -n 1 \"$f\")\" = DONE ]; do sleep 5; done", "sleep 5; echo \"a $(date) b $(cat $(ls))\"",
            "tail -n 3 -f /x/a.log", "tail --follow /x/a.log | grep -m1 DONE",
            "export PATH=$PATH:$HOME/bin; shoal job wait --shoal s --slug r --name a & shoal job wait --shoal s --slug o --name b & wait",
            "cd /tmp && python3 /r/shoal/cli.py job wait --shoal s --slug r --name a 2>&1 | tail -3"))
        for opts in ("-o BatchMode=yes -o ServerAliveInterval=30", "-q -p 22", "-oBatchMode=yes"):
            self.assertTrue(backends.remote_waits(f"/usr/bin/ssh {opts} far sleep 5"), opts)

    def test_anything_else_is_work(self):
        self.check(False, (
            "", "tail -5 /x/a.log", "grep -r x /big",  # it reads, and waits for nothing
            "sleep 5; bash run.sh", "sleep 5; python3 -c \"print(1)\"", "sleep 5 && ./go", "sleep 5; $CMD",
            "sleep 5; python3 x.py 'shoal job wait '", "timeout 9 sleep 5",
            "sleep 5; echo x > /x/f", "sleep 5; echo x >> f", "sleep 5; date &> f", "sleep 5; cat f | tee g",
            "sleep 5; sed -i s/a/b/ f", "sleep 5; sort -o f f", "sleep 5; find /x -delete", "sleep 5; awk 1 f",
            "sleep 5; systemctl --user stop u.service", "sleep 5; systemctl restart u", "sleep 5; systemctl",
            "sleep $(rm f)", "for i in $(rm f); do sleep 1; done", "sleep 5; echo \"$(rm f)\"", "sleep 5; echo `rm f`",
            "sleep 5; echo \"a $(date) b $(python3 x.py)\"", "sleep 5; echo \"$(echo \"a\"; rm \"f\")\"", "sleep 5; echo \"$(rm\"\" f)\"",
            "sleep 5; echo \"$(cat $(rm f))\"", "sleep 5; echo \"$(echo ')'; rm f)\"", "sleep 5; echo \"$(date > f)\"",
            "sleep 5; echo \"$(cat `ls`)\"", "sleep 5; echo \"$(date\"",
            "sleep 5; cat <(rm f)", "sleep 5; cat << E\nrm f\nE", "sleep 5\nrm f", "sleep 5; (rm f)", "sleep 5; X=1 rm f",
            "case x in y) sleep 5;; esac", "f() { sleep 5; }; f", "sleep 5; echo 'open", "sleep $(date"))
        for cmd in ("ssh", "ssh far", "ssh -q", "sleep 5", "bash -c 'sleep 5'", "ssh -o"):
            self.assertFalse(backends.remote_waits(cmd), cmd)


class WatcherEpisode(Fixture):
    def setUp(self):
        super().setUp()
        self.sc = os.path.join(self.root, "watch.state")
        self.emitted = []

    def ticks(self, outcomes, session=SESSION):
        """One tick per outcome (None: the session is mid-turn, so nothing is tried); (log, sidecar)."""
        left = list(outcomes)

        def sleep(_s):
            if not left:
                raise StopIteration

        def hold(*a, **k):
            if left[0] is None:
                left.pop(0)
                return "busy"
            return ""
        ap = argparse.ArgumentParser()
        lw.add_parser(ap.add_subparsers(dest="cmd"))
        args = ap.parse_args(["ledger-watch", "--shoal", self.sid, "--spec", self.spec_path, "--slug", "r", "--wake",
                              "direct", "--session", session, "--interval", "0", "--no-sync", "--no-board",
                              "--sidecar", self.sc, "--ledger-dir", self.root])
        out = io.StringIO()
        with patch.object(lw, "hold_reason", hold), patch.object(lw, "claude_deliver", lambda *a, **k: left.pop(0)), \
                patch.object(lw, "emit_wake", lambda *a, kind="ledger-wake", **k: self.emitted.append(kind)), \
                patch.object(lw, "code_stamp", lambda: 0.0), patch.object(lw, "_limit_until", lambda *a, **k: ""), \
                patch.object(lw, "time", types.SimpleNamespace(sleep=sleep, time=time.time)), \
                contextlib.redirect_stdout(out), contextlib.suppress(StopIteration):
            lw.cmd_ledger_watch(args)
        return out.getvalue(), lw.load_sidecar(self.sc)

    def say(self, text="run the second sweep"):
        return self.led.append("user", "msg", _commit=False, to="r", text=text, kind="info", wake=True)

    def record(self, **kw):
        lw.save_sidecar(self.sc, dict(lw.load_sidecar(self.sc), **kw))

    def test_a_full_list_drops_the_oldest_and_never_what_still_counts(self):
        cap = lw.DELIVERED_CAP
        old = ",".join(f"e{i}" for i in range(cap))
        self.assertEqual(lw.told_list(old, ["n1", "n2"], set()).split(","), [f"e{i}" for i in range(2, cap)] + ["n1", "n2"])
        got = lw.told_list(old, ["n1", "n2"], {"e0", "n1", "never told"}).split(",")
        self.assertEqual((got[:2], len(got)), (["e0", "e2"], cap + 1), "e0 is still actionable; what was not told is not added")
        self.assertEqual(lw.told_list("", ["a", "a"], set()), "a")

    def test_an_old_event_does_not_wake_again_when_the_list_is_full(self):
        ev = self.say()
        self.record(delivered=",".join([ev["id"]] + [f"e{i}" for i in range(lw.DELIVERED_CAP - 1)]))
        for n in range(3):  # each wake pushes one id out: the oldest is the one that still counts
            self.say(f"next {n}")
            out, sc = self.ticks(["stop+resume"])
            self.assertIn("delivered via stop+resume", out)
            self.assertIn(ev["id"], sc["delivered"].split(","))
        acts = lw.actionable(View(self.led, self.spec), "r", self.spec.role("r"), self.spec, board=False)
        self.assertEqual({i for i, _ in acts} - set(sc["delivered"].split(",")), set(), "nothing is new to the next tick")

    def test_a_withdrawal_wakes_the_role_it_was_made_to(self):
        self.spec.features["workwake"] = True  # its active item is then the queue's
        self.led.append("r", "queue", _commit=False, version=1, active="repo#1:fix", next=[], status="busy", reason="x")
        made = {to: self.led.append("user", "withdraw", _commit=False, item="repo#1", to=to, reason="role removed")
                for to in ("other", "r", "*")}
        got = dict(lw.actionable(View(self.led, self.spec), "r", self.spec.role("r"), self.spec, board=False))
        self.assertEqual({to for to, e in made.items() if e["id"] in got}, {"r", "*"})
        self.assertIn(f"by user at {made['r']['ts']}: role removed", got[made["r"]["id"]])

    def test_logged_once_as_held_then_summarised(self):
        self.say()
        out, sc = self.ticks([HELD] * 5)
        self.assertEqual(out.count("HELD, not delivered: 1 event(s) wait (background work in flight)"), 1, out)
        self.assertNotIn("delivered via", out)
        self.assertEqual((sc["deferred_tries"], sc["deferred_events"], sc["delivered"]), ("5", "1", ""))
        self.assertNotIn("last_wake", sc, "nothing was delivered")
        self.assertEqual(self.emitted, ["wake-deferred"])
        self.record(deferred_said=ago(61), deferred_since=ago(61), deferred_work_since=ago(61))
        out, sc = self.ticks([HELD] * 3)
        self.assertEqual(out.count("HELD, not delivered"), 1, out)
        self.assertIn(f"STILL HELD, not delivered: 1 event(s) wait (background work in flight) since "
                      f"{sc['deferred_since']}, 6 tries", out)
        out, sc = self.ticks(["stop+resume"])
        self.assertIn("delivered via stop+resume", out)
        self.assertIn("hold ended (delivered): background work in flight, since ", out)
        self.assertFalse([k for k in sc if k.startswith("deferred")], sc)
        self.assertTrue(sc["last_wake"])
        was = ago(300)
        self.record(last_wake=was)
        self.say("another")
        self.assertEqual(self.ticks([HELD])[1]["last_wake"], was, "a deferral is no wake")
        self.assertEqual(self.emitted, ["wake-deferred", "ledger-wake", "wake-deferred"])

    def test_the_line_names_what_holds_it(self):
        self.say()
        self.row({"tasks": 1, "queued": 0, "kinds": ["local_bash"]}, [shell("b1", "bash wait_for_it.sh")])
        out = self.ticks([HELD])[0]
        self.assertIn("tried again every tick; Claude lists 1 task(s) (local_bash): shell \"bash wait_for_it.sh\" 300 min",
                      out)
        self.say("another")
        self.assertNotIn("Claude lists", self.ticks(["deferred (mid-turn)"])[0], "only for background work")

    def test_a_turn_keeps_the_episode_and_another_session_ends_it(self):
        self.say()
        self.ticks([HELD])
        since = ago(90)
        self.record(deferred_work_since=since, deferred_since=since)
        sc = self.ticks([None])[1]
        self.assertEqual(lw.current_deferral(sc, True), {}, "mid-turn: not held for background work now")
        out, sc = self.ticks([HELD])
        self.assertNotIn("HELD", out, "the same episode, said already")
        self.assertEqual(lw.current_deferral(sc, True), {"since": since, "events": 1, "tries": 2})
        self.assertEqual(lw.current_deferral(sc, False), {}, "a dead watcher holds nothing")
        sc = self.ticks(["deferred (mid-turn)"])[1]
        self.assertEqual(lw.current_deferral(sc, True), {}, "another reason")
        # a restart replaced the session: the spec binds the new one before it arms its watcher
        # (a watcher bound to a session the spec no longer binds is refused as superseded)
        self.role.session = "dead0000-2222-4333-8444-555566667777"
        self.spec.save(self.spec_path)
        sc = self.ticks([HELD], session="dead0000-2222-4333-8444-555566667777")[1]
        self.assertGreater(sc["deferred_work_since"], since, "a new session starts its own")
        self.assertEqual(sc["deferred_tries"], "1")


class Finding(Fixture):
    def side(self, m=75):
        return {"pid": str(os.getpid()), "session_id": SESSION, "deferred_since": ago(m), "deferred_work_since": ago(m),
                "deferred_work": "1", "deferred_why": "background work in flight", "deferred_events": "3",
                "deferred_tries": "37"}

    def found(self, sc, spec=None, alive=True):
        return health.wakes_deferred(spec or self.spec, self.role, lw.current_deferral(sc, alive))

    def test_past_the_threshold_it_names_what_is_listed(self):
        self.output("b1")
        self.writers = {"b1"}
        self.row({"tasks": 2, "queued": 0, "kinds": ["local_bash", "monitor"]},
                 [shell("b1", "bash  run_suite.sh\n --all " + "x" * 80), shell("m1", "a log" + "y" * 80, kind="monitor"),
                  shell("b0", "done", doneAt=1), {"id": "todo:1", "kind": "todo", "label": "later"}])
        c = self.found(self.side())
        self.assertEqual((c["slug"], c["condition"]), ("r", "wakes-deferred"))
        self.assertIn("held 3 event(s) for 75 min, undelivered", c["detail"])
        self.assertIn("Claude lists 2 task(s) (local_bash, monitor): shell \"bash run_suite.sh --all xxx", c["detail"])
        self.assertIn("300 min, running; monitor \"a logyyy", c["detail"])
        self.assertIn("300 min, not verified.", c["detail"])
        self.assertLess(len(f"a-role-with-a-long-name: {c['detail']}"), 500, "a page keeps 500 characters")
        self.assertIsNone(self.found(self.side(m=55)), "inside the threshold")
        self.assertIsNone(self.found(self.side(), alive=False))
        self.assertIsNone(self.found(self.side(), self.spec_with(deferred_work_min=120)), "the config key sets it")
        self.assertIsNotNone(self.found(self.side(m=20), self.spec_with(deferred_work_min=15)))
        self.assertEqual(health.deferred_work_min(self.spec_with(deferred_work_min="x")), 60)
        self.row({"tasks": 1, "queued": 0, "kinds": ["monitor_ws"]})
        self.assertIn("Claude lists 1 task(s) (monitor_ws), none itemised.", self.found(self.side())["detail"])
        os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [], "opencode": {}})
        self.assertIn("unknown (its session is not listed)", self.found(self.side())["detail"])

    def test_evaluate_raises_it_and_it_pages_once_an_episode(self):
        self.row({"tasks": 1, "queued": 0, "kinds": ["local_bash"]}, [shell("b1")])
        for c in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"]):
            subprocess.run(["git", "-C", self.root, *c], check=True, capture_output=True)
        self.spec = self.spec_with(context_snapshot=False)
        self.led.append("r", "queue", _commit=False, version=1, active="", next=[], status="wait", session=SESSION)
        side = {"r": self.side()}
        pages, seats = [], []
        real = health.evaluate

        def run():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                health.run(self.spec, "a", dry_run=False, spec_path=self.spec_path)
            return out.getvalue()
        with patch.object(health, "watcher_alive", lambda sid, slug: (slug in side, dict(side.get(slug, {})))), \
                patch.object(health, "page_user", lambda s, text, st, d=False, **kw: pages.append(text) or "page"), \
                patch.object(health, "tell_seat", lambda label, text: seats.append(label) or "woken: deliver"), \
                patch.object(health, "claude_busy", lambda: {}), patch.object(accounts, "refresh_readings", lambda: None), \
                patch.object(health, "stale_worker_upkeep", lambda *a, **k: None), \
                patch.object(health, "balance_observe", lambda *a, **k: None), \
                patch.object(health, "harness_checks", lambda *a: []), patch.object(health, "host_beats", lambda *a: []), \
                patch.object(health, "claude_daemon_checks", lambda *a: []), \
                patch.object(health, "evaluate",
                             lambda s, v, b: [c for c in real(s, v, b) if c["condition"] == "wakes-deferred"]):
            self.assertIn("r wakes-deferred step1:page -> page", run())
            self.assertEqual(len(pages), 1)
            self.assertTrue(pages[0].startswith("r: its watcher has held 3 event(s) for 75 min"), pages)
            self.assertNotIn("wakes-deferred step", run(), "once an episode")
            side["r"].pop("deferred_work")  # a turn: the condition lapses, and its ladder with it
            run()
            side["r"]["deferred_work"] = "1"
            self.assertNotIn("wakes-deferred step", run(), "the same episode after a turn")
            self.assertEqual((len(pages), seats), (1, []))
            # offline, a new episode: the seats `offline on --proxy` recorded, not the maintainer
            self.led.append("user", "system", _commit=False, mode="user-offline", state="on",
                            proxy=[{"label": "ops", "host": config.server()}])
            side["r"] = self.side(m=80)
            self.assertIn("r wakes-deferred step1:page -> page seat(s) ops: mailed; woken: deliver", run())
            run()
            self.assertEqual((len(pages), seats), (1, ["ops"]))
        self.assertIn("wakes-deferred", health.HOLD_EXEMPT)


if __name__ == "__main__":
    unittest.main()
