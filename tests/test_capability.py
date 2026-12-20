#!/usr/bin/env python3
"""The capability record (shoal/capability.py): the state rule per (model, effort, task kind), the assessor-only write
(checked again at read time), task kind validation, and `show` reading every group in one ledger repository.

Synthetic throughout: scratch ledger repositories, scratch specs, no remote, no network."""

import selftest_env  # noqa: F401
import argparse
import atexit
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE)]
SCRATCH = tempfile.mkdtemp(prefix="shoal-capability-")
atexit.register(shutil.rmtree, SCRATCH, True)
os.environ["SHOAL_DATA_ROOT"] = os.path.join(SCRATCH, "data")
os.environ.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
                  GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL=os.devnull)
for k in ("SHOAL_SLUG", "SHOAL_SPEC", "CLAUDE_CODE_SESSION_ID", "SHOAL_SELF_SESSION", "CLAUDE_JOB_DIR"):
    os.environ.pop(k, None)
import capability as cap  # noqa: E402
from layout import spec_path  # noqa: E402
from ledger import Ledger, View, lint  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402


def rec(result, deciding=False, ts="2026-12-01T00:00:00Z", model="model-a", task="review"):
    e = {"ts": ts, "by": "lead", "type": "capability", "model": model, "task": task, "result": result}
    if deciding:
        e["deciding"] = True
    return e


def series(*results):
    """'c' clean, 'f' fault, 'F' deciding fault, one minute apart."""
    return [rec("clean" if r == "c" else "fault", deciding=r == "F", ts=f"2026-12-01T00:{i:02d}:00Z")
            for i, r in enumerate(results)]


def parser():
    ap = argparse.ArgumentParser(prog="shoal")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cap.add_parsers(sub)
    return ap


class StateRule(unittest.TestCase):
    def state(self, s, k=5):
        return cap.state_of(series(*s), k)

    def test_unproven_without_records_or_short_of_the_streak(self):
        self.assertEqual(self.state("")["state"], "unproven")
        self.assertEqual(self.state("cccc")["state"], "unproven")
        self.assertEqual(self.state("cccc")["streak"], 4)

    def test_a_deciding_fault_narrows(self):
        r = self.state("ccF")
        self.assertEqual((r["state"], r["streak"], r["faults"], r["clean"]), ("narrowed", 0, 1, 2))
        self.assertTrue(r["last_fault"]["deciding"])
        self.assertEqual(self.state("Fcccc")["state"], "narrowed", "four clean are short of the streak")

    def test_a_fault_not_deciding_is_second_read(self):
        self.assertEqual(self.state("cf")["state"], "second-read")
        self.assertEqual(self.state("Ff")["state"], "narrowed", "a later plain fault never loosens a narrowed kind")
        self.assertEqual(self.state("fF")["state"], "narrowed")

    def test_k_clean_in_a_row_widen_and_a_later_fault_narrows_again(self):
        self.assertEqual(self.state("Fccccc")["state"], "sampled")
        self.assertEqual(self.state("fccccc")["state"], "sampled")
        self.assertEqual(self.state("ccccc")["state"], "sampled")
        r = self.state("FcccccF")
        self.assertEqual((r["state"], r["samples"], r["faults"]), ("narrowed", 7, 2))
        self.assertEqual(self.state("Fcccccf")["state"], "second-read", "the earlier deciding fault was widened past")
        self.assertEqual(self.state("FcccccFccccc")["state"], "sampled")

    def test_the_streak_length_is_the_groups(self):
        self.assertEqual(self.state("Fccc", k=3)["state"], "sampled")
        self.assertEqual(self.state("Fccc", k=4)["state"], "narrowed")

    def test_reads_per_state(self):
        self.assertEqual(cap.reads("sampled", 4), "1 in 4")
        for s in ("unproven", "second-read", "narrowed"):
            self.assertEqual(cap.reads(s), "every result")

    def test_table_keys_on_model_effort_and_task(self):
        evs = series("F") + [dict(rec("clean", ts="2026-12-01T01:00:00Z"), effort="high"),
                             rec("clean", ts="2026-12-01T01:01:00Z", task="capture")]
        rows = {(r["model"], r["effort"], r["task"]): r["state"] for r in cap.table(evs)}
        self.assertEqual(rows, {("model-a", "", "review"): "narrowed", ("model-a", "high", "review"): "unproven",
                                ("model-a", "", "capture"): "unproven"})


class Groups(unittest.TestCase):
    """Two groups in one scratch ledger repository: `one` (assessor lead, kinds set) and `two` (assessor chief)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.root, True)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.specs = {}
        self.make("one", ["lead", "worker"], {"assessor": "lead", "kinds": ["review", "capture"], "widen_after": 3})
        self.make("two", ["chief", "helper"], {"assessor": "chief"})

    def make(self, sid, slugs, capabilities):
        roles = [Role(slug=s, ecosystem="claude", title=s, doc=f"/x/{s}.md", fill="assigned",
                      model="model-b" if s in ("worker", "helper") else "model-a") for s in slugs]
        spec = ShoalSpec(sid=sid, dir=self.root, roles=roles, ledger={"repo": "example.invalid/l.git", "dir": self.root},
                         features={"capabilities": capabilities})
        path = spec_path(self.root, sid)
        spec.save(path)
        os.makedirs(os.path.join(os.path.dirname(path), "ledger"), exist_ok=True)
        self.specs[sid] = path

    def run_cli(self, *argv):
        a = parser().parse_args(list(argv))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = a.func(a)
        return rc, out.getvalue()

    def record(self, sid, by, *extra):
        return self.run_cli("capability", "record", "--shoal", sid, "--spec", self.specs[sid], "--ledger-dir", self.root,
                            "--no-sync", "--by", by, *extra)

    def events(self, sid):
        return [e for e in Ledger(sid, root=self.root, sync=False).events(reload=True) if e["type"] == "capability"]

    def test_only_the_assessor_or_user_records(self):
        rc, out = self.record("one", "worker", "--model", "model-b", "--task", "review", "--result", "clean",
                              "--note", "self check")
        self.assertEqual(rc, 1, out)
        self.assertIn("not this group's assessor", out)
        rc, out = self.record("one", "lead", "--subject", "lead", "--model", "model-a", "--task", "review",
                              "--result", "clean", "--note", "own work")
        self.assertEqual(rc, 1, out)
        self.assertIn("its own work", out)
        self.assertEqual(self.events("one"), [], "a refused record writes nothing")
        rc, out = self.record("one", "lead", "--subject", "worker", "--task", "review", "--result", "fault",
                              "--deciding", "--evidence", "pr#1", "--note", "wrong file")
        self.assertEqual(rc, 0, out)
        self.assertIn("narrowed", out)
        rc, out = self.record("one", "user", "--model", "model-b", "--task", "review", "--result", "clean",
                              "--note", "maintainer read")
        self.assertEqual(rc, 0, out)
        evs = self.events("one")
        self.assertEqual([(e["by"], e["model"], e["result"]) for e in evs],
                         [("lead", "model-b", "fault"), ("user", "model-b", "clean")])
        self.assertTrue(evs[0]["deciding"])
        self.assertEqual((evs[0]["subject"], evs[0]["evidence"]), ("worker", "pr#1"))

    def test_a_line_a_non_assessor_writes_anyway_is_ignored_and_linted(self):
        led = Ledger("one", root=self.root, sync=False)
        led.append("worker", "capability", _commit=False, model="model-b", task="review", result="clean", note="forged")
        led.append("lead", "capability", _commit=False, model="model-a", task="review", result="clean",
                   subject="lead", note="own work")
        led.append("lead", "capability", _commit=False, model="model-b", task="review", result="maybe", note="bad")
        view = View(led, ShoalSpec.load(self.specs["one"]))
        self.assertEqual(view.capability_events, [])
        found = "\n".join(line for _, line in lint(view))
        self.assertIn("not this group's assessor", found)
        self.assertIn("its own work", found)
        self.assertIn("not in ('clean', 'fault')", found)

    def test_kinds_are_checked_when_the_group_lists_them(self):
        rc, out = self.record("one", "lead", "--model", "model-b", "--task", "deploy", "--result", "clean", "--note", "x")
        self.assertEqual(rc, 1, out)
        self.assertIn("not one of one's task kinds", out)
        rc, out = self.record("two", "chief", "--model", "model-b", "--task", "deploy", "--result", "clean", "--note", "x")
        self.assertEqual(rc, 0, "a group with no kinds list takes any kind: " + out)

    def test_dry_run_writes_nothing_and_says_the_state_after(self):
        rc, out = self.record("one", "lead", "--model", "model-b", "--task", "review", "--result", "fault",
                              "--deciding", "--note", "x", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("unproven -> narrowed", out)
        self.assertEqual(self.events("one"), [])

    def test_show_reads_every_group(self):
        for _ in range(2):
            self.assertEqual(self.record("one", "lead", "--model", "model-b", "--task", "review", "--result", "clean",
                                         "--note", "ok")[0], 0)
        self.assertEqual(self.record("two", "chief", "--model", "model-b", "--task", "review", "--result", "fault",
                                     "--deciding", "--note", "missed a case")[0], 0)
        for _ in range(3):
            self.assertEqual(self.record("two", "chief", "--model", "model-b", "--task", "review", "--result", "clean",
                                         "--note", "ok")[0], 0)
        rc, out = self.run_cli("capability", "show", "--ledger-dir", self.root, "--no-sync", "--json")
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual(d["groups"], ["one", "two"])
        (row,) = d["rows"]
        self.assertEqual((row["model"], row["task"], row["samples"], row["faults"], row["streak"], row["shoals"]),
                         ("model-b", "review", 6, 1, 3, ["one", "two"]))
        self.assertEqual(row["state"], "narrowed", "default rules: 3 clean are short of 5")
        self.assertEqual(row["last_fault"]["note"], "missed a case")
        rc, out = self.run_cli("capability", "show", "--shoal", "one", "--spec", self.specs["one"], "--ledger-dir",
                               self.root, "--no-sync", "--all-groups", "--json")
        self.assertEqual(json.loads(out)["rows"][0]["state"], "sampled", "group one widens after 3")
        rc, out = self.run_cli("capability", "show", "--shoal", "one", "--spec", self.specs["one"], "--ledger-dir",
                               self.root, "--no-sync", "--json")
        d = json.loads(out)
        self.assertEqual((d["groups"], d["rows"][0]["samples"], d["rows"][0]["state"]), (["one"], 2, "unproven"))
        rc, out = self.run_cli("capability", "show", "--ledger-dir", self.root, "--no-sync", "--model", "model-z")
        self.assertIn("no records match", out)
        rc, out = self.run_cli("capability", "show", "--ledger-dir", self.root, "--no-sync")
        self.assertIn("2 group(s), 6 record(s)", out)
        self.assertIn("model-b", out)

    def test_another_groups_assessor_does_not_count_here(self):
        led = Ledger("two", root=self.root, sync=False)
        led.append("lead", "capability", _commit=False, model="model-b", task="review", result="fault", note="x")
        records, _ = cap.collect(self.root)
        self.assertEqual(records, [], "lead assesses group one, not group two")


if __name__ == "__main__":
    unittest.main()
