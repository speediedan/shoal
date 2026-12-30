#!/usr/bin/env python3
"""Provider accounts: several ways to run one provider's CLI on a host.

An account is the provider's CLI with an environment overlay, nothing more. Every provider has an implicit default
account (named after the provider, recorded as "") whose overlay is empty, so a host that declares no account behaves
exactly as before. Extra accounts are declared per host in the host config:

  [accounts.claude-2]
  provider = "claude"
  env = { CLAUDE_CONFIG_DIR = "~/.claude-2" }
  badge = "2"          # optional: the mark on its icon (default: the name's trailing digits, else its index)

SHOAL never inspects, syncs or validates what sits behind an account (whether two accounts share settings is the
operator's business), and it does not enforce a provider's limits: a launch on an account that is not signed in fails
with the provider's own message, like any launch failure. What a CLI has already said about a sign-in is kept for a
while, though, so balancing does not send new sessions to an account it knows cannot sign in (`signed_out`).

What SHOAL does need is where a provider keeps an account's state, to read jobs, transcripts and the daemon roster:
`HOME_VARS` names the variable and its default per provider. A session lives in exactly one account, so a reader finds
it by looking in each account's directory (`job_account`), and only a creation needs the account chosen for it.
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

# provider -> (the variable holding an account's state directory, its default when unset)
HOME_VARS = {"claude": ("CLAUDE_CONFIG_DIR", "~/.claude"), "codex": ("CODEX_HOME", "~/.codex")}
# providers whose CLI takes no config-dir variable (a second account sets HOME; state lives under HOME/<subdir>)
STATE_SUBDIRS = {"google": os.path.join(".gemini", "antigravity-cli")}
# provider -> CLI executable name
CLI_BINS = {"claude": "claude", "codex": "codex", "google": "agy"}
ROW_KEY = "_account"  # the account a listed Claude row came from (absent for the default account)

# Per-provider CLI environment rules shared by every call (turns, watchers, quota reads, keepalive, sign-in
# checks, logins, prune, interactive clients, and view_argv overlays):
#   drop:          variables always stripped (`agy` hides its stored sign-in when SSH_* is set)
#   api_keys:      API key variables stripped unless `allow_api` is True and `config.env(allow_api_env)` is set
#   allow_api_env: config.env(...) name that keeps `api_keys`
#   set:           variables always set
#   no_update:     variables set when `allow_update=False` and dropped when `allow_update=True`
CLI_ENV: dict[str, dict] = {
    "google": {
        "drop": ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"),
        "api_keys": ("GEMINI_API_KEY",),
        "allow_api_env": "AGY_ALLOW_API_KEY",
        "no_update": {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
    },
    "codex": {
        "api_keys": ("OPENAI_API_KEY", "CODEX_API_KEY"),
        "allow_api_env": "CODEX_ALLOW_API_KEY",
    },
    "muse": {
        "api_keys": ("META_API_KEY",),
        "allow_api_env": "MUSE_ALLOW_API_KEY",
        "set": {"MUSE_LOGIN": "0"},
        "no_update": {"MUSE_NO_AUTO_UPDATE": "1"},
    },
}


def cli_bin(provider: str) -> str:
    """The CLI executable name for `provider`."""
    return CLI_BINS.get(provider, provider)


def cli_env_overlay(provider: str, *, allow_update: bool = False, allow_api: bool = True) -> dict[str, str | None]:
    """Per-provider environment overlay (`None` removes a variable, a string sets it) from `CLI_ENV`.
    When `allow_api` is True, the provider's `allow_api_env` config variable may keep its API keys; when False
    (probes, logins), API keys are always dropped. When `allow_update` is True, `no_update` variables are dropped
    so the CLI can self-update between turns."""
    spec = CLI_ENV.get(provider) or {}
    out: dict[str, str | None] = {k: None for k in spec.get("drop") or ()}
    allow_var = spec.get("allow_api_env") or ""
    if not (allow_api and allow_var and config.env(allow_var)):
        for k in spec.get("api_keys") or ():
            out[k] = None
    for k, v in (spec.get("set") or {}).items():
        out[k] = v
    for k, v in (spec.get("no_update") or {}).items():
        out[k] = None if allow_update else v
    return out


def cli_env(provider: str, account: str | None = "", base: dict | None = None, *,
            allow_update: bool = False, allow_api: bool = True, tool_env: bool = True) -> dict[str, str]:
    """Environment for calling `provider`'s CLI: starts from `config.tool_env(base)` (or a copy of `base` /
    `os.environ` when `tool_env=False`), applies `account`'s overlay when `account is not None`, then applies
    `cli_env_overlay` so dropped variables and API keys are removed AFTER the account's own variables."""
    e = config.tool_env(base) if tool_env else dict(os.environ if base is None else base)
    if account is not None:
        apply(provider, account, e)
    for k, v in cli_env_overlay(provider, allow_update=allow_update, allow_api=allow_api).items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    return e


def declared() -> dict[str, dict]:
    """{name: {"provider", "env", "badge"}} from `[accounts.<name>]` in the host config; {} when none. Scalar keys of
    `[accounts]` (its settings, such as `select`) are not accounts."""
    t = config.file_values().get("accounts")
    if not isinstance(t, dict):
        return {}
    out = {}
    for name, v in t.items():
        if isinstance(v, dict) and v.get("provider"):
            env = v.get("env") if isinstance(v.get("env"), dict) else {}
            out[str(name)] = {"provider": str(v["provider"]),
                              "env": {str(k): os.path.expanduser(str(x)) for k, x in env.items() if x not in (None, "")},
                              "badge": str(v.get("badge") or "")}
    return out


def setting(key: str, default: str = "") -> str:
    """A scalar under `[accounts]` (`select`)."""
    t = config.file_values().get("accounts")
    v = t.get(key) if isinstance(t, dict) else None
    return str(v) if isinstance(v, (str, int, float)) and not isinstance(v, bool) else default


def of(provider: str) -> list[str]:
    """The provider's accounts on this host, the default ("") first."""
    return [""] + sorted(n for n, v in declared().items() if v["provider"] == provider)


def several(provider: str) -> bool:
    return len(of(provider)) > 1


def name(provider: str, account: str = "") -> str:
    """How an account is shown: its name, or the provider's for the default."""
    return account or provider


def normalize(provider: str, account: str) -> str:
    """The account to record: "" for the provider's default (named or empty), else a declared account of that
    provider; `auto` is the one the selection policy picks now (`choose`). Raises ValueError for an account this host
    does not declare, or one of another provider."""
    account = (account or "").strip()
    if account == "auto":
        return choose(provider)[0]
    if account in ("", provider, "default"):
        return ""
    d = declared().get(account)
    if d is None:
        have = ", ".join(name(provider, a) for a in of(provider))
        raise ValueError(f"no account {account!r} is declared on this host (`[accounts.{account}]` in "
                         f"{config.config_path()}); {provider} has: {have}")
    if d["provider"] != provider:
        raise ValueError(f"account {account!r} is a {d['provider']} account, not {provider}")
    return account


def provider_of(account: str) -> str:
    return (declared().get(account) or {}).get("provider", "")


def badge(provider: str, account: str = "") -> str:
    """The mark drawn on an account's icon: "" for the default, else its declared badge, its name's trailing digits,
    else its position among the provider's accounts (the default is 1)."""
    if not account:
        return ""
    d = declared().get(account) or {}
    if d.get("badge"):
        return d["badge"]
    m = re.search(r"(\d+)$", account)
    if m:
        return m.group(1)
    accts = of(provider)
    return str(accts.index(account) + 1) if account in accts else "?"


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))
    except (OSError, ValueError):
        return a == b


def env(provider: str, account: str = "", base: dict | None = None) -> dict:
    """The environment a CLI call for this account runs with: `config.tool_env(base)` with the account's overlay. The
    default account of a provider that has others drops any variable naming one of them, so a command run from inside
    another account's session (its CLAUDE_CONFIG_DIR exported) still reaches the default account's sessions."""
    return apply(provider, account, config.tool_env(base))


def apply(provider: str, account: str, e: dict) -> dict:
    """`e` (changed in place and returned) with an account's overlay; for the default account, without the variables
    of the provider's other accounts that name theirs. `e` unchanged when the provider has no declared account."""
    if not several(provider):
        return e
    decl = declared()
    if account:
        e.update((decl.get(account) or {}).get("env") or {})
        return e
    import pwd
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    for a in of(provider)[1:]:
        for k, v in (decl[a].get("env") or {}).items():
            if e.get(k) and _same_path(e[k], v):
                if k == "HOME":
                    e[k] = real_home
                else:
                    e.pop(k)
    return e


def home(provider: str, account: str = "", e: dict | None = None) -> str:
    """The account's state directory for a provider SHOAL reads state from (HOME_VARS or STATE_SUBDIRS), '' otherwise."""
    if provider in HOME_VARS:
        var, dflt = HOME_VARS[provider]
        e = env(provider, account) if e is None else e
        return e.get(var) or os.path.expanduser(dflt)
    if provider in STATE_SUBDIRS:
        if not account and provider == "google":
            over = config.env("AGY_DATA")
            if over:
                return os.path.expanduser(over)
        e = env(provider, account) if e is None else e
        return os.path.join(e.get("HOME") or os.path.expanduser("~"), STATE_SUBDIRS[provider])
    return ""


def homes(provider: str) -> list[tuple[str, str]]:
    """[(account, state directory)] for every account of the provider, the default first; two accounts that resolve to
    one directory are listed once (the first)."""
    out, seen = [], set()
    for a in of(provider):
        h = home(provider, a)
        k = os.path.realpath(h) if h else ""
        if h and k not in seen:
            seen.add(k)
            out.append((a, h))
    return out


def unit_env(e: dict | None = None) -> list[str]:
    """The account selection a job unit gets from the session that starts it: one K=V per provider whose HOME_VARS
    variable is set in `e` (this process's environment). systemd starts a unit without the caller's environment, so a
    provider CLI called in a job would otherwise run on the provider's default account. A path under the home directory
    is written `~/...` (`expand_unit_env` puts the job's host's own home there)."""
    e = os.environ if e is None else e
    home_dir, out = os.path.expanduser("~"), []
    for var, _dflt in HOME_VARS.values():
        v = e.get(var)
        if v:
            out.append(f"{var}={'~' + v[len(home_dir):] if v.startswith(home_dir + os.sep) else v}")
    return out


def expand_unit_env(kvs: list[str], home_dir: str = "") -> list[str]:
    """`kvs` with `~/` in an account variable replaced by `home_dir` (default: this host's home)."""
    home_dir, names = home_dir or os.path.expanduser("~"), {v for v, _ in HOME_VARS.values()}
    return [f"{k}={home_dir}{v[1:]}" if k in names and v.startswith("~/") else f"{k}={v}"
            for k, _, v in (kv.partition("=") for kv in kvs)]


def unit_accounts(kvs: list[str]) -> dict[str, str]:
    """{provider: account name} a job with these K=V spends when it calls that provider's CLI, for the providers with
    more than one account here; a directory no declared account has is shown as it is."""
    e, out = dict(kv.split("=", 1) for kv in expand_unit_env(kvs) if "=" in kv), {}
    for p, (var, _dflt) in HOME_VARS.items():
        if several(p):
            hit = next((a for a, h in homes(p) if _same_path(h, e[var])), None) if e.get(var) else ""
            out[p] = e[var] if hit is None else name(p, hit)
    return out


def job_callers(proc: str = "/proc") -> dict[tuple[str, str], dict[str, int]]:
    """{(provider, account): {job unit: processes}} for the provider CLIs running now inside this host's job units
    (in the jobs slice, or named for a group id; a session's daemon or terminal is neither). Such calls can leave no transcript
    (`claude -p --no-session-persistence`), so a search for sessions does not find them (2026-12-19: 1,000 calls took an
    account with no session on it to its limit)."""
    out: dict[tuple[str, str], dict[str, int]] = {}
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as fh:
                argv = fh.read().decode(errors="replace").split("\0")
            base = [os.path.basename(x) for x in argv[:2]]  # argv[1] too: a CLI started as `node <path>/codex`
            prov = next((p for p, b in CLI_BINS.items() if b in base or b + ".exe" in base), "")
            if not prov:
                continue
            with open(os.path.join(proc, pid, "cgroup")) as fh:
                cg = fh.read()
            unit = re.search(r"/(shoal-[^/]+)\.service", cg)
            if not unit or not ("/shoal-jobs.slice/" in cg or re.search(r"-\d{8}-\d{6}-", unit.group(1))):
                continue
            with open(os.path.join(proc, pid, "environ"), "rb") as fh:
                e = dict(kv.split("=", 1) for kv in fh.read().decode(errors="replace").split("\0") if "=" in kv)
        except OSError:
            continue  # ended meanwhile, or another user's
        if prov in HOME_VARS:
            h = e.get(HOME_VARS[prov][0]) or os.path.expanduser(HOME_VARS[prov][1])
        else:
            h = os.path.join(e.get("HOME") or os.path.expanduser("~"), STATE_SUBDIRS.get(prov, ""))
        acct = next((a for a, d in homes(prov) if _same_path(d, h)), h)  # no declared account: its directory, never the default
        units = out.setdefault((prov, acct), {})
        units[unit.group(1)] = units.get(unit.group(1), 0) + 1
    return out


def find_job(provider: str, job: str, sub: str = "jobs") -> str | None:
    """The account whose state directory holds `<home>/<sub>/<job>` ("" the default's), None when none does."""
    if not job:
        return None
    for a, h in homes(provider):
        if os.path.exists(os.path.join(h, sub, job)):
            return a
    return None


def job_account(provider: str, job: str, sub: str = "jobs") -> str:
    """The account whose state directory holds `<home>/<sub>/<job>` ("" when it is the default's, or none does)."""
    if not job or not several(provider):
        return ""
    return find_job(provider, job, sub) or ""


def env_account(provider: str, e: dict | None = None) -> str:
    """The account an environment selects (the current process's by default): the declared account whose overlay it
    carries, else ""."""
    e = os.environ if e is None else e
    for a in of(provider)[1:]:
        ov = (declared()[a].get("env") or {})
        if ov and all(e.get(k) and _same_path(e[k], v) for k, v in ov.items()):
            return a
    return ""


def describe() -> list[dict]:
    """Every account on this host, per provider: [{provider, account, name, home, exists, badge}] (the default of each
    provider that has a declared account, then the declared ones)."""
    out = []
    provs = sorted({v["provider"] for v in declared().values()})
    for p in provs:
        for a in of(p):
            h = home(p, a)
            out.append({"provider": p, "account": a, "name": name(p, a), "home": h,
                        "exists": bool(h) and os.path.isdir(h), "badge": badge(p, a)})
    return out


# the provider's own sign-in report, where the harness has one (relayed, never enforced)
SIGNIN = {
    "claude": ["claude", "auth", "status"],
    "codex": ["codex", "login", "status"],
    "google": ["agy", "login", "--status"],
}
KEYRING_WARN_RE = re.compile(r"composite_token_storage\.go:\d+\].*falling back to file", re.I)


def _strip_keyring_warn(text: str) -> str:
    return "\n".join(ln for ln in (text or "").splitlines() if not KEYRING_WARN_RE.search(ln)).strip()


def signin(provider: str, account: str = "") -> str:
    """What the provider's CLI says about an account's sign-in, in one line ("" when the provider has no such report)."""
    import json
    import shutil
    import subprocess
    argv = SIGNIN.get(provider)
    if not argv:
        return ""
    e = cli_env(provider, account, allow_update=False, allow_api=(provider != "google"))
    exe = config.harness_which(argv[0]) or shutil.which(argv[0], path=e.get("PATH", ""))
    if not exe:
        return f"{argv[0]} is not on this host's tool path"
    try:
        r = subprocess.run([exe, *argv[1:]], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, env=e)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"no answer ({exc.__class__.__name__})"
    stdout = _strip_keyring_warn(r.stdout)
    out = _strip_keyring_warn((r.stdout or "") + "\n" + (r.stderr or ""))
    try:
        d = json.loads(r.stdout)
        if isinstance(d, dict) and "loggedIn" in d:
            note_signin(provider, account, bool(d.get("loggedIn")), "not signed in", "auth status")
            return (f"signed in as {d.get('email') or '?'} ({d.get('subscriptionType') or d.get('authMethod') or '?'})"
                    if d.get("loggedIn") else "not signed in")
    except ValueError:
        pass
    bad = signed_out_line(out)
    if bad or r.returncode == 0:  # an answer either way; a report that is neither is no reading
        note_signin(provider, account, not bad, bad, "auth status")
    lines = (stdout or out).splitlines()
    return (lines or [f"rc={r.returncode}"])[-1][:160]


def verify_signin(provider: str, account: str = "") -> bool:
    """True when the provider's sign-in probe confirms the account is signed in now."""
    import shutil
    import subprocess
    argv = SIGNIN.get(provider)
    if not argv:
        return False
    e = cli_env(provider, account, allow_update=False, allow_api=(provider != "google"))
    exe = config.harness_which(argv[0]) or shutil.which(argv[0], path=e.get("PATH", ""))
    if not exe:
        return False
    try:
        r = subprocess.run([exe, *argv[1:]], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, env=e)
    except (OSError, subprocess.SubprocessError):
        return False
    out = _strip_keyring_warn((r.stdout or "") + "\n" + (r.stderr or ""))
    return r.returncode == 0 and not signed_out_line(out)


# ---- keeping a sign-in fresh ---------------------------------------------------------------------------------------
# Claude's sign-in is a short access token (about 8 h) and a long refresh token; Google Antigravity's access token lasts
# 1 h and is refreshed by any CLI call (`agy usage --json` costs zero tokens). Only the CLI refreshes an access token,
# and only when it runs. Each provider in KEEPALIVE_PROBES supplies its own lightweight probe so the keepalive pass and
# sign-in watch stay provider-neutral.
KEEPALIVE_ARGV = ["-p", "Reply with exactly: OK", "--model", "claude-haiku-5-5", "--no-session-persistence",
                  "--output-format", "text"]
# the CLI refreshes only a token about to expire (measured 2026-11-17: with 2.5 h left a call used it as it was; expired
# two days, a call refreshed it), so the keepalive acts then: expired, or within minutes. The meter polls every 5 min.
KEEPALIVE_MIN_H = 0.1
# Periodic zero-token keepalive interval (hours) for providers like Google whose token may live in an OS keyring or
# last 1 h: runs `agy usage --json` at least every few hours on every host.
KEEPALIVE_INTERVAL_H = 2.0


def _parse_iso_epoch(val) -> float | None:
    """Parse an ISO-8601 / RFC3339Nano timestamp (or numeric epoch seconds) into epoch seconds (Python 3.10 safe)."""
    import datetime as _dt
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) / 1000.0 if float(val) > 1e12 else float(val)
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # Python 3.10 fromisoformat accepts at most 6 fractional digits
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        d = _dt.datetime.fromisoformat(s)
        return d.timestamp() if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc).timestamp()
    except ValueError:
        return None


def _claude_token_hours(account: str) -> float | None:
    import json
    import time
    try:
        with open(os.path.join(home("claude", account), ".credentials.json")) as fh:
            exp = ((json.load(fh) or {}).get("claudeAiOauth") or {}).get("expiresAt")
        return (float(exp) / 1000 - time.time()) / 3600 if exp else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _google_token_hours(account: str) -> float | None:
    import json
    import time
    try:
        with open(os.path.join(home("google", account), "antigravity-oauth-token-unified")) as fh:
            exp = ((json.load(fh) or {}).get("token") or {}).get("expiry")
        ts = _parse_iso_epoch(exp)
        return (ts - time.time()) / 3600 if ts is not None else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


TOKEN_EXPIRY_READERS = {"claude": _claude_token_hours, "google": _google_token_hours}


def token_hours(provider: str, account: str = "") -> float | None:
    """Hours until an account's stored access token expires (negative: expired); None where it keeps none in its state
    directory (another provider, a keychain, never signed in)."""
    fn = TOKEN_EXPIRY_READERS.get(provider)
    return fn(account) if fn is not None else None


# A Claude sign-in also has a hard limit: its refresh token's `refreshTokenExpiresAt` (about 28 days after the login).
# Past it no call refreshes anything: the CLI says "Login reached its time limit · Please run /login" and every session
# launched on the account dies at start (2026-12-13: a lead relaunched three times into one lapsed overnight, unseen,
# while the keepalive kept renewing nothing). So the limit is read ahead: past it the account is signed out
# (`signin_failure`, source "limit"), and the health quorum pages SIGNIN_WARN_DAYS before it.
SIGNIN_WARN_DAYS = (3.0, 1.0)


def signin_limit(provider: str, account: str = "") -> float | None:
    """When an account's sign-in can no longer be renewed (epoch seconds: Claude's stored `refreshTokenExpiresAt`), or
    None where none is kept (another provider, a keychain, an older CLI, never signed in)."""
    import json
    if provider != "claude":
        return None
    try:
        with open(os.path.join(home(provider, account), ".credentials.json")) as fh:
            exp = ((json.load(fh) or {}).get("claudeAiOauth") or {}).get("refreshTokenExpiresAt")
        return float(exp) / 1000 if exp else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def signin_limit_text(limit: float | None, now: float | None = None) -> str:
    """`sign-in limit 2026-12-14T04:16Z (0.4 d)` ("" without one); `sign-in limit PASSED ...` once it has."""
    import time
    if not limit:
        return ""
    now = time.time() if now is None else now
    at = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(limit))
    days = (limit - now) / 86400
    return f"sign-in limit PASSED {at}" if days <= 0 else f"sign-in limit {at} ({days:.1f} d)"


def keepalive_on() -> bool:
    """`[accounts] keepalive = true`: let the usage meter refresh a Claude account's sign-in when it is about to lapse
    (opt-in: it costs one tiny model call per account about every 8 hours)."""
    t = config.file_values().get("accounts")
    return isinstance(t, dict) and t.get("keepalive") is True


def login_at_page_on() -> bool:
    """`[accounts] login_at_page = true`: the sign-in limit page starts the account's login and carries its link
    (health.signin_limit_pages, account_login.py); off by default."""
    t = config.file_values().get("accounts")
    return isinstance(t, dict) and t.get("login_at_page") is True


def rebalance_on() -> bool:
    """`[accounts] rebalance = true`: the health quorum's automatic restart of a role (past its context limit, at a quiet
    boundary) starts the new session on the account `balance_pick` moves it to, within the role's provider (the same
    pick as the quota handoff, so one never undoes the other), else on the one it had. Every other restart and handoff
    keeps the account unless one is named."""
    t = config.file_values().get("accounts")
    return isinstance(t, dict) and t.get("rebalance") is True


def quota_handoff_on() -> bool:
    """`[accounts] quota_handoff = true`: the health quorum hands a role at a quiet boundary to another account or
    provider when its own nears a 5 h or weekly limit, or carries more than its share (`balance_pick`)."""
    t = config.file_values().get("accounts")
    return isinstance(t, dict) and t.get("quota_handoff") is True


def pinned(slug: str) -> bool:
    """`[accounts] pin`: roles balancing keeps on their own provider (it may still change their account)."""
    t = config.file_values().get("accounts")
    v = t.get("pin") if isinstance(t, dict) else None
    return isinstance(v, list) and slug in [str(x) for x in v]


def pin_of(role) -> str:
    """Why automatic balancing keeps `role` on its provider ("" when it may move it): its own provider pin (an explicit
    `handoff --ecosystem`, recorded on the role in the spec) or `[accounts] pin` naming its slug. A move the operator
    made by hand otherwise lasted only until the next automatic restart (2026-11-25: a role handed to Codex was moved
    back to Claude at its next one)."""
    pin = getattr(role, "provider_pin", None) or {}
    if isinstance(pin, dict) and pin.get("provider"):
        return f"pinned to {pin['provider']} by {pin.get('by') or 'user'} at {pin.get('at') or '?'} ({pin.get('via') or 'handoff'})"
    return "[accounts] pin" if pinned(getattr(role, "slug", "")) else ""


# a role moved for share is not moved for share again sooner (`[accounts] quota_cooldown_min`): 360 since 2026-11-26
# (was 60). Shares follow windows of a day or more, so a share that turns within 6 h is noise, and every share move is
# a fresh session with nothing else to do (about 0.5M cost-eq each, measured). A move off an account near its limit is
# never held by it.
QUOTA_COOLDOWN_MIN = 360


def quota_cooldown_min() -> float:
    try:
        return float(setting("quota_cooldown_min", "") or QUOTA_COOLDOWN_MIN)
    except ValueError:
        return float(QUOTA_COOLDOWN_MIN)


def keepalive_interval_h() -> float:
    """`[accounts] keepalive_interval_h`: periodic keepalive interval in hours for zero-token probes (default 2.0)."""
    return _num_setting("keepalive_interval_h", KEEPALIVE_INTERVAL_H, 0.25, 24.0)


def _keepalive_claude(account: str, min_hours: float) -> str:
    import shutil
    import subprocess
    import tempfile
    before = token_hours("claude", account)
    if before is None:
        return "no stored sign-in to keep"
    if before >= min_hours:
        return f"fresh ({before:.1f} h left)"
    e = env("claude", account)
    exe = config.harness_which("claude") or shutil.which("claude", path=e.get("PATH", ""))
    if not exe:
        return "claude is not on this host's tool path"
    try:
        with tempfile.TemporaryDirectory(prefix="shoal-keepalive-") as d:
            r = subprocess.run([exe, *KEEPALIVE_ARGV], capture_output=True, text=True, timeout=120, env=e, cwd=d,
                               stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"keepalive failed ({exc.__class__.__name__})"
    after = token_hours("claude", account)
    if after is not None and after > max(before, 0) + 0.01:
        note_signin("claude", account, True, "", "keepalive")
        return f"refreshed: {before:.1f} -> {after:.1f} h"
    said = (r.stdout + r.stderr).strip().splitlines()
    if r.returncode == 0 and after is not None and after > 0:
        note_signin("claude", account, True, "", "keepalive")
        return f"still valid ({after:.1f} h left): the CLI refreshes only a token about to expire"
    bad = signed_out_line(r.stdout + r.stderr)
    if bad:  # the CLI's own call says the sign-in is gone: balancing keeps new sessions off it (signed_out)
        note_signin("claude", account, False, bad, "keepalive")
    return f"not refreshed ({bad or (said[-1][:160] if said else f'rc={r.returncode}')}): sign in again " \
           f"(`{signin_remedy('claude', account)}`)"


def _keepalive_google(account: str, min_hours: float) -> str:
    """Refresh Google Antigravity's sign-in through `agy usage --json` (costs zero tokens, validates sign-in,
    and refreshes the 1 h access token whether stored in the OS keyring or in the token file).
    Notes sign-out immediately only when the CLI's output says signed out; any other failure (timeout, network
    error, non-zero exit without sign-out wording) is counted in `signin.json` and only recorded as a failure
    (`kind="refresh_failed"`) on the second consecutive failure."""
    import json
    import shutil
    import subprocess
    import time
    before = token_hours("google", account)
    rec = _signin_doc().get(f"google/{account or ''}")
    last_ka = float(rec.get("keepalive_at") or 0) if isinstance(rec, dict) and rec.get("ok") else 0.0
    pending_retry = isinstance(rec, dict) and int(rec.get("probe_failures") or 0) > 0
    interval_s = keepalive_interval_h() * 3600
    due_by_interval = (time.time() - last_ka) >= interval_s
    if min_hours != float("inf") and not pending_retry and not due_by_interval and before is not None and before >= min_hours:
        return f"fresh ({before:.1f} h left)"
    if min_hours != float("inf") and not pending_retry and not due_by_interval and before is None and last_ka > 0:
        return f"fresh (checked {(time.time() - last_ka) / 3600:.1f} h ago)"
    e = cli_env("google", account, allow_update=True, allow_api=False)
    exe = config.harness_which("agy") or shutil.which("agy", path=e.get("PATH", ""))
    if not exe:
        return "agy is not on this host's tool path"
    try:
        r = subprocess.run([exe, "usage", "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=30, env=e)
    except (OSError, subprocess.SubprocessError) as exc:
        why = f"keepalive failed ({exc.__class__.__name__})"
        n = _note_keepalive_probe_failure("google", account, why)
        return f"refresh failed ({why}; {'1st failure' if n < 2 else f'{n} consecutive failures'})"
    out = _strip_keyring_warn((r.stdout or "") + "\n" + (r.stderr or ""))
    ok = False
    if r.returncode == 0:
        try:
            data = json.loads(r.stdout)
            ok = isinstance(data, dict) and str(data.get("status") or "").upper() == "SUCCESS"
        except ValueError:
            ok = False
    if ok:
        note_signin("google", account, True, "", "keepalive")
        after = token_hours("google", account)
        if before is not None and after is not None:
            return f"refreshed: {before:.1f} -> {after:.1f} h"
        return "ok (via agy usage)"
    bad = signed_out_line(out)
    if bad:
        note_signin("google", account, False, bad, "keepalive")
        return f"not refreshed ({bad}): sign in again (`{signin_remedy('google', account)}`)"
    said = out.splitlines()
    why = said[-1][:160] if said else f"rc={r.returncode}"
    n = _note_keepalive_probe_failure("google", account, why)
    return f"refresh failed ({why}; {'1st failure' if n < 2 else f'{n} consecutive failures'})"


KEEPALIVE_PROBES = {"claude": _keepalive_claude, "google": _keepalive_google}


def keepalive(provider: str, account: str = "", min_hours: float = KEEPALIVE_MIN_H) -> str:
    """Refresh an account's sign-in through its provider's probe in KEEPALIVE_PROBES. Says what it found and did."""
    fn = KEEPALIVE_PROBES.get(provider)
    if fn is None:
        return "no keepalive for this provider"
    return fn(account, min_hours)


def watch_accounts(providers: list[str] | None = None, extra_providers=()) -> list[tuple[str, str]]:
    """Every (provider, account) on this host whose sign-in should be watched or kept alive: declared accounts
    of every provider in SIGNIN, plus default accounts for providers in `providers` (else `pool()` + configured
    `[accounts] watch_signins` + providers in KEEPALIVE_PROBES whose state directory exists on disk)."""
    seen: list[tuple[str, str]] = []
    provs: list[str] = []
    if providers is not None:
        provs.extend(providers)
    else:
        try:
            provs.extend(pool())
        except Exception:  # noqa: BLE001
            pass
        t = config.file_values().get("accounts")
        ws = t.get("watch_signins") if isinstance(t, dict) else None
        if isinstance(ws, list):
            provs.extend(str(x) for x in ws)
        for p in KEEPALIVE_PROBES:
            h = home(p)
            if h and os.path.isdir(h):
                provs.append(p)
    provs.extend(extra_providers)
    for v in declared().values():
        provs.append(v["provider"])
    for p in dict.fromkeys(p for p in provs if p in SIGNIN):
        for a in of(p):
            if (p, a) not in seen:
                seen.append((p, a))
    return seen


def keepalive_pass(providers: list[str] | None = None, extra_providers=()) -> list[str]:
    """Run each due provider keepalive probe on this host (`KEEPALIVE_PROBES`) and return non-empty summaries."""
    out = []
    for p, a in watch_accounts(providers, extra_providers):
        if p not in KEEPALIVE_PROBES:
            continue
        said = keepalive(p, a)
        if not said.startswith(("fresh ", "no stored")):
            out.append(f"{name(p, a)}: {said}")
    return out


# ---- a sign-in that failed ------------------------------------------------------------------------------------------
# A usage reading is not a sign-in. Measured 2026-12-01 on a host with two Claude accounts: the default account's login
# had expired for good (`claude -p` in its config dir: "Failed to authenticate: this login reached its time limit and
# cannot be renewed"; a session launched on it printed only "Login reached its time limit · Please run /login"), yet
# its meter showed a week barely used, so `shoal accounts` named it for a new session, and the health quorum relaunched
# a role whose session had died onto it, which failed; rebalance and the quota handoff had to be turned off by hand.
# So each answer about an account's sign-in that shoal already gets from the CLI is kept (`signin.json` beside the usage
# cache) for SIGNIN_TTL_S: the sign-in report (`shoal accounts --check`), the keepalive's headless call, and the line a
# failed restart ends on. While a failure is kept the account is signed out (`signed_out`): balancing never picks it
# (`rank` marks it; `choose`, `choose_any`, `shares` and `balance_pick` skip it or move a role off it), and a role
# recorded on it relaunches on another account of its provider (`signout_pick`). Only a failure counts: no reading, an
# old one or an unclear answer excludes nothing. A new sign-in (the account's credentials file written after the
# failure) ends it at once, and the health quorum asks the CLI again about a failed account every SIGNIN_RECHECK_S
# (`recheck_signins`: a call refused at sign-in spends no quota), so a failure stays known while it lasts.
SIGNIN_TTL_S = 3600
SIGNIN_RECHECK_S = 1200
# what the CLIs say when a sign-in is gone (never what they say about a usage limit)
SIGNED_OUT = re.compile(r"not (?:signed|logged) in|(?:signed|logged) out|please sign in|cannot be renewed|"
                        r"reached its time limit|failed to authenticate|please run /login|unauthenticated|"
                        r"invalid (?:api key|bearer token|credentials)|"
                        r"(?:oauth )?token (?:has )?(?:expired|been revoked)|login (?:has )?expired|"
                        r"(?:http|status|error)[ :]*401\b|\b401 unauthorized", re.I)  # never a bare 401 (#401 is an issue)
STRONG_SOURCES = ("keepalive", "restart", "login", "usage", "turn")  # a real server call, launch or login; auth status reads local state only
CRED_FILES = {"claude": ".credentials.json", "codex": "auth.json", "google": "antigravity-oauth-token-unified"}
LOGIN_CMD = {"claude": "claude auth login", "codex": "codex login", "google": "agy login --no-browser"}


def signed_out_line(text: str) -> str:
    """The line of a CLI's output that says a sign-in is gone ("" when none does)."""
    for ln in (text or "").splitlines():
        if SIGNED_OUT.search(ln):
            return ln.strip()[:160]
    return ""


def signin_path() -> str:
    import subscription_usage
    return os.path.join(os.path.dirname(str(subscription_usage.cache_path())), "signin.json")


def _signin_doc() -> dict:
    import json
    try:
        with open(signin_path()) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_signin_doc(doc: dict) -> None:
    import json
    p = signin_path()
    config.guard_write(p)
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        tmp = p + f".{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(doc, fh)
        os.replace(tmp, p)
    except OSError:
        pass


def note_signin(provider: str, account: str, ok: bool, why: str, source: str, now: float | None = None, *,
                kind: str = "", probe_failures: int = 0) -> None:
    """Keep what a CLI just said about an account's sign-in, plus when the sign-in was made (`signed_in_at`, so a
    fixed lifetime shows itself on failure) and when the last keepalive succeeded (`keepalive_at`). An answer from
    the sign-in report, which reads only local state, does not clear a failure a real call found within the TTL."""
    import time
    now = time.time() if now is None else now
    k = f"{provider}/{account or ''}"
    doc = _signin_doc()
    prev = doc.get(k) if isinstance(doc.get(k), dict) else {}
    if ok and prev and not prev.get("ok") and prev.get("source") in STRONG_SOURCES and source not in STRONG_SOURCES \
            and now - float(prev.get("at") or 0) < SIGNIN_TTL_S:
        return
    prev_since = prev.get("signed_in_at")
    if ok:
        if source == "login" or (prev and prev.get("ok") is False and prev.get("kind") != "refresh_failed") or not prev_since:
            signed_in_at = now
        else:
            signed_in_at = prev_since
    else:
        signed_in_at = prev_since
    entry: dict = {"ok": bool(ok), "why": "" if ok else (why or "sign-in failed")[:200], "source": source, "at": now}
    if not ok and kind:
        entry["kind"] = kind
    if not ok and probe_failures:
        entry["probe_failures"] = int(probe_failures)
    if signed_in_at:
        entry["signed_in_at"] = signed_in_at
    if ok and source in ("keepalive", "usage", "login"):
        entry["keepalive_at"] = now
    elif prev.get("keepalive_at"):
        entry["keepalive_at"] = prev["keepalive_at"]
    doc[k] = entry
    _write_signin_doc(doc)


def _note_keepalive_probe_failure(provider: str, account: str, why: str, now: float | None = None) -> int:
    """Record a non-sign-out keepalive probe failure in the account's `signin.json` record and return the
    consecutive failure count. If the account is already recorded as signed out (`ok` is False and `kind` is
    not `refresh_failed`), keep that sign-out record untouched until a probe succeeds. Otherwise the first
    failure leaves the account usable (`ok` stays True, no page); the second in a row records a failure with
    `kind='refresh_failed'`."""
    import time
    now = time.time() if now is None else now
    k = f"{provider}/{account or ''}"
    doc = _signin_doc()
    prev = doc.get(k) if isinstance(doc.get(k), dict) else {}
    if prev.get("ok") is False and prev.get("kind") != "refresh_failed":
        return int(prev.get("probe_failures") or 0)
    count = int(prev.get("probe_failures") or 0) + 1
    if count < 2 and prev.get("ok", True):
        entry = dict(prev)
        entry["ok"] = True
        entry["probe_failures"] = count
        entry["probe_error"] = (why or "refresh failed")[:200]
        entry["probe_at"] = now
        doc[k] = entry
        _write_signin_doc(doc)
        return count
    note_signin(provider, account, False, why, "keepalive", now=now, kind="refresh_failed", probe_failures=count)
    return count


def signin_since(provider: str, account: str = "") -> float | None:
    """Epoch seconds when this account's current (or just-failed) sign-in was recorded, or None."""
    rec = _signin_doc().get(f"{provider}/{account or ''}")
    if not isinstance(rec, dict) or not rec.get("signed_in_at"):
        return None
    try:
        return float(rec["signed_in_at"])
    except (TypeError, ValueError):
        return None


def signin_age_text(provider: str, account: str = "", now: float | None = None) -> str:
    """`signed in 2026-12-20T01:50Z (3.2 d ago)` when recorded, else ''."""
    import time
    since = signin_since(provider, account)
    if not since:
        return ""
    now = time.time() if now is None else now
    at = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(since))
    age = max(0.0, now - since)
    return f"signed in {at} ({_dur(age)} ago)"


def _cred_mtime(provider: str, account: str) -> float:
    f, h = CRED_FILES.get(provider), home(provider, account)
    try:
        return os.path.getmtime(os.path.join(h, f)) if f and h else 0.0
    except OSError:
        return 0.0


def signin_failure(provider: str, account: str = "", now: float | None = None) -> dict:
    """The kept failure of an account's sign-in ({why, source, at}), or {} when none is known now: no reading, a
    success, one older than SIGNIN_TTL_S, or one the account's credentials file was written after (a new sign-in)."""
    import time
    now = time.time() if now is None else now
    lim = signin_limit(provider, account)
    if lim is not None and now >= lim:  # read from the stored sign-in itself: no call needed, and it holds until a login
        return {"why": f"{signin_limit_text(lim, now)}: it cannot be renewed", "source": "limit", "at": lim}
    rec = _signin_doc().get(f"{provider}/{account or ''}")
    if not isinstance(rec, dict) or rec.get("ok"):
        return {}
    try:
        at = float(rec.get("at") or 0)
    except (TypeError, ValueError):
        return {}
    if now - at > SIGNIN_TTL_S or _cred_mtime(provider, account) > at:
        return {}
    return rec


def signed_out(provider: str, account: str = "", now: float | None = None) -> str:
    """Why an account is known to be signed out ("" when it is not known to be): what the CLI said, and where."""
    rec = signin_failure(provider, account, now)
    return f"{rec.get('why') or 'sign-in failed'} ({rec.get('source') or '?'})" if rec else ""


def signin_remedy(provider: str, account: str = "") -> str:
    """The command that signs an account in again, in its own state directory."""
    cmd = LOGIN_CMD.get(provider)
    if not cmd:
        return f"sign {name(provider, account)} in again"
    if provider in HOME_VARS:
        var = HOME_VARS[provider][0]
        if account:
            return f"{var}={home(provider, account)} {cmd}"
        return f"env -u {var} {cmd}" if several(provider) else cmd
    if account:
        ov = (declared().get(account) or {}).get("env") or {}
        if ov.get("HOME"):
            return f"HOME={ov['HOME']} {cmd}"
    return cmd


def recheck_signins(providers: list[str] | None = None, probe=None, now: float | None = None) -> list[str]:
    """Ask the CLI again about each account whose kept sign-in failure was read SIGNIN_RECHECK_S ago or more (an account
    with none is not asked): providers in KEEPALIVE_PROBES via their keepalive probe, others via their sign-in report;
    each answer is kept as it is read. `probe(provider, account)` stands in for the CLI. Says what each said."""
    import time
    now = time.time() if now is None else now
    doc = _signin_doc()
    out = []
    for p, a in watch_accounts(providers):
        rec = doc.get(f"{p}/{a}")
        if not isinstance(rec, dict) or rec.get("ok") or now - float(rec.get("at") or 0) < SIGNIN_RECHECK_S:
            continue
        if _cred_mtime(p, a) > float(rec.get("at") or 0):
            continue  # signed in again since: nothing to ask
        if probe is not None:
            said = probe(p, a)
        elif p in KEEPALIVE_PROBES:
            said = keepalive(p, a, float("inf"))
        else:
            said = signin(p, a)
        out.append(f"{name(p, a)}: {said}")
    return out


# ---- quota balance -------------------------------------------------------------------------------------------------
# Spend down (the maintainer, 2026-11-20): as a window nears its limit, use what is left rather than avoid it, and leave
# only at the reserve, a share small enough to restart on another account (`[accounts] reserve_pct`, default 2). An
# account's headroom in one window is its free share above the reserve over the share of the window still to run (at
# least an hour of it, at most all of it): the rate it would have to be used at for that quota not to expire unused at
# the reset. So 30% free with 10 h of a week left (4.7) beats 60% free with 6 days left (0.68): the first loses its
# quota soonest. Its tightest window is its score, so a nearly spent week binds however fresh the 5 h window is. A
# window not started yet (no reset time) is a whole unused one (1 less the reserve). An account with a window at or
# within the reserve, or a reached limit, scores 0 (no new session); one with no fresh reading has no score and is
# ranked last, never chosen. A window that resets within RESET_GRACE_MIN counts as the fresh window it is about to
# become, so a 5 h window close to its reset neither sheds roles nor holds a score down. Until 2026-11-20 the score was
# paced (the free share left at the reset at the rate used so far) and an account "on course to run out" scored 0:
# early heavy use of a 5 h window then made an account ineligible, and on 2026-11-19 both Claude accounts read "no
# room" for hours while claude-2 held 18% of a week that reset 15.8 h later.
RESERVE_PCT = 2.0
RESET_GRACE_MIN = 30
LONG_WINDOW_MIN = 1440  # roles already placed are shared by their windows of a day or more (`headroom(held=True)`)
SELECT = ("balance", "default")


def _num_setting(key: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(setting(key, "") or default)
    except ValueError:
        v = default
    return min(max(v, lo), hi)


def reserve_pct() -> float:
    """`[accounts] reserve_pct`: the percent of a window kept back so a role can restart on another account (default
    2). An account with a window at or within it takes no new session, and its roles move off (`near_limit`)."""
    return _num_setting("reserve_pct", RESERVE_PCT, 0.0, 50.0)


def reset_grace_min() -> float:
    """`[accounts] reset_grace_min`: a window that resets within this many minutes counts as the fresh window it is
    about to become for the roles already on it: they are not moved off it, and it does not hold its score down
    (default 30). A new session still avoids an account whose window is within the reserve now."""
    return _num_setting("reset_grace_min", RESET_GRACE_MIN, 0.0, 300.0)


def _google_quota_bucket(model: str = "") -> str:
    import agy_harness
    return agy_harness.quota_group_for(model)


# Neutral per-provider hook: provider -> callable(model: str) -> usage bucket name (or "" for all buckets).
# Providers with separate per-model quota groups register here; other providers read every bucket unchanged.
QUOTA_BUCKET_HOOKS: dict[str, object] = {
    "google": _google_quota_bucket,
}


def quota_bucket(provider: str, model: str = "") -> str:
    """The usage bucket a `provider` session running `model` (else `[provider_defaults.<provider>]`) draws from,
    or '' when every bucket in the reading applies."""
    prov = provider_of(provider) or provider
    fn = QUOTA_BUCKET_HOOKS.get(prov)
    if fn is None:
        return ""
    m = (model or "").strip() or config.provider_default(prov)[0]
    return str(fn(m) or "")


def in_scope(row: dict, model: str = "") -> bool:
    """Does a usage row bind a session running `model`? One with a `scope` only when the model's name carries it."""
    scope = str(row.get("scope") or "").lower()
    return not scope or scope in str(model or "").lower().split("-")


def _bucket_rows(usage_row: dict, bucket: str = "", model: str = "") -> list[dict]:
    """The rows of a usage reading that bind a session running `model`: its bucket's, less a limit of another model's
    own (`scope`, such as Claude's weekly Fable limit), which binds only a session of that model (with no `model`, the
    provider's default one)."""
    prov = str((usage_row or {}).get("provider") or "")
    rows = [r for r in (usage_row or {}).get("rows") or [] if isinstance(r, dict)]
    if any(r.get("scope") for r in rows):
        runs = model or config.provider_default(provider_of(prov) or prov)[0]
        rows = [r for r in rows if in_scope(r, runs)]
    want = bucket or quota_bucket(prov, model)
    if not want:
        return rows
    return [r for r in rows if r.get("bucket") == want]


def _windows(usage_row: dict, now: float, *, bucket: str = "", model: str = ""):
    """Each window of a usage reading: (name, minutes, percent used, free share, seconds to its reset or None)."""
    for r in _bucket_rows(usage_row, bucket=bucket, model=model):
        for w in r.get("windows") or []:
            try:
                used, minutes = float(w["used_percent"]), float(w.get("minutes") or 0)
                left = None if w.get("resets_at") is None else max(float(w["resets_at"]) - now, 0.0)
            except (KeyError, TypeError, ValueError):
                continue
            yield str(w.get("name") or "?"), minutes, used, max(0.0, 1 - used / 100), left


def headroom(usage_row: dict, now: float, held: bool = False, *,
             bucket: str = "", model: str = "") -> tuple[float | None, str]:
    """(score, its binding window) of one usage reading (subscription_usage.snapshot's row): None when it has no fresh
    reading. `held`: the score that shares out roles already running (`shares`): over the windows of a day or more
    (every window when it reports none), and a window inside its reset grace counts fresh even within the reserve, since
    its roles ride it out. Without it, the score a new session is placed by: every window binds."""
    if not usage_row or usage_row.get("stale") or usage_row.get("error"):
        return None, "no fresh reading"
    for r in _bucket_rows(usage_row, bucket=bucket, model=model):
        if r.get("blocked"):
            return 0.0, f"{r.get('bucket') or '?'}: limit reached"
    res, grace = reserve_pct() / 100, reset_grace_min() * 60
    ws = [w for w in _windows(usage_row, now, bucket=bucket, model=model) if w[1] > 0]
    if held and any(w[1] >= LONG_WINDOW_MIN for w in ws):
        ws = [w for w in ws if w[1] >= LONG_WINDOW_MIN]
    best: tuple[float, str] | None = None
    for wname, minutes, used, free, left in ws:
        span = minutes * 60
        if left is None:  # not started yet: a whole unused window
            if used > 0:
                continue
            h, label = 1 - res, f"{wname} not started"
        else:
            h = max(free - res, 0.0) / max(min(left / span, 1.0), 3600 / span)
            label = f"{wname} {used:g}% used, resets in {_dur(left)}"
            if left <= grace and (held or free > res or left <= 0):
                h, label = max(h, 1 - res), label + " (counted fresh)"
            elif free <= res:
                h, label = 0.0, label + f", within the {reserve_pct():g}% reserve"
        if best is None or h < best[0]:
            best = (h, label)
    return best if best is not None else (None, "no window reported")


def room(usage_row: dict, now: float, *, bucket: str = "", model: str = "") -> float | None:
    """The share of its longest windows an account has left to spend above the reserve (0 to 1), the least over its
    windows of a day or more (every window when it reports none); a window inside its reset grace counts fresh. None
    when it has no fresh reading. `headroom` is a rate (what is left over the time left), so an account a few hours
    before its reset with 1% left scores like a fresh one; this is the amount, which a share move also needs."""
    if not usage_row or usage_row.get("stale") or usage_row.get("error"):
        return None
    for r in _bucket_rows(usage_row, bucket=bucket, model=model):
        if r.get("blocked"):
            return 0.0
    res, grace = reserve_pct() / 100, reset_grace_min() * 60
    ws = [w for w in _windows(usage_row, now, bucket=bucket, model=model) if w[1] > 0]
    if any(w[1] >= LONG_WINDOW_MIN for w in ws):
        ws = [w for w in ws if w[1] >= LONG_WINDOW_MIN]
    vals = [1 - res if left is None or left <= grace else max(free - res, 0.0) for _, _, _, free, left in ws]
    return min(vals) if vals else None


def _dur(s: float) -> str:
    return f"{s / 86400:.1f} d" if s >= 86400 else f"{s / 3600:.1f} h" if s >= 3600 else f"{int(s / 60)} min"


def rank(provider: str, now: float | None = None, snap: list | None = None, *, model: str = "") -> list[dict]:
    """The provider's accounts on this host, best first: [{account, name, score, binding, units, plan, weighted, held,
    near, signout}] from the cached usage readings (no read here: `shoal ui usage --refresh` refreshes them); an account
    with no fresh reading last. `weighted` is the score times units over BASE_UNITS, `held` that of
    `headroom(held=True)`, `signout` why its sign-in is known to have failed ("" when it is not: `signed_out`), which no
    pick takes whatever its reading says."""
    import time
    import subscription_usage
    now = time.time() if now is None else now
    b = quota_bucket(provider, model)
    keys = [usage_key(provider, a) for a in of(provider)]
    rows = {r.get("provider"): r for r in (subscription_usage.snapshot(keys, now=now)["accounts"] if snap is None else snap)}
    out = []
    for a in of(provider):
        row = rows.get(usage_key(provider, a)) or {}
        score, why = headroom(row, now, bucket=b, model=model)
        held = headroom(row, now, held=True, bucket=b, model=model)[0]
        units, plan = capacity(provider, a)
        out.append({"account": a, "name": name(provider, a), "score": score, "binding": why, "units": units,
                    "plan": plan, "weighted": None if score is None else score * units / BASE_UNITS,
                    "held": None if held is None else held * units / BASE_UNITS, "near": near_limit(row, now, bucket=b, model=model),
                    "room": room(row, now, bucket=b, model=model),
                    "signout": signed_out(provider, a)})
    # ties (two fresh 5 h windows bind alike) go to the account whose longer windows lose the most quota unused
    return sorted(out, key=lambda r: (r["weighted"] is None, -(r["weighted"] or 0), -(r["held"] or 0)))


def refresh_readings(collect=None, probe=None) -> str:
    """Refresh this host's cached usage readings when they are due (`subscription_usage.collect`: one host-wide lock and
    the per-account poll interval, so a call between polls reads nothing), for every account balancing may choose among.
    Balancing only reads the cache, and only the UI feeder filled it, which runs on the operator's machine: measured
    2026-11-25, a second host running five roles had no reading for a week, so its health quorum never moved a role off
    an account near its limit, an automatic restart there could only fall back to the default account, and its
    declared accounts' sign-ins were never kept (the meter runs `keepalive` before a read). The health quorum calls this
    once per run on every host with a local role. Nothing is read unless `[accounts] quota_handoff`, `rebalance` or
    `keepalive` is on. An account whose sign-in is known to have failed is asked about again when that is due
    (`recheck_signins`; `probe` stands in for the CLI there). Says what it did."""
    if not (quota_handoff_on() or rebalance_on() or keepalive_on()):
        return ""
    custom_collect = collect is not None
    keys = list(dict.fromkeys(usage_key(p, a) for p in pool() for a in of(p)))
    parts = []
    if keys:
        if collect is None:
            import subscription_usage
            collect = subscription_usage.collect
        collect(keys)
        parts.append(f"usage readings due refreshed ({', '.join(keys)})")
    if keepalive_on() and not custom_collect:
        try:
            kept = keepalive_pass()
            if kept:
                parts.append(f"keepalive: {'; '.join(kept)}")
        except Exception as exc:  # noqa: BLE001 - a keepalive failure never stops the readings
            parts.append(f"keepalive skipped ({exc.__class__.__name__})")
    try:
        again = recheck_signins(probe=probe)
    except Exception as exc:  # noqa: BLE001 - a sign-in check never stops the readings
        again = [f"skipped ({exc.__class__.__name__})"]
    if again:
        parts.append(f"sign-ins checked again: {'; '.join(again)}")
    return "; ".join(parts)


USAGE_KEYS = {"opencode": "opencode-go"}  # a provider whose usage reading has another name


def usage_key(provider: str, account: str = "") -> str:
    """The usage reading of an account (subscription_usage): a declared account by its name, a default by its provider's."""
    return account or USAGE_KEYS.get(provider, provider)


def excluded() -> list[str]:
    """`[accounts] exclude`: providers kept out of balancing (never suggested by `auto`, their default account kept)."""
    t = config.file_values().get("accounts")
    v = t.get("exclude") if isinstance(t, dict) else None
    return [str(x) for x in v] if isinstance(v, list) else []


def pool(providers: list[str] | None = None) -> list[str]:
    """The providers balancing may choose among: those given (else the ones in use on this host, `shoal ui set
    ecosystems`), less `[accounts] exclude`."""
    if providers is None:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
        import ui_status
        providers = ui_status.active_ecosystems()
    out = excluded()
    return [p for p in providers if p not in out]


def choose(provider: str, now: float | None = None, snap: list | None = None, *, model: str = "") -> tuple[str, str]:
    """(account, why) the selection policy picks for a new session on `provider`: `[accounts] select = "balance"` (the
    default) the best-scored eligible account (a score above 0 and not near a limit), `default` the provider's default.
    The default account whenever the provider has one account, is excluded from balancing, or no account has a fresh,
    eligible reading. Never an account known to be signed out while another is not (`signout_pick`)."""
    acct, why = _choose(provider, now, snap, model=model)
    return signout_pick(provider, acct, now, snap, model=model) or (acct, why)


def _choose(provider: str, now: float | None = None, snap: list | None = None, *, model: str = "") -> tuple[str, str]:
    if provider in excluded():
        return "", "excluded from balancing ([accounts] exclude)"
    if not several(provider):
        return "", "one account"
    if setting("select", "balance") not in ("balance",):
        return "", "select = default"
    rows = rank(provider, now, snap, **({"model": model} if model else {}))
    top = next((r for r in rows if r["score"] and not r["near"] and not r["signout"]), None)
    if top is None:
        return "", "no account has a fresh reading with room left: the default"
    out = [r["name"] for r in rows if r["signout"]]
    return top["account"], f"most quota to use before its reset {top['score']:.2g} x {top['units']} units " \
                           f"({top['binding']})" + (f"; signed out: {', '.join(out)}" if out else "")


def signout_pick(provider: str, account: str, now: float | None = None,
                 snap: list | None = None, *, model: str = "") -> tuple[str, str] | None:
    """(account, why) a new session for `account` starts on instead when that account is known to be signed out
    (`signed_out`): another account of the provider that is not, the best-scored with room first, then one with no
    fresh reading (it may start; a session on a signed-out account cannot), never one at its limit or within the
    reserve. None to keep `account`: it is not known to be signed out, or no other account qualifies. This holds
    whatever `select`, `exclude` or `rebalance` say, since none of them can make that session start."""
    if not several(provider):
        return None
    gone = signed_out(provider, account)
    if not gone:
        return None
    rows = [r for r in rank(provider, now, snap, **({"model": model} if model else {}))
            if r["account"] != (account or "") and not r["signout"]]
    to = next((r for r in rows if r["score"] and not r["near"]), None) or \
        next((r for r in rows if r["score"] is None), None)
    if to is None:
        return None
    how = (f"most quota to use before its reset {to['score']:.2g} x {to['units']} units ({to['binding']})"
           if to["score"] else "no fresh reading, and not known to be signed out")
    return to["account"], f"{name(provider, account)} is signed out ({gone}); {to['name']}: {how}"


# below this headroom score (the pace an account can still sustain to its reset, as a fraction of its average pace) a
# relaunch does not start on it: 97.9% of a week used with 1.2 d left scores 0.0056, "open" yet spent within hours
RELAUNCH_FLOOR = 0.05


def relaunch_pick(provider: str, account: str, now: float | None = None,
                  snap: list | None = None, *, model: str = "") -> tuple[str, str] | None:
    """(account, why) a relaunch of a role with no session (unpark) should start on instead of its recorded `account`,
    or None to keep it: only when that account has a fresh reading under RELAUNCH_FLOOR (or near a limit) and the
    selection policy (`choose`) names another at or over it. A fresh session is not a move, so this holds whether or
    not `[accounts] rebalance` is on (measured 2026-11-27: four roles unparked onto an account at 98% of its week, not
    yet "near" under the 2% reserve, each needing a forced handoff within minutes of its boot). An account known to be
    signed out is left first, whatever its reading (`signout_pick`)."""
    moved = signout_pick(provider, account, now, snap, model=model)
    if moved:
        return moved
    if provider in excluded() or not several(provider) or setting("select", "balance") != "balance":
        return None
    rows = rank(provider, now, snap, **({"model": model} if model else {}))
    here = next((r for r in rows if r["account"] == (account or "")), None)
    if here is None or here["score"] is None or (here["score"] >= RELAUNCH_FLOOR and not here["near"]):
        return None
    pick, why = choose(provider, now, snap, model=model)
    to = next((r for r in rows if r["account"] == pick), None)
    if pick == (account or "") or to is None or (to["score"] or 0) < RELAUNCH_FLOOR:
        return None
    return pick, f"{name(provider, account)} has too little left for a new session ({here['near'] or here['binding']}); " \
                 f"{name(provider, pick)}: {why}"


def choose_any(providers: list[str] | None = None, now: float | None = None,
               snap: list | None = None) -> tuple[str, str, str]:
    """(provider, account, why) across the balancing pool (`pool`): the account with the most weighted headroom of any
    provider in it (ties to the one whose longer windows lose the most). ("", "", why) when the pool is empty or no
    account has a fresh reading with room left: the caller then keeps its provider. Never an account known to be
    signed out. `--ecosystem auto` on handoff and add-role."""
    if setting("select", "balance") != "balance":
        return "", "", "select = default"
    best = None
    for p in pool(providers):
        for r in rank(p, now, snap):
            if not r["score"] or r["near"] or r["signout"]:
                continue
            if best is None or (r["weighted"], r["held"] or 0) > (best[2]["weighted"], best[2]["held"] or 0):
                best = (p, r["account"], r)
    if best is None:
        return "", "", "no provider in the pool has a fresh reading with room left"
    p, a, r = best
    return p, a, (f"most capacity-weighted quota to use in the pool ({', '.join(pool(providers))}): {name(p, a)} "
                  f"{r['score']:.2g} x {r['units']} units ({r['binding']})")


# ---- capacity and shares -------------------------------------------------------------------------------------------
# What an account's plan buys, in units where one Claude Max plan is 100: headroom is a share of an account's own
# windows, so comparing a Codex Plus account's with a Claude Max account's needs what each window holds (the
# maintainer's estimates, 2026-11-18: Codex Plus 0.15 to 0.2 of a Claude Max plan per 5 h and per week, Codex Pro about
# 1.25). `[accounts.capacity]` names each account's plan or units, a default account by its provider's name:
#
#   [accounts.capacity]
#   claude = "max"
#   claude-2 = "max"
#   codex = "plus"              # or { plan = "plus", units = 20 }, or a bare number of units
#
# An account with none is BASE_UNITS, so a host that declares nothing compares raw headroom as before.
BASE_UNITS = 100
PLAN_UNITS = {"claude": {"max": 100}, "codex": {"plus": 18, "pro": 125}, "google": {"pro": 20, "ultra": 125}}


def capacity(provider: str, account: str = "") -> tuple[int, str]:
    """(units, plan) of an account from `[accounts.capacity]`: a plan name (PLAN_UNITS), a number of units, or
    {plan, units}; (BASE_UNITS, "") when it names none, or a plan this provider does not have."""
    t = config.file_values().get("accounts")
    cap = t.get("capacity") if isinstance(t, dict) else None
    v = cap.get(name(provider, account)) if isinstance(cap, dict) else None
    plan, units = "", None
    if isinstance(v, dict):
        plan, units = str(v.get("plan") or ""), v.get("units")
    elif isinstance(v, str):
        plan = v
    elif isinstance(v, (int, float)) and not isinstance(v, bool):
        units = v
    if not isinstance(units, (int, float)) or isinstance(units, bool) or units <= 0:
        units = PLAN_UNITS.get(provider, {}).get(plan.lower())
    return (int(round(units)), plan) if units else (BASE_UNITS, plan)


def near_threshold(window: str) -> float:
    """The percent used at which `window` counts as near its limit: 100 less `[accounts] reserve_pct` (98 by default),
    or `[accounts] near_<window>` (`near_5h`, `near_week`) where a config sets one: an explicit override, kept so a
    config written for the old defaults (70 and 85) works as it did."""
    try:
        v = setting(f"near_{window}", "")
        return float(v) if v else 100.0 - reserve_pct()
    except ValueError:
        return 100.0 - reserve_pct()


def near_limit(usage_row: dict, now: float | None = None, *, bucket: str = "", model: str = "") -> str:
    """The window of a usage reading that is near its limit ("week 98.5% used"), a reached limit, or "" for none. A
    window that resets within the grace (`reset_grace_min`) is not near: its roles ride it out."""
    import time
    now = time.time() if now is None else now
    for r in _bucket_rows(usage_row, bucket=bucket, model=model):
        if r.get("blocked"):
            return f"{r.get('bucket') or '?'}: limit reached"
    grace = reset_grace_min() * 60
    for wname, _minutes, used, _free, left in _windows(usage_row or {}, now, bucket=bucket, model=model):
        if used >= near_threshold(wname) and not (left is not None and left <= grace):
            return f"{wname} {used:g}% used"
    return ""


def shares(load: dict, providers: list[str] | None = None, now: float | None = None,
           snap: list | None = None, counts: dict | None = None, *,
           models: dict[str, str] | None = None) -> dict[tuple[str, str], dict]:
    """{(provider, account): {load, roles, share, target, units, weighted, near, open, binding, signout}} over the pool:
    each account's share is its capacity-weighted held headroom (`weighted`: `headroom(held=True)`, over its windows of
    a day or more, so a 5 h window moves roles only at its reserve; at most a fresh window's, its units over BASE_UNITS,
    so an account near its reset with room to spare does not draw every role) over the pool's total, and `target` that
    share of the load on the pool now (`load`: the roles' spend per account, or their count, from `balance_load`;
    `counts`, the roles, for display). `open`: a new session may start there now (its score above 0). An account with no
    fresh reading takes no share and keeps its load; nor does one known to be signed out (`signout`), whose roles
    `balance_pick` moves off as off an account near its limit.

    The cap was `units` until 2026-11-26, against a weighted score in plans (score x units / BASE_UNITS), so it never
    bound: a week with half its quota left a day before its reset scored 3.4 against a fresh week's 0.98, and each
    account's share swung between 3.8 and 7.3 of eleven roles within a day (2026-11-23)."""
    rows = []
    for p in pool(providers):
        m = (models or {}).get(p, "")
        for r in rank(p, now, snap, **({"model": m} if m else {})):
            w = 0.0 if r["held"] is None or r["near"] or r["signout"] else min(r["held"], r["units"] / BASE_UNITS)
            rows.append(((p, r["account"]), w, r))
    total_w = sum(w for _, w, _ in rows)
    n = sum(load.get(k, 0) for k, _, _ in rows)
    out = {}
    for k, w, r in rows:
        share = w / total_w if total_w else 0.0
        out[k] = {"load": load.get(k, 0), "roles": (counts if counts is not None else load).get(k, 0),
                  "share": share, "target": share * n, "units": r["units"],
                  "weighted": w, "near": r["near"], "open": bool(r["score"]) and not r["signout"],
                  "binding": r["binding"], "signout": r["signout"], "room": r.get("room")}
    return out


def role_load(specs: list | None = None) -> dict[tuple[str, str], int]:
    """{(provider, account): roles running on it} over every live shoal the viewer shows (`ui_status.discover`): a role
    with a session counts on its recorded account, whichever host it runs on (an account is named alike on every host)."""
    if specs is None:
        specs = live_specs()
    out: dict[tuple[str, str], int] = {}
    for spec in specs:
        for r in spec.roles:
            if r.session and r.ecosystem:
                k = (r.ecosystem, r.account or "")
                out[k] = out.get(k, 0) + 1
    return out


def preferred(provider: str) -> list[str] | None:
    """`[accounts.prefer] <provider> = [<role slugs>]`: the roles balancing may move onto that provider (shorter items
    suit a small plan: a long one would outlast its window); None when the provider names none (any role)."""
    t = config.file_values().get("accounts")
    v = (t.get("prefer") if isinstance(t, dict) else None) or {}
    roles = v.get(provider) if isinstance(v, dict) else None
    return [str(x) for x in roles] if isinstance(roles, list) else None


# ---- the balancing pick ---------------------------------------------------------------------------------------------
# One picker (`balance_pick`) serves both automatic moves: the quiet-boundary quota handoff and the account a context
# restart starts on (`[accounts] rebalance`). Until 2026-11-26 the restart took the best-scored account (`choose`) and
# the handoff the account under its share, so each undid the other: 88 moves in a week, 55 of them back to the account
# the role had left within 6 h, one quiet role moved 10 times in a day. Now both move a role only off an account near a
# limit, or for share with hysteresis, weighed by spend rather than role count (`balance_load`).
SHARE_MARGIN_PCT = 10  # a share move needs its account over by this share of the pool's load, and to cut that much
SHARE_HOLD_MIN = 30  # ... with its account over by that margin for this long (several quorum runs)
RETURN_FACTOR = 2  # a move back to the account the role left within RETURN_H needs this many margins
RETURN_H = 24
SHARE_OVERRUN = 0.25  # a share move never leaves its destination more than this fraction over its own share
SPEND_WINDOW_H = 24  # a role's spend is its cost-equivalent per day over this many hours (role_spend)
SETTLE_MIN = 15  # after a share move on this host, no other share move here sooner: the specs and readings catch up
SHARE_MIN_ROOM_PCT = 10  # a share move needs its destination to have this much of its long windows left above the reserve


def share_margin_pct() -> float:
    """`[accounts] share_margin_pct` (default 10): the margin of a share move, as a percent of the pool's load."""
    return _num_setting("share_margin_pct", SHARE_MARGIN_PCT, 0.0, 100.0)


def share_min_room_pct() -> float:
    """`[accounts] share_min_room_pct` (default 10): the least of its long windows, in percent above the reserve, an
    account must have left to take a role moved for share."""
    return _num_setting("share_min_room_pct", SHARE_MIN_ROOM_PCT, 0.0, 100.0)


def share_hold_min() -> float:
    """`[accounts] share_hold_min` (default 30): how long an account must stay over its share by the margin."""
    return _num_setting("share_hold_min", SHARE_HOLD_MIN, 0.0, 1440.0)


def spend_window_h() -> float:
    """`[accounts] spend_window_h` (default 24): the hours a role's spend is averaged over (role_spend)."""
    return _num_setting("spend_window_h", SPEND_WINDOW_H, 1.0, 168.0)


def live_specs() -> list:
    """Every live shoal's spec the viewer shows (`ui_status.discover`)."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
    import ui_status
    from roles import ShoalSpec
    specs = []
    for path in ui_status.discover(config.ledger_dir()):
        try:
            specs.append(ShoalSpec.load(path))
        except (OSError, ValueError):
            continue
    return specs


def balance_load(specs: list | None = None, now: float | None = None):
    """(load, counts, per_role, unit) over every live shoal the viewer shows: `load` {(provider, account): the spend of
    the roles running on it, M cost-eq per day} (role_spend), `counts` the roles there, `per_role` {(shoal id, slug):
    the weight each counts with}. A role whose spend is not known weighs as the mean known role; with none known at all
    every role weighs 1 and `unit` is "roles" (a count, as before spend was measured), else "M/day"."""
    if specs is None:
        specs = live_specs()
    try:
        import role_spend
        known = role_spend.weights(specs, now)
    except Exception:  # noqa: BLE001 - no transcripts or cache: balance by count
        known = {}
    vals = [v for v in known.values() if v is not None]
    unit = "M/day" if vals else "roles"
    mean = sum(vals) / len(vals) if vals else 1.0
    load: dict[tuple[str, str], float] = {}
    counts: dict[tuple[str, str], int] = {}
    per: dict[tuple[str, str], float] = {}
    for spec in specs:
        for r in spec.roles:
            if r.session and r.ecosystem:
                k, w = (r.ecosystem, r.account or ""), known.get((spec.sid, r.slug))
                w = (mean if w is None else w) if vals else 1.0
                per[(spec.sid, r.slug)] = w
                load[k] = load.get(k, 0.0) + w
                counts[k] = counts.get(k, 0) + 1
    return load, counts, per, unit


def _amt(x: float, unit: str) -> str:
    return f"{round(x, 1):g}M/day" if unit != "roles" else f"{round(x, 1):g} role{'' if round(x, 1) == 1 else 's'}"


def _share(x: float, unit: str) -> str:
    return f"a {round(x, 1):g}M/day share" if unit != "roles" else f"a {round(x, 1):g}-role share"


def over_accounts(load: dict, providers: list[str] | None = None, now: float | None = None, snap: list | None = None
                  ) -> set[tuple[str, str]]:
    """The accounts over their share by the margin now (`share_margin_pct` of the pool's load): the quorum records since
    when, and `balance_pick` moves a role off one for share only once it has stayed over for `share_hold_min`."""
    plan = shares(load, providers, now, snap)
    m = share_margin_pct() / 100 * sum(v["load"] for v in plan.values())
    return {k for k, v in plan.items() if m > 0 and v["weighted"] > 0 and v["load"] - v["target"] >= m}


def balance_pick(provider: str, account: str, load: dict, pinned: bool = False, providers: list[str] | None = None,
                 now: float | None = None, snap: list | None = None, slug: str = "", *, weight: float = 1.0,
                 counts: dict | None = None, unit: str = "roles", left: tuple | None = None,
                 over_for_min: float | None = None, model: str = "") -> tuple[str, str, str] | None:
    """(provider, account, why) a role on `provider`/`account` should move to now, or None to stay. One rule for the
    quiet-boundary quota handoff and the account a context restart starts on, so neither undoes the other:

    - near a limit (a window within the reserve), or known to be signed out (`signed_out`): off, whatever the role
      spends, to the account furthest under its share that is neither and can take a new session;
    - for share, only with hysteresis. Its account is over its share by the margin (`share_margin_pct` of the pool's
      load; `load` is spend per account from `balance_load`, or role counts) and has been for `share_hold_min`
      (`over_for_min`, from the quorum; None skips that check), and the move cuts the imbalance by the margin too:
      |over here| + |over there|, less both after the move. So the role's own spend (`weight`), its account's excess
      and the destination's shortfall must each be at least half the margin: a quiet, cheap role is never moved for
      share, and no move overshoots so far that a move back would pay. Nor does a move leave the destination more than
      SHARE_OVERRUN over its own share: an account with little of its week left has a small share, and a busy role
      would spend it out. Nor does it go to an account with less than `share_min_room_pct` of its long windows left
      above the reserve, however high its rate-based share reads near its reset. A move back to the account the role left within RETURN_H (`left`, that account's key) needs
      RETURN_FACTOR margins.

    The shares are over the whole pool; `pinned`: only the role's own provider's accounts are destinations; `slug`: a
    provider with `[accounts.prefer]` takes only the roles it names. None when this account has no fresh reading."""
    plan = shares(load, providers, now, snap, counts, models={provider: model} if model else None)
    key = (provider, account or "")
    here = plan.get(key)
    if here is None or (not here["near"] and not here["signout"] and here["weighted"] == 0
                        and here["binding"] == "no fresh reading"):
        return None
    room = [(k, v) for k, v in plan.items() if k != key and v["weighted"] > 0 and v["open"] and not v["near"]
            and not v["signout"]
            and (k[0] == provider if pinned else (k[0] == provider or preferred(k[0]) is None or slug in preferred(k[0])))]
    if not room:
        return None
    if here["near"] or here["signout"]:
        (p, a), v = max(room, key=lambda kv: (kv[1]["target"] - kv[1]["load"], kv[1]["weighted"]))
        off = f"is signed out ({here['signout']})" if here["signout"] else f"is near its limit ({here['near']})"
        return p, a, f"{name(provider, account)} {off}; {name(p, a)} has room " \
                     f"({_amt(v['load'], unit)} of {_share(v['target'], unit)}, {v['units']} units)"
    m = share_margin_pct() / 100 * sum(v["load"] for v in plan.values())
    over = here["load"] - here["target"]
    if m <= 0 or over < m or (over_for_min is not None and over_for_min < share_hold_min()):
        return None
    best = None
    for k, v in room:
        under = v["load"] - v["target"]
        if v.get("room") is not None and v["room"] < share_min_room_pct() / 100:
            # too little of its week left to take a role for share (measured 2026-12-14: both Claude roles moved for
            # share onto an account at 97% of its week with 9 h to its reset, 1% above the reserve, whose rate-based
            # share read 42M/day; the next quorum run, 5 min later, moved both back as near its limit: four restarts)
            continue
        if under + weight > SHARE_OVERRUN * v["target"]:
            # the role alone would overrun the destination's own share (measured 2026-12-08: a 10.2M/day role moved for
            # share onto an account at 97% of its week, whose whole share was 7.5M/day; it was moved back 15 h later as
            # near its limit: two restarts, and the account's last headroom spent)
            continue
        gain = abs(over) + abs(under) - abs(over - weight) - abs(under + weight)
        need = m * (RETURN_FACTOR if left is not None and tuple(left) == k else 1)
        if over >= need and gain >= need - 1e-9 and (best is None or (gain, v["weighted"]) > (best[0], best[2]["weighted"])):
            best = (gain, k, v)
    if best is None:
        return None
    gain, (p, a), v = best
    def carries(v_: dict) -> str:
        return _amt(v_["load"], unit) + (f" ({v_['roles']} roles)" if unit != "roles" else "")
    return p, a, (f"{name(provider, account)} carries {carries(here)} against {_share(here['target'], unit)}; "
                  f"{name(p, a)} {carries(v)} against {round(v['target'], 1):g}; moving this role "
                  f"({_amt(weight, unit)}) cuts the imbalance by {gain:.1f} (margin {m:.1f})")


def settle_path() -> str:
    import subscription_usage
    return os.path.join(os.path.dirname(str(subscription_usage.cache_path())), "balance-moves.json")


def last_share_move() -> str:
    """When this host's last share move was made, by any shoal's quorum ("" for none known)."""
    import json
    try:
        return str(json.load(open(settle_path())).get("at") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def note_share_move(at: str, what: str) -> None:
    import json
    try:
        os.makedirs(os.path.dirname(settle_path()), exist_ok=True)
        tmp = settle_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"at": at, "what": what}, fh)
        os.replace(tmp, settle_path())
    except OSError:
        pass


def cmd_accounts(a) -> int:
    """`shoal accounts`: each provider's accounts on this host (declared ones and the defaults beside them)."""
    import json
    import time
    rows = describe()
    for p in KEEPALIVE_PROBES:  # each keepalive-capable provider's default account (claude always; others when present)
        if not any(r["provider"] == p for r in rows) and (p == "claude" or os.path.isdir(home(p))):
            rows.append({"provider": p, "account": "", "name": p, "home": home(p),
                         "exists": os.path.isdir(home(p)), "badge": ""})
    try:
        balanced = pool()
    except Exception:  # noqa: BLE001 - no viewer settings: the pool rows are a convenience
        balanced = []
    for p in balanced:  # every pool provider's default account, which balancing chooses among too
        if not any(r["provider"] == p for r in rows):
            h = home(p)
            rows.append({"provider": p, "account": "", "name": p, "home": h,
                         "exists": bool(h) and os.path.isdir(h), "badge": ""})
    if getattr(a, "keepalive", False):
        for r in rows:
            if r["provider"] in KEEPALIVE_PROBES:
                print(f"{r['name']}: {keepalive(r['provider'], r['account'], float(getattr(a, 'min_hours', KEEPALIVE_MIN_H)))}")
        return 0
    for r in rows:
        h = token_hours(r["provider"], r["account"])
        r["token_hours"] = round(h, 2) if h is not None else None
    if getattr(a, "check", False):
        for r in rows:
            r["signin"] = signin(r["provider"], r["account"])
            if r["provider"] == "google":
                import agy_harness
                r["daemon"] = agy_harness.daemon_status(r["account"])
    scores = {}
    for p in {r["provider"] for r in rows}:
        try:
            for x in rank(p):
                scores[(p, x["account"])] = x
        except Exception:  # noqa: BLE001 - no usage cache: scores are a convenience
            pass
    for r in rows:
        s = scores.get((r["provider"], r["account"])) or {}
        r["score"], r["binding"] = s.get("score"), s.get("binding", "")
        r["signed_out"] = signed_out(r["provider"], r["account"])
        r["signed_in_at"] = signin_since(r["provider"], r["account"])
        if r["signed_out"]:
            r["remedy"] = signin_remedy(r["provider"], r["account"])
    if getattr(a, "json", False):
        print(json.dumps({"accounts": rows, "select": setting("select", "balance"), "config": config.config_path()}))
        return 0
    if not rows:
        print(f"no accounts declared: each provider runs on its default account ([accounts.<name>] in "
              f"{config.config_path()} adds one)")
        return 0
    for r in rows:
        line = f"{r['provider']:<8} {r['name']:<14} {r['home'] or '-'}" + ("" if r["exists"] or not r["home"] else "  (missing)")
        if r.get("token_hours") is not None:
            line += f"  token {'expired ' + format(-r['token_hours'], '.1f') + ' h ago' if r['token_hours'] < 0 else format(r['token_hours'], '.1f') + ' h left'}"
        if "signin" in r:
            line += f"  {r['signin']}"
        if isinstance(r.get("daemon"), dict):
            line += f"  daemon: {r['daemon'].get('summary') or '?'}"
        lim = signin_limit(r["provider"], r["account"])
        if lim is not None:
            line += f"  {signin_limit_text(lim)}" + ("  SIGN IN AGAIN SOON" if 0 < lim - time.time() <= SIGNIN_WARN_DAYS[0] * 86400 else "")
        else:
            age = signin_age_text(r["provider"], r["account"])
            if age:
                line += f"  {age}"
        units, plan = capacity(r["provider"], r["account"])
        line += f"  {units} units" + (f" ({plan})" if plan else "")
        if r.get("binding"):
            line += f"  headroom {r['score']:.2g} ({r['binding']})" if r["score"] is not None else f"  ({r['binding']})"
        if r.get("signed_out"):  # whatever its meter says, no pick takes it until it signs in again
            line += f"  SIGNED OUT: {r['signed_out']}; no session starts here until `{r['remedy']}`"
        print(line)
    for (p, acct), units in sorted(job_callers().items()):
        print(f"{p}: job units calling it on {name(p, acct)} now: "
              + ", ".join(f"{u} ({n} process{'es' if n > 1 else ''})" for u, n in sorted(units.items())))
    for p in sorted({r["provider"] for r in rows}):
        acct, why = choose(p)
        print(f"{p}: a new session would go to {name(p, acct)} ({why}; [accounts] select = "
              f"{setting('select', 'balance')}, reserve_pct = {reserve_pct():g})")
    try:
        p, acct, why = choose_any()
        print(f"pool {', '.join(pool()) or '(empty)'}" + (f" (excluded: {', '.join(excluded())})" if excluded() else "")
              + f": `--ecosystem auto` would pick {name(p, acct) if p else 'nothing (the current provider stays)'}"
              + (f" ({why})" if p else f" ({why})"))
    except Exception:  # noqa: BLE001 - no usage cache or settings: the pool line is a convenience
        pass
    try:
        load, counts, _per, unit = balance_load()
        for (p, acct), v in sorted(shares(load, counts=counts).items()):
            print(f"  share {name(p, acct)}: {v['roles']} role(s) running"
                  + (f", {v['load']:.1f}M/day spent against a {v['target']:.1f}M/day share" if unit != "roles"
                     else f", {v['target']:.1f} its share")
                  + (f" (near its limit: {v['near']})" if v["near"] else "")
                  + (" (signed out: it takes no share)" if v.get("signout") else ""))
        print(f"  a share move needs its account over by {share_margin_pct():g}% of the pool's load for "
              f"{share_hold_min():g} min and the move to cut that much; a role moved for share stays "
              f"{quota_cooldown_min():g} min")
    except Exception:  # noqa: BLE001 - no specs or usage cache: the share lines are a convenience
        pass
    try:
        import quota_fallback
        for ln in quota_fallback.lines():
            print(ln)
    except Exception:  # noqa: BLE001 - no specs or usage cache: the fallback lines are a convenience
        pass
    return 0
