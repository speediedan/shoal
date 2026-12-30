#!/usr/bin/env python3
"""Checkpoint-first operator handoff, for a role or a saved standalone seat.

The caller owns the durable progress log. Roles checkpoint through their own ledger queue;
standalone seats refresh their start doc and finish their turn, as in context handover.
No readiness gate is forced by this workflow.

A seat that hands itself off cannot wait for its own turn to end: the handoff is relaunched as a detached
user unit (`detach_self`) that waits until the seat is idle on two checks, then continues without it.
A Claude seat stopped at an open question is never between turns, so the checkpoint wait would run to its
deadline: that is refused at once unless the operator chooses `--through-question`.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import subprocess
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import msg_text  # noqa: E402

WAIT_S = 3600
POLL_S = 5
LINEAGE_MAX = 10
MAX_SESSION_FOLLOWS = 2
# what a detached finisher needs from the caller's environment: a transient user unit starts from the manager's,
# which lacks the caller's tool path (measured 2026-11-09: the first self-handover unit could not find its harness)
FINISHER_ENV = ("PATH", "HOME", "USER", "LANG", "TMPDIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "CLAUDE_CONFIG_DIR",
                "OPENCODE_DB", "VIRTUAL_ENV", "PYTHONPATH")


class HandoffError(ValueError):
    pass


class HandoffFailed(HandoffError):
    """The handoff ran and its restart failed (not a refusal before anything changed)."""


class _SessionRestarted(Exception):
    """The role moved to a fresh session through its own recorded restart while waiting."""

    def __init__(self, spec, session: str):
        super().__init__(session)
        self.spec = spec
        self.session = session


def _same_role_restart(fresh, slug: str, old: str, eco: str, account: str, host: str) -> bool:
    """True when `fresh` shows `slug` moved from `old` to a new session on the same provider, account and host
    through a recorded generation restart (such as its own context handover), not a handoff or unrecorded swap."""
    from roles import host_of, is_local
    cur_role = fresh.role(slug)
    if cur_role is None or not cur_role.session or cur_role.session == old:
        return False
    if (cur_role.ecosystem != eco
            or (getattr(cur_role, "account", "") or "") != account
            or host_of(cur_role, fresh) != host
            or not is_local(cur_role, fresh)):
        return False
    gens = list(getattr(fresh, "generations", None) or ())
    if len(gens) < 2:
        return False
    cur = gens[-1]
    if (cur.get("sessions") or {}).get(slug) != cur_role.session:
        return False
    cur_seq = (cur.get("seqs") or {}).get(slug)
    for prev in reversed(gens[:-1]):
        prev_sess = (prev.get("sessions") or {}).get(slug)
        if prev_sess == cur_role.session:
            continue
        if prev_sess != old or not prev.get("ended_utc"):
            return False
        prev_seq = (prev.get("seqs") or {}).get(slug)
        if prev_seq is not None and cur_seq is not None:
            try:
                if int(cur_seq) < int(prev_seq):
                    return False
            except (TypeError, ValueError):
                return False
        return True
    return False


def note(text: str) -> None:
    print(text, flush=True)


def fingerprint(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def standalone_entry(key: str) -> dict:
    from standalone import load_standalone
    rows = [e for e in load_standalone() if not e.get("host") and key in
            (e.get("label"), e.get("session"), e.get("job"))]
    if len(rows) != 1:
        raise HandoffError("pick one saved standalone session on this host")
    return rows[0]


def between(entry: dict) -> bool:
    import health
    import park
    role = types.SimpleNamespace(ecosystem=entry["harness"], session=entry["session"], slug=entry.get("label", "seat"))
    if park.session_held(role, entry.get("cwd", "")):
        return False
    claude = role.ecosystem == "claude"
    cbusy = health.claude_busy() if claude else {}
    now = health.session_between_turns(role, cbusy, entry.get("cwd", ""))
    if now is None and claude:
        # a background seat whose worker has exited (`claude stop`, an idle worker retired, a reap): the live listing
        # omits it, `--all` lists it with no pid. It has no turn running; a wake resumes it (ClaudeBackend.deliver).
        # Reading it as unknown refused every handoff and mail wake to such a seat (2026-12-01).
        return health.claude_worker_gone(role, cbusy)
    return now is True


def wake_seat(label: str, text: str, dry_run: bool = False) -> str:
    """Deliver `text` to a saved standalone seat on this host, the way an operator handoff asks one for a checkpoint,
    only when it is between turns and never to the caller's own seat. Returns what happened."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(here, "ui"))
    import backends
    try:
        entry = standalone_entry(label)
    except HandoffError as exc:
        return f"not woken: {exc}"
    if is_self(entry):
        return "not woken: it is the seat running this command"
    if not between(entry):
        return "not woken: the seat is mid-turn (it reads the ledger when it finishes)"
    if dry_run:
        return "dry-run: would wake"
    backend = backends.get(entry["harness"])
    if entry["harness"] == "claude":
        import handover
        spec, role = handover._pseudo(entry)
        ch = backend.deliver(spec, role, entry["session"], text)
        # a deferral or failure delivered nothing: "woken: deferred (...)" let a mail-wake timer mark its mail as read
        # and never retry it (2026-12-01: two looped-lens reports to the overnight seat, deferred for a pending session
        # cron, which a stop would drop). Only a channel that ran is a wake.
        return ("not woken: " if ch.startswith(("deferred", "FAILED")) else "woken: ") + ch
    backend.send(entry["session"], entry.get("cwd") or os.getcwd(), text, model=entry.get("model", ""),
                 effort=entry.get("effort", ""))
    return "woken: send"


def question_open(harness: str, session: str) -> bool:
    """A live Claude session stopped at an open question prompt. Other harnesses report no such state."""
    if harness != "claude" or not session:
        return False
    import backends
    import health
    row = backends.get("claude")._row(session, include_stopped=True)
    return bool(row and row.get("pid")) and health.claude_prompt_open(row, str(row.get("sessionId") or session))


def is_self(entry: dict) -> bool:
    """The caller runs inside this seat's own session: a Claude background job (its job folder or conversation),
    or `SHOAL_SELF_SESSION` for a harness that names neither. A detached finisher clears all three."""
    if os.environ.get("SHOAL_HANDOFF_DETACHED"):
        return False
    job = os.path.basename(os.environ.get("CLAUDE_JOB_DIR", "").rstrip("/"))
    mine = {os.environ.get("SHOAL_SELF_SESSION", ""), os.environ.get("CLAUDE_CODE_SESSION_ID", "")} - {""}
    if entry.get("harness") == "claude" and job and job in (entry.get("job"), entry["session"][:8]):
        return True
    return entry["session"] in mine


def settled(entry: dict) -> bool:
    """Idle on two checks POLL_S apart: a seat that has just run the command is between tool calls, not done."""
    if not between(entry):
        return False
    time.sleep(POLL_S)
    return between(entry)


def detach_self(a, entry: dict, doc: str) -> int:
    """Relaunch this handoff as a transient user unit that outlives the seat's turn, then return at once so the seat
    can end that turn. The seat's checkpoint must already be written: it is validated here and again by the unit."""
    import shlex
    import startdoc
    from config import env
    label = entry.get("label") or entry["session"][:12]
    if not startdoc.check(doc)["ok"] or startdoc.split_job_folders(doc)[0]:
        raise HandoffError("a seat handing itself off must first write a valid start doc with no live job-folder "
                           "references (it cannot wait on its own turn)")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    unit = "shoal-handoff-" + "".join(c if c.isalnum() or c in "-_." else "-" for c in label) + "-" + stamp
    root = env("RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/shoal-{os.getuid()}", "shoal-handoff")
    os.makedirs(root, mode=0o700, exist_ok=True)
    log = os.path.join(root, unit + ".log")
    cmd = [sys.executable, os.path.join(HERE, "cli.py"), "handoff", "--session", label, "--no-prepare", "--await-idle",
           "--expected-session", entry["session"], "--wait-seconds", str(a.wait_seconds), "--doc", doc]
    for flag, val in (("--ecosystem", a.ecosystem), ("--model", a.model), ("--effort", a.effort),
                      ("--note", getattr(a, "note", ""))):
        if val:
            cmd += [flag, val]
    if getattr(a, "account", None) is not None:
        cmd += ["--account", a.account or entry["harness"]]
    argv = ["systemd-run", "--user", "--unit", unit, "--collect", "--quiet",
            "-p", f"WorkingDirectory={entry.get('cwd') or os.getcwd()}",
            "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}", "-E", "SHOAL_HANDOFF_DETACHED=1"]
    argv += [f"-E{k}={os.environ[k]}" for k in FINISHER_ENV if os.environ.get(k)]
    # host settings, never credentials: a unit's environment is on its command line and in the journal
    argv += [f"-E{k}={v}" for k, v in sorted(os.environ.items()) if k.startswith("SHOAL_") and k != "SHOAL_SELF_SESSION"
             and not any(w in k for w in ("TOKEN", "SECRET", "KEY", "PASS"))]
    if a.dry_run:
        note(f"{label} is this session: would detach {unit} (log {log}) to hand off once it is idle: "
             + " ".join(shlex.quote(x) for x in argv + cmd))
        return 0
    r = subprocess.run(argv + cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise HandoffError(f"could not start the detached finisher: {(r.stdout + r.stderr).strip()[-300:]}")
    note(f"{label} is this session: handoff detached as {unit}, log {log}. End this turn now; the finisher hands "
         f"off once the seat is idle on two checks, within {a.wait_seconds}s")
    return 0


def resume_brief(doc: str, note: str = "") -> str:
    """A standalone seat's first prompt: resume from its start doc, then the operator's note for this handoff, if any."""
    sys.path.insert(0, os.path.join(HERE, "ui"))
    import handover
    text = handover.RESUME.format(doc=doc)
    return text + (f"\n\nA note from the operator for this handoff: {note.strip()}" if note.strip() else "")


def preflight(doc: str, ecosystem: str) -> None:
    import backends
    from doctor import ECOSYSTEM_TOOLS
    if ecosystem not in backends.ecosystems():
        raise HandoffError(f"unknown provider {ecosystem}")
    sys.path.insert(0, os.path.join(HERE, "ui"))
    import ui_status
    refusal = ui_status.ecosystem_refusal(ecosystem)  # the dialog refused it, the CLI did not (2026-11-14)
    if refusal:
        raise HandoffError(refusal)
    tool = ECOSYSTEM_TOOLS.get(ecosystem)
    if tool and not backends.tool_which(tool):
        raise HandoffError(f"{tool} is not on this host's tool path")
    if not doc or not os.path.isfile(os.path.expanduser(doc)):
        raise HandoffError("a readable start doc is required: save its path on the standalone seat or supply --doc")
    if not os.path.isdir(os.path.dirname(os.path.abspath(os.path.expanduser(doc)))):
        raise HandoffError("the start doc's folder is missing")


def role_ready(spec, slug: str, previous_queue: str = "") -> bool:
    import health
    import park
    from ledger import Ledger, View
    role = spec.role(slug)
    view = View(Ledger(spec.sid, root=spec.ledger_dir or None, sync=False), spec)
    q, st = view.current_queue(slug) or {}, view.role_state(slug) or {}
    role_status = st.get("state") or ("idle" if view.is_idle(slug) else "active")
    return bool(q.get("restart_ready") and (not previous_queue or q.get("id") != previous_queue) and role_status in ("idle", "waiting") and
                not park.session_held(role, spec.dir) and
                health.session_between_turns(role, health.claude_busy() if role.ecosystem == "claude" else {}, spec.dir)
                # a background task still running re-invokes the session after the stop (2026-11-18): wait for none
                and not (role.ecosystem == "claude" and health.claude_background(role)))


def wait_for(check, message: str, deadline: float) -> None:
    last = -1
    while not check():
        left = deadline - time.monotonic()
        if left <= 0:
            raise HandoffError("timed out waiting for the next handoff stage; read the progress log before retrying")
        minute = int(left / 60)
        if minute != last:
            note(f"{message} ({int(left)}s remaining)")
            last = minute
        time.sleep(min(POLL_S, left))


def run(a) -> int:
    import park
    import startdoc
    from roles import ShoalSpec, is_local
    session_key = getattr(a, "session", "")
    expected = getattr(a, "expected_session", "")
    prepare = bool(getattr(a, "prepare", False))
    if session_key:
        prepare = not getattr(a, "no_prepare", False)
        if a.force:
            raise HandoffError("--force is for roles; a standalone handoff requires an idle session")
    if getattr(a, "through_question", False) and not session_key:
        raise HandoffError("--through-question is for standalone seats; a role's open question is answered first")
    if a.force and prepare:
        raise HandoffError("checkpoint-first handoff and --force cannot be combined")
    if not 1 <= a.wait_seconds <= 86400:
        raise HandoffError("--wait-seconds must be between 1 and 86400")
    if session_key:
        entry = standalone_entry(session_key)
        old = entry["session"]
        doc = getattr(a, "doc", "") or entry.get("doc", "")
        eco = a.ecosystem or entry["harness"]
        label = entry.get("label") or old[:12]
    else:
        if not a.spec or not a.only:
            raise HandoffError("a role handoff needs --spec and --only")
        spec = ShoalSpec.load(a.spec)
        role = spec.role(a.only)
        if role is None or not role.session or not is_local(role, spec):
            raise HandoffError("pick a live role on this host")
        old, doc, eco, label = role.session, role.doc, a.ecosystem or role.ecosystem, role.slug
    if expected and expected != old:
        raise HandoffError("this seat has changed sessions since the preview: plan the handoff again")
    doc = os.path.abspath(os.path.expanduser(doc)) if doc else ""
    preflight(doc, eco)
    import accounts
    import backends
    named = getattr(a, "account", None)
    try:  # refused here, before any session is asked or stopped
        target = accounts.normalize(eco, named) if named is not None else None
    except ValueError as exc:
        raise HandoffError(str(exc))
    if eco == "claude":
        if session_key:
            acct, where = (target if target is not None else (entry.get("account", "") if entry.get("harness") == eco else "")), entry.get("cwd") or ""
        else:
            acct, where = (target if target is not None else (getattr(role, "account", "") if role.ecosystem == eco else "")), spec.dir
        why = backends.claude_untrusted(acct, where)
        if why:
            raise HandoffError(why)
    if session_key and is_self(entry):
        # a self-handover has no later turn to take a checkpoint in: it must be written first, then opted into
        if prepare:
            raise HandoffError(f"{label} is this session: refresh your start doc, then pass --no-prepare")
        return detach_self(a, entry, doc)
    await_idle = bool(getattr(a, "await_idle", False))
    if session_key and not prepare:
        if not (await_idle or between(entry)) or not startdoc.check(doc)["ok"] or startdoc.split_job_folders(doc)[0]:
            raise HandoffError("using an existing checkpoint requires a valid start doc, no live job-folder references, and an idle source")
    if session_key and prepare and question_open(entry["harness"], old) and not getattr(a, "through_question", False):
        raise HandoffError(f"{label} is stopped at an open question, so it cannot take a checkpoint request: answer it, "
                           "or pass --through-question to stop that turn and resume it with the request (the question "
                           "is dropped)")
    if a.dry_run:
        step = f"request a restart-ready checkpoint if needed, wait up to {a.wait_seconds}s" if prepare else "validate its existing checkpoint and idle session"
        note(f"{label}: would {step}, "
             f"then hand off to {eco} from {doc}. Closing the dialog does not cancel it")
        return 0
    # One workflow per seat, including callers outside the dialog.
    from config import env
    root = env("RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/shoal-{os.getuid()}", "shoal-handoff")
    os.makedirs(root, mode=0o700, exist_ok=True)
    key = hashlib.sha256(("standalone/" + old if session_key else spec.sid + "/" + label).encode()).hexdigest()
    with open(os.path.join(root, key + ".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise HandoffError("a handoff for this seat is already running; reopen its progress log") from exc
        deadline = time.monotonic() + a.wait_seconds
        if session_key:
            return standalone_handoff(a, entry, doc, eco, deadline, prepare=prepare)
        from roles import host_of
        start_eco = role.ecosystem
        start_account = getattr(role, "account", "") or ""
        start_host = host_of(role, spec)
        follows = 0
        previous_queue, requested_at = "", None
        sent_to: str | None = None

        def ready():
            fresh = ShoalSpec.load(a.spec)
            cur = fresh.role(label)
            if cur is None or cur.session != old:
                if follows < MAX_SESSION_FOLLOWS and _same_role_restart(fresh, label, old, start_eco, start_account, start_host):
                    raise _SessionRestarted(fresh, cur.session)
                raise HandoffError("the role changed sessions while waiting; this handoff was stopped")
            return role_ready(fresh, label, previous_queue) and startdoc.check(doc, requested_at)["ok"]

        def _follow(sr: _SessionRestarted) -> None:
            nonlocal follows, old, role, spec, doc, previous_queue, requested_at, sent_to
            follows += 1
            note(f"1/3 {label} restarted from session {old[:8]} to {sr.session[:8]} "
                 f"(same role, provider, account and host; following {follows}/{MAX_SESSION_FOLLOWS})")
            old = sr.session
            spec = sr.spec
            role = spec.role(label)
            doc = os.path.abspath(os.path.expanduser(role.doc)) if role.doc else doc
            previous_queue, requested_at, sent_to = "", None, None

        import reconcile
        while True:
            try:
                is_ready = ready()
            except _SessionRestarted as sr:
                _follow(sr)
                if time.monotonic() >= deadline:
                    raise HandoffError("timed out waiting for the next handoff stage; read the progress log before retrying")
                continue
            if is_ready:
                break
            if reconcile.limit_stop(role.ecosystem, old) is not None:
                # it would answer no request: the handoff gate sees the same stop and hands off with a reconciliation brief
                note(f"1/3 {label}'s session stopped on its usage limit, so it cannot checkpoint: no request sent")
                break
            if sent_to != old:
                import datetime
                from ledger import Ledger, View
                if question_open(role.ecosystem, old):
                    raise HandoffError(f"{label} is stopped at an open question, so its checkpoint request would wait to "
                                       "the deadline: answer the question first")
                view = View(Ledger(spec.sid, root=spec.ledger_dir or None, sync=False), spec)
                previous_queue = (view.current_queue(label) or {}).get("id", "")
                requested_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
                note(f"1/3 Asking {label} to refresh its start doc and become restart-ready")
                text = ("Operator-requested handoff: refresh your start doc and companion log so a fresh session can "
                        "continue from them alone. Preserve your work, queue, blockers, grants-needed and monitors. "
                        f"Set `Last updated: <UTC>` using seconds, at or after {requested_at.strftime('%Y-%m-%dT%H:%M:%SZ')}. "
                        "Acknowledge this request with a linked `msg --kind ack --to user --re <request-id>`. "
                        "Stop every in-session background task or monitor you hold (a CI watch, a shell): your waits stay "
                        "recorded in the ledger and shoal watches them, but a task still running re-invokes this session "
                        "after the handoff stops it. "
                        "End at an idle or waiting boundary with `queue --restart-ready`, then stop this turn. "
                        "The operator will perform the handoff after that checkpoint; do not restart yourself.")
                rc = subprocess.call([sys.executable, os.path.join(HERE, "cli.py"), "msg", "--shoal", spec.sid, "--spec", a.spec,
                                      "--to", label, "--by", "user", "--kind", "request", "--ack", "--wake", "--text", text, *msg_text.long_flag(text)])
                if rc:
                    raise HandoffError("the checkpoint request could not be delivered; no handoff performed")
                sent_to = old
            try:
                wait_for(ready, f"Waiting for {label}'s checkpoint and current turn to finish", deadline)
                break
            except _SessionRestarted as sr:
                _follow(sr)
                if time.monotonic() >= deadline:
                    raise HandoffError("timed out waiting for the next handoff stage; read the progress log before retrying")
        note(f"2/3 {label} is restart-ready; handing off through the existing lifecycle gates")
        # Re-read before using the ordinary, unforced handoff gate.
        from roles import state_dir
        restart_log = os.path.join(state_dir(spec.sid), f"context-restart-{label}.log")
        offset = os.path.getsize(restart_log) if os.path.exists(restart_log) else 0
        rc = park.handoff(ShoalSpec.load(a.spec), a.spec, label, a.model, a.ecosystem, False, False, a.effort,
                          getattr(a, "note", ""), getattr(a, "account", None),
                          pin=not (getattr(a, "no_pin", False) or getattr(a, "auto_pick", False)))
        if rc:
            return rc
        note("3/3 Restart launched; following its log until the replacement is recorded")
        def replaced():
            nonlocal offset
            if os.path.exists(restart_log):
                with open(restart_log) as log:
                    log.seek(offset)
                    chunk = log.read()
                    offset = log.tell()
                if chunk:
                    print(chunk, end="", flush=True)
            try:
                fresh = ShoalSpec.load(a.spec).role(label)
            except (OSError, ValueError):
                return False  # a sync is rewriting the spec: the restart goes on without this process, so look again
            if fresh is not None and bool(fresh.session) and fresh.session != old:
                return True
            if not health.restart_lock_held(spec.sid, label):
                if fresh is not None and fresh.parked and not fresh.session:
                    raise HandoffError(f"{label} was parked by {fresh.parked.get('by') or '?'} while its handoff ran, so it "
                                       f"stays parked and no new session started; `shoal unpark` brings it back")
                # the restart has ended and the spec still names the old session: it failed. Its old session is stopped,
                # so say it loudly; the quorum relaunches the role from its start doc (health.restart_retries)
                raise HandoffFailed(
                    f"the restart of {label} FAILED: {health.log_failure(restart_log, start_offset)}. Its old session "
                    f"was stopped first, so {label} has no running session until a restart takes: the health quorum "
                    f"relaunches it from its start doc within minutes, or run `shoal restart --spec {a.spec} --only "
                    f"{label}` now. Restart log: {restart_log}")
            return False
        import health
        start_offset = offset
        wait_for(replaced, f"Waiting for {label}'s replacement; restart log: {restart_log}", time.monotonic() + 600)
        note(f"Handoff complete: {label}'s replacement is recorded in the spec")
        return 0


def standalone_handoff(a, entry: dict, doc: str, eco: str, deadline: float, prepare: bool = True) -> int:
    import backends
    import park
    import startdoc
    sys.path.insert(0, os.path.join(HERE, "ui"))
    import handover
    import ui_herdr
    old, label = entry["session"], entry.get("label") or entry["session"][:12]
    original = dict(entry)
    def unchanged():
        current = standalone_entry(label)
        if (current["session"], current["harness"]) != (old, entry["harness"]):
            raise HandoffError("the standalone seat changed sessions while waiting; no handoff performed")
        return current
    unchanged()
    through = bool(getattr(a, "through_question", False)) and question_open(entry["harness"], old)
    import reconcile
    stop = reconcile.limit_stop(entry["harness"], old) if between(entry) else None
    if stop is not None:  # it would answer no checkpoint request: the new session reconciles from its transcript instead
        lines, brief = reconcile.brief(entry["harness"], old, doc, stop)
        for line in lines:
            note(line)
        a.note = f"{brief}\n\n{a.note.strip()}" if str(getattr(a, "note", "") or "").strip() else brief
        if not startdoc.check(doc)["ok"]:
            raise HandoffError("the start doc would not carry the new session: " + "; ".join(startdoc.check(doc)["problems"]))
        note(f"1/3 {label}'s session stopped on its usage limit: no checkpoint request, its start doc as it stands")
    elif prepare:
        stamp = handover.now_iso()
        before = fingerprint(doc)
        if through:
            note(f"1/3 {label} is stopped at an open question: stopping that turn to deliver the checkpoint request")
        else:
            note(f"1/3 Waiting for {label}'s current turn to finish before requesting its checkpoint")
            wait_for(lambda: bool(unchanged()) and between(entry), "Waiting for the session or attached client", deadline)
        text = (f"Operator-requested handoff: refresh your start doc {doc} and its companion log so a new session can "
                "continue from them alone. Include current work, decisions, grants-needed and monitors. Update its "
                "job-folder references: move required artifacts to durable paths and remove obsolete references. Set its "
                f"`Last updated: <UTC>` stamp using seconds, at or after {stamp}, record that you are restart-ready, and finish this turn with nothing "
                "mid-flight. The operator will perform the handoff; do not restart yourself.")
        backend = backends.get(entry["harness"])
        note(f"1/3 Asking {label} to write a fresh restart-ready checkpoint")
        if entry["harness"] == "claude":
            spec, role = handover._pseudo(entry)
            channel = backend.deliver(spec, role, old, text, through_question=through)
            if channel.startswith(("deferred", "FAILED", "no-adapter", "unsupported")):
                raise HandoffError(f"checkpoint request was not delivered: {channel}")
        else:
            backend.send(old, entry.get("cwd") or os.getcwd(), text, model=entry.get("model", ""),
                         effort=entry.get("effort", ""))
        def ready():
            unchanged()
            return startdoc.check(doc, startdoc.parse_ts(stamp))["ok"] and fingerprint(doc) != before and between(entry)
        wait_for(ready, f"Waiting for {label}'s refreshed doc and completed checkpoint turn", deadline)
    else:
        if getattr(a, "await_idle", False):
            note(f"1/3 Waiting for {label} to finish the turn that started this handoff")
            wait_for(lambda: bool(unchanged()) and settled(entry), "Waiting for the seat to be idle on two checks", deadline)
        if not between(entry) or not startdoc.check(doc)["ok"]:
            raise HandoffError("using an existing checkpoint requires a valid start doc and an already idle session")
        note(f"1/3 Using {label}'s existing validated checkpoint; the source session is idle")
    if startdoc.split_job_folders(doc)[0]:
        raise HandoffError("the checkpoint still depends on a live job folder; move those artifacts and retry")
    # Re-read just before retirement; retain the old registry entry on any launch failure.
    unchanged()
    if not between(entry):
        raise HandoffError("the session started another turn after its checkpoint; no replacement started")
    seat = types.SimpleNamespace(ecosystem=entry["harness"], session=old)
    from doctor import ECOSYSTEM_TOOLS
    for h in dict.fromkeys(x for x in (entry["harness"] if entry["harness"] == "claude" else "", eco) if x):
        # every CLI the stop and the launch run, before anything stops (an update in progress is waited for, bounded)
        backends.harness_exe(ECOSYSTEM_TOOLS.get(h, h))
    if not handover.mark_launch(dict(original)):  # the feeder's automatic handover leaves the seat alone while this runs
        raise HandoffError("the seat's automatic handover is launching its replacement now; no second one started")
    note(f"2/3 Checkpoint verified; retiring the old {entry['harness']} session")
    stopped = park.stop_session(seat)
    note(stopped)
    if "STILL LIVE" in stopped:
        raise HandoffError("the old session did not stop; no replacement started")
    import accounts
    import config
    named = getattr(a, "account", None)
    acct = (entry.get("account", "") if eco == entry["harness"] else "") if named is None else accounts.normalize(eco, named)
    dmodel, deffort = config.provider_default(eco) if eco != entry["harness"] else ("", "")
    model = a.model or (entry.get("model", "") if eco == entry["harness"] else dmodel)
    effort = a.effort or (entry.get("effort", "") if eco == entry["harness"] else deffort)
    note(f"3/3 Starting the new {eco} session" + (f" on {accounts.name(eco, acct)}" if acct or accounts.several(eco) else "")
         + f" from {doc}")
    try:
        new = (backends.get(eco, acct) if acct else backends.get(eco)).create(
            label, entry.get("cwd") or os.getcwd(), brief=resume_brief(doc, getattr(a, "note", "")), name=label,
            model=model, effort=effort)
    except (OSError, RuntimeError, backends.UnsupportedError) as exc:
        # the old session is stopped and its checkpoint stands: say so loudly, and how to finish
        raise HandoffFailed(f"the new {eco} session did not start ({exc}). {label}'s old session {old[:8]} is STOPPED, "
                            f"and its checkpoint in {doc} stands: start the seat again from that doc (the registry "
                            f"still names the old session)") from exc
    at = handover.now_iso()
    # the sessions this seat has had, newest last: which one a stale card, job or name-addressed message belongs to
    lineage = (list(original.get("lineage") or []) + [{"harness": original["harness"], "session": old,
               "job": original.get("job", ""), "until": at,
               **({"account": original["account"]} if original.get("account") else {})}])[-LINEAGE_MAX:]
    updates = {"harness": eco, "session": new, "job": new[:8] if eco == "claude" else "", "doc": doc,
               "model": model, "effort": effort, "handover_state": {"step": "reset", "at": at, "from": old},
               "lineage": lineage, **({"account": acct} if acct or original.get("account") else {})}
    if not ui_herdr.update_standalone(original, updates):
        raise HandoffError(f"replacement {new} started, but the seat registry changed: reconcile it before retrying")
    note(f"Handoff complete: {label} now follows {new}; its space and saved settings are retained")
    prune_seat(label, original, old, eco, new)
    return 0


def prune_seat(label: str, original: dict, old: str, eco: str, new: str, detach: bool = True) -> str:
    """The seat's older Claude jobs go once its handoff completes (prune.auto_standalone): the session it left (the
    fallback until the new one proves itself) and the new one are kept, and every prune guard applies. Only where a
    Claude job is involved (standalone predecessors are Claude jobs); never fails the handoff."""
    if original.get("harness") != "claude" and eco != "claude":
        return ""
    keep = [old, original.get("job", ""), new, new[:8] if eco == "claude" else ""]
    try:
        import prune
        did = prune.auto_standalone(label, keep, detach=detach, log=lambda m: note("  " + m))
    except Exception as exc:  # noqa: BLE001 - a prune never fails a handoff
        did = f"prune of {label}'s older Claude jobs skipped ({str(exc)[:160]}); `shoal prune-incarnations --standalone` removes them by hand"
    if did:
        note(did)
    return did
