"""Moves between providers as a fallback, not for balance (`[accounts.models]`, docs/architecture.md "Quota fallback").

A role may name the providers and models it can run on, the first its home:

    [accounts.models]
    <slug> = ["claude:<model>@<effort>", "codex"]

`accounts.balance_pick` shares roles out among the accounts of ONE provider. This module answers the other question:
will the provider last? Its accounts' burn is measured from the readings the usage meter keeps
(`subscription_usage.samples`), and when, at that rate, what they all have left runs out before one of them resets, a
role with a set moves to its next entry. It comes back once its home would last with the role on it again. A set of one
never moves. Every number is in unit-percents: percent of a week times the account's capacity units over 100, so two
plans of different size add up.
"""
from __future__ import annotations

import datetime
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import accounts  # noqa: E402
import config  # noqa: E402

MARGIN_PCT = 10  # short only when the burn passes what is left by this much: a likely miss, not a close call
HOLD_MIN = 60  # ... and for this long
MIN_SPAN_H = 3  # readings are whole percents: a rate over less than this says little
RETURN_PCT = 25  # a role returns home only when home, with the role on it, has this much to spare until its reset
EXTREME_H = 6  # the provider runs dry within this many hours: extreme pressure
MEANINGFUL_RESET = 0.5  # the reset that counts as relief gives back at least this share of its account
SAME_RESET_S = 1800  # two readings of one window name its reset within this
FALLBACK_MIN_WINDOW_MIN = 90  # a target's short window must last this long (or until reset) at present + added burn
STRANDED_WINDOW_MIN = 30  # the same for a role whose own provider can take no session: a short spell beats none


def _table() -> dict:
    t = config.file_values().get("accounts")
    return t if isinstance(t, dict) else {}


def parse(entry: str) -> dict:
    """{provider, model, effort} of `provider[:model[@effort]]`."""
    provider, _, rest = str(entry).strip().partition(":")
    model, _, effort = rest.partition("@")
    return {"provider": provider.strip(), "model": model.strip(), "effort": effort.strip()}


def sets() -> dict[str, list[dict]]:
    """{role slug: its entries, home first} from `[accounts.models]`; a role named with an invalid list is left out
    (`problems` says why), so it keeps the behaviour of a role with none."""
    t = _table().get("models")
    bad = {p.split(":", 1)[0] for p in problems()}
    return {str(k): [parse(x) for x in v] for k, v in t.items() if str(k) not in bad} if isinstance(t, dict) else {}


def problems() -> list[str]:
    """`<slug>: <what is wrong>` for every `[accounts.models]` entry that cannot be used."""
    from roles import ECOSYSTEMS
    t, out = _table().get("models"), []
    for slug, v in (t.items() if isinstance(t, dict) else ()):
        if not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v):
            out.append(f"{slug}: want a list of \"provider[:model[@effort]]\"")
            continue
        es = [parse(x) for x in v]
        unknown = [e["provider"] for e in es if e["provider"] not in ECOSYSTEMS]
        names = [e["provider"] for e in es]
        if unknown:
            out.append(f"{slug}: unknown provider {unknown[0]!r}")
        elif len(set(names)) != len(names):
            out.append(f"{slug}: a provider is named twice (one entry each; accounts are chosen within a provider)")
        elif accounts.pinned(slug):
            out.append(f"{slug}: named in both [accounts] pin and [accounts.models] (a pin is a set of one)")
        elif any(e["provider"] == "opencode" and not e["model"] for e in es):
            out.append(f"{slug}: an opencode entry must name its model")
    return out


def fallback_online() -> bool:
    """`[accounts] fallback_online = true`: moves between providers run while the maintainer is online too."""
    return _table().get("fallback_online") is True


def fallback_min_window_min() -> float:
    """`[accounts] fallback_min_window_min`: minimum minutes a target account's short window (under a day) must last
    at its present burn plus the moved role's rate, or until it resets (default 90; 0 disables)."""
    return accounts._num_setting("fallback_min_window_min", FALLBACK_MIN_WINDOW_MIN, 0.0, 1440.0)


def default_set() -> list[dict]:
    """`[accounts] fallback = ["codex"]`: where a role with no set of its own may go, only while the maintainer is
    offline and its provider is under extreme pressure."""
    v = _table().get("fallback")
    return [parse(x) for x in v if isinstance(x, str)] if isinstance(v, list) else []


# ---- will a provider last? ------------------------------------------------------------------------------------------

def burn(samples: list, now: float, since: float = 0.0, *, bucket: str = "") -> tuple[float, float, float]:
    """(low, high, hours) of one account's use, in percent per day, over its samples after `since`. Per window, use is
    the sum of the rises between readings of one period, plus what a new period shows; the busiest window counts. The
    readings are whole percents, so the true rate lies within one percent either side over the span."""
    got = [s for s in samples or [] if s.get("t") is not None and since <= s["t"] <= now]
    if len(got) < 2:
        return 0.0, 0.0, 0.0
    span = now - got[0]["t"]
    rise: dict[str, float] = {}
    prefix = f"{bucket}/" if bucket else ""
    for a, b in zip(got, got[1:]):
        for key, (used, reset) in (b.get("w") or {}).items():
            if prefix and not str(key).startswith(prefix):
                continue
            was = (a.get("w") or {}).get(key)
            if was is None:
                continue
            same = was[1] is None or reset is None or abs(was[1] - reset) <= SAME_RESET_S
            rise[key] = rise.get(key, 0.0) + (max(used - was[0], 0.0) if same else used)
    top, days = max(rise.values(), default=0.0), span / 86400
    if days <= 0:
        return 0.0, 0.0, 0.0
    return max(top - 1, 0.0) / days, (top + 1) / days, span / 3600


def outlook(provider: str, now: float | None = None, snap: list | None = None, since: float = 0.0,
            samples=None, extra: float = 0.0, *, model: str = "") -> dict:
    """Whether `provider` lasts until relief: {open, left, low, high, hours, relief_h, runway_h, short, extreme, dry,
    why}. `left`: what its signed-in accounts have above the reserve; `relief_h`: the first reset that gives back at
    least MEANINGFUL_RESET of an account (smaller ones on the way are added to what is left); `short`: at the LOW end
    of the measured burn, it passes what is left by MARGIN_PCT before relief; `open`: some account can take a session
    now; `dry`: none has anything left of its windows of a day or more (a spent 5 h window comes back within hours);
    `extra`: more burn to assume, for a role that would come back. `since` drops readings from before the provider's
    roles last changed, whose rate no longer holds."""
    import subscription_usage
    now = time.time() if now is None else now
    samples = samples or subscription_usage.samples
    bucket = accounts.quota_bucket(provider, model)
    keys = {a: accounts.usage_key(provider, a) for a in accounts.of(provider)}
    rows = {r.get("provider"): r for r in (subscription_usage.snapshot(list(keys.values()), now=now)["accounts"]
                                           if snap is None else snap)}
    left = low = high = 0.0
    hours, resets, unread, is_open, read = None, [], [], False, False
    for r in accounts.rank(provider, now, snap, **({"model": model} if model and bucket else {})):
        a, units = r["account"], r["units"] / accounts.BASE_UNITS
        if r["signout"]:
            continue
        if r.get("room") is None:  # an account nobody could read is not an empty one: no verdict on the provider
            unread.append(r["name"])
            continue
        read = True
        is_open = is_open or (bool(r["score"]) and not r["near"])
        left += r["room"] * 100 * units
        lo, hi, h = burn(samples(keys[a]), now, since, bucket=bucket)
        low, high = low + lo * units, high + hi * units
        hours = h if hours is None else min(hours, h)
        ws = [w for w in accounts._windows(rows.get(keys[a]) or {}, now, bucket=bucket, model=model)
              if w[1] >= accounts.LONG_WINDOW_MIN and w[4] is not None]
        if ws:
            _n, _m, used, _free, s = max(ws, key=lambda w: w[2])
            resets.append((s, used / 100, units))
    low, high, hours = low + extra, high + extra, hours or 0.0
    out = {"read": read, "open": is_open, "left": left, "low": low, "high": high, "hours": hours, "relief_h": None,
           "runway_h": None, "short": False, "extreme": False, "dry": read and not unread and left <= 0, "why": ""}
    if not read or unread:
        out["why"] = "no fresh reading" + (f" of {', '.join(unread)}" if unread else "")
        return out
    have, relief = left, None
    for i, (s, used, units) in enumerate(sorted(resets)):
        relief = s
        if used >= MEANINGFUL_RESET or i == len(resets) - 1:
            break
        have += used * 100 * units
    out["relief_h"] = None if relief is None else relief / 3600
    if hours < MIN_SPAN_H:
        out["why"] = f"measuring: {hours:.1f} of {MIN_SPAN_H} h of readings"
        return out
    out["runway_h"] = have / low * 24 if low > 0 else None
    if relief is not None and low > 0:
        out["short"] = low * relief / 86400 >= have * (1 + MARGIN_PCT / 100)
        out["extreme"] = out["short"] and left / low * 24 <= EXTREME_H
    out["why"] = (f"{have:.0f}% left, burning at least {low:.0f}%/day"
                  + (f": lasts {accounts._dur(out['runway_h'] * 3600)}" if out["runway_h"] is not None else "")
                  + (f", next reset in {accounts._dur(relief)}" if relief is not None else ""))
    return out


def changed_at(provider: str, specs: list) -> float:
    """When a role last moved onto or off `provider`, in any live shoal (the specs travel with the ledger, so every
    host sees one host's move): the burn is measured from there, and a second role waits for that measure."""
    last = 0.0
    for spec in specs:
        for r in spec.roles:
            m = getattr(r, "provider_moved", None) or {}
            if provider in (m.get("from"), m.get("to")):
                last = max(last, _ts(m.get("at")))
    return last


def _ts(v) -> float:
    try:
        return datetime.datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return 0.0


# ---- the pick -------------------------------------------------------------------------------------------------------

def free_model(model: str) -> bool:
    """Is this OpenCode model free now? Unknown is not free: a set never spends without the maintainer's word."""
    import gpu_watch
    t = config.file_values().get("gpu_watch")
    until = t.get("free_until") if isinstance(t, dict) else None
    try:
        return gpu_watch.free_check(model, [], dict(until or {})).get("free") is True
    except Exception:  # noqa: BLE001 - no listing and no cache
        return False


def _short_window_rate_pct_min(name: str, minutes: float, used: float, left_s: float | None,
                               key: str, now: float, samples=None) -> float:
    """Percent-per-minute burn of one short window: from `samples` if two short-window readings exist, else from
    the window's own elapsed time (`used / elapsed_min`). 0 when unknown."""
    if samples is not None:
        got = [s for s in (samples(key) if callable(samples) else samples) or []
               if s.get("t") is not None and s["t"] <= now]
        if len(got) >= 2:
            span_min = (now - got[0]["t"]) / 60.0
            if span_min > 0:
                rise = 0.0
                hit = False
                for a, b in zip(got, got[1:]):
                    for k, (u2, r2) in (b.get("w") or {}).items():
                        if not str(k).endswith(f"/{name}"):
                            continue
                        was = (a.get("w") or {}).get(k)
                        if was is None:
                            continue
                        hit = True
                        same = was[1] is None or r2 is None or abs(was[1] - r2) <= SAME_RESET_S
                        rise += max(u2 - was[0], 0.0) if same else u2
                if hit:
                    return rise / span_min
    if left_s is not None and used > 0 and minutes > 0:
        elapsed_min = max(minutes - left_s / 60.0, 0.0)
        if elapsed_min > 0:
            return used / elapsed_min
    return 0.0


def short_window_ok(usage_row: dict, key: str, acct_name: str, acct_units: float, now: float, *,
                    bucket: str = "", role_short_rate: float = 0.0, samples=None,
                    min_min: float | None = None) -> tuple[bool, str]:
    """(ok, reason): True when every short window (< LONG_WINDOW_MIN) of `usage_row` lasts at least `min_min`
    minutes (default `fallback_min_window_min()`) or until it resets, at its present burn plus `role_short_rate`
    (in unit-percents per minute)."""
    need = fallback_min_window_min() if min_min is None else float(min_min)
    if need <= 0:
        return True, ""
    reserve = accounts.reserve_pct()
    add_pct_min = max(role_short_rate, 0.0) / max(acct_units / accounts.BASE_UNITS, 1e-9)
    for name, minutes, used, _free, left_s in accounts._windows(usage_row, now, bucket=bucket):
        if not (0 < minutes < accounts.LONG_WINDOW_MIN):
            continue
        resets_in = None if left_s is None else left_s / 60.0
        room_pct = max(0.0, 100.0 - reserve - used)
        if room_pct <= 0:
            if resets_in is not None and resets_in <= accounts.reset_grace_min():
                continue
            return False, (f"{acct_name} {name} window at {used:.0f}% (spent"
                           + (f", resets in {resets_in:.0f} min" if resets_in is not None else "")
                           + f", need {need:g} min)")
        rate = _short_window_rate_pct_min(name, minutes, used, left_s, key, now, samples) + add_pct_min
        if rate <= 0:
            continue
        spent_in = room_pct / rate
        if spent_in < need and (resets_in is None or spent_in < resets_in):
            return False, (f"{acct_name} {name} window at {used:.0f}% (~{spent_in:.0f} min left at {rate * 60:.0f}%/h"
                           + (f", resets in {resets_in:.0f} min" if resets_in is not None else "")
                           + f", need {need:g} min)")
    return True, ""


def role_short_rate(role, now: float, snap: list | None, samples=None, *,
                    counts: dict | None = None, per: dict | None = None, load: dict | None = None,
                    sid: str = "") -> float:
    """The moved role's estimated short-window burn in unit-percents per minute, from its current account's
    busiest short window weighted by `per[(sid, slug)] / load[(eco, acct)]` (else `1 / counts[(eco, acct)]`).
    0 when unknown."""
    import subscription_usage
    eco = getattr(role, "ecosystem", "") or ""
    acct = getattr(role, "account", "") or ""
    if not eco or eco == "opencode":
        return 0.0
    key = accounts.usage_key(eco, acct)
    rows = {r.get("provider"): r for r in (subscription_usage.snapshot([key], now=now)["accounts"]
                                           if snap is None else snap)}
    row = rows.get(key) or {}
    bucket = accounts.quota_bucket(eco, getattr(role, "model", "") or "")
    top = 0.0
    for name, minutes, used, _free, left_s in accounts._windows(row, now, bucket=bucket):
        if 0 < minutes < accounts.LONG_WINDOW_MIN:
            top = max(top, _short_window_rate_pct_min(name, minutes, used, left_s, key, now, samples))
    if top <= 0:
        return 0.0
    share = 0.0
    if per and load and sid and (sid, role.slug) in per and per[(sid, role.slug)] is not None:
        w_role = max(0.0, float(per[(sid, role.slug)]))
        total = float(load.get((eco, acct)) or 0.0)
        if total > 0 and w_role > 0:
            share = min(1.0, w_role / total)
    if share <= 0 and counts:
        n = counts.get((eco, acct), 0)
        if n > 0:
            share = 1.0 / n
    if share <= 0:
        return 0.0
    units = accounts.capacity(eco, acct)[0] / accounts.BASE_UNITS
    return top * units * share


def _account(entry: dict, now: float, snap: list | None, *, role_short_rate: float = 0.0,
             samples=None, reasons: list[str] | None = None, min_min: float | None = None) -> str | None:
    """The entry's account a role may start on now ("" the provider's default), or None: an OpenCode model only while
    it is free, another provider's account that is open, off its limit, has `share_min_room_pct` left, and whose short
    window lasts at least `fallback_min_window_min` (or until it resets)."""
    import subscription_usage
    if entry["provider"] == "opencode":
        return "" if free_model(entry["model"]) else None
    least = accounts.share_min_room_pct() / 100
    m = entry.get("model") or ""
    bucket = accounts.quota_bucket(entry["provider"], m)
    kw = {"model": m} if m and bucket else {}
    keys = {a: accounts.usage_key(entry["provider"], a) for a in accounts.of(entry["provider"])}
    rows = {r.get("provider"): r for r in (subscription_usage.snapshot(list(keys.values()), now=now)["accounts"]
                                           if snap is None else snap)}
    for r in accounts.rank(entry["provider"], now, snap, **kw):
        if r["score"] and not r["near"] and not r["signout"] and (r.get("room") or 0) >= least:
            key = keys.get(r["account"], entry["provider"])
            ok, why = short_window_ok(rows.get(key) or {}, key, r["name"], r["units"], now,
                                      bucket=bucket, role_short_rate=role_short_rate, samples=samples,
                                      min_min=min_min)
            if ok:
                return r["account"]
            if reasons is not None and why:
                reasons.append(why)
    return None


def entries_for(role, offline: bool, extreme: bool) -> list[dict]:
    """The entries `role` may move among now: its set; with none, `[accounts] fallback` behind its own provider, only
    offline under extreme pressure and never for a slug `[accounts] pin` names."""
    mine = sets().get(role.slug)
    if mine is not None:
        return mine
    if offline and extreme and not accounts.pinned(role.slug):
        rest = [e for e in default_set() if e["provider"] != role.ecosystem]
        return [{"provider": role.ecosystem, "model": "", "effort": ""}] + rest if rest else []
    return []


def group_key(provider: str, model: str = "") -> str:
    """Per-run key for `provider` and `model`: `<provider>` when the provider has no quota groups, else
    `<provider>/<bucket>` so two groups of the same provider never mix state."""
    b = accounts.quota_bucket(provider, model)
    return f"{provider}/{b}" if b else provider


def _call_outlook(outlooks, provider: str, extra: float = 0.0, model: str = "") -> dict:
    if model and accounts.quota_bucket(provider, model):
        return outlooks(provider, extra, model=model)
    return outlooks(provider, extra)


def pick(role, offline: bool, outlooks, short_min=None, now: float | None = None, snap: list | None = None,
         role_burn: float = 0.0, *, role_short_rate: float = 0.0, samples=None,
         reasons: list[str] | None = None) -> dict | None:
    """The move between providers `role` should make now, or None: {provider, account, model, effort, why, kind}.

    - `fallback`: its provider will not last (`outlook.short` for HOLD_MIN, `short_min(group_key)`; not asked of the
      set's last entry, which has nothing behind it) or has nothing left (`dry`), or the provider it fell back to can
      take no session now, or its free model stopped being free: to the first other entry that can take it. One that
      only will not last never sends it back to a provider it left within `quota_cooldown_min`.
    - `return`: it is away from an earlier entry that would last, with the role's own burn (`role_burn`) on it, with
      RETURN_PCT to spare; not within `quota_cooldown_min` of its last move.

    `outlooks(provider, extra[, model=...])` gives an outlook. While the maintainer is online nothing moves unless
    `fallback_online`. An explicit handoff to a provider that is not its home keeps the role there."""
    now = time.time() if now is None else now
    if not offline and not fallback_online():
        return None
    here_model = getattr(role, "model", "") or ""
    here = {} if role.ecosystem == "opencode" else _call_outlook(outlooks, role.ecosystem, 0.0, here_model)
    es = entries_for(role, offline, bool(here.get("extreme") or here.get("dry")))
    names = [e["provider"] for e in es]
    if len(es) < 2 or role.ecosystem not in names:
        return None
    at = names.index(role.ecosystem)
    pin = (getattr(role, "provider_pin", None) or {}).get("provider")
    if pin and pin != names[0] and role.slug in sets():
        return None
    short = False
    short_key = group_key(role.ecosystem, here_model)
    if role.ecosystem == "opencode":
        leave = "" if free_model(role.model or es[at]["model"]) else f"{role.model or es[at]['model']} is no longer free"
    elif here.get("dry") or (at > 0 and here.get("read") and not here["open"]):
        leave = f"no {role.ecosystem} account has quota left" + ("" if here.get("dry") else " now")
    elif at < len(es) - 1 and here.get("short") and (short_min is None or short_min(short_key) >= HOLD_MIN):
        short = True
        leave = f"{role.ecosystem} will not last until its next reset ({here['why']})"
    else:
        leave = ""
    moved = getattr(role, "provider_moved", None) or {}
    recent = now - _ts(moved.get("at")) < accounts.quota_cooldown_min() * 60
    if leave:
        order = [i for i in range(len(es)) if i != at and not (short and recent and moved.get("from") == names[i])]
    elif not recent:
        order = list(range(at))
    else:
        return None
    needs: list[float | None] = [None]
    if leave and role.ecosystem != "opencode" and not here.get("open"):
        needs.append(min(fallback_min_window_min(), STRANDED_WINDOW_MIN))  # nothing to stay for
    for need, i in [(n, i) for n in needs for i in order]:
        e = es[i]
        acct = _account(e, now, snap, role_short_rate=role_short_rate, samples=samples,
                        reasons=reasons if need is None else None, min_min=need)
        if acct is None:
            continue
        why = leave
        if not leave:
            if e["provider"] != "opencode":
                o = _call_outlook(outlooks, e["provider"], role_burn, e.get("model") or "")
                doubt = not o.get("hours") or o["hours"] < MIN_SPAN_H or o.get("relief_h") is None or \
                    o["high"] * o["relief_h"] / 24 * (1 + RETURN_PCT / 100) > o["left"]
                if doubt:
                    continue
                why = f"{e['provider']} would last with this role back on it ({o['why']})"
            else:
                why = f"{e['model']} is free again"
        return {"provider": e["provider"], "account": acct, "model": e["model"], "effort": e["effort"],
                "kind": "fallback" if leave else "return", "why": why}
    return None


def lines(now: float | None = None, snap: list | None = None, specs: list | None = None) -> list[str]:
    """What `shoal accounts` says about the sets: the outlook of each provider (or provider/group) a role can fall back
    from, each role's set, and which sets are ignored and why."""
    now = time.time() if now is None else now
    mine, out = sets(), [f"  [accounts.models] IGNORED {p}" for p in problems()]
    if not mine and not default_set():
        return out
    specs = accounts.live_specs() if specs is None else specs
    watch: dict[str, tuple[str, str]] = {}
    for es in mine.values():
        for e in es[:-1]:
            p, m = e["provider"], e.get("model") or ""
            if p != "opencode":
                watch.setdefault(group_key(p, m), (p, m))
    for key in sorted(watch):
        p, m = watch[key]
        o = outlook(p, now, snap, changed_at(p, specs), model=m)
        out.append(f"  fallback {key}: {'WILL NOT LAST' if o['short'] else 'dry' if o['dry'] else 'ok'} ({o['why']})")
    for slug, es in sorted(mine.items()):
        out.append(f"  set {slug}: " + " -> ".join(e["provider"] + (f":{e['model']}" if e["model"] else "")
                                                   + (f"@{e['effort']}" if e["effort"] else "") for e in es))
    out.append(f"  a role moves to its next entry once its home has been short for {HOLD_MIN} min"
               f" (target short window >= {fallback_min_window_min():g} min)"
               + ("" if fallback_online() else ", only while the maintainer is offline ([accounts] fallback_online)"))
    for slug, es in sorted(mine.items()):
        for e in es:
            if e["provider"] == "opencode":
                continue
            refused: list[str] = []
            if _account(e, now, snap, reasons=refused) is None and refused:
                out.append(f"  fallback {slug} -> {e['provider']}: skipped ({'; '.join(refused)})")
    return out
