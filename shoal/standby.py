#!/usr/bin/env python3
"""A standby operator seat on a second host (docs/architecture.md, "Standby operator seat").

    shoal standby on | off | status | check | tick [--dry-run] | seat <label>

The operator seat lives on one host, and everything that wakes it does too. When that host hangs nobody answers role
mail or arbitrates GPUs on the hosts that still run. `[standby]` in the second host's config names a saved seat there
that steps in. It should act about never, so the trigger is built to be slow and sure:

    [standby]
    seat = "<label>"              # the saved seat on this host that steps in
    primary = "<label>@<host>"    # the seat it stands in for
    brief = "<path>"              # its own start doc, named in the takeover wake
    after_min = 20                # longer than a host-beat interval: at least one beat must be missing
    also_ssh = ["<user>@<name>"]  # other paths to that host (a LAN name), tried when its route does not answer

`tick` (a 2-minute timer, no model call) makes one observation and passes it to `decide`, a pure function of state,
observation and time. The primary host counts as gone only when it fails its ssh route in every check for `after_min`,
this host's own network works (it has just fetched the ledger), nothing from the primary host has reached the ledger in
that time, and no maintenance window is open for it. Its last sound check goes out on this host's beat, so the primary's
health says when the standby itself has stopped looking. A second trigger covers a live host whose seat cannot act (a usage
limit, a broken session): only while the maintainer is offline, for mail that has waited `seat_min`.

While it acts it is woken for mail that needs action only, at most once per `gap_min` and `max_wakes` times; it gives
back once the primary has been steady for `back_min`; a takeover within `again_h` of the last one needs twice the time,
and after `max_per_day` in 24 h the maintainer is paged instead. `check` is the fence: the standby runs it before each
write, and it fails as soon as the primary answers (or, for a seat that could not act, can act) again.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "ui")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402

UNIT = "shoal-standby"
ON_CALENDAR = "*:0/2"
MODE = "seat-standin"
DEFAULTS = {"after_min": 20.0, "back_min": 10.0, "seat_min": 60.0, "gap_min": 20.0, "max_wakes": 8, "again_h": 6.0,
            "max_per_day": 2, "wake_tries": 5}
GAP_S = 420  # ticks further apart than this (this host slept, rebooted, or its timer stood still) prove nothing between
LATE_MIN = 60
MAIL_MAX_H = 24  # older mail is not what a takeover is for
QUIET_KINDS = ("note", "ack")
QUIET_PREFIXES = ("GPU-WATCH:",)  # gpu-watch's routine reports; its ESCALATE line has another prefix

TAKEOVER = """STANDBY TAKEOVER (shoal standby): you stand in for the operator seat {primary} now. Why: {why}.

1. Read your start doc{brief} and the primary seat's, then the state of each shoal (`shoal show --shoal <id>`).
2. Before EVERY write run `shoal standby check`. When it fails the primary is back: stop, write your log, end the turn.
3. Act only on what cannot wait: role mail that asks something, GPU questions on hosts that are up, a stuck role, a
   stalled job. No merge, rollout, deletion, reboot or move between providers.
4. Log each action with its time in your start doc's log. End the turn when nothing needs you: you are woken again only
   for mail that needs action.
{mail}"""
MORE = """STANDBY MAIL (shoal standby): you still stand in for {primary}. Run `shoal standby check` before every write.
{mail}"""


def iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(text) -> float | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---- configuration and state ---------------------------------------------------------------------------

def settings() -> dict:
    """`[standby]` with its defaults, {} when this host is nobody's standby. ValueError when it is set wrong."""
    v = config.file_values().get("standby") or {}
    if not isinstance(v, dict) or not v.get("seat"):
        return {}
    label, _, host = str(v.get("primary") or "").partition("@")
    if not label or not host or host == config.server():
        raise ValueError("[standby] primary must be <label>@<another host>")
    out = {"seat": str(v["seat"]), "label": label, "host": host, "primary": f"{label}@{host}",
           "brief": str(v.get("brief") or ""), "also_ssh": [str(x) for x in v.get("also_ssh") or []]}
    for k, d in DEFAULTS.items():
        try:
            out[k] = type(d)(v.get(k, d))
        except (TypeError, ValueError):
            raise ValueError(f"[standby] {k} must be a number") from None
    return out


def state_path() -> str:
    return os.path.join(config.data_root(), "_standby", f"{config.server()}.json")


def load() -> dict:
    try:
        with open(state_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save(st: dict) -> None:
    p = state_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as fh:
        json.dump(st, fh, indent=1)
    os.replace(p + ".tmp", p)


def beat() -> dict:
    """{"standby": time of the last sound check} for this host's host-beat; {} on a host that is nobody's standby."""
    try:
        cfg = settings()
    except ValueError:
        return {}
    return {"standby": iso(float(load().get("sound") or 0.0)), "stands_for": cfg["primary"]} if cfg else {}


def late(beats: dict[str, dict], now: float) -> list[tuple[str, str]]:
    """(host, why) for each standby of a seat on this host whose own beat says it has stopped looking. A silent host
    has its own condition (`host-silent`), so only a beat that is there and carries an old check counts."""
    out = []
    for host, e in beats.items():
        at, sent = epoch(e.get("standby") or ""), epoch(e.get("ts") or "")
        if str(e.get("stands_for") or "").endswith("@" + config.server()) and at is not None and sent and \
                sent - at > LATE_MIN * 60:
            out.append((host, f"the standby for {e['stands_for']} on {host} has made no sound check since "
                              f"{iso(at) if at else 'it was set up'}: `shoal standby status` there"))
    return out


# ---- the decision --------------------------------------------------------------------------------------

def decide(st: dict, obs: dict, now: float, cfg: dict) -> tuple[dict, list[dict]]:
    """(new state, actions) for one observation. `obs`: own_net (the ledger was fetched just now), up (the primary host
    answered), wrote_at (its newest ledger write), maintenance (a window is open for it), offline (the maintainer is),
    seat_stuck (why its seat cannot act, "" when it can), loud (ids of mail that needs action, oldest first),
    loud_since (the oldest one's time). Actions: takeover, wake, standdown, page."""
    st, acts = json.loads(json.dumps(st)), []
    minute = 60.0
    gap, st["tick"] = now - float(st.get("tick") or now), now
    if not obs.get("own_net"):
        # it cannot tell its own outage from the other host's, so nothing seen before counts as continuous either
        st.pop("down_since", None)
        st.pop("up_since", None)
        return st, acts
    st["sound"] = now
    if gap > GAP_S:
        st.pop("down_since", None)
        st.pop("up_since", None)
    if obs.get("up"):
        st.pop("down_since", None)
        st.setdefault("up_since", now)
    else:
        st.pop("up_since", None)
        st.setdefault("down_since", now)

    act = st.get("acting")
    if act:
        loud = [i for i in obs.get("loud") or [] if i not in act["told"]]
        steady = obs.get("up") and now - st["up_since"] >= cfg["back_min"] * minute
        # for a stuck seat it stands in only as long as the maintainer is away: back, they get what the seat leaves
        if steady and not (act["reason"] == "seat" and obs.get("seat_stuck") and obs.get("offline")):
            acts.append({"do": "standdown", "since": act["since"], "why": act["why"], "wakes": act["wakes"]})
            st.setdefault("past", []).append({"since": act["since"], "until": now, "reason": act["reason"]})
            st["past"] = st["past"][-20:]
            st.pop("acting")
        elif obs.get("up") and act["reason"] == "host":
            pass  # answering again, not steady yet: the fence is closed, so nobody is woken to wait behind it
        elif not act["awake"]:
            if act["tries"] < cfg["wake_tries"]:
                acts.append({"do": "takeover", "why": act["why"], "mail": loud})
            elif not act.get("paged"):
                act["paged"] = True
                acts.append({"do": "page", "text": f"the standby operator seat could not be woken in {act['tries']} tries "
                                                   f"while it should stand in for {cfg['primary']}: {act['why']}"})
        elif loud and now - act["last_wake"] >= cfg["gap_min"] * minute:
            if act["wakes"] < cfg["max_wakes"]:
                acts.append({"do": "wake", "mail": loud})
            elif not act.get("paged"):
                act["paged"] = True
                acts.append({"do": "page", "text": f"the standby operator seat has used its {cfg['max_wakes']} wakes of "
                                                   f"this episode; {len(loud)} message(s) to ext:{cfg['label']} wait"})
        return st, acts

    if obs.get("maintenance"):
        st.pop("down_since", None)
        return st, acts
    past = st.get("past") or []
    twice = 2.0 if past and now - past[-1]["until"] < cfg["again_h"] * 3600 else 1.0
    reason = why = ""
    if not obs.get("up"):
        since = max(st["down_since"], obs.get("wrote_at") or 0.0)  # a host that still writes is alive
        if now - since >= cfg["after_min"] * minute * twice:
            reason = "host"
            why = (f"{cfg['host']} has answered no check since {iso(st['down_since'])} and has written nothing to the "
                   f"ledger since {iso(obs['wrote_at']) if obs.get('wrote_at') else 'then'}")
    elif obs.get("offline") and obs.get("seat_stuck") and obs.get("loud_since") and \
            now - obs["loud_since"] >= cfg["seat_min"] * minute * twice:
        reason = "seat"
        why = f"the seat cannot act ({obs['seat_stuck']}) and mail has waited since {iso(obs['loud_since'])}"
    if not reason:
        st.pop("refused", None)
        return st, acts
    if sum(now - p["since"] < 86400 for p in past) >= cfg["max_per_day"]:
        if not st.get("refused"):
            st["refused"] = True
            acts.append({"do": "page", "text": f"{cfg['primary']} is out of reach again ({why}). The standby seat stood in "
                                               f"{cfg['max_per_day']} times in 24 h already and stays out: look at the host"})
        return st, acts
    st["acting"] = {"since": now, "reason": reason, "why": why, "wakes": 0, "tries": 0, "last_wake": 0.0, "told": [],
                    "awake": False}
    acts.append({"do": "takeover", "why": why, "mail": list(obs.get("loud") or []), "first": True})
    return st, acts


# ---- what it observes ----------------------------------------------------------------------------------

def specs() -> list:
    """This ledger's live shoals."""
    import glob
    from roles import ShoalSpec
    out = []
    for p in sorted(glob.glob(os.path.join(config.ledger_dir(), "shoals", "*", "shoal.json"))):
        try:
            s = ShoalSpec.load(p)
        except Exception:  # noqa: BLE001 - one unreadable shoal never stops the others
            continue
        if not getattr(s, "retired_utc", ""):
            out.append(s)
    return out


def reachable(cfg: dict) -> bool:
    """The primary host answers on its route or on any other configured path. ValueError with no route at all."""
    import routes
    up = routes.reachable(cfg["host"], force=True)
    if up is None:
        raise ValueError(f"no route to {cfg['host']} (`[hosts.{cfg['host']}]` in the host config)")
    for target in [] if up else cfg["also_ssh"]:
        try:
            up = subprocess.run([routes.ssh_bin(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, "true"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=12).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            up = False
        if up:
            break
    return bool(up)


def newest_write(events: list[dict], host: str, writers: set[str]) -> float:
    """The newest event that can only come from `host`: its host beat, or a line of a writer that lives there."""
    ts = [str(e.get("ts") or "") for e in events if e.get("by") in writers or
          (e.get("type") == "system" and e.get("kind") == "host-beat" and e.get("host") == host)]
    return (epoch(max(ts)) or 0.0) if ts else 0.0


def loud_mail(mail: list[dict], after: float, now: float) -> list[dict]:
    """Mail that needs the operator: no note, no plain ack, no routine watch report, newer than `after`."""
    floor = max(after, now - MAIL_MAX_H * 3600)
    return [m for m in mail if (epoch(m["ts"]) or 0) > floor and m.get("kind") not in QUIET_KINDS
            and not m["text"].startswith(QUIET_PREFIXES)]


def seat_report(label: str) -> dict:
    """Run on the primary host (`standby seat <label>`): the seat's last activity, and why it cannot act."""
    import handoff_flow
    import reconcile
    import seat_watchdog
    try:
        e = handoff_flow.standalone_entry(label)
    except handoff_flow.HandoffError as exc:
        return {"activity": None, "stuck": f"not saved on this host: {exc}"}
    stop = reconcile.limit_stop(e["harness"], e["session"])
    alert = (e.get("watchdog_state") or {}).get("alert") or {}
    return {"activity": seat_watchdog.last_activity(e),
            "stuck": (stop or {}).get("why") or (str(alert.get("detail") or alert.get("kind") or "") if alert else "")}


def ask_seat(cfg: dict) -> dict:
    """`seat_report` from the primary host over ssh, {} when it gave none."""
    import maintenance
    rc, out = maintenance._remote(cfg["host"], ["standby", "seat", cfg["label"]])
    try:
        return json.loads(out.strip().splitlines()[-1]) if rc == 0 else {}
    except (ValueError, IndexError):
        return {}


def observe(st: dict, cfg: dict, now: float) -> tuple[dict, list[dict]]:
    """(the observation `decide` takes, the mail behind its `loud`)."""
    import maintenance
    import seat_watchdog
    from ledger import Ledger, View, sync_pull
    from roles import host_of
    try:
        own = bool(sync_pull(config.ledger_dir()))
    except Exception:  # noqa: BLE001 - no fetch, no evidence
        own = False
    obs = {"own_net": own, "up": reachable(cfg), "wrote_at": 0.0, "maintenance": False,
           "offline": False, "seat_stuck": "", "loud": [], "loud_since": None}
    if not own:
        return obs, []
    for spec in specs():
        led = Ledger(spec.sid, root=spec.ledger_dir, sync=False)
        view = View(led, spec)
        writers = {r.slug for r in spec.roles if host_of(r, spec) == cfg["host"]} | {f"ext:{cfg['label']}"}
        obs["wrote_at"] = max(obs["wrote_at"], newest_write(led.events(), cfg["host"], writers))
        obs["maintenance"] = obs["maintenance"] or maintenance.from_view(view, cfg["host"], now) is not None
        obs["offline"] = obs["offline"] or view.user_offline() is not None
    act = st.get("acting") or {}
    if obs["up"] and not act and not obs["offline"]:
        return obs, []  # nothing to stand in for: the maintainer is here, and gets what the seat leaves
    # what the primary had not seen: mail since its host's last write, or since the seat's last activity
    after = act.get("mail_after") if act else obs["wrote_at"]
    if obs["up"] and (act.get("reason") == "seat" or (not act and obs["offline"])):
        waiting = loud_mail(seat_watchdog.seat_mail(cfg["label"]), float(st.get("seat_seen") or 0.0), now)
        # one ssh read, and only when mail is old enough to matter
        if act or any(now - (epoch(m["ts"]) or now) >= cfg["seat_min"] * 60 for m in waiting):
            rep = ask_seat(cfg)
            # no report is no reason to step in, and none to step back either
            obs["seat_stuck"] = str(rep.get("stuck") or "") if rep else ("its host gave no report" if act else "")
            if rep and not obs["seat_stuck"]:
                st["seat_seen"] = float(rep.get("activity") or 0.0)
        if not act:
            after = float(st.get("seat_seen") or 0.0)
    mail = loud_mail(seat_watchdog.seat_mail(cfg["label"]), float(after or 0.0), now)
    obs["loud"] = [m["id"] for m in mail]
    obs["loud_since"] = epoch(mail[0]["ts"]) if mail else None
    return obs, mail


# ---- what it does --------------------------------------------------------------------------------------

def _mail_text(mail: list[dict], ids: list[str], label: str) -> str:
    rows = [f"- {m['ts']} {m['by']} [{m['id']}] (shoal {m['sid']}): {m['text'][:300]}" for m in mail if m["id"] in ids]
    if not rows:
        return "\nNo mail that needs action waits now."
    return f"\nMail to ext:{label} that needs action ({len(rows)}):\n" + "\n".join(rows[-15:])


def _record(state: str, cfg: dict, **fields) -> None:
    """The change on every live shoal's ledger, where each host and role reads it."""
    from ledger import Ledger, SYSTEM_WRITER
    for spec in specs():
        try:
            Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "system", event=MODE, mode=MODE, state=state,
                                                          seat=f"{cfg['seat']}@{config.server()}", stands_for=cfg["primary"],
                                                          **fields)
        except Exception as exc:  # noqa: BLE001 - one shoal's record never stops the others
            print(f"standby: {spec.sid}: {state} not recorded: {str(exc)[:120]}")


def _mail_out(to: str, text: str, **kw) -> None:
    from ledger import Ledger, SYSTEM_WRITER
    for spec in specs()[-1:]:  # one message, not one per shoal
        Ledger(spec.sid, root=spec.ledger_dir).append(SYSTEM_WRITER, "msg", to=to, text=text[:900], **kw)


def carry_out(st: dict, acts: list[dict], mail: list[dict], cfg: dict, now: float, dry: bool, out=print) -> None:
    import handoff_flow
    act = st.get("acting") or {}
    for a in acts:
        if dry:
            out(f"standby: would {a['do']}: {a.get('why') or a.get('text') or ''} mail {len(a.get('mail') or [])}")
            continue
        if a["do"] in ("takeover", "wake"):
            if a.get("first"):
                act["mail_after"] = min([epoch(m["ts"]) - 1 for m in mail if m["id"] in a["mail"]] or [now])
                _record("on", cfg, why=a["why"])
            text = (TAKEOVER if a["do"] == "takeover" else MORE).format(
                primary=cfg["primary"], why=a.get("why", ""), brief=f" ({cfg['brief']})" if cfg["brief"] else "",
                mail=_mail_text(mail, a["mail"], cfg["label"]))
            try:
                res = handoff_flow.wake_seat(cfg["seat"], text)
            except Exception as exc:  # noqa: BLE001 - a busy or broken harness is a failed try, counted below
                res = f"not woken: {type(exc).__name__} {str(exc)[:120]}"
            if res.startswith("woken"):
                act.update(awake=True, last_wake=now, wakes=act["wakes"] + 1, told=act["told"] + list(a["mail"]))
            elif a["do"] == "takeover":
                act["tries"] += 1
            out(f"standby: {a['do']}: {res}")
        elif a["do"] == "standdown":
            _record("off", cfg, since=iso(a["since"]))
            _mail_out(f"ext:{cfg['label']}", f"STANDBY HAND-BACK: {cfg['seat']}@{config.server()} stood in for you from "
                      f"{iso(a['since'])} to {iso(now)} ({a['wakes']} wake(s)). Why: {a['why']}. Read its log"
                      f"{' in ' + cfg['brief'] if cfg['brief'] else ''} before you act.", kind="health")
            out(f"standby: gave back after {(now - a['since']) / 60:.0f} min")
        elif a["do"] == "page":
            _mail_out("user", "standby: " + a["text"], kind="health")
            import health
            for spec in specs()[-1:]:
                health.deliver_page(spec, "standby: " + a["text"])
            out(f"standby: paged: {a['text']}")


def tick(dry: bool = False, now: float | None = None, out=print) -> int:
    cfg = settings()
    if not cfg:
        out("standby: not configured on this host ([standby] seat)")
        return 0
    os.makedirs(os.path.dirname(state_path()), exist_ok=True)
    with open(state_path() + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # the tick before is still at it (a slow ssh)
        now = time.time() if now is None else now
        st = load()
        was = {k: st.get(k) for k in ("down_since", "up_since")}
        obs, mail = observe(st, cfg, now)
        st, acts = decide(st, obs, now, cfg)
        if not dry:
            save(st)  # before acting: a tick that dies in a wake never takes over twice
        carry_out(st, acts, mail, cfg, now, dry, out)
        if not dry:
            save(st)
        if st.get("down_since") and not was["down_since"]:
            out(f"standby: {cfg['host']} does not answer (first check)")
        elif was["down_since"] and not st.get("down_since"):
            out(f"standby: {cfg['host']} counted down since {iso(was['down_since'])}, now "
                f"{'answering' if obs['up'] else 'not counted (no own network, a pause, or maintenance)'}")
    return 0


# ---- the commands --------------------------------------------------------------------------------------

def _unit_texts() -> tuple[str, str]:
    import systemd
    return (systemd.service_unit("shoal standby operator seat", config.REPO_DIR, ["standby", "tick"]),
            systemd.timer_unit("shoal standby operator seat timer", ON_CALENDAR))


def cmd_on(a) -> int:
    import handoff_flow
    import jobs
    import routes
    cfg = settings()
    if not cfg:
        print("ERROR: set [standby] seat and primary in this host's config first")
        return 2
    try:
        handoff_flow.standalone_entry(cfg["seat"])
    except handoff_flow.HandoffError:
        print(f"ERROR: no saved seat {cfg['seat']!r} on this host")
        return 2
    if routes.route(cfg["host"]) is None:
        print(f"ERROR: no route to {cfg['host']} (`[hosts.{cfg['host']}]`)")
        return 2
    if a.dry_run:
        print(f"[dry-run] would write and enable {UNIT}.timer: {cfg['seat']} stands in for {cfg['primary']}")
        return 0
    d, reload = jobs.systemd_user_dir()
    os.makedirs(d, exist_ok=True)
    for ext, text in zip(("service", "timer"), _unit_texts()):
        with open(os.path.join(d, f"{UNIT}.{ext}"), "w") as fh:
            fh.write(text)
    if reload:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        r = subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], capture_output=True, text=True)
        if r.returncode:
            print(f"ERROR: {UNIT}.timer not enabled: {(r.stderr or r.stdout)[-160:]}")
            return 1
    print(f"standby on: {cfg['seat']} stands in for {cfg['primary']} after {cfg['after_min']:g} min")
    return 0


def cmd_off(a) -> int:
    import jobs
    if a.dry_run:
        print(f"[dry-run] would disable and remove {UNIT}.timer")
        return 0
    d, reload = jobs.systemd_user_dir()
    if reload:
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], capture_output=True)
    for ext in ("service", "timer"):
        if os.path.exists(os.path.join(d, f"{UNIT}.{ext}")):
            os.remove(os.path.join(d, f"{UNIT}.{ext}"))
    if reload:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    st = load()
    cfg = settings()
    if st.pop("acting", None) and cfg:
        _record("off", cfg, note="standby switched off")
        save(st)
    print("standby off")
    return 0


def cmd_status(a) -> int:
    cfg, st = settings(), load()
    if a.json:
        print(json.dumps({"config": cfg, "state": st}, indent=1))
        return 0
    if not cfg:
        print("standby: not configured on this host")
        return 0
    act, tick_at = st.get("acting"), st.get("tick")
    print(f"standby: {cfg['seat']} for {cfg['primary']}, takes over after {cfg['after_min']:g} min")
    print(f"  now: {'ACTING since ' + iso(act['since']) + ': ' + act['why'] if act else 'watching'}"
          + (f"; {cfg['host']} silent since {iso(st['down_since'])}" if st.get("down_since") else ""))
    print(f"  last check: {iso(tick_at) if tick_at else 'never (shoal standby on)'}"
          + (" LATE: is the timer running?" if tick_at and time.time() - tick_at > GAP_S else ""))
    for p in (st.get("past") or [])[-3:]:
        print(f"  stood in {iso(p['since'])} to {iso(p['until'])} ({p['reason']})")
    return 0


def cmd_check(a) -> int:
    """The fence: 0 only while this host's seat stands in and the primary is still out."""
    cfg, act = settings(), load().get("acting")
    if not cfg or not act:
        print("standby: NOT in charge: stop writing and end your turn")
        return 1
    if act["reason"] == "host" and reachable(cfg):
        print(f"standby: NOT in charge: {cfg['host']} answers again. Stop writing, finish your log, end your turn")
        return 1
    if act["reason"] == "seat":
        rep = ask_seat(cfg)
        if rep and not rep.get("stuck"):
            print(f"standby: NOT in charge: {cfg['primary']} can act again. Stop writing, finish your log, end your turn")
            return 1
    print(f"standby: in charge since {iso(act['since'])}")
    return 0


def cmd_standby(a) -> int:
    try:
        if a.sb_cmd == "tick":
            return tick(dry=a.dry_run)
        if a.sb_cmd == "seat":
            print(json.dumps(seat_report(a.label)))
            return 0
        return {"on": cmd_on, "off": cmd_off, "status": cmd_status, "check": cmd_check}[a.sb_cmd](a)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 2


def add_parser(sub) -> None:
    p = sub.add_parser("standby", help="a standby operator seat on this host for one on another host")
    s = p.add_subparsers(dest="sb_cmd", required=True)
    for name, text in (("on", "write and enable the 2-minute timer"), ("off", "remove it, and end a stand-in"),
                       ("tick", "one check (the timer runs this)")):
        s.add_parser(name, help=text).add_argument("--dry-run", action="store_true", help="print only")
    s.add_parser("status", help="watching or acting, the last check, past stand-ins").add_argument(
        "--json", action="store_true")
    s.add_parser("check", help="the fence a standing-in seat runs before each write: exit 1 when it must stop")
    s.add_parser("seat", help="(run on the primary host) the seat's last activity and why it cannot act, as JSON"
                 ).add_argument("label")
    p.set_defaults(func=cmd_standby)
