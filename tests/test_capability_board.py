#!/usr/bin/env python3
"""Tests for the user-level rolling capability board (shoal/capability_board.py).

Synthetic throughout: temporary ledger repositories, fake bare git remotes, synthetic specs, no network."""

import selftest_env  # noqa: F401
import argparse
import atexit
import contextlib
import datetime as dt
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
SCRATCH = tempfile.mkdtemp(prefix="shoal-capboard-")
atexit.register(shutil.rmtree, SCRATCH, True)
os.environ["SHOAL_DATA_ROOT"] = os.path.join(SCRATCH, "data")
os.environ["SHOAL_SERVER"] = "host-a"
os.environ["SHOAL_CONFIG"] = os.path.join(SCRATCH, "host.toml")
os.environ.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                  GIT_CONFIG_GLOBAL=os.devnull)
for k in ("SHOAL_SLUG", "SHOAL_SPEC", "CLAUDE_CODE_SESSION_ID", "SHOAL_SELF_SESSION", "CLAUDE_JOB_DIR"):
    os.environ.pop(k, None)

import capability as cap  # noqa: E402
import capability_board as cb  # noqa: E402
from layout import spec_path  # noqa: E402
from ledger import git as lgit  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402


def parser():
    ap = argparse.ArgumentParser(prog="shoal")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cap.add_parsers(sub)
    return ap


def run_cli(*argv):
    a = parser().parse_args(list(argv))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = a.func(a)
    return rc, out.getvalue()


def make_repo_with_remote(base_dir: str) -> tuple[str, str]:
    remote = os.path.join(base_dir, "remote.git")
    clone = os.path.join(base_dir, "clone")
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", remote], check=True)
    subprocess.run(["git", "clone", "-q", remote, clone], check=True)
    subprocess.run(["git", "-C", clone, "checkout", "-q", "-b", "main"], check=True)
    readme = os.path.join(clone, "README.md")
    with open(readme, "w") as fh:
        fh.write("synthetic ledger\n")
    subprocess.run(["git", "-C", clone, "add", "--", "README.md"], check=True)
    subprocess.run(["git", "-C", clone, "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", clone, "push", "-q", "-u", "origin", "main"], check=True)
    return remote, clone


def make_spec(root: str, sid: str, roles: list[Role]) -> tuple[ShoalSpec, str]:
    spec = ShoalSpec(sid=sid, dir=root, roles=roles, ledger={"repo": "example.invalid/l.git", "dir": root})
    sp = spec_path(root, sid)
    spec.save(sp)
    os.makedirs(os.path.join(os.path.dirname(sp), "ledger"), exist_ok=True)
    return spec, sp


class CapabilityBoardTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.remote, self.root = make_repo_with_remote(self.base)
        self.roles = [
            Role(slug="rater", ecosystem="claude", title="rater", doc="/x/r.md", fill="assigned",
                 model="model-a", effort="high", session="sess-rater"),
            Role(slug="worker", ecosystem="codex", title="worker", doc="/x/w.md", fill="assigned",
                 model="model-b", effort="medium", session="sess-worker"),
            Role(slug="gemini", ecosystem="google", title="gemini", doc="/x/g.md", fill="assigned",
                 model="gemini-alpha-high", effort="high", session="sess-gemini"),
            Role(slug="alt-effort", ecosystem="claude", title="alt", doc="/x/a.md", fill="assigned",
                 model="model-a", effort="low", session="sess-alt"),
        ]
        self.spec, self.sp = make_spec(self.root, "g1", self.roles)

    def test_off_by_default_refuses_rate_and_board_says_disabled(self):
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "worker", "--task", "build", "--result", "clean", "--note", "ok",
                          "--by", "user", "--no-sync")
        self.assertEqual(rc, 1, out)
        self.assertIn("disabled", out.lower())
        self.assertIn("enable", out.lower())
        self.assertFalse(os.path.exists(os.path.join(self.root, cb.MODELS_REL)))
        rc, out = run_cli("capability", "status", "--ledger-dir", self.root, "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)
        rc, out = run_cli("capability", "board", "--ledger-dir", self.root, "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)
        rc, out = run_cli("capability", "board", "--ledger-dir", self.root, "--no-sync", "--json")
        self.assertEqual(rc, 0, out)
        self.assertFalse(json.loads(out)["enabled"])
        rc, out = run_cli("capability", "disable", "--ledger-dir", self.root, "--no-sync")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)

    def test_enable_rate_by_rater_non_rater_refused_self_refused_and_disable(self):
        rc, out = run_cli("capability", "enable", "--ledger-dir", self.root,
                          "--raters", "model-a@high,gemini-alpha-high@high",
                          "--per-provider", "3", "--window", "10", "--max-age-days", "30")
        self.assertEqual(rc, 0, out)
        self.assertIn("enabled", out)
        # settings persisted at top of ledger repo and pushed to bare remote
        shown = subprocess.run(["git", "-C", self.remote, "show", f"main:{cb.MODELS_REL}"],
                               capture_output=True, text=True, check=True)
        remote_doc = json.loads(shown.stdout)
        self.assertTrue(remote_doc["enabled"])
        self.assertEqual(remote_doc["settings"]["raters"], ["model-a@high", "gemini-alpha-high"])

        # rater role rates worker (model/effort/provider come from subject's spec)
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "worker", "--task", "build", "--result", "clean", "--note", "passed",
                          "--by", "rater")
        self.assertEqual(rc, 0, out)
        self.assertIn("codex model-b@medium build clean", out)

        # google rater with redundant effort suffix matches normalized rater list
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "worker", "--task", "review", "--result", "fault", "--note", "missed bug",
                          "--by", "gemini")
        self.assertEqual(rc, 0, out)

        # user and operator seat ext:<label> may rate
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "gemini", "--task", "census", "--result", "clean", "--note", "good",
                          "--by", "user")
        self.assertEqual(rc, 0, out)
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "rater", "--task", "review", "--result", "clean", "--note", "ok",
                          "--by", "ext:ops-seat")
        self.assertEqual(rc, 0, out)

        # non-rater role refused
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "rater", "--task", "build", "--result", "clean", "--note", "nope",
                          "--by", "worker")
        self.assertEqual(rc, 1, out)
        self.assertIn("not a rater model", out)

        # same model with different effort refused
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "worker", "--task", "build", "--result", "clean", "--note", "wrong effort",
                          "--by", "alt-effort")
        self.assertEqual(rc, 1, out)
        self.assertIn("not a rater model", out)

        # self-rating refused (even for a rater role)
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "rater", "--task", "build", "--result", "clean", "--note", "self",
                          "--by", "rater")
        self.assertEqual(rc, 1, out)
        self.assertIn("own work", out)

        # session detection prevents spoofing --by user from a non-rater session
        with patch.dict(os.environ, {"SHOAL_SELF_SESSION": "sess-worker"}):
            rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                              "--subject", "rater", "--task", "build", "--result", "clean", "--note", "spoof",
                              "--by", "user", "--no-sync")
            self.assertEqual(rc, 1, out)
            self.assertIn("not a rater model", out)

        # disable stops further ratings while keeping stored data
        rc, out = run_cli("capability", "disable", "--ledger-dir", self.root)
        self.assertEqual(rc, 0, out)
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "worker", "--task", "build", "--result", "clean", "--by", "user")
        self.assertEqual(rc, 1, out)
        self.assertIn("disabled", out.lower())
        rc, out = run_cli("capability", "status", "--ledger-dir", self.root, "--json", "--no-sync")
        d = json.loads(out)
        self.assertFalse(d["enabled"])
        self.assertEqual(d["providers"], 3)
        self.assertEqual(d["models"], 3)

    def test_window_max_age_and_per_provider_pruning(self):
        now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)

        def rec(days_ago: int, result: str, kind: str = "build"):
            ts = (now - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"ts": ts, "result": result, "kind": kind, "group": "g1", "subject": "s", "by": "user", "note": ""}

        models = {
            "codex": {
                "m-newest@high": {"last_ts": "", "kinds": {"build": [rec(1, "clean"), rec(0, "fault"), rec(0, "clean")]}},
                "m-mid@high": {"last_ts": "", "kinds": {"build": [rec(5, "clean")]}},
                "m-old-kept@low": {"last_ts": "", "kinds": {"build": [rec(10, "clean")]}},
                "m-evicted@low": {"last_ts": "", "kinds": {"build": [rec(12, "clean")]}},
                "m-expired@high": {"last_ts": "", "kinds": {"build": [rec(40, "clean")]}},
            },
            "claude": {
                "c-only-old@high": {"last_ts": "", "kinds": {"review": [rec(31, "clean", "review")]}},
            },
        }
        pruned = cb.prune_models(models, window=2, max_age_days=30, per_provider=3, now=now)
        # claude dropped entirely because only model was > 30d old
        self.assertNotIn("claude", pruned)
        # codex kept 3 most recent non-expired models
        self.assertEqual(list(pruned["codex"].keys()), ["m-newest@high", "m-mid@high", "m-old-kept@low"])
        # window=2 kept last 2 results for m-newest@high build
        kept_build = pruned["codex"]["m-newest@high"]["kinds"]["build"]
        self.assertEqual([r["result"] for r in kept_build], ["fault", "clean"])

        # verify board output orders newest first and formats clean/n + date
        doc = {
            "v": 1,
            "enabled": True,
            "settings": {"raters": ["model-a@high"], "per_provider": 3, "window": 2, "max_age_days": 30},
            "models": models,
        }
        text = cb.format_board(doc, now=now)
        self.assertIn("[codex]", text)
        self.assertNotIn("[claude]", text)
        self.assertIn("1/2", text)
        self.assertIn("2026-12-20", text)
        self.assertLess(text.index("m-newest@high"), text.index("m-mid@high"))
        self.assertLess(text.index("m-mid@high"), text.index("m-old-kept@low"))
        self.assertNotIn("m-evicted@low", text)
        self.assertNotIn("m-expired@high", text)

    def test_multi_host_conflict_retry_keeps_both_ratings(self):
        clone2 = os.path.join(self.base, "clone2")
        subprocess.run(["git", "clone", "-q", self.remote, clone2], check=True)
        rc, out = run_cli("capability", "enable", "--ledger-dir", self.root, "--raters", "model-a@high")
        self.assertEqual(rc, 0, out)
        lgit(clone2, "pull", "--quiet", "origin", "main")

        # Simulate clone2 pushing right after clone1 pulls, forcing clone1's first push to be rejected
        injected = {"done": False}
        orig_push = cb._is_git_repo
        from ledger import git as real_git

        def racing_git(root, *args, **kwargs):
            if (not injected["done"] and root == self.root and args[:1] == ("push",)):
                injected["done"] = True
                # Push a competing rating from clone2 to the bare remote
                p2 = os.path.join(clone2, cb.MODELS_REL)
                with open(p2) as fh:
                    d2 = json.load(fh)
                d2.setdefault("models", {}).setdefault("google", {})["gemini-alpha-high"] = {
                    "last_ts": "2026-12-20T12:00:00Z",
                    "kinds": {"census": [{"ts": "2026-12-20T12:00:00Z", "result": "clean", "kind": "census",
                                          "group": "g1", "subject": "gemini", "by": "user", "note": "from-host-b"}]},
                }
                with open(p2, "w") as fh:
                    json.dump(d2, fh, indent=2)
                    fh.write("\n")
                real_git(clone2, "add", "--", cb.MODELS_REL)
                real_git(clone2, "commit", "--quiet", "-m", "host-b rating")
                real_git(clone2, "push", "--quiet", "origin", "main")
            return real_git(root, *args, **kwargs)

        with patch("ledger.git", side_effect=racing_git):
            rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                              "--subject", "worker", "--task", "build", "--result", "clean", "--note", "from-host-a",
                              "--by", "rater")
        self.assertEqual(rc, 0, out)
        self.assertTrue(injected["done"], "conflict race was triggered")
        shown = subprocess.run(["git", "-C", self.remote, "show", f"main:{cb.MODELS_REL}"],
                               capture_output=True, text=True, check=True)
        final = json.loads(shown.stdout)
        self.assertIn("google", final["models"])
        self.assertIn("codex", final["models"])
        self.assertEqual(final["models"]["google"]["gemini-alpha-high"]["kinds"]["census"][0]["note"], "from-host-b")
        self.assertEqual(final["models"]["codex"]["model-b@medium"]["kinds"]["build"][0]["note"], "from-host-a")
        self.assertIs(cb._is_git_repo, orig_push)


class MessagingReportAndNotesTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.remote, self.root = make_repo_with_remote(self.base)
        self.roles = [
            Role(slug="lead", ecosystem="claude", title="lead", doc="/x/l.md", fill="assigned",
                 model="model-a", effort="high", session="sess-lead"),
            Role(slug="coder", ecosystem="codex", title="coder", doc="/x/c.md", fill="assigned",
                 model="model-b", effort="medium", session="sess-coder"),
            Role(slug="reader", ecosystem="google", title="reader", doc="/x/r.md", fill="assigned",
                 model="gemini-alpha-high", effort="high", session="sess-reader"),
        ]
        self.spec, self.sp = make_spec(self.root, "g1", self.roles)

    def _write_events(self, sid: str, events_by_writer: dict[str, list[dict]]):
        ldir = os.path.join(self.root, "shoals", sid, "ledger")
        os.makedirs(ldir, exist_ok=True)
        for writer, evs in events_by_writer.items():
            path = os.path.join(ldir, f"{writer}.jsonl")
            with open(path, "w") as fh:
                for ev in evs:
                    fh.write(json.dumps(ev) + "\n")

    def test_messaging_report_p50_unanswered_and_stalled_peer_wait(self):
        now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)

        def ts(hours_ago: float) -> str:
            return (now - dt.timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # claude->codex requests:
        #   r1: answered via --re in 10 min
        #   r2: answered via addressee's next write (queue) in 30 min
        #   r3: answered via --re in 50 min
        #   => sorted [10, 30, 50], p50 = 30.0, p90 = 46.0
        #   r4: sent 4h ago, unanswered -> counted as unanswered after 3h
        # Peer waits:
        #   lead waits on coder for 4h (from 6h ago to 2h ago):
        #     - 6h ago to 4h ago (2h): coder is active (working) -> NOT stalled
        #     - 4h ago to 2h ago (2h): coder is idle -> STALLED
        #   reader waits on coder for 1h (from 5h ago to 4h ago):
        #     - coder is active -> NOT stalled
        #   lead waits on job:fit for 2h (from 2h ago to 0h ago):
        #     - own run target -> NOT counted as peer wait
        self._write_events("g1", {
            "lead": [
                {"id": "r1", "ts": ts(10.0), "by": "lead", "type": "msg", "to": "coder", "kind": "request", "text": "a"},
                {"id": "r2", "ts": ts(9.0), "by": "lead", "type": "msg", "to": "coder", "kind": "request", "text": "b"},
                {"id": "r3", "ts": ts(8.0), "by": "lead", "type": "msg", "to": "coder", "kind": "request", "text": "c"},
                {"id": "r4", "ts": ts(4.0), "by": "lead", "type": "msg", "to": "coder", "kind": "request", "text": "d"},
                {"id": "s1", "ts": ts(6.0), "by": "lead", "type": "state", "state": "waiting", "holder": "coder", "blocked_on": "coder"},
                {"id": "s2", "ts": ts(2.0), "by": "lead", "type": "state", "state": "waiting", "holder": "ci", "target": "job:fit"},
            ],
            "coder": [
                {"id": "a1", "ts": ts(10.0 - 10 / 60), "by": "coder", "type": "msg", "to": "lead", "re": "r1", "text": "ok"},
                {"id": "q2", "ts": ts(9.0 - 30 / 60), "by": "coder", "type": "queue", "version": 1, "active": "x"},
                {"id": "a3", "ts": ts(8.0 - 50 / 60), "by": "coder", "type": "msg", "to": "lead", "re": "r3", "text": "ok"},
                {"id": "c1", "ts": ts(6.0), "by": "coder", "type": "state", "state": "active"},
                {"id": "c2", "ts": ts(4.0), "by": "coder", "type": "state", "state": "idle"},
            ],
            "reader": [
                {"id": "rs1", "ts": ts(5.0), "by": "reader", "type": "state", "state": "waiting", "holder": "coder"},
                {"id": "rs2", "ts": ts(4.0), "by": "reader", "type": "state", "state": "active"},
            ],
        })
        rep = cb.messaging_report(self.root, sid="g1", pinned={"g1": self.spec}, hours=72, now=now)
        self.assertEqual(rep["requests"], 4)
        self.assertEqual(rep["answered"], 3)
        self.assertEqual(rep["unanswered_count"], 1)
        self.assertEqual(rep["unanswered"][0]["id"], "r4")
        pair = rep["pairs"]["claude->codex"]
        self.assertEqual((pair["count"], pair["answered"]), (4, 3))
        self.assertAlmostEqual(pair["p50_min"], 30.0, places=1)
        self.assertAlmostEqual(pair["p90_min"], 46.0, places=1)
        self.assertAlmostEqual(rep["wait_hours"]["lead"], 4.0, places=2)
        self.assertAlmostEqual(rep["wait_hours"]["reader"], 1.0, places=2)
        self.assertAlmostEqual(rep["total_wait_hours"], 5.0, places=2)
        self.assertAlmostEqual(rep["stalled_wait_hours"], 2.0, places=2)

        # 3-line summary for daily spend note
        summary = cb.format_messaging_summary(rep)
        self.assertEqual(len(summary.splitlines()), 3)
        self.assertIn("1 unanswered >3h", summary)
        self.assertIn("claude->codex", summary)
        self.assertIn("2.0h", summary)

    def test_save_keeps_last_14_and_note_keeps_last_50(self):
        # Pre-seed 15 messaging saves via save_messaging_summary -> keeps 14
        now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
        for i in range(15):
            rep = cb.messaging_report(self.root, sid="g1", pinned={"g1": self.spec}, hours=72,
                                      now=now + dt.timedelta(minutes=i))
            cb.save_messaging_summary(self.root, rep, sync=False)
        sdoc = cb.read_shoal(self.root)
        self.assertEqual(len(sdoc["messaging"]), 14)
        self.assertEqual(sdoc["messaging"][0]["ts"], (now + dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(sdoc["messaging"][-1]["ts"], (now + dt.timedelta(minutes=14)).strftime("%Y-%m-%dT%H:%M:%SZ"))

        # Notes require enabled board and authorized writer; keep last 50
        rc, out = run_cli("capability", "note", "--ledger-dir", self.root, "--area", "wake",
                          "--result", "fault", "--note", "early", "--by", "user", "--no-sync")
        self.assertEqual(rc, 1, out)
        self.assertIn("disabled", out.lower())

        rc, out = run_cli("capability", "enable", "--ledger-dir", self.root, "--raters", "model-a@high", "--no-sync")
        self.assertEqual(rc, 0, out)
        # Non-rater role refused
        rc, out = run_cli("capability", "note", "--ledger-dir", self.root, "--shoal", "g1", "--spec", self.sp,
                          "--area", "wake", "--result", "fault", "--note", "nope", "--by", "coder", "--no-sync")
        self.assertEqual(rc, 1, out)
        self.assertIn("not a rater model", out)
        # Rater role, user, and ext:<label> allowed; cap at 50
        for i in range(52):
            who = "lead" if i % 3 == 0 else ("ext:ops" if i % 3 == 1 else "user")
            extra = ["--shoal", "g1", "--spec", self.sp] if who == "lead" else []
            rc, out = run_cli("capability", "note", "--ledger-dir", self.root, *extra,
                              "--area", "wake", "--result", "fault" if i % 2 else "good",
                              "--note", f"obs-{i}", "--by", who, "--no-sync")
            self.assertEqual(rc, 0, out)
        sdoc = cb.read_shoal(self.root)
        self.assertEqual(len(sdoc["notes"]), 50)
        self.assertEqual(sdoc["notes"][0]["note"], "obs-2")
        self.assertEqual(sdoc["notes"][-1]["note"], "obs-51")

        # Also test `shoal report messaging` CLI dispatch
        import cli
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            rc = cli.main(["report", "messaging", "--shoal", "g1", "--spec", self.sp,
                           "--ledger-dir", self.root, "--hours", "72", "--json", "--save", "--no-sync"])
        self.assertEqual(rc, 0, out_buf.getvalue())
        self.assertEqual(json.loads(out_buf.getvalue())["scope"], "g1")
        self.assertEqual(len(cb.read_shoal(self.root)["messaging"]), 14)


class BriefAndSpendNoteTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.remote, self.root = make_repo_with_remote(self.base)
        self.rater = Role(slug="rater", ecosystem="claude", title="rater", doc="/x/r.md", fill="assigned",
                          model="model-a", effort="high", session="sess-rater")
        self.worker = Role(slug="worker", ecosystem="codex", title="worker", doc="/x/w.md", fill="assigned",
                           model="model-b", effort="medium", session="sess-worker")
        self.spec, self.sp = make_spec(self.root, "g1", [self.rater, self.worker])

    def test_brief_line_only_for_rater_role_when_enabled(self):
        import briefs
        # Disabled: neither role gets the line
        self.assertNotIn("capability rate", briefs.brief_for(self.rater, self.spec))
        self.assertNotIn("capability rate", briefs.brief_for(self.worker, self.spec))

        # Enabled: only rater role gets the single short line
        rc, out = run_cli("capability", "enable", "--ledger-dir", self.root, "--raters", "model-a@high", "--no-sync")
        self.assertEqual(rc, 0, out)
        rb = briefs.brief_for(self.rater, self.spec)
        wb = briefs.brief_for(self.worker, self.spec)
        self.assertIn("capability rate", rb)
        self.assertIn("capability note", rb)
        self.assertNotIn("capability rate", wb)
        self.assertNotIn("capability note", wb)
        # Verify it is a single line
        cap_lines = [ln for ln in rb.splitlines() if ln.startswith("CAPABILITY:")]
        self.assertEqual(len(cap_lines), 1)

    def test_spend_check_appends_board_and_messaging_summary_and_saves(self):
        import config
        import context_cost
        import health
        from ledger import Ledger, View

        day = dt.date(2026, 12, 19)
        led = Ledger("g1", root=self.root, sync=False)
        led.init()
        # Enable board and record one rating
        rc, out = run_cli("capability", "enable", "--ledger-dir", self.root, "--raters", "model-a@high", "--no-sync")
        self.assertEqual(rc, 0, out)
        rc, out = run_cli("capability", "rate", "--shoal", "g1", "--spec", self.sp, "--ledger-dir", self.root,
                          "--subject", "worker", "--task", "build", "--result", "clean", "--by", "rater", "--no-sync")
        self.assertEqual(rc, 0, out)

        # Create a synthetic spend snapshot triggering an alert
        data_root = os.path.join(self.base, "dr")
        with (patch.object(config, "data_root", return_value=data_root),
              patch.object(context_cost, "specs", return_value={"g1": self.spec}),
              patch.object(config, "server", return_value="host-a"),
              patch.object(config, "operator_seats", return_value=["ops"])):
            for offset, spend in ((3, 100_000), (2, 100_000), (1, 100_000), (0, 250_000)):
                d = day - dt.timedelta(days=offset)
                by_tool = dict.fromkeys((label for label, *_ in context_cost.TOOL_CLASSES), 0)
                by_tool.update({"other": 0.9, "shoal next": 0.1})
                row = {"id": self.worker.session, "name": "worker@g1", "kind": "role", "calls": 10,
                       "active_hours": 2, "cost_eq_m": 0.1, "shoal": "g1", "slug": "worker",
                       "spend_tokens": spend, "by_tool": by_tool, "first_ctx_k": 20, "one_tool_share": 0.5}
                p = Path(context_cost.snapshot_path(d))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({"v": 3, "host": "host-a", "sessions": [row]}))
            res = health.spend_check(self.spec, led, View(led, self.spec), day)
        self.assertIn("ops", res)
        notes = [e for e in led.events(reload=True) if e.get("spend_day") == day.isoformat()]
        self.assertEqual(len(notes), 1)
        text = notes[0]["text"]
        self.assertIn("Spend check for host-a", text)
        self.assertIn("capability board", text)
        self.assertIn("model-b@medium", text)
        self.assertIn("Messaging (last 72h", text)
        self.assertIn("Latency p50/p90:", text)
        self.assertIn("Peer waits:", text)
        sdoc = cb.read_shoal(self.root)
        self.assertEqual(len(sdoc["messaging"]), 1)


if __name__ == "__main__":
    unittest.main()
