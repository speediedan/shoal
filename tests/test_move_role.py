#!/usr/bin/env python3
"""`shoal move-role` (move_role.py): a role goes to another shoal with its open work, and its history stays.

Two scratch shoals in one ledger repository, every harness replaced. Covers what moves and how references are rewritten,
the dry run writing nothing, the refusals, an interruption before every step and inside every write with the re-run that
finishes it (never two live copies, nothing written twice), a job that ends after its role moved, and the blocker entries a
role has answered by finishing or passing the item (View.blocked_by)."""

import selftest_env  # noqa: F401
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
SCRATCH = tempfile.mkdtemp(prefix="shoal-move-")
os.environ["SHOAL_DATA_ROOT"] = os.path.join(SCRATCH, "data")
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [], "opencode": {}})
for k in ("SHOAL_SLUG", "SHOAL_SPEC"):
    os.environ.pop(k, None)
import ask_answers  # noqa: E402
import cli  # noqa: E402
import grants  # noqa: E402
import health  # noqa: E402
import jobs  # noqa: E402
import ledger  # noqa: E402
import move_role  # noqa: E402
import park  # noqa: E402
import providers  # noqa: E402
import retire_hooks  # noqa: E402
import state  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec, state_dir  # noqa: E402

REAL_LAUNCH = move_role.launch
STEPS = ("stop", "mark", "arrive", "carry", "leave", "link", "drop", "settle", "launch")
ASK, HELD = "Merge the draft now?\nA: yes\nB: no", "Which name do you want?"
DOC = """# Start doc
Last updated: {now}

## Mission
Work for {sid}.

## Current state
Quiet.

## Next steps
Go on.

## Grants needed
- none
"""


def tearDownModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)


class Cut(BaseException):
    """The process died here (no `except Exception` on the way may swallow it)."""


class Fixture(unittest.TestCase):
    n = 0

    def setUp(self):
        for p in (patch.object(park, "watchers_of", lambda sid, slug: []),
                  patch.object(park, "claude_live", lambda r: r.session in self.live),
                  patch.object(park, "_claude_client", lambda r: self.client),
                  patch.object(park, "stop_session", self.stop), patch.object(park, "_ecosystem_refusal", lambda e: ""),
                  patch.object(park, "relaunch_accounts", lambda *a, **k: []),
                  patch.object(move_role, "_cannot_launch", lambda tgt, role: list(self.no_launch)),
                  patch.object(health, "session_between_turns", lambda r, b, d: self.between),
                  patch.object(health, "claude_busy", lambda: {}), patch.object(move_role, "launch", self.launch),
                  patch.object(retire_hooks, "Operation", side_effect=AssertionError("the archive hook ran for a moved role"))):
            p.start()
            self.addCleanup(p.stop)
        self.fresh()

    def fresh(self):
        """Two new shoals: `old` (tune, data, core, docs) and `new` (lead), one ledger repository."""
        Fixture.n += 1
        self.live, self.client, self.between, self.no_launch = {"aaaa0001"}, "", True, []
        self.stops, self.launches = [], []
        self.root = os.path.join(SCRATCH, f"ledger-{Fixture.n}")
        self.old, self.new = f"mvold-{os.getpid()}-{Fixture.n}", f"mvnew-{os.getpid()}-{Fixture.n}"
        for s in (self.old, self.new):
            self.addCleanup(shutil.rmtree, state_dir(s), True)
        env = patch.dict(os.environ, {"SHOAL_LEDGER_DIR": self.root})
        env.start()
        self.addCleanup(env.stop)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.doc = os.path.join(SCRATCH, f"doc-{Fixture.n}.md")
        with open(self.doc, "w") as fh:
            fh.write(DOC.format(now=ledger.iso(), sid=self.old))

        def role(slug, **kw):
            return Role(**{**dict(slug=slug, ecosystem="claude", title=slug, doc=self.doc, fill="assigned", seq=4), **kw})
        board = [{"kind": "github-project", "owner": "example-owner", "number": 1}]
        ctx = {"brief": "tuning", "affinity": {"repos": {"app": 2.0}}, "never": {}}
        self.make(self.old, [role("tune", session="aaaa0001", account="", context=ctx),
                             role("data", parked={"at": "2026-12-01T09:00:00Z", "by": "user", "note": "rest", "until": "offer:data", "session": "bbbb0001"}),
                             role("core", fill="self", session="cccc0001"), role("docs", session="dddd0001")],
                  board, {"health": {"context_restart_k": {"*": 300, "tune": 800}}, "waitdiscipline": True, "blockers": True})
        self.make(self.new, [role("lead", fill="self", session="eeee0001"), role("core", session="ffff0001")], board,
                  {"health": {"context_restart_k": 250}, "waitdiscipline": True, "blockers": True})
        o, w = self.led(self.old).append, self.led(self.new).append
        o("user", "offer", to="tune", item="app#1:fix", prio=5, note="first")
        o("user", "offer", to="tune", item="app#2:review", prio=7)
        o("user", "offer", to="data", item="app#8:fix")
        self.tick()
        for i in ("app#1:fix", "app#3:fix", "far#9:fix"):
            if i != "app#1:fix":
                o("user", "offer", to="tune", item=i)
                self.tick()
            o("tune", "claim", item=i)
        o("data", "queue", version=2, next=["app#8:fix"], next_blocked={"app#8": "tune:app#1"})
        o("core", "queue", version=3, next=["app#6"], next_blocked={"app#6": "tune:app#3"},
          next_blocked_meta={"app#6": {"since": ledger.iso(), "first": ledger.iso(), "n": 0}})
        o("tune", "state", state="waiting", sub="local-ci", holder="the suite", target="job:suite", rescan_utc="2027-01-01T00:00:00Z")
        state.write_wait(self.old, "tune", "local-ci", "the suite", 60, "", "", "job:suite")
        o("tune", "queue", version=11, active="app#1:fix", next=["app#3:fix", "far#9:fix", "app#5:fix"], asks=[ASK],
          asks_held=[{"ask": HELD, "until": "maintainer"}], status="waiting",
          next_blocked={"app#3": "core:app#6", "far#9": "job:suite", "app#5": "data:app#8"},
          next_blocked_meta={k: {"since": "2026-12-07T00:00:00Z", "first": "2026-12-07T00:00:00Z", "n": 1} for k in ("app#3", "far#9", "app#5")})
        with open(os.path.join(state_dir(self.old), "mail-read-tune"), "w") as fh:
            fh.write(ledger.iso(ledger.utcnow() - move_role.datetime.timedelta(seconds=2)))
        self.tick()
        o("user", "msg", to="tune", kind="instruct", wake=True, text="keep the seed")
        o("core", "msg", to="tune", kind="request", ack=True, text="review my note")
        w("user", "offer", to="lead", item="app#5:fix")
        # its running job
        self.unit = jobs.unit_name(self.old, "tune", "suite")
        p = jobs.paths(self.old, self.unit)
        os.makedirs(p["sdir"], exist_ok=True)
        with open(p["meta"], "w") as fh:
            json.dump({"name": "suite", "slug": "tune", "unit": self.unit, "cmd": ["pytest"], "rc_file": p["rc"], "log": p["log"], "started_utc": "x"}, fh)
        self.unit_active = True

    def tick(self):
        """The ledger's clock is in seconds and folds one second by writer: move everything so far a second back."""
        for s in (self.old, self.new):
            d = os.path.join(self.root, "shoals", s, "ledger")
            for f in os.listdir(d):
                if f.endswith(".jsonl"):
                    path = os.path.join(d, f)
                    rows = [json.loads(x) for x in open(path)]
                    for e in rows:
                        e["ts"] = ledger.iso(ledger.parse_ts(e["ts"]) - move_role.datetime.timedelta(seconds=3))
                    with open(path, "w") as fh:
                        fh.writelines(json.dumps(e) + "\n" for e in rows)

    def make(self, sid, roles, sources, features):
        path = self.path(sid)
        os.makedirs(os.path.dirname(path))
        ShoalSpec(sid=sid, dir=self.root, incarnation=1, roles=roles, features=features, sources=sources,
                  repos=["example-owner/app"], ledger={"repo": "", "dir": self.root}).save(path)
        Ledger(sid, root=self.root).init()

    def path(self, sid):
        return os.path.join(self.root, "shoals", sid, "shoal.json")

    def led(self, sid):
        return Ledger(sid, root=self.root, sync=False)

    def spec(self, sid):
        return ShoalSpec.load(self.path(sid))

    def view(self, sid):
        return View(self.led(sid), self.spec(sid))

    def stop(self, role, dry_run=False):
        self.stops.append(role.session)
        self.live.discard(role.session)
        return f"stopped {role.session}"

    def launch(self, tgt, slugs, why):
        spec = self.spec(tgt.sid)
        for s in slugs:
            self.assertEqual(park.under_move(spec.role(s)), "", "the launch itself was refused")
            spec.role(s).session, spec.role(s).parked = f"new-{s}", {}
            self.live.add(f"new-{s}")
        self.launches.append(list(slugs))
        cli.persist_spec(spec, self.path(tgt.sid))
        return 0

    def move(self, *argv, only="tune", yes=True):
        out = io.StringIO()
        unit = {"ActiveState": "active" if self.unit_active else "inactive", "LoadState": "loaded" if self.unit_active else "not-found"}
        with contextlib.redirect_stdout(out), patch.object(jobs, "unit_state", lambda u: dict(unit)):
            rc = cli.main(["move-role", "--from", self.old, "--to", self.new, "--only", only] + (["--yes"] if yes else []) + list(argv))
        return rc, out.getvalue()

    def files(self):
        """A digest of everything under the repository and both shoals' state and data directories."""
        out = {}
        for top in (self.root, state_dir(self.old), state_dir(self.new), os.environ["SHOAL_DATA_ROOT"]):
            for d, _, fs in os.walk(top):
                for f in fs:
                    p = os.path.join(d, f)
                    out[p] = (hashlib.sha1(open(p, "rb").read()).hexdigest(), os.stat(p).st_mtime_ns)
        return out

    def outcome(self):
        """Both shoals after a move, without what differs between two runs (ids, times, shoal names)."""
        def clean(x):
            s = json.dumps(x, sort_keys=True).replace(self.old, "OLD").replace(self.new, "NEW").replace(self.doc, "DOC").replace(self.root, "ROOT")
            return s
        res = {}
        for sid in (self.old, self.new):
            rows = []
            for e in self.led(sid).events():
                e = {k: v for k, v in e.items() if k not in ("ts", "id", "_n", "other_event", "move", "rescan_utc", "re", "next_blocked_meta")}
                if isinstance(e.get("moved"), dict):
                    e["moved"] = {"shoal": e["moved"]["shoal"]}
                if e.get("type") == "msg":
                    e["text"] = __import__("re").sub(r"\d{4}-\d\d-\d\dT[\d:]+Z|--re [0-9a-f]{10}", "T", e["text"])
                rows.append(clean(e))
            res["old" if sid == self.old else "new"] = (
                sorted(rows), [clean({k: v for k, v in r.__dict__.items()}) for r in self.spec(sid).roles])
        return res

    def check_moved(self, new="tune"):
        o, t = self.spec(self.old), self.spec(self.new)
        self.assertIsNone(o.role("tune"))
        r = t.role(new)
        self.assertEqual((r.session, r.parked, r.seq, r.fill, r.context["brief"]), (f"new-{new}", {}, 5, "assigned", "tuning"))
        v = self.view(self.new)
        self.assertEqual(v.violations, [])
        self.assertEqual(sorted(c["item"] for c in v.active(new)), ["app#1", "app#3", "far#9"])
        self.assertEqual([x["item"] for x in v.queue(new)], ["app#2"])


class Moves(Fixture):
    def test_everything_it_holds_arrives_rewritten_and_the_history_stays(self):
        before = [e["id"] for e in self.led(self.old).events()]
        rc, out = self.move()
        self.assertEqual(rc, 0, out)
        self.check_moved()
        self.assertEqual((self.stops, self.launches), (["aaaa0001"], [["tune"]]))
        v = self.view(self.new)
        q = v.current_queue("tune")
        # app#5 is another role's offer there: left out and said; far#9 is outside the new shoal's repositories: it moves
        self.assertEqual((q["version"], q["active"], q["next"]), (12, "app#1:fix", ["app#3:fix", "far#9:fix"]))
        self.assertIn("LEFT      app#5 (next item): offered there to lead", out)
        self.assertIn("outside   far#9 moves, but far is not one of", out)
        # `core` stays, and the new shoal has a `core` of its own: the old shoal is named
        self.assertEqual(q["next_blocked"], {"app#3": f"hold:{self.old}/core:app#6", "far#9": f"job:{self.unit}"})
        self.assertEqual(v.blocked_by("core"), [], "a role of the new shoal reads as blocking on another shoal's work")
        self.assertEqual((q["asks"], q["asks_held"]), ([ASK], [{"ask": HELD, "until": "maintainer"}]))
        self.assertIn(f"[{ask_answers.ask_id(ASK)}]", out)
        st = v.role_state("tune")
        self.assertEqual((st["state"], st["sub"], st["target"]), ("waiting", "local-ci", f"job:{self.unit}"))
        self.assertEqual(state.read_wait(self.new, "tune")["target"], f"job:{self.unit}")
        self.assertEqual([(o["by"], o["prio"], o["verb"]) for o in v.queue("tune")], [("user", 7, "review")])
        mail = v.msgs_to("tune", move_role.mail_read_since(self.new, "tune"))
        self.assertEqual([(m["by"], m.get("wake")) for m in mail if m["text"] == "keep the seed"], [("user", True)])
        self.assertTrue(any(m["by"] == "shoal" and "review my note" in m["text"] and f"--shoal {self.old} --by ext:tune --to core" in m["text"]
                            for m in mail), mail)
        self.assertTrue(any("You moved here" in m["text"] and "app#5" in m["text"] for m in mail))
        self.assertEqual(self.spec(self.new).features["health"]["context_restart_k"], {"*": 250, "tune": 800})
        # the old ledger keeps every line it had, and both name the other's event
        evs = self.led(self.old).events()
        self.assertLessEqual(set(before), {e["id"] for e in evs})
        gone, = [e for e in evs if e.get("event") == "role-moved"]
        came, = [e for e in self.led(self.new).events() if e.get("event") == "role-moved"]
        self.assertEqual((gone["to_shoal"], gone["other_event"], gone["tag"], gone["session"]), (self.new, came["id"], "tune-r4", "aaaa0001"))
        self.assertEqual((came["from_shoal"], came["other_event"], came["tag"]), (self.old, gone["id"], "tune-r4"))
        self.assertFalse([e for e in evs if e.get("event") == "role-removed"])
        ov = self.view(self.old)
        # the role wrote here as a role until it left: its claims are no violations, and its queue names no peer now
        self.assertEqual(ov.violations, [])
        self.assertNotIn("tune", ov.queues)
        self.assertIn(f"tune moved to shoal {self.new}", ledger.render_all(ov, self.spec(self.old)))
        self.assertIn(f"tune moved here from shoal {self.old}", ledger.render_role(v, "tune"))
        import digest
        self.assertIn(f"tune moved to shoal {self.new}", digest.build(self.spec(self.old), ov, items=[])["moved"][0])
        self.assertEqual([o for o in ov.offers.values() if o["to"] == "tune" and o["status"] in ("open", "claimed")], [])
        bye = [m["text"] for m in ov.msgs if m["by"] == "tune" and m["to"] == "*"]
        self.assertIn("core (on app#3)", bye[0])
        # again: nothing to do, and nothing written
        snap = self.files()
        rc, out = self.move()
        self.assertEqual((rc, "already moved" in out), (0, True), out)
        self.assertEqual({k: v[0] for k, v in self.files().items()}, {k: v[0] for k, v in snap.items()})

    def test_its_last_state_is_no_longer_the_old_shoals(self):
        """The old shoal's "roles waiting on you" page still listed a role after it moved (2026-12-07)."""
        import watchers
        self.led(self.old).append("tune", "state", state="waiting", sub="user-auth", holder="the merge", blocked_on="core:app#6")
        self.led(self.old).append("docs", "state", state="waiting", sub="user-auth", holder="a name")
        waits = lambda sid: [w.split(" ")[0] for w in health.user_waits(self.spec(sid), self.view(sid))]
        self.assertEqual(len(waits(self.old)), 2)
        self.assertIn("tune", [b["role"] for b in self.view(self.old).blocked_by("core")])
        rc, out = self.move()
        self.assertEqual(rc, 0, out)
        self.assertEqual([w for w in waits(self.old) if "tune" in w], [])
        self.assertEqual(len(waits(self.old)), 1, "the roles that stay are listed")
        self.assertEqual(len([w for w in waits(self.new) if "tune" in w]), 1, "and it is, where it is now")
        v = self.view(self.old)
        self.assertNotIn("tune", v.states)
        self.assertNotIn("tune", [b["role"] for b in v.blocked_by("core")], "no peer is woken for it")
        self.assertIsNotNone(next((e for e in v.ledger.events() if e["by"] == "tune" and e["type"] == "state"), None), "history stays")
        # a role waiting on remote CI when it left is no target of the old shoal's CI sweep; one removed for good neither
        for slug in ("tune", "docs"):
            self.led(self.old).append(slug, "state", state="waiting", sub="remote-ci", holder="ci")
        with patch("roles.find_spec", lambda sid: os.path.join(self.root, "shoals", sid, "shoal.json")):
            self.assertEqual(watchers.starved_targets(self.old), ["docs"])
            spec = self.spec(self.old)
            spec.roles = [r for r in spec.roles if r.slug != "docs"]
            spec.save(spec.path)
            self.led(self.old).append("shoal", "system", event="role-removed", role="docs")
            self.assertEqual(watchers.starved_targets(self.old), ["user"])

    def test_an_item_done_there_is_left_and_said(self):
        self.led(self.new).append("lead", "done", item="app#3:fix")
        rc, out = self.move()
        self.assertEqual(rc, 0, out)
        self.assertIn("LEFT      app#3 (claim): done there by lead", out)
        self.assertIn(f"shoal offer --shoal {self.new} --to tune --item app#3", out)
        v, o = self.view(self.new), self.view(self.old)
        self.assertEqual((sorted(c["item"] for c in v.active("tune")), v.current_queue("tune")["next"], v.violations),
                         (["app#1", "far#9"], ["far#9:fix"], []))
        self.assertTrue(any("You moved here" in m["text"] and "app#3 (done there by lead" in m["text"] for m in v.msgs_to("tune")))
        self.assertIn("It took app#1, far#9 along", next(m["text"] for m in o.msgs if m["by"] == "tune"))
        self.assertEqual(sorted(r["item"] for r in o.releases), ["app#1", "app#3", "far#9"], "a claim left in the old shoal")

    def test_roles_that_move_together_keep_their_waits_on_each_other(self):
        # app#5 was offered to another role there; without that it comes, blocked on data's app#8
        self.led(self.new).append("user", "withdraw", item="app#5", to="lead")
        rc, out = self.move("--as", "tune=tuner", only="tune,data")
        self.assertEqual(rc, 0, out)
        self.check_moved("tuner")
        v = self.view(self.new)
        self.assertEqual(v.current_queue("tuner")["next_blocked"]["app#5"], "data:app#8")
        self.assertEqual(v.current_queue("data")["next_blocked"]["app#8"], "tuner:app#1")
        d = self.spec(self.new).role("data")  # parked as it was, not launched
        self.assertEqual((d.session, d.parked["note"], d.parked["until"], d.parked["at"], d.seq), ("", "rest", "offer:data", "2026-12-01T09:00:00Z", 4))
        self.assertNotIn("moving", d.parked)
        self.assertEqual(self.launches, [["tuner"]])
        # its job is listed there under its new name
        self.assertEqual(jobs.find_unit(self.new, "tuner", "suite"), self.unit)

    def test_a_role_that_moved_earlier_is_named_by_its_new_name(self):
        self.assertEqual(self.move()[0], 0)
        rc, out = self.move("--as", "data2", only="data")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.view(self.new).current_queue("data2")["next_blocked"], {"app#8": "tune:app#1"})
        self.assertEqual(self.spec(self.new).role("data2").parked["until"], "offer:data2")

    def test_launch_starts_a_parked_role(self):
        rc, out = self.move("--launch", only="data")
        self.assertEqual((rc, self.launches, self.spec(self.new).role("data").session), (0, [["data"]], "new-data"), out)

    def test_the_real_restart_takes_a_role_that_arrives_live(self):
        class Harness:
            ecosystem = "claude"

            def create(self, title, cwd, **kw):
                return f"made-{title}"

        def restart(argv, **kw):
            return subprocess.CompletedProcess(argv, cli.main(argv[argv.index("restart"):]))
        real = {"run": subprocess.run}
        with patch.object(move_role, "launch", REAL_LAUNCH), patch.object(cli, "get_backend", lambda *a: Harness()), \
                patch.object(cli, "verify_consumer", lambda *a, **k: True), patch.object(cli, "reap_stale_watchers", lambda *a: None), \
                patch.object(cli, "shoal_emit", lambda *a, **k: None), patch.object(cli, "run_pin", lambda: {}), \
                patch.object(cli.ClaudeBackend, "probe_sockets", staticmethod(lambda: "none")), \
                patch.object(move_role.subprocess, "run", lambda argv, **k: restart(argv) if "restart" in argv else real["run"](argv, **k)):
            rc, out = self.move()
        self.assertEqual(rc, 0, out)
        r = self.spec(self.new).role("tune")
        self.assertEqual((r.session, r.parked, r.seq), ("made-tune-r5", {}, 5))
        e, = [e for e in self.led(self.new).events() if e.get("event") == "role-unparked"]
        self.assertEqual((e["cause"], e["note"]), ("move", f"moved from {self.old}"))

    def test_a_dry_run_writes_nothing_and_takes_no_lock(self):
        snap = self.files()
        with patch.object(ledger, "Lock", side_effect=AssertionError("a dry run took the ledger lock")), \
                patch.object(retire_hooks, "lock", side_effect=AssertionError("a dry run took the role lock")), \
                patch.object(Ledger, "pull", side_effect=AssertionError("a dry run pulled")):
            rc, out = self.move("--dry-run", yes=False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.files(), snap)
        self.assertEqual((self.stops, self.launches), ([], []))
        for want in ("[dry-run] tune:", "queue     v11", "claims    app#1, app#3, far#9", "offers    app#2", "rewrites  core:app#6 -> hold:",
                     "LEFT", "outside", f"job       {self.unit}", "stays     core (on app#3)"):
            self.assertIn(want, out)

    def test_grants_are_listed_and_never_signed(self):
        g = [{"id": "g1", "role": "tune", "scope": "submit it's job", "kind": "gpu", "until": "2027-01-01T00:00:00Z", "ts": "x"},
             {"id": "g2", "role": "*", "scope": "comment on reviews", "ts": "x"}]
        there = [{"id": "g9", "role": "*", "scope": "comment on reviews", "ts": "x"}]
        with patch.object(grants, "grants_for", lambda view, spec, slug: g if spec.sid == self.old else there), \
                patch.object(grants, "sign", side_effect=AssertionError("signed")):
            rc, out = self.move()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"shoal grant --shoal {self.new} --role tune --scope 'submit it'\"'\"'s job' --kind gpu --until 2027-01-01T00:00:00Z", out)
        self.assertIn("g2 (shoal-wide) comment on reviews: " + self.new + " has the same one", out)
        self.assertFalse([e for e in self.led(self.new).events() if e["type"] == "grant"])
        self.assertIn("Act on none of them", next(m["text"] for m in self.view(self.new).msgs if "You moved here" in m["text"]))


class Jobs(Fixture):
    def test_the_role_sees_its_job_end_from_the_new_shoal(self):
        self.assertEqual(self.move()[0], 0)
        target = self.view(self.new).role_state("tune")["target"]
        up, down = {"ActiveState": "active", "LoadState": "loaded"}, {"ActiveState": "inactive", "LoadState": "not-found"}
        for t in (target, "job:suite"):  # the rewritten wait, and the name the role knows it by
            with patch.object(jobs, "unit_state", lambda u: up if u == self.unit else down):
                self.assertTrue(providers.resolve(t, "tune", self.new)[0], t)
        with patch.object(jobs, "unit_state", lambda u: down):
            self.assertIsNone(providers.resolve(target, "tune", self.new)[0], "a vanished unit with no exit code reads as ended")
            with open(jobs.paths(self.old, self.unit)["rc"], "w") as fh:
                fh.write("3\n")
            for t in (target, "job:suite"):
                pending, why = providers.resolve(t, "tune", self.new)
                self.assertEqual((pending, "exited rc=3" in why), (False, True), why)
        import runblock
        self.assertEqual([m["unit"] for m in runblock.role_metas(self.new, "tune")], [self.unit])
        # a job of that name it starts there is its own
        mine = jobs.unit_name(self.new, "tune", "suite")
        with open(jobs.paths(self.new, mine)["meta"], "w") as fh:
            json.dump({"name": "suite", "slug": "tune", "unit": mine}, fh)
        self.assertEqual(jobs.find_unit(self.new, "tune", "suite"), mine)
        self.assertTrue(jobs.paths(self.new, mine)["rc"].startswith(state_dir(self.new)))


class Refusals(Fixture):
    def refused(self, why, *argv, **kw):
        snap = {k: v[0] for k, v in self.files().items()}
        rc, out = self.move(*argv, **kw)
        self.assertEqual((rc, why in out), (1, True), f"{why!r} not in: {out}")
        self.assertEqual({k: v[0] for k, v in self.files().items() if not k.endswith(".lock") and ".shoal-lock" not in k},
                         {k: v for k, v in snap.items() if not k.endswith(".lock") and ".shoal-lock" not in k})
        self.assertEqual((self.stops, self.launches), ([], []))

    def edit(self, sid, fn):
        s = self.spec(sid)
        fn(s)
        s.save(self.path(sid))

    def test_each(self):
        self.refused("already has a role core: pass --as", only="core")
        self.refused("no role nobody in", only="nobody")
        self.refused("pass --yes", yes=False)
        self.between = False
        self.refused("not known to be between turns")
        self.between, self.client = True, "a client (pid 1) is attached"
        self.refused("a person may be in its session")
        self.client, self.no_launch = "", ["its start doc would not carry a new session"]
        self.refused("would not carry a new session")
        self.no_launch = []
        with patch.object(park, "stop_session", lambda r, dry_run=False: "stopped a; STILL LIVE: b"):
            self.refused("did not stop")
        with patch.object(park, "live_while_parked", lambda *a: "its session runs"):
            self.refused("park it again first", only="data")
        self.led(self.old).append("tune", "state", state="active")
        self.tick()
        self.refused("its status is active")

    def test_retired_hosts_and_boards(self):
        self.edit(self.new, lambda s: setattr(s, "retired_utc", "2026-12-01T00:00:00Z"))
        self.refused("is retired")
        self.edit(self.new, lambda s: (setattr(s, "retired_utc", ""), setattr(s, "sources", []), setattr(s, "roles", s.roles[1:])))
        self.edit(self.old, lambda s: setattr(s.role("data"), "fill", "self"))
        self.refused("self-filling roles but no `sources`", only="data")
        self.edit(self.old, lambda s: setattr(s.role("tune"), "server", "farhost"))
        self.refused(f"ssh farhost shoal move-role --from {self.old} --to {self.new} --only tune --yes")

    def test_a_remote_role_is_moved_on_its_own_host_over_the_route(self):
        self.edit(self.old, lambda s: setattr(s.role("tune"), "server", "farhost"))
        import routes
        ran = []
        with patch.object(routes, "route", lambda h: {"ssh": f"me@{h}", "cli": "shoal"}), patch.object(routes, "resolve_host", lambda r: ""), \
                patch.object(move_role.subprocess, "run", lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "ok\n", "")) as _:
            with patch.object(move_role, "Shoal", lambda sid, dry: type("S", (), {"spec": self.spec(sid), "sid": sid, "view": self.view(sid)})()):
                rc, out = self.move()
        self.assertEqual((rc, "farhost: ok" in out), (0, True), out)
        self.assertEqual(ran[-1][-2], "me@farhost")
        self.assertIn(f"shoal move-role --from {self.old} --to {self.new} --only tune --here --yes", ran[-1][-1])

    def test_the_host_comes_along_when_the_homes_differ(self):
        self.edit(self.new, lambda s: setattr(s, "home", "farhost"))
        self.assertEqual(self.move()[0], 0)
        import config
        self.assertEqual(self.spec(self.new).role("tune").server, config.server())


class Interrupted(Fixture):
    def safe(self, at):
        """What must hold wherever a run died: at most one live copy, and the role is somewhere."""
        o, t = self.spec(self.old).role("tune"), self.spec(self.new).role("tune")
        self.assertTrue(o or t, f"{at}: the role is in neither shoal")
        self.assertFalse(o and t and (o.session or t.session), f"{at}: a live copy beside another")
        self.assertLessEqual(len(self.live), 1, f"{at}: two sessions")
        for r, sid in ((o, self.old), (t, self.new)):
            if r is not None and o is not None and t is not None:  # neither copy can be brought back by another command
                for argv in (["restart", "--spec", self.path(sid), "--only", "tune", "--stages", "restart"],
                             ["park", "--spec", self.path(sid), "--only", "tune"], ["remove-role", "--spec", self.path(sid), "--only", "tune", "--force"]):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), patch.object(retire_hooks, "Operation", FakeOp):
                        rc = cli.main(argv)
                    self.assertEqual((rc, "the move did not finish" in out.getvalue()), (1, True), f"{at}: {argv[0]}: {out.getvalue()}")

    def test_before_every_step(self):
        self.assertEqual(self.move()[0], 0)
        want = self.outcome()
        for name in STEPS:
            self.fresh()

            def cut(s, slug, name=name):
                if s == name:
                    raise Cut(name)
            with patch.object(move_role, "step", cut), self.assertRaises(Cut):
                self.move()
            self.safe(name)
            rc, out = self.move()
            self.assertEqual(rc, 0, f"{name}: {out}")
            self.check_moved()
            self.assertEqual(self.outcome(), want, name)
            self.assertEqual(self.launches, [["tune"]], name)

    def test_inside_every_ledger_and_spec_write(self):
        appends, saves = Ledger.append, cli.persist_spec
        count = [0]

        def counted(real):
            def f(*a, **k):
                count[0] += 1
                return real(*a, **k)
            return f
        with patch.object(Ledger, "append", counted(appends)), patch.object(cli, "persist_spec", counted(saves)):
            self.assertEqual(self.move()[0], 0)
        total, want = count[0], self.outcome()
        self.assertGreater(total, 15)
        for n in range(1, total + 1):
            self.fresh()
            count[0] = 0

            def dying(real):
                def f(*a, **k):
                    count[0] += 1
                    if count[0] > n:
                        raise Cut(n)
                    out = real(*a, **k)
                    if count[0] == n:  # written, and nothing after it
                        raise Cut(n)
                    return out
                return f
            with patch.object(Ledger, "append", dying(appends)), patch.object(cli, "persist_spec", dying(saves)), self.assertRaises(Cut):
                self.move()
            if self.launches:  # the last write is the stand-in launcher's own
                self.launches.clear()
            o, t = self.spec(self.old).role("tune"), self.spec(self.new).role("tune")
            self.assertTrue((o or t) and not (o and t and (o.session or t.session)), n)
            rc, out = self.move()
            self.assertEqual(rc, 0, f"write {n}: {out}")
            self.check_moved()
            self.assertEqual(self.outcome(), want, f"write {n}")

    def test_a_failed_launch_is_run_again(self):
        with patch.object(move_role, "launch", lambda *a: 4):
            rc, out = self.move()
        self.assertEqual((rc, "no session started" in out), (1, True), out)
        self.assertIsNone(self.spec(self.old).role("tune"))
        self.assertEqual(park.under_move(self.spec(self.new).role("tune")), "", "the operator cannot unpark it either")
        self.assertEqual(self.move()[0], 0)
        self.check_moved()

    def test_mail_that_lands_between_two_runs_comes_too(self):
        def cut(s, slug):
            if s == "leave":
                raise Cut(s)
        with patch.object(move_role, "step", cut), self.assertRaises(Cut):
            self.move()
        self.led(self.old).append("user", "msg", to="tune", text="one more thing")
        self.assertEqual(self.move()[0], 0)
        self.assertEqual([m["by"] for m in self.view(self.new).msgs_to("tune") if m["text"] == "one more thing"], ["user"])

    def test_a_move_under_way_goes_nowhere_else(self):
        def cut(s, slug):
            if s == "arrive":
                raise Cut(s)
        with patch.object(move_role, "step", cut), self.assertRaises(Cut):
            self.move()
        third = self.new
        self.new = self.new + "-b"
        self.addCleanup(shutil.rmtree, state_dir(self.new), True)
        self.make(self.new, [Role(slug="x", ecosystem="claude", title="x", doc=self.doc, fill="assigned")], [], {})
        rc, out = self.move()
        self.assertEqual((rc, f"already being moved to {third}" in out), (1, True), out)


class Renamed(Fixture):
    """A move within one shoal is a rename (2026-12-09: a research role's mission changed, and the maintainer wanted it
    renamed at its handover with one role left, not two)."""

    def rename(self, *argv, new="tuner", yes=True):
        out = io.StringIO()
        unit = {"ActiveState": "active" if self.unit_active else "inactive", "LoadState": "loaded" if self.unit_active else "not-found"}
        with contextlib.redirect_stdout(out), patch.object(jobs, "unit_state", lambda u: dict(unit)):
            rc = cli.main(["move-role", "--from", self.old, "--to", self.old, "--only", "tune"]
                          + (["--as", new] if new else []) + (["--yes"] if yes else []) + list(argv))
        return rc, out.getvalue()

    def check_renamed(self):
        sp = self.spec(self.old)
        self.assertIsNone(sp.role("tune"))
        r = sp.role("tuner")
        self.assertEqual((r.session, r.parked, r.seq, r.fill, r.context["brief"]), ("new-tuner", {}, 5, "assigned", "tuning"))
        v = self.view(self.old)
        self.maxDiff = None
        self.assertEqual((v.violations, v.contested), ([], {}))
        self.assertEqual(sorted(c["item"] for c in v.active("tuner")), ["app#1", "app#3", "far#9"])
        self.assertEqual(v.active("tune"), [])
        self.assertEqual([x["item"] for x in v.queue("tuner")], ["app#2"])
        self.assertEqual([o for o in v.offers.values() if o["to"] == "tune" and o["status"] in ("open", "claimed")], [])
        return v

    def test_everything_comes_under_the_new_name_in_the_same_ledger(self):
        rc, out = self.rename()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"tune: renamed tuner in {self.old}", out)
        v = self.check_renamed()
        self.assertEqual((self.stops, self.launches), (["aaaa0001"], [["tuner"]]))
        q = v.current_queue("tuner")
        # nothing is left behind (app#5 is offered to lead in another shoal, not this one), and a peer's reference stays
        # plain: it is in the same shoal
        self.assertEqual((q["active"], q["next"]), ("app#1:fix", ["app#3:fix", "far#9:fix", "app#5:fix"]))
        self.assertEqual(q["next_blocked"], {"app#3": "core:app#6", "far#9": f"job:{self.unit}", "app#5": "data:app#8"})
        self.assertEqual((q["asks"], q["asks_held"]), ([ASK], [{"ask": HELD, "until": "maintainer"}]))
        self.assertEqual(state.read_wait(self.old, "tuner")["target"], f"job:{self.unit}")
        mail = v.msgs_to("tuner", move_role.mail_read_since(self.old, "tuner"))
        self.assertEqual([(m["by"], m.get("wake")) for m in mail if m["text"] == "keep the seed"], [("user", True)])
        self.assertTrue(any("review my note" in m["text"] and "answer core here" in m["text"] for m in mail), mail)
        self.assertTrue(any("You were renamed in this shoal" in m["text"] for m in mail), mail)
        # the old name's own settings go with it
        self.assertEqual(self.spec(self.old).features["health"]["context_restart_k"], {"*": 300, "tuner": 800})
        # the peer that waited on it is told the new name
        bye = [m["text"] for m in v.msgs if m["by"] == "tune" and m["to"] == "*"]
        self.assertIn("tune is renamed tuner", bye[0])
        self.assertIn("data (on app#1)", bye[0])
        self.assertIn("`tuner:<item>`", bye[0])
        moves = [e for e in self.led(self.old).events() if e.get("event") == "role-moved"]
        self.assertEqual(sorted((e["role"], e.get("to_shoal"), e.get("from_shoal"), e.get("renamed")) for e in moves),
                         [("tune", self.old, None, True), ("tuner", None, self.old, True)])
        self.assertIn("tune renamed tuner", ledger.render_all(v, self.spec(self.old)))
        self.assertIn("tuner renamed from tune", ledger.render_role(v, "tuner"))
        self.assertNotIn("tune", v.states)
        import ui_graph
        self.assertEqual(ui_graph.moved_homes([dict(e, _sid=self.old) for e in moves], {self.old: {"tuner", "data"}}),
                         {f"{self.old}:tune": f"{self.old}:tuner"})
        # again: nothing to do, and nothing written
        snap = self.files()
        rc, out = self.rename()
        self.assertEqual((rc, "already moved" in out), (0, True), out)
        self.assertEqual({k: v[0] for k, v in self.files().items()}, {k: v[0] for k, v in snap.items()})
        # the old name writes here no more: an event under it after the rename is a violation
        self.tick()
        self.led(self.old).append("tune", "claim", item="app#2")
        self.assertEqual([w for _, w in self.view(self.old).violations], ["tune may not claim app#2 (offer to tuner)"])

    def test_a_new_start_doc(self):
        doc = os.path.join(SCRATCH, f"renamed-{Fixture.n}.md")
        rc, out = self.rename("--doc", doc + ".missing", "--dry-run")
        self.assertEqual(rc, 1, out)
        self.assertIn("no such file on this host", out)
        with open(doc, "w") as fh:
            fh.write(DOC.format(now=ledger.iso(), sid=self.old))
        rc, out = self.rename("--doc", doc)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"(was {self.doc})", out)
        self.assertEqual(self.spec(self.old).role("tuner").doc, doc)

    def test_refusals(self):
        rc, out = self.rename(new="")
        self.assertEqual(rc, 1)
        self.assertIn("a move within one shoal is a rename", out)
        rc, out = self.rename(new="data")
        self.assertEqual(rc, 1)
        self.assertIn("already has a role data", out)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["move-role", "--from", self.old, "--to", self.old, "--only", "tune,docs", "--as", "tune=t2",
                           "--as", "docs=d2", "--doc", self.doc, "--yes"])
        self.assertEqual(rc, 1)
        self.assertIn("--doc names one role's start doc", out.getvalue())

    def test_before_every_step(self):
        self.assertEqual(self.rename()[0], 0)
        want = self.outcome()
        for name in STEPS:
            self.fresh()

            def cut(s, slug, name=name):
                if s == name:
                    raise Cut(name)
            with patch.object(move_role, "step", cut), self.assertRaises(Cut):
                self.rename()
            sp = self.spec(self.old)
            o, t = sp.role("tune"), sp.role("tuner")
            self.assertTrue(o or t, name)
            self.assertFalse(o and t and (o.session or t.session), f"{name}: a live copy beside another")
            self.assertLessEqual(len(self.live), 1, name)
            rc, out = self.rename()
            self.assertEqual(rc, 0, f"{name}: {out}")
            self.check_renamed()
            self.assertEqual(self.outcome(), want, name)
            self.assertEqual(self.launches, [["tuner"]], name)


class FakeOp:
    """remove-role's hook object, for a removal that must be refused before it runs anything."""
    def __init__(self, *a, **k):
        pass

    def preview(self):
        pass

    def abort(self):
        pass

    def prepare(self):
        raise AssertionError("the archive hook was prepared for a role under a move")


class Answered(Fixture):
    """View.blocked_by: an entry whose item the role has finished, or passed on since, asks nothing of it (measured
    2026-12-07: two parked peers' queues named a finished item, and health woke its role to schedule it)."""

    def raised(self, slug="tune"):
        spec = self.spec(self.old)
        return [c["detail"] for c in health.evaluate(spec, View(self.led(self.old), spec), {})
                if c["slug"] == slug and c["condition"] == "blocking-unscheduled"]

    def setUp(self):
        super().setUp()
        self.led(self.old).append("tune", "queue", version=12, status="idle")  # it schedules neither app#1 nor app#3
        self.tick()

    def test_done(self):
        self.assertEqual(sorted(b["item"] for b in self.view(self.old).blocked_by("tune")), ["app#1", "app#3"])
        self.assertEqual(len(self.raised()), 2)
        self.led(self.old).append("tune", "done", item="app#1:fix")
        self.assertEqual([b["item"] for b in self.view(self.old).blocked_by("tune")], ["app#3"])
        self.assertEqual(len(self.raised()), 1)
        self.led(self.old).append("tune", "done", item="app#3:fix")
        self.assertEqual(self.raised(), [])

    def test_a_pass_answers_the_entries_recorded_before_it(self):
        o = self.led(self.old).append
        o("tune", "release", item="app#3", kind="decline", cls="blocked", reason="not mine")
        self.assertEqual([b["item"] for b in self.view(self.old).blocked_by("tune")], ["app#1"])
        self.tick()
        # carried on by the peer's next queue write: still the entry that was answered
        since = ledger.iso(ledger.utcnow() - move_role.datetime.timedelta(seconds=30))
        o("core", "queue", version=4, next=["app#6"], next_blocked={"app#6": "tune:app#3"}, next_blocked_meta={"app#6": {"since": since}})
        self.assertEqual([b["item"] for b in self.view(self.old).blocked_by("tune")], ["app#1"])
        # recorded again after the pass: the peer asks anew
        o("core", "queue", version=5, next=["app#6"], next_blocked={"app#6": "tune:app#3"}, next_blocked_meta={"app#6": {"since": ledger.iso()}})
        self.assertEqual(sorted(b["item"] for b in self.view(self.old).blocked_by("tune")), ["app#1", "app#3"])

    def test_a_session_blocked_wait_is_answered_the_same_way(self):
        o = self.led(self.old).append
        o("docs", "state", state="waiting", sub="session-blocked", blocked_on="tune:app#2")
        self.assertIn("docs", [b["role"] for b in self.view(self.old).blocked_by("tune")])
        o("tune", "release", item="app#2", kind="decline", reason="no")
        self.assertNotIn("docs", [b["role"] for b in self.view(self.old).blocked_by("tune")])

    def test_an_order_blocker_keeps_the_role_it_waits_for(self):
        role = lambda *names: types.SimpleNamespace(role=lambda n: n if n in names else None)  # noqa: E731
        src, tgt = types.SimpleNamespace(sid="old", spec=role("lead", "tune")), types.SimpleNamespace(sid="new", spec=role())
        rw = lambda names: move_role.Rewriter(src, tgt, "tune", names).blocker("order:lead:a new dataset")  # noqa: E731
        self.assertEqual(rw({"lead": "head", "tune": "tune"}), "order:head:a new dataset", "both move: by its new name")
        self.assertEqual(rw({"tune": "tune"}), "hold:old/lead:a new dataset", "it stays: a role of another shoal orders nothing here")

    def test_the_graph_draws_a_moved_role_at_its_new_shoal(self):
        import ui_graph

        def moved(n, sid, role, to, name=None):
            return {"ts": f"2026-12-07T20:0{n}:00Z", "type": "system", "event": "role-moved", "_sid": sid, "role": role, "to_shoal": to, "other_role": name or role}
        roles = {"a": {"core"}, "b": {"lens"}, "c": {"data"}}
        self.assertEqual(ui_graph.moved_homes([moved(1, "a", "lens", "b")], roles), {"a:lens": "b:lens"})
        # moved twice, the second time under a new name: every old name points at where it is now
        twice = [moved(1, "a", "rows", "b"), moved(2, "b", "rows", "c", "data")]
        self.assertEqual(ui_graph.moved_homes(twice, roles), {"a:rows": "c:data", "b:rows": "c:data"})
        # gone to a shoal that is not on the picture, removed there, or back again: no link, and no endless loop
        self.assertEqual(ui_graph.moved_homes([moved(1, "a", "x", "z"), moved(2, "a", "y", "b")], roles), {})
        self.assertEqual(ui_graph.moved_homes([moved(1, "a", "core", "b"), moved(2, "b", "core", "a")], roles), {"b:core": "a:core"})
        self.assertEqual(ui_graph.moved_homes([moved(1, "a", "q", "b"), moved(2, "b", "q", "a")], roles), {})

    def test_an_outside_seat_is_the_role_of_its_name_even_when_its_own_shoal_mailed_it(self):
        import ui_graph
        roles = {"a": {"core", "lens"}, "b": {"lens"}, "c": {"rows"}}
        home = lambda slug, wrote=(), mailed=(): ui_graph.seat_home(slug, roles, set(wrote), set(mailed))
        self.assertEqual(home("lens", wrote=["a"]), "b:lens")     # it wrote to a from outside: not a's own
        self.assertEqual(home("lens", mailed=["a"]), "b:lens")    # a mailed it from a shoal that has its own: the other's
        self.assertEqual(home("rows", wrote=["a"], mailed=["c"]), "c:rows")  # the only one of its name, mailed at home
        self.assertIsNone(home("rows", wrote=["c"]))              # a session outside c that took a name c has
        self.assertIsNone(home("someone"))


if __name__ == "__main__":
    unittest.main(warnings="ignore")
