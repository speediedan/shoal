#!/usr/bin/env python3
"""`shoal host-restart`: replace a host service (a Claude account's daemon) between turns and resume every session it
ends, by the same id, with its context (shoal/host_restart.py, and the service window in shoal/maintenance.py).

Synthetic throughout: a scratch host config, data root, ledger and standalone registry; Claude sessions from
SHOAL_FAKE_SESSIONS; `claude`, `systemctl` and `systemd-run` are stubs on PATH that record their argv; the daemon's
lock and the workers' liveness are stand-ins that follow what the stubs were asked to do. Nothing reaches a real
daemon, unit, session or watcher."""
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
import time
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui"), str(PACKAGE / "telemetry")]
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import backends  # noqa: E402
import claude_daemon  # noqa: E402
import health  # noqa: E402
import host_restart as HR  # noqa: E402
import ledger_watch as lw  # noqa: E402
import maintenance  # noqa: E402
import park  # noqa: E402
import watch_scope  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

UNIT = "shoal-claude-daemon@claude.service"
DAEMON_CG = "/user.slice/user-1000.slice/user@1000.service/shoal.slice/shoal-claude.slice/" + UNIT
SERVICE_DAEMON = {"pid": 9001, "origin": "foreground", "cgroup": DAEMON_CG, "version": "9.9.9", "service": True}


def row(job, name, **kw):
    r = {"id": job, "sessionId": f"{job}-0000-0000-0000-000000000000", "pid": int(job[:4], 16), "name": name,
         "cwd": "/work", "state": "done", "tempo": "idle", "inFlight": {}, "fan": [], "age_s": 3600}
    r.update(kw)
    return r


R1 = row("aaaa1111", "r1", inFlight={"tasks": 1}, fan=[{"id": "t1", "kind": "shell",
                                                      "label": "shoal job wait --shoal S --slug r1 --name train"}])
R2 = row("bbbb2222", "r2", tempo="active", state="working")
SEAT = row("cccc3333", "seat1", tempo="blocked", state="blocked", waitingFor="input needed")
LOOSE = row("dddd4444", "loose", inFlight={"tasks": 1}, fan=[{"id": "t2", "kind": "shell", "label": "python train.py"}])
TERM = row("eeee5555", "term", kind="interactive")


def stub(d: Path, name: str, log: Path, body: str = "") -> None:
    p = d / name
    p.write_text(f"#!/bin/sh\necho \"{name} $*\" >> '{log}'\n{body}exit 0\n")
    p.chmod(0o755)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.root = str(self.d / "ledger")
        os.makedirs(self.root)
        for cmd in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
                    ["commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", self.root, *cmd], check=True)
        (self.d / "host.toml").write_text('server = "testhost"\n')
        self.bin = self.d / "bin"
        self.bin.mkdir()
        self.calls = self.d / "calls.log"
        self.calls.write_text("")
        for name in ("claude", "systemctl", "systemd-run"):
            stub(self.bin, name, self.calls, 'case "$*" in *is-active*) echo active;; esac\n' if name == "systemctl" else "")
        self.env = patch.dict(os.environ, {
            "SHOAL_CONFIG": str(self.d / "host.toml"), "SHOAL_DATA_ROOT": str(self.d / "data"),
            "SHOAL_LEDGER_DIR": self.root, "XDG_CONFIG_HOME": str(self.d / "xdg"),
            "CLAUDE_CONFIG_DIR": str(self.d / "claude"), "SHOAL_CLAUDE_BIN": str(self.bin / "claude"),
            "SHOAL_SYSTEMD_USER_DIR": str(self.d / "xdg" / "systemd" / "user"),
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for v in ("CLAUDE_JOB_DIR", "CLAUDE_CODE_SESSION_ID", "SHOAL_SELF_SESSION", HR.DETACHED_VAR, "HC_SCOPE",
                  "SHOAL_SERVER", "SHOAL_WATCH_SCOPE"):
            os.environ.pop(v, None)
        self.sid = f"hrtest-{os.getpid()}-{id(self) % 10000}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        self.roles = [Role(slug="r1", ecosystem="claude", title="r1", doc="/x/r1.md", fill="assigned", session=R1["sessionId"]),
                      Role(slug="r2", ecosystem="claude", title="r2", doc="/x/r2.md", fill="assigned", session=R2["sessionId"]),
                      Role(slug="r3", ecosystem="codex", title="r3", doc="/x/r3.md", fill="assigned", session="thread-r3")]
        self.spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=self.roles,
                              ledger={"repo": "example.invalid/x.git", "dir": self.root})
        self.spec_path = os.path.join(self.root, "shoals", self.sid, "shoal.json")
        os.makedirs(os.path.dirname(self.spec_path), exist_ok=True)
        self.spec.save(self.spec_path)
        self.led = Ledger(self.sid, root=self.root, sync=False)
        reg = self.d / "xdg" / "shoal" / "ui-standalone.json"
        reg.parent.mkdir(parents=True)
        reg.write_text(json.dumps({"v": 1, "sessions": [{"label": "seat1", "harness": "claude",
                                                         "session": SEAT["sessionId"], "job": SEAT["id"]}]}))
        # the unit is installed (its template in the scratch unit dir) and its daemon holds the account
        unit_dir = self.d / "xdg" / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / claude_daemon.TEMPLATE).write_text(claude_daemon.MARK + "\n")
        self.holder = dict(SERVICE_DAEMON)
        self.rows([R1, R2, SEAT, LOOSE, TERM])
        self.clock = [time.time()]
        patches = [patch.object(claude_daemon, "holder", lambda account="": self.daemon()),
                   patch.object(health, "watcher_alive", self.watcher),
                   patch.object(watch_scope, "cgroup_of", self.cgroup),
                   patch.object(park, "_running_jobs", lambda sid, slug: ["shoal-x-r1-train.service"] if slug == "r1" else []),
                   patch.object(HR, "_sleep", self.tick), patch.object(HR, "_now", lambda: self.clock[0])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.watchers = {"r1": (True, {"pid": "7001"}), "r2": (True, {"pid": "7002"})}

    # stand-ins ------------------------------------------------------------------------------------
    def rows(self, rs):
        os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": rs, "opencode": {}})

    def daemon(self):
        return dict(self.holder) if self.holder else None

    def watcher(self, sid, slug):
        return self.watchers.get(slug, (False, {}))

    def cgroup(self, pid):
        return DAEMON_CG.rsplit("/", 2)[0] + "/shoal-watch.slice/shoal-watch-r1-7001.scope" if pid == 7001 else DAEMON_CG

    def tick(self, s):
        self.clock[0] += s

    def args(self, *extra):
        ap = argparse.ArgumentParser()
        HR.add_parser(ap.add_subparsers(dest="cmd"))
        return ap.parse_args(["host-restart", "--service", "claude:claude", *extra])

    def run_cmd(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = HR.cmd(self.args(*extra))
        return rc, out.getvalue()

    def called(self):
        return [ln for ln in self.calls.read_text().splitlines() if "is-active" not in ln]

    def events(self, **match):
        led = Ledger(self.sid, root=self.root, sync=False)
        return [e for e in led.events(reload=True) if all(e.get(k) == v for k, v in match.items())]


class Preview(Base):
    def test_maps_every_worker_to_its_owner_and_state(self):
        plan = HR.survey(HR.adapter("claude", ""), set(), "token rotation")
        got = {s["job"]: s for s in plan["sessions"]}
        self.assertEqual(set(got), {"aaaa1111", "bbbb2222", "cccc3333", "dddd4444"}, "the interactive session is no worker")
        self.assertEqual([o["job"] for o in plan["others"]], ["eeee5555"])
        self.assertEqual(got["aaaa1111"]["owner"]["label"], f"{self.sid}/r1")
        self.assertEqual(got["cccc3333"]["owner"], {"kind": "seat", "label": "seat1", "doc": ""})
        self.assertEqual(got["dddd4444"]["owner"], {"kind": "unmanaged"})
        self.assertEqual({j: s["state"] for j, s in got.items()},
                         {"aaaa1111": "waiters", "bbbb2222": "mid-turn", "cccc3333": "question", "dddd4444": "work"})
        self.assertEqual(got["aaaa1111"]["jobs"], ["shoal-x-r1-train.service"])
        self.assertEqual(got["aaaa1111"]["watcher"]["scope"], "shoal-watch-r1-7001.scope")
        self.assertTrue(got["bbbb2222"]["watcher"]["dies"], "a watcher left in the daemon's cgroup ends with it")
        self.assertEqual(plan["refusals"], [])
        rc, out = self.run_cmd("--reason", "token rotation")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"role {self.sid}/r1: job aaaa1111; between turns; only job or CI waiters", out)
        self.assertIn("1 job unit(s) (survive)", out)
        self.assertIn("in shoal-watch-r1-7001.scope (survives)", out)
        self.assertIn("NOT in a scope of its own", out)
        self.assertIn("interactive term: pid", out)
        held = [ln for ln in out.splitlines() if ln.startswith("would hold the drain now:")][0]
        for who in (f"{self.sid}/r2 (mid-turn)", "seat1 (at an open question)", "dddd4444 (between turns, with in-session "
                                                                                 "work in flight: python train.py)"):
            self.assertIn(who, held)
        self.assertIn("what --go would do:", out)
        self.assertEqual(self.called(), [], "a preview changes nothing")
        self.assertEqual(maintenance.read_services(), {})
        # --through-question: the seat at its question no longer holds the drain
        self.assertNotIn("seat1", [ln for ln in self.run_cmd("--through-question")[1].splitlines()
                                   if ln.startswith("would hold")][0])
        rc, js = self.run_cmd("--json")
        self.assertEqual(json.loads(js)["service"], "claude:claude")


class Refusals(Base):
    def test_unit_not_installed(self):
        (self.d / "xdg" / "systemd" / "user" / claude_daemon.TEMPLATE).unlink()
        rc, out = self.run_cmd()
        self.assertEqual(rc, 1)
        self.assertIn(f"REFUSED: {UNIT} is not installed", out)
        self.assertNotIn("what --go would do", out)
        rc, out = self.run_cmd("--go", "--reason", "x")
        self.assertEqual(rc, 1)
        self.assertEqual(self.called(), [])

    def test_another_run_holds_the_lock(self):
        import fcntl
        os.makedirs(HR.run_root(), exist_ok=True)
        with open(HR.lock_path("claude:claude"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            rc, out = self.run_cmd()
        self.assertEqual(rc, 1)
        self.assertIn("another host-restart of claude:claude is running", out)

    def test_windows_warn_and_say_whom_they_protect(self):
        os.makedirs(os.path.join(os.environ["SHOAL_DATA_ROOT"], "_pool"), exist_ok=True)
        with open(os.path.join(os.environ["SHOAL_DATA_ROOT"], "_pool", "priority.json"), "w") as fh:
            json.dump({"state": "on", "owner": f"{self.sid}/r2", "allow": [], "until": maintenance.utc(time.time() + 3600),
                       "note": "training"}, fh)
        maintenance.write_local("on", maintenance.utc(time.time() + 3600), "reboot test")
        rc, out = self.run_cmd()
        self.assertEqual(rc, 0, "a window warns, it does not refuse")
        self.assertIn(f"WARNING: a priority window is on here", out)
        self.assertIn(f"It protects {self.sid}/r2's GPU and heavy CPU work", out)
        self.assertIn(f"its own sessions here ({self.sid}/r2) are stopped and resumed too", out)
        self.assertIn("WARNING: a host maintenance window is on: testhost under maintenance", out)

    def test_the_callers_own_session(self):
        os.environ["CLAUDE_JOB_DIR"] = "/somewhere/jobs/bbbb2222"
        rc, out = self.run_cmd("--reason", "update")
        self.assertEqual(rc, 0)
        self.assertIn("THIS SESSION", out)
        self.assertIn("WARNING: the caller's own session bbbb2222 is a worker of this daemon", out)
        self.assertIn("1. run as a transient user unit shoal-host-restart-claude-<stamp>", out)
        self.assertIn("the transient unit --go would start: systemd-run --user --unit 'shoal-host-restart-claude-<stamp>'", out)
        self.assertEqual(self.called(), [])
        # --go starts that unit (the stub) and returns at once: it ends its own turn; nothing else happened yet
        rc, out = self.run_cmd("--go", "--reason", "update", "--checkpoint")
        self.assertEqual(rc, 0, out)
        self.assertIn("END THIS TURN NOW", out)
        call = self.called()
        self.assertEqual(len(call), 1, call)
        argv = call[0].split()
        self.assertEqual(argv[:4], ["systemd-run", "--user", "--unit", argv[3]])
        self.assertTrue(argv[3].startswith("shoal-host-restart-claude-"))
        self.assertIn(f"{HR.DETACHED_VAR}=1", argv)
        tail = argv[argv.index("host-restart"):]
        for want in ("--go", "--checkpoint", "--self-session", R2["sessionId"], "--log"):
            self.assertIn(want, tail)
        self.assertFalse(any("CLAUDE_CONFIG_DIR" in a for a in argv), "a second account's home never becomes the default's")
        self.assertEqual(maintenance.read_services(), {}, "the detached unit opens the window, not the caller")

    def test_harnesses_with_no_service(self):
        for svc, want in (("codex", "each role turn is one `codex exec` process"), ("muse", "one `muse exec` process"),
                          ("opencode", "served by the opencode server OpenChamber runs (pid 4242, port 4096)")):
            with patch.dict(os.environ, {"SHOAL_FAKE_OPENCODE_SERVER": "4096:4242"}):
                ap = argparse.ArgumentParser()
                HR.add_parser(ap.add_subparsers(dest="cmd"))
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    rc = HR.cmd(ap.parse_args(["host-restart", "--service", svc]))
            self.assertEqual(rc, 1, svc)
            self.assertIn(want, out.getvalue())
            self.assertIn("REFUSED:", out.getvalue())


class Window(Base):
    def maint(self, *argv):
        ap = argparse.ArgumentParser()
        maintenance.add_parser(ap.add_subparsers(dest="cmd"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = maintenance.cmd_maintenance(ap.parse_args(["maintenance", *argv]))
        return rc, out.getvalue()

    def test_service_window_holds_only_its_roles_and_leaves_the_host_eligible(self):
        rc, out = self.maint("on", "--service", "claude", "--until", "+30m", "--note", "daemon swap", "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertIn("service maintenance on testhost for claude:claude until", out)
        self.assertEqual(maintenance.service_hold(self.roles[0], self.spec), "maintenance:claude:claude")
        self.assertEqual(maintenance.service_hold(self.roles[2], self.spec), "", "a codex role is another service")
        self.assertIsNone(maintenance.read_local(), "the host itself is not under maintenance: jobs and placement go on")
        ev = self.events(type="system", mode=f"{maintenance.SERVICE_MODE_PREFIX}testhost/claude:claude")
        self.assertEqual(len(ev), 1)
        view = View(Ledger(self.sid, root=self.root, sync=False), self.spec)
        self.assertEqual(maintenance.banner(view), "", "no HOST MAINTENANCE line for a service window")
        self.assertTrue(maintenance.service_banner(view).startswith("SERVICE MAINTENANCE: claude:claude on testhost"))
        self.assertIn("claude:claude on testhost under service maintenance", self.maint("status", "--service", "claude")[1])
        # a seat's mail wake waits for the window's end; the restart's own checkpoint request goes through it
        import handoff_flow
        self.assertIn("not woken: claude:claude on testhost under service maintenance",
                      handoff_flow.wake_seat("seat1", "mail"))
        rc, out = self.maint("off", "--service", "claude:claude", "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertEqual(maintenance.service_hold(self.roles[0], self.spec), "")
        self.assertIn("no service window", self.maint("status", "--service", "claude")[1])
        rc, out = self.maint("on", "--service", "claude", "--until", "+30m", "--no-sync")
        self.assertIn("needs --note", out)
        self.assertIn("ERROR", self.maint("on", "--service", "claude:nosuch", "--until", "+1h", "--note", "x")[1])

    def test_a_host_window_is_unchanged(self):
        rc, out = self.maint("on", "--until", "+1h", "--note", "reboot test", "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertIsNotNone(maintenance.read_local())
        self.assertEqual(maintenance.read_services(), {})
        self.assertEqual(maintenance.service_hold(self.roles[0], self.spec), "", "a host window holds no watcher")
        view = View(Ledger(self.sid, root=self.root, sync=False), self.spec)
        self.assertTrue(maintenance.banner(view).startswith("HOST MAINTENANCE: testhost under maintenance"))
        self.assertEqual(maintenance.service_banner(view), "")
        self.maint("off", "--no-sync")

    def test_the_window_ends_at_until(self):
        maintenance.write_service("claude:claude", "on", maintenance.utc(time.time() + 60), "x")
        self.assertTrue(maintenance.service_hold(self.roles[0], self.spec))
        self.assertEqual(maintenance.service_hold(self.roles[0], self.spec, now=time.time() + 120), "",
                         "a crashed run never holds its roles past --until")


class WatcherHold(Base):
    def run_ticks(self, n):
        calls = []
        ticks = [n - 1]

        def sleep(_s):
            ticks[0] -= 1
            if ticks[0] < 0:
                raise StopIteration
        sc = os.path.join(self.root, "watch.state")
        ap = argparse.ArgumentParser()
        lw.add_parser(ap.add_subparsers(dest="cmd"))
        args = ap.parse_args(["ledger-watch", "--shoal", self.sid, "--spec", self.spec_path, "--slug", "r1", "--wake",
                              "direct", "--session", R1["sessionId"], "--interval", "0", "--no-sync", "--no-board",
                              "--sidecar", sc, "--ledger-dir", self.root])
        out = io.StringIO()
        with patch.object(lw, "hold_reason", lambda *a, **k: ""), \
                patch.object(lw, "claude_deliver", lambda *a, **k: calls.append(a[4]) or "resume"), \
                patch.object(lw, "emit_wake", lambda *a, **k: None), patch.object(lw, "code_stamp", lambda: 0.0), \
                patch.object(lw, "_limit_until", lambda *a, **k: ""), \
                patch.object(lw, "time", types.SimpleNamespace(sleep=sleep, time=time.time)), contextlib.redirect_stdout(out):
            try:
                lw.cmd_ledger_watch(args)
            except StopIteration:
                pass
        return calls, out.getvalue(), lw.load_sidecar(sc)

    def test_holds_with_the_service_reason_then_delivers(self):
        self.led.append("user", "msg", _commit=False, to="r1", kind="info", wake=True, text="please look at the board")
        maintenance.write_service("claude:claude", "on", maintenance.utc(time.time() + 600), "daemon swap")
        calls, out, sc = self.run_ticks(2)
        self.assertEqual(calls, [], "nothing is delivered into a daemon going away")
        self.assertEqual(sc.get("held_reason"), "maintenance:claude:claude")
        self.assertIn("a service maintenance window (claude:claude) is on", out)
        text = lw.hold_text(lw.current_hold(sc, True))
        self.assertTrue(text.startswith("holding 1 event(s) for a service maintenance window (maintenance:claude:claude)"),
                        text)
        maintenance.write_service("claude:claude", "off")
        calls, out, sc = self.run_ticks(1)
        self.assertEqual(len(calls), 1, out)
        self.assertFalse(sc.get("held_reason"), sc)


class HealthHold(Base):
    def run_health(self, conds):
        out = io.StringIO()
        woke = []
        with patch.object(health, "evaluate", lambda spec, view, cbusy: [dict(c) for c in conds]), \
                patch.object(health, "claude_busy", lambda: {}), \
                patch.object(health, "capacity_freed", lambda *a, **k: []), \
                patch.object(health, "request_wake", lambda spec, slug, *a, **k: woke.append(slug) or "wake (test)"), \
                patch.object(health, "rearm_watcher", lambda spec, role, state, dry_run=False: "re-armed (test)"), \
                patch.object(health, "context_restart", lambda spec, path, role, dry_run=False, extra=(): "restart (test)"), \
                contextlib.redirect_stdout(out):
            health.run(self.spec, "a", dry_run=False, spec_path=self.spec_path)
        return out.getvalue(), woke

    def test_no_wake_restart_rearm_or_page_for_covered_roles(self):
        old = maintenance.utc(time.time() - 4 * 3600)
        conds = [{"slug": "r1", "condition": "watcher-dead", "key": "pid:1", "since": old, "detail": "ledger-watch not running"},
                 {"slug": "r1", "condition": "stale-active", "key": "b:1", "since": old, "detail": "silent"},
                 {"slug": "r2", "condition": "restart-retry", "key": "session:x", "since": old, "detail": "restart failed"},
                 {"slug": "r3", "condition": "stale-active", "key": "b:3", "since": old, "detail": "silent"}]
        maintenance.write_service("claude:claude", "on", maintenance.utc(time.time() + 600), "daemon swap")
        out, woke = self.run_health(conds)
        mine = [ln for ln in out.splitlines() if " r1 " in ln or " r2 " in ln]
        self.assertTrue(mine and all("held (service maintenance window: claude:claude)" in ln for ln in mine), out)
        self.assertEqual(woke, ["r3"], "a role of another service is woken as ever")
        self.assertFalse([e for e in self.events(type="msg", to="user") if "r1" in e.get("text", "") or "r2" in e.get("text", "")],
                         "no page for a covered role")
        # the window ends: each ladder counts from its end, not from the evidence before it. r1's watcher-dead (re-arm
        # at 10 min) and stale-active (wake at 90) are not due yet; r2's restart-retry (due at once) runs
        maintenance.write_service("claude:claude", "off")
        out, woke = self.run_health(conds)
        self.assertNotIn(" r1 ", out)
        self.assertIn("r2 restart-retry step1:restart -> restart (test)", out)
        # the quorum reads the wall clock: shift the saved ladders back 11 minutes
        path = os.path.join(state_dir(self.sid), "health.json")
        with open(path) as fh:
            st = json.load(fh)
        for k, lad in st["ladders"].items():
            if k.startswith("r1|"):
                lad["since"] = maintenance.utc(time.time() - 11 * 60)
        with open(path, "w") as fh:
            json.dump(st, fh)
        out, woke = self.run_health(conds)
        self.assertIn("r1 watcher-dead step1:rearm -> re-armed (test)", out)
        self.assertNotIn("page", " ".join(ln for ln in out.splitlines() if " r1 " in ln))

    def test_park_and_upkeep_leave_covered_roles_alone(self):
        maintenance.write_service("claude:claude", "on", maintenance.utc(time.time() + 600), "daemon swap")
        parked = Role(slug="p", ecosystem="claude", title="p", doc="/x/p.md", fill="assigned", session="",
                      parked={"until": "time:2001-01-01T00:00:00Z"})
        spec = ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=[parked], ledger={"dir": self.root})
        self.assertEqual(park.due(spec), [], "no new session on a service in its window")
        maintenance.write_service("claude:claude", "off")
        self.assertEqual([r.slug for r, _ in park.due(spec)], ["p"])


class FakeService(HR.ClaudeService):
    """The adapter's harness steps replaced: the drain and its abort never reach them."""

    def __init__(self, test):
        super().__init__("")
        self.t = test

    def stop_all(self):
        raise AssertionError("an aborted drain stops nothing")


class Drain(Base):
    def test_abort_at_the_deadline_releases_and_stops_nothing(self):
        self.rows([R1, R2])
        a = self.args("--go", "--reason", "token rotation", "--wait-seconds", "60")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = HR.go(FakeService(self), a)
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn(f"ABORTED: aborted at the drain deadline, nothing stopped: {self.sid}/r2: mid-turn", out.getvalue())
        self.assertEqual(maintenance.read_services(), {}, "the window is released")
        modes = [e["state"] for e in self.events(type="system", mode=f"{maintenance.SERVICE_MODE_PREFIX}testhost/claude:claude")]
        self.assertEqual(modes, ["on", "off"])
        st = [HR.load_state(os.path.join(HR.run_root(), f)) for f in os.listdir(HR.run_root()) if f.endswith(".json")]
        self.assertEqual([s["phase"] for s in st], ["aborted"])
        msg = [e for e in self.events(type="msg", to="user") if "host-restart" in e.get("text", "")]
        self.assertEqual(len(msg), 1)
        self.assertIn("aborted at the drain deadline", msg[0]["text"])
        self.assertEqual(self.called(), [])


class Replace(Base):
    """The whole --go sequence, with `claude` and `systemctl` stubs and stand-ins for the daemon and its workers that
    follow what the stubs were asked."""

    def setUp(self):
        super().setUp()
        self.resumed = []
        self.delivered = []
        idle_r2 = dict(R2, tempo="idle", state="done")
        self.live = [R1, idle_r2, SEAT, dict(LOOSE, inFlight={}, fan=[])]
        self.rows(self.live)
        self.watchers = {"r1": (True, {"pid": "7001"}), "r2": (False, {})}
        self.rearmed = []
        for p in (patch.object(claude_daemon, "holder", lambda account="": self.daemon_now()),
                  patch.object(HR, "pid_alive", lambda pid, start="": "claude daemon stop --any" not in self.calls.read_text()),
                  patch.object(backends.ClaudeBackend, "_resume", self.fake_resume),
                  patch.object(backends.ClaudeBackend, "deliver", self.fake_deliver),
                  patch.object(health, "rearm_watcher", lambda spec, role, st, dry=False: self.rearmed.append(role.slug) or "re-armed by the quorum")):
            p.start()
            self.addCleanup(p.stop)

    def daemon_now(self):
        log = self.calls.read_text()
        if "systemctl --user start" in log:
            return dict(SERVICE_DAEMON, pid=9002)
        return None if "claude daemon stop --any" in log else dict(SERVICE_DAEMON)

    def fake_resume(self, row, session, text, dry_run=False, anchor=""):
        self.resumed.append((session, text, anchor))
        r = next(x for x in self.live if x["sessionId"] == session)
        self.rows([r_ for r_ in json.loads(os.environ["SHOAL_FAKE_SESSIONS"])["claude"] if r_["sessionId"] != session]
                  + [dict(r, pid=r["pid"] + 1, tempo="active")])
        return "resume"

    def fake_deliver(self, spec, role, session, text, dry_run=False, through_question=False, confirm=None):
        self.delivered.append((role.slug, session, through_question, text))
        # it takes the turn the request asked for and ends it: its job state is written after the request
        self.rows([dict(r, age_s=0, tempo="idle", state="done", waitingFor=None) if r["sessionId"] == session else r
                   for r in json.loads(os.environ["SHOAL_FAKE_SESSIONS"])["claude"]])
        return "stop+resume"

    def go(self, *extra):
        a = self.args("--go", "--reason", "token rotation", "--wait-seconds", "600", *extra)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            # after the stop no worker is listed until it is resumed
            orig = HR.ClaudeService.stop_all

            def stop_all(svc):
                done = orig(svc)
                self.rows([])
                return done
            with patch.object(HR.ClaudeService, "stop_all", stop_all):
                rc = HR.go(HR.adapter("claude", ""), a)
        return rc, out.getvalue()

    def test_stop_verify_start_resume_release(self):
        rc, out = self.go("--through-question")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.called(), [f"systemctl --user stop {UNIT}", "claude daemon stop --any",
                                         f"systemctl --user start {UNIT}"], "the supervisor first, then the daemon, then the unit")
        self.assertIn("every worker ended", out)
        self.assertIn(f"started: daemon pid 9002 (origin foreground) runs in {UNIT}", out)
        got = {s: t for s, t, _ in self.resumed}
        self.assertEqual(set(got), {R1["sessionId"], R2["sessionId"], SEAT["sessionId"], LOOSE["sessionId"]})
        for t in got.values():
            self.assertIn("SERVICE RESTARTED: the claude:claude service on testhost was replaced", t)
            self.assertIn("token rotation", t)
            self.assertIn("stopped between turns and resumed with its context", t)
            self.assertIn("in-session background task", t)
        self.assertIn(f"`shoal next --shoal {self.sid} --slug r1`", got[R1["sessionId"]])
        self.assertTrue(got[SEAT["sessionId"]].startswith(backends.QUESTION_CLOSED_NOTE), "its question was closed")
        self.assertFalse(got[R1["sessionId"]].startswith(backends.QUESTION_CLOSED_NOTE))
        self.assertEqual(self.rearmed, ["r2"], "the dead watcher is re-armed the way health does it")
        self.assertEqual(maintenance.read_services(), {}, "the window is released")
        st = [HR.load_state(os.path.join(HR.run_root(), f)) for f in os.listdir(HR.run_root()) if f.endswith(".json")]
        self.assertEqual([s["phase"] for s in st], ["done"])
        self.assertEqual({s["job"] for s in st[0]["sessions"]}, {"aaaa1111", "bbbb2222", "cccc3333", "dddd4444"},
                         "the session list was recorded before the stop")
        msg = [e for e in self.events(type="msg", to="user") if "host-restart" in e.get("text", "")]
        self.assertEqual(len(msg), 1)
        self.assertIn("done: 4 of 4 session(s) resumed", msg[0]["text"])
        self.assertIn("r1: resumed", msg[0]["text"])
        with open(os.path.join(HR.run_root(), "history.jsonl")) as fh:
            self.assertEqual(json.loads(fh.readlines()[-1])["phase"], "done")

    def test_a_question_holds_the_drain_without_through_question(self):
        rc, out = self.go("--wait-seconds", "30")
        self.assertEqual(rc, 1)
        self.assertIn("seat1: at an open question", out)
        self.assertEqual(self.called(), [])

    def test_checkpoint_requests_say_the_same_session_resumes(self):
        rc, out = self.go("--checkpoint", "--through-question")
        self.assertEqual(rc, 0, out)
        slugs = sorted(x[0] for x in self.delivered)
        self.assertEqual(slugs, ["r1", "r2", "seat1"], "roles and seats are asked; an unmanaged session is not")
        for _, _, _, text in self.delivered:
            self.assertIn("THIS SAME SESSION will be resumed with its context", text)
            self.assertIn("not a handoff", text)
        self.assertEqual([x[2] for x in self.delivered if x[0] == "seat1"], [True], "through its open question")

    def test_resume_from_a_state_file_after_a_crash(self):
        plan = HR.survey(HR.adapter("claude", ""), set(), "token rotation")
        os.makedirs(HR.run_root(), exist_ok=True)
        path = HR.state_path("claude:claude", "20260101T000000Z")
        maintenance.write_service("claude:claude", "on", maintenance.utc(time.time() + 600), "x")
        # the run died after the stop: the daemon and the workers are gone
        self.calls.write_text("claude daemon stop --any\n")
        self.rows([])
        HR.save_state(path, {"service": "claude:claude", "host": "testhost", "phase": "stopped", "plan": plan})
        self.assertEqual([p for p, _ in HR.unfinished("claude:claude")], [path])
        ap = argparse.ArgumentParser()
        HR.add_parser(ap.add_subparsers(dest="cmd"))
        with contextlib.redirect_stdout(io.StringIO()) as o:
            rc = HR.cmd(ap.parse_args(["host-restart", "--resume-from", path]))
        self.assertEqual(rc, 0, o.getvalue())
        self.assertIn(f"systemctl --user start {UNIT}", self.called())
        self.assertEqual(len(self.resumed), 4)
        self.assertEqual(HR.load_state(path)["phase"], "done")
        self.assertEqual(maintenance.read_services(), {})
        self.assertEqual(HR.unfinished("claude:claude"), [], "a finished run is no longer listed")


if __name__ == "__main__":
    unittest.main()
