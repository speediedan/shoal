"""A job unit spends its role's own account: systemd starts it without the caller's environment, so a provider CLI called in
it used to run on the provider's default account, and nothing named the job (2026-12-19). systemd and ssh are never called."""

import selftest_env  # noqa: F401
import argparse
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import accounts  # noqa: E402
import config  # noqa: E402
import jobs  # noqa: E402

HOME = os.path.expanduser("~")
TWO = {"accounts": {"second": {"provider": "claude", "env": {"CLAUDE_CONFIG_DIR": "~/.claude-second"}}}}
SID = "acct-20260101-000000"


class Clean(unittest.TestCase):
    """Run as from the default account, whatever account the session running the tests is on."""
    def setUp(self):
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        for var, _ in accounts.HOME_VARS.values():
            os.environ.pop(var, None)


class UnitEnv(Clean):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(config, "file_values", lambda: TWO)
        p.start()
        self.addCleanup(p.stop)

    def test_the_callers_selection_travels_home_relative(self):
        got = accounts.unit_env({"CLAUDE_CONFIG_DIR": f"{HOME}/.claude-second", "CODEX_HOME": "/srv/codex", "X": "1"})
        self.assertEqual(got, ["CLAUDE_CONFIG_DIR=~/.claude-second", "CODEX_HOME=/srv/codex"])
        self.assertEqual(accounts.expand_unit_env(got + ["A=~/x"], "/home/other"),
                         ["CLAUDE_CONFIG_DIR=/home/other/.claude-second", "CODEX_HOME=/srv/codex", "A=~/x"])
        self.assertEqual(accounts.unit_env({}), [])

    def test_names(self):
        self.assertEqual(accounts.unit_accounts(["CLAUDE_CONFIG_DIR=~/.claude-second"]), {"claude": "second"})
        self.assertEqual(accounts.unit_accounts([]), {"claude": "claude"})
        self.assertEqual(accounts.unit_accounts(["CLAUDE_CONFIG_DIR=~/.claude-second", "CLAUDE_CONFIG_DIR=~/.claude"]),
                         {"claude": "claude"})  # the last one wins, as in the unit
        self.assertEqual(accounts.unit_accounts(["CLAUDE_CONFIG_DIR=/srv/unknown"]), {"claude": "/srv/unknown"})
        with mock.patch.object(config, "file_values", lambda: {}):
            self.assertEqual(accounts.unit_accounts([]), {})

    def launch(self, env, on=""):
        seen = {}
        a = argparse.Namespace(sid=SID, slug="tl", name="j", spec="", cmd=["true"], on=on, cwd="/tmp", env=env, dry_run=True,
                               memory_high="", memory_max="", place="")
        stop = mock.patch.object(jobs, "admit", lambda *x: True), mock.patch.object(jobs, "fit_in_slice", lambda *x, **k: None), \
            mock.patch.object(jobs, "adopt_target_slice", lambda *x: None), mock.patch.object(jobs, "remote_state", lambda *x: {}), \
            mock.patch.object(jobs, "unit_state", lambda u: {}), \
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": f"{HOME}/.claude-second"}), \
            mock.patch("builtins.print", lambda *x, **k: seen.setdefault("out", []).append(" ".join(map(str, x))))
        for s in stop:
            s.start()
        try:
            self.assertEqual(jobs.cmd_run(a), 0)
        finally:
            for s in reversed(stop):
                s.stop()
        return "\n".join(seen["out"])

    def test_the_unit_gets_it(self):
        self.assertIn(f"-E CLAUDE_CONFIG_DIR={HOME}/.claude-second", self.launch(None))

    def test_env_overrides_it(self):
        out = self.launch(["CLAUDE_CONFIG_DIR=/srv/mine"])
        self.assertLess(out.index(".claude-second"), out.index("/srv/mine"))

    def test_a_job_on_another_host_gets_that_hosts_home(self):
        out = self.launch(None, on="far")
        self.assertIn(".claude-second", out)
        self.assertNotIn(f"{HOME}/.claude-second", out)


class Callers(Clean):
    def proc(self, root, pid, argv, cgroup, env=""):
        d = os.path.join(root, str(pid))
        os.makedirs(d)
        for f, v in (("cmdline", "\0".join(argv)), ("cgroup", f"0::{cgroup}\n"), ("environ", env)):
            Path(d, f).write_text(v)

    def test_cli_calls_in_job_units_are_listed_under_their_account(self):
        job = f"/user.slice/shoal.slice/shoal-jobs.slice/shoal-{SID}-tl-write.service"
        with tempfile.TemporaryDirectory() as t, mock.patch.object(config, "file_values", lambda: TWO):
            self.proc(t, 1, ["claude", "-p"], job)
            self.proc(t, 2, ["/opt/bin/claude", "-p"], job)
            self.proc(t, 3, ["claude", "-p"], job.replace("write", "read"), f"A=1\0CLAUDE_CONFIG_DIR={HOME}/.claude-second\0")
            self.proc(t, 4, ["node", "/opt/bin/codex", "exec"], f"/user.slice/shoal-{SID}-health-a.service")
            self.proc(t, 5, ["claude", "bg-spare"], "/user.slice/shoal-claude-daemon@second.service")
            self.proc(t, 6, ["claude", "attach"], "/user.slice/shoal-terminal.service")
            self.proc(t, 7, ["python3", "claude_notes.py"], job)
            self.proc(t, 8, ["claude", "-p"], job, "CLAUDE_CONFIG_DIR=/srv/unknown\0")
            got = accounts.job_callers(t)
        self.assertEqual(got, {("claude", ""): {f"shoal-{SID}-tl-write": 2}, ("claude", "second"): {f"shoal-{SID}-tl-read": 1},
                               ("codex", ""): {f"shoal-{SID}-health-a": 1},
                               ("claude", "/srv/unknown"): {f"shoal-{SID}-tl-write": 1}})


if __name__ == "__main__":
    unittest.main()
