"""A job unit's `ExecStopPost` result hook and its `ExecStart` exit-code wrapper must reach /bin/sh with their shell
variables intact on every launch path (local `systemd-run`, `job run --on` over ssh, `--place` onto another pool host
or onto home), before and after a `daemon-reload` of the user manager (shoal/jobs.py result_hook).

Measured 2026-12-02: pool-host result files read `<pid>SERVICE_RESULT <pid>EXIT_CODE <pid>EXIT_STATUS` instead of
`success killed TERM`. The ssh quoting was sound; the cause was the hook's `$$`: systemd 255 writes a transient unit's
file with every `$` doubled, and a reload while the job ran re-read the command from that file, so `$$SERVICE_RESULT`
became `$$$$SERVICE_RESULT`, systemd collapsed it to `$$SERVICE_RESULT`, and /bin/sh expanded `$$` to its pid.

systemd is never called: a small model of its command-line expansion (`$$` -> `$`, `${NAME}`, a whole-word `$NAME`)
and of that reload stands in for it, ssh runs a local bash (the remote login shell), and systemd-run and systemctl
are stubs that record their argv. Every file lands in a scratch dir."""

import selftest_env  # noqa: F401
import argparse
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import jobs  # noqa: E402
import pool_cli  # noqa: E402
import pool_reserve  # noqa: E402

SID, SLUG, NAME = "hooktest", "tl", "suite"
UNIT = jobs.unit_name(SID, SLUG, NAME)
UNIT_ENV = {"SERVICE_RESULT": "success", "EXIT_CODE": "killed", "EXIT_STATUS": "TERM"}
WANT = "success killed TERM"
OLD_HOOK = "ExecStopPost=/bin/sh -c 'echo \"$$SERVICE_RESULT $$EXIT_CODE $$EXIT_STATUS\" > \"{path}\"'"


# ---- a model of systemd's handling of a transient unit's command line ------------------------------------------

def _expand_word(w: str, env: dict) -> str:
    """systemd's in-word expansion (replace_env, no braceless names): `$$` -> `$`, `${NAME}` -> its value (empty
    when unset); any other `$` stays as it is."""
    out, i = [], 0
    while i < len(w):
        if w[i] == "$" and i + 1 < len(w):
            if w[i + 1] == "$":
                out.append("$")
                i += 2
                continue
            if w[i + 1] == "{":
                j = w.find("}", i + 2)
                if j > 0:
                    out.append(env.get(w[i + 2:j], ""))
                    i = j + 1
                    continue
        out.append(w[i])
        i += 1
    return "".join(out)


def systemd_expand(argv: list[str], env: dict) -> list[str]:
    """replace_env_argv: a whole-word `$NAME` is replaced by its value split into words; every other word is
    expanded in place."""
    out = []
    for w in argv:
        if w.startswith("$") and len(w) > 1 and w[1] not in "{$":
            out += env.get(w[1:], "").split()
        else:
            out.append(_expand_word(w, env))
    return out


def reloaded(argv: list[str]) -> list[str]:
    """The command as a `daemon-reload` reads it back from the transient unit file systemd 255 wrote (every `$`
    doubled; the unit-file parser keeps them raw until exec)."""
    return [w.replace("$", "$$") for w in argv]


def hook_argv(argv: list[str]) -> list[str]:
    """The ExecStopPost command a systemd-run argv carries, unquoted as systemd-run's property parser does."""
    vals = [argv[i + 1] for i, x in enumerate(argv[:-1]) if x == "-p" and argv[i + 1].startswith("ExecStopPost=")]
    assert len(vals) == 1, argv
    return shlex.split(vals[0][len("ExecStopPost="):])


def exec_start(argv: list[str]) -> list[str]:
    """The unit's command: systemd-run passes everything from the wrapper on to the unit as it is."""
    return argv[argv.index("/bin/bash"):]


def run_as_systemd(cmd: list[str], reload: bool, env: dict | None = None, cwd: str | None = None) -> int:
    """Run a unit command as systemd would exec it (optionally after a reload), with the unit's environment."""
    cmd = systemd_expand(reloaded(cmd) if reload else cmd, UNIT_ENV)
    return subprocess.run(cmd, env=dict(env or os.environ, **UNIT_ENV), cwd=cwd, capture_output=True,
                          timeout=60).returncode


class Model(unittest.TestCase):
    """The model reproduces the 2026-12-02 line with the old hook, and the new hook reads the same either way."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-hook-test-")
        self.res = os.path.join(self.tmp.name, "u.result")

    def tearDown(self):
        self.tmp.cleanup()

    def hook_line(self, prop: str, reload: bool) -> str:
        run_as_systemd(shlex.split(prop[len("ExecStopPost="):]), reload)
        return Path(self.res).read_text().strip()

    def test_old_hook_breaks_only_after_a_reload(self):
        old = OLD_HOOK.format(path=self.res)
        self.assertEqual(self.hook_line(old, reload=False), WANT)
        line = self.hook_line(old, reload=True)
        self.assertRegex(line, r"^\d+SERVICE_RESULT \d+EXIT_CODE \d+EXIT_STATUS$")
        self.assertEqual(jobs.unit_result(line), "")

    def test_new_hook_reads_the_same_before_and_after_a_reload(self):
        new = jobs.result_hook(self.res)[1]
        self.assertNotIn("$$", new)
        for reload in (False, True):
            with self.subTest(reload=reload):
                self.assertEqual(self.hook_line(new, reload), WANT)


def run_args(**kw):
    a = dict(sid=SID, slug=SLUG, name=NAME, on="", place="", cwd="", env=[], memory_high="", memory_max=None,
             dry_run=False, spec="", job_class="ci", cmd=["--", "sh", "-c", "exit 3"])
    a.update(kw)
    return argparse.Namespace(**a)


class Paths(unittest.TestCase):
    """Each launch path's systemd-run argv, as systemd-run receives it, keeps the hook's and the wrapper's
    variables for /bin/sh, with and without a reload."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-hook-test-")
        t = self.tmp.name
        self.rhome = os.path.join(t, "rhome")
        self.work = os.path.join(self.rhome, "work")
        os.makedirs(self.work)
        bindir = os.path.join(t, "bin")
        os.makedirs(bindir)
        self.argv_log = os.path.join(t, "systemd-run.argv")
        Path(bindir, "systemd-run").write_text(f"#!/bin/sh\nprintf '%s\\0' \"$@\" > {shlex.quote(self.argv_log)}\n")
        Path(bindir, "systemctl").write_text("#!/bin/sh\nexit 0\n")
        for f in ("systemd-run", "systemctl"):
            os.chmod(os.path.join(bindir, f), 0o755)
        self.env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=self.rhome)
        self.patches = [mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)),
                        mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(t, "state", sid)),
                        mock.patch.object(jobs, "_emit", lambda *a, **k: None),
                        mock.patch.object(jobs, "_ssh", side_effect=self.fake_ssh),
                        mock.patch.dict(os.environ, {"SHOAL_CONFIG": os.path.join(t, "none.toml"),
                                                     "SHOAL_SYSTEMD_USER_DIR": os.path.join(t, "units")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def fake_ssh(self, host, script, timeout=60):
        """`ssh host '<script>'`: the remote login shell parses and expands the script once."""
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.env, timeout=60)

    def remote_argv(self) -> list[str]:
        return Path(self.argv_log).read_bytes().decode().split("\0")[:-1]

    def local(self, fn):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(jobs, "unit_state", return_value={"ActiveState": "inactive"}), \
                mock.patch.object(jobs.subprocess, "run", side_effect=fake_run), \
                redirect_stdout(io.StringIO()) as out:
            rc = fn()
        self.assertEqual(rc, 0, out.getvalue())
        return next(c for c in calls if c and c[0] == "systemd-run")

    def check(self, argv: list[str], files: dict, rc_want: int, cwd: str, claim: str = ""):
        """The exact hook systemd-run got, then the hook and the wrapper run as systemd would, both ways."""
        self.assertIn(jobs.result_hook(files["result"])[1], argv)
        for reload in (False, True):
            with self.subTest(reload=reload):
                for k in ("rc", "result"):
                    Path(files[k]).unlink(missing_ok=True)
                if claim:
                    shutil.rmtree(claim, ignore_errors=True)
                self.assertEqual(run_as_systemd(exec_start(argv), reload, self.env, cwd), rc_want)
                self.assertEqual(Path(files["rc"]).read_text().strip(), str(rc_want))
                run_as_systemd(hook_argv(argv), reload, self.env)
                line = Path(files["result"]).read_text().strip()
                self.assertEqual(line, WANT)
                self.assertEqual(jobs.unit_result(line), "success")

    def test_local(self):
        argv = self.local(lambda: jobs.cmd_run(run_args(cwd=self.work)))
        self.check(argv, jobs.paths(SID, UNIT), 3, self.work)

    def test_on_over_ssh(self):
        with redirect_stdout(io.StringIO()) as out:
            rc = jobs.cmd_run(run_args(on="fakehost", cwd=self.work))
        self.assertEqual(rc, 0, out.getvalue())
        self.check(self.remote_argv(), jobs.remote_paths(UNIT, self.rhome), 3, self.work)

    def placed(self, remote: bool):
        wt_root = os.path.join(self.rhome, "wt")
        os.makedirs(os.path.join(wt_root, UNIT), exist_ok=True)
        target = {"name": "far" if remote else "home", "worktree_root": wt_root, "envs": {}, "gpus": [],
                  "reserved_devices": [], "lease_cmd": ""}
        req = {"sid": SID, "slug": SLUG, "name": NAME, "cmd": ["sh", "-c", "exit 4"], "env": [], "memory_high": "",
               "memory_max": "", "job_slice": {"high": "", "max": ""}, "cwd": self.work, "url": "u", "sha": "0" * 40,
               "repo": "r", "demand": {"gpus": 0}, "class": "research", "reservation": {"id": "r1", "devices": []}}
        p = jobs.paths(SID, UNIT)
        with mock.patch.object(pool_cli, "_stage", return_value=True):
            if remote:
                with redirect_stdout(io.StringIO()) as out:
                    rc, info = pool_cli.launch(req, target, UNIT, p, "home")
                self.assertEqual(rc, 0, out.getvalue())
                return self.remote_argv(), jobs.remote_paths(UNIT, self.rhome), info
            box = {}

            def go():
                rc, box["info"] = pool_cli.launch(req, target, UNIT, p, "home")
                return rc
            return self.local(go), p, box["info"]

    def test_placed_on_another_host(self):
        argv, files, info = self.placed(remote=True)
        self.check(argv, files, 4, os.path.join(self.rhome, "wt", UNIT), info["claim"])
        self.assertTrue(os.path.exists(info["marker"]))  # the placed inner script ran too

    def test_placed_on_home(self):
        argv, files, info = self.placed(remote=False)
        self.check(argv, files, 4, self.work, info["claim"])


class Readers(unittest.TestCase):
    """A malformed result line is read as a unit that ended with no exit code, never a crash or a result word."""

    def test_unit_result(self):
        for text, want in (("success killed TERM\n", "success"), ("oom-kill killed KILL", "oom-kill"),
                           ("exit-code exited 1", "exit-code"), ("", ""), ("  \n", ""), (None, ""),
                           ("3209848SERVICE_RESULT 3209848EXIT_CODE 3209848EXIT_STATUS", ""),
                           ("$SERVICE_RESULT $EXIT_CODE", ""), ("\x00\xff", "")):
            self.assertEqual(jobs.unit_result(text), want, text)

    def test_wait_local_reads_a_malformed_line_as_no_status(self):
        with tempfile.TemporaryDirectory(prefix="shoal-hook-test-") as t, \
                mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)), \
                mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(t, "state", sid)), \
                mock.patch.object(jobs, "_emit", lambda *a, **k: None), \
                mock.patch.dict(os.environ, {"HOME": t}):
            p = jobs.paths(SID, UNIT)
            os.makedirs(os.path.dirname(p["result"]), exist_ok=True)
            Path(p["result"]).write_text("725665SERVICE_RESULT 725665EXIT_CODE 725665EXIT_STATUS\n")
            a = argparse.Namespace(sid=SID, slug=SLUG, name=NAME, unit="", poll=0, tail=5, timeout_min=0)
            gone = {"LoadState": "not-found", "ActiveState": "inactive", "Result": "success"}
            active = dict(gone, LoadState="loaded", ActiveState="active")
            with mock.patch.object(jobs, "unit_state", side_effect=[active, gone]), \
                    mock.patch.object(jobs, "pressure_of", return_value={}), \
                    mock.patch.object(jobs, "yield_for_rescan", return_value=False), \
                    redirect_stdout(io.StringIO()) as out:
                rc = jobs.cmd_wait(a)
        self.assertEqual(rc, 1)
        self.assertIn(f"JOB-VERDICT {UNIT} UNIT-GONE-NO-STATUS", out.getvalue())
        self.assertNotIn("SERVICE_RESULT", out.getvalue())

    def test_a_malformed_line_is_never_an_oom_kill(self):
        self.assertEqual(jobs.unit_result("1572484SERVICE_RESULT oom-kill"), "")


class ReservationEnd(unittest.TestCase):
    """pool_reserve.job_ended: a malformed line still ends a `--until job:` reservation, with no exit code."""

    def test_malformed_result_ends_with_no_exit_code(self):
        with tempfile.TemporaryDirectory(prefix="shoal-hook-test-") as t, \
                mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)), \
                mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(t, "state", sid)), \
                mock.patch.object(jobs, "unit_state", return_value={"ActiveState": "inactive"}), \
                mock.patch.dict(os.environ, {"HOME": t}):
            hp = jobs.remote_paths(UNIT, t)
            os.makedirs(os.path.dirname(hp["result"]))
            Path(hp["result"]).write_text("3209848SERVICE_RESULT 3209848EXIT_CODE 3209848EXIT_STATUS\n")
            why = pool_reserve.job_ended(SID, SLUG, NAME)
            self.assertEqual(why, "ended with no exit code (unit result unreadable: stopped or killed)")
            Path(hp["result"]).write_text("success killed TERM\n")
            self.assertIn("`success killed TERM`", pool_reserve.job_ended(SID, SLUG, NAME))


if __name__ == "__main__":
    unittest.main(verbosity=1)
