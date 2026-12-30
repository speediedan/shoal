#!/usr/bin/env python3
"""Move a role from one shoal to another, with its open work, and leave its history where it happened.

    shoal move-role --from SHOAL --to SHOAL --only ROLE[,ROLE] [--as NEWSLUG] [--doc PATH] [--launch] [--dry-run] [--yes]

**A rename** is a move within one shoal: `--from` and `--to` name the same shoal and `--as` gives each role its new
name. Everything below holds, in one ledger: the role arrives under its new name with its open work, the old name keeps
its history, and peers' references to it are rewritten to the new name. `--doc` points the role at another start doc
(asked for on 2026-12-09, when a research role's mission changed and the maintainer wanted it renamed at its handover
with one role left, not two).

What moves: the role's definition (harness, account, model, host, start doc, fill, working context, per-role context
limits, its tag numbering), its latest queue (active, next, blockers, asks with their ids and held state), its open
claims, the offers addressed to it, its unread mail and unanswered requests, and its recorded wait. References are
rewritten for the new shoal: `<role>:<item>` keeps its form when that role moves too and becomes
`hold:<old shoal>/<role>:<item>` when it stays, and `job:<name>` becomes the job's full unit name.

What does not: grants (signed per shoal, so they are listed with the command that signs each, and nothing is signed here),
the ledger's history (both ledgers get a `role-moved` event naming the other's), the session (a fresh one starts from
the start doc), and items the new shoal already has in other hands or done, which are reported and told to the role.

The steps, in an order that never has two live copies and that a second run finishes wherever the first one stopped:

  stop    the session and watchers in the old shoal
  mark    the old spec: no session, `parked.moving` (the move's id, what the role was) = the journal a re-run reads
  arrive  the new spec: the role, parked, with the same marker
  carry   the new ledger: offers, claims, state, queue, mail; the wait file, the mail cursor, links to its jobs
  leave   the old ledger: a goodbye, the claims released, the offers withdrawn
  link    `role-moved` in both ledgers
  drop    the old spec: the role is gone from it
  settle  the new spec: the marker goes, and the role is parked as it was, or (phase `launch`) ready to start
  launch  a fresh session, when the role was live or `--launch` asks for one

From `mark` to `settle` the role has no session and neither copy can be restarted, parked or removed (park.under_move). Every
event written has an id made from the move's id and the event it carries, so a re-run writes only what is missing. The
retirement hook never runs: the role's folder stays in use.

Job units are not touched. Their records, logs and exit codes stay under the old shoal's name; `jobs.unit_shoal` finds them
from the full unit name, so a wait on one resolves in the new shoal as it would have in the old.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
from ledger import DEFAULT_PRIO, SYSTEM_WRITER, Ledger, LedgerError, View, iso, item_key, parse_ts, short, sync_push, utcnow  # noqa: E402
from roles import ShoalSpec, contexts_dir, find_spec, host_of, is_local, mail_read_since, state_dir  # noqa: E402

SLUG_RE = re.compile(r"[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*")
HEALTH_KEYS = ("context_restart_k", "context_restart", "context_defer_h", "context_defer_k")  # may name single roles
REMOTE_TIMEOUT_S = 1800


class Refused(RuntimeError):
    pass


def step(name: str, slug: str) -> None:
    """Called before each step (tests interrupt the move here)."""


def new_event_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:10]


def marker(role) -> dict:
    return (getattr(role, "parked", None) or {}).get("moving") or {}


# ---- the plan --------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Plan:
    slug: str                     # in the old shoal
    new: str                      # in the new one
    phase: str                    # move | finish (the old spec has dropped it) | done
    role: object = None           # the role as the new shoal gets it (phase move)
    launch: bool = False
    mark: dict = dataclasses.field(default_factory=dict)
    carry: list = dataclasses.field(default_factory=list)   # (writer, type, id, seconds before now, fields)
    leave: list = dataclasses.field(default_factory=list)
    wait: dict = dataclasses.field(default_factory=dict)
    jobs: list = dataclasses.field(default_factory=list)    # job metas to list in the new shoal
    health: dict = dataclasses.field(default_factory=dict)  # per-role settings under features.health
    exempt: bool = False                                    # features.autopark.exempt named it
    lines: list = dataclasses.field(default_factory=list)   # what the plan prints
    left: list = dataclasses.field(default_factory=list)    # items that cannot come, with why
    grants: list = dataclasses.field(default_factory=list)
    refused: list = dataclasses.field(default_factory=list)

    def say(self, what: str, text: str) -> None:
        self.lines.append(f"  {what:<9} {text}")


class Shoal:
    """One side of the move: its spec, ledger and folded view. `dry` reads this clone as it is, with no pull and no lock."""

    def __init__(self, sid: str, dry: bool):
        self.sid, self.path = sid, find_spec(sid)
        try:
            spec = ShoalSpec.load(self.path)
            if not dry:
                Ledger(sid, root=spec.ledger_dir).pull()
                spec = ShoalSpec.load(self.path)  # the spec lives in the same clone
        except OSError as exc:
            raise Refused(f"no spec for shoal {sid} ({exc})") from exc
        if spec.sid != sid:
            raise Refused(f"{self.path} is the spec of {spec.sid}, not {sid}")
        self.spec = spec
        self.led = Ledger(sid, root=spec.ledger_dir, sync=not dry)
        if not self.led.exists():
            raise Refused(f"no ledger for {sid} at {self.led.ldir}")
        self.view = View(self.led, spec)

    def save(self, note: str) -> None:
        from cli import persist_spec
        persist_spec(self.spec, self.path, note=note)


def covers(tgt: Shoal, item: str) -> str:
    """Why the new shoal would not see `item` by itself ('' when it does): its repository is not one of the shoal's, or its
    last board digest does not list it. An item is moved either way; this is for the maintainer."""
    key = item_key(item)
    repo = key.split("#", 1)[0]
    repos = {r.lower() for r in tgt.spec.effective_repos}
    if repos and repo not in repos and repo not in {r.split("/")[-1] for r in repos}:
        return f"{repo} is not one of {tgt.sid}'s repositories"
    import digest
    doc = digest.load(tgt.sid, max_age_min=float("inf"))
    if doc is not None and key not in {item_key(k) for k in doc.get("items") or {}}:
        return f"not an open item on {tgt.sid}'s board (digest of {doc.get('generated_utc', '?')})"
    return ""


def taken_there(tgt: Shoal, new: str, item: str, old: str = "") -> str:
    """Why `new` cannot hold `item` in the new shoal, '' when it can. In a rename, `old` (the role's own old name in the
    same shoal) holding or being offered it is no other holder."""
    key, v = item_key(item), tgt.view
    if key in v.done:
        return (f"done there by {v.done[key]['by']} {v.done[key]['ts']}; if work is left, the maintainer opens it again with "
                f"`shoal offer --shoal {tgt.sid} --to {new} --item {key}`")
    w = v.winner(key)
    if w is not None and w["by"] not in (new, old):
        return f"held there by {w['by']} since {w['ts']}"
    other = [o["to"] for o in v.by_item.get(key, []) if o["status"] == "open" and o["to"] not in (new, old, "*")]
    return f"offered there to {', '.join(sorted(set(other)))}" if other else ""


def not_at_rest(shoal: Shoal, role) -> list[str]:
    """Why stopping this role now could lose something: a turn, a person in the session, background work. Empty for a
    parked role with nothing running, and for a live one at a boundary (idle, or waiting with nothing in flight)."""
    import health
    import park
    busy = health.claude_busy() if role.ecosystem == "claude" else {}
    if not role.session:
        live = park.live_while_parked(shoal.spec, role, busy)
        return [f"it is recorded as parked, but {live}: park it again first"] if live else []
    out = []
    st = shoal.view.role_state(role.slug) or {}
    status = st.get("state") or ("idle" if shoal.view.is_idle(role.slug) else "active")
    if status not in ("idle", "waiting"):
        out.append(f"its status is {status}: let it reach a boundary (idle, or waiting), or park it")
    if park.session_held(role, shoal.spec.dir):
        out.append(f"a running turn or an attached client holds its {role.ecosystem} session, and nothing here can stop it")
    elif role.ecosystem == "claude":
        client = park._claude_client(role)
        if client:
            out.append(f"a person may be in its session: {client}")
        if park.claude_live(role):  # with no live worker (an earlier run stopped it) there is no turn to lose
            if health.session_between_turns(role, busy, shoal.spec.dir) is not True:
                out.append("it is not known to be between turns")
            from backends import claude_find, work_holds
            row = claude_find(health._CLAUDE_ROWS, role.session) or {}
            if row and work_holds(row, health.claude_job_state(row)):
                out.append("its session has background work in flight, which a stop would end")
    elif health.session_between_turns(role, busy, shoal.spec.dir) is not True:
        out.append("it is not known to be between turns")
    return out


def moved_to(src: Shoal, tgt_sid: str) -> dict[str, dict]:
    """{slug: its `role-moved` event} for the roles that went from `src` to `tgt_sid` and are not back."""
    return {str(e["role"]): e for e in src.view.moves if e.get("to_shoal") == tgt_sid and src.spec.role(str(e["role"])) is None}


class Rewriter:
    """References as the new shoal reads them."""

    def __init__(self, src: Shoal, tgt: Shoal, slug: str, names: dict[str, str]):
        self.src, self.tgt, self.slug, self.names = src, tgt, slug, names
        self.changed: list[str] = []
        self.jobs: list[str] = []  # units a rewritten reference names

    def _note(self, was: str, now: str) -> str:
        if was != now and f"{was} -> {now}" not in self.changed:
            self.changed.append(f"{was} -> {now}")
        return now

    def target(self, t: str) -> str:
        """A wait target or run blocker: a job by its full unit name, an offer wait by the role's new name."""
        kind, _, ref = str(t or "").partition(":")
        if kind == "job" and ref:
            import jobs
            unit = ref.removesuffix(".service") if ref.startswith("shoal-") else jobs.find_unit(self.src.sid, self.slug, ref)
            self.jobs.append(unit)
            return self._note(t, f"job:{unit}")
        if kind == "offer" and ref in self.names:
            return self._note(t, f"offer:{self.names[ref]}")
        return t

    def role_ref(self, b: str, stays: str = "") -> str:
        """`<role>[:<item>]`: the role's new name when it moves too, else `stays` + `<old shoal>/<role>[:<item>]`."""
        who, sep, item = str(b or "").partition(":")
        if who in self.names:
            return self._note(b, self.names[who] + sep + item)
        if self.src is self.tgt:  # a rename: a peer is in the same shoal, and its reference stays as it is
            return b
        if who and (self.src.spec.role(who) is not None or self.tgt.spec.role(who) is not None):
            return self._note(b, f"{stays}{self.src.sid}/{b}")
        return b

    def blocker(self, b: str) -> str:
        import blockers
        k = blockers.kind(b)
        if k == "order":  # the role that orders it: by its new name when it moves too, else a hold naming the old shoal
            new = self.role_ref(b.split(":", 1)[1], "hold:")
            return new if new.startswith("hold:") else f"order:{new}"
        return self.role_ref(b, "hold:") if k == "role" else self.target(b) if k == "run" else b


def plan_one(src: Shoal, tgt: Shoal, slug: str, new: str, names: dict[str, str], launch: bool, cmd: str, doc: str = "") -> Plan:
    """Everything the move of one role would do, read from both sides. Writes nothing."""
    sv, role = src.view, src.spec.role(slug)
    same = src is tgt  # a rename within one shoal
    arrived = next((r for r in tgt.spec.roles if marker(r).get("from") == src.sid and marker(r).get("role") == slug
                    and not (same and r.slug == slug)), None)
    if role is None:
        if arrived is not None:
            m = marker(arrived)
            p = Plan(slug, arrived.slug, "finish", launch=bool(m.get("launch")) or launch, mark=m)
            p.say("resume", f"{slug} has left {src.sid} and is in {tgt.sid} as {arrived.slug}, parked by the move: finish it there")
            return p
        gone = moved_to(src, tgt.sid).get(slug)
        p = Plan(slug, str((gone or {}).get("other_role") or new), "done")
        if gone is None:
            p.refused.append(f"no role {slug} in {src.sid} (it has {', '.join(r.slug for r in src.spec.roles) or 'none'})")
        else:
            p.say("done", f"already moved at {gone['ts']} (as {p.new}, event {gone['id']}): nothing to do")
        return p

    was = marker(role)
    if was and was.get("to") != tgt.sid:
        return Plan(slug, new, "move", refused=[f"{slug} is already being moved to {was.get('to')}: finish that: `{was.get('cmd')}`"])
    if was or arrived is not None:  # an earlier run chose the name: the new shoal may already hold its work
        m = was or marker(arrived)
        new, names[slug] = str(m.get("as") or new), str(m.get("as") or new)
        launch = launch or bool(m.get("launch"))
    live = bool(role.session)
    launch = launch or live
    p = Plan(slug, new, "move", launch=launch)
    for s in (src, tgt):
        if s.spec.retired_utc:
            p.refused.append(f"{s.sid} is retired ({s.spec.retired_utc})")
    if role.aux:
        p.refused.append(f"{slug} is {src.sid}'s residual lane, which belongs to its shoal (`aux-init` makes one in another)")
    if not SLUG_RE.fullmatch(new):
        p.refused.append(f"--as {new!r} is not a role slug")
    if same and new == slug:
        p.refused.append(f"a move within {src.sid} is a rename: pass --as NEWSLUG")
    if tgt.spec.role(new) is not None and tgt.spec.role(new) is not arrived:
        p.refused.append(f"{tgt.sid} already has a role {new}: pass --as NEWSLUG")
    p.refused += not_at_rest(src, role)

    mid = str((was or marker(arrived)).get("id") or "") or new_event_id(src.sid, tgt.sid, slug, role.tag, iso(), os.urandom(4).hex())
    parked = dict(was.get("was") or {}) if was else dict(role.parked or {})
    session = str(role.session or was.get("session") or parked.get("session") or "")
    p.mark = {"id": mid, "from": src.sid, "to": tgt.sid, "role": slug, "as": new, "phase": "moving", "launch": launch, "at": str((was or marker(arrived)).get("at") or iso()),
              "was": parked, "session": session, "tag": str(was.get("tag") or role.tag), "cmd": cmd,
              "out": new_event_id(mid, "out"), "in": new_event_id(mid, "in")}
    rw = Rewriter(src, tgt, slug, names)

    # the role itself
    host = host_of(role, src.spec)
    r = copy.deepcopy(role)
    r.slug, r.session, r.parked = new, "", {}
    if r.title == slug:
        r.title = new
    past = [int((g.get("seqs") or {}).get(new) or 0) for g in tgt.spec.generations]
    r.seq = max([role.seq] + past) + (1 if launch else 0)
    r.server = "" if not host and not tgt.spec.home else "" if (host or config.server()) == tgt.spec.home else (host or config.server())
    for f in ("doc", "dir"):
        v = os.path.expanduser(getattr(r, f) or "")
        if v and not os.path.isabs(v):
            setattr(r, f, os.path.join(src.spec.dir, v))
    if doc:
        r.doc = os.path.abspath(os.path.expanduser(doc))
        if not os.path.isfile(r.doc):
            p.refused.append(f"--doc {r.doc}: no such file on this host")
    p.role = r
    trial = copy.deepcopy(tgt.spec)
    trial.roles = [x for x in trial.roles if x.slug != new] + [r]
    p.refused += [e for e in trial.validate() if e not in tgt.spec.validate()]
    if launch:
        p.refused += _cannot_launch(tgt, r)
    at = f" on {host}" if host else ""
    p.say("role", f"{r.ecosystem}" + (f" ({r.account})" if r.account else "") + f"{at}, fill={r.fill}, {role.tag}"
          + (f" -> {r.tag}" if r.tag != role.tag else "") + f", start doc {r.doc}"
          + (f" (was {role.doc})" if doc and r.doc != role.doc else ""))
    p.say("arrives", ("live: a fresh session from its start doc" if launch else "parked, as it is now"
                      + (f" (until {rw.target(str(parked['until']))})" if parked.get("until") else ""))
          + (f"; works in {tgt.spec.dir}, not {src.spec.dir}" if tgt.spec.dir != src.spec.dir else ""))
    q = sv.queues.get(slug) or {}
    if live:
        p.say("stops", f"its session {role.session[:12]} and watchers in {src.sid}"
              + ("" if q.get("restart_ready") else "; NOTE: it has not marked itself restart-ready, so its start doc may be behind"))
    sh = (src.spec.features or {}).get("health")
    for key in HEALTH_KEYS:
        v = sh.get(key) if isinstance(sh, dict) else None
        if isinstance(v, dict) and slug in v:
            p.health[key] = v[slug]
    ap = (src.spec.features or {}).get("autopark")
    p.exempt = isinstance(ap, dict) and slug in (ap.get("exempt") or [])
    if p.health or p.exempt:
        p.say("settings", ", ".join([f"{k}={v}" for k, v in p.health.items()] + (["autopark exempt"] if p.exempt else [])))

    # the work: what another role there holds, or has done, cannot come
    uncovered: dict[str, str] = {}

    def stays(item: str, what: str) -> bool:
        why = taken_there(tgt, new, item, slug if same else "")
        if why:
            if not any(item_key(x[0]) == item_key(item) for x in p.left):
                p.left.append((item_key(item), what, why))
            return True
        gap = covers(tgt, item)
        if gap:
            uncovered[item_key(item)] = gap
        return False

    by_role, offers, mail = [], [], []  # what folds after what: offers, then the role's own events, then its mail

    def ev(rows: list, by: str, typ: str, origin: str, age: int, **fields) -> None:
        rows.append((by, typ, new_event_id(mid, typ, origin), age, fields))

    claims = sv.active(slug)
    held = [c for c in claims if not c.get("contested") and not stays(str(c["item"]), "claim")]
    held_offers = {item_key(o["item"]): o for o in sv.offers.values() if o.get("to") == slug and o["status"] == "claimed"}
    for c in held:
        o = held_offers.get(item_key(c["item"])) or {}
        if r.fill != "self":  # such a role may claim only what is offered to it
            ev(offers, SYSTEM_WRITER, "offer", c["id"], 2, to=new, item=item_key(c["item"]), verb=c.get("verb"), base=c.get("base"),
               prio=int(o.get("prio") or DEFAULT_PRIO), note=o.get("note"), src="moved", moved={"shoal": src.sid, "id": o.get("id") or c["id"]})
        ev(by_role, new, "claim", c["id"], 1, item=item_key(c["item"]), verb=c.get("verb"), base=c.get("base"), src="moved",
           moved={"shoal": src.sid, "id": c["id"], "ts": c["ts"]})
    open_offers = [o for o in sv.queue(slug) if o["to"] == slug]
    came = [o for o in open_offers if not stays(str(o["item"]), "offer")]
    for o in came:
        ev(offers, "user" if o["by"] == "user" else SYSTEM_WRITER, "offer", o["id"], 2, to=new, item=item_key(o["item"]),
           verb=o.get("verb"), base=o.get("base"), prio=int(o.get("prio") or DEFAULT_PRIO), note=o.get("note"),
           src=o.get("src"), now=o.get("now"), moved={"shoal": src.sid, "id": o["id"], "by": o["by"], "ts": o["ts"]})

    st = dict(sv.role_state(slug) or {})
    if st:
        ev(by_role, new, "state", st["id"], 1, state=st.get("state"), sub=st.get("sub"), holder=st.get("holder"),
           rescan_utc=st.get("rescan_utc"), target=rw.target(st.get("target", "")), blocked_on=rw.role_ref(st.get("blocked_on", "")),
           note=f"moved from {src.sid}", tag=r.tag, host=st.get("host"), moved={"shoal": src.sid, "id": st["id"], "ts": st["ts"]})
    import state as _state
    p.wait = dict(_state.read_wait(src.sid, slug) or {})
    if p.wait.get("target"):
        p.wait["target"] = rw.target(p.wait["target"])
    nb: dict = {}
    if q:
        active = "" if not q.get("active") or stays(q["active"], "active item") else q["active"]
        nxt = [x for x in q.get("next") or [] if not stays(x, "next item")]
        keep = {item_key(x) for x in nxt}
        nb = {k: rw.blocker(str(b)) for k, b in (q.get("next_blocked") or {}).items() if item_key(k) in keep}
        meta = {k: m for k, m in (q.get("next_blocked_meta") or {}).items() if k in nb}
        ver = max(int(q.get("version") or 0), int((tgt.view.queues.get(new) or {}).get("version") or 0)) + 1
        ev(by_role, new, "queue", q["id"], 1, version=ver, active=active or None, next=nxt, asks=q.get("asks"),
           asks_held=q.get("asks_held"), reason=f"moved from {src.sid} (its queue v{q.get('version')})", status=q.get("status"),
           tag=r.tag, next_blocked=nb or None, next_blocked_meta=meta or None, moved={"shoal": src.sid, "id": q["id"], "ts": q["ts"]})
        p.say("queue", f"v{q.get('version')}: active={active or '-'} next={','.join(nxt) or '-'}")
        import ask_answers
        for a in q.get("asks") or []:
            p.say("ask", f"[{ask_answers.ask_id(a)}] {short(ask_answers.first_line(a), 100)}")
        for h in q.get("asks_held") or []:
            p.say("ask", f"[{ask_answers.ask_id(h.get('ask'))}] {ask_answers.held_label(h)}: {short(ask_answers.first_line(h.get('ask')), 80)}")
        from ledger import queue_next_max
        if len(nxt) > queue_next_max(tgt.spec):
            p.say("note", f"{len(nxt)} next items, and {tgt.sid} allows {queue_next_max(tgt.spec)}: the role trims them at its next queue write")
    p.say("claims", ", ".join(item_key(c["item"]) for c in held) or "none")
    p.say("offers", ", ".join(item_key(o["item"]) for o in came) or "none")
    if st.get("state") == "waiting":
        p.say("wait", f"{st.get('sub') or '?'}" + (f" on {rw.target(st['target'])}" if st.get("target") else "")
              + (f", blocked on {rw.role_ref(st['blocked_on'])}" if st.get("blocked_on") else ""))

    n_mail = _plan_mail(src, slug, new, names, parked, lambda *x, **f: ev(mail, *x, **f), p)
    p.say("mail", f"{n_mail} unread or unanswered message(s)")

    # running jobs stay where they are
    import runblock
    rows = {j["unit"]: j for j in runblock.job_states(src.sid, slug)}
    for m in runblock.role_metas(src.sid, slug):
        j = rows.get(m["unit"]) or {}
        if j.get("state") in ("running", "unreachable", "unknown") or m["unit"] in rw.jobs:
            p.jobs.append(m)
            p.say("job", f"{m['unit']}" + (f" on {j['host']}" if j.get("host") else "") + f": {j.get('state', '?')}, carries on "
                  f"under its own name; the role sees its end as `job:{m['name']}` or by the full name")
    try:
        import pool_reserve
        for x in pool_reserve.report():
            if x.get("alive") and x.get("for") == f"{src.sid}/{slug}":
                p.say("note", f"reservation {x['id']} stays under {src.sid}/{slug} until it ends ({x.get('until')})")
    except Exception:  # noqa: BLE001 - no pool here
        pass

    parked_until = rw.target(str(parked.get("until") or ""))
    if parked_until:
        p.mark["until"] = parked_until
    for c in rw.changed:
        p.say("rewrites", c)
    for k, why in sorted(uncovered.items()):
        p.say("outside", f"{k} moves, but {why}: {tgt.sid} neither ranks nor checks it by itself")
    for k, what, why in p.left:
        p.say("LEFT", f"{k} ({what}): {why}; the role is told")
    _plan_grants(src, tgt, slug, new, p)
    _plan_leave(src, tgt, slug, names, claims, sorted({item_key(c["item"]) for c in held}), open_offers, held_offers, p, mid)
    if os.path.exists(_context_file(src.sid, slug)):
        p.say("context", f"its working context file, {_context_file(src.sid, slug)}")
    try:
        with open(os.path.expanduser(r.doc), errors="replace") as fh:
            named = fh.read().count(src.sid)
    except OSError:
        named = 0
    if named and not same:
        p.say("note", f"its start doc names {src.sid} {named} time(s): the role brings it up to date")

    if same:
        text = [f"You were renamed in this shoal: you were {slug} (last incarnation {p.mark['tag']}), and you are {new} now. Your "
                f"queue, claims, offers, asks, wait and unread mail came with you; your history stays under your old name "
                f"(`shoal show --shoal {src.sid} --slug {slug}`). Write and answer as {new} from now on."]
    else:
        text = [f"You moved here from shoal {src.sid}, where you were {slug} (last incarnation {p.mark['tag']}). Your queue, claims, offers, "
                f"asks, wait and unread mail came with you; your history stays in that shoal's ledger (`shoal show --shoal {src.sid} --slug {slug}`)."]
    if rw.changed:
        text.append("Rewritten for this shoal: " + "; ".join(rw.changed) + ".")
    if p.left:
        text.append("NOT yours here, so left out of your queue: " + "; ".join(f"{k} ({why})" for k, _, why in p.left) + ". Settle these with their holders.")
    if p.grants:
        text.append("Your grants did not move (they are signed per shoal): " + "; ".join(short(g, 80) for g in p.grants)
                    + ". Act on none of them until `next` lists it here.")
    if named and not same:
        text.append(f"Your start doc still names {src.sid}: bring it up to date, with this shoal's id in its commands.")
    if same:
        text.append(f"Your start doc ({r.doc}) and anything that writes as you (scripts, timers, issue templates) should say "
                    f"{new}, not {slug}: bring them up to date.")
    ev(mail, SYSTEM_WRITER, "msg", "arrival", 0, to=new, kind="info", text=" ".join(text))
    p.carry = offers + by_role + mail
    return p


def _context_file(sid: str, slug: str) -> str:
    return os.path.join(contexts_dir(sid), f"{slug}.json")


def _cannot_launch(tgt: Shoal, role) -> list[str]:
    """Why a fresh session of the role would not start in the new shoal: checked before anything stops."""
    import park
    import startdoc
    from backends import claude_untrusted, tool_which
    from doctor import ECOSYSTEM_TOOLS
    out = [w for w in (park._ecosystem_refusal(role.ecosystem),
                       claude_untrusted(role.account, tgt.spec.dir) if role.ecosystem == "claude" else "") if w]
    tool = ECOSYSTEM_TOOLS.get(role.ecosystem, "")
    if tool and not tool_which(tool):
        out.append(f"{tool} is not on this host's tool path, so no new {role.ecosystem} session can start")
    doc = startdoc.check(role.doc)
    if not doc["ok"]:
        out.append("its start doc would not carry a new session: " + "; ".join(doc["problems"]))
    return out


def _plan_mail(src: Shoal, slug: str, new: str, names: dict, parked: dict, ev, p: Plan) -> int:
    """The role's unread mail and the requests it has not answered, as the new ledger gets them. The maintainer's keep
    their writer, so they keep their weight. A peer's come from the system writer, naming the peer and its shoal: the
    peer is no writer there, and a reply to it goes to the old ledger as mail from an outside seat."""
    v = src.view
    # no session since it was parked: nothing after that was read, whatever a lost cursor (a reboot) says
    since = min(x for x in (mail_read_since(src.sid, slug), str(parked.get("at") or "")) if x)
    handing = {t["req"] for t in v.transfers(slug) if t["status"] == "pending" and t["req"]}
    got = {m["id"]: m for m in v.msgs_to(slug, since) + v.unacked_to(slug)}
    n = 0
    for m in sorted(got.values(), key=lambda m: m["ts"]):
        if m["id"] in handing:
            p.say("note", f"transfer request {m['id']} ({short(m.get('text', ''), 60)}) stays behind: it names roles of {src.sid}")
            continue
        n += 1
        origin = {"shoal": src.sid, "id": m["id"], "by": m["by"], "ts": m["ts"]}
        text = str(m.get("text") or "")
        if m["by"] == "user":
            if isinstance(m.get("order"), list):  # shoal's own words around the order: the command it names must work
                text = text.replace(f"--shoal {src.sid}", f"--shoal {p.mark['to']}").replace(f"--slug {slug}", f"--slug {new}")
            direct = m.get("to") == slug
            ev("user", "msg", m["id"], 0, to=new, kind=m.get("kind"), text=text, re=m.get("re"), order=m.get("order"), note=m.get("note"),
               ack=m.get("ack") if direct else None, wake=m.get("wake") if direct else None, moved=origin)
            continue
        reply = ""
        if m.get("kind") == "request" and m.get("ack") and not m["by"] == SYSTEM_WRITER:
            here = names.get(m["by"]) or (m["by"] if p.mark.get("to") == src.sid else "")
            reply = (f" (it asked for an ack: answer {here} here, `--re {m['id']}`)" if here else
                     f" (it asked for an ack: `shoal msg --shoal {src.sid} --by ext:{new} --to {m['by']} --re {m['id']} --text ..`)")
        ev(SYSTEM_WRITER, "msg", m["id"], 0, to=new, kind="info", moved=origin,
           text=f"[from {m['by']} in shoal {src.sid}, {m['ts']}] {text}{reply}")
    return n


def _plan_grants(src: Shoal, tgt: Shoal, slug: str, new: str, p: Plan) -> None:
    import grants
    there = {(g.get("scope"), g.get("kind") or "") for g in grants.grants_for(tgt.view, tgt.spec, new)}
    for g in grants.grants_for(src.view, src.spec, slug):
        level = "shoal-wide" if g.get("role") == "*" else "role"
        if (g.get("scope"), g.get("kind") or "") in there:
            p.say("grant", f"{g['id']} ({level}) {g.get('scope', '')}: {tgt.sid} has the same one")
            continue
        p.grants.append(f"{g.get('kind') + ': ' if g.get('kind') else ''}{g.get('scope', '')}"
                        + (f" (while {g['while']})" if g.get("while") else ""))
        sign = ["shoal", "grant", "--shoal", tgt.sid, "--role", new, "--scope", str(g.get("scope") or "")]
        sign += (["--kind", g["kind"]] if g.get("kind") else []) + (["--until", g["until"]] if g.get("until") else []) \
            + (["--while", g["while"]] if g.get("while") else [])
        p.say("GRANT", f"{g['id']} ({level}" + (f", until {g['until']}" if g.get("until") else ", no end") + ") does not move. To give it there, "
              f"you sign, after the move: {shlex.join(sign)}")
    if p.grants and not grants.enabled(tgt.spec):
        p.say("note", f"signed grants are off in {tgt.sid} (`shoal upgrade --enable grants`)")


def _plan_leave(src: Shoal, tgt: Shoal, slug: str, names: dict, claims: list, took: list[str], open_offers: list,
                held_offers: dict, p: Plan, mid: str) -> None:
    """The old ledger's last events about the role, and what its peers there must know."""
    new = p.new
    why = f"moved to {tgt.sid}" if src is not tgt else f"renamed {new}"
    waiters = sorted({f"{b['role']} (on {b['item'] or b['own'] or 'it'})" for b in src.view.blocked_by(slug) if b["role"] not in names})
    for w in waiters:
        p.say("stays", f"{w} waits on {slug} in {src.sid}: it is told to record that wait anew")
    if src is tgt:
        text = (f"{slug} is renamed {new} in this shoal: write to {new} from now on; mail to {slug} is not read."
                + (f" Waiting on it: {', '.join(waiters)}: record that wait again as `{new}:<item>`." if waiters else ""))
    else:
        if took and any(r.fill == "self" for r in src.spec.roles if r.slug not in names):
            p.say("note", f"{', '.join(took)}: free in {src.sid} after this, where self-filling roles stay; they are told these are taken")
        text = (f"{slug} has moved to shoal {tgt.sid}" + (f" as {new}" if new != slug else "") + ". It works and answers there, not here."
                + (f" It took {', '.join(took)} along: do not take these here." if took else "")
                + (f" Waiting on it: {', '.join(waiters)}: record that wait again as `hold:{tgt.sid}/{new}:<item>`, or on the item itself "
                   "(`upstream:gh-issue:<owner/repo>#<n>`)." if waiters else ""))

    def row(by: str, typ: str, origin: str, **f) -> None:
        p.leave.append((by, typ, new_event_id(mid, "leave", typ, origin), 0, f))
    row(slug, "msg", "goodbye", to="*", kind="info", text=text)
    for k in sorted({item_key(c["item"]) for c in claims}):
        row(slug, "release", k, item=k, kind="handoff", reason=why)
    for k in sorted({item_key(o["item"]) for o in open_offers} | set(held_offers)):
        row("user", "withdraw", k, item=k, to=slug, reason=why)
    if not [r for r in src.spec.roles if r.slug not in names]:
        p.say("note", f"{src.sid} has no role left after this: it takes no restart until it gets one, or is retired")


# ---- the move --------------------------------------------------------------------------------------------------

def put(led: Ledger, rows: list, subject: str) -> int:
    """Append the rows whose id the ledger does not have yet, one commit per writer, then push. How many were new."""
    have = {e.get("id") for e in led.events(reload=True)}
    now, n = utcnow(), 0
    for by, typ, eid, age, fields in rows:
        if eid in have:
            continue

        def stamp(e: dict, eid=eid, age=age) -> None:
            # one second folds by writer, not by order written: an offer must come before the claim that takes it
            e["id"], e["ts"] = eid, iso(now - datetime.timedelta(seconds=age))
        led.append(by, typ, _commit=False, _finalize=stamp, **fields)
        n += 1
    for by in dict.fromkeys(r[0] for r in rows):
        led.commit_own(by, f"{led.sid} {subject}")
    if led.sync:
        sync_push(led.root)
    return n


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as fh:
        fh.write(text)
    os.replace(path + ".tmp", path)


def move_one(src: Shoal, tgt: Shoal, p: Plan) -> None:
    """Steps `stop` to `settle` for one role, each safe to repeat."""
    slug, new = p.slug, p.new
    if p.phase == "move":
        _stop_and_mark(src, p)
        step("arrive", slug)
        if tgt.spec.role(new) is None:
            p.role.parked = {"at": iso(), "by": "user", "note": f"arriving from {src.sid}", "until": "",
                             "session": p.mark["session"], "moving": p.mark}
            tgt.spec.roles.append(p.role)
            _carry_settings(tgt, p)
            tgt.save(f"{new} arrives from {src.sid}")
        step("carry", slug)
        put(tgt.led, p.carry, f"{new} moved from {src.sid}")
        _carry_files(src, tgt, p)
        step("leave", slug)
        put(src.led, p.leave, f"{slug} moved to {tgt.sid}")
    if p.phase != "done":
        m = p.mark
        step("link", slug)
        about = {"event": "role-moved", "tag": m["tag"], "session": m.get("session"), "move": m["id"]}
        if src is tgt:
            about["renamed"] = True
        put(src.led, [(SYSTEM_WRITER, "system", m["out"], 0, dict(about, role=slug, to_shoal=tgt.sid, other_role=new, other_event=m["in"],
                                                                 fill=getattr(p.role, "fill", None) or "assigned"))],
            f"role-moved {slug}")
        put(tgt.led, [(SYSTEM_WRITER, "system", m["in"], 0, dict(about, role=new, from_shoal=src.sid, other_role=slug, other_event=m["out"]))],
            f"role-moved {new}")
        step("drop", slug)
        if src.spec.role(slug) is not None:
            src.spec.roles = [r for r in src.spec.roles if r.slug != slug]
            if src is tgt:
                _drop_settings(src, slug)
            src.save(f"{slug} moved to {tgt.sid}" if src is not tgt else f"{slug} renamed {new}")
        step("settle", slug)
        r = tgt.spec.role(new)
        if marker(r):
            was = dict(m.get("was") or {})
            if p.launch:
                r.parked = dict(r.parked, note=f"moved from {src.sid}, not started yet", moving=dict(m, phase="launch", launch=True))
            else:
                r.parked = dict(was, **({"until": m["until"]} if m.get("until") else {}))
            tgt.save(f"{new} moved from {src.sid}")
    print(f"{slug}: in {tgt.sid} as {new}; " + (f"{src.sid} keeps its history" if src is not tgt
                                                 else f"its history stays under {slug}"))


def _stop_and_mark(src: Shoal, p: Plan) -> None:
    import park
    role = src.spec.role(p.slug)
    step("stop", p.slug)
    if role.session:
        did = park.stop_session(role)
        print(f"{p.slug}: {did}")
        if "STILL LIVE" in did:
            raise Refused(f"{p.slug}'s session did not stop, so it could go on writing as the role: nothing was changed")
    killed, left = park.end_watchers(src.sid, p.slug)
    if left:
        raise Refused(f"{p.slug}: ledger-watch {left} would not end (kill -9 them, then run this again)")
    if killed:
        print(f"{p.slug}: ledger-watch ended: {killed}")
    step("mark", p.slug)
    if marker(role):
        return
    role.session = ""
    role.parked = {"at": iso(), "by": "user", "note": f"moving to {p.mark['to']}", "until": "", "session": p.mark["session"], "moving": p.mark}
    src.save(f"{p.slug} is moving to {p.mark['to']}")
    now = src.spec.role(p.slug)
    if now is None or now.session or marker(now).get("id") != p.mark["id"]:  # a restart saved a newer session meanwhile (cli.merge_spec)
        raise Refused(f"{p.slug} was restarted or changed while this ran: nothing was moved; run it again")


def _carry_settings(tgt: Shoal, p: Plan) -> None:
    """Per-role entries under `features`: a setting the new shoal has for everyone becomes its `*` entry beside the role's."""
    feats = copy.deepcopy(tgt.spec.features or {})
    if p.health and feats.get("health"):
        h = feats["health"] if isinstance(feats["health"], dict) else {}
        for k, v in p.health.items():
            cur = h.get(k)
            h[k] = dict(cur if isinstance(cur, dict) else {} if cur is None else {"*": cur}, **{p.new: v})
        feats["health"] = h
    if p.exempt and feats.get("autopark"):
        ap = feats["autopark"] if isinstance(feats["autopark"], dict) else {}
        feats["autopark"] = dict(ap, exempt=sorted(set(ap.get("exempt") or []) | {p.new}))
    tgt.spec.features = feats


def _drop_settings(shoal: Shoal, slug: str) -> None:
    """A rename: the old name's own entries under `features` (health keys, autopark exemption) go with it."""
    feats = copy.deepcopy(shoal.spec.features or {})
    h = feats.get("health")
    if isinstance(h, dict):
        for k in HEALTH_KEYS:
            if isinstance(h.get(k), dict):
                h[k].pop(slug, None)
    ap = feats.get("autopark")
    if isinstance(ap, dict) and slug in (ap.get("exempt") or []):
        ap["exempt"] = [x for x in ap["exempt"] if x != slug]
    shoal.spec.features = feats


def _carry_files(src: Shoal, tgt: Shoal, p: Plan) -> None:
    """This host's files about the role: its wait, its mail cursor, its working context file, and its jobs' records."""
    import jobs
    import state as _state
    if p.wait:
        _write(_state.wait_path(tgt.sid, p.new), json.dumps(dict(p.wait, **({"slug": p.new} if "slug" in p.wait else {}))))
    # without a cursor only the last day counts as unread, and a role may stay parked for longer than that
    _write(os.path.join(state_dir(tgt.sid), f"mail-read-{p.new}"), iso(parse_ts(p.mark["at"]) - datetime.timedelta(hours=24)) + "\n")
    for m in p.jobs:
        jobs.bring_record(tgt.sid, p.new, m)
    ctx = _context_file(src.sid, p.slug)
    if os.path.exists(ctx) and not os.path.exists(_context_file(tgt.sid, p.new)):
        os.makedirs(contexts_dir(tgt.sid), exist_ok=True)
        shutil.copyfile(ctx, _context_file(tgt.sid, p.new))


def launch(tgt: Shoal, slugs: list[str], why: str) -> int:
    """`restart --only` for the roles that arrive live, as `unpark` runs it."""
    import park
    argv = park.unpark_argv(tgt.path, slugs) + park.relaunch_accounts(tgt.spec, slugs)
    return subprocess.run(argv + park.unpark_why(config.env("SLUG") or "user", "move", why)).returncode


# ---- the command -----------------------------------------------------------------------------------------------

def command(a, slugs: list[str], *extra: str) -> list[str]:
    """This move for `slugs`, as it is run again or on another host."""
    out = ["move-role", "--from", a.src, "--to", a.dst, "--only", ",".join(slugs)]
    for s in slugs:
        if a.names[s] != s:
            out += ["--as", f"{s}={a.names[s]}"]
    return out + (["--doc", a.doc] if getattr(a, "doc", "") else []) + (["--launch"] if a.launch else []) + list(extra)


def parse_names(a, slugs: list[str]) -> dict[str, str]:
    names = {s: s for s in slugs}
    for v in a.rename or []:
        old, sep, new = v.partition("=")
        if not sep:
            if len(slugs) != 1:
                raise Refused("--as NEWSLUG names one role; with several, pass --as ROLE=NEWSLUG for each")
            old, new = slugs[0], v
        if old not in names:
            raise Refused(f"--as {v}: {old} is not in --only")
        names[old] = new
    if len(set(names.values())) != len(names):
        raise Refused(f"two roles would get one name: {', '.join(f'{k}={v}' for k, v in names.items())}")
    return names


def plans(a, src: Shoal, tgt: Shoal, slugs: list[str]) -> list[Plan]:
    known = {s: str(e.get("other_role") or s) for s, e in moved_to(src, tgt.sid).items()
             if tgt.spec.role(str(e.get("other_role") or s)) is not None}
    for v in a.also or []:
        old, _, new = v.partition("=")
        known[old] = new or old
    names = {**known, **a.names}
    cmd = shlex.join(["shoal"] + command(a, slugs, "--yes"))
    return [plan_one(src, tgt, s, a.names[s], names, a.launch, cmd, getattr(a, "doc", "")) for s in slugs]


def show(a, ps: list[Plan], dry: bool) -> bool:
    """Print the plans; True when any is refused."""
    for p in ps:
        print(("[dry-run] " if dry else "") + (f"{p.slug}: renamed {p.new} in {a.src}" if a.src == a.dst else
                                               f"{p.slug}: {a.src} -> {a.dst}" + (f" as {p.new}" if p.new != p.slug else "")))
        for line in p.lines:
            print(line)
        for why in p.refused:
            print(f"  REFUSED   {why}")
    return any(p.refused for p in ps)


def on_host(a, host: str, slugs: list[str], dry: bool) -> int:
    """The same command on the host the roles live on, over its route: sessions, waits and job records are there."""
    import routes
    r = routes.route(host)
    if r is None:
        there = shlex.join(["shoal"] + command(a, slugs, "--dry-run" if dry else "--yes"))
        print(f"REFUSED: {', '.join(slugs)} run(s) on {host}, and this host has no route to it (`[hosts.{host}]` in the host "
              f"config). Run it there:\n  ssh {host} {there}")
        return 1
    also = [x for s, n in a.names.items() if s not in slugs for x in ("--also", f"{s}={n}")]
    argv = routes.ssh_argv(r) + [routes.remote_cmd(r, *command(a, slugs, *also, "--here", "--dry-run" if dry else "--yes"))]
    try:
        out = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=REMOTE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"FAILED: on {host}: {str(exc)[:160]}; run it again to finish")
        return 1
    for line in (out.stdout + out.stderr).splitlines():
        if line.strip():
            print(f"{host}: {line}")
    return out.returncode


def run(a) -> int:
    slugs = list(dict.fromkeys(s.strip() for s in a.only.split(",") if s.strip()))
    if not slugs:
        raise Refused("move-role needs --only ROLE[,ROLE]")
    a.names = parse_names(a, slugs)
    if a.src == a.dst and any(a.names[s] == s for s in slugs):
        raise Refused("a move within one shoal is a rename: pass --as NEWSLUG (ROLE=NEWSLUG for each of several roles)")
    if getattr(a, "doc", "") and len(slugs) != 1:
        raise Refused("--doc names one role's start doc: move one role with it")
    src = Shoal(a.src, a.dry_run)
    tgt = src if a.dst == a.src else Shoal(a.dst, a.dry_run)
    here, away = [], {}
    for s in slugs:
        role, spec = src.spec.role(s), src.spec
        if role is None:
            role, spec = next((r for r in tgt.spec.roles if marker(r).get("from") == a.src and marker(r).get("role") == s), None), tgt.spec
        if role is None or is_local(role, spec):
            here.append(s)
        else:
            away.setdefault(host_of(role, spec), []).append(s)
    if away and a.here:
        raise Refused(f"{', '.join(s for v in away.values() for s in v)}: not on this host ({config.server()})")
    ps = plans(a, src, tgt, here)
    bad = show(a, ps, a.dry_run)
    ask = not (a.dry_run or a.yes)
    if away and (a.dry_run or ask or here):  # with local roles too, nothing moves here unless the other host would move its own
        bad = any([on_host(a, h, v, True) for h, v in sorted(away.items())]) or bad
    if bad:
        print("nothing was moved")
        return 1
    if a.dry_run:
        return 0
    if not away and all(p.phase == "done" for p in ps):
        return 0
    if ask:
        if not sys.stdin.isatty():
            print("nothing was moved: pass --yes to move")
            return 1
        if input("Move? [y/N] ").strip().lower() not in ("y", "yes"):
            print("nothing was moved")
            return 1
    rc = move_here(a, here) if here else 0
    for h, v in sorted(away.items()):
        rc = on_host(a, h, v, False) or rc
    return rc


def move_here(a, slugs: list[str]) -> int:
    import retire_hooks as rh
    with contextlib.ExitStack() as stack:
        # the context restarter's, handoff's and retirement's lock, on both names of each role
        for sid, slug in sorted([(a.src, s) for s in slugs] + [(a.dst, a.names[s]) for s in slugs]):
            stack.enter_context(rh.lock(rh.Target(sid, slug, "", "", "")))
        src = Shoal(a.src, False)  # again under the locks, from the latest ledgers
        tgt = src if a.dst == a.src else Shoal(a.dst, False)
        ps = plans(a, src, tgt, slugs)
        if any(p.refused for p in ps):
            show(a, [p for p in ps if p.refused], False)
            print("nothing was moved: this changed since the plan")
            return 1
        for p in ps:
            if p.phase != "done":
                move_one(src, tgt, p)
    start = [p.new for p in ps if p.phase != "done" and p.launch and not tgt.spec.role(p.new).session]
    if start:
        step("launch", ",".join(start))
        rc = launch(tgt, start, f"moved from {a.src}")
        after = ShoalSpec.load(tgt.path)
        idle = [s for s in start if not (after.role(s) and after.role(s).session)]
        if idle:
            print(f"FAILED: {', '.join(idle)} moved to {a.dst}, but no session started (rc {rc}): run this again, or "
                  f"`shoal unpark --spec {tgt.path} --only {','.join(idle)}`")
            return 1
        if rc:
            print(f"WARN: {', '.join(start)} started in {a.dst}, not proved yet (rc {rc}): health watches from here")
    signed = [p for p in ps if p.grants]
    if signed:
        print(f"grants to sign in {a.dst}, if they should still hold: " + ", ".join(f"{p.new}: {len(p.grants)}" for p in signed)
              + " (the plan above has each command)")
    return 0


def cmd_move_role(a) -> int:
    from retire_hooks import Refused as Locked
    try:
        return run(a)
    except (Refused, Locked) as exc:
        print(f"REFUSED: {exc}")
    except (LedgerError, OSError, subprocess.SubprocessError) as exc:
        print(f"FAILED: {exc}\nrun the same command again: it goes on where this stopped")
    return 1


def add_parser(sub) -> None:
    import argparse
    p = sub.add_parser("move-role", help="move a role to another shoal, or rename it in its own (--to the same shoal, --as), with "
                       "its queue, claims, offers, asks and mail; the old name keeps its history")
    p.add_argument("--from", dest="src", required=True, metavar="SHOAL", help="the shoal the role is in now")
    p.add_argument("--to", dest="dst", required=True, metavar="SHOAL", help="the shoal it goes to")
    p.add_argument("--only", required=True, metavar="ROLE[,ROLE]", help="roles that move together keep their waits on each other")
    p.add_argument("--as", dest="rename", action="append", default=[], metavar="NEWSLUG",
                   help="its name there (ROLE=NEWSLUG with several roles); with --to the same shoal as --from, a rename")
    p.add_argument("--doc", default="", metavar="PATH", help="its start doc from now on (one role)")
    p.add_argument("--launch", action="store_true", help="start it there even if it is parked now (a live role is started anyway)")
    p.add_argument("--dry-run", action="store_true", help="print the whole plan: no write, no pull, no lock")
    p.add_argument("--yes", action="store_true", help="move without asking")
    p.add_argument("--here", action="store_true", help=argparse.SUPPRESS)  # set over a route: this is the roles' host
    p.add_argument("--also", action="append", default=[], help=argparse.SUPPRESS)  # OLD=NEW: moves too, on another host
    p.set_defaults(func=cmd_move_role)
