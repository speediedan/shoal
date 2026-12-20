#!/usr/bin/env python3
"""Google Antigravity CLI (`agy`) as a shoal harness: ONE `agy --input-format stream-json` PROCESS PER WAKE.

The same exec-per-wake design as Muse and Codex (shoal/muse.py, shoal/codex_harness.py, shoal/exec_harness.py):
conversations are durable on disk, the server's prompt cache survives across processes, an idle role costs no
process and no tokens, and shoal runs the role's persistent watcher (`ledger-watch --wake exec:<id>`).

Like Codex, `agy` mints the conversation id itself and prints it on the first `stream-json` event
(`{"event":"init","conversation_id":...}`). So a conversation's first turn starts under a temporary state key
(`new-<hex>`); the runner reads `conversation_id` from that first event, hard-links the turn's lock into the
conversation's own state directory (the same inode, so it reads busy from then on), switches `run.jsonl` there,
and `create_session` returns once the id is known. Later turns pass `--conversation <id>` (never `-c`, which
resolves by working directory). The prompt is sent on stdin as one `{"event":"user","message":{"content":...}}`
line under `--input-format stream-json` and stdin is closed, so prompts stay off the process table and are not
bounded by Linux's 128 KiB single-argument limit.

State per conversation lives in `<state root>/<conversation id>/` (default /tmp/shoal-agy-<uid>):
  lock          flock held by the process running a turn (the caller takes it; the runner inherits it)
  run.jsonl     every JSONL event `agy --output-format stream-json` printed, all turns appended
  run.err       its stderr
  last.json     the latest turn: started, ended, rc, terminal (completed|failed), reason, text, error
  prompt-*.txt  the prompts sent on stdin as stream-json user events

Permissions and environment: unattended turns pass `--dangerously-skip-permissions`. Every `agy` call prepares
its environment through `accounts.cli_env` (`accounts.CLI_ENV["google"]`): dropping `SSH_CONNECTION`,
`SSH_CLIENT`, `SSH_TTY` (with any of those set, `agy` hides its stored sign-in), dropping `GEMINI_API_KEY`
AFTER the account overlay (override on turns with `SHOAL_AGY_ALLOW_API_KEY=1`), and disabling auto-update
(`AGY_CLI_DISABLE_AUTO_UPDATE=true`) on turns, logins, views and maintenance calls while leaving it allowed on
quota reads and keepalive probes. Turns also drop every `CLAUDE_CODE_*` variable. Model ids carry effort
(`gemini-helium-xhigh`, `gemini-4-neon-high`): shoal's `model@effort` or `(model, effort)` resolves to one model
id and passes no `--effort`. A turn that ends `SUCCESS` with a denied action or an empty response, or ends
without a `result` event, is recorded as failed.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import accounts  # noqa: E402
import config  # noqa: E402
import exec_harness  # noqa: E402

CLI = exec_harness.CLI
UUID_RE = exec_harness.UUID_RE
QUOTA_RE = exec_harness.QUOTA_RE
ACTIVE_WINDOW_S = exec_harness.ACTIVE_WINDOW_S
BusyError = exec_harness.BusyError

CONVERSATION_WAIT_S = 120
TAIL_BYTES = 1048576
EFFORT_SUFFIXES = ("none", "low", "medium", "high", "xhigh", "max")
KEYRING_WARN_RE = re.compile(r"composite_token_storage\.go:\d+\].*falling back to file", re.I)
# Structured `error.type` values indicating a CLI permission refusal (never ordinary tool/command errors)
DENIED_ERROR_TYPES = frozenset({
    "permission_denied", "permissiondenied", "action_denied", "approval_denied",
    "tool_denied", "user_denied", "policy_denied", "denied",
})
# The CLI's own headless auto-denial and pre-tool-hook stderr notice wording (requires the auto-denial clause
# itself, never a lone hint line or ordinary command stderr such as "Permission denied")
STDERR_DENIED_RE = re.compile(
    r"(?:that headless mode cannot prompt for,\s*so\s+.+?\s+auto-denied"
    r"|tool call denied by pre-tool hook:)",
    re.I,
)
# Structured step_update error message wording emitted by `agy` when headless mode refuses a tool call
DENIED_MSG_RE = re.compile(
    r"(?:tool call denied automatically: confirmation required"
    r"|was denied automatically: this session cannot ask a user for approval"
    r"|that headless mode cannot prompt for,\s*so\s+.+?\s+auto-denied"
    r"|tool call denied by pre-tool hook:)",
    re.I,
)
PRINT_FLAGS = ("-p", "--print", "--prompt")
CONV_FLAGS = ("--conversation", "-r", "--resume")
CONV_EXTS = (".db", ".pb")


def state_root() -> str:
    return exec_harness.state_root("AGY_STATE", "shoal-agy")


def sdir(session: str, create: bool = False) -> str:
    return exec_harness.sdir(state_root(), session, create)


def agy_bin() -> str:
    """The agy executable, looked up afresh at each launch (`config.harness_which`: SHOAL_AGY_BIN, PATH, the
    tool path, ~/.local/bin/agy), never kept across runs."""
    return config.harness_which("agy") or "agy"


def agy_data_dir(home_dir: str = "") -> str:
    """The CLI's data directory (`~/.gemini/antigravity-cli`, or SHOAL_AGY_DATA for the default account)."""
    if not home_dir:
        over = config.env("AGY_DATA")
        if over:
            return os.path.expanduser(over)
    return os.path.join(os.path.expanduser(home_dir or "~"), ".gemini", "antigravity-cli")


def agy_homes() -> list[tuple[str, str]]:
    """[(account, data_dir)] of every Google account on this host, the default first."""
    over = config.env("AGY_DATA")
    if not accounts.several("google"):
        return [("", over or agy_data_dir())]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for acct in accounts.of("google"):
        if not acct and over:
            d = os.path.expanduser(over)
        else:
            e = accounts.env("google", acct)
            d = agy_data_dir(e.get("HOME", ""))
        key = os.path.realpath(d)
        if key not in seen:
            seen.add(key)
            out.append((acct, d))
    return out


def transcript_path(session: str) -> str:
    """`<data_dir>/brain/<session>/.system_generated/logs/transcript.jsonl` in whichever account holds it, else ''."""
    if not session:
        return ""
    for _, root in agy_homes():
        p = os.path.join(root, "brain", session, ".system_generated", "logs", "transcript.jsonl")
        if os.path.isfile(p):
            return p
    return ""


def conversation_account(session: str) -> str | None:
    """The account holding a conversation ('' the default), None when no account's store has it or none is declared."""
    if not session or not accounts.several("google"):
        return None
    for acct, root in agy_homes():
        if (os.path.isdir(os.path.join(root, "brain", session))
                or any(os.path.isfile(os.path.join(root, "conversations", f"{session}{ext}")) for ext in CONV_EXTS)):
            return acct
    return None


def resolve_model(model: str = "", effort: str = "") -> str:
    """Resolve shoal's `(model, effort)` or `model@effort` to one `agy --model` id (no `--effort` flag).
    Effort-bearing model ids already carry their suffix (`gemini-helium-xhigh`, `gemini-4-neon-high`); an
    effort-free stem (`gemini-helium` + `xhigh`) gets the suffix, a mismatched suffix (`gemini-helium-high` +
    `xhigh`) is replaced, and orchestrator ids without effort tiers are left as given."""
    m = (model or "").strip()
    e = (effort or "").strip().lower()
    if "@" in m:
        m, inline_e = m.split("@", 1)
        m = m.strip()
        if not e:
            e = inline_e.strip().lower()
    if not m or not e:
        return m
    if m.endswith(f"-{e}"):
        return m
    for suf in EFFORT_SUFFIXES:
        if m.endswith(f"-{suf}"):
            return m[:-len(suf)] + e
    if "orchestrator" in m.lower():
        return m
    return f"{m}-{e}"


def quota_group_for(model: str = "") -> str:
    """Which `agy usage` quota group a model draws from: '3p' for Claude/GPT models, else 'gemini'."""
    low = (model or "").strip().lower()
    if low.startswith(("claude-", "gpt-")):
        return "3p"
    return "gemini"


def turn_env(account: str | None = None, session: str = "") -> dict:
    """The environment of an `agy` call: inherited Claude session identity is stripped before the account overlay,
    then `accounts.cli_env` applies the account overlay and strips SSH_* variables and GEMINI_API_KEY (unless
    allowed) after it, disables auto-update, and sets the auto-compaction threshold above shoal's handover limit."""
    base = exec_harness.strip_claude_env(dict(os.environ))
    acct = account if account is not None else conversation_account(session)
    env = accounts.cli_env("google", acct, base=base, allow_update=False, allow_api=True, tool_env=False)
    compact_k = getattr(config, "google_compact_k", lambda: 0)()
    if compact_k:
        env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = f"{compact_k}K"
    return env


def is_headless_argv(argv: list[str]) -> bool:
    """True when `agy`'s argument tail selects headless mode (`-p`/`--print`/`--prompt`,
    `--input-format stream-json`, or `--output-format stream-json|json`). Never matched as an interactive client."""
    for i, arg in enumerate(argv):
        if arg in PRINT_FLAGS or any(arg.startswith(f + "=") for f in PRINT_FLAGS):
            return True
        if arg == "--input-format" and i + 1 < len(argv) and argv[i + 1] == "stream-json":
            return True
        if arg == "--input-format=stream-json":
            return True
        if arg == "--output-format" and i + 1 < len(argv) and argv[i + 1] in ("stream-json", "json"):
            return True
        if arg in ("--output-format=stream-json", "--output-format=json"):
            return True
    return False


def _conv_in_argv(argv: list[str], session: str) -> bool:
    for i, arg in enumerate(argv):
        if arg in CONV_FLAGS and i + 1 < len(argv) and argv[i + 1] == session:
            return True
        if any(arg == f"{f}={session}" for f in CONV_FLAGS):
            return True
    return False


def attached_client(session: str) -> int:
    """Pid of an interactive `agy --conversation <id>` (or `-r` / `--resume`) client holding the conversation,
    else 0. Headless turns (`-p` / `--print` / `--prompt` / `--input-format stream-json` /
    `--output-format stream-json|json`) are never matched as interactive clients."""
    if not session:
        return 0
    me = os.getpid()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit() and int(p) != me]
    except OSError:
        return 0
    for p in pids:
        try:
            with open(f"/proc/{p}/cmdline", "rb") as fh:
                argv = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
        except OSError:
            continue
        for i in (0, 1):
            if len(argv) > i + 1 and os.path.basename(argv[i]) == "agy":
                rest = argv[i + 1:]
                if not is_headless_argv(rest) and _conv_in_argv(rest, session):
                    return int(p)
                break
    return 0


def presence_held(session: str) -> bool:
    """True when any `agy` process (including a remote-control daemon turn) holds `<data_dir>/presence/<session>.lock`,
    checked read-only via `/proc/locks` (never takes a lock)."""
    if not session:
        return False
    for _, root in agy_homes():
        p = os.path.join(root, "presence", f"{session}.lock")
        if os.path.exists(p) and exec_harness.lock_held(p):
            return True
    return False


def busy(session: str) -> bool:
    """True while a turn holds the conversation's lock, an interactive client is attached, or another `agy` process
    (such as a remote-control daemon turn) holds the conversation's presence lock."""
    return bool(attached_client(session)) or exec_harness.lock_busy(sdir(session)) or presence_held(session)


def last_run(session: str) -> dict:
    return exec_harness.last_run(sdir(session))


def activity_age(session: str) -> float | None:
    """Seconds since the conversation's transcript last changed, or None when it cannot be found."""
    p = transcript_path(session)
    if not p:
        return None
    try:
        return max(0.0, time.time() - os.path.getmtime(p))
    except OSError:
        return None


def transcript_state(session: str) -> dict:
    """Read-only turn state from the tail of `transcript.jsonl`: `{question, has_reply, ended}`.
    `question` is True when the newest planner step invoked a user-question tool (`ask_question` / `ask_user_question`)
    with no subsequent user input; `has_reply` is True when the newest step is a finished `PLANNER_RESPONSE` with text
    waiting for the user; `ended` is its `created_at` timestamp."""
    out = {"question": False, "has_reply": False, "ended": ""}
    p = transcript_path(session)
    if not p:
        return out
    try:
        with open(p, "rb") as fh:
            fh.seek(max(os.path.getsize(p) - TAIL_BYTES, 0))
            lines = fh.read().decode(errors="replace").splitlines()
    except OSError:
        return out
    for ln in reversed(lines):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        etype = str(d.get("type") or "").upper()
        if etype == "USER_INPUT":
            return out
        if etype == "PLANNER_RESPONSE":
            ts = str(d.get("created_at") or "")
            calls = d.get("tool_calls")
            if isinstance(calls, list) and calls:
                names = {str(c.get("name") or c.get("tool_name") or "").lower()
                         for c in calls if isinstance(c, dict)}
                if names & {"ask_question", "ask_user_question", "askuserquestion"}:
                    return {"question": True, "has_reply": False, "ended": ts}
                return out
            body = _transcript_text(d.get("content") or d.get("response") or "").strip()
            if body:
                return {"question": False, "has_reply": True, "ended": ts}
            return out
    return out


def context_tokens(session: str) -> int | None:
    """Context size of the conversation's last model call (`input_tokens + cache_read_tokens`), read from the
    tail of `transcript.jsonl` (falling back to the latest `step_update.usage` in `run.jsonl`). Never uses
    cumulative `result.usage`. None when unknown."""
    p = transcript_path(session)
    if p:
        try:
            with open(p, "rb") as fh:
                fh.seek(max(os.path.getsize(p) - TAIL_BYTES, 0))
                lines = fh.read().decode(errors="replace").splitlines()
            for ln in reversed(lines):
                if '"input_tokens"' not in ln and '"cache_read_tokens"' not in ln:
                    continue
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("type") == "PLANNER_RESPONSE":
                    inp, cr = d.get("input_tokens"), d.get("cache_read_tokens")
                    if inp is not None or cr is not None:
                        return int(inp or 0) + int(cr or 0)
        except OSError:
            pass
    rp = os.path.join(sdir(session), "run.jsonl")
    try:
        with open(rp, "rb") as fh:
            fh.seek(max(os.path.getsize(rp) - TAIL_BYTES, 0))
            lines = fh.read().decode(errors="replace").splitlines()
        for ln in reversed(lines):
            if '"step_update"' not in ln or '"usage"' not in ln:
                continue
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            u = (d.get("step_update") or {}).get("usage") if isinstance(d, dict) else None
            if isinstance(u, dict) and (u.get("input_tokens") is not None or u.get("cache_read_tokens") is not None):
                return int(u.get("input_tokens") or 0) + int(u.get("cache_read_tokens") or 0)
    except OSError:
        pass
    return None


def status_line(session: str) -> str:
    """`<id8> status:busy|idle|unknown ...`, matching the other exec-per-wake adapters."""
    return exec_harness.status_line(
        "google", session, busy_fn=busy, attached_fn=attached_client, age_fn=activity_age,
        last_fn=last_run, active_window_s=ACTIVE_WINDOW_S,
    )


def quota_hint(session: str) -> str:
    """'' or a reset hint, from the last turn's failure."""
    return exec_harness.quota_hint(last_run(session), pattern=QUOTA_RE)


def signed_out_hint(session: str) -> str:
    """'' or the sign-out line from the last turn's failure."""
    return exec_harness.signed_out_hint(last_run(session))


def run_argv(session: str, repo_dir: str, model: str = "", effort: str = "") -> list[str]:
    """The command for one `agy` turn; the prompt arrives on stdin as one `stream-json` user event
    (`--input-format stream-json`), never in argv (keeps prompts off the process table and avoids Linux's
    128 KiB single-argument limit). Passes no `--effort` (encoded into the model id) and never passes `-c`."""
    argv = [agy_bin(), "--input-format", "stream-json", "--output-format", "stream-json",
            "--dangerously-skip-permissions"]
    m = resolve_model(model, effort)
    if m:
        argv += ["--model", m]
    if session:
        argv += ["--conversation", session]
    extra = config.env("AGY_ARGS")
    if extra:
        argv += shlex.split(extra)
    return argv


def _stream_input_line(prompt: str) -> str:
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"


def start_run(session: str, repo_dir: str, prompt: str, model: str = "", effort: str = "",
              dry_run: bool = False, account: str | None = None) -> str:
    """Start one `agy` turn in the background and return its state key immediately. Empty `session` starts
    a new conversation under a temporary key (`create_session` waits for its `conversation_id`)."""
    if dry_run:
        return session
    if session and attached_client(session):
        raise BusyError(f"agy conversation {session[:8]} has an interactive client attached")
    if session and not exec_harness.lock_busy(sdir(session)) and presence_held(session):
        raise BusyError(f"agy conversation {session[:8]} is active in another process or remote-control session")
    key = session or "new-" + uuid.uuid4().hex[:12]
    d = sdir(key, create=True)
    lock_fh = exec_harness.acquire_lock(d, f"agy conversation {(session or key)[:8]}")
    pf = os.path.join(d, f"prompt-{int(time.time() * 1000)}.txt")
    with open(pf, "w") as fh:
        fh.write(prompt)
    argv = [sys.executable, CLI, "agy-run", "--key", key, "--dir", repo_dir, "--prompt-file", pf,
            "--lock-fd", str(lock_fh.fileno())]
    if session:
        argv += ["--session", session]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    from backends import spawn_detached
    try:
        import agy_mcp
        agy_mcp.sync()
    except Exception as exc:  # noqa: BLE001 - a turn always starts
        print(f"shoal agy_mcp: warning: {str(exc)[:140]}", file=sys.stderr)
    log = open(os.path.join(d, "runner.log"), "a")
    try:
        spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                       cwd=repo_dir if os.path.isdir(repo_dir) else None, env=turn_env(account, session),
                       pass_fds=[lock_fh.fileno()])
    finally:
        log.close()
        lock_fh.close()
    return key


def create_session(repo_dir: str, brief: str, model: str = "", effort: str = "",
                   account: str | None = None) -> str:
    """Start a conversation's first turn and return its `conversation_id` (read from the first event)."""
    key = start_run("", repo_dir, brief, model=model, effort=effort, account=account)
    path = os.path.join(sdir(key), "conversation_id")
    end = time.time() + CONVERSATION_WAIT_S
    while time.time() < end:
        try:
            cid = open(path).read().strip()
            if cid:
                return cid
        except OSError:
            pass
        last = last_run(key)
        if last.get("ended") and not os.path.exists(path):
            why = last.get("reason") or last.get("error") or "no output"
            raise RuntimeError("agy ended before a conversation started: " + str(why)[-300:])
        time.sleep(0.3)
    raise RuntimeError(f"no conversation id from agy within {CONVERSATION_WAIT_S} s (see {sdir(key)}/run.err)")


def _event_cid(ev: dict) -> str:
    if not isinstance(ev, dict):
        return ""
    return str(ev.get("conversation_id")
               or (ev.get("step_update") or {}).get("conversation_id")
               or (ev.get("result") or {}).get("conversation_id") or "")


def _clean_stderr(text: str) -> str:
    """Drop harmless keyring-fallback warnings from `agy` stderr."""
    return "\n".join(ln for ln in (text or "").splitlines() if not KEYRING_WARN_RE.search(ln)).strip()


def _error_text(err) -> str:
    """Format a structured `{"type": ..., "message": ...}` error object or plain error string."""
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        et = str(err.get("type") or "").strip()
        return f"{et}: {msg}" if (et and msg) else (msg or et)
    return str(err or "").strip()


def _denied_in_step(su: dict) -> str:
    """Return a short reason if a `step_update` reports a CLI permission refusal (structured fields or
    headless auto-denial wording), else ''. Never matches ordinary failed tool commands or their output."""
    if not isinstance(su, dict):
        return ""
    state = str(su.get("state") or "").upper()
    tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
    tname = str(su.get("tool_name") or tinfo.get("name") or "tool")
    if state in ("DENIED", "REJECTED"):
        return f"action denied ({tname}: {state})"
    if tinfo.get("denied") is True or su.get("denied") is True:
        return f"action denied ({tname})"
    for field in (su.get("error"), tinfo.get("error")):
        if isinstance(field, dict):
            et = str(field.get("type") or "").strip().lower().replace("-", "_").replace(" ", "_")
            msg = str(field.get("message") or "").strip()
            if et in DENIED_ERROR_TYPES:
                return f"action denied ({tname}: {et})" + (f": {msg[:180]}" if msg else "")
            if msg and DENIED_MSG_RE.search(msg):
                return f"action denied ({tname}): {msg[:200]}"
        elif isinstance(field, str) and DENIED_MSG_RE.search(field):
            return f"action denied ({tname}): {field.strip()[:200]}"
    return ""


def _scan_turn_stderr(path: str, start_offset: int, *, tail_bytes: int = 2000,
                      chunk_size: int = 65536) -> tuple[str, str]:
    """Read one turn's stderr from `start_offset` in bounded chunks. Returns `(err_tail, denied)` where
    `err_tail` is the cleaned last `tail_bytes` and `denied` is the first CLI auto-denial notice anywhere
    in the turn's stderr (or '')."""
    denied = ""
    tail_buf = b""
    carry = b""
    try:
        with open(path, "rb") as fh:
            fh.seek(start_offset)
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                if len(chunk) >= tail_bytes:
                    tail_buf = chunk[-tail_bytes:]
                else:
                    tail_buf = (tail_buf + chunk)[-tail_bytes:]
                if not denied:
                    buf = carry + chunk
                    parts = buf.split(b"\n")
                    carry = parts.pop()
                    for raw_ln in parts:
                        ln = raw_ln.decode(errors="replace")
                        if not ln.startswith("--- ") and STDERR_DENIED_RE.search(ln):
                            denied = f"action denied: {ln.strip()[:200]}"
                            break
                    if not denied and len(carry) > chunk_size:
                        ln = carry.decode(errors="replace")
                        if not ln.startswith("--- ") and STDERR_DENIED_RE.search(ln):
                            denied = f"action denied: {ln.strip()[:200]}"
                        carry = carry[-512:]
            if not denied and carry:
                ln = carry.decode(errors="replace")
                if not ln.startswith("--- ") and STDERR_DENIED_RE.search(ln):
                    denied = f"action denied: {ln.strip()[:200]}"
    except OSError:
        return "", ""
    raw_err = tail_buf.decode(errors="replace")
    raw_lines = [ln for ln in raw_err.splitlines() if not ln.startswith("--- ")]
    return _clean_stderr("\n".join(raw_lines)), denied


def _denied_in_result(res: dict) -> str:
    if not isinstance(res, dict):
        return ""
    for key in ("denied_actions", "permission_denials"):
        val = res.get(key)
        if isinstance(val, list) and val:
            names = [str(x.get("tool_name") or x.get("tool") or x.get("action") or "")
                     for x in val if isinstance(x, dict)]
            names = [n for n in names if n]
            detail = ", ".join(names[:4]) if names else f"{len(val)} denied action(s)"
            return f"action denied ({detail})"
    status = str(res.get("status") or "")
    if "DENIED" in status.upper():
        return f"action denied ({status})"
    return ""


def cmd_agy_run(a) -> int:
    """The runner: one `agy --input-format stream-json` turn, its `stream-json` events appended to `run.jsonl`,
    result to `last.json`."""
    key = a.key
    d = sdir(key, create=True)
    session = a.session or ""
    held = None
    if session and attached_client(session):
        print(f"busy: an interactive client is attached to conversation {session[:8]}")
        return 75
    if a.lock_fd is None and session and not exec_harness.lock_busy(d) and presence_held(session):
        print(f"busy: conversation {session[:8]} is active in another process or remote-control session")
        return 75
    if a.lock_fd is None:
        try:
            held = exec_harness.acquire_lock(d, f"agy conversation {key[:8]}")
        except BusyError:
            print(f"busy: conversation {key[:8]} is already running a turn")
            return 75
    start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    last = {"session": session or key, "started": start, "pid": os.getpid(), "prompt": os.path.basename(a.prompt_file)}
    exec_harness.write_last(d, last)
    terminal: dict = {}
    streamed: list[str] = []
    denied = ""
    err_tail = ""
    rc = 1
    out = None
    cur = d
    try:
        prompt = open(a.prompt_file).read()
        argv = run_argv(session, a.dir, a.model, a.effort)
        err = open(os.path.join(d, "run.err"), "a")
        err_from = err.tell()
        err.write(f"--- {start} agy --input-format stream-json --output-format stream-json"
                  + (f" --conversation {session}" if session else "") + " ...\n")
        err.flush()
        import backends
        backends.harness_exe("agy")
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True,
                             cwd=a.dir if os.path.isdir(a.dir) else None, env=turn_env())

        def _feed_stdin(pipe, payload: str) -> None:
            try:
                pipe.write(payload)
                pipe.flush()
            except OSError:
                pass
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        feeder = threading.Thread(target=_feed_stdin, args=(p.stdin, _stream_input_line(prompt)), daemon=True)
        feeder.start()
        out = open(os.path.join(d, "run.jsonl"), "a")
        for line in p.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                ev = {}
            cid = _event_cid(ev)
            if cid and not session:
                session = cid
                cur = sdir(session, create=True)
                exec_harness.link_turn_lock(d, cur)
                out.close()
                out = open(os.path.join(cur, "run.jsonl"), "a")
                last["session"] = session
                exec_harness.write_last(cur, last)
                with open(os.path.join(d, "conversation_id"), "w") as fh:
                    fh.write(session + "\n")
            out.write(line)
            out.flush()
            kind = ev.get("event") if isinstance(ev, dict) else ""
            if kind == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
                    streamed.append(su["text_delta"])
                if not denied:
                    denied = _denied_in_step(su)
            elif kind == "result":
                res = ev.get("result") or {}
                status = str(res.get("status") or "").upper()
                resp = str(res.get("response") or "")
                res_denied = _denied_in_result(res)
                if res_denied and not denied:
                    denied = res_denied
                if status == "SUCCESS":
                    terminal = {"terminal": "completed", "text": resp or "".join(streamed)}
                else:
                    msg = _error_text(res.get("error")) or str(res.get("message") or resp or status or "error")
                    terminal = {"terminal": "failed", "reason": msg[:500], "text": resp or "".join(streamed)}
        rc = p.wait()
        feeder.join(timeout=2)
        err.close()
        err_tail, err_denied = _scan_turn_stderr(os.path.join(d, "run.err"), err_from)
        if not denied and err_denied:
            denied = err_denied
    except OSError as exc:
        err_tail = f"cannot run {agy_bin()}: {exc}"
    finally:
        if out is not None:
            out.close()
    text = (terminal.get("text") or "".join(streamed) or "")
    term = terminal.get("terminal") or ""
    reason = terminal.get("reason") or ""
    if not term:
        # Interrupted turn: process exited without emitting a `result` event
        term = "failed"
        reason = reason or (err_tail.splitlines()[-1][:300] if err_tail else "turn interrupted (no result event)")
        rc = rc or 1
    elif term == "completed" and denied:
        term = "failed"
        reason = denied[:500]
        rc = rc or 1
    elif term == "completed" and not text.strip():
        term = "failed"
        reason = "empty response from agy"
        rc = rc or 1
    elif rc != 0 and term == "completed":
        term = "failed"
        reason = reason or (err_tail.splitlines()[-1][:300] if err_tail else f"exited with code {rc}")
    last.update(
        ended=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        rc=rc,
        terminal=term,
        reason=reason or None,
        text=text[:2000],
        error=err_tail[-500:] if (rc or term == "failed") else "",
    )
    exec_harness.write_last(cur, last)
    if cur != d:
        exec_harness.write_last(d, last)
    if term == "failed":
        bad = exec_harness.signed_out_hint(last)
        if bad:
            acct = accounts.env_account("google") if accounts.several("google") else ""
            accounts.note_signin("google", acct, False, bad, "turn")
    if held is not None:
        held.close()
    exec_harness.maybe_request_quota_fallback("google", session, last, pattern=QUOTA_RE)
    return rc


def messages(session: str, limit: int = 20) -> str:
    """The final text of the latest turns, newest last."""
    out = []
    try:
        with open(os.path.join(sdir(session), "run.jsonl")) as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("event") == "result":
                    res = ev.get("result") or {}
                    st = str(res.get("status") or "").upper()
                    tag = "completed" if st == "SUCCESS" else "failed"
                    body = str(res.get("response") or _error_text(res.get("error")) or res.get("message") or "").strip()
                    out.append(f"[{tag}] {body}")
    except OSError:
        return ""
    return "\n".join(out[-limit:])


def interactive_flags(model: str = "", effort: str = "") -> list[str]:
    """Flags for an interactive `agy` client. `SHOAL_AGY_VIEW_ARGS` replaces the whole list.
    Includes `--remote-control` by default (controlled by `[google] remote_control` / `SHOAL_AGY_REMOTE_CONTROL`);
    headless turns (`run_argv`) never pass `--remote-control`."""
    extra = config.env("AGY_VIEW_ARGS")
    if extra:
        return extra.split()
    out = ["--remote-control"] if getattr(config, "google_remote_control", lambda: True)() else []
    m = resolve_model(model or config.env("AGY_MODEL") or "", effort)
    if m:
        out += ["--model", m]
    return out


def interactive_view(session: str, model: str = "", effort: str = "") -> int:
    """Explicit native access, serialized with `start_run` so a watcher cannot win the attach race."""
    if session and not exec_harness.lock_busy(sdir(session)) and presence_held(session):
        raise BusyError(f"agy conversation {session[:8]} is active in another process or remote-control session")
    return exec_harness.interactive_view_locked(
        sys.modules[__name__], session,
        [agy_bin(), "--conversation", session, *interactive_flags(model, effort)],
        turn_env(session=session),
        "Native interactive mode pauses automatic wakes until you exit Antigravity (/exit).",
    )


def observer_argv(session: str, model: str = "", effort: str = "") -> list[str]:
    """A role always opens an observer, including between turns. Native access requires an explicit key."""
    return [sys.executable, CLI, "agy-tail", "--session", session, "--allow-interactive",
            "--model", model, "--effort", effort]


def view_argv(session: str, model: str = "", effort: str = "") -> list[str]:
    """The viewer's command: interactive client when idle, read-only tail while a turn runs."""
    if busy(session):
        return [sys.executable, CLI, "agy-tail", "--session", session]
    return [agy_bin(), "--conversation", session, *interactive_flags(model, effort)]


def _display_event(ev: dict, streaming: bool) -> bool:
    """Render public turn output and tool names from `stream-json`, never prompts or tool payloads."""
    kind = ev.get("event") if isinstance(ev, dict) else ""
    if kind == "init":
        print("\n--- turn started ---", flush=True)
        return False
    if kind == "step_update":
        su = ev.get("step_update") or {}
        stype = su.get("step_type")
        if stype == "agent_response" and isinstance(su.get("text_delta"), str) and su["text_delta"]:
            print(exec_harness.safe_text(su["text_delta"]), end="", flush=True)
            return True
        if stype == "tool" and su.get("state") == "ACTIVE":
            tname = su.get("tool_name") or (su.get("tool_info") or {}).get("name") or "tool"
            print(f"\n[tool:{exec_harness.safe_text(str(tname))}]", flush=True)
        return streaming
    if kind == "result":
        res = ev.get("result") or {}
        st = str(res.get("status") or "ended").lower()
        if not streaming:
            body = str(res.get("response") or _error_text(res.get("error")) or res.get("message") or "")
            if body:
                print(exec_harness.safe_text(body), flush=True)
        print(f"\n--- turn {exec_harness.safe_text(st)} ---", flush=True)
        return False
    return streaming


def _transcript_text(val) -> str:
    """Extract plain text from a transcript `content` field (string or list of text blocks)."""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("content")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return ""


def _display_transcript_entry(ev: dict) -> None:
    """Render public turn output and tool names from `transcript.jsonl`, never prompts or raw tool payloads."""
    if not isinstance(ev, dict):
        return
    etype = str(ev.get("type") or "").upper()
    if etype == "USER_INPUT":
        print("\n--- turn started ---", flush=True)
        return
    if etype == "PLANNER_RESPONSE":
        body = _transcript_text(ev.get("content") or ev.get("response") or "")
        if body.strip():
            print(exec_harness.safe_text(body), flush=True)
        calls = ev.get("tool_calls")
        if isinstance(calls, list):
            for c in calls:
                if isinstance(c, dict):
                    tname = c.get("name") or c.get("tool_name") or ""
                    if tname:
                        print(f"[tool:{exec_harness.safe_text(str(tname))}]", flush=True)
        return
    tname = ev.get("tool_name") or (ev.get("tool_info") or {}).get("name") or ""
    if tname:
        print(f"[tool:{exec_harness.safe_text(str(tname))}]", flush=True)


def cmd_agy_tail(a) -> int:
    """Read-only live view of a conversation from its `transcript.jsonl` (falling back to `run.jsonl` until the
    transcript appears), without taking the session lock."""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "ui"))
    from ui_view import _getkey
    import native_client
    print(f"Antigravity {a.session}: live read-only view. Automatic wakes remain enabled.")
    interactive = getattr(a, "allow_interactive", False)
    keys = "[q/esc/ctrl+c] back to card" + ("   [i] native interactive (only when idle; /exit releases it)" if interactive else "")
    print(keys, flush=True)
    offset, streaming, inode, last_state, mode = 0, False, None, "", ""
    run_path = os.path.join(sdir(a.session), "run.jsonl")
    try:
        while True:
            before = offset
            tr = transcript_path(a.session)
            use_mode = "transcript" if tr else "run"
            path = tr or run_path
            if use_mode != mode:
                offset, streaming, inode, mode = 0, False, None, use_mode
            try:
                with open(path, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    if inode != st.st_ino or offset > st.st_size:
                        offset, streaming, inode = 0, False, st.st_ino
                        if st.st_size > 262144:
                            fh.seek(st.st_size - 262144)
                            fh.readline()
                            offset = fh.tell()
                    fh.seek(offset)
                    while True:
                        line = fh.readline()
                        if not line.endswith(b"\n"):
                            break
                        offset = fh.tell()
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(ev, dict):
                            if mode == "transcript":
                                _display_transcript_entry(ev)
                            else:
                                streaming = _display_event(ev, streaming)
            except OSError:
                pass
            if a.once:
                return 0
            state = native_client.state(sys.modules[__name__], a.session)
            if state != last_state or offset != before:
                print(f"\n[{state}] {keys}", flush=True)
                last_state = state
            k = _getkey(2)
            if k in ("q", "Q", "\x1b", "\x03"):
                return 0
            if interactive:
                native_client.on_key(sys.modules[__name__], k, a.session,
                                     getattr(a, "model", ""), getattr(a, "effort", ""), keys)
    except KeyboardInterrupt:
        return 0


def daemon_status(account: str = "") -> dict:
    """Read-only probe of the host's Antigravity remote-control daemon (`agy server status`).
    Drops SSH_* variables via `accounts.cli_env`. Returns `{running, signed_in, mode, active_turns, summary}`."""
    e = accounts.cli_env("google", account, allow_update=False, allow_api=False)
    exe = config.harness_which("agy") or shutil.which("agy", path=e.get("PATH", ""))
    if not exe:
        return {"running": False, "signed_in": None, "mode": "", "active_turns": 0,
                "summary": "agy is not on this host's tool path"}
    try:
        r = subprocess.run([exe, "server", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=15, env=e)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"running": False, "signed_in": None, "mode": "", "active_turns": 0,
                "summary": f"stopped ({exc.__class__.__name__})"}
    out = _clean_stderr((r.stdout or "") + "\n" + (r.stderr or ""))
    kv: dict[str, str] = {}
    for ln in out.splitlines():
        if ":" in ln:
            k, _, v = ln.partition(":")
            kv[k.strip().lower()] = v.strip()
    status_val = kv.get("status", "").lower()
    running = r.returncode == 0 and status_val == "running"
    mode = kv.get("mode", "")
    auth_val = kv.get("auth", "").lower()
    signed_in: bool | None = None
    if auth_val:
        signed_in = auth_val in ("ok", "valid", "authenticated", "signed in")
    try:
        active_turns = int(kv.get("active turns", "0").split()[0])
    except (ValueError, IndexError):
        active_turns = 0
    if running:
        auth_txt = "signed in" if signed_in else ("not signed in" if signed_in is False else "auth unknown")
        extra = f", mode {mode}" if mode else ""
        turns = f", {active_turns} active turn(s)" if active_turns else ""
        summary = f"running, {auth_txt}{extra}{turns}"
    else:
        summary = "stopped"
    return {"running": running, "signed_in": signed_in, "mode": mode, "active_turns": active_turns, "summary": summary}


def list_conversations() -> list[dict]:
    """Saved conversations discovered on disk across every Google account's data dir (no CLI invocation):
    [{id, account, brain_dir, conv_paths, db_path, pb_path, transcript, mtime}]. Accepts both `.db` (current
    CLI) and legacy `.pb` files under `conversations/`."""
    out: list[dict] = []
    seen: set[str] = set()
    for acct, root in agy_homes():
        ids: set[str] = set()
        broot = os.path.join(root, "brain")
        if os.path.isdir(broot):
            try:
                for name in os.listdir(broot):
                    if UUID_RE.fullmatch(name) and os.path.isdir(os.path.join(broot, name)):
                        ids.add(name)
            except OSError:
                pass
        croot = os.path.join(root, "conversations")
        if os.path.isdir(croot):
            try:
                for name in os.listdir(croot):
                    for ext in CONV_EXTS:
                        if name.endswith(ext) and UUID_RE.fullmatch(name[:-len(ext)]):
                            ids.add(name[:-len(ext)])
                            break
            except OSError:
                pass
        for cid in sorted(ids):
            if cid in seen:
                continue
            seen.add(cid)
            bdir = os.path.join(broot, cid)
            db = os.path.join(croot, f"{cid}.db")
            pb = os.path.join(croot, f"{cid}.pb")
            conv_paths = [p for p in (db, pb) if os.path.isfile(p)]
            tr = os.path.join(bdir, ".system_generated", "logs", "transcript.jsonl")
            mtimes = []
            for p in (tr, bdir, *conv_paths):
                try:
                    mtimes.append(os.path.getmtime(p))
                except OSError:
                    pass
            out.append({
                "id": cid,
                "account": acct,
                "brain_dir": bdir if os.path.isdir(bdir) else "",
                "conv_paths": conv_paths,
                "db_path": db if os.path.isfile(db) else "",
                "pb_path": pb if os.path.isfile(pb) else "",
                "transcript": tr if os.path.isfile(tr) else "",
                "mtime": max(mtimes) if mtimes else 0.0,
            })
    return out


def prune_conversation(session: str, delete: bool = True) -> str:
    """Delete a saved conversation through `agy conversations clean --yes <id>` (Antigravity has no archive
    API) and drop shoal's own per-conversation state. Refused while busy."""
    if busy(session):
        raise BusyError(f"agy conversation {session} is busy")
    acct = conversation_account(session)
    r = subprocess.run([agy_bin(), "conversations", "clean", "--yes", session],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                       env=turn_env(acct, session))
    if r.returncode != 0:
        err = _clean_stderr(r.stdout + "\n" + r.stderr) or f"rc={r.returncode}"
        raise RuntimeError(f"agy conversations clean {session} failed: {err[-200:]}")
    shutil.rmtree(sdir(session), ignore_errors=True)
    return f"deleted conversation {session}"


def cmd_agy_new(a) -> int:
    """Start a new Google Antigravity conversation (a first turn, then optionally save it as a standalone seat
    via `ui pick --harness google --save`)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", a.name):
        print(f"agy-new: {a.name!r} is not a usable seat name (letters, digits, . _ -)")
        return 2
    cwd = os.path.abspath(os.path.expanduser(a.cwd))
    if not os.path.isdir(cwd):
        print(f"agy-new: no such directory: {cwd}")
        return 2
    prompt = open(a.prompt_file).read() if a.prompt_file else a.prompt
    if not prompt.strip():
        print("agy-new: a first prompt is required (--prompt or --prompt-file)")
        return 2
    try:
        acct = accounts.normalize("google", getattr(a, "account", "") or "")
        cid = create_session(cwd, prompt, model=a.model, effort=a.effort, account=acct)
        end = time.time() + a.wait
        while busy(cid) and time.time() < end:
            time.sleep(1)
        if busy(cid):
            print(f"agy-new: the first turn is still running after {a.wait} s (conversation {cid})")
            return 1
    except (RuntimeError, OSError, ValueError) as e:
        print(f"agy-new: {e}")
        return 1
    print(f"{a.name}  {cid}  {cwd}")
    pick = [sys.executable, CLI, "ui", "pick", "--harness", "google", "--id", cid,
            "--label", a.label or a.name, "--cwd", cwd, "--save"]
    if acct:
        pick += ["--account", acct]
    if a.model:
        pick += ["--model", a.model]
    if a.effort:
        pick += ["--effort", a.effort]
    if a.pick:
        return subprocess.call(pick)
    print(f"open it with: shoal {' '.join(pick[2:])}")
    return 0


def arm_watcher(spec, role, dry_run: bool = False) -> str:
    """Shoal runs a Google role's persistent watcher: `ledger-watch --wake exec:<id>` starts a turn whenever
    there is work. ALREADY ARMED makes a second start a no-op."""
    return exec_harness.arm_watcher(spec, role, turn_env(role.account or None, role.session), dry_run=dry_run)


def add_parsers(sub) -> None:
    p = sub.add_parser("agy-run", help="(internal) run one Google Antigravity turn and record its result")
    p.add_argument("--key", required=True, help="the state key: the conversation id, or new-<hex> for a first turn")
    p.add_argument("--session", default="", help="the conversation id (absent on a conversation's first turn)")
    p.add_argument("--dir", required=True)
    p.add_argument("--prompt-file", required=True)
    p.add_argument("--lock-fd", type=int, default=None, help="an inherited, already locked lock descriptor")
    p.add_argument("--model", default="")
    p.add_argument("--effort", default="")
    p.set_defaults(func=cmd_agy_run)
    n = sub.add_parser("agy-new", help="start a new Google Antigravity standalone conversation")
    n.add_argument("name")
    n.add_argument("--cwd", default=".")
    n.add_argument("--prompt", default="")
    n.add_argument("--prompt-file", default="")
    n.add_argument("--model", default="")
    n.add_argument("--effort", default="")
    n.add_argument("--account", default="")
    n.add_argument("--label", default="")
    n.add_argument("--wait", type=int, default=900, help="seconds to wait for the first turn to finish")
    n.add_argument("--pick", action="store_true", help="also save it as a standalone Herdr card (ui pick --save)")
    n.set_defaults(func=cmd_agy_new)
    q = sub.add_parser("agy-tail", help="read-only view of a Google Antigravity conversation's turns")
    q.add_argument("--session", required=True)
    q.add_argument("--once", action="store_true")
    q.add_argument("--allow-interactive", action="store_true", help="offer explicit native access with i while idle")
    q.add_argument("--model", default="")
    q.add_argument("--effort", default="")
    q.set_defaults(func=cmd_agy_tail)
