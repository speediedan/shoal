#!/usr/bin/env python3
"""The compaction window of the Claude sessions shoal starts, and the context report's measured figures.

On 2026-12-14 a client update took Claude Code's default auto-compact window from 1M to 400k. Sessions then compacted
near 367k, so a 400k handover limit never fired, and `context-report` neither showed it nor used the size fresh sessions
really start at.

Synthetic throughout: a fake launcher, scratch transcripts and telemetry, no harness CLI, no network."""

import selftest_env  # noqa: F401
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path.insert(0, str(PACKAGE))
_SCRATCH = tempfile.mkdtemp(prefix="shoal-compact-test-")
os.environ["SHOAL_DATA_ROOT"] = os.path.join(_SCRATCH, "data")
_CONFIG = os.path.join(_SCRATCH, "host.toml")
open(_CONFIG, "w").close()
os.environ["SHOAL_CONFIG"] = _CONFIG
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [], "opencode": {}})
import backends  # noqa: E402
import config  # noqa: E402
import context  # noqa: E402
import context_cost  # noqa: E402
import doctor  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def handover_cfg(value):
    return patch.object(config, "file_values", lambda: {} if value is None else {"handover": {"claude_compact_k": value}})


class Window(unittest.TestCase):
    def launch(self, answers):
        calls = []

        def fake(name, args, **kw):
            calls.append(args)
            rc, out = answers[len(calls) - 1]
            return subprocess.CompletedProcess(args, rc, out, "")
        with patch.object(backends, "run_harness", fake), patch.object(backends.claude_daemon, "ensure", lambda *a: None):
            try:
                got = backends.ClaudeBackend().create("t", _SCRATCH, brief="the brief", name="r-r1", model="m", effort="high")
            except RuntimeError as exc:
                got = exc
        return got, calls

    def test_config(self):
        for value, want in ((None, 600), (700, 700), ("800", 800), (0, 0), (-5, 0), (40, 100), ("x", 600), (True, 600), ("", 600)):
            with self.subTest(value=value), handover_cfg(value):
                self.assertEqual(config.claude_compact_k(), want)

    def test_a_new_session_gets_the_window_before_its_brief(self):
        with handover_cfg(None):
            got, calls = self.launch([(0, "backgrounded · abcd1234 · r-r1")])
        self.assertEqual(got, "abcd1234")
        self.assertEqual(calls, [["--bg", "-n", "r-r1", "--model", "m", "--effort", "high", "--autocompact", "600000", "the brief"]])

    def test_zero_leaves_the_clients_default(self):
        with handover_cfg(0):
            _, calls = self.launch([(0, "backgrounded · abcd1234")])
        self.assertNotIn("--autocompact", calls[0])

    def test_a_client_without_the_option_is_started_without_it(self):
        with handover_cfg(None):
            got, calls = self.launch([(1, "error: unknown option '--autocompact'"), (0, "backgrounded · abcd1234")])
        self.assertEqual(got, "abcd1234")
        self.assertEqual(calls[1], ["--bg", "-n", "r-r1", "--model", "m", "--effort", "high", "the brief"])

    def test_any_other_failure_is_not_tried_again(self):
        with handover_cfg(None):
            got, calls = self.launch([(1, "error: not signed in")])
        self.assertIsInstance(got, RuntimeError)
        self.assertEqual(len(calls), 1)


class Doctor(unittest.TestCase):
    def spec(self, limits):
        roles = [Role(slug="a", ecosystem="claude", title="a"), Role(slug="b", ecosystem="claude", title="b"),
                 Role(slug="c", ecosystem="codex", title="c")]
        return ShoalSpec(sid="cw-20260101-000000", roles=roles, features={"health": {"context_restart_k": limits}})

    def test_limits_at_or_above_the_compaction_point(self):
        spec = self.spec({"*": 567, "b": 566})
        with handover_cfg(None):
            self.assertEqual(context.compaction_k(), 567)
            self.assertEqual(context.above_compaction(spec), ["a 567k"])  # c is not Claude, b is below
        with handover_cfg(0):
            self.assertEqual(context.above_compaction(spec), [])  # the client's own window: not known

    def test_doctor_warns(self):
        seen = []
        d = doctor.Doc()
        d.warn = lambda name, detail="": seen.append((name, detail))
        with handover_cfg(400), patch.object(doctor, "timer_state", lambda sid: []):
            doctor.group_checks(d, self.spec({"*": 400, "b": 300}), "spec.json", 60)
        said = [x for n, x in seen if n == "compaction window"]
        self.assertEqual(len(said), 1)
        self.assertIn("a 400k", said[0])
        self.assertNotIn("b 300k", said[0])


class Report(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(dir=_SCRATCH)
        self.data = tempfile.mkdtemp(dir=_SCRATCH)
        os.makedirs(os.path.join(self.home, "projects", "p"))
        for p in (patch.object(context_cost, "claude_dirs", lambda: [self.home]),
                  patch.object(config, "data_root", lambda: self.data),
                  patch.object(context_cost, "names", lambda: {"aaaa": {"name": "a-r3", "job": "aaaa", "kind": "job"},
                                                               "bbbb": {"name": "other@shoal", "job": "bbbb", "kind": "role"}})):
            p.start()
            self.addCleanup(p.stop)

    def transcript(self, sid, contexts, compact=()):
        rows = []
        for i, k in enumerate(contexts):
            ts = (NOW - dt.timedelta(minutes=60 - i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            if i in compact:
                rows.append({"type": "system", "subtype": "compact_boundary", "timestamp": ts, "content": "Conversation compacted",
                             "compactMetadata": {"trigger": "auto", "preTokens": 368000}})
            rows.append({"type": "assistant", "timestamp": ts, "message": {"id": f"m{i}", "model": "claude-x", "usage": {
                "input_tokens": 0, "cache_read_input_tokens": k * 1000, "cache_creation_input_tokens": 0, "output_tokens": 1}}})
        with open(os.path.join(self.home, "projects", "p", f"{sid}.jsonl"), "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")

    def first_turn(self, slug, k, days_ago=0.0):
        t = NOW - dt.timedelta(days=days_ago, minutes=5)
        d = os.path.join(self.data, "t", "telemetry")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"events-{t:%Y%m%d}.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts_utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "type": "handover", "phase": "first-turn", "shoal": "t",
                                 "slug": slug, "old_session": f"o{slug}{days_ago}", "fresh_context_k": str(k)}) + "\n")

    def test_the_measured_start_is_the_roles_latest(self):
        self.first_turn("a", 120, days_ago=2)
        self.first_turn("a", 190, days_ago=1)
        self.first_turn("c", 170)
        self.first_turn("d", 160)
        self.first_turn("old", 900, days_ago=30)
        self.assertEqual(context_cost.measured_fresh(), ({"a": 190000, "c": 170000, "d": 160000}, 170000))
        self.transcript("aaaa", [300, 310, 320])
        self.transcript("bbbb", [150, 155, 160])
        doc = context_cost.report(1.0)
        rows = {r["id"]: r for r in doc["sessions"]}
        self.assertEqual((rows["aaaa"]["fresh_k"], rows["bbbb"]["fresh_k"], doc["fresh_k"]), (190, 170, 170))
        self.assertEqual(rows["aaaa"]["payback"]["warm_calls"], round((0.5 * 320 + 2 * 190) / (0.1 * 130), 1))
        # no larger than a fresh session: a handover never pays back, and the table says so
        self.assertEqual(rows["bbbb"]["payback"], {"warm_calls": None, "cold_wakes": None})
        self.assertIn("other@shoal", context_cost.render(doc))

    def test_nothing_measured_falls_back(self):
        self.assertEqual(context_cost.measured_fresh(), ({}, context_cost.FRESH_CTX))

    def test_compactions_are_counted_in_the_window(self):
        self.transcript("aaaa", [300, 367, 170, 366, 171], compact=(2, 4))
        self.transcript("bbbb", [300, 310, 320])
        doc = context_cost.report(1.0)
        rows = {r["id"]: r for r in doc["sessions"]}
        self.assertEqual((rows["aaaa"]["compactions"], rows["aaaa"]["compacted_at_k"], rows["aaaa"]["calls"]), (2, 368, 5))
        self.assertEqual((rows["bbbb"]["compactions"], rows["bbbb"]["compacted_at_k"]), (0, None))
        self.assertIn("a-r3 2x at ~368k", context_cost.render(doc))
        self.assertEqual(context_cost.report(1.0, until=NOW - dt.timedelta(hours=2))["sessions"], [])


if __name__ == "__main__":
    unittest.main()
