"""Read local per-call usage for the spend snapshot. Quota percentages cannot supply call counts."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from contextlib import closing

from context_cost import spend_metrics, tool_class

PROVIDERS = ("codex", "muse", "opencode", "google")


def _object(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _records(path):
    try:
        with open(path, errors="replace") as fh:
            for line in fh:
                d = _object(line)
                if d:
                    yield d
    except OSError:
        return


def _time(value, units=1):
    try:
        if isinstance(value, (int, float)):
            return dt.datetime.fromtimestamp(value / units, dt.timezone.utc)
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except (OverflowError, OSError, ValueError):
        return None


def _count(data, key):
    value = _object(data).get(key)
    return value if type(value) is int and value >= 0 else None


def _codex(path):
    cumulative = 0
    tools = []
    for d in _records(path):
        p = _object(d.get("payload"))
        t = _time(d.get("timestamp"))
        if t is None:
            continue
        if p.get("type") in ("function_call", "custom_tool_call") and d.get("type") == "response_item":
            args = _object(p.get("arguments")) if p.get("type") == "function_call" else _object(p.get("input"))
            tools.append(tool_class(str(p.get("name") or ""), args))
        elif d.get("type") == "session_meta":
            yield t, None, None, None
        elif d.get("type") == "event_msg" and p.get("type") == "token_count":
            info = _object(p.get("info"))
            total = _count(info.get("total_token_usage"), "total_tokens")
            if total is None or total == cumulative:
                continue  # rate limits and context estimates repeat the same cumulative usage
            delta = total - cumulative if total > cumulative else total
            cumulative = total
            last = info.get("last_token_usage")
            if delta and _count(last, "total_tokens") == delta:
                yield t, _count(last, "input_tokens"), delta, tuple(tools)
            elif delta:
                # A cumulative jump can cover multiple replies. It establishes history, without a call count.
                yield t, None, None, None
            tools.clear()


def _muse_envelopes(path):
    for frame in _records(path):
        if "retained_frame" in frame:
            for child in map(_object, frame.get("children") or []):
                yield _object(child.get("record_json"))
        else:
            yield frame


def _muse(path):
    calls = []
    response = ""
    tools = {}
    for d in _muse_envelopes(path):
        t = _time(d.get("recorded_at"), 1_000_000)
        if t is None:
            continue
        p = _object(d.get("payload"))
        event = _object(p.get("event"))
        kind = event.get("kind")
        rid = event.get("response_id")
        if kind == "model_response_created":
            response = rid or ""
        elif kind == "assistant_message_committed" and rid:
            tools.setdefault(rid, [])
        elif kind == "assistant_tool_calls_committed" and rid:
            tools.setdefault(rid, []).extend(tool_class(str(b.get("name") or ""), _object(b.get("args")))
                                             for b in map(_object, event.get("tool_calls") or ()))
        elif kind == "model_completed":
            usage = event.get("usage")
            cin, cout = _count(usage, "input_tokens"), _count(usage, "output_tokens")
            if cin is not None and cout is not None and cin + cout:
                calls.append((t, cin, cin + cout, response))
            response = ""
        if not calls:
            yield t, None, None, None  # earlier envelopes establish the session's age
    for t, cin, total, rid in calls:
        yield t, cin, total, tuple(tools[rid]) if rid in tools else None


def _opencode(session, since, until):
    from opencode_store import connect_ro, message_source
    try:
        with closing(connect_ro(timeout=2)) as con:
            layout, table, where = message_source(con)
            first = con.execute(f"SELECT min(time_created) FROM {table} WHERE session_id=?", (session,)).fetchone()[0]
            if (t := _time(first, 1000)) is not None:
                yield t, None, None, None
            ceiling = int(until.timestamp() * 1000)
            floor = int(since.timestamp() * 1000)
            if layout == "v2":  # each assistant row records one step in this store
                for stamp, data, mid in con.execute(
                        "SELECT time_created, data, id FROM session_message WHERE session_id=? "
                        "AND type='assistant' AND time_created>=? AND time_created<?", (session, floor, ceiling)):
                    parts = con.execute("SELECT data FROM session_part WHERE session_id=? AND message_id=? AND type='tool'",
                                        (session, mid))
                    call = _opencode_call(stamp, _object(data).get("tokens"), tuple(_opencode_tool(_object(p)) for p, in parts))
                    if call is not None:
                        yield call
                return
            # Each step-finish row is one provider reply. The v1 assistant's own counters can overwrite earlier steps.
            rows = con.execute(
                f"SELECT p.time_created, p.data, m.id FROM {table} m JOIN part p ON p.message_id=m.id "
                f"WHERE m.session_id=?{where} AND p.time_created>=? AND p.time_created<? ORDER BY m.id, p.id",
                (session, floor, ceiling))
            calls = []
            tools = []
            last_message = None
            for stamp, data, message in rows:
                if message != last_message:
                    tools.clear()
                    last_message = message
                part = _object(data)
                if part.get("type") == "tool":
                    tools.append(_opencode_tool(part))
                if part.get("type") != "step-finish":
                    continue
                call = _opencode_call(stamp, part.get("tokens"), tuple(tools))
                if call is not None:
                    calls.append(call)
                tools.clear()
            yield from calls
    except sqlite3.Error:
        return


def _opencode_tool(part):
    args = _object(part.get("state")).get("input")
    return tool_class(str(part.get("tool") or part.get("name") or ""), _object(args))


def _opencode_call(stamp, usage, tools):
    usage = _object(usage)
    cin, cout = _count(usage, "input"), _count(usage, "output")
    t = _time(stamp, 1000)
    if t is None or cin is None or cout is None:
        return None
    cache = usage.get("cache")
    context = cin + (_count(cache, "read") or 0) + (_count(cache, "write") or 0)
    total = _count(usage, "total") or context + cout + (_count(usage, "reasoning") or 0)
    return (t, context, total, tools) if total else None


def _unquote(value):
    if isinstance(value, str) and len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _google_tool(tc: dict) -> str:
    args = _object(tc.get("args"))
    norm = {}
    for k, v in args.items():
        norm[k] = _unquote(v)
    if "command" not in norm and "CommandLine" in norm:
        norm["command"] = norm["CommandLine"]
    if "path" not in norm and "Path" in norm:
        norm["path"] = norm["Path"]
    return tool_class(str(tc.get("name") or tc.get("tool_name") or ""), norm)


def _google(path):
    """Read Google Antigravity `transcript.jsonl` (durable, timestamped, and complete; `run.jsonl` lacks step
    timestamps and only covers shoal-launched turns). `input_tokens` excludes `cache_read_tokens`; cumulative
    `result` lines are never counted as calls. Repeated `step_index` entries merge under their first timestamp
    with the latest token counts and tool calls."""
    calls: dict = {}
    order = []
    for n, d in enumerate(_records(path)):
        if d.get("event") == "result" or str(d.get("type") or "").upper() == "RESULT":
            continue
        t = _time(d.get("created_at"))
        if t is None:
            continue
        cin, cr, cout = _count(d, "input_tokens"), _count(d, "cache_read_tokens"), _count(d, "output_tokens")
        if cin is None and cr is None and cout is None:
            yield t, None, None, None
            continue
        new, cached, out = cin or 0, cr or 0, cout or 0
        context = new + cached
        total = context + out
        if not total:
            yield t, None, None, None
            continue
        tools = tuple(_google_tool(tc) for tc in (d.get("tool_calls") or ()) if isinstance(tc, dict))
        idx = d.get("step_index")
        key = idx if type(idx) is int else ("row", n)
        if key in calls:
            calls[key] = (calls[key][0], context, total, tools)
        else:
            calls[key] = (t, context, total, tools)
            order.append(key)
    for key in order:
        yield calls[key]


def _usage(harness, session, since, until):
    from reconcile import transcript
    if harness in ("codex", "muse", "google"):
        path = transcript(harness, session)
        if path and os.path.getmtime(path) < since.timestamp():
            yield _time(os.path.getmtime(path)), None, None, None  # unread: its last record is before the window
        elif path:
            yield from {"codex": _codex, "muse": _muse, "google": _google}[harness](path)
    elif harness == "opencode":
        yield from _opencode(session, since, until)


def sessions(groups, since, until) -> list[dict]:
    """Tracked local sessions with measured usage in the window, or an explicit unmeasured row. A session whose
    records all lie outside the window was idle that day and is left out."""
    from roles import is_local
    from standalone import load_standalone
    owners = {}
    for spec in groups.values():
        for role in spec.roles:
            harness = role.ecosystem
            if harness not in PROVIDERS or not is_local(role, spec):
                continue
            sessions = {role.session} if role.session else set()
            for generation in spec.generations:
                end = _time(generation.get("ended_utc"))
                past = (generation.get("sessions") or {}).get(role.slug)
                if past and (end is None or end >= since):
                    sessions.add(past)
            for session in sorted(sessions):
                owners[harness, session] = {"shoal": spec.sid, "slug": role.slug, "name": role.slug, "kind": "role"}

    for entry in load_standalone(raw=True):
        harness = entry.get("harness")
        session = entry.get("session")
        if session and harness in PROVIDERS and not entry.get("host"):
            owners.setdefault((harness, session), {"name": entry.get("label") or session[:8], "kind": "standalone"})

    rows = []
    for (harness, session), owner in sorted(owners.items()):
        calls = []
        first = True
        seen = active = False
        try:
            for record in _usage(harness, session, since, until):
                t, _, tokens, _ = record
                seen = True
                active = active or since <= t < until
                if t < since:
                    first = False
                elif t < until and tokens is not None:
                    calls.append(record)
        except OSError:
            pass  # a session can be pruned between finding its store and reading it
        if seen and not active:
            continue
        calls.sort(key=lambda c: c[0])
        row = {"id": session, "harness": harness, "unit": "tokens", "measured": bool(calls), **owner}
        if calls:
            row.update(spend_metrics(calls, first))
        rows.append(row)
    return rows
