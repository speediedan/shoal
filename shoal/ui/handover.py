#!/usr/bin/env python3
"""Context handover for standalone sessions (docs/handover.md): the same protocol shoal roles follow, for a session in
the viewer registry that is in no shoal.

    shoal ui handover <label|job> [--doc PATH] [--mode off|advise|auto] [--k N]     # set, and show
    shoal ui handover --list                                                       # every saved session

Opt-in per session (registry fields `doc`, `handover`, `handover_k`, `waiters`). The limit is the entry's `handover_k`,
else OPERATOR_K for an operator seat (`[offline] operator_seats`; host `[handover] operator_k`), else DEFAULT_K (host
`[handover] standalone_k`). The feeder checks each opted-in session about
every 5 minutes, with no model calls:
  1. **reset** (`auto`): past its limit and idle at its prompt (background tasks that are only its waiters, its
     declared `waiters` included, do not count: they stop with the reset), a session whose start doc meets the contract
     (`shoal doc-check`) is reset at once: `Backend.reset` starts a new conversation in the same seat whose first
     message is the start doc to resume from, retires the old one, and the registry follows the new session. There is
     no advise-then-refresh round trip (maintainer, 2026-11-11): a seat keeps its start doc current at every boundary.
  2. **advise**: in `advise` mode, or in `auto` when the doc fails its contract, the session gets ONE message (a
     turn): refresh the start doc, then end the turn. In `auto` the reset follows once the doc meets the contract.
`advise` stops after the advice (the maintainer resets by hand). A doc still failing after STALL_H hours is shown as
stalled. Opting in while past the limit starts at once.
"""
from __future__ import annotations

import datetime
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
for _p in (PKG, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

MODES = ("off", "advise", "auto")
# a standalone seat's limit, in thousands of tokens: 300k as a shoal role's, an operator seat's too (maintainer,
# 2026-12-09), each with its own host setting. Before, 500k, and an operator seat that kept a mail watcher was never reset
# (C74 ran at 535k on average and cost 13% of both hosts' spend overnight on 2026-12-09)
DEFAULT_K = 300
OPERATOR_K = 300
STALL_H = 3
ADVISE = ("HANDOVER (context {k}k, limit {lim}k): every cold turn re-reads about {k}k tokens. Refresh your start doc "
          "{doc} now so a fresh session can continue from it alone (current state, decisions taken, next steps) and "
          "update its `Last updated: <UTC>` line; `shoal doc-check {doc}` shows what is missing. Then end your turn "
          "with nothing mid-flight. {after}")
RESUME = ("Resume from your start doc {doc}: read it first, then continue from its current state and next steps. You "
          "are a fresh session after a context handover; nothing else carried over.")
RESUME_WAITERS = (" Your previous session's waiters ({waiters}) stopped with it: arm them again as your start doc says.")


def _host_k(key: str, default: int) -> int:
    import config
    v = (config.file_values().get("handover") or {}).get(key)
    try:
        return int(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def is_operator(e: dict) -> bool:
    """The entry is one of this host's operator seats (`[offline] operator_seats`, a bare label or `<label>@<this host>`)."""
    import socket
    import config
    here = socket.gethostname().split(".")[0]
    label = e.get("label") or ""
    for x in config.operator_seats():
        name, _, host = x.partition("@")
        if label and name.strip() == label and host.strip() in ("", here):
            return True
    return False


def limit_k(e: dict) -> int:
    """The entry's handover limit in thousands of tokens: its own `handover_k`, else the operator or standalone default."""
    if e.get("handover_k"):
        return int(e["handover_k"])
    return _host_k("operator_k", OPERATOR_K) if is_operator(e) else _host_k("standalone_k", DEFAULT_K)


def waiters(e: dict) -> tuple:
    """The seat's declared waiters (registry `waiters`): distinctive commands, such as its mail watcher's script, whose
    background tasks neither hold its wakes nor keep it from its handover."""
    w = e.get("waiters") or ()
    return tuple(str(x) for x in ([w] if isinstance(w, str) else w) if str(x).strip())


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_h(ts: str) -> float:
    try:
        t = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return 0.0
    return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() / 3600


def find(entries: list[dict], key: str) -> dict | None:
    """A local registry entry by label, job id or session id (prefix)."""
    for e in entries:
        if e.get("host"):
            continue
        if key in (e.get("label"), e.get("job")) or str(e.get("session", "")).startswith(key):
            return e
    return None


def context_k(e: dict) -> int | None:
    """The entry's current context in thousands of tokens (Claude and Google Antigravity), None when unknown."""
    import config
    fake = config.env("FAKE_CONTEXT")  # tests: '{"<label>": tokens}'
    if fake:
        import json as _json
        v = _json.loads(fake).get(e.get("label") or "")
        return None if v is None else int(v) // 1000
    harness = e.get("harness") or ""
    import context as _ctx
    if harness == "claude":
        from backends import claude_current
        t = _ctx.claude_tokens(claude_current(e["session"], e.get("job", "")))
    else:
        reader = _ctx.TOKEN_READERS.get(harness)
        t = reader(e.get("session") or "") if reader is not None and e.get("session") else None
    return None if t is None else t // 1000


def idle_row(e: dict) -> dict | None:
    """The harness row when the session is idle at its prompt with nothing in flight, else None. Background tasks that
    are only its waiters (`backends.work_holds`: job and CI waits, its declared `waiters`) or are proven over do not
    count, as for a role's wake: the reset stops them with the old job. A seat that keeps a mail watcher always has one
    task in flight, and before this was never reset (measured 2026-12-09: 634k against a 500k limit)."""
    if e.get("harness") != "claude":
        return None
    import health as _h
    import ui_status
    from backends import work_holds
    r = ui_status.claude_session(ui_status.claude_rows(), e["session"], e.get("job", ""))
    if r is None:
        return None
    busy = work_holds(r, _h.claude_job_state(r), e.get("label") or "", waiters(e))
    if _h.claude_liveness(r) != "idle" or busy or _h.claude_prompt_open(r, str(r.get("sessionId") or e["session"])):
        return None
    return r


def _pseudo(e: dict):
    """The minimum of a spec and a role the direct-wake delivery reads, for a session in no shoal: deliver directly
    (stop and resume an idle session)."""
    spec = types.SimpleNamespace(features={"health": {"direct_wake": "idle"}}, sid="standalone")
    role = types.SimpleNamespace(tag=e.get("label") or e["session"][:8], slug=e.get("label") or e["session"][:8],
                                 waiters=waiters(e))
    return spec, role


def follow(e: dict) -> bool:
    """After a delivery the harness may have moved the conversation to another job (a stopped and resumed Claude job
    whose conversation was cleared becomes a separate job, measured 2026-10-22): point the entry at the job that holds
    its current conversation."""
    if e.get("harness") != "claude":
        return False
    import ui_status
    from backends import claude_current, claude_holders
    cur = claude_current(e["session"], e.get("job", ""))
    # the live copy first: a stop+resume can leave the stopped job listed beside the one now holding the conversation
    r = next(iter(claude_holders(ui_status.claude_rows(), cur)), None)
    if r is not None and r.get("id") and r["id"] != e.get("job"):
        e["job"], e["session"] = str(r["id"]), cur
        return True
    return False


def step(e: dict, force: bool = False, dry_run: bool = False) -> str:
    """Advance one opted-in entry by at most one step; returns what happened ('' when nothing). Mutates `e`."""
    mode = e.get("handover") or "off"
    if mode not in ("advise", "auto") or not e.get("doc"):
        return ""
    lim = limit_k(e)
    st = e.setdefault("handover_state", {})
    k = context_k(e)
    label = e.get("label") or e["session"][:8]
    if st.get("step") == "launching":
        waits = _cut_short(e, st, label, dry_run)
        if waits is not None:
            return waits
        st = e.setdefault("handover_state", {})  # nothing was launched: start the handover again
    if st.get("step") == "reset":
        if k is not None and k < lim:
            e.pop("handover_state", None)  # the new session is under its limit: the handover is complete
            return f"{label}: handover complete ({k}k < {lim}k)"
        return ""
    if not st.get("step"):
        if k is None or k < lim:
            return ""
        if idle_row(e) is None and not force:
            return ""
        import startdoc as _sd
        if mode == "auto" and e.get("harness") == "claude" and _sd.check(e["doc"])["ok"]:
            # (other harnesses have no automatic reset yet: they get the advice, and the reset is done by hand)
            # no advise-then-refresh round trip (maintainer, 2026-11-11): a seat keeps its start doc current at every
            # boundary, so past its limit and idle it is handed over on the doc as it stands. Never mid-turn, forced or
            # not (an opt-in forces only the advice): a busy seat is reset by a later pass at its next idle moment
            if idle_row(e) is None:
                return f"{label}: past its limit ({k}k): its reset waits for an idle moment" if force else ""
            return _reset(e, label, dry_run)
        after = ("Shoal then hands you over to a fresh session on that doc." if mode == "auto"
                 else "The maintainer resets you on that doc.")
        text = ADVISE.format(k=k, lim=lim, doc=e["doc"], after=after)
        if dry_run:
            return f"{label}: would advise ({k}k past {lim}k)"
        from backends import get as get_backend
        try:
            be = get_backend(e["harness"])
            spec, role = _pseudo(e)
            ch = be.deliver(spec, role, e["session"], text) if hasattr(be, "deliver") else "unsupported"
        except Exception as exc:  # noqa: BLE001
            ch = f"FAILED ({str(exc)[:80]})"
        if ch.startswith(("deferred", "FAILED", "no-adapter", "unsupported")):
            return f"{label}: advice not delivered yet ({ch})"
        follow(e)
        e["handover_state"] = {"step": "advised", "at": now_iso(), "k": k}
        return f"{label}: advised ({k}k past {lim}k) via {ch}"
    if st.get("step") == "advised":
        if k is not None and k < lim:
            e.pop("handover_state", None)  # back under the limit (reset by hand, or compacted): nothing left to do
            return f"{label}: under its limit again ({k}k < {lim}k)"
        if mode != "auto":
            return ""
        import startdoc as _sd
        # advised only because its doc failed the contract: a doc that meets it now hands over (no freshness stamp)
        r = _sd.check(e["doc"])
        if not r["ok"]:
            if _age_h(st.get("at", "")) >= STALL_H and not st.get("stalled"):
                st["stalled"] = now_iso()
                return f"{label}: handover STALLED: the start doc still fails its contract: " + "; ".join(r["problems"])
            return ""
        if idle_row(e) is None:
            return ""  # still finishing its turn: reset at a quiet moment
        return _reset(e, label, dry_run)
    return ""


LAUNCH_SETTLE_S = 60   # a launch cut short can still list its new session this long after it began
LAUNCH_OWNER_S = 600   # and the process that marked it is given this long to finish


def mark_launch(e: dict) -> bool:
    """Save, before a replacement is launched, that this process is about to launch one. The registry names the new
    session only once the old one is verified stopped, about 25 s later: a feeder restarted in between (an upgrade does
    that) found the seat still past its limit and launched a second one, and both ran as the seat (measured 2026-12-19).
    False when the saved entry moved on, or another process's launch is marked: launch nothing then."""
    import ui_herdr
    now = next((x for x in ui_herdr.load_standalone(raw=True) if not x.get("host") and x.get("label") == e.get("label")
                and (x.get("harness"), x.get("session")) == (e.get("harness"), e.get("session"))), None)
    if now is None or _launching(now.get("handover_state") or {}):
        return False
    e["handover_state"] = {"step": "launching", "at": now_iso(), "from": e.get("job") or e["session"][:8],
                           "pid": os.getpid()}
    return ui_herdr.update_standalone(e, {"handover_state": e["handover_state"]})


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def _launching(st: dict) -> bool:
    """Is the process that marked this launch still at it?"""
    return (st.get("step") == "launching" and not st.get("failed")
            and _age_h(st.get("at", "")) * 3600 < LAUNCH_OWNER_S and _alive(st.get("pid")))


def _cut_short(e: dict, st: dict, label: str, dry_run: bool) -> str | None:
    """A launch was marked and never recorded. Its process may still be at it: wait. Otherwise take over the session it
    started, or, when it started none, return None: the caller begins again."""
    if _launching(st):
        return ""
    from backends import get as get_backend
    try:
        out = get_backend(e["harness"]).adopt(e["session"], label, st.get("at", ""), dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - never launch another while the first is unknown
        return f"{label}: a handover was cut short at {st.get('at')} and its new session could not be looked up ({str(exc)[:120]})"
    if out:
        return f"{label}: {out['did']}" if dry_run else _record(e, label, st.get("from", ""), out)
    if _age_h(st.get("at", "")) * 3600 < LAUNCH_SETTLE_S:
        return ""
    e.pop("handover_state", None)
    return None


def _record(e: dict, label: str, old: str, out: dict) -> str:
    e["session"], e["job"] = out["session"], out.get("job") or ""
    e["handover_state"] = {"step": "reset", "at": now_iso(), "from": old}
    if out.get("still_live"):
        e["handover_state"]["still_live"] = out["still_live"]  # shown by --list until someone stops them
    return f"{label}: handed over: {out['did']}"


def _reset(e: dict, label: str, dry_run: bool) -> str:
    """Reset the seat onto its start doc: a new conversation whose first message is the doc, the old one retired."""
    if dry_run:
        return f"{label}: would reset onto {e['doc']}"
    before = dict(e.get("handover_state") or {})
    if not mark_launch(e):
        return f"{label}: its saved entry changed, or another handover of it is running: not reset"
    old = e["handover_state"]["from"]
    from backends import UnsupportedError, get as get_backend
    try:
        prompt = RESUME.format(doc=e["doc"]) + (RESUME_WAITERS.format(waiters=", ".join(waiters(e))) if waiters(e) else "")
        out = get_backend(e["harness"]).reset(e["session"], prompt, label=label)
    except UnsupportedError as exc:
        e["handover_state"] = dict(before, stalled=now_iso())
        return f"{label}: reset unsupported ({exc}); reset it by hand on {e['doc']}"
    except Exception as exc:  # noqa: BLE001
        e["handover_state"]["failed"] = True  # the next pass takes over what it may have launched, else retries
        return f"{label}: reset FAILED ({str(exc)[:120]}); retried later"
    return _record(e, label, old, out)


def tick(dry_run: bool = False) -> list[str]:
    """One pass over the registry (the feeder calls it): advance every opted-in local entry; save what changed."""
    import ui_herdr
    entries = ui_herdr.load_standalone(raw=True)
    notes = []
    changed = False
    for e in entries:
        if e.get("host") or (e.get("handover") or "off") == "off":
            continue
        before = repr(e)
        try:
            n = step(e, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 - one entry never stops the pass
            n = f"{e.get('label')}: handover check failed ({str(exc)[:80]})"
        if n:
            notes.append(n)
        changed = changed or repr(e) != before
    if changed and not dry_run:
        ui_herdr.save_standalone(entries)
    return notes


def cmd_handover(a) -> int:
    import ui_herdr
    entries = ui_herdr.load_standalone(raw=True)
    if a.list or not a.target:
        for x in entries:
            if x.get("host"):
                continue
            k = context_k(x)
            st = x.get("handover_state") or {}
            print(f"{(x.get('label') or x['session'][:12]):<32} {x.get('harness'):<8} handover {x.get('handover') or 'off':<6} "
                  f"limit {limit_k(x)}k context {k if k is not None else '?'}k "
                  f"step {st.get('step') or '-'}{' STALLED' if st.get('stalled') else ''}"
                  f"{' OLD JOB STILL LIVE: ' + ', '.join(st['still_live']) if st.get('still_live') else ''}  doc {x.get('doc') or '-'}")
        return 0
    e = find(entries, a.target)
    if e is None:
        print(f"ui handover: no saved local session named {a.target!r} (`shoal ui pick --save` first)")
        return 2
    if a.doc:
        e["doc"] = os.path.abspath(os.path.expanduser(a.doc))
    if a.mode:
        e["handover"] = a.mode
        if a.mode == "off":
            e.pop("handover_state", None)
    if a.k:
        e["handover_k"] = int(a.k)
    if getattr(a, "waiter", None):
        e["waiters"] = [] if a.waiter == ["-"] else list(dict.fromkeys(w.strip() for w in a.waiter if w.strip()))
        if not e["waiters"]:
            e.pop("waiters")
    if (e.get("handover") or "off") != "off" and not e.get("doc"):
        print("ui handover: a handover needs the session's start doc (--doc PATH)")
        return 2
    ui_herdr.save_standalone(entries)
    k = context_k(e)
    lim = limit_k(e)
    print(f"{e.get('label')}: handover {e.get('handover') or 'off'}, limit {lim}k"
          f"{'' if e.get('handover_k') else ' (operator seat default)' if is_operator(e) else ' (default)'}, "
          f"context {k if k is not None else '?'}k, doc {e.get('doc') or '-'}"
          + (f", waiters {', '.join(waiters(e))}" if waiters(e) else ""))
    if e.get("doc"):
        import startdoc as _sd
        r = _sd.check(e["doc"])
        print(f"  doc-check: {'ok' if r['ok'] else 'FAIL: ' + '; '.join(r['problems'])}")
    if (e.get("handover") or "off") != "off" and k is not None and k >= lim:
        # opting in above the limit starts the refresh at once (maintainer, 2026-10-22)
        n = step(e, force=True, dry_run=a.dry_run)
        ui_herdr.save_standalone(entries)
        print(f"  {n or 'nothing to do yet'}")
    return 0
