#!/usr/bin/env python3
"""MCP servers a Claude role adds for itself (`shoal mcp`): the request is in the ledger, the role is restarted from its start
doc to load it, every later start has it until it is dropped or ends, and nothing changes where no list is set.

Synthetic throughout: the scratch shoal of test_handover_deferral.py, no harness CLI, no network."""

import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_handover_deferral as base  # noqa: E402  (first: it sets the scratch environment)
import argparse  # noqa: E402
import backends  # noqa: E402
import briefs  # noqa: E402
import config  # noqa: E402
import mcp_servers  # noqa: E402
from ledger import Ledger, View  # noqa: E402

HUB = "https://hub.example/*"
TABLE = {"default": ["papers"], "servers": {"hub": HUB, "sheets": "https://sheets.example/*"}}


class OnDemand(base.Fixture):
    def setUp(self):
        super().setUp()
        self.ctx = 100000  # far under the handover limit
        self.table = dict(TABLE)
        for p in (patch.object(config, "file_values", lambda: {"claude_mcp": self.table}),
                  patch.object(backends, "claude_configured_mcp", lambda account="": {"papers": {"url": "https://p.example/mcp"},
                                                                                     "browser": {"command": "npx"}}),
                  patch.dict(os.environ, {"CLAUDE_JOB_DIR": ""})):
            p.start()
            self.addCleanup(p.stop)

    def mcp(self, *args, slug="r"):
        ap = argparse.ArgumentParser()
        mcp_servers.add_parser(ap.add_subparsers(dest="cmd"))
        a = ap.parse_args(["mcp", *args, "--shoal", self.sid, "--spec", self.spec_path, "--ledger-dir", self.root,
                           "--slug", slug, "--no-sync"])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = a.func(a)
        return rc, out.getvalue()

    def view(self):
        return View(Ledger(self.sid, root=self.root, sync=False), self.spec)

    def allowed(self):
        flags = backends.claude_mcp_flags("r-r2", "", mcp_servers.at_launch(self.spec, self.role))
        return [next(iter(x.values())) for x in json.loads(flags[1])["allowedMcpServers"]]

    def test_an_added_server_restarts_the_role_and_every_start_has_it(self):
        self.assertNotIn("context-restart", self.conds())
        self.assertEqual(self.allowed(), ["papers"])
        rc, out = self.mcp("add", "hub", "--why", "publish the table")
        self.assertEqual(rc, 0, out)
        self.assertIn("queue --idle --restart-ready", out)
        c = self.conds()["context-restart"]
        self.assertIn("hub", c["detail"])
        self.assertEqual(c["key"], f"mcp:{self.role.session}")
        self.assertIn("MCP ADD PENDING: hub", self.next())
        self.assertEqual(self.allowed(), ["papers", HUB, "https://p.example/mcp"])
        self.role.session = "beef0000-0000"  # the restart: a new session, started after the request
        self.spec.save(self.spec_path)
        self.assertNotIn("context-restart", self.conds())
        said = self.next()
        self.assertNotIn("PENDING", said)
        self.assertIn("MCP SERVERS you added: hub (until ", said)
        self.assertIn("publish the table", said)
        self.assertIn(HUB, self.allowed(), "the next start has it too")
        rc, out = self.mcp("add", "hub", "--why", "a standing duty", "--keep")
        self.assertIn("loaded already, no restart", out)
        self.assertNotIn("context-restart", self.conds(), "a longer time restarts nobody")
        self.assertEqual(mcp_servers.held(self.view(), "r")["hub"]["until"], "")

    def test_it_ends_by_itself_or_by_a_drop(self):
        self.mcp("add", "hub,browser", "--why", "x", "--for", "6h")
        have = mcp_servers.held(self.view(), "r")
        self.assertEqual(sorted(have), ["browser", "hub"])
        self.assertEqual(mcp_servers.held(self.view(), "r", now="2999-01-01T00:00:00Z"), {})
        rc, out = self.mcp("drop", "hub")
        self.assertEqual((rc, sorted(mcp_servers.held(self.view(), "r"))), (0, ["browser"]), out)
        self.assertEqual(self.mcp("drop", "hub")[0], 2)

    def test_a_broken_start_doc_or_a_deferral_holds_the_restart(self):
        self.mcp("add", "hub", "--why", "x")
        with open(self.doc, "w") as fh:
            fh.write("nothing\n")
        c = self.conds()
        self.assertNotIn("context-restart", c)
        self.assertIn("you asked for the MCP server(s) hub", c["context-doc"]["detail"])
        with open(self.doc, "w") as fh:
            fh.write(base.DOC.format(ts=base.iso(base.now())))
        self.assertIn("context-restart", self.conds())
        self.assertEqual(self.defer()[0], 0)
        self.assertNotIn("context-restart", self.conds())

    def test_refusals_write_nothing(self):
        for args, rc, said in ((("add", "mail", "--why", "x"), 2, "knows no MCP server 'mail'"), (("add", "hub"), 2, "--why"),
                               (("add", "hub", "--why", "x", "--for", "soon"), 2, "--for 'soon'"), (("add",), 2, "name a server"),
                               (("add", "papers", "--why", "x"), 0, "nothing to add")):
            with self.subTest(args=args):
                got, out = self.mcp(*args)
                self.assertEqual(got, rc, out)
                self.assertIn(said, out)
        with patch.object(mcp_servers.sys.modules.get("ledger_cli") or __import__("ledger_cli"), "session_role", lambda spec: "other"):
            self.assertEqual(self.mcp("add", "hub", "--why", "x")[0], 3)
        self.assertEqual(self.view().mcp, {})

    def test_without_a_list_there_is_nothing_to_add(self):
        self.table = {}
        rc, out = self.mcp("add", "hub", "--why", "x")
        self.assertEqual((rc, self.view().mcp), (0, {}))
        self.assertIn("load every MCP server", out)
        self.assertNotIn("MCP SERVERS", briefs.brief_for(self.role, self.spec))

    def test_the_brief_says_what_is_left_out_and_how_to_get_it(self):
        text = briefs.brief_for(self.role, self.spec)
        self.assertIn("your session starts with papers", text)
        for name in ("browser", "hub", "sheets", "claude-artifacts"):
            self.assertIn(name, text)
        self.assertIn(f"mcp add <name> --shoal {self.sid} --slug r", text)

    def test_a_short_name_works_in_the_hosts_lists(self):
        self.table = {"default": ["papers"], "sessions": {"r": ["papers", "hub"]}, "servers": {"hub": HUB}}
        self.assertEqual(self.allowed(), ["papers", HUB, "https://p.example/mcp"])
        self.assertNotIn("hub", mcp_servers.brief_line(self.role, self.sid).split("Left out here")[1].split("If your")[0])

    def test_list(self):
        self.mcp("add", "hub", "--why", "x")
        rc, out = self.mcp("list", "--json")
        got = json.loads(out)
        self.assertEqual((rc, got["host"], got["pending"]), (0, ["papers"], ["hub"]))


if __name__ == "__main__":
    unittest.main()
