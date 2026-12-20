#!/usr/bin/env python3
"""Synthetic local usage stores and Claude tool attribution in a daily snapshot."""

import selftest_env  # noqa: F401
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import context_cost as cost  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

START = dt.datetime(2026, 1, 10, tzinfo=dt.timezone.utc)
END = START + dt.timedelta(days=1)


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def claude(at, mid, content=(), tokens=1000, output=0):
    return {"type": "assistant", "timestamp": at.isoformat(), "message": {
        "id": mid, "model": "claude-test", "usage": {"input_tokens": tokens, "output_tokens": output}, "content": content}}


def tool(num, command="", name="Bash", **args):
    return {"type": "tool_use", "id": str(num), "name": name, "input": {"command": command, **args}}


class Snapshot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = {"SHOAL_DATA_ROOT": tmp.name, "SHOAL_LEDGER_DIR": tmp.name, "SHOAL_SERVER": "host-a",
               "SHOAL_CONFIG": str(self.root / "host.toml"), "SHOAL_CODEX_HOME": str(self.root / "codex"),
               "SHOAL_MUSE_DATA": str(self.root / "muse"),
               "SHOAL_AGY_DATA": str(self.root / "agy"), "SHOAL_AGY_STATE": str(self.root / "agy-state"),
               "OPENCODE_DB": str(self.root / "opencode.db"), "XDG_CONFIG_HOME": tmp.name}
        for guard in (patch.dict(os.environ, env),
                      patch.object(cost, "claude_dirs", return_value=[str(self.root / "claude")]),
                      patch.dict(os.environ, {"SHOAL_FAKE_SESSIONS": '{"claude": [], "opencode": {}}'})):
            guard.start()
            self.addCleanup(guard.stop)

    def test_calls_are_deduplicated_and_cost_is_split_by_tool(self):
        path = self.root / "claude" / "projects" / "fixture" / "abba0000.jsonl"
        commands = [f"shoal {verb}" for verb in ("next", "queue", "msg", "show", "claim", "release")]
        commands += ["shoal job run", "shoal pool status", "echo ready && sleep 4", "gh pr view 1", "pwd"]
        records = [claude(START, str(i), [tool(i, cmd)]) for i, cmd in enumerate(commands)]
        records.append(claude(START, "doc", [tool("doc", name="Read", file_path="notes.md")]))
        records += [claude(START + dt.timedelta(hours=1), "multi", content, output=out)
                    for content, out in (([], 0), ([tool("a", "shoal next")], 0),
                                         ([tool("a", "shoal next"), tool("b", "gh status")], 200))]
        records.append(claude(START + dt.timedelta(hours=1), "text"))
        write(path, records)
        [row] = cost.report(1, END)["sessions"]
        self.assertEqual(row["calls"], 14)
        self.assertEqual(row["calls_per_hour"], 7)
        self.assertEqual(row["first_ctx_k"], 1)
        self.assertAlmostEqual(row["cost_per_call_k"], 15 / 14)
        self.assertAlmostEqual(row["one_tool_share"], 12 / 14)
        self.assertAlmostEqual(sum(row["by_tool"].values()), 1)
        self.assertEqual(set(row["by_tool"]), {label for label, *_ in cost.TOOL_CLASSES})
        for name in ("shoal next", "shoal job/pool", "gh", "other"):
            self.assertAlmostEqual(row["by_tool"][name], 2 / 15)
        self.assertTrue(all(v > 0 for v in row["by_tool"].values()))

    def test_window_boundary_does_not_invent_a_fresh_session_or_split_a_reply(self):
        path = self.root / "claude" / "projects" / "fixture" / "abba0000.jsonl"
        write(path, [claude(START - dt.timedelta(seconds=1), "before"),
                     claude(START, "before", [tool("a", "shoal next")]),
                     claude(START, "inside"),
                     claude(END, "inside", [tool("b", "shoal queue")], output=100),
                     claude(END, "after")])
        [row] = cost.report(1, END, everything=True)["sessions"]
        self.assertIsNone(row["first_ctx_k"])
        self.assertEqual(row["calls"], 1)
        self.assertEqual(row["cost_per_call_k"], 1.5)
        self.assertEqual(row["by_tool"]["shoal queue"], 1)

    def test_snapshot_includes_available_harness_usage_and_unknowns(self):
        codex = "a0000000-0000-4000-8000-000000000001"
        muse = "b0000000-0000-4000-8000-000000000002"
        google = "c0000000-0000-4000-8000-000000000003"
        opencode = "ses_0123456789"
        roles = [Role("a", "codex", session=codex), Role("b", "muse", session=muse),
                 Role("c", "opencode", session=opencode), Role("d", "codex", session="missing"),
                 Role("e", "claude", session="abba0000"), Role("g", "google", session=google)]
        spec = ShoalSpec(sid="alpha", dir=str(self.root), incarnation=1, roles=roles)
        write(self.root / "codex" / "sessions" / "2026" / "01" / "10" / f"rollout-test-{codex}.jsonl", [
            {"type": "session_meta", "timestamp": START.isoformat()},
            {"type": "response_item", "timestamp": START.isoformat(),
             "payload": {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"shoal next"}'}},
            *[{"type": "event_msg", "timestamp": START.isoformat(),
               "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 1500},
                           "last_token_usage": {"total_tokens": 1500, "input_tokens": 1000}}}}] * 2,
        ])
        muse_records = [
            {"recorded_at": int(START.timestamp() * 1_000_000), "payload": {"kind": "run", "event": event}}
            for event in ({"kind": "model_response_created", "response_id": "response"},
                          {"kind": "model_completed", "usage": {"input_tokens": 1000, "output_tokens": 500}},
                          {"kind": "assistant_tool_calls_committed", "response_id": "response",
                           "tool_calls": [{"name": "bash", "args": '{"command":"shoal show"}'}]})]
        write(self.root / "muse" / "2026" / "01" / "10" / muse / "session.jsonl", [
            {"retained_frame": True, "children": [{"record_json": json.dumps(r)} for r in muse_records]}])
        with sqlite3.connect(os.environ["OPENCODE_DB"]) as db:
            db.executescript("CREATE TABLE session_v2(id); CREATE TABLE session_message(id, session_id, type, time_created, data);"
                             "CREATE TABLE session_part(message_id, session_id, type, data);")
            db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                       ("m", opencode, "assistant", int(START.timestamp() * 1000),
                        json.dumps({"tokens": {"input": 100, "output": 500, "cache": {"read": 900}}})))
            db.execute("INSERT INTO session_part VALUES (?, ?, ?, ?)", ("m", opencode, "tool",
                       json.dumps({"name": "bash", "state": {"input": {"command": "sleep 3"}}})))
        write(self.root / "agy" / "brain" / google / ".system_generated" / "logs" / "transcript.jsonl", [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": START.isoformat()},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-test",
             "created_at": START.isoformat(), "input_tokens": 200, "cache_read_tokens": 800, "output_tokens": 500,
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"gh pr view 1"'}}]},
            {"event": "result", "result": {"status": "SUCCESS",
             "usage": {"input_tokens": 99999, "cache_read_tokens": 99999, "output_tokens": 99999}}},
        ])
        project = self.root / "claude" / "projects" / "fixture"
        write(project / "abba0000.jsonl", [claude(START, "one")])
        write(project / "abba0000" / "subagents" / "agent-fixture.jsonl", [claude(START, "two")])
        path = cost.write_snapshot(START.date(), spec=spec)
        doc = json.loads(Path(path).read_text())
        self.assertEqual(doc["v"], 3)
        rows = {r["harness"]: r for r in doc["sessions"] if r["measured"]}
        self.assertEqual(set(rows), {"claude", "codex", "google", "muse", "opencode"})
        for provider in ("codex", "google", "muse", "opencode"):
            row = rows[provider]
            self.assertEqual((row["calls"], row["calls_per_hour"], row["cost_per_call_k"], row["first_ctx_k"]), (1, 1, 1.5, 1))
            self.assertEqual(row["unit"], "tokens")
        self.assertEqual(rows["codex"]["by_tool"]["shoal next"], 1)
        self.assertEqual(rows["google"]["by_tool"]["gh"], 1)
        self.assertEqual(rows["opencode"]["by_tool"]["sleep"], 1)
        self.assertEqual(rows["muse"]["by_tool"]["shoal show"], 1)
        [child] = [r for r in doc["sessions"] if r["kind"] == "subagent"]
        self.assertEqual((child["shoal"], child["slug"], child["first_ctx_k"]), ("alpha", "e", None))
        [missing] = [r for r in doc["sessions"] if not r["measured"]]
        self.assertEqual(missing["slug"], "d")
        self.assertNotIn("cost_per_call_k", missing)
        # the same sessions a day later: their stores are readable and hold nothing for that day, so they were idle
        path = cost.write_snapshot(START.date() + dt.timedelta(days=1), spec=spec)
        self.assertEqual([r["slug"] for r in json.loads(Path(path).read_text())["sessions"]], ["d"])
        for old in (self.root / "codex" / "sessions").rglob("*.jsonl"):
            os.utime(old, (START.timestamp(), START.timestamp()))
        path = cost.write_snapshot(START.date() + dt.timedelta(days=2), spec=spec)
        self.assertEqual([r["slug"] for r in json.loads(Path(path).read_text())["sessions"]], ["d"])

    def test_opencode_v1_counts_each_step_once(self):
        session = "ses_0123456789"
        stamp = int(START.timestamp() * 1000)
        with sqlite3.connect(os.environ["OPENCODE_DB"]) as db:
            db.executescript("CREATE TABLE message(id, session_id, time_created, data);"
                             "CREATE TABLE part(id, message_id, time_created, data);")
            db.execute("INSERT INTO message VALUES (?, ?, ?, ?)", ("m", session, stamp - 1, "{}"))
            step = {"type": "step-finish", "tokens": {"input": 1000, "output": 500}}
            parts = [{"type": "tool", "tool": "bash", "state": {"input": {"command": "shoal release"}}}, step, step]
            db.executemany("INSERT INTO part VALUES (?, ?, ?, ?)",
                           [(i, "m", stamp, json.dumps(part)) for i, part in enumerate(parts)])
        from spend_usage import _opencode
        calls = [c for c in _opencode(session, START, END) if c[2] is not None]
        self.assertEqual([c[3] for c in calls], [("shoal release",), ()])
        self.assertEqual([c[2] for c in calls], [1500, 1500])

    def test_google_deduplicates_steps_skips_cumulative_result_and_respects_window(self):
        from spend_usage import sessions as other_sessions
        google = "c0000000-0000-4000-8000-000000000004"
        path = self.root / "agy" / "brain" / google / ".system_generated" / "logs" / "transcript.jsonl"
        write(path, [
            # Step 1 began before the window and was rewritten inside it: stays before the window.
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-test",
             "created_at": (START - dt.timedelta(seconds=30)).isoformat(),
             "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-test",
             "created_at": (START + dt.timedelta(seconds=5)).isoformat(),
             "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 200},
            # Step 2 repeated inside the window: counts once with latest counts and tools.
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-test",
             "created_at": (START + dt.timedelta(minutes=1)).isoformat(),
             "input_tokens": 300, "cache_read_tokens": 700, "output_tokens": 100},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-test",
             "created_at": (START + dt.timedelta(minutes=1, seconds=2)).isoformat(),
             "input_tokens": 300, "cache_read_tokens": 700, "output_tokens": 500,
             "tool_calls": [
                 {"name": "run_command", "args": {"CommandLine": '"shoal next --shoal alpha"'}},
                 {"name": "read_file", "args": {"Path": '"/tmp/notes.md"'}},
             ]},
            # Compaction call (CHECKPOINT) in the window counts too.
            {"step_index": 3, "type": "CHECKPOINT", "source": "SYSTEM",
             "created_at": (START + dt.timedelta(hours=1)).isoformat(),
             "input_tokens": 400, "cache_read_tokens": 600, "output_tokens": 500},
            # Cumulative result lines in either shape must never be counted as calls.
            {"event": "result", "created_at": (START + dt.timedelta(hours=1)).isoformat(),
             "result": {"status": "SUCCESS", "usage": {"input_tokens": 50000, "cache_read_tokens": 50000, "output_tokens": 5000}}},
            {"type": "RESULT", "created_at": (START + dt.timedelta(hours=1)).isoformat(),
             "input_tokens": 50000, "cache_read_tokens": 50000, "output_tokens": 5000},
            # Step 4 starts at END (outside [START, END)): not counted in this window.
            {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-test",
             "created_at": END.isoformat(),
             "input_tokens": 900, "cache_read_tokens": 100, "output_tokens": 50},
        ])
        spec = ShoalSpec(sid="alpha", dir=str(self.root), incarnation=1,
                         roles=[Role("g", "google", session=google)])
        [row] = other_sessions({spec.sid: spec}, START, END)
        self.assertTrue(row["measured"])
        self.assertEqual(row["calls"], 2)
        self.assertEqual(row["active_hours"], 2)
        self.assertEqual(row["spend_tokens"], 3000)
        self.assertIsNone(row["first_ctx_k"])
        self.assertAlmostEqual(row["by_tool"]["shoal next"], 0.25)
        self.assertAlmostEqual(row["by_tool"]["documents"], 0.25)
        self.assertAlmostEqual(row["by_tool"]["other"], 0.5)
        # Second window starting at END sees only step 4 (and still not fresh).
        [after] = other_sessions({spec.sid: spec}, END, END + dt.timedelta(hours=1))
        self.assertEqual((after["calls"], after["spend_tokens"], after["first_ctx_k"]), (1, 1050, None))

    def test_role_usage_breaks_down_every_provider_and_respects_local_host(self):
        from spend_usage import role_usage
        codex = "a0000000-0000-4000-8000-000000000011"
        muse = "b0000000-0000-4000-8000-000000000012"
        google = "c0000000-0000-4000-8000-000000000013"
        opencode = "ses_roleusage01"
        t2 = START + dt.timedelta(minutes=10)
        # Claude with cache read + 1h write + uncached input + output
        write(self.root / "claude" / "projects" / "fixture" / "cccc0000.jsonl", [
            {"type": "assistant", "timestamp": START.isoformat(), "message": {
                "id": "m1", "model": "claude-test",
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 900,
                          "cache_creation": {"ephemeral_1h_input_tokens": 400, "ephemeral_5m_input_tokens": 100},
                          "output_tokens": 200}}},
            {"type": "assistant", "timestamp": t2.isoformat(), "message": {
                "id": "m2", "model": "claude-test",
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 1100, "output_tokens": 100}}},
        ])
        # Codex where input_tokens includes cached_input_tokens
        write(self.root / "codex" / "sessions" / "2026" / "01" / "10" / f"rollout-test-{codex}.jsonl", [
            {"type": "event_msg", "timestamp": START.isoformat(),
             "payload": {"type": "token_count", "info": {
                 "total_token_usage": {"total_tokens": 1500},
                 "last_token_usage": {"total_tokens": 1500, "input_tokens": 1000, "cached_input_tokens": 600}}}},
        ])
        # Muse where input_tokens includes cache_read_tokens
        write(self.root / "muse" / "2026" / "01" / "10" / muse / "session.jsonl", [
            {"recorded_at": int(START.timestamp() * 1_000_000), "payload": {"kind": "run", "event": {
                "kind": "model_completed",
                "usage": {"input_tokens": 1000, "cache_read_tokens": 700, "output_tokens": 250}}}},
        ])
        # OpenCode v2 where input excludes cache.read and cache.write
        with sqlite3.connect(os.environ["OPENCODE_DB"]) as db:
            db.executescript("CREATE TABLE IF NOT EXISTS session_v2(id);"
                             "CREATE TABLE IF NOT EXISTS session_message(id, session_id, type, time_created, data);"
                             "CREATE TABLE IF NOT EXISTS session_part(message_id, session_id, type, data);")
            db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                       ("m1", opencode, "assistant", int(START.timestamp() * 1000),
                        json.dumps({"tokens": {"input": 100, "output": 300, "reasoning": 50,
                                               "cache": {"read": 800, "write": 50}}})))
        # Google where input_tokens excludes cache_read_tokens
        write(self.root / "agy" / "brain" / google / ".system_generated" / "logs" / "transcript.jsonl", [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": START.isoformat(),
             "input_tokens": 200, "cache_read_tokens": 800, "output_tokens": 100},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": t2.isoformat(),
             "input_tokens": 150, "cache_read_tokens": 900, "output_tokens": 50},
        ])
        roles = [
            Role("r_cl", "claude", session="cccc0000"),
            Role("r_cx", "codex", session=codex),
            Role("r_mu", "muse", session=muse),
            Role("r_oc", "opencode", session=opencode),
            Role("r_gg", "google", session=google),
            Role("r_rm", "google", session=google, server="other-host"),
            Role("r_none", "google", session="missing-session"),
        ]
        spec = ShoalSpec(sid="alpha", dir=str(self.root), incarnation=1, roles=roles)
        self.assertEqual(role_usage(spec, "r_cl", START, END),
                         {"new": 600, "cached": 2000, "output": 300, "calls": 2, "minutes": 10.0, "w1h": 400, "w5m": 100})
        self.assertEqual(role_usage(spec, "r_cx", START, END),
                         {"new": 400, "cached": 600, "output": 500, "calls": 1, "minutes": 0.0})
        self.assertEqual(role_usage(spec, "r_mu", START, END),
                         {"new": 300, "cached": 700, "output": 250, "calls": 1, "minutes": 0.0})
        self.assertEqual(role_usage(spec, "r_oc", START, END),
                         {"new": 150, "cached": 800, "output": 350, "calls": 1, "minutes": 0.0})
        self.assertEqual(role_usage(spec, "r_gg", START, END),
                         {"new": 350, "cached": 1700, "output": 150, "calls": 2, "minutes": 10.0})
        self.assertIsNone(role_usage(spec, "r_rm", START, END))
        self.assertEqual(role_usage(spec, "r_none", START, END), {"calls": 0})


if __name__ == "__main__":
    unittest.main()
