"""The wake economy: which wakes reached a role, what each one led to, and what the cold ones cost
(architecture doc §9, "Wake economy").

A delivered wake is one of:
- a watcher's `watch_event kind=ledger-wake` with a delivery `channel` (`resume`, `stop+resume`, `exec`, `send`,
  `print`, `exit`) and its `causes` (health condition names from the wake request, `msg`, `msg-request`, `offer`,
  `board`, `job`, `lease`, `claim-lost`, `withdrawn`). The watcher emits it once, after the delivery took;
- a health quorum `watch_event kind=health` whose wake went out directly (`<conditions> stepN:wake -> resume`, and
  `stop+resume`, `opencode-send`, `codex-send`). A `wake-file` wake is the watcher's to deliver, and counted there.
Events written before that rule (`channel=ledger`: emitted before delivery, so a deferred delivery repeated every tick)
are read too, a repeat of the same note within LEGACY_COLLAPSE_S counted once.

Each delivered wake is classed from the ledger alone (ecosystem neutral: no transcript is read), over what the woken role
wrote from the wake until its next wake or WINDOW_S:
- A: no ledger write;
- B: only a same-target wait, an ack after a wake that was not a request, declines of what woke it, a queue whose active
  and next did not change (or whose reason says it was judged again), other bookkeeping;
- C: productive: a claim, a done, an offer, a release that is not a decline, a wait on a new target, a queue whose
  active or next changed, a job start, a substantive msg (an ack counts when a request woke the role).

Cold-wake cost (the deduplicated cold-start cache write of the woken turn's first call, context_cost.WEIGHTS) is read
from the harness's transcripts where a reader exists: COLD_READERS maps an ecosystem to one (Claude today). A harness
without one is counted as uncosted, never as zero.
"""
from __future__ import annotations

import bisect
import collections
import datetime as dt
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "telemetry")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

WINDOW_S = 3600          # a wake's effect is read until the role's next wake or this long after it
SLACK_S = 5              # a write this close before the wake's event is the woken turn's (the event follows delivery)
LEGACY_COLLAPSE_S = 600  # pre-delivery events: the same role and note again within this is one wake
SUBSTANTIVE_MSG = 60     # characters: a shorter msg is a note, not work
HEALTH_DIRECT = ("resume", "stop+resume", "opencode-send", "codex-send", "muse-send", "google-send")
UNPROD_RE = re.compile(r"judged again|ended at once|false positive|declined again|again[:,]? declined|declined \(|"
                       r"declined:|was stale|nothing changed|no change", re.I)
HEALTH_RE = re.compile(r"([\w+-]+) step\d+:wake -> (.*)")


def _t(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


# ---- the watcher's side: what a wake is for, and how it went out ----------------------------------------------------

def causes(descs: list[str]) -> list[str]:
    """The causes of a watcher's wake, from its actionable lines (ledger_watch.actionable): health condition names,
    `msg`, `msg-request`, `offer`, `board`, `job`, `lease`, `wait-resolved`, `claim-lost`, `withdrawn`."""
    out = []
    for d in descs:
        w = d.split()
        if not w:
            continue
        k = w[0]
        if k == "HEALTH" and len(w) > 1:
            out += [c for c in w[1].rstrip(":").split("+") if c]
        elif k == "MSG":
            out.append("msg-request" if len(w) > 2 and w[2] == "[request]" else "msg")
        elif k == "WAIT":
            tgt = w[2] if len(w) > 2 else ""
            out.append("job" if tgt.startswith("job:") else "lease" if tgt.startswith("lease:") else "wait-resolved")
        elif k.startswith("BOARD"):
            out.append("board")
        else:
            out.append(k.lower())
    return sorted(set(out))


def channel(ch: str) -> str:
    """A delivery's channel name without its detail: `resume (fake)` is `resume`."""
    return (ch or "").split(" ", 1)[0] or "?"


# ---- delivered wakes from telemetry ----------------------------------------------------------------------------------

def delivered(evs: list[dict]) -> list[dict]:
    """[{ts, t, slug, causes, channel, session, ecosystem, legacy}] for every delivered wake in `evs`, oldest first."""
    out, last = [], {}
    for e in sorted((e for e in evs if e.get("type") == "watch_event"), key=lambda e: e.get("ts_utc", "")):
        t, k, slug = _t(e.get("ts_utc", "")), e.get("kind"), e.get("slug") or "?"
        if t is None:
            continue
        if k == "ledger-wake":
            ch = e.get("channel") or "ledger"
            note = str(e.get("note", ""))
            if ch == "ledger":  # emitted before delivery: a deferred delivery repeated every tick
                p = last.get(slug)
                last[slug] = (t, note)
                if p and p[1] == note and (t - p[0]).total_seconds() <= LEGACY_COLLAPSE_S:
                    continue
            cs = [c for c in str(e.get("causes", "")).split("+") if c] or \
                [c.lower() for c in note.split(",") if c]
            out.append({"ts": e["ts_utc"], "t": t, "slug": slug, "causes": cs, "channel": ch,
                        "session": e.get("session", ""), "ecosystem": e.get("ecosystem", ""), "legacy": ch == "ledger"})
        elif k == "health":
            m = HEALTH_RE.match(str(e.get("note", "")))
            if not m or "FAILED" in m.group(2) or "dry-run" in m.group(2) or not m.group(2).startswith(HEALTH_DIRECT):
                continue
            out.append({"ts": e["ts_utc"], "t": t, "slug": slug, "causes": m.group(1).split("+"),
                        "channel": channel(m.group(2)), "session": "", "ecosystem": "", "legacy": False})
    return out


# ---- the class of one wake -------------------------------------------------------------------------------------------

def _wkey(e: dict) -> tuple:
    return (e.get("target") or "", re.sub(r"\W+", " ", str(e.get("holder", ""))).strip()[:40].lower())


def _same_wait(a, b) -> bool:
    """Two waits name the same thing: the same target, or (one has none) the same holder's opening words."""
    if a is None or b is None:
        return False
    if a[0] and b[0]:
        return a[0] == b[0]
    return a[1] == b[1]


def is_write(e: dict) -> bool:
    """A ledger write in telemetry form (ledger.as_telemetry): `ledger_<type>`, or a `state` as session_transition."""
    return str(e.get("type", "")).startswith("ledger_") or (e.get("type") == "session_transition" and e.get("via") == "ledger")


class _Writes(list):
    """A role's writes, oldest first, with their times kept for bisection."""
    def __init__(self, xs):
        super().__init__(sorted(xs, key=lambda e: e["_t"]))
        self.ts = [e["_t"] for e in self]

    def at(self, t):  # the first write at or after t
        return bisect.bisect_left(self.ts, t)


def classify(wake: dict, writes: list[dict], until: dt.datetime | None, jobs: list[dt.datetime] = ()) -> tuple[str, list]:
    """(A, B or C, the reasons) for one wake, from the woken role's ledger writes (`writes`, oldest first, each with
    `_t`) up to `until` (its next wake) or WINDOW_S, and its job starts (`jobs`)."""
    t0 = wake["t"]
    t1 = t0 + dt.timedelta(seconds=WINDOW_S)
    if until is not None and until < t1:
        t1 = until
    t_from = t0 - dt.timedelta(seconds=SLACK_S)
    i = bisect.bisect_left([e["_t"] for e in writes], t_from) if not isinstance(writes, _Writes) else writes.at(t_from)
    prev_wait = prev_q = None
    for e in reversed(writes[:i]):  # the role's last wait and queue before the wake
        if prev_wait is None and e.get("type") == "session_transition" and e.get("to_state") == "waiting":
            prev_wait = _wkey(e)
        elif prev_q is None and e.get("type") == "ledger_queue":
            prev_q = e
        if prev_wait is not None and prev_q is not None:
            break
    win = []
    for e in writes[i:]:
        if e["_t"] >= t1:
            break
        win.append(e)
    asked = "msg-request" in wake["causes"]
    why = []
    for e in win:
        ty = e.get("type")
        if ty in ("ledger_claim", "ledger_done", "ledger_offer"):
            why.append(ty[len("ledger_"):])
        elif ty == "ledger_release":
            why.append("decline" if e.get("kind") == "decline" else "release")
        elif ty == "ledger_msg":
            # an ack is the deliverable when a request woke the role; after any other wake it is bookkeeping
            if len(str(e.get("text", ""))) >= SUBSTANTIVE_MSG and (e.get("kind") != "ack" or asked):
                why.append("msg")
        elif ty == "session_transition" and e.get("to_state") == "waiting":
            k = _wkey(e)
            if not _same_wait(k, prev_wait):
                why.append("new-wait")
            prev_wait = k
        elif ty == "ledger_queue":
            changed = prev_q is None or e.get("active") != prev_q.get("active") or \
                set(e.get("next") or []) != set(prev_q.get("next") or [])
            if changed and not UNPROD_RE.search(str(e.get("reason", ""))):
                why.append("queue-change")
            prev_q = e
    if any(t0 - dt.timedelta(seconds=SLACK_S) <= j < t1 for j in jobs):
        why.append("job-start")
    if any(x != "decline" for x in why):
        return "C", why
    return ("B" if win else "A"), why


def classify_all(evs: list[dict], since: dt.datetime | None = None, until: dt.datetime | None = None) -> list[dict]:
    """Every delivered wake in [since, until) with `cls` and `why` (and the woken role's session where the ledger
    names one), from telemetry-schema events: the local log with the ledger folded in (ledger.as_telemetry)."""
    wakes = delivered(evs)
    writes, jobs = collections.defaultdict(list), collections.defaultdict(list)
    for e in evs:
        t = _t(e.get("ts_utc", ""))
        if t is None:
            continue
        if is_write(e):
            writes[e.get("slug", "?")].append(dict(e, _t=t))
        elif e.get("type") == "watch_event" and e.get("kind") == "job-start" and e.get("slug"):
            jobs[e["slug"]].append(t)
    writes = {k: _Writes(v) for k, v in writes.items()}
    nxt = {}
    out = []
    for w in reversed(wakes):
        w = dict(w)
        w["cls"], w["why"] = classify(w, writes.get(w["slug"], []), nxt.get(w["slug"]), jobs.get(w["slug"], []))
        nxt[w["slug"]] = w["t"]
        if not w["session"] or w["session"] in (w["slug"], "health"):
            prior = [e for e in writes.get(w["slug"], []) if e["_t"] <= w["t"] and e.get("session")]
            w["session"] = prior[-1]["session"] if prior else ""
        out.append(w)
    out.reverse()
    return [w for w in out if (since is None or w["t"] >= since) and (until is None or w["t"] < until)]


# ---- cold-wake cost: per harness ---------------------------------------------------------------------------------------

_PATHS: dict[str, str] | None = None
_DAY_CALLS: dict[tuple, tuple] = {}


def _claude_paths() -> dict[str, str]:
    global _PATHS
    if _PATHS is None:
        _PATHS = {}
        try:
            import context_cost
            for d in context_cost.claude_dirs():
                for f in glob.glob(os.path.join(d, "projects", "*", "*.jsonl")):
                    _PATHS[os.path.basename(f)[:-len(".jsonl")]] = f
        except Exception:  # noqa: BLE001 - no transcripts is no cost, said as uncosted
            pass
    return _PATHS


def _claude_path(session: str) -> str:
    if not session:
        return ""
    paths = _claude_paths()
    return paths.get(session) or next((p for k, p in paths.items() if k.startswith(session[:8])), "")


def claude_cold_cost(session: str, t0: dt.datetime) -> float | None:
    """The cold-start write cost of the turn a wake started (its first call, when that call wrote more than half its
    context fresh; 0.0 when warm), from the session's Claude transcript; None when it is not on this host."""
    import context_cost as cc
    p = _claude_path(session)
    if not p:
        return None
    lo = t0 - dt.timedelta(seconds=60)
    hi = t0 + dt.timedelta(seconds=WINDOW_S)
    day = lo.replace(hour=0, minute=0, second=0, microsecond=0)
    key = (p, day)
    if key not in _DAY_CALLS:  # one read of a transcript per UTC day, however many wakes fall in it
        if len(_DAY_CALLS) > 64:
            _DAY_CALLS.clear()
        _DAY_CALLS[key] = cc.read_session(p, day, day + dt.timedelta(days=1, seconds=2 * WINDOW_S))
    calls, turns = _DAY_CALLS[key]
    start = next((t for t in turns if lo <= t < hi), None)
    first = next((c for c in calls if (c[0] >= start if start is not None else lo <= c[0] < hi)), None)
    if first is None:
        return None
    if first[1] > cc.COLD_MIN_CTX and (first[3] + first[4]) > 0.5 * first[1]:
        return cc.WEIGHTS["w1h"] * first[3] + cc.WEIGHTS["w5m"] * first[4]
    return 0.0


def claude_fresh_first_turn(session: str) -> float | None:
    """Tokens a session's first turn did not read from cache (cache writes and uncached input, calls deduplicated by
    message id), from its Claude transcript; None when it is not on this host."""
    import context_cost as cc
    p = _claude_path(session)
    if not p:
        return None
    far = dt.datetime(9999, 1, 1, tzinfo=dt.timezone.utc)
    calls, turns = cc.read_session(p, dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc), far)
    if not calls:
        return None
    end = turns[1] if len(turns) > 1 else far
    return float(sum(c[3] + c[4] + c[5] for c in calls if c[0] < end))


# ecosystem -> (cold-wake cost of a wake's turn, fresh tokens of a session's first turn). Another harness adds its
# readers here; a harness without one is reported as uncosted.
COLD_READERS = {"claude": (claude_cold_cost, claude_fresh_first_turn)}


# ---- one shoal and UTC day ---------------------------------------------------------------------------------------------

def day_block(evs: list[dict], day: str, roles: dict[str, str] | None = None, cost: bool = True) -> dict:
    """The wake economy of one UTC day, for a snapshot row: delivered wakes, role-days, A/B/C, unproductive causes,
    the cold-wake cost where the harness can be read, and the first turns of new incarnations. `roles` maps slug to
    ecosystem (a spec's roles; None: every writer but `user` and `shoal`)."""
    t0 = _t(day + "T00:00:00Z")
    t1 = t0 + dt.timedelta(days=1)
    ws = classify_all(evs, t0, t1)
    known = (lambda s: s in roles) if roles is not None else (lambda s: s not in ("user", "shoal", "?"))
    ws = [w for w in ws if known(w["slug"])]
    rd = {w["slug"] for w in ws}
    rd |= {e.get("slug") for e in evs if is_write(e) and str(e.get("ts_utc", "")).startswith(day) and known(e.get("slug"))}
    cls = collections.Counter(w["cls"] for w in ws)
    unprod = collections.Counter(c for w in ws if w["cls"] in "AB" for c in w["causes"])
    out = {"v": 1, "delivered": len(ws), "role_days": len(rd), "A": cls["A"], "B": cls["B"], "C": cls["C"],
           "legacy": sum(1 for w in ws if w["legacy"]), "unproductive_causes": dict(unprod),
           "cold_cost_eq": 0.0, "cold_wakes": 0, "costed": 0, "uncosted": 0,
           "fresh_tokens": 0.0, "incarnations": 0, "fresh_measured": 0}
    if not cost:
        return out
    for w in ws:
        eco = (roles or {}).get(w["slug"]) or w.get("ecosystem") or ""
        reader = COLD_READERS.get(eco)
        c = reader[0](w["session"], w["t"]) if reader else None
        if c is None:
            out["uncosted"] += 1
            continue
        out["costed"] += 1
        out["cold_wakes"] += c > 0
        out["cold_cost_eq"] = round(out["cold_cost_eq"] + c, 1)
    for e in evs:
        if e.get("type") != "handover" or e.get("phase") != "first-turn" or not str(e.get("ts_utc", "")).startswith(day):
            continue
        if not known(e.get("slug")):
            continue
        out["incarnations"] += 1
        eco = (roles or {}).get(e.get("slug")) or e.get("ecosystem") or ""
        reader = COLD_READERS.get(eco)
        f = reader[1](e.get("new_session") or "") if reader else None
        if f is not None:
            out["fresh_measured"] += 1
            out["fresh_tokens"] += f
    return out


def startdoc_block(spec) -> dict:
    """Role start docs, and how many have a header over their repository's cap (startdoc.header_stats), now."""
    import startdoc
    n = over = 0
    for r in spec.roles:
        if not r.doc:
            continue
        try:
            with open(os.path.expanduser(r.doc), errors="replace") as fh:
                hs = startdoc.header_stats(r.doc, fh.read())
        except Exception:  # noqa: BLE001 - an unreadable doc is not counted
            continue
        n += 1
        over += bool(hs.get("over"))
    return {"docs": n, "over_cap": over}


def spec_days(spec, days: list[str]) -> dict[str, dict]:
    """{day: block} for a shoal over `days`, from its local telemetry and its ledger clone (read only; no sync)."""
    from ledger import Ledger, as_telemetry
    from shoal_telemetry import load, resolve_dir
    if not days:
        return {}
    lo, hi = _t(min(days) + "T00:00:00Z"), _t(max(days) + "T00:00:00Z") + dt.timedelta(days=1)
    evs = [e for e in load(resolve_dir(None, spec.sid), spec.sid, lo - dt.timedelta(hours=1), hi + dt.timedelta(hours=1))
           if not is_write(e)]
    try:
        led = Ledger(spec.sid, root=spec.ledger_dir or "", sync=False)
        evs += as_telemetry(led, spec, lo - dt.timedelta(days=2), hi + dt.timedelta(hours=1))
    except Exception as exc:  # noqa: BLE001 - no ledger: the wakes are listed, every one in class A, so say it
        print(f"wake economy: no ledger for {spec.sid}: {exc}", file=sys.stderr)
    roles = {r.slug: r.ecosystem for r in spec.roles}
    docs = startdoc_block(spec)
    out = {}
    for d in days:
        b = day_block(evs, d, roles)
        b["startdocs"] = docs
        out[d] = b
    return out


SUMS = ("delivered", "role_days", "A", "B", "C", "legacy", "cold_cost_eq", "cold_wakes", "costed", "uncosted",
        "fresh_tokens", "incarnations", "fresh_measured")


def rollup(blocks: list[dict]) -> dict | None:
    """Sums over days (None when no day has a block), with the newest day's start-doc count."""
    blocks = [b for b in blocks if b]
    if not blocks:
        return None
    a = {k: 0 for k in SUMS}
    causes_ = collections.Counter()
    for b in blocks:
        for k in SUMS:
            a[k] += b.get(k) or 0
        causes_.update(b.get("unproductive_causes") or {})
    a["unproductive_causes"] = dict(causes_)
    a["startdocs"] = blocks[-1].get("startdocs")
    a["days"] = len(blocks)
    return a


def ratios(a: dict | None) -> dict:
    """Delivered and unproductive (A+B) wakes per role-day, cold-wake cost per role-day (M cost-eq, over the role-days
    of costed wakes' share), fresh first-turn tokens per new incarnation (k)."""
    none = {"wakes_per_role_day": None, "unproductive_wakes_per_role_day": None, "unproductive_share": None,
            "cold_wake_cost_m_per_role_day": None, "fresh_first_turn_k": None, "startdocs_over_cap": None}
    if not a:
        return none
    rd = a["role_days"]
    out = dict(none)
    if rd:
        out["wakes_per_role_day"] = round(a["delivered"] / rd, 3)
        out["unproductive_wakes_per_role_day"] = round((a["A"] + a["B"]) / rd, 3)
        if a["costed"]:
            # the costed wakes stand for all of them: scale by the costed share so an uncosted host is not read as free
            out["cold_wake_cost_m_per_role_day"] = round(a["cold_cost_eq"] / 1e6 / rd * a["delivered"] / a["costed"], 3)
    if a["delivered"]:
        out["unproductive_share"] = round((a["A"] + a["B"]) / a["delivered"], 3)
    if a["fresh_measured"]:
        out["fresh_first_turn_k"] = round(a["fresh_tokens"] / a["fresh_measured"] / 1000, 1)
    if a.get("startdocs"):
        out["startdocs_over_cap"] = a["startdocs"].get("over_cap")
    return out


def top_causes(a: dict | None, n: int = 5) -> list[tuple[str, int]]:
    return collections.Counter((a or {}).get("unproductive_causes") or {}).most_common(n)


if __name__ == "__main__":  # a quick look: python3 wake_economy.py <spec> <day>
    from roles import ShoalSpec
    print(json.dumps(spec_days(ShoalSpec.load(sys.argv[1]), sys.argv[2:]), indent=1))
