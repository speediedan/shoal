#!/usr/bin/env python3
"""A job's alert scanner: runs inside the job's own unit beside its command (`job run --alert-re/--stall-min`).

A fit, chain or suite that stops for a reason its command does not exit on (a CUDA/HIP fault caught and logged, an
out-of-memory on one card of a pool, a hung collective) leaves its unit `active` and its role asleep on a `job:` wait
until the job's own budget runs out (measured 2026-12-04: a fit's out-of-memory went unseen about 4 h while the rest
of its chain ran on). The scanner writes one JSON line per alert to the job's alert file, beside its rc file:

  {"n": 1, "ts": "...Z", "kind": "match", "count": 3, "line": "<first matching line>"}
  {"n": 2, "ts": "...Z", "kind": "stall", "idle_min": 30.2, "paths": [...]}

`match`: new log lines (only those written after the job started) matched `--alert-re` (Python `re.search`); one alert
per poll however many lines matched, with the first of them and the count. `stall`: nothing was written to the log or
under any `--stall-paths` (files' and directories' mtimes, walked to a bounded depth) for `--stall-min` minutes; it fires
once per quiet spell and re-arms when writing resumes, which a `resumed` record notes: it carries the stall's number and
is no alert (it wakes nobody), and it lets a wait on the job count as proven again (jobs.stalled_since). `job wait` turns a new alert into a JOB-ALERT verdict and the
ledger watcher wakes the role waiting on the job (jobs.py, ledger_watch.py). The job keeps running either way.

Standard library only, and self-contained: a job on another host runs a copy written beside its log. It never touches
the job: a scanner that fails ends alone and the job runs on.

    python3 job_alert.py <log> <alert file> <spec json file>
"""
from __future__ import annotations

import datetime
import json
import os
import re
import signal
import sys
import time

POLL_S = 10.0       # log scan interval
WALK_EVERY_S = 30.0  # stall-path walk interval (a walk is the costly part)
WALK_DEPTH = 3       # levels below each stall path
WALK_CAP = 5000      # entries per walk, across all paths
LINE_CAP = 400       # characters of a matching line kept
STOP_CHECK_S = 0.5   # how soon a stop request is seen


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def newest_mtime(paths: list[str], depth: int = WALK_DEPTH, cap: int = WALK_CAP) -> float:
    """The newest mtime of each path, its entries and theirs to `depth` levels, reading at most `cap` entries."""
    best = 0.0
    seen = 0
    stack = [(p, 0) for p in paths]
    while stack and seen < cap:
        p, d = stack.pop()
        try:
            st = os.stat(p)
        except OSError:
            continue
        seen += 1
        best = max(best, st.st_mtime)
        if d < depth and os.path.isdir(p):
            try:
                with os.scandir(p) as it:
                    for e in it:
                        stack.append((e.path, d + 1))
            except OSError:
                pass
    return best


class Scanner:
    """The scanner's state; `tick(now)` does one poll's work and returns the alerts it wrote (tests drive it)."""

    def __init__(self, log: str, alert: str, spec: dict, start: float | None = None):
        self.log, self.alert = log, alert
        self.rx = re.compile(spec["re"]) if spec.get("re") else None
        self.stall_s = float(spec.get("stall_min") or 0) * 60.0
        self.paths = [p for p in spec.get("stall_paths") or [] if p]
        self.gate = spec.get("gate") or ""  # a placed job's lease-grant marker: no stall clock before it exists
        self.walk_every = float(spec.get("walk_s") or WALK_EVERY_S)  # set only by tests
        try:
            self.pos = os.path.getsize(log)  # earlier runs' lines in an appended log are not this job's
        except OSError:
            self.pos = 0
        self.buf = b""
        self.n = self._count()
        now = time.time() if start is None else start
        self.last_write = now   # the stall clock starts when the job does
        self.stalled = False
        self.last_walk = 0.0

    def _count(self) -> int:
        try:
            with open(self.alert) as fh:
                return sum(1 for x in fh if x.strip())
        except OSError:
            return 0

    def _note(self, rec: dict) -> None:
        """A record that is no alert: it repeats the last alert's number, so nothing new is reported or counted."""
        with open(self.alert, "a") as fh:
            fh.write(json.dumps({"n": self.n, "ts": now_iso(), **rec}) + "\n")

    def _write(self, rec: dict) -> dict:
        self.n += 1
        rec = {"n": self.n, "ts": now_iso(), **rec}
        with open(self.alert, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        return rec

    def _new_lines(self) -> list[str]:
        try:
            size = os.path.getsize(self.log)
        except OSError:
            return []
        if size < self.pos:  # truncated or replaced: read it from the start
            self.pos, self.buf = 0, b""
        if size == self.pos:
            return []
        with open(self.log, "rb") as fh:
            fh.seek(self.pos)
            data = fh.read(size - self.pos)
        self.pos += len(data)
        data = self.buf + data
        lines = data.split(b"\n")
        self.buf = lines.pop()  # a partial last line waits for its end
        return [x.decode("utf-8", "replace") for x in lines]

    def tick(self, now: float, final: bool = False) -> list[dict]:
        """One poll. `final`: the command has ended; read its last lines (a partial one too), no stall check."""
        out = []
        lines = self._new_lines()
        if final and self.buf:
            lines.append(self.buf.decode("utf-8", "replace"))
            self.buf = b""
        if lines:
            self.last_write = max(self.last_write, now)
        if self.rx is not None:
            hits = [x for x in lines if self.rx.search(x)]
            if hits:
                out.append(self._write({"kind": "match", "count": len(hits), "line": hits[0].strip()[:LINE_CAP]}))
        if final:
            return out
        if self.stall_s > 0 and self.gate and not os.path.exists(self.gate):
            self.last_write = now  # still queued for its lease: silence is expected
        elif self.stall_s > 0:
            if self.paths and now - self.last_walk >= self.walk_every:
                self.last_walk = now
                t = newest_mtime(self.paths)
                if t > self.last_write:
                    self.last_write = min(t, now)
            idle = now - self.last_write
            if idle >= self.stall_s and not self.stalled:
                self.stalled = True
                out.append(self._write({"kind": "stall", "idle_min": round(idle / 60.0, 1),
                                        "paths": [self.log] + self.paths}))
            elif idle < self.stall_s and self.stalled:
                self.stalled = False  # writing resumed: the next quiet spell alerts again
                self._note({"kind": "resumed"})
        return out


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    log, alert, spec_path = argv
    try:
        with open(spec_path) as fh:
            spec = json.load(fh)
        sc = Scanner(log, alert, spec)
    except (OSError, ValueError, re.error) as exc:
        print(f"shoal job alert scanner: not started: {exc}", file=sys.stderr)
        return 2
    poll = float(spec.get("poll_s") or POLL_S)  # set only by tests
    stopping = []
    # the wrapper stops the scanner when the command ends (and waits for it): read the last lines first, so a fault
    # printed in the job's final seconds is still an alert, noted beside its verdict
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    next_tick = 0.0
    while not stopping:
        now = time.time()
        if now >= next_tick:
            try:
                sc.tick(now)
            except OSError:
                pass  # a full disk or a moved log: try again next poll
            next_tick = now + poll
        time.sleep(min(STOP_CHECK_S, poll))
    try:
        sc.tick(time.time(), final=True)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
