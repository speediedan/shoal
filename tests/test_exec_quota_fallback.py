#!/usr/bin/env python3
"""Unit tests for immediate turn-end quota fallback checks on exec harnesses."""
from __future__ import annotations

import selftest_env  # noqa: F401

import argparse
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SHOALD = ROOT / "shoal"
sys.path.insert(0, str(SHOALD))

import agy_harness  # noqa: E402
import backends  # noqa: E402
import codex_harness  # noqa: E402
import exec_harness  # noqa: E402
import health  # noqa: E402
import muse  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402


class MaybeRequestFallback(unittest.TestCase):
    def test_ignores_completed_non_quota_and_empty_session(self):
        with patch.object(backends, "spawn_detached") as sp:
            self.assertFalse(exec_harness.maybe_request_quota_fallback(
                "codex", "s-1", {"terminal": "completed", "rc": 0, "text": "ok"}))
            self.assertFalse(exec_harness.maybe_request_quota_fallback(
                "codex", "s-1", {"terminal": "failed", "rc": 1, "reason": "syntax error"}))
            self.assertFalse(exec_harness.maybe_request_quota_fallback(
                "codex", "", {"terminal": "failed", "rc": 1, "reason": "usage limit reached"}))
            sp.assert_not_called()

    def test_spawns_detached_check_for_quota_limit(self):
        with patch.object(backends, "spawn_detached") as sp:
            ok = exec_harness.maybe_request_quota_fallback(
                "codex", "thr-1",
                {"terminal": "failed", "rc": 1, "reason": "You've hit your usage limit. Try again in 2h."})
            self.assertTrue(ok)
            sp.assert_called_once()
            argv = sp.call_args.args[0]
            self.assertEqual(argv[2:], ["quota-fallback-check", "--ecosystem", "codex", "--session", "thr-1"])


class HarnessTurnEndHook(unittest.TestCase):
    def _fake_cli(self, directory: str, body: str) -> str:
        p = os.path.join(directory, "fake-cli")
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, 0o755)
        return p

    def test_codex_requests_fallback_after_releasing_lock(self):
        with tempfile.TemporaryDirectory() as d:
            pf = os.path.join(d, "prompt.txt")
            Path(pf).write_text("hi")
            cli = self._fake_cli(
                d,
                'echo \'{"type":"turn.failed","error":{"message":"usage limit reached; try again in 30m"}}\'\nexit 1',
            )
            a = argparse.Namespace(key="thr-cx", session="thr-cx", dir=d, prompt_file=pf,
                                   model="", effort="", lock_fd=-1)
            seen = {}

            def fake_spawn(argv, **_kw):
                seen["argv"] = argv
                seen["busy"] = codex_harness.busy("thr-cx")

            with patch.dict(os.environ, {"SHOAL_CODEX_STATE": os.path.join(d, "state"), "SHOAL_CODEX_BIN": cli}), \
                 patch.object(backends, "spawn_detached", side_effect=fake_spawn):
                rc = codex_harness.cmd_codex_run(a)
            self.assertEqual(rc, 1)
            self.assertEqual(seen["argv"][2:], ["quota-fallback-check", "--ecosystem", "codex", "--session", "thr-cx"])
            self.assertFalse(seen["busy"])

    def test_agy_requests_fallback_on_quota_failure(self):
        with tempfile.TemporaryDirectory() as d:
            pf = os.path.join(d, "prompt.txt")
            Path(pf).write_text("hi")
            cli = self._fake_cli(
                d,
                'echo \'{"event":"result","result":{"status":"error","error":"RESOURCE_EXHAUSTED quota exceeded"}}\'\nexit 1',
            )
            a = argparse.Namespace(key="conv-ag", session="conv-ag", dir=d, prompt_file=pf,
                                   model="", effort="", lock_fd=-1)
            with patch.dict(os.environ, {"SHOAL_AGY_STATE": os.path.join(d, "state"), "SHOAL_AGY_BIN": cli}), \
                 patch.object(backends, "spawn_detached") as sp:
                rc = agy_harness.cmd_agy_run(a)
            self.assertEqual(rc, 1)
            sp.assert_called_once()
            self.assertEqual(sp.call_args.args[0][2:],
                             ["quota-fallback-check", "--ecosystem", "google", "--session", "conv-ag"])

    def test_muse_requests_fallback_on_quota_failure(self):
        with tempfile.TemporaryDirectory() as d:
            pf = os.path.join(d, "prompt.txt")
            Path(pf).write_text("hi")
            cli = self._fake_cli(
                d,
                'echo \'{"payload":{"kind":"run_terminal","terminal":"failed","reason":"rate limit exceeded; resets in 1h"}}\'\nexit 1',
            )
            a = argparse.Namespace(session="sess-mu", dir=d, prompt_file=pf, model="", effort="", lock_fd=-1)
            with patch.dict(os.environ, {"SHOAL_MUSE_STATE": os.path.join(d, "state"), "SHOAL_MUSE_BIN": cli}), \
                 patch.object(backends, "spawn_detached") as sp:
                rc = muse.cmd_muse_run(a)
            self.assertEqual(rc, 1)
            sp.assert_called_once()
            self.assertEqual(sp.call_args.args[0][2:],
                             ["quota-fallback-check", "--ecosystem", "muse", "--session", "sess-mu"])


class HealthCheckQuotaFallback(unittest.TestCase):
    def _spec(self, root: str) -> tuple[ShoalSpec, str, Role]:
        r = Role(slug="coder", ecosystem="codex", title="coder", doc="", fill="self", session="thr-1")
        spec = ShoalSpec(sid="sfb", dir=root, incarnation=1, repos=[], ledger={"repo": "", "dir": root},
                         roles=[r], features={})
        return spec, os.path.join(root, "shoal.json"), r

    def test_no_move_leaves_health_state_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            spec, spath, role = self._spec(d)
            st_dir = os.path.join(d, "state")
            os.makedirs(st_dir, exist_ok=True)
            hjson = os.path.join(st_dir, "health.json")
            orig = json.dumps({"existing": "value"}, indent=1)
            Path(hjson).write_text(orig)

            class FakeView:
                def __init__(self, *_a):
                    pass

                def freeze(self):
                    return None

                def user_offline(self):
                    return None

                def current_queue(self, _slug):
                    return {}

            with patch.object(health.accounts, "quota_handoff_on", return_value=True), \
                 patch.object(health, "find_role_by_session", return_value=(spec, spath, role)), \
                 patch.object(health, "state_dir", return_value=st_dir), \
                 patch("ledger.Ledger") as led_cls, \
                 patch("ledger.View", FakeView), \
                 patch.object(health.accounts, "refresh_readings"), \
                 patch.object(health, "balance_observe"), \
                 patch.object(health, "quota_condition", return_value=None), \
                 patch.object(health, "context_restart") as restart:
                led_cls.return_value.pull.return_value = None
                rc = health.check_quota_fallback("codex", "thr-1")
            self.assertEqual(rc, 0)
            restart.assert_not_called()
            self.assertEqual(Path(hjson).read_text(), orig)

    def test_respects_health_lock(self):
        with tempfile.TemporaryDirectory() as d:
            spec, spath, role = self._spec(d)
            st_dir = os.path.join(d, "state")
            os.makedirs(st_dir, exist_ok=True)
            lock_fh = open(os.path.join(st_dir, "health.lock"), "w")
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with patch.object(health.accounts, "quota_handoff_on", return_value=True), \
                     patch.object(health, "find_role_by_session", return_value=(spec, spath, role)), \
                     patch.object(health, "state_dir", return_value=st_dir), \
                     patch.object(health, "quota_condition") as qcond:
                    rc = health.check_quota_fallback("codex", "thr-1")
                self.assertEqual(rc, 0)
                qcond.assert_not_called()
            finally:
                lock_fh.close()

    def test_moves_role_and_records_balance_moved(self):
        with tempfile.TemporaryDirectory() as d:
            spec, spath, role = self._spec(d)
            st_dir = os.path.join(d, "state")
            os.makedirs(st_dir, exist_ok=True)
            hjson = os.path.join(st_dir, "health.json")
            Path(hjson).write_text("{}")

            class FakeView:
                def __init__(self, *_a):
                    pass

                def freeze(self):
                    return None

                def user_offline(self):
                    return True

                def current_queue(self, _slug):
                    return {"restart_ready": True}

            cond = {"slug": "coder", "condition": "quota-handoff", "kind": "fallback",
                    "from": "codex/", "extra": ["--set-ecosystem=coder:claude"],
                    "detail": "codex -> claude: codex dry"}
            with patch.object(health.accounts, "quota_handoff_on", return_value=True), \
                 patch.object(health, "find_role_by_session", return_value=(spec, spath, role)), \
                 patch.object(health, "state_dir", return_value=st_dir), \
                 patch("ledger.Ledger") as led_cls, \
                 patch("ledger.View", FakeView), \
                 patch.object(health.accounts, "refresh_readings"), \
                 patch.object(health, "balance_observe"), \
                 patch.object(health, "quota_condition", return_value=cond), \
                 patch.object(health, "context_restart", return_value="restarted") as restart, \
                 patch("watchers.shoal_emit"):
                led_cls.return_value.pull.return_value = None
                rc = health.check_quota_fallback("codex", "thr-1")
            self.assertEqual(rc, 0)
            restart.assert_called_once_with(spec, spath, role, False, ("--set-ecosystem=coder:claude",))
            saved = json.loads(Path(hjson).read_text())
            self.assertIn("coder", saved.get("quota_moved", {}))
            self.assertEqual(saved["quota_left"]["coder"]["from"], "codex/")


class CutOffRoleIsAskedAgain(unittest.TestCase):
    """A turn cut off at the limit leaves its role `active`: every later health run asks the fallback again."""

    def conds(self, status: str, hint: str, move: bool) -> tuple[dict, int]:
        from ledger import Ledger, View
        with tempfile.TemporaryDirectory() as d:
            r = Role(slug="coder", ecosystem="codex", title="coder", doc="", fill="self", session="thr-1")
            spec = ShoalSpec(sid="sfb", dir=d, incarnation=1, repos=[], ledger={"repo": "", "dir": d}, roles=[r],
                             features={"continuation": True})
            view = View(Ledger("sfb", root=d, sync=False), spec)
            view.role_state = lambda _slug: {"state": status, "ts": "2027-01-15T07:00:00Z"}
            cond = {"slug": "coder", "condition": "quota-handoff", "key": "k", "since": "", "detail": "codex -> claude"}
            with patch.object(health, "session_between_turns", return_value=True), \
                 patch.object(backends.CodexBackend, "quota_paused", return_value=hint), \
                 patch.object(health, "continuation_cfg", return_value={}), \
                 patch.object(health, "quota_condition", return_value=cond if move else None) as asked:
                got = {c["condition"]: c for c in health.evaluate(spec, view, {})}
            return got, asked.call_count

    def test_cut_off_mid_work_moves_without_a_wake_beside_it(self):
        got, _ = self.conds("active", "in 2h", True)
        self.assertIn("quota-handoff", got)
        self.assertNotIn("turn-ended-active", got)

    def test_nothing_to_move_to_keeps_the_usual_wake(self):
        got, asked = self.conds("active", "in 2h", False)
        self.assertEqual(asked, 1)
        self.assertIn("turn-ended-active", got)

    def test_a_turn_that_ended_for_another_reason_is_not_asked(self):
        got, asked = self.conds("active", "", True)
        self.assertEqual(asked, 0)
        self.assertNotIn("quota-handoff", got)


if __name__ == "__main__":
    unittest.main()
