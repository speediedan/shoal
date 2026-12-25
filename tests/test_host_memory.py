"""The host's memory as a whole (shoal/host_memory.py): the rule that says a host is about to stall, which job the
guard stops for it and when it stops none, the sessions' units against their limits, and what health reports. On a fake
cgroup tree and /proc; nothing real is stopped."""

import selftest_env  # noqa: F401
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_psi_guard as tg  # noqa: E402 - first: it points every root at a temporary directory
from test_psi_guard import CAPTURE, ENV, GIB, SID, T, T0, TRAIN  # noqa: E402
import config  # noqa: E402
import health  # noqa: E402
import host_memory  # noqa: E402
import jobs  # noqa: E402
import resource_usage  # noqa: E402
import slice_guard  # noqa: E402

RAM = 62 * GIB
CLAUDE, OC = "shoal-claude.slice", "openchamber.service"


class HostCase(tg.GuardCase):
    def setUp(self):
        super().setUp()
        import shutil
        shutil.rmtree(self.outside, ignore_errors=True)  # the shared tree's 50 GiB watcher is another test's
        self.proc = T / "proc"
        shutil.rmtree(self.proc, ignore_errors=True)
        (self.proc / "pressure").mkdir(parents=True)
        self.total = 0
        self.base = self.slice.parent.parent
        self.host(0, 40 * GIB)
        for name in (CAPTURE, TRAIN):
            k = self.slice / f"{name}.service" / "cgroup.kill"
            k.write_text("")
            k.chmod(0o200)  # as the kernel has it

    def host(self, stalled_us, avail):
        """One tick's worth of host: `stalled_us` more microseconds of full stall, and MemAvailable."""
        self.total += stalled_us
        (self.proc / "pressure" / "memory").write_text(
            f"some avg10=1.00 avg60=0.10 avg300=0.00 total={self.total}\n"
            f"full avg10=2.69 avg60=0.56 avg300=0.00 total={self.total}\n")
        (self.proc / "meminfo").write_text(f"MemTotal: {RAM // 1024} kB\nMemAvailable: {avail // 1024} kB\n"
                                           "SwapFree: 0 kB\nDirty: 0 kB\n")

    def unit(self, name, anon, mx=None, oom=0, parent="app.slice", pids=()):
        d = self.base / parent / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "memory.current").write_text(f"{anon}\n")
        (d / "memory.stat").write_text(f"anon {anon}\nfile 0\n")
        (d / "memory.max").write_text(f"{mx}\n" if mx else "max\n")
        (d / "memory.events").write_text(f"oom 0\noom_kill {oom}\n")
        (d / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
        return d

    def process(self, pid, rss, comm, cwd):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "statm").write_text(f"1 {rss // os.sysconf('SC_PAGE_SIZE')} 1\n")
        (d / "comm").write_text(comm + "\n")
        (d / "cwd").unlink(missing_ok=True)
        (d / "cwd").symlink_to(cwd)

    def guard(self):
        return slice_guard.SliceGuard(notify=self.told.append, proc=str(self.proc), uid=1)

    def killed(self):
        return [n for n in (CAPTURE, TRAIN) if (self.slice / f"{n}.service" / "cgroup.kill").stat().st_size]

    def short(self, g, t=0.0, stalled_us=260_000, avail=13 * GIB):
        g.tick(T0 + t)
        self.host(stalled_us, avail)
        return g.tick(T0 + t + 2)


class Rule(HostCase):
    def test_both_halves_are_needed(self):
        s = config.jobs_psi_guard()
        for stalled_us, avail, want in ((260_000, 13 * GIB, True),    # 13% of 2 s, as at 2026-12-16 00:55:51Z
                                        (2_000_000, 30 * GIB, False),  # a job reclaiming in its own slice
                                        (10_000, 13 * GIB, False),     # a full page cache
                                        (260_000, 16 * GIB, False)):   # 26% of RAM
            r = host_memory.HostShort(str(self.proc))
            self.assertIsNone(r.tick(T0, s))
            self.host(stalled_us, avail)
            self.assertEqual(bool(r.tick(T0 + 2, s)), want, (stalled_us, avail))

    def test_an_unreadable_proc_never_acts(self):
        r = host_memory.HostShort(str(T / "nowhere"))
        self.assertIsNone(r.tick(T0, config.jobs_psi_guard()))
        self.assertIsNone(r.tick(T0 + 2, config.jobs_psi_guard()))


class Stop(HostCase):
    def test_a_critical_job_goes_after_any_other_that_holds_enough(self):
        (self.slice / f"{CAPTURE}.service" / "memory.low").write_text(f"{30 * GIB}\n")
        self.job(CAPTURE, cur=30 * GIB)
        self.job(TRAIN, cur=14 * GIB)
        with mock.patch.object(jobs, "_emit"):
            self.assertEqual(self.short(self.guard())["stop"]["unit"], TRAIN)
            self.job(TRAIN, cur=1 * GIB)  # ending this one would free nothing that helps
            self.assertEqual(self.short(self.guard(), 100)["stop"]["unit"], CAPTURE)

    def test_the_job_that_fills_the_host_is_killed_without_a_process(self):
        """2026-12-12: one job at 35 GiB, under three minutes before the host stopped answering."""
        self.job(CAPTURE, cur=35 * GIB)
        self.job(TRAIN, cur=2 * GIB)
        self.unit(OC, 1 * GIB)
        with mock.patch.object(jobs, "_emit"):
            rec = self.short(self.guard())["stop"]
        self.assertEqual((rec["unit"], rec["stopped"], rec["picked_by"]), (CAPTURE, True, "host"))
        self.assertEqual(self.killed(), [CAPTURE])
        self.assertEqual(self.stops(), [])  # cgroup.kill, not systemctl
        text = slice_guard.notice_text(self.told[0])
        self.assertIn("GUARD-STOP", text)
        self.assertIn("the HOST ran out of memory: 13.0 GiB of 62.0 GiB available", text)
        self.assertNotIn("stall", {k for k in rec})  # it is not the stalled-at-its-own-cap rule
        kept = json.loads(Path(jobs.guard_path(CAPTURE)).read_text())
        self.assertTrue(kept["host_short"])

    def stalled(self, name, us):
        """`us` more microseconds of full stall in one job's own pressure file."""
        f = self.slice / f"{name}.service" / "memory.pressure"
        self.own = getattr(self, "own", {})
        self.own[name] = self.own.get(name, 0) + us
        f.write_text(f"some avg10=1.00 avg60=0.10 avg300=0.00 total={self.own[name]}\n"
                     f"full avg10=1.00 avg60=0.10 avg300=0.00 total={self.own[name]}\n")

    def two_jobs(self, cur, high, beside=int(13.9 * GIB)):
        for name, n, cap in ((CAPTURE, beside, 18 * GIB), (TRAIN, cur, high)):
            self.job(name, cur=n)
            (self.slice / f"{name}.service" / "memory.high").write_text(f"{cap}\n")
        self.unit(OC, 1 * GIB)
        g = self.guard()
        self.stalled(TRAIN, 5_000_000)  # an old total is no stall of this tick
        self.stalled(CAPTURE, 0)
        g.tick(T0)
        return g

    def test_a_job_at_its_own_cap_is_no_stall_of_the_host(self):
        """2026-12-17 01:25:38Z: a job loading at its own 13 GiB cap had the larger job beside it killed, and stalled on."""
        g = self.two_jobs(int(12.9 * GIB), 13 * GIB)
        self.stalled(TRAIN, 590_000)
        self.host(592_000, int(15.4 * GIB))
        self.assertEqual({k for k in g.tick(T0 + 2)} & {"stop", "host_short"}, set())
        self.assertEqual(self.killed(), [])
        with mock.patch.object(jobs, "_emit"):  # what it does not explain is still the host's
            self.stalled(TRAIN, 600_000)
            self.host(1_400_000, 13 * GIB)
            rec = g.tick(T0 + 4)["stop"]
        self.assertEqual((rec["unit"], round(rec["stall_pct"])), (CAPTURE, 40))

    def three_in_a_full_slice(self, largest=12 * GIB, cur=32 * GIB):
        """2026-12-17 20:45:58Z: 43 GiB declared in a 32 GiB slice. A first tick, then 790 ms of the slice standing still."""
        self.job(CAPTURE, cur=largest)
        self.job(TRAIN, cur=11 * GIB)
        self.unit(OC, 1 * GIB)
        self.slice_stat(cur=cur, high=32 * GIB)
        f = self.slice / "memory.pressure"
        psi = "some avg10=1.00 avg60=0.10 avg300=0.00 total={0}\nfull avg10=1.00 avg60=0.10 avg300=0.00 total={0}\n"
        f.write_text(psi.format(7_000_000))
        g = self.guard()
        g.tick(T0)
        f.write_text(psi.format(8_580_000))
        return g

    def test_a_slice_at_its_own_limit_is_no_stall_of_the_host(self):
        g = self.three_in_a_full_slice()
        self.host(1_578_000, int(15.4 * GIB))
        self.assertEqual({k for k in g.tick(T0 + 2)} & {"stop", "host_short"}, set())
        self.assertEqual(self.killed(), [])

    def test_the_slice_explains_nothing_when_the_host_is_really_short(self):
        for kw, avail in (({}, 9 * GIB), ({"largest": 26 * GIB}, 13 * GIB), ({"cur": 20 * GIB}, 13 * GIB)):
            with self.subTest(kw=kw), mock.patch.object(jobs, "_emit"):
                g = self.three_in_a_full_slice(**kw)
                self.host(1_578_000, avail)
                self.assertEqual(g.tick(T0 + 2)["stop"]["unit"], CAPTURE)

    def test_a_full_slice_that_cannot_fill_the_host_costs_no_large_job(self):
        """2026-12-25, scaled to this host: the slice at its limit, a job of 40% of RAM in it, 23% available."""
        def run(mx, avail=int(.23 * RAM)):
            g = self.two_jobs(int(.41 * RAM), int(.5 * RAM))
            (self.slice / "memory.current").write_text(f"{int(.71 * RAM)}\n")
            (self.slice / "memory.high").write_text(f"{int(.71 * RAM)}\n")
            (self.slice / "memory.max").write_text(f"{mx}\n")
            (self.slice / "memory.pressure").write_text("full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
            g.tick(T0 + 1)
            (self.slice / "memory.pressure").write_text("full avg10=4.00 avg60=0.00 avg300=0.00 total=340000\n")
            self.host(342_000, avail)
            with mock.patch.object(jobs, "_emit"):
                return (g.tick(T0 + 3).get("stop") or {}).get("unit")
        self.assertIsNone(run(int(.77 * RAM)))
        self.assertEqual(run(int(.85 * RAM)), TRAIN)  # grown to its MemoryMax it would leave 9%
        self.assertEqual(run("max"), TRAIN)

    def test_a_stop_names_the_jobs_that_had_just_started(self):
        self.job(CAPTURE, cur=12 * GIB)
        self.job(TRAIN, cur=11 * GIB)
        owner = lambda unit: {"sid": SID, "slug": "tl", "name": unit, "meta": {"started_utc": slice_guard.time.strftime(  # noqa: E731
            "%Y-%m-%dT%H:%M:%SZ", slice_guard.time.gmtime(T0 - (25 if unit == TRAIN else 2000)))}}
        with mock.patch.object(jobs, "unit_owner", side_effect=owner), mock.patch.object(jobs, "_emit"):
            g = self.guard()
            self.assertEqual(g.fresh(str(self.slice), f"{CAPTURE}.service", T0),
                             [{"unit": TRAIN, "age_s": 25, "held_bytes": 11 * GIB}])
            self.assertEqual(g.fresh(str(self.slice), f"{TRAIN}.service", T0), [])
            rec = g.act(str(self.slice), (f"{CAPTURE}.service", "pgscan", 5), config.jobs_psi_guard(), T0, 30)
        self.assertIn(f"Jobs that had just started beside it: {TRAIN} (0 min before, 11.0 GiB)", slice_guard.notice_text(rec))
        self.assertTrue(json.loads(Path(jobs.guard_path(CAPTURE, owner(CAPTURE))).read_text())["fresh"])

    def test_a_stall_below_its_cap_explains_nothing(self):
        g = self.two_jobs(8 * GIB, 13 * GIB)
        self.stalled(TRAIN, 590_000)
        self.host(592_000, 13 * GIB)
        with mock.patch.object(jobs, "_emit"):
            self.assertEqual(g.tick(T0 + 2)["stop"]["unit"], CAPTURE)

    def test_a_job_that_fills_the_host_at_its_own_cap_is_still_stopped(self):
        g = self.two_jobs(35 * GIB, 36 * GIB, beside=2 * GIB)
        self.stalled(TRAIN, 900_000)
        self.host(900_000, 13 * GIB)
        with mock.patch.object(jobs, "_emit"):
            self.assertEqual(g.tick(T0 + 2)["stop"]["unit"], TRAIN)

    def test_a_session_s_command_costs_no_job(self):
        """2026-12-16 18:51Z: 40 GiB of workers started from a session, beside a 2.5 GiB job."""
        self.job(CAPTURE, cur=int(2.5 * GIB))
        self.job(TRAIN, cur=1 * GIB)
        self.unit(OC, 40 * GIB)
        out = self.short(self.guard())
        self.assertNotIn("stop", out)
        self.assertEqual(self.killed(), [])
        self.assertEqual(out["host_short"]["why"], "openchamber.service holds 40.0 GiB, the largest job 2.5 GiB")

    def test_a_large_job_beside_a_larger_session_or_user_is_left(self):
        self.job(CAPTURE, cur=13 * GIB)
        self.unit(OC, 33 * GIB)
        self.assertIn("host_short", self.short(self.guard()))
        (self.base / "app.slice" / OC / "memory.stat").write_text("anon 1\n")
        other = self.base.parent.parent / "user-2.slice"
        other.mkdir()
        (other / "memory.stat").write_text(f"anon {30 * GIB}\n")
        self.assertIn("user-2.slice holds 30.0 GiB", self.short(self.guard(), 100)["host_short"]["why"])
        self.assertEqual(self.killed(), [])

    def test_systemctl_stops_it_where_cgroup_kill_cannot(self):
        (self.slice / f"{CAPTURE}.service" / "cgroup.kill").unlink()
        self.job(CAPTURE, cur=35 * GIB)
        with mock.patch.object(jobs, "_emit"):
            self.assertTrue(self.short(self.guard())["stop"]["stopped"])
        self.assertEqual(len(self.stops()), 1)

    def test_the_next_stop_waits_for_the_memory_to_come_back(self):
        self.job(CAPTURE, cur=20 * GIB)
        self.job(TRAIN, cur=19 * GIB)
        g, hits = self.guard(), []
        with mock.patch.object(jobs, "_emit"):
            g.tick(T0)
            for t in range(2, 24, 2):
                self.host(400_000, 13 * GIB)
                r = g.tick(T0 + t)
                if r.get("stop"):
                    hits.append((t, r["stop"]["unit"]))
                    (self.slice / f"{r['stop']['unit']}.service" / "memory.stat").write_text("anon 0\n")
        self.assertEqual(hits, [(2, CAPTURE), (18, TRAIN)])

    def test_off(self):
        self.job(CAPTURE, cur=35 * GIB)
        for text in ("[jobs]\nhost_guard = false\n", "[jobs]\npsi_guard = false\n"):
            self.config(text)
            self.assertEqual({k for k in self.short(self.guard()) if k != "psi"}, set())
        self.assertEqual(self.killed(), [])


class Sessions(HostCase):
    def test_near_the_limit_is_said_once_with_the_process(self):
        self.process(77, 9 * GIB, "python", "/work/lane")
        self.process(78, 1 * GIB, "node", "/work/other")
        self.unit(OC, 5 * GIB, mx=16 * GIB, pids=(77, 78))
        self.unit(CLAUDE, 1 * GIB, mx=16 * GIB, parent="shoal.slice")
        s = host_memory.Sessions(str(T / "cg"), str(self.proc), uid=1)
        rows, evs = s.tick(config.session_units())
        self.assertEqual((rows[OC], evs), ({"use": 5120, "max": 16384, "oom": 0}, []))
        self.assertIn(CLAUDE, rows)
        self.unit(OC, 13 * GIB, mx=16 * GIB, pids=(77, 78))
        _, evs = s.tick(config.session_units())
        self.assertEqual([e["kind"] for e in evs], ["session-near"])
        self.assertIn("openchamber.service, which the sessions on this host share, holds 13.0 GiB of its 16.0 GiB limit: "
                      "the largest is python (pid 77, 9.0 GiB, in /work/lane)", host_memory.event_text(evs[0]))
        self.assertEqual(s.tick(config.session_units())[1], [])
        # killed there: the process is gone, its name is not
        (self.base / "app.slice" / OC / "cgroup.procs").write_text("78\n")
        self.unit(OC, 11 * GIB, mx=16 * GIB, oom=1, pids=(78,))
        _, evs = s.tick(config.session_units())
        self.assertEqual([(e["kind"], e["kills"], e["top"]["pid"]) for e in evs], [("session-oom", 1, 77)])
        self.unit(OC, 1 * GIB, mx=16 * GIB, oom=1)
        s.tick(config.session_units())
        self.unit(OC, 14 * GIB, mx=16 * GIB, oom=1, pids=(78,))
        self.assertEqual([e["kind"] for e in s.tick(config.session_units())[1]], ["session-near"])

    def test_units_from_the_host_config(self):
        self.config('[jobs]\nsession_units = ["mine.service"]\n')
        self.assertEqual(config.session_units(), ("mine.service",))


class Outside(HostCase):
    """2026-12-17: a 47 GiB model check over ssh filled a host, and its earlyoom ended three jobs instead."""
    SSH = "user.slice/user-1000.slice/session-9.scope"
    JOB = f"user@1000/shoal.slice/shoal-jobs.slice/{CAPTURE}.service"

    def proc_(self, pid, gib, comm="python", cg=None, tty=0, ppid=1, adj=0):
        self.process(pid, gib * GIB, comm, "/work/lane")
        d = self.proc / str(pid)
        (d / "stat").write_text(f"{pid} (a ) b) S {ppid} 1 1 {tty} " + "0 " * 14 + f"{1000 + pid} 0\n")
        (d / "oom_score_adj").write_text(f"{adj}\n")
        return {"pid": pid, "uid": os.getuid(), "rss_mib": gib * 1024, "comm": comm, "cg": cg or self.SSH}

    def adj(self, pid):
        return int((self.proc / str(pid) / "oom_score_adj").read_text())

    def tick(self, o, *procs, t=0.0, limit=8):
        return o.tick(T0 + t, list(procs), (OC, CLAUDE), limit)

    def test_a_large_command_is_put_first_in_line_and_said_once(self):
        o, p = host_memory.Outside(str(self.proc)), self.proc_(5, 12)
        evs, gone = self.tick(o, p)
        self.assertEqual((self.adj(5), [e["kind"] for e in evs], gone), (host_memory.OUTSIDE_ADJ, ["outside"], []))
        text = host_memory.event_text(evs[0])
        self.assertIn("a command outside every job unit holds 12.0 GiB: the largest is python (pid 5, 12.0 GiB, in /work/lane)", text)
        self.assertIn("it is now ended before any job", text)
        self.assertEqual(self.tick(o, p, t=2)[0], [])
        # the next one like it is marked too, and said again only an hour later
        self.assertEqual((self.tick(o, self.proc_(6, 12), t=60)[0], self.adj(6)), ([], host_memory.OUTSIDE_ADJ))
        self.assertEqual(len(self.tick(o, self.proc_(7, 12), t=3700)[0]), 1)

    def test_what_is_left_alone(self):
        self.proc_(50, 1, "zed-remote-serv")
        cases = {"small": self.proc_(10, 7), "a job": self.proc_(11, 20, cg=self.JOB), "a terminal": self.proc_(12, 20, tty=34817),
                 "an agent's client": self.proc_(13, 20, "claude"), "an editor": self.proc_(14, 20, "zed-remote-serv"),
                 "its language server": self.proc_(15, 20, "oxide", ppid=50),
                 "a service": self.proc_(16, 20, cg="user@1000/app.slice/db.service"),
                 "a container": self.proc_(17, 20, cg=self.SSH + "/docker-ab.scope"),
                 "another user": dict(self.proc_(18, 20), uid=os.getuid() + 1)}
        for what, p in cases.items():
            with self.subTest(what):
                self.assertEqual(self.tick(host_memory.Outside(str(self.proc)), p), ([], []))
                self.assertEqual(self.adj(p["pid"]), 0)
        self.assertEqual(self.tick(host_memory.Outside(str(self.proc)), self.proc_(19, 20), limit=0), ([], []))

    def test_a_command_in_a_session_unit_counts_with_a_terminal_and_is_never_lowered(self):
        p = self.proc_(20, 20, cg=f"user@1000/app.slice/{OC}", tty=34817, adj=900)
        evs, _ = self.tick(host_memory.Outside(str(self.proc)), p)
        self.assertEqual((len(evs), evs[0]["raised"], self.adj(20)), (1, True, 900))

    def test_what_cannot_be_marked_is_said(self):
        p = self.proc_(21, 20)
        (self.proc / "21" / "oom_score_adj").unlink()
        (self.proc / "21" / "oom_score_adj").mkdir()
        evs, _ = self.tick(host_memory.Outside(str(self.proc)), p)
        self.assertFalse(evs[0]["raised"])
        self.assertIn("jobs may be ended for it", host_memory.event_text(evs[0]))

    def vanish(self, avail, then=None):
        import shutil
        o, job, ssh = host_memory.Outside(str(self.proc)), self.proc_(30, 15, cg=self.JOB), self.proc_(31, 47)
        self.host(0, avail)
        self.tick(o, job, ssh)
        if then is not None:
            self.host(0, then)
        shutil.rmtree(self.proc / "30")
        return self.tick(o, ssh, t=2)[1]

    def test_a_job_process_that_vanishes_on_a_short_host_is_looked_up(self):
        gone = self.vanish(2 * GIB, then=18 * GIB)  # the memory it held is back by the next tick
        self.assertEqual([(g["pid"], g["unit"], g["avail_bytes"], g["top"]["pid"]) for g in gone], [(30, CAPTURE, 2 * GIB, 31)])
        self.assertEqual(self.vanish(30 * GIB), [])  # it ended by itself

    def test_earlyoom_s_journal(self):
        out = ('mem avail:  5034 of 126456 MiB ( 3.98%), swap free: 4096 of 8191 MiB (50.00%)\n'
               'sending SIGTERM to process 30 uid 1000 "python": badness 1173, VmRSS 14886 MiB\n')
        with mock.patch.object(host_memory.subprocess, "run", lambda *a, **k: mock.Mock(stdout=out)):
            self.assertEqual(host_memory.earlyoom_kills(T0), {30: ("SIGTERM", 14886)})
        with mock.patch.object(host_memory.subprocess, "run", side_effect=OSError):
            self.assertEqual(host_memory.earlyoom_kills(T0), {})

    def test_systemd_oomd_s_journal(self):
        base = "/user.slice/user-1.slice/user@1.service/shoal.slice/shoal-jobs.slice"
        out = (f"Considered 3 cgroups for killing, top candidates were:\n        Path: {base}/{TRAIN}.service\n"
               f"Killed {base}/{CAPTURE}.service due to memory pressure for {base} being 78.50% > 60.00% for > 30s with "
               "reclaim activity\n")
        with mock.patch.object(host_memory.subprocess, "run", lambda *a, **k: mock.Mock(stdout=out)):
            self.assertEqual(host_memory.oomd_kills(T0), {CAPTURE: 78.5})
        with mock.patch.object(host_memory.subprocess, "run", side_effect=OSError):
            self.assertEqual(host_memory.oomd_kills(T0), {})

    def explain(self, kills, running=False):
        self.host(0, 2 * GIB)
        job = {"pid": 30, "unit": CAPTURE, "rss_mib": 15000, "ts": T0, "avail_bytes": 2 * GIB, "total_bytes": RAM,
               "top": {"pid": 31, "comm": "python", "rss_mib": 47 * 1024, "cwd": "/work/lane"}}
        g = slice_guard.SliceGuard(notify=self.told.append, proc=str(self.proc), uid=1, kills=lambda since: kills,
                                   spawn=lambda fn: fn())
        if not running:
            import shutil
            shutil.rmtree(self.slice / f"{CAPTURE}.service")
        with mock.patch.object(jobs, "_emit"), mock.patch.object(slice_guard.time, "sleep", lambda s: None), \
                mock.patch.object(slice_guard, "KILL_END_S", 0.0):
            g.explain_kill(job)
        return jobs.parse_guard(jobs._read_raw(jobs.guard_path(CAPTURE)))

    def test_the_job_s_record_names_the_killer_and_the_cause(self):
        rec = self.explain({30: ("SIGTERM", 14886)})
        self.assertEqual(jobs.guard_word(rec), "host-oom")
        text = slice_guard.notice_text(self.told[0])
        self.assertTrue(text.startswith(f"HOST-OOM {CAPTURE} on "), text)
        for part in ("(earlyoom, SIGTERM)", "not by shoal", "2.0 GiB of 62.0 GiB were available", "picked held 14.5 GiB",
                     "held 47.0 GiB then: the largest is python (pid 31", "Relaunch it"):
            self.assertIn(part, text)

    def test_a_job_that_goes_on_keeps_no_record(self):
        self.assertEqual(self.explain({30: ("SIGTERM", 14886)}, running=True), {})
        self.assertIn("runs on: check its log", slice_guard.notice_text(self.told[0]))

    def test_nothing_is_claimed_when_the_journal_does_not_name_it(self):
        self.assertEqual((self.explain({99: ("SIGTERM", 1)}), self.told), ({}, []))

    def test_size_from_the_host_config(self):
        for text, want in (("", 8.0), ("outside_gib = 4", 4.0), ("outside_gib = 0", 0.0), ('outside_gib = "x"', 8.0), ("outside_gib = -1", 8.0)):
            self.config(f"[jobs]\n{text}\n")
            self.assertEqual(config.outside_gib(), want, text)


class Sampler(HostCase):
    def test_the_sampler_hands_both_on(self):
        self.config('server = "h1"\n')
        f = resource_usage.FastSampler("h1", T / "data" / "_resources", str(self.proc), str(T / "cg"), guard=self.guard())
        got, job = [], {"pid": 1, "unit": CAPTURE}
        f.guard.explain_kill = got.append
        f.outside.tick = lambda now, procs, units, gib: ([{"kind": "outside", "top": {}}], [job])
        with mock.patch.object(resource_usage, "log"):
            f.tick(T0)
        self.assertEqual((got, [e["kind"] for e in host_memory.events(T / "data" / "_resources", "h1", T0)]), ([job], ["outside"]))

    def sampler(self):
        return resource_usage.FastSampler("h1", T / "data" / "_resources", str(self.proc), str(T / "cg"),
                                          guard=self.guard())

    def test_a_gap_and_a_short_host_are_kept_for_health(self):
        self.job(CAPTURE, cur=1 * GIB)
        self.unit(OC, 40 * GIB)
        f, d = self.sampler(), T / "data" / "_resources"
        with mock.patch.object(resource_usage, "log"):
            f.tick(T0)
            for t in (2, 4, 6):
                self.host(400_000, 13 * GIB)
                rec = f.tick(T0 + t)
            self.assertIn("openchamber.service holds 40.0 GiB", rec["host_short"]["why"])
            self.assertIn(OC, rec["sessions"])
            f.tick(T0 + 235)
        evs = host_memory.events(d, "h1", T0)
        self.assertEqual([e["kind"] for e in evs], ["host-short", "gap"])  # one for the spell, not one a tick
        self.assertEqual(evs[1]["seconds"], 229)
        self.assertIn("could not write for 229 s", host_memory.event_text(evs[1]))
        self.assertIn("No job was stopped: openchamber.service holds 40.0 GiB", host_memory.event_text(evs[0]))

    def test_the_file_stays_short_and_a_torn_line_is_skipped(self):
        d = T / "data" / "_resources"
        with mock.patch.object(host_memory, "EVENTS_KEEP", 5):
            for i in range(30):
                host_memory.append_event(d, "h1", {"ts": T0 + i, "kind": "gap"})
        p = Path(host_memory.events_path(d, "h1"))
        self.assertLessEqual(len(p.read_text().splitlines()), 10)
        with p.open("a") as fh:
            fh.write('{"ts": 18000')
        self.assertEqual(host_memory.events(d, "h1", T0)[-1]["ts"], T0 + 29)


class Health(HostCase):
    def setUp(self):
        super().setUp()
        self.config('server = "h1"\n')
        self.dir = T / "data" / "_resources"
        (self.dir / "h1").mkdir(parents=True)
        patch = mock.patch.object(health, "speaks_for_host", lambda spec: True)
        patch.start()
        self.addCleanup(patch.stop)

    def checks(self):
        with mock.patch.object(config, "server", lambda: "h1"):
            return health.host_memory_checks(None, str(self.dir), T0 + 600)

    def record(self, at):
        import time
        p = self.dir / "h1" / f"fast-{time.strftime('%Y%m%d', time.gmtime(T0))}.jsonl"
        p.write_text("{}\n")
        os.utime(p, (T0 + at, T0 + at))

    def test_events_become_conditions(self):
        self.record(599)
        self.assertEqual(self.checks(), [])
        host_memory.append_event(self.dir, "h1", {"ts": T0 - 3600, "kind": "gap", "seconds": 90})  # over an hour ago
        host_memory.append_event(self.dir, "h1", {"ts": T0 + 10, "kind": "gap", "seconds": 227})
        host_memory.append_event(self.dir, "h1", {"ts": T0 + 20, "kind": "session-oom", "unit": CLAUDE, "max": 16384,
                                                  "kills": 1, "top": {"pid": 5, "comm": "python", "rss_mib": 9000,
                                                                      "owner": "tl"}})
        host_memory.append_event(self.dir, "h1", {"ts": T0 + 30, "kind": "outside", "unit": "pid-9", "raised": True,
                                                  "top": {"pid": 9, "comm": "python", "rss_mib": 9000, "owner": "tl"}})
        got = self.checks()
        self.assertEqual([(c["condition"], c["owner"]) for c in got], [("host-memory", ""), ("session-memory", "tl"),
                                                                       ("session-memory", "tl")])
        self.assertIn("python (pid 5 of tl, 8.8 GiB)", got[1]["detail"])
        for c in got:
            self.assertIn(c["condition"], health.LADDERS)
            self.assertIn(c["condition"], health.HOLD_EXEMPT)

    def test_a_stopped_sampler_is_one_condition_and_an_absent_one_is_none(self):
        self.assertEqual(self.checks(), [])  # never ran here
        self.record(0)
        got = self.checks()
        self.assertEqual([c["condition"] for c in got], ["host-memory"])
        self.assertIn("has written nothing for 10 min", got[0]["detail"])
        self.assertEqual(got[0]["key"], self.checks()[0]["key"])


class Speaks(unittest.TestCase):
    def test_the_first_live_shoal_by_id(self):
        class Role:
            def __init__(self, session): self.session = session
        class Spec:
            def __init__(self, sid, *s): self.sid, self.roles = sid, [Role(x) for x in s]
        specs = {"a": Spec("a", ""), "b": Spec("b", "s1"), "c": Spec("c", "s2")}  # every role of `a` is parked
        with mock.patch("priority.known_roles", lambda: [{"sid": k} for k in "cab"]), \
                mock.patch.object(health, "find_spec", lambda sid: sid), \
                mock.patch.object(health, "is_local", lambda r, s: True), \
                mock.patch.object(health.ShoalSpec, "load", lambda sid: specs[sid]):
            self.assertEqual([k for k in "abc" if health.speaks_for_host(specs[k])], ["b"])


if __name__ == "__main__":
    unittest.main()
