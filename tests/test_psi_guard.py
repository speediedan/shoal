"""The jobs-slice memory guard (shoal/slice_guard.py) that `resources watch` runs: on a fake cgroup tree
(SHOAL_CGROUP_ROOT) with a stub systemctl, it stops the job unit with the most reclaim in `shoal-jobs.slice` once the
slice's full memory pressure has held at or above the threshold for the whole window, at most once per cooldown, never
anything outside the slice, and not at all with `[jobs] psi_guard = false`; the job's `wait` then names the guard in
its verdict, and the role and the operator are told. Nothing real is stopped: systemctl is a stub that only logs."""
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


class Guard(unittest.TestCase):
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

    def guard(self):
        return slice_guard.SliceGuard(notify=self.told.append)

    def calls(self):
        p = Path(ENV["STUB_LOG"])
        return [ln for ln in p.read_text().splitlines()] if p.exists() else []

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
        self.assertEqual(config.jobs_psi_guard(), {"enabled": True, "full": 60.0, "seconds": 30.0, "cooldown_s": 300.0,
                                                   "slice_frac": 0.9})
        self.config("[jobs]\npsi_guard_full = 40\npsi_guard_seconds = 10\n"
                    "psi_guard_cooldown_s = 60\npsi_guard_slice_frac = 0.8\n")
        self.assertEqual(config.jobs_psi_guard(), {"enabled": True, "full": 40.0, "seconds": 10.0, "cooldown_s": 60.0,
                                                   "slice_frac": 0.8})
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

    def record(self, unit, slug, name):
        p = jobs.paths(SID, unit)
        os.makedirs(p["sdir"], exist_ok=True)
        meta = {"unit": unit, "shoal": SID, "slug": slug, "name": name, "cmd": ["python", "capture.py"],
                "started_utc": "2026-01-01T00:00:00Z", "log": p["log"], "rc_file": p["rc"], "memory_max": "16G",
                "slice": {"name": jobs.JOBS_SLICE, "high": "32G", "max": "38G"}}
        Path(p["meta"]).write_text(json.dumps(meta))
        return meta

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
                appended.append((by, typ, f["to"], f["kind"], f["text"]))
        import health
        import ledger
        import roles
        rec = {"unit": TRAIN, "ts": "2026-12-12T00:00:00Z", "host": "<host>", "threshold": 60.0, "sustained_s": 31,
               "full10_max": 97.0, "picked_by": "pgscan", "pgscan_delta": 123456, "peak_bytes": 30 * GIB,
               "sid": SID, "slug": "up", "name": "train"}
        with mock.patch.object(roles, "find_spec", return_value="spec.json"), \
                mock.patch.object(roles.ShoalSpec, "load", return_value=Spec()), mock.patch.object(ledger, "Ledger", Led), \
                mock.patch.object(health, "page_user", side_effect=lambda spec, text, state: pages.append(text) or "page"):
            told = slice_guard.notify_owner(rec)
        self.assertEqual([(a[0], a[2], a[3]) for a in appended], [("shoal", "up", "health")])
        self.assertTrue(appended[0][4].startswith(f"GUARD-STOP {TRAIN} on <host>: "))
        self.assertIn("123456 pages scanned", appended[0][4])
        self.assertIn("30.0 GiB", appended[0][4])
        self.assertEqual(pages, [appended[0][4]])
        self.assertIn("user (page)", told)
        # the operator offline: the page is deferred, so it goes to the ledger as a msg to user
        appended.clear()
        with mock.patch.object(roles, "find_spec", return_value="spec.json"), \
                mock.patch.object(roles.ShoalSpec, "load", return_value=Spec()), mock.patch.object(ledger, "Ledger", Led), \
                mock.patch.object(health, "page_user",
                                  side_effect=lambda spec, text, state: state.setdefault("deferred_pages", [1]) and "d"):
            slice_guard.notify_owner(rec)
        self.assertEqual([a[2] for a in appended], ["up", "user"])
        self.assertEqual(slice_guard.notify_owner(dict(rec, sid="")), "nobody told (no shoal owns the unit here)")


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
