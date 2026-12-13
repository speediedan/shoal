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
  memory.stat `pgscan` delta), or, with no reclaim count to read, the one with the largest memory.current;
- it writes why to `<unit>.guard` (jobs.guard_path), so the job's `wait` reads `JOB-VERDICT ... result=guard-stop`
  with the measured pressure, the job's memory peak and what to do, then runs `systemctl --user stop <unit>`;
- at most one stop per `psi_guard_cooldown_s` (300 s), and after a stop the pressure must stay high for a fresh
  window before the next one;
- it tells the job's role (a ledger msg) and the operator (a health page), and emits a `job-guard-stop` event.

Only a direct child of the slice whose name is a job unit (`shoal-*.service`) is ever stopped: never the slice itself,
a session, a watcher or anything outside the slice. `[jobs] psi_guard = false` turns it off.
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import jobs  # noqa: E402

SLICE_LOOKUP_S = 300.0  # how long a looked-up slice cgroup path is trusted before systemd is asked again
SLICE_RETRY_S = 60.0    # how often systemd is asked while the slice is not found (not running yet, or restarted)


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


def is_job_unit(name: str) -> bool:
    """A child cgroup the guard may stop: a job unit (`shoal-<sid>-<slug>-<name>.service`, jobs.unit_name)."""
    return (name.startswith(jobs.UNIT_PREFIX + "-") and name.endswith(".service")
            and "/" not in name and name != jobs.JOBS_SLICE)


def stop_unit(unit: str) -> tuple[bool, str]:
    """`systemctl --user stop <unit>`: (stopped, error text)."""
    try:
        r = jobs._systemctl("stop", unit)
    except (OSError, Exception) as exc:  # noqa: BLE001 - a failed stop is reported, never raised into the sampler
        return False, str(exc)[:200]
    return r.returncode == 0, (r.stderr or r.stdout or "").strip()[-200:]


class SliceGuard:
    """The guard's state across fast-path ticks. `tick(now)` returns {"psi": {...}} each tick the slice is readable
    (for the fast record), plus "stop": the record of a stop made this tick. `stop` and `notify` are injectable
    (tests); by default the stop is systemctl and the notice runs in a background thread so a slow ledger push never
    delays the next sample."""

    def __init__(self, root: str | None = None, settings=None, stop=None, notify=None, lookup=None):
        self.root = (root or jobs.cgroup_root()).rstrip("/")
        self._settings = settings or config.jobs_psi_guard
        self._stop = stop or stop_unit
        self._notify = notify or (lambda rec: threading.Thread(target=notify_owner, args=(rec,), daemon=True,
                                                               name="slice-guard-notify").start())
        self._lookup = lookup or jobs.slice_cgroup
        self.cg, self.cg_at = "", None
        self.last_stop = None
        self.stops = 0
        self.reset()

    def reset(self):
        self.above_since = None
        self.base: dict[str, int] = {}   # child -> pgscan when the window opened
        self.peak: dict[str, int] = {}   # child -> the largest memory.current seen in the window
        self.full_max = 0.0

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
            return {}
        d = self.slice_dir(now)
        psi = jobs.parse_pressure(_read(os.path.join(d, "memory.pressure"))) if d else {}
        full = (psi.get("full") or {}).get("avg10")
        if full is None:
            self.reset()
            return {}
        out = {"psi": {"some10": (psi.get("some") or {}).get("avg10"), "full10": full}}
        if full < s["full"]:
            self.reset()
            return out
        kids = self.children(d)
        if self.above_since is None:
            self.above_since = now
            self.base = {k: v for k in kids if (v := pgscan(os.path.join(d, k))) is not None}
        self.full_max = max(self.full_max, full)
        for k in kids:
            cur = _int(_read(os.path.join(d, k, "memory.current")))
            if cur is not None:
                self.peak[k] = max(self.peak.get(k, 0), cur)
        held = now - self.above_since
        out["psi"]["above_s"] = round(held, 1)
        if held < s["seconds"]:
            return out
        if self.last_stop is not None and now - self.last_stop < s["cooldown_s"]:
            return out
        pick = self.pick(d, kids)
        if pick is None:
            return out
        out["stop"] = self.act(d, pick, s, now, held)
        return out

    def pick(self, d: str, kids: list[str]):
        """(child, "pgscan", delta) for the job with the most reclaim since the window opened, else (child,
        "memory", current bytes) for the largest; None when the slice holds no job unit."""
        best = None
        for k in kids:
            v = pgscan(os.path.join(d, k))
            if v is None:
                continue
            delta = v - self.base.get(k, 0)
            if delta > 0 and (best is None or delta > best[2]):
                best = (k, "pgscan", delta)
        if best is not None:
            return best
        for k in kids:
            cur = _int(_read(os.path.join(d, k, "memory.current")))
            if cur is not None and (best is None or cur > best[2]):
                best = (k, "memory", cur)
        return best

    def act(self, d: str, pick, s: dict, now: float, held: float) -> dict:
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
        if how == "pgscan":
            rec["pgscan_delta"] = n
        path = jobs.guard_path(unit, owner)
        try:
            jobs.write_guard(path, rec)  # before the stop: a waiter that sees the unit end reads why
        except OSError as exc:
            path, rec["record_error"] = "", str(exc)[:160]
        ok, err = self._stop(child)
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
        if rec["sid"]:
            jobs._emit(rec["sid"], rec["slug"] or "?", "job-guard-stop", f"{unit}: {jobs.guard_detail(rec)}"[:200])
        try:
            self._notify(rec)
        except Exception as exc:  # noqa: BLE001 - telling never stops the sampler
            rec["notify_error"] = str(exc)[:160]
        return rec


def notice_text(rec: dict) -> str:
    return f"GUARD-STOP {rec['unit']} on {rec.get('host') or 'this host'}: {jobs.guard_detail(rec)}"


def notify_owner(rec: dict) -> str:
    """Mail the job's role and page the operator through the owning shoal's ledger (health.page_user; while the
    operator is offline the page is a plain ledger msg to `user`, read on return). Returns what was done."""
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
    if slug and spec.role(slug) is not None:
        led.append(SYSTEM_WRITER, "msg", to=slug, kind="health", text=text[:500])
        told.append(slug)
    state: dict = {}
    how = health.page_user(spec, text, state)
    if state.get("deferred_pages"):
        led.append(SYSTEM_WRITER, "msg", to="user", kind="health", text=text[:500])
        how = "ledger msg (user offline)"
    told.append(f"user ({how})")
    return "told " + ", ".join(told)
