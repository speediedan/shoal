#!/usr/bin/env python3
"""The maintainer's return, after its record (architecture doc §4, "User-offline mode"): the wakes of an `offline`
toggle, run apart from the command that recorded it, and what makes them quick.

Measured 2026-12-06 over two shoals: the app's `offline off` took 26.5 s (one shoal after the other, and an operator
seat's stop and resume inside the first), then a role's wake sat in its wake-request file until its watcher's next tick
(every 120 s): 14 return wakes reached their roles a median of about 100 s after the record, 12 of them past 60 s, while
the stop and resume itself takes 7 to 10 s (118 of them). So:

- `offline off` records every shoal's mode first, pushes once, hands the wakes to a detached process (`start`) and lists
  the asks; `--wait` runs them in the command (`run`), as `offline on` always does;
- a role's watcher looks for a return wake every WAKE_POLL_S between its ticks (`wait_tick`) and delivers it at once;
- the sessions a toggle resumes on one host go RESUMES_AT_ONCE at a time, whatever started them (`resume_slot`): the
  watchers' 120 s ticks used to spread them by chance.

The job file holds the plan and then the outcome (`shoal offline status`). A failed wake is also mailed to the maintainer,
and the role's own health quorum wakes it later (`asks-on-return`). Each stage's time goes to telemetry (`emit`).
"""
from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "telemetry")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import config  # noqa: E402

RETURN_CONDITION = "user-offline-off"       # the wake request's condition a watcher does not leave to its next tick
TOGGLE_CONDITIONS = (RETURN_CONDITION, "user-offline-on")
WAKE_POLL_S = 2.0     # how often a sleeping watcher looks for a return wake (one stat of its wake-request file)
# Claude sessions a toggle stops and resumes at once on one host, over every shoal, watcher and seat. Not more than
# before: three wakes was the most measured landing within 10 s on one host (2026-12), and the direct wakes of one
# toggle already ran four at a time (worker.OFFLINE_WAKES_AT_ONCE)
RESUMES_AT_ONCE = 3
SLOT_WAIT_S = 60.0    # a wake waits this long for a slot, then goes as it did before there were any
KEEP_JOBS_S = 14 * 86400
BAD = ("FAILED", "no-adapter", "no-such-role", "no route", "does not show user-offline")


# ---- at most a few resumes at once on a host -------------------------------------------------------------------------

def slot_dir() -> str:
    return config.env("RESUME_SLOTS") or f"/tmp/shoal-resume-slots-{os.getuid()}"


@contextlib.contextmanager
def resume_slot(wait_s: float | None = None):
    """Hold one of this host's RESUMES_AT_ONCE slots (flocks, so a process that dies frees its own) while a session is
    stopped and resumed. Yields the seconds waited. A wake is never lost to the limit: past `wait_s`, or when the slots
    cannot be opened, it goes ahead without one."""
    t0, held, files = time.monotonic(), None, []
    limit = SLOT_WAIT_S if wait_s is None else wait_s
    try:
        try:
            os.makedirs(slot_dir(), mode=0o700, exist_ok=True)
            files = [open(os.path.join(slot_dir(), f"{i}.lock"), "a") for i in range(RESUMES_AT_ONCE)]
        except OSError:
            pass
        while files and held is None:
            for fh in files:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = fh
                    break
                except OSError:
                    continue
            if held is None:
                if time.monotonic() - t0 >= limit:
                    break
                time.sleep(0.2)
        for fh in files:
            if fh is not held:
                fh.close()
        yield round(time.monotonic() - t0, 1)
    finally:
        for fh in files:
            fh.close()  # closing the held one releases it


# ---- a watcher between its ticks -------------------------------------------------------------------------------------

def return_requests(path: str) -> set[str]:
    """The event ids (`wake:<ts>`, as ledger_watch names them) of the return wakes in a role's wake-request file."""
    out = set()
    try:
        with open(path) as fh:
            for line in fh:
                if RETURN_CONDITION not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("condition") == RETURN_CONDITION:
                    out.add(f"wake:{d.get('ts')}")
    except OSError:
        pass
    return out


def wait_tick(path: str, interval: float, seen: set[str], sleep) -> bool:
    """A watcher's wait for its next tick: `interval` seconds, or True as soon as a return wake that is not in `seen` is
    in its wake-request file (`path`). Every other wake keeps the tick. `sleep` is the watcher's own."""
    left, mark = float(interval), None
    while True:
        step = min(WAKE_POLL_S, max(left, 0.0))
        sleep(step)
        left -= step
        if left <= 0:
            return False
        try:
            st = os.stat(path)
            now = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue
        if now != mark:
            mark = now
            if return_requests(path) - seen:
                return True


# ---- telemetry -------------------------------------------------------------------------------------------------------

class Stages:
    """Seconds per named stage of one command, in order."""

    def __init__(self):
        self.t0 = time.monotonic()
        self.s: dict[str, float] = {}

    @contextlib.contextmanager
    def stage(self, name: str):
        t = time.monotonic()
        try:
            yield
        finally:
            self.s[name] = self.s.get(name, 0.0) + time.monotonic() - t

    def total(self) -> float:
        return round(time.monotonic() - self.t0, 2)


def emit(sid: str, state: str, phase: str, total_s: float, stages: dict, **more) -> None:
    """One `watch_event kind=offline-timing` per shoal and phase: `command` (what the person waited for) and `wakes`
    (what went on after it). `stages` is `<name>:<seconds>` joined by `+`. Never fails the toggle."""
    try:
        from shoal_telemetry import append_event, build_event, resolve_dir
        ev = build_event(sid, "user", "script", "watch_event",
                         ["kind=offline-timing", f"state={state}", f"phase={phase}", f"total_s={total_s:.2f}",
                          "stages=" + "+".join(f"{k}:{v:.2f}" for k, v in stages.items())]
                         + [f"{k}={v}" for k, v in more.items()])
        append_event(resolve_dir(None, sid), ev)
    except Exception:  # noqa: BLE001 - a record of the time, never a reason to fail
        pass


# ---- the job: a toggle's wakes ---------------------------------------------------------------------------------------

def _save(path: str, doc: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        json.dump(doc, fh)
    os.replace(tmp, path)


def last_path(sid: str) -> str:
    """Names the job file of the shoal's last detached return."""
    from roles import state_dir
    return os.path.join(state_dir(sid), "offline-return.json")


def start(job: dict) -> str:
    """Run `job` (the wakes and seats a recorded return still owes) in a detached process; returns its log's path.
    Raises OSError when it cannot start: the caller then runs it itself."""
    import backends
    from roles import state_dir
    sids = [s["sid"] for s in job["shoals"]]
    for sid in sids:
        os.makedirs(state_dir(sid), exist_ok=True)
    base = os.path.join(state_dir(sids[0]), f"offline-job-{job['shoals'][0]['id']}")
    for old in glob.glob(os.path.join(state_dir(sids[0]), "offline-job-*")):
        with contextlib.suppress(OSError):
            if time.time() - os.path.getmtime(old) > KEEP_JOBS_S:
                os.remove(old)
    path, log = base + ".json", base + ".log"
    _save(path, dict(job, log=log, created=time.time()))
    for sid in sids:
        _save(last_path(sid), {"job": path})
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as fh:
        backends.spawn_detached([sys.executable, os.path.join(HERE, "cli.py"), "offline", job["state"],
                                 "--shoal", ",".join(sids), "--deliver", path],
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                env=dict(os.environ, PYTHONUNBUFFERED="1"))
    return log


def failures(out: dict) -> list[str]:
    """What of a shoal's outcome reached nobody. A seat that is mid-turn or deferred reads the ledger itself."""
    return [f"{name}: {r['how']}" for kind in ("roles", "hosts") for name, r in (out.get(kind) or {}).items()
            if any(b in str(r["how"]) for b in BAD)]


def run(job: dict, loaded: dict | None = None) -> dict:
    """Wake the roles of every shoal in `job` on this host, ask each other host for its own, and tell each operator seat,
    all at once; prints each outcome as it comes and returns {sid: {"roles", "hosts": {name: {"how", "s"}}, "total_s"},
    "seats": {name: how}}. One role, host, seat or shoal failing never stops the rest. `loaded`: {sid: (spec, ledger)}
    when the caller has them."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import worker
    on, many = job["state"] == "on", len(job["shoals"]) > 1
    t0 = time.monotonic()
    out: dict = {s["sid"]: {"roles": {}, "hosts": {}, "total_s": 0.0} for s in job["shoals"]}
    seats: list[tuple[str, str]] = []

    def here(s: dict) -> dict:
        spec, led = (loaded or {}).get(s["sid"]) or _load(s, job)
        return worker._wake_here(spec, led, s["here"], on, **({"tag": f" ({s['sid']})"} if many else {})) or {}

    def there(s: dict, host: str) -> dict:
        t = time.monotonic()
        how = worker.wakes_on_host(host, s["sid"], job["state"])
        print(f"  on {host} ({', '.join(s['remote'][host])}){' (' + s['sid'] + ')' if many else ''}: {how}", flush=True)
        return {host: {"how": how, "s": round(time.monotonic() - t, 1)}}

    def tell() -> dict:
        plan = {(x["label"], x["host"]): {"sids": x["sids"], "at": x["at"]} for x in job.get("seats") or []}
        seats.extend(worker.tell_seats(plan, config.server(), job.get("sync", True)))
        return {}
    todo = [("roles", s, here, (s,)) for s in job["shoals"] if s["here"]]
    todo += [("hosts", s, there, (s, h)) for s in job["shoals"] for h in sorted(s["remote"])]
    todo += [("seats", None, tell, ())] if job.get("seats") else []
    with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
        futures = {pool.submit(fn, *args): (kind, s, args) for kind, s, fn, args in todo}
        for f in as_completed(futures):
            kind, s, args = futures[f]
            try:
                got = f.result()
            except Exception as exc:  # noqa: BLE001 - one shoal's wakes never stop another's, nor a seat's message
                how = f"FAILED ({worker.short(str(exc), 120)})"
                names = s["here"] if kind == "roles" else list(args[1:]) if kind == "hosts" else ["operator seats"]
                print(f"  {', '.join(names)}: {how}", flush=True)
                got = {n: {"how": how, "s": 0.0} for n in names}
            if s is not None:
                out[s["sid"]][kind].update(got)
                out[s["sid"]]["total_s"] = round(time.monotonic() - t0, 2)
    for s in job["shoals"]:
        woke = s["here"] + [r for h in sorted(s["remote"]) for r in s["remote"][h]]
        print(f"user-offline {job['state']} [{s['id']}]{' ' + s['sid'] if many else ''}; woke {woke or 'nobody'}"
              + (f"; parked, not woken: {s['parked']}" if s["parked"] else "")
              + (f"; operator seat(s) {', '.join(s['proxies'])}" if s.get("proxies") else ""), flush=True)
    if seats and many:
        print("-- operator seats (one message each, naming every shoal it acted for)")
    for name, said in seats:
        print(f"  seat {name}: {said}", flush=True)
    out["seats"] = dict(seats)
    took = round(time.monotonic() - t0, 2)
    for s in job["shoals"]:
        o = out[s["sid"]]
        emit(s["sid"], job["state"], "wakes", took,
             {**{k: r["s"] for k, r in o["roles"].items()}, **{f"host-{k}": r["s"] for k, r in o["hosts"].items()}},
             failed=len(failures(o)), waited="no" if job.get("log") else "yes", shoals=len(job["shoals"]))
    return out


def _load(s: dict, job: dict) -> tuple:
    import argparse
    import worker
    spec, led, _view = worker._load(argparse.Namespace(sid=s["sid"], spec=s.get("spec") or "",
                                                       ledger_dir=s.get("ledger_dir") or "",
                                                       no_sync=not job.get("sync", True)), pull=False)
    return spec, led


def run_file(path: str) -> int:
    """The detached process (`offline off --deliver <job>`): the job, its outcome saved beside its plan, and one ledger
    msg to the maintainer per shoal with a wake that failed."""
    from ledger import SYSTEM_WRITER
    with open(path) as fh:
        job = json.load(fh)
    if job.get("pid"):
        print(f"{path}: already run (pid {job['pid']})")
        return 1
    job["pid"] = os.getpid()
    _save(path, job)
    t = time.monotonic()
    out = run(job)
    job.update(done=time.time(), took_s=round(time.monotonic() - t, 1), outcome=out)
    _save(path, job)
    rc = 0
    for s in job["shoals"]:
        bad = failures(out[s["sid"]])
        if not bad:
            continue
        rc = 1
        text = (f"offline {job['state']}: {len(bad)} wake(s) of your return failed: {'; '.join(bad)}"[:380]
                + f". Each role's own quorum wakes it within minutes (`shoal offline status --shoal {s['sid']}`)")
        try:
            _load(s, job)[1].append(SYSTEM_WRITER, "msg", to="user", kind="health", text=text)
        except Exception as exc:  # noqa: BLE001 - the log and the job file still say it
            print(f"  {s['sid']}: the failure was not mailed to you ({str(exc)[:120]})", flush=True)
    return rc


def _alive(pid, path: str) -> bool:
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
            return path.encode() in fh.read().split(b"\0")
    except (OSError, TypeError, ValueError):
        return False


def status_lines(sid: str) -> list[str]:
    """`offline status`: how the wakes of the shoal's last detached return went, on this host."""
    try:
        with open(last_path(sid)) as fh:
            path = json.load(fh)["job"]
        with open(path) as fh:
            job = json.load(fh)
        with open(job["log"], errors="replace") as fh:
            log = [x.rstrip() for x in fh if x.strip()]
    except (OSError, ValueError, KeyError):
        return ["  no detached return recorded on this host"]
    at = next((s["at"] for s in job["shoals"] if s["sid"] == sid), "?")
    if job.get("done"):
        bad = failures((job.get("outcome") or {}).get(sid) or {})
        how = f"done in {job.get('took_s', 0):g} s, " + (f"{len(bad)} FAILED" if bad else "none failed")
    elif _alive(job.get("pid"), path) or (not job.get("pid") and time.time() - job.get("created", 0) < 30):
        how = "still going"
    else:
        how = "ended before finishing: each role's own quorum wakes what is left within minutes"
    return [f"  wakes of the return at {at}: {how} ({job['log']})"] + ["  | " + x for x in log]
