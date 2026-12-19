#!/usr/bin/env python3
"""A persistent ledger-watch moves itself into a systemd scope of its own (architecture doc §7).

A Claude role arms its watcher from a Bash call in its own session, so the watcher starts in the cgroup of the account's
Claude daemon (`shoal-claude-daemon@<account>.service`): `setsid` gives it a session of its own, not a cgroup. Whatever
ends that unit's cgroup (a daemon replacement, `systemctl kill`, a stop under another KillMode) then ends every watcher
started from that account's sessions too, though job units, which run in their own cgroups, survive (measured
2026-12-02: all eleven Claude watchers on two hosts sat in a daemon unit's cgroup).

So a persistent watcher (`direct`, `send:`, `exec:`), once it knows it is the one armed for its role, asks the user
manager for a transient scope holding just its own pid (`StartTransientUnit` with `PIDs`, through `busctl`), in
`shoal-watch.slice`. Its later children (a wake's short client call, a Codex or Muse turn) start there too. One path
covers every arm: the role's own, the health quorum's re-arm, and shoal's Codex and Muse arms. A watcher already running
reaches it without a restart: it re-executes in place (same pid) once shoal's code changes, and the new code moves it.

Only the pid moves: a child it started earlier stays where it is. The move never stops a watcher: when there is no user
manager (no systemd, a container, macOS), or the call fails, the watcher keeps running where it is and says why in its
log. A watcher already in a `shoal-watch-*.scope` is left there (a re-exec in place).

A `pool reserve` started from a session moves itself the same way (`move_request`): with a direct wake shoal stops and
resumes a Claude session, and a waiting request in the daemon's cgroup ended with it and lost its place in line.

Off with `watch_scope = false` in the host config or SHOAL_WATCH_SCOPE=0; off under SHOAL_FAKE_SESSIONS (the selftests)
unless SHOAL_WATCH_SCOPE=1. SHOAL_WATCH_SCOPE_BUSCTL names another busctl (tests).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

SLICE = "shoal-watch.slice"  # nested under shoal.slice, beside shoal-claude.slice and shoal-jobs.slice
PREFIX = "shoal-watch-"
RESERVE_PREFIX = "shoal-reserve-"  # a waiting `pool reserve` (move_request)
DAEMON = "shoal-claude-daemon@"  # the unit a Claude session's commands run in
CALL_TIMEOUT_S = 15
SETTLE_S = 10.0  # how long a queued move may take to land


def cgroup_of(pid: int) -> str:
    """The unified-hierarchy cgroup path of `pid` ('' when unreadable)."""
    try:
        with open(f"/proc/{pid}/cgroup") as fh:
            for line in fh.read().splitlines():
                if line.startswith("0::"):
                    return line[3:].strip()
    except OSError:
        pass
    return ""


def own_scope(cg: str, prefix: str = PREFIX) -> str:
    """The `shoal-watch-*.scope` unit (or another `prefix`'s) a cgroup path is, '' when it is none."""
    leaf = cg.rstrip("/").rsplit("/", 1)[-1]
    return leaf if leaf.startswith(prefix) and leaf.endswith(".scope") else ""


def mode() -> str:
    """'on', or why it is off."""
    v = config.env("WATCH_SCOPE")
    if not v:
        f = config.file_values().get("watch_scope", "auto")
        v = "1" if f is True else "0" if f is False else str(f)
    v = v.strip().lower()
    if v in ("0", "false", "no", "off"):
        return "off (watch_scope / SHOAL_WATCH_SCOPE)"
    if config.env("FAKE_SESSIONS") and v not in ("1", "true", "yes", "on"):
        return "off (SHOAL_FAKE_SESSIONS: a test)"
    return "on"


def unit_name(slug: str, pid: int, prefix: str = PREFIX) -> str:
    """`shoal-watch-<slug>-<pid>.scope`: the pid keeps two shoals' roles of one slug apart on a host."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", slug).strip("-.")[:80] or "role"
    return f"{prefix}{safe}-{pid}.scope"


def busctl() -> str:
    return config.env("WATCH_SCOPE_BUSCTL") or shutil.which("busctl") or ""


def call_env() -> dict:
    """The environment for the user-bus call: a watcher started from a session may lack the bus address, which the
    user manager's runtime directory gives."""
    env = config.tool_env()
    if not env.get("DBUS_SESSION_BUS_ADDRESS") and not env.get("XDG_RUNTIME_DIR"):
        run = f"/run/user/{os.getuid()}"
        if os.path.isdir(run):
            env["XDG_RUNTIME_DIR"] = run
    return env


def start_argv(unit: str, pid: int, description: str) -> list[str]:
    return [busctl(), "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", "4",
            "PIDs", "au", "1", str(pid), "Description", "s", description, "Slice", "s", SLICE,
            "CollectMode", "s", "inactive-or-failed", "0"]


def move(sid: str, slug: str, pid: int | None = None, prefix: str = PREFIX,
         what: str = "ledger-watch") -> tuple[str, str]:
    """Move `pid` (this process) into a scope of its own. Returns (outcome, detail): outcome is "moved", "kept" (already
    in one), "off" or "failed"; detail names the unit and where it was, or why not. Never raises."""
    pid = pid or os.getpid()
    try:
        m = mode()
        if m != "on":
            return "off", m
        before = cgroup_of(pid)
        if not before:
            return "off", "no cgroup v2 path for this process (not Linux, or no unified hierarchy)"
        have = own_scope(before, prefix)
        if have:
            return "kept", have
        if "/user@" not in before:
            return "off", f"not under a user manager ({before})"
        if not busctl():
            return "off", "no busctl"
        unit = unit_name(slug, pid, prefix)
        r = subprocess.run(start_argv(unit, pid, f"shoal {what} {slug}@{sid}"), capture_output=True, text=True,
                           timeout=CALL_TIMEOUT_S, env=call_env(), stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return "failed", f"{unit}: {(r.stderr or r.stdout).strip()[-200:] or f'busctl exit {r.returncode}'}"
        # the call returns once the job is queued; the move itself follows (systemd 255 measured 2026-12-02: still in the
        # old cgroup right after the call, in the scope a moment later)
        end, after = time.monotonic() + SETTLE_S, ""
        while True:
            after = cgroup_of(pid)
            if own_scope(after, prefix) == unit:
                return "moved", f"{unit} (was {before})"
            if time.monotonic() >= end:
                return "failed", f"{unit} started but this process is still in {after or '?'} after {SETTLE_S:g}s"
            time.sleep(0.1)
    except Exception as exc:  # noqa: BLE001 - a watcher never stops over its scope
        return "failed", f"{type(exc).__name__}: {str(exc)[:200]}"


def move_request(sid: str, slug: str, pid: int | None = None) -> tuple[str, str]:
    """Move a `pool reserve` out of a Claude daemon's cgroup, before it waits or starts its ssh client. One in a
    unit of its own (a job, a `systemd-run`) or in a login session stays: that unit owns its life. Never raises."""
    leaf = cgroup_of(pid or os.getpid()).rstrip("/").rsplit("/", 1)[-1]
    if not leaf.startswith(DAEMON):
        return "off", f"not in a Claude daemon's unit ({leaf or 'no cgroup'})"
    return move(sid, slug, pid, RESERVE_PREFIX, "pool reserve")
