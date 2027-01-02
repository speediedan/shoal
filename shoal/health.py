#!/usr/bin/env python3
"""shoal health quorum (architecture doc §6): watchers of the watchers, no model tokens.

    shoal health --spec <shoal.json> --instance a|b [--dry-run]     # what the two timers run

Two identical systemd timers per host (`shoal-<id>-health-a` at *:0/5, `-b` at *:2/5) run
`health`. They share one state file under an flock, so whichever runs first acts; each run
self-ticks and checks its peer's tick, and a peer silent past 15 min pages the maintainer
once. That mutual check is the quorum.

Each run evaluates every worker role against the policy table below and, when a condition
has outlived its leeway, climbs that condition's ladder: wake, wake again, page the
maintainer. A condition INSTANCE is keyed by its evidence (offer id, dead pid, target, last
boundary), so a new instance restarts the ladder and one instance never escalates twice.

  condition          evidence                                   ladder (minutes since evidence)
  unacked-work       open offer to an idle role (or --now) newer than its queue version   wake@10 wake@30 page@60
  wait-resolved      a machine-checkable wait target is no longer pending, or every reservation  wake@15 restart@60
                     a research wait on a `time:` target names has ended
  capacity-freed     a GPU another role's reservation, a lease or a queued ticket held is free now on a pool  wake@0
                     host, with enough free there for a local role in a GPU wait (once per freeing event; not
                     held by wake_gap_min)
  grant-idle         GPUs a pool reservation holds for a sleeping role have done nothing since the grant  wake@0 (once a
                     reservation; not held by wake_gap_min)
  asks-on-return     the maintainer came back; a role holding asks has not written since    wake@3 (once a return)
                     (or one waiting on the maintainer)
  blocker-resolved   a next item's role or provider blocker cleared                         wake@0
                     (none when it is the role's wait target, or the watcher or wait-resolved already told the
                     role of that target)
  wait-validity      any CI / lease / job wait, every validity_wake_min (default 90)       wake@V  wake@2V restart@3V
                     (not a target its provider confirms pending, under wait discipline; a restart is held
                     mid-turn, and pages only when it fails)
  lease-orphan       (watch_leases) a lease its provider marks orphaned, since its owner ended   page@30
  watcher-dead       ledger-watch pid gone, session between turns                          wake@10 page@40
  wakes-held         the role's live watcher holds new events for an attached client       page@30 (once a hold)
                     (`codex resume`, `muse resume`); while it holds, the role's other ladders hold too.
                     Offline, a card's client is ended at 60 (detach_cards; a held Claude restart too). A context
                     restart held at 1.3x its limit or more: offline ended at 15; online paged once, then ended
                     15 min after that page
  question-attached  the maintainer is offline and the role's live watcher holds events at  page@0 (once a hold,
                     an open question while a client is attached (`claude attach`), past       to the operator seats)
                     features.health.question_attached_min (10): the answer waits for that
                     client. Paged to the seats `offline on --proxy` recorded, with the remedy
                     (`shoal detach`); never detached from here
  question-held      the maintainer is offline and the role's live watcher has held events   page@0 (once a hold,
                     at an open question with no client attached, past                       to the operator seats)
                     features.health.question_held_min (30). The page says whether an answer
                     is pending and the remedy (`re ask <n> [<id>]` from the Asks path, which
                     the watcher delivers through the question; or attach and answer)
  wakes-deferred     the role's live watcher has held events for the Claude session's own     page@0 (once an episode,
                     background work past features.health.deferred_work_min (60): names how   to the maintainer, or
                     long, how many and what Claude lists in flight. Never stops the session  offline to the seats)
  stale-active      status active, no ledger write, session between turns                wake@90 page@180
  user-waits         waiting on the maintainer: never wakes the role; one daily digest page
  restart-retry      a restart that failed (restart_record), its Claude session not running    restart after its backoff
                     (any restart that fails stays due: 5, 10, 20, then 30 min apart; paged after 3 in a row)
  harness-missing    a harness CLI this host's roles need resolves nowhere                     page@30
  job-throttled      a job on this host whose cgroup's full memory pressure averages 50% or more over 60 s
                     (jobs.THROTTLE_FULL_PCT): a WARN line when first seen, a page if it stays so    page@30
  host-memory        this host stalled or ran out of memory with no shoal job to stop, or its resource
                     sampler stopped (host_memory.py); one shoal a host reports it                page@0
  session-memory     the sessions' shared memory limit neared, or a command killed at it          note, and its role told
  claude-daemon      a Claude daemon or session a closing Herdr terminal would end (its HC_SCOPE)  page@10
  parked-live        a role recorded as parked has a running session, turn, client or ledger-watch   page@20
                     (park.live_while_parked): parked means none of them

Wakes go through direct session wake (backends.Backend.wake), one implementation per
ecosystem: opencode -> a send to the session; Claude with a live ledger-watch -> a wake
request file the watcher delivers (/tmp/<id>/wake-<slug>); Claude with a dead watcher -> a
direct wake (`claude --bg --resume`, after a stop when the session is idle at its prompt). In
user-offline mode, maintainer pages are deferred and delivered as one summary when the
maintainer is back.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "telemetry"))
from ledger import OFFER_WRITERS, SYSTEM_WRITER  # noqa: E402

import accounts  # noqa: E402
from briefs import HEADLESS  # noqa: E402 - harnesses whose turns have no question tool (Codex, Muse)
import config  # noqa: E402
import providers  # noqa: E402
from roles import ShoalSpec, find_spec, host_of, is_detached_wake, is_home, is_local, state_dir  # noqa: E402

TOOL_PATH = config.tool_path()
_ENV = config.tool_env()
PEER_STALE_MIN = 15
ATTACHED_PAGE_MIN = 30  # a restart held for an attached client pages once after this (and `wakes-held` pages at it)
# features.health.detach_cards (default on): while the maintainer is offline, a role card's native client left attached
# past this grace is ended (SIGTERM to that client only; the session is untouched and the card falls back to its
# read-only view), so the wakes or the restart it holds go through (2026-11-22..24: three stalls of hours, each ended by
# hand the same way). An hour is twice the hold's page, so an online maintainer always hears of a hold first
CARD_DETACH_MIN = 60
# a Claude context restart held for a context at CARD_DETACH_FAR_X times its limit or more has a bound whether or not
# the maintainer is online: every turn re-reads that context (2026-11-23/24: a session held overnight made 758 calls
# above 500k, to 945k, about 43M cost-eq above a restart's). Offline a card's client is ended CARD_DETACH_FAR_MIN into the
# hold; online the person is paged once when it passes, and a card's client is ended CARD_DETACH_FAR_MIN after that page
CARD_DETACH_FAR_MIN = 15
CARD_DETACH_FAR_X = 1.3
CARD_DETACH_WAIT_S = 5.0
# features.health.question_attached_min: while the maintainer is offline, a client attached at a Claude role's open
# question this long (from when its watcher first saw it there) is paged to the operator seats (`question-attached`)
QUESTION_ATTACHED_MIN = 10
# features.health.question_held_min: while the maintainer is offline, a role's watcher holding its wakes this long at an
# open question with no client attached is paged to the operator seats (`question-held`)
QUESTION_HELD_MIN = 30
# features.health.deferred_work_min: a role's watcher holding its wakes this long for the Claude session's own background
# work is paged (`wakes-deferred`). Work in flight wakes the session when it ends, so a short hold is right and needs
# nobody; an hour is when unacked work pages too, and a run longer than that (a suite, a build) costs one page an episode
DEFERRED_WORK_MIN = 60
LADDERS = {
    "unacked-work": [(10, "wake"), (30, "wake"), (60, "page")],
    # a role that slept through its wake on a resolved wait is handed to a fresh session at that wait: a page asked the
    # maintainer to do what the quorum can (2026-11-18); a page only when the restart fails
    "wait-resolved": [(15, "wake"), (60, "restart")],
    # GPU capacity a role in a GPU wait could use freed elsewhere on the pool (capacity_freed): news for the role to
    # judge, once per freeing event; a role that lets it pass keeps its wait
    "capacity-freed": [(0, "wake")],
    # GPUs granted to a role that sleeps on something else and have not been used since (grant_idle): once a reservation
    "grant-idle": [(0, "wake")],
    "watcher-dead": [(10, "wake"), (40, "page")],
    # an interactive client attached to an exec session (a native view opened from the role's card and left open) holds
    # every wake its watcher would deliver, rightly, but silently: one page per hold (2026-11-22: a user offer sat 6 h)
    "wakes-held": [(ATTACHED_PAGE_MIN, "page")],
    # a client attached at a Claude role's open question holds the answer the watcher would deliver through it, rightly,
    # while a person may be there; with the maintainer offline nobody is, so the seats acting for them are paged once a
    # hold, past question_attached_min (2026-12-05/06: a view left open from another host held a role's answers for 9 h,
    # and health said only that its wakes were held)
    "question-attached": [(0, "page")],
    # a role's watcher holding its wakes at an open question with no client attached waits for an answer only the
    # maintainer can give: with them offline, past question_held_min, the seats acting for them are paged once a hold,
    # with whether an answer is already there to deliver (2026-12-06: a background session's question held every wake
    # for ten hours, and health said only `unacked-work step1:wake -> held`, every tick)
    "question-held": [(0, "page")],
    # a role's watcher deferring every wake for background work in its session trusts that work to end and wake it. Work
    # that never ends (a hung shell, a watch, a monitor) holds them for good, and nothing said so (2026-12-06: 9 h, an
    # operator's request among them; another role three days): one page an episode, past deferred_work_min
    "wakes-deferred": [(0, "page")],
    "stale-active": [(90, "wake"), (180, "page")],
    # features.waitdiscipline (architecture doc §3.5, §6): no wait is silent past its rescan,
    # and a peer's wait on you is work you are woken for
    "wait-expired": [(0, "wake"), (60, "wake"), (120, "page")],
    "blocking-unscheduled": [(30, "wake"), (120, "page")],
    "parked-work": [(30, "wake"), (90, "wake"), (180, "page")],
    "hold-long": [(0, "wake"), (240, "page")],
    # a blocker that cleared is news only its role can judge. Once: if the role does nothing, parked-work escalates
    "blocker-resolved": [(0, "wake")],
    # multi-host: a host that stopped beating has no quorum for its roles and nothing here can wake them,
    # so its silence is a page once per episode (the key carries its last beat)
    "host-silent": [(0, "page")],
    # the standby operator seat's own check has stopped (standby.py): nobody would step in for this host's seat
    "standby-late": [(0, "page")],
    # two hosts configured with one `server` name both think the same roles are theirs (double watchers, wakes,
    # launches): a page to rename one, once per clash
    "host-name-clash": [(0, "page")],
    # features.health.watch_checkouts: a shared checkout that cannot take its upstream. Sessions then route around it
    # and it only gets worse, so it is a page, after an hour so that one in use mid-rebase stays quiet
    "checkout-stuck": [(60, "page")],
    # ledger_history.py: lines taken out of the ledger, a rewritten branch, or settings pushed from elsewhere. A page for the
    # operator seat, or a note when the settings that changed decide little (an effort, an account)
    "ledger-history": [(0, "page")],
    # features.health.watch_leases: a lease its provider marks orphaned, counted from when its owner ended. The provider's
    # reaper frees one within minutes (say a 5 min grace, run every 5 min), so still held at 30 is the reaper failing
    "lease-orphan": [(30, "page")],
    # bounded context (context.py): a role past its limit that marked a quiet boundary `--restart-ready` is
    # handed to a fresh session; `auto` mode does it from here, `page` (the default) asks the operator
    "context-restart": [(0, "page")],
    # past its limit in `auto`, at a quiet boundary, with a start doc that fails its contract: the role fixes it first
    "context-doc": [(0, "wake"), (60, "page")],
    # a role waits on a peer that is itself not moving (View.wait_chain): one page to the operator seat, after both have
    # stood 30 min; a linked answer closes it
    "wait-chain": [(30, "page")],
    # a role's handover deferral (context.py `defer`): a note, never a wake or a page. It holds context-restart and
    # context-doc while it lasts, its open and close are health_condition events, and a run prints it when first seen
    "handover-deferred": [],
    # the maintainer's return (user-offline off): a role holding asks raises them. `offline off` wakes only the roles of
    # the host it ran on, so each host's quorum wakes its own, once per return, after RETURN_GRACE_MIN
    "asks-on-return": [(0, "wake")],
    # open asks with no question on screen while the maintainer is online (`unraised_condition`): raised again, twice
    "asks-unraised": [(0, "wake"), (120, "wake")],
    # [accounts] quota_handoff: a role at a quiet boundary whose account nears a 5 h or weekly limit, or is clearly over
    # its share, is handed to the account balancing picks (accounts.balance_pick); a share move is held through the
    # role's cooldown and this host's settle (balance_hold)
    "quota-handoff": [(0, "restart")],
    # a restart that failed (restart_record) whose role no other restarting condition covers this run: tried again once
    # its backoff has passed, and paged after RESTART_FAIL_PAGE failures in a row
    "restart-retry": [(0, "restart")],
    # a harness CLI a local role needs resolves nowhere (`config.harness_missing`): an update takes a minute or so, so
    # one still missing after 30 min is a broken install, paged once
    "harness-missing": [(30, "page")],
    # a job unit on this host whose own cgroup stalls on memory most of the time (jobs.THROTTLE_FULL_PCT): its unit
    # reads `active` while it makes little progress (2026-11-25: an hour in D state at 3 MB/s behind a slice over its
    # MemoryHigh, its GPU reservation idle). A WARN line when first seen; a page if it is still so 30 min later
    "job-throttled": [(30, "page")],
    # a Claude daemon or session that carries a Herdr terminal's HC_SCOPE: closing that terminal ends it, and for the
    # daemon every session on the account (2026-11-25, twice). Nothing is wrong yet, so a page only after 10 min
    "claude-daemon": [(10, "page")],
    # the Google Antigravity remote-control daemon is stopped on a host running Google roles: note only, never a page
    # (headless turns run in their own process and keep working without the daemon)
    "google-daemon": [(0, "page")],
    # this host's memory as a whole (host_memory.py, written by `resources watch`): it stalled, ran out with no shoal job to
    # stop, or the sampler that watches it stopped. One page each
    "host-memory": [(0, "page")],
    # an inline command near, or killed at, the memory limit the sessions share: a note to the operator seat, which wakes
    # nobody, and for a kill a message to the role whose command it was
    "session-memory": [(0, "page")],
    # parked means no session, so a parked role with one (resumed by hand, or its stop did not take) or with a watcher is
    # working out of everyone's sight. An unpark under way has a watcher before the spec says so: a page only after 20 min
    "parked-live": [(20, "page")],
}
# the conditions whose ladders restart their role
RESTARTING = ("context-restart", "quota-handoff", "wait-resolved", "wait-validity", "restart-retry")
CONTEXT_AUTO_LADDER = [(0, "restart"), (30, "page")]
# wakes without effect on these end in a context restart at the role's recorded wait, not a page (a page only when the
# restart fails); held while the session is mid-turn
RESTART_NOT_PAGE = ("wait-resolved", "wait-validity")
# conditions that do not reach the role through its watcher, so a hold for an attached client does not hold their ladders
HOLD_EXEMPT = ("wakes-held", "question-attached", "question-held", "wakes-deferred", "watcher-dead", "host-silent",
               "host-name-clash", "checkout-stuck", "lease-orphan", "harness-missing", "job-throttled", "claude-daemon",
               "ledger-history", "google-daemon", "handover-deferred", "parked-live", "host-memory", "session-memory", "standby-late",
               "wait-chain")


def claude_clients(role) -> tuple[list[int], tuple[str, ...]]:
    """(the `claude attach` pids holding a Claude role's session, its session and job ids), one listing read."""
    import park
    from backends import get as get_backend
    row = get_backend("claude")._row(role.session, include_stopped=True) or {}
    if row.get("kind") == "interactive":  # a terminal session, not a card's client
        return [], ()
    return park.claude_attach_pids(role, row), (role.session, park.claude_job(role, row))


def restart_client(role) -> str:
    """Why a person may be in a Claude role's session ('' when nothing says so, or for another harness): the quorum's
    automatic restart waits for them to detach."""
    if role is None or role.ecosystem != "claude" or not role.session:
        return ""
    try:
        import park
        return park._claude_client(role)
    except Exception:  # noqa: BLE001 - an unreadable listing never blocks the restart that would report it
        return ""
# wake economy (architecture doc §7, "When roles wake"): held while the maintainer is away, re-woken for
# the same evidence at most once per REWAKE_MIN, quiet for a while after the maintainer returns (the
# return wakes roles with asks itself), and at least WAKE_GAP_MIN between two health wakes of one role
OFFLINE_HOLD = ("parked-work", "hold-long", "blocking-unscheduled")
REWAKE_CONDS = ("parked-work", "hold-long", "blocker-resolved")
REWAKE_MIN = 720
ONLINE_SETTLE_MIN = 20
WAKE_GAP_MIN = 30
# news that spoils: a GPU freed now may be taken by the next request in minutes, so its wake is not held by the gap
# (each freeing event wakes a role at most once, which is its rate limit)
GAP_EXEMPT = ("capacity-freed", "grant-idle")
REARM_RETRY_MIN = 15
RETURN_GRACE_MIN = 3     # `offline off`'s own wake goes first on its host
RETURN_WINDOW_MIN = 720  # a return older than this is not news to a role that has not written since
ASKS_RAISE_MIN = 10      # an open ask with no question on screen this long after the role's last write is re-raised
HOST_BEAT_MIN = 15
HOST_SILENT_MIN = 60
CI_WAITS = ("remote-ci", "local-ci")
USER_WAITS = ("user-auth", "user-design", "user-feedback")
# Health pages go to the operator seat first (page_operator, `[offline] operator_seats`), and to the maintainer only when
# the seat leaves one open this long, or has itself been silent this long (2026-12-16, the maintainer: far more pushes
# than anyone reads; of that day's nine, one needed them).
OPERATOR_PAGE_MIN = 60
UNACKED_TURN_MAX_MIN = 180  # an unacked request's page waits this long at most for its recipient's running turn to end
OPERATOR_PAGE_KEEP_H = 24  # how far back a silent seat's unread pages are counted
# What only the maintainer can act on is never sent to the seat first: a host that went silent (its seat may be on it).
# The others page through page_user directly: the waits digest, a sign-in about to end or ended, a dead health peer.
PERSONAL_CONDITIONS = ("host-silent",)
USER_WAIT_CONDITIONS = ("wait-expired", "hold-long")  # the maintainer's own when the wait is on them (USER_WAITS)


def utcnow() -> datetime.datetime:
    """Now; SHOAL_HEALTH_SHIFT_MIN (tests only) moves the clock forward to exercise the ladders."""
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=float(config.env("HEALTH_SHIFT_MIN", "0") or 0))


def ladder_of(ladders: dict, k: str, c: dict) -> dict:
    """The ladder of a condition, begun at its first sighting. One whose `since` can move on under the same key (`moves`)
    counts from the latest, until its first step is taken: measured 2026-12-23, two wait-chain pages came 30 min after the
    first sighting although the peer had written several times since."""
    lad = ladders.setdefault(k, {"since": c["since"] if not c.get("first_seen") else iso(), "step": 0})
    if c.get("moves") and not lad["step"] and c["since"] > lad["since"]:
        lad["since"] = c["since"]
    return lad


def iso(dt: datetime.datetime | None = None) -> str:
    return (dt or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(ts: str) -> datetime.datetime | None:
    try:
        return datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def age_min(ts: str) -> float | None:
    t = parse(ts or "")
    return None if t is None else (utcnow() - t).total_seconds() / 60


def continuation_cfg(spec: ShoalSpec) -> dict | None:
    """features.continuation: true or {"after_min": N}; None when off."""
    c = (spec.features or {}).get("continuation")
    if not c:
        return None
    return c if isinstance(c, dict) else {}


def health_cfg(spec: ShoalSpec) -> dict:
    h = (spec.features or {}).get("health")
    return h if isinstance(h, dict) else {}


def detach_cfg(spec: ShoalSpec) -> dict | None:
    """features.health.detach_cards: true (the default) or {"after_min": N}; None when false."""
    v = health_cfg(spec).get("detach_cards", True)
    if not v:
        return None
    after = v.get("after_min", CARD_DETACH_MIN) if isinstance(v, dict) else CARD_DETACH_MIN
    try:
        return {"after_min": float(after)}
    except (TypeError, ValueError):
        return {"after_min": float(CARD_DETACH_MIN)}


def question_attached_min(spec: ShoalSpec) -> float:
    """features.health.question_attached_min (default QUESTION_ATTACHED_MIN)."""
    try:
        return float(health_cfg(spec).get("question_attached_min", QUESTION_ATTACHED_MIN))
    except (TypeError, ValueError):
        return float(QUESTION_ATTACHED_MIN)


def question_attached(spec: ShoalSpec, role, hold: dict, offline: bool) -> dict | None:
    """The `question-attached` condition for a role whose live watcher holds events at an open question while a client is
    attached (ledger_watch.current_hold's `client_pid`), the maintainer offline, past question_attached_min; else None.
    Keyed by the client and the hold, so it pages once a hold."""
    pid = int(hold.get("client_pid") or 0)
    if not offline or not pid or role is None:
        return None
    since = hold.get("client_since") or hold.get("since") or ""
    held_min = age_min(since)
    if held_min is None or held_min < question_attached_min(spec):
        return None
    host = host_of(role, spec) or config.server()
    return {"slug": role.slug, "condition": "question-attached", "key": f"question:{pid}:{since}", "since": since,
            "pid": pid, "host": host,
            "detail": f"held: client attached (pid {pid} on {host}) with an open question; user offline. Its watcher has "
                      f"held {hold.get('events', 0)} event(s) for {held_min:.0f} min ({hold.get('client') or f'pid {pid}'}): "
                      f"an answer goes through the question only once that client exits. If nobody is typing in it, "
                      f"run `shoal detach --shoal {spec.sid} --slug {role.slug}` (ends that client only; the session, its "
                      f"watcher and any view stay, and the watcher delivers at its next tick)"}


def question_held_min(spec: ShoalSpec) -> float:
    """features.health.question_held_min (default QUESTION_HELD_MIN)."""
    try:
        return float(health_cfg(spec).get("question_held_min", QUESTION_HELD_MIN))
    except (TypeError, ValueError):
        return float(QUESTION_HELD_MIN)


def question_held(spec: ShoalSpec, view, role, hold: dict, sc: dict, offline: bool) -> dict | None:
    """The `question-held` condition for a role whose live watcher has held its wakes at an open question (`question`,
    ledger_watch.current_hold) with no client attached (that is `question-attached`), the maintainer offline, past
    question_held_min; else None. Keyed by the hold, so it pages once a hold. Says whether the maintainer's answer is
    already among the undelivered events (ledger_watch.pending_answers): the watcher delivers one through the question at
    its next tick unless something keeps it (ledger_watch.question_stays, said with it)."""
    if not offline or role is None or hold.get("reason") != "question" or hold.get("client_pid"):
        return None
    since = hold.get("since") or ""
    held_min = age_min(since)
    if held_min is None or held_min < question_held_min(spec):
        return None
    import ask_answers
    import ledger_watch
    try:
        got = ledger_watch.pending_answers(view, role.slug, sc)
    except Exception:  # noqa: BLE001 - an unreadable ledger is said as unknown
        got = None
    asks = list((view.current_queue(role.slug) or {}).get("asks") or [])
    named = "; ".join(f"`re ask {i} [{ask_answers.ask_id(t)}]` ({ask_answers.first_line(t, 60)})"
                      for i, t in enumerate(asks[:3], 1))
    if got:
        try:
            why = ledger_watch.question_stays(spec, role, role.session)
        except Exception as exc:  # noqa: BLE001
            why = f"its session could not be read: {str(exc)[:80]}"
        pending = (f"an answer is pending ({', '.join(got[-3:])}): its watcher delivers it through the question at its "
                   f"next tick" + (f", but not now: {why}" if why else ""))
    elif got is None:
        pending = "whether an answer is pending could not be read"
    else:
        pending = "no answer is pending"
    return {"slug": role.slug, "condition": "question-held", "key": f"question-held:{since}", "since": since,
            "answer_pending": bool(got),
            "detail": f"held: its session has sat at an open question for {held_min:.0f} min with no client attached; "
                      f"user offline. Its watcher holds {hold.get('events', 0)} event(s) until it is answered; "
                      f"{pending}. Remedy: answer through the Asks path, `shoal msg --shoal {spec.sid} --to {role.slug} "
                      f"--wake --text \"re ask <n> [<id>] <answer>\"`" + (f" ({named})" if named else "")
                      + ", which its watcher delivers through the question (it stops the turn and resumes it with the "
                      "answer); or attach to the session and answer it there"}


def deferred_work_min(spec: ShoalSpec) -> float:
    """features.health.deferred_work_min (default DEFERRED_WORK_MIN)."""
    try:
        return float(health_cfg(spec).get("deferred_work_min", DEFERRED_WORK_MIN))
    except (TypeError, ValueError):
        return float(DEFERRED_WORK_MIN)


def listed_in_flight(session: str) -> str:
    """What Claude lists in flight for a session, each task with shoal's own evidence (backends.in_flight_text)."""
    try:
        from backends import get as get_backend, in_flight_text
        row = get_backend("claude")._row(session, include_stopped=True) or {}
        return in_flight_text(row, claude_job_state(row)) if row else "unknown (its session is not listed)"
    except Exception as exc:  # noqa: BLE001 - the hold is the news; what holds it is said when it can be read
        return f"unknown ({str(exc)[:60]})"


def wakes_deferred(spec: ShoalSpec, role, held: dict) -> dict | None:
    """The `wakes-deferred` condition for a role whose live watcher has held its wakes for its Claude session's own
    background work (ledger_watch.current_deferral) past deferred_work_min; else None. Keyed by the episode's start. The
    detail names what Claude lists in flight, each task with shoal's own evidence (listed_in_flight). It only
    reports: the watcher itself delivers once the work is proven over (backends.work_is_over)."""
    since = held.get("since") or ""
    held_min = age_min(since)
    if role is None or held_min is None or held_min < deferred_work_min(spec):
        return None
    listed = listed_in_flight(role.session)
    return {"slug": role.slug, "condition": "wakes-deferred", "key": f"deferred:{since}", "since": since,
            "detail": f"its watcher has held {held.get('events', 0)} event(s) for {held_min:.0f} min, undelivered: its "
                      f"session has background work in flight. Claude lists {listed}. If that should have ended, stop it "
                      f"in the session (attach, `/tasks`) and the watcher delivers at its next tick; if it is real work, "
                      f"leave it"}


def tell_seat(label: str, text: str) -> str:
    """Wake a standalone seat saved on this host with `text`, between its turns (handoff_flow.wake_seat; tests replace
    this)."""
    import handoff_flow
    return handoff_flow.wake_seat(label, text)


def page_seats(spec: ShoalSpec, view, text: str, state: dict, dry_run: bool = False) -> str:
    """A page for the operator seats acting for the offline maintainer: the seats `offline on --proxy` recorded with the
    mode (or the host's `[offline] operator_seats` it recorded then). Each gets plain mail to `ext:<label>`, which its
    mail watch reads, and a seat saved on this host is woken with it between its turns; the maintainer reads it in the
    return summary too (deferred_pages). With no seat recorded it is a maintainer page (deferred while offline)."""
    import worker
    here = config.server()
    um = view.user_offline() or {}
    seats = [s for s in (worker.parse_seat(x, here) for x in (um.get("proxy") or [])) if s]
    if not seats:
        return page_user(spec, text, state, dry_run) + " (no operator seat recorded: `offline on --proxy`)"
    names = [worker.seat_name(s, here) for s in seats]
    if dry_run:
        return f"page seat(s) {', '.join(names)} (dry-run)"
    from ledger import Ledger
    led = Ledger(spec.sid, root=spec.ledger_dir)
    out = []
    for s, name in zip(seats, names):
        try:
            led.append(SYSTEM_WRITER, "msg", to=f"ext:{s['label']}", kind="info", text=text[:500])
            how = "mailed"
        except Exception as exc:  # noqa: BLE001 - one seat's record never stops the others
            how = f"mail FAILED ({str(exc)[:60]})"
        if s["host"] == here:
            try:
                how += "; " + tell_seat(s["label"], text)
            except Exception as exc:  # noqa: BLE001
                how += f"; not woken: {str(exc)[:80]}"
        else:
            how += f" (its mail watch on {s['host']} reads it)"
        out.append(f"{name}: {how}")
    state.setdefault("deferred_pages", []).append({"ts": iso(), "text": text[:400]})
    return "page seat(s) " + "; ".join(out)


# ---- a card's native client left attached while the maintainer is offline -----------------------------------------

def signal_client(pid: int) -> None:
    """SIGTERM to one client process (tests replace this)."""
    os.kill(pid, signal.SIGTERM)


def client_gone(pid: int) -> bool:
    return not os.path.exists(f"/proc/{pid}")


def own_process(pid: int) -> bool:
    """True when `pid` runs on this host as this user: the quorum never signals another user's process."""
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return False


def card_detach(spec: ShoalSpec, role, find, since: str, held: str, lad: dict, acts: list, step: str, offline: bool,
                dry_run: bool = False, far: bool = False, online: bool = False) -> bool:
    """End a role card's native client that holds `held` (its wakes, or its restart) since `since`, when the maintainer
    is offline (or `online`: a context restart held far past its limit, `since` being the page that said so),
    features.health.detach_cards is on and the hold has outlived its grace (CARD_DETACH_MIN, or
    CARD_DETACH_FAR_MIN when `far`). Only a client positively identified as a card's (ledger_watch.card_client: its
    parents reach the role's observer or `shoal view`, naming the role or one of its session ids) and owned by this user on
    this host is signalled, once per hold and with SIGTERM only; a client started by hand is never touched. Records the
    detach as a ledger msg to `user`. `find()` gives (the attached client pids, the role's session ids), read only once
    the grace is up. True when the client was ended (its hold then lifts at the watcher's next tick, or the next run's
    restart), so the caller's ladder waits for that rather than paging the hold."""
    if lad.get("detached") or lad.get("detach_failed"):
        # once a hold: a client that would not go is the page's to raise, and so is one opened after the maintainer is back
        return bool(lad.get("detached")) and (offline or online)
    cfg = detach_cfg(spec)
    if cfg is None or not (offline or online) or role is None:
        return False
    grace = min(cfg["after_min"], CARD_DETACH_FAR_MIN) if far else cfg["after_min"]
    held_min = age_min(since) or 0.0
    if held_min < grace:
        return False
    try:
        pids, sessions = find()
    except Exception:  # noqa: BLE001 - an unreadable listing never ends a client
        return False
    if not pids:
        return False
    import ledger_watch as lw
    client, wrapper = 0, ""
    for pid in pids:
        client, wrapper = lw.card_client(pid, spec.sid, role.slug, sessions)
        if client:
            break
    if not client or not own_process(client):
        key = ",".join(str(p) for p in pids)
        if lad.get("not_card") != key:
            lad["not_card"] = key
            acts.append((role.slug, step, f"not detached: the client (pid {key}) is not a card's viewer on this host "
                                          "(a client started by hand is left to its owner)"))
        return False
    cmd = lw.client_cmd(lw.proc_argv(client)) or "?"
    when = (f"after {held_min:.0f} min while you were offline" if offline else
            f"{held_min:.0f} min after the page that its context passed {CARD_DETACH_FAR_X:g}x its limit")
    text = (f"{role.slug}: detached the card's interactive client (pid {client}, `{cmd}`) {when}; it held {held}; the "
            f"card is back to its read-only view")
    if dry_run:
        acts.append((role.slug, step, f"would detach (dry-run): {text}"))
        return False
    lad["detach_failed"] = iso()
    try:
        signal_client(client)
    except OSError as exc:
        acts.append((role.slug, step, f"detach FAILED (pid {client}: {exc})"))
        return False
    deadline = time.time() + CARD_DETACH_WAIT_S
    while not client_gone(client) and time.time() < deadline:
        time.sleep(0.2)
    if not client_gone(client):
        acts.append((role.slug, step, f"detach FAILED (pid {client}, `{cmd}`, under {wrapper}, did not exit on SIGTERM "
                                      f"within {CARD_DETACH_WAIT_S:g} s; left as it is)"))
        return False
    lad["detached"] = lad.pop("detach_failed")
    try:
        from ledger import Ledger
        Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "msg", to="user", kind="health", text=text[:500])
        rec = "recorded"
    except Exception as exc:  # noqa: BLE001 - the detach is done; a failed record is said in the run's output
        rec = f"record FAILED ({str(exc)[:60]})"
    acts.append((role.slug, step, f"detached ({wrapper}; {rec}): {text}"))
    return True


# ---- wake adapters -------------------------------------------------------------

def watcher_alive(sid: str, slug: str) -> tuple[bool, dict]:
    from ledger_watch import load_sidecar, sidecar_path
    sc = load_sidecar(sidecar_path(sid, slug))
    pid = sc.get("pid", "")
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmd = fh.read()
        return (b"ledger-watch" in cmd and slug.encode() in cmd), sc
    except (OSError, ValueError):
        return False, sc


def watcher_hold(sid: str, slug: str) -> dict:
    """The hold the role's live watcher records for a person at its session (ledger_watch.current_hold), or {}."""
    from ledger_watch import current_hold
    alive, sc = watcher_alive(sid, slug)
    return current_hold(sc, alive)


def watcher_deferral(sid: str, slug: str) -> dict:
    """The deferral for background work the role's live watcher records (ledger_watch.current_deferral), or {}."""
    from ledger_watch import current_deferral
    alive, sc = watcher_alive(sid, slug)
    return current_deferral(sc, alive)


def wake_path(sid: str, slug: str) -> str:
    return os.path.join(state_dir(sid), f"wake-{slug}")


def wake_text(spec: ShoalSpec, slug: str, reason: str, condition: str = "", banner: str | None = None) -> str:
    """The text of a shoal wake, prefixed with the offline banner while the maintainer is away. `banner`: that banner
    as the caller already read it (a verb waking several roles reads the ledger once, not once per wake)."""
    text = (f"SHOAL-WAKE {slug}@{spec.sid} [{condition or 'request'}]: {reason} || run "
            f"`shoal next --shoal {spec.sid} --slug {slug}`, act, write ONE `shoal queue`, re-arm your watcher.")
    # every wake carries the offline state, because a role that skips `next` never sees the banner
    # (measured 2026-09-24: a lane raised a blocking merge question 3 h into an offline window)
    try:
        if banner is None:
            from ledger import Ledger, View
            from worker import offline_banner
            banner = offline_banner(View(Ledger(spec.sid, root=spec.ledger_dir, sync=False), spec))
        if banner:
            text = banner + " || " + text
    except Exception:  # noqa: BLE001 - a wake must never fail on its annotation
        pass
    try:
        import context as _ctx
        role = spec.role(slug)
        adv = _ctx.advisory(spec, role) if role is not None else ""
        if adv:
            text += " || " + adv
    except Exception:  # noqa: BLE001
        pass
    return text


def request_wake(spec: ShoalSpec, slug: str, reason: str, condition: str = "", dry_run: bool = False,
                 banner: str | None = None) -> str:
    """Wake one role through its ecosystem's direct session wake (backends.Backend.wake);
    returns the channel used. `banner`: the offline banner as already read (wake_text). While a restart of the role runs
    (`restart_lock_held`) nothing is woken."""
    role = spec.role(slug)
    if role is None:
        return "no-such-role"
    if not is_local(role, spec):
        # the role's own host delivers its wakes (its watcher reads the ledger; its quorum runs there)
        return f"remote (skipped: {slug} runs on {role.server or spec.home}, whose watcher and quorum wake it)"
    if restart_lock_held(spec.sid, slug):
        # the spec names the old session until the restart ends: a wake now resumes the session the restart has just
        # stopped, beside the new one, which reads the ledger at its start anyway
        return f"skipped (a restart of {slug} is running; its new session reads the ledger at its start)"
    text = wake_text(spec, slug, reason, condition, banner)
    from backends import get as get_backend
    try:
        backend = get_backend(role.ecosystem)
    except Exception as exc:  # noqa: BLE001
        return f"no-adapter ({str(exc)[:80]})"
    return backend.wake(spec, role, text, condition=condition, dry_run=dry_run)


def request_wake_anywhere(spec: ShoalSpec, slug: str, reason: str, condition: str = "") -> str:
    """`request_wake`, also for a role on another host: there a msg with `wake` goes on the ledger and the role's own
    watcher delivers it (ledger_watch.system_wakes). Measured 2026-12-29: the idle-GPU watch of one host "woke" a lead that
    runs on another, which came to `remote (skipped ...)` and nothing else; the lead heard of the card half an hour later,
    from another watch."""
    role = spec.role(slug)
    if role is None or is_local(role, spec):
        return request_wake(spec, slug, reason, condition)
    from ledger import SYSTEM_WRITER, Ledger
    ev = Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "msg", to=slug, kind="health", wake=True, text=reason[:900])
    return f"ledger [{ev['id']}] (the watcher on {role.server or spec.home} delivers it)"


def page_channels(spec: ShoalSpec) -> list[str]:
    """The spec's page channels (`features.health.page`): one channel string, or a list of them.
    Known forms: `gh-issue:<owner/repo>#<n>` and `ntfy:<target>`, where the ntfy target is a full
    URL, a `<host>/<topic>` (https assumed), or a bare topic on ntfy.sh."""
    page = health_cfg(spec).get("page")
    if isinstance(page, str) and page:
        return [page]
    if isinstance(page, list):
        return [str(p) for p in page if p]
    return []


def ntfy_url(channel: str) -> str:
    rest = channel[len("ntfy:"):]
    if rest.startswith(("http://", "https://")):
        return rest
    return f"https://{rest}" if "/" in rest else f"https://ntfy.sh/{rest}"


def post_ntfy(channel: str, title: str, text: str) -> None:
    """One ntfy publish (raises on failure; the caller reports it like a failed gh-issue post).
    An access token, when the server needs one, comes from $SHOAL_NTFY_TOKEN, never the spec, and goes only to a server the
    host names (`[pages] token_hosts`), over https: the channel itself is the spec's."""
    import urllib.parse
    import urllib.request
    import config
    req = urllib.request.Request(ntfy_url(channel), data=text.encode(), method="POST")
    req.add_header("Title", title)
    req.add_header("Priority", "high")
    req.add_header("Tags", "warning")
    token, at = config.env("NTFY_TOKEN"), urllib.parse.urlsplit(ntfy_url(channel))
    if token and at.scheme == "https" and (at.hostname or "") in config.page_token_hosts():
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - the URL is the spec's own
        resp.read()


def deliver_page(spec: ShoalSpec, text: str) -> str:
    """Deliver one page to every configured channel; returns the suffix naming what happened
    (`+gh-issue+ntfy`, or a FAILED note per failed channel). Never raises: a dead channel must
    not stop the quorum run that paged."""
    out = []
    for channel in page_channels(spec):
        if channel.startswith("gh-issue:"):  # a place the maintainer is notified, not only the ledger
            repo, _, num = channel[len("gh-issue:"):].partition("#")
            r = subprocess.run(["gh", "issue", "comment", num, "--repo", repo, "--body",
                                f"**shoal {spec.sid} page** ({iso()}): {text[:1500]}"],
                               capture_output=True, text=True, timeout=60, env=_ENV)
            out.append("+gh-issue" if r.returncode == 0 else f" (gh-issue FAILED rc={r.returncode})")
        elif channel.startswith("ntfy:"):
            try:
                post_ntfy(channel, f"shoal {spec.sid} page", text[:1000])
                out.append("+ntfy")
            except Exception as exc:  # noqa: BLE001
                out.append(f" (ntfy FAILED {str(exc)[:60]})")
    return "".join(out)


def page_user(spec: ShoalSpec, text: str, state: dict, dry_run: bool = False, limit: int = 500, outside: str = "",
              ladder: str = "") -> str:
    """A maintainer page is one ledger msg to `user`, cut at `limit`; deferred while the maintainer is offline. `outside`
    is what the page channels (an issue, a push service) get instead, for a text that must not leave the ledger. `ladder`
    is the key of the ladder that pages: kept with a deferred page, so the return sends it only if that still holds."""
    from ledger import Ledger, View
    led = Ledger(spec.sid, root=spec.ledger_dir)
    view = View(led, spec)
    if view.user_offline() is not None:
        state.setdefault("deferred_pages", []).append({"ts": iso(), "text": text[:400],
                                                       **({"ladder": ladder} if ladder else {})})
        return "deferred (user offline)"
    if dry_run:
        return "page (dry-run)"
    led.append(SYSTEM_WRITER, "msg", to="user", kind="health", text=text[:limit])
    return "page" + deliver_page(spec, outside or text)


def operator_page_min(spec: ShoalSpec) -> float:
    """features.health.operator_page_min (default OPERATOR_PAGE_MIN): how long the operator seat has a page before the
    maintainer gets it; 0 or false sends every page straight to the maintainer."""
    v = health_cfg(spec).get("operator_page_min", OPERATOR_PAGE_MIN)
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return float(OPERATOR_PAGE_MIN)


def page_seat_list(view) -> list[dict]:
    """The operator seats a page goes to first: those acting for the offline maintainer (`offline on --proxy`), else
    this host's `[offline] operator_seats`."""
    import worker
    here = config.server()
    texts = list((view.user_offline() or {}).get("proxy") or []) or config.operator_seats()
    return [s for s in (worker.parse_seat(x, here) for x in texts) if s]


def page_operator(spec: ShoalSpec, text: str, state: dict, dry_run: bool = False, ladder: str = "",
                  note: bool = False) -> str:
    """A page for whoever operates the group: mail to each operator seat (`ext:<label>`), whose own mail watch wakes it
    (and the seat watchdog behind that), online or offline, on no page channel. With no seat configured, or
    `operator_page_min` 0, it is a maintainer page. `ladder` is the key of the ladder that pages: the page is kept in
    `state["operator_pages"]` and goes to the maintainer if that still holds, with no linked answer, after
    `operator_page_min` (escalate_operator_pages). `note` is for news with nothing to do about it yet: mail of kind
    `note`, which wakes no seat by itself (it is read at the next wake) and is never escalated."""
    from ledger import Ledger, View
    import worker
    kw = {"ladder": ladder} if ladder else {}
    led = Ledger(spec.sid, root=spec.ledger_dir)
    seats = page_seat_list(View(led, spec)) if operator_page_min(spec) else []
    if not seats:
        return page_user(spec, text, state, dry_run, **kw) if dry_run or kw else page_user(spec, text, state)
    names = ", ".join(worker.seat_name(s, config.server()) for s in seats)
    if dry_run:
        return f"page seat {names} (dry-run)"
    ids, failed = [], ""
    for s in seats:
        try:
            ids.append(led.append(SYSTEM_WRITER, "msg", to=f"ext:{s['label']}", kind="note" if note else "health",
                                  text=text[:500])["id"])
        except Exception as exc:  # noqa: BLE001 - one seat's record never stops the others
            failed = str(exc)[:60]
    if not ids:
        return page_user(spec, text, state, dry_run, **kw) + f" (mail to seat {names} FAILED: {failed})"
    if ladder and not note:
        state.setdefault("operator_pages", []).append({"ts": iso(), "ids": ids, "text": text[:400], "ladder": ladder,
                                                       "seats": names})
    return f"{'note to' if note else 'page'} seat {names}"


def seat_activity(label: str) -> float | None:
    """Epoch seconds of a saved seat's last activity on this host; None when it is not saved here or cannot be read."""
    try:
        ui = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
        if ui not in sys.path:
            sys.path.insert(0, ui)
        import handoff_flow
        import seat_watchdog
        return seat_watchdog.last_activity(handoff_flow.standalone_entry(label))
    except Exception:  # noqa: BLE001 - HandoffError (not saved here) or an unreadable registry
        return None


def escalate_operator_pages(spec: ShoalSpec, view, state: dict, live_keys: set, dry_run: bool = False) -> list[str]:
    """What the operator seat left: a page whose condition still holds `operator_page_min` after it was mailed, with no
    linked answer (`msg --re <page id>`), goes to the maintainer, once. So does, on the seat's own host, a seat with no
    activity since a page that old reached it, once per silence: that covers pages with no ladder (a stopped job) and
    pages from other hosts. Returns what was paged."""
    out, wait = [], operator_page_min(spec)
    if not wait:
        return out
    answered = {m.get("re") for m in view.msgs if m.get("re") and
                (m.get("by") == "user" or str(m.get("by") or "").startswith("ext:"))}
    keep = []
    for p in state.get("operator_pages") or []:
        lad = p.get("ladder") or ""
        if lad.startswith("restart|"):
            rec = restart_record(spec.sid, lad.split("|", 1)[1])
            open_ = rec.get("state") == "failed" and bool(rec.get("paged"))
        elif lad.startswith("signin|"):
            parts = lad.split("|", 2)
            open_ = len(parts) == 3 and bool(accounts.signin_failure(parts[1], parts[2]))
        else:
            open_ = lad in live_keys
        if not open_ or answered & set(p.get("ids") or []):
            continue
        if (age_min(p["ts"]) or 0.0) < wait:
            keep.append(p)
            continue
        out.append(page_user(spec, f"{p['text'][:380]} (open {age_min(p['ts']):.0f} min after it was mailed to the operator "
                             f"seat {p['seats']}, unanswered)", state, dry_run, **(
                                 {} if lad.startswith(("restart|", "signin|")) else {"ladder": lad})))
    if keep or state.get("operator_pages"):
        state["operator_pages"] = keep
    silent = state.setdefault("seat_silent", {})
    here = config.server()
    for s in page_seat_list(view):
        if s["host"] != here:
            continue
        old = [m for m in view.msgs_to(f"ext:{s['label']}") if m.get("to") == f"ext:{s['label']}"
               and m.get("by") == SYSTEM_WRITER and m.get("kind") == "health" and m.get("id") not in answered
               and wait <= (age_min(m["ts"]) or 0.0) <= OPERATOR_PAGE_KEEP_H * 60]
        act = seat_activity(s["label"]) if old else None
        unread = [m for m in old if act is None or parse(m["ts"]).timestamp() > act]
        if not unread:
            silent.pop(s["label"], None)
            continue
        if silent.get(s["label"]):
            continue  # paged for this silence
        silent[s["label"]] = iso()
        since = iso(datetime.datetime.fromtimestamp(act, datetime.timezone.utc)) if act else "unknown"
        out.append(page_user(spec, f"the operator seat {s['label']} on {here} has not been active since {since}: "
                             f"{len(unread)} health page(s) wait for it, the first: {str(unread[0].get('text'))[:250]}",
                             state, dry_run))
    return out


# ---- wait-target heuristics ------------------------------------------------------

def target_pending(target: str, slug: str, sid: str = "", upstream: bool = False) -> tuple[bool | None, str]:
    """(True pending | False resolved | None unknown, detail) for a wait target: a lookup in the
    provider registry (providers.py, docs/providers.md)."""
    return providers.resolve(target, slug, sid, upstream=upstream)


def short_line(s: str, n: int = 90) -> str:
    return re.sub(r"\s+", " ", s or "").strip()[:n]


# ---- session liveness -------------------------------------------------------------

# `claude agents --json` turn state -> liveness. `status` is not a turn signal: it reads `busy` for as
# long as any background task runs, and every role keeps its ledger-watch running in the background,
# so every Claude role read as mid-turn and no between-turns condition could fire for one (measured
# 2026-09-29: a role ended its turn with status active and sat 6.6 h unflagged, `state` done,
# `status` busy). An unknown `state` falls back to `status`, which errs toward "busy".
CLAUDE_TURN_STATES = {"working": "busy", "blocked": "blocked", "done": "idle"}
# `state` stopped being a turn signal too (measured 2026-10-08, Claude Code 2.1.286): it reads
# `working` for as long as a background task runs, so every idle role with a live watcher read as
# mid-turn and turn-ended-active / stale-active could not fire. The job's own `tempo` (in
# <claude config dir>/jobs/<id>/state.json) is the turn signal: `active` mid-turn (positive control:
# a session measured mid-turn), `idle` between turns (6 of 6 idle sessions with live watchers),
# `blocked` on a question. Used when present; otherwise `state`, then `status`.
CLAUDE_TEMPO = {"active": "busy", "idle": "idle", "blocked": "blocked"}


def claude_job_state(row: dict) -> dict:
    """The job's state file ({} when unknown), with `_age_s`: seconds since the file was last written. A row may carry
    `tempo`/`inFlight` (and `age_s`) itself (tests)."""
    if row.get("tempo"):
        return {"tempo": row["tempo"], "inFlight": row.get("inFlight") or {}, "fan": row.get("fan") or [],
                "_age_s": float(row.get("age_s") or 0)}
    from backends import fake_sessions
    if fake_sessions() is not None:  # tests: never read the host's real job files
        return {}
    jid = str(row.get("id") or "")
    if not jid or not re.fullmatch(r"[0-9a-f]{6,64}", jid):
        return {}
    from backends import job_base
    path = os.path.join(job_base(jid), "jobs", jid, "state.json")
    try:
        with open(path) as fh:
            st = json.load(fh)
        if not isinstance(st, dict):
            return {}
        st["_age_s"] = max(0.0, time.time() - os.path.getmtime(path))
        return st
    except (OSError, ValueError):
        return {}


def claude_job_tempo(row: dict) -> str:
    """The job's `tempo` ('' when unknown)."""
    return str(claude_job_state(row).get("tempo") or "")


def agents_in_flight(st: dict, row: dict | None = None) -> int:
    """How many of the session's own subagents are running (`inFlight` kinds naming an agent). A
    background shell does not count: a bare `run_in_background` command kept `state` at working and
    hid ended turns (2026-10-08), so only delegated agent work holds a turn open. Where the job lists its tasks
    (`fan`), only the subagents not finished by their own record count (backends.live_tasks): a finished one Claude
    Code still counted kept a seat reading working (2026-11-25)."""
    from backends import in_flight
    fl = in_flight(st)
    if not any("agent" in str(k) for k in fl.get("kinds") or []):
        return 0
    if any(isinstance(t, dict) and t.get("kind") not in ("todo", None) for t in st.get("fan") or []):
        from backends import live_tasks
        return live_tasks(row or {}, st)["agents"]
    try:
        return int(fl.get("tasks") or 0)
    except (TypeError, ValueError):
        return 0


def claude_liveness(row: dict) -> str:
    """'busy'|'blocked'|'idle' from the job's tempo, else `state`, else the raw `status`. A session
    whose turn ended while its own subagents run is still working: their reports re-enter it
    (measured 2026-10-13: three research agents writing proposals read as an idle session)."""
    st = claude_job_state(row)
    tempo = CLAUDE_TEMPO.get(str(st.get("tempo") or ""))
    if tempo == "idle" and agents_in_flight(st, row):
        return "busy"
    if tempo:
        return tempo
    st = str(row.get("state") or "")
    return CLAUDE_TURN_STATES.get(st) or str(row.get("status", ""))


_CLAUDE_ROWS: list = []  # the rows behind the last claude_busy() call


def claude_busy() -> dict[str, str]:
    """sessionId -> 'busy'|'blocked'|'idle' from `claude agents --json` (parsed; never the TTY form), across every
    Claude account on this host (backends.claude_agents)."""
    try:
        from backends import claude_agents, fake_sessions
        fake = fake_sessions()  # SHOAL_FAKE_SESSIONS (tests): no harness call
        if fake is not None:
            rows = list(fake.get("claude") or [])
        elif not accounts.several("claude"):
            from backends import run_harness
            r = run_harness("claude", ["agents", "--json"], wait_s=0, capture_output=True, text=True, timeout=30, env=_ENV)
            rows = json.loads(r.stdout or "[]")
        else:
            rows = claude_agents()
        _CLAUDE_ROWS[:] = rows  # session_between_turns reads a blocked session's row without a second listing
        # keyed by every id a role may have stored: the current conversation, the job id and the job's original
        # conversation (a `/clear` changes the first; backends.claude_find)
        from backends import claude_original
        out = {}
        for e in rows:
            live = claude_liveness(e)
            for k in (str(e.get("sessionId", "")), str(e.get("id", "")),
                      str(e.get("originalSessionId") or claude_original(str(e.get("id", ""))))):
                if k:
                    out.setdefault(k, live)
        return out
    except Exception:
        return {}


def claude_worker_gone(role, cbusy: dict[str, str]) -> bool:
    """True when a Claude role's session is listed (`claude agents --json --all`) with no worker.
    `cbusy` comes from the plain listing, which omits such a session, so only an absent session is
    probed again."""
    if not role.session or any(k.startswith(role.session[:8]) for k in cbusy):
        return False
    try:
        from backends import get as get_backend
        return bool(get_backend("claude").session_dead(role.session))
    except Exception:  # noqa: BLE001
        return False


def claude_transcript(session: str) -> str:
    """The newest transcript file of a Claude session, or "": of its CURRENT conversation, since a `/clear` starts
    a new transcript under a new id (backends.claude_current)."""
    import glob
    from backends import claude_bases
    hits = []
    if session:
        try:
            from backends import claude_current
            cur = claude_current(session)
        except Exception:  # noqa: BLE001
            cur = session
        for b in claude_bases():  # whichever account holds the session (one directory when none is declared)
            base = os.path.join(b, "projects")
            hits = glob.glob(os.path.join(base, "*", f"{cur}*.jsonl")) or glob.glob(os.path.join(base, "*", f"{session}*.jsonl"))
            if hits:
                break
    return max(hits, key=os.path.getmtime) if hits else ""


def claude_prompt_open(row: dict, session: str, tail_bytes: int = 524288) -> bool:
    """A Claude session is at a question prompt: `claude agents` says it waits for input (measured
    2026-10-08: `waitingFor` "input needed" on an AskUserQuestion), or its transcript tail has an
    AskUserQuestion with no result yet. A session that only ended its turn saying it waits on the
    maintainer reads `blocked` too (measured 2026-10-12, waitingFor None, no prompt)."""
    if row.get("waitingFor") or row.get("status") == "waiting":
        return True
    return bool(claude_open_prompt(session, tail_bytes))


# what a `claude agents` row's `waitingFor` says at a question (measured 2026-10-08 and 2026-12-06: "input needed" on an
# AskUserQuestion). Any other value names some other prompt (a permission prompt, say): it holds wakes, but is never
# closed to deliver an answer through it
ROW_QUESTION_WAITS = ("input needed",)


def claude_row_question(row: dict) -> bool:
    """The row says the session waits at a question: `waitingFor` "input needed" (or one naming a question), or status
    `waiting` with nothing said of what for. A row naming another kind of wait is not a question."""
    w = " ".join(str((row or {}).get("waitingFor") or "").lower().split())
    if not w:
        return (row or {}).get("status") == "waiting"
    return w in ROW_QUESTION_WAITS or "question" in w


def claude_question_id(row: dict, session: str) -> str:
    """The id of a Claude session's open question, or '': the transcript's (claude_open_prompt), else, when the row says
    the session waits at a question (claude_row_question), a stand-in `row:<startedAt or pid>`. A background session's
    pending AskUserQuestion is not in its transcript while it is open (measured 2026-12-06: the row said "input needed"
    for ten hours, the transcript ended at the tool call before the question, and attaching showed the question live),
    so the transcript alone saw no question there, and the watcher held the maintainer's answer forever. The stand-in
    changes when the worker does (a question closed to deliver an answer is resumed as a new worker), so one answer still
    never closes two questions."""
    q = claude_open_prompt(session)
    if q or not claude_row_question(row):
        return q
    stamp = (row or {}).get("startedAt") or (row or {}).get("pid") or ""
    return f"row:{stamp}" if stamp else ""


def claude_open_prompt(session: str, tail_bytes: int = 524288) -> str:
    """The id of the newest AskUserQuestion with no result yet in the session's transcript tail, else "". A prompt
    after it closes it too: a turn stopped at the question and resumed (the maintainer's answer, `ledger_watch.through_question`)
    leaves the question without a result."""
    from backends import fake_sessions
    if fake_sessions() is not None:
        return ""
    path = claude_transcript(session)
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - tail_bytes))
            chunk = fh.read().decode(errors="replace")
    except OSError:
        return ""
    open_q: dict[str, bool] = {}  # in order, so the last is the newest
    for line in chunk.splitlines():
        if "AskUserQuestion" not in line and "tool_result" not in line and not (open_q and '"user"' in line):
            continue
        try:
            d = json.loads(line)
            content = (d.get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
        for c in blocks:
            if c.get("type") == "tool_use" and c.get("name") == "AskUserQuestion":
                open_q[str(c.get("id") or "?")] = True
            elif c.get("type") == "tool_result":
                open_q.pop(str(c.get("tool_use_id")), None)
        # a message queued while a question is open is written as a queue operation, so a prompt here starts a new turn
        if (d.get("type") == "user" and content and not d.get("isMeta") and not d.get("isSidechain")
                and not any(c.get("type") == "tool_result" for c in blocks)):
            open_q.clear()
    return next(reversed(open_q), "")


# ---- the account usage limit ------------------------------------------------------------
# The Claude usage limit is account-wide (measured 2026-10-14, 03:06Z to the 04:30Z reset): a turn started
# by a message gets an API error (transcript: `"error": "rate_limit"`, `quotaLimits.resetsAt` epoch), a
# turn started by a task notification gets a grace note and the session usually stops. Every wake or
# relaunch spent inside the limit is lost, so health holds them until the reset and then wakes each
# role the limit touched once (a role lost its wake path and stayed down 13 h otherwise).
LIMIT_LOOKBACK_H = 6
LIMIT_RESET_GRACE_MIN = 2
LIMIT_GRACE_TEXT = "[Usage limit reached"


def claude_limit_marks(session: str, tail_bytes: int = 1048576) -> list[tuple[str, str, int]]:
    """[(ts, 'error'|'grace', resetsAt epoch or 0)] for usage-limit entries in a Claude session's
    transcript tail."""
    path = claude_transcript(session)
    if not path:
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - tail_bytes))
            chunk = fh.read().decode(errors="replace")
    except OSError:
        return []
    out = []
    for line in chunk.splitlines():
        if "rate_limit" not in line and LIMIT_GRACE_TEXT not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        ts = str(d.get("timestamp") or "")[:19] + "Z"
        if d.get("error") == "rate_limit":
            try:
                reset = int((d.get("quotaLimits") or {}).get("resetsAt") or 0)
            except (TypeError, ValueError):
                reset = 0
            out.append((ts, "error", reset))
        elif d.get("type") == "user":
            content = (d.get("message") or {}).get("content")
            text = content if isinstance(content, str) else " ".join(
                str(c.get("text", "")) for c in content or [] if isinstance(c, dict))
            if text.lstrip().startswith(LIMIT_GRACE_TEXT):
                out.append((ts, "grace", 0))
    return out


def update_limit(spec: ShoalSpec, state: dict) -> dict:
    """Fold the Claude roles' usage-limit marks (last LIMIT_LOOKBACK_H hours) into state['limit']:
    {reset: newest known reset, affected: {slug: newest mark}, held: [slugs whose wakes were held],
    woken: the reset already answered with a resume wake}. With several Claude accounts on the host, `accounts` keeps
    each account's own newest reset: a limit is one account's, and holds only its roles' wakes (`limit_until`)."""
    lim = state.get("limit") or {}
    floor = iso(utcnow() - datetime.timedelta(hours=LIMIT_LOOKBACK_H))
    for role in spec.roles:
        if role.ecosystem != "claude" or not role.session or not is_local(role, spec):
            continue
        for ts, _kind, reset in claude_limit_marks(role.session):
            if ts < floor:
                continue
            if reset:
                r = iso(datetime.datetime.fromtimestamp(reset, datetime.timezone.utc))
                if r > lim.get("reset", ""):
                    lim["reset"] = r
                if accounts.several("claude"):
                    per = lim.setdefault("accounts", {})
                    k = accounts.name("claude", role.account)
                    per[k] = max(per.get(k, ""), r)
            aff = lim.setdefault("affected", {})
            aff[role.slug] = max(aff.get(role.slug, ""), ts)
    if lim.get("reset") and lim.get("woken") == lim["reset"] and lim["reset"] < floor:
        lim = {}  # answered and out of the lookback: forget it
    if lim:
        state["limit"] = lim
    else:
        state.pop("limit", None)
    return lim


def limit_until(lim: dict, account: str | None = None) -> str:
    """The reset time while the usage limit is in force (plus a short grace), else "". With `account` (a role's) and
    per-account resets recorded, only that account's limit counts."""
    per = (lim or {}).get("accounts")
    if account is not None and isinstance(per, dict):
        r = per.get(accounts.name("claude", account), "")
    else:
        r = (lim or {}).get("reset", "")
    t = parse(r)
    if t is None or utcnow() >= t + datetime.timedelta(minutes=LIMIT_RESET_GRACE_MIN):
        return ""
    return r


def limit_until_sid(sid: str, account: str | None = None) -> str:
    """limit_until() from a shoal's health state, for processes outside the quorum (ledger-watch)."""
    try:
        return limit_until(json.load(open(os.path.join(state_dir(sid), "health.json"))).get("limit") or {}, account)
    except (OSError, ValueError):
        return ""


def claude_background(role) -> int:
    """How many background tasks (shells, monitors, subagents) a Claude role's job has in flight, from the listing
    `claude_busy` last read: each one re-invokes the session when it ends, so a stop while any runs does not hold. An
    artifact watch is none (backends.in_flight)."""
    from backends import claude_find, in_flight, work_in_flight
    e = claude_find(_CLAUDE_ROWS, role.session) if role.session else None
    st = claude_job_state(e) if e else {}
    fl = in_flight(st)
    try:  # a left-over queued count is not work (backends.QUEUED_STALE_S)
        return int(fl.get("tasks") or 0) + int(fl.get("queued") or 0) if work_in_flight(st) else 0
    except (TypeError, ValueError):
        return 0


def session_between_turns(role, cbusy: dict[str, str], repo_dir: str) -> bool | None:
    # SHOAL_HEALTH_BETWEEN (tests only): comma slugs to treat as proven between turns
    if role.slug in [x for x in config.env("HEALTH_BETWEEN").split(",") if x]:
        return True
    if role.ecosystem == "claude":
        st = next((v for k, v in cbusy.items() if role.session and k.startswith(role.session)), None)
        if st == "blocked":
            # `blocked` means the turn ended: on an open prompt (a question; never between turns), or on a last
            # message that only reads like a question to the user (status idle, no prompt), which IS between
            # turns. Treating both as a question stranded a restart-ready role at 534k for 14 min with no
            # context-restart condition (measured 2026-10-26 on a research role). Same rule as the watcher's
            # claude_session_busy.
            from backends import claude_find
            return not claude_prompt_open(claude_find(_CLAUDE_ROWS, role.session) or {}, role.session)
        return None if st is None else st != "busy"
    if role.ecosystem == "opencode":
        try:
            from backends import get as get_backend
            s = get_backend("opencode").status(role.session, repo_dir)
            return "status:idle" in s if s else None
        except Exception:
            return None
    import exec_harness
    if exec_harness.is_exec(role.ecosystem):
        try:
            from backends import get as get_backend
            s = get_backend(role.ecosystem).status(role.session, repo_dir)
            return "status:idle" in s if s else None
        except Exception:
            return None
    return None


# ---- shared predicates (the quorum's evaluate() and the operator UI's read model) -----------

def watcher_dead(alive: bool, role_status: str, between: bool | None) -> bool:
    """A role's ledger-watch counts as dead when it is not running, the role is not offline, and the
    session is not known to be mid-turn (a session mid-turn arms its watcher at the turn's end).
    `between` is session_between_turns(): True between turns, False mid-turn or on a question,
    None unknown (unknown counts, as a missing watcher on an unknown session is the failure)."""
    return not alive and role_status != "offline" and between is not False


def lazy_rearm(spec: ShoalSpec) -> bool:
    """features.health.lazy_rearm (default on): a dead watcher on a role with nothing to do is not
    worth a turn; the role is woken when work for it appears (architecture doc §7)."""
    return bool(health_cfg(spec).get("lazy_rearm", True))


def watcher_dormant(spec: ShoalSpec, view, role, role_status: str) -> bool:
    """True when a dead watcher needs no wake now: lazy_rearm is on, the role is not active, and the
    ledger holds nothing its watcher would have woken it for (ledger_watch.actionable, board off: a
    self-fill role's board is the digest's or its next wake's). Its next real work raises its own
    condition (unacked-work, wait-resolved, a wake request), and that wake goes direct, re-arming
    included. Waking it only to re-arm cost a cold turn each (2026-10-20: six overnight)."""
    if not lazy_rearm(spec) or role_status == "active":
        return False
    try:
        from ledger_watch import actionable, load_sidecar, sidecar_path
        done = set(filter(None, load_sidecar(sidecar_path(spec.sid, role.slug)).get("delivered", "").split(",")))
        return not [i for i, _ in actionable(view, role.slug, role, spec, board=False) if i not in done]
    except Exception:  # noqa: BLE001 - unknown is not dormant
        return False


def parked_free(spec: ShoalSpec, view, role, q: dict, role_status: str, sub: str,
                live: bool = True) -> tuple[list[str], dict[str, str]]:
    """(next items with no current blocker, {item: why its blocker is stale}) for a role asleep on
    work: idle, or waiting on anything but its own local-ci job (which usually holds the resources
    its next items need). Empty for an observer role (fill=none) and while a freeze is on. `live`
    lets blocker checks call providers (the quorum); the UI passes False to stay off the network."""
    if not ((role_status == "idle" or (role_status == "waiting" and sub != "local-ci"))
            and getattr(role, "fill", "") != "none" and view.freeze() is None):
        return [], {}
    from ledger import item_key
    import blockers as _bl
    stale_nb = _bl.stale(spec, view, role.slug, q, live=live)  # {} unless features.blockers
    nbk = {item_key(x) for x in (q.get("next_blocked") or {})} - set(stale_nb)
    return [x for x in (q.get("next") or []) if item_key(x) not in nbk], stale_nb


# ---- the policy -----------------------------------------------------------------

def validity_applies(sub: str, target: str, pending, disciplined: bool) -> bool:
    """Whether a wait gets periodic `wait-validity` wakes: any CI wait, or any wait on a provider target, except
    `upstream` (it resolves through its target) and, under wait discipline, a target its provider confirms pending.
    That one is a valid wait: wait-resolved wakes the role when it ends, and its rescan cap still expires it. Waking it
    to re-verify cost a cold turn on a build that was running (measured 2026-10-24: az-build:1661, inProgress, woken
    at 90 minutes)."""
    if sub == "upstream" or (pending is True and disciplined):
        return False
    return sub in CI_WAITS + ("research-proto", "research-window") or target.split(":", 1)[0] in providers.kinds()


def blocker_covered(blocker: str, target: str, role_status: str, sub: str, delivered: list[str]) -> str:
    """Why a cleared next-item blocker needs no blocker-resolved wake of its own ('' when it does): it names the target
    the role waits on, which its own waiter, the watcher's WAIT RESOLVED and wait-resolved already cover, or the watcher
    has delivered WAIT RESOLVED for it (its sidecar's `waitdone:<since>:<target>` ids). Most blockers that clear are the
    item's own run, recorded as both its blocker and the role's wait: measured 2026-11-20..26, 59 of 165 blocker-resolved
    wakes named the role's wait target, a second turn for news the role already had."""
    if not blocker:
        return ""
    import blockers as _bl
    names = {blocker, _bl.provider_target(blocker)} - {""}
    if target and target in names and role_status == "waiting" and sub not in USER_WAITS:
        return f"it is your {sub} wait's target, which wakes you itself"
    if any(d.startswith("waitdone:") and any(d.endswith(":" + n) for n in names) for d in delivered):
        return "the watcher delivered WAIT RESOLVED for it"
    return ""


def return_condition(view, slug: str, q: dict) -> dict | None:
    """`asks-on-return` for a role holding asks (or waiting on the maintainer) that has not written since the maintainer
    came back. `offline off` asks each other host to wake its own roles (`--wakes-here`); a host it could not reach, or a
    role that did not write after that wake, is woken here by its own host's quorum, once per return (measured
    2026-11-08: before either, a role on another host was never woken and raised nothing)."""
    um = (getattr(view, "modes", None) or {}).get("user-offline") or {}
    back = str(um.get("ts") or "")
    st = (view.role_state(slug) or {}) if hasattr(view, "role_state") else {}
    user_wait = st.get("state") == "waiting" and st.get("sub") in USER_WAITS
    if um.get("state") != "off" or um.get("by") != "user" or not back or not (q.get("asks") or user_wait):
        return None
    age = age_min(back)
    if age is None or not RETURN_GRACE_MIN <= age < RETURN_WINDOW_MIN or view.last_by.get(slug, "") >= back:
        return None
    from worker import RETURN_PROTOCOL
    return {"slug": slug, "condition": "asks-on-return", "key": f"return:{back}", "since": back,
            "detail": f"USER-ONLINE since {back}: " + RETURN_PROTOCOL}


def unraised_condition(view, slug: str, q: dict, role_status: str, between: bool | None,
                       ecosystem: str = "claude") -> dict | None:
    """`asks-unraised`: a role holding open asks, at a quiet boundary with no question open, while the maintainer is
    online. A role that records an ask (`queue --ask`) and then sleeps on a CI wait leaves the ask showing as needs-you
    with nothing to answer when the maintainer attaches (measured 2026-11-18: fts-core's merge ask for PR 230 behind a
    remote-ci wait), and only the maintainer's next return raised it. Keyed on the session and the asks, so a new ask
    re-raises and an ask raised and left unanswered is not raised over and over. Never for a headless role (Codex,
    Muse): its turns have no question tool, and its asks are answered from the Asks view's answer set."""
    if ecosystem in HEADLESS:
        return None
    asks = q.get("asks") or []
    if not asks or role_status not in ("idle", "waiting") or between is not True or view.user_offline() is not None:
        return None
    last = view.last_by.get(slug, "") or q.get("ts") or ""
    age = age_min(last)
    if age is None or age < ASKS_RAISE_MIN:
        return None
    import hashlib
    from worker import RETURN_PROTOCOL
    fp = hashlib.sha256("\n".join(asks).encode()).hexdigest()[:10]
    return {"slug": slug, "condition": "asks-unraised", "key": f"asks:{fp}", "since": last,
            "detail": f"ASKS TO RAISE: {len(asks)} open ask(s) and no question open for them while the maintainer is "
                      f"online. Keep the wait you recorded (its watcher stays armed; the question on screen is the "
                      f"ask, so record no user-auth wait over it): " + keep_wait_protocol(RETURN_PROTOCOL)
                      + " Then go back to your wait."}


def keep_wait_protocol(protocol: str) -> str:
    """The return protocol without its user-auth wait step: a role re-raising asks behind a CI wait keeps that wait."""
    return protocol.replace("record a user-auth wait (not over a job or CI wait still running: keep that one), then raise",
                            "then raise")


def parked_live(spec: ShoalSpec, role, cbusy: dict[str, str]) -> dict | None:
    """The `parked-live` condition: a role recorded as parked whose old session or watcher runs on this host."""
    if not role.parked or not is_local(role, spec):
        return None
    import park
    try:
        what = park.live_while_parked(spec, role, cbusy)
    except Exception:  # noqa: BLE001 - an unreadable harness never breaks a health run
        return None
    if not what:
        return None
    path = getattr(spec, "path", "") or "<spec>"
    return {"slug": role.slug, "condition": "parked-live", "key": f"parked:{role.parked.get('at', '')}", "since": iso(),
            "first_seen": True,
            "detail": f"recorded as parked since {role.parked.get('at', '?')}, but {what}. Parked means no session: end "
                      f"it (detach any client, then `shoal park --spec {path} --only {role.slug}` again), or bring the "
                      f"role back (end it, then `shoal unpark` in place of `park`)"}


def evaluate(spec: ShoalSpec, view, cbusy: dict[str, str]) -> list[dict]:
    """[{slug, condition, key, since, detail}] for every live condition instance."""
    from state import named_ended, read_wait, wait_discipline
    out = []
    cfg = health_cfg(spec)
    validity = float(cfg.get("validity_wake_min", 90))
    for role in spec.roles:
        if not role.session:  # parked or retired: no liveness conditions at all, only what contradicts a park
            found = parked_live(spec, role, cbusy)
            if found:
                out.append(found)
            continue
        if not is_local(role, spec):
            # another host watches it: its sidecar, wake files and session are there, so this host
            # would read every remote role as watcher-dead and page it (multi-host, docs/limitations.md)
            continue
        slug = role.slug
        q = view.current_queue(slug) or {}
        st = view.role_state(slug) or {}
        boundary = max(q.get("ts", ""), st.get("ts", ""))
        idle = view.is_idle(slug)
        role_status = st.get("state") or ("idle" if idle else "active")
        sub = st.get("sub", "")
        between = session_between_turns(role, cbusy, spec.dir)
        # unacked work
        for request in view.unacked_to(slug):
            out.append({"slug": slug, "condition": "unacked-work", "key": f"request:{request['id']}",
                        "since": request["ts"], "detail": f"operational request {request['id']} from "
                        f"{request['by']} needs a linked acknowledgment (msg --re {request['id']})",
                        "no_page": view.answered_unlinked(request)})
        for o in view.queue(slug):
            if o["ts"] < boundary:  # strictly older: a same-second offer cannot have been seen
                continue
            now_ok = o.get("now") and o["by"] in OFFER_WRITERS
            if idle or now_ok:
                out.append({"slug": slug, "condition": "unacked-work", "key": f"offer:{o['id']}", "since": o["ts"],
                            "detail": f"offer {o.get('item')} by {o['by']} not acknowledged"})
        wf = wake_path(spec.sid, slug)
        if os.path.exists(wf):
            ts = iso(datetime.datetime.fromtimestamp(os.path.getmtime(wf), datetime.timezone.utc))
            out.append({"slug": slug, "condition": "unacked-work", "key": f"wakefile:{ts}", "since": ts,
                        "detail": "health wake request not yet answered by a queue write"})
        # waits
        w = read_wait(spec.sid, slug) or {}
        target = w.get("target") or st.get("target", "")
        pending = None
        if role_status == "waiting" and sub not in USER_WAITS:
            pending, why = target_pending(target, slug, spec.sid, upstream=(sub == "upstream"))
            if pending is False:
                detail = f"wait target {target} no longer pending ({why})"
                if target.startswith("job:"):
                    import jobs as _jobs
                    sib = _jobs.running_siblings(spec.sid, slug, target[4:])
                    if sib:
                        detail += (f"; still running: {', '.join('job:' + x for x in sib)}. Act on the finished one, then "
                                   f"re-point your wait at one still running (`queue --wait local-ci --target job:{sib[0]}`)")
                out.append({"slug": slug, "condition": "wait-resolved", "key": f"target:{target}", "since": iso(),
                            "detail": detail, "first_seen": True, "between": between})
            # a research wait on a guessed `time:` that names the reservations it really waits on: resolved when they
            # end, though the time is still ahead (measured 2026-11-26: four runs read such a wait ok while the GPUs it
            # waited on stood free)
            ended, ewhy = named_ended(sub, target, st.get("holder") or w.get("holder") or "")
            if ended:
                out.append({"slug": slug, "condition": "wait-resolved", "key": f"resv:{','.join(ended)}",
                            "since": iso(), "first_seen": True, "between": between,
                            "detail": f"the reservation(s) your {sub} wait names ended ({ewhy}), ahead of {target}: "
                                      f"what you waited for may be free. Read `shoal pool status`, then reserve it, "
                                      f"or queue your own request behind the one now ahead and wait on "
                                      f"`--target resv:<its id>`"})
            # `upstream` waits resolve through their target (wait-resolved), not a periodic re-verify.
            # The ladder is keyed by the target, so re-declaring the same wait keeps escalating: keyed
            # by the boundary, every rewrite restarted it at step 1 and it never paged (measured
            # 2026-09-26: five wakes in a day on a wait whose PR had merged, no page).
            if validity_applies(sub, target, pending, wait_discipline(spec) is not None):
                a = age_min(boundary)
                if validity > 0 and a is not None and a >= validity:
                    seen = "" if not target else f": UNVERIFIABLE, {why}" if pending is None else f": {why}"
                    out.append({"slug": slug, "condition": "wait-validity",
                                "key": f"validity:{target}" if target else f"validity:{boundary}",
                                "since": boundary, "detail": f"waiting {a:.0f}m on {sub} ({target or 'no target'}{seen}); "
                                f"re-verify the wait is still valid", "between": between})
        # watcher
        # a detached (--wake direct) watcher outlives its session's worker and resumes the session when
        # work arrives: a retired worker is dormant, and waking it only to re-arm cost a cold turn
        # (2026-10-20: six in one night)
        alive, sc = watcher_alive(spec.sid, slug)
        dead = watcher_dead(alive, role_status, between)
        quiet = dormant = dead and watcher_dormant(spec, view, role, role_status)
        if dormant and role.session and health_cfg(spec).get("rearm", True):
            # a detached watcher costs no turn to re-arm, so a dormant role gets its watcher back too: without one, every
            # wake to it is a stop and resume (2026-11-25: a failed restart ended its watcher, and nothing re-armed it)
            from briefs import arming
            dormant = not is_detached_wake(arming(role, spec)[0])
        if dead and not dormant:
            since = sc.get("armed_utc") or boundary or iso()
            ex = sc.get("exit", "")
            if ex:
                since = max(since, ex.split(" ")[-1])
            out.append({"slug": slug, "condition": "watcher-dead", "key": f"pid:{sc.get('pid', 'none')}", "since": since,
                        "first_seen": True, "rearm_only": quiet,
                        "detail": f"ledger-watch not running ({'designed exit, no re-arm: ' + ex if ex else 'no exit verdict: killed or never armed'})"})
        from ledger_watch import current_deferral, current_hold
        hold = current_hold(sc, alive)
        if hold.get("attached"):
            # the watcher holds every new event for a person's client, by design: say so, once per hold, with what to exit
            held_min = age_min(hold["since"]) or 0.0
            out.append({"slug": slug, "condition": "wakes-held", "key": f"{hold['reason']}:{hold['since']}",
                        "since": hold["since"],
                        "detail": f"an interactive client ({hold['client']}) has held {hold['events']} wake(s) for "
                                  f"{held_min:.0f} min; detach it (exit the client) so the watcher can deliver"})
        qa = question_attached(spec, role, hold, view.user_offline() is not None) \
            or question_held(spec, view, role, hold, sc, view.user_offline() is not None)
        if qa:
            out.append(qa)
        wd = wakes_deferred(spec, role, current_deferral(sc, alive))
        if wd:
            out.append(wd)
        # wait discipline: expired rescans, and peers blocked on unscheduled items
        if (spec.features or {}).get("waitdiscipline"):
            ru = st.get("rescan_utc", "")
            from state import wait_proven
            # shoal re-proves the wait itself; the model is woken only when that fails (or once a day)
            ok, doubt = wait_proven(spec, view, slug, st, q, pending if st.get("target") == target else None) \
                if role_status == "waiting" and ru and parse(ru) is not None and parse(ru) < utcnow() else (True, "")
            if not ok:
                ask = " Re-raise your prompted ask (question tool / AskUserQuestion) or pivot to the next unblocked item." \
                    if sub in USER_WAITS else " Re-verify the blocker (is it still pending?), then write a fresh wait or pivot."
                out.append({"slug": slug, "condition": "wait-expired", "key": f"rescan:{ru}", "since": ru,
                            "detail": f"{sub} wait on '{str(st.get('holder', ''))[:80]}' passed its rescan {ru} unproven"
                                      f"{f' ({doubt})' if doubt else ''}.{ask}"})
            from ledger import item_key
            planned = {item_key(x) for x in [q.get("active") or ""] + list(q.get("next") or []) if x}
            import blockers as _blk
            for b in view.blocked_by(slug):
                item = (b["item"] or "").lower()
                # a wait on an item this role cannot take is the waiter's to fix (parked-work wakes it);
                # waking this role about it cannot help (measured 2026-10-08: three wakes in a minute)
                if item and _blk.takeable(spec, view, f"{slug}:{item}"):
                    continue
                if item and item_key(item) not in planned:
                    out.append({"slug": slug, "condition": "blocking-unscheduled", "key": f"block:{b['role']}:{item}",
                                "since": b["since"],
                                "detail": f"{b['role']} has waited on your {b['item']} since {b['since']}, and your queue "
                                          f"does not schedule it: schedule it (active/next) or pass it with a reason"})
        # parked work: asleep (idle or waiting) while a next item has no recorded blocker. Idle is
        # never woken by anything else, so without this a role can sit on a full queue forever
        # (measured 2026-09-27: one role idle with three next items for two hours; another
        # waiting upstream for #44 while #372 and #457 sat behind it unrecorded). Keyed by the items,
        # so re-declaring the same parked state keeps escalating.
        # a local-ci wait is exempt: the role's own machine-bound job (under a lease) usually holds the
        # resources its next items need; remote-ci, upstream, peer and maintainer waits leave it free
        # a freeze parks everything by design, so it is exempt while on
        free, stale_nb = parked_free(spec, view, role, q, role_status, sub)
        if free:
            why_stale = "".join(f"; {k} blocker stale ({stale_nb[k]})" for k in sorted(stale_nb))
            out.append({"slug": slug, "condition": "parked-work", "key": f"parked:{','.join(sorted(free))}",
                        "since": boundary or iso(), "first_seen": True,
                        "detail": f"{role_status} while next items have no current blocker ({', '.join(free)}"
                                  f"{why_stale}): "
                                  f"pop one (`queue --active <item>`) or record why each cannot start "
                                  f"(`queue --blocked ITEM=<role>:<repo#n>|ask:..|upstream:<target>|lease:<key>|order:<role>|"
                                  f"<its own run: job:<name>|gh-run:<owner/repo>:<id>|az-build:<id>|time:<ISO UTC>>|"
                                  f"hold:<why>`); a busy lease is a wait on `lease:<key>`, never idle"})
            # a blocker that cleared is news, unlike the rest of parked-work: nothing else wakes the role, and without
            # this a wake_off spec reaches the maintainer 3 h later for a look that needs only the role. The wake says to
            # look, not to start: cleared is not a go (measured 2026-11-06: a peer finished the blocking item, its mail saying
            # the maintainer had deferred the next one did not wake the role, and the role slept on behind a stale blocker)
            import blockers as _bl
            from ledger import item_key
            meta = q.get("next_blocked_meta") or {}
            news = _bl.cleared(stale_nb, q)
            delivered = (sc.get("delivered") or "").split(",")
            for x in free:
                k = item_key(x)
                if k in news:
                    b = (q.get("next_blocked") or {}).get(k, "")
                    # keyed by when the blocker was recorded too: `queue` refuses to record one that has cleared, so a
                    # new `since` means the role saw it pending again (a lease taken again, a build or run re-run under
                    # its id), and its clearing is news again; the same instance is woken once (REWAKE_CONDS)
                    out.append({"slug": slug, "condition": "blocker-resolved", "first_seen": True,
                                "key": f"cleared:{k}:{b}:{(meta.get(k) or {}).get('since', '')}", "blocker": b,
                                "covered": blocker_covered(b, target, role_status, sub, delivered),
                                "since": boundary or iso(),
                                "detail": f"{x}: its blocker {b[:120]} cleared ({news[k][:160]}). That is not by itself "
                                          f"a go: read your mail and the item's latest notes, then take it "
                                          f"(`queue --active {x}`) or record what holds it now"})
        # long holds (features.blockers): a hold re-recorded past hold_page_min is a question for the
        # maintainer, raised once per hold; deferred while offline like every page
        import blockers as _bl
        for k, b, first, age, n in _bl.long_holds(spec, q):
            out.append({"slug": slug, "condition": "hold-long", "key": f"hold:{k}:{first}", "since": first, "fp": f"hold:{k}",
                        "first_seen": True,  # the ladder runs from this sighting: wake now, page 240 min later
                        "detail": f"{k} held since {first} ({age / 60:.1f} h, re-recorded {n}x): {b[:120]}. "
                                  f"A hold this old is a question: record it as an ask (`queue --ask`) or name "
                                  f"a checkable blocker (`<role>:<repo#n>`, `upstream:<target>`, `order:<role>`); a hold still "
                                  f"standing 4 h after this wake pages the maintainer"})
        # a wait on a peer that is itself not moving (View.wait_chain): one page to the operator seat once both have stood
        # 30 min, keyed by the peer's state, so a new stall is news again (measured 2026-12-15 to 12-18: 118 role-hours
        # of waits on peers, 42 of them while the peer named was neither working nor running a job of its own)
        if role_status == "waiting":
            ch = view.wait_chain(slug, {r.slug for r in spec.roles if r.session and r.ecosystem == "claude" and any(
                v == "busy" and k.startswith(r.session) for k, v in cbusy.items())})
            if ch is not None:
                ps = ch["peer_state"]
                what = str(ps.get("holder") or ps.get("target") or ps.get("sub") or "")[:100]
                out.append({"slug": slug, "condition": "wait-chain", "key": f"chain:{ch['peer']}:{ps.get('id', '')}",
                            "since": ch["since"] or iso(), "moves": True,
                            "detail": f"waits on {ch['peer']} ({str((view.role_state(slug) or {}).get('holder') or '')[:80]}), "
                                      f"which is itself {ps.get('state')}" + (f" ({what})" if what else "")
                                      + f" since {ps.get('ts', '?')}: wake {ch['peer']} if its part is due, or tell "
                                      f"{slug} what it waits for now"})
        rc = return_condition(view, slug, q)
        if rc is not None:
            out.append(rc)
        else:
            ur = unraised_condition(view, slug, q, role_status, between, role.ecosystem)
            if ur is not None:
                out.append(ur)
        # bounded context: past its limit at a quiet boundary. In `page` mode the role marks that boundary itself
        # (restart-ready); in `auto` any quiet boundary counts, with no advise-then-refresh round trip (maintainer,
        # 2026-11-11): a role keeps its start doc current at every boundary, so it is handed over on the doc as it stands,
        # once that doc meets its contract (else it is woken to fix it: no blind handover). A handover deferral
        # (context.py `defer`) holds both while it lasts; this run records its end once its end resolves or a cap is
        # reached, and the handover follows at the first quiet boundary after, as without one
        import context as _ctx
        try:
            dfr = _ctx.deferral(spec, role)
        except Exception:  # noqa: BLE001 - an unreadable deferral is none: the handover is not held
            dfr = None
        if dfr is not None:
            out.append({"slug": slug, "condition": "handover-deferred", "key": f"deferral:{dfr.get('set', '')}",
                        "since": dfr.get("set") or iso(), "detail": _ctx.deferral_text(spec, role, dfr)})
        if role_status in ("idle", "waiting") and between:
            auto = _ctx.mode(spec, slug) == "auto"
            o = _ctx.over(spec, role) if (q.get("restart_ready") or auto) and dfr is None else None
            # the sleep handover (context.py `sleep_over`): a waiting role whose next wake will be cold is handed over
            # at the lower sleep limit, auto mode only, under its own key so its cost can be read apart
            slept = None
            if o is None and auto and dfr is None and role_status == "waiting":
                slept = _ctx.sleep_over(spec, role, view.role_state(slug))
                if slept is not None:
                    o = slept[:2]
            doc = None
            if o is not None and auto and not q.get("restart_ready"):
                import startdoc as _sd
                doc = _sd.check(role.doc) if role.doc else {"ok": False, "problems": ["no start doc in the spec"]}
            if slept is not None and doc is not None and not doc["ok"]:
                pass  # waking a sleeping role to fix its doc would cost the very cold wake the handover saves
            elif slept is not None:
                out.append({"slug": slug, "condition": "context-restart", "key": f"sleep:{role.session}",
                            "since": q.get("ts") or iso(), "first_seen": True, "over": list(o),
                            "detail": f"sleep handover: context {o[0]}k past its {o[1]}k sleep limit while waiting: "
                                      f"{slept[2]}; its next wake would rewrite the whole context, so it is handed to "
                                      f"a fresh session now"})
            elif o is not None and doc is not None and not doc["ok"]:
                out.append({"slug": slug, "condition": "context-doc", "key": f"session:{role.session}",
                            "since": q.get("ts") or iso(), "first_seen": True,
                            "detail": f"context {o[0]}k past its {o[1]}k limit, but the start doc fails its contract "
                                      f"({'; '.join(doc['problems'])[:160]}): fix {role.doc or 'it'} (`shoal doc-check`), "
                                      f"then end your turn; the handover follows at your next quiet boundary"})
            elif o is None and dfr is None and (q.get("restart_ready") or auto) and _mcp_wanted(view, role):
                # the role asked for an MCP server, which only a new session can load (mcp_servers.py)
                want = ", ".join(_mcp_wanted(view, role))
                if not q.get("restart_ready"):
                    import startdoc as _sd
                    doc = _sd.check(role.doc) if role.doc else {"ok": False, "problems": ["no start doc in the spec"]}
                if doc is not None and not doc["ok"]:
                    out.append({"slug": slug, "condition": "context-doc", "key": f"mcp:{role.session}",
                                "since": q.get("ts") or iso(), "first_seen": True,
                                "detail": f"you asked for the MCP server(s) {want}, which a restart loads, but the start doc "
                                          f"fails its contract ({'; '.join(doc['problems'])[:160]}): fix {role.doc or 'it'} "
                                          f"(`shoal doc-check`), then end your turn; the restart follows"})
                else:
                    out.append({"slug": slug, "condition": "context-restart", "key": f"mcp:{role.session}",
                                "since": q.get("ts") or iso(), "first_seen": True,
                                "detail": f"asked for the MCP server(s) {want}: restarted from its start doc to load them"})
            elif o is not None:
                out.append({"slug": slug, "condition": "context-restart", "key": f"session:{role.session}",
                            "since": q.get("ts") or iso(), "first_seen": True, "over": list(o),
                            "detail": f"context {o[0]}k past its {o[1]}k limit at a quiet boundary (nothing mid-flight): "
                                      f"`shoal restart --spec <spec> --only {slug}` hands it to a fresh session"})
            else:
                qh = quota_condition(spec, role, q, auto, view.user_offline() is not None)
                if qh is not None:
                    out.append(qh)
        # a turn the provider cut off at its usage limit leaves the status `active`, so the boundary above never sees it:
        # the fallback is asked here too, on every run until the role has moved or works again
        cut_off = None
        if role_status == "active" and between and limit_ended(role):
            cut_off = quota_condition(spec, role, q, __import__("context").mode(spec, slug) == "auto",
                                      view.user_offline() is not None)
            if cut_off is not None:
                out.append(cut_off)
        # continuation: a turn that ended while the status says active (architecture doc §3.2)
        cont = continuation_cfg(spec)
        if cut_off is not None:
            continue_done = True  # the move starts the new session on the item: no wake beside it
        elif cont is not None and role_status == "active" and between:
            last = view.last_by.get(slug, "")
            act = q.get("active") or "(no active item)"
            out.append({"slug": slug, "condition": "turn-ended-active", "key": f"stop:{last}", "since": iso(),
                        "first_seen": True,
                        "detail": f"CONTINUE {act}: your turn ended with status active and nothing running. Continue "
                                  f"the item now; if it cannot continue, write your real sleep status: `queue --wait "
                                  f"<sub> --holder .. --target ..` after arming the waiter (GPU work: a job unit under "
                                  f"the lease), `--active <next item>` to pivot, or `--idle`"})
            continue_done = True
        else:
            continue_done = False
        # stale active (the crash catcher; superseded by continuation when that is on)
        if role_status == "active" and between and not continue_done:
            last = view.last_by.get(slug, "")
            out.append({"slug": slug, "condition": "stale-active", "key": f"last:{last}", "since": last,
                        "detail": f"status active, last ledger write {last}, session between turns"})
    return out


def _mcp_wanted(view, role) -> list[str]:
    import mcp_servers
    try:
        return mcp_servers.pending(view, role)
    except Exception:  # noqa: BLE001 - an unreadable request holds nothing else up
        return []


# ---- capacity freed: a GPU wait hears of GPUs that free anywhere on the pool ------------------------------------

CAPACITY_EVENT_MAX_H = 12  # a freeing event older than this is dropped, whatever stands free


def pool_probes() -> dict[str, dict]:
    """{host: pool probe} for every pool host: this one read in process, ending no reservation (the pool's own sweep
    does that), the others' cached `pool probe`."""
    import pool_cli
    home = config.server()
    names = pool_cli.pool_names()
    out: dict[str, dict] = {}
    if home in names:
        try:
            out[home] = pool_cli.probe(expire=False)
        except Exception as exc:  # noqa: BLE001 - an unreadable host frees nothing
            out[home] = {"host": home, "error": str(exc)[:200]}
    others = [n for n in names if n != home]
    if others:
        out.update(pool_cli.gather(only=others))
    return out


def _gpu_need(rows: list[dict]) -> int:
    """The fewest GPUs any of a role's waiting pool requests asks for (1 when none says)."""
    import pool_reserve
    need = []
    for r in rows:
        try:
            need.append(sum(1 for i in pool_reserve.parse_resources(r.get("want") or "") if i["kind"] != "cpu"))
        except ValueError:
            continue
    return max(1, min(need)) if need else 1


def capacity_freed(spec: ShoalSpec, view, state: dict, probes: dict | None = None) -> list[dict]:
    """`capacity-freed`: a local role in a GPU wait (a research wait on a `resv:` target, on reservations its holder
    names, or with a pool request of its own still waiting) is woken once when GPU capacity frees on a pool host where
    it could use it: a device another role's reservation, a lease holder or a queued ticket held at this quorum's last
    run is free now, and enough devices stand free there for the role's need (its waiting request's GPU count, else
    one). Its wait target alone missed that (measured 2026-12-02: a role waiting on one reservation slept about 4 h
    beside a GPU another reservation freed, and a peer's plain mail saying so could not wake it).

    Each freeing event is a reading-to-reading change of one host's free devices (`pool_reserve.free_view`/`freed`),
    kept in the quorum state (`gpu_free`) while one of its devices stays free, so a wake held (usage limit, settle) is
    still due later and one taken back is not. A condition instance per role and event, so one event wakes each role
    at most once. Not for: an event older than the role's wait; a host where the role's own request waits (the pool
    grants it there in order); devices the role's own reservation, its `resv:` target or a reservation its holder
    names freed (`wait-resolved` covers those); a role whose named reservations are all its own and granted (its job holds
    its GPUs); a holder on a host this wait was already told of, by a later event (a lease holder cycling its devices
    tells a wait once, `gpu_free.told`). The pool is read only while some local role is in a research wait; with
    none, the readings are dropped, so a wait that starts later hears only of what frees after it."""
    from state import RESEARCH_SUBS, read_wait
    import pool_reserve
    cands: dict[str, dict] = {}
    for role in spec.roles:
        if not role.session or not is_local(role, spec):
            continue
        st = view.role_state(role.slug) or {}
        if st.get("state") != "waiting" or st.get("sub") not in RESEARCH_SUBS:
            continue
        w = read_wait(spec.sid, role.slug) or {}
        cands[role.slug] = {"sub": st.get("sub"), "target": str(w.get("target") or st.get("target") or ""),
                            "holder": str(st.get("holder") or w.get("holder") or ""),
                            "since": str(w.get("since_utc") or st.get("ts") or "")}
    if not cands:
        state.pop("gpu_free", None)
        return []
    probes = pool_probes() if probes is None else probes
    gf = state.setdefault("gpu_free", {})
    hosts, events = gf.setdefault("hosts", {}), gf.setdefault("events", [])
    views: dict[str, dict] = {}
    now = iso()
    for host, p in sorted(probes.items()):
        v = pool_reserve.free_view(p)
        if v is None:
            continue  # unread: its last reading stands, and nothing there is called free
        prev = hosts.get(host)
        if prev:
            f = pool_reserve.freed(prev, v)
            if f:
                # keyed by its devices too: two readings within a second (a test, a manual run) are two events
                events.append({"id": f"{host}@{now}:{','.join(sorted(f))}", "host": host, "ts": now, "freed": f})
        hosts[host] = views[host] = v
    for h in [h for h in hosts if h not in probes]:
        del hosts[h]

    def free_now(ev: dict) -> list[str]:
        v = views.get(ev["host"])
        return [u for u in ev["freed"] if v is not None and u in v["gpus"] and u not in v["busy"]]
    gf["events"] = events = [e for e in events if (age_min(e.get("ts", "")) or 0.0) < CAPACITY_EVENT_MAX_H * 60
                             and (e["host"] not in views or free_now(e))]
    rows = [dict(r, host=h) for h, p in probes.items() for r in ((p or {}).get("reservations") or [])
            if isinstance(r, dict) and r.get("alive", True)]
    vram = {h: {str(g["uuid"]): float(g.get("vram_total_mib") or 0) for g in (p or {}).get("gpus") or []
                if isinstance(g, dict) and g.get("uuid")} for h, p in probes.items()}
    told = gf.setdefault("told", {})
    for gone in [k for k in told if k not in cands]:
        del told[gone]
    out = []
    for slug, wt in sorted(cands.items()):
        owner = f"{spec.sid}/{slug}"
        mine = [r for r in rows if r.get("for") == owner and pool_reserve.state_of(r) == "waiting"]
        kind, _, ref = wt["target"].partition(":")
        covered = set(pool_reserve.named(wt["holder"])) | ({ref.strip()} if kind == "resv" else set())
        if not (mine or covered):
            continue  # a scheduled window, or a run of its own: no wait on GPUs
        held_own = {str(r.get("id")) for r in rows if r.get("for") == owner and pool_reserve.state_of(r) != "waiting"}
        if not mine and covered <= held_own:
            # every reservation it names is its own and granted: its job holds its GPUs and waits on none (measured
            # 2026-12-08: a role whose research job held both cards through its own reservation was woken three times
            # in 65 min for GPUs freeing on another host)
            continue
        # what this wait was already told of, by host and holder: a lease holder that takes and frees its devices in
        # short cycles makes a new event each time, and each woke a waiter that had let the first one pass (measured
        # 2026-12-08: one render job's leases). The event that told it keeps its own condition alive while it stands.
        tw = told.get(slug)
        if not tw or tw.get("since") != wt["since"]:
            tw = told[slug] = {"since": wt["since"], "who": {}}
        need = _gpu_need(mine)
        skip = {r["host"] for r in mine}
        # a request waiting on a host asks for a card like that host's: a smaller one elsewhere cannot serve it
        # (measured 2026-12-03: two roles waiting for a 32 GB card were woken over and over by 24 GB and 8 GB cards
        # freeing on another host)
        floor = min((m for h in skip for m in (vram.get(h) or {}).values() if m), default=0.0)

        def fits(h: str, u: str) -> bool:
            return not floor or (vram.get(h) or {}).get(u, 0.0) >= floor
        for ev in events:
            v = views.get(ev["host"])
            if v is None or ev["ts"] < wt["since"] or ev["host"] in skip:
                continue
            ended = {}
            for u in free_now(ev):
                if not fits(ev["host"], u):
                    continue
                x = ev["freed"][u]
                if x.get("for") == owner or (x.get("resv") and x["resv"] in covered):
                    continue
                what = f"reservation {x['resv']} ({x.get('for')})" if x.get("resv") else f"lease holder {x.get('who')}"
                if tw["who"].get(f"{ev['host']}|{what}", ev["id"]) != ev["id"]:
                    continue  # this wait was told of this holder on this host already
                ended[what] = ended.get(what, 0) + 1
            nfree = sum(1 for u in v["gpus"] if u not in v["busy"] and fits(ev["host"], u))
            if not ended or nfree < need:
                continue
            h = ev["host"]
            for w in ended:
                tw["who"].setdefault(f"{h}|{w}", ev["id"])
            move = (f"; your waiting request {', '.join(r['id'] for r in mine)} on {', '.join(sorted(skip))} can then "
                    f"be cancelled (`shoal pool release <id> --host <host>`)") if mine else ""
            out.append({"slug": slug, "condition": "capacity-freed", "key": f"free:{ev['id']}", "since": ev["ts"],
                        "first_seen": True,
                        "detail": f"GPU capacity freed on {h} at {ev['ts']}: "
                                  + "; ".join(f"{n} device(s) of {w} ended" for w, n in sorted(ended.items()))
                                  + f". {nfree} of {len(v['gpus'])} GPU(s) there are free now (you need {need}). Your "
                                  f"{wt['sub']} wait on {wt['target'] or 'its target'} still stands, and another role "
                                  f"may take these first: read `shoal pool status`, then reserve them if they fit "
                                  f"(`shoal pool reserve --host {h} --resources gpus:{need} --for {owner} --until "
                                  f"job:<name>`) and re-point your wait{move}, or keep your wait"})
    return out


GRANT_IDLE_MIN = 4       # minutes after the grant in which a launcher starts and loads its model unremarked
GRANT_IDLE_JOB_MIN = 10  # the same while the role waits on a job, which may still be preparing on the CPU
GRANT_IDLE_GAP_MIN = 2   # two idle readings at least this far apart: one reading can fall between two loads


def grant_idle(spec: ShoalSpec, view, state: dict, probes: dict | None = None) -> list[dict]:
    """`grant-idle`: a pool reservation of a sleeping local role was granted, and every GPU it holds has been idle in
    every reading since. A grant wakes a role only when its wait names that request (`wait-resolved`); one that waits on
    something else, or whose launcher died, slept on while the cards stood reserved and unused (measured 2026-12-19: two
    32 GB cards, 6 minutes, with a line behind them).

    Once per reservation, and only before its first use: a card seen busy once ends the watch of that reservation
    (`grant_idle.used`), since a card that falls idle later is the GPU watch's matter. A device without a measured
    utilization is never read as idle (`gpu_watch.gpu_idle`), and an unread host changes nothing."""
    import pool_reserve
    from gpu_watch import gpu_busy, gpu_idle
    from state import read_wait
    cands = {}
    for role in spec.roles:
        if not role.session or not is_local(role, spec):
            continue
        st = view.role_state(role.slug) or {}
        if st.get("state") != "waiting" and not view.is_idle(role.slug):
            continue  # at work: its turn may be about to start the load
        w = read_wait(spec.sid, role.slug) or {}
        cands[f"{spec.sid}/{role.slug}"] = (role.slug, str(w.get("target") or st.get("target") or "")
                                            if st.get("state") == "waiting" else "")
    if not cands:
        return []  # the marks stand: a role that wakes and sleeps again is not told of the same grant twice
    probes = pool_probes() if probes is None else probes
    marks = state.setdefault("grant_idle", {})
    now, live, out = iso(), set(), []
    unread = False
    for host, p in sorted(probes.items()):
        if (p or {}).get("error") or not isinstance((p or {}).get("gpus"), list):
            unread = True
            continue
        gpus = {str(g.get("uuid")): g for g in p["gpus"] if isinstance(g, dict)}
        for r in p.get("reservations") or []:
            if not isinstance(r, dict) or not r.get("alive", True) or pool_reserve.state_of(r) != "held":
                continue
            rid, devs = str(r.get("id")), [str(d.get("uuid")) for d in r.get("devices") or [] if isinstance(d, dict)]
            granted = age_min(str(r.get("granted_utc") or ""))
            if not devs or granted is None or not str(r.get("for") or "").startswith(spec.sid + "/"):
                continue
            live.add(rid)
            # first read long after the grant (every role was at work, or shoal was just updated): what happened before
            # is unknown, so nothing is said of it
            m = marks.setdefault(rid, {} if granted <= GRANT_IDLE_JOB_MIN else {"used": now})
            if m.get("used"):
                continue
            if any(gpu_busy(gpus.get(u) or {}) for u in devs):
                marks[rid] = {"used": now}
                continue
            if not all(gpu_idle(gpus.get(u) or {}) for u in devs):
                continue  # unmeasured
            m.setdefault("idle_since", now)
            slug, target = cands.get(str(r["for"]), ("", ""))
            if not slug or target == f"resv:{rid}":  # its own wait tells it of the grant
                continue
            least = GRANT_IDLE_JOB_MIN if target.startswith("job:") else GRANT_IDLE_MIN
            if granted < least or (age_min(m["idle_since"]) or 0.0) < GRANT_IDLE_GAP_MIN:
                continue
            behind = [str(q.get("for") or "?") for q in p.get("reservations") or [] if isinstance(q, dict)
                      and q.get("alive", True) and pool_reserve.state_of(q) == "waiting"]
            out.append({"slug": slug, "condition": "grant-idle", "key": f"grant:{rid}", "since": str(r["granted_utc"]),
                        "first_seen": True,
                        "detail": f"your reservation {rid} on {host} was granted at {r['granted_utc']} and its {len(devs)} "
                                  f"GPU(s) have done nothing in the {granted:.0f} min since"
                                  + (f"; waiting behind it: {', '.join(dict.fromkeys(behind))}" if behind else "")
                                  + f". Your {'wait on ' + target if target else 'sleep status'} does not cover it: start "
                                  f"the load, or give the cards back (`shoal pool release {rid} --host {host}`)"})
    if not unread:
        for gone in [k for k in marks if k not in live]:
            del marks[gone]
    return out


def rearm_watcher(spec: ShoalSpec, role, state: dict, dry_run: bool = False) -> str:
    """Re-arm a dead DETACHED ledger-watch from the quorum, with no model turn: Claude `--wake direct`,
    opencode `send:` and muse/codex `exec:` watchers run setsid-detached, so shoal can start one as well as
    the role can (features.health.rearm, default on). Returns what it did, or "" when the role's watcher is
    not detached (an in-session `exit` watcher needs its role woken) or was re-armed within
    REARM_RETRY_MIN (a watcher that will not stay up is a wake, then a page)."""
    if not health_cfg(spec).get("rearm", True) or role is None or not role.session:
        return ""
    from briefs import arming
    wake = arming(role, spec)[0]
    rearmed = state.setdefault("rearmed", {})
    if not is_detached_wake(wake) or (age_min(rearmed.get(role.slug, "")) or 1e9) < REARM_RETRY_MIN:
        return ""
    wake = wake.replace("<your-session-id>", role.session)
    argv = shlex.split(config.cli()) + ["ledger-watch", "--shoal", spec.sid, "--slug", role.slug, "--wake", wake,
                                        "--session", role.session, "--interval", "120"]
    if dry_run:
        return f"re-arm by the quorum ({wake.split(':')[0]}; no wake) (dry-run)"
    try:
        from backends import spawn_detached
        import exec_harness
        os.makedirs(state_dir(spec.sid), exist_ok=True)
        log = open(os.path.join(state_dir(spec.sid), f"ledger-watch-{role.slug}.log"), "a")
        if exec_harness.is_exec(role.ecosystem):
            h = exec_harness.module_for(role.ecosystem)
            wenv = h.turn_env(role.account or None, role.session) if role.ecosystem in ("google", "codex") else h.turn_env()
            wenv = config.tool_env(wenv)
        else:
            wenv = accounts.cli_env(role.ecosystem, role.account or None, base=_ENV,
                                    allow_update=False, allow_api=True, tool_env=False)
        # its own scope: the quorum is a oneshot unit, and KillMode=control-group ends every process left
        # in its cgroup when it exits (measured 2026-10-20: a re-armed watcher died before its first tick)
        try:
            spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                           cwd=spec.dir or None, env=wenv)
        finally:
            log.close()
    except OSError as exc:
        return f"FAILED re-arm ({exc})"
    rearmed[role.slug] = iso()
    return f"re-armed by the quorum ({wake.split(':')[0]}; no wake)"


def is_local_any(spec: ShoalSpec) -> bool:
    """True when at least one role of the shoal runs on this host (its transcripts are here)."""
    return any(is_local(r, spec) for r in spec.roles)


def claude_installed_version() -> str:
    """The installed Claude Code version (`claude --version`), '' when unknown."""
    from backends import fake_sessions, tool_which
    if fake_sessions() is not None:
        return config.env("FAKE_CLAUDE_VERSION")
    b = tool_which("claude")
    if not b:
        return ""
    try:
        out = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20, env=_ENV).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else ""


def claude_roster() -> dict:
    """{job id: {pid, cliVersion, ...}} from the background service's roster: the version each worker RUNS (a job's
    state.json `cliVersion` updates only at its next turn). SHOAL_FAKE_ROSTER (tests)."""
    raw = config.env("FAKE_ROSTER")
    if raw:
        return json.loads(raw)
    from backends import claude_bases
    out: dict = {}
    for b in claude_bases():  # each account runs its own background service; job ids are unique across them
        try:
            d = json.load(open(os.path.join(b, "daemon", "roster.json")))
        except (OSError, ValueError):
            continue
        # the service nests its workers under `workers` ({proto, supervisorPid, updatedAt, workers: {job: ...}}, seen
        # 2026-11-15; reading the top level found no job, so stale-worker upkeep matched nothing); a flat map still reads
        w = d.get("workers") if isinstance(d, dict) and isinstance(d.get("workers"), dict) else d
        if isinstance(w, dict):
            for k, v in w.items():
                if isinstance(v, dict):
                    out.setdefault(k, v)
    return out


def stale_worker_upkeep(spec: ShoalSpec, acts: list, dry_run: bool = False, state: dict | None = None) -> None:
    """Respawn this host's idle Claude role workers that run an older Claude Code than the installed one (no turn:
    `claude respawn` brings a new worker on the same conversation, idle at its prompt). An old worker's own updater
    keeps reinstalling the current version, and every reinstall restarts the background service and drops every
    attached client (measured 2026-10-22: 124 restarts in a day, driven by three workers on 2.1.292 and 2.1.304). A
    busy stale worker is reported, not touched (features.health.stale_upkeep, default on)."""
    if not health_cfg(spec).get("stale_upkeep", True):
        return
    want = claude_installed_version()
    roster = claude_roster()
    if not want or not roster:
        return
    from backends import claude_find, fake_sessions, get as get_backend, in_flight
    be = get_backend("claude")
    rows = list((fake_sessions() or {}).get("claude") or []) if fake_sessions() is not None else be._agents(True)
    for role in spec.roles:
        if role.ecosystem != "claude" or not role.session or not is_local(role, spec):
            continue
        e = claude_find(rows, role.session)
        job = str((e or {}).get("id") or "")
        have = str((roster.get(job) or {}).get("cliVersion") or "")
        if not job or not have or have == want or not (e or {}).get("pid"):
            continue
        st = claude_job_state(e)
        fl = in_flight(st)
        idle = claude_liveness(e) == "idle" and not (fl.get("tasks") or fl.get("kinds"))
        if not idle:
            seen = (state if state is not None else {}).setdefault("stale_reported", {})
            if seen.get(job) != have:  # once per worker and version, not every run
                seen[job] = have
                acts.append((role.slug, "stale worker", f"runs Claude {have}, installed {want}; busy, so left as it "
                                                        f"is (relaunch it at a quiet moment)"))
            continue
        acts.append((role.slug, "stale worker", f"runs Claude {have}, installed {want}: "
                                                + be.respawn(job, dry_run) + " (no turn)"))


def limit_ended(role) -> bool:
    """Whether the role's last exec turn (Codex, Muse, Google) ended on its provider's usage limit."""
    if role is None or not role.session or role.ecosystem not in ("codex", "muse", "google"):
        return False
    try:
        from backends import get as get_backend
        return bool(get_backend(role.ecosystem).quota_paused(role.session))
    except Exception:  # noqa: BLE001 - no record of the turn: not known to have ended so
        return False


def quota_condition(spec: ShoalSpec, role, q: dict, auto: bool, offline: bool = False) -> dict | None:
    """`[accounts] quota_handoff`: the quota-handoff condition for a local role at a quiet boundary, or None. The role is
    handed over as a context restart is: in `auto` context mode at any quiet boundary once its start doc meets its
    contract, else only when it marked itself restart-ready. The target is `accounts.quota_pick` over the balancing pool
    (its own provider only when `[accounts] pin` names it or the role carries a provider pin: accounts.pin_of), never a
    provider this host will not run or a Claude account that has not trusted the shoal's folder. A move between providers
    for a role with a model set comes first (`fallback_pick`)."""
    import accounts
    if role is None or not role.session or not accounts.quota_handoff_on() or not is_local(role, spec):
        return None
    if not (q.get("restart_ready") or auto):
        return None
    import quota_fallback
    model = effort = ""
    try:
        fb = fallback_pick(role, offline, sid=spec.sid)
        # a role with a set changes provider only as a fallback: for share it moves among its provider's accounts
        pick = (fb["provider"], fb["account"], fb["why"], fb["kind"]) if fb else \
            balance_pick(spec, role, bool(accounts.pin_of(role)) or role.slug in quota_fallback.sets())
    except Exception:  # noqa: BLE001 - no usage cache or specs: the role stays
        return None
    if pick is None:
        return None
    if fb:
        model, effort = fb["model"], fb["effort"]
    p, acct, why, kind = pick
    import park
    new_eco = p if p != role.ecosystem else ""
    if new_eco and park._ecosystem_refusal(new_eco):
        return None
    if p == "claude":
        from backends import claude_untrusted
        if claude_untrusted(acct, spec.dir):
            return None
    if not q.get("restart_ready") and role.doc:
        import startdoc as _sd
        if not _sd.check(role.doc)["ok"]:
            return None  # no blind handover: the role's own boundary (context-doc) gets its doc fixed first
    extra = park.move_args(role, new_eco, acct, model, effort)[0]
    return {"slug": role.slug, "condition": "quota-handoff", "key": f"session:{role.session}:{p}/{acct}",
            "since": q.get("ts") or iso(), "first_seen": True, "extra": extra, "kind": kind,
            "from": f"{role.ecosystem}/{role.account or ''}",
            "detail": f"{accounts.name(role.ecosystem, role.account)} -> {accounts.name(p, acct)}: {why}"}


# This run's balancing inputs (`balance_observe`, once per run before the conditions): the load every pick of the run
# reads, and the health state the persistence, cooldown and return records live in. Empty outside a run: a pick then
# skips the persistence check (tests call the conditions directly).
_BALANCE: dict = {}


def balance_observe(state: dict) -> str:
    """Once per run, with `[accounts] quota_handoff` or `rebalance` on: read the load (accounts.balance_load: spend per
    account) for every pick this run, and record since when each account has been over its share by the margin
    (state["balance_over"]), which a share move needs for `share_hold_min`. Says what it found."""
    _BALANCE.clear()
    if not (accounts.quota_handoff_on() or accounts.rebalance_on()):
        state.pop("balance_over", None)
        return ""
    specs = accounts.live_specs()
    load, counts, per, unit = accounts.balance_load(specs)
    prev = state.get("balance_over") or {}
    over = {f"{p}/{a}": prev.get(f"{p}/{a}") or iso() for p, a in accounts.over_accounts(load)}
    state["balance_over"] = over
    _BALANCE.update(load=load, counts=counts, per=per, unit=unit, state=state)
    try:
        fallback_observe(state, specs)
    except Exception:  # noqa: BLE001 - no readings: no role changes provider this run
        _BALANCE.pop("specs", None)
    return (f"{', '.join(f'{k} since {v}' for k, v in sorted(over.items()))} over its share" if over else "")


def fallback_outlook(provider: str, extra: float = 0.0, *, model: str = "") -> dict:
    """quota_fallback.outlook for this run: measured since a role last moved onto or off the provider."""
    import quota_fallback as qf
    kw = {"model": model} if model and accounts.quota_bucket(provider, model) else {}
    return qf.outlook(provider, since=qf.changed_at(provider, _BALANCE.get("specs") or []), extra=extra, **kw)


def fallback_observe(state: dict, specs: list) -> None:
    """Once per run: since when each provider (or provider/group when a provider has quota groups) some role can
    fall back from has been short (state["fallback_short"]), which a fallback needs for quota_fallback.HOLD_MIN."""
    import quota_fallback as qf
    _BALANCE["specs"] = specs
    prev, now_short = state.get("fallback_short") or {}, {}
    watch: dict[str, tuple[str, str]] = {}
    mine = qf.sets()
    for slug, es in mine.items():
        for e in es[:-1]:
            p, m = e["provider"], e.get("model") or ""
            if p != "opencode":
                watch.setdefault(qf.group_key(p, m), (p, m))
        from_provs = {e["provider"] for e in es[:-1]}
        for s in specs:
            for r in s.roles:
                if r.slug == slug and r.session and r.ecosystem in from_provs and r.ecosystem != "opencode":
                    watch.setdefault(qf.group_key(r.ecosystem, r.model or ""), (r.ecosystem, r.model or ""))
    if qf.default_set():  # a role with no set may fall back too, offline under extreme pressure
        for s in specs:
            for r in s.roles:
                if r.session and r.ecosystem != "opencode":
                    watch.setdefault(qf.group_key(r.ecosystem, r.model or ""), (r.ecosystem, r.model or ""))
    for key, (p, m) in watch.items():
        if fallback_outlook(p, model=m)["short"]:
            now_short[key] = prev.get(key) or iso()
    state["fallback_short"] = now_short


def fallback_pick(role, offline: bool, *, sid: str = "") -> dict | None:
    """quota_fallback.pick with this run's inputs; None outside a run (no record of how long a provider was short)."""
    import quota_fallback as qf
    if "specs" not in _BALANCE or _BALANCE.get("off"):
        return None
    short, counts = _BALANCE["state"].get("fallback_short") or {}, _BALANCE["counts"]
    home_entry = (qf.sets().get(role.slug) or [{}])[0]
    home, home_model = home_entry.get("provider"), home_entry.get("model") or ""
    extra = 0.0
    if home and home not in (role.ecosystem, "opencode"):  # away: what it would add to its home's burn, as a role there now
        n = sum(v for (p, _a), v in counts.items() if p == home)
        extra = fallback_outlook(home, model=home_model)["high"] / max(n, 1)
    short_rate = 0.0
    try:
        short_rate = qf.role_short_rate(role, time.time(), None, counts=counts,
                                        per=_BALANCE.get("per"), load=_BALANCE.get("load"), sid=sid)
    except Exception:  # noqa: BLE001 - missing snapshot leaves only the target's own burn
        pass
    reasons: list[str] = []
    got = qf.pick(role, offline, fallback_outlook, lambda k: (age_min(short[k]) or 0.0) if short.get(k) else -1.0,
                  role_burn=extra, role_short_rate=short_rate, reasons=reasons)
    if got is None and reasons:
        _BALANCE.setdefault("fallback_reasons", {})[role.slug] = reasons
    return got


def balance_pick(spec: ShoalSpec, role, pinned: bool) -> tuple[str, str, str, str] | None:
    """(provider, account, why, kind) from accounts.balance_pick for this role, kind "limit" (off an account near a
    limit) or "share"; None to stay. The same pick for the quota handoff and the rebalanced context restart."""
    if _BALANCE.get("off"):
        return None
    if _BALANCE:
        load, counts, per, unit, st = (_BALANCE[k] for k in ("load", "counts", "per", "unit", "state"))
        since = (st.get("balance_over") or {}).get(f"{role.ecosystem}/{role.account or ''}")
        over_for = (age_min(since) or 0.0) if since else 0.0
        lr = (st.get("quota_left") or {}).get(role.slug) or {}
        left = tuple(lr["from"].split("/", 1)) if lr.get("from") and \
            (age_min(lr.get("at", "")) or 1e9) < accounts.RETURN_H * 60 else None
    else:
        load, counts, per, unit = accounts.balance_load()
        over_for, left = None, None
    pick = accounts.balance_pick(role.ecosystem, role.account, load, pinned, slug=role.slug,
                                 weight=per.get((spec.sid, role.slug), 1.0 if unit == "roles" else 0.0),
                                 counts=counts, unit=unit, left=left, over_for_min=over_for,
                                 model=getattr(role, "model", "") or "")
    if pick is None:
        return None
    return (*pick, "limit" if " is near its limit (" in pick[2] or " is signed out (" in pick[2] else "share")


def balance_hold(kind: str, slug: str, state: dict, quota_done: bool) -> str:
    """Why a balancing move of `kind` is held this run ("" when it is not): one quota move per quorum run; a share move
    also waits out the role's `quota_cooldown_min` since its last move and this host's settle (accounts.SETTLE_MIN since
    any shoal's share move here), so the specs and readings catch up. A move off an account near its limit waits for
    neither."""
    if quota_done:
        return "another role moved this run"
    if kind != "share":
        return ""
    since = age_min((state.get("quota_moved") or {}).get(slug, ""))
    if since is not None and since < accounts.quota_cooldown_min():
        return f"moved {since:.0f} min ago (cooldown {accounts.quota_cooldown_min():g})"
    settle = age_min(accounts.last_share_move())
    if settle is not None and settle < accounts.SETTLE_MIN:
        return f"a role on this host moved for share {settle:.0f} min ago (settle {accounts.SETTLE_MIN:g})"
    return ""


def balance_moved(state: dict, slug: str, kind: str, src: str, what: str) -> None:
    """Record a balancing move: the role's cooldown and the account it left (for the return margin), and for a share
    move this host's settle."""
    state.setdefault("quota_moved", {})[slug] = iso()
    state.setdefault("quota_left", {})[slug] = {"from": src, "at": iso()}
    if kind == "share":
        accounts.note_share_move(iso(), what)


def restart_account(role, extra) -> tuple[str, str]:
    """(provider, account) the new session of a restart of `role` with `extra` starts on: `--set-ecosystem` clears the
    account and `--set-account` names one, as `shoal restart` applies them."""
    eco = next((x.split(":", 1)[1] for x in extra or () if x.startswith(f"--set-ecosystem={role.slug}:")), "")
    named = next((x.split(":", 1)[1] for x in extra or () if x.startswith(f"--set-account={role.slug}:")), None)
    if eco and eco != role.ecosystem:
        acct = named or ""
    else:
        eco, acct = role.ecosystem, (role.account or "") if named is None else named
    return eco, "" if acct in (eco, "default") else acct


def signin_retarget(spec: ShoalSpec, role, extra: tuple[str, ...]) -> tuple[tuple[str, ...], str]:
    """(`extra`, what it did): a restart's arguments with its new session moved off an account known to be signed out
    onto another of the same provider (accounts.signout_pick), and the line that says why; `extra` as it was and ""
    when that account is not known to be signed out, no other account is better, or the other is a Claude account
    that does not trust the shoal's folder. Measured 2026-12-01: an automatic relaunch of a role whose session had died
    started it on an account whose login could not be renewed, which its usage reading did not show."""
    eco, acct = restart_account(role, extra)
    try:
        pick = accounts.signout_pick(eco, acct, **({"model": role.model} if getattr(role, "model", "") else {}))
    except Exception:  # noqa: BLE001 - no readings or settings: the restart keeps its account
        return extra, ""
    if pick is None:
        return extra, ""
    to, why = pick
    if eco == "claude":
        from backends import claude_untrusted
        if claude_untrusted(to, spec.dir):
            return extra, ""
    pre = f"--set-account={role.slug}:"
    return (tuple(x for x in extra if not x.startswith(pre)) + (f"{pre}{to or eco}",),
            f"account {accounts.name(eco, acct)} -> {accounts.name(eco, to)} ({why})")


def signout_hold(spec: ShoalSpec, role, extra: tuple[str, ...], state: dict, dry_run: bool = False) -> str:
    """"" when a restart of `role` with `extra` may go ahead; else the action line of a restart held because the account
    it would start on is known to be signed out and no other account of its provider could take it (signin_retarget
    found none): no session can start there, and a launch that dies at start reads as a dead role again, so the quorum
    would relaunch it into the same wall every few minutes (2026-12-13: three silent relaunches of a lead overnight).
    The operator is paged once per account and reason (`state["signout_paged"]`); the role restarts on the first run
    after a sign-in."""
    eco, acct = restart_account(role, extra)
    why = accounts.signed_out(eco, acct)
    if not why:
        return ""
    key = f"{eco}/{acct}|{why}"
    paged = state.setdefault("signout_paged", {})
    line = (f"restart held: account {accounts.name(eco, acct)} is signed out ({why}) and no other {eco} account can take "
            f"it; sign in with `{accounts.signin_remedy(eco, acct)}` on {config.server()}")
    if paged.get(role.slug) == key:
        return line
    if not dry_run:
        paged[role.slug] = key
    return line + "; " + page_user(spec, f"{role.slug}: {line}", state, dry_run)


SAME_LIMIT_S = 3600.0  # a token refresh can write the same sign-in's limit some seconds off; a new login moves it by days


def user_away(spec: ShoalSpec) -> bool:
    from ledger import Ledger, View
    return View(Ledger(spec.sid, root=spec.ledger_dir), spec).user_offline() is not None


def login_at_page(spec: ShoalSpec, eco: str, acct: str, spec_path: str = "") -> tuple[str, bool]:
    """(what a sign-in limit page says of the login it started, whether one was started) under `[accounts]
    login_at_page`: its link and how to finish it, or why there is none."""
    import account_login
    try:
        return account_login.how(eco, acct, account_login.start(eco, acct, spec.sid, spec_path)), True
    except account_login.LoginRunning:
        return "A login for it is already running: its link was sent when it started", False
    except Exception as exc:  # noqa: BLE001 - the page goes out with the command to run by hand
        return f"Starting its login failed ({str(exc)[:160] or exc.__class__.__name__})", False


def signin_limit_pages(spec: ShoalSpec, state: dict, dry_run: bool = False, spec_path: str = "") -> list[str]:
    """Page the operator once when a Claude account on this host comes within each of accounts.SIGNIN_WARN_DAYS of its
    sign-in limit (accounts.signin_limit), with the command that signs it in again. One record per host
    (`signin_limit_paged.json` beside the sign-in record), so every shoal's quorum on the host pages it once; a new
    login (a new limit) starts over. Returns what it paged.

    Under `[accounts] login_at_page` the first page of a limit also starts the account's login (account_login.start),
    once per account and limit, and carries its link, with the command that makes a fresh one. Not while the maintainer
    is offline: the page waits for the return, and the link would be dead by then; the next page starts it instead."""
    out = []
    folder = os.path.dirname(accounts.signin_path())
    config.guard_write(os.path.join(folder, "signin_limit_paged.json"))
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        lock = open(os.path.join(folder, "signin_limit_paged.lock"), "w")
    except OSError:
        return out
    with lock:  # a login takes a while to print its link: another shoal's quorum must not page the same limit meanwhile
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return out
        return _signin_limit_pages(spec, state, dry_run, spec_path)


def _signin_limit_pages(spec: ShoalSpec, state: dict, dry_run: bool, spec_path: str) -> list[str]:
    import time
    out = []
    try:
        names = accounts.watch_accounts(extra_providers=[r.ecosystem for r in spec.roles if is_local(r, spec)])
    except Exception:  # noqa: BLE001 - no account settings: nothing to watch
        return out
    path = os.path.join(os.path.dirname(accounts.signin_path()), "signin_limit_paged.json")
    try:
        with open(path) as fh:
            doc = json.load(fh)
        doc = doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        doc = {}

    def save() -> bool:
        try:
            with open(path + ".tmp", "w") as fh:
                json.dump(doc, fh)
            os.replace(path + ".tmp", path)
            return True
        except OSError:
            return False
    now, changed = time.time(), False
    for eco, acct in names:
        lim = accounts.signin_limit(eco, acct)
        if lim is None or lim <= now:
            continue  # none kept, or already passed: signed out, which the restart hold pages
        k = f"{eco}/{acct}"
        rec = doc.get(k) if isinstance(doc.get(k), dict) else {}
        if abs(float(rec.get("limit") or 0) - lim) > SAME_LIMIT_S:
            rec = {"limit": lim, "sent": []}
        doc[k] = rec
        due = [d for d in accounts.SIGNIN_WARN_DAYS if lim - now <= d * 86400 and d not in rec["sent"]]
        if not due:
            continue
        text = (f"account {accounts.name(eco, acct)} on {config.server()}: {accounts.signin_limit_text(lim, now)}; "
                f"after it every session on it dies at start. ")
        by_hand = f"`{accounts.signin_remedy(eco, acct)}`"
        fresh = f"`shoal accounts login --account {accounts.name(eco, acct)}`"
        said, started = "", False
        if accounts.login_at_page_on() and not dry_run and not rec.get("login") and not user_away(spec):
            rec["login"] = iso()
            if save():  # on the record first: a run that dies here never starts a second one
                said, started = login_at_page(spec, eco, acct, spec_path)
        if started:  # whole: a link cut short is no link
            # the link carries one-time sign-in state: the channels hear only that it waits in the ledger
            out.append(page_user(spec, f"{text}{said}; or by hand: {by_hand}", state, dry_run, limit=4000,
                                 outside=f"{text}A sign-in link is in your messages in {spec.sid}; a fresh one: {fresh}, "
                                         f"or by hand: {by_hand}"))
        else:
            out.append(page_user(spec, f"{text}Sign in again before then, there: {fresh} (it mails you the link), or {by_hand}"
                                 + (f". {said}" if said else ""), state, dry_run))
        rec["sent"] = sorted(set(rec["sent"]) | set(due))
        changed = True
    if changed and not dry_run:
        save()
    return out


def signin_watch_pages(spec: ShoalSpec, state: dict, dry_run: bool = False, spec_path: str = "") -> list[str]:
    """Provider-neutral sign-in watch: page the operator seat first (escalating to the maintainer if unanswered)
    as soon as any watched account on this host is signed out or its refresh failed (`accounts.signin_failure`).
    Includes the exact login command and when the sign-in was made so any fixed lifetime shows itself. Deduped
    per host in `signin_paged.json` beside `signin.json`, clearing once the account signs in again."""
    out = []
    folder = os.path.dirname(accounts.signin_path())
    config.guard_write(os.path.join(folder, "signin_paged.json"))
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        lock = open(os.path.join(folder, "signin_paged.lock"), "w")
    except OSError:
        return out
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return out
        return _signin_watch_pages(spec, state, dry_run, spec_path)


def _signin_watch_pages(spec: ShoalSpec, state: dict, dry_run: bool, spec_path: str) -> list[str]:
    import account_login
    out = []
    try:
        names = accounts.watch_accounts(extra_providers=[r.ecosystem for r in spec.roles if is_local(r, spec)])
    except Exception:  # noqa: BLE001 - no account settings: nothing to watch
        return out
    path = os.path.join(os.path.dirname(accounts.signin_path()), "signin_paged.json")
    try:
        with open(path) as fh:
            doc = json.load(fh)
        doc = doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        doc = {}

    def save() -> bool:
        try:
            with open(path + ".tmp", "w") as fh:
                json.dump(doc, fh)
            os.replace(path + ".tmp", path)
            return True
        except OSError:
            return False

    changed = False
    for eco, acct in names:
        k = f"{eco}/{acct}"
        fail = accounts.signin_failure(eco, acct)
        if not fail:
            if k in doc:
                del doc[k]
                changed = True
            continue
        since = accounts.signin_since(eco, acct)
        kind = str(fail.get("kind") or "signed_out")
        base_ep = f"{since:.0f}" if since else f"fail:{int(float(fail.get('at') or 0))}"
        episode = f"{base_ep}:refresh_failed" if kind == "refresh_failed" else base_ep
        prev = doc.get(k) if isinstance(doc.get(k), dict) else {}
        if prev.get("episode") == episode:
            continue
        age = accounts.signin_age_text(eco, acct)
        who = f"account {accounts.name(eco, acct)} on {config.server()}"
        why = f"{fail.get('why') or 'sign-in failed'} ({fail.get('source') or '?'})"
        remedy = f"`{accounts.signin_remedy(eco, acct)}`"
        if eco in account_login.LOGIN_ARGV:
            cmd = f"`{account_login.command(eco, acct)}` (or by hand: {remedy})"
        else:
            cmd = remedy
        if kind == "refresh_failed":
            text = f"{who}: refresh failed: {why}" + (f"; {age}" if age else "") + f". Re-authenticate if needed: {cmd}"
        else:
            text = f"{who}: signed out: {why}" + (f"; {age}" if age else "") + f". Sign in again: {cmd}"
        out.append(page_operator(spec, text, state, dry_run, ladder=f"signin|{eco}|{acct}"))
        doc[k] = {"episode": episode, "paged": iso()}
        changed = True
    if changed and not dry_run:
        save()
    return out


def rebalance(spec: ShoalSpec, role) -> tuple[str, ...]:
    """`[accounts] rebalance`: (the restart argument, what it does, kind, the account left) to start this role's
    automatic restart on the account `balance_pick` moves it to within its provider (the quota handoff's pick: one
    rule, so neither undoes the other), or () to keep its account: the setting off, another host's role, no move due, a
    share move held (`balance_hold`: this host's settle; the restart itself is no extra session, so the role's cooldown
    does not hold it), or a Claude account that does not trust the shoal's folder (the restart would stop the old
    session, then fail to start the new one). A role recorded on an account known to be signed out starts on a working
    account of its provider whether or not the setting is on (`signin_retarget`): no session there can start
    (2026-12-01)."""
    if role is None or not is_local(role, spec):
        return ()
    extra, said = signin_retarget(spec, role, ())
    if said:
        return extra[0], said, "limit", f"{role.ecosystem}/{role.account or ''}"
    if not accounts.rebalance_on():
        return ()
    try:
        pick = balance_pick(spec, role, True)
    except Exception:  # noqa: BLE001 - no usage cache or settings: the account stays
        return ()
    if pick is None or pick[0] != role.ecosystem or pick[1] == (role.account or ""):
        return ()
    _p, acct, why, kind = pick
    if balance_hold(kind, "", {}, False):
        return ()
    if role.ecosystem == "claude":
        from backends import claude_untrusted
        if claude_untrusted(acct, spec.dir):
            return ()
    return (f"--set-account={role.slug}:{acct or role.ecosystem}",
            f"account {accounts.name(role.ecosystem, role.account)} -> {accounts.name(role.ecosystem, acct)} "
            f"([accounts] rebalance: {why})", kind, f"{role.ecosystem}/{role.account or ''}")


# A restart that fails stays due: the role keeps a record of it (restart_record) and the quorum tries again after a
# backoff that grows with each failure in a row, paging once after RESTART_FAIL_PAGE of them with the error. Measured
# 2026-11-25: a context restart failed on a `claude` binary an update had removed, nothing tried again, and the role
# reached twice its limit an hour later; a handoff stopped its role's session, then failed on the same, and left the role
# with no session at all.
RESTART_FAIL_PAGE = 3
RESTART_BACKOFF_MIN = (5, 10, 20, 30)  # after the 1st, 2nd, 3rd, 4th and later failures in a row
ALREADY_RUNNING = "a restart of "  # the lock's refusal: another restart is under way, not a failure


def restart_record_path(sid: str, slug: str) -> str:
    return os.path.join(state_dir(sid), f"context-restart-{slug}.json")


def restart_record(sid: str, slug: str) -> dict:
    """The role's last restart attempt ({} when none is on record): {session (the one it replaces), state (launched |
    failed), at, extra (its restart arguments), fails (in a row), first (the first of them), error, retry_at, log,
    log_off, paged}."""
    try:
        d = json.load(open(restart_record_path(sid, slug)))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_restart_record(sid: str, slug: str, rec: dict | None) -> None:
    p = restart_record_path(sid, slug)
    if not rec:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    os.makedirs(state_dir(sid), exist_ok=True)
    with open(p + ".tmp", "w") as fh:
        json.dump(rec, fh, indent=1)
    os.replace(p + ".tmp", p)


def restart_backoff_min(fails: int) -> float:
    return float(RESTART_BACKOFF_MIN[min(max(fails, 1), len(RESTART_BACKOFF_MIN)) - 1])


def note_restart_failure(spec: ShoalSpec, role, error: str, extra: tuple[str, ...] = ()) -> dict:
    """Count one failed restart of `role` in its record (a new count when the record was another session's) and set when
    the quorum may try again. Returns the record."""
    rec = restart_record(spec.sid, role.slug)
    if rec.get("session") != role.session:
        rec = {}
    fails = int(rec.get("fails") or 0) + 1
    rec.update(session=role.session, state="failed", at=iso(), fails=fails, first=rec.get("first") or iso(),
               error=short_line(error, 240), extra=list(extra or rec.get("extra") or []),
               retry_at=iso(utcnow() + datetime.timedelta(minutes=restart_backoff_min(fails))))
    save_restart_record(spec.sid, role.slug, rec)
    bad = accounts.signed_out_line(error)
    if bad:  # the launch says its account cannot sign in: kept, so the next try and every pick go elsewhere
        accounts.note_signin(*restart_account(role, tuple(rec["extra"])), False, bad, "restart")
    return rec


def restart_lock_held(sid: str, slug: str) -> bool:
    """True while a restart of the role runs (it holds the role's restart lock)."""
    p = os.path.join(state_dir(sid), f"context-restart-{slug}.lock")
    if not os.path.exists(p):
        return False
    with open(p, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


def log_failure(path: str, offset: int) -> str:
    """The line that says why a detached restart failed, from its log after `offset`: its last line that says a sign-in
    is gone (accounts.signed_out_line), else its last FAIL line, else its last."""
    try:
        with open(path, errors="replace") as fh:
            fh.seek(max(0, int(offset or 0)))
            lines = [x.strip() for x in fh.read().splitlines() if x.strip()]
    except (OSError, ValueError):
        return "its log is unreadable"
    fail = [x for x in lines if "FAIL" in x or "Error" in x or "REFUSED" in x]
    # a session that could not sign in says so on a line of its own ("Login reached its time limit · Please run /login")
    login = [x for x in lines if accounts.signed_out_line(x)]
    return (login or fail or lines or ["it ended with nothing in its log"])[-1]


def restart_harnesses(role, extra: tuple[str, ...]) -> list[str]:
    """The harness CLIs a restart of `role` runs: its own provider's (Claude's stop lists and stops jobs) and the new
    one's (`--set-ecosystem`)."""
    from doctor import ECOSYSTEM_TOOLS
    new = next((x.split(":", 1)[1] for x in extra if x.startswith(f"--set-ecosystem={role.slug}:")), "")
    tools = [ECOSYSTEM_TOOLS.get(role.ecosystem, "")] if role.ecosystem == "claude" else []
    return [t for t in dict.fromkeys(tools + [ECOSYSTEM_TOOLS.get(new or role.ecosystem, "")]) if t]


def context_restart(spec: ShoalSpec, spec_path: str, role, dry_run: bool = False, extra: tuple[str, ...] = ()) -> str:
    """features.health.context_restart `auto`: hand a restart-ready role to a fresh session. The old Claude
    session is stopped first and its detached watcher ended (neither wakes it), so nothing delivers to it
    afterwards; then `restart --only` launches the new one, detached from this run (it verifies the new
    loop for minutes, and the quorum holds a lock). `extra`: more restart arguments (`shoal handoff`'s model and
    provider). Every harness CLI it needs must resolve before anything stops (waiting out an update, bounded), and a
    failure at any step is recorded (`note_restart_failure`) so the quorum tries again: a role it stopped and could
    not relaunch is relaunched from its start doc at the next try."""
    if role is None or not spec_path:
        return "FAILED (no role or spec path)"
    argv = shlex.split(config.cli()) + ["restart", "--spec", spec_path, "--only", role.slug, *extra]
    if role.session:
        argv.append(f"--replacing={role.session}")  # a role parked before the detached restart runs stays parked
    if dry_run:
        return "would restart (dry-run): " + " ".join(argv[argv.index("--spec"):])
    log = os.path.join(state_dir(spec.sid), f"context-restart-{role.slug}.log")
    guard = None
    ended = ""  # the detached watcher this ended, which a failure re-arms
    stopped = ""
    try:
        os.makedirs(state_dir(spec.sid), exist_ok=True)
        # one restart of a role at a time: the spec records the new session only when it ends, so a double click, or the
        # quorum and `handoff` together, would launch two. The detached restart inherits this descriptor, so the lock
        # lasts as long as it does and goes when it exits, however it exits.
        guard = open(os.path.join(state_dir(spec.sid), f"context-restart-{role.slug}.lock"), "a")
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return f"FAILED ({ALREADY_RUNNING}{role.slug} is already running; its log: {log})"
        import backends
        for tool in restart_harnesses(role, extra):
            backends.harness_exe(tool)  # before anything stops: a CLI mid-update is waited for, a missing one refuses
        alive, sc = watcher_alive(spec.sid, role.slug)
        if alive and is_detached_wake(str(sc.get("wake", ""))):
            os.kill(int(sc["pid"]), 15)  # a detached watcher: ending it wakes nobody
            ended = "detached"
        if role.ecosystem == "claude" and role.session:
            # every job on the conversation, watched so a respawned worker is stopped again: a copy left behind would hold
            # the role beside the new session
            import park
            stopped = "a stop was under way when it failed"  # a stop that raises may have stopped the jobs already
            try:
                stopped = park.stop_session(role)
            except OSError:
                # past this point the old session may be stopped already, so leaving now could leave the role with
                # none (measured 2026-11-25: a handoff's stop went through, then its check of the stop failed on a
                # `claude` an update had removed). Once more, after the CLI is back (bounded): a stop is idempotent
                for tool in restart_harnesses(role, extra):
                    backends.harness_exe(tool)
                stopped = park.stop_session(role)
            if "STILL LIVE" in stopped:
                # the watcher ended above would leave a live session with nobody to wake it (measured 2026-11-18:
                # it-architect, re-armed by hand): re-arm it now, as the quorum does a dead one
                rearmed = rearm_watcher(spec, role, {}, dry_run) if ended else ""
                __import__("context").note_restart(spec, role, f"FAILED ({stopped})")
                note_restart_failure(spec, role, stopped, extra)
                return f"FAILED ({stopped}; nothing restarted" + (f"; watcher: {rearmed}" if rearmed else "") + ")"
        offset = os.path.getsize(log) if os.path.exists(log) else 0
        from backends import spawn_detached
        # its own scope, like a re-armed watcher: the quorum's oneshot unit would end it with its cgroup
        spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=open(log, "a"), stderr=subprocess.STDOUT,
                       cwd=spec.dir or None, env=_ENV, pass_fds=(guard.fileno(),))
        out = f"restarting on a fresh session (log {log})"
        rec = restart_record(spec.sid, role.slug)
        if rec.get("session") != role.session:
            rec = {}
        rec.update(session=role.session, state="launched", at=iso(), extra=list(extra), log=log, log_off=offset)
        save_restart_record(spec.sid, role.slug, rec)
    except (OSError, ValueError) as exc:
        out = f"FAILED ({exc})"
        rec = note_restart_failure(spec, role, str(exc), extra)
        if stopped:
            # the old session is stopped (or may be): the role has no session until a restart takes. Say so where the
            # caller reads it; the quorum relaunches it from its start doc at the next try
            out += (f"; its old session was stopped first ({short_line(stopped, 60)}), so it may have none running: the quorum "
                    f"relaunches it from its start doc from {rec['retry_at'][11:16]}Z, or run `shoal restart --spec "
                    f"<spec> --only {role.slug}`")
        elif ended:
            rearmed = rearm_watcher(spec, role, {}, dry_run)
            if rearmed:
                out += f"; watcher: {rearmed}"
    finally:
        if guard is not None:
            guard.close()  # this process's copy: the restart's keeps the lock
    __import__("context").note_restart(spec, role, out)
    return out


def restart_gate(spec: ShoalSpec, role) -> str:
    """Why a restart of `role` must wait this run ("" when it may go): one launched and still running, or one that failed
    and waits out its backoff (restart_record)."""
    if role is None:
        return ""
    rec = restart_record(spec.sid, role.slug)
    if not rec or rec.get("session") != role.session:
        return ""
    if rec.get("state") == "launched" and restart_lock_held(spec.sid, role.slug):
        return f"its restart launched at {rec.get('at', '?')} is still running"
    if rec.get("state") == "failed":
        when = parse(rec.get("retry_at", ""))
        if when is not None and when > utcnow():
            return (f"its restart failed {rec.get('fails', 1)}x in a row (last: {short_line(rec.get('error', ''), 120)}); "
                    f"next try from {rec['retry_at'][11:16]}Z")
    return ""


def restart_failed(spec: ShoalSpec, role, ch: str, c: dict, n_before: int, state: dict, dry_run: bool = False) -> str:
    """What a failed restart adds to its action line: the count in a row, the next try, and the page once the count
    reaches RESTART_FAIL_PAGE. A stand-in restart that wrote no record gets one here."""
    if ALREADY_RUNNING in ch:
        return ""  # another restart holds the lock: not a failure of this one
    rec = restart_record(spec.sid, role.slug)
    if rec.get("session") != role.session or int(rec.get("fails") or 0) <= n_before or rec.get("state") != "failed":
        rec = note_restart_failure(spec, role, ch[len("FAILED"):].strip(" ()") or ch, tuple(c.get("extra") or ()))
    return f" (failure {rec['fails']} in a row; next try from {rec['retry_at'][11:16]}Z)" + \
        restart_page(spec, role, rec, c.get("detail", ""), state, dry_run)


def restart_page(spec: ShoalSpec, role, rec: dict, detail: str, state: dict, dry_run: bool = False) -> str:
    """The page once a role's restart has failed RESTART_FAIL_PAGE times in a row ("" before that, and after it was sent)."""
    n = int(rec.get("fails") or 0)
    if n < RESTART_FAIL_PAGE or rec.get("paged"):
        return ""
    text = (f"{role.slug}: its restart has failed {n} times in a row since {rec.get('first', '?')}; last error: "
            f"{rec.get('error', '?')}. The quorum keeps trying every {restart_backoff_min(n):g} min"
            + (f" ({detail})" if detail else "") + f". Restart log: {rec.get('log') or 'none (it failed before launch)'}")
    out = "; " + page_operator(spec, text, state, dry_run, ladder=f"restart|{role.slug}")
    if not dry_run:
        rec["paged"] = iso()
        save_restart_record(spec.sid, role.slug, rec)
    return out


def restart_retries(spec: ShoalSpec, spec_path: str, conds: list[dict], cbusy: dict[str, str], state: dict, acts: list,
                    dry_run: bool = False) -> list[dict]:
    """Follow every local role's last restart (restart_record) and return the `restart-retry` conditions due this run.
    A record whose session the spec no longer names is done (the restart took, or the role was parked or moved on). A
    launched restart that ended with the spec still naming the old session failed: counted, with the line its log ends
    on. A failed one is retried by the role's own restarting condition when one is raised; else, for a Claude role whose
    session is not running (a stop that went through, or a listing that failed), by `restart-retry`, so a role the
    failure left with no session is relaunched from its start doc. A session listed as running is left to its own
    conditions: it is not cut off mid-turn."""
    out = []
    fresh = None
    for role in spec.roles:
        if not is_local(role, spec):
            continue
        rec = restart_record(spec.sid, role.slug)
        if not rec:
            continue
        if rec.get("state") == "launched" and rec.get("session") == role.session and \
                not restart_lock_held(spec.sid, role.slug):
            # the restart may have recorded its session after this run loaded the spec: read it again before judging
            if fresh is None:
                try:
                    fresh = ShoalSpec.load(spec_path) if spec_path else spec
                except (OSError, ValueError):
                    fresh = spec
            now = fresh.role(role.slug)
            if now is None or now.session != rec.get("session"):
                role = now or role
            elif not dry_run:
                rec = note_restart_failure(spec, role, "the detached restart ended without recording a new session: "
                                           + log_failure(rec.get("log", ""), rec.get("log_off", 0)),
                                           tuple(rec.get("extra") or ()))
                acts.append((role.slug, "restart", f"FAILED: {rec['error']} (failure {rec['fails']} in a row; next try "
                                                   f"from {rec['retry_at'][11:16]}Z)"
                             + restart_page(spec, role, rec, "", state, dry_run)))
        if not role.session or role.session != rec.get("session"):
            if not dry_run:
                if int(rec.get("fails") or 0) and role.session:
                    acts.append((role.slug, "restart", f"recovered: session {role.session[:8]} replaced "
                                                       f"{str(rec.get('session', ''))[:8]} after {rec['fails']} failed "
                                                       f"attempt(s)"))
                save_restart_record(spec.sid, role.slug, None)
            continue
        if rec.get("state") != "failed":
            continue
        if any(c["slug"] == role.slug and c["condition"] in RESTARTING for c in conds):
            continue
        if role.ecosystem != "claude" or any(k.startswith(role.session[:8]) for k in cbusy):
            continue  # its session runs: its own conditions restart it at a quiet boundary, gated by the backoff
        out.append({"slug": role.slug, "condition": "restart-retry", "key": f"session:{role.session}",
                    "since": rec.get("first") or iso(), "extra": list(rec.get("extra") or []), "between": None,
                    "detail": f"its restart failed {rec.get('fails', 1)}x in a row (last: "
                              f"{short_line(rec.get('error', ''), 120)}) and its session is not running"})
    return out


def harness_checks(spec: ShoalSpec) -> list[dict]:
    """`harness-missing`: a harness CLI this host's roles need that resolves nowhere (`config.harness_missing`), one
    condition per CLI, keyed by the CLI. None under SHOAL_FAKE_SESSIONS: a test host need not have any harness CLI."""
    from doctor import ECOSYSTEM_TOOLS
    from backends import fake_sessions
    if fake_sessions() is not None:
        return []
    tools = sorted({ECOSYSTEM_TOOLS[r.ecosystem] for r in spec.roles
                    if r.session and is_local(r, spec) and r.ecosystem in ECOSYSTEM_TOOLS and r.ecosystem != "opencode"})
    out = []
    for t in tools:
        why = config.harness_missing(t)
        if why:
            out.append({"slug": t, "condition": "harness-missing", "key": f"tool:{t}", "since": iso(), "first_seen": True,
                        "detail": f"{why}: no {t} session on this host can start, stop or be woken directly. An update "
                                  f"takes a minute or so; reinstall it (`shoal doctor` says where it was looked for)"})
    return out


def claude_daemon_checks(spec: ShoalSpec) -> list[dict]:
    """`claude-daemon`: a Claude account this shoal's roles use on this host whose daemon or sessions a closing Herdr
    terminal would end (`claude_daemon.conditions`)."""
    from backends import fake_sessions
    if fake_sessions() is not None:
        return []
    import claude_daemon
    used = {r.account or "" for r in spec.roles if r.ecosystem == "claude" and r.session and is_local(r, spec)}
    return [{"slug": f"host:{config.server()}", "condition": "claude-daemon", "key": c["key"], "since": iso(),
             "first_seen": True, "detail": c["detail"]} for c in claude_daemon.conditions(used)]


def google_daemon_checks(spec: ShoalSpec) -> list[dict]:
    """`google-daemon`: note (never a page) when a shoal runs local Google roles on this host and the Antigravity
    remote-control daemon is stopped (headless turns still work without it)."""
    from backends import fake_sessions
    if fake_sessions() is not None or not config.google_remote_control():
        return []
    used = sorted({r.account or "" for r in spec.roles if r.ecosystem == "google" and r.session and is_local(r, spec)})
    if not used:
        return []
    import accounts
    import agy_harness
    out = []
    for a in used:
        st = agy_harness.daemon_status(a)
        if not st["running"]:
            name = accounts.name("google", a)
            out.append({"slug": f"host:{config.server()}", "condition": "google-daemon", "key": f"google-daemon:{name}",
                        "since": iso(), "first_seen": True,
                        "detail": f"Google Antigravity remote-control daemon ({name}) is {st['summary']}; "
                                  "headless turns still work"})
    return out


def multi_host(spec: ShoalSpec) -> bool:
    """True when the shoal's roles span more than one host. A shoal that names its home but runs every
    role there (the usual case) is single-host: it neither beats nor judges, so it writes no ledger noise."""
    return len({host_of(r, spec) for r in spec.roles}) > 1


def stuck_checkout(path: str, fetch: bool = True) -> tuple[str, str]:
    """(state, detail) for a shared checkout that cannot take its upstream, else ('', ''): an operation left in
    progress, a local file differing from one upstream changed (what stops a rebase), or commits on both sides.
    Behind alone is not stuck: an idle host's checkout just has not pulled. A path that is not a checkout on this host
    is not judged."""
    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True, timeout=60, env=_ENV)
    try:
        if git("rev-parse", "--is-inside-work-tree").returncode:
            return "", ""
        if fetch:
            git("fetch", "-q")  # a failed fetch judges the last known upstream
        counts = git("rev-list", "--left-right", "--count", "HEAD...@{upstream}")
        if counts.returncode:
            return "", ""
        ahead, behind = (int(x) for x in counts.stdout.split())
        gitdir = git("rev-parse", "--absolute-git-dir").stdout.strip()
        for mark in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD"):
            if os.path.exists(os.path.join(gitdir, mark)):
                return "in-progress", f"a git operation ({mark}) was left in progress"
        changed = set(git("diff", "--name-only", "HEAD...@{upstream}").stdout.splitlines())
        local = set(git("ls-files", "-m", "-o", "--exclude-standard").stdout.splitlines())
        blocked = [p for p in sorted(changed & local)
                   if git("hash-object", "--", p).stdout != git("rev-parse", f"@{{upstream}}:{p}").stdout]
        if blocked:
            return "blocked", f"{len(blocked)} local file(s) differ from what upstream changed, such as {blocked[0]}"
        if ahead and behind:
            return "diverged", f"{ahead} ahead and {behind} behind its upstream"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # an unreadable checkout never stops the quorum
    return "", ""


HISTORY_KEEP_H = 24  # how long a finding of ledger_history.check stays a condition, so that its page can be answered


def history_checks(spec: ShoalSpec, state: dict, dry_run: bool = False) -> list[dict]:
    """What the ledger's history holds since this clone's last look that no append can do (ledger_history.py), told once.
    Home only: every clone sees the same branch."""
    if not is_home(spec):
        return []
    import ledger_history
    got = ledger_history.check(spec.ledger_dir, spec.sid, keep=not dry_run)
    rows = [r for r in state.get("ledger_history") or [] if (age_min(r["since"]) or 0.0) < HISTORY_KEEP_H * 60]
    rows += [{"key": f"{f['kind']}:{got['new'][:12]}", "since": iso(), "note": not f["weighty"], "detail": f["text"]}
             for f in ledger_history.describe(spec.sid, got)]
    if rows or state.get("ledger_history"):
        state["ledger_history"] = rows
    return [{"slug": f"host:{config.server()}", "condition": "ledger-history", "first_seen": True, **r} for r in rows]


def watched_checkouts(spec: ShoalSpec, dry_run: bool = False) -> list[dict]:
    """features.health.watch_checkouts: shared checkouts this host's quorum watches. List them on one spec per host,
    or each quorum pages about the same checkout. Off when unset."""
    out = []
    for raw in health_cfg(spec).get("watch_checkouts") or []:
        path = os.path.expanduser(str(raw))
        kind, detail = stuck_checkout(path, fetch=not dry_run)
        if kind:
            out.append({"slug": f"host:{config.server()}", "condition": "checkout-stuck", "key": f"{kind}:{path}",
                        "since": iso(), "first_seen": True,
                        "detail": f"{path}: {detail}. Sessions route around a stuck checkout, so it only gets worse: "
                                  f"resolve it, keeping every session's work"})
    return out


def orphaned_leases(spec: ShoalSpec, lease: dict | None = None) -> list[dict]:
    """features.health.watch_leases: a lease on this host its provider marks `orphan` (the holder's owner is gone, such as
    an abandoned CI build whose container still holds the lock). The provider's own reaper should free it within minutes,
    so one that outlives `lease-orphan`'s ladder since the owner ended is the reaper failing: a page. Turn it on in one
    spec per host, or each quorum pages about the same lease. `lease`: the provider's status (tests)."""
    if not health_cfg(spec).get("watch_leases"):
        return []
    if lease is None:
        import resource_usage
        lease = resource_usage.lease_observation(config.lease_cmd())
    import pool
    out: dict[str, dict] = {}
    for row in lease.get("leases") or []:
        o = row.get("orphan") if isinstance(row, dict) and row.get("held") else None
        if not isinstance(o, dict):
            continue
        key = f"{row.get('holder') or 'unattributed'}:{row.get('pid')}"
        if key in out:
            out[key]["keys"].append(str(row.get("key")))
            continue
        t = pool._epoch(o.get("since")) if o.get("since") else None
        since = iso(datetime.datetime.fromtimestamp(t, datetime.timezone.utc)) if t is not None else iso()
        out[key] = {"slug": f"host:{config.server()}", "condition": "lease-orphan", "key": key, "since": since,
                    "first_seen": t is None, "keys": [str(row.get("key"))], "orphan": o, "holder": row.get("holder")}
    for c in out.values():
        o = c.pop("orphan")
        c["detail"] = (f"lease {','.join(c.pop('keys'))} is held by {c.pop('holder')}, whose owner is gone "
                       f"({o.get('reason') or 'no reason given'}; {o.get('action') or 'no action recorded'}). Everything "
                       f"queued behind it waits: the provider's reaper did not free it, so free it by hand")
    return list(out.values())


def throttled_jobs(spec: ShoalSpec, found: list | None = None) -> list[dict]:
    """`job-throttled`: a job of this shoal running on this host whose cgroup is throttled (jobs.throttled_jobs), one
    instance per job run (its unit and start), counted from when health first saw it so. `found`: (meta, pressure)
    pairs (tests)."""
    if found is None:
        import jobs as _jobs
        try:
            found = _jobs.throttled_jobs(spec.sid)
        except Exception:  # noqa: BLE001 - an unreadable job never breaks a health run
            found = []
    import jobs as _jobs
    out = []
    for m, pr in found:
        out.append({"slug": str(m.get("slug") or "?"), "condition": "job-throttled",
                    "key": f"{m.get('unit')}@{m.get('started_utc') or '?'}", "since": iso(), "first_seen": True,
                    "detail": f"job {m.get('name') or m.get('unit')} ({m.get('unit')}) reads active but is throttled: "
                              f"{_jobs.pressure_text(pr)}. Stop a job sharing its slice, or raise the slice's ceiling "
                              f"([jobs] slice_memory_high in the host config)"})
    return out


def speaks_for_host(spec: ShoalSpec) -> bool:
    """Whether this shoal reports what concerns the host and no role of it: the first live shoal, by id, with a session
    running here, so that several shoals on one host do not each page the same thing."""
    import priority
    for sid in sorted({r["sid"] for r in priority.known_roles()} | {spec.sid}):
        try:
            s = spec if sid == spec.sid else ShoalSpec.load(find_spec(sid))
            if any(r.session and is_local(r, s) for r in s.roles):
                return sid == spec.sid
        except Exception:  # noqa: BLE001 - an unreadable spec speaks for nobody
            continue
    return False


HOST_MEMORY_WINDOW_MIN = 60  # how far back the sampler's events are reported: health may have been stalled with the host
SAMPLER_SILENT_MIN = 5


def host_memory_checks(spec: ShoalSpec, directory: str = "", now: float | None = None) -> list[dict]:
    """`host-memory` and `session-memory`: what `resources watch` recorded about this host in the last hour
    (host_memory.events), one instance per event, and a sampler that wrote today or yesterday and has stopped."""
    import host_memory
    directory = directory or os.path.join(config.data_root(), "_resources")
    now, host = time.time() if now is None else now, config.server()
    evs = host_memory.events(directory, host, now - HOST_MEMORY_WINDOW_MIN * 60)
    age = host_memory.last_record_age(directory, host, now)
    if (not evs and (age is None or age < SAMPLER_SILENT_MIN * 60)) or not speaks_for_host(spec):
        return []
    def at(t): return iso(datetime.datetime.fromtimestamp(t, datetime.timezone.utc))
    out = [{"slug": f"host:{host}", "key": f"{e['kind']}:{e.get('unit') or ''}:{e['ts']}", "since": at(float(e["ts"])),
            "condition": "session-memory" if e["kind"].startswith(("session-", "outside")) else "host-memory",
            "detail": f"{at(float(e['ts']))} {host_memory.event_text(e)}",
            "owner": (e.get("top") or {}).get("owner", "") if e["kind"] in ("session-oom", "outside") else ""} for e in evs]
    if age is not None and age >= SAMPLER_SILENT_MIN * 60:
        out.append({"slug": f"host:{host}", "condition": "host-memory", "key": f"silent:{at(now - age)}",
                    "since": at(now - age),
                    "detail": f"the resource sampler has written nothing for {round(age / 60)} min, so neither the jobs "
                              f"guard nor the memory watch runs here: `systemctl --user status shoal-resources`"})
    return out


def host_beats(spec: ShoalSpec, led, state: dict, dry_run: bool = False) -> list[dict]:
    """Multi-host liveness of whole hosts. Every host with a live local role writes a `host-beat` system
    event at most every `host_beat_min` (its quorum is alive); home raises `host-silent` for another host
    whose last beat is older than `host_silent_min`. A host that never beat is not judged (no false page
    when the feature arrives under a running shoal). A single-host shoal does neither."""
    if not multi_host(spec):
        return []
    cfg = health_cfg(spec)
    beat_min = float(cfg.get("host_beat_min", HOST_BEAT_MIN))
    silent_min = float(cfg.get("host_silent_min", HOST_SILENT_MIN))
    me = config.server()
    if any(r.session and is_local(r, spec) for r in spec.roles):
        last = state.get("host_beat", "")
        if not dry_run and (not last or (age_min(last) or 0.0) >= beat_min):
            try:
                import standby
                led.append("shoal", "system", kind="host-beat", host=me, instance=host_instance(), **beat_spend(spec),
                           **standby.beat())
                state["host_beat"] = iso()
            except Exception as exc:  # noqa: BLE001 - a beat must never stop the quorum
                print(f"{iso()} health: host-beat write failed: {exc}")
    out = name_clash(spec, led, silent_min) + standby_late(led)
    if not is_home(spec):
        return out
    beats: dict[str, str] = {}
    for e in led.events():
        if e.get("type") == "system" and e.get("kind") == "host-beat" and e.get("host"):
            beats[e["host"]] = max(beats.get(e["host"], ""), e.get("ts", ""))
    for h in sorted({host_of(r, spec) for r in spec.roles if r.session} - {"", me}):
        ts = beats.get(h)
        a = age_min(ts) if ts else None
        if a is not None and a >= silent_min and maintenance_window(led, h) is None:
            roles_there = ", ".join(r.slug for r in spec.roles if r.session and host_of(r, spec) == h)
            out.append({"slug": f"host:{h}", "condition": "host-silent", "key": f"beat:{ts}", "since": ts,
                        "detail": f"host {h} has not beaten since {ts} ({a:.0f} min): its roles ({roles_there}) have "
                                  f"no health quorum and nothing on {me} can wake them. Asleep or offline is fine; "
                                  f"otherwise check its timers (`ssh {h} systemctl --user list-timers 'shoal-*'`)"})
    return out


def standby_late(led) -> list[dict]:
    """A standby operator seat (standby.py) that stands in for a seat on THIS host and has stopped looking: its host
    still beats, and the beat carries an old check. Found here because nobody is woken on the standby's own host."""
    import standby
    last: dict[str, dict] = {}
    for e in led.events():
        if e.get("type") == "system" and e.get("kind") == "host-beat" and e.get("host") and \
                str(e.get("ts", "")) >= str(last.get(e["host"], {}).get("ts", "")):
            last[e["host"]] = e
    return [{"slug": f"host:{h}", "condition": "standby-late", "key": f"standby:{last[h].get('standby')}",
             "since": last[h]["ts"], "detail": why} for h, why in standby.late(last, time.time())]


def beat_spend(spec: ShoalSpec) -> dict:
    """{"spend": {slug: M cost-eq per day}} of this shoal's local Claude roles for its host-beat, with `[accounts]
    quota_handoff` or `rebalance` on: another host's balancing weighs this host's roles by it (role_spend.beats). {}
    when balancing is off or nothing is measured; a measurement that fails never stops the beat."""
    if not (accounts.quota_handoff_on() or accounts.rebalance_on()):
        return {}
    try:
        import role_spend
        got = role_spend.beat(spec)
    except Exception:  # noqa: BLE001 - the beat is liveness first
        return {}
    return {"spend": got} if got else {}


def usage_news(led, view, now: float | None = None) -> int:
    """Tell the operator seat what this host noticed about the providers' usage answers (usage_shape) and about the worth
    of a point (quota_worth, measured on the host that holds the seat): a note each, which wakes nobody. Another host or
    shoal that said the same within three days has told it."""
    import quota_worth
    import usage_shape
    seats = page_seat_list(view)
    if not seats:
        return 0
    if any(seat_activity(s["label"]) is not None for s in seats):
        quota_worth.check(now)

    def send(text: str) -> bool:
        if any(m.get("by") == SYSTEM_WRITER and m.get("text") == text and (age_min(m.get("ts")) or 0) < 3 * 1440 for m in view.msgs):
            return True
        for s in seats:
            led.append(SYSTEM_WRITER, "msg", to=f"ext:{s['label']}", kind="note", text=text)
        return True
    return usage_shape.tell(send)


def spend_check(spec, led, view, day: datetime.date) -> str:
    """One host/day note to an operator seat, after a completed daily snapshot. Notes do not wake the seat."""
    import context_cost
    import spend_trend
    import worker
    from ledger import Ledger

    if not health_cfg(spec).get("spend_check", True):
        return ""
    snapshot = context_cost.snapshot_path(day)
    checked = snapshot + ".checked"
    if not os.path.isfile(snapshot) or os.path.exists(checked):
        return ""
    seats = page_seat_list(view)
    if not seats:
        return ""
    host = config.server() or os.uname().nodename
    day_text = day.isoformat()
    with open(checked + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ""
        if os.path.exists(checked):
            return ""
        trend = spend_trend.trend(last=day, host=host)
        groups = {**context_cost.specs(), spec.sid: spec}
        alerts = []
        for role in trend["roles"]:
            group = groups.get(role["shoal"])
            if (role["day"] != day_text or group is None or group.retired_utc
                    or not health_cfg(group).get("spend_check", True)):
                continue
            pct = health_cfg(group).get("spend_creep_pct", spend_trend.CREEP_PCT)
            try:
                pct = max(0.0, float(pct))
            except (ValueError, TypeError):
                pct = spend_trend.CREEP_PCT
            detail = spend_trend.alert(role, pct)
            if detail:
                alerts.append(detail)
        result = ""
        if alerts:
            seat = seats[0]
            # A different shoal may take the host lock after the first writer appended but before it marked the day.
            journals = (led if s.sid == spec.sid else Ledger(s.sid, root=s.ledger_dir, sync=False)
                        for s in groups.values())
            sent = any(e.get("spend_day") == day_text and e.get("spend_host") == host
                       and e.get("by") == SYSTEM_WRITER for journal in journals for e in journal.events(reload=True))
            if not sent:
                text = (f"Spend check for {host}, {day_text} UTC (latest vs earlier daily median)\n"
                        + "\n".join(alerts))
                extra = []
                try:
                    import capability_board
                    cb_root = led.root
                    mdoc = capability_board.read_models(cb_root)
                    if capability_board.is_enabled(mdoc):
                        extra.append(capability_board.format_board(mdoc))
                    msg_rep = capability_board.messaging_report(cb_root, pinned=groups, hours=72.0)
                    extra.append(capability_board.format_messaging_summary(msg_rep))
                    try:
                        capability_board.save_messaging_summary(cb_root, msg_rep, sync=led.sync)
                    except Exception:  # noqa: BLE001 - saving summary never breaks the note
                        pass
                except Exception:  # noqa: BLE001 - board/messaging summary never breaks the spend note
                    pass
                if extra:
                    text += "\n\n" + "\n\n".join(extra)
                led.append(SYSTEM_WRITER, "msg", to=f"ext:{seat['label']}", kind="note",
                           text=text, spend_day=day_text, spend_host=host)
            result = f"note to seat {worker.seat_name(seat, config.server())}"
        with open(checked, "a"):
            pass
        return result


def maintenance_window(led, server: str) -> dict | None:
    """The active maintenance window for `server` (maintenance.py): a planned reboot or test there is not a silence."""
    try:
        import maintenance
        return maintenance.from_events(led.events(), server)
    except Exception:  # noqa: BLE001 - never stops the quorum; no window read means the page stands
        return None


def host_instance() -> str:
    """A stable, non-identifying id for THIS machine (a hash of /etc/machine-id, else of the hostname and
    data root): beats carry it so two hosts that chose the same `server` name can be told apart. Server
    names are labels each host picks; nothing authenticates them (git push access is the only authority)."""
    import hashlib
    try:
        seed = open("/etc/machine-id").read().strip()
    except OSError:
        seed = ""
    seed = seed or f"{os.uname().nodename}:{config.data_root()}"
    return hashlib.sha256(("shoal-host:" + seed).encode()).hexdigest()[:12]


def name_clash(spec: ShoalSpec, led, window_min: float) -> list[dict]:
    """`host-name-clash` when another machine beat under THIS host's `server` name within the window: both
    would treat the same roles as local. Detection, not prevention: the fix is renaming one host's `server`."""
    me, mine = config.server(), host_instance()
    others = sorted({e.get("instance") for e in led.events()
                     if e.get("type") == "system" and e.get("kind") == "host-beat" and e.get("host") == me
                     and e.get("instance") and e.get("instance") != mine
                     and (age_min(e.get("ts", "")) or 10**9) < window_min})
    if not others:
        return []
    return [{"slug": f"host:{me}", "condition": "host-name-clash", "key": f"clash:{','.join(others)}", "since": iso(),
             "first_seen": True,
             "detail": f"another machine (instance {', '.join(others)}) beats as `{me}`, this host's `server` name "
                       f"(instance {mine}): both treat the same roles as local. Give one host a different `server` "
                       f"in its config/host.toml"}]


def emit_conditions(sid: str, opened: dict[str, str], closed: dict[str, str]) -> None:
    """`health_condition` telemetry: one event per ladder key that opened or closed this run. A key
    is `<slug>|<condition>|<evidence>`. Best effort: telemetry never stops a quorum run."""
    try:
        from watchers import shoal_emit
    except Exception:  # noqa: BLE001
        return
    for event, keys in (("open", opened), ("close", closed)):
        for k, since in sorted(keys.items()):
            slug, condition, key = (k.split("|", 2) + ["", ""])[:3]
            extra = {}
            if event == "close" and since:
                a = age_min(since)
                extra["duration_min"] = f"{a:.1f}" if a is not None else ""
            shoal_emit(sid, "health", "script", "health_condition", event=event, slug=slug,
                       condition=condition, key=key, since=since, **extra)


def user_waits(spec: ShoalSpec, view, skip: list[str] | None = None) -> list[str]:
    """The roles whose last state waits on the maintainer, as the daily digest lists them with their asks. One that moved to
    another shoal, or was removed, is in no `states` (View). `skip`: harnesses to leave out (config.self_notify)."""
    waits = []
    for s, st in view.states.items():
        role = spec.role(s)
        if role is not None and not role.session:
            continue  # parked: its ask left with its session
        if role is not None and role.ecosystem in (skip or ()):
            continue  # its own client has told the maintainer
        if st.get("state") == "waiting" and st.get("sub") in USER_WAITS:
            asks = (view.current_queue(s) or {}).get("asks") or []
            waits.append(f"{role.label if role else s}: {st.get('sub')} ({str(st.get('holder', ''))[:80]})"
                         + (f" ASKS: {' | '.join(a[:120] for a in asks)}" if asks else " NO ASK RECORDED"))
    return waits


def run(spec: ShoalSpec, instance: str, dry_run: bool = False, spec_path: str = "") -> int:
    from ledger import Ledger, View
    sdir = state_dir(spec.sid)
    os.makedirs(sdir, exist_ok=True)
    with open(os.path.join(sdir, f"tick-health-{instance}"), "w") as fh:
        fh.write(iso() + "\n")
    lock = open(os.path.join(sdir, "health.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"{iso()} health-{instance}: peer instance holds the lock; it acts this cycle")
        return 0
    spath = os.path.join(sdir, "health.json")
    try:
        state = json.load(open(spath))
    except (OSError, ValueError):
        state = {}
    acts = []
    # quorum: the peer must be ticking
    peer = "b" if instance == "a" else "a"
    pt = os.path.join(sdir, f"tick-health-{peer}")
    pa = age_min(open(pt).read().strip()) if os.path.exists(pt) else None
    if pa is not None and pa > PEER_STALE_MIN and state.get("peer_paged") != open(pt).read().strip():
        acts.append(("user", "peer-dead", page_user(spec, f"health-{peer} has not ticked for {pa:.0f} min "
                                                     f"(health-{instance} still running)", state, dry_run)))
        state["peer_paged"] = open(pt).read().strip()
    led = Ledger(spec.sid, root=spec.ledger_dir)
    led.pull()
    view = View(led, spec)
    if not dry_run and is_local_any(spec):
        try:  # balancing reads this host's cached usage: keep it current here, not only where the UI feeder runs
            import accounts
            accounts.refresh_readings()
        except Exception as exc:  # noqa: BLE001 - a usage read never breaks a health run
            acts.append(("health", "usage readings", f"skipped ({str(exc)[:80]})"))
    _BALANCE.clear()
    if is_local_any(spec):
        try:  # one load for every balancing pick this run, and since when each account is over its share
            balance_observe(state)
        except Exception as exc:  # noqa: BLE001 - balancing inputs never break a health run: no share move this run
            _BALANCE.clear()
            _BALANCE["off"] = True
            acts.append(("health", "balance", f"skipped ({str(exc)[:80]})"))
    cbusy = claude_busy()
    conds = evaluate(spec, view, cbusy)
    for slug_, why_ in sorted((_BALANCE.get("fallback_reasons") or {}).items()):
        acts.append((slug_, "quota-fallback", f"NOTE stayed ({'; '.join(why_)})"))
    conds += restart_retries(spec, spec_path, conds, cbusy, state, acts, dry_run)
    conds += harness_checks(spec)
    conds += claude_daemon_checks(spec)
    conds += google_daemon_checks(spec)
    conds += host_beats(spec, led, state, dry_run)
    conds += watched_checkouts(spec, dry_run)
    try:
        conds += history_checks(spec, state, dry_run)
    except Exception as exc:  # noqa: BLE001 - a look at the history never breaks a health run
        acts.append(("health", "ledger-history", f"skipped ({str(exc)[:80]})"))
    conds += orphaned_leases(spec)
    conds += throttled_jobs(spec)
    try:
        conds += host_memory_checks(spec)
    except Exception as exc:  # noqa: BLE001 - the sampler's files never break a health run
        acts.append(("health", "host-memory", f"skipped ({str(exc)[:80]})"))
    try:
        conds += capacity_freed(spec, view, state)
    except Exception as exc:  # noqa: BLE001 - a pool read never breaks a health run
        acts.append(("health", "capacity-freed", f"skipped ({str(exc)[:80]})"))
    try:
        conds += grant_idle(spec, view, state)
    except Exception as exc:  # noqa: BLE001 - a pool read never breaks a health run
        acts.append(("health", "grant-idle", f"skipped ({str(exc)[:80]})"))
    if not dry_run and is_local_any(spec):
        day = (utcnow() - datetime.timedelta(days=1)).date()
        try:
            # one context-cost snapshot per host per UTC day (context_cost.py): the first run after midnight writes it
            import context_cost
            p_ = context_cost.write_snapshot(day, spec=spec) if health_cfg(spec).get("context_snapshot", True) else ""
            if p_:
                acts.append(("health", "context snapshot", p_))
        except Exception as exc:  # noqa: BLE001 - a snapshot never breaks a health run
            acts.append(("health", "context snapshot", f"skipped ({str(exc)[:80]})"))
        try:
            if note := spend_check(spec, led, view, day):
                acts.append(("health", "spend-check", note))
        except Exception as exc:  # noqa: BLE001 - spend analysis never breaks a health run
            acts.append(("health", "spend-check", f"skipped ({str(exc)[:80]})"))
        try:
            if n := usage_news(led, view):
                acts.append(("health", "usage-news", f"{n} note(s) to the operator seat"))
        except Exception as exc:  # noqa: BLE001 - news of a meter never breaks a health run
            acts.append(("health", "usage-news", f"skipped ({str(exc)[:80]})"))
    try:
        stale_worker_upkeep(spec, acts, dry_run, state)
    except Exception as exc:  # noqa: BLE001 - upkeep never breaks a health run
        acts.append(("health", "stale worker", f"upkeep skipped ({str(exc)[:80]})"))
    if view.freeze() is None:
        try:
            import park  # a parked role whose --until target resolved is relaunched (park.py)
            park.auto_unpark(spec, spec_path, state, acts, dry_run)
        except Exception as exc:  # noqa: BLE001 - never breaks a health run
            acts.append(("health", "unpark", f"skipped ({str(exc)[:80]})"))
    try:  # roles the quorum brought back by itself: one plain message once they are up
        import park
        park.tell_unparked(spec, spec_path, view, state, acts, dry_run)
    except Exception as exc:  # noqa: BLE001 - never breaks a health run
        acts.append(("health", "unparked mail", f"skipped ({str(exc)[:80]})"))
    lim = update_limit(spec, state)
    until = limit_until(lim)
    hc = health_cfg(spec)
    wake_off = set(hc.get("wake_off") or [])
    offline_hold = set(hc.get("offline_hold", OFFLINE_HOLD))
    rewake_min = float(hc.get("rewake_min", REWAKE_MIN))
    settle_min = float(hc.get("online_settle_min", ONLINE_SETTLE_MIN))
    gap_min = float(hc.get("wake_gap_min", WAKE_GAP_MIN))
    offline = view.user_offline() is not None
    um = view.modes.get("user-offline") or {}
    back = age_min(um.get("ts", "")) if um.get("state") == "off" else None
    settling = back is not None and back < settle_min
    woke = state.setdefault("woke", {})
    for k_ in [k_ for k_, t_ in woke.items() if (age_min(t_) or 0.0) >= rewake_min]:
        del woke[k_]
    # `slug|target`: the wait targets a wait-resolved wake told the role of, so a next-item blocker naming the same
    # target clearing is not news to it (blocker-resolved skips it); kept as long as `woke`
    told = state.setdefault("told", {})
    for k_ in [k_ for k_, t_ in told.items() if (age_min(t_) or 0.0) >= rewake_min]:
        del told[k_]
    # slug -> {session, since, paged}: a context restart held far past its limit, from its first sighting; a new session
    # (the restart done) ends the record
    far_holds = state.setdefault("far_holds", {})
    for k_ in [k_ for k_, v_ in far_holds.items() if spec.role(k_) is None
               or (spec.role(k_).session or "") != (v_ or {}).get("session")]:
        del far_holds[k_]
    # slug -> the start of the deferral episode already paged: its condition lapses while the role is mid-turn or at a
    # question, and its ladder with it, so the ladder alone would page the same episode again
    defer_paged = state.setdefault("defer_paged", {})
    last_wake = state.setdefault("last_wake", {})
    merged: dict[str, list] = {}  # slug -> [(condition, detail, act index)]: one wake per role per run
    quota_done = False  # one quota handoff per run
    ladders = state.setdefault("ladders", {})
    prev_keys = set(ladders)
    for c in conds:
        if c["condition"] == "job-throttled" and f"{c['slug']}|{c['condition']}|{c['key']}" not in prev_keys:
            acts.append((c["slug"], "job-throttled", f"WARN {c['detail']}"))  # a page follows only if it lasts
        if c["condition"] == "handover-deferred" and f"{c['slug']}|{c['condition']}|{c['key']}" not in prev_keys:
            acts.append((c["slug"], "handover-deferred", f"NOTE {c['detail']}"))  # no wake, no page
    live_keys = set()
    holds: dict[str, dict] = {}

    def hold_of(slug_: str) -> dict:
        if slug_ not in holds:
            try:
                holds[slug_] = watcher_hold(spec.sid, slug_) if spec.role(slug_) is not None else {}
            except Exception:  # noqa: BLE001 - an unreadable sidecar never holds a ladder
                holds[slug_] = {}
        return holds[slug_]
    for c in conds:
        k = lad_key = f"{c['slug']}|{c['condition']}|{c['key']}"
        live_keys.add(k)
        lad = ladder_of(ladders, k, c)
        a = age_min(lad["since"]) or 0.0
        if c["condition"] == "wait-validity":
            v = float(health_cfg(spec).get("validity_wake_min", 90))
            steps = [(0, "wake"), (v, "wake"), (2 * v, "restart")]
        elif c["condition"] == "turn-ended-active":
            m = float((continuation_cfg(spec) or {}).get("after_min", 5))
            steps = [(m, "wake"), (m + 30, "wake"), (m + 90, "page")]
        elif c["condition"] == "context-restart" and __import__("context").mode(spec, c["slug"]) == "auto":
            steps = CONTEXT_AUTO_LADDER
        elif c["condition"] == "quota-handoff":
            steps = LADDERS["quota-handoff"]
        else:
            steps = LADDERS[c["condition"]]
        if c.get("no_page"):  # its recipient has written to the sender since: still woken to link it, nobody is paged
            steps = [x for x in steps if x[1] != "page"]
        if c["condition"] in wake_off:  # features.health.wake_off: this condition pages, never wakes
            steps = [x for x in steps if x[1] != "wake"]
        hold = hold_of(c["slug"]) if c["condition"] not in HOLD_EXEMPT else {}
        if hold.get("attached"):
            # the role's watcher holds every wake for an attached client: a wake from here would be held too, and a page
            # saying "woken Nx without effect" would be false (2026-11-22: two wakes never delivered, paged as such).
            # `wakes-held` pages the hold itself; this ladder waits, and counts from the delivery once the client exits
            lad["held_by"] = hold["reason"]
            if lad["step"] < len(steps) and a >= steps[lad["step"]][0] and lad.get("held_said") != hold["reason"]:
                lad["held_said"] = hold["reason"]
                acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:{steps[lad['step']][1]}",
                             f"held (its watcher holds every wake for an attached client, pid {hold['pid']}; "
                             f"this ladder counts from when it delivers)"))
            continue
        if c["condition"] == "wakes-held":
            # offline, a card's client left attached past the grace is ended, so the watcher delivers what it holds
            h_ = hold_of(c["slug"])
            r_ = spec.role(c["slug"])
            if h_.get("attached") and r_ is not None and card_detach(
                    spec, r_, lambda: ([h_["pid"]], (r_.session,)), h_["since"], f"{h_['events']} wake(s)", lad, acts,
                    "wakes-held:detach", offline, dry_run):
                continue
        if lad.pop("held_by", None):
            # the client went away and the watcher delivers what it held: what was held was never a wake without effect
            lad.pop("held_said", None)
            lad["since"], lad["step"] = iso(), 0
            a = 0.0
        while lad["step"] < len(steps) and a >= steps[lad["step"]][0]:
            at, action = steps[lad["step"]]
            role_ = spec.role(c["slug"])
            # several accounts: only this role's account's limit holds it
            until_r = limit_until(lim, role_.account) if role_ is not None and lim.get("accounts") else until
            if until_r and action == "wake" and role_ is not None and role_.ecosystem == "claude":
                # inside the usage limit a Claude turn errors and the wake is lost: hold the step (it runs
                # after the reset) and remember the role for the resume wake
                if c["slug"] not in lim.setdefault("held", []):
                    lim["held"].append(c["slug"])
                if lad.get("held") != until_r:
                    lad["held"] = until_r
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:{action}",
                                 f"held (usage limit until {until_r})"))
                break
            if action == "restart" and c["condition"] in RESTART_NOT_PAGE and c.get("between") is False:
                # mid-turn the role may be acting on it right now: a restart would cut that turn short
                if lad.get("quiet") != "mid-turn":
                    lad["quiet"] = "mid-turn"
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:restart", "held (mid-turn)"))
                break
            gate = restart_gate(spec, role_) if action == "restart" else ""
            if gate:
                # a restart under way, or one that failed and waits out its backoff: the ladder stays where it is
                if lad.get("quiet") != gate:
                    lad["quiet"] = gate
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:restart", f"held ({gate})"))
                break
            client = restart_client(role_) if action == "restart" else ""
            if client:
                # a person attached to the session keeps its worker alive, so a stop fails STILL LIVE and the ladder moved
                # on to its page with no retry (2026-11-10, it-tune): hold the restart until they detach, paging once
                held = lad.setdefault("attached", iso())
                if lad.get("attached_said") != client:
                    lad["attached_said"] = client
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:{action}",
                                 f"held ({client}; it restarts once the client detaches)"))
                # offline, a card's `claude attach` left open past the grace is ended; the restart runs next time
                ov = c.get("over") or ()
                far = c["condition"] == "context-restart" and len(ov) == 2 and ov[0] >= CARD_DETACH_FAR_X * ov[1]
                what = "its context restart" if c["condition"] == "context-restart" else f"its restart ({c['condition']})"
                since_ = held
                if far:
                    # far past its limit the hold has a bound online too. The condition lapses while the role is mid-turn,
                    # and its ladder (with `attached`) with it, so the hold's start is kept here, per session
                    fh = far_holds.get(c["slug"])
                    if not fh or fh.get("session") != role_.session:
                        fh = far_holds[c["slug"]] = {"session": role_.session, "since": held}
                    since_ = min(held, fh["since"])
                    if not offline:
                        if not fh.get("paged"):
                            fh["paged"] = iso()
                            ends = (f"; a card's client is ended for it {CARD_DETACH_FAR_MIN} min after this page"
                                    if detach_cfg(spec) is not None else "")
                            acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:page", page_operator(
                                spec, f"{c['slug']}: context {ov[0]}k is past {CARD_DETACH_FAR_X:g}x its {ov[1]}k limit "
                                f"and its context restart is pending, held by an attached client: {client}. Every turn "
                                f"re-reads that context. Detach the client (its card or terminal) and it restarts at its "
                                f"next quiet boundary{ends}", state, dry_run, ladder=lad_key)))
                        since_ = fh["paged"]
                if card_detach(spec, role_, lambda: claude_clients(role_), since_, what, lad, acts,
                               f"{c['condition']}:detach", offline, dry_run, far, online=far):
                    break
                if far and not offline:
                    break  # paged once above, for the whole hold
                if (age_min(held) or 0.0) >= ATTACHED_PAGE_MIN and not lad.get("attached_paged"):
                    lad["attached_paged"] = iso()
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:page", page_operator(
                        spec, f"{c['slug']}: restart-ready, but its automatic restart is held: {client}. Detach the "
                        "client (its card or terminal) to let it restart", state, dry_run, ladder=lad_key)))
                break
            if action == "page" and c["condition"] == "unacked-work" and a < UNACKED_TURN_MAX_MIN and role_ is not None \
                    and role_.session and session_between_turns(role_, cbusy, spec.dir) is False:
                # its recipient is working and reads it at its next boundary: nothing for anyone else to do yet
                # (2026-12-06 to 12-16: 8 of 18 such pages were answered within 40 min with nobody's help)
                if lad.get("quiet") != "mid-turn":
                    lad["quiet"] = "mid-turn"
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:page", "held (mid-turn)"))
                break
            for k in ("attached", "attached_said", "attached_paged") + (
                    ("detached", "detach_failed", "not_card") if action == "restart" else ()):
                lad.pop(k, None)  # a restart no longer held: a client attached later is a new hold
            if action == "wake" and c["condition"] == "watcher-dead":
                # the quorum re-arms a dead DETACHED watcher itself (no model turn); only an in-session
                # (exit) watcher still needs its role woken to re-arm (architecture doc §7)
                ch = rearm_watcher(spec, role_, state, dry_run)
                if ch and not ch.startswith("FAILED"):
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:rearm", ch))
                    lad["step"] += 1
                    break
                if c.get("rearm_only"):
                    # nothing waits for this role: a wake would only spend a turn to re-arm. The ladder goes on to its
                    # page if the watcher cannot be kept up
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:wake",
                                 f"skipped (nothing for it to do; re-arm {ch or 'not due yet'})"))
                    lad["step"] += 1
                    break
            if action == "wake":
                fp = f"{c['slug']}|{c['condition']}|{c.get('fp') or c['key']}"
                if c["condition"] == "blocker-resolved":
                    import blockers as _bl
                    b_ = c.get("blocker", "")
                    t_ = told.get(f"{c['slug']}|{b_}") or told.get(f"{c['slug']}|{_bl.provider_target(b_)}")
                    why_ = c.get("covered") or (f"woken for it as a wait target at {t_}" if t_ else "")
                    if why_:
                        # the role has this news already: a second wake for it cost a turn that did nothing
                        acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:wake", f"skipped ({why_})"))
                        lad["step"] += 1
                        break
                hold = ""
                if offline and c["condition"] in offline_hold:
                    # the maintainer is away: a role re-woken about a parked queue or a long hold finds the
                    # same blocker and goes back to sleep (2026-10-20: three cold wakes overnight)
                    hold = "maintainer offline"
                elif settling and c["condition"] != "asks-on-return":  # the return's own wake is not held by it
                    hold = f"settling {settle_min:g} min after the maintainer's return"
                elif c["slug"] not in merged and c["condition"] not in GAP_EXEMPT \
                        and (age_min(last_wake.get(c["slug"], "")) or 1e9) < gap_min:
                    hold = f"woken {age_min(last_wake[c['slug']]):.0f} min ago (gap {gap_min:g})"
                if hold:
                    h_ = hold_of(c["slug"])
                    if h_.get("client_pid"):
                        # say why the wakes already sent went nowhere (2026-12-05/06: "held (woken 12 min ago (gap 30))"
                        # was all a 9 h hold at an open question with a client attached ever showed)
                        hold += (f"; its watcher holds every wake at an open question, a client attached (pid "
                                 f"{h_['client_pid']}): `shoal detach --shoal {spec.sid} --slug {c['slug']}`")
                    elif h_.get("reason") == "question":
                        # and with nobody at it: only an answer moves it (2026-12-06: ten hours of this line, unexplained)
                        hold += (f"; its watcher holds every wake at an open question since {h_['since']}: answer it "
                                 f"with `re ask <n> [<id>]` from the Asks path, or attach and answer")
                    if lad.get("quiet") != hold.split(" ")[0]:
                        lad["quiet"] = hold.split(" ")[0]
                        acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:wake", f"held ({hold})"))
                    break
                lad.pop("quiet", None)
                if c["condition"] == "wait-resolved" and c["key"].startswith("target:"):
                    told[f"{c['slug']}|{c['key'][len('target:'):]}"] = iso()
                if c["condition"] in REWAKE_CONDS and fp in woke:
                    # the same parked set or hold already had its wake: nothing has moved it since
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:wake",
                                 f"skipped (woken for the same at {woke[fp]}; rewake_min {rewake_min:g})"))
                    lad["step"] += 1
                    break
                if c["condition"] in REWAKE_CONDS:
                    woke[fp] = iso()
                merged.setdefault(c["slug"], []).append((c["condition"], c["detail"], len(acts)))
                acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:wake", ""))
                lad["step"] += 1
                break
            n_before = int(restart_record(spec.sid, c["slug"]).get("fails") or 0) if action == "restart" else 0
            if action == "restart" and c["condition"] == "quota-handoff":
                # one quota move per run; a share move also waits out the role's cooldown and this host's settle: the
                # readings and the load the next pick reads catch up with each move first (balance_hold)
                kind = c.get("kind", "share")
                hold = balance_hold(kind, c["slug"], state, quota_done)
                if hold:
                    if lad.get("quiet") != hold.split(" ")[0]:
                        lad["quiet"] = hold.split(" ")[0]
                        acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:restart", f"held ({hold})"))
                    break
                ch = context_restart(spec, spec_path, role_, dry_run, tuple(c.get("extra") or ()))
                if not ch.startswith("FAILED"):
                    if not dry_run:
                        balance_moved(state, c["slug"], kind, c.get("from", ""), f"{spec.sid}/{c['slug']}")
                    quota_done = True
                    ch += f"; {c['detail']}"
            elif action == "restart" and c["condition"] == "restart-retry":
                # its recorded arguments may name the account the failure was on: off it when it is signed out
                extra_, moved_ = signin_retarget(spec, role_, tuple(c.get("extra") or ())) if role_ is not None \
                    else (tuple(c.get("extra") or ()), "")
                held = signout_hold(spec, role_, extra_, state, dry_run) if role_ is not None else ""
                if held:
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:restart", held))
                    break
                ch = context_restart(spec, spec_path, role_, dry_run, extra_)
                if moved_ and not ch.startswith("FAILED"):
                    ch += f"; {moved_}"
            elif action == "restart":
                moved = rebalance(spec, role_)
                held = signout_hold(spec, role_, tuple(moved[:1]), state, dry_run) if role_ is not None else ""
                if held:
                    acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:restart", held))
                    break
                ch = context_restart(spec, spec_path, role_, dry_run, moved[:1])
                if moved and not ch.startswith("FAILED"):
                    ch += f"; {moved[1]}"
                    if not dry_run and len(moved) > 3:  # the quota handoff's cooldown and return margin see it
                        balance_moved(state, c["slug"], moved[2], moved[3], f"{spec.sid}/{c['slug']}")
                if c["condition"] in RESTART_NOT_PAGE and not ch.startswith("FAILED"):
                    ch = f"woken {lad['step']}x without effect: {ch}"
            elif c["condition"] in ("question-attached", "question-held"):
                # the maintainer is away: the seats acting for them can end the client (or see that someone is in it),
                # or answer the question through the Asks path
                ch = page_seats(spec, view, f"{c['slug']}: {c['detail']}", state, dry_run)
            elif c["condition"] == "wakes-deferred":
                if defer_paged.get(c["slug"]) == c["since"]:
                    lad["step"] += 1
                    break
                if not dry_run:
                    defer_paged[c["slug"]] = c["since"]
                text = f"{c['slug']}: {c['detail']}"
                ch = page_seats(spec, view, text, state, dry_run) if offline \
                    else page_operator(spec, text, state, dry_run, ladder=lad_key)
            elif c["condition"] == "session-memory":
                ch = page_operator(spec, f"{c['slug']}: {c['detail']}", state, dry_run, note=True)
                if c.get("owner") and spec.role(c["owner"]) is not None and not dry_run:
                    led.append(SYSTEM_WRITER, "msg", to=c["owner"], kind="health", text=c["detail"][:500])
                    ch += f"; told {c['owner']}"
            elif c["condition"] == "ledger-history" and c.get("note"):
                ch = page_operator(spec, c["detail"], state, dry_run, note=True)
            elif c["condition"] == "google-daemon":
                ch = page_operator(spec, f"{c['slug']}: {c['detail']}", state, dry_run, note=True)
            elif c["condition"] in ("host-silent", "standby-late", "host-name-clash", "context-restart", "checkout-stuck", "lease-orphan",
                                    "ledger-history", "wakes-held", "harness-missing", "job-throttled", "claude-daemon",
                                    "parked-live", "host-memory", "wait-chain"):
                send = page_user if c["condition"] in PERSONAL_CONDITIONS else page_operator
                ch = send(spec, f"{c['slug']}: {c['detail']}", state, dry_run, ladder=lad_key)
            else:
                hold = hold_of(c["slug"])
                try:
                    work = watcher_deferral(spec.sid, c["slug"]) if spec.role(c["slug"]) is not None else {}
                except Exception:  # noqa: BLE001 - an unreadable sidecar never stops a page
                    work = {}
                # a Claude session at an open question takes no wake either: its wakes wait there, undelivered
                how = (f"woken {lad['step']}x, but its watcher has held its wakes undelivered since {hold['since']}: the "
                       f"session is at an open question with a client attached (pid {hold['client_pid']}), so an answer "
                       f"from the Asks dialog waits too; answer it there, or end the client: `shoal detach --shoal "
                       f"{spec.sid} --slug {c['slug']}`" if hold.get("reason") == "question" and hold.get("client_pid")
                       else f"woken {lad['step']}x, but its watcher has held its wakes undelivered since {hold['since']}: the "
                       f"session is at an open question; answer it in its chat or from the Asks dialog" if hold.get("reason") == "question"
                       else f"woken {lad['step']}x, but its watcher has held its wakes undelivered since {work['since']}: "
                       f"its session has background work in flight" if work
                       else f"woken {lad['step']}x without effect")
                theirs = c["condition"] in USER_WAIT_CONDITIONS and \
                    (view.states.get(c["slug"]) or {}).get("sub") in USER_WAITS and \
                    getattr(role_, "ecosystem", "") not in config.self_notify()
                send = page_user if theirs else page_operator
                ch = send(spec, f"{c['slug']}: {c['detail']} ({how})", state, dry_run, ladder=lad_key)
            if action == "restart" and ch.startswith("FAILED") and role_ is not None and not dry_run:
                # it stays due: the ladder keeps this step, tried again after its backoff (restart_gate); paged with
                # the error after RESTART_FAIL_PAGE failures in a row
                ch += restart_failed(spec, role_, ch, c, n_before, state, dry_run)
                acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:{action}", ch))
                break
            acts.append((c["slug"], f"{c['condition']} step{lad['step'] + 1}:{action}", ch))
            lad["step"] += 1
            break  # at most one action per condition per run
    # one wake per role per run, carrying every condition that is due (each used to be its own turn)
    for slug_, items in merged.items():
        conds_ = "+".join(dict.fromkeys(x[0] for x in items))
        detail = items[0][1] if len(items) == 1 else " | ".join(f"[{x[0]}] {x[1]}" for x in items)
        ch = request_wake(spec, slug_, detail, conds_, dry_run)
        if ch.startswith("no-adapter"):
            ch += "; " + page_operator(spec, f"{slug_}: {detail} (and no wake adapter: {ch})", state, dry_run)
        elif not ch.startswith(("remote", "skipped")):
            last_wake[slug_] = iso()
        for n_, (_, _, i_) in enumerate(items):
            acts[i_] = (acts[i_][0], acts[i_][1], ch if n_ == 0 else f"merged into the {items[0][0]} wake")
    # the usage limit has reset: one resume wake to every role it touched or whose wakes were held; with several accounts,
    # each account's roles as soon as that account's own limit resets (another account's later reset does not hold them)
    per = lim.get("accounts") or {}
    if per:
        woken = lim.setdefault("woken_accounts", {})
        for acct_name, r_reset in sorted(per.items()):
            if woken.get(acct_name) == r_reset or limit_until({"reset": r_reset}):
                continue
            floor = iso(parse(r_reset) - datetime.timedelta(hours=LIMIT_LOOKBACK_H))
            touched = {s for s, ts in (lim.get("affected") or {}).items() if ts >= floor} | set(lim.get("held") or [])
            for s in sorted(touched):
                r_ = spec.role(s)
                if r_ is None or not r_.session or accounts.name("claude", r_.account) != acct_name:
                    continue
                acts.append((s, "usage-limit reset:wake", request_wake(
                    spec, s, f"the {acct_name} account's usage limit reset at {r_reset}: a turn that errored, a turn you "
                             f"stopped on the grace note, or a wake lost to the limit resumes now", "limit-reset", dry_run)))
                if s in (lim.get("held") or []):
                    lim["held"].remove(s)
            woken[acct_name] = r_reset
        if all(woken.get(k) == v for k, v in per.items()):
            lim["woken"] = lim.get("reset", "")
    elif lim.get("reset") and not until and lim.get("woken") != lim["reset"]:
        floor = iso(parse(lim["reset"]) - datetime.timedelta(hours=LIMIT_LOOKBACK_H))
        touched = {s for s, ts in (lim.get("affected") or {}).items() if ts >= floor} | set(lim.get("held") or [])
        for s in sorted(touched):
            r_ = spec.role(s)
            if r_ is None or not r_.session:
                continue
            acts.append((s, "usage-limit reset:wake", request_wake(
                spec, s, f"the account usage limit reset at {lim['reset']}: a turn that errored, a turn you "
                         f"stopped on the grace note, or a wake lost to the limit resumes now", "limit-reset", dry_run)))
        lim["woken"] = lim["reset"]
        lim["held"] = []
    closed = {}
    for k in list(ladders):
        if k not in live_keys:
            closed[k] = ladders[k].get("since", "")
            del ladders[k]  # condition cleared: its ladder resets
    if not dry_run:
        emit_conditions(spec.sid, {k: ladders[k].get("since", "") for k in live_keys - prev_keys}, closed)
    # daily digest of maintainer waits; deferred pages once the maintainer is back
    today = iso()[:10]
    waits = user_waits(spec, view, config.self_notify())
    if waits and state.get("digest_day") != today and view.user_offline() is None and is_home(spec):
        # a group duty: every host's quorum sees the same ledger, so only home sends it
        acts.append(("user", "user-waits digest", page_user(spec, "roles waiting on you: " + "; ".join(waits), state, dry_run)))
        state["digest_day"] = today
    try:
        for ch in signin_limit_pages(spec, state, dry_run, spec_path):
            acts.append(("user", "sign-in limit", ch))
    except Exception as exc:  # noqa: BLE001 - never breaks a health run
        acts.append(("health", "sign-in limit", f"skipped ({str(exc)[:80]})"))
    try:
        for ch in signin_watch_pages(spec, state, dry_run, spec_path):
            acts.append(("operator", "sign-in watch", ch))
    except Exception as exc:  # noqa: BLE001 - never breaks a health run
        acts.append(("health", "sign-in watch", f"skipped ({str(exc)[:80]})"))
    try:
        for ch in escalate_operator_pages(spec, view, state, live_keys, dry_run):
            acts.append(("user", "operator pages", ch))
    except Exception as exc:  # noqa: BLE001 - never breaks a health run
        acts.append(("health", "operator pages", f"skipped ({str(exc)[:80]})"))
    if view.user_offline() is None and state.get("deferred_pages"):
        dp = state.pop("deferred_pages")
        # a page whose condition has cleared since is news of nothing (2026-12-16: five pages sent at a return named
        # requests that had all been answered, the last one nine hours before)
        due = [p for p in dp if not p.get("ladder") or p["ladder"] in live_keys]
        gone = f" ({len(dp) - len(due)} more settled meanwhile)" if len(due) < len(dp) else ""
        acts.append(("user", "deferred pages", page_user(
            spec, f"{len(due)} pages deferred while offline{gone}: " + " | ".join(p["text"][:120] for p in due),
            state, dry_run) if due else f"none sent: {len(dp)} deferred, all settled meanwhile"))
    if view.freeze() is None:
        try:  # after the ladders: a condition raised this run keeps its role out, and nothing above acts on a stopped session
            import park
            park.auto_park(spec, spec_path, view, conds, state, acts, dry_run)
        except Exception as exc:  # noqa: BLE001 - never breaks a health run
            acts.append(("health", "auto-park", f"skipped ({str(exc)[:80]})"))
    if not dry_run:
        with open(spath + ".tmp", "w") as fh:
            json.dump(state, fh, indent=1)
        os.replace(spath + ".tmp", spath)
        try:
            from ledger import sync_push
            sync_push(led.root)
        except Exception:
            pass
    for slug, what, ch in acts:
        print(f"{iso()} health-{instance}: {slug} {what} -> {ch}")
        if not dry_run:
            try:
                from watchers import shoal_emit
                shoal_emit(spec.sid, "health", "script", "watch_event", kind="health", slug=slug,
                         note=f"{what} -> {ch}", tier=("T3" if "page" in what or ch.startswith("page") else "T2"))
            except Exception:
                pass
    if not acts:
        print(f"{iso()} health-{instance}: ok ({len(conds)} condition(s) inside leeway)")
    return 0


def find_role_by_session(ecosystem: str, session: str):
    """(spec, spec_path, role) for the local live role running `(ecosystem, session)`, else None."""
    if not session:
        return None
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
    import ui_status
    for path in ui_status.discover(config.ledger_dir()):
        try:
            spec = ShoalSpec.load(path)
        except (OSError, ValueError):
            continue
        for role in spec.roles:
            if role.ecosystem == ecosystem and role.session == session and is_local(role, spec):
                return spec, path, role
    return None


def check_quota_fallback(ecosystem: str, session: str, dry_run: bool = False) -> int:
    """Run the quota fallback check for one local role right after an exec turn ends on a usage limit.

    Uses the same decision and action path as `run()` (`balance_observe`, `quota_condition`, `balance_hold`,
    `context_restart`, `balance_moved`), under the same `health.lock` and rules (model set, pins, offline
    setting, one move at a time). Leaves `health.json` untouched when nothing moves."""
    if not session or not accounts.quota_handoff_on():
        return 0
    found = find_role_by_session(ecosystem, session)
    if found is None:
        return 0
    spec, spec_path, role = found
    sdir = state_dir(spec.sid)
    os.makedirs(sdir, exist_ok=True)
    lock = open(os.path.join(sdir, "health.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return 0
    try:
        spath = os.path.join(sdir, "health.json")
        try:
            orig_state = json.load(open(spath))
            orig_state = orig_state if isinstance(orig_state, dict) else {}
        except (OSError, ValueError):
            orig_state = {}
        from ledger import Ledger, View
        led = Ledger(spec.sid, root=spec.ledger_dir)
        led.pull()
        view = View(led, spec)
        if view.freeze() is not None:
            return 0
        if not dry_run:
            try:
                accounts.refresh_readings()
            except Exception:  # noqa: BLE001 - fall back to cached readings
                pass
        work_state = json.loads(json.dumps(orig_state))
        _BALANCE.clear()
        try:
            balance_observe(work_state)
        except Exception:  # noqa: BLE001 - no balancing inputs: stay put
            return 0
        offline = view.user_offline() is not None
        auto = __import__("context").mode(spec, role.slug) == "auto"
        q = view.current_queue(role.slug) or {}
        c = quota_condition(spec, role, q, auto, offline)
        if c is None:
            why = (_BALANCE.get("fallback_reasons") or {}).get(role.slug) or []
            if why:
                print(f"{iso()} quota-fallback: {role.slug} stayed ({'; '.join(why)})")
            return 0
        kind = c.get("kind", "share")
        hold = balance_hold(kind, c["slug"], work_state, False)
        if hold:
            return 0
        ch = context_restart(spec, spec_path, role, dry_run, tuple(c.get("extra") or ()))
        if ch.startswith("FAILED"):
            print(f"{iso()} quota-fallback: {role.slug} -> {ch}")
            return 1
        print(f"{iso()} quota-fallback: {role.slug} -> {ch}; {c['detail']}")
        if not dry_run:
            balance_moved(orig_state, c["slug"], kind, c.get("from", ""), f"{spec.sid}/{c['slug']}")
            config.guard_write(spath)
            with open(spath + ".tmp", "w") as fh:
                json.dump(orig_state, fh, indent=1)
            os.replace(spath + ".tmp", spath)
            try:
                from watchers import shoal_emit
                shoal_emit(spec.sid, "health", "script", "watch_event", kind="health", slug=role.slug,
                           note=f"quota-handoff (turn-end) -> {ch}; {c['detail']}", tier="T2")
            except Exception:  # noqa: BLE001
                pass
        return 0
    finally:
        _BALANCE.clear()
        lock.close()


def cmd_health(a) -> int:
    path = a.spec or find_spec(a.sid)
    spec = ShoalSpec.load(path)
    return run(spec, a.instance, dry_run=a.dry_run, spec_path=path)


def add_parsers(sub) -> None:
    p = sub.add_parser("health", help="health quorum run (what the two health timers execute)")
    p.add_argument("--spec", default="")
    config.add_id_arg(p, default="")
    p.add_argument("--instance", choices=["a", "b"], default="a")
    p.add_argument("--dry-run", action="store_true", help="evaluate and print actions; wake and page nobody")
    p.set_defaults(func=cmd_health)
    p = sub.add_parser("quota-fallback-check",
                       help="(internal) run the quota fallback check for one role after a usage-limit turn")
    p.add_argument("--ecosystem", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=lambda a: check_quota_fallback(a.ecosystem, a.session, dry_run=a.dry_run))
