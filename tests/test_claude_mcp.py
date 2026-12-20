#!/usr/bin/env python3
"""The MCP servers of the Claude sessions shoal starts (shoal#372): a host default and a list per role or seat become launch
options, which the job records, so a wake announces those servers only.

Synthetic throughout: a fake launcher and a scratch home, no harness CLI, no network."""

import selftest_env  # noqa: F401
import contextlib
import io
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
_SCRATCH = tempfile.mkdtemp(prefix="shoal-mcp-test-")
os.environ["SHOAL_DATA_ROOT"] = os.path.join(_SCRATCH, "data")
_CONFIG = os.path.join(_SCRATCH, "host.toml")
open(_CONFIG, "w").close()
os.environ["SHOAL_CONFIG"] = _CONFIG
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [], "opencode": {}})
import backends  # noqa: E402
import config  # noqa: E402

PAPERS = "https://papers.example/mcp"
NO_ARTIFACTS = [{"serverName": "claude-artifacts"}]


class Mcp(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(dir=_SCRATCH)
        with open(os.path.join(self.home, ".claude.json"), "w") as fh:
            json.dump({"mcpServers": {"papers": {"type": "http", "url": PAPERS}, "browser": {"command": "npx"}}}, fh)
        config._WARNED.clear()
        p = patch.dict(os.environ, {"HOME": self.home})
        p.start()
        self.addCleanup(p.stop)

    def flags(self, name, table, account=""):
        with patch.object(config, "file_values", lambda: {} if table is None else {"claude_mcp": table}):
            return backends.claude_mcp_flags(name, account)

    def rules(self, name, table, account=""):
        got = self.flags(name, table, account)
        self.assertEqual(got[0], "--settings")
        return json.loads(got[1]), got[2:]

    def test_nothing_listed_changes_nothing(self):
        for table in (None, {}, {"sessions": {"other": ["papers"]}}, {"default": ["papers"], "sessions": {"a": "all"}}):
            with self.subTest(table=table):
                self.assertEqual(self.flags("a-r3", table), [])

    def test_a_role_gets_its_own_list_else_the_default(self):
        table = {"default": ["papers"], "sessions": {"a": ["browser"], "none": []}}
        for name, want in (("a-r3", ["browser"]), ("a", ["browser"]), ("b-r12", ["papers"]), ("a-r3-x", ["papers"]), ("none-r1", [])):
            with self.subTest(name=name):
                rules, rest = self.rules(name, table)
                self.assertEqual(rules, {"allowedMcpServers": [{"serverName": n} for n in want], "deniedMcpServers": NO_ARTIFACTS})
                self.assertEqual(rest, ["--no-chrome"])

    def test_a_url_in_the_list_brings_the_urls_of_the_named_servers(self):
        rules, _ = self.rules("a-r1", {"default": ["papers", "browser", "https://hub.example/*"]})
        self.assertEqual(rules["allowedMcpServers"], [{"serverName": "papers"}, {"serverName": "browser"},
                                                      {"serverUrl": "https://hub.example/*"}, {"serverUrl": PAPERS}])

    def test_the_urls_come_from_the_sessions_account(self):
        other = tempfile.mkdtemp(dir=_SCRATCH)
        with open(os.path.join(other, ".claude.json"), "w") as fh:
            json.dump({"mcpServers": {"papers": {"url": "https://second.example/mcp"}}}, fh)
        with patch.object(backends, "claude_env", lambda account="": {"CLAUDE_CONFIG_DIR": other} if account else {}):
            rules, _ = self.rules("a-r1", {"default": ["papers", "https://hub.example/*"]}, "second")
        self.assertIn({"serverUrl": "https://second.example/mcp"}, rules["allowedMcpServers"])

    def test_an_unreadable_client_file_leaves_the_list_as_given(self):
        os.remove(os.path.join(self.home, ".claude.json"))
        rules, _ = self.rules("a-r1", {"default": ["papers", "https://hub.example/*"]})
        self.assertEqual(rules["allowedMcpServers"], [{"serverName": "papers"}, {"serverUrl": "https://hub.example/*"}])

    def test_the_clients_own_two_servers(self):
        rules, rest = self.rules("a-r1", {"default": ["claude-artifacts", "claude-in-chrome"]})
        self.assertEqual((rules, rest), ({"allowedMcpServers": []}, []))

    def test_what_the_client_would_drop_is_said(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rules, _ = self.rules("a-r1", {"default": ["claude.ai Mail", "papers"]})
            self.assertEqual(self.flags("b-r1", {"default": "papers"}), [])
        self.assertEqual(rules["allowedMcpServers"], [{"serverName": "papers"}])
        self.assertIn("'claude.ai Mail' is no server name", err.getvalue())
        self.assertIn("for b is neither a list", err.getvalue())

    def test_the_options_stand_before_the_brief(self):
        calls = []

        def fake(name, args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "backgrounded · abcd1234", "")
        with patch.object(config, "file_values", lambda: {"claude_mcp": {"sessions": {"a": ["papers"]}}}), \
                patch.object(backends, "run_harness", fake), patch.object(backends.claude_daemon, "ensure", lambda *a: None):
            backends.ClaudeBackend().create("t", _SCRATCH, brief="the brief", name="a-r1", model="m")
            backends.ClaudeBackend().create("t", _SCRATCH, brief="the brief", name="b-r1", model="m")
        one, two = calls
        self.assertEqual((one[:6], one[7:]), (["--bg", "-n", "a-r1", "--model", "m", "--settings"],
                                              ["--no-chrome", "--autocompact", "600000", "the brief"]))
        self.assertNotIn("--settings", two)


if __name__ == "__main__":
    unittest.main()
