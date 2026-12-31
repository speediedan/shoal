#!/usr/bin/env python3
"""Job units: long local work outside the harness's reapable registry (architecture §5.3).

A test suite, GPU render or A/B run launched as a harness background command dies with
the session and is killed by the Claude harness memory-pressure reaper. As a job unit it
runs under `systemd-run --user` in its own cgroup with a `MemoryHigh` cap and a `MemoryMax` ceiling,
inside the shared `shoal-jobs.slice` whose own ceiling bounds every lane job on the host together,
survives the session, and is followed by a tiny in-session waiter that is safe to re-arm:

    shoal job run  --shoal H --slug S --name suite [--memory-high 24G] [--memory-max 16G] [--no-swap|--swap] [--cwd DIR] -- pytest -x tests/
    shoal job run  --shoal H --slug S --name suite --on user@host --cwd /remote/dir -- <lease-wrapped cmd>
    shoal job wait --shoal H --slug S --name suite      # run as the background command; re-arm freely
    shoal job status --shoal H [--slug S] [--name suite] [--hours 24 | --all]
    shoal job stop --shoal H --slug S --name suite

With `--on`, the same transient-unit model runs on another host over ssh (the unit, its log
and its rc file live under ~/shoal-jobs there; the local meta records the host, and
wait/status/stop follow it over ssh). The remote cwd and everything the command needs
(checkout, venv, the lease wrapper) must already exist there: this moves compute, not state.
A reader on the job's own host (a role there waiting on a job its launcher placed from another host,
whose meta stays on that host) finds those files through host_paths(): `wait` and the `job:` wait
target read whichever of the data dir and ~/shoal-jobs holds the newer run.

The command runs inside a wrapper that writes its exit code to a status file, because a
collected transient unit forgets its result. `wait` prints exactly one verdict line on
every designed exit: JOB-VERDICT <unit> result=success|failed exit=<rc> | result=oom-kill (its memory
ceiling was reached) | result=guard-stop (the jobs-slice memory guard stopped it, slice_guard.py) |
result=host-oom (the host's own out-of-memory killer ended it, slice_guard.explain_kill) |
UNIT-GONE-NO-STATUS | HOST-REBOOTED (another host's boot id changed under the job) | TIMEOUT | NOT-FOUND, followed by
the log tail. An `ExecStopPost` writes the unit's result
(`$SERVICE_RESULT`) beside the exit code, so an OOM kill is named even after the unit is collected.

A job fits inside the slice: its MemoryHigh is capped at the slice's, its MemoryMax at the slice's less a reserve
(`[jobs] slice_reserve`, 4G), and a job that declares `--memory-gib` is refused (`JOB-REFUSED`, exit 5) when the slice's
current use plus that demand would pass the slice's MemoryHigh (slice_caps, slice_admission). The slice itself runs
without swap unless `[jobs] slice_swap = true`.

A running job's memory pressure (`memory.pressure` of its own cgroup and of `shoal-jobs.slice`, some and full,
avg10/avg60) is shown by `status`, and a job whose cgroup's full pressure averages THROTTLE_FULL_PCT or more over
60 s is `throttled`: its tasks are stalled on memory most of the time and it makes little progress while its unit
reads `active` (measured 2026-11-25: the slice sat above its MemoryHigh for an hour at full avg10 65 to 80%, and a
small GPU training job read 3 MB/s in D state while its reservation sat idle). `wait` prints one `JOB-THROTTLED`
line when it first sees it, and notes it again beside the verdict; health raises `job-throttled` (health.py).

A job that can stop doing useful work without exiting (a fault caught and logged, one card of a pool out of memory, a
hung collective) is run with `--alert-re REGEX` and/or `--stall-min N [--stall-paths DIR[:DIR...]]`: a scanner inside
its unit (job_alert.py) records an alert on a new matching log line, or on N minutes with nothing written. `wait` then
prints `JOB-ALERT <unit> ...` and exits ALERT_RC while the job runs on; a re-armed `wait` continues after it. A role
waiting on the job (`queue --wait ... --target job:<name>`) is woken by its watcher for an alert no waiter reported
(ledger_watch.py), so a headless role with no in-session waiter hears it too (measured 2026-12-04: a fit's
out-of-memory stop went unseen about 4 h while the rest of its chain ran on).
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "telemetry"))

import accounts  # noqa: E402
import config  # noqa: E402
from roles import data_dir, state_dir  # noqa: E402

# Environment a job inherits (systemd-run --user starts from the manager's env, not the
# caller's). Credentials are deliberately not in this list: pass them with --env. The caller's account selection is
# added by cmd_run (accounts.unit_env), so it also travels to another host and with a placed request.
PASS_ENV = ("PATH", "HOME", "USER", "LANG", "VIRTUAL_ENV", "PYTHONPATH", "HF_HOME", "IT_CACHE",
            "VENV_BASE", "CUDA_VISIBLE_DEVICES", "UV_CACHE_DIR", "PIP_CACHE_DIR", "TMPDIR",
            "GH_TOKEN_FILE")


def records(sid: str) -> list[dict]:
    """Every job record a shoal lists on this host, by file name. One that does not read is left out, never an error: a link
    a role brought from another shoal (`bring_record`) dangles once that shoal's scratch directory is gone."""
    sdir, out = paths(sid, "x")["sdir"], []
    for f in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
        if not f.endswith(".json"):
            continue
        try:
            with open(os.path.join(sdir, f)) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(m, dict):
            out.append(m)
    return out


def running_siblings(sid: str, slug: str, name: str = "") -> list[str]:
    """The names of `slug`'s other jobs whose units are still active on this host (a placed job on another host is not
    read here: that would be an ssh per health run). A wait on a job that ended while its siblings run is a wait to
    re-point, not a job to act on (2026-11-18: a role's `job:` wait resolved with two sibling jobs queued for a lease,
    and it slept on, its target done)."""
    return [str(m.get("name")) for m in records(sid) if m.get("slug") == slug and m.get("name") != name and not m.get("host")
            and unit_state(m.get("unit", "")).get("ActiveState") in ("active", "activating")]


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


UNIT_PREFIX = "shoal"


def unit_name(sid: str, slug: str, name: str, prefix: str = UNIT_PREFIX) -> str:
    raw = f"{prefix}-{sid}-{slug}-{name}"
    return re.sub(r"[^A-Za-z0-9:_.\-]", "-", raw)


def find_unit(sid: str, slug: str, name: str) -> str:
    """The unit a job name refers to: the role's own, or, with no record of that, the one a role that moved here brought
    with it (move_role.py links its record), whose unit keeps the name of the shoal it was started in."""
    unit = unit_name(sid, slug, name)
    if slug and name and not os.path.exists(paths(sid, unit)["meta"]):
        return str(job_meta(sid, name, slug).get("unit") or unit)
    return unit


def unit_shoal(sid: str, unit: str) -> str:
    """The shoal whose directories hold `unit`'s record and status files: `sid`, unless the unit's own name starts with
    another shoal that has its record. A role that moved waits on the jobs it left running by their full unit names
    (`job:shoal-<old shoal>-<role>-<name>`), and reading them under the new shoal would find no exit code: the wait
    would never resolve."""
    if not unit.startswith(UNIT_PREFIX + "-") or "/" in unit:
        return sid
    parts = unit.split("-")[1:]
    for other in [sid] + ["-".join(parts[:n]) for n in range(1, len(parts))]:
        if os.path.exists(os.path.join(state_dir(other), "jobs", f"{unit}.json")):
            return other
    return sid


def bring_record(sid: str, slug: str, meta: dict) -> str:
    """List a job of a role that moved to `sid` among its jobs there (`job status`, its name as a wait target, the RUNNING
    block). The unit, its log and its exit code stay where they are (`unit_shoal`), so this is a link to the record,
    or a copy naming the role's new slug. Its file name is not the unit's, which is how the record itself is found."""
    src = os.path.realpath(paths(sid, meta["unit"])["meta"])
    sdir = paths(sid, "x")["sdir"]
    dst = os.path.join(sdir, f"moved-{meta['unit']}.json")
    os.makedirs(sdir, exist_ok=True)
    tmp = f"{dst}.tmp"
    if os.path.lexists(tmp):
        os.remove(tmp)
    if meta.get("slug") == slug:
        os.symlink(src, tmp)
    else:
        with open(tmp, "w") as fh:
            json.dump(dict(meta, slug=slug), fh, indent=1)
    os.replace(tmp, dst)
    return dst


def paths(sid: str, unit: str) -> dict[str, str]:
    sid = unit_shoal(sid, unit)
    jdir = os.path.join(data_dir(sid), "jobs")
    sdir = os.path.join(state_dir(sid), "jobs")
    return {"log": os.path.join(jdir, f"{unit}.log"), "rc": os.path.join(sdir, f"{unit}.rc"),
            "result": os.path.join(sdir, f"{unit}.result"),
            "meta": os.path.join(sdir, f"{unit}.json"), "jdir": jdir, "sdir": sdir,
            # a placed job's grant-time marker, its start claim (a move takes it first) and its outputs
            "granted": os.path.join(sdir, f"{unit}.granted"), "claim": os.path.join(sdir, f"{unit}.claim"),
            "out": os.path.join(jdir, f"{unit}.out"),
            # the alert scanner's output and spec (job_alert.py), and how much of it a waiter or watcher here reported
            "alert": os.path.join(sdir, f"{unit}.alert"), "alert_spec": os.path.join(sdir, f"{unit}.alert-spec"),
            "alert_seen": os.path.join(sdir, f"{unit}.alert-seen"),
            # why the jobs-slice memory guard stopped it (slice_guard.py), read by `wait` for its verdict
            "guard": os.path.join(sdir, f"{unit}.guard")}


def _systemctl(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *argv], capture_output=True, text=True, timeout=30)


REMOTE_DIR = "~/shoal-jobs"

# ---- memory ceilings ---------------------------------------------------------------------------------
# Every job unit runs in this user slice: its MemoryHigh/MemoryMax bound all lane jobs on a host together,
# below the host's RAM, so a few large suites cannot push the host into a kernel livelock (measured
# 2026-11-19: lane jobs held 25 to 32 GiB beside a 21 to 27 GiB container build on a 62.6 GiB host, no
# ceiling anywhere, the kernel livelocked about 22 min). The unit file is written on whichever host runs
# the job, only when missing or when it is one this code wrote and its limits changed.
JOBS_SLICE = "shoal-jobs.slice"
SLICE_MARK = "# Written by `shoal job run` (lane job memory ceiling); edit [jobs] in the host config instead."


def memory_limits(spec=None) -> dict[str, str]:
    """{"job_memory_max", "jobs_slice_memory_high", "jobs_slice_memory_max"} as systemd sizes ("" = off): the
    spec's features.placement values over the defaults, the host config's `[jobs]` over both."""
    import pool
    out = {k: pool.feature(spec)[k] for k in pool.MEMORY_DEFAULTS}
    for k, v in config.jobs_memory().items():
        size = pool.memory_size(v)
        if size is None:
            print(f"(host config [jobs] {k}={v!r} is not a size: kept {out[k] or 'off'})", file=sys.stderr)
        else:
            out[k] = size
    return out


def slice_unit_text(high: str, mx: str, swap: bool = False) -> str:
    """The `shoal-jobs.slice` unit file for these limits; "" when both are off (no slice then). Without `swap` (the
    default; `[jobs] slice_swap = true` allows it) the slice carries `MemorySwapMax=0`: at its MemoryHigh the kernel
    then reclaims page cache and throttles instead of swapping lane jobs out (measured 2026-12-11: with swap allowed,
    the slice sat in reclaim storms under a job whose own MemoryHigh was above the slice's)."""
    if not (high or mx):
        return ""
    return (f"{SLICE_MARK}\n[Unit]\nDescription=SHOAL lane jobs (shared memory ceiling)\n[Slice]\n"
            + (f"MemoryHigh={high}\n" if high else "") + (f"MemoryMax={mx}\n" if mx else "")
            + ("" if swap else "MemorySwapMax=0\n"))


def systemd_user_dir() -> tuple[str, bool]:
    """(the user unit dir the slice file goes in, whether to daemon-reload after writing it). SHOAL_SYSTEMD_USER_DIR
    redirects the file (the selftests' scratch dir); the user manager does not read that dir, so it is not reloaded."""
    override = config.env("SYSTEMD_USER_DIR")
    if override:
        return override, False
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user"), True


def ensure_slice(high: str, mx: str, unit_dir: str = "", reload: bool | None = None, swap: bool = False) -> str:
    """Write `shoal-jobs.slice` on this host when it is missing, or when it carries SLICE_MARK and its limits
    differ (a file without the mark is the operator's and is left alone), then daemon-reload once. Returns the
    slice to start job units in ("" when both limits are off)."""
    text = slice_unit_text(high, mx, swap)
    if not text:
        return ""
    d, rl = systemd_user_dir()
    d = unit_dir or d
    rl = rl if reload is None else reload
    path = os.path.join(d, JOBS_SLICE)
    try:
        with open(path) as fh:
            cur = fh.read()
    except OSError:
        cur = None
    if cur is not None and (cur == text or not cur.startswith(SLICE_MARK)):
        return JOBS_SLICE
    config.guard_write(path)
    try:
        os.makedirs(d, exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"(could not write {path}: {exc}; {JOBS_SLICE} runs without its ceiling)", file=sys.stderr)
        return JOBS_SLICE
    if rl:
        r = _systemctl("daemon-reload")
        if r.returncode != 0:
            print(f"(daemon-reload after writing {JOBS_SLICE} failed: {(r.stderr or '').strip()[-200:]})", file=sys.stderr)
        r = _systemctl("set-property", "--runtime", JOBS_SLICE, *slice_live_props(high, mx, swap))
        if r.returncode != 0:
            print(f"(applying the new limits to the running {JOBS_SLICE} failed: {(r.stderr or '').strip()[-200:]}; "
                  f"they apply when the slice next starts)", file=sys.stderr)
    return JOBS_SLICE


def slice_control_dropins(unit_dir: str = "") -> list[str]:
    """Persistent `systemctl --user set-property` drop-ins for the slice's memory limits
    (`<config>/systemd/user.control/shoal-jobs.slice.d/*.conf`), as `<file>: Key=value`. Such a drop-in outranks the
    slice file and the runtime ones `set-property --runtime` (and ensure_slice) write, so every daemon-reload puts its
    value back (2026-12-13: one left from 2026-11-24 held a host's slice at 32G/38G through a week of raises to
    40G/44G that read as applied). Shoal never removes one (it is the operator's); pool status names it."""
    d = os.path.join(os.path.dirname((unit_dir or systemd_user_dir()[0]).rstrip("/")), "user.control",
                     f"{JOBS_SLICE}.d")
    out = []
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".conf"))
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(d, n)) as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        out += [f"{os.path.join(d, n)}: {ln.strip()}" for ln in lines
                if ln.strip().split("=", 1)[0] in ("MemoryHigh", "MemoryMax", "MemorySwapMax")]
    return out


def slice_live_props(high: str, mx: str, swap: bool = False) -> list[str]:
    """The slice's limits as `systemctl set-property` assignments. A daemon-reload reads a rewritten slice file but leaves
    a running slice's cgroup at its old limits (measured 2026-12-11: the file said MemoryHigh=38G, the cgroup kept 32G
    until set-property), so a changed ceiling is applied to the live slice too. An off limit is `infinity`."""
    return [f"MemoryHigh={high or 'infinity'}", f"MemoryMax={mx or 'infinity'}",
            f"MemorySwapMax={'infinity' if swap else '0'}"]


def ensure_slice_script(high: str, mx: str, swap: bool = False, create_only: bool = False) -> str:
    """ensure_slice as one shell group, for a job started on another host over ssh ("" when both limits are off).
    A failed write still starts the job (its own MemoryMax holds); only the slice then has no ceiling.

    With `create_only` (every remote launch) the file is written only when it is missing: an existing slice is that
    host's own, sized by its own host config, and a launcher's limits must not replace it (measured 2026-12-12: a job
    placed from a host with a 32G/38G slice rewrote its peer's 80G/96G slice to 32G/38G, and the peer's captures
    thrashed in it for hours)."""
    text = slice_unit_text(high, mx, swap)
    if not text:
        return ""
    rewrite = "" if create_only else (f' || {{ head -1 "$f" | grep -qxF {shlex.quote(SLICE_MARK)} && '
                                      f'[ "$(cat "$f")" != "$c" ]; }}')
    return (f'{{ if [ -n "${{SHOAL_SYSTEMD_USER_DIR:-}}" ]; then d=$SHOAL_SYSTEMD_USER_DIR; rl=0; '
            f'else d="${{XDG_CONFIG_HOME:-$HOME/.config}}/systemd/user"; rl=1; fi; f="$d/{JOBS_SLICE}"; '
            f"c={shlex.quote(text.rstrip(chr(10)))}; "
            f'if [ ! -e "$f" ]{rewrite}; then '
            f'mkdir -p "$d" && printf \'%s\\n\' "$c" > "$f.tmp.$$" && mv "$f.tmp.$$" "$f" && '
            f'if [ "$rl" = 1 ]; then systemctl --user daemon-reload || true; systemctl --user set-property --runtime '
            f'{JOBS_SLICE} {shlex.join(slice_live_props(high, mx, swap))} || true; fi; fi; true; }}')


# Run inside the unit, on the host it runs on: OMP_NUM_THREADS unless something set it. The share is the host's cores
# (not hyperthreads) over this job and the others in the slice that hold 1 GiB or more, at least 4. A job alone gets what
# torch would take by itself.
THREADS_SH = ('if [ -z "$OMP_NUM_THREADS" ]; then c=$(cut -d: -f3 /proc/self/cgroup); n=1; '
              'for f in {root}"$c"/../*.service/memory.current; do '
              '[ "$(cat "$f" 2>/dev/null || echo 0)" -ge 1073741824 ] && n=$((n+1)); done; '
              'k=$(lscpu -p=CORE,SOCKET 2>/dev/null | grep -v "^#" | sort -u | wc -l); [ "$k" -gt 0 ] || k=$(nproc); '
              't=$((k/n)); [ "$t" -ge 4 ] || t=4; [ "$t" -le "$k" ] || t=$k; export OMP_NUM_THREADS=$t; '
              'echo "### job run set OMP_NUM_THREADS=$t ($k cores, $n job(s) at work; --threads N to choose)"; fi; ')
# Run there too: numpy asks for 2 MB pages for every array over 4 MB. On a host whose memory has no free block of that size
# left, the kernel tries to make one at each fault and fails: a file read at 1,500 MB/s came at 12 to 36 (2026-12-31, some
# 40 vain tries a second, seen as memory pressure of a job far under its limit). Where such pages are at hand they make some
# steps up to twice as fast, so they are declined only under PAGES_MIN blocks (1 GiB), counted when the job starts.
PAGES_MIN = 512
PAGES_SH = ('if [ -z "$NUMPY_MADVISE_HUGEPAGE" ]; then b=$(awk \'$4=="Normal"{f=1; for(i=14;i<=NF;i++) n+=$i*2^(i-14)} '
            'END{if(f) print n+0}\' {buddy} 2>/dev/null); if [ -n "$b" ] && [ "$b" -lt {min} ]; then '
            'export NUMPY_MADVISE_HUGEPAGE=0; echo "### job run set NUMPY_MADVISE_HUGEPAGE=0 ($b free blocks of 2 MB on this '
            'host; --env NUMPY_MADVISE_HUGEPAGE=1 to keep large pages)"; fi; fi; ')
CRITICAL_CPU_WEIGHT = 1000  # a unit without one has 100; no effect where the user manager has no cpu controller
CRITICAL_OOM_ADJ = 0        # a job unit has 200 under systemd 255, where this ends at the user manager's own 100; under 249
                            # both are 0, so asking for 100 would put the critical job first


DECLARED_ENV = "SHOAL_MEMORY_GIB"


def thread_choice(a) -> str:
    """What sets the job's thread count: "N" (`--threads N`), "" (nothing does: `--threads 0`, an `--env
    OMP_NUM_THREADS=`, a `--cpu-heavy` job, which has the host to itself, or a `--ci-env` one, whose image decides), else
    "auto": THREADS_SH in the unit's wrapper."""
    n = getattr(a, "threads", None)
    if n is not None and not isinstance(n, str):
        return str(n) if n > 0 else ""
    if any(str(kv).startswith("OMP_NUM_THREADS=") for kv in getattr(a, "env", None) or []):
        return ""
    return "" if getattr(a, "cpu_heavy", False) or getattr(a, "ci_env", "") else "auto"


def unit_limits(a, slice_name: str) -> list[str]:
    """The systemd-run options a job unit's memory ceilings add, its thread count (`--threads N`), and what `--critical`
    adds: a higher CPU weight, its declared memory kept for it within the slice, and a lower OOM score than other jobs."""
    out = ["--slice", slice_name] if slice_name else []
    if getattr(a, "thread_mode", "").isdigit():
        out += ["-E", f"OMP_NUM_THREADS={a.thread_mode}"]
    if float(getattr(a, "memory_gib", 0) or 0) > 0:  # read back by the next admission (slice_usage_script)
        out += ["-E", f"{DECLARED_ENV}={float(a.memory_gib):g}"]
    if getattr(a, "critical", ""):
        out += ["-p", f"CPUWeight={CRITICAL_CPU_WEIGHT}", "-p", f"OOMScoreAdjust={CRITICAL_OOM_ADJ}",
                "-p", f"MemoryLow={a.memory_high or a.memory_max}"]
    if a.memory_high:
        out += ["-p", f"MemoryHigh={a.memory_high}"]
    if a.memory_max:
        out += ["-p", f"MemoryMax={a.memory_max}"]
    if getattr(a, "no_swap", False):
        out += ["-p", "MemorySwapMax=0"]
    return out


def swap_choice(a, gpus: int) -> tuple[bool, str]:
    """(whether the job unit runs with MemorySwapMax=0, why). `--no-swap` / `--swap` decide when given; otherwise a
    `--class research` job that asks for `gpus` > 0 runs without swap (unless the host config's `[jobs]
    research_gpu_no_swap` is false), and every other job keeps swap as before. A unit's MemoryHigh also caps its page
    cache, so a GPU job mapping a store larger than its cap reclaims continuously and, with swap allowed, swaps its
    anonymous memory out from under the GPU runtime (measured 2026-12-01: two research fits mapping a 94 GB store
    under a 60G MemoryHigh logged 2,090 high events and 26.9M reclaimed pages, and both died together on GPU page
    faults)."""
    explicit = getattr(a, "swap", None)
    if explicit is not None:
        return (not explicit, "--swap" if explicit else "--no-swap")
    if getattr(a, "job_class", "ci") == "research" and gpus > 0:
        if config.jobs_research_gpu_no_swap():
            return True, "research GPU job default"
        return False, "[jobs] research_gpu_no_swap = false"
    return False, ""


def needs_gpus(needs: str) -> int:
    """The GPU count `--needs` asks for (0 for cpu, or for a value placement would refuse)."""
    import pool
    try:
        return int(pool.parse_needs(needs or "cpu").get("gpus") or 0)
    except ValueError:
        return 0


def result_hook(path: str) -> list[str]:
    """An ExecStopPost writing the unit's `$SERVICE_RESULT $EXIT_CODE $EXIT_STATUS` (`oom-kill killed KILL` when
    a memory ceiling killed it): a collected transient unit forgets its result, and the wrapper's rc file is never
    written when the OOM stop kills the wrapper too.

    Each `$` is single and inside a word, like the ExecStart wrapper's `$@`, `$?` and `$rc`: systemd expands only
    `${NAME}`, a whole-word `$NAME` and `$$`, so it hands these to /bin/sh as they are. A `$$` here is not safe:
    systemd 255 writes a transient unit's file with every `$` doubled, and a `daemon-reload` while the unit runs
    reloads the command from that file, so `$$NAME` reached /bin/sh as `$$NAME`, its own pid followed by the name
    (measured 2026-12-02: pool-host result files reading `<pid>SERVICE_RESULT <pid>EXIT_CODE <pid>EXIT_STATUS`,
    each from a job that a reload of the user manager overlapped). A single `$` reads the same before and after."""
    return ["-p", f"ExecStopPost=/bin/sh -c 'echo \"$SERVICE_RESULT $EXIT_CODE $EXIT_STATUS\" > \"{path}\"'"]


def unit_result(text: str) -> str:
    """The unit result word (`success`, `oom-kill`, `exit-code`, ...) from a result file's text, or "" when the line
    is empty or malformed (a `<pid>SERVICE_RESULT ...` line an older hook wrote after a reload): a reader then knows
    only that the unit ended, with no exit code."""
    w = (text or "").split()[:1]
    return w[0] if w and re.fullmatch(r"[a-z][a-z-]*", w[0]) else ""


def _slice_limits(a) -> tuple[str, str]:
    lim = getattr(a, "job_slice", None)
    if lim is None:
        lim = memory_limits(None)
        lim = {"high": lim["jobs_slice_memory_high"], "max": lim["jobs_slice_memory_max"]}
    return lim.get("high") or "", lim.get("max") or ""


def _slice_swap(a) -> bool:
    """Whether the slice this job starts in may swap: the request's choice (a placed job's request carries it), else
    the host config's `[jobs] slice_swap` (default false)."""
    lim = getattr(a, "job_slice", None)
    if isinstance(lim, dict) and "swap" in lim:
        return bool(lim["swap"])
    return config.jobs_slice_swap()


# ---- fitting a job inside the slice ------------------------------------------------------------------
# A job's own MemoryHigh above the slice's never takes effect, but it promises the job a budget the slice cannot give;
# a job's own MemoryMax at the slice's MemoryMax lets one job take the whole slice, so its neighbours reach the slice
# ceiling and stall with it (measured 2026-12-11: slice High 32G / Max 38G, a job at High 34G / Max 36G, and the slice
# sat in reclaim storms). `job run` caps both (slice_caps), and refuses a job that declares a demand (`--memory-gib`)
# the slice cannot hold beside its current occupants (slice_admission).
_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def size_bytes(size: str, total: int | None = None) -> int | None:
    """A systemd size as pool.memory_size normalizes it ("16G", "512M", "25%"), in bytes; None when it is off ("")
    or unreadable, or a percentage and `total` (the host's RAM) is unknown."""
    s = str(size or "").strip()
    if not s:
        return None
    if s.endswith("%"):
        try:
            return int(total * float(s[:-1]) / 100) if total else None
        except ValueError:
            return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", s, re.I)
    return int(float(m.group(1)) * _UNITS[m.group(2).upper()]) if m else None


def fmt_size(n: int) -> str:
    """Bytes as a systemd size: whole GiB as "<n>G", else whole MiB as "<n>M"."""
    return f"{n >> 30}G" if n % (1 << 30) == 0 else f"{n >> 20}M"


def gib(n) -> str:
    return f"{n / (1 << 30):.1f} GiB" if isinstance(n, (int, float)) else "?"


def _mem(n) -> str:
    """An occupant's memory: GiB from 1 GiB up, MiB below."""
    return gib(n) if not isinstance(n, (int, float)) or n >= 1 << 30 else f"{int(n) >> 20} MiB"


def host_memory_total() -> int | None:
    import resource_usage
    return resource_usage.memory_observation().get("total_bytes")


def slice_caps(high: str, mx: str, slice_high: str, slice_max: str, reserve: str,
               total: int | None = None) -> tuple[str, str, list[str]]:
    """(the job's MemoryHigh, its MemoryMax, what was capped and why): MemoryHigh at most the slice's MemoryHigh, and
    MemoryMax at most the slice's MemoryMax less `reserve` (the whole slice MemoryMax when the reserve would leave
    nothing). A job with no ceiling of its own ("") takes the cap. A percentage is read against `total` (this host's
    RAM; a value that cannot be read is left alone), and a slice limit that is off caps nothing."""
    notes = []
    sh = size_bytes(slice_high, total)
    if sh is not None:
        jh = size_bytes(high, total)
        if not high or (jh is not None and jh > sh):
            notes.append(f"MemoryHigh {high or 'none'} -> {slice_high} (the slice's MemoryHigh)")
            high = slice_high
    sm = size_bytes(slice_max, total)
    if sm is not None:
        rv = size_bytes(reserve, total) or 0
        lim, why = sm - rv, f"the slice's MemoryMax {slice_max} less the {reserve} reserve"
        if not rv:
            lim, why = sm, f"the slice's MemoryMax {slice_max}"
        elif lim <= 0:
            lim, why = sm, f"the slice's MemoryMax {slice_max}; the {reserve} reserve would leave nothing"
        jm = size_bytes(mx, total)
        if not mx or (jm is not None and jm > lim):
            new = fmt_size(lim)
            notes.append(f"MemoryMax {mx or 'none'} -> {new} ({why})")
            mx = new
    return high, mx, notes


# What the kernel gives back before it throttles a job: page cache and the inode and dentry caches. The second counts too: after
# a day of reading files it was 2.3 GiB of an empty 32 GiB slice, which then refused a 30 GiB job (2026-12-19). printf, since
# some awks print a large sum as 2.28e+09
RECLAIMABLE_AWK = "awk '$1==\"file\" || $1==\"slab_reclaimable\" {s += $2; n = 1} END {if (n) printf \"%.0f\", s}'"


def slice_usage_script() -> str:
    """A shell snippet printing the slice's live state as `key=value` lines (parse_slice_usage): its cgroup (empty when
    it is not running), memory.current, memory.high, memory.max, what the kernel reclaims of it (`file=`,
    RECLAIMABLE_AWK), the host's RAM and what of it is available, and for each child cgroup (a running job unit) `occupant=<name> <bytes>`,
    `cache=<name> <bytes>` (what is reclaimable of it) and `unit=<name> <start, monotonic us> <declared GiB>` (the last only for a
    unit that declared a size; nothing else of its environment is printed), with `up=<s>`, the host's clock. The same snippet runs here and over ssh (`job run --on`), so both read alike;
    SHOAL_CGROUP_ROOT points it at a fake tree."""
    return (f"cg=$(systemctl --user show -p ControlGroup --value {JOBS_SLICE} 2>/dev/null) "
            "|| { echo error=systemctl; exit 0; }; "
            'r="${SHOAL_CGROUP_ROOT:-/sys/fs/cgroup}"; echo "cgroup=$cg"; '
            "awk '/^MemTotal:/{printf \"total=%.0f\\n\", $2*1024} /^MemAvailable:/{printf \"avail=%.0f\\n\", $2*1024}' "
            "/proc/meminfo 2>/dev/null; "
            'if [ -n "$cg" ] && [ -d "$r$cg" ]; then d="$r$cg"; '
            'for k in current high max; do echo "$k=$(cat "$d/memory.$k" 2>/dev/null)"; done; '
            f'echo "file=$({RECLAIMABLE_AWK} "$d/memory.stat" 2>/dev/null)"; '
            'us=""; for c in "$d"/*/; do [ -f "${c}memory.current" ] || continue; n=${c%/}; n=${n##*/}; us="$us $n"; '
            'echo "occupant=$n $(cat "${c}memory.current" 2>/dev/null)"; '
            f'echo "cache=$n $({RECLAIMABLE_AWK} "${{c}}memory.stat" 2>/dev/null)"; done; '
            'echo "up=$(cut -d" " -f1 /proc/uptime 2>/dev/null)"; '
            '[ -z "$us" ] || systemctl --user show -p Id -p ActiveEnterTimestampMonotonic -p Environment $us 2>/dev/null '
            "| awk 'function out() { if (id != \"\") print \"unit=\" id \" \" t \" \" g; id = t = g = \"\" } "
            "/^Id=/{id = substr($0, 4)} /^ActiveEnterTimestampMonotonic=/{t = substr($0, 31)} "
            f"/^Environment=/{{if (match($0, /{DECLARED_ENV}=[0-9.]+/)) "
            f"g = substr($0, RSTART + {len(DECLARED_ENV) + 1}, RLENGTH - {len(DECLARED_ENV) + 1})}} "
            "/^$/{out()} END{out()}'; fi; true")


def _int_or_none(v) -> int | None:
    return int(v) if str(v).strip().isdigit() else None


def parse_slice_usage(text: str) -> dict:
    """{"ok", "running", "cgroup", "current_bytes", "file_bytes", "in_use_bytes", "live_high_bytes", "live_max_bytes",
    "total_bytes", "avail_bytes", "occupants"} from slice_usage_script's output; {"ok": False, "error"} when systemd could not be
    asked. A slice that is not running holds nothing (current 0); a live limit of `max` (or none read) is None.
    `in_use_bytes` is memory.current less `file`, its page cache and reclaimable slab (the kernel takes both back before it throttles a job:
    2026-12-13 a slice holding 21 GiB of cache refused jobs that fit three times); memory.current when `file` is not
    read."""
    kv: dict = {}
    occ, cache, units = [], {}, {}
    for line in str(text or "").splitlines():
        k, _, v = line.partition("=")
        if k == "occupant":
            name, _, n = v.rpartition(" ")
            occ.append({"name": name, "current_bytes": _int_or_none(n)})
        elif k == "cache":
            name, _, n = v.rpartition(" ")
            cache[name] = _int_or_none(n)
        elif k == "unit":
            name, _, rest = v.partition(" ")
            units[name] = (rest.split() + ["", ""])[:2]
        elif k:
            kv[k] = v.strip()
    for o in occ:  # a fresh job that declared its size: how old it is and what it holds itself (slice_admission)
        began, gib_ = units.get(o["name"], ("", ""))
        try:
            o.update(age_s=max(0.0, float(kv.get("up") or "x") - int(began) / 1e6), declared_bytes=int(float(gib_) * (1 << 30)),
                     held_bytes=max(0, (o["current_bytes"] or 0) - (cache.get(o["name"]) or 0)))
        except ValueError:
            pass  # no declared size, or no clock: counted at what it holds
    if "error" in kv or "cgroup" not in kv:
        return {"ok": False, "error": kv.get("error") or "no answer"}
    running = bool(kv["cgroup"]) and "current" in kv
    cur = _int_or_none(kv.get("current", "")) if running else 0
    fil = _int_or_none(kv.get("file", "")) if running else 0
    use = None if cur is None else max(cur - (fil or 0), 0)
    out = {"ok": cur is not None, "running": running, "cgroup": kv["cgroup"], "current_bytes": cur,
           "file_bytes": fil, "in_use_bytes": use,
           "live_high_bytes": _int_or_none(kv.get("high", "")), "live_max_bytes": _int_or_none(kv.get("max", "")),
           "total_bytes": _int_or_none(kv.get("total", "")), "avail_bytes": _int_or_none(kv.get("avail", "")),
           "occupants": sorted(occ, key=lambda o: -(o["current_bytes"] or 0))}
    if cur is None:
        out["error"] = "memory.current unreadable"
    return out


def slice_usage(host: str = "") -> dict:
    """The slice's live state on this host, or on `host` over ssh (parse_slice_usage); {"ok": False, "error"} when
    it cannot be read."""
    try:
        if host:
            r = _ssh(host, slice_usage_script(), timeout=30)
        else:
            r = subprocess.run(["bash", "-c", slice_usage_script()], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)[:160]}
    if r.returncode != 0:
        return {"ok": False, "error": f"rc={r.returncode}: {(r.stderr or r.stdout).strip()[-160:]}"}
    return parse_slice_usage(r.stdout)


def slice_high_bytes(usage: dict, high_cfg: str) -> int | None:
    """The MemoryHigh a job in the slice competes under: the smaller of the configured one (what ensure_slice writes,
    a percentage read against the host's RAM) and the live cgroup's (what the kernel enforces now); None when neither
    is set (an unlimited slice)."""
    vals = [v for v in (size_bytes(high_cfg, usage.get("total_bytes")), usage.get("live_high_bytes")) if v]
    return min(vals) if vals else None


def slice_report(high_cfg: str) -> dict:
    """This host's slice for the pool probe: its live state plus `high_bytes` (slice_high_bytes) and `headroom_bytes`
    (high less what is in use, file cache not counted (parse_slice_usage), and no more than the host itself has left
    (host_room); None for an unlimited or unreadable slice)."""
    u = slice_usage()
    if not u.get("ok"):
        return u
    high = slice_high_bytes(u, high_cfg)
    room = None if high is None else high - _in_use(u)
    if room is not None and host_room(u) is not None:
        room = min(room, host_room(u))
    out = dict(u, high_bytes=high, headroom_bytes=room)
    shadow = slice_control_dropins()
    if shadow:
        out["control_dropins"] = shadow
    return out


def _in_use(usage: dict) -> int:
    """What the slice holds that a new job must fit beside: memory.current less file cache (parse_slice_usage)."""
    v = usage.get("in_use_bytes")
    return int(usage.get("current_bytes") or 0) if v is None else int(v)


# A job reaches its size fast (1,141 admissions on two hosts, 2026-12-10 to 12-17: 80% of its peak within 12 s at the
# median, 4 min at the 90th percentile), so a launch beside one that has just started waits this long at most and reads again.
# Counting fresh jobs at their declared size without reading again would have refused 84 jobs at 5 min; in 79 cases no stall of a full slice followed.
SETTLE_S = 90.0
SETTLE_POLL_S = 5.0
HOST_RESERVE = 4 << 30  # what a launch leaves of the host's available memory


def host_room(usage: dict) -> int | None:
    """What the host has available for a new job, less HOST_RESERVE; None when it was not read. Commands outside the slice
    take from it and not from the slice: on 2026-12-17 a slice with 16 GiB left admitted four jobs on a host with 14 to 17
    GiB available, and the host's killer ended three jobs."""
    v = usage.get("avail_bytes")
    return None if v is None else max(0, int(v) - HOST_RESERVE)


def growing(usage: dict) -> list[dict]:
    """The occupants younger than SETTLE_S that hold less than they declared, with `more_bytes`, what they may still take."""
    return [dict(o, more_bytes=o["declared_bytes"] - o["held_bytes"]) for o in usage.get("occupants") or []
            if o.get("age_s") is not None and o["age_s"] < SETTLE_S and o["declared_bytes"] > o["held_bytes"]]


def slice_admission(usage: dict, demand_gib: float, high_cfg: str, where: str = "") -> dict:
    """Whether a job that declares `demand_gib` fits in the slice beside its current occupants and on the host: {"checked",
    "refuse", "text", ...}. Only a declared demand is checked, against the slice's MemoryHigh (slice_high_bytes) and what
    the host has available (host_room): no demand, an unlimited slice or an unreadable one is admitted (the caps still
    hold). `settle_s` > 0: it fits only if jobs that have just started stay smaller than they declared (growing), so the
    caller waits and reads again (admit)."""
    on = f" on {where}" if where else ""
    if not demand_gib or demand_gib <= 0:
        return {"checked": False, "refuse": False, "text": "no declared demand (--memory-gib): caps only"}
    if not usage.get("ok"):
        return {"checked": False, "refuse": False,
                "text": f"{JOBS_SLICE}{on} unreadable ({usage.get('error') or '?'}): not checked"}
    high = slice_high_bytes(usage, high_cfg)
    if high is None:
        return {"checked": False, "refuse": False, "text": f"{JOBS_SLICE}{on} has no MemoryHigh: not checked"}
    cur, dem = _in_use(usage), int(demand_gib * (1 << 30))
    fil = int(usage.get("file_bytes") or 0)
    occ = ", ".join(f"{o['name']} {_mem(o['current_bytes'])}" for o in usage.get("occupants") or []) or "none listed"
    cache = f", plus {gib(fil)} of file cache it reclaims first" if fil else ""
    nums = (f"{JOBS_SLICE}{on} holds {gib(cur)} of its MemoryHigh {gib(high)}{cache} ({gib(max(high - cur, 0))} free); "
            f"this job declares {gib(dem)} (--memory-gib)")
    room, young = host_room(usage), growing(usage)
    more = sum(o["more_bytes"] for o in young)
    out = {"checked": True, "refuse": cur + dem > high, "high_bytes": high, "current_bytes": cur,
           "demand_bytes": dem, "occupants": usage.get("occupants") or []}
    if room is not None:
        out["avail_bytes"] = usage["avail_bytes"]
    if not out["refuse"] and room is not None and dem > room:
        out["refuse"] = True
        out["text"] = (f"the host{on} has {gib(usage['avail_bytes'])} of memory available, of which {gib(HOST_RESERVE)} stay "
                       f"free; this job declares {gib(dem)} (--memory-gib). {JOBS_SLICE} itself has {gib(high - cur)} left, so "
                       f"something outside it holds the rest (`ps`, largest first). Wait for it to end, declare less, or let the "
                       f"pool place the job (--place auto)")
    elif out["refuse"]:
        out["text"] = (f"{nums}, so {gib(cur + dem)} would exceed it. Occupants: {occ}. Wait for one to end "
                       f"(`shoal job status`), declare less, or let the pool place it (--place auto)")
    else:
        out["text"] = f"{nums}: it fits ({gib(cur + dem)} of {gib(high)})"
        if young and (cur + more + dem > high or room is not None and dem + more > room):
            out["settle_s"] = SETTLE_S - min(o["age_s"] for o in young)
            names = ", ".join(f"{o['name']} ({gib(o['held_bytes'])} of {gib(o['declared_bytes'])} after {o['age_s']:.0f} s)"
                              for o in young)
            out["text"] = (f"{nums}. It fits only beside what just started, which may still grow by {gib(more)}: {names}")
    return out


def _slice_meta(a, high: str, mx: str, swap: bool) -> dict:
    lim = getattr(a, "job_slice", None) or {}
    out = {"name": JOBS_SLICE, "high": high, "max": mx, "swap": swap, "reserve": lim.get("reserve", "")}
    if lim.get("source"):
        out["source"] = lim["source"]
    return out


def _fit_meta(a) -> dict:
    """The meta's record of fitting the job in the slice: the ceilings it asked for when a cap changed them, and
    the usage checks' verdicts when they ran, and the GPU count it asked for (--needs; the memory guard reads it to
    know a GPU job whose devices it cannot see, slice_guard.unit_gpus)."""
    out = {}
    if getattr(a, "memory_requested", None):
        out["memory_requested"] = a.memory_requested
    if getattr(a, "slice_admission", None):
        out["slice_admission"] = a.slice_admission
    if getattr(a, "gpu_share", None):
        out["gpu_share"] = a.gpu_share
    gpus = needs_gpus(getattr(a, "needs", "cpu"))
    if gpus:
        out["gpus"] = gpus
    if getattr(a, "critical", ""):
        out["critical"] = a.critical
    return out


def oom_detail(meta: dict) -> str:
    """The `result=oom-kill` verdict's explanation, naming the ceilings the job ran under."""
    caps = []
    if meta.get("memory_max"):
        caps.append(f"its own MemoryMax={meta['memory_max']}")
    sl = meta.get("slice") or {}
    if sl.get("max") or sl.get("high"):
        caps.append(f"the {JOBS_SLICE} ceiling shared by every lane job on the host (MemoryMax={sl.get('max') or '-'}, "
                    f"MemoryHigh={sl.get('high') or '-'})")
    which = " or ".join(caps) or "the host's memory"
    return (f"killed by the OOM killer: {which} was reached. Re-run with less parallelism or a larger "
            f"--memory-max, or after the other lane jobs end")


def _ssh_argv(host: str) -> list[str]:
    """ssh argv for `host`: a `[hosts.<server>]` route (by server name or by its ssh target) brings its
    options and address resolution; anything else is a plain ssh target."""
    import routes
    rs = routes.routes()
    r = rs.get(host) or next((x for x in rs.values() if str(x.get("ssh")) == host), None)
    if r is not None:
        return routes.ssh_argv(r)
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]


def _ssh(host: str, script: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """One non-interactive ssh call running a shell script on `host` (patchable in tests)."""
    return subprocess.run(_ssh_argv(host) + [script], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout, env=config.tool_env())


def remote_paths(unit: str, home: str = "") -> dict[str, str]:
    """Absolute remote paths (systemd expands no `~`); `home` from remote_home(). The one location a unit started
    over ssh (`--on`, or placed onto another pool host) writes its log, rc and result files, on the host it runs on;
    a reader on that host finds them through host_paths()."""
    base = f"{home}/shoal-jobs" if home else REMOTE_DIR
    return {"log": f"{base}/{unit}.log", "rc": f"{base}/{unit}.rc", "result": f"{base}/{unit}.result",
            "granted": f"{base}/{unit}.granted",
            "claim": f"{base}/{unit}.claim", "out": f"{base}/{unit}.out",
            "alert": f"{base}/{unit}.alert", "alert_spec": f"{base}/{unit}.alert-spec",
            "alert_py": f"{base}/{unit}.alert.py", "guard": f"{base}/{unit}.guard"}


HOST_KEYS = ("log", "rc", "result", "granted", "claim", "out", "alert", "guard")


def _newest(d: dict) -> float:
    t = 0.0
    for k in ("log", "rc", "result"):
        try:
            t = max(t, os.path.getmtime(d[k]))
        except (OSError, KeyError, TypeError):
            pass
    return t


def host_paths(unit: str, p: dict) -> dict:
    """The status files of `unit` as a reader on this host finds them: `p` (this shoal's data and state dirs), or,
    when its newest run's files are there instead, `p` with the log, rc, result and grant files of the `~/shoal-jobs`
    dir that remote_paths() names on this host. A job started here over ssh from another host (`--on`, or `--place`d
    here) writes only there, and its meta lives on the launching host, so a waiter on this host that read only `p`
    read a clean finish as a kill (measured 2026-12-01: a chain that ended rc=0 read `UNIT-GONE-NO-STATUS`, `(no
    log)`, exit 1, and its wait target `unverifiable, no rc file`). The newer of the two wins, so a job name run
    once each way reads its latest run."""
    h = remote_paths(unit, os.path.expanduser("~"))
    if _newest(h) > _newest(p):
        return dict(p, **{k: h[k] for k in HOST_KEYS})
    return p


def remote_home(host: str) -> str:
    try:
        r = _ssh(host, 'printf %s "$HOME"', timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


# ---- alerts (job_alert.py) ----------------------------------------------------------------------------
# `job run --alert-re REGEX --stall-min N [--stall-paths DIR[:DIR...]]` starts a scanner inside the job's unit. It
# writes one record per alert beside the rc file; `job wait` returns JOB-ALERT on a record it has not reported
# (the job keeps running), and the watcher wakes the role whose `job:` wait names the job (ledger_watch.py). Each
# reader records the highest sequence number reported for the run in `<unit>.alert-seen`, so a re-armed `job wait`
# continues after the alert that woke the role instead of returning on it again.
ALERT_TAIL = 5      # records a remote state read carries (the newest)
ALERT_RC = 7        # `job wait`'s exit code on a JOB-ALERT
SCANNER = os.path.join(HERE, "job_alert.py")


def alert_spec(a) -> tuple[dict, str]:
    """({"re", "stall_min", "stall_paths"} or {}, error) from `job run`'s alert options."""
    rx = getattr(a, "alert_re", "") or ""
    stall = getattr(a, "stall_min", None)
    raw_paths = [x for v in (getattr(a, "stall_paths", None) or []) for x in str(v).split(":") if x]
    if stall is not None and stall <= 0:
        return {}, "--stall-min must be a positive number of minutes"
    if not rx and not stall:
        return {}, ("--stall-paths needs --stall-min (minutes of silence that raise a stall alert)"
                    if raw_paths else "")
    if rx:
        try:
            re.compile(rx)
        except re.error as exc:
            return {}, f"--alert-re {rx!r} is not a Python regular expression: {exc}"
    if raw_paths and not stall:
        return {}, "--stall-paths needs --stall-min (minutes of silence that raise a stall alert)"
    return {"re": rx, "stall_min": float(stall or 0), "stall_paths": raw_paths}, ""


def buddyinfo_path() -> str:
    return "/proc/buddyinfo"


def wrapper_script(rc_path: str, alert: dict | None = None, threads: bool = False, pages: bool = False) -> str:
    """The unit's bash -c script: the command, then its exit code to `rc_path`. With `alert` ({"py", "log", "file",
    "spec"} paths), the scanner runs beside the command; when the command ends it is stopped and waited for (it reads
    the log's last lines first, about a second), so the exit code is written after its last alert. Its failure never
    touches the command or its exit code. `threads` puts THREADS_SH first, `pages` PAGES_SH. Only `$@`, `$?`, `$!`
    and `$x` inside the one script word: systemd expands `${NAME}` and `$$` in a transient unit's command (result_hook), never these."""
    q = shlex.quote
    if pages:
        return PAGES_SH.replace("{buddy}", q(buddyinfo_path())).replace("{min}", str(PAGES_MIN)) \
            + wrapper_script(rc_path, alert, threads)
    if threads:
        return THREADS_SH.replace("{root}", q(cgroup_root())) + wrapper_script(rc_path, alert)
    if not alert:
        return f'"$@"; rc=$?; echo "$rc" > {q(rc_path)}; exit "$rc"'
    return (f'python3 {q(alert["py"])} {q(alert["log"])} {q(alert["file"])} {q(alert["spec"])} </dev/null & s=$!; '
            f'"$@"; rc=$?; kill "$s" 2>/dev/null; wait "$s" 2>/dev/null; echo "$rc" > {q(rc_path)}; exit "$rc"')


def parse_alerts(text: str) -> list[dict]:
    """Alert records from an alert file's text (malformed lines skipped), in order."""
    out = []
    for line in str(text or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("n"), int):
            out.append(d)
    return out


def read_alerts(path: str) -> list[dict]:
    return parse_alerts(_read_raw(path))


def alert_seen(sid: str, unit: str, started: str) -> int:
    """The highest alert number reported for the run that started at `started` (0 for another run, or none)."""
    w = _read_raw(paths(sid, unit)["alert_seen"]).split()
    return int(w[1]) if len(w) == 2 and w[0] == (started or "-") and w[1].isdigit() else 0


def mark_alert_seen(sid: str, unit: str, started: str, n: int) -> None:
    p = paths(sid, unit)
    if n <= alert_seen(sid, unit, started):
        return
    try:
        os.makedirs(p["sdir"], exist_ok=True)
        with open(p["alert_seen"], "w") as fh:
            fh.write(f"{started or '-'} {int(n)}\n")
    except OSError:
        pass


def job_alerts(sid: str, unit: str, meta: dict | None = None, rstate: dict | None = None) -> list[dict]:
    """The alert records of `unit`'s current run as a reader here sees them: the newest few from the remote state read
    for a job on another host (`rstate`), else the alert file under host_paths()."""
    if rstate is not None:
        return list(rstate.get("alerts") or [])
    return read_alerts(host_paths(unit, paths(sid, unit)).get("alert", ""))


def new_alerts(sid: str, unit: str, meta: dict, alerts: list[dict]) -> list[dict]:
    seen = alert_seen(sid, unit, (meta or {}).get("started_utc", ""))
    return [x for x in alerts if x["n"] > seen and x.get("kind") != "resumed"]


def stalled_since(sid: str, slug: str, ref: str) -> str:
    """When the job `ref` of role `slug` went silent, as its newest alert record says ("" when that is no stall, when
    the job writes again (the scanner's `resumed` record), when it has none, or when nothing can be read)."""
    try:
        unit = ref.removesuffix(".service") if ref.startswith("shoal-") else find_unit(sid, slug, ref)
        with open(paths(sid, unit)["meta"]) as fh:
            meta = json.load(fh)
        if not isinstance(meta, dict) or not (meta.get("alert") or {}).get("stall_min"):
            return ""
        host = job_host(sid, unit)
        alerts = job_alerts(sid, unit, meta, remote_state_cached(host, unit) if host else None)
    except (OSError, ValueError, AttributeError):
        return ""
    return str(alerts[-1].get("ts", "")) if alerts and alerts[-1].get("kind") == "stall" else ""


def alert_text(rec: dict) -> str:
    """One alert as words."""
    if rec.get("kind") == "stall":
        return (f"stall: nothing written to the log or the stall paths for {rec.get('idle_min', '?')} min "
                f"(at {rec.get('ts', '?')})")
    cnt = int(rec.get("count") or 1)
    return (f"match: {cnt} new log line{'s' if cnt != 1 else ''} matched (first, at {rec.get('ts', '?')}: "
            f"{str(rec.get('line', ''))[:200]})")


def remote_state(host: str, unit: str, timeout: float = 30) -> dict[str, str]:
    """{ActiveState, LoadState, rc, granted, rc_mtime, boot_id, result} for a remote unit in one ssh call; {}
    when unreachable (or no answer within `timeout` seconds). `granted` is a placed job's grant-time marker (empty
    until its lease is granted); `result` the unit's recorded `$SERVICE_RESULT` line (result_hook)."""
    rp = remote_paths(unit)
    script = (f"systemctl --user show {shlex.quote(unit)}.service "
              f"-p LoadState,ActiveState 2>/dev/null; echo ---; cat {rp['rc']} 2>/dev/null || true; "
              f"echo ---; cat {rp['granted']} 2>/dev/null || true; echo ---; stat -c %Y {rp['rc']} 2>/dev/null || true; "
              f"echo ---; cat /proc/sys/kernel/random/boot_id 2>/dev/null || true; "
              f"echo ---; cat {rp['result']} 2>/dev/null || true; "
              # the unit's cgroup and the memory pressure of it and of its slice (status, wait: `throttled`)
              f"echo ---; cg=$(systemctl --user show -p ControlGroup --value {shlex.quote(unit)}.service 2>/dev/null); "
              f'echo "$cg"; r="${{SHOAL_CGROUP_ROOT:-/sys/fs/cgroup}}"; '
              f'echo ---; if [ -n "$cg" ]; then cat "$r$cg/memory.pressure" 2>/dev/null; fi; '
              f'echo ---; if [ -n "$cg" ]; then cat "$r$(dirname "$cg")/memory.pressure" 2>/dev/null; fi; '
              # the alert scanner's file: its last records (job_alert.py); each carries its own sequence number
              f"echo ---; tail -n {ALERT_TAIL} {rp['alert']} 2>/dev/null; "
              # the jobs-slice memory guard's record when it stopped the unit (slice_guard.py)
              f"echo ---; cat {rp['guard']} 2>/dev/null; true")
    try:
        r = _ssh(host, script, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        return {}
    parts = (r.stdout.split("---\n") + [""] * 11)[:11]
    d = {}
    for line in parts[0].splitlines():
        k, _, v = line.partition("=")
        d[k] = v
    d["rc"], d["granted"], d["rc_mtime"] = parts[1].strip(), parts[2].strip(), parts[3].strip()
    d["boot_id"] = parts[4].strip()
    d["result"] = parts[5].strip()
    d["ControlGroup"] = parts[6].strip()
    d["pressure"] = pressure_from(d["ControlGroup"], parts[7], parts[8]) if d["ControlGroup"] else {}
    d["alerts"] = parse_alerts(parts[9])
    d["guard"] = parse_guard(parts[10])
    return d


REMOTE_STATE_TTL_S = 60.0  # one ssh read of a remote unit serves a long-lived reader (a watcher's ticks) this long
_REMOTE_STATE: dict[tuple[str, str], tuple[float, dict]] = {}


def remote_state_cached(host: str, unit: str, ttl_s: float = REMOTE_STATE_TTL_S, timeout: float = 30) -> dict[str, str]:
    """remote_state, kept for `ttl_s` in this process (an unreachable answer too, so a dead route costs one ssh
    timeout a minute, not one a read). `timeout` bounds the ssh call (a start doc's RUNNING block waits a few seconds
    a job, not 30)."""
    import time as _time
    k = (host, unit)
    hit = _REMOTE_STATE.get(k)
    if hit is not None and _time.monotonic() - hit[0] < ttl_s:
        return dict(hit[1])
    st = remote_state(host, unit, timeout=timeout)
    _REMOTE_STATE[k] = (_time.monotonic(), dict(st))
    return st


_REMOTE_ENDS: dict[tuple[str, str], tuple[float, dict[str, tuple[float, str]]]] = {}


def remote_ends(host: str, prefix: str, window_s: float, ttl_s: float = REMOTE_STATE_TTL_S,
                timeout: float = 15) -> dict[str, tuple[float, str]]:
    """{unit: (end, rc)} for the units on `host` whose name starts with `prefix` and that ended within `window_s`: one
    ssh read for all of them, kept for `ttl_s` in this process like remote_state_cached. `rc` is "" for one that left
    only its result line (stopped, or killed before its wrapper wrote one). {} when the host does not answer."""
    import time as _time
    k = (host, prefix)
    hit = _REMOTE_ENDS.get(k)
    if hit is not None and _time.monotonic() - hit[0] < ttl_s:
        return dict(hit[1])
    script = (f"cd {REMOTE_DIR} 2>/dev/null || exit 0; find . -maxdepth 1 \\( -name {shlex.quote(prefix + '*.rc')} -o -name "
              f"{shlex.quote(prefix + '*.result')} \\) -mmin -{max(1, int(window_s // 60))} -printf '%T@ %f\\n' | "
              'while read -r t f; do c=; case "$f" in *.rc) c=$(head -c 16 "$f");; esac; echo "$t $f $c"; done')
    out: dict[str, tuple[float, str]] = {}
    try:
        r = _ssh(host, script, timeout=timeout)
        lines = r.stdout.splitlines() if r.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        lines = []
    for line in lines:
        w = line.split()
        if len(w) < 2:
            continue
        unit, _, ext = w[1].rpartition(".")
        if ext == "rc" or unit not in out:
            out[unit] = (float(w[0]), w[2] if len(w) > 2 else "")
    _REMOTE_ENDS[k] = (_time.monotonic(), dict(out))
    return out


def job_host(sid: str, unit: str) -> str:
    """The host a job's unit runs on, from its record here (`job run --on`, or `--place` onto another pool host), ""
    when it runs on this host or has no record here."""
    try:
        with open(paths(sid, unit)["meta"]) as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(m, dict):
        return ""
    host = str(m.get("host") or (m.get("placement") or {}).get("host") or "")
    return "" if not host or host == config.server() else host


def reboot_detail(host: str) -> str:
    """When the remote host booted, the last line of its previous boot and the kernel's reset reason, as far as
    its journal lets this account read them; "" when unreachable."""
    script = ("uptime -s 2>/dev/null; echo ---; journalctl -b -1 -n 1 -o short-iso --no-pager 2>/dev/null | tail -1; "
              "echo ---; journalctl -b 0 -k -o cat --no-pager 2>/dev/null | grep -m1 -i 'reset reason' || true")
    try:
        r = _ssh(host, script, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    up, last, why = ((r.stdout.split("---\n") if r.returncode == 0 else []) + ["", "", ""])[:3]
    bits = [f"booted {up.strip()} (host time)" if up.strip() else "",
            f"previous boot's last line: {' '.join(last.split())[:120]}" if last.strip() else "",
            f"reset reason: {' '.join(why.split())[:160]}" if why.strip() else ""]
    return "; ".join(b for b in bits if b)


def own_state(sid: str, unit: str) -> dict[str, str]:
    """{LoadState, ActiveState, rc, result} of a unit as this host reads it from its own systemd and status files (the
    shoal's data dir, or `~/shoal-jobs` for one started here over ssh): what `job state` prints for another host."""
    st = unit_state(unit)
    out = {"LoadState": st.get("LoadState", ""), "ActiveState": st.get("ActiveState", ""), "rc": "", "result": ""}
    files = host_paths(unit, paths(sid, unit))
    for k in ("rc", "result"):
        try:
            with open(files[k], errors="replace") as fh:
                out[k] = fh.read().strip()
        except OSError:
            pass
    return out


ELSEWHERE_TTL_S = 60.0  # one cross-host lookup serves the quorum's re-reads of the same wait this long
_ELSEWHERE: dict[tuple[str, str], tuple[float, tuple[str, dict] | None]] = {}


def find_elsewhere(sid: str, unit: str, timeout: float = 20) -> tuple[str, dict] | None:
    """(host, own_state there) for the first other pool host that knows `unit` (loaded, or its rc or result file), None when
    none does or none answers. A job started on another host by ssh to its own `shoal job run` has its unit, meta and
    rc file there only, so a `job:` wait on it here read `unit not found and no rc file` (2026-12-14: a capture run on
    one host, waited on from the other, kept the quorum asking the role to re-verify a covered wait)."""
    import routes
    import pool_cli
    k = (sid, unit)
    hit = _ELSEWHERE.get(k)
    if hit is not None and time.monotonic() - hit[0] < ELSEWHERE_TTL_S:
        return hit[1]
    found = None
    for host in pool_cli.pool_names():
        r = routes.route(host)
        if host == config.server() or r is None:
            continue
        try:
            p = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, "job", "state", "--shoal", sid,
                                                                       "--unit", unit)],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
            d = json.loads(p.stdout) if p.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            d = None
        if isinstance(d, dict) and (d.get("rc") or d.get("result") or d.get("LoadState") not in ("", "not-found")):
            found = (host, {k2: str(d.get(k2) or "") for k2 in ("LoadState", "ActiveState", "rc", "result")})
            break
    _ELSEWHERE[k] = (time.monotonic(), found)
    return found


def cmd_state(a) -> int:
    print(json.dumps(own_state(a.sid, a.unit)))
    return 0


def own_ended(sid: str, window_s: float, now: float | None = None) -> list[dict]:
    """[{unit, slug, name, log, started_utc, end, rc}] of the shoal's jobs this host started and ran itself that left an exit
    code in the last `window_s`: what `job ended` prints for another host. A job placed on another host is in that
    host's ~/shoal-jobs and is read from its record here (remote_ends)."""
    now = time.time() if now is None else now
    sdir, prefix, out = paths(sid, "x")["sdir"], unit_name(sid, "", "").rstrip("-") + "-", []
    try:
        with os.scandir(sdir) as entries:
            ended = [(e.name[:-len(".rc")], e.stat().st_mtime) for e in entries
                     if e.name.startswith(prefix) and e.name.endswith(".rc")]
    except OSError:
        return []
    for unit, end in ended:
        if now - end > window_s or job_host(sid, unit):
            continue
        try:
            with open(os.path.join(sdir, f"{unit}.json")) as fh:
                m = json.load(fh)
            with open(os.path.join(sdir, f"{unit}.rc")) as fh:
                rc = fh.read(16).strip()
        except (OSError, ValueError):
            continue
        if isinstance(m, dict) and m.get("slug"):
            out.append({"unit": unit, "end": end, "rc": rc,
                        **{k: str(m.get(k) or "") for k in ("slug", "name", "log", "started_utc")}})
    return sorted(out, key=lambda x: x["end"])


def cmd_ended(a) -> int:
    print(json.dumps(own_ended(a.sid, a.hours * 3600)))
    return 0


FAR_ENDED_FAIL_S = 600.0  # a host that did not answer is not asked again for this long


def far_ended(sid: str, window_s: float, ttl_s: float = REMOTE_STATE_TTL_S, timeout: float = 20) -> list[dict]:
    """own_ended of every other pool host, each with its `host`: the jobs a role started there by ssh to that host's own
    `shoal job run`, which leave no record here. The answer is kept in the shoal's state dir for `ttl_s`, for all
    readers on this host (every role has a watcher), and one of them asks while the others read the last answer. A host
    that does not answer, or whose shoal does not know `job ended`, keeps its last answer."""
    import fcntl
    import pool_cli
    import routes
    out = []
    for host in pool_cli.pool_names():
        r = routes.route(host)
        if host == config.server() or r is None:
            continue
        path = os.path.join(paths(sid, "x")["sdir"], f"far-ended-{host}")

        def kept() -> dict:
            try:
                with open(path) as fh:
                    d = json.load(fh)
                return d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                return {}

        def fresh(d: dict) -> bool:
            return 0 <= time.time() - float(d.get("asked") or 0) < (ttl_s if d.get("ok") else FAR_ENDED_FAIL_S)

        d = kept()
        if not fresh(d):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(f"{path}.lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    lock = None  # another reader asks now
                if lock is not None and not fresh(d := kept()):
                    try:
                        p = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(
                            r, "job", "ended", "--shoal", sid, "--hours", f"{window_s / 3600:g}")],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
                        rows = json.loads(p.stdout) if p.returncode == 0 else None
                    except (OSError, subprocess.TimeoutExpired, ValueError):
                        rows = None
                    ok = isinstance(rows, list)
                    d = {"asked": time.time(), "ok": ok, "rows": rows if ok else d.get("rows") or []}
                    with open(f"{path}.tmp", "w") as fh:
                        json.dump(d, fh)
                    os.replace(f"{path}.tmp", path)
        out += [dict(x, host=host) for x in d.get("rows") or [] if isinstance(x, dict) and x.get("unit")]
    return out


def unit_state(unit: str) -> dict[str, str]:
    r = _systemctl("show", f"{unit}.service", "-p", "LoadState,ActiveState,SubState,Result,ExecMainStatus,ControlGroup")
    d = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition("=")
        d[k] = v
    return d


UNITS_PER_CALL = 500  # unit names on one command line


def units_active(units: list[str], host: str = "", timeout: float = 30) -> tuple[dict[str, str], set[str]]:
    """({unit: ActiveState}, the units whose lease-grant marker is there) for many units at once, here or on `host`: one
    call for all of them, where unit_state and remote_state take one each. A unit systemd no longer knows reads
    `inactive`; one with no answer (the host is unreachable) is absent."""
    states: dict[str, str] = {}
    granted: set[str] = set()
    for i in range(0, len(units), UNITS_PER_CALL):
        part = units[i:i + UNITS_PER_CALL]
        show = ["show", "-p", "Id,ActiveState", *(f"{u}.service" for u in part)]
        try:
            if host:
                names = " ".join(shlex.quote(u) for u in part)
                r = _ssh(host, f"systemctl --user {shlex.join(show)} 2>/dev/null; echo ---; cd {REMOTE_DIR} 2>/dev/null && "
                               f'for u in {names}; do [ -s "$u.granted" ] && echo "$u"; done; true', timeout=timeout)
                out, _, marks = r.stdout.partition("---\n")
                granted.update(marks.split())
            else:
                out = _systemctl(*show).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for block in out.split("\n\n"):
            d = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if d.get("Id") and d.get("ActiveState"):
                states[d["Id"].removesuffix(".service")] = d["ActiveState"]
    return states, granted


# ---- memory pressure ----------------------------------------------------------------------------------
THROTTLE_FULL_PCT = 50.0  # a job whose cgroup's `full` memory pressure averages this over 60 s or more is throttled


def cgroup_root() -> str:
    """Where the unified cgroup tree is mounted (SHOAL_CGROUP_ROOT points the tests at a fake one)."""
    return config.env("CGROUP_ROOT", "/sys/fs/cgroup")


def parse_pressure(text: str) -> dict:
    """A PSI file (`some avg10=.. avg60=.. avg300=.. total=..` and `full ...`) as {"some": {...}, "full": {...}}."""
    out: dict = {}
    for line in str(text or "").splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        vals = {}
        for kv in parts[1:]:
            k, _, v = kv.partition("=")
            if k in ("avg10", "avg60", "avg300"):
                try:
                    vals[k] = float(v)
                except ValueError:
                    pass
        out[parts[0]] = vals
    return out


def pressure_from(cgroup: str, unit_text: str, parent_text: str) -> dict:
    """{"unit": psi, "parent": psi, "parent_name": "shoal-jobs.slice", "throttled": bool} from a unit's cgroup path
    and the two PSI files' text; {} when there is no reading."""
    unit = parse_pressure(unit_text)
    if not unit:
        return {}
    parent = cgroup.rstrip("/").rsplit("/", 1)[0] if "/" in cgroup.strip("/") else ""
    out = {"unit": unit, "throttled": throttled(unit)}
    par = parse_pressure(parent_text)
    if par and parent:
        out.update(parent=par, parent_name=parent.rsplit("/", 1)[-1])
    return out


def pressure_of(cgroup: str) -> dict:
    """The memory pressure of a local unit's cgroup (a path as systemd's ControlGroup gives it) and of its parent
    slice; {} when the unit has no cgroup (not running) or the files cannot be read."""
    if not cgroup:
        return {}
    root = cgroup_root().rstrip("/")
    parent = cgroup.rstrip("/").rsplit("/", 1)[0]
    return pressure_from(cgroup, _read_raw(f"{root}{cgroup}/memory.pressure"),
                         _read_raw(f"{root}{parent}/memory.pressure") if parent else "")


def throttled(psi: dict) -> bool:
    return float((psi.get("full") or {}).get("avg60") or 0.0) >= THROTTLE_FULL_PCT


def _psi_short(psi: dict) -> str:
    def two(kind: str) -> str:
        v = psi.get(kind) or {}
        return f"{v.get('avg10', 0):.0f}/{v.get('avg60', 0):.0f}%"
    return f"some {two('some')} full {two('full')}"


def pressure_text(pr: dict) -> str:
    """One line: the job's and its slice's memory pressure (avg10/avg60), and the verdict when it is throttled."""
    if not pr:
        return ""
    line = f"memory pressure (avg10/avg60): job {_psi_short(pr['unit'])}"
    if pr.get("parent"):
        line += f"; {pr.get('parent_name') or 'parent'} {_psi_short(pr['parent'])}"
    if pr.get("throttled"):
        line += (f"; THROTTLED (full avg60 {pr['unit']['full'].get('avg60', 0):.0f}% >= {THROTTLE_FULL_PCT:g}%: its "
                 f"tasks stall on memory most of the time, so it makes little progress"
                 + (f"; {pr.get('parent_name')} is at its memory ceiling" if throttled(pr.get("parent") or {}) else "")
                 + ")")
    return line


def _read_raw(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read()
    except (OSError, TypeError):
        return ""


class ThrottleWatch:
    """What one `job wait` saw of its job's memory pressure: one JOB-THROTTLED line (and event) the first time
    the job is throttled, and a note beside the verdict."""

    def __init__(self, a, unit: str):
        self.a, self.unit = a, unit
        self.first = ""
        self.peak = 0.0
        self.last = ""

    def see(self, pr: dict) -> None:
        if not pr or not pr.get("throttled"):
            return
        self.peak = max(self.peak, float(pr["unit"]["full"].get("avg60") or 0.0))
        self.last = pressure_text(pr)
        if not self.first:
            self.first = now_iso()
            print(f"JOB-THROTTLED {self.unit}: {self.last}")
            _emit(self.a.sid, self.a.slug or "?", "job-throttled", f"{self.unit}: {self.last}"[:200])

    def verdict_note(self) -> str:
        if not self.first:
            return ""
        return (f"memory: the job was throttled during its run (first seen {self.first}, full avg60 peak "
                f"{self.peak:.0f}%): it may have run slow for lack of memory, not for its own work")


# ---- the jobs-slice memory guard (slice_guard.py) -------------------------------------------------------
# `resources watch` stops the job that thrashes `shoal-jobs.slice` (slice_guard.py) and first writes why to
# `<unit>.guard` beside the job's rc file (or under ~/shoal-jobs for a job started here from another host), so its
# `wait` names the guard in the verdict instead of reading a stop as `result=failed` or `UNIT-GONE-NO-STATUS`.

def slice_cgroup() -> str:
    """`shoal-jobs.slice`'s cgroup path as systemd gives it (`ControlGroup`, below the cgroup root), or "" when the
    slice is not running or the user manager cannot be asked. The lookup slice_usage_script makes, in Python."""
    try:
        r = _systemctl("show", "-p", "ControlGroup", "--value", JOBS_SLICE)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def unit_owner(unit: str) -> dict:
    """{"sid", "slug", "name", "meta"} of a job unit (`shoal-<sid>-<slug>-<name>`, unit_name) on this host: the shoal
    whose state dir holds its record, else (a job started here from another host, whose record stays there) the
    shoal whose spec in the ledger clone has a role the rest of the name starts with; {} when neither is found."""
    unit = unit[:-len(".service")] if unit.endswith(".service") else unit
    if not unit.startswith(UNIT_PREFIX + "-"):
        return {}
    parts = unit.split("-")[1:]
    cands = ["-".join(parts[:n]) for n in range(1, len(parts))]
    for sid in cands:
        meta_path = os.path.join(state_dir(sid), "jobs", f"{unit}.json")
        try:
            with open(meta_path) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(m, dict):
            return {"sid": sid, "slug": str(m.get("slug") or ""), "name": str(m.get("name") or ""), "meta": m}
    try:
        from layout import spec_path
        from roles import ShoalSpec
        root = config.ledger_dir()
    except Exception:  # noqa: BLE001 - no ledger clone here: the unit stays unattributed
        return {}
    for sid in cands:
        path = spec_path(root, sid)
        if not os.path.isfile(path):
            continue
        try:
            spec = ShoalSpec.load(path)
        except Exception:  # noqa: BLE001
            continue
        rest = unit[len(f"{UNIT_PREFIX}-{sid}-"):]
        for slug in sorted((r.slug for r in spec.roles), key=len, reverse=True):
            if rest.startswith(f"{slug}-"):
                return {"sid": sid, "slug": slug, "name": rest[len(slug) + 1:], "meta": {}}
    return {}


def guard_path(unit: str, owner: dict | None = None) -> str:
    """Where the guard's record for `unit` goes: beside its rc file when this host holds its record (unit_owner), else
    in ~/shoal-jobs, where a job started here over ssh writes its rc (remote_paths; host_paths reads it there)."""
    owner = unit_owner(unit) if owner is None else owner
    if owner.get("meta") and not owner["meta"].get("host"):
        return paths(owner["sid"], owner["meta"].get("unit") or unit)["guard"]
    return remote_paths(unit, os.path.expanduser("~"))["guard"]


def record_raise(owner: dict, unit: str, raised: dict) -> None:
    """Keep the guard's raise of a job's own memory cap (slice_guard.raise_cap) in the job's record on this host, so
    `job status` and an oom verdict name the ceilings it runs under. Best effort: the raise itself is already live."""
    if not owner.get("meta"):
        return  # started from another host, which holds the record
    path = paths(owner["sid"], unit)["meta"]
    try:
        with open(path) as fh:
            meta = json.load(fh)
        meta.setdefault("memory_raised", []).append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                     "from": fmt_size(raised["from_bytes"]),
                                                     "to": fmt_size(raised["high_bytes"])})
        meta["memory_high"] = fmt_size(raised["high_bytes"])
        if raised.get("max_bytes"):
            meta["memory_max"] = fmt_size(raised["max_bytes"])
        write_guard(path, meta)
    except (OSError, ValueError):
        return


def write_guard(path: str, rec: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(rec, fh)
    os.replace(tmp, path)


def parse_guard(text: str) -> dict:
    try:
        rec = json.loads(text or "")
    except ValueError:
        return {}
    return rec if isinstance(rec, dict) and rec.get("unit") else {}


def read_guard(path: str, meta: dict | None = None) -> dict:
    """The guard's record for this run of a job, or {}: one older than the run's start (meta's started_utc) is a
    previous run's."""
    rec = parse_guard(_read_raw(path)) if path else {}
    return guard_of_run(rec, meta)


def guard_of_run(rec: dict, meta: dict | None = None) -> dict:
    started = str((meta or {}).get("started_utc") or "")
    if rec and started and str(rec.get("ts") or "") < started:
        return {}
    return rec


def guard_word(rec: dict) -> str:
    return "host-oom" if rec.get("killer") else "guard-stop"


def killed_unexplained(rc, guard: dict, result: str) -> bool:
    """A job that ended on SIGTERM or SIGKILL, or as `oom-kill` (systemd says so for a kill by systemd-oomd too), with no
    record of why: the host's killer is looked up beside the sampler's fast path, so its record can come a few seconds after
    the job's end (KILL_RECORD_S)."""
    return not guard and (rc in (143, 137) or result == "oom-kill")


KILL_RECORD_S = 8.0


def guard_detail(rec: dict) -> str:
    """What the guard measured and what the owner should do: the verdict's explanation, the role's mail and the page."""
    if rec.get("killer") == "systemd-oomd":
        return (f"ended by the host's systemd-oomd at {rec.get('ts', '?')}, not by shoal and not at a limit of its own: the memory "
                f"pressure of {JOBS_SLICE} stood at {rec.get('slice_pct', '?')}% for its whole window, and it takes the job that "
                f"reclaims the most, which need not be the one that filled the slice; this one's memory peak in that spell was "
                f"{gib(rec.get('peak_bytes'))}. Relaunch it from its last resume-safe checkpoint once there is room")
    if rec.get("killer"):
        top, what = rec.get("top") or {}, "nothing outside the jobs held much then"
        if top:
            import host_memory
            what = f"a command outside every job unit held {gib((top.get('rss_mib') or 0) << 20)} then: {host_memory._top_text(top)}"
        end = ("The job lost that process and runs on: check its log" if rec.get("runs_on") else
               "Relaunch it from its last resume-safe checkpoint once there is room")
        return (f"ended by the host's own out-of-memory killer ({rec['killer']}, {rec.get('signal', '?')}) at {rec.get('ts', '?')}, "
                f"not by shoal: {gib(rec.get('avail_bytes'))} of {gib(rec.get('total_bytes'))} were available, the process it "
                f"picked held {gib(rec.get('held_bytes'))}, and {what}. {end}")
    if rec.get("stall"):
        mins = round(float(rec.get("window_s") or 0) / 60)
        return (f"stopped by the {JOBS_SLICE} memory guard at {rec.get('ts', '?')} as STALLED: it sat at its own "
                f"memory cap ({gib(rec.get('current_bytes'))} of a {gib(rec.get('unit_high_bytes'))} MemoryHigh), its "
                f"GPUs ({', '.join(rec.get('gpus') or []) or '?'}) read idle (at most {rec.get('gpu_util_max', '?')}% "
                f"busy) and its log was silent for {round(float(rec.get('log_silent_s') or 0) / 60)} min, while the "
                f"host's memory pressure (full avg300) stayed above {rec.get('threshold', '?')}% for {mins} min (peak "
                f"{rec.get('host_full300_max', '?')}%). A GPU job paging CPU-offloaded layers through a capped slice "
                f"makes no progress and stalls every other job. Relaunch it from its last resume-safe checkpoint "
                f"with less CPU offload (size it from the jobs slice's "
                f"MemoryHigh, not the host's RAM), a smaller model or batch, or on a host whose jobs slice holds it, "
                f"and declare --memory-gib N so `job run` can judge it")
    if rec.get("host_short"):
        return (f"stopped by the memory guard at {rec.get('ts', '?')} because the HOST ran out of memory: "
                f"{gib(rec.get('avail_bytes'))} of {gib(rec.get('total_bytes'))} available, every task stalled "
                f"{rec.get('stall_pct', '?')}% of the time, and this job held the most ({gib(rec.get('held_bytes'))}). "
                f"It was killed at once, with no time to save. Relaunch it from its last resume-safe checkpoint with a "
                f"smaller footprint or on a host with more memory, and declare --memory-gib N")
    new = ", ".join(f"{o['unit']} ({round(o['age_s'] / 60)} min before, {gib(o.get('held_bytes'))})" for o in rec.get("fresh") or [])
    new = (f" Jobs that had just started beside it: {new}. The slice was filled by all of them together: start one large job, "
           f"then the next when it has reached its size.") if new else ""
    how = (f"it had the most reclaim in the slice ({rec['pgscan_delta']} pages scanned over the window)"
           if rec.get("picked_by") == "pgscan" else
           f"it had started only {round((rec.get('age_s') or 0) / 60, 1):g} min before and held enough to matter, so it loses the least"
           if rec.get("picked_by") == "fresh" else
           f"it stood still at its OWN cap ({gib(rec.get('current_bytes'))} of a {gib(rec.get('unit_high_bytes'))} MemoryHigh) with "
           f"no room in the slice to raise it: declare a larger --memory-gib"
           if rec.get("picked_by") == "own-cap" else "it held the most memory in the slice")
    peak = rec.get("peak_bytes") or rec.get("current_bytes")
    return (f"stopped by the {JOBS_SLICE} memory guard at {rec.get('ts', '?')}: the slice's full memory pressure "
            f"stayed at or above {rec.get('threshold', '?')}% (avg10) for {rec.get('sustained_s', '?')} s, peak "
            f"{rec.get('full10_max', '?')}%, and {how}; its memory peak {gib(peak)}.{new} Re-run it on "
            f"a host with a larger slice ([jobs] slice_memory_high in that host's config) or cut its resident memory, "
            f"and declare --memory-gib N so the slice check refuses it where it cannot fit")


def _emit(sid: str, slug: str, kind: str, note: str, extra: dict | None = None) -> None:
    """One watch_event; `extra` adds structured fields (a placement's hosts and predicted starts)."""
    try:
        from shoal_telemetry import append_event, build_event, resolve_dir
        ev = build_event(sid, slug, "script", "watch_event", [f"kind={kind}", f"slug={slug}", f"note={note}"])
        ev.update(extra or {})
        append_event(resolve_dir(None, sid), ev)
    except Exception as exc:  # noqa: BLE001
        print(f"(telemetry emit failed: {exc})", file=sys.stderr)


def tail(path: str, n: int = 15) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 8192))
            return "\n".join(fh.read().decode("utf-8", "replace").splitlines()[-n:])
    except OSError:
        return "(no log)"


def last_line(path: str) -> str:
    """A running job's latest log line: what it is doing now, e.g. queued behind CI before it starts
    (measured 2026-10-13: a job read as 'running' for 2 h while its first step waited for an idle
    Azure queue, and nothing outside the log said so)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - 4096))
            lines = [x.strip() for x in fh.read().decode(errors="replace").splitlines() if x.strip()]
        return lines[-1][:160] if lines else ""
    except OSError:
        return ""


def job_meta(sid: str, name: str, slug: str = "") -> dict:
    """The recorded meta of a job by name (any role's, or `slug`'s), or {}."""
    return next((m for m in records(sid) if m.get("name") == name and (not slug or m.get("slug") == slug)), {})


def _run_remote(a, cmd: list[str], unit: str, p: dict) -> int:
    host = a.on
    cwd = a.cwd or ""
    if not cwd:
        print("ERROR: job run --on needs --cwd (a directory that already exists on the remote host)")
        return 1
    home = "" if a.dry_run else remote_home(host)
    if not a.dry_run and not home:
        print(f"ERROR: ssh to {host} failed (no home directory answer); is the host reachable non-interactively?")
        return 2
    rp = remote_paths(unit, home)
    st = remote_state(host, unit)
    if st.get("ActiveState") in ("active", "activating", "reloading"):
        print(f"JOB-ALREADY-RUNNING {unit} on {host} (follow it with `shoal job wait --shoal {a.sid} --slug {a.slug} --name {a.name}`)")
        return 4
    boot_id = st.get("boot_id", "")  # the wait tells a reboot from a local loss by comparing it
    spec = dict(getattr(a, "alert", None) or {})
    if spec and getattr(a, "placed", False):
        spec["gate"] = rp["granted"]  # a placed job's stall clock starts at its lease grant, not while it queues
    inner = wrapper_script(rp["rc"], {"py": rp["alert_py"], "log": rp["log"], "file": rp["alert"],
                                      "spec": rp["alert_spec"]} if spec else None,
                           threads=getattr(a, "thread_mode", "") == "auto", pages=not getattr(a, "ci_env", ""))
    stage_alert = ""
    if spec:  # the scanner and its spec travel with the job: the other host needs no shoal checkout for them
        import base64
        with open(SCANNER, "rb") as fh:
            src = base64.b64encode(fh.read()).decode()
        js = base64.b64encode(json.dumps(spec).encode()).decode()
        stage_alert = (f"echo {src} | base64 -d > {shlex.quote(rp['alert_py'])} && "
                       f"echo {js} | base64 -d > {shlex.quote(rp['alert_spec'])} && ")
    adopt_target_slice(a, host)
    high, mx = _slice_limits(a)
    swap = _slice_swap(a)
    slice_sh = ensure_slice_script(high, mx, swap, create_only=True)
    rargv = ["systemd-run", "--user", "--unit", unit, "--collect", "--quiet",
             "-p", f"WorkingDirectory={cwd}",
             "-p", f"StandardOutput=append:{rp['log']}", "-p", f"StandardError=append:{rp['log']}"]
    rargv += unit_limits(a, JOBS_SLICE if slice_sh else "") + result_hook(rp["result"])
    for kv in accounts.expand_unit_env(a.env or [], home or "~"):
        rargv += ["-E", kv]
    rargv += ["/bin/bash", "-c", inner, "shoal-job"] + cmd
    launch = " ".join(shlex.quote(x) for x in rargv)
    script = (f"test -d {shlex.quote(cwd)} || {{ echo 'no such remote cwd: {cwd}' >&2; exit 3; }}; "
              f"mkdir -p {shlex.quote(os.path.dirname(rp['log']))} && rm -rf {rp['rc']} {rp['result']} {rp['granted']} {rp['claim']} {rp['alert']} {rp['guard']} && "
              f"{stage_alert}"
              f"printf '\\n### job {unit} start on %s\\n' \"$(date -u +%FT%TZ)\" >> {rp['log']} && {slice_sh + ' && ' if slice_sh else ''}{launch}")
    if a.dry_run:
        print(f"[dry-run] ssh {host} {script}")
        return 0
    try:
        r = _ssh(host, script)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: ssh to {host} failed: {exc}")
        return 2
    if r.returncode != 0:
        print(f"ERROR: remote start on {host} failed rc={r.returncode}: {(r.stdout + r.stderr).strip()[-300:]}")
        return 2
    os.makedirs(p["sdir"], exist_ok=True)
    meta = {"unit": unit, "shoal": a.sid, "slug": a.slug, "name": a.name, "cmd": cmd, "cwd": cwd,
            "started_utc": now_iso(), "host": host, "log": rp["log"], "rc_file": rp["rc"],
            "memory_high": a.memory_high, "memory_max": a.memory_max, "class": getattr(a, "job_class", "ci"),
            "no_swap": bool(getattr(a, "no_swap", False)), "swap_reason": getattr(a, "swap_reason", ""),
            "slice": _slice_meta(a, high, mx, swap) if slice_sh else {}, "boot_id": boot_id, **_accounts_meta(a),
            **_fit_meta(a)}
    if spec:
        meta["alert"] = spec
    with open(p["meta"], "w") as fh:
        json.dump(meta, fh, indent=1)
    if os.path.exists(p["alert_seen"]):
        os.remove(p["alert_seen"])
    _emit(a.sid, a.slug, "job-start", f"{unit} on {host} {' '.join(cmd)[:100]}")
    print(f"JOB-STARTED {unit} on {host} log={host}:{rp['log']}{_accounts_text(meta)}\n"
          f"follow with (background command, re-arm freely): "
          f"{config.cli()} job wait --shoal {a.sid} --slug {a.slug} --name {a.name}")
    return 0


def cmd_run(a) -> int:
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        print("ERROR: job run needs a command after --")
        return 1
    a.alert, why = alert_spec(a)
    if why:
        print(f"ERROR: {why}")
        return 1
    a.critical = str(getattr(a, "critical", "") or "").strip()
    if a.critical and not float(getattr(a, "memory_gib", 0) or 0) > 0:
        print("ERROR: --critical needs --memory-gib N: that much memory is kept for the job")
        return 1
    if (getattr(a, "threads", None) or 0) < 0:
        print("ERROR: --threads takes 0 (leave OMP_NUM_THREADS alone) or a positive number")
        return 1
    if not getattr(a, "place", ""):  # only a placed job takes the lease (pool_cli); without one the flag did nothing
        for kind in ("light", "heavy"):
            if getattr(a, f"cpu_{kind}", False):
                print(f"ERROR: --cpu-{kind} takes its lease only with --place auto|<host>; a job without --place takes it "
                      f"around its own command: `<lease helper> --lease cpu-{kind} -- <cmd>` (nothing started)")
                return 1
    resv = getattr(a, "reservation", None)
    if resv is not None and not resv.strip():
        print("ERROR: --reservation is empty: the request it came from gave no id, so nothing was granted (nothing started)")
        return 1
    if resv and getattr(a, "place", "") and getattr(a, "job_class", "ci") != "research":
        print("ERROR: --reservation with --place is for --class research (a CI job takes its lease; nothing started)")
        return 1
    a.thread_mode = thread_choice(a)
    a.env = accounts.unit_env() + list(a.env or [])  # the role's own account; an --env names another (the last wins)
    _view = None
    try:  # a freeze (before a restart or maintenance window) starts no new jobs
        from ledger import Ledger, View
        from roles import ShoalSpec, find_spec
        _spec = ShoalSpec.load(find_spec(a.sid, getattr(a, "spec", "") or ""))
        _view = View(Ledger(a.sid, root=_spec.ledger_dir, sync=False), _spec)
        _fz = _view.freeze()
    except Exception:  # noqa: BLE001 - no spec/ledger reachable (tests, ad-hoc use): not frozen
        _fz = None
    size_from_demand(a)
    try:  # the memory ceilings: --memory-max, else the host config's [jobs], the spec's features.placement, defaults
        import pool
        lim = memory_limits(_spec if _view is not None else None)
        if a.memory_max is None:
            a.memory_max = lim["job_memory_max"]
        else:
            size = pool.memory_size(a.memory_max)
            if size is None:
                print(f"ERROR: --memory-max {a.memory_max!r} is not a size (16G, 512M, 25%; 0 or '' for none)")
                return 1
            a.memory_max = size
        high = pool.memory_size(a.memory_high)
        if high is None:
            print(f"ERROR: --memory-high {a.memory_high!r} is not a size (24G, 512M, 25%; 0 or '' for none)")
            return 1
        a.memory_high = high
        a.job_slice = {"high": lim["jobs_slice_memory_high"], "max": lim["jobs_slice_memory_max"],
                       "reserve": lim["jobs_slice_reserve"], "swap": config.jobs_slice_swap()}
    except Exception as exc:  # noqa: BLE001 - a bad config never blocks a job: run it with the defaults
        print(f"(job memory ceilings unreadable: {exc}; using the defaults)", file=sys.stderr)
        import pool
        a.memory_max = pool.MEMORY_DEFAULTS["job_memory_max"] if a.memory_max is None else (pool.memory_size(a.memory_max) or "")
        a.memory_high = pool.memory_size(a.memory_high) or ""
        a.job_slice = {"high": pool.MEMORY_DEFAULTS["jobs_slice_memory_high"],
                       "max": pool.MEMORY_DEFAULTS["jobs_slice_memory_max"],
                       "reserve": pool.MEMORY_DEFAULTS["jobs_slice_reserve"], "swap": False}
    if _fz is not None:
        print(f"JOB-REFUSED: freeze active since {_fz['ts']} ({_fz.get('note') or 'no note'}); "
              f"the maintainer lifts it with `shoal freeze off`")
        return 5
    import maintenance  # a host under a maintenance window (a planned reboot, reset or hang test) takes no new job
    why = maintenance.refusal(_view, getattr(a, "on", "") or getattr(a, "place", "") or "")
    if why:
        print(f"JOB-REFUSED: {why}. A lease or pool hold would not survive the host's reboots, so this is the guard")
        return 5
    import priority  # a priority window: GPUs and heavy CPU/memory for one program, others capped (priority.py)
    # an approval may name hosts: judge the host the job runs on (--on, a pinned --place), any host for --place auto
    if getattr(a, "on", ""):
        target = maintenance.server_of(a.on)
    elif getattr(a, "place", ""):
        target = "*" if a.place == "auto" else a.place
    else:
        target = None
    why = priority.job_refusal(a.slug, priority.job_wants(getattr(a, "needs", "cpu"), getattr(a, "cpu_heavy", False), cmd),
                               host=target)
    if why:
        print(f"JOB-REFUSED: {why}")
        return 5
    try:
        capped = priority.capped_max(a.slug, a.memory_max, host=target)
    except Exception:  # noqa: BLE001 - a broken window never blocks a job
        capped = None
    if capped:
        print(f"(priority window: MemoryMax {capped} for this job, from {a.memory_max or 'none'})", file=sys.stderr)
        a.memory_max = capped
    fit_in_slice(a, say=not getattr(a, "on", ""))  # a job for another host: its slice speaks (adopt_target_slice)
    a.no_swap, a.swap_reason = swap_choice(a, needs_gpus(getattr(a, "needs", "cpu")))
    unit = unit_name(a.sid, a.slug, a.name)
    p = paths(a.sid, unit)
    if getattr(a, "place", ""):
        if getattr(a, "on", ""):
            print("ERROR: --place and --on are exclusive (--place <host> pins a pool host)")
            return 1
        import pool_cli  # placement judges each host's slice headroom itself (pool.compatible)
        return pool_cli.run_placed(a, cmd, unit, p)
    rhost = ""
    if resv:  # without --place too, the job starts only inside the reservation it names
        import pool_cli
        rhost = maintenance.server_of(getattr(a, "on", "") or "")
        if pool_cli.check_reservation(a, rhost) is None:
            return 3
    if getattr(a, "on", ""):
        if not admit(a, a.on):
            return 5
        return _in_reservation(a, rhost, unit, _run_remote(a, cmd, unit, p))
    st = unit_state(unit)
    if st.get("ActiveState") in ("active", "activating", "reloading"):
        print(f"JOB-ALREADY-RUNNING {unit} (follow it with `shoal job wait --shoal {a.sid} --slug {a.slug} --name {a.name}`)")
        return 4
    if not admit(a):
        return 5
    return _in_reservation(a, rhost, unit, _run_local(a, cmd, unit, p))


def _in_reservation(a, host: str, unit: str, rc: int) -> int:
    """`rc`, after a started job that named its reservation is recorded in it, so the reservation lasts as long as it."""
    if host and rc == 0 and not getattr(a, "dry_run", False):
        import pool_cli
        pool_cli.attach(host, config.server(), a.reservation, unit)
    return rc


DEFAULT_MEMORY_HIGH = "24G"


def demand_ceilings(demand_gib: float) -> tuple[str, str]:
    """(MemoryHigh, MemoryMax) for a job that declares `demand_gib` (--memory-gib): its demand, and the demand plus a
    margin of a quarter (at least 4G), in whole GiB rounded up."""
    import math
    high = math.ceil(demand_gib)
    return f"{high}G", f"{math.ceil(demand_gib + max(4.0, demand_gib / 4))}G"


def size_from_demand(a) -> None:
    """A declared demand (--memory-gib) sizes the unit unless --memory-high / --memory-max were given: before, it was only
    the admission and placement demand, and the unit kept the default ceilings (measured 2026-12-12: a capture declaring
    32 GiB ran under the research default MemoryMax 16G and was OOM-killed while loading). Without a demand, MemoryHigh
    defaults to 24G and MemoryMax to the configured default as before. Either is then capped to the slice
    (fit_in_slice)."""
    demand = float(getattr(a, "memory_gib", 0) or 0)
    high, mx = demand_ceilings(demand) if demand > 0 else (DEFAULT_MEMORY_HIGH, None)
    if getattr(a, "memory_high", None) is None:
        a.memory_high = high
    if getattr(a, "memory_max", None) is None and mx is not None:
        a.memory_max = mx


def fit_in_slice(a, say: bool = True) -> None:
    """Cap the job's MemoryHigh and MemoryMax to the slice it runs in (slice_caps), with one note on stderr when a cap
    applies; the requested values are kept as `a.memory_requested` for the meta. `say=False` keeps the note for
    adopt_target_slice: a job started on another host is fitted again to that host's slice, and a note about the
    launcher's own slice misled before that (measured 2026-12-17: an operator read the launcher's caps for a job on the
    other host and sized a relaunch from them)."""
    a.slice_note = ""
    high, mx = _slice_limits(a)
    if not (high or mx):
        return  # no slice: the job runs outside it, under its own ceilings only
    lim = getattr(a, "job_slice", None) or {}
    total = host_memory_total() if any(str(v).endswith("%") for v in (high, mx, a.memory_high, a.memory_max,
                                                                       lim.get("reserve") or "")) else None
    new_high, new_max, notes = slice_caps(a.memory_high or "", a.memory_max or "", high, mx,
                                          lim.get("reserve") or "", total)
    if notes:
        a.slice_note = f"(jobs slice: {'; '.join(notes)})"
        if say:
            say_slice_note(a)
        a.memory_requested = {"high": a.memory_high or "", "max": a.memory_max or ""}
        a.memory_high, a.memory_max = new_high, new_max


def target_slice(a, host: str) -> dict:
    """The slice's live state on `host` (slice_usage), read once per launch and kept on `a`: the usage check and the
    remote start both need it, and each read is an ssh round trip."""
    got = getattr(a, "target_slice_usage", None)
    if isinstance(got, dict) and got.get("host") == host:
        return got["usage"]
    u = slice_usage(host)
    a.target_slice_usage = {"host": host, "usage": u}
    return u


def say_slice_note(a) -> None:
    """Print the note fit_in_slice kept, once."""
    if getattr(a, "slice_note", ""):
        print(a.slice_note, file=sys.stderr)
        a.slice_note = ""


def adopt_target_slice(a, host: str) -> None:
    """A job started on another host runs in that host's slice, so its caps come from that slice's live limits, not
    the launcher's host config: the job's ceilings are fitted again from what it asked for (fit_in_slice), and the
    meta records the limits it ran under. Nothing changes when the launcher runs jobs outside any slice (both limits
    off), or when the target's slice is not running, unreadable or unlimited: the launcher's limits stand then, and so
    does the note fit_in_slice kept about them."""
    if _adopt_target_slice(a, host):
        return
    say_slice_note(a)


def _adopt_target_slice(a, host: str) -> bool:
    high, mx = _slice_limits(a)
    if not (high or mx):
        return False
    u = target_slice(a, host)
    if not (u.get("ok") and u.get("running")):
        return False
    lh, lm = u.get("live_high_bytes"), u.get("live_max_bytes")
    if not (lh or lm):
        return False
    new = {"high": fmt_size(lh) if lh else "", "max": fmt_size(lm) if lm else ""}
    if (high, mx) == (new["high"], new["max"]):
        return False
    lim = dict(getattr(a, "job_slice", None) or {})
    lim.update(new, source=f"live on {host}")
    a.job_slice = lim
    asked = getattr(a, "memory_requested", None)
    if asked:
        a.memory_high, a.memory_max = asked.get("high", ""), asked.get("max", "")
    fit_in_slice(a)
    return True


def learned_peak_bytes(a) -> int:
    """What this job (same group, role and name) was last seen to need here: the memory peak in the guard's record
    of its previous run, when the jobs-slice guard stopped that run (slice_guard.py; a run that starts clears the
    record). 0 when there is none."""
    try:
        rec = parse_guard(_read_raw(paths(a.sid, unit_name(a.sid, a.slug, a.name))["guard"]))
    except Exception:  # noqa: BLE001 - a missing or unreadable record is no record
        return 0
    v = rec.get("peak_bytes") or rec.get("current_bytes")
    return int(v) if isinstance(v, (int, float)) and v > 0 else 0


def gpu_share_refusal(usage: dict, demand_gib: float, learned_bytes: int, high_cfg: str, gpus: int,
                      where: str = "", frac: float | None = None) -> dict:
    """The GPU-job share check: a job that asks for GPUs and declares (--memory-gib), or last showed (learned_bytes),
    more than `frac` ([jobs] gpu_job_slice_frac, 0.6) of the target slice's MemoryHigh is refused, whatever else the
    slice holds. A GPU job that big offloads model layers to CPU RAM, sits at its own cap with its GPUs idle and
    holds the slice and the host in reclaim (measured 2026-12-14: two such jobs at 25 to 31 GiB in a 32G slice, GPUs
    at 0% and no log output for 20 to 100 minutes, host full avg300 near 22% for an hour). A declared demand wins over
    a learned one, so a job whose footprint shrank can say so. {"checked", "refuse", "text", ...}; an unreadable or
    unlimited slice, or no footprint to judge, is not checked."""
    frac = config.jobs_gpu_slice_frac() if frac is None else frac
    on = f" on {where}" if where else ""
    if gpus <= 0:
        return {"checked": False, "refuse": False, "text": "not a GPU job"}
    declared = bool(demand_gib and demand_gib > 0)
    want = int(demand_gib * (1 << 30)) if declared else int(learned_bytes or 0)
    if want <= 0:
        return {"checked": False, "refuse": False, "text": "no declared or learned memory: GPU share not checked"}
    if not usage.get("ok"):
        return {"checked": False, "refuse": False, "text": f"{JOBS_SLICE}{on} unreadable: GPU share not checked"}
    high = slice_high_bytes(usage, high_cfg)
    if high is None:
        return {"checked": False, "refuse": False, "text": f"{JOBS_SLICE}{on} has no MemoryHigh: GPU share not checked"}
    cap = int(frac * high)
    out = {"checked": True, "refuse": want > cap, "high_bytes": high, "want_bytes": want, "frac": frac,
           "source": "declared" if declared else "learned"}
    src = "declares (--memory-gib)" if declared else "peaked at in its last run (stopped by the memory guard)"
    if out["refuse"]:
        out["text"] = (f"this GPU job {src} {gib(want)}, more than {frac:g} of {JOBS_SLICE}{on}'s MemoryHigh "
                       f"{gib(high)} ({gib(cap)}). A GPU job that big offloads model layers to CPU RAM, sits at its "
                       f"own memory cap with its GPUs idle and stalls every other job on the host. Run it on a host "
                       f"whose jobs slice is larger (--on or --place another host), or cut its footprint (less CPU "
                       f"offload, a smaller model or batch) and declare the smaller --memory-gib. The share is "
                       f"[jobs] gpu_job_slice_frac in the launching host's config; a job that must run on this host "
                       f"(a numerics parity run on its GPUs) passes --admit-over-slice \"<reason>\", which the job "
                       f"record keeps and the operator is told")
    else:
        out["text"] = f"GPU share: {gib(want)} is within {frac:g} of {gib(high)}"
    return out


def override_notice(a, text: str) -> None:
    """Record a waived admission rule where the operator reads it: a ledger msg from the role to `user`, and a
    `gpu-share-waived` event. A ledger that cannot be written (tests, ad-hoc use) only loses the msg."""
    _emit(a.sid, a.slug or "?", "gpu-share-waived", text[:200])
    try:
        from ledger import Ledger
        from roles import ShoalSpec, find_spec
        spec = ShoalSpec.load(find_spec(a.sid, getattr(a, "spec", "") or ""))
        Ledger(a.sid, root=spec.ledger_dir).append(a.slug or "user", "msg", to="user", kind="info", text=text[:500])
    except Exception as exc:  # noqa: BLE001 - the meta still records the waiver
        print(f"(ledger notice of the waiver not written: {str(exc)[:160]})", file=sys.stderr)


def settled(a, v: dict, demand: float, high_cfg: str, host: str) -> dict:
    """The verdict once the jobs that had just started show their size: while `v` asks for it (slice_admission's
    `settle_s`) the slice is read again every SETTLE_POLL_S, for SETTLE_S at most. One that still hangs on jobs started
    since is refused then."""
    if not v.get("settle_s") or a.dry_run:
        return v
    t0 = time.time()
    print(f"(waiting up to {SETTLE_S:.0f} s: {v['text']})", file=sys.stderr, flush=True)
    while v.get("settle_s") and time.time() - t0 < SETTLE_S:
        time.sleep(min(SETTLE_POLL_S, v["settle_s"] + 0.1))
        v = slice_admission(slice_usage(host), demand, high_cfg, host)
    v["waited_s"] = round(time.time() - t0)
    if v.get("settle_s"):
        v.update(refuse=True, text=f"{v['text']}. Launch one large job, then the next when it has reached its size")
    return v


def admit(a, host: str = "") -> bool:
    """The slice usage check for a job started here or with --on (slice_admission): False after printing JOB-REFUSED
    when its declared demand does not fit beside the slice's occupants, or when a job that asks for GPUs (--needs
    gpu...) declares, or last showed, more than [jobs] gpu_job_slice_frac of the slice's MemoryHigh
    (gpu_share_refusal). Under --dry-run it reports the verdicts and refuses nothing. The verdicts go to the meta as
    `slice_admission` and `gpu_share`. On another host the check reads that host's live slice and its own MemoryHigh
    (adopt_target_slice), never the launcher's configured one."""
    demand = float(getattr(a, "memory_gib", 0) or 0)
    high, mx = _slice_limits(a)
    if not (high or mx):
        return True  # a job outside the slice: caps only
    gpus = needs_gpus(getattr(a, "needs", "cpu"))
    learned = learned_peak_bytes(a) if gpus and demand <= 0 and not host else 0
    if demand <= 0 and not learned:
        return True  # no declared or learned demand: caps only
    if host:
        u = target_slice(a, host)
        adopt_target_slice(a, host)
        high_cfg = "" if u.get("live_high_bytes") else high
    else:
        u, high_cfg = slice_usage(host), high
    g = gpu_share_refusal(u, demand, learned, high_cfg, gpus, host)
    if g["checked"]:
        a.gpu_share = {k: g[k] for k in ("refuse", "high_bytes", "want_bytes", "frac", "source")}
    over = str(getattr(a, "admit_over_slice", "") or "").strip()
    if g["refuse"] and over:
        a.gpu_share["override"] = over
        text = (f"GPU-SHARE-WAIVED {unit_name(a.sid, a.slug, a.name)}{' on ' + host if host else ''}: "
                f"a GPU job at {gib(g['want_bytes'])} ({g['source']}), over {g['frac']:g} of the jobs slice's "
                f"MemoryHigh {gib(g['high_bytes'])}, admitted by --admit-over-slice: {over}. The memory guard still "
                f"stops it if it stalls at its cap with idle GPUs under host pressure")
        print(f"({text})", file=sys.stderr)
        if not a.dry_run:
            override_notice(a, text)
    elif g["refuse"]:
        if a.dry_run:
            print(f"[dry-run] GPU share check: would refuse: {g['text']}")
        else:
            print(f"JOB-REFUSED: {g['text']}")
            return False
    if demand <= 0:
        return True
    v = settled(a, slice_admission(u, demand, high_cfg, host), demand, high_cfg, host)
    a.slice_admission = {k: v[k] for k in ("checked", "refuse", "high_bytes", "current_bytes", "demand_bytes")
                         if k in v}
    a.slice_admission.update({k: v[k] for k in ("avail_bytes", "waited_s") if v.get(k)})
    if a.dry_run:
        print(f"[dry-run] slice check: {'would refuse: ' if v['refuse'] else ''}{v['text']}")
        return True
    if v["refuse"]:
        print(f"JOB-REFUSED: {v['text']}")
        return False
    if not v["checked"]:
        print(f"({v['text']})", file=sys.stderr)
    return True


def _run_local(a, cmd: list[str], unit: str, p: dict) -> int:
    cwd = os.path.abspath(a.cwd or os.getcwd())
    spec = dict(getattr(a, "alert", None) or {})
    if spec and getattr(a, "placed", False):
        spec["gate"] = p["granted"]  # a placed job's stall clock starts at its lease grant, not while it queues
    wrapper = ["/bin/bash", "-c", wrapper_script(p["rc"], {"py": SCANNER, "log": p["log"], "file": p["alert"],
                                                            "spec": p["alert_spec"]} if spec else None,
                                                     threads=getattr(a, "thread_mode", "") == "auto",
                                                     pages=not getattr(a, "ci_env", "")), "shoal-job"]
    high, mx = _slice_limits(a)
    swap = _slice_swap(a)
    slice_name = JOBS_SLICE if slice_unit_text(high, mx, swap) else ""
    argv = ["systemd-run", "--user", "--unit", unit, "--collect", "--quiet",
            "-p", f"WorkingDirectory={cwd}",
            "-p", f"StandardOutput=append:{p['log']}", "-p", f"StandardError=append:{p['log']}"]
    argv += unit_limits(a, slice_name) + result_hook(p["result"])
    for k in PASS_ENV:
        if os.environ.get(k):
            argv += ["-E", f"{k}={os.environ[k]}"]
    for kv in accounts.expand_unit_env(a.env or []):
        argv += ["-E", kv]
    argv += wrapper + cmd
    if a.dry_run:
        print("[dry-run] " + " ".join(shlex.quote(x) for x in argv))
        return 0
    os.makedirs(p["jdir"], exist_ok=True)
    os.makedirs(p["sdir"], exist_ok=True)
    if slice_name:
        ensure_slice(high, mx, swap=swap)
    for f in (p["rc"], p["result"], p["granted"], p["alert"], p["alert_seen"], p["guard"]):
        if os.path.exists(f):
            os.remove(f)
    if os.path.isdir(p["claim"]):
        os.rmdir(p["claim"])
    if spec:
        with open(p["alert_spec"], "w") as fh:
            json.dump(spec, fh)
    with open(p["log"], "a") as fh:
        fh.write(f"\n### {now_iso()} job {unit} start: {' '.join(shlex.quote(x) for x in cmd)} (cwd {cwd})\n")
    r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print(f"ERROR: systemd-run failed rc={r.returncode}: {(r.stdout + r.stderr).strip()[-300:]}")
        return 2
    meta = {"unit": unit, "shoal": a.sid, "slug": a.slug, "name": a.name, "cmd": cmd, "cwd": cwd,
            "started_utc": now_iso(), "log": p["log"], "rc_file": p["rc"],
            "memory_high": a.memory_high, "memory_max": a.memory_max, "class": getattr(a, "job_class", "ci"),
            "no_swap": bool(getattr(a, "no_swap", False)), "swap_reason": getattr(a, "swap_reason", ""),
            "slice": _slice_meta(a, high, mx, swap) if slice_name else {}, **_accounts_meta(a), **_fit_meta(a)}
    if spec:
        meta["alert"] = spec
    with open(p["meta"], "w") as fh:
        json.dump(meta, fh, indent=1)
    _emit(a.sid, a.slug, "job-start", f"{unit} {' '.join(cmd)[:120]}")
    print(f"JOB-STARTED {unit} log={p['log']}{_accounts_text(meta)}\n"
          f"follow with (background command, re-arm freely): "
          f"{config.cli()} job wait --shoal {a.sid} --slug {a.slug} --name {a.name}")
    return 0


def resolve(a) -> tuple[str, dict[str, str]]:
    unit = a.unit or find_unit(a.sid, a.slug, a.name)
    return unit, paths(a.sid, unit)


def _meta_for(a, unit: str) -> dict:
    try:
        return json.load(open(paths(a.sid, unit)["meta"]))
    except (OSError, ValueError):
        return {}


def yield_for_rescan(a, unit: str) -> bool:
    """A monitor must not keep its session uninterruptible past that session's rescan promise. The promise is the
    session's, whatever job this monitor follows: before 2026-12-12 only a monitor on the declared wait's own job
    yielded, and an OpenCode role whose wait named job A ran a foreground monitor on job C inside its turn for 8.8 h,
    past its rescan, while every wake (mail, a handoff, the rescan itself) queued behind that turn."""
    if not a.slug:
        return False
    from state import wait_status
    status, proof = wait_status(a.sid, a.slug)
    if status != "stale" or not proof:
        return False
    text = f"{unit} RESCAN-DUE: monitor yielded; job unit was not stopped. Revalidate and write a fresh queue/wait."
    print("JOB-WAIT-VERDICT " + text)
    _emit(a.sid, a.slug, "job-wait-yield", text)
    return True


# a placed job moved hosts while its waiter followed it: re-read the meta and follow it there
MOVED = -1000


def _placed_poll(a, unit: str, meta: dict, granted: str) -> bool:
    """Per-poll duties while a job's unit is active: a CI job's runtime budget (an `overrun` event and
    one page past it; never a kill) and, for a placed job, recording the lease grant and, as its single
    supervisor under features.placement, moving it while still queued. True when it moved."""
    import pool_cli
    if meta.get("started_utc"):
        pool_cli.budget_check(a, unit, meta, granted)
    if not meta.get("placement"):
        return False
    return pool_cli.supervise(a, unit, meta, granted) == "moved"


def _placed_gone(a, unit: str, meta: dict) -> str:
    """For a placed job whose unit is gone: "moved" (the meta now names another run), "moving" (a move
    is between stopping the unit and starting it elsewhere) or "" (a real verdict)."""
    if not meta.get("placement"):
        return ""
    now_meta = _meta_for(a, unit)
    if (now_meta.get("host") or "", now_meta.get("started_utc")) != (meta.get("host") or "", meta.get("started_utc")):
        return "moved"
    mv = (now_meta.get("placement") or {}).get("moving") or {}
    return "moving" if mv and time.time() - float(mv.get("ts") or 0) < 900 else ""


def _placed_verdict(a, unit: str, meta: dict, rc, granted: str, end_ts) -> None:
    if meta.get("placement"):
        import pool_cli
        pool_cli.on_verdict(a, unit, meta, rc, granted, end_ts)


def _alerted(a, unit: str, meta: dict, alerts: list[dict], where: str = "") -> bool:
    """Print a JOB-ALERT verdict for alerts this run has not reported, record them as reported, True if any."""
    if not meta.get("alert"):
        return False
    new = new_alerts(a.sid, unit, meta, alerts)
    if not new:
        return False
    started = meta.get("started_utc", "")
    first_n = new[0]["n"]
    seen = alert_seen(a.sid, unit, started)
    skipped = first_n - seen - 1  # a remote read carries only the newest few
    print(f"JOB-ALERT {unit}{where} ({len(new) + max(skipped, 0)} new; the job is still running): "
          + alert_text(new[-1]))
    for rec in new[:-1][-3:]:
        print(f"  earlier: {alert_text(rec)}")
    print(f"act on it (stop the job, fix and re-run, or let it run), then re-arm `{config.cli()} job wait "
          f"--shoal {a.sid} --slug {a.slug} --name {meta.get('name') or a.name}`: it continues after this alert")
    mark_alert_seen(a.sid, unit, started, new[-1]["n"])
    _emit(a.sid, a.slug or "?", "job-alert", f"{unit}: {alert_text(new[-1])}"[:200])
    return True


def _alert_note(a, unit: str, meta: dict, alerts: list[dict]) -> None:
    """Beside a verdict: the alerts of the run nobody reported before it ended (then recorded as reported)."""
    if not meta.get("alert"):
        return
    new = new_alerts(a.sid, unit, meta, alerts)
    if new:
        print(f"alerts during the run not reported before it ended: {len(new)} (last: {alert_text(new[-1])})")
        mark_alert_seen(a.sid, unit, meta.get("started_utc", ""), new[-1]["n"])


def _wait_remote(a, unit: str, meta: dict) -> int:
    host = meta["host"]
    rp = {"log": meta.get("log") or remote_paths(unit)["log"]}
    deadline = time.time() + a.timeout_min * 60 if a.timeout_min else None
    misses, late = 0, False
    watch = ThrottleWatch(a, unit)
    print(f"{now_iso()} waiting on {unit} on {host} (pid {os.getpid()})")
    while True:
        st = remote_state(host, unit)
        if not st:
            misses += 1
            if misses >= 10:
                print(f"JOB-VERDICT {unit} UNREACHABLE ({host} answered no ssh in {misses} polls; "
                      f"the job may still be running there)")
                return 6
        else:
            misses = 0
            if st.get("ActiveState") in ("active", "activating", "deactivating", "reloading"):
                watch.see(st.get("pressure") or {})
                if _placed_poll(a, unit, meta, st.get("granted", "")):
                    return MOVED
                if _alerted(a, unit, meta, job_alerts(a.sid, unit, meta, st), f" on {host}"):
                    return ALERT_RC
            else:
                gone = _placed_gone(a, unit, meta) if not st.get("rc") else ""
                if gone == "moved":
                    return MOVED
                if gone == "moving":
                    time.sleep(a.poll)
                    continue
                rc = int(st["rc"]) if (st.get("rc") or "").lstrip("-").isdigit() else None
                guard = guard_of_run(st.get("guard") or {}, meta)
                if killed_unexplained(rc, guard, unit_result(st.get("result") or "")) and not late:
                    late = True
                    time.sleep(KILL_RECORD_S)
                    continue
                if guard:
                    verdict = (f"JOB-VERDICT {unit} result={guard_word(guard)} exit={rc if rc is not None else '-'} "
                               f"({guard_detail(guard)})")
                elif unit_result(st.get("result") or "") == "oom-kill":
                    verdict = (f"JOB-VERDICT {unit} result=oom-kill exit={rc if rc is not None else '-'} "
                               f"({oom_detail(meta)}; see {host} journal for {unit}.service)")
                elif rc is not None:
                    verdict = f"JOB-VERDICT {unit} result={'success' if rc == 0 else 'failed'} exit={rc}"
                elif st.get("LoadState") == "not-found" and not meta:
                    verdict = f"JOB-VERDICT {unit} NOT-FOUND (never started there)"
                elif meta.get("boot_id") and st.get("boot_id") and st["boot_id"] != meta["boot_id"]:
                    # the host rebooted under the job: say so, rather than a gone unit that reads like an OOM kill
                    detail = reboot_detail(host)
                    verdict = (f"JOB-VERDICT {unit} HOST-REBOOTED (boot {meta['boot_id'][:8]} -> {st['boot_id'][:8]}"
                               + (f"; {detail}" if detail else "") + "; the job did not finish: re-run it)")
                else:
                    gone = "same boot, so the cause was on the host: the user manager or an OOM kill" if meta.get("boot_id") else ""
                    verdict = (f"JOB-VERDICT {unit} UNIT-GONE-NO-STATUS ({gone + '; ' if gone else ''}"
                               f"see {host} journal for {unit}.service)")
                print(verdict)
                if watch.verdict_note():
                    print(watch.verdict_note())
                _alert_note(a, unit, meta, job_alerts(a.sid, unit, meta, st))
                try:
                    r = _ssh(host, f"tail -n {int(a.tail)} {rp['log']} 2>/dev/null", timeout=30)
                    print(f"--- log tail ({host}:{rp['log']}):\n{r.stdout.rstrip() or '(no log)'}")
                except (OSError, subprocess.TimeoutExpired):
                    print("--- log tail: (unreachable)")
                end = float(st["rc_mtime"]) if (st.get("rc_mtime") or "").isdigit() else None
                _placed_verdict(a, unit, meta, rc, st.get("granted", ""), end)
                _emit(a.sid, a.slug or "?", "job-verdict", verdict[len("JOB-VERDICT "):][:160])
                return 0 if rc == 0 and not guard else 1
        if deadline and time.time() > deadline:
            print(f"JOB-VERDICT {unit} TIMEOUT after {a.timeout_min:g} min (job still running; re-arm to keep following)")
            return 5
        if yield_for_rescan(a, unit):
            return 75
        time.sleep(a.poll)


def _read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read().strip()
    except (OSError, TypeError):
        return ""


def _wait_local(a, unit: str, p: dict, meta: dict) -> int:
    deadline = time.time() + a.timeout_min * 60 if a.timeout_min else None
    seen = late = False
    watch = ThrottleWatch(a, unit)
    print(f"{now_iso()} waiting on {unit} (pid {os.getpid()})")
    base = p
    while True:
        st = unit_state(unit)
        p = host_paths(unit, base)  # read after the unit's state, so an rc written as it ended is seen
        active = st.get("ActiveState") in ("active", "activating", "deactivating", "reloading")
        seen = seen or active
        if active:
            watch.see(pressure_of(st.get("ControlGroup", "")))
        if active and _placed_poll(a, unit, meta, _read(p.get("granted"))):
            return MOVED
        if active and _alerted(a, unit, meta, read_alerts(p.get("alert", ""))):
            return ALERT_RC
        if not active:
            rc = None
            try:
                with open(p["rc"]) as fh:
                    rc = int(fh.read().strip())
            except (OSError, ValueError):
                pass
            gone = _placed_gone(a, unit, meta) if rc is None else ""
            if gone == "moved":
                return MOVED
            if gone == "moving":
                time.sleep(a.poll)
                continue
            result = unit_result(_read(p.get("result"))) or st.get("Result") or ""
            guard = read_guard(p.get("guard", ""), meta)
            if killed_unexplained(rc, guard, result) and not late:
                late = True
                time.sleep(KILL_RECORD_S)
                continue
            if guard:
                verdict = (f"JOB-VERDICT {unit} result={guard_word(guard)} exit={rc if rc is not None else '-'} "
                           f"({guard_detail(guard)})")
            elif result == "oom-kill":
                verdict = (f"JOB-VERDICT {unit} result=oom-kill exit={rc if rc is not None else '-'} "
                           f"({oom_detail(meta)}; see `journalctl --user -u {unit}.service`)")
            elif rc is not None:
                verdict = f"JOB-VERDICT {unit} result={'success' if rc == 0 else 'failed'} exit={rc}"
            elif st.get("LoadState") == "not-found" and not seen and not os.path.exists(p["meta"]):
                verdict = f"JOB-VERDICT {unit} NOT-FOUND (never started here)"
            else:
                verdict = (f"JOB-VERDICT {unit} UNIT-GONE-NO-STATUS result={st.get('Result', '?')} "
                           f"(killed outside its command: see `journalctl --user -u {unit}.service`)")
            print(verdict)
            if watch.verdict_note():
                print(watch.verdict_note())
            _alert_note(a, unit, meta, read_alerts(p.get("alert", "")))
            print(f"--- log tail ({p['log']}):\n{tail(p['log'], a.tail)}")
            if meta.get("placement"):
                end = os.path.getmtime(p["rc"]) if rc is not None else None
                _placed_verdict(a, unit, meta, rc, _read(p.get("granted")), end)
            _emit(a.sid, a.slug or "?", "job-verdict", verdict[len("JOB-VERDICT "):][:160])
            return 0 if rc == 0 and not guard else 1
        if deadline and time.time() > deadline:
            print(f"JOB-VERDICT {unit} TIMEOUT after {a.timeout_min:g} min (job still running; re-arm to keep following)")
            return 5
        if yield_for_rescan(a, unit):
            return 75
        time.sleep(a.poll)


def cmd_wait(a) -> int:
    unit, p = resolve(a)
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    while True:
        meta = _meta_for(a, unit)
        rc = _wait_remote(a, unit, meta) if meta.get("host") else _wait_local(a, unit, p, meta)
        if rc != MOVED:
            return rc
        print(f"{now_iso()} {unit} moved; following it to its new host")


def throttled_jobs(sid: str) -> list[tuple[dict, dict]]:
    """(meta, pressure) for each of a shoal's jobs running on this host whose cgroup is throttled (health)."""
    sdir = paths(sid, "x")["sdir"]
    try:
        names = sorted(f for f in os.listdir(sdir) if f.endswith(".json"))
    except OSError:
        return []
    out = []
    for f in names:
        try:
            with open(os.path.join(sdir, f)) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict) or m.get("host") or not m.get("unit"):
            continue  # a job on another host is judged there
        st = unit_state(m["unit"])
        if st.get("ActiveState") != "active":
            continue
        pr = pressure_of(st.get("ControlGroup", ""))
        if pr.get("throttled"):
            out.append((m, pr))
    return out


def _critical_text(meta: dict) -> str:
    return f" CRITICAL ({meta['critical']})" if meta.get("critical") else ""


def _accounts_meta(a) -> dict:
    got = accounts.unit_accounts(a.env or [])
    return {"accounts": got} if got else {}


def _accounts_text(meta: dict) -> str:
    """` accounts=claude:<name>`: what a provider CLI called in this job spends ("" where no provider has two)."""
    got = meta.get("accounts") or {}
    return " accounts=" + ",".join(f"{p}:{n}" for p, n in sorted(got.items())) if got else ""


def _swap_text(meta: dict) -> str:
    """` swap=off (<why>)` for a job recorded with MemorySwapMax=0, else ""."""
    if not meta.get("no_swap"):
        return ""
    return f" swap=off ({meta.get('swap_reason') or '--no-swap'})"


STATUS_RECENT_H = 6.0  # `status` lists the live jobs and those started this recently; --hours and --all show more


def live_units(host: str = "") -> set[str] | None:
    """Every shoal unit running now on `host` (this one when empty), in one call; None when it does not answer. Not one
    shoal's only: a job that came with a moved role keeps the unit name of the shoal it was started in."""
    args = ["list-units", "shoal-*.service", "--state=active,activating,deactivating,reloading", "--plain",
            "--no-legend", "--full"]
    try:
        r = _ssh(host, "systemctl --user " + shlex.join(args), timeout=30) if host else _systemctl(*args)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    # a description with a newline in it (a job's command) splits its row: only a unit name counts
    first = (ln.split()[0] for ln in r.stdout.splitlines() if ln.strip())
    return {u.removesuffix(".service") for u in first if u.startswith("shoal-") and u.endswith(".service")}


def status_records(metas: list[dict], hours: float) -> tuple[list[dict], list[str]]:
    """(the jobs of `metas` running now or started in the last `hours`, oldest start first; the hosts that did not answer,
    where an older job may still run)."""
    from concurrent.futures import ThreadPoolExecutor
    hosts = sorted({str(m.get("host") or "") for m in metas})
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(hosts)))) as ex:
        live = dict(zip(hosts, ex.map(live_units, hosts)))
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    keep = [m for m in metas if str(m.get("started_utc") or "") >= since
            or m["unit"] in (live[str(m.get("host") or "")] or ())]
    return sorted(keep, key=lambda m: str(m.get("started_utc") or "")), [h or "this host" for h in hosts if live[h] is None]


def cmd_status(a) -> int:
    from concurrent.futures import ThreadPoolExecutor
    metas = [m for m in records(a.sid) if m.get("unit") and (not a.slug or m.get("slug") == a.slug)]
    if getattr(a, "name", ""):
        metas = [m for m in metas if m.get("name") == a.name]
    if not metas:
        print("no jobs recorded")
        return 0
    total, hours = len(metas), getattr(a, "hours", STATUS_RECENT_H)
    if not (getattr(a, "all", False) or getattr(a, "name", "")):
        metas, silent = status_records(metas, hours)
        for h in silent:
            print(f"WARN {h} did not answer: a job there started over {hours:g} h ago may be running and is not listed")
        if len(metas) < total:
            print(f"{len(metas)} of {total} recorded jobs: running now, or started in the last {hours:g} h "
                  f"(--hours <n>, --name <job> or --all for others)")
    remote = [m for m in metas if m.get("host")]
    with ThreadPoolExecutor(max_workers=8) as ex:  # an ssh call each
        states = dict(zip([m["unit"] for m in remote], ex.map(lambda m: remote_state(m["host"], m["unit"]), remote)))
    for m in metas:
        if m.get("host"):
            st = states[m["unit"]]
            where = f" on {m['host']}"
            granted = (f" lease_granted={m.get('lease_granted') or st.get('granted') or '-'}"
                       if m.get("placement") else "")
            pr = st.get("pressure") or {}
            print(f"{m['unit']}{where}: {st.get('ActiveState', 'unreachable')}{' THROTTLED' if pr.get('throttled') else ''} "
                  f"rc={st.get('rc') or '-'} started={m['started_utc']}{granted}{_swap_text(m)}{_critical_text(m)}{_accounts_text(m)} :: {' '.join(m['cmd'])[:80]}"
                  + (f"\n    {pressure_text(pr)}" if pr and st.get("ActiveState") == "active" else "")
                  + _status_alerts(m, st.get("alerts") or []))
            continue
        st = unit_state(m["unit"])
        rc = "-"
        try:
            with open(m["rc_file"]) as fh:
                rc = fh.read().strip()
        except OSError:
            pass
        last = last_line(m.get("log", "")) if st.get("ActiveState") == "active" else ""
        granted = (f" lease_granted={m.get('lease_granted') or _read(paths(a.sid, m['unit'])['granted']) or '-'}"
                   if m.get("placement") else "")
        pr = pressure_of(st.get("ControlGroup", "")) if st.get("ActiveState") == "active" else {}
        print(f"{m['unit']}: {st.get('ActiveState', '?')}/{st.get('SubState', '?')}{' THROTTLED' if pr.get('throttled') else ''} "
              f"rc={rc} started={m['started_utc']}{granted}{_swap_text(m)}{_critical_text(m)}{_accounts_text(m)} :: {' '.join(m['cmd'])[:80]}"
              + (f"\n    last: {last}" if last else "") + (f"\n    {pressure_text(pr)}" if pr else "")
              + _status_guard(a.sid, m, st)
              + _status_alerts(m, job_alerts(a.sid, m["unit"], m)))
    return 0


def _status_guard(sid: str, m: dict, st: dict) -> str:
    """`status`'s line for an ended local job the jobs-slice memory guard stopped (slice_guard.py)."""
    if st.get("ActiveState") in ("active", "activating"):
        return ""
    rec = read_guard(host_paths(m["unit"], paths(sid, m["unit"])).get("guard", ""), m)
    return f"\n    {'HOST-OOM' if rec.get('killer') else 'GUARD-STOPPED'}: {guard_detail(rec)}" if rec else ""


def _status_alerts(m: dict, alerts: list[dict]) -> str:
    """`status`'s alert line for a job started with alert options: what it watches, and its newest alert."""
    spec = m.get("alert") or {}
    if not spec:
        return ""
    what = ", ".join(x for x in (f"re={spec['re']!r}" if spec.get("re") else "",
                                 f"stall={spec['stall_min']:g} min" if spec.get("stall_min") else "") if x)
    again = f"; writing again since {alerts[-1].get('ts', '')}" if alerts and alerts[-1].get("kind") == "resumed" else ""
    alerts = [x for x in alerts if x.get("kind") != "resumed"]
    if not alerts:
        return f"\n    alerts: none ({what})"
    return f"\n    alerts: {alerts[-1]['n']} ({what}); newest: {alert_text(alerts[-1])}{again}"


def _stop_note(meta: dict) -> str:
    """What a stop does to the reservation a research job ran in: one held `--until job:<name>` ends at the next
    reservation sweep on its host, read from the unit result the stop leaves (pool_reserve.job_ended)."""
    rid = (meta.get("placement") or {}).get("reservation")
    if not rid:
        return ""
    host = meta.get("host") or ""
    return (f"\nreservation {rid}: if held --until job:{meta.get('name')}, it is released at the next reservation sweep"
            f"{' on ' + host if host else ''} (one `resources watch` sample); `{config.cli()} pool release {rid}"
            f"{' --host ' + host if host else ''}` releases it now")


def cmd_stop(a) -> int:
    unit, _ = resolve(a)
    meta = _meta_for(a, unit)
    if meta.get("host"):
        if a.dry_run:
            print(f"[dry-run] ssh {meta['host']} systemctl --user stop {unit}.service")
            return 0
        try:
            r = _ssh(meta["host"], f"systemctl --user stop {shlex.quote(unit)}.service")
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"ERROR: ssh to {meta['host']} failed: {exc}")
            return 2
        print(f"stopped {unit} on {meta['host']}{_stop_note(meta)}" if r.returncode == 0
              else f"ERROR: {r.stderr.strip()[-200:]}")
        return r.returncode
    if a.dry_run:
        print(f"[dry-run] systemctl --user stop {unit}.service")
        return 0
    r = _systemctl("stop", f"{unit}.service")
    print(f"stopped {unit}{_stop_note(meta)}" if r.returncode == 0 else f"ERROR: {r.stderr.strip()[-200:]}")
    return r.returncode


def add_parsers(sub) -> None:
    p = sub.add_parser("job", help="job units: long local work outside the harness (run/wait/status/stop)")
    jsub = p.add_subparsers(dest="job_cmd", required=True)

    def common(q, need_name=True):
        config.add_id_arg(q, required=True)
        q.add_argument("--slug", default="" if not need_name else None, required=need_name)
        q.add_argument("--name", required=need_name, default="")

    q = jsub.add_parser("run", help="start CMD as a transient user unit")
    common(q)
    q.add_argument("--spec", default="", help="the group spec (for the freeze check; found from the id otherwise)")
    q.add_argument("--memory-high", default=None,
                   help="MemoryHigh cap (throttles, never kills); '' = none. Default: the --memory-gib demand when one "
                        "is declared, else 24G. Capped at the slice's MemoryHigh")
    q.add_argument("--memory-max", default=None,
                   help="MemoryMax (OOM-kills inside the unit only; the verdict then reads result=oom-kill). Default: "
                        "the --memory-gib demand plus a margin (25%%, at least 4G) when one is declared, else "
                        "[jobs] memory_max in the host config, else features.placement.job_memory_max, else 16G; "
                        "0 or '' = none. Every job also runs in shoal-jobs.slice, capped at 18G high / 20G max by "
                        "default ([jobs] slice_memory_high / slice_memory_max), and its MemoryMax is capped at the "
                        "slice's MemoryMax less [jobs] slice_reserve (4G)")
    sw = q.add_mutually_exclusive_group()
    sw.add_argument("--no-swap", dest="swap", action="store_const", const=False, default=None,
                    help="MemorySwapMax=0 on the unit: its memory is never swapped out (MemoryHigh then only reclaims "
                         "page cache and throttles). The default for a --class research job that asks for GPUs "
                         "(--needs gpu...) unless the host config sets [jobs] research_gpu_no_swap = false")
    sw.add_argument("--swap", dest="swap", action="store_const", const=True,
                    help="allow swap (the systemd default), also for a --class research GPU job")
    q.add_argument("--threads", type=int, default=None, metavar="N",
                   help="OMP_NUM_THREADS for the job. Default: the host's cores over the jobs at work in the slice, at "
                        "least 4, unless the command, --env or the host sets it (a --cpu-heavy or --ci-env job: not set); "
                        "0 = never set it")
    q.add_argument("--critical", default="", metavar="REASON",
                   help="the one job others must not slow or end: ten times the CPU weight, its --memory-gib (needed) "
                        "kept for it within the slice, and last in line for the host's OOM killer and the memory guard "
                        "among the jobs. The reason shows in `job status`")
    q.add_argument("--cwd", default="")
    q.add_argument("--on", default="", help="ssh target (user@host): run the unit there instead; "
                                            "--cwd must exist on that host, lease wrapping is the command's job")
    q.add_argument("--env", action="append", help="K=V passed into the unit (repeatable)")
    q.add_argument("--dry-run", action="store_true")
    q.add_argument("--class", dest="job_class", choices=("ci", "research"), default="ci",
                   help="ci (default): a runtime budget (features.placement.ci_budget_min, 90 min) past which "
                        "`job wait` pages once, never kills; research: no budget, and with --place it runs "
                        "only inside a reservation its role owns (`shoal pool reserve`)")
    g = q.add_argument_group("pool placement (architecture doc §6; omit --place for a plain job)")
    g.add_argument("--place", default="", metavar="auto|HOST",
                   help="auto: the pool host with the earliest predicted finish; HOST: pin that pool host")
    g.add_argument("--needs", default="cpu", metavar="cpu|gpu[:N][:vendor][:vramGiB]",
                   help="cpu (default) or gpu: count, vendor any|nvidia|amd (default: the home host's), min VRAM. "
                        "Without --place it only marks a --class research job as a GPU job (the --no-swap default)")
    g.add_argument("--cpu-heavy", action="store_true",
                   help="also take the cpu-heavy lease, exclusive and ahead of CI (CPU work that must hold the host, a "
                        "benchmark; CPU-only work takes only `--lease cpu-heavy`)")
    g.add_argument("--cpu-light", action="store_true",
                   help="CPU-only local suite: take `--lease cpu-light`, one per host, which yields to every cpu-heavy "
                        "holder and waiter so CI never waits behind it (the default choice for a local test suite)")
    g.add_argument("--memory-gib", type=float, default=0,
                   help="memory the job needs: placement wants that much host memory available and that much "
                        "headroom in the host's shoal-jobs.slice; without --place the job is refused (exit 5) when "
                        "the slice's current use plus this would pass its MemoryHigh")
    g.add_argument("--admit-over-slice", default="", metavar="REASON",
                   help="admit a GPU job (--needs gpu...) whose --memory-gib, or last guard-stopped peak, is over [jobs] "
                        "gpu_job_slice_frac (0.6) of the target slice's MemoryHigh, which is refused otherwise (it "
                        "would offload to CPU RAM and stall at its cap). The reason goes into the job record and a "
                        "ledger msg to the operator; use it for a job that must run on that host")
    g.add_argument("--ci-env", default="", metavar="NAME", help="a named CI environment ([ci_envs.NAME] on the host)")
    g.add_argument("--repo", default="", metavar="PATH", help="the local checkout whose pushed SHA is staged elsewhere")
    g.add_argument("--ref", default="", metavar="SHA", help="the commit to run (default: the checkout's HEAD)")
    g.add_argument("--est", type=float, default=0, metavar="MIN", help="duration prior in minutes")
    g.add_argument("--priority", type=int, default=0, help="planning order: lower places first (default 0)")
    g.add_argument("--reservation", default=None, metavar="ID",
                   help="--class research: the reservation to run in (needed when the role owns several). With or without "
                        "--place the job is refused unless its role holds it, granted and live, on the job's host")
    al = q.add_argument_group("alerts (the job keeps running; `job wait` returns JOB-ALERT and the watcher wakes the "
                              "role waiting on job:<name>)")
    al.add_argument("--alert-re", default="", metavar="REGEX",
                    help="a new log line matching this Python regex raises an alert (e.g. 'Traceback|Error|OOM|NaN')")
    al.add_argument("--stall-min", type=float, default=None, metavar="N",
                    help="nothing written to the log (or under --stall-paths) for N minutes raises a stall alert")
    al.add_argument("--stall-paths", action="append", default=None, metavar="DIR[:DIR...]",
                    help="paths whose writes also count as progress for --stall-min (repeatable, ':'-separated)")
    q.add_argument("cmd", nargs="...")
    q.set_defaults(func=cmd_run)

    q = jsub.add_parser("wait", help="follow a job to its verdict, or to a JOB-ALERT (exit 7) for a job run with "
                                     "--alert-re/--stall-min (safe to re-arm: it continues after reported alerts)")
    config.add_id_arg(q, required=True)
    q.add_argument("--slug", default="")
    q.add_argument("--name", default="")
    q.add_argument("--unit", default="")
    q.add_argument("--poll", type=float, default=15)
    q.add_argument("--timeout-min", type=float, default=0)
    q.add_argument("--tail", type=int, default=15)
    q.set_defaults(func=cmd_wait)

    q = jsub.add_parser("status", help="list the running jobs and the recent ones (--all: every recorded job)")
    config.add_id_arg(q, required=True)
    q.add_argument("--slug", default="")
    q.add_argument("--name", default="", help="this job only, whenever it ran")
    q.add_argument("--hours", type=float, default=STATUS_RECENT_H,
                   help="list ended jobs started in the last N hours (default %(default)g); a running job is always listed")
    q.add_argument("--all", action="store_true", help="every recorded job, however old")
    q.set_defaults(func=cmd_status)

    q = jsub.add_parser("state", help="one unit's state on this host as JSON (for a `job:` wait on another host)")
    config.add_id_arg(q, required=True)
    q.add_argument("--unit", required=True)
    q.set_defaults(func=cmd_state)

    q = jsub.add_parser("ended", help="the shoal's jobs of this host that left an exit code lately, as JSON (read by the "
                                      "watchers of another host's roles)")
    config.add_id_arg(q, required=True)
    q.add_argument("--hours", type=float, default=6.0)
    q.set_defaults(func=cmd_ended)

    q = jsub.add_parser("stop", help="stop a job unit")
    config.add_id_arg(q, required=True)
    q.add_argument("--slug", default="")
    q.add_argument("--name", default="")
    q.add_argument("--unit", default="")
    q.add_argument("--dry-run", action="store_true")
    q.set_defaults(func=cmd_stop)
