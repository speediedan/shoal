#!/usr/bin/env python3
"""Session backends: one interface per agent ecosystem.

- OpenChamberBackend (opencode sessions): fully scripted create/send/status.
- ClaudeBackend (claude sessions): brief generation + explicit operator launch.
  A Claude session CANNOT be created headless — it needs an interactive
  terminal on the native `claude` binary, and subscription models must never
  be routed through opencode. So restart never silently skips a consumer:
  it writes the brief file (built from the lane plan_state + queue paths)
  and either launches `claude "<brief>"` when a TTY is present or prints the
  exact launch command and records the consumer as PENDING until the operator
  confirms with --consumer-launched. "Needs no prompt" after a shoal restart
  is therefore a spec violation by construction, not a judgment call.
- MuseBackend (Muse Code sessions): one `muse exec --session-id` process per wake, durable sessions,
  no daemon (shoal/muse.py has the design). Shoal itself runs the role's persistent watcher.
- CodexBackend (Codex CLI threads): the same shape as Muse, one `codex exec` (resume) process per wake
  (shoal/codex_harness.py has the design; the thread id is minted by Codex on the first turn).
- GoogleBackend (Google Antigravity conversations): the same exec-per-wake shape, one
  `agy --input-format stream-json` process per wake (shoal/agy_harness.py has the design; the conversation id is
  minted by `agy` on the first turn).
"""
from __future__ import annotations

import contextlib
import datetime
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import accounts  # noqa: E402
import claude_daemon  # noqa: E402
import config  # noqa: E402
import request_nudge  # noqa: E402

TOOL_PATH = config.tool_path()

_ENV = config.tool_env()


def tool_which(name: str) -> str | None:
    """A harness binary, looked up afresh (`config.harness_which`): on this process's PATH, else on the host's tool
    path (`tool_path`), else at its known install locations. A command run over ssh gets a login shell's PATH, which on
    a host with an nvm install lacks `claude` (measured 2026-10-20: a remote `shoal view` failed with "No such file or
    directory: 'claude'")."""
    return config.harness_which(name)


# A launch waits this long for a harness binary that is missing (an update replaces it: 2026-11-25, a context restart
# failed on a missing `claude` and nothing tried again), looking again every LAUNCH_POLL_S.
LAUNCH_WAIT_S = 60.0
LAUNCH_POLL_S = 5.0


def launch_wait_s() -> float:
    """LAUNCH_WAIT_S, or `SHOAL_LAUNCH_WAIT_S` (the selftests set 0: a host with no harness CLI fails at once there)."""
    try:
        return max(0.0, float(config.env("LAUNCH_WAIT_S") or LAUNCH_WAIT_S))
    except ValueError:
        return LAUNCH_WAIT_S


class HarnessMissing(FileNotFoundError):
    """A harness CLI still missing after a launch's wait (`harness_exe`)."""


def _sleep(s: float) -> None:
    """A launch's wait for its harness binary. Tests replace this, never `time.sleep` itself."""
    import time as _time
    _time.sleep(s)


def harness_exe(name: str, wait_s: float | None = None) -> str:
    """The executable to launch harness `name` with now, looked up afresh (`tool_which`, never a path kept from an
    earlier run). Missing, it is looked up again every LAUNCH_POLL_S for up to `wait_s` (launch_wait_s): a CLI mid-update
    comes back within a minute or so. Raises HarnessMissing, saying what was looked at, when it does not. The wait is
    counted in the sleeps it takes (`_sleep`), so a test that replaces `_sleep` runs it at once."""
    wait = launch_wait_s() if wait_s is None else max(0.0, float(wait_s))
    waited = 0.0
    while True:
        exe = tool_which(name)
        if exe:
            return exe
        if waited >= wait:
            raise HarnessMissing(2, f"{config.harness_missing(name) or 'no ' + name + ' executable'}"
                                    + (f" (looked again for {wait:g} s)" if wait else ""), name)
        step = min(LAUNCH_POLL_S, wait - waited)
        _sleep(step)
        waited += step


def run_harness(name: str, args: list[str], wait_s: float | None = None, wrap=None, **kw) -> subprocess.CompletedProcess:
    """`subprocess.run` of harness `name` with `args`, its executable resolved at this call (`harness_exe`). An exec that
    fails on a missing file (the link replaced between the lookup and the exec, or the interpreter it names gone
    mid-update) is tried again within the same wait. `wrap`: a function applied to the argv (`detached`)."""
    wait = launch_wait_s() if wait_s is None else max(0.0, float(wait_s))
    waited = 0.0
    while True:
        exe = harness_exe(name, wait - waited)
        argv = [exe, *args]
        try:
            return subprocess.run(wrap(argv) if wrap else argv, **kw)
        except FileNotFoundError as exc:
            if waited >= wait:
                raise HarnessMissing(2, f"{name} would not start: {exc}" + (f" (tried for {wait:g} s)" if wait else ""),
                                     name) from exc
            step = min(LAUNCH_POLL_S, wait - waited)
            _sleep(step)
            waited += step


def fake_sessions() -> dict | None:
    """Test hook (same family as SHOAL_FAKE_PR / SHOAL_FAKE_REF_STATE): SHOAL_FAKE_SESSIONS=
    '{"claude": [<claude agents --json rows>], "opencode": {"<session id>": "<status line>"}}'
    answers every session-liveness probe without calling a harness CLI. None when unset."""
    raw = config.env("FAKE_SESSIONS")
    if not raw:
        return None
    import json as _json
    return _json.loads(raw)


class UnsupportedError(RuntimeError):
    pass


class Backend:
    ecosystem = "?"

    def sessions(self) -> list[dict]:
        """Discover pickable sessions without a turn or attach. Rows carry session, label,
        cwd and state, plus optional job/model/effort. Unsupported discovery returns no rows.
        A future ACP backend can implement this hook without changing the picker menu."""
        return []

    def create(self, title: str, repo_dir: str, dry_run: bool = False,
               brief: str = "", name: str = "", model: str = "",
               effort: str = "") -> str:
        raise NotImplementedError

    def reset(self, session: str, prompt: str, label: str = "", cwd: str = "", dry_run: bool = False) -> dict:
        """Start a NEW conversation in the same seat with `prompt` as its first message (a handover from a start doc;
        docs/handover.md), retire the old one, and return {"session", "job", "did"} for the caller to record. The
        concept is ecosystem neutral; each harness implements it its own way, and ACP's `session/new` plus
        `session/prompt` is the target form. A harness without one raises UnsupportedError: the handover then stops
        after its advise step and a reset by hand stays possible."""
        raise UnsupportedError(f"{self.ecosystem}: no reset yet (a new session from the start doc, by hand)")

    def adopt(self, session: str, label: str, since: str, dry_run: bool = False) -> dict:
        """The rest of a `reset` that was cut short after its launch: the new session named `label` started at or after
        `since` (UTC, to the second), with the old one retired, in `reset`'s form. {} when it started none."""
        return {}

    def prune(self, session: str, job: str = "", mode: str = "purge", dry_run: bool = False) -> str:
        """Remove an OLD incarnation from the harness's own session listing, so retired sessions stop piling up there
        (docs/handover.md, "Pruning old incarnations"). `mode` is `purge` (remove) or `archive` (hide, recoverable);
        each harness maps it onto what it has. This is the primitive only: which sessions are safe to prune (never a
        current, parked, registered, live or locked one) is decided by `prune.py`, which is the only caller. Returns
        what was done; raises UnsupportedError for a harness with no way to do it."""
        raise UnsupportedError(f"{self.ecosystem}: no prune")

    def send(self, session_id: str, repo_dir: str, prompt: str,
             dry_run: bool = False, model: str = "") -> None:
        raise NotImplementedError

    def messages(self, session_id: str, repo_dir: str, limit: int = 20,
                 role: str = "") -> str:
        raise NotImplementedError

    def status(self, session_id: str, repo_dir: str) -> str:
        raise NotImplementedError

    def wake(self, spec, role, text: str, condition: str = "", dry_run: bool = False) -> str:
        """Direct session wake: put `text` in front of `role`'s session so its next turn starts
        on it. One interface, one implementation per ecosystem; the health quorum and the
        sensors wake roles only through this. Returns the channel used, or `no-adapter (..)`."""
        return f"no-adapter ({self.ecosystem} has no session wake)"

    def view_argv(self, session_id: str, model: str = "", effort: str = "") -> tuple[list[str], dict[str, str]]:
        """(argv, extra env) of the harness's own interactive client for an EXISTING session, for an
        operator to watch or answer it (`shoal view`, the UI adapters). Never creates, resumes or
        messages a session: viewing is not a wake, and a resume of a running Claude session forks it.
        Extra env may carry a credential the client needs; the caller passes it to the client process
        only and never prints it. `model` and `effort` are the seat's own (spec role or registry entry)
        for clients that take them per run; harnesses whose client ignores them may too."""
        raise UnsupportedError(f"{self.ecosystem}: no viewer client")

    def live_model(self, session_id: str, repo_dir: str) -> str:
        return ""

    def quota_paused(self, session_id: str, repo_dir: str = "") -> str:
        """'' or the quota-reset hint (agent-neutral contract; see heartbeat
        quota-paused klass). Each backend implements its own signal."""
        return ""

    def live_model(self, session_id: str, repo_dir: str) -> str:
        """Provider/model the session actually runs ('' when unexposed).

        Sessions can be switched mid-life at user direction, so the spec's
        recorded model drifts; sync-models reconciles it. Matters at relaunch:
        a relaunched session inherits the RECORDED model, so a drifted record
        relaunches the wrong model."""
        return ""


def opencode_server() -> tuple[str, str]:
    """(port, pid) of the opencode server listening on loopback (OpenChamber's), or ("", "").
    SHOAL_FAKE_OPENCODE_SERVER='<port>:<pid>' answers it in tests."""
    fake = config.env("FAKE_OPENCODE_SERVER")
    if fake:
        port, _, pid = fake.partition(":")
        return port, pid
    try:
        r = subprocess.run(["ss", "-tlnpH"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "", ""
    cands = []
    for line in r.stdout.splitlines():
        if "opencode" in line and "127.0.0.1:" in line:
            m = re.search(r"127\.0\.0\.1:(\d+)", line)
            p = re.search(r"pid=(\d+)", line)
            if m and p:
                cands.append((m.group(1), p.group(1)))
    for port, pid in cands:  # prefer the managed server: the one started with a server password
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                if b"OPENCODE_SERVER_PASSWORD=" in fh.read():
                    return port, pid
        except OSError:
            continue
    return cands[0] if cands else ("", "")


def openchamber_instance() -> tuple[str, str]:
    """(base URL, UI password) of the running OpenChamber web server, from the instance file it writes for its own
    CLI (`<data dir>/run/openchamber-<port>.json`; data dir `$OPENCHAMBER_DATA_DIR`, else the host config's
    `[tool_env]` value, else ~/.config/openchamber), or ("", "") when none runs. Loopback only: the file's host is the
    bind address."""
    import glob
    import json as _json
    base = (os.environ.get("OPENCHAMBER_DATA_DIR", "").strip() or config.tool_env_extra().get("OPENCHAMBER_DATA_DIR")
            or os.path.expanduser("~/.config/openchamber"))
    for f in sorted(glob.glob(os.path.join(base, "run", "openchamber-*.json"))):
        try:
            d = _json.load(open(f))
            port = int(d.get("port") or 0)
            pid = int(open(f[:-5] + ".pid").read().strip() or 0)
        except (OSError, ValueError, TypeError):
            continue
        if port and pid and os.path.exists(f"/proc/{pid}"):
            return f"http://127.0.0.1:{port}", str(d.get("uiPassword") or "")
    return "", ""


_OC_COOKIE: dict[str, str] = {}


def openchamber_api(method: str, path: str, body: dict | None = None, directory: str = "",
                    timeout: float = 30) -> tuple[int, object]:
    """One request to the OpenChamber web server's HTTP API: (status, parsed JSON body or None). Session archive is
    OpenChamber's own (`POST /api/openchamber/sessions/archive`: opencode 2 carries `time.archived` but has no route
    that sets it); everything under `/api/` else is opencode's own API, proxied (`DELETE /api/session/<id>`). Never
    the opencode CLI: that starts a second server on the live store. A UI password is answered as its own CLI does
    (`POST /auth/session`, then the session cookie). SHOAL_FAKE_OPENCHAMBER_API=<file> (tests) appends each write
    request to the file as one JSON line and answers it as the server would; a GET is answered from `<file>.get.json`
    ({path without query: body}) and not logged."""
    import json as _json
    import urllib.error
    import urllib.request
    fake = config.env("FAKE_OPENCHAMBER_API")
    if fake:
        if method == "GET":
            try:
                answers = _json.load(open(fake + ".get.json"))
            except (OSError, ValueError):
                answers = {}
            return 200, answers.get(path.split("?", 1)[0], {"data": []})
        with open(fake, "a") as fh:
            fh.write(_json.dumps({"method": method, "path": path, "body": body, "directory": directory}) + "\n")
        if path.endswith("/sessions/archive"):
            return 200, {"archived": [{"id": i} for i in (body or {}).get("ids", [])], "failedIds": []}
        return 204, None
    url, pw = openchamber_instance()
    if not url:
        raise UnsupportedError("no OpenChamber server is running (no live instance file under its run directory)")

    def call(cookie: str) -> tuple[int, object]:
        hdr = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = _json.dumps(body).encode()
            hdr["Content-Type"] = "application/json"
        if directory:
            hdr["x-opencode-directory"] = directory
        if cookie:
            hdr["Cookie"] = cookie
        req = urllib.request.Request(url + path, data=data, method=method, headers=hdr)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, code = r.read(), r.status
        except urllib.error.HTTPError as exc:
            raw, code = exc.read(), exc.code
        try:
            parsed = _json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return code, parsed

    code, parsed = call(_OC_COOKIE.get(url, ""))
    if code == 401 and pw:
        lc, _, sc = _login(url, pw, timeout)
        m = re.search(r"(oc_ui_session(?:_\d+)?=[^;]+)", sc)
        if lc < 300 and m:
            _OC_COOKIE[url] = m.group(1)
            code, parsed = call(m.group(1))
    return code, parsed


def _login(url: str, pw: str, timeout: float) -> tuple[int, object, str]:
    import json as _json
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url + "/auth/session", data=_json.dumps({"password": pw}).encode(), method="POST",
                                 headers={"Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, None, ";".join(r.headers.get_all("Set-Cookie") or [])
    except urllib.error.HTTPError as exc:
        return exc.code, None, ""


def _run(*argv: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True,
                          timeout=timeout, env=_ENV)


class OpenChamberBackend(Backend):
    ecosystem = "opencode"

    def sessions(self) -> list[dict]:
        import json
        r = _run("openchamber", "session", "list", "--limit", "15", "--with-status", "--json", timeout=30)
        if r.returncode:
            raise RuntimeError(f"session list exited {r.returncode}")
        return [{"session": s["id"], "label": str(s.get("title") or s["id"][:12])[:40],
                 "state": (s.get("status") or {}).get("type"),
                 "cwd": (s.get("location") or {}).get("directory")}
                for s in json.loads(r.stdout or "{}").get("sessions", []) if s.get("id")]

    def wake(self, spec, role, text: str, condition: str = "", dry_run: bool = False) -> str:
        """opencode: a direct send to the session, whether or not its watcher is alive."""
        if dry_run:
            return "opencode-send (dry-run)"
        try:
            self.send(role.session, spec.dir, text, model=getattr(role, "model", ""),
                      effort=getattr(role, "effort", ""))
            return "opencode-send"
        except Exception as exc:  # noqa: BLE001
            return f"opencode-send FAILED ({str(exc)[:80]})"

    def prune(self, session: str, job: str = "", mode: str = "archive", dry_run: bool = False,
              directory: str = "") -> str:
        """opencode: `archive` sets OpenChamber's archive flag (the session leaves every listing and can be restored
        from OpenChamber's archive view); `purge` deletes the session through opencode's own API, proxied by
        OpenChamber. Both go through the OpenChamber server (openchamber_api), never the opencode CLI."""
        if dry_run:
            return f"would {'delete' if mode == 'purge' else 'archive'} opencode session {session}"
        if mode == "purge":
            code, body = openchamber_api("DELETE", f"/api/session/{session}", directory=directory)
            if code >= 300 and code != 404:
                raise RuntimeError(f"delete {session}: HTTP {code} {str(body)[:120]}")
            return f"deleted opencode session {session}" + (" (already gone)" if code == 404 else "")
        code, body = openchamber_api("POST", "/api/openchamber/sessions/archive", {"ids": [session]})
        failed = (body or {}).get("failedIds") if isinstance(body, dict) else None
        if code >= 300 or failed:
            raise RuntimeError(f"archive {session}: HTTP {code} {str(body)[:120]}")
        return f"archived opencode session {session}"

    def view_argv(self, session_id: str, model: str = "", effort: str = "") -> tuple[list[str], dict[str, str]]:
        """The stock opencode TUI as a CLIENT of OpenChamber's running server (`--server URL
        --session ID`): no second server, so the one-writer store rule holds. The server's password is
        OPENCODE_SERVER_PASSWORD in that server process's own environment (same uid); the password in
        opencode's service.json is NOT accepted by the live server (measured 2026-10-01)."""
        port, pid = opencode_server()
        if not port:
            raise UnsupportedError("no opencode server listening on loopback (OpenChamber down? never start one here)")
        pw = ""
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                for kv in fh.read().split(b"\0"):
                    if kv.startswith(b"OPENCODE_SERVER_PASSWORD="):
                        pw = kv.split(b"=", 1)[1].decode()
        except OSError:
            pass
        if not pw:
            raise UnsupportedError(f"no server password in the environment of opencode server pid {pid}")
        b = tool_which("opencode") or os.path.expanduser("~/.opencode/bin/opencode")
        argv = [b, "--server", f"http://127.0.0.1:{port}"] + (["--session", session_id] if session_id else [])
        return argv, {"OPENCODE_PASSWORD": pw}

    def create(self, title: str, repo_dir: str, dry_run: bool = False,
               brief: str = "", name: str = "", model: str = "",
               effort: str = "") -> str:
        # The session is created empty; prompt, model and effort travel on send.
        # Role startup sends separately, while a caller supplying a brief starts its first turn here.
        if dry_run:
            return "ses_DRYRUN_" + re.sub(r"\W+", "_", title)
        r = _run("openchamber", "session", "create", "--dir", repo_dir,
                 "--title", title)
        m = re.search(r"ses_[A-Za-z0-9]+", r.stdout + r.stderr)
        if not m:
            raise RuntimeError(f"session create failed for {title!r}: "
                               f"{(r.stdout + r.stderr).strip()[-500:]}")
        sid = m.group(0)
        if brief:
            self.send(sid, repo_dir, brief, model=model, effort=effort)
        return sid

    def send(self, session_id: str, repo_dir: str, prompt: str,
             dry_run: bool = False, model: str = "", effort: str = "") -> None:
        if dry_run:
            return
        argv = ["openchamber", "session", "send", "--session", session_id,
                "--dir", repo_dir, "--prompt", prompt]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--variant", effort]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                           env=_ENV)
        if r.returncode != 0:
            raise RuntimeError(f"session send to {session_id} failed: "
                               f"{(r.stdout + r.stderr).strip()[-500:]}")

    def messages(self, session_id: str, repo_dir: str, limit: int = 20,
                 role: str = "") -> str:
        argv = ["openchamber", "session", "messages", "--session", session_id,
                "--dir", repo_dir, "--limit", str(limit)]
        if role:
            argv += ["--role", role]
        return _run(*argv).stdout

    def status(self, session_id: str, repo_dir: str) -> str:
        fake = fake_sessions()
        if fake is not None:
            return str((fake.get("opencode") or {}).get(session_id, ""))
        r = _run("openchamber", "session", "status", "--session", session_id,
                 "--dir", repo_dir)
        return (r.stdout + r.stderr).strip().splitlines()[0] \
            if (r.stdout + r.stderr).strip() else ""

    def live_model(self, session_id: str, repo_dir: str) -> str:
        import json as _json
        r = _run("openchamber", "session", "list", "--dir", repo_dir,
                 "--all", "--json")
        try:
            d = _json.loads(r.stdout)
        except Exception:
            return ""
        sessions = d.get("sessions") if isinstance(d, dict) else d
        for s in sessions or []:
            if s.get("id") == session_id:
                m = s.get("model") or {}
                pid, mid = m.get("providerID", ""), m.get("id", "")
                return f"{pid}/{mid}" if pid and mid else (mid or "")
        return ""

    def quota_paused(self, session_id: str, repo_dir: str = "") -> str:
        """'' or the quota-reset hint. opencode refuses sends at quota: those
        failures land as error message rows, so scan recent rows for
        hard-exhaustion signatures (PROVISIONAL patterns — no live opencode
        quota event has been seen on this host to calibrate against; transient
        429 rate-limits deliberately excluded, they self-resolve). Storage
        layout is read through opencode_store (v1 `message`, v2 `session_message`)."""
        try:
            from opencode_store import connect_ro, db_path, message_source
            db = db_path()
            if not os.path.isfile(db):
                return ""
            con = connect_ro(db)
            try:
                _, table, extra = message_source(con)
                cutoff = (datetime.datetime.now(datetime.timezone.utc).timestamp()
                          - 6 * 3600) * 1000
                rows = con.execute(
                    f"SELECT data FROM {table} WHERE session_id=? AND "
                    "time_created >= ? AND (data LIKE '%insufficient_quota%' OR "
                    "data LIKE '%insufficient credits%' OR data LIKE "
                    "'%quota exceeded%' OR data LIKE '%out of credits%' OR "
                    f"data LIKE '%payment required%'){extra} ORDER BY time_created DESC "
                    "LIMIT 3", (session_id, cutoff)).fetchall()
            finally:
                con.close()
        except Exception:
            return ""
        if not rows:
            return ""
        m = re.search(r"resets? ([^.\n|]{0,40})", rows[0][0], flags=re.I)
        reset = m.group(1).split("\x1b")[0].strip() if m else "reset time unknown"
        return reset or "reset time unknown"


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
RESUMED_NOTE = ("Your session was resumed for this wake: its worker had been retired (idle) or had died, so "
                "background commands it ran inside the session are gone. A detached ledger-watch survives that; "
                "`next` says whether yours is armed. Act on this wake: ")
RESTORED_DIR_NOTE = ("Your session's directory {path} was gone, and Claude resumes a session only from its own "
                     "directory, so shoal restored it as a detached worktree of {anchor} at {sha}. It is a placeholder: "
                     "work in your real worktree by absolute path, never commit here, and never remove the directory "
                     "your session started in. ")
WAITERS_STOPPED_NOTE = ("Your in-session waiters were stopped to deliver this wake: a job or CI wait, or a loop that "
                        "only polled a file or a unit (they held every wake "
                        "back for as long as they ran). The jobs run on, and your watcher wakes you on each `job:` or "
                        "CI wait you recorded, so re-arm a waiter only if no recorded wait covers it, another "
                        "role's job included. Act on this wake: ")
SEAT_WAITERS_NOTE = ("Your declared waiters ({waiters}) were stopped to deliver this wake (they held every wake back "
                     "for as long as they ran). Act on this wake, then arm them again as your start doc says: ")
WORK_OVER_NOTE = ("Your session was stopped and resumed to deliver this wake: Claude Code still listed background tasks in "
                  "flight, but none was alive (no process held a shell's output, every subagent's record said finished). "
                  "You may never have been told that they ended, so read their output before you rely on them. Act on this "
                  "wake: ")
QUESTION_CLOSED_NOTE = ("YOUR OPEN QUESTION WAS CLOSED: the turn held at it was stopped, and nobody answered the prompt "
                        "itself. A role runs `next`: if the maintainer answered its asks from outside its chat (the Asks "
                        "dialog), MAIL says which of its asks each `re ask` line answers, or that it names an ask it no "
                        "longer has. Act on those, and raise again only what is still open. ")
WORK_HOLD = "background work in flight"  # `deferred (<this>)`: a wake waits for the session's own background tasks
# a background command that only waits on the role's own job or on CI: stopping it loses nothing, since the job unit runs on
# and the role's recorded wait (and its detached watcher) covers it. Anything else in flight is real work and holds the wake.
# what a waiter's pipeline runs beside it: output filters, never work of their own (2026-11-18: a role's
# `job wait .. | sed .. | grep .. | tail` held its wake for hours with sed and grep counted as work)
WAITER_HELPERS = ("tail", "sleep", "cat", "head", "sed", "grep", "ugrep", "egrep", "fgrep", "awk", "cut", "tr", "tee",
                  "sort", "uniq", "wc")
WAITER_SHELL = ("for ", "done", "fi", "if ", "while ", "until ", "echo ", "printf ", "true") + tuple(f"{h} " for h in WAITER_HELPERS)
WAITER_RE = re.compile(r"(?:\bshoal|cli\.py) (?:job wait|ci-wait) |\bgh (?:run watch|pr checks [^|;&]*--watch)\b")
# what a script given to `ssh <host>` may run beside its wait and still be a waiter (`remote_waits`): commands that write
# nothing, whatever their arguments (so no sed, awk, sort, tee or find), and the shell's own words
REMOTE_READS = frozenset(("tail", "head", "cat", "grep", "egrep", "fgrep", "cut", "tr", "wc", "ls", "stat", "date", "echo",
                          "printf", "seq", "sleep", "test", "[", "true", "false", ":", "cd", "export", "break", "continue",
                          "exit", "wait"))
REMOTE_WORDS = frozenset(("if", "then", "else", "elif", "fi", "while", "until", "do", "done", "!", "{", "}"))
SYSTEMCTL_READS = frozenset(("is-active", "is-failed", "show", "status", "list-units"))
SSH_VALUE_OPTS = frozenset("-" + c for c in "bcDEeFIiJLlmOopQRSWw")  # ssh options whose value is the next word




# Claude Code arms a watch on an Artifact page the session publishes (it hears comments sent to Claude there) and counts
# it in flight: `artifact_watch` in `kinds`, one in `tasks`, and how many in `drainableMonitors`, never an entry in
# `fan`. It lasts as long as the session, so it is no work that ends and wakes it; Claude Code leaves `drainableMonitors`
# out of its own test for retiring a worker, and a resumed worker arms the watch again. Found 2026-12-06: a role that
# had published a page, with no background task started, took no wake for 9 h; another, for three days.
ARTIFACT_WATCH = "artifact_watch"


def in_flight(state: dict) -> dict:
    """A Claude job's `inFlight` without its artifact watches (above): {} when the state has none. Only the count Claude
    Code gives as `drainableMonitors` comes off `tasks`, so a watch it does not count that way still reads as a task."""
    fl = (state or {}).get("inFlight") or {}
    if not isinstance(fl, dict):
        return {}
    kinds = list(fl.get("kinds") or [])
    try:
        watches, tasks = int(fl.get("drainableMonitors") or 0), int(fl.get("tasks") or 0)
    except (TypeError, ValueError):
        return fl
    if watches <= 0 or ARTIFACT_WATCH not in kinds:
        return fl
    return dict(fl, tasks=max(0, tasks - watches), kinds=[k for k in kinds if k != ARTIFACT_WATCH], drainableMonitors=0)


def live_task_commands(pid) -> list[str] | None:
    """The commands the background shells under a Claude worker (`pid`, its own process or the service's) run now: the
    leaf processes below each `bash` it started. None when /proc cannot say (no such process here, no shell). A task's
    label is its whole command line, so `di-sync commit && shoal job wait ..` reads as work long after the commit ended
    (2026-11-18, a role whose maintainer's answer waited behind it); what runs now is what holds the session."""
    try:
        pid = int(pid)
        kids: dict[int, list[int]] = {}
        comm: dict[int, str] = {}
        for e in os.listdir("/proc"):
            if not e.isdigit():
                continue
            try:
                stat = open(f"/proc/{e}/stat").read()
            except OSError:
                continue
            name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
            comm[int(e)] = name
            kids.setdefault(int(rest[1]), []).append(int(e))
    except (OSError, ValueError, TypeError):
        return None
    if pid not in comm:
        return None
    shells, todo = [], list(kids.get(pid, []))
    while todo:
        q = todo.pop()
        if comm.get(q) == "bash":
            shells.append(q)  # a task's shell: what runs below it is the task; a bash inside it is part of it
        else:
            todo += kids.get(q, [])
    out = []
    for sh in shells:
        stack, leaves = list(kids.get(sh, [])), []
        while stack:
            q = stack.pop()
            if kids.get(q):
                stack += kids[q]
            else:
                leaves.append(q)
        for q in leaves:
            try:
                out.append(open(f"/proc/{q}/cmdline").read().replace("\0", " ").strip())
            except OSError:
                continue
    return out if shells else None


def _is_waiter(text: str, extra: tuple = ()) -> bool:
    """`text` (a task label's command, or a command a task's shell runs) is a waiter: `WAITER_RE`, or it names one of a
    seat's declared waiters (`extra`: distinctive commands, such as its mail watcher's script, from its registry entry's
    `waiters`)."""
    return bool(WAITER_RE.search(text + " ")) or any(x and x in text for x in extra)


def _quoted_substitutions(word: str) -> list[str] | None:
    """The scripts of the `$(..)` inside one quoted word (`"done $(date -u)"`), None when one does not close. Quotes are
    not read: a parenthesis inside one cuts the script short, and its open quote then stops _script_commands."""
    out, at = [], word.find("$(")
    while at >= 0:
        depth, end = 1, at + 2
        while end < len(word) and depth:
            depth += {"(": 1, ")": -1}.get(word[end], 0)
            end += 1
        if depth:
            return None
        out.append(word[at + 2:end - 1])
        at = word.find("$(", end)
    return out


def _script_commands(script: str) -> list[list[str]] | None:
    """The simple commands of a shell script, each as its words, those inside `$(..)` too, quoted or not. None when it
    writes a file (any redirection but to /dev/null or another descriptor), or holds what is not read here: a
    here-document, a process substitution, backticks, quotes that do not close."""
    import shlex
    lex = shlex.shlex(script, posix=True, punctuation_chars=";|&()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    try:
        toks = list(lex)
    except ValueError:
        return None
    out: list[list[str]] = []
    outer: list[list[str]] = []
    cur: list[str] = []
    i = 0
    while i < len(toks):
        t, nxt = toks[i], toks[i + 1] if i + 1 < len(toks) else ""
        i += 1
        if "`" in t:
            return None
        if "$(" in t:
            for inner in _quoted_substitutions(t) or [None]:
                got = None if inner is None else _script_commands(inner)
                if got is None:
                    return None
                out += got
        if not t or set(t) - set(";|&()<>\n"):
            cur.append(t)
        elif "<" in t or ">" in t:
            if not (t == "<" and nxt or t == ">&" and nxt.isdigit() or t in (">", ">>", "&>", ">&") and nxt == "/dev/null"):
                return None
            i += 1  # its target
        else:
            for ch in t:
                if ch == "(":
                    outer.append(cur if cur and cur[-1].endswith("$") else [])
                    cur = [] if outer[-1] else cur
                    if cur:
                        return None  # `f()` or an array: not read here
                    continue
                if ch == ")" and not outer:
                    return None  # a `case` pattern
                if cur:
                    out.append(cur)
                cur = outer.pop() if ch == ")" else []
    return None if outer else out + ([cur] if cur else [])


def remote_waits(cmd: str) -> bool:
    """`cmd` is an `ssh <host> <script>` whose script only waits and reads: it sleeps, follows a file or runs a waiter
    (`WAITER_RE`), and every other command in it is one of REMOTE_READS or a `systemctl` query. Stopping it loses nothing
    that is not read again in a second, while it holds every wake for as long as it polls: the leaf process here is `ssh`,
    so nothing below it says what it does (2026-12-30: two notices that a guard had stopped a role's jobs waited behind
    such loops for 10 min). Anything else, or a script that `_script_commands` cannot read, is work."""
    words = cmd.split()
    if not words or os.path.basename(words[0]) != "ssh":
        return False
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in SSH_VALUE_OPTS else 1
    script = re.sub(r"^\s*" + r"\s+".join(re.escape(w) for w in words[:i + 1]), "", cmd, count=1).strip()
    cmds = _script_commands(script) if script else None
    waits = False
    for c in cmds or []:
        while c and (c[0] in REMOTE_WORDS or re.match(r"[A-Za-z_]\w*=", c[0])):
            c = c[1:]
        if not c or c[0] == "for" and len(c) > 1:
            continue
        name = os.path.basename(c[0])
        if name == "systemctl":
            if next((w for w in c[1:] if not w.startswith("-")), "") not in SYSTEMCTL_READS:
                return False
        elif WAITER_RE.match(" ".join([name] + c[1:]) + " ") or \
                name in ("python3", "python") and re.match(r"\S*cli\.py (?:job wait|ci-wait) ", " ".join(c[1:]) + " "):
            waits = True
        elif name not in REMOTE_READS:
            return False
        waits = waits or name == "sleep" or name == "tail" and any(re.match(r"-[a-zA-Z]*[fF]|--follow", w) for w in c[1:])
    return waits


def orphan_task_commands(dirs: list[str]) -> dict[str, list[str]]:
    """{task id: the commands it runs now}, for each background shell that holds its output file under one of `dirs` open:
    the leaf processes of what it started. Found by the file, so whatever its parent is. A shell can outlive the worker
    that started it, and Claude Code takes it over when the session is resumed: it counts the task and reports its end,
    while nothing of it runs under the new worker (measured 2026-12-17: a polling script survived the stop for one
    wake and then held the next ones for 28 min)."""
    holders = task_holders(dirs)
    if not holders:
        return {}
    kids: dict[int, list[int]] = {}
    for e in os.listdir("/proc"):
        if e.isdigit():
            try:
                stat = open(f"/proc/{e}/stat").read()
                kids.setdefault(int(stat[stat.rindex(")") + 2:].split()[1]), []).append(int(e))
            except (OSError, ValueError, IndexError):
                continue
    out: dict[str, list[str]] = {}
    for tid, pids in holders.items():
        todo, seen = list(pids), set()
        while todo:
            q = todo.pop()
            if q in seen:
                continue
            seen.add(q)
            if kids.get(q):
                todo += kids[q]
                continue
            try:
                cmd = open(f"/proc/{q}/cmdline").read().replace("\0", " ").strip()
            except OSError:
                continue
            if cmd:
                out.setdefault(tid, []).append(cmd)
    return out


def _orphans_run(state: dict, dirs: list[str]) -> list[str]:
    """What a job's background shells run now when none is under its worker (`orphan_task_commands`): [] unless the shells
    found account for every task Claude Code counts, each one its list names among them."""
    fl = in_flight(state)
    if set(fl.get("kinds") or []) - {"local_bash"}:
        return []
    found = orphan_task_commands(dirs) if dirs else {}
    if len(found) < int(fl.get("tasks") or 0) or any(str(t.get("id") or "") not in found for t in open_tasks(state)):
        return []
    return [c for cmds in found.values() for c in cmds]


def only_waiters(state: dict, pid=None, extra: tuple = (), dirs: list[str] | None = None) -> bool:
    """True when every background task a Claude job has in flight is one of its waiters (`WAITER_RE`, whatever role's job a
    `job wait` names: the job is a unit of its own and runs on; one on another role's job held a wake for 55 min,
    2026-12-25), so a wake may stop and resume it (2026-11-18: four roles' in-session `job wait`s held every
    wake, an operator's urgent message included, for hours). Failing that, what the worker's shells run now (`pid`,
    `live_task_commands`): every command a waiter, a waiter's helper, or a loop that
    only polls another host (`remote_waits`). With no shell under the worker, what the shells
    that outlived an earlier one run (`dirs`, the job's task directories: `_orphans_run`). False when anything else runs,
    or nothing says what runs. `extra` adds a standalone seat's declared waiters (`_is_waiter`): an operator seat's mail watcher is a
    shell script of its own, and it held the seat's every wake and its context handover for as long as it ran (measured
    2026-12-08 and 12-09: check-ins deferred 16 min, and no handover at 634k against a 500k limit)."""
    extra = tuple(x for x in extra or () if x)
    if _labels_only_waiters(state, extra):
        return True
    fan = state.get("fan") if isinstance(state, dict) else None
    fl = in_flight(state)
    if int(fl.get("queued") or 0) or any((t or {}).get("kind") != "shell" for t in fan or []):
        return False  # a subagent or a queued task has no shell to look at: it is work
    live = live_task_commands(pid) if pid else None
    if live is None and pid:
        live = _orphans_run(state, dirs or [])
    elif not fan:
        return False  # not itemised: the shells under the worker need not be all there is
    if not live:
        return False
    for cmd in live:
        name = os.path.basename(cmd.split(" ", 1)[0])
        if name in WAITER_HELPERS:
            continue
        if not _is_waiter(cmd, extra) and not remote_waits(cmd):
            return False
    return True


def _labels_only_waiters(state: dict, extra: tuple = ()) -> bool:
    """The task labels' half of `only_waiters`: every in-flight task is a shell whose every command is a waiter."""
    fan = state.get("fan") if isinstance(state, dict) else None
    fl = in_flight(state)
    if not fan or int(fl.get("queued") or 0) or len(fan) < int(fl.get("tasks") or 0):
        return False
    for t in fan:
        label = str((t or {}).get("label") or "")
        if (t or {}).get("kind") != "shell" or not _is_waiter(label, extra):
            return False
        # every command in it is a waiter, a loop keyword or a harmless helper: `job wait .. && <a test suite>` is work
        for seg in re.split(r"&&|\|\||[;|\n]", label):
            seg = re.sub(r"^\s*(?:do|then|else)\s+", "", seg).strip()
            if seg and not seg.startswith(WAITER_SHELL) and not _is_waiter(seg, extra):
                return False
    return True


# a `queued` count is work only while something can still start it: a running task, or a state written this recently.
# Measured 2026-11-19: it-tune's job ended its turn `blocked` at 05:13Z with tasks 0, its one shell done and queued 1,
# and that state file stayed unchanged for 12 h, so every wake (the maintainer's answer to its asks included) was
# deferred as "background work in flight" every two minutes from 16:37Z on.
QUEUED_STALE_S = 1800.0


def work_in_flight(state: dict) -> bool:
    """True when a Claude job has work in flight that would end on its own: a running task or kind, or a queued count
    that is not left over (`QUEUED_STALE_S`). An artifact watch is neither (`in_flight`)."""
    fl = in_flight(state)
    if int(fl.get("tasks") or 0) or fl.get("kinds"):
        return True
    if not int(fl.get("queued") or 0):
        return False
    running = any(isinstance(t, dict) and not t.get("doneAt") for t in state.get("fan") or [])
    return running or float(state.get("_age_s") or 0) < QUEUED_STALE_S


# ---- a job's background tasks, verified -------------------------------------------------------------------------
# Claude Code counts a job's background tasks itself (state.json `inFlight.tasks`, and `fan`: one entry per task, with
# `doneAt` once it ends), and that count can hold tasks that have ended: measured 2026-11-25 on an operator seat, the
# app read several tasks and a subagent outstanding while two shells were alive and every subagent had finished. Shoal
# checks each entry Claude still lists against evidence of its own: a background shell writes its output to
# <tmp>/claude-<uid>/<cwd>/<session>/tasks/<task id>.output, so it is alive while a process holds that file open; a
# subagent's record (<claude home>/projects/<cwd>/<session>/subagents/agent-<id>.meta.json, the target of its
# `.output` link there) says `finished: true` once it has. An entry with no such evidence either way is taken as
# Claude lists it.

def claude_tmp_root() -> str:
    """Where Claude Code keeps its per-session task files: <tmp>/claude-<uid>."""
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"claude-{os.getuid()}")


def claude_task_dirs(ids: list[str]) -> list[str]:
    """The task directories of a Claude job's conversations (`ids`: its current, original and recorded session ids)."""
    import glob
    out: list[str] = []
    for sid in dict.fromkeys(i for i in ids if i and re.fullmatch(r"[0-9a-f-]{8,64}", i)):
        out += glob.glob(os.path.join(claude_tmp_root(), "*", sid, "tasks"))
    return out


def task_holders(dirs: list[str]) -> dict[str, set[int]]:
    """{task id: the live processes that hold its output file under one of `dirs` open (stdout or stderr)}, from /proc."""
    roots = tuple(os.path.realpath(d) + os.sep for d in dirs)
    out: dict[str, set[int]] = {}
    if not roots:
        return out
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return out
    for pid in pids:
        for fd in ("1", "2"):
            try:
                t = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if t.startswith(roots) and t.endswith(".output"):
                out.setdefault(os.path.basename(t)[:-len(".output")], set()).add(int(pid))
    return out


def task_writers(dirs: list[str]) -> set[str]:
    """Task ids whose output file under one of `dirs` a live process holds open (`task_holders`)."""
    return set(task_holders(dirs))


def agent_finished(dirs: list[str], task_id: str) -> bool | None:
    """True when a subagent's own record says it finished, False when it says it runs, None when there is none."""
    import json as _json
    for d in dirs:
        link = os.path.join(d, f"{task_id}.output")
        target = os.path.realpath(link) if os.path.islink(link) else ""
        meta = target[:-len(".jsonl")] + ".meta.json" if target.endswith(".jsonl") else ""
        try:
            m = _json.load(open(meta)) if meta else None
        except (OSError, ValueError):
            m = None
        if isinstance(m, dict):
            return bool(m.get("finished"))
    return None


def row_task_dirs(row: dict, state: dict) -> list[str]:
    """The task directories of a `claude agents` row's job (`claude_task_dirs`), from the row and its state."""
    return claude_task_dirs([str(row.get("sessionId") or ""), str(row.get("originalSessionId") or ""),
                             str((state or {}).get("sessionId") or "")])


def open_tasks(state: dict) -> list[dict]:
    """The `fan` entries Claude Code lists as not ended (its todo items are no tasks)."""
    return [t for t in (state or {}).get("fan") or [] if isinstance(t, dict) and t.get("kind") != "todo"
            and not t.get("doneAt")]


def task_evidence(t: dict, dirs: list[str], writers: set[str]) -> bool | None:
    """Whether one `fan` entry is alive by its own evidence (above): True, False, or None when nothing says."""
    tid = str(t.get("id") or "")
    if t.get("kind") == "agent":
        done = agent_finished(dirs, tid)
        return None if done is None else not done
    if tid in writers:
        return True
    return False if any(os.path.exists(os.path.join(d, f"{tid}.output")) for d in dirs) else None


def work_is_over(row: dict, state: dict) -> bool:
    """True when every background task Claude Code counts for a job is proven over, so none is left to end and wake the
    session: the state unchanged for QUEUED_STALE_S (a task that just ended is Claude's to report), nothing queued, only
    shells and subagents, an entry in `fan` for each, and each entry ended by its evidence (`task_evidence`). Also no
    shell running under the worker, since a command may write elsewhere than its output file. Anything unknown is work:
    a session is never stopped on a guess."""
    fl = in_flight(state)
    tasks = int(fl.get("tasks") or 0)
    if not tasks or int(fl.get("queued") or 0) or float((state or {}).get("_age_s") or 0) < QUEUED_STALE_S:
        return False
    listed = open_tasks(state)
    if set(fl.get("kinds") or []) - {"local_bash", "local_agent"} or len(listed) < tasks \
            or any(t.get("kind") not in ("shell", "agent") for t in listed):
        return False
    dirs, pid = row_task_dirs(row, state), row.get("pid")
    if not dirs or not pid or not os.path.isdir(f"/proc/{pid}") or live_task_commands(pid) is not None:
        return False  # no task files, or a worker this host cannot see: nothing proves it
    writers = task_writers(dirs)
    return all(task_evidence(t, dirs, writers) is False for t in listed)


def work_holds(row: dict, state: dict, extra: tuple = ()) -> bool:
    """True when background work keeps a wake from a live Claude session: something in flight (`work_in_flight`) that is
    not only the role's own waiters (`only_waiters`, with a seat's declared ones in `extra`) and is not proven over
    (`work_is_over`)."""
    return work_in_flight(state) and not only_waiters(state, row.get("pid"), extra, row_task_dirs(row, state)) \
        and not work_is_over(row, state)


def in_flight_text(row: dict, state: dict, most: int = 2) -> str:
    """What Claude Code lists in flight for a job, with shoal's own evidence per task, for a page: `1 task(s)
    (local_bash): shell "<command>" 312 min, running`."""
    import time as _time
    fl = in_flight(state)
    n, queued = int(fl.get("tasks") or 0), int(fl.get("queued") or 0)
    kinds = ", ".join(str(k) for k in fl.get("kinds") or [])
    if not n and not queued and not kinds:
        return "nothing now"
    out = f"{n} task(s)" + (f", {queued} queued" if queued else "") + (f" ({kinds})" if kinds else "")
    listed = open_tasks(state)
    if not listed:
        return out + ", none itemised"
    dirs = row_task_dirs(row, state)
    writers = task_writers(dirs)
    said = []
    for t in listed[:most]:
        alive = task_evidence(t, dirs, writers)
        try:
            began = float(t.get("startedAt") or 0) / 1000
        except (TypeError, ValueError):
            began = 0.0
        label = " ".join(str(t.get("label") or "").split())
        said.append(f"{t.get('kind') or 'task'} \"{label[:50]}{'..' if len(label) > 50 else ''}\""
                    + (f" {max(0.0, _time.time() - began) / 60:.0f} min" if began else "")
                    + (", running" if alive else ", ended by its record" if alive is False else ", not verified"))
    return out + ": " + "; ".join(said) + (f"; {len(listed) - most} more" if len(listed) > most else "")


def live_tasks(row: dict, state: dict) -> dict:
    """A Claude job's background tasks that are running, verified (see above): {shells, agents, total, listed (what
    Claude Code itself counts), ended (listed by it, but over by the evidence), verified (the count rests on `fan`)}.
    Without `fan` it is Claude's own count, a stale queued count left out (`work_in_flight`); an artifact watch is never
    counted (`in_flight`)."""
    fl = in_flight(state)
    try:
        listed = int(fl.get("tasks") or 0) + int(fl.get("queued") or 0) if isinstance(fl, dict) else 0
    except (TypeError, ValueError):
        listed = 0
    fan = open_tasks(state)
    if fan and not listed:
        # Claude Code counts nothing in flight (a stopped job keeps the last `fan` it wrote): none runs
        return {"shells": 0, "agents": 0, "total": 0, "listed": 0, "ended": len(fan), "verified": True}
    if not fan:
        n = listed if work_in_flight(state) else 0
        agents = n if isinstance(fl, dict) and any("agent" in str(k) for k in fl.get("kinds") or []) else 0
        return {"shells": n - agents, "agents": agents, "total": n, "listed": listed, "ended": 0, "verified": False}
    dirs = row_task_dirs(row, state)
    writers = task_writers(dirs) if any(t.get("kind") != "agent" for t in fan) else set()
    shells = agents = ended = trusted_s = trusted_a = 0
    for t in fan:
        alive = task_evidence(t, dirs, writers)
        if alive is False:
            ended += 1
        elif t.get("kind") == "agent":
            agents += 1
            trusted_a += alive is None  # no record either way: as Claude lists it
        else:
            shells += 1
            trusted_s += alive is None
    # never more than Claude Code counts, unless proven alive: the entries with no evidence go first
    over = max(0, shells + agents - listed)
    cut_s = min(trusted_s, over)
    cut_a = min(trusted_a, over - cut_s)
    shells, agents, ended = shells - cut_s, agents - cut_a, ended + cut_s + cut_a
    try:
        queued = int(fl.get("queued") or 0) if isinstance(fl, dict) and work_in_flight(state) else 0
    except (TypeError, ValueError):
        queued = 0
    return {"shells": shells + queued, "agents": agents, "total": shells + queued + agents, "listed": listed,
            "ended": ended, "verified": True}


# `claude --bg --resume` right after `claude stop` still finds the session running and forks a copy;
# measured 2026-10-20: forked with the pid gone for 1 s, continued in place 4 s later
RESUME_SETTLE_S = 6.0
# how long a reset watches the old jobs for a respawned worker (2026-10-24: one came back within 2 s of a removal)
RETIRE_VERIFY_S = 20.0
RETIRE_MAX_RESTOPS = 5
COPY_RE = re.compile(r"started a copy as ([0-9a-f]{8})")


# ---- Claude identity -----------------------------------------------------------------------------------------
# A Claude background session has a stable JOB id (8 hex, what `claude attach`, `stop` and `respawn` take) and a
# CONVERSATION id that changes on `/clear` (measured 2026-10-22: job aaeab104 went from conversation aaeab104-f4c9..
# to 31873623-.. and its viewer card refused it as "not listed"). `claude agents` reports the current conversation;
# the job's state.json keeps the original one. Shoal stores whichever id it saw (a spec keeps the launch id, a
# viewer registry the id current when it was saved), so every lookup resolves a stored id against all three.

def claude_original(job: str) -> str:
    """The conversation id a Claude job was started with (its state.json), '' when unknown."""
    if not job or not re.fullmatch(r"[0-9a-f]{6,64}", job) or fake_sessions() is not None:
        return ""
    base = job_base(job)
    try:
        import json as _json
        with open(os.path.join(base, "jobs", job, "state.json")) as fh:
            return str((_json.load(fh) or {}).get("sessionId") or "")
    except (OSError, ValueError):
        return ""


def _same(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))


def claude_find(rows: list, session: str, job: str = "") -> dict | None:
    """The `claude agents` row a stored id names: by an explicit job id first, then the current conversation id, the
    job id (a stored id's first 8 characters) and the job's original conversation id (rows may carry it as
    `originalSessionId`, tests). None when nothing matches: never a guess."""
    if job:
        e = next((e for e in rows if str(e.get("id", "")) == job), None)
        if e is not None:
            return e
    if not session:
        return None
    for e in rows:
        if _same(str(e.get("sessionId", "")), session):
            return e
    for e in rows:
        jid = str(e.get("id", ""))
        if jid and (jid == session or jid == session[:8]):
            return e
    for e in rows:
        orig = str(e.get("originalSessionId") or claude_original(str(e.get("id", ""))))
        if _same(orig, session):
            return e
    return None


def claude_holders(rows: list, session: str, job: str = "") -> list[dict]:
    """Every row holding the conversation a stored id names, a live worker first, then the most recently started. A
    stop+resume of a job whose id is not its conversation's prefix starts a second job on the same conversation, and acting
    on the first match only reaches the stopped one (measured 2026-10-24: the advice resumed b193724a's conversation as job
    4decf3de, the reset stopped b193724a again, and the copy stayed live beside the new session)."""
    e = claude_find(rows, session, job)
    if e is None:
        return []
    conv = str(e.get("sessionId") or session)
    out = [r for r in rows if _same(str(r.get("sessionId", "")), conv)] or [e]
    return sorted(out, key=lambda r: (bool(r.get("pid")), r.get("startedAt") or 0), reverse=True)


def claude_current(session: str, job: str = "") -> str:
    """The conversation id a stored id names now (after any `/clear`), else the stored id itself."""
    try:
        e = claude_find(get("claude")._agents(include_stopped=True), session, job)
    except Exception:  # noqa: BLE001
        e = None
    return str((e or {}).get("sessionId") or session)


def direct_wake_mode(spec) -> str:
    """features.health.direct_wake: how far a direct Claude wake may go. 'idle' (the default): resume a
    session with no worker, and stop then resume a live session idle at its prompt with nothing in
    flight. 'dead': resume a session with no worker only; a live worker is never stopped, so its wake
    waits until it can go. Direct wake is always on: any other value (including the retired relay-era
    'off') reads as 'idle'."""
    h = (getattr(spec, "features", {}) or {}).get("health")
    h = h if isinstance(h, dict) else {}
    m = str(h.get("direct_wake", "idle")).lower()
    return m if m in ("dead", "idle") else "idle"


def restore_session_dir(path: str, anchor: str) -> tuple[str, str]:
    """(sha, why): recreate a session's missing directory `path` as a detached worktree of the git repository `anchor`
    (the shoal's `dir`), at its HEAD, so `claude --resume` can run there again. Claude resumes a session only from its
    recorded directory, and trusts a directory only as a worktree of a trusted repository: an empty one is refused
    (measured 2026-11-21: fts-core had replaced its session's worktree and deleted it, and every wake failed until the
    path came back as a worktree). sha is "" when it was not restored, with the reason in why."""
    if not path or os.path.exists(path):
        return "", "nothing to restore"
    if not anchor or not os.path.isdir(anchor):
        return "", "no shoal dir to restore it from"
    if not os.path.isdir(os.path.dirname(path.rstrip("/"))):
        return "", f"its parent {os.path.dirname(path.rstrip('/'))} is gone too"
    def git(*args):
        return subprocess.run(["git", "-C", anchor, *args], capture_output=True, text=True, timeout=60)
    head = git("rev-parse", "HEAD")
    if head.returncode != 0:
        return "", f"{anchor} is not a git repository"
    git("worktree", "prune")  # a worktree deleted without `git worktree remove` still holds its path
    sha = head.stdout.strip()
    r = git("worktree", "add", "--detach", path, sha)
    if r.returncode != 0:
        return "", f"git worktree add failed: {(r.stderr or r.stdout).strip()[-160:]}"
    return sha[:8], ""


def detached(argv: list[str]) -> list[str]:
    """argv run so that a Claude background daemon it may start outlives the caller's systemd unit.
    Under a systemd service (INVOCATION_ID set, e.g. a health timer), `claude` starts its daemon on
    demand inside the unit's cgroup, and KillMode=control-group kills it when the oneshot ends, with
    every session it spawned (measured 2026-10-12 after a reboot: a session relaunched by the quorum died
    4 s later). `systemd-run --user --scope` gives the call its own scope, which keeps the caller's
    environment, cwd and pipes.
    Under the Herdr app's `exec` (HC_SCOPE set), herdr-core ends every process whose environment carries the exec's
    HC_SCOPE once that exec returns, whatever its session or cgroup (measured 2026-11-10: the Actions dialog's background
    handoff worker, and a child in its own scope, got SIGHUP then SIGTERM; the same child without HC_SCOPE lived), so
    the call drops it first."""
    sr = shutil.which("systemd-run")
    if os.environ.get("INVOCATION_ID") and sr:
        argv = [sr, "--user", "--scope", "--collect", "--quiet", *argv]
    if os.environ.get(EXEC_SCOPE_VAR):
        argv = [shutil.which("env") or "/usr/bin/env", "-u", EXEC_SCOPE_VAR, *argv]
    return argv


EXEC_SCOPE_VAR = config.EXEC_SCOPE_VAR


def spawn_detached(argv: list[str], **kw) -> subprocess.Popen:
    """Popen a long-lived process that must outlive the caller's systemd unit (a watcher the quorum
    re-arms): detached() gives it its own scope, and this waits, up to 5 s, until the child has left the
    unit's cgroup. Without the wait the oneshot can end first and take the child with it (measured
    2026-10-20 in a probe unit: the scoped child died when the unit exited at once, lived when it did not)."""
    import time as _time
    wrapped = detached(argv)
    p = subprocess.Popen(wrapped, start_new_session=True, **kw)
    if not (os.environ.get("INVOCATION_ID") and shutil.which("systemd-run")):  # no scope to wait for
        return p
    try:
        mine = open("/proc/self/cgroup").read().strip()
    except OSError:
        return p
    end = _time.time() + 5
    while _time.time() < end and p.poll() is None:
        try:
            if open(f"/proc/{p.pid}/cgroup").read().strip() != mine:
                break
        except OSError:
            break
        _time.sleep(0.05)
    return p


def parse_bg_id(text: str) -> "re.Match[str] | None":
    """The session id from `claude --bg` output. The CLI colours its output when the
    environment forces colour (FORCE_COLOR), so escape codes are stripped first: without
    that, a live session was reported as a failed launch and never recorded in the spec."""
    m = re.search(r"backgrounded\s+[·.]\s*([0-9a-f]+)", ANSI_RE.sub("", text))
    return m if m else None


def claude_base(account: str = "") -> str:
    """A Claude account's state directory (the default account's unless one is named)."""
    return accounts.home("claude", account)


def claude_bases() -> list[str]:
    """Every Claude account's state directory on this host, the default first (one when none is declared)."""
    return [h for _, h in accounts.homes("claude")]


def job_base(job: str) -> str:
    """The state directory of the Claude account that holds a job (its `jobs/<job>/`), else the default's."""
    return claude_base(accounts.job_account("claude", job))


def claude_env(account: str = "") -> dict:
    """The environment a `claude` call for an account runs with (exactly `_ENV` when no account is declared)."""
    return _ENV if not accounts.several("claude") else accounts.env("claude", account)


def claude_configured_mcp(account: str = "") -> dict[str, dict]:
    """The MCP servers in the account's client configuration, by name; {} when it cannot be read."""
    import json as _json
    cfg = claude_env(account).get("CLAUDE_CONFIG_DIR") if account else ""
    try:
        with open(os.path.join(cfg, ".claude.json") if cfg else os.path.expanduser("~/.claude.json")) as fh:
            got = _json.load(fh).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return {str(n): d for n, d in got.items() if isinstance(d, dict)} if isinstance(got, dict) else {}


def claude_mcp_flags(name: str, account: str = "", extra: tuple[str, ...] | list[str] = ()) -> list[str]:
    """The launch options that leave a new Claude session only the MCP servers its host lists for it (`config.claude_mcp`);
    [] when nothing is listed. A background session announces every server's tools and instructions again at each resume,
    10k to 14k tokens a wake, and roles called one in 0.7% of their tool calls (measured 2026-12-17, shoal#372).

    An allowlist in `--settings` and not `--strict-mcp-config`: that one needs each server's definition, secrets included, and
    cannot name a claude.ai connector. The job records the options, so every wake has them (measured over two wakes). Two
    servers are the client's own and pass any allowlist: the artifacts one takes a denial, the browser one `--no-chrome`.
    `extra`: what the role added for itself (mcp_servers.py)."""
    import json as _json
    want = config.claude_mcp(name, extra)
    if want is None:
        return []
    urls = [x for x in want if "://" in x]
    names = [x for x in want if "://" not in x]
    if urls:  # with one URL in the list, the client admits a remote server by URL only
        known = claude_configured_mcp(account)
        for n in names:
            u = known.get(n, {}).get("url")
            if u and u not in urls:
                urls.append(str(u))
    rules: dict = {"allowedMcpServers": [{"serverName": n} for n in names if n not in CLAUDE_OWN_MCP]
                   + [{"serverUrl": u} for u in urls]}
    if "claude-artifacts" not in names:
        rules["deniedMcpServers"] = [{"serverName": "claude-artifacts"}]
    return ["--settings", _json.dumps(rules)] + ([] if "claude-in-chrome" in names else ["--no-chrome"])


CLAUDE_OWN_MCP = ("claude-artifacts", "claude-in-chrome")


def view_env(provider: str, account: str) -> dict:
    """The variables a viewer (an attach or resume client) adds for an account: its overlay, and for the default
    account of a provider that has others, None for each variable another account sets (the viewer unsets it, so a
    card opened from inside a second account's session still attaches to the default's). {} when none is declared."""
    if not accounts.several(provider):
        return {}
    if account:
        return dict((accounts.declared().get(account) or {}).get("env") or {})
    import pwd
    default_home = pwd.getpwuid(os.getuid()).pw_dir
    out = {}
    for a in accounts.of(provider)[1:]:
        for k in (accounts.declared()[a].get("env") or {}):
            out[k] = default_home if k == "HOME" else None
    return out


def id_account(key: str) -> str:
    """The account of a job or conversation id a caller holds: its job folder (the id's first 8 characters), else the
    row the listing finds for it (a conversation id after a `/clear`); "" (the default) when nothing is declared or
    nothing matches."""
    if not key or not accounts.several("claude"):
        return ""
    a = accounts.find_job("claude", key[:8])
    if a is not None:
        return a
    try:
        return row_account(claude_find(claude_agents(include_stopped=True), key))
    except Exception:  # noqa: BLE001 - the default, as before accounts
        return ""


def claude_untrusted(account: str, path: str) -> str:
    """Why a new Claude session on `account` would not start in `path`, "" when it would or it cannot be told. Claude asks
    once per account whether to trust a workspace and keeps the answer in that account's own state (`.claude.json`: in
    its config directory when one is set, else the home directory), and `claude --bg` refuses an untrusted one (measured
    2026-11-15: a role handed to a new account failed "Workspace not trusted" after its old session had stopped), so a
    handoff checks before it stops anything. A trusted parent directory covers its subdirectories. Checked where several
    Claude accounts are declared, the case where an account can be new to a folder its role has used for months."""
    import json as _json
    if not path or fake_sessions() is not None or not accounts.several("claude"):
        return ""
    var = accounts.HOME_VARS["claude"][0]
    cfg = claude_env(account).get(var)
    state = os.path.join(cfg, ".claude.json") if cfg else os.path.expanduser("~/.claude.json")
    try:
        projects = (_json.load(open(state)) or {}).get("projects") or {}
    except (OSError, ValueError, AttributeError):
        return ""
    p = os.path.abspath(os.path.expanduser(path))
    while True:
        if (projects.get(p) or {}).get("hasTrustDialogAccepted"):
            return ""
        up = os.path.dirname(p)
        if up == p:
            break
        p = up
    who = accounts.name("claude", account)
    sel = f"{var}={cfg} " if cfg else ""
    return (f"the {who} account has not trusted {path} (Claude asks once per account and refuses a background session "
            f"in an untrusted folder): run `{sel}claude` in {path} once and accept, then hand off again")


def row_account(row: dict | None, job: str = "") -> str:
    """The account a listed row (or, failing that, a job id) belongs to."""
    if row and row.get(accounts.ROW_KEY):
        return str(row[accounts.ROW_KEY])
    return accounts.job_account("claude", str((row or {}).get("id") or job))


# One listing per kind for the length of a read model's pass (`agents_memo`): a status computation asked `claude agents`
# 26 to 28 times, once per transcript lookup and context read, at about 0.46 s each, so the UI feeder took 18 s a pass and
# the status every card shows was rebuilt only every 38 s (measured 2026-11-24). None outside a pass: a wake or a restart
# reads the live listing every time.
_AGENTS_MEMO: dict | None = None


@contextlib.contextmanager
def agents_memo(seed: dict | None = None):
    """Inside it, `claude_agents` lists each kind (`include_stopped`, `which`) once and hands back that listing again.
    For a read model that describes one moment (a status pass, a card's check), never for code that acts and re-reads.
    `seed`: listings already taken ({(include_stopped, which): rows}). A nested call shares the outer pass's memo."""
    global _AGENTS_MEMO
    outer = _AGENTS_MEMO
    if outer is None:
        _AGENTS_MEMO = dict(seed or {})
    try:
        yield
    finally:
        _AGENTS_MEMO = outer


def memo_rows(key: tuple) -> list | None:
    """The listing a pass already took for `key`, or None (no pass, or not listed yet)."""
    m = _AGENTS_MEMO
    return None if m is None or key not in m else list(m[key])


def memo_keep(key: tuple, rows: list) -> None:
    """Keep a listing taken another way (`ui_status.claude_rows`) for the rest of the pass; outside one, nothing."""
    if _AGENTS_MEMO is not None and rows:
        _AGENTS_MEMO[key] = list(rows)


def claude_agents(include_stopped: bool = False, timeout: int = 30, which: str | None = None) -> list:
    """`claude agents --json [--all]` across every Claude account on this host (or the one named by `which`), each row of
    a declared account labeled with it (`accounts.ROW_KEY`). Job and conversation ids are unique across accounts, so
    the rows simply concatenate. [] for an account whose listing fails. Inside `agents_memo`, listed once per kind."""
    import json as _json
    fake = fake_sessions()
    if fake is not None:
        return list(fake.get("claude") or [])
    key = (bool(include_stopped), which)
    kept = memo_rows(key)
    if kept is not None:
        return kept
    args = ["agents", "--json"] + (["--all"] if include_stopped else [])
    out = []
    for a in (accounts.of("claude") if which is None else [which]):
        # resolved at each call, no wait (a status pass must not stall): a missing CLI raises HarnessMissing, plainly
        r = run_harness("claude", args, wait_s=0, capture_output=True, text=True, timeout=timeout, env=claude_env(a))
        try:
            rows = _json.loads(r.stdout) if r.returncode == 0 else []
        except Exception:
            rows = []
        for e in rows if isinstance(rows, list) else []:
            if a and isinstance(e, dict):
                e[accounts.ROW_KEY] = a
            out.append(e)
    memo_keep(key, out)
    return out


def _state_of(job: str) -> dict:
    """A Claude job's own record (~/.claude/jobs/<job>/state.json, in whichever account holds it), {} when unreadable."""
    if not job or not re.fullmatch(r"[0-9a-f]{6,64}", job):
        return {}
    try:
        import json as _json
        d = _json.load(open(os.path.join(job_base(job), "jobs", job, "state.json")))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def tombstone_dir(job: str) -> str:
    """Where a pruned job's record is kept: ~/.claude/archived_sessions/jobs/<job>/ (the host's convention for jobs
    removed by hand), so its name stays resolvable after `claude rm`. In the account that holds (or held) the job."""
    for b in claude_bases()[1:]:
        if os.path.isdir(os.path.join(b, "archived_sessions", "jobs", job)):
            return os.path.join(b, "archived_sessions", "jobs", job)
    return os.path.join(job_base(job), "archived_sessions", "jobs", job)


def tombstone(job: str, row: dict | None = None) -> str:
    """Write the tombstone of a Claude job before it is removed: copies of state.json and timeline.jsonl (never tmp/,
    which is what the removal frees) and an ARCHIVE_INFO.txt naming the job, its conversation and transcript. Raises
    when it cannot be written: no tombstone, no removal."""
    import glob
    base = claude_base(row_account(row, job))
    src = os.path.join(base, "jobs", job)
    dst = os.path.join(base, "archived_sessions", "jobs", job)
    os.makedirs(dst, exist_ok=True)
    for f in ("state.json", "timeline.jsonl"):
        if os.path.isfile(os.path.join(src, f)):
            shutil.copy2(os.path.join(src, f), os.path.join(dst, f))
    st = _state_of(job)
    row = row or {}
    conv = str(row.get("sessionId") or st.get("sessionId") or "")
    orig = str(st.get("sessionId") or "")
    hits = glob.glob(os.path.join(base, "projects", "*", f"{conv}.jsonl")) if conv else []
    lines = [f"name: {row.get('name') or st.get('name') or ''}", f"job_id: {job}", f"session_id: {conv}"]
    if orig and orig != conv:
        lines.append(f"original_session_id: {orig}")
    lines += [f"state_at_archive: {row.get('state') or st.get('state') or ''}",
              f"cwd: {row.get('cwd') or st.get('cwd') or ''}",
              f"archived_at: {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}",
              f"transcript: {hits[0] if hits else '(not found)'}",
              "archived_by: shoal prune-incarnations", "",
              "This directory holds the job record that 'claude rm' deleted (state.json and timeline.jsonl;",
              "the job's tmp/ was not kept). The conversation transcript listed above was left in place:",
              "it is the readable history and it keeps the session resumable with",
              f"  claude --resume {conv}", ""]
    with open(os.path.join(dst, "ARCHIVE_INFO.txt"), "w") as fh:
        fh.write("\n".join(lines))
    return dst


class ClaudeBackend(Backend):
    """Native `claude` binary. Launched headless via `claude --bg`.

    create() runs `claude --bg -n <name> [--model m] '<brief>'` with
    cwd=repo_dir and returns the background id (`claude agents` /
    `attach` / `logs` / `stop` / `rm` take it). No operator terminal needed:
    start/restart launch every ecosystem by default. status() reads
    `claude agents --json`; messages() tails `claude logs` (best-effort).
    send() stays unsupported on purpose: --resume against a RUNNING bg
    session forks a copy instead of injecting (verified 2026-09-19), so
    headless sends would silently fork consumers. Coordinator→consumer
    traffic travels ONLY in the queue file — that is the channel, and the
    reason sends are refused rather than approximated. The health quorum's
    Claude wake adapter is therefore not a send: it is a wake-request file the
    role's own ledger-watch delivers, else a direct wake that resumes the
    session (`wake` and `deliver` below; architecture doc §7).

    An instance is bound to an account (`accounts`; "" is the default): `create` starts the new job there. Every call
    on an existing job runs in the account that holds it, found from its listed row or its job folder, so a session is
    reached whichever account the caller was made for.
    """
    ecosystem = "claude"
    supports_accounts = True
    mcp_extra: tuple[str, ...] = ()  # servers the role added to its host's list (mcp_servers.py); the launcher sets it
    hooks: dict | None = None  # a role's session hooks (request_nudge.py); the launcher sets them

    def __init__(self, account: str = ""):
        self.account = account

    def sessions(self) -> list[dict]:
        return [{"session": str(e["sessionId"]), "job": str(e.get("id") or ""),
                 "label": str(e.get("name") or e["sessionId"][:8])[:40],
                 "state": e.get("state") or e.get("kind"), "cwd": e.get("cwd"),
                 **({"account": e[accounts.ROW_KEY]} if e.get(accounts.ROW_KEY) else {})}
                for e in self._agents() if e.get("sessionId") and e.get("pid")]

    def wake(self, spec, role, text: str, condition: str = "", dry_run: bool = False) -> str:
        """Claude: a headless send would fork the session, so a wake goes through the role's own
        ledger-watch (a wake-request file it delivers by exiting, or directly when detached) while that
        watcher is alive, else directly from here (`deliver`)."""
        import json as _json
        import os as _os
        from health import iso, state_dir, wake_path, watcher_alive
        alive, _ = watcher_alive(spec.sid, role.slug)
        if alive:
            if not dry_run:
                _os.makedirs(state_dir(spec.sid), exist_ok=True)
                with open(wake_path(spec.sid, role.slug), "a") as fh:
                    fh.write(_json.dumps({"ts": iso(), "condition": condition, "text": text}) + "\n")
            return "wake-file" + (" (dry-run)" if dry_run else "")
        import offline_return
        if condition in offline_return.TOGGLE_CONDITIONS and not dry_run:
            with offline_return.resume_slot():  # an offline toggle wakes several at once: a few resumes at a time
                return self.deliver(spec, role, role.session, text, dry_run)
        return self.deliver(spec, role, role.session, text, dry_run)

    def deliver(self, spec, role, session: str, text: str, dry_run: bool = False, through_question: bool = False,
                confirm=None) -> str:
        """Deliver one wake to a Claude session with no turn but the target's own, where it allows that
        (features.health.direct_wake; architecture doc §7). Returns the channel:
        - `resume`: the session has no worker (retired idle at its prompt, reaped, stopped), so
          `claude --bg --resume <session> <text>` continues it under the same id with the text as its
          prompt (verified 2026-10-20: same id, saved options, prompt cache mostly kept);
        - `stop+resume` (mode `idle`): a live worker idle at its prompt with nothing in flight is
          stopped and resumed the same way (an artifact watch is not work in flight, and neither its own waiters nor tasks
          proven over hold the wake: `work_holds`);
        - `deferred (...)`: busy, at a question, work in flight, or a live worker under mode `dead`; the
          caller retries later (a session with work in flight wakes itself when that work ends);
          `through_question` (an operator's explicit handoff choice) stops and resumes a session at a question
          instead, which drops the question. So does a watcher delivering the maintainer's answer, which also passes
          `confirm`: called just before the stop, it returns why not to ('' to go on), and the wake is deferred;
        - `FAILED ...`: the resume did not take (after a stop too); the caller retries.
        A turn stopped at a question is resumed with QUESTION_CLOSED_NOTE first, by a retry as well: the note goes on
        whenever the session's transcript ends at a question nobody answered, or its row still says it waits at one
        (health.claude_question_id). Nothing here needs the question's id: a background session's open question is not
        in its transcript (measured 2026-12-06), and the stop (by job id) and the resume (by conversation id, with the
        answer as the prompt) work the same without it."""
        import time as _time
        from health import claude_job_state, claude_liveness, claude_prompt_open, claude_question_id
        mode = direct_wake_mode(spec)
        row = self._row(session, include_stopped=True) if session else None
        full = str((row or {}).get("sessionId") or session)
        why = ""
        if row is None:
            why = "session not listed"
        elif not row.get("pid"):
            text = (QUESTION_CLOSED_NOTE if claude_question_id(row, full) else "") + RESUMED_NOTE + text
            return self._resume(row, full, text, dry_run, anchor=getattr(spec, "dir", ""))
        else:
            live = claude_liveness(row)
            state = claude_job_state(row)
            extra = tuple(getattr(role, "waiters", ()) or ())  # a standalone seat's declared waiters (handover._pseudo)
            busy_fl = work_in_flight(state)
            open_q = live != "busy" and claude_prompt_open(row, full)
            if live == "busy":
                why = "mid-turn"
            elif open_q and not through_question:
                why = "at a question"
            elif work_holds(row, state, extra):
                why = WORK_HOLD
            elif mode != "idle" and not through_question:
                why = "live worker (direct_wake dead)"
            else:
                if open_q and confirm and (why := confirm()):
                    return f"deferred (at a question: {why})"
                if dry_run or fake_sessions() is not None:
                    return "stop+resume" + (" (dry-run)" if dry_run else " (fake)")
                if busy_fl:  # its own job or CI waiters (they stop with the worker, the jobs and the watcher go on), or tasks
                    # proven over
                    pid, dirs = row.get("pid"), row_task_dirs(row, state)
                    own = only_waiters(state, pid, dirs=dirs)
                    if extra and not own and only_waiters(state, pid, extra, dirs):
                        text = SEAT_WAITERS_NOTE.format(waiters=", ".join(extra)) + text
                    else:
                        text = (WAITERS_STOPPED_NOTE if own else WORK_OVER_NOTE) + text
                if open_q:
                    text = QUESTION_CLOSED_NOTE + text
                self.stop(str(row.get("id") or full[:8]))
                for _ in range(40):
                    r2 = self._row(full, include_stopped=True) or {}
                    if not r2.get("pid"):
                        break
                    _time.sleep(0.5)
                _time.sleep(RESUME_SETTLE_S)
                ch = self._resume(row, full, text, dry_run, anchor=getattr(spec, "dir", ""))
                # a failure after the stop reads as one: "stop+FAILED ..." counted as delivered, and lost the wake
                return "FAILED after stop" + ch[len("FAILED"):] if ch.startswith("FAILED") else "stop+" + ch
        return f"deferred ({why})"

    def _resume(self, row: dict, session: str, text: str, dry_run: bool = False, anchor: str = "") -> str:
        if dry_run or fake_sessions() is not None:
            return "resume" + (" (dry-run)" if dry_run else " (fake)")
        b = tool_which("claude") or "claude"
        cwd = row.get("cwd") or None
        restored = ""
        if cwd and not os.path.isdir(cwd):
            # Claude refuses to resume a session away from its recorded directory, so bring the directory back
            sha, why = restore_session_dir(cwd, anchor)
            if not sha:
                return f"FAILED (session directory {cwd} is missing and was not restored: {why})"
            text = RESTORED_DIR_NOTE.format(path=cwd, anchor=anchor, sha=sha) + text
            restored = f" (restored missing directory {cwd} as a detached worktree of {anchor} at {sha})"
        env = claude_env(row_account(row))
        claude_daemon.ensure(row_account(row))
        try:  # resolved at this launch, waiting out an update that has the binary missing (harness_exe)
            r = run_harness("claude", ["--bg", "--resume", session, text], wrap=detached, capture_output=True, text=True,
                            timeout=120, cwd=cwd, env=env)
        except OSError as exc:
            return f"FAILED ({exc}){restored}"
        out = ANSI_RE.sub("", r.stdout + r.stderr)
        m = COPY_RE.search(out)
        if m:
            # the session was still running: a copy would act as the role beside it, so it goes at once
            self.stop(m.group(1))
            subprocess.run([b, "rm", m.group(1)], capture_output=True, text=True, timeout=30, env=env)
            return f"FAILED (session still running; copy {m.group(1)} stopped and removed)"
        if r.returncode != 0:
            return f"FAILED rc={r.returncode}: {out.strip().splitlines()[-1][:120] if out.strip() else ''}{restored}"
        return "resume" + restored

    def reset(self, session: str, prompt: str, label: str = "", cwd: str = "", dry_run: bool = False) -> dict:
        """Claude: a new job on the prompt, with the old job's saved options (name, model, effort from its state.json),
        in its directory; then `claude stop` on the old job. Not `/clear`: a background job cleared and later stopped
        splits into its original conversation and a separate job for the cleared one, and the two block each other
        (measured 2026-10-22)."""
        import json as _json
        rows = self._agents(include_stopped=True)
        holders = claude_holders(rows, session)
        e = holders[0] if holders else {}
        jobs = [str(h.get("id")) for h in holders if h.get("id")]
        flags = []
        for j in jobs:  # the saved options of whichever copy has them (a long-lived job may carry none)
            try:
                flags = list((_json.load(open(os.path.join(job_base(j), "jobs", j, "state.json"))) or {}).get("respawnFlags") or [])
            except (OSError, ValueError):
                flags = []
            if flags:
                break
        opt = {flags[i]: flags[i + 1] for i in range(len(flags) - 1) if str(flags[i]).startswith("-")}
        name = label or opt.get("-n") or str(e.get("name") or "") or "session"
        where = cwd or str(e.get("cwd") or "") or os.getcwd()
        old = ", ".join(jobs) or session[:8]
        if dry_run:
            return {"session": "", "job": "", "did": f"would start a new job {name!r} in {where} "
                                                      f"(model {opt.get('--model', 'default')}) and stop {old}"}
        if fake_sessions() is not None:  # tests: no real launch
            return {"session": "fe5e7000-0000", "job": "fe5e7000", "did": f"fake new job fe5e7000 ({name}); stopped {old or '-'}"}
        # the new job stays in the old one's account (a reset is not a move between accounts)
        acct = row_account(e) if e else self.account
        new = ClaudeBackend(acct).create(name, where, brief=prompt, name=name, model=opt.get("--model", ""),
                                         effort=opt.get("--effort", ""))
        live = self.retire(jobs)
        did = f"new job {new[:8]} ({name}); stopped {old or '-'}"
        return {"session": new, "job": new[:8], "did": did + (f"; STILL LIVE: {', '.join(live)}" if live else ""),
                "still_live": live}

    def adopt(self, session: str, label: str, since: str, dry_run: bool = False) -> dict:
        import calendar
        import time as _time
        rows = self._agents(include_stopped=True)
        old = [str(h.get("id")) for h in claude_holders(rows, session) if h.get("id")]
        start = calendar.timegm(_time.strptime(since, "%Y-%m-%dT%H:%M:%SZ"))

        def created(r) -> float:  # the job's own record: the listing's startedAt moves when a stopped job is resumed
            m = re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", str(_state_of(str(r.get("id"))).get("createdAt") or ""))
            return (calendar.timegm(_time.strptime(m.group(), "%Y-%m-%dT%H:%M:%S")) if m
                    else float(r.get("startedAt") or 0) / 1000)
        new = sorted((r for r in rows if r.get("id") and r.get("name") == label and str(r["id"]) not in old
                      and created(r) >= start), key=lambda r: (bool(r.get("pid")), created(r)))
        if not new:
            return {}
        job = str(new[-1]["id"])
        did = f"job {job} ({label}), launched by a handover that was cut short; stopped {', '.join(old) or '-'}"
        if dry_run:
            return {"session": "", "job": "", "did": f"would take over {did}"}
        live = self.retire(old) if fake_sessions() is None else []
        return {"session": str(new[-1].get("sessionId") or job), "job": job,
                "did": f"took over {did}" + (f"; STILL LIVE: {', '.join(live)}" if live else ""), "still_live": live}

    def retire(self, jobs: list[str], verify_s: float = RETIRE_VERIFY_S) -> list[str]:
        """Stop every job and verify that none comes back: the background service can respawn a stopped job's worker
        when another job on its conversation is removed (measured 2026-10-24: `claude rm` of the copy above restarted
        b193724a, and a later stop did not hold). A job seen live again is stopped once more; returns those still live.
        A reset never runs `claude rm`: a stopped job is retired, and removing one is what woke the other. Removal is
        `prune` only, and only for a job no live or protected job shares a conversation with; `prune` runs this check
        again on every job sharing the removed one's conversation."""
        import time as _time
        for j in jobs:
            self.stop(j)
        # each time a job comes back it is stopped again, and the window runs on from then: one re-stop was not enough
        # (measured 2026-11-18: a role's own background CI waiters re-invoked it, a spare worker claimed the job at once,
        # and the handoff ended FAILED with the session live). RETIRE_MAX_RESTOPS bounds it
        restops = 0
        deadline = _time.time() + verify_s
        while jobs and _time.time() < deadline:
            _time.sleep(2)
            harness_exe("claude")  # the listing that verifies the stop: an update may have the CLI missing a moment
            rows = {str(r.get("id")): r for r in self._agents(include_stopped=True)}
            back = [j for j in jobs if (rows.get(j) or {}).get("pid")]
            if back and restops < RETIRE_MAX_RESTOPS:
                for j in back:
                    self.stop(j)
                restops += 1
                deadline = max(deadline, _time.time() + verify_s / 2)
        harness_exe("claude")
        rows = {str(r.get("id")): r for r in self._agents(include_stopped=True)}
        return [j for j in jobs if (rows.get(j) or {}).get("pid")]

    def prune(self, session: str, job: str = "", mode: str = "purge", dry_run: bool = False) -> str:
        """Claude has no archive, so either mode purges: a tombstone of the job's record first (`tombstone`), then
        `claude rm <job>`, which deletes ~/.claude/jobs/<job>/ (its tmp/ can hold gigabytes) and never the transcript
        under ~/.claude/projects/ (Claude Code expires that itself; `context-report` reads it). A job with a worker is
        refused. Then every other job on the same conversation goes through the `retire` re-stop check, because a
        removal has respawned a stopped job sharing its conversation (2026-10-24)."""
        rows = self._agents(include_stopped=True)
        row = claude_find(rows, session, job) or {}
        jid = str(row.get("id") or job or session[:8])
        if not re.fullmatch(r"[0-9a-f]{6,64}", jid):
            raise RuntimeError(f"not a Claude job id: {jid!r}")
        conv = str(row.get("sessionId") or session)
        orig = str(row.get("originalSessionId") or claude_original(jid) or _state_of(jid).get("sessionId") or "")
        sibs = [str(r.get("id")) for r in rows if str(r.get("id") or "") not in ("", jid) and (
            _same(str(r.get("sessionId", "")), conv) or (orig and _same(str(r.get("sessionId", "")), orig))
            or (orig and _same(str(r.get("originalSessionId") or _state_of(str(r.get("id")))
                                   .get("sessionId") or ""), orig)))]
        if not row and not os.path.isdir(os.path.join(job_base(jid), "jobs", jid)):
            # already gone (a retry after `claude rm` ran by hand): a removal that has nothing left to remove succeeds,
            # so the caller can forget the entry (measured 2026-11-11: a retried remove-session refused on "No job
            # matching" and left the entry saved)
            return f"no Claude job {jid} is left: already removed"
        if dry_run:
            return f"would tombstone and `claude rm` {jid}" + (f", then re-stop {', '.join(sibs)}" if sibs else "")
        if row.get("pid"):
            raise RuntimeError(f"job {jid} has a live worker (pid {row.get('pid')})")
        stone = tombstone(jid, row)
        b = tool_which("claude") or "claude"
        r = subprocess.run([b, "rm", jid], capture_output=True, text=True, timeout=60, env=claude_env(row_account(row, jid)))
        if r.returncode != 0:
            out = ANSI_RE.sub("", r.stdout + r.stderr).strip()
            lines = out.splitlines()
            # Claude keeps a job whose worktree is still there and says where first: name that line, not the last
            why = next((x for x in lines if "worktree" in x), lines[-1] if lines else "")
            raise RuntimeError(f"claude rm {jid} rc={r.returncode}: {why.strip()[:200]}")
        did = f"purged job {jid} (tombstone {stone})"
        if sibs:
            try:
                verify = float(config.env("PRUNE_VERIFY_S") or RETIRE_VERIFY_S)
            except ValueError:
                verify = RETIRE_VERIFY_S
            live = self.retire(sibs, verify_s=verify)
            did += f"; re-stopped {', '.join(sibs)}" + (f"; STILL LIVE: {', '.join(live)}" if live else "")
        return did

    def create(self, title: str, repo_dir: str, dry_run: bool = False,
               brief: str = "", name: str = "", model: str = "",
               effort: str = "") -> str:
        if dry_run:
            return "cc_DRYRUN_" + re.sub(r"\W+", "_", title)
        if not brief:
            raise UnsupportedError("claude create needs the role brief text")
        argv = ["--bg", "-n", name or title]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        argv += request_nudge.add_to_flags(claude_mcp_flags(name or title, self.account, self.mcp_extra), self.hooks)
        # The job records its launch options and every later wake reuses them, so the window is set here only: a resume
        # that names an option starts a copy of the session instead (measured 2026-12-15).
        k = config.claude_compact_k()
        compact = ["--autocompact", str(k * 1000)] if k else []
        claude_daemon.ensure(self.account)

        def launch(opts: list[str]) -> subprocess.CompletedProcess:
            return run_harness("claude", [*argv, *opts, brief], wrap=detached, capture_output=True, text=True, timeout=120,
                               cwd=repo_dir, env=claude_env(self.account))
        try:  # resolved at this launch, waiting out an update that has the binary missing (harness_exe)
            r = launch(compact)
            if compact and r.returncode != 0 and re.search(r"unknown option\W+--autocompact", r.stdout + r.stderr):
                r = launch([])  # a client older than the option
        except OSError as exc:
            raise RuntimeError(f"claude --bg failed for {title!r}: {exc}") from exc
        m = parse_bg_id(r.stdout + r.stderr)
        if not m:
            raise RuntimeError(f"claude --bg failed for {title!r}: "
                               f"{(r.stdout + r.stderr).strip()[-500:]}")
        return m.group(1)

    def send(self, session_id: str, repo_dir: str, prompt: str,
             dry_run: bool = False) -> None:
        raise UnsupportedError(
            "no headless send into a live claude session: --resume forks a "
            "copy when the session is running, so sends would fork consumers. "
            "Coordinator-to-consumer traffic goes in the queue file ONLY.")

    def _agents(self, include_stopped: bool = False) -> list:
        """Every account's sessions (`claude_agents`): a stored id is found whichever account it lives in."""
        return claude_agents(include_stopped)

    def _row(self, session_id: str, include_stopped: bool = False) -> dict | None:
        return claude_find(self._agents(include_stopped), session_id)

    def session_dead(self, session_id: str) -> bool | None:
        """True when the session is listed but has no worker process. Plain `claude agents --json`
        omits such a session entirely, so its absence there reads as "unknown", not "dead";
        `--all` lists it with no `pid` (measured 2026-10-08: after a failed background-service
        self-respawn every worker was reaped and listed `state: stopped` with no pid; `claude stop`
        leaves `state: done` with no pid). None when the session is not listed at all."""
        e = self._row(session_id, include_stopped=True)
        return None if e is None else not e.get("pid")

    def respawn(self, session_id: str, dry_run: bool = False) -> str:
        """`claude respawn <id>`: a new worker on the same conversation (verified 2026-10-08 on a
        stopped session: pid back, conversation kept). The session idles at its prompt until
        woken, so the caller still delivers a wake."""
        if dry_run:
            return "dry-run"
        if fake_sessions() is not None:
            return "fake"
        e = self._row(session_id, include_stopped=True) or {}
        acct = row_account(e) if e else id_account(session_id)
        claude_daemon.ensure(acct)
        try:
            r = run_harness("claude", ["respawn", str(e.get("id") or session_id[:8])], wrap=detached, capture_output=True,
                            text=True, timeout=120, env=claude_env(acct))
        except OSError as exc:
            return f"FAILED ({exc})"
        out = ANSI_RE.sub("", r.stdout + r.stderr).strip().splitlines()
        return (out[-1] if out else "respawned") if r.returncode == 0 else f"FAILED rc={r.returncode}: {out[-1] if out else ''}"

    def messages(self, session_id: str, repo_dir: str, limit: int = 20,
                 role: str = "") -> str:
        b = tool_which("claude") or "claude"
        r = subprocess.run([b, "logs", session_id], capture_output=True,
                           text=True, timeout=30, env=claude_env(id_account(session_id)))
        out = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", r.stdout)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        return "\n".join(lines[-max(limit, 1) * 4:])

    def status(self, session_id: str, repo_dir: str) -> str:
        e = claude_find(self._agents(), session_id)
        if e is not None:
            return f"{e.get('name', '?')} state:{e.get('state', '?')}"
        return "not-listed (retired or unknown id)"

    def view_argv(self, session_id: str, model: str = "", effort: str = "") -> tuple[list[str], dict[str, str]]:
        """`claude attach <id>`: the live background session in this terminal, ownership unchanged.
        Detaching (or closing the terminal) leaves the session running. Attach is exclusive: a second
        attach fails while another terminal holds it. Recaps are switched off for the client: Claude
        Code may write an `away_summary` (a model call) when a client returns to a session with
        unseen activity (measured once on a testbed lane, 2026-10-08; not reproducible on demand),
        and a viewer should cost nothing."""
        # `claude attach` matches the job id (8 hex), not the session UUID a spec may record (restart
        # adopts the sidecar's full id): measured 2026-10-12, "No job matching '<uuid>'"
        e = self._row(session_id, include_stopped=True) or {}
        if e.get("kind") == "interactive":
            raise UnsupportedError(f"claude session {session_id} runs interactively in pid {e.get('pid')}: "
                                   "`claude attach` opens background sessions only")
        job = str(e.get("id") or session_id.split("-", 1)[0][:8])
        return [tool_which("claude") or "claude", "attach", job], {"CLAUDE_CODE_ENABLE_AWAY_SUMMARY": "0",
                                                                   **view_env("claude", row_account(e, job))}

    @staticmethod
    def launch_command(brief_file: str) -> str:
        b = tool_which("claude") or "claude"
        return f'{b} "$(cat {brief_file})"'

    @staticmethod
    def stop(session_id: str) -> str:
        r = run_harness("claude", ["stop", session_id], capture_output=True, text=True, timeout=30,
                        env=claude_env(id_account(session_id)))
        return (r.stdout + r.stderr).strip()[-200:]

    def quota_paused(self, session_id: str, repo_dir: str = "") -> str:
        """Terminal-log limit signature (zero model cost). Verified 2026-09-21:
        'reached your Fable limit' present while quota-dead, absent after the
        opus switch on the same session."""
        b = tool_which("claude")
        if not b:
            return ""
        try:
            r = subprocess.run([b, "logs", session_id], capture_output=True,
                               text=True, timeout=60, env=claude_env(id_account(session_id)))
        except Exception:
            return ""
        tail = r.stdout[-6000:]
        if not re.search(r"reached your .{0,30} limit|used \d+% of your .{0,30} limit",
                         tail, flags=re.I):
            return ""
        m = re.search(r"resets? ([^.\n|]{0,40})", r.stdout, flags=re.I)
        reset = m.group(1).strip() if m else "reset time unknown"
        return reset.split("\x1b")[0].strip() or "reset time unknown"

    @staticmethod
    def probe_sockets() -> str:
        import glob
        uid = os.getuid()
        socks = glob.glob(f"/run/user/{uid}/cc-socks/*")
        return f"{len(socks)} socket(s) in /run/user/{uid}/cc-socks/"

    @staticmethod
    def probe_turn(model: str = "claude-haiku-5-5") -> str:
        b = tool_which("claude") or "claude"
        r = subprocess.run(
            [b, "-p", "Reply with exactly: SHOAL-PROBE-OK (connectivity probe, "
                      "no action)", "--model", model, "--output-format", "text"],
            capture_output=True, text=True, timeout=300, env=_ENV)
        return (r.stdout + r.stderr).strip()[-200:]


class _ExecBackend(Backend):
    """Shared base for exec-per-wake harnesses (Muse, Codex, Google Antigravity): one CLI process per turn
    against a durable session id, with shoal running the persistent `ledger-watch --wake exec:<id>` watcher."""
    supports_accounts = False

    def __init__(self, account: str = ""):
        self.account = account

    def _harness(self):
        import exec_harness
        return exec_harness.module_for(self.ecosystem)

    def sessions(self) -> list[dict]:
        import ui_sessions
        return ui_sessions.stored_sessions(self.ecosystem)

    def send(self, session_id: str, repo_dir: str, prompt: str,
             dry_run: bool = False, model: str = "", effort: str = "") -> None:
        self._harness().start_run(session_id, repo_dir, prompt, model=model, effort=effort, dry_run=dry_run)

    def messages(self, session_id: str, repo_dir: str, limit: int = 20, role: str = "") -> str:
        return self._harness().messages(session_id, limit)

    def status(self, session_id: str, repo_dir: str) -> str:
        return self._harness().status_line(session_id)

    def wake(self, spec, role, text: str, condition: str = "", dry_run: bool = False) -> str:
        """A wake goes to the role's own watcher (a wake-request file it delivers at its next idle tick)
        while that watcher runs; a dead watcher is started again and the wake is sent directly."""
        import json as _json
        h = self._harness()
        from health import iso, state_dir, wake_path, watcher_alive
        alive, _ = watcher_alive(spec.sid, role.slug)
        if alive:
            if not dry_run:
                os.makedirs(state_dir(spec.sid), exist_ok=True)
                with open(wake_path(spec.sid, role.slug), "a") as fh:
                    fh.write(_json.dumps({"ts": iso(), "condition": condition, "text": text}) + "\n")
            return "wake-file" + (" (dry-run)" if dry_run else "")
        rearmed = h.arm_watcher(spec, role, dry_run) if role.session else "no session"
        try:
            self.send(role.session, spec.dir, text, dry_run=dry_run, model=role.model, effort=role.effort)
        except h.BusyError:
            return f"{self.ecosystem}-busy (the running turn reads the queue at its end; watcher {rearmed})"
        except Exception as exc:  # noqa: BLE001
            return f"{self.ecosystem}-send FAILED ({str(exc)[:80]}); watcher {rearmed}"
        return f"{self.ecosystem}-send; watcher {rearmed}" + (" (dry-run)" if dry_run else "")

    def quota_paused(self, session_id: str, repo_dir: str = "") -> str:
        return self._harness().quota_hint(session_id)


class CodexBackend(_ExecBackend):
    """Codex CLI: a session is a thread id and each turn is one `codex exec resume <id>` process
    (shoal/codex_harness.py). Bound to an account for a new thread; a turn on an existing thread runs in the
    account that holds it (`codex_harness.turn_env`)."""
    ecosystem = "codex"
    supports_accounts = True

    def create(self, title: str, repo_dir: str, dry_run: bool = False,
               brief: str = "", name: str = "", model: str = "",
               effort: str = "") -> str:
        import codex_harness as codex
        if dry_run:
            return "cx_DRYRUN_" + re.sub(r"\W+", "_", title)
        if not brief:
            raise UnsupportedError("codex create needs the role brief text")
        return codex.create_session(repo_dir, brief, model=model, effort=effort, account=self.account or None)

    def view_argv(self, session_id: str, model: str = "", effort: str = "") -> tuple[list[str], dict[str, str]]:
        import codex_harness as codex
        acct = codex.thread_account(session_id)
        return codex.view_argv(session_id, model, effort), (view_env("codex", acct) if acct is not None else {})

    def prune(self, session: str, job: str = "", mode: str = "archive", dry_run: bool = False) -> str:
        """Codex: `archive` is `thread/archive` (a flag on the one stored rollout: nothing is copied, and
        `codex unarchive` restores it); `purge` is `thread/delete`. Refused while a turn or a client holds it."""
        import codex_harness as codex
        if dry_run:
            return f"would {'thread/delete' if mode == 'purge' else 'thread/archive'} {session}"
        if codex.busy(session):
            raise codex.BusyError(f"codex thread {session} is busy")
        return codex.prune_thread(session, delete=mode == "purge")


class MuseBackend(_ExecBackend):
    """Muse Code: a session is a durable id and each turn is one `muse exec --session-id <id>` process
    (shoal/muse.py)."""
    ecosystem = "muse"

    def create(self, title: str, repo_dir: str, dry_run: bool = False,
               brief: str = "", name: str = "", model: str = "",
               effort: str = "") -> str:
        import muse
        if dry_run:
            return "mu_DRYRUN_" + re.sub(r"\W+", "_", title)
        if not brief:
            raise UnsupportedError("muse create needs the role brief text")
        session = muse.uuid7()
        muse.start_run(session, repo_dir, brief, model=model, effort=effort)
        return session

    def view_argv(self, session_id: str, model: str = "", effort: str = "") -> tuple[list[str], dict[str, str]]:
        import muse
        return muse.view_argv(session_id, model, effort), {"MUSE_NO_AUTO_UPDATE": "1"}

    def prune(self, session: str, job: str = "", mode: str = "archive", dry_run: bool = False) -> str:
        """Muse has no archive API: `archive` moves the session directory to `archived-sessions/` beside its store,
        `purge` deletes it; shoal's own per-session state goes either way. Refused while `.session.lock` or shoal's
        turn lock is held."""
        import muse
        if dry_run:
            return f"would {'delete' if mode == 'purge' else 'move to archived-sessions'} muse session {session}"
        return muse.prune_session(session, delete=mode == "purge")


class GoogleBackend(_ExecBackend):
    """Google Antigravity (`agy`): a session is a conversation id minted on its first turn, and each turn is
    one `agy --input-format stream-json` process (shoal/agy_harness.py)."""
    ecosystem = "google"
    supports_accounts = True

    def create(self, title: str, repo_dir: str, dry_run: bool = False,
               brief: str = "", name: str = "", model: str = "",
               effort: str = "") -> str:
        import agy_harness as agy
        if dry_run:
            return "gg_DRYRUN_" + re.sub(r"\W+", "_", title)
        if not brief:
            raise UnsupportedError("google create needs the role brief text")
        return agy.create_session(repo_dir, brief, model=model, effort=effort, account=self.account or None)

    def view_argv(self, session_id: str, model: str = "", effort: str = "") -> tuple[list[str], dict[str, str | None]]:
        import agy_harness as agy
        acct = agy.conversation_account(session_id)
        env: dict[str, str | None] = {}
        if acct is not None:
            env.update(view_env("google", acct))
        env.update(accounts.cli_env_overlay("google", allow_update=False, allow_api=True))
        return agy.view_argv(session_id, model, effort), env

    def prune(self, session: str, job: str = "", mode: str = "archive", dry_run: bool = False) -> str:
        """Antigravity has no archive API: `agy conversations clean --yes <id>` deletes the conversation and its
        brain directory cleanly, then shoal's per-conversation state is removed. Refused while busy."""
        import agy_harness as agy
        if dry_run:
            return f"would delete google conversation {session}"
        if agy.busy(session):
            raise agy.BusyError(f"agy conversation {session} is busy")
        return agy.prune_conversation(session, delete=True)


BACKENDS = {
    "claude": ClaudeBackend,
    "opencode": OpenChamberBackend,
    "codex": CodexBackend,
    "muse": MuseBackend,
    "google": GoogleBackend,
}


def ecosystems() -> tuple[str, ...]:
    return tuple(BACKENDS)


def get(ecosystem: str, account: str = "") -> Backend:
    """The backend of an ecosystem, bound to one of its accounts ("" the default) for what it creates."""
    cls = BACKENDS[ecosystem]
    if account and getattr(cls, "supports_accounts", False):
        return cls(account)
    return cls()
