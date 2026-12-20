#!/usr/bin/env python3
"""End the interactive client attached to a role's session, and nothing else: `shoal detach`.

    shoal detach --shoal ID --slug ROLE [--dry-run]

A client attached to a role's session (`claude attach <job>` under a card's `shoal view`, `codex resume <thread>`,
`muse resume <session>`, `opencode --server URL --session <id>`) is a person's seat at it, so a detached watcher never
delivers onto it: an exec session's wakes wait for it (`attached:<pid>`), and so does the maintainer's answer to a
Claude role's open question, which the watcher would otherwise deliver by closing that question
(ledger_watch.through_question). Left attached while nobody is there, it holds every answer for as long as it stays
(2026-12-05/06: a `shoal view` left open from another host held a role's answers for 9 hours while its GPUs sat idle;
ending the remote `claude attach` let the watcher deliver within a minute).

This verb finds that client on the role's own host (here, or through its route over ssh) and sends SIGTERM to it only.
A process is a client only when its argv is the harness's own attach form naming the role's recorded session (or, for
Claude, its job id), it runs as this user, and it is not this process: the session's worker, its watcher, an observer
and a `shoal view` (here or on another host) are never matched. A `shoal view` that ran the client returns to its card
or says it is detached; the session goes on. Nothing is detached automatically by `offline on`: the person may be
typing in it.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

DETACH_WAIT_S = 5.0
REMOTE_TIMEOUT_S = 60


def proc_table() -> dict[int, list[str]]:
    """This user's processes on this host, pid -> argv, this process left out (tests replace this)."""
    me, uid, out = os.getpid(), os.getuid(), {}
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        if pid == me:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
        except OSError:
            continue
        if argv:
            out[pid] = argv
    return out


def signal_client(pid: int) -> None:
    """SIGTERM to one client process (tests replace this)."""
    os.kill(pid, signal.SIGTERM)


def client_gone(pid: int) -> bool:
    return not os.path.exists(f"/proc/{pid}")


def claude_job(role) -> str:
    """The job id `claude attach` takes for a Claude role's session ('' when it cannot be read; tests replace this)."""
    try:
        import park
        return park.claude_job(role)
    except Exception:  # noqa: BLE001 - the session id's head still matches
        return ""


def client_ids(role) -> tuple[str, ...]:
    """The ids a client of the role's session names in its argv, as far as the spec says: the session id, and for
    Claude the session id's head (what `claude attach` takes when the job's row is not read; attached_clients reads
    the row's own job id only when a `claude attach` names neither)."""
    ids = {role.session or ""}
    if role.ecosystem == "claude" and role.session:
        ids.add(role.session.split("-", 1)[0][:8])
    return tuple(sorted(x for x in ids if x))


def _after(argv: list[str], flags: tuple[str, ...]) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] in flags]


def client_form(argv: list[str], ecosystem: str, ids: tuple[str, ...]) -> str:
    """`claude attach <job>` (and the like) when `argv` is the harness's own interactive client naming one of `ids`,
    else ''. The forms are the harness adapters' view commands (backends.*.view_argv): `claude attach <job>`,
    `codex resume <thread>` (also `node .../codex resume <thread>`), `muse resume <session>`, `agy --conversation <id>`
    and `opencode --server URL --session <id>` (or `opencode attach URL --session <id>`). Never shoal's own processes:
    a watcher, an observer or a `shoal view`."""
    import exec_harness
    if not argv or not ids or any(x in ("ledger-watch", "view", *exec_harness.CARD_TAILS) for x in argv[:4]):
        return ""
    for i in range(min(3, len(argv) - 1)):
        b, verb, rest = os.path.basename(argv[i]), argv[i + 1], argv[i + 2:]
        hit = next((x for x in rest if x in ids), "")
        if ecosystem == "claude" and b == "claude" and verb == "attach" and hit:
            return f"claude attach {hit}"
        if ecosystem == "codex" and b == "codex" and verb == "resume" and hit:
            return f"codex resume {hit}"
        if (ecosystem == "muse" and b.startswith("muse") and verb == "resume" and hit
                and "--no-session-log" not in rest):
            return f"{b} resume {hit}"
        if ecosystem == "google" and b == "agy":
            tail = argv[i + 1:]
            if any(x in ("-p", "--print", "--prompt") or x.startswith(("-p=", "--print=", "--prompt=")) for x in tail):
                return ""
            conv = next((x for x in _after(tail, ("--conversation", "-r", "--resume")) if x in ids), "")
            if not conv:
                for x in tail:
                    for f in ("--conversation=", "-r=", "--resume="):
                        if x.startswith(f) and x[len(f):] in ids:
                            conv = x[len(f):]
                            break
            if conv:
                return f"agy --conversation {conv}"
        if ecosystem == "opencode" and b == "opencode":
            tail = argv[i + 1:]
            sess = next((x for x in _after(tail, ("--session", "-s")) if x in ids), "")
            if sess and ("--server" in tail or verb == "attach"):
                return f"opencode {'attach' if verb == 'attach' else '--server'} ... --session {sess}"
        if b == "shoal" or b == "cli.py":
            return ""
    return ""


def attached_clients(role, table: dict[int, list[str]] | None = None) -> list[tuple[int, str]]:
    """[(pid, client command)] of the interactive clients attached to the role's session on this host, by pid."""
    if role is None or not getattr(role, "session", ""):
        return []
    table = proc_table() if table is None else table
    eco = getattr(role, "ecosystem", "") or ""
    cands = {pid: argv for pid, argv in table.items() if _maybe_client(argv, eco)}
    if not cands:
        return []  # nothing on this host looks like a client: no harness listing is read
    ids = client_ids(role)

    def match(ids_: tuple[str, ...]) -> list[tuple[int, str]]:
        return [(pid, cmd) for pid, argv in sorted(cands.items()) for cmd in [client_form(argv, eco, ids_)] if cmd]
    found = match(ids)
    if eco == "claude" and len(found) < len(cands):
        # a `claude attach` naming another id: the job's own id (its row's, stable across /clear) may be that one
        job = claude_job(role)
        if job and job not in ids:
            found = match(ids + (job,))
    return found


CLIENT_VERBS = {"claude": ("claude", "attach"), "codex": ("codex", "resume"), "muse": ("muse", "resume"),
                "google": ("agy", ""), "opencode": ("opencode", "")}


def _maybe_client(argv: list[str], eco: str) -> bool:
    """A cheap first look: the harness's client binary, followed by its attach verb (opencode: any arguments)."""
    name, verb = CLIENT_VERBS.get(eco, ("", ""))
    if not name:
        return False
    for i in range(min(3, len(argv))):
        b = os.path.basename(argv[i])
        if (b == name or (eco == "muse" and b.startswith(name))) and (not verb or argv[i + 1:i + 2] == [verb]):
            return True
    return False


def open_question(role) -> bool:
    """True when a Claude role's session is at an open question (ledger_watch.claude_session_hold; tests replace this).
    Codex and Muse turns have no question tool."""
    if role is None or role.ecosystem != "claude" or not role.session:
        return False
    try:
        import ledger_watch
        return ledger_watch.claude_session_hold(role.session) == "question"
    except Exception:  # noqa: BLE001 - unknown is said as nothing
        return False


def question_holds(spec, table: dict[int, list[str]] | None = None) -> list[tuple[str, int, str]]:
    """[(slug, pid, client command)] for each local role whose session is at an open question while a client is attached
    to it: the maintainer's answer to it, from anywhere, waits for that client (ledger_watch.question_stays)."""
    from roles import is_local
    out = []
    for role in spec.roles:
        if not getattr(role, "session", "") or not is_local(role, spec):
            continue
        if table is None:
            table = proc_table()  # read once, and only for a shoal with a session on this host
        try:
            clients = attached_clients(role, table)
            if clients and open_question(role):
                out += [(role.slug, pid, cmd) for pid, cmd in clients]
        except Exception:  # noqa: BLE001 - one role's listing never hides the others
            continue
    return out


def question_hold_lines(spec, table: dict[int, list[str]] | None = None) -> list[str]:
    """What `offline on` prints for question_holds: each client, where it runs, and the command that ends it."""
    here = config.server()
    return [f"  QUESTION HELD: {slug} is at an open question with a client attached (pid {pid}, `{cmd}`, on {here}): "
            f"answers sent to it wait until that client exits. If nobody is typing in it: "
            f"`shoal detach --shoal {spec.sid} --slug {slug}` (not done for you)"
            for slug, pid, cmd in question_holds(spec, table)]


def detach_here(spec, role, dry_run: bool = False) -> int:
    """End each client attached to the role's session on this host; print what was ended. 0 when none is left."""
    host = config.server()
    found = attached_clients(role)
    if not found:
        print(f"{role.slug}: no client is attached to its {role.ecosystem} session on {host}; nothing to do")
        return 0
    rc = 0
    for pid, cmd in found:
        if dry_run:
            print(f"[dry-run] would end pid {pid} (`{cmd}`) on {host}: the client attached to {role.slug}'s session")
            continue
        try:
            signal_client(pid)
        except ProcessLookupError:
            print(f"pid {pid} (`{cmd}`) on {host} had already exited")
            continue
        except OSError as exc:
            print(f"FAILED: pid {pid} (`{cmd}`) on {host}: {exc}")
            rc = 1
            continue
        deadline = time.time() + DETACH_WAIT_S
        while not client_gone(pid) and time.time() < deadline:
            time.sleep(0.2)
        if client_gone(pid):
            print(f"killed pid {pid} (`{cmd}`) on {host}: the client attached to {role.slug}'s session (SIGTERM); the "
                  f"session, its watcher and any view were left alone")
        else:
            print(f"FAILED: pid {pid} (`{cmd}`) on {host} did not exit on SIGTERM within {DETACH_WAIT_S:g} s; left as it is")
            rc = 1
    if not dry_run and rc == 0:
        print(f"{role.slug}: its watcher delivers what it held at its next tick")
    return rc


def detach_remote(host: str, sid: str, slug: str, dry_run: bool = False) -> int:
    """`shoal detach` on the role's own host, over its route: a client is ended only by the host it runs on."""
    import routes
    r = routes.route(host)
    if r is None:
        print(f"ERROR: {slug} runs on {host}, and this host has no route to it (`[hosts.{host}]` in the host config); "
              f"run `shoal detach --shoal {sid} --slug {slug}` there")
        return 2
    argv = routes.ssh_argv(r) + [routes.remote_cmd(r, "detach", "--shoal", sid, "--slug", slug, "--here",
                                                   *(["--dry-run"] if dry_run else []))]
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=REMOTE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: on {host}: {str(exc)[:160]}")
        return 2
    for line in (p.stdout + p.stderr).splitlines():
        if line.strip():
            print(f"on {host}: {line}")
    if p.returncode == 255:
        print(f"ERROR: ssh to {host} failed (exit 255)")
    return p.returncode


def cmd_detach(a) -> int:
    from roles import ShoalSpec, find_spec, host_of, is_local
    try:
        spec = ShoalSpec.load(find_spec(a.sid, a.spec))
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 2
    role = spec.role(a.slug)
    if role is None:
        print(f"ERROR: no role {a.slug!r} in {spec.sid} (roles: {', '.join(r.slug for r in spec.roles)})")
        return 2
    if not role.session:
        print(f"{a.slug}: no session (parked or retired); nothing to do")
        return 0
    if a.here or is_local(role, spec):
        return detach_here(spec, role, a.dry_run)
    return detach_remote(host_of(role, spec), spec.sid, role.slug, a.dry_run)


def add_parser(sub) -> None:
    import argparse
    p = sub.add_parser("detach", help="end the interactive client attached to a role's session (never the session)")
    config.add_id_arg(p, required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--spec", default="")
    p.add_argument("--dry-run", action="store_true", help="say which client would be ended, end nothing")
    p.add_argument("--here", action="store_true", help=argparse.SUPPRESS)  # the role's own host, asked over its route
    p.set_defaults(func=cmd_detach)
