#!/usr/bin/env python3
"""The RUNNING block of a start doc (docs/start-doc.md, "The RUNNING block"): what runs for a role now, regenerated from
shoal's own records, so dead pids and finished jobs never accumulate in the doc.

    shoal doc-check <doc> --shoal <id> --slug <role> --refresh-running [--create-running]

The block sits between two marker lines and shoal rewrites only what is between them:

    <!-- shoal:running begin -->
    _Generated from shoal's records by `shoal doc-check --refresh-running` at <UTC>; ..._

    - ledger watcher: running, pid <n> (armed <UTC>)
    - `job:<name>` on <host>: running since <UTC> :: <command>
    - ended jobs (not running): <n>; newest `<name>` exit <rc> at <UTC>
    - reservation <id> on <host>: held, 2 GPUs, until job:<name>
    <!-- shoal:running end -->

Its sources: the role's job metas (`jobs.paths(sid, unit)["sdir"]`), each job's state from its unit on this host or,
for a job placed on another host, `jobs.remote_state_cached` with a few seconds' timeout (in parallel; an unreachable
host is named in the block, the job's state left unknown); the role's ledger watcher sidecar and whether its pid is a
live watcher (`health.watcher_alive`); and the role's pool reservations (`pool_reserve.report()` here, each other pool
host's `pool probe` with the same short timeout). A doc without the markers is left alone unless `--create-running`
asks for the block: under an existing `## ...Running...` heading, else as a new `## Running` section before the first
`##` section. Reads only shoal's records and the doc; writes only the doc (atomically, its line endings kept).
"""
from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import startdoc  # noqa: E402

REMOTE_TIMEOUT_S = 5.0  # one remote read (a job's state, a host's reservations) waits at most this long
ACTIVE = ("active", "activating", "deactivating", "reloading")
NEWEST_ENDED = 3        # the ended jobs the block names; the rest are a count


def _utc(ts: float | None) -> str:
    if not ts:
        return "?"
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def role_metas(sid: str, slug: str) -> list[dict]:
    """The role's recorded jobs (their metas), oldest file name first."""
    import jobs
    sdir = jobs.paths(sid, "x")["sdir"]
    out = []
    try:
        names = sorted(f for f in os.listdir(sdir) if f.endswith(".json"))
    except OSError:
        return []
    for f in names:
        try:
            with open(os.path.join(sdir, f)) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(m, dict) and m.get("slug") == slug and m.get("unit"):
            out.append(m)
    return out


def _local_state(sid: str, m: dict) -> dict:
    """{state, rc, ended_ts} of a job whose unit runs on this host: its unit, else the rc file it left."""
    import jobs
    unit = m["unit"]
    try:
        st = jobs.unit_state(unit)
    except Exception:  # noqa: BLE001 - no systemctl here: the rc file still tells an ended job
        st = {}
    if st.get("ActiveState") in ACTIVE:
        return {"state": "running"}
    p = jobs.host_paths(unit, jobs.paths(sid, unit))
    rc_path = m.get("rc_file") if m.get("rc_file") and os.path.exists(m.get("rc_file")) else p["rc"]
    try:
        with open(rc_path) as fh:
            rc = fh.read().strip() or "?"
        return {"state": "ended", "rc": rc, "ended_ts": os.path.getmtime(rc_path)}
    except OSError:
        pass
    if not st:
        return {"state": "unknown", "why": "its unit could not be read here"}
    return {"state": "gone", "why": f"unit {st.get('ActiveState') or st.get('LoadState') or '?'}, no exit code recorded"}


def _remote_state(host: str, unit: str, timeout: float) -> dict:
    """{state, rc, ended_ts} of a job whose unit runs on `host`, from the cached remote read."""
    import jobs
    st = jobs.remote_state_cached(host, unit, timeout=timeout)
    if not st:
        return {"state": "unreachable", "why": f"{host} did not answer within {timeout:g} s"}
    if st.get("ActiveState") in ACTIVE:
        return {"state": "running"}
    if st.get("rc"):
        mt = st.get("rc_mtime") or ""
        return {"state": "ended", "rc": st["rc"], "ended_ts": float(mt) if mt.isdigit() else None}
    return {"state": "gone", "why": f"unit {st.get('ActiveState') or st.get('LoadState') or '?'} on {host}, no exit code"}


def job_states(sid: str, slug: str, timeout: float = REMOTE_TIMEOUT_S) -> list[dict]:
    """Each of the role's jobs with its host and state ({name, unit, host, started, cmd, state, rc, ended_ts, why}).
    Remote reads run in parallel, each bounded by `timeout`; one host that does not answer is asked once."""
    import jobs
    rows = []
    for m in role_metas(sid, slug):
        rows.append({"name": str(m.get("name") or m["unit"]), "unit": m["unit"], "host": jobs.job_host(sid, m["unit"]),
                     "started": str(m.get("started_utc") or ""), "cmd": " ".join(map(str, m.get("cmd") or [])),
                     "meta": m})
    remote = [r for r in rows if r["host"]]
    for r in rows:
        if not r["host"]:
            r.update(_local_state(sid, r["meta"]))
    if remote:
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(remote)))
        try:
            futs = {ex.submit(_remote_state, r["host"], r["unit"], timeout): r for r in remote}
            done, _ = concurrent.futures.wait(futs, timeout=timeout * (1 + len(remote) // 8) + 2)
            for f, r in futs.items():
                try:
                    r.update(f.result() if f in done else {"state": "unreachable",
                                                           "why": f"{r['host']} did not answer in time"})
                except Exception as exc:  # noqa: BLE001 - one bad read never fails the block
                    r.update(state="unknown", why=str(exc)[:120])
        finally:
            ex.shutdown(wait=False)
    for r in rows:
        r.pop("meta", None)
    return rows


def watcher(sid: str, slug: str) -> dict:
    """{state: running|dead|none, pid, armed, exit} of the role's ledger watcher on this host, from its sidecar."""
    import health
    alive, sc = health.watcher_alive(sid, slug)
    pid = sc.get("pid", "")
    if alive:
        return {"state": "running", "pid": pid, "armed": sc.get("armed_utc", "")}
    if not pid:
        return {"state": "none"}
    ex = sc.get("exit", "").split()
    verdict = ex[1] if len(ex) >= 2 and ex[0] == pid else ""
    return {"state": "dead", "pid": pid, "armed": sc.get("armed_utc", ""), "exit": verdict}


def reservations(sid: str, slug: str, timeout: float = REMOTE_TIMEOUT_S) -> tuple[list[dict], list[str]]:
    """(the role's live reservations and waiting requests on the pool's hosts, each with its `host`; the hosts whose
    reservations could not be read). This host's file directly; each other pool host's `pool probe` in parallel,
    `timeout` seconds at most."""
    import config
    owner = f"{sid}/{slug}"
    rows, bad = [], []
    home = config.server()
    try:
        import pool_reserve
        rows += [dict(r, host=home) for r in pool_reserve.report() if r.get("alive") and r.get("for") == owner]
    except Exception:  # noqa: BLE001 - unreadable here: said so in the block
        bad.append(home)
    try:
        import pool_cli
        others = [n for n in pool_cli.pool_names() if n != home]
    except Exception:  # noqa: BLE001 - no pool configured: only this host
        others = []
    if others:
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(others)))
        try:
            futs = {ex.submit(pool_cli.remote_probe, n, timeout): n for n in others}
            done, _ = concurrent.futures.wait(futs, timeout=timeout + 2)
            for f, n in futs.items():
                p = f.result() if f in done and not f.exception() else None
                res = (p or {}).get("reservations")
                if not p or p.get("error") or not isinstance(res, list):
                    bad.append(n)
                    continue
                rows += [dict(r, host=n) for r in res
                         if isinstance(r, dict) and r.get("alive", True) and r.get("for") == owner]
        finally:
            ex.shutdown(wait=False)
    return rows, bad


def _job_line(r: dict) -> str:
    where = f" on {r['host']}" if r["host"] else ""
    cmd = f" :: {r['cmd'][:70]}" if r.get("cmd") else ""
    if r["state"] == "running":
        return f"- `job:{r['name']}`{where}: running since {r['started'] or '?'}{cmd}"
    return f"- `job:{r['name']}`{where}: state unknown ({r.get('why') or r['state']}), started {r['started'] or '?'}"


def _resv_line(r: dict) -> str:
    devs = r.get("devices") or []
    what = ", ".join(x for x in (f"{len(devs)} GPU{'' if len(devs) == 1 else 's'}" if devs else "",
                                 "cpu-heavy" if r.get("cpu") else "") if x) or str(r.get("want") or "nothing yet")
    state = r.get("state") or "held"
    if state == "waiting":
        state = f"waiting since {r.get('waiting_since') or '?'} ({r.get('waiting') or 'for its resources'})"
    note = f"; {str(r['note'])[:60]}" if r.get("note") else ""
    return f"- reservation {r.get('id')} on {r.get('host')}: {state}, {what}, until {r.get('until') or '?'}{note}"


def body(sid: str, slug: str, now: datetime.datetime | None = None, timeout: float = REMOTE_TIMEOUT_S) -> tuple[list[str], dict]:
    """(the lines between the markers, without line endings; counts for the report)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    w = watcher(sid, slug)
    js = job_states(sid, slug, timeout)
    rs, bad = reservations(sid, slug, timeout)
    out = [f"_Generated from shoal's records by `shoal doc-check --refresh-running` at {now.strftime('%Y-%m-%dT%H:%MZ')}; "
           "rewritten in place at each refresh (do not edit between the markers)._", ""]
    if w["state"] == "running":
        out.append(f"- ledger watcher: running, pid {w['pid']}" + (f" (armed {w['armed']})" if w.get("armed") else ""))
    elif w["state"] == "dead":
        # no `pid <n>` here: doc-check's dead-monitor note would then tell the role to drop a line shoal writes
        out.append(f"- ledger watcher: NOT RUNNING on this host (its last process, {w['pid']}, is gone"
                   + (f", exit {w['exit']}" if w.get("exit") else "") + "): re-arm it")
    else:
        out.append("- ledger watcher: none recorded on this host")
    live = [r for r in js if r["state"] == "running"]
    unknown = [r for r in js if r["state"] in ("unreachable", "unknown")]
    ended = [r for r in js if r["state"] in ("ended", "gone")]
    out += [_job_line(r) for r in live + unknown]
    if ended:
        ended.sort(key=lambda r: r.get("ended_ts") or 0, reverse=True)
        newest = ", ".join(
            f"`{r['name']}` " + (f"exit {r['rc']} at {_utc(r.get('ended_ts'))}" if r["state"] == "ended" else "gone, no exit code")
            for r in ended[:NEWEST_ENDED])
        out.append(f"- ended jobs (not running): {len(ended)}; newest {newest}")
    if not js:
        out.append("- jobs: none recorded")
    elif not live and not unknown:
        out.append("- jobs running: none")
    out += [_resv_line(r) for r in rs]
    if not rs:
        out.append("- reservations: none" + (f" on the hosts read (not read: {', '.join(bad)})" if bad else ""))
    elif bad:
        out.append(f"- reservations on {', '.join(bad)}: not read (unreachable)")
    unreachable = sorted({r["host"] for r in js if r["state"] == "unreachable"})
    return out, {"watcher": w["state"], "running": len(live), "unknown": len(unknown), "ended": len(ended),
                 "reservations": len(rs), "unreachable": unreachable + [b for b in bad if b not in unreachable]}


def splice(text: str, lines_in: list[str], create: bool = False) -> tuple[str | None, str]:
    """(the doc with the block's content replaced by `lines_in`, what was done: refreshed|created), or (None, why not):
    absent (no markers, and not asked to create) or broken (markers unpaired). Only prose lines are markers, so a doc
    that quotes them in a fenced example is not rewritten there."""
    lines = text.splitlines(keepends=True)
    ok = startdoc.prose(lines)
    begins = [i for i, (x, p) in enumerate(zip(lines, ok)) if p and x.strip() == startdoc.RUN_BEGIN]
    ends = [i for i, (x, p) in enumerate(zip(lines, ok)) if p and x.strip() == startdoc.RUN_END]
    nl = "\r\n" if (lines and lines[0].endswith("\r\n")) else "\n"
    content = [x + nl for x in lines_in]
    if len(begins) == 1 and len(ends) == 1 and ends[0] > begins[0]:
        b, e = begins[0], ends[0]
        return "".join(lines[:b + 1] + content + lines[e:]), "refreshed"
    if begins or ends:
        return None, (f"broken: {len(begins)} begin and {len(ends)} end markers (want one of each, begin first); "
                      "fix the markers by hand, then refresh")
    if not create:
        return None, "absent"
    block = [startdoc.RUN_BEGIN + nl] + content + [startdoc.RUN_END + nl]
    heads = [i for i, (x, p) in enumerate(zip(lines, ok)) if p and startdoc.SECTION.match(x)]
    run = next((i for i in heads if "running" in lines[i][2:].lower()), None)
    if run is not None:
        head = lines[run] if lines[run].endswith(("\n", "\r")) else lines[run] + nl  # the doc's last line
        return "".join(lines[:run] + [head, nl] + block + lines[run + 1:]), "created"
    section = [f"## Running{nl}", nl] + block + [nl]
    if heads:
        return "".join(lines[:heads[0]] + section + lines[heads[0]:]), "created"
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += nl
    return "".join(lines + ([nl] if lines and lines[-1].strip() else []) + section[:-1]), "created"


def refresh(path: str, sid: str, slug: str, create: bool = False, now: datetime.datetime | None = None,
            timeout: float = REMOTE_TIMEOUT_S) -> dict:
    """Rewrite the RUNNING block of the doc at `path` from shoal's records: {ok, action, note, counts}. Writes only when
    the block is there (or `create`), and only when the doc did not change meanwhile."""
    path = os.path.expanduser(path)
    try:
        with open(path, newline="") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        return {"ok": False, "action": "error", "note": f"cannot read {path}: {exc}"}
    # the markers first: a doc without the block costs no job or host reads
    probe, why = splice(text, [], create)
    if probe is None:
        note = ("no RUNNING block (`<!-- shoal:running begin -->` ... `<!-- shoal:running end -->`): "
                "`--create-running` adds one" if why == "absent" else why)
        return {"ok": why == "absent", "action": why.split(":")[0], "note": note}
    lines_in, counts = body(sid, slug, now, timeout)
    new, action = splice(text, lines_in, create)
    with open(path, newline="") as fh:
        if fh.read() != text:
            return {"ok": False, "action": "changed", "note": f"{path} changed while the block was built: run again"}
    if new != text:
        tmp = path + ".refresh-running.tmp"
        with open(tmp, "w", newline="") as fh:
            fh.write(new)
        os.replace(tmp, path)
    summary = (f"watcher {counts['watcher']}, {counts['running']} job{'' if counts['running'] == 1 else 's'} running, "
               f"{counts['ended']} ended, {counts['reservations']} reservation{'' if counts['reservations'] == 1 else 's'}"
               + (f"; not read: {', '.join(counts['unreachable'])}" if counts["unreachable"] else ""))
    return {"ok": True, "action": action, "note": f"RUNNING block {action}: {summary}", "counts": counts}
