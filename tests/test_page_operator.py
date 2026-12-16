#!/usr/bin/env python3
"""A health page goes to the operator seat first; the maintainer gets what only they can act on, and what the seat leaves.

Measured 2026-12-16: nine pushes reached the maintainer's phone in two hours and one of them needed them.

Synthetic throughout: a scratch ledger, fake sessions, no harness CLI, no network."""
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_unlinked_reply import HealthFixture, ago  # noqa: E402
import config  # noqa: E402
import health  # noqa: E402
from roles import state_dir  # noqa: E402


class Seat(HealthFixture):
    def setUp(self):
        super().setUp()
        self.pushed = []
        self.active = 0.0  # minutes since the seat's last activity; None: not saved here, or unreadable
        for p in (patch.object(config, "operator_seats", lambda: ["ops"]),
                  patch.object(health, "deliver_page", lambda spec, text: self.pushed.append(text) or "+ntfy"),
                  patch.object(health, "seat_activity", lambda label: None if self.active is None else
                               health.parse(ago(self.active)).timestamp())):
            p.start()
            self.addCleanup(p.stop)

    def seat_mail(self):
        return [m for m in self.view().msgs if m.get("to") == "ext:ops" and m.get("kind") == "health"]

    def shift(self, minutes):
        """The same state, `minutes` later: every page on record is that much older."""
        p = os.path.join(state_dir(self.sid), "health.json")
        st = json.load(open(p))
        for rec in st.get("operator_pages") or []:
            rec["ts"] = ago(minutes)
        json.dump(st, open(p, "w"))

    def test_a_ladders_page_is_the_seats_and_the_maintainers_once_it_is_left_open(self):
        r = self.request()
        self.run_health(4)
        self.assertEqual(len(self.seat_mail()), 1)
        self.assertIn(r["id"], self.seat_mail()[0]["text"])
        self.assertEqual((self.pages(), self.pushed), ([], []))
        self.shift(59)
        self.run_health()
        self.assertEqual(self.pushed, [], "inside the hour it is the seat's")
        self.shift(61)
        out = self.run_health(2)
        self.assertEqual(len(self.pages()), 1, out)
        self.assertEqual(len(self.pushed), 1, "once")
        self.assertIn(r["id"], self.pushed[0])
        self.assertIn("after it was mailed to the operator seat ops, unanswered", self.pushed[0])

    def test_a_page_that_cleared_or_was_answered_never_reaches_the_maintainer(self):
        r = self.request()
        self.run_health(4)
        self.msg("lead", "asker", 1, re=r["id"], kind="ack")
        self.shift(61)
        self.run_health()
        self.assertEqual(self.pushed, [], "its condition cleared")
        self.request()
        self.run_health(4)
        self.assertEqual(len(self.seat_mail()), 2)
        self.msg("ext:ops", "lead", 1, re=self.seat_mail()[-1]["id"], text="leave it: the lead is in a decision window")
        self.shift(61)
        self.run_health()
        self.assertEqual(self.pushed, [], "the seat answered it")

    def test_a_seat_that_is_down_costs_one_page_a_silence(self):
        self.msg("shoal", "ext:ops", 70, kind="health", text="GUARD-STOP a job on host-b")  # no ladder, another host
        self.run_health()
        self.assertEqual(self.pushed, [], "it worked since")
        self.active = 90
        self.run_health(2)
        self.assertEqual(len(self.pushed), 1, self.pushed)
        self.assertIn("the operator seat ops on", self.pushed[0])
        self.assertIn("1 health page(s) wait for it, the first: GUARD-STOP a job on host-b", self.pushed[0])
        self.active = 1
        self.run_health()
        self.msg("shoal", "ext:ops", 65, kind="health", text="GUARD-STOP another")
        self.active = None
        self.run_health()
        self.assertEqual(len(self.pushed), 2, "a new silence; one that cannot be read counts as one")

    def test_offline_it_is_the_seats_at_once_and_the_rest_waits(self):
        self.led.append("user", "system", _commit=False, mode="user-offline", state="on",
                        proxy=[{"label": "ops", "host": config.server()}])
        self.request()
        self.run_health(4)
        self.assertEqual(len(self.seat_mail()), 1, "not deferred to the return")
        self.shift(61)
        self.run_health()
        self.assertEqual(self.pushed, [], "deferred")
        self.offline("off")
        self.run_health()
        self.assertEqual(len(self.pushed), 1)
        self.assertTrue(self.pushed[0].startswith("1 pages deferred while offline: "), self.pushed)

    def test_without_a_seat_or_with_the_setting_off_it_is_a_maintainer_page(self):
        with patch.object(config, "operator_seats", lambda: []):
            self.assertEqual(health.page_operator(self.spec, "a", {}), "page+ntfy")
        self.spec.features["health"]["operator_page_min"] = 0
        self.assertEqual(health.page_operator(self.spec, "b", {}), "page+ntfy")
        self.assertEqual((self.pages(), self.pushed, self.seat_mail()), (["a", "b"], ["a", "b"], []))

    def test_what_only_the_maintainer_can_do_is_theirs(self):
        conds = [dict(slug="lead", condition="host-silent", key="k", since=ago(5), detail="host-b is silent"),
                 dict(slug="lead", condition="wait-expired", key="k", since=ago(130), detail="its wait expired"),
                 dict(slug="lead", condition="parked-live", key="k", since=ago(60), detail="parked and running")]
        self.led.append("lead", "state", _commit=False, state="waiting", sub="user-auth", holder="maintainer: merge?")
        with patch.object(health, "evaluate", lambda *a: [dict(c) for c in conds]):
            self.run_health(4)
        self.assertEqual(sorted(t.split(" (woken")[0] for t in self.pushed if not t.startswith("roles waiting")),
                         ["lead: host-b is silent", "lead: its wait expired"])
        self.assertEqual([m["text"] for m in self.seat_mail()], ["lead: parked and running"])

    def test_a_restart_that_keeps_failing_is_escalated_while_it_fails(self):
        rec = {"state": "failed", "fails": 3, "paged": "x"}
        st = {"operator_pages": [{"ts": ago(61), "ids": ["1"], "text": "lead: its restart has failed 3 times",
                                  "ladder": "restart|lead", "seats": "ops"}]}
        with patch.object(health, "restart_record", lambda sid, slug: dict(rec)):
            out = health.escalate_operator_pages(self.spec, self.view(), st, set())
        self.assertEqual(out, ["page+ntfy"])
        self.assertEqual(st["operator_pages"], [])
        st = {"operator_pages": [{"ts": ago(61), "ids": ["1"], "text": "x", "ladder": "restart|lead", "seats": "ops"}]}
        with patch.object(health, "restart_record", lambda sid, slug: {}):
            self.assertEqual(health.escalate_operator_pages(self.spec, self.view(), st, set()), [])


if __name__ == "__main__":
    unittest.main()
