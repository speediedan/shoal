#!/usr/bin/env python3
"""Parked means no session, and ending a park is said (park.py, cli.settle_parks, cli.merge_spec, health `parked-live`).

Measured 2026-12-06: two roles came back when their parks' end time passed, and nothing told the maintainer: a park left a
`role-parked` ledger event and an unpark left none. Covers: the `role-unparked` event from every path that ends a park, the
one plain message about the automatic ones, the spec saying a relaunched role is back before its loop is proved, a launch
that fails keeping its park, a park made while a restart runs standing, and the finding for a parked role with a live
session or watcher. A scratch ledger repository; every harness is replaced."""

import selftest_env  # noqa: F401
import contextlib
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
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [], "opencode": {}})
os.environ.pop("SHOAL_SLUG", None)
import aux  # noqa: E402
import backends  # noqa: E402
import cli  # noqa: E402
import health  # noqa: E402
import ledger  # noqa: E402
import park  # noqa: E402
import providers  # noqa: E402
import ui_herdr  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

PARK = {"at": "2026-12-02T09:00:00Z", "by": "user", "note": "until the release", "until": "time:2026-12-05T09:00Z",
        "session": "0ld00001"}


class Harness:
    """A Claude backend that only counts: `create` mints a session (or fails for a name in `fails`)."""
    ecosystem = "claude"

    def __init__(self):
        self.n, self.fails = 0, set()

    def create(self, title, cwd, **kw):
        if title.rsplit("-r", 1)[0] in self.fails:
            raise RuntimeError("no capacity")
        self.n += 1
        return f"new{self.n:05d}"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "ledger")
        self.sid = f"parked-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(shutil.rmtree, state_dir(self.sid), True)
        self.path = os.path.join(self.root, "shoals", self.sid, "shoal.json")
        os.makedirs(os.path.dirname(self.path))
        subprocess.run(["git", "init", "-q", self.root], check=True)
        roles = [Role(slug=s, ecosystem="claude", title=s, doc="/x.md", fill="assigned", seq=3) for s in ("core", "tune", "docs")]
        roles[0].parked, roles[1].parked = dict(PARK), dict(PARK, note="spare the account", until="offer:tune")
        roles[2].session = "d0c50000"
        roles.append(Role(slug="aux", ecosystem="claude", title="aux", doc="/x.md", fill="self", aux=True, parked=dict(PARK)))
        ShoalSpec(sid=self.sid, dir=self.root, incarnation=1, roles=roles, features={"matcher": True},
                  sources=[{"kind": "github-project", "owner": "example-owner", "number": 1}],
                  ledger={"repo": "", "dir": self.root}).save(self.path)
        Ledger(self.sid, root=self.root).init()
        self.be, self.at_verify, self.stopped, self.during = Harness(), [], [], None

        def verify(spec, role, **kw):  # what the saved spec says while the launched role's loop is still being proved
            self.at_verify.append((role.slug, role.session, self.saved(role.slug).parked, self.saved(role.slug).session))
            if self.during:
                self.during()
            return True

        for p in (patch.object(cli, "get_backend", lambda *a: self.be), patch.object(backends, "get", lambda *a: self.be),
                  patch.object(cli, "verify_consumer", verify), patch.object(cli, "reap_stale_watchers", lambda *a: None),
                  patch.object(cli, "write_brief", lambda spec, role: "/dev/null"), patch.object(cli, "brief_for", lambda r, s: ""),
                  patch.object(cli, "shoal_emit", lambda *a, **k: None), patch.object(cli, "run_pin", lambda: {}),
                  patch.object(cli.ClaudeBackend, "probe_sockets", staticmethod(lambda: "none")),
                  patch.object(park, "watchers_of", lambda sid, slug: list(self.watchers.get(slug, []))),
                  patch.object(park, "claude_live", lambda r: False),
                  patch.object(park, "stop_session", lambda r, dry_run=False: self.stopped.append(r.session) or "stopped")):
            p.start()
            self.addCleanup(p.stop)
        self.watchers = {}

    def saved(self, slug):
        return ShoalSpec.load(self.path).role(slug)

    def sh(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(list(argv))
        return rc, out.getvalue()

    def restart(self, *argv):
        return self.sh("restart", "--spec", self.path, "--stages", "restart", *argv)

    def events(self, kind="role-unparked"):
        return [e for e in Ledger(self.sid, root=self.root, sync=False).events() if e.get("event") == kind]


class Unparked(Fixture):
    def test_restart_only_says_who_and_the_spec_says_it_is_back_at_once(self):
        rc, out = self.restart("--only", "core", "--by", "ops-seat")
        self.assertEqual(rc, 0, out)
        e, = self.events()
        self.assertEqual((e["by"], e["role"], e["unparked_by"], e["cause"], e["until"], e["parked_at"], e["park_note"],
                          e["session"]), ("shoal", "core", "ops-seat", "restart", PARK["until"], PARK["at"], PARK["note"], "new00001"))
        self.assertEqual(self.at_verify, [("core", "new00001", {}, "new00001")],
                         "a role at work read as parked until its loop was proved")
        self.assertEqual((self.saved("core").session, self.saved("core").parked), ("new00001", {}))
        self.restart("--only", "core")
        self.assertEqual(len(self.events()), 1, "a role that was not parked is not unparked by a restart")

    def test_a_full_restart_unparks_nobody(self):
        rc, out = self.restart()
        self.assertEqual((rc, self.events()), (0, []), out)
        self.assertEqual(self.saved("core").parked, PARK)

    def test_unpark_passes_who_and_why(self):
        runs = []
        with patch.object(park.subprocess, "run", lambda argv, **k: runs.append(argv) or subprocess.CompletedProcess(argv, 0)), \
                patch.object(park, "relaunch_accounts", lambda *a, **k: []):
            spec = ShoalSpec.load(self.path)
            with contextlib.redirect_stdout(io.StringIO()):
                park.unpark(spec, self.path, ["core", "tune"], by="ops-seat", note="the release is out")
        argv = runs[0][runs[0].index("restart") + 1:]
        rc, out = self.restart(*[a for a in argv if a not in ("--spec", self.path)])
        self.assertEqual(rc, 0, out)
        self.assertEqual([(e["role"], e["unparked_by"], e["cause"], e["note"]) for e in self.events()],
                         [(s, "ops-seat", "unpark", "the release is out") for s in ("core", "tune")])

    def test_default_writer_is_the_role_that_ran_it_or_user(self):
        self.restart("--only", "core")
        with patch.dict(os.environ, {"SHOAL_SLUG": "docs"}):
            self.restart("--only", "tune")
        self.assertEqual([e["unparked_by"] for e in self.events()], ["user", "docs"])

    def test_aux_launch_ends_the_park_too(self):
        with patch.object(aux, "find_spec", lambda sid: self.path), patch.object(health, "watcher_alive", lambda *a: (False, {})):
            rc, out = self.sh("aux-launch", "--shoal", self.sid, "--slug", "aux", "--verify-s", "0")
        self.assertEqual((self.saved("aux").session, self.saved("aux").parked), ("new00001", {}), out)
        self.assertEqual([(e["role"], e["cause"]) for e in self.events()], [("aux", "aux-launch")])

    def test_a_launch_that_fails_keeps_its_park(self):
        self.be.fails = {"tune"}
        rc, out = self.restart("--only", "core,tune")
        self.assertEqual(rc, 4, out)
        self.assertEqual([e["role"] for e in self.events()], ["core"])
        self.assertEqual((self.saved("tune").session, self.saved("tune").parked["until"]), ("", "offer:tune"),
                         "neither parked nor running: its --until would never bring it back")

    def test_a_park_made_while_the_restart_ran_stands(self):
        def operator_parks():
            self.during = None
            with contextlib.redirect_stdout(io.StringIO()):
                park.park(ShoalSpec.load(self.path), self.path, ["docs"], note="stop it", force=True)
        self.during = operator_parks  # docs is live, so its restart saves only at the end, over the park
        rc, out = self.restart("--only", "docs")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.saved("docs").session, self.saved("docs").parked["note"]), ("", "stop it"), out)
        self.assertEqual(self.stopped, ["d0c50000", "new00001"], "the session the restart launched is stopped")
        self.assertIn("docs: parked while this restart ran, so it stays parked", out)
        self.assertEqual(self.events(), [])

    def test_a_park_that_loses_to_a_newer_restart_says_so(self):
        spec = ShoalSpec.load(self.path)
        self.restart("--only", "docs")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = park.park(spec, self.path, ["docs"], note="late", force=True)
        self.assertEqual(rc, 1)
        self.assertIn("NOT parked: docs", out.getvalue())
        self.assertEqual((self.saved("docs").session, self.events("role-parked")), ("new00001", []))


class Automatic(Fixture):
    def auto(self, state):
        """One quorum pass over the parks, the restarts it would detach run here."""
        runs, acts = [], []
        with patch.object(providers, "resolve", lambda t, slug="", sid="", **k: (False, f"{t.split(':')[0]} done")), \
                patch.object(backends, "spawn_detached", lambda argv, **k: runs.append(argv) or k["stdout"].close()), \
                patch.object(park, "relaunch_accounts", lambda *a, **k: []):
            park.auto_unpark(ShoalSpec.load(self.path), self.path, state, acts)
        return [r[r.index("restart") + 1:] for r in runs]

    def tell(self, state):
        acts, spec = [], ShoalSpec.load(self.path)
        park.tell_unparked(spec, self.path, View(Ledger(self.sid, root=self.root, sync=False), spec), state, acts)
        return acts

    def mail(self):
        return [m for m in View(Ledger(self.sid, root=self.root, sync=False)).msgs if m.get("to") == "user"]

    def test_the_maintainer_is_told_once_in_one_plain_message(self):
        state = {}
        runs = [r for r in self.auto(state) if "aux" not in r]
        state["unparks"].pop("aux")
        self.assertEqual(len(runs), 2)
        self.tell(state)
        self.assertEqual(self.mail(), [], "nothing is back yet")
        go = lambda argv: self.restart(*[a for a in argv if a not in ("--spec", self.path)])  # noqa: E731
        go(runs[0])
        self.tell(state)
        self.assertEqual(self.mail(), [], "the other one is still coming up: one message for both")
        go(runs[1])
        self.assertEqual([(e["role"], e["unparked_by"], e["cause"], e["note"]) for e in self.events()],
                         [("core", "shoal", "until", f"{PARK['until']}: time done"), ("tune", "shoal", "offer", "offer:tune: offer done")])
        self.assertEqual(self.tell(state), [("user", "unparked", "mail: core, tune")])
        m, = self.mail()
        self.assertEqual((m["by"], m["kind"]), ("shoal", "info"), "plain mail, not a health page")
        self.assertTrue(m["text"].startswith("2 parked roles came back without you"), m["text"])
        for part in (f"{PARK['until']}: time done; parked {PARK['at']} by user: until the release", "offer:tune: offer done",
                     f"shoal park --spec {self.path} --only core,tune"):
            self.assertIn(part, m["text"])
        self.assertEqual((self.tell(state), self.tell({}), len(self.mail())), ([], [], 1), "told once, whatever the state file says")

    def test_an_unpark_that_never_comes_up_does_not_hold_the_message(self):
        self.restart("--only", "core", "--by", "shoal", "--unpark-cause", "until")
        self.assertEqual(self.tell({"unparks": {"tune": health.iso()}}), [])
        self.assertEqual(len(self.tell({"unparks": {"tune": "2026-01-01T00:00:00Z"}})), 1)

    def test_an_operators_unpark_is_no_mail(self):
        self.restart("--only", "core", "--by", "ops-seat")
        self.assertEqual((self.tell({}), self.mail()), ([], []))

    def test_the_quorum_run_sends_it(self):
        self.restart("--only", "core", "--by", "shoal", "--unpark-cause", "until", "--unpark-note", "time:x: passed")
        spec = ShoalSpec.load(self.path)
        with patch.object(health, "evaluate", lambda *a: []), patch.object(health, "harness_checks", lambda s: []), \
                patch.object(health, "claude_daemon_checks", lambda s: []), patch.object(health, "throttled_jobs", lambda s: []), \
                patch.object(health, "capacity_freed", lambda *a: []), patch.object(health, "stale_worker_upkeep", lambda *a: None), \
                patch.object(park, "auto_unpark", lambda *a: None), contextlib.redirect_stdout(io.StringIO()) as out:
            health.run(spec, "a", spec_path=self.path)
            health.run(spec, "a", spec_path=self.path)
        self.assertEqual(len(self.mail()), 1, out.getvalue())
        self.assertIn("user unparked -> mail: core", out.getvalue())


class Shown(Fixture):
    def test_show_and_the_tail_name_the_role_and_who(self):
        self.restart("--only", "core", "--by", "shoal", "--unpark-cause", "until", "--unpark-note", "time:x: passed")
        with contextlib.redirect_stdout(io.StringIO()):
            park.park(ShoalSpec.load(self.path), self.path, ["docs"], note="stop it", until="")
        spec = ShoalSpec.load(self.path)
        led = Ledger(self.sid, root=self.root, sync=False)
        table = ledger.render_all(View(led, spec), spec)
        self.assertIn("core unparked by shoal (its park's end came): time:x: passed", table)
        self.assertIn("docs parked by user: stop it", table)
        tail = ui_herdr._fmt_event(self.sid, self.events()[0])
        self.assertIn("core unparked by shoal (its park's end came)", tail)

    def test_every_reader_of_the_ledger_takes_the_new_event(self):
        self.restart("--only", "core")
        spec = ShoalSpec.load(self.path)
        view = View(Ledger(self.sid, root=self.root, sync=False), spec)
        self.assertEqual((view.violations, view.modes), ([], {}))
        self.assertFalse([x for x in ledger.lint(view) if "role-unparked" in x[1]])
        got = [e for e in ledger.as_telemetry(view.ledger, spec) if e.get("event") == "role-unparked"]
        self.assertEqual([(e["type"], e["role"]) for e in got], [("ledger_system", "core")])
        import ui_graph
        self.assertFalse(ui_graph.tail_event(self.events()[0]), "the lattice draws traffic and modes only")


class Held(Fixture):
    def test_a_session_nothing_can_stop_is_not_parked_mid_turn(self):
        out = io.StringIO()
        with patch.object(park, "session_held", lambda r, d="": True), contextlib.redirect_stdout(out):
            self.assertEqual(park.park(ShoalSpec.load(self.path), self.path, ["docs"]), 1)
            self.assertIn("REFUSED: a turn or an attached client holds docs's", out.getvalue())
            self.assertEqual(self.saved("docs").session, "d0c50000")
            self.assertEqual(park.park(ShoalSpec.load(self.path), self.path, ["docs"], force=True), 0)
        self.assertIn("it is parked once that ends", out.getvalue())
        self.assertEqual(self.saved("docs").session, "")


class Live(Fixture):
    """A role recorded as parked that still has something running is a finding, never silence."""

    def conds(self, cbusy=None):
        spec = ShoalSpec.load(self.path)
        spec.role("docs").session = ""
        view = View(Ledger(self.sid, root=self.root, sync=False), spec)
        return {c["slug"]: c for c in health.evaluate(spec, view, cbusy or {})}

    def test_a_parked_role_raises_nothing(self):
        self.assertEqual(self.conds(), {})

    def test_its_old_session_running_again_or_a_watcher_is_found(self):
        c = self.conds({"0ld00001-1111": "blocked"})["core"]
        self.assertEqual(c["condition"], "parked-live")
        self.assertIn("its session 0ld00001 is running (blocked, and may hold an open question)", c["detail"])
        self.assertIn(f"shoal park --spec {self.path} --only core", c["detail"])
        self.watchers["tune"] = [4242]
        self.assertIn("ledger-watch 4242 is running for it", self.conds()["tune"]["detail"])
        self.assertEqual(health.LADDERS["parked-live"], [(20, "page")], "an unpark under way is not one")
        self.assertIn("parked-live", health.HOLD_EXEMPT)

    def test_another_harness_is_judged_by_what_holds_its_session(self):
        spec = ShoalSpec.load(self.path)
        role = spec.role("core")
        role.ecosystem = "codex"
        with patch.object(park, "session_held", lambda r, d="": r.session == PARK["session"]):
            self.assertIn("a turn or an attached client holds its session 0ld00001", park.live_while_parked(spec, role, {}))
        self.assertEqual(role.session, "", "the role itself is untouched")
        with patch.object(park, "session_held", lambda r, d="": False):
            self.assertEqual(park.live_while_parked(spec, role, {}), "")

    def test_parking_again_stops_the_resumed_session_and_keeps_its_id(self):
        with patch.object(park, "claude_live", lambda r: r.session == PARK["session"]), contextlib.redirect_stdout(io.StringIO()):
            park.park(ShoalSpec.load(self.path), self.path, ["core"], note="again")
        self.assertEqual(self.stopped, [PARK["session"]])
        self.assertEqual((self.saved("core").parked["session"], self.saved("core").parked["note"]), (PARK["session"], "again"))


if __name__ == "__main__":
    unittest.main()
