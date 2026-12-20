#!/usr/bin/env python3
"""Hermetic proof of a start doc's RUNNING block (shoal/runblock.py, `doc-check --refresh-running`):

- its content, from fake job metas (one running here, one ended here, one running on another host, one on a host that
  does not answer), a faked watcher sidecar (alive, dead, none) and faked reservations here and on another pool host;
- the remote reads go through `jobs.remote_state_cached` with the block's short timeout (a host that does not answer
  costs at most that, and the block says so) and the timeout reaches the ssh call;
- the splice: only the text between the markers changes, byte for byte elsewhere (CRLF, no final newline); a doc
  without the block is left alone unless asked to create it (under its `## ...Running...` heading, else a new
  `## Running` section before the first section); unpaired markers, or markers quoted in a fenced block, are not
  rewritten;
- the command: `doc-check --refresh-running` needs --shoal/--slug, refreshes, and then checks the refreshed doc.

Synthetic shoal id, role, hosts and jobs; unit and remote state, watcher liveness and the pool are faked at their
function boundaries, so no systemctl, ssh or pool read runs."""
from __future__ import annotations

import selftest_env  # noqa: F401
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

T = tempfile.mkdtemp(prefix="shoal-running-block-test-")
os.environ.update(SHOAL_CONFIG=os.path.join(T, "host.toml"), SHOAL_DATA_ROOT=os.path.join(T, "data"),
                  SHOAL_ROUTE_CACHE=os.path.join(T, "route-cache"), SHOAL_SERVER="hosta")
with open(os.environ["SHOAL_CONFIG"], "w") as fh:
    fh.write(f'data_root = "{T}/data"\n')
SHOALD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "shoal")
sys.path.insert(0, SHOALD)
import config  # noqa: E402
import health  # noqa: E402
import jobs  # noqa: E402
import pool_cli  # noqa: E402
import pool_reserve  # noqa: E402
import runblock  # noqa: E402
import startdoc  # noqa: E402

config._CACHE.clear()
NOW = datetime.datetime(2026, 12, 5, 23, 50, tzinfo=datetime.timezone.utc)
SID, SLUG = f"runblocktest{os.getpid()}", "lane"
SDIR = jobs.paths(SID, "x")["sdir"]
os.makedirs(SDIR, exist_ok=True)


def meta(name: str, slug: str = SLUG, **kw) -> str:
    unit = jobs.unit_name(SID, slug, name)
    m = dict({"unit": unit, "shoal": SID, "slug": slug, "name": name, "cmd": ["python3", f"{name}.py"],
              "started_utc": "2026-12-05T20:00:00Z", "rc_file": jobs.paths(SID, unit)["rc"]}, **kw)
    with open(jobs.paths(SID, unit)["meta"], "w") as fh:
        json.dump(m, fh)
    return unit


u_run = meta("fit-a")
u_end = meta("fit-old")
with open(jobs.paths(SID, u_end)["rc"], "w") as fh:
    fh.write("0\n")
os.utime(jobs.paths(SID, u_end)["rc"], (1764970000, 1764970000))
u_far = meta("fit-far", host="hostb")
u_dark = meta("fit-dark", host="hostc")
meta("peer-job", slug="other")  # another role's: never in this block
UNITS = {u_run: {"ActiveState": "active", "SubState": "running"}, u_end: {"ActiveState": "inactive", "LoadState": "not-found"}}
REMOTE = {("hostb", u_far): {"ActiveState": "active", "rc": ""}}
READS: list = []


def fake_remote(host, unit, ttl_s=60.0, timeout=30):
    READS.append((host, unit, timeout))
    if host == "hostc":
        time.sleep(timeout)  # no answer: the real read's ssh gives up at the timeout
        return {}
    return REMOTE.get((host, unit), {})


REAL_CACHED = jobs.remote_state_cached
jobs.unit_state = lambda unit: dict(UNITS.get(unit, {}))
jobs.remote_state_cached = fake_remote
WATCH = {"alive": True, "sc": {"pid": "4194303", "armed_utc": "2026-12-05T16:51:02Z"}}
health.watcher_alive = lambda sid, slug: (WATCH["alive"], dict(WATCH["sc"]))
pool_reserve.report = lambda: [
    {"id": "r12052000-ab12", "for": f"{SID}/{SLUG}", "until": "job:fit-a", "devices": ["GPU-1", "GPU-2"], "cpu": False,
     "state": "held", "alive": True, "note": "the fit"},
    {"id": "r12052001-cd34", "for": f"{SID}/other", "until": "2026-12-06T00:00Z", "devices": ["GPU-3"], "alive": True},
    {"id": "r12052002-ef56", "for": f"{SID}/{SLUG}", "until": "job:gone", "devices": ["GPU-4"], "alive": False}]
pool_cli.pool_names = lambda: ["hosta", "hostb", "hostd"]
pool_cli.remote_probe = lambda n, timeout=20, cache_s=20: (
    {"host": n, "reservations": [{"id": "r12052100-aa11", "for": f"{SID}/{SLUG}", "state": "waiting", "want": "gpus:2",
                                  "waiting_since": "2026-12-05T21:00Z", "waiting": "behind r12052050-bb22", "alive": True}]}
    if n == "hostb" else {"host": n, "error": "rc=255: ssh: connect timed out"})

# ---- the content ------------------------------------------------------------------------------------------------------

t0 = time.monotonic()
lines, counts = runblock.body(SID, SLUG, NOW, timeout=0.5)
took = time.monotonic() - t0
text = "\n".join(lines)
assert took < 3, f"a host that does not answer costs its timeout, not more: {took:.1f} s"
assert {(h, t) for h, _u, t in READS} == {("hostb", 0.5), ("hostc", 0.5)}, READS
assert lines[0].startswith("_Generated from shoal's records by `shoal doc-check --refresh-running` at 2026-12-05T23:50Z"), lines[0]
assert "- ledger watcher: running, pid 4194303 (armed 2026-12-05T16:51:02Z)" in lines, text
assert "- `job:fit-a`: running since 2026-12-05T20:00:00Z :: python3 fit-a.py" in lines, text
assert "- `job:fit-far` on hostb: running since 2026-12-05T20:00:00Z :: python3 fit-far.py" in lines, text
assert any(x.startswith("- `job:fit-dark` on hostc: state unknown (hostc did not answer within 0.5 s)") for x in lines), text
assert "- ended jobs (not running): 1; newest `fit-old` exit 0 at 2025-12-05T21:26Z" in lines, text
assert "- reservation r12052000-ab12 on hosta: held, 2 GPUs, until job:fit-a; the fit" in lines, text
assert any(x.startswith("- reservation r12052100-aa11 on hostb: waiting since 2026-12-05T21:00Z (behind r12052050-bb22)")
           for x in lines), text
assert "- reservations on hostd: not read (unreachable)" in lines, text
assert "peer-job" not in text and "r12052001-cd34" not in text and "r12052002-ef56" not in text, "another role's, or ended"
assert counts == {"watcher": "running", "running": 2, "unknown": 1, "ended": 1, "reservations": 2,
                  "unreachable": ["hostc", "hostd"]}, counts
assert "Last updated" not in text, "the block never carries a stamp"
# job names and reservation ids are not incarnation tags, so doc-trim and the old-tag note never read them
import doctrim  # noqa: E402
assert doctrim.tags(text) == [], doctrim.tags(text)

# a dead watcher is named without `pid <n>` (doc-check's dead-monitor note would tell the role to drop shoal's line)
WATCH.update(alive=False, sc={"pid": "4194304", "exit": "4194304 WAKE 2026-12-05T20:00:00Z"})
lines, _ = runblock.body(SID, SLUG, NOW, timeout=0.1)
assert "- ledger watcher: NOT RUNNING on this host (its last process, 4194304, is gone, exit WAKE): re-arm it" in lines, lines
assert not startdoc.PID.search("\n".join(lines)), "no pid pattern for a dead watcher"
WATCH.update(alive=False, sc={})
lines, _ = runblock.body(SID, SLUG, NOW, timeout=0.1)
assert "- ledger watcher: none recorded on this host" in lines, lines
# nothing recorded: says so
lines, c = runblock.body(SID, "nobody", NOW, timeout=0.1)
assert "- jobs: none recorded" in lines and c["running"] == 0, lines

# the timeout reaches the ssh call of the real remote read
seen = []


def fake_ssh(host, script, timeout=60):
    seen.append(timeout)
    raise subprocess.TimeoutExpired("ssh", timeout)


jobs._ssh = fake_ssh
assert REAL_CACHED("hostz", "u-1", timeout=2.5) == {} and seen == [2.5], seen

# ---- the splice -----------------------------------------------------------------------------------------------------

BODY = ["- one", "- two"]
DOC = """# lane: plan state

Last updated: 2026-12-05T23:40Z (lane-r70)

One line of state.

## Mission

m.

## Current state

state.

## Next steps

1. go.

## Running monitors

<!-- shoal:running begin -->
- a stale line, pid 99
- `job:fit-gone` running
<!-- shoal:running end -->

- (r70) a hand-written monitor stays.

## grants-needed

- None pending
"""
new, act = runblock.splice(DOC, BODY)
assert act == "refreshed" and new == DOC.replace("- a stale line, pid 99\n- `job:fit-gone` running\n", "- one\n- two\n"), new
assert runblock.splice(new, BODY) == (new, "refreshed"), "idempotent"
crlf = DOC.replace("\n", "\r\n").rstrip("\r\n")
new, act = runblock.splice(crlf, BODY)
assert new == crlf.replace("- a stale line, pid 99\r\n- `job:fit-gone` running\r\n", "- one\r\n- two\r\n"), "CRLF kept"
plain = DOC.split("<!-- shoal:running begin -->\n")[0] + DOC.split("<!-- shoal:running end -->\n")[1]
assert runblock.splice(plain, BODY) == (None, "absent"), "not asked to create: left alone"
new, act = runblock.splice(plain, BODY, create=True)
assert act == "created" and new.replace(
    "## Running monitors\n\n<!-- shoal:running begin -->\n- one\n- two\n<!-- shoal:running end -->\n", "## Running monitors\n") == plain, new
bare = "# x\n\nLast updated: 2026-12-05T23:40Z\n\n## Mission\n\nm.\n\n## grants-needed\n\n- None pending"
new, act = runblock.splice(bare, BODY, create=True)
assert new == ("# x\n\nLast updated: 2026-12-05T23:40Z\n\n## Running\n\n<!-- shoal:running begin -->\n- one\n- two\n"
               "<!-- shoal:running end -->\n\n## Mission\n\nm.\n\n## grants-needed\n\n- None pending"), new
assert startdoc.header(new) == startdoc.header(bare), "a new section goes below the header"
new, act = runblock.splice("# x\n\nno sections", BODY, create=True)
assert new == "# x\n\nno sections\n\n## Running\n\n<!-- shoal:running begin -->\n- one\n- two\n<!-- shoal:running end -->\n", new
broken = DOC.replace("<!-- shoal:running end -->\n", "")
new, why = runblock.splice(broken, BODY, create=True)
assert new is None and why.startswith("broken: 1 begin and 0 end markers"), why
quoted = plain + "\n```\n<!-- shoal:running begin -->\nan example\n<!-- shoal:running end -->\n```\n"
assert runblock.splice(quoted, BODY) == (None, "absent"), "markers in a fenced block are an example, not the block"

# ---- refresh and the command ------------------------------------------------------------------------------------------

doc = os.path.join(T, "lane_plan_state.md")
with open(doc, "w", newline="") as fh:
    fh.write(DOC)
WATCH.update(alive=True, sc={"pid": str(os.getpid()), "armed_utc": "2026-12-05T16:51:02Z"})
r = runblock.refresh(doc, SID, SLUG, now=NOW, timeout=0.1)
after = open(doc, newline="").read()
assert r["ok"] and r["action"] == "refreshed" and "RUNNING block refreshed: watcher running, 2 jobs running" in r["note"], r
assert after.split("<!-- shoal:running begin -->")[0] == DOC.split("<!-- shoal:running begin -->")[0]
assert after.split("<!-- shoal:running end -->")[1] == DOC.split("<!-- shoal:running end -->")[1]
assert "a stale line" not in after and "fit-gone" not in after and "- `job:fit-a`: running" in after, after
with open(doc, "w") as fh:
    fh.write(plain)
r = runblock.refresh(doc, SID, SLUG, now=NOW, timeout=0.1)
assert r["ok"] and r["action"] == "absent" and "--create-running" in r["note"] and open(doc).read() == plain, r


def run(*args: str) -> tuple[int, str]:
    p = subprocess.run([sys.executable, os.path.join(SHOALD, "cli.py"), *args], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


# the subprocess sees none of the fakes: its role has no jobs, watcher or reservations here, and the block says so
rc, out = run("doc-check", doc, "--refresh-running")
assert rc == 2 and "--shoal <id> --slug <role>" in out, out
rc, out = run("doc-check", doc, "--shoal", SID, "--slug", "nobody", "--refresh-running")
assert rc == 0 and "no RUNNING block" in out and open(doc).read() == plain, out
rc, out = run("doc-check", doc, "--shoal", SID, "--slug", "nobody", "--refresh-running", "--create-running")
got = open(doc).read()
assert rc == 0 and "RUNNING block created" in out and "ok  " in out, out
assert "- ledger watcher: none recorded on this host" in got and "- jobs: none recorded" in got, got
rc, out = run("doc-check", doc, "--shoal", SID, "--slug", "nobody", "--refresh-running", "--json")
j = json.loads(out)
assert rc == 0 and j["ok"] and j["running"]["action"] == "refreshed", j
# doc-trim never moves the generated block, and doc-check's notes read it like any running section
assert doctrim.plan(open(doc).read(), "r90", bullets=True)["spans"] == []

shutil.rmtree(os.path.join("/tmp", SID), ignore_errors=True)
shutil.rmtree(T, ignore_errors=True)
print("running block ok")
