#!/usr/bin/env python3
"""Renew an account's sign-in from anywhere: `shoal accounts login --account <name>`.

    shoal accounts login --account NAME [--shoal ID] [--timeout-min N] [--dry-run]
    shoal accounts login --account NAME --code -        # hand in the code the sign-in page showed, on stdin

A Claude sign-in has a hard limit of about 28 days (accounts.signin_limit) and only a person can renew it, in a browser.
This starts the provider's own login (`claude auth login`) in the account's environment, in a detached unit that outlives
the caller, reads the sign-in link it prints, and prints and mails that link to the maintainer with the account and host.
The unit then watches for the result for a bounded time: a `refreshTokenExpiresAt` later than the one before.

What the CLI offers (read from its help, its messages and its changelog, Claude Code 2.1.345; no login was run for it): it
listens on localhost for the browser's callback and also takes the code the sign-in page shows, pasted at its prompt; it
ends when its input closes. So it runs on a pseudo-terminal that this process holds open, and `--code -` hands a code in.

What is never kept: shoal sees no password or MFA code (those go to the provider's page), and it reads only the limit from
the credentials file, which the CLI alone writes, and only once a login completes. The link carries one-time OAuth state:
it goes to the caller's output and the maintainer's message and nowhere else. Link and code pass between the caller and
the unit over a socket only this user can open, never through a file or a command line. The log (mode 0600) holds
shoal's own lines, with the CLI's words only when a login fails, and then redacted (`redact`).
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import accounts  # noqa: E402
import config  # noqa: E402

LOGIN_ARGV = {
    "claude": ["auth", "login"],
    "google": ["login", "--no-browser"],
}  # the providers whose login this can run; another is refused, with its command
LINK_HOSTS = ("claude.ai", "claude.com", "anthropic.com", "accounts.google.com")
TIMEOUT_MIN = 30.0  # how long a started login is watched
LINK_WAIT_S = 60.0  # ... and how long it has to print its link
CODE_WAIT_S = 60.0  # how long `--code -` waits for the CLI's answer; a timeout waits this long for a code just handed in
EXIT_GRACE_S = 10.0  # for the CLI to end by itself once signed in, and for the stored sign-in to show after it ended
# The stored limit is computed from a relative expiry, so a plain token refresh can write it some seconds later than it
# was: only a limit later by more than this is a new login.
LIMIT_MARGIN_S = 60.0
# what the CLI must not inherit: a session's own variables, another sign-in (a token or key in the environment is not
# the account's login), and a display (an unattended login opens no browser window here: the link is the way in)
DROP_ENV = re.compile(r"^(CLAUDECODE$|CLAUDE_CODE_|ANTHROPIC_|GEMINI_API_KEY$|DISPLAY$|WAYLAND_DISPLAY$|BROWSER$)")


class LoginError(Exception):
    """A login that could not be started, with the reason."""


class LoginRunning(LoginError):
    """One is already running for the account."""


# ---- names and places ----------------------------------------------------------------------------------------------

def resolve(account: str) -> tuple[str, str]:
    """(provider, account) of an account's shown name: a declared one, or a provider's name for its default. Raises
    LoginError for a name this host does not have, and for a provider whose login this does not run."""
    account = (account or "").strip()
    provider = accounts.provider_of(account)
    acct = account if provider else ""
    if not provider:
        known = sorted(set(accounts.LOGIN_CMD) | {v["provider"] for v in accounts.declared().values()})
        if account not in known:
            have = ", ".join(accounts.name(p, a) for p in known for a in accounts.of(p))
            raise LoginError(f"no account {account!r} on this host ({have})")
        provider = account
    if provider not in LOGIN_ARGV:
        raise LoginError(f"shoal runs no login for {provider} (only {', '.join(sorted(LOGIN_ARGV))}): on "
                         f"{config.server()}, `{accounts.signin_remedy(provider, acct)}`")
    return provider, acct


def command(provider: str, account: str) -> str:
    """The one command that makes a fresh link."""
    return f"shoal accounts login --account {accounts.name(provider, account)}"


def key(provider: str, account: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", accounts.name(provider, account))
    return f"{provider}-{safe}"


def unit_name(provider: str, account: str) -> str:
    return f"shoal-login-{key(provider, account)}"


def run_dir() -> str:
    """Where a login's lock, socket and log are: a directory only this user can enter."""
    root = config.env("RUNTIME_DIR") or os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/shoal-{os.getuid()}"
    d = os.path.join(root, "shoal-login")
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.stat(d)
    if st.st_uid != os.getuid():
        raise LoginError(f"{d} belongs to another user")
    if st.st_mode & 0o077:
        os.chmod(d, 0o700)
    return d


def _path(provider: str, account: str, ext: str) -> str:
    return os.path.join(run_dir(), f"{key(provider, account)}.{ext}")


def open_log(path: str) -> int:
    """The log, opened for append at mode 0600 whatever the umask or an older file's mode."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    return fd


def take_lock(provider: str, account: str):
    """The account's login lock, held while the returned file is open; None when a login holds it."""
    fh = open(_path(provider, account, "lock"), "a")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def running(provider: str, account: str) -> bool:
    fh = take_lock(provider, account)
    if fh is None:
        return True
    fh.close()
    return False


# ---- what the CLI prints -------------------------------------------------------------------------------------------

def plain(text: str) -> str:
    """Terminal output without its escapes; a hyperlink's own address is kept, set apart by spaces."""
    text = re.sub(r"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)", r" \1 ", text)
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return re.sub(r"\x1b[@-Z\\-_=>]", "", text).replace("\r", "\n")


def find_link(text: str, settled: bool = False) -> str:
    """The sign-in link in the CLI's plain output ("" when there is none yet): an https address on the provider's own
    hosts that is an OAuth address, or the one it tells the person to visit. One at the very end of the output may still
    be arriving, so it counts only once `settled`."""
    for m in re.finditer(r"https://[^\s\"'<>\x00-\x1f]+", text):
        if m.end() == len(text) and not settled:
            continue
        url = m.group(0)
        host = urlsplit(url).hostname or ""
        if not any(host == h or host.endswith("." + h) for h in LINK_HOSTS):
            continue
        if "oauth" in url or "authorize" in url or re.search(r"(?:visit|go to|sign in at)\s*:?\s*$", text[:m.start()], re.I):
            return url
    return ""


def callback_port(url: str) -> int:
    """The localhost port a link sends the browser back to; 0 when it goes to the provider's page (which shows a code)."""
    try:
        back = urlsplit((parse_qs(urlsplit(url).query).get("redirect_uri") or [""])[0])
        return (back.port or 80) if back.hostname in ("localhost", "127.0.0.1", "::1") else 0
    except ValueError:
        return 0


def redact(text: str, hidden: tuple[str, ...] = ()) -> str:
    """A line of the CLI's output fit for a log or a message: no address, none of `hidden` (a code handed in, and each of
    its parts), no long token."""
    for h in sorted({p for x in hidden for p in (x, *x.split("#")) if len(p) > 3}, key=len, reverse=True):
        text = text.replace(h, "<code>")
    text = re.sub(r"https?://\S+", "<link>", text)
    return re.sub(r"[A-Za-z0-9_\-+/=~.]{24,}", "<...>", text).strip()[:200]


# the CLI's complaints about a code or a login (its prompt stays after the first kind)
COMPLAINT = re.compile(r"(doesn.t look like|looks like a verification|not the code|only works in a browser|wasn.t accepted|"
                       r"could ?n.t|could not|failed|invalid|expired|error|not allowed|can.t )", re.I)


def complaint(text: str, hidden: tuple[str, ...] = ()) -> str:
    """The last line of the output that says what went wrong, redacted ("" when none does). The prompt's own line, which
    echoes what was pasted, is never it."""
    for ln in reversed(text.splitlines()):
        if COMPLAINT.search(ln) and not re.match(r"\s*paste\b.*>", ln, re.I):
            return redact(ln, hidden)
    return ""


# ---- the detached unit ---------------------------------------------------------------------------------------------

def say(text: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}", flush=True)


def _at(directory_fd: int, name: str) -> str:
    """A socket address by its directory's descriptor: a socket path is limited to 107 bytes, a runtime dir is not."""
    return f"/proc/self/fd/{directory_fd}/{name}"


class Watch:
    """One login under watch: the CLI on a pseudo-terminal, the socket callers ask over, and the outcome."""

    def __init__(self, provider: str, account: str, run: str, timeout_s: float):
        self.provider, self.account, self.run = provider, account, run
        self.before = accounts.signin_limit(provider, account)
        self.before_mtime = accounts._cred_mtime(provider, account)
        self.deadline = time.time() + timeout_s
        self.raw, self.link, self.mode, self.port = b"", "", "", 0
        self.codes: tuple[str, ...] = ()
        self.code_at, self.code_mark, self.quiet_at = 0.0, 0, time.time()
        self.waiting: list[list] = []  # [connection, op, give up at]
        self.stopped = ""
        self.started = time.time()

    # -- the CLI
    def spawn(self) -> None:
        base = {k: v for k, v in os.environ.items() if not DROP_ENV.match(k)}
        env = accounts.env(self.provider, self.account, base)
        env.update(TERM="xterm", NO_COLOR="1")
        if self.provider == "google":
            env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        bin_name = accounts.cli_bin(self.provider)
        exe = config.harness_which(bin_name) or shutil.which(bin_name, path=env.get("PATH", ""))
        if not exe:
            raise LoginError(f"{bin_name} is not on this host's tool path")
        self.fd, child = pty.openpty()
        fcntl.ioctl(child, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))  # wide: a link is never wrapped
        self.proc = subprocess.Popen([exe, *LOGIN_ARGV[self.provider]], stdin=child, stdout=child, stderr=child, env=env,
                                     cwd=run_dir(), start_new_session=True,
                                     preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(child)

    def text(self, start: int = 0) -> str:
        return plain(self.raw[start:].decode("utf-8", "replace"))

    def read(self) -> bool:
        """Take what the CLI printed; False once its terminal is closed."""
        try:
            got = os.read(self.fd, 65536)
        except OSError:  # EIO: the CLI ended
            return False
        self.raw = (self.raw + got)[-262144:] if not self.code_at else self.raw + got
        self.quiet_at = time.time()
        return bool(got)

    def prompted(self) -> bool:
        return bool(re.search(r"paste (?:the |your )?(?:authorization )?code", self.text(), re.I))

    def look(self) -> None:
        """Find the link, and how the login is finished: the prompt for a code comes after the link, so it is given a
        moment before a link that comes back to localhost is taken to be the only way."""
        quiet = time.time() - self.quiet_at
        if self.mode:
            return
        text = self.text()
        url = find_link(text, quiet > 2)
        if not url:
            return
        if self.prompted() or quiet > 2:
            self.link, self.port = url, callback_port(url)
            self.mode = "callback" if self.port and not self.prompted() else "code"
            say(f"the link is there (finished by {self.mode}); watching until "
                f"{time.strftime('%H:%MZ', time.gmtime(self.deadline))}")

    def stop(self) -> None:
        """End the CLI: asked first, then killed, with whatever it started."""
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            if self.proc.poll() is not None:
                return
            try:
                os.killpg(self.proc.pid, sig)
                self.proc.wait(wait)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass

    # -- the callers
    def serve(self, srv: socket.socket) -> None:
        conn, _ = srv.accept()
        try:
            conn.settimeout(5)
            req = json.loads(conn.makefile("r").readline(8192) or "{}")
        except (OSError, ValueError):
            conn.close()
            return
        op = req.get("op") if isinstance(req, dict) else ""
        if op == "link":
            self.waiting.append([conn, "link", self.started + LINK_WAIT_S + 10])
        elif op == "code" and (self.mode != "callback" or self.prompted()):
            code = str(req.get("code") or "")
            self.codes += (code,)
            self.code_at, self.code_mark = time.time(), len(self.raw)
            try:
                os.write(self.fd, code.encode())
                time.sleep(0.3)  # Enter apart from the text: a paste that carries it may be taken as text
                os.write(self.fd, b"\r")
            except OSError:
                pass  # the CLI just ended: the outcome says so
            say("a code was handed in")
            self.waiting.append([conn, "code", self.code_at + CODE_WAIT_S])
        else:
            self.answer(conn, False, "this login takes no code: its link must be opened so that it can reach this host's "
                                     f"port {self.port}" if op == "code" else "unknown request")

    def answer(self, conn: socket.socket, ok: bool, text: str = "") -> None:
        doc = {"run": self.run, "ok": ok, "text": text, "until": self.deadline}
        if self.mode:
            doc.update(link=self.link, mode=self.mode, port=self.port)
        try:
            conn.sendall((json.dumps(doc) + "\n").encode())
        except OSError:
            pass
        conn.close()

    def answer_waiting(self) -> None:
        now, left = time.time(), []
        for conn, op, until in self.waiting:
            if op == "link" and self.mode:
                self.answer(conn, True)
            elif op == "code" and now - self.code_at > 2 and complaint(self.text(self.code_mark), self.codes):
                self.answer(conn, False, complaint(self.text(self.code_mark), self.codes))
            elif now > until:
                self.answer(conn, False, "no answer from the login yet; it is still watched, and its outcome is mailed")
            else:
                left.append([conn, op, until])
        self.waiting = left

    # -- the result
    def signed_in(self) -> float | bool | None:
        if self.provider == "claude":
            lim = accounts.signin_limit(self.provider, self.account)
            return lim if lim is not None and lim > (self.before or 0) + LIMIT_MARGIN_S else None
        if self.proc.poll() != 0:
            return None
        if accounts._cred_mtime(self.provider, self.account) > self.before_mtime:
            return True
        return True if accounts.verify_signin(self.provider, self.account) else None

    def watch(self, srv: socket.socket) -> tuple[bool, str]:
        """(signed in, what happened). Ends on a new limit/sign-in, the CLI's end, the time limit, or a stop."""
        live = True
        while True:
            for fd in select.select([srv] + ([self.fd] if live else []), [], [], 0.5)[0]:
                if fd is srv:
                    self.serve(srv)
                else:
                    live = self.read()
            self.look()
            self.answer_waiting()
            now = time.time()
            ended = not live or self.proc.poll() is not None
            if self.signed_in() or ended:
                end = now + EXIT_GRACE_S  # the CLI finishes its own writing; the stored sign-in may show after it ended
                while time.time() < end and not (self.proc.poll() is not None and self.signed_in()):
                    if not select.select([self.fd], [], [], 0.2)[0] or not self.read():
                        time.sleep(0.1)
                return self.result(self.stopped or complaint(self.text(), self.codes) or "the login ended")
            if self.stopped:
                return self.result(self.stopped)
            if not self.mode and now - self.started > LINK_WAIT_S:
                return self.result(complaint(self.text()) or f"it printed no sign-in link within {LINK_WAIT_S:g} s")
            if now > self.deadline and now - self.code_at > CODE_WAIT_S:
                return self.result("it was not completed in time")

    def result(self, why: str) -> tuple[bool, str]:
        self.stop()
        who = f"account {accounts.name(self.provider, self.account)} on {config.server()}"
        got = self.signed_in()
        if got:
            accounts.note_signin(self.provider, self.account, True, "", "login")
            detail = f"; {accounts.signin_limit_text(got)}" if isinstance(got, float) else ""
            return True, f"{who}: signed in again{detail}"
        now = accounts.signin_limit(self.provider, self.account)
        kept = ("its stored sign-in is as it was" + (f" ({accounts.signin_limit_text(now)})" if now else "")
                if now is not None or self.before is None else "its stored sign-in can no longer be read")
        return False, (f"{who}: NOT signed in: {why}; the login was stopped and {kept}. A fresh link: "
                       f"`{command(self.provider, self.account)}`")


def run_unit(provider: str, account: str, run: str, timeout_s: float, sid: str = "", spec_path: str = "") -> int:
    """The detached process: one login from its start to its outcome, which is mailed when its link had been handed out
    (before that the caller is still there, and says it)."""
    lock = take_lock(provider, account)
    for _ in range(20):  # a caller asking whether one is running holds it for a moment
        if lock is not None:
            break
        time.sleep(0.1)
        lock = take_lock(provider, account)
    if lock is None:
        say("another login is running for this account")
        return 1
    d = os.open(run_dir(), os.O_RDONLY | os.O_DIRECTORY)
    name = f"{key(provider, account)}.sock"
    try:
        os.unlink(name, dir_fd=d)
    except OSError:
        pass
    w = Watch(provider, account, run, timeout_s)

    def on_stop(_sig, _frame):
        w.stopped = "it was stopped"
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        mask = os.umask(0o177)
        srv.bind(_at(d, name))
        os.umask(mask)
        srv.listen(4)
        say(f"login started for {accounts.name(provider, account)}")
        try:
            w.spawn()
            ok, text = w.watch(srv)
        except LoginError as exc:
            ok, text = False, str(exc)
        os.unlink(name, dir_fd=d)
        # a caller that connected as it ended gets the outcome too
        while select.select([srv], [], [], 0)[0]:
            w.waiting.append([srv.accept()[0], "", 0])
    say(text)
    for conn, op, _ in w.waiting:
        w.answer(conn, ok and op != "link", text)
    if w.mode:
        say(mail(provider, account, text, sid, spec_path))
    lock.close()
    return 0 if ok else 1


# ---- the maintainer's message --------------------------------------------------------------------------------------

def mail_spec(provider: str, account: str, sid: str = "", spec_path: str = ""):
    """The shoal whose ledger carries the message: the one named, else a live one with a role on the account here, else
    one whose home is here, else any; None with no live shoal."""
    from roles import ShoalSpec, find_spec, is_home, is_local
    if sid or spec_path:
        return ShoalSpec.load(find_spec(sid, spec_path))
    specs = accounts.live_specs()

    def rank(s) -> int:
        if any(r.session and r.ecosystem == provider and (r.account or "") == account and is_local(r, s) for r in s.roles):
            return 0
        return 1 if is_home(s) else 2
    return min(specs, key=rank) if specs else None


def mail(provider: str, account: str, text: str, sid: str = "", spec_path: str = "") -> str:
    """One ledger message to the maintainer, whole (a link cut short is no link). Says what it did; never raises."""
    from ledger import SYSTEM_WRITER, Ledger
    try:
        spec = mail_spec(provider, account, sid, spec_path)
        if spec is None:
            return "not mailed: no live shoal on this host's ledger"
        Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "msg", to="user", kind="info", text=text)
        return f"mailed to you in {spec.sid}"
    except Exception as exc:  # noqa: BLE001 - the login goes on, and what it did is printed or logged
        return f"not mailed ({exc.__class__.__name__})"


def how(provider: str, account: str, got: dict) -> str:
    """The link, and what to do with it."""
    host, cmd = config.server(), command(provider, account)
    until = time.strftime("%H:%MZ", time.gmtime(got["until"]))
    if got["mode"] == "callback":
        finish = (f"It comes back to port {got['port']} on {host}, so open it in a browser there, or forward the port first: "
                  f"`ssh -L {got['port']}:localhost:{got['port']} {host}`")
    else:
        finish = f"Then hand in the code the page shows, on {host}: `{cmd} --code -` (it reads the code from stdin; mail it to nobody)"
    return (f"Open {got['link']} and sign in as that account. {finish}. The link is watched until {until}; for a fresh one, "
            f"on {host}: `{cmd}`")


# ---- the caller's side ---------------------------------------------------------------------------------------------

def ask(provider: str, account: str, req: dict, wait_s: float) -> dict | None:
    """One request to the account's running login; None when none answers on its socket."""
    d = os.open(run_dir(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(wait_s)
            s.connect(_at(d, f"{key(provider, account)}.sock"))
            s.sendall((json.dumps(req) + "\n").encode())
            got = json.loads(s.makefile("r").readline() or "null")
            return got if isinstance(got, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(d)


def unit_argv(provider: str, account: str, run: str, timeout_min: float, sid: str = "", spec_path: str = "") -> list[str]:
    argv = [sys.executable, os.path.join(HERE, "cli.py"), "accounts", "login", "--account", accounts.name(provider, account),
            "--timeout-min", f"{timeout_min:g}", "--unit-run", run]
    return argv + (["--shoal", sid] if sid else []) + (["--spec", os.path.abspath(spec_path)] if spec_path else [])


def systemd_argv(provider: str, account: str, timeout_min: float, log: str) -> list[str]:
    """`systemd-run` for the unit. Its environment is on a command line and in the journal: host settings, no credential."""
    from handoff_flow import FINISHER_ENV
    argv = ["systemd-run", "--user", "--unit", unit_name(provider, account), "--collect", "--quiet",
            "-p", f"RuntimeMaxSec={int(timeout_min * 60 + LINK_WAIT_S + CODE_WAIT_S + 120)}",
            "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}"]
    argv += [f"-E{k}={os.environ[k]}" for k in FINISHER_ENV if os.environ.get(k)]
    return argv + [f"-E{k}={v}" for k, v in sorted(os.environ.items()) if k.startswith("SHOAL_") and k != "SHOAL_SELF_SESSION"
                   and not any(w in k for w in ("TOKEN", "SECRET", "KEY", "PASS"))]


def launch(provider: str, account: str, cmd: list[str], timeout_min: float, log: str) -> None:
    """Start the unit (tests replace this): a transient user unit, or its own session where there is no systemd."""
    if shutil.which("systemd-run"):
        r = subprocess.run(systemd_argv(provider, account, timeout_min, log) + cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise LoginError(f"the login unit did not start: {(r.stdout + r.stderr).strip()[-200:]}")
        return
    from backends import spawn_detached
    fd = open_log(log)
    try:
        spawn_detached(cmd, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd)
    finally:
        os.close(fd)


def start(provider: str, account: str, sid: str = "", spec_path: str = "", timeout_min: float = TIMEOUT_MIN) -> dict:
    """Start the account's login and wait for its link: {link, mode, port, until}. Raises LoginRunning when one is under way
    and LoginError when it did not come to a link (nothing is left running then)."""
    if running(provider, account):
        raise LoginRunning(f"a login for {accounts.name(provider, account)} is already running on {config.server()}")
    env = accounts.env(provider, account)
    bin_name = accounts.cli_bin(provider)
    if not (config.harness_which(bin_name) or shutil.which(bin_name, path=env.get("PATH", ""))):
        raise LoginError(f"{bin_name} is not on this host's tool path")
    run, log = secrets.token_hex(4), _path(provider, account, "log")
    os.close(open_log(log))  # before systemd opens it, so that it is never readable by others
    launch(provider, account, unit_argv(provider, account, run, timeout_min, sid, spec_path), timeout_min, log)
    end = time.time() + 20
    while True:
        got = ask(provider, account, {"op": "link"}, LINK_WAIT_S + 30)
        if got is not None:
            break
        if time.time() > end:
            raise LoginError(f"the login unit did not answer (log {log})")
        time.sleep(0.2)
    if got.get("run") != run:  # another caller's login took the lock between the check and the start
        raise LoginRunning(f"a login for {accounts.name(provider, account)} is already running on {config.server()}")
    if not got.get("ok"):
        raise LoginError(got.get("text") or "the login ended before it printed a link")
    return got


def read_code(value: str) -> str:
    """The code from stdin (not echoed at a terminal). Raises LoginError for one given on the command line, which every
    process list and the shell's history would show, and for what cannot be one."""
    if value != "-":
        raise LoginError("the code is read from stdin only: `--code -` (one on the command line shows in the process list "
                         "and the shell's history; this one was not used)")
    if sys.stdin.isatty():
        import getpass
        code = getpass.getpass("code from the sign-in page: ").strip()
    else:
        code = sys.stdin.readline(8192).strip()
    if re.match(r"https?://", code, re.I):
        raise LoginError("that is a web address, not the code the page shows")
    if not re.fullmatch(r"[\x21-\x7e]{4,2048}", code):
        raise LoginError("no code on stdin" if not code else "that is not a code (one line, no spaces)")
    return code


def cmd_login(a) -> int:
    try:
        provider, account = resolve(a.account)
        if a.unit_run:
            return run_unit(provider, account, a.unit_run, a.timeout_min * 60, a.sid, a.spec)
        if not 1 <= a.timeout_min <= 120:
            raise LoginError("--timeout-min is 1 to 120")
        name, host = accounts.name(provider, account), config.server()
        if a.code is not None:
            if a.code == "-" and a.dry_run:
                print(f"[dry-run] would hand the code on stdin to the login running for {name} on {host} (nothing read); "
                      f"running now: {'yes' if running(provider, account) else 'no'}")
                return 0
            code = read_code(a.code)
            got = ask(provider, account, {"op": "code", "code": code}, CODE_WAIT_S + 30) if running(provider, account) else None
            if got is None:
                raise LoginError(f"no login is running for {name} on {host} (a code works only for the login that made its "
                                 f"link): `{command(provider, account)}` starts one")
            print(got.get("text") or "no answer")
            return 0 if got.get("ok") else 1
        if a.dry_run:
            busy = running(provider, account)
            print(f"[dry-run] {'REFUSED now (one is already running); else ' if busy else ''}would run `{accounts.cli_bin(provider)} "
                  f"{' '.join(LOGIN_ARGV[provider])}` for {name} ({accounts.home(provider, account)}) on {host} in "
                  f"{unit_name(provider, account)}, print and mail its link to you, and watch {a.timeout_min:g} min for a new "
                  f"sign-in" + (f" (now: {accounts.signin_limit_text(accounts.signin_limit(provider, account))})"
                                if accounts.signin_limit(provider, account) else ""))
            return 0
        try:
            got = start(provider, account, a.sid, a.spec, a.timeout_min)
        except LoginRunning as exc:
            print(f"ERROR: {exc}: one at a time")
            got = ask(provider, account, {"op": "link"}, 5)
            if got and got.get("ok"):
                print(f"its link: {how(provider, account, got)}\n(to end it now: `systemctl --user stop {unit_name(provider, account)}`)")
            return 1
        text = f"sign in again: account {name} on {host}. {how(provider, account, got)}"
        print(text)
        sent = mail(provider, account, text, a.sid, a.spec)
        print(sent + ("; the outcome will be too" if sent.startswith("mailed") else
                      f"; the outcome will be in {_path(provider, account, 'log')}"))
        return 0
    except LoginError as exc:
        print(f"ERROR: {exc}")
        return 2


def add_parser(p) -> None:
    """`login` under the `accounts` parser."""
    import argparse
    q = p.add_subparsers(dest="verb", metavar="[login]").add_parser(
        "login", help="start an account's login here, detached, and mail its sign-in link to the maintainer")
    q.add_argument("--account", required=True, help="the account's name (`shoal accounts`); a provider's name is its default")
    q.add_argument("--code", default=None, metavar="-", help="hand the code the sign-in page showed to the running login: `-` "
                   "reads it from stdin, the only way it is taken")
    config.add_id_arg(q, default="", help="the shoal whose ledger carries the message (default: one with a role on the account)")
    q.add_argument("--spec", default="")
    q.add_argument("--timeout-min", type=float, default=TIMEOUT_MIN, help="how long the login is watched (default 30, at most 120)")
    q.add_argument("--dry-run", action="store_true", help="say what would run; start, read and mail nothing")
    q.add_argument("--unit-run", default="", help=argparse.SUPPRESS)  # the detached unit itself
    q.set_defaults(func=cmd_login)
