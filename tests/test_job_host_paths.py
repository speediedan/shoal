"""A job started on this host over ssh from another host (`job run --on`, or `--place`d here) writes its log, rc and
result files under `~/shoal-jobs` here, and its meta lives on the launching host. A waiter or wait-target check on
this host must read those files (shoal/jobs.py host_paths), so a clean finish is never read as a kill (measured
2026-12-01: a chain that ended rc=0 read `UNIT-GONE-NO-STATUS`, `(no log)`, exit 1, and its wait target
`unverifiable, no rc file`). systemd is never called and ssh runs a local shell; every file lands in a scratch dir."""

import selftest_env  # noqa: F401
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import jobs  # noqa: E402
import pool_cli  # noqa: E402
import providers  # noqa: E402

SID, SLUG, NAME = "hosttest", "tl", "chain"
UNIT = jobs.unit_name(SID, SLUG, NAME)
GONE = {"LoadState": "not-found", "ActiveState": "inactive", "Result": "success"}
ACTIVE = {"LoadState": "loaded", "ActiveState": "active", "Result": "success"}


def ok(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout, "")


class Base(unittest.TestCase):
    """A scratch data root, state dir and HOME; `self.state` is swapped to model the other host's /tmp."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-hostpaths-test-")
        t = self.tmp.name
        self.home = os.path.join(t, "home")
        os.makedirs(self.home)
        self.state = os.path.join(t, "state")
        self.patches = [mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)),
                        mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(self.state, sid)),
                        mock.patch.object(jobs, "_emit", lambda *a, **k: None),
                        mock.patch.dict(os.environ, {"HOME": self.home,
                                                     "SHOAL_CONFIG": os.path.join(t, "none.toml"),
                                                     "SHOAL_SYSTEMD_USER_DIR": os.path.join(t, "units")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def host_files(self, rc="0", log="CHAIN-DONE\n", result="success exited 0", age=0.0):
        hp = jobs.remote_paths(UNIT, self.home)
        os.makedirs(os.path.dirname(hp["log"]), exist_ok=True)
        for k, v in (("log", log), ("rc", rc), ("result", result)):
            if v is not None:
                Path(hp[k]).write_text(v + ("" if v.endswith("\n") else "\n"))
                if age:
                    os.utime(hp[k], (time.time() - age, time.time() - age))
        return hp

    def wait(self, states):
        a = argparse.Namespace(sid=SID, slug=SLUG, name=NAME, unit="", poll=0, tail=5, timeout_min=0)
        with mock.patch.object(jobs, "unit_state", side_effect=list(states)), \
                mock.patch.object(jobs, "pressure_of", return_value={}), \
                mock.patch.object(jobs, "yield_for_rescan", return_value=False), \
                redirect_stdout(io.StringIO()) as out:
            rc = jobs.cmd_wait(a)
        return rc, out.getvalue()


class WaitOnTheJobsHost(Base):
    def test_clean_finish_in_host_dir_is_success_with_its_log(self):
        """The reported case: the waiter saw the unit run, then it was collected; rc 0 under ~/shoal-jobs."""
        self.host_files()
        rc, out = self.wait([ACTIVE, GONE])
        self.assertEqual(rc, 0, out)
        self.assertIn(f"JOB-VERDICT {UNIT} result=success exit=0", out)
        self.assertNotIn("UNIT-GONE", out)
        self.assertIn("CHAIN-DONE", out)
        self.assertNotIn("(no log)", out)
        self.assertIn(f"{self.home}/shoal-jobs/{UNIT}.log", out)

    def test_finish_never_seen_running_is_not_not_found(self):
        self.host_files(rc="2", result="exit-code exited 2")
        rc, out = self.wait([GONE])
        self.assertEqual(rc, 1)
        self.assertIn(f"JOB-VERDICT {UNIT} result=failed exit=2", out)

    def test_oom_in_host_dir_named(self):
        self.host_files(rc=None, result="oom-kill killed KILL")
        with mock.patch.object(jobs.time, "sleep"):
            rc, out = self.wait([ACTIVE, GONE, GONE])  # one more look, for a record that names systemd-oomd
        self.assertEqual(rc, 1)
        self.assertIn("result=oom-kill", out)

    def test_a_real_kill_still_reads_as_one(self):
        self.host_files(rc=None, result=None, log="started\n")
        rc, out = self.wait([ACTIVE, GONE])
        self.assertEqual(rc, 1)
        self.assertIn("UNIT-GONE-NO-STATUS", out)

    def test_newer_run_wins(self):
        p = jobs.paths(SID, UNIT)
        os.makedirs(p["sdir"])
        os.makedirs(p["jdir"])
        Path(p["rc"]).write_text("3\n")
        Path(p["log"]).write_text("old local run\n")
        old = time.time() - 3600
        for f in (p["rc"], p["log"]):
            os.utime(f, (old, old))
        self.host_files()
        self.assertEqual(jobs.host_paths(UNIT, p)["rc"], f"{self.home}/shoal-jobs/{UNIT}.rc")
        rc, out = self.wait([GONE])
        self.assertIn("result=success exit=0", out)
        # and the other way round: a local run newer than an old placed one reads the local files
        self.host_files(rc="0", age=7200)
        Path(p["rc"]).write_text("3\n")
        self.assertEqual(jobs.host_paths(UNIT, p)["rc"], p["rc"])
        rc, out = self.wait([GONE])
        self.assertIn("result=failed exit=3", out)

    def test_wait_target_resolves_from_host_dir(self):
        self.host_files()
        with mock.patch.object(jobs, "unit_state", return_value=GONE):
            pending, why = providers.job(NAME, SLUG, SID)
        self.assertIs(pending, False, why)
        self.assertIn("rc=0", why)


class WriterAndReaderAgree(Base):
    """A placed job's writer (pool_cli.launch -> jobs._run_remote, over an ssh that runs a local shell with the
    remote HOME) puts every status file where host_paths() on that host reads it."""

    def setUp(self):
        super().setUp()
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        self.argv_log = os.path.join(self.tmp.name, "systemd-run.argv")
        Path(bindir, "systemd-run").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {self.argv_log}\n')
        os.chmod(os.path.join(bindir, "systemd-run"), 0o755)
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=self.home)

        def fake_ssh(host, script, timeout=60):
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
        self.ssh = mock.patch.object(jobs, "_ssh", side_effect=fake_ssh)
        self.ssh.start()

    def tearDown(self):
        self.ssh.stop()
        super().tearDown()

    def test_placed_job_writes_where_the_jobs_host_reads(self):
        wt_root = os.path.join(self.home, "wt")
        os.makedirs(os.path.join(wt_root, UNIT))
        target = {"name": "far", "worktree_root": wt_root, "envs": {}, "gpus": [], "reserved_devices": [],
                  "lease_cmd": ""}
        req = {"sid": SID, "slug": SLUG, "name": NAME, "cmd": ["bash", "chain.sh"], "env": [], "memory_high": "",
               "memory_max": "", "job_slice": {"high": "", "max": ""}, "cwd": "", "url": "u", "sha": "0" * 40,
               "repo": "r", "demand": {"gpus": 0}, "class": "research", "reservation": {"id": "r1", "devices": []}}
        p = jobs.paths(SID, UNIT)
        with mock.patch.object(pool_cli, "_stage", return_value=True), redirect_stdout(io.StringIO()) as out:
            rc, info = pool_cli.launch(req, target, UNIT, p, "home")
        self.assertEqual(rc, 0, out.getvalue())
        meta = json.loads(Path(p["meta"]).read_text())
        self.assertEqual(meta["host"], "far")
        argv = Path(self.argv_log).read_text().splitlines()
        # the job's host now has the start line in its log; the reader there, with no meta, resolves to these files
        self.state = os.path.join(self.tmp.name, "far-state")
        hp = jobs.host_paths(UNIT, jobs.paths(SID, UNIT))
        self.assertEqual(hp["log"], meta["log"])
        self.assertEqual(hp["rc"], meta["rc_file"])
        self.assertIn(f"StandardOutput=append:{hp['log']}", argv)
        self.assertTrue(any(x.startswith("ExecStopPost=") and hp["result"] in x for x in argv))
        self.assertIn(f'echo "$rc" > {hp["rc"]}', argv[argv.index("/bin/bash") + 2])
        self.assertEqual((info["marker"], info["claim"], info["out"]), (hp["granted"], hp["claim"], hp["out"]))
        # the job ends cleanly: the wrapper's rc and the ExecStopPost's result land in those files
        Path(hp["rc"]).write_text("0\n")
        Path(hp["result"]).write_text("success exited 0\n")
        with open(hp["log"], "a") as fh:
            fh.write("CHAIN-DONE\n")
        rc, out = self.wait([ACTIVE, GONE])
        self.assertEqual(rc, 0, out)
        self.assertIn("result=success exit=0", out)
        self.assertIn("CHAIN-DONE", out)
        with mock.patch.object(jobs, "unit_state", return_value=GONE):
            self.assertIs(providers.job(NAME, SLUG, SID)[0], False)


class Elsewhere(Base):
    """A job started on another pool host by ssh to that host's own `shoal job run` has its unit, meta and rc file
    only there: a `job:` wait on it from here asks the other pool hosts (`job state`) instead of reading `unit not
    found and no rc file` forever (2026-12-14)."""

    def setUp(self):
        super().setUp()
        jobs._ELSEWHERE.clear()
        self.calls = []
        self.answers = {}
        route = {"ssh": "other", "cli": "shoal"}
        for p in (mock.patch.object(pool_cli, "pool_names", lambda: ["here", "hostb", "hostc"]),
                  mock.patch.object(jobs.config, "server", lambda: "here"),
                  mock.patch("routes.route", lambda h: dict(route, ssh=h) if h in ("hostb", "hostc") else None),
                  mock.patch("routes.ssh_argv", lambda r, tty=False: ["ssh", r["ssh"]])):
            p.start()
            self.patches.append(p)

    def run_stub(self, argv, **kw):
        host = next(h for h in ("hostb", "hostc") if h in argv)
        self.calls.append(host)
        self.assertIn("job state --shoal " + SID + " --unit " + UNIT, argv[-1])
        a = self.answers.get(host)
        return ok(json.dumps(a)) if a is not None else subprocess.CompletedProcess([], 255, "", "unreachable")

    def wait(self):
        with mock.patch.object(jobs, "unit_state", return_value=GONE), \
                mock.patch.object(jobs.subprocess, "run", side_effect=self.run_stub):
            return providers.job(NAME, SLUG, SID)

    def test_running_on_another_host_is_pending(self):
        self.answers = {"hostb": {"LoadState": "not-found", "ActiveState": "inactive", "rc": ""},
                        "hostc": {"LoadState": "loaded", "ActiveState": "active", "rc": ""}}
        pending, why = self.wait()
        self.assertIs(pending, True)
        self.assertIn("active on hostc", why)

    def test_finished_on_another_host_resolves_with_its_rc(self):
        self.answers = {"hostb": {"LoadState": "not-found", "ActiveState": "inactive", "rc": "0"}}
        pending, why = self.wait()
        self.assertIs(pending, False)
        self.assertIn("rc=0 on hostb", why)

    def test_no_host_knows_it_stays_unknown_and_is_cached(self):
        pending, why = self.wait()
        self.assertIsNone(pending)
        self.assertIn("not found and no rc file", why)
        self.assertEqual(self.calls, ["hostb", "hostc"])
        self.wait()  # within the TTL: no second round of ssh
        self.assertEqual(self.calls, ["hostb", "hostc"])

    def test_job_state_reads_this_hosts_own_files(self):
        self.host_files(rc="3")
        out = io.StringIO()
        with mock.patch.object(jobs, "unit_state", return_value=GONE), redirect_stdout(out):
            self.assertEqual(jobs.cmd_state(argparse.Namespace(sid=SID, unit=UNIT)), 0)
        self.assertEqual(json.loads(out.getvalue()), {"LoadState": "not-found", "ActiveState": "inactive", "rc": "3",
                                                      "result": "success exited 0"})

    def test_stopped_on_another_host_resolves_from_its_result(self):
        self.answers = {"hostb": {"LoadState": "not-found", "ActiveState": "inactive", "rc": "", "result": "success killed TERM"}}
        pending, why = self.wait()
        self.assertIs(pending, False)
        self.assertIn("ended with no exit code on hostb (unit result `success killed TERM`", why)


class Stopped(Base):
    """A stopped or killed job leaves its result line and no exit code: a wait on it is over (2026-12-17: a role slept 43
    minutes on a capture that had been stopped before the wait was written)."""

    def test_stopped_here(self):
        self.host_files(rc=None, result="success killed TERM")
        with mock.patch.object(jobs, "unit_state", return_value=GONE):
            pending, why = providers.job(NAME, SLUG, SID)
        self.assertIs(pending, False)
        self.assertIn("ended with no exit code (unit result `success killed TERM`: stopped or killed)", why)

    def test_running_again_under_the_name_is_pending(self):
        self.host_files(rc=None, result="success killed TERM")
        with mock.patch.object(jobs, "unit_state", return_value=ACTIVE):
            self.assertIs(providers.job(NAME, SLUG, SID)[0], True)

    def test_an_exit_code_is_named_before_the_result(self):
        self.host_files(rc="3", result="exit-code exited 3")
        with mock.patch.object(jobs, "unit_state", return_value=GONE):
            self.assertIn("exited rc=3", providers.job(NAME, SLUG, SID)[1])

    def test_placed_on_another_host(self):
        for st, want in (({"ActiveState": "inactive", "LoadState": "not-found", "rc": "", "result": "oom-kill killed KILL"}, False),
                         ({"ActiveState": "inactive", "LoadState": "not-found", "rc": "", "result": ""}, None)):
            with mock.patch.object(jobs, "job_host", return_value="hostb"), \
                    mock.patch.object(jobs, "remote_state_cached", return_value=st):
                self.assertIs(providers.job(NAME, SLUG, SID)[0], want)


if __name__ == "__main__":
    unittest.main(verbosity=1)
