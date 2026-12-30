#!/usr/bin/env python3
"""Synthetic handoff sequencing and durable action-worker checks. No live sessions or ledgers."""

import selftest_env  # noqa: F401
import contextlib
import datetime
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
import backends
import handoff_flow as flow
import park
import prune
import ui_actions
import ui_herdr
import ui_runs
import ui_status
from standalone import save_standalone, load_standalone


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config"), XDG_RUNTIME_DIR=str(self.root / "run"))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.doc = self.root / "plan.md"
        self.write_doc("before")
        self.entry = {"harness": "muse", "session": "old-session", "label": "example-seat", "cwd": str(self.root),
                      "doc": str(self.doc), "model": "old-model", "effort": "high", "opened": True}
        save_standalone([self.entry, dict(self.entry, label="other", session="other-session")])
        self.args = types.SimpleNamespace(session="example-seat", prepare=True, force=False, spec=None, only="",
                                          expected_session="old-session", wait_seconds=2, doc="", ecosystem="", model="", effort="", dry_run=False)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)
        # the harness CLIs a handoff checks before it stops anything: present (a test host need not have them)
        self.exe = patch.object(backends, "harness_exe", side_effect=lambda name, wait_s=None: f"/opt/<prefix>/{name}")
        self.exe.start()
        self.addCleanup(self.exe.stop)
        # a completed Claude seat handoff prunes the seat's older jobs: recorded here, never a detached real prune
        self.auto_prune = patch.object(prune, "auto_standalone", return_value="")
        self.auto_prune_mock = self.auto_prune.start()
        self.addCleanup(self.auto_prune.stop)

    def write_doc(self, state):
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.doc.write_text(f"# Example\nLast updated: {stamp}\nCurrent task: checkpoint.\n\n## Mission\nExample.\n"
                            f"## Current state\n{state}\n## Next steps\nContinue.\n## grants-needed\nNone.\n")

    def test_standalone_checkpoint_precedes_retirement_and_cross_provider_launch(self):
        events = []
        def send(*args, **kwargs):
            events.append("checkpoint")
            self.write_doc("restart-ready")
        target = types.SimpleNamespace(create=lambda *a, **k: events.append(("create", k)) or "new-session")
        source = types.SimpleNamespace(send=send)
        with patch.object(flow, "between", return_value=True), patch.object(park, "stop_session", side_effect=lambda *a: events.append("stop") or "stopped"), \
             patch.object(backends, "get", side_effect=lambda eco: source if eco == "muse" else target):
            self.args.ecosystem = "codex"
            self.assertEqual(flow.standalone_handoff(self.args, self.entry, str(self.doc), "codex", time.monotonic() + 2), 0)
        self.assertEqual(events[:2], ["checkpoint", "stop"])
        self.assertEqual(events[2][0], "create")
        self.assertEqual(events[2][1]["model"], "", "another provider must not inherit the old model")
        rows = load_standalone()
        self.assertEqual(rows[0]["session"], "new-session")
        self.assertEqual(rows[0]["doc"], str(self.doc))
        self.assertTrue(rows[0]["opened"])
        self.assertEqual(rows[1]["session"], "other-session", "the other saved seat is retained")

    def test_unchanged_doc_times_out_without_stopping_or_launching(self):
        source = types.SimpleNamespace(send=lambda *a, **k: None)
        with patch.object(flow, "between", return_value=True), patch.object(flow, "POLL_S", 0.001), \
             patch.object(backends, "get", return_value=source), patch.object(park, "stop_session") as stop:
            with self.assertRaisesRegex(flow.HandoffError, "timed out"):
                flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 0.02)
            stop.assert_not_called()
        self.assertEqual(load_standalone()[0]["session"], "old-session")

    def test_changed_seat_is_refused_before_delivery(self):
        save_standalone([dict(self.entry, session="someone-else")])
        with patch.object(backends, "get") as backend, self.assertRaisesRegex(flow.HandoffError, "changed sessions"):
            flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 1)
        backend.assert_not_called()

    def test_preview_is_read_only_and_binds_the_session(self):
        before = (self.root / "config/shoal/ui-standalone.json").read_bytes()
        self.args.dry_run = True
        with patch.object(flow, "preflight"), patch.object(backends, "get") as backend:
            self.assertEqual(flow.run(self.args), 0)
            backend.assert_not_called()
        self.assertEqual((self.root / "config/shoal/ui-standalone.json").read_bytes(), before)
        self.args.expected_session = "stale-preview"
        with self.assertRaisesRegex(flow.HandoffError, "changed sessions"):
            flow.run(self.args)

    def test_dialog_role_plan_prepares_by_default_and_binds_immediate_handoffs_too(self):
        role = types.SimpleNamespace(slug="core", session="old-session")
        spec = types.SimpleNamespace(sid="example", roles=[role], role=lambda _: role)
        args = types.SimpleNamespace(shoal="example", role="core", session="", model="", effort="", ecosystem="", force=False)
        with patch.object(ui_actions, "_spec", return_value=spec), patch("roles.find_spec", return_value="/example/spec.json"):
            argv, _, _ = ui_actions.build("handoff", args)
            self.assertIn("--prepare", argv)
            self.assertIn("--expected-session=old-session", argv)
            args.no_prepare, args.force = True, True
            argv, _, _ = ui_actions.build("handoff", args)
            self.assertNotIn("--prepare", argv)
            self.assertIn("--force", argv)
            self.assertIn("--expected-session=old-session", argv)

    def test_dialog_standalone_plan_binds_the_saved_seat_and_start_doc(self):
        args = types.SimpleNamespace(session="example-seat", doc=str(self.doc), model="", effort="", ecosystem="", force=False)
        argv, _, _ = ui_actions.build("handoff", args)
        self.assertIn("--prepare", argv)
        self.assertIn("--session=example-seat", argv)
        self.assertIn("--expected-session=old-session", argv)
        self.assertIn("--doc=" + str(self.doc), argv)
        args.no_prepare = True
        argv, _, _ = ui_actions.build("handoff", args)
        self.assertIn("--no-prepare", argv)
        self.assertNotIn("--prepare", argv)

    def test_dialog_restart_note_and_through_question(self):
        args = types.SimpleNamespace(session="example-seat", doc="", model="", effort="", ecosystem="", force=False,
                                     note="look at the open review first", through_question=True)
        argv, _, _ = ui_actions.build("handoff", args)
        self.assertIn("--note=look at the open review first", argv)
        self.assertIn("--through-question", argv)
        args.no_prepare = True
        with self.assertRaisesRegex(ui_actions.ActError, "keep checkpoint-first on"):
            ui_actions.build("handoff", args)
        role = types.SimpleNamespace(slug="core", session="old-session")
        spec = types.SimpleNamespace(sid="example", roles=[role], role=lambda _: role)
        rargs = types.SimpleNamespace(shoal="example", role="core", session="", model="", effort="", ecosystem="", force=False,
                                      note=" read the new issue ", through_question=False)
        with patch.object(ui_actions, "_spec", return_value=spec), patch("roles.find_spec", return_value="/example/spec.json"):
            self.assertIn("--note=read the new issue", ui_actions.build("handoff", rargs)[0])
            rargs.through_question = True
            with self.assertRaisesRegex(ui_actions.ActError, "for standalone seats"):
                ui_actions.build("handoff", rargs)

    def test_restart_note_follows_the_resume_brief(self):
        self.assertTrue(flow.resume_brief("/example/plan.md").startswith("Resume from your start doc /example/plan.md"))
        self.assertNotIn("note from the operator", flow.resume_brief("/example/plan.md", "  "))
        self.assertTrue(flow.resume_brief("/example/plan.md", "check CI").endswith(
            "A note from the operator for this handoff: check CI"))
        briefs = []
        backend = types.SimpleNamespace(create=lambda *a, **k: briefs.append(k["brief"]) or "new-session")
        self.args.note = "check CI"
        with patch.object(flow, "between", return_value=True), patch.object(backends, "get", return_value=backend), \
             patch.object(park, "stop_session", return_value="stopped"):
            self.assertEqual(flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 2,
                                                     prepare=False), 0)
        self.assertEqual(len(briefs), 1)
        self.assertTrue(briefs[0].endswith("A note from the operator for this handoff: check CI"), briefs)

    def test_failure_to_retire_prevents_replacement(self):
        source = types.SimpleNamespace(send=lambda *a, **k: self.write_doc("restart-ready"), create=unittest.mock.Mock())
        with patch.object(flow, "between", return_value=True), patch.object(backends, "get", return_value=source), \
             patch.object(park, "stop_session", return_value="STILL LIVE: old"), self.assertRaisesRegex(flow.HandoffError, "did not stop"):
            flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 1)
        source.create.assert_not_called()

    def test_existing_standalone_checkpoint_can_be_used_without_another_turn(self):
        backend = types.SimpleNamespace(send=unittest.mock.Mock(), create=unittest.mock.Mock(return_value="new-session"))
        with patch.object(flow, "between", return_value=True), patch.object(backends, "get", return_value=backend), \
             patch.object(park, "stop_session", return_value="stopped"):
            self.assertEqual(flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 1, prepare=False), 0)
        backend.send.assert_not_called()
        backend.create.assert_called_once()

    def test_existing_checkpoint_refuses_a_busy_source_without_requesting_or_stopping(self):
        with patch.object(flow, "between", return_value=False), patch.object(backends, "get") as backend, \
             patch.object(park, "stop_session") as stop, self.assertRaisesRegex(flow.HandoffError, "already idle"):
            flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 1, prepare=False)
        stop.assert_not_called()
        backend.assert_not_called()

    def test_existing_checkpoint_preview_refuses_busy_invalid_or_job_dependent_state(self):
        self.args.prepare, self.args.no_prepare, self.args.dry_run = False, True, True
        for scenario in ("busy", "invalid", "job-folder"):
            with self.subTest(scenario=scenario):
                self.write_doc("existing checkpoint")
                if scenario == "invalid":
                    self.doc.write_text("# Missing checkpoint sections\n")
                jobs = (["00112233"], []) if scenario == "job-folder" else ([], [])
                with patch.object(flow, "preflight"), patch.object(flow, "between", return_value=scenario != "busy"), \
                     patch("startdoc.split_job_folders", return_value=jobs), patch.object(backends, "get") as backend, \
                     self.assertRaisesRegex(flow.HandoffError, "existing checkpoint requires"):
                    flow.run(self.args)
                backend.assert_not_called()

    def test_opencode_creation_delivers_the_resume_brief_model_and_variant(self):
        backend = backends.OpenChamberBackend()
        created = subprocess.CompletedProcess([], 0, "created ses_new123", "")
        sent = subprocess.CompletedProcess([], 0, "sent", "")
        with patch.object(backends, "_run", return_value=created), patch.object(subprocess, "run", return_value=sent) as send:
            self.assertEqual(backend.create("example-seat", str(self.root), brief="Resume from the start doc", model="example/model", effort="high"), "ses_new123")
        argv = send.call_args.args[0]
        self.assertEqual(argv[:3], ["openchamber", "session", "send"])
        self.assertEqual(argv[argv.index("--prompt") + 1], "Resume from the start doc")
        self.assertEqual(argv[argv.index("--model") + 1], "example/model")
        self.assertEqual(argv[argv.index("--variant") + 1], "high")

    def test_seat_wake_forwards_effort_to_the_opencode_send(self):
        entry = dict(self.entry, harness="opencode", session="ses-seat", model="opencode-go/muse-ember-1.1-free", effort="max")
        sent = []
        backend = types.SimpleNamespace(send=lambda *a, **k: sent.append((a, k)))
        with patch.object(flow, "standalone_entry", return_value=entry), patch.object(flow, "between", return_value=True), \
             patch.object(flow, "is_self", return_value=False), patch.object(backends, "get", return_value=backend):
            self.assertEqual(flow.wake_seat("example-seat", "wake text"), "woken: send")
        self.assertEqual(sent[0][1], {"model": "opencode-go/muse-ember-1.1-free", "effort": "max"})

    def test_opencode_role_creation_without_a_brief_does_not_double_send(self):
        backend = backends.OpenChamberBackend()
        created = subprocess.CompletedProcess([], 0, "created ses_new123", "")
        with patch.object(backends, "_run", return_value=created), patch.object(backend, "send") as send:
            self.assertEqual(backend.create("core", str(self.root)), "ses_new123")
        send.assert_not_called()

    def test_role_ready_requires_a_new_queue_and_finished_turn(self):
        role = types.SimpleNamespace(ecosystem="muse")
        spec = types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), role=lambda _: role)
        view = types.SimpleNamespace(current_queue=lambda _: {"id": "q1", "restart_ready": True},
                                     role_state=lambda _: {"state": "waiting"})
        with patch("ledger.Ledger"), patch("ledger.View", return_value=view), patch.object(park, "session_held", return_value=False), \
             patch("health.session_between_turns", return_value=True):
            self.assertTrue(flow.role_ready(spec, "core"))
            self.assertFalse(flow.role_ready(spec, "core", "q1"), "an old ready marker cannot acknowledge a new request")
            self.assertTrue(flow.role_ready(spec, "core", "q0"))
        with patch("ledger.Ledger"), patch("ledger.View", return_value=view), patch.object(park, "session_held", return_value=True):
            self.assertFalse(flow.role_ready(spec, "core"))

    def _role_workflow(self, already_ready):
        role = types.SimpleNamespace(slug="core", session="old-session", ecosystem="muse", doc=str(self.doc))
        spec = types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), role=lambda _: role)
        view = types.SimpleNamespace(current_queue=lambda _: {"id": "old-queue"})
        events, ready = [], [already_ready]
        def request(argv):
            self.assertIn("--wake", argv)
            self.assertIn("queue --restart-ready", argv[-1])
            events.append("checkpoint-request")
            self.write_doc("ready for a replacement")
            ready[0] = True
            return 0
        def handoff(*args, **kwargs):
            self.assertFalse(args[5], "the workflow never forces the lifecycle gate")
            events.append("handoff")
            role.session = "new-session"
            return 0
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "old-session"
        with patch("roles.ShoalSpec.load", return_value=spec), patch("roles.is_local", return_value=True), \
             patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
             patch.object(flow, "role_ready", side_effect=lambda *a: ready[0]), patch("ledger.Ledger"), \
             patch("ledger.View", return_value=view), patch.object(subprocess, "call", side_effect=request), \
             patch.object(park, "handoff", side_effect=handoff):
            self.assertEqual(flow.run(self.args), 0)
        self.assertEqual(events, ["handoff"] if already_ready else ["checkpoint-request", "handoff"])

    def test_role_restart_that_ends_without_a_replacement_is_reported_loudly(self):
        # 2026-11-25: a handoff stopped its role's session, then its launch failed: it must say so, not wait it out
        role = types.SimpleNamespace(slug="core", session="old-session", ecosystem="claude", doc=str(self.doc), parked={})
        spec = types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), role=lambda _: role)
        log = self.root / "context-restart-core.log"
        def handoff(*args, **kwargs):
            log.write_text("consumer core: brief -> x\n  FAIL: auto-launch failed: claude --bg failed for 'core'\n")
            return 0
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "old-session"
        import health
        with patch("roles.ShoalSpec.load", return_value=spec), patch("roles.is_local", return_value=True), \
             patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
             patch.object(flow, "role_ready", return_value=True), patch("ledger.Ledger"), patch("ledger.View"), \
             patch.object(park, "handoff", side_effect=handoff), patch.object(health, "restart_lock_held", return_value=False), \
             patch.object(backends, "claude_untrusted", return_value=""):
            with self.assertRaises(flow.HandoffFailed) as cm:
                flow.run(self.args)
        msg = str(cm.exception)
        self.assertIn("FAIL: auto-launch failed", msg)
        self.assertIn("has no running session until a restart takes", msg)
        self.assertIn("shoal restart --spec /example/spec.json --only core", msg)

    def test_a_spec_unreadable_while_the_restart_runs_is_looked_at_again(self):
        # 2026-12-29: another handoff's sync was rewriting the spec: this one ended with a traceback, its role replaced
        role = types.SimpleNamespace(slug="core", session="old-session", ecosystem="claude", doc=str(self.doc), parked={})
        spec = types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), role=lambda _: role)
        broken = [json.JSONDecodeError("Expecting value", "", 0), FileNotFoundError("shoal.json")]
        handed = []

        def load(_path):
            if handed and broken:
                raise broken.pop(0)
            if handed:
                role.session = "new-session"
            return spec
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "old-session"
        import health
        with patch("roles.ShoalSpec.load", side_effect=load), patch("roles.is_local", return_value=True), \
             patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
             patch.object(flow, "POLL_S", 0.001), patch.object(flow, "role_ready", return_value=True), \
             patch("ledger.Ledger"), patch("ledger.View"), \
             patch.object(park, "handoff", side_effect=lambda *a, **k: handed.append(1) or 0), \
             patch.object(health, "restart_lock_held", return_value=True), \
             patch.object(backends, "claude_untrusted", return_value=""):
            self.assertEqual(flow.run(self.args), 0)
        self.assertEqual((handed, broken), ([1], []))

    def test_role_parked_while_its_handoff_runs_is_reported_as_parked(self):
        # 2026-12-25: the restart leaves such a role alone; its handoff says so instead of promising a relaunch
        role = types.SimpleNamespace(slug="core", session="old-session", ecosystem="claude", doc=str(self.doc), parked={})
        spec = types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), role=lambda _: role)
        def handoff(*args, **kwargs):
            role.session, role.parked = "", {"by": "ext:op", "at": "2026-12-25T12:11:05Z"}
            return 0
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "old-session"
        import health
        with patch("roles.ShoalSpec.load", return_value=spec), patch("roles.is_local", return_value=True), \
             patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
             patch.object(flow, "role_ready", return_value=True), patch("ledger.Ledger"), patch("ledger.View"), \
             patch.object(park, "handoff", side_effect=handoff), patch.object(health, "restart_lock_held", return_value=False), \
             patch.object(backends, "claude_untrusted", return_value=""):
            with self.assertRaisesRegex(flow.HandoffError, "core was parked by ext:op while its handoff ran, so it stays parked"):
                flow.run(self.args)

    def test_standalone_launch_failure_after_the_stop_is_loud_and_keeps_the_registry(self):
        events = []
        def create(*a, **k):
            raise RuntimeError("claude --bg failed for 'example-seat': no claude executable")
        target = types.SimpleNamespace(create=create)
        source = types.SimpleNamespace(send=lambda *a, **k: self.write_doc("restart-ready"))
        with patch.object(flow, "between", return_value=True), \
             patch.object(park, "stop_session", side_effect=lambda *a: events.append("stop") or "stopped"), \
             patch.object(backends, "get", side_effect=lambda eco: source if eco == "muse" else target):
            with self.assertRaisesRegex(flow.HandoffFailed, "old session old-sess is STOPPED"):
                flow.standalone_handoff(self.args, self.entry, str(self.doc), "codex", time.monotonic() + 2)
        self.assertEqual(events, ["stop"])
        self.assertEqual(load_standalone()[0]["session"], "old-session", "the registry still names the old session")

    def test_standalone_missing_cli_refuses_before_the_stop(self):
        source = types.SimpleNamespace(send=lambda *a, **k: self.write_doc("restart-ready"))
        def missing(name, wait_s=None):
            raise backends.HarnessMissing(2, f"no {name} executable on PATH", name)
        with patch.object(flow, "between", return_value=True), patch.object(backends, "harness_exe", side_effect=missing), \
             patch.object(park, "stop_session") as stop, patch.object(backends, "get", return_value=source):
            with self.assertRaises(backends.HarnessMissing):
                flow.standalone_handoff(self.args, self.entry, str(self.doc), "codex", time.monotonic() + 2)
        stop.assert_not_called()

    def test_role_workflow_requests_checkpoint_before_using_the_unforced_gate(self):
        self._role_workflow(False)

    def test_ready_role_is_handed_off_without_an_extra_checkpoint_turn(self):
        self._role_workflow(True)

    def test_detached_worker_consumes_token_and_progress_can_be_reopened(self):
        script = self.root / "worker.py"
        script.write_text("import sys,time\n"
                          f"sys.path[:0] = {[str(PACKAGE), str(PACKAGE / 'ui')]!r}\n"
                          "import ui_runs,ui_actions,ui_herdr\n"
                          "def stream(args,log,**kw):\n"
                          " log.write('checkpoint requested\\n'); log.flush(); time.sleep(.15)\n"
                          " log.write('handoff complete\\n'); log.flush(); return 0,'handoff complete'\n"
                          "ui_actions._stream=stream\nui_herdr.log_action=lambda *a:None\n"
                          "raise SystemExit(ui_runs.worker(sys.argv[1]))\n")
        token = ui_actions._store({"verb": "handoff", "session": "example-seat", "argv": ["handoff", "--session=example-seat", "--prepare"]})
        children = []
        def spawn(argv, **kw):
            child = subprocess.Popen([sys.executable, str(script), argv[-1]], start_new_session=True, **kw)
            children.append(child)
            def cleanup():
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
            self.addCleanup(cleanup)
            return child
        with patch.object(backends, "spawn_detached", side_effect=spawn):
            started = ui_runs.start(token)
        with self.assertRaisesRegex(ui_actions.ActError, "no such plan"):
            ui_actions.take_plan(token)
        query = types.SimpleNamespace(run="", session="example-seat", shoal="", role="")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = ui_runs.status(query)
            if not status["running"]:
                break
            time.sleep(0.02)
        self.assertFalse(status["running"])
        for child in children:
            child.wait(timeout=5)
        self.assertEqual(status["rc"], 0)
        self.assertEqual(status["run"], started["run"])
        self.assertIn("checkpoint requested", status["output"])
        self.assertIn("handoff complete", status["output"])
        self.assertEqual(os.stat(ui_runs.path(started["run"])).st_mode & 0o777, 0o600)

    def test_dead_worker_is_reported_as_failure(self):
        run = "a" * 32
        ui_runs.save(run, {"running": True, "pid": 999999999, "created": time.time() - 60})
        state = ui_runs.public(run, ui_runs.read(run))
        self.assertFalse(state["running"])
        self.assertEqual(state["rc"], 1)
        self.assertIn("before reporting completion", state["output"])


    def claude_seat(self):
        entry = dict(self.entry, harness="claude", session="cccc0001-1111-4111-8111-111111111111", job="cccc0001")
        save_standalone([entry])
        self.args.expected_session = entry["session"]
        return entry

    def test_open_question_is_refused_at_once_without_waiting_or_delivering(self):
        self.claude_seat()
        with patch.object(flow, "preflight"), patch.object(flow, "question_open", return_value=True), \
             patch.object(flow, "is_self", return_value=False), patch.object(backends, "get") as backend, \
             self.assertRaisesRegex(flow.HandoffError, "open question.*--through-question"):
            flow.run(self.args)
        backend.assert_not_called()

    def test_through_question_delivers_without_waiting_for_a_turn_end(self):
        entry = self.claude_seat()
        calls = []
        def deliver(spec, role, session, text, through_question=False):
            calls.append(through_question)
            self.write_doc("restart-ready")
            return "stop+resume"
        source = types.SimpleNamespace(deliver=deliver)
        target = types.SimpleNamespace(create=lambda *a, **k: "dddd0002-2222-4222-8222-222222222222")
        between = iter([True, True, True, True])  # only after the request: the first wait is skipped
        self.args.through_question = True
        with patch.object(flow, "question_open", return_value=True), patch.object(flow, "between", side_effect=lambda e: next(between)), \
             patch.object(park, "stop_session", return_value="stopped"), \
             patch.object(backends, "get", side_effect=lambda eco: source if not calls else target):
            self.assertEqual(flow.standalone_handoff(self.args, entry, str(self.doc), "claude", time.monotonic() + 2), 0)
        self.assertEqual(calls, [True])
        row = load_standalone()[0]
        self.assertEqual((row["session"], row["job"]), ("dddd0002-2222-4222-8222-222222222222", "dddd0002"))
        self.assertEqual(row["lineage"], [{"harness": "claude", "session": entry["session"], "job": "cccc0001",
                                           "until": row["handover_state"]["at"]}])
        # the seat's older Claude jobs are pruned, keeping the session it left and the new one
        self.auto_prune_mock.assert_called_once()
        label, keep = self.auto_prune_mock.call_args.args
        self.assertEqual(label, "example-seat")
        self.assertTrue({entry["session"], "cccc0001", "dddd0002-2222-4222-8222-222222222222"} <= set(keep), keep)
        self.assertTrue(self.auto_prune_mock.call_args.kwargs.get("detach", True), "the handoff must not wait on removals")

    def _claude_handoff(self):
        entry = self.claude_seat()
        target = types.SimpleNamespace(create=lambda *a, **k: "dddd0002-2222-4222-8222-222222222222")
        with patch.object(flow, "between", return_value=True), patch.object(park, "stop_session", return_value="stopped"), \
             patch.object(backends, "get", return_value=target):
            return flow.standalone_handoff(self.args, entry, str(self.doc), "claude", time.monotonic() + 2, prepare=False)

    def test_a_failing_seat_prune_does_not_fail_the_handoff(self):
        self.write_doc("restart-ready")
        self.auto_prune_mock.side_effect = RuntimeError("claude agents listing broke")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self._claude_handoff(), 0)
        self.assertIn("Handoff complete", out.getvalue())
        self.assertIn("older Claude jobs skipped (claude agents listing broke)", out.getvalue())
        self.assertEqual(load_standalone()[0]["session"], "dddd0002-2222-4222-8222-222222222222")

    def test_a_non_claude_seat_handoff_prunes_nothing(self):
        backend = types.SimpleNamespace(create=unittest.mock.Mock(return_value="new-session"))
        with patch.object(flow, "between", return_value=True), patch.object(backends, "get", return_value=backend), \
             patch.object(park, "stop_session", return_value="stopped"):
            self.assertEqual(flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 1,
                                                     prepare=False), 0)
        self.auto_prune_mock.assert_not_called()
        # a move onto Claude does prune (older Claude jobs of the seat may exist from before)
        self.assertEqual(flow.prune_seat("example-seat", {"harness": "codex"}, "old-thread", "claude",
                                         "dddd0002-2222-4222-8222-222222222222"), "")
        self.assertEqual(self.auto_prune_mock.call_count, 1)

    def test_the_seat_prune_switch_is_honored(self):
        self.auto_prune.stop()  # the real auto_standalone: off by the host switch, so it reaches no listing or process
        try:
            with patch.dict(os.environ, SHOAL_PRUNE_STANDALONE="0"), patch.object(prune, "run") as run, \
                 patch("backends.spawn_detached") as spawn:
                self.assertEqual(flow.prune_seat("example-seat", {"harness": "claude", "job": "cccc0001"},
                                                 "cccc0001-1111", "claude", "dddd0002-2222"), "")
                run.assert_not_called()
                spawn.assert_not_called()
            with patch.dict(os.environ, SHOAL_PRUNE_STANDALONE="1", SHOAL_CONFIG=str(self.root / "host.toml")), \
                 patch("backends.spawn_detached") as spawn, patch.object(prune, "seat_log", return_value=str(self.root / "p.log")):
                did = flow.prune_seat("example-seat", {"harness": "claude", "job": "cccc0001"}, "cccc0001-1111",
                                      "claude", "dddd0002-2222")
                argv = spawn.call_args.args[0]
                self.assertIn("pruning example-seat's older Claude jobs", did)
                self.assertEqual(argv[argv.index("--seat") + 1], "example-seat")
                self.assertEqual(argv[argv.index("--keep") + 1], "cccc0001-1111,cccc0001,dddd0002-2222,dddd0002")
        finally:
            self.auto_prune.start()

    def test_a_question_does_not_stop_the_role_wait_silently(self):
        role = types.SimpleNamespace(slug="core", session="old-session", ecosystem="claude", doc=str(self.doc))
        spec = types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), role=lambda _: role)
        args = types.SimpleNamespace(session="", prepare=True, force=False, spec="/example/spec.json", only="core",
                                     expected_session="", wait_seconds=2, doc="", ecosystem="", model="", effort="", dry_run=False)
        with patch("roles.ShoalSpec.load", return_value=spec), patch("roles.is_local", return_value=True), \
             patch.object(flow, "preflight"), patch.object(flow, "role_ready", return_value=False), \
             patch.object(flow, "question_open", return_value=True), patch.object(subprocess, "call") as call, \
             self.assertRaisesRegex(flow.HandoffError, "open question"):
            flow.run(args)
        call.assert_not_called()

    def test_self_handoff_detaches_a_finisher_with_the_callers_tool_path(self):
        entry = self.claude_seat()
        self.args.no_prepare = True
        with patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/cccc0001", PATH="/example/bin:/usr/bin"), \
             patch.object(flow, "preflight"), patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
             patch.object(park, "stop_session") as stop:
            self.assertTrue(flow.is_self(entry))
            self.assertEqual(flow.run(self.args), 0)
        stop.assert_not_called()
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["systemd-run", "--user"])
        self.assertIn("-EPATH=/example/bin:/usr/bin", argv)
        self.assertIn("SHOAL_HANDOFF_DETACHED=1", argv)
        for flag in ("--no-prepare", "--await-idle"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--expected-session") + 1], entry["session"])
        with patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/cccc0001", SHOAL_HANDOFF_DETACHED="1"):
            self.assertFalse(flow.is_self(entry), "the finisher itself is not the seat")
        with patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/eeee0003"):
            self.assertFalse(flow.is_self(entry), "handing off another seat stays in the foreground")

    def test_self_handoff_must_opt_out_of_prepare(self):
        self.claude_seat()
        with patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/cccc0001"), patch.object(flow, "preflight"), \
             patch.object(subprocess, "run") as run, self.assertRaisesRegex(flow.HandoffError, "refresh your start doc, then pass --no-prepare"):
            flow.run(self.args)
        run.assert_not_called()

    def test_through_question_is_refused_for_a_role(self):
        args = types.SimpleNamespace(session="", prepare=True, force=False, spec="/example/spec.json", only="core",
                                     through_question=True, wait_seconds=2, dry_run=False)
        with self.assertRaisesRegex(flow.HandoffError, "for standalone seats"):
            flow.run(args)

    def test_self_handoff_needs_its_checkpoint_first(self):
        entry = self.claude_seat()
        self.args.no_prepare = True
        self.doc.write_text("# Example\nno stamp\n")
        with patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/cccc0001"), patch.object(flow, "preflight"), \
             patch.object(subprocess, "run", wraps=subprocess.run) as run, self.assertRaisesRegex(flow.HandoffError, "must first write a valid start doc"):
            flow.run(self.args)
        self.assertFalse([c for c in run.call_args_list if c.args and c.args[0][0] == "systemd-run"])

    def test_finisher_waits_for_two_idle_checks_before_retiring(self):
        seen = itertools.chain([False, True, False], itertools.repeat(True))
        backend = types.SimpleNamespace(create=unittest.mock.Mock(return_value="new-session"))
        self.args.await_idle = True
        with patch.object(flow, "between", side_effect=lambda e: next(seen)), patch.object(flow, "POLL_S", 0.001), \
             patch.object(backends, "get", return_value=backend), patch.object(park, "stop_session", return_value="stopped") as stop:
            self.assertEqual(flow.standalone_handoff(self.args, self.entry, str(self.doc), "muse", time.monotonic() + 2, prepare=False), 0)
        stop.assert_called_once()

    def seat_listing(self, rows):
        """The live listing (`claude agents --json`) omits a job with no worker; `--all` (the fake rows) lists it."""
        import health
        live = {str(r["sessionId"]): "busy" if r.get("state") == "working" else "idle" for r in rows if r.get("pid")}
        return patch.dict(os.environ, SHOAL_FAKE_SESSIONS=json.dumps({"claude": rows})), \
            patch.object(health, "claude_busy", return_value=live)

    def test_a_seat_whose_worker_exited_is_between_turns_and_a_wake_resumes_it(self):
        entry = self.claude_seat()
        gone = {"id": "cccc0001", "sessionId": entry["session"], "state": "done", "pid": None, "cwd": str(self.root)}
        env, busy = self.seat_listing([gone])
        with env, busy, patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/dddd0002"):
            self.assertTrue(flow.between(entry))
            self.assertEqual(flow.wake_seat("example-seat", "mail", dry_run=True), "dry-run: would wake")
            self.assertEqual(flow.wake_seat("example-seat", "mail"), "woken: resume (fake)")

    def test_a_deferred_delivery_is_not_a_wake(self):
        entry = self.claude_seat()
        # idle at its prompt, a scheduled check-in pending: a stop would drop it, so the delivery defers
        held = {"id": "cccc0001", "sessionId": entry["session"], "state": "done", "pid": 4242, "cwd": str(self.root),
                "tempo": "idle", "inFlight": {"tasks": 1, "queued": 0, "kinds": ["session_cron"]}}
        env, busy = self.seat_listing([held])
        with env, busy, patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/dddd0002"):
            self.assertTrue(flow.between(entry))
            self.assertEqual(flow.wake_seat("example-seat", "mail"), "not woken: deferred (background work in flight)")

    def test_a_working_or_unlisted_seat_is_not_woken(self):
        entry = self.claude_seat()
        working = {"id": "cccc0001", "sessionId": entry["session"], "state": "working", "pid": 4242, "cwd": str(self.root)}
        for rows in ([working], []):
            env, busy = self.seat_listing(rows)
            with env, busy, patch.dict(os.environ, CLAUDE_JOB_DIR="/jobs/dddd0002"):
                self.assertFalse(flow.between(entry))
                self.assertTrue(flow.wake_seat("example-seat", "mail", dry_run=True).startswith("not woken"))

    def _role_spec(self, session, generations, eco="muse", account="", server="", seq=1):
        role = types.SimpleNamespace(slug="core", session=session, ecosystem=eco, doc=str(self.doc),
                                     account=account, server=server, seq=seq)
        return types.SimpleNamespace(sid="example", ledger_dir="", dir=str(self.root), home="",
                                     generations=generations, role=lambda slug: role if slug == "core" else None)

    def _gen(self, inc, session, ended="", seq=1):
        return {"gen": f"g{inc}", "incarnation": inc, "started_utc": f"2026-12-01T00:0{inc}:00Z",
                "ended_utc": ended, "sessions": {"core": session}, "seqs": {"core": seq}, "run": {}}

    def test_role_handoff_follows_same_role_context_restart_and_asks_if_not_ready(self):
        s1 = self._role_spec("sess-1", [self._gen(1, "sess-1", seq=1)], seq=1)
        s2 = self._role_spec("sess-2", [self._gen(1, "sess-1", ended="2026-12-01T00:02:00Z", seq=1),
                                        self._gen(2, "sess-2", seq=2)], seq=2)
        s3 = self._role_spec("sess-3", [self._gen(1, "sess-1", ended="2026-12-01T00:02:00Z", seq=1),
                                        self._gen(2, "sess-2", ended="2026-12-01T00:03:00Z", seq=2),
                                        self._gen(3, "sess-3", seq=3)], seq=3)
        seq_specs = [s1, s1, s2, s2, s2, s3]
        state = {"i": 0, "requests": 0, "ready": False, "handed": False}
        self.doc.write_text(self.doc.read_text().replace("Last updated: 20", "Last updated: 19", 1))  # older than any request

        def load(_path):
            idx = min(state["i"], len(seq_specs) - 1)
            return seq_specs[idx]

        def role_ready(spec, slug, prev_q=""):
            if spec.role(slug).session == "sess-1" and state["requests"] == 1:
                state["i"] = 2  # context handover happens right after first request
                return False
            return state["ready"]

        def request(argv):
            state["requests"] += 1
            if state["requests"] == 2:
                state["i"] = 4  # sess-2 answers the second request, with its start doc refreshed
                self.write_doc("sess-2")
                state["ready"] = True
            return 0

        def handoff(*args, **kwargs):
            state["handed"] = True
            state["i"] = 5
            return 0

        view = types.SimpleNamespace(current_queue=lambda _: {"id": "q0"})
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "sess-1"
        with patch("roles.ShoalSpec.load", side_effect=load), patch("roles.is_local", return_value=True), \
             patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
             patch.object(flow, "POLL_S", 0.001), patch.object(flow, "role_ready", side_effect=role_ready), \
             patch("ledger.Ledger"), patch("ledger.View", return_value=view), \
             patch.object(subprocess, "call", side_effect=request), patch.object(park, "handoff", side_effect=handoff), \
             patch("reconcile.limit_stop", return_value=None):
            self.assertEqual(flow.run(self.args), 0)
        self.assertEqual(state["requests"], 2, "must ask the restarted session when it is not restart-ready")
        self.assertTrue(state["handed"])

    def test_role_handoff_follows_same_role_restart_already_ready_without_second_request(self):
        s1 = self._role_spec("sess-1", [self._gen(1, "sess-1", seq=1)], seq=1)
        s2 = self._role_spec("sess-2", [self._gen(1, "sess-1", ended="2026-12-01T00:02:00Z", seq=1),
                                        self._gen(2, "sess-2", seq=2)], seq=2)
        s3 = self._role_spec("sess-3", [self._gen(1, "sess-1", ended="2026-12-01T00:02:00Z", seq=1),
                                        self._gen(2, "sess-2", ended="2026-12-01T00:03:00Z", seq=2),
                                        self._gen(3, "sess-3", seq=3)], seq=3)
        state = {"spec": s1, "requests": 0}

        def role_ready(spec, slug, prev_q=""):
            if spec.role(slug).session == "sess-1" and state["requests"] == 1:
                state["spec"] = s2
                return False
            return spec.role(slug).session == "sess-2"

        def request(argv):
            state["requests"] += 1
            return 0

        def handoff(*args, **kwargs):
            state["spec"] = s3
            return 0

        view = types.SimpleNamespace(current_queue=lambda _: {"id": "q0"})
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "sess-1"
        with patch("roles.ShoalSpec.load", side_effect=lambda _: state["spec"]), \
             patch("roles.is_local", return_value=True), patch("roles.state_dir", return_value=str(self.root)), \
             patch.object(flow, "preflight"), patch.object(flow, "POLL_S", 0.001), \
             patch.object(flow, "role_ready", side_effect=role_ready), patch("ledger.Ledger"), \
             patch("ledger.View", return_value=view), patch.object(subprocess, "call", side_effect=request), \
             patch.object(park, "handoff", side_effect=handoff), patch("reconcile.limit_stop", return_value=None):
            self.assertEqual(flow.run(self.args), 0)
        self.assertEqual(state["requests"], 1, "already-ready replacement must not be asked again")

    def test_role_handoff_follows_at_most_twice(self):
        gens = [self._gen(1, "sess-1", seq=1)]
        specs = [self._role_spec("sess-1", list(gens), seq=1)]
        for i in (2, 3, 4):
            gens[-1] = dict(gens[-1], ended_utc=f"2026-12-01T00:0{i}:00Z")
            gens.append(self._gen(i, f"sess-{i}", seq=i))
            specs.append(self._role_spec(f"sess-{i}", list(gens), seq=i))
        state = {"i": 0, "requests": 0}

        def load(_path):
            return specs[state["i"]]

        def role_ready(spec, slug, prev_q=""):
            if state["requests"] > state["i"] and state["i"] < 3:
                state["i"] += 1
            return False

        def request(argv):
            state["requests"] += 1
            return 0

        view = types.SimpleNamespace(current_queue=lambda _: {"id": "q0"})
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "sess-1"
        with patch("roles.ShoalSpec.load", side_effect=load), patch("roles.is_local", return_value=True), \
             patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
             patch.object(flow, "POLL_S", 0.001), patch.object(flow, "role_ready", side_effect=role_ready), \
             patch("ledger.Ledger"), patch("ledger.View", return_value=view), \
             patch.object(subprocess, "call", side_effect=request), patch("reconcile.limit_stop", return_value=None):
            with self.assertRaisesRegex(flow.HandoffError, "changed sessions while waiting"):
                flow.run(self.args)
        self.assertEqual(state["requests"], 3, "follows twice (sess-1 -> sess-2 -> sess-3), refuses on sess-4")

    def test_role_handoff_refuses_other_provider_account_host_or_unrecorded_change(self):
        base = self._role_spec("sess-1", [self._gen(1, "sess-1", seq=1)], seq=1)
        g2 = [self._gen(1, "sess-1", ended="2026-12-01T00:02:00Z", seq=1), self._gen(2, "sess-2", seq=2)]
        cases = {
            "provider": self._role_spec("sess-2", g2, eco="codex", seq=2),
            "account": self._role_spec("sess-2", g2, account="alt", seq=2),
            "host": self._role_spec("sess-2", g2, server="other-host", seq=2),
            "unrecorded": self._role_spec("sess-2", [self._gen(1, "sess-1", seq=1)], seq=1),
        }
        view = types.SimpleNamespace(current_queue=lambda _: {"id": "q0"})
        self.args.session, self.args.spec, self.args.only, self.args.expected_session = "", "/example/spec.json", "core", "sess-1"
        for name, changed in cases.items():
            with self.subTest(case=name):
                state = {"spec": base}
                def request(argv):
                    state["spec"] = changed
                    return 0
                with patch("roles.ShoalSpec.load", side_effect=lambda _: state["spec"]), \
                     patch("roles.is_local", side_effect=lambda r, s: not getattr(r, "server", "")), \
                     patch("roles.state_dir", return_value=str(self.root)), patch.object(flow, "preflight"), \
                     patch.object(flow, "POLL_S", 0.001), patch.object(flow, "role_ready", return_value=False), \
                     patch("ledger.Ledger"), patch("ledger.View", return_value=view), \
                     patch.object(subprocess, "call", side_effect=request), \
                     patch("reconcile.limit_stop", return_value=None):
                    with self.assertRaisesRegex(flow.HandoffError, "changed sessions while waiting"):
                        flow.run(self.args)

if __name__ == "__main__":
    unittest.main()
