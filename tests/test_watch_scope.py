"""A persistent ledger-watch moves itself into a systemd scope of its own (shoal/watch_scope.py), so nothing that ends
the cgroup it was started in (a Claude daemon's unit, for a watcher a role armed from its session) ends it.

Measured 2026-12-02: every Claude watcher on two hosts sat in `shoal-claude-daemon@<account>.service`.

The user manager is never called: busctl is a stub that records its argv, and the cgroup reads come from a stand-in.
Every file lands in a scratch dir."""

import selftest_env  # noqa: F401
import argparse
import io
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import ledger_watch  # noqa: E402
import watch_scope  # noqa: E402

DAEMON_CG = "/user.slice/user-1000.slice/user@1000.service/shoal.slice/shoal-claude.slice/shoal-claude-daemon@claude.service"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.log = self.d / "busctl.argv"
        self.stub = self.d / "busctl"
        self.write_stub(0)
        self.env = mock.patch.dict(os.environ, {"SHOAL_CONFIG": str(self.d / "host.toml"),
                                                "SHOAL_DATA_ROOT": str(self.d / "data"),
                                                "SHOAL_WATCH_SCOPE_BUSCTL": str(self.stub)})
        self.env.start()
        for v in ("SHOAL_WATCH_SCOPE", "SHOAL_FAKE_SESSIONS"):
            os.environ.pop(v, None)
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.cg = {"now": DAEMON_CG}
        p = mock.patch.object(watch_scope, "cgroup_of", self.fake_cgroup)
        p.start()
        self.addCleanup(p.stop)

    def fake_cgroup(self, pid: int) -> str:
        """The stand-in for /proc: once the stub has run (and succeeded), the pid is in the scope it named."""
        a = self.argv()
        if a and self.moves and "PIDs" in a and a[a.index("PIDs") + 3] == str(pid):
            return DAEMON_CG.rsplit("/", 3)[0] + "/shoal.slice/shoal-watch.slice/" + a[a.index("StartTransientUnit") + 2]
        return self.cg["now"]

    def write_stub(self, rc: int, err: str = ""):
        self.moves = rc == 0
        self.stub.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{self.log}'\n"
                             + (f"echo '{err}' >&2\n" if err else "") + f"exit {rc}\n")
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IXUSR)

    def argv(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


class TestMode(Base):
    def test_on_by_default(self):
        self.assertEqual(watch_scope.mode(), "on")

    def test_env_off(self):
        os.environ["SHOAL_WATCH_SCOPE"] = "0"
        self.assertTrue(watch_scope.mode().startswith("off"))

    def test_host_config_off(self):
        (self.d / "host.toml").write_text("watch_scope = false\n")
        self.assertTrue(watch_scope.mode().startswith("off"))

    def test_fake_sessions_off_unless_forced(self):
        os.environ["SHOAL_FAKE_SESSIONS"] = '{"claude": []}'
        self.assertIn("SHOAL_FAKE_SESSIONS", watch_scope.mode())
        os.environ["SHOAL_WATCH_SCOPE"] = "1"
        self.assertEqual(watch_scope.mode(), "on")


class TestMove(Base):
    def test_moves_own_pid_into_its_scope(self):
        how, detail = watch_scope.move("s1", "looped-lens", pid=4242)
        self.assertEqual(how, "moved", detail)
        self.assertTrue(detail.startswith("shoal-watch-looped-lens-4242.scope (was "), detail)
        a = self.argv()
        self.assertEqual(a[:2], ["--user", "call"])
        self.assertIn("StartTransientUnit", a)
        self.assertEqual(a[a.index("PIDs"):a.index("PIDs") + 4], ["PIDs", "au", "1", "4242"])
        self.assertEqual(a[a.index("Slice") + 2], "shoal-watch.slice")
        self.assertIn("inactive-or-failed", a)
        self.assertIn("shoal ledger-watch looped-lens@s1", a)

    def test_already_in_own_scope_is_kept(self):
        self.cg["now"] = "/user.slice/user-1000.slice/user@1000.service/shoal.slice/shoal-watch.slice/shoal-watch-x-1.scope"
        self.assertEqual(watch_scope.move("s1", "x", pid=1), ("kept", "shoal-watch-x-1.scope"))
        self.assertEqual(self.argv(), [])

    def test_a_request_leaves_the_daemons_unit_only(self):
        """A `pool reserve` from a Claude session moves; one in a unit of its own, or a login session, stays."""
        for cg in ("/user.slice/user-1000.slice/user@1000.service/app.slice/run-u1.service",
                   "/user.slice/user-1000.slice/session-4.scope", ""):
            self.cg["now"] = cg
            self.assertEqual(watch_scope.move_request("s1", "r", pid=9)[0], "off")
            self.assertEqual(self.argv(), [])
        self.cg["now"] = DAEMON_CG
        how, detail = watch_scope.move_request("s1", "r", pid=9)
        self.assertEqual(how, "moved", detail)
        self.assertTrue(detail.startswith("shoal-reserve-r-9.scope (was "), detail)
        self.assertIn("shoal pool reserve r@s1", self.argv())

    def test_a_failed_call_never_raises(self):
        self.write_stub(1, "Access denied")
        how, detail = watch_scope.move("s1", "x", pid=7)
        self.assertEqual(how, "failed")
        self.assertIn("Access denied", detail)

    def test_a_move_that_never_lands_is_a_failure(self):
        self.moves = False  # the call succeeds, the pid stays put
        with mock.patch.object(watch_scope, "SETTLE_S", 0.2):
            how, detail = watch_scope.move("s1", "x", pid=7)
        self.assertEqual(how, "failed")
        self.assertIn("still in", detail)

    def test_missing_busctl_is_off(self):
        os.environ["SHOAL_WATCH_SCOPE_BUSCTL"] = str(self.d / "nope")
        how, _ = watch_scope.move("s1", "x", pid=7)
        self.assertEqual(how, "failed")

    def test_no_cgroup_is_off(self):
        self.cg["now"] = ""
        self.assertEqual(watch_scope.move("s1", "x", pid=7)[0], "off")

    def test_unit_name_is_safe(self):
        self.assertEqual(watch_scope.unit_name("a b/c", 9), "shoal-watch-a-b-c-9.scope")
        self.assertEqual(watch_scope.own_scope(DAEMON_CG), "")


class TestLedgerWatch(Base):
    """`ledger-watch` moves only a persistent watcher, and records where it runs in its sidecar."""

    def run_watch(self, wake: str, test: bool = False) -> dict:
        sc = self.d / "w.state"
        a = argparse.Namespace(sid="nosuch-shoal", slug="r1", wake=wake, interval=120, board_interval=600,
                               no_board=True, session="abcdef12", sidecar=str(sc), spec=str(self.d / "none.json"),
                               dir=str(self.d), ledger_dir=str(self.d / "noledger"), no_sync=True, test=test)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}), redirect_stdout(io.StringIO()):
            rc = ledger_watch.cmd_ledger_watch(a)
        self.assertEqual(rc, 3)  # no ledger: it stops after arming, which is all this needs
        return ledger_watch.load_sidecar(str(sc))

    def test_persistent_watcher_moves(self):
        sc = self.run_watch("direct")
        self.assertEqual(sc["scope"], f"shoal-watch-r1-{os.getpid()}.scope")
        self.assertEqual(sc["scope_note"], "")
        self.assertIn(str(os.getpid()), self.argv())

    def test_exit_watcher_stays(self):
        sc = self.run_watch("exit")
        self.assertNotIn("scope", sc)
        self.assertEqual(self.argv(), [])

    def test_failure_is_noted_and_the_watcher_goes_on(self):
        self.write_stub(1, "no bus")
        sc = self.run_watch("direct")
        self.assertEqual(sc["scope"], "")
        self.assertIn("no bus", sc["scope_note"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
