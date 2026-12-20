#!/usr/bin/env python3
"""What a handover does to a role's documents (shoal/tidy.py), on a scratch repository with a commit hook:

- at the relaunch, before the brief: old incarnation blocks go to the log (a bare `log.md` beside `plan_state.md` too), and the
  record says what the new session owes; a role that last wrote on another host, an untrusted hook and `features.tidy` false
  leave the doc alone; a launch never waits for the commit or the archive run, and never fails on either;
- the detached half commits the doc and its log through the hook, then archives the role's unreferenced old files; one file the
  archive refuses does not keep the others;
- `next` names the moved blocks once, the deep pass until the log holds its marker, and an over-budget doc;
- `queue` lets the session's first write pass and refuses later ones while the doc is still over budget, never inside a declared
  window or under a freeze; a doc once under the budget clears the gate for the session.

Synthetic paths and ids only."""
from __future__ import annotations

import selftest_env  # noqa: F401
import datetime
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
T = tempfile.mkdtemp(prefix="shoal-tidy-test-")
REPO = os.path.join(T, "repo")
D = "proj/design/lane"
DOC = os.path.join(REPO, D, "plan_state.md")
LOG = os.path.join(REPO, D, "log.md")
SID = "tidy-test"
DAY = 86400
NOW = time.time()
os.environ.update(SHOAL_CONFIG=os.path.join(T, "host.toml"), SHOAL_LEDGER_DIR=os.path.join(T, "ledger"),
                  XDG_CONFIG_HOME=os.path.join(T, "xdg"), SHOAL_SERVER="host-a", SHOAL_STATE_ROOT=os.path.join(T, "state"),
                  GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", SHOAL_ROUTE_CACHE=os.path.join(T, "route-cache"),
                  SHOAL_SSH=os.path.join(T, "ssh-stub"), SHOAL_TELEMETRY_DIR=os.path.join(T, "telemetry"))
for k in ("SHOAL_SPEC", "SHOAL_SLUG"):
    os.environ.pop(k, None)
Path(T, "host.toml").write_text(f'[lifecycle]\ntrusted_repos = ["{REPO}"]\n')
sys.path.insert(0, str(ROOT / "shoal"))
import lifecycle  # noqa: E402
import tidy  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402


def utc(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(*args: str, when: float | None = None) -> str:
    env = dict(os.environ, **({"GIT_COMMITTER_DATE": f"@{int(when)} +0000", "GIT_AUTHOR_DATE": f"@{int(when)} +0000"}
                              if when else {}))
    return subprocess.run(["git", "-C", REPO, *args], env=env, check=True, capture_output=True, text=True).stdout


def write(rel: str, text: str) -> None:
    p = Path(REPO, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def doc_text(pad: int = 0) -> str:
    return (f"# lane\n\nLast updated: {utc(NOW)} (r9)\n\nStatus: working.\n\n## Current state\n\n"
            "### r5: the first fit\n\nold detail\n\n### r8: the last fit\n\nnew detail\n\n"
            "## NEXT\n\n1. Go on; see `cited.md`.\n\n" + "x" * pad + "\n\n## Mission\n\nWork.\n\n## grants-needed\n\nNone.\n")


os.makedirs(REPO)
git("init", "-q", "-b", "main")
git("config", "user.name", "tester")
git("config", "user.email", "tester@example.invalid")
write(f"{D}/plan_state.md", doc_text())
write(f"{D}/log.md", "# log\n")
write(f"{D}/cited.md", "cited\n")
write(f"{D}/stale_a.md", "a\n")
write(f"{D}/stale_b.md", "b\n")
# the hook says what it was given, so the test knows every commit went through it
write("hook.sh", 'set -e\nm=$1; shift\ngit commit -q -m "hooked: $m" -- "$@"\n')
write(".shoal/lifecycle.toml", '[checkpoint]\narchive = "auto"\ncross_owner = "rewrite"\n[deep_pass]\nevery_days = 3\n'
      'every_restarts = 0\n[tiers]\ndoc_max_bytes = 2000\nhistory = ["*_log.md", "log.md", "*/log.md"]\n'
      '[hooks]\ncommit = "bash hook.sh {message} {paths}"\n')
git("add", "-A")
git("commit", "-qm", "lane", when=NOW - 20 * DAY)
lc = lifecycle.load(DOC)
assert lc["trusted"] and lc["values"]["deep_pass"]["every_restarts"] == 0 and not lc["notes"], lc["notes"]

role = Role(slug="lane", ecosystem="claude", title="lane", doc=DOC, fill="self", session="aaaa0000", seq=10)
spec = ShoalSpec(sid=SID, dir=REPO, incarnation=2, roles=[role], ledger={"repo": "example.invalid/x.git", "dir": os.environ["SHOAL_LEDGER_DIR"]})
here = os.uname().nodename


def view(*events) -> View:
    led = Ledger(SID, root=os.environ["SHOAL_LEDGER_DIR"], sync=False)
    led._events = [dict(e, by="lane", _writer_file="lane", id=f"e{i}") for i, e in enumerate(events)]
    return View(led, spec)


def queue_at(t: float) -> dict:
    return {"type": "queue", "ts": utc(t), "version": 1, "active": None, "next": []}


# --- not trimmed: off, another host's doc, a hook this host does not trust
before = Path(DOC).read_text()
spec.features = {"tidy": False}
assert tidy.at_launch(spec, role, here) == {} and tidy.lines(spec, role, view()) == []
spec.features = {}
r = tidy.at_launch(spec, role, "host-z")
assert "host-z" in r["note"] and not r["finish"] and Path(DOC).read_text() == before, r
Path(T, "host.toml").write_text("")
import config  # noqa: E402
importlib.reload(config)
importlib.reload(lifecycle)
r = tidy.at_launch(spec, role, here)
assert "trusted_repos" in r["note"] and not r["finish"] and Path(DOC).read_text() == before, r
Path(T, "host.toml").write_text(f'[lifecycle]\ntrusted_repos = ["{REPO}"]\n')
importlib.reload(config)
importlib.reload(lifecycle)
print("left alone ok")

# --- at the relaunch
r = tidy.at_launch(spec, role, here)
assert r["trim"]["spans"] == 1 and r["trim"]["tags"] == ["r5", "r5"] and r["trim"]["log"] == LOG, r
assert "old detail" not in Path(DOC).read_text() and "old detail" in Path(LOG).read_text(), "moved to a bare log.md"
assert "new detail" in Path(DOC).read_text() and r["finish"] and r["deep"] and not r["over"], r
assert "doc-trim moved 1 span(s)" in tidy.launch_text(r) and "deep pass due" in tidy.launch_text(r)
out = tidy.lines(spec, role, view())
assert out[0].startswith("START DOC TRIMMED") and "(r5," in out[0] and "FIRST task" in out[1] and len(out) == 2, out
out = tidy.lines(spec, role, view(queue_at(time.time() + 5)))
assert len(out) == 1 and out[0].startswith("DEEP PASS DUE"), "the moved blocks are named until the first write only"
print("at launch ok")

# --- the detached half, as the relaunch starts it
import refs  # noqa: E402
known = {"notes": [], "hosts": ["host-a"], "specs_live": 1, "unreachable": [],
         "roots": {DOC: [{"kind": "role", "slug": "lane", "shoal": SID, "host": "host-a"}]}}


def run_tidy(*extra: str) -> dict:
    import argparse
    import contextlib
    import io
    ap = argparse.ArgumentParser()
    tidy.add_parser(ap.add_subparsers())
    a = ap.parse_args(["tidy", DOC, "--by", "lane", *extra])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), mock.patch.object(refs, "roots", return_value=known):
        a.func(a)
    return json.loads(buf.getvalue())


got = []
with mock.patch("backends.spawn_detached", side_effect=lambda argv, **kw: got.append(argv)):
    assert "in the background" in tidy.finish(spec, role)
assert got[0][-7:] == ["tidy", DOC, "--by", "lane", "--record", f"{SID}:lane", "--commit-docs"], got
head = git("rev-parse", "HEAD")
dry = run_tidy("--commit-docs", "--dry-run")
assert dry["docs"].startswith("would commit") and len(dry["archive"]["archived"]) == 2 and git("rev-parse", "HEAD") == head, dry
# a file with an uncommitted change is refused by the archive: the other one still goes
write(f"{D}/stale_b.md", "edited\n")
res = run_tidy("--commit-docs", "--record", f"{SID}:lane")
assert res["docs"].startswith("committed") and res["archive"]["archived"] == [f"{D}/stale_a.md"], res
assert [os.path.basename(p) for p in res["archive"]["refused"]] == ["stale_b.md"], res
subjects = git("log", "--format=%s", "-3").splitlines()
assert subjects[0].startswith("hooked: lane: archive 1 file(s)") and subjects[1] == "hooked: lane: start doc trimmed at its handover", subjects
assert Path(REPO, "archive", D, "stale_a.md").is_file() and Path(REPO, D, "cited.md").is_file()
assert tidy.load(SID, "lane")["finished"]["archive"]["archived"] == [f"{D}/stale_a.md"]
git("checkout", "--", f"{D}/stale_b.md")
print("detached half ok")

# --- the deep pass: due until the marker is in the log; after a declared window, not inside it
win = {"type": "state", "ts": utc(NOW), "state": "waiting", "sub": "research-window", "target": "time:" + utc(time.time() + 1800)}
out = tidy.lines(spec, role, view(win, queue_at(time.time() + 5)))
assert "right after your research window" in out[0], out
far = dict(win, target="time:" + utc(time.time() + 6 * 3600))
assert "FIRST task" in tidy.lines(spec, role, view(far, queue_at(time.time() + 5)))[0], "a far target is no window"
with open(LOG, "a") as fh:
    fh.write(f"\nDeep pass {utc(time.time())}: 1 live auxiliary, 1 KB, 0 kept, 1 warm, 0 cold candidates\n")
assert tidy.lines(spec, role, view(queue_at(time.time() + 5))) == []
d = tidy.deep_due(DOC, lifecycle.load(DOC), now=time.time() + 4 * DAY)
assert d["due"] and "days since" in d["why"], d
new = os.path.join(REPO, D, "../young/plan_state.md")
write("proj/design/young/plan_state.md", doc_text())
git("add", "-A")
git("commit", "-qm", "young")
assert not tidy.deep_due(os.path.normpath(new), lifecycle.load(DOC))["due"], "a role newer than one cadence has nothing to fold"
print("deep pass ok")

# --- the budget
Path(DOC).write_text(doc_text(pad=3000))
r = tidy.at_launch(spec, role, here)
assert r["over"] and not r["deep"], r
first, later = view(), view(queue_at(time.time() + 5))
assert any(x.startswith("START DOC OVER BUDGET") for x in tidy.lines(spec, role, first))
assert tidy.gate(spec, role, first) == "", "the session's first write passes"
why = tidy.gate(spec, role, later)
assert "over the 2 KB budget" in why and LOG in why, why
assert tidy.gate(spec, role, view(win, queue_at(time.time() + 5))) == "", "never inside a declared window"
with mock.patch("context.deferral", return_value={"until": "job:x"}):
    assert tidy.gate(spec, role, later) == "", "an active deferral is a declared window"
with mock.patch.object(View, "freeze", return_value={"ts": "x"}):
    assert tidy.gate(spec, role, later) == "", "a freeze asks for a checkpoint: nothing stands in its way"
spec.features = {"tidy": False}
assert tidy.gate(spec, role, later) == ""
spec.features = {}
Path(DOC).write_text(doc_text())
assert tidy.gate(spec, role, later) == "" and not tidy.load(SID, "lane")["over"]
Path(DOC).write_text(doc_text(pad=3000))
assert tidy.gate(spec, role, later) == "", "cleared once: growing again is the next launch's business"
print("budget ok")

# --- the relaunch itself: tidied before the brief, finished after the launch, a broken tidy never stops it
import cli  # noqa: E402
order: list[str] = []


class Backend:
    ecosystem = "claude"

    def create(self, *a, **k):
        order.append("launched")
        return "bbbb1111"


def relaunch(seq: int) -> None:
    order.clear()
    role.seq, role.session = seq, ""
    led_ = mock.Mock(exists=lambda: True)
    with mock.patch.object(cli, "get_backend", return_value=Backend()), mock.patch("ledger.ensure_clone"), \
            mock.patch("ledger.Ledger", return_value=led_), mock.patch("ledger.View"), \
            mock.patch.object(cli, "write_brief", side_effect=lambda *a: order.append("brief") or "/x"), \
            mock.patch.object(cli, "brief_for", return_value="brief"), mock.patch.object(cli, "shoal_emit"), \
            mock.patch.object(cli, "default_effort", return_value=""):
        try:
            cli.stage_restart(spec, [], {}, False, False, False, verify_consumers=False, only=["lane"])
        except Exception as exc:  # noqa: BLE001 - the record-keeping after the launch runs on mocks
            order.append(f"after: {type(exc).__name__}")


with mock.patch.object(tidy, "at_launch", side_effect=lambda *a: order.append("tidied") or {"bytes": 1, "over": False, "cap": 2}), \
        mock.patch.object(tidy, "finish", side_effect=lambda *a: order.append("finish") or "x"):
    relaunch(11)
    assert order[:4] == ["tidied", "brief", "launched", "finish"], order
    relaunch(1)
    assert order[:2] == ["brief", "launched"] and "finish" not in order, "a first launch has nothing to tidy"
with mock.patch.object(tidy, "at_launch", side_effect=RuntimeError("boom")):
    relaunch(12)
    assert order[:2] == ["brief", "launched"], order
print("relaunch ok")
print("test_tidy OK")
