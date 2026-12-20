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


def _codex_parts(path):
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
            yield t, None, None, None, 0, 0, None
        elif d.get("type") == "event_msg" and p.get("type") == "token_count":
            info = _object(p.get("info"))
            total = _count(info.get("total_token_usage"), "total_tokens")
            if total is None or total == cumulative:
                continue  # rate limits and context estimates repeat the same cumulative usage
            delta = total - cumulative if total > cumulative else total
            cumulative = total
            last = info.get("last_token_usage")
            if delta and _count(last, "total_tokens") == delta:
                inp = _count(last, "input_tokens")
                cached = _count(last, "cached_input_tokens") or 0
                if inp is None:
                    yield t, None, None, None, 0, 0, tuple(tools)
                else:
                    cached = min(cached, inp)
                    yield t, inp - cached, cached, max(0, delta - inp), 0, 0, tuple(tools)
            elif delta:
                # A cumulative jump can cover multiple replies. It establishes history, without a call count.
                yield t, None, None, None, 0, 0, None
            tools.clear()


def _collapse(parts):
    for t, new, cached, out, w1h, w5m, tools in parts:
        if new is None:
            yield t, None, None, None
        else:
            context = new + cached
            yield t, context, context + out, tools


def _codex(path):
    yield from _collapse(_codex_parts(path))


def _muse_envelopes(path):
    for frame in _records(path):
        if "retained_frame" in frame:
            for child in map(_object, frame.get("children") or []):
                yield _object(child.get("record_json"))
        else:
            yield frame


def _muse_parts(path):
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
                cached = _count(usage, "cache_read_tokens") or _count(usage, "cached_tokens") or 0
                cached = min(cached, cin)
                calls.append((t, cin - cached, cached, cout, response))
            response = ""
        if not calls:
            yield t, None, None, None, 0, 0, None  # earlier envelopes establish the session's age
    for t, new, cached, cout, rid in calls:
        yield t, new, cached, cout, 0, 0, tuple(tools[rid]) if rid in tools else None


def _muse(path):
    yield from _collapse(_muse_parts(path))


def _opencode_parts(session, since, until):
    from opencode_store import connect_ro, message_source
    try:
        with closing(connect_ro(timeout=2)) as con:
            layout, table, where = message_source(con)
            first = con.execute(f"SELECT min(time_created) FROM {table} WHERE session_id=?", (session,)).fetchone()[0]
            if (t := _time(first, 1000)) is not None:
                yield t, None, None, None, 0, 0, None
            ceiling = int(until.timestamp() * 1000)
            floor = int(since.timestamp() * 1000)
            if layout == "v2":  # each assistant row records one step in this store
                for stamp, data, mid in con.execute(
                        "SELECT time_created, data, id FROM session_message WHERE session_id=? "
                        "AND type='assistant' AND time_created>=? AND time_created<?", (session, floor, ceiling)):
                    parts = con.execute("SELECT data FROM session_part WHERE session_id=? AND message_id=? AND type='tool'",
                                        (session, mid))
                    call = _opencode_call_parts(stamp, _object(data).get("tokens"),
                                                tuple(_opencode_tool(_object(p)) for p, in parts))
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
                call = _opencode_call_parts(stamp, part.get("tokens"), tuple(tools))
                if call is not None:
                    calls.append(call)
                tools.clear()
            yield from calls
    except sqlite3.Error:
        return


def _opencode(session, since, until):
    yield from _collapse(_opencode_parts(session, since, until))


def _opencode_tool(part):
    args = _object(part.get("state")).get("input")
    return tool_class(str(part.get("tool") or part.get("name") or ""), _object(args))


def _opencode_call_parts(stamp, usage, tools):
    usage = _object(usage)
    cin, cout = _count(usage, "input"), _count(usage, "output")
    t = _time(stamp, 1000)
    if t is None or cin is None or cout is None:
        return None
    cache = usage.get("cache")
    cached = _count(cache, "read") or 0
    cw = _count(cache, "write") or 0
    reasoning = _count(usage, "reasoning") or 0
    new = cin + cw
    out = cout + reasoning
    context = new + cached
    total = _count(usage, "total") or context + out
    if not total:
        return None
    return (t, new, cached, max(out, total - context), 0, 0, tools)


def _opencode_call(stamp, usage, tools):
    call = _opencode_call_parts(stamp, usage, tools)
    if call is None:
        return None
    t, new, cached, out, _, _, ctools = call
    context = new + cached
    return (t, context, context + out, ctools)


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


def _google_parts(path):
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
            yield t, None, None, None, 0, 0, None
            continue
        new, cached, out = cin or 0, cr or 0, cout or 0
        if not (new + cached + out):
            yield t, None, None, None, 0, 0, None
            continue
        tools = tuple(_google_tool(tc) for tc in (d.get("tool_calls") or ()) if isinstance(tc, dict))
        idx = d.get("step_index")
        key = idx if type(idx) is int else ("row", n)
        if key in calls:
            calls[key] = (calls[key][0], new, cached, out, 0, 0, tools)
        else:
            calls[key] = (t, new, cached, out, 0, 0, tools)
            order.append(key)
    for key in order:
        yield calls[key]


def _google(path):
    yield from _collapse(_google_parts(path))


def _usage_parts(harness, session, since, until):
    from reconcile import transcript
    if harness in ("codex", "muse", "google"):
        path = transcript(harness, session)
        if path and os.path.getmtime(path) < since.timestamp():
            yield _time(os.path.getmtime(path)), None, None, None, 0, 0, None
        elif path:
            yield from {"codex": _codex_parts, "muse": _muse_parts, "google": _google_parts}[harness](path)
    elif harness == "opencode":
        yield from _opencode_parts(session, since, until)


def _usage(harness, session, since, until):
    yield from _collapse(_usage_parts(harness, session, since, until))


def role_sessions(spec, slug: str, since) -> set[str]:
    """Session ids held by `slug` in `spec` that may overlap `[since, ...)`."""
    role = spec.role(slug)
    out = {role.session} if role is not None and role.session else set()
    for generation in getattr(spec, "generations", None) or ():
        end = _time(generation.get("ended_utc"))
        past = (generation.get("sessions") or {}).get(slug)
        if past and (end is None or end >= since):
            out.add(past)
    return out


def _claude_paths(sids: set[str], since) -> list[str]:
    import glob
    from context_cost import claude_dirs
    paths: dict[str, str] = {}
    for d in claude_dirs():
        for sid in sids:
            pat = f"{sid}*.jsonl" if len(sid) == 8 else f"{sid}.jsonl"
            for f in glob.glob(os.path.join(d, "projects", "*", pat)):
                paths[os.path.realpath(f)] = f
            sub_pat = f"{sid}*" if len(sid) == 8 else sid
            for f in glob.glob(os.path.join(d, "projects", "*", sub_pat, "subagents", "**", "*.jsonl"), recursive=True):
                paths[os.path.realpath(f)] = f
    out = []
    for rp, f in sorted(paths.items()):
        try:
            if os.path.getmtime(f) >= since.timestamp():
                out.append(rp)
        except OSError:
            continue
    return out


def role_usage(spec, slug: str, since, until) -> dict | None:
    """Measure what `slug`'s local sessions spent in `[since, until)` across every provider, using the same readers
    the spend snapshot uses. Returns None when the role is not local (or absent), `{"calls": 0}` when no call was
    measured in the window, else `{new, cached, output, calls, minutes}` (plus optional `w1h`, `w5m`)."""
    from roles import is_local
    role = spec.role(slug)
    if role is None or not is_local(role, spec):
        return None
    sids = role_sessions(spec, slug, since)
    if not sids:
        return {"calls": 0}
    new = cached = output = w1h = w5m = calls = 0
    first_t = last_t = None
    harness = role.ecosystem
    if harness == "claude":
        from context_cost import read_session
        for path in _claude_paths(sids, since):
            found, _ = read_session(path, since, until)
            for c in found:
                t, _, read, cw1h, cw5m, cin, out, _ = c
                new += cin + cw1h + cw5m
                cached += read
                output += out
                w1h += cw1h
                w5m += cw5m
                calls += 1
                first_t = t if first_t is None or t < first_t else first_t
                last_t = t if last_t is None or t > last_t else last_t
    elif harness in PROVIDERS:
        for sid in sorted(sids):
            try:
                for t, cnew, ccached, cout, cw1h, cw5m, _ in _usage_parts(harness, sid, since, until):
                    if cnew is None or not (since <= t < until):
                        continue
                    new += cnew
                    cached += ccached
                    output += cout
                    w1h += cw1h
                    w5m += cw5m
                    calls += 1
                    first_t = t if first_t is None or t < first_t else first_t
                    last_t = t if last_t is None or t > last_t else last_t
            except OSError:
                continue
    else:
        return {"calls": 0}
    if not calls:
        return {"calls": 0}
    minutes = round((last_t - first_t).total_seconds() / 60, 2) if first_t and last_t else 0.0
    out = {"new": new, "cached": cached, "output": output, "calls": calls, "minutes": minutes}
    if w1h:
        out["w1h"] = w1h
    if w5m:
        out["w5m"] = w5m
    return out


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
