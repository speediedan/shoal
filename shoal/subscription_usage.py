"""Account quota observations, shared by every shoal and UI pane on this host.

Only account reads are permitted here. No thread/session/turn is created, no
inference endpoint is called, and no credential or raw response is cached.
The UI reads the cache; its feeder refreshes in a background thread every 5 min.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import queue
import sqlite3
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request

import config

PROVIDERS = ("codex", "claude", "muse", "opencode-go", "google")
POLL_S = 300
STALE_S = 900
TIMEOUT_S = 15
MAX_BYTES = 1024 * 1024
CREDENTIAL_KEYS = {
    "claude": "SHOAL_USAGE_CLAUDE_OAUTH_TOKEN",
    "muse": "SHOAL_USAGE_MUSE_DEVICE_TOKEN",
    "opencode-go": "SHOAL_USAGE_OPENCODE_GO_API_KEY",
}
_RUNNING = False
_GUARD = threading.Lock()


class UsageError(Exception):
    """A safe diagnostic: never wrap a credential, server body or argv."""


ACCOUNT_PROVIDERS = ("claude", "codex", "google")  # providers whose declared accounts get a usage row of their own (accounts.py)


def account_key(key):
    """(provider, account) a usage key names: a provider (its default account), or a declared account's name (an
    account of claude, codex or google, read with that account's own credentials). None for anything else."""
    if key in PROVIDERS:
        return key, ""
    import accounts
    prov = accounts.provider_of(key)
    return (prov, key) if prov in ACCOUNT_PROVIDERS else None


def known(key):
    return account_key(key) is not None


def normalize_key(key, data):
    """normalize() for a usage key; an account's own bucket is named after the account (`claude-2`, not `claude`)."""
    prov, acct = account_key(key)
    rows = normalize(prov, data)
    if acct:
        for r in rows:
            if r.get("bucket") == prov:
                r["bucket"] = acct
    return rows


def number(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return None
    return v


def stamp(v):
    if isinstance(v, str):
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d.timestamp() if d.tzinfo else None
        except (ValueError, OverflowError):
            return None
    n = number(v)
    return n if n and n < 253402300800 else None


def text(v, cap=80):
    return "".join(c for c in str(v or "") if c.isprintable())[:cap]


def window(name, used, reset=None, minutes=None):
    n = number(used)
    if n is None:
        raise UsageError("invalid quota percentage")
    return {"name": text(name), "used_percent": n, "resets_at": stamp(reset),
            "minutes": number(minutes)}


def period(minutes):
    return {300: "5h", 10080: "week", 43200: "month"}.get(minutes, f"{minutes}m" if minutes else "window")


def _finer(precise, whole):
    """A provider's finer reading of a percent it also gives rounded: only when the two agree within a point."""
    p, w = number(precise), number(whole)
    return p if p is not None and (w is None or abs(p - w) <= 1) else whole


def claude_rows(data):
    """Claude's answer: the account's own windows, then one row per scoped limit (`scope`: a model family such as
    `fable`, or another surface), which binds only sessions of that model (accounts._bucket_rows). `limits` is the newer
    list; the older `five_hour`, `seven_day` and `seven_day_<scope>` fields are read when it is not there."""
    limits = [x for x in data.get("limits") or [] if isinstance(x, dict)] if isinstance(data.get("limits"), list) else []
    windows, scoped = [], {}
    for key, kind, name, minutes in (("five_hour", "session", "5h", 300), ("seven_day", "weekly_all", "week", 10080)):
        w, new = data.get(key), next((x for x in limits if x.get("kind") == kind), None)
        if isinstance(w, dict):
            fine = w.get("utilization_precise", (new or {}).get("percent_precise"))
            windows.append(window(name, _finer(fine, w.get("utilization")), w.get("resets_at"), minutes))
        elif new:
            windows.append(window(name, _finer(new.get("percent_precise"), new.get("percent")), new.get("resets_at"), minutes))
    extra = data.get("extra_usage") or {}
    if extra.get("is_enabled") is True and extra.get("utilization") is not None:
        windows.append(window("extra month", extra["utilization"], extra.get("resets_at")))
    for x in limits:
        sc = x.get("scope")
        if not isinstance(sc, dict):
            continue
        model = sc.get("model") if isinstance(sc.get("model"), dict) else {}
        surface = sc.get("surface")
        label = text(x.get("scope_key") or model.get("display_name") or model.get("id")
                     or (surface if isinstance(surface, str) else ""), 40).lower()
        name, minutes = {"weekly": ("week", 10080), "session": ("5h", 300)}.get(x.get("group"), (text(x.get("group"), 20) or "window", None))
        if label:
            scoped.setdefault(label, []).append(
                window(name, _finer(x.get("percent_precise"), x.get("percent")), x.get("resets_at"), minutes))
    for key, w in data.items():
        if key.startswith("seven_day_") and isinstance(w, dict) and "utilization" in w and text(key[10:]) not in scoped:
            scoped[text(key[10:])] = [window("week", _finer(w.get("utilization_precise"), w["utilization"]), w.get("resets_at"), 10080)]
    return [{"bucket": "claude", "plan": "subscription", "windows": windows},
            *({"bucket": k, "plan": "limit of its own", "scope": k, "windows": ws} for k, ws in scoped.items())]


def normalize(provider, data):
    """Whitelist provider payloads into one shape. Missing data never becomes zero."""
    rows = []
    if provider == "codex":
        buckets = data.get("rateLimitsByLimitId") or {"codex": data.get("rateLimits") or {}}
        for key, bucket in buckets.items():
            windows = []
            for field in ("primary", "secondary"):
                w = bucket.get(field)
                if isinstance(w, dict):
                    minutes = number(w.get("windowDurationMins"))
                    windows.append(window(period(minutes), w.get("usedPercent"), w.get("resetsAt"), minutes))
            denied = data.get("ordinaryUsageAllowed") is False or bool(bucket.get("rateLimitReachedType")) \
                or bucket.get("spendControlReached") is True
            rows.append({"bucket": text(key), "plan": text(bucket.get("planType")),
                         "windows": windows, "blocked": denied})
    elif provider == "claude":
        rows = claude_rows(data)
    elif provider == "muse":
        if data.get("is_subs_active") is not True:
            raise UsageError("no active subscription on this login")
        usage = data.get("subs_usage")
        if usage is None:
            # an active subscription with no usage block: the server has no use to report in the current
            # windows (Muse's own `muse usage` says `server_sent_no_usage`, "before your first use in a new
            # window"), so this is a known state, shown as unused since the last reset, never a zero
            return [{"bucket": "muse", "plan": text(data.get("subs_tier_name")), "windows": [], "idle": True}]
        if not isinstance(usage, dict):
            raise UsageError("quota omitted by login API; not a measured zero")
        windows = []
        for key, name in (("window", "5h"), ("weekly", "week")):
            w = usage.get(key)
            if not isinstance(w, dict):
                raise UsageError("incomplete subscription quota")
            minutes = w.get("window_duration_mins") if key == "window" else 10080
            windows.append(window(period(minutes) if key == "window" else name,
                                  w.get("used_percent"), w.get("resets_at"), minutes))
        rows.append({"bucket": "muse", "plan": text(data.get("subs_tier_name")), "windows": windows})
    elif provider == "opencode-go":
        usage = data.get("usage") or {}
        windows = []
        for key, name, minutes in (("rolling", "5h", 300), ("weekly", "week", 10080), ("monthly", "month", None)):
            w = usage.get(key)
            if not isinstance(w, dict):
                continue
            used = w.get("usagePercent", w.get("usedPercent", w.get("percent")))
            if used is None:
                amount, limit = number(w.get("used")), number(w.get("limit"))
                used = amount / limit * 100 if amount is not None and limit else None
            reset = w.get("resetAt", w.get("resetsAt"))
            if reset is None and number(w.get("resetInSec")) is not None:
                reset = time.time() + w["resetInSec"]
            windows.append(window(name, used, reset, minutes))
        rows.append({"bucket": "opencode-go", "plan": "Go", "windows": windows})
    elif provider == "google":
        st = data.get("status")
        if st is not None and str(st).upper() != "SUCCESS":
            raise UsageError("Google Antigravity quota read returned non-success status")
        cmd_data = (data.get("command") or {}).get("data") if isinstance(data.get("command"), dict) else data
        groups = (cmd_data or {}).get("groups") if isinstance(cmd_data, dict) else None
        if not isinstance(groups, list):
            raise UsageError("no quota groups reported")

        def _g_rank(g):
            gname = str((g or {}).get("name") or "").lower()
            if "gemini" in gname:
                return (0, "gemini")
            if "claude" in gname or "gpt" in gname or "3p" in gname:
                return (1, "3p")
            return (2, text(gname, 24) or "other")

        w_map = {"5h": ("5h", 300, 0), "five_hour": ("5h", 300, 0),
                 "weekly": ("week", 10080, 1), "week": ("week", 10080, 1),
                 "monthly": ("month", 43200, 2), "month": ("month", 43200, 2)}
        for _ord, bname, _idx, g in sorted((*_g_rank(g), idx, g) for idx, g in enumerate(groups) if isinstance(g, dict)):
            parsed = []
            for b in g.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                rem = number(b.get("remaining_fraction"))
                if rem is None or rem > 1.0:
                    raise UsageError("invalid quota percentage")
                wk = str(b.get("window") or "").lower()
                wname, mins, worder = w_map.get(wk, (text(wk or b.get("id") or "window", 20), None, 9))
                used = round(max(0.0, min(1.0, 1.0 - rem)) * 100.0, 2)
                parsed.append((worder, window(wname, used, b.get("reset_time"), mins)))
            parsed.sort(key=lambda x: x[0])
            if parsed:
                rows.append({"bucket": bname, "plan": text(g.get("name"), 40) or "subscription",
                             "windows": [w for _, w in parsed]})
    if not rows or not any(r["windows"] or r.get("blocked") for r in rows):
        raise UsageError("no quota windows reported")
    return rows


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never forward an account credential to another origin


def http_json(url, token, *, body=None, headers=None):
    if not token:
        raise UsageError("login missing; reconnect this provider")
    h = {"Authorization": "Bearer " + token, "User-Agent": "shoal-usage/0.1", "Accept": "application/json"}
    h.update(headers or {})
    if body is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=TIMEOUT_S) as r:
            raw = r.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise UsageError("quota response too large")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise UsageError("invalid quota response")
        return data
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise UsageError(f"HTTP {e.code}: login rejected; reconnect this provider") from None
        raise UsageError(f"HTTP {e.code}: quota read unavailable") from None
    except (OSError, ValueError):
        raise UsageError("quota read failed (network or JSON)") from None


def read_json(path):
    with open(path) as f:
        return json.load(f)


def codex_read(account=""):
    """A short-lived account RPC, using Codex's own credential renewal. No thread/start. In an account's CODEX_HOME when
    one is named."""
    import accounts
    env = accounts.cli_env("codex", account or None, base=os.environ, allow_update=True, allow_api=False, tool_env=False)
    p = subprocess.Popen([config.harness_which("codex") or "codex", "app-server"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    replies = queue.Queue()

    def reader():
        for line in p.stdout:
            if len(line) > MAX_BYTES:
                continue
            try:
                replies.put(json.loads(line))
            except ValueError:
                pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    def send(d):
        p.stdin.write((json.dumps(d) + "\n").encode())
        p.stdin.flush()

    def call(i, method, params):
        send({"id": i, "method": method, "params": params})
        end = time.monotonic() + TIMEOUT_S
        while time.monotonic() < end:
            try:
                d = replies.get(timeout=min(.2, max(.01, end - time.monotonic())))
            except queue.Empty:
                if p.poll() is not None:
                    break
                continue
            if d.get("id") == i:
                if "error" in d:
                    # the one server message worth naming: the host is signed out (its auth.json gone), which
                    # leaves every Codex turn here failing too, not only this meter (2026-11-18)
                    if "authentication required" in str((d.get("error") or {}).get("message", "")):
                        raise UsageError("Codex is not signed in on this host (`codex login`)")
                    raise UsageError("Codex account quota RPC failed")
                return d.get("result") or {}
        raise UsageError("Codex account quota RPC timed out")

    try:
        call(1, "initialize", {"clientInfo": {"name": "shoal_usage", "version": "0.1"}})
        send({"method": "initialized", "params": {}})
        return call(2, "account/rateLimits/read", {})
    finally:
        if p.poll() is None:
            p.terminate()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p.stdin.close()
        p.stdout.close()
        t.join(timeout=1)


def google_read(account=""):
    """Read Google Antigravity quota through `agy usage --json` (costs zero tokens, requires a valid sign-in,
    and refreshes the 1 h access token). Leaves auto-update allowed so `agy` can update itself between turns."""
    import accounts
    env = accounts.cli_env("google", account, allow_update=True, allow_api=False)
    exe = config.harness_which("agy") or "agy"
    try:
        r = subprocess.run([exe, "usage", "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        raise UsageError("Google Antigravity quota read timed out") from None
    except OSError:
        raise UsageError("agy is not on this host's tool path") from None
    out = (r.stdout or "") + "\n" + (r.stderr or "")
    if r.returncode != 0:
        bad = accounts.signed_out_line(out)
        if bad:
            accounts.note_signin("google", account, False, bad, "usage")
            raise UsageError(f"Google Antigravity is not signed in on this host (`{accounts.signin_remedy('google', account)}`)")
        raise UsageError("Google Antigravity quota read failed")
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise UsageError("invalid Google Antigravity quota response") from None
    if not isinstance(data, dict) or str(data.get("status") or "").upper() != "SUCCESS":
        bad = accounts.signed_out_line(out)
        if bad:
            accounts.note_signin("google", account, False, bad, "usage")
            raise UsageError(f"Google Antigravity is not signed in on this host (`{accounts.signin_remedy('google', account)}`)")
        raise UsageError("Google Antigravity quota read failed")
    accounts.note_signin("google", account, True, "", "usage")
    return data


def go_key():
    root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "opencode"
    db = root / "opencode.db"
    if db.exists():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
            row = c.execute("SELECT value FROM credential WHERE integration_id=? "
                            "AND (active IS NULL OR active=1) ORDER BY time_updated DESC LIMIT 1",
                            ("opencode-go",)).fetchone()
        if row:
            return json.loads(row[0]).get("key", "")
    return (read_json(root / "auth.json").get("opencode-go") or {}).get("key", "")


def credential(provider):
    """Optional, private credential overrides. Parse data, never source a shell file."""
    key = CREDENTIAL_KEYS[provider]
    if os.environ.get(key):
        return os.environ[key]
    path = Path(config.env("USAGE_ENV_FILE") or Path(config.REPO_DIR) / "config/usage.env")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    except OSError:
        raise UsageError("usage credential file unavailable") from None
    with os.fdopen(fd) as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise UsageError("usage credential file must be owner-only (chmod 600)")
        raw = f.read(65537)
    if len(raw) > 65536:
        raise UsageError("usage credential file too large")
    values = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or name.strip() not in CREDENTIAL_KEYS.values():
            raise UsageError("invalid usage credential setting")
        value = value.strip()
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise UsageError("invalid usage credential quoting")
            value = value[1:-1]
        values[name.strip()] = value  # no expansion, escapes, execution or environment mutation
    return values.get(key, "")


def fetch(key):
    provider, acct = account_key(key) or (key, "")
    if provider == "codex":
        return codex_read(acct)
    if provider == "google":
        return google_read(acct)
    if provider == "claude":
        import accounts
        if not credential(provider) or acct:  # an override token is the operator's to keep
            if accounts.keepalive_on():  # about to lapse (or lapsed): the CLI refreshes it first (accounts.keepalive)
                accounts.keepalive("claude", acct, accounts.KEEPALIVE_MIN_H)
        home = Path(accounts.home("claude", acct))
        # the override token is the default account's: another account reads only its own sign-in
        token = (credential(provider) if not acct else "") or \
            (read_json(home / ".credentials.json").get("claudeAiOauth") or {}).get("accessToken", "")
        return http_json("https://api.anthropic.com/api/oauth/usage", token,
                         headers={"anthropic-beta": "oauth-2025-04-20"})
    if provider == "muse":
        home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        token = credential(provider) or (read_json(home / "muse/auth.json").get("providers", {}).get("meta") or {}).get("access_token", "")
        return http_json("https://api.meta.ai/muse-code/key", token, body=b'{"onboard":false}',
                         headers={"x-api-version": "1.0.0"})
    if provider == "opencode-go":
        return http_json("https://opencode.ai/zen/go/v1/usage", credential(provider) or go_key())
    raise UsageError("unsupported subscription provider")


def cache_path():
    root = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")
    return root / f"shoal-ui-{os.getuid()}" / "subscription-usage.json"


def load_cache():
    try:
        d = read_json(cache_path())
        return d if d.get("v") == 1 and isinstance(d.get("accounts"), dict) else {"v": 1, "accounts": {}}
    except (OSError, ValueError, AttributeError):
        return {"v": 1, "accounts": {}}


def read_bridge(bridge, targets):
    """Optional operator-owned fallback reader. Never execute a shell string."""
    if not isinstance(bridge, dict) or not isinstance(bridge.get("command"), list):
        return {}
    try:
        r = subprocess.run(bridge["command"], input=json.dumps({"providers": targets}).encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=30)
        if r.returncode or len(r.stdout) > MAX_BYTES:
            raise ValueError
        data = json.loads(r.stdout)
        return {p: data.get(p) if isinstance(data, dict) else None for p in targets}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {p: None for p in targets}


PEER_TIMEOUT_S = 20


def read_peers(provider):
    """[(server, row)]: `provider`'s reading on each host with a route, read there now from its own account API
    (`ui usage --refresh --no-peers --json`: an account RPC, never a model turn, and `--no-peers` so no host asks
    another in turn). A host that cannot be reached, or answers with anything else, is left out."""
    import routes
    out = []
    for server, r in routes.routes().items():
        try:
            p = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, "ui", "usage", "--providers", provider, "--refresh",
                                                                   "--no-peers", "--json")],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PEER_TIMEOUT_S)
            if p.returncode or len(p.stdout) > MAX_BYTES:
                continue
            for a in json.loads(p.stdout).get("accounts") or []:
                if isinstance(a, dict) and a.get("provider") == provider:
                    out.append((server, with_scoped(a)))
        except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
            continue
    return out


def peer_rows(rows):
    """Another host's normalized rows, whitelisted again: they crossed a process boundary."""
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            raise UsageError("invalid peer reading")
        ws = [dict(window(w.get("name"), w.get("used_percent"), w.get("resets_at"), w.get("minutes")))
              for w in r.get("windows") or [] if isinstance(w, dict)]
        out.append({"bucket": text(r.get("bucket")), "plan": text(r.get("plan")), "windows": ws,
                    **({"blocked": True} if r.get("blocked") is True else {}),
                    **({"idle": True} if r.get("idle") is True else {}),
                    **({"scope": text(r["scope"], 40)} if r.get("scope") else {})})
    return out


def adopt_peer(row, provider, prev, now, peers):
    """Take the freshest direct reading another host holds for an account this host failed to read: only one its own
    account API made (a relayed one could be this host's stale value coming back), observed after the last reading
    here and not in the future. Keeps this host's error as `local_error`, so the meter still says why. True when one
    was taken."""
    if peers is None:
        return False
    best = None
    try:
        got = peers(provider)
    except Exception:  # a peer reader never crashes the feeder
        return False
    if got:  # a peer that answers is polled at the normal rate, not this host's failure backoff
        row["next_poll_at"] = now + POLL_S
    for server, a in got:
        observed = number(a.get("observed_at"))
        if a.get("source") != "account API" or a.get("error") or observed is None or observed > now + 60:
            continue
        if observed <= (number(prev.get("observed_at")) or 0) or (best and observed <= best[1]):
            continue
        try:
            best = (server, observed, peer_rows(a.get("rows")))
        except UsageError:
            continue
    if best is None:
        return False
    server, observed, rows = best
    row.update(rows=rows, known_resets=known_resets(prev, rows), observed_at=observed,
               source=f"{text(server, 40)} account API", local_error=row.get("error", ""), error="",
               next_poll_at=now + POLL_S)
    return True


def collect(providers, *, force=False, fetcher=None, now=None, bridge=None, peers=None):
    """One host-wide lock and per-account TTL, including failures. Cache normalized data only.

    An account this host cannot read (signed out here, an RPC that fails) is read from another host's meter instead:
    `peers(provider)` gives [(server, row)], by default `read_peers` over the `[hosts.*]` routes when the real fetcher
    is used; `peers=False` asks no other host (`ui usage --no-peers`, the form a peer is asked in). The account is the same on every host, so a fresher direct reading there is the account's reading."""
    now = time.time() if now is None else now
    path = cache_path()
    config.guard_write(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return load_cache()
        doc = load_cache()
        direct = fetcher is None or fetcher is fetch  # an injected reader leaves no record of a provider's answer
        fetcher = fetcher or fetch
        fallback = []
        for provider in dict.fromkeys(providers):
            if not known(provider):
                continue
            prev = doc["accounts"].get(provider) or {}
            if not force and now < prev.get("next_poll_at", 0):
                continue
            row = dict(prev, provider=provider, attempted_at=now)
            try:
                raw = fetcher(provider)
                if direct:
                    note_shape(provider, raw, now)
                rows = normalize_key(provider, raw)
                row.update(rows=rows, known_resets=known_resets(prev, rows), observed_at=now,
                           source="account API",
                           error="", local_error="", failures=0, next_poll_at=now + POLL_S)
            except Exception as e:  # credentials, HTTP, CLI and parser failures never crash the feeder
                failures = min(int(prev.get("failures", 0)) + 1, 5)
                row.update(error=str(e) if isinstance(e, UsageError) else "quota read unavailable; check provider login",
                           failures=failures, next_poll_at=now + min(POLL_S * 2 ** (failures - 1), 3600))
                if adopt_peer(row, provider, prev, now, (None if peers is False else peers or (read_peers if fetcher is fetch else None))):
                    pass
                elif provider in (bridge or {}).get("providers", []):
                    fallback.append(provider)
            doc["accounts"][provider] = row
        # Direct account credentials always win. One optional batch covers failed accounts only.
        if fallback:
            bridged = read_bridge(bridge, fallback)
            for provider in fallback:
                row = doc["accounts"][provider]
                try:
                    data = bridged.get(provider)
                    if not isinstance(data, dict) or data.get("error"):
                        raise UsageError("fallback quota reader unavailable")
                    observed = stamp(data.get("observed_at")) if "observed_at" in data else now
                    if observed is None or observed > now + 60:
                        raise UsageError("invalid fallback observation time")
                    row.update(rows=normalize_key(provider, data), observed_at=observed, source="fallback reader",
                               error="", failures=0, next_poll_at=now + POLL_S)
                except Exception:
                    row["error"] += "; fallback quota reader unavailable"
        for provider in dict.fromkeys(providers):
            if provider in doc["accounts"]:
                keep_sample(doc["accounts"][provider])
        tmp = str(path) + f".{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
        os.replace(tmp, path)
        return doc


def note_shape(key, raw, now):
    """Keep the shape of a provider's answer (usage_shape: paths and types, no values). Never stops a reading."""
    try:
        import usage_shape
        usage_shape.observe(account_key(key)[0], key, raw, now)
    except config.TestGuardError:
        raise
    except Exception:  # noqa: BLE001 - the meter comes first
        pass


FIXED_WINDOWS = {"week": 10080}  # windows on a schedule of their own; a 5h one starts at the first use after it ends


def known_resets(prev, rows):
    """{"<bucket>/<window>": {resets_at, minutes}} for the fixed-schedule windows a reading reports, over the ones kept
    before: an idle account (Muse reports nothing before the first use in a window) still has a next reset to show."""
    known = dict((prev or {}).get("known_resets") or {})
    for r in rows or []:
        for w in r.get("windows") or []:
            if w.get("name") in FIXED_WINDOWS and w.get("resets_at") is not None:
                known[f"{r.get('bucket')}/{w['name']}"] = {"resets_at": w["resets_at"], "minutes": w.get("minutes") or FIXED_WINDOWS[w["name"]],
                                                          "used_percent": w.get("used_percent")}
    return known


SAMPLE_MIN_MINUTES = 1440  # the windows sampled: a day or more
SAMPLE_EVERY_S = 600
SAMPLE_KEEP_S = 26 * 3600


def keep_sample(row):
    """Append the row's reading to its `samples` ([{t, w: {"<bucket>/<window>": [used percent, resets at]}}]), at most
    one per SAMPLE_EVERY_S over the last SAMPLE_KEEP_S: how fast an account is being spent (quota_fallback.burn). A
    scoped limit is left out: it is part of the same spending, and rises at its own rate."""
    t = number(row.get("observed_at"))
    if t is None or row.get("error"):
        return
    kept = [s for s in row.get("samples") or [] if isinstance(s, dict) and s.get("t", 0) > t - SAMPLE_KEEP_S]
    if kept and t - kept[-1]["t"] < SAMPLE_EVERY_S:
        return
    w = {f"{r.get('bucket')}/{x.get('name')}": [x["used_percent"], x.get("resets_at")] for r in row.get("rows") or [] if not r.get("scope")
         for x in r.get("windows") or [] if (x.get("minutes") or 0) >= SAMPLE_MIN_MINUTES and x.get("used_percent") is not None}
    if w:
        row["samples"] = kept + [{"t": t, "w": w}]


def samples(provider):
    """The kept readings of one account, oldest first."""
    return list((load_cache()["accounts"].get(provider) or {}).get("samples") or [])


def projected(row, now):
    """The account row with each idle bucket's fixed windows filled in from its known schedule. An idle reading says
    only that nothing was used since the short window began (Muse omits its usage block then), so a fixed window whose
    known reset is still ahead keeps the use last read in it, marked `carried` (2026-11-13: a week at 79% read 0% between
    readings); one whose reset has passed is unused (0%), its reset rolled forward past `now` by whole periods, marked
    `projected`."""
    known = row.get("known_resets") or {}
    out = []
    for r in row.get("rows") or []:
        if r.get("idle") and not r.get("windows"):
            ws = []
            for name in FIXED_WINDOWS:
                k = known.get(f"{r.get('bucket')}/{name}")
                if not k or not k.get("minutes"):
                    continue
                step = float(k["minutes"]) * 60
                t = float(k["resets_at"])
                last = number(k.get("used_percent"))
                if t > now and last is not None:
                    ws.append({"name": name, "used_percent": last, "resets_at": t, "minutes": k["minutes"], "carried": True})
                    continue
                if t <= now:
                    t += step * (math.floor((now - t) / step) + 1)
                ws.append({"name": name, "used_percent": 0, "resets_at": t, "minutes": k["minutes"], "projected": True})
            r = dict(r, windows=ws) if ws else r
        out.append(r)
    return dict(row, rows=out)


def refresh_async(providers, bridge=None):
    global _RUNNING
    if not providers:
        return
    with _GUARD:
        if _RUNNING:
            return
        _RUNNING = True

    def work():
        global _RUNNING
        try:
            collect(providers, bridge=bridge)
        except OSError:
            pass  # an unavailable runtime directory leaves the old, visibly stale reading
        finally:
            with _GUARD:
                _RUNNING = False

    threading.Thread(target=work, daemon=True, name="subscription-usage").start()


def snapshot(providers, *, now=None):
    now = time.time() if now is None else now
    accounts = load_cache()["accounts"]
    out = []
    for provider in dict.fromkeys(providers):
        if not known(provider):
            continue
        row = projected(dict(accounts.get(provider) or {}, provider=provider), now)
        row.pop("samples", None)  # read with samples(): no reader of a snapshot shows them
        observed = row.get("observed_at")
        row["age_s"] = max(0, now - observed) if observed is not None else None
        row["stale"] = bool(row.get("error")) or observed is None or now - observed > STALE_S
        row.setdefault("error", "not collected yet")
        out.append(row)
    return {"accounts": out}


def shown(row):
    """A row the meters show: every one but a scoped limit nobody has used (it stays in `--json`)."""
    return not row.get("scope") or bool(row.get("blocked")) or any(w["used_percent"] > 0 for w in row.get("windows", []))


def severity(account, row):
    if row.get("blocked") or any(w["used_percent"] >= 90 for w in row.get("windows", [])):
        return "critical"
    if account.get("stale") or any(w["used_percent"] >= 70 or
                                   (w.get("resets_at") is not None and w["resets_at"] <= time.time())
                                   for w in row.get("windows", [])):
        return "warning"
    return "ok"


def peer_note(a):
    """`read on <host>; here: <why not>` for a reading another host made."""
    where = str(a.get("source") or "").removesuffix(" account API") or "another host"
    return f"read on {where}; here: " + text(a.get("local_error"), 80)


def reset_text(value):
    if value is None:
        return "reset ?"
    zone = config.tzinfo() or dt.timezone.utc
    d = dt.datetime.fromtimestamp(math.ceil(value / 60) * 60, zone)
    return d.strftime("%b %d %H:%M")


def render_lines(doc, *, color=False):
    """One text line per provider bucket: the form for a terminal too narrow for the table."""
    accounts = doc.get("accounts") or []
    if not accounts:
        return ""
    colors = {"ok": "\x1b[32m", "warning": "\x1b[33m", "critical": "\x1b[31m"}
    zone = config.timezone() if config.tzinfo() else "UTC"
    lines = [f"Subscription usage (used %, resets in {zone}; -- = not reported; ~ = stale)"]
    for a in accounts:
        rows = a.get("rows") or [{"bucket": a["provider"], "windows": []}]
        for r in filter(shown, rows):
            cells = []
            for w in r["windows"]:
                due = w.get("resets_at") is not None and w["resets_at"] <= time.time()
                mark = "~" if a.get("stale") or due else ""
                rt = "unused" if w.get("resets_at") is None and not w["used_percent"] else reset_text(w.get("resets_at"))
                cells.append(f"{w['name']} {mark}{w['used_percent']:g}% ({rt}"
                             + (", refresh due)" if due else ")"))
            label = a["provider"] + ("/" + r["bucket"] if r["bucket"] != a["provider"] else "")
            state = severity(a, r)
            body = f"  {label}: " + ("  ".join(cells) if cells else IDLE_TEXT if r.get("idle") else "? unavailable")
            if cells and r.get("idle"):
                body += ("  (no use in its current short window; the week as last read)" if any(w.get("carried") for w in r["windows"])
                         else "  (unused since its last reset)")
            missing = [n for n in ("5h", "week", "month") if n not in {w["name"] for w in r["windows"]}]
            if cells and missing:
                body += "  " + "/".join(missing) + " --"
            if r.get("blocked"):
                body += "  LIMIT REACHED"
            if a.get("error"):
                body += "  [" + text(a["error"], 100) + "]"
            if a.get("age_s") is not None:
                body += f"  as of {int(a['age_s']) // 60}m ago"
            if a.get("source") == "fallback reader":
                body += "  [fallback]"
            elif a.get("local_error"):
                body += f"  [{peer_note(a)}]"
            lines.append(colors[state] + body + "\x1b[0m" if color else body)
    return "\n".join(lines)


WINDOWS = ("5h", "week", "month")
IDLE_TEXT = "unused since reset"  # a row the server reports no use for in its current windows (not a 0%)
BAR_STEPS = (24, 16, 12, 8, 5, 3)  # bar cells, widest first: the table takes the widest set that fits the terminal
DIM, RESET_CODE = "\x1b[90m", "\x1b[0m"
SEVERITY_CODES = {"ok": "\x1b[32m", "warning": "\x1b[33m", "critical": "\x1b[31m"}


def _bar_glyphs():
    """Block glyphs when the output encoding can carry them, plain ASCII otherwise."""
    enc = getattr(__import__("sys").stdout, "encoding", None) or "ascii"
    try:
        "\u2588\u2591".encode(enc)
        return "\u2588", "\u2591"
    except (UnicodeEncodeError, LookupError):
        return "#", "-"


def bar(percent, cells, glyphs=None):
    """(filled, empty) cell strings for a used percentage: a nonzero reading always shows one filled
    cell and anything under 100 leaves one empty, so the bar never reads as 0 or as a full limit."""
    full, empty = glyphs or _bar_glyphs()
    n = max(1, cells)
    f = int(round(max(0.0, min(100.0, percent)) / 100 * n))
    if percent > 0 and f == 0:
        f = 1
    if percent < 100 and f >= n:
        f = n - 1
    return full * f, empty * (n - f)


def _window_code(pct):
    return SEVERITY_CODES["critical" if pct >= 90 else "warning" if pct >= 70 else "ok"]


def _cell(w, stale, cells, glyphs):
    """Segments (text, colour code) of one window cell: bar, percent, reset time."""
    due = w.get("resets_at") is not None and w["resets_at"] <= time.time()
    mark = "~" if stale or due else ""
    pct = w["used_percent"]
    filled, empty = bar(pct, cells, glyphs)
    code = SEVERITY_CODES["warning"] if (stale or due) and pct < 70 else _window_code(pct)
    rt = "unused" if w.get("resets_at") is None and not pct else reset_text(w.get("resets_at"))
    return [(filled, code), (empty, DIM), (" ", ""), (f"{mark}{pct:g}%".rjust(5), code),
            (" " + rt, "")]


def _age_text(age_s):
    if age_s is None:
        return "?"
    m = int(age_s) // 60
    return f"{m}m ago" if m < 120 else f"{m // 60}h ago"


def _plain(cell):
    return "".join(t for t, _ in cell)


def render_table(doc, *, color=False, width=0, glyphs=None):
    """The overview block: one boxed row per provider bucket with 5h, week and month side by side,
    each a bar, the used percent and the reset time, then when the reading was taken. Returns ""
    when `width` is too narrow for even the shortest bar (use render_lines then)."""
    accounts = doc.get("accounts") or []
    if not accounts:
        return ""
    glyphs = glyphs or _bar_glyphs()
    heads = ["provider", *WINDOWS, "as of"]
    for cells in BAR_STEPS:
        body = []
        for a in accounts:
            for r in filter(shown, a.get("rows") or [{"bucket": a["provider"], "windows": []}]):
                by = {w["name"]: w for w in r["windows"]}
                row = [[(a["provider"] + ("/" + r["bucket"] if r["bucket"] != a["provider"] else ""),
                         SEVERITY_CODES[severity(a, r)])]]
                for i, name in enumerate(WINDOWS):
                    if name in by:
                        row.append(_cell(by[name], a.get("stale"), cells, glyphs))
                    else:
                        row.append([((IDLE_TEXT if r.get("idle") else "? unavailable") if i == 0 and not by else "--", "")])
                row.append([(_age_text(a.get("age_s")), "")])
                body.append(row)
        w = [max([len(h)] + [len(_plain(r[i])) for r in body]) for i, h in enumerate(heads)]
        if not width or sum(w) + 3 * len(w) + 1 <= width:
            break
    else:
        return ""
    zone = config.timezone() if config.tzinfo() else "UTC"
    rule = "+" + "+".join("-" * (x + 2) for x in w) + "+"

    def line(cells_, head=False):
        out = []
        for i, c in enumerate(cells_):
            pad = " " * (w[i] - len(_plain(c)))
            if color and not head:
                out.append("".join(f"{code}{t}{RESET_CODE}" if code and t else t for t, code in c) + pad)
            else:
                out.append(_plain(c) + pad)
        return "| " + " | ".join(out) + " |"

    lines = [f"Subscription usage (used %, resets in {zone}; ~ = stale or refresh due; -- = not reported)", rule,
             line([[(h, "")] for h in heads], head=True), rule, *[line(r) for r in body], rule]
    for a in accounts:  # what a table cell cannot carry: a reached limit, a fallback source, a read error
        for r in a.get("rows") or []:
            if r.get("blocked"):
                lines.append((SEVERITY_CODES["critical"] + f"{a['provider']}: LIMIT REACHED" + RESET_CODE) if color
                             else f"{a['provider']}: LIMIT REACHED")
        extra = ([f"fallback reader"] if a.get("source") == "fallback reader" else []) + \
                ([peer_note(a)] if a.get("local_error") and a.get("source") != "fallback reader" else []) + \
                ([text(a["error"], 100)] if a.get("error") else [])
        if extra:
            lines.append(f"{a['provider']}: " + "; ".join(extra))
    return "\n".join(lines)


def render(doc, *, color=False, width=0):
    """Compact, always-visible overview block, using the same cache in every pane: the table when it
    fits `width` (0 = unconstrained), else one line per provider bucket."""
    return render_table(doc, color=color, width=width) or render_lines(doc, color=color)


SHORT_NAMES = {"opencode-go": "opencode"}
COMPACT_NAMES = {"codex": "cx", "claude": "cl", "muse": "mu", "opencode-go": "oc", "google": "gg"}


def compact_account(key, compact):
    """A declared account's name in the status bar: in full, or compact as its provider's two letters and its badge
    (`cl2`)."""
    if not compact or not account_key(key) or not account_key(key)[1]:
        return key
    import accounts
    prov, acct = account_key(key)
    return COMPACT_NAMES.get(prov, prov) + accounts.badge(prov, acct)


def apart(doc, show):
    """`doc` for the status bars: with `show` off (the UI setting `usage_scoped`), the limit of one model alone (a row with
    a `scope`) leaves an account's `rows` for its `scoped`. A bar draws `rows`; the Usage page and another host's meter
    (`with_scoped`) read both, so nothing is lost, and an app older than this shows the shorter bar too."""
    if show:
        return doc
    out = []
    for a in doc.get("accounts") or []:
        own = [r for r in a.get("rows") or [] if r.get("scope")]
        out.append({**a, "rows": [r for r in a["rows"] if not r.get("scope")], "scoped": own} if own else a)
    return {**doc, "accounts": out}


def with_scoped(row):
    """An account's row as it was read, with what `apart` took out of its `rows`."""
    own = row.get("scoped")
    return {**row, "rows": [*(row.get("rows") or []), *own]} if own and isinstance(own, list) else row


def summary(doc, compact=False):
    """The status-bar quick view: each provider's used percent for 5h, week and month, `-` where a window is
    not reported, e.g. `codex: 4%/23%/- | claude: 10%/87%/- | opencode: 4%/10%/13%`. Only exceptions add
    anything: `~` after the name for a stale reading or a window past its reset, `LIMIT` after the numbers
    for a reached limit, `?` for no reading. Reset times live in the overview table, not here. `compact` is
    the narrow form for a crowded bar: two-letter names and no `%` (`cx 4/23/- cl 10/87/-`)."""
    parts = []
    for a in doc.get("accounts") or []:
        best, due, own = {}, False, []
        for r in a.get("rows", []):
            if r.get("scope"):  # one model's limit is not the account's: here only with `usage_scoped` on (apart)
                top = max((w["used_percent"] for w in r.get("windows", [])), default=0)
                own.append(f" {r['scope']} {round(top)}{'' if compact else '%'}")
                continue
            for w in r.get("windows", []):
                best[w["name"]] = max(best.get(w["name"], 0), w["used_percent"])
                due = due or (w.get("resets_at") is not None and w["resets_at"] <= time.time())
        name = (COMPACT_NAMES if compact else SHORT_NAMES).get(a["provider"]) or compact_account(a["provider"], compact)
        sep, unit = (" ", "") if compact else (": ", "%")
        limit = any(r.get("blocked") for r in a.get("rows", []) if not r.get("scope"))
        idle = any(r.get("idle") for r in a.get("rows", []))
        if not any(n in best for n in WINDOWS):
            parts.append(f"{name}{sep}" + ("LIMIT" if limit else "idle" if idle else "?"))
        else:
            parts.append(f"{name}{'~' if a.get('stale') or due else ''}{sep}"
                         + "/".join(f"{round(best[n])}{unit}" if n in best else "-" for n in WINDOWS)
                         + "".join(own) + (" LIMIT" if limit else ""))
    return (" " if compact else " | ").join(parts)


def cmd_usage(a):
    if getattr(a, "worth", False) or getattr(a, "tokens", None):
        import quota_worth
        return quota_worth.cmd(a)
    import ui_status
    providers = a.providers.split(",") if a.providers else ui_status.usage_providers()
    if any(not known(p) for p in providers):
        print("Supported subscription providers: " + ",".join(PROVIDERS) + " (and each declared claude, codex or google "
              "account, by name: `shoal accounts`)")
        return 1
    if a.refresh:
        collect(providers, force=True, bridge=ui_status.ui_config().get("usage_bridge"),
                peers=False if getattr(a, "no_peers", False) else None)
    doc = snapshot(providers)
    if a.json:
        doc = apart(doc, ui_status.ui_config().get("usage_scoped") in (True, "on"))
    print(json.dumps(doc) if a.json else render(doc, color=ui_status.use_color(), width=ui_status.term_width()) or
          "No subscription providers configured; set usage_providers in the UI settings.")
    return 0
