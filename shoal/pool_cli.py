#!/usr/bin/env python3
"""`shoal pool probe|status|plan` and the I/O half of `job run --place` (architecture doc §6, "Pool placement").

The pool is this host plus every `[hosts.<server>]` route in the host config. Each host describes itself
with `shoal pool probe --json` (this host in process, the others over their route's ssh, short timeouts);
a failed or stale probe makes that host ineligible, never an error. `pool.py` plans; this module stages,
wraps, launches, supervises and records:

    shoal pool probe --json                 # this host: leases, devices, memory, cores, CI envs, worktree root
    shoal pool status [--json]              # per host: capacity, holders, queue, predicted drain
    shoal pool plan [--dry-run] [--json]    # the plan over this host's queued placed jobs, and any transfers
    shoal job run ... --place auto|<host> --needs cpu|gpu[:N][:vendor][:vramGiB] [--cpu-heavy|--cpu-light]
                  [--ci-env NAME] [--repo PATH --ref SHA] [--est MIN] -- CMD

A placed job runs through the ordinary job-unit machinery (`--on` for another host), wrapped in the
target host's lease helper with the declared scope. Inside the lease, before CMD, it takes its start
claim and writes a grant-time marker, recorded as `lease_granted` in the job meta. Its outputs go to
`$SHOAL_JOB_OUT`, copied back to this host's job dir at the verdict. Under `features.placement`, the
job's own `job wait` (the only writer that moves it) re-plans while the job is still queued for its
lease and moves it when another host would start it sooner by more than the margin plus staging.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import glob
import json
import os
import shlex
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "telemetry"))

import config  # noqa: E402
import pool  # noqa: E402
import routes  # noqa: E402

PROBE_TIMEOUT_S = 20
PROBE_CACHE_S = 20
SAMPLE_MAX_AGE_S = 120
HOLDER_HISTORY_CACHE_S = 600
HOLDER_HISTORY_DAYS = 14
STAGE_TIMEOUT_S = 900


def utc(epoch: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(time.time() if epoch is None else epoch,
                                           datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pool_dir() -> str:
    return os.path.join(config.data_root(), "_pool")


# ---- this host's probe ------------------------------------------------------------------------------

def _latest_sample(host: str) -> dict | None:
    """The newest resource sample this host's `resources watch` wrote (only the files' tails are read)."""
    d = os.path.join(config.data_root(), "_resources", host)
    for f in sorted(glob.glob(os.path.join(d, "events-*.jsonl")))[-2:][::-1]:
        try:
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 512 * 1024))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"resource_sample"' not in line:
                continue
            try:
                v = json.loads(line)
            except ValueError:
                continue
            if isinstance(v, dict) and v.get("type") == "resource_sample":
                return v
    return None


def gpu_arch(gpus: list[dict], kfd: str = "/sys/class/kfd/kfd/topology/nodes") -> dict[str, str]:
    """{uuid: arch tag}: NVIDIA compute capability (`sm_89`) and AMD gfx target (`gfx1100`), read without
    waking a suspended AMD device. Unknown stays absent."""
    out: dict[str, str] = {}
    if any(g.get("vendor") == "nvidia" and not g.get("arch") for g in gpus):
        try:
            import resource_usage
            r = resource_usage.run(["nvidia-smi", "--query-gpu=uuid,compute_cap", "--format=csv,noheader"])
            for line in r.stdout.splitlines() if r.returncode == 0 else []:
                uid, _, cap = [x.strip() for x in line.partition(",")]
                if uid and cap and cap.replace(".", "").isdigit():
                    out[uid] = "sm_" + cap.replace(".", "")
        except (OSError, subprocess.SubprocessError, ImportError):
            pass
    if any(g.get("vendor") == "amd" and not g.get("arch") for g in gpus):
        for prop in glob.glob(os.path.join(kfd, "*", "properties")):
            try:
                with open(prop) as fh:
                    kv = dict(line.split(None, 1) for line in fh.read().splitlines() if " " in line)
                uid, ver = int(kv.get("unique_id", "0")), int(kv.get("gfx_target_version", "0"))
            except (OSError, ValueError):
                continue
            if uid and ver:
                out["GPU-" + format(uid, "x").zfill(16)] = \
                    f"gfx{ver // 10000}{(ver // 100) % 100:x}{ver % 100:x}"
    return out


def holder_history(host: str, now: float | None = None) -> dict[str, list[float]]:
    """{normalized holder: [seconds]} from this host's observed lease releases (the resource stream), so
    a holder the pool cannot move (a CI agent) still gets a duration from its own history. Cached."""
    now = time.time() if now is None else now
    cache = os.path.join(pool_dir(), f"holder-history-{host}.json")
    try:
        with open(cache) as fh:
            c = json.load(fh)
        if now - float(c.get("t", 0)) < HOLDER_HISTORY_CACHE_S:
            return c.get("h") or {}
    except (OSError, ValueError):
        pass
    d = os.path.join(config.data_root(), "_resources", host)
    seen, out = set(), {}
    for f in sorted(glob.glob(os.path.join(d, "events-*.jsonl")))[-HOLDER_HISTORY_DAYS:]:
        try:
            with open(f) as fh:
                for line in fh:
                    if "lease_observed_release" not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    lease = ev.get("lease") or {}
                    since = pool._epoch(lease.get("since"))
                    end = ev.get("release_by")
                    key = (lease.get("holder"), lease.get("since"))
                    if since is None or not isinstance(end, (int, float)) or key in seen:
                        continue
                    seen.add(key)
                    out.setdefault(pool.normalize_name(str(lease.get("holder") or "unattributed")), []).append(
                        round(max(0.0, end - since), 1))
        except OSError:
            continue
    out = {k: v[-50:] for k, v in out.items()}
    try:
        os.makedirs(pool_dir(), exist_ok=True)
        with open(cache + ".tmp", "w") as fh:
            json.dump({"t": now, "h": out}, fh)
        os.replace(cache + ".tmp", cache)
    except OSError:
        pass
    return out


def probe(now: float | None = None, expire: bool = False) -> dict:
    """This host as a pool member: lease status from the configured helper's `--status --json`, the
    latest resource sample's devices and memory (a live read when there is none fresh), cores, CI
    environments, worktree root and the probe's time. It reads the reservations as they stand and ends none:
    the reservation sweep (pool_reserve.expire) runs in the `resources watch` sample, in `pool status` and `pool
    expire`, never in a probe, so a peer's probe of this host, the planner's and every `pool reserve` do not each
    start one (measured 2026-12-04: a double grant came from a sweep racing a grant; see pool_reserve.expire).
    `expire=True` sweeps first (`pool probe --expire`)."""
    import resource_usage
    now = time.time() if now is None else now
    host = config.server()
    if not config.pool_member():  # a host that opted out answers at once, and is never a candidate
        return {"v": 1, "type": "pool_probe", "host": host, "ts": now, "ts_utc": utc(now), "pool": False}
    s = _latest_sample(host)
    if s and 0 <= now - float(s.get("ts") or 0) <= SAMPLE_MAX_AGE_S:
        gpus, memory, src = s.get("gpus") or [], s.get("memory") or {}, "sample"
    else:
        gpus, _errors = resource_usage.gpu_observations()
        memory, src = resource_usage.memory_observation(), "live"
    keep = ("uuid", "name", "vendor", "vram_total_mib", "vram_used_mib", "utilization_pct", "runtime_status", "arch")
    gpus = [{k: g.get(k) for k in keep if k in g} for g in gpus if isinstance(g, dict)]
    arch = gpu_arch(gpus)
    for g in gpus:
        if not g.get("arch") and arch.get(g.get("uuid")):
            g["arch"] = arch[g["uuid"]]
    lease = resource_usage.lease_observation(config.lease_cmd())
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cores = os.cpu_count()
    try:
        import pool_reserve
        if expire:
            pool_reserve.expire(now)
        reservations = pool_reserve.report()
    except Exception as exc:  # noqa: BLE001 - reservations unreadable: reported, the probe still answers
        reservations = [{"id": "?", "error": str(exc)[:160], "alive": True}]
    return {"v": 1, "type": "pool_probe", "host": host, "ts": now, "ts_utc": utc(now), "cores": cores,
            "memory": memory, "jobs_slice": _jobs_slice(), "gpus": gpus, "gpu_source": src,
            "lease": {k: lease.get(k) for k in ("ok", "error", "leases", "queue") if k in lease},
            "lease_cmd": config.lease_cmd(), "ci_envs": config.ci_envs(), "worktree_root": config.worktree_root(),
            "holder_history": holder_history(host, now), "reservations": reservations,
            "agent_rotation": _agent_rotation(), "maintenance": _maintenance_now(now)}


def _jobs_slice() -> dict:
    """This host's `shoal-jobs.slice`: its MemoryHigh (the configured one or the live cgroup's, whichever is smaller),
    current use and headroom (jobs.slice_report), so the planner can judge a job's declared demand against what the
    slice can still hold, here and on a peer. Read live: a slice's use moves faster than the resource sample."""
    try:
        import jobs
        r = jobs.slice_report(jobs.memory_limits(None)["jobs_slice_memory_high"])
    except Exception as exc:  # noqa: BLE001 - unreadable: reported, the probe still answers (no slice check then)
        return {"ok": False, "error": str(exc)[:160]}
    if r.get("ok"):  # the planner needs the numbers; the five largest occupants say who holds them
        r["occupants"] = (r.get("occupants") or [])[:5]
    return r


def _agent_rotation() -> dict:
    """This host's Azure agent rotation (agent_rotation.summary); an unreadable record is reported, never fatal."""
    try:
        import agent_rotation
        return agent_rotation.summary()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"unreadable: {str(exc)[:160]}"}


def _maintenance_now(now: float) -> dict | None:
    import maintenance
    return maintenance.read_local(now)


# ---- the pool's probes ------------------------------------------------------------------------------

def pool_names() -> list[str]:
    """This host (unless its config says `pool = false`) and every route not marked `pool = false`."""
    home = config.server()
    return ([home] if config.pool_member() else []) + sorted(
        n for n, r in routes.routes().items() if n != home and r.get("pool") is not False)


def outside_pool() -> list[str]:
    """Hosts this host knows of that stay out of placement (named in `pool status`)."""
    home = config.server()
    return ([] if config.pool_member() else [home]) + sorted(
        n for n, r in routes.routes().items() if n != home and r.get("pool") is False)


def remote_probe(server: str, timeout: float = PROBE_TIMEOUT_S, cache_s: float = PROBE_CACHE_S) -> dict:
    """`shoal pool probe --json` on `server` over its route; {"host", "error"} when that fails."""
    r = routes.route(server)
    if r is None:
        return {"host": server, "error": "no route"}
    key = f"pool-probe-{server}"
    c = routes._cached(key, cache_s) if cache_s else None
    if c is not None and isinstance(c.get("probe"), dict):
        return c["probe"]
    try:
        out = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, "pool", "probe", "--json")],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        if out.returncode != 0:
            raise ValueError(probe_error(server, out.returncode, out.stderr or out.stdout))
        d = json.loads(out.stdout)
        if not isinstance(d, dict) or d.get("type") != "pool_probe":
            raise ValueError("not a pool probe")
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"host": server, "error": one_line(str(exc), 200), "fetched_ts": time.time()}
    d["fetched_ts"] = time.time()
    if cache_s:
        routes._store(key, {"probe": d})
    return d


def one_line(text: str, n: int = 160) -> str:
    """The last non-empty line of an error, cut to `n` characters."""
    lines = [x.strip() for x in str(text or "").splitlines() if x.strip()]
    return (lines[-1] if lines else "")[:n]


def probe_error(server: str, rc: int, text: str) -> str:
    """Why a remote probe failed, in one line: a shoal too old to know `pool probe` (argparse's
    `invalid choice`, rc 2) says so instead of dumping its usage text."""
    if rc == 2 and "invalid choice" in str(text or ""):
        return f"shoal on {server} has no pool probe (update its checkout)"
    return f"rc={rc}: {one_line(text) or 'no output'}"


def gather(only: list[str] | None = None, cache_s: float = PROBE_CACHE_S) -> dict[str, dict]:
    """{name: probe} for the pool (or `only` those hosts): this host in process, the rest in parallel."""
    home = config.server()
    names = [n for n in pool_names() if not only or n in only]
    out: dict[str, dict] = {}
    threads = []
    for n in names:
        if n == home:
            continue
        t = threading.Thread(target=lambda n=n: out.__setitem__(n, remote_probe(n, cache_s=cache_s)), daemon=True)
        t.start()
        threads.append(t)
    if home in names:
        try:
            out[home] = dict(probe(), fetched_ts=time.time())
        except Exception as exc:  # noqa: BLE001 - a probe failure makes the host ineligible, never an error
            out[home] = {"host": home, "error": str(exc)[:200], "fetched_ts": time.time()}
    for t in threads:
        t.join(PROBE_TIMEOUT_S + 5)
    return {n: out.get(n) or {"host": n, "error": "probe timed out", "fetched_ts": time.time()} for n in names}


def capacities(probes: dict[str, dict], now: float, max_age_s: float = pool.DEFAULTS["max_age_s"]) -> list[dict]:
    return [pool.host_capacity(p, now, max_age_s, name=n) for n, p in probes.items()]


# ---- job history and local placed jobs --------------------------------------------------------------

def history_path() -> str:
    return os.path.join(pool_dir(), "history.jsonl")


def load_history(limit: int = 5000) -> list[dict]:
    try:
        with open(history_path()) as fh:
            lines = fh.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def estimator(probes: dict[str, dict]) -> pool.Estimator:
    return pool.Estimator(load_history(), {n: (p or {}).get("holder_history") or {} for n, p in probes.items()})


def _meta_path(sid: str, unit: str) -> str:
    import jobs
    return jobs.paths(sid, unit)["meta"]


def save_meta(sid: str, unit: str, meta: dict) -> None:
    path = _meta_path(sid, unit)
    with open(path + ".tmp", "w") as fh:
        json.dump(meta, fh, indent=1)
    os.replace(path + ".tmp", path)


def placed_metas(sid: str = "") -> list[dict]:
    """This host's placed job records (every shoal, or `sid`'s)."""
    import jobs
    pattern = os.path.join(os.path.dirname(jobs.paths(sid or "*", "x")["meta"]), "*.json")
    out = []
    for f in sorted(glob.glob(pattern)):
        try:
            with open(f) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(m, dict) and isinstance(m.get("placement"), dict) and m.get("unit"):
            out.append(m)
    return out


def job_states(metas: list[dict]) -> dict[str, str]:
    """{unit: queued (its unit is active, no grant yet), running, done or unknown} of placed jobs, from their units and
    grant markers: one question to each host for all of its jobs. The records of ended jobs stay for weeks, and one ssh
    call each made `pool status` take 70 s and the resource sampler open a login a second (measured 2026-12-26: 299
    records, 125 of them on another host). A granted job whose host does not answer counts as running."""
    import jobs
    by_host: dict[str, list[dict]] = {}
    for m in metas:
        by_host.setdefault(m.get("host") or "", []).append(m)
    out = {}
    for host, ms in by_host.items():
        active, marks = jobs.units_active([m["unit"] for m in ms], host)
        for m in ms:
            unit = m["unit"]
            st = active.get(unit)
            leased = bool(m.get("lease_granted"))
            if st is None:
                out[unit] = "running" if leased else "unknown"
            elif st not in ("active", "activating", "deactivating", "reloading"):
                out[unit] = "done"
            else:
                leased = leased or (unit in marks if host else bool(jobs._read(jobs.paths(m.get("shoal") or "", unit)["granted"])))
                out[unit] = "running" if leased else "queued"
    return out


def planner_job(meta: dict, state: str) -> dict:
    pl = meta.get("placement") or {}
    return {"id": meta["unit"], "name": meta.get("name") or meta["unit"], "repo": pl.get("repo") or "",
            "demand": pl.get("demand") or pool.demand(), "home": pl.get("home") or config.server(),
            "current": pl.get("host") or "", "state": state, "submit_ts": float(pl.get("submit_ts") or 0),
            "priority": int(pl.get("priority") or 0), "prior_s": pl.get("prior_s"), "moves": int(pl.get("moves") or 0),
            "class": meta.get("class") or "ci"}


def local_jobs(sid: str = "", skip: str = "") -> list[dict]:
    """Planner jobs for this host's placed jobs that are still live (queued or running)."""
    metas = [m for m in placed_metas(sid) if m["unit"] != skip]
    states = job_states(metas)
    return [planner_job(m, states[m["unit"]]) for m in metas if states[m["unit"]] in ("queued", "running")]


def record_history(meta: dict, rc, end_ts: float | None) -> None:
    """One duration record per finished placed run (grant to exit), the planner's learned estimates."""
    pl = meta.get("placement") or {}
    start = pool._epoch(meta.get("lease_granted"))
    if start is None or end_ts is None or meta.get("history_recorded") == meta.get("started_utc"):
        return
    rec = {"ts": utc(), "repo": pl.get("repo") or "", "name": pool.normalize_name(meta.get("name") or ""),
           "job": meta.get("name"), "host": pl.get("host") or "", "unit": meta.get("unit"), "shoal": meta.get("shoal"),
           "run_s": round(max(0.0, end_ts - start), 1),
           "wait_s": round(max(0.0, start - float(pl.get("submit_ts") or start)), 1), "rc": rc}
    os.makedirs(pool_dir(), exist_ok=True)
    with open(history_path(), "a") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")
    meta["history_recorded"] = meta.get("started_utc")


# ---- staging, wrapping, launching -------------------------------------------------------------------

def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=60)


def source_of(repo: str, ref: str) -> dict:
    """{path, url, sha, identity, block}: the checkout's origin and the commit to run. `block` says why
    only home can run it (no checkout, no origin, a dirty tree without --ref, a SHA not on any
    remote-tracking branch). Raises ValueError for a ref that does not resolve."""
    if not repo:
        if ref:
            raise ValueError("--ref needs --repo (the checkout the commit belongs to)")
        return {"path": "", "url": "", "sha": "", "identity": "", "block": "no --repo to stage elsewhere"}
    path = os.path.abspath(repo)
    if _git(path, "rev-parse", "--git-dir").returncode != 0:
        raise ValueError(f"--repo {path} is not a git checkout")
    url = _git(path, "remote", "get-url", "origin").stdout.strip()
    block = ""
    if ref:
        r = _git(path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if r.returncode != 0:
            raise ValueError(f"--ref {ref} is not a commit in {path}")
        sha = r.stdout.strip()
    else:
        sha = _git(path, "rev-parse", "HEAD").stdout.strip()
        if _git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            block = "dirty tree without --ref (commit and push, or pass --ref)"
    if not url:
        block = block or "the checkout has no origin remote"
    elif not _git(path, "branch", "-r", "--contains", sha).stdout.strip():
        block = block or "the SHA is on no remote-tracking branch (push it first)"
    return {"path": path, "url": url, "sha": sha, "identity": pool.repo_identity(url or path), "block": block}


def _safe(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s) or "repo"


def mirror_path(root: str, identity: str) -> str:
    return f"{root}/.mirrors/{_safe(identity.replace('/', '__'))}.git"


def stage_script(url: str, sha: str, root: str, identity: str, worktree: str) -> str:
    """Fetch the repo's origin into a mirror under the worktree root and add a detached worktree at
    `sha`. Exit 9 when the SHA is not on the remote: a pushed SHA is required, source is never copied."""
    q = shlex.quote
    mirror = mirror_path(root, identity)
    return "; ".join([
        "set -e", f"mkdir -p {q(root + '/.mirrors')}",
        f"if [ ! -d {q(mirror)} ]; then git clone -q --mirror {q(url)} {q(mirror)}; fi",
        f"git -C {q(mirror)} fetch -q --prune origin || echo 'shoal: fetch from origin failed' >&2",
        f"git -C {q(mirror)} cat-file -e {q(sha + '^{commit}')} 2>/dev/null || "
        f"git -C {q(mirror)} fetch -q origin {q(sha)} 2>/dev/null || true",
        f"git -C {q(mirror)} cat-file -e {q(sha + '^{commit}')} 2>/dev/null || "
        f"{{ echo 'SHA-NOT-ON-REMOTE {sha}' >&2; exit 9; }}",
        f"if [ -e {q(worktree)} ]; then git -C {q(mirror)} worktree remove --force {q(worktree)} 2>/dev/null "
        f"|| rm -rf {q(worktree)}; git -C {q(mirror)} worktree prune; fi",
        f"git -C {q(mirror)} worktree add -q --detach {q(worktree)} {q(sha)}",
        f"echo STAGED {q(worktree)}"])


def inner_script(marker: str, claim: str, out: str, dev_env: dict, envname: str = "", envd: dict | None = None) -> str:
    """What runs inside the lease, before CMD: take the start claim (a move that took it first cancels
    this start), write the grant-time marker, export SHOAL_JOB_OUT, device selectors and the CI env."""
    q = shlex.quote
    lines = [f"mkdir {q(claim)} 2>/dev/null || {{ echo 'shoal: start claim already taken (the job moved); "
             f"not starting' >&2; exit 75; }}",
             f"date -u +%Y-%m-%dT%H:%M:%SZ > {q(marker)}", f"mkdir -p {q(out)}", f"export SHOAL_JOB_OUT={q(out)}"]
    # None unsets a selector: the job must not inherit one that hides its own devices
    lines += [f"unset {k}" if v is None else f"export {k}={q(v)}" for k, v in dev_env.items()]
    if envname:
        lines.append(f"export SHOAL_CI_ENV={q(envname)}")
        py = (envd or {}).get("python") or ""
        if py:
            bindir = os.path.dirname(py)
            lines += [f"export SHOAL_ENV_PYTHON={q(py)}", f'export PATH={q(bindir)}:"$PATH"']
            if os.path.basename(bindir) == "bin":
                lines.append(f"export VIRTUAL_ENV={q(os.path.dirname(bindir))}")
    lines.append('exec "$@"')
    return "; ".join(lines)


def reservation_env(res: dict) -> dict:
    """Device selectors for work inside a research reservation: its own devices, nothing else. Each vendor's selector is
    set only when the reservation holds that vendor's devices, and the other is unset (None), never set empty: ROCm
    PyTorch reads CUDA_VISIBLE_DEVICES as HIP does, so an empty one hid every device of an AMD-only reservation
    (measured 2026-12-03: a job in a one-R9700 reservation saw torch.cuda.device_count() == 0 and the slot was spent).
    HIP_VISIBLE_DEVICES is unset beside ROCR_VISIBLE_DEVICES: its indices would count the devices ROCR leaves."""
    devs = res.get("devices") or []
    if not devs:
        return dict(pool.CPU_ONLY_ENV)
    nv = [d["uuid"] for d in devs if d.get("vendor") != "amd"]
    amd = [d["uuid"] for d in devs if d.get("vendor") == "amd"]
    if amd and not nv:
        return {"CUDA_VISIBLE_DEVICES": None, "HIP_VISIBLE_DEVICES": None, "ROCR_VISIBLE_DEVICES": ",".join(amd)}
    if nv and not amd:
        return {"CUDA_VISIBLE_DEVICES": ",".join(nv), "ROCR_VISIBLE_DEVICES": None}
    return {"CUDA_VISIBLE_DEVICES": ",".join(nv), "ROCR_VISIBLE_DEVICES": ",".join(amd)}


def wrap(cmd: list[str], dem: dict, lease_cmd: str, marker: str, claim: str, out: str,
         envname: str = "", envd: dict | None = None, only_devices: list[tuple[str, float]] | None = None,
         reservation: dict | None = None) -> tuple[list[str], str]:
    """(argv, lease scope) for CMD on a target: the lease helper with the demand's scope (none for
    plain CPU work), then the inner script, then CMD. `only_devices` ((uuid, MiB) pairs) narrows the
    helper's device discovery, so a CI job cannot wait on a device a research reservation holds. Inside
    a `reservation` the job takes no lease (the reservation holds it) and sees only its devices."""
    if reservation is not None:
        inner = inner_script(marker, claim, out, reservation_env(reservation), envname, envd)
        return ["/bin/bash", "-c", inner, "shoal-place"] + list(cmd), f"reservation {reservation.get('id')}"
    largs, scope = pool.lease_args(dem)
    inner = ["/bin/bash", "-c", inner_script(marker, claim, out, pool.device_env(dem), envname, envd), "shoal-place"]
    if largs:
        pre = (["env", "GPU_LEASE_DEVICES=" + ",".join(f"{u}:{int(m)}" for u, m in only_devices)]
               if only_devices else [])
        return pre + shlex.split(lease_cmd) + largs + ["--"] + inner + list(cmd), scope
    return inner + list(cmd), scope


def _stage(host: str, remote: bool, script: str, req: dict, dry_run: bool) -> bool:
    """Run the staging script on `host` (over ssh, or here for home); False after printing why not."""
    import jobs
    if dry_run:
        print(f"[dry-run] stage on {host}: {script}")
        return True
    try:
        r = (jobs._ssh(host, script, timeout=STAGE_TIMEOUT_S) if remote else
             subprocess.run(["/bin/bash", "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=STAGE_TIMEOUT_S, env=config.tool_env()))
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: staging on {host} failed: {exc}")
        return False
    if r.returncode == 9:
        print(f"JOB-REFUSED: {req['sha'][:12]} is not on {req['url']} as seen from {host} "
              f"(a pushed SHA is required; source is never copied)")
        return False
    if r.returncode != 0:
        print(f"ERROR: staging on {host} failed rc={r.returncode}: {(r.stdout + r.stderr).strip()[-300:]}")
        return False
    return True


def launch(req: dict, target: dict, unit: str, p: dict, home: str, dry_run: bool = False) -> tuple[int, dict]:
    """Stage, wrap and start the job unit on `target` through the plain job machinery (`_run_remote` /
    `_run_local`). Another host always runs a staged worktree at the SHA; home does too when the job
    named its commit (`req["stage_home"]`, from `--ref`), and otherwise runs in the checkout as it is.
    Returns (rc, info)."""
    import jobs
    dem = req["demand"]
    remote = target["name"] != home
    info: dict = {"host": target["name"], "worktree": ""}
    if remote:
        hdir = "" if dry_run else jobs.remote_home(target["name"])
        if not dry_run and not hdir:
            print(f"ERROR: ssh to {target['name']} failed (no home directory answer)")
            return 2, info
        rp = jobs.remote_paths(unit, hdir)
        marker, claim, out = rp["granted"], rp["claim"], rp["out"]
    else:
        marker, claim, out = p["granted"], p["claim"], p["out"]
    if remote or req.get("stage_home"):
        root = (target["worktree_root"] or (config.worktree_root() if not remote else "")).rstrip("/")
        wt = f"{root}/{unit}"
        if not _stage(target["name"], remote, stage_script(req["url"], req["sha"], root, req["repo"], wt), req,
                      dry_run):
            return 2, info
        cwd = wt
        info.update(worktree=wt, mirror=mirror_path(root, req["repo"]))
    else:
        cwd = req["cwd"]
    envd = (target.get("envs") or {}).get(req.get("ci_env") or "") or {}
    only = None
    if int(dem.get("gpus") or 0) == 1 and target.get("reserved_devices") and dem.get("job_class") != "research":
        vram = {g["uuid"]: (g["vram_gib"] or 0) * 1024 for g in target["gpus"]}
        only = [(u, vram.get(u, 0)) for u in pool.fitting_devices(target, dem)]
    wrapped, scope = wrap(req["cmd"], dem, target["lease_cmd"], marker, claim, out, req.get("ci_env") or "", envd,
                          only, req.get("reservation"))
    info.update(cwd=cwd, scope=scope, wrapped=wrapped, marker=marker, claim=claim, out=out)
    ns = argparse.Namespace(sid=req["sid"], slug=req["slug"], name=req["name"], on=target["name"] if remote else "",
                            cwd=cwd, env=list(req.get("env") or []) + [f"GPU_LEASE_PROJECT={unit}"],
                            memory_high=req.get("memory_high", ""), memory_max=req.get("memory_max", ""),
                            job_slice=req.get("job_slice"), dry_run=dry_run, spec="", job_class=req.get("class") or "ci",
                            no_swap=bool(req.get("no_swap")), swap_reason=req.get("swap_reason") or "",
                            alert=req.get("alert") or {}, placed=True,
                            memory_requested=req.get("memory_requested"),
                            thread_mode=req.get("thread_mode") or "", critical=req.get("critical") or "")
    rc = jobs._run_remote(ns, wrapped, unit, p) if remote else jobs._run_local(ns, wrapped, unit, p)
    return rc, info


def _considered(res: dict, now: float) -> list[dict]:
    return [{"host": r["host"], "eligible": r["eligible"], "reasons": r["reasons"],
             "start_utc": utc(r["start"]) if r.get("start") is not None else None,
             "start_in_s": round(r["start"] - now) if r.get("start") is not None else None,
             "finish_in_s": round(r["finish"] - now) if r.get("finish") is not None else None,
             "p50_s": round(r["p50_s"]) if r.get("p50_s") is not None else None,
             "est_source": r.get("est_source")} for r in res.get("considered") or []]


def _fmt_in(s) -> str:
    if s is None:
        return "-"
    if s == float("inf"):
        return "never"
    s = int(round(s))
    return f"+{s // 60}m" if s < 3600 else f"+{s // 3600}h{(s % 3600) // 60:02d}m"


def print_considered(rows: list[dict]) -> None:
    for r in rows:
        if r["eligible"]:
            print(f"  {r['host']:<16} start {_fmt_in(r['start_in_s']):>8}  finish {_fmt_in(r['finish_in_s']):>8}"
                  f"  (p50 {_fmt_in(r['p50_s'])} {r['est_source']})")
        else:
            print(f"  {r['host']:<16} ineligible: {'; '.join(r['reasons'])}")


def _vendor_default(hosts: list[dict], home: str) -> str:
    """A GPU job with no declared vendor stays on its home host's vendor (any, when home has both or none)."""
    h = next((x for x in hosts if x["name"] == home), None)
    vendors = {g["vendor"] for g in (h or {}).get("gpus") or [] if g.get("vendor")}
    return vendors.pop() if len(vendors) == 1 else "any"


def _spec_feature(sid: str) -> dict:
    try:
        from roles import ShoalSpec, find_spec
        return pool.feature(ShoalSpec.load(find_spec(sid, "")))
    except Exception:  # noqa: BLE001 - no spec reachable: transfers stay off, defaults apply
        return pool.feature(None)


def run_placed(a, cmd: list[str], unit: str, p: dict) -> int:
    """`job run --place auto|<host>`: plan, stage, wrap, launch, record."""
    import jobs
    now = time.time()
    home = config.server()
    old = jobs._meta_for(a, unit)
    if old:
        st = jobs.remote_state(old["host"], unit) if old.get("host") else jobs.unit_state(unit)
        if st.get("ActiveState") in ("active", "activating", "reloading"):
            print(f"JOB-ALREADY-RUNNING {unit}{' on ' + old['host'] if old.get('host') else ''} "
                  f"(follow it with `shoal job wait --shoal {a.sid} --slug {a.slug} --name {a.name}`)")
            return 4
    pin = "" if a.place == "auto" else a.place
    if pin and pin not in pool_names():
        print(f"ERROR: --place {pin}: not a pool host (pool: {', '.join(pool_names())}; "
              f"another host joins with a [hosts.<server>] route)")
        return 1
    try:
        pool.parse_needs(a.needs)
        src = source_of(a.repo, a.ref)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    probes = gather(only=[pin] if pin else None)
    f = _spec_feature(a.sid)
    hosts = capacities(probes, time.time(), f["max_age_s"])
    if getattr(a, "cpu_light", False) and (a.cpu_heavy or not a.needs.startswith("cpu")):
        print("ERROR: --cpu-light is for CPU-only work (`--needs cpu`), and never with --cpu-heavy (nothing written)")
        return 1
    dem = pool.demand(a.needs, _vendor_default(hosts, home), a.cpu_heavy, a.memory_gib, a.ci_env,
                      src["identity"], src["sha"], pin, src["block"], a.job_class,
                      cpu_light=getattr(a, "cpu_light", False))
    if dem.get("gpus"):
        dem["gpu_slice_frac"] = config.jobs_gpu_slice_frac()  # pool.compatible: a GPU job's share of a host's slice
        if str(getattr(a, "admit_over_slice", "") or "").strip():
            dem["gpu_slice_override"] = a.admit_over_slice.strip()  # waived: recorded in the meta's demand
    if a.job_class == "research":
        return _run_research(a, cmd, unit, p, src, hosts, dem, now, home)
    prior_s = a.est * 60 if a.est else None
    job = {"id": unit, "name": a.name, "repo": src["identity"], "demand": dem, "home": home, "submit_ts": now,
           "priority": a.priority, "prior_s": prior_s, "class": a.job_class}
    known = [planner_job(m, "known") for m in placed_metas() if m["unit"] != unit]
    res = pool.place(hosts, job, time.time(), estimator(probes), f, known)
    rows = _considered(res, now)
    _, scope = pool.lease_args(dem)
    print(f"PLACEMENT {unit}: {res['host'] or 'none'} ({res['reason']}) scope={scope}"
          + (f" sha={src['sha'][:12]}" if src["sha"] else ""))
    print_considered(rows)
    if not res["host"]:
        print(f"JOB-REFUSED: no compatible pool host for {a.needs}"
              + (f" (pinned to {pin})" if pin else ""))
        return 3
    target = next(h for h in hosts if h["name"] == res["host"])
    s_high = target.get("slice_high_gib")
    if (dem.get("gpu_slice_override") and dem.get("memory_gib") and s_high
            and dem["memory_gib"] > dem["gpu_slice_frac"] * s_high and not a.dry_run):
        jobs.override_notice(a, f"GPU-SHARE-WAIVED {unit} on {res['host']}: a GPU job declaring "
                                f"{dem['memory_gib']:g} GiB, over {dem['gpu_slice_frac']:g} of the jobs slice's "
                                f"MemoryHigh {s_high:.1f} GiB, admitted by --admit-over-slice: "
                                f"{dem['gpu_slice_override']}. The memory guard still stops it if it stalls at "
                                f"its cap with idle GPUs under host pressure")
    req = {"sid": a.sid, "slug": a.slug, "name": a.name, "cmd": list(cmd), "env": list(a.env or []),
           "memory_high": a.memory_high, "memory_max": a.memory_max, "job_slice": getattr(a, "job_slice", None),
           "memory_requested": getattr(a, "memory_requested", None),
           "no_swap": bool(getattr(a, "no_swap", False)), "swap_reason": getattr(a, "swap_reason", ""),
           "thread_mode": getattr(a, "thread_mode", ""), "critical": getattr(a, "critical", ""),
           "cwd": os.path.abspath(a.cwd or src["path"] or os.getcwd()), "repo_path": src["path"], "url": src["url"],
           "sha": src["sha"], "repo": src["identity"], "ci_env": a.ci_env, "demand": dem, "class": a.job_class,
           "stage_home": bool(a.ref and src["url"]), "alert": getattr(a, "alert", None) or {}}
    rc, info = launch(req, target, unit, p, home, a.dry_run)
    if rc != 0 or a.dry_run:
        return rc
    meta = jobs._meta_for(a, unit)
    decision = {"chosen": res["host"], "reason": res["reason"], "considered": rows, "scope": info["scope"],
                "sha": src["sha"], "repo": src["identity"], "predicted_start_utc": utc(res["start"]),
                "predicted_wait_s": round(res["wait_s"] or 0)}
    meta.update(cmd=list(cmd), wrapped_cmd=info["wrapped"], lease_granted=None, placement={
        "host": res["host"], "home": home, "reason": res["reason"], "scope": info["scope"], "sha": src["sha"],
        "repo": src["identity"], "url": src["url"], "demand": dem, "prior_s": prior_s, "priority": a.priority,
        "submit_ts": now, "submit_utc": utc(now), "moves": 0, "moved": [], "marker": info["marker"],
        "claim": info["claim"], "out": info["out"], "worktree": info["worktree"], "mirror": info.get("mirror", ""),
        "decision": decision,
        "request": {k: req[k] for k in ("cmd", "env", "memory_high", "memory_max", "job_slice", "no_swap", "swap_reason",
                                         "thread_mode", "critical", "cwd", "repo_path", "url", "sha", "repo", "ci_env", "class", "stage_home",
                                         "alert")}})
    save_meta(a.sid, unit, meta)
    jobs._emit(a.sid, a.slug, "placed", f"{unit} on {res['host']} ({res['reason']}) scope={info['scope']}",
               {"placement": decision})
    print(f"JOB-PLACED {unit} on {res['host']} ({res['reason']}; predicted start {_fmt_in(res['wait_s'])})")
    return 0


def own_reservation(a, hosts: list[dict], now: float, where: str) -> tuple[dict, dict] | None:
    """(host, reservation) for a job that names or needs a reservation: the one live, granted reservation its role owns on
    `hosts` (`--reservation` picks one of several). None with a JOB-REFUSED line when there is none."""
    import pool_reserve
    owner = f"{a.sid}/{a.slug}"
    owned = [(h, r) for h in hosts for r in h.get("reservations") or []
             if r.get("for") == owner and (r.get("state") or "held") == "held"
             and (not a.reservation or r.get("id") == a.reservation)]
    # a probe reads reservations as they stand, so one whose --until time has passed may not be swept yet (its host's
    # next `resources watch` sample ends it): never place new work in it, where it would be kept for that job
    ended = [r["id"] for _h, r in owned if pool_reserve.past_until(r, now)]
    owned = [(h, r) for h, r in owned if r["id"] not in ended]
    if not owned and ended:
        print(f"JOB-REFUSED: {owner}'s reservation {', '.join(ended)} reached its --until and is being released; "
              f"take a new one first: {config.cli()} pool reserve --host <host> "
              f"--resources gpu@<uuid>|gpus:N|cpu-heavy --for {owner} --until <ISO|job:{a.name}>")
        return None
    if not owned:
        mine = f" {a.reservation}" if a.reservation else ""
        waiting = [r["id"] for h in hosts for r in h.get("reservations") or []
                   if r.get("for") == owner and (r.get("state") or "held") != "held"
                   and (not a.reservation or r.get("id") == a.reservation)]
        if waiting:
            print(f"JOB-REFUSED: {owner}'s reservation {', '.join(waiting)} is still waiting for its grant (it holds "
                  f"nothing yet); run the job once `pool reserve` prints RESERVED")
            return None
        print(f"JOB-REFUSED: a research job runs only inside a reservation its role owns, and {owner} holds no "
              f"live reservation{mine} on {where}. Take one "
              f"first: {config.cli()} pool reserve --host <host> --resources gpu@<uuid>|gpus:N|cpu-heavy "
              f"--for {owner} --until <ISO|job:{a.name}>")
        return None
    if len(owned) > 1:
        print(f"JOB-REFUSED: {owner} owns several reservations ({', '.join(r['id'] for _h, r in owned)}); "
              f"name one with --reservation")
        return None
    return owned[0]


def check_reservation(a, host: str) -> dict | None:
    """The reservation a job without `--place` names, read on the host it starts on: the job starts only inside it, as a
    placed one does. The option was ignored there before (measured 2026-12-22: a launcher went on after its request had
    ended ungranted, and its job started on a card reserved by another role). None with a JOB-REFUSED line otherwise."""
    if host not in pool_names():
        print(f"JOB-REFUSED: --reservation {a.reservation}: {host} is not a pool host, so it holds no reservation")
        return None
    for _ in range(2):  # one lost ssh round trip must not refuse a job whose reservation stands
        got = gather(only=[host], cache_s=0)  # never the cached probe: the grant may be seconds old
        if not got[host].get("error"):
            break
    else:
        print(f"JOB-REFUSED: the reservations on {host} could not be read ({got[host]['error']}), so {a.reservation} "
              f"could not be checked; run the job again")
        return None
    now = time.time()
    own = own_reservation(a, capacities(got, now), now, f"{host}, where this job would start")
    return own[1] if own else None


def _run_research(a, cmd, unit, p, src, hosts, dem, now, home) -> int:
    """A research job runs only inside a reservation its role owns, on that reservation's host, with no
    lease of its own (the reservation holds it) and only the reservation's devices visible."""
    import jobs
    own = own_reservation(a, hosts, now, 'the pinned host' if a.place != 'auto' else 'any pool host')
    if own is None:
        return 3
    target, res = own
    if not target["fresh"]:
        print(f"JOB-REFUSED: the reservation's host {target['name']} is ineligible ({'; '.join(target['reasons'])})")
        return 3
    if int(dem.get("gpus") or 0) > len(res.get("devices") or []) or (dem.get("cpu_heavy") and not res.get("cpu")):
        print(f"JOB-REFUSED: reservation {res['id']} holds {len(res.get('devices') or [])} GPU(s)"
              f"{' and cpu-heavy' if res.get('cpu') else ''}; the job needs {a.needs}"
              f"{' and cpu-heavy' if dem.get('cpu_heavy') else ''}")
        return 3
    if target["name"] != home and src["block"]:
        print(f"JOB-REFUSED: the reservation is on {target['name']}, and {src['block']}")
        return 3
    reason = f"research reservation {res['id']}"
    # the reservation's GPUs are the job's own even under `--needs cpu`: the research no-swap default follows them
    a.no_swap, a.swap_reason = jobs.swap_choice(a, max(int(dem.get("gpus") or 0), len(res.get("devices") or [])))
    print(f"PLACEMENT {unit}: {target['name']} ({reason}) scope=reservation" + (f" sha={src['sha'][:12]}" if src["sha"] else ""))
    req = {"sid": a.sid, "slug": a.slug, "name": a.name, "cmd": list(cmd), "env": list(a.env or []),
           "memory_high": a.memory_high, "memory_max": a.memory_max, "job_slice": getattr(a, "job_slice", None),
           "no_swap": bool(getattr(a, "no_swap", False)), "swap_reason": getattr(a, "swap_reason", ""),
           "thread_mode": getattr(a, "thread_mode", ""), "critical": getattr(a, "critical", ""),
           "cwd": os.path.abspath(a.cwd or src["path"] or os.getcwd()), "repo_path": src["path"], "url": src["url"],
           "sha": src["sha"], "repo": src["identity"], "ci_env": a.ci_env, "demand": dem, "class": "research",
           "reservation": res, "stage_home": bool(a.ref and src["url"]), "alert": getattr(a, "alert", None) or {}}
    rc, info = launch(req, target, unit, p, home, a.dry_run)
    if rc != 0 or a.dry_run:
        return rc
    meta = jobs._meta_for(a, unit)
    decision = {"chosen": target["name"], "reason": reason, "considered": [{"host": target["name"], "eligible": True,
                "reasons": []}], "scope": info["scope"], "sha": src["sha"], "repo": src["identity"],
                "reservation": res["id"]}
    meta.update(cmd=list(cmd), wrapped_cmd=info["wrapped"], lease_granted=None, placement={
        "host": target["name"], "home": home, "reason": reason, "scope": info["scope"], "sha": src["sha"],
        "repo": src["identity"], "url": src["url"], "demand": dem, "prior_s": a.est * 60 if a.est else None,
        "priority": a.priority, "submit_ts": now, "submit_utc": utc(now), "moves": 0, "moved": [],
        "max_moves": 0, "reservation": res["id"], "marker": info["marker"], "claim": info["claim"],
        "out": info["out"], "worktree": info["worktree"], "mirror": info.get("mirror", ""), "decision": decision,
        "request": {k: req[k] for k in ("cmd", "env", "memory_high", "memory_max", "job_slice", "no_swap", "swap_reason",
                                         "thread_mode", "critical", "cwd", "repo_path", "url", "sha", "repo", "ci_env", "class", "stage_home",
                                         "alert")}})
    save_meta(a.sid, unit, meta)
    attach(target["name"], home, res["id"], unit)
    jobs._emit(a.sid, a.slug, "placed", f"{unit} on {target['name']} ({reason})", {"placement": decision})
    print(f"JOB-PLACED {unit} on {target['name']} ({reason})")
    return 0


def attach(host: str, home: str, rid: str, unit: str) -> None:
    """Record the job in its reservation on the reservation's host, so the reservation is kept while the job runs
    (pool_reserve.expire). Best effort: a reservation `--until job:<this job>` is kept by its name anyway."""
    import pool_reserve
    try:
        if host == home:
            ok = pool_reserve.attach(rid, unit) is not None
        else:
            rc, rec, _err = pool_reserve._remote(host, ["pool", "attach", rid, unit], 60)
            ok = rc == 0 and bool(rec) and not rec.get("error")
    except Exception:  # noqa: BLE001 - never fails a placement that already started
        ok = False
    if not ok:
        print(f"(could not record {unit} in reservation {rid} on {host}; it is kept for the job only through its "
              f"--until job:<name>)", file=sys.stderr)


# ---- supervision (job wait) -------------------------------------------------------------------------

def _supervisor(a, unit: str) -> bool:
    """One `job wait` per job supervises (records the grant, moves the job); re-armed copies only wait."""
    if getattr(a, "_pool_lock", None) is not None:
        return True
    import jobs
    path = os.path.join(jobs.paths(a.sid, unit)["sdir"], f"{unit}.supervisor.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    a._pool_lock = fh
    return True


def supervise(a, unit: str, meta: dict, granted: str) -> str | None:
    """A placed job's poll while its unit is active: record `lease_granted` from the grant marker, and
    under features.placement re-plan the still-queued job on an interval and move it on transfer advice.
    "moved" when it moved."""
    import jobs
    if not _supervisor(a, unit):
        return None
    if granted and not meta.get("lease_granted"):
        meta["lease_granted"] = granted.strip()
        save_meta(a.sid, unit, meta)
        where = meta.get("host") or config.server()
        print(f"{jobs.now_iso()} JOB-LEASE-GRANTED {unit} on {where} lease_granted={meta['lease_granted']}")
        jobs._emit(a.sid, a.slug or meta.get("slug") or "?", "lease-granted", f"{unit} on {where} at {meta['lease_granted']}")
        return None
    if meta.get("lease_granted") or granted:
        return None
    if not hasattr(a, "_pool_feature"):
        a._pool_feature = _spec_feature(a.sid)
    f = a._pool_feature
    if not f["enabled"]:
        return None
    pl = meta["placement"]
    if pl.get("reservation"):
        return None  # research work runs where its reservation is; it never moves
    now = time.time()
    last = max(float(getattr(a, "_pool_last_plan", 0) or 0), float(pl.get("last_move_ts") or pl.get("submit_ts") or 0))
    if now - last < float(f["interval_s"]):
        return None
    a._pool_last_plan = now
    probes = gather()
    hosts = capacities(probes, time.time(), f["max_age_s"])
    others = local_jobs(skip=unit)
    mine = planner_job(meta, "queued")
    p = pool.plan(hosts, [mine] + [j for j in others if j["state"] == "queued"], time.time(), estimator(probes), f,
                  known=[j for j in others if j["state"] != "queued"])
    res = p["jobs"].get(unit) or {}
    adv = res.get("transfer")
    if not adv:
        return None
    target = next((h for h in hosts if h["name"] == adv["to"]), None)
    return "moved" if target is not None and transfer(a, unit, meta, adv, target, _considered(res, now)) else None


def orphan_text(o: dict) -> str:
    """A provider's orphan verdict in one line: `{"reason", "since", "action"}` (each optional)."""
    return "; ".join(str(x) for x in (o.get("reason") or "owner gone", f"since {o['since']}" if o.get("since") else "",
                                      o.get("action") or "") if x)


def _job_log(sid: str, meta: dict, unit: str) -> str:
    import jobs
    return jobs.remote_paths(unit)["log"] if meta.get("host") else jobs.paths(sid, unit)["log"]


def unit_probe(sid: str, meta: dict, unit: str) -> dict:
    """A job's unit where it runs, in one call (one ssh for a remote job): {"active", "cpu_ns", "pids", "log_bytes"},
    {} when unreadable. `cpu_ns` is systemd's CPU accounting over the unit's whole process tree."""
    import jobs
    u = shlex.quote(f"{unit}.service")
    log = _job_log(sid, meta, unit)
    lg = log if log.startswith("~/") else shlex.quote(log)  # a remote log under ~ is expanded by its shell
    script = (f"systemctl --user show {u} -p ActiveState -p CPUUsageNSec; "
              f"cg=$(systemctl --user show {u} -p ControlGroup --value); "
              f"echo PIDS=$(cat /sys/fs/cgroup$cg/cgroup.procs 2>/dev/null | tr '\\n' ' '); "
              f"echo LOG=$(stat -c %s {lg} 2>/dev/null)")
    try:
        r = (jobs._ssh(meta["host"], script, timeout=30) if meta.get("host") else
             subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30))
    except (OSError, subprocess.SubprocessError):
        return {}
    kv = dict(line.partition("=")[::2] for line in (r.stdout or "").splitlines() if "=" in line)
    if "ActiveState" not in kv:
        return {}
    cpu, size = kv.get("CPUUsageNSec", ""), kv.get("LOG", "")
    return {"active": kv["ActiveState"] == "active", "cpu_ns": int(cpu) if cpu.isdigit() else None,
            "pids": [int(x) for x in kv.get("PIDS", "").split() if x.isdigit()],
            "log_bytes": int(size) if size.isdigit() else None}


def lease_since(meta: dict, granted: str, pids: list[int]) -> str:
    """When the job got its lease, "" for a job that holds none. A placed job records its grant; any other job holds a
    lease when a process of its unit is a holder in the lease provider's status, whose `since` is the grant."""
    if meta.get("placement"):
        return meta.get("lease_granted") or (granted or "").strip()
    if not pids:
        return ""
    if meta.get("host"):
        lease = (remote_probe(meta["host"]) or {}).get("lease") or {}
    else:
        import resource_usage
        lease = resource_usage.lease_observation(config.lease_cmd())
    mine = [str(r["since"]) for r in lease.get("leases") or []
            if isinstance(r, dict) and r.get("held") and r.get("pid") in pids and r.get("since")]
    return min(mine, key=lambda s: pool._epoch(s) or 0) if mine else ""


def stalled(samples: list, now: float, window_s: float, idle_cpu_s: float) -> bool:
    """No progress over the last `window_s`: since the newest sample at least that old, the unit used under `idle_cpu_s`
    of CPU and its log did not grow. False until such a sample exists or when CPU was not readable."""
    old = [s for s in samples if now - s[0] >= window_s]
    if not old:
        return False
    _t0, cpu0, log0 = old[-1]
    _t1, cpu1, log1 = samples[-1]
    if cpu0 is None or cpu1 is None:
        return False
    return (cpu1 - cpu0) / 1e9 < idle_cpu_s and (log0 is None or log1 is None or log1 <= log0)


def _log_tail(sid: str, meta: dict, unit: str, n: int = 12) -> str:
    import jobs
    try:
        if meta.get("host"):
            return (jobs._ssh(meta["host"], f"tail -n {n} {_job_log(sid, meta, unit)}", timeout=30).stdout or "").strip()
        with open(_job_log(sid, meta, unit), "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4096))
            return b"\n".join(fh.read().splitlines()[-n:]).decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _tell_role(sid: str, slug: str, text: str, wake: bool = False) -> None:
    """A ledger `health` msg to the job's role and, with `wake`, a health wake."""
    try:
        from ledger import Ledger, SYSTEM_WRITER
        from roles import ShoalSpec, find_spec, is_local
        import health
        spec = ShoalSpec.load(find_spec(sid, ""))
        if spec.role(slug) is None:
            return
        far = not is_local(spec.role(slug), spec)  # its own host's watcher wakes it, on the message's word
        Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "msg", to=slug, kind="health", text=text[:900],
                                                      wake=(True if wake and far else None))
        if wake and not far:
            health.request_wake(spec, slug, text[:400], "job-stopped")
    except Exception as exc:  # noqa: BLE001 - a message that cannot be delivered never stops the waiter
        print(f"(job message not delivered: {str(exc)[:160]})")


def _save(a, unit: str, meta: dict) -> None:
    try:
        save_meta(a.sid, unit, meta)
    except OSError:
        pass


def unleased_cpu_start(a, unit: str, meta: dict, st: dict, now: float, f: dict) -> str:
    """The start of a job that holds no lease yet does CPU work: "" while it uses under `ci_unleased_cores` (2) cores
    over `ci_unleased_min` (10) minutes, its unit's start once it does. Such a job slows every job on its host as a
    leased suite would, so it gets the CI budget from its start, and its role is told once to run CPU suites on the
    pool's lease (`--cpu-light --place auto`). Measured 2026-11-19: it-mvp-builder's full CPU suite ran 2 h 20 min
    unleased on a host at load 23.8 of 24 cores (about 50 min elsewhere), with no budget and no lease accounting.
    A watcher of hosted CI uses next to no CPU and stays exempt."""
    run = meta.get("started_utc")
    if (meta.get("unleased_cpu") or {}).get("run") == run:
        return run
    win = float(f.get("ci_unleased_min", 10.0)) * 60
    cpu = [s for s in meta.get("cpu_samples") or [] if s and now - s[0] <= win + 600]
    if st.get("cpu_ns") is not None:
        cpu.append([now, st["cpu_ns"]])
    meta["cpu_samples"] = cpu
    old = [s for s in cpu if now - s[0] >= win]
    if not old or not cpu or old[-1][1] is None:
        _save(a, unit, meta)
        return ""
    cores = (cpu[-1][1] - old[-1][1]) / 1e9 / max(1.0, now - old[-1][0])
    if cores < float(f.get("ci_unleased_cores", 2.0)):
        _save(a, unit, meta)
        return ""
    meta["unleased_cpu"] = {"run": run, "cores": round(cores, 1)}
    _save(a, unit, meta)
    import jobs
    slug = meta.get("slug") or a.slug or "?"
    where = f" on {meta['host']}" if meta.get("host") else ""
    text = (f"job {meta.get('name') or unit} ({unit}{where}) does CPU work ({cores:.1f} cores over {win / 60:.0f} min) "
            f"without a lease, so it slows every job on its host unaccounted. It now counts against the CI budget from "
            f"its start ({run}). Start CPU suites on the pool's lease: shoal job run --cpu-light --place auto --repo "
            f"<checkout> [--ci-env NAME], so the host that finishes first runs them.")
    print(f"{jobs.now_iso()} JOB-UNLEASED-CPU {unit}: {cores:.1f} cores")
    jobs._emit(a.sid, slug, "unleased-cpu", text[:200], {"cores": round(cores, 1)})
    _tell_role(a.sid, slug, text)
    return run


def budget_check(a, unit: str, meta: dict, granted: str) -> None:
    """The CI runtime budget (`features.placement.ci_budget_min`, default 90 min) of a `ci` job that holds a lease,
    counted from its grant, or that does sustained CPU work without one (`unleased_cpu_start`), counted from its start.
    A job holding no lease and using next to no CPU (a watcher of hosted CI) has no budget. Past the budget the job's
    progress is read from its unit (CPU and log growth):
    - progressing: one `overrun` event and one message to its role, no page;
    - no progress for `ci_stall_min` (20) minutes, or still running at `ci_cap_x` (2) times the budget: the unit is
      stopped, which frees its lease for the queue, and its role is woken with the reason and the log's tail
      (`overrun-stopped`). The maintainer is paged only when the stop fails.
    `ci_autostop: false` keeps one message and never stops. Read at most once a minute."""
    import jobs
    run = meta.get("started_utc")
    if str(meta.get("class") or "ci") != "ci" or (meta.get("overrun_stop") or {}).get("run") == run:
        return
    now = time.time()
    if now - float(getattr(a, "_budget_last", 0) or 0) < 60:
        return
    a._budget_last = now
    if not hasattr(a, "_pool_feature"):
        a._pool_feature = _spec_feature(a.sid)
    f = a._pool_feature
    budget = float(f.get("ci_budget_min") or 0)
    if not budget:
        return
    if meta.get("placement") and not (meta.get("lease_granted") or (granted or "").strip()):
        return  # still queued for its lease: the budget has not started
    window = float(f.get("ci_stall_min", 20.0)) * 60
    st = unit_probe(a.sid, meta, unit)
    if not st.get("active"):
        return
    start = lease_since(meta, granted, st.get("pids") or [])
    if start and not meta.get("placement") and not meta.get("lease_granted"):
        meta["lease_granted"] = start  # an unplaced job's grant, so ci-wait counts its lease wait too
        _save(a, unit, meta)
    start = start or unleased_cpu_start(a, unit, meta, st, now, f)
    t0 = pool._epoch(start) if start else None
    if t0 is None:
        return  # holds no lease and does no sustained CPU work: a watcher, nothing waits behind it
    elapsed = now - t0
    if elapsed < budget * 60 - window:
        return
    # progress samples from a window before the budget, so a stall is known at the budget
    prog = [s for s in meta.get("progress") or [] if s and s[0] >= t0 and now - s[0] <= window + 900]
    prog.append([now, st.get("cpu_ns"), st.get("log_bytes")])
    meta["progress"] = prog
    if elapsed < budget * 60:
        _save(a, unit, meta)
        return
    slug = meta.get("slug") or a.slug or "?"
    where = f" on {meta['host']}" if meta.get("host") else ""
    name = meta.get("name") or unit
    cap_x = float(f.get("ci_cap_x", 2.0))
    idle_s = float(f.get("ci_idle_cpu_s", 30.0))
    autostop = bool(f.get("ci_autostop", True))
    reason = ""
    if stalled(prog, now, window, idle_s):
        reason = f"no progress for {window / 60:.0f} min (under {idle_s:g} s of CPU, log unchanged)"
    elif elapsed >= cap_x * budget * 60:
        reason = f"still running at {elapsed / 60:.0f} min, {cap_x:g}x its {budget:g} min budget"
    if reason and autostop:
        _stop(meta, unit)
        alive = unit_probe(a.sid, meta, unit).get("active")
        meta["overrun_stop"] = {"run": run, "ts": jobs.now_iso(), "reason": reason, "stopped": not alive}
        _save(a, unit, meta)
        tail = _log_tail(a.sid, meta, unit)
        text = (f"job {name} ({unit}{where}) was STOPPED: {reason}, {elapsed / 60:.0f} min after its budget started at "
                f"{start}. " + ("It held no lease: re-run CPU suites with --cpu-light --place auto. "
                                 if meta.get("unleased_cpu") else "Its lease is free for the queue. ") +
                f"Re-run it, split it, or run it as --class research if it is long by nature." + (f" Log tail:\n{tail}" if tail else ""))
        print(f"{jobs.now_iso()} JOB-OVERRUN-STOPPED {unit}: {reason}")
        jobs._emit(a.sid, slug, "overrun-stopped", text[:200], {"budget_min": budget, "since": start, "reason": reason})
        if alive:
            try:
                import health
                from roles import ShoalSpec, find_spec
                health.page_operator(ShoalSpec.load(find_spec(a.sid, "")), f"job {name} ({unit}{where}) could not be "
                                 f"stopped ({reason}) and still holds its lease", {})
            except Exception as exc:  # noqa: BLE001 - a page that cannot be delivered never stops the waiter
                print(f"(stop-failed page not delivered: {str(exc)[:160]})")
        _tell_role(a.sid, slug, text, wake=True)
        return
    if meta.get("overrun_paged") == run:
        _save(a, unit, meta)
        return
    meta["overrun_paged"] = run
    _save(a, unit, meta)
    text = (f"job {name} ({unit}{where}) is past its CI budget: {elapsed / 60:.0f} min since its budget started at {start} "
            f"> {budget:g} min, still progressing. " +
            (f"It is stopped after {window / 60:.0f} min without progress or at {cap_x * budget:g} min: split it, or run "
             f"it as --class research." if autostop else "It keeps running (ci_autostop is off)."))
    print(f"{jobs.now_iso()} JOB-OVERRUN {unit}: {text}")
    jobs._emit(a.sid, slug, "overrun", text[:200], {"budget_min": budget, "since": start})
    _tell_role(a.sid, slug, text)


def _claim(meta: dict) -> bool:
    """Take the job's start claim where it waits: success means its command can never start there."""
    import jobs
    claim = (meta.get("placement") or {}).get("claim") or ""
    if not claim:
        return False
    if meta.get("host"):
        try:
            return jobs._ssh(meta["host"], f"mkdir {shlex.quote(claim)}", timeout=30).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    try:
        os.mkdir(claim)
        return True
    except OSError:
        return False


def _stop(meta: dict, unit: str) -> None:
    """Stop the unit: TERM reaches its waiting lease request, which removes its queue ticket."""
    import jobs
    if meta.get("host"):
        try:
            jobs._ssh(meta["host"], f"systemctl --user stop {shlex.quote(unit)}.service", timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        jobs._systemctl("stop", f"{unit}.service")


def transfer(a, unit: str, meta: dict, adv: dict, target: dict, considered: list[dict]) -> bool:
    """Move a queued placed job to `target`: claim its start where it waits (so it can never start
    there), stop that unit, restage and resubmit on the target with the original submit time kept."""
    import jobs
    pl = meta["placement"]
    src = pl["host"]
    if not _claim(meta):
        print(f"{jobs.now_iso()} JOB-MOVE-SKIPPED {unit}: its lease was granted on {src} (a running job never moves)")
        return False
    pl["moving"] = {"ts": time.time(), "to": target["name"]}
    save_meta(a.sid, unit, meta)
    _stop(meta, unit)
    req = dict(pl.get("request") or {}, sid=a.sid, slug=meta.get("slug") or a.slug, name=meta.get("name") or a.name,
               demand=pl.get("demand") or pool.demand())
    p = jobs.paths(a.sid, unit)
    home = pl.get("home") or config.server()
    rc, info = launch(req, target, unit, p, home)
    moved_to = target["name"]
    if rc != 0:
        print(f"{jobs.now_iso()} JOB-MOVE-FAILED {unit} -> {target['name']} rc={rc}; resubmitting on {src}")
        probes = gather(only=[src])
        back = next((h for h in capacities(probes, time.time(), 3600) if h["name"] == src), None)
        rc, info = launch(req, back, unit, p, home) if back is not None else (2, {})
        moved_to = src
        if rc != 0:
            pl.pop("moving", None)
            save_meta(a.sid, unit, meta)
            print(f"{jobs.now_iso()} JOB-MOVE-FAILED {unit}: resubmission on {src} failed too")
            return True  # the waiter re-reads the meta and reports the unit's real state
    new = jobs._meta_for(a, unit)
    rel = lambda t: round(t - time.time()) if t != float("inf") else None  # noqa: E731
    rec = {"from": src, "to": moved_to, "ts_utc": utc(), "from_start_in_s": rel(adv["from_start"]),
           "to_start_in_s": rel(adv["to_start"]), "reason": adv.get("reason"), "considered": considered}
    pl = dict(pl, host=moved_to, moves=int(pl.get("moves") or 0) + (moved_to != src), last_move_ts=time.time(),
              moved=list(pl.get("moved") or []) + [rec], marker=info.get("marker", pl.get("marker")),
              claim=info.get("claim", pl.get("claim")), out=info.get("out", pl.get("out")),
              worktree=info.get("worktree", pl.get("worktree")), mirror=info.get("mirror", ""),
              scope=info.get("scope", pl.get("scope")))
    pl.pop("moving", None)
    new.update(cmd=list(req.get("cmd") or new.get("cmd") or []), wrapped_cmd=info.get("wrapped"),
               lease_granted=None, placement=pl)
    save_meta(a.sid, unit, new)
    if moved_to != src:
        jobs._emit(a.sid, req["slug"] or "?", "moved", f"{unit} {src} -> {moved_to} (start "
                   f"{_fmt_in(rec['from_start_in_s'])} -> {_fmt_in(rec['to_start_in_s'])})", {"placement": rec})
        print(f"{jobs.now_iso()} JOB-MOVED {unit} {src} -> {moved_to} (predicted start "
              f"{_fmt_in(rec['from_start_in_s'])} -> {_fmt_in(rec['to_start_in_s'])}; move {pl['moves']})")
    return True


def copy_back(host: str, remote_out: str, local_out: str) -> str:
    """Copy a remote job's SHOAL_JOB_OUT into this host's job dir; returns what was done."""
    import jobs
    try:
        r = subprocess.run(jobs._ssh_argv(host) + [f"cd {shlex.quote(remote_out)} 2>/dev/null && tar -cf - ."],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=600, env=config.tool_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"outputs not copied ({exc})"
    if r.returncode != 0 or not r.stdout:
        return "no outputs"
    os.makedirs(local_out, exist_ok=True)
    x = subprocess.run(["tar", "-C", local_out, "-xf", "-"], input=r.stdout, capture_output=True, timeout=600)
    return f"outputs copied to {local_out}" if x.returncode == 0 else f"outputs not copied ({x.stderr[-200:]!r})"


def on_verdict(a, unit: str, meta: dict, rc, granted: str, end_ts) -> None:
    """At a placed job's verdict: record the grant (a short job may finish between polls), copy a remote
    job's outputs back, learn its duration, and drop a successful run's staged worktree."""
    import jobs
    pl = meta["placement"]
    if granted and not meta.get("lease_granted"):
        meta["lease_granted"] = granted.strip()
    if meta.get("lease_granted"):
        print(f"--- lease_granted={meta['lease_granted']}")
    if meta.get("host"):
        local_out = jobs.paths(a.sid, unit)["out"]
        print(f"--- {copy_back(meta['host'], pl.get('out') or jobs.remote_paths(unit)['out'], local_out)}")
    if rc == 0 and pl.get("worktree") and pl.get("mirror"):
        rm = f"git -C {shlex.quote(pl['mirror'])} worktree remove --force {shlex.quote(pl['worktree'])}"
        try:  # a failed run keeps its worktree for inspection
            if meta.get("host"):
                jobs._ssh(meta["host"], rm, timeout=60)
            else:
                subprocess.run(["/bin/bash", "-c", rm], capture_output=True, timeout=60, env=config.tool_env())
        except (OSError, subprocess.TimeoutExpired):
            pass
    if rc is not None:
        record_history(meta, rc, end_ts)
    save_meta(a.sid, unit, meta)


# ---- pool status / plan -----------------------------------------------------------------------------

def snapshot(sid: str = "") -> dict:
    now = time.time()
    probes = gather()
    f = pool.feature(None)
    hosts = capacities(probes, time.time(), f["max_age_s"])
    js = local_jobs(sid)
    p = pool.plan(hosts, [j for j in js if j["state"] == "queued"], time.time(), estimator(probes), f,
                  known=[j for j in js if j["state"] != "queued"])
    return {"now": now, "probes": probes, "hosts": hosts, "plan": p}


def _gib(v) -> str:
    return f"{v:.0f} GiB" if isinstance(v, (int, float)) else "?"


def _slice_text(h: dict) -> str:
    """The host's job slice beside its memory: `jobs slice 4.2 GiB headroom (13.8 of 18.0 GiB)`, `unlimited` or `?`."""
    if h.get("slice_headroom_gib") is not None:
        return (f"jobs slice {max(h['slice_headroom_gib'], 0):.1f} GiB headroom ({h['slice_current_gib']:.1f} of "
                f"{h['slice_high_gib']:.1f} GiB)")
    if h.get("slice_current_gib") is not None:
        return f"jobs slice unlimited ({h['slice_current_gib']:.1f} GiB in use)"
    return "jobs slice ?"


def cmd_probe(a) -> int:
    print(json.dumps(probe(expire=bool(getattr(a, "expire", False))), indent=None if a.json else 1))
    return 0


def sweep_here(now: float | None = None) -> tuple[list[dict], str]:
    """(the reservations this host's sweep ended, the error that stopped it or ""): the explicit sweep `pool status`
    and `pool expire` run before they read. A host that opted out of the pool keeps no reservations to sweep."""
    if not config.pool_member():
        return [], ""
    try:
        import pool_reserve
        return pool_reserve.expire(now), ""
    except Exception as exc:  # noqa: BLE001 - the status is still shown, with the reservations as they stand
        return [], str(exc)[:200]


def cmd_expire(a) -> int:
    gone, err = sweep_here()
    if a.json:
        print(json.dumps({"host": config.server(), "ended": [{"id": r.get("id"), "for": r.get("for"),
                                                              "why": r.get("released")} for r in gone],
                          **({"error": err} if err else {})}))
        return 1 if err else 0
    for r in gone:
        print(f"ended {r.get('id')} for {r.get('for')}: {r.get('released')}")
    if err:
        print(f"ERROR: the sweep stopped: {err}")
        return 1
    if not gone:
        print(f"{config.server()}: no reservation was due to end")
    return 0


def cmd_status(a) -> int:
    # this host's sweep first, so its reservations show as they are after expiry; a peer's are read as its own
    # `resources watch` sample last swept them (within its --interval, 15 s)
    _gone, err = sweep_here()
    if err:
        print(f"(the reservation sweep here stopped: {err}; reservations shown as recorded)", file=sys.stderr)
    s = snapshot(getattr(a, "sid", "") or "")
    home = config.server()
    if a.json:
        out = {"now_utc": utc(s["now"]), "home": home, "hosts": []}
        for h in s["hosts"]:
            v = s["plan"]["hosts"].get(h["name"]) or {}
            out["hosts"].append({k: h[k] for k in ("name", "fresh", "reasons", "lease_ok", "cores", "mem_avail_gib",
                                                   "slice_high_gib", "slice_current_gib", "slice_headroom_gib",
                                                   "slice_control_dropins",
                                                   "gpus", "envs", "worktree_root", "reservations",
                                                   "agent_rotation")}
                                | {"holders": v.get("holders", []), "queue": v.get("queue", []),
                                   "drain_in_s": round(v["drain"] - s["now"]) if v.get("drain") else None})
        print(json.dumps(out, indent=1, default=str))
        return 0
    print(f"pool: {len(s['hosts'])} host(s), home {home}, {utc(s['now'])}")
    if outside_pool():
        print(f"outside the pool (pool = false): {', '.join(outside_pool())}")
    for h in s["hosts"]:
        v = s["plan"]["hosts"].get(h["name"]) or {}
        tag = " (home)" if h["name"] == home else ""
        if not h["fresh"]:
            print(f"{h['name']}{tag}: INELIGIBLE ({'; '.join(h['reasons'])})")
            continue
        print(f"{h['name']}{tag}: cores {h['cores']}  memory {_gib(h['mem_avail_gib'])} available  "
              f"{_slice_text(h)}  lease {'ok' if h['lease_ok'] else 'unknown'}  predicted drain {_fmt_in((v.get('drain') or s['now']) - s['now'])}")
        for x in h.get("slice_control_dropins") or []:
            print(f"  WARNING jobs slice limit set by a persistent set-property drop-in, which outranks the slice file "
                  f"and every --runtime change: {x} (change it with `systemctl --user set-property shoal-jobs.slice "
                  f"...` without --runtime, or remove it and daemon-reload)")
        for g in h["gpus"]:
            print(f"  gpu {g['uuid']} {g['vendor']} {_gib(g['vram_gib'])} {g.get('arch') or ''}".rstrip())
        if h["envs"]:
            print(f"  ci envs: {', '.join(sorted(h['envs']))}")
        # held first, then the waiting requests in line (`position`, 1 is next: `pool move` reorders them)
        for r in sorted(h.get("reservations") or [], key=lambda r: ((r.get("state") or "held") != "held",
                                                                    r.get("position") or 1e9)):
            if (r.get("state") or "held") != "held":
                pos = f"{r['position']}. " if r.get("position") else ""
                mv = r.get("moved") or {}
                print(f"  waiting {pos}{r.get('id')} for {r.get('for')}: {r.get('want')} until {r.get('until')}, since "
                      f"{r.get('waiting_since') or '?'}, holding nothing ({r.get('waiting') or r.get('state')})"
                      + (f"; moved {mv.get('how')} by {mv.get('by')} at {mv.get('utc')}" if mv else "")
                      + f"; cancel with `pool release {r.get('id')} --host {h['name']}`")
                continue
            devs = ", ".join(d.get("uuid", "?") for d in r.get("devices") or []) or "no GPU"
            kept = r.get("kept") or {}
            ext = r.get("extended") or {}
            print(f"  reserved {r.get('id')} for {r.get('for')}: {devs}{' + cpu-heavy' if r.get('cpu') else ''} "
                  f"until {r.get('until')} (out of the CI pool)"
                  + (f"; extended by {ext.get('by')} at {ext.get('utc')}, was {ext.get('was')}" if ext else "")
                  + (f"; {kept.get('why')}, kept while {', '.join(kept.get('jobs') or [])} runs" if kept else ""))
        import agent_rotation
        rot = h.get("agent_rotation") or {}
        if agent_rotation.describe(rot):
            print(f"  {agent_rotation.describe(rot)}")
        for b, v in sorted((rot.get("builds") or {}).items()):
            print(f"  az-build:{b} {v.get('step')}: {v.get('why')}")
        for x in v.get("holders", []):
            print(f"  holder {x['name']} [{','.join(x['keys'])}] {'external ' if x['external'] else ''}"
                  f"elapsed {_fmt_in(x['elapsed_s'])} remaining {_fmt_in(x['remaining_s'])} ({x['est_source']})"
                  + (f"  ORPHAN: {orphan_text(x['orphan'])}" if x.get("orphan") else ""))
        for q in v.get("queue", []):
            print(f"  queued {q.get('ticket') or '-'} {q['name']} gpu={q['gpu']} cpu-heavy={'yes' if q['cpu'] else 'no'} "
                  f"start {_fmt_in(q['start'] - s['now'])} finish {_fmt_in(q['finish'] - s['now'])}")
    return 0


def cmd_plan(a) -> int:
    s = snapshot(getattr(a, "sid", "") or "")
    p = s["plan"]
    f = _spec_feature(a.sid) if getattr(a, "sid", "") else None
    if a.json:
        print(json.dumps({"now_utc": utc(s["now"]), "objective_s": round(p["objective_s"]),
                          "transfers": p["transfers"], "jobs": p["jobs"],
                          "transfers_enabled": bool(f and f["enabled"])}, indent=1, default=str))
        return 0
    print(f"plan over {len(p['jobs'])} queued placed job(s) on {config.server()}: predicted wait sum "
          f"{_fmt_in(p['objective_s'])}")
    for jid, r in sorted(p["jobs"].items()):
        if r.get("transfer"):
            t = r["transfer"]
            print(f"  MOVE {jid}: {t['from']} -> {t['to']} (start {_fmt_in(t['from_start'] - s['now'])} -> "
                  f"{_fmt_in(t['to_start'] - s['now'])})")
        else:
            print(f"  stay {jid}: {r['host'] or '?'} ({r['reason']}; start {_fmt_in(r['wait_s'])})")
    state = ("on: each job's `job wait` makes its own move" if f and f["enabled"] else
             "off (features.placement): nothing moves" if f else "per shoal (pass --shoal to check features.placement)")
    print(f"transfers: {state}. `pool plan` never moves a job itself.")
    return 0


def add_parsers(sub) -> None:
    p = sub.add_parser("pool", help="CI pool placement: probe hosts, show capacity and queues, plan transfers")
    ps = p.add_subparsers(dest="pool_cmd", required=True)
    q = ps.add_parser("probe", help="describe this host as a pool member (JSON)")
    q.add_argument("--json", action="store_true", help="compact JSON (the output is JSON either way)")
    q.add_argument("--expire", action="store_true", help="sweep this host's reservations first (a probe only reads "
                                                         "them; the `resources watch` sample sweeps)")
    q.set_defaults(func=cmd_probe)
    q = ps.add_parser("expire", help="sweep this host's research reservations now: end those past --until or whose "
                                     "holder died (the `resources watch` sample does this every sample)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_expire)
    q = ps.add_parser("status", help="per host: capacity, holders, queue, predicted drain")
    config.add_id_arg(q, default="", help="only this shoal's placed jobs in the plan")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_status)
    import pool_reserve
    pool_reserve.add_parsers(ps)
    q = ps.add_parser("plan", help="the plan over this host's queued placed jobs and the transfers it advises")
    config.add_id_arg(q, default="", help="only this shoal's placed jobs (and its features.placement state)")
    q.add_argument("--dry-run", action="store_true", help="accepted for symmetry: `pool plan` never moves a job")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_plan)
