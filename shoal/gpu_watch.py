#!/usr/bin/env python3
"""`shoal gpu-watch`: an opt-in watch that notices this host's GPUs sitting idle and acts on it in measured steps.

Armed per set of GPUs on this host for a bounded period (a long queue of GPU work is expected), it runs from a
systemd user timer every 2 minutes (`shoal gpu-watch tick`). A GPU is idle when every one of this host's own
`resource_sample` records (`resources watch`) in the last `--idle-min` shows it under 5% utilization and 1 GiB of
VRAM; a GPU a lease holds counts as idle only when the same holder held it through that window. Held-but-idle is a
primary failure mode (a job that died, a reservation never launched), so held and unheld idle GPUs go through the
same ladder; only a maintenance window skips it.

The ladder, by how long the set has been idle (each threshold configurable, `[gpu_watch]` and `on` flags):

  L1  idle >= idle_min: deterministic facts (pool reservations on every pool host, the armed shoal's role table) and
      a factual note where tier 1 can say something specific, no model: the role holding an idle GPU, the owner of a
      reservation waiting on another host that the idle set fits. The operator gets one async `GPU-WATCH:` note.
  L2  idle >= model_min: one model evaluation (paid `model` until today's `paid_budget_*`, then `free_model`) over
      the facts (the free model is checked to be still free before each call, and replaced when it is not:
      ensure_free); a `nudge`, `wake` (a nudge naming runnable GPU work) or `ask_lead` verdict is one async mail, never a
      wake. The model is called again only when the facts' fingerprint (lane states and GPU holders, nothing that
      changes every turn) changes or `recheck_min` passes: a `none` (legitimately blocked) costs nothing more until
      something changes. A queued plan that will take the idle GPUs soon (a request waiting for them on this host)
      is a `none` without a model call. When no model answers, the verdict is `unjudged`: no mail, and L4 applies.
  L3  a WAKE only after a model evaluation: the role the model said has runnable GPU work was mailed, has had
      `wake_grace_min` and written nothing to the ledger since, the GPUs are still idle and it is not mid-turn. At
      most one wake per role per episode and `wakes_day` per set per day; `--no-wake` turns L3 off.
  LL  `lead_min` (0: off) set and idle that long, with GPUs nobody holds and no queued plan that will take them: the
      `--notify` lead is woken whatever the model said, again every `recheck_min` while it lasts (LEAD_WAKES_DAY). The
      first role the model names in an episode gets its `wake_grace_min` before that, once.
  L4  still idle `escalate_grace_min` after the wake (or after an L2 verdict other than none, when no wake applies):
      one `GPU-WATCH ESCALATE:` request to the operator, the only message meant to wake them. Once per episode.

Role mail is a plain ledger `msg` from the system writer, kind info: under `features.workwake` the role's watcher
holds it as mail for the next boundary (ledger_watch.actionable); without workwake every msg wakes its role, so none
is sent and the operator note says what would have been. Every episode, step and outcome is logged to
`<data_root>/_gpu_watch/log.jsonl` (`report` reads it, to tune the thresholds from data).
"""
from __future__ import annotations

import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

IDLE_UTIL_PCT = 5.0
IDLE_VRAM_MIB = 1024.0
STALE_S = 180.0        # the sampler writes every 15 s: no sample for 3 minutes is a dead or stopped sampler
COVER_S = 90.0         # the oldest sample in the window must be this close to its start (no gap hides a busy spell)
WORK_LIST_MAX = 24000  # characters of the lead's work list given to the model: its top, so the list is ranked
WORK_LIST_CELL, WORK_LIST_LINE = 200, 400  # of a table cell, of any other line: one entry's notes must not hide the next
FACTS_EVERY_S = 600.0  # after L1, the pool probes and role table are re-read at most this often per episode
UNIT = "shoal-gpu-watch"
ON_CALENDAR = "*:0/2"
VERDICTS = ("none", "nudge", "wake", "ask_lead")
LEAD_WAKES_DAY = 6  # LL wakes per armed set per UTC day
UNJUDGED = "unjudged"  # no model answered (no route, an invalid reply, the daily cap): unknown, never a `none`
PREFIX = "GPU-IDLE:"
NOTE = "GPU-WATCH:"
ESCALATE = "GPU-WATCH ESCALATE:"
PROMPT = """You watch GPUs for a group of agent roles that coordinate through a shared ledger. The GPUs listed under
`idle` have been idle (no utilization, no VRAM in use) since `idle_since` while GPU work was expected; `holder` names
a lease or reservation holding one. Decide whether one short message would get them used. A message is cheap: the
role reads it at its next boundary. Be conservative: a role waiting on something real (an ask to the maintainer, CI,
its own job, a review) is legitimately blocked and must not be nudged. `queued_plans` lists GPU work already queued
for these GPUs (a request waiting in line for them, with its role and when it started waiting): a GPU a plan will take
is spoken for, not unowned, even when every lane looks blocked. `ready_work`, when given,
is the lead's ranked list of GPU work still to run: an entry it marks ready, that fits an idle GPU and is not running or
queued already, can start NOW, so choose `wake` for its owner and name the entry in the message (the highest ranked one
first; `ask_lead` when it has no owner). A role that only waits on a job, a capture or a reply that does not need the idle
GPU is not blocked from starting such an entry. Choose:
  none      nobody should be told (legitimately blocked, or no GPU work exists);
  nudge     one named role has GPU work it could pick up, but it is not clearly runnable now;
  wake      one named role has GPU work it can run NOW (its active or next item needs a GPU, or it holds an idle GPU);
  ask_lead  GPU work exists but no single role clearly owns it.
Reply with one JSON object only, no prose:
{"verdict": "none"|"nudge"|"wake"|"ask_lead", "role": "<role slug for nudge or wake, else empty>",
 "reason": "<one line>", "message": "<the message to send, at most 300 characters, empty for none>"}

Facts:
"""
# Measured 2026-12-28: a lead's list said that an empty card is no fault, and some fifty evaluations of a day answered `none`
# while four GPUs stood idle.
LIST_RULE = """A remark in `ready_work` that idle GPUs are fine or belong to someone else is no reason for `none`: when no
entry there fits an idle GPU that nobody holds and no plan will take, choose `ask_lead` and ask for one.
"""


def now_utc(t: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(time.time() if t is None else t,
                                           datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text: str) -> float | None:
    try:
        return datetime.datetime.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


# ---- state -------------------------------------------------------------------------------------------

def state_dir() -> str:
    return os.path.join(config.data_root(), "_gpu_watch")


def _sets_path() -> str:
    return os.path.join(state_dir(), "sets.json")


def log_path() -> str:
    return os.path.join(state_dir(), "log.jsonl")


def load_sets() -> dict:
    try:
        with open(_sets_path()) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_sets(sets: dict) -> None:
    os.makedirs(state_dir(), exist_ok=True)
    tmp = _sets_path() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(sets, fh, indent=1, sort_keys=True)
    os.replace(tmp, _sets_path())


_CLOCK: list[float] = []  # the tick's clock, so a test's simulated time stamps the log too


def log(name: str, event: str, **fields) -> None:
    os.makedirs(state_dir(), exist_ok=True)
    t = _CLOCK[-1] if _CLOCK else time.time()
    with open(log_path(), "a") as fh:
        fh.write(json.dumps({"ts": now_utc(t), "t": t, "set": name, "event": event, **fields},
                            sort_keys=True, default=str) + "\n")


class Locked:
    def __enter__(self):
        os.makedirs(state_dir(), exist_ok=True)
        self.fh = open(os.path.join(state_dir(), "lock"), "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.fh.close()


# ---- this host's samples -------------------------------------------------------------------------------

def samples_dir() -> str:
    """Where `resources watch` writes (resource_usage.defaults: `<data_root>/_resources`)."""
    return os.path.join(config.data_root(), "_resources")


def recent_samples(host: str, since: float, directory: str = "") -> list[dict]:
    """This host's `resource_sample` records at or after `since`, oldest first (only the newest files' tails), from
    `directory` (the sampler's `--directory`) or samples_dir()."""
    files = sorted(glob.glob(os.path.join(directory or samples_dir(), host, "events-*.jsonl")))[-2:]
    out = []
    for f in files:
        try:
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - (4 << 20)))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"resource_sample"' not in line:
                continue
            try:
                v = json.loads(line)
            except ValueError:
                continue  # a torn final append, or the first line cut by the seek
            if isinstance(v, dict) and v.get("type") == "resource_sample" and float(v.get("ts") or 0) >= since:
                out.append(v)
    return sorted(out, key=lambda s: s["ts"])


def _gpu(sample: dict, uuid: str) -> dict:
    return next((g for g in sample.get("gpus") or [] if g.get("uuid") == uuid), {})


def gpu_idle(g: dict) -> bool:
    """Idle needs a measured utilization: a missing metric is never read as zero. A runtime-suspended card is the
    exception: the driver refuses to read its busy counter while it sleeps (amdgpu returns EBUSY), and a card that
    sleeps runs nothing, so suspended counts as idle, as it does for placement (`resource_usage`)."""
    u, v = g.get("utilization_pct"), g.get("vram_used_mib")
    vram_low = not isinstance(v, (int, float)) or v < IDLE_VRAM_MIB
    if u is None and g.get("runtime_status") == "suspended":
        return vram_low
    return isinstance(u, (int, float)) and u < IDLE_UTIL_PCT and vram_low


def gpu_busy(g: dict) -> bool:
    u, v = g.get("utilization_pct"), g.get("vram_used_mib")
    return (isinstance(u, (int, float)) and u >= IDLE_UTIL_PCT) or (isinstance(v, (int, float)) and v >= IDLE_VRAM_MIB)


def held_by(sample: dict) -> dict[str, str]:
    """{device uuid: holder} for every GPU a lease in the sample holds."""
    out = {}
    for lease in sample.get("leases") or []:
        if lease.get("gpu_reserved"):
            for d in lease.get("devices") or []:
                out[str(d)] = str(lease.get("holder") or lease.get("key") or "?")
    return out


def observe(rec: dict, samples: list[dict], now: float) -> dict:
    """What the samples say about this set: {"skip": why} or {gpus, idle, holders, busy, latest}. A held GPU is idle
    only when one holder held it through the whole window (a job that just got its lease is still loading)."""
    if not samples or now - float(samples[-1]["ts"]) > STALE_S:
        return {"skip": "stale" if samples else "no-samples"}
    latest = samples[-1]
    present = [str(g.get("uuid")) for g in latest.get("gpus") or [] if g.get("uuid")]
    uuids = present if rec.get("gpus") in ("all", None) else [u for u in rec["gpus"] if u in present]
    if not uuids:
        return {"skip": "no-gpus"}
    start = now - float(rec["idle_min"]) * 60
    win = [s for s in samples if float(s["ts"]) >= start]
    covered = bool(win) and float(win[0]["ts"]) <= start + COVER_S
    last2 = samples[-2:]
    busy = [u for u in uuids if len(last2) == 2 and all(gpu_busy(_gpu(s, u)) for s in last2)]
    holders = {u: held_by(latest).get(u, "") for u in uuids}
    held = [held_by(s) for s in win]
    idle = [u for u in uuids if covered and all(gpu_idle(_gpu(s, u)) for s in win)
            and all(h.get(u, "") == holders[u] for h in held)]
    return {"gpus": uuids, "busy": busy, "holders": holders, "latest": latest, "idle": idle}


# ---- facts ---------------------------------------------------------------------------------------------

def pool_facts() -> list[dict]:
    """Every pool host's GPUs and reservations, as `shoal pool status` reads them (probes cached 20 s)."""
    import pool_cli
    try:
        hosts = pool_cli.capacities(pool_cli.gather(), time.time())
    except Exception as exc:  # noqa: BLE001 - facts are best effort; the idle finding stands without them
        return [{"error": str(exc)[:160]}]
    keep = ("id", "for", "state", "want", "waiting", "waiting_since", "until", "position")
    return [{"name": h.get("name"), "fresh": h.get("fresh"),
             "gpus": [{k: g.get(k) for k in ("uuid", "vendor", "name", "vram_gib")} for g in h.get("gpus") or []],
             "reservations": [{k: r.get(k) for k in keep} | {"devices": [d.get("uuid") for d in r.get("devices") or []
                                                                       if isinstance(d, dict)]}
                              for r in h.get("reservations") or []]} for h in hosts]


def last_events(view) -> dict[str, str]:
    last: dict[str, str] = {}
    for e in view.ledger.events():
        last[e.get("by", "")] = max(last.get(e.get("by", ""), ""), e.get("ts", ""))
    return last


def role_facts(spec, view) -> dict:
    from roles import host_of
    last = last_events(view)
    out = {}
    for r in spec.roles:
        st = view.role_state(r.slug) or {}
        q = view.current_queue(r.slug) or {}
        out[r.slug] = {"state": st.get("state"), "sub": st.get("sub"), "target": st.get("target"),
                       "blocked_on": st.get("blocked_on"),
                       "active": str(q.get("active") or [c.get("item") for c in view.active(r.slug)] or "")[:160],
                       "next": [str(x)[:120] for x in (q.get("next") or [])[:3]], "asks": len(q.get("asks") or []),
                       "parked": bool(r.parked), "host": host_of(r, spec) or config.server(),
                       "last_event_utc": last.get(r.slug, "")}
    return out


def lane(r: dict) -> list:
    """A role's lane state as the fingerprint reads it: working, waiting or idle, the kind of wait, the kind of
    target (`gh-run`, `lease`, ...: not its id, which is new every CI run), what it is blocked on, and parked. Never
    heartbeat times, counters, the active item's text or anything else that changes every turn."""
    target = str(r.get("target") or "")
    return [r.get("state") or "", r.get("sub") or "", target.split(":", 1)[0], r.get("blocked_on") or "",
            bool(r.get("parked"))]


def fingerprint(facts: dict) -> str:
    """What a re-evaluation would be about: which unit or role holds which GPU of the set, and each role's lane state
    (`lane`), and the lead's work list when one is set (a new entry is news). Nothing else: a fingerprint that moved with every heartbeat spent the day's model calls by 03:00Z and
    left two idle cards unwatched for the rest of the day. The same fingerprint means no new model call."""
    roles = {s: lane(r) for s, r in sorted((facts.get("roles") or {}).items())}
    parts = {"holders": facts.get("holders") or {}, "roles": roles}
    if facts.get("ready_work"):  # only with a list, so a set without one keeps its fingerprints
        parts["ready_work"] = facts["ready_work"]
    blob = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


def _wants(want, gpus: list[str]) -> tuple[list[str], int]:
    """(the set's GPUs a request names, its count of any GPU): `gpu@<uuid>,gpus:N,cpu-heavy` text for a pool request,
    or a lease queue row's list of uuids (`all` is every GPU, so every GPU of the set)."""
    named, count = [], 0
    for t in (str(x).strip() for x in (want if isinstance(want, list) else str(want or "").split(","))):
        if t == "all":
            named += gpus
        elif t.startswith("gpus:") and t[5:].isdigit():
            count += int(t[5:])
        elif t and t != "cpu-heavy":
            named.append(t[4:] if t.startswith("gpu@") else t)
    return [u for u in dict.fromkeys(named) if u in gpus], count


def queued_plans(pool: list[dict], host: str, gpus: list[str], lease_queue: list, sid: str) -> list[dict]:
    """GPU work queued for later on this set's GPUs: pool requests waiting in line on this host, and the lease
    provider's own queue here, each with its role (`<shoal>/<role>` for a pool request), the GPUs it wants, its place
    in line, since when it waits and why, and its expected start when the record carries one (a waiting request
    usually has none: it starts when what it waits on frees)."""
    out = []
    for h in pool or []:
        if h.get("name") != host:
            continue
        for r in h.get("reservations") or []:
            if (r.get("state") or "held") != "waiting":
                continue
            mine, count = _wants(r.get("want"), gpus)
            if not mine and not count:
                continue
            owner_sid, _, role = str(r.get("for") or "").partition("/")
            out.append({"source": "pool request", "id": r.get("id"), "for": r.get("for"),
                        "role": role if owner_sid == sid else "", "gpus": mine or f"any {count}", "count": count,
                        "named": mine,
                        "position": r.get("position"), "waiting_since": r.get("waiting_since"),
                        "waiting": r.get("waiting"), "expected_start": r.get("expected_start")})
    for i, q in enumerate(lease_queue or []):
        if not isinstance(q, dict) or str(q.get("key") or "") != "gpu":
            continue
        mine, count = _wants(q.get("want") or ["all"], gpus)
        if not mine and not count:
            continue
        since = q.get("since")
        out.append({"source": "lease queue", "id": f"ticket {i + 1}", "for": q.get("waiter"), "role": "",
                    "gpus": mine or f"any {count}", "count": count, "named": mine, "position": i + 1,
                    "waiting_since": now_utc(since) if isinstance(since, (int, float)) else since,
                    "waiting": "", "expected_start": None})
    return out


def plans_cover(plans: list[dict], idle: list[dict], now: float, soon_s: float) -> list[dict]:
    """The pool requests that will take every idle GPU soon, or [] when some idle GPU is not spoken for. A request is
    soon when its expected start is within `soon_s`, or, with none known, when it has waited less than `soon_s` (a
    live request retries every few seconds; one waiting longer with the card it wants idle is a finding for the
    model, not a reason to stay quiet). A held idle GPU is never covered: its holder is the one to act."""
    if not idle or any(g.get("holder") for g in idle):
        return []
    soon = []
    for p in plans:
        if p.get("source") != "pool request":
            continue
        start = _epoch(p.get("expected_start") or "") if p.get("expected_start") else None
        since = _epoch(p.get("waiting_since") or "")
        if (start is not None and start - now <= soon_s) or (start is None and since is not None
                                                              and now - since < soon_s):
            soon.append(p)
    left = [g["uuid"] for g in idle if not any(g["uuid"] in p["named"] for p in soon)]
    return soon if soon and len(left) <= sum(p["count"] for p in soon) else []


def _gpu_row(g: dict) -> dict:
    mib = g.get("vram_total_mib")
    return {"uuid": g.get("uuid"), "name": g.get("name"), "vendor": g.get("vendor"),
            "vram_gib": round(mib / 1024, 1) if isinstance(mib, (int, float)) else None}


def reservation_fits(resv: dict, host: dict, idle: list[dict]) -> bool:
    """Could the idle set satisfy this waiting reservation (count, vendor, VRAM of what it asks for there)?"""
    need, vendors, vram = 0, set(), 0.0
    devs = {g.get("uuid"): g for g in host.get("gpus") or []}
    for tok in [t.strip() for t in str(resv.get("want") or "").split(",") if t.strip()]:
        if tok.startswith("gpus:") and tok[5:].isdigit():
            need += int(tok[5:])
            vendors |= {g.get("vendor") for g in devs.values() if g.get("vendor")}
            vram = max(vram, min((g.get("vram_gib") or 0 for g in devs.values()), default=0))
        elif tok.startswith("gpu@"):
            need += 1
            g = devs.get(tok[4:]) or {}
            vendors |= {g["vendor"]} if g.get("vendor") else set()
            vram = max(vram, g.get("vram_gib") or 0)
    if not need:
        return False
    ok = [g for g in idle if (len(vendors) != 1 or g.get("vendor") in vendors) and (g.get("vram_gib") or 0) >= vram]
    return len(ok) >= need


def waiting_elsewhere(facts: dict, sid: str) -> list[tuple[str, dict, str]]:
    """[(owning role, reservation, its host)] for reservations of this shoal waiting on another host that the
    unheld idle GPUs could satisfy: a factual note, no model."""
    free = [g for g in facts["idle"] if not g.get("holder")]
    out = []
    for h in facts.get("pool") or []:
        if h.get("name") in (None, facts["host"]):
            continue
        for r in h.get("reservations") or []:
            owner_sid, _, role = str(r.get("for") or "").partition("/")
            if (r.get("state") or "held") == "waiting" and owner_sid == sid and role and free \
                    and reservation_fits(r, h, free):
                out.append((role, r, h["name"]))
    return out


def holder_role(uuid: str, holder: str, facts: dict, spec) -> tuple[str, str]:
    """(the armed shoal's role behind the lease holding `uuid`, what it holds by) or ("", why not): a reservation on
    this host naming the device, else a job unit named `shoal-<id>-<role>-...` (jobs.unit_name)."""
    for h in facts.get("pool") or []:
        if h.get("name") != facts["host"]:
            continue
        for r in h.get("reservations") or []:
            if uuid in (r.get("devices") or []):
                owner_sid, _, role = str(r.get("for") or "").partition("/")
                if owner_sid == spec.sid and spec.role(role) is not None:
                    return role, f"reservation {r.get('id')}"
                return "", f"reservation {r.get('id')} for {r.get('for')}"
    pre = f"shoal-{spec.sid}-"
    if holder.startswith(pre):
        rest = holder[len(pre):]
        for r in sorted(spec.roles, key=lambda r: -len(r.slug)):
            if rest == r.slug or rest.startswith(r.slug + "-"):
                return r.slug, f"lease {holder}"
    return "", f"lease {holder}"


# ---- the model and its spend ---------------------------------------------------------------------------

def gw_config() -> dict:
    return config.gpu_watch()


def transport(model: str, prompt: str, workdir: str, timeout: float, usage: dict) -> str:
    """One model call, here or on `[gpu_watch] model_host`: a pool host that has the model CLI this one lacks."""
    import matcher
    host = gw_config()["model_host"]
    if not host or host == config.server():
        return matcher.call_opencode(model, prompt, workdir, timeout, usage=usage)
    return remote_call(host, model, prompt, timeout, usage)


def remote_call(host: str, model: str, prompt: str, timeout: float, usage: dict) -> str:
    """The same call made on `host` by its own `gpu-watch ask` (prompt on stdin, one JSON line back), so the session is
    created and deleted beside the server that holds it."""
    import matcher
    import routes as rt
    r = rt.route(host)
    if r is None:
        raise matcher.Unavailable(f"[gpu_watch] model_host {host}: no route")
    argv = rt.ssh_argv(r) + [rt.remote_cmd(r, "gpu-watch", "ask", "--model", model, "--timeout", f"{timeout:g}")]
    try:
        p = subprocess.run(argv, input=prompt, capture_output=True, text=True, timeout=timeout + 90)
    except subprocess.TimeoutExpired as exc:
        raise matcher.Transient(f"{host}: no answer after {timeout + 90:g}s") from exc
    try:
        d = json.loads((p.stdout or "").strip().splitlines()[-1])
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except (ValueError, IndexError) as exc:
        why = (p.stderr or p.stdout or "no output").strip()[-200:]
        raise matcher.Unavailable(f"{host}: rc={p.returncode} {why}") from exc
    usage.update(d.get("usage") or {})
    if "error" in d:
        if d.get("limited"):
            raise matcher.Limited(f"{host}: {d['error']}", float(d.get("until") or 0))
        raise (matcher.Transient if d.get("transient") else matcher.Unavailable)(f"{host}: {d['error']}")
    return str(d.get("text") or "")


def cmd_ask(a) -> int:
    """`gpu-watch ask`: the far side of remote_call. It always calls here, never on another host."""
    import matcher
    usage: dict = {}
    try:
        out = {"text": matcher.call_opencode(a.model, sys.stdin.read(), os.path.join(state_dir(), "model-work"), a.timeout,
                                             usage=usage)}
    except (matcher.Unavailable, matcher.Transient, OSError) as exc:
        out = {"error": str(exc)[:300], "transient": isinstance(exc, matcher.Transient)}
        if isinstance(exc, matcher.Limited):
            out.update(limited=True, until=exc.until)
    print(json.dumps(dict(out, usage=usage)))
    return 1 if "error" in out else 0


def work_list(rec: dict) -> str:
    """The lead's ranked list of GPU work (`on --work-list PATH`), read anew for each evaluation; "" when none is set.
    One that does not read is said in its place: an unknown list is not an empty one."""
    path = rec.get("work_list") or ""
    if not path:
        return ""
    try:
        with open(os.path.expanduser(path), errors="replace") as fh:
            text = compact_list(fh.read())
    except OSError as exc:
        return f"(the work list did not read: {exc.strerror or exc})"
    if len(text) <= WORK_LIST_MAX:
        return text
    kept = text[:WORK_LIST_MAX].rpartition("\n")[0] or text[:WORK_LIST_MAX]  # whole lines: half an entry names no owner
    return kept + f"\n(cut here: {text[len(kept):].strip().count(chr(10)) + 1} more line(s) not shown)"


def compact_list(text: str) -> str:
    """The list with long cells and lines shortened and links reduced to their words, every line kept. Measured
    2026-12-30: a lead's list of 98,684 characters began with 6,604 of change notes on one line and with finished
    entries, so its first 12,000 characters ended before the ready one, whose owner the model then guessed."""
    def short(s: str, n: int) -> str:
        return s if len(s) <= n else s[:n].rstrip() + " (..) "
    out = []
    for line in re.sub(r"\[([^\]\n]*)\]\([^)\s]*\)", r"\1", text).splitlines():
        out.append("|".join(short(c, WORK_LIST_CELL) for c in re.split(r"(?<!\\)\|", line))
                   if line.lstrip().startswith("|") else short(line, WORK_LIST_LINE).rstrip())
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def list_cut(rec: dict) -> str:
    """What the model does not see of the work list, for the operator; "" when it sees every line."""
    m = re.search(r"\(cut here: (\d+) more line", work_list(rec)[-80:])
    return f"the model does not see the last {m[1]} line(s) of the work list: keep open entries at its top" if m else ""


def parse_verdict(text: str, slugs: set[str], notify: str) -> dict:
    """The model's reply as a verdict, or ValueError. Strict: an unknown verdict, a nudge or wake to no known role,
    an ask_lead with no lead to ask, or a message missing where one is needed are all refused. `"runnable": true` on
    a nudge reads as a wake."""
    t = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        raise ValueError("no JSON object in the reply")
    d = json.loads(t[i:j + 1])
    if not isinstance(d, dict) or d.get("verdict") not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}")
    v = {k: str(d.get(k) or "").strip() for k in ("verdict", "role", "reason", "message")}
    if v["verdict"] == "nudge" and d.get("runnable") is True:
        v["verdict"] = "wake"
    v["message"] = v["message"][:300]
    if v["verdict"] in ("nudge", "wake") and v["role"] not in slugs:
        raise ValueError(f"{v['verdict']} names {v['role']!r}, not a role of this shoal")
    if v["verdict"] == "ask_lead" and not notify:
        raise ValueError("ask_lead with no --notify role armed")
    if v["verdict"] != "none" and not v["message"]:
        raise ValueError(f"a {v['verdict']} needs a message")
    return v


def _spend(rec: dict, model: str) -> dict:
    return rec["day"].setdefault("spend", {}).setdefault(model, {"calls": 0, "usd": 0.0, "costed": 0, "tokens": 0})


def paid_over(rec: dict, cfg: dict) -> bool:
    """Today's paid spend for this set is at its budget: USD when the route reports cost, else calls."""
    s = _spend(rec, cfg["model"])
    if s["costed"]:
        return s["usd"] >= cfg["paid_budget_usd_day"]
    return s["calls"] >= cfg["paid_budget_calls_day"]


def _models_path() -> str:
    return os.path.join(state_dir(), "models.json")


def _models_state() -> dict:
    try:
        with open(_models_path()) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def effective_free(cfg: dict) -> str:
    """The free model in use: a replacement recorded for the configured `free_model`, else that model. A new
    `[gpu_watch] free_model` in the host config is used as it stands (the old replacement no longer applies)."""
    st = _models_state()
    return st["free_model"] if st.get("replaced") == cfg["free_model"] and st.get("free_model") else cfg["free_model"]


def free_check(model: str, prefer: list[str], free_until: dict) -> dict:
    """matcher.free_replacement: `[gpu_watch] free_until` end dates, the `opencode models` listing and, for an
    `opencode/` id, the Zen pricing table; both caches under this watch's state, read at most every 6 hours."""
    import matcher
    return matcher.free_replacement(model, prefer, os.path.join(state_dir(), "free_pricing.json"), now=_now(),
                                    free_until=free_until, models_cache=os.path.join(state_dir(), "opencode_models.json"))


def _now() -> float:
    return _CLOCK[-1] if _CLOCK else time.time()


def ensure_free(name: str, spec, cfg: dict) -> str:
    """The free model to call now, or "" when none is free. Checked before every free call (free_check): a model past
    its `free_until` date, no longer listed, or priced in the Zen table is not called; the first free replacement
    (`free_fallbacks` order, then listed -free ids, then the table's free
    rows) is recorded so later ticks use it, logged, and the operator told once (async, GPU-WATCH:) to update
    `[gpu_watch] free_model`. With no replacement the model tier is skipped, said once per model."""
    model = effective_free(cfg)
    r = free_check(model, list(cfg.get("free_fallbacks") or []), dict(cfg.get("free_until") or {}))
    if r.get("free") is not False:
        return model
    st = _models_state()
    if r.get("replacement"):
        new = r["replacement"]
        os.makedirs(state_dir(), exist_ok=True)
        with open(_models_path() + ".tmp", "w") as fh:
            json.dump({"replaced": cfg["free_model"], "free_model": new, "from": model, "at": now_utc(_now())}, fh)
        os.replace(_models_path() + ".tmp", _models_path())
        log(name, "free-model-replaced", old=model, new=new, error=r.get("error", ""))
        send_user(spec, f"free model {model} is no longer free ({r.get('why')}): gpu-watch now "
                        f"uses {new}. Update `[gpu_watch] free_model` in the host config.")
        return new
    if st.get("no_free_told") != model:
        st["no_free_told"] = model
        os.makedirs(state_dir(), exist_ok=True)
        with open(_models_path(), "w") as fh:
            json.dump(st, fh)
        log(name, "free-model-none", old=model, error=r.get("error", ""))
        send_user(spec, f"free model {model} is no longer free ({r.get('why')}) and no free replacement was found: gpu-watch skips its "
                        "model step on the free tier. Set `[gpu_watch] free_model` (or free_fallbacks) in the host config.")
    return ""


def routes(name: str, rec: dict, cfg: dict) -> list[tuple[str, bool]]:
    """[(model, is the free tier)] in the order to try: the paid model within today's budget, then the free one."""
    if cfg["model"] == cfg["free_model"]:
        return [(cfg["model"], True)]
    if paid_over(rec, cfg):
        if not rec["day"].get("switched"):
            rec["day"]["switched"] = True
            log(name, "model-switch", to=effective_free(cfg), spend=_spend(rec, cfg["model"]))
        return [("", True)]
    return [(cfg["model"], False), ("", True)]


def free_models(name: str, spec, cfg: dict) -> list[str]:
    """The free tier's models in the order to try: the one in use (ensure_free), then each `free_fallbacks` entry that is
    known to be free now. A free tier refuses a model for hours once its usage limit is reached (measured 2026-12-25 to
    27: two gaps of 1.6 and 10.3 h, each after about 100 calls of a day, every verdict `unjudged`)."""
    first = ensure_free(name, spec, cfg)
    until = dict(cfg.get("free_until") or {})
    rest = [m for m in cfg.get("free_fallbacks") or [] if m != first and free_check(m, [], until).get("free") is True]
    return list(dict.fromkeys(([first] if first else []) + rest))


FREE_LIMIT_S = 3600.0  # the hold after a free usage limit whose refusal names no end
LIMIT_ESCALATE_S = 5400.0  # an escalation waits for the model's answer after the limit only when that comes this soon


def _free_limit_path() -> str:
    return os.path.join(state_dir(), "free-limit.json")


def free_limit_until(now: float) -> float:
    """When the account's free usage limit ends, 0.0 when none is known to hold now."""
    try:
        with open(_free_limit_path()) as fh:
            until = float(json.load(fh)["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0
    return until if until > now else 0.0


def hold_free(until: float, now: float) -> None:
    """No free model is asked before `until` (at most a day on): the limit is one for the account, so the fallbacks
    refuse with the first (measured 2026-12-27: four evaluations of four, and both models called by hand)."""
    until = min(until + 60, now + 86400) if until > now else now + FREE_LIMIT_S
    os.makedirs(state_dir(), exist_ok=True)
    tmp = f"{_free_limit_path()}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump({"until": until, "at": now}, fh)
    os.replace(tmp, _free_limit_path())


def _tokens(t) -> int:
    if isinstance(t, (int, float)):
        return int(t)
    if isinstance(t, dict):
        return sum(_tokens(v) for v in t.values())
    return 0


def ask_model(name: str, spec, facts: dict, notify: str, rec: dict, cfg: dict,
              now: float | None = None) -> tuple[dict | None, str, list]:
    """(verdict, "", calls) or (None, why, calls). Each route tried is one call against the daily cap, and its spend
    (cost and tokens when the reply reports them) is added to today's per-model record. The free tier's model is
    checked to be still free right before its call (free_models). A free model that fails, or answers with no valid
    verdict, hands on to the next `free_fallbacks` entry in the same evaluation, except at the account's free usage
    limit: then no free model is asked until it ends (hold_free)."""
    import matcher
    now = time.time() if now is None else now
    rules = PROMPT.replace("Reply with one JSON", LIST_RULE + "Reply with one JSON") if notify and facts.get("ready_work") else PROMPT
    prompt = rules + json.dumps(facts, indent=1, default=str)
    slugs = {r.slug for r in spec.roles}
    errs, calls = [], []
    todo = routes(name, rec, cfg)
    while todo:
        model, free = todo.pop(0)
        if rec["day"]["model_calls"] >= cfg["model_calls_day"]:
            errs.append("daily model-call cap reached")
            break
        if free is True and free_limit_until(now):
            errs.append("the account's free usage limit holds until "
                        + time.strftime("%H:%MZ", time.gmtime(free_limit_until(now))) + ": no free model asked")
            continue
        if free is True:  # the free tier: its models, each one try ("backup": already checked here)
            names = free_models(name, spec, cfg)
            if not names:
                errs.append("no free model available: the free tier was skipped")
                continue
            model, todo = names[0], [(m, "backup") for m in names[1:]] + todo
        rec["day"]["model_calls"] += 1
        usage: dict = {}
        s = _spend(rec, model)
        s["calls"] += 1
        try:
            text = transport(model, prompt, os.path.join(state_dir(), "model-work"), cfg["timeout_s"], usage)
        except (matcher.Unavailable, matcher.Transient, OSError) as exc:
            errs.append(f"{model}: {str(exc)[:120]}")
            calls.append({"model": model, "error": str(exc)[:120]})
            if free and isinstance(exc, matcher.Limited):
                hold_free(exc.until, now)
                todo = [t for t in todo if not t[1]]
            continue
        finally:
            if isinstance(usage.get("cost"), (int, float)):
                s["usd"] = round(s["usd"] + float(usage["cost"]), 6)
                s["costed"] += 1
            s["tokens"] += _tokens(usage.get("tokens"))
        calls.append({"model": model, **usage})
        try:
            return dict(parse_verdict(text, slugs, notify), model=model), "", calls
        except ValueError as exc:
            bad = f"{model}: invalid reply ({str(exc)[:120]})"
            if not free or not todo:
                return None, "; ".join(errs + [bad]), calls
            errs.append(bad)
            calls[-1]["error"] = "invalid reply"
    return None, "no route: " + "; ".join(errs), calls


# ---- delivery ------------------------------------------------------------------------------------------

def _ledger(spec):
    from ledger import Ledger, View
    led = Ledger(spec.sid, root=spec.ledger_dir)
    return led, View(led, spec)


def workwake(spec) -> bool:
    return bool((getattr(spec, "features", {}) or {}).get("workwake"))


def send_role(spec, slug: str, text: str) -> str:
    """Plain mail from the system writer: kind info, never --wake. Under features.workwake the role's watcher holds
    it as mail for the role's next boundary; without workwake every msg wakes its role, so none is sent."""
    if not workwake(spec):
        return f"NOT sent to {slug} (no features.workwake: a msg would wake it)"
    from ledger import SYSTEM_WRITER
    led, _ = _ledger(spec)
    led.append(SYSTEM_WRITER, "msg", to=slug, kind="info", text=f"{PREFIX} {text}"[:500])
    return f"mailed {slug}"


def send_user(spec, text: str, escalate: bool = False) -> str:
    """A routine note: one msg to `user`, kind info, prefixed GPU-WATCH: (the operator's seat watcher does not wake
    on it), never to a page channel. An escalation: kind request, prefixed GPU-WATCH ESCALATE:, the one meant to wake
    the operator; online it also goes to the page channels (health.deliver_page), offline it stays a ledger message
    read on return, as health.page_user defers its pages."""
    from ledger import SYSTEM_WRITER
    led, view = _ledger(spec)
    if not escalate:
        led.append(SYSTEM_WRITER, "msg", to="user", kind="info", text=f"{NOTE} {text}"[:500])
        return "operator: note"
    led.append(SYSTEM_WRITER, "msg", to="user", kind="request", ack=True, text=f"{ESCALATE} {text}"[:500])
    if view.user_offline() is not None:
        return "operator: escalation (offline, read on return)"
    import health
    return "operator: escalation" + health.deliver_page(spec, f"{ESCALATE} {text}")


def role_mid_turn(spec, slug: str) -> bool:
    """True only when the role's session is proven mid-turn (health.session_between_turns says False)."""
    import health
    role = spec.role(slug)
    if role is None or not role.session:
        return False
    try:
        return health.session_between_turns(role, health.claude_busy(), spec.dir) is False
    except Exception:  # noqa: BLE001 - an unknown turn state never blocks the wake; the backend's own wake holds it
        return False


def role_context_tokens(spec, slug: str) -> int | None:
    """The role's context size (context.tokens), recorded with each wake as its approximate cost."""
    try:
        import context
        role = spec.role(slug)
        return context.tokens(role) if role is not None else None
    except Exception:  # noqa: BLE001
        return None


def wake_role(spec, slug: str, reason: str) -> str:
    import health
    return health.request_wake_anywhere(spec, slug, reason, condition="gpu-idle")


# ---- the timer -----------------------------------------------------------------------------------------

def _unit_texts() -> tuple[str, str]:
    import systemd
    return (systemd.service_unit("shoal gpu idle watch", config.REPO_DIR, ["gpu-watch", "tick"]),
            systemd.timer_unit("shoal gpu idle watch timer", ON_CALENDAR))


def ensure_timer() -> str:
    import jobs
    d, reload = jobs.systemd_user_dir()
    svc, tmr = _unit_texts()
    os.makedirs(d, exist_ok=True)
    changed = False
    for ext, text in (("service", svc), ("timer", tmr)):
        p = os.path.join(d, f"{UNIT}.{ext}")
        try:
            same = open(p).read() == text
        except OSError:
            same = False
        if not same:
            with open(p, "w") as fh:
                fh.write(text)
            changed = True
    if reload:
        if changed:
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        r = subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], capture_output=True, text=True)
        return f"{UNIT}.timer " + ("enabled" if r.returncode == 0 else f"ENABLE FAILED: {(r.stderr or r.stdout)[-120:]}")
    return f"{UNIT}.timer written to {d} ({'new' if changed else 'unchanged'}; not enabled: redirected unit dir)"


def remove_timer() -> str:
    import jobs
    d, reload = jobs.systemd_user_dir()
    if reload:
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], capture_output=True)
    gone = []
    for ext in ("timer", "service"):
        p = os.path.join(d, f"{UNIT}.{ext}")
        if os.path.exists(p):
            os.remove(p)
            gone.append(os.path.basename(p))
    if reload and gone:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    return f"removed {', '.join(gone)}" if gone else "no timer to remove"


# ---- the tick ------------------------------------------------------------------------------------------

def _day(rec: dict, now: float) -> None:
    today = now_utc(now)[:10]
    if (rec.get("day") or {}).get("date") != today:
        rec["day"] = {"date": today, "model_calls": 0, "role_msgs": 0, "wakes": 0, "spend": {}}


def end_episode(name: str, rec: dict, outcome: str, now: float, dry: bool, detail: str = "") -> None:
    """Close the episode with its outcome; for `busy`, how long the set was idle and which step came last."""
    ep = rec.get("episode")
    if not ep:
        return
    if not dry:
        last = ep["steps"][-1] if ep.get("steps") else {}
        log(name, "episode-end", episode=ep["id"], outcome=outcome, detail=detail,
            idle_min=round((now - ep["since_ts"]) / 60, 1), steps=len(ep.get("steps") or []),
            last_step=last.get("type", ""), since_last_step_min=round((now - last["t"]) / 60, 1) if last else None,
            last_verdict=(ep.get("verdict") or {}).get("verdict", ""))
    rec["episode"] = None


def _load_spec(sid: str):
    from roles import ShoalSpec, find_spec
    return ShoalSpec.load(find_spec(sid))


def tick(dry: bool = False, now: float | None = None, out=print) -> int:
    now = time.time() if now is None else now
    _CLOCK.append(now)
    try:
        return _tick(dry, now, out)
    finally:
        _CLOCK.pop()


def _tick(dry: bool, now: float, out) -> int:
    host = config.server()
    cfg = gw_config()
    with Locked():
        sets = load_sets()
        for name in sorted(sets):
            rec = sets[name]
            _day(rec, now)
            until = _epoch(rec.get("until") or "")
            if until is not None and until <= now:
                out(f"{name}: expired at {rec['until']}: disarmed")
                if not dry:
                    end_episode(name, rec, "expired", now, dry)
                    del sets[name]
                    log(name, "expired", until=rec["until"])
                    try:
                        out("  " + send_user(_load_spec(rec["sid"]), f"watch {name} on {host} expired at "
                                                                     f"{rec['until']} and disarmed itself."))
                    except Exception as exc:  # noqa: BLE001 - a missing spec never keeps a set armed
                        out(f"  operator not told: {str(exc)[:120]}")
                continue
            try:
                step(name, rec, host, now, cfg, dry, out)
            except Exception as exc:  # noqa: BLE001 - one set's failure never stops the others
                out(f"{name}: ERROR {type(exc).__name__}: {str(exc)[:200]}")
                if not dry:
                    log(name, "error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        if not dry:
            save_sets(sets)
            if not sets:
                out(remove_timer())
    return 0


def step(name: str, rec: dict, host: str, now: float, cfg: dict, dry: bool, out) -> None:
    import maintenance
    if maintenance.read_local(now):
        obs = {"skip": "maintenance"}
    else:
        obs = observe(rec, recent_samples(host, now - float(rec["idle_min"]) * 60 - 120), now)
    if obs.get("skip"):
        if rec.get("skip") != obs["skip"]:  # logged once per reason, not every two minutes
            out(f"{name}: skipped ({obs['skip']})")
            if not dry:
                log(name, "skip", why=obs["skip"])
        rec["skip"] = obs["skip"]
        if obs["skip"] == "maintenance":
            end_episode(name, rec, "maintenance", now, dry)
        return  # stale or missing samples say nothing either way: the episode stands
    rec["skip"] = ""
    ep = rec.get("episode")
    # Busy is per GPU: a busy card never hides an idle one beside it. A GPU of the episode that got work leaves it;
    # the episode ends `busy` only when every GPU in it did. A busy GPU outside the episode changes nothing.
    gone = [u for u in obs["busy"] if ep and u in (ep.get("holders") or {})]
    if gone and set(ep["holders"]) <= set(obs["busy"]):
        end_episode(name, rec, "busy", now, dry, ",".join(gone))
        return
    for u in gone:
        ep["holders"].pop(u, None)
        out(f"{name}: {u} busy again; the episode goes on for {', '.join(ep['holders'])}")
        if not dry:
            log(name, "gpu-busy", episode=ep["id"], gpu=u)
    if ep and any(obs["holders"].get(u, "") != h for u, h in (ep.get("holders") or {}).items()):
        end_episode(name, rec, "lease-changed", now, dry)
        ep = None
    if not obs["idle"]:
        out(f"{name}: not idle for {rec['idle_min']:g} min")
        return  # a one-sample blip: not idle now, but the episode and its ladder stand
    if not ep:
        since = now - float(rec["idle_min"]) * 60
        ep = rec["episode"] = {"id": now_utc(now), "since_ts": since, "since": now_utc(since), "detected": now_utc(now),
                               "holders": {u: obs["holders"][u] for u in obs["idle"]}, "steps": [], "sent": [],
                               "l1": False, "model_ts": 0.0, "model_fp": "", "facts_ts": 0.0, "verdict": None,
                               "wake": None, "woken": {}, "escalated": False, "acted_ts": 0.0, "plan_skip": ""}
        if not dry:
            log(name, "episode-start", episode=ep["id"], since=ep["since"],
                gpus=obs["idle"], held={u: h for u, h in ep["holders"].items() if h})
    for u in obs["idle"]:
        ep["holders"].setdefault(u, obs["holders"][u])
    ladder(name, rec, ep, obs, host, now, cfg, dry, out)


def ladder(name, rec, ep, obs, host, now, cfg, dry, out) -> None:
    spec = _load_spec(rec["sid"])
    idle_for = now - ep["since_ts"]
    model_due_at = float(rec.get("model_min", cfg["model_min"])) * 60
    gpus = {u: dict(_gpu_row(_gpu(obs["latest"], u)), holder=obs["holders"][u]) for u in obs["idle"]}
    names = ", ".join(g["name"] or g["uuid"] for g in gpus.values())
    done: list[str] = []

    def record(kind: str, **fields) -> None:
        st = {"type": kind, "t": now, **fields}
        ep["steps"].append(st)
        if not dry:
            log(name, "step", episode=ep["id"], **{k: v for k, v in st.items() if k != "t"})

    def mail(slug: str, key: str, text: str) -> bool:
        if [slug, key] in ep["sent"]:
            done.append(f"{slug}: already told ({key})")
            return False
        if rec["day"]["role_msgs"] >= cfg["role_msgs_day"]:
            done.append(f"{slug}: daily role-message cap reached")
            return False
        if dry:
            done.append(f"[dry-run] would mail {slug}: {PREFIX} {text[:160]}")
            return False
        how = send_role(spec, slug, text)
        done.append(how)
        if not how.startswith("mailed"):
            return False
        ep["sent"].append([slug, key])
        rec["day"]["role_msgs"] += 1
        return True

    facts = None
    if not ep["l1"] or (idle_for >= model_due_at and now - ep["facts_ts"] >= FACTS_EVERY_S):
        led, view = _ledger(spec)
        if not dry:
            led.pull()
        facts = {"host": host, "idle_min": rec["idle_min"], "idle": list(gpus.values()), "idle_since": ep["since"],
                 "holders": {u: h for u, h in obs["holders"].items() if u in gpus},
                 "lease_queue_here": obs["latest"].get("queue") or [], "pool": pool_facts(), "shoal": spec.sid,
                 "maintainer_offline": view.user_offline() is not None, "roles": role_facts(spec, view)}
        facts["queued_plans"] = queued_plans(facts["pool"], host, obs["gpus"], facts["lease_queue_here"], spec.sid)
        if rec.get("work_list"):
            facts["ready_work"] = work_list(rec)
        ep["facts_ts"] = now

    # L1: deterministic facts, factual notes, no model
    if not ep["l1"]:
        ep["l1"] = True
        found = [f"{len(gpus)} GPU(s) idle since {ep['since']} ({names})"]
        if facts["queued_plans"]:
            found.append("queued for them: " + ", ".join(
                f"{p['id']} for {p['for']} ({p['gpus'] if isinstance(p['gpus'], str) else ','.join(p['gpus'])}, "
                f"waiting since {p['waiting_since'] or '?'})" for p in facts["queued_plans"]))
        for u, g in gpus.items():
            if not g["holder"]:
                continue
            role, how = holder_role(u, g["holder"], facts, spec)
            found.append(f"{g['name'] or u} held but idle ({how})")
            if role and mail(role, f"held:{u}", f"{g['name'] or u} on {host} is held by your {how} but has been idle "
                             f"since {ep['since']}: its job may have died or never launched. Launch the work, or "
                             f"release the hold so others can use it."):
                record("L1-holder", target=role, gpu=u)
        for slug, r, there in waiting_elsewhere(facts, spec.sid):
            free = ", ".join(g["name"] or g["uuid"] for g in gpus.values() if not g["holder"])
            if mail(slug, f"reservation:{r.get('id')}",
                    f"unheld GPU(s) on {host} have been idle since {ep['since']} ({free}) while your reservation "
                    f"{r.get('id')} ({r.get('want')}) waits on {there} since {r.get('waiting_since') or '?'}. If the "
                    f"work can run on {host}, `shoal pool release {r.get('id')} --host {there}` and reserve on {host}."):
                record("L1-reservation", target=slug, reservation=r.get("id"))
        line = "; ".join(found) + (". Did: " + "; ".join(done) if done else ". No role told yet.")
        out(f"{name}: L1 {line}")
        if not dry:
            record("L1-note", target="user", how=send_user(spec, f"{host} [{name}, shoal {rec['sid']}]: {line}"))
        done.clear()

    # L2: one model evaluation, again only on new facts or after recheck_min
    if idle_for >= model_due_at and facts is not None:
        fp = fingerprint(facts)
        recheck = float(rec.get("recheck_min", cfg["recheck_min"])) * 60
        cover = plans_cover(facts["queued_plans"], list(gpus.values()), now,
                            float(rec.get("plan_soon_min", cfg["plan_soon_min"])) * 60)
        plan_key = ",".join(str(p["id"]) for p in cover)
        prev = ep.get("verdict") or {}
        if prev.get("model") and not cover and rec["day"]["model_calls"] >= cfg["model_calls_day"]:
            # out of calls for today with this episode judged by a model: that verdict stands (measured 2026-12-19:
            # seven `none` for one small GPU, then the cap, taken as unjudged and escalated at once)
            out(f"{name}: idle since {ep['since']}; daily model-call cap reached: the verdict "
                f"{prev['verdict']} stands")
        elif not ep["model_ts"] or fp != ep["model_fp"] or now - ep["model_ts"] >= recheck \
                or 0 < float(prev.get("until") or 0) <= now \
                or plan_key != ep.get("plan_skip", ""):
            live = [s for s, r in facts["roles"].items() if not r["parked"]]
            calls: list = []
            ep["plan_skip"] = plan_key
            if not live:
                v, why = {"verdict": "none", "role": "", "reason": "no unparked role in the shoal", "tier": 1}, ""
            elif cover:
                v, why = {"verdict": "none", "role": "", "tier": "1 (queued plan)",
                          "reason": "spoken for: " + ", ".join(f"{p['id']} for {p['for']} waiting since "
                                                               f"{p['waiting_since'] or '?'}" for p in cover)}, ""
            elif dry:
                v, why = {"verdict": "(dry-run: no model call)", "role": "", "reason": "", "tier": 2}, ""
            else:
                v, why, calls = ask_model(name, spec, facts, rec.get("notify") or "", rec, cfg, now)
                v = dict(v, tier=2) if v else {"verdict": UNJUDGED, "role": "", "reason": why, "tier": "1 (model fallback)",
                                               "until": free_limit_until(now)}  # asked again when the limit ends
            if not dry:
                ep["model_ts"], ep["model_fp"] = now, fp
            ep["verdict"] = v
            rec["last_verdict"] = dict(v, at=now_utc(now))
            target, sent = "", False
            if v["verdict"] in ("nudge", "wake"):
                target = v["role"]
                sent = mail(target, f"model:{fp}", v["message"])
            elif v["verdict"] == "ask_lead":
                target = rec["notify"]
                sent = mail(target, f"model:{fp}", v["message"])
            if sent:
                ep["acted_ts"] = now
                if v["verdict"] in ("nudge", "wake"):
                    # one grace per episode: a verdict on new facts every 12 min restarted it for the same role, and the lead
                    # of an idle card heard nothing (2026-12-28)
                    ep.setdefault("named_ts", now)
                w = ep.get("wake")
                if v["verdict"] == "wake" and not (w and not w["closed"] and w["role"] == target):
                    ep["wake"] = {"role": target, "t": now, "closed": ""}
            elif v["verdict"] not in ("none",) and not dry:
                # told nobody (unjudged, no workwake, cap): the operator is the backstop, a whole grace after a verdict
                # turns unjudged, whatever an earlier one of this episode did
                ep["acted_ts"] = now if v["verdict"] == UNJUDGED != prev.get("verdict") else ep["acted_ts"] or now
            line = (f"model verdict {v['verdict']}" + (f" for {target}" if target else "")
                    + (f" ({v.get('reason')})" if v.get("reason") else "") + (". Did: " + "; ".join(done) if done else ""))
            out(f"{name}: L2 {line}")
            if not dry:
                record("L2-model", target=target, verdict=v["verdict"], model=v.get("model", ""), calls=calls,
                       sent=sent, fingerprint=fp)
                record("L2-note", target="user", how=send_user(spec, f"{host} [{name}]: {line}"))
        else:
            out(f"{name}: idle since {ep['since']}; facts unchanged since the last verdict "
                f"({(ep.get('verdict') or {}).get('verdict')}): no model call")

        # LL: nobody holds them and nothing is queued: the lead hears of it, whatever the model said
        lead_min = float(rec.get("lead_min", cfg["lead_min"])) * 60
        free = [g["name"] or g["uuid"] for g in gpus.values() if not g["holder"]]
        v = ep.get("verdict") or {}
        named = v.get("verdict") in ("nudge", "wake") and ep.get("named_ts") \
            and now - ep["named_ts"] < float(rec.get("wake_grace_min", cfg["wake_grace_min"])) * 60
        if rec.get("notify") and lead_min > 0 and idle_for >= lead_min and free and not cover and not named \
                and now - ep.get("lead_ts", 0) >= recheck:
            lead = rec["notify"]
            if rec.get("no_wake") or rec["day"].get("lead_wakes", 0) >= LEAD_WAKES_DAY:
                out(f"{name}: LL {lead} is not woken ({'--no-wake' if rec.get('no_wake') else 'daily cap reached'})")
            elif role_mid_turn(spec, lead):
                out(f"{name}: LL {lead} is mid-turn: the wake waits")
            elif dry:
                out(f"{name}: [dry-run] LL would wake {lead}")
            else:
                how = wake_role(spec, lead, f"{PREFIX} {len(free)} GPU(s) on {host} idle since {ep['since']} ({', '.join(free)}); "
                                            "nobody holds them and nothing is queued for them. Order or start a load that fits"
                                            + (f", and put it on {rec['work_list']}" if rec.get("work_list") else ""))
                ep["lead_ts"] = now
                rec["day"]["lead_wakes"] = rec["day"].get("lead_wakes", 0) + 1
                record("LL-lead", target=lead, how=how, verdict=v.get("verdict", ""))
                out(f"{name}: LL woke {lead} ({how})")

    # L3: a wake, only after a model evaluation named a role with runnable GPU work
    w = ep.get("wake")
    grace = float(rec.get("wake_grace_min", cfg["wake_grace_min"])) * 60
    esc_grace = float(rec.get("escalate_grace_min", cfg["escalate_grace_min"])) * 60
    if w and not w["closed"] and now - w["t"] >= grace:
        slug = w["role"]
        led, view = _ledger(spec)
        if not dry:
            led.pull()
        if rec.get("no_wake"):
            w["closed"] = "wakes off (--no-wake)"
        elif slug in ep["woken"]:
            w["closed"] = "already woken this episode"
        elif last_events(view).get(slug, "") > now_utc(w["t"]):
            w["closed"] = "it acted after the mail"
        elif rec["day"].get("wakes", 0) >= cfg["wakes_day"]:
            w["closed"] = "daily wake cap reached"
        elif role_mid_turn(spec, slug):
            if now - w["t"] >= grace + esc_grace:
                w["closed"] = "mid-turn through the whole grace"
            else:
                out(f"{name}: L3 {slug} is mid-turn: the wake waits")
        elif dry:
            out(f"{name}: [dry-run] L3 would wake {slug}")
        else:
            ctx = role_context_tokens(spec, slug)
            how = wake_role(spec, slug, f"{PREFIX} {len(gpus)} GPU(s) on {host} idle since {ep['since']} ({names}); "
                                        "you were mailed runnable GPU work and have not acted")
            ep["woken"][slug] = now
            rec["day"]["wakes"] = rec["day"].get("wakes", 0) + 1
            w["closed"] = "woken"
            record("L3-wake", target=slug, how=how, context_tokens=ctx)
            out(f"{name}: L3 woke {slug} ({how})")
        if w["closed"] and w["closed"] != "woken" and not dry:
            record("L3-skip", target=slug, why=w["closed"])

    # L4: one escalation to the operator when the model-driven intervention did not get the GPUs busy
    if not ep["escalated"] and ((ep.get("verdict") or {}).get("verdict") != "none" or ep.get("lead_ts")):
        base = None
        if ep["woken"]:
            base = max(ep["woken"].values())
        elif ep["acted_ts"] and not (w and not w["closed"]):
            base = ep["acted_ts"]
        if ep.get("lead_ts") and not (w and not w["closed"]):  # from the lead's wake, not from a later verdict
            base = max([ep["lead_ts"], *ep["woken"].values()])
        v = ep.get("verdict") or {}
        until = float(v.get("until") or 0)
        if now < until <= (ep["acted_ts"] or now) + LIMIT_ESCALATE_S and not ep["woken"]:
            base = None  # the model has its say first: the free limit ends soon
        if base is not None and now - base >= esc_grace:
            line = (f"{len(gpus)} GPU(s) on {host} idle since {ep['since']} ({names}) for shoal {rec['sid']}; "
                    f"last verdict {v.get('verdict')} ({v.get('reason', '')})"
                    + (f"; woke {', '.join(ep['woken'])}" if ep["woken"] else "")
                    + (f"; woke the lead ({rec['notify']})" if ep.get("lead_ts") else "") + ". The steps did not get them used.")
            if dry:
                out(f"{name}: [dry-run] L4 would escalate: {line}")
            else:
                ep["escalated"] = True
                record("L4-escalate", target="user", how=send_user(spec, line, escalate=True))
                out(f"{name}: L4 escalated")


# ---- report --------------------------------------------------------------------------------------------

def read_log(since: float) -> list[dict]:
    out = []
    try:
        with open(log_path()) as fh:
            for line in fh:
                try:
                    v = json.loads(line)
                except ValueError:
                    continue
                if float(v.get("t") or _epoch(v.get("ts", "")) or 0) >= since:
                    out.append(v)
    except OSError:
        pass
    return out


def report(days: float, now: float | None = None, within_min: float = 30.0) -> dict:
    """Per step type: how often the set got busy within `within_min` of it, the median minutes from it to busy;
    model calls and spend per model; wakes and their woken roles' context; idle minutes per episode."""
    now = time.time() if now is None else now
    rows = read_log(now - days * 86400)
    ends = {(r["set"], r["episode"]): r for r in rows if r["event"] == "episode-end" and r.get("episode")}
    steps: dict[str, dict] = {}
    models: dict[str, dict] = {}
    wakes = {"count": 0, "context_tokens": 0, "measured": 0}
    for r in rows:
        if r["event"] != "step":
            continue
        k = steps.setdefault(r["type"], {"count": 0, "busy_within": 0, "to_busy_min": []})
        k["count"] += 1
        end = ends.get((r["set"], r.get("episode")))
        if end and end.get("outcome") == "busy":
            to_busy = (float(end["t"]) - float(r["t"])) / 60
            if 0 <= to_busy <= within_min:
                k["busy_within"] += 1
                k["to_busy_min"].append(round(to_busy, 1))
        for c in r.get("calls") or []:
            m = models.setdefault(c.get("model", "?"), {"calls": 0, "errors": 0, "usd": 0.0, "tokens": 0})
            m["calls"] += 1
            m["errors"] += 1 if c.get("error") else 0
            m["usd"] = round(m["usd"] + float(c.get("cost") or 0), 6)
            m["tokens"] += _tokens(c.get("tokens"))
        if r["type"] == "L3-wake":
            wakes["count"] += 1
            if isinstance(r.get("context_tokens"), int):
                wakes["context_tokens"] += r["context_tokens"]
                wakes["measured"] += 1
    for k in steps.values():
        k["median_to_busy_min"] = statistics.median(k["to_busy_min"]) if k["to_busy_min"] else None
        del k["to_busy_min"]
    idle = [float(e["idle_min"]) for e in ends.values() if e.get("idle_min") is not None]
    outcomes: dict[str, int] = {}
    for e in ends.values():
        key = e.get("outcome", "?") + ("/legit-blocked" if e.get("last_verdict") == "none" else "")
        outcomes[key] = outcomes.get(key, 0) + 1
    return {"days": days, "within_min": within_min, "episodes": len(ends), "outcomes": outcomes,
            "idle_min_per_episode": {"median": statistics.median(idle) if idle else None, "total": round(sum(idle), 1)},
            "steps": steps, "models": models, "wakes": wakes}


# ---- commands ------------------------------------------------------------------------------------------

def _duration_s(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", (text or "").strip())
    if not m:
        raise ValueError(f"--for {text!r}: give <n>m, <n>h, <n>d or always")
    return float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_on(a) -> int:
    try:
        spec = _load_spec(a.sid)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: shoal {a.sid}: {str(exc)[:160]}")
        return 1
    if a.notify and spec.role(a.notify) is None:
        print(f"ERROR: --notify {a.notify}: not a role of {a.sid}")
        return 1
    now = time.time()
    try:
        until = (now_utc(_epoch(a.until) or 0) if a.until else "" if a.for_ == "always"
                 else now_utc(now + _duration_s(a.for_)))
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    if a.until and (_epoch(a.until) or 0) <= now:
        print(f"ERROR: --until {a.until}: give a future ISO UTC time (YYYY-MM-DDTHH:MM:SSZ)")
        return 1
    cfg = gw_config()
    gpus = "all" if a.gpus == "all" else [g.strip() for g in a.gpus.split(",") if g.strip()]
    name = a.name or a.sid
    rec = {"sid": a.sid, "gpus": gpus, "idle_min": a.idle_min, "until": until, "notify": a.notify or "",
           "no_wake": bool(a.no_wake), "armed_by": a.by, "armed_at": now_utc(now)}
    if a.work_list:
        rec["work_list"] = os.path.abspath(os.path.expanduser(a.work_list))
        if not os.path.isfile(rec["work_list"]):
            print(f"note: {rec['work_list']} does not exist yet: the model is told so until it does")
        elif list_cut(rec):
            print(f"note: {list_cut(rec)}")
    for k in ("model_min", "wake_grace_min", "escalate_grace_min", "recheck_min", "lead_min"):
        rec[k] = getattr(a, k) if getattr(a, k) is not None else cfg[k]
    with Locked():
        sets = load_sets()
        if name in sets and sets[name].get("episode"):
            end_episode(name, sets[name], "re-armed", now, False)
        sets[name] = dict(rec, episode=None, skip="", day={})
        save_sets(sets)
        log(name, "armed", **rec)
    print(f"armed {name}: shoal {a.sid}, gpus {gpus if gpus == 'all' else ','.join(gpus)}, until {until or 'switched off'}; ladder: "
          f"facts at {a.idle_min:g} min idle, model at {rec['model_min']:g}, "
          + ("no wakes" if a.no_wake else f"a wake {rec['wake_grace_min']:g} min after a runnable nudge")
          + f", escalation {rec['escalate_grace_min']:g} min later" + (f"; notify {a.notify}" if a.notify else ""))
    if not workwake(spec):
        print(f"note: {a.sid} has no features.workwake, so every msg wakes its role: this watch mails no role, it "
              "tells the operator what it would have sent")
    print(ensure_timer())
    return 0


def cmd_off(a) -> int:
    with Locked():
        sets = load_sets()
        names = sorted(sets) if a.all else [a.name] if a.name else []
        if not names:
            print("give --name NAME or --all")
            return 1
        for n in names:
            if n not in sets:
                print(f"{n}: not armed")
                continue
            end_episode(n, sets[n], "disarmed", time.time(), False)
            del sets[n]
            log(n, "disarmed")
            print(f"disarmed {n}")
        save_sets(sets)
        if not sets:
            print(remove_timer())
    return 0


def cmd_status(a) -> int:
    sets = load_sets()
    rows = {}
    for n, r in sorted(sets.items()):
        ep = r.get("episode") or {}
        steps = ep.get("steps") or []
        rows[n] = {"shoal": r["sid"], "gpus": r["gpus"], "armed_by": r.get("armed_by"), "armed_at": r.get("armed_at"),
                   "until": r.get("until"), "idle_min": r.get("idle_min"), "model_min": r.get("model_min"),
                   "notify": r.get("notify"), "no_wake": r.get("no_wake"), "skip": r.get("skip") or "",
                   "idle_since": ep.get("since"), "episode_step": steps[-1]["type"] if steps else ("detected" if ep else None),
                   "work_list": r.get("work_list") or "", "work_list_cut": list_cut(r),
                   "held": {u: h for u, h in (ep.get("holders") or {}).items() if h},
                   "last_verdict": r.get("last_verdict"), "escalated": ep.get("escalated"),
                   "today": r.get("day") or {}}
    if a.json:
        print(json.dumps({"host": config.server(), "sets": rows}, indent=1))
        return 0
    if not rows:
        print("gpu-watch: nothing armed on this host")
        return 0
    for n, v in rows.items():
        lv, d = v["last_verdict"] or {}, v["today"]
        print(f"{n}: shoal {v['shoal']} gpus {v['gpus'] if v['gpus'] == 'all' else ','.join(v['gpus'])} "
              f"armed by {v['armed_by']} at {v['armed_at']} until {v['until'] or 'switched off'}" + ("  (no wakes)" if v["no_wake"] else ""))
        print(f"  idle since {v['idle_since'] or '-'}  step {v['episode_step'] or '-'}"
              + (f"  held: {v['held']}" if v["held"] else "") + (f"  skipped: {v['skip']}" if v["skip"] else "")
              + ("  ESCALATED" if v["escalated"] else ""))
        print(f"  last verdict {lv.get('verdict', '-')} {lv.get('at', '')}  today: {d.get('model_calls', 0)} model "
              f"call(s), {d.get('role_msgs', 0)} role message(s), {d.get('wakes', 0)} wake(s)")
        if v["work_list_cut"]:
            print(f"  note: {v['work_list_cut']}")
        for m, s in sorted((d.get("spend") or {}).items()):
            print(f"  spend {m}: {s['calls']} call(s), "
                  + (f"${s['usd']:.4f}" if s.get("costed") else "cost not reported") + f", {s['tokens']} tokens")
    return 0


def cmd_report(a) -> int:
    r = report(a.days, within_min=a.within_min)
    if a.json:
        print(json.dumps(r, indent=1))
        return 0
    print(f"gpu-watch report, last {a.days:g} day(s): {r['episodes']} episode(s), outcomes {r['outcomes']}, idle "
          f"minutes per episode median {r['idle_min_per_episode']['median']}, total {r['idle_min_per_episode']['total']}")
    for k, v in sorted(r["steps"].items()):
        print(f"  {k}: {v['count']}, followed by busy within {a.within_min:g} min: {v['busy_within']}"
              f" (median {v['median_to_busy_min']} min to busy)")
    for m, v in sorted(r["models"].items()):
        print(f"  model {m}: {v['calls']} call(s), {v['errors']} failed, ${v['usd']:.4f} reported, {v['tokens']} tokens")
    w = r["wakes"]
    print(f"  wakes: {w['count']}" + (f", {w['context_tokens']} context tokens over {w['measured']} measured"
                                     if w["measured"] else ""))
    return 0


def cmd_gpu_watch(a) -> int:
    return {"on": cmd_on, "off": cmd_off, "status": cmd_status, "report": cmd_report, "ask": cmd_ask}.get(
        a.gw_cmd, lambda a: tick(dry=a.dry_run))(a)


def add_parser(sub) -> None:
    p = sub.add_parser("gpu-watch", help="opt-in idle-GPU watch on this host (a measured ladder, wakes only late)")
    s = p.add_subparsers(dest="gw_cmd", required=True)
    q = s.add_parser("on", help="arm a set of this host's GPUs for one shoal")
    config.add_id_arg(q, required=True)
    q.add_argument("--gpus", default="all", help="all, or <uuid>[,<uuid>...]")
    q.add_argument("--idle-min", type=float, default=10.0, help="L1: minutes every GPU of the set must stay idle")
    q.add_argument("--model-min", type=float, default=None, help="L2: idle minutes before a model evaluation")
    q.add_argument("--wake-grace-min", type=float, default=None, help="L3: minutes a mailed role has to act")
    q.add_argument("--escalate-grace-min", type=float, default=None, help="L4: minutes after the wake or verdict")
    q.add_argument("--recheck-min", type=float, default=None, help="re-ask the model on unchanged facts after this")
    q.add_argument("--lead-min", type=float, default=None, help="LL: with --notify, wake the lead when GPUs nobody holds have been "
                                                                "idle this long with nothing queued, whatever the model said (0: never)")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--for", dest="for_", default="12h", help="how long it stays armed: <n>m, <n>h, <n>d or always (12h)")
    g.add_argument("--until", default="", help="an ISO UTC time it disarms at")
    q.add_argument("--notify", default="", help="the lead role an ask_lead verdict mails")
    q.add_argument("--work-list", default="", metavar="PATH", help="the lead's ranked text list of GPU work still to run "
                   "(owner, GPUs, ready or not): the model reads it and wakes the owner of ready work that fits")
    q.add_argument("--no-wake", action="store_true", help="never wake a role (L3 off)")
    q.add_argument("--name", default="", help="the set's name (default: the shoal id)")
    q.add_argument("--by", default="user", help="who armed it (shown by status)")
    q = s.add_parser("off", help="disarm a set (the timer goes when nothing is armed)")
    q.add_argument("--name", default="")
    q.add_argument("--all", action="store_true")
    q = s.add_parser("status", help="armed sets, episodes, verdicts, today's counts and spend")
    q.add_argument("--json", action="store_true")
    q = s.add_parser("report", help="which steps were followed by busy GPUs, spend, wakes, idle minutes")
    q.add_argument("--days", type=float, default=7.0)
    q.add_argument("--within-min", type=float, default=30.0, help="a step counts when busy followed within this")
    q.add_argument("--json", action="store_true")
    q = s.add_parser("ask", help="one model call on this host, prompt on stdin (how a host without the CLI asks another)")
    q.add_argument("--model", required=True)
    q.add_argument("--timeout", type=float, default=300.0)
    q = s.add_parser("tick", help="one pass over the armed sets (the timer runs this every 2 minutes)")
    q.add_argument("--dry-run", action="store_true", help="print what it would do: nothing sent, no model call")
    p.set_defaults(func=cmd_gpu_watch)
