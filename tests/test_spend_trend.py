#!/usr/bin/env python3
"""Daily spend baselines, version compatibility and one quiet operator note."""

import selftest_env  # noqa: F401
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_unlinked_reply import HealthFixture
import config
import context_cost
import spend_trend

TODAY = dt.datetime.now(dt.timezone.utc).date()
DAY = TODAY - dt.timedelta(days=1)


class Check(HealthFixture):
    def setUp(self):
        super().setUp()
        for guard in (patch.object(config, "data_root", return_value=self.root),
                      patch.object(config, "server", return_value="host-a"),
                      patch.object(config, "operator_seats", return_value=["ops", "backup"]),
                      patch.object(context_cost, "specs", return_value={self.sid: self.spec})):
            guard.start()
            self.addCleanup(guard.stop)

    def snapshot(self, offset, *, version=3, **changes):
        day = DAY - dt.timedelta(days=offset)
        row = {"id": self.spec.role("lead").session, "name": f"lead@{self.sid.rsplit('-', 2)[0]}",
               "kind": "role", "calls": 10, "active_hours": 2, "cost_eq_m": 0.1}
        if version == 3:
            by_tool = dict.fromkeys((label for label, *_ in context_cost.TOOL_CLASSES), 0)
            by_tool.update({"other": 0.8, "shoal next": 0.2})
            row.update(shoal=self.sid, slug="lead", spend_tokens=100_000,
                       by_tool=by_tool, first_ctx_k=20, one_tool_share=0.5)
        row.update(changes)
        path = Path(context_cost.snapshot_path(day))
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"v": version, "host": "host-a", "sessions": [row]}))
        return path

    def notes(self):
        return [e for e in self.view().msgs if e.get("spend_day")]

    def test_flat_week_and_short_baseline_are_silent(self):
        for i in (0, 1, 2):
            self.snapshot(i, spend_tokens=300_000 if i == 0 else 100_000)
        self.assertFalse(spend_trend.alert(spend_trend.trend(last=DAY)["roles"][0]))
        for i in range(8):
            self.snapshot(i)
        self.run_health(2)
        self.assertEqual(self.notes(), [])
        self.assertTrue(Path(context_cost.snapshot_path(DAY) + ".checked").is_file())

    def test_v2_v3_mix_and_one_message_for_multiple_crossings(self):
        self.snapshot(4, version=2)
        for i in (1, 2, 3):
            self.snapshot(i)
        by_tool = {"shoal next": 0.5, "other": 0.5}
        self.snapshot(0, spend_tokens=200_000, first_ctx_k=40, by_tool=by_tool)
        doc = spend_trend.trend(last=DAY)
        self.assertEqual([d["v"] for d in doc["days"]], [2, 3, 3, 3, 3])
        old = doc["days"][0]["harnesses"][0]
        self.assertEqual(old["cost_per_call_k"], 10)
        self.assertIsNone(old["by_tool"])
        [role] = doc["roles"]
        self.assertEqual(role["samples"]["cost_per_call_k"], 4)
        self.assertEqual(role["samples"]["by_tool"], 3)
        self.assertEqual(role["median"]["first_ctx_k"], 20)
        self.run_health(2)
        [note] = self.notes()
        self.assertEqual((note["to"], note["kind"]), ("ext:ops", "note"))
        self.assertEqual(self.wakes, [])
        for text in ("lead@", "M/hour 0.1 vs 0.05", "k/call 20 vs 10", "first context k 40 vs 20",
                     "shoal next share % 50 vs 20", "dearer work"):
            self.assertIn(text, note["text"])
        Path(context_cost.snapshot_path(DAY) + ".checked").unlink()  # retry after ledger append but before marker
        self.run_health()
        self.assertEqual(self.notes(), [note])

    def test_more_calls_at_flat_unit_cost_and_health_opt_out(self):
        for i in (1, 2, 3):
            self.snapshot(i)
        self.snapshot(0, calls=20, spend_tokens=200_000)
        self.spec.features["health"]["spend_check"] = False
        self.run_health()
        self.assertEqual(self.notes(), [])
        self.spec.features["health"]["spend_check"] = True
        self.run_health()
        [note] = self.notes()
        self.assertIn("more work", note["text"])
        self.assertIn("Calls/hour 10 vs 5", note["text"])

    def test_small_shares_are_silent_and_the_label_follows_the_cost(self):
        def shares(**kw):
            return {label: kw.get(label.split()[-1].replace("/", "_"), 0) for label, *_ in context_cost.TOOL_CLASSES}
        for i in (1, 2, 3):
            self.snapshot(i, by_tool=shares(next=0.003, msg=0.01, other=0.987))
        self.snapshot(0, by_tool=shares(next=0.006, msg=0.04, other=0.954))
        self.assertEqual(spend_trend.alert(spend_trend.trend(last=DAY)["roles"][0]), "")
        self.snapshot(0, by_tool=shares(next=0.04, msg=0.05, other=0.91), spend_tokens=80_000)
        text = spend_trend.alert(spend_trend.trend(last=DAY)["roles"][0])
        self.assertIn("coordination share % 9 vs 1.3", text)
        self.assertIn("same cost per call", text)
        self.assertNotIn("dearer", text)

    def test_custom_creep_threshold_and_rolling_seven_days(self):
        for i in (1, 2, 7):
            self.snapshot(i)
        self.snapshot(8, spend_tokens=1)
        self.snapshot(0, spend_tokens=130_000)
        [role] = spend_trend.trend(last=DAY)["roles"]
        self.assertEqual(role["earlier_days"], 3)
        self.assertIn("k/call 13 vs 10", spend_trend.alert(role))
        self.spec.features["health"]["spend_creep_pct"] = 35
        self.run_health()
        self.assertEqual(self.notes(), [])

    def test_cli_modes_and_unmeasured_summary(self):
        self.snapshot(0, harness="muse", measured=False, unit="tokens")
        import cli
        for args in (["--trend"], ["--trend", "--days", "1", "--json"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["context-report", *args]), 0)
            if "--json" in args:
                doc = json.loads(out.getvalue())
                self.assertEqual(doc["since"], DAY.isoformat())
                [harness] = doc["days"][0]["harnesses"]
                self.assertIsNone(harness["cost_per_call_k"])
                self.assertEqual(harness["measured"], 0)
            else:
                self.assertIn("not measured", out.getvalue())
                self.assertIn((TODAY - dt.timedelta(days=8)).isoformat(), out.getvalue())


if __name__ == "__main__":
    unittest.main()
