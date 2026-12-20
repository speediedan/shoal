#!/usr/bin/env python3
"""`shoal accounts login` (shoal/account_login.py) and the sign-in limit page that starts it (health.signin_limit_pages).

`claude` is a fake script first on PATH: it prints a synthetic sign-in link, reads a pasted code from its terminal, and
writes a synthetic credentials file only for the good one. HOME, the runtime directory and the ledger are scratch; no
real CLI, config directory or systemd unit is touched (the unit runs as a plain child, with short waits).

Covers: the link captured, printed and mailed whole; a login finished by a pasted code and one finished by itself; the
new limit as the only success; a refused code; a timeout and an early end that leave the old credentials byte for byte;
one login per account; --dry-run; the refusals; the code and the link in no argv, log or file, the code in no message;
and the page: a login only when opted in, once per account and limit, the manual command when it fails or is off."""

import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import site
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

TMP = tempfile.TemporaryDirectory()
T = Path(TMP.name)
SHOALD = Path(__file__).resolve().parents[1] / "shoal"
HOME, BIN, ROOT, RUN = T / "home", T / "bin", T / "ledger", T / "run"
D1, D2 = HOME / ".claude", HOME / ".claude-2"
SID = "logintest"
SPEC = ROOT / "shoals" / SID / "shoal.json"
CFG, CALLS = T / "host.toml", T / "calls.log"
for d in (D1, D2, HOME / ".codex", BIN, RUN, SPEC.parent, T / "xdg"):
    d.mkdir(parents=True, exist_ok=True)
for k in [k for k in os.environ if k.startswith(("CLAUDE", "ANTHROPIC_", "SHOAL_", "CODEX"))]:
    os.environ.pop(k)
# the unit runs as a child with the scratch HOME: a TOML reader installed for this user must still be found
os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
os.environ.update(HOME=str(HOME), PATH=f"{BIN}:{os.environ.get('PATH', '')}", SHOAL_TOOL_PATH=str(BIN),
                  XDG_CONFIG_HOME=str(T / "xdg"), XDG_RUNTIME_DIR=str(RUN), SHOAL_CONFIG=str(CFG),
                  SHOAL_LEDGER_DIR=str(ROOT), SHOAL_DATA_ROOT=str(T / "data"), SHOAL_STATE_ROOT=str(T / "state"))

STATE = "SYNTHSTATE" + "x" * 420  # a whole link is longer than a page's usual 500 characters
PASTE = ("https://claude.com/cai/oauth/authorize?code=true&client_id=synthetic&redirect_uri="
         f"https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback&state={STATE}")
LOCAL = ("https://claude.com/cai/oauth/authorize?client_id=synthetic&redirect_uri="
         f"http%3A%2F%2Flocalhost%3A45454%2Fcallback&state={STATE}")
GOOD, BAD, HALF = "goodcode1234#statepart5678", "badcode99887#statepart5678", "halfacode4321"

# what the fake does is read from <config dir>/fake: paste (default), local (no prompt), self (signs in with no code), nolink
(BIN / "claude").write_text(f"""#!{sys.executable}
import json, os, sys, time
d = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
leaked = sorted(k for k in os.environ if k.startswith(("CLAUDE_CODE_", "ANTHROPIC_")) or k in ("DISPLAY", "CLAUDECODE"))
with open({str(CALLS)!r}, "a") as fh:
    fh.write(json.dumps({{"dir": d, "argv": sys.argv[1:], "tty": sys.stdin.isatty(), "leaked": leaked, "pid": os.getpid()}}) + "\\n")
mode = open(os.path.join(d, "fake")).read().strip() if os.path.exists(os.path.join(d, "fake")) else "paste"
def sign_in():
    with open(os.path.join(d, ".credentials.json"), "w") as fh:
        json.dump({{"claudeAiOauth": {{"accessToken": "new", "refreshTokenExpiresAt": int((time.time() + 28 * 86400) * 1000)}}}}, fh)
    print("Login successful.", flush=True)
    sys.exit(0)
if mode == "nolink":
    print("OAuth login failed: couldn't reach {PASTE}", flush=True)
    sys.exit(1)
print("Docs: https://code.claude.com/docs/en/setup", flush=True)
print("\\x1b[1mOpening browser to sign in\\x1b[0m\\nIf the browser didn't open, visit: \\x1b[4m"
      + ({LOCAL!r} if mode == "local" else {PASTE!r}) + "\\x1b[0m", flush=True)
if mode == "local":
    time.sleep(600)
print("Paste code here if prompted > ", end="", flush=True)
if mode == "self":
    time.sleep(1.5)
    sign_in()
while True:
    line = sys.stdin.readline()
    if not line:
        print("Input ended before a code was pasted.", flush=True)
        sys.exit(1)
    if line.strip() == {GOOD!r}:
        sign_in()
    if "#" in line:
        print("That code wasn't accepted (" + line.strip() + "). Sign in again to get a new code.", flush=True)
        sys.exit(1)
    print("That doesn't look like the full code. Copy all of it, including the # in the middle.", flush=True)
    print("Paste code here if prompted > ", end="", flush=True)
""")
(BIN / "claude").chmod(0o755)

sys.path[:0] = [str(SHOALD), str(SHOALD / "ui")]
import account_login as al  # noqa: E402
import accounts  # noqa: E402
import cli  # noqa: E402,F401 - the parser the unit runs through
import health  # noqa: E402
from ledger import Ledger  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

LAUNCHED: list[list[str]] = []
PROCS: list[subprocess.Popen] = []


def launch(provider, account, cmd, timeout_min, log):
    """The unit as a plain child with short waits: the same command line, through the same cli."""
    LAUNCHED.append(cmd)
    quick = ("import sys; sys.path.insert(0, sys.argv[1]); import account_login as al; al.LINK_WAIT_S = 8; al.CODE_WAIT_S = 4; "
             "al.EXIT_GRACE_S = 2; sys.argv = sys.argv[2:]; import cli; sys.exit(cli.main())")
    fd = al.open_log(log)
    PROCS.append(subprocess.Popen([cmd[0], "-c", quick, str(SHOALD), *cmd[1:]], stdout=fd, stderr=fd, stdin=subprocess.DEVNULL,
                                  start_new_session=True))
    os.close(fd)


def creds(base, days):
    (base / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "old", "refreshTokenExpiresAt": int((time.time() + days * 86400) * 1000)}}))


def mails():
    return [e for e in Ledger(SID, root=str(ROOT), sync=False).events() if e.get("type") == "msg" and e.get("to") == "user"]


def run(*argv, stdin=""):
    """(exit code, output) of one `shoal accounts login` in this process."""
    out, old = io.StringIO(), sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(sys, "argv", ["shoal", "accounts", "login", *argv]):
            try:
                rc = cli.main()
            except SystemExit as exc:
                rc = exc.code
    finally:
        sys.stdin = old
    return rc, out.getvalue()


class Base(unittest.TestCase):
    page = ""

    def setUp(self):
        subprocess.run(["rm", "-rf", str(ROOT), str(RUN), str(T / "state")], check=True)
        RUN.mkdir()
        SPEC.parent.mkdir(parents=True)
        CALLS.write_text("")
        LAUNCHED.clear()
        CFG.write_text('server = "testhost"\n\n[accounts]\n' + self.page + '\n[accounts.claude-2]\nprovider = "claude"\n'
                       'env = { CLAUDE_CONFIG_DIR = "~/.claude-2" }\n\n[accounts.codex-b]\nprovider = "codex"\n'
                       'env = { CODEX_HOME = "~/.codex-2" }\n')
        os.utime(CFG, (time.time(), time.time() + len(self.page) + 1))  # config is cached by the file's time
        subprocess.run(["git", "init", "-q", str(ROOT)], check=True)
        for k, v in (("user.name", "test"), ("user.email", "test@example.invalid")):
            subprocess.run(["git", "-C", str(ROOT), "config", k, v], check=True)
        ShoalSpec(sid=SID, dir=str(T), incarnation=1, features={},
                  roles=[Role(slug="x", ecosystem="claude", title="x", doc="/x.md", session="x0000", account="claude-2")],
                  ledger={"repo": "", "dir": str(ROOT)}).save(str(SPEC))
        Ledger(SID, root=str(ROOT)).init()
        for d in (D1, D2):
            (d / "fake").unlink(missing_ok=True)
            creds(d, 2.5)
        p = mock.patch.object(al, "launch", launch)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.reap)

    def reap(self):
        for p in PROCS:
            if p.poll() is None:
                p.terminate()
            p.wait(30)
        PROCS.clear()

    def done(self, rc=None):
        """Wait for the unit; its log."""
        got = PROCS[-1].wait(40)
        if rc is not None:
            self.assertEqual(got, rc, self.log())
        return self.log()

    def log(self):
        return "".join(p.read_text() for p in sorted((RUN / "shoal-login").glob("*.log")))

    def calls(self):
        return [json.loads(x) for x in CALLS.read_text().splitlines()]

    def assertNoTrace(self, *words):
        """No file the login left, no command line it used and no ledger line holds any of `words`."""
        for f in [p for p in RUN.rglob("*") if p.is_file()]:
            for w in words:
                self.assertNotIn(w, f.read_text(), f)
        for argv in LAUNCHED + [c["argv"] for c in self.calls()]:
            for w in words:
                self.assertNotIn(w, " ".join(argv))


class Login(Base):
    def test_link_mailed_and_code_signs_in(self):
        accounts.note_signin("claude", "claude-2", False, "Not logged in", "keepalive", now=time.time() + 5)
        self.assertTrue(accounts.signed_out("claude", "claude-2"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_API_KEY": "k", "DISPLAY": ":9"}):
            rc, out = run("--account", "claude-2")
        self.assertEqual(rc, 0, out)
        self.assertIn(PASTE + " ", out)
        self.assertIn("account claude-2 on testhost", out)
        self.assertIn("`shoal accounts login --account claude-2 --code -`", out)
        self.assertIn(f"mailed to you in {SID}", out)
        (m,) = mails()
        self.assertEqual((m["by"], m["kind"]), ("shoal", "info"))
        self.assertIn(PASTE + " ", m["text"], "the whole link, whatever its length")
        self.assertIn("account claude-2 on testhost", m["text"])
        call = self.calls()[0]
        self.assertEqual((call["dir"], call["argv"], call["tty"], call["leaked"]), (str(D2), ["auth", "login"], True, []),
                         "the provider's own login, in the account's environment, on a terminal, with no other sign-in")
        # a code cut short: the CLI says so, its prompt stays, and the login goes on
        rc, out = run("--account", "claude-2", "--code", "-", stdin=HALF + "\n")
        self.assertEqual(rc, 1)
        self.assertIn("including the # in the middle", out)
        rc, out = run("--account", "claude-2", "--code", "-", stdin=GOOD + "\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("account claude-2 on testhost: signed in again; sign-in limit ", out)
        self.assertIn("(28.0 d)", out)
        self.assertIn("signed in again", self.done(0))
        self.assertIn("signed in again", mails()[-1]["text"])
        self.assertEqual(len(mails()), 2)
        self.assertEqual(accounts.signed_out("claude", "claude-2"), "", "the recorded failure is cleared")
        self.assertTrue(json.loads(Path(accounts.signin_path()).read_text())["claude/claude-2"]["ok"])
        self.assertNoTrace(GOOD, HALF, "goodcode1234", STATE)
        for m in mails():
            self.assertNotIn("goodcode1234", m["text"])
        for f in (RUN / "shoal-login").iterdir():
            if f.suffix == ".log":
                self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((RUN / "shoal-login").stat().st_mode), 0o700)
        self.assertFalse((RUN / "shoal-login" / "claude-claude-2.sock").exists())

    def test_finished_in_the_browser_for_the_default_account(self):
        (D1 / "fake").write_text("self")
        other = (D2 / ".credentials.json").read_bytes()
        rc, out = run("--account", "claude")
        self.assertEqual(rc, 0, out)
        self.assertIn("account claude on testhost: signed in again", self.done(0))
        self.assertEqual(self.calls()[0]["dir"], str(D1))
        self.assertEqual((D2 / ".credentials.json").read_bytes(), other)

    def test_callback_only(self):
        (D2 / "fake").write_text("local")
        rc, out = run("--account", "claude-2")
        self.assertEqual(rc, 0, out)
        self.assertIn("port 45454 on testhost", out)
        self.assertIn("`ssh -L 45454:localhost:45454 testhost`", out)
        self.assertNotIn("--code", out)
        rc, out = run("--account", "claude-2", "--code", "-", stdin=GOOD)
        self.assertEqual(rc, 1)
        self.assertIn("takes no code", out)

    def test_timeout_leaves_the_old_sign_in(self):
        old = (D2 / ".credentials.json").read_bytes()
        got = al.start("claude", "claude-2", SID, "", timeout_min=0.05)
        self.assertEqual(got["mode"], "code")
        log = self.done(1)
        self.assertIn("NOT signed in: it was not completed in time", log)
        self.assertIn("its stored sign-in is as it was (sign-in limit ", mails()[-1]["text"])
        self.assertIn("A fresh link: `shoal accounts login --account claude-2`", mails()[-1]["text"])
        self.assertEqual((D2 / ".credentials.json").read_bytes(), old)
        self.assertFalse(os.path.exists(f"/proc/{self.calls()[0]['pid']}"), "the login process was stopped")
        self.assertFalse(al.running("claude", "claude-2"))

    def test_refused_code_ends_it_and_is_not_repeated(self):
        old = (D2 / ".credentials.json").read_bytes()
        run("--account", "claude-2")
        rc, out = run("--account", "claude-2", "--code", "-", stdin=BAD)
        self.assertEqual(rc, 1)
        self.assertIn("That code wasn't accepted (<code>)", out)
        self.done(1)
        self.assertNoTrace("badcode99887", "statepart5678", STATE)
        self.assertNotIn("badcode99887", mails()[-1]["text"])
        self.assertEqual((D2 / ".credentials.json").read_bytes(), old)

    def test_no_link(self):
        (D2 / "fake").write_text("nolink")
        rc, out = run("--account", "claude-2")
        self.assertEqual(rc, 2)
        self.assertIn("OAuth login failed: couldn't reach <link>", out)
        self.done(1)
        self.assertEqual(mails(), [], "the caller was there to be told")
        self.assertNoTrace(STATE)

    def test_a_refreshed_token_is_not_a_login(self):
        run("--account", "claude-2")
        lim = accounts.signin_limit("claude", "claude-2")
        (D2 / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "refreshed", "refreshTokenExpiresAt": int((lim + 5) * 1000)}}))
        time.sleep(1.5)
        self.assertTrue(al.running("claude", "claude-2"), "the same sign-in's limit some seconds later is no success")

    def test_one_at_a_time(self):
        self.assertEqual(run("--account", "claude-2")[0], 0)
        rc, out = run("--account", "claude-2")
        self.assertEqual(rc, 1)
        self.assertIn("ERROR: a login for claude-2 is already running on testhost: one at a time", out)
        self.assertIn(PASTE + " ", out, "with the link that still works")
        self.assertEqual((len(LAUNCHED), len(mails())), (1, 1))
        # a second unit that got past the check ends at the lock
        launch("claude", "claude-2", al.unit_argv("claude", "claude-2", "beef", 1), 1, str(T / "second.log"))
        self.assertEqual(PROCS[-1].wait(30), 1)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(run("--account", "claude")[0], 0, "another account's login is its own")

    def test_dry_run(self):
        before = sorted(str(p) for p in ROOT.rglob("*.jsonl"))
        rc, out = run("--account", "claude-2", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn(f"[dry-run] would run `claude auth login` for claude-2 ({D2}) on testhost", out)
        rc, out = run("--account", "claude-2", "--code", "-", "--dry-run", stdin=GOOD)
        self.assertEqual(rc, 0)
        self.assertIn("nothing read", out)
        self.assertEqual((LAUNCHED, self.calls(), mails()), ([], [], []))
        self.assertEqual(sorted(str(p) for p in ROOT.rglob("*.jsonl")), before)

    def test_refusals(self):
        for argv, want in ((["--account", "codex-b"], f"`CODEX_HOME={HOME}/.codex-2 codex login`"),
                           (["--account", "codex"], "shoal runs no login for codex (only claude, google)"),
                           (["--account", "nope"], "no account 'nope' on this host (claude, claude-2, codex, codex-b, google)"),
                           (["--account", "claude", "--timeout-min", "0"], "1 to 120"),
                           (["--account", "claude", "--code", "-"], "no login is running for claude on testhost")):
            rc, out = run(*argv, stdin=GOOD)
            self.assertEqual(rc, 2, out)
            self.assertIn(want, out)
        rc, out = run("--account", "claude-2", "--code", GOOD)
        self.assertEqual(rc, 2)
        self.assertIn("read from stdin only", out)
        self.assertNotIn("goodcode1234", out, "a code on the command line is refused and not repeated")
        for bad, want in (("https://claude.com/x", "a web address"), ("", "no code on stdin"), ("two words", "not a code")):
            rc, out = run("--account", "claude-2", "--code", "-", stdin=bad)
            self.assertEqual(rc, 2)
            self.assertIn(want, out)
        self.assertEqual((LAUNCHED, self.calls()), ([], []))

    def test_unit_command(self):
        with mock.patch.dict(os.environ, {"SHOAL_NTFY_TOKEN": "sekrit", "ANTHROPIC_API_KEY": "sekrit"}):
            argv = al.systemd_argv("claude", "claude-2", 30, "/x.log")
        self.assertEqual(argv[:6], ["systemd-run", "--user", "--unit", "shoal-login-claude-claude-2", "--collect", "--quiet"])
        self.assertIn("StandardOutput=append:/x.log", argv)
        self.assertIn(f"-ESHOAL_CONFIG={CFG}", argv)
        self.assertNotIn("sekrit", " ".join(argv), "no credential on a unit's command line")

    def test_output_reading(self):
        self.assertEqual(al.find_link("visit: " + PASTE), "", "a link at the very end may still be arriving")
        self.assertEqual(al.find_link("visit: " + PASTE, settled=True), PASTE)
        self.assertEqual(al.find_link("see https://code.claude.com/docs/x and https://evil.example/oauth/authorize \n"), "")
        self.assertEqual(al.find_link("Sign in at:\nhttps://claude.ai/s/short \n"), "https://claude.ai/s/short",
                         "a short link with no OAuth words, by the words before it")
        self.assertEqual(al.find_link(al.plain(f"\x1b]8;;{PASTE}\x07here\x1b]8;;\x07\r\n")), PASTE)
        self.assertEqual((al.callback_port(PASTE), al.callback_port(LOCAL)), (0, 45454))
        self.assertEqual(al.complaint(f"Paste code here if prompted > failed {GOOD}", (GOOD,)), "", "never the echoed prompt")

    def test_google_login_paste_and_signin_recorded(self):
        glink = f"https://accounts.google.com/o/oauth2/auth?client_id=synthetic&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&state={STATE}"
        gcode = "4/0ASynthGoogleAuthCode1234"
        gdir = HOME / ".gemini" / "antigravity-cli"
        gdir.mkdir(parents=True, exist_ok=True)
        (BIN / "agy").write_text(f"""#!{sys.executable}
import json, os, sys
for bad in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY"):
    assert bad not in os.environ, f"{{bad}} leaked into agy login: {{os.environ.get(bad)}}"
assert os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE")
if sys.argv[1:3] == ["login", "--status"]:
    if os.path.exists({str(gdir / 'antigravity-oauth-token-unified')!r}):
        print("Signed in as synthetic@example.com (Google OAuth).", flush=True)
        sys.exit(0)
    print("Error: not signed in; run 'agy login' to sign in", flush=True)
    sys.exit(1)
assert sys.argv[1:3] == ["login", "--no-browser"], sys.argv
print("Open this URL in a browser to sign in with Google:\\n\\n  {glink}\\n", flush=True)
print("Paste the authorization code (or full callback URL) and press Enter:", flush=True)
line = sys.stdin.readline().strip()
if line == {gcode!r}:
    with open({str(gdir / 'antigravity-oauth-token-unified')!r}, "w") as fh:
        json.dump({{"token": {{"expiry": "2099-01-01T00:00:00Z"}}}}, fh)
    print("Signed in.", flush=True)
    sys.exit(0)
print("Error: invalid authorization code", flush=True)
sys.exit(1)
""")
        (BIN / "agy").chmod(0o755)
        try:
            with mock.patch.dict(os.environ, {
                "SSH_CONNECTION": "1.2.3.4 1 5.6.7.8 22",
                "SSH_CLIENT": "1.2.3.4 1 22",
                "SSH_TTY": "/dev/pts/0",
                "GEMINI_API_KEY": "secret",
            }):
                rc, out = run("--account", "google", "--dry-run")
                self.assertEqual(rc, 0, out)
                self.assertIn("`agy login --no-browser`", out)
                rc, out = run("--account", "google")
                self.assertEqual(rc, 0, out)
                self.assertIn(glink, out)
                self.assertIn("`shoal accounts login --account google --code -`", out)
                rc, out = run("--account", "google", "--code", "-", stdin=gcode)
                self.assertEqual(rc, 0, out)
                self.assertIn("account google on testhost: signed in again", out)
                self.assertIsNotNone(accounts.signin_since("google"))
                self.assertFalse(accounts.signed_out("google"))
        finally:
            (BIN / "agy").unlink(missing_ok=True)


class Page(Base):
    def setUp(self):
        super().setUp()
        self.pages = []
        creds(D1, 20)
        p = mock.patch.object(health, "deliver_page", lambda spec, text: self.pages.append(text) or "")
        p.start()
        self.addCleanup(p.stop)
        self.spec = ShoalSpec.load(str(SPEC))

    def test_off_by_default(self):
        health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual((LAUNCHED, self.calls(), len(self.pages)), ([], [], 1))
        self.assertIn("`shoal accounts login --account claude-2` (it mails you the link)", self.pages[0])
        self.assertIn(f"`CLAUDE_CONFIG_DIR={D2} claude auth login`", self.pages[0])


class PageOptedIn(Page):
    page = "login_at_page = true\n"

    def test_off_by_default(self):
        self.assertTrue(accounts.login_at_page_on())

    def test_starts_once_and_carries_the_link(self):
        health.signin_limit_pages(self.spec, {}, True, str(SPEC))
        self.assertEqual((LAUNCHED, self.pages), ([], []), "a dry run starts nothing")
        health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual((len(LAUNCHED), len(self.pages), len(mails())), (1, 1, 1))
        text = mails()[0]["text"]
        self.assertEqual(mails()[0]["kind"], "health")
        self.assertNotIn("https://", self.pages[0], "the page channels never get the link")
        self.assertIn("A sign-in link is in your messages in ", self.pages[0])
        for want in ("account claude-2 on testhost", "(2.5 d)", PASTE + " ", "`shoal accounts login --account claude-2 --code -`",
                     "for a fresh one, on testhost: `shoal accounts login --account claude-2`",
                     f"by hand: `CLAUDE_CONFIG_DIR={D2} claude auth login`"):
            self.assertIn(want, text)
        self.assertNotIn(STATE, Path(accounts.signin_path()).with_name("signin_limit_paged.json").read_text())
        self.reap()
        health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual(len(LAUNCHED), 1)
        creds(D2, 2.5 + 10 / 86400)  # a token refresh writes the same limit some seconds later
        health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual((len(LAUNCHED), len(self.pages)), (1, 1), "the same limit is not paged again")
        rec = Path(accounts.signin_path()).with_name("signin_limit_paged.json")
        doc = json.loads(rec.read_text())
        creds(D2, 0.9)
        doc["claude/claude-2"]["limit"] = accounts.signin_limit("claude", "claude-2")  # the same sign-in, two days on
        rec.write_text(json.dumps(doc))
        health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual((len(LAUNCHED), len(self.pages)), (1, 2), "the 1 day page starts no second login")
        self.assertIn("`shoal accounts login --account claude-2` (it mails you the link)", self.pages[1])

    def test_failed_start_gives_the_command(self):
        (D2 / "fake").write_text("nolink")
        health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual(len(self.pages), 1)
        self.assertIn(f"`CLAUDE_CONFIG_DIR={D2} claude auth login`", self.pages[0])
        self.assertIn("Starting its login failed (", self.pages[0])
        self.assertNotIn("https://", self.pages[0])

    def test_not_while_offline(self):
        with mock.patch.object(health, "user_away", lambda spec: True):
            health.signin_limit_pages(self.spec, {}, False, str(SPEC))
        self.assertEqual((LAUNCHED, len(self.pages)), ([], 1))
        rec = json.loads(Path(accounts.signin_path()).with_name("signin_limit_paged.json").read_text())
        self.assertNotIn("login", rec["claude/claude-2"], "the next page may still start it")

    def test_another_quorum_paging_now(self):
        import fcntl
        health.os.makedirs(os.path.dirname(accounts.signin_path()), exist_ok=True)
        with open(Path(accounts.signin_path()).with_name("signin_limit_paged.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assertEqual(health.signin_limit_pages(self.spec, {}, False, str(SPEC)), [])
        self.assertEqual((LAUNCHED, self.pages), ([], []))


if __name__ == "__main__":
    unittest.main(verbosity=1)
