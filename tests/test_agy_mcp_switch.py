#!/usr/bin/env python3
"""On-demand MCP server switching for Google Antigravity (`agy`) roles (`shoal/agy_mcp.py`, `shoal mcp`).

Synthetic throughout: a fake `agy` script on PATH managing a temporary `<home>/.gemini/config/mcp_config.json`,
temporary state dirs and synthetic ledgers. No real CLI, no network, no live config or ledger."""

import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path.insert(0, str(PACKAGE))

import config  # noqa: E402

FAKE_AGY = r"""#!/usr/bin/env python3
import json, os, sys

a = sys.argv[1:]
log = os.environ.get("FAKE_AGY_MCP_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(json.dumps({"argv": a, "home": os.environ.get("HOME", "")}) + "\n")

if os.environ.get("FAKE_AGY_FAIL"):
    sys.stderr.write("fake agy failed\n")
    sys.exit(1)

if len(a) == 3 and a[0] == "mcp" and a[1] in ("enable", "disable"):
    name = a[2]
    cfg = os.path.join(os.environ["HOME"], ".gemini", "config", "mcp_config.json")
    data = json.load(open(cfg))
    servers = data.setdefault("mcpServers", {})
    if name not in servers:
        sys.stderr.write(f"unknown server {name}\n")
        sys.exit(2)
    if a[1] == "enable":
        servers[name]["disabled"] = False
    else:
        servers[name]["disabled"] = True
    with open(cfg, "w") as fh:
        json.dump(data, fh, indent=2)
    sys.exit(0)

# Minimal stream-json turn stub (for start_run tests)
if "--input-format" in a:
    sys.stdin.read()
    cid = os.environ.get("FAKE_AGY_CID", "11111111-1111-4111-8111-111111111111")
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok"}}), flush=True)
    sys.exit(0)

sys.stderr.write(f"unexpected args: {a}\n")
sys.exit(2)
"""


def _write_cfg(home: str, servers: dict) -> str:
    cfg = os.path.join(home, ".gemini", "config", "mcp_config.json")
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    with open(cfg, "w") as fh:
        json.dump({"mcpServers": servers}, fh, indent=2)
    return cfg


def _read_on(cfg: str) -> dict[str, bool]:
    with open(cfg) as fh:
        data = json.load(fh)
    return {k: not bool(v.get("disabled")) for k, v in data.get("mcpServers", {}).items()}


class AgyMcpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shoal-agy-mcp-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "state")
        self.bin_dir = os.path.join(self.tmp, "bin")
        self.log = os.path.join(self.tmp, "agy-calls.jsonl")
        os.makedirs(self.bin_dir)
        os.makedirs(self.state)
        self.agy = os.path.join(self.bin_dir, "agy")
        with open(self.agy, "w") as fh:
            fh.write(FAKE_AGY)
        os.chmod(self.agy, os.stat(self.agy).st_mode | stat.S_IEXEC)
        self.cfg = _write_cfg(self.home, {
            "sheets": {"url": "https://sheets.example/mcp", "disabled": True},
            "docs": {"url": "https://docs.example/mcp", "disabled": True},
            "personal": {"url": "https://personal.example/mcp", "disabled": False},
        })
        env_patch = patch.dict(os.environ, {
            "HOME": self.home,
            "PATH": self.bin_dir + os.pathsep + os.environ.get("PATH", ""),
            "SHOAL_AGY_BIN": "",
            "SHOAL_AGY_STATE": self.state,
            "SHOAL_AGY_DATA": "",
            "FAKE_AGY_MCP_LOG": self.log,
            "FAKE_AGY_FAIL": "",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        config._WARNED.clear()

    def calls(self) -> list[dict]:
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]


class AgyMcpModuleTest(AgyMcpBase):
    def setUp(self):
        super().setUp()
        import agy_mcp
        self.agy_mcp = agy_mcp

    def holds(self) -> dict:
        with open(self.agy_mcp.holds_path()) as fh:
            return json.load(fh)

    def test_config_managed_list(self):
        with patch.object(config, "file_values", lambda: {}):
            self.assertEqual(config.agy_mcp_managed(), [])
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": []}}):
            self.assertEqual(config.agy_mcp_managed(), [])
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets", "docs", "sheets", ""]}}):
            self.assertEqual(config.agy_mcp_managed(), ["sheets", "docs"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": "sheets"}}):
            self.assertEqual(config.agy_mcp_managed(), [])
        self.assertIn("not a list", err.getvalue())

    def test_add_shared_hold_and_last_drop(self):
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets", "docs"]}}):
            self.agy_mcp.set_holds("s1", "r1", {"sheets": "2999-01-01T00:00:00Z"}, "")
            self.agy_mcp.sync("2026-12-20T00:00:00Z")
            self.assertEqual(_read_on(self.cfg), {"sheets": True, "docs": False, "personal": True})
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(self.calls()[0]["argv"], ["mcp", "enable", "sheets"])

            # Second sync with no change invokes nothing
            self.agy_mcp.sync("2026-12-20T00:01:00Z")
            self.assertEqual(len(self.calls()), 1)

            # Second role adds sheets; first role drops it -> stays ON
            self.agy_mcp.set_holds("s1", "r2", {"sheets": {"until": ""}}, "")
            self.agy_mcp.set_holds("s1", "r1", {}, "")
            self.agy_mcp.sync("2026-12-20T00:02:00Z")
            self.assertEqual(_read_on(self.cfg)["sheets"], True)
            self.assertEqual(len(self.calls()), 1)

            # Verify holds file shape
            holds = self.holds()
            self.assertEqual(list(holds.keys()), ["s1/r2"])
            self.assertEqual(holds["s1/r2"]["servers"], {"sheets": ""})
            self.assertEqual(holds["s1/r2"]["account"], "")
            self.assertIn("at", holds["s1/r2"])

            # Last drop switches OFF
            self.agy_mcp.set_holds("s1", "r2", {}, "")
            self.agy_mcp.sync("2026-12-20T00:03:00Z")
            self.assertEqual(_read_on(self.cfg), {"sheets": False, "docs": False, "personal": True})
            self.assertEqual(self.calls()[-1]["argv"], ["mcp", "disable", "sheets"])
            self.assertEqual(self.holds(), {})

    def test_expired_hold_switches_off_and_prunes_entry(self):
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets"]}}):
            self.agy_mcp.set_holds("s1", "r1", {"sheets": "2026-12-20T01:00:00Z"}, "")
            self.agy_mcp.sync("2026-12-20T00:30:00Z")
            self.assertTrue(_read_on(self.cfg)["sheets"])

            # At/after expiry, sync prunes entry and disables server
            self.agy_mcp.sync("2026-12-20T01:00:00Z")
            self.assertFalse(_read_on(self.cfg)["sheets"])
            self.assertEqual(self.holds(), {})

    def test_unmanaged_server_never_touched_even_when_held(self):
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets"]}}):
            self.agy_mcp.set_holds("s1", "r1", {"personal": "2999-01-01T00:00:00Z"}, "")
            self.agy_mcp.sync("2026-12-20T00:00:00Z")
            self.assertEqual(self.calls(), [])
            self.assertTrue(_read_on(self.cfg)["personal"])

            # Even if personal is turned off in config, shoal never enables it
            _write_cfg(self.home, {
                "sheets": {"url": "https://sheets.example/mcp", "disabled": True},
                "personal": {"url": "https://personal.example/mcp", "disabled": True},
            })
            self.agy_mcp.sync("2026-12-20T00:00:00Z")
            self.assertEqual(self.calls(), [])
            self.assertFalse(_read_on(self.cfg)["personal"])

    def test_no_managed_list_does_nothing(self):
        with patch.object(config, "file_values", lambda: {}):
            self.agy_mcp.set_holds("s1", "r1", {"sheets": ""}, "")
            self.agy_mcp.sync("2026-12-20T00:00:00Z")
            self.assertEqual(self.calls(), [])
            self.assertFalse(os.path.exists(self.agy_mcp.holds_path()))
            self.assertFalse(_read_on(self.cfg)["sheets"])

    def test_failing_agy_warns_and_returns(self):
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets"]}}), \
                patch.dict(os.environ, {"FAKE_AGY_FAIL": "1"}):
            self.agy_mcp.set_holds("s1", "r1", {"sheets": ""}, "")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.agy_mcp.sync("2026-12-20T00:00:00Z")
            self.assertIn("sheets", err.getvalue())
            self.assertIn("fake agy failed", err.getvalue())
            self.assertEqual(len(self.calls()), 1)

    def test_separate_google_account_homes(self):
        home2 = os.path.join(self.tmp, "home2")
        cfg2 = _write_cfg(home2, {
            "sheets": {"url": "https://sheets.example/mcp", "disabled": True},
            "personal": {"url": "https://personal.example/mcp", "disabled": True},
        })
        fv = {
            "agy_mcp": {"managed": ["sheets"]},
            "accounts": {"google-2": {"provider": "google", "env": {"HOME": home2}}},
        }
        with patch.object(config, "file_values", lambda: fv):
            self.agy_mcp.set_holds("s1", "r2", {"sheets": ""}, "google-2")
            self.agy_mcp.sync("2026-12-20T00:00:00Z")
            self.assertFalse(_read_on(self.cfg)["sheets"], "default home stays off")
            self.assertTrue(_read_on(cfg2)["sheets"], "google-2 home switches on")
            self.assertFalse(_read_on(cfg2)["personal"], "unmanaged server stays off")


class GoogleMcpCliTest(AgyMcpBase):
    def setUp(self):
        super().setUp()
        import agy_mcp
        import briefs
        import health
        import mcp_servers
        import roles
        from ledger import Ledger, View
        self.agy_mcp = agy_mcp
        self.briefs = briefs
        self.health = health
        self.mcp_servers = mcp_servers
        self.Ledger = Ledger
        self.View = View

        self.ws = os.path.join(self.tmp, "ws")
        self.lroot = os.path.join(self.tmp, "ledger")
        os.makedirs(self.ws)
        os.makedirs(os.path.join(self.lroot, "shoals", "sg1", "ledger"))
        import subprocess
        subprocess.run(["git", "init", "-q"], cwd=self.lroot, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.lroot, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.lroot, check=True)
        self.doc = os.path.join(self.ws, "plan_state.md")
        with open(self.doc, "w") as fh:
            fh.write("# Plan\n\nLast updated: 2026-12-20T00:00:00Z\n")
        self.role = roles.Role(
            slug="g1", ecosystem="google", title="Google Role", doc=self.doc,
            session="11111111-1111-4111-8111-111111111111", server="testhost",
        )
        self.role2 = roles.Role(
            slug="g2", ecosystem="google", title="Google Role 2", doc=self.doc,
            session="22222222-2222-4222-8222-222222222222", server="testhost",
        )
        self.remote = roles.Role(
            slug="gr", ecosystem="google", title="Remote Google Role", doc=self.doc,
            session="33333333-3333-4333-8333-333333333333", server="otherhost",
        )
        self.spec = roles.ShoalSpec(
            sid="sg1", dir=self.ws, ledger={"dir": self.lroot},
            roles=[self.role, self.role2, self.remote],
        )
        self.spec_path = os.path.join(self.lroot, "shoals", "sg1", "shoal.json")
        self.spec.save(self.spec_path)
        self.managed = ["sheets", "docs"]
        p1 = patch.object(config, "server", lambda: "testhost")
        p2 = patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": self.managed}})
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def mcp(self, *args, slug="g1"):
        import argparse
        ap = argparse.ArgumentParser()
        self.mcp_servers.add_parser(ap.add_subparsers(dest="cmd"))
        a = ap.parse_args(["mcp", *args, "--shoal", self.spec.sid, "--spec", self.spec_path,
                           "--ledger-dir", self.lroot, "--slug", slug, "--no-sync"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = a.func(a)
        return rc, buf.getvalue()

    def view(self):
        return self.View(self.Ledger(self.spec.sid, root=self.lroot, sync=False), self.spec)

    def test_add_drop_list_local_switches_immediately_and_never_requests_restart(self):
        rc, out = self.mcp("list")
        self.assertEqual(rc, 0, out)
        self.assertIn("sheets", out)
        self.assertIn("docs", out)

        rc, out = self.mcp("add", "sheets", "--why", "read table", "--for", "6h")
        self.assertEqual(rc, 0, out)
        self.assertIn("on for this host from your next turn", out)
        self.assertIn("mcp drop sheets", out)
        self.assertIn("it goes off at", out)
        self.assertNotIn("restart", out.lower())
        self.assertTrue(_read_on(self.cfg)["sheets"])
        self.assertFalse(_read_on(self.cfg)["docs"])
        self.assertTrue(_read_on(self.cfg)["personal"])

        # Never pending / never triggers health MCP restart
        v = self.view()
        self.assertEqual(self.mcp_servers.pending(v, self.role), [])
        self.assertEqual(self.health._mcp_wanted(v, self.role), [])
        lines = "\n".join(self.mcp_servers.lines(v, self.role, self.spec.sid))
        self.assertNotIn("PENDING", lines)
        self.assertNotIn("restart", lines.lower())
        self.assertIn("sheets", lines)
        self.assertIn("read table", lines)
        self.assertIn("mcp drop", lines)
        self.assertNotIn("docs", lines)  # servers off are named in the brief only, not at every wake

        rc, jout = self.mcp("list", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(jout)
        self.assertEqual(data["managed"], ["sheets", "docs"])
        self.assertIn("sheets", data["added"])
        self.assertEqual(data["pending"], [])

        # Second role adds sheets; first role drops it -> still on
        self.assertEqual(self.mcp("add", "sheets", "--why", "second", "--keep", slug="g2")[0], 0)
        self.assertEqual(self.mcp("drop", "sheets", slug="g1")[0], 0)
        self.assertTrue(_read_on(self.cfg)["sheets"])

        # Last drop switches off
        rc, out = self.mcp("drop", "sheets", slug="g2")
        self.assertEqual(rc, 0, out)
        self.assertFalse(_read_on(self.cfg)["sheets"])
        self.assertTrue(_read_on(self.cfg)["personal"])

    def test_remote_role_writes_event_without_local_switch(self):
        rc, out = self.mcp("add", "sheets", "--why", "remote work", slug="gr")
        self.assertEqual(rc, 0, out)
        self.assertIn("otherhost", out)
        self.assertIn("next launch", out)
        self.assertFalse(_read_on(self.cfg)["sheets"])
        self.assertEqual(self.calls(), [])
        self.assertIn("sheets", self.mcp_servers.held(self.view(), "gr"))

    def test_validation_refusals_and_empty_managed(self):
        for args, rc, msg in (
            (("add", "personal", "--why", "x"), 2, "manages no Google MCP server 'personal'"),
            (("add", "sheets"), 2, "--why"),
            (("add", "sheets", "--why", "x", "--for", "later"), 2, "--for 'later'"),
            (("add",), 2, "name a server"),
        ):
            with self.subTest(args=args):
                got, out = self.mcp(*args)
                self.assertEqual(got, rc, out)
                self.assertIn(msg, out)
        self.assertEqual(self.view().mcp, {})

        self.managed = []
        rc, out = self.mcp("add", "sheets", "--why", "x")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.view().mcp, {})
        self.assertNotIn("MCP SERVERS", self.briefs.brief_for(self.role, self.spec))
        self.assertEqual(self.mcp_servers.lines(self.view(), self.role, self.spec.sid), [])

    def test_brief_and_at_launch_refresh_from_ledger(self):
        text = self.briefs.brief_for(self.role, self.spec)
        self.assertIn("MCP SERVERS:", text)
        self.assertIn("sheets", text)
        self.assertIn("docs", text)
        self.assertIn("off unless added", text)
        self.assertIn(f"mcp add <name> --shoal {self.spec.sid} --slug g1 --why", text)
        self.assertIn("--for <n>h", text)
        self.assertIn("next turn", text)
        self.assertIn("mcp drop <name>", text)

        # Simulate an add written on another host (or by operator --by) directly in the ledger
        led = self.Ledger(self.spec.sid, root=self.lroot, sync=False)
        led.append("shoal", "system", event="mcp-servers", role="g1",
                   servers={"sheets": {"until": "2999-01-01T00:00:00Z", "why": "op", "at": "2026-12-20T00:00:00Z", "session": ""}},
                   set_by="user", note="add sheets")
        self.assertFalse(_read_on(self.cfg)["sheets"])
        extra = self.mcp_servers.at_launch(self.spec, self.role, led)
        self.assertEqual(extra, ())
        self.assertTrue(_read_on(self.cfg)["sheets"])

        # Drop in ledger and relaunch -> switches off
        led.append("shoal", "system", event="mcp-servers", role="g1", servers={}, set_by="user", note="drop sheets")
        self.mcp_servers.at_launch(self.spec, self.role, led)
        self.assertFalse(_read_on(self.cfg)["sheets"])


class StartRunSyncTest(AgyMcpBase):
    def setUp(self):
        super().setUp()
        import agy_harness
        import agy_mcp
        self.agy_harness = agy_harness
        self.agy_mcp = agy_mcp
        self.ws = os.path.join(self.tmp, "ws")
        os.makedirs(self.ws)

    def test_start_run_syncs_before_spawn_and_still_starts_on_failure(self):
        # Start with sheets ON in config and an expired hold
        _write_cfg(self.home, {
            "sheets": {"url": "https://sheets.example/mcp", "disabled": False},
            "personal": {"url": "https://personal.example/mcp", "disabled": False},
        })
        spawned = []

        def fake_spawn(argv, **kw):
            # By the time spawn_detached is called, expired hold must already be switched off
            spawned.append(_read_on(self.cfg)["sheets"])
            for fd in kw.get("pass_fds") or ():
                pass

        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets"]}}), \
                patch("backends.spawn_detached", side_effect=fake_spawn):
            self.agy_mcp.set_holds("s1", "r1", {"sheets": "2020-01-01T00:00:00Z"}, "")
            key = self.agy_harness.start_run("11111111-1111-4111-8111-111111111111", self.ws, "hello")
            self.assertEqual(key, "11111111-1111-4111-8111-111111111111")
        self.assertEqual(spawned, [False], "expired hold must be disabled before spawn")
        self.assertFalse(_read_on(self.cfg)["sheets"])
        self.assertTrue(_read_on(self.cfg)["personal"])

        # Failing fake agy still warns and lets the turn start
        spawned.clear()
        with patch.object(config, "file_values", lambda: {"agy_mcp": {"managed": ["sheets"]}}), \
                patch.dict(os.environ, {"FAKE_AGY_FAIL": "1"}), \
                patch("backends.spawn_detached", side_effect=fake_spawn):
            self.agy_mcp.set_holds("s1", "r1", {"sheets": "2999-01-01T00:00:00Z"}, "")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.agy_harness.start_run("11111111-1111-4111-8111-111111111111", self.ws, "hello")
        self.assertEqual(len(spawned), 1, "turn must still start when sync fails")
        self.assertIn("fake agy failed", err.getvalue())


if __name__ == "__main__":
    unittest.main()
