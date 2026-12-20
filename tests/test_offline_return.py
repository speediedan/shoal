#!/usr/bin/env python3
"""The maintainer's return is quick (shoal/offline_return.py): `offline off` records every shoal first, in one push, and
returns while slow wakes go on in a detached process that says how they went; a role's watcher delivers a return wake
between its ticks; and a host resumes a few sessions at a time.

Measured 2026-12-06: the app's `offline off` took 26.5 s for two shoals, one after the other, and the wakes then sat in
their request files until each watcher's 120 s tick (a median of about 100 s from the record to the role).

Synthetic: two scratch shoals in a scratch clone with a bare remote, fake wakes that take time, no session, no network."""

import selftest_env  # noqa: F401
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "telemetry"), str(PACKAGE / "ui")]
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import backends  # noqa: E402
import handoff_flow  # noqa: E402
import ledger  # noqa: E402
import ledger_watch as lw  # noqa: E402
import offline_return as ret  # noqa: E402
import ui_actions  # noqa: E402
import worker  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

WAKE_S = 4.0  # longer than the command takes on a busy host


def git(*a, cwd=None):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = str(self.tmp / "clone")
        git("init", "-q", "--bare", "-b", "main", str(self.tmp / "remote.git"))
        git("clone", "-q", str(self.tmp / "remote.git"), self.root)
        git("checkout", "-q", "-b", "main", cwd=self.root)
        git("config", "user.name", "t", cwd=self.root)
        git("config", "user.email", "t@example.invalid", cwd=self.root)
        stamp = f"{os.getpid()}-{time.time_ns()}"
        self.sids = [f"ret-a-{stamp}", f"ret-b-{stamp}"]
        self.paths = {}
        for sid in self.sids:
            self.addCleanup(shutil.rmtree, state_dir(sid), True)
            spec = ShoalSpec(sid=sid, dir=self.root, incarnation=1, features={"workwake": True},
                             roles=[Role(slug=s, ecosystem="claude", title=s, doc=f"/x/{s}.md", fill="assigned",
                                         session=f"{s}-0000") for s in ("r1", "r2")],
                             ledger={"repo": str(self.tmp / "remote.git"), "dir": self.root})
            led = Ledger(sid, root=self.root, sync=False)
            led.init()
            self.paths[sid] = os.path.join(self.root, "shoals", sid, "shoal.json")
            spec.save(self.paths[sid])
            led.append("user", "system", mode="user-offline", state="on", proxy=[{"label": "ops", "host": "host-a"}])
            for s in ("r1", "r2"):
                led.append(s, "queue", version=1, next=[], asks=[f"a decision for {s}"])
        git("add", "-A", cwd=self.root)
        git("commit", "-q", "-m", "specs", cwd=self.root)
        git("push", "-q", "-u", "origin", "main", cwd=self.root)
        self.tele = self.tmp / "data"
        self.env = {"SHOAL_RESUME_SLOTS": str(self.tmp / "slots"), "SHOAL_DATA_ROOT": str(self.tele),
                    "SHOAL_SERVER": "host-a"}
        import shoal_telemetry
        for p in (patch.dict(os.environ, self.env), patch.object(worker, "offline_defaults", lambda a: None),
                  patch.object(worker.config, "operator_seats", return_value=[]),
                  patch.object(worker.config, "server", return_value="host-a"),
                  patch.object(shoal_telemetry, "SHOAL_DATA_ROOT", str(self.tele)),
                  patch.object(worker, "find_spec", side_effect=lambda sid, spec="": spec or self.paths[sid])):
            p.start()
            self.addCleanup(p.stop)

    def args(self, *argv):
        ap = argparse.ArgumentParser()
        worker.add_parsers(ap.add_subparsers(dest="cmd"))
        return ap.parse_args(["offline", *argv])

    def offline(self, *argv):
        out, t = io.StringIO(), time.monotonic()
        with contextlib.redirect_stdout(out):
            rc = worker.cmd_offline(self.args(*argv))
        return rc, out.getvalue(), time.monotonic() - t

    def events(self, sid, reload=True):
        return Ledger(sid, root=self.root, sync=False).events(reload)

    def telemetry(self, sid):
        return [json.loads(x) for p in (self.tele / sid / "telemetry").glob("*.jsonl") for x in p.read_text().splitlines()]


class DetachedReturn(Scratch):
    """The command against wakes of WAKE_S each, in a real detached process."""

    def spawner(self, fail=""):
        """backends.spawn_detached as this checkout's CLI with fake wakes: each logs what the ledger said when it ran."""
        script = self.tmp / "deliver.py"
        script.write_text(f"""
import json, sys, time
sys.path[:0] = {[str(PACKAGE), str(PACKAGE / 'telemetry'), str(PACKAGE / 'ui')]!r}
import handoff_flow, health, offline_return, shoal_telemetry
from ledger import Ledger
def note(*a):
    with open({str(self.tmp / 'wakes')!r}, "a") as fh:
        fh.write(json.dumps(a) + "\\n")
def wake(spec, slug, reason, condition="", dry_run=False, banner=None):
    on = [e["state"] for s in {self.sids!r} for e in Ledger(s, root={self.root!r}, sync=False).events()
          if e.get("mode") == "user-offline"]
    note("wake", spec.sid, slug, condition, on.count("off"))
    time.sleep({WAKE_S})
    if slug == {fail!r}:
        raise RuntimeError("adapter broke")
    return "stop+resume"
health.request_wake = wake
handoff_flow.wake_seat = lambda label, text, dry_run=False: note("seat", label, text) or "woken: stop+resume"
raise SystemExit(offline_return.run_file(sys.argv[sys.argv.index("--deliver") + 1]))
""")
        self.children = []

        def spawn(argv, **kw):
            p = subprocess.Popen([sys.executable, str(script), *argv[2:]], start_new_session=True, **kw)
            self.children.append(p)
            self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
            return p
        return patch.object(backends, "spawn_detached", side_effect=spawn)

    def wakes(self):
        p = self.tmp / "wakes"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_the_command_returns_before_slow_wakes_and_status_says_how_they_went(self):
        pushes = []
        real = ledger.sync_push
        with self.spawner(), patch.object(worker, "sync_push", side_effect=lambda r: pushes.append(r) or real(r)):
            rc, out, took = self.offline("off", "--shoal", ",".join(self.sids))
            _rc, going, _ = self.offline("status", "--shoal", self.sids[0])
        self.assertEqual(rc, 0, out)
        self.assertLess(took, WAKE_S, f"the command waited for a wake ({took:.1f}s)")
        self.assertEqual(len(pushes), 1, "one clone, one push, however many shoals")
        for sid in self.sids:
            self.assertIn(f"-- {sid}\nuser-offline off [", out)
            self.assertIsNone(View(Ledger(sid, root=self.root, sync=False)).user_offline())
            self.assertEqual([e["to"] for e in self.events(sid) if e.get("text") == worker.RETURN_MAIL], ["*"])
        self.assertEqual(out.count("recorded: you are online"), 2)
        self.assertEqual(out.count("2 recorded ask(s)"), 2, "every ask is listed while the wakes still run")
        self.assertIn("waking in the background: r1, r2, r1, r2, seat ops", out)
        self.assertIn(f"shoal offline status --shoal {','.join(self.sids)}", out)
        self.assertIn("still going", going)
        self.assertEqual(self.children[0].wait(timeout=30), 0)
        got = self.wakes()
        self.assertEqual(sorted(tuple(w[1:4]) for w in got if w[0] == "wake"),
                         sorted((sid, r, ret.RETURN_CONDITION) for sid in self.sids for r in ("r1", "r2")))
        self.assertEqual({w[4] for w in got if w[0] == "wake"}, {2}, "both shoals' records before any wake")
        seats = [w for w in got if w[0] == "seat"]
        self.assertEqual(len(seats), 1, "one message per seat")
        self.assertIn(", ".join(self.sids), seats[0][2])
        rc, out, _ = self.offline("status", "--shoal", ",".join(self.sids))
        self.assertEqual(rc, 0, out)
        for sid in self.sids:
            self.assertIn(f"{sid}: you are online since", out)
            self.assertIn(f"woke r1 ({sid}): stop+resume", out)
        self.assertEqual(out.count("none failed"), 2, out)
        self.assertIn("seat ops: woken: stop+resume", out)
        # the remote has the record: another host reads it
        self.assertEqual(ledger.unpushed(self.root), 0)
        # each stage's time, per shoal: what the person waited for, and what went on after
        for sid in self.sids:
            ev = {e["phase"]: e for e in self.telemetry(sid) if e.get("kind") == "offline-timing"}
            self.assertEqual(set(ev), {"command", "wakes"}, ev)
            self.assertLess(float(ev["command"]["total_s"]), WAKE_S)
            self.assertEqual([x.split(":")[0] for x in ev["command"]["stages"].split("+")],
                             ["load", "record", "push", "wakes", "list"])
            self.assertGreaterEqual(float(ev["wakes"]["total_s"]), WAKE_S)
            self.assertEqual((ev["wakes"]["failed"], ev["wakes"]["shoals"]), ("0", "2"))

    def test_a_failed_wake_is_mailed_and_shown_and_the_others_go_on(self):
        with self.spawner(fail="r1"):
            rc, out, _ = self.offline("off", "--shoal", self.sids[0], "--no-sync")
        self.assertEqual(rc, 0, "the exit code is the record's, as before")
        self.assertEqual(self.children[0].wait(timeout=30), 1)
        self.assertEqual(sorted(w[2] for w in self.wakes() if w[0] == "wake"), ["r1", "r2"])
        mail = [e for e in self.events(self.sids[0]) if e.get("type") == "msg" and e.get("to") == "user"]
        self.assertEqual(len(mail), 1, mail)
        self.assertIn("1 wake(s) of your return failed: r1: FAILED (adapter broke)", mail[0]["text"])
        _rc, out, _ = self.offline("status", "--shoal", self.sids[0], "--no-sync")
        self.assertIn("1 FAILED", out)
        self.assertIn("woke r2: stop+resume", out)

    def test_wait_keeps_the_wakes_in_the_command(self):
        import health

        def wake(spec, slug, *a):
            time.sleep(0.3)
            return "wake-file"
        with patch.object(backends, "spawn_detached", side_effect=AssertionError("nothing is detached")), \
                patch.object(health, "request_wake", side_effect=wake), \
                patch.object(handoff_flow, "wake_seat", return_value="woken: send"):
            rc, out, took = self.offline("off", "--shoal", self.sids[0], "--wait", "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertGreaterEqual(took, 0.3)
        self.assertIn("  woke r1: wake-file", out)
        self.assertIn("; woke ['r1', 'r2']", out)
        self.assertIn("  seat ops: woken: send", out)

    def test_a_process_that_cannot_start_leaves_the_wakes_to_the_command(self):
        import health
        with patch.object(backends, "spawn_detached", side_effect=OSError("no forks left")), \
                patch.object(health, "request_wake", return_value="wake-file"), \
                patch.object(handoff_flow, "wake_seat", return_value="woken: send"):
            rc, out, _ = self.offline("off", "--shoal", self.sids[0], "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertIn("could not go to the background (no forks left): waking from here", out)
        self.assertIn("  woke r2: wake-file", out)

    def test_one_bad_shoal_never_stops_the_rest(self):
        Path(self.paths[self.sids[0]]).write_text("{ not a spec")
        with self.spawner():
            rc, out, _ = self.offline("off", "--shoal", ",".join(self.sids), "--no-sync")
        self.assertEqual(rc, 1, "the exit code says one failed")
        self.assertIn(f"-- {self.sids[0]}\nERROR: ", out)
        self.assertIn(f"-- {self.sids[1]}\nuser-offline off [", out)
        self.assertEqual(self.children[0].wait(timeout=30), 0)
        self.assertEqual({w[1] for w in self.wakes() if w[0] == "wake"}, {self.sids[1]})

    def test_a_push_that_fails_asks_no_other_host_and_still_wakes_here(self):
        import health
        spec = ShoalSpec.load(self.paths[self.sids[0]])
        spec.roles[1].server = "host-b"
        spec.save(self.paths[self.sids[0]])
        with patch.object(worker, "sync_push", return_value=False), \
                patch.object(worker, "wakes_on_host", side_effect=AssertionError("host-b cannot read the record")), \
                patch.object(health, "request_wake", return_value="wake-file"), \
                patch.object(handoff_flow, "wake_seat", return_value="woken: send"):
            rc, out, _ = self.offline("off", "--shoal", self.sids[0], "--wait")
        self.assertEqual(rc, 0, out)
        self.assertIn("push pending (`shoal sync`): the record is not pushed, so host-b cannot read it yet", out)
        self.assertIn("  woke r1: wake-file", out)

    def test_dry_run_over_several_shoals_records_and_starts_nothing(self):
        before = {sid: len(self.events(sid)) for sid in self.sids}
        with patch.object(backends, "spawn_detached", side_effect=AssertionError("a dry run starts nothing")):
            rc, out, _ = self.offline("off", "--shoal", ",".join(self.sids), "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("[dry-run] user-offline off; would wake ['r1', 'r2']"), 2)
        self.assertEqual({sid: len(self.events(sid)) for sid in self.sids}, before)

    def test_the_apps_scoped_offline_is_one_command(self):
        a = types.SimpleNamespace(scope="all", shoal="", state="off", until="", note="", no_preview=True, role="")
        with patch.object(ui_actions, "scope_shoals", return_value=list(self.sids)), \
                patch.object(ui_actions, "_spec", side_effect=lambda sid: types.SimpleNamespace(sid=sid, roles=[])), \
                patch.object(ui_actions, "_sweep"), patch.object(ui_actions, "_progress_path", return_value=""), \
                patch.object(ui_actions, "_store", side_effect=lambda p: p):
            self.assertEqual(ui_actions.plan_scope("offline", a)["token"]["argvs"],
                             [["offline", "off", "--shoal", ",".join(self.sids)]])
            a.no_wake = True
            self.assertEqual(len(ui_actions.plan_scope("freeze", a)["token"]["argvs"]), 2)


class WatcherBetweenTicks(Scratch):
    """A watcher asleep for its 120 s tick."""

    def request(self, condition, ts):
        os.makedirs(state_dir(self.sids[0]), exist_ok=True)
        with open(os.path.join(state_dir(self.sids[0]), "wake-r1"), "a") as fh:
            fh.write(json.dumps({"ts": ts, "condition": condition, "text": "the maintainer is back"}) + "\n")

    def watch(self, during):
        """One watcher whose clock is its own: `during(slept)` runs at each sleep and raises StopIteration to end it.
        [(seconds slept, causes, timing)] per wake delivered, and how many pulls it made."""
        slept, woke, pulls = [0.0], [], []

        def sleep(s):
            slept[0] += s
            during(slept[0])
        args = argparse.ArgumentParser()
        lw.add_parser(args.add_subparsers(dest="cmd"))
        ns = args.parse_args(["ledger-watch", "--shoal", self.sids[0], "--spec", self.paths[self.sids[0]], "--slug", "r1",
                              "--wake", "direct", "--session", "r1-0000", "--no-board", "--no-sync", "--sidecar",
                              str(self.tmp / "sc")])
        with patch.object(lw, "hold_reason", lambda *a, **k: ""), patch.object(lw, "through_question", lambda *a: ""), \
                patch.object(lw, "claude_deliver", lambda *a, **k: "stop+resume"), \
                patch.object(lw, "code_stamp", lambda: 0.0), patch.object(lw, "_limit_until", lambda *a, **k: ""), \
                patch.object(Ledger, "pull", lambda s: pulls.append(1) or s.events(True) is not None), \
                patch.object(lw, "emit_wake", lambda *a, timing=None, **k: woke.append((slept[0], a[7], timing))), \
                patch.object(lw, "time", types.SimpleNamespace(sleep=sleep, time=time.time)), \
                patch("watch_scope.move", return_value=("kept", "x.scope")), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.suppress(StopIteration):
            lw.cmd_ledger_watch(ns)
        return woke, len(pulls)

    def test_a_return_wake_is_delivered_within_seconds_and_any_other_at_the_tick(self):
        done = set()

        def during(t):
            if t >= 10 and "other" not in done:
                done.add("other")
                self.request("starved", "2026-12-06T19:13:00Z")
            if t >= 130 and "back" not in done:
                done.add("back")
                self.request(ret.RETURN_CONDITION, "2026-12-06T19:15:00Z")
            if t > 600:
                raise StopIteration
        woke, pulls = self.watch(during)
        self.assertEqual([(c) for _, c, _ in woke], [["starved"], [ret.RETURN_CONDITION]])
        self.assertEqual(woke[0][0], 120.0, "an ordinary wake keeps the tick")
        self.assertLessEqual(woke[1][0], 130 + ret.WAKE_POLL_S, "the return does not")
        self.assertEqual(set(woke[1][2]), {"slot_s", "deliver_s", "wait_s"})
        # ticks at 0, 120, then every 120 s from the early one, which pulled nothing
        self.assertEqual(pulls, 2 + int((600 - woke[1][0]) // 120))

    def test_a_return_wake_held_or_delivered_does_not_spin_the_watcher(self):
        self.request(ret.RETURN_CONDITION, "2026-12-06T19:13:00Z")
        naps = []

        def sleep(s):
            naps.append(s)
        path = os.path.join(state_dir(self.sids[0]), "wake-r1")
        self.assertFalse(ret.wait_tick(path, 120, ret.return_requests(path), sleep), "already seen: the whole tick")
        self.assertEqual(sum(naps), 120)
        self.assertTrue(ret.wait_tick(path, 120, set(), lambda s: None))
        naps.clear()
        self.assertFalse(ret.wait_tick(path, 0, set(), sleep))
        self.assertEqual(naps, [0.0], "an interval of 0 sleeps once, as before")


class ResumeSlots(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(ret, "slot_dir", return_value=tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def test_a_host_resumes_a_few_at_a_time_and_loses_no_wake(self):
        now, peak, lock, waits = [0], [0], threading.Lock(), []

        def one():
            with ret.resume_slot() as waited:
                with lock:
                    now[0] += 1
                    peak[0] = max(peak[0], now[0])
                    waits.append(waited)
                time.sleep(0.15)
                with lock:
                    now[0] -= 1
        ts = [threading.Thread(target=one) for _ in range(ret.RESUMES_AT_ONCE * 2 + 1)]
        [t.start() for t in ts]
        [t.join(timeout=20) for t in ts]
        self.assertEqual((len(waits), peak[0]), (len(ts), ret.RESUMES_AT_ONCE))

    def test_a_wake_that_waited_long_enough_goes_anyway(self):
        with contextlib.ExitStack() as held:
            for _ in range(ret.RESUMES_AT_ONCE):
                held.enter_context(ret.resume_slot())
            t = time.monotonic()
            with ret.resume_slot(0.3) as waited:
                self.assertGreaterEqual(waited, 0.3)
            self.assertLess(time.monotonic() - t, 2)

    def test_no_slot_directory_is_no_limit(self):
        with patch.object(ret, "slot_dir", return_value="/proc/no-such-dir"), ret.resume_slot() as waited:
            self.assertLess(waited, 1)

    def test_a_dead_watchers_direct_wake_takes_a_slot_only_for_a_toggle(self):
        import health
        seen = []

        @contextlib.contextmanager
        def slot(wait_s=None):
            seen.append(1)
            yield 0.0
        b = backends.ClaudeBackend()
        role, spec = types.SimpleNamespace(slug="r1", session="x"), types.SimpleNamespace(sid="none")
        with patch.object(health, "watcher_alive", return_value=(False, {})), patch.object(ret, "resume_slot", slot), \
                patch.object(b, "deliver", return_value="resume"):
            self.assertEqual(b.wake(spec, role, "t", condition="starved"), "resume")
            self.assertEqual(seen, [])
            self.assertEqual(b.wake(spec, role, "t", condition=ret.RETURN_CONDITION), "resume")
            self.assertEqual(seen, [1])


if __name__ == "__main__":
    unittest.main(warnings="ignore")
