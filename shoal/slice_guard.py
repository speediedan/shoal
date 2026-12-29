"""slice_guard: stop the job that thrashes `shoal-jobs.slice` before it wedges the host.

The slice's ceilings (jobs.py) bound lane jobs together, but a ceiling that throttles does not end anything: a job at
the slice's MemoryHigh can hold the slice, and then the host, in reclaim (measured 2026-12-12 on a 62 GiB host with
2 GiB swap: a GPU capture sat at the slice ceiling for 20+ minutes, memory PSI full reached 97% while MemAvailable
still read about 20% (hot page cache), until the kernel's global OOM killer fired; later two jobs sat pinned at the
ceiling for one to two hours at full 30 to 60% with their GPUs idle, starving their neighbours). earlyoom acts on
available memory, which never fell far enough, and systemd-oomd cannot watch a user slice on systemd 249.

`resources watch` runs this guard on its fast path (every 2 s, files only but for the stop itself):

- it reads the slice's own `memory.pressure` (the slice's cgroup is systemd's ControlGroup for the slice, looked up
  at most every SLICE_LOOKUP_S, under SHOAL_CGROUP_ROOT or /sys/fs/cgroup);
- when the slice's `full avg10` stays at or above `[jobs] psi_guard_full` (60%) for `psi_guard_seconds` (30 s)
  without a dip, it picks the job unit in the slice with the most reclaim over that window (the child cgroup's
  memory.stat `pgscan` delta), or, with no reclaim count to read, the one with the largest memory.current; never a
  child whose own `memory.pressure` full avg10 reads near zero (below CHILD_STALL_MIN_PCT) when pressures are
  readable: a healthy job beside the stalled one reads near zero itself, and picking it frees the wrong memory
  (2026-12-15, issue #347). When every readable child is near zero it stops nothing; a child whose pressure
  cannot be read is excluded only when a readable stalled child exists. Nor a child that holds under PICK_MIN_FRAC of
  what the largest job holds: a job starting up under a full slice is the one that reclaims, and stopping it frees
  nothing (2026-12-17: a job 12 s old with 9 MB was stopped for the 33 GiB of its three neighbours);
- of the jobs it may pick, one that started in the FRESH_S before goes first when it holds at least FRESH_MIN_FRAC of
  what the picked one holds (the youngest, then the largest): it is what filled the slice, and it loses minutes where
  the other loses its run (2026-12-24: in four of four stops a job 1.5 to 4 min old stood beside the one stopped, which
  had run for up to an hour);
- it waits GONE_SETTLE_S after a job left the slice under pressure before it stops another one: what that job held has
  just come free. systemd-oomd, where it watches the slice, has the same limit and window (2026-12-24: three of four
  stops came one second after its kill, two jobs for one spell). Such a kill is looked up in its journal and
  recorded like earlyoom's (`explain_oomd`), so the job's verdict names it and not a limit of its own;
- it writes why to `<unit>.guard` (jobs.guard_path), so the job's `wait` reads `JOB-VERDICT ... result=guard-stop`
  with the measured pressure, the job's memory peak and what to do, then runs `systemctl --user stop <unit>`;
- at most one stop per `psi_guard_cooldown_s` (300 s), and after a stop the pressure must stay high for a fresh
  window before the next one;
- it does NOT stop anything when the pressure is a job throttled at its OWN unit MemoryHigh, not the slice's or the
  host's: a child's throttling shows in the slice's PSI too (2026-12-13: a CPU fit at its own 6G cap read as 74% slice
  pressure while the slice held 9G of 40G, and was stopped). When the slice's use is below
  `psi_guard_slice_frac` (0.9) of its own ceiling (memory.high, else memory.max), the host's `full avg10` (the cgroup
  root's memory.pressure) is below the threshold, and one or more jobs' memory.events `high` count rose over the window,
  those jobs are told "unit cap too small" (role msg plus operator page, at most once per cooldown per job, record
  `self_throttled`) and none is stopped. The slice's use here excludes reclaimable file cache (`memory.current` less
  `inactive_file` from its memory.stat, clamped at 0; the plain current when stat is unreadable), so file cache
  counted toward the ceiling cannot block the rule; and whatever the slice or the host holds, a child whose own
  full avg10 is at the threshold while its memory.current is at least OWN_CAP_FRAC of its own memory.high explains
  the slice pressure by itself and is told the same way (the stall rule below may still stop it later on its own
  evidence). When any of the three (the slice share, the host check, a rising high count) cannot be read, that
  first rule stops as before;
- it RAISES that job's own cap first, when the slice and the host have the room (raise_cap): MemoryHigh to
  RAISE_STEP (1.5) times its own, for as long as the unit runs (`systemctl --user set-property --runtime`), again after
  each further window it is still throttled. Never past `slice_frac` of the slice's ceiling less what its neighbours
  use, nor, for a GPU job, past `[jobs] gpu_job_slice_frac` of it (unless `--admit-over-slice` waived that), nor into
  the last HOST_KEEP_FRAC of the host's RAM; MemoryMax keeps its distance above MemoryHigh, below the slice's own
  MemoryMax. Its role is told the new size and to declare it next time; the operator is not paged, since nothing is left
  to do (2026-12-16: the third research GPU job in two days to stall at the size it had declared, its GPU idle, beside
  half a slice free, until the operator raised it by hand). Without the room, or with `[jobs] psi_guard_raise = false`,
  the role and the operator are told as above, with the reason;
- it raises a job stalled at its own cap also while the slice as a whole is calm (`job_tick`): the slice's `full` counts
  only the time that nothing in it runs, so working neighbours hide the one that stands still (2026-12-17: a job loading
  a model at its 14 GiB cap was stalled 48% of the time for 13 min, beside 36 GiB of free slice, and the slice read
  19%). The job's own full avg10 at CHILD_RAISE_PCT for `psi_guard_seconds`, at its cap and with its `high` count
  rising. This rule only raises: where there is no room nobody is told (health's `job-throttled` says it after a while);
- where the slice is full as well (its effective use at `psi_guard_slice_frac` of its ceiling or more), no raise is possible and
  the pressure does not end by telling: it STOPS the job stalled at its own cap (`no_room`; its own full avg10 at the
  threshold, never a critical one). 2026-12-25: a job 4 min old stood at 15.7 GiB of its 14 GiB cap in a full slice, its
  role was told, and 8 s later systemd-oomd ended a neighbour that held 24 GiB and was at no limit of its own;
- it STOPS a job that is stalled at its own cap under host pressure (2026-12-14: two GPU jobs that offloaded model
  layers to CPU RAM sat at their own MemoryHigh for 20 to 100 minutes with their GPUs at 0% and no log output, the
  host's memory PSI full avg300 near 22% for an hour, and the rule above never fired because the slice's avg10 stayed
  under 60%). All must hold: the host's `full avg300` (the cgroup root's memory.pressure) above
  `psi_guard_stall_full` (15%) for `psi_guard_stall_min` (10 min) without a dip; the job's memory.events `high`
  count rose over that window and its memory.current is at least OWN_CAP_FRAC of its own memory.high; every GPU it
  holds (unit_gpus) read under gpu_watch.IDLE_UTIL_PCT in every `resources watch` sample over the window, with the
  samples covering it; and its log has not been written for `psi_guard_stall_log_min` (10 min). Idle GPUs and a
  quiet log alone prove nothing (a healthy CPU-offloaded job is PCIe-bound and reads near 0% GPU, and a healthy
  capture can print nothing for an hour), so the host's sustained pressure is the discriminator and all three are
  ANDed; a job with a long quiet phase should print a progress line every few minutes. Anything it cannot read (no
  samples, no GPUs it can tie to the job, no log) stops nothing. These checks run at most every STALL_CHECK_S, the stop shares
  the cooldown above, and the record (`stall`: true) says why, so the job's `wait`, its role and the operator read
  that the guard stopped it as stalled and what to relaunch with;
- it STOPS the largest job when the HOST is about to stall and that job is what fills it (`host_tick`, the rule in
  host_memory.HostShort; it reads no window, since the first seconds are all there are). The time jobs spent stalled at
  their OWN memory.high, or the whole slice at its, is no stall of the host (OwnStalls), unless a job holds HOST_FILL_FRAC of RAM
  or more: then it is what fills the host, cap or not. For the slice's limit the host must also have HOST_LOW_FRAC of RAM left. Only a job holding at least
  HOST_JOB_MIN_FRAC of RAM and more than anything outside the slice (host_memory.others: sessions' units, containers,
  other users) is stopped, and through `cgroup.kill`, since starting a process is what such a host cannot do. Otherwise
  nothing is stopped and the tick carries `host_short`, which health pages: on 2026-12-16 four of four spells came from
  commands run inside a session, and the largest job (at one of them 2.5 GiB of 62) would have been stopped for nothing;
  on 2026-12-12 a 35 GiB job was the cause, under three minutes before the host stopped answering for twenty. Its stops wait HOST_SETTLE_S
  for the last one to free its memory, not the cooldown. `[jobs] host_guard = false` turns it off;
- it EXPLAINS a job that the host's own killer ended (`explain_kill`): a job process that vanished while the host was short
  (host_memory.Outside) is looked up in earlyoom's journal, and the job gets the same record, so that its verdict names the
  killer and what held the most memory instead of an exit code 143 that reads like a stop by hand;
- it tells the job's role (a ledger msg) and the operator (a health page), and emits a `job-guard-stop` event.

Only a direct child of the slice whose name is a job unit (`shoal-*.service`) is ever stopped: never the slice itself,
a session, a watcher or anything outside the slice. `[jobs] psi_guard = false` turns it off.
"""
from __future__ import annotations

import calendar
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import host_memory  # noqa: E402
import jobs  # noqa: E402

SLICE_LOOKUP_S = 300.0  # how long a looked-up slice cgroup path is trusted before systemd is asked again
SLICE_RETRY_S = 60.0    # how often systemd is asked while the slice is not found (not running yet, or restarted)
STALL_CHECK_S = 30.0    # how often a sustained host-pressure spell re-reads the jobs (samples, logs, /proc)
OWN_CAP_FRAC = 0.9      # a job at or above this share of its own memory.high is at its cap
CHILD_STALL_MIN_PCT = 1.0  # a child's own full avg10 below this reads as not stalled (never picked, issue #347)
FRESH_MIN_FRAC = 0.5    # a job that just started goes before the picked one when it holds this share of what that one holds
GONE_SETTLE_S = 15.0    # how long after a job left a slice under pressure the next stop waits for its memory to come back
PICK_MIN_FRAC = 0.1     # ... and one holding less than this share of the largest job's memory frees nothing: not picked
RAISE_STEP = 1.5        # how far one raise lifts a throttled job's own memory.high
CHILD_RAISE_PCT = 25.0  # a job's own full avg10 from which it is raised whatever the slice's reads (job_tick)
RAISE_MIN = 1 << 30     # a raise smaller than this frees nothing worth a mail: told as before
HOST_JOB_MIN_FRAC = 0.1  # a job holding less of the host's RAM than this is never why the host is short
HOST_FILL_FRAC = 0.4    # ... and one holding this much fills the host even while it is at its own cap
HOST_LOW_FRAC = 0.15    # below this share of RAM available, time the jobs stood at the slice's own limit counts as the host's
FRESH_S = 600.0         # a stop names the jobs that started this shortly before it
HOST_SETTLE_S = 15.0    # how long after a stop the host rule waits for the memory to come back
KILL_LOOKS = 3          # how often earlyoom's journal is read for one vanished job process ...
KILL_LOOK_S = 2.0       # ... and how long between two looks
KILL_END_S = 10.0       # a job that still runs this long after it lost a process goes on: it keeps no record
HOST_KEEP_FRAC = 0.1    # the share of the host's RAM a raise leaves available
GPU_SELECTORS = ("CUDA_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES")


def _read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return ""


def _int(text: str):
    t = (text or "").strip()
    return int(t) if t.isdigit() else None


def pgscan(child: str):
    """The cgroup's memory.stat `pgscan` (pages scanned for reclaim, a running count), or None when not reported."""
    for line in _read(os.path.join(child, "memory.stat")).splitlines():
        k, _, v = line.partition(" ")
        if k == "pgscan":
            return _int(v)
    return None


def high_events(child: str):
    """The cgroup's memory.events `high` (times it was throttled at its own memory.high), or None when not reported."""
    for line in _read(os.path.join(child, "memory.events")).splitlines():
        k, _, v = line.partition(" ")
        if k == "high":
            return _int(v)
    return None


def memory_stat(cdir: str) -> dict:
    """The cgroup's memory.stat as {key: bytes} for the keys reported, {} when unreadable."""
    out = {}
    for line in _read(os.path.join(cdir, "memory.stat")).splitlines():
        k, _, v = line.partition(" ")
        n = _int(v)
        if n is not None:
            out[k] = n
    return out


def child_full10(cdir: str):
    """The cgroup's own memory.pressure full avg10 (percent), or None when not reported."""
    psi = jobs.parse_pressure(_read(os.path.join(cdir, "memory.pressure")))
    return (psi.get("full") or {}).get("avg10")


def slice_use(d: str):
    """(effective use, ceiling) for the slice at `d`: memory.current less the reclaimable `inactive_file`
    (clamped at 0; the plain current when memory.stat reports no inactive_file), and memory.high else
    memory.max. Effective use is None when memory.current is unreadable. File cache counted in the raw
    current once blocked the own-cap rule on a slice whose pressure came from one throttled job (#347)."""
    ceiling = limit(os.path.join(d, "memory.high")) or limit(os.path.join(d, "memory.max"))
    cur = _int(_read(os.path.join(d, "memory.current")))
    if cur is None:
        return None, ceiling
    inactive = memory_stat(d).get("inactive_file")
    return (max(0, cur - inactive) if inactive is not None else cur), ceiling


def limit(path: str):
    """A cgroup memory limit file: bytes, or None for "max" (no limit) or an unreadable file."""
    return _int(_read(path))


def critical(cdir: str) -> bool:
    """Whether a job runs as `job run --critical`: only those units are given a memory.low."""
    return bool(limit(os.path.join(cdir, "memory.low")))


def is_job_unit(name: str) -> bool:
    """A child cgroup the guard may stop: a job unit (`shoal-<sid>-<slug>-<name>.service`, jobs.unit_name)."""
    return (name.startswith(jobs.UNIT_PREFIX + "-") and name.endswith(".service")
            and "/" not in name and name != jobs.JOBS_SLICE)


def cgroup_pids(cdir: str) -> set[int]:
    """Every pid in the cgroup and the cgroups below it (cgroup.procs)."""
    out: set[int] = set()
    for dirpath, _dirs, _files in os.walk(cdir):
        out.update(int(x) for x in _read(os.path.join(dirpath, "cgroup.procs")).split() if x.isdigit())
    return out


def pid_selectors(proc: str, pid: int) -> dict[str, str]:
    """The GPU device selectors set in a process's environment ({} when unreadable or none is set)."""
    try:
        with open(os.path.join(proc, str(pid), "environ"), "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    out = {}
    for item in raw.split(b"\0"):
        k, _, v = item.decode("utf-8", "replace").partition("=")
        if k in GPU_SELECTORS:
            out[k] = v
    return out


def unit_gpus(cdir: str, meta: dict, sample: dict, proc: str = "/proc") -> list[str]:
    """The GPU uuids the job in `cdir` holds, from the newest `resources watch` sample: the devices of each GPU lease
    whose pid is in the job's cgroup, and the uuids its processes' device selectors name. A job known to use GPUs
    whose devices cannot be told apart (index selectors, or the meta's `gpus` or placement demand and nothing else)
    holds every GPU in the sample: its GPUs are idle only when all are. [] for a job with no sign of a GPU, or one
    whose selectors hide every device (CPU-only work)."""
    known = [str(g.get("uuid")) for g in sample.get("gpus") or [] if g.get("uuid")]
    pids = cgroup_pids(cdir)
    held: set[str] = set()
    for lease in sample.get("leases") or []:
        if lease.get("gpu_reserved") and isinstance(lease.get("pid"), int) and lease["pid"] in pids:
            held.update(str(d) for d in lease.get("devices") or [])
    opaque = False
    for pid in sorted(pids)[:64]:
        for v in pid_selectors(proc, pid).values():
            for tok in (t.strip() for t in v.split(",")):
                if not tok:
                    continue
                match = [u for u in known if u.lower() == tok.lower() or u.lower() == f"gpu-{tok.lower()}"]
                if match:
                    held.update(match)
                else:
                    opaque = True
    if held:
        return sorted(u for u in held if u in known) or sorted(held)
    demand = ((meta.get("placement") or {}).get("demand") or {}) if isinstance(meta, dict) else {}
    if opaque or (meta or {}).get("gpus") or demand.get("gpus"):
        return known
    return []


def stop_unit(unit: str) -> tuple[bool, str]:
    """`systemctl --user stop <unit>`: (stopped, error text)."""
    try:
        r = jobs._systemctl("stop", unit)
    except (OSError, Exception) as exc:  # noqa: BLE001 - a failed stop is reported, never raised into the sampler
        return False, str(exc)[:200]
    return r.returncode == 0, (r.stderr or r.stdout or "").strip()[-200:]


def set_unit_memory(unit: str, high: int, mx: int | None) -> tuple[bool, str]:
    """Set a running unit's MemoryHigh (and MemoryMax, when given) until it ends: (done, error text)."""
    props = [f"MemoryHigh={high}"] + ([f"MemoryMax={mx}"] if mx else [])
    try:
        r = jobs._systemctl("set-property", "--runtime", f"{unit}.service", *props)
    except (OSError, Exception) as exc:  # noqa: BLE001 - a failed raise is reported, never raised into the sampler
        return False, str(exc)[:200]
    return r.returncode == 0, (r.stderr or r.stdout or "").strip()[-200:]


def host_memory_now() -> dict:
    import resource_usage
    return resource_usage.memory_observation()


class OwnStalls:
    """What jobs at their own memory.high add to the host's stall clock: `tick(d, kids, ram)` returns the microseconds they
    stood fully stalled since the last tick, summed. The running totals of all jobs are read each tick, so that the first
    tick at a cap has a base; one whose files cannot be read, or that holds HOST_FILL_FRAC of RAM, explains nothing.

    The same holds for the slice at ITS memory.high (2026-12-17: three jobs declared 43 GiB in a 32 GiB slice, the host had
    15.6 GiB left, and the largest job was killed at once "because the HOST ran out of memory"): its stalled time is the
    slice rule's to judge, over its window, while the host has HOST_LOW_FRAC of RAM available and no job holds
    HOST_FILL_FRAC; and whatever a job holds where the host would keep HOST_LOW_FRAC even with the slice grown to its
    MemoryMax (2026-12-25: 88 GiB of a slice of 88 left 28 of 123 GiB available, one tick stood still, and a capture that
    held 50 GiB after 3 hours was killed for the host)."""

    def __init__(self):
        self.prev: dict[str, int] = {}
        self.slice_prev: int | None = None

    def at_slice_limit(self, d: str, kids: list[str], ram: int | None, avail: int | None) -> int:
        """The microseconds since the last tick the whole slice stood stalled at its own memory.high, else 0."""
        total = host_memory.full_total(os.path.join(d, "memory.pressure"))
        prev, self.slice_prev = self.slice_prev, total
        if total is None or prev is None or total <= prev or not ram or avail is None or avail < HOST_LOW_FRAC * ram:
            return 0
        high, cur = limit(os.path.join(d, "memory.high")), _int(_read(os.path.join(d, "memory.current")))
        if not high or cur is None or cur < OWN_CAP_FRAC * high:
            return 0
        smax = limit(os.path.join(d, "memory.max"))
        if smax and avail - max(0, smax - cur) >= HOST_LOW_FRAC * ram:
            return total - prev  # however it is filled, the slice cannot take the host's last memory
        held = [host_memory.held(os.path.join(d, k)) for k in kids]
        return 0 if any(h is None or h >= HOST_FILL_FRAC * ram for h in held) else total - prev

    def tick(self, d: str, kids: list[str], ram: int | None, avail: int | None = None) -> int:
        whole = self.at_slice_limit(d, kids, ram, avail)
        prev, self.prev, us = self.prev, {}, 0
        for k in kids:
            cdir = os.path.join(d, k)
            total = host_memory.full_total(os.path.join(cdir, "memory.pressure"))
            if total is None:
                continue
            self.prev[k] = total
            if total <= prev.get(k, total):
                continue
            high, cur = limit(os.path.join(cdir, "memory.high")), _int(_read(os.path.join(cdir, "memory.current")))
            held = host_memory.held(cdir)
            if high and cur is not None and cur >= OWN_CAP_FRAC * high and held is not None and ram \
                    and held < HOST_FILL_FRAC * ram:
                us += total - prev[k]
        return max(us, whole)


class SliceGuard:
    """The guard's state across fast-path ticks. `tick(now)` returns {"psi": {...}} each tick the slice is readable
    (for the fast record), plus "stop": the record of a stop made this tick. `stop` and `notify` are injectable
    (tests); by default the stop is systemctl and the notice runs in a background thread so a slow ledger push never
    delays the next sample."""

    def __init__(self, root: str | None = None, settings=None, stop=None, notify=None, lookup=None, samples=None,
                 proc: str = "/proc", set_memory=None, memory=None, kill=None, uid: int | None = None, kills=None, spawn=None,
                 oomd=None):
        self.root = (root or jobs.cgroup_root()).rstrip("/")
        self._samples = samples or default_samples
        self.proc = proc
        self._settings = settings or config.jobs_psi_guard
        self._stop = stop or stop_unit
        self._notify = notify or (lambda rec: threading.Thread(target=notify_owner, args=(rec,), daemon=True,
                                                               name="slice-guard-notify").start())
        self._lookup = lookup or jobs.slice_cgroup
        self._set_memory = set_memory or set_unit_memory
        self._memory = memory or host_memory_now
        self._kill = kill or host_memory.kill_cgroup
        self.uid = uid
        self._kills = kills or host_memory.earlyoom_kills
        self._oomd = oomd or host_memory.oomd_kills
        self._spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True, name="slice-guard-kill").start())
        self.short = host_memory.HostShort(proc)
        self.own_stalls = OwnStalls()
        self.cg, self.cg_at = "", None
        self.last_stop = None
        self.stops = 0
        self.told_at: dict[str, float] = {}  # unit -> when its owner was last told "unit cap too small"
        self.child_since: dict[str, tuple[float, int | None]] = {}  # child stalled by itself -> (since when, high count)
        self.reset()
        self.stall_reset()

    def stall_reset(self):
        self.stall_since = None          # when the host's full avg300 rose above psi_guard_stall_full
        self.stall_max = 0.0
        self.stall_checked = None        # when the jobs were last read for a stall
        self.stall_seen: dict[str, tuple[float, int | None]] = {}  # child -> (first read in the spell, high count)

    def reset(self):
        self.above_since = None
        self.base: dict[str, int] = {}   # child -> pgscan when the window opened
        self.high_base: dict[str, int] = {}  # child -> memory.events high when the window opened
        self.peak: dict[str, int] = {}   # child -> the largest memory.current seen in the window
        self.full_max = 0.0
        self.last_kids: set[str] = set()  # the jobs of the last tick under pressure
        self.gone_at = None              # when a job last left the slice under pressure

    def slice_dir(self, now: float) -> str:
        """The slice's cgroup dir under the root, "" while it is unknown. systemd is asked at most every
        SLICE_LOOKUP_S, or every SLICE_RETRY_S while the slice is unknown or its dir is gone; a failed lookup (no
        process could start on a host short of memory) keeps the path last found."""
        age = None if self.cg_at is None else now - self.cg_at
        missing = not self.cg or not os.path.isdir(self.root + self.cg)
        if age is None or age >= SLICE_LOOKUP_S or (missing and age >= SLICE_RETRY_S):
            found = self._lookup()
            self.cg_at = now
            if found:
                self.cg = found
        return self.root + self.cg if self.cg else ""

    def children(self, d: str) -> list[str]:
        try:
            return sorted(e.name for e in os.scandir(d) if e.is_dir(follow_symlinks=False) and is_job_unit(e.name))
        except OSError:
            return []

    def tick(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        s = self._settings()
        if not s.get("enabled", True):
            self.reset()
            self.stall_reset()
            return {}
        acted = self.host_tick(s, now)  # before anything that asks systemd: it needs files only
        if acted:
            return acted
        d = self.slice_dir(now)
        stalled = self.stall_tick(d, s, now) if d else None
        psi = jobs.parse_pressure(_read(os.path.join(d, "memory.pressure"))) if d else {}
        full = (psi.get("full") or {}).get("avg10")
        if full is None:
            self.reset()
            return {"stop": stalled} if stalled else {}
        out = {"psi": {"some10": (psi.get("some") or {}).get("avg10"), "full10": full}}
        if stalled:
            out["stop"] = stalled
            return out
        kids = self.children(d)
        for k in sorted(self.last_kids - set(kids)):  # also on the tick whose pressure already fell for it
            self.gone_at = now
            self.explain_oomd(k[:-len(".service")], self.peak.get(k), now)
        if full < s["full"]:
            self.reset()
            raised = self.job_tick(d, kids, s, now)
            if raised:
                out["self_throttled"] = raised
            return out
        if self.above_since is None:
            self.above_since = now
            self.base = {k: v for k in kids if (v := pgscan(os.path.join(d, k))) is not None}
            self.high_base = {k: v for k in kids if (v := high_events(os.path.join(d, k))) is not None}
        self.full_max = max(self.full_max, full)
        self.last_kids = set(kids)
        for k in kids:
            cur = _int(_read(os.path.join(d, k, "memory.current")))
            if cur is not None:
                self.peak[k] = max(self.peak.get(k, 0), cur)
        held = now - self.above_since
        out["psi"]["above_s"] = round(held, 1)
        if held < s["seconds"]:
            return out
        own = self.own_cap(d, kids, s)
        for k in self.own_cap_explained(d, kids, s):
            if k not in own:
                own.append(k)
        if own:
            stuck = self.no_room(d, own, s)
            told = self.tell_own_cap(d, own, s, now, held, raise_only=bool(stuck))
            if told:
                out["self_throttled"] = told
            elif stuck:  # the window stays open: tried again each tick until a raise, a stop or the end of the pressure
                if (self.last_stop is None or now - self.last_stop >= s["cooldown_s"]) and (
                        self.gone_at is None or now - self.gone_at >= GONE_SETTLE_S):
                    out["stop"] = self.act(d, (stuck, "own-cap", limit(os.path.join(d, stuck, "memory.high"))), s, now, held)
                return out
            self.reset()  # a fresh window: the slice is not what holds the pressure
            return out
        if self.last_stop is not None and now - self.last_stop < s["cooldown_s"]:
            return out
        if self.gone_at is not None and now - self.gone_at < GONE_SETTLE_S:
            return out
        pick = self.pick(d, kids, now)
        if pick is None:
            return out
        out["stop"] = self.act(d, pick, s, now, held)
        return out

    def host_tick(self, s: dict, now: float) -> dict:
        """The host rule (module doc): {"stop": record} when it stopped the job that fills the host, {"host_short": ...}
        when the host is short and no job is why, else {}."""
        d = os.path.join(host_memory.user_base(self.root, self.uid), "shoal.slice", jobs.JOBS_SLICE)
        kids = self.children(d) if s.get("host", True) else []
        avail, ram = host_memory.available(self.proc)
        own_us = self.own_stalls.tick(d, kids, ram, avail) if kids else 0
        short = self.short.tick(now, s, own_us)
        if not short or not s.get("host", True) or (self.last_stop is not None and now - self.last_stop < HOST_SETTLE_S):
            return {}
        held = [(host_memory.held(os.path.join(d, k)) or 0, k) for k in kids]
        mine = max(held, default=(0, ""))
        rest = host_memory.others(self.root, self.uid)
        top, name = rest[0] if rest else (0, "")
        ev = {"stall_pct": short["stall_pct"], "avail_bytes": short["avail_bytes"], "total_bytes": short["total_bytes"]}
        least = HOST_JOB_MIN_FRAC * short["total_bytes"]
        if mine[1] and mine[0] >= least and mine[0] >= top:
            if critical(os.path.join(d, mine[1])):  # another job that holds enough goes first
                mine = max([x for x in held if x[0] >= least and not critical(os.path.join(d, x[1]))], default=mine)
            return {"stop": self.act(d, (mine[1], "host", 0), s, now, 0, dict(ev, host_short=True, held_bytes=mine[0]),
                                     stop=lambda child: self.kill_job(d, child))}
        why = f"{name} holds {jobs.gib(top)}" if top > mine[0] else "nothing here holds much of it"
        if mine[1]:
            why += f", the largest job {jobs.gib(mine[0])}"
        return {"host_short": dict(ev, why=why)}

    def kill_job(self, d: str, child: str) -> tuple[bool, str]:
        ok, err = self._kill(os.path.join(d, child))
        return (ok, err) if ok else self._stop(child)

    def stall_tick(self, d: str, s: dict, now: float):
        """The stalled-job rule (module doc): the stop record when it stopped a job this tick, else None. One file
        read per tick while the host is calm; the jobs are read at most every STALL_CHECK_S while it is not."""
        host = jobs.parse_pressure(_read(os.path.join(self.root, "memory.pressure")))
        f300 = (host.get("full") or {}).get("avg300")
        if f300 is None or f300 <= s["stall_full"]:
            self.stall_reset()
            return None
        if self.stall_since is None:
            self.stall_since = now
        self.stall_max = max(self.stall_max, f300)
        if self.stall_checked is not None and now - self.stall_checked < STALL_CHECK_S:
            return None
        self.stall_checked = now
        kids = self.children(d)
        for k in kids:
            if k not in self.stall_seen:
                self.stall_seen[k] = (now, high_events(os.path.join(d, k)))
        win = s["stall_min"] * 60
        held = now - self.stall_since
        if held < win or (self.last_stop is not None and now - self.last_stop < s["cooldown_s"]):
            return None
        samples = None
        for k in kids:
            if samples is None:
                try:
                    samples = self._samples(now - win - STALL_CHECK_S)
                except Exception:  # noqa: BLE001 - no samples: nothing is shown idle
                    samples = []
            why = self.stalled(d, k, s, now, win, samples)
            if why:
                why.update(stall=True, threshold=s["stall_full"], window_s=round(win), host_full300=f300,
                           host_full300_max=round(self.stall_max, 1))
                self.stall_seen.pop(k, None)
                return self.act(d, (k, "stall", 0), s, now, held, why)
        return None

    def stalled(self, d: str, child: str, s: dict, now: float, win: float, samples: list[dict]) -> dict | None:
        """The evidence that `child` is stalled at its own cap ({"gpus", "gpu_util_max", "log_silent_s",
        "unit_high_bytes"}), or None when any part is missing or fails."""
        from gpu_watch import COVER_S, IDLE_UTIL_PCT, STALE_S
        cdir = os.path.join(d, child)
        seen_at, base = self.stall_seen.get(child, (now, None))
        high, cur, ev = limit(os.path.join(cdir, "memory.high")), _int(_read(os.path.join(cdir, "memory.current"))), \
            high_events(cdir)
        if (not high or cur is None or cur < OWN_CAP_FRAC * high or ev is None or base is None or ev <= base
                or now - seen_at < win):
            return None
        unit = child[:-len(".service")]
        owner = jobs.unit_owner(unit)
        meta = owner.get("meta") or {}
        log = meta.get("log") or jobs.remote_paths(unit, os.path.expanduser("~"))["log"]
        try:
            silent = now - os.stat(log).st_mtime
        except OSError:
            return None
        if silent < s.get("stall_log_min", s["stall_min"]) * 60:
            return None
        win_samples = [x for x in samples if float(x.get("ts") or 0) >= now - win]
        if (not win_samples or now - float(win_samples[-1]["ts"]) > STALE_S
                or float(win_samples[0]["ts"]) > now - win + COVER_S):
            return None
        gpus = unit_gpus(cdir, meta, win_samples[-1], self.proc)
        if not gpus:
            return None
        util = []
        for x in win_samples:
            by = {str(g.get("uuid")): g for g in x.get("gpus") or []}
            for u in gpus:
                v = (by.get(u) or {}).get("utilization_pct")
                if not isinstance(v, (int, float)) or v >= IDLE_UTIL_PCT:
                    return None  # busy, or not measured: a missing metric is never read as idle
                util.append(v)
        return {"gpus": gpus, "gpu_util_max": max(util), "log_silent_s": round(silent), "unit_high_bytes": high,
                "high_events_delta": ev - base}

    def own_cap(self, d: str, kids: list[str], s: dict) -> list[str]:
        """The job children throttled at their OWN memory.high over the window, when that (not the slice or the host)
        is what the pressure is: the slice's effective use (slice_use: current less inactive file cache) below
        `slice_frac` of its ceiling, the host's full avg10 below the threshold, and each listed child's
        memory.events `high` count risen. [] when any of it cannot be shown (the guard then stops as before,
        unless own_cap_explained shows a child explaining the pressure by itself)."""
        use, ceiling = slice_use(d)
        if use is None or not ceiling or use >= s.get("slice_frac", 0.9) * ceiling:
            return []
        host = jobs.parse_pressure(_read(os.path.join(self.root, "memory.pressure")))
        hfull = (host.get("full") or {}).get("avg10")
        if hfull is None or hfull >= s["full"]:
            return []
        out = []
        for k in kids:
            v = high_events(os.path.join(d, k))
            if v is not None and k in self.high_base and v > self.high_base[k]:
                out.append(k)
        return out

    def no_room(self, d: str, own: list[str], s: dict) -> str:
        """The self-throttled job to stop because the slice is full too: nothing can be raised, so it stands still and the
        whole slice with it (module doc). "" while the slice's effective use is under `slice_frac` of its ceiling (a raise
        was possible, or something else refused it), or when it cannot be read. The one that holds the most, never a
        critical job."""
        use, ceiling = slice_use(d)
        if use is None or not ceiling or use < s.get("slice_frac", 0.9) * ceiling:
            return ""
        held = []
        for k in own:
            cdir = os.path.join(d, k)
            high, cur = limit(os.path.join(cdir, "memory.high")), _int(_read(os.path.join(cdir, "memory.current")))
            if high and cur is not None and cur >= OWN_CAP_FRAC * high and not critical(cdir) \
                    and (child_full10(cdir) or 0) >= s["full"]:
                held.append((cur, k))
        return max(held, default=(0, ""))[1]

    def own_cap_explained(self, d: str, kids: list[str], s: dict) -> list[str]:
        """Children that explain the slice pressure by themselves, whatever the slice or the host holds: their
        own full avg10 is at the threshold and their memory.current is at least OWN_CAP_FRAC of their own
        memory.high (issue #347: a 12 GiB job at its cap reading 85% full inside a slice whose raw current,
        mostly file cache, was over its ceiling). A child whose pressure or cap cannot be read is not listed."""
        out = []
        for k in kids:
            cdir = os.path.join(d, k)
            full = child_full10(cdir)
            if full is None or full < s["full"]:
                continue
            high = limit(os.path.join(cdir, "memory.high"))
            cur = _int(_read(os.path.join(cdir, "memory.current")))
            if high and cur is not None and cur >= OWN_CAP_FRAC * high:
                out.append(k)
        return out

    def job_tick(self, d: str, kids: list[str], s: dict, now: float) -> list[dict]:
        """Raise each job stalled at its own cap for the window while the slice is calm (module doc). Returns the records
        of the raises made."""
        own, held = [], 0.0
        for gone in set(self.child_since) - set(kids):
            del self.child_since[gone]
        for k in kids:
            cdir = os.path.join(d, k)
            full = child_full10(cdir)
            if full is None or full < CHILD_RAISE_PCT:
                self.child_since.pop(k, None)
                continue
            since, base = self.child_since.setdefault(k, (now, high_events(cdir)))
            if now - since < s["seconds"]:
                continue
            del self.child_since[k]  # a fresh window, whatever comes of this one
            ev = high_events(cdir)
            if base is not None and ev is not None and ev > base:
                own.append(k)
                held = max(held, now - since)
        return self.tell_own_cap(d, own, s, now, held, raise_only=True) if own else []

    def tell_own_cap(self, d: str, own: list[str], s: dict, now: float, held: float, raise_only: bool = False) -> list[dict]:
        """Raise each self-throttled job's own cap (raise_cap) and tell its role, or, where there is no room, tell the
        role and the operator that the cap is too small (no stop), at most once per cooldown per job; with `raise_only`
        nobody. Returns the records sent."""
        sent = []
        for child in own:
            unit = child[:-len(".service")]
            cdir = os.path.join(d, child)
            owner = jobs.unit_owner(unit)
            raised = self.raise_cap(d, child, owner.get("meta") or {}, s)
            if raise_only and not raised.get("high_bytes"):
                continue
            last = self.told_at.get(unit)
            if not raised.get("high_bytes") and last is not None and now - last < s["cooldown_s"]:
                continue
            rec = {"unit": unit, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                   "host": config.server(), "slice": jobs.JOBS_SLICE, "threshold": s["full"],
                   "sustained_s": round(held), "full10_max": round(self.full_max, 1), "own_cap": True,
                   "current_bytes": _int(_read(os.path.join(cdir, "memory.current"))),
                   "child_full10": child_full10(cdir),
                   "unit_high_bytes": limit(os.path.join(cdir, "memory.high")),
                   "sid": owner.get("sid", ""), "slug": owner.get("slug", ""), "name": owner.get("name", "")}
            if raised.get("high_bytes"):
                rec.update(unit_high_bytes=raised["from_bytes"], raised=raised)
                if owner.get("sid"):
                    jobs.record_raise(owner, unit, raised)
                    jobs._emit(owner["sid"], owner.get("slug") or "?", "job-cap-raised",
                               f"{unit}: MemoryHigh {jobs.gib(raised['from_bytes'])} -> "
                               f"{jobs.gib(raised['high_bytes'])}"[:200])
            else:
                rec["not_raised"] = raised.get("why", "")
            self.told_at[unit] = now
            try:
                self._notify(rec)
            except Exception as exc:  # noqa: BLE001 - telling never stops the sampler
                rec["notify_error"] = str(exc)[:160]
            sent.append(rec)
        return sent

    def raise_cap(self, d: str, child: str, meta: dict, s: dict) -> dict:
        """Lift `child`'s own memory.high by RAISE_STEP, as far as there is room (module doc): {"from_bytes",
        "high_bytes", "max_bytes"} when systemd took it, else {"why"}. Any input that cannot be read raises nothing."""
        if not s.get("raise", True):
            return {"why": "[jobs] psi_guard_raise = false"}
        cdir = os.path.join(d, child)
        high, cur = limit(os.path.join(cdir, "memory.high")), _int(_read(os.path.join(cdir, "memory.current")))
        if not high or cur is None or cur < OWN_CAP_FRAC * high:
            return {"why": "the job is not at a memory cap of its own"}
        use, ceiling = slice_use(d)
        mem = self._memory()
        total, avail = mem.get("total_bytes"), mem.get("available_bytes")
        if use is None or not ceiling or not total or avail is None:
            return {"why": "the slice's or the host's memory could not be read"}
        mine = max(0, cur - (memory_stat(cdir).get("inactive_file") or 0))
        rooms = [(int(s.get("slice_frac", 0.9) * ceiling) - max(0, use - mine), f"{jobs.JOBS_SLICE} has no more room"),
                 (cur + avail - int(HOST_KEEP_FRAC * total), "the host has no more memory to spare")]
        waived = (meta.get("gpu_share") or {}).get("override")
        if not waived and unit_gpus(cdir, meta, {"gpus": [{"uuid": "any"}]}, self.proc):
            frac = config.jobs_gpu_slice_frac()
            rooms.append((int(frac * ceiling), f"a GPU job may hold {frac:g} of {jobs.JOBS_SLICE}'s MemoryHigh"))
        room, why = min(rooms)
        new = min(int(RAISE_STEP * high), room) >> 20 << 20  # whole MiB
        if new < high + RAISE_MIN:
            return {"why": f"{why}: {jobs.gib(max(room, 0))} is the most this job could get"}
        old_max, smax = limit(os.path.join(cdir, "memory.max")), limit(os.path.join(d, "memory.max"))
        mx = None
        if old_max:
            mx = new + max(0, old_max - high)
            if smax:
                mx = min(mx, smax)
            mx = max(mx, old_max, new)
        ok, err = self._set_memory(child[:-len(".service")], new, mx)
        if not ok:
            return {"why": f"systemd refused the raise ({err})"}
        return {"from_bytes": high, "high_bytes": new, "max_bytes": mx}

    def pick(self, d: str, kids: list[str], now: float | None = None):
        """(child, "pgscan", delta) for the job with the most reclaim since the window opened, else (child,
        "memory", current bytes) for the largest; None when the slice holds no job unit. A child whose own
        full pressure is readable and near zero is never a candidate (#347): where any child reads stalled
        (>= CHILD_STALL_MIN_PCT) only those are candidates, and where every readable child is near zero there
        is no candidate. With no pressure readable anywhere (an older kernel, a synthetic tree) every child
        is a candidate, as before. Of those, one that holds next to nothing beside the largest job is none
        (PICK_MIN_FRAC): its stop would free nothing. A critical job (`job run --critical`, the only units with a
        memory.low) is picked only when no other job holds that much: where it alone stalls, the largest of the others
        goes, since what they hold is what it lacks. With `now`, a candidate that just started is (child, "fresh", its age in
        seconds) in the place of the one found that way (module doc)."""
        use = {k: v for k in kids if (v := _int(_read(os.path.join(d, k, "memory.current")))) is not None}
        floor = PICK_MIN_FRAC * max(use.values(), default=0)
        known = {k: v for k in kids if (v := child_full10(os.path.join(d, k))) is not None}
        if known:
            kids = [k for k, v in known.items() if v >= CHILD_STALL_MIN_PCT]
        kids = [k for k in kids if use.get(k, floor) >= floor]
        if any(critical(os.path.join(d, k)) for k in kids):
            rest = [k for k in use if use[k] >= floor and not critical(os.path.join(d, k))]
            kids = [k for k in kids if k in rest] or rest or kids
        best = None
        for k in kids:
            v = pgscan(os.path.join(d, k))
            if v is None:
                continue
            delta = v - self.base.get(k, 0)
            if delta > 0 and (best is None or delta > best[2]):
                best = (k, "pgscan", delta)
        if best is None:
            for k in kids:
                if k in use and (best is None or use[k] > best[2]):
                    best = (k, "memory", use[k])
        if best is None or now is None or best[0] not in use:
            return best
        ages = {k: a for k in kids if use.get(k, 0) >= FRESH_MIN_FRAC * use[best[0]] and (a := self.age(d, k, now)) is not None}
        young = [k for k, a in ages.items() if 0 <= a <= FRESH_S]
        if not young:
            return best
        first = min(young, key=lambda k: (ages[k], -use[k]))
        return best if first == best[0] else (first, "fresh", round(ages[first]))

    def age(self, d: str, child: str, now: float) -> float | None:
        """How long ago a job started, in seconds: by its record here, else (started from another host, which holds the record)
        by its oldest process; None when neither says."""
        try:
            meta = jobs.unit_owner(child[:-len(".service")]).get("meta") or {}
            return now - calendar.timegm(time.strptime(str(meta.get("started_utc")), "%Y-%m-%dT%H:%M:%SZ"))
        except (OSError, ValueError):
            pass
        ticks = []
        for pid in cgroup_pids(os.path.join(d, child)):
            f = _read(os.path.join(self.proc, str(pid), "stat")).rpartition(")")[2].split()
            if len(f) > 19 and f[19].isdigit():
                ticks.append(int(f[19]))
        up = _read(os.path.join(self.proc, "uptime")).split()
        try:
            return float(up[0]) - min(ticks) / os.sysconf("SC_CLK_TCK")
        except (IndexError, ValueError):
            return None

    def beside(self, d: str, now: float) -> list[dict]:
        """What every job in the slice held at a stop, for judging the choice later: {"unit", "held_bytes", "full10",
        "high_bytes", "pgscan_delta", "age_s"}, the largest first."""
        out = []
        for k in self.children(d):
            cdir = os.path.join(d, k)
            scan, age = pgscan(cdir), self.age(d, k, now)
            out.append({"unit": k[:-len(".service")], "held_bytes": host_memory.held(cdir), "full10": child_full10(cdir),
                        "high_bytes": limit(os.path.join(cdir, "memory.high")),
                        "pgscan_delta": None if scan is None else scan - self.base.get(k, 0),
                        "age_s": None if age is None else round(age)})
        return sorted(out, key=lambda o: -(o["held_bytes"] or 0))

    def act(self, d: str, pick, s: dict, now: float, held: float, why: dict | None = None, stop=None) -> dict:
        """Record why, stop the unit (`stop`, else self._stop) and tell its owner. `why` is the evidence of a stall
        (stall_tick, with `stall`) or of a host out of memory (host_tick, with `host_short`): the record then carries it
        in place of the slice's pressure."""
        child, how, n = pick
        unit = child[:-len(".service")]
        cdir = os.path.join(d, child)
        cur = _int(_read(os.path.join(cdir, "memory.current")))
        peak = _int(_read(os.path.join(cdir, "memory.peak"))) or max(self.peak.get(child, 0), cur or 0) or None
        owner = jobs.unit_owner(unit)
        rec = {"unit": unit, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
               "host": config.server(), "slice": jobs.JOBS_SLICE, "threshold": s["full"],
               "sustained_s": round(held), "full10_max": round(self.full_max, 1), "picked_by": how,
               "current_bytes": cur, "peak_bytes": peak, "sid": owner.get("sid", ""), "slug": owner.get("slug", ""),
               "name": owner.get("name", "")}
        stat = memory_stat(d)  # the slice's own accounting (#347): the next reader must see whether file cache posed as use
        rec.update({"slice_current_bytes": _int(_read(os.path.join(d, "memory.current"))),
                    "slice_anon_bytes": stat.get("anon"), "slice_file_bytes": stat.get("file"),
                    "slice_inactive_file_bytes": stat.get("inactive_file"),
                    "slice_ceiling_bytes": limit(os.path.join(d, "memory.high")) or limit(os.path.join(d, "memory.max")),
                    "child_full10": child_full10(cdir)})
        if how == "pgscan":
            rec["pgscan_delta"] = n
        elif how == "fresh":
            rec["age_s"] = n
        elif how == "own-cap":
            rec["unit_high_bytes"] = n
        if how in ("pgscan", "memory", "fresh", "own-cap"):
            rec["jobs"] = self.beside(d, now)
        if why:
            rec.update(why)
            rec.pop("full10_max", None)  # the slice's avg10 played no part
        path = jobs.guard_path(unit, owner)
        try:
            jobs.write_guard(path, rec)  # before the stop: a waiter that sees the unit end reads why
        except OSError as exc:
            path, rec["record_error"] = "", str(exc)[:160]
        ok, err = (stop or self._stop)(child)
        self.last_stop = now
        self.reset()
        rec["stopped"] = ok
        if not ok:
            rec["error"] = err
            if path:
                try:
                    os.remove(path)  # the job runs on: a later verdict must not blame the guard
                except OSError:
                    pass
            return rec
        self.stops += 1
        fresh = self.fresh(d, child, now)  # after the stop, which waits for nothing
        if fresh:
            rec["fresh"] = fresh
            if path:
                try:
                    jobs.write_guard(path, rec)
                except OSError:
                    pass
        if rec["sid"]:
            jobs._emit(rec["sid"], rec["slug"] or "?", "job-guard-stop", f"{unit}: {jobs.guard_detail(rec)}"[:200])
        try:
            self._notify(rec)
        except Exception as exc:  # noqa: BLE001 - telling never stops the sampler
            rec["notify_error"] = str(exc)[:160]
        return rec


    def fresh(self, d: str, child: str, now: float) -> list[dict]:
        """The other jobs that started in the FRESH_S before a stop, newest first: {"unit", "age_s", "held_bytes"}."""
        out = []
        for k in self.children(d):
            if k == child:
                continue
            age = self.age(d, k, now)
            if age is not None and 0 <= age <= FRESH_S:
                out.append({"unit": k[:-len(".service")], "age_s": round(age), "held_bytes": host_memory.held(os.path.join(d, k))})
        return sorted(out, key=lambda o: o["age_s"])

    def explain_kill(self, job: dict) -> None:
        """Find out, beside the fast path, whether the host's killer ended this job process (host_memory.Outside), and say
        so in the job's record, to its role and to the operator. Nothing is written when the journal does not name it."""
        self._spawn(lambda: self._explain(job))

    def explain_oomd(self, unit: str, peak: int | None, now: float) -> None:
        """The same for a job that left the slice under pressure: its record names systemd-oomd when that killed it."""
        self._spawn(lambda: self._explain_oomd(unit, peak, now))

    def _explain_oomd(self, unit: str, peak: int | None, now: float) -> dict:
        pct = self._looked_up(lambda: self._oomd(now - 10).get(unit))
        if pct is None:
            return {}
        owner = jobs.unit_owner(unit)
        rec = {"unit": unit, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "host": config.server(),
               "killer": "systemd-oomd", "slice": jobs.JOBS_SLICE, "slice_pct": pct, "peak_bytes": peak,
               "sid": owner.get("sid", ""), "slug": owner.get("slug", ""), "name": owner.get("name", "")}
        try:
            jobs.write_guard(jobs.guard_path(unit, owner), rec)
        except OSError as exc:
            rec["record_error"] = str(exc)[:160]
        return self._told(rec)

    @staticmethod
    def _looked_up(look):
        """The first answer of a journal lookup that is not None, over KILL_LOOKS looks."""
        for i in range(KILL_LOOKS):
            hit = look()
            if hit is not None:
                return hit
            if i + 1 < KILL_LOOKS:
                time.sleep(KILL_LOOK_S)
        return None

    def _told(self, rec: dict) -> dict:
        """Emit a `job-host-kill` event for a kill by the host and tell the job's role and the operator."""
        if rec["sid"]:
            jobs._emit(rec["sid"], rec["slug"] or "?", "job-host-kill", f"{rec['unit']}: {jobs.guard_detail(rec)}"[:200])
        try:
            self._notify(rec)
        except Exception as exc:  # noqa: BLE001 - telling never stops the sampler
            rec["notify_error"] = str(exc)[:160]
        return rec

    def _explain(self, job: dict) -> dict:
        hit = self._looked_up(lambda: self._kills(job["ts"] - 5).get(job["pid"]))
        if not hit:
            return {}
        unit, owner = job["unit"], jobs.unit_owner(job["unit"])
        rec = {"unit": unit, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(job["ts"])), "host": config.server(),
               "killer": "earlyoom", "signal": hit[0], "held_bytes": hit[1] << 20, "avail_bytes": job["avail_bytes"],
               "total_bytes": job["total_bytes"], "top": job.get("top") or {}, "sid": owner.get("sid", ""),
               "slug": owner.get("slug", ""), "name": owner.get("name", "")}
        path = jobs.guard_path(unit, owner)
        try:
            jobs.write_guard(path, rec)  # at once: the job's waiter reads it seconds after the job ended
        except OSError as exc:
            path, rec["record_error"] = "", str(exc)[:160]
        cdir = os.path.join(host_memory.user_base(self.root, self.uid), "shoal.slice", jobs.JOBS_SLICE, f"{unit}.service")
        end = time.time() + KILL_END_S
        while os.path.isdir(cdir) and time.time() < end:
            time.sleep(0.5)
        if os.path.isdir(cdir):  # it lost a process and goes on: a later verdict must not blame the killer
            rec["runs_on"] = True
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        return self._told(rec)


def default_samples(since: float, host: str = "", directory: str = "") -> list[dict]:
    """This host's `resources watch` samples since `since` (gpu_watch.recent_samples: GPU utilization and leases),
    from the sampler's own directory when given."""
    import gpu_watch
    return gpu_watch.recent_samples(host or config.server(), since, directory)


def notice_text(rec: dict) -> str:
    if rec.get("own_cap"):
        gib = lambda b: f"{b / (1 << 30):.1f} GiB" if b else "?"  # noqa: E731
        if rec.get("raised"):
            up = rec["raised"]
            return (f"UNIT-CAP {rec['unit']} on {rec.get('host') or 'this host'}: the job was throttled at its OWN memory "
                    f"cap, so the jobs-slice guard raised it from {gib(up['from_bytes'])} to {gib(up['high_bytes'])} "
                    "(MemoryHigh, until the unit ends). Nothing was stopped or restarted and there is nothing to do now; "
                    f"next time declare about --memory-gib {max(1, up['high_bytes'] >> 30)}")
        return (f"UNIT-CAP {rec['unit']} on {rec.get('host') or 'this host'}: the job is throttled at its OWN memory "
                f"cap ({gib(rec.get('current_bytes'))} of a {gib(rec.get('unit_high_bytes'))} MemoryHigh), which "
                f"reads as {rec.get('full10_max')}% memory pressure in shoal-jobs.slice for {rec.get('sustained_s')} s; "
                f"it was NOT stopped, and its cap was not raised: {rec.get('not_raised') or 'no reason recorded'}. It "
                "runs slowly: if its speed matters, relaunch it at a resume-safe boundary with a smaller footprint, or "
                "with a larger --memory-gib N where that fits")
    if rec.get("killer"):
        return f"HOST-OOM {rec['unit']} on {rec.get('host') or 'this host'}: {jobs.guard_detail(rec)}"
    return f"GUARD-STOP {rec['unit']} on {rec.get('host') or 'this host'}: {jobs.guard_detail(rec)}"


NOTICE_REPEAT_MIN = 120  # a second notice about one role's jobs within this long is a page, the first only a note


def noticed_before(led, spec, slug: str, word: str) -> bool:
    """Whether `slug` already got a notice starting with `word` (GUARD-STOP, UNIT-CAP) in the last NOTICE_REPEAT_MIN.
    Unreadable counts as yes, so the notice is a page."""
    import health
    from ledger import View
    try:
        return any(m.get("to") == slug and m.get("kind") == "health" and str(m.get("text") or "").startswith(word)
                   and (health.age_min(m.get("ts", "")) or 0.0) <= NOTICE_REPEAT_MIN for m in View(led, spec).msgs)
    except Exception:  # noqa: BLE001
        return True


def notify_owner(rec: dict) -> str:
    """Mail the job's role and page the operator through the owning shoal's ledger (health.page_operator: the operator
    seat, else the maintainer; a maintainer page while they are offline is a plain ledger msg to `user`, read on return).
    The role re-runs its own job, so one notice is a note to the seat, which wakes nobody; a second one for that role
    within NOTICE_REPEAT_MIN is a page. A stop wakes the role (`wake`, ledger_watch.system_wakes): the job leaves no exit code,
    so no `JOB-FAILED` does. Measured to 2026-12-29: 9 of 32 stops were followed by 12 to 24 minutes of the role's silence, the
    last by a role that waited on a clock while a decision hung on the stopped job. A raised or throttled job runs on: mail.
    Returns what was done."""
    sid, slug = rec.get("sid"), rec.get("slug")
    if not sid:
        return "nobody told (no shoal owns the unit here)"
    from roles import ShoalSpec, find_spec
    from ledger import Ledger, SYSTEM_WRITER
    import health
    text = notice_text(rec)
    spec = ShoalSpec.load(find_spec(sid))
    led = Ledger(sid, root=spec.ledger_dir)
    told = []
    first = bool(slug) and spec.role(slug) is not None and not noticed_before(led, spec, slug, text.split(" ", 1)[0])
    if slug and spec.role(slug) is not None:
        stopped = text.startswith(("GUARD-STOP", "HOST-OOM"))
        led.append(SYSTEM_WRITER, "msg", to=slug, kind="health", text=text[:500], **({"wake": True} if stopped else {}))
        told.append(slug)
    if rec.get("raised") and told:  # done and reported to its role: no page
        return "told " + ", ".join(told)
    state: dict = {}
    how = health.page_operator(spec, text, state, **({"note": True} if first else {}))
    if state.get("deferred_pages"):
        led.append(SYSTEM_WRITER, "msg", to="user", kind="health", text=text[:500])
        how = "ledger msg (user offline)"
    told.append(how if how.startswith(("page seat", "note to seat")) else f"user ({how})")
    return "told " + ", ".join(told)
