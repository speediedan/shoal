"""host_memory: what the host's memory says as a whole, for `resources watch`'s fast path and for health.

The jobs-slice guard (slice_guard.py) bounds shoal's jobs. A host also runs out through what is in no job: a command a
session runs inline, a container, another user's build. Three parts, all from files only:

- `HostShort` says when the host is about to stall: MemAvailable under `[jobs] host_guard_avail_frac` (25%) of RAM while
  every task stood still on memory for at least `host_guard_stall_pct` (10%) of the time since the last tick. Neither
  half is enough alone. Replayed over 188 hours of 2 s records from two hosts (2026-12-09 to 12-16): `full avg10` at 40%
  or more for 4 s, the obvious rule, fired in 47 separate spells, nearly all of them one job reclaiming inside its own
  slice; low memory alone is a full page cache. Together they fired in 8 spells, all real: five that went on to a global
  OOM kill or a host that stopped answering, and three sightings of the same trouble minutes later. A duration would miss
  the worst one: the sampler itself froze 2 s after the first stall, with avg10 at 2.7%. MemAvailable never read below 13 GiB
  of 62 in any of them, so a line near zero never fires. The host's clock also runs while one job is throttled at its own
  memory.high, which says nothing about the host: that time is taken off first (`own_us`, from slice_guard.OwnStalls). On
  2026-12-17 a 13 GiB job loading at its own cap, 15.7 GiB available, had another job killed, and stalled on just the same.
- `sessions` reads the units that hold agent sessions (`[jobs] session_units`) against their own memory.max, and names
  the largest process once one is near it: an inline command is gone by the time anyone looks.
- `Outside` watches what runs beside the jobs. A job unit carries oom_score_adj 200 and a command over ssh 0, worth a
  fifth of RAM and swap to any out-of-memory killer, so on 2026-12-17 the host's earlyoom ended three jobs of 15 to 17 GiB
  in 31 minutes and spared the 47 GiB command, outside every unit, that had filled the host. Such a command now gets
  OUTSIDE_ADJ as soon as it passes `[jobs] outside_gib`, and is reported once, early. And a job process that vanishes
  while the host is short is looked up in earlyoom's journal, since nothing else says who ended it.
- `append_event` / `events` keep the few things health reports (health.host_memory_checks), in
  `<data_root>/_resources/<host>/memory-events.jsonl`: a gap in the sampler's own records, the host short with no job to
  stop, a session unit near its limit, a process killed at that limit.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import resource
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MIB = 1 << 20
GAP_S = 60.0            # a longer silence between two fast records means the sampler could not run
NEAR_FRAC = 0.8         # a session unit holding this share of its memory.max names its largest process
NEAR_REARM_FRAC = 0.6   # ... and is reported again only after it fell below this
EVENTS_KEEP = 500       # lines kept in the events file
OUTSIDE_ADJ = 700       # the oom_score_adj of a large command outside every job unit (a job unit has 200)
OUTSIDE_REPEAT_S = 3600.0  # the same command in the same directory is reported again only after this long
CLIENTS = ("claude", "opencode", "codex", "muse", "agy", "node", "bun")  # an agent's own client is never marked
EDITORS = ("zed-remote", "code", "cursor", "node", "jetbrains")  # a person's editor over ssh has no terminal either
KILL_MIN_MIB = 1024     # a job process smaller than this is nothing a killer picks first
KILL_AVAIL_FRAC = 0.15  # ... and none is at work while more of RAM than this was available
KILL_LOOK_BACK_S = 20.0  # how far back the lowest MemAvailable counts
EARLYOOM_RE = re.compile(r"sending (SIG[A-Z]+) to process (\d+)\b.*?VmRSS (\d+) MiB")
LOCK_MIN_BYTES = 2 << 30  # pin the sampler only where RLIMIT_MEMLOCK leaves room for all it may ever map


def _read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return ""


def _int(text: str):
    t = (text or "").strip()
    return int(t) if t.isdigit() else None


def stat_bytes(cdir: str, key: str = "anon"):
    """One memory.stat value of a cgroup in bytes, None when not reported."""
    for line in _read(os.path.join(cdir, "memory.stat")).splitlines():
        k, _, v = line.partition(" ")
        if k == key:
            return _int(v)
    return None


def held(cdir: str):
    """What a cgroup holds that reclaim cannot take back (anon), else its memory.current, else None."""
    v = stat_bytes(cdir)
    return v if v is not None else _int(_read(os.path.join(cdir, "memory.current")))


def full_total(path: str):
    """A memory pressure file's `full` running total in microseconds, None when unreadable."""
    for line in _read(path).splitlines():
        if line.startswith("full "):
            return _int(line.rpartition("total=")[2])
    return None


def stall_total(proc: str = "/proc"):
    return full_total(os.path.join(proc, "pressure", "memory"))


def available(proc: str = "/proc"):
    """(MemAvailable, MemTotal) in bytes, None for a missing one."""
    got = {}
    for line in _read(os.path.join(proc, "meminfo")).splitlines():
        k, _, v = line.partition(":")
        if k in ("MemAvailable", "MemTotal"):
            n = _int(v.split()[0] if v.split() else "")
            got[k] = None if n is None else n * 1024
    return got.get("MemAvailable"), got.get("MemTotal")


class HostShort:
    """The rule above across ticks: `tick(now, settings, own_us)` returns {"stall_pct", "avail_bytes", "total_bytes"} while
    the host is short, else None; `own_us` is the part of this tick's stall that jobs at their own cap explain. The first
    tick only takes the running total."""

    def __init__(self, proc: str = "/proc"):
        self.proc, self.prev = proc, None

    def tick(self, now: float, s: dict, own_us: int = 0):
        total = stall_total(self.proc)
        prev, self.prev = self.prev, (now, total)
        if total is None or prev is None or prev[1] is None or now <= prev[0]:
            return None
        pct = 100.0 * max(0, total - prev[1] - own_us) / ((now - prev[0]) * 1e6)
        avail, ram = available(self.proc)
        if avail is None or not ram or pct < s["host_stall"] or avail >= s["host_avail"] * ram:
            return None
        return {"stall_pct": round(min(pct, 100.0), 1), "avail_bytes": avail, "total_bytes": ram}


def user_base(root: str, uid: int | None = None) -> str:
    uid = os.getuid() if uid is None else uid
    return os.path.join(root, f"user.slice/user-{uid}.slice/user@{uid}.service")


def _dirs(path: str) -> list[str]:
    try:
        return sorted(e.path for e in os.scandir(path) if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def unit_dirs(root: str, names, uid: int | None = None) -> dict[str, str]:
    """{unit: cgroup dir} of this user's running units among `names`, looked for where systemd puts them."""
    base, out = user_base(root, uid), {}
    for n in names:
        for parent in ("shoal.slice", "app.slice", ""):
            d = os.path.join(base, parent, n)
            if os.path.isdir(d):
                out[n] = d
                break
    return out


def others(root: str, uid: int | None = None) -> list[tuple[int, str]]:
    """[(bytes held, name)] of everything outside `shoal-jobs.slice`, largest first: this user's units, session slice,
    containers and login scopes, every other user's slice, and system.slice."""
    uid = os.getuid() if uid is None else uid
    base, mine = user_base(root, uid), os.path.join(root, "user.slice", f"user-{uid}.slice")
    dirs = [d for d in _dirs(os.path.join(base, "shoal.slice")) if not d.endswith("/shoal-jobs.slice")]
    dirs += _dirs(os.path.join(base, "app.slice")) + _dirs(os.path.join(base, "user.slice"))
    dirs += [d for d in _dirs(mine) if d.endswith(".scope")]
    dirs += [d for d in _dirs(os.path.join(root, "user.slice")) if d != mine]
    dirs.append(os.path.join(root, "system.slice"))
    rows = [(n, os.path.basename(d)) for d in dirs if (n := held(d)) is not None]
    return sorted(rows, reverse=True)


def kill_cgroup(cdir: str) -> tuple[bool, str]:
    """SIGKILL every process of a cgroup through `cgroup.kill`: one write, no process to start, which a host that is out
    of memory may take minutes to do. (done, error text)."""
    try:
        fd = os.open(os.path.join(cdir, "cgroup.kill"), os.O_WRONLY)  # the file is write-only: "r+" is refused
        try:
            os.write(fd, b"1")
        finally:
            os.close(fd)
        return True, ""
    except OSError as exc:
        return False, str(exc)[:200]


def largest_process(cdir: str, proc: str = "/proc", known: dict | None = None) -> dict:
    """The process with the largest RSS in a cgroup: {"pid", "rss_mib", "comm", "cwd", "owner"}; {} when none can be
    read. `owner` is the role it works for (priority.identify), or the Claude session in its environment; a command run
    from an OpenCode server carries neither, so its working directory is what tells it apart. `known` is the last answer:
    the same process is not looked up again."""
    page, best = os.sysconf("SC_PAGE_SIZE"), (0, 0)
    for dirpath, _dirs_, _files in os.walk(cdir):
        for pid in _read(os.path.join(dirpath, "cgroup.procs")).split():
            f = _read(os.path.join(proc, pid, "statm")).split()
            if len(f) > 1 and f[1].isdigit():
                best = max(best, (int(f[1]) * page, int(pid)))
    rss, pid = best
    if not pid:
        return {}
    if known and known.get("pid") == pid:
        return dict(known, rss_mib=round(rss / MIB))
    return describe(pid, rss, proc)


def describe(pid: int, rss: int, proc: str = "/proc") -> dict:
    """One process as `largest_process` reports it."""
    out = {"pid": pid, "rss_mib": round(rss / MIB), "comm": _read(os.path.join(proc, str(pid), "comm")).strip()[:32]}
    try:
        out["cwd"] = os.readlink(os.path.join(proc, str(pid), "cwd"))[:200]
    except OSError:
        pass
    if proc == "/proc":
        try:
            import priority
            slug, _how = priority.identify(pid)
            sess = "" if slug else priority._environ(pid).get("CLAUDE_CODE_SESSION_ID", "")[:8]
            if slug or sess:
                out["owner"] = slug or f"session {sess}"
        except Exception:  # noqa: BLE001 - a name is a help, never a need
            pass
    return out


class Sessions:
    """The session units against their limits, across ticks: `tick()` returns ({unit: {"use", "max", "oom", "top"}},
    [events]), sizes in MiB. `top` is there while the unit holds NEAR_FRAC of its limit."""

    def __init__(self, root: str, proc: str = "/proc", uid: int | None = None):
        self.root, self.proc, self.uid = root, proc, uid
        self.near: set[str] = set()
        self.oom: dict[str, int] = {}
        self.last_top: dict[str, dict] = {}

    def tick(self, names) -> tuple[dict, list[dict]]:
        out, evs = {}, []
        for unit, d in unit_dirs(self.root, names, self.uid).items():
            use, mx = held(d), _int(_read(os.path.join(d, "memory.max")))
            if use is None:
                continue
            row = {"use": round(use / MIB)}
            kills = next((_int(ln.split()[1]) for ln in _read(os.path.join(d, "memory.events")).splitlines()
                          if ln.startswith("oom_kill ")), None)
            if mx:
                row["max"] = round(mx / MIB)
                if use >= NEAR_FRAC * mx:
                    row["top"] = self.last_top[unit] = largest_process(d, self.proc, self.last_top.get(unit))
                    if unit not in self.near:
                        self.near.add(unit)
                        evs.append({"kind": "session-near", "unit": unit, **row})
                elif use < NEAR_REARM_FRAC * mx:
                    self.near.discard(unit)
                    self.last_top.pop(unit, None)
            if kills is not None:
                row["oom"] = kills
                if kills > self.oom.get(unit, kills):
                    evs.append({"kind": "session-oom", "unit": unit, "kills": kills - self.oom[unit], **row,
                                "top": row.get("top") or self.last_top.get(unit) or {}})
                self.oom[unit] = kills
            out[unit] = row
        return out, evs


def earlyoom_kills(since: float) -> dict[int, tuple[str, int]]:
    """{pid: (signal, RSS in MiB)} of what earlyoom ended since `since`, from its journal; {} where it does not run or this
    user may not read the system journal."""
    try:
        r = subprocess.run(["journalctl", "-u", "earlyoom", "--since", f"@{int(since)}", "-o", "cat", "--no-pager"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {int(m[2]): (m[1], int(m[3])) for m in EARLYOOM_RE.finditer(r.stdout)}


OOMD_RE = re.compile(r"Killed \S*/(\S+)\.service due to memory pressure for \S+ being ([\d.]+)%")


def oomd_kills(since: float) -> dict[str, float]:
    """{unit: the pressure in percent it was killed at} of what systemd-oomd ended since `since`, from its journal; {} where it
    does not run or this user may not read the system journal."""
    try:
        r = subprocess.run(["journalctl", "-u", "systemd-oomd", "--since", f"@{int(since)}", "-o", "cat", "--no-pager"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {m[1]: float(m[2]) for m in OOMD_RE.finditer(r.stdout)}


class Outside:
    """The large processes beside the jobs, across ticks (module doc). `tick` takes the sampler's largest processes
    (resource_usage.top_processes) and returns (events, vanished): `vanished` lists the job processes that went away while
    the host was short, each {"pid", "unit", "rss_mib", "ts", "avail_bytes", "total_bytes", "top"}, for
    slice_guard.SliceGuard.explain_kill to look up."""

    def __init__(self, proc: str = "/proc"):
        self.proc = proc
        self.marked: dict[tuple[int, str], dict] = {}
        self.told: dict[tuple[str, str], float] = {}
        self.jobs: dict[int, dict] = {}
        self.low: list[tuple[float, int]] = []

    def _stat(self, pid: int) -> tuple[int, str]:
        """(controlling terminal, start time) of a process; a terminal of -1 when it cannot be read."""
        f = _read(os.path.join(self.proc, str(pid), "stat")).rpartition(")")[2].split()
        return (int(f[4]), f[19]) if len(f) > 19 else (-1, "")

    def _of_editor(self, pid: int) -> bool:
        """Whether a process is an editor's remote server or was started by one (a language server)."""
        for _ in range(12):
            if pid <= 1:
                return False
            if _read(os.path.join(self.proc, str(pid), "comm")).strip().startswith(EDITORS):
                return True
            f = _read(os.path.join(self.proc, str(pid), "stat")).rpartition(")")[2].split()
            pid = int(f[1]) if len(f) > 1 else 0
        return False

    def _mark(self, pid: int) -> bool:
        path = os.path.join(self.proc, str(pid), "oom_score_adj")
        try:
            if int(_read(path) or 0) < OUTSIDE_ADJ:  # raising one's own needs no privilege; it is never lowered
                with open(path, "w") as fh:
                    fh.write(str(OUTSIDE_ADJ))
            return True
        except (OSError, ValueError):
            return False

    def is_outside(self, p: dict, units) -> tuple[bool, str]:
        """(whether a process is an agent's command outside every job unit, its start time): in a unit that holds agent
        sessions, or in a login scope with no terminal, which is how a command over ssh runs. What a person started at a
        terminal, their editor, a service of its own and a container are left alone."""
        parts = p["cg"].split("/")
        if p["uid"] != os.getuid() or p["comm"] in CLIENTS or any(x.startswith("docker-") for x in parts):
            return False, ""
        tty, start = self._stat(p["pid"])
        login = any(x.startswith("session-") and x.endswith(".scope") for x in parts)
        return bool(start) and (any(u in parts for u in units) or (login and tty == 0 and not self._of_editor(p["pid"]))), start

    def tick(self, now: float, procs: list[dict], units, limit_gib: float) -> tuple[list[dict], list[dict]]:
        evs, big = [], {}
        for p in procs:
            if not limit_gib or p["rss_mib"] < limit_gib * 1024:
                continue
            out, start = self.is_outside(p, units)
            if not out:
                continue
            key = (p["pid"], start)
            if key not in self.marked:
                top = describe(p["pid"], p["rss_mib"] * MIB, self.proc)
                self.marked[key] = top
                raised, what = self._mark(p["pid"]), (top["comm"], top.get("cwd", ""))
                if now - self.told.get(what, float("-inf")) >= OUTSIDE_REPEAT_S:
                    self.told[what] = now
                    evs.append({"kind": "outside", "unit": f"pid-{p['pid']}", "top": top, "raised": raised})
            self.marked[key]["rss_mib"] = p["rss_mib"]
            big[key] = self.marked[key]
        self.marked = big
        return evs, self._vanished(now, procs, big)

    def _vanished(self, now: float, procs: list[dict], big: dict) -> list[dict]:
        avail, ram = available(self.proc)
        if avail is not None:
            self.low.append((now, avail))
        self.low = [x for x in self.low if now - x[0] <= KILL_LOOK_BACK_S]
        lowest = min((v for _t, v in self.low), default=None)
        gone = [j for pid, j in self.jobs.items() if not os.path.isdir(os.path.join(self.proc, str(pid)))]
        out = []
        if gone and ram and lowest is not None and lowest < KILL_AVAIL_FRAC * ram:
            out = [dict(j, avail_bytes=lowest, total_bytes=ram) for j in gone]
        top = max(big.values(), key=lambda t: t["rss_mib"], default={})
        self.jobs = {}
        for p in procs:
            rest = p["cg"].partition("shoal-jobs.slice/")[2]
            unit = rest.split("/")[0]
            if rest and unit.endswith(".service") and p["rss_mib"] >= KILL_MIN_MIB:
                self.jobs[p["pid"]] = {"pid": p["pid"], "unit": unit[:-len(".service")], "rss_mib": p["rss_mib"], "ts": now,
                                       "top": dict(top)}
        return out


def events_path(directory, host: str) -> str:
    return os.path.join(str(directory), host, "memory-events.jsonl")


def append_event(directory, host: str, ev: dict) -> None:
    path = events_path(directory, host)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        fh.write(json.dumps(ev, separators=(",", ":")) + "\n")
    lines = _read(path).splitlines()
    if len(lines) > 2 * EVENTS_KEEP:
        tmp = f"{path}.tmp"
        with open(tmp, "w") as fh:
            fh.write("\n".join(lines[-EVENTS_KEEP:]) + "\n")
        os.replace(tmp, path)


def events(directory, host: str, since: float) -> list[dict]:
    out = []
    for line in _read(events_path(directory, host)).splitlines():
        try:
            e = json.loads(line)
            if float(e["ts"]) >= since and e.get("kind"):
                out.append(e)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


def last_record_age(directory, host: str, now: float | None = None):
    """Seconds since the sampler last wrote a fast record here, None when it has written none today or yesterday."""
    now, newest = time.time() if now is None else now, None
    for back in (0, 86400):
        day = time.strftime("%Y%m%d", time.gmtime(now - back))
        try:
            m = os.stat(os.path.join(str(directory), host, f"fast-{day}.jsonl")).st_mtime
        except OSError:
            continue
        newest = m if newest is None else max(newest, m)
    return None if newest is None else max(0.0, now - newest)


def _top_text(top: dict) -> str:
    if not top:
        return "its largest process could not be read"
    who = f" of {top['owner']}" if top.get("owner") else ""
    where = f", in {top['cwd']}" if top.get("cwd") else ""
    return f"the largest is {top.get('comm') or '?'} (pid {top.get('pid')}{who}, {top.get('rss_mib', 0) / 1024:.1f} GiB{where})"


def event_text(e: dict) -> str:
    """One event as health reports it."""
    gib = lambda n: f"{(n or 0) / 1024:.1f} GiB"  # noqa: E731
    kind, unit = e.get("kind"), e.get("unit") or "?"
    if kind == "gap":
        return (f"the resource sampler could not write for {round(float(e.get('seconds') or 0))} s: this host was probably "
                f"stalled on memory, and everything on it with it (after it: {e.get('avail_mib', '?')} MiB available, full "
                f"pressure {e.get('full10', '?')}%). The fast records before the gap name the largest processes")
    if kind == "host-short":
        return (f"memory ran out ({gib(e.get('avail_mib'))} available, every task stalled {e.get('stall_pct', '?')}% of the "
                f"time). No job was stopped: {e.get('why') or 'none was the cause'}. Find that command's owner and have it "
                "run as a job unit (`shoal job run`), which has a limit of its own")
    if kind == "session-oom":
        n = int(e.get("kills") or 1)
        return (f"{n} process{'es' if n != 1 else ''} killed at the memory limit of {unit} ({gib(e.get('max'))}), which the "
                f"sessions on this host share: {_top_text(e.get('top') or {})}. That work belongs in a job unit (`shoal job run`)")
    if kind == "outside":
        first = ("if memory runs out it is now ended before any job" if e.get("raised") else
                 "its place in line for the out-of-memory killer could not be changed, so jobs may be ended for it")
        return (f"a command outside every job unit holds {gib((e.get('top') or {}).get('rss_mib'))}: "
                f"{_top_text(e.get('top') or {})}. No limit and no admission check covers it; {first}. Let it run if there is "
                "room, and start the next one with `shoal job run --memory-gib <its size>`, on another host with `--on`")
    if kind == "session-near":
        return (f"{unit}, which the sessions on this host share, holds {gib(e.get('use'))} of its {gib(e.get('max'))} limit: "
                f"{_top_text(e.get('top') or {})}. At the limit the kernel kills the largest process there")
    return f"{kind} {unit}"


def lock_memory() -> str:
    """Keep the pages this process uses in RAM (mlockall, on fault only), so that the one process that can act on a host
    out of memory does not wait for its own code to be read back from disk. Returns what was done."""
    if not sys.platform.startswith("linux"):
        return "not linux"
    soft, _hard = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    if soft != resource.RLIM_INFINITY and soft < LOCK_MIN_BYTES:
        return f"left unlocked (RLIMIT_MEMLOCK {soft} bytes)"
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.mlockall(1 | 2 | 4):  # MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT
            return f"mlockall failed: {os.strerror(ctypes.get_errno())}"
    except (OSError, AttributeError) as exc:
        return f"mlockall unavailable: {str(exc)[:80]}"
    return "locked"
