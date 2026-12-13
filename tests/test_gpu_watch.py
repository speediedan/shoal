#!/usr/bin/env python3
"""`shoal gpu-watch` (shoal/gpu_watch.py): the opt-in idle-GPU watch, on synthetic resource samples, a scratch ledger and
stubbed facts. Covers idle detection, the busy reset (and a one-sample blip that is not one), the held-idle finding, the
waiting-reservation shortcut, the model verdict paths (valid, invalid JSON, no route, ask_lead), backoff and its cap,
the daily caps, dedupe within an episode, no role mail without features.workwake, --wake-after, stale samples, a
maintenance window, expiry, a dry run that sends nothing, and the timer that `on` writes and `off` removes. No model is
called and no real systemd unit is touched (SHOAL_SYSTEMD_USER_DIR redirects the unit files; no systemctl runs)."""
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = tempfile.TemporaryDirectory()
T = Path(TMP.name)
SID = "gwtest"
HOST = "host-a"
ENV = {"SHOAL_DATA_ROOT": str(T / "data"), "SHOAL_CONFIG": str(T / "host.toml"), "SHOAL_SERVER": HOST,
       "SHOAL_LEDGER_DIR": str(T / "ledger"), "SHOAL_STATE_ROOT": str(T / "state"),
       "SHOAL_SYSTEMD_USER_DIR": str(T / "units"), "SHOAL_FAKE_SESSIONS": json.dumps({"claude": [], "opencode": {}}),
       "SHOAL_SPEC": str(T / "ledger" / "shoals" / SID / "shoal.json")}
os.environ.update(ENV)
os.environ.pop("SHOAL_SLUG", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import gpu_watch as gw  # noqa: E402
import matcher  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

G0, G1 = "GPU-0000-aaaa", "GPU-1111-bbbb"
NOW = float(int(time.time()))


def gpu(uuid, util=0.0, vram=100.0):
    return {"uuid": uuid, "name": f"Card {uuid[-4:]}", "vendor": "nvidia", "utilization_pct": util,
            "vram_used_mib": vram, "vram_total_mib": 24576.0}


def write_samples(start, end, at=lambda ts: [gpu(G0), gpu(G1)], leases=lambda ts: []):
    """Replace this host's sample stream with one sample every 15 s from start to end."""
    d = T / "data" / "_resources" / HOST
    if d.exists():
        for f in d.iterdir():
            f.unlink()
    d.mkdir(parents=True, exist_ok=True)
    ts = start
    while ts <= end:
        day = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y%m%d")
        with open(d / f"events-{day}.jsonl", "a") as fh:
            fh.write(json.dumps({"v": 1, "type": "resource_sample", "ts": ts, "host": HOST, "gpus": at(ts),
                                 "leases": leases(ts), "queue": []}) + "\n")
        ts += 15


class Base(unittest.TestCase):
    workwake = True

    def setUp(self):
        for k, v in ENV.items():
            os.environ[k] = v
        subprocess.run(["rm", "-rf", str(T / "data"), str(T / "ledger"), str(T / "units")], check=True)
        (T / "data").mkdir()
        self.config("")
        root = str(T / "ledger")
        os.makedirs(os.path.dirname(ENV["SHOAL_SPEC"]))
        subprocess.run(["git", "init", "-q", root], check=True)
        for k, v in (("user.name", "test"), ("user.email", "test@example.invalid")):
            subprocess.run(["git", "-C", root, "config", k, v], check=True)
        roles = [Role(slug=s, ecosystem="claude", title=s, doc="/x.md", fill="assigned", session=f"{s}0000")
                 for s in ("lead", "train", "evalr")]
        ShoalSpec(sid=SID, dir=root, incarnation=1, roles=roles, features={"workwake": True} if self.workwake else {},
                  ledger={"repo": "", "dir": root}).save(ENV["SHOAL_SPEC"])
        Ledger(SID, root=root).init()
        self.model_calls, self.replies, self.pool, self.wakes, self.jobs = [], [], [], [], {}

        def transport(model, prompt, workdir, timeout):
            self.model_calls.append((model, prompt))
            r = self.replies.pop(0) if self.replies else '{"verdict": "none", "role": "", "reason": "x", "message": ""}'
            if isinstance(r, Exception):
                raise r
            return r

        for p in (mock.patch.object(gw, "transport", transport), mock.patch.object(gw, "pool_facts", lambda: self.pool),
                  mock.patch.object(gw, "running_jobs", lambda sid, slug: self.jobs.get(slug, [])),
                  mock.patch.object(gw, "wake_role", lambda spec, slug, reason: self.wakes.append(slug) or "direct")):
            p.start()
            self.addCleanup(p.stop)

    def config(self, text):
        (T / "host.toml").write_text(text)

    def arm(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gw.cmd_on(gw_args("on", "--shoal", SID, "--idle-min", "10", *extra))
        self.assertEqual(rc, 0, out.getvalue())
        return out.getvalue()

    def tick(self, now, dry=False):
        lines = []
        gw.tick(dry=dry, now=now, out=lines.append)
        return "\n".join(lines)

    def rec(self, name=SID):
        return gw.load_sets().get(name)

    def msgs(self, to=None):
        view = View(Ledger(SID, root=str(T / "ledger"), sync=False), ShoalSpec.load(ENV["SHOAL_SPEC"]))
        return [m for m in view.msgs if to is None or m.get("to") == to]

    def logged(self, event):
        try:
            lines = (T / "data" / "_gpu_watch" / "log.jsonl").read_text().splitlines()
        except OSError:
            return []
        return [json.loads(x) for x in lines if json.loads(x)["event"] == event]


def gw_args(*argv):
    import argparse
    p = argparse.ArgumentParser()
    gw.add_parser(p.add_subparsers())
    return p.parse_args(["gpu-watch", *argv])


class Detection(Base):
    def test_idle_set_starts_an_episode_and_tells_the_operator_once(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        out = self.tick(NOW)
        ep = self.rec()["episode"]
        self.assertIsNotNone(ep, out)
        self.assertEqual(ep["k"], 1)
        self.assertEqual(sorted(ep["free"]), [G0, G1])
        self.assertEqual(len(self.model_calls), 1)  # roles live, no shortcut: tier 2 decides
        user = self.msgs("user")
        self.assertEqual(len(user), 1)
        self.assertEqual(user[0]["kind"], "info")
        self.assertIn("2 GPU(s) idle", user[0]["text"])
        # the next evaluation waits idle_min * 2^1; a tick before it does nothing
        self.assertAlmostEqual(ep["next_ts"], NOW + 20 * 60)
        self.tick(NOW + 120)
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(len(self.msgs("user")), 1)

    def test_short_window_is_not_idle(self):
        self.arm()
        write_samples(NOW - 5 * 60, NOW)
        self.tick(NOW)
        self.assertIsNone(self.rec()["episode"])
        self.assertEqual(self.model_calls, [])

    def test_missing_utilization_is_not_idle(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW, at=lambda ts: [dict(gpu(G0), utilization_pct=None)])
        self.tick(NOW)
        self.assertIsNone(self.rec()["episode"])

    def test_busy_two_samples_resets_but_a_blip_does_not(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        self.assertIsNotNone(self.rec()["episode"])
        # one busy sample at the end: not idle now, but the episode and its backoff stand
        write_samples(NOW - 12 * 60, NOW + 120, at=lambda ts: [gpu(G0, util=90 if ts == NOW + 120 else 0), gpu(G1)])
        self.tick(NOW + 125)
        self.assertIsNotNone(self.rec()["episode"])
        # two consecutive busy samples: the episode ends
        write_samples(NOW - 12 * 60, NOW + 240, at=lambda ts: [gpu(G0, util=90 if ts >= NOW + 225 else 0), gpu(G1)])
        self.tick(NOW + 245)
        self.assertIsNone(self.rec()["episode"])
        self.assertEqual(self.logged("episode-end")[-1]["why"], f"busy: {G0}")

    def test_a_lease_taking_an_idle_gpu_ends_the_episode(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        lease = {"gpu_reserved": True, "devices": [G0], "holder": "job-x", "key": f"gpu@{G0}"}
        write_samples(NOW - 12 * 60, NOW + 120, leases=lambda ts: [lease] if ts >= NOW + 60 else [])
        self.tick(NOW + 125)
        self.assertTrue(any(e["why"] == "a lease took an idle GPU" for e in self.logged("episode-end")))

    def test_held_idle_is_reported_to_the_operator_only(self):
        self.arm("--gpus", G0)
        lease = {"gpu_reserved": True, "devices": [G0], "holder": "research-hold", "key": f"gpu@{G0}"}
        write_samples(NOW - 12 * 60, NOW, leases=lambda ts: [lease])
        self.tick(NOW)
        self.assertEqual(self.model_calls, [])
        user = self.msgs("user")
        self.assertEqual(len(user), 1)
        self.assertIn("held by research-hold", user[0]["text"])
        self.assertEqual([m for m in self.msgs() if m.get("to") not in ("user",)], [])

    def test_stale_samples_skip_once_and_end_the_episode(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        self.tick(NOW + 600)
        self.tick(NOW + 720)
        self.assertIsNone(self.rec()["episode"])
        self.assertEqual([e["why"] for e in self.logged("skip")], ["stale"])

    def test_maintenance_window_skips(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        p = T / "data" / "_pool" / "maintenance.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"server": HOST, "state": "on", "until": "", "ts": gw.now_utc(NOW)}))
        self.tick(NOW)
        self.assertIsNone(self.rec()["episode"])
        self.assertEqual(self.rec()["skip"], "maintenance")


class Facts(Base):
    def reservation(self, role="train", want="gpus:1", rid="r1"):
        self.pool = [{"name": HOST, "gpus": [], "reservations": []},
                     {"name": "host-b", "gpus": [{"uuid": "GPU-b0", "vendor": "nvidia", "vram_gib": 24.0}],
                      "reservations": [{"id": rid, "for": f"{SID}/{role}", "state": "waiting", "want": want,
                                        "waiting_since": "2026-01-01T00:00:00Z"}]}]

    def test_waiting_reservation_elsewhere_mails_its_role_without_a_model(self):
        self.reservation()
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        self.assertEqual(self.model_calls, [])
        m = self.msgs("train")
        self.assertEqual(len(m), 1)
        self.assertTrue(m[0]["text"].startswith("GPU-IDLE:"))
        self.assertEqual(m[0]["kind"], "info")
        self.assertNotIn("wake", m[0])
        self.assertIn("r1", m[0]["text"])

    def test_reservation_that_does_not_fit_is_no_shortcut(self):
        self.reservation(want="gpus:3")
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        self.assertEqual(self.msgs("train"), [])
        self.assertEqual(len(self.model_calls), 1)

    def test_dedupe_within_an_episode(self):
        self.reservation()
        self.arm()
        write_samples(NOW - 12 * 60, NOW + 25 * 60)
        self.tick(NOW)
        self.tick(NOW + 25 * 60)
        self.assertEqual(len(self.msgs("train")), 1)
        self.assertEqual(self.rec()["episode"]["k"], 2)

    def test_daily_role_message_cap(self):
        self.config("[gpu_watch]\nrole_msgs_day = 1\n")
        self.reservation()
        self.pool[1]["reservations"].append({"id": "r2", "for": f"{SID}/evalr", "state": "waiting", "want": "gpus:1"})
        self.arm()
        write_samples(NOW - 12 * 60, NOW)
        out = self.tick(NOW)
        self.assertEqual(len(self.msgs("train")) + len(self.msgs("evalr")), 1)
        self.assertIn("daily role-message cap reached", out)

    def test_no_role_mail_without_workwake(self):
        Base.workwake = False
        try:
            self.setUp()
        finally:
            Base.workwake = True
        self.reservation()
        out = self.arm()
        self.assertIn("no features.workwake", out)
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        self.assertEqual(self.msgs("train"), [])
        self.assertIn("NOT sent to train", self.msgs("user")[0]["text"])

    def test_wake_after_consecutive_episodes_and_not_while_a_job_runs(self):
        self.reservation()
        self.arm("--wake-after", "2")
        for i, base in enumerate((NOW, NOW + 3600)):
            write_samples(base - 12 * 60, base)
            self.pool[1]["reservations"][0]["id"] = f"r{i}"  # a new reservation each time: not deduped
            if i == 1:
                self.jobs["train"] = ["unit-a"]
            self.tick(base)
            if i == 0:
                self.assertEqual(self.wakes, [])
                write_samples(base, base + 120, at=lambda ts: [gpu(G0, util=80), gpu(G1)])
                self.tick(base + 125)  # busy: episode 1 ends
        self.assertEqual(self.rec()["streak"]["n"], 2)
        self.assertEqual(self.wakes, [])  # its own job runs
        self.jobs.clear()
        write_samples(NOW + 3600, NOW + 3720, at=lambda ts: [gpu(G0, util=80), gpu(G1)])
        self.tick(NOW + 3725)
        self.pool[1]["reservations"][0]["id"] = "r9"
        write_samples(NOW + 7200 - 12 * 60, NOW + 7200)
        self.tick(NOW + 7200)
        self.assertEqual(self.wakes, ["train"])


class Model(Base):
    def setUp(self):
        super().setUp()
        self.arm("--notify", "lead")
        write_samples(NOW - 12 * 60, NOW)

    def test_valid_nudge(self):
        self.replies = ['```json\n{"verdict": "nudge", "role": "evalr", "reason": "next item needs a GPU", '
                        '"message": "Your next item can use the idle GPUs now."}\n```']
        self.tick(NOW)
        m = self.msgs("evalr")
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0]["text"], "GPU-IDLE: Your next item can use the idle GPUs now.")
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "nudge")
        prompt = self.model_calls[0][1]
        self.assertIn('"roles"', prompt)
        self.assertIn(G0, prompt)

    def test_ask_lead(self):
        self.replies = ['{"verdict": "ask_lead", "role": "", "reason": "unowned", "message": "Who takes the GPUs?"}']
        self.tick(NOW)
        self.assertEqual(len(self.msgs("lead")), 1)

    def test_invalid_json_falls_back_to_operator_only(self):
        self.replies = ["I think someone should use them."]
        self.tick(NOW)
        self.assertEqual([m for m in self.msgs() if m.get("to") != "user"], [])
        v = self.rec()["last_verdict"]
        self.assertEqual(v["verdict"], "none")
        self.assertIn("invalid reply", v["reason"])
        self.assertEqual(len(self.msgs("user")), 1)

    def test_unknown_role_is_refused(self):
        self.replies = ['{"verdict": "nudge", "role": "nobody", "reason": "r", "message": "m"}']
        self.tick(NOW)
        self.assertEqual([m for m in self.msgs() if m.get("to") != "user"], [])

    def test_no_route_tries_each_model_then_falls_back(self):
        self.replies = [matcher.Unavailable("refused"), matcher.Transient("timed out")]
        self.tick(NOW)
        self.assertEqual([c[0] for c in self.model_calls],
                         ["opencode/muse-spark-1.3-contributor-free", "opencode-go/muse-ember-1.1-free"])
        self.assertIn("no route", self.rec()["last_verdict"]["reason"])
        self.assertEqual(self.rec()["day"]["model_calls"], 2)

    def test_daily_model_cap(self):
        self.config('[gpu_watch]\nmodel_calls_day = 2\nfallbacks = []\nmodel = "opencode/x-free"\n')
        write_samples(NOW - 12 * 60, NOW + 4 * 3600)
        for t in (NOW, NOW + 3600, NOW + 7200):
            self.tick(t)
        self.assertEqual(len(self.model_calls), 2)
        self.assertIn("cap", self.rec()["last_verdict"]["reason"])

    def test_backoff_doubles_and_caps(self):
        self.config("[gpu_watch]\nmax_backoff_min = 30\n")
        write_samples(NOW - 12 * 60, NOW + 4 * 3600)
        self.tick(NOW)
        self.assertAlmostEqual(self.rec()["episode"]["next_ts"], NOW + 20 * 60)
        self.tick(NOW + 20 * 60)
        self.assertAlmostEqual(self.rec()["episode"]["next_ts"], NOW + 20 * 60 + 30 * 60)  # 40 min capped at 30
        self.assertEqual(self.rec()["episode"]["k"], 2)
        self.assertEqual(len(self.msgs("user")), 1)  # one operator summary per episode

    def test_dry_run_sends_nothing_and_calls_no_model(self):
        before = json.dumps(gw.load_sets(), sort_keys=True)
        out = self.tick(NOW, dry=True)
        self.assertIn("dry-run", out)
        self.assertEqual(self.model_calls, [])
        self.assertEqual(self.msgs(), [])
        self.assertEqual(json.dumps(gw.load_sets(), sort_keys=True), before)


class Lifecycle(Base):
    def test_on_writes_the_timer_and_off_removes_it(self):
        out = self.arm("--name", "big", "--for", "2h")
        self.assertIn("never wakes a role", out)
        units = T / "units"
        self.assertTrue((units / "shoal-gpu-watch.timer").exists())
        self.assertIn("OnCalendar=*:0/2", (units / "shoal-gpu-watch.timer").read_text())
        self.assertIn("gpu-watch tick", (units / "shoal-gpu-watch.service").read_text())
        with contextlib.redirect_stdout(io.StringIO()) as s:
            gw.cmd_status(gw_args("status", "--json"))
        self.assertIn('"big"', s.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            gw.cmd_off(gw_args("off", "--name", "big"))
        self.assertFalse((units / "shoal-gpu-watch.timer").exists())

    def test_expiry_disarms_and_tells_the_operator_once(self):
        self.arm()
        sets = gw.load_sets()
        sets[SID]["until"] = gw.now_utc(NOW - 60)
        gw.save_sets(sets)
        write_samples(NOW - 12 * 60, NOW)
        self.tick(NOW)
        self.assertIsNone(self.rec())
        self.tick(NOW + 120)
        self.assertEqual(len([m for m in self.msgs("user") if "expired" in m["text"]]), 1)
        self.assertFalse((T / "units" / "shoal-gpu-watch.timer").exists())
        self.assertEqual(self.model_calls, [])

    def test_parse_verdict_is_strict(self):
        slugs = {"lead", "train"}
        self.assertEqual(gw.parse_verdict('{"verdict": "none"}', slugs, "")["verdict"], "none")
        for bad in ('{"verdict": "wake", "role": "train", "message": "m"}', '{"verdict": "nudge", "role": "train"}',
                    '{"verdict": "ask_lead", "message": "m"}', '[1]', 'nope'):
            with self.assertRaises(ValueError, msg=bad):
                gw.parse_verdict(bad, slugs, "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
