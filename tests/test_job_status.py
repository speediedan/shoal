"""`shoal job status` lists the jobs that run now and the recent ones, not every job the shoal ever recorded: one systemctl
call a host finds the running ones, and only the listed jobs on another host cost an ssh read each (measured 2026-12-17: 1,880
records, one ssh read after another, no answer in two minutes). systemd and ssh are never called."""

import selftest_env  # noqa: F401
import argparse
import datetime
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import jobs  # noqa: E402

SID = "statustest"


class Status(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-status-test-")
        t = self.tmp.name
        self.live, self.reads, self.listed = {"": set(), "far": set()}, [], []
        self.patches = [mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)),
                        mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(t, "state", sid)),
                        mock.patch.object(jobs, "_systemctl", lambda *a: self.units("", a)),
                        mock.patch.object(jobs, "_ssh", self.ssh),
                        mock.patch.object(jobs, "remote_state", self.remote_state),
                        mock.patch.object(jobs, "unit_state", lambda u: {"ActiveState": "inactive", "SubState": "dead"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def units(self, host, argv):
        self.listed.append(host)
        if self.live[host] is None:
            return subprocess.CompletedProcess([], 255, "", "no route")
        rows = "".join(f"{u}.service loaded active running bash -c one\ntwo shoal-words\n" for u in sorted(self.live[host]))
        return subprocess.CompletedProcess([], 0, rows, "")

    def ssh(self, host, script, timeout=60):
        self.assertIn("list-units", script)
        return self.units(host, script)

    def remote_state(self, host, unit, timeout=30):
        self.reads.append(unit)
        return {"ActiveState": "active" if unit in (self.live[host] or ()) else "inactive", "rc": "0"}

    def job(self, name, age_h, slug="tl", host="", unit=""):
        unit = unit or jobs.unit_name(SID, slug, name)
        started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=age_h)
        m = {"unit": unit, "slug": slug, "name": name, "cmd": ["true"], "rc_file": "/nonexistent",
             "started_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"), **({"host": host} if host else {})}
        path = jobs.paths(SID, unit)["meta"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text(json.dumps(m))
        return unit

    def status(self, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(jobs.cmd_status(argparse.Namespace(**{"sid": SID, "slug": "", "name": "", "hours": 6.0,
                                                                   "all": False, **kw})), 0)
        return out.getvalue()

    def test_old_ended_jobs_are_left_out_and_not_read(self):
        old, new = self.job("old", 30, host="far"), self.job("new", 1, host="far")
        out = self.status()
        self.assertIn(new, out)
        self.assertNotIn(old, out)
        self.assertEqual((self.reads, self.listed), ([new], ["far"]))
        self.assertIn("1 of 2 recorded jobs", out)

    def test_a_running_job_is_listed_however_old(self):
        here, far = self.job("here", 50), self.job("there", 40, host="far")
        moved = self.job("moved", 45, unit="shoal-othershoal-tl-moved")  # it came with a role from another shoal
        self.live = {"": {here, moved}, "far": {far}}
        out = self.status()
        self.assertTrue(out.index(here) < out.index(moved) < out.index(far), out)  # oldest start first
        self.assertNotIn("recorded jobs", out)

    def test_a_silent_host_is_named(self):
        old = self.job("old", 30, host="far")
        self.live["far"] = None
        out = self.status()
        self.assertIn("WARN far did not answer", out)
        self.assertNotIn(old, out)

    def test_name_hours_and_all_reach_old_jobs(self):
        old, older = self.job("old", 30), self.job("older", 90)
        for kw, want in (({"name": "older"}, [older]), ({"hours": 48.0}, [old]), ({"all": True}, [old, older])):
            out = self.status(**kw)
            self.assertEqual([u for u in (old, older) if f"{u}:" in out], want, kw)

    def test_slug(self):
        mine, other = self.job("a", 1), self.job("b", 1, slug="two")
        out = self.status(slug="two")
        self.assertIn(other, out)
        self.assertNotIn(mine, out)
        self.assertIn("no jobs recorded", self.status(slug="three"))


if __name__ == "__main__":
    unittest.main()
