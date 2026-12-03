#!/usr/bin/env python3
"""Replace a host service without losing any role's work: `shoal host-restart` (architecture doc §7).

    shoal host-restart --service claude:<account> [--host H] [--reason TEXT] [--preview] [--json]
    shoal host-restart --service claude:<account> [--host H] --reason TEXT --go [--wait-seconds N] [--checkpoint]
                       [--through-question] [--detach]
    shoal host-restart --resume-from <state file>         finish (or release) a run that ended midway

Every background session of a Claude account is a worker of the account's one daemon, run as
`shoal-claude-daemon@<account>.service` with KillMode=process: restarting the unit restarts only shoal's supervisor, and
applying a change to the daemon's own environment (a token, an MCP setting, an update that needs a fresh daemon) means
replacing that process, which ends every session of the account. Unplanned, that cuts turns short. This protocol does it
between turns and resumes every session it stopped, by the same id, with its context:

  1. preview (the default; changes nothing): the daemon, every session that is a worker of it and what owns it (a role
     in a shoal spec here, a saved standalone seat, or nobody), each one's state, watcher, job units and attached
     clients, the refusals and warnings, and the steps `--go` would take;
  2. hold: a service maintenance window (maintenance.py, `--service`) is opened, so every affected watcher holds its
     wakes and the health quorum holds the affected roles' ladders; the host stays eligible for jobs (they are units of
     their own and survive);
  3. drain: wait (up to --wait-seconds) until every affected session is between turns; with --checkpoint each role and
     seat is first asked for a restart-ready checkpoint. A session at an open question holds the drain unless
     --through-question; in-session work that is not only job or CI waiters holds it. At the deadline the run aborts
     cleanly: the window is released and nothing was stopped;
  4. replace: the session list is written to a state file first, then the unit's supervisor is stopped, the daemon
     stopped the supported way (`claude daemon stop --any` under the account's environment), every worker verified
     ended, and the unit started again until a new daemon of origin foreground runs in its cgroup;
  5. resume and release: each recorded session is resumed (`claude --bg --resume <id>`, through ClaudeBackend._resume)
     with a note saying what happened, verified live, a dead watcher re-armed the way health does it, the window
     released, and the outcome recorded per session in each affected shoal's ledger and in telemetry.

A caller whose own session is a worker of the daemon (an operator seat on the default account) cannot wait for its own
turn to end: `--go` then runs as a transient user unit (`shoal-host-restart-<account>-<stamp>`, outside the daemon's
cgroup), resumes the caller's session with the rest, and tells the caller to end its turn. `--host H` runs the command
on H through its route (`--go` there always detaches).

The harness-specific steps sit behind a small service adapter (status, sessions, stop all, start, verify, resume).
Claude's is implemented; codex and muse run one process per turn and opencode's server is OpenChamber's, so each of them
is refused with what it has instead.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import shlex
import subprocess
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import accounts  # noqa: E402
import config  # noqa: E402
import maintenance  # noqa: E402

DEFAULT_WAIT_S = 1800
POLL_S = 10.0
STOP_WAIT_S = 90.0      # every worker of the account ends within this of the daemon's stop
START_WAIT_S = 120.0    # a new daemon of the unit's own within this of its start
RESUME_VERIFY_S = 120.0
REPLACE_BUDGET_S = 900  # the window's `until` beyond the drain: the replace and resume steps
CHECKPOINT_MIN_S = 30.0  # a checkpoint turn is not over before this
DETACHED_VAR = "SHOAL_HOST_RESTART_DETACHED"
# what the detached unit needs from the caller's environment (handoff_flow.FINISHER_ENV without the per-account homes:
# the caller may run on a second account, whose directory must not become the default's)
UNIT_ENV = ("PATH", "HOME", "USER", "LANG", "TMPDIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "XDG_DATA_HOME",
            "VIRTUAL_ENV", "PYTHONPATH")


def _sleep(s: float) -> None:
    """Every wait of this module (tests replace it)."""
    time.sleep(s)


def _now() -> float:
    return time.time()


def utc(t: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(_now() if t is None else t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(text: str) -> None:
    print(text, flush=True)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)


def run_root() -> str:
    """Where runs keep their state files, logs and locks: `<data root>/_pool/host-restart/`."""
    return os.path.join(config.data_root(), "_pool", "host-restart")


def _slug(service: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "-" for c in service)


def lock_path(service: str) -> str:
    return os.path.join(run_root(), _slug(service) + ".lock")


def locked(service: str) -> bool:
    """True while another run for this service holds its lock."""
    p = lock_path(service)
    if not os.path.exists(p):
        return False
    with open(p, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


# ---- service adapters ------------------------------------------------------------------------------

class Service:
    """One restartable host service of a harness, for one account. The base is the harness without one."""
    harness = "?"

    def __init__(self, account: str = ""):
        self.account = account

    @property
    def key(self) -> str:
        return f"{self.harness}:{accounts.name(self.harness, self.account)}"

    def refusal(self) -> str:
        """Why this harness has no service to replace ('' when it has one)."""
        return f"{self.harness} has no restartable host service shoal knows of"

    def unit(self) -> str:
        return ""

    def status(self) -> dict:
        return {}

    def sessions(self) -> list[dict]:
        """The sessions that are workers of the service now (listing rows, each with `pid`)."""
        return []

    def others(self) -> list[dict]:
        """Sessions of the account that are not its workers (listed for the preview only)."""
        return []

    def stop_all(self) -> str:
        raise NotImplementedError

    def verify_stopped(self, recs: list[dict], wait_s: float = STOP_WAIT_S) -> list[dict]:
        raise NotImplementedError

    def start(self, wait_s: float = START_WAIT_S) -> tuple[bool, str]:
        raise NotImplementedError

    def resume(self, rec: dict, text: str, anchor: str = "") -> str:
        raise NotImplementedError

    def live(self, rec: dict) -> bool:
        raise NotImplementedError


class NoService(Service):
    WHY = {
        "codex": "codex has no restartable host service: each role turn is one `codex exec` process (and a thread call "
                 "starts a short-lived `codex app-server`), so a changed setting or an update reaches the next turn by "
                 "itself",
        "muse": "muse has no restartable host service: each role turn is one `muse exec` process, so a changed setting or "
                "an update reaches the next turn by itself",
    }

    def __init__(self, harness: str, account: str = ""):
        super().__init__(account)
        self.harness = harness

    def refusal(self) -> str:
        if self.harness == "opencode":
            try:
                from backends import opencode_server
                port, pid = opencode_server()
            except Exception:  # noqa: BLE001
                port, pid = "", ""
            where = f" (pid {pid}, port {port})" if pid else " (none runs here now)"
            return (f"opencode sessions are served by the opencode server OpenChamber runs{where}: shoal neither starts "
                    f"nor supervises it, so it has no service adapter yet. Restart it through OpenChamber at a quiet "
                    f"moment; its sessions resume on their next send")
        return self.WHY.get(self.harness, f"{self.harness} has no restartable host service shoal knows of")


class ClaudeService(Service):
    """A Claude account's daemon, as `shoal-claude-daemon@<account>.service` runs it (claude_daemon.py)."""
    harness = "claude"

    def refusal(self) -> str:
        return ""

    def unit(self) -> str:
        import claude_daemon
        return claude_daemon.unit(self.account)

    def installed(self) -> bool:
        import claude_daemon
        return bool(self.unit()) and claude_daemon.installed()

    def holder(self) -> dict | None:
        import claude_daemon
        return claude_daemon.holder(self.account)

    def status(self) -> dict:
        import claude_daemon
        h = self.holder()
        level, line = claude_daemon.report(self.account)
        active = ""
        if self.installed():
            try:
                active = _systemctl("is-active", self.unit()).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                active = "unknown"
        return {"unit": self.unit(), "installed": self.installed(), "active": active, "daemon": h, "level": level,
                "line": line}

    def _rows(self) -> list[dict]:
        from backends import claude_agents, row_account
        rows = claude_agents(which=self.account) if accounts.several("claude") else claude_agents()
        mine = accounts.name("claude", self.account)
        return [r for r in rows if isinstance(r, dict) and r.get("pid")
                and accounts.name("claude", row_account(r)) == mine]

    def sessions(self) -> list[dict]:
        return [r for r in self._rows() if r.get("kind") != "interactive"]

    def others(self) -> list[dict]:
        return [r for r in self._rows() if r.get("kind") == "interactive"]

    def stop_all(self) -> str:
        """Stop the unit's supervisor first (KillMode=process: its daemon goes on), so it cannot start a new daemon while
        the workers end, then the daemon itself the supported way, under the account's environment."""
        import claude_daemon
        from backends import run_harness
        out = []
        if self.installed():
            r = _systemctl("stop", self.unit())
            out.append(f"systemctl --user stop {self.unit()}: rc={r.returncode}")
        try:
            r = run_harness("claude", ["daemon", "stop", "--any"], wait_s=0, capture_output=True, text=True, timeout=120,
                            env=claude_daemon.daemon_env(self.account))
            out.append(f"claude daemon stop --any: rc={r.returncode} {(r.stdout + r.stderr).strip()[-200:]}".rstrip())
        except (OSError, subprocess.SubprocessError) as exc:
            out.append(f"claude daemon stop --any: FAILED ({exc})")
        return "; ".join(out)

    def verify_stopped(self, recs: list[dict], wait_s: float = STOP_WAIT_S) -> list[dict]:
        """The recorded workers still alive once `wait_s` has passed (none: [] as soon as every one ended and no daemon
        holds the account). Reads /proc and the daemon's lock only: a `claude agents` listing would start a new daemon
        on demand."""
        waited = 0.0
        while True:
            left = [r for r in recs if pid_alive(r.get("pid"), r.get("pid_start", ""))]
            if not left and self.holder() is None:
                return []
            if waited >= wait_s:
                return left
            _sleep(1.0)
            waited += 1.0

    def start(self, wait_s: float = START_WAIT_S) -> tuple[bool, str]:
        """Start the unit and wait for its own daemon (origin foreground, in its cgroup); an on-demand daemon that won the
        race is taken over (`claude-daemon takeover`)."""
        import claude_daemon
        if not self.installed():
            return False, f"{self.unit() or 'the unit'} is not installed"
        r = _systemctl("start", self.unit())
        if r.returncode != 0:
            return False, f"systemctl --user start {self.unit()} failed: {(r.stdout + r.stderr).strip()[-200:]}"
        waited, took = 0.0, False
        while waited < wait_s:
            h = self.holder()
            if h and h.get("service") and h.get("origin") == "foreground":
                return True, f"daemon pid {h['pid']} (origin foreground) runs in {self.unit()}"
            if h and not h.get("service") and not took and waited >= 10:
                took = True
                claude_daemon.takeover(self.account)
            _sleep(1.0)
            waited += 1.0
        h = self.holder()
        return False, (f"no daemon of {self.unit()} within {wait_s:g} s (now: "
                       f"{'pid %s origin %s in %s' % (h['pid'], h['origin'], h['cgroup']) if h else 'none'})")

    def resume(self, rec: dict, text: str, anchor: str = "") -> str:
        from backends import ClaudeBackend
        row = {"id": rec.get("job", ""), "sessionId": rec["session"], "cwd": rec.get("cwd", "")}
        if self.account:
            row[accounts.ROW_KEY] = self.account
        return ClaudeBackend(self.account)._resume(row, rec["session"], text, anchor=anchor)

    def live(self, rec: dict) -> bool:
        from backends import claude_find
        e = claude_find(self._rows(), rec["session"], rec.get("job", ""))
        return bool(e and e.get("pid"))


def adapter(harness: str, account: str = "") -> Service:
    return ClaudeService(account) if harness == "claude" else NoService(harness, account)


def pid_alive(pid, start: str = "") -> bool:
    """The process runs (and is the one recorded, when its start time was)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    import claude_daemon
    now = claude_daemon._start_time(pid)
    return bool(now) and (not start or now == start)


# ---- who owns each session, and where it stands ------------------------------------------------------

def self_ids() -> set[str]:
    """The ids the caller's own session goes by: its Claude job (`CLAUDE_JOB_DIR`) and conversation, or
    `SHOAL_SELF_SESSION`. Empty inside the detached unit, which names the caller with --self-session instead."""
    if os.environ.get(DETACHED_VAR):
        return set()
    job = os.path.basename(os.environ.get("CLAUDE_JOB_DIR", "").rstrip("/"))
    return {x for x in (job, os.environ.get("CLAUDE_CODE_SESSION_ID", ""), os.environ.get("SHOAL_SELF_SESSION", "")) if x}


def is_self(row: dict, ids: set[str]) -> bool:
    return bool(ids) and any(x and (x == str(row.get("id") or "") or x == str(row.get("sessionId") or "")) for x in ids)


def owners(rows: list[dict], harness: str = "claude") -> dict[str, dict]:
    """{job id: owner} for the rows a local role (a live spec of this clone) or a saved standalone seat holds."""
    from backends import claude_find
    from roles import ShoalSpec, is_local
    out: dict[str, dict] = {}
    for path in maintenance._specs():
        try:
            spec = ShoalSpec.load(path)
        except (OSError, ValueError):
            continue
        if getattr(spec, "retired_utc", ""):
            continue
        for role in spec.roles:
            if role.ecosystem != harness or not role.session or not is_local(role, spec):
                continue
            e = claude_find(rows, role.session)
            if e is not None and str(e.get("id") or "") not in out:
                out[str(e.get("id") or "")] = {"kind": "role", "sid": spec.sid, "slug": role.slug, "spec": path,
                                               "label": f"{spec.sid}/{role.slug}", "dir": spec.dir or ""}
    try:
        from standalone import load_standalone
        seats = load_standalone()
    except Exception:  # noqa: BLE001 - an unreadable registry leaves its seats unmanaged, never a refusal
        seats = []
    for s in seats:
        if s.get("harness") != harness or s.get("host") or not s.get("session"):
            continue
        e = claude_find(rows, s["session"], s.get("job", ""))
        if e is not None and str(e.get("id") or "") not in out:
            out[str(e.get("id") or "")] = {"kind": "seat", "label": s.get("label") or s["session"][:12],
                                           "doc": s.get("doc", "")}
    return out


def classify(row: dict, slug: str = "") -> dict:
    """Where a worker stands: {state, detail, tasks}. state: `mid-turn`, `question` (at an open question), `work`
    (in-session background work that is not only job or CI waiters), `waiters` (only those), or `idle`."""
    import health
    from backends import only_waiters, work_in_flight
    st = health.claude_job_state(row)
    tasks = [str(t.get("label") or t.get("kind") or "?")[:80] for t in st.get("fan") or []
             if isinstance(t, dict) and not t.get("doneAt") and t.get("kind") != "todo"]
    if health.claude_liveness(row) == "busy":
        return {"state": "mid-turn", "detail": "mid-turn", "tasks": tasks}
    if health.claude_prompt_open(row, str(row.get("sessionId") or "")):
        return {"state": "question", "detail": "at an open question", "tasks": tasks}
    if work_in_flight(st):
        if only_waiters(st, slug, row.get("pid")):
            return {"state": "waiters", "detail": "between turns; only job or CI waiters in flight (they end with it, "
                                                  "the jobs run on)", "tasks": tasks}
        return {"state": "work", "detail": "between turns, with in-session work in flight: "
                                           + ("; ".join(tasks) or "background tasks"), "tasks": tasks}
    return {"state": "idle", "detail": "idle between turns", "tasks": tasks}


def blocks(state: str, through_question: bool = False) -> bool:
    return state in ("mid-turn", "work") or (state == "question" and not through_question)


def _role_bits(owner: dict) -> dict:
    """The role's ledger state, watcher and job units ({} for a seat or an unmanaged session)."""
    if owner.get("kind") != "role":
        return {}
    import health
    import watch_scope
    from ledger import Ledger, View
    from roles import ShoalSpec
    out: dict = {}
    try:
        spec = ShoalSpec.load(owner["spec"])
        view = View(Ledger(spec.sid, root=spec.ledger_dir, sync=False), spec)
        st = view.role_state(owner["slug"]) or {}
        state = st.get("state") or ("idle" if view.is_idle(owner["slug"]) else "active")
        out["role_state"] = state + (f" {st.get('sub')}" if st.get("sub") else "")
    except Exception:  # noqa: BLE001 - the preview reports what it can read
        out["role_state"] = "?"
    alive, sc = health.watcher_alive(owner["sid"], owner["slug"])
    pid = str(sc.get("pid") or "")
    w = {"pid": pid, "alive": alive}
    if alive and pid.isdigit():
        cg = watch_scope.cgroup_of(int(pid))
        w["scope"] = watch_scope.own_scope(cg)
        w["cgroup"] = cg.rsplit("/", 1)[-1]
    out["watcher"] = w
    try:
        import park
        out["jobs"] = park._running_jobs(owner["sid"], owner["slug"])
    except Exception:  # noqa: BLE001
        out["jobs"] = []
    return out


def describe_session(row: dict, owner: dict, ids: set[str], unit: str = "") -> dict:
    import park
    slug = owner.get("slug", "")
    rec = {"session": str(row.get("sessionId") or ""), "job": str(row.get("id") or ""), "name": str(row.get("name") or ""),
           "pid": row.get("pid"), "pid_start": "", "cwd": str(row.get("cwd") or ""),
           "account": str(row.get(accounts.ROW_KEY) or ""), "owner": owner or {"kind": "unmanaged"},
           "self": is_self(row, ids)}
    try:
        import claude_daemon
        rec["pid_start"] = claude_daemon._start_time(int(row.get("pid")))
    except (TypeError, ValueError):
        pass
    rec.update(classify(row, slug))
    rec.update(_role_bits(owner or {}))
    w = rec.get("watcher") or {}
    if w.get("alive") and not w.get("scope"):
        w["dies"] = bool(unit) and w.get("cgroup") == unit
    try:
        rec["clients"] = park.claude_attach_pids(types.SimpleNamespace(session=rec["session"]), row)
    except Exception:  # noqa: BLE001
        rec["clients"] = []
    return rec


def survey(svc: Service, ids: set[str] | None = None, reason: str = "") -> dict:
    """Everything the preview prints and `--go` acts on. Reads only (listings, files, /proc, `systemctl --user` queries)."""
    from backends import agents_memo
    ids = self_ids() if ids is None else ids
    plan = {"service": svc.key, "host": config.server(), "reason": reason, "at": utc(), "refusals": [], "warnings": [],
            "sessions": [], "others": [], "status": {}, "self": ""}
    why = svc.refusal()
    if why:
        plan["refusals"].append(why)
        return plan
    with agents_memo():
        plan["status"] = svc.status()
        rows = svc.sessions()
        own = owners(rows, svc.harness)
        for r in rows:
            rec = describe_session(r, own.get(str(r.get("id") or ""), {}), ids, svc.unit())
            plan["sessions"].append(rec)
            if rec["self"]:
                plan["self"] = rec["session"]
        plan["others"] = [{"session": str(r.get("sessionId") or ""), "job": str(r.get("id") or ""), "pid": r.get("pid"),
                           "name": str(r.get("name") or "")} for r in svc.others()]
    stt = plan["status"]
    if not stt.get("installed"):
        plan["refusals"].append(f"{stt.get('unit') or 'the daemon unit'} is not installed: run `shoal claude-daemon "
                                f"install` first, so a new daemon starts in a known place and not on demand in a client")
    elif stt.get("daemon") and not stt["daemon"].get("service"):
        plan["warnings"].append(f"the daemon runs on demand outside {stt['unit']} ({stt['line']}): the replacement "
                                f"starts the unit's own")
    if locked(svc.key):
        plan["refusals"].append(f"another host-restart of {svc.key} is running (lock {lock_path(svc.key)})")
    if plan["self"]:
        plan["warnings"].append(f"the caller's own session {plan['self'][:8]} is a worker of this daemon: `--go` runs as a "
                                f"transient user unit outside the daemon's cgroup, resumes this session with the rest, "
                                f"and this session ends its turn at once")
    try:
        import priority
        prio = priority.read_local()
    except Exception:  # noqa: BLE001
        prio = None
    if prio:
        mine = [s["owner"].get("label") for s in plan["sessions"] if s["owner"].get("kind") == "role"
                and priority.privileged(prio, s["owner"].get("slug", ""))]
        plan["warnings"].append(f"a priority window is on here: {priority.describe(prio)}. It protects "
                                f"{prio.get('owner')}'s GPU and heavy CPU work, whose jobs run on through the restart"
                                + (f"; its own sessions here ({', '.join(mine)}) are stopped and resumed too" if mine else ""))
    win = maintenance.read_local()
    if win:
        plan["warnings"].append(f"a host maintenance window is on: {maintenance.describe(win)}")
    svc_win = maintenance.read_services().get(svc.key)
    if svc_win:
        plan["warnings"].append(f"a service window for {svc.key} is already on ({maintenance.describe_service(svc_win)}): "
                                f"an earlier run may not have finished")
    for path, st in unfinished(svc.key):
        plan["warnings"].append(f"an earlier run did not finish ({st.get('phase')} at {st.get('updated')}): "
                                f"`shoal host-restart --resume-from {path}`")
    return plan


# ---- the state file -----------------------------------------------------------------------------------

def state_path(service: str, stamp: str) -> str:
    return os.path.join(run_root(), f"{_slug(service)}-{stamp}.json")


def save_state(path: str, st: dict) -> None:
    st["updated"] = utc()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as fh:
        json.dump(st, fh, indent=1)
    os.replace(path + ".tmp", path)


def load_state(path: str) -> dict:
    with open(path) as fh:
        st = json.load(fh)
    if not isinstance(st, dict) or not st.get("service"):
        raise ValueError(f"{path} is not a host-restart state file")
    return st


def unfinished(service: str) -> list[tuple[str, dict]]:
    import glob
    out = []
    for p in sorted(glob.glob(os.path.join(run_root(), _slug(service) + "-*.json"))):
        try:
            st = load_state(p)
        except (OSError, ValueError):
            continue
        if st.get("phase") not in ("done", "aborted", "refused"):
            out.append((p, st))
    return out


# ---- what --go does ----------------------------------------------------------------------------------

def steps(plan: dict, a) -> list[str]:
    n = len(plan["sessions"])
    unit = plan["status"].get("unit") or "the unit"
    out = []
    if plan["self"] and not os.environ.get(DETACHED_VAR):
        out.append(f"run as a transient user unit shoal-host-restart-{_slug(plan['service'].split(':', 1)[1])}-<stamp> "
                   f"(log under {run_root()}); this session ends its turn")
    out.append(f"open a service maintenance window for {plan['service']} on {plan['host']} (until the drain deadline "
               f"plus {REPLACE_BUDGET_S // 60} min): {n} session(s) hold their wakes, health holds their ladders, jobs run on")
    if getattr(a, "checkpoint", False):
        out.append("ask each role and seat for a restart-ready checkpoint (the same session is resumed with its context)")
    out.append(f"wait up to {a.wait_seconds}s until every session is between turns"
               + ("" if getattr(a, "through_question", False) else "; a session at an open question holds it")
               + "; at the deadline release the window and stop nothing")
    out.append(f"record the session list, stop {unit}'s supervisor, then the daemon (`claude daemon stop --any`), and "
               f"verify every worker ended")
    out.append(f"start {unit} and wait for a new daemon of origin foreground in its cgroup")
    out.append("resume each recorded session by its id with a note, verify a live worker, re-arm any dead watcher")
    out.append("release the window; record each session's outcome in its shoal's ledger and in telemetry")
    return out


def render(plan: dict, a) -> str:
    st = plan["status"]
    lines = [f"host-restart preview: {plan['service']} on {plan['host']}"
             + (f" (reason: {plan['reason']})" if plan.get("reason") else "")]
    if st:
        lines.append(f"service: {st.get('unit') or '?'} ({'installed' if st.get('installed') else 'NOT installed'}"
                     + (f", {st['active']}" if st.get("active") else "") + f"); {st.get('line', '')}")
    lines.append(f"sessions that are workers of it: {len(plan['sessions'])}")
    for s in plan["sessions"]:
        o = s["owner"]
        who = {"role": f"role {o.get('label')}", "seat": f"seat {o.get('label')}"}.get(o.get("kind"),
                                                                                         f"unmanaged {s['name'] or '-'}")
        bits = [f"job {s['job'] or '?'}", s["detail"]]
        if s.get("role_state"):
            bits.append(f"ledger {s['role_state']}")
        w = s.get("watcher")
        if w is not None:
            if not w.get("alive"):
                bits.append("watcher NOT RUNNING (re-armed after)")
            elif w.get("scope"):
                bits.append(f"watcher pid {w['pid']} in {w['scope']} (survives)")
            else:
                bits.append(f"watcher pid {w['pid']} NOT in a scope of its own (cgroup {w.get('cgroup') or '?'}"
                            + ("; dies with the daemon's cgroup, re-armed after)" if w.get("dies") else ")"))
        if s.get("jobs"):
            bits.append(f"{len(s['jobs'])} job unit(s) (survive)")
        if s.get("clients"):
            bits.append(f"attached client pid(s) {', '.join(map(str, s['clients']))} (detached by the stop)")
        if s["self"]:
            bits.append("THIS SESSION")
        lines.append(f"  {who}: " + "; ".join(bits))
    for o in plan["others"]:
        lines.append(f"  interactive {o['name'] or o['job']}: pid {o['pid']}, a terminal session, not a background "
                     f"worker: left alone")
    blocked = [s for s in plan["sessions"] if blocks(s["state"], getattr(a, "through_question", False))]
    if blocked:
        lines.append("would hold the drain now: " + "; ".join(
            f"{s['owner'].get('label') or s['job']} ({s['detail']})" for s in blocked))
    lines += [f"REFUSED: {r}" for r in plan["refusals"]]
    lines += [f"WARNING: {w}" for w in plan["warnings"]]
    if not plan["refusals"]:
        lines.append("what --go would do:")
        lines += [f"  {i}. {x}" for i, x in enumerate(steps(plan, a), 1)]
    return "\n".join(lines)


def checkpoint_text(service: str, host: str, reason: str, at: str) -> str:
    return (f"Operator-requested service restart: the {service} service on {host} is about to be replaced ({reason}). "
            f"THIS SAME SESSION will be resumed with its context once the service is back: it is not a handoff, and "
            f"nothing starts fresh. Make it safe to stop between turns: refresh your start doc and companion log so "
            f"nothing lives only in this turn, keep your queue, blockers, grants-needed and waits recorded, and set "
            f"`Last updated: <UTC>` at or after {at}. Stop every in-session background task or monitor you hold (a CI "
            f"watch, a shell): your waits stay recorded and shoal watches them, but a task still running holds the "
            f"restart. A role ends at an idle or waiting boundary with `queue --restart-ready`; then stop this turn. "
            f"Do not restart yourself.")


def resume_text(rec: dict, plan: dict, log: str = "") -> str:
    from backends import QUESTION_CLOSED_NOTE
    o = rec["owner"]
    text = (f"SERVICE RESTARTED: the {plan['service']} service on {plan['host']} was replaced at {utc()} "
            f"({plan.get('reason') or 'no reason given'}). This session was stopped between turns and resumed with its "
            f"context; nothing was handed off. Any in-session background task it held (a waiter, a monitor, a shell) "
            f"ended with it, so re-check your waits and re-arm only what they do not cover (jobs ran on). ")
    if o.get("kind") == "role":
        text += f"Run `shoal next --shoal {o['sid']} --slug {o['slug']}` and act on it."
    if rec.get("self"):
        text += f" You started this host-restart; its log is {log or 'under ' + run_root()}."
    return (QUESTION_CLOSED_NOTE if rec.get("question") else "") + text


def drain(svc: Service, plan: dict, a, deadline: float, log=say) -> list[str]:
    """Wait until every worker is between turns on two passes in a row ([]), or the deadline passes (the blockers).
    New workers seen meanwhile join the plan. With --checkpoint each role and seat is asked first (`request`)."""
    from backends import claude_find, agents_memo
    by_job = {s["job"]: s for s in plan["sessions"]}
    clean, last_said = 0, ""
    while True:
        with agents_memo():
            rows = svc.sessions()
            fresh = owners(rows, svc.harness) if any(str(r.get("id") or "") not in by_job for r in rows) else {}
            for r in rows:
                j = str(r.get("id") or "")
                if j not in by_job:
                    rec = describe_session(r, fresh.get(j, {}), {plan["self"]} if plan.get("self") else set(), svc.unit())
                    plan["sessions"].append(rec)
                    by_job[j] = rec
                    log(f"  a new worker joined: {rec['owner'].get('label') or rec['job']}")
            blockers = []
            for rec in plan["sessions"]:
                row = claude_find(rows, rec["session"], rec["job"])
                if row is None:
                    rec["gone"] = True  # its worker ended by itself: nothing runs to stop, nothing to resume
                    continue
                rec.pop("gone", None)
                c = classify(row, rec["owner"].get("slug", ""))
                rec.update(c)
                label = rec["owner"].get("label") or rec["job"]
                if getattr(a, "checkpoint", False) and rec["owner"].get("kind") in ("role", "seat") and not rec["self"]:
                    if not rec.get("requested_at"):
                        if blocks(c["state"], getattr(a, "through_question", False)):
                            blockers.append(f"{label}: {c['detail']} (its checkpoint request waits)")
                            continue
                        ch = request_checkpoint(rec, plan, a)
                        if rec.get("request_said") != ch:
                            rec["request_said"] = ch
                            log(f"  checkpoint request to {label}: {ch}")
                        if ch.startswith(("resume", "stop+")):
                            rec["requested_at"] = _now()
                        blockers.append(f"{label}: checkpoint requested")
                        continue
                    if not checkpointed(rec, row, c):
                        blockers.append(f"{label}: checkpointing ({c['detail']})")
                        continue
                if blocks(c["state"], getattr(a, "through_question", False)):
                    blockers.append(f"{label}: {c['detail']}")
                elif c["state"] == "question":
                    rec["question"] = True
                elif c["state"] == "waiters":
                    rec["waiters"] = True
        if not blockers:
            clean += 1
            if clean >= 2:
                return []
        else:
            clean = 0
            said = "; ".join(blockers)
            if said != last_said:
                log(f"{utc()} waiting ({int(deadline - _now())}s left): {said}")
                last_said = said
        if _now() >= deadline:
            return blockers
        _sleep(POLL_S if blockers else min(POLL_S, 5.0))


def request_checkpoint(rec: dict, plan: dict, a) -> str:
    """Deliver the checkpoint request to one role or seat, past its held watcher (the protocol's own wake)."""
    text = checkpoint_text(plan["service"], plan["host"], plan.get("reason") or "", utc())
    o = rec["owner"]
    through = bool(getattr(a, "through_question", False)) and rec.get("state") == "question"
    try:
        from backends import get as get_backend
        if o.get("kind") == "seat":
            # as an operator handoff asks a seat (handoff_flow.standalone_handoff): straight to its session, past the
            # window that holds its mail wakes, and through its open question only with --through-question
            sys.path.insert(0, os.path.join(HERE, "ui"))
            import handover
            spec, role = handover._pseudo({"label": o["label"], "session": rec["session"]})
        else:
            from roles import ShoalSpec
            spec = ShoalSpec.load(o["spec"])
            role = spec.role(o["slug"])
            if role is None:
                return "not delivered: the role left its spec"
        return get_backend("claude").deliver(spec, role, rec["session"], text, through_question=through)
    except Exception as exc:  # noqa: BLE001 - a failed request is retried at the next pass
        return f"FAILED ({str(exc)[:160]})"


def checkpointed(rec: dict, row: dict, c: dict) -> bool:
    """A session asked for its checkpoint has taken a turn since and ended it: between turns, its job state written after
    the request, and at least CHECKPOINT_MIN_S gone by (a resumed turn takes a moment to start). A role that wrote
    `queue --restart-ready` since counts at once."""
    if blocks(c["state"]) or _now() - rec["requested_at"] < CHECKPOINT_MIN_S:
        return False
    o = rec["owner"]
    if o.get("kind") == "role":
        try:
            from ledger import Ledger, View
            from roles import ShoalSpec
            spec = ShoalSpec.load(o["spec"])
            led = Ledger(spec.sid, root=spec.ledger_dir, sync=False)
            q = View(led, spec).current_queue(o["slug"]) or {}
            if q.get("restart_ready") and maintenance._epoch(q.get("ts", "")) and \
                    maintenance._epoch(q["ts"]) >= rec["requested_at"] - 1:
                return True
        except Exception:  # noqa: BLE001
            pass
    import health
    age = health.claude_job_state(row).get("_age_s")
    return age is not None and _now() - float(age) > rec["requested_at"]


def _window(plan: dict, state: str, until: str = "", note: str = "") -> int:
    return maintenance.set_service(plan["host"], plan["service"], state, until, note, by="user", say=say)


def record(plan: dict, phase: str, outcome: str, log=say) -> None:
    """Each affected shoal's ledger gets one msg to `user` (kind info) with its sessions' outcomes, and telemetry a line;
    the host's run history gets the whole record."""
    from ledger import Ledger, SYSTEM_WRITER
    from roles import ShoalSpec
    per: dict[str, list[dict]] = {}
    for s in plan["sessions"]:
        if s["owner"].get("kind") == "role":
            per.setdefault(s["owner"]["spec"], []).append(s)
    for path, recs in per.items():
        try:
            spec = ShoalSpec.load(path)
            parts = "; ".join(f"{s['owner']['slug']}: {s.get('outcome') or phase}" for s in recs)
            text = (f"host-restart of {plan['service']} on {plan['host']} ({plan.get('reason') or 'no reason'}): "
                    f"{outcome}. {parts}")
            Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "msg", to="user", kind="info", text=text[:900])
            from watchers import shoal_emit
            shoal_emit(spec.sid, "host-restart", "script", "watch_event", kind="host-restart", service=plan["service"],
                       host=plan["host"], phase=phase, note=text[:300])
        except Exception as exc:  # noqa: BLE001 - the record never undoes what was done
            log(f"WARNING: could not record the outcome in {path}: {str(exc)[:160]}")
    try:
        os.makedirs(run_root(), exist_ok=True)
        with open(os.path.join(run_root(), "history.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": utc(), "service": plan["service"], "host": plan["host"], "phase": phase,
                                 "outcome": outcome, "reason": plan.get("reason", ""),
                                 "sessions": [{"job": s["job"], "owner": s["owner"].get("label") or "unmanaged",
                                               "outcome": s.get("outcome", "")} for s in plan["sessions"]]}) + "\n")
    except OSError:
        pass


def replace_and_resume(svc: Service, plan: dict, st: dict, path: str, log=say, logfile: str = "") -> int:
    """Steps 4 and 5 from a recorded session list (also what --resume-from runs). 0 when every session runs again."""
    recs = [s for s in plan["sessions"] if not s.get("gone")]
    if st.get("phase") in ("recorded", "stopping"):
        st["phase"] = "stopping"
        save_state(path, st)
        log(f"{utc()} stopping {svc.key}: {svc.stop_all()}")
        left = svc.verify_stopped(recs)
        for s in left:
            s["outcome"] = "its worker did not end at the daemon's stop: left running, not resumed"
            s["survived"] = True
        log(f"{utc()} " + ("every worker ended" if not left else
                           f"STILL RUNNING after {STOP_WAIT_S:g} s: {', '.join(s['job'] for s in left)}"))
        st["phase"] = "stopped"
        save_state(path, st)
    if st.get("phase") == "stopped":
        ok, line = svc.start()
        log(f"{utc()} {'started' if ok else 'START FAILED'}: {line}")
        st["start"] = line
        st["phase"] = "resuming"
        save_state(path, st)
    for s in recs:
        if s.get("survived") or s.get("live"):
            continue
        ch = svc.resume(s, resume_text(s, plan, logfile), anchor=s["owner"].get("dir", ""))
        s["resume"] = ch
        log(f"{utc()} resume {s['owner'].get('label') or s['job']}: {ch}")
        save_state(path, st)
    waited = 0.0
    while True:
        todo = [s for s in recs if not s.get("survived") and not s.get("live") and not str(s.get("resume", "")).startswith("FAILED")]
        for s in todo:
            if svc.live(s):
                s["live"] = True
        if not [s for s in todo if not s.get("live")] or waited >= RESUME_VERIFY_S:
            break
        _sleep(2.0)
        waited += 2.0
    import health
    from roles import ShoalSpec
    for s in recs:
        if s.get("survived"):
            continue
        if not s.get("live"):
            s["outcome"] = f"NOT RESUMED ({s.get('resume') or 'no live worker'}): health recovery owns it from here"
            continue
        s["outcome"] = "resumed" + (" (its open question closed)" if s.get("question") else "")
        if s["owner"].get("kind") == "role":
            try:
                alive, _ = health.watcher_alive(s["owner"]["sid"], s["owner"]["slug"])
                if not alive:
                    spec = ShoalSpec.load(s["owner"]["spec"])
                    ch = health.rearm_watcher(spec, spec.role(s["owner"]["slug"]), {}, False)
                    s["outcome"] += f"; watcher {ch or 'dead (its next wake re-arms it)'}"
            except Exception as exc:  # noqa: BLE001
                s["outcome"] += f"; watcher re-arm failed ({str(exc)[:80]})"
        log(f"{utc()} {s['owner'].get('label') or s['job']}: {s['outcome']}")
    bad = [s for s in recs if not s.get("outcome", "").startswith("resumed")]
    st["phase"] = "releasing"
    save_state(path, st)
    _window(plan, "off")
    outcome = (f"done: {len(recs) - len(bad)} of {len(recs)} session(s) resumed"
               + (f"; {len(bad)} not: " + ", ".join(s['owner'].get('label') or s['job'] for s in bad) if bad else ""))
    record(plan, "done", outcome, log)
    st["phase"], st["outcome"] = "done", outcome
    save_state(path, st)
    log(f"{utc()} {outcome}; window released")
    return 0 if not bad else 1


def detach_argv(plan: dict, a, stamp: str) -> tuple[list[str], str, str]:
    """(argv, unit, log) of the transient user unit that runs `--go` outside the daemon's cgroup."""
    acct = plan["service"].split(":", 1)[1]
    unit = f"shoal-host-restart-{_slug(acct)}-{stamp}"
    log = os.path.join(run_root(), unit + ".log")
    cmd = [sys.executable, os.path.join(HERE, "cli.py"), "host-restart", "--service", plan["service"], "--go",
           "--reason", a.reason, "--wait-seconds", str(a.wait_seconds), "--log", log]
    if plan.get("self"):
        cmd += ["--self-session", plan["self"]]
    cmd += [f for f, on in (("--checkpoint", a.checkpoint), ("--through-question", a.through_question)) if on]
    argv = ["systemd-run", "--user", "--unit", unit, "--collect", "--quiet",
            "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}", "-E", f"{DETACHED_VAR}=1"]
    argv += [f"-E{k}={os.environ[k]}" for k in UNIT_ENV if os.environ.get(k)]
    # host settings, never credentials: a unit's environment is on its command line and in the journal
    argv += [f"-E{k}={v}" for k, v in sorted(os.environ.items()) if k.startswith("SHOAL_") and k != "SHOAL_SELF_SESSION"
             and k != DETACHED_VAR and not any(w in k for w in ("TOKEN", "SECRET", "KEY", "PASS"))]
    return argv + cmd, unit, log


def detach(plan: dict, a) -> int:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(_now()))
    argv, unit, log = detach_argv(plan, a, stamp)
    os.makedirs(run_root(), exist_ok=True)
    r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        say(f"ERROR: could not start {unit}: {(r.stdout + r.stderr).strip()[-300:]}")
        return 2
    say(f"host-restart of {plan['service']} runs as {unit}; progress log: {log} (`journalctl --user -u {unit}` too)."
        + (" This session is a worker of the daemon being replaced: END THIS TURN NOW. It is resumed with its context, "
           "and a note, once the daemon is back." if plan.get("self") else ""))
    return 0


def go(svc: Service, a) -> int:
    ids = self_ids()
    if a.self_session:
        ids = {a.self_session}
    plan = survey(svc, ids, a.reason)
    if plan["refusals"]:
        say("\n".join(f"REFUSED: {r}" for r in plan["refusals"]))
        return 1
    if (plan["self"] or a.detach) and not os.environ.get(DETACHED_VAR):
        return detach(plan, a)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(_now()))
    path = state_path(svc.key, stamp)
    os.makedirs(run_root(), exist_ok=True)
    with open(lock_path(svc.key), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say(f"REFUSED: another host-restart of {svc.key} is running")
            return 1
        for w in plan["warnings"]:
            if "caller's own session" not in w:
                say(f"WARNING: {w}")
        st = {"service": svc.key, "host": plan["host"], "reason": a.reason, "started": utc(), "phase": "hold",
              "log": a.log or "", "plan": plan}
        save_state(path, st)
        say(f"{utc()} host-restart {svc.key} on {plan['host']}: {len(plan['sessions'])} session(s); state {path}")
        deadline = _now() + a.wait_seconds
        until = utc(deadline + REPLACE_BUDGET_S)
        if _window(plan, "on", until, f"host-restart: {a.reason}"):
            st["phase"] = "refused"
            save_state(path, st)
            return 2
        say(f"{utc()} service window on until {until}; draining (up to {a.wait_seconds}s)")
        st["phase"] = "draining"
        save_state(path, st)
        blockers = drain(svc, plan, a, deadline)
        if blockers:
            _window(plan, "off")
            outcome = "aborted at the drain deadline, nothing stopped: " + "; ".join(blockers)
            record(plan, "aborted", outcome)
            st["phase"], st["outcome"] = "aborted", outcome
            save_state(path, st)
            say(f"{utc()} ABORTED: {outcome}. The window is released")
            return 1
        st["phase"] = "recorded"
        st["sessions"] = [{"owner": s["owner"], "session": s["session"], "job": s["job"], "account": s["account"],
                           "cwd": s["cwd"]} for s in plan["sessions"] if not s.get("gone")]
        save_state(path, st)
        say(f"{utc()} drained; recorded {len(st['sessions'])} session(s)")
        return replace_and_resume(svc, plan, st, path, logfile=a.log or "")


def resume_from(a) -> int:
    try:
        st = load_state(a.resume_from)
    except (OSError, ValueError) as exc:
        say(f"ERROR: {exc}")
        return 1
    plan = st["plan"]
    harness, _, acct = st["service"].partition(":")
    svc = adapter(harness, accounts.normalize(harness, acct) if harness in accounts.HOME_VARS else acct)
    with open(lock_path(svc.key), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say(f"REFUSED: another host-restart of {svc.key} is running")
            return 1
        if st.get("phase") in ("done", "aborted", "refused"):
            say(f"{a.resume_from}: already {st['phase']} ({st.get('outcome', '')})")
            return 0
        if st.get("phase") in ("hold", "draining"):
            _window(plan, "off")
            st["phase"], st["outcome"] = "aborted", "resumed from its state file before anything was stopped: released"
            save_state(a.resume_from, st)
            record(plan, "aborted", st["outcome"])
            say(st["outcome"])
            return 0
        if st.get("phase") in ("resuming", "releasing") and svc.holder() is None:
            st["phase"] = "stopped"  # the daemon is not back: start it before the resumes
        say(f"{utc()} resuming {a.resume_from} from phase {st['phase']}")
        return replace_and_resume(svc, plan, st, a.resume_from, logfile=st.get("log", ""))


def remote(a) -> int:
    args = ["host-restart", "--service", a.service]
    if a.reason:
        args += ["--reason", a.reason]
    if a.go:
        args += ["--go", "--detach", "--wait-seconds", str(a.wait_seconds)]
        args += [f for f, on in (("--checkpoint", a.checkpoint), ("--through-question", a.through_question)) if on]
    elif a.json:
        args.append("--json")
    rc, out = maintenance._remote(a.host, args, timeout=120)
    say(out)
    return rc


def cmd(a) -> int:
    if a.resume_from:
        return resume_from(a)
    if not a.service:
        say("ERROR: host-restart needs --service <harness>:<account> (or --resume-from <state file>)")
        return 1
    if a.go and not a.reason:
        say("ERROR: --go needs --reason (it is recorded, and told to every resumed session)")
        return 1
    if not 1 <= a.wait_seconds <= 86400:
        say("ERROR: --wait-seconds must be between 1 and 86400")
        return 1
    if a.host and a.host != config.server():
        return remote(a)
    try:
        key = maintenance.parse_service(a.service)
    except ValueError as exc:
        say(f"ERROR: {exc}")
        return 1
    harness, _, acct = key.partition(":")
    svc = adapter(harness, accounts.normalize(harness, acct) if harness in accounts.HOME_VARS else acct)
    if a.go:
        return go(svc, a)
    plan = survey(svc, None, a.reason)
    if a.json:
        print(json.dumps(dict(plan, steps=[] if plan["refusals"] else steps(plan, a)), indent=1, default=str))
        return 1 if plan["refusals"] else 0
    say(render(plan, a))
    if plan["self"] and not plan["refusals"]:
        argv = detach_argv(plan, types.SimpleNamespace(reason=a.reason or "<reason>", wait_seconds=a.wait_seconds,
                                                       checkpoint=a.checkpoint, through_question=a.through_question),
                           "<stamp>")[0]
        say("the transient unit --go would start: " + shlex.join(argv))
    return 1 if plan["refusals"] else 0


def add_parser(sub) -> None:
    import argparse
    p = sub.add_parser("host-restart", help="replace a host service (a Claude account's daemon) between turns and resume "
                                            "every session it ends; previews unless --go")
    p.add_argument("--service", default="", help="<harness>:<account>, e.g. claude:<account> (a bare harness: its default)")
    p.add_argument("--host", default="", help="run it on this host (a route name) over ssh; default this host")
    p.add_argument("--reason", default="", help="why (required with --go; recorded and told to every resumed session)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--preview", action="store_true", help="show what would happen and change nothing (the default)")
    g.add_argument("--go", action="store_true", help="run the protocol")
    p.add_argument("--wait-seconds", type=int, default=DEFAULT_WAIT_S,
                   help=f"how long the drain waits for every session to be between turns (default {DEFAULT_WAIT_S})")
    p.add_argument("--checkpoint", action="store_true", help="ask each role and seat for a restart-ready checkpoint first")
    p.add_argument("--through-question", action="store_true",
                   help="a session at an open question does not hold the drain: it is resumed with the question closed")
    p.add_argument("--detach", action="store_true", help="--go: run as a transient user unit even when this session is "
                                                         "not a worker of the daemon (what --host uses)")
    p.add_argument("--resume-from", default="", help="a run's state file: finish it (or release it, before any stop)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--self-session", default="", help=argparse.SUPPRESS)
    p.add_argument("--log", default="", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd)
