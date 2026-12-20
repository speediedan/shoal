"""Read local per-call usage for the spend snapshot. Quota percentages cannot supply call counts."""

from __future__ import annotations

import datetime as dt
import glob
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


def _google_chat(path):
    """The session header and message stream for a current journal or its legacy JSON form."""
    if path.endswith(".json"):
        try:
            with open(path, errors="replace") as fh:
                doc = _object(json.load(fh))
        except (OSError, ValueError):
            return {}, iter(())
        return doc, iter(doc.get("messages") or [])
    records = _records(path)
    return next(records, {}), records


def _google(path, session):
    doc, records = _google_chat(path)
    if doc.get("sessionId") != session:
        return
    if (t := _time(doc.get("startTime"))) is not None:
        yield t, None, None, None
    replies = {}
    for d in records:
        d = _object(d)
        mid = d.get("id")
        if d.get("type") == "gemini" and mid:
            replies[mid] = d
        elif d.get("type") == "message_update" and mid in replies:
            replies[mid].update(_object(d.get("updates")))
        elif (t := _time(d.get("timestamp"))) is not None:
            yield t, None, None, None
    for d in replies.values():
        t = _time(d.get("timestamp"))
        usage = d.get("tokens")
        total = _count(usage, "total")
        if t is not None and total:
            tools = tuple(tool_class(str(b.get("name") or ""), _object(b.get("args")))
                          for b in map(_object, d.get("toolCalls") or ()))
            yield t, _count(usage, "input"), total, tools


def _google_paths(since, until):
    """Gemini CLI sessions live outside Shoal's role roster. Discover their ids from the chat headers."""
    root = os.path.join(os.environ.get("GEMINI_CLI_HOME") or os.path.expanduser("~"), ".gemini", "tmp")
    paths = set(glob.glob(os.path.join(root, "*", "chats", "session-*.json*")))
    out = {}
    for path in sorted(paths):
        if path.endswith(".json") and path + "l" in paths:
            continue  # the migrated journal includes the legacy file's messages
        try:
            if os.path.getmtime(path) < since.timestamp():
                continue
        except OSError:
            continue
        doc, records = _google_chat(path)
        if path.endswith(".jsonl"):
            records.close()
        session = doc.get("sessionId")
        start = _time(doc.get("startTime"))
        if isinstance(session, str) and session and (start is None or start < until):
            out.setdefault(session, []).append(path)
    return out


def _usage(harness, session, since, until, google_paths):
    from reconcile import transcript
    if harness in ("codex", "muse"):
        path = transcript(harness, session)
        if path and os.path.getmtime(path) >= since.timestamp():
            yield from (_codex(path) if harness == "codex" else _muse(path))
    elif harness == "opencode":
        yield from _opencode(session, since, until)
    elif harness == "google":
        for path in google_paths:
            yield from _google(path, session)


def sessions(groups, since, until) -> list[dict]:
    """Tracked local sessions with measured usage in the window, or an explicit unmeasured row."""
    from roles import is_local
    from standalone import load_standalone
    owners = {}
    for spec in groups.values():
        for role in spec.roles:
            harness = "google" if role.ecosystem == "gemini" else role.ecosystem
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
        if harness == "gemini":
            harness = "google"
        if session and harness in PROVIDERS and not entry.get("host"):
            owners.setdefault((harness, session), {"name": entry.get("label") or session[:8], "kind": "standalone"})

    google = _google_paths(since, until)
    for session in google:
        owners.setdefault(("google", session), {"name": session[:8], "kind": "standalone"})

    rows = []
    for (harness, session), owner in sorted(owners.items()):
        calls = []
        first = True
        try:
            for record in _usage(harness, session, since, until, google.get(session, ())):
                t, _, tokens, _ = record
                if t < since:
                    first = False
                elif t < until and tokens is not None:
                    calls.append(record)
        except OSError:
            pass  # a session can be pruned between finding its store and reading it
        calls.sort(key=lambda c: c[0])
        row = {"id": session, "harness": harness, "unit": "tokens", "measured": bool(calls), **owner}
        if calls:
            row.update(spend_metrics(calls, first))
        rows.append(row)
    return rows
