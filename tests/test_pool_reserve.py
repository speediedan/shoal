"""Research reservations taken all or nothing (shoal/pool_reserve.py), and a job's memory pressure (shoal/jobs.py,
shoal/health.py). A fake lease helper with real flock semantics stands in for the host's (one lock file per device,
a background holder per hold, `--timeout 0` tries once); devices, lease files and cgroup files live under a temp
root. No GPU, systemd, network or ssh."""

import selftest_env  # noqa: F401
import argparse
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SHOAL = Path(__file__).resolve().parents[1] / "shoal"
sys.path.insert(0, str(SHOAL))
import config  # noqa: E402

# A lease helper with the contract shoal uses: --status --json, --hold --pidfile P (a background holder that keeps a
# flock on each key it holds; it exits 75 when the key is not free within --timeout), --release --pidfile P. A named
# device is the only candidate when GPU_LEASE_DEVICES names one; else any device in FAKE_DEVICES, smallest first.
HELPER = r'''#!/usr/bin/env python3
import fcntl, json, os, signal, sys, time
D = os.environ["FAKE_LEASE_DIR"]
DEVS = [d for d in os.environ.get("FAKE_DEVICES", "").split(",") if d]
args = sys.argv[1:]
def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default
def lockpath(key):
    return os.path.join(D, key + ".lock")
def held(key):
    with open(lockpath(key), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True
def holder(key):
    try:
        return open(os.path.join(D, key + ".holder")).read().strip()
    except OSError:
        return None
if "--status" in args:
    keys = ["gpu@" + d for d in DEVS] + ["cpu-heavy"]
    rows = [{"key": "gpu", "held": any(held(k) for k in keys[:-1]), "mode": "shared"}]
    rows += [dict({"key": k, "held": held(k)}, **({"holder": holder(k)} if held(k) else {})) for k in keys]
    print(json.dumps({"leases": rows, "queue": []}))
    sys.exit(0)
if "--release" in args:
    pf = opt("--pidfile")
    try:
        os.killpg(int(open(pf).read().strip()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    for x in (pf, pf + ".device"):
        try:
            os.remove(x)
        except OSError:
            pass
    sys.exit(0)
if "--hold" in args:
    pf = opt("--pidfile")
    timeout = float(opt("--timeout", "3600"))
    with open(os.path.join(D, "calls"), "a") as fh:
        fh.write(" ".join(args) + " DEVICES=" + os.environ.get("GPU_LEASE_DEVICES", "") + "\n")
    if opt("--lease") == "cpu-heavy":
        cands = ["cpu-heavy"]
    else:
        named = [x.split(":")[0] for x in os.environ.get("GPU_LEASE_DEVICES", "").split(",") if x]
        cands = ["gpu@" + d for d in (named or DEVS)]
    r, w = os.pipe()
    if os.fork() == 0:
        os.close(r)
        os.setsid()
        nul = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(nul, fd)
        end = time.time() + timeout
        while True:
            for k in cands:
                fh = open(lockpath(k), "a")
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    fh.close()
                    continue
                open(os.path.join(D, k + ".holder"), "w").write(os.environ.get("GPU_LEASE_PROJECT", "?"))
                open(pf + ".device", "w").write(k[4:] if k.startswith("gpu@") else "all")
                open(pf, "w").write(str(os.getpid()))
                os.write(w, b"ok")
                os.close(w)
                while True:
                    signal.pause()
            if time.time() >= end:
                os.write(w, b"busy")
                os._exit(75)
            time.sleep(0.05)
    os.close(w)
    got = os.read(r, 8)
    if got == b"ok":
        sys.exit(0)
    print("gpu_lease: timed out waiting", file=sys.stderr)
    sys.exit(75)
sys.exit(2)
'''

DEVS = {"GPU-small": 8192, "GPU-big": 24576}


class Host:
    """A temp pool host: config, data root, resource sample, fake helper and lease directory."""

    def __init__(self, devs=DEVS):
        self.d = Path(tempfile.mkdtemp(prefix="shoal-resv-"))
        self.data = self.d / "data"
        self.leases = self.d / "leases"
        self.leases.mkdir()
        self.helper = self.d / "lease"
        self.helper.write_text(HELPER)
        self.helper.chmod(0o755)
        self.cfg = self.d / "host.toml"
        self.cfg.write_text(f'data_root = "{self.data}"\nlease_cmd = "{self.helper}"\n')
        sdir = self.data / "_resources" / "testhost"
        sdir.mkdir(parents=True)
        now = time.time()
        (sdir / time.strftime("events-%Y%m%d.jsonl", time.gmtime(now))).write_text(json.dumps(
            {"type": "resource_sample", "ts": now, "memory": {"available_bytes": 1 << 34},
             "gpus": [{"uuid": u, "vendor": "nvidia", "vram_total_mib": m, "arch": "sm_89"}
                      for u, m in devs.items()]}) + "\n")
        self.env = {"SHOAL_CONFIG": str(self.cfg), "SHOAL_DATA_ROOT": str(self.data), "SHOAL_SERVER": "testhost",
                    "SHOAL_HOLD_SCOPE": "0", "SHOAL_POOL_POLL_S": "0.1", "FAKE_LEASE_DIR": str(self.leases),
                    "FAKE_DEVICES": ",".join(devs)}
        for k in ("SHOAL_AZURE_ORG", "SHOAL_LEASE_CMD", "GPU_LEASE_CMD"):
            os.environ.pop(k, None)
        self.patch = patch.dict(os.environ, self.env)
        self.patch.start()
        config._CACHE.clear()
        import pool_reserve
        self.pr = importlib.reload(pool_reserve)
        self.procs = []

    def close(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
        for pf in list(self.d.rglob("*.pid")):
            with contextlib.suppress(OSError, ValueError):
                os.killpg(int(pf.read_text().strip()), signal.SIGKILL)
        self.patch.stop()
        config._CACHE.clear()
        shutil.rmtree(self.d, ignore_errors=True)

    def outside_hold(self, dev, name):
        """A hold someone else (a CI job) takes straight from the helper."""
        pf = str(self.d / f"outside-{name}.pid")
        r = subprocess.run([str(self.helper), "--gpus", "1", "--timeout", "0", "--hold", "--pidfile", pf],
                           env=dict(os.environ, GPU_LEASE_DEVICES=f"{dev}:0", GPU_LEASE_PROJECT=f"ci-{name}"))
        assert r.returncode == 0, r
        return pf

    def drop(self, pf):
        subprocess.run([str(self.helper), "--release", "--pidfile", pf], env=os.environ)

    def reserve_cli(self, resources, until="job:study", timeout_min="1", owner="resvtest/r"):
        p = subprocess.Popen([sys.executable, str(SHOAL / "cli.py"), "pool", "reserve", "--resources", resources,
                              "--for", owner, "--until", until, "--timeout-min", timeout_min, "--json", "--no-event"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ)
        self.procs.append(p)
        return p

    def held_by(self):
        """{device: holder project} as the helper sees it."""
        out = json.loads(subprocess.run([str(self.helper), "--status", "--json"], capture_output=True, text=True,
                                        env=os.environ).stdout)
        return {r["key"][4:]: r.get("holder") for r in out["leases"] if r["key"].startswith("gpu@") and r["held"]}

    def records(self):
        return self.pr.load()


def wait_for(pred, timeout=30.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("condition not reached")


class AllOrNothing(unittest.TestCase):
    def setUp(self):
        self.h = Host()
        self.addCleanup(self.h.close)

    def test_two_two_device_requests_do_not_deadlock(self):
        # defect 1: both devices busy with outside holders, two gpus:2 requests queued, devices freed one at a time.
        # The old code took one device per request as each freed and both then waited forever.
        h = self.h
        small, big = h.outside_hold("GPU-small", "a"), h.outside_hold("GPU-big", "b")
        p1 = h.reserve_cli("gpus:2")
        p2 = h.reserve_cli("gpus:2")
        wait_for(lambda: len(h.records()) == 2 and all(r.get("state") == "waiting" for r in h.records().values()))
        h.drop(small)  # one device frees: neither request may take it alone
        time.sleep(1.0)
        self.assertEqual(h.held_by(), {"GPU-big": "ci-b"})
        self.assertTrue(all(r["state"] == "waiting" and not r["holds"] for r in h.records().values()))
        h.drop(big)  # both free: exactly one request takes both
        first = wait_for(lambda: [r for r in h.records().values() if r.get("state") == "held"])
        self.assertEqual(len(first), 1)
        winner = first[0]
        self.assertEqual(sorted(d["uuid"] for d in winner["devices"]), ["GPU-big", "GPU-small"])
        time.sleep(0.5)
        loser = [r for r in h.records().values() if r["id"] != winner["id"]][0]
        self.assertEqual((loser["state"], loser["holds"], loser["devices"]), ("waiting", [], []))
        self.assertIn("by reservation " + winner["id"], loser["waiting"])
        self.assertEqual(set(h.held_by().values()), {"research:resvtest/r"})
        self.assertEqual(len(list((h.data / "_pool" / "holds").glob(f"{loser['id']}-*.pid"))), 0)  # it holds nothing
        # the first ends: the second takes both
        self.assertEqual(self.h.pr.release(winner["id"])["released"], "released")
        second = wait_for(lambda: (h.records().get(loser["id"]) or {}).get("state") == "held" and h.records()[loser["id"]])
        self.assertEqual(sorted(d["uuid"] for d in second["devices"]), ["GPU-big", "GPU-small"])
        for p in (p1, p2):
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, out + err)
            self.assertIn("RESERVE-WAITING", err)  # each said it waits, holding nothing, and how to cancel it
        self.h.pr.release(loser["id"])

    def test_waiting_request_holds_nothing_and_release_cancels_it(self):
        # defect 3 of the report: `pool release` of a request never granted cancels it and its waiting `pool reserve`
        h = self.h
        busy = h.outside_hold("GPU-big", "a")
        p = h.reserve_cli("gpu@GPU-big,gpu@GPU-small")
        rec = wait_for(lambda: [r for r in h.records().values() if r.get("waiting", "starting") != "starting"])[0]
        self.assertIn("gpu@GPU-big is held by ci-a", rec["waiting"])
        self.assertEqual(h.held_by(), {"GPU-big": "ci-a"})  # the free GPU-small was not taken while it waits
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = h.pr.cmd_release(argparse.Namespace(id=rec["id"], host="", json=False, no_event=True))
        self.assertEqual(rc, 0)
        self.assertIn(f"CANCELLED {rec['id']}", out.getvalue())
        so, se = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 3, so + se)
        self.assertTrue(json.loads(so)["cancelled"])
        self.assertIn(f"RESERVE-WAITING {rec['id']}", se)
        self.assertIn(f"pool release {rec['id']} --host testhost", se)
        self.assertEqual(h.records(), {})
        self.assertEqual(h.held_by(), {"GPU-big": "ci-a"})
        h.drop(busy)

    def test_a_record_an_older_expire_dropped_is_written_back(self):
        # at upgrade time a `resources watch` still running the old code drops a record with no holds as "holder
        # gone": the waiting request writes it back and keeps waiting (only `pool release` cancels it)
        h = self.h
        busy = h.outside_hold("GPU-big", "a")
        p = h.reserve_cli("gpu@GPU-big")
        rid = wait_for(lambda: list(h.records()))[0]
        h.pr._drop(rid)
        wait_for(lambda: rid in h.records())
        self.assertIsNone(p.poll())
        h.drop(busy)
        so, se = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, so + se)
        self.assertEqual(json.loads(so)["id"], rid)
        h.pr.release(rid)

    def test_an_older_request_with_no_record_is_cancelled_too(self):
        # a request an older copy of this code was taking at upgrade time: a `.pending` marker and pidfiles, no record
        h = self.h
        hdir = h.data / "_pool" / "holds"
        hdir.mkdir(parents=True, exist_ok=True)
        waiter = subprocess.Popen(["sleep", "60"])
        h.procs.append(waiter)
        (hdir / "r0101-old1.pending").write_text(str(waiter.pid))
        took = str(hdir / "r0101-old1-0.pid")
        subprocess.run([str(h.helper), "--gpus", "1", "--timeout", "0", "--hold", "--pidfile", took],
                       env=dict(os.environ, GPU_LEASE_DEVICES="GPU-small:0", GPU_LEASE_PROJECT="research:resvtest/r"))
        self.assertEqual(h.held_by(), {"GPU-small": "research:resvtest/r"})
        rec = h.pr.release("r0101-old1")
        self.assertTrue(rec["released"].startswith("cancelled"))
        waiter.wait(timeout=10)
        wait_for(lambda: h.held_by() == {})
        self.assertEqual(list(hdir.glob("r0101-old1*")), [])
        self.assertIsNone(h.pr.release("r0101-nothing"))

    def test_a_held_device_is_never_granted_twice(self):
        # defect 2: a second request for a device a live reservation holds waits (here: times out), same role or not
        h = self.h
        a = h.pr.reserve("gpu@GPU-small", "resvtest/r", "job:one")
        with self.assertRaises(ValueError) as cm:
            h.pr.reserve("gpu@GPU-small", "resvtest/r", "job:two", timeout_min=0.01)
        self.assertIn(f"gpu@GPU-small is held by reservation {a['id']}", str(cm.exception))
        self.assertEqual(list(h.records()), [a["id"]])
        b = h.pr.reserve("gpus:1", "resvtest/r", "job:two")  # gpus:N picks around it
        self.assertEqual([d["uuid"] for d in b["devices"]], ["GPU-big"])
        # its holder dies (a launcher unit that ended took it along) while its job still runs: the reservation is kept
        # and its hold taken again; the device stays out of every other request
        os.killpg(int(Path(a["holds"][0]["pidfile"]).read_text()), signal.SIGKILL)
        wait_for(lambda: "GPU-small" not in h.held_by())
        import jobs
        active = {"ActiveState": "active"}
        with patch.object(jobs, "unit_state", side_effect=lambda u: active if u.endswith("-one") else {}):
            self.assertEqual(h.pr.expire(emit=False), [])
            kept = h.records()[a["id"]]
            self.assertEqual(kept["kept"]["why"], "lost (holder gone)")
            self.assertEqual(kept["kept"]["rehold"], "held again")
            self.assertEqual(h.held_by().get("GPU-small"), "research:resvtest/r")
            self.assertTrue(h.pr.alive(kept))
            with self.assertRaises(ValueError):
                h.pr.reserve("gpu@GPU-small", "resvtest/other", "job:three", timeout_min=0.01)
        # held again, it stands as any other until its job ends; then it goes
        self.assertEqual(h.pr.expire(emit=False), [])
        self.assertNotIn("kept", h.records()[a["id"]])
        rc = Path(jobs.paths("resvtest", jobs.unit_name("resvtest", "r", "one"))["rc"])
        rc.parent.mkdir(parents=True, exist_ok=True)
        rc.write_text("0\n")
        self.addCleanup(shutil.rmtree, rc.parent.parent, True)
        gone = h.pr.expire(emit=False)
        self.assertEqual([g["id"] for g in gone], [a["id"]])
        self.assertNotIn("GPU-small", h.held_by())

    def test_pick_is_keyed_by_device_across_records_queue_and_helper(self):
        pr = self.h.pr
        gpus = {"GPU-small": {"vram_total_mib": 8192}, "GPU-big": {"vram_total_mib": 24576}}
        free = {"ok": True, "leases": [{"key": "gpu", "held": False}], "queue": []}
        two = pr.parse_resources("gpus:2")
        self.assertEqual([p["uuid"] for p in pr.pick(two, gpus, free, {})[0]], ["GPU-small", "GPU-big"])
        one = pr.parse_resources("gpus:1")
        self.assertEqual(pr.pick(one, gpus, free, {})[0], [{"kind": "device", "uuid": "GPU-small"}])  # best fit
        # a live reservation lists a device the helper reports free (its hold was lost under a running job)
        rec = {"id": "r1", "for": "resvtest/a", "state": "held", "devices": [{"uuid": "GPU-small"}], "holds": [],
               "holder_lost": "not held again"}
        picks, why = pr.pick(pr.parse_resources("gpu@GPU-small"), gpus, free, {"r1": rec})
        self.assertIsNone(picks)
        self.assertIn("held by reservation r1", why)
        self.assertEqual(pr.pick(one, gpus, free, {"r1": rec})[0], [{"kind": "device", "uuid": "GPU-big"}])
        self.assertIsNone(pr.pick(two, gpus, free, {"r1": rec})[0])
        # a waiting request lists nothing: it blocks no one
        waiting = {"id": "r2", "state": "waiting", "pid": os.getpid(), "devices": [], "holds": []}
        self.assertIsNotNone(pr.pick(two, gpus, free, {"r2": waiting})[0])
        # a ticket already queued at the helper goes first; a whole-server holder blocks every GPU, not cpu-heavy
        q = dict(free, queue=[{"key": "gpu", "waiter": "ci-x", "ticket": "7", "want": ["GPU-big"]}])
        self.assertIn("queued ci-x", pr.pick(two, gpus, q, {})[1])
        whole = {"ok": True, "leases": [{"key": "gpu", "held": True, "mode": "exclusive", "holder": "ci-y"}],
                 "queue": []}
        self.assertIn("whole-server gpu lease is held by ci-y", pr.pick(one, gpus, whole, {})[1])
        self.assertEqual(pr.pick(pr.parse_resources("cpu-heavy"), gpus, whole, {})[0], [{"kind": "cpu"}])
        with self.assertRaises(ValueError):
            pr.parse_resources("gpu@GPU-big,gpu@GPU-big")
        # fair order: an earlier waiting request that overlaps goes first; a disjoint one does not hold this one back
        me = os.getpid()
        early = {"id": "r0", "for": "resvtest/a", "state": "waiting", "pid": me, "queued_ts": 1.0, "want": "gpus:2"}
        late = {"id": "r9", "state": "waiting", "pid": me, "queued_ts": 2.0, "want": "gpu@GPU-small"}
        self.assertIn("behind the request r0 ahead of it", pr.ahead_of(late, {"r0": early, "r9": late}))
        self.assertEqual(pr.ahead_of(early, {"r0": early, "r9": late}), "")
        cpu = dict(late, want="cpu-heavy")
        self.assertEqual(pr.ahead_of(cpu, {"r0": early, "r9": cpu}), "")
        self.assertEqual(pr.ahead_of(late, {"r0": dict(early, pid=0), "r9": late}), "")  # its process is gone

    def test_a_refused_hold_fails_at_once_and_a_busy_one_times_out(self):
        h = self.h
        bad = h.d / "bad"
        bad.write_text("#!/bin/sh\ncase \"$*\" in *--status*) echo '{\"leases\":[{\"key\":\"gpu\",\"held\":false}],"
                       "\"queue\":[]}';; *--hold*) echo 'cannot create lease dir' >&2; exit 1;; esac\n")
        bad.chmod(0o755)
        h.cfg.write_text(f'data_root = "{h.data}"\nlease_cmd = "{bad}"\n')
        config._CACHE.clear()
        t0 = time.time()
        with self.assertRaises(ValueError) as cm:
            h.pr.reserve("gpus:1", "resvtest/r", "job:x", timeout_min=5)
        self.assertLess(time.time() - t0, 30)
        self.assertIn("refused the hold", str(cm.exception))
        self.assertEqual(h.records(), {})

    def test_job_until_ignores_an_exit_file_from_an_earlier_run(self):
        h = self.h
        import jobs
        unit = jobs.unit_name("resvtest", "r", "again")
        rc = Path(jobs.paths("resvtest", unit)["rc"])
        rc.parent.mkdir(parents=True, exist_ok=True)
        rc.write_text("0\n")
        os.utime(rc, (time.time() - 600, time.time() - 600))
        rec = h.pr.reserve("gpu@GPU-big", "resvtest/r", "job:again")
        with patch.object(jobs, "unit_state", return_value={}):
            self.assertEqual(h.pr.expire(emit=False), [])  # the old exit file is not this run ending
            rc.write_text("0\n")  # the job ran and exited
            self.assertEqual([g["id"] for g in h.pr.expire(emit=False)], [rec["id"]])
        shutil.rmtree(rc.parent.parent, ignore_errors=True)

    def job_files(self, name):
        """The job's unit-state switch and its status files in both places it may write them here (the state dir,
        and `~/shoal-jobs` under a scratch HOME), as `job run` leaves them."""
        import jobs
        home = self.h.d / "home"
        home.mkdir(exist_ok=True)
        hp = patch.dict(os.environ, {"HOME": str(home)})
        hp.start()
        self.addCleanup(hp.stop)
        unit = jobs.unit_name("resvtest", "r", name)
        st = Path(jobs.paths("resvtest", unit)["rc"]).parent
        self.addCleanup(shutil.rmtree, st.parent, True)
        state = {"ActiveState": "inactive"}
        us = patch.object(jobs, "unit_state", side_effect=lambda u: dict(state) if u == unit else {})
        us.start()
        self.addCleanup(us.stop)
        return state, jobs.paths("resvtest", unit), jobs.remote_paths(unit, str(home))

    @staticmethod
    def write(p, text, age=0.0):
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        Path(p).write_text(text)
        if age:
            os.utime(p, (time.time() - age, time.time() - age))

    def test_job_stop_ends_a_job_bound_reservation(self):
        # measured 2026-12-02: `job stop` kills the wrapper before it writes an exit code; only the unit's
        # ExecStopPost result line (`success killed TERM`) is left, and the reservation stayed held
        for where, dev in (("state", "GPU-big"), ("home", "GPU-small")):
            with self.subTest(where=where):
                name = f"stopped-{where}"
                state, p, hp = self.job_files(name)
                files = p if where == "state" else hp
                self.write(files["result"], "exit-code exited 1\n", age=600)  # an earlier run's result
                rec = self.h.pr.reserve(f"gpu@{dev}", "resvtest/r", f"job:{name}", timeout_min=0.1)
                self.assertEqual(self.h.pr.expire(emit=False), [])  # not started: the old result is not its end
                os.remove(files["result"])  # `job run` clears the status files as it starts the unit
                state["ActiveState"] = "active"
                self.assertEqual(self.h.pr.expire(emit=False), [])  # running: never released
                state["ActiveState"] = "deactivating"  # ExecStopPost writes the result while the unit stops
                self.write(files["result"], "success killed TERM\n")
                self.assertEqual(self.h.pr.expire(emit=False), [])
                state["ActiveState"] = "inactive"
                gone = self.h.pr.expire(emit=False)
                self.assertEqual([g["id"] for g in gone], [rec["id"]])
                self.assertIn(f"job:{name} ended with no exit code", gone[0]["released"])
                self.assertIn("success killed TERM", gone[0]["released"])
                self.assertEqual(self.h.records(), {})

    def test_a_record_granted_before_result_marks_ignores_an_older_result(self):
        state, p, _hp = self.job_files("legacy")
        self.write(p["result"], "success exited 0\n", age=600)
        rec = self.h.pr.reserve("gpu@GPU-big", "resvtest/r", "job:legacy")
        d = self.h.pr.load()
        d[rec["id"]]["rc_marks"] = {k: v for k, v in d[rec["id"]]["rc_marks"].items() if k.endswith(".rc")}
        self.h.pr._save(d)  # as an older copy of this code granted it: only exit files marked
        self.assertEqual(self.h.pr.expire(emit=False), [])  # older than the grant: not this job ending
        self.write(p["result"], "success killed TERM\n")
        self.assertEqual([g["id"] for g in self.h.pr.expire(emit=False)], [rec["id"]])

    def test_a_job_gone_with_no_status_ends_after_the_grace(self):
        pr = self.h.pr
        state, _p, _hp = self.job_files("vanished")
        rec = pr.reserve("gpu@GPU-big", "resvtest/r", "job:vanished")
        t0 = time.time()
        for dt in (0, pr.GONE_GRACE_S * 10):  # granted, job not started yet: never gone, however long
            self.assertEqual(pr.expire(t0 + dt, emit=False), [])
        self.assertNotIn("job_seen", self.h.records()[rec["id"]])
        state["ActiveState"] = "active"
        self.assertEqual(pr.expire(t0, emit=False), [])
        self.assertTrue(self.h.records()[rec["id"]]["job_seen"])
        state.clear()  # the user manager did not answer: unknown, so not gone
        self.assertEqual(pr.expire(t0 + 5 + pr.GONE_GRACE_S * 10, emit=False), [])
        self.assertNotIn("job_gone_since", self.h.records()[rec["id"]])
        state["ActiveState"] = "inactive"  # its user manager died: no exit code, no unit result
        self.assertEqual(pr.expire(t0 + 10, emit=False), [])
        self.assertEqual(self.h.records()[rec["id"]]["job_gone_since"], t0 + 10)
        self.assertEqual(pr.expire(t0 + 10 + pr.GONE_GRACE_S - 1, emit=False), [])
        state["ActiveState"] = "active"  # back (a restart under the same name): the clock starts over
        self.assertEqual(pr.expire(t0 + 200, emit=False), [])
        self.assertNotIn("job_gone_since", self.h.records()[rec["id"]])
        state["ActiveState"] = "inactive"
        self.assertEqual(pr.expire(t0 + 300, emit=False), [])
        gone = pr.expire(t0 + 300 + pr.GONE_GRACE_S, emit=False)
        self.assertEqual([g["id"] for g in gone], [rec["id"]])
        self.assertIn("job:vanished ended with no status", gone[0]["released"])

    # ---- a sweep acting on a stale copy (measured 2026-12-04 on a pool host) ----

    def _dead_pid(self):
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def _lose_holder(self, rec):
        for h in rec["holds"]:
            os.killpg(int(Path(h["pidfile"]).read_text().strip()), signal.SIGKILL)
        wait_for(lambda: not self.h.pr.holders_alive(self.h.records()[rec["id"]]))

    def test_a_request_granted_during_a_sweep_is_not_dropped_as_abandoned(self):
        """The sweep's re-hold of one reservation blocked minutes; meanwhile a waiting request was granted and its
        `pool reserve` exited. The sweep's stale copy read it waiting and abandoned: it dropped the held record and
        killed its hold under the job running on the card, and the card went to two more requests."""
        pr = self.h.pr
        self.job_files("study")
        a = pr.reserve("gpu@GPU-big", "resvtest/r", "job:study")
        self._lose_holder(a)  # A: held, holder gone, its job still runs: the sweep re-holds it
        with pr._locked():
            d = pr.load()
            d["rB"] = {"id": "rB", "for": "resvtest/r", "until": "job:other", "state": "waiting", "want": "gpu@GPU-small",
                       "pid": self._dead_pid(), "pid_start": "", "host": "testhost"}
            pr._save(d)
        outside = self.h.outside_hold("GPU-small", "b-grant")  # B's hold, as its grant takes it

        def rehold_meanwhile(rec, lease_cmd):  # while A's re-hold blocks, B is granted and its process is gone
            with pr._locked():
                d = pr.load()
                d["rB"].update(state="held", granted_utc="2026-12-04T23:42:16Z", devices=[{"uuid": "GPU-small"}],
                               holds=[{"pidfile": outside, "device": "GPU-small"}])
                pr._save(d)
            return ""

        with patch.object(pr, "running_jobs", side_effect=lambda r: ["shoal-unit"] if r["id"] == a["id"] else []), \
                patch.object(pr, "_rehold", side_effect=rehold_meanwhile):
            gone = pr.expire(emit=False)
        self.assertNotIn("rB", [g["id"] for g in gone])
        self.assertIn("rB", self.h.records(), "the granted request survives the sweep")
        self.assertTrue(pr._pid_alive(outside), "and so does its hold")

    def test_an_abandoned_waiting_request_is_still_dropped(self):
        pr = self.h.pr
        with pr._locked():
            pr._save({"rW": {"id": "rW", "for": "resvtest/r", "until": "job:x", "state": "waiting", "want": "gpus:1",
                             "pid": self._dead_pid(), "pid_start": "", "host": "testhost"}})
        gone = pr.expire(emit=False)
        self.assertEqual([g["id"] for g in gone], ["rW"])
        self.assertIn("abandoned", gone[0]["released"])
        self.assertNotIn("rW", self.h.records())

    def test_a_lost_request_filed_again_keeps_its_place_and_its_owner_is_told(self):
        """A waiting request ends with its process (a session stopped for a wake): its owner hears it, and the same
        request filed again takes the old place, once; another owner's or another size's does not."""
        pr, t = self.h.pr, time.time()
        with pr._locked():
            pr._save({"rW": {"id": "rW", "for": "resvtest/r", "until": "job:x", "state": "waiting", "want": "gpus:1",
                             "pid": self._dead_pid(), "pid_start": "", "host": "testhost", "queued_ts": t - 900}})
        import pool_cli
        with patch.object(pool_cli, "_tell_role") as told, patch.object(pr, "_emit") as ev:
            pr.expire()
        self.assertEqual([c.args[:2] for c in told.call_args_list], [("resvtest", "r")])
        self.assertIn("rW", told.call_args.args[2])
        self.assertEqual(ev.call_args.args[1], "reservation-lost")

        def place(owner, want, now=t):
            rec = {"for": owner, "want": want, "queued_ts": t}
            return pr._take_place(rec, now), rec["queued_ts"]
        self.assertEqual(place("resvtest/other", "gpus:1"), ("", t))
        self.assertEqual(place("resvtest/r", "gpus:2"), ("", t))
        self.assertEqual(place("resvtest/r", "gpus:1", t + pr.LOST_KEEP_MIN * 60 + 60), ("", t))
        self.assertEqual(place("resvtest/r", "gpus:1"), ("rW", t - 900))
        self.assertEqual(place("resvtest/r", "gpus:1"), ("", t), "once")

    def test_a_cancelled_request_keeps_no_place(self):
        pr = self.h.pr
        with pr._locked():
            pr._save({"rC": {"id": "rC", "for": "resvtest/r", "until": "job:x", "state": "cancelling", "want": "gpus:1",
                             "pid": self._dead_pid(), "pid_start": "", "host": "testhost", "queued_ts": 1.0}})
        import pool_cli
        with patch.object(pool_cli, "_tell_role") as told:
            pr.expire()
        told.assert_not_called()
        self.assertEqual(pr._lost(time.time()), [])

    def test_a_request_whose_reader_went_away_keeps_its_place(self):
        """The far side of a lost ssh client: its next progress line finds no reader."""
        pr = self.h.pr
        self.h.outside_hold("GPU-big", "a"), self.h.outside_hold("GPU-small", "b")

        def gone(_text):
            raise BrokenPipeError
        import pool_cli
        with patch.object(pool_cli, "_tell_role") as told, self.assertRaises(BrokenPipeError):
            pr.reserve("gpus:1", "resvtest/r", "job:x", progress=gone)
        self.assertEqual(self.h.records(), {})
        self.assertEqual([r["for"] for r in pr._lost(time.time())], ["resvtest/r"])
        told.assert_called_once()

    def test_a_request_under_nohup_outlives_a_hangup(self):
        h = self.h
        h.outside_hold("GPU-big", "a"), h.outside_hold("GPU-small", "b")
        old = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what nohup does, inherited by the child
        try:
            p = h.reserve_cli("gpus:1")
        finally:
            signal.signal(signal.SIGHUP, old)
        wait_for(lambda: any("held by" in str(r.get("waiting")) or "0 free" in str(r.get("waiting"))
                             for r in h.records().values()))
        p.send_signal(signal.SIGHUP)
        time.sleep(1.0)
        self.assertIsNone(p.poll())
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=30), 3)

    def test_a_rehold_for_a_reservation_released_meanwhile_releases_its_new_hold(self):
        """A role released its reservation while a sweep re-held it: the re-hold's new holder stayed on the card
        with no record for about 7 minutes, blocking the next request."""
        pr = self.h.pr
        a = pr.reserve("gpu@GPU-big", "resvtest/r", "job:study")
        self._lose_holder(a)
        rec = self.h.records()[a["id"]]
        with patch.object(pr, "_same_grant", side_effect=[True, False]):  # released between the take and its check
            why = pr._rehold(rec, config.lease_cmd())
        self.assertIn("released meanwhile", why)
        wait_for(lambda: not pr._pid_alive(rec["holds"][0]["pidfile"]))
        self.assertNotIn("GPU-big", self.h.held_by(), "no holder is left on the card")

    def test_a_rehold_never_starts_for_a_reservation_already_gone(self):
        pr = self.h.pr
        a = pr.reserve("gpu@GPU-big", "resvtest/r", "job:study")
        self._lose_holder(a)
        rec = self.h.records()[a["id"]]
        pr.release(a["id"])
        self.assertIn("released or replaced", pr._rehold(rec, config.lease_cmd()))
        self.assertNotIn("GPU-big", self.h.held_by())

    def test_a_rehold_that_times_out_releases_a_late_holder(self):
        pr = self.h.pr
        a = pr.reserve("gpu@GPU-big", "resvtest/r", "job:study")
        self._lose_holder(a)
        rec = self.h.records()[a["id"]]
        real = subprocess.run

        def slow_hold(argv, *args, **kw):  # the helper grants the hold, but only after the caller gave up
            r = real(argv, *args, **kw)
            if "--hold" in argv:
                raise subprocess.TimeoutExpired(argv, 120)
            return r

        with patch.object(pr.subprocess, "run", side_effect=slow_hold):
            why = pr._rehold(rec, config.lease_cmd())
        self.assertTrue(why, "the failed take is reported")
        wait_for(lambda: "GPU-big" not in self.h.held_by())

    def test_job_stop_names_the_reservation(self):
        import jobs
        meta = {"name": "study", "host": "<pool-host>", "placement": {"reservation": "r12020639-0000"}}
        a = argparse.Namespace(unit="shoal-resvtest-r-study", sid="resvtest", slug="r", name="study", dry_run=False)
        out = io.StringIO()
        with patch.object(jobs, "_meta_for", return_value=meta), \
                patch.object(jobs, "_ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(jobs.cmd_stop(a), 0)
        self.assertIn("reservation r12020639-0000: if held --until job:study, it is released at the next", out.getvalue())
        self.assertIn("pool release r12020639-0000 --host <pool-host>", out.getvalue())

    def test_hold_scope(self):
        pr = self.h.pr
        self.assertEqual(pr.scope_argv("r1", 0), [])  # SHOAL_HOLD_SCOPE=0
        with patch.dict(os.environ, {"SHOAL_HOLD_SCOPE": "auto"}), patch.dict(pr._SCOPE, {"ok": True}):
            argv, _env = pr.hold_argv("/opt/lease", {"kind": "cpu"}, "/p.pid", "resvtest/r", {}, 0, pr.scope_argv("r1", 0))
        self.assertEqual(argv[:5], ["systemd-run", "--user", "--scope", "--quiet", "--collect"])
        self.assertTrue(argv[5].startswith("--unit=shoal-hold-r1-0-"))
        self.assertEqual(argv[-7:], ["--lease", "cpu-heavy", "--timeout", "0", "--hold", "--pidfile", "/p.pid"])


class Extend(unittest.TestCase):
    """`pool extend`: a held reservation gets a later end under the same id (measured 2026-12-24: a holder whose
    scripts name the id could not take a new reservation instead)."""

    def setUp(self):
        self.h = Host()
        self.addCleanup(self.h.close)
        self.pr = self.h.pr

    @staticmethod
    def at(s):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + s))

    def waiting(self, rid, want, owner):
        with self.pr._locked():
            d = self.pr.load()
            d[rid] = {"id": rid, "for": owner, "until": "job:x", "state": "waiting", "want": want, "pid": os.getpid(),
                      "pid_start": "", "host": "testhost", "queued_ts": 1000.0, "holds": [], "devices": [],
                      "cpu": False, "waiting": "behind"}
            self.pr._save(d)

    def refused(self, why, *args, **kw):
        before = self.pr.load()
        with self.assertRaises(ValueError) as cm:
            self.pr.extend(*args, emit=False, **kw)
        self.assertIn(why, str(cm.exception))
        self.assertEqual(self.pr.load(), before, "a refused extension changes nothing")

    def test_a_later_end_in_place(self):
        pr = self.pr
        was, new = self.at(3600), self.at(7200)
        rec = pr.reserve("gpu@GPU-big", "s/a", was)
        got = []
        with patch.object(pr, "_emit", side_effect=lambda r, kind, note, extra=None: got.append((r["for"], kind, note))):
            out = pr.extend(rec["id"], new, note="one more fit", by="a")
        self.assertEqual((out["was"], out["until"], out["forced_past"], out["unchanged"]), (was, new, [], False))
        cur = pr.load()[rec["id"]]
        self.assertEqual((cur["until"], cur["holds"], cur["granted_utc"]), (new, rec["holds"], rec["granted_utc"]))
        self.assertEqual([g[:2] for g in got], [("s/a", "reservation-extended")])
        self.assertIn(f"extended to {new} (was {was}) by a: one more fit", got[0][2])
        self.assertEqual(pr.report()[0]["extended"]["was"], was)
        self.assertEqual(pr.expire(now=pr.pool._epoch(was) + 5, emit=False), [], "the old end no longer ends it")
        self.assertEqual([r["id"] for r in pr.expire(now=pr.pool._epoch(new) + 5, emit=False)], [rec["id"]])
        self.assertEqual(self.h.held_by(), {})

    def test_refusals_say_why(self):
        pr = self.pr
        rec = pr.reserve("gpu@GPU-big", "s/a", self.at(3600))
        rid = rec["id"]
        self.waiting("rW", "gpu@GPU-small", "s/w")
        self.refused("no reservation r0101-none", "r0101-none", self.at(7200), by="a")
        self.refused("not granted yet (waiting)", "rW", self.at(7200), by="w")
        self.refused("belongs to s/a, not b", rid, self.at(7200), by="b")
        self.refused("--force is the operator's", rid, self.at(7200), by="a", force=True)
        self.refused("before its present end", rid, self.at(1800), by="a")
        self.refused("already past", rid, self.at(-60), by="a")
        self.refused("an ISO time with a zone", rid, "tomorrow", by="a")
        with patch.object(pr, "_pid_alive", return_value=False):
            self.refused("its holder is gone", rid, self.at(7200), by="a")
        self.assertTrue(pr.extend(rid, rec["until"], by="a", emit=False)["unchanged"])
        self.assertNotIn("extended", pr.load()[rid])
        # rW wants the other card, so it is in nobody's way
        self.assertFalse(pr.extend(rid, self.at(7200), by="a", emit=False)["unchanged"])
        pr.release(rid)

    def test_a_waiting_request_of_another_owner_needs_the_operators_force(self):
        pr = self.pr
        rec = pr.reserve("gpu@GPU-big,cpu-heavy", "s/a", self.at(3600))
        rid, new = rec["id"], self.at(7200)
        for want in ("gpu@GPU-big", "gpus:1", "cpu-heavy"):
            with self.subTest(want=want):
                self.waiting("rW", want, "s/w")
                self.refused(f"holds what rW (s/w: {want}) waits for", rid, new, by="a")
                self.refused("extends it with --force", rid, new, by="ext:operator")
        got, out = [], io.StringIO()
        with patch.object(pr, "_emit", side_effect=lambda r, kind, note, extra=None: got.append((r["for"], kind, note))), \
                contextlib.redirect_stdout(out):
            rc = pr.cmd_extend(argparse.Namespace(id=rid, until=new, host="", note="", by="ext:operator", force=True,
                                                  json=False))
        self.assertEqual(rc, 0)
        self.assertIn(f"EXTENDED {rid} on testhost for s/a until {new}", out.getvalue())
        self.assertIn("still waiting for it: rW (s/w)", out.getvalue())
        self.assertEqual([g[:2] for g in got], [("s/a", "reservation-extended"), ("s/w", "reservation-extended")])
        self.assertIn("which your rW waits for", got[1][2])
        # a request of the same owner is no reason to refuse
        self.waiting("rW", "gpus:1", "s/a")
        self.assertEqual(pr.extend(rid, self.at(9000), by="a", emit=False)["forced_past"], [])
        pr.release(rid)

    def test_a_new_job_end_ignores_the_file_of_its_earlier_run(self):
        import jobs
        pr = self.pr
        rec = pr.reserve("gpu@GPU-big", "resvtest/r", self.at(3600))
        rc = Path(jobs.paths("resvtest", jobs.unit_name("resvtest", "r", "more"))["rc"])
        rc.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, rc.parent.parent, True)
        rc.write_text("0\n")  # it ran once already under this reservation
        os.utime(rc, (time.time() + 1, time.time() + 1))
        with patch.object(jobs, "unit_state", return_value={}):
            pr.extend(rec["id"], "job:more", by="r", emit=False)
            self.assertEqual(pr.expire(emit=False), [])
            rc.write_text("0\n")
            os.utime(rc, (time.time() + 9, time.time() + 9))
            self.assertEqual([r["id"] for r in pr.expire(emit=False)], [rec["id"]])

    def test_an_extension_during_a_sweep_that_had_decided_to_end_it_stands(self):
        pr = self.pr
        was, new = self.at(3600), self.at(7200)
        rec = pr.reserve("gpu@GPU-big", "s/a", was)

        def extended_meanwhile(r):  # the sweep has read the old end and found it past; the owner extends now
            pr.extend(rec["id"], new, by="a", emit=False)
            return []
        with patch.object(pr, "running_jobs", side_effect=extended_meanwhile):
            self.assertEqual(pr.expire(now=pr.pool._epoch(was) + 5, emit=False), [])
        self.assertEqual(pr.load()[rec["id"]]["until"], new)
        self.assertEqual(list(self.h.held_by()), ["GPU-big"], "its hold was not released")
        pr.release(rec["id"])

    def test_one_kept_past_its_end_for_a_running_job_is_extended(self):
        pr = self.pr
        was, new = self.at(3600), self.at(7200)
        rec = pr.reserve("gpu@GPU-big", "s/a", was)
        with patch.object(pr, "running_jobs", return_value=["unit-x"]):
            pr.expire(now=pr.pool._epoch(was) + 5, emit=False)
        self.assertIn("kept", pr.load()[rec["id"]])
        pr.extend(rec["id"], new, by="user", emit=False)
        self.assertNotIn("kept", pr.load()[rec["id"]])
        self.assertEqual(pr.expire(now=pr.pool._epoch(was) + 10, emit=False), [])
        pr.release(rec["id"])


class QueueMove(unittest.TestCase):
    """`pool move`: the operator reorders this host's waiting requests (measured 2026-12-06: reordering a queue by
    `pool release` and a re-file killed the role's launcher each time). The order is each record's `queued_ts`."""

    def setUp(self):
        self.h = Host()
        self.addCleanup(self.h.close)
        self.pr = self.h.pr

    def waiting(self, *rows):
        """Synthetic waiting requests (this process stands in for each `pool reserve`), filed in the order given."""
        with self.pr._locked():
            d = self.pr.load()
            for n, (rid, want, owner) in enumerate(rows):
                d[rid] = {"id": rid, "for": owner, "until": "job:x", "state": "waiting", "want": want,
                          "pid": os.getpid(), "pid_start": "", "host": "testhost", "queued_ts": 1000.0 + n,
                          "holds": [], "devices": [], "cpu": False, "waiting": "behind"}
            self.pr._save(d)

    def line(self):
        return [r["id"] for r in self.pr.queue()]

    def test_two_requests_after_and_before(self):
        pr = self.pr
        self.waiting(("rA", "gpus:1", "s/a"), ("rB", "gpu@GPU-small", "s/b"))
        self.assertIn("behind the request rA", pr.ahead_of(pr.load()["rB"], pr.load()))
        out = pr.move("rB", before="rA", emit=False)
        self.assertEqual(self.line(), ["rB", "rA"])
        self.assertEqual((out["position"], [r["id"] for r in out["passed"]]), (1, ["rA"]))
        self.assertEqual(pr.ahead_of(pr.load()["rB"], pr.load()), "")
        self.assertIn("behind the request rB", pr.ahead_of(pr.load()["rA"], pr.load()))
        self.assertEqual(pr.load()["rB"]["moved"]["how"], "before rA")
        self.assertTrue(pr.move("rB", before="rA", emit=False)["unchanged"])  # already there: nothing written
        pr.move("rB", after="rA", emit=False)
        self.assertEqual(self.line(), ["rA", "rB"])
        rows = {r["id"]: r for r in pr.report()}
        self.assertEqual((rows["rA"]["position"], rows["rB"]["position"]), (1, 2))

    def test_three_requests_first_last_after_before(self):
        pr = self.pr
        self.waiting(("r1", "gpus:1", "s/a"), ("r2", "gpus:2", "s/b"), ("r3", "gpu@GPU-big", "s/c"))
        pr.move("r3", first=True, emit=False)
        self.assertEqual(self.line(), ["r3", "r1", "r2"])
        pr.move("r3", last=True, emit=False)
        self.assertEqual(self.line(), ["r1", "r2", "r3"])
        self.assertLess(pr.load()["r3"]["queued_ts"], time.time(), "last, but still ahead of a request filed later")
        pr.move("r3", after="r1", emit=False)
        self.assertEqual(self.line(), ["r1", "r3", "r2"])
        pr.move("r1", before="r2", emit=False)
        self.assertEqual(self.line(), ["r3", "r1", "r2"])
        pr.move("r2", first=True, emit=False)
        self.assertEqual(self.line(), ["r2", "r3", "r1"])
        self.assertEqual([r["position"] for r in sorted(pr.report(), key=lambda r: r["position"])], [1, 2, 3])
        # keys that tie (or have no float between them) are nudged so the line is exactly as asked
        with pr._locked():
            d = pr.load()
            for rid in d:
                d[rid]["queued_ts"] = 5.0
            pr._save(d)
        self.assertEqual(self.line(), ["r1", "r2", "r3"])  # a tie goes by id
        pr.move("r3", after="r1", emit=False)
        self.assertEqual(self.line(), ["r1", "r3", "r2"])

    def test_refusals_say_why(self):
        pr = self.pr
        held = pr.reserve("gpu@GPU-big", "s/held", "job:x")
        self.waiting(("rA", "gpus:1", "s/a"), ("rB", "gpus:1", "s/b"), ("rC", "gpu@GPU-small", "s/c"),
                     ("rD", "cpu-heavy", "s/d"))
        with pr._locked():
            d = pr.load()
            d["rE"] = dict(d["rA"], id="rE", host="otherhost")
            d["rF"] = dict(d["rA"], id="rF", pid=999999999)
            pr._save(d)
        cases = [
            (dict(rid=held["id"], first=True), "is a held reservation"),
            (dict(rid="rA", after=held["id"]), "is a held reservation"),
            (dict(rid="r0101-none", first=True), "no request or reservation by that id on testhost"),
            (dict(rid="rA", before="r0101-none"), "no request or reservation by that id"),
            (dict(rid="rE", first=True), "waits on otherhost, not testhost"),
            (dict(rid="rF", first=True), "process is gone"),
            (dict(rid="rD", before="rA"), "want nothing in common"),
            (dict(rid="rD", first=True), "nothing waits for it"),
            (dict(rid="rA", after="rA"), "relative to itself"),
            (dict(rid="rA"), "exactly one of"),
        ]
        before = pr.load()
        for kw, why in cases:
            with self.subTest(**kw), self.assertRaises(pr.MoveRefused) as cm:
                pr.move(emit=False, **kw)
            self.assertIn(why, str(cm.exception))
        self.assertEqual(pr.load(), before, "a refused move changes nothing")
        # rC (gpu@GPU-small) and rB (gpus:1) compete: that move stands
        self.assertEqual(pr.move("rC", before="rA", emit=False)["position"], 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = pr.cmd_move(argparse.Namespace(id="rD", after="rA", before=None, first=False, last=False, note="",
                                                by="", json=False))
        self.assertEqual(rc, 1)
        self.assertIn("MOVE-REFUSED: rD (cpu-heavy) and rA (gpus:1) want nothing in common", out.getvalue())
        pr.release(held["id"])

    def test_events_reach_each_affected_owner_and_the_line_is_printed(self):
        pr = self.pr
        self.waiting(("rA", "gpus:1", "s/a"), ("rB", "gpus:1", "s/b"), ("rB2", "gpus:1", "s/b"),
                     ("rC", "gpu@GPU-big", "s/c"), ("rD", "cpu-heavy", "s/d"))
        got = []
        out = io.StringIO()
        with patch.object(pr, "_emit", side_effect=lambda rec, kind, note, extra=None: got.append(
                (rec["for"], kind, note, extra))), contextlib.redirect_stdout(out):
            rc = pr.cmd_move(argparse.Namespace(id="rC", after=None, before=None, first=True, last=False,
                                                note="arbiter call", by="operator", json=False))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("MOVED rC first on testhost by operator: now 1 of 5 in line", text)
        self.assertIn("  1. rC for s/c: gpu@GPU-big", text)
        self.assertIn("  2. rA for s/a: gpus:1", text)
        self.assertEqual([g[0] for g in got], ["s/c", "s/a", "s/b"],
                         "the mover's owner, then each owner it passed, once")
        self.assertTrue(all(g[1] == "reservation-moved" for g in got))
        self.assertIn("rC moved first on testhost: now 1 of 5 in line by operator: arbiter call", got[0][2])
        self.assertIn("rC (s/c) moved ahead of your rB, rB2 on testhost", got[2][2])
        self.assertEqual([r["id"] for r in got[0][3]["move"]["passed"]], ["rA", "rB", "rB2"])  # not rD: cpu-heavy

    def test_a_waiting_reserve_grants_in_the_new_order_without_a_restart(self):
        h, pr = self.h, self.pr
        busy = h.outside_hold("GPU-small", "ci")
        p1 = h.reserve_cli("gpu@GPU-small", owner="resvtest/one")
        r1 = wait_for(lambda: list(h.records()))[0]
        p2 = h.reserve_cli("gpu@GPU-small", owner="resvtest/two")
        r2 = wait_for(lambda: [r for r in h.records() if r != r1])[0]
        wait_for(lambda: "behind the request " + r1 in (h.records()[r2].get("waiting") or ""))
        out = pr.move(r2, first=True, by="operator", emit=False)
        self.assertEqual([r["id"] for r in out["queue"]], [r2, r1])
        wait_for(lambda: "behind the request " + r2 in (h.records()[r1].get("waiting") or ""))
        h.drop(busy)
        won = wait_for(lambda: (h.records().get(r2) or {}).get("state") == "held")
        self.assertTrue(won)
        time.sleep(0.5)
        self.assertEqual(h.records()[r1]["state"], "waiting")
        self.assertEqual(h.held_by(), {"GPU-small": "research:resvtest/two"})
        so, se = p2.communicate(timeout=30)
        self.assertEqual((p2.returncode, json.loads(so)["id"]), (0, r2), se)
        with self.assertRaises(pr.MoveRefused):
            pr.move(r2, last=True, emit=False)  # held now: it has no place in line
        pr.release(r2)
        wait_for(lambda: (h.records().get(r1) or {}).get("state") == "held")
        so, se = p1.communicate(timeout=30)
        self.assertEqual((p1.returncode, json.loads(so)["id"]), (0, r1), se)
        self.assertEqual(h.held_by(), {"GPU-small": "research:resvtest/one"})
        pr.release(r1)

    # ---- a move racing a grant (the #291 pattern: the other party acts at the worst moment) ----

    def test_a_move_during_a_grant_waits_for_it_and_finds_it_held(self):
        pr = self.pr
        self.waiting(("rB", "gpus:1", "s/b"))
        with pr._locked():
            d = pr.load()
            d["rB"]["queued_ts"] = time.time() + 3600  # filed after the request below
            pr._save(d)
        real_take = pr._take
        seen = {}

        def take_while_moving(*args, **kw):  # the move starts while this request holds acquire.lock mid-grant
            def mover():
                try:
                    seen["out"] = pr.move("rB", first=True, emit=False)
                except pr.MoveRefused as exc:
                    seen["refused"] = str(exc)
                seen["at"] = time.monotonic()
            t = threading.Thread(target=mover)
            t.start()
            time.sleep(0.5)
            seen["blocked"] = t.is_alive()
            seen["took"] = time.monotonic()
            seen["thread"] = t
            return real_take(*args, **kw)

        with patch.object(pr, "_take", side_effect=take_while_moving):
            a = pr.reserve("gpu@GPU-small", "s/a", "job:x", timeout_min=0.2)
        seen["thread"].join(30)
        self.assertTrue(seen["blocked"], "the move waits for the grant under way")
        self.assertGreater(seen["at"], seen["took"])
        self.assertIn("rB", seen.get("refused", "") or "", seen)
        self.assertNotIn("out", seen)
        held = [r for r in pr.load().values() if r.get("state") == "held"]
        self.assertEqual([r["id"] for r in held], [a["id"]])
        pr.release(a["id"])

    def test_a_move_just_before_the_grant_is_honoured_under_the_lock(self):
        pr = self.pr
        self.waiting(("rB", "gpus:1", "s/b"))
        with pr._locked():
            d = pr.load()
            d["rB"]["queued_ts"] = time.time() + 3600
            pr._save(d)
        real = pr.ahead_of
        calls = {"n": 0}

        def ahead_then_moved(rec, records):  # first in line at its look; moved behind rB before it takes the lock
            why = real(rec, records)
            calls["n"] += 1
            if calls["n"] == 1 and rec["id"] != "rB":
                self.assertEqual(why, "")
                pr.move("rB", first=True, emit=False)
            return why

        with patch.object(pr, "ahead_of", side_effect=ahead_then_moved), self.assertRaises(ValueError) as cm:
            pr.reserve("gpu@GPU-small", "s/a", "job:x", timeout_min=0.03)
        self.assertIn("behind the request rB", str(cm.exception))
        self.assertEqual(self.h.held_by(), {}, "nothing was taken")
        self.assertEqual([r["state"] for r in pr.load().values()], ["waiting"])

    def test_moves_racing_grants_never_grant_a_device_twice(self):
        h, pr = self.h, self.pr
        busy = h.outside_hold("GPU-small", "ci")
        procs, rids = [], []
        for n in range(3):
            procs.append(h.reserve_cli("gpu@GPU-small", owner=f"resvtest/r{n}"))
            rids.append(wait_for(lambda: [r for r in h.records() if r not in rids])[0])
        stop = threading.Event()
        bad = []

        def shuffle():
            i = 0
            while not stop.is_set():
                try:
                    pr.move(rids[i % 3], first=bool(i % 2), last=not i % 2, emit=False)
                except pr.MoveRefused:
                    pass
                i += 1

        def watch():
            while not stop.is_set():
                held = [r for r in pr.load().values() if r.get("state") == "held"
                        and "GPU-small" in [d["uuid"] for d in r.get("devices") or []]]
                if len(held) > 1:
                    bad.append([r["id"] for r in held])
                time.sleep(0.01)

        ts = [threading.Thread(target=shuffle), threading.Thread(target=watch)]
        for t in ts:
            t.start()
        try:
            h.drop(busy)
            for _ in range(3):
                winner = wait_for(lambda: [r for r in h.records().values() if r.get("state") == "held"])
                self.assertEqual(len(winner), 1)
                time.sleep(0.3)
                self.assertEqual(len([r for r in h.records().values() if r.get("state") == "held"]), 1)
                pr.release(winner[0]["id"])
        finally:
            stop.set()
            for t in ts:
                t.join(30)
        self.assertEqual(bad, [], "two reservations never list the same device")
        for p in procs:
            so, se = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, so + se)


PSI_BAD = "some avg10=82.00 avg60=74.50 avg300=40.00 total=1\nfull avg10=71.00 avg60=66.20 avg300=30.00 total=1\n"
PSI_OK = "some avg10=1.00 avg60=0.50 avg300=0.10 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"


class FewerSweeps(unittest.TestCase):
    """Who sweeps the reservations (measured 2026-12-04: every probe and every reserve swept the whole file, so many
    processes swept at once): the `resources watch` sample, `pool status`, `pool expire`, and a waiting request only
    for the reservations that block it. A probe reads."""

    def setUp(self):
        self.h = Host()
        self.addCleanup(self.h.close)
        import pool_cli
        self.pc = importlib.reload(pool_cli)

    def _dead_pid(self):
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def _abandoned(self):
        with self.h.pr._locked():
            d = self.h.pr.load()
            d["rW"] = {"id": "rW", "for": "resvtest/r", "until": "job:x", "state": "waiting", "want": "cpu-heavy",
                       "pid": self._dead_pid(), "pid_start": "", "host": "testhost"}
            self.h.pr._save(d)

    def test_a_probe_reads_and_sweeps_nothing_by_default(self):
        with patch.object(self.h.pr, "expire") as ex:
            p = self.pc.probe()
            self.assertFalse(ex.called, "a probe never sweeps by default")
            self.assertIsInstance(p["reservations"], list)
            self.pc.probe(expire=True)
            self.assertEqual(ex.call_count, 1, "`pool probe --expire` sweeps once")

    def test_pool_status_and_pool_expire_sweep_here(self):
        self._abandoned()
        with patch.object(self.pc, "snapshot", return_value={"now": time.time(), "hosts": [],
                                                             "plan": {"hosts": {}}}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.pc.cmd_status(argparse.Namespace(sid="", json=True)), 0)
        self.assertNotIn("rW", self.h.records(), "`pool status` sweeps this host before it reads")
        self._abandoned()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.pc.cmd_expire(argparse.Namespace(json=False)), 0)
        self.assertIn("ended rW", out.getvalue())
        self.assertNotIn("rW", self.h.records())

    def test_a_waiting_request_sweeps_only_the_reservation_that_blocks_it(self):
        pr = self.h.pr
        a = pr.reserve("gpu@GPU-small", "resvtest/r", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2)))
        other = pr.reserve("gpu@GPU-big", "resvtest/r", "job:keep")
        self._abandoned()  # a record the sampler's sweep drops; the request's narrow sweep never touches it
        time.sleep(2.2)  # A is past its --until; no sampler runs here
        self.assertTrue(pr.past_until(pr.load()[a["id"]], time.time()))
        self.assertEqual(pr.blocking(pr.parse_resources("gpu@GPU-small"), pr.load()), [a["id"]])
        with patch.object(self.pc, "probe", wraps=self.pc.probe) as probe:
            b = pr.reserve("gpu@GPU-small", "resvtest/r", "job:next", timeout_min=0.5)
        self.assertTrue(all(not c.kwargs.get("expire") for c in probe.call_args_list), "reserve's probe reads")
        self.assertEqual([d["uuid"] for d in b["devices"]], ["GPU-small"])
        recs = self.h.records()
        self.assertNotIn(a["id"], recs, "the blocking reservation past its --until was released")
        self.assertIn(other["id"], recs, "one that does not block the request is not swept")
        self.assertIn("rW", recs, "nor is a waiting record: only the sampler's sweep drops one")
        self.assertEqual(pr.expire(only=set(), emit=False), [])
        self.assertIn("rW", self.h.records())
        for rid in (b["id"], other["id"]):
            pr.release(rid)

    def test_research_work_is_never_placed_in_a_reservation_past_its_until(self):
        pr = self.h.pr
        now = time.time()
        held = {"id": "r1", "state": "held", "until": "2026-12-04T00:00:00Z"}
        self.assertTrue(pr.past_until(held, pr.pool._epoch("2026-12-04T00:00:01Z")))
        self.assertFalse(pr.past_until(dict(held, until="job:x"), now), "a job end is the sweep's to read")
        self.assertFalse(pr.past_until(dict(held, state="waiting"), now + 1e9))
        hosts = [{"name": "testhost", "fresh": True, "reasons": [],
                  "reservations": [dict(held, **{"for": "s/r", "devices": [{"uuid": "GPU-small"}]})]}]
        a = argparse.Namespace(sid="s", slug="r", name="study", reservation="", place="auto")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.pc._run_research(a, ["true"], "u", {}, {"block": "", "sha": ""}, hosts, {"gpus": 1}, now,
                                       "testhost")
        self.assertEqual(rc, 3)
        self.assertIn("reached its --until", out.getvalue())

    def test_a_job_without_place_starts_only_in_the_reservation_it_names(self):
        import jobs
        started = []
        recs = [{"id": "rWait", "state": "waiting", "for": "s/r"}, {"id": "rOther", "state": "held", "for": "s/other"},
                {"id": "rMine", "state": "held", "for": "s/r", "until": "job:study", "devices": [{"uuid": "GPU-small"}]}]
        caps = lambda got, now, *_: [{"name": n, "fresh": True, "reasons": [], "reservations": recs} for n in got]  # noqa: E731

        def run(rid, gather=lambda only, cache_s: {only[0]: {}}, **kw):
            a = argparse.Namespace(sid="s", slug="r", name="study", cmd=["--", "true"], reservation=rid, place="", on="",
                                   job_class="research", needs="cpu", spec="", env=None, memory_high=None, memory_max=None,
                                   memory_gib=0, dry_run=False, **kw)
            out = io.StringIO()
            with patch.object(self.pc, "pool_names", lambda: [config.server()]), patch.object(self.pc, "gather", gather), \
                    patch.object(self.pc, "capacities", caps), patch.object(jobs, "unit_state", lambda u: {}), \
                    patch.object(jobs, "admit", lambda *_: True), \
                    patch.object(jobs, "_run_local", lambda *_: started.append(rid) or 0), \
                    patch.object(self.pc, "attach", lambda host, home, r, unit: started.append("attached " + r)), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                return jobs.cmd_run(a), out.getvalue()

        for rid, why in (("rGone", "holds no live reservation rGone"), ("rWait", "still waiting for its grant"),
                         ("rOther", "holds no live reservation rOther")):
            rc, out = run(rid)
            self.assertEqual((rc, started), (3, []), f"{rid}: {out}")
            self.assertIn(why, out)
        rc, out = run(" ")
        self.assertEqual((rc, started), (1, []), "an empty id is a request that was not granted")
        self.assertIn("--reservation is empty", out)
        reads = []

        def flaky(only, cache_s):
            reads.append(cache_s)
            return {only[0]: {"error": "ssh: timed out"} if len(reads) < 2 else {}}
        self.assertEqual(run("rMine", flaky)[0], 0)
        self.assertEqual((started, reads), (["rMine", "attached rMine"], [0, 0]), "read again once, never from the cache")
        rc, out = run("rMine", lambda only, cache_s: {only[0]: {"error": "ssh: timed out"}})
        self.assertEqual((rc, len(started)), (3, 2), out)
        self.assertIn("could not be checked", out)
        self.assertEqual(run(None)[0], 0, "a job that names no reservation starts as before")
        self.assertEqual(started[2:], [None])


class MemoryPressure(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="shoal-psi-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.cg = "/user.slice/user@1.service/shoal.slice/shoal-jobs.slice/shoal-s-r-train.service"
        (self.d / self.cg.lstrip("/")).mkdir(parents=True)
        self.env = patch.dict(os.environ, {"SHOAL_CGROUP_ROOT": str(self.d), "SHOAL_DATA_ROOT": str(self.d / "data"),
                                           "SHOAL_SERVER": "testhost"})
        self.env.start()
        self.addCleanup(self.env.stop)
        config._CACHE.clear()
        import jobs
        self.jobs = importlib.reload(jobs)

    def write(self, unit_psi, slice_psi):
        (self.d / self.cg.lstrip("/") / "memory.pressure").write_text(unit_psi)
        (self.d / self.cg.lstrip("/")).parent.joinpath("memory.pressure").write_text(slice_psi)

    def test_pressure_and_throttled(self):
        j = self.jobs
        self.write(PSI_BAD, PSI_BAD)
        pr = j.pressure_of(self.cg)
        self.assertTrue(pr["throttled"])
        self.assertEqual(pr["parent_name"], "shoal-jobs.slice")
        self.assertEqual(pr["unit"]["full"]["avg60"], 66.2)
        text = j.pressure_text(pr)
        self.assertIn("job some 82/74% full 71/66%", text)
        self.assertIn("THROTTLED (full avg60 66% >= 50%", text)
        self.assertIn("shoal-jobs.slice is at its memory ceiling", text)
        self.write(PSI_OK, PSI_BAD)  # the slice under pressure, this job not stalled: not throttled
        pr = j.pressure_of(self.cg)
        self.assertFalse(pr["throttled"])
        self.assertNotIn("THROTTLED", j.pressure_text(pr))
        self.assertEqual(j.pressure_of(""), {})
        self.assertEqual(j.pressure_of("/no/such.service"), {})

    def test_status_wait_and_health(self):
        j = self.jobs
        self.write(PSI_BAD, PSI_BAD)
        p = j.paths("psitest", "shoal-s-r-train")
        os.makedirs(p["sdir"], exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(p["sdir"]), True)
        meta = {"unit": "shoal-s-r-train", "shoal": "s", "slug": "r", "name": "train", "cmd": ["python", "train.py"],
                "started_utc": "2026-11-25T00:00:00Z", "log": p["log"], "rc_file": p["rc"]}
        Path(p["meta"]).write_text(json.dumps(meta))
        st = {"ActiveState": "active", "SubState": "running", "ControlGroup": self.cg}
        out = io.StringIO()
        with patch.object(j, "unit_state", return_value=st), \
                patch.object(j, "live_units", return_value={"shoal-s-r-train"}), contextlib.redirect_stdout(out):
            j.cmd_status(argparse.Namespace(sid="psitest", slug=""))
        self.assertIn("shoal-s-r-train: active/running THROTTLED", out.getvalue())
        self.assertIn("memory pressure (avg10/avg60): job some 82/74% full 71/66%; shoal-jobs.slice", out.getvalue())
        # job wait: one JOB-THROTTLED line (and event) however many polls see it, a note beside the verdict
        a = argparse.Namespace(sid="s", slug="r")
        w = j.ThrottleWatch(a, "shoal-s-r-train")
        out = io.StringIO()
        with patch.object(j, "_emit") as emit, contextlib.redirect_stdout(out):
            for _ in range(3):
                w.see(j.pressure_of(self.cg))
        self.assertEqual(out.getvalue().count("JOB-THROTTLED shoal-s-r-train"), 1)
        self.assertEqual([c.args[2] for c in emit.call_args_list], ["job-throttled"])
        self.assertIn("full avg60 peak 66%", w.verdict_note())
        # health: a WARN at first sight, a page only if it lasts 30 min
        with patch.object(j, "unit_state", return_value=st):
            found = j.throttled_jobs("psitest")
        self.assertEqual([m["unit"] for m, _ in found], ["shoal-s-r-train"])
        import health
        conds = health.throttled_jobs(type("S", (), {"sid": "psitest"})(), found)
        self.assertEqual((conds[0]["slug"], conds[0]["condition"], conds[0]["first_seen"]), ("r", "job-throttled", True))
        self.assertIn("THROTTLED", conds[0]["detail"])
        self.assertEqual(health.LADDERS["job-throttled"], [(30, "page")])
        self.assertIn("job-throttled", health.HOLD_EXEMPT)
        # a job that is not running, or not stalled, is not raised
        with patch.object(j, "unit_state", return_value=dict(st, ActiveState="inactive")):
            self.assertEqual(j.throttled_jobs("psitest"), [])
        self.write(PSI_OK, PSI_BAD)
        with patch.object(j, "unit_state", return_value=st):
            self.assertEqual(j.throttled_jobs("psitest"), [])

    def test_remote_state_reads_pressure(self):
        j = self.jobs
        stdout = ("LoadState=loaded\nActiveState=active\n---\n---\n---\n---\nboot\n---\n---\n" + self.cg + "\n---\n"
                  + PSI_BAD + "---\n" + PSI_OK)
        with patch.object(j, "_ssh", return_value=subprocess.CompletedProcess([], 0, stdout, "")) as ssh:
            st = j.remote_state("farhost", "shoal-s-r-train")
        self.assertIn("memory.pressure", ssh.call_args.args[1])
        self.assertEqual(st["ControlGroup"], self.cg)
        self.assertTrue(st["pressure"]["throttled"])
        self.assertFalse(j.throttled(st["pressure"]["parent"]))


class GpuProcessHoldTests(unittest.TestCase):
    """Change 3: waiting reservations hold when a lingering >1 GiB compute process of the ended reservation
    or another role is on the card; unattributed/unreadable never hold; max 10 min per process; no kill."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.pool_dir = self.data / "_pool"
        self.pool_dir.mkdir(parents=True)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.drm = self.root / "drm"
        self.drm.mkdir()
        self.kfd = self.root / "kfd"
        self.kfd.mkdir()
        self.env = patch.dict(os.environ, {"SHOAL_DATA_ROOT": str(self.data), "SHOAL_SERVER": "host-a"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def make_proc(self, pid, comm="python3", cgroup="", environ=None, stat_start="12345"):
        d = self.proc / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "comm").write_text(comm + "\n")
        (d / "cgroup").write_text(cgroup)
        (d / "stat").write_text(f"{pid} ({comm}) S " + " ".join(["0"] * 18 + [stat_start]) + "\n")
        env = "".join(f"{k}={v}\0" for k, v in (environ or {}).items())
        (d / "environ").write_bytes(env.encode())

    def test_gpu_processes_nvidia_and_amd_and_unreadable(self):
        import resource_usage as ru
        # NVIDIA: parses valid rows, skips [N/A]
        nv_out = "GPU-nv1, 101, 20480\nGPU-nv1, 102, [N/A]\nGPU-nv2, 103, 512\n"
        fake_run = subprocess.CompletedProcess([], 0, nv_out, "")
        with patch.object(ru.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
                patch.object(ru, "run", return_value=fake_run):
            got = ru._nvidia_processes("/usr/bin")
        self.assertEqual(got, {
            "GPU-nv1": [{"pid": 101, "vram_mib": 20480.0, "vendor": "nvidia"}],
            "GPU-nv2": [{"pid": 103, "vram_mib": 512.0, "vendor": "nvidia"}],
        })
        # NVIDIA error -> empty (unreadable card never holds)
        with patch.object(ru.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
                patch.object(ru, "run", return_value=subprocess.CompletedProcess([], 1, "", "err")):
            self.assertEqual(ru._nvidia_processes("/usr/bin"), {})
        # AMD: card0 with unique_id 0x1a, KFD proc + DRM fdinfo deduplicated by client-id
        card = self.drm / "card0"
        dev = self.root / "pci" / "0000:c1:00.0"
        dev.mkdir(parents=True)
        (dev / "vendor").write_text("0x1002\n")
        (dev / "unique_id").write_text("0x1a\n")
        card.mkdir()
        (card / "device").symlink_to(dev)
        # KFD node 1: gpu_id 9001, unique_id 26 (0x1a)
        node = self.kfd / "topology" / "nodes" / "1"
        node.mkdir(parents=True)
        (node / "gpu_id").write_text("9001\n")
        (node / "properties").write_text("unique_id 26\n")
        kp = self.kfd / "proc" / "201"
        kp.mkdir(parents=True)
        (kp / "vram_9001").write_text(str(20 * 1024 * 1024 * 1024) + "\n")
        # DRM fdinfo for pid 202: two fds sharing client-id 7 -> counted once (2 GiB, not 4 GiB)
        fdinfo = self.proc / "202" / "fdinfo"
        fdinfo.mkdir(parents=True)
        for fd in ("5", "6"):
            (fdinfo / fd).write_text("drm-driver:\tamdgpu\ndrm-pdev:\t0000:c1:00.0\n"
                                     "drm-client-id:\t7\ndrm-memory-vram:\t2048 MiB\n")
        amd = ru._amd_processes(drm=str(self.drm), proc=str(self.proc), kfd=str(self.kfd))
        self.assertEqual(amd, {"GPU-000000000000001a": [
            {"pid": 201, "vram_mib": 20480.0, "vendor": "amd"},
            {"pid": 202, "vram_mib": 2048.0, "vendor": "amd"},
        ]})

    def test_gpu_proc_guard_attribution_notify_once_and_10min_expiry(self):
        import pool_cli
        import pool_reserve as pr
        # Record r1 (for s/a, job unit shoal-s-a-train) as just ended on GPU-small
        pr._record_ended({"id": "r1", "for": "s/a", "until": "job:train",
                          "devices": [{"uuid": "GPU-small"}], "jobs": ["shoal-s-a-train"]}, now=1000.0)
        self.make_proc(1001, "python3", "0::/user.slice/shoal-jobs.slice/shoal-s-a-train.service\n")
        self.make_proc(1002, "python3", "0::/user.slice/other.scope\n",
                       environ={"SHOAL_ID": "s", "SHOAL_SLUG": "b"})
        self.make_proc(1003, "python3", "0::/user.slice/other.scope\n",
                       environ={"SHOAL_ID": "s", "SHOAL_SLUG": "b"})
        self.make_proc(1004, "external-bin", "0::/system.slice/unrelated.service\n")
        self.make_proc(1005, "python3", "0::/user.slice/other.scope\n",
                       environ={"SHOAL_ID": "s", "SHOAL_SLUG": "a"})

        rec = {"id": "r2", "for": "s/a", "host": "host-a", "state": "waiting", "want": "gpu@GPU-small",
               "gpu_proc_waits": {}}
        pr._save({"r2": rec})
        picks = [{"kind": "device", "uuid": "GPU-small"}]
        told = []
        emitted = []

        def fake_tell(sid, slug, text, wake=False):
            told.append((sid, slug, text))

        def fake_emit(*a, **k):
            emitted.append((a, k))

        # Unattributed (1004, 20 GiB) and <= 1 GiB (1003, 512 MiB) never hold; unreadable card never holds
        with patch.object(pool_cli, "_tell_role", side_effect=fake_tell), patch.object(pr, "_emit", side_effect=fake_emit):
            why, exp = pr._gpu_proc_guard(rec, picks, {}, now=1010.0, proc=str(self.proc))
            self.assertEqual((why, exp), ("", []))
            why, exp = pr._gpu_proc_guard(rec, picks, {"GPU-small": [
                {"pid": 1003, "vram_mib": 512.0, "vendor": "nvidia"},
                {"pid": 1004, "vram_mib": 20480.0, "vendor": "nvidia"},
            ]}, now=1010.0, proc=str(self.proc))
            self.assertEqual((why, exp), ("", []))
            self.assertEqual(told, [])

            # A role's own processes never hold its own request, its just ended reservation's job included
            own = [{"pid": 1001, "vram_mib": 20480.0, "vendor": "nvidia"},
                   {"pid": 1005, "vram_mib": 4096.0, "vendor": "nvidia"}]
            self.assertEqual(pr._gpu_proc_guard(rec, picks, {"GPU-small": own}, now=1010.0, proc=str(self.proc)),
                             ("", []))
            rec["for"] = "s/c"

            # A process that ends while it is read holds nothing
            self.assertEqual(pr._gpu_proc_guard(rec, picks, {"GPU-small": [
                {"pid": 4242, "vram_mib": 20480.0, "vendor": "amd"}]}, now=1010.0, proc=str(self.proc)), ("", []))
            self.assertEqual(told, [])

            # The ended reservation's unit (1001, s/a) and another role's session (1002, s/b) both hold; told once each
            gpu_procs = {"GPU-small": [
                {"pid": 1001, "vram_mib": 20480.0, "vendor": "nvidia"},
                {"pid": 1002, "vram_mib": 4096.0, "vendor": "nvidia"},
            ]}
            why1, exp1 = pr._gpu_proc_guard(rec, picks, gpu_procs, now=1010.0, proc=str(self.proc))
            why2, exp2 = pr._gpu_proc_guard(rec, picks, gpu_procs, now=1040.0, proc=str(self.proc))
            self.assertIn("pid 1001", why1)
            self.assertIn("s/a", why1)
            self.assertIn("shoal-s-a-train", why1)
            self.assertIn("pid 1002", why1)
            self.assertIn("s/b", why1)
            self.assertEqual((exp1, exp2), ([], []))
            self.assertEqual([(t[0], t[1]) for t in told], [("s", "a"), ("s", "b")], "each owner told exactly once")

            # After 10 min (600 s), grant proceeds and reports the lingering processes
            why3, exp3 = pr._gpu_proc_guard(rec, picks, gpu_procs, now=1010.0 + pr.GPU_PROC_HOLD_S, proc=str(self.proc))
            self.assertEqual(why3, "")
            self.assertEqual(len(exp3), 2)
            self.assertIn("pid 1001", exp3[0])
            self.assertIn("pid 1002", exp3[1])

            # cmd_reserve prints and emits the lingering process note when granted after the 10 min hold
            a = argparse.Namespace(host="", resources="gpu@GPU-small", owner="s/a", until="1h", note="",
                                   timeout_min=1, json=False, no_event=False)
            granted = {"id": "r2", "host": "host-a", "for": "s/a", "until": "1h", "cpu": False,
                       "devices": [{"uuid": "GPU-small"}], "granted_with_procs": exp3}
            out = io.StringIO()
            with patch.object(pr, "reserve", return_value=granted), patch.object(pr, "_emit", side_effect=fake_emit), \
                    contextlib.redirect_stdout(out):
                rc = pr.cmd_reserve(a)
            self.assertEqual(rc, 0)
            self.assertIn("lingering GPU process still present", out.getvalue())
            self.assertIn("pid 1001", out.getvalue())
            self.assertIn("lingering GPU process still present", emitted[-1][0][2])

            # report() includes granted_with_procs for pool status
            pr._save({"r2": dict(granted, state="held")})
            rows = pr.report()
            self.assertEqual(rows[0]["granted_with_procs"], exp3)


if __name__ == "__main__":
    unittest.main()
