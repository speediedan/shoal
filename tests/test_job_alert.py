"""Job alerts (`job run --alert-re/--stall-min/--stall-paths`): the scanner inside the unit (shoal/job_alert.py), the
unit wrapper that runs it beside the command, `job wait`'s JOB-ALERT verdict and its re-arm, a remote job's alerts in its
state read, and the watcher's wake for a role waiting on the job (shoal/ledger_watch.py). The cases follow a role's
planted cases for its own chain watch (a fault line, a pool out-of-memory retry, a stall, progress only under an output
dir, failure lines from before the job started). systemd is never called; every file lands in a scratch dir."""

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
import job_alert  # noqa: E402
import jobs  # noqa: E402
import ledger_watch  # noqa: E402

SID, SLUG, NAME = "alerttest", "tl", "chain"
UNIT = jobs.unit_name(SID, SLUG, NAME)
ACTIVE = {"LoadState": "loaded", "ActiveState": "active", "Result": "success"}
GONE = {"LoadState": "not-found", "ActiveState": "inactive", "Result": "success"}
FAULT_RE = r"POOL-OOM|POOL-FAIL|HIP error|illegal memory access|Traceback"


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-alert-test-")
        self.t = self.tmp.name
        self.log = os.path.join(self.t, "job.log")
        self.alert = os.path.join(self.t, "job.alert")
        Path(self.log).write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def append(self, text):
        with open(self.log, "a") as fh:
            fh.write(text)


class ScannerTicks(Scratch):
    """The scanner's state machine, driven tick by tick with explicit times."""

    def scanner(self, **spec):
        return job_alert.Scanner(self.log, self.alert, spec, start=1000.0)

    def test_fault_line_raises_one_match_alert_with_first_line_and_count(self):
        sc = self.scanner(re=FAULT_RE)
        self.append("step 1\nRuntimeError: HIP error: an illegal memory access was encountered\nTraceback (x)\n")
        out = sc.tick(1010.0)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["kind"], "match")
        self.assertEqual(out[0]["count"], 2)
        self.assertIn("HIP error", out[0]["line"])
        self.assertEqual(out[0]["n"], 1)
        self.assertEqual(sc.tick(1020.0), [])  # nothing new, nothing raised

    def test_pool_oom_retry_while_the_chain_runs_on(self):
        sc = self.scanner(re=FAULT_RE)
        self.append("POOL-OOM fit33 on GPU-0: queued again with its retry command\n")
        self.assertEqual([x["kind"] for x in sc.tick(1010.0)], ["match"])
        self.append("fit34 step 100\n")
        self.assertEqual(sc.tick(1020.0), [])
        self.append("POOL-FAIL fit35\n")
        self.assertEqual([x["n"] for x in sc.tick(1030.0)], [2])
        self.assertEqual([x["n"] for x in jobs.read_alerts(self.alert)], [1, 2])

    def test_lines_from_before_the_job_started_do_not_count(self):
        self.append("POOL-FAIL fit33 old\nTraceback old\n")
        sc = self.scanner(re=FAULT_RE)
        self.append("step 1\n")
        self.assertEqual(sc.tick(1010.0), [])

    def test_a_partial_line_waits_for_its_end(self):
        sc = self.scanner(re=r"HIP error: illegal")
        self.append("RuntimeError: HIP err")
        self.assertEqual(sc.tick(1010.0), [])
        self.append("or: illegal access\n")
        self.assertEqual(len(sc.tick(1020.0)), 1)

    def test_a_truncated_log_is_read_again_from_its_start(self):
        self.append("x" * 100 + "\n")
        sc = self.scanner(re="FATAL")
        Path(self.log).write_text("FATAL now\n")
        self.assertEqual(len(sc.tick(1010.0)), 1)

    def test_stall_fires_once_per_quiet_spell_and_rearms_on_writing(self):
        sc = self.scanner(stall_min=1)
        self.assertEqual(sc.tick(1030.0), [])
        out = sc.tick(1061.0)
        self.assertEqual([x["kind"] for x in out], ["stall"])
        self.assertEqual(sc.tick(1200.0), [])  # still the same quiet spell
        self.append("step\n")
        self.assertEqual(sc.tick(1210.0), [])  # writing resumed: re-armed
        self.assertEqual([x["kind"] for x in sc.tick(1271.0)], ["stall"])

    def test_resumed_writing_is_noted_and_is_no_alert(self):
        sc = self.scanner(stall_min=1)
        sc.tick(1061.0)
        self.append("step\n")
        sc.tick(1070.0)
        sc.tick(1100.0)
        recs = jobs.read_alerts(self.alert)
        self.assertEqual([(x["n"], x["kind"]) for x in recs], [(1, "stall"), (1, "resumed")], "noted once")
        with mock.patch.object(jobs, "alert_seen", return_value=0):
            self.assertEqual([x["kind"] for x in jobs.new_alerts("s", "u", {}, recs)], ["stall"])
        line = jobs._status_alerts({"alert": {"stall_min": 1}}, recs)
        self.assertIn("alerts: 1 (", line)
        self.assertIn("writing again since", line)
        self.assertEqual([x["n"] for x in sc.tick(1131.0)], [2], "the number goes on from the last alert")

    def test_progress_only_under_a_stall_path_is_not_a_stall(self):
        out = os.path.join(self.t, "out")
        os.makedirs(os.path.join(out, "fit33"))
        sc = job_alert.Scanner(self.log, self.alert, {"stall_min": 1, "stall_paths": [out], "walk_s": 1},
                               start=time.time())
        now = time.time()
        for i in range(4):  # a file written under the output dir each 30 s of scanner time, log silent
            f = os.path.join(out, "fit33", f"ckpt{i}")
            Path(f).write_text("x")
            os.utime(f, (now + 30 * i, now + 30 * i))
            self.assertEqual(sc.tick(now + 30 * i + 1), [], f"tick {i}")
        self.assertEqual([x["kind"] for x in sc.tick(now + 90 + 61)], ["stall"])

    def test_no_stall_clock_while_a_placed_job_queues_for_its_lease(self):
        gate = os.path.join(self.t, "granted")
        sc = self.scanner(stall_min=1, gate=gate)
        self.assertEqual(sc.tick(1100.0), [])
        self.assertEqual(sc.tick(1500.0), [])  # queued an age: still no stall
        Path(gate).write_text("2026-12-04T00:00:00Z\n")
        self.assertEqual(sc.tick(1530.0), [])
        self.assertEqual([x["kind"] for x in sc.tick(1561.0)], ["stall"])

    def test_no_stall_option_means_no_stall_alert(self):
        sc = self.scanner(re="FATAL")
        self.assertEqual(sc.tick(100000.0), [])

    def test_a_restarted_scanner_numbers_on_from_the_file(self):
        Path(self.alert).write_text(json.dumps({"n": 1, "kind": "match"}) + "\n")
        sc = self.scanner(re="FATAL")
        self.append("FATAL\n")
        self.assertEqual(sc.tick(1010.0)[0]["n"], 2)


class AlertSpec(unittest.TestCase):
    def spec(self, **kw):
        a = argparse.Namespace(alert_re=kw.get("re", ""), stall_min=kw.get("stall"), stall_paths=kw.get("paths"))
        return jobs.alert_spec(a)

    def test_none_given_is_no_alert(self):
        self.assertEqual(self.spec(), ({}, ""))

    def test_paths_split_on_colons_and_repeat(self):
        spec, why = self.spec(stall=30, paths=["/a:/b", "/c"])
        self.assertEqual(why, "")
        self.assertEqual(spec, {"re": "", "stall_min": 30.0, "stall_paths": ["/a", "/b", "/c"]})

    def test_refusals(self):
        self.assertIn("regular expression", self.spec(re="(unclosed")[1])
        self.assertIn("positive", self.spec(stall=0)[1])
        self.assertIn("needs --stall-min", self.spec(paths=["/a"])[1])
        self.assertIn("needs --stall-min", self.spec(re="x", paths=["/a"])[1])


class Wrapper(Scratch):
    """The unit's bash -c script run as systemd would (bash -c SCRIPT shoal-job CMD...), with the real scanner."""

    def run_wrapped(self, cmd, spec, scanner=job_alert.__file__):
        rc_path = os.path.join(self.t, "rc")
        spec_path = os.path.join(self.t, "spec.json")
        Path(spec_path).write_text(json.dumps(spec))
        script = jobs.wrapper_script(rc_path, {"py": scanner, "log": self.log, "file": self.alert, "spec": spec_path})
        with open(self.log, "a") as out:
            r = subprocess.run(["/bin/bash", "-c", script, "shoal-job", "/bin/bash", "-c", cmd],
                               stdout=out, stderr=subprocess.STDOUT, timeout=60)
        return r.returncode, Path(rc_path).read_text().strip()

    def test_a_fault_line_is_recorded_while_the_command_runs_and_its_exit_code_is_kept(self):
        rc, rc_file = self.run_wrapped("echo step; sleep 0.5; echo 'HIP error: illegal memory access'; sleep 1; exit 3",
                                       {"re": FAULT_RE, "poll_s": 0.1})
        self.assertEqual((rc, rc_file), (3, "3"))
        recs = jobs.read_alerts(self.alert)
        self.assertEqual([x["kind"] for x in recs], ["match"])
        self.assertIn("HIP error", recs[0]["line"])

    def test_a_fault_in_the_job_s_last_second_is_still_recorded_before_the_exit_code(self):
        """Found end to end: with a 10 s poll, a line printed in a job's final seconds was never scanned."""
        start = time.time()
        # 3 s: a scanner stopped before it has started reads nothing (0.3 s failed 2 runs of 8 at a load of 30)
        rc, rc_file = self.run_wrapped("sleep 3; printf 'POOL-OOM fit33 (no newline)'; exit 1",
                                       {"re": FAULT_RE, "poll_s": 30})
        self.assertEqual((rc, rc_file), (1, "1"))
        self.assertLess(time.time() - start, 10)  # the wrapper waited for the scanner's last read, not a poll
        recs = jobs.read_alerts(self.alert)
        self.assertEqual([x["kind"] for x in recs], ["match"])
        self.assertIn("POOL-OOM fit33", recs[0]["line"])

    def test_a_silent_command_raises_a_stall(self):
        rc, _ = self.run_wrapped("sleep 2", {"stall_min": 0.01, "poll_s": 0.1})
        self.assertEqual(rc, 0)
        self.assertEqual([x["kind"] for x in jobs.read_alerts(self.alert)], ["stall"])

    def test_a_broken_scanner_never_touches_the_command(self):
        rc, rc_file = self.run_wrapped("echo ok; exit 0", {"re": "x"}, scanner=os.path.join(self.t, "missing.py"))
        self.assertEqual((rc, rc_file), (0, "0"))

    def test_the_scanner_ends_with_the_command(self):
        marker = os.path.join(self.t, "scanner-pid")
        rc_path = os.path.join(self.t, "rc")
        spec_path = os.path.join(self.t, "spec.json")
        Path(spec_path).write_text(json.dumps({"re": "x", "poll_s": 0.1}))
        script = jobs.wrapper_script(rc_path, {"py": job_alert.__file__, "log": self.log, "file": self.alert,
                                               "spec": spec_path})
        script = script.replace('"$@"; rc=$?;', f'echo "$s" > {marker}; "$@"; rc=$?;')
        subprocess.run(["/bin/bash", "-c", script, "shoal-job", "true"], timeout=30)
        pid = int(Path(marker).read_text())
        for _ in range(50):
            if not os.path.exists(f"/proc/{pid}") or "zombie" in Path(f"/proc/{pid}/status").read_text().lower():
                break
            time.sleep(0.1)
        else:
            self.fail("scanner still running after its command ended")

    def test_no_alert_options_keep_the_plain_wrapper(self):
        self.assertEqual(jobs.wrapper_script("/x/rc"), '"$@"; rc=$?; echo "$rc" > /x/rc; exit "$rc"')
        self.assertNotIn("${", jobs.wrapper_script("/x/rc", {"py": "/p", "log": "/l", "file": "/f", "spec": "/s"}))


class Base(unittest.TestCase):
    """Scratch data and state dirs for the jobs module, as in test_job_host_paths."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-alert-wait-")
        t = self.tmp.name
        self.home = os.path.join(t, "home")
        os.makedirs(self.home)
        self.patches = [mock.patch.object(jobs, "data_dir", lambda sid: os.path.join(t, "data", sid)),
                        mock.patch.object(jobs, "state_dir", lambda sid: os.path.join(t, "state", sid)),
                        mock.patch.object(jobs, "_emit", lambda *a, **k: None),
                        mock.patch.dict(os.environ, {"HOME": self.home,
                                                     "SHOAL_CONFIG": os.path.join(t, "none.toml")})]
        for p in self.patches:
            p.start()
        self.p = jobs.paths(SID, UNIT)
        os.makedirs(self.p["sdir"], exist_ok=True)
        os.makedirs(self.p["jdir"], exist_ok=True)
        Path(self.p["log"]).write_text("step\n")
        self.meta = {"unit": UNIT, "shoal": SID, "slug": SLUG, "name": NAME, "cmd": ["x"],
                     "started_utc": "2026-12-04T10:00:00Z", "log": self.p["log"], "rc_file": self.p["rc"],
                     "alert": {"re": FAULT_RE, "stall_min": 0, "stall_paths": []}}
        self.save_meta()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def save_meta(self):
        Path(self.p["meta"]).write_text(json.dumps(self.meta))

    def add_alert(self, n, kind="match", line="HIP error: illegal memory access"):
        with open(self.p["alert"], "a") as fh:
            fh.write(json.dumps({"n": n, "ts": "2026-12-04T10:05:00Z", "kind": kind, "count": 1, "line": line,
                                 "idle_min": 31.0}) + "\n")

    def wait(self, states):
        a = argparse.Namespace(sid=SID, slug=SLUG, name=NAME, unit="", poll=0, tail=5, timeout_min=0)
        with mock.patch.object(jobs, "unit_state", side_effect=list(states)), \
                mock.patch.object(jobs, "pressure_of", return_value={}), \
                mock.patch.object(jobs, "yield_for_rescan", return_value=False), \
                redirect_stdout(io.StringIO()) as out:
            rc = jobs.cmd_wait(a)
        return rc, out.getvalue()


class WaitAlerts(Base):
    def test_a_new_alert_returns_job_alert_while_the_job_runs(self):
        self.add_alert(1)
        rc, out = self.wait([ACTIVE])
        self.assertEqual(rc, jobs.ALERT_RC)
        self.assertIn(f"JOB-ALERT {UNIT}", out)
        self.assertIn("still running", out)
        self.assertIn("HIP error", out)
        self.assertNotIn("JOB-VERDICT", out)

    def test_a_rearmed_wait_continues_after_the_reported_alert(self):
        self.add_alert(1)
        self.assertEqual(self.wait([ACTIVE])[0], jobs.ALERT_RC)
        Path(self.p["rc"]).write_text("0\n")
        rc, out = self.wait([ACTIVE, ACTIVE, GONE])
        self.assertEqual(rc, 0)
        self.assertNotIn("JOB-ALERT", out)
        self.assertIn("result=success", out)

    def test_a_second_alert_after_the_rearm_is_reported(self):
        self.add_alert(1)
        self.wait([ACTIVE])
        self.add_alert(2, kind="stall")
        rc, out = self.wait([ACTIVE])
        self.assertEqual(rc, jobs.ALERT_RC)
        self.assertIn("stall: nothing written", out)

    def test_a_new_run_of_the_same_name_resets_what_was_reported(self):
        self.add_alert(1)
        self.wait([ACTIVE])
        self.meta["started_utc"] = "2026-12-04T11:00:00Z"
        self.save_meta()
        self.assertEqual(self.wait([ACTIVE])[0], jobs.ALERT_RC)

    def test_alerts_nobody_reported_are_noted_beside_the_verdict(self):
        self.add_alert(1)
        Path(self.p["rc"]).write_text("1\n")
        rc, out = self.wait([GONE])
        self.assertEqual(rc, 1)
        self.assertIn("result=failed", out)
        self.assertIn("not reported before it ended: 1", out)

    def test_a_job_run_without_alert_options_never_alerts(self):
        del self.meta["alert"]
        self.save_meta()
        self.add_alert(1)  # a stray file from an earlier run with alerts
        Path(self.p["rc"]).write_text("0\n")
        rc, out = self.wait([ACTIVE, GONE])
        self.assertEqual(rc, 0)
        self.assertNotIn("JOB-ALERT", out)


class RemoteAlerts(Base):
    def test_remote_state_carries_the_newest_alert_records(self):
        recs = "\n".join(json.dumps({"n": i, "kind": "match", "line": f"l{i}"}) for i in (7, 8)) + "\n"
        stdout = ("LoadState=loaded\nActiveState=active\n---\n\n---\n\n---\n\n---\nboot\n---\n\n---\n/cg\n---\n\n---\n\n---\n"
                  + recs)
        with mock.patch.object(jobs, "_ssh", return_value=subprocess.CompletedProcess([], 0, stdout, "")):
            st = jobs.remote_state("otherhost", UNIT)
        self.assertEqual(st["ActiveState"], "active")
        self.assertEqual([x["n"] for x in st["alerts"]], [7, 8])

    def test_remote_wait_reports_new_alerts_counting_those_past_the_tail(self):
        self.meta["host"] = "otherhost"
        self.save_meta()
        jobs.mark_alert_seen(SID, UNIT, self.meta["started_utc"], 1)
        st = {"ActiveState": "active", "LoadState": "loaded", "alerts": [{"n": 6, "kind": "match", "line": "POOL-OOM"}]}
        a = argparse.Namespace(sid=SID, slug=SLUG, name=NAME, unit="", poll=0, tail=5, timeout_min=0)
        with mock.patch.object(jobs, "remote_state", return_value=st), \
                mock.patch.object(jobs, "yield_for_rescan", return_value=False), \
                redirect_stdout(io.StringIO()) as out:
            rc = jobs.cmd_wait(a)
        self.assertEqual(rc, jobs.ALERT_RC)
        self.assertIn("on otherhost (5 new", out.getvalue())
        self.assertEqual(jobs.alert_seen(SID, UNIT, self.meta["started_utc"]), 6)

    def test_remote_start_stages_the_scanner_and_its_spec(self):
        a = argparse.Namespace(sid=SID, slug=SLUG, name=NAME, on="otherhost", cwd="/w", env=[], dry_run=True,
                               memory_high="", memory_max="", job_slice={"high": "", "max": ""},
                               alert={"re": "HIP", "stall_min": 5.0, "stall_paths": []}, placed=True)
        with mock.patch.object(jobs, "remote_state", return_value={}), redirect_stdout(io.StringIO()) as out:
            rc = jobs._run_remote(a, ["train"], UNIT, self.p)
        s = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn(f"{UNIT}.alert.py", s)
        self.assertIn(f"python3 {jobs.remote_paths(UNIT)['alert_py']}", s.replace("'", "").replace('"', ""))
        import base64
        spec_b64 = s.split(f"{UNIT}.alert-spec")[0].rsplit("echo ", 1)[1].split(" |")[0]
        spec = json.loads(base64.b64decode(spec_b64))
        self.assertEqual(spec["re"], "HIP")
        self.assertEqual(spec["gate"], jobs.remote_paths(UNIT)["granted"])
        src_b64 = s.split(f"{UNIT}.alert.py")[0].rsplit("echo ", 1)[1].split(" |")[0]
        self.assertEqual(base64.b64decode(src_b64), Path(jobs.SCANNER).read_bytes())


class WatcherWakes(Base):
    TARGET = f"job:{NAME}"

    def setUp(self):
        super().setUp()
        ledger_watch._ALERTS_SEEN.clear()

    def wakes(self):
        return ledger_watch.job_alert_wakes(SID, SLUG, self.TARGET, "research-proto")

    def test_second_tick_wakes_the_waiting_role(self):
        self.add_alert(1)
        self.assertEqual(self.wakes(), [])  # the session's own waiter goes first
        w = self.wakes()
        self.assertEqual(len(w), 1)
        key, text = w[0]
        self.assertTrue(key.startswith(f"jobalert:{UNIT}@"))
        self.assertIn("JOB-ALERT job:chain", text)
        self.assertIn("still running", text)

    def test_an_alert_the_role_s_own_waiter_reported_is_no_wake(self):
        self.add_alert(1)
        self.assertEqual(self.wakes(), [])
        self.assertEqual(self.wait([ACTIVE])[0], jobs.ALERT_RC)
        self.assertEqual(self.wakes(), [])

    def test_a_delivered_wake_marks_the_alerts_reported_for_the_rearmed_wait(self):
        self.add_alert(1)
        self.wakes()
        key, _ = self.wakes()[0]
        ledger_watch.mark_alert_wakes(SID, ["msg123", key])
        self.assertEqual(jobs.alert_seen(SID, UNIT, self.meta["started_utc"]), 1)
        self.assertEqual(self.wakes(), [])
        Path(self.p["rc"]).write_text("0\n")
        rc, out = self.wait([ACTIVE, GONE])
        self.assertNotIn("JOB-ALERT", out)

    def test_a_new_alert_on_every_tick_does_not_restart_the_grace(self):
        self.add_alert(1)
        self.assertEqual(self.wakes(), [])
        self.add_alert(2)
        w = self.wakes()
        self.assertEqual(len(w), 1)
        self.assertTrue(w[0][0].endswith("#2"))
        self.assertIn("2 new", w[0][1])
        ledger_watch.mark_alert_wakes(SID, [w[0][0]])
        self.assertEqual(jobs.alert_seen(SID, UNIT, self.meta["started_utc"]), 2)
        self.add_alert(3)
        self.assertEqual(self.wakes(), [])  # after a report, the session's own waiter goes first again
        self.add_alert(4)
        self.assertEqual(len(self.wakes()), 1)

    def test_the_grace_holds_when_the_oldest_alert_leaves_the_tail_read_from_another_host(self):
        with mock.patch.object(jobs, "job_alerts", side_effect=[[{"n": n, "kind": "match", "line": "x"} for n in r]
                                                                for r in ((1, 2, 3), (2, 3, 4))]):
            self.assertEqual(self.wakes(), [])
            self.assertEqual(len(self.wakes()), 1)

    def test_no_alert_options_no_wake(self):
        del self.meta["alert"]
        self.save_meta()
        self.add_alert(1)
        self.wakes()
        self.assertEqual(self.wakes(), [])


class OwnJobAlertWakes(Base):
    """An alert of a running job that the role's wait does not name (ledger_watch.own_job_alert_wakes)."""
    AT = 1796378700.0  # 2026-12-04T10:05:00Z, the time add_alert writes

    def view(self, wrote="2026-12-04T10:00:00Z", state="waiting", idle=False):
        v = mock.Mock()
        v.ledger.sid = SID
        v.ledger.events.return_value = [{"by": SLUG, "ts": wrote}, {"by": "other", "ts": "2026-12-04T10:30:00Z"}]
        v.role_state.return_value, v.is_idle.return_value = {"state": state}, idle
        return v

    def wakes(self, target="job:other-job", after=360, unit_state="active", **kw):
        with mock.patch.object(jobs, "unit_state", return_value={"ActiveState": unit_state}):
            return ledger_watch.own_job_alert_wakes(self.view(**kw), SLUG, target, self.AT + after)

    def test_the_time_used_here_is_the_alert_s(self):
        self.assertEqual(ledger_watch.utc_at(self.AT), "2026-12-04T10:05:00Z")

    def test_a_stall_beside_the_waited_job_wakes_after_the_grace_and_once(self):
        self.add_alert(1, kind="stall")
        self.assertEqual(self.wakes(after=200), [])
        (key, text), = self.wakes()
        self.assertTrue(key.startswith(f"jobalert:{UNIT}@") and key.endswith("#1"))
        self.assertIn("JOB-ALERT job:chain", text)
        self.assertIn("your wait on job:other-job does not cover it", text)
        ledger_watch.mark_alert_wakes(SID, [key])
        self.assertEqual(self.wakes(), [])
        self.add_alert(2)
        self.assertTrue(self.wakes()[0][0].endswith("#2"))

    def test_an_idle_role_is_told_too_and_a_working_one_is_not(self):
        self.add_alert(1)
        self.assertIn("your sleep status does not cover it", self.wakes(target="", state="idle", idle=True)[0][1])
        self.assertEqual(self.wakes(state="active"), [])

    def test_no_wake_for_the_waited_job_a_write_since_an_ended_or_a_stopped_job(self):
        self.add_alert(1)
        self.assertEqual(self.wakes(target=f"job:{NAME}"), [])
        self.assertEqual(self.wakes(target=f"job:{UNIT}.service"), [])
        self.assertEqual(self.wakes(wrote="2026-12-04T10:06:00Z"), [])
        self.assertEqual(self.wakes(unit_state="inactive"), [])
        Path(self.p["rc"]).write_text("0\n")
        self.assertEqual(self.wakes(), [])

    def test_no_wake_without_alert_options_or_for_another_role_s_job(self):
        self.add_alert(1)
        self.meta["slug"] = SLUG + "-e"  # `<slug>-` may begin another role's slug
        self.save_meta()
        self.assertEqual(self.wakes(), [])
        self.meta["slug"] = SLUG
        self.save_meta()
        self.assertEqual(len(self.wakes()), 1)
        del self.meta["alert"]
        self.save_meta()
        self.assertEqual(self.wakes(), [])

    def test_a_job_on_another_host_is_read_there_and_an_ended_one_is_not_asked(self):
        self.meta["host"] = "otherhost"
        self.save_meta()
        os.utime(self.p["meta"], (self.AT - 600, self.AT - 600))
        st = {"ActiveState": "active", "alerts": [{"n": 1, "ts": "2026-12-04T10:05:00Z", "kind": "stall", "idle_min": 20.0}]}
        with mock.patch.object(jobs, "remote_ends", return_value={}), \
                mock.patch.object(jobs, "remote_state_cached", return_value=st) as read:
            self.assertIn("job:chain on otherhost", self.wakes()[0][1])
        with mock.patch.object(jobs, "remote_ends", return_value={UNIT: (self.AT + 60, "0")}), \
                mock.patch.object(jobs, "remote_state_cached", return_value=st) as read:
            self.assertEqual(self.wakes(), [])
            read.assert_not_called()

    def test_the_watcher_wakes_the_role_for_it(self):
        import state
        from ledger import Ledger, View
        self.add_alert(1, kind="stall")
        led = Ledger(SID, root=os.path.join(self.tmp.name, "ledgers"), sync=False)
        os.makedirs(led.ldir, exist_ok=True)
        Path(led.writer_path(SLUG)).write_text(json.dumps({"ts": "2026-12-04T10:00:00Z", "by": SLUG, "type": "state",
                                                           "id": "aaaaaaaaaa", "state": "waiting"}) + "\n")
        v = View(led)
        spec = mock.Mock(features={"waittargets": True, "workwake": True})
        wait = {"target": "time:2099-01-01T00:00:00Z", "sub": "research-proto", "since_utc": "2026-12-04T10:00:00Z"}
        with mock.patch.object(state, "read_wait", return_value=wait), \
                mock.patch.object(ledger_watch, "_wake_requests", return_value=[]), \
                mock.patch.object(jobs, "unit_state", return_value={"ActiveState": "active"}):
            out = ledger_watch.actionable(v, SLUG, None, spec, False)
        self.assertEqual([k.split(":")[0] for k, _ in out], ["jobalert"])


class OwnJobEndWakes(Base):
    """A role's own job that ended while its wait names another one (ledger_watch.own_job_end_wakes)."""

    class View:
        def __init__(self, events=(), state="waiting", idle=False, peers=()):
            self.ledger = mock.Mock(sid=SID)
            self.ledger.events.return_value = list(events)
            self._state, self._idle = {"state": state}, idle
            self.states = {SLUG: self._state, "other": {"state": "active"}, **{p: {"state": "waiting"} for p in peers}}
            self._peers = peers

        def role_state(self, slug):
            return self._state

        def is_idle(self, slug):
            return self._idle

        def wait_holders(self, slug):
            return [SLUG] if slug in self._peers else []

    def ended(self, rc=1, ago=600, name=NAME, slug=SLUG, host=""):
        """Record a job of `slug` that ended `ago` seconds before self.now; on `host`, only its record is here."""
        unit = jobs.unit_name(SID, slug, name)
        p = jobs.paths(SID, unit)
        os.makedirs(p["sdir"], exist_ok=True)
        Path(p["meta"]).write_text(json.dumps({"unit": unit, "slug": slug, "name": name, "log": "/x.log",
                                               "started_utc": "2026-12-17T11:04:48Z", "host": host}))
        self.now = time.time()
        if host:
            self.away[unit] = (self.now - ago, str(rc))
            return
        Path(p["rc"]).write_text(f"{rc}\n")
        os.utime(p["rc"], (self.now - ago, self.now - ago))

    def setUp(self):
        super().setUp()
        self.away, self.reads = {}, []
        ledger_watch._REMOTE_OVER.clear()

        def ends(host, prefix, window_s, **kw):
            self.reads.append((host, prefix))
            return dict(self.away)
        p = mock.patch.object(jobs, "remote_ends", side_effect=ends)
        p.start()
        self.addCleanup(p.stop)
        self.far = []
        p = mock.patch.object(jobs, "far_ended", side_effect=lambda sid, window_s, **kw: [dict(x) for x in self.far])
        p.start()
        self.addCleanup(p.stop)

    def wakes(self, target="job:other", **kw):
        return ledger_watch.own_job_end_wakes(self.View(**kw), SLUG, target, now=self.now)

    @staticmethod
    def wrote(ts, by=SLUG):
        return [{"by": by, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))}]

    def test_a_failed_job_beside_the_waited_one_wakes_the_role(self):
        self.ended()
        w = self.wakes(events=self.wrote(self.now - 1200))
        self.assertEqual([k for k, _ in w], [f"jobfail:{UNIT}@2026-12-17T11:04:48Z"])
        self.assertIn("JOB-FAILED job:chain (exit 1", w[0][1])
        self.assertIn("your wait on job:other does not cover it", w[0][1])

    def test_an_idle_role_is_woken_too_and_a_working_one_is_not(self):
        self.ended()
        self.assertEqual(len(self.wakes(target="", state="active", idle=True)), 1)
        self.assertEqual(self.wakes(state="active"), [])

    def test_the_session_s_own_waiter_goes_first(self):
        self.ended(ago=60)
        self.assertEqual(self.wakes(), [])

    def test_a_write_by_the_role_since_then_ends_it_and_one_by_another_does_not(self):
        self.ended()
        self.assertEqual(self.wakes(events=self.wrote(self.now - 300)), [])
        self.assertEqual(len(self.wakes(events=self.wrote(self.now - 300, by="peer"))), 1)

    def test_success_the_waited_job_and_old_history_are_no_wake(self):
        self.ended(rc=0)
        self.assertEqual(self.wakes(), [])
        self.ended()
        self.assertEqual(self.wakes(target=f"job:{NAME}"), [])
        self.assertEqual(self.wakes(target=f"job:{UNIT}.service"), [])
        self.ended(ago=7 * 3600)
        self.assertEqual(self.wakes(), [])

    def test_a_job_of_a_role_whose_slug_begins_with_this_one_is_not_this_role_s(self):
        self.ended(slug=f"{SLUG}-data", name="x")
        self.assertEqual(self.wakes(), [])

    def test_a_good_end_wakes_the_role_only_while_a_peer_waits_on_it_and_after_the_longer_grace(self):
        self.ended(rc=0, ago=900)
        self.assertEqual(self.wakes(), [])
        w = self.wakes(peers=("wsl",))
        self.assertEqual([k for k, _ in w], [f"jobend:{UNIT}@2026-12-17T11:04:48Z"])
        self.assertIn("JOB-ENDED job:chain (exit 0", w[0][1])
        self.assertIn("wsl waits on you", w[0][1])
        self.assertEqual(self.wakes(peers=("wsl",), target=f"job:{NAME}"), [])
        self.assertEqual(self.wakes(peers=("wsl",), events=self.wrote(self.now - 600)), [])
        self.ended(rc=0, ago=400)
        self.assertEqual(self.wakes(peers=("wsl",)), [])

    def notes(self, delivered=(), target="job:other"):
        with mock.patch("state.read_wait", return_value={"target": target}):
            return ledger_watch.own_job_fail_notes(self.View(state="active"), SLUG, set(delivered), now=self.now)

    def test_a_failure_during_a_turn_is_noted_for_it(self):
        self.ended(rc=1, ago=150)
        (run, end, text), = self.notes()
        self.assertEqual(run, f"{UNIT}@2026-12-17T11:04:48Z")
        self.assertIn(f"job:{NAME} (exit 1, ended {end[11:16]}Z; log /x.log)", text)
        self.assertEqual(self.wakes(state="active"), [], "no wake in the middle of a turn")
        self.assertEqual(self.notes(delivered=[f"jobfail:{run}"]), [], "a wake told it")
        self.assertEqual(self.notes(target=f"job:{NAME}"), [], "the wait's own job is the wait's news")
        for rc, ago in ((0, 150), (1, 60), (1, 1900), ("", 150)):
            with self.subTest(rc=rc, ago=ago):
                self.ended(rc=rc, ago=ago)
                self.assertEqual(self.notes(), [])
        os.remove(self.p["rc"])  # started again under its name
        self.assertEqual(self.notes(), [])
        self.ended(rc=3, ago=150, host="far")
        self.assertIn(" on far; log", self.notes()[0][2])

    def test_a_job_on_another_host_counts_and_is_not_asked_about_once_over(self):
        self.ended(rc=0, ago=900, host="farhost")
        w = self.wakes(peers=("wsl",))
        self.assertEqual(len(w), 1)
        self.assertIn(" on farhost; log", w[0][1])
        self.assertEqual(self.reads, [("farhost", jobs.unit_name(SID, SLUG, ""))])
        self.ended(rc=2, ago=600, host="farhost")
        self.assertIn("JOB-FAILED job:chain (exit 2", self.wakes()[0][1])
        self.ended(rc=2, ago=7 * 3600, host="farhost")
        self.assertEqual(self.wakes(), [])
        n = len(self.reads)
        self.assertEqual(self.wakes(), [])
        self.assertEqual(len(self.reads), n)

    def test_a_remote_job_still_running_stopped_or_of_an_earlier_run_is_no_wake(self):
        self.ended(host="farhost")
        self.away.clear()
        self.assertEqual(self.wakes(), [])
        self.ended(rc="", host="farhost")
        self.assertEqual(self.wakes(), [])
        self.away[UNIT] = (1766000000.0 - 86400 * 365, "1")
        self.assertEqual(self.wakes(), [])
        self.assertEqual(ledger_watch._REMOTE_OVER, set())


    def test_a_job_the_role_started_on_another_host_by_its_own_job_run_counts_without_a_record_here(self):
        self.now = time.time()
        row = {"unit": UNIT, "slug": SLUG, "name": NAME, "log": "/far.log", "started_utc": "2026-12-17T11:04:48Z",
               "end": self.now - 600, "rc": "1", "host": "farhost"}
        self.far = [row, dict(row, unit=f"{UNIT}-x", slug=f"{SLUG}-data"), dict(row, unit=f"{UNIT}-ok", rc="0", end=self.now - 550),
                    dict(row, unit=f"{UNIT}-new", end=self.now - 60), dict(row, unit=f"{UNIT}-old", end=self.now - 7 * 3600)]
        (key, text), = self.wakes()
        self.assertEqual(key, f"jobfail:{UNIT}@2026-12-17T11:04:48Z")
        self.assertIn("JOB-FAILED job:chain (exit 1", text)
        self.assertIn(" on farhost; log /far.log", text)
        self.assertEqual(self.wakes(target=f"job:{NAME}"), [], "the wait's own job is the wait's news")
        self.assertEqual(self.wakes(events=self.wrote(self.now - 300)), [])
        self.assertEqual([k[:7] for k, _ in self.wakes(peers=("wsl",))], ["jobfail"], "a good end waits its longer grace")
        self.far = [dict(row, end=self.now - 150)]
        self.assertIn(" on farhost; log", self.notes()[0][2])


class FarEnded(Base):
    """jobs.own_ended (`job ended`, on the host that ran the jobs) and jobs.far_ended, its reader on the others."""

    def record(self, name, rc="1", ago=60, slug=SLUG, sid=SID, **meta):
        unit = jobs.unit_name(sid, slug, name)
        p = jobs.paths(sid, unit)
        os.makedirs(p["sdir"], exist_ok=True)
        Path(p["meta"]).write_text(json.dumps({"unit": unit, "slug": slug, "name": name, "log": "/x.log",
                                               "started_utc": "2026-12-17T11:04:48Z", **meta}))
        if rc is not None:
            Path(p["rc"]).write_text(f"{rc}\n")
            os.utime(p["rc"], (time.time() - ago, time.time() - ago))
        return unit

    def test_own_ended_lists_what_ended_here_lately(self):
        a, b = self.record("a", ago=90), self.record("b", rc="0", slug="other")
        self.record("running", rc=None)
        self.record("old", ago=7200)
        self.record("away", host="farhost")
        got = jobs.own_ended(SID, 3600)
        self.assertEqual([(x["unit"], x["slug"], x["rc"]) for x in got], [(a, SLUG, "1"), (b, "other", "0")])
        self.assertEqual(got[0]["log"], "/x.log")
        self.assertEqual(jobs.own_ended("nosuch", 3600), [])

    def far(self, answers):
        """far_ended with each ssh call answered by the next of `answers` (a list: rows; else that exit code)."""
        def run(argv, **kw):
            self.calls.append(argv[-1])
            x = answers.pop(0)
            return subprocess.CompletedProcess(argv, x if isinstance(x, int) else 0, "" if isinstance(x, int) else json.dumps(x), "")
        with mock.patch("pool_cli.pool_names", return_value=["farhost", jobs.config.server(), "noroute"]), \
                mock.patch("routes.route", side_effect=lambda h: {"ssh": h} if h != "noroute" else None), \
                mock.patch("routes.ssh_argv", side_effect=lambda r: ["ssh", r["ssh"]]), \
                mock.patch.object(jobs.subprocess, "run", side_effect=run):
            return jobs.far_ended(SID, 3600)

    def later(self, s):
        path = os.path.join(jobs.paths(SID, "x")["sdir"], "far-ended-farhost")
        d = json.loads(Path(path).read_text())
        Path(path).write_text(json.dumps(dict(d, asked=d["asked"] - s)))

    def test_one_question_a_minute_for_all_readers_and_a_silent_host_is_left_alone(self):
        self.calls = []
        row = {"unit": "u", "slug": SLUG, "end": 1.0, "rc": "1"}
        self.assertEqual(self.far([[row]]), [dict(row, host="farhost")])
        self.assertIn("job ended", self.calls[0])
        self.assertEqual(self.far([]), [dict(row, host="farhost")])
        self.later(61)
        self.assertEqual(self.far([2]), [dict(row, host="farhost")], "no answer: the last one stands")
        self.later(300)
        self.far([])
        self.assertEqual(len(self.calls), 2)
        self.later(301)
        self.assertEqual(self.far([[]]), [])

    def test_while_another_reader_asks_the_last_answer_is_used(self):
        import fcntl
        self.calls = []
        self.far([[{"unit": "u"}]])
        self.later(61)
        with open(os.path.join(jobs.paths(SID, "x")["sdir"], "far-ended-farhost.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assertEqual([x["unit"] for x in self.far([])], ["u"])


class RemoteEnds(unittest.TestCase):
    """jobs.remote_ends: the shell script it sends, run here by a real shell in a scratch home."""

    def test_ends_by_unit_with_a_stopped_one_and_one_read_a_minute(self):
        with tempfile.TemporaryDirectory() as home:
            d = Path(home, "shoal-jobs")
            d.mkdir()
            for n, text in (("shoal-s-tl-a.rc", "0\n"), ("shoal-s-tl-a.result", "success exited 0\n"), ("shoal-s-tl-b.rc", "3\n"),
                            ("shoal-s-tl-c.result", "signal killed TERM\n"), ("shoal-s-tl-old.rc", "1\n"),
                            ("shoal-s-x-a.rc", "1\n"), ("shoal-s-tl-a.log", "x\n")):
                (d / n).write_text(text)
            old = time.time() - 7200
            os.utime(d / "shoal-s-tl-old.rc", (old, old))
            calls = []

            def ssh(host, script, timeout=60):
                calls.append(host)
                return subprocess.run(["sh", "-c", script], capture_output=True, text=True, env={**os.environ, "HOME": home})
            jobs._REMOTE_ENDS.clear()
            self.addCleanup(jobs._REMOTE_ENDS.clear)
            with mock.patch.object(jobs, "_ssh", side_effect=ssh):
                got = jobs.remote_ends("far", "shoal-s-tl-", 3600)
                self.assertEqual({u: rc for u, (_, rc) in got.items()},
                                 {"shoal-s-tl-a": "0", "shoal-s-tl-b": "3", "shoal-s-tl-c": ""})
                self.assertAlmostEqual(got["shoal-s-tl-b"][0], time.time(), delta=60)
                jobs.remote_ends("far", "shoal-s-tl-", 3600)
            self.assertEqual(calls, ["far"])
            with mock.patch.object(jobs, "_ssh", side_effect=OSError("down")):
                self.assertEqual(jobs.remote_ends("down", "shoal-s-tl-", 3600), {})


class LeaseFlagsNeedAPlace(unittest.TestCase):
    """`job run --cpu-light` or `--cpu-heavy` without --place took no lease and said nothing: refused."""

    def test_refused_without_place_and_not_with_it(self):
        for kind in ("light", "heavy"):
            a = argparse.Namespace(cmd=["--", "true"], place="", on="", threads=None, **{f"cpu_{kind}": True})
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.object(jobs, "alert_spec", return_value=({}, "")):
                self.assertEqual(jobs.cmd_run(a), 1)
            self.assertIn(f"--cpu-{kind} takes its lease only with --place", out.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=1)
