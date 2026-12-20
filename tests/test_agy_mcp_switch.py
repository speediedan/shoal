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


if __name__ == "__main__":
    unittest.main()
