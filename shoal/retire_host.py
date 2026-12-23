#!/usr/bin/env python3
"""What a shoal's retirement reads and does on one host (retirement.py drives it from the operator's host).

    shoal _retire-host --shoal ID --action survey|end-role|close|delete [--payload JSON]

Run in process for this host and over its `[hosts.<server>]` route for another one, so every host answers for its own
units, processes, scratch state, data and worktrees. Every action can be run again: what is already gone is nothing to do.
Three rules hold whatever the caller asks:
- a unit, process, directory or worktree is this shoal's only when its exact id says so, never by a shared prefix;
- scratch state (`/tmp/<id>`) is removed by the names shoal itself writes, and anything else found there is moved to the
  data directory, so nothing a role left is lost;
- only `delete` removes data, only a top-level bulk entry of this shoal's own data directory, and never through a link. A
  pool worktree that still holds a run's output is data too: `close` removes it only when the plan marks it.
Transcripts are never touched.
"""
from __future__ import annotations

import copy
import glob
import gzip
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import config  # noqa: E402
import layout  # noqa: E402

PREFIX = "RETIRE_HOST "
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,}$")
# what shoal itself writes in a shoal's scratch directory; any other name there is someone's file and is kept
TMP_OWN = re.compile(r"^(tick|hb|wait|wake|mail-read|ledger-watch|context|handover|reply|sources|prune|unpark|offline|lanes"
                     r"|pipeline|health|ui|nudge)[-.]|^(heartbeat\.state|watch\.log|role-time-native.*\.json|jobs|watches)$")
TMP_KEPT = "state-kept"  # under the data directory
KINDS = {"reports": "reports", "telemetry": "telemetry", "jobs": "logs", "briefs": "records", "roles": "records",
         "contexts": "records", "matcher": "records", "retirement": "records", TMP_KEPT: "records", "legacy-di": "records"}
# commands that only look, or that are the retirement itself: never counted as left running, never ended
NOT_LEFT = ("retire", "unretire", "_retire-host", "move-role", "show", "status", "view", "ui", "report", "doctor")


class Refused(RuntimeError):
    pass


def check_sid(sid: str) -> str:
    """`sid` when it can name a directory of its own. Everything below removes by this name, so an empty or odd one stops."""
    if not SID_RE.match(sid or "") or ".." in sid:
        raise Refused(f"{sid!r} is not a shoal id")
    return sid


def load(sid: str, pull: bool = True):
    """(spec, spec path, ledger) from this host's clone, pulled first. A spec written under an older model may name no id,
    or a clone that has since moved: the directory it sits in decides both."""
    from ledger import Ledger
    from roles import ShoalSpec, find_spec
    check_sid(sid)
    path = find_spec(sid)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(path))))
    led = Ledger(sid, root=root)
    if pull and led.sync and not led.pull():
        raise Refused(f"the ledger clone at {root} on {config.server()} could not be pulled")
    if not os.path.exists(path):
        raise Refused(f"no shoal {sid} at {path} on {config.server()}")
    spec = ShoalSpec.load(path)
    spec.sid = spec.sid or sid
    if os.path.realpath(spec.ledger_dir) != os.path.realpath(root):
        spec.ledger = dict(spec.ledger or {}, dir=root)
    return spec, path, led


def other_ids(sid: str) -> list[str]:
    """The ids of other shoals that start with this one's, whose unit and worktree names would also match it."""
    return [os.path.basename(d) for d in glob.glob(layout.group_dir(config.ledger_dir(), "*"))
            if os.path.basename(d).startswith(sid + "-")]


def is_own(name: str, sid: str, others: list[str]) -> bool:
    """`shoal-<sid>-...` and not `shoal-<a longer id>-...`."""
    return name.startswith(f"shoal-{sid}-") and not any(name.startswith(f"shoal-{o}-") for o in others)


# ---- units, jobs and processes ------------------------------------------------------------

def unit_files(sid: str) -> list[str]:
    import systemd
    others = other_ids(sid)
    return sorted(os.path.basename(p) for p in glob.glob(os.path.join(systemd.UNIT_DIR, f"shoal-{sid}-*"))
                  if is_own(os.path.basename(p), sid, others))


def _systemctl(*argv: str) -> subprocess.CompletedProcess | None:
    """None on a host without systemd."""
    import watch_scope
    try:
        return subprocess.run(["systemctl", "--user", *argv], capture_output=True, text=True, timeout=60,
                              env=watch_scope.call_env())
    except FileNotFoundError:
        return None


def loaded_units(sid: str, *states: str) -> list[str]:
    r = _systemctl("list-units", "--all", "--no-legend", "--no-pager", "--plain",
                   *([f"--state={','.join(states)}"] if states else []), f"shoal-{sid}-*")
    if r is None:
        return []
    if r.returncode:
        raise Refused(f"{config.server()}: systemd did not answer: {(r.stderr or r.stdout).strip()[-200:]}")
    others = other_ids(sid)
    return sorted({ln.split()[0] for ln in r.stdout.splitlines() if ln.split() and is_own(ln.split()[0], sid, others)})


def running_jobs(sid: str, files: list[str]) -> list[str]:
    """Job units running here: this shoal's active services that are not its timers' own."""
    return [u for u in loaded_units(sid, "active", "activating", "deactivating", "reloading")
            if u.endswith(".service") and u not in files]


def shared_units(sid: str) -> list[dict]:
    """Units of no one shoal (an exporter, the sampler) whose text names this one: for the operator to edit."""
    import systemd
    own, out = set(unit_files(sid)), []
    for p in sorted(glob.glob(os.path.join(systemd.UNIT_DIR, "*.service"))
                    + glob.glob(os.path.join(systemd.UNIT_DIR, "*.service.d", "*.conf"))):
        base = os.path.basename(p)
        if base in own:
            continue
        try:
            with open(p) as fh:
                named = re.search(rf"(?<![\w.-]){re.escape(sid)}(?![\w.-])", fh.read())
        except (OSError, UnicodeDecodeError):
            continue
        if named:
            out.append({"unit": os.path.basename(os.path.dirname(p))[:-2] if p.endswith(".conf") else base, "file": p})
    return out


def _argv(pid: str) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
    except OSError:
        return []


def processes(sid: str) -> list[dict]:
    """Shoal commands still running here for this shoal alone (`--shoal <id>`): watchers, job waits, a health run."""
    out = []
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit() and int(d) != os.getpid()]
    except OSError:
        return out
    for pid in pids:
        argv = _argv(pid)
        at = next((i for i, x in enumerate(argv[:4]) if x.endswith(("shoal", "cli.py"))), None)
        if at is None or len(argv) <= at + 1 or argv[at + 1] in NOT_LEFT:
            continue
        if any(a == "--shoal" and b == sid for a, b in zip(argv, argv[1:])) or f"--shoal={sid}" in argv:
            slug = next((b for a, b in zip(argv, argv[1:]) if a == "--slug"), "")
            out.append({"pid": int(pid), "command": argv[at + 1], "role": slug})
    return sorted(out, key=lambda p: p["pid"])


def end_processes(sid: str, wait_s: float = 5.0) -> tuple[list[dict], list[dict]]:
    """(ended, still running). A watcher is killed, as `park` does it; anything else is asked to stop."""
    found = processes(sid)
    for p in found:
        try:
            os.kill(p["pid"], signal.SIGKILL if p["command"] == "ledger-watch" else signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + wait_s
    left = processes(sid)
    while left and time.time() < deadline:
        time.sleep(0.1)
        left = processes(sid)
    gone = {p["pid"] for p in found} - {p["pid"] for p in left}
    return [p for p in found if p["pid"] in gone], left


# ---- sessions -----------------------------------------------------------------------------

def same_session(a: str, b: str) -> bool:
    """One session by its full id, or a Claude conversation by its short job id."""
    return bool(a and b) and (a == b or (a[:8] == b[:8] and not a.startswith("ses_") and min(len(a), len(b)) == 8))


def used_elsewhere(sid: str) -> set[str]:
    """Sessions another live shoal or a saved seat names: a role moved by hand keeps its session, which is not ours."""
    import sources
    import standalone
    out = {str(e.get("session")) for e in standalone.load_standalone(raw=True) if e.get("session")}
    for s in sources.live_specs(config.ledger_dir()):
        if s.sid != sid:
            out |= {str(r.session or (r.parked or {}).get("session") or "") for r in s.roles}
    return out - {""}


def live_sessions(spec) -> tuple[list[dict], list[str]]:
    """([{role, session}] still running here, notes), by what the harness says now, never by the spec's record."""
    import park
    from roles import is_local
    taken, out, notes = used_elsewhere(spec.sid), [], []
    for r in spec.roles:
        was = copy.copy(r)
        was.session = r.session or str((r.parked or {}).get("session") or "")
        if not was.session or not is_local(r, spec) or any(same_session(was.session, x) for x in taken):
            continue
        try:
            live = park.claude_live(was) if r.ecosystem == "claude" else park.session_held(was, spec.dir)
        except Exception as exc:  # noqa: BLE001 - a harness that does not answer is said, never guessed
            notes.append(f"{r.slug}: its {r.ecosystem} session could not be checked ({str(exc)[:120]})")
            continue
        if live:
            out.append({"role": r.slug, "session": was.session, "ecosystem": r.ecosystem})
    return out, notes


# ---- data, worktrees and configuration ----------------------------------------------------

def size_of(path: str) -> int:
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            return os.lstat(path).st_size
        except OSError:
            return 0
    total = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(base, f)).st_size
            except OSError:
                pass
    return total


def data_entries(sid: str) -> list[dict]:
    """The data directory's top-level entries: kind reports, telemetry, logs, records (shoal's own), else bulk."""
    from roles import data_dir
    d, out = data_dir(check_sid(sid)), []
    loose = 0
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        p = os.path.join(d, name)
        if name in KINDS or os.path.isdir(p):
            out.append({"path": p, "kind": KINDS.get(name, "bulk"), "bytes": size_of(p)})
        elif re.match(r"^board_(digest|history)", name):
            loose += size_of(p)
        else:
            out.append({"path": p, "kind": "bulk", "bytes": size_of(p)})
    if loose:
        out.append({"path": os.path.join(d, "board_*"), "kind": "records", "bytes": loose})
    return out


def _git(cwd: str, *argv: str) -> subprocess.CompletedProcess:
    from ledger import GIT_ENV
    return subprocess.run(["git", "-C", cwd, *argv], capture_output=True, text=True, timeout=60, env=GIT_ENV)


def unpushed_work(path: str, pool: bool) -> str:
    """What a worktree holds that no remote has ('' when nothing). A pool worktree was staged from a pushed commit and
    its untracked files are a finished run's output, so only edits and commits made there count."""
    st = _git(path, "status", "--porcelain", *(["--untracked-files=no"] if pool else []))
    if st.returncode:
        return f"git could not read it ({(st.stderr or '').strip()[-120:]})"
    why = []
    if st.stdout.strip():
        why.append(f"{len(st.stdout.splitlines())} uncommitted path(s)")
    # a pool mirror holds origin's branches as its own, so a commit any ref holds came from origin
    if pool:
        held = _git(path, "for-each-ref", "--contains", "HEAD", "--count=1")
        n = 0 if held.stdout.strip() else 1
    elif _git(path, "remote").stdout.strip():
        c = _git(path, "rev-list", "--count", "HEAD", "--not", "--remotes")
        n = int(c.stdout.strip() or 0) if c.returncode == 0 else 0
    else:
        n = 0
    if n:
        why.append(f"{n} commit(s) on no remote" if not pool else "a commit no branch holds")
    return ", ".join(why)


CACHES = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".coverage")


def run_outputs(path: str) -> str:
    """What a finished run left in its pool worktree ('' when only caches): files no commit holds, ignored ones too. A
    failed run's worktree is kept for them, so they are data, and removing the worktree deletes them."""
    r = _git(path, "status", "--porcelain", "-z", "--ignored")
    if r.returncode:
        return "git could not read it"
    left = [e[3:] for e in r.stdout.split("\0") if e[:2] in ("??", "!!")]
    left = [p for p in left if os.path.basename(p.rstrip("/")) not in CACHES and not p.rstrip("/").endswith(".egg-info")]
    return f"{len(left)} path(s) a run left, {sum(size_of(os.path.join(path, p.rstrip('/'))) for p in left)} bytes" if left else ""


def worktrees(sid: str, named: list[str] | None = None) -> list[dict]:
    """The pool's worktrees staged for this shoal, the linked worktrees its jobs on this host ran in, and any `named` in
    the plan (the operator may add one: job records are scratch, so the list starts from the last reboot)."""
    from roles import state_dir
    others, out = other_ids(sid), []
    for p in sorted(glob.glob(os.path.join(config.worktree_root(), f"shoal-{sid}-*"))):
        if os.path.isdir(p) and is_own(os.path.basename(p), sid, others):
            out.append({"path": p, "kind": "pool", "role": "", "unpushed": unpushed_work(p, True), "outputs": run_outputs(p)})
    seen = {w["path"] for w in out}
    for f in sorted(glob.glob(os.path.join(state_dir(sid), "jobs", "*.json"))):
        try:
            with open(f) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        cwd = str(meta.get("cwd") or "")
        if meta.get("host") or not os.path.isdir(cwd):
            continue
        top = _git(cwd, "rev-parse", "--show-toplevel").stdout.strip()
        dirs = _git(cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").stdout.split("\n")
        if not top or top in seen or len(dirs) < 2 or dirs[0] == dirs[1]:
            continue  # no repository, or a main checkout, which is nobody's alone
        seen.add(top)
        out.append({"path": top, "kind": "role", "role": str(meta.get("slug") or ""), "unpushed": unpushed_work(top, False)})
    out += [{"path": p, "kind": "role", "role": "", "unpushed": unpushed_work(p, False)} for p in named or []
            if os.path.isdir(p) and p not in seen]
    return out


def config_entries(sid: str, slugs: list[str]) -> list[dict]:
    """Host configuration values that name this shoal or one of its roles, for the operator to edit."""
    out = []

    def walk(v, key: str) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                if k in slugs or k == sid:
                    out.append({"key": f"{key}.{k}".lstrip("."), "value": k})
                walk(x, f"{key}.{k}")
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif isinstance(v, str) and (v in slugs or sid in v):
            out.append({"key": key.lstrip("."), "value": v})
    walk(config.file_values(), "")
    return [dict(e, file=config.config_path()) for e in out]


def hook_state(spec, role, known: dict | None = None) -> dict:
    """Whether this host can archive the role's folder: state trusted, untrusted (with the exact config line), none, shared
    (a folder another live start doc sits in, on any host) or unread (a host that may hold one could not be read). `known`:
    `retire_hooks.live_roots`, what the operator's host read included. Who else uses the folder is asked first: a plan that
    said only "untrusted" for a folder a live seat on another host works in would have had the operator add the trust line
    for it (2026-12-07)."""
    import lifecycle
    import refs
    import retire_hooks as rh
    t = rh.role_target(spec, role)
    if not t.doc:
        return {"state": "none", "folder": "", "why": "no start doc"}
    out = {"folder": t.directory}
    lc = lifecycle.load(t.directory if os.path.isdir(t.directory) else t.doc)
    if lc["trusted"] and not lc["values"]["hooks"]["on_retire"] or lc["repo"] is None:
        return dict(out, state="none", why=f"{lc['repo'] or t.directory} has no on_retire hook")
    if not lc["trusted"] and not any(n.startswith("hooks.on_retire ignored") for n in lc["notes"]):
        return dict(out, state="none", why=f"{lc['repo']} has no on_retire hook")
    known = rh.live_roots() if known is None else known
    other = rh.other_user(t, lc["repo"], known)
    if other:
        return dict(out, state="shared", why=f"its folder also holds {os.path.basename(other[0])} of {refs.who_text(other[1])}")
    unread = rh.unread_text(known)
    if not lc["trusted"]:
        line = "trusted_repos = " + json.dumps(list((config.file_values().get("lifecycle") or {}).get("trusted_repos") or [])
                                               + [lc["repo"]])
        return dict(out, state="untrusted", why=f"{config.server()} does not trust {lc['repo']}'s hook: in "
                    f"{config.config_path()} on {config.server()}, under [lifecycle], set\n      {line}"
                    + (f"\n      and first: {unread}, so somebody there may use the folder" if unread else ""))
    if unread:
        return dict(out, state="unread", why=f"{unread}, so somebody there may use its folder")
    return dict(out, state="trusted", why="")


def job_waits(sid: str, root: str) -> list[dict]:
    """What a role of a live shoal still needs from a job of this one: its current wait, a queue blocker or its park's end
    names the unit. A role that moved left its jobs' records and exit codes in this shoal's scratch directory, so removing
    it before the role has taken the result up would leave it waiting for good. A short job name (through the link the
    role brought) and the wait file are known only on the role's own host; a full unit name is seen from every host."""
    import jobs
    import sources
    import state
    from ledger import Ledger, View
    from roles import is_local
    others, out = other_ids(sid), []
    for s in sources.live_specs(root):
        if s.sid == sid:
            continue
        view = View(Ledger(s.sid, root=root, sync=False), s)
        for r in s.roles:
            st, parked = view.role_state(r.slug) or {}, r.parked or {}
            named = [("waits on", st.get("target") if st.get("state") == "waiting" else ""),
                     ("waits on", (state.read_wait(s.sid, r.slug) or {}).get("target") if is_local(r, s) else ""),
                     ("is parked until", parked.get("until")), ("is parked until", (parked.get("moving") or {}).get("until"))]
            named += [(f"has {item} blocked on", b) for item, b in ((view.current_queue(r.slug) or {}).get("next_blocked") or {}).items()]
            for how, target in named:
                kind, _, ref = str(target or "").partition(":")
                if kind != "job" or not ref:
                    continue
                unit = ref.removesuffix(".service") if ref.startswith("shoal-") else jobs.find_unit(s.sid, r.slug, ref)
                row = {"shoal": s.sid, "role": r.slug, "how": how, "target": str(target)}
                if is_own(unit, sid, others) and row not in out:
                    out.append(row)
    return out


def wait_text(w: dict) -> str:
    return (f"{w['role']} of {w['shoal']} {w['how']} {w['target']}, a job of this shoal: its record and exit code are here until "
            f"that role has taken the result up and writes its next queue")


def drop_moved_links(sid: str) -> int:
    """Remove the records of this shoal's jobs that a moved role lists in its new shoal: they point into what `clear_tmp`
    removes, and nothing waits on them any more (`job_waits`)."""
    from roles import state_dir
    others, n = other_ids(sid), 0
    for p in glob.glob(os.path.join(os.path.dirname(state_dir(check_sid(sid))), "*", "jobs", f"moved-shoal-{sid}-*.json")):
        if is_own(os.path.basename(p)[len("moved-"):], sid, others):
            os.remove(p)
            n += 1
    return n


def tmp_entries(sid: str) -> list[str]:
    from roles import state_dir
    d = state_dir(check_sid(sid))
    return sorted(os.listdir(d)) if os.path.isdir(d) and not os.path.islink(d) else []


def rewritten(sid: str, since: float) -> list[str]:
    """Data files written after the shoal ended and in the last two days: something is still writing. Reports are left
    out (a report of a retired shoal is a read), and so is what the retirement itself files away."""
    from roles import data_dir
    out, now = [], time.time()
    for base, dirs, files in os.walk(data_dir(check_sid(sid))):
        if base == data_dir(sid):
            dirs[:] = [d for d in dirs if d not in ("reports", "retirement", TMP_KEPT)]
        for f in files:
            p = os.path.join(base, f)
            try:
                t = os.lstat(p).st_mtime
            except OSError:
                continue
            if t > since + 300 and now - t < 2 * 86400:
                out.append(p)
    return sorted(out)


# ---- the actions --------------------------------------------------------------------------

def survey(sid: str, payload: dict) -> dict:
    """Everything this host holds for the shoal. Reads only."""
    from roles import is_local
    spec, _path, led = load(sid)
    files = unit_files(sid)
    sessions, notes = live_sessions(spec)
    since = payload.get("since")
    out = {"host": config.server(), "units": files, "loaded": [u for u in loaded_units(sid) if u.endswith(".timer")],
           "shared_units": shared_units(sid), "jobs": running_jobs(sid, files), "processes": processes(sid),
           "waits": job_waits(sid, led.root), "sessions": sessions, "notes": notes, "tmp": tmp_entries(sid), 
           "worktrees": worktrees(sid, (payload.get("worktrees") or {}).get(config.server())),
           "host_config": config_entries(sid, payload.get("roles") or [r.slug for r in spec.roles]),
           "rewritten": rewritten(sid, float(since)) if since else []}
    if not payload.get("light"):
        out["data"] = data_entries(sid)
        mine = [r for r in spec.roles if is_local(r, spec) and not (r.parked or {}).get("ended")]
        if mine:
            import retire_hooks
            known = retire_hooks.live_roots(payload.get("owners"))
            out["hooks"] = {r.slug: hook_state(spec, r, known) for r in mine}
        else:
            out["hooks"] = {}
    return out


def end_role(sid: str, payload: dict) -> dict:
    """End one role on its own host: stop its session and watcher, give its claims and offers back, record it as ended
    in the spec (parked, with `ended`), and for outcome `archive` run its repository's hook on its folder."""
    import contextlib
    import park
    import retire_hooks as rh
    from cli import persist_spec
    from ledger import SYSTEM_WRITER, View, item_key
    from roles import host_of, is_local, utcnow_iso
    slug, outcome, why = payload["role"], payload["outcome"], payload.get("why") or ""
    spec, path, led = load(sid)
    role = spec.role(slug)
    if role is None:
        raise Refused(f"no role {slug} in {sid}")
    if not is_local(role, spec):
        raise Refused(f"{slug} runs on {host_of(role, spec)}, not on {config.server()}")
    if park.under_move(role):
        raise Refused(park.under_move(role))
    target = rh.role_target(spec, role)
    ended = (role.parked or {}).get("ended")
    hook = [e for e in rh.latest(led) if e["target_key"] == target.key]
    if ended and (outcome == "drop" or (hook and hook[-1]["status"] == "ok")):
        return {"role": slug, "state": "already ended"}
    given = payload.get("owners")  # what the operator's host read of who works where
    if outcome == "archive" and not ended:
        st = hook_state(spec, role, rh.live_roots(given, refresh=True))
        if st["state"] != "trusted":
            raise Refused(f"{slug} cannot be archived: {st['why']}")
    released, withdrawn = [], []
    with contextlib.ExitStack() as stack:
        if ended:  # stopped between the spec edit and the hook's outcome: only the hook is left
            op = rh.Operation(rh.Target(**hook[-1]["retire_target"]) if hook else target, led, stack, retry=True, given=given)
        else:
            op = rh.Operation(target, led, stack, no_archive=outcome == "drop", given=given)
            op.prepare()
            old = role.session or str((role.parked or {}).get("session") or "")
            was = copy.copy(role)
            was.session = old
            taken = any(same_session(old, x) for x in used_elsewhere(sid))
            if old and not taken:
                if park.session_held(was, spec.dir):
                    op.abort()
                    raise Refused(f"a turn or an attached client holds {slug}'s {role.ecosystem} session: let it end")
                if role.session or (role.ecosystem == "claude" and park.claude_live(was)):
                    did = park.stop_session(was)
                    print(f"{slug}: {did}")
                    if "STILL LIVE" in did:
                        op.abort()
                        raise Refused(f"{slug}'s session did not stop, so it could go on writing as the role")
            _killed, left = park.end_watchers(sid, slug)
            if left:
                op.abort()
                raise Refused(f"{slug}'s ledger-watch {left} did not end")
            view = View(led, spec)
            for c in view.active(slug):
                led.append(slug, "release", item=item_key(c["item"]), kind="decline", reason="the shoal is retiring")
                released.append(item_key(c["item"]))
            for key, offers in view.by_item.items():
                if any(o["to"] == slug and o["status"] in ("open", "claimed") for o in offers):
                    led.append(SYSTEM_WRITER, "withdraw", item=key, to=slug, reason="the shoal is retiring")
                    withdrawn.append(key)
            role.session = ""
            role.parked = {"at": utcnow_iso(), "by": "retire", "note": why, "until": "", "session": old, "ended": outcome}
            persist_spec(spec, path, note=f"end {slug} ({outcome})")
            led.append(SYSTEM_WRITER, "system", event="role-ended", role=slug, outcome=outcome, session=old)
        if op.finish():
            raise Refused(f"{slug}'s archive hook failed; it is recorded, and the same command tries it again")
    return {"role": slug, "state": "ended", "released": released, "withdrawn": withdrawn,
            "folder": target.directory if outcome == "archive" else ""}


def remove_units(sid: str) -> list[str]:
    import systemd
    files = unit_files(sid)
    for u in sorted(set(files) | set(loaded_units(sid))):
        if u.endswith(".timer"):
            _systemctl("disable", "--now", u)
    for u in files:
        os.remove(os.path.join(systemd.UNIT_DIR, u))
    if files:
        _systemctl("daemon-reload")
    return files


def clear_tmp(sid: str) -> dict:
    """Remove the shoal's scratch directory; what shoal did not write there goes to the data directory first."""
    from roles import data_dir, state_dir
    d, kept, n = state_dir(check_sid(sid)), [], 0
    if not os.path.isdir(d) or os.path.islink(d):
        return {"removed": 0, "kept": []}
    for name in sorted(os.listdir(d)):
        p = os.path.join(d, name)
        if not TMP_OWN.match(name):
            dest = os.path.join(data_dir(sid), TMP_KEPT, name)
            i = 1
            while os.path.lexists(dest):
                dest, i = os.path.join(data_dir(sid), TMP_KEPT, f"{name}.{i}"), i + 1
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(p, dest)
            kept.append(dest)
            continue
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
        n += 1
    os.rmdir(d)
    return {"removed": n, "kept": kept}


def compress_logs(sid: str) -> int:
    """gzip each job log in place, with its time; a log already compressed, or cut short by a kill, is done again."""
    from roles import data_dir
    n = 0
    for p in sorted(glob.glob(os.path.join(glob.escape(data_dir(check_sid(sid))), "jobs", "*.log"))):
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        st, tmp = os.stat(p), p + ".gz.part"
        with open(p, "rb") as src, gzip.open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.utime(tmp, (st.st_atime, st.st_mtime))
        os.replace(tmp, p + ".gz")
        os.remove(p)
        n += 1
    return n


def close(sid: str, payload: dict) -> dict:
    """Leave nothing of a retired shoal running or rewritten here. Refuses a live shoal, a running job, and a job whose
    result a role of another shoal still waits for."""
    spec, _path, led = load(sid)
    if not spec.retired_utc:
        raise Refused(f"{sid} is not retired")
    waits = job_waits(sid, led.root)
    if waits:
        raise Refused("; ".join(wait_text(w) for w in waits))
    jobs = running_jobs(sid, unit_files(sid))
    if jobs:
        raise Refused(f"{config.server()} still runs {', '.join(jobs)}: let each end, or stop it with `systemctl --user stop`")
    import park
    out: dict = {"host": config.server(), "sessions": []}
    sessions, out["notes"] = live_sessions(spec)
    for s in sessions:
        was = copy.copy(spec.role(s["role"]))
        was.session = s["session"]
        if s["ecosystem"] != "claude":
            raise Refused(f"a turn or an attached client holds {s['role']}'s {s['ecosystem']} session: let it end")
        did = park.stop_session(was)
        if "STILL LIVE" in did:
            raise Refused(f"{s['role']}: {did}")
        out["sessions"].append(f"{s['role']}: {did}")
    out["units"] = remove_units(sid)  # first: a timer would start the next process
    out["processes"], left = end_processes(sid)
    if left:
        raise Refused(f"{config.server()}: still running: {', '.join(str(p['pid']) + ' ' + p['command'] for p in left)}")
    out["worktrees"] = []
    keep, marked = set(payload.get("keep_worktrees") or []), set(payload.get("delete_worktrees") or [])
    for w in worktrees(sid):
        if w["kind"] != "pool" or w["path"] in keep:
            continue
        why = w["unpushed"] or ("" if w["path"] in marked else w["outputs"])
        if why:
            out["notes"].append(f"kept worktree {w['path']}: {why}")
            continue
        common = _git(w["path"], "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        r = _git(common or w["path"], "worktree", "remove", "--force", w["path"])
        if r.returncode:
            raise Refused(f"could not remove worktree {w['path']}: {r.stderr.strip()[-200:]}")
        out["worktrees"].append(w["path"])
    out["logs"] = compress_logs(sid) if payload.get("compress_logs") else 0
    drop_moved_links(sid)
    out["tmp"] = clear_tmp(sid)
    return out


def deletable(sid: str, path: str) -> str:
    """'' when `path` may be deleted, else why not: only a top-level bulk entry of this shoal's own data directory."""
    from roles import data_dir
    d = os.path.abspath(data_dir(check_sid(sid)))
    p = os.path.normpath(path)
    if p != path.rstrip("/") or os.path.dirname(p) != d:
        return f"{path} is not a top-level entry of {d}: delete it by hand"
    if KINDS.get(os.path.basename(p)) or os.path.basename(p).startswith("board_"):
        return f"{path} is {KINDS.get(os.path.basename(p), 'records')}, which a retirement keeps"
    if os.path.islink(p):
        return f"{path} is a link to {os.path.realpath(p)}: delete it by hand"
    return ""


def delete(sid: str, payload: dict) -> dict:
    """Delete the data entries the plan marks. All are checked before the first one goes."""
    spec, _path, _led = load(sid)
    if not spec.retired_utc:
        raise Refused(f"{sid} is not retired")
    for p in payload["paths"]:
        why = deletable(sid, p)
        if why:
            raise Refused(why)
    out = []
    for p in payload["paths"]:
        n = size_of(p)
        if os.path.isdir(p):
            shutil.rmtree(p)
        elif os.path.exists(p):
            os.remove(p)
        out.append({"path": p, "bytes": n})
    return {"deleted": out}


ACTIONS = {"survey": survey, "end-role": end_role, "close": close, "delete": delete}


def run(sid: str, action: str, payload: dict) -> dict:
    return ACTIONS[action](check_sid(sid), payload)


def cmd_host(a) -> int:
    try:
        out = run(a.sid, a.action, json.loads(a.payload or "{}"))
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(PREFIX + json.dumps({"error": str(exc)[-1500:]}), flush=True)
        return 1
    print(PREFIX + json.dumps(out), flush=True)
    return 0


def add_parser(sub) -> None:
    import argparse
    p = sub.add_parser("_retire-host", help=argparse.SUPPRESS)
    config.add_id_arg(p, required=True)
    p.add_argument("--action", required=True, choices=sorted(ACTIONS))
    p.add_argument("--payload", default="")
    p.set_defaults(func=cmd_host)
