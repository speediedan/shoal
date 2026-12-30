#!/usr/bin/env python3
"""A spec write never moves a role's session binding, the incarnation or a generation record backwards
(cli.merge_spec, cli.persist_spec).

Measured 2026-12-01: a health relaunch loaded the spec, launched a role, spent 10 minutes verifying a launch that
failed, then saved. Meanwhile another role's restart and an operator restart of the same role had landed. The stale
save changed the role's session relative to its base, so the 3-way merge saw a both-sides conflict and kept this
writer's value: the role went back to the failed session, the incarnation went back one, and the previous
generation's end time and the current generation record were rewritten. The next restart then reused a generation
number. Synthetic ids and a scratch git repository only."""

import selftest_env  # noqa: F401
import contextlib
import copy
import dataclasses
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import cli  # noqa: E402
import roles  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

OLD, OPER, FAILED = "aaaa1111-0000-4000-8000-000000000001", "bbbb2222-0000-4000-8000-000000000002", "cccc3333"
R_OLD, R_NEW = "dddd4444-0000-4000-8000-000000000004", "eeee5555-0000-4000-8000-000000000005"


def gen_rec(inc: int, started: str, ended: str, sessions: dict, seqs: dict) -> dict:
    return {"gen": f"r{inc + 1}", "incarnation": inc, "started_utc": started, "ended_utc": ended,
            "sessions": dict(sessions), "seqs": dict(seqs), "run": {}}


def spec_dict(root: str) -> dict:
    """incarnation 321 (r322): `lens` on OLD at seq 48, `research` on R_OLD at seq 100."""
    roles = [{"slug": "lens", "ecosystem": "claude", "title": "lens", "seq": 48, "doc": "/<docs>/lens.md",
              "session": OLD, "fill": "self"},
             {"slug": "research", "ecosystem": "claude", "title": "research", "seq": 100,
              "doc": "/<docs>/research.md", "session": R_OLD, "fill": "self"}]
    d = ShoalSpec(sid="mergetest", dir="/<work>", incarnation=321, ledger={"repo": "", "dir": root},
                  sources=[{"kind": "github-project", "owner": "example-owner", "number": 1}]).to_dict()
    d["roles"] = [dataclasses.asdict(Role.from_dict(r)) for r in roles]
    d["generations"] = [gen_rec(321, "2026-12-01T08:57:28Z", "", {"lens": OLD, "research": R_OLD},
                                {"lens": 48, "research": 100})]
    return d


def restart(spec: ShoalSpec, slug: str, session: str, at: str) -> None:
    """What run_restart does to the spec for `--only slug`, at a fixed time: close the open record, bump the
    incarnation and the role's seq, bind the launched session, open the new record."""
    cur = spec.current_generation()
    if cur is not None and not cur.get("ended_utc"):
        cur["ended_utc"] = at
    spec.incarnation += 1
    r = spec.role(slug)
    r.seq += 1
    r.session = session
    spec.generations.append(gen_rec(spec.incarnation, at, "", {x.slug: x.session for x in spec.roles},
                                    {x.slug: x.seq for x in spec.roles}))


def by_slug(d: dict) -> dict:
    return {r["slug"]: r for r in d["roles"]}


def by_gen(d: dict) -> dict:
    return {g["gen"]: g for g in d["generations"]}


class MergeSpecTest(unittest.TestCase):
    """merge_spec alone, on the three dicts of the observed stale save."""

    def setUp(self):
        self.base = spec_dict("/<ledger>")
        # theirs: research restarted at 14:31, then the operator restarted lens at 14:35
        s = ShoalSpec.from_dict(copy.deepcopy(self.base))
        restart(s, "research", R_NEW, "2026-12-01T14:31:03Z")
        restart(s, "lens", OPER, "2026-12-01T14:35:50Z")
        self.theirs = json.loads(json.dumps(s.to_dict()))
        # ours: the health relaunch of lens that loaded at 14:25 and launched a session that never came up
        s = ShoalSpec.from_dict(copy.deepcopy(self.base))
        restart(s, "lens", FAILED, "2026-12-01T14:25:46Z")
        self.ours = json.loads(json.dumps(s.to_dict()))

    def test_stale_writer_moves_nothing_backwards(self):
        merged, conflicts = cli.merge_spec(self.base, self.ours, self.theirs)
        lens = by_slug(merged)["lens"]
        self.assertEqual((lens["session"], lens["seq"]), (OPER, 49))
        self.assertEqual((merged["incarnation"], merged["gen"]), (323, "r324"))
        gens = by_gen(merged)
        self.assertEqual(gens["r322"]["ended_utc"], "2026-12-01T14:31:03Z")
        self.assertEqual(gens["r323"]["sessions"], {"lens": OLD, "research": R_NEW})
        self.assertEqual(gens["r324"]["sessions"]["lens"], OPER)
        self.assertEqual(merged, self.theirs)
        self.assertTrue(any(c.startswith("role lens.session: the remote's newer binding kept") for c in conflicts),
                        conflicts)
        self.assertTrue(any(c.startswith("incarnation:") for c in conflicts), conflicts)

    def test_equal_seq_and_incarnation_go_to_the_later_launch(self):
        # the remote's restart of lens came from the same base (no research restart in between): same seq, same
        # incarnation; the launch that started later holds the role
        s = ShoalSpec.from_dict(copy.deepcopy(self.base))
        restart(s, "lens", OPER, "2026-12-01T14:35:50Z")
        theirs = json.loads(json.dumps(s.to_dict()))
        merged, _ = cli.merge_spec(self.base, self.ours, theirs)
        self.assertEqual(by_slug(merged)["lens"]["session"], OPER)
        self.assertEqual(by_gen(merged)["r323"]["sessions"]["lens"], OPER)  # the record agrees with the binding
        # and the other way round: this writer's launch is the later one, so it stands
        merged, conflicts = cli.merge_spec(self.base, theirs, self.ours)
        self.assertEqual(by_slug(merged)["lens"]["session"], OPER)
        self.assertTrue(any("this host's value kept" in c for c in conflicts), conflicts)

    def test_newer_writer_still_wins(self):
        # the operator's restart saving over a copy that holds the stale launch: its own binding lands
        merged, _ = cli.merge_spec(self.base, self.theirs, self.ours)
        self.assertEqual((by_slug(merged)["lens"]["session"], merged["incarnation"]), (OPER, 323))
        self.assertEqual(by_gen(merged)["r322"]["ended_utc"], "2026-12-01T14:31:03Z")

    def test_stale_writer_own_role_change_lands(self):
        # a stale writer that relaunched a role nobody else touched keeps its launch, and the incarnation it set
        # is never below the remote's
        s = ShoalSpec.from_dict(copy.deepcopy(self.base))
        restart(s, "research", R_NEW, "2026-12-01T14:31:03Z")
        restart(s, "research", "ffff6666", "2026-12-01T14:33:00Z")
        theirs = json.loads(json.dumps(s.to_dict()))
        merged, _ = cli.merge_spec(self.base, self.ours, theirs)
        self.assertEqual(by_slug(merged)["lens"]["session"], FAILED)
        self.assertEqual(by_slug(merged)["research"]["session"], "ffff6666")
        self.assertEqual(merged["incarnation"], 323)

    def test_stale_non_restart_writers_do_not_rebind(self):
        # adopting the full id of the session it loaded, and parking it: the remote relaunched the role meanwhile
        for edit in ({"session": OLD + "-full"}, {"session": "", "parked": {"at": "2026-12-01T14:30:00Z"}}):
            ours = copy.deepcopy(self.base)
            by_slug(ours)["lens"].update(edit)
            ours["roles"] = list(by_slug(ours).values())
            merged, _ = cli.merge_spec(self.base, ours, self.theirs)
            lens = by_slug(merged)["lens"]
            self.assertEqual((lens["session"], lens["seq"], lens["parked"]), (OPER, 49, {}), edit)
        # with no newer relaunch on the remote the same edits land
        ours = copy.deepcopy(self.base)
        by_slug(ours)["lens"]["session"] = OLD + "-full"
        merged, _ = cli.merge_spec(self.base, ours, self.base)
        self.assertEqual(by_slug(merged)["lens"]["session"], OLD + "-full")


class PersistSpecSequenceTest(unittest.TestCase):
    """The observed sequence through persist_spec in a scratch ledger clone (no remote)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="shoal-spec-merge-")
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.path = os.path.join(self.root, "shoals", "mergetest", "shoal.json")
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            json.dump(spec_dict(self.root), fh, indent=2)

    def persist(self, spec: ShoalSpec) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.persist_spec(spec, self.path)
        return out.getvalue()

    def saved(self) -> dict:
        with open(self.path) as fh:
            return json.load(fh)

    def test_observed_sequence(self):
        health = ShoalSpec.load(self.path)  # 14:25: the health relaunch loads, then launches and verifies
        restart(health, "lens", FAILED, "2026-12-01T14:25:46Z")
        research = ShoalSpec.load(self.path)  # 14:31: another role's restart
        restart(research, "research", R_NEW, "2026-12-01T14:31:03Z")
        self.persist(research)
        operator = ShoalSpec.load(self.path)  # 14:35: the operator restarts lens
        restart(operator, "lens", OPER, "2026-12-01T14:35:50Z")
        self.persist(operator)
        before = self.saved()
        out = self.persist(health)  # 14:36: the health relaunch saves, 10 minutes after it loaded
        after = self.saved()
        self.assertEqual(after, before)
        self.assertIn("WARN spec merge: role lens.session: the remote's newer binding kept", out)
        self.assertEqual((health.role("lens").session, health.incarnation), (OPER, 323))  # it holds the saved copy
        later = ShoalSpec.load(self.path)  # 15:08: a later restart of another role takes the next number
        restart(later, "research", "ffff6666", "2026-12-01T15:08:20Z")
        self.persist(later)
        final = self.saved()
        self.assertEqual(by_slug(final)["lens"]["session"], OPER)
        self.assertEqual([g["gen"] for g in final["generations"]], ["r322", "r323", "r324", "r325"])
        self.assertEqual(by_gen(final)["r324"]["sessions"]["lens"], OPER)


class ReadWhileSyncing(unittest.TestCase):
    """2026-12-29: three handoffs ran at once; a sync rewrote the spec in place, one of them read it empty and ended with
    a traceback after its role had been replaced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "shoal.json")
        self.whole = json.dumps(spec_dict(self.tmp.name))

    def load(self, states: list) -> tuple:
        """Load while the file goes through `states`, one more at each wait."""
        waits, rest = [], list(states)

        def step(s=0.0):
            waits.append(s)
            if rest:
                Path(self.path).write_text(rest.pop(0))
        step()
        with mock.patch.object(roles.time, "sleep", side_effect=step):
            return ShoalSpec.load(self.path), len(waits) - 1

    def test_an_empty_or_half_written_spec_is_read_again(self):
        spec, waits = self.load(["", self.whole[:200], self.whole])
        self.assertEqual((spec.sid, spec.incarnation, waits), ("mergetest", 321, 2))
        self.assertEqual(self.load([self.whole])[1], 0, "a whole spec is read once")

    def test_a_broken_spec_still_fails_and_a_missing_one_at_once(self):
        with self.assertRaises(ValueError):
            self.load([self.whole[:200]])
        with mock.patch.object(roles.time, "sleep", side_effect=AssertionError("no wait for a missing file")):
            with self.assertRaises(FileNotFoundError):
                ShoalSpec.load(self.path + ".none")


if __name__ == "__main__":
    unittest.main()
