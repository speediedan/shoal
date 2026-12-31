"""Lane job memory ceilings (shoal/jobs.py, shoal/pool.py): the per-job MemoryMax, the shared shoal-jobs.slice
written once per host, its shell twin for a job started over ssh, the `result=oom-kill` verdict, and MemorySwapMax=0
(`--no-swap`, the default for a research GPU job), fitting a job inside the slice (its caps, the usage check on a
declared `--memory-gib`) and the slice's own MemorySwapMax=0 (`[jobs] slice_swap`). systemd is never called:
systemctl and systemd-run are mocked or stubbed, cgroup reads use a fake tree, and every file lands in a scratch dir."""

import selftest_env  # noqa: F401
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import config  # noqa: E402
import jobs  # noqa: E402
import pool  # noqa: E402


class Spec:
    def __init__(self, placement):
        self.features = {"placement": placement}


def ok(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout, "")


class Sizes(unittest.TestCase):
    def test_memory_size(self):
        for v, want in ((0, ""), ("0", ""), ("", ""), (None, ""), (False, ""), ("infinity", ""), (16, "16G"),
                        (1.5, "1.5G"), ("16", "16G"), ("16g", "16G"), ("512M", "512M"), ("25%", "25%"),
                        ("0%", ""), ("lots", None), ("-1G", None), (True, None)):
            self.assertEqual(pool.memory_size(v), want, v)

    def test_feature_defaults_and_overrides(self):
        f = pool.feature(None)
        self.assertEqual((f["job_memory_max"], f["jobs_slice_memory_high"], f["jobs_slice_memory_max"]),
                         ("16G", "18G", "20G"))
        f = pool.feature(Spec({"job_memory_max": 0, "jobs_slice_memory_high": "30G", "jobs_slice_memory_max": "bad"}))
        self.assertEqual((f["job_memory_max"], f["jobs_slice_memory_high"], f["jobs_slice_memory_max"]),
                         ("", "30G", "20G"))
        self.assertEqual(f["ci_budget_min"], 90.0)

    def test_host_config_wins(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d, "host.toml")
            cfg.write_text('[jobs]\nmemory_max = "8G"\nslice_memory_max = 0\n')
            with mock.patch.dict(os.environ, {"SHOAL_CONFIG": str(cfg)}):
                lim = jobs.memory_limits(Spec({"job_memory_max": "12G", "jobs_slice_memory_high": "30G"}))
        self.assertEqual(lim, {"job_memory_max": "8G", "jobs_slice_memory_high": "30G", "jobs_slice_memory_max": "",
                               "jobs_slice_reserve": "4G"})


class Slice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = os.path.join(self.tmp.name, "systemd", "user")
        self.path = os.path.join(self.d, jobs.JOBS_SLICE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_written_once_and_reloaded_only_when_written(self):
        with mock.patch.object(jobs, "_systemctl", return_value=ok()) as sc:
            self.assertEqual(jobs.ensure_slice("18G", "20G", self.d, reload=True), jobs.JOBS_SLICE)
            self.assertEqual(sc.call_args_list, [mock.call("daemon-reload"), mock.call(
                "set-property", "--runtime", jobs.JOBS_SLICE, "MemoryHigh=18G", "MemoryMax=20G", "MemorySwapMax=0")])
            text = Path(self.path).read_text()
            self.assertIn("MemoryHigh=18G\n", text)
            self.assertIn("MemoryMax=20G\n", text)
            self.assertTrue(text.startswith(jobs.SLICE_MARK))
            jobs.ensure_slice("18G", "20G", self.d, reload=True)        # unchanged: no write, no reload
            self.assertEqual(sc.call_count, 2)
            jobs.ensure_slice("18G", "24G", self.d, reload=True)        # its own file with new limits: rewritten
            self.assertEqual(sc.call_count, 4)                          # reloaded and applied to the live slice
            self.assertIn("MemoryMax=24G\n", Path(self.path).read_text())
            Path(self.path).write_text("[Slice]\nMemoryMax=4G\n")      # the operator's own file: left alone
            jobs.ensure_slice("18G", "20G", self.d, reload=True)
            self.assertEqual(sc.call_count, 4)                          # nor reloaded, nor changed live
            self.assertEqual(Path(self.path).read_text(), "[Slice]\nMemoryMax=4G\n")

    def test_off_means_no_slice(self):
        with mock.patch.object(jobs, "_systemctl", return_value=ok()) as sc:
            self.assertEqual(jobs.ensure_slice("", "", self.d, reload=True), "")
            self.assertEqual(jobs.ensure_slice_script("", ""), "")
        sc.assert_not_called()
        self.assertFalse(os.path.exists(self.path))

    def test_env_override_skips_reload(self):
        with mock.patch.dict(os.environ, {"SHOAL_SYSTEMD_USER_DIR": self.d}), \
                mock.patch.object(jobs, "_systemctl", return_value=ok()) as sc:
            jobs.ensure_slice("18G", "20G")
        sc.assert_not_called()
        self.assertTrue(os.path.exists(self.path))

    def test_shell_twin_matches(self):
        """The remote snippet writes the same file, idempotently, and leaves the operator's own file alone."""
        sh = jobs.ensure_slice_script("18G", "20G") + " && echo started"
        env = dict(os.environ, SHOAL_SYSTEMD_USER_DIR=self.d)
        for _ in range(2):
            r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True, env=env)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "started"), r.stderr)
            self.assertEqual(Path(self.path).read_text(), jobs.slice_unit_text("18G", "20G"))
        Path(self.path).write_text("[Slice]\nMemoryMax=4G\n")
        subprocess.run(["bash", "-c", sh], capture_output=True, text=True, env=env)
        self.assertEqual(Path(self.path).read_text(), "[Slice]\nMemoryMax=4G\n")

    def test_remote_launch_creates_only(self):
        """A remote launch writes the slice only where none exists: a peer's slice, marked or not, keeps its own limits
        (a launcher's 32G/38G once replaced a peer's 80G/96G)."""
        env = dict(os.environ, SHOAL_SYSTEMD_USER_DIR=self.d)
        sh = jobs.ensure_slice_script("32G", "38G", create_only=True) + " && echo started"
        r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "started"), r.stderr)
        self.assertEqual(Path(self.path).read_text(), jobs.slice_unit_text("32G", "38G"))
        own = jobs.slice_unit_text("80G", "96G")
        Path(self.path).write_text(own)
        r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "started"), r.stderr)
        self.assertEqual(Path(self.path).read_text(), own)


def run_args(**kw):
    a = dict(sid="memtest", slug="tl", name="suite", on="", place="", cwd="", env=[], memory_high="24G",
             memory_max=None, dry_run=False, spec="", job_class="ci", swap=None, needs="cpu",
             cmd=["--", "pytest", "-x"])
    a.update(kw)
    return argparse.Namespace(**a)


class RunCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.units = os.path.join(t, "units")
        self.patches = [mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)),
                        mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(t, "state", sid)),
                        mock.patch.object(jobs, "_emit", lambda *a, **k: None),
                        mock.patch.dict(os.environ, {"SHOAL_CONFIG": os.path.join(t, "none.toml"),
                                                     "SHOAL_SYSTEMD_USER_DIR": self.units})]
        for p in self.patches:
            p.start()
        self.config_writes = 0

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def host_config(self, text):
        """Write the host config, each write with its own mtime: config.file_values caches by mtime, and two writes
        inside one filesystem timestamp tick would read as the first."""
        path = Path(self.tmp.name, "none.toml")
        path.write_text(text)
        self.config_writes += 1
        os.utime(path, (1_000_000 + self.config_writes, 1_000_000 + self.config_writes))

    def start(self, a):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return ok()
        with mock.patch.object(jobs, "unit_state", return_value={"ActiveState": "inactive"}), \
                mock.patch.object(jobs.subprocess, "run", side_effect=fake_run), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()):
            rc = jobs.cmd_run(a)
        return rc, calls, out.getvalue()


class Run(RunCase):
    def test_default_ceilings(self):
        rc, calls, out = self.start(run_args())
        self.assertEqual(rc, 0, out)
        argv = calls[-1]
        self.assertEqual(argv[0], "systemd-run")
        self.assertEqual(argv[argv.index("--slice") + 1], jobs.JOBS_SLICE)
        self.assertIn("MemoryMax=16G", argv)
        self.assertIn("MemoryHigh=18G", argv)  # the 24G default, capped at the slice's MemoryHigh
        hook = next(x for x in argv if x.startswith("ExecStopPost="))
        self.assertIn('"$SERVICE_RESULT $EXIT_CODE $EXIT_STATUS"', hook)
        self.assertNotIn("$$", hook)  # a reload doubles each `$`: see tests/test_job_result_hook.py
        self.assertIn(jobs.paths("memtest", jobs.unit_name("memtest", "tl", "suite"))["result"], hook)
        self.assertIn("MemoryMax=20G", Path(self.units, jobs.JOBS_SLICE).read_text())
        meta = json.loads(Path(jobs.paths("memtest", argv[argv.index("--unit") + 1])["meta"]).read_text())
        self.assertEqual((meta["memory_max"], meta["slice"]["max"], meta["slice"]["high"]), ("16G", "20G", "18G"))
        self.assertEqual((meta["memory_high"], meta["memory_requested"]), ("18G", {"high": "24G", "max": "16G"}))
        self.assertEqual((meta["slice"]["swap"], meta["slice"]["reserve"]), (False, "4G"))
        self.assertIn("MemorySwapMax=0\n", Path(self.units, jobs.JOBS_SLICE).read_text())

    def test_off(self):
        self.host_config('[jobs]\nslice_memory_high = ""\nslice_memory_max = 0\n')
        rc, calls, out = self.start(run_args(memory_max="0"))
        self.assertEqual(rc, 0, out)
        argv = calls[-1]
        self.assertNotIn("--slice", argv)
        self.assertFalse(any(x.startswith("MemoryMax=") for x in argv))
        self.assertFalse(os.path.exists(os.path.join(self.units, jobs.JOBS_SLICE)))

    def test_explicit_and_bad_sizes(self):
        self.host_config('[jobs]\nslice_memory_max = "64G"\n')
        rc, calls, _ = self.start(run_args(memory_max="40G"))
        self.assertIn("MemoryMax=40G", calls[-1])
        rc, calls, out = self.start(run_args(name="badh", memory_high="lots"))
        self.assertEqual(rc, 1)
        self.assertIn("--memory-high 'lots' is not a size", out)
        rc, calls, out = self.start(run_args(name="bad", memory_max="huge"))
        self.assertEqual(rc, 1)
        self.assertIn("not a size", out)

    def test_remote_start_writes_slice_there(self):
        """--on: the ssh script creates the slice on the remote host when it has none, before systemd-run (run here
        with stubs)."""
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        log = os.path.join(self.tmp.name, "systemd-run.argv")
        Path(bindir, "systemd-run").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\n')
        os.chmod(os.path.join(bindir, "systemd-run"), 0o755)
        rhome = os.path.join(self.tmp.name, "rhome")
        os.makedirs(os.path.join(rhome, "work"))
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=rhome)

        def fake_ssh(host, script, timeout=60):
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
        a = run_args(on="fakehost", cwd=os.path.join(rhome, "work"))
        idle = dict(usage(0), running=False, live_high_bytes=None)  # no slice running there yet: none is read live
        with mock.patch.object(jobs, "_ssh", side_effect=fake_ssh), redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(jobs, "slice_usage", return_value=idle):
            rc = jobs.cmd_run(a)
        self.assertEqual(rc, 0, out.getvalue())
        argv = Path(log).read_text().splitlines()
        self.assertEqual(argv[argv.index("--slice") + 1], jobs.JOBS_SLICE)
        self.assertIn("MemoryMax=16G", argv)
        self.assertTrue(any(x.startswith("ExecStopPost=") and f"{rhome}/shoal-jobs/" in x for x in argv))
        self.assertIn("MemoryMax=20G", Path(self.units, jobs.JOBS_SLICE).read_text())


class NoSwap(RunCase):
    """MemorySwapMax=0 on the unit: `--no-swap`, or by default a `--class research` job that asks for GPUs, local,
    --on and placed alike; recorded in the meta and shown by `job status`."""

    def meta_of(self, argv):
        return json.loads(Path(jobs.paths("memtest", argv[argv.index("--unit") + 1])["meta"]).read_text())

    def test_ci_and_research_cpu_keep_swap(self):
        for kw in ({}, {"needs": "gpu:2"}, {"job_class": "research"}, {"name": "r2", "job_class": "research", "needs": "x"}):
            rc, calls, out = self.start(run_args(**kw))
            self.assertEqual(rc, 0, out)
            self.assertFalse(any(x.startswith("MemorySwapMax") for x in calls[-1]), kw)
            self.assertEqual((self.meta_of(calls[-1])["no_swap"], self.meta_of(calls[-1])["swap_reason"]), (False, ""))

    def test_research_gpu_default(self):
        rc, calls, out = self.start(run_args(job_class="research", needs="gpu:2:amd"))
        self.assertEqual(rc, 0, out)
        self.assertIn("MemorySwapMax=0", calls[-1])
        self.assertIn("MemoryHigh=18G", calls[-1])
        meta = self.meta_of(calls[-1])
        self.assertEqual((meta["no_swap"], meta["swap_reason"]), (True, "research GPU job default"))
        with mock.patch.object(jobs, "unit_state", return_value={"ActiveState": "inactive", "SubState": "dead"}), \
                redirect_stdout(io.StringIO()) as st:
            jobs.cmd_status(argparse.Namespace(sid="memtest", slug=""))
        self.assertIn("swap=off (research GPU job default)", st.getvalue())

    def test_flags_win(self):
        rc, calls, _ = self.start(run_args(job_class="research", needs="gpu", swap=True))
        self.assertFalse(any(x.startswith("MemorySwapMax") for x in calls[-1]))
        self.assertEqual(self.meta_of(calls[-1])["swap_reason"], "--swap")
        rc, calls, _ = self.start(run_args(name="ci2", swap=False))
        self.assertIn("MemorySwapMax=0", calls[-1])
        self.assertEqual(self.meta_of(calls[-1])["swap_reason"], "--no-swap")

    def test_host_config_turns_the_default_off(self):
        self.host_config('[jobs]\nresearch_gpu_no_swap = false\n')
        rc, calls, _ = self.start(run_args(job_class="research", needs="gpu:1"))
        self.assertFalse(any(x.startswith("MemorySwapMax") for x in calls[-1]))
        self.assertEqual(self.meta_of(calls[-1])["swap_reason"], "[jobs] research_gpu_no_swap = false")
        rc, calls, _ = self.start(run_args(name="n2", job_class="research", needs="gpu:1", swap=False))
        self.assertIn("MemorySwapMax=0", calls[-1])

    def test_parser(self):
        import argparse as ap
        top = ap.ArgumentParser()
        jobs.add_parsers(top.add_subparsers(dest="cmd"))
        base = ["job", "run", "--shoal", "x", "--slug", "s", "--name", "n"]
        self.assertIsNone(top.parse_args(base + ["--", "true"]).swap)
        self.assertIs(top.parse_args(base + ["--no-swap", "--", "true"]).swap, False)
        self.assertIs(top.parse_args(base + ["--swap", "--", "true"]).swap, True)
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            top.parse_args(base + ["--swap", "--no-swap", "--", "true"])

    def test_remote_and_placed_launch(self):
        """--on: the ssh script's systemd-run carries it; a placed launch passes the request's choice through."""
        a = run_args(on="fakehost", cwd="/w", dry_run=True, job_class="research", needs="gpu:1")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(jobs.cmd_run(a), 0)
        self.assertIn("MemorySwapMax=0", out.getvalue())
        import pool_cli
        req = {"sid": "memtest", "slug": "tl", "name": "pl", "cmd": ["true"], "env": [], "memory_high": "60G",
               "memory_max": "", "job_slice": {"high": "", "max": ""}, "cwd": "/w", "class": "research",
               "demand": pool.demand("gpu:1", job_class="research"), "no_swap": True,
               "swap_reason": "research GPU job default", "reservation": {"id": "r1", "devices": [{"uuid": "GPU-0", "vendor": "amd"}]}}
        target = {"name": "home", "lease_cmd": "lease", "gpus": [], "reserved_devices": [], "worktree_root": ""}
        unit = jobs.unit_name("memtest", "tl", "pl")
        with redirect_stdout(io.StringIO()) as out:
            rc, _ = pool_cli.launch(req, target, unit, jobs.paths("memtest", unit), "home", dry_run=True)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("MemorySwapMax=0", out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            pool_cli.launch(dict(req, no_swap=False), target, unit, jobs.paths("memtest", unit), "home", dry_run=True)
        self.assertNotIn("MemorySwapMax", out.getvalue())


class LargePages(RunCase):
    """NUMPY_MADVISE_HUGEPAGE=0 for a job on a host with hardly any free 2 MB pages (PAGES_SH)."""

    def test_who_gets_it(self):
        def script_of(**kw):
            rc, calls, out = self.start(run_args(**kw))
            self.assertEqual(rc, 0, out)
            return calls[-1][calls[-1].index("-c") + 1]
        script = script_of()
        self.assertIn("export NUMPY_MADVISE_HUGEPAGE=0", script)
        self.assertNotIn("${", script)  # systemd would expand it (wrapper_script)
        self.assertNotIn("$$", script)
        self.assertNotIn("%", script)
        self.assertIn("NUMPY_MADVISE_HUGEPAGE", script_of(name="n0", threads=0))
        self.assertNotIn("NUMPY_MADVISE_HUGEPAGE", script_of(name="nci", ci_env="x"))

    def test_by_the_hosts_free_blocks(self):
        t = Path(self.tmp.name)
        buddy = t / "buddyinfo"
        env = {k: v for k, v in os.environ.items() if k != "NUMPY_MADVISE_HUGEPAGE"}

        def got(*zones, **extra):
            buddy.write_text("".join(f"Node {i}, zone {z:>8} {' '.join(map(str, n))}\n" for i, (z, n) in enumerate(zones)))
            with mock.patch.object(jobs, "buddyinfo_path", return_value=str(buddy)):
                script = jobs.wrapper_script(str(t / "rc"), pages=True)
            r = subprocess.run(["/bin/bash", "-c", script, "shoal-job", "sh", "-c", 'echo "got [$NUMPY_MADVISE_HUGEPAGE]"; exit 3'],
                               capture_output=True, text=True, env=dict(env, **extra))
            self.assertEqual((r.returncode, (t / "rc").read_text().strip()), (3, "3"), r.stderr)
            return r.stdout.splitlines()
        none = [17626, 71489, 66627, 49532, 26149, 11905, 4369, 1205, 271]
        out = got(("DMA32", none + [900, 900]), ("Normal", none + [0, 0]))
        self.assertEqual(out[-1], "got [0]")
        self.assertIn("(0 free blocks of 2 MB", out[0])
        self.assertEqual(got(("Normal", none + [1, 255]))[-1], "got [0]")  # 511
        self.assertEqual(got(("Normal", none + [0, 256])), ["got []"])  # 512
        self.assertEqual(got(("Normal", none + [100, 100]), ("Normal", none + [12, 100])), ["got []"])  # both nodes count
        self.assertEqual(got(("Normal", none + [0, 0]), NUMPY_MADVISE_HUGEPAGE="1"), ["got [1]"])
        self.assertEqual(got(("DMA32", none + [0, 0])), ["got []"])  # no such zone: not judged
        with mock.patch.object(jobs, "buddyinfo_path", return_value=str(t / "none")):
            r = subprocess.run(["/bin/bash", "-c", jobs.wrapper_script(str(t / "rc"), threads=True, pages=True), "shoal-job", "true"],
                               capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, "HUGEPAGE" in r.stdout), (0, False), r.stderr)


class Threads(RunCase):
    """OMP_NUM_THREADS for a job nothing sets it for (THREADS_SH), and `--threads`."""

    def script_of(self, **kw):
        rc, calls, out = self.start(run_args(**kw))
        self.assertEqual(rc, 0, out)
        argv = calls[-1]
        return argv, argv[argv.index("-c") + 1]

    def test_who_sets_it(self):
        _, script = self.script_of()
        self.assertIn("OMP_NUM_THREADS=$t", script)
        self.assertNotIn("${", script)  # systemd would expand it (wrapper_script)
        self.assertNotIn("$$", script)
        for kw in ({"threads": 0}, {"env": ["OMP_NUM_THREADS=3"]}, {"ci_env": "x"}):
            argv, script = self.script_of(name="n" + next(iter(kw)), **kw)
            self.assertNotIn("OMP_NUM_THREADS", script, kw)
            self.assertEqual(argv.count("OMP_NUM_THREADS=3"), int("env" in kw))
        self.assertEqual(jobs.thread_choice(run_args(cpu_heavy=True)), "")  # placed jobs only (cmd_run)
        argv, script = self.script_of(name="n8", threads=8)
        self.assertIn("OMP_NUM_THREADS=8", argv)
        self.assertNotIn("OMP_NUM_THREADS", script)
        self.assertEqual(self.start(run_args(threads=-1))[0], 1)

    def test_the_share(self):
        """Run the script against a fake slice: 16 cores over the jobs that hold 1 GiB or more, and never under 4."""
        t = Path(self.tmp.name)
        own = Path("/proc/self/cgroup").read_text().splitlines()[0].split(":", 2)[2]
        slice_ = (t / "cg" / own.lstrip("/")).parent
        (t / "cg" / own.lstrip("/")).mkdir(parents=True)
        (t / "bin").mkdir()
        (t / "bin" / "lscpu").write_text("#!/bin/sh\necho '# Core,Socket'\nfor i in $(seq 0 15); do echo $i,0; echo $i,0; done\n")
        (t / "bin" / "lscpu").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "OMP_NUM_THREADS"}
        env["PATH"] = f"{t / 'bin'}:{env['PATH']}"
        with mock.patch.object(jobs, "cgroup_root", return_value=str(t / "cg")):
            script = jobs.wrapper_script(str(t / "rc"), threads=True)

        def got(**extra):
            r = subprocess.run(["/bin/bash", "-c", script, "shoal-job", "sh", "-c", "echo got $OMP_NUM_THREADS; exit 3"],
                               capture_output=True, text=True, env=dict(env, **extra))
            self.assertEqual((r.returncode, (t / "rc").read_text().strip()), (3, "3"), r.stderr)
            return r.stdout.splitlines()
        self.assertEqual(got()[-1], "got 16")
        for i, gib_ in enumerate((14, 14, 0.5)):  # the last one is a watcher that holds next to nothing
            (slice_ / f"shoal-a-b-{i}.service").mkdir()
            (slice_ / f"shoal-a-b-{i}.service" / "memory.current").write_text(f"{int(gib_ * GIB)}\n")
        out = got()
        self.assertEqual(out[-1], "got 5")
        self.assertIn("16 cores, 3 job(s) at work", out[0])
        for i in range(3, 9):
            (slice_ / f"shoal-a-b-{i}.service").mkdir()
            (slice_ / f"shoal-a-b-{i}.service" / "memory.current").write_text(f"{2 * GIB}\n")
        self.assertEqual(got()[-1], "got 4")
        self.assertEqual(got(OMP_NUM_THREADS="12"), ["got 12"])


class Critical(RunCase):
    def test_the_unit_the_record_and_the_status(self):
        rc, _, out = self.start(run_args(critical="the final check"))
        self.assertEqual(rc, 1)
        self.assertIn("--critical needs --memory-gib", out)
        with mock.patch.object(jobs, "slice_usage", return_value=dict(usage(0), live_high_bytes=None)):
            rc, calls, out = self.start(run_args(critical="the final check", memory_gib=12, memory_high=None))
        self.assertEqual(rc, 0, out)
        for want in ("CPUWeight=1000", "OOMScoreAdjust=0", "MemoryLow=12G"):
            self.assertIn(want, calls[-1])
        with mock.patch.object(jobs, "unit_state", return_value={"ActiveState": "inactive", "SubState": "dead"}), \
                redirect_stdout(io.StringIO()) as st:
            jobs.cmd_status(argparse.Namespace(sid="memtest", slug=""))
        self.assertIn("CRITICAL (the final check)", st.getvalue())

    def test_placed(self):
        import pool_cli
        req = {"sid": "memtest", "slug": "tl", "name": "pc", "cmd": ["true"], "env": [], "memory_high": "12G",
               "memory_max": "16G", "job_slice": {"high": "", "max": ""}, "cwd": "/w", "class": "research",
               "demand": pool.demand("gpu:1", job_class="research"), "critical": "why", "thread_mode": "auto",
               "reservation": {"id": "r1", "devices": [{"uuid": "GPU-0", "vendor": "amd"}]}}
        target = {"name": "home", "lease_cmd": "lease", "gpus": [], "reserved_devices": [], "worktree_root": ""}
        unit = jobs.unit_name("memtest", "tl", "pc")
        with redirect_stdout(io.StringIO()) as out:
            pool_cli.launch(req, target, unit, jobs.paths("memtest", unit), "home", dry_run=True)
        self.assertIn("MemoryLow=12G", out.getvalue())
        self.assertIn("OMP_NUM_THREADS=$t", out.getvalue())


GIB = 1 << 30


def usage(cur_gib, live_high_gib=None, occupants=(), ok=True, file_gib=None):
    """A slice_usage answer: the slice running with `cur_gib` in memory.current, `file_gib` of it page cache (None:
    not read), its live memory.high (None: `max`)."""
    if not ok:
        return {"ok": False, "error": "systemctl"}
    fil = None if file_gib is None else int(file_gib * GIB)
    return {"ok": True, "running": True, "cgroup": "/u/shoal.slice/shoal-jobs.slice", "current_bytes": int(cur_gib * GIB),
            "file_bytes": fil, "in_use_bytes": None if fil is None else int(cur_gib * GIB) - fil,
            "live_high_bytes": None if live_high_gib is None else int(live_high_gib * GIB), "live_max_bytes": None,
            "total_bytes": 64 * GIB, "occupants": [{"name": n, "current_bytes": int(g * GIB)} for n, g in occupants]}


class Caps(unittest.TestCase):
    """slice_caps: a job's MemoryHigh at most the slice's, its MemoryMax at most the slice's less the reserve."""

    def test_high_and_max_with_reserve(self):
        # the measured case: slice High 32G / Max 38G, a job asking High 34G / Max 36G
        high, mx, notes = jobs.slice_caps("34G", "36G", "32G", "38G", "4G")
        self.assertEqual((high, mx), ("32G", "34G"))
        self.assertEqual(notes, ["MemoryHigh 34G -> 32G (the slice's MemoryHigh)",
                                 "MemoryMax 36G -> 34G (the slice's MemoryMax 38G less the 4G reserve)"])

    def test_within_the_slice_is_untouched(self):
        self.assertEqual(jobs.slice_caps("12G", "16G", "18G", "20G", "4G"), ("12G", "16G", []))
        self.assertEqual(jobs.slice_caps("512M", "15360M", "18G", "20G", "4G"), ("512M", "15360M", []))

    def test_none_takes_the_cap_and_off_caps_nothing(self):
        self.assertEqual(jobs.slice_caps("", "", "18G", "20G", "4G")[:2], ("18G", "16G"))
        self.assertEqual(jobs.slice_caps("40G", "40G", "", "", "4G"), ("40G", "40G", []))
        self.assertEqual(jobs.slice_caps("40G", "", "18G", "", "4G")[:2], ("18G", ""))

    def test_reserve_off_too_large_and_odd_sizes(self):
        self.assertEqual(jobs.slice_caps("8G", "30G", "18G", "20G", "")[:2], ("8G", "20G"))
        _h, mx, notes = jobs.slice_caps("1G", "30G", "2G", "3G", "4G")
        self.assertEqual(mx, "3G")
        self.assertIn("would leave nothing", notes[0])
        self.assertEqual(jobs.slice_caps("8G", "30G", "18G", "20G", "1536M")[1], "18944M")

    def test_percentages_read_against_the_host(self):
        self.assertEqual(jobs.slice_caps("50%", "", "25%", "50%", "4G", total=64 * GIB)[:2], ("25%", "28G"))
        self.assertEqual(jobs.slice_caps("50%", "8G", "25%", "20G", "4G", total=None)[:2], ("50%", "8G"))

    def test_note_and_meta_through_job_run(self):
        """The default 24G MemoryHigh under an 18G slice: one stderr note, the effective values in the systemd-run
        argv, and the meta keeps what was asked for (RunCase covers the full run in Run.test_default_ceilings)."""
        a = run_args(memory_high="34G", memory_max="36G")
        a.job_slice = {"high": "32G", "max": "38G", "reserve": "4G", "swap": False}
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            jobs.fit_in_slice(a)
        self.assertEqual((a.memory_high, a.memory_max), ("32G", "34G"))
        self.assertEqual(a.memory_requested, {"high": "34G", "max": "36G"})
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertTrue(err.getvalue().startswith("(jobs slice: MemoryHigh 34G -> 32G"))

    def test_a_job_for_another_host_speaks_of_that_hosts_slice(self):
        """With --on, the launcher's own slice is not where the job runs: its note waits for adopt_target_slice, which
        fits the job again to the target's live slice (here it fits whole, so no note), and says the kept note only when
        the target's slice cannot be read; never twice."""
        def launch(u):
            a = run_args(memory_high="34G", memory_max="36G", on="far")
            a.job_slice = {"high": "32G", "max": "38G", "reserve": "4G", "swap": False}
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                    mock.patch.object(jobs, "slice_usage", return_value=u):
                jobs.fit_in_slice(a, say=False)
                self.assertEqual(err.getvalue(), "")
                jobs.adopt_target_slice(a, "far")
                jobs.adopt_target_slice(a, "far")  # admission and the start both adopt
            return a, err.getvalue()
        a, said = launch(usage(10, live_high_gib=80))
        self.assertEqual((a.memory_high, said), ("34G", ""))
        a, said = launch(usage(0, ok=False))
        self.assertEqual(a.memory_high, "32G")
        self.assertEqual(said.count("(jobs slice: MemoryHigh 34G -> 32G"), 1)


class Usage(unittest.TestCase):
    """slice_usage_script + parse_slice_usage on a fake cgroup tree (SHOAL_CGROUP_ROOT) and a stub systemctl."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.bin = os.path.join(t, "bin")
        os.makedirs(self.bin)
        self.root = os.path.join(t, "cg")
        self.cg = "/user.slice/user@1.service/shoal.slice/shoal-jobs.slice"

    def tearDown(self):
        self.tmp.cleanup()

    def systemctl(self, body):
        Path(self.bin, "systemctl").write_text(f"#!/bin/sh\n{body}\n")
        os.chmod(os.path.join(self.bin, "systemctl"), 0o755)

    def read(self):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", SHOAL_CGROUP_ROOT=self.root)
        r = subprocess.run(["bash", "-c", jobs.slice_usage_script()], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return jobs.parse_slice_usage(r.stdout)

    def test_running_slice_and_occupants(self):
        self.systemctl(f"echo {self.cg}")
        d = Path(self.root + self.cg)
        for unit, cur in (("shoal-a.service", 3 * GIB), ("shoal-b.service", 9 * GIB)):
            os.makedirs(d / unit)
            (d / unit / "memory.current").write_text(f"{cur}\n")
        (d / "memory.current").write_text(f"{12 * GIB}\n")
        (d / "memory.high").write_text(f"{18 * GIB}\n")
        (d / "memory.max").write_text("max\n")
        (d / "memory.stat").write_text(f"anon {4 * GIB}\nfile {8 * GIB}\nkernel 1\n")
        u = self.read()
        self.assertTrue(u["ok"] and u["running"])
        self.assertEqual((u["current_bytes"], u["live_high_bytes"], u["live_max_bytes"]), (12 * GIB, 18 * GIB, None))
        self.assertEqual((u["file_bytes"], u["in_use_bytes"]), (8 * GIB, 4 * GIB))  # page cache is not in use
        self.assertEqual([o["name"] for o in u["occupants"]], ["shoal-b.service", "shoal-a.service"])
        self.assertGreater(u["total_bytes"] or 0, 0)

    def test_reclaimable_slab_is_not_in_use(self):
        self.systemctl(f"echo {self.cg}")
        d = Path(self.root + self.cg)
        os.makedirs(d / "shoal-a.service")
        (d / "shoal-a.service" / "memory.current").write_text(f"{GIB}\n")
        for stat, reclaimable in ((f"anon 1\nfile {16 * GIB}\nslab_reclaimable {2 * GIB}\nslab_unreclaimable {GIB}\nslab {3 * GIB}\n", 18 * GIB),
                                  (f"slab_reclaimable {2 * GIB}\n", 2 * GIB), ("anon 1\n", None)):
            (d / "memory.current").write_text(f"{19 * GIB}\n")
            (d / "memory.stat").write_text(stat)
            u = self.read()
            self.assertEqual((u["file_bytes"], u["in_use_bytes"]), (reclaimable, 19 * GIB - (reclaimable or 0)))
        # an empty slice that has read files for a day admits a job of nearly its whole size (2026-12-19: refused at 30 of 32)
        (d / "memory.stat").write_text(f"file {16 * GIB}\nslab_reclaimable {2 * GIB + GIB // 2}\n")
        u = dict(self.read(), avail_bytes=60 * GIB)
        self.assertFalse(jobs.slice_admission(u, 30, "32G")["refuse"])
        self.assertTrue(jobs.slice_admission(u, 32, "32G")["refuse"])

    def test_a_fresh_job_s_age_declared_size_and_own_use(self):
        up = float(Path("/proc/uptime").read_text().split()[0])
        self.systemctl(f'case "$*" in *Environment*) printf "Id=shoal-a.service\\nActiveEnterTimestampMonotonic={int((up - 20) * 1e6)}'
                       '\\nEnvironment=HF_TOKEN=secret SHOAL_MEMORY_GIB=14 X=1\\n\\nId=shoal-b.service\\n'
                       f'ActiveEnterTimestampMonotonic=5\\nEnvironment=HF_TOKEN=secret\\n";; *) echo {self.cg};; esac')
        d = Path(self.root + self.cg)
        for unit in ("shoal-a.service", "shoal-b.service"):
            os.makedirs(d / unit)
            (d / unit / "memory.current").write_text(f"{3 * GIB}\n")
            (d / unit / "memory.stat").write_text(f"anon {GIB}\nfile {2 * GIB}\n")
        (d / "memory.current").write_text(f"{6 * GIB}\n")
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", SHOAL_CGROUP_ROOT=self.root)
        raw = subprocess.run(["bash", "-c", jobs.slice_usage_script()], capture_output=True, text=True, env=env).stdout
        self.assertNotIn("secret", raw)  # a unit's environment holds tokens: only the declared size leaves it
        u = jobs.parse_slice_usage(raw)
        by = {o["name"]: o for o in u["occupants"]}
        self.assertEqual((by["shoal-a.service"]["declared_bytes"], by["shoal-a.service"]["held_bytes"]), (14 * GIB, GIB))
        self.assertTrue(15 < by["shoal-a.service"]["age_s"] < 60, by)
        self.assertNotIn("declared_bytes", by["shoal-b.service"])
        self.assertGreater(u["avail_bytes"], 0)

    def test_the_host_s_room_bounds_the_slice_s_headroom(self):
        with mock.patch.object(jobs, "slice_control_dropins", return_value=[]):
            for avail, want in ((None, 16), (40, 16), (14, 10), (3, 0)):
                u = dict(usage(16, live_high_gib=32), avail_bytes=None if avail is None else avail * GIB)
                with mock.patch.object(jobs, "slice_usage", return_value=u):
                    self.assertEqual(jobs.slice_report("32G")["headroom_bytes"], want * GIB)

    def test_not_running_holds_nothing(self):
        self.systemctl("echo")
        u = self.read()
        self.assertEqual((u["ok"], u["running"], u["current_bytes"], u["occupants"]), (True, False, 0, []))

    def test_no_user_manager_is_unreadable(self):
        self.systemctl("exit 1")
        self.assertEqual(self.read(), {"ok": False, "error": "systemctl"})

    def test_effective_high(self):
        self.assertEqual(jobs.slice_high_bytes(usage(1, live_high_gib=16), "18G"), 16 * GIB)  # live is tighter
        self.assertEqual(jobs.slice_high_bytes(usage(1, live_high_gib=None), "18G"), 18 * GIB)
        self.assertEqual(jobs.slice_high_bytes(usage(1, live_high_gib=None), "25%"), 16 * GIB)
        self.assertIsNone(jobs.slice_high_bytes(usage(1, live_high_gib=None), ""))


class Admission(RunCase):
    """The usage check at `job run`: refused (exit 5) only when the slice's current use plus the declared demand would
    pass its MemoryHigh. The slice reads are faked at slice_usage; systemd-run is never really called."""

    def run_with(self, u, **kw):
        with mock.patch.object(jobs, "slice_usage", return_value=u) as su:
            rc, calls, out = self.start(run_args(**kw))
        return rc, calls, out, su

    def meta(self, name="suite"):
        return json.loads(Path(jobs.paths("memtest", jobs.unit_name("memtest", "tl", name))["meta"]).read_text())

    def test_refused_when_current_plus_declared_exceeds_high(self):
        u = usage(13.8, live_high_gib=18, occupants=[("shoal-x-tl-a.service", 9.5), ("shoal-x-tl-b.service", 4.3)])
        rc, calls, out, su = self.run_with(u, memory_gib=16)
        self.assertEqual(rc, 5, out)
        self.assertEqual(calls, [])  # nothing started
        self.assertIn("JOB-REFUSED: shoal-jobs.slice holds 13.8 GiB of its MemoryHigh 18.0 GiB (4.2 GiB free); this "
                      "job declares 16.0 GiB (--memory-gib), so 29.8 GiB would exceed it", out)
        self.assertIn("Occupants: shoal-x-tl-a.service 9.5 GiB, shoal-x-tl-b.service 4.3 GiB", out)
        su.assert_called_once_with("")
        self.assertFalse(os.path.exists(jobs.paths("memtest", jobs.unit_name("memtest", "tl", "suite"))["meta"]))

    def test_page_cache_does_not_refuse(self):
        # 2026-12-13: a slice full of page cache refused jobs that fit (12.9 GiB held, 7.7 GiB of it cache)
        rc, calls, out, _ = self.run_with(usage(12.9, live_high_gib=18, file_gib=7.7), memory_gib=10)
        self.assertEqual(rc, 0, out)
        adm = self.meta()["slice_admission"]
        self.assertEqual(adm["current_bytes"], int(12.9 * GIB) - int(7.7 * GIB))
        # the same slice with its cache not read is refused, as before
        rc, calls, out, _ = self.run_with(usage(12.9, live_high_gib=18), memory_gib=10, name="suite2")
        self.assertEqual(rc, 5, out)
        # real use still refuses, and the text names the cache
        rc, calls, out, _ = self.run_with(usage(12, live_high_gib=18, file_gib=2), memory_gib=10, name="suite3")
        self.assertEqual(rc, 5, out)
        self.assertIn("holds 10.0 GiB of its MemoryHigh 18.0 GiB, plus 2.0 GiB of file cache it reclaims first", out)

    def test_admitted_when_it_fits(self):
        rc, calls, out, _ = self.run_with(usage(1.5, live_high_gib=18), memory_gib=12)
        self.assertEqual(rc, 0, out)
        self.assertEqual(calls[-1][0], "systemd-run")
        adm = self.meta()["slice_admission"]
        self.assertEqual((adm["checked"], adm["refuse"], adm["current_bytes"], adm["demand_bytes"]),
                         (True, False, int(1.5 * GIB), 12 * GIB))

    def test_no_declared_demand_only_caps(self):
        rc, calls, out, su = self.run_with(usage(17.9, live_high_gib=18))
        self.assertEqual(rc, 0, out)
        su.assert_not_called()
        self.assertIn("MemoryHigh=18G", calls[-1])
        self.assertNotIn("slice_admission", self.meta())

    def test_unlimited_slice_is_not_checked(self):
        self.host_config('[jobs]\nslice_memory_high = ""\n')
        rc, calls, out, su = self.run_with(usage(40, live_high_gib=None), memory_gib=16)
        self.assertEqual(rc, 0, out)
        self.assertEqual(calls[-1][0], "systemd-run")
        self.assertEqual(self.meta()["slice_admission"]["checked"], False)
        # outside the slice entirely (both limits off): nothing is read
        self.host_config('[jobs]\nslice_memory_high = ""\nslice_memory_max = 0\n')
        rc, _calls, out, su = self.run_with(usage(40), name="out", memory_gib=16)
        self.assertEqual(rc, 0, out)
        su.assert_not_called()

    def fresh(self, held, age, declared=14, beside=14, avail=40):
        """2026-12-17 20:45:35Z: a 32 GiB slice with an old job, and one that started `age` s ago and holds `held` GiB."""
        u = usage(beside + held, live_high_gib=32, occupants=[("shoal-x-old.service", beside), ("shoal-x-new.service", held)])
        u["occupants"][1].update(age_s=age, declared_bytes=declared * GIB, held_bytes=int(held * GIB))
        return dict(u, avail_bytes=avail * GIB)

    def wait_for(self, reads, **kw):
        now = [1000.0]
        self.host_config('[jobs]\nslice_memory_high = "32G"\nslice_memory_max = "38G"\n')
        with mock.patch.object(jobs, "slice_usage", side_effect=reads) as su, \
                mock.patch.object(jobs.time, "sleep", side_effect=lambda s: now.__setitem__(0, now[0] + s)), \
                mock.patch.object(jobs.time, "time", side_effect=lambda: now[0]):
            rc, calls, out = self.start(run_args(memory_gib=14, **kw))
        return rc, calls, out, su.call_count, now[0] - 1000

    def test_a_launch_beside_one_that_has_just_started_waits_for_its_size(self):
        rc, calls, out, n, s = self.wait_for([self.fresh(0.1, 2), self.fresh(3, 7), self.fresh(14, 12)])
        self.assertEqual((rc, calls, n), (5, [], 3), out)  # two seconds after it, it would have been let in
        self.assertIn("JOB-REFUSED: shoal-jobs.slice holds 28.0 GiB", out)
        # one that stays small is waited for until it is no longer fresh, then counted at what it holds
        rc, calls, out, n, s = self.wait_for([self.fresh(1, a) for a in range(60, 200, 5)], name="b")
        self.assertEqual(rc, 0, out)
        self.assertLessEqual(s, jobs.SETTLE_S)
        self.assertEqual(self.meta("b")["slice_admission"]["waited_s"], round(s))

    def test_jobs_that_keep_starting_do_not_hold_a_launch_for_ever(self):
        rc, calls, out, n, s = self.wait_for([self.fresh(0.1, 2)] * 60)
        self.assertEqual((rc, calls), (5, []), out)
        self.assertLess(s, jobs.SETTLE_S + 2 * jobs.SETTLE_POLL_S)
        self.assertIn("which may still grow by 13.9 GiB: shoal-x-new.service", out)

    def test_nothing_waits_when_it_fits_anyway_or_the_other_is_old(self):
        for i, u in enumerate((self.fresh(0.1, 2, beside=1), self.fresh(0.1, 300), usage(14, live_high_gib=32))):
            rc, calls, out, n, s = self.wait_for([u], name=f"n{i}")
            self.assertEqual((rc, n, s), (0, 1, 0), out)
        rc, calls, out, n, s = self.wait_for([self.fresh(0.1, 2)], dry_run=True)
        self.assertEqual((rc, n, s), (0, 1, 0), out)
        self.assertIn("It fits only beside what just started", out)

    def test_the_host_s_own_room_refuses(self):
        # 2026-12-17 18:05Z: 13.5 GiB left in the slice, 13.7 GiB available on the host, 12 declared; the host's killer followed
        self.host_config('[jobs]\nslice_memory_high = "80G"\nslice_memory_max = "96G"\n')
        u = dict(usage(66.5, live_high_gib=80), avail_bytes=int(13.7 * GIB))
        rc, calls, out, _ = self.run_with(u, memory_gib=12)
        self.assertEqual((rc, calls), (5, []), out)
        self.assertIn("JOB-REFUSED: the host has 13.7 GiB of memory available, of which 4.0 GiB stay free", out)
        self.assertIn("shoal-jobs.slice itself has 13.5 GiB left, so something outside it holds the rest", out)
        rc, calls, out, _ = self.run_with(dict(u, avail_bytes=17 * GIB), memory_gib=12)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{jobs.DECLARED_ENV}=12", calls[-1])  # what the next admission reads

    def test_unreadable_slice_admits(self):
        rc, calls, out, _ = self.run_with(usage(0, ok=False), memory_gib=16)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.meta()["slice_admission"]["checked"], False)

    def test_dry_run_reports_and_refuses_nothing(self):
        rc, calls, out, _ = self.run_with(usage(14, live_high_gib=18), memory_gib=16, dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("[dry-run] slice check: would refuse: shoal-jobs.slice holds 14.0 GiB", out)
        self.assertIn("[dry-run] systemd-run", out)
        self.assertFalse(os.path.exists(os.path.join(self.units, jobs.JOBS_SLICE)))
        rc, _calls, out, _ = self.run_with(usage(1, live_high_gib=18), memory_gib=16, dry_run=True)
        self.assertIn("[dry-run] slice check: shoal-jobs.slice holds 1.0 GiB", out)
        self.assertIn("it fits", out)

    def test_on_reads_the_remote_slice(self):
        rc, calls, out, su = self.run_with(usage(14, live_high_gib=18), memory_gib=16, on="fakehost", cwd="/w")
        self.assertEqual(rc, 5, out)
        su.assert_called_once_with("fakehost")
        self.assertIn("JOB-REFUSED: shoal-jobs.slice on fakehost holds 14.0 GiB", out)


class GpuShare(RunCase):
    """A GPU job (--needs gpu) whose declared or last guard-stopped memory is over [jobs] gpu_job_slice_frac (0.6) of
    the slice's MemoryHigh is refused at `job run`, however empty the slice is (it would offload to CPU RAM and stall
    at its own cap); a CPU job, or one under the share, is not. A 32G slice here: the share is 19.2 GiB."""

    def setUp(self):
        super().setUp()
        self.host_config('[jobs]\nslice_memory_high = "32G"\nslice_memory_max = "38G"\n')
        self.notices = []
        p = mock.patch.object(jobs, "override_notice", lambda a, text: self.notices.append(text))
        p.start()
        self.patches.append(p)

    def run_with(self, **kw):
        with mock.patch.object(jobs, "slice_usage", return_value=usage(0.5, live_high_gib=32)):
            return self.start(run_args(**kw))

    def meta(self, name="suite"):
        return json.loads(Path(jobs.paths("memtest", jobs.unit_name("memtest", "tl", name))["meta"]).read_text())

    def test_over_the_share_with_gpus_is_refused(self):
        rc, calls, out = self.run_with(needs="gpu", memory_gib=25)
        self.assertEqual(rc, 5, out)
        self.assertEqual(calls, [])
        self.assertIn("JOB-REFUSED: this GPU job declares (--memory-gib) 25.0 GiB, more than 0.6 of "
                      "shoal-jobs.slice's MemoryHigh 32.0 GiB (19.2 GiB)", out)
        for want in ("offloads model layers to CPU RAM", "another host", "smaller --memory-gib",
                     "--admit-over-slice"):
            self.assertIn(want, out)

    def test_without_gpus_or_under_the_share_it_runs(self):
        rc, calls, out = self.run_with(needs="cpu", memory_gib=25)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("gpu_share", self.meta())
        rc, calls, out = self.run_with(needs="gpu", memory_gib=18, name="small")
        self.assertEqual(rc, 0, out)
        m = self.meta("small")
        self.assertEqual((m["gpu_share"]["refuse"], m["gpu_share"]["want_bytes"], m["gpus"]), (False, 18 * GIB, 1))

    def test_the_share_is_a_config_key(self):
        self.host_config('[jobs]\nslice_memory_high = "32G"\nslice_memory_max = "38G"\ngpu_job_slice_frac = 0.9\n')
        rc, _calls, out = self.run_with(needs="gpu", memory_gib=25)
        self.assertEqual(rc, 0, out)
        self.host_config('[jobs]\nslice_memory_high = "32G"\nslice_memory_max = "38G"\ngpu_job_slice_frac = 3\n')
        self.assertEqual(config.jobs_gpu_slice_frac(), 0.6)  # out of (0, 1]: the default

    def test_a_learned_peak_refuses_until_a_smaller_demand_is_declared(self):
        unit = jobs.unit_name("memtest", "tl", "suite")
        p = jobs.paths("memtest", unit)
        os.makedirs(os.path.dirname(p["guard"]), exist_ok=True)
        Path(p["guard"]).write_text(json.dumps({"unit": unit, "ts": "2026-01-01T00:00:00Z", "stall": True,
                                                "peak_bytes": 30 * GIB}))
        rc, _calls, out = self.run_with(needs="gpu")
        self.assertEqual(rc, 5, out)
        self.assertIn("peaked at in its last run (stopped by the memory guard) 30.0 GiB", out)
        rc, _calls, out = self.run_with(needs="gpu", memory_gib=12)
        self.assertEqual(rc, 0, out)

    def test_admit_over_slice_waives_it_on_the_record(self):
        rc, calls, out = self.run_with(needs="gpu", memory_gib=25, admit_over_slice="NVIDIA numerics parity run")
        self.assertEqual(rc, 0, out)
        self.assertEqual(calls[-1][0], "systemd-run")
        self.assertEqual(self.meta()["gpu_share"]["override"], "NVIDIA numerics parity run")
        self.assertEqual(len(self.notices), 1)
        self.assertIn("GPU-SHARE-WAIVED", self.notices[0])
        self.assertIn("admitted by --admit-over-slice: NVIDIA numerics parity run", self.notices[0])


def live(cur_gib, high_gib, max_gib):
    u = usage(cur_gib, live_high_gib=high_gib)
    u["live_max_bytes"] = int(max_gib * GIB)
    return u


class TargetSlice(RunCase):
    """A job started on another host (--on, or placed there) runs in that host's slice: its caps and the usage check
    read that slice's live limits, not the launcher's host config (here 18G/20G)."""

    def remote(self, u, **kw):
        a = run_args(on="peer", cwd="/w", **kw)
        with mock.patch.object(jobs, "slice_usage", return_value=u) as su, \
                mock.patch.object(jobs, "remote_home", return_value="/home/x"), \
                mock.patch.object(jobs, "remote_state", return_value={}), \
                mock.patch.object(jobs, "_ssh", return_value=subprocess.CompletedProcess([], 0, "", "")) as ssh, \
                mock.patch("sys.stderr", new_callable=io.StringIO), redirect_stdout(io.StringIO()) as out:
            rc = jobs.cmd_run(a)
        return rc, out.getvalue(), su, ssh

    def meta(self):
        return json.loads(Path(jobs.paths("memtest", jobs.unit_name("memtest", "tl", "suite"))["meta"]).read_text())

    def test_caps_follow_the_peer_slice(self):
        rc, out, su, ssh = self.remote(live(10, 80, 96), memory_high="36G", memory_max="40G", memory_gib=30)
        self.assertEqual(rc, 0, out)
        su.assert_called_once_with("peer")  # one read serves the check and the start
        script = ssh.call_args[0][1]
        self.assertIn("-p MemoryHigh=36G -p MemoryMax=40G", script)
        self.assertNotIn("grep -qxF", script)  # the peer's own slice file is never rewritten
        m = self.meta()
        self.assertEqual((m["slice"]["high"], m["slice"]["max"], m["slice"]["source"]), ("80G", "96G", "live on peer"))
        self.assertEqual(m["slice_admission"]["high_bytes"], 80 * GIB)

    def test_a_smaller_peer_slice_caps_harder(self):
        rc, out, _su, ssh = self.remote(live(1, 12, 14), memory_high="16G", memory_max="16G")
        self.assertEqual(rc, 0, out)
        self.assertIn("-p MemoryHigh=12G -p MemoryMax=10G", ssh.call_args[0][1])

    def test_check_uses_the_peer_high(self):
        rc, out, _su, _ssh = self.remote(live(70, 80, 96), memory_gib=16)
        self.assertEqual(rc, 5)
        self.assertIn("JOB-REFUSED: shoal-jobs.slice on peer holds 70.0 GiB of its MemoryHigh 80.0 GiB", out)

    def test_peer_slice_not_running_keeps_the_launcher_limits(self):
        u = dict(usage(0), running=False, live_high_bytes=None)
        rc, out, _su, ssh = self.remote(u, memory_high="24G", memory_max="")
        self.assertEqual(rc, 0, out)
        self.assertIn("-p MemoryHigh=18G -p MemoryMax=16G", ssh.call_args[0][1])
        self.assertNotIn("source", self.meta()["slice"])


class DemandSizes(RunCase):
    """A declared demand (--memory-gib) sizes the unit unless the ceilings are given (2026-12-12: a capture declaring 32
    GiB ran under the default MemoryMax 16G and was OOM-killed while loading)."""

    def argv(self, **kw):
        self.host_config('[jobs]\nslice_memory_high = "40G"\nslice_memory_max = "44G"\n')
        kw.setdefault("memory_high", None)
        with mock.patch.object(jobs, "slice_usage", return_value=usage(1, live_high_gib=40)):
            rc, calls, out = self.start(run_args(**kw))
        self.assertEqual(rc, 0, out)
        return calls[-1]

    def test_ceilings(self):
        self.assertEqual(jobs.demand_ceilings(32), ("32G", "40G"))
        self.assertEqual(jobs.demand_ceilings(8), ("8G", "12G"))
        self.assertEqual(jobs.demand_ceilings(12.5), ("13G", "17G"))

    def test_demand_sizes_the_unit(self):
        argv = self.argv(memory_gib=32)
        self.assertIn("MemoryHigh=32G", argv)
        self.assertIn("MemoryMax=40G", argv)  # 32 + 8, under the slice's 44G less the 4G reserve

    def test_capped_by_the_slice(self):
        argv = self.argv(name="big", memory_gib=38)
        self.assertIn("MemoryHigh=38G", argv)
        self.assertIn("MemoryMax=40G", argv)  # 48G asked, capped at 44G less 4G

    def test_explicit_ceilings_win(self):
        argv = self.argv(name="mine", memory_gib=32, memory_high="20G", memory_max="30G")
        self.assertIn("MemoryHigh=20G", argv)
        self.assertIn("MemoryMax=30G", argv)

    def test_no_demand_keeps_the_defaults(self):
        argv = self.argv(name="plain")
        self.assertIn("MemoryHigh=24G", argv)
        self.assertIn("MemoryMax=16G", argv)


class SliceSwap(RunCase):
    """MemorySwapMax=0 on the slice by default; `[jobs] slice_swap = true` restores swap. A unit's own no-swap
    (`--no-swap`, the research GPU default) is independent of it."""

    def test_unit_text(self):
        self.assertIn("MemorySwapMax=0\n", jobs.slice_unit_text("18G", "20G"))
        self.assertNotIn("MemorySwapMax", jobs.slice_unit_text("18G", "20G", swap=True))
        self.assertEqual(jobs.slice_unit_text("", "", swap=False), "")

    def test_host_key_restores_swap_and_unit_no_swap_still_works(self):
        self.host_config("[jobs]\nslice_swap = true\n")
        rc, calls, out = self.start(run_args(job_class="research", needs="gpu:1"))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("MemorySwapMax", Path(self.units, jobs.JOBS_SLICE).read_text())
        self.assertIn("MemorySwapMax=0", calls[-1])  # the job unit's own no-swap
        self.assertIs(self.meta_swap(calls[-1]), True)
        self.host_config("[jobs]\nslice_swap = false\n")
        rc, calls, out = self.start(run_args(name="ci"))
        self.assertIn("MemorySwapMax=0\n", Path(self.units, jobs.JOBS_SLICE).read_text())
        self.assertNotIn("MemorySwapMax=0", calls[-1])  # a CI unit keeps the systemd default for itself
        self.assertIs(self.meta_swap(calls[-1]), False)

    def meta_swap(self, argv):
        return json.loads(Path(jobs.paths("memtest", argv[argv.index("--unit") + 1])["meta"]).read_text())["slice"]["swap"]

    def test_remote_script_carries_the_choice(self):
        self.assertIn("MemorySwapMax=0", jobs.ensure_slice_script("18G", "20G"))
        allowed = jobs.ensure_slice_script("18G", "20G", swap=True)
        self.assertNotIn("MemorySwapMax=0", allowed)  # neither in the file nor in the live change
        self.assertIn("MemorySwapMax=infinity", allowed)  # a slice that had swap off gets it back live


class Verdict(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.p = {k: os.path.join(t, f"u.{k}") for k in ("log", "rc", "result", "meta", "granted")}
        Path(self.p["log"]).write_text("collected 900 items\n")
        self.meta = {"unit": "u", "memory_max": "16G", "slice": {"name": jobs.JOBS_SLICE, "high": "18G", "max": "20G"}}
        Path(self.p["meta"]).write_text(json.dumps(self.meta))
        self.a = argparse.Namespace(sid="memtest", slug="tl", poll=0, tail=5, timeout_min=0)

    def tearDown(self):
        self.tmp.cleanup()

    def wait_local(self, state):
        with mock.patch.object(jobs, "unit_state", return_value=state), mock.patch.object(jobs, "_emit"), \
                redirect_stdout(io.StringIO()) as out:
            rc = jobs._wait_local(self.a, "u", self.p, self.meta)
        return rc, out.getvalue()

    def test_local_oom_from_result_file(self):
        Path(self.p["result"]).write_text("oom-kill killed KILL\n")
        slept = []
        with mock.patch.object(jobs.time, "sleep", slept.append):  # one look for a record that names systemd-oomd
            rc, out = self.wait_local({"LoadState": "not-found", "ActiveState": "inactive"})
        self.assertEqual((rc, slept), (1, [jobs.KILL_RECORD_S]))
        self.assertIn("JOB-VERDICT u result=oom-kill exit=-", out)
        self.assertIn("MemoryMax=16G", out)
        self.assertIn("shoal-jobs.slice", out)
        self.assertNotIn("UNIT-GONE", out)

    def test_a_job_ended_by_the_host_s_killer_says_so(self):
        """The record comes a few seconds after the job's end: one more look, once (shoal#374)."""
        Path(self.p["rc"]).write_text("143\n")
        self.p["guard"] = os.path.join(self.tmp.name, "u.guard")
        rec = {"unit": "u", "ts": "2026-12-17T18:15:50Z", "killer": "earlyoom", "signal": "SIGTERM"}
        ended = {"LoadState": "not-found", "ActiveState": "inactive"}
        slept = []
        with mock.patch.object(jobs.time, "sleep", lambda s: (slept.append(s), jobs.write_guard(self.p["guard"], rec))):
            rc, out = self.wait_local(ended)
        self.assertEqual((rc, slept), (1, [jobs.KILL_RECORD_S]))
        self.assertIn("JOB-VERDICT u result=host-oom exit=143 (ended by the host's own out-of-memory killer", out)
        os.remove(self.p["guard"])
        with mock.patch.object(jobs.time, "sleep", slept.append):
            self.assertIn("result=failed exit=143", self.wait_local(ended)[1])
        self.assertEqual(len(slept), 2)

    def test_local_oom_from_unit_result_beats_rc(self):
        Path(self.p["rc"]).write_text("137\n")
        with mock.patch.object(jobs.time, "sleep"):
            rc, out = self.wait_local({"LoadState": "loaded", "ActiveState": "failed", "Result": "oom-kill"})
        self.assertIn("result=oom-kill exit=137", out)

    def test_local_ordinary_failure_unchanged(self):
        Path(self.p["rc"]).write_text("3\n")
        Path(self.p["result"]).write_text("exit-code exited 3\n")
        _, out = self.wait_local({"LoadState": "not-found", "ActiveState": "inactive"})
        self.assertIn("JOB-VERDICT u result=failed exit=3", out)

    def test_remote_oom(self):
        st = {"LoadState": "not-found", "ActiveState": "inactive", "rc": "", "granted": "", "rc_mtime": "",
              "boot_id": "b1", "result": "oom-kill killed KILL"}
        meta = dict(self.meta, host="fakehost", boot_id="b1", log="/r/u.log")
        with mock.patch.object(jobs, "remote_state", return_value=st), mock.patch.object(jobs, "_emit"), \
                mock.patch.object(jobs.time, "sleep"), \
                mock.patch.object(jobs, "_ssh", return_value=ok("tail\n")), redirect_stdout(io.StringIO()) as out:
            rc = jobs._wait_remote(self.a, "u", meta)
        self.assertEqual(rc, 1)
        self.assertIn("JOB-VERDICT u result=oom-kill exit=-", out.getvalue())
        self.assertIn("fakehost journal", out.getvalue())

    def test_remote_state_reads_result(self):
        stdout = ("LoadState=not-found\nActiveState=inactive\n---\n\n---\n\n---\n\n---\nb1\n---\n"
                  "oom-kill killed KILL\n")
        with mock.patch.object(jobs, "_ssh", return_value=ok(stdout)):
            st = jobs.remote_state("fakehost", "u")
        self.assertEqual((st["boot_id"], st["result"]), ("b1", "oom-kill killed KILL"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
