"""The jobs-slice memory guard (shoal/slice_guard.py) that `resources watch` runs: on a fake cgroup tree
(SHOAL_CGROUP_ROOT) with a stub systemctl, it stops the job unit with the most reclaim in `shoal-jobs.slice` once the
slice's full memory pressure has held at or above the threshold for the whole window, at most once per cooldown, never
anything outside the slice, and not at all with `[jobs] psi_guard = false`; the job's `wait` then names the guard in
its verdict, and the role and the operator are told. Nothing real is stopped: systemctl is a stub that only logs."""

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
from contextlib import redirect_stdout
from unittest import mock

TMP = tempfile.TemporaryDirectory()
T = Path(TMP.name)
SLICE_CG = "/user.slice/user-1.slice/user@1.service/shoal.slice/shoal-jobs.slice"
ENV = {"SHOAL_STATE_ROOT": str(T / "state"), "SHOAL_DATA_ROOT": str(T / "data"), "SHOAL_CONFIG": str(T / "host.toml"),
       "SHOAL_CGROUP_ROOT": str(T / "cg"), "SHOAL_LEDGER_DIR": str(T / "ledger"), "HOME": str(T / "home"),
       "STUB_LOG": str(T / "systemctl.log"), "SLICE_CG": SLICE_CG,
       "PATH": f"{T / 'bin'}:{os.environ.get('PATH', '')}"}
os.environ.update(ENV)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import config  # noqa: E402
import jobs  # noqa: E402
import slice_guard  # noqa: E402

GIB = 1 << 30
T0 = 1_800_000_000.0  # the epoch the tests' clock counts from (a guard record's time is compared with a run's start)
SID = "t1"
CAPTURE = f"shoal-{SID}-tl-capture"      # the big one: most memory, little reclaim
TRAIN = f"shoal-{SID}-up-train"          # the thrashing one: most reclaim


def psi(full, some=None):
    some = full if some is None else some
    return (f"some avg10={some:.2f} avg60={some:.2f} avg300=0.00 total=1\n"
            f"full avg10={full:.2f} avg60={full:.2f} avg300=0.00 total=1\n")


class GuardCase(unittest.TestCase):
    """The fake cgroup tree, stub systemctl and helpers the guard's tests share."""

    def setUp(self):
        for k, v in ENV.items():
            os.environ[k] = v
        for d in ("state", "data", "cg", "ledger", "home", "bin"):
            (T / d).mkdir(exist_ok=True)
        stub = T / "bin" / "systemctl"
        stub.write_text('#!/bin/sh\necho "$*" >> "$STUB_LOG"\n'
                        'case "$*" in *show*ControlGroup*) echo "$SLICE_CG";; esac\nexit 0\n')
        stub.chmod(0o755)
        self.config("")
        self.slice = Path(ENV["SHOAL_CGROUP_ROOT"] + SLICE_CG)
        self.slice.mkdir(parents=True)
        self.set_psi(0)
        self.job(CAPTURE, cur=14 * GIB, pgscan=1000, peak=15 * GIB)
        self.job(TRAIN, cur=6 * GIB, pgscan=1000)
        # a child of the slice that is not a job unit, with the most reclaim and memory of all: never a candidate
        self.job("user-made.scope", cur=40 * GIB, pgscan=10)
        # a role's watcher and a session outside the slice, thrashing harder still: never touched
        self.outside = Path(ENV["SHOAL_CGROUP_ROOT"], "user.slice/user-1.slice/user@1.service/app.slice")
        for unit in (f"shoal-{SID}-tl-watch.service", "session-7.scope"):
            d = self.outside / unit
            d.mkdir(parents=True)
            (d / "memory.current").write_text(f"{50 * GIB}\n")
            (d / "memory.stat").write_text("anon 1\npgscan 999999999\n")
            (d / "memory.pressure").write_text(psi(99))
        self.told = []

    def tearDown(self):
        import shutil
        for d in ("state", "data", "cg", "ledger", "home", "bin"):
            shutil.rmtree(T / d, ignore_errors=True)
        Path(ENV["STUB_LOG"]).unlink(missing_ok=True)

    def config(self, text):
        Path(ENV["SHOAL_CONFIG"]).write_text(text)
        config._CACHE.clear()  # two writes within one mtime tick read alike otherwise

    def set_psi(self, full):
        (self.slice / "memory.pressure").write_text(psi(full))

    def job(self, name, cur, pgscan=None, peak=None):
        d = self.slice / (name if "." in name else f"{name}.service")
        d.mkdir(exist_ok=True)
        (d / "memory.current").write_text(f"{cur}\n")
        (d / "memory.stat").write_text(f"anon {cur}\nfile 0\n" + (f"pgscan {pgscan}\n" if pgscan is not None else ""))
        if peak is not None:
            (d / "memory.peak").write_text(f"{peak}\n")

    def scan(self, name, n):
        d = self.slice / f"{name}.service"
        (d / "memory.stat").write_text(f"anon 1\nfile 0\npgscan {n}\n")

    def child_pressure(self, name, full):
        (self.slice / f"{name}.service" / "memory.pressure").write_text(psi(full))

    def slice_stat(self, cur, high, inactive=0, anon=None, file=0):
        (self.slice / "memory.current").write_text(f"{cur}\n")
        (self.slice / "memory.high").write_text(f"{high}\n" if high else "max\n")
        (self.slice / "memory.max").write_text("max\n")
        (self.slice / "memory.stat").write_text(
            f"anon {cur if anon is None else anon}\nfile {file}\ninactive_file {inactive}\n")

    def guard(self, total=64 * GIB, avail=40 * GIB):
        return slice_guard.SliceGuard(notify=self.told.append, proc=str(T / "proc"),
                                      memory=lambda: {"total_bytes": total, "available_bytes": avail})

    def calls(self):
        p = Path(ENV["STUB_LOG"])
        return [ln for ln in p.read_text().splitlines()] if p.exists() else []

    def raises(self):
        return [c for c in self.calls() if "set-property" in c]

    def stops(self):
        return [c for c in self.calls() if c.startswith("--user stop")]

    def run_for(self, g, start, end, step=2.0, full=None, during=None):
        """Tick `g` every `step` seconds from `start` to `end` (inclusive) at pressure `full`; returns the stops made."""
        out, t = [], start
        if full is not None:
            self.set_psi(full)
        while t <= end:
            if during:
                during(t)
            r = g.tick(T0 + t)
            if r.get("stop"):
                out.append(r["stop"])
            t += step
        return out

    def record(self, unit, slug, name):
        p = jobs.paths(SID, unit)
        os.makedirs(p["sdir"], exist_ok=True)
        meta = {"unit": unit, "shoal": SID, "slug": slug, "name": name, "cmd": ["python", "capture.py"],
                "started_utc": "2026-01-01T00:00:00Z", "log": p["log"], "rc_file": p["rc"], "memory_max": "16G",
                "slice": {"name": jobs.JOBS_SLICE, "high": "32G", "max": "38G"}}
        Path(p["meta"]).write_text(json.dumps(meta))
        return meta


class Guard(GuardCase):
    # ---- the rule -------------------------------------------------------------------------------------------

    def test_below_threshold_does_nothing(self):
        g = self.guard()
        self.assertEqual(self.run_for(g, 0, 600, full=59.9, during=lambda t: self.scan(TRAIN, 1000 + int(t) * 100)),
                         [])
        self.assertEqual(self.stops(), [])
        self.assertEqual(g.tick(T0 + 602)["psi"]["full10"], 59.9)

    def test_above_for_less_than_the_window_does_nothing(self):
        g = self.guard()
        self.run_for(g, 0, 26, full=80)        # 26 s above
        self.run_for(g, 28, 28, full=10)       # one dip resets the window
        self.run_for(g, 30, 58, full=80)       # 28 s above
        self.assertEqual(self.stops(), [])

    def test_sustained_stops_the_highest_reclaim_job_once_per_cooldown(self):
        g = self.guard()
        grow = lambda t: (self.scan(TRAIN, 1000 + int(t) * 5000), self.scan(CAPTURE, 1000 + int(t) * 10))  # noqa: E731
        made = self.run_for(g, 0, 30, full=75, during=grow)   # the window holds from 0 s: the stop comes at 30 s
        self.assertEqual(len(made), 1, made)
        rec = made[0]
        self.assertEqual((rec["unit"], rec["picked_by"], rec["stopped"]), (TRAIN, "pgscan", True))
        self.assertGreaterEqual(rec["sustained_s"], 30)
        self.assertEqual((rec["sid"], rec["slug"]), ("", ""))  # no record of it here: nobody to tell
        self.assertEqual(self.stops(), [f"--user stop {TRAIN}.service"])
        # still thrashing: nothing more inside the cooldown (300 s from the stop) ...
        self.assertEqual(self.run_for(g, 32, 328, full=75, during=grow), [])
        self.assertEqual(len(self.stops()), 1)
        # ... and one more stop once it has passed, its fresh window having held since just after the first
        made = self.run_for(g, 330, 400, full=75, during=grow)
        self.assertEqual(len(made), 1)
        self.assertEqual(len(self.stops()), 2)
        self.assertEqual(self.told, [rec, made[0]])

    def test_a_job_that_holds_next_to_nothing_is_never_picked(self):
        # 2026-12-17: three jobs filled the slice; the one stopped had started 12 s before and held 9 MB
        small = "shoal-g-b-small"
        self.job(small, cur=9 << 20, pgscan=0)
        self.child_pressure(small, 16)
        self.child_pressure(CAPTURE, 60)
        self.child_pressure(TRAIN, 60)
        grow = lambda t: (self.scan(small, int(t) * 9000), self.scan(TRAIN, 1000 + int(t) * 50))  # noqa: E731
        made = self.run_for(self.guard(), 0, 30, full=75, during=grow)
        self.assertEqual([m["unit"] for m in made], [TRAIN])
        # the only stalled job is the small one: its stop would free nothing, so nothing is stopped
        self.child_pressure(CAPTURE, 0)
        self.child_pressure(TRAIN, 0)
        self.assertEqual(self.run_for(self.guard(), 0, 60, full=75, during=grow), [])

    def test_a_critical_job_goes_last(self):
        (self.slice / f"{TRAIN}.service" / "memory.low").write_text(f"{6 * GIB}\n")
        grow = lambda t: self.scan(TRAIN, 1000 + int(t) * 5000)  # noqa: E731
        self.child_pressure(TRAIN, 80)
        self.child_pressure(CAPTURE, 0)  # only the critical one stalls: what the other holds is what it lacks
        made = self.run_for(self.guard(), 0, 30, full=75, during=grow)
        self.assertEqual([m["unit"] for m in made], [CAPTURE])
        # alone with a job that holds next to nothing, it is stopped like any other: the host must not stall for it
        (self.slice / f"{CAPTURE}.service" / "memory.current").write_text(f"{9 << 20}\n")
        made = self.run_for(self.guard(), 0, 30, full=75, during=grow)
        self.assertEqual([m["unit"] for m in made], [TRAIN])

    # ---- the job that just filled the slice goes first (2026-12-24) ----------------------------------------------

    def started(self, unit, ago, at=30.0):
        """Give `unit` a record that says it started `ago` seconds before the tick at `at`."""
        self.record(unit, "tl", unit[-5:])
        p = Path(jobs.paths(SID, unit)["meta"])
        meta = dict(json.loads(p.read_text()), started_utc=slice_guard.time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", slice_guard.time.gmtime(T0 + at - ago)))
        p.write_text(json.dumps(meta))

    def held_run(self, held, ages, critical=(), end=30, guard=None):
        """One window over jobs holding `held` GiB, the first with the most reclaim, all of them stalled."""
        import shutil
        for k in (CAPTURE, TRAIN):
            shutil.rmtree(self.slice / f"{k}.service", ignore_errors=True)
        for i, (name, gib_) in enumerate(held.items()):
            self.job(name, cur=int(gib_ * GIB), pgscan=0)
            self.child_pressure(name, 30)
            if name in ages:
                self.started(name, ages[name])
            if name in critical:
                (self.slice / f"{name}.service" / "memory.low").write_text("1\n")
        def grow(t):
            for i, (name, gib_) in enumerate(held.items()):
                d = self.slice / f"{name}.service"
                if d.is_dir():
                    (d / "memory.stat").write_text(f"anon {int(gib_ * GIB)}\nfile 0\npgscan {int(t) * (9000 if i == 0 else 100)}\n")
        return self.run_for(guard or self.guard(), 0, end, full=78, during=grow)

    def test_a_job_that_just_started_goes_before_one_that_ran_long(self):
        old, new, newer = (f"shoal-{SID}-tl-{n}" for n in ("older", "newaa", "newbb"))
        # the four stops of 2026-12-24 (GiB held, seconds of age): the old job was stopped each time
        for old_held, fresh in ((20.4, {new: (12.1, 151), newer: (12.4, 382)}), (15.0, {new: (12.1, 223)}),
                                (12.2, {new: (14.1, 92), newer: (13.6, 92)}), (18.5, {new: (28.8, 93), newer: (12.9, 400)})):
            made = self.held_run({old: old_held, **{k: v[0] for k, v in fresh.items()}},
                                 {old: 4000, **{k: v[1] for k, v in fresh.items()}})
            self.assertEqual([(m["unit"], m["picked_by"], m["age_s"]) for m in made], [(new, "fresh", fresh[new][1])], old_held)
            self.assertEqual({j["unit"] for j in made[0]["jobs"]}, {old, *fresh})
            self.assertIn("min before and held enough to matter", slice_guard.notice_text(made[0]))
            for k in (old, new, newer):
                import shutil
                shutil.rmtree(self.slice / f"{k}.service", ignore_errors=True)
        rec = made[0]["jobs"][0]
        self.assertEqual((rec["unit"], rec["held_bytes"], rec["full10"], rec["age_s"]), (new, int(28.8 * GIB), 30.0, 93))

    def test_a_fresh_job_that_would_free_little_or_is_critical_stays(self):
        old, new = f"shoal-{SID}-tl-older", f"shoal-{SID}-tl-newaa"
        self.assertEqual([m["unit"] for m in self.held_run({old: 20, new: 9}, {old: 4000, new: 60})], [old])
        self.assertEqual([m["unit"] for m in self.held_run({old: 20, new: 15}, {old: 4000, new: 60}, critical=(new,))], [old])
        (self.slice / f"{new}.service" / "memory.low").unlink()
        self.assertEqual([m["unit"] for m in self.held_run({old: 20, new: 15}, {old: 4000, new: 700})], [old])
        self.assertEqual([m["picked_by"] for m in self.held_run({old: 20, new: 15}, {old: 60, new: 300})], ["pgscan"])

    def test_the_age_of_a_job_started_from_another_host(self):
        g, d = self.guard(), self.slice / f"{TRAIN}.service"
        self.assertIsNone(g.age(str(self.slice), f"{TRAIN}.service", T0))
        (d / "cgroup.procs").write_text("41\n42\n")
        hz = os.sysconf("SC_CLK_TCK")
        for pid, start in ((41, 900), (42, 950)):
            (T / "proc" / str(pid)).mkdir(parents=True, exist_ok=True)
            (T / "proc" / str(pid) / "stat").write_text(f"{pid} (a b) S " + " ".join(["0"] * 18) + f" {start * hz} 0\n")
        (T / "proc" / "uptime").write_text("1000.0 5.0\n")
        self.assertEqual(g.age(str(self.slice), f"{TRAIN}.service", T0), 100.0)

    # ---- a job that another killer ended (systemd-oomd, 2026-12-24) ------------------------------------------------

    def gone_run(self, kills, at=28, end=60, full_after=78):
        """TRAIN leaves the slice at `at`; returns (guard, stops)."""
        import shutil
        g = slice_guard.SliceGuard(notify=self.told.append, proc=str(T / "proc"), oomd=lambda since: kills,
                                   spawn=lambda fn: fn(), memory=lambda: {"total_bytes": 64 * GIB, "available_bytes": 40 * GIB})
        def during(t):
            self.set_psi(78 if t < at else full_after)
            self.scan(CAPTURE, 1000 + int(t) * 500)
            if t == at:
                shutil.rmtree(self.slice / f"{TRAIN}.service")
        with mock.patch.object(slice_guard.time, "sleep", lambda s: None), mock.patch.object(jobs, "_emit"):
            return g, self.run_for(g, 0, end, during=during)

    def test_no_second_job_is_stopped_right_after_one_left(self):
        self.record(TRAIN, "up", "train")
        _, made = self.gone_run({TRAIN: 78.5}, end=40)
        self.assertEqual(made, [])  # its window was full at 30 s, two seconds after the other's end
        self.assertEqual([(t["unit"], t["killer"]) for t in self.told], [(TRAIN, "systemd-oomd")])
        rec = jobs.parse_guard(jobs._read_raw(jobs.guard_path(TRAIN)))
        self.assertEqual((jobs.guard_word(rec), rec["peak_bytes"], rec["slug"]), ("host-oom", 6 * GIB, "up"))
        text = slice_guard.notice_text(self.told[0])
        for part in (f"HOST-OOM {TRAIN} on ", "systemd-oomd", "not at a limit of its own", "stood at 78.5%", "6.0 GiB"):
            self.assertIn(part, text)

    def test_pressure_that_stays_after_it_stops_one(self):
        _, made = self.gone_run({}, end=60)
        self.assertEqual([m["unit"] for m in made], [CAPTURE])
        self.assertEqual(made[0]["ts"], slice_guard.time.strftime("%Y-%m-%dT%H:%M:%SZ", slice_guard.time.gmtime(T0 + 44)))
        self.assertEqual([t.get("killer") for t in self.told], [None])  # it ended by itself: nothing claimed

    def test_a_kill_is_named_when_the_pressure_fell_at_once(self):
        _, made = self.gone_run({TRAIN: 63.0}, full_after=50)
        self.assertEqual((made, [t["unit"] for t in self.told]), ([], [TRAIN]))

    def test_after_the_cooldown_a_fresh_window_is_needed(self):
        g = self.guard()
        self.run_for(g, 0, 40, full=75, during=lambda t: self.scan(TRAIN, 1000 + int(t) * 50))
        self.assertEqual(len(self.stops()), 1)
        self.run_for(g, 42, 300, full=10)                 # pressure fell after the stop
        self.run_for(g, 302, 352, full=75)                # past the cooldown, but only 50 s ...
        self.assertEqual(len(self.stops()), 2)            # ... which is a full window: the next stop
        g2 = self.guard()
        self.run_for(g2, 0, 40, full=75)
        self.run_for(g2, 42, 42, full=10)
        self.run_for(g2, 342, 360, full=75)               # cooldown over, window only 18 s old
        self.assertEqual(len(self.stops()), 3)

    def test_without_reclaim_counts_the_largest_job_is_stopped(self):
        self.job(CAPTURE, cur=14 * GIB, peak=15 * GIB)    # no pgscan line (an older kernel)
        self.job(TRAIN, cur=6 * GIB)
        made = self.run_for(self.guard(), 0, 34, full=90)
        self.assertEqual([(m["unit"], m["picked_by"], m["peak_bytes"]) for m in made], [(CAPTURE, "memory", 15 * GIB)])

    # ---- a job throttled at its own cap is told, not stopped (2026-12-13) -------------------------------------

    def own_cap_setup(self, slice_cur=9 * GIB, slice_high=40 * GIB, host_full=2.0):
        """The slice far below its ceiling, the host calm, TRAIN at its own 6G MemoryHigh with its high count rising."""
        (self.slice / "memory.current").write_text(f"{slice_cur}\n")
        (self.slice / "memory.high").write_text(f"{slice_high}\n" if slice_high else "max\n")
        (self.slice / "memory.max").write_text("max\n")
        if host_full is not None:
            Path(ENV["SHOAL_CGROUP_ROOT"], "memory.pressure").write_text(psi(host_full))
        (self.slice / f"{TRAIN}.service" / "memory.high").write_text(f"{6 * GIB}\n")

    def throttle(self, t):
        self.scan(TRAIN, 1000 + int(t) * 5000)
        (self.slice / f"{TRAIN}.service" / "memory.events").write_text(f"low 0\nhigh {100 + int(t) * 40}\nmax 0\n")

    def test_a_job_at_its_own_cap_is_told_not_stopped(self):
        self.config("[jobs]\npsi_guard_raise = false\n")
        self.own_cap_setup()
        g, told = self.guard(), []
        t = 0.0
        while t <= 40:
            self.set_psi(74)
            self.throttle(t)
            r = g.tick(T0 + t)
            told += r.get("self_throttled") or []
            self.assertNotIn("stop", r)
            t += 2
        self.assertEqual(self.stops(), [])
        self.assertEqual([(x["unit"], x["own_cap"], x["unit_high_bytes"]) for x in told], [(TRAIN, True, 6 * GIB)])
        self.assertEqual(self.told, told)
        text = slice_guard.notice_text(told[0])
        self.assertTrue(text.startswith(f"UNIT-CAP {TRAIN} on "), text)
        self.assertIn("NOT stopped", text)
        self.assertIn("of a 6.0 GiB MemoryHigh", text)
        self.assertIn("not raised: [jobs] psi_guard_raise = false", text)
        self.assertEqual(self.raises(), [])
        # still throttled: told again only after the cooldown, never stopped
        t = 42.0
        while t <= 400:
            self.set_psi(74)
            self.throttle(t)
            r = g.tick(T0 + t)
            told += r.get("self_throttled") or []
            t += 2
        self.assertEqual(self.stops(), [])
        self.assertEqual(len(told), 2)
        self.assertGreaterEqual(told[1]["ts"], told[0]["ts"])

    def raise_run(self, g, start=0.0, end=32.0):
        """Tick a job throttled at its own cap over one window; returns the records it was told with."""
        told, t = [], start
        while t <= end:
            self.set_psi(74)
            self.throttle(t)
            r = g.tick(T0 + t)
            self.assertNotIn("stop", r)
            told += r.get("self_throttled") or []
            t += 2
        return told

    def unit_high(self, gib_, mx=None, name=TRAIN):
        d = self.slice / f"{name}.service"
        (d / "memory.current").write_text(f"{int(gib_ * GIB)}\n")
        (d / "memory.high").write_text(f"{int(gib_ * GIB)}\n")
        (d / "memory.max").write_text(f"{int(mx * GIB)}\n" if mx else "max\n")

    def test_a_job_at_its_own_cap_is_raised_while_there_is_room(self):
        # the 2026-12-16 case: 14G declared, 16 of a 32G slice in use, 40 GiB of the host available
        self.own_cap_setup(slice_cur=16 * GIB, slice_high=32 * GIB)
        self.unit_high(14, 18)
        self.record(TRAIN, "up", "train")
        g = self.guard()
        told = self.raise_run(g)
        self.assertEqual(self.raises(), [f"--user set-property --runtime {TRAIN}.service "
                                         f"MemoryHigh={21 * GIB} MemoryMax={25 * GIB}"])
        self.assertEqual(self.stops(), [])
        self.assertEqual([(x["unit_high_bytes"], x["raised"]["high_bytes"]) for x in told], [(14 * GIB, 21 * GIB)])
        text = slice_guard.notice_text(told[0])
        self.assertIn("raised it from 14.0 GiB to 21.0 GiB", text)
        self.assertIn("--memory-gib 21", text)
        meta = json.loads(Path(jobs.paths(SID, TRAIN)["meta"]).read_text())
        self.assertEqual((meta["memory_high"], meta["memory_max"], meta["memory_raised"][0]["from"]),
                         ("21G", "25G", "14G"))
        # still throttled at the new cap: raised again without waiting for the cooldown, to 90% of the slice less the
        # neighbours' 2 GiB
        self.unit_high(21, 25)
        (self.slice / "memory.current").write_text(f"{23 * GIB}\n")
        told = self.raise_run(g, 34, 66)
        self.assertEqual([x["raised"]["high_bytes"] for x in told], [(int(0.9 * 32 * GIB) - 2 * GIB) >> 20 << 20])
        # and at that cap there is nothing left to give: told with the reason, not raised
        self.unit_high(26.79, 30.8)
        (self.slice / "memory.current").write_text(f"{int(28.79 * GIB)}\n")
        told = self.raise_run(g, 368, 400)
        self.assertEqual(len(self.raises()), 2)
        self.assertIn("shoal-jobs.slice has no more room", slice_guard.notice_text(told[0]))

    def calm_run(self, g, start=0.0, end=32.0, child=48, rising=True):
        """Tick with the slice calm (its neighbours work) and TRAIN stalled by itself at its own cap."""
        told, t = [], start
        self.child_pressure(CAPTURE, 0)
        self.child_pressure(TRAIN, child)
        while t <= end:
            self.set_psi(19)
            self.throttle(t if rising else 0)
            r = g.tick(T0 + t)
            self.assertNotIn("stop", r)
            told += r.get("self_throttled") or []
            t += 2
        return told

    def test_a_job_stalled_at_its_own_cap_is_raised_though_its_neighbours_work(self):
        # 2026-12-17: 14G declared, the job stalled 48% of the time, the slice 19%, 36 of 80 GiB of it free
        self.own_cap_setup(slice_cur=44 * GIB, slice_high=80 * GIB)
        self.unit_high(14, 18)
        self.record(TRAIN, "up", "train")
        g = self.guard()
        self.assertEqual(self.calm_run(g, end=28), [], "inside the window")
        told = self.calm_run(g, 30, 32)
        self.assertEqual(self.raises(), [f"--user set-property --runtime {TRAIN}.service "
                                         f"MemoryHigh={21 * GIB} MemoryMax={25 * GIB}"])
        self.assertIn("raised it from 14.0 GiB to 21.0 GiB", slice_guard.notice_text(told[0]))
        self.assertEqual((self.told, self.stops()), (told, []))
        self.unit_high(21, 25)
        self.assertEqual(len(self.calm_run(g, 34, 66)), 1, "still stalled at the new cap: a further window raises it again")

    def test_that_rule_needs_the_stall_the_cap_and_the_count_and_tells_nobody_without_room(self):
        self.own_cap_setup(slice_cur=44 * GIB, slice_high=80 * GIB)
        self.unit_high(14, 18)
        self.assertEqual(self.calm_run(self.guard(), end=100, child=24), [], "not stalled enough")
        self.assertEqual(self.calm_run(self.guard(), end=100, rising=False), [], "never throttled at its cap")
        g = self.guard()
        self.calm_run(g, 0, 20)
        self.calm_run(g, 22, 22, child=10)
        self.assertEqual(self.calm_run(g, 24, 50), [], "a dip starts the window over")
        (self.slice / f"{TRAIN}.service" / "memory.current").write_text(f"{9 * GIB}\n")
        self.assertEqual(self.calm_run(self.guard(), end=100), [], "not at its cap")
        self.unit_high(14, 18)
        (self.slice / "memory.current").write_text(f"{72 * GIB}\n")
        self.assertEqual(self.calm_run(self.guard(), end=400), [], "no room")
        self.config("[jobs]\npsi_guard_raise = false\n")
        self.assertEqual(self.calm_run(self.guard(), end=100), [])
        self.assertEqual((self.told, self.calls() and self.raises()), ([], []))

    def test_a_gpu_job_is_raised_to_the_gpu_share_only(self):
        self.own_cap_setup(slice_cur=16 * GIB, slice_high=32 * GIB)
        self.unit_high(14, 18)
        meta = self.record(TRAIN, "up", "train")
        path = Path(jobs.paths(SID, TRAIN)["meta"])
        path.write_text(json.dumps(dict(meta, gpus=1)))
        told = self.raise_run(self.guard())
        self.assertEqual([x["raised"]["high_bytes"] for x in told], [int(0.6 * 32 * GIB) >> 20 << 20])
        # admitted over the share by --admit-over-slice: the slice's room is the limit
        path.write_text(json.dumps(dict(meta, gpus=1, gpu_share={"override": "parity run"})))
        self.assertEqual([x["raised"]["high_bytes"] for x in self.raise_run(self.guard())], [21 * GIB])
        # already at the share: told with the reason
        path.write_text(json.dumps(dict(meta, gpus=1)))
        self.unit_high(19.2)
        told = self.raise_run(self.guard())
        self.assertIn("a GPU job may hold 0.6", told[0]["not_raised"])

    def test_no_raise_into_the_hosts_last_memory_or_on_unreadable_inputs(self):
        self.own_cap_setup(slice_cur=16 * GIB, slice_high=32 * GIB)
        self.unit_high(14, 18)
        told = self.raise_run(self.guard(avail=7 * GIB))  # 6.4 GiB stay free
        self.assertIn("the host has no more memory to spare", told[0]["not_raised"])
        told = self.raise_run(self.guard(avail=None))
        self.assertIn("could not be read", told[0]["not_raised"])
        self.assertEqual(self.raises(), [])
        told = self.raise_run(self.guard(avail=10 * GIB))  # 3.6 GiB to give: a smaller raise
        self.assertEqual([x["raised"]["high_bytes"] for x in told], [int(17.6 * GIB) >> 20 << 20])

    def test_a_refused_raise_is_told_to_both(self):
        self.own_cap_setup(slice_cur=16 * GIB, slice_high=32 * GIB)
        self.unit_high(14, 18)
        g = self.guard()
        g._set_memory = lambda *a: (False, "no such unit")
        told = self.raise_run(g)
        self.assertNotIn("raised", told[0])
        self.assertIn("systemd refused the raise (no such unit)", slice_guard.notice_text(told[0]))

    def test_own_cap_still_stops_when_the_slice_or_host_is_the_pressure(self):
        for kw in ({"slice_cur": 37 * GIB}, {"host_full": 80.0}, {"host_full": None}, {"slice_high": 0}):
            with self.subTest(**kw):
                self.tearDown()
                self.setUp()
                self.own_cap_setup(**kw)
                made = self.run_for(self.guard(), 0, 34, full=74, during=self.throttle)
                self.assertEqual([m["unit"] for m in made], [TRAIN], kw)

    def test_own_cap_needs_a_rising_high_count(self):
        self.own_cap_setup()
        made = self.run_for(self.guard(), 0, 34, full=74, during=lambda t: self.scan(TRAIN, 1000 + int(t) * 5000))
        self.assertEqual([m["unit"] for m in made], [TRAIN])  # no memory.events: nothing shows its own cap, stop

    # ---- issue #347: file cache is not use, a stalled child explains itself, and a near-zero child is never picked ----

    def test_effective_slice_use_ignores_inactive_file_cache(self):
        # Ceiling 80, current 85 of which 60 is inactive file: effective use 25 is far below the ceiling share,
        # so TRAIN at its own cap is told even though the raw current is over the ceiling. No child pressure
        # files here: this isolates the effective-use comparison from own_cap_explained.
        self.slice_stat(85 * GIB, 80 * GIB, inactive=60 * GIB, anon=25 * GIB, file=60 * GIB)
        Path(ENV["SHOAL_CGROUP_ROOT"], "memory.pressure").write_text(psi(2))
        (self.slice / f"{TRAIN}.service" / "memory.high").write_text(f"{6 * GIB}\n")
        g, told = self.guard(), []
        t = 0.0
        while t <= 40:
            self.set_psi(85)
            self.throttle(t)
            r = g.tick(T0 + t)
            told += r.get("self_throttled") or []
            self.assertNotIn("stop", r)
            t += 2
        self.assertEqual(self.stops(), [])
        self.assertEqual([x["unit"] for x in told], [TRAIN])

    def test_a_stalled_child_at_its_own_cap_is_told_whatever_the_slice_holds(self):
        # The #347 synthetic tree: ceiling 80, use 85 (60 inactive file); CAPTURE healthy at 20 with no own
        # pressure and the most reclaim, TRAIN at its own 12G high with full 85%. Expect TRAIN told, CAPTURE
        # not stopped, even with the host pressure unreadable (which blocks the older own-cap rule).
        self.slice_stat(85 * GIB, 80 * GIB, inactive=60 * GIB, anon=25 * GIB, file=60 * GIB)
        self.job(CAPTURE, cur=20 * GIB, pgscan=1000)
        self.job(TRAIN, cur=12 * GIB, pgscan=1000)
        (self.slice / f"{TRAIN}.service" / "memory.high").write_text(f"{12 * GIB}\n")
        self.child_pressure(CAPTURE, 0)
        self.child_pressure(TRAIN, 85)

        def grow(t):
            self.throttle(t)
            self.scan(CAPTURE, 1000 + int(t) * 9000)

        g, told = self.guard(), []
        t = 0.0
        while t <= 40:
            self.set_psi(85)
            grow(t)
            r = g.tick(T0 + t)
            told += r.get("self_throttled") or []
            self.assertNotIn("stop", r)
            t += 2
        self.assertEqual(self.stops(), [])
        self.assertEqual([(x["unit"], x["own_cap"], x["child_full10"]) for x in told], [(TRAIN, True, 85.0)])

    def stuck_run(self, slice_cur=88, avail=28, critical=False, end=40, before=None):
        """The spell of 2026-12-25: TRAIN stands at 15.7 GiB of its 14 GiB cap in a slice of 88, CAPTURE holds 24."""
        self.slice_stat(int(slice_cur * GIB), 88 * GIB)
        Path(ENV["SHOAL_CGROUP_ROOT"], "memory.pressure").write_text(psi(82))
        self.job(CAPTURE, cur=24 * GIB, pgscan=0)
        self.unit_high(28, name=CAPTURE)
        (self.slice / f"{CAPTURE}.service" / "memory.current").write_text(f"{24 * GIB}\n")
        self.unit_high(14, 18)
        (self.slice / f"{TRAIN}.service" / "memory.current").write_text(f"{int(15.7 * GIB)}\n")
        self.child_pressure(TRAIN, 87)
        self.child_pressure(CAPTURE, 40)
        if critical:
            (self.slice / f"{TRAIN}.service" / "memory.low").write_text("1\n")
        g = self.guard(total=123 * GIB, avail=avail * GIB)
        if before:
            before(g)
        return self.run_for(g, 0, end, full=82, during=lambda t: self.scan(CAPTURE, int(t) * 9000))

    def test_a_job_stuck_at_its_own_cap_in_a_full_slice_is_stopped(self):
        made = self.stuck_run()
        self.assertEqual([(m["unit"], m["picked_by"], m["unit_high_bytes"]) for m in made], [(TRAIN, "own-cap", 14 * GIB)])
        self.assertEqual([t.get("own_cap") for t in self.told], [None])  # one notice, not "NOT stopped" and then the stop
        text = slice_guard.notice_text(self.told[0])
        for part in (f"GUARD-STOP {TRAIN} on ", "stood still at its OWN cap (15.7 GiB of a 14.0 GiB MemoryHigh)", "larger --memory-gib"):
            self.assertIn(part, text)
        self.assertEqual(self.raises(), [])

    def test_it_is_raised_or_told_where_that_helps(self):
        self.assertEqual(self.stuck_run(slice_cur=60), [])  # room in the slice: raised
        self.assertEqual(len(self.raises()), 1)
        self.told.clear()
        self.assertEqual(self.stuck_run(slice_cur=60, avail=1), [])  # the host has none, the slice is not full: told
        self.assertEqual([t.get("own_cap") for t in self.told], [True])

    def test_a_critical_job_stuck_at_its_cap_is_told_and_waits(self):
        self.assertEqual(self.stuck_run(critical=True), [])
        self.assertIn("NOT stopped", slice_guard.notice_text(self.told[0]))

    def test_the_stuck_job_waits_out_the_cooldown_and_a_neighbour_s_end(self):
        def stopped(g):
            g.last_stop = T0 - 250
        self.assertEqual(self.stuck_run(before=stopped, end=48), [])
        made = self.stuck_run(before=stopped, end=60)
        self.assertEqual([m["ts"][-3:-1] for m in made], [slice_guard.time.strftime("%S", slice_guard.time.gmtime(T0 + 50))])

    def test_the_guard_never_stops_a_job_whose_own_pressure_is_near_zero(self):
        # The slice is genuinely at its ceiling share, so no own-cap tell: the stop must take the stalled
        # TRAIN (own full 80, little reclaim), never the healthy CAPTURE (own full 0, most reclaim).
        self.slice_stat(37 * GIB, 40 * GIB)
        Path(ENV["SHOAL_CGROUP_ROOT"], "memory.pressure").write_text(psi(2))
        self.child_pressure(CAPTURE, 0)
        self.child_pressure(TRAIN, 80)
        grow = lambda t: (self.scan(CAPTURE, 1000 + int(t) * 9000), self.scan(TRAIN, 1000 + int(t) * 10))  # noqa: E731
        made = self.run_for(self.guard(), 0, 34, full=90, during=grow)
        self.assertEqual([m["unit"] for m in made], [TRAIN])
        self.assertEqual(self.stops(), [f"--user stop {TRAIN}.service"])
        rec = made[0]  # the stop record carries the slice's own accounting (#347 point 4)
        self.assertEqual((rec["slice_current_bytes"], rec["slice_ceiling_bytes"], rec["slice_inactive_file_bytes"],
                          rec["slice_anon_bytes"], rec["slice_file_bytes"], rec["child_full10"]),
                         (37 * GIB, 40 * GIB, 0, 37 * GIB, 0, 80.0))

    def test_every_child_near_zero_stops_nothing(self):
        self.slice_stat(37 * GIB, 40 * GIB)
        Path(ENV["SHOAL_CGROUP_ROOT"], "memory.pressure").write_text(psi(2))
        self.child_pressure(CAPTURE, 0)
        self.child_pressure(TRAIN, 0.5)
        grow = lambda t: (self.scan(CAPTURE, 1000 + int(t) * 9000), self.scan(TRAIN, 1000 + int(t) * 5000))  # noqa: E731
        self.assertEqual(self.run_for(self.guard(), 0, 60, full=90, during=grow), [])
        self.assertEqual(self.stops(), [])

    def test_units_outside_the_slice_are_never_touched(self):
        g = self.guard()
        self.run_for(g, 0, 1200, full=95)
        stops = self.stops()
        self.assertTrue(stops)
        for c in stops:
            unit = c.split()[-1]
            self.assertTrue((self.slice / unit).is_dir(), c)
            self.assertTrue(unit.startswith("shoal-") and unit.endswith(".service"), c)
            self.assertNotIn("watch", unit)
        self.assertNotIn("user-made.scope", " ".join(self.calls()))
        self.assertNotIn(jobs.JOBS_SLICE, " ".join(stops))

    def test_an_empty_slice_stops_nothing(self):
        for d in self.slice.iterdir():
            if d.is_dir() and d.name.startswith("shoal-"):
                for f in d.iterdir():
                    f.unlink()
                d.rmdir()
        self.run_for(self.guard(), 0, 100, full=95)
        self.assertEqual(self.stops(), [])

    def test_psi_guard_false_disables_it(self):
        self.config("[jobs]\npsi_guard = false\n")
        g = self.guard()
        self.assertEqual(self.run_for(g, 0, 600, full=99), [])
        self.assertEqual(self.stops(), [])
        self.assertEqual(g.tick(T0 + 602), {})

    def test_config_keys(self):
        self.assertEqual(config.jobs_psi_guard(), {"enabled": True, "raise": True, "full": 60.0, "seconds": 30.0,
                                                   "cooldown_s": 300.0,
                                                   "slice_frac": 0.9, "stall_full": 15.0, "stall_min": 10.0,
                                                   "stall_log_min": 10.0,
                                                   "host": True, "host_avail": 0.25, "host_stall": 10.0})
        self.config("[jobs]\npsi_guard_full = 40\npsi_guard_seconds = 10\n"
                    "psi_guard_cooldown_s = 60\npsi_guard_slice_frac = 0.8\npsi_guard_stall_full = 20\n"
                    "psi_guard_stall_min = 5\npsi_guard_stall_log_min = 30\n"
                    "host_guard_avail_frac = 0.4\nhost_guard_stall_pct = 25\n")
        self.assertEqual(config.jobs_psi_guard(), {"enabled": True, "raise": True, "full": 40.0, "seconds": 10.0,
                                                   "cooldown_s": 60.0,
                                                   "slice_frac": 0.8, "stall_full": 20.0, "stall_min": 5.0,
                                                   "stall_log_min": 30.0,
                                                   "host": True, "host_avail": 0.4, "host_stall": 25.0})
        g = self.guard()
        self.run_for(g, 0, 12, full=45)
        self.assertEqual(len(self.stops()), 1)
        self.config('[jobs]\npsi_guard = "off"\npsi_guard_full = -3\n')
        self.assertEqual(config.jobs_psi_guard()["enabled"], False)
        self.assertEqual(config.jobs_psi_guard()["full"], 60.0)
        self.config("[jobs]\npsi_guard_slice_frac = 1.5\n")  # a share above 1 keeps the default
        self.assertEqual(config.jobs_psi_guard()["slice_frac"], 0.9)

    def test_a_failed_stop_leaves_no_record(self):
        meta = self.record(TRAIN, "up", "train")
        g = slice_guard.SliceGuard(notify=self.told.append, stop=lambda unit: (False, "Access denied"))
        made = self.run_for(g, 0, 34, full=80, during=lambda t: self.scan(TRAIN, 1000 + int(t) * 50))
        self.assertEqual([m["stopped"] for m in made], [False])
        self.assertFalse(os.path.exists(jobs.paths(SID, TRAIN)["guard"]))
        self.assertEqual(self.told, [])
        self.assertTrue(meta)

    # ---- record and tell -------------------------------------------------------------------------------------

    def test_the_verdict_names_the_guard(self):
        meta = self.record(TRAIN, "up", "train")
        with mock.patch.object(jobs, "_emit") as emit:
            made = self.run_for(self.guard(), 0, 34, full=82, during=lambda t: self.scan(TRAIN, 1000 + int(t) * 50))
        rec = made[0]
        self.assertEqual((rec["sid"], rec["slug"], rec["name"]), (SID, "up", "train"))
        self.assertEqual(emit.call_args[0][:3], (SID, "up", "job-guard-stop"))
        p = jobs.paths(SID, TRAIN)
        self.assertEqual(json.loads(Path(p["guard"]).read_text())["unit"], TRAIN)
        Path(p["log"]).parent.mkdir(parents=True, exist_ok=True)
        Path(p["log"]).write_text("loading shards\n")
        a = argparse.Namespace(sid=SID, slug="up", poll=0, tail=5, timeout_min=0)
        with mock.patch.object(jobs, "unit_state", return_value={"LoadState": "not-found", "ActiveState": "inactive"}), \
                mock.patch.object(jobs, "_emit"), redirect_stdout(io.StringIO()) as out:
            rc = jobs._wait_local(a, TRAIN, p, meta)
        text = out.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn(f"JOB-VERDICT {TRAIN} result=guard-stop exit=-", text)
        for want in ("memory guard", "at or above 60.0%", "peak 82.0%", "6.0 GiB", "larger slice", "--memory-gib"):
            self.assertIn(want, text)
        self.assertNotIn("UNIT-GONE", text)
        # a later run of the same job is not blamed on the guard
        self.assertEqual(jobs.read_guard(p["guard"], dict(meta, started_utc="2099-01-01T00:00:00Z")), {})

    def test_remote_state_carries_the_guard_record(self):
        rec = {"unit": "u", "ts": "2026-12-12T00:00:00Z", "threshold": 60, "sustained_s": 30, "full10_max": 97,
               "picked_by": "memory", "current_bytes": GIB}
        sections = ["LoadState=not-found\nActiveState=inactive\n", "", "", "", "b1\n", "", "", "", "", "",
                    json.dumps(rec) + "\n"]  # remote_state's eleven sections, the guard record last
        stdout = "---\n".join(sections)
        with mock.patch.object(jobs, "_ssh", return_value=subprocess.CompletedProcess([], 0, stdout, "")):
            st = jobs.remote_state("fakehost", "u")
        self.assertEqual(st["guard"]["full10_max"], 97)
        meta = {"unit": "u", "host": "fakehost", "boot_id": "b1", "log": "/r/u.log", "started_utc": "2026-12-11T00:00:00Z"}
        a = argparse.Namespace(sid=SID, slug="up", poll=0, tail=5, timeout_min=0)
        with mock.patch.object(jobs, "remote_state", return_value=st), mock.patch.object(jobs, "_emit"), \
                mock.patch.object(jobs, "_ssh", return_value=subprocess.CompletedProcess([], 0, "tail\n", "")), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(jobs._wait_remote(a, "u", meta), 1)
        self.assertIn("JOB-VERDICT u result=guard-stop", out.getvalue())
        self.assertIn("held the most memory", out.getvalue())

    def test_a_job_started_here_from_another_host_records_under_shoal_jobs(self):
        made = self.run_for(self.guard(), 0, 34, full=80, during=lambda t: self.scan(TRAIN, 1000 + int(t) * 50))
        self.assertEqual(made[0]["unit"], TRAIN)
        path = Path(ENV["HOME"], "shoal-jobs", f"{TRAIN}.guard")
        self.assertTrue(path.exists())

    def test_the_role_and_the_operator_are_told(self):
        class Role:
            slug = "up"

        class Spec:
            sid, ledger_dir = SID, str(T / "ledger")

            def role(self, slug):
                return Role() if slug == "up" else None
        appended, pages = [], []

        class Led:
            def __init__(self, sid, root=None):
                pass

            def append(self, by, typ, **f):
                appended.append((by, typ, f["to"], f["kind"], f["text"], bool(f.get("wake"))))
        import health
        import ledger
        import roles
        rec = {"unit": TRAIN, "ts": "2026-12-12T00:00:00Z", "host": "<host>", "threshold": 60.0, "sustained_s": 31,
               "full10_max": 97.0, "picked_by": "pgscan", "pgscan_delta": 123456, "peak_bytes": 30 * GIB,
               "sid": SID, "slug": "up", "name": "train"}
        with mock.patch.object(roles, "find_spec", return_value="spec.json"), \
                mock.patch.object(roles.ShoalSpec, "load", return_value=Spec()), mock.patch.object(ledger, "Ledger", Led), \
                mock.patch.object(health, "page_operator", side_effect=lambda spec, text, state: pages.append(text) or "page"):
            told = slice_guard.notify_owner(rec)
        self.assertEqual([(a[0], a[2], a[3]) for a in appended], [("shoal", "up", "health")])
        self.assertTrue(appended[0][4].startswith(f"GUARD-STOP {TRAIN} on <host>: "))
        self.assertTrue(appended[0][5], "the stop wakes the role: no exit code, so no JOB-FAILED does")
        self.assertIn("123456 pages scanned", appended[0][4])
        self.assertIn("30.0 GiB", appended[0][4])
        self.assertEqual(pages, [appended[0][4]])
        self.assertIn("user (page)", told)
        with mock.patch.object(roles, "find_spec", return_value="spec.json"), \
                mock.patch.object(roles.ShoalSpec, "load", return_value=Spec()), mock.patch.object(ledger, "Ledger", Led), \
                mock.patch.object(health, "page_operator", return_value="page seat ops"):
            self.assertEqual(slice_guard.notify_owner(rec), "told up, page seat ops")
        # a raise is done and reported to its role: no page
        appended.clear()
        pages.clear()
        with mock.patch.object(roles, "find_spec", return_value="spec.json"), \
                mock.patch.object(roles.ShoalSpec, "load", return_value=Spec()), mock.patch.object(ledger, "Ledger", Led), \
                mock.patch.object(health, "page_operator", side_effect=lambda spec, text, state: pages.append(text) or "page"):
            told = slice_guard.notify_owner(dict(rec, own_cap=True, raised={
                "from_bytes": 14 * GIB, "high_bytes": 21 * GIB, "max_bytes": None}))
        self.assertEqual(([a[2] for a in appended], pages, told), (["up"], [], "told up"))
        self.assertFalse(appended[0][5], "the job runs on: mail, no wake")
        appended.clear()
        # the operator offline: the page is deferred, so it goes to the ledger as a msg to user
        appended.clear()
        with mock.patch.object(roles, "find_spec", return_value="spec.json"), \
                mock.patch.object(roles.ShoalSpec, "load", return_value=Spec()), mock.patch.object(ledger, "Ledger", Led), \
                mock.patch.object(health, "page_operator",
                                  side_effect=lambda spec, text, state: state.setdefault("deferred_pages", [1]) and "d"):
            slice_guard.notify_owner(rec)
        self.assertEqual([(a[2], a[5]) for a in appended], [("up", True), ("user", False)])
        self.assertEqual(slice_guard.notify_owner(dict(rec, sid="")), "nobody told (no shoal owns the unit here)")


GPU_A, GPU_B = "GPU-0000aaaa-synthetic", "GPU-0000bbbb-synthetic"
STALL_PID = 4242


class Stall(GuardCase):
    """A job stalled at its own cap under host pressure is stopped when ALL hold (2026-12-14): the host's full avg300
    above 15% for 10 minutes, the job's GPUs idle in every sample over that window, and its log silent for 10
    minutes; it is not when any one fails. The slice's own avg10 stays low throughout, so the older rule never acts."""

    def setUp(self):
        super().setUp()
        self.meta = self.record(TRAIN, "up", "train")
        self.log = Path(self.meta["log"])
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text("offloading 40 layers to CPU\n")
        os.utime(self.log, (T0 - 3600, T0 - 3600))  # silent since an hour before the clock starts
        tdir = self.slice / f"{TRAIN}.service"
        self.job(TRAIN, cur=6 * GIB - 1)
        (tdir / "memory.high").write_text(f"{6 * GIB}\n")
        (tdir / "cgroup.procs").write_text(f"{STALL_PID}\n")
        self.set_psi(5)  # the slice's avg10: far below psi_guard_full
        self.host(22)
        self.util = {GPU_A: 0.0, GPU_B: 0.0}
        self.busy_at = None   # (start, end) seconds when GPU_A reads busy
        self.clock = 0.0
        self.proc = T / "proc"
        self.lease = True

    def host(self, full300):
        Path(ENV["SHOAL_CGROUP_ROOT"], "memory.pressure").write_text(
            f"some avg10=30.00 avg60=30.00 avg300={full300:.2f} total=1\n"
            f"full avg10=20.00 avg60=20.00 avg300={full300:.2f} total=1\n")

    def samples(self, since):
        """`resources watch` samples every 15 s from an hour before the clock to now: GPU_A leased by the job."""
        out, ts = [], -3600.0
        while ts <= self.clock:
            if ts >= since - T0:
                busy = self.busy_at and self.busy_at[0] <= ts <= self.busy_at[1]
                out.append({"type": "resource_sample", "ts": T0 + ts,
                            "gpus": [{"uuid": GPU_A, "utilization_pct": 61.0 if busy else self.util[GPU_A]},
                                     {"uuid": GPU_B, "utilization_pct": self.util[GPU_B]}],
                            "leases": [{"key": f"gpu@{GPU_A}", "gpu_reserved": True, "devices": [GPU_A],
                                        "pid": STALL_PID}] if self.lease else []})
            ts += 15
        return out

    def guard(self):
        return slice_guard.SliceGuard(notify=self.told.append, samples=self.samples, proc=str(self.proc))

    def throttle(self, t):
        self.clock = t
        (self.slice / f"{TRAIN}.service" / "memory.events").write_text(f"low 0\nhigh {100 + int(t) * 3}\nmax 0\n")

    def run_stall(self, end=660, during=None):
        def tick(t):
            self.throttle(t)
            if during:
                during(t)
        with mock.patch.object(jobs, "_emit"):
            return self.run_for(self.guard(), 0, end, during=tick)

    def test_all_three_stop_the_job(self):
        made = self.run_stall()
        self.assertEqual(len(made), 1, made)
        rec = made[0]
        self.assertEqual((rec["unit"], rec["picked_by"], rec["stall"], rec["stopped"]), (TRAIN, "stall", True, True))
        self.assertEqual((rec["gpus"], rec["gpu_util_max"], rec["threshold"], rec["window_s"]),
                         ([GPU_A], 0.0, 15.0, 600))
        self.assertGreaterEqual(rec["sustained_s"], 600)
        self.assertGreaterEqual(rec["log_silent_s"], 600)
        self.assertEqual((rec["unit_high_bytes"], rec["sid"], rec["slug"]), (6 * GIB, SID, "up"))
        self.assertEqual(self.stops(), [f"--user stop {TRAIN}.service"])
        self.assertEqual(self.told, [rec])
        # the record the job's `wait` reads, and the notice to its role and the operator, say it was the guard and why
        p = jobs.paths(SID, TRAIN)
        self.assertTrue(json.loads(Path(p["guard"]).read_text())["stall"])
        text = slice_guard.notice_text(rec)
        self.assertTrue(text.startswith(f"GUARD-STOP {TRAIN} on "), text)
        for want in ("memory guard", "STALLED", "own memory cap", "6.0 GiB MemoryHigh", GPU_A, "read idle",
                     "above 15.0%", "10 min", "resume-safe checkpoint", "jobs slice's MemoryHigh, not the host's RAM"):
            self.assertIn(want, text)

    def test_not_before_ten_minutes(self):
        self.assertEqual(self.run_stall(end=580), [])
        self.assertEqual(self.stops(), [])

    def test_a_busy_gpu_spares_it(self):
        self.busy_at = (300, 330)
        self.assertEqual(self.run_stall(), [])
        self.assertEqual(self.stops(), [])

    def test_an_active_log_spares_it(self):
        def write(t):
            if int(t) % 120 == 0:
                os.utime(self.log, (T0 + t, T0 + t))
        self.assertEqual(self.run_stall(during=write), [])
        self.assertEqual(self.stops(), [])

    def test_the_log_window_is_its_own_key(self):
        self.config("[jobs]\npsi_guard_stall_log_min = 120\n")  # silent 70 min is not silent enough then
        self.assertEqual(self.run_stall(), [])
        self.config("[jobs]\npsi_guard_stall_log_min = 60\n")
        self.assertEqual(len(self.run_stall()), 1)

    def test_host_pressure_under_the_threshold_spares_it(self):
        self.host(14.9)
        self.assertEqual(self.run_stall(), [])
        self.assertEqual(self.stops(), [])

    def test_host_pressure_for_less_than_the_window_spares_it(self):
        def dip(t):
            self.host(10 if 300 <= t < 302 else 22)  # one dip at 300 s: the window starts again
        self.assertEqual(self.run_stall(during=dip), [])
        self.assertEqual(self.stops(), [])
        self.assertEqual(len(self.run_for(self.guard(), 0, 0)), 0)

    def test_a_job_below_its_cap_is_spared(self):
        self.job(TRAIN, cur=3 * GIB)
        self.assertEqual(self.run_stall(), [])

    def test_no_gpu_to_tie_to_the_job_spares_it(self):
        self.lease = False  # no lease, no selector, no recorded GPU count: a CPU job
        self.assertEqual(self.run_stall(), [])
        self.assertEqual(self.stops(), [])

    def test_selectors_and_the_recorded_gpu_count_tie_gpus(self):
        self.lease = False
        d = self.proc / str(STALL_PID)
        d.mkdir(parents=True)
        (d / "environ").write_bytes(f"PATH=/bin\0CUDA_VISIBLE_DEVICES={GPU_B}\0".encode())
        sample = self.samples(T0 - 60)[-1]
        cdir = str(self.slice / f"{TRAIN}.service")
        self.assertEqual(slice_guard.unit_gpus(cdir, {}, sample, str(self.proc)), [GPU_B])
        (d / "environ").write_bytes(b"CUDA_VISIBLE_DEVICES=1\0")       # an index: every GPU must be idle
        self.assertEqual(slice_guard.unit_gpus(cdir, {}, sample, str(self.proc)), [GPU_A, GPU_B])
        (d / "environ").write_bytes(b"CUDA_VISIBLE_DEVICES=\0ROCR_VISIBLE_DEVICES=\0")  # CPU-only work
        self.assertEqual(slice_guard.unit_gpus(cdir, {}, sample, str(self.proc)), [])
        self.assertEqual(slice_guard.unit_gpus(cdir, {"gpus": 1}, sample, str(self.proc)), [GPU_A, GPU_B])
        # GPU_B busy: a job whose GPUs could be either is not stopped
        self.util[GPU_B] = 40.0
        self.meta["gpus"] = 1
        Path(jobs.paths(SID, TRAIN)["meta"]).write_text(json.dumps(self.meta))
        self.assertEqual(self.run_stall(), [])

    def test_missing_samples_spare_it(self):
        self.samples = lambda since: []  # noqa: E731 - no sampler: nothing is shown idle
        self.assertEqual(self.run_stall(), [])


class Sampler(unittest.TestCase):
    """The fast path carries the slice's pressure and logs a stop at once."""

    def test_fast_record_and_journal(self):
        import resource_usage as r

        class G:
            def tick(self, now):
                return {"psi": {"some10": 80.0, "full10": 70.0, "above_s": 31.0},
                        "stop": {"unit": TRAIN, "stopped": True}}
        with tempfile.TemporaryDirectory() as d:
            f = r.FastSampler("host-a", d, proc=os.path.join(d, "none"), cgroup_root=os.path.join(d, "none"),
                              guard=G())
            with redirect_stdout(io.StringIO()) as out:
                rec = f.tick(1_800_000_000.0)
            self.assertEqual(rec["jobs_slice"]["full10"], 70.0)
            self.assertIn("jobs_slice_guard_stop", out.getvalue())
            s = f.summary(15)["resources_summary"]
            self.assertEqual((s["jobs_full10_max"], s["guard_stops"]), (70.0, 1))


if __name__ == "__main__":
    try:
        unittest.main(verbosity=1)
    finally:
        TMP.cleanup()
