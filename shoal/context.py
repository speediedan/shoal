#!/usr/bin/env python3
"""Bounded role context (architecture doc §7, "Bounding context"): no model tokens.

Every turn re-reads the session's whole context, so a cold wake costs about the context's size. A
long-lived lane that hands over to a fresh session at a quiet boundary is cheaper on every wake after
it. The handover is the start doc (plan_state): the role refreshes it, marks the boundary with
`queue ... --restart-ready`, and is restarted on it.

    features.health.context_restart_k   300 (default) | 0 (off) | {"*": 300, "<slug>": 800, "<slug>": 0}
    features.health.context_restart     "page" (default: page the operator) | "auto" (the quorum restarts it)
                                        | {"*": "page", "<slug>": "auto"} (per role)
    features.health.context_defer_h     6 (default): the longest a handover deferral lasts, in hours
    features.health.context_defer_k     750 (default): the context size (thousands of tokens) that ends a deferral

A role may defer its handover once at a time (`queue ... --defer-handover job:<name>|time:<ISO UTC> --defer-reason
<why>`): the automatic handover then waits until the earliest of that end resolving, `context_defer_h` hours, or the
context reaching `context_defer_k`, and follows at the first quiet boundary after (`defer`, `deferral`).

Only Claude sessions report their context today (the transcript's last `usage`); other harnesses read
as unknown and are never advised.
"""
from __future__ import annotations

import json
import os

DEFAULT_K = 300
TAIL_BYTES = 1048576
DEFER_H = 6
DEFER_K = 750
DEFER_KINDS = ("job", "time")
# the sleep handover: a waiting role whose next wake will be cold is handed over at a lower size (`context_sleep_k`,
# 0 is off; `context_sleep_min`): Claude's prompt cache lasts an hour, so a role that slept that long rewrites its whole
# context at its next wake, at twice the write price, and a fresh session costs less than half of one such rewrite.
# Measured on 2026-12-08: 35 cold wakes cost 24M cost-eq, 16% of both hosts' spend, at contexts of 280k to 450k.
SLEEP_K = 200
SLEEP_MIN = 60
# A fresh session is not small: its brief, skills and start doc can already pass SLEEP_K (185k to 258k measured on
# 2026-12-15), and a role waiting on a far `time:` target was then handed over again by every fresh session, 5 times in an
# hour. The handover pays the new session's start and that session's own cold wake, so it saves nothing below twice the
# size this role's last fresh session started at (`fresh_k`, kept in the handover state).
SLEEP_FRESH_X = 2


def _cfg(spec) -> dict:
    h = (getattr(spec, "features", {}) or {}).get("health")
    return h if isinstance(h, dict) else {}


def limit_k(spec, slug: str) -> int:
    """The context size (thousands of tokens) past which `slug` is advised to hand over; 0 is off.
    A dict value names per-role limits, with "*" as the shoal default."""
    v = _cfg(spec).get("context_restart_k", DEFAULT_K)
    if isinstance(v, dict):
        v = v.get(slug, v.get("*", DEFAULT_K))
    try:
        return max(int(v), 0)
    except (TypeError, ValueError):
        return DEFAULT_K


# Claude Code compacts a session by itself this far below its auto-compact window (measured 2026-12-15 over 50 compactions:
# near 367k with a 400k window)
COMPACT_MARGIN_K = 33


def compaction_k(ecosystem: str = "claude") -> int:
    """The context size (thousands of tokens) near which `ecosystem`'s CLI compacts a session shoal starts on
    this host; 0 when left to the client or not applicable."""
    import config
    if ecosystem == "claude":
        w = config.claude_compact_k()
        return w - COMPACT_MARGIN_K if w else 0
    if ecosystem == "google":
        return config.google_compact_k()
    return 0


def above_compaction(spec) -> list[str]:
    """`<slug> <limit>k` for each role whose handover limit is at or above its CLI's compaction point: its
    handover never fires, since every compaction takes the context back below the limit."""
    out = []
    for r in spec.roles:
        at = compaction_k(r.ecosystem)
        if at and limit_k(spec, r.slug) >= at:
            out.append(f"{r.slug} {limit_k(spec, r.slug)}k")
    return out


def mode(spec, slug: str = "") -> str:
    """'page' (the operator restarts a restart-ready role) or 'auto' (the quorum does). A dict sets it per role, with
    "*" as the shoal default: {"*": "page", "<slug>": "auto"}."""
    v = _cfg(spec).get("context_restart", "page")
    if isinstance(v, dict):
        v = v.get(slug, v.get("*", "page"))
    m = str(v).lower()
    return m if m in ("page", "auto") else "page"


def advised_path(sid: str, slug: str) -> str:
    from roles import state_dir
    return os.path.join(state_dir(sid), f"context-advised-{slug}")


def mark_advised(spec, role) -> None:
    """Record when this session was first shown the CONTEXT advisory: the refresh proof's lower bound (a start doc
    stamped before it was not refreshed for this handover)."""
    p = advised_path(spec.sid, role.slug)
    try:
        cur = json.load(open(p))
    except (OSError, ValueError):
        cur = {}
    if cur.get("session") == role.session:
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump({"session": role.session, "ts": _now()}, open(p, "w"))
    o = over(spec, role)
    _save_handover(spec.sid, role.slug, {"session": role.session, "advised": _now()})
    emit_handover(spec, role, "advised", context_k=o[0] if o else "", limit_k=o[1] if o else limit_k(spec, role.slug))


# ---- handover telemetry ----------------------------------------------------------------------------
# One `handover` event per phase, so a handover can be followed and costed from telemetry alone (maintainer,
# 2026-10-26): `advised` (the advisory first shown), `doc-refreshed` (the first `--restart-ready` past the proof of
# refresh), `restart` (the quorum's restart action and its outcome), `first-turn` (the new session's first queue
# write: proof the new incarnation took a turn, with its latency and starting context). The context-restart
# condition's own open and close are `health_condition` events. Progress is kept in /tmp/<id>/handover-<slug>.

def _now() -> str:
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_s(ts: str) -> str:
    import datetime as _dt
    try:
        t = _dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return ""
    return str(int((_dt.datetime.now(_dt.timezone.utc) - t).total_seconds()))


def handover_path(sid: str, slug: str) -> str:
    from roles import state_dir
    return os.path.join(state_dir(sid), f"handover-{slug}")


def _load_handover(sid: str, slug: str) -> dict:
    try:
        with open(handover_path(sid, slug)) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_handover(sid: str, slug: str, d: dict) -> None:
    """Write the role's handover state. A deferral (`deferral`) and the size its last fresh session started at (`fresh_k`)
    belong to the role, not to one phase of one session's handover: a rewrite that does not name them keeps them, so
    `show`, a successor and the sleep handover still see the last ones."""
    old = _load_handover(sid, slug)
    d = dict({k: old[k] for k in ("deferral", "fresh_k") if old.get(k)}, **d)
    try:
        p = handover_path(sid, slug)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as fh:  # whole or not at all: the quorum and a queue write may both rewrite it
            json.dump(d, fh)
        os.replace(p + ".tmp", p)
    except OSError:
        pass


def emit_handover(spec, role, phase: str, **fields) -> None:
    """Append one `handover` telemetry event. Never raises: telemetry must not break a handover."""
    try:
        import sys as _sys
        tdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telemetry")
        if tdir not in _sys.path:
            _sys.path.insert(0, tdir)
        from shoal_telemetry import append_event, build_event, resolve_dir
        kv = [f"slug={role.slug}", f"phase={phase}"] + [f"{k}={v}" for k, v in fields.items() if v not in (None, "")]
        append_event(resolve_dir(None, spec.sid),
                     build_event(spec.sid, role.session or role.slug, role.ecosystem or "?", "handover", kv))
    except Exception:  # noqa: BLE001
        pass


def note_ready(spec, role) -> None:
    """`doc-refreshed`: the first `--restart-ready` of this session that passed the proof of refresh."""
    h = _load_handover(spec.sid, role.slug)
    if h.get("session") == role.session and h.get("ready"):
        return
    if h.get("session") != role.session:
        h = {"session": role.session}
    h["ready"] = _now()
    _save_handover(spec.sid, role.slug, h)
    t = tokens(role)
    emit_handover(spec, role, "doc-refreshed", doc=role.doc, context_k=t // 1000 if t is not None else "",
                  since_advised_s=_age_s(h.get("advised", "")))


def note_restart(spec, role, outcome: str) -> None:
    """`restart`: the quorum's restart action on a restart-ready role, `ok` or the failure."""
    h = _load_handover(spec.sid, role.slug)
    if h.get("session") != role.session:
        h = {"session": role.session}
    h.update(old=role.session, restart=_now(), outcome="failed" if outcome.startswith("FAILED") else "ok")
    _save_handover(spec.sid, role.slug, h)
    emit_handover(spec, role, "restart", outcome=h["outcome"], detail=outcome[:160], old_session=role.session,
                  since_ready_s=_age_s(h.get("ready", "")))


def note_first_turn(spec, role) -> None:
    """`first-turn`: the first queue write by a session other than the one the quorum restarted."""
    h = _load_handover(spec.sid, role.slug)
    if not h.get("restart") or h.get("first_turn") or not role.session or h.get("old") == role.session:
        return
    h["first_turn"] = _now()
    t = tokens(role)
    if t is not None:
        h["fresh_k"] = t // 1000
    _save_handover(spec.sid, role.slug, h)
    emit_handover(spec, role, "first-turn", old_session=h.get("old", ""), new_session=role.session,
                  since_restart_s=_age_s(h["restart"]), fresh_context_k=t // 1000 if t is not None else "")
    try:  # features.prune: the new incarnation took a turn, so its earlier incarnations go (detached)
        import prune
        prune.auto(spec, role, "first-turn")
    except Exception:  # noqa: BLE001 - a prune never fails a queue write
        pass


def advised_since(spec, role) -> str:
    """When this session was first advised ('' when it never was)."""
    try:
        cur = json.load(open(advised_path(spec.sid, role.slug)))
    except (OSError, ValueError):
        return ""
    return cur.get("ts", "") if cur.get("session") == role.session else ""


def claude_tokens(session: str) -> int | None:
    """The input context of the session's last model call (input + cache read + cache creation), from
    the tail of its newest transcript; None when unknown."""
    from health import claude_transcript
    path = claude_transcript(session)
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(max(os.path.getsize(path) - TAIL_BYTES, 0))
            lines = fh.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    for ln in reversed(lines):
        if '"usage"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        u = (d.get("message") or {}).get("usage") if d.get("type") == "assistant" else None
        if isinstance(u, dict):
            return int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) \
                + int(u.get("cache_creation_input_tokens") or 0)
    return None


def google_tokens(session: str) -> int | None:
    """The input context of a Google Antigravity conversation's last model call (`input_tokens + cache_read_tokens`),
    from the tail of its transcript (or run.jsonl step_update); None when unknown."""
    import agy_harness
    return agy_harness.context_tokens(session)


TOKEN_READERS = {"claude": claude_tokens, "google": google_tokens}


def tokens(role) -> int | None:
    """SHOAL_FAKE_CONTEXT (tests only): '{"<slug>": tokens}'."""
    import config
    fake = config.env("FAKE_CONTEXT")
    if fake:
        v = json.loads(fake).get(role.slug)
        return None if v is None else int(v)
    reader = TOKEN_READERS.get(role.ecosystem)
    if reader is not None and role.session:
        return reader(role.session)
    return None


def over(spec, role) -> tuple[int, int] | None:
    """(context k, limit k) when the role's context is past its limit, else None."""
    lim = limit_k(spec, role.slug)
    if not lim:
        return None
    t = tokens(role)
    if t is None or t < lim * 1000:
        return None
    return t // 1000, lim


def sleep_limit_k(spec, slug: str) -> int:
    """The size (thousands of tokens) past which a sleeping role is handed over; 0 is off. `context_sleep_k`, raised to
    SLEEP_FRESH_X times the size the role's last fresh session started at, when that was measured."""
    k = int(_num_cfg(spec, slug, "context_sleep_k", SLEEP_K))
    if k <= 0:
        return 0
    try:
        fresh = int(_load_handover(spec.sid, slug).get("fresh_k") or 0)
    except (TypeError, ValueError):
        fresh = 0
    return max(k, SLEEP_FRESH_X * fresh)


def sleep_over(spec, role, st: dict | None, now: float | None = None) -> tuple[int, int, str] | None:
    """(context k, sleep limit k, why) when a waiting role's next wake will be cold and its context is past its sleep
    limit (`sleep_limit_k`): its last write (the end of its last turn) is at least `context_sleep_min` old, or it waits on a
    `time:` target at least that far ahead. A job or other wait with no known end counts only once the hour has passed,
    since it may end, and wake the role warm, sooner. None otherwise, or when the rule is off (`context_sleep_k = 0`)."""
    import datetime as _dt
    import time as _time
    k = sleep_limit_k(spec, role.slug)
    if k <= 0 or not st or st.get("state") != "waiting":
        return None
    t = tokens(role)
    if t is None or t < k * 1000:
        return None
    mins = _num_cfg(spec, role.slug, "context_sleep_min", SLEEP_MIN)
    now = _time.time() if now is None else now

    def epoch(ts: str) -> float | None:
        try:
            return _dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc).timestamp()
        except (TypeError, ValueError):
            return None
    last = epoch(str(st.get("ts") or ""))
    if last is not None and now - last >= mins * 60:
        return t // 1000, k, f"its last turn ended {int((now - last) // 60)} min ago, so its prompt cache has expired"
    kind, _, ref = str(st.get("target") or "").partition(":")
    end = epoch(ref.strip()) if kind == "time" else None
    if end is not None and end - now >= mins * 60:
        return t // 1000, k, f"it waits on {st.get('target')}, {int((end - now) // 60)} min ahead"
    return None


def replaced(spec, role) -> bool:
    """The session the spec still names was restarted, and its replacement has not written yet. A restart launches the new
    session before the spec names it, so the new session's first `next` would read the old session's size as its own: told
    to hand over at once, and its `advised` mark dropped the restart record its own first turn is measured by (2 of 3
    restarts on 2026-12-15). A restart that failed leaves the old session in charge: False."""
    h = _load_handover(spec.sid, role.slug)
    return bool(h.get("restart") and h.get("outcome") == "ok" and not h.get("first_turn")
                and role.session and h.get("old") == role.session)


def advisory(spec, role) -> str:
    """The line a role reads in `next` and in every wake while its context is past its limit."""
    o = over(spec, role)
    if o is None or replaced(spec, role):
        return ""
    k, lim = o
    try:
        d = deferral(spec, role)
    except Exception:  # noqa: BLE001 - an unreadable deferral reads as none: the handover goes ahead as before
        d = None
    if d is not None:
        then = ("the quorum hands you to a fresh session at your first quiet boundary after it ends"
                if mode(spec, role.slug) == "auto" else
                "then refresh your start doc and end with `queue --idle --restart-ready` (or your wait plus it)")
        return (f"CONTEXT {k}k (limit {lim}k): {deferral_text(spec, role, d)}; {then}. Keep your start doc "
                f"({role.doc or 'your plan_state'}) current meanwhile. `queue --restart-ready` ends the deferral early. "
                f"{DEFER_COST}")
    if mode(spec, role.slug) == "auto":
        # no advise-then-refresh round trip (maintainer, 2026-11-11): the quorum hands the role over at its next quiet
        # boundary on the start doc as it stands, so the advice is to bring the doc up to date now
        return (f"CONTEXT {k}k (limit {lim}k): every cold wake re-reads about {k}k tokens, so the quorum hands you to a "
                f"fresh session at your next quiet boundary (idle or waiting, between turns) on your start doc "
                f"({role.doc or 'your plan_state'}) as it stands. Before this turn ends, bring it up to date so a fresh "
                f"session can continue from it alone (current state, decisions taken, next steps) and update its "
                f"`Last updated: <UTC>` line. Do not restart yourself. {defer_hint(spec, role)}")
    who = "the operator restarts you there"
    return (f"CONTEXT {k}k (limit {lim}k): every cold wake re-reads about {k}k tokens. At your next boundary with "
            f"nothing mid-flight, refresh your start doc ({role.doc or 'your plan_state'}) so a fresh session can "
            f"continue from it alone (current state, decisions taken, next steps) and update its `Last updated: <UTC>` "
            f"line, then end with `queue --idle --restart-ready` (or keep your wait and add `--restart-ready`); "
            f"`--restart-ready` refuses a doc not refreshed since this advisory (`shoal doc-check <doc>` shows why). "
            f"{who[0].upper() + who[1:]}. Do not restart yourself. {defer_hint(spec, role)}")


# ---- capped handover deferral ----------------------------------------------------------------------
# A role on an active critical path (a run it must judge the moment it lands, a decide-and-submit window) may run past
# its limit for a while instead of being handed over mid-path: one deferral at a time, with a reason and an end, capped
# in time and in tokens. Asked for on 2026-12-03 by a research role whose handover at its fixed limit could land inside a
# decide-and-submit window (each of its handovers re-reads a large start doc in the first turn: measured that day);
# proposed that day and approved by the maintainer on 2026-12-05. It is not a higher limit for everyone: a deferral grows the context every later
# cold wake pays for, so it is for an active critical path only.

DEFER_COST = "A deferral grows the context every later cold wake pays for, so it is for an active critical path only."


def _num_cfg(spec, slug: str, key: str, default: float) -> float:
    v = _cfg(spec).get(key, default)
    if isinstance(v, dict):
        v = v.get(slug, v.get("*", default))
    try:
        return max(float(v), 0.0)
    except (TypeError, ValueError):
        return float(default)


def defer_caps(spec, slug: str) -> tuple[float, int]:
    """(hours, context k): a deferral's caps (`context_defer_h`, `context_defer_k`; a dict sets them per role, with "*"
    as the shoal default). Read when checked, so lowering a cap ends a deferral already past it."""
    return _num_cfg(spec, slug, "context_defer_h", DEFER_H), int(_num_cfg(spec, slug, "context_defer_k", DEFER_K))


def defer_hint(spec, role) -> str:
    """How to defer, for the advisory: the form, its caps and its cost."""
    hours, cap_k = defer_caps(spec, role.slug)
    return (f"Only if a handover now would break an active critical path, defer it once: `queue ... --defer-handover "
            f"job:<name>|time:<ISO UTC> --defer-reason \"<why>\"` (it ends at the earliest of that, {hours:g} h or "
            f"{cap_k}k context). {DEFER_COST}")


def _ts_add(ts: str, hours: float) -> str:
    import datetime as _dt
    try:
        t = _dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return ""
    return (t + _dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def deferral_record(sid: str, slug: str) -> dict:
    """The role's last deferral as recorded, active or ended ({} when it never deferred)."""
    d = _load_handover(sid, slug).get("deferral")
    return d if isinstance(d, dict) else {}


def _deferral_end(spec, role, d: dict) -> str:
    """Why the deferral `d` is over now ('' while it holds): the session it was set in was handed over, its time cap
    passed, the context reached its token cap, or its end resolved. An end that cannot be checked holds (the caps
    still bound it)."""
    if d.get("session") and role.session and d["session"] != role.session:
        return "handed over"
    hours, cap_k = defer_caps(spec, role.slug)
    if _ts_add(d.get("set", ""), hours) <= _now():
        return f"time cap ({hours:g} h)"
    t = tokens(role)
    if t is not None and t >= cap_k * 1000:
        return f"token cap ({t // 1000}k, cap {cap_k}k)"
    import providers
    pending, why = providers.resolve(d.get("until", ""), role.slug, spec.sid)
    if pending is False:
        return f"end resolved ({why})"[:160]
    return ""


def end_deferral(spec, role, reason: str) -> None:
    """Record the end of the role's active deferral, once: in its handover state and as a `deferral-ended` event."""
    h = _load_handover(spec.sid, role.slug)
    d = h.get("deferral")
    if not isinstance(d, dict) or d.get("ended"):
        return
    d = dict(d, ended=_now(), end_reason=reason)
    _save_handover(spec.sid, role.slug, dict(h, deferral=d))
    t = tokens(role)
    emit_handover(spec, role, "deferral-ended", until=d.get("until", ""), reason=reason,
                  context_k=t // 1000 if t is not None else "", since_set_s=_age_s(d.get("set", "")))


def deferral(spec, role, record: bool = True) -> dict | None:
    """The role's active deferral, or None. One whose end has come is recorded as ended (unless `record` is False: a
    read model only reads), so the next quiet boundary hands the role over as before."""
    d = deferral_record(spec.sid, role.slug)
    if not d or d.get("ended"):
        return None
    try:
        why = _deferral_end(spec, role, d)
    except Exception:  # noqa: BLE001 - an end that cannot be read holds; the time cap still bounds it
        why = ""
    if why:
        if record:
            end_deferral(spec, role, why)
        return None
    return d


def defer(spec, role, until: str, why: str, check_only: bool = False) -> tuple[dict | None, str]:
    """Set a deferral: (record, a note or '') or (None, why it is refused). Nothing is written on a refusal, nor with
    `check_only` (the queue verb checks before its ledger write and sets it after)."""
    import providers
    why = " ".join(str(why or "").split())
    if not why:
        return None, "--defer-handover needs --defer-reason: the critical path a handover now would break"
    if not limit_k(spec, role.slug):
        return None, f"{role.slug} has no context limit (context_restart_k 0): there is no handover to defer"
    canon, err = providers.normalize(until)
    if err or canon.partition(":")[0] not in DEFER_KINDS:
        return None, f"--defer-handover {until!r}: want job:<name> or time:<ISO UTC>" + (f" ({err})" if err else "")
    cur = deferral(spec, role)
    if cur is not None:
        return None, (f"a handover deferral is already active (until {cur.get('until')}, set {cur.get('set')}: "
                      f"{cur.get('why')}): one at a time; a new one is allowed after it ends")
    hours, cap_k = defer_caps(spec, role.slug)
    t = tokens(role)
    if t is not None and t >= cap_k * 1000:
        return None, f"context {t // 1000}k is already at the deferral cap ({cap_k}k): hand over instead"
    pending, detail = providers.resolve(canon, role.slug, spec.sid)
    if pending is False:
        return None, f"--defer-handover {canon} has already resolved ({detail}): nothing is left to defer for"
    now = _now()
    d = {"until": canon, "why": why[:300], "set": now, "session": role.session or "",
         "set_k": t // 1000 if t is not None else None, "cap_h": hours, "cap_k": cap_k, "expires": _ts_add(now, hours)}
    note = "" if pending else f"note: {canon} cannot be checked now ({detail}); the deferral still ends at its caps"
    if check_only:
        return d, note
    _save_handover(spec.sid, role.slug, dict(_load_handover(spec.sid, role.slug), deferral=d))
    emit_handover(spec, role, "deferred", until=canon, why=d["why"], expires=d["expires"], cap_k=cap_k,
                  context_k=d["set_k"] if d["set_k"] is not None else "", limit_k=limit_k(spec, role.slug))
    return d, note


def deferral_text(spec, role, d: dict) -> str:
    """An active deferral in one clause: until what, why, and its caps."""
    hours, cap_k = defer_caps(spec, role.slug)
    return (f"handover deferred until {d.get('until')} ({d.get('why')}), set {d.get('set')}; it ends at the earliest "
            f"of that, {_ts_add(d.get('set', ''), hours)} ({hours:g} h cap) or {cap_k}k context")


def deferral_line(spec, role) -> str:
    """For `show` and `next`: the active deferral, else the last one and how it ended ('' when the role never deferred)."""
    d = deferral(spec, role, record=False)
    if d is not None:
        return "HANDOVER DEFERRED: " + deferral_text(spec, role, d)
    last = deferral_record(spec.sid, role.slug)
    if not last:
        return ""
    return (f"last handover deferral: until {last.get('until')} ({last.get('why')}), set {last.get('set')}, "
            + (f"ended {last['ended']}: {last.get('end_reason', '')}" if last.get("ended") else "over (its end is recorded "
               "at the next health run or `next`)"))
