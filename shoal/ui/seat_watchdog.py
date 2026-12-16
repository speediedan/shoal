#!/usr/bin/env python3
"""Watchdog for saved standalone seats (docs/handover.md, "Watchdog"): the safety net behind a seat's own wake path.

    shoal ui watchdog [<label|job>] [--mode on|off|auto] [--list] [--once] [--dry-run]

A seat's own mail watch (a harness task, or an external timer for a headless seat) is what normally wakes it. When that
path fails nothing else did: a seat's watcher that died, or a harness that stopped answering, left the seat silent until
the maintainer noticed (2026-12-11, the OpenCode operator seat: an hour with no reply). The UI feeder runs this pass about
every 5 minutes, with no model calls, for every local saved seat it covers (registry `watchdog`: `on`, `off`, or `auto`
= on for this host's operator seats, `[offline] operator_seats`), and does three checks:

  1. **mail**: messages to `ext:<label>` in this host's shoals that arrived after the seat's last recorded activity and
     have waited at least MAIL_GRACE_MIN: the seat's own mail watch did not deliver them. The seat is woken with them,
     between its turns, once per message (`handoff_flow.wake_seat`). A message of kind `note` wakes nobody by itself.
  2. **hung**: a turn that has run HANG_MIN with no activity in the seat's transcript or message store. The seat's row
     needs you (state `watchdog`) until the turn ends; nothing is stopped for it.
  3. **down**: the seat's harness has not answered a status probe for DOWN_MIN. Its row needs you until it answers;
     mail that arrived meanwhile is delivered by the mail check once it does.

Each limit is a host setting in minutes (`[watchdog] mail_grace_min`, `hang_min`, `down_min`). The state is the
registry entry's `watchdog_state`: `woke` (message ids already delivered), `busy_since`, `down_since` and `alert`.
"""
from __future__ import annotations

import datetime
import glob
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
for _p in (PKG, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

MODES = ("auto", "on", "off")
MAIL_GRACE_MIN = 15  # a seat's own mail watch wakes within minutes: a quarter hour past that is a missed delivery
HANG_MIN = 45        # longer than any foreground tool call a harness allows (Claude's Bash tops out at 10 minutes)
DOWN_MIN = 10
WOKE_KEEP = 200      # message ids remembered as delivered
TEXT_MAX = 300       # characters of each message quoted in the wake

WAKE = ("WATCHDOG (shoal ui watchdog): {n} message(s) to ext:{label} have waited at least {grace} min with no activity "
        "in this session since they arrived, so your own mail watch did not deliver them. Read each in full "
        "(`shoal show --shoal <id> --slug ext:{label}`), act on them, and check that your mail watch is running.\n\n{lines}")


def _host_min(key: str, default: int) -> int:
    import config
    v = (config.file_values().get("watchdog") or {}).get(key)
    try:
        return int(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def now_iso(t: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(time.time() if t is None else t, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _ts(s: str) -> float | None:
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def label_of(e: dict) -> str:
    return e.get("label") or str(e.get("session", ""))[:12]


def enabled(e: dict) -> bool:
    """`watchdog` on or off as set; `auto` (or unset) covers this host's operator seats only."""
    mode = e.get("watchdog") or "auto"
    if mode in ("on", "off"):
        return mode == "on"
    import handover
    return handover.is_operator(e)


def last_activity(e: dict) -> float | None:
    """Epoch seconds of the seat's last recorded activity (a transcript write, a message stored), None when unreadable:
    Claude's transcript, OpenCode's message store, Muse's and Codex's session files."""
    import config
    fake = config.env("FAKE_SEAT_ACTIVITY")  # tests: '{"<label>": <epoch seconds>}'
    if fake:
        import json as _json
        v = _json.loads(fake).get(label_of(e))
        return None if v is None else float(v)
    harness, session = e.get("harness") or "", e.get("session") or ""
    try:
        if harness == "claude":
            import health
            path = health.claude_transcript(session)
            return os.path.getmtime(path) if path else None
        if harness == "opencode":
            import opencode_store as store
            con = store.connect_ro(timeout=5)
            try:
                _lay, table, _extra = store.message_source(con)
                cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
                col = "time_updated" if "time_updated" in cols else "time_created"
                row = con.execute(f"SELECT MAX({col}) FROM {table} WHERE session_id=?", (session,)).fetchone()
            finally:
                con.close()
            return row[0] / 1000 if row and row[0] else None
        if harness in ("muse", "codex"):
            import importlib
            age = importlib.import_module({"muse": "muse", "codex": "codex_harness"}[harness]).activity_age(session)
            return None if age is None else time.time() - float(age)
    except Exception:  # noqa: BLE001 - unreadable activity is no evidence either way
        return None
    return None


def probe(e: dict, rows: list[dict] | None = None) -> str:
    """The seat's turn word: working, idle, attached, QUESTION, dead ... or `unknown` when its harness did not answer."""
    import ui_herdr
    if rows is None and e.get("harness") == "claude":
        import ui_status
        rows = ui_status.claude_rows()
    return ui_herdr.standalone_state(e, rows or [])[0]


def seat_mail(label: str) -> list[dict]:
    """Messages to `ext:<label>` in this host's live shoals, oldest first: {ts, id, by, text, sid}."""
    import config
    from ledger import Ledger, View
    from roles import ShoalSpec
    out = []
    for path in sorted(glob.glob(os.path.join(config.ledger_dir(), "shoals", "*", "shoal.json"))):
        try:
            spec = ShoalSpec.load(path)
            if getattr(spec, "retired_utc", ""):
                continue
            view = View(Ledger(spec.sid, root=spec.ledger_dir, sync=False), spec)
            for m in view.msgs_to(f"ext:{label}"):
                if m.get("to") == f"ext:{label}":  # not a broadcast to every role
                    out.append({"ts": m.get("ts", ""), "id": m.get("id", ""), "by": m.get("by", ""),
                                "text": str(m.get("text") or ""), "sid": spec.sid, "kind": m.get("kind", "")})
        except Exception:  # noqa: BLE001 - one unreadable shoal never stops the others
            continue
    return sorted(out, key=lambda m: m["ts"])


def _alert(st: dict, kind: str, detail: str, now: float) -> str:
    """Raise an alert once per episode; returns the note ('' when it was already up)."""
    a = st.get("alert") or {}
    if a.get("kind") == kind:
        return ""
    st["alert"] = {"kind": kind, "since": now_iso(now), "detail": detail}
    return detail


def _clear(st: dict, kind: str) -> bool:
    if (st.get("alert") or {}).get("kind") == kind:
        st.pop("alert")
        return True
    return False


def step(e: dict, now: float | None = None, rows: list[dict] | None = None, mail=None, wake=None,
         dry_run: bool = False) -> list[str]:
    """One watchdog pass over one entry; returns its notes. Mutates `e["watchdog_state"]`. `mail(label)` and
    `wake(label, text)` default to `seat_mail` and `handoff_flow.wake_seat` (tests replace them)."""
    now = time.time() if now is None else now
    label = label_of(e)
    st = e.setdefault("watchdog_state", {})
    notes = []
    turn = probe(e, rows)
    act = last_activity(e)
    # down: the harness does not answer
    if turn == "unknown":
        st.setdefault("down_since", now_iso(now))
        since = _ts(st["down_since"]) or now
        if now - since >= _host_min("down_min", DOWN_MIN) * 60:
            n = _alert(st, "down", f"its {e.get('harness')} session has not answered a status probe since "
                                   f"{st['down_since']}: check the harness (server, sign-in, host)", now)
            if n:
                notes.append(f"{label}: watchdog: {n}")
        return notes  # nothing more can be read or delivered
    if st.pop("down_since", None) is not None and _clear(st, "down"):
        notes.append(f"{label}: watchdog: answering again")
    # hung: a turn with no activity
    if turn == "working":
        st.setdefault("busy_since", now_iso(now))
        hang = _host_min("hang_min", HANG_MIN) * 60
        busy = now - (_ts(st["busy_since"]) or now)
        quiet = act is None or now - act >= hang
        if busy >= hang and quiet:
            n = _alert(st, "hung", f"a turn has run {busy / 60:.0f} min with no activity"
                                   + (f" since {now_iso(act)}" if act is not None else "")
                                   + ": attach and check it, or stop it", now)
            if n:
                notes.append(f"{label}: watchdog: {n}")
        elif not quiet and _clear(st, "hung"):
            notes.append(f"{label}: watchdog: active again")
        return notes  # mail waits for the turn's end
    st.pop("busy_since", None)
    if _clear(st, "hung"):
        notes.append(f"{label}: watchdog: its turn ended")
    # mail its own watch did not deliver
    grace = _host_min("mail_grace_min", MAIL_GRACE_MIN) * 60
    woke = list(st.get("woke") or [])
    after = act or 0.0
    pending = []
    for m in (mail or seat_mail)(label):
        t = _ts(m["ts"])
        if t is None or m["id"] in woke or t <= after or now - t < grace:
            continue
        pending.append(m)
    if not [m for m in pending if m.get("kind") != "note"]:
        return notes  # a note alone wakes nobody: it goes with the next message that does
    lines = "\n".join(f"{m['ts']} {m['by']} [{m['id']}] ({m['sid']}): {m['text'][:TEXT_MAX]}" for m in pending)
    text = WAKE.format(n=len(pending), label=label, grace=grace // 60, lines=lines)
    if dry_run:
        notes.append(f"{label}: watchdog: would wake it with {len(pending)} undelivered message(s)")
        return notes
    if wake is None:
        import handoff_flow
        wake = handoff_flow.wake_seat
    res = wake(label, text)
    if str(res).startswith("woken"):
        st["woke"] = (woke + [m["id"] for m in pending])[-WOKE_KEEP:]
        st["last_wake"] = now_iso(now)
        notes.append(f"{label}: watchdog: woke it with {len(pending)} undelivered message(s) ({res})")
    else:
        notes.append(f"{label}: watchdog: {len(pending)} undelivered message(s), {res}; retried next pass")
    return notes


def tick(dry_run: bool = False) -> list[str]:
    """One pass over the registry (the feeder calls it): every covered local entry; save what changed."""
    import ui_herdr
    entries = ui_herdr.load_standalone(raw=True)
    covered = [e for e in entries if not e.get("host") and not e.get("dismissed") and e.get("session") and enabled(e)]
    if not covered:
        return []
    rows = None
    if any(e.get("harness") == "claude" for e in covered):
        try:
            import ui_status
            rows = ui_status.claude_rows()
        except Exception:  # noqa: BLE001 - a Claude seat then reads unknown for this pass
            rows = []
    notes, changed = [], False
    for e in covered:
        before = repr(e)
        try:
            notes += step(e, rows=rows, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 - one entry never stops the pass
            notes.append(f"{label_of(e)}: watchdog check failed ({str(exc)[:80]})")
        changed = changed or repr(e) != before
    if changed and not dry_run:
        ui_herdr.save_standalone(entries)
    return notes


def describe(e: dict) -> str:
    st = e.get("watchdog_state") or {}
    a = st.get("alert") or {}
    return (f"{label_of(e):<32} {str(e.get('harness')):<8} watchdog {e.get('watchdog') or 'auto':<4} "
            f"({'covered' if enabled(e) else 'not covered'})"
            + (f"  ALERT {a.get('kind')} since {a.get('since')}: {a.get('detail')}" if a else "")
            + (f"  last wake {st['last_wake']}" if st.get("last_wake") else ""))


def cmd_watchdog(a) -> int:
    import ui_herdr
    if a.once:
        for n in tick(dry_run=a.dry_run):
            print(n)
        return 0
    entries = ui_herdr.load_standalone(raw=True)
    if a.list or not a.target:
        for x in entries:
            if not x.get("host"):
                print(describe(x))
        return 0
    import handover
    e = handover.find(entries, a.target)
    if e is None:
        print(f"ui watchdog: no saved local session named {a.target!r} (`shoal ui pick --save` first)")
        return 2
    if a.mode:
        if a.dry_run:
            print(f"[dry-run] {label_of(e)}: watchdog {a.mode}")
            return 0
        e["watchdog"] = a.mode
        if not enabled(e):
            e.pop("watchdog_state", None)
        ui_herdr.save_standalone(entries)
    print(describe(e))
    return 0
