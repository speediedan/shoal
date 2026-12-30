#!/usr/bin/env python3
"""`shoal view`: open the harness's own client on an existing session, for an operator.

  shoal view <shoal> <role> [--stub] [--dry-run]       a shoal role's live session
  shoal view --harness claude|opencode --session ID     any standalone session (not in a shoal)
             [--label NAME] [--stub] [--dry-run]

Viewing never creates, stops or messages a session, so it is never a wake and costs no tokens.
Muse and Codex roles open a lock-free observer; native interaction is a separate, explicit idle-only action.
Detaching or closing the observer leaves the session running. The
session id is resolved from the live spec on every call (ids change on restart) and checked against
the harness's own listing before anything runs.

Environment hygiene: terminal multiplexers inject their own variables (`HERDR_*`, `ZELLIJ*`). A Claude
background daemon first spawned from such a pane would carry them into every role's hooks, and a
harness integration could bind a lane to a pane. They are stripped from the client's environment.

`--stub` (what UI layouts use): a small role card that refreshes itself and attaches only on Enter,
then comes back to the card on detach. One live client per role all the time would hold every
role's exclusive Claude attach and cost a client process each; the card costs neither.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
for _p in (PKG, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# HC_SCOPE: herdr-core ends whatever carries it when the card's terminal closes, and a client may start its harness's
# background daemon (Claude's holds every session of the account); closing the terminal still hangs the client up
STRIP_PREFIXES = ("HERDR_", "ZELLIJ", "HC_SCOPE")
CARD_REFRESH_S = 15
# a standalone card that reports its session: each refresh lists `claude agents` (about 0.4 s of CPU), so half a role card's rate
SEAT_REFRESH_S = 30
# a Muse, Codex or OpenCode seat's card reads its harness's status line (no listing): a declared wait or a turn shows within a
# minute
NATIVE_SEAT_REFRESH_S = 60
# measured 2026-10-12 under a pty: Ctrl+Z ends `claude attach` (exit 0) and Ctrl+C ends the opencode
# client; the session keeps running either way, and the card comes back
DETACH_HINT = "back: ctrl+z (claude), ctrl+c (opencode), q/esc (Muse live view); native Muse: /exit"


class ViewError(RuntimeError):
    pass


def clean_env(extra: dict[str, str] | None = None, *, base: dict | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env.update(extra or {})  # None unsets (backends.view_env: the default account of a provider with several)
    return {k: v for k, v in env.items() if v is not None and not k.startswith(STRIP_PREFIXES)}


def resolve_role(sid: str, slug: str, spec_path: str = ""):
    from roles import ShoalSpec, find_spec
    spec = ShoalSpec.load(find_spec(sid, spec_path))
    role = spec.role(slug)
    if role is None:
        raise ViewError(f"{slug} is not a role of {sid} (roles: {', '.join(r.slug for r in spec.roles)})")
    if not role.session:
        raise ViewError(f"{slug} has no live session (parked or retired)")
    from roles import host_of, is_local
    if not is_local(role, spec):
        # sessions resolve through THIS host's harness (its `claude agents`, its OpenChamber server), so a
        # session on another host is attached by running its own host's `shoal view` over a route
        import routes
        if routes.route(host_of(role, spec)) is None:
            raise ViewError(f"{slug} runs on {host_of(role, spec)}: attach from that host's viewer, or add a route "
                            f"(`[hosts.{host_of(role, spec)}] ssh = \"<user>@<name>\"` in this host's config)")
    return spec, role


ATTACH_RETRY_S = 30
FAST_EXIT_S = 15


# What a client turns on and turns off again on its way out: mouse reporting and its encodings, focus events, bracketed paste,
# synchronized output, cursor keys and keypad, the keyboard protocol on both screens, the alternate screen, a hidden cursor.
# A client that dies with its link never does, so each mouse move then writes an escape sequence into the card.
TERM_RESET = ("\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l\x1b[?1016l\x1b[?1004l\x1b[?2004l\x1b[?2026l"
              "\x1b[?1l\x1b>\x1b[<99u\x1b7\x1b[?1049l\x1b[<99u\x1b[?25h\x1b[0m")  # \x1b7: on the normal screen, ?1049l's restore then stays put


@contextlib.contextmanager
def terminal_kept():
    """Leave the terminal as a card or observer needs it however a client run inside ended: the tty's own settings (a
    local client killed outright, by SIGTERM for one, leaves it raw, which no escape sequence undoes, and every later
    key read would save and restore that raw state), the modes TERM_RESET turns off, and no pending input."""
    saved = None
    try:
        import termios
        if sys.stdin.isatty():
            saved = (sys.stdin.fileno(), termios.tcgetattr(sys.stdin.fileno()))
    except (ImportError, OSError, ValueError):
        pass
    try:
        yield
    finally:
        if saved:
            try:
                termios.tcsetattr(saved[0], termios.TCSADRAIN, saved[1])
            except (OSError, termios.error):
                pass
        sys.stdout.write(TERM_RESET)
        sys.stdout.flush()
        flush_input()


def run_attached(argv: list[str]) -> int:
    """An attach from a card: its exit code (130 on Ctrl-C), with the terminal as the card needs it however the client
    ended (terminal_kept)."""
    with terminal_kept():
        try:
            return subprocess.run(argv).returncode
        except KeyboardInterrupt:
            return 130


def remote_attach(server: str, sid: str, slug: str, standalone: tuple[str, str, str] | None = None) -> int:
    """Attach a role on another host through its route, from a card. A Claude attach is exclusive, so a session
    held by another viewer cannot open here: an attach that fails within FAST_EXIT_S says why (host unreachable,
    or attached elsewhere) and retries every ATTACH_RETRY_S rather than taking the session over; `q` gives up,
    `r` retries now (maintainer ruling 2026-10-20)."""
    import routes
    while True:
        if standalone:
            r = routes.route(server)
            h_, sess, lab, *rest = standalone
            job = rest[0] if rest else ""
            argv = (routes.ssh_argv(r, tty=True) + [routes.remote_cmd(r, "view", "--harness", h_, "--session", sess,
                                                                      "--label", lab, *(["--job", job] if job else []))]) if r else None
        else:
            argv = routes.view_argv(server, sid, slug)
        if argv is None:
            print(f"no route to {server}")
            return 2
        t0 = time.time()
        rc = run_attached(argv)
        if rc in (0, 130) or time.time() - t0 >= FAST_EXIT_S:  # 130: Ctrl-C gives up, as `q` does below
            return rc
        # ssh itself exits 255 for its own failures: an unreachable host, or a connection that ended under the
        # attach (measured 2026-10-21: a dropped link read as "attached elsewhere"); any other code is the remote side
        why = ("host unreachable" if routes.reachable(server, force=True) is False
               else "connection ended" if rc == 255
               else "attached elsewhere, or not attachable right now")
        sys.stdout.write(f"\n\x1b[33m{slug} on {server}: {why} (exit {rc}); retrying in {ATTACH_RETRY_S}s\x1b[0m"
                         f"   [r] retry now   [q] back to the card\n")
        sys.stdout.flush()
        # only `r` retries early: anything else may be a mouse report from the client that just died (each one fired an attempt)
        end = time.time() + ATTACH_RETRY_S
        while True:  # at least one read, however short the wait: `q` has to be able to leave
            k = _getkey(max(0.0, end - time.time()))
            if k in ("q", "Q"):
                return rc
            if k in ("r", "R"):
                break
            if not k:  # the wait is up, or stdin is at EOF and returned at once: a retry forks ssh, so it stays paced
                time.sleep(max(0.0, end - time.time()))
                break
            flush_input()
        flush_input()


def verify_listed(harness: str, session: str, job: str = "") -> str:
    """'' when the harness lists the session, else why not. Never guesses. A Claude session is found by its job id
    or any conversation id it has had (backends.claude_find), so a `/clear` does not strand it. One with no worker
    (retired idle by the background service, or stopped) is still viewable: `claude attach` wakes its worker
    without a turn (measured 2026-10-22: "Waking session", pid back, no new assistant message). A session that is
    not listed as a background job is resolved with its registry entry (resolve_standalone), so a `/bg` successor
    is named rather than a resume that would start a copy."""
    if harness == "claude":
        import ui_status
        rows = ui_status.claude_rows()
        entry, entries = registry_entry(harness, session)
        d = resolve_standalone(rows, entry or {"harness": harness, "session": session, "job": job}, entries,
                               claude_jobs_dir())
        if d["action"] != "attach":
            if d["action"] == "follow":
                return (f"{d['message']}: its card follows it on the next refresh (any key), or attach it with "
                        f"`shoal view --harness claude --session {d['successors'][0]['sessionId']}`")
            return d["message"]
        e = d["row"]
        if not e.get("pid"):
            print(f"shoal view: {e.get('id')} has no worker (state {e.get('state')}, retired idle or stopped): "
                  f"attaching wakes its worker; no turn is taken")
        return ""
    return ""  # opencode: the server rejects an unknown session id itself


def _where(row: dict) -> str:
    pid, tty = row.get("pid"), ""
    try:
        tty = os.readlink(f"/proc/{pid}/fd/0")
    except (OSError, TypeError):
        pass
    return f"pid {pid}" + (f" on {tty}" if tty.startswith("/dev/") else "")


def _bg_resume(session: str, label: str = "") -> str:
    import shlex
    return f"`claude --bg --resume {session}" + (f" --name {shlex.quote(label)}`" if label else "`")


BG_FORKS = ("(`/bg` inside the session forks a new session id instead; a card follows a unique `/bg` successor "
            "on its own)")


def interactive_where(row: dict, label: str = "") -> str:
    """Why an interactive Claude session cannot be attached, and where it is. `claude attach` opens background
    sessions only, and `claude --resume` (or `--bg --resume`) of a session live in another process starts a copy,
    so the id-preserving move is: exit that window first, then resume it in the background."""
    return (f"running interactively in {_where(row)}: `claude attach` opens background sessions only, so use that "
            f"terminal. To view it here, exit that interactive window first, then run "
            f"{_bg_resume(str(row.get('sessionId')), label or str(row.get('name') or ''))} "
            f"(never while it still runs: that starts a second copy). {BG_FORKS}")


# ---- standalone Claude sessions after a `/bg` ------------------------------------------------------------------
# `/bg` in an interactive Claude session does not move it: Claude Code starts a NEW background job with a NEW
# session id (its state.json: `interactiveLineage: true`, the session's user-set name, `template: "bg"`, and no field
# naming the session it came from). A standalone card keyed to the original id would refuse, and its old advice
# (`--bg --resume <orig>`) started yet another copy while the original still ran. resolve_standalone matches the
# successor by evidence (name, cwd, lineage, start time, not already owned) and decides what the card does.

SEEN_REFRESH_S = 600


def claude_jobs_dir() -> str:
    from backends import claude_base
    return os.path.join(claude_base(), "jobs")


def _iso(t: float) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(v) -> float | None:
    """Epoch seconds from a ms epoch number or an ISO UTC string, None when unreadable."""
    import datetime as _dt
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return v / 1000.0 if v > 1e11 else float(v)
    if isinstance(v, str) and v:
        try:
            return _dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _first_transcript_ts(session: str) -> float | None:
    """The first timestamp in a Claude session's own transcript (projects/*/<session>.jsonl), None when absent."""
    import glob
    from backends import claude_bases
    if not session or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", session):
        return None
    for p in [p for b in claude_bases() for p in glob.glob(os.path.join(b, "projects", "*", f"{session}.jsonl"))]:
        try:
            with open(p) as fh:
                for _, ln in zip(range(200), fh):
                    try:
                        t = _epoch((json.loads(ln) or {}).get("timestamp"))
                    except (ValueError, AttributeError):
                        continue
                    if t:
                        return t
        except OSError:
            continue
    return None


def bg_since(entry: dict) -> tuple[float | None, str]:
    """(epoch seconds, source): a `/bg` successor must have started after this. The entry's `seen_utc` (refreshed by
    its card whenever the recorded session is listed); for an entry without one, its `saved_utc`, else the first
    timestamp of the original session's transcript; (None, "unknown") when none of these is available."""
    for k in ("seen_utc", "saved_utc"):
        t = _epoch(entry.get(k))
        if t:
            return t, k
    t = _first_transcript_ts(str(entry.get("session") or ""))
    return (t, "transcript") if t else (None, "unknown")


def _job_state(jobs_dir: str, job: str) -> dict | None:
    """A job's state.json under jobs_dir, None when unreadable (read-only)."""
    if not job or not re.fullmatch(r"[0-9a-f]{6,64}", job):
        return None
    p = os.path.join(jobs_dir, job, "state.json")
    if not os.path.exists(p) and jobs_dir == claude_jobs_dir():  # the host's own: the job may be another account's
        from backends import job_base
        p = os.path.join(job_base(job), "jobs", job, "state.json")
    try:
        with open(p) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _bg_name_matches(name: str, label: str) -> bool:
    if not (name and label):
        return False
    m = re.fullmatch(r"(.*) \((\d+)\)", name)
    bases = {name} | ({m.group(1)} if m else set())
    # the picker keeps 40 characters of a name as the label
    return any(b == label or (len(label) == 40 and b[:40] == label) for b in bases)


# finished background jobs (`claude agents --json --all` keeps them: measured 2026-11-02, `stopped` after `claude stop`):
# an operator or a failure ended them, so they are never followed, only named. `done` is NOT finished: it is a live
# background job that has finished its turn and sits idle (with a pid, or with no worker after the background service
# retired it idle), the normal state of a /bg successor that answered its first prompt; `claude attach` reopens it.
FINISHED_STATES = frozenset({"stopped", "failed", "error", "killed", "cancelled", "exited"})


def bg_successors(rows: list[dict], entry: dict, entries: list[dict], jobs_dir: str,
                  since: tuple[float | None, str] | None = None) -> list[dict]:
    """The `claude agents` rows that are a `/bg` successor of this registry entry's session (bg_candidates)."""
    return bg_candidates(rows, entry, entries, jobs_dir, since)[0]


def bg_candidates(rows: list[dict], entry: dict, entries: list[dict], jobs_dir: str,
                  since: tuple[float | None, str] | None = None) -> tuple[list[dict], list[dict]]:
    """(successors, stopped copies) of this registry entry's session after a `/bg`. A successor is a background job
    named as the entry's label (or the label followed by " (N)": a second `/bg`), in the entry's cwd (when it has
    one), whose state.json says `interactiveLineage` (an unreadable state.json is accepted and noted), started after
    `since` (bg_since), not referenced by any other registry entry, and not finished (FINISHED_STATES). A job that
    matches all of that but is finished is a stopped copy: named, never followed. Read-only; never a guess."""
    from backends import _same
    label = str(entry.get("label") or "")
    if not label:
        return [], []
    t_since, src = since if since is not None else (None, "unknown")
    others = [x for x in entries if x is not entry and not (x.get("harness") == entry.get("harness")
                                                             and x.get("session") == entry.get("session")
                                                             and (x.get("label") or "") == label)]
    owned = [str(x.get(k) or "") for x in others for k in ("session", "job")]
    out, stopped = [], []
    for r in rows:
        sid, jid = str(r.get("sessionId") or ""), str(r.get("id") or "")
        if r.get("kind") != "background" or not sid or _same(sid, str(entry.get("session") or "")):
            continue
        if not _bg_name_matches(str(r.get("name") or ""), label):
            continue
        if entry.get("cwd") and os.path.normpath(str(r.get("cwd") or "")) != os.path.normpath(entry["cwd"]):
            continue
        if any(o and (_same(o, sid) or o == jid) for o in owned):
            continue
        notes = []
        st = _job_state(jobs_dir, jid)
        if st is None:
            notes.append("state.json unreadable: lineage not checked")
        elif st.get("interactiveLineage") is not True:
            continue
        started = _epoch(r.get("startedAt")) or _epoch((st or {}).get("createdAt"))
        if t_since is not None:
            if started is None or started <= t_since:
                continue
            notes.append(f"started after {src}")
        else:
            notes.append("no seen time recorded: start time not checked")
        c = {"id": jid, "sessionId": sid, "name": r.get("name"), "startedAt": started,
             "state": r.get("state") or r.get("status") or "?", "note": "; ".join(notes)}
        (stopped if str(r.get("state") or "") in FINISHED_STATES else out).append(c)
    return (sorted(out, key=lambda c: c["startedAt"] or 0), sorted(stopped, key=lambda c: c["startedAt"] or 0))


def _succ_line(i: int, c: dict) -> str:
    when = _iso(c["startedAt"]) if c.get("startedAt") else "?"
    return f"  [{i}] {c['id']}  started {when}  state {c['state']}" + (f"  ({c['note']})" if c.get("note") else "")


def resolve_standalone(rows: list[dict], entry: dict, entries: list[dict], jobs_dir: str,
                       since: tuple[float | None, str] | None = None) -> dict:
    """What a standalone Claude card does now, as a decision (pure: reads only `jobs_dir`, writes nothing):
      attach    the recorded session is listed as a background job (`row`)
      refuse    not listed as background and no successor (`message` says why and what to do)
      follow    exactly one `/bg` successor and the original is not live interactively: rewrite the entry to it
      two-live  one or more successors AND the original still runs interactively: warn, do nothing else
      pick      several successors, the original not live: list them; the operator picks one, never a guess
    `row` is the recorded session's own row (None when unlisted); `successors` from bg_successors. `since` defaults to
    bg_since(entry), read only when the recorded session is not listed as a background job."""
    import ui_status
    session, job = str(entry.get("session") or ""), str(entry.get("job") or "")
    label = str(entry.get("label") or "")
    row = ui_status.claude_session(rows, session, job)
    d = {"action": "attach", "row": row, "successors": [], "stopped": [], "message": ""}
    if row is not None and row.get("kind") != "interactive":
        return d
    live = row is not None
    succ, stopped = (bg_candidates(rows, entry, entries, jobs_dir, since if since is not None else bg_since(entry))
                     if label else ([], []))
    d["successors"], d["stopped"] = succ, stopped
    gone = (f" Stopped copies: {', '.join(c['id'] for c in stopped)} (`claude attach <id>` resumes one)."
            if stopped else "")
    if live and succ:
        d["action"] = "two-live"
        d["message"] = (f"two live copies of {label or session[:8]}: the original {session[:8]} still runs "
                        f"interactively in {_where(row)}, and `/bg` started a new background session:\n"
                        + "\n".join(_succ_line(i, c) for i, c in enumerate(succ, 1))
                        + "\nnothing is followed while both run: end one of them yourself (shoal never stops, "
                          "kills or resumes a session)")
    elif len(succ) == 1:
        d["action"] = "follow"
        d["message"] = f"followed /bg successor {succ[0]['id']} (was {session[:8]})"
    elif succ:
        d["action"] = "pick"
        d["message"] = (f"session {session[:8]} is not listed, and {len(succ)} `/bg` sessions could have "
                        f"followed it:\n" + "\n".join(_succ_line(i, c) for i, c in enumerate(succ, 1))
                        + "\npress the number of the one this card should follow (nothing is guessed)")
    else:
        d["action"] = "refuse"
        if live:
            d["message"] = interactive_where(row, label)
        elif not job:  # no job ever recorded: picked as an interactive session, which is listed only while it runs
            d["message"] = (f"session {session} is not listed by `claude agents`: not running (an interactive "
                            f"session that ended, or removed). To continue it in the background, exit any terminal "
                            f"still running it first, then run {_bg_resume(session, label)}, then [enter] attaches "
                            f"(never while it runs elsewhere: that starts a second copy). {BG_FORKS}")
        else:
            d["message"] = (f"session {session} is not listed by `claude agents` and no `/bg` successor matches "
                            "(removed? re-resolve, never guess)")
        d["message"] += gone
    return d


def registry_entry(harness: str, session: str, label: str = "") -> tuple[dict | None, list[dict]]:
    """(this seat's saved registry entry or None, every saved entry): matched by session, else by label."""
    try:
        import ui_herdr
        entries = ui_herdr.load_standalone(raw=True)
    except Exception:  # noqa: BLE001 - the registry is a convenience
        return None, []
    mine = [e for e in entries if not e.get("host") and e.get("harness") == harness]
    e = (next((e for e in mine if e.get("session") == session), None)
         or next((e for e in mine if label and (e.get("label") or e["session"][:12]) == label), None))
    return e, entries


def viewer(harness: str, session: str, label: str = "", model: str = "", effort: str = "",
           observe: bool = False) -> tuple[list[str], dict[str, str]]:
    from backends import get as get_backend
    import exec_harness
    if label and not (model and effort):
        saved_model, saved_effort = registry_view_args(harness, session, label)
        model, effort = model or saved_model, effort or saved_effort
    if observe and exec_harness.is_exec(harness):
        mod = exec_harness.module_for(harness)
        spec = exec_harness.spec_for(harness) or {}
        base = mod.turn_env(session=session) if spec.get("supports_accounts") else mod.turn_env()
        return mod.observer_argv(session, model, effort), clean_env(base=base)
    argv, extra = get_backend(harness).view_argv(session, model, effort)
    if harness == "muse":
        import muse
        return argv, clean_env(base=muse.turn_env())
    return argv, clean_env(extra)


def run_viewer(harness: str, session: str, label: str, job: str = "", model: str = "", effort: str = "",
               observe: bool = False, cwd: str = "") -> int:
    why = verify_listed(harness, session, job)
    if why:
        print(f"shoal view: {label}: {why}")
        return 1
    argv, env = viewer(harness, session if not job else job, label, model, effort,
                       **({"observe": True} if observe else {}))
    print(f"shoal view: {label} -> {harness} {session} (detach to come back; the session keeps running)")
    binary = os.path.realpath(argv[0]) if harness == "claude" else ""
    if harness == "claude":  # an attach starts the account's daemon when it finds none
        import accounts
        import claude_daemon
        claude_daemon.ensure(accounts.env_account("claude", env))
    run_kw = {"cwd": cwd} if cwd and os.path.isdir(cwd) else {}
    started = time.time()
    r = subprocess.run(argv, env=env, **run_kw)
    for _ in range(REATTACH_MAX):
        if ended_by_term(r.returncode):
            break  # ended on purpose (`kill`, or the quorum while the maintainer is offline): never reattached
        # the Claude background service restarted under the client (an update reinstalled the binary: measured
        # 2026-10-22, 124 restarts in a day), which drops every attached client back to its card. Reattach the same
        # session; attaching never takes a turn. Only a restart as the client ended counts: the service restarts every
        # 30 minutes, and most leave a client running, so "since the attach began" read a person's detach from any
        # attach that old as a drop, and put them back in (measured 2026-11-06).
        if harness != "claude" or not service_restarted_since(max(started, time.time() - REATTACH_WINDOW_S)):
            break
        print("shoal view: the Claude background service just restarted; reattaching in 3s (press a key to stay on the card)")
        sys.stdout.flush()
        if _getkey(3):
            break
        argv, env = viewer(harness, session if not job else job, label, model, effort)
        started = time.time()
        r = subprocess.run(argv, env=env)
    if ended_by_term(r.returncode):
        print(f"shoal view: the client was ended (SIGTERM); the session keeps running. The health quorum ends a card's "
              f"client left attached while the maintainer is offline, or one holding a context restart far past its "
              f"limit (after a page), so the wakes or the restart it held go through")
        return 0
    if r.returncode != 0 and binary and replaced(binary):
        # Claude Code updated itself while attached: the running client's own binary is gone, so its reconnect
        # (which respawns the background service from that path) fails (measured 2026-10-22: "posix_spawn
        # '...claude.exe (deleted)'"). A fresh client on the new binary reattaches the same session; no turn is taken.
        print("shoal view: Claude Code was updated while attached (the old binary is gone); reattaching on the new "
              "version")
        argv, env = viewer(harness, session if not job else job)
        r = subprocess.run(argv, env=env)
    if r.returncode != 0 and harness == "claude":
        print(f"shoal view: attach exited {r.returncode}: attached in another terminal (attach is exclusive), or the "
              f"background service is down (`claude daemon status`). Nothing was resumed or started.")
    return r.returncode


REATTACH_MAX = 3


def ended_by_term(rc: int) -> bool:
    """A client that exited on SIGTERM: by the signal itself, or by a handler exiting 128+15."""
    return rc in (-signal.SIGTERM, 128 + signal.SIGTERM)
REATTACH_WINDOW_S = 60  # how close to the client's end a restart must be (measured: a client dropped 12 s after one)
SERVICE_START = re.compile(r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\] \[supervisor\] .*daemon start")


def service_restarted_since(t: float) -> bool:
    """True when the Claude background service logged a start after `t` (epoch seconds): its log names each start
    (`[supervisor] ─── daemon start ───`)."""
    import datetime as _dt
    from backends import claude_bases
    lines = []
    for b in claude_bases():  # each account's service logs its own starts; any one drops that account's clients
        p = os.path.join(b, "daemon.log")
        try:
            with open(p, "rb") as fh:
                fh.seek(max(os.path.getsize(p) - 65536, 0))
                lines += fh.read().decode(errors="replace").splitlines()
        except OSError:
            continue
    for ln in reversed(lines):
        m = SERVICE_START.match(ln)
        if m:
            ts = _dt.datetime.strptime(m.group(1)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_dt.timezone.utc).timestamp()
            return ts >= t - 1
    return False


def replaced(binary: str) -> bool:
    """True when the binary a client was started from no longer exists, or the name now resolves elsewhere (an update
    replaced the package while the client ran)."""
    if not os.path.exists(binary):
        return True
    try:
        from backends import tool_which
        now = tool_which("claude")
        return bool(now) and os.path.realpath(now) != binary
    except Exception:  # noqa: BLE001
        return False


def flush_input() -> None:
    """Discard pending terminal input, so nothing typed at a card reaches the harness client."""
    if sys.stdin.isatty():
        import termios
        try:
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        except termios.error:
            pass


def _getkey(timeout: float, changed=None) -> str:
    """One keypress within `timeout` seconds, '' on timeout. Raw mode only when stdin is a tty. With `changed` (a
    callable), it is checked every REBUILD_POLL_S, and a True ends the wait early ('')."""
    import select
    end = time.time() + timeout

    def waits():  # the slices to wait in: the whole timeout, or REBUILD_POLL_S each until `changed` says so
        while True:
            left = max(0.0, end - time.time())
            yield min(left, REBUILD_POLL_S) if changed is not None else left
            if end - time.time() <= 0 or (changed is not None and changed()):
                return
    if not sys.stdin.isatty():
        for s in waits():
            time.sleep(s)
        return ""
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        # TCSAFLUSH (setcbreak's default) drops a key typed just before a refresh/prompt.
        # Cards and observers must preserve that pending Enter or detach key.
        tty.setcbreak(fd, termios.TCSANOW)
        for s in waits():
            r, _, _ = select.select([sys.stdin], [], [], s)
            if r:
                return sys.stdin.read(1)
        return ""
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


# how often a role card looks for a new status rebuild (one stat of the cache file)
REBUILD_POLL_S = 1.0


def _cache_stamp() -> int:
    import ui_status
    return ui_status.cache_stamp()


def rebuilt_since(stamp: int):
    """A check that is True once the status cache was written after `stamp` (`ui_status.cache_stamp`): a card refreshes on
    the rebuild instead of waiting out its CARD_REFRESH_S, so a new state reaches the agents list within a second of the
    rebuild rather than up to 15 s after it (an open question waited for the card's next refresh)."""
    return lambda: _cache_stamp() != stamp


def card(sid: str, slug: str, force: bool = False, rows_out: list | None = None) -> str:
    """The card text; the role's status row is appended to `rows_out` when given (the app status report)."""
    import ui_status
    doc = ui_status.cached_status([sid], force=force)
    s = doc["shoals"][0] if doc["shoals"] else {"error": "no such shoal"}
    if s.get("error"):
        return f"{sid}: {s['error']}"
    r = next((x for x in s["roles"] if x["slug"] == slug), None)
    if r is None:
        return f"{slug}: not a role of {sid}"
    if rows_out is not None:
        rows_out.append(dict(r, as_of=doc.get("ts")))  # when the status it came from was read (`ui_status.card_view`)
    import re as _re
    tag = _re.sub(r"-[0-9]{8}-[0-9]{6}$", "", sid)
    # Herdr draws the pane border title as plain text, so the card's own first line carries the colors:
    # the shoal tag in blue, the role bold in green (maintainer, 2026-10-12)
    head = [f"\x1b[38;2;137;180;250m{tag}\x1b[0m / \x1b[1;38;2;166;227;161m{slug}\x1b[0m"
            f"  \x1b[2m({r['tag']}, {r['harness']} {r['model'] or ''}, fill={r['fill']})\x1b[0m",
            f"shoal {sid} {s['gen']}" + (f"  {ui_status.offline_word(s['mode'])}" if s["mode"]["offline"] else "")
            + ("  FREEZE" if s["mode"]["freeze"] else "")]
    rows = [["status", f"{ui_status.status_label(r)}  ({ui_status._age(r['status_age_s'])})"],
            ["session", r["session"]], ["watcher", r["watcher"]],
            *([["host", f"{r['host']} via ssh, state {ui_status._age(r['remote_status'].get('age_s'))} old"
                        + ("  (STALE: host not answering)" if r["remote_status"].get("stale") else "")]]
              if r.get("remote_status") else []),
            ["last write", f"{ui_status._age(r['last_write_age_s'])} ago"], ["active", r["active"] or "-"]]
    for n in r["next"]:
        rows.append(["next", n["item"] + (f"  blocked: {n['blocker']}" if n["blocker"] else "")
                     + ("  (STALE)" if n["stale"] else "")])
    if r["wait"]:
        w = r["wait"]
        rows.append(["wait", f"{w['sub']} on {w['target'] or '-'}: {w['holder'] or ''}"])
        if str(w.get("target") or "").startswith("job:"):
            try:
                import jobs as _jobs
                m = _jobs.job_meta(sid, w["target"][4:], slug)
                st = _jobs.unit_state(m["unit"]).get("ActiveState", "?") if m else "unknown"
                last = _jobs.last_line(m.get("log", "")) if m and st == "active" else ""
                rows.append(["job", st + (f": {last}" if last else "")])
            except Exception:  # noqa: BLE001 - a card never fails on a job probe
                pass
    for i, a in enumerate(r["asks"], 1):
        rows.append([f"ask {i}", " ".join(str(a).split())])
    for j, h in enumerate(r.get("asks_held") or [], 1):
        # a held ask stays findable: one the maintainer deferred reads `held (deferred by the maintainer)`
        rows.append([f"held ask h{j}", f"{h.get('label') or 'held'}: " + " ".join(str(h.get("ask") or "").split())])
    if r.get("says"):
        rows.append(["it says", " ".join(str(r["says"]).split())])
    if r.get("dismissed"):
        rows.append(["dismissed", "until something new is raised (`shoal dismiss --undo` brings it back)"])
    if r["offers_open"]:
        rows.append(["offers", f"{r['offers_open']} open"])
    reasons = [ui_status.ATTENTION.get(x, x) for x in r["can_progress"]["reasons"] if x != "parked"]
    rows.append(["attention", ", ".join(reasons) or "-"])
    paint = ({1: lambda v, row: ui_status.state_color(v) if row[0] in ("status", "session") else ""}
             if ui_status.use_color() else None)
    table = ui_status.ascii_table(["field", "value"], rows, ui_status.term_width(), flex=(1,), paint=paint)
    return "\n".join(head + [table])


def stub(sid: str, slug: str, spec_path: str = "") -> int:
    """The role card loop: Enter attaches, `r` refreshes, `q` leaves to a shell. Read-only."""
    import ui_term
    watch = ui_term.CodeWatch()
    try:
        import ui_app
        report = ui_app.in_core_terminal()  # the Herdr app: the card reports the role's state itself (OSC 7501)
        if report:
            # a card that died during an attach left that mark set; and until the first status read lands (a cold one
            # takes tens of seconds after a restart), the labels a last run left are not live: the agents list greys them
            _marks(ui_app, {ui_app.ATTACH_LABEL: "", ui_app.STALE_LABEL: "starting"})
    except Exception:  # noqa: BLE001 - the app adapter can never take a 0.9.3 card down
        ui_app, report = None, False
    try:
        while True:
            try:
                return _stub_loop(sid, slug, spec_path, watch, ui_app if report else None)
            except KeyboardInterrupt:  # `q` leaves a card: a stray Ctrl-C ending it leaves a pane with no role in it
                pass
    finally:
        if report:
            sys.stdout.write(ui_app.OSC_CLEAR)
            sys.stdout.flush()
            _marks(ui_app, {ui_app.NEED_LABEL: "", ui_app.ASKS_LABEL: "", ui_app.ASKS_BADGE_LABEL: "",
                            ui_app.GROUP_LABEL: "", ui_app.STATE_LABEL: "", ui_app.DETAIL_LABEL: "",
                            ui_app.STALE_LABEL: "", ui_app.ASOF_LABEL: "", ui_app.UPDATED_LABEL: ""})


def _stub_loop(sid: str, slug: str, spec_path: str, watch, ui_app) -> int:
    """`ui_app`: the adapter module when this card reports to the Herdr app, else None."""
    import routes
    import ui_term
    force = False
    latch = ui_app.DoneLatch() if ui_app is not None else None
    sent = None
    need = None  # the labels last written (shoal.need, shoal.asks); None: not yet written, so stale ones are cleared
    client = None  # the session's turn as the last attach's client reported it (`_client_turn`)
    while True:
        watch.check()
        # re-read each tick: a role moved to another host (its spec `server`) is attached there at once
        remote = _remote_host(sid, slug, spec_path)
        routed = bool(remote) and routes.route(remote) is not None
        rows: list = []
        stamp = _cache_stamp()  # before the read: a rebuild landing during it refreshes the card again at once
        try:
            body = card(sid, slug, force, rows)
        except Exception as exc:  # noqa: BLE001 - a card never crashes the pane
            body = f"{slug}: status unavailable ({exc})"
        force = False
        osc = ""
        if ui_app is not None and rows:
            try:
                import ui_herdr
                row, ahead = _card_row(sid, slug, spec_path, rows[0], client)
                osc = ui_app.report_text(row, ui_herdr.shoal_tag(sid), latch, sent)
                sent = osc or sent
                now = _card_labels(ui_app, row, ahead)
                if now != need:
                    _marks(ui_app, now)
                    need = now
                _mark_asof(ui_app, rows[0])
            except Exception:  # noqa: BLE001 - a report never breaks the card
                pass
        if routed:
            up = routes.reachable(remote)
            keys = (f"runs on {remote} (ssh{'' if up else ': unreachable now'})   [enter] attach   [r] refresh   [q] shell")
        elif remote:
            keys = f"runs on {remote}: attach from that host's viewer (no route here)   [r] refresh   [q] shell"
        else:
            keys = "[enter] attach   [r] refresh   [q] shell"
        sys.stdout.write(ui_term.fit_frame(body, "\x1b[2m" + keys + f"   (refresh every {CARD_REFRESH_S}s; viewing "
                                           f"never wakes the role)\n{DETACH_HINT}\x1b[0m") + osc)
        sys.stdout.flush()
        k = _getkey(CARD_REFRESH_S, rebuilt_since(stamp))
        if k in ("q", "Q"):
            return 0
        if k in ("r", "R"):
            force = True
        if k in ("\r", "\n") and remote and not routed:
            continue  # nothing to attach here: the session lives on another host with no route from here
        if k in ("\r", "\n") and routed:
            flush_input()
            with _report_during(sid, slug, ui_app) as seen:
                remote_attach(remote, sid, slug)
            client = seen.get("client") or client
            sent = _after_attach(ui_app)
            if latch is not None:
                latch.looked()
            print("\x1b[2m(back to the card in 3s)\x1b[0m")
            time.sleep(3)
            continue
        if k in ("\r", "\n"):  # Enter only: a typed word must never start an attach
            flush_input()
            # a fresh process, so the attach always runs the current code: a card lives for days, and
            # an in-process viewer kept a fixed bug alive in every open card (measured 2026-10-12)
            with _report_during(sid, slug, ui_app) as seen:
                run_attached(_view_cmd(sid, slug, spec_path))
            client = seen.get("client") or client
            sent = _after_attach(ui_app)
            if latch is not None:
                latch.looked()
            print("\x1b[2m(back to the card in 3s)\x1b[0m")
            time.sleep(3)


def _card_labels(ui_app, row: dict, ahead: str = "") -> dict:
    """The labels a role card keeps on its terminal for the agents list: its badge's cause and asks, its derived
    group, state and detail, why that state is not live yet ("" when it is): `ahead` when the card shows the row
    ahead of its status (`ui_status.card_view`), else the row's own reason, and when the role last wrote its state
    or queue (an absolute UTC time, so the list counts it up between reads)."""
    import ui_status
    rep = ui_app.card_report(row, "")
    group, state, detail = ui_app.role_agent(row)
    return {ui_app.NEED_LABEL: rep.get("need", ""), ui_app.ASKS_LABEL: str(rep.get("asks") or ""),
            ui_app.ASKS_BADGE_LABEL: "1" if rep.get("asks_badge") else "", ui_app.GROUP_LABEL: group,
            ui_app.STATE_LABEL: state, ui_app.DETAIL_LABEL: detail,
            ui_app.STALE_LABEL: ahead or ui_status.row_stale(row), ui_app.HOST_LABEL: str(row.get("host") or ""),
            ui_app.UPDATED_LABEL: str(row.get("status_ts") or "")}


def _card_row(sid: str, slug: str, spec_path: str, row: dict, client: dict | None = None) -> tuple[dict, str]:
    """(row, why) this card shows: its status row, or what it knows sooner while that row still says the role needs
    your answer (`ui_status.card_view`): your reply written on this host, or the role's session running again. Only
    then does it read the session itself, through the listing the host's cards share, so a quiet card costs nothing.
    `client`: the session's turn as the client attached under this card last reported it (`_client_turn`), the newer
    of the two reads, and the only one for a role on another host."""
    import ui_status
    agent = row.get("agent") if isinstance(row.get("agent"), dict) else {}
    if agent.get("group") != "needs-you" or agent.get("state") not in ("asked", "question"):
        return row, ""
    try:
        live = ui_status.live_turn(sid, slug, spec_path) if row.get("session") != "remote" else None
        if client and (live is None or float(client.get("t") or 0) > float(live.get("t") or 0)):
            live = client
        return ui_status.card_view(row, ui_status.read_reply(sid, slug), live)
    except Exception:  # noqa: BLE001 - the status row is always there to show
        return row, ""


def _mark_asof(ui_app, row: dict) -> None:
    """Label when the status this card read was built (`shoal.asof`), when this card is the first on its host to read
    that status (`ui_status.claim_asof`): the agents list's header says how old the status is from the newest."""
    import ui_status
    ts = str(row.get("as_of") or "")
    if ts and ui_status.claim_asof(ts):
        _mark(ui_app, ui_app.ASOF_LABEL, ts)


def _after_attach(ui_app) -> None:
    """After an attach, the card's next report is written again whatever it last sent (returns the new `sent`: None).
    A Codex client writes the pane's report itself (`app=codex`) and takes it with it when it exits, and the card held
    back an unchanged `done` report, so the role left the agents list for good (measured 2026-11-18: it-architect after a
    detach). The attached mark is cleared again too: a card's own report is what that mark holds back."""
    if ui_app is not None:
        _mark_attached(ui_app, "")
    return None


def _mark_attached(ui_app, value: str) -> None:
    """Say on this terminal whether a client is attached under the card ("" removes it), so a rebuild of the roles tabs leaves it open."""
    try:
        ui_app.hc_label(os.environ["HC_TERMINAL_ID"], {ui_app.ATTACH_LABEL: value})
    except Exception:  # noqa: BLE001 - a label never breaks an attach
        pass


def _marks(ui_app, labels: dict) -> None:
    """Set labels on this card's terminal in one call ("" removes one)."""
    try:
        ui_app.hc_label(os.environ["HC_TERMINAL_ID"], labels)
    except Exception:  # noqa: BLE001 - a label never breaks a card
        pass


def _mark(ui_app, key: str, value: str) -> None:
    """Set one label on this card's terminal ("" removes it)."""
    try:
        ui_app.hc_label(os.environ["HC_TERMINAL_ID"], {key: value})
    except Exception:  # noqa: BLE001 - a label never breaks a card
        pass


def _core_status(ui_app) -> tuple[bool, dict | None]:
    """(read, report): the OSC 7501 report the core holds for this card's terminal (its root record; None when it holds
    none), and whether the terminal could be read at all (False: nothing is known, so nothing is judged lost)."""
    try:
        t = ui_app.hc_get(os.environ["HC_TERMINAL_ID"])
    except Exception:  # noqa: BLE001 - an unread terminal leaves the reports as they were
        return False, None
    if not isinstance(t, dict) or "status" not in t:
        return False, None
    return True, t["status"] if isinstance(t["status"], dict) else None


def _client_turn(ui_app, own: str) -> dict | None:
    """The session's turn as the client attached under this card reports it, in `live_turn`'s form {session, prompt,
    t}: Claude Code's attach client reports its session itself (`app=claude-code`), at once, and `t` is when the core
    took that report (`status_ms`). None while the core holds the card's own report (`own`, the card's app) or none, or
    the terminal cannot be read. The status a card reads can have been read before your answer in that client, so this
    is what says the question closed (measured 2026-11-26: a role's card read its question still open from the other
    host for one rebuild after the answer, and wrote `blocked` over the client's `working`: the row chimed back into
    Needs you)."""
    try:
        t = ui_app.hc_get(os.environ["HC_TERMINAL_ID"])
    except Exception:  # noqa: BLE001 - an unread terminal says nothing
        return None
    rep = t.get("status") if isinstance(t, dict) else None
    if not isinstance(rep, dict) or not rep.get("app") or rep.get("app") == own:
        return None
    state, ms = str(rep.get("state") or ""), t.get("status_ms")
    return {"session": state, "prompt": state == "blocked" and rep.get("kind") == "question",
            "t": ms / 1000 if isinstance(ms, (int, float)) and ms > 0 else time.time()}


_OSC_APP = re.compile(r"[;:]app=([^:\x1b]*)")


def _osc_app(osc: str) -> str:
    """The `app` an OSC 7501 report names ("" when none)."""
    m = _OSC_APP.search(osc or "")
    return m.group(1) if m else ""


@contextlib.contextmanager
def _report_during(sid: str, slug: str, ui_app, make=None):
    """Keep the role's status current on the agents list through an attach. The card's loop waits on the attach, and a pane
    can stay attached for hours, so a role's last report froze there: `blocked` long after the answer (measured 2026-11-06:
    three of eight needs-you rows). The core has no verb for this, so it goes through the terminal, as the loop's own report
    does; only a changed report is written, because the attached client is drawing on the same terminal. A Claude card
    writes each change. Other harnesses write their own report (Codex's `app=codex`), so two reporters would take turns on
    one row, and those cards write a change only while the core holds the card's own report.

    The attached client can also take the report away: Claude Code's attach client reports its session itself
    (`app=claude-code`), and clears that report (the terminal's root record) when its link to the background service
    drops, as at the service's self-restart for an update, while the client stays attached. With the report gone the app
    lists no agent for the terminal, so the row left the agents list while the person was working in that session
    (measured 2026-11-25: a seat attached through its card read `agent: null` from the restart on, its labels still
    `working`), and a card that writes only changes never wrote its unchanged report again. So each refresh reads what
    the core holds for the terminal (`hc get`), and when it holds no report the card writes its own again, whatever the
    harness. A Claude card also writes its own over a report its client wrote, once it has read that report's turn,
    unless the client is at a question or permission prompt; another harness's client report is left to it.

    `make`: what the card would report now, as (osc, writes_changes); the role's own by default. The agents list's
    labels are another matter: they go through the core, not the terminal, so a role card keeps them current through an
    attach whatever its harness (measured 2026-11-10: three attached cards had no group, so their rows sat in the old
    sections until a detach).

    Yields a dict that holds, as `client`, the session's turn as the attached client last reported it (`_client_turn`,
    read each second and once more as the attach ends): the card shows the row from it here and after the attach, so an
    answer given in the client is not undone by a status read before it."""
    seen: dict = {}
    if ui_app is None:
        yield seen
        return
    import ui_herdr
    stop = threading.Event()
    _mark_attached(ui_app, "1")
    marked: list = [None]  # the labels last written by this attach

    def sample() -> bool:
        """Read the client's report into `seen`; True when its turn moved (a question opened or closed)."""
        got = _client_turn(ui_app, slug)
        if got is None:
            return False
        was, seen["client"] = seen.get("client"), got
        return was is None or (was.get("session"), was.get("prompt")) != (got.get("session"), got.get("prompt"))

    def role_osc() -> tuple[str | None, bool]:
        rows: list = []
        card(sid, slug, False, rows)
        if not rows:
            return None, False
        sample()
        row, ahead = _card_row(sid, slug, "", rows[0], seen.get("client"))
        try:
            labels = _card_labels(ui_app, row, ahead)
            if labels != marked[0]:
                _marks(ui_app, labels)
                marked[0] = labels
            _mark_asof(ui_app, rows[0])
        except Exception:  # noqa: BLE001 - the labels never hold up the report
            pass
        return ui_app.report_text(row, ui_herdr.shoal_tag(sid)), row.get("ecosystem") == "claude"

    def write(osc: str) -> None:
        sys.stdout.write(osc)
        sys.stdout.flush()

    def report() -> None:
        last = None  # the report this attach last wrote
        while True:
            stamp = _cache_stamp()
            try:
                osc, changes = (make or role_osc)()
                if osc and osc != last and changes:
                    write(osc)
                    last = osc
                elif osc or last:
                    read, held = _core_status(ui_app)
                    if read and held is None:  # the client took the report away: the card's own goes back
                        write(osc or last)
                        last = osc or last
                    elif read and osc and osc != last and _osc_app(osc) and held.get("app") == _osc_app(osc):
                        write(osc)  # the core holds the card's report, not the client's: keep it current
                        last = osc
                    elif read and osc and changes and _osc_app(osc) and held.get("app") not in ("", _osc_app(osc)) \
                            and held.get("state") != "blocked":
                        # a Claude card takes the row back from its attach client's report (read into `seen` above):
                        # that report names no role, so the row showed the provider's plain icon and the card's machine
                        # in place of the role's account badge and host, flipping at each turn boundary (measured
                        # 2026-11-27: two roles on another host read as moving between accounts). A client at a question
                        # or permission prompt keeps its report: that is the live signal of a question asked in it
                        write(osc)
                        last = osc
            except Exception:  # noqa: BLE001 - a report never breaks an attach
                pass
            # the next refresh: CARD_REFRESH_S on, the status's next rebuild, as the card's own loop does, or the
            # client's turn moving: read each second, so an answer in the client moves the row at once and is in hand
            # when the person detaches seconds later (measured 2026-11-26: read only at each refresh, the last read
            # before a quick detach still had the question open, and the row sat in Needs you until a rebuild)
            end, rebuilt = time.time() + CARD_REFRESH_S, rebuilt_since(stamp)
            while not stop.wait(max(0.0, min(REBUILD_POLL_S, end - time.time()))):
                if time.time() >= end or rebuilt() or (make is None and sample()):
                    break
            if stop.is_set():
                return

    t = threading.Thread(target=report, daemon=True)
    t.start()
    try:
        yield seen
    finally:
        stop.set()
        t.join(1)
        if make is None:
            try:
                sample()  # the client's last word, for the card after the detach
            except Exception:  # noqa: BLE001 - an unread terminal says nothing
                pass
        _mark_attached(ui_app, "")


def _remote_host(sid: str, slug: str, spec_path: str = "") -> str:
    """The other host a role runs on, or "" when it runs here (or cannot be resolved)."""
    try:
        from roles import ShoalSpec, find_spec, host_of, is_local
        spec = ShoalSpec.load(find_spec(sid, spec_path))
        role = spec.role(slug)
        return host_of(role, spec) if role is not None and not is_local(role, spec) else ""
    except Exception:  # noqa: BLE001 - a card never fails on this annotation
        return ""


def _view_cmd(sid: str, slug: str, spec_path: str, harness: str = "", session: str = "", label: str = "") -> list[str]:
    """`shoal view` for one attach, run as a child process of the card."""
    argv = [sys.executable, os.path.join(PKG, "cli.py"), "view"]
    if harness:
        return argv + ["--harness", harness, "--session", session, "--label", label]
    return argv + [sid, slug] + (["--spec", spec_path] if spec_path else [])


def registry_follow(harness: str, session: str, label: str, job: str = "") -> tuple[str, str, str]:
    """(harness, session, job) this card should show now: its saved registry entry's, matched by label. A card's
    command line carries the ids it was opened with, and a handover moves the entry to a new job, so a card that never
    re-read the registry kept showing the retired session (measured 2026-10-24: shoal-architecture-evolution's card on
    4decf3de, four days after it opened, while the registry held the new job). A handover can also change the harness
    (Claude to OpenCode and back, 2026-11-09), so the label alone decides; an entry on the card's own harness wins
    only if two share the label."""
    try:
        import ui_herdr
        rows = [e for e in ui_herdr.local_standalone() if (e.get("label") or e["session"][:12]) == label]
        rows = [e for e in rows if e.get("harness") == harness] or rows
        if len(rows) == 1 and rows[0].get("harness"):
            return rows[0]["harness"], rows[0]["session"], rows[0].get("job", "") or ""
    except Exception:  # noqa: BLE001 - the registry is a convenience: keep the ids the card was opened with
        pass
    return harness, session, job


def registry_view_args(harness: str, session: str, label: str) -> tuple[str, str]:
    """(model, effort) saved on this standalone seat's registry entry, matched by session or label, so its
    card resumes the client with the model and effort the seat was created with (`muse-new --model/--effort`,
    saved by `ui pick`). ('', '') when the entry carries neither: the harness defaults then apply."""
    try:
        import ui_herdr
        for e in ui_herdr.local_standalone():
            if e.get("harness") == harness and (e["session"] == session
                                                or (e.get("label") or e["session"][:12]) == label):
                return e.get("model", "") or "", e.get("effort", "") or ""
    except Exception:  # noqa: BLE001 - the registry is a convenience: fall back to the harness defaults
        pass
    return "", ""


def follow_successor(entry: dict, succ: dict) -> str:
    """Point a saved standalone entry at its `/bg` successor (session and job), by atomic replace with a one-time
    backup of the registry file. The note the card shows, or '' when the entry moved under us (nothing written)."""
    import ui_herdr
    orig = str(entry.get("session") or "")
    ok = ui_herdr.update_standalone(entry, {"session": succ["sessionId"], "job": succ["id"], "seen_utc": _iso(time.time()),
                                            "bg_followed_from": orig}, backup=True)
    return f"followed /bg successor {succ['id']} (was {orig[:8]})" if ok else ""


def standalone_tick(harness: str, session: str, label: str, job: str = "", pick: int = 0,
                    listed: tuple[float, list] | None = None) -> dict:
    """One refresh of a local standalone Claude card: resolve_standalone on its saved entry, then act on it. A listed
    session refreshes the entry's `seen_utc` (at most every SEEN_REFRESH_S); a unique successor is followed; with
    `pick` (a digit the operator pressed) the numbered candidate of a `pick` decision is followed. Never stops,
    kills or resumes a session. {"action": "none"} when the seat has no saved entry (the attach path decides)."""
    entry, entries = registry_entry(harness, session, label)
    if harness != "claude" or entry is None:
        return {"action": "none", "successors": [], "message": ""}
    import ui_herdr
    import ui_status
    # `listed`: (when it was taken, rows), a listing this tick already holds
    t0, rows = listed if listed is not None else (time.time(), None)  # t0 before the listing: a job started after it cannot be missing
    d = resolve_standalone(ui_status.claude_rows() if rows is None else rows, entry, entries, claude_jobs_dir())
    if d["action"] == "attach" or (d["action"] == "refuse" and d["row"] is not None):
        if (_epoch(entry.get("seen_utc")) or 0) < t0 - SEEN_REFRESH_S:
            ui_herdr.update_standalone(entry, {"seen_utc": _iso(t0)})
    chosen = (d["successors"][0] if d["action"] == "follow" else
              d["successors"][pick - 1] if d["action"] == "pick" and 1 <= pick <= len(d["successors"]) else None)
    if chosen is not None:
        note = follow_successor(entry, chosen)
        d.update(action="followed" if note else "refuse", followed=chosen,
                 message=note or "the saved entry changed while following its /bg successor: refresh")
    return d


def standalone_stub(harness: str, session: str, label: str, host: str = "", job: str = "") -> int:
    try:
        import ui_app
        # only a local Claude session can be read; the card checks the harness each tick, as a handover can change it
        report = ui_app.in_core_terminal() and not host
    except Exception:  # noqa: BLE001 - the app adapter can never take a card down
        ui_app, report = None, False
    try:
        while True:
            try:
                return _standalone_loop(harness, session, label, host, job, ui_app if report else None)
            except KeyboardInterrupt:  # as for a role's card: `q` leaves
                pass
    finally:
        if report:
            sys.stdout.write(ui_app.OSC_CLEAR)
            sys.stdout.flush()
            _marks(ui_app, {ui_app.GROUP_LABEL: "", ui_app.STATE_LABEL: "", ui_app.DETAIL_LABEL: ""})


def _seat_entry(label: str) -> dict:
    """The seat's registry entry ({} when unreadable): its `dismissed` (closed in the viewer), `needs_dismissed` (a
    dismissed reply) and declared `wait`."""
    try:
        import ui_herdr
        return next((e for e in ui_herdr.load_standalone(raw=True)
                     if not e.get("host") and (e.get("label") or e["session"][:12]) == label), {})
    except Exception:  # noqa: BLE001 - an unreadable registry leaves the row in its own group
        return {}


def _seat_dismissed(label: str) -> bool:
    """The seat is closed in the viewer (the registry's `dismissed`): its row goes in the agents list's Dismissed group."""
    return bool(_seat_entry(label).get("dismissed"))


class _SeatReport:
    """A local standalone card's reports to the app: its session's state each refresh, `done` once when a turn the card saw
    running has ended, and the same through an attach (`_report_during`: the Claude client's own report can be cleared
    under it)."""

    def __init__(self, ui_app, label: str):
        self.ui_app, self.label = ui_app, label
        self.latch = ui_app.DoneLatch()
        self.prev, self.ended, self.sent = None, "", None
        self.marked = None  # the group and state labels last written

    def text(self, session: str, job: str, rows: list | None = None, harness: str = "claude") -> str:
        import ui_status
        if harness == "claude":
            rep = self.ui_app.standalone_report(ui_status.claude_rows_cached()[1] if rows is None else rows, session, job,
                                                self.label)
        else:  # Muse, Codex and OpenCode: the harness's status line, so a declared wait shows instead of the app's bare idle
            rep = self.ui_app.native_report(harness, session, self.label, _seat_entry(self.label).get("cwd", ""))
        if rep is None:
            wd = _seat_entry(self.label).get("watchdog_state")
            if not (isinstance(wd, dict) and wd.get("alert")):
                return ""
            # its harness does not answer, so nothing reports the seat: the watchdog's alert keeps its row (needs you)
            rep = {"state": "idle", "kind": "", "need": "", "title": f"standalone/{self.label}", "msg": "", "turn": "dead",
                   "bg": 0, "ended": ""}
        if self.prev == "working" and rep["state"] == "idle":
            self.ended = _iso(time.time())
        self.prev = rep["state"]
        if harness != "claude" and not rep.get("ended") and self.ended:
            # those report no turn end, so a wait declared before the turn this card saw end would never lapse
            rep = dict(rep, ended=self.ended)
        entry = _seat_entry(self.label)
        agent = self.ui_app.standalone_agent(rep, bool(entry.get("dismissed")), entry)
        if agent != self.marked:
            _marks(self.ui_app, {self.ui_app.GROUP_LABEL: agent[0], self.ui_app.STATE_LABEL: agent[1],
                                 self.ui_app.DETAIL_LABEL: agent[2]})
            self.marked = agent
        osc = self.ui_app.standalone_text(rep, self.label, self.latch, self.ended, self.sent)
        self.sent = osc or self.sent
        return osc

    def looked(self) -> None:
        self.latch.looked()
        self.prev = None


def _standalone_loop(harness: str, session: str, label: str, host: str = "", job: str = "", ui_app=None) -> int:
    """`ui_app`: the adapter when this card reports its session to the Herdr app, else None."""
    import ui_term
    watch = ui_term.CodeWatch()
    notice, pick = "", 0
    seat = _SeatReport(ui_app, label) if ui_app is not None else None
    while True:
        watch.check()
        d = {"action": "none", "message": ""}
        listed = None
        if not host:
            was = harness
            harness, session, job = registry_follow(harness, session, label, job)
            if harness != was:
                notice = f"this seat moved from {was} to {harness} session {session}: the card follows it"
                pick = 0
                if seat is not None:  # the last report was the old session's; a fresh latch for the new one
                    sys.stdout.write(ui_app.OSC_CLEAR)
                    _marks(ui_app, {ui_app.GROUP_LABEL: "", ui_app.STATE_LABEL: "", ui_app.DETAIL_LABEL: ""})
                    seat = _SeatReport(ui_app, label)
        if not host and harness == "claude":
            try:
                import ui_status
                # one listing a tick, and one per host for every card (`claude_rows_cached`): the /bg check and the report share it
                listed = ui_status.claude_rows_cached() if seat is not None else (time.time(), ui_status.claude_rows())
                d = standalone_tick(harness, session, label, job, pick, listed)
            except Exception as exc:  # noqa: BLE001 - a card never crashes the pane
                d = {"action": "none", "message": f"/bg successor check unavailable ({exc})"}
            if d["action"] == "followed":
                notice = d.pop("message")  # shown on the card from now on (cards keep no log)
                session, job = d["followed"]["sessionId"], d["followed"]["id"]
        pick = 0
        if not host and harness == "claude" and d["action"] in ("two-live", "pick", "refuse"):
            keys = ("[1-%d] follow that one   " % len(d["successors"]) if d["action"] == "pick" else
                    "" if d["action"] == "two-live" else "[enter] attach   ")
            sys.stdout.write(f"\x1b[2J\x1b[H\x1b[1m{label}\x1b[0m  (standalone {harness} session {session})\n\n"
                             + (f"\x1b[32m{notice}\x1b[0m\n" if notice else "")
                             + f"\x1b[33m{d['message']}\x1b[0m\n\n"
                             f"\x1b[2m{keys}[r] refresh   [q] shell\n{DETACH_HINT}\x1b[0m\n")
            sys.stdout.flush()
            k = _getkey(60)
            if k in ("q", "Q"):
                return 0
            if d["action"] == "pick" and k.isdigit():
                pick = int(k)
            elif d["action"] == "refuse" and k in ("\r", "\n"):
                flush_input()
                run_attached(_view_cmd("", "", "", harness=harness, session=session, label=label)
                               + (["--job", job] if job else []))
                time.sleep(2)
            continue
        if host:
            import routes
            up = routes.reachable(host)
            sys.stdout.write(f"\x1b[2J\x1b[H\x1b[1m{label}\x1b[0m  (standalone {harness} session {session} on {host})\n\n"
                             f"\x1b[2m[enter] attach over ssh{'' if up else ' (unreachable now)'}   [q] shell\n"
                             f"{DETACH_HINT}\x1b[0m\n")
            sys.stdout.flush()
            k = _getkey(60)
            if k in ("q", "Q"):
                return 0
            if k in ("\r", "\n"):
                flush_input()
                remote_attach(host, "", "", standalone=(harness, session, label.rsplit("@", 1)[0], job))
                time.sleep(2)
            continue
        import backends as _be
        import exec_harness as _eh
        hint = (DETACH_HINT if not _eh.is_exec(harness) else
                f"this card hosts the {harness.capitalize()} client itself: quit {harness} to come back here; the "
                "session is saved on disk and [enter] resumes it (a name that does not exist yet starts a new session)")
        osc = ""
        if seat is not None and harness in _be.ecosystems():
            try:
                osc = seat.text(session, job, listed[1] if listed else None, harness=harness)
            except Exception:  # noqa: BLE001 - a report never breaks the card
                pass
        sys.stdout.write(f"\x1b[2J\x1b[H\x1b[1m{label}\x1b[0m  (standalone {harness} session {session})\n\n"
                         + (f"\x1b[32m{notice}\x1b[0m\n" if notice else "")
                         + (f"\x1b[33m{d['message']}\x1b[0m\n" if d.get("message") else "")
                         + f"\x1b[2m[enter] attach   [q] shell\n{hint}\x1b[0m\n" + osc)
        sys.stdout.flush()
        # a card that reports refreshes far more often: its 5 minutes was too slow for a live state
        k = _getkey(SEAT_REFRESH_S if seat is not None and harness == "claude" else
                    NATIVE_SEAT_REFRESH_S if seat is not None and (harness == "opencode" or _eh.is_exec(harness)) else 300)
        if k in ("q", "Q"):
            return 0
        if k in ("\r", "\n"):
            flush_input()
            # the attach's reporter is a thread of its own with its own state: nothing it touches is the loop's, and a
            # fresh latch says no `done` while you are in the session
            # a Muse or Codex client draws its own report, so for those the labels are kept current (they had frozen
            # through an attach: 2026-11-14, a seat read session-blocked for an hour after it cleared its wait) and the
            # card's report is written only where the core holds none, or holds the card's own
            s, j, h, att = session, job, harness, _SeatReport(ui_app, label) if seat is not None else None
            make = lambda: (att.text(s, j, harness=h), h == "claude")
            with _report_during("", "", ui_app, make=make) if att is not None else contextlib.nullcontext():
                run_attached(_view_cmd("", "", "", harness=harness, session=session, label=label)
                               + (["--job", job] if job else []))
            if seat is not None:
                seat.looked()
            time.sleep(2)


def cmd_view(a) -> int:
    import backends as _be
    import exec_harness as _eh
    try:
        if a.session:
            if a.harness not in _be.ecosystems():
                print("shoal view: --session needs --harness " + "|".join(_be.ecosystems()))
                return 2
            label = a.label or f"{a.harness}:{a.session[:12]}"
            if a.dry_run:
                argv, env = viewer(a.harness, a.session, label)
                print(json.dumps({"argv": argv, "env_extra": sorted(k for k in env if k not in os.environ)}))
                return 0
            job = getattr(a, "job", "") or ""
            if getattr(a, "host", ""):
                return (standalone_stub(a.harness, a.session, label, a.host, job) if a.stub else
                        remote_attach(a.host, "", "", standalone=(a.harness, a.session, label.rsplit("@", 1)[0], job)))
            job = getattr(a, "job", "") or ""
            if a.stub:
                return standalone_stub(a.harness, a.session, label, job=job)
            # a routed card on another host was opened with this seat's ids then: attach to the session it holds now
            harness, session, job = registry_follow(a.harness, a.session, label, job) if a.label else (a.harness, a.session, job)
            entry, _ = registry_entry(harness, session, label)
            seat_cwd = str((entry or {}).get("cwd") or "")
            return run_viewer(harness, session, label, job, cwd=seat_cwd)
        if not (a.target_shoal and a.role):
            print("usage: shoal view <shoal> <role> | shoal view --harness H --session ID")
            return 2
        if a.stub and not a.dry_run:
            return stub(a.target_shoal, a.role, a.spec)
        spec, role = resolve_role(a.target_shoal, a.role, a.spec)
        from roles import host_of, is_local
        if not is_local(role, spec):
            import routes
            if a.dry_run:
                print(json.dumps({"argv": routes.view_argv(host_of(role, spec), spec.sid, role.slug), "env_extra": []}))
                return 0
            return remote_attach(host_of(role, spec), spec.sid, role.slug)
        if a.dry_run:
            argv, env = viewer(role.ecosystem, role.session, model=role.model, effort=role.effort,
                               observe=_eh.is_exec(role.ecosystem))
            print(json.dumps({"argv": argv, "env_extra": sorted(k for k in env if k not in os.environ)}))
            return 0
        return run_viewer(role.ecosystem, role.session, f"{spec.sid}/{role.slug}",
                          model=role.model, effort=role.effort, observe=_eh.is_exec(role.ecosystem), cwd=spec.dir)
    except Exception as exc:  # noqa: BLE001
        print(f"shoal view: {exc}")
        return 1


def add_parser(sub) -> None:
    import backends as _be
    p = sub.add_parser("view", help="open the harness client on an existing session (never a wake, never a resume)")
    p.add_argument("target_shoal", nargs="?", default="", metavar="SHOAL")
    p.add_argument("role", nargs="?", default="", metavar="ROLE")
    p.add_argument("--spec", default="")
    p.add_argument("--harness", default="", choices=("", *_be.ecosystems()))
    p.add_argument("--session", default="", help="a standalone session id (not a shoal role); for muse and codex also a session name")
    p.add_argument("--label", default="")
    p.add_argument("--stub", action="store_true", help="role card that attaches on Enter (UI layouts)")
    p.add_argument("--host", default="", help="with --session: the standalone session lives on this routed host")
    p.add_argument("--job", default="", help="with --harness claude: the background job id (stable across /clear)")
    p.add_argument("--dry-run", action="store_true", help="print the client argv (and env NAMES) only")
    p.set_defaults(func=cmd_view)
