#!/usr/bin/env python3
"""Research reservations: leases held for one role's research, taken out of the CI pool
(architecture doc §6, "Pool placement").

    shoal pool reserve [--host H] --resources gpu@<uuid>,...|gpus:N|cpu-heavy --for <shoal>/<role> \
        --until <ISO|job:NAME> [--note TEXT] [--timeout-min M]
    shoal pool release <id> [--host H]
    shoal pool move <id> (--after <id2> | --before <id2> | --first | --last) [--note TEXT] [--by BY]
    shoal pool extend <id> --until <ISO|job:NAME> [--host H] [--note TEXT] [--by BY] [--force]

A reservation is one or more held leases, taken with the host's lease helper in background-holder mode
(`--hold --pidfile`): one device per hold (`gpu@<uuid>` names it, `gpus:N` takes N best-fit devices),
and `cpu-heavy` as its own hold, so one GPU can be kept for research while the rest of the host stays in
the CI pool. Reservations are recorded in a host-local file (`<data_root>/_pool/reservations.json`),
reported by `pool probe`, and released by `pool release`, at `--until` (a time, or the end of the
owner's job of that name: its exit code, or its unit result alone after a `job stop` or a kill; job_ended), or when
their holder dies. The planner treats reserved resources as
unavailable to CI work; a `research` job placed with `--place` runs only inside a reservation its role owns.
While any reservation stands (or is still taking its holds), this host's Azure agent is out of rotation and a
build already waiting here on a reserved resource is re-queued (agent_rotation.py).

All or nothing (measured 2026-11-25: two queued `gpus:2` requests each took one device as devices freed one at a
time, then each waited for the other forever). A request is recorded at once as `waiting` and holds NOTHING while
it waits: it watches the helper's status until every resource it wants is free, then takes each with a zero-wait
hold (the pick, the takes and the commit under an flock on `_pool/acquire.lock`, so two requests never interleave
their takes); if any one is not granted, the ones taken are released at once and it goes back to watching. So no
request ever holds a device while it waits for another. Requests keep a fair order, as the helper's own queue does:
one does not try while an earlier request still waiting here wants any of the same (`gpus:N` overlaps every GPU
request), so later small requests cannot keep taking devices from under an earlier larger one. A device is never handed to two reservations: the pick skips every device another live
reservation lists (even when the helper reports it free), and the grant is committed under the reservations lock
only when no other live record names one of its devices. `pool release <id>` on a waiting request cancels it (its
`pool reserve` exits RESERVE-CANCELLED, so a launcher chained on it stops) and leaves nothing behind.

The order is each waiting record's `queued_ts` (its filing time, ties by id): `pool move` changes only that key, under
acquire.lock and the reservations lock, so an operator puts one waiting request behind or ahead of another without
cancelling it (measured 2026-12-06: reordering a host's queue by `pool release` and a re-file killed the role's
launcher each time). A waiting `pool reserve` reads its own key from the file at every poll and again under
acquire.lock before it picks, so the new order holds from its next look, without a restart.

A held reservation gets a later end in place with `pool extend`: same id, same holds, so scripts that name the id keep
working. It is refused while another owner's request waits here for any of what it holds, unless the operator forces it.

A hold outlives its caller: it runs in its own `systemd-run --user --scope` where one is available (measured
2026-11-25: a hold taken from inside a launcher job unit died with that unit seconds later, the reservation was
dropped as "holder gone", and the next reservation was granted the same device while the first job still ran on
it). A reservation whose holder is gone, or whose `--until` time passed, is kept while a job placed in it (its
`job:<name>`, or one recorded by `pool attach`) still runs on this host: the hold is taken again where it can be,
and the device stays out of every other reservation until that job ends.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import glob
import json
import math
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config  # noqa: E402
import pool  # noqa: E402

DEFAULT_TIMEOUT_MIN = 30
POLL_S = 5.0          # a waiting request re-reads the helper's status this often (SHOAL_POOL_POLL_S)
CANCEL_WAIT_S = 30.0  # `pool release` of a waiting request waits this long for its `pool reserve` to exit
BLOCKER_SWEEP_S = 30.0  # a waiting request sweeps the reservations that block it at most this often (_sweep_blockers)
LOST_KEEP_MIN = 30  # a request whose process ended keeps its place in line this long for the same request filed again
GPU_PROC_MIN_MIB = 1024.0  # compute processes using strictly more than 1 GiB hold a waiting grant
GPU_PROC_HOLD_S = 600.0    # hold a waiting grant for at most 10 minutes per lingering process


class Cancelled(ValueError):
    """A waiting request was cancelled (`pool release`, or a signal to its `pool reserve`)."""


def _dir() -> str:
    return os.path.join(config.data_root(), "_pool")


def path() -> str:
    return os.path.join(_dir(), "reservations.json")


def _hdir() -> str:
    return os.path.join(_dir(), "holds")


def _poll_s() -> float:
    try:
        return max(0.05, float(config.env("POOL_POLL_S", str(POLL_S))))
    except ValueError:
        return POLL_S


@contextlib.contextmanager
def _acquire_locked():
    """acquire.lock: one request's pick, takes and commit at a time, and a `pool move`. Taken before the reservations
    lock (`_locked`) wherever both are held."""
    os.makedirs(_dir(), exist_ok=True)
    with open(os.path.join(_dir(), "acquire.lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def _locked():
    os.makedirs(_dir(), exist_ok=True)
    with open(os.path.join(_dir(), "reservations.lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _text(p: str) -> str:
    with open(p) as fh:
        return fh.read()


def load() -> dict:
    try:
        d = json.loads(_text(path()))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> None:
    with open(path() + ".tmp", "w") as fh:
        json.dump(d, fh, indent=1)
    os.replace(path() + ".tmp", path())


def state_of(rec: dict) -> str:
    """`waiting` (taking nothing yet), `cancelling`, or `held`. A record written before states existed is held."""
    return str(rec.get("state") or "held")


def parse_resources(text: str) -> list[dict]:
    """`gpu@<uuid>`, `gpus:N` and `cpu-heavy`, comma separated, as one item per hold."""
    out = []
    for tok in [t.strip() for t in str(text or "").split(",") if t.strip()]:
        if tok.startswith("gpu@") and len(tok) > 4:
            out.append({"kind": "device", "uuid": tok[4:]})
        elif re.fullmatch(r"gpus:\d+", tok) and int(tok[5:]) >= 1:
            out += [{"kind": "gpu"} for _ in range(int(tok[5:]))]
        elif tok == "cpu-heavy":
            out.append({"kind": "cpu"})
        else:
            raise ValueError(f"--resources: {tok!r} is not gpu@<uuid>, gpus:N or cpu-heavy")
    if not out:
        raise ValueError("--resources names nothing")
    if sum(i["kind"] == "cpu" for i in out) > 1:
        raise ValueError("--resources: cpu-heavy once")
    named = [i["uuid"] for i in out if i["kind"] == "device"]
    if len(set(named)) != len(named):
        raise ValueError("--resources: a device is named twice")
    return out


def parse_until(text: str, now: float) -> str:
    t = str(text or "").strip()
    if t.startswith("job:") and len(t) > 4:
        return t
    at = pool._epoch(t)
    if at is None:
        raise ValueError(f"--until {t!r}: an ISO time with a zone (2026-11-02T08:00:00Z) or job:<name>")
    if at <= now:
        raise ValueError(f"--until {t} is already past")
    return t


# ---- holds --------------------------------------------------------------------------------------------

_SCOPE: dict[str, bool] = {}


def scope_available() -> bool:
    """Can a hold run in its own `systemd-run --user --scope` here? SHOAL_HOLD_SCOPE=0 turns it off; otherwise
    one probe per process decides (no user manager, no scope: the hold then lives in its caller's cgroup)."""
    if config.env("HOLD_SCOPE", "auto").lower() in ("0", "off", "no", "false"):
        return False
    if "ok" not in _SCOPE:
        try:
            r = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "true"],
                               capture_output=True, text=True, timeout=20, env=config.tool_env(),
                               stdin=subprocess.DEVNULL)
            _SCOPE["ok"] = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _SCOPE["ok"] = False
    return _SCOPE["ok"]


def scope_argv(rid: str, n: int) -> list[str]:
    """The prefix that runs one hold's helper call (and so its background holder) in a scope of its own, outside
    the caller's cgroup: a launcher job unit that ends, or a harness that reaps its tool's processes, then cannot
    take the hold with it."""
    if not scope_available():
        return []
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect",
            f"--unit=shoal-hold-{rid}-{n}-{secrets.token_hex(2)}", f"--description=shoal research hold {rid}"]


def hold_argv(lease_cmd: str, item: dict, pidfile: str, owner: str, gpus: dict, timeout_s: int,
              prefix: list[str] | None = None) -> tuple[list[str], dict]:
    """The helper call that takes one hold, and its environment. A named device is the only candidate
    the helper sees (GPU_LEASE_DEVICES), so its best fit can only pick that one."""
    env = dict(config.tool_env(), GPU_LEASE_PROJECT=f"research:{owner}")
    if item["kind"] == "cpu":
        args = ["--lease", "cpu-heavy"]
    else:
        args = ["--gpus", "1"]
        if item["kind"] == "device":
            g = gpus.get(item["uuid"]) or {}
            env["GPU_LEASE_DEVICES"] = f"{item['uuid']}:{int(g.get('vram_total_mib') or 0)}"
    return (list(prefix or []) + shlex.split(lease_cmd) + args
            + ["--timeout", str(int(timeout_s)), "--hold", "--pidfile", pidfile]), env


def _release_hold(lease_cmd: str, h: dict) -> None:
    if not lease_cmd:
        with contextlib.suppress(OSError, ValueError):
            os.killpg(int(_text(h["pidfile"]).strip()), signal.SIGTERM)
        return
    try:
        subprocess.run(shlex.split(lease_cmd) + ["--release", "--pidfile", h["pidfile"]], capture_output=True,
                       text=True, timeout=60, env=config.tool_env())
    except (OSError, subprocess.SubprocessError):
        pass


def _release_rid_files(rid: str, lease_cmd: str) -> None:
    """Release every hold pidfile a request left under its id (a cancelled or abandoned request, or one of an older
    copy of this code, which took its holds one at a time)."""
    for pf in glob.glob(os.path.join(_hdir(), f"{glob.escape(rid)}-*.pid")):
        _release_hold(lease_cmd, {"pidfile": pf})
        for x in (pf, pf + ".device", pf + ".err", pf + ".ready"):
            with contextlib.suppress(OSError):
                os.remove(x)


def _pid_alive(pidfile: str) -> bool:
    try:
        pid = int(_text(pidfile).strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _proc_start(pid: int) -> str:
    """A process's start time (clock ticks since boot), so a reused pid is not taken for the request's process."""
    try:
        return _text(f"/proc/{int(pid)}/stat").rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return ""


def _proc_alive(pid, start: str = "") -> bool:
    """Is that process running (not exited and unreaped), and the same one (`start`) when given?"""
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (OSError, ValueError, TypeError):
        return False
    with contextlib.suppress(OSError, IndexError):
        if _text(f"/proc/{pid}/stat").rsplit(")", 1)[1].split()[0] == "Z":
            return False
    return not start or not _proc_start(pid) or _proc_start(pid) == start


def holders_alive(rec: dict) -> bool:
    return bool(rec.get("holds")) and all(_pid_alive(h["pidfile"]) for h in rec["holds"])


def alive(rec: dict) -> bool:
    """A held reservation is alive while its holders are, or while it is kept for a job that still runs on its
    devices (`holder_lost`); a waiting one while its `pool reserve` process is."""
    if state_of(rec) != "held":
        return _proc_alive(rec.get("pid"), str(rec.get("pid_start") or ""))
    return holders_alive(rec) or bool(rec.get("holder_lost"))


def past_until(rec: dict, now: float) -> bool:
    """Has a held reservation's `--until` TIME passed (a `job:` end needs the sweep's reading of the job)? A pure read:
    a caller that reads reservations without sweeping them uses it not to put new work in one about to end."""
    until = str(rec.get("until") or "")
    return state_of(rec) == "held" and not until.startswith("job:") and (pool._epoch(until) or float("inf")) <= now


def blocking(items: list[dict], records: dict, rid: str = "") -> list[str]:
    """The ids of the live held reservations here that stand between a request and what it wants: one listing a device
    it names, any GPU for `gpus:N`, cpu-heavy for cpu-heavy. Only these does a waiting request sweep (expire `only`)."""
    named = {i["uuid"] for i in items if i["kind"] == "device"}
    any_gpu = any(i["kind"] == "gpu" for i in items)
    cpu = any(i["kind"] == "cpu" for i in items)
    out = []
    for r in records.values():
        if not isinstance(r, dict) or r.get("id") == rid or state_of(r) != "held" or not alive(r):
            continue
        devs = {str(d.get("uuid")) for d in r.get("devices") or []}
        if (devs & named) or (any_gpu and devs) or (cpu and r.get("cpu")):
            out.append(str(r.get("id")))
    return out


BUSY_RC = 75  # the lease helper's "not acquired" (EX_TEMPFAIL): wait and try again; any other failure is final


class HoldRefused(ValueError):
    """The helper refused a hold outright (a bad request, an unusable lease directory): waiting would not help."""


def _take(rid: str, picks: list[dict], lease_cmd: str, owner: str, gpus: dict) -> tuple[list[dict] | None, str]:
    """Each pick with a zero-wait hold, or none: on the first one not granted, the ones taken are released.
    Returns (holds, "") or (None, why); raises HoldRefused when the helper refused rather than found it busy."""
    os.makedirs(_hdir(), exist_ok=True)
    holds = []
    for n, item in enumerate(picks):
        pidfile = os.path.join(_hdir(), f"{rid}-{n}.pid")
        argv, env = hold_argv(lease_cmd, item, pidfile, owner, gpus, 0, scope_argv(rid, n))
        fatal = False
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL)
            ok = r.returncode == 0 and _pid_alive(pidfile)
            fatal = r.returncode not in (0, BUSY_RC)
            why = (r.stderr or r.stdout).strip()[-300:] if not ok else ""
        except (OSError, subprocess.SubprocessError) as exc:
            ok, why, fatal = False, str(exc), True
        dev = ""
        if ok and item["kind"] != "cpu":
            with contextlib.suppress(OSError):
                dev = _text(pidfile + ".device").strip()
            if dev and dev != item["uuid"]:  # the helper granted another device than the one named: not ours to keep
                _release_hold(lease_cmd, {"pidfile": pidfile})
                ok, why = False, f"the helper granted {dev}, not gpu@{item['uuid']}"
        if not ok:
            for h in holds:
                _release_hold(lease_cmd, h)
            what = "cpu-heavy" if item["kind"] == "cpu" else f"gpu@{item['uuid']}"
            last = (why.splitlines() or ["no holder"])[-1][:160]
            if fatal:
                raise HoldRefused(f"the lease helper refused the hold on {what}: {last}")
            return None, f"{what} was not granted at once ({last}); released what was taken"
        hold = {"pidfile": pidfile, "kind": "cpu" if item["kind"] == "cpu" else "device"}
        if item["kind"] != "cpu":
            hold["device"] = dev or item["uuid"]
        holds.append(hold)
    return holds, ""


def busy_devices(lease: dict, held) -> tuple[dict[str, dict], str, str]:
    """({device uuid: {"who": text, and for a reservation "resv": its id, "for": its owner}}, the whole-server gpu
    lease's holder, cpu-heavy's holder): what no request may take now. A device or cpu-heavy the helper reports held,
    or wanted by a ticket already queued there (the helper would put that ticket first), or listed by one of `held`
    (the live held reservations here, even one the helper reports free: a hold lost while its job still runs)."""
    busy: dict[str, dict] = {}
    whole = cpu_busy = ""
    if lease.get("ok"):
        for row in lease.get("leases") or []:
            if not isinstance(row, dict) or not row.get("held"):
                continue
            key, who = str(row.get("key") or ""), str(row.get("holder") or "an unattributed holder")
            if key == "gpu" and row.get("mode", "exclusive") != "shared":
                whole = who
            elif key.startswith("gpu@"):
                busy[key[4:]] = {"who": who}
            elif key == "cpu-heavy":
                cpu_busy = who
        for q in lease.get("queue") or []:
            if not isinstance(q, dict):
                continue
            who = f"queued {q.get('waiter') or 'waiter'} (ticket {q.get('ticket') or '?'})"
            if q.get("key") == "gpu":
                for w in q.get("want") or []:
                    if w == "all":
                        whole = whole or who
                    else:
                        busy.setdefault(str(w), {"who": who})
            elif q.get("key") == "cpu-heavy":
                cpu_busy = cpu_busy or who
    for r in held:
        who = f"reservation {r.get('id')} ({r.get('for')})"
        for d in r.get("devices") or []:
            busy[str(d.get("uuid"))] = {"who": who, "resv": str(r.get("id") or ""), "for": str(r.get("for") or "")}
        if r.get("cpu"):
            cpu_busy = who
    return busy, whole, cpu_busy


def pick(items: list[dict], gpus: dict, lease: dict, records: dict, rid: str = "") -> tuple[list[dict] | None, str]:
    """The concrete holds for a request, all of them free now, or (None, why not). Busy is what `busy_devices` says,
    against every other live held reservation here. `gpus:N` takes the N smallest free devices (the helper's best
    fit)."""
    held = [r for r in records.values()
            if isinstance(r, dict) and r.get("id") != rid and state_of(r) == "held" and alive(r)]
    busy_, whole, cpu_busy = busy_devices(lease, held)
    busy = {u: v["who"] for u, v in busy_.items()}
    gpu_items = [i for i in items if i["kind"] != "cpu"]
    if gpu_items and whole:
        return None, f"the whole-server gpu lease is held by {whole}"
    picks, taken = [], set()
    for i in items:
        if i["kind"] == "device":
            if i["uuid"] in busy:
                return None, f"gpu@{i['uuid']} is held by {busy[i['uuid']]}"
            picks.append({"kind": "device", "uuid": i["uuid"]})
            taken.add(i["uuid"])
    n = sum(1 for i in items if i["kind"] == "gpu")
    if n:
        free = sorted((u for u in gpus if u not in busy and u not in taken),
                      key=lambda u: (int((gpus[u] or {}).get("vram_total_mib") or 0), u))
        if len(free) < n:
            held = "; ".join(f"{u} by {w}" for u, w in sorted(busy.items()) if u in gpus)
            return None, f"gpus:{n}: {len(free)} free now" + (f" (held: {held})" if held else "")
        picks += [{"kind": "device", "uuid": u} for u in free[:n]]
    if any(i["kind"] == "cpu" for i in items):
        if cpu_busy:
            return None, f"cpu-heavy is held by {cpu_busy}"
        picks.append({"kind": "cpu"})
    return picks, ""


def free_view(probe: dict) -> dict | None:
    """A host's GPUs as a pool probe shows them: {"gpus": [uuid], "busy": {uuid: what holds it (busy_devices)}}, every
    device busy while the whole-server lease is held. None when the probe cannot say (an error, no GPUs, its lease
    helper or reservations unread): an unknown host frees nothing."""
    if not isinstance(probe, dict) or probe.get("error") or probe.get("pool") is False:
        return None
    gpus = [str(g["uuid"]) for g in probe.get("gpus") or [] if isinstance(g, dict) and g.get("uuid")]
    res, lease = probe.get("reservations"), probe.get("lease") or {}
    if not gpus or not lease.get("ok") or not isinstance(res, list) \
            or any(isinstance(r, dict) and r.get("error") for r in res):
        return None
    held = [r for r in res if isinstance(r, dict) and r.get("alive", True) and state_of(r) == "held"]
    busy, whole, _ = busy_devices(lease, held)
    if whole:
        for u in gpus:
            busy.setdefault(u, {"who": whole})
    return {"gpus": gpus, "busy": {u: v for u, v in busy.items() if u in gpus}}


def freed(prev: dict, now: dict) -> dict[str, dict]:
    """{uuid: what held it} for the devices busy in `prev` and free in `now`, two free_view readings of one host."""
    return {u: w for u, w in (prev.get("busy") or {}).items() if u in now["gpus"] and u not in now["busy"]}


def _job_status_paths(sid: str, role: str, name: str, key: str = "rc") -> list[str]:
    """Where the owner's job of that name writes its `key` status file on this host (`rc`, or `result`: the unit's
    `$SERVICE_RESULT` line): this shoal's state dir, and `~/shoal-jobs` for a job started here over ssh."""
    import jobs
    unit = jobs.unit_name(sid, role, name)
    return [jobs.paths(sid, unit)[key], jobs.remote_paths(unit, os.path.expanduser("~"))[key]]


def _job_rc_paths(rec: dict) -> list[str]:
    """The exit (rc) and unit-result files of a reservation's `--until job:` job, wherever it writes them here."""
    until = str(rec.get("until") or "")
    if not until.startswith("job:"):
        return []
    sid, _, role = str(rec.get("for") or "/").partition("/")
    return [p for k in ("rc", "result") for p in _job_status_paths(sid, role, until[4:], k)]


def _rc_marks(rec: dict) -> dict:
    """{status file: mtime} of the `--until job:` exit and unit-result files present when the reservation was
    granted: a file left by an earlier run of the same job name is not that job finishing."""
    out = {}
    for p in _job_rc_paths(rec):
        with contextlib.suppress(OSError):
            out[p] = os.path.getmtime(p)
    return out


def _commit(rec: dict, holds: list[dict], gpus: dict) -> tuple[bool, str]:
    """Record the grant, under the reservations lock, only if the request still stands and no other live
    reservation names one of its devices (or cpu-heavy). (False, why) leaves the holds to the caller to release."""
    import pool_cli
    rid = rec["id"]
    devices = [{"uuid": h["device"], "vendor": (gpus.get(h["device"]) or {}).get("vendor") or ""}
               for h in holds if h.get("device")]
    mine = {d["uuid"] for d in devices}
    cpu = any(h["kind"] == "cpu" for h in holds)
    with _locked():
        d = load()
        cur = d.get(rid)
        if cur is not None and state_of(cur) != "waiting":
            return False, "cancelled"
        for r in d.values():
            if r.get("id") == rid or state_of(r) != "held" or not alive(r):
                continue
            clash = mine & {str(x.get("uuid")) for x in r.get("devices") or []}
            if clash or (cpu and r.get("cpu")):
                what = f"gpu@{sorted(clash)[0]}" if clash else "cpu-heavy"
                return False, f"{what} is held by reservation {r.get('id')} ({r.get('for')})"
        for k in ("pid", "pid_start", "waiting", "waiting_since", "queued_ts", "gpu_proc_waits"):
            rec.pop(k, None)
        rec.update(state="held", holds=holds, devices=devices, cpu=cpu, granted_utc=pool_cli.utc(),
                   rc_marks=_rc_marks(rec))
        d[rid] = rec
        _save(d)
    return True, ""


def _wants(rec: dict) -> set[str]:
    """What a request competes for: `cpu`, `gpu@<uuid>` for a named device, `gpu` for any (gpus:N)."""
    out = set()
    for tok in [t.strip() for t in str(rec.get("want") or "").split(",") if t.strip()]:
        out.add("cpu" if tok == "cpu-heavy" else tok if tok.startswith("gpu@") else "gpu")
    return out


def _overlap(a: set[str], b: set[str]) -> bool:
    if "cpu" in a and "cpu" in b:
        return True
    ga, gb = {x for x in a if x != "cpu"}, {x for x in b if x != "cpu"}
    return bool(ga and gb) and ("gpu" in ga or "gpu" in gb or bool(ga & gb))


def ahead_of(rec: dict, records: dict) -> str:
    """Fair order, as the helper keeps its own queue: a request does not try while a request ahead of it in line
    (`_order_key`: filed earlier, or put there by `pool move`) still waiting here wants any of the same (a gpus:N
    request overlaps every GPU request), so a later small request cannot keep taking devices from under an earlier
    larger one. Returns why it waits, or ""."""
    me = _order_key(rec)
    mine = _wants(rec)
    for r in records.values():
        if not isinstance(r, dict) or r.get("id") == rec.get("id") or state_of(r) != "waiting" or not alive(r):
            continue
        if _order_key(r) < me and _overlap(mine, _wants(r)):
            return f"behind the request {r.get('id')} ahead of it in line ({r.get('for')}: {r.get('want')})"
    return ""


def _order_key(rec: dict) -> tuple[float, str]:
    """A waiting request's place in line: its `queued_ts` (the time it was filed, or where `pool move` put it), then
    its id."""
    return float(rec.get("queued_ts") or 0), str(rec.get("id"))


def queue(records: dict | None = None) -> list[dict]:
    """The live waiting requests here, in the order they are granted (first in line first)."""
    d = load() if records is None else records
    return sorted((r for r in d.values() if isinstance(r, dict) and state_of(r) == "waiting" and alive(r)),
                  key=_order_key)


def _refresh(rec: dict, records: dict) -> dict:
    """Take a waiting request's place in line from the file into its process's own copy: a `pool move` changes it
    there, and the copy is what `ahead_of` compares (and what `_commit` and a write-back store)."""
    cur = records.get(rec.get("id"))
    if isinstance(cur, dict) and state_of(cur) == "waiting":
        for k in ("queued_ts", "moved"):
            if k in cur:
                rec[k] = cur[k]
    return rec


def _drop(rid: str) -> dict | None:
    with _locked():
        d = load()
        rec = d.pop(rid, None)
        if rec is not None:
            _save(d)
    return rec


def _lost_path() -> str:
    return os.path.join(_dir(), "lost-requests.json")


def _lost(now: float) -> list[dict]:
    """The requests that ended without being granted, cancelled or timed out in the last LOST_KEEP_MIN."""
    try:
        with open(_lost_path()) as fh:
            rows = json.load(fh)
        return [r for r in rows if now - float(r["lost"]) < LOST_KEEP_MIN * 60]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def _keep_place(rec: dict, now: float | None = None) -> None:
    """Remember the place in line of a request whose process ended, for its owner's next one. Under `_locked`."""
    now = time.time() if now is None else now
    rows = [*_lost(now), {"id": rec.get("id"), "for": rec.get("for"), "want": rec.get("want"),
                          "queued_ts": rec.get("queued_ts"), "lost": now}]
    _write_lost(rows)


def _write_lost(rows: list[dict]) -> None:
    with contextlib.suppress(OSError):  # a place not kept is the old behaviour, never a failed sweep
        tmp = f"{_lost_path()}.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(rows, fh)
        os.replace(tmp, _lost_path())


def _take_place(rec: dict, now: float) -> str:
    """Give a new request the place its owner's lost one had (same owner, same resources), once; its id, or ""."""
    rows = _lost(now)
    for r in rows:
        if r.get("for") == rec["for"] and r.get("want") == rec["want"] and r.get("queued_ts"):
            rec["queued_ts"] = min(float(r["queued_ts"]), rec["queued_ts"])
            _write_lost([x for x in rows if x is not r])
            return str(r.get("id"))
    return ""


def _tell_lost(rec: dict) -> None:
    """The owner of a request whose process ended hears it: an event and a line in its mail, no wake (a role that waits
    on the request is woken by its own wait)."""
    import pool_cli
    text = (f"your waiting request {rec.get('id')} on {rec.get('host')} ({rec.get('want')}) is gone: its `pool reserve` "
            f"process ended before the grant, and it held nothing. File it again within {LOST_KEEP_MIN} min and it "
            f"keeps its place in line.")
    _emit(rec, "reservation-lost", f"{rec.get('id')} lost its pool reserve process before the grant")
    sid, _, role = str(rec.get("for") or "/").partition("/")
    pool_cli._tell_role(sid, role, text)


def _set_waiting(rid: str, why: str) -> None:
    with _locked():
        d = load()
        if rid in d and state_of(d[rid]) == "waiting":
            d[rid]["waiting"] = why
            _save(d)


def _cancel_requested(rec: dict) -> bool:
    """Has `pool release` asked this waiting request to stop (state `cancelling`)? A record that vanished is written
    back instead: an older copy of `expire` (a `resources watch` started before an upgrade) drops a record with no
    holds as "holder gone", and that is no cancel."""
    with _locked():
        d = load()
        cur = d.get(rec["id"])
        if cur is None:
            d[rec["id"]] = rec
            _save(d)
            return False
    return state_of(cur) == "cancelling"


def _note(progress, text: str) -> None:
    if progress is not None:
        progress(text)


def reserve(resources: str, owner: str, until: str, note: str = "", timeout_min: float = DEFAULT_TIMEOUT_MIN,
            now: float | None = None, progress=None) -> dict:
    """Take the holds, all together, and record the reservation; a request is recorded as `waiting` from the start
    and holds nothing until every resource it wants is granted. Raises ValueError with the reason (Cancelled when a
    `pool release` or a signal ended the wait). `progress(text)` is told when the request has to wait and why."""
    now = time.time() if now is None else now
    if not config.pool_member():
        raise ValueError("this host is not in the pool (pool = false): it takes no reservations")
    import maintenance
    m = maintenance.read_local(now)
    if m is not None:
        raise ValueError(f"{maintenance.describe(m)}: it takes no reservations until the window ends")
    if not re.fullmatch(r"[^/\s]+/[^/\s]+", owner or ""):
        raise ValueError("--for must be <shoal>/<role>")
    items = parse_resources(resources)
    until = parse_until(until, now)
    lease_cmd = config.lease_cmd()
    if not lease_cmd:
        raise ValueError("no lease provider configured on this host (lease_cmd)")
    import pool_cli
    # the devices only: the probe reads the reservations and sweeps none (a waiting request sweeps only the
    # reservations that block it, _acquire)
    gpus = {g["uuid"]: g for g in pool_cli.probe(now).get("gpus") or [] if g.get("uuid")}
    for i in items:
        if i["kind"] == "device" and i["uuid"] not in gpus:
            raise ValueError(f"gpu@{i['uuid']} is not a device on this host ({', '.join(sorted(gpus)) or 'none'})")
    n_gpu = sum(1 for i in items if i["kind"] != "cpu")
    if n_gpu > len(gpus):
        raise ValueError(f"--resources asks for {n_gpu} GPU(s); this host has {len(gpus)}")
    rid = f"r{time.strftime('%m%d%H%M', time.gmtime(now))}-{secrets.token_hex(2)}"
    rec = {"id": rid, "for": owner, "until": until, "note": note, "host": config.server(),
           "created_utc": pool_cli.utc(now), "state": "waiting", "want": resources, "pid": os.getpid(),
           "pid_start": _proc_start(os.getpid()), "waiting": "starting", "waiting_since": pool_cli.utc(now),
           "queued_ts": time.time(),
           "holds": [], "devices": [], "cpu": False}
    with _locked():
        was = _take_place(rec, now)
        d = load()
        d[rid] = rec
        _save(d)
    if was:
        _note(progress, f"{rid} takes the place in line of {was}, whose process ended before its grant")
    import agent_rotation
    agent_rotation.mark_pending(rid)  # out of rotation before the wait: a job assigned meanwhile queues behind it
    out = None
    try:
        agent_rotation.tick(now, force=True)
        out = _acquire(rec, items, lease_cmd, gpus, timeout_min, progress)
    finally:
        agent_rotation.clear_pending(rid)
        if out is None or out.get("error"):  # failed, cancelled or interrupted: nothing of it is left
            gone = _drop(rid)
            _release_rid_files(rid, lease_cmd)
            if out is None and gone is not None:  # it fell over (its reader went away: a lost ssh client), no answer
                with _locked():
                    _keep_place(gone)
                _tell_lost(gone)
    agent_rotation.tick(force=True)  # a failed reservation puts the agent back here; a held one sweeps waiting builds
    if out.get("error"):
        raise (Cancelled if out.get("cancelled") else ValueError)(out["error"])
    out["rotation"] = agent_rotation.describe(agent_rotation.summary())
    return out


def _last_ended_path() -> str:
    return os.path.join(_dir(), "last-ended.json")


def _load_last_ended() -> dict:
    try:
        with open(_last_ended_path()) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_ended(rec: dict, now: float | None = None) -> None:
    """Remember the reservation that just ended on each GPU uuid (caller holds `_locked` or is isolated)."""
    import jobs
    import pool_cli
    now = time.time() if now is None else now
    devices = [str(d.get("uuid")) for d in rec.get("devices") or [] if isinstance(d, dict) and d.get("uuid")]
    if not devices:
        return
    sid, _, role = str(rec.get("for") or "/").partition("/")
    units = list(rec.get("jobs") or [])
    until = str(rec.get("until") or "")
    if until.startswith("job:") and sid and role:
        u = jobs.unit_name(sid, role, until[4:])
        if u not in units:
            units.append(u)
    ended = _load_last_ended()
    entry = {"id": rec.get("id"), "for": rec.get("for"), "ended_utc": pool_cli.utc(now),
             "ended_ts": now, "units": list(dict.fromkeys(units)), "until": until}
    for uid in devices:
        ended[uid] = entry
    os.makedirs(_dir(), exist_ok=True)
    with contextlib.suppress(OSError):
        tmp = f"{_last_ended_path()}.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(ended, fh, indent=1, sort_keys=True)
        os.replace(tmp, _last_ended_path())


def _notified_path() -> str:
    return os.path.join(_dir(), "gpu-proc-notified.json")


def _load_notified(now: float) -> dict[str, float]:
    try:
        with open(_notified_path()) as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            return {}
        return {str(k): float(v) for k, v in d.items() if now - float(v) < 86400}
    except (OSError, ValueError, TypeError):
        return {}


def _save_notified(d: dict[str, float]) -> None:
    os.makedirs(_dir(), exist_ok=True)
    with contextlib.suppress(OSError):
        tmp = f"{_notified_path()}.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(d, fh, sort_keys=True)
        os.replace(tmp, _notified_path())


def _proc_start_at(pid: int, proc: str = "/proc") -> str:
    try:
        return _text(os.path.join(proc, str(int(pid)), "stat")).rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return ""


def _proc_units(pid: int, proc: str = "/proc") -> list[str]:
    txt = _text(os.path.join(proc, str(pid), "cgroup"))
    found = re.findall(r"/([^/\s]+)\.(?:service|scope)\b", txt)
    return list(dict.fromkeys(found))


def _proc_env(pid: int, proc: str = "/proc") -> dict[str, str]:
    try:
        with open(os.path.join(proc, str(pid), "environ"), "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for item in raw.split(b"\0"):
        k, sep, v = item.decode("utf-8", "replace").partition("=")
        if sep and k in ("SHOAL_SLUG", "SHOAL_ID", "SHOAL_SPEC", "SHOAL_UNIT"):
            out[k] = v
    return out


def _shoal_id_from_spec(spec_path: str) -> str:
    if not spec_path:
        return ""
    try:
        with open(spec_path) as fh:
            d = json.load(fh)
        if isinstance(d, dict) and d.get("shoal"):
            return str(d["shoal"])
    except (OSError, ValueError):
        pass
    return os.path.basename(os.path.dirname(spec_path.rstrip("/")))


def _owner_from_unit(unit: str) -> str:
    """Resolve `<shoal>/<role>` from a `shoal-...` job unit via recorded job metadata, else ''."""
    import jobs
    if not unit.startswith(jobs.UNIT_PREFIX + "-"):
        return ""
    root = config.data_root()
    if not os.path.isdir(root):
        return ""
    for entry in sorted(os.listdir(root)):
        if entry.startswith("_") or not unit.startswith(f"{jobs.UNIT_PREFIX}-{entry}-"):
            continue
        meta_path = os.path.join(root, entry, "jobs", f"{unit}.meta.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path) as fh:
                    m = json.load(fh)
                slug = str(m.get("slug") or "")
                if slug:
                    return f"{entry}/{slug}"
            except (OSError, ValueError):
                continue
    return ""


def _proc_owner(pid: int, uuid: str, last_ended: dict, proc: str = "/proc") -> dict | None:
    """Attribute `pid` on `uuid` to a `<shoal>/<role>` unit/session (or the reservation that just ended there).
    Returns None when the process cannot be attributed (unattributed processes never hold a grant)."""
    import jobs
    comm = _text(os.path.join(proc, str(pid), "comm")).strip()
    units = _proc_units(pid, proc)
    ended = last_ended.get(uuid) or {}
    if not ended:
        for k, v in last_ended.items():
            if k.lower() == uuid.lower():
                ended = v or {}
                break
    ended_units = set(ended.get("units") or [])
    for u in units:
        if u in ended_units:
            return {"owner": str(ended.get("for") or ""), "unit": u, "from_ended": True,
                    "ended_id": str(ended.get("id") or ""), "comm": comm}
    for u in units:
        owner = _owner_from_unit(u)
        if owner:
            from_ended = bool(ended and owner == ended.get("for"))
            return {"owner": owner, "unit": u, "from_ended": from_ended,
                    "ended_id": str(ended.get("id") or "") if from_ended else "", "comm": comm}
    if ended and ended.get("for"):
        esid, _, erole = str(ended["for"]).partition("/")
        if esid and erole:
            prefix = f"{jobs.UNIT_PREFIX}-{esid}-{erole}-"
            for u in units:
                if u.startswith(prefix):
                    return {"owner": str(ended["for"]), "unit": u, "from_ended": True,
                            "ended_id": str(ended.get("id") or ""), "comm": comm}
    env = _proc_env(pid, proc)
    slug = env.get("SHOAL_SLUG", "").strip()
    if slug:
        sid = env.get("SHOAL_ID", "").strip() or _shoal_id_from_spec(env.get("SHOAL_SPEC", ""))
        if sid:
            owner = f"{sid}/{slug}"
            from_ended = bool(ended and owner == ended.get("for"))
            return {"owner": owner, "unit": env.get("SHOAL_UNIT") or (units[0] if units else "session"),
                    "from_ended": from_ended, "ended_id": str(ended.get("id") or "") if from_ended else "",
                    "comm": comm}
    return None


def _tell_proc_owner(rec: dict, uuid: str, attr: dict, pid: int, mib: float) -> None:
    """Tell the owner of a lingering GPU process once (existing reservation ledger + telemetry path)."""
    import pool_cli
    owner = attr["owner"]
    comm = attr.get("comm") or "process"
    unit = attr.get("unit") or "?"
    msg = (f"waiting request {rec.get('id')} for {rec.get('for')} on {rec.get('host')} is held for GPU {uuid}: "
           f"your {comm} (pid {pid}, {unit}) still holds {mib / 1024:.1f} GiB VRAM"
           + (f" after reservation {attr['ended_id']} ended" if attr.get("ended_id") else "")
           + f". Stop it to free the card (grant proceeds after {int(GPU_PROC_HOLD_S // 60)} min).")
    _emit({"id": rec.get("id"), "for": owner, "host": rec.get("host"), "devices": [{"uuid": uuid}]},
          "gpu-process-holding-grant", msg)
    sid, _, role = str(owner).partition("/")
    if sid and role:
        pool_cli._tell_role(sid, role, msg)


def _gpu_proc_guard(rec: dict, picks: list[dict], gpu_procs: dict[str, list[dict]],
                    now: float | None = None, proc: str = "/proc") -> tuple[str, list[str]]:
    """Before granting `picks` to waiting `rec`, hold if any readable compute process using > 1 GiB belongs to
    a role other than `rec['for']`, the one whose reservation just ended on that card included.
    Returns `(hold_reason, expired_proc_notes)`. Never kills any process."""
    now = time.time() if now is None else now
    uuids = [str(p["uuid"]) for p in picks if p.get("kind") == "device" and p.get("uuid")]
    if not uuids or not isinstance(gpu_procs, dict):
        return "", []
    last_ended = _load_last_ended()
    notified = _load_notified(now)
    notified_changed = False
    prev_waits = dict(rec.get("gpu_proc_waits") or {})
    new_waits: dict[str, dict] = {}
    blocking: list[dict] = []
    expired_notes: list[str] = []
    for uid in uuids:
        rows = gpu_procs.get(uid)
        if rows is None:
            for k, v in gpu_procs.items():
                if k.lower() == uid.lower():
                    rows = v
                    break
        if not rows:
            continue
        for p in rows:
            try:
                pid = int(p["pid"])
                mib = float(p.get("vram_mib") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if mib <= GPU_PROC_MIN_MIB:
                continue
            try:
                attr = _proc_owner(pid, uid, last_ended, proc=proc)
            except Exception:  # noqa: BLE001 - the process ended while it was read, or cannot be read
                continue
            if attr is None or attr["owner"] == rec.get("for"):
                continue  # its own process: a role may carry work from one reservation into its next
            pkey = f"{pid}:{_proc_start_at(pid, proc)}"
            entry = dict(prev_waits.get(pkey) or {
                "first_ts": now, "pid": pid, "uuid": uid, "owner": attr["owner"],
                "unit": attr["unit"], "comm": attr.get("comm", ""),
                "from_ended": attr["from_ended"], "ended_id": attr.get("ended_id", ""),
            })
            entry["vram_mib"] = round(mib, 1)
            new_waits[pkey] = entry
            age = now - float(entry["first_ts"])
            if age >= GPU_PROC_HOLD_S:
                expired_notes.append(
                    f"pid {pid} ({entry.get('comm') or 'proc'}, {mib / 1024:.1f} GiB) of {entry['owner']} "
                    f"({entry['unit']}) still on {uid} after {int(age // 60)}m"
                )
                continue
            blocking.append(entry)
            nkey = f"{uid}:{pkey}"
            if nkey not in notified:
                notified[nkey] = now
                notified_changed = True
                _tell_proc_owner(rec, uid, attr, pid, mib)
    if notified_changed:
        _save_notified(notified)
    rec["gpu_proc_waits"] = new_waits
    if rec.get("id"):
        _update(rec["id"], gpu_proc_waits=new_waits or None)
    if blocking:
        parts = [
            f"pid {b['pid']} ({b.get('comm') or 'proc'}, {b['vram_mib'] / 1024:.1f} GiB) of {b['owner']} "
            f"({b['unit']}) on {b['uuid']}"
            for b in blocking
        ]
        return f"waiting for lingering GPU process(es): {'; '.join(parts)}", expired_notes
    return "", expired_notes


def _sweep_blockers(items: list[dict], rid: str) -> list[dict]:
    """The narrow sweep a waiting request runs: expire only the held reservations that block it (`blocking`), so a
    reservation past its `--until` frees its device for this request even on a host whose `resources watch` is not
    running, while every other record (a waiting request above all: the 2026-12-04 double grant came from a sweep
    dropping one) is left to the sampler's own sweep. Never fatal: the request keeps waiting."""
    try:
        ids = blocking(items, load(), rid)
        return expire(only=set(ids)) if ids else []
    except Exception:  # noqa: BLE001 - the sampler's sweep ends it later
        return []


def _acquire(rec: dict, items: list[dict], lease_cmd: str, gpus: dict, timeout_min: float, progress) -> dict:
    """Wait, holding nothing, until no overlapping request ahead of it in line waits here (its place read from the file
    at each look, so a `pool move` holds without a restart) and every resource is free; then take
    them all at once, under acquire.lock (held only for the pick, the takes and the commit). While a reservation
    blocks it, it sweeps just that reservation (`_sweep_blockers`) at once and then every BLOCKER_SWEEP_S."""
    import resource_usage
    rid = rec["id"]
    deadline = time.time() + float(timeout_min) * 60
    swept = None
    flag = {"why": ""}
    restore = {}
    if threading.current_thread() is threading.main_thread():
        def on_signal(signum, _frame):
            flag["why"] = f"cancelled by signal {signal.Signals(signum).name}"
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if s == signal.SIGHUP and signal.getsignal(s) == signal.SIG_IGN:
                continue  # `nohup`: the caller asked that a hangup does not end it
            with contextlib.suppress(ValueError, OSError):
                restore[s] = signal.signal(s, on_signal)
    os.makedirs(_dir(), exist_ok=True)
    said, told = "", False
    try:
        while True:
            if flag["why"] or _cancel_requested(rec):
                return {"error": f"{rid} cancelled before it was granted ({flag['why'] or 'pool release'}); "
                                 "it held nothing", "cancelled": True}
            d = load()
            why = ahead_of(_refresh(rec, d), d)
            picks = None
            if not why:
                # the pick, the takes and the commit, one request at a time (a few seconds at most: nothing waits here)
                with _acquire_locked():
                    # the order again, under the lock a `pool move` takes: the line as it stands at the grant counts
                    d = load()
                    why = ahead_of(_refresh(rec, d), d)
                    if not why:
                        picks, why = pick(items, gpus, resource_usage.lease_observation(lease_cmd), d, rid)
                    expired_notes: list[str] = []
                    if picks is not None:
                        try:
                            hold_why, expired_notes = _gpu_proc_guard(rec, picks, resource_usage.gpu_processes())
                        except Exception:  # noqa: BLE001 - a card that cannot be read never holds a grant
                            hold_why = ""
                        if hold_why:
                            picks = None
                            why = hold_why
                    if picks is not None:
                        try:
                            holds, why = _take(rid, picks, lease_cmd, rec["for"], gpus)
                        except HoldRefused as exc:
                            return {"error": f"{exc}; nothing is held"}
                        if holds is not None:
                            if expired_notes:
                                rec["granted_with_procs"] = expired_notes
                            ok, why = _commit(rec, holds, gpus)
                            if ok:
                                return rec
                            rec.pop("granted_with_procs", None)
                            for h in holds:
                                _release_hold(lease_cmd, h)
                            if why == "cancelled":
                                continue
                if picks is None and " by reservation " in why and \
                        (swept is None or time.monotonic() - swept >= BLOCKER_SWEEP_S):
                    swept = time.monotonic()
                    if _sweep_blockers(items, rid):
                        continue  # one ended: pick again now
            if why != said:
                said = why
                _set_waiting(rid, why)
                if not told:
                    told = True
                    _note(progress, f"RESERVE-WAITING {rid} on {rec['host']} for {rec['for']} ({rec['want']}): {why}; "
                                    f"it holds nothing while it waits. Cancel with: {config.cli()} pool release {rid} "
                                    f"--host {rec['host']}")
                else:
                    _note(progress, f"{rid} still waiting: {why}")
            if time.time() >= deadline:
                return {"error": f"not granted within {float(timeout_min):g} min ({why}); it held nothing"}
            end = min(deadline, time.time() + _poll_s())
            while time.time() < end and not flag["why"]:
                time.sleep(min(0.2, max(0.0, end - time.time())))
    finally:
        for s, h in restore.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(s, h)


def release(rid: str, reason: str = "released", seen: dict | None = None) -> dict | None:
    """Release a reservation's holds and drop its record; cancel a request still waiting for its grant (its
    `pool reserve` exits RESERVE-CANCELLED). None when there is no such reservation or request here. `seen`: the
    record a sweep decided on; when the one read under the lock has another grant or another end (a `pool extend`
    since), nothing is released and the next sweep decides again."""
    lease_cmd = config.lease_cmd()
    with _locked():
        d = load()
        rec = d.get(rid)
        if seen is not None and (rec is None or state_of(rec) != "held" or any(
                rec.get(k) != seen.get(k) for k in ("granted_utc", "until"))):
            return None
        if rec is not None and state_of(rec) == "held":
            d.pop(rid)
            with contextlib.suppress(Exception):  # only names the last holder; a release goes on without it
                _record_ended(rec)
            for h in rec.get("holds") or []:
                _release_hold(lease_cmd, h)
            _save(d)
        elif rec is not None:
            rec["state"] = "cancelling"  # the waiting process sees this at its next look and gives up
            _save(d)
    if rec is None:
        rec = _cancel_unrecorded(rid, lease_cmd)
        if rec is None:
            return None
        reason = rec["released"]
    elif state_of(rec) != "held":
        _cancel_waiting(rec, lease_cmd)
        reason = "cancelled (never granted; it held nothing)"
    rec["released"] = reason
    import agent_rotation
    agent_rotation.tick(force=True)  # the last reservation here ending puts the agent back in rotation
    rec["rotation"] = agent_rotation.describe(agent_rotation.summary())
    return rec


def _cancel_waiting(rec: dict, lease_cmd: str) -> None:
    """Let the waiting `pool reserve` see its cancel and exit (it looks at least every poll), signal it if it has not
    by then, and clear anything left under its id."""
    rid, pid, start = rec["id"], rec.get("pid"), str(rec.get("pid_start") or "")
    t0 = time.time()
    grace = min(CANCEL_WAIT_S / 3, 2 * _poll_s() + 5)
    signalled = False
    while _proc_alive(pid, start) and time.time() - t0 < CANCEL_WAIT_S:
        if not signalled and time.time() - t0 >= grace:
            with contextlib.suppress(OSError, ValueError, TypeError):
                os.kill(int(pid), signal.SIGTERM)
            signalled = True
        time.sleep(0.2)
    _drop(rid)
    _release_rid_files(rid, lease_cmd)


def _cancel_unrecorded(rid: str, lease_cmd: str) -> dict | None:
    """A request with no record: one an older copy of this code is still taking (its `.pending` marker names its
    process, its holds are pidfiles under its id). Stop that process and release what it took."""
    marker = os.path.join(_hdir(), f"{rid}.pending")
    pidfiles = glob.glob(os.path.join(_hdir(), f"{glob.escape(rid)}-*.pid"))
    if not os.path.exists(marker) and not pidfiles:
        return None
    with contextlib.suppress(OSError, ValueError):
        pid = int(_text(marker).strip())
        if _proc_alive(pid):
            os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not _proc_alive(pid):
                break
            time.sleep(0.1)
    _release_rid_files(rid, lease_cmd)
    with contextlib.suppress(OSError):
        os.remove(marker)
    return {"id": rid, "host": config.server(), "for": "?", "state": "waiting", "devices": [], "cpu": False,
            "released": "cancelled (never granted)"}


def attach(rid: str, unit: str) -> dict | None:
    """Record a job unit placed in a reservation, so its end (not only `--until`) decides when the devices go."""
    with _locked():
        d = load()
        rec = d.get(rid)
        if rec is None:
            return None
        if unit not in (rec.get("jobs") or []):
            rec["jobs"] = list(rec.get("jobs") or []) + [unit]
            _save(d)
    return rec


class MoveRefused(ValueError):
    """`pool move` will not reorder that request (the reason says why)."""


def _waiting_or_why(rid: str, d: dict, what: str) -> dict:
    """The live waiting request `rid` here, or MoveRefused naming why it cannot be placed in the line."""
    here = config.server()
    rec = d.get(rid)
    if not isinstance(rec, dict):
        raise MoveRefused(f"{what} {rid}: no request or reservation by that id on {here}. Requests are kept per host: "
                          f"run `pool move` on the host it waits on (`{config.cli()} pool status` lists each host's)")
    if rec.get("host") and rec["host"] != here:
        raise MoveRefused(f"{what} {rid} waits on {rec['host']}, not {here}: run `pool move` there")
    st = state_of(rec)
    if st == "held":
        raise MoveRefused(f"{what} {rid} is a held reservation ({rec.get('for')}, granted "
                          f"{rec.get('granted_utc') or '?'}): only a waiting request has a place in line (end it with `pool release {rid}`)")
    if st != "waiting":
        raise MoveRefused(f"{what} {rid} is being cancelled ({st}): it has no place in line")
    if not alive(rec):
        raise MoveRefused(f"{what} {rid}: its `pool reserve` process is gone, so it waits for nothing (the sweep drops "
                          "it)")
    return rec


def _rekey(order: list[dict], i: int, now: float) -> dict[str, float]:
    """{id: new queued_ts} that puts `order` in line as listed, `order[i]` being the request moved: its key goes
    between its new neighbours' (behind the last, between that one's and now, so a request filed later still comes
    after it), and any later key that is not above the one before it (a tie, or no float in between) is nudged up."""
    keys = [_order_key(r)[0] for r in order]
    lo = keys[i - 1] if i > 0 else None
    hi = keys[i + 1] if i + 1 < len(order) else None
    if lo is not None and hi is not None:
        keys[i] = (lo + hi) / 2
    elif hi is not None:
        keys[i] = hi - 1.0
    elif lo is not None:
        keys[i] = (lo + now) / 2 if now > lo else lo
    out = {order[i]["id"]: keys[i]}
    for j in range(1, len(keys)):
        if keys[j] <= keys[j - 1]:
            keys[j] = math.nextafter(keys[j - 1], math.inf)
            out[order[j]["id"]] = keys[j]
    return out


def move(rid: str, after: str = "", before: str = "", first: bool = False, last: bool = False, note: str = "",
         by: str = "", now: float | None = None, emit: bool = True) -> dict:
    """Put waiting request `rid` behind `after`, ahead of `before`, first or last in this host's line, by changing its
    `queued_ts` (the key `ahead_of` compares) under acquire.lock and the reservations lock: no grant is mid-way while
    it moves, and each waiting `pool reserve` reads the new order at its next look. Only a live waiting request moves,
    and only relative to one it competes with (`_overlap`): between two that want nothing in common the order decides
    nothing. Returns {"id", "host", "how", "by", "note", "position", "queue": [rows in order], "passed": [requests
    whose order with it changed], "unchanged"}; raises MoveRefused. Each affected owner gets a `reservation-moved`
    event (the moved request's, and those of the requests it passed)."""
    if sum(bool(x) for x in (after, before, first, last)) != 1:
        raise MoveRefused("say where: exactly one of --after <id>, --before <id>, --first, --last")
    now = time.time() if now is None else now
    by = by or config.env("SLUG", "") or "user"
    target = after or before
    how = f"after {after}" if after else f"before {before}" if before else "first" if first else "last"
    with _acquire_locked(), _locked():
        d = load()
        rec = _waiting_or_why(rid, d, "request")
        mine = _wants(rec)
        old = queue(d)
        others = [r for r in old if r["id"] != rid]
        if target:
            if target == rid:
                raise MoveRefused(f"{rid} cannot move relative to itself")
            t = _waiting_or_why(target, d, "--after" if after else "--before")
            if not _overlap(mine, _wants(t)):
                raise MoveRefused(f"{rid} ({rec.get('want')}) and {target} ({t.get('want')}) want nothing in common: "
                                  "neither waits for the other, so their order decides nothing")
            k = [r["id"] for r in others].index(target)
            at = k + 1 if after else k
        else:
            if not any(_overlap(mine, _wants(r)) for r in others):
                raise MoveRefused(f"no other request waiting on {config.server()} wants any of what {rid} wants "
                                  f"({rec.get('want')}): nothing waits for it, nor it for anything, so its place "
                                  "decides nothing")
            at = 0 if first else len(others)
        new = others[:at] + [rec] + others[at:]
        was = {r["id"]: n for n, r in enumerate(old)}
        passed = [r for r in others if _overlap(mine, _wants(r))
                  and (was[r["id"]] < was[rid]) != (new.index(r) < at)]
        mark = None
        if passed:
            keys = _rekey(new, at, now)
            import pool_cli
            mark = {"utc": pool_cli.utc(now), "by": by, "how": how, "note": note}
            for r in new:
                if r["id"] in keys:
                    d[r["id"]]["queued_ts"] = keys[r["id"]]
            d[rid]["moved"] = mark
            _save(d)
            new = queue(d)
    ids = [r["id"] for r in new]
    out = {"id": rid, "host": config.server(), "how": how, "by": by, "note": note, "unchanged": not passed,
           "position": ids.index(rid) + 1,
           "queue": [{"position": n + 1, "id": r["id"], "for": r.get("for"), "want": r.get("want"),
                      "waiting": r.get("waiting"), "waiting_since": r.get("waiting_since")} for n, r in enumerate(new)],
           "passed": [{"id": r["id"], "for": r.get("for"), "want": r.get("want"),
                       "now": "behind" if ids.index(r["id"]) > ids.index(rid) else "ahead"} for r in passed]}
    if passed and emit:
        _emit_move(dict(rec, moved=mark), out)
    return out


def _emit_move(rec: dict, out: dict) -> None:
    """A `reservation-moved` event in the telemetry of each owner the move touched: the moved request's, and each owner
    of a request it passed (once per owner)."""
    rid, host, pos, n = out["id"], out["host"], out["position"], len(out["queue"])
    tail = f" by {out['by']}" + (f": {out['note']}" if out["note"] else "")
    extra = {"move": {k: out[k] for k in ("how", "by", "note", "position", "passed")}}
    _emit(rec, "reservation-moved", f"{rid} moved {out['how']} on {host}: now {pos} of {n} in line{tail}", extra)
    per: dict[str, list[dict]] = {}
    for r in out["passed"]:
        if r.get("for") != rec.get("for"):
            per.setdefault(str(r.get("for")), []).append(r)
    for owner, rows in per.items():
        ids = ", ".join(r["id"] for r in rows)
        side = rows[0]["now"]
        _emit({"id": rows[0]["id"], "for": owner, "host": host}, "reservation-moved",
              f"{rid} ({rec.get('for')}) moved {'ahead of' if side == 'behind' else 'behind'} your {ids} on {host}: "
              f"now {pos} of {n} in line{tail}", extra)


class ExtendRefused(ValueError):
    """`pool extend` will not change that reservation's end (the reason says why)."""


def _held(rec: dict) -> set[str]:
    """What a held reservation holds, in the terms of `_wants`."""
    return {f"gpu@{d.get('uuid')}" for d in rec.get("devices") or []} | ({"cpu"} if rec.get("cpu") else set())


def extend(rid: str, until: str, note: str = "", by: str = "", force: bool = False, now: float | None = None,
           emit: bool = True) -> dict:
    """Give held reservation `rid` a later end, in place: its id, holds and placed jobs stay (measured 2026-12-24: a
    holder whose scripts name the id could not take a new reservation instead). Decided under acquire.lock and the
    reservations lock, so no grant and no release is mid-way; a sweep that had already decided to end it finds
    another `until` under the lock and leaves it (`release(seen=)`).

    Refused: a request not granted yet, one whose holder is gone with no job on it, an earlier end, a role that does
    not own it, and, unless the operator forces it, one that holds something another owner's request waits for here.
    Returns {"id", "host", "for", "until", "was", "by", "note", "forced_past": [the requests that wait on],
    "unchanged"}; raises ExtendRefused, or ValueError for an `until` that is none. The owner, and with `force` each
    owner in `forced_past`, gets a `reservation-extended` event."""
    now = time.time() if now is None else now
    until = parse_until(until, now)
    by = by or config.env("SLUG", "") or "user"
    here = config.server()
    operator = by == "user" or by.startswith("ext:")
    with _acquire_locked(), _locked():
        d = load()
        rec = d.get(rid)
        if not isinstance(rec, dict):
            raise ExtendRefused(f"no reservation {rid} on {here} (`{config.cli()} pool status` lists each host's; name "
                                "its host with --host)")
        owner = str(rec.get("for") or "")
        if state_of(rec) != "held":
            raise ExtendRefused(f"{rid} is not granted yet ({state_of(rec)}): only a held reservation has an end to "
                                "move")
        if not alive(rec):
            raise ExtendRefused(f"{rid}: its holder is gone, so it holds nothing (the sweep drops it): reserve again")
        if not operator and by != owner.partition("/")[2]:
            raise ExtendRefused(f"{rid} belongs to {owner}, not {by}: only its owner or the operator extends it")
        if force and not operator:
            raise ExtendRefused("--force is the operator's: ask the operator to put it ahead of the waiting request")
        was = str(rec.get("until") or "")
        old_t, new_t = (None if u.startswith("job:") else pool._epoch(u) for u in (was, until))
        if old_t is not None and new_t is not None and new_t < old_t:
            raise ExtendRefused(f"{until} is before its present end, {was} (to end it now: `{config.cli()} pool release "
                                f"{rid}`)")
        same = until == was or (old_t is not None and old_t == new_t)
        rows = [] if same else [r for r in queue(d) if r.get("for") != owner and _overlap(_held(rec), _wants(r))]
        if rows and not force:
            raise ExtendRefused(f"{rid} holds what " + ", ".join(f"{r['id']} ({r.get('for')}: {r.get('want')})"
                                                                 for r in rows)
                                + f" waits for on {here}: it ends as agreed ({was}), unless the operator extends it "
                                  "with --force")
        if not same:
            import pool_cli
            rec["until"] = until
            rec["rc_marks"] = _rc_marks(rec)  # an exit file that stands now is not the new end's job ending
            for k in ("kept", "job_seen", "job_gone_since"):
                rec.pop(k, None)
            rec["extended"] = {"utc": pool_cli.utc(now), "by": by, "was": was, "note": note}
            _save(d)
    out = {"id": rid, "host": here, "for": owner, "until": until, "was": was, "by": by, "note": note,
           "forced_past": [{k: r.get(k) for k in ("id", "for", "want")} for r in rows], "unchanged": same}
    if emit and not same:
        tail = f" by {by}" + (f": {note}" if note else "")
        extra = {"extend": {k: out[k] for k in ("was", "by", "note", "forced_past")}}
        _emit(rec, "reservation-extended", f"{rid} on {here} extended to {until} (was {was}){tail}", extra)
        for o in dict.fromkeys(str(r.get("for")) for r in rows):
            ids = ", ".join(r["id"] for r in rows if str(r.get("for")) == o)
            _emit({"id": rid, "for": o, "host": here}, "reservation-extended",
                  f"{rid} ({owner}), which your {ids} waits for on {here}, extended to {until} (was {was}){tail}", extra)
    return out


RUNNING = ("active", "activating", "deactivating", "reloading")
GONE_GRACE_S = 120.0  # a job-bound reservation's job seen running, then gone with no status file, ends this long after


def _new_since_grant(p: str, marks: dict, granted: float | None) -> bool:
    """Has status file `p` been written since the grant? One present at the grant (`marks`) counts once its mtime
    changes; one absent then counts, unless it predates the grant (a record granted before unit-result files were
    marked does not list an earlier run's result file, so its age decides)."""
    try:
        m = os.path.getmtime(p)
    except OSError:
        return False
    if p in marks:
        return m != marks[p]
    return granted is None or m >= granted


def job_ended(sid: str, role: str, name: str, marks: dict | None = None, granted: float | None = None) -> str:
    """How the owner's job of that name ended on this host (as a local or a placed remote unit), or "" while it
    runs or has not ended since the grant (`granted`, epoch). An exit code ends it; so does the unit's result line
    alone, which the unit's `ExecStopPost` writes at every end, including those that kill the wrapper before it
    writes an exit code: a `job stop`, an OOM kill (measured 2026-12-02: research jobs stopped with `job stop` left
    their `--until job:` reservations held for up to an hour, each with a `success killed TERM` result and no exit
    file, so the owner's next request queued behind its own hold). A status file an earlier run of the same name
    left (`marks`: those present at the grant, with their mtimes) is not this one ending."""
    import jobs
    unit = jobs.unit_name(sid, role, name)
    if jobs.unit_state(unit).get("ActiveState") in RUNNING:
        return ""
    marks = marks or {}
    for p in _job_status_paths(sid, role, name, "rc"):
        if _new_since_grant(p, marks, granted):
            return "finished"
    for p in _job_status_paths(sid, role, name, "result"):
        if _new_since_grant(p, marks, granted):
            line = ""
            with contextlib.suppress(OSError, UnicodeDecodeError):
                line = " ".join(_text(p).split())[:60]
            if not jobs.unit_result(line):  # empty, or an older hook's `<pid>SERVICE_RESULT ...` line
                return "ended with no exit code (unit result unreadable: stopped or killed)"
            return f"ended with no exit code (unit result `{line}`: stopped or killed)"
    return ""


def job_finished(sid: str, role: str, name: str, marks: dict | None = None, granted: float | None = None) -> bool:
    """Has the owner's job of that name ended on this host since the grant (job_ended)?"""
    return bool(job_ended(sid, role, name, marks, granted))


def _job_gone(rec: dict, now: float) -> tuple[str, dict]:
    """(why a reservation's `--until job:` job counts as ended though it left no status file, or ""; the record
    fields to update). Only a job the sweep saw running since the grant (`job_seen`) can be gone: once its unit is
    inactive or collected with no exit code and no unit result (its user manager died, a `systemctl kill -s KILL`
    of every process), it ends GONE_GRACE_S after the sweep first found it so (`job_gone_since`), so it cannot hold
    a device forever. A job that has not started since the grant is never gone, and one running again is not."""
    import jobs
    import pool_cli
    sid, _, role = str(rec.get("for") or "/").partition("/")
    unit = jobs.unit_name(sid, role, str(rec.get("until") or "")[4:])
    active = jobs.unit_state(unit).get("ActiveState")
    if active in RUNNING:
        if rec.get("job_seen") and not rec.get("job_gone_since"):
            return "", {}
        return "", {"job_seen": rec.get("job_seen") or pool_cli.utc(now), "job_gone_since": None}
    if not rec.get("job_seen") or active not in ("inactive", "failed"):
        return "", {}  # not started since the grant, or the user manager did not answer: nothing is known gone
    since = float(rec.get("job_gone_since") or now)
    if now - since >= GONE_GRACE_S:
        return f"ended with no status (its unit gone for {int(now - since)} s with no exit code or unit result)", {}
    return "", ({} if rec.get("job_gone_since") else {"job_gone_since": since})


def running_jobs(rec: dict) -> list[str]:
    """The job units placed in this reservation that still run here: its `job:<name>` and any attached."""
    import jobs
    sid, _, role = str(rec.get("for") or "/").partition("/")
    units = list(rec.get("jobs") or [])
    until = str(rec.get("until") or "")
    if until.startswith("job:"):
        units.append(jobs.unit_name(sid, role, until[4:]))
    out = []
    for u in dict.fromkeys(units):
        if jobs.unit_state(u).get("ActiveState") in ("active", "activating", "deactivating", "reloading"):
            out.append(u)
    return out


def _same_grant(rec: dict) -> bool:
    """Is `rec` still recorded here, held, under the same grant? Read under the lock: a sweep's copy of the file can be
    minutes old by the time it acts (a re-hold blocks up to its timeout), and in that time the reservation can be
    released, or a waiting request granted (measured 2026-12-04, see expire)."""
    with _locked():
        cur = load().get(rec.get("id") or "")
    return cur is not None and state_of(cur) == "held" and cur.get("granted_utc") == rec.get("granted_utc")


def _rehold(rec: dict, lease_cmd: str) -> str:
    """Take again, at once, each hold of `rec` whose holder is gone. Returns "" when all are held again, else why.

    Only while `rec` is still recorded under the same grant, checked before each take and again after it: a hold taken
    for a reservation released meanwhile is released at once, as is one whose take failed or timed out (a holder the
    helper started late would otherwise keep the device with no record: measured 2026-12-04, a re-hold for a
    reservation its role was releasing timed out after 120 s and left a holder on the card for about 7 minutes)."""
    gpus = {d["uuid"]: {"vram_total_mib": 0} for d in rec.get("devices") or []}
    whys = []
    for n, h in enumerate(rec.get("holds") or []):
        if _pid_alive(h["pidfile"]):
            continue
        if not _same_grant(rec):
            return "the reservation was released or replaced meanwhile"
        item = {"kind": "cpu"} if h.get("kind") == "cpu" else {"kind": "device", "uuid": h.get("device")}
        argv, env = hold_argv(lease_cmd, item, h["pidfile"], str(rec.get("for")), gpus, 0, scope_argv(rec["id"], n))
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL)
            if r.returncode == 0 and _pid_alive(h["pidfile"]):
                if not _same_grant(rec):
                    _release_hold(lease_cmd, h)
                    return "the reservation was released meanwhile (the new hold was released)"
                continue
            _release_hold(lease_cmd, h)
            whys.append(f"{'cpu-heavy' if item['kind'] == 'cpu' else 'gpu@' + str(item['uuid'])}: "
                        f"{((r.stderr or r.stdout).strip().splitlines() or ['not granted'])[-1][:120]}")
        except (OSError, subprocess.SubprocessError) as exc:
            _release_hold(lease_cmd, h)  # a holder granted after the timeout must not outlive the attempt
            whys.append(str(exc)[:120])
    return "; ".join(whys)


def _drop_abandoned(rid: str, seen: dict) -> dict | None:
    """Drop a request whose `pool reserve` is gone, only if, read again under the lock, it is still that same request
    (same process) and still not held. The sweep's copy may predate its grant: dropping on it killed the hold of a
    reservation granted meanwhile, under a job running on the card (see expire)."""
    with _locked():
        d = load()
        cur = d.get(rid)
        if cur is None or state_of(cur) == "held" or alive(cur) or \
                (cur.get("pid"), cur.get("pid_start")) != (seen.get("pid"), seen.get("pid_start")):
            return None
        d.pop(rid)
        _save(d)
        if state_of(cur) == "waiting":  # not one its owner was cancelling
            _keep_place(cur)
    return cur


def _update(rid: str, **fields) -> None:
    with _locked():
        d = load()
        if rid in d:
            for k, v in fields.items():
                if v is None:
                    d[rid].pop(k, None)
                else:
                    d[rid][k] = v
            _save(d)


def expire(now: float | None = None, emit=True, peers: bool = False, only: set | None = None) -> list[dict]:
    """Release reservations past `--until` (a time passed, or the owner's job finished) and drop those
    whose holder died; drop a waiting request whose `pool reserve` is gone. A reservation due to end while a job
    placed in it still runs here is kept (and its hold taken again if its holder died) until that job ends: its
    device must not go to anyone else under a running job. Each release is a `released` event in the owner's
    shoal telemetry. `peers`: the agent rotation tick may read the other pool hosts' probes (the `resources
    watch` sample only). `only`: sweep just these held reservations (the narrow sweep of a waiting request,
    _sweep_blockers): no waiting request is dropped and the agent rotation is not ticked (`reserve` ticks it).

    Who sweeps: the `resources watch` sample (every --interval), `pool status` and `pool expire` (by hand), and a
    waiting `pool reserve` for the reservations that block it. A `pool probe` does not (measured 2026-12-04: every
    probe and every reserve swept the whole file, so many processes swept at once, and the double grant below involved
    one of them).

    Each record is read again just before it is acted on, and the drop of an abandoned request is decided under the
    lock: a sweep acts on one record at a time, and one step (a re-hold) can block for minutes, so the copy read at the
    start goes stale. Measured 2026-12-04 on a pool host: a sweep's re-hold blocked 2 minutes; meanwhile a waiting
    request was granted a card and its `pool reserve` exited as designed; the sweep then read its stale copy (waiting,
    process gone), dropped the now-held reservation and killed its hold, with no event, under the job running on that
    card, and the pool granted the card to two more requests whose jobs ran out of memory at load."""
    now = time.time() if now is None else now
    out = []
    lease_cmd = config.lease_cmd()
    import pool_cli
    for rid in list(load()):
        if only is not None and rid not in only:
            continue
        rec = load().get(rid)
        if rec is None:
            continue
        if state_of(rec) != "held":
            if only is None and not alive(rec):
                gone = _drop_abandoned(rid, rec)
                if gone is not None:
                    _release_rid_files(rid, lease_cmd)
                    gone["released"] = "abandoned (its pool reserve process is gone; it held nothing)"
                    out.append(gone)
                    if emit and state_of(gone) == "waiting":
                        _tell_lost(gone)
            continue
        until, reason = str(rec.get("until") or ""), ""
        if until.startswith("job:"):
            sid, _, role = str(rec.get("for") or "/").partition("/")
            ended = job_ended(sid, role, until[4:], rec.get("rc_marks"), pool._epoch(rec.get("granted_utc")))
            if not ended:
                ended, seen = _job_gone(rec, now)
                if seen:
                    _update(rid, **seen)
            if ended:
                reason = f"expired ({until} {ended})"
        elif (pool._epoch(until) or float("inf")) <= now:
            reason = f"expired (until {until})"
        lost = not holders_alive(rec)
        if not reason and lost:
            reason = "lost (holder gone)"
        if reason:
            running = running_jobs(rec)
            if running:
                note = {"since": rec.get("kept", {}).get("since") or pool_cli.utc(now), "why": reason,
                        "jobs": running}
                if lost:
                    why = _rehold(rec, lease_cmd) if lease_cmd else "no lease provider"
                    note["rehold"] = "held again" if not why else f"not held again: {why}"
                first = not rec.get("kept")
                _update(rid, kept=note, holder_lost=(note.get("rehold") or True) if lost else None)
                if first and emit:
                    _emit(rec, "reservation-kept", f"{rid} {reason}, but {', '.join(running)} still runs on it: kept "
                                                   f"until that ends" + (f" ({note['rehold']})" if lost else ""))
                continue
            r = release(rid, reason, seen=rec)
            if r is not None:
                out.append(r)
                if emit:
                    _emit(r, "released", f"{rid} {reason}")
        elif rec.get("kept") or rec.get("holder_lost"):
            _update(rid, kept=None, holder_lost=None)
    if only is not None:
        return out
    import agent_rotation
    agent_rotation.tick(now, peers=peers)  # level-triggered: a refused change is retried, a waiting build is swept
    return out


def report() -> list[dict]:
    """The reservations, and the requests still waiting for theirs, as `pool probe` reports them; a live waiting
    request carries its `position` in line."""
    keys = ("id", "for", "until", "note", "devices", "cpu", "created_utc", "state", "want", "waiting", "waiting_since",
            "granted_utc", "jobs", "kept", "moved", "extended", "granted_with_procs")
    d = load()
    line = {r["id"]: n + 1 for n, r in enumerate(queue(d))}  # a waiting request's place in line (1 is next)
    return [{k: r.get(k) for k in keys} | {"state": state_of(r), "alive": alive(r)}
            | ({"position": line[r.get("id")]} if r.get("id") in line else {}) for r in d.values()]


# a reservation or request id as `reserve` makes it (r<MMDDHHMM>-<4 hex>), the ref of a `resv:` wait target
RID_RE = re.compile(r"\br\d{8}-[0-9a-f]{4}\b")


def named(text: str) -> list[str]:
    """The reservation ids a text (a wait's holder) names, in order, once each."""
    return list(dict.fromkeys(RID_RE.findall(str(text or ""))))


def live_records(enough=None) -> tuple[list[dict], list[str]]:
    """(the live reservations and waiting requests on the pool's hosts, each row with its `host`; the pool hosts that
    could not be read). This host's file is read directly, the others through their cached `pool probe`, and only while
    `enough(rows)` is not yet true. Reservations are host-local, so a role on one host waits on GPUs reserved on another
    (measured 2026-11-26), and an id found nowhere is ended only when every host was read."""
    import pool_cli
    home = config.server()
    rows, bad = [], []
    try:
        rows = [dict(r, host=home) for r in report() if r.get("alive")]
    except Exception:  # noqa: BLE001 - unreadable here is unknown, never ended
        bad.append(home)
    if enough is not None and enough(rows):
        return rows, bad
    others = [n for n in pool_cli.pool_names() if n != home]
    for n, p in (pool_cli.gather(only=others) if others else {}).items():
        res = (p or {}).get("reservations")
        if (p or {}).get("error") or not isinstance(res, list) or any(r.get("error") for r in res if isinstance(r, dict)):
            bad.append(n)
            continue
        rows += [dict(r, host=n) for r in res if isinstance(r, dict) and r.get("alive", True)]
    return rows, bad


def _emit(rec: dict, kind: str, note: str, extra: dict | None = None) -> None:
    import jobs
    sid, _, role = str(rec.get("for") or "/").partition("/")
    if sid and sid != "?":
        jobs._emit(sid, role or "?", kind, note[:200],
                   {"reservation": {k: rec.get(k) for k in ("id", "for", "until", "note", "host", "devices", "cpu",
                                                            "released")}} | (extra or {}))


# ---- CLI --------------------------------------------------------------------------------------------

def _remote(host: str, args: list[str], timeout: float, stream_err: bool = False) -> tuple[int, dict | None, str]:
    """Run `shoal <args>` on a pool host over its route. `stream_err`: its stderr goes straight to ours (a waiting
    `pool reserve` says there that it waits, and how to cancel it)."""
    import routes
    r = routes.route(host)
    if r is None:
        return 1, None, f"{host} is not a pool host (no [hosts.{host}] route)"
    try:
        out = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, *args)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=None if stream_err else subprocess.PIPE, text=True,
                             timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, None, str(exc)
    err = (out.stderr or "").strip()[-300:]
    try:
        return out.returncode, json.loads(out.stdout), err
    except ValueError:
        return out.returncode or 2, None, (out.stdout + (out.stderr or "")).strip()[-300:]


def cmd_reserve(a) -> int:
    local = config.server()
    import pool_cli
    import priority  # a priority window refuses a reservation by a role outside it (priority.py)
    res = str(a.resources)
    wants = (["gpu"] if "gpu" in res else []) + (["cpu-heavy"] if "cpu-heavy" in res else [])
    why = priority.job_refusal(str(a.owner).split("/")[-1], wants or ["gpu"], host=a.host or None)
    if why:
        print(json.dumps({"error": why}) if a.json else f"RESERVE-FAILED: {why}")
        return 5
    if a.host and a.host != local and a.host not in pool_cli.pool_names():
        print(f"RESERVE-FAILED: {a.host} is not a pool host (pool: {', '.join(pool_cli.pool_names()) or 'none'})")
        return 1
    if not a.no_event:  # the process the role started, not the far side of its ssh call
        import watch_scope
        sid, _, role = str(a.owner).partition("/")
        how, detail = watch_scope.move_request(sid, role or "role")
        if how == "failed":
            print(f"pool reserve stays in this session's cgroup ({detail}): a stop of the session ends its wait",
                  file=sys.stderr, flush=True)
    if a.host and a.host != local:
        args = ["pool", "reserve", "--resources", a.resources, "--for", a.owner, "--until", a.until, "--note", a.note,
                "--timeout-min", f"{a.timeout_min:g}", "--json", "--no-event"]
        rc, rec, err = _remote(a.host, args, a.timeout_min * 60 + 120, stream_err=True)
        if rc != 0 or not rec or rec.get("error"):
            why = (rec or {}).get("error") or err
            tag = "RESERVE-CANCELLED" if (rec or {}).get("cancelled") else "RESERVE-FAILED"
            print(json.dumps(rec or {"error": why}) if a.json else f"{tag} on {a.host}: {why}")
            return rc or 2
    else:
        def progress(text: str) -> None:
            print(text, file=sys.stderr, flush=True)
        try:
            rec = reserve(a.resources, a.owner, a.until, a.note, a.timeout_min, progress=progress)
        except Cancelled as exc:
            print(json.dumps({"error": str(exc), "cancelled": True}) if a.json else f"RESERVE-CANCELLED: {exc}")
            return 3
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}) if a.json else f"RESERVE-FAILED: {exc}")
            return 2
    warn_procs = rec.get("granted_with_procs") or []
    warn_tail = f" (note: lingering GPU process still present: {'; '.join(warn_procs)})" if warn_procs else ""
    if not a.no_event:  # one event, on the host that asked (a remote call leaves it to the caller)
        _emit(rec, "reserved", f"{rec['id']} on {rec['host']} for {rec['for']} until {rec['until']}{warn_tail}")
    if a.json:
        print(json.dumps(rec))
        return 0
    devs = ", ".join(d["uuid"] for d in rec.get("devices") or []) or "no GPU"
    print(f"RESERVED {rec['id']} on {rec['host']} for {rec['for']}: {devs}{' + cpu-heavy' if rec.get('cpu') else ''} "
          f"until {rec['until']}{warn_tail}\nrelease with: {config.cli()} pool release {rec['id']}"
          + (f" --host {a.host}" if a.host and a.host != local else ""))
    if rec.get("rotation"):
        print(rec["rotation"])
    return 0


def cmd_release(a) -> int:
    local = config.server()
    if a.host and a.host != local:
        rc, rec, err = _remote(a.host, ["pool", "release", a.id, "--json", "--no-event"], CANCEL_WAIT_S + 120)
        if rc != 0 or not rec or rec.get("error"):
            print(f"RELEASE-FAILED on {a.host}: {(rec or {}).get('error') or err}")
            return rc or 2
    else:
        rec = release(a.id)
        if rec is None:
            print(json.dumps({"error": f"no reservation {a.id}"}) if a.json else
                  f"RELEASE-FAILED: no reservation or waiting request {a.id} here")
            return 1
    cancelled = str(rec.get("released") or "").startswith("cancelled")
    if not a.no_event:
        _emit(rec, "released", f"{rec['id']} {'cancelled before its grant' if cancelled else 'released'}")
    if a.json:
        print(json.dumps(rec))
        return 0
    if cancelled:
        print(f"CANCELLED {rec['id']} on {rec.get('host')} (was waiting for {rec.get('for')}; it held nothing): "
              f"its pool reserve exits RESERVE-CANCELLED")
    else:
        print(f"RELEASED {rec['id']} on {rec.get('host')} (was for {rec.get('for')})")
    if rec.get("rotation"):
        print(rec["rotation"])
    return 0


def cmd_move(a) -> int:
    try:
        out = move(a.id, after=a.after or "", before=a.before or "", first=a.first, last=a.last, note=a.note,
                   by=a.by)
    except MoveRefused as exc:
        print(json.dumps({"error": str(exc)}) if a.json else f"MOVE-REFUSED: {exc}")
        return 1
    if a.json:
        print(json.dumps(out))
        return 0
    n = len(out["queue"])
    if out["unchanged"]:
        print(f"UNCHANGED {out['id']} on {out['host']}: already {out['how']} among the requests it competes with "
              f"({out['position']} of {n} in line)")
    else:
        passed = ", ".join(f"{r['id']} ({r['for']})" for r in out["passed"])
        print(f"MOVED {out['id']} {out['how']} on {out['host']} by {out['by']}: now {out['position']} of {n} in line "
              f"(passed {passed})")
    print(f"line on {out['host']} (a request waits only for those ahead of it that want any of the same):")
    for r in out["queue"]:
        print(f"  {r['position']}. {r['id']} for {r['for']}: {r['want']}"
              + (f" ({r['waiting']})" if r.get("waiting") and r["waiting"] != "starting" else ""))
    return 0


def cmd_extend(a) -> int:
    by = a.by or config.env("SLUG", "") or "user"
    if a.host and a.host != config.server():
        args = ["pool", "extend", a.id, "--until", a.until, "--note", a.note, "--by", by, "--json"]
        rc, out, err = _remote(a.host, args + (["--force"] if a.force else []), 120)
        if rc != 0 or not out or out.get("error"):
            why = (out or {}).get("error") or err
            print(json.dumps({"error": why}) if a.json else f"EXTEND-REFUSED on {a.host}: {why}")
            return rc or 2
    else:
        try:
            out = extend(a.id, a.until, note=a.note, by=by, force=a.force)
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}) if a.json else f"EXTEND-REFUSED: {exc}")
            return 1
    if a.json:
        print(json.dumps(out))
    elif out["unchanged"]:
        print(f"UNCHANGED {out['id']} on {out['host']}: it already ends at {out['was']}")
    else:
        past = ", ".join(f"{r['id']} ({r['for']})" for r in out["forced_past"])
        print(f"EXTENDED {out['id']} on {out['host']} for {out['for']} until {out['until']} (was {out['was']}) by "
              f"{out['by']}" + (f"; still waiting for it: {past}" if past else ""))
    return 0


def cmd_attach(a) -> int:
    rec = attach(a.id, a.unit)
    print(json.dumps(rec if rec is not None else {"error": f"no reservation {a.id}"}))
    return 0 if rec is not None else 1


def add_parsers(ps) -> None:
    q = ps.add_parser("reserve", help="hold leases for one role's research, out of the CI pool (all or nothing)")
    q.add_argument("--host", default="", help="the pool host (default this one)")
    q.add_argument("--resources", required=True, metavar="gpu@<uuid>,...|gpus:N|cpu-heavy")
    q.add_argument("--for", dest="owner", required=True, metavar="<shoal>/<role>")
    q.add_argument("--until", required=True, metavar="ISO|job:NAME")
    q.add_argument("--note", default="")
    q.add_argument("--timeout-min", type=float, default=DEFAULT_TIMEOUT_MIN,
                   help="give up when the leases are not all free within this long (it holds nothing meanwhile)")
    q.add_argument("--json", action="store_true")
    q.add_argument("--no-event", action="store_true", help=argparse.SUPPRESS)
    q.set_defaults(func=cmd_reserve)
    q = ps.add_parser("release", help="release a research reservation, or cancel a request still waiting for one")
    q.add_argument("id")
    q.add_argument("--host", default="", help="the pool host holding it (default this one)")
    q.add_argument("--json", action="store_true")
    q.add_argument("--no-event", action="store_true", help=argparse.SUPPRESS)
    q.set_defaults(func=cmd_release)
    q = ps.add_parser("move", help="reorder this host's waiting research requests (the operator only): put one "
                                   "behind or ahead of another, or first or last in line")
    q.add_argument("id", help="the waiting request to move")
    where = q.add_mutually_exclusive_group(required=True)
    where.add_argument("--after", metavar="ID", help="put it behind this waiting request")
    where.add_argument("--before", metavar="ID", help="put it ahead of this waiting request")
    where.add_argument("--first", action="store_true", help="first in line")
    where.add_argument("--last", action="store_true", help="last in line (still ahead of a request filed later)")
    q.add_argument("--note", default="", help="why, recorded in the record and the events")
    q.add_argument("--by", default="", help="who moved it (default $SHOAL_SLUG, else user)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_move)
    q = ps.add_parser("extend", help="give a held reservation a later end, under the same id (its owner or the "
                                     "operator)")
    q.add_argument("id")
    q.add_argument("--until", required=True, metavar="ISO|job:NAME", help="the new end")
    q.add_argument("--host", default="", help="the pool host holding it (default this one)")
    q.add_argument("--note", default="", help="why, recorded in the record and the event")
    q.add_argument("--by", default="", help="who extends it (default $SHOAL_SLUG, else user)")
    q.add_argument("--force", action="store_true",
                   help="the operator only: although another owner's request waits for what it holds")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_extend)
    q = ps.add_parser("attach", help="record a research job placed in a reservation (job run --class research does)")
    q.add_argument("id")
    q.add_argument("unit")
    q.set_defaults(func=cmd_attach)
