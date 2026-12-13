#!/usr/bin/env python3
"""`shoal gpu-watch`: an opt-in watch that notices this host's GPUs sitting idle and says so cheaply.

Armed per set of GPUs on this host for a bounded period (a long queue of GPU work is expected), it runs from a
systemd user timer every 2 minutes (`shoal gpu-watch tick`) and works in tiers, cheapest first:

  tier 0  deterministic, no model call: this host's own `resource_sample` records (`resources watch`) say whether
          every GPU of the set stayed under 5% utilization and 1 GiB of VRAM for `--idle-min`. Skipped (and any
          episode ended) in a maintenance window or on missing or stale samples. A GPU that a lease holds yet stays
          idle is a separate finding, `held idle`, reported to the operator only, with its holder.
  tier 1  facts, still no model call: pool reservations on every pool host and the armed shoal's role table. A
          reservation WAITING on another host that the idle set could satisfy (count, vendor, VRAM) gets one mail
          to its owning role naming the idle GPUs.
  tier 2  a cheap model (matcher.call_opencode, `[gpu_watch] model` then `fallbacks`), only when tier 1 cannot
          decide; its reply is one strictly validated JSON verdict (none | nudge | ask_lead). A bad reply or no
          route falls back to tier 1: the operator summary only.

Anti-noise: a role is never woken by default (a wake re-reads its whole context). Role mail is a plain ledger `msg`
from the system writer, kind info, never `--wake`; under `features.workwake` the role's watcher treats that as mail
read at its next boundary (ledger_watch.actionable). Without workwake every msg wakes its role, so no role mail is
sent at all and the operator summary says what would have been. `--wake-after N` wakes a role (health.request_wake)
only on the Nth consecutive episode naming it while it runs no job. Evaluations back off exponentially within an
episode, model calls and role mails are capped per set per UTC day, and one role never gets the same reason twice in
one episode. Every action is logged to `<data_root>/_gpu_watch/log.jsonl`; the armed sets live beside it.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import glob
import json
import os
import re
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
UNIT = "shoal-gpu-watch"
ON_CALENDAR = "*:0/2"
VERDICTS = ("none", "nudge", "ask_lead")
PREFIX = "GPU-IDLE:"
PROMPT = """You watch GPUs for a group of agent roles that coordinate through a shared ledger. The GPUs listed under
`idle` have been idle (no utilization, no VRAM in use) for at least `idle_min` minutes while GPU work was expected.
Decide whether one short message would get them used. Messages are cheap; a role reads one at its next boundary.
Be conservative: a role that is waiting on something real (an ask to the maintainer, CI, its own job, a review)
is legitimately blocked and must not be nudged. Nudge one named role only when the facts show it has GPU work it
could start now (an active or next item that needs a GPU, or a waiting reservation). Choose ask_lead when GPU work
exists but no single role clearly owns it. Otherwise choose none.
Reply with one JSON object only, no prose:
{"verdict": "none"|"nudge"|"ask_lead", "role": "<role slug for nudge, else empty>", "reason": "<one line>",
 "message": "<the message to send, at most 300 characters, empty for none>"}

Facts:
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


def log(name: str, event: str, **fields) -> None:
    os.makedirs(state_dir(), exist_ok=True)
    with open(os.path.join(state_dir(), "log.jsonl"), "a") as fh:
        fh.write(json.dumps({"ts": now_utc(), "set": name, "event": event, **fields}, sort_keys=True) + "\n")


class Locked:
    def __enter__(self):
        os.makedirs(state_dir(), exist_ok=True)
        self.fh = open(os.path.join(state_dir(), "lock"), "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.fh.close()


# ---- tier 0: this host's samples ----------------------------------------------------------------------

def samples_dir() -> str:
    """Where `resources watch` writes (resource_usage.defaults: `<data_root>/_resources`)."""
    return os.path.join(config.data_root(), "_resources")


def recent_samples(host: str, since: float) -> list[dict]:
    """This host's `resource_sample` records at or after `since`, oldest first (only the newest files' tails)."""
    files = sorted(glob.glob(os.path.join(samples_dir(), host, "events-*.jsonl")))[-2:]
    budget = 4 << 20
    out = []
    for f in files:
        try:
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - budget))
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
    """Idle needs a measured utilization: a missing metric is never read as zero."""
    u, v = g.get("utilization_pct"), g.get("vram_used_mib")
    return isinstance(u, (int, float)) and u < IDLE_UTIL_PCT and (not isinstance(v, (int, float)) or v < IDLE_VRAM_MIB)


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
    """What the samples say about this set: {"skip": why} or {gpus, free_idle, held_idle, held, busy, latest}."""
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
    idle = [u for u in uuids if covered and all(gpu_idle(_gpu(s, u)) for s in win)]
    held = held_by(latest)
    return {"gpus": uuids, "busy": busy, "held": held, "latest": latest,
            "free_idle": [u for u in idle if u not in held], "held_idle": [u for u in idle if u in held]}


# ---- tier 1: facts -------------------------------------------------------------------------------------

def pool_facts() -> list[dict]:
    """Every pool host's GPUs and reservations, as `shoal pool status` reads them (probes cached 20 s)."""
    import pool_cli
    try:
        hosts = pool_cli.capacities(pool_cli.gather(), time.time())
    except Exception as exc:  # noqa: BLE001 - facts are best effort; the idle finding stands without them
        return [{"error": str(exc)[:160]}]
    keep = ("id", "for", "state", "want", "waiting", "waiting_since", "until")
    return [{"name": h.get("name"), "fresh": h.get("fresh"),
             "gpus": [{k: g.get(k) for k in ("uuid", "vendor", "name", "vram_gib")} for g in h.get("gpus") or []],
             "reservations": [{k: r.get(k) for k in keep} | {"devices": [d.get("uuid") for d in r.get("devices") or []
                                                                       if isinstance(d, dict)]}
                              for r in h.get("reservations") or []]} for h in hosts]


def role_facts(spec, view) -> dict:
    from roles import host_of
    last: dict[str, str] = {}
    for e in view.ledger.events():
        last[e.get("by", "")] = e.get("ts", "")
    out = {}
    for r in spec.roles:
        st = view.role_state(r.slug) or {}
        q = view.current_queue(r.slug) or {}
        out[r.slug] = {"state": st.get("state"), "sub": st.get("sub"), "target": st.get("target"),
                       "active": str(q.get("active") or [c.get("item") for c in view.active(r.slug)] or "")[:160],
                       "next": [str(x)[:120] for x in (q.get("next") or [])[:3]], "asks": len(q.get("asks") or []),
                       "parked": bool(r.parked), "host": host_of(r, spec) or config.server(),
                       "last_event_utc": last.get(r.slug, "")}
    return out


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
    """[(owning role, reservation, its host)] for reservations of this shoal waiting on another host that the idle
    set could satisfy: the deterministic shortcut."""
    out = []
    for h in facts.get("pool") or []:
        if h.get("name") in (None, facts["host"]):
            continue
        for r in h.get("reservations") or []:
            owner_sid, _, role = str(r.get("for") or "").partition("/")
            if (r.get("state") or "held") == "waiting" and owner_sid == sid and role \
                    and reservation_fits(r, h, facts["idle"]):
                out.append((role, r, h["name"]))
    return out


# ---- tier 2: the model ---------------------------------------------------------------------------------

def gw_config() -> dict:
    return config.gpu_watch()


def transport(model: str, prompt: str, workdir: str, timeout: float) -> str:
    import matcher
    return matcher.call_opencode(model, prompt, workdir, timeout)


def parse_verdict(text: str, slugs: set[str], notify: str) -> dict:
    """The model's reply as a verdict, or ValueError. Strict: unknown verdicts, a nudge to no known role, an
    ask_lead with no lead to ask, or a message missing where one is needed are all refused."""
    t = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        raise ValueError("no JSON object in the reply")
    d = json.loads(t[i:j + 1])
    if not isinstance(d, dict) or d.get("verdict") not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}")
    v = {k: str(d.get(k) or "").strip() for k in ("verdict", "role", "reason", "message")}
    v["message"] = v["message"][:300]
    if v["verdict"] == "nudge" and v["role"] not in slugs:
        raise ValueError(f"nudge names {v['role']!r}, not a role of this shoal")
    if v["verdict"] == "ask_lead" and not notify:
        raise ValueError("ask_lead with no --notify role armed")
    if v["verdict"] != "none" and not v["message"]:
        raise ValueError("a nudge or ask_lead needs a message")
    return v


def ask_model(facts: dict, slugs: set[str], notify: str, rec: dict, cfg: dict) -> tuple[dict | None, str]:
    """(verdict, "") or (None, why): each route tried counts as one model call against the daily cap."""
    import matcher
    prompt = PROMPT + json.dumps(facts, indent=1, default=str)
    errs = []
    for model in [cfg["model"]] + list(cfg["fallbacks"]):
        if rec["day"]["model_calls"] >= cfg["model_calls_day"]:
            errs.append("daily model-call cap reached")
            break
        rec["day"]["model_calls"] += 1
        try:
            text = transport(model, prompt, os.path.join(state_dir(), "model-work"), cfg["timeout_s"])
        except (matcher.Unavailable, matcher.Transient, OSError) as exc:
            errs.append(f"{model}: {str(exc)[:120]}")
            continue
        try:
            return dict(parse_verdict(text, slugs, notify), model=model), ""
        except ValueError as exc:
            return None, f"{model}: invalid reply ({str(exc)[:120]})"
    return None, "no route: " + "; ".join(errs)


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


def send_user(spec, text: str) -> str:
    """One msg to `user`, kind info. While the maintainer is offline it stays a ledger msg read on return, as
    health.page_user defers its pages; online it also goes to the shoal's page channels (health.deliver_page)."""
    import health
    from ledger import SYSTEM_WRITER
    led, view = _ledger(spec)
    led.append(SYSTEM_WRITER, "msg", to="user", kind="info", text=text[:500])
    if view.user_offline() is not None:
        return "operator: ledger msg (offline, read on return)"
    return "operator: msg" + health.deliver_page(spec, text)


def running_jobs(sid: str, slug: str) -> list[str]:
    import park
    return park._running_jobs(sid, slug)


def wake_role(spec, slug: str, reason: str) -> str:
    import health
    return health.request_wake(spec, slug, reason, condition="gpu-idle")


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
        rec["day"] = {"date": today, "model_calls": 0, "role_msgs": 0}


def end_episode(name: str, rec: dict, why: str, dry: bool) -> None:
    ep = rec.get("episode")
    if ep:
        if not dry:
            log(name, "episode-end", why=why, steps=ep.get("k", 0))
        if (rec.get("streak") or {}).get("role") not in (ep.get("named") or []):
            rec["streak"] = {}  # wakes count CONSECUTIVE episodes naming one role
        rec["episode"] = None


def _load_spec(sid: str):
    from roles import ShoalSpec, find_spec
    return ShoalSpec.load(find_spec(sid))


def tick(dry: bool = False, now: float | None = None, out=print) -> int:
    now = time.time() if now is None else now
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
                    del sets[name]
                    log(name, "expired", until=rec["until"])
                    try:
                        out("  " + send_user(_load_spec(rec["sid"]), f"GPU-WATCH {name} on {host} expired at "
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
    win = maintenance.read_local(now)
    obs = {"skip": "maintenance"} if win else observe(
        rec, recent_samples(host, now - float(rec["idle_min"]) * 60 - 120), now)
    if obs.get("skip"):
        if rec.get("skip") != obs["skip"]:  # logged once per reason, not every two minutes
            out(f"{name}: skipped ({obs['skip']})")
            if not dry:
                log(name, "skip", why=obs["skip"])
        rec["skip"] = obs["skip"]
        end_episode(name, rec, obs["skip"], dry)
        return
    rec["skip"] = ""
    ep = rec.get("episode")
    if obs["busy"]:
        end_episode(name, rec, f"busy: {','.join(obs['busy'])}", dry)
        return
    if ep and any(u in obs["held"] for u in ep.get("free") or []):
        end_episode(name, rec, "a lease took an idle GPU", dry)
        ep = None
    if not obs["free_idle"] and not obs["held_idle"]:
        out(f"{name}: not idle for {rec['idle_min']} min")
        return  # a one-sample blip: not idle now, but the episode (and its backoff) stands
    if not ep:
        ep = rec["episode"] = {"id": now_utc(now), "since": now_utc(now - float(rec["idle_min"]) * 60), "k": 0,
                               "next_ts": now, "free": obs["free_idle"], "sent": [], "summarized": False}
        if not dry:
            log(name, "episode-start", free=obs["free_idle"], held=obs["held_idle"])
    ep["free"] = sorted(set(ep["free"]) | set(obs["free_idle"]))
    if now < float(ep["next_ts"]):
        out(f"{name}: idle since {ep['since']}, next evaluation {now_utc(ep['next_ts'])}")
        return
    evaluate(name, rec, ep, obs, host, now, cfg, dry, out)
    ep["k"] += 1
    ep["next_ts"] = now + min(float(rec["idle_min"]) * 60 * 2 ** ep["k"], float(cfg["max_backoff_min"]) * 60)


def evaluate(name, rec, ep, obs, host, now, cfg, dry, out) -> None:
    spec = _load_spec(rec["sid"])
    gpus = {u: _gpu_row(_gpu(obs["latest"], u)) for u in obs["gpus"]}
    found, done = [], []
    for u in obs["held_idle"]:
        found.append(f"held idle: {gpus[u]['name'] or u} held by {obs['held'][u]}")
    named: list[str] = []

    def mail(slug: str, key: str, text: str) -> None:
        if [slug, key] in ep["sent"]:
            done.append(f"{slug}: already told ({key})")
            return
        if rec["day"]["role_msgs"] >= cfg["role_msgs_day"]:
            done.append(f"{slug}: daily role-message cap reached")
            return
        named.append(slug)
        if dry:
            done.append(f"[dry-run] would mail {slug}: {PREFIX} {text[:160]}")
            return
        how = send_role(spec, slug, text)
        if how.startswith("mailed"):
            ep["sent"].append([slug, key])
            rec["day"]["role_msgs"] += 1
        done.append(how)
        log(name, "role-msg", role=slug, key=key, how=how, text=text[:300])

    verdict = {"verdict": "none", "tier": 0, "reason": "only held GPUs are idle"}
    if obs["free_idle"]:
        led, view = _ledger(spec)
        if not dry:
            led.pull()
        idle = [gpus[u] for u in obs["free_idle"]]
        facts = {"host": host, "idle_min": rec["idle_min"], "idle": idle, "idle_since": ep["since"],
                 "held_idle": [dict(gpus[u], holder=obs["held"][u]) for u in obs["held_idle"]],
                 "lease_queue_here": obs["latest"].get("queue") or [], "pool": pool_facts(),
                 "shoal": spec.sid, "maintainer_offline": view.user_offline() is not None,
                 "roles": role_facts(spec, view)}
        names = ", ".join(g["name"] or g["uuid"] for g in idle)
        shortcut = waiting_elsewhere(facts, spec.sid)
        live = [s for s, r in facts["roles"].items() if not r["parked"]]
        if shortcut:
            for slug, r, there in shortcut:
                mail(slug, f"reservation:{r.get('id')}",
                     f"{len(idle)} GPU(s) on {host} have been idle since {ep['since']} ({names}) while your reservation "
                     f"{r.get('id')} ({r.get('want')}) waits on {there} since {r.get('waiting_since') or '?'}. If the "
                     f"work can run on {host}, `shoal pool release {r.get('id')} --host {there}` and reserve on {host}.")
            verdict = {"verdict": "nudge", "tier": 1, "reason": "a waiting reservation elsewhere fits the idle set"}
        elif not live:
            verdict = {"verdict": "none", "tier": 1, "reason": "no unparked role in the shoal"}
        elif dry:
            verdict = {"verdict": "(dry-run: no model call)", "tier": 2, "reason": ""}
        else:
            v, why = ask_model(facts, {r.slug for r in spec.roles}, rec.get("notify") or "", rec, cfg)
            log(name, "model", verdict=v, error=why)
            if v is None:
                verdict = {"verdict": "none", "tier": "1 (model fallback)", "reason": why}
            else:
                verdict = dict(v, tier=2)
                if v["verdict"] == "nudge":
                    mail(v["role"], "model-nudge", v["message"])
                elif v["verdict"] == "ask_lead":
                    mail(rec["notify"], "model-ask-lead", v["message"])
        found.insert(0, f"{len(idle)} GPU(s) idle since {ep['since']} ({names})")
    wake_after = int(rec.get("wake_after") or 0)
    ep["named"] = sorted(set(ep.get("named") or []) | set(named))
    for slug in dict.fromkeys(named):
        st = rec.setdefault("streak", {})
        if st.get("role") == slug and st.get("episode") != ep["id"]:
            st.update(n=int(st.get("n") or 0) + 1, episode=ep["id"])
        elif st.get("role") != slug:
            rec["streak"] = st = {"role": slug, "n": 1, "episode": ep["id"]}
        if wake_after and st["n"] >= wake_after and not ep.get("woken"):
            if running_jobs(rec["sid"], slug):
                done.append(f"{slug}: not woken (a job of its own runs)")
            elif dry:
                done.append(f"[dry-run] would wake {slug} (episode {st['n']} naming it)")
            else:
                ep["woken"] = slug
                how = wake_role(spec, slug, f"GPU-IDLE: {len(obs['free_idle'])} GPU(s) on {host} idle since "
                                            f"{ep['since']}; {st['n']} episodes have named you")
                done.append(f"woke {slug} ({how})")
                log(name, "wake", role=slug, how=how, streak=st["n"])
    ep["last_verdict"] = verdict
    rec["last_verdict"] = dict(verdict, at=now_utc(now))
    line = f"GPU-IDLE {host} [{name}, shoal {rec['sid']}]: " + "; ".join(found) + \
        f". Verdict {verdict['verdict']} (tier {verdict['tier']}{': ' + verdict['reason'] if verdict.get('reason') else ''})" + \
        (". Did: " + "; ".join(done) if done else ". Nothing sent to a role.")
    out(f"{name}: {line}")
    if dry:
        return
    log(name, "evaluation", k=ep["k"], verdict=verdict, found=found, done=done)
    if not ep["summarized"]:
        ep["summarized"] = True
        log(name, "operator", how=send_user(spec, line))


# ---- commands ------------------------------------------------------------------------------------------

def _duration_s(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", (text or "").strip())
    if not m:
        raise ValueError(f"--for {text!r}: give <n>m, <n>h or <n>d")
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
        until = now_utc(_epoch(a.until) or 0) if a.until else now_utc(now + _duration_s(a.for_))
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    if a.until and (_epoch(a.until) or 0) <= now:
        print(f"ERROR: --until {a.until}: give a future ISO UTC time (YYYY-MM-DDTHH:MM:SSZ)")
        return 1
    gpus = "all" if a.gpus == "all" else [g.strip() for g in a.gpus.split(",") if g.strip()]
    name = a.name or a.sid
    with Locked():
        sets = load_sets()
        sets[name] = {"sid": a.sid, "gpus": gpus, "idle_min": a.idle_min, "until": until, "notify": a.notify or "",
                      "wake_after": a.wake_after, "armed_by": a.by, "armed_at": now_utc(now), "episode": None,
                      "skip": "", "streak": {}, "day": {}}
        save_sets(sets)
        log(name, "armed", **{k: v for k, v in sets[name].items() if k not in ("episode", "streak", "day", "skip")})
    print(f"armed {name}: shoal {a.sid}, gpus {gpus if gpus == 'all' else ','.join(gpus)}, idle {a.idle_min} min, "
          f"until {until}" + (f", notify {a.notify}" if a.notify else "")
          + (f", wake after {a.wake_after} episodes" if a.wake_after else ", never wakes a role"))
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
            if sets.pop(n, None) is None:
                print(f"{n}: not armed")
            else:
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
        rows[n] = {"shoal": r["sid"], "gpus": r["gpus"], "armed_by": r.get("armed_by"), "armed_at": r.get("armed_at"),
                   "until": r.get("until"), "idle_min": r.get("idle_min"), "notify": r.get("notify"),
                   "wake_after": r.get("wake_after"), "skip": r.get("skip") or "",
                   "idle_since": ep.get("since"), "episode_step": ep.get("k"),
                   "next_evaluation": now_utc(ep["next_ts"]) if ep.get("next_ts") else None,
                   "last_verdict": r.get("last_verdict"), "today": r.get("day") or {}}
    if a.json:
        print(json.dumps({"host": config.server(), "sets": rows}, indent=1))
        return 0
    if not rows:
        print("gpu-watch: nothing armed on this host")
        return 0
    for n, v in rows.items():
        lv = v["last_verdict"] or {}
        print(f"{n}: shoal {v['shoal']} gpus {v['gpus'] if v['gpus'] == 'all' else ','.join(v['gpus'])} "
              f"armed by {v['armed_by']} at {v['armed_at']} until {v['until']}")
        print(f"  idle since {v['idle_since'] or '-'}  step {v['episode_step'] if v['episode_step'] is not None else '-'}"
              f"  next {v['next_evaluation'] or '-'}" + (f"  skipped: {v['skip']}" if v["skip"] else ""))
        print(f"  last verdict {lv.get('verdict', '-')} {lv.get('at', '')}  today: "
              f"{v['today'].get('model_calls', 0)} model call(s), {v['today'].get('role_msgs', 0)} role message(s)")
    return 0


def cmd_gpu_watch(a) -> int:
    if a.gw_cmd == "on":
        return cmd_on(a)
    if a.gw_cmd == "off":
        return cmd_off(a)
    if a.gw_cmd == "status":
        return cmd_status(a)
    return tick(dry=a.dry_run)


def add_parser(sub) -> None:
    p = sub.add_parser("gpu-watch", help="opt-in idle-GPU watch on this host (tiered, no wakes by default)")
    s = p.add_subparsers(dest="gw_cmd", required=True)
    q = s.add_parser("on", help="arm a set of this host's GPUs for one shoal")
    config.add_id_arg(q, required=True)
    q.add_argument("--gpus", default="all", help="all, or <uuid>[,<uuid>...]")
    q.add_argument("--idle-min", type=float, default=10.0, help="minutes every GPU of the set must stay idle")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--for", dest="for_", default="12h", help="how long it stays armed: <n>m, <n>h or <n>d (12h)")
    g.add_argument("--until", default="", help="an ISO UTC time it disarms at")
    q.add_argument("--notify", default="", help="the lead role an ask_lead verdict mails")
    q.add_argument("--wake-after", type=int, default=0,
                   help="wake a role on the Nth consecutive episode naming it while it runs no job (0: never)")
    q.add_argument("--name", default="", help="the set's name (default: the shoal id)")
    q.add_argument("--by", default="user", help="who armed it (shown by status)")
    q = s.add_parser("off", help="disarm a set (the timer goes when nothing is armed)")
    q.add_argument("--name", default="")
    q.add_argument("--all", action="store_true")
    q = s.add_parser("status", help="armed sets, episodes, verdicts, today's counts")
    q.add_argument("--json", action="store_true")
    q = s.add_parser("tick", help="one evaluation pass (the timer runs this every 2 minutes)")
    q.add_argument("--dry-run", action="store_true", help="print what it would do: nothing sent, no model call")
    p.set_defaults(func=cmd_gpu_watch)
