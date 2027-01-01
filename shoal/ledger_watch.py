#!/usr/bin/env python3
"""The one session watcher every role arms: `shoal ledger-watch`.

Every INTERVAL seconds: pull the ledger (git fetch + rebase; a failed fetch
is tolerated, five in a row is an instrument failure -> exit 2), fold it,
and compute what needs THIS role's attention:
  - open offers addressed to it or `*` (not declined by it),
  - msgs to it or `*` (not its own),
  - a foreign claim on an item it holds (claim lost / contested),
  - a withdraw of an item it holds or was offered,
  - board candidates when fill=self and its queue is empty (checked every
    BOARD_INTERVAL, not every tick); from a digest, only strong ones (a weak
    or declined-earlier candidate waits in `next`).
Each event id is delivered at most once (sidecar `delivered=`); nothing
else wakes the session. On a wake the watcher fires ONE wake adapter and
exits — the session re-arms as its first act after acting:
  --wake exit             print the summary, exit 0 (Claude background command / Monitor)
  --wake send:<session>   `openchamber session send` LEDGER-WAKE to that id, then exit 0
  --wake direct           Claude, detached: resume the session directly (stop and resume when
                          it is idle at its prompt); `relay` is read as `direct`
  --wake print            same as exit, but keep looping (operator terminal)
Test mode (`--test`) fires the adapter once with LEDGER-WAKE-TEST and
exits: arming counts only after the test wake is seen in-transcript.

Sidecar: /tmp/<id>/ledger-watch-<slug>.state (session_id=, pid=,
armed_utc=, delivered=<comma ids, oldest first, the newest 400 and any still actionable>, fetch_fail=, last_tick=,
last_wake=). While a detached watcher holds new events for a person at the
session (an interactive client attached to an exec session, or a Claude
session at an open question) it also records held_since=, held_reason=
(`attached:<pid>` or `question`), held_events= and held_client=, and at an
open question with a `claude attach` client held_pid= and held_pid_since=;
they are cleared once it delivers, or once nothing is held. `health` pages a
hold for an attached client once (`wakes-held`), and one at an open question
with a client attached while the maintainer is offline to the operator seats
(`question-attached`); `next --peek` and `show` print it.
While a live Claude session cannot take a direct wake (`deferred`: its own
background work is in flight, say) it records deferred_since=, deferred_why=,
deferred_events= and deferred_tries=, and from the first deferral for
background work deferred_work_since= (deferred_work=1 while that is the reason
now); `health` pages a long one (`wakes-deferred`). The log says the events are
held when it starts, then once each DEFER_SAY_MIN.
A persistent watcher also records scope= (the `shoal-watch-*.scope` it moved
into, watch_scope.py) or scope_note= (why it runs where it started).
"""
from __future__ import annotations

import contextlib
import datetime
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "telemetry"))
from ledger import OFFER_WRITERS  # noqa: E402

from ledger import Ledger, LedgerError, View, fmt_item, item_key, short  # noqa: E402
from roles import ShoalSpec, canon_wake, find_spec, is_detached_wake, mail_read_since, retired_text, state_dir  # noqa: E402
import config  # noqa: E402
import offline_return  # noqa: E402
import request_nudge  # noqa: E402
import wake_economy  # noqa: E402

TOOL_PATH = config.tool_path()
_ENV = config.tool_env()
DELIVERED_CAP = 400


def sidecar_path(sid: str, slug: str) -> str:
    return os.path.join(state_dir(sid), f"ledger-watch-{slug}.state")


def load_sidecar(path: str) -> dict[str, str]:
    d: dict[str, str] = {}
    try:
        with open(path) as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    d[k.strip()] = v.strip()
    except OSError:
        pass
    return d


def save_sidecar(path: str, d: dict[str, str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        for k, v in d.items():
            fh.write(f"{k}={v}\n")
    os.replace(tmp, path)


def _same_session(a: str, b: str) -> bool:
    a, b = (a or "").strip(), (b or "").strip()
    return bool(a and b and (a == b or a.startswith(b) or b.startswith(a) or a[:8] == b[:8]))


def _superseded(session: str, spec_session: str, rec_session: str = "") -> bool:
    """True when `session` is positively the replaced session: the spec binds another, and this role's
    restart record names `session` as the one it replaced (measured 2026-12-10: a context restart
    launched the successor while an attached client kept the old worker; the old session re-armed this
    watcher bound to itself and worked beside the successor). A mismatch without that record is not
    refused: a new session arms before the restart persists the spec, and a Claude session rebinds its
    own id over a foreign `--session` (both measured)."""
    return bool(session and spec_session and not _same_session(session, spec_session)
                and rec_session and _same_session(session, rec_session))


def _restart_record_session(sid: str, slug: str) -> str:
    """The session this role's last context restart record names as the one it replaces ('' when none)."""
    import json as _json
    try:
        d = _json.load(open(os.path.join(state_dir(sid), f"context-restart-{slug}.json")))
        return str(d.get("session") or "") if isinstance(d, dict) else ""
    except (OSError, ValueError):
        return ""


def _exit_verdict(path: str, sc: dict[str, str], verdict: str) -> None:
    """Record a designed exit for THIS pid, so a later dead pid without one reads as
    killed (the verdict-line control, readme §4; the health quorum and kill-audit consume it)."""
    sc["exit"] = f"{os.getpid()} {verdict} {now_iso()}"
    save_sidecar(path, sc)
    print(f"{now_iso()} VERDICT {verdict} (pid {os.getpid()})")


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_RESOLVED_SEEN: set[str] = set()  # wait keys seen resolved on an earlier tick (the waittargets grace)
_ALERTS_SEEN: set[str] = set()  # runs with unreported job alerts on an earlier tick (the same grace)


def job_alert_wakes(sid: str, slug: str, target: str, sub: str) -> list[tuple[str, str]]:
    """A wake for alerts of the job a role waits on (`job run --alert-re/--stall-min`, jobs.py) that no waiter has
    reported, while the job still runs. Emitted on the second tick that sees them, like a resolved wait, so a session's
    own `job wait` reports first; a delivered wake marks them reported (mark_alert_wakes), so the role's re-armed
    `job wait` continues after them. The grace runs from the last alert reported, not the newest one: a job that keeps
    failing writes a new alert every tick, and a grace restarted by each one never ended (measured 2026-12-16: six
    alerts in nine minutes, no wake)."""
    import json as _json
    import jobs
    ref = target[len("job:"):]
    unit = ref.removesuffix(".service") if ref.startswith("shoal-") else jobs.find_unit(sid, slug, ref)
    try:
        with open(jobs.paths(sid, unit)["meta"]) as fh:
            meta = _json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(meta, dict) or not meta.get("alert"):
        return []
    host = jobs.job_host(sid, unit)
    alerts = jobs.job_alerts(sid, unit, meta, jobs.remote_state_cached(host, unit) if host else None)
    new = jobs.new_alerts(sid, unit, meta, alerts)
    if not new:
        return []
    started = meta.get("started_utc", "")
    grace = f"{unit}@{started}>{jobs.alert_seen(sid, unit, started)}"
    if grace not in _ALERTS_SEEN:
        _ALERTS_SEEN.add(grace)
        return []
    key = f"jobalert:{unit}@{started}#{new[-1]['n']}"
    return [(key, f"JOB-ALERT {target} ({len(new)} new; the job is still running): {short(jobs.alert_text(new[-1]), 300)}"
                  f": your {sub} wait still holds; act on it (stop the job, fix and re-run, or keep waiting), "
                  f"then write one `queue`")]


def mark_alert_wakes(sid: str, ids: list[str]) -> None:
    """Record the job alerts a delivered wake carried as reported (see job_alert_wakes)."""
    import jobs
    for i in ids:
        if not i.startswith("jobalert:"):
            continue
        rest, _, n = i[len("jobalert:"):].rpartition("#")
        unit, _, started = rest.partition("@")
        if n.isdigit() and unit:
            jobs.mark_alert_seen(sid, unit, started, int(n))


OWN_END_GRACE_S = 300.0      # a session's own waiter, or its running turn, goes first
OWN_OK_GRACE_S = 600.0       # the same for one that ended well: most of those were within a turn
OWN_FAIL_NOTE_S = (120.0, 1800.0)  # a failure is shown to a running turn this long after it, from and to
OWN_END_WINDOW_S = 6 * 3600.0  # older ends are history, whatever the role wrote since
OWN_REMOTE_START_S = 3 * 86400.0  # a job on another host started longer ago is not asked about
_REMOTE_OVER: set[str] = set()  # runs (`unit@started`) on another host seen ended: never asked about again


def _own_jobs_ended(sid: str, slug: str, waited: str, now: float,
                    grace_s: float = OWN_END_GRACE_S) -> list[tuple[float, str, str, dict]]:
    """[(end, unit, rc, meta)] of the role's own jobs that ended between `grace_s` and OWN_END_WINDOW_S ago, oldest first,
    without the `waited` one: here, on the hosts their records here name (one ssh read a minute for all of them, only
    while one is not known to have ended), and those the role started on another pool host by ssh to that host's own `job
    run`, which have no record here (jobs.far_ended: one read a minute for all roles; their meta has a `far` host)."""
    import json as _json
    import jobs
    prefix = jobs.unit_name(sid, slug, "")

    def meta_of(unit: str) -> dict:
        try:
            with open(jobs.paths(sid, unit)["meta"]) as fh:
                m = _json.load(fh)
        except (OSError, ValueError):
            return {}
        return m if isinstance(m, dict) and m.get("slug") == slug else {}  # `<slug>-` may begin another role's slug

    def recent(end: float) -> bool:
        return grace_s <= now - end <= OWN_END_WINDOW_S

    out, away = [], {}
    try:
        with os.scandir(jobs.paths(sid, "x")["sdir"]) as entries:
            files = {e.name: e.stat().st_mtime for e in entries
                     if e.name.startswith(prefix) and e.name.endswith((".rc", ".json"))}
    except OSError:
        return []
    for name, mtime in files.items():
        unit, _, ext = name.rpartition(".")
        if unit == waited:
            continue
        if ext == "rc" and recent(mtime):
            meta = meta_of(unit)
            if meta and not jobs.job_host(sid, unit):
                try:
                    with open(jobs.paths(sid, unit)["rc"]) as fh:
                        out.append((mtime, unit, fh.read().strip(), meta))
                except OSError:
                    pass
        elif ext == "json" and now - mtime <= OWN_REMOTE_START_S:
            host = jobs.job_host(sid, unit)
            if host:
                meta = meta_of(unit)
                if meta and f"{unit}@{meta.get('started_utc', '')}" not in _REMOTE_OVER:
                    away.setdefault(host, {})[unit] = meta
    for host, units in away.items():
        ends = jobs.remote_ends(host, prefix, OWN_REMOTE_START_S)
        for unit, meta in units.items():
            end, rc = ends.get(unit, (0.0, ""))
            started = str(meta.get("started_utc", ""))
            if not end or utc_at(end) < started:  # still running, or the files of an earlier run of that name
                continue
            if recent(end):
                out.append((end, unit, rc, meta))
            elif now - end > OWN_END_WINDOW_S:
                _REMOTE_OVER.add(f"{unit}@{started}")
    for x in jobs.far_ended(sid, OWN_END_WINDOW_S):
        end = float(x.get("end") or 0)
        if x.get("slug") == slug and x["unit"] != waited and recent(end) and utc_at(end) >= str(x.get("started_utc") or ""):
            out.append((end, x["unit"], str(x.get("rc") or ""), dict(x, far=x["host"])))
    return sorted(out, key=lambda x: x[:2])


def utc_at(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def own_job_end_wakes(view: View, slug: str, target: str = "", now: float | None = None) -> list[tuple[str, str]]:
    """A wake for each of the role's own jobs that ended while the role sleeps on something else (or on nothing), once it
    has written nothing to the ledger for OWN_END_GRACE_S after that end: always for one that failed, and for one that
    ended well (OWN_OK_GRACE_S) only while a peer's wait names the role, since that peer may be waiting for its result.
    With nobody waiting, the role may have chosen to sleep until its last job ends. Replayed over 1,686 ends of
    2026-12-14 to 19: 51 good ends would have qualified, 18 on the busiest day over six roles, and those that fell within
    a running turn would not have woken anyone.
    A wait names one job; a second one that fails beside it told nobody until the first ended (measured 2026-12-13 to
    17: 94 of 155 failed jobs ended while their role slept on something else; 17 of those roles wrote nothing for over
    10 minutes, two for nearly an hour). Measured 2026-12-19: a role ran seven captures on another host and waited on the
    longest; the one a peer was blocked on had ended well, and both slept 30 minutes. The waited job itself is the wait's
    own matter. A job that was stopped, or killed by the memory guard, leaves no exit code: the
    guard's notice wakes the role (slice_guard.notify_owner)."""
    import jobs
    st = view.role_state(slug) or {}
    if st.get("state") != "waiting" and not view.is_idle(slug):
        return []
    sid = view.ledger.sid
    now = time.time() if now is None else now
    ref = target[len("job:"):].removesuffix(".service") if target.startswith("job:") else ""
    waited = (ref if ref.startswith("shoal-") else jobs.find_unit(sid, slug, ref)) if ref else ""
    ended = [x for x in _own_jobs_ended(sid, slug, waited, now) if x[2].lstrip("-").isdigit()]
    if not ended:
        return []
    wrote = max((str(e.get("ts") or "") for e in view.ledger.events() if e.get("by") == slug), default="")
    peers = [r for r in view.states if r != slug and slug in view.wait_holders(r)]
    out = []
    for end, unit, rc, meta in ended:
        at = utc_at(end)
        if wrote >= at:
            continue  # it had a turn since: its own matter now
        ok = int(rc) == 0
        if ok and (not peers or now - end < OWN_OK_GRACE_S):
            continue
        host = meta.get("far") or jobs.job_host(sid, unit)
        what = (f"job:{meta.get('name') or unit} (exit {int(rc)}, ended {at}{' on ' + host if host else ''}; "
                f"log {meta.get('log', '?')}): your {'wait on ' + target if target else 'sleep status'} does not cover it")
        key = f"{unit}@{meta.get('started_utc', '')}"
        if ok:
            out.append((f"jobend:{key}", f"JOB-ENDED {what}, and {', '.join(peers)} wait{'s' if len(peers) == 1 else ''} on "
                                         f"you; hand on what they need from it, then write one `queue`"))
        else:
            out.append((f"jobfail:{key}", f"JOB-FAILED {what}; fix and re-run it, or let it be, then write one `queue`"))
    return out


def own_job_alert_wakes(view: View, slug: str, target: str = "", now: float | None = None) -> list[tuple[str, str]]:
    """A wake for alerts (`job run --alert-re/--stall-min`) of the role's own jobs that its wait does not name, while the
    role sleeps and has written nothing for OWN_END_GRACE_S since the first of them, and while the job still runs
    (`job_alert_wakes` has the waited one). Measured 2027-01-01: a job hung in its first minute with a 20 min stall alert
    set, its role slept on another job, and nobody was told. Replayed over the 110 alerts of six days: 44 came from a job
    beside the waited one, and all but one were followed within 4 minutes by a write of the role or the job's end. A job
    started on another host by ssh to its own `job run` has no record here and is not seen."""
    import json as _json
    import jobs
    st = view.role_state(slug) or {}
    if st.get("state") != "waiting" and not view.is_idle(slug):
        return []
    sid, now = view.ledger.sid, time.time() if now is None else now
    ref = target[len("job:"):].removesuffix(".service") if target.startswith("job:") else ""
    waited = (ref if ref.startswith("shoal-") else jobs.find_unit(sid, slug, ref)) if ref else ""
    prefix = jobs.unit_name(sid, slug, "")
    try:
        with os.scandir(jobs.paths(sid, "x")["sdir"]) as entries:
            files = {e.name: e.stat().st_mtime for e in entries if e.name.startswith(prefix)}
    except OSError:
        return []
    wrote, out = None, []
    for name, mtime in sorted(files.items()):
        unit, _, ext = name.rpartition(".")
        if ext != "json" or unit == waited or files.get(f"{unit}.rc", 0.0) >= mtime:
            continue
        try:
            with open(jobs.paths(sid, unit)["meta"]) as fh:
                meta = _json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("slug") != slug or not meta.get("alert"):
            continue
        host, started = jobs.job_host(sid, unit), str(meta.get("started_utc") or "")
        if host:
            if now - mtime > OWN_REMOTE_START_S:
                continue
            end = jobs.remote_ends(host, prefix, OWN_REMOTE_START_S).get(unit, (0.0, ""))[0]
            if end and utc_at(end) >= started:
                continue
        state = jobs.remote_state_cached(host, unit) if host else None
        new = jobs.new_alerts(sid, unit, meta, jobs.job_alerts(sid, unit, meta, state))
        if new and wrote is None:
            wrote = max((str(e.get("ts") or "") for e in view.ledger.events() if e.get("by") == slug), default="")
        new = [x for x in new if str(x.get("ts") or "") > (wrote or "")]  # one before its last write: it had a turn since
        if not new or str(new[0]["ts"]) > utc_at(now - OWN_END_GRACE_S):
            continue
        if (state if host else jobs.unit_state(unit)).get("ActiveState") not in ("active", "activating"):
            continue  # stopped or killed: it has no exit code, and its alerts are history
        out.append((f"jobalert:{unit}@{started}#{new[-1]['n']}",
                    f"JOB-ALERT job:{meta.get('name') or unit}{' on ' + host if host else ''} ({len(new)} new; the job is still "
                    f"running): {short(jobs.alert_text(new[-1]), 300)}: your {'wait on ' + target if target else 'sleep status'} "
                    f"does not cover it; act on it (stop the job, fix and re-run, or let it run), then write one `queue`"))
    return out


def own_job_fail_notes(view: View, slug: str, delivered: set[str] = frozenset(),
                       now: float | None = None) -> list[tuple[str, str, str]]:
    """[(run, end in UTC, text)] of the role's own jobs that failed in the last OWN_FAIL_NOTE_S, for the note a running
    turn is shown beside its next tool call (request_nudge.py): `own_job_end_wakes` is for a role that sleeps, and
    nothing is delivered in the middle of a turn (measured 2026-12-25: a job fell over 2 minutes into a 17 minute turn
    that did not look at it; its reservation ended with it, and the GPU stood empty until a peer wrote). Left out: a
    job the role's wait names (its end is the wait's own news) and a failure a wake already told (`delivered`). A job
    started again under its name leaves no exit code of the failed run, so it goes by itself."""
    import jobs
    from state import read_wait
    sid = view.ledger.sid
    now = time.time() if now is None else now
    target = str((read_wait(sid, slug) or {}).get("target") or "")
    ref = target[len("job:"):].removesuffix(".service") if target.startswith("job:") else ""
    waited = (ref if ref.startswith("shoal-") else jobs.find_unit(sid, slug, ref)) if ref else ""
    out = []
    for end, unit, rc, meta in _own_jobs_ended(sid, slug, waited, now, OWN_FAIL_NOTE_S[0]):
        run = f"{unit}@{meta.get('started_utc', '')}"
        if not rc.lstrip("-").isdigit() or int(rc) == 0 or now - end > OWN_FAIL_NOTE_S[1] or f"jobfail:{run}" in delivered:
            continue
        host = meta.get("far") or jobs.job_host(sid, unit)
        out.append((run, utc_at(end), f"job:{meta.get('name') or unit} (exit {int(rc)}, ended {utc_at(end)[11:16]}Z"
                                      f"{' on ' + host if host else ''}; log {meta.get('log', '?')})"))
    return out


def peer_request_wakes(view: View, slug: str, m: dict) -> bool:
    """A peer's request that asks for an ack wakes its target between turns (idle, or waiting), not at the health
    ladder's 10-minute wake: the same turn, 10 to 15 minutes sooner (measured 2026-11-29/30: two requests from one role to
    another sat 6 and 15 minutes; every peer request since 11-20 asked for an ack). A working role reads it as
    mail at its boundary, and the ladder still backs it; the maintainer's and the system's requests keep their paths."""
    if m.get("kind") != "request" or not m.get("ack") or m.get("by") in ("user", "shoal") or m.get("by") == slug:
        return False
    if view.acknowledged(m):
        return False
    st = view.role_state(slug) or {}
    return view.is_idle(slug) or st.get("state") == "waiting"


def system_wakes(slug: str, m: dict) -> bool:
    """The system's own msg to this role with `wake`: another host's wake of it (health.request_wake_anywhere), which only
    the role's own watcher can deliver, or a job of its own that a memory guard stopped (slice_guard.notify_owner). Its other
    mail carries no `wake` and wakes nobody."""
    return m.get("by") == "shoal" and m.get("to") == slug and bool(m.get("wake"))


def holder_mail_wakes(view: View, slug: str, m: dict) -> bool:
    """A direct msg from a role this one waits on wakes it (measured 2026-12-10: jlens-research sat in a
    session-blocked wait on looped-lens while looped-lens's mail handing it the next item never woke it, and
    the seat had to `msg --wake` as user). The roles waited on are the `blocked_on` role and those the wait's `holder`
    names (`View.wait_holders`; measured 2026-12-18: a deciding result sent as info to a role whose research wait named
    its sender sat an hour unread). The blocker speaks for the wait itself, so kind and ack do not matter; a broadcast
    does not wake, and neither does the holder's mail to a role waiting on a run of its own or on something else."""
    if m.get("to") != slug or m.get("by") in ("user", "shoal") or m.get("by") == slug:
        return False
    return m.get("by") in view.wait_holders(slug)


def time_wait_idle(view: View, slug: str) -> bool:
    """A role waiting on a `time:` target with no job unit of its own running is idle as far as offers go: its next
    boundary may be hours away and nothing it runs needs it before then (measured 2026-12-08: a role slept 2.5 h on a
    window with three maintainer offers unread). Job, lease and CI waits still fold an offer in at their boundary."""
    st = view.role_state(slug) or {}
    if st.get("state") != "waiting" or not str(st.get("target") or "").startswith("time:"):
        return False
    import park
    return not park._running_jobs(view.ledger.sid, slug)


def told_list(old: str, ids: list[str], live: set[str]) -> str:
    """The sidecar's `delivered=` after a wake with `ids`: oldest first, cut to the newest DELIVERED_CAP, but never an id
    that is still actionable (`live`), since the next tick would wake the role for it again. It was cut as a set until
    2026-12-31: at 400 ids each wake dropped any of them, and a withdrawal of 12 days before cost a role a whole turn."""
    order = list(dict.fromkeys(x for x in [*old.split(","), *ids] if x))
    keep = set(order[-DELIVERED_CAP:]) | live
    return ",".join(x for x in order if x in keep)


def actionable(view: View, slug: str, role, spec, board: bool) -> list[tuple[str, str]]:
    """[(event id, one-line description)] for everything that needs slug now.

    With spec `features.workwake` (architecture doc §3.3) only WORK wakes the role: an
    offer while it is idle or in a `time:` wait with no job running (`time_wait_idle`), or a `--now` offer from user, a change to
    its ACTIVE item, board candidates when idle with nothing queued, or a health wake
    request. Msgs are mail (read by `shoal next`), except a `user` msg sent `--wake`, a peer's ack-requested
    request to a role between turns (peer_request_wakes), and a direct msg from a role its wait names
    (holder_mail_wakes)."""
    out = []
    workwake = bool((getattr(spec, "features", {}) or {}).get("workwake")) if spec is not None else False
    idle = view.is_idle(slug) if workwake else True
    q = view.current_queue(slug) or {}
    for w in _wake_requests(view.ledger.sid, slug):
        out.append(w)
    sleeping = None  # read once, only when an offer would otherwise fold in
    for o in view.queue(slug):
        if workwake and not idle:
            now_ok = o.get("now") and o["by"] in OFFER_WRITERS
            if not now_ok and sleeping is None:
                sleeping = time_wait_idle(view, slug)
            if not now_ok and not sleeping:
                continue  # folds in at the role's next boundary
        out.append((o["id"], f"OFFER {fmt_item(o)} to={o['to']} prio={o.get('prio', 50)} by={o['by']}"
                    + (" NOW" if o.get("now") else "")
                    + (f" base={o['base']}" if o.get("base") else "")
                    + (f" — {short(o.get('note', ''), 80)}" if o.get("note") else "")))
    # a msg the role's mail read cursor covers was read (`next` shows mail and moves the cursor): a watcher
    # armed since, by the role or the quorum, must not deliver it again (measured 2026-10-20: a quorum-delivered
    # wake was re-delivered 2 min later). Only the cursor counts, never a queue or state write: a wake held
    # mid-turn, or deferred for background work, is older than the turn-end queue write that should release it,
    # and a role that wrote that queue without `next` never saw it (measured 2026-10-26: two held wakes lost)
    for m in view.msgs_to(slug, since_ts=mail_read_since(view.ledger.sid, slug)):
        if workwake and not (m.get("by") == "user" and m.get("wake")) and not system_wakes(slug, m) \
                and not peer_request_wakes(view, slug, m) and not holder_mail_wakes(view, slug, m):
            continue  # mail, not a wake
        out.append((m["id"], f"MSG {m['by']}->{m['to']} [{m.get('kind', 'info')}] {short(m.get('text', ''), 120)}"
                    + (" (ack requested)" if m.get("ack") else "")))
    mine = {item_key(c["item"]) for c in view.active(slug)}
    if workwake and q.get("active"):
        mine = {item_key(q["active"])}  # only the ACTIVE item's integrity is worth a wake
    for key in mine:
        w = view.winner(key)
        if w is not None and w["by"] != slug:
            out.append((w["id"], f"CLAIM-LOST {key}: {w['by']} landed first — release kind=lost-race"))
    for e in view.ledger.events():
        if e.get("type") == "withdraw" and item_key(e.get("item", "")) in mine and e.get("to") in (None, "", "*", slug):
            out.append((e["id"], f"WITHDRAWN {e.get('item')} by {e['by']} at {e['ts']}: {short(e.get('reason', ''), 80)}"))
    # features.waittargets: a role waiting on a target of its own (a `job run` unit, a lease, a time or a reservation) is
    # woken when it resolves, whoever armed the waiter. A `time:` left to health's `wait-resolved` came 15 min late
    # (measured 2026-12-17: three roles slept on past a window with two GPUs idle), and so did a `resv:` (measured
    # 2026-12-22: a request granted on another host left both its GPUs empty for 11 min, since a headless role has no
    # waiter of its own). A detached `job wait` reaches no
    # session (measured 2026-10-01: a job ended 27 s into a wait and the role slept on). Emitted on the second tick
    # that sees it resolved, so a session's own waiter acts first and replaces the wait.
    if (getattr(spec, "features", {}) or {}).get("waittargets"):
        try:
            from state import read_wait
            w = read_wait(view.ledger.sid, slug) or {}
            target = w.get("target") or ""
            if w.get("sub") in ("local-ci", "remote-ci", "research-proto", "research-window") and target.split(":", 1)[0] in ("job", "lease", "time", "resv"):
                import providers
                pending, why = providers.resolve(target, slug, view.ledger.sid)
                key = f"waitdone:{w.get('since_utc', '')}:{target}"
                if pending is False:
                    if key in _RESOLVED_SEEN:
                        out.append((key, f"WAIT RESOLVED {target} ({why}): your {w.get('sub')} wait holds "
                                         f"nothing now; run `next`, act on the result, write one `queue`"))
                    _RESOLVED_SEEN.add(key)
                else:
                    _RESOLVED_SEEN.discard(key)
                    if pending is True and target.startswith("job:"):
                        out += job_alert_wakes(view.ledger.sid, slug, target, w.get("sub", ""))
            out += own_job_end_wakes(view, slug, target)
            out += own_job_alert_wakes(view, slug, target)
        except Exception as exc:  # noqa: BLE001 - a wait check never breaks (or wakes) the watcher
            print(f"{now_iso()} wait-check error: {short(str(exc), 120)}", file=sys.stderr)
    # an idle role with only blocked next items is as starved as one with none (features.blockers):
    # without this, two recorded blockers silenced every board wake (measured 2026-09-29)
    open_next = list(q.get("next") or [])
    if (getattr(spec, "features", {}) or {}).get("blockers"):
        nbk = {item_key(k) for k in (q.get("next_blocked") or {})}
        open_next = [x for x in open_next if item_key(x) not in nbk]
    if board and role is not None and getattr(role, "fill", "assigned") == "self" and not view.queue(slug) \
            and (not workwake or (idle and not open_next)):
        try:
            taken = view.taken() | view.offered_open()
            declined = set(view.declined(slug))
            dig = None
            if (getattr(spec, "features", {}) or {}).get("digest"):
                from digest import candidates as digest_candidates, fmt_candidate
                dig = digest_candidates(spec.sid, slug, taken, declined, limit=5)
            if dig is not None:  # shared digest: no GitHub call from this watcher
                # a weak candidate (no lane fit, or one the role passed on earlier) is no wake: it stays in `next`'s
                # BOARD list for the role's next boundary (measured 2026-11-20..26: 42 of 65 board wakes named only weak
                # or declined-earlier candidates, and 35 of those 42 turns did nothing)
                for c in dig:
                    if not c.get("weak"):
                        out.append((f"board:{c['item']}", fmt_candidate(c)))
            else:
                from sources import candidates
                for c in candidates(spec.sources, getattr(role, "scope", None), taken, declined, limit=3):
                    out.append((f"board:{c['item']}", f"BOARD {c['item']}:{c['verb']} pos={c['pos']} — {short(c['title'], 70)}"))
        except Exception as exc:  # noqa: BLE001
            out.append(("board:error", f"BOARD-ERROR {short(str(exc), 120)} (self-fill unavailable this tick)"))
    return out


# health wakes whose facts the role decides on: delivered with room for them, past the offline banner and the SHOAL-WAKE
# prefix that fill the usual 160 characters (capacity-freed: what freed, on which host, how many are free there;
# grant-idle: which reservation, where, and how to give it back)
FACT_WAKES = ("capacity-freed", "grant-idle")


def _wake_line(cond: str, text: str) -> str:
    """The watcher's one line for a health wake request."""
    if any(c in FACT_WAKES for c in cond.split("+")) and f"[{cond}]: " in text:
        reason = text.split(f"[{cond}]: ", 1)[1].split(" || run `", 1)[0]
        return (f"HEALTH {cond}: {short(reason, 480)}"
                + (" (USER OFFLINE: read `next`)" if text.startswith("USER OFFLINE") else ""))
    return f"HEALTH {cond}: {short(text, 160)}"


def _wake_requests(sid: str, slug: str) -> list[tuple[str, str]]:
    """Health-quorum wake requests (/tmp/<id>/wake-<slug>): one delivery per request line.
    A `shoal queue` write removes the requests written before the role's last `next` (worker.ack_wakes)."""
    import json as _json
    out = []
    try:
        with open(os.path.join(state_dir(sid), f"wake-{slug}")) as fh:
            for line in fh:
                try:
                    d = _json.loads(line)
                except ValueError:
                    continue
                out.append((f"wake:{d.get('ts')}", _wake_line(str(d.get("condition", "")), str(d.get("text", "")))))
    except OSError:
        pass
    return out


def attached_pid(session: str, ecosystem: str = "muse") -> int:
    """Pid of an interactive client (`codex resume`, `muse resume`, `agy --conversation`) holding an exec session, else 0."""
    try:
        import exec_harness
        mod = exec_harness.module_for(ecosystem) or exec_harness.module_for("muse")
        return int(mod.attached_client(session) or 0)
    except Exception:  # noqa: BLE001 - an unreadable process table never holds a wake back
        return 0


def proc_argv(pid: int) -> list[str]:
    """A process's argv from /proc ([] when it cannot be read)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
    except OSError:
        return []


def proc_ppid(pid: int) -> int:
    """A process's parent pid from /proc (0 when it cannot be read)."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


import exec_harness as _exec_h  # noqa: E402
CARD_TAILS = _exec_h.CARD_TAILS
CARD_DEPTH = 8


def card_wrapper(argv: list[str], sid: str = "", slug: str = "", sessions: tuple[str, ...] = ()) -> str:
    """What a role card runs a native client under, when `argv` is one: its observer with native access allowed
    (`codex-tail --allow-interactive`, `muse-tail --allow-interactive`) or `shoal view` (a Claude card's `claude attach`).
    Given ids, it must name them: the observer its `--session` (one of `sessions`), the view the role (`sid` and `slug`)
    or its session. '' for anything else, a shell or a terminal a person started a client in by hand among them."""
    for i in range(min(len(argv) - 1, 3)):
        if os.path.basename(argv[i]) not in ("shoal", "cli.py"):
            continue
        sub, rest = argv[i + 1], argv[i + 2:]
        if sub in CARD_TAILS and "--allow-interactive" in rest:
            s = rest[rest.index("--session") + 1] if "--session" in rest[:-1] else ""
            if not sessions or s in sessions:
                return f"{sub} --allow-interactive"
        if sub == "view":
            named = not (sid or slug or sessions) or (sid and slug and sid in rest and slug in rest) \
                or any(s and s in rest for s in sessions)
            if named:
                return "shoal view"
        return ""
    return ""


def card_client(pid: int, sid: str = "", slug: str = "", sessions: tuple[str, ...] = ()) -> tuple[int, str]:
    """(the client a role card started, its wrapper) when `pid` is that client or runs under it, else (0, ''). The
    client is the wrapper's own child (`codex resume` under `codex-tail`, `claude attach` under `shoal view`): the
    process whose exit returns the card to its read-only view. Found by walking parents, at most CARD_DEPTH."""
    child = pid
    for _ in range(CARD_DEPTH):
        p = proc_ppid(child)
        if p <= 1:
            break
        w = card_wrapper(proc_argv(p), sid, slug, sessions)
        if w:
            return child, w
        child = p
    return 0, ""


def client_cmd(argv: list[str]) -> str:
    """`codex resume <thread>`, `claude attach <job>`, `agy --conversation <id>`: a client's command by binary name."""
    for i, x in enumerate(argv):
        if x in ("resume", "attach") and i >= 1:
            return " ".join([os.path.basename(argv[i - 1]), x] + argv[i + 1:i + 2])
        if x in ("--conversation", "-r", "--resume") and i >= 1:
            return " ".join([os.path.basename(argv[0]), x] + argv[i + 1:i + 2])
    return os.path.basename(argv[0]) if argv else ""


def client_desc(pid: int, session: str) -> str:
    """`pid 123, `codex resume <thread>`, opened from its card`: what a person must exit, as far as /proc says.
    A client opened from the role's card runs under its observer (`codex-tail`, `muse-tail`, `agy-tail`: card_client)."""
    out = f"pid {pid}"
    argv = proc_argv(pid)
    if "resume" in argv[1:]:
        out += f", `{os.path.basename(argv[argv.index('resume') - 1])} resume {session}`"
    elif any(f in argv[1:] for f in ("--conversation", "-r", "--resume")):
        out += f", `{os.path.basename(argv[0])} --conversation {session}`"
    if card_client(pid)[0]:
        return out + ", opened from its card"
    return out


HOLD_KEYS = ("held_since", "held_reason", "held_events", "held_client", "held_pid", "held_pid_since")


def note_hold(sc: dict[str, str], reason: str, n: int, client: str = "") -> None:
    """Record (or clear) why a detached watcher holds n new events. Only a person at the session is recorded: an
    attached client (`attached:<pid>`) or an open question (`question`); a turn in flight ends by itself and is not.
    The since time is kept while the reason stays the same."""
    if not (reason.startswith("attached:") or reason == "question"):
        if sc.get("held_reason"):
            print(f"{now_iso()} hold ended ({sc['held_reason']}, since {sc.get('held_since', '?')})", flush=True)
        for k in HOLD_KEYS:
            sc.pop(k, None)
        return
    if reason != "question":
        sc.pop("held_pid", None)  # a client at an open question (note_question_client) belongs to that hold only
        sc.pop("held_pid_since", None)
    if sc.get("held_reason") != reason or not sc.get("held_since"):
        sc["held_since"] = now_iso()
        sc["held_reason"] = reason
        if client:
            sc["held_client"] = client
        else:
            sc.pop("held_client", None)
        print(f"{now_iso()} HOLDING {n} event(s): "
              + (f"an interactive client ({client}) is attached" if client else "the session is at an open question")
              + "; delivered once it is gone", flush=True)
    sc["held_events"] = str(n)


def note_question_client(sc: dict[str, str], role) -> None:
    """At an open question, record the client attached to the Claude session (`held_pid`; `held_pid_since`, when this
    watcher first saw it there; `held_client`), or clear it. The maintainer's answer goes through the question only
    while no client is attached (question_stays), so a client left open holds every answer for as long as it stays
    (2026-12-05/06: a `shoal view` left open from another host held a role's answers for 9 hours). Health pages that
    hold while the maintainer is offline (`question-attached`); `shoal detach` ends the client."""
    try:
        import detach
        found = detach.attached_clients(role)
    except Exception:  # noqa: BLE001 - an unreadable process table records nothing
        found = []
    if not found:
        if sc.pop("held_pid", None):
            sc.pop("held_client", None)
        sc.pop("held_pid_since", None)
        return
    pid, cmd = found[0]
    if sc.get("held_pid") != str(pid) or not sc.get("held_pid_since"):
        sc["held_pid"], sc["held_pid_since"] = str(pid), now_iso()
        print(f"{now_iso()} HOLDING at an open question: a client is attached (pid {pid}, `{cmd}`); the answer waits "
              f"until it exits (`shoal detach`)", flush=True)
    sc["held_client"] = f"pid {pid}, `{cmd}`"


DEFER_SAY_MIN = 60.0  # a deferral is logged when it starts or its reason changes, then once per this
DEFER_KEYS = ("deferred_since", "deferred_why", "deferred_events", "deferred_tries", "deferred_said", "deferred_work",
              "deferred_work_since")


def _num(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _mins_since(ts: str) -> float:
    try:
        t = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return 0.0
    return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() / 60


def note_deferral(sc: dict[str, str], ch: str, n: int, session: str = "") -> bool:
    """Record one deferred delivery (`ch`: `deferred (<why>)`) of n events; True when it starts an episode. An episode ends
    with a delivery or when nothing is left to deliver (end_deferral): a turn the session takes meanwhile does not end it,
    since the events are still held. Logged when it starts, when its reason changes, and once each DEFER_SAY_MIN (a
    line every tick saying `delivered via deferred` read as 267 deliveries in the 9 h a role got none, 2026-12-06). A line for the session's own background work
    names what Claude lists in flight for `session` (health.listed_in_flight)."""
    from backends import WORK_HOLD
    why = ch[len("deferred"):].strip()
    why = why[1:-1] if why.startswith("(") and why.endswith(")") else why
    started = not sc.get("deferred_since")
    if started:
        sc["deferred_since"] = now_iso()
    tries = _num(sc.get("deferred_tries")) + 1

    def what() -> str:
        if why != WORK_HOLD or not session:
            return ""
        from health import listed_in_flight
        return f"; Claude lists {listed_in_flight(session)}"
    if sc.get("deferred_why") != why:
        print(f"{now_iso()} HELD, not delivered: {n} event(s) wait ({why}); tried again every tick{what()}", flush=True)
        sc["deferred_said"] = now_iso()
    elif _mins_since(sc.get("deferred_said", "")) >= DEFER_SAY_MIN:
        print(f"{now_iso()} STILL HELD, not delivered: {n} event(s) wait ({why}) since {sc['deferred_since']}, "
              f"{tries} tries{what()}", flush=True)
        sc["deferred_said"] = now_iso()
    sc.update(deferred_why=why, deferred_events=str(n), deferred_tries=str(tries))
    if why == WORK_HOLD:
        sc["deferred_work"] = "1"
        sc.setdefault("deferred_work_since", now_iso())
    else:
        sc.pop("deferred_work", None)
    return started


def end_deferral(sc: dict[str, str], how: str = "") -> bool:
    """Clear a deferral episode and log what ended it (`how`); True when there was one."""
    was = {k: sc.pop(k) for k in DEFER_KEYS if k in sc}
    if was.get("deferred_since") and how:
        print(f"{now_iso()} hold ended ({how}): {was.get('deferred_why', 'deferred')}, since {was['deferred_since']}, "
              f"{was.get('deferred_tries', '?')} tries", flush=True)
    return bool(was)


def current_deferral(sc: dict[str, str], alive: bool) -> dict:
    """The deferral for background work a live watcher's sidecar records now: {since, events, tries}, else {}."""
    if not alive or not sc.get("deferred_work") or not sc.get("deferred_work_since"):
        return {}
    return {"since": sc["deferred_work_since"], "events": _num(sc.get("deferred_events")),
            "tries": _num(sc.get("deferred_tries"))}


def current_hold(sc: dict[str, str], alive: bool) -> dict:
    """The hold a watcher's sidecar records, while it still stands: {reason, since, events, client, pid, attached,
    client_pid, client_since}, or {} when the watcher is not alive, nothing is held, or the attached client has gone (the
    watcher delivers at its next tick). `client_pid`: a client attached at an open question (`question`), while it is
    there, and `client_since` when the watcher first saw it."""
    reason, since = sc.get("held_reason", ""), sc.get("held_since", "")
    if not alive or not reason or not since:
        return {}
    pid = 0
    if reason.startswith("attached:"):
        try:
            pid = int(reason.split(":", 1)[1])
        except ValueError:
            return {}
        if not os.path.exists(f"/proc/{pid}"):
            return {}
    qpid = 0
    if reason == "question":
        # a client attached at the open question (note_question_client), while it is still there
        try:
            qpid = int(sc.get("held_pid") or 0)
        except ValueError:
            qpid = 0
        if qpid and not os.path.exists(f"/proc/{qpid}"):
            qpid = 0
    try:
        n = int(sc.get("held_events") or 0)
    except ValueError:
        n = 0
    client = (sc.get("held_client", "") or f"pid {pid or qpid}") if (pid or qpid) else ""
    return {"reason": reason, "since": since, "events": n, "client": client, "pid": pid, "attached": bool(pid),
            "client_pid": qpid, "client_since": sc.get("held_pid_since", "") if qpid else ""}


def hold_text(h: dict) -> str:
    """`holding 2 event(s) for an attached client pid 123 since 21:58Z` ('' for no hold)."""
    if not h:
        return ""
    since = h["since"]
    at = since[11:16] + "Z" if since[:10] == now_iso()[:10] else since[5:16] + "Z"
    if h.get("attached"):
        return f"holding {h['events']} event(s) for an attached client pid {h['pid']} since {at}"
    if h.get("client_pid"):
        return f"holding {h['events']} event(s) at an open question since {at}, a client attached (pid {h['client_pid']})"
    return f"holding {h['events']} event(s) at an open question since {at}"


def hold_note(sid: str, slug: str) -> str:
    """The hold of a role's watcher on this host, as `hold_text` says it ('' when none)."""
    sc = load_sidecar(sidecar_path(sid, slug))
    pid = sc.get("pid", "")
    return hold_text(current_hold(sc, bool(pid) and os.path.exists(f"/proc/{pid}")))


def muse_session_busy(session: str, ecosystem: str = "muse") -> bool:
    """True while an exec turn or an attached interactive client holds the session."""
    try:
        mod = _exec_h.module_for(ecosystem) or _exec_h.module_for("muse")
        return mod.busy(session)
    except Exception:  # noqa: BLE001 - an unreadable lock never holds a wake back
        return False


def session_busy(session: str, repo_dir: str) -> bool:
    """True when the opencode session is mid-turn (its status is known and not idle). Unknown reads
    as not busy, so a status probe that fails cannot hold a wake back forever."""
    try:
        from backends import get as get_backend
        s = get_backend("opencode").status(session, repo_dir) or ""
    except Exception:  # noqa: BLE001
        return False
    return bool(s) and "status:" in s and "status:idle" not in s


def code_stamp() -> float:
    """Newest modification time of shoal's own .py files (what a running watcher executes)."""
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [f for d in ("", "telemetry") for f in glob.glob(os.path.join(here, d, "*.py"))]
    try:
        return max(os.path.getmtime(f) for f in files) if files else 0.0
    except OSError:
        return 0.0


def _limit_until(sid: str, account: str | None = None) -> str:
    try:
        from health import limit_until_sid
        return limit_until_sid(sid, account)
    except Exception:  # noqa: BLE001 - a missing or unreadable health state never holds a wake
        return ""


def claude_session_busy(session: str) -> bool:
    """True while the Claude session is mid-turn, or at an open question prompt, where a message would
    interrupt the turn or land on the prompt. A session that only ended its turn self-reported
    'blocked' (waiting on the maintainer, no prompt) is NOT busy: holding wakes from it deadlocked three
    lanes, each waiting for exactly the message being held (measured 2026-10-13)."""
    return bool(claude_session_hold(session))


def claude_session_hold(session: str) -> str:
    """Why a Claude session takes no wake now: 'busy' (mid-turn), 'question' (at an open question prompt), or ''."""
    try:
        from health import claude_busy, claude_prompt_open
        st = next((v for k, v in claude_busy().items() if session and k.startswith(session[:8])), "")
        if st == "blocked":
            from backends import fake_sessions, get as get_backend
            row = {}
            fake = fake_sessions()
            rows = (fake.get("claude") or []) if fake is not None else get_backend("claude")._agents()
            from backends import claude_find
            row = claude_find(rows, session) or {}
            return "question" if claude_prompt_open(row, session) else ""
    except Exception:  # noqa: BLE001
        return ""
    return "busy" if st == "busy" else ""


def hold_reason(wake: str, session: str, ecosystem: str, repo_dir: str) -> str:
    """Why a detached watcher holds its new events this tick: `attached:<pid>` (an interactive client holds the exec
    session), `question` (a Claude session at an open question), `busy` (a turn in flight), or '' (deliver)."""
    if wake == "direct":
        return claude_session_hold(session)
    if wake.startswith("exec:"):
        thread = wake[len("exec:"):]
        pid = attached_pid(thread, ecosystem)
        if pid:
            return f"attached:{pid}"
        return "busy" if muse_session_busy(thread, ecosystem) else ""
    return "busy" if session_busy(session, repo_dir) else ""


def claude_deliver(sid: str, spec, role, session: str, text: str, through: bool = False) -> str:
    """A detached Claude watcher's delivery (`--wake direct`): resume a retired session, or stop and
    resume an idle one (features.health.direct_wake), or with `through` one at an open question (`through_question`).
    Returns the channel, as backends.ClaudeBackend.deliver names it."""
    if spec is None or role is None:
        return "no-adapter (no spec or role to deliver for)"
    from backends import get as get_backend
    try:
        return get_backend("claude").deliver(spec, role, session, text, through_question=through,
                                             confirm=(lambda: question_stays(spec, role, session)) if through else None)
    except (OSError, subprocess.SubprocessError) as exc:  # a CLI call that timed out: the events are kept and retried
        return f"FAILED ({short(str(exc), 120)})"


def is_answer(m: dict, slug: str, asks: list) -> bool:
    """A msg is the maintainer's answer to an ask slug has now: by `user`, to slug itself, woken, and naming one by its
    id or opening words (`re ask <n> [<id>] "<words>"`, the Asks dialog's Submit). A number alone is no proof of which
    ask was meant, and an ask since answered, replaced or reworded is not the one answered."""
    import ask_answers
    return (m.get("by") == "user" and m.get("to") == slug and bool(m.get("wake")) and m.get("kind") != "request"
            and any(r["how"] in ("id", "quote") for r in ask_answers.resolve(m.get("text", ""), asks)))


def pending_answers(view: View, slug: str, sc: dict) -> list[str]:
    """Ids of the maintainer's answers to slug's asks now (is_answer) that its watcher has not delivered and its mail
    cursor does not cover: what the watcher would deliver through an open question (through_question)."""
    delivered = set(filter(None, (sc or {}).get("delivered", "").split(",")))
    asks = list((view.current_queue(slug) or {}).get("asks") or [])
    return [m["id"] for m in view.msgs_to(slug, since_ts=mail_read_since(view.ledger.sid, slug))
            if m["id"] not in delivered and is_answer(m, slug, asks)]


def open_question_id(session: str) -> tuple[dict, str]:
    """(the Claude session's `claude agents` row, the id of its open question): health.claude_question_id, the
    transcript's id or the row's stand-in (`row:<startedAt or pid>`), '' when none."""
    from backends import get as get_backend
    from health import claude_question_id
    row = get_backend("claude")._row(session, include_stopped=True) or {}
    return row, claude_question_id(row, str(row.get("sessionId") or session))


def question_stays(spec, role, session: str) -> str:
    """Why a watcher may not stop a Claude session's turn at its open question ('' when it may). The question is the
    transcript's open AskUserQuestion, or the row's word for one (`waitingFor` "input needed"): a background session's
    open question is not written to its transcript while it is open (health.claude_question_id)."""
    from backends import direct_wake_mode, work_holds
    from health import claude_job_state
    import park
    if direct_wake_mode(spec) != "idle":
        return "features.health.direct_wake is dead: a live worker is never stopped"
    try:
        row, qid = open_question_id(session)
        if not qid:
            return ("neither its transcript nor its agents row shows an open question: the prompt is another kind"
                    + (f" (waiting for {row.get('waitingFor')!r})" if row.get("waitingFor") else "") + ", or just closed")
        if work_holds(row, claude_job_state(row)):
            return "it has background work in flight"
        pids = park.claude_attach_pids(role, row)
    except Exception as exc:  # noqa: BLE001 - unknown is not "nobody there"
        return f"its session could not be read: {short(str(exc), 80)}"
    return f"a client is attached: pid {pids[0]}, the person there answers it" if pids else ""


def through_question(view: View, slug: str, new: list[tuple[str, str]], spec, role, session: str, sc: dict) -> str:
    """`<msg>@<question>` when a watcher's undelivered events hold the maintainer's answer and the Claude session's open
    question may be closed to deliver it (stop the turn, resume it with the wake), else ''. Every other event (a
    broadcast, an offer, a queue order, a plain note) waits for the question. One answer never closes two questions:
    `sc['through']` keeps the last one delivered this way, and only a retry at the same question may repeat it."""
    ids = {i for i, _ in new}
    asks = list((view.current_queue(slug) or {}).get("asks") or []) if spec is not None and role is not None else []
    got = [m["id"] for m in view.msgs_to(slug) if m["id"] in ids and is_answer(m, slug, asks)]
    if not got or question_stays(spec, role, session):
        return ""
    try:
        qid = open_question_id(session)[1]
    except Exception:  # noqa: BLE001 - an unreadable listing: question_stays said yes a moment ago, so try next tick
        return ""
    if not qid:
        return ""
    last, token = sc.get("through", ""), f"{got[-1]}@{qid}"
    return "" if last.split("@")[0] == got[-1] and last != token else token


def fire(wake: str, text: str, repo_dir: str, ecosystem: str = "muse", model: str = "", effort: str = "") -> bool:
    if wake.startswith("exec:"):
        sid = wake[len("exec:"):]
        try:
            from backends import get as get_backend
            eco = ecosystem if _exec_h.is_exec(ecosystem) else "muse"
            # harnesses whose turn keeps the session's last model (Codex, Google) receive spec model/effort on each wake
            spec_info = _exec_h.spec_for(eco) or {}
            kw = {"model": model, "effort": effort} if spec_info.get("pass_model_wake") else {}
            get_backend(eco).send(sid, repo_dir, text, **kw)
        except Exception as exc:  # noqa: BLE001 - a busy session or unrunnable CLI: retried next tick
            print(f"ERROR: wake turn on {sid} not started: {str(exc)[-200:]}")
            return False
        print(f"started a turn on {sid}")
        return True
    if wake.startswith("send:"):
        sid = wake[len("send:"):]
        argv = ["openchamber", "session", "send", "--session", sid, "--dir", repo_dir,
                "--prompt", text]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--variant", effort]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=_ENV)
        if r.returncode != 0:
            print(f"ERROR: wake send to {sid} failed rc={r.returncode}: {(r.stdout + r.stderr).strip()[-200:]}")
            return False
        print(f"woke {sid}")
        return True
    print(text)
    return True


def emit_wake(sid: str, slug: str, session: str, eco: str, reason: str, n: int, channel: str = "",
              causes: list[str] = (), kind: str = "ledger-wake", timing: dict | None = None) -> None:
    """One `watch_event` per delivered wake (`ledger-wake`, after the delivery took, with its channel and causes), or
    per deferral episode (`wake-deferred`, when it starts). `note` keeps the item classes (`HEALTH,MSG`) that readers
    of older events split on. `timing` (wake_timing): where a delivered wake's time went. Before 2026-12 the event
    went out before delivery with `channel=ledger`, so a deferred delivery was logged again every tick (wake_economy
    reads those collapsed)."""
    try:
        from shoal_telemetry import append_event, build_event, resolve_dir
        ev = build_event(sid, session or slug, eco or "?", "watch_event",
                         [f"kind={kind}", f"slug={slug}", f"note={reason}", f"n={n}",
                          f"channel={channel or 'unknown'}", f"causes={'+'.join(causes)}"]
                         + [f"{k}={v}" for k, v in (timing or {}).items()])
        append_event(resolve_dir(None, sid), ev)
    except Exception:
        pass


def wake_timing(ids: list[str], started: float, slot_s: float) -> dict:
    """Seconds of a delivery that took: `wait_s` from the oldest wake request in it to the delivery's start (what its
    watcher's tick, or a hold, cost), `slot_s` of waiting for a resume slot, `deliver_s` for the delivery itself."""
    out = {"slot_s": f"{slot_s:.1f}", "deliver_s": f"{max(0.0, time.time() - started - slot_s):.1f}"}
    asked = min((i[len("wake:"):] for i in ids if i.startswith("wake:2")), default="")
    try:
        at = datetime.datetime.strptime(asked, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
        out["wait_s"] = f"{max(0.0, started - at):.1f}"
    except ValueError:
        pass  # no wake request in it: ledger events, whose own ts says it
    return out


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path) if path else 0.0
    except OSError:
        return 0.0


def cmd_ledger_watch(a) -> int:
    sid, slug = a.sid, a.slug
    try:
        sys.stdout.reconfigure(line_buffering=True)  # a watcher's output is read through pipes/logs
    except Exception:
        pass
    try:
        spec_path = find_spec(sid, a.spec)
        spec = ShoalSpec.load(spec_path)
    except OSError:
        spec_path, spec = "", None
    spec_mtime = _mtime(spec_path)
    role = spec.role(slug) if spec else None
    repo_dir = a.dir or (spec.dir if spec else os.getcwd())
    sc_path = a.sidecar or sidecar_path(sid, slug)
    sc = load_sidecar(sc_path)
    session = a.session or sc.get("session_id", "") or (role.session if role else "")
    # a Claude session knows its own id; a lane once passed its Remote Control bridge id instead
    # (measured 2026-10-12), which restart could not match to the launched session
    own = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if own and not a.wake.startswith("exec:") and session != own and not own.startswith(session or "\0"):
        print(f"note: --session {session or '(none)'} is not this Claude session; binding {own}")
        session = own
    if _superseded(session, role.session if role else "", _restart_record_session(sid, slug)):
        print(f"REFUSED: {slug}@{sid}: session {session} is superseded (the spec binds {role.session}); "
              f"a restart already replaced it, so this watcher must not arm. If you are the current session, "
              f"arm with --session {role.session}")
        return 6
    # `relay`, the retired wake relay's mode, is read as `direct`: a watcher armed before the retirement
    # re-executes in place with its old argv after an upgrade, and must keep delivering with no re-arm
    a.wake = canon_wake(a.wake)
    persistent = is_detached_wake(a.wake) and not a.test
    if persistent:
        # a send:, exec: or direct watcher keeps running after each wake (below), so arming twice would wake
        # twice: a second arm for the same role, wake and session finds the first alive and leaves it be
        old_pid = sc.get("pid", "")
        try:
            with open(f"/proc/{old_pid}/cmdline", "rb") as fh:
                argv = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
            opt = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
            # the session the running watcher actually bound (it rebinds to its own Claude session) counts,
            # not only its argv: a role once armed with a stale id and a second arm started a duplicate
            bound = {(opt.get("--session") or "")[:8], (sc.get("session_id") or "")[:8]} - {""}
            same = (opt.get("--slug") == slug and canon_wake(opt.get("--wake") or "") == a.wake
                    and (a.wake.startswith(("send:", "exec:")) or (session or "")[:8] in bound))
            if old_pid and int(old_pid) != os.getpid() and "ledger-watch" in argv and same:
                print(f"ALREADY ARMED: ledger-watch pid {old_pid} for {slug} ({a.wake}) is running and keeps "
                      f"running across wakes; nothing to do")
                return 0
        except (OSError, ValueError):
            pass
    if sc.get("session_id", "") != session:
        end_deferral(sc)  # another session's: what held its wakes does not hold this one's
    # fetch_fail starts over: a re-arm inheriting a dead watcher's count ended on its first miss, so every
    # quorum re-arm during an outage was spent within a tick (2026-11-04: one role's reached 7, then stayed dead)
    sc.update(session_id=session, pid=str(os.getpid()), armed_utc=now_iso(),
              wake=a.wake, interval=str(a.interval), fetch_fail="0")
    sc.setdefault("delivered", "")
    save_sidecar(sc_path, sc)
    if persistent:
        # the one watcher armed for this role (its pid recorded first, so a second arm meanwhile finds it) leaves the
        # cgroup it was started in (a Claude daemon's, from a role's Bash call), so nothing that ends that unit ends it
        # (watch_scope.py); after a re-exec in place it is already in its scope
        import watch_scope
        how, detail = watch_scope.move(sid, slug)
        if how != "kept":
            print(f"{now_iso()} scope: {how}: {detail}", flush=True)
        ok = how in ("moved", "kept")
        sc["scope"] = detail.split(" ", 1)[0] if ok else ""
        sc["scope_note"] = "" if ok else f"{how}: {detail}"
        save_sidecar(sc_path, sc)
    led = Ledger(sid, root=a.ledger_dir or (spec.ledger_dir if spec else None), sync=not a.no_sync)
    if not led.exists() and led.sync:
        led.pull()
    if not led.exists():
        print(f"ERROR: no ledger for {sid} at {led.ldir} (run `shoal ledger-init`)")
        return 3
    label = f"LEDGER-WAKE {slug}@{sid}"
    if a.test:
        text = (f"LEDGER-WAKE-TEST {slug}@{sid}: dry-run wakeup proof at {now_iso()}; confirm arrival "
                f"in-transcript, then arm for real (same command without --test).")
        return 0 if fire(a.wake, text, repo_dir) else 2
    print(f"{now_iso()} armed: {slug}@{sid} every {a.interval:g}s wake={a.wake} sidecar={sc_path}")
    fails = 0
    send_fails = 0
    last_board = 0.0
    first = True
    stamp = code_stamp() if persistent else 0.0
    wakes = os.path.join(state_dir(sid), f"wake-{slug}")
    early, returns = False, set()
    while True:
        if not first:
            # the maintainer's return does not wait for the tick (2026-12: a median of about 100 s from the record to
            # the role, nearly all of it this sleep); any other wake does
            early = offline_return.wait_tick(wakes, a.interval, returns, time.sleep)
        first = False
        returns = offline_return.return_requests(wakes)  # before the tick reads them: one written during it is news
        if persistent and code_stamp() != stamp:
            # a persistent watcher never re-arms, so an upgrade would never reach it: re-exec in place
            # (same pid, so the sidecar and ALREADY ARMED still match) once a code change has landed
            time.sleep(2)
            print(f"{now_iso()} shoal code changed: reloading the watcher in place", flush=True)
            os.execv(sys.executable, [sys.executable] + sys.argv)
        try:
            if early:
                # the clone as it is: whoever wrote the return wake had the record in it first, and every watcher on the
                # host would queue for its lock
                led.events(reload=True)
                ok = True
            else:
                ok = led.pull()
        except (LedgerError, subprocess.TimeoutExpired) as exc:  # a failed pull is a failed fetch: counted and retried, never fatal
            print(f"{now_iso()} PULL-FAILED: {str(exc)[-200:]}", flush=True)
            ok = False
        if not ok:
            fails += 1
            print(f"{now_iso()} FETCH-FAILED ({fails}/5)")
            sc["fetch_fail"] = str(fails)
            save_sidecar(sc_path, sc)
            if fails >= 5:
                print("LEDGER-WATCH INSTRUMENT-FAILED: 5 consecutive fetch failures — re-arm after checking the remote")
                _exit_verdict(sc_path, sc, "INSTRUMENT-FAILED")
                return 2
        elif not early:
            fails = 0
        m = _mtime(spec_path)
        if m and m != spec_mtime:  # the spec changed (a `set-fill`, say): read the role again, keep the session
            try:
                spec = ShoalSpec.load(spec_path)
                role = spec.role(slug) or role
            except (OSError, ValueError) as exc:
                print(f"{now_iso()} spec reload failed: {short(str(exc), 120)}", file=sys.stderr)
            spec_mtime = m
        if role is not None and role.session and session and not _same_session(session, role.session) \
                and _superseded(session, role.session, _restart_record_session(sid, slug)):
            # the spec now binds another session and the restart record names this bound one as the
            # replaced session: exit so the current session's watcher is the only one delivering
            # to the role (measured 2026-12-10). A bare mismatch exits nothing: an exec-mode watcher
            # legitimately arms before the spec records its thread session.
            _exit_verdict(sc_path, sc, "SUPERSEDED")
            print(f"{now_iso()} SUPERSEDED {slug}@{sid}: bound session {session} is no longer the spec "
                  f"session {role.session}; exiting", flush=True)
            return 0
        if spec is not None and spec.retired_utc:
            end_deferral(sc)
            _exit_verdict(sc_path, sc, "RETIRED")
            print(f"{now_iso()} SHOAL-RETIRED {retired_text(spec)}. Do not re-arm this watcher", flush=True)
            return 0
        board_now = not early and time.time() - last_board >= a.board_interval
        if board_now:
            last_board = time.time()
        view = View(led, spec)
        if persistent:
            try:  # for a turn that runs now: its next tool call shows the request, or its job that failed or was stopped (request_nudge.py)
                told = set(sc.get("delivered", "").split(","))
                failed = own_job_fail_notes(view, slug, told) \
                    if (getattr(spec, "features", {}) or {}).get("waittargets") else []
                request_nudge.write(view, sid, slug, failed, told)
            except Exception as exc:  # noqa: BLE001 - a hint never costs a wake
                print(f"{now_iso()} request-nudge error: {short(str(exc), 120)}", file=sys.stderr)
        acts = actionable(view, slug, role, spec, board=board_now and not a.no_board)
        delivered = set(filter(None, sc.get("delivered", "").split(",")))
        new = [(i, d) for i, d in acts if i not in delivered]
        sc["last_tick"] = now_iso()
        sc["fetch_fail"] = str(fails)
        if not new:
            note_hold(sc, "", 0)
            end_deferral(sc, "nothing left to deliver")
            save_sidecar(sc_path, sc)
            continue
        held = hold_reason(a.wake, session, role.ecosystem if role else "muse", repo_dir) if persistent else ""
        through = through_question(view, slug, new, spec, role, session or "", sc) \
            if a.wake == "direct" and held in ("", "question") else ""
        if through:
            held = ""
        if held:
            sc.pop("deferred_work", None)  # held for this now; a deferral for background work keeps its start
            # never wake a lane mid-turn, never collide with a person at it (an attached client, an open
            # question): the events stay undelivered and go out at the next idle tick. A person's hold is
            # recorded, so health can page it and `next`/`show` can say it (measured 2026-11-22: a client opened
            # from a card held a user offer for 6 h, and health paged it as a wake without effect)
            pid = int(held.split(":", 1)[1]) if held.startswith("attached:") else 0
            client = "" if not pid else sc.get("held_client", "") if sc.get("held_reason") == held else \
                client_desc(pid, a.wake[len("exec:"):])
            note_hold(sc, held, len(new), client)
            if held == "question" and role is not None:
                note_question_client(sc, role)
            save_sidecar(sc_path, sc)
            continue
        if persistent and a.wake == "direct" and _limit_until(sid, getattr(role, "account", None) if role is not None else None):
            # inside the account usage limit a delivered wake errors in the role's turn and is lost
            # (2026-10-14): hold the events; the first tick after the reset delivers them
            note_hold(sc, "", 0)
            sc.pop("deferred_work", None)
            save_sidecar(sc_path, sc)
            continue
        ids = [i for i, _ in new]
        sc["delivered"] = told_list(sc.get("delivered", ""), ids, {i for i, _ in acts})
        last_wake, sc["last_wake"] = sc.get("last_wake", ""), now_iso()
        note_hold(sc, "", 0)
        save_sidecar(sc_path, sc)
        reason = ",".join(sorted({d.split()[0] for _, d in new}))
        why = wake_economy.causes([d for _, d in new])
        eco = role.ecosystem if role else ""
        text = (f"{label} at {now_iso()} ({len(new)} new): " + " | ".join(d for _, d in new)
                + f" || next: `shoal show --shoal {sid} --slug {slug}`; act (claim/msg/release), transition"
                + ("; your watcher keeps running (no re-arm)." if persistent else ", re-arm."))
        started, slot_s = time.time(), 0.0
        if a.wake == "direct":
            if through:
                was, sc["through"] = sc.get("through", ""), through
                save_sidecar(sc_path, sc)
            # a return reaches every watcher on the host at once: their stops and resumes go a few at a time
            back = offline_return.return_requests(wakes).intersection(ids)
            with offline_return.resume_slot() if back else contextlib.nullcontext(0.0) as slot_s:
                ch = claude_deliver(sid, spec, role, session or "", text, through=bool(through))
            if not ch.startswith("deferred"):
                print(f"{now_iso()} delivered via {ch}", flush=True)
            else:
                # nothing failed: the session cannot take a direct wake yet (work in flight wakes it
                # anyway), so the events stay undelivered for a later tick
                sc.pop("last_wake")  # no wake was delivered: the last one stands
                if last_wake:
                    sc["last_wake"] = last_wake
                sc["delivered"] = ",".join(x for x in sc["delivered"].split(",") if x not in set(ids))
                if through:
                    sc["through"] = was  # nothing was stopped
                if "at a question" in ch:
                    note_hold(sc, "question", len(new))
                    if role is not None:
                        note_question_client(sc, role)
                if note_deferral(sc, ch, len(new), session or ""):
                    # one event when a deferral starts, never one per tick (2026-11: one role logged 2,176 deferred
                    # attempts as wakes); it ends at the next delivery or when nothing is left to deliver
                    emit_wake(sid, slug, session, eco, reason, len(new), wake_economy.channel(ch), why,
                              kind="wake-deferred")
                save_sidecar(sc_path, sc)
                continue
            fired = not ch.startswith(("FAILED", "no-adapter"))
            ch = wake_economy.channel(ch)
        else:
            fired = fire(a.wake, text, repo_dir, role.ecosystem if role else "muse",
                         getattr(role, "model", "") or "", getattr(role, "effort", "") or "")
            ch = a.wake.split(":", 1)[0]
        if fired:
            # after the delivery took: one event per wake that reached the role, with how and why
            emit_wake(sid, slug, session, eco, reason, len(new), ch, why, timing=wake_timing(ids, started, slot_s))
            if end_deferral(sc, "delivered"):
                save_sidecar(sc_path, sc)
        if a.wake == "print":
            continue
        if fired:
            try:
                mark_alert_wakes(sid, ids)
            except Exception as exc:  # noqa: BLE001 - never lose a delivered wake over this record
                print(f"{now_iso()} alert-mark error: {short(str(exc), 120)}", file=sys.stderr)
        if persistent:
            # an opencode lane is woken by the send itself, so the watcher stays: no re-arm to forget
            # (measured 2026-10-12: shoal-aux took its wake, did not re-arm, and had no watcher for 20 min)
            if fired:
                send_fails = 0
                continue
            send_fails += 1
            sc["delivered"] = ",".join(x for x in sc["delivered"].split(",") if x not in set(ids))
            save_sidecar(sc_path, sc)
            if send_fails < 5:
                print(f"{now_iso()} WAKE-SEND-FAILED ({send_fails}/5): retrying next tick")
                continue
        _exit_verdict(sc_path, sc, "WAKE" if fired else "WAKE-SEND-FAILED")
        return 0 if fired else 2


def add_parser(sub) -> None:
    p = sub.add_parser("ledger-watch", help="the unified session watcher (wakes on offers/msgs/claims/board)")
    config.add_id_arg(p, required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--wake", default="exit", help="exit | direct (Claude, detached: resumes the session directly; `relay` is an old name for it) | send:<session-id> (opencode, detached) | exec:<session-id> (Muse: starts one `muse exec` turn per wake, detached) | print")
    p.add_argument("--interval", type=float, default=120, help="seconds between ledger pulls (default 120)")
    p.add_argument("--board-interval", type=float, default=600, help="seconds between board reads when self-filling")
    p.add_argument("--no-board", action="store_true", help="never read the priority table")
    p.add_argument("--session", default="", help="own session id (bound into the sidecar)")
    p.add_argument("--sidecar", default="")
    p.add_argument("--spec", default="")
    p.add_argument("--dir", default="", help="repo dir for the send adapter (default: spec dir)")
    p.add_argument("--ledger-dir", default="")
    p.add_argument("--no-sync", action="store_true", help="local ledger only (tests)")
    p.add_argument("--test", action="store_true", help="fire LEDGER-WAKE-TEST once and exit")
    p.set_defaults(func=cmd_ledger_watch)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    add_parser(sp)
    a = ap.parse_args()
    sys.exit(a.func(a))
