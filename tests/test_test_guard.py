#!/usr/bin/env python3
"""Self-check and unit tests for the test write guard (tests/selftest_env.py, config.guard_write)."""
from __future__ import annotations

import selftest_env  # noqa: F401

import ast
import glob
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SHOALD = ROOT / "shoal"
sys.path.insert(0, str(SHOALD))
sys.path.insert(0, str(SHOALD / "ui"))

import accounts  # noqa: E402
import claude_daemon  # noqa: E402
import config  # noqa: E402
import jobs  # noqa: E402
import priority  # noqa: E402
import standalone  # noqa: E402
import subscription_usage  # noqa: E402
import ui_app  # noqa: E402
import ui_launch  # noqa: E402
import ui_runs  # noqa: E402
import ui_status  # noqa: E402


def _first_non_future_import(path: Path) -> str:
    tree = ast.parse(path.read_text(), str(path))
    for i, node in enumerate(tree.body):
        if i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if isinstance(node, ast.Import) and any(a.name == "selftest_env" for a in node.names):
            return "selftest_env"
        return ast.dump(node)
    return ""


class TestGuard(unittest.TestCase):
    def test_every_unit_test_imports_selftest_env_first(self):
        missing = []
        for p in sorted(glob.glob(str(ROOT / "tests" / "test_*.py"))):
            if _first_non_future_import(Path(p)) != "selftest_env":
                missing.append(os.path.basename(p))
        self.assertEqual(missing, [], f"tests/test_*.py missing `import selftest_env` first: {missing}")

    def test_guard_refuses_real_home_harness_runtime_and_host_config(self):
        real_home = os.environ["SHOAL_TEST_REAL_HOME"]
        uid = os.getuid()
        blocked = [
            os.path.join(real_home, ".config", "shoal", "ui.json"),
            os.path.join(real_home, ".local", "share", "shoal", "ledger", "x"),
            os.path.join(real_home, ".local", "state", "shoal", "launch.last"),
            os.path.join(real_home, ".cache", "shoal", "x"),
            os.path.join(real_home, ".claude", "settings.json"),
            os.path.join(real_home, ".claude-2", "settings.json"),
            os.path.join(real_home, ".claude.json"),
            os.path.join(real_home, ".codex", "auth.json"),
            os.path.join(real_home, ".gemini", "antigravity-cli", "token"),
            os.path.join(real_home, ".config", "muse", "auth.json"),
            os.path.join(config.REPO_DIR, "config", "host.toml"),
            os.path.join(config.REPO_DIR, "config", "usage.env"),
            f"/run/user/{uid}/shoal-ui-{uid}/signin.json",
            f"/tmp/shoal-ui-{uid}/signin.json",
        ]
        for p in blocked:
            with self.subTest(path=p):
                with self.assertRaises(config.TestGuardError):
                    config.guard_write(p)

    def test_guard_refuses_symlink_into_protected_dir_and_extra_protected(self):
        real_home = os.environ["SHOAL_TEST_REAL_HOME"]
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, "ui.json")
            os.symlink(os.path.join(real_home, ".config", "shoal", "ui.json"), link)
            with self.assertRaises(config.TestGuardError):
                config.guard_write(link)
            custom = os.path.join(d, "live-custom")
            with patch.dict(os.environ, {"SHOAL_TEST_PROTECTED": custom}):
                with self.assertRaises(config.TestGuardError):
                    config.guard_write(os.path.join(custom, "settings.json"))

    def test_guard_allows_temp_dir_and_is_noop_when_unset(self):
        with tempfile.TemporaryDirectory() as d:
            config.guard_write(os.path.join(d, "ui.json"))
        real_home = os.environ["SHOAL_TEST_REAL_HOME"]
        with patch.dict(os.environ, {"SHOAL_TEST_GUARD": ""}):
            config.guard_write(os.path.join(real_home, ".config", "shoal", "ui.json"))

    def test_shared_write_helpers_raise_instead_of_writing_or_swallowing(self):
        real_home = os.environ["SHOAL_TEST_REAL_HOME"]
        bad_cfg = os.path.join(real_home, ".config")
        bad_state = os.path.join(real_home, ".local", "state")
        bad_run = f"/run/user/{os.getuid()}"
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": bad_cfg, "XDG_STATE_HOME": bad_state,
                                     "XDG_RUNTIME_DIR": bad_run, "SHOAL_SYSTEMD_USER_DIR": ""}):
            with self.assertRaises(config.TestGuardError):
                standalone.save_standalone([])
            with self.assertRaises(config.TestGuardError):
                ui_status.save_ui_config({})
            with self.assertRaises(config.TestGuardError):
                ui_status.write_cache({})
            with self.assertRaises(config.TestGuardError):
                accounts._write_signin_doc({})
            with self.assertRaises(config.TestGuardError):
                subscription_usage.collect(["codex"])
            with self.assertRaises(config.TestGuardError):
                jobs.ensure_slice("1G", "2G", unit_dir=os.path.join(bad_cfg, "systemd", "user-guard-test"), reload=False)
            with patch.object(jobs, "systemd_user_dir",
                              return_value=(os.path.join(bad_cfg, "systemd", "user-guard-test"), False)):
                with self.assertRaises(config.TestGuardError):
                    claude_daemon.write_slice(dry_run=False)
            with self.assertRaises(config.TestGuardError):
                ui_app.save_opened({})
            with self.assertRaises(config.TestGuardError):
                ui_launch.remember("local")
            with self.assertRaises(config.TestGuardError):
                ui_runs.root()
            with patch.object(priority, "marker_path",
                              return_value=os.path.join(real_home, ".local", "share", "shoal", "marker.json")):
                with self.assertRaises(config.TestGuardError):
                    priority.write_marker({"state": "on"})
            with patch.object(ui_status, "cache_path",
                              return_value=os.path.join(bad_run, "shoal-ui-guard-test", "status.json")), \
                 patch.object(ui_status, "claude_rows", return_value=[]), \
                 patch("backends.fake_sessions", return_value=None):
                with self.assertRaises(config.TestGuardError):
                    ui_status.claude_rows_cached()

    def test_child_process_inherits_guard_and_temp_home(self):
        real_home = os.environ["SHOAL_TEST_REAL_HOME"]
        code = (
            "import os, sys; sys.path.insert(0, sys.argv[1]); import config; "
            "assert os.environ['SHOAL_TEST_GUARD'] == '1'; "
            "assert os.environ['HOME'] != os.environ['SHOAL_TEST_REAL_HOME']; "
            "config.guard_write(os.path.join(sys.argv[2], '.config', 'shoal', 'ui.json'))"
        )
        r = subprocess.run([sys.executable, "-c", code, str(SHOALD), real_home], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("TestGuardError", r.stderr)

    def test_selftest_lib_sets_guard_and_redirects_home_and_xdg(self):
        lib = ROOT / "tests" / "selftest_lib.sh"
        with tempfile.TemporaryDirectory() as s:
            cmd = (
                f'. "{lib}" && shoal_test_setup "{s}" && '
                'printf "%s\\n" "$SHOAL_TEST_GUARD" "$SHOAL_TEST_REAL_HOME" "$HOME" '
                '"$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME" "$XDG_RUNTIME_DIR"'
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith("SHOAL_TEST_")}
            r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, check=True)
            lines = r.stdout.strip().splitlines()
            self.assertEqual(lines[0], "1")
            self.assertTrue(lines[1])
            for p in lines[2:]:
                self.assertTrue(p.startswith(os.path.realpath(s)) or p.startswith(s), f"{p} not under {s}")


if __name__ == "__main__":
    unittest.main()
