"""The opencode message store as shoal reads it (read-only), across store versions.

opencode 1.x keeps messages in `message` (session_id, time_created, data). opencode 2.x
migrates the store in place on first start: it copies them into `session_message`
(session_id, type, seq, time_created, data) beside `session_v2`, and keeps the 1.x tables,
which then stop growing. A reader that kept querying `message` after the upgrade would see
a quiet world forever, so every reader asks this module which table to use.

In a 2.x store a failed provider send is an `assistant` row whose data carries an `error`
object; `user` rows are excluded because a person quoting an error message is not an error.
"""
from __future__ import annotations

import os
import sqlite3


def db_path() -> str:
    """`$OPENCODE_DB` (honoured by opencode 2.x as well), else the default store."""
    return os.environ.get("OPENCODE_DB") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db")


def connect_ro(path: str = "", timeout: float = 20) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path or db_path()}?mode=ro", uri=True, timeout=timeout)


def layout(con: sqlite3.Connection) -> str:
    """"v2" when the 2.x session tables exist, else "v1"."""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return "v2" if {"session_v2", "session_message"} <= tables else "v1"


def message_source(con: sqlite3.Connection) -> tuple[str, str, str]:
    """(layout, table, extra WHERE clause starting with AND, or "") for message scans."""
    lay = layout(con)
    if lay == "v2":
        return lay, "session_message", " AND type != 'user'"
    return lay, "message", ""


QUESTION_TOOL = "question"
_TOOL_DONE = ("completed", "error")


def _tool_part(data: str) -> tuple[str, str, str]:
    """(tool name, state status, first question text) of a tool part's JSON, in either store's form: a 1.x part names
    its tool in `tool`, a 2.x session part in `name`; a 2.x part also stamps `time.completed` once the call returns."""
    import json
    try:
        d = json.loads(data)
    except ValueError:
        return "", "", ""
    if not isinstance(d, dict):
        return "", "", ""
    st = d.get("state") if isinstance(d.get("state"), dict) else {}
    status = str(st.get("status") or "")
    if isinstance(d.get("time"), dict) and d["time"].get("completed"):
        status = status or "completed"
    inp = st.get("input") if isinstance(st.get("input"), dict) else {}
    qs = inp.get("questions") if isinstance(inp.get("questions"), list) else []
    text = str((qs[0] or {}).get("question") or "") if qs and isinstance(qs[0], dict) else ""
    return str(d.get("tool") or d.get("name") or ""), status, text


def open_question(session_id: str, path: str = "") -> str | None:
    """The question an OpenCode session holds open now: its newest assistant message calls the `question` tool and that
    call has not returned (its state is neither completed nor error). Returns the question's text ("" when it has none
    readable), or None when no question is open or the store cannot be read. The turn runs on while the question waits,
    so the server says busy throughout (measured 2026-12-13: a role recorded a merge ask, put it to the maintainer
    through this tool and read working, not Needs you, for the 6.5 min until the answer)."""
    p = path or db_path()
    if not session_id or not os.path.isfile(p):
        return None
    try:
        con = connect_ro(p, timeout=5)
    except sqlite3.Error:
        return None
    try:
        if layout(con) == "v2":
            row = con.execute("SELECT id FROM session_message WHERE session_id=? AND type='assistant' "
                              "ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()
            rows = con.execute("SELECT data FROM session_part WHERE session_id=? AND message_id=? AND type='tool'",
                               (session_id, row[0])).fetchall() if row else []
        else:
            row = con.execute("SELECT id FROM message WHERE session_id=? AND json_extract(data, '$.role')='assistant' "
                              "ORDER BY time_created DESC LIMIT 1", (session_id,)).fetchone()
            rows = con.execute("SELECT data FROM part WHERE message_id=?", (row[0],)).fetchall() if row else []
    except sqlite3.Error:
        return None
    finally:
        con.close()
    for (data,) in rows:
        name, status, text = _tool_part(data)
        if name == QUESTION_TOOL and status not in _TOOL_DONE:
            return text
    return None
