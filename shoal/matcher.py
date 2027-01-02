#!/usr/bin/env python3
"""Semantic matcher for the board digest (architecture doc §4.1; H8 proposal §2).

A model scores every open board item 0-3 against every lane's declared brief, and
classifies it (workable | needs-maintainer | blocked | parked), in place of affinity
weights. Opt-in per shoal with `features.matcher` (absent: the digest behaves exactly as
before). `live: false` is shadow mode: the semantic ranking is written beside the live
digest for `shoal digest --compare`; `live: true` makes it the ranking roles read.

Transport, measured 2026-09-23:
  - Zen free models refuse direct API calls (`FreeTierError: OpenCode's free tier can
    only be used from within OpenCode`), so free models run through `opencode run`,
    which uses opencode's own login and needs no key;
  - a long prompt passed as the message argument hung 600 s without creating a session,
    so the prompt is always an attached file (`-f <absolute path>`);
  - every run's session is deleted afterwards (`DELETE /api/session/<id>` through OpenChamber's
    server), so the store does not fill up.
The direct OpenAI-compatible API is only the optional paid fallback, keyed by
`SHOAL_MATCHER_API_KEY` in `shoal/.env` (gitignored; created by the maintainer).

Models rotate. Resolution is tiered, cheapest first:
  free  the model that last worked, the configured model and fallbacks, then free models
        discovered from `opencode models opencode` cross-checked against the Zen pricing table;
  go    the OpenCode Go subscription (`go_fallbacks`, opencode's stored login): the first
        PAID tier, a flat monthly fee with usage caps;
  zen   the Zen balance (`paid_fallback`, pay per token, key in shoal/.env).
While a paid tier is active the free tier is re-probed every `free_recheck_min`. A switch is
warned on stderr, recorded as a ledger `system` event, and paged at most once a day.

Results are cached per (item content, lane brief): a quiet board costs no model call.
Private-repository items are sent (maintainer exemption for issue routing, 2026-09-23)
unless the spec sets `private_repos: "withhold"`.
"""
from __future__ import annotations

import datetime
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from ledger import SYSTEM_WRITER  # noqa: E402

from roles import ShoalSpec, data_dir  # noqa: E402

ENV_FILE = os.path.join(HERE, ".env")
PRICING_URL = "https://opencode.ai/docs/zen/"
PROBE_PROMPT = "Reply with the single word ok and nothing else. Do not use any tools."
INSTRUCTION = ("Follow the instructions in the attached file exactly. Do not use any tools. "
               "Reply with the JSON object only.")
CLASSES = ("workable", "needs-maintainer", "blocked", "parked")
DEFAULTS = {
    "backend": "opencode-run",
    "model": "opencode/muse-spark-1.3-contributor-free",
    "fallbacks": ["opencode/space-bunny-free", "opencode/nemotron-3.5-lightning-free"],
    "discover_free": True,
    # paid tiers, tried only after every free route: the OpenCode Go subscription first (flat
    # monthly fee with usage caps; opencode's stored `opencode-go` login, no key file), then the
    # Zen balance (pay per token; `paid_fallback`, keyed from shoal/.env)
    # measured 2026-09-23: both answer in ~5 s and neither trains on prompts (Go privacy table);
    # opencode-go/deepseek-v4-flash needs the workspace's Global-regions setting and, through
    # `opencode run`, hangs silently instead of erroring, so it is not a default
    "go_fallbacks": ["opencode-go/glm-5.3-flash", "opencode-go/kimi-k2.6"],
    "paid_fallback": None,  # {"backend": "openai-compat", "base_url", "model", "key_env"}
    "free_recheck_min": 60,  # while a paid tier is active, re-probe the free tier this often
    "private_repos": "send",  # send | withhold
    "chunk": 40,
    "timeout_s": 600,
    "probe_timeout_s": 60,  # a healthy probe answers in ~5 s; a refused route can hang silently
    "stale_hours": 24,
    "live": False,
}
EXCERPT = 300


class Unavailable(RuntimeError):
    """The model cannot serve this route (rotated out, free tier refused, no funds, auth)."""


class Limited(Unavailable):
    """The account's free usage limit: every free model refuses until `until` (epoch; 0: the refusal gave no time)."""

    def __init__(self, text: str, until: float = 0.0):
        super().__init__(text)
        self.until = until


class Transient(RuntimeError):
    """A timeout or an unclassified failure: skip this run, keep the model."""


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def config(spec: ShoalSpec) -> dict | None:
    """The merged matcher config, or None when the shoal has not opted in."""
    m = (spec.features or {}).get("matcher")
    if not m:
        return None
    return dict(DEFAULTS, **(m if isinstance(m, dict) else {}))


def key_urls() -> list[str]:
    """Where this host may send its matcher key: `[matcher] base_urls` in the host config, never the group's settings, which
    whoever can push to the ledger repository can change."""
    import config as _config
    v = _config.file_values().get("matcher") or {}
    urls = v.get("base_urls") if isinstance(v, dict) else None
    return [str(u).rstrip("/") + "/" for u in urls if str(u).startswith("https://")] if isinstance(urls, list) \
        else ["https://opencode.ai/"]


def mdir(sid: str) -> str:
    return os.path.join(data_dir(sid), "matcher")


def load_env(path: str = ENV_FILE) -> dict[str, str]:
    """KEY=VALUE lines from the gitignored shoal/.env; os.environ wins over the file."""
    out: dict[str, str] = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    out.update({k: v for k, v in os.environ.items() if k.startswith("SHOAL_")})
    return out


def opencode_bin() -> str:
    # systemd timer units carry a bare PATH: search the configured tool PATH too, then the installer's location
    import config
    return (shutil.which("opencode") or shutil.which("opencode", path=config.tool_env()["PATH"])
            or os.path.expanduser("~/.opencode/bin/opencode"))


def _h(*parts) -> str:
    return hashlib.sha1("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:16]


def item_hash(it: dict) -> str:
    return _h(it.get("title", ""), ",".join(sorted(it.get("labels") or [])), it.get("excerpt", "")[:EXCERPT],
              ",".join(it.get("blocked_by") or []), it.get("status", ""))


def lanes(spec: ShoalSpec) -> dict[str, str]:
    """Roles scored by the matcher: workers with a declared brief, never the aux lane."""
    out = {}
    for r in spec.roles:
        if r.fill in ("self", "assigned") and not getattr(r, "aux", False):
            brief = (r.working_context() or {}).get("brief", "").strip()
            if brief:
                out[r.slug] = brief
    return out


# ---- transports ----------------------------------------------------------------

def _classify(text: str) -> type[RuntimeError]:
    t = text.lower()
    if any(k in t for k in ("timed out", "timeout")):
        return Transient
    return Unavailable


def refusal(sid: str, workdir: str) -> dict:
    """The error of a session's newest failed assistant message, {} when there is none or the server does not answer.
    `session send --last-assistant` leaves such a message out: a refused call read `no reply ({"type": "idle"})`
    (measured 2026-12-27: that was the free tier's usage limit, HTTP 429, with the time it ends)."""
    try:
        from backends import openchamber_api
        code, body = openchamber_api("GET", f"/api/session/{sid}/message", directory=workdir)
        msgs = body.get("data") if isinstance(body, dict) else body
        if code != 200 or not isinstance(msgs, list):
            return {}
        failed = [m for m in msgs if isinstance(m, dict) and m.get("type") == "assistant" and isinstance(m.get("error"), dict)]
        return max(failed, key=lambda m: (m.get("time") or {}).get("created") or 0)["error"] if failed else {}
    except Exception:  # noqa: BLE001 - the reason of a failed call never fails another way
        return {}


def refused(model: str, err: dict, now: float | None = None) -> RuntimeError:
    """The exception for a refusal(): Limited for the account's free usage limit, else as _classify reads it."""
    body = json.dumps(err.get("response") or "")
    text = f"{model}: HTTP {err.get('status') or '?'} {str(err.get('message') or err.get('type') or '')[:120]}"
    if re.search(r"Free(Usage)?Limit|free usage limit", body + str(err.get("message")), re.I):
        wait = err.get("retryAfterMs")
        now = time.time() if now is None else now
        until = now + wait / 1000 if isinstance(wait, (int, float)) and wait > 0 else 0.0
        return Limited(f"{model}: HTTP {err.get('status') or 429} the account's free usage limit"
                       + (time.strftime(", until %H:%MZ", time.gmtime(until)) if until else ""), until)
    return _classify(text)(text)


def openchamber_bin() -> str:
    # systemd timer units carry a bare PATH: search the configured tool PATH too
    import config
    return (shutil.which("openchamber") or shutil.which("openchamber", path=config.tool_env()["PATH"])
            or os.path.expanduser("~/.bun/bin/openchamber"))


PROMPT_INLINE_MAX = 100_000  # Linux caps one argv string at 128 KiB


def call_opencode(model: str, prompt: str, workdir: str, timeout: float, usage: dict | None = None) -> str:
    """One model call through the OpenChamber-managed opencode server; returns the reply text.

    opencode 2's own CLI (`opencode run`, `models`, `session`) starts a second server on the same
    store, and that server's startup recovery aborts the steps other sessions have in flight
    ("Step interrupted", then "The server restarted while you were working"). Measured
    2026-09-27: every digest run interrupted the one lane mid-step, six times in an hour. So the
    matcher never starts its own server: it creates a session on the server OpenChamber runs and
    sends the prompt there (`openchamber session create/send --wait --last-assistant --json`).

    `usage`, when given, receives what the reply reports about its own spend before the session is deleted: the
    assistant message's `cost` (USD) and `tokens`, when present (absent keys mean the route did not report them)."""
    os.makedirs(workdir, exist_ok=True)
    workdir = os.path.abspath(workdir)
    oc = openchamber_bin()
    title = f"shoal-matcher-{int(time.time() * 1000)}"

    def run(argv, t):
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=t, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise Transient(f"{model}: timed out after {t:g}s") from exc
        except OSError as exc:
            raise Unavailable(f"openchamber not runnable: {exc}") from exc

    r = run([oc, "session", "create", "--dir", workdir, "--title", title, "--json"], 60)
    try:
        sid = json.loads(r.stdout)["sessionId"]
    except (ValueError, KeyError, TypeError) as exc:
        raise _classify(r.stderr or r.stdout)(f"{model}: session create failed: "
                                              f"{(r.stderr or r.stdout).strip()[-200:]}") from exc
    if len(prompt) <= PROMPT_INLINE_MAX:
        message = f"{INSTRUCTION}\n\n{prompt}"
    else:  # too long for one argv string: the session reads it from its own directory
        with open(os.path.join(workdir, "prompt.md"), "w") as fh:
            fh.write(prompt)
        message = f"{INSTRUCTION}\n\nThe input is in the file prompt.md in your working directory: read it first."
    try:
        r = run([oc, "session", "send", "--session", sid, "--dir", workdir, "--model", model, "--wait",
                 "--timeout", str(max(30, int(timeout))), "--last-assistant", "--json", "--prompt", message],
                timeout + 30)
        try:
            replied = bool((json.loads(r.stdout).get("lastAssistantMessage") or {}).get("text"))
        except (ValueError, AttributeError):
            replied = False
        err = {} if replied else refusal(sid, workdir)  # read before the session goes
    finally:
        delete_session(sid, workdir)
    try:
        d = json.loads(r.stdout)
    except ValueError as exc:
        raise _classify(r.stderr or r.stdout)(f"{model}: rc={r.returncode} "
                                              f"{(r.stderr or r.stdout).strip()[-200:]}") from exc
    last = d.get("lastAssistantMessage") or {}
    if usage is not None:
        for k in ("cost", "tokens"):
            if last.get(k) is not None:
                usage[k] = last[k]
    text = last.get("text") or ""
    if not text and err:
        raise refused(model, err)
    if d.get("status") != "ok" or not text:
        why = json.dumps(last.get("error") or d.get("error") or d.get("sessionStatus") or d)[:200]
        raise _classify(why)(f"{model}: no reply ({why})")
    return text


def delete_session(sid: str, workdir: str) -> None:
    """Delete a matcher run's session once its reply is in (or the send failed): one session per run would otherwise
    pile up in the store and in every listing (63 of them were found 2026-11-01). Through OpenChamber's server
    (`DELETE /api/session/<id>`), never the opencode CLI; a failure is reported on stderr and never fails the run
    (`shoal prune-incarnations --matcher` sweeps leftovers)."""
    try:
        from backends import openchamber_api
        code, body = openchamber_api("DELETE", f"/api/session/{sid}", directory=workdir)
        if code >= 300 and code != 404:
            print(f"matcher: session {sid} not deleted (HTTP {code} {str(body)[:80]})", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"matcher: session {sid} not deleted ({str(exc)[:120]})", file=sys.stderr)


def call_openai(base_url: str, model: str, key: str, prompt: str, timeout: float) -> str:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                       "temperature": 0}).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "shoal-matcher/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
    except urllib.error.HTTPError as exc:
        msg = exc.read().decode("utf-8", "replace")[:200]
        raise (Transient if exc.code >= 500 and "upstream request failed" not in msg.lower() else Unavailable)(
            f"{model}: HTTP {exc.code} {msg}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise Transient(f"{model}: {exc}") from exc
    if d.get("error"):
        raise Unavailable(f"{model}: {str(d['error'])[:200]}")
    return d["choices"][0]["message"]["content"]


# ---- model resolution ------------------------------------------------------------

def _state_path(sid: str) -> str:
    return os.path.join(mdir(sid), "state.json")


def load_state(sid: str) -> dict:
    try:
        with open(_state_path(sid)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(sid: str, st: dict) -> None:
    os.makedirs(mdir(sid), exist_ok=True)
    tmp = _state_path(sid) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh, indent=1)
    os.replace(tmp, _state_path(sid))


def pricing_table(url: str = PRICING_URL, timeout: float = 30) -> dict[str, bool]:
    """{normalized model name: free?} for every row of the Zen pricing table (free: its Input column reads `Free`).
    A model that is listed with a price is paid: a row stays when a model stops being free."""
    req = urllib.request.Request(url, headers={"User-Agent": "shoal-matcher/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        t = r.read().decode("utf-8", "replace")
    i = t.lower().find('id="pricing"')
    out: dict[str, bool] = {}
    for row in re.findall(r"<tr>(.*?)</tr>", t[i if i >= 0 else 0:], re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        if len(cells) >= 2 and cells[0]:
            out[re.sub(r"\s+", "-", cells[0].lower())] = cells[1].lower() == "free"
    return out


def pricing_free_names(url: str = PRICING_URL, timeout: float = 30) -> set[str]:
    """Normalized names of the Zen pricing rows whose Input column reads `Free`."""
    return {n for n, free in pricing_table(url, timeout).items() if free}


FREE_CACHE_S = 6 * 3600  # the pricing table is read at most this often by free_pricing


def free_pricing(cache_path: str, max_age_s: float = FREE_CACHE_S, now: float | None = None) -> tuple[dict, str]:
    """(the pricing table, the fetch error or ""), cached in `cache_path` for `max_age_s`. A failed fetch never
    blocks: the cached table is returned whatever its age ({} when there is none)."""
    now = time.time() if now is None else now
    try:
        with open(cache_path) as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        cached = {}
    if cached.get("table") and now - float(cached.get("ts") or 0) < max_age_s:
        return cached["table"], ""
    try:
        table = pricing_table()
        if not table:
            raise ValueError("no pricing rows")
    except Exception as exc:  # noqa: BLE001 - the cached answer stands
        return cached.get("table") or {}, f"pricing table unreadable ({str(exc)[:120]})"
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
    with open(cache_path + ".tmp", "w") as fh:
        json.dump({"ts": now, "table": table}, fh)
    os.replace(cache_path + ".tmp", cache_path)
    return table, ""


def model_free(model: str, table: dict) -> bool | None:
    """By the Zen pricing table alone: True free, False listed with a price (it stopped being free), None not in the
    table (unknown)."""
    return table.get(model.split("/", 1)[-1].lower())


MODELS_CACHE_S = 6 * 3600  # `opencode models` is listed at most this often by opencode_models_cached


def opencode_models(timeout: float = 60) -> list[str]:
    """Every model id `opencode models` lists (`<provider>/<model>`, one per line). Raises on failure."""
    r = subprocess.run([opencode_bin(), "models"], capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    ids = [x.strip() for x in r.stdout.splitlines() if re.fullmatch(r"[\w.-]+/\S+", x.strip())]
    if r.returncode or not ids:
        raise RuntimeError(f"opencode models rc={r.returncode}: {(r.stderr or r.stdout).strip()[-120:]}")
    return ids


def opencode_models_cached(cache_path: str, max_age_s: float = MODELS_CACHE_S,
                           now: float | None = None) -> tuple[set[str] | None, str]:
    """(the listed model ids, the listing error or ""), cached in `cache_path`. A failed listing never blocks: the
    cached one is returned whatever its age, or None when there is none (the listing check is then skipped)."""
    now = time.time() if now is None else now
    try:
        with open(cache_path) as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        cached = {}
    if cached.get("ids") and now - float(cached.get("ts") or 0) < max_age_s:
        return set(cached["ids"]), ""
    try:
        ids = opencode_models()
    except Exception as exc:  # noqa: BLE001 - the cached answer stands
        return (set(cached["ids"]) if cached.get("ids") else None), f"model listing failed ({str(exc)[:120]})"
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
    with open(cache_path + ".tmp", "w") as fh:
        json.dump({"ts": now, "ids": ids}, fh)
    os.replace(cache_path + ".tmp", cache_path)
    return set(ids), ""


def _day_start(date: str) -> float | None:
    try:
        return datetime.datetime.strptime(str(date)[:10], "%Y-%m-%d").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def free_status(model: str, now: float, free_until: dict, listed: set[str] | None, table) -> tuple[bool | None, str]:
    """(free? True | False | None unknown, why) by three cheap signals, in order: a configured end date
    (`free_until[model]`, not free from 00:00Z that day), the id no longer listed by `opencode models`, and for an
    `opencode/` id the Zen pricing table (`table()`, called only then). A listed id with a `-free` suffix and no end
    date passed counts as free."""
    end = _day_start(free_until.get(model, "")) if free_until.get(model) else None
    if end is not None and now >= end:
        return False, f"its free period ended {free_until[model]}"
    if listed is not None and model not in listed:
        return False, "`opencode models` no longer lists it"
    if model.startswith("opencode/"):
        z = model_free(model, table())
        if z is not None:
            return z, "the Zen pricing table " + ("lists it free" if z else "lists a price")
    if model.split("/", 1)[-1].lower().endswith("-free"):
        return True, "listed, -free, no end date passed"
    return None, "unknown"


def free_replacement(model: str, prefer: list[str], cache_path: str, now: float | None = None,
                     free_until: dict | None = None, models_cache: str = "") -> dict:
    """Is `model` still free, and if not, which model replaces it? The reusable check for any free-model user.
    Returns {"model", "free" (True | False | None unknown), "why", "replacement" ("" when free, unknown or none
    found), "error"}. Signals (free_status): `free_until` end dates, the `opencode models` listing (cached in
    `models_cache`, default beside `cache_path`), and the Zen pricing table (cached in `cache_path`, fetched only for
    an `opencode/` id). The replacement is the first candidate that passes the same checks as free: `prefer` (the
    caller's configured order), then listed `-free` ids, then the pricing table's free rows as `opencode/<name>`. An
    unknown model is not replaced. No fetch or listing failure blocks: each falls back to its cache."""
    now = time.time() if now is None else now
    free_until = dict(free_until or {})
    listed, lerr = opencode_models_cached(models_cache or os.path.join(os.path.dirname(cache_path) or ".",
                                                                       "opencode_models.json"), now=now)
    memo: dict = {}

    def table() -> dict:
        if "t" not in memo:
            memo["t"], memo["err"] = free_pricing(cache_path, now=now)
        return memo["t"]

    st, why = free_status(model, now, free_until, listed, table)
    out = {"model": model, "free": st, "why": why, "replacement": ""}
    if st is False:
        cands = [m for m in prefer if m != model]
        cands += sorted(m for m in (listed or ()) if m.split("/", 1)[-1].lower().endswith("-free"))
        if any(m.startswith("opencode/") for m in [model] + cands) or not listed:
            cands += sorted(f"opencode/{n}" for n, f in table().items() if f)
        out["replacement"] = next((m for m in dict.fromkeys(cands)
                                   if m != model and free_status(m, now, free_until, listed, table)[0] is True), "")
    out["error"] = "; ".join(e for e in (lerr, memo.get("err", "")) if e)
    return out


def discover_free(warn) -> list[str]:
    """Free Zen models: the pricing table's free rows, as `opencode/<id>`. The opencode CLI is not
    asked (`opencode models` would start a second server on the live store; see call_opencode)."""
    try:
        free = pricing_free_names()
    except Exception as exc:  # noqa: BLE001
        warn(f"model discovery failed: pricing page unreadable ({exc})")
        return []
    return sorted(f"opencode/{n}" for n in free)


TIERS = ("free", "go", "zen")


def tier_of(route: dict) -> str:
    """free: a Zen free model through opencode; go: the Go subscription; zen: the Zen balance."""
    if route.get("tier"):
        return route["tier"]
    if route.get("backend") == "openai-compat":
        return "zen"
    return "go" if str(route.get("model", "")).startswith("opencode-go/") else "free"


def _age_min(ts: str) -> float:
    try:
        t = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return float("inf")
    return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() / 60


def candidates(c: dict, st: dict, env: dict, warn, stage: str, recheck: bool = False) -> list[dict]:
    """Routes for one resolution stage, in order:
      first       the route that last answered, unless it is a paid tier and the periodic
                  free-tier recheck is due (then the free tier gets its chance first);
      free        the configured model and fallbacks;
      discovered  free models from `opencode models opencode` x the Zen pricing table;
      go          the Go subscription (`go_fallbacks`);
      zen         the Zen balance (`paid_fallback`, when its key is present)."""
    out: list[dict] = []

    def add(route: dict) -> None:
        if route.get("model") and route not in out:
            out.append(route)

    if stage == "first":
        if st.get("active") and not recheck:
            add(st["active"])
    elif stage == "free":
        add({"backend": c["backend"], "model": c["model"]})
        for m in c.get("fallbacks") or []:  # "opencode/<id>" or {"backend", "model", ...}
            add(dict(m) if isinstance(m, dict) else {"backend": "opencode-run", "model": m})
    elif stage == "discovered" and c.get("discover_free"):
        for m in discover_free(warn):
            add({"backend": "opencode-run", "model": m})
    elif stage == "go":
        for m in c.get("go_fallbacks") or []:
            add(dict(m, tier="go") if isinstance(m, dict) else {"backend": "opencode-run", "model": m, "tier": "go"})
    elif stage == "zen":
        pf = c.get("paid_fallback") or None
        if pf and env.get(pf.get("key_env", "SHOAL_MATCHER_API_KEY")):
            add({"backend": pf.get("backend", "openai-compat"), "model": pf["model"], "tier": "zen",
                 "base_url": pf.get("base_url", "https://opencode.ai/zen/v1"),
                 "key_env": pf.get("key_env", "SHOAL_MATCHER_API_KEY")})
    return out


def call(route: dict, prompt: str, sid: str, timeout: float, env: dict) -> str:
    if route["backend"] == "opencode-run":
        return call_opencode(route["model"], prompt, os.path.join(mdir(sid), "run"), timeout)
    if route["backend"] == "openai-compat":
        key = env.get(route.get("key_env", "SHOAL_MATCHER_API_KEY"), "")
        if not key:
            raise Unavailable(f"{route['model']}: no {route.get('key_env')} in {ENV_FILE}")
        if not str(route["base_url"]).startswith(tuple(key_urls())):
            raise Unavailable(f"{route['model']}: this host sends its key to {', '.join(key_urls())} only, not to "
                              f"{route['base_url']} (host config `[matcher] base_urls`)")
        return call_openai(route["base_url"], route["model"], key, prompt, timeout)
    if route["backend"] == "command":  # tests: a local executable reads the prompt on stdin
        import config as _config
        if not _config.env("MATCHER_COMMAND"):
            raise Unavailable("the backend `command` runs only where the host's own environment allows it "
                              "(SHOAL_MATCHER_COMMAND=1): the settings that name it come with every pull")
        p = subprocess.run(route["model"], shell=True, input=prompt, capture_output=True, text=True,
                           timeout=timeout)
        if p.returncode != 0:
            raise _classify(p.stderr)(f"{route['model']}: rc={p.returncode} {p.stderr.strip()[-200:]}")
        return p.stdout
    raise Unavailable(f"unknown matcher backend {route['backend']!r}")


def resolve(spec: ShoalSpec, c: dict, st: dict, env: dict, notes: list[str]) -> dict | None:
    """The first route that answers the probe, cheapest tier first; records a switch. None
    when nothing answers."""
    tried: set[str] = set()
    act = st.get("active")
    recheck = bool(act) and tier_of(act) != "free" and _age_min(st.get("free_checked", "")) >= c["free_recheck_min"]
    if recheck:
        st["free_checked"] = now_iso()
        notes.append(f"free-tier recheck (active route is the {tier_of(act)} tier)")
    for stage in ("first", "free", "discovered", "go", "zen"):
        for route in candidates(c, st, env, notes.append, stage, recheck):
            key = f"{route['backend']}:{route['model']}"
            if key in tried:
                continue
            tried.add(key)
            try:
                if "ok" not in call(route, PROBE_PROMPT, spec.sid, c["probe_timeout_s"], env).lower():
                    raise Unavailable(f"{route['model']}: probe reply was not `ok`")
            except (Unavailable, Transient) as exc:
                notes.append(f"skip {key}: {str(exc)[:160]}")
                continue
            prev = st.get("active")
            if prev and (prev.get("backend"), prev.get("model")) != (route.get("backend"), route.get("model")):
                announce_switch(spec, prev, route, notes, st)
            if tier_of(route) != "free" and not st.get("free_checked"):
                st["free_checked"] = now_iso()
            st["active"], st["last_ok"] = route, now_iso()
            return route
    return None


def announce_switch(spec: ShoalSpec, prev: dict, new: dict, notes: list[str], st: dict) -> None:
    paid = {"go": " (PAID: the Go subscription's monthly usage)", "zen": " (PAID: the Zen balance)"}
    text = (f"matcher model switched: {prev.get('model')} ({tier_of(prev)} tier) -> {new['model']} "
            f"({tier_of(new)} tier){paid.get(tier_of(new), '')}. Free models are re-probed every "
            f"free_recheck_min while a paid tier is active; set features.matcher.model to pin a model.")
    print(f"WARNING: {text}", file=sys.stderr)
    notes.append(text)
    try:
        from ledger import Ledger
        Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "system", kind="matcher-model",
                                                      old=prev.get("model"), new=new["model"], text=text)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"(ledger system event failed: {exc})")
    day = now_iso()[:10]
    if st.get("last_page_day") != day:  # the caller saves st
        try:
            import health
            health.page_operator(spec, f"[matcher] {text}", {}, note=True)
            st["last_page_day"] = day
        except Exception as exc:  # noqa: BLE001
            notes.append(f"(page failed: {exc})")


# ---- prompt, parse, cache ----------------------------------------------------------

def build_prompt(briefs: dict[str, str], items: list[dict], suggest: dict[str, set[str]]) -> str:
    lanes_txt = "\n".join(f"- {slug}: {b}" for slug, b in briefs.items())
    rows = []
    for it in items:
        extra = []
        if it.get("blocked_by"):
            extra.append("open blockers: " + ",".join(it["blocked_by"]))
        if suggest.get(it["item"]):
            extra.append("a lane that declined it suggested: " + ",".join(sorted(suggest[it["item"]])))
        rows.append(f"{it['item']} | pos {it['pos']} | {it['title'][:120]} | labels: {', '.join(it['labels'])}"
                    + (f" | {'; '.join(extra)}" if extra else "")
                    + f" | {(it.get('excerpt') or '')[:EXCERPT]}")
    slugs = ", ".join(f'"{s}": <0-3>' for s in briefs)
    return f"""You route GitHub project-board items to worker lanes. Each lane has a declared brief:
{lanes_txt}

Board items (item | board position, lower is higher priority | title | labels | notes | body excerpt):
{chr(10).join(rows)}

For EVERY item give:
- "fits": a fit score for EVERY lane: 3 = squarely inside the lane's brief, 2 = clearly in scope, 1 = marginal,
  0 = outside it. Judge by the brief's meaning, not by shared words.
- "class": one of {', '.join(CLASSES)}. needs-maintainer = an open design question or a decision only the
  maintainer can make; blocked = the text says it waits on something unfinished; parked = explicitly parked
  or deferred; workable = none of those.
- "blocker": the blocker the text names (an issue reference or a short phrase), or "".
- "why": at most 12 words.

Output ONLY this JSON object, one entry per item, nothing else:
{{"items": [{{"item": "<item>", "fits": {{{slugs}}}, "class": "<class>", "blocker": "<text>", "why": "<words>"}}]}}"""


def parse(text: str, briefs: dict[str, str], wanted: set[str]) -> dict[str, dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise Transient("reply held no JSON object")
    try:
        d = json.loads(m.group(0))
    except ValueError as exc:
        raise Transient(f"reply JSON unparseable: {exc}") from exc
    out = {}
    for rec in d.get("items") or []:
        item = str(rec.get("item", "")).strip()
        if item not in wanted:
            continue
        fits = {}
        for s in briefs:
            try:
                fits[s] = max(0, min(3, int(round(float((rec.get("fits") or {}).get(s, 0))))))
            except (TypeError, ValueError):
                fits[s] = 0
        cls = rec.get("class") if rec.get("class") in CLASSES else "workable"
        out[item] = {"fits": fits, "class": cls, "blocker": str(rec.get("blocker") or "")[:120],
                     "why": str(rec.get("why") or "")[:100]}
    return out


def _cache_path(sid: str) -> str:
    return os.path.join(mdir(sid), "cache.json")


def load_cache(sid: str) -> dict:
    try:
        with open(_cache_path(sid)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_cache(sid: str, cache: dict) -> None:
    os.makedirs(mdir(sid), exist_ok=True)
    tmp = _cache_path(sid) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(cache, fh)
    os.replace(tmp, _cache_path(sid))


def repo_private(repo: str, cache: dict) -> bool:
    vis = cache.setdefault("_visibility", {})
    if repo not in vis:
        try:
            r = subprocess.run(["gh", "repo", "view", repo, "--json", "visibility", "-q", ".visibility"],
                               capture_output=True, text=True, timeout=30)
            vis[repo] = r.stdout.strip() or "UNKNOWN"
        except Exception:  # noqa: BLE001
            vis[repo] = "UNKNOWN"
    return vis[repo] != "PUBLIC"


def score(spec: ShoalSpec, items: list[dict], suggest: dict[str, set[str]] | None = None,
          no_call: bool = False) -> dict:
    """Fit matrix for the board: {item: {fits, class, blocker, why, model, ts, stale}} plus a
    run summary. Only new or changed items (or items missing a lane's current brief) cost a
    model call; when no model answers, entries younger than stale_hours are reused."""
    c = config(spec) or dict(DEFAULTS)
    briefs = lanes(spec)
    bh = {s: _h(b) for s, b in briefs.items()}
    cache = load_cache(spec.sid)
    st = load_state(spec.sid)
    env = load_env()
    notes: list[str] = []
    suggest = suggest or {}
    withheld = []
    todo = []
    for it in items:
        if c.get("private_repos") == "withhold" and repo_private(it["repo"], cache):
            withheld.append(it["item"])
            continue
        e = cache.get(it["item"])
        if e is None or e.get("h") != item_hash(it) or any(e.get("bh", {}).get(s) != h for s, h in bh.items()):
            todo.append(it)
    route, calls, t0, failed = None, 0, time.time(), []
    if todo and briefs and not no_call:
        route = resolve(spec, c, st, env, notes)
        if route is None:
            notes.append("NO MODEL ANSWERED: every candidate route failed its probe")
        chunk = max(1, int(c.get("chunk") or 40))
        for i in range(0, len(todo), chunk):
            if route is None:
                failed.extend(x["item"] for x in todo[i:])
                break
            part = todo[i:i + chunk]
            try:
                got = parse(call(route, build_prompt(briefs, part, suggest), spec.sid, c["timeout_s"], env),
                            briefs, {x["item"] for x in part})
                calls += 1
            except Unavailable as exc:
                notes.append(f"chunk {i // chunk}: {str(exc)[:160]}; re-resolving")
                st.pop("active", None)
                route = resolve(spec, c, st, env, notes)
                failed.extend(x["item"] for x in part)
                continue
            except Transient as exc:
                notes.append(f"chunk {i // chunk}: {str(exc)[:160]}")
                failed.extend(x["item"] for x in part)
                continue
            ts = now_iso()
            for x in part:
                if x["item"] in got:
                    cache[x["item"]] = dict(got[x["item"]], h=item_hash(x), bh=dict(bh), model=route["model"], ts=ts)
                else:
                    failed.append(x["item"])
        save_state(spec.sid, st)
    elif todo:
        failed = [x["item"] for x in todo]
    save_cache(spec.sid, cache)
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(hours=float(c.get("stale_hours") or 24))).strftime("%Y-%m-%dT%H:%M:%SZ")
    fits, unscored = {}, []
    todo_keys = {x["item"] for x in todo}
    for it in items:
        e = cache.get(it["item"])
        if it["item"] in withheld or e is None:
            unscored.append(it["item"])
            continue
        stale = it["item"] in todo_keys and it["item"] in failed
        if stale and e.get("ts", "") < cutoff:
            unscored.append(it["item"])
            continue
        fits[it["item"]] = {"fits": {s: int(e.get("fits", {}).get(s, 0)) for s in briefs}, "class": e.get("class"),
                            "blocker": e.get("blocker", ""), "why": e.get("why", ""), "model": e.get("model"),
                            "stale": stale}
    return {"fits": fits, "lanes": list(briefs), "model": (route or st.get("active") or {}).get("model"),
            "backend": (route or st.get("active") or {}).get("backend"),
            "tier": tier_of(route or st.get("active") or {"model": ""}) if (route or st.get("active")) else None,
            "calls": calls,
            "latency_s": round(time.time() - t0, 1), "scored_now": len(todo) - len(set(failed) & todo_keys),
            "unscored": unscored, "withheld": withheld, "notes": notes, "live": bool(c.get("live"))}
