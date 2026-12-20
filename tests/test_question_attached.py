#!/usr/bin/env python3
"""A client left attached at a Claude role's open question while the maintainer is offline (2026-12-05/06: a view left
open from another host held a role's answers for 9 hours, and health said only that its wakes were held).

Covers `shoal detach` (which process is a client, what is ended, the role's own host over its route), the watcher's
record of the client at the question, health's `question-attached` finding and its page to the operator seats, and the
note `offline on` prints. Synthetic throughout: a fake process table, a fake host route, a fake offline record; nothing
is signalled and no harness or ssh is run."""

import selftest_env  # noqa: F401
import contextlib
import datetime
import io
import os
from pathlib import Path
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
import detach  # noqa: E402
import health  # noqa: E402
import ledger  # noqa: E402
import ledger_watch  # noqa: E402
import routes  # noqa: E402
import worker  # noqa: E402

SID = "alpha-20261201-000000"
SESSION = "c0ffee11-2222-4333-8444-555566667777"
HEAD = SESSION[:8]
JOB = "9a8b7c6d"


def role(slug="graph", eco="claude", session=SESSION, server=""):
    return types.SimpleNamespace(slug=slug, ecosystem=eco, session=session, server=server, label=slug)


def spec_of(*roles, features=None):
    return types.SimpleNamespace(sid=SID, home="", roles=list(roles), features=features or {}, ledger_dir="",
                                 role=lambda s: next((r for r in roles if r.slug == s), None))


def ago(m):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")


# a process table on the role's host: the session's worker, its watcher, the views and the clients
TABLE = {
    100: ["/opt/<prefix>/bin/claude", "--bg", "--resume", SESSION],                       # the session's worker
    101: ["python3", "/opt/<prefix>/shoal/cli.py", "ledger-watch", "--shoal", SID, "--slug", "graph", "--wake",
          "direct", "--session", SESSION],                                                 # its watcher
    102: ["python3", "/opt/<prefix>/shoal/cli.py", "view", SID, "graph"],                  # the view that ran the client
    103: ["/opt/<prefix>/bin/claude", "attach", HEAD],                                     # THE client
    104: ["/opt/<prefix>/bin/claude", "attach", "0000aaaa"],                               # another role's client
    105: ["bash", "-c", f"claude attach {HEAD}"],                                          # a shell line, not a client
}


class ClientFormTests(unittest.TestCase):
    def test_each_harness_attach_form_is_a_client_and_nothing_else_is(self):
        ids = (SESSION, HEAD)
        self.assertEqual(detach.client_form(["claude", "attach", HEAD], "claude", ids), f"claude attach {HEAD}")
        self.assertEqual(detach.client_form(["node", "/opt/<prefix>/bin/codex", "resume", SESSION, "-m", "x"], "codex",
                                            ids), f"codex resume {SESSION}")
        self.assertEqual(detach.client_form(["/opt/<prefix>/bin/muse", "resume", SESSION], "muse", ids),
                         f"muse resume {SESSION}")
        self.assertEqual(detach.client_form(["/opt/<prefix>/bin/opencode", "--server", "http://127.0.0.1:4096",
                                             "--session", SESSION], "opencode", ids),
                         f"opencode --server ... --session {SESSION}")
        self.assertEqual(detach.client_form(["opencode", "attach", "http://127.0.0.1:4096", "--session", SESSION],
                                            "opencode", ids), f"opencode attach ... --session {SESSION}")
        for argv in TABLE[100], TABLE[101], TABLE[102], TABLE[104], TABLE[105], \
                ["python3", "/opt/<prefix>/shoal/cli.py", "codex-tail", "--session", SESSION, "--allow-interactive"], \
                ["muse", "resume", SESSION, "--no-session-log"], ["claude", "attach"], []:
            eco = "muse" if argv[:1] == ["muse"] else "claude"
            self.assertEqual(detach.client_form(argv, eco, ids), "", argv)
        self.assertEqual(detach.client_form(["claude", "attach", HEAD], "codex", ids), "", "another harness's form")

    def test_attached_clients_reads_the_job_id_only_for_a_client_naming_neither_spec_id(self):
        calls = []

        def job(r):
            calls.append(r.slug)
            return JOB
        with patch.object(detach, "claude_job", side_effect=job):
            self.assertEqual(detach.attached_clients(role(), {103: TABLE[103], 100: TABLE[100]}),
                             [(103, f"claude attach {HEAD}")])
            self.assertEqual(calls, [], "the session id's head matched: no listing read")
            self.assertEqual(detach.attached_clients(role(), {100: TABLE[100], 101: TABLE[101]}), [])
            self.assertEqual(calls, [], "no client form on this host: no listing read")
            self.assertEqual(detach.attached_clients(role(), {7: ["claude", "attach", JOB], 104: TABLE[104]}),
                             [(7, f"claude attach {JOB}")], "the job id (stable across /clear) is the role's")
            self.assertEqual(calls, ["graph"])
        self.assertEqual(detach.attached_clients(role(session=""), TABLE), [], "a parked role has no clients")


class DetachTests(unittest.TestCase):
    def run_detach(self, r, table, gone=True, dry_run=False, sig_error=None):
        kills = []

        def signal_client(pid):
            if sig_error:
                raise sig_error
            kills.append(pid)
        out = io.StringIO()
        with patch.object(detach, "proc_table", return_value=dict(table)), \
             patch.object(detach, "claude_job", return_value=""), \
             patch.object(detach, "signal_client", side_effect=signal_client), \
             patch.object(detach, "client_gone", side_effect=lambda pid: gone and pid in kills), \
             patch.object(detach, "DETACH_WAIT_S", 0.3), \
             patch.object(detach.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            rc = detach.detach_here(spec_of(r), r, dry_run)
        return rc, out.getvalue(), kills

    def test_only_the_attach_client_is_ended_and_said(self):
        rc, out, kills = self.run_detach(role(), TABLE)
        self.assertEqual((rc, kills), (0, [103]), out)
        self.assertIn(f"killed pid 103 (`claude attach {HEAD}`) on host-a: the client attached to graph's session "
                      "(SIGTERM); the session, its watcher and any view were left alone", out)
        self.assertIn("graph: its watcher delivers what it held at its next tick", out)

    def test_dry_run_ends_nothing_and_no_client_is_nothing_to_do(self):
        rc, out, kills = self.run_detach(role(), TABLE, dry_run=True)
        self.assertEqual((rc, kills), (0, []))
        self.assertIn(f"[dry-run] would end pid 103 (`claude attach {HEAD}`) on host-a", out)
        rc, out, kills = self.run_detach(role(), {k: v for k, v in TABLE.items() if k != 103})
        self.assertEqual((rc, kills), (0, []))
        self.assertIn("graph: no client is attached to its claude session on host-a; nothing to do", out)

    def test_a_client_that_stays_or_cannot_be_signalled_fails(self):
        rc, out, kills = self.run_detach(role(), TABLE, gone=False)
        self.assertEqual((rc, kills), (1, [103]))
        self.assertIn("did not exit on SIGTERM", out)
        rc, out, _ = self.run_detach(role(), TABLE, sig_error=ProcessLookupError())
        self.assertEqual(rc, 0)
        self.assertIn("had already exited", out)

    def test_a_codex_client_is_matched_by_its_thread(self):
        r = role(eco="codex", session="019a0b1c-0000-7000-8000-00000000abcd")
        table = {9: ["node", "/opt/<prefix>/bin/codex", "resume", r.session],
                 10: ["/opt/<prefix>/bin/codex", "exec", "resume", r.session, "-"]}
        rc, out, kills = self.run_detach(r, table)
        self.assertEqual((rc, kills), (0, [9]), out)

    def test_a_role_on_another_host_is_detached_there_over_its_route(self):
        r = role(server="host-b")
        spec = spec_of(r)
        a = types.SimpleNamespace(sid=SID, spec="", slug="graph", dry_run=True, here=False)
        runs = []

        def run(argv, **kw):
            runs.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="[dry-run] would end pid 7 (`claude attach x`) on host-b\n",
                                               stderr="")
        import roles
        out = io.StringIO()
        with patch.object(roles.ShoalSpec, "load", return_value=spec), patch.object(roles, "find_spec", return_value=""), \
             patch.object(routes, "route", return_value={"ssh": "<user>@host-b"}), \
             patch.object(routes, "resolve_host", return_value=""), \
             patch.object(detach.subprocess, "run", side_effect=run), \
             patch.object(detach, "detach_here", side_effect=AssertionError("never here")), \
             patch.object(detach.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            rc = detach.cmd_detach(a)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(len(runs), 1)
        self.assertIn(f"shoal detach --shoal {SID} --slug graph --here --dry-run", runs[0][-1])
        self.assertIn("on host-b: [dry-run] would end pid 7", out.getvalue())
        out = io.StringIO()
        with patch.object(roles.ShoalSpec, "load", return_value=spec), patch.object(roles, "find_spec", return_value=""), \
             patch.object(routes, "route", return_value=None), \
             patch.object(detach.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            self.assertEqual(detach.cmd_detach(a), 2)
        self.assertIn("this host has no route to it", out.getvalue())


class WatcherRecordTests(unittest.TestCase):
    def test_the_question_hold_records_its_client_and_health_reads_it(self):
        me = os.getpid()  # current_hold needs a live /proc entry for the client
        sc = {}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ledger_watch.note_hold(sc, "question", 2)
            with patch.object(detach, "attached_clients", return_value=[(me, f"claude attach {HEAD}")]):
                ledger_watch.note_question_client(sc, role())
        self.assertEqual((sc["held_pid"], sc["held_client"]), (str(me), f"pid {me}, `claude attach {HEAD}`"))
        first = sc["held_pid_since"]
        h = ledger_watch.current_hold(sc, True)
        self.assertEqual((h["client_pid"], h["client_since"], h["attached"]), (me, first, False))
        self.assertIn("at an open question since", ledger_watch.hold_text(h))
        self.assertIn(f"a client attached (pid {me})", ledger_watch.hold_text(h))
        with contextlib.redirect_stdout(out), \
             patch.object(detach, "attached_clients", return_value=[(me, f"claude attach {HEAD}")]):
            ledger_watch.note_question_client(sc, role())
        self.assertEqual(sc["held_pid_since"], first, "the same client keeps its first sighting")
        with contextlib.redirect_stdout(out), patch.object(detach, "attached_clients", return_value=[]):
            ledger_watch.note_question_client(sc, role())
        self.assertNotIn("held_pid", sc)
        self.assertEqual(ledger_watch.current_hold(sc, True)["client_pid"], 0)
        self.assertEqual(sc["held_reason"], "question", "the question still holds")
        sc.update(held_pid="999999999", held_pid_since=first)
        self.assertEqual(ledger_watch.current_hold(sc, True)["client_pid"], 0, "a client that has gone holds nothing")
        with contextlib.redirect_stdout(out):
            ledger_watch.note_hold(sc, "", 0)
        self.assertFalse(any(k.startswith("held_") for k in sc), sc)


class HealthTests(unittest.TestCase):
    def hold(self, m=15, pid=4242):
        return {"reason": "question", "since": ago(m + 5), "events": 3, "client": f"pid {pid}, `claude attach {HEAD}`",
                "pid": 0, "attached": False, "client_pid": pid, "client_since": ago(m)}

    def test_raised_only_offline_and_past_its_threshold_with_the_remedy(self):
        spec, r = spec_of(role()), role()
        with patch.object(health.config, "server", return_value="host-a"):
            c = health.question_attached(spec, r, self.hold(), True)
            self.assertEqual((c["condition"], c["slug"], c["pid"]), ("question-attached", "graph", 4242))
            self.assertTrue(c["detail"].startswith("held: client attached (pid 4242 on host-a) with an open question; "
                                                   "user offline."), c["detail"])
            self.assertIn(f"`shoal detach --shoal {SID} --slug graph`", c["detail"])
            self.assertIsNone(health.question_attached(spec, r, self.hold(), False), "online: nothing")
            self.assertIsNone(health.question_attached(spec, r, self.hold(m=5), True), "inside the threshold")
            self.assertIsNone(health.question_attached(spec, r, dict(self.hold(), client_pid=0), True), "no client")
            slow = spec_of(r, features={"health": {"question_attached_min": 30}})
            self.assertIsNone(health.question_attached(slow, r, self.hold(), True), "the config key sets it")
            self.assertIsNotNone(health.question_attached(slow, r, self.hold(m=31), True))
        self.assertIn("question-attached", health.HOLD_EXEMPT)
        self.assertEqual(health.LADDERS["question-attached"], [(0, "page")])

    def test_the_page_goes_to_each_recorded_seat_once_and_the_return_summary(self):
        mails, woke = [], []

        class FakeLedger:
            def __init__(self, *a, **k):
                pass

            def append(self, by, typ, **k):
                mails.append((by, typ, k["to"], k["kind"]))
                return {}
        view = types.SimpleNamespace(user_offline=lambda: {"ts": ago(60), "proxy": [
            {"label": "ops", "host": "host-a"}, {"label": "night", "host": "host-b"}]})
        state = {}
        with patch.object(ledger, "Ledger", FakeLedger), patch.object(health.config, "server", return_value="host-a"), \
             patch.object(health, "tell_seat", side_effect=lambda label, text: woke.append(label) or "woken: deliver"):
            ch = health.page_seats(spec_of(role()), view, "graph: held: client attached", state)
        self.assertEqual(mails, [("shoal", "msg", "ext:ops", "info"), ("shoal", "msg", "ext:night", "info")])
        self.assertEqual(woke, ["ops"], "only a seat on this host is woken from here")
        self.assertIn("ops: mailed; woken: deliver", ch)
        self.assertIn("night@host-b: mailed (its mail watch on host-b reads it)", ch)
        self.assertEqual(len(state["deferred_pages"]), 1)
        # no seat recorded: a maintainer page (deferred while offline)
        view = types.SimpleNamespace(user_offline=lambda: {"ts": ago(60)})
        with patch.object(health, "page_user", return_value="deferred (user offline)"), \
             patch.object(health.config, "server", return_value="host-a"):
            ch = health.page_seats(spec_of(role()), view, "x", {})
        self.assertEqual(ch, "deferred (user offline) (no operator seat recorded: `offline on --proxy`)")


class OfflineOnTests(unittest.TestCase):
    def test_offline_on_names_each_open_question_with_a_client_and_detaches_nothing(self):
        a, b, far = role("graph"), role("tune", session="d00d0000-1111-4222-8333-444455556666"), role("far",
                                                                                                    server="host-b")
        spec = spec_of(a, b, far)
        table = {103: TABLE[103], 8: ["claude", "attach", "d00d0000"], 9: ["claude", "attach", "f00f0000"]}
        out = io.StringIO()
        with patch.object(detach, "proc_table", return_value=table), patch.object(detach, "claude_job", return_value=""), \
             patch.object(detach, "open_question", side_effect=lambda r: r.slug == "graph"), \
             patch.object(detach, "signal_client", side_effect=AssertionError("offline on never detaches")), \
             patch.object(detach.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            worker.print_question_holds(spec)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(lines[0], f"  QUESTION HELD: graph is at an open question with a client attached (pid 103, "
                                   f"`claude attach {HEAD}`, on host-a): answers sent to it wait until that client "
                                   f"exits. If nobody is typing in it: `shoal detach --shoal {SID} --slug graph` "
                                   f"(not done for you)")


if __name__ == "__main__":
    unittest.main()
