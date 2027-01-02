#!/usr/bin/env python3
"""Shared primitives for exec-per-wake harnesses (Muse, Codex, Google Antigravity).

Each exec-per-wake harness runs one CLI process per turn against a durable session id, holds a per-session
flock under `<state root>/<session>/lock`, writes `run.jsonl`, `run.err` and `last.json`, and uses a
shoal-managed `ledger-watch --wake exec:<session>` watcher. Centralizing the shared state, lock, status,
env, watcher-arming and interactive-attach mechanics keeps the three adapters consistent and lets callers
dispatch through a single capability table rather than per-ecosystem branches.
"""
from __future__ import annotations

import fcntl
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cli.py")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
QUOTA_RE = re.compile(
    r"(rate.?limit|usage.?limit|quota|out of credits|insufficient|too many requests|\b429\b"
    r"|resource_exhausted|weekly limit|five.?hour limit|5.?hour limit|try again (in|at|after))",
    re.I,
)
ACTIVE_WINDOW_S = 120  # a session whose durable log changed within this long is mid-turn, not merely open

# Ecosystem capability table for exec-per-wake harnesses:
#   module:           Python module name under shoal/
#   dry_prefix:       dry-run session id prefix
#   id_origin:        how the first turn's session id is obtained (for dry-run messages)
#   tail_cmd:         read-only observer subcommand name
#   pass_model_wake:  whether each exec wake must pass model/effort explicitly
#   supports_accounts: whether the harness supports host-declared provider accounts
SPECS: dict[str, dict] = {
    "muse": {
        "module": "muse",
        "dry_prefix": "mu",
        "id_origin": "minted here",
        "tail_cmd": "muse-tail",
        "pass_model_wake": False,
        "supports_accounts": False,
    },
    "codex": {
        "module": "codex_harness",
        "dry_prefix": "cx",
        "id_origin": "read from its first event",
        "tail_cmd": "codex-tail",
        "pass_model_wake": True,
        "supports_accounts": True,
    },
    "google": {
        "module": "agy_harness",
        "dry_prefix": "gg",
        "id_origin": "read from its first event",
        "tail_cmd": "agy-tail",
        "pass_model_wake": True,
        "supports_accounts": True,
    },
}

CARD_TAILS: tuple[str, ...] = tuple(v["tail_cmd"] for v in SPECS.values())


class BusyError(RuntimeError):
    """A turn is already running for the session (its lock is held) or an interactive client holds it."""


def is_exec(ecosystem: str) -> bool:
    return ecosystem in SPECS


def spec_for(ecosystem: str) -> dict | None:
    return SPECS.get(ecosystem)


def module_for(ecosystem: str):
    """Import and return the harness module for an exec-per-wake ecosystem, or None."""
    info = SPECS.get(ecosystem)
    if info is None:
        return None
    return importlib.import_module(info["module"])


def state_root(env_name: str, prefix: str) -> str:
    return config.env(env_name) or os.path.join(tempfile.gettempdir(), f"{prefix}-{os.getuid()}")


def sdir(root: str, session: str, create: bool = False) -> str:
    # always a folder right below `root`: the id comes from the group's settings, and a reset deletes this folder whole
    name = session.replace("/", "_")
    d = os.path.join(root, "_none" if name in ("", ".", "..") else name)
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def lock_held(path: str) -> bool:
    """True when any process holds a lock on `path`, read from /proc/locks: the check takes no lock itself,
    so it can never make a starting turn or client fail with 'already in use'."""
    try:
        st = os.stat(path)
        want = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
        with open("/proc/locks") as fh:
            return any(want in ln.split() for ln in fh)
    except OSError:
        return False


def lock_busy(session_dir: str) -> bool:
    """True while a turn holds `session_dir/lock`."""
    lock = os.path.join(session_dir, "lock")
    if not os.path.exists(lock):
        return False
    try:
        with open(lock, "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def acquire_lock(session_dir: str, label: str):
    """Open and lock `session_dir/lock` non-blockingly; return the open file handle or raise BusyError."""
    os.makedirs(session_dir, exist_ok=True)
    fh = open(os.path.join(session_dir, "lock"), "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise BusyError(f"{label} is already running a turn")
    return fh


def link_turn_lock(temp_dir: str, real_dir: str) -> None:
    """Hard-link a first turn's temporary lock file into the real session directory (same inode, so the
    session reads busy from the moment its id is known)."""
    os.makedirs(real_dir, exist_ok=True)
    tl = os.path.join(real_dir, "lock")
    try:
        os.unlink(tl)
    except OSError:
        pass
    os.link(os.path.join(temp_dir, "lock"), tl)


def last_run(session_dir: str) -> dict:
    try:
        with open(os.path.join(session_dir, "last.json")) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_last(session_dir: str, last: dict) -> None:
    tmp = os.path.join(session_dir, f"last.json.{os.getpid()}.tmp")
    with open(tmp, "w") as fh:
        json.dump(last, fh)
    os.replace(tmp, os.path.join(session_dir, "last.json"))


def strip_claude_env(env: dict) -> dict:
    """Drop inherited Claude session identity from `env` in place and return it."""
    for k in [k for k in env if k.startswith("CLAUDE_CODE_") or k == "CLAUDECODE"]:
        env.pop(k)
    return env


def clean_turn_env(base: dict | None = None, *, drop_keys: tuple[str, ...] = (),
                   allow_api_env: str = "") -> dict:
    """Copy the environment for a turn, stripping inherited Claude session identity and (unless allowed)
    provider API keys that would override subscription logins."""
    env = dict(os.environ if base is None else base)
    if drop_keys and not (allow_api_env and config.env(allow_api_env)):
        for k in drop_keys:
            env.pop(k, None)
    return strip_claude_env(env)


def status_line(ecosystem: str, session: str, *, busy_fn, attached_fn, age_fn, last_fn,
                active_window_s: float = ACTIVE_WINDOW_S) -> str:
    """`<id8> status:busy|idle|unknown ...`, the shape every backend consumer matches on. An attached
    client adds `attached`, then `active` or `quiet` by the durable record's age (none: unreadable)."""
    fake = None
    try:
        from backends import fake_sessions
        fake = fake_sessions()
    except Exception:  # noqa: BLE001
        pass
    if fake is not None and ecosystem in fake:
        return str((fake.get(ecosystem) or {}).get(session, ""))
    if busy_fn(session):
        if not attached_fn(session):
            return f"{session[:8]} status:busy"
        age = age_fn(session)
        return (f"{session[:8]} status:busy attached"
                + ("" if age is None else " active" if age <= active_window_s else " quiet"))
    last = last_fn(session)
    if not last:
        return f"{session[:8]} status:idle never-run-here"
    tail = f" last:{last.get('terminal') or '?'} rc:{last.get('rc')}"
    return f"{session[:8]} status:idle{tail}"


def quota_hint(last: dict, pattern: re.Pattern = QUOTA_RE,
               reset_re: str = r"(?:resets?|try again) (?:at |in |after )?([^.\n|]{0,40})") -> str:
    """'' or a reset hint, from a failed last turn."""
    if last.get("terminal") not in ("failed", "error") and last.get("rc") in (0, None):
        return ""
    blob = f"{last.get('reason') or ''} {last.get('error') or ''} {last.get('text') or ''}"
    if not pattern.search(blob):
        return ""
    m = re.search(reset_re, blob, re.I)
    return (m.group(1).strip() if m else "") or "reset time unknown"


def maybe_request_quota_fallback(ecosystem: str, session: str, last: dict, *,
                                 pattern: re.Pattern = QUOTA_RE,
                                 reset_re: str = r"(?:resets?|try again) (?:at |in |after )?([^.\n|]{0,40})",
                                 dry_run: bool = False) -> bool:
    """When an exec turn ends on a provider usage limit, spawn health's `quota-fallback-check` for this
    role in the background (same lock, rules and decision as health runs). Returns True when requested."""
    if not session or not quota_hint(last, pattern=pattern, reset_re=reset_re):
        return False
    if dry_run:
        return True
    try:
        from backends import spawn_detached
        argv = [sys.executable, CLI, "quota-fallback-check", "--ecosystem", ecosystem, "--session", session]
        spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=config.tool_env())
        return True
    except Exception:  # noqa: BLE001 - never break the turn runner
        return False


def signed_out_hint(last: dict) -> str:
    """'' or the sign-out line from a failed last turn."""
    if last.get("terminal") not in ("failed", "error") and last.get("rc") in (0, None):
        return ""
    import accounts
    blob = "\n".join(str(last.get(k) or "") for k in ("reason", "error", "text"))
    return accounts.signed_out_line(blob)


def safe_text(text: str) -> str:
    """Strip terminal control characters so a transcript cannot inject escape sequences."""
    return "".join(c for c in text if c in "\n\t" or (c.isprintable() and c != "\x7f"))


def interactive_view_locked(h, session: str, argv: list[str], env: dict, notice: str,
                            cwd: str | None = None) -> int:
    """Explicit native access, serialized with start_run so a watcher cannot win the attach race.
    Checks for an attached client before taking the turn lock (an observer's client holds the lock too)."""
    import native_client
    pid = h.attached_client(session)
    if pid:
        raise BusyError(f"{native_client.held_message(pid)}; the live view remains available")
    with open(os.path.join(h.sdir(session, create=True), "lock"), "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BusyError("a turn is running; the live view remains available")
        print(notice, flush=True)
        return subprocess.run(argv, env=env, cwd=cwd if cwd and os.path.isdir(cwd) else None).returncode


def arm_watcher(spec, role, env: dict, dry_run: bool = False) -> str:
    """Start a role's persistent `ledger-watch --wake exec:<session>` watcher. ALREADY ARMED makes a
    second start a no-op."""
    if dry_run:
        return "arm (dry-run)"
    from roles import state_dir
    sd = state_dir(spec.sid)
    os.makedirs(sd, exist_ok=True)
    argv = [sys.executable, CLI, "ledger-watch", "--shoal", spec.sid, "--slug", role.slug,
            "--wake", f"exec:{role.session}", "--session", role.session, "--interval", "120"]
    from backends import spawn_detached
    log = open(os.path.join(sd, f"ledger-watch-{role.slug}.log"), "a")
    try:
        spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
    finally:
        log.close()
    return "armed"
