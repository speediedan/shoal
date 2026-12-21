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


if __name__ == "__main__":
    unittest.main()
