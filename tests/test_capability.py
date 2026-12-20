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

from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE)]
SCRATCH = tempfile.mkdtemp(prefix="shoal-capability-")
atexit.register(shutil.rmtree, SCRATCH, True)
os.environ["SHOAL_DATA_ROOT"] = os.path.join(SCRATCH, "data")
os.environ["SHOAL_SERVER"] = "host-a"
os.environ["SHOAL_CONFIG"] = os.path.join(SCRATCH, "host.toml")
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

    def test_record_since_attaches_cost_or_explains_when_absent(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
        t1 = t0 + dt.timedelta(minutes=5)
        agy_dir = os.path.join(self.root, "agy")
        sess = "d0000000-0000-4000-8000-000000000001"
        tr = Path(agy_dir) / "brain" / sess / ".system_generated" / "logs" / "transcript.jsonl"
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.write_text("".join(json.dumps(x) + "\n" for x in [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": t0.isoformat(),
             "input_tokens": 1000, "cache_read_tokens": 2000, "output_tokens": 100},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": t1.isoformat(),
             "input_tokens": 500, "cache_read_tokens": 3000, "output_tokens": 200},
        ]))
        roles = [
            Role(slug="lead", ecosystem="claude", title="lead", doc="/x/lead.md", fill="assigned", model="model-a"),
            Role(slug="worker", ecosystem="google", title="worker", doc="/x/worker.md", fill="assigned",
                 model="model-b", effort="high", session=sess),
            Role(slug="remote", ecosystem="google", title="remote", doc="/x/remote.md", fill="assigned",
                 model="model-b", effort="high", session=sess, server="other-host"),
        ]
        spec = ShoalSpec(sid="three", dir=self.root, roles=roles,
                         ledger={"repo": "example.invalid/l.git", "dir": self.root},
                         features={"capabilities": {"assessor": "lead"}})
        sp = spec_path(self.root, "three")
        spec.save(sp)
        os.makedirs(os.path.join(os.path.dirname(sp), "ledger"), exist_ok=True)
        self.specs["three"] = sp
        with patch.dict(os.environ, {"SHOAL_AGY_DATA": agy_dir, "SHOAL_AGY_STATE": os.path.join(self.root, "agy-st")}):
            # Validation errors
            rc, out = self.record("three", "lead", "--model", "model-b", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T10:00:00Z", "--note", "no subject")
            self.assertEqual(rc, 1)
            self.assertIn("--since requires --subject", out)
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--until", "2026-12-01T10:10:00Z", "--note", "no since")
            self.assertEqual(rc, 1)
            self.assertIn("--until requires --since", out)
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--since", "not-a-time", "--note", "bad time")
            self.assertEqual(rc, 1)
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T10:10:00Z", "--until", "2026-12-01T10:00:00Z", "--note", "rev")
            self.assertEqual(rc, 1)
            # Without --since: unchanged, no cost field
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--note", "plain")
            self.assertEqual(rc, 0, out)
            # Dry run with cost prints cost and writes nothing extra
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "dry", "--dry-run")
            self.assertEqual(rc, 0, out)
            self.assertIn("cost: 1500 new, 5000 cached, 300 out, 2 call(s), 5 min", out)
            # Measured window writes cost automatically
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "with cost")
            self.assertEqual(rc, 0, out)
            self.assertIn("cost: 1500 new, 5000 cached, 300 out", out)
            # Empty window records without cost and says so
            rc, out = self.record("three", "lead", "--subject", "worker", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T11:00:00Z", "--until", "2026-12-01T12:00:00Z",
                                  "--note", "empty")
            self.assertEqual(rc, 0, out)
            self.assertIn("no measured calls", out)
            # Remote role records without cost and says so
            rc, out = self.record("three", "lead", "--subject", "remote", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "remote")
            self.assertEqual(rc, 0, out)
            self.assertIn("lives on other-host", out)
        evs = self.events("three")
        self.assertEqual(len(evs), 4)
        self.assertNotIn("cost", evs[0])
        self.assertEqual(evs[1]["cost"]["new"], 1500)
        self.assertEqual(evs[1]["cost"]["cached"], 5000)
        self.assertEqual(evs[1]["cost"]["output"], 300)
        self.assertEqual(evs[1]["cost"]["calls"], 2)
        self.assertEqual(evs[1]["cost"]["minutes"], 5.0)
        self.assertEqual(evs[1]["cost"]["account"], "google")
        self.assertNotIn("cost", evs[2])
        self.assertNotIn("cost", evs[3])
        # Old View and show handle mixed events without error
        view = View(Ledger("three", root=self.root, sync=False), spec)
        self.assertEqual(len(view.capability_events), 4)
        self.assertEqual(lint(view), [])
        rc, out = self.run_cli("capability", "show", "--ledger-dir", self.root, "--shoal", "three", "--spec", sp,
                               "--no-sync", "--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["rows"][0]["samples"], 4)

    def test_value_command_enforces_min_samples_and_uses_optional_plan_tables(self):
        from context_cost import weighted_cost
        led = Ledger("one", root=self.root, sync=False)
        # 4 costed samples for review / model-b@high: fewer than 5 -> too few for a rate
        for i in range(4):
            led.append("lead", "capability", _commit=False, model="model-b", effort="high", task="review",
                       result="clean", note=f"r{i}",
                       cost={"new": 1000 * (i + 1), "cached": 10000, "output": 200, "calls": 2,
                             "minutes": 2.0 + i, "account": "google"})
        # 5 costed samples for capture / model-a (claude with w1h cache write): rated
        # median cost = new=1500 (1000 w1h + 500 base), cached=20000, output=300
        # weighted_cost(500, 20000, 300, w1h=1000) = 500 + 2000 + 1500 + 2000 = 6000
        for i in range(5):
            led.append("lead", "capability", _commit=False, model="model-a", task="capture",
                       result="clean" if i < 4 else "fault", note=f"c{i}",
                       cost={"new": 1500, "cached": 20000, "output": 300, "w1h": 1000,
                             "calls": 3, "minutes": 4.0 + i, "account": "claude"})
        # 1 uncosted sample for review / model-c
        led.append("lead", "capability", _commit=False, model="model-c", task="review", result="clean", note="u0")
        expected_units = weighted_cost(new=500, cached=20000, output=300, w1h=1000)
        cfg_file = Path(self.root) / "host.toml"
        cfg_file.write_text("[accounts.week_units]\nclaude = 600000\n[accounts.usd_month]\nclaude = 43.45\n")
        with patch.dict(os.environ, {"SHOAL_CONFIG": str(cfg_file)}):
            rc, out = self.run_cli("capability", "value", "--ledger-dir", self.root, "--no-sync", "--json")
            self.assertEqual(rc, 0, out)
            doc = json.loads(out)
            by_key = {(r["task"], r["model_effort"]): r for r in doc["rows"]}
            few = by_key[("review", "model-b@high")]
            self.assertFalse(few["rated"])
            self.assertEqual((few["results"], few["clean"], few["cost_samples"]), (4, 4, 4))
            self.assertEqual(few["status"], "too few for a rate")
            self.assertIsNone(few["share_clean"])
            self.assertIsNone(few["week_share"])
            self.assertIsNone(few["usd"])
            self.assertEqual(few["median_new"], 2500)
            self.assertEqual(few["median_minutes"], 3.5)
            rated = by_key[("capture", "model-a")]
            self.assertTrue(rated["rated"])
            self.assertEqual((rated["results"], rated["clean"], rated["cost_samples"]), (5, 4, 5))
            self.assertAlmostEqual(rated["share_clean"], 0.8)
            self.assertAlmostEqual(rated["median_cost_units"], expected_units)
            self.assertAlmostEqual(rated["week_share"], expected_units / 600000)
            self.assertAlmostEqual(rated["usd"], (expected_units / 600000) * (43.45 / 4.345))
            nocost = by_key[("review", "model-c")]
            self.assertFalse(nocost["rated"])
            self.assertEqual(nocost["status"], "no cost")
            self.assertIsNone(nocost["median_cost_units"])
            # Human output marks fewer than 5 as too few for a rate and filters by --task / --model
            rc, txt = self.run_cli("capability", "value", "--ledger-dir", self.root, "--no-sync")
            self.assertEqual(rc, 0, txt)
            self.assertIn("too few for a rate", txt)
            self.assertIn("80%", txt)
            self.assertIn("1.00%", txt)
            self.assertIn("$0.10", txt)
            rc, filt = self.run_cli("capability", "value", "--ledger-dir", self.root, "--no-sync",
                                    "--task", "capture", "--model", "model-a", "--json")
            self.assertEqual(rc, 0, filt)
            self.assertEqual(len(json.loads(filt)["rows"]), 1)
        # Without optional plan tables, week_share and usd are omitted (None)
        empty_cfg = Path(self.root) / "empty.toml"
        empty_cfg.write_text("")
        with patch.dict(os.environ, {"SHOAL_CONFIG": str(empty_cfg)}):
            rc, out = self.run_cli("capability", "value", "--ledger-dir", self.root, "--no-sync",
                                   "--task", "capture", "--json")
            self.assertEqual(rc, 0, out)
            row = json.loads(out)["rows"][0]
            self.assertTrue(row["rated"])
            self.assertIsNone(row["week_share"])
            self.assertIsNone(row["usd"])

    def test_key_of_collapses_effort_already_in_model_id_only(self):
        evs = [
            {"ts": "2026-12-01T00:00:00Z", "by": "lead", "type": "capability",
             "model": "gemini-helium-high", "effort": "high", "task": "review", "result": "clean"},
            {"ts": "2026-12-01T00:01:00Z", "by": "lead", "type": "capability",
             "model": "gemini-helium-high", "task": "review", "result": "clean"},
            {"ts": "2026-12-01T00:02:00Z", "by": "lead", "type": "capability",
             "model": "gemini-helium-high", "effort": "low", "task": "review", "result": "clean"},
            {"ts": "2026-12-01T00:03:00Z", "by": "lead", "type": "capability",
             "model": "claude-opus-4-6", "effort": "high", "task": "review", "result": "clean"},
            {"ts": "2026-12-01T00:04:00Z", "by": "lead", "type": "capability",
             "model": "claude-opus-4-6", "task": "review", "result": "clean"},
        ]
        self.assertEqual(cap.key_of(evs[0]), ("gemini-helium-high", "", "review"))
        self.assertEqual(cap.key_of(evs[1]), ("gemini-helium-high", "", "review"))
        self.assertEqual(cap.key_of(evs[2]), ("gemini-helium-high", "low", "review"))
        self.assertEqual(cap.key_of(evs[3]), ("claude-opus-4-6", "high", "review"))
        self.assertEqual(cap.key_of(evs[4]), ("claude-opus-4-6", "", "review"))
        rows = {(r["model"], r["effort"], r["task"]): r["samples"] for r in cap.table(evs)}
        self.assertEqual(rows, {
            ("gemini-helium-high", "", "review"): 2,
            ("gemini-helium-high", "low", "review"): 1,
            ("claude-opus-4-6", "high", "review"): 1,
            ("claude-opus-4-6", "", "review"): 1,
        })
        vrows = {(r["task"], r["model_effort"]): r["results"] for r in cap.value_table(evs)}
        self.assertEqual(vrows, {
            ("review", "gemini-helium-high"): 2,
            ("review", "gemini-helium-high@low"): 1,
            ("review", "claude-opus-4-6@high"): 1,
            ("review", "claude-opus-4-6"): 1,
        })

    def test_cost_subcommand_and_remote_record_cost(self):
        import datetime as dt
        import pool_reserve
        t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
        t1 = t0 + dt.timedelta(minutes=4)
        agy_dir = os.path.join(self.root, "agy-remote")
        sess = "d0000000-0000-4000-8000-000000000002"
        tr = Path(agy_dir) / "brain" / sess / ".system_generated" / "logs" / "transcript.jsonl"
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.write_text("".join(json.dumps(x) + "\n" for x in [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": t0.isoformat(),
             "input_tokens": 2000, "cache_read_tokens": 4000, "output_tokens": 250},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": t1.isoformat(),
             "input_tokens": 1000, "cache_read_tokens": 5000, "output_tokens": 150},
        ]))
        roles = [
            Role(slug="lead", ecosystem="claude", title="lead", doc="/x/lead.md", fill="assigned", model="model-a"),
            Role(slug="worker", ecosystem="google", title="worker", doc="/x/worker.md", fill="assigned",
                 model="gemini-helium-high", effort="high", session=sess, server="host-a"),
            Role(slug="remote", ecosystem="google", title="remote", doc="/x/remote.md", fill="assigned",
                 model="gemini-helium-high", effort="high", session=sess, server="host-b"),
        ]
        spec = ShoalSpec(sid="four", dir=self.root, roles=roles,
                         ledger={"repo": "example.invalid/l.git", "dir": self.root},
                         features={"capabilities": {"assessor": "lead"}})
        sp = spec_path(self.root, "four")
        spec.save(sp)
        os.makedirs(os.path.join(os.path.dirname(sp), "ledger"), exist_ok=True)
        self.specs["four"] = sp

        # Local `capability cost` returns role_usage plus account
        with patch.dict(os.environ, {"SHOAL_AGY_DATA": agy_dir, "SHOAL_AGY_STATE": os.path.join(self.root, "agy-st")}):
            rc, out = self.run_cli("capability", "cost", "--shoal", "four", "--spec", sp, "--subject", "worker",
                                   "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z", "--json")
            self.assertEqual(rc, 0, out)
            got = json.loads(out)
            self.assertEqual((got["new"], got["cached"], got["output"], got["calls"], got["minutes"], got["account"]),
                             (3000, 9000, 400, 2, 4.0, "google"))
            # Empty window returns calls=0
            rc, out = self.run_cli("capability", "cost", "--shoal", "four", "--spec", sp, "--subject", "worker",
                                   "--since", "2026-12-01T11:00:00Z", "--until", "2026-12-01T12:00:00Z", "--json")
            self.assertEqual(rc, 0, out)
            self.assertEqual(json.loads(out)["calls"], 0)
            # Asking about a non-local role fails cleanly
            rc, out = self.run_cli("capability", "cost", "--shoal", "four", "--spec", sp, "--subject", "remote",
                                   "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z", "--json")
            self.assertEqual(rc, 1, out)
            self.assertIn("lives on host-b", out)

        # Remote role queries peer through pool_reserve._remote and records cost
        seen_calls = []

        def fake_remote_ok(host, args, timeout, stream_err=False):
            seen_calls.append((host, args, timeout))
            return 0, {"new": 3000, "cached": 9000, "output": 400, "calls": 2, "minutes": 4.0, "account": "google-b"}, ""

        with patch.object(pool_reserve, "_remote", side_effect=fake_remote_ok):
            rc, out = self.record("four", "lead", "--subject", "remote", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "remote ok")
        self.assertEqual(rc, 0, out)
        self.assertIn("on host-b", out)
        self.assertEqual(seen_calls[0][0], "host-b")
        self.assertEqual(seen_calls[0][1], [
            "capability", "cost", "--shoal", "four", "--subject", "remote",
            "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z", "--json",
        ])

        # Timeout leaves record without cost and explains why
        with patch.object(pool_reserve, "_remote", return_value=(2, None, "Command timed out after 20 seconds")):
            rc, out = self.record("four", "lead", "--subject", "remote", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "timeout")
        self.assertEqual(rc, 0, out)
        self.assertIn("did not answer", out)

        # Older peer without `cost` subcommand leaves record without cost and explains why
        with patch.object(pool_reserve, "_remote",
                          return_value=(2, None, "error: argument capability_cmd: invalid choice: 'cost'")):
            rc, out = self.record("four", "lead", "--subject", "remote", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "old peer")
        self.assertEqual(rc, 0, out)
        self.assertIn("older shoal", out)

        # Peer reports no calls
        with patch.object(pool_reserve, "_remote", return_value=(0, {"calls": 0, "account": "google-b"}, "")):
            rc, out = self.record("four", "lead", "--subject", "remote", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "empty peer")
        self.assertEqual(rc, 0, out)
        self.assertIn("no measured calls", out)

        # Also test real route quoting/command construction via SHOAL_SSH stub (no real ssh)
        cfg_file = Path(self.root) / "routes.toml"
        cfg_file.write_text('[hosts.host-b]\nssh = "u@host-b"\nresolve = "dns"\n')
        stub = Path(self.root) / "ssh-stub"
        stub.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"new":100,"cached":200,"output":30,"calls":1,"minutes":1.0,"account":"google-stub"}\'\n')
        stub.chmod(0o755)
        with patch.dict(os.environ, {"SHOAL_CONFIG": str(cfg_file), "SHOAL_SSH": str(stub)}):
            rc, out = self.record("four", "lead", "--subject", "remote", "--task", "review", "--result", "clean",
                                  "--since", "2026-12-01T09:59:00Z", "--until", "2026-12-01T10:10:00Z",
                                  "--note", "via stub")
        self.assertEqual(rc, 0, out)
        self.assertIn("100 new, 200 cached, 30 out", out)

        evs = self.events("four")
        self.assertEqual(len(evs), 5)
        self.assertEqual(evs[0]["cost"]["account"], "google-b")
        self.assertNotIn("cost", evs[1])
        self.assertNotIn("cost", evs[2])
        self.assertNotIn("cost", evs[3])
        self.assertEqual(evs[4]["cost"]["account"], "google-stub")


if __name__ == "__main__":
    unittest.main()
