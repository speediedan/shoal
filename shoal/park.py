#!/usr/bin/env python3
"""Park a role: no session, so no wakes, conditions or pages, while its queue, offers, claims and blockers are kept.

    shoal park   --spec S --only ROLE[,ROLE] [--note TEXT] [--until <kind>:<ref>] [--force] [--dry-run]
    shoal unpark --spec S --only ROLE[,ROLE] [--by WHO] [--note TEXT] [--account NAME] [--dry-run]
    shoal handoff --spec S --only ROLE [--model M] [--effort X] [--ecosystem E] [--force] [--dry-run]
    shoal remove-role --spec S --only ROLE [--force] [--dry-run]
    shoal remove-session --session LABEL [--force] [--dry-run]

Park, in an order that wakes nothing:
  1. refuse a remote role (park it on its own host) and, unless --force, a role with an active item (its work would
     stop mid-item) or one whose Codex, Muse or OpenCode session a turn or client holds (nothing here can stop it, so
     the role would go on working while it reads as parked);
  2. stop its session through its backend (Claude: every job on its conversation, watched so a respawned worker is
     stopped again);
  3. end every ledger-watch still running for it with SIGKILL, so no exit path can deliver a wake to the stopped
     session, and verify none remains;
  4. clear its session in the spec (the same merge path a restart uses) and record `parked` {at, by, note, until};
  5. append a `role-parked` system event to the ledger, so the digest and the history show who parked it and why.

Unpark is `restart --only ROLE`, which clears `parked`; a full restart keeps parked roles parked. With `--until`, the
health quorum unparks the role itself once that wait target resolves (any provider kind: job:, lease:, gh-run:, gh-pr:,
gh-issue:, az-build:), so a hold that ends on a known event needs nobody to remember it.

Every path that ends a park writes a `role-unparked` system event (`note_unparked`): who (`unparked_by`), what ended it
(`cause`: `unpark`, `restart`, `aux-launch`, or the quorum's `until` and `offer`) and the note. The maintainer gets one plain
message about roles the quorum brought back by itself (`tell_unparked`). Without either, two roles came back when their
parks' end time passed and nothing said so (measured 2026-12-06).

Parked means no session: the role takes no wake, does no work and raises no question until it is unparked. What can still
break that is found, not assumed: `live_while_parked` names a session or watcher a parked role still has, and the health
quorum pages it (`parked-live`).

Auto-park (`features.autopark`, off unless set): a role that holds nothing and has been quiet for a grace period is parked
`--until offer:<role>` by the quorum, and the next offer to it relaunches it. An empty queue is time the role waits on
someone assigning it work, and that wait has no end by itself; parked time is excluded from role-time, so each empty-queue
episode costs at most the grace. `parkable` lists everything that keeps a role out, and each reason errs towards leaving
it alone: a wrongly parked role costs one restart, but a role parked with something open loses its next wake.

Why a verb: measured 2026-10-24, a role had to be parked by hand (a spec edit, `claude stop`, then a `kill -9` of a
watcher still bound to the stopped session, which an incoming offer would have used to resume it), and a role left
waiting on a `hold:` instead would have been paged as stale after `hold_ttl_min`.
"""
from __future__ import annotations

import argparse
import copy
import datetime
import os
import shlex
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

UNPARK_RETRY_MIN = 30  # a quorum run that started an unpark does not start another for this long
AUTOPARK_AFTER_MIN = 60.0
AUTO_CAUSES = ("until", "offer")  # `role-unparked` causes that nobody asked for at that moment: the maintainer is told
UNPARK_MAIL_WAIT_MIN = 15  # the message waits this long for other unparks the quorum started, to name them together


def utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def watchers_of(sid: str, slug: str) -> list[int]:
    """Pids of every `ledger-watch` running for this shoal and role, read from /proc (never from a sidecar)."""
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                argv = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
        except OSError:
            continue
        if "ledger-watch" not in argv or not any(a.endswith(("shoal", "cli.py")) for a in argv[:3]):
            continue
        opt = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
        if opt.get("--shoal") == sid and opt.get("--slug") == slug:
            out.append(int(d))
    return out


def end_watchers(sid: str, slug: str, wait_s: float = 5.0) -> tuple[list[int], list[int]]:
    """(killed, still running) after SIGKILL to every watcher of the role."""
    pids = watchers_of(sid, slug)
    for p in pids:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.time() + wait_s
    left = watchers_of(sid, slug)
    while left and time.time() < deadline:
        time.sleep(0.2)
        left = watchers_of(sid, slug)
    return pids, left


def stop_session(role, dry_run: bool = False) -> str:
    """Stop the role's session through its backend; what was done."""
    from backends import claude_holders, fake_sessions, get as get_backend
    be = get_backend(role.ecosystem)
    if role.ecosystem == "claude":
        rows = be._agents(include_stopped=True)
        jobs = [str(h.get("id")) for h in claude_holders(rows, role.session) if h.get("id")] or [role.session[:8]]
        if dry_run:
            return f"would stop {', '.join(jobs)}"
        if fake_sessions() is not None:
            return f"stopped {', '.join(jobs)} (fake)"
        live = be.retire(jobs)
        return f"stopped {', '.join(jobs)}" + (f"; STILL LIVE: {', '.join(live)}" if live else "")
    if hasattr(be, "stop"):
        if dry_run:
            return f"would stop {role.session}"
        be.stop(role.session)
        return f"stopped {role.session}"
    return f"no {role.ecosystem} stop: the session is idle between wakes, and clearing it ends them"


def under_move(role) -> str:
    """Why nothing else may restart, park or remove this role now ('' when it may): an interrupted `shoal move-role` left
    its record in both shoals, stopped, and only finishing the move says which one it belongs to. Once the role is in the
    new shoal alone (phase `launch`) it is an ordinary parked role there."""
    m = (getattr(role, "parked", None) or {}).get("moving") or {}
    if not m or m.get("phase") == "launch":
        return ""
    return (f"{role.slug} is being moved from {m.get('from')} to {m.get('to')} and the move did not finish: run it again "
            f"to finish it: `{m.get('cmd')}`")


def park(spec, spec_path: str, slugs: list[str], note: str = "", until: str = "", by: str = "user",
         force: bool = False, dry_run: bool = False) -> int:
    from ledger import SYSTEM_WRITER, Ledger, View
    from roles import is_local
    import providers
    if until:
        until, err = providers.normalize(until)
        if err:
            print(f"park: --until {err}")
            return 1
    led = Ledger(spec.sid, root=spec.ledger_dir)
    led.pull()
    view = View(led, spec)
    roles = []
    for s in slugs:
        r = spec.role(s)
        if r is None:
            print(f"park: unknown role {s!r} (spec has {[x.slug for x in spec.roles]})")
            return 1
        if not is_local(r, spec):
            print(f"park: {s} runs on another host: park it there (shoal park --spec <its clone's spec> --only {s})")
            return 1
        if under_move(r):
            print(f"park: REFUSED: {under_move(r)}")
            return 1
        q = view.current_queue(s) or {}
        if q.get("active") and not force:
            print(f"park: REFUSED: {s} holds active item {q['active']}; let it finish (or release it), or pass --force")
            return 1
        if r.session and session_held(r, spec.dir):
            what = f"a turn or an attached client holds {s}'s {r.ecosystem} session, and nothing here can stop it"
            if not force:
                print(f"park: REFUSED: {what}; let the turn end (or detach the client), or pass --force")
                return 1
            print(f"{s}: {what}: it is parked once that ends (health pages it if it lasts: parked-live)")
        roles.append(r)
    for r in roles:
        old = r.session
        if not old:
            print(f"{r.slug}: already parked (no session); recording the note and condition")
            old = str((r.parked or {}).get("session") or "")
            was = copy.copy(r)
            was.session = old
            if old and r.ecosystem == "claude" and claude_live(was):  # resumed by hand, or its stop did not take
                print(f"{r.slug}: the session it was parked with runs again: {stop_session(was, dry_run)}")
        else:
            print(f"{r.slug}: {stop_session(r, dry_run)}")
        if dry_run:
            print(f"{r.slug}: would end ledger-watch {watchers_of(spec.sid, r.slug) or 'none running'}, clear the "
                  f"session, record parked{' until ' + until if until else ''}")
            continue
        killed, left = end_watchers(spec.sid, r.slug)
        print(f"{r.slug}: ledger-watch ended: {killed or 'none running'}"
              + (f"; STILL RUNNING: {left} (end them by hand: kill -9)" if left else ""))
        r.session = ""
        r.parked = {"at": utcnow(), "by": by, "note": note, "until": until, "session": old}
    if dry_run:
        return 0
    from cli import persist_spec
    persist_spec(spec, spec_path, note=f"park {','.join(slugs)}")
    # a restart that recorded a newer session while this park ran keeps it (cli.merge_spec): that role is not parked
    back = [r.slug for r in roles if (spec.role(r.slug) or r).session]
    roles = [r for r in roles if r.slug not in back]
    for r in roles:
        led.append(SYSTEM_WRITER, "system", event="role-parked", role=r.slug, parked_by=by, note=note, until=until,
                   session=r.parked.get("session", ""))
    if back:
        print(f"park: NOT parked: {', '.join(back)}: a restart recorded a new session meanwhile; park again to stop it")
        if not roles:
            return 1
    print(f"parked {', '.join(r.slug for r in roles)}: `shoal show` reads `parked (no session)`; "
          f"unpark with `shoal unpark --spec {spec_path} --only {','.join(r.slug for r in roles)}`"
          + (f", or the quorum does once {until} resolves" if until else ""))
    return 1 if back else 0


def note_unparked(led, slug: str, was: dict, by: str, cause: str, note: str = "", session: str = "") -> None:
    """The `role-unparked` event beside `role-parked`: `was` is the park record that ended."""
    from ledger import SYSTEM_WRITER
    led.append(SYSTEM_WRITER, "system", event="role-unparked", role=slug, unparked_by=by, cause=cause, note=note,
               until=was.get("until"), parked_at=was.get("at"), parked_by=was.get("by"), park_note=was.get("note"),
               session=session)


def unparked_at(sid: str, root: str) -> dict[str, str]:
    """{slug: when its last park ended}, from the `role-unparked` events. Reads the system writer's file alone: the app's
    plan asks for it every two minutes."""
    import json
    from ledger import SYSTEM_WRITER, Ledger
    out: dict[str, str] = {}
    try:
        with open(Ledger(sid, root=root or "", sync=False).writer_path(SYSTEM_WRITER)) as fh:
            for line in fh:
                if '"role-unparked"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "role-unparked" and e.get("role"):
                    out[str(e["role"])] = max(out.get(str(e["role"]), ""), str(e.get("ts") or ""))
    except OSError:
        pass
    return out


def live_while_parked(spec, role, cbusy: dict) -> str:
    """What a parked role still has that a park ends, '' when nothing: a worker, a turn or a client on the session it
    was parked with (someone resumed it, or its stop did not take), or a ledger-watch. `cbusy` is health.claude_busy()."""
    old = str((role.parked or {}).get("session") or "")
    found = []
    if old and role.ecosystem == "claude":
        turn = next((v for k, v in cbusy.items() if k.startswith(old[:8])), "")
        if turn:
            found.append(f"its session {old[:8]} is running ({turn}"
                         + (", and may hold an open question)" if turn == "blocked" else ")"))
    elif old:
        was = copy.copy(role)
        was.session = old
        if session_held(was, spec.dir):
            found.append(f"a turn or an attached client holds its session {old[:12]}")
    pids = watchers_of(spec.sid, role.slug)
    if pids:
        found.append(f"ledger-watch {', '.join(map(str, pids))} is running for it")
    return "; ".join(found)


def unpark_argv(spec_path: str, slugs: list[str]) -> list[str]:
    return shlex.split(config.cli()) + ["restart", "--spec", spec_path, "--only", ",".join(slugs)]


def unpark_why(by: str = "", cause: str = "unpark", note: str = "") -> list[str]:
    """restart's arguments that say in the `role-unparked` event who unparked and why."""
    return [f"--unpark-cause={cause}"] + ([f"--by={by}"] if by else []) + ([f"--unpark-note={note}"] if note else [])


def unpark(spec, spec_path: str, slugs: list[str], dry_run: bool = False, account: str = "", by: str = "",
           note: str = "") -> int:
    """`account`: relaunch each role on that account of its provider (restart's `--set-account`, which checks it)
    instead of the one it recorded. Without it a role parked to spare a nearly spent account came back on that same
    account and needed a forced handoff at once (measured 2026-11-27: four roles)."""
    not_parked = [s for s in slugs if spec.role(s) is None or spec.role(s).session]
    if not_parked:
        print(f"unpark: {', '.join(not_parked)} not parked (unknown, or it has a session): use restart for those")
        return 1
    base = unpark_argv(spec_path, slugs)
    sets = [f"--set-account={s}:{account}" for s in slugs] if account else relaunch_accounts(spec, slugs)
    argv = base + sets + (["--dry-run"] if dry_run else [])
    print("unpark: " + " ".join(argv[len(base) - 5:]))
    return subprocess.run(argv + unpark_why(by, "unpark", note)).returncode


def relaunch_accounts(spec, slugs: list[str], say=print) -> list[str]:
    """restart's `--set-account` for each local role whose recorded account takes no new session now, to the one the
    selection policy picks (accounts.relaunch_pick); nothing for the others, which keep theirs."""
    import accounts
    from roles import is_local
    out = []
    for s in slugs:
        r = spec.role(s)
        if r is None or not is_local(r, spec):
            continue
        try:
            pick = accounts.relaunch_pick(r.ecosystem, r.account,
                                          **({"model": r.model} if getattr(r, "model", "") else {}))
        except Exception as exc:  # noqa: BLE001 - a reading problem never blocks a relaunch; it keeps its account
            say(f"unpark: {s}: account check skipped ({exc})")
            continue
        if pick is not None:
            say(f"unpark: {s}: {pick[1]}")
            out.append(f"--set-account={s}:{pick[0] or r.ecosystem}")
    return out


def due(spec) -> list:
    """Parked local roles whose --until target has resolved (False from its provider; unknown never unparks)."""
    import providers
    from roles import is_local
    out = []
    for r in spec.roles:
        u = (getattr(r, "parked", None) or {}).get("until", "")
        if r.session or not u or not is_local(r, spec):
            continue
        pending, why = providers.resolve(u, r.slug, spec.sid)
        if pending is False:
            out.append((r, why))
    return out


def auto_unpark(spec, spec_path: str, state: dict, acts: list, dry_run: bool = False) -> None:
    """Health quorum: restart each parked role whose --until target resolved, at most once per UNPARK_RETRY_MIN, never
    during a freeze. The restart is detached from the quorum run (it verifies the new session for minutes)."""
    if not spec_path:
        return
    from health import age_min, iso
    from ledger import SYSTEM_WRITER
    seen = state.setdefault("unparks", {})
    for r, why in due(spec):
        last = seen.get(r.slug)
        if last and (age_min(last) or 0.0) < UNPARK_RETRY_MIN:
            continue
        notes: list[str] = []
        until = str(r.parked.get("until") or "")
        argv = unpark_argv(spec_path, [r.slug]) + relaunch_accounts(spec, [r.slug], say=notes.append) \
            + unpark_why(SYSTEM_WRITER, "offer" if until.startswith("offer:") else "until", f"{until}: {why}")
        if dry_run:
            acts.append((r.slug, "unpark", f"would restart ({r.parked.get('until')}: {why})"
                         + "".join(f"; {n.removeprefix('unpark: ')}" for n in notes) + " (dry-run)"))
            continue
        from backends import spawn_detached
        from roles import state_dir
        log = os.path.join(state_dir(spec.sid), f"unpark-{r.slug}.log")
        os.makedirs(state_dir(spec.sid), exist_ok=True)
        spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=open(log, "a"), stderr=subprocess.STDOUT,
                       cwd=spec.dir or None)
        seen[r.slug] = iso()
        acts.append((r.slug, "unpark", f"{r.parked.get('until')} {why}: restart started (log {log})"
                     + "".join(f"; {n.removeprefix('unpark: ')}" for n in notes)))


def tell_unparked(spec, spec_path: str, view, state: dict, acts: list, dry_run: bool = False) -> None:
    """Health quorum: one plain message to the maintainer about the roles the quorum itself unparked (their `--until`
    target resolved, or an offer landed), not a page. Told once: the message names the events it covers (`unparks`), so
    no host and no later run repeats it. It waits while another unpark this host's quorum started is still coming up
    (UNPARK_MAIL_WAIT_MIN at most), so roles that come back together are one message."""
    from health import age_min
    from ledger import SYSTEM_WRITER
    from roles import is_local
    events = [e for e in view.ledger.events() if e.get("type") == "system" and e.get("event") == "role-unparked"]
    told = {i for m in view.msgs if m.get("by") == SYSTEM_WRITER for i in m.get("unparks") or []}
    new = []
    for e in events:
        r = spec.role(str(e.get("role")))
        if e.get("cause") in AUTO_CAUSES and e["id"] not in told and r is not None and is_local(r, spec):
            new.append(e)
    if not new:
        return
    for slug, at in (state.get("unparks") or {}).items():
        age = age_min(at)
        if age is not None and age < UNPARK_MAIL_WAIT_MIN \
                and not any(e.get("role") == slug and e["ts"] >= at for e in events):
            return
    lines = []
    for e in new:
        was = f"parked {e.get('parked_at') or '?'} by {e.get('parked_by') or '?'}" + \
            (f": {str(e['park_note'])[:80]}" if e.get("park_note") else "")
        lines.append(f"{e['role']} at {e['ts']} ({str(e.get('note') or e.get('until') or '?')[:120]}; {was})")
    slugs = list(dict.fromkeys(str(e["role"]) for e in new))
    many = len(slugs) > 1
    text = (f"{len(slugs)} parked role{'s' if many else ''} came back without you, because what "
            f"{'each' if many else 'its'} park waited for happened: {'; '.join(lines)}. {'They have sessions' if many else 'It has a session'}"
            f" and {'take' if many else 'takes'} work again. To stop {'one' if many else 'it'}: `shoal park --spec "
            f"{spec_path} --only {','.join(slugs)}`")
    if not dry_run:
        view.ledger.append(SYSTEM_WRITER, "msg", to="user", kind="info", text=text, unparks=[e["id"] for e in new])
    acts.append(("user", "unparked", f"{'would mail' if dry_run else 'mail'}: {', '.join(slugs)}"))


def autopark_cfg(spec) -> dict | None:
    """features.autopark: absent or false (off), true (on), or {"after_min": 60, "exempt": ["<role>"]}."""
    v = (getattr(spec, "features", {}) or {}).get("autopark")
    if not v:
        return None
    return dict(v) if isinstance(v, dict) else {}


def _running_jobs(sid: str, slug: str) -> list[str]:
    """This role's running job units (their prefix may also match a longer slug, which only keeps a role from parking)."""
    import jobs
    try:
        out = subprocess.run(["systemctl", "--user", "list-units", "--state=running", "--no-legend", "--plain",
                              jobs.unit_name(sid, slug, "*")], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln.split()[0] for ln in out.splitlines() if ln.strip()]


def _claude_client(role) -> str:
    """Why a person may be in this Claude session ('' when nothing says so): it runs interactively, or a `claude attach`
    holds it. `session_held` is about what cannot be stopped, so it says False here, but a stop would cut this person off."""
    from backends import get as get_backend
    row = get_backend("claude")._row(role.session, include_stopped=True) or {}
    if row.get("kind") == "interactive":
        return f"it runs interactively in pid {row.get('pid')}"
    pids = claude_attach_pids(role, row)
    return f"a client (pid {pids[0]}) is attached" if pids else ""


def claude_job(role, row: dict | None = None) -> str:
    """The job id `claude attach` takes for a Claude role's session (its row's id, else the session id's head)."""
    if row is None:
        from backends import get as get_backend
        row = get_backend("claude")._row(role.session, include_stopped=True) or {}
    return str(row.get("id") or role.session.split("-", 1)[0][:8])


def claude_attach_pids(role, row: dict | None = None) -> list[int]:
    """Pids of the `claude attach <job>` clients on this host's process table that hold a Claude role's session."""
    job = claude_job(role, row)
    try:
        pids = sorted(int(p) for p in os.listdir("/proc") if p.isdigit())
    except OSError:
        return []
    out = []
    for p in pids:
        try:
            with open(f"/proc/{p}/cmdline", "rb") as fh:
                argv = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
        except OSError:
            continue
        for i in (0, 1, 2):
            if (len(argv) > i + 2 and os.path.basename(argv[i]) == "claude" and argv[i + 1] == "attach"
                    and job in argv[i + 2:]):
                out.append(p)
                break
    return out


def _session_active_min(role) -> float | None:
    """Minutes since the session's own record changed, or None when it cannot be read. Direct chat in a session writes
    nothing to the ledger, so this is the only sign of a person who has been talking to the role."""
    import health
    if role.ecosystem == "claude":
        path = health.claude_transcript(role.session)
        try:
            return (time.time() - os.path.getmtime(path)) / 60 if path else None
        except OSError:
            return None
    import exec_harness
    harness = exec_harness.module_for(role.ecosystem)
    if harness is None:
        return None
    age = harness.activity_age(role.session)
    return age / 60 if age is not None else None


def parkable(spec, view, role, cbusy: dict, after_min: float) -> str:
    """Why `role` stays out of auto-park, '' when nothing does."""
    import health
    import startdoc
    from roles import is_local
    slug = role.slug
    if not role.session or getattr(role, "parked", None):
        return "no session"
    if not is_local(role, spec):
        return "another host's quorum decides"
    if role.fill != "assigned" or getattr(role, "aux", False):
        return f"fill={role.fill}: it does not wait on an assignment"
    q = view.current_queue(slug) or {}
    if q.get("active") or q.get("next") or q.get("asks"):
        return "its queue holds something"
    if view.queue(slug) or view.active(slug):
        return "it has an open offer or a live claim"
    st = view.role_state(slug) or {}
    role_status = st.get("state") or ("idle" if view.is_idle(slug) else "active")
    if role_status != "idle" and not (role_status == "waiting" and st.get("sub") == "queue-empty"):
        return f"its status is {role_status}"
    # the grace runs from the role's last write or the last message addressed to it: a message that has not been answered
    # yet may be about to wake it, and a park would drop that wake
    stamps = [view.last_by.get(slug, "")] + [m["ts"] for m in view.msgs if m.get("to") == slug]
    last = max(stamps)
    age = health.age_min(last) if last else None
    if age is None or age < after_min:
        return f"quiet for {age:.0f} of {after_min:g} min" if age is not None else "it has not written yet"
    active = _session_active_min(role)
    if active is not None and active < after_min:
        return f"its session was active {active:.0f} min ago, inside the {after_min:g} min grace"
    # blocked with no prompt open counts as between turns, but it is also how a role that asked for something in its session
    # looks: the request is in the job's `needs`, not the ledger, and a stop would lose it
    if role.ecosystem == "claude" and next((v for k, v in cbusy.items() if k.startswith(role.session)), None) == "blocked":
        return "its session is blocked, and may be waiting on an answer"
    if health.session_between_turns(role, cbusy, spec.dir) is not True:
        return "not known to be between turns"
    if session_held(role, spec.dir):
        return "a turn or an attached client holds its session"
    if role.ecosystem == "claude":
        client = _claude_client(role)
        if client:
            return f"a person may be in its session: {client}"
    held = _running_jobs(spec.sid, slug)
    if held:
        return f"a job of its is running ({held[0]})"
    if role.doc:  # the offer relaunches it from this doc, and a restart refuses one that is incomplete
        doc = startdoc.check(role.doc)
        if not doc["ok"]:
            return "its start doc would not carry a new session: " + "; ".join(doc["problems"])
    return ""


def auto_park(spec, spec_path: str, view, conds: list, state: dict, acts: list, dry_run: bool = False) -> None:
    """Health quorum: park at most one role a run (a park stops a session and can take seconds), one no condition is
    open on, and try a role again only after a full grace if its park failed."""
    cfg = autopark_cfg(spec)
    if cfg is None or not spec_path:
        return
    from health import age_min, claude_busy, iso
    from ledger import SYSTEM_WRITER
    cbusy = claude_busy()
    after = float(cfg.get("after_min", AUTOPARK_AFTER_MIN))
    exempt = set(cfg.get("exempt") or [])
    raised = {c.get("slug") for c in conds}
    tried = state.setdefault("parks", {})
    for r in spec.roles:
        if r.slug in exempt or r.slug in raised:
            continue
        if tried.get(r.slug) and (age_min(tried[r.slug]) or 0.0) < after:
            continue
        if parkable(spec, view, r, cbusy, after):
            continue
        if dry_run:
            acts.append((r.slug, "auto-park", f"would park until an offer lands (dry-run; quiet past {after:g} min)"))
            return
        tried[r.slug] = iso()
        rc = park(spec, spec_path, [r.slug], note=f"auto-park: nothing queued for {after:g} min; the next offer relaunches it",
                  until=f"offer:{r.slug}", by=SYSTEM_WRITER)
        acts.append((r.slug, "auto-park", "parked until an offer lands" if rc == 0 else f"park refused (rc {rc})"))
        return


def cmd_park(a) -> int:
    from roles import ShoalSpec
    spec = ShoalSpec.load(a.spec)
    slugs = [s.strip() for s in a.only.split(",") if s.strip()]
    if not slugs:
        print("park: --only ROLE[,ROLE] is required")
        return 2
    return park(spec, a.spec, slugs, note=a.note, until=a.until, by=a.by, force=a.force, dry_run=a.dry_run)


def cmd_unpark(a) -> int:
    from roles import ShoalSpec
    spec = ShoalSpec.load(a.spec)
    slugs = [s.strip() for s in a.only.split(",") if s.strip()]
    if not slugs:
        print("unpark: --only ROLE[,ROLE] is required")
        return 2
    return unpark(spec, a.spec, slugs, dry_run=a.dry_run, account=getattr(a, "account", ""), by=getattr(a, "by", ""),
                  note=getattr(a, "note", ""))


def session_held(role, repo_dir: str = "") -> bool:
    """True when a non-Claude role's session is held by a running turn or an attached client. Nothing can stop one from
    here (`context_restart` stops only Claude), so its old turn would keep writing as the role beside a new session."""
    import exec_harness
    import ledger_watch
    if exec_harness.is_exec(role.ecosystem):
        return ledger_watch.muse_session_busy(role.session, role.ecosystem)
    if role.ecosystem == "opencode":
        return ledger_watch.session_busy(role.session, repo_dir)
    return False


def claude_live(role) -> bool:
    """True when a Claude job on the role's conversation has a live worker."""
    from backends import claude_holders, get as get_backend
    return any(h.get("pid") for h in claude_holders(get_backend("claude")._agents(include_stopped=True), role.session))


def handoff(spec, spec_path: str, slug: str, model: str = "", ecosystem: str = "", force: bool = False,
            dry_run: bool = False, effort: str = "", note: str = "", account: str | None = None, pin: bool = True) -> int:
    """Hand a role to a fresh session in place, from its start doc rather than a compaction, optionally on another model
    or provider: the quorum's `context_restart` run by hand, under the quorum's gate. Everything that can be proved is
    proved before the old session stops: the role is at a boundary (restart-ready, status idle or waiting, between
    turns; only that gate yields to `force`, which can cut off a Claude turn), a session nothing here can stop is not
    held (`force` never overrides that), and the new provider's tool and the start doc are in order. A login on the new
    provider is not checked (no harness has a uniform probe), and the restart itself runs detached: its log tells.
    A provider named explicitly (`ecosystem`) is recorded as the role's provider pin, which automatic balancing keeps
    (accounts.pin_of) until a later explicit handoff changes it; `pin` False (`--no-pin`, or `--ecosystem auto`) records
    none and clears any the role had."""
    import health
    import reconcile
    import startdoc
    from backends import tool_which
    from doctor import ECOSYSTEM_TOOLS
    from ledger import Ledger, View
    from roles import ECOSYSTEMS, host_of, is_local
    role = spec.role(slug)
    if role is None:
        print(f"handoff: no role {slug}")
        return 2
    if not is_local(role, spec):
        print(f"REFUSED: {slug} runs on {host_of(role, spec)}: hand it off on its own host")
        return 1
    if not role.session:
        print(f"REFUSED: {slug} has no session (`unpark` relaunches a parked role)")
        return 1
    if ecosystem and ecosystem not in ECOSYSTEMS:
        print(f"handoff: unknown provider {ecosystem} ({', '.join(ECOSYSTEMS)})")
        return 2
    new_eco = ecosystem if ecosystem != role.ecosystem else ""
    refusal = _ecosystem_refusal(new_eco)
    if refusal:
        print(f"REFUSED: {refusal}")
        return 1
    import accounts
    # the account: the one named, else the role's own on the same provider, else the new provider's default
    keep = role.account if not new_eco else ""
    try:
        new_acct = keep if account is None else accounts.normalize(new_eco or role.ecosystem, account)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 1
    if session_held(role, spec.dir):
        print(f"REFUSED: {slug}'s {role.ecosystem} session is held by a running turn or an attached client, and nothing "
              f"here can stop it; --force does not change that. Detach it or let the turn end, then try again")
        return 1
    client = _claude_client(role) if role.ecosystem == "claude" else ""
    if client:
        # an attached `claude attach` keeps the worker alive, so the stop reports it still live and nothing restarts
        # (measured 2026-11-10: it-tune's card was attached 8 s before the quorum's restart, which failed STILL LIVE)
        print(f"REFUSED: a person may be in {slug}'s session: {client}. Detach the client (its card or terminal: "
              "Ctrl+\\, or quit it), then try again; --force does not change that")
        return 1
    tool = ECOSYSTEM_TOOLS.get(new_eco or role.ecosystem, "")
    if tool and not tool_which(tool):
        print(f"REFUSED: {tool} is not on this host's tool path, so a new {new_eco or role.ecosystem} session cannot start")
        return 1
    view = View(Ledger(spec.sid, root=spec.ledger_dir or None, sync=False), spec)
    q = view.current_queue(slug) or {}
    st = view.role_state(slug) or {}
    role_status = st.get("state") or ("idle" if view.is_idle(slug) else "active")
    between = health.session_between_turns(role, health.claude_busy(), spec.dir)
    ready = bool(q.get("restart_ready") and role_status in ("idle", "waiting"))
    # a session stopped on its usage limit can never mark itself ready: hand off without it, with a reconciliation brief
    stop = None if ready or force else reconcile.limit_stop(role.ecosystem, role.session)
    if stop is not None and between:
        lines, brief = reconcile.brief(role.ecosystem, role.session, role.doc, stop)
        for line in lines:
            print(line)
        note = f"{brief}\n\n{note.strip()}" if note.strip() else brief
    elif not (ready and between) and not force:
        why = [] if q.get("restart_ready") else ["it has not said it is restart-ready (`queue --restart-ready` refreshes its doc first)"]
        if role_status not in ("idle", "waiting"):
            why.append(f"its status is {role_status}")
        if not between:
            why.append("it is not known to be between turns")
        print(f"REFUSED: {slug}: {'; '.join(why)}. --force hands off anyway and can cut off work in progress")
        return 1
    if (new_eco or role.ecosystem) == "claude":  # before anything stops: the new session's account must trust its folder
        from backends import claude_untrusted
        why = claude_untrusted(new_acct, spec.dir)
        if why:
            print(f"REFUSED: {slug}: {why}")
            return 1
    if role.doc:
        doc = startdoc.check(role.doc)
        if not doc["ok"]:
            print(f"REFUSED: {slug}'s start doc would not carry the new session: " + "; ".join(doc["problems"]))
            return 1
        held = startdoc.split_job_folders(role.doc)[0]
        if held:  # a forced handoff, or a role that went restart-ready earlier: the prune guard keeps those jobs until the doc stops naming them
            print(f"note: its start doc still names job folder(s) {', '.join(held)}: kept until the doc stops naming them")
    if role_status == "waiting":  # what the operator is deciding about: a job or lease goes on without this session
        print(f"{slug} waits on {st.get('sub') or '?'}" + (f" ({st['target']})" if st.get("target") else "")
              + ": the wait stays with the role, and the new session reads it from the ledger")
    extra, model, effort = move_args(role, new_eco, new_acct, model, effort)
    if note.strip():  # the operator's restart note, in the new session's first prompt
        extra.append(f"--note={slug}:{note.strip()}")
    pin_to = ecosystem if ecosystem and pin else ""
    if pin_to or (not pin and (role.provider_pin or {}).get("provider")):
        # an explicit move outlasts automatic balancing; `--no-pin` (or a later explicit move) changes it
        extra.append(f"--set-provider-pin={slug}:{pin_to}")
    acct_now = (f" ({role.account})" if role.account else "")
    to = " ".join(x for x in (new_eco or role.ecosystem, model or ("" if new_eco else role.model), effort) if x)
    if accounts.several(new_eco or role.ecosystem) or new_acct:
        to += f" on {accounts.name(new_eco or role.ecosystem, new_acct)}"
    if pin_to:
        print(f"{slug}: pins its provider to {pin_to}: automatic balancing keeps it there (`--no-pin` to opt out)")
    print(f"{slug}: {role.ecosystem}{acct_now} session {role.session[:8]} hands off to a new {to} session from "
          f"{role.doc or 'its brief (no start doc on record)'}" + ("" if q.get("restart_ready") else
          " (not restart-ready: stopped on its usage limit)" if stop is not None else " (not restart-ready: forced)"))
    if new_eco:
        print(f"not checked: {tool}'s login on this host, which the new session needs")
    out = health.context_restart(spec, spec_path, role, dry_run, tuple(extra))
    print(out)
    return 1 if out.startswith("FAILED") else 0


def move_args(role, new_eco: str, new_acct: str, model: str = "", effort: str = "") -> tuple[list[str], str, str]:
    """(restart arguments, model, effort) that move `role` to provider `new_eco` ("" for its own) and account `new_acct`:
    `handoff` and the quorum's quota handoff build them alike. Another provider never inherits the old model or effort:
    this host's default for it (`[provider_defaults.<eco>]`, empty for the provider's own)."""
    slug, keep = role.slug, (role.account if not new_eco else "")
    extra: list[str] = []
    if new_eco:
        extra.append(f"--set-ecosystem={slug}:{new_eco}")
        dmodel, deffort = config.provider_default(new_eco)
        model, effort = model or dmodel, effort or deffort
    if model or new_eco:
        extra.append(f"--set-model={slug}:{model}")
    if effort:
        extra.append(f"--set-effort={slug}:{effort}")
    if new_acct != keep or (new_eco and new_acct):
        extra.append(f"--set-account={slug}:{new_acct}")
    return extra, model, effort


def _ecosystem_refusal(ecosystem: str) -> str:
    """Why this host will not start or move a role to `ecosystem` (`shoal ui set ecosystems`), "" when it will."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
    import ui_status
    return ui_status.ecosystem_refusal(ecosystem)


def remove_role(spec, spec_path: str, slug: str, force: bool = False, dry_run: bool = False,
                no_archive: bool = False) -> int:
    import contextlib
    import retire_hooks as rh
    role = spec.role(slug)
    from roles import is_local
    if role is None or not is_local(role, spec):
        return _remove_role(spec, spec_path, slug, force, dry_run)
    try:
        with contextlib.ExitStack() as stack:
            op = rh.Operation(rh.role_target(spec, role), rh.ledger_for(spec), stack, no_archive)
            op.preview()
            rc = _remove_role(spec, spec_path, slug, force, dry_run, op)
            if dry_run:
                return rc
            if rc:
                op.abort()
                return rc
            print(f"removal {slug}: complete")
            return op.finish()
    except (rh.Refused, OSError, RuntimeError) as exc:
        print(f"REFUSED: {exc}")
        return 1


def _remove_role(spec, spec_path: str, slug: str, force: bool = False, dry_run: bool = False, hook=None) -> int:
    """Take a role out for good: stop its session and watchers, prune its incarnations from every harness's listing, remove
    it from the spec and write `role-removed`. The ledger keeps its history. In that order because a prune protects any
    session the spec still names, and a role only stops being recognised once the spec drops it. Its open offers are
    withdrawn first, because nothing else takes an offer back from a role that is gone and its item stays out of every fill.
    Its live claims are released too: replay already ignores a claim by a writer not in the spec, but it would come back to
    life if the slug were ever added again. A session
    held by a turn or client nothing here can stop refuses, even forced, as does one that will not stop; an active item
    refuses unless forced. The caller holds the role's restart lock (see `retire_hooks.lock`), so a restart in flight
    cannot bring the role back."""
    import prune
    from cli import persist_spec
    from ledger import SYSTEM_WRITER, Ledger, View, item_key
    from roles import host_of, is_local
    role = spec.role(slug)
    if role is None:
        print(f"remove-role: no role {slug} (spec has {[x.slug for x in spec.roles]})")
        return 2
    if not is_local(role, spec):
        print(f"REFUSED: {slug} runs on {host_of(role, spec)}: remove it on its own host")
        return 1
    if under_move(role):
        print(f"REFUSED: {under_move(role)}")
        return 1
    if role.session and session_held(role, spec.dir):
        print(f"REFUSED: {slug}'s {role.ecosystem} session is held by a running turn or an attached client, and nothing here "
              f"can stop it; --force does not change that. Detach it or let the turn end, then try again")
        return 1
    led = Ledger(spec.sid, root=spec.ledger_dir)
    led.pull()
    view = View(led, spec)
    q = view.current_queue(slug) or {}
    if q.get("active") and not force:
        print(f"REFUSED: {slug} holds active item {q['active']}; let it finish or release it, or pass --force")
        return 1
    st = view.role_state(slug) or {}
    if st.get("state") == "waiting":  # a job unit keeps its lease after the role is gone: the operator is deciding about it
        print(f"{slug} waits on {st.get('sub') or '?'}" + (f" ({st['target']})" if st.get("target") else "")
              + ": a job or lease behind that wait stays until it ends or is stopped")
    claims = [str(c.get("item")) for c in view.active(slug) if c.get("item")]
    offers = sorted({key for key, os_ in view.by_item.items() for o in os_ if o.get("to") == slug and o.get("status") in ("open", "claimed")})
    for item in q.get("next") or []:
        print(f"{slug}: next item {item} goes back to no one: offer it elsewhere if it still matters")
    if hook and not dry_run:
        hook.prepare()
    if role.session:
        did = stop_session(role, dry_run)
        print(f"{slug}: {did}")
        if "STILL LIVE" in did:
            print(f"REFUSED: {slug}'s session did not stop, so it could go on writing as the role: nothing was changed")
            return 1
    if dry_run:
        print(f"{slug}: would end ledger-watch {watchers_of(spec.sid, slug) or 'none running'}, release its claims {claims or 'none'}, "
              f"withdraw its offers {offers or 'none'}, prune these incarnations, remove the role from the spec and write role-removed:")
        prune.run(specs=[spec_path], min_age=0, dry_run=True, only_slug=slug, max_seq=10 ** 6, trigger="remove", sizes=False)
        if role.session:
            print(f"(its current session {role.session[:12]} shows as kept above; the real run clears it first, and removes it)")
        return 0
    killed, left = end_watchers(spec.sid, slug)
    print(f"{slug}: ledger-watch ended: {killed or 'none running'}" + (f"; STILL RUNNING: {left}" if left else ""))
    old, role.session, role.parked = role.session, "", {}
    persist_spec(spec, spec_path, note=f"remove {slug}: session cleared")
    prune.run(specs=[spec_path], delete=prune.feature(spec)["delete"], min_age=0, only_slug=slug, max_seq=10 ** 6, trigger="remove", sizes=False)
    for item in claims:  # as the role itself: a release counts only from the claim's own writer, and its session is stopped
        led.append(slug, "release", item=item_key(item), kind="decline", reason="role removed")
    for item in offers:
        led.append("user", "withdraw", item=item, to=slug, reason="role removed")
    spec.roles = [r for r in spec.roles if r.slug != slug]
    persist_spec(spec, spec_path, note=f"remove {slug}")
    led.append(SYSTEM_WRITER, "system", event="role-removed", role=slug, session=old)
    print(f"removed {slug} from {spec.sid}: its ledger history stays")
    return 0


def remove_session(key: str, force: bool = False, dry_run: bool = False, no_archive: bool = False) -> int:
    import contextlib
    import retire_hooks as rh
    import standalone
    entries = standalone.load_standalone(raw=True)
    entry = next((e for e in entries if not e.get("host") and key in (e.get("label"), e.get("session"), e.get("job"))), None)
    if entry is None:
        return _remove_session(key, force, dry_run)
    try:
        with contextlib.ExitStack() as stack:
            op = rh.Operation(rh.session_target(entry), rh.ledger_for(), stack, no_archive)
            op.preview()
            rc = _remove_session(key, force, dry_run, op)
            if dry_run:
                return rc
            if rc:
                op.abort()
                return rc
            print(f"removal {op.target.role}: complete")
            return op.finish()
    except (rh.Refused, OSError, RuntimeError) as exc:
        print(f"REFUSED: {exc}")
        return 1


def _remove_session(key: str, force: bool = False, dry_run: bool = False, hook=None) -> int:
    """Take a saved standalone session out for good: stop it (a live one only when forced), remove it from its harness's
    listing and forget it. Refuses the session this runs inside, and one a worktree still hangs off unless forced."""
    import types
    import prune
    import ui_herdr
    from backends import job_base, get as get_backend
    entries = ui_herdr.load_standalone(raw=True)
    e = next((x for x in entries if not x.get("host") and key in (x.get("label"), x.get("session"), x.get("job"))), None)
    if e is None:
        print(f"REFUSED: no saved standalone session {key!r} on this host (a writer with no saved session can only be hidden)")
        return 1
    if hook and e["session"] != hook.target.session:
        print("REFUSED: the saved seat changed sessions during retirement preflight; preview it again")
        return 1
    label = e.get("label") or e["session"][:12]
    harness = e.get("harness") or "claude"
    job = str(e.get("job") or "")
    seat = types.SimpleNamespace(ecosystem=harness, session=e["session"])
    here = os.path.basename(os.environ.get("CLAUDE_JOB_DIR", "").rstrip("/"))
    if here and here in (job, e["session"][:8]):
        print(f"REFUSED: {label} is the session running this")
        return 1
    if session_held(seat):
        print(f"REFUSED: {label}'s {harness} session is held by a running turn or an attached client, and nothing here can stop "
              f"it; --force does not change that")
        return 1
    live = harness == "claude" and claude_live(seat)
    if live and not force:
        print(f"REFUSED: {label} has a live session: --force stops it first and can cut off work in progress")
        return 1
    if harness == "claude" and job and not force:
        wt = prune.git_worktree_under(os.path.join(job_base(job), "jobs", job, "tmp"))
        if wt:
            print(f"REFUSED: a git worktree is under its job directory ({wt}): --force removes the session anyway")
            return 1
    if dry_run:
        print(f"{label}: would {'stop it, ' if live else ''}remove it from the {harness} listing and forget it")
        return 0
    if hook:
        hook.prepare()
    if live:
        print(f"{label}: {stop_session(seat)}")
    try:
        print(f"{label}: {get_backend(harness).prune(e['session'], job)}")
    except Exception as exc:  # noqa: BLE001 - the harness refused: the entry stays, so this can be tried again
        print(f"REFUSED: {harness} did not remove {label} ({str(exc)[:200]}): it is still saved")
        return 1
    ui_herdr.save_standalone([x for x in entries if x is not e])
    print(f"removed {label}")
    return 0


def set_fill(spec, spec_path: str, slug: str, fill: str, note: str = "", wake: bool = True, dry_run: bool = False) -> int:
    """Change how a role gets its work (`fill`: self, assigned or none) without restarting it: persist the spec, record a
    `role-fill` event, and tell the role by a woken message, since its brief keeps the old fill until its next restart.
    Its watcher reloads the changed spec at its next tick, so a self-filling role's board wakes follow."""
    import briefs
    from cli import persist_spec
    from ledger import SYSTEM_WRITER, Ledger
    from roles import FILL_MODES
    role = spec.role(slug)
    if role is None:
        print(f"set-fill: unknown role {slug!r} (spec has {[r.slug for r in spec.roles]})")
        return 1
    if fill not in FILL_MODES:
        print(f"set-fill: fill is one of {', '.join(FILL_MODES)}")
        return 1
    if getattr(role, "aux", False) and fill != "self":
        print(f"set-fill: REFUSED: {slug} is the residual lane (aux), which fills itself by design")
        return 1
    was = role.fill
    if was == fill:
        print(f"{slug}: fill is already {fill}; nothing to do")
        return 0
    why = f": {note}" if note else ""
    text = (f"FILL CHANGED for {slug}: {was} -> {fill} (the maintainer{why}). {briefs.FILL_SENTENCE[fill]} Your brief still "
            f"says fill={was} until your next restart; this message wins over it. Run `next` and take work this way from now.")
    tell = wake and bool(role.session)
    if dry_run:
        print(f"[dry-run] {slug}: fill {was} -> {fill}; save the spec, record role-fill"
              + (f", wake it with: {text}" if tell else " (no session: nothing to wake)" if wake else " (no wake)"))
        return 0
    role.fill = fill
    persist_spec(spec, spec_path, note=f"set-fill {slug} {was}->{fill}")
    led = Ledger(spec.sid, root=spec.ledger_dir)
    led.append(SYSTEM_WRITER, "system", event="role-fill", role=slug, fill=fill, was=was, note=note or None)
    if tell:
        led.append("user", "msg", to=slug, kind="info", wake=True, text=text)
    print(f"{slug}: fill {was} -> {fill}" + (" (woken to take work this way)" if tell else ""))
    return 0


def cmd_set_fill(a) -> int:
    from roles import ShoalSpec
    return set_fill(ShoalSpec.load(a.spec), a.spec, a.only, a.fill, a.note, not a.no_wake, a.dry_run)


def cmd_remove_role(a) -> int:
    from roles import ShoalSpec
    return remove_role(ShoalSpec.load(a.spec), a.spec, a.only, a.force, a.dry_run, getattr(a, "no_archive", False))


def cmd_remove_session(a) -> int:
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
    return remove_session(a.session, a.force, a.dry_run, getattr(a, "no_archive", False))


def resolve_auto(a) -> str:
    """`--ecosystem auto`: the provider and account the balancing pool picks now (accounts.choose_any), written into the
    arguments; with nothing to pick, the current provider stays. Returns what it says about the pick."""
    if getattr(a, "ecosystem", "") != "auto":
        return ""
    import accounts
    p, acct, why = accounts.choose_any()
    a.ecosystem = p
    if p and getattr(a, "account", None) is None:
        a.account = accounts.name(p, acct)
    return f"auto: {accounts.name(p, acct)} ({why})" if p else f"auto: no pick ({why}); the current provider stays"


def cmd_handoff(a) -> int:
    a.auto_pick = getattr(a, "ecosystem", "") == "auto"  # balancing's pick, not the operator's: never a pin
    said = resolve_auto(a)
    if said:
        print(said, flush=True)
    if getattr(a, "prepare", False) or getattr(a, "session", ""):
        import handoff_flow
        try:
            return handoff_flow.run(a)
        except (handoff_flow.HandoffError, OSError, RuntimeError) as exc:
            print(f"{'FAILED' if isinstance(exc, handoff_flow.HandoffFailed) else 'REFUSED'}: {exc}", flush=True)
            return 1
    from roles import ShoalSpec
    if not a.spec or not a.only:
        print("handoff: a role needs --spec and --only (a standalone seat takes --session and --prepare)")
        return 2
    spec = ShoalSpec.load(a.spec)
    expected = getattr(a, "expected_session", "")
    if expected and (spec.role(a.only) is None or spec.role(a.only).session != expected):
        print("REFUSED: this role changed sessions since the preview: plan the handoff again")
        return 1
    # `auto` hands the choice to balancing, so it pins nothing and clears a pin the role had, as `--no-pin` does
    return handoff(spec, a.spec, a.only, a.model, a.ecosystem, a.force, a.dry_run, a.effort, getattr(a, "note", ""),
                   getattr(a, "account", None), pin=not (getattr(a, "no_pin", False) or a.auto_pick))


def add_parser(sub) -> None:
    p = sub.add_parser("remove-role", help="take a role out for good: stop it, prune its incarnations, drop it from the spec; the ledger keeps its history")
    p.add_argument("--no-archive", action="store_true", help="skip the retirement hook and record the opt-out")
    p.add_argument("--spec", required=True)
    p.add_argument("--only", required=True, help="one slug")
    p.add_argument("--force", action="store_true", help="even with an active item")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_remove_role)
    p = sub.add_parser("set-fill", help="change how a role gets its work (self, assigned or none) without a restart; "
                                        "it is told by a woken message")
    p.add_argument("--spec", required=True)
    p.add_argument("--only", required=True, help="one slug")
    p.add_argument("--fill", required=True, choices=["self", "assigned", "none"])
    p.add_argument("--note", default="", help="why, for the role and the ledger")
    p.add_argument("--no-wake", action="store_true", help="record it without waking the role")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_set_fill)
    p = sub.add_parser("remove-session", help="take a saved standalone session out for good: stop it, remove it from its harness, forget it")
    p.add_argument("--no-archive", action="store_true", help="skip the retirement hook and record the opt-out")
    p.add_argument("--session", required=True, help="its label, session id or job")
    p.add_argument("--force", action="store_true", help="even when it is live or a worktree hangs off it")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_remove_session)
    p = sub.add_parser("handoff", help="hand a role or saved standalone seat to a fresh session from its start doc")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--spec")
    target.add_argument("--session", default="", help="a saved standalone seat on this host (checkpoint first by default)")
    p.add_argument("--only", default="", help="one role slug, with --spec")
    checkpoint = p.add_mutually_exclusive_group()
    checkpoint.add_argument("--prepare", action="store_true", help="request a checkpoint if needed, wait until restart-ready, then hand off")
    checkpoint.add_argument("--no-prepare", action="store_true", help="standalone: use its existing valid checkpoint, only while idle")
    p.add_argument("--wait-seconds", type=int, default=3600, help="checkpoint deadline with --prepare (default 3600)")
    p.add_argument("--expected-session", default="", help="refuse if the seat changed sessions since the preview")
    p.add_argument("--through-question", action="store_true",
                   help="standalone Claude: a seat stopped at an open question is stopped and resumed with the checkpoint request (the question is dropped)")
    p.add_argument("--await-idle", action="store_true", help=argparse.SUPPRESS)  # the detached self-handover finisher
    p.add_argument("--doc", default="", help="standalone: its start doc (default: the saved one)")
    p.add_argument("--note", default="", help="a note for the new session, added to its first prompt after the start doc")
    p.add_argument("--model", default="", help="the new session's model (default: the recorded one)")
    p.add_argument("--effort", default="", help="the new session's effort (default: the recorded one; on another provider, its default)")
    p.add_argument("--ecosystem", default="", help="the new session's provider (default: the current one); `auto`: the "
                                                   "account with the most quota headroom in the balancing pool")
    p.add_argument("--account", default=None,
                   help="the new session's account of that provider (`shoal accounts`; default: the current one on the "
                        "same provider, else the provider's default)")
    p.add_argument("--no-pin", action="store_true",
                   help="with --ecosystem: move the role without pinning its provider (automatic balancing may move it "
                        "again), and clear a pin it had")
    p.add_argument("--force", action="store_true", help="even though the role has not said it is restart-ready")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_handoff)
    p = sub.add_parser("park", help="stop a role and keep its queue: no session, no wakes, no pages (until unparked)")
    p.add_argument("--spec", required=True)
    p.add_argument("--only", required=True, help="comma slugs")
    p.add_argument("--note", default="", help="why (shown in the ledger and in show)")
    p.add_argument("--until", default="", help="a wait target (<kind>:<ref>); the quorum unparks once it resolves")
    p.add_argument("--by", default="user")
    p.add_argument("--force", action="store_true", help="park a role that holds an active item")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_park)
    p = sub.add_parser("unpark", help="relaunch a parked role (restart --only)")
    p.add_argument("--spec", required=True)
    p.add_argument("--only", required=True, help="comma slugs")
    p.add_argument("--account", default="", help="relaunch on this account of each role's provider (`shoal accounts`), "
                                                 "not the one it recorded")
    p.add_argument("--by", default="", help="who unparks it, for the `role-unparked` event: `user`, or the operator seat's "
                                            "label (default $SHOAL_SLUG, else user)")
    p.add_argument("--note", default="", help="why, for the `role-unparked` event")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_unpark)
