#!/usr/bin/env python3
"""`shoal gpu-watch` (shoal/gpu_watch.py): the opt-in idle-GPU watch and its measured ladder, on synthetic resource
samples, a scratch ledger and stubbed facts. Covers idle detection, the per-GPU busy reset (one busy card never hides
an idle one; a one-sample blip is not one), held-but-idle GPUs going through the ladder with their holder role first, a new lease restarting the count,
the waiting-reservation note, L2 only at model_min and again only on new facts or after recheck_min (the fingerprint:
lane states and GPU holders, never heartbeats), queued plans in the facts and a soon one skipping the model, the verdict
paths (valid, wake, invalid JSON, no route, ask_lead), the paid budget switching to the free model, L3 wakes only
after a runnable verdict and its grace (not when the role acted, is mid-turn, with --no-wake, or past the daily cap),
the L4 escalation as the only request to the operator, the daily caps, dedupe, no role mail without
features.workwake, stale samples, a maintenance window, expiry, a dry run that sends nothing, the report, and the
timer that `on` writes and `off` removes. No model is called and no real systemd unit is touched
(SHOAL_SYSTEMD_USER_DIR redirects the unit files; no systemctl runs)."""

import selftest_env  # noqa: F401
import argparse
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
# A minute boundary that leaves the whole timeline (L4 and a little more) inside one UTC day: the daily caps and counts
# reset at midnight, so a run started late in the day must not cross it.
NOW = float(int(time.time()) // 60 * 60)
if NOW % 86400 > 86400 - 2 * 3600:
    NOW -= 3 * 3600
L2, L3, L4 = NOW + 600, NOW + 600 + 1800, NOW + 600 + 3600  # detection at 10 min idle, model at 20, wake +30, +30
PAID, FREE = "opencode-go/muse-spark-1.3-contributor", "opencode-go/muse-ember-1.1-free"
NONE = '{"verdict": "none", "role": "", "reason": "blocked on CI", "message": ""}'
WAKE = '{"verdict": "wake", "role": "train", "reason": "next item needs a GPU", "message": "Start the sweep now."}'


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


def lease(uuid, holder):
    return {"gpu_reserved": True, "devices": [uuid], "holder": holder, "key": f"gpu@{uuid}"}


def gw_args(*argv):
    p = argparse.ArgumentParser()
    gw.add_parser(p.add_subparsers())
    return p.parse_args(["gpu-watch", *argv])


class Base(unittest.TestCase):
    workwake = True

    def setUp(self):
        for k, v in ENV.items():
            os.environ[k] = v
        subprocess.run(["rm", "-rf", str(T / "data"), str(T / "ledger"), str(T / "units")], check=True)
        (T / "data").mkdir()
        self.config("")
        self.root = str(T / "ledger")
        os.makedirs(os.path.dirname(ENV["SHOAL_SPEC"]))
        subprocess.run(["git", "init", "-q", self.root], check=True)
        for k, v in (("user.name", "test"), ("user.email", "test@example.invalid")):
            subprocess.run(["git", "-C", self.root, "config", k, v], check=True)
        roles = [Role(slug=s, ecosystem="claude", title=s, doc="/x.md", fill="assigned", session=f"{s}0000")
                 for s in ("lead", "train", "evalr")]
        ShoalSpec(sid=SID, dir=self.root, incarnation=1, roles=roles,
                  features={"workwake": True} if self.workwake else {},
                  ledger={"repo": "", "dir": self.root}).save(ENV["SHOAL_SPEC"])
        Ledger(SID, root=self.root).init()
        self.model_calls, self.replies, self.pool, self.wakes, self.mid_turn = [], [], [], [], set()
        self.cost = None
        # the Zen pricing table as matcher.pricing_table reads it: never the network here
        self.pricing, self.fetches = {"muse-ember-1.1-free": True, "big-pickle": True}, []
        self.listed, self.listings = [PAID, FREE, "opencode/muse-ember-1.1-free", "opencode/big-pickle"], []

        def opencode_models(*a, **k):
            self.listings.append(1)
            if isinstance(self.listed, Exception):
                raise self.listed
            return list(self.listed)

        def pricing_table(*a, **k):
            self.fetches.append(1)
            if isinstance(self.pricing, Exception):
                raise self.pricing
            return dict(self.pricing)

        def transport(model, prompt, workdir, timeout, usage):
            self.model_calls.append((model, prompt))
            if self.cost is not None:
                usage.update(cost=self.cost, tokens={"input": 1000, "output": 50})
            r = self.replies.pop(0) if self.replies else NONE
            if isinstance(r, Exception):
                raise r
            return r

        for p in (mock.patch.object(matcher, "pricing_table", pricing_table),
                  mock.patch.object(matcher, "opencode_models", opencode_models),
                  mock.patch.object(gw, "transport", transport), mock.patch.object(gw, "pool_facts", lambda: self.pool),
                  mock.patch.object(gw, "role_mid_turn", lambda spec, slug: slug in self.mid_turn),
                  mock.patch.object(gw, "role_context_tokens", lambda spec, slug: 300000),
                  mock.patch.object(gw, "wake_role", lambda spec, slug, reason: self.wakes.append(slug) or "direct")):
            p.start()
            self.addCleanup(p.stop)

    def config(self, text, free_until="{}"):
        """The host config's [gpu_watch] table: the given keys, and `free_until` ({} unless given: the default end
        date of the free model must not decide a test by the day it runs)."""
        text = text.replace("[gpu_watch]\n", "")
        (T / "host.toml").write_text(f"[gpu_watch]\nfree_until = {free_until}\n{text}")

    def arm(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gw.cmd_on(gw_args("on", "--shoal", SID, "--idle-min", "10", *extra))
        self.assertEqual(rc, 0, out.getvalue())
        return out.getvalue()

    def tick(self, now, dry=False, samples=True):
        if samples:
            write_samples(NOW - 12 * 60, now)
        lines = []
        gw.tick(dry=dry, now=now, out=lines.append)
        return "\n".join(lines)

    def rec(self, name=SID):
        return gw.load_sets().get(name)

    def ep(self):
        return self.rec()["episode"]

    def msgs(self, to=None):
        view = View(Ledger(SID, root=self.root, sync=False), ShoalSpec.load(ENV["SHOAL_SPEC"]))
        return [m for m in view.msgs if to is None or m.get("to") == to]

    def role_msgs(self):
        return [m for m in self.msgs() if m.get("to") != "user"]

    def logged(self, event):
        try:
            lines = Path(gw.log_path()).read_text().splitlines()
        except OSError:
            return []
        return [json.loads(x) for x in lines if json.loads(x)["event"] == event]

    def by_role(self, slug, at=None):
        import ledger
        with mock.patch.object(ledger, "iso", lambda: gw.now_utc(at or time.time())):
            Ledger(SID, root=self.root, sync=False).append(slug, "state", state="working", note="picked it up")

    def set_rec(self, **kw):
        sets = gw.load_sets()
        sets[SID].update(kw)
        gw.save_sets(sets)


class Lead(Base):
    """LL: idle GPUs that nobody holds, with nothing queued, wake the lead whatever the model says."""

    def run_until(self, minutes, step=5):
        for m in range(0, minutes + 1, step):
            self.tick(NOW + m * 60)

    def test_a_none_no_longer_ends_the_matter(self):
        self.arm("--notify", "lead", "--lead-min", "20")
        self.run_until(15)
        self.assertEqual(self.wakes, ["lead"])
        self.assertEqual(self.ep()["verdict"]["verdict"], "none")
        self.assertEqual(self.logged("step")[-1]["type"], "LL-lead")
        self.run_until(40)
        self.assertEqual(self.wakes, ["lead"])  # once, not at every evaluation

    def test_off_by_default_and_without_a_lead(self):
        self.arm("--notify", "lead")
        self.run_until(40)
        self.arm("--lead-min", "20")
        self.run_until(40)
        self.assertEqual(self.wakes, [])

    def test_again_after_recheck_and_the_operator_hears_of_it(self):
        self.arm("--notify", "lead", "--lead-min", "20", "--recheck-min", "60")
        self.run_until(90)
        self.assertEqual(self.wakes, ["lead", "lead"])
        esc = [m for m in self.msgs("user") if "ESCALATE" in m["text"]]
        self.assertEqual(len(esc), 1)
        self.assertIn("woke the lead (lead)", esc[0]["text"])

    def test_no_model_answer_wakes_the_lead_too(self):
        self.replies = [matcher.Unavailable("no route")] * 20
        self.arm("--notify", "lead", "--lead-min", "20")
        self.run_until(15)
        self.assertEqual(self.wakes, ["lead"])

    def test_a_held_or_spoken_for_gpu_does_not(self):
        self.arm("--notify", "lead", "--lead-min", "20")
        held = lambda ts: [lease(G0, "x"), lease(G1, "x")]  # noqa: E731
        for m in range(0, 41, 5):
            write_samples(NOW - 12 * 60, NOW + m * 60, leases=held)
            self.tick(NOW + m * 60, samples=False)
        self.assertEqual(self.wakes, [])

    def test_new_verdicts_do_not_restart_the_named_roles_grace(self):
        # facts that change at every read bring a new verdict each time (2026-12-28: every 12 min, a grace of 10): the role
        # it names again is woken once, the lead at the first read of the facts after the grace
        self.replies = [WAKE] * 20
        reads = iter(range(1000))
        self.arm("--notify", "lead", "--lead-min", "20", "--wake-grace-min", "15")
        first = {}
        with mock.patch.object(gw, "fingerprint", side_effect=lambda facts: f"fp{next(reads)}"):
            for m in range(0, 61, 5):
                self.tick(NOW + m * 60)
                for slug in self.wakes + (["verdict"] if self.model_calls else []):
                    first.setdefault(slug, m)
        self.assertGreater(len(self.model_calls), 3)
        self.assertEqual(self.wakes, ["train", "lead"])
        self.assertEqual(first["train"], first["verdict"] + 15)
        self.assertLessEqual(first["lead"], first["verdict"] + 15 + gw.FACTS_EVERY_S / 60)

    def test_mid_turn_waits(self):
        self.mid_turn.add("lead")
        self.arm("--notify", "lead", "--lead-min", "20")
        self.run_until(20)
        self.assertEqual(self.wakes, [])
        self.mid_turn.clear()
        self.run_until(40)
        self.assertEqual(self.wakes, ["lead"])

    def test_the_model_is_told_that_a_remark_is_no_reason(self):
        lst = T / "list.txt"
        lst.write_text("no fillers: an empty card is no fault\n")
        self.arm("--notify", "lead", "--work-list", str(lst))
        self.run_until(15)
        self.assertIn("is no reason for `none`", self.model_calls[0][1])
        self.arm("--work-list", str(lst))
        self.model_calls.clear()
        self.run_until(15)
        self.assertNotIn("is no reason for `none`", self.model_calls[0][1])


class Detection(Base):
    def test_l1_detects_and_notes_the_operator_without_a_model(self):
        self.arm()
        self.tick(NOW)
        self.assertIsNotNone(self.ep())
        self.assertEqual(self.model_calls, [])
        user = self.msgs("user")
        self.assertEqual(len(user), 1)
        self.assertEqual(user[0]["kind"], "info")
        self.assertTrue(user[0]["text"].startswith("GPU-WATCH: "))
        self.assertIn("2 GPU(s) idle", user[0]["text"])
        self.tick(NOW + 120)  # nothing more before model_min
        self.assertEqual(self.model_calls, [])
        self.assertEqual(len(self.msgs("user")), 1)

    def test_short_window_is_not_idle(self):
        self.arm()
        write_samples(NOW - 5 * 60, NOW)
        self.tick(NOW, samples=False)
        self.assertIsNone(self.ep())

    def test_missing_utilization_is_not_idle(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW, at=lambda ts: [dict(gpu(G0), utilization_pct=None)])
        self.tick(NOW, samples=False)
        self.assertIsNone(self.ep())

    def test_suspended_card_without_utilization_is_idle(self):
        # amdgpu refuses gpu_busy_percent while a card is runtime-suspended: such a card sleeps, so it is idle,
        # also when some samples of the window caught it awake at 0%.
        self.arm()
        write_samples(NOW - 12 * 60, NOW, at=lambda ts: [
            dict(gpu(G0), utilization_pct=None if int(ts) % 4 else 0.0, runtime_status="suspended"),
            dict(gpu(G1), utilization_pct=None, runtime_status="suspended")])
        self.tick(NOW, samples=False)
        self.assertIsNotNone(self.ep())
        self.assertEqual(sorted(self.ep()["holders"]), sorted([G0, G1]))

    def test_suspended_card_with_vram_in_use_is_not_idle(self):
        self.arm()
        write_samples(NOW - 12 * 60, NOW, at=lambda ts: [dict(gpu(G0, vram=4096.0), utilization_pct=None,
                                                                runtime_status="suspended")])
        self.tick(NOW, samples=False)
        self.assertIsNone(self.ep())

    def test_busy_two_samples_ends_the_episode_but_a_blip_does_not(self):
        self.arm()
        self.tick(NOW)
        write_samples(NOW - 12 * 60, NOW + 120, at=lambda ts: [gpu(G0, util=90 if ts == NOW + 120 else 0), gpu(G1)])
        self.tick(NOW + 125, samples=False)
        self.assertIsNotNone(self.ep())
        write_samples(NOW - 12 * 60, NOW + 240, at=lambda ts: [gpu(G0, util=90 if ts >= NOW + 225 else 0),
                                                               gpu(G1, util=90 if ts >= NOW + 225 else 0)])
        self.tick(NOW + 245, samples=False)
        self.assertIsNone(self.ep())
        end = self.logged("episode-end")[-1]
        self.assertEqual(end["outcome"], "busy")
        self.assertEqual(end["last_step"], "L1-note")

    def test_one_busy_gpu_leaves_the_episode_and_the_other_stays_on_the_ladder(self):
        self.arm()
        self.tick(NOW)
        self.assertEqual(set(self.ep()["holders"]), {G0, G1})
        write_samples(NOW - 12 * 60, NOW + 240, at=lambda ts: [gpu(G0, util=90 if ts >= NOW + 225 else 0), gpu(G1)])
        self.tick(NOW + 245, samples=False)
        self.assertEqual(list(self.ep()["holders"]), [G1])
        self.assertEqual(self.logged("episode-end"), [])
        self.assertEqual([e["gpu"] for e in self.logged("gpu-busy")], [G0])
        self.assertEqual(len(self.msgs("user")), 1)  # the ladder goes on: no second L1 note

    def test_a_busy_gpu_does_not_hide_an_idle_one(self):
        """The live case: a busy 2070 beside an idle 4090 in an `all` set kept the 4090's episode from ever opening."""
        self.arm()
        write_samples(NOW - 12 * 60, NOW, at=lambda ts: [gpu(G0), gpu(G1, util=98, vram=6360)])
        self.tick(NOW, samples=False)
        self.assertEqual(list(self.ep()["holders"]), [G0])
        self.assertIn("1 GPU(s) idle", self.msgs("user")[0]["text"])
        self.tick(NOW + 120, samples=False)
        self.assertIsNotNone(self.ep())

    def test_held_idle_goes_to_its_holder_role_first(self):
        self.arm("--gpus", G0)
        write_samples(NOW - 12 * 60, NOW, leases=lambda ts: [lease(G0, f"shoal-{SID}-train-sweep")])
        self.tick(NOW, samples=False)
        m = self.msgs("train")
        self.assertEqual(len(m), 1)
        self.assertIn("held by your lease shoal-gwtest-train-sweep", m[0]["text"])
        self.assertIn("held but idle", self.msgs("user")[0]["text"])
        self.assertEqual(self.model_calls, [])

    def test_held_idle_through_a_reservation_on_this_host(self):
        self.pool = [{"name": HOST, "gpus": [], "reservations": [
            {"id": "rh", "for": f"{SID}/evalr", "state": "held", "devices": [G0]}]}]
        self.arm("--gpus", G0)
        write_samples(NOW - 12 * 60, NOW, leases=lambda ts: [lease(G0, "pid 4242")])
        self.tick(NOW, samples=False)
        self.assertIn("reservation rh", self.msgs("evalr")[0]["text"])

    def test_a_new_lease_ends_the_episode_and_needs_a_full_window(self):
        self.arm()
        self.tick(NOW)
        write_samples(NOW - 12 * 60, NOW + 120, leases=lambda ts: [lease(G0, "job-x")] if ts >= NOW + 60 else [])
        self.tick(NOW + 125, samples=False)
        self.assertEqual(self.logged("episode-end")[-1]["outcome"], "lease-changed")
        self.assertEqual(self.ep()["holders"], {G1: ""})  # G1 still idle and unheld; G0 loading under its new lease

    def test_stale_samples_skip_once_and_keep_the_episode(self):
        self.arm()
        self.tick(NOW)
        self.tick(NOW + 600, samples=False)
        self.tick(NOW + 720, samples=False)
        self.assertIsNotNone(self.ep())
        self.assertEqual([e["why"] for e in self.logged("skip")], ["stale"])

    def test_maintenance_window_skips_and_ends(self):
        self.arm()
        self.tick(NOW)
        p = T / "data" / "_pool" / "maintenance.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"server": HOST, "state": "on", "until": "", "ts": gw.now_utc(NOW)}))
        self.tick(NOW + 120)
        self.assertIsNone(self.ep())
        self.assertEqual(self.rec()["skip"], "maintenance")
        self.assertEqual(self.logged("episode-end")[-1]["outcome"], "maintenance")


class Facts(Base):
    def reservation(self, role="train", want="gpus:1", rid="r1"):
        self.pool = [{"name": HOST, "gpus": [], "reservations": []},
                     {"name": "host-b", "gpus": [{"uuid": "GPU-b0", "vendor": "nvidia", "vram_gib": 24.0}],
                      "reservations": [{"id": rid, "for": f"{SID}/{role}", "state": "waiting", "want": want,
                                        "waiting_since": "2026-01-01T00:00:00Z"}]}]

    def test_waiting_reservation_elsewhere_gets_a_note_at_l1(self):
        self.reservation()
        self.arm()
        self.tick(NOW)
        self.assertEqual(self.model_calls, [])
        m = self.msgs("train")
        self.assertEqual(len(m), 1)
        self.assertTrue(m[0]["text"].startswith("GPU-IDLE:"))
        self.assertEqual(m[0]["kind"], "info")
        self.assertNotIn("wake", m[0])
        self.assertIn("r1", m[0]["text"])

    def test_reservation_that_does_not_fit_gets_no_note(self):
        self.reservation(want="gpus:3")
        self.arm()
        self.tick(NOW)
        self.assertEqual(self.msgs("train"), [])

    def test_daily_role_message_cap(self):
        self.config("[gpu_watch]\nrole_msgs_day = 1\n")
        self.reservation()
        self.pool[1]["reservations"].append({"id": "r2", "for": f"{SID}/evalr", "state": "waiting", "want": "gpus:1"})
        self.arm()
        out = self.tick(NOW)
        self.assertEqual(len(self.role_msgs()), 1)
        self.assertIn("daily role-message cap reached", out)

    def test_no_role_mail_without_workwake(self):
        Base.workwake = False
        try:
            self.setUp()
        finally:
            Base.workwake = True
        self.reservation()
        self.assertIn("no features.workwake", self.arm())
        self.tick(NOW)
        self.assertEqual(self.role_msgs(), [])
        self.assertIn("NOT sent to train", self.msgs("user")[0]["text"])


class Ladder(Base):
    def setUp(self):
        super().setUp()
        self.arm("--notify", "lead")
        self.tick(NOW)

    def test_model_only_at_model_min_and_again_only_on_new_facts(self):
        self.tick(NOW + 300)
        self.assertEqual(self.model_calls, [])
        self.tick(L2)
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(self.model_calls[0][0], PAID)
        self.assertIn('"roles"', self.model_calls[0][1])
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "none")
        self.tick(L2 + 1200)  # same facts: no new call
        self.assertEqual(len(self.model_calls), 1)
        self.by_role("evalr")  # a role's state changed: new fingerprint
        self.tick(L2 + 2400)
        self.assertEqual(len(self.model_calls), 2)
        self.tick(L2 + 2400 + 121 * 60)  # unchanged facts, but recheck_min passed
        self.assertEqual(len(self.model_calls), 3)
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [])  # none never escalates

    def test_nudge_mails_and_escalates_after_the_grace_without_a_wake(self):
        self.replies = ['```json\n{"verdict": "nudge", "role": "evalr", "reason": "r", "message": "GPUs are free."}\n```']
        self.tick(L2)
        self.assertEqual(self.msgs("evalr")[0]["text"], "GPU-IDLE: GPUs are free.")
        self.tick(L3)
        self.assertEqual(self.wakes, [])
        esc = [m for m in self.msgs("user") if m["kind"] == "request"]
        self.assertEqual(len(esc), 1)
        self.assertTrue(esc[0]["text"].startswith("GPU-WATCH ESCALATE: "))
        self.tick(L4)
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)
        for m in self.msgs("user"):
            if m["kind"] != "request":
                self.assertEqual(m["kind"], "info")
                self.assertTrue(m["text"].startswith("GPU-WATCH: "))

    def test_wake_after_a_runnable_verdict_and_its_grace_then_escalate(self):
        self.replies = [WAKE]
        self.tick(L2)
        self.assertEqual(len(self.msgs("train")), 1)
        self.tick(L2 + 600)
        self.assertEqual(self.wakes, [])  # grace not over
        self.tick(L3)
        self.assertEqual(self.wakes, ["train"])
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [])
        self.tick(L4)
        self.assertEqual(self.wakes, ["train"])  # at most one wake per role per episode
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)
        wake = [s for s in self.logged("step") if s["type"] == "L3-wake"][0]
        self.assertEqual(wake["context_tokens"], 300000)

    def test_runnable_flag_on_a_nudge_reads_as_wake(self):
        self.replies = [WAKE.replace('"wake"', '"nudge"', 1).replace("}", ', "runnable": true}')]
        self.tick(L2)
        self.tick(L3)
        self.assertEqual(self.wakes, ["train"])

    def test_no_wake_when_the_role_acted(self):
        self.replies = [WAKE]
        self.tick(L2)
        self.by_role("train", at=L2 + 300)
        self.tick(L3)
        self.assertEqual(self.wakes, [])
        self.assertEqual([s["why"] for s in self.logged("step") if s["type"] == "L3-skip"], ["it acted after the mail"])

    def test_mid_turn_holds_the_wake(self):
        self.replies = [WAKE]
        self.tick(L2)
        self.mid_turn.add("train")
        self.tick(L3)
        self.assertEqual(self.wakes, [])
        self.mid_turn.clear()
        self.tick(L3 + 120)
        self.assertEqual(self.wakes, ["train"])

    def test_daily_wake_cap(self):
        self.config("[gpu_watch]\nwakes_day = 0\n")
        self.replies = [WAKE]
        self.tick(L2)
        self.tick(L3)
        self.assertEqual(self.wakes, [])
        self.tick(L3 + esc_after())
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)

    def test_ask_lead(self):
        self.replies = ['{"verdict": "ask_lead", "role": "", "reason": "unowned", "message": "Who takes the GPUs?"}']
        self.tick(L2)
        self.assertEqual(len(self.msgs("lead")), 1)

    def test_invalid_json_is_unjudged_and_escalates_once(self):
        self.replies = ["I think someone should use them."]
        self.tick(L2)
        self.assertEqual(self.role_msgs(), [])
        v = self.rec()["last_verdict"]
        self.assertEqual(v["verdict"], "unjudged")
        self.assertIn("invalid reply", v["reason"])
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [])
        self.tick(L2 + esc_after())
        self.tick(L2 + esc_after() + 120)
        esc = [m for m in self.msgs("user") if m["kind"] == "request"]
        self.assertEqual(len(esc), 1)
        self.assertIn("unjudged", esc[0]["text"])
        self.assertEqual(self.wakes, [])

    def test_the_call_cap_keeps_the_verdict_a_model_gave(self):
        self.set_rec(recheck_min=10)
        self.config("[gpu_watch]\nrecheck_min = 10\nmodel_calls_day = 1\n")
        self.replies = [NONE]
        self.tick(L2)
        for i in range(1, 8):
            self.tick(L2 + i * 700)
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "none")
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [])

    def test_the_call_cap_with_no_verdict_yet_is_unjudged(self):
        self.config("[gpu_watch]\nmodel_calls_day = 0\n")
        self.tick(L2)
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "unjudged")
        self.tick(L2 + esc_after())
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)

    def test_unjudged_after_a_nudge_gets_its_own_grace(self):
        self.set_rec(recheck_min=10)
        self.config("[gpu_watch]\nrecheck_min = 10\nmodel_calls_day = 20\n")
        self.replies = [WAKE.replace('"wake"', '"nudge"', 1), matcher.Unavailable("x"), matcher.Unavailable("x")] + [
            matcher.Unavailable("x")] * 20
        self.tick(L2)
        self.tick(L2 + esc_after() - 60)
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "unjudged")
        self.tick(L2 + esc_after() + 60)
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [])
        self.tick(L2 + 2 * esc_after())
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)

    def test_a_later_none_ends_an_unjudged_verdict(self):
        self.set_rec(recheck_min=10)
        self.config("[gpu_watch]\nrecheck_min = 10\nmodel_calls_day = 20\n")
        self.replies = [matcher.Unavailable("no cli"), matcher.Unavailable("no cli"), NONE]
        self.tick(L2)
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "unjudged")
        self.tick(L2 + 700)
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "none")
        self.tick(L2 + esc_after())
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [])

    def test_unknown_role_is_refused(self):
        self.replies = ['{"verdict": "nudge", "role": "nobody", "reason": "r", "message": "m"}']
        self.tick(L2)
        self.assertEqual(self.role_msgs(), [])

    def test_no_route_tries_paid_then_free(self):
        self.replies = [matcher.Unavailable("refused"), matcher.Transient("timed out")]
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [PAID, FREE])
        self.assertIn("no route", self.rec()["last_verdict"]["reason"])
        self.assertEqual(self.rec()["day"]["model_calls"], 2)

    def test_a_failed_free_call_goes_to_the_fallbacks_in_order(self):
        zen, pickle = "opencode/muse-ember-1.1-free", "opencode/big-pickle"
        self.config(f'[gpu_watch]\nmodel = "{FREE}"\nfree_fallbacks = ["{zen}", "{pickle}"]\nmodel_calls_day = 20\n')
        self.replies = [matcher.Unavailable("free usage limit"), "no verdict here", NONE]
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE, zen, pickle])
        self.assertEqual((self.rec()["last_verdict"]["verdict"], self.rec()["last_verdict"]["model"]), ("none", pickle))
        self.assertEqual(self.rec()["day"]["model_calls"], 3, "each try counts against the cap")
        self.assertEqual([m for m in self.msgs("user") if "no longer free" in m["text"]], [], "a failed call replaces nothing")

    def test_a_good_free_call_asks_no_fallback(self):
        self.config(f'[gpu_watch]\nmodel = "{FREE}"\nfree_fallbacks = ["opencode/big-pickle"]\n')
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE])

    def test_a_fallback_that_costs_or_is_gone_is_not_called(self):
        self.pricing["big-pickle"] = False
        self.config(f'[gpu_watch]\nmodel = "{FREE}"\nfree_fallbacks = ["opencode/big-pickle", "opencode/gone-free", "{FREE}"]\n')
        self.replies = [matcher.Unavailable("free usage limit")]
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE])
        self.assertEqual(self.rec()["last_verdict"]["verdict"], "unjudged")

    def test_all_free_models_failing_is_unjudged_and_names_each(self):
        self.config(f'[gpu_watch]\nmodel = "{FREE}"\nfree_fallbacks = ["opencode/big-pickle"]\n')
        self.replies = [matcher.Unavailable("limit one"), matcher.Transient("limit two")]
        self.tick(L2)
        v = self.rec()["last_verdict"]
        self.assertEqual(v["verdict"], "unjudged")
        self.assertIn("limit one", v["reason"])
        self.assertIn("limit two", v["reason"])

    def limited(self, until):
        self.config(f'[gpu_watch]\nmodel = "{FREE}"\nfree_fallbacks = ["opencode/big-pickle"]\nmodel_calls_day = 20\n')
        self.replies = [matcher.Limited("the account's free usage limit", until)]

    def test_the_account_s_free_limit_asks_no_fallback_and_is_asked_again_when_it_ends(self):
        end = L2 + 40 * 60
        self.limited(end)
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE], "the limit is one for the account")
        v = self.rec()["last_verdict"]
        self.assertEqual((v["verdict"], v["until"]), ("unjudged", end + 60))
        self.tick(L2 + esc_after() + 60)
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual([m for m in self.msgs("user") if m["kind"] == "request"], [], "no escalation before the model's say")
        self.tick(end + 120)
        self.assertEqual(([c[0] for c in self.model_calls], self.rec()["last_verdict"]["verdict"]), ([FREE, FREE], "none"))

    def test_new_facts_under_the_free_limit_ask_no_model(self):
        self.limited(L2 + 40 * 60)
        self.tick(L2)
        self.by_role("train", L2 + 60)
        self.set_rec(episode=dict(self.ep(), model_fp="other"))
        self.tick(L2 + 600)
        self.assertEqual(len(self.model_calls), 1)
        self.assertIn("free usage limit holds until", self.rec()["last_verdict"]["reason"])
        self.assertEqual(self.rec()["day"]["model_calls"], 1)

    def test_a_long_free_limit_escalates_as_before(self):
        self.limited(L2 + 6 * 3600)
        self.tick(L2)
        self.tick(L2 + esc_after() + 60)
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)

    def test_a_free_limit_with_no_end_holds_an_hour(self):
        os.makedirs(gw.state_dir(), exist_ok=True)
        gw.hold_free(0.0, NOW)
        self.assertEqual(gw.free_limit_until(NOW), NOW + 3600)
        self.assertEqual(gw.free_limit_until(NOW + 3601), 0.0)
        gw.hold_free(NOW + 90 * 86400, NOW)
        self.assertEqual(gw.free_limit_until(NOW), NOW + 86400)

    def test_the_fallbacks_stop_at_the_daily_cap(self):
        self.config(f'[gpu_watch]\nmodel = "{FREE}"\nfree_fallbacks = ["opencode/big-pickle"]\nmodel_calls_day = 1\n')
        self.replies = [matcher.Unavailable("limit")]
        self.tick(L2)
        self.assertEqual(len(self.model_calls), 1)

    def test_paid_budget_by_cost_switches_to_the_free_model(self):
        self.set_rec(recheck_min=10)
        self.config("[gpu_watch]\npaid_budget_usd_day = 0.5\nrecheck_min = 10\nmodel_calls_day = 20\n")
        self.cost = 0.3
        for i in range(4):
            self.tick(L2 + i * 700)
        self.assertEqual([c[0] for c in self.model_calls], [PAID, PAID, FREE, FREE])
        spend = self.rec()["day"]["spend"]
        self.assertAlmostEqual(spend[PAID]["usd"], 0.6)
        self.assertEqual(spend[PAID]["tokens"], 2100)
        self.assertEqual(len(self.logged("model-switch")), 1)
        with contextlib.redirect_stdout(io.StringIO()) as s:
            gw.cmd_status(gw_args("status"))
        self.assertIn(f"spend {PAID}: 2 call(s), $0.6000", s.getvalue())

    def test_paid_budget_by_calls_when_cost_is_not_reported(self):
        self.set_rec(recheck_min=10)
        self.config("[gpu_watch]\npaid_budget_calls_day = 1\nrecheck_min = 10\n")
        self.tick(L2)
        self.tick(L2 + 700)
        self.assertEqual([c[0] for c in self.model_calls], [PAID, FREE])

    def test_daily_model_cap(self):
        self.set_rec(recheck_min=10)
        self.config('[gpu_watch]\nmodel_calls_day = 2\nrecheck_min = 10\n')
        for i in range(4):
            self.tick(L2 + i * 700)
        self.assertEqual(len(self.model_calls), 2)
        self.assertEqual(self.rec()["last_verdict"]["reason"], "blocked on CI")  # the last judged verdict stands

    def test_dedupe_same_facts_same_role(self):
        self.set_rec(recheck_min=10)
        self.config("[gpu_watch]\nrecheck_min = 10\n")
        self.replies = [WAKE.replace('"wake"', '"nudge"', 1)] * 2
        self.tick(L2)
        self.tick(L2 + 700)  # recheck on unchanged facts: the same nudge is not sent twice
        self.assertEqual(len(self.model_calls), 2)
        self.assertEqual(len(self.msgs("train")), 1)

    def test_dry_run_sends_nothing_and_calls_no_model(self):
        before = json.dumps(gw.load_sets(), sort_keys=True)
        n = len(self.msgs())
        out = self.tick(L2, dry=True)
        self.assertIn("dry-run", out)
        self.assertEqual(self.model_calls, [])
        self.assertEqual(len(self.msgs()), n)
        self.assertEqual(json.dumps(gw.load_sets(), sort_keys=True), before)

    def test_report(self):
        self.replies = [WAKE]
        self.tick(L2)
        self.tick(L3)
        write_samples(NOW - 12 * 60, L3 + 600, at=lambda ts: [gpu(G0, util=90 if ts >= L3 + 500 else 0),
                                                               gpu(G1, util=90 if ts >= L3 + 500 else 0)])
        self.tick(L3 + 600, samples=False)
        r = gw.report(1, now=L3 + 700)
        self.assertEqual(r["episodes"], 1)
        self.assertEqual(r["outcomes"], {"busy": 1})
        self.assertEqual(r["steps"]["L3-wake"]["busy_within"], 1)
        self.assertEqual(r["steps"]["L1-note"]["busy_within"], 0)
        self.assertEqual(r["models"][PAID]["calls"], 1)
        self.assertEqual(r["wakes"], {"count": 1, "context_tokens": 300000, "measured": 1})
        self.assertAlmostEqual(r["idle_min_per_episode"]["total"], (L3 + 600 - (NOW - 600)) / 60, places=1)


def esc_after():
    return 1800


class FreeModel(Base):
    """The free model is checked before each call (matcher.free_replacement): its configured end date, the
    `opencode models` listing (cached), and for an `opencode/` id the Zen pricing table (cached)."""

    def setUp(self):
        super().setUp()
        self.config("paid_budget_calls_day = 0\n")  # the paid budget is spent: the free tier only
        self.arm()
        self.set_rec(recheck_min=10)
        self.tick(NOW)

    def free_users(self):
        return [m for m in self.msgs("user") if "no longer free" in m["text"]]

    def test_still_free_is_called_and_the_listing_cached(self):
        self.tick(L2)
        self.tick(L2 + 700)
        self.assertEqual([c[0] for c in self.model_calls], [FREE, FREE])
        self.assertEqual(len(self.listings), 1)
        self.assertEqual(self.fetches, [])  # an opencode-go id is not in the Zen table: it is never fetched for it

    def test_end_date_passed_is_replaced_once_and_the_operator_told(self):
        day = gw.now_utc(NOW)[:10]
        self.config('paid_budget_calls_day = 0\nfree_fallbacks = ["opencode-go/gone-free", "opencode/big-pickle"]\n',
                    free_until=f'{{"{FREE}" = "{day}"}}')
        self.tick(L2)
        self.tick(L2 + 700)
        self.assertEqual([c[0] for c in self.model_calls], ["opencode/big-pickle"] * 2)  # gone-free is not listed
        told = self.free_users()
        self.assertEqual(len(told), 1)
        self.assertEqual(told[0]["kind"], "info")
        self.assertTrue(told[0]["text"].startswith("GPU-WATCH: "))
        self.assertIn(FREE, told[0]["text"])
        self.assertIn("free period ended", told[0]["text"])
        self.assertIn("opencode/big-pickle", told[0]["text"])
        self.assertEqual(len(self.logged("free-model-replaced")), 1)
        self.assertEqual(gw.effective_free(gw.gw_config()), "opencode/big-pickle")

    def test_end_date_not_reached_is_still_free(self):
        self.config("paid_budget_calls_day = 0\n", free_until=f'{{"{FREE}" = "2099-01-01"}}')
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE])

    def test_no_longer_listed_is_replaced_by_a_listed_free_id(self):
        self.listed = [PAID, "opencode/muse-ember-1.1-free"]
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], ["opencode/muse-ember-1.1-free"])
        self.assertIn("no longer lists it", self.free_users()[0]["text"])

    def test_zen_table_price_for_an_opencode_id(self):
        self.config('paid_budget_calls_day = 0\nfree_model = "opencode/muse-ember-1.1-free"\n')
        self.pricing = {"muse-ember-1.1-free": False, "big-pickle": True}
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE])  # the first listed -free id that passes
        self.assertIn("lists a price", self.free_users()[0]["text"])

    def test_listing_failure_falls_back_to_the_cache(self):
        self.tick(L2)
        self.listed = OSError("opencode not runnable")
        self.tick(L2 + 7 * 3600)  # the cache is stale, the listing fails: the cached listing stands
        self.assertEqual([c[0] for c in self.model_calls], [FREE, FREE])
        self.assertEqual(len(self.listings), 2)

    def test_listing_failure_with_no_cache_does_not_block(self):
        self.listed = OSError("opencode not runnable")
        self.tick(L2)
        self.assertEqual([c[0] for c in self.model_calls], [FREE])

    def test_no_replacement_skips_the_model_tier_and_says_so_once(self):
        self.listed = [PAID]
        self.pricing = {"big-pickle": False}
        self.tick(L2)
        self.tick(L2 + 700)
        self.assertEqual(self.model_calls, [])
        self.assertIn("free tier was skipped", self.rec()["last_verdict"]["reason"])
        self.assertEqual(len(self.free_users()), 1)
        self.assertEqual(self.role_msgs(), [])

    def test_free_replacement_is_reusable(self):
        cache = str(T / "data" / "pricing-cache.json")
        self.listed = ["opencode/a-free", "opencode/b", "opencode-go/c-free", "opencode-go/x"]
        self.pricing = {"a-free": True, "b": False}
        self.assertEqual(matcher.free_replacement("opencode/a-free", [], cache)["free"], True)
        r = matcher.free_replacement("opencode/unlisted", [], cache)
        self.assertEqual((r["free"], r["replacement"]), (False, "opencode-go/c-free"))
        self.assertIsNone(matcher.free_replacement("opencode-go/x", [], cache)["free"])  # listed, no signal: unknown
        r = matcher.free_replacement("opencode/b", ["opencode/b", "opencode/a-free"], cache)
        self.assertEqual((r["free"], r["replacement"]), (False, "opencode/a-free"))
        r = matcher.free_replacement("opencode-go/c-free", [], cache, free_until={"opencode-go/c-free": "2000-01-01"})
        self.assertEqual((r["free"], r["replacement"]), (False, "opencode/a-free"))
        self.assertEqual(len(self.fetches), 1)
        self.assertEqual(len(self.listings), 1)


# A fixed clock for the fingerprint and queued-plan tests: mid-morning UTC, so no timeline here crosses midnight
# whatever time the suite runs.
FIX = datetime.datetime(2026, 3, 10, 8, 0, tzinfo=datetime.timezone.utc).timestamp()
FL2 = FIX + 600


def role_row(**kw):
    r = {"state": "waiting", "sub": "remote-ci", "target": "gh-run:org/repo:1001", "blocked_on": None,
         "active": "item A: step 3 of 9", "next": ["item B"], "asks": 0, "parked": False, "host": HOST,
         "last_event_utc": "2026-03-10T07:58:00Z"}
    r.update(kw)
    return r


class Fingerprint(unittest.TestCase):
    """The fingerprint is lane states and GPU holders only (the live defect: one that moved with every heartbeat
    spent the day's model calls by 03:00Z)."""

    def facts(self, roles=None, holders=None, pool=None):
        return {"holders": holders if holders is not None else {G0: "", G1: ""},
                "roles": roles if roles is not None else {"train": role_row(), "evalr": role_row(state="working")},
                "pool": pool or [], "idle": [], "queued_plans": []}

    def test_heartbeat_only_changes_keep_it(self):
        base = gw.fingerprint(self.facts())
        churn = self.facts(roles={"train": role_row(last_event_utc="2026-03-10T08:04:00Z", active="item A: step 4 of 9",
                                                    next=["item C", "item B"], asks=2,
                                                    target="gh-run:org/repo:1002"),
                                  "evalr": role_row(state="working", last_event_utc="2026-03-10T08:05:00Z")},
                           pool=[{"name": "host-b", "reservations": [{"id": "r9", "state": "waiting", "for": "x/y"}]}])
        self.assertEqual(gw.fingerprint(churn), base)

    def test_a_lane_state_change_changes_it(self):
        base = gw.fingerprint(self.facts())
        for change in ({"state": "working"}, {"sub": "local-ci"}, {"target": "gh-pr:org/repo#7"},
                       {"blocked_on": "lead:item Z"}, {"parked": True}):
            f = self.facts(roles={"train": role_row(**change), "evalr": role_row(state="working")})
            self.assertNotEqual(gw.fingerprint(f), base, change)

    def test_a_holder_change_changes_it(self):
        base = gw.fingerprint(self.facts())
        self.assertNotEqual(gw.fingerprint(self.facts(holders={G0: f"shoal-{SID}-train-sweep", G1: ""})), base)


class QueuedPlans(Base):
    """Queued later GPU plans for the set's GPUs: in the facts the model reads, and, when one will take the idle
    GPUs soon, a `none` without a model call. Fixed timestamps (FIX)."""

    def setUp(self):
        super().setUp()
        self.arm("--notify", "lead")

    def at(self, t):
        write_samples(FIX - 12 * 60, t)
        lines = []
        gw.tick(now=t, out=lines.append)
        return "\n".join(lines)

    def plan(self, want, since, rid="rq1", role="evalr", host=HOST):
        self.pool = [{"name": HOST, "gpus": [], "reservations": []},
                     {"name": "host-b", "gpus": [], "reservations": []}]
        self.pool[0 if host == HOST else 1]["reservations"].append(
            {"id": rid, "for": f"{SID}/{role}", "state": "waiting", "want": want, "position": 1,
             "waiting": "behind the request ahead of it", "waiting_since": gw.now_utc(since)})

    def test_a_plan_that_takes_them_soon_keeps_the_lead_asleep(self):
        self.arm("--notify", "lead", "--lead-min", "20")
        self.plan("gpus:2", FIX - 600)
        self.at(FIX)
        self.at(FL2)
        self.assertEqual((self.wakes, self.model_calls), ([], []))
        self.pool = []
        self.at(FL2 + 11 * 60)
        self.assertEqual(self.wakes, ["lead"])

    def test_queued_plans_are_in_the_facts(self):
        self.plan(f"gpu@{G1}", FIX - 5 * 3600)  # waited hours: not soon, so the model reads it
        self.pool[0]["reservations"].append({"id": "rh", "for": f"{SID}/train", "state": "held", "devices": ["x"]})
        self.at(FIX)
        self.assertIn(f"rq1 for {SID}/evalr ({G1}", self.msgs("user")[0]["text"])
        self.at(FL2)
        self.assertEqual(len(self.model_calls), 1)
        facts = json.loads(self.model_calls[0][1].split("Facts:\n", 1)[1])
        self.assertEqual([(p["id"], p["role"], p["gpus"]) for p in facts["queued_plans"]], [("rq1", "evalr", [G1])])
        self.assertIn("queued_plans", gw.PROMPT)

    def test_lease_queue_rows_for_the_set_are_plans_too(self):
        plans = gw.queued_plans([], HOST, [G0, G1], [{"key": "gpu", "waiter": "ci-job", "since": "2026-03-10T07:00:00Z",
                                                       "want": [G0]}, {"key": "cpu-heavy", "waiter": "build"}], SID)
        self.assertEqual([(p["for"], p["named"]) for p in plans], [("ci-job", [G0])])

    def test_a_plan_elsewhere_is_not_queued_here(self):
        self.plan("gpus:1", FIX - 600, host="host-b")
        self.assertEqual(gw.queued_plans(self.pool, HOST, [G0, G1], [], SID), [])

    def test_a_soon_plan_covering_every_idle_gpu_skips_the_model(self):
        self.plan("gpus:2", FIX - 300)
        self.at(FIX)
        out = self.at(FL2)
        self.assertEqual(self.model_calls, [])
        v = self.rec()["last_verdict"]
        self.assertEqual((v["verdict"], v["tier"]), ("none", "1 (queued plan)"))
        self.assertIn("spoken for: rq1", out)
        self.assertEqual(self.role_msgs(), [])
        # the plan is gone (cancelled) and nothing else changed: the next facts read asks the model
        self.pool[0]["reservations"] = []
        self.at(FL2 + 660)
        self.assertEqual(len(self.model_calls), 1)

    def test_a_plan_for_one_of_two_idle_gpus_does_not_skip(self):
        self.plan(f"gpu@{G0}", FIX - 300)
        self.at(FIX)
        self.at(FL2)
        self.assertEqual(len(self.model_calls), 1)

    def test_a_plan_waiting_past_the_horizon_does_not_skip(self):
        self.plan("gpus:2", FIX - 2 * 3600)
        self.at(FIX)
        self.at(FL2)
        self.assertEqual(len(self.model_calls), 1)

    def beat(self, i, **kw):
        """One turn's state and queue writes by train: the same lane, a new CI run id, note and active text."""
        led = Ledger(SID, root=self.root, sync=False)
        led.append("train", "state", **dict({"state": "waiting", "sub": "remote-ci",
                                             "target": f"gh-run:org/repo:{1000 + i}", "note": f"turn {i}"}, **kw))
        led.append("train", "queue", version=i + 1, active=[f"item A: step {i} of 9"], next=["item B"],
                   status="waiting")

    def test_heartbeats_alone_call_no_model_but_a_lane_change_does(self):
        self.at(FIX)
        self.beat(0)
        self.at(FL2)
        self.assertEqual(len(self.model_calls), 1)
        for i in range(1, 4):  # the same lane state turn after turn: no new call
            self.beat(i)
            self.at(FL2 + i * 700)
        self.assertEqual(len(self.model_calls), 1)
        self.beat(5, state="working", sub="")
        self.at(FL2 + 5 * 700)
        self.assertEqual(len(self.model_calls), 2)


class WorkList(Base):
    """`on --work-list`: the lead's ranked list reaches the model, and a change to it is a new fact."""
    def setUp(self):
        super().setUp()
        self.list = T / "gpu_queue.md"
        self.list.write_text("1. train: capture set 7, one GPU, READY\n")

    def test_the_list_is_in_the_prompt_and_a_new_entry_asks_again(self):
        self.arm("--work-list", str(self.list))
        self.tick(NOW)
        self.tick(L2)
        self.assertIn("capture set 7", self.model_calls[-1][1])
        self.tick(L2 + 660)
        self.assertEqual(len(self.model_calls), 1)  # nothing new
        self.list.write_text("1. evalr: score set 8, one GPU, READY\n")
        self.tick(L2 + 1320)
        self.assertEqual(len(self.model_calls), 2)
        self.assertIn("score set 8", self.model_calls[-1][1])

    def test_a_missing_list_is_said_and_a_long_one_is_cut(self):
        self.list.unlink()
        self.assertIn("does not exist yet", self.arm("--work-list", str(self.list)))
        self.assertIn("did not read", gw.work_list(self.rec()))
        self.list.write_text("x" * (gw.WORK_LIST_MAX + 5))
        self.assertLess(len(gw.work_list(self.rec())), 500)  # one endless line
        self.list.write_text("".join(f"{i}. train: capture set {i}, one GPU, READY, " + "n" * 60 + "\n" for i in range(400)))
        self.assertIn("does not see the last", self.arm("--work-list", str(self.list)))
        text = gw.work_list(self.rec())
        self.assertLessEqual(len(text), gw.WORK_LIST_MAX + 60)
        shown, last = text.count("capture set"), text.splitlines()[-2]
        self.assertTrue(last.endswith("n" * 60), last)  # whole lines
        self.assertTrue(text.endswith(f"(cut here: {400 - shown} more line(s) not shown)"), text[-80:])
        self.list.write_text("1. train: capture set 7, one GPU, READY\n")
        self.assertEqual(gw.list_cut(self.rec()), "")

    def test_notes_and_finished_entries_do_not_hide_a_ready_one(self):
        done = "| 8 GB card | **C{0}. " + "a finished test, " * 30 + "** | evalr | **read:** [no](https://example.org/" + "x" * 90 + ") | done |\n"
        ready = "| 8 GB card | **C99, the next one** ([rule](https://example.org/9)) | train | **READY** | 20 min |"
        self.list.write_text("Last updated: today. " + "Before: an older note. " * 300 + "\n\n| Card | Load | Owner | State | Size |\n"
                             + "".join(done.format(i) for i in range(15)) + ready + "\n" + "| a \\| b | c |\n")
        self.assertGreater(self.list.read_text().index("C99"), 12000)
        text = gw.work_list({"work_list": str(self.list)})
        self.assertIn("| 8 GB card | **C99, the next one** (rule) | train | **READY** | 20 min |\n", text)
        self.assertEqual(text.count("| evalr | **read:** no | done |"), 15)  # the owner and the state of every entry stay
        self.assertNotIn("cut here", text)
        self.assertIn("| a \\| b | c |", text)

    def test_no_list_changes_nothing(self):
        self.arm()
        self.tick(NOW)
        self.tick(L2)
        self.assertNotIn('"ready_work"', self.model_calls[-1][1])
        self.assertEqual(gw.fingerprint({"roles": {}}), gw.fingerprint({"roles": {}, "ready_work": ""}))


class ModelHost(Base):
    """`[gpu_watch] model_host`: the call is made by another pool host's `gpu-watch ask`."""
    def call(self, stdout, rc=0, route={"ssh": "other"}):
        import routes as rt
        seen, usage = [], {}

        def run(argv, **k):
            seen.append((argv, k.get("input")))
            return subprocess.CompletedProcess(argv, rc, stdout, "far side said no")
        with mock.patch.object(rt, "route", lambda h: route), mock.patch.object(rt, "ssh_argv", lambda r: ["ssh", "other"]), \
                mock.patch.object(gw.subprocess, "run", run):
            try:
                return gw.remote_call("host-b", "opencode/m-free", "PROMPT", 10, usage), seen, usage
            except (matcher.Unavailable, matcher.Transient) as exc:
                return exc, seen, usage

    def test_the_prompt_goes_on_stdin_and_the_reply_and_usage_come_back(self):
        got, seen, usage = self.call('noise\n{"text": "hi", "usage": {"cost": 0}}\n')
        self.assertEqual((got, usage, seen[0][1]), ("hi", {"cost": 0}, "PROMPT"))
        self.assertIn("gpu-watch", seen[0][0][-1])
        self.assertNotIn("PROMPT", " ".join(seen[0][0]))

    def test_failures_are_no_route_never_a_verdict(self):
        self.assertIsInstance(self.call("", rc=255)[0], matcher.Unavailable)
        self.assertIsInstance(self.call('{"error": "busy", "transient": true}', rc=1)[0], matcher.Transient)
        self.assertIsInstance(self.call("", route=None)[0], matcher.Unavailable)

    def test_a_free_limit_keeps_its_end_across_hosts(self):
        got = self.call('{"error": "m: HTTP 429", "transient": false, "limited": true, "until": 123.0}', rc=1)[0]
        self.assertIsInstance(got, matcher.Limited)
        self.assertEqual(got.until, 123.0)

        def refuse(m, p, w, t, usage=None):
            raise matcher.Limited("m: HTTP 429", 123.0)
        out = io.StringIO()
        with mock.patch.object(matcher, "call_opencode", refuse), mock.patch.object(sys, "stdin", io.StringIO("Q")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(gw.cmd_ask(gw_args("ask", "--model", "m")), 1)
        d = json.loads(out.getvalue())
        self.assertEqual((d["limited"], d["until"], d["transient"]), (True, 123.0, False))

    def test_ask_prints_one_json_line(self):
        out = io.StringIO()
        with mock.patch.object(matcher, "call_opencode", lambda m, p, w, t, usage=None: usage.update(cost=0) or f"{m}:{p}"), \
                mock.patch.object(sys, "stdin", io.StringIO("Q")), contextlib.redirect_stdout(out):
            self.assertEqual(gw.cmd_ask(gw_args("ask", "--model", "m")), 0)
        self.assertEqual(json.loads(out.getvalue()), {"text": "m:Q", "usage": {"cost": 0}})


class Refusal(unittest.TestCase):
    """matcher.call_opencode when the server took the prompt and the provider refused it: `session send` says only `idle`."""
    ERR = {"type": "provider.go-active", "message": "OpenCode Go is active. Switch to an OpenCode Go model.", "status": 429,
           "response": {"body": '{"error":{"type":"FreeLimitGoActiveError","message":"Free usage limit reached."}}'},
           "retryAfterMs": 3911000}

    def call(self, messages, sent='{"status": "ok", "sessionStatus": {"type": "idle"}, "lastAssistantMessage": null}'):
        import backends
        self.order = []

        def run(argv, **k):
            return subprocess.CompletedProcess(argv, 0, '{"sessionId": "ses_1"}' if argv[2] == "create" else sent, "")

        def api(method, path, body=None, directory="", timeout=30):
            self.order.append((method, path))
            return (200, {"data": messages}) if method == "GET" else (204, None)
        with mock.patch.object(matcher.subprocess, "run", run), mock.patch.object(backends, "openchamber_api", api):
            try:
                return matcher.call_opencode("opencode/x-free", "{}", str(T / "work"), 30)
            except RuntimeError as exc:
                return exc

    def test_the_free_limit_is_named_with_its_end(self):
        t = time.time()
        got = self.call([{"type": "assistant", "time": {"created": 5}, "error": self.ERR}, {"type": "user"}])
        self.assertIsInstance(got, matcher.Limited)
        self.assertAlmostEqual(got.until, t + 3911, delta=30)
        self.assertIn("HTTP 429 the account's free usage limit, until ", str(got))
        self.assertEqual([m for m, _ in self.order], ["GET", "DELETE"], "read before the session is deleted")

    def test_another_refusal_is_said_in_its_words_and_the_newest_counts(self):
        old = {"type": "assistant", "time": {"created": 1}, "error": self.ERR}
        got = self.call([old, {"type": "assistant", "time": {"created": 9}, "error": {"status": 401, "message": "no key"}}])
        self.assertNotIsInstance(got, matcher.Limited)
        self.assertIn("HTTP 401 no key", str(got))

    def test_with_no_error_to_read_it_stays_no_reply(self):
        self.assertIn("no reply", str(self.call([{"type": "user"}])))

    def test_a_reply_asks_the_server_for_nothing_more(self):
        self.assertEqual(self.call([], '{"status": "ok", "lastAssistantMessage": {"text": "hi"}}'), "hi")
        self.assertEqual([m for m, _ in self.order], ["DELETE"])


class NoWake(Base):
    def test_no_wake_flag(self):
        self.arm("--no-wake")
        self.tick(NOW)
        self.replies = [WAKE]
        self.tick(L2)
        self.tick(L3)
        self.assertEqual(self.wakes, [])
        self.assertEqual(len([m for m in self.msgs("user") if m["kind"] == "request"]), 1)


class Lifecycle(Base):
    def test_on_writes_the_timer_and_off_removes_it(self):
        self.arm("--name", "big", "--for", "2h")
        units = T / "units"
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
        self.tick(NOW)
        self.assertIsNone(self.rec())
        self.tick(NOW + 120)
        exp = [m for m in self.msgs("user") if "expired" in m["text"]]
        self.assertEqual(len(exp), 1)
        self.assertEqual(exp[0]["kind"], "info")
        self.assertFalse((T / "units" / "shoal-gpu-watch.timer").exists())

    def test_for_always_never_expires(self):
        self.assertIn("until switched off", self.arm("--for", "always"))
        self.tick(NOW + 5 * 86400, samples=False)
        self.assertIsNotNone(self.rec())

    def test_parse_verdict_is_strict(self):
        slugs = {"lead", "train"}
        self.assertEqual(gw.parse_verdict('{"verdict": "none"}', slugs, "")["verdict"], "none")
        self.assertEqual(gw.parse_verdict(WAKE, slugs, "")["verdict"], "wake")
        for bad in ('{"verdict": "page", "role": "train", "message": "m"}', '{"verdict": "nudge", "role": "train"}',
                    '{"verdict": "wake", "role": "x", "message": "m"}', '{"verdict": "ask_lead", "message": "m"}',
                    '[1]', 'nope'):
            with self.assertRaises(ValueError, msg=bad):
                gw.parse_verdict(bad, slugs, "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
