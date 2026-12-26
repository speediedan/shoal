"""Verified next-item blockers (spec feature `blockers`; architecture doc §4).

A next item may sit behind a recorded blocker (`queue --blocked ITEM=<blocker>`), and a role may
sleep idle only when every next item has one. Without this module a blocker was free text checked
once and carried forward for as long as the item stayed in `next`, so a role could idle for days
behind a hold that had cleared or never applied (measured 2026-09-29: two lanes idle 2.5 h and
11.5 h behind blockers that were all stale: a peer dependency its owner had declared clear, a design
question already answered, and holds citing an offline mode and a lease that had both ended).

Each blocker now carries metadata in the queue event (`next_blocked_meta`: `since`, the last time the
role recorded it; `first`, when the item first became blocked; `n`, how many times it was re-recorded)
and is checked by kind:

- `<role>:<repo#n>`: resolved once the named item is done; expires after `peer_ttl_min`.
- `upstream:<target>`, `lease:<key>`: resolved when the provider says the target is no longer
  pending (docs/providers.md); expires after `peer_ttl_min`.
- `job:<name>`, `gh-run:<owner/repo>:<id>`, `az-build:<id>`, `time:<ISO UTC>` (kind `run`): the item's
  own work, running or scheduled there (its PR's CI, a gate, a research job, a window). Not a dependency:
  the item is in progress and resumes when the run ends. Checked by its provider like `upstream`.
- `ask:..` / `user:..`: live only while the queue records an ask (`queue --ask`); a maintainer-shaped
  blocker with no raised ask is a hold nobody was asked about.
- `order:<role>[:<why>]` (kind `order`): the item rests on purpose until that role asks for it. Resolved by a request or an
  offer from that role to this one after it was recorded, expired when that role is parked or not in the shoal, and past
  `proven_max_min` for a daily look. The named role's `next` lists it (`ORDER AWAITED`), so the rest is not forgotten.
- `hold:<why>`: unverifiable, so it expires after `hold_ttl_min` and must be re-verified; one kept
  past `hold_page_min` pages the maintainer.

A stale blocker (resolved or expired) no longer counts toward the idle gate or the health quorum's
parked-work check, and `next` names it. Re-recording it is the re-verification. A role or provider
blocker that cleared (`cleared`) also wakes the role once (blocker-resolved in the health quorum).
"""
from __future__ import annotations

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DEFAULTS = {"hold_ttl_min": 240.0, "peer_ttl_min": 720.0, "hold_page_min": 720.0, "proven_max_min": 1440.0}
ASK_KINDS = ("ask", "user")
# a bare provider target names the item's own run (kind `run`): what most free-text holds said in prose (measured
# 2026-11-19: 80 of the 118 distinct holds recorded that day named the item's own job, hosted run or gate), which the
# board then read as blocked
RUN_KINDS = ("job", "gh-run", "az-build", "time", "resv")  # resv: the reservation the run waits for


def cfg(spec) -> dict | None:
    """The feature's settings (defaults filled in), or None when the feature is off."""
    c = (getattr(spec, "features", None) or {}).get("blockers")
    if not c:
        return None
    out = dict(DEFAULTS)
    if isinstance(c, dict):
        out.update({k: float(v) for k, v in c.items() if k in DEFAULTS})
    return out


def kind(blocker: str) -> str:
    """role | ask | upstream | lease | order | run | hold (anything unprefixed reads as a hold)."""
    head = (blocker or "").split(":", 1)[0]
    if head in ASK_KINDS:
        return "ask"
    if head in ("upstream", "lease", "hold", "order"):
        return head
    if head in RUN_KINDS:
        return "run"
    return "role" if ":" in (blocker or "") else "hold"


def takeable(spec, view, blocker: str) -> str:
    """"" when the role a `<role>:<repo#n>` blocker names can take that item, else why not.

    A `fill=assigned` or `fill=none` role works only items offered or handed to it, so blocking on
    one that holds no offer, handoff or claim for the item records a wait nothing can end. Measured
    2026-10-08 (FM-4, third occurrence): a lane told by the maintainer to delegate seven items to an
    assigned reviewer sent the reviewer mail, marked its asks answered and blocked three items on
    it; mail neither wakes the reviewer nor lets it claim, and nothing moved until the operator
    offered the items. A `fill=self` role can claim board items itself, so it is not checked."""
    from ledger import item_key
    who, _, item = (blocker or "").partition(":")
    r = spec.role(who) if who else None
    if r is None or not item or getattr(r, "fill", "") == "self":
        return ""
    k = item_key(item)
    if any(c.get("_live") and c.get("by") == who for c in view.claims.get(k, [])):
        return ""
    if any(o.get("status") in ("open", "claimed") and o.get("to") in (who, "*") for o in view.by_item.get(k, [])):
        return ""
    return (f"{who} is fill={r.fill}: it works only items offered or handed to it, and it holds no offer, "
            f"handoff or claim for {k}, so nothing would ever end this wait. If you hold {k}, hand it over "
            f"(`shoal release --item {k} --kind handoff --to {who}`; claim it first if you have not); if it "
            f"is the maintainer's to give, record an ask for a user offer (`--blocked {k}=ask:..` with "
            f"`--ask`). Block on the item {who} actually holds when that differs (a PR rather than its issue). "
            f"Mail to {who} does neither: a peer msg does not wake it and gives it nothing to claim")


def orderer(blocker: str) -> str:
    """The role an `order:<role>[:<why>]` blocker waits for ('' for any other kind)."""
    return blocker.split(":", 2)[1].strip() if kind(blocker) == "order" else ""


def cannot_order(spec, slug: str, who: str) -> str:
    """"" when `who` is a role that can order `slug`'s work now, else why not: a rest nobody can end is no blocker."""
    r = spec.role(who) if who else None
    if r is None or who == slug:
        return f"{who or '(none named)'} is not another role of this shoal"
    if getattr(r, "parked", None) and not getattr(r, "session", ""):
        return f"{who} is parked and orders nothing"
    return ""


def ordered(view, slug: str, who: str, since: str) -> str:
    """What `who` has asked of `slug` after `since` ('' for nothing): a request or an open offer. Plain mail is no order."""
    for m in view.msgs_to(slug, since):
        if m.get("by") == who and m.get("kind") == "request":
            return f"{who} sent a request {m['ts']} [{m.get('id', '?')}]"
    for o in view.queue(slug):
        if o.get("by") == who and o["ts"] > since:
            return f"{who} offered {o.get('item', '?')} {o['ts']}"
    return ""


def orders_awaited(spec, view, slug: str) -> list[dict]:
    """[{role, item, since, why}]: the items other roles rest until `slug` orders them, for its `next`."""
    out = []
    for r in spec.roles:
        q = {} if r.slug == slug or (r.parked and not r.session) else view.current_queue(r.slug) or {}
        for item, b in sorted((q.get("next_blocked") or {}).items()):
            since = ((q.get("next_blocked_meta") or {}).get(item) or {}).get("since") or q.get("ts", "")
            if orderer(str(b)) == slug and not ordered(view, r.slug, slug, since):
                out.append({"role": r.slug, "item": item, "since": since, "why": (str(b).split(":", 2) + [""])[2].strip()})
    return out


def _now() -> datetime.datetime:
    from health import utcnow  # the shared clock (SHOAL_HEALTH_SHIFT_MIN moves it in tests)
    return utcnow()


def _age_min(ts: str) -> float | None:
    try:
        t = datetime.datetime.strptime((ts or "")[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return (_now() - t).total_seconds() / 60


def provider_target(blocker: str) -> str:
    """The provider target a checkable blocker names ('' when none): `lease:<key>` as is,
    `upstream:<kind>:<ref>` as `<kind>:<ref>`, and a loose `upstream:<repo#n>` as a gh-issue."""
    k = kind(blocker)
    if k in ("lease", "run"):
        return blocker
    if k == "upstream":
        rest = blocker.split(":", 1)[1] if ":" in blocker else ""
        import providers
        return rest if rest.split(":", 1)[0] in providers.kinds() else (f"gh-issue:{rest}" if rest else "")
    return ""


def check(spec, view, slug: str, q: dict, item_k: str, blocker: str, meta: dict | None,
          live: bool = True) -> tuple[str, str]:
    """(live | resolved | expired | unknown, why) for one recorded blocker. A blocker shoal can prove does not expire
    on its re-verify age: a role's item still open and takeable (the ledger), an upstream target or lease its provider
    answers pending. Only past `proven_max_min` (one day) is it expired anyway, for a daily look. Measured 2026-11-10:
    three roles idle behind true blockers (an open upstream issue, a peer's open item) read as parked work every
    4 to 12 h, each a wake or a page. `live=False` skips provider calls (the read model): an upstream or lease
    blocker it cannot check reads unknown, not expired."""
    c = dict(DEFAULTS, **(cfg(spec) or {}))
    k = kind(blocker)
    since = (meta or {}).get("since") or (q or {}).get("ts", "")
    age = _age_min(since)
    if k == "ask":
        if (q or {}).get("asks"):
            return "live", "ask recorded"
        held = (q or {}).get("asks_held") or []
        if held:  # the maintainer held it to a time, or deferred it: still the item's blocker
            import ask_answers
            timed = [str(h.get("until") or "") for h in held if not ask_answers.held_by_maintainer(h)]
            return "live", f"ask held until {min(timed)}" if timed else "ask held: deferred by the maintainer"
        return "resolved", "no ask recorded: raise it (`queue --ask`) or the item is free"
    if k == "role":
        from ledger import item_key
        other = blocker.split(":", 1)[1] if ":" in blocker else ""
        d = view.item_done(other)
        if d is not None:
            return "resolved", f"{item_key(other)} done by {d['by']} {d['ts']}"
        # a carried-forward blocker naming a role that cannot take the item parks nothing: `queue`
        # refuses it when recorded, and one carried forward is stale, so the writer is woken
        # (parked-work), not the named role
        why_t = takeable(spec, view, blocker)
        if why_t:
            return "expired", f"untakeable: {why_t.split(', so nothing', 1)[0]}"
        if other:  # proven by the ledger: the item is open and its role can take it
            ttl = c["proven_max_min"]
        else:
            ttl = c["peer_ttl_min"]
    elif k == "order":
        who = orderer(blocker)
        got = ordered(view, slug, who, since)
        if got:
            return "resolved", got
        why_o = cannot_order(spec, slug, who)
        if why_o:
            return "expired", why_o
        ttl = c["proven_max_min"]
    elif k in ("upstream", "lease", "run"):
        target = provider_target(blocker)
        ttl = c["peer_ttl_min"]
        if live and target:
            import providers
            pending, why = providers.resolve(target, slug, getattr(spec, "sid", ""), upstream=(k == "upstream"))
            if pending is False:
                return "resolved", why
            if pending is True:
                ttl = c["proven_max_min"]
        elif target and age is not None and age < c["proven_max_min"]:
            return "unknown", "not checked here (no provider calls)"
    else:
        ttl = c["hold_ttl_min"]
    if age is not None and age >= ttl:
        return "expired", f"recorded {since} ({age:.0f}m ago, re-verify every {ttl:.0f}m)"
    return "live", ""


def stale(spec, view, slug: str, q: dict | None = None, live: bool = True) -> dict[str, str]:
    """{item key: why} for the role's recorded next-item blockers that no longer hold. Empty when
    the feature is off."""
    if cfg(spec) is None:
        return {}
    q = q if q is not None else (view.current_queue(slug) or {})
    meta = q.get("next_blocked_meta") or {}
    out = {}
    for k, b in (q.get("next_blocked") or {}).items():
        st, why = check(spec, view, slug, q, k, b, meta.get(k), live=live)
        if st in ("resolved", "expired"):
            out[k] = f"{st}: {why}"
    return out


def cleared(stale_nb: dict[str, str], q: dict) -> dict[str, str]:
    """The part of `stale` that is news: {item key: why} for role, order and provider blockers whose target really cleared.
    An expired blocker only needs re-checking, and an `ask:` with no ask recorded is the maintainer's or the role's own
    doing, so neither says that anything changed."""
    nb = q.get("next_blocked") or {}
    return {k: why for k, why in stale_nb.items()
            if why.startswith("resolved:") and kind(nb.get(k, "")) in ("role", "order", "upstream", "lease", "run")}


def long_holds(spec, q: dict | None) -> list[tuple[str, str, str, float, int]]:
    """[(item key, blocker, first, age min, renewals)] for holds kept past `hold_page_min`."""
    c = cfg(spec)
    if c is None or not q:
        return []
    meta = q.get("next_blocked_meta") or {}
    out = []
    for k, b in (q.get("next_blocked") or {}).items():
        if kind(b) != "hold":
            continue
        m = meta.get(k) or {}
        age = _age_min(m.get("first", ""))
        if age is not None and age >= c["hold_page_min"]:
            out.append((k, b, m["first"], age, int(m.get("n", 0))))
    return out


def next_meta(prev_q: dict, nb: dict[str, str], recorded: set[str], now: str) -> dict[str, dict]:
    """The metadata for the blockers a queue write carries: a blocker recorded in this write is
    re-verified now (`since`), keeps its `first` while the item stays blocked, and counts a
    renewal when it replaces an earlier one; a carried blocker keeps its metadata."""
    prev_nb = prev_q.get("next_blocked") or {}
    prev_meta = prev_q.get("next_blocked_meta") or {}
    out = {}
    for k in nb:
        pm = prev_meta.get(k) or {}
        if k in recorded:
            was = k in prev_nb
            out[k] = {"since": now, "first": (pm.get("first") or prev_q.get("ts") or now) if was else now,
                      "n": int(pm.get("n", 0)) + 1 if was else 0}
        else:
            out[k] = {"since": pm.get("since") or now, "first": pm.get("first") or pm.get("since") or now,
                      "n": int(pm.get("n", 0))}
    return out
