#!/usr/bin/env python3
"""`offline` from the actions dialog: a detached apply that a status call follows (Herdr's exec ends a call at 30 s),
and `offline off` itself, its wakes and GitHub reads a few at a time with the record still first (here with `--wait`, or
`on`: the wakes in the command; tests/test_offline_return.py has the detached ones). Synthetic: no live ledger, session
or GitHub."""

import selftest_env  # noqa: F401
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
import backends  # noqa: E402
import health  # noqa: E402
import offline_return  # noqa: E402
import ui_actions  # noqa: E402
import ui_runs  # noqa: E402
import worker  # noqa: E402


class DetachedOfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config"), XDG_RUNTIME_DIR=str(self.root / "run"))
        env.start()
        self.addCleanup(env.stop)

    def spawn_with(self, body: str):
        """spawn_detached as a worker whose shoal verb is `body` (a stub of ui_actions._stream)."""
        script = self.root / "worker.py"
        script.write_text("import sys,time\n"
                          f"sys.path[:0] = {[str(PACKAGE), str(PACKAGE / 'ui')]!r}\n"
                          "import ui_runs,ui_actions,ui_herdr\n"
                          "def stream(args,log,timeout=120):\n" + body +
                          "ui_actions._stream=stream\nui_herdr.log_action=lambda *a:None\n"
                          "raise SystemExit(ui_runs.worker(sys.argv[1]))\n")

        def spawn(argv, **kw):
            child = subprocess.Popen([sys.executable, str(script), argv[-1]], start_new_session=True, **kw)

            def cleanup():
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
            self.addCleanup(cleanup)
            return child
        return spawn

    def wait_done(self, query, seconds=8):
        deadline = time.monotonic() + seconds
        seen_running = False
        while time.monotonic() < deadline:
            st = ui_runs.status(query)
            seen_running |= st["running"]
            if not st["running"]:
                return st, seen_running
            time.sleep(0.02)
        self.fail(f"the run did not end: {st}")

    def test_scoped_offline_runs_detached_and_reopens_by_scope_with_its_whole_result(self):
        # each shoal's verb writes as it goes; a run longer than a dialog's call is followed, not waited on
        body = (" sid = args[args.index('--shoal') + 1]\n"
                " log.write(f'waking r1, r2 ({sid})\\n'); log.flush(); time.sleep(.3)\n"
                " out = f'user-offline off [ev-{sid}]; woke [r1, r2]\\n' + ''.join(f'  ASK r1 [{i}]: ask {i}\\n' for i in range(1, 400))\n"
                " log.write(out); log.flush(); return 0, out\n")
        argvs = [["offline", "off", "--shoal", "alpha-20261101-000000"], ["offline", "off", "--shoal", "beta-20261101-000000"]]
        token = ui_actions._store({"verb": "offline", "shoal": "", "scope": "all", "role": "", "argvs": argvs})
        with patch.object(backends, "spawn_detached", side_effect=self.spawn_with(body)):
            started = ui_runs.start(token)
        self.assertTrue(started["run"] and started["verb"] == "offline" and started["scope"] == "all", started)
        with self.assertRaisesRegex(ui_actions.ActError, "no such plan"):
            ui_actions.take_plan(token)  # one use: the worker took it
        by_scope = types.SimpleNamespace(run="", verb="offline", scope="all", shoal="", role="", session="")
        st, seen_running = self.wait_done(by_scope)
        self.assertTrue(seen_running, "the first status calls see it running (the dialog follows it)")
        self.assertEqual((st["run"], st["rc"], st["verb"]), (started["run"], 0, "offline"))
        self.assertGreater(st["finished"], 0)
        # the whole result, not the running tail: every shoal named, every ask listed
        self.assertIn("== alpha-20261101-000000", st["output"])
        self.assertIn("== beta-20261101-000000", st["output"])
        self.assertEqual(st["output"].count("ASK r1 [1]: ask 1\n"), 2)
        self.assertIn("ASK r1 [399]: ask 399", st["output"])
        self.assertGreater(len(st["output"].encode()), ui_runs.RUNNING_TAIL)
        saved = ui_runs.read(st["run"])
        self.assertIn("== alpha-20261101-000000\nuser-offline off [ev-alpha-20261101-000000]", saved["output"])
        # a status for one shoal's offline, or for a handoff, does not pick up the scoped run
        one = types.SimpleNamespace(run="", verb="offline", scope="", shoal="alpha-20261101-000000", role="", session="")
        self.assertIsNone(ui_runs.status(one)["run"])
        ho = types.SimpleNamespace(run="", verb="", scope="", shoal="alpha-20261101-000000", role="r1", session="")
        self.assertIsNone(ui_runs.status(ho)["run"])

    def test_one_shoal_freeze_reopens_by_shoal_and_a_failure_keeps_its_exit(self):
        body = " log.write('freeze on\\n'); log.flush(); return 3, 'freeze on\\nERROR: push failed'\n"
        argv = ["freeze", "on", "--shoal", "alpha-20261101-000000"]
        token = ui_actions._store({"verb": "freeze", "shoal": "alpha-20261101-000000", "role": "", "argv": argv})
        with patch.object(backends, "spawn_detached", side_effect=self.spawn_with(body)):
            started = ui_runs.start(token)
        q = types.SimpleNamespace(run="", verb="freeze", scope="", shoal="alpha-20261101-000000", role="", session="")
        st, _ = self.wait_done(q)
        self.assertEqual((st["run"], st["rc"], st["running"]), (started["run"], 3, False))
        wrong = types.SimpleNamespace(run="", verb="offline", scope="", shoal="alpha-20261101-000000", role="", session="")
        self.assertIsNone(ui_runs.status(wrong)["run"], "a freeze run is not an offline run")

    def test_background_apply_is_refused_for_a_quick_verb(self):
        token = ui_actions._store({"verb": "msg", "shoal": "a", "role": "r", "argv": ["msg", "--shoal", "a"]})
        with self.assertRaisesRegex(ui_actions.ActError, "background apply is for handoff, offline, freeze plans"):
            ui_runs.start(token)

    def test_a_dead_worker_names_its_verb(self):
        run = "b" * 32
        ui_runs.save(run, {"running": True, "pid": 999999999, "created": time.time() - 60,
                           "plan": {"verb": "offline", "scope": "all"}})
        st = ui_runs.public(run, ui_runs.read(run))
        self.assertEqual((st["running"], st["rc"], st["verb"]), (False, 1, "offline"))
        self.assertIn("Offline worker ended before reporting completion", st["output"])


class FakeView:
    def __init__(self, asks, offline=True, states=None, events=None, proxy=None):
        self.asks, self.offline, self.done, self.states, self.proxy = asks, offline, {}, states or {}, proxy
        self.ledger = types.SimpleNamespace(events=lambda: list(events or []))

    def user_offline(self):
        if not self.offline:
            return None
        return {"ts": "2026-11-20T00:00:00Z", **({"proxy": self.proxy} if self.proxy else {})}

    def current_queue(self, slug):
        return {"asks": self.asks.get(slug, [])}

    def role_state(self, slug):
        return self.states.get(slug, {})


class OfflineOffTests(unittest.TestCase):
    """`offline off --wait` on a synthetic shoal: the record first, the wakes a few at a time, the listing bounded."""

    def setUp(self):
        self.emitted = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.object(offline_return, "emit", side_effect=lambda *a, **k: self.emitted.append((a, k))),
                  patch.object(offline_return, "slot_dir", return_value=tmp.name),
                  patch.object(worker, "sync_push", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def run_off(self, asks, wake, states, budget=5.0, dry_run=False, role_states=None, features=None, roles=None,
                remote=None, sync=True, ledger_events=None, seats=None, seat_wake=None, state="off", proxy=None,
                cur_proxy=None, config_seats=None, seat_hosts=None):
        events, lock = [], threading.Lock()
        self.records = []
        roles = roles or [types.SimpleNamespace(slug=s) for s in ("r1", "r2", "r3", "r4", "idle")]
        spec = types.SimpleNamespace(sid="alpha-20261101-000000", ledger_dir="", effective_repos=["example/app"],
                                     roles=roles, features=features or {}, path="/specs/alpha/shoal.json")

        def append(by, typ, **k):
            events.append(("record", k.get("state")) if typ == "system" else (typ, by, k.get("to"), k.get("wake")))
            if typ == "system":
                self.records.append(k)
            return {"id": "ev1", "ts": "2026-11-20T16:09:00Z"}
        led = types.SimpleNamespace(append=append, sync=sync, root="/clone")

        def wakes_on_host(host, sid, state):
            with lock:
                events.append(("host", host))
            return (remote or {}).get(host, "woke nobody")

        def ref_state(ref, live=True):
            if ref in states and live:
                delay, st = states[ref]
                time.sleep(delay)
                with lock:
                    events.append(("read", ref))
                    cache[ref] = st
            return cache.get(ref, "UNKNOWN")
        cache = {}

        def request_wake(spec_, slug, reason, condition="", dry_run=False, banner=None):
            with lock:
                events.append(("wake", slug))
            return wake(slug)
        a = types.SimpleNamespace(sid=spec.sid, spec="", state=state, until="", note="", force=False, dry_run=dry_run,
                                  no_sync=True, ledger_dir="", proxy=list(proxy or []), wait=True)
        out = io.StringIO()
        import handoff_flow
        import standalone

        def wake_seat(label, text, dry_run=False):
            with lock:
                events.append(("seat", label, text))
            got = (seat_wake or {}).get(label, "woken: deliver")
            if isinstance(got, Exception):
                raise got
            return got

        def tell_on_host(host, label, sids, at):
            with lock:
                events.append(("seat-host", host, label, tuple(sids)))
            return (seat_hosts or {}).get(host, f"seat {label}: woken: deliver")
        view = FakeView(asks, offline=state == "off", states=role_states, events=ledger_events, proxy=cur_proxy)
        with patch.object(worker, "_load", return_value=(spec, led, view)), \
             patch.object(standalone, "load_standalone", return_value=list(seats or [])), \
             patch.object(handoff_flow, "wake_seat", side_effect=wake_seat), \
             patch.object(worker, "View", return_value=FakeView({}, offline=False)), \
             patch.object(worker, "known_repos", return_value={}), patch.object(worker, "ref_state", side_effect=ref_state), \
             patch.object(worker, "HINT_BUDGET_S", budget), patch.object(health, "request_wake", side_effect=request_wake), \
             patch.object(worker, "wakes_on_host", side_effect=wakes_on_host), \
             patch.object(worker, "tell_on_host", side_effect=tell_on_host), \
             patch.object(worker.config, "operator_seats", return_value=list(config_seats or [])), \
             patch.object(worker.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            t = time.monotonic()
            rc = worker._offline_one(a)
            took = time.monotonic() - t
        return rc, out.getvalue(), events, took

    def test_record_before_any_wake_wakes_at_once_and_hints_from_concurrent_reads(self):
        asks = {"r1": ["merge #1", "ruling on #2"], "r2": ["merge #3"], "r3": ["design call"], "r4": ["merge #1 again"]}
        states = {f"example/app#{n}": (0.3, st) for n, st in ((1, "MERGED"), (2, "OPEN"), (3, "CLOSED"))}

        def wake(slug):
            time.sleep(0.4)
            if slug == "r3":
                raise RuntimeError("adapter broke")
            return "wake-file"
        rc, out, events, took = self.run_off(asks, wake, states)
        self.assertEqual(rc, 0, out)
        kinds = [k for k, _ in events]
        self.assertEqual(kinds.count("record"), 1)
        self.assertLess(kinds.index("record"), kinds.index("wake"), "the ledger record comes before any wake")
        self.assertEqual(sorted(s for k, s in events if k == "wake"), ["r1", "r2", "r3", "r4"], "only roles holding asks")
        self.assertEqual(sorted(r for k, r in events if k == "read"), ["example/app#1", "example/app#2", "example/app#3"],
                         "each referenced item read once")
        # four wakes of 0.4 s and three reads of 0.3 s, one after another, would take 2.5 s
        self.assertLess(took, 1.6, f"wakes and reads ran one at a time ({took:.2f}s)")
        self.assertIn("  woke r1: wake-file", out)
        self.assertIn("  woke r3: FAILED (adapter broke)", out)
        self.assertIn("user-offline off [ev1]; woke ['r1', 'r2', 'r3', 'r4']", out)
        self.assertIn("  ASK r1 [1]: merge #1 (LIKELY STALE: app#1 merged)\n", out)
        self.assertIn("  ASK r1 [2]: ruling on #2\n", out)
        self.assertIn("  ASK r2 [1]: merge #3 (LIKELY STALE: app#3 closed)\n", out)
        self.assertIn("5 recorded ask(s), 3 likely stale. Each woken role", out)

    def test_a_slow_github_read_is_left_out_of_the_listing_not_waited_on(self):
        asks = {"r1": ["merge #1"], "r2": ["merge #9"]}
        states = {"example/app#1": (0.05, "MERGED"), "example/app#9": (2.0, "MERGED")}
        rc, out, _events, took = self.run_off(asks, lambda s: "wake-file", states, budget=0.4)
        self.assertEqual(rc, 0, out)
        self.assertLess(took, 1.5, f"the listing waited for a slow read ({took:.2f}s)")
        self.assertIn("  ASK r1 [1]: merge #1 (LIKELY STALE: app#1 merged)\n", out)
        self.assertIn("  ASK r2 [1]: merge #9 (not checked: GitHub was slow)\n", out)
        self.assertIn("2 recorded ask(s), 1 likely stale, 1 not checked against GitHub within 0.4 s.", out)

    def test_the_return_wakes_only_roles_with_asks_or_a_user_wait_and_mails_the_rest(self):
        # measured 2026-11-20..26: 25 return wakes, about 3M cost-eq each and mostly cold; a role with nothing for the
        # maintainer reads the return as mail at its next boundary
        waits = {"r2": {"state": "waiting", "sub": "user-design"}, "r3": {"state": "waiting", "sub": "remote-ci"},
                 "idle": {"state": "idle"}}
        rc, out, events, _ = self.run_off({"r1": ["merge #1"]}, lambda s: "wake-file", {}, role_states=waits,
                                          features={"workwake": True})
        self.assertEqual(rc, 0, out)
        self.assertEqual(sorted(e[1] for e in events if e[0] == "wake"), ["r1", "r2"], "asks, or a user-* wait")
        self.assertEqual([e for e in events if e[0] == "msg"], [("msg", "shoal", "*", None)],
                         "one mail to every role, never a wake")
        kinds = [e[0] for e in events]
        self.assertLess(kinds.index("record"), kinds.index("msg"), "the mode's record first")
        self.assertIn("re-verify what you deferred", worker.RETURN_MAIL)
        # without workwake every msg wakes its role: no mail then
        _, _, events, _ = self.run_off({"r1": ["merge #1"]}, lambda s: "wake-file", {}, role_states=waits)
        self.assertFalse([e for e in events if e[0] == "msg"], events)

    def test_the_return_tells_each_saved_seat_that_wrote_while_the_maintainer_was_away(self):
        # 2026-11-30: offline off at 15:53Z registered on both shoals, and the operator seat that kept the group
        # overnight (writing as ext:<label>) learned of it only from the maintainer: a seat is no shoal role
        ev = [{"ts": "2026-11-19T23:00:00Z", "by": "ext:old-seat"}, {"ts": "2026-11-20T09:12:00Z", "by": "ext:ops"},
              {"ts": "2026-11-20T09:13:00Z", "by": "ext:elsewhere"}, {"ts": "2026-11-20T09:14:00Z", "by": "r1"}]
        seats = [{"label": "ops", "session": "s1"}, {"label": "old-seat", "session": "s2"},
                 {"label": "elsewhere", "session": "s3", "host": "host-b"}, {"label": "quiet", "session": "s4"}]
        rc, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, ledger_events=ev, seats=seats,
                                          seat_wake={"ops": "not woken: the seat is mid-turn"})
        self.assertEqual(rc, 0, out)
        told = [e for e in events if e[0] == "seat"]
        self.assertEqual([e[1] for e in told], ["ops"], "only a seat on this host that wrote during the window")
        self.assertIn("the maintainer is back", told[0][2])
        kinds = [e[0] for e in events]
        self.assertLess(kinds.index("record"), kinds.index("seat"), "the record before the seat is told")
        self.assertIn("  seat ops: not woken: the seat is mid-turn", out)
        _, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, ledger_events=ev, seats=seats, dry_run=True)
        self.assertEqual(events, [])
        self.assertIn("would tell seat(s) ops", out)

    def test_offline_on_records_each_proxy_seat_named_on_the_command_line(self):
        # 2026-12-03: the operator seat that kept the group overnight was told nothing at the return; registered with
        # the mode, every host's `offline off` finds it in the ledger
        rc, out, _events, _ = self.run_off({}, lambda s: "wake-file", {}, state="on",
                                           proxy=["ops", "ext:night@host-b", "ops@host-a"], config_seats=["cfg"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.records[0]["proxy"], [{"label": "ops", "host": "host-a"},
                                                    {"label": "night", "host": "host-b"}],
                         "host defaults to this one, ext: is allowed, a repeat is recorded once, the config not read")
        self.assertIn("; operator seat(s) ops, night@host-b", out)
        rc, out, _events, _ = self.run_off({}, lambda s: "wake-file", {}, state="on", proxy=["Not A Label"])
        self.assertEqual((rc, self.records), (1, []), "a bad --proxy records nothing")
        self.assertIn("ERROR: --proxy 'Not A Label' is not <label>[@<host>]", out)
        rc, out, _events, _ = self.run_off({}, lambda s: "wake-file", {}, proxy=["ops"])
        self.assertEqual((rc, self.records), (1, []), "--proxy belongs to `on`")
        _, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, state="on", proxy=["ops"], dry_run=True)
        self.assertEqual(events, [])
        self.assertIn("would record operator seat(s) ops", out)

    def test_offline_on_names_open_questions_held_by_a_client_and_off_does_not(self):
        # 2026-12-05/06: a view left open at a role's open question held its answers for 9 h after `offline on`; the
        # toggle says so at once (tests/test_question_attached.py covers what it finds)
        seen = []
        note = lambda spec: seen.append(spec.sid) or print("  QUESTION HELD: r1 ...")  # noqa: E731
        with patch.object(worker, "print_question_holds", side_effect=note):
            rc, out, _events, _ = self.run_off({}, lambda s: "wake-file", {}, state="on")
            self.assertEqual((rc, len(seen)), (0, 1), out)
            self.assertIn("  QUESTION HELD: r1 ...", out)
            self.run_off({}, lambda s: "wake-file", {}, state="on", dry_run=True)
            self.assertEqual(len(seen), 2, "the dry run says it too")
            self.run_off({}, lambda s: "wake-file", {})
            self.assertEqual(len(seen), 2, "never at the return")

    def test_offline_on_without_proxy_records_the_hosts_configured_operator_seats(self):
        rc, out, _events, _ = self.run_off({}, lambda s: "wake-file", {}, state="on",
                                           config_seats=["ops", "night@host-b", "Bad Entry"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.records[0]["proxy"], [{"label": "ops", "host": "host-a"},
                                                    {"label": "night", "host": "host-b"}])
        self.assertIn("operator_seats: 'Bad Entry' skipped", out)
        self.run_off({}, lambda s: "wake-file", {}, state="on")
        self.assertNotIn("proxy", {k for k, v in self.records[0].items() if v is not None}, "none configured: no field")

    def test_the_return_tells_the_union_of_registered_configured_and_detected_seats_once_each(self):
        ev = [{"ts": "2026-11-20T09:12:00Z", "by": "ext:ops"}, {"ts": "2026-11-20T09:13:00Z", "by": "ext:scribe"}]
        seats = [{"label": "ops", "session": "s1"}, {"label": "scribe", "session": "s2"}]
        rc, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, ledger_events=ev, seats=seats,
                                          cur_proxy=[{"label": "ops", "host": "host-a"},
                                                     {"label": "night", "host": "host-b"}],
                                          config_seats=["ops", "desk", "night@host-b"])
        self.assertEqual(rc, 0, out)
        here = sorted(e[1] for e in events if e[0] == "seat")
        self.assertEqual(here, ["desk", "ops", "scribe"], "recorded, configured and detected, each told once")
        self.assertEqual([e[1:] for e in events if e[0] == "seat-host"],
                         [("host-b", "night", ("alpha-20261101-000000",))], "a seat elsewhere is asked of its host once")
        text = [e[2] for e in events if e[0] == "seat" and e[1] == "ops"][0]
        self.assertIn("SHOAL alpha-20261101-000000: the maintainer is back (offline off at 2026-11-20T16:09:00Z)", text)
        self.assertIn("--slug ext:ops", text)
        self.assertIn("  seat night@host-b: seat night: woken: deliver", out)
        _, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, ledger_events=ev, seats=seats, dry_run=True,
                                         cur_proxy=[{"label": "night", "host": "host-b"}], config_seats=["desk"])
        self.assertEqual(events, [])
        self.assertIn("would tell seat(s) desk, ops, scribe, night@host-b", out)

    def test_a_proxy_that_signed_as_user_is_still_told(self):
        # the seat acted for the maintainer, so it wrote `--by user` (grants, mail): detection by `ext:` found nothing
        ev = [{"ts": "2026-11-20T09:12:00Z", "by": "user"}]
        rc, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, ledger_events=ev,
                                          seats=[{"label": "ops", "session": "s1"}],
                                          cur_proxy=[{"label": "ops", "host": "host-a"}])
        self.assertEqual(rc, 0, out)
        self.assertEqual([e[1] for e in events if e[0] == "seat"], ["ops"])
        self.assertIn("  seat ops: woken: deliver", out)

    def test_a_seat_that_cannot_be_told_never_fails_the_toggle(self):
        rc, out, events, _ = self.run_off({"r1": ["merge #1"]}, lambda s: "wake-file", {},
                                          cur_proxy=[{"label": "ops", "host": "host-a"},
                                                     {"label": "night", "host": "host-b"}],
                                          seat_wake={"ops": RuntimeError("registry unreadable")},
                                          seat_hosts={"host-b": "FAILED rc=255 (ssh: connect refused); the seat is not told"})
        self.assertEqual(rc, 0, out)
        self.assertIn("  seat ops: not woken: registry unreadable", out)
        self.assertIn("  seat night@host-b: FAILED rc=255", out)
        self.assertIn("ASK r1 [1]: merge #1", out, "the listing still follows")
        # an unpushed record: the other host is not asked for its seat either
        rc, out, events, _ = self.run_off({}, lambda s: "wake-file", {}, sync=False,
                                          cur_proxy=[{"label": "night", "host": "host-b"}])
        self.assertEqual(rc, 0, out)
        self.assertFalse([e for e in events if e[0] == "seat-host"], events)
        self.assertIn("  seat night@host-b: not told: --no-sync", out)

    def test_offline_off_all_tells_each_seat_once_naming_every_shoal(self):
        import ui_status
        import handoff_flow
        ns = types.SimpleNamespace
        told, asked = [], []

        def load(a, pull=True, pulled=None, strict=False):
            spec = ns(sid=a.sid, ledger_dir="", effective_repos=["example/app"], roles=[ns(slug="r1")], features={},
                      path=a.spec)
            led = ns(append=lambda by, typ, **k: {"id": f"ev-{a.sid}", "ts": f"2026-12-03T16:0{len(told)}:00Z"},
                     sync=True, root="/clone")
            return spec, led, FakeView({}, proxy=[{"label": "ops", "host": "host-a"},
                                                  {"label": "night", "host": "host-b"}])
        a = ns(sid="", all_shoals=True, spec="", state="off", until="", note="", force=False, dry_run=False,
               no_sync=False, ledger_dir="", proxy=[], wait=True)
        out = io.StringIO()
        with patch.object(ui_status, "discover_all", return_value=["/l/shoals/alpha/shoal.json",
                                                                   "/l/shoals/beta/shoal.json"]), \
             patch.object(worker, "_load", side_effect=load), \
             patch.object(worker, "View", return_value=FakeView({}, offline=False)), \
             patch.object(handoff_flow, "wake_seat", side_effect=lambda label, text, dry_run=False:
                          told.append((label, text)) or "woken: deliver"), \
             patch.object(worker, "tell_on_host", side_effect=lambda host, label, sids, at:
                          asked.append((host, label, tuple(sids))) or "woken: deliver"), \
             patch.object(worker.config, "operator_seats", return_value=[]), \
             patch.object(worker, "known_repos", return_value={}), \
             patch.object(worker, "offline_defaults", lambda a: None), \
             patch.object(worker.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            self.assertEqual(worker.cmd_offline(a), 0)
        self.assertEqual(len(told), 1, told)
        self.assertTrue(told[0][1].startswith("SHOAL alpha, beta: the maintainer is back"), told[0][1])
        self.assertEqual(asked, [("host-b", "night", ("alpha", "beta"))])
        self.assertIn("-- operator seats", out.getvalue())

    def test_wakes_here_tells_a_seat_saved_on_this_host_with_no_role_to_wake(self):
        import handoff_flow
        told = []
        a = types.SimpleNamespace(sid="alpha", spec="", state="off", dry_run=False, no_sync=False, ledger_dir="",
                                  wakes_here=True, tell_seat=["night"], seat_shoals="alpha,beta",
                                  at="2026-12-03T16:09:00Z")
        out = io.StringIO()
        with patch.object(worker, "_load", side_effect=AssertionError("a seat's tell reads no shoal")), \
             patch.object(worker, "_wake_here", side_effect=AssertionError("and wakes no role")), \
             patch.object(handoff_flow, "wake_seat", side_effect=lambda label, text, dry_run=False:
                          told.append((label, text)) or "woken: resume"), contextlib.redirect_stdout(out):
            self.assertEqual(worker._offline_one(a), 0)
        self.assertEqual([x[0] for x in told], ["night"])
        self.assertIn("SHOAL alpha, beta: the maintainer is back (offline off at 2026-12-03T16:09:00Z)", told[0][1])
        self.assertIn("seat night: woken: resume", out.getvalue())

    def test_another_hosts_seat_is_told_by_its_own_offline_over_its_route(self):
        import routes
        seen = {}

        def run(argv, **kw):
            seen["argv"] = argv
            return types.SimpleNamespace(returncode=0, stdout="seat night: woken: resume\n", stderr="")
        with patch.object(routes, "route", return_value={"ssh": "user@host-b"}), \
             patch.object(routes, "resolve_host", return_value=""), patch("subprocess.run", side_effect=run):
            got = worker.tell_on_host("host-b", "night", ["alpha", "beta"], "2026-12-03T16:09:00Z")
        self.assertEqual(got, "seat night: woken: resume")
        self.assertIn("offline off --shoal alpha --wakes-here --tell-seat night --seat-shoals alpha,beta --at "
                      "2026-12-03T16:09:00Z", seen["argv"][-1])
        with patch.object(routes, "route", return_value=None):
            self.assertIn("no route to host-b", worker.tell_on_host("host-b", "night", ["alpha"], "now"))

    def roles_across_hosts(self):
        ns = types.SimpleNamespace
        return [ns(slug="r1"), ns(slug="r2", server="host-b"), ns(slug="r3", server="host-b"),
                ns(slug="r4", parked={"at": "2026-11-27T02:54:00Z"}), ns(slug="idle", server="host-c")]

    def test_the_return_asks_each_other_host_to_wake_its_roles_and_names_a_parked_one(self):
        # measured 2026-11-27: two roles on another host were left to its quorum (a 3 min grace, then its next tick) and
        # raised their asks 7 min after the return; a parked role holding an ask got a wake that did nothing
        asks = {"r1": ["merge #1"], "r2": ["merge #2"], "r3": ["design call"], "r4": ["merge #4"]}
        rc, out, events, _ = self.run_off(asks, lambda s: "wake-file", {}, roles=self.roles_across_hosts(),
                                          remote={"host-b": "waking r2, r3 | woke ['r2', 'r3']"})
        self.assertEqual(rc, 0, out)
        self.assertEqual([s for k, s in events if k == "wake"], ["r1"], "only this host's role is woken from here")
        self.assertEqual([h for k, h in events if k == "host"], ["host-b"], "one call per other host holding targets")
        kinds = [e[0] for e in events]
        self.assertLess(kinds.index("record"), kinds.index("host"), "the record before another host is asked")
        self.assertIn("  on host-b (r2, r3): waking r2, r3 | woke ['r2', 'r3']", out)
        self.assertIn("  r4: parked, so not woken; it holds 1 ask(s) and raises them once back "
                      "(`shoal unpark --spec /specs/alpha/shoal.json --only r4`)", out)
        self.assertIn("woke ['r1', 'r2', 'r3']; parked, not woken: ['r4']", out)
        _, out, events, _ = self.run_off(asks, lambda s: "wake-file", {}, roles=self.roles_across_hosts(), dry_run=True)
        self.assertEqual(events, [])
        self.assertIn("would wake ['r1']; would ask host-b to wake r2, r3; would list 4 recorded ask(s)", out)
        self.assertIn("  r4: parked, so not woken", out)

    def test_an_unpushed_record_asks_no_other_host(self):
        rc, out, events, _ = self.run_off({"r2": ["merge #2"]}, lambda s: "wake-file", {},
                                          roles=self.roles_across_hosts(), sync=False)
        self.assertEqual(rc, 0, out)
        self.assertFalse([e for e in events if e[0] in ("host", "wake")], events)
        self.assertIn("--no-sync: the record is not pushed, so host-b cannot read it yet", out)

    def test_wakes_here_wakes_only_this_hosts_roles_that_have_not_written_since(self):
        ns = types.SimpleNamespace
        roles = [ns(slug="r1"), ns(slug="r2"), ns(slug="r3", server="host-b"), ns(slug="r4", parked={"at": "x"})]
        spec = ns(sid="alpha-20261101-000000", roles=roles, path="")
        view = FakeView({"r1": ["merge #1"], "r2": ["merge #2"], "r3": ["merge #3"], "r4": ["merge #4"]}, offline=False)
        view.modes = {"user-offline": {"ts": "2026-11-27T18:09:12Z", "by": "user", "state": "off"}}
        view.last_by = {"r2": "2026-11-27T18:09:40Z", "r1": "2026-11-27T17:00:00Z"}
        woken = []

        def wake_here(spec_, led, slugs, on):
            woken.extend(slugs)
        a = ns(sid=spec.sid, spec="", state="off", dry_run=False, no_sync=True, ledger_dir="", wakes_here=True)
        out = io.StringIO()
        with patch.object(worker, "_load", return_value=(spec, ns(sync=False), view)), \
             patch.object(worker, "_wake_here", side_effect=wake_here), \
             patch.object(worker.config, "server", return_value="host-a"), contextlib.redirect_stdout(out):
            self.assertEqual(worker._offline_one(a), 0)
        self.assertEqual(woken, ["r1"], "r2 wrote since the return, r3 is another host's, r4 is parked")
        self.assertIn("woke ['r1']; written since, not woken: ['r2']; parked: ['r4']", out.getvalue())
        # the ledger here has not caught up: nothing is woken, and the quorum covers it later
        view.modes = {"user-offline": {"ts": "2026-11-27T02:56:00Z", "by": "user", "state": "on"}}
        woken.clear()
        out = io.StringIO()
        with patch.object(worker, "_load", return_value=(spec, ns(sync=False), view)), \
             patch.object(worker, "_wake_here", side_effect=wake_here), contextlib.redirect_stdout(out):
            self.assertEqual(worker._offline_one(a), 0)
        self.assertEqual(woken, [])
        self.assertIn("does not show user-offline off yet", out.getvalue())

    def test_another_hosts_wakes_run_its_own_offline_over_its_route(self):
        import routes
        seen = {}

        def run(argv, **kw):
            seen["argv"], seen["timeout"] = argv, kw.get("timeout")
            return types.SimpleNamespace(returncode=0, stdout="waking r2\n  woke r2: stop+resume\nwoke ['r2']\n", stderr="")
        with patch.object(routes, "route", return_value={"ssh": "user@host-b"}), \
             patch.object(routes, "resolve_host", return_value=""), patch("subprocess.run", side_effect=run):
            got = worker.wakes_on_host("host-b", "alpha-20261101-000000", "off")
        self.assertEqual(got, "waking r2 | woke r2: stop+resume | woke ['r2']")
        self.assertIn("user@host-b", seen["argv"])
        self.assertIn("offline off --shoal alpha-20261101-000000 --wakes-here", seen["argv"][-1])
        self.assertEqual(seen["timeout"], worker.REMOTE_WAKE_TIMEOUT_S)
        with patch.object(routes, "route", return_value=None):
            self.assertIn("no route to host-b", worker.wakes_on_host("host-b", "alpha-20261101-000000", "off"))

    def test_dry_run_records_nothing_and_wakes_nobody(self):
        rc, out, events, _ = self.run_off({"r1": ["merge #1"]}, lambda s: "wake-file", {"example/app#1": (0, "MERGED")},
                                          dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(events, [])
        self.assertIn("[dry-run] user-offline off; would wake ['r1']; would list 1 recorded ask(s)", out)


class AckWakesTests(unittest.TestCase):
    """A `queue` write answers only the wake requests the role could have read (written before its last `next`)."""

    def setUp(self):
        import json as _json
        from roles import state_dir
        self.json = _json
        self.sid = f"ackwakes-{os.getpid()}-{time.time_ns()}"
        self.dir = state_dir(self.sid)
        os.makedirs(self.dir, exist_ok=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.wake = os.path.join(self.dir, "wake-r1")
        self.cursor = os.path.join(self.dir, "mail-read-r1")

    def write(self, *stamps):
        with open(self.wake, "w") as fh:
            for ts in stamps:
                fh.write(self.json.dumps({"ts": ts, "condition": "user-offline-off", "text": "back"}) + "\n")

    def read_at(self, ts):
        import calendar
        with open(self.cursor, "w") as fh:
            fh.write("2026-11-29T04:33:32Z\n")  # the cursor's content is a msg ts; its mtime is when `next` ran
        t = calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
        os.utime(self.cursor, (t, t))

    def test_a_wake_queued_after_the_roles_last_next_survives_its_queue_write(self):
        # measured 2026-11-29: `next` at 17:36:01Z, the return wake at 17:36:14Z, the boot turn's write at 17:37:29Z
        self.read_at("2026-11-29T17:36:01Z")
        self.write("2026-11-29T17:30:00Z", "2026-11-29T17:36:14Z")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            worker.ack_wakes(self.sid, "r1")
        kept = [self.json.loads(x)["ts"] for x in open(self.wake)]
        self.assertEqual(kept, ["2026-11-29T17:36:14Z"], "the one it read is answered; the later one stays")
        self.assertIn("1 wake request(s) arrived after your last `next`", out.getvalue())

    def test_a_wake_its_watcher_delivered_is_answered_even_without_a_next(self):
        self.read_at("2026-11-29T17:36:01Z")
        self.write("2026-11-29T17:36:14Z")
        with open(os.path.join(self.dir, "ledger-watch-r1.state"), "w") as fh:
            fh.write("pid=1\ndelivered=msg:abc,wake:2026-11-29T17:36:14Z\n")
        with contextlib.redirect_stdout(io.StringIO()):
            worker.ack_wakes(self.sid, "r1")
        self.assertFalse(os.path.exists(self.wake), "the role saw it in its prompt")

    def test_wakes_the_role_could_read_are_all_answered(self):
        self.read_at("2026-11-29T17:40:00Z")
        self.write("2026-11-29T17:36:14Z")
        with contextlib.redirect_stdout(io.StringIO()):
            worker.ack_wakes(self.sid, "r1")
        self.assertFalse(os.path.exists(self.wake))

    def test_no_read_cursor_answers_everything_as_before(self):
        self.write("2026-11-29T17:36:14Z")
        with contextlib.redirect_stdout(io.StringIO()):
            worker.ack_wakes(self.sid, "r1")
        self.assertFalse(os.path.exists(self.wake))
        worker.ack_wakes(self.sid, "r1")  # no file: nothing to do


if __name__ == "__main__":
    unittest.main()
