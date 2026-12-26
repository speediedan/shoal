#!/usr/bin/env python3
"""Waits and blockers shoal proves itself, research windows, and the agents list's derived state. Synthetic only."""

import selftest_env  # noqa: F401
import datetime
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
import blockers
import pool_reserve
import providers
import state
import ui_app
import ui_status


def ago(minutes: float) -> str:
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


SPEC = types.SimpleNamespace(sid="example", features={"waitdiscipline": True, "blockers": True})


class View:
    def __init__(self, msgs=(), done=()):
        self.msgs = list(msgs)
        self.done = {k: {"by": "peer", "ts": ago(1)} for k in done}

    def msgs_to(self, slug, since_ts=""):
        return [m for m in self.msgs if m.get("to") in (slug, "*") and m["ts"] > since_ts and m.get("by") != slug]

    def current_queue(self, slug):
        return {}

    def queue(self, slug):
        return []


class WaitProven(unittest.TestCase):
    def test_a_pending_target_proves_the_wait_and_resolved_or_unknown_do_not(self):
        st = {"state": "waiting", "sub": "local-ci", "target": "job:example", "ts": ago(200)}
        for answer, proven in ((True, True), (False, False), (None, False)):
            with patch.object(providers, "resolve", return_value=(answer, "x")):
                self.assertEqual(state.wait_proven(SPEC, View(), "role", st)[0], proven, answer)

    def test_a_job_whose_newest_alert_is_a_stall_does_not_prove_the_wait(self):
        import json
        import tempfile
        import jobs
        st = {"state": "waiting", "sub": "research-proto", "target": "job:example", "ts": ago(45)}
        stall = {"n": 2, "ts": ago(50), "kind": "stall", "idle_min": 12.0}
        match = {"n": 1, "ts": ago(60), "kind": "match", "count": 1, "line": "x"}
        with tempfile.TemporaryDirectory() as d:
            meta = os.path.join(d, "meta")
            for host in ("", "hostb"):
                for spec, alerts, proven in (({"stall_min": 12}, [match, stall], False),
                                             ({"stall_min": 12}, [stall, dict(match, n=3)], True),
                                             ({"stall_min": 12}, [stall, {"n": 2, "ts": ago(40), "kind": "resumed"}], True),
                                             ({"stall_min": 12}, [], True), ({"re": "x"}, [match], True), (None, [], True)):
                    with open(meta, "w") as fh:
                        json.dump({"alert": spec} if spec else {}, fh)
                    remote = {"alerts": alerts} if host else {}
                    with patch.object(providers, "resolve", return_value=(True, "active")), \
                            patch.object(jobs, "paths", return_value={"meta": meta}), \
                            patch.object(jobs, "find_unit", return_value="shoal-example-role-example"), \
                            patch.object(jobs, "job_host", return_value=host), \
                            patch.object(jobs, "remote_state_cached", return_value=remote), \
                            patch.object(jobs, "host_paths", return_value={"alert": "a"}), \
                            patch.object(jobs, "read_alerts", return_value=alerts):
                        ok, why = state.wait_proven(SPEC, View(), "role", st)
                        self.assertEqual(ok, proven, (host, spec, alerts, why))
                        if not proven:
                            self.assertIn("silent", why)
                        self.assertIs(state.wait_proven(SPEC, View(), "role", st, None, True)[0], proven)

    def test_a_user_wait_is_proven_while_its_ask_is_open_and_unanswered(self):
        st = {"state": "waiting", "sub": "user-auth", "ts": ago(300)}
        self.assertTrue(state.wait_proven(SPEC, View(), "role", st, {"asks": ["Merge it?"]})[0])
        self.assertFalse(state.wait_proven(SPEC, View(), "role", st, {"asks": []})[0])
        reply = View([{"by": "user", "to": "role", "ts": ago(10)}])
        self.assertFalse(state.wait_proven(SPEC, reply, "role", st, {"asks": ["Merge it?"]})[0])

    def test_nothing_is_proven_past_a_day_or_without_the_feature(self):
        st = {"state": "waiting", "sub": "local-ci", "target": "job:example", "ts": ago(1500)}
        with patch.object(providers, "resolve", return_value=(True, "running")):
            self.assertFalse(state.wait_proven(SPEC, View(), "role", st)[0])
            off = types.SimpleNamespace(sid="example", features={})
            self.assertFalse(state.wait_proven(off, View(), "role", dict(st, ts=ago(5)))[0])


class ResearchWindow(unittest.TestCase):
    def test_a_time_target_is_pending_until_then(self):
        self.assertEqual(providers.normalize("time:2026-11-11 02:00")[0], "time:2026-11-11T02:00:00Z")
        self.assertTrue(providers.normalize("time:tonight")[1])
        future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertIs(providers.resolve(f"time:{future}", "role")[0], True)
        self.assertIs(providers.resolve("time:2020-01-01T00:00:00Z", "role")[0], False)

    def test_research_window_needs_a_target_and_a_time_target_needs_research_window(self):
        self.assertIn("research-window wait needs", state.check_target("research-window", "", "role")[2])
        self.assertIn("wait on it as research-window", state.check_target("local-ci", "time:2030-01-01T00:00:00Z", "role")[2])
        self.assertEqual(state.check_target("research-window", "time:2030-01-01T00:00:00Z", "role")[2], "")


class GpuWaits(unittest.TestCase):
    """A research wait on GPUs another role reserved (measured 2026-11-26): `resv:` targets, reservations a holder
    names, and the note to queue a request of one's own."""
    RID = "r11260937-8e64"

    def rows(self, *recs, bad=()):
        return patch.object(pool_reserve, "live_records", return_value=([dict(r) for r in recs], list(bad)))

    def other(self, **kw):
        return dict({"id": self.RID, "for": "example/peer", "state": "held", "host": "hostb", "until": "job:x"}, **kw)

    def test_a_resv_target_is_pending_while_another_roles_reservation_stands(self):
        self.assertEqual(providers.normalize(f"resv:{self.RID}"), (f"resv:{self.RID}", ""))
        self.assertTrue(providers.normalize("resv:tonight")[1], "not a reservation id")
        with self.rows(self.other()):
            self.assertIs(providers.resolve(f"resv:{self.RID}", "role", "example")[0], True)
        with self.rows(self.other(state="waiting", waiting="behind an earlier request")):
            self.assertIs(providers.resolve(f"resv:{self.RID}", "role", "example")[0], True)
        with self.rows(self.other(**{"for": "example/role"})):
            self.assertEqual(providers.resolve(f"resv:{self.RID}", "role", "example"), (False, f"{self.RID} granted on hostb"))
        with self.rows():
            self.assertIs(providers.resolve(f"resv:{self.RID}", "role", "example")[0], False)
        with self.rows(bad=["hostb"]):
            self.assertIsNone(providers.resolve(f"resv:{self.RID}", "role", "example")[0], "a host unread is unknown")
        import role_time
        self.assertEqual(role_time.blocker_event(f"resv:{self.RID}"), "research-window")

    def test_a_time_wait_naming_reservations_is_unproven_once_they_all_end(self):
        st = {"state": "waiting", "sub": "research-window", "target": "time:2099-01-01T00:00:00Z", "ts": ago(100),
              "holder": f"hostb: both GPUs reserved by peer ({self.RID}, back-to-back legs)"}
        with self.rows(self.other()):
            self.assertTrue(state.wait_proven(SPEC, View(), "role", st)[0], "still reserved: the time proves it")
            self.assertEqual(state.named_ended("research-window", st["target"], st["holder"]), ([], ""))
        with self.rows():
            ok, why = state.wait_proven(SPEC, View(), "role", st)
            self.assertFalse(ok)
            self.assertIn(self.RID, why)
            self.assertEqual(state.named_ended("research-window", st["target"], st["holder"])[0], [self.RID])
        with self.rows(bad=["hostb"]):
            self.assertTrue(state.wait_proven(SPEC, View(), "role", st)[0], "unknown is never ended")
        with self.rows():
            self.assertTrue(state.wait_proven(SPEC, View(), "role", dict(st, holder="overnight GPU window"))[0])
            self.assertEqual(state.named_ended("local-ci", "job:x", st["holder"]), ([], ""), "only a research wait on a time")

    def test_a_wait_on_another_roles_reservation_is_told_to_queue_a_request(self):
        holder = f"GPUs reserved by peer ({self.RID})"
        with self.rows(self.other()):
            notes = state.gpu_wait_notes("research-window", "time:2099-01-01T00:00:00Z", holder, "role", "example")
            self.assertEqual(len(notes), 2, notes)
            self.assertIn(f"--target resv:{self.RID}", notes[0])
            self.assertIn("pool reserve --host hostb --resources gpus:<N> --for example/role", notes[1])
            notes = state.gpu_wait_notes("research-window", f"resv:{self.RID}", "peer's run", "role", "example")
            self.assertEqual(len(notes), 1, notes)
            self.assertIn("no pool request of yours is queued", notes[0])
        mine = self.other(id="r11261223-d13b", state="waiting", **{"for": "example/role"})
        with self.rows(self.other(), mine):
            self.assertEqual(len(state.gpu_wait_notes("research-proto", "time:2099-01-01T00:00:00Z", holder, "role",
                                                      "example")), 1, "a request of its own is queued")
        with self.rows(self.other(), bad=["hostc"]):
            self.assertEqual(len(state.gpu_wait_notes("research-window", "time:2099-01-01T00:00:00Z", holder, "role",
                                                      "example")), 1, "a host unread may hold its request")
        with self.rows(self.other()):
            self.assertEqual(state.gpu_wait_notes("research-window", "time:2099-01-01T00:00:00Z", "overnight window",
                                                  "role", "example"), [], "a scheduled window names no reservation")
            self.assertEqual(state.gpu_wait_notes("local-ci", "job:x", holder, "role", "example"), [])

    def test_the_pool_is_read_across_hosts_and_an_unread_host_is_reported(self):
        import pool_cli
        here = {"id": "r11260900-aaaa", "for": "example/peer", "state": "held", "alive": True}
        there = {"id": self.RID, "for": "example/peer", "state": "held", "alive": True}
        gone = {"id": "r11260800-bbbb", "alive": False}
        with patch.object(pool_reserve.config, "server", return_value="hosta"), \
                patch.object(pool_reserve, "report", return_value=[here, gone]), \
                patch.object(pool_cli, "pool_names", return_value=["hosta", "hostb", "hostc"]), \
                patch.object(pool_cli, "gather", return_value={"hostb": {"reservations": [there]},
                                                               "hostc": {"error": "unreachable"}}) as g:
            rows, bad = pool_reserve.live_records()
            self.assertEqual(([(r["id"], r["host"]) for r in rows], bad),
                             ([(here["id"], "hosta"), (self.RID, "hostb")], ["hostc"]))
            g.assert_called_once_with(only=["hostb", "hostc"])
            g.reset_mock()
            pool_reserve.live_records(lambda rs: any(r["id"] == here["id"] for r in rs))
            g.assert_not_called()
        self.assertEqual(pool_reserve.named(f"by peer (r11260730-15d1, then {self.RID}; r11260730-15d1)"),
                         ["r11260730-15d1", self.RID])


def probe(gpus, leases=(), res=(), queue=(), ok=True, vram=None):
    """A synthetic `pool probe`: devices (with `vram` MiB each when given), the lease helper's status and the host's
    reservations."""
    return {"gpus": [dict({"uuid": u}, **({"vram_total_mib": vram} if vram else {})) for u in gpus], "lease": {"ok": ok, "leases": list(leases), "queue": list(queue)},
            "reservations": [dict({"alive": True, "state": "held"}, **r) for r in res]}


def resv(rid, owner, *uuids, **kw):
    return dict({"id": rid, "for": owner, "devices": [{"uuid": u} for u in uuids]}, **kw)


class CapacityFreed(unittest.TestCase):
    """A role in a GPU wait is woken once when GPUs it could use free elsewhere on the pool (measured 2026-12-02: a
    role waiting on one reservation slept about 4 h beside a GPU another reservation freed)."""
    X = "r12020100-aaaa"  # the reservation the role waits on, on hosta
    Y = "r12020200-bbbb"  # another role's, on hostb: released while the role waits
    MINE = "r12020300-cccc"

    def setUp(self):
        import health
        self.health = health
        role = lambda s: types.SimpleNamespace(slug=s, session="sess-" + s, server="")  # noqa: E731
        self.spec = types.SimpleNamespace(sid="example", roles=[role("role"), role("peer")], home="")
        self.states = {"role": {"state": "waiting", "sub": "research-window", "target": f"resv:{self.X}",
                                "holder": "peer's run", "ts": ago(60)}}
        self.view = types.SimpleNamespace(role_state=lambda s: self.states.get(s))
        self.state = {}
        for p in (patch.object(health, "is_local", return_value=True),
                  patch.object(state, "read_wait", side_effect=lambda sid, s: {
                      "target": (self.states.get(s) or {}).get("target"),
                      "since_utc": (self.states.get(s) or {}).get("ts")})):
            p.start()
            self.addCleanup(p.stop)

    def run_(self, probes):
        return [c for c in self.health.capacity_freed(self.spec, self.view, self.state, probes)
                if c["condition"] == "capacity-freed"]

    def pool(self, b_res=(), a_res=None, b_leases=()):
        a = probe(["GPU-a0", "GPU-a1"], res=[resv(self.X, "example/peer", "GPU-a0", "GPU-a1")] if a_res is None else a_res)
        return {"hosta": a, "hostb": probe(["GPU-b0", "GPU-b1"], leases=b_leases, res=b_res)}

    def test_free_view_reads_what_no_request_may_take(self):
        p = probe(["G0", "G1", "G2", "G3"], leases=[{"key": "gpu@G0", "held": True, "holder": "ci-agent"}],
                  queue=[{"key": "gpu", "want": ["G1"], "waiter": "w", "ticket": 7}],
                  res=[resv(self.Y, "other/peer", "G2"), resv(self.MINE, "example/role", "G3", state="waiting"),
                       resv("r12020400-dddd", "other/gone", "G3", alive=False)])
        v = pool_reserve.free_view(p)
        self.assertEqual(sorted(v["busy"]), ["G0", "G1", "G2"], "a waiting request or a dead one holds nothing")
        self.assertEqual((v["busy"]["G2"]["resv"], v["busy"]["G2"]["for"]), (self.Y, "other/peer"))
        whole = probe(["G0", "G1"], leases=[{"key": "gpu", "held": True, "holder": "suite"}])
        self.assertEqual(sorted(pool_reserve.free_view(whole)["busy"]), ["G0", "G1"], "the whole-server lease")
        for bad in ({"error": "unreachable"}, probe(["G0"], ok=False), probe([]), {"pool": False}):
            self.assertIsNone(pool_reserve.free_view(bad), bad)
        after = pool_reserve.free_view(probe(["G0", "G1", "G2", "G3"]))
        self.assertEqual(sorted(pool_reserve.freed(v, after)), ["G0", "G1", "G2"])

    def test_a_gpu_freed_on_another_host_wakes_the_waiting_role_once(self):
        self.assertEqual(self.run_(self.pool(b_res=[resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")])), [],
                         "the first reading only records")
        c = self.run_(self.pool(b_res=[]))
        self.assertEqual([(x["slug"], x["key"].split("@")[0]) for x in c], [("role", "free:hostb")])
        d = c[0]["detail"]
        for want in ("hostb", f"2 device(s) of reservation {self.Y} (other/peer) ended", "2 of 2 GPU(s)",
                     f"resv:{self.X}", "pool reserve --host hostb --resources gpus:1 --for example/role"):
            self.assertIn(want, d)
        self.assertEqual(self.health.LADDERS["capacity-freed"], [(0, "wake")])
        self.assertIn("capacity-freed", self.health.GAP_EXEMPT, "news that spoils is not held by the wake gap")
        again = self.run_(self.pool(b_res=[]))
        self.assertEqual([x["key"] for x in again], [c[0]["key"]], "one instance per freeing event: one wake")
        taken = self.run_(self.pool(b_res=[resv("r12020500-eeee", "other/third", "GPU-b0", "GPU-b1")]))
        self.assertEqual((taken, self.state["gpu_free"]["events"]), ([], []), "taken again: nothing to wake for")

    def test_a_lease_holder_that_ends_frees_capacity_too(self):
        held = [{"key": "gpu@GPU-b1", "held": True, "holder": "shoal-other-peer-train"}]
        self.run_(self.pool(b_leases=held, b_res=[resv(self.Y, "other/peer", "GPU-b0")]))
        c = self.run_(self.pool(b_res=[resv(self.Y, "other/peer", "GPU-b0")]))
        self.assertEqual(len(c), 1)
        self.assertIn("1 device(s) of lease holder shoal-other-peer-train ended", c[0]["detail"])

    def test_a_lease_holder_cycling_its_devices_tells_a_wait_once(self):
        # measured 2026-12-08: one render job's short leases woke a waiting role three times in 65 min
        import datetime
        clock = iter(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=i) for i in range(1000))
        p = patch.object(self.health, "iso", side_effect=lambda: next(clock).strftime("%Y-%m-%dT%H:%M:%SZ"))
        p.start()
        self.addCleanup(p.stop)  # one reading a second: each freeing is its own event, as across quorum runs
        held = [{"key": "gpu@GPU-b1", "held": True, "holder": "shoal-other-peer-render"}]
        mine = [resv(self.Y, "other/peer", "GPU-b0")]
        self.run_(self.pool(b_leases=held, b_res=mine))
        first = self.run_(self.pool(b_res=mine))
        self.assertEqual(len(first), 1)
        self.assertEqual([x["key"] for x in self.run_(self.pool(b_res=mine))], [first[0]["key"]],
                         "the event that told it stays one live condition")
        self.run_(self.pool(b_leases=held, b_res=mine))  # taken again
        self.assertEqual(self.run_(self.pool(b_res=mine)), [], "freed again by the same holder: told already")
        # another holder on that host is news, and a new wait hears of the same holder again
        other = [{"key": "gpu@GPU-b1", "held": True, "holder": "shoal-other-third-train"}]
        self.run_(self.pool(b_leases=other, b_res=mine))
        self.assertEqual(len(self.run_(self.pool(b_res=mine))), 1)
        self.states["role"]["ts"] = ago(1)
        self.run_(self.pool(b_leases=held, b_res=mine))
        self.assertEqual(len(self.run_(self.pool(b_res=mine))), 1, "a new wait")

    def test_a_role_whose_own_reservation_is_granted_waits_on_no_gpu(self):
        # measured 2026-12-08: a research-proto wait on its job, its holder naming its own granted reservation
        self.states["role"] = {"state": "waiting", "sub": "research-proto", "target": "job:train",
                               "holder": f"own run, reservation {self.MINE}", "ts": ago(60)}
        a = [resv(self.MINE, "example/role", "GPU-a0", "GPU-a1")]
        self.run_(self.pool(a_res=a, b_res=[resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")]))
        self.assertEqual(self.run_(self.pool(a_res=a, b_res=[])), [])
        # while its own request still waits, it is a GPU wait as before
        self.state.clear()
        a_wait = [resv(self.MINE, "example/role", state="waiting")]
        self.run_(self.pool(a_res=a_wait, b_res=[resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")]))
        self.assertEqual(len(self.run_(self.pool(a_res=a_wait, b_res=[]))), 1)

    def test_what_the_wait_already_covers_or_cannot_use_wakes_nobody(self):
        # its own target ending is wait-resolved's news
        self.run_(self.pool())
        self.assertEqual(self.run_(self.pool(a_res=[])), [])
        # a wait recorded after the event
        self.state.clear()
        self.run_(self.pool(b_res=[resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")]))
        self.states["role"]["ts"] = "2099-01-01T00:00:00Z"
        self.assertEqual(self.run_(self.pool(b_res=[])), [])
        # a scheduled window names no reservation and queues none: not a GPU wait, and no wait at all drops the readings
        self.states["role"] = {"state": "waiting", "sub": "research-window", "target": "time:2099-01-01T00:00:00Z",
                               "holder": "overnight window", "ts": ago(60)}
        self.state.clear()
        self.run_(self.pool(b_res=[resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")]))
        self.assertEqual(self.run_(self.pool(b_res=[])), [])
        self.states["role"] = {"state": "idle"}
        self.assertEqual(self.run_(self.pool()), [])
        self.assertNotIn("gpu_free", self.state)

    def test_an_own_request_sets_the_need_and_its_host_is_left_to_the_pool(self):
        mine = resv(self.MINE, "example/role", state="waiting", want="gpus:2")
        a_res = [resv(self.X, "example/peer", "GPU-a0", "GPU-a1"), mine]
        b_two = probe(["GPU-b0", "GPU-b1", "GPU-b2"], res=[resv(self.Y, "other/peer", "GPU-b0"),
                                                          resv("r12020600-ffff", "other/third", "GPU-b1")])
        self.run_({"hosta": probe(["GPU-a0", "GPU-a1"], res=a_res), "hostb": b_two})
        one = probe(["GPU-b0", "GPU-b1", "GPU-b2"], res=[resv("r12020600-ffff", "other/third", "GPU-b1"),
                                                         resv("r12020700-abcd", "other/fourth", "GPU-b2")])
        self.assertEqual(self.run_({"hosta": probe(["GPU-a0", "GPU-a1"], res=a_res), "hostb": one}), [],
                         "one free GPU where it needs two")
        two = probe(["GPU-b0", "GPU-b1", "GPU-b2"], res=[resv("r12020700-abcd", "other/fourth", "GPU-b2")])
        c = self.run_({"hosta": probe(["GPU-a0", "GPU-a1"], res=a_res), "hostb": two})
        self.assertEqual(sorted(x["key"].split(":")[-1] for x in c), ["GPU-b0", "GPU-b1"],
                         "both events, now that two stand free (one wake: the quorum merges a role's due conditions)")
        self.assertIn(f"reservation {self.Y} (other/peer) ended", c[0]["detail"] + c[1]["detail"])
        self.assertIn("you need 2", c[0]["detail"])
        self.assertIn(f"your waiting request {self.MINE} on hosta", c[0]["detail"])
        # the host its own request waits on: the pool grants it there in order
        z = resv("r12020800-bcde", "other/fifth", "GPU-a2")
        self.run_({"hosta": probe(["GPU-a0", "GPU-a1", "GPU-a2"], res=[mine, z]), "hostb": two})
        c = self.run_({"hosta": probe(["GPU-a0", "GPU-a1", "GPU-a2"], res=[mine]), "hostb": two})
        self.assertTrue(c and not [x for x in c if x["key"].startswith("free:hosta")], c)

    def test_a_smaller_card_elsewhere_does_not_wake_a_request_for_a_larger_one(self):
        # measured 2026-12-03: two roles waiting on a 32 GB card were woken over and over by 24 GB and 8 GB cards freeing
        # on another host, none of which could hold their work
        mine = resv(self.MINE, "example/role", state="waiting", want="gpus:1")
        big = lambda res: probe(["GPU-a0", "GPU-a1"], res=res, vram=32624.0)  # noqa: E731
        a_res = [resv(self.X, "example/peer", "GPU-a0", "GPU-a1"), mine]
        small = lambda res: probe(["GPU-b0", "GPU-b1"], res=res, vram=24564.0)  # noqa: E731
        self.run_({"hosta": big(a_res), "hostb": small([resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")])})
        self.assertEqual(self.run_({"hosta": big(a_res), "hostb": small([])}), [], "24 GB freed, 32 GB asked")
        same = lambda res: probe(["GPU-c0"], res=res, vram=32624.0)  # noqa: E731
        self.run_({"hosta": big(a_res), "hostb": small([]), "hostc": same([resv(self.Y, "other/peer", "GPU-c0")])})
        c = self.run_({"hosta": big(a_res), "hostb": small([]), "hostc": same([])})
        self.assertEqual([x["key"].split("@")[0] for x in c], ["free:hostc"], "a card as large as its host's wakes it")
        self.assertIn("1 of 1 GPU(s)", c[0]["detail"])
        # no memory reported anywhere: count only, as before
        self.state.clear()
        self.run_({"hosta": probe(["GPU-a0", "GPU-a1"], res=a_res),
                   "hostb": probe(["GPU-b0"], res=[resv(self.Y, "other/peer", "GPU-b0")])})
        self.assertEqual(len(self.run_({"hosta": probe(["GPU-a0", "GPU-a1"], res=a_res), "hostb": probe(["GPU-b0"])})), 1)

    def test_an_unread_host_keeps_its_last_reading_and_frees_nothing(self):
        self.run_(self.pool(b_res=[resv(self.Y, "other/peer", "GPU-b0", "GPU-b1")]))
        self.assertEqual(self.run_({"hosta": self.pool()["hosta"], "hostb": {"error": "unreachable"}}), [])
        self.assertEqual(len(self.run_(self.pool(b_res=[]))), 1, "read again: the change since its last reading")

    def test_the_watcher_delivers_the_facts_past_the_offline_banner(self):
        import ledger_watch
        reason = "GPU capacity freed on hostb at 2026-12-02T02:38:00Z: 1 device(s) of reservation r1 (o/p) ended. " * 2
        text = f"USER OFFLINE since x: {'do not wait ' * 20} || SHOAL-WAKE role@example [capacity-freed]: {reason} || run `shoal next`"
        line = ledger_watch._wake_line("capacity-freed", text)
        self.assertTrue(line.startswith("HEALTH capacity-freed: GPU capacity freed on hostb"), line)
        self.assertIn("(USER OFFLINE: read `next`)", line)
        self.assertNotIn("run `shoal next`", line)
        self.assertEqual(ledger_watch._wake_line("parked-work", text), f"HEALTH parked-work: {text[:159]}…")


class GrantIdle(unittest.TestCase):
    """A role asleep on something else is told once that its reservation was granted and stands unused (measured
    2026-12-19: two cards held 6 min with no job, a line behind them)."""
    RID = "r12190100-aaaa"

    def setUp(self):
        import health
        self.health = health
        role = lambda s: types.SimpleNamespace(slug=s, session="sess-" + s, server="")  # noqa: E731
        self.spec = types.SimpleNamespace(sid="example", roles=[role("role"), role("peer")], home="")
        self.st = {"state": "waiting", "target": "time:2099-01-01T00:00:00Z"}
        self.view = types.SimpleNamespace(role_state=lambda s: self.st if s == "role" else {"state": "active"},
                                          is_idle=lambda s: s == "role" and self.st["state"] == "idle")
        self.state = {}
        for p in (patch.object(health, "is_local", return_value=True), patch.object(state, "read_wait", return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def pool(self, used=(), granted=6, owner="example/role", **kw):
        p = probe(["GPU-a0", "GPU-a1"], res=[resv(self.RID, owner, "GPU-a0", "GPU-a1", granted_utc=ago(granted), **kw),
                                             resv("r12190200-bbbb", "other/third", state="waiting")])
        for g in p["gpus"]:
            g.update(utilization_pct=40.0 if g["uuid"] in used else 0.0, vram_used_mib=57.0)
        return {"hosta": p}

    def run_(self, probes, first_idle=None):
        if first_idle is not None:
            self.state["grant_idle"][self.RID]["idle_since"] = ago(first_idle)
        return self.health.grant_idle(self.spec, self.view, self.state, probes)

    def test_a_grant_unused_in_two_readings_wakes_its_sleeping_owner_once(self):
        self.assertEqual(self.run_(self.pool()), [], "one reading can fall between two loads")
        c = self.run_(self.pool(), first_idle=3)
        self.assertEqual([(x["slug"], x["condition"], x["key"]) for x in c], [("role", "grant-idle", f"grant:{self.RID}")])
        for want in (self.RID, "hosta", "2 GPU(s)", "other/third", "time:2099", f"pool release {self.RID} --host hosta"):
            self.assertIn(want, c[0]["detail"])
        self.assertEqual(self.run_(self.pool())[0]["key"], c[0]["key"], "one instance per reservation: one wake")
        self.assertEqual(self.health.LADDERS["grant-idle"], [(0, "wake")])
        self.assertIn("grant-idle", self.health.GAP_EXEMPT)

    def test_a_card_used_once_ends_the_watch_of_that_reservation(self):
        self.run_(self.pool())
        self.assertEqual(self.run_(self.pool(used=["GPU-a1"]), first_idle=3), [])
        self.assertEqual(self.run_(self.pool()), [], "idle after use is the GPU watch's matter")
        self.assertIn("used", self.state["grant_idle"][self.RID])

    def test_a_reservation_first_read_long_after_its_grant_is_left_alone(self):
        self.run_(self.pool(granted=30))
        self.assertIn("used", self.state["grant_idle"][self.RID], "it may have been used before the first reading")

    def test_who_is_not_told(self):
        self.run_(self.pool(granted=3))
        self.assertEqual(self.run_(self.pool(granted=3), first_idle=3), [], "a launcher has 4 min to load its model")
        self.st["target"] = "job:prep"
        self.assertEqual(self.run_(self.pool(granted=6)), [], "its job may still be preparing")
        self.assertEqual(len(self.run_(self.pool(granted=11))), 1)
        self.st["target"] = f"resv:{self.RID}"
        self.assertEqual(self.run_(self.pool(granted=11)), [], "its own wait tells it of the grant")
        self.st = {"state": "active"}
        self.assertEqual(self.run_(self.pool(granted=11)), [], "at work")
        self.st = {"state": "idle"}
        self.assertIn("Your sleep status", self.run_(self.pool(granted=11))[0]["detail"])
        self.assertEqual(self.run_(self.pool(granted=11, state="waiting")), [], "not granted")

    def test_an_unmeasured_card_or_an_unread_host_says_nothing(self):
        self.run_(self.pool())
        self.assertEqual(self.run_({"hosta": {"error": "unreachable"}}, first_idle=3), [])
        self.assertIn(self.RID, self.state["grant_idle"], "unread is not gone")
        p = self.pool()
        for g in p["hosta"]["gpus"]:
            g["utilization_pct"] = None
        self.assertEqual(self.run_(p), [])
        self.assertEqual(len(self.run_(self.pool())), 1, "a missing metric is neither use nor idleness")
        self.run_({"hosta": probe(["GPU-a0"])})
        self.assertEqual(self.state["grant_idle"], {}, "an ended reservation is forgotten")


class GpuWaitHint(unittest.TestCase):
    def test_plain_mail_to_a_research_wait_gets_the_request_hint(self):
        import ledger_cli
        st = {"state": "waiting", "sub": "research-window"}
        target = types.SimpleNamespace(slug="role")
        with patch.object(ledger_cli, "View") as v:
            v.return_value.role_state.return_value = st
            hint = ledger_cli._gpu_wait_hint(SPEC, None, target, "peer", "info")
            self.assertIn("--kind request --ack", hint)
            self.assertIn("research-window wait", hint)
            for by, kind in (("peer", "request"), ("user", "info"), ("shoal", "info")):
                self.assertEqual(ledger_cli._gpu_wait_hint(SPEC, None, target, by, kind), "", (by, kind))
            self.assertEqual(ledger_cli._gpu_wait_hint(SPEC, None, None, "peer", "info"), "")
            v.return_value.role_state.return_value = {"state": "waiting", "sub": "local-ci"}
            self.assertEqual(ledger_cli._gpu_wait_hint(SPEC, None, target, "peer", "info"), "")


class ProvenBlockers(unittest.TestCase):
    def q(self, blocker, since):
        return {"next": ["repo#1:fix"], "next_blocked": {"repo#1": blocker}, "next_blocked_meta": {"repo#1": {"since": since}}}

    def test_an_upstream_blocker_its_provider_shows_pending_lasts_a_day(self):
        q = self.q("upstream:gh-issue:owner/repo#9", ago(800))
        with patch.object(providers, "resolve", return_value=(True, "open")):
            self.assertEqual(blockers.check(SPEC, View(), "role", q, "repo#1", q["next_blocked"]["repo#1"], q["next_blocked_meta"]["repo#1"])[0], "live")
            q = self.q("upstream:gh-issue:owner/repo#9", ago(1500))
            self.assertEqual(blockers.check(SPEC, View(), "role", q, "repo#1", q["next_blocked"]["repo#1"], q["next_blocked_meta"]["repo#1"])[0], "expired")
        q = self.q("upstream:gh-issue:owner/repo#9", ago(800))
        self.assertEqual(blockers.check(SPEC, View(), "role", q, "repo#1", q["next_blocked"]["repo#1"], q["next_blocked_meta"]["repo#1"], live=False)[0], "unknown")

    def test_the_items_own_run_is_a_checkable_blocker(self):
        for b in ("job:suite12", "gh-run:owner/repo:123", "az-build:45", "time:2030-01-01T02:00:00Z"):
            self.assertEqual((blockers.kind(b), blockers.provider_target(b)), ("run", b), b)
        self.assertEqual(blockers.kind("jobber:repo#1"), "role", "only the provider kinds themselves")
        q = self.q("job:suite12", ago(800))
        for answer, want in ((True, "live"), (False, "resolved")):
            with patch.object(providers, "resolve", return_value=(answer, "x")):
                self.assertEqual(blockers.check(SPEC, View(), "role", q, "repo#1", "job:suite12", q["next_blocked_meta"]["repo#1"])[0], want)
        self.assertEqual(blockers.cleared({"repo#1": "resolved: unit exited rc=0"}, q), {"repo#1": "resolved: unit exited rc=0"},
                         "a run that ended is news for its role, as a cleared peer item is")
        import role_time
        self.assertEqual([role_time.blocker_event(b) for b in ("job:x", "gh-run:o/r:1", "time:2030-01-01T00:00:00Z", "hold:x")],
                         ["local-ci", "remote-ci", "research-window", "hold"])

    def test_a_hold_still_expires_on_its_own_age(self):
        q = self.q("hold:waiting for a decision", ago(300))
        self.assertEqual(blockers.check(SPEC, View(), "role", q, "repo#1", q["next_blocked"]["repo#1"], q["next_blocked_meta"]["repo#1"])[0], "expired")


class Orders(unittest.TestCase):
    """`order:<role>[:<why>]`: an item that rests on purpose until a role asks for it."""

    def setUp(self):
        roles = {n: types.SimpleNamespace(slug=n, parked={}, session="s") for n in ("lead", "role", "peer")}
        self.roles = roles
        self.spec = types.SimpleNamespace(sid="example", features={"blockers": True}, roles=list(roles.values()), role=roles.get)

    def view(self, msgs=(), offers=(), queues=None):
        v = View(msgs)
        v.queue = lambda slug: [o for o in offers if o["to"] == slug]
        v.current_queue = lambda slug: (queues or {}).get(slug)
        return v

    def q(self, blocker="order:lead:a new dataset", since=300):
        return {"next": ["repo#1:fix"], "next_blocked": {"repo#1": blocker}, "next_blocked_meta": {"repo#1": {"since": ago(since), "first": ago(since)}}}

    def check(self, view, since=300, blocker="order:lead:a new dataset", live=True):
        q = self.q(blocker, since)
        return blockers.check(self.spec, view, "role", q, "repo#1", blocker, q["next_blocked_meta"]["repo#1"], live=live)

    def msg(self, by="lead", kind="request", age=10, to="role"):
        return {"id": "m1", "by": by, "to": to, "kind": kind, "ts": ago(age)}

    def test_it_names_its_role(self):
        self.assertEqual([blockers.orderer(b) for b in ("order:lead", "order:lead:why: so", "hold:x", "lead:repo#1")], ["lead", "lead", "", ""])
        self.assertEqual(blockers.kind("order:lead"), "order")

    def test_it_outlives_a_hold_and_gets_one_look_a_day(self):
        for live in (True, False):
            self.assertEqual(self.check(self.view(), 300, live=live)[0], "live")
            self.assertEqual(self.check(self.view(), 1430, live=live)[0], "live")
            self.assertEqual(self.check(self.view(), 1450, live=live)[0], "expired")
        self.assertEqual(blockers.long_holds(self.spec, self.q(since=1000)), [], "never a question for the maintainer")

    def test_only_a_later_request_or_offer_of_that_role_clears_it(self):
        self.assertEqual(self.check(self.view([self.msg()]))[0], "resolved")
        offer = {"by": "lead", "to": "role", "item": "repo#1", "ts": ago(5)}
        self.assertEqual(self.check(self.view(offers=[offer]))[0], "resolved")
        for m in (self.msg(kind="info"), self.msg(by="peer"), self.msg(age=400), self.msg(to="peer")):
            self.assertEqual(self.check(self.view([m]))[0], "live", m)
        self.assertEqual(self.check(self.view(offers=[dict(offer, by="peer")]))[0], "live")
        self.assertEqual(blockers.cleared({"repo#1": "resolved: lead sent a request"}, self.q()), {"repo#1": "resolved: lead sent a request"})

    def test_a_role_that_cannot_order_ends_the_rest(self):
        self.assertEqual(self.check(self.view(), blocker="order:nobody")[0], "expired")
        self.assertEqual(self.check(self.view(), blocker="order:role")[0], "expired", "never its own word")
        self.roles["lead"].parked, self.roles["lead"].session = {"at": ago(1)}, ""
        self.assertEqual(self.check(self.view())[0], "expired")

    def test_the_named_role_sees_who_rests_on_its_word(self):
        v = self.view(queues={"role": self.q()})
        got = blockers.orders_awaited(self.spec, v, "lead")
        self.assertEqual([(o["role"], o["item"], o["why"]) for o in got], [("role", "repo#1", "a new dataset")])
        self.assertEqual(blockers.orders_awaited(self.spec, v, "peer"), [])
        self.assertEqual(blockers.orders_awaited(self.spec, self.view([self.msg()], queues={"role": self.q()}), "lead"), [], "already asked")
        self.roles["role"].parked, self.roles["role"].session = {"at": ago(1)}, ""
        self.assertEqual(blockers.orders_awaited(self.spec, v, "lead"), [], "a parked role takes no order")

    def test_other_readers(self):
        import role_time
        self.assertEqual(role_time.blocker_event("order:lead"), "session-blocked")
        import ui_board
        p = ui_board.progress("order:lead:a CI run")
        self.assertEqual((p["state"], p["why"], p["on"]), ("blocked", "issue", "lead"))


class AgentState(unittest.TestCase):
    role = types.SimpleNamespace(fill="assigned")

    def state(self, role_status="idle", sub="", st=None, q=None, reasons=(), sess="idle", wait_done=False, stale=None):
        return ui_status.agent_state(self.role, role_status, sub, st or {}, q or {}, list(reasons), sess, wait_done, stale)

    def test_groups(self):
        self.assertEqual(self.state(q={"asks": ["Merge it?"]}, reasons=["parked"])["group"], "needs-you")
        self.assertEqual(self.state(reasons=["parked"])["state"], "parked")
        self.assertEqual(self.state(reasons=["no-work"])["state"], "no-work")
        self.assertEqual(self.state(role_status="waiting", sub="local-ci", reasons=["restart-held"])["group"], "needs-you")
        self.assertEqual(self.state(role_status="active", sess="working")["group"], "working")
        self.assertEqual(self.state(role_status="waiting", sub="research-window", st={"target": "time:x"})["group"], "waiting")
        self.assertEqual(self.state(role_status="waiting", sub="upstream")["group"], "blocked")
        self.assertEqual(self.state(role_status="waiting", sub="local-ci", reasons=["wake-held"], wait_done=True)["group"], "needs-you")
        blocked = {"next": ["a#1:fix"], "next_blocked": {"a#1": "upstream:gh-issue:o/r#2"}}
        self.assertEqual(self.state(q=blocked)["state"], "blocked: upstream")
        held = {"next": ["a#1:fix"], "next_blocked": {"a#1": "hold:the maintainer's order"}}
        self.assertEqual(self.state(q=held)["group"], "held")

    def test_an_ask_beside_a_ci_wait_says_both(self):
        s = self.state(role_status="waiting", sub="remote-ci", q={"asks": ["Refresh the key?"]})
        self.assertEqual((s["group"], s["state"]), ("needs-you", "asked"))
        self.assertTrue(s["detail"].startswith("also waiting remote-ci; Refresh"), s["detail"])

    def test_a_turn_running_reads_working_over_an_ask(self):
        s = self.state(role_status="waiting", sub="remote-ci", q={"asks": ["Merge 95?"]}, sess="working")
        self.assertEqual((s["group"], s["state"], s["detail"]), ("working", "working", "asks you: Merge 95?"))
        s = self.state(role_status="waiting", sub="remote-ci", q={"asks": ["Merge 95?"]}, sess="idle")
        self.assertEqual((s["group"], s["state"]), ("needs-you", "asked"), "back to needs you once the turn ends")

    def test_the_ledger_explains_a_stop_claude_reads_as_blocked(self):
        f = ui_status.ledger_explains_stop
        both = {"next": ["a#1:fix", "a#2:fix"], "next_blocked": {"a#1": "upstream:gh-issue:o/r#2", "a#2": "hold:x"}}
        self.assertTrue(f("waiting", {}), "a recorded wait")
        self.assertTrue(f("idle", both), "a blocker on every next item")
        self.assertFalse(f("idle", dict(both, next_blocked={"a#1": "upstream:gh-issue:o/r#2"})), "one item is free")
        self.assertFalse(f("idle", dict(both, active="a#3:fix")), "an active item it stopped on")
        self.assertFalse(f("idle", {}), "nothing recorded: Claude's reading stands")
        held = {"asks_held": [{"ask": "Post the draft?", "until": "maintainer"}]}
        self.assertTrue(f("idle", held), "only asks the maintainer held: nothing to answer now")
        self.assertFalse(f("idle", dict(held, asks=["Merge 95?"])), "an open ask beside them still needs you")
        self.assertFalse(f("idle", dict(held, active="a#3:fix")), "an active item it stopped on")
        s = self.state(role_status="idle", sub="", q=held, sess="blocked")
        self.assertNotEqual(s["group"], "needs-you", s)

    def test_a_restart_ready_role_in_auto_mode_needs_nobody(self):
        import context
        role = types.SimpleNamespace(slug="r")
        for mode, over, want in (("auto", False, ("auto", False)), ("auto", True, ("auto", True)),
                                 ("page", False, ("page", False))):
            with patch.object(context, "mode", return_value=mode), \
                    patch.object(context, "over", return_value=1 if over else None):
                self.assertEqual(ui_status._ctx_restart(SPEC, role), want)

    def test_a_blocker_past_its_daily_look_stays_blocked(self):
        q = {"next": ["a#1:fix"], "next_blocked": {"a#1": "peer:o/r#3"}}
        s = self.state(q=q, reasons=["parked-work"], stale={"a#1": "expired: recorded 1500m ago"})
        self.assertEqual((s["group"], s["state"]), ("blocked", "blocked: role"))
        self.assertIn("daily re-check due", s["detail"])
        s = self.state(q=q, reasons=["parked-work"], stale={"a#1": "resolved: done"})
        self.assertEqual(s["state"], "work-due")


class RoutedCard(unittest.TestCase):
    def test_seat_ids(self):
        argv = ["/x/shoal-ui", "view", "--harness", "codex", "--session", "old", "--label", "seat", "--stub"]
        self.assertEqual(ui_app.seat_ids(argv), ("codex", "old"))
        self.assertIsNone(ui_app.seat_ids(["codex", "resume", "old"]))


if __name__ == "__main__":
    unittest.main()
