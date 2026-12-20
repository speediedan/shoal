"""Stored interactive sessions for the picker, through read-only local harness APIs.

Listing never starts or resumes a session, takes its lock, or requests a model turn.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.dirname(HERE), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402


def _list(argv: list[str], env: dict, method: str, params: dict, timeout: float = 10) -> dict:
    """Initialize a short-lived stdio server, issue one list request, and reap its process group."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         env=env, start_new_session=True)
    replies: queue.Queue = queue.Queue()

    def reader():
        try:
            for line in p.stdout:
                replies.put(json.loads(line))
        except (OSError, ValueError) as exc:
            replies.put(exc)
        finally:
            replies.put(EOFError("session listing server closed its output"))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout

    def send(value):
        p.stdin.write((json.dumps(value) + "\n").encode())
        p.stdin.flush()

    def call(n, method, params):
        send({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("session listing timed out")
            try:
                msg = replies.get(timeout=left)
            except queue.Empty:
                raise TimeoutError("session listing timed out") from None
            if isinstance(msg, Exception):
                raise RuntimeError(str(msg))
            if not isinstance(msg, dict):
                raise ValueError("session listing returned a non-object reply")
            if msg.get("id") != n:
                continue
            if "error" in msg:
                raise RuntimeError(str(msg["error"].get("message", "session listing failed")))
            result = msg.get("result", {})
            if not isinstance(result, dict):
                raise ValueError("session listing returned a non-object result")
            return result

    try:
        call(1, "initialize", {"clientInfo": {"name": "shoal", "version": "1"}})
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return call(2, method, params)
    finally:
        # The CLI may be a wrapper with a native child. Reap only the group we created.
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=2)
        p.stdin.close()
        thread.join(timeout=1)
        p.stdout.close()


def _google_summaries(root: str) -> dict[str, dict]:
    """Read-only lookup of `{conversation_id: {title, cwd, subagent}}` from `conversation_summaries.db`."""
    import sqlite3
    from urllib.parse import unquote, urlparse
    db = os.path.join(root, "conversation_summaries.db")
    if not os.path.isfile(db):
        return {}
    out: dict[str, dict] = {}
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2) as con:
            rows = con.execute(
                "SELECT conversation_id, title, workspace_uris, parent_conversation_id, nesting_depth "
                "FROM conversation_summaries"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return {}
    for cid, title, uris, parent, depth in rows:
        if not cid:
            continue
        cwd = ""
        if isinstance(uris, str) and uris.strip():
            try:
                parsed = json.loads(uris)
            except ValueError:
                parsed = [uris]
            if isinstance(parsed, list):
                for u in parsed:
                    if isinstance(u, str) and u.startswith("file://"):
                        cwd = unquote(urlparse(u).path)
                        break
        out[str(cid)] = {
            "title": str(title or "").strip(),
            "cwd": cwd,
            "subagent": bool(parent) or bool(depth),
        }
    return out


def _google_sessions() -> list[dict]:
    """The 100 most recently modified root Google Antigravity conversations on disk (no CLI invocation)."""
    import agy_harness as agy
    metas: dict[str, dict] = {}
    for _, root in agy.agy_homes():
        metas.update(_google_summaries(root))
    rows = sorted(agy.list_conversations(), key=lambda r: float(r.get("mtime") or 0.0), reverse=True)
    out: list[dict] = []
    for r in rows:
        cid = r.get("id") or ""
        if not cid:
            continue
        meta = metas.get(cid) or {}
        if meta.get("subagent"):
            continue
        e = {
            "harness": "google",
            "session": cid,
            "label": (meta.get("title") or cid[:12])[:40],
            "cwd": meta.get("cwd") or "",
            "state": "saved",
        }
        if r.get("account"):
            e["account"] = r["account"]
        out.append(e)
        if len(out) >= 100:
            break
    return out


def stored_sessions(harness: str) -> list[dict]:
    """The 100 most recently updated root sessions; for Codex, interactive threads and named headless ones."""
    if harness == "google":
        return _google_sessions()
    if harness == "codex":
        import codex_harness as backend
        name, args, method = "codex", ["app-server", "--stdio"], "thread/list"
        binary = config.env("CODEX_BIN") or name
        # omitted, sourceKinds means interactive sources only, which hides a seat `codex-new` made with `codex exec`
        params = {"limit": 100, "sortKey": "updated_at", "sourceKinds": ["cli", "vscode", "exec", "appServer"]}
    else:
        import muse as backend
        name, args, method = "muse", ["serve"], "session/list"
        binary = config.env("MUSE_BIN") or name
        params = {"limit": 100}
    env = config.tool_env(backend.turn_env())
    executable = shutil.which(binary, path=env["PATH"])
    if not executable:
        return []  # a harness that is not installed is not a failed provider
    if harness == "codex" and config.env("CODEX_HOME"):
        env["CODEX_HOME"] = config.env("CODEX_HOME")
    result = _list([executable, *args], env, method, params)
    out = []
    rows = result.get("data" if harness == "codex" else "sessions", [])
    if not isinstance(rows, list):
        raise ValueError("session listing returned a non-list page")
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("kind") == "subagent":
            continue
        if harness == "codex" and row.get("source") in ("exec", "appServer") and not row.get("name"):
            continue  # an unnamed headless run (a role turn, a matcher); `codex-new` names its seat
        sid = row.get("id" if harness == "codex" else "sessionId")
        if not sid:
            continue
        e = {"harness": harness, "session": sid, "label": str(row.get("name") or sid[:12])[:40],
             "cwd": row.get("cwd" if harness == "codex" else "workspaceRoot"), "state": "saved"}
        if row.get("modelId"):
            e["model"] = row["modelId"]
        out.append(e)
    return out
