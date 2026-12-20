#!/usr/bin/env python3
"""Staged retirement (retirement.py, retire_host.py) through the real CLI on two fake hosts: each has its own clone of the
ledger, units, scratch state and data. `ssh`, `systemctl` and the board are fakes, `move-role` is the real command; nothing
outside the scratch directory is touched."""
from __future__ import annotations

import selftest_env  # noqa: F401
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

try:
    import tomllib  # noqa: F401
    TOML = ""
except ImportError:  # Python 3.10: tomli may sit in the user's site directory, which a fake HOME hides
    import tomli
    TOML = str(Path(tomli.__file__).resolve().parents[1])

SOURCE = Path(__file__).resolve().parents[1] / "shoal"
SESSION = "abcdef01-0000-4000-8000-000000000000"

DRIVER = '''import json, os, sys
sys.path.insert(0, SOURCE)
import cli, move_role as mover, retire_hooks, retirement, sources
T = os.environ["RT_DIR"]

def log(*words):
    with open(os.path.join(T, "calls"), "a") as fh:
        fh.write(" ".join(map(str, words)) + "\\n")

def point(name):
    """Each place between an action and its record kills the run once, when the test asks for it."""
    log("point", name)
    p = os.path.join(T, "killed")
    if os.path.exists(p) and name not in open(p).read().splitlines():
        with open(p, "a") as fh:
            fh.write(name + "\\n")
        os._exit(137)

real_move = retirement.move_role
def move_role(src, to, slugs, dry_run=False):
    if not dry_run:
        log("move", src, to, *slugs)
    return 1 if os.path.exists(os.path.join(T, "move-fails")) else real_move(src, to, slugs, dry_run)

def step(name, slug):
    if os.environ.get("RT_CUT") == name:  # `move-role` itself dies before this step
        os._exit(137)
mover.step = step

finish = retire_hooks.Operation.finish
def hooked(op):
    point("before-hook:" + op.target.role)
    rc = finish(op)
    point("after-hook:" + op.target.role)
    return rc

retire_hooks.Operation.finish = hooked
retirement.point, retirement.move_role = point, move_role
retirement.final_report = lambda run: "reports/final.md"
retirement.DISTILL_POLL_S = 0.05
sources.close_board = lambda owner, number: log("close-board", f"{owner}/{number}")
sys.exit(cli.main(sys.argv[1:]))
'''

SSH = '''import os, shlex, subprocess, sys
T = os.environ["RT_DIR"]
if os.path.exists(T + "/host-b-down"): sys.exit(255)
if sys.argv[-1] == "true": sys.exit(0)
argv = shlex.split(shlex.split(sys.argv[-1])[-1])
def point_at(name):
    os.symlink(T + "/" + name, T + "/ledger.new"); os.replace(T + "/ledger.new", T + "/ledger")
env = dict(os.environ, HOME=T + "/home-b", SHOAL_SERVER="host-b", SHOAL_CONFIG=T + "/host-b.toml", SHOAL_STATE_ROOT=T + "/state-b",
           SHOAL_DATA_ROOT=T + "/data-b", SHOAL_RUNTIME_DIR=T + "/run-b", XDG_CONFIG_HOME=T + "/xdg-b")
point_at("clone-b")
try: rc = subprocess.run(argv, env=env).returncode
finally: point_at("clone-a")
sys.exit(rc)
'''

SYSTEMCTL = '''import fnmatch, os, sys
a = [x for x in sys.argv[1:] if x != "--user"]
with open(os.environ["RT_DIR"] + "/calls", "a") as fh: fh.write("systemctl " + os.environ["SHOAL_SERVER"] + " " + " ".join(a) + "\\n")
if a[0] == "list-units":
    p = os.path.expanduser("~/running")
    for u in (open(p).read().split() if os.path.exists(p) else []):
        if fnmatch.fnmatch(u, a[-1]): print(u, "loaded active running x")
'''

HOOK = '''import os, subprocess
d = os.path.relpath(os.environ["SHOAL_ROLE_DIR"])
if os.path.isdir(d):
    os.makedirs("archive", exist_ok=True)
    subprocess.run(["git", "mv", d, "archive/" + d], check=True)
    subprocess.run(["git", "commit", "-qm", "archive " + d], check=True)
'''


class Fixture(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-retire-plan-")
        self.addCleanup(self.tmp.cleanup)
        self.root = T = Path(self.tmp.name).resolve()
        self.sid = "ret-" + uuid.uuid4().hex[:10]
        self.other = self.sid + "-next"  # a live shoal whose id starts with the retiring one's: nothing of it may go
        self.repo = T / "repo"
        for d in ("home-a", "home-b", "bin", "state-a", "state-b", "data-a", "data-b"):
            (T / d).mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SHOAL_")}
        self.env.update(RT_DIR=str(T), HOME=str(T / "home-a"), PATH=f"{T / 'bin'}:{os.environ['PATH']}",
                        SHOAL_CONFIG=str(T / "host-a.toml"), SHOAL_LEDGER_DIR=str(T / "ledger"), SHOAL_DATA_ROOT=str(T / "data-a"),
                        SHOAL_STATE_ROOT=str(T / "state-a"), SHOAL_SERVER="host-a", SHOAL_RUNTIME_DIR=str(T / "run-a"),
                        SHOAL_ROUTE_CACHE=str(T / "routes"), SHOAL_SSH=str(T / "ssh"), XDG_CONFIG_HOME=str(T / "xdg"),
                        CLAUDE_CONFIG_DIR=str(T / "claude"), CLAUDE_JOB_DIR="", CLAUDE_CODE_SESSION_ID="",
                        SHOAL_FAKE_SESSIONS='{"claude": [], "opencode": {}}', SHOAL_WORKTREE_ROOT=str(T / "pool"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="tester",
                        GIT_COMMITTER_NAME="tester", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_EMAIL="t@example.invalid")
        if TOML:
            self.env["PYTHONPATH"] = TOML
        self.driver = T / "driver.py"
        self.driver.write_text(DRIVER.replace("SOURCE", repr(str(SOURCE))))
        self.script("ssh", SSH)
        self.script("bin/systemctl", SYSTEMCTL)
        (T / "host-a.toml").write_text(
            f'[lifecycle]\ntrusted_repos = ["{self.repo}"]\n[accounts]\npin = ["lane"]\n[hosts.host-b]\nssh = "u@host-b"\n'
            f'resolve = "dns"\ncli = "{sys.executable} {self.driver}"\n')
        (T / "host-b.toml").write_text(f'[lifecycle]\ntrusted_repos = ["{self.repo}"]\n')
        self.git(T, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.git(T, "init", "-q", "-b", "main", "clone-a")
        a = T / "clone-a"
        (a / ".gitignore").write_text(".shoal-lock\n*.tmp\n")
        self.git(a, "add", "-A")
        self.git(a, "commit", "-qm", "start")
        self.git(a, "remote", "add", "origin", str(T / "origin.git"))
        self.git(a, "push", "-q", "-u", "origin", "main")
        (T / "ledger").symlink_to(a)
        self.docs()

    def docs(self):
        for name in ("repo", "notes"):
            self.git(self.root, "init", "-q", "-b", "main", name)
        for path in ("repo/lane/plan.md", "repo/far/plan.md", "repo/mover/plan.md", "notes/loose/plan.md"):
            p = self.root / path
            p.parent.mkdir(parents=True)
            p.write_text("# Plan\n")
        self.script("repo/hook.py", HOOK)
        (self.repo / ".shoal").mkdir()
        (self.repo / ".shoal/lifecycle.toml").write_text('[hooks]\non_retire = "./hook.py"\n')
        for name in ("repo", "notes"):
            self.git(self.root / name, "add", "-A")
            self.git(self.root / name, "commit", "-qm", "docs")

    def script(self, path, text):
        p = self.root / path
        p.write_text(f"#!{sys.executable}\n{text}")
        p.chmod(0o755)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], env=self.env, capture_output=True, text=True, check=True).stdout

    def role(self, slug, server="", repo="repo", **kw):
        return dict({"slug": slug, "title": slug, "ecosystem": "claude", "session": "", "fill": "assigned", "server": server,
                     "doc": str(self.root / repo / slug / "plan.md")}, **kw)

    def path(self, sid=""):
        return self.root / "ledger/shoals" / (sid or self.sid) / "shoal.json"

    def spec(self, sid=""):
        return dict({"retired_utc": ""}, **json.loads(self.path(sid).read_text()))

    def make(self, sid, roles, **kw):
        p = self.path(sid)
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps(dict({"shoal": sid, "dir": str(self.repo), "home": "host-a", "incarnation": 0, "roles": roles,
                                      "ledger": {"dir": str(self.root / "ledger"), "repo": str(self.root / "origin.git")},
                                      "generations": [{"gen": "r1", "incarnation": 0, "started_utc": "2026-01-01T00:00:00Z",
                                                       "ended_utc": "", "sessions": {}, "seqs": {}}]}, **kw)))
        self.push("spec")
        (p.parent / "ledger").mkdir(exist_ok=True)
        (p.parent / "ledger/.gitkeep").touch()
        self.push("ledger")

    def push(self, note):
        led = self.root / "ledger"
        self.git(led, "add", "-A")
        self.git(led, "commit", "--allow-empty", "-qm", note)
        self.git(led, "push", "-q")

    def call(self, *args, expect=0, env=None):
        r = subprocess.run([sys.executable, str(self.driver), *map(str, args)], cwd=self.root, env=dict(self.env, **(env or {})),
                           capture_output=True, text=True, timeout=180)
        out = r.stdout + r.stderr
        if expect is not None:
            self.assertEqual(r.returncode, expect, out)
        self.rc = r.returncode
        return out

    def calls(self, word):
        p = self.root / "calls"
        return [ln for ln in (p.read_text().splitlines() if p.exists() else []) if ln.startswith(word + " ")]

    def events(self, sid="", **want):
        d = self.path(sid).parent / "ledger"
        evs = [json.loads(ln) for f in sorted(d.glob("*.jsonl")) for ln in f.read_text().splitlines()]
        return [e for e in evs if all(e.get(k) == v for k, v in want.items())]

    def put(self, path, text="x", age=0):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def world(self, **kw):
        """Four roles on two hosts with claims, offers, a freeze, units, watchers, scratch state and data."""
        sid, T = self.sid, self.root
        self.make(self.other, [self.role("resident")], sources=[{"kind": "github-project", "owner": "o", "number": 2}])
        self.make(sid, [self.role("lane"), self.role("far", "host-b"), self.role("mover", "host-b"), self.role("loose", repo="notes")],
                  sources=[{"kind": "github-project", "owner": "o", "number": 3}], **kw)
        self.git(T, "clone", "-q", "origin.git", "clone-b")
        say = lambda *a: self.call(*a)  # noqa: E731
        say("offer", "--shoal", sid, "--to", "lane", "--item", "app#1:fix", "--by", "user")
        time.sleep(1.1)  # events of one second fold by writer, and a claim must follow its offer
        say("claim", "--shoal", sid, "--slug", "lane", "--item", "app#1:fix")
        led = self.path().parent / "ledger"
        with (led / "lane.jsonl").open("a") as fh:
            fh.write(json.dumps({"ts": "2026-01-02T00:00:00Z", "by": "lane", "type": "queue", "id": "q1", "version": 1, "active": None,
                                 "next": ["app#1"]}) + "\n")
        self.push("queue")
        say("offer", "--shoal", sid, "--to", "far", "--item", "app#2:fix", "--by", "user")
        say("offer", "--shoal", sid, "--to", "*", "--item", "app#3:fix", "--by", "user")
        say("freeze", "on", "--shoal", sid, "--spec", self.path(), "--note", "end")
        for h in "ab":
            units = f"home-{h}/.config/systemd/user"
            for s in (sid, self.other):
                self.put(f"{units}/shoal-{s}-health-a.timer")
                self.put(f"{units}/shoal-{s}-health-a.service")
            self.put(f"state-{h}/{sid}/tick-health-a")
            self.put(f"state-{h}/{sid}/hb-lane")
            self.put(f"state-{h}/{sid}/jobs/x.json", "{}")
            self.put(f"state-{h}/{sid}/results.csv", f"mine-{h}")  # a role's own file in the scratch directory
            self.put(f"state-{h}/{self.other}/tick-health-a")
            self.put(f"data-{h}/{sid}/telemetry/events.jsonl")
            self.put(f"data-{h}/{sid}/reports/r.md")
            self.put(f"data-{h}/{sid}/jobs/one.log", "line\n" * 50)
            self.put(f"data-{h}/{sid}/ckpt/model.bin", "x" * 5000)
        self.put("home-a/.config/systemd/user/exporter.service", f"ExecStart=x --spec /l/shoals/{sid}/shoal.json\n")
        self.put("home-a/.config/systemd/user/unrelated.service", f"ExecStart=x --spec /l/shoals/{self.other}/shoal.json\n")
        self.watch("lane")

    def watch(self, slug, sid=""):
        p = self.put("watcher/cli.py", "import time\ntime.sleep(300)\n")
        proc = subprocess.Popen([sys.executable, str(p), "ledger-watch", "--shoal", sid or self.sid, "--slug", slug])

        def end():
            proc.kill()
            proc.wait()
        self.addCleanup(end)
        return proc

    def plan(self, **outcomes):
        """Draft a plan and edit it as the operator would. Keys: role slugs, `board`, `ckpt` (host-b's), `why`."""
        f = self.root / "plan.json"
        self.call("retire", "--plan", "--shoal", self.sid, "--out", f, "--overwrite")
        p = json.loads(f.read_text())
        p["why"] = outcomes.pop("why", "the work is done")
        for b in p["boards"]:
            b["outcome"] = outcomes.get("board", "keep")
        for d in p["data"]:
            if d["path"].endswith("ckpt") and d["host"] == "host-b":
                d["outcome"] = outcomes.get("ckpt", "keep")
        for r in p["roles"]:
            r["outcome"] = outcomes.get(r["slug"], r["outcome"])
        self.save(p)
        return p

    def save(self, plan):
        (self.root / "plan.json").write_text(json.dumps(plan))

    def apply(self, *args, expect=0, env=None):
        return self.call("retire", "--apply", self.root / "plan.json", *args, expect=expect, env=env)

    def assert_retired(self):
        """The end state, whichever way it was reached."""
        T, sid = self.root, self.sid
        self.git(T / "clone-a", "pull", "-q")
        spec = self.spec()
        self.assertTrue(spec["retired_utc"])
        self.assertEqual({r["slug"]: r["parked"].get("ended") for r in spec["roles"]}, {"lane": "archive", "far": "archive", "loose": "drop"})
        self.assertFalse([r for r in spec["roles"] if r["session"]])
        self.assertTrue(all(g["ended_utc"] for g in spec["generations"]))
        self.assertIn("mover", [r["slug"] for r in self.spec(self.other)["roles"]])
        self.assertEqual(len(self.events(event="shoal-retired")), 1)
        self.assertEqual([e["item"] for e in self.events(type="release")], ["app#1"])
        self.assertEqual(sorted(e["item"] for e in self.events(type="withdraw")), ["app#1", "app#2", "app#3"])
        self.assertEqual([e["state"] for e in self.events(mode="freeze")].count("off"), 1)
        for d in ("lane", "far"):
            self.assertFalse((self.repo / d).exists())
            self.assertTrue((self.repo / "archive" / d / "plan.md").exists())
        self.assertTrue((self.repo / "mover/plan.md").exists())
        self.assertTrue((T / "notes/loose/plan.md").exists())
        for h in "ab":
            units = sorted(os.listdir(T / f"home-{h}/.config/systemd/user"))
            self.assertFalse([u for u in units if u.startswith(f"shoal-{sid}-health")], units)
            self.assertEqual(len([u for u in units if u.startswith(f"shoal-{self.other}-")]), 2)
            self.assertFalse((T / f"state-{h}/{sid}").exists())
            self.assertTrue((T / f"state-{h}/{self.other}/tick-health-a").exists())
            data = T / f"data-{h}/{sid}"
            self.assertEqual((data / "state-kept/results.csv").read_text(), f"mine-{h}")
            self.assertTrue((data / "telemetry/events.jsonl").exists() and (data / "reports/r.md").exists())
            self.assertEqual(gzip.open(data / "jobs/one.log.gz", "rt").read(), "line\n" * 50)
        self.assertTrue((T / f"data-a/{sid}/ckpt/model.bin").exists())
        self.assertFalse((T / f"data-b/{sid}/ckpt").exists())
        note = (self.path().parent / "RETIRED.md").read_text()
        for want in ("the work is done", f"**mover** moved to `{self.other}`", "app#1 (claim, lane): given back",
                     "github-project:o/3: closed", "DELETED: `", "reports/final.md", "**loose** ended; its folder stays"):
            self.assertIn(want, note)
        self.assertEqual(self.git(T / "clone-a", "status", "--porcelain"), "")


class Staged(Fixture):
    def test_whole_path_then_over_then_back(self):
        self.world()
        plan = self.plan(mover=f"move:{self.other}", board="close", ckpt="delete")
        by = {r["slug"]: r for r in plan["roles"]}
        self.assertEqual((by["loose"]["hook"], by["loose"]["distill"], by["lane"]["hook"]), ("none", False, "trusted"))
        self.assertEqual({(i["item"], i["kind"], i["role"]) for i in plan["items"]},
                         {("app#1", "claim", "lane"), ("app#2", "offer", "far"), ("app#3", "offer", "*")})
        self.assertEqual({(u["host"], u["unit"]) for u in plan["units"]},
                         {(h, f"shoal-{self.sid}-health-a.{x}") for h in ("host-a", "host-b") for x in ("timer", "service")})
        self.assertEqual([u["unit"] for u in plan["shared_units"]], ["exporter.service"])
        self.assertIn(("host-a", "accounts.pin", "lane"), [(e["host"], e["key"], e["value"]) for e in plan["host_config"]])
        self.assertEqual({(d["kind"], d["outcome"]) for d in plan["data"]}, {("telemetry", "keep"), ("reports", "keep"),
                         ("logs", "compress"), ("bulk", "keep"), ("bulk", "delete")})
        self.assertEqual([(b["board"], b["used_by"]) for b in plan["boards"]], [("github-project:o/3", [])])
        self.assertIn("| lane | host-a | archive |", (self.root / "plan.md").read_text())

        head = self.git(self.root / "clone-a", "rev-parse", "HEAD")
        out = self.apply("--dry-run")
        self.assertIn("[dry-run] CLOSE BOARD github-project:o/3", out)
        self.assertIn(f"[dry-run] DELETE {self.root}/data-b/{self.sid}/ckpt on host-b", out)
        self.assertEqual(head, self.git(self.root / "clone-a", "rev-parse", "HEAD"))
        self.assertFalse(self.calls("move"))
        out = self.apply(expect=1)  # what cannot be undone is confirmed before the first role ends
        self.assertIn("needs --yes-delete", out)
        self.assertIn("needs --yes-close-board", out)
        self.assertFalse((self.path().parent / "retirement.json").exists())

        out = self.apply("--yes-delete", "--yes-close-board")
        self.assertIn(f"close: DELETE {self.root}/data-b/{self.sid}/ckpt", out)
        self.assertIn("close: CLOSE BOARD github-project:o/3", out)
        self.assert_retired()
        self.assertEqual(self.calls("close-board"), ["close-board o/3"])
        self.assertEqual(self.calls("move"), [f"move {self.sid} {self.other} mover"])
        self.assertEqual(len(self.events(event="role-moved")), 1)
        out = self.call("retire", "--verify", "--shoal", self.sid)
        self.assertIn("clean: nothing is left running or rewritten on host-a, host-b", out)
        self.assertIn("exporter.service still names this shoal", out)
        self.assertIn(f"kept: host-a: {self.root}/data-a/{self.sid}/ckpt (bulk", out)
        self.assertIn("is retired already", self.apply("--yes-delete", "--yes-close-board"))

        self.over()
        self.call("unretire", "--shoal", self.sid, "--note", "more work")
        spec = self.spec()
        self.assertEqual(spec["retired_utc"], "")
        self.assertTrue(all(r["parked"] and not r["parked"].get("ended") for r in spec["roles"]))
        self.assertFalse((self.path().parent / "RETIRED.md").exists())
        self.assertEqual(len(list(self.path().parent.glob("RETIRED-*.md"))), 1)
        self.call("msg", "--shoal", self.sid, "--by", "user", "--to", "lane", "--text", "back")

    def over(self):
        """Every way to act in a retired shoal answers one line; reads work; nothing is written."""
        sid, p = self.sid, str(self.path())
        before = len(self.events())
        line = f"{sid} is retired (since "
        for args in (["offer", "--to", "lane", "--item", "a#1"], ["withdraw", "--item", "a#1"], ["claim", "--slug", "lane", "--item", "a#1"],
                     ["release", "--slug", "lane", "--item", "a#1", "--kind", "decline"], ["done", "--slug", "lane", "--item", "a#1"],
                     ["msg", "--to", "lane", "--text", "x"], ["next", "--slug", "lane"], ["queue", "--slug", "lane", "--idle"],
                     ["transition", "--slug", "lane", "--to", "active"], ["fill", "--slug", "lane"], ["freeze", "on"],
                     ["grant", "--scope", "x"], ["job", "run", "--slug", "lane", "--name", "n", "--", "true"]):
            out = self.call(args[0], *(["run"] if args[0] == "job" else []), "--shoal", sid, *args[2 if args[0] == "job" else 1:], expect=1)
            self.assertIn(f"{args[0]}: REFUSED: {line}", out)
            self.assertEqual(len(out.strip().splitlines()), 1, out)
        for args in (["restart", "--spec", p], ["unpark", "--spec", p, "--only", "lane"]):
            self.assertIn(line, self.call(*args, expect=1))
        for args in (["health", "--spec", p], ["digest", "--shoal", sid, "--refresh"], ["ledger-watch", "--shoal", sid, "--slug", "lane"],
                     ["heartbeat", "--spec", p], ["watch", "--shoal", sid, "pipeline", f"ledger:{sid}", "."],
                     ["ci-wait", "observe", "--spec", p], ["role-time", "observe", "--spec", p], ["role-time", "native-status", "--spec", p]):
            out = self.call(*args)
            self.assertIn(line, out)
            self.assertEqual(len(out.strip().splitlines()), 1, out)
        r = subprocess.run([sys.executable, str(SOURCE / "telemetry/shoal-reconcile.py"), "--shoal", sid, "--spec", p], env=self.env,
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.startswith(f"reconcile: skipped: {line}")), (0, True), r.stdout + r.stderr)
        self.assertIn("lane", self.call("show", "--shoal", sid))
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from ledger import Ledger; "
                            "Ledger(sys.argv[2]).append('user', 'msg', to='lane', text='x')", str(SOURCE), sid], env=self.env,
                           capture_output=True, text=True)
        self.assertIn("its ledger is read only", r.stderr)
        self.assertEqual(len(self.events()), before)
        self.assertFalse((self.root / "state-a" / sid).exists(), "a skipped timer left scratch state")

    def test_killed_between_every_action_and_its_record(self):
        self.world()
        self.plan(mover=f"move:{self.other}", board="close", ckpt="delete")
        (self.root / "killed").touch()
        for _ in range(60):
            out = self.apply("--yes-delete", "--yes-close-board", expect=None)
            if self.rc == 0:
                break
        self.assertEqual(self.rc, 0, out)
        killed = (self.root / "killed").read_text().split("\n")
        for want in ("settle", "role:mover", "before-hook:lane", "after-hook:far", "role:far", "close:ledger", "close:report",
                     "close:retired-spec", "close:retired", "close:host:host-b", "close:board:github-project:o/3", "close:note"):
            self.assertIn(want, killed)
        self.assertEqual(len(self.calls("move")), 2, "the command runs again after a kill before its record")
        self.assertEqual((len(self.events(event="role-moved")), len(self.events(self.other, event="role-moved"))), (1, 1))
        self.assert_retired()
        self.call("retire", "--verify", "--shoal", self.sid)

    def test_steps_run_alone_in_order(self):
        self.world()
        self.plan(mover=f"move:{self.other}")
        self.assertIn("the move step comes first: mover", self.apply("--step", "archive", expect=1))
        (self.root / "move-fails").touch()
        self.assertIn("mover did not move", self.apply("--step", "move", expect=1))
        (self.root / "move-fails").unlink()
        self.apply("--step", "settle")
        self.apply("--step", "move")
        self.assertIn("is neither moved nor ended yet", self.apply("--step", "close", expect=1))
        self.assertFalse(self.spec()["retired_utc"])
        self.apply("--step", "archive")
        plan = json.loads((self.root / "plan.json").read_text())
        plan["roles"][0]["outcome"] = "drop"
        self.save(plan)
        self.assertIn("lane is already done as archive", self.apply("--step", "close", expect=1))
        plan["roles"][0]["outcome"] = "archive"
        self.save(plan)
        # before close, unretire cancels it: the roles are ordinary parked ones again
        out = self.call("unretire", "--shoal", self.sid)
        self.assertIn("lane: its folder is in its repository's archive", out)
        self.assertIn(f"mover stays in {self.other}", out)
        self.assertFalse((self.path().parent / "retirement.json").exists())


class Settle(Fixture):
    def test_everything_in_the_way_is_listed(self):
        self.world()
        (self.root / "host-b.toml").write_text('[lifecycle]\ntrusted_repos = ["/else"]\n')
        self.put("home-b/running", f"shoal-{self.sid}-far-train.service shoal-{self.other}-x-y.service shoal-{self.sid}-health-a.service")
        led = self.path().parent / "ledger"
        (led / "loose.jsonl").write_text(json.dumps({"ts": "2026-01-02T00:00:00Z", "by": "loose", "type": "queue", "id": "q2", "version": 1,
                                                     "active": "app#9", "next": [], "asks": ["Keep the data?\nmore"]}) + "\n")
        self.push("queue")
        self.git(self.repo, "remote", "add", "origin", str(self.root / "none.git"))
        self.git(self.repo, "worktree", "add", "-q", "-b", "topic", str(self.root / "wt"))
        (self.root / "wt/new.py").write_text("x")
        self.put(f"state-a/{self.sid}/jobs/y.json", json.dumps({"slug": "lane", "name": "y", "cwd": str(self.root / "wt")}))
        plan = self.plan(mover=f"move:{self.other}", why="", far="archive")
        self.assertEqual([(w["role"], w["kind"], w["outcome"]) for w in plan["worktrees"]], [("lane", "role", "check")])
        plan["roles"][0]["distill"] = True
        self.save(plan)
        out = self.apply(expect=1)
        for want in ("the plan says no `why`", f"a job runs on host-b: shoal-{self.sid}-far-train.service", "loose has an active item: app#9",
                     "loose has an open ask: Keep the data?", f"worktree {self.root}/wt on host-a (lane) holds unpushed work",
                     f'trusted_repos = ["/else", "{self.repo}"]', f"in {self.root}/host-b.toml on host-b, under [lifecycle]",
                     "lane is asked to distill but has no session"):
            self.assertIn(want, out)
        self.assertIn("settle: 7 thing(s)", out)
        self.assertEqual((self.calls("move"), self.spec()["retired_utc"]), ([], ""))
        self.assertTrue((self.repo / "lane").exists())
        (self.root / "host-b-down").touch()
        self.assertIn("host host-b was not checked", self.apply(expect=1))

    def seat(self, host, doc, label="seat"):
        """A live standalone seat on one of the fake hosts."""
        reg = {"a": "xdg", "b": "xdg-b", "c": "xdg-c"}[host]
        self.put(f"{reg}/shoal/ui-standalone.json", json.dumps({"v": 1, "sessions": [
            {"label": label, "session": "abcdef01-0000-4000-8000-000000000000", "harness": "claude", "doc": str(doc), "cwd": str(self.root)}]}))

    def test_a_folder_a_seat_on_another_host_uses_is_not_archived(self):
        """2026-12-07: a role on one host had its start doc in the folder of a live seat on another. The plan said only that
        the hook was not trusted, so the operator's next step was the trust line for it."""
        self.world()
        self.seat("a", self.repo / "far/seat_state.md")  # the seat is on the operator's host, the role on host-b (no route back)
        for trusted in ("/else", self.repo):
            (self.root / "host-b.toml").write_text(f'[lifecycle]\ntrusted_repos = ["{trusted}"]\n')
            plan = self.plan(mover=f"move:{self.other}")
            far = next(r for r in plan["roles"] if r["slug"] == "far")
            self.assertEqual((far["hook"], far["outcome"]), ("shared", "drop"), trusted)
            self.assertIn("its folder also holds seat_state.md of standalone session seat on host-a", far["note"])
            self.plan(mover=f"move:{self.other}", far="archive")
            out = self.apply("--step", "settle", expect=1)
            self.assertIn("far cannot be archived: its folder also holds seat_state.md of standalone session seat on host-a", out)
            self.assertNotIn("under [lifecycle], set", out)
        # the last check is the role's own host's, and it counts what the operator's read: a seat that came after settle
        (self.root / "xdg/shoal/ui-standalone.json").unlink()
        self.plan(mover=f"move:{self.other}")
        self.apply("--step", "settle")
        self.apply("--step", "move")
        self.seat("a", "/elsewhere/repo/far/seat_state.md")  # in another clone of the repository: the same folder
        out = self.apply("--step", "archive", expect=1)
        self.assertIn("far cannot be archived: its folder also holds seat_state.md", out)
        self.assertTrue((self.repo / "far/plan.md").exists())
        self.seat("a", "/elsewhere/repo/farther/seat_state.md")
        self.apply("--step", "archive")
        self.assertFalse((self.repo / "far").exists())

    def test_a_host_that_cannot_be_read_holds_the_archive(self):
        self.world()
        ssh = (self.root / "ssh").read_text()
        with (self.root / "host-a.toml").open("a") as fh:  # a third host, routed from the operator's, that does not answer
            fh.write('[hosts.host-c]\nssh = "u@host-c"\nresolve = "dns"\ncli = "shoal"\n')
        self.script("ssh", ssh.split("\n", 1)[1].replace('T = os.environ["RT_DIR"]\n', 'T = os.environ["RT_DIR"]\nif "u@host-c" in sys.argv: sys.exit(255)\n', 1))
        plan = self.plan(mover=f"move:{self.other}")
        for r in plan["roles"]:
            if r["slug"] in ("lane", "far"):
                self.assertEqual((r["hook"], r["outcome"]), ("unread", "archive"))
                self.assertIn("cannot read who works on host-c", r["note"])
        out = self.apply(expect=1)
        for slug in ("lane", "far"):
            self.assertIn(f"{slug} cannot be archived: cannot read who works on host-c", out)
        self.assertIn("run this again once it answers, or set its outcome to drop", out)
        self.assertTrue((self.repo / "far").exists() and (self.repo / "lane").exists())
        # dropping them needs to know nothing of it: the folders stay
        self.plan(mover=f"move:{self.other}", lane="drop", far="drop")
        self.apply("--step", "settle")

    def test_plan_outcomes_are_checked(self):
        self.world()
        plan = self.plan()
        plan["roles"][0]["outcome"] = "gone"
        next(d for d in plan["data"] if d["kind"] == "telemetry")["outcome"] = "delete"
        self.save(plan)
        out = self.apply(expect=1)
        self.assertIn("role lane: outcome 'gone'", out)
        self.assertIn("(telemetry takes keep)", out)
        self.assertIn("exists, perhaps with your edits", self.call("retire", "--plan", "--shoal", self.sid, "--out",
                                                                  self.root / "plan.json", expect=1))

    def test_a_board_in_use_and_data_outside_stay(self):
        self.world()
        other = self.spec(self.other)
        other["sources"].append({"kind": "github-project", "owner": "o", "number": 3, "repos": ["o/app"]})
        self.path(self.other).write_text(json.dumps(other))
        self.push("shared")
        plan = self.plan(mover=f"move:{self.other}", board="close")
        self.assertEqual(plan["boards"][0]["used_by"], [self.other])
        out = self.apply("--yes-close-board", expect=1)
        self.assertIn(f"board github-project:o/3 cannot close: {self.other} still draws on it", out)
        self.assertFalse(self.calls("close-board"))
        self.put("elsewhere/keep.txt")
        (self.root / f"data-a/{self.sid}/linked").symlink_to(self.root / "elsewhere")
        sys.path.insert(0, str(SOURCE))
        for path, why in ((self.root / "elsewhere", "not a top-level entry"), (f"{self.root}/data-a/{self.sid}/../elsewhere", "not a top-level"),
                          (self.root / f"data-a/{self.sid}/telemetry", "which a retirement keeps"), (self.root / f"data-a/{self.sid}", "not a top-level"),
                          (self.root / f"data-a/{self.sid}/linked", "is a link to")):
            r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import retire_host as h; "
                                "print(h.deletable(sys.argv[2], sys.argv[3]))", str(SOURCE), self.sid, str(path)], env=self.env,
                               capture_output=True, text=True)
            self.assertIn(why, r.stdout, r.stderr)
        self.assertIn("is not a shoal id", self.call("_retire-host", "--shoal", "", "--action", "close", expect=1))
        self.assertIn("is not retired", self.call("_retire-host", "--shoal", self.sid, "--action", "close", expect=1))


class Moves(Fixture):
    """The real `move-role` on one host, with a job whose result the moved role has not read yet."""

    def pair(self, **mover):
        T, sid = self.root, self.sid
        self.make(self.other, [self.role("resident")])
        self.make(sid, [self.role("lane"), self.role("mover", **mover)])
        self.unit = f"shoal-{sid}-mover-suite"
        d = f"state-a/{sid}/jobs"
        self.put(f"{d}/{self.unit}.rc", "0")
        self.put(f"{d}/{self.unit}.json", json.dumps({"unit": self.unit, "shoal": sid, "slug": "mover", "name": "suite", "cmd": ["true"],
                                                      "cwd": str(T), "started_utc": "2026-01-02T00:00:00Z", "rc_file": str(T / d / f"{self.unit}.rc")}))
        self.git(T, "clone", "-q", "origin.git", "clone-b")

    def write(self, slug, sid, *events):
        with (self.path(sid).parent / f"ledger/{slug}.jsonl").open("a") as fh:
            for e in events:
                fh.write(json.dumps(dict({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "by": slug, "id": uuid.uuid4().hex[:10]}, **e)) + "\n")
        self.push(slug)

    def test_a_moved_roles_job_result_is_not_taken_from_it(self):
        self.pair(parked={"at": "2026-01-03T00:00:00Z", "by": "user", "note": "rest", "until": "job:suite", "session": ""})
        self.write("mover", self.sid, {"type": "state", "state": "waiting", "sub": "local-ci", "target": "job:suite"},
                   {"type": "queue", "version": 3, "active": "app#4", "next": ["app#5"], "next_blocked": {"app#5": "job:suite"}})
        self.put(f"state-a/{self.sid}/wait-mover", json.dumps({"slug": "mover", "sub": "local-ci", "target": "job:suite"}))
        self.plan(mover=f"move:{self.other}")
        (self.root / "killed").touch()
        for _ in range(20):  # killed, among others, between move-role's end and its record
            out = self.apply(expect=None)
            if self.rc != 137:
                break
        self.assertIn("role:mover", (self.root / "killed").read_text().split("\n"))
        self.assertEqual(self.rc, 1, out)
        self.assertIn("close: not started", out)
        for how in ("waits on", "is parked until", "has app#5 blocked on"):
            self.assertIn(f"mover of {self.other} {how} job:{self.unit}, a job of this shoal", out)
        self.assertFalse(self.spec()["retired_utc"])
        link = self.root / f"state-a/{self.other}/jobs/moved-{self.unit}.json"
        self.assertTrue(link.is_symlink() and link.exists())
        self.assertIn(f"{self.unit}: ", self.call("job", "status", "--shoal", self.other, "--all"))
        self.assertTrue((self.root / f"state-a/{self.sid}/jobs/{self.unit}.rc").exists())
        # the short name, through the link the role brought, counts as well
        spec = self.spec(self.other)
        next(r for r in spec["roles"] if r["slug"] == "mover")["parked"]["until"] = ""
        self.path(self.other).write_text(json.dumps(spec))
        time.sleep(1.1)
        self.write("mover", self.other, {"type": "state", "state": "active"}, {"type": "queue", "version": 9, "active": "app#4", "next": []})
        wait = self.put(f"state-a/{self.other}/wait-mover", json.dumps({"slug": "mover", "target": "job:suite"}))
        self.assertIn(f"mover of {self.other} waits on job:suite", self.apply(expect=1))
        wait.unlink()
        for _ in range(20):
            out = self.apply(expect=None)
            if self.rc != 137:
                break
        self.assertEqual(self.rc, 0, out)
        self.assertFalse(link.is_symlink(), "a link into the removed directory was left")
        self.assertEqual(self.call("job", "status", "--shoal", self.other).strip(), "no jobs recorded")
        self.assertIn("clean: nothing is left", self.call("retire", "--verify", "--shoal", self.sid))
        self.assertTrue((self.repo / "archive/lane").exists() and (self.repo / "mover").exists())
        # a live shoal that names one later is said, and --fix leaves everything as it is
        self.write("mover", self.other, {"type": "queue", "version": 10, "active": "app#4", "next": ["app#5"],
                                         "next_blocked": {"app#5": f"job:{self.unit}"}})
        kept = self.put(f"state-a/{self.sid}/jobs/{self.unit}.rc", "0")
        out = self.call("retire", "--verify", "--shoal", self.sid, "--fix", expect=1)
        self.assertIn(f"mover of {self.other} has app#5 blocked on job:{self.unit}", out)
        self.assertTrue(kept.exists())

    def test_a_dangling_record_is_passed_over(self):
        self.pair()
        d = self.root / f"state-a/{self.sid}/jobs"
        (d / "moved-shoal-gone-mover-x.json").symlink_to(self.root / "gone.json")
        self.assertIn(self.unit, self.call("job", "status", "--shoal", self.sid, "--all"))
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import jobs, runblock; s = sys.argv[2]\n"
                "print(jobs.job_meta(s, 'suite', 'mover')['unit'], len(runblock.role_metas(s, 'mover')), len(runblock.job_states(s, 'mover')), "
                "jobs.running_siblings(s, 'mover'))")
        out = subprocess.run([sys.executable, "-c", code, str(SOURCE), self.sid], env=self.env, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), f"{self.unit} 1 1 []", out.stderr)

    def test_a_half_moved_role_is_neither_ended_nor_archived(self):
        for cut in ("leave", "settle"):  # in both specs; gone from the old one, not settled in the new one
            with self.subTest(cut):
                if cut == "settle":
                    self.doCleanups()
                    self.setUp()
                self.pair(parked={"at": "2026-01-03T00:00:00Z", "by": "user", "note": "rest", "until": "", "session": ""})
                before = self.plan(mover="archive")
                args = ["move-role", "--from", self.sid, "--to", self.other, "--only", "mover", "--yes"]
                self.call(*args, env={"RT_CUT": cut}, expect=137)
                say, cmd = f"mover is being moved from {self.sid} to {self.other} and the move did not finish", f"`shoal {' '.join(args)}`"
                for step in ("settle", "archive", "close"):
                    out = self.apply("--step", step, expect=1)
                    self.assertIn(say, out)
                    self.assertIn(cmd, out)
                self.assertIn(say if cut == "leave" else "no role mover", self.call(
                    "_retire-host", "--shoal", self.sid, "--action", "end-role", "--payload", '{"role": "mover", "outcome": "archive"}', expect=1))
                self.assertIn(say, self.call("retire", "--spec", self.path(), expect=1))
                self.assertTrue((self.repo / "mover").exists() and (self.repo / "lane").exists())
                if cut == "leave":
                    self.assertEqual({r["slug"]: r["outcome"] for r in self.plan()["roles"]}, {"lane": "archive", "mover": f"move:{self.other}"})
                else:
                    before["roles"][1]["outcome"] = f"move:{self.other}"
                    self.save(before)
                self.assertIn(f"note: {say}", self.apply("--step", "settle"))
                self.apply()
                self.assertEqual([r["slug"] for r in self.spec(self.other)["roles"]], ["resident", "mover"])
                self.assertNotIn("moving", self.spec(self.other)["roles"][1]["parked"])
                self.call("retire", "--verify", "--shoal", self.sid)

    def test_a_moving_roles_unpushed_worktree_is_a_note(self):
        self.pair()
        self.git(self.repo, "worktree", "add", "-q", "-b", "topic", str(self.root / "wt"))
        (self.root / "wt/new.py").write_text("x")
        self.put(f"state-a/{self.sid}/jobs/y.json", json.dumps({"unit": "y", "slug": "mover", "name": "y", "cwd": str(self.root / "wt")}))
        plan = self.plan(mover=f"move:{self.other}")
        self.assertIn("no hindrance if mover moves", plan["worktrees"][0]["note"])
        self.assertIn("no hindrance if mover moves", (self.root / "plan.md").read_text())
        self.assertIn(f"note: worktree {self.root}/wt on host-a holds unpushed work of mover, which takes it along", self.apply("--step", "settle"))


class PoolWorktrees(Fixture):
    def test_a_runs_output_is_data(self):
        self.world()
        self.git(self.root, "clone", "-q", "--mirror", "repo", "mirror.git")
        trees = {n: self.root / "pool" / f"shoal-{s}-lane-{n}" for n, s in
                 (("done", self.sid), ("out", self.sid), ("late", self.sid), ("other", self.other))}
        for p in trees.values():
            self.git(self.root / "mirror.git", "worktree", "add", "-q", "--detach", str(p), "main")
        (trees["done"] / "__pycache__").mkdir()
        (trees["done"] / "__pycache__/a.pyc").touch()
        (trees["out"] / "metrics.json").write_text("{}")
        plan = self.plan(mover=f"move:{self.other}")
        by = {os.path.basename(w["path"]): w for w in plan["worktrees"] if w["host"] == "host-a"}
        self.assertEqual([by[trees[n].name]["outcome"] for n in ("done", "out", "late")], ["remove", "keep", "remove"])
        self.assertNotIn(trees["other"].name, by)
        for w in plan["worktrees"]:
            w["outcome"] = "remove"
        self.save(plan)
        self.assertIn(f"delete worktree {trees['out']} on host-a", self.apply(expect=1))
        (trees["late"] / "metrics.json").write_text("{}")  # written after the plan was approved: not what it marked
        self.apply("--yes-delete")
        self.assertEqual({n: p.exists() for n, p in trees.items()}, {"done": False, "out": False, "late": True, "other": True})
        self.assertIn(f"kept: host-a: worktree {trees['late']}", self.call("retire", "--verify", "--shoal", self.sid, "--fix"))
        self.assertTrue(trees["late"].exists(), "--fix deletes no data")


class Distill(Fixture):
    def test_one_request_waited_for_with_a_limit(self):
        self.make(self.sid, [self.role("lane", session=SESSION)], features={"workwake": True})
        env = {"SHOAL_FAKE_SESSIONS": json.dumps({"claude": [{"id": SESSION[:8], "sessionId": SESSION, "state": "done", "pid": 1}], "opencode": {}})}
        self.git(self.root, "clone", "-q", "origin.git", "clone-b")
        plan = self.plan()
        self.assertFalse(plan["roles"][0]["distill"])
        plan["roles"][0]["distill"], plan["distill_wait_min"] = True, 0.002
        self.save(plan)
        self.assertIn("did not answer its final-checkpoint request", self.apply("--step", "archive", expect=1, env=env))
        self.assertIn("did not answer", self.apply("--step", "archive", expect=1, env=env))
        asked = self.events(retire_distill=True)
        self.assertEqual(len(asked), 1)
        self.assertIn("doc-trim", asked[0]["text"])
        self.assertTrue(self.spec()["roles"][0]["session"])
        self.call("msg", "--shoal", self.sid, "--by", "lane", "--to", "user", "--kind", "ack", "--re", asked[0]["id"], "--text", "done")
        self.assertIn("lane made its final checkpoint", self.apply("--step", "archive", env=env))
        self.assertEqual(self.spec()["roles"][0]["parked"]["ended"], "archive")
        self.assertEqual(self.spec()["roles"][0]["parked"]["session"], SESSION)


class Grants(Fixture):
    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_grants_end_without_the_key_and_do_not_return(self):
        key, signers = self.root / "key", self.root / "signers"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        signers.write_text("shoal-grant " + (self.root / "key.pub").read_text())
        self.env.update(SHOAL_GRANT_KEY=str(key), SHOAL_GRANT_ALLOWED_SIGNERS=str(signers))
        self.make(self.sid, [self.role("lane")], features={"grants": True})
        self.git(self.root, "clone", "-q", "origin.git", "clone-b")
        self.call("grant", "--shoal", self.sid, "--role", "lane", "--scope", "merge docs")
        gid = self.events(type="grant")[0]["id"]
        self.assertEqual([g["id"] for g in self.plan()["grants"]], [gid])
        key.rename(self.root / "away")  # the maintainer's key is not needed to end a grant
        self.apply()
        state = lambda: {g["id"]: g["state"] for g in json.loads(self.call("grants", "--shoal", self.sid, "--json"))["grants"]}  # noqa: E731
        self.assertEqual(state(), {gid: "ended"})
        self.assertEqual(self.events(event="shoal-retired")[0]["grants_ended"], [gid])
        (self.root / "away").rename(key)
        self.call("unretire", "--shoal", self.sid)
        self.assertEqual(state(), {gid: "ended"})
        time.sleep(1.1)  # ledger times are whole seconds: a grant signed in the return's own second is before it
        self.call("grant", "--shoal", self.sid, "--role", "lane", "--scope", "merge docs")
        self.assertEqual(sorted(state().values()), ["active", "ended"])
        (self.path().parent / "ledger/lane.jsonl").write_text(json.dumps(
            {"ts": "2099-01-01T00:00:00Z", "by": "lane", "type": "system", "event": "shoal-retired", "id": "forged"}) + "\n")
        self.assertIn("active", state().values(), "a role cannot end the shoal's grants")


class OldWay(Fixture):
    def test_verify_and_fix_a_shoal_retired_in_one_step(self):
        """The four shapes found on 2026-12-07: sessions still named, an id under an older key, a freeze left on, a file
        rewritten in /tmp, units and a watcher on both hosts."""
        self.make(self.other, [self.role("resident", session=SESSION)])
        self.make(self.sid, [self.role("lane", session=SESSION), self.role("far", "host-b", session="11111111-0000-4000-8000-000000000000")],
                  home="", retired_utc="2026-02-01T00:00:00Z")
        spec = self.spec()
        spec["older"] = spec.pop("shoal")
        spec["ledger"]["dir"] = str(self.root / "moved-away")
        self.path().write_text(json.dumps(spec))
        (self.path().parent / "ledger/user.jsonl").write_text(json.dumps(
            {"ts": "2026-01-31T00:00:00Z", "by": "user", "type": "system", "id": "f1", "mode": "freeze", "state": "on"}) + "\n")
        self.push("old")
        self.git(self.root, "clone", "-q", "origin.git", "clone-b")
        watcher = self.watch("lane")
        mine = self.watch("resident", self.other)
        for h in "ab":
            self.put(f"home-{h}/.config/systemd/user/shoal-{self.sid}-digest.timer")
            self.put(f"state-{h}/{self.sid}/role-time-native.json", "{}")
            self.put(f"data-{h}/{self.sid}/ckpt/model.bin")
            self.put(f"data-{h}/{self.sid}/jobs/one.log")
        rewritten = self.put(f"data-a/{self.sid}/telemetry/events.jsonl")
        out = self.call("retire", "--verify", "--shoal", self.sid, expect=1)
        for want in ("the spec still names lane's session", "the spec still names far's session", "the freeze mode is still on",
                     "has no end time", "no shoal-retired event", "no RETIRED.md", f"host-b: unit shoal-{self.sid}-digest.timer",
                     f"host-a: process {watcher.pid} `shoal ledger-watch` for lane", "host-b: scratch state with 1 entries: role-time-native.json",
                     "events.jsonl was written after the shoal ended", "note: lane's start doc is still at"):
            self.assertIn(want, out)
        os.utime(rewritten, (1, 1))
        for h in "ab":
            for f in (self.root / f"data-{h}" / self.sid).rglob("*"):
                os.utime(f, (1, 1))
        out = self.call("retire", "--verify", "--shoal", self.sid, "--fix")
        self.assertIn("fixed: host-b: 1 unit file(s)", out)
        self.assertIn("clean: nothing is left", out)
        self.assertIsNotNone(watcher.wait(timeout=10))
        self.assertIsNone(mine.poll(), "another shoal's watcher was ended")
        self.assertEqual((self.spec()["shoal"], self.spec()["ledger"]["dir"]), (self.sid, str(self.root / "ledger")))
        self.assertEqual([r["session"] for r in self.spec()["roles"]], ["", ""])
        self.assertIn(SESSION, (self.path().parent / "RETIRED.md").read_text())
        self.assertEqual(self.spec(self.other)["roles"][0]["session"], SESSION)
        for h in "ab":
            self.assertTrue((self.root / f"data-{h}/{self.sid}/ckpt/model.bin").exists())
            self.assertTrue((self.root / f"data-{h}/{self.sid}/jobs/one.log").exists())
        self.call("retire", "--verify", "--shoal", self.sid)

    def test_a_running_watcher_ends_with_its_shoal(self):
        self.make(self.sid, [self.role("lane")])
        w = subprocess.Popen([sys.executable, str(self.driver), "ledger-watch", "--shoal", self.sid, "--slug", "lane", "--interval", "0.2",
                              "--session", SESSION, "--no-sync"], env=self.env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (w.kill(), w.wait(), w.stdout.close()))
        self.assertIn("armed", w.stdout.readline())
        self.path().write_text(json.dumps(dict(self.spec(), retired_utc="2026-02-01T00:00:00Z")))
        self.assertEqual(w.wait(timeout=30), 0)
        self.assertIn("Do not re-arm this watcher", w.stdout.read())

    def test_one_step_is_for_small_shoals(self):
        self.world()
        out = self.call("retire", "--spec", self.path(), expect=1)
        self.assertIn(f"`shoal retire --plan --shoal {self.sid}`", out)
        self.assertFalse(self.spec()["retired_utc"])
        self.make(self.sid + "x", [self.role("loose", repo="notes")])
        self.call("retire", "--spec", self.path(self.sid + "x"), "--note", "done testing")
        self.assertEqual([e["note"] for e in self.events(self.sid + "x", event="shoal-retired")], ["done testing"])
        self.assertIn("already retired", self.call("retire", "--spec", self.path(self.sid + "x")))


class Boards(Fixture):
    def test_closed_and_shared_boards(self):
        board = {"kind": "github-project", "owner": "o", "number": 3}
        self.make(self.sid, [self.role("lane", fill="self")], sources=[board], features={"digest": True})
        self.make(self.other, [self.role("resident", fill="self")], sources=[board])
        self.env["SHOAL_BOARD_FIXTURE"] = str(self.put("board.json", json.dumps([{"repo": "o/app", "number": 5, "title": "t"}])))
        self.assertIn("app#5", self.call("fill", "--shoal", self.sid, "--slug", "lane"))
        self.env["SHOAL_BOARD_CLOSED"] = "o/3"
        said = "BOARD CLOSED github-project:o/3: its items are not offered"
        for args in (["fill", "--slug", "lane"], ["digest", "--refresh", "--no-model"], ["next", "--slug", "lane"]):
            out = self.call(args[0], "--shoal", self.sid, *args[1:])
            self.assertIn(said, out)
            self.assertNotIn("app#5", out)
        self.assertIn(f"WARN shared board: github-project:o/3 is shared with {self.other} and neither filters it",
                      self.call("status", "--spec", self.path()))
        spec = self.spec(self.other)
        spec["sources"][0]["repos"] = ["o/app"]
        self.path(self.other).write_text(json.dumps(spec))
        self.assertNotIn("shared board", self.call("status", "--spec", self.path()))

    def test_a_closed_project_is_read_once_and_yields_nothing(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import sources\n"
                "page = {'title': 't', 'closed': True, 'items': {'pageInfo': {'hasNextPage': True, 'endCursor': 'c'}, 'nodes': [{'content': "
                "{'number': 1, 'state': 'OPEN', 'repository': {'nameWithOwner': 'o/app'}}}]}}\n"
                "n = []\n"
                "sources.gh_graphql = lambda q, **v: n.append(1) or {'data': {'user': {'projectV2': page}}}\n"
                "src = [{'kind': 'github-project', 'owner': 'o', 'number': 7}]\n"
                "assert 'closed' in sources.QUERY\n"
                "print(sources.candidates(src, {}, set(), set()), len(n), sources.closed_notes(src))\n")
        out = subprocess.run([sys.executable, "-c", code, str(SOURCE)], env=self.env, capture_output=True, text=True)
        self.assertTrue(re.match(r"\[\] 1 \['BOARD CLOSED github-project:o/7", out.stdout), out.stdout + out.stderr)


class RealCommands(unittest.TestCase):
    def test_what_the_fakes_stand_for(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import subprocess, types, sources, retirement, config\n"
                "seen = []\n"
                "subprocess.run = lambda argv, **kw: seen.append(argv) or types.SimpleNamespace(returncode=0, stdout='', stderr='')\n"
                "sources.close_board('o', 3)\n"
                "retirement.move_role('one', 'two', ['r'])\n"
                "print(seen[0], seen[1][2:])\n")
        out = subprocess.run([sys.executable, "-c", code, str(SOURCE)], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "['gh', 'project', 'close', '3', '--owner', 'o'] "
                         "['move-role', '--from', 'one', '--to', 'two', '--only', 'r', '--yes']", out.stderr)


if __name__ == "__main__":
    unittest.main()
