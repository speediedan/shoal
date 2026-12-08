#!/usr/bin/env python3
"""End a shoal in reviewed steps (docs/architecture.md, "Retiring a shoal").

    shoal retire --plan   --shoal ID [--out FILE]          draft the plan the operator edits (reads only)
    shoal retire --apply  PLAN [--step NAME] [--dry-run]   settle, move, archive, close: each can be run again
    shoal retire --verify --shoal ID [--fix]               prove nothing is left on any host; --fix cleans leftovers
    shoal unretire --shoal ID                              bring the spec back (its grants stay ended)

One plan file drives everything. Shoal drafts it with a proposed outcome per entry; the operator decides what each role,
board and bulk data entry becomes, and applying it is the approval. History is never deleted: the ledger and the spec stay
where they are, read only, with `RETIRED.md` beside them saying why, when, and where each role and item went.

Progress is `retirement.json` beside the spec, committed after every piece of work. Each piece also checks the world
before it acts, so a run killed anywhere, even between an action and its record, continues with the same command.

A retired shoal is over: `gate` answers every verb, timer and watcher for it with one line, and the ledger itself refuses
to grow (`Ledger.append`). Grants end with the `shoal-retired` event (`grants.ended_before`): ending authority needs no
signature, only giving it does, so a shoal brought back needs its grants signed again.
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import config  # noqa: E402
import retire_host  # noqa: E402
import sources  # noqa: E402
from ledger import SYSTEM_WRITER, Ledger, LedgerError, Lock, View, git, iso, item_key, sync_push  # noqa: E402
from retire_host import Refused  # noqa: E402

V = 1
KIND = "shoal-retire-plan"
STEPS = ("settle", "move", "archive", "close")
PLAIN_MAX_ROLES = 3  # one-step `shoal retire --spec` is for a test shoal this small
DISTILL_WAIT_MIN = 60
DISTILL_POLL_S = 20.0
PROGRESS_FILE = "retirement.json"
NOTE_FILE = "RETIRED.md"
END_MODES = ("freeze", "user-offline")  # modes that outlive the shoal in its ledger unless they are ended
DISTILL_TEXT = ("This shoal is retiring and your role ends with it ({outcome}). Please make one final checkpoint before "
                "your folder is archived: run `shoal doc-trim` on your start doc, bring the doc up to date so that someone "
                "new could pick the work up from it, archive or propose what is superseded (`shoal lifecycle checkpoint` "
                "lists it), commit it, and push any work you want kept. Take no new item. Then answer with `shoal msg --by "
                "{role} --to user --kind ack --re <this id>`: your session ends after that.")


# ---- a retired shoal is over: the one gate --------------------------------------------------

# verbs that write or launch: refused. Timers and watchers: skipped, exit 0, so a unit left behind never reads as failed
REFUSE = {"offer", "withdraw", "claim", "release", "done", "msg", "queue", "queue-order", "transfer", "dismiss", "fill", "next",
          "transition", "triage", "freeze", "offline", "grant", "revoke", "park", "unpark", "handoff", "set-fill",
          "remove-role", "add-role", "restart", "aux-init", "aux-launch", "upgrade", "install-systemd", "job", "watch-register"}
SKIP = {"health", "digest", "ledger-watch", "watch", "heartbeat"}


def retired_line(sid: str = "", spec_path: str = "") -> str:
    """roles.retired_text for a shoal named by id or spec path; '' for a live one, or one that cannot be read."""
    from roles import ShoalSpec, find_spec, retired_text
    try:
        path = find_spec(sid, spec_path)
        spec = ShoalSpec.load(path)
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return ""
    spec.sid = spec.sid or sid or os.path.basename(os.path.dirname(os.path.abspath(path)))
    return retired_text(spec)


def gate(a) -> int | None:
    """None to go on, else the exit code, after one line: the command names a retired shoal and would act in it."""
    cmd = "job" if getattr(a, "job_cmd", "") else getattr(a, "cmd", "")  # `job run` keeps its own command line in `cmd`
    if not isinstance(cmd, str) or cmd not in REFUSE | SKIP or (cmd == "digest" and not getattr(a, "refresh", False)) or \
            (cmd == "job" and getattr(a, "job_cmd", "") != "run") or (cmd == "offline" and getattr(a, "state", "") == "status"):
        return None
    path = getattr(a, "spec", "")
    path = path if isinstance(path, str) else ""
    for sid in [x.strip() for x in str(getattr(a, "sid", "") or "").split(",")]:
        line = retired_line(sid, path) if sid or path else ""
        if line:
            print(f"{cmd}: {'skipped' if cmd in SKIP else 'REFUSED'}: {line}")
            return 0 if cmd in SKIP else 1
    return None


# ---- hosts ----------------------------------------------------------------------------------

def call_host(host: str, sid: str, action: str, payload: dict | None = None, timeout: int = 1800) -> dict:
    """One retire_host action on one host: in process here, else over its route. Raises Refused with the host's reason."""
    import routes
    payload = payload or {}
    if host == config.server():
        try:
            return retire_host.run(sid, action, payload)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:  # a hook's, the ledger's or a harness's refusal
            raise Refused(str(exc)) from exc
    r = routes.route(host)
    if r is None:
        raise Refused(f"{host}: no [hosts.{host}] route in {config.config_path()}")
    cmd = routes.ssh_argv(r) + [routes.remote_cmd(r, "_retire-host", "--shoal", sid, "--action", action, "--payload",
                                                  json.dumps(payload))]
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"{host} did not answer ({exc.__class__.__name__}); run this again") from exc
    answer = None
    for line in p.stdout.splitlines():
        if line.startswith(retire_host.PREFIX):
            answer = json.loads(line[len(retire_host.PREFIX):])
        elif line.strip() and action != "survey":
            print(f"  {host}: {line}")
    if answer is None:
        tail = (p.stderr.strip() or p.stdout.strip()).splitlines()
        raise Refused(f"{host} did not answer ({tail[-1][:200] if tail else f'exit {p.returncode}'}): unreachable, or its "
                      f"shoal is too old for this and needs an upgrade")
    if answer.get("error"):
        raise Refused(f"{host}: {answer['error']}")
    return answer


def hosts_of(spec, view, plan: dict | None = None) -> tuple[list[str], list[str]]:
    """(required, optional) hosts. Required: this one, the shoal's home, every host a role runs or ran on. Optional: the
    other routed hosts, where a placed job may have run: read when they answer, and said when they do not."""
    import routes
    from roles import host_of
    known = set(routes.routes())
    need = {config.server(), spec.home or config.server()} | {host_of(r, spec) or config.server() for r in spec.roles}
    need |= {str(s.get("host")) for s in view.ledger.events() if s.get("type") == "state" and s.get("host") in known}
    for h in (plan or {}).get("hosts") or []:
        if h.get("required"):
            need.add(h["host"])
    return sorted(need - {""}), sorted(known - need)


def survey(spec, view, plan: dict | None = None, **payload) -> tuple[dict, dict, dict]:
    """({host: survey}, {required host: why it did not answer}, {optional host: why})."""
    named: dict = {}
    for w in (plan or {}).get("worktrees") or []:
        named.setdefault(w["host"], []).append(w["path"])
    payload["worktrees"] = named
    payload.setdefault("roles", sorted({r.slug for r in spec.roles} | {r["slug"] for r in (plan or {}).get("roles") or []}))
    if not payload.get("light"):  # who works in which folder, on every host this one reaches: a role's host may reach fewer
        import retire_hooks
        payload["owners"] = retire_hooks.live_roots()
    need, more = hosts_of(spec, view, plan)
    got, failed, skipped = {}, {}, {}
    for h in need + more:
        try:
            got[h] = call_host(h, spec.sid, "survey", payload, timeout=600)
        except Refused as exc:
            (failed if h in need else skipped)[h] = str(exc)
    return got, failed, skipped


# ---- the plan -------------------------------------------------------------------------------

def gib(n: int) -> str:
    v = float(n or 0)
    for unit in ("B", "KB", "MB"):
        if v < 1024:
            return f"{v:.0f} {unit}"
        v /= 1024
    return f"{v:.1f} GB"


def draft(sid: str, why: str = "") -> dict:
    """The plan document: what the shoal holds now, each entry with a proposed outcome. Reads only."""
    import ask_answers
    import grants
    from roles import host_of
    spec, _path, led = retire_host.load(sid)
    if spec.retired_utc:
        raise Refused(f"{sid} is already retired (since {spec.retired_utc}): `shoal retire --verify --shoal {sid}`")
    view = View(led, spec)
    got, failed, skipped = survey(spec, view)
    need, _more = hosts_of(spec, view)
    plan: dict = {"v": V, "kind": KIND, "shoal": sid, "drafted_utc": iso(), "drafted_on": config.server(), "why": why,
                  "distill_wait_min": DISTILL_WAIT_MIN,
                  "hosts": [{"host": h, "required": h in need, "answered": True} for h in got]
                  + [{"host": h, "required": h in need, "answered": False, "why": w} for h, w in {**failed, **skipped}.items()],
                  "roles": [], "items": [], "asks": [], "jobs": [], "grants": [], "units": [], "shared_units": [],
                  "worktrees": [], "data": [], "host_config": [], "boards": []}
    live = sources.live_specs(led.root)
    half = unfinished_moves(spec, live)
    for r in spec.roles:
        host = host_of(r, spec) or config.server()
        q = view.current_queue(r.slug) or {}
        hook = ((got.get(host) or {}).get("hooks") or {}).get(r.slug) or {"state": "unknown", "why": f"{host} did not answer"}
        keep = hook["state"] in ("none", "shared")
        plan["roles"].append({"slug": r.slug, "host": host, "outcome": "drop" if keep else "archive", "distill": False,
                              "folder": hook.get("folder", ""), "doc": r.doc, "parked": bool(r.parked),
                              "active": q.get("active") or "", "next": list(q.get("next") or []),
                              "hook": hook["state"], "note": hook["why"]})
        if r.slug in half:
            plan["roles"][-1].update(outcome=f"move:{half[r.slug]['to']}", note=half[r.slug]["text"])
        for c in view.active(r.slug):
            plan["items"].append({"item": item_key(c["item"]), "kind": "claim", "role": r.slug, "note": ""})
        for a, held in [(x, False) for x in q.get("asks") or []] + [(h.get("ask"), True) for h in q.get("asks_held") or []]:
            plan["asks"].append({"role": r.slug, "id": ask_answers.ask_id(a), "ask": ask_answers.first_line(a, 200), "held": held})
    for o in view.offers.values():
        if o["status"] == "open":
            plan["items"].append({"item": item_key(o["item"]), "kind": "offer", "role": o["to"], "note": ""})
    for g in grants.live_grants(view, spec):
        plan["grants"].append({"id": g["id"], "role": g.get("role"), "scope": g.get("scope", ""), "until": g.get("until") or ""})
    for h, s in got.items():
        plan["jobs"] += [{"host": h, "unit": u} for u in s["jobs"]]
        plan["units"] += [{"host": h, "unit": u} for u in s["units"]]
        plan["shared_units"] += [dict(u, host=h) for u in s["shared_units"]]
        plan["host_config"] += [dict(e, host=h) for e in s["host_config"]]
        for w in s["worktrees"]:
            w["note"] = (f"unpushed work: no hindrance if {w['role']} moves (it goes along); if it ends, push it first"
                         if w["unpushed"] and w["role"] else "")
        plan["worktrees"] += [dict(w, host=h, outcome="check" if w["kind"] != "pool" else "keep" if w["outputs"] else "remove") for w in s["worktrees"]]
        plan["data"] += [dict(d, host=h, outcome="compress" if d["kind"] == "logs" else "keep") for d in s["data"]]
    for src in spec.sources or []:
        plan["boards"].append({"board": sources.board_name(src), "source": src, "outcome": "keep",
                               "used_by": sources.board_users(src, live, but=sid)})
    return plan


def render(plan: dict) -> str:
    """The plan as a person reads it. The JSON file is what is edited and applied."""
    def table(head: list[str], rows: list[list]) -> list[str]:
        cell = lambda x: " ".join(str(x if x not in (None, "") else "-").split()).replace("|", "\\|")  # noqa: E731
        return ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)] + \
            ["| " + " | ".join(cell(x) for x in r) + " |" for r in rows] + [""]
    L = [f"# Retirement plan: {plan['shoal']}", "",
         f"Drafted {plan['drafted_utc']} on {plan['drafted_on']}. Why: {plan.get('why') or '(fill in `why` before applying)'}",
         "", "Edit the JSON file beside this one, then apply it. You decide each role's `outcome` (`move:<shoal>`, `archive`, "
         "`drop`: end it and leave its folder), its `distill` (one final checkpoint first), each board's (`keep`, `close`), "
         "bulk data's (`keep`, `delete`) and a worktree's (`check`, `remove`, `keep`).", "", "## Roles", ""]
    L += table(["role", "host", "outcome", "distill", "active", "queued", "note"],
               [[r["slug"], r["host"] + (" (parked)" if r.get("parked") else ""), r["outcome"], r["distill"], r["active"],
                 len(r["next"]), r["note"]] for r in plan["roles"]])
    for title, key, head, row in (
            ("Boards", "boards", ["board", "outcome", "other live shoals on it"],
             lambda b: [b["board"], b["outcome"], ", ".join(b["used_by"])]),
            ("Claims and open offers", "items", ["item", "kind", "role", "note"], lambda i: [i["item"], i["kind"], i["role"], i["note"]]),
            ("Asks", "asks", ["role", "ask", "held"], lambda a: [a["role"], a["ask"], a["held"]]),
            ("Running jobs", "jobs", ["host", "unit"], lambda j: [j["host"], j["unit"]]),
            ("Live grants (all end; sign again where a moved role needs one)", "grants", ["id", "role", "scope", "until"],
             lambda g: [g["id"], g["role"], g["scope"], g["until"] or "no end date"]),
            ("Data", "data", ["host", "path", "kind", "size", "outcome"],
             lambda d: [d["host"], d["path"], d["kind"], gib(d["bytes"]), d["outcome"]]),
            ("Worktrees", "worktrees", ["host", "path", "kind", "role", "holds", "outcome", "note"],
             lambda w: [w["host"], w["path"], w["kind"], w["role"], w["unpushed"] or w.get("outputs"), w["outcome"], w.get("note")]),
            ("Units and timers (removed)", "units", ["host", "unit"], lambda u: [u["host"], u["unit"]]),
            ("Shared units that name this shoal (yours to edit)", "shared_units", ["host", "unit", "file"],
             lambda u: [u["host"], u["unit"], u["file"]]),
            ("Host configuration that names its roles (yours to edit)", "host_config", ["host", "key", "value"],
             lambda e: [e["host"], e["key"], e["value"]])):
        L += [f"## {title}", ""] + (table(head, [row(x) for x in plan[key]]) if plan[key] else ["none", ""])
    for h in plan["hosts"]:
        if not h["answered"]:
            L.append(f"- {h['host']} did not answer{'' if h['required'] else ' (it runs no role here)'}: {h.get('why')}")
    return "\n".join(L).rstrip() + "\n"


def read_plan(path: str) -> dict:
    try:
        with open(path) as fh:
            plan = json.load(fh)
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read the plan {path}: {exc}") from exc
    if not isinstance(plan, dict) or plan.get("kind") != KIND or plan.get("v") != V:
        raise Refused(f"{path} is not a retirement plan (draft one with `shoal retire --plan --shoal ID --out FILE`)")
    retire_host.check_sid(plan.get("shoal") or "")
    bad = []
    for r in plan.get("roles") or []:
        o = str(r.get("outcome") or "")
        if o not in ("archive", "drop") and not (o.startswith("move:") and retire_host.SID_RE.match(o[5:])):
            bad.append(f"role {r.get('slug')}: outcome {o!r} (want move:<shoal>, archive or drop)")
        if not isinstance(r.get("distill", False), bool):
            bad.append(f"role {r.get('slug')}: distill {r.get('distill')!r} (want true or false)")
        if r.get("distill") and o.startswith("move:"):
            bad.append(f"role {r.get('slug')}: distill is for a role that ends, not one that moves")
    for b in plan.get("boards") or []:
        if b.get("outcome") not in ("keep", "close"):
            bad.append(f"board {b.get('board')}: outcome {b.get('outcome')!r} (want keep or close)")
        elif b["outcome"] == "close" and (b.get("source") or {}).get("kind") != "github-project":
            bad.append(f"board {b.get('board')}: only a GitHub project can be closed")
    for d in plan.get("data") or []:
        want = {"bulk": ("keep", "delete"), "logs": ("keep", "compress")}.get(d.get("kind"), ("keep",))
        if d.get("outcome") not in want:
            bad.append(f"data {d.get('path')}: outcome {d.get('outcome')!r} ({d.get('kind')} takes {' or '.join(want)})")
    for w in plan.get("worktrees") or []:
        want = ("remove", "keep") if w.get("kind") == "pool" else ("check", "keep")
        if w.get("outcome") not in want:
            bad.append(f"worktree {w.get('path')}: outcome {w.get('outcome')!r} (want {' or '.join(want)})")
    if bad:
        raise Refused("the plan needs editing:\n  " + "\n  ".join(bad))
    return plan


# ---- progress -------------------------------------------------------------------------------

def point(_name: str) -> None:
    """Nothing: the place between an action and its record, where the tests kill a run."""


class Run:
    """One retirement in progress: the plan, what is done, and the files beside the spec."""

    def __init__(self, sid: str, plan: dict | None = None, dry_run: bool = False):
        self.sid, self.dry_run = sid, dry_run
        self.load()
        self.path = os.path.join(self.led.dir, PROGRESS_FILE)
        try:
            with open(self.path) as fh:
                self.state = json.load(fh)
        except FileNotFoundError:
            self.state = {"v": V, "shoal": sid, "started_utc": iso(), "done": {}}
        except ValueError as exc:
            raise Refused(f"{self.path} is not readable: {exc}") from exc
        old = self.state.get("plan")
        if plan is not None and old:
            now = {r["slug"]: r["outcome"] for r in plan["roles"]}
            for r in old["roles"]:
                rec = self.done("role:" + r["slug"])
                if rec and now.get(r["slug"]) != rec["outcome"]:
                    raise Refused(f"{r['slug']} is already done as {rec['outcome']}: the plan may not change that now")
        self.state["plan"] = self.plan = plan if plan is not None else old

    def load(self) -> None:
        self.spec, self.spec_path, self.led = retire_host.load(self.sid)
        self.view = View(self.led, self.spec)

    def done(self, key: str) -> dict | None:
        return self.state["done"].get(key)

    def mark(self, key: str, **detail) -> None:
        point(key)
        if self.dry_run:
            return
        self.state["done"][key] = dict(detail, at=iso())
        self.save(f"retirement: {key}")

    def save(self, note: str, *extra: str) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, self.path)
        commit(self.led, [self.path, *extra], f"{self.sid}: {note}")


def commit(led: Ledger, paths: list[str], note: str) -> None:
    """Commit these files (written, or gone) in the ledger clone, and push."""
    rels = [os.path.relpath(p, led.root) for p in paths]
    with Lock(led.root):
        git(led.root, "add", "-A", "--", *rels)
        git(led.root, "commit", "--quiet", "-m", note[:72], "--", *rels, check=False)  # nothing changed: nothing to do
    if led.sync:
        sync_push(led.root)


# ---- settle ---------------------------------------------------------------------------------

def moving(role: dict) -> str:
    return role["outcome"][5:] if role["outcome"].startswith("move:") else ""


def board_blockers(run: Run) -> list[str]:
    out = []
    live = sources.live_specs(run.led.root)
    for b in run.plan["boards"]:
        if b["outcome"] == "close" and not run.done("close:board:" + b["board"]):
            users = sources.board_users(b["source"], live, but=run.sid)
            if users:
                out.append(f"board {b['board']} cannot close: {', '.join(users)} still draws on it (set its outcome to keep)")
    return out


def unfinished_moves(spec, live: list) -> dict[str, dict]:
    """{slug here: {to, text}} of the roles an interrupted `shoal move-role` left between this shoal and another. Only
    finishing the move says which shoal such a role belongs to, so nothing here may end or archive it."""
    import park
    rows = [(r, spec.sid) for r in spec.roles] + [(r, s.sid) for s in live if s.sid != spec.sid for r in s.roles]
    out = {}
    for r, where in rows:
        m = (r.parked or {}).get("moving") or {}
        if park.under_move(r) and (where == spec.sid or m.get("from") == spec.sid):
            out.setdefault(str(m.get("role")) if m.get("from") == spec.sid else r.slug, {"to": m.get("to"), "text": park.under_move(r)})
    return out


def moved_as(run: Run, slug: str, to: str) -> str:
    """The name the role has in the shoal it moved to."""
    return next((str(e.get("other_role") or slug) for e in reversed(run.view.moves)
                 if e.get("role") == slug and e.get("to_shoal") == to), slug)


def job_wait_lines(got: dict) -> list[str]:
    return list(dict.fromkeys(retire_host.wait_text(w) for s in got.values() for w in s["waits"]))


def blockers(run: Run) -> list[str]:
    """Everything that keeps the shoal from moving on, for the roles that are not done yet."""
    plan, spec, view = run.plan, run.spec, run.view
    out: list[str] = []
    if not str(plan.get("why") or "").strip():
        out.append("the plan says no `why`: it is the first line of RETIRED.md")
    planned = {r["slug"]: r for r in plan["roles"]}
    for r in spec.roles:
        if r.slug not in planned:
            out.append(f"role {r.slug} is not in the plan: draft a new one")
    known = [b.get("source") or {} for b in plan["boards"]]
    out += [f"board {sources.board_name(s)} is not in the plan: draft a new one" for s in spec.sources or [] if s not in known]
    got, failed, skipped = survey(spec, view, plan)
    out += [f"host {h} was not checked: {w}" for h, w in failed.items()]
    for h, w in skipped.items():
        print(f"note: {h} runs no role here and was not checked: {w}")
    for h, s in got.items():
        out += [f"a job runs on {h}: {u} (wait for it, or `systemctl --user stop {u}` there)" for u in s["jobs"]]
    live = {s.sid: s for s in sources.live_specs(run.led.root)}
    left = [r for r in plan["roles"] if not run.done("role:" + r["slug"])]
    half = unfinished_moves(spec, list(live.values()))
    out += [h["text"] for slug, h in half.items() if slug not in planned]
    for p in left:
        slug, role, to = p["slug"], spec.role(p["slug"]), moving(p)
        if slug in half:
            if to == half[slug]["to"]:
                print(f"note: {half[slug]['text']} (the move step runs it)")
            else:
                out.append(f"{half[slug]['text']}; then draft a new plan")
            continue
        if role is None:
            if not (to and to in live and live[to].role(moved_as(run, slug, to))):  # moved by a run that died before its record
                out.append(f"role {slug} is in the plan but not in the shoal: draft a new one")
            continue
        if (role.parked or {}).get("ended"):
            continue
        q = view.current_queue(slug) or {}
        if not view.is_idle(slug) and not (to and role.parked):  # a parked role works on nothing: its item moves with it
            held = q.get("active") or ", ".join(item_key(c["item"]) for c in view.active(slug))
            out.append(f"{slug} has an active item: {held} (finish it, or hand it over)")
        if to:
            if to == run.sid or to not in live:
                out.append(f"{slug} moves to {to}, which is not another live shoal")
            elif live[to].role(slug):
                out.append(f"{slug} moves to {to}, which already has a role {slug}")
            continue
        for a in open_asks(q):
            out.append(f"{slug} has an open ask: {a}")
        from roles import host_of
        hook = ((got.get(host_of(role, spec) or config.server()) or {}).get("hooks") or {}).get(slug)
        if p["outcome"] == "archive" and hook and hook["state"] != "trusted":
            out.append(f"{slug} cannot be archived: {hook['why']}" + {
                "untrusted": "", "unread": " (run this again once it answers, or set its outcome to drop: its folder stays)"}.get(
                    hook["state"], " (set its outcome to drop: its folder stays)"))
        if p.get("distill") and not role.session:
            out.append(f"{slug} is asked to distill but has no session: unpark it, or set distill to false")
    kept = {(w["host"], w["path"]) for w in plan["worktrees"] if w["outcome"] == "keep"}
    for h, s in got.items():
        for w in s["worktrees"]:
            who = planned.get(w["role"])
            if not w["unpushed"] or (h, w["path"]) in kept:
                continue
            if who and moving(who):
                print(f"note: worktree {w['path']} on {h} holds unpushed work of {w['role']}, which takes it along: {w['unpushed']}")
                continue
            out.append(f"worktree {w['path']} on {h}{' (' + w['role'] + ')' if w['role'] else ''} holds unpushed work: "
                       f"{w['unpushed']} (push it, or set its outcome to keep)")
    return out + board_blockers(run)


def open_asks(q: dict) -> list[str]:
    import ask_answers
    return [ask_answers.first_line(a, 120) for a in q.get("asks") or []] + \
        [ask_answers.first_line(h.get("ask"), 120) + f" ({ask_answers.held_label(h)})" for h in q.get("asks_held") or []]


def step_settle(run: Run) -> bool:
    why = blockers(run)
    if why:
        print(f"settle: {len(why)} thing(s) to settle first:")
        for w in why:
            print(f"  - {w}")
        return False
    print("settle: nothing runs, nothing is active, no ended role has an open ask, every worktree is pushed")
    if not run.done("settle"):
        run.mark("settle")
    return True


# ---- move -----------------------------------------------------------------------------------

def move_role(src: str, to: str, slugs: list[str], dry_run: bool = False) -> int:
    """`shoal move-role` as its own command. It reaches the roles' host itself, finishes an interrupted move, and exits 0
    for a role that has moved already, so it is simply run until its success is recorded."""
    return subprocess.run([sys.executable, os.path.join(HERE, "cli.py"), "move-role", "--from", src, "--to", to, "--only",
                           ",".join(slugs), "--dry-run" if dry_run else "--yes"], timeout=3600).returncode


def step_move(run: Run) -> bool:
    todo = [r for r in run.plan["roles"] if moving(r) and not run.done("role:" + r["slug"])]
    if not todo:
        print("move: no role left to move")
        return True
    for to in dict.fromkeys(moving(r) for r in todo):  # together, so that they keep their waits on each other
        slugs = [r["slug"] for r in todo if moving(r) == to]
        print(("[dry-run] " if run.dry_run else "move: ") + f"shoal move-role --from {run.sid} --to {to} --only {','.join(slugs)}", flush=True)
        try:
            rc = move_role(run.sid, to, slugs, run.dry_run)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused(f"move-role {','.join(slugs)}: {exc}") from exc
        if run.dry_run:
            continue
        if rc:
            print(f"move: {', '.join(slugs)} did not move to {to} (exit {rc}); fix what it named and run this again")
            return False
        run.load()
        there = next((s for s in sources.live_specs(run.led.root) if s.sid == to), None)
        for slug in slugs:
            new = moved_as(run, slug, to)
            if run.spec.role(slug) is not None or there is None or there.role(new) is None:
                raise Refused(f"{slug} is not in {to} alone after the move: run `shoal move-role` by hand and read what it says")
            run.mark("role:" + slug, outcome=f"move:{to}", new=new)
            print(f"move: {slug} is in {to}" + (f" as {new}" if new != slug else ""))
    return True


# ---- archive --------------------------------------------------------------------------------

def distill(run: Run, r: dict) -> bool:
    """Ask the role for its final checkpoint once, and wait for its answer up to the plan's limit."""
    slug = r["slug"]
    if run.done("distill:" + slug):
        return True
    asked = next((m for m in run.view.msgs if m.get("retire_distill") and m.get("to") == slug
                  and m["ts"] >= run.state["started_utc"]), None)
    if asked is None:
        text = DISTILL_TEXT.format(role=slug, outcome=r["outcome"])
        asked = run.led.append("user", "msg", to=slug, kind="request", ack=True, wake=True, text=text, retire_distill=True)
        print(f"archive: asked {slug} for its final checkpoint [{asked['id']}]")
    limit = float(run.plan.get("distill_wait_min") or DISTILL_WAIT_MIN)
    deadline = time.time() + limit * 60
    while True:
        run.load()
        if run.view.acknowledged(asked):
            print(f"archive: {slug} made its final checkpoint")
            run.mark("distill:" + slug, request=asked["id"])
            return True
        if time.time() >= deadline:
            print(f"archive: {slug} did not answer its final-checkpoint request [{asked['id']}] within {limit:g} min: run this "
                  f"again to wait longer, or set its distill to false")
            return False
        time.sleep(DISTILL_POLL_S)


def step_archive(run: Run) -> bool:
    import retire_hooks
    ok = True
    for r in [r for r in run.plan["roles"] if not moving(r) and not run.done("role:" + r["slug"])]:
        slug = r["slug"]
        if run.dry_run:
            print(f"[dry-run] {r['host']}: " + ("ask for a final checkpoint, " if r.get("distill") else "")
                  + f"end {slug}'s session and watcher, give its claims and offers back"
                  + (f", run the archive hook on {r['folder']}" if r["outcome"] == "archive" else ", leave its folder"))
            continue
        ended = (run.spec.role(slug).parked or {}).get("ended") if run.spec.role(slug) else ""
        if r.get("distill") and not ended and not distill(run, r):
            ok = False
            continue
        try:
            given = {"owners": retire_hooks.live_roots(refresh=True)} if r["outcome"] == "archive" else {}
            got = call_host(r["host"], run.sid, "end-role", {"role": slug, "outcome": r["outcome"],
                                                             "why": f"{run.sid} retired: {run.plan['why']}"[:300], **given})
        except (Refused, RuntimeError) as exc:  # the ledger's: who works where is read from a fresh clone
            print(f"archive: {slug}: {exc}")
            ok = False
            continue
        run.load()
        run.mark("role:" + slug, outcome=r["outcome"], released=got.get("released") or [], withdrawn=got.get("withdrawn") or [])
        print(f"archive: {slug}: {got['state']} ({r['outcome']})")
    if ok:
        print("archive: every ended role is done")
    return ok


# ---- close ----------------------------------------------------------------------------------

def to_confirm(run: Run) -> tuple[list[dict], list[dict]]:
    """(data entries to delete, boards to close) the plan marks that are not done."""
    return ([d for d in run.plan["data"] if d["outcome"] == "delete" and not run.done(f"close:delete:{d['host']}:{d['path']}")],
            [b for b in run.plan["boards"] if b["outcome"] == "close" and not run.done("close:board:" + b["board"])])


def output_trees(run: Run) -> list[dict]:
    """Pool worktrees the plan removes together with the output a run left in them, on the hosts not closed yet."""
    return [w for w in run.plan["worktrees"] if w["kind"] == "pool" and w["outcome"] == "remove" and w.get("outputs")
            and not run.done("close:host:" + w["host"])]


def unconfirmed(run: Run, a) -> list[str]:
    data, boards = to_confirm(run)
    out = []
    if not a.yes_delete:
        out += [f"delete worktree {w['path']} on {w['host']} with {w['outputs']}: needs --yes-delete" for w in output_trees(run)]
    if data and not a.yes_delete:
        out += [f"delete {d['path']} on {d['host']} ({gib(d['bytes'])}): needs --yes-delete" for d in data]
    if boards and not a.yes_close_board:
        out += [f"close {b['board']}: needs --yes-close-board" for b in boards]
    return out


def final_report(run: Run) -> str:
    """The shoal's last report, over its whole life; what was written, or why it was not (never a reason to stop)."""
    starts = [g.get("started_utc") for g in run.spec.generations if g.get("started_utc")]
    first = min(starts) if starts else (run.led.events() or [{}])[0].get("ts", "")
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "cli.py"), "report", "--spec", run.spec_path, "--no-pull"]
                           + (["--since", first] if first else ["--hours", "168"]), capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"not written: {exc}"
    lines = (r.stdout + r.stderr).strip().splitlines()
    return (lines[-1] if lines else "written") if r.returncode == 0 else f"not written: {lines[-1][:300] if lines else r.returncode}"


def record_end(spec, why: str, led: Ledger | None = None, **detail) -> dict | None:
    """The `shoal-retired` event, once per retirement: the ledger's last word, and the end of every grant before it."""
    import copy
    import grants
    led = led or Ledger(spec.sid, root=spec.ledger_dir)
    if not led.exists():
        return None
    view = View(led, spec)
    last = view.retirements[-1] if view.retirements else None
    if last and last["event"] == "shoal-retired" and last["ts"] >= spec.retired_utc:
        return last
    before = copy.copy(spec)
    before.retired_utc = ""
    ended = [g["id"] for g in grants.live_grants(view, before)]
    return led.append(SYSTEM_WRITER, "system", _retiring=True, event="shoal-retired", retired_utc=spec.retired_utc,
                      note=why or None, grants_ended=ended or None, **detail)


def settle_ledger(led: Ledger, view: View, retiring: bool = False) -> list[str]:
    """End what would stay open for ever: offers nobody can take, and the modes the ledger still carries."""
    out = []
    for key, offers in view.by_item.items():
        for to in sorted({o["to"] for o in offers if o["status"] == "open"}):
            led.append(SYSTEM_WRITER, "withdraw", item=key, to=to, reason="the shoal is retiring", _retiring=retiring)
            out.append(f"withdrew {key} (offered to {to})")
    for mode in END_MODES:
        if (view.modes.get(mode) or {}).get("state") == "on":
            led.append(SYSTEM_WRITER, "system", mode=mode, state="off", note="the shoal is retiring", _retiring=retiring)
            out.append(f"ended the {mode} mode")
    return out


def retire_spec(run: Run) -> None:
    from cli import persist_spec
    spec = run.spec
    if not spec.retired_utc:
        spec.close_generation()
        spec.retired_utc = iso()
        persist_spec(spec, run.spec_path, note="retired")


def step_close(run: Run, a) -> bool:
    plan, did = run.plan, run.done
    undone = [r["slug"] for r in plan["roles"] if not did("role:" + r["slug"])]
    if undone and not run.dry_run:
        raise Refused(f"close: {', '.join(undone)} is neither moved nor ended yet")
    need, more = hosts_of(run.spec, run.view, plan)
    # a host that runs no role is needed too once the plan found something of this shoal's there
    need = set(need) | {x["host"] for k in ("units", "jobs", "worktrees", "data") for x in plan[k]}
    hosts = sorted((need | set(more)) - {config.server()}) + [config.server()]
    data, boards = to_confirm(run)
    if run.dry_run:
        print(f"[dry-run] end {len(plan['grants'])} grant(s), write the final report, mark the spec retired and its ledger read only")
        for h in hosts:
            print(f"[dry-run] {h}: remove units, end watchers, remove scratch state and pool worktrees")
        for w in output_trees(run):
            print(f"[dry-run] DELETE worktree {w['path']} on {w['host']} with {w['outputs']}")
        for d in data:
            print(f"[dry-run] DELETE {d['path']} on {d['host']} ({gib(d['bytes'])})")
        for b in boards:
            print(f"[dry-run] CLOSE BOARD {b['board']}")
        print(f"[dry-run] write {NOTE_FILE} beside the spec")
        return True
    live = sources.live_specs(run.led.root)
    refuse = unconfirmed(run, a) + board_blockers(run) + [h["text"] for h in unfinished_moves(run.spec, live).values()]
    if any(not did("close:host:" + h) for h in hosts):
        refuse += job_wait_lines(survey(run.spec, run.view, plan, light=True)[0])
    if refuse:
        print("close: not started:\n  - " + "\n  - ".join(refuse))
        return False
    if not did("close:ledger"):
        for line in settle_ledger(run.led, run.view, retiring=bool(run.spec.retired_utc)):
            print(f"close: {line}")
        run.mark("close:ledger")
    if not did("close:report"):
        run.mark("close:report", report=final_report(run))
        print(f"close: final report: {did('close:report')['report']}")
    if not did("close:retired"):
        retire_spec(run)
        point("close:retired-spec")
        ev = record_end(run.spec, plan["why"], run.led, outcomes={r["slug"]: r["outcome"] for r in plan["roles"]}) or {}
        run.mark("close:retired", retired_utc=run.spec.retired_utc, event=ev.get("id"), grants_ended=ev.get("grants_ended") or [])
        print(f"close: {run.sid} is retired: {len(ev.get('grants_ended') or [])} grant(s) ended, its ledger is read only")
    logs = {d["host"] for d in plan["data"] if d["kind"] == "logs" and d["outcome"] == "compress"}
    for h in hosts:
        if did("close:host:" + h):
            continue
        marked = [w for w in output_trees(run) if w["host"] == h]
        for w in marked:
            print(f"close: DELETE worktree {w['path']} on {h} with {w['outputs']}")
        try:
            got = call_host(h, run.sid, "close", {"compress_logs": h in logs, "delete_worktrees": [w["path"] for w in marked],
                                                  "keep_worktrees":
                                                  [w["path"] for w in plan["worktrees"] if w["host"] == h and w["outcome"] == "keep"]})
        except Refused as exc:
            if h in need:
                raise
            print(f"close: note: {h} runs no role here and was not checked: {exc}")
            continue
        run.mark("close:host:" + h, **got)
        print(f"close: {h}: {len(got['units'])} unit file(s) removed, {len(got['processes'])} process(es) ended, "
              f"{got['tmp']['removed']} scratch entries removed, {len(got['worktrees'])} worktree(s) removed, {got['logs']} log(s) "
              f"compressed")
    for d in data:
        print(f"close: DELETE {d['path']} on {d['host']} ({gib(d['bytes'])})")
        got = call_host(d["host"], run.sid, "delete", {"paths": [d["path"]]})
        run.mark(f"close:delete:{d['host']}:{d['path']}", bytes=d["bytes"] or got["deleted"][0]["bytes"])
    for b in boards:
        print(f"close: CLOSE BOARD {b['board']}")
        try:
            sources.close_board(b["source"]["owner"], b["source"]["number"])
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            raise Refused(str(exc)) from exc
        run.mark("close:board:" + b["board"])
    if not run.state.get("closed_utc"):
        run.state["closed_utc"] = iso()
        note = os.path.join(run.led.dir, NOTE_FILE)
        with open(note, "w") as fh:
            fh.write(retired_note(run))
        point("close:note")
        run.save("retirement: closed", note)
    print(f"close: done. {os.path.join(run.led.dir, NOTE_FILE)} says where everything went; check it with `shoal retire "
          f"--verify --shoal {run.sid}`")
    return True


def retired_note(run: Run) -> str:
    """RETIRED.md: why, when, where each role and item went, what was kept and what was deleted."""
    plan, spec = run.plan, run.spec
    ev = run.done("close:retired") or {}
    L = [f"# {run.sid}: retired", "", f"**Why:** {plan['why']}", "", f"**When:** {spec.retired_utc}", "",
         "This shoal is over. Its spec and ledger stay here, read only, and old ids and links keep working: `shoal show "
         f"--shoal {run.sid}`. `shoal unretire --shoal {run.sid}` brings the spec back, without its grants.", "", "## Roles", ""]
    for r in plan["roles"]:
        to = moving(r)
        new = (run.done("role:" + r["slug"]) or {}).get("new") or r["slug"]
        L.append(f"- **{r['slug']}** " + (f"moved to `{to}`" + (f" as {new}" if new != r["slug"] else "") if to else f"ended; its folder went to its repository's archive (it was "
                 f"`{r['folder']}` on {r['host']})" if r["outcome"] == "archive" else
                 f"ended; its folder stays at `{r['folder'] or 'none'}` on {r['host']}")
                 + (f". {r['note']}" if r.get("note") and not to else ""))
    L += ["", "## Items", ""]
    went = {r["slug"]: r for r in plan["roles"]}
    notes = {(i["item"], i["role"]): i.get("note") for i in plan["items"]}
    rows = {(i["item"], i["role"]): i["kind"] for i in plan["items"]}
    for slug in went:
        rec = run.done("role:" + slug) or {}
        rows.update({(x, slug): "claim" for x in rec.get("released") or []})
        rows.update({(x, slug): "offer" for x in rec.get("withdrawn") or [] if (x, slug) not in rows})
    for (item, role), kind in sorted(rows.items()):
        to = moving(went[role]) if role in went else ""
        L.append(f"- {item} ({kind}, {role}): " + (f"went with the role to `{to}`" if to else "given back to its board")
                 + (f". {notes.get((item, role))}" if notes.get((item, role)) else ""))
    L += ["none"] if not rows else []
    L += ["", "## Boards", ""] + ([f"- {b['board']}: {'closed' if b['outcome'] == 'close' else 'left open'}"
                                   for b in plan["boards"]] or ["none"])
    L += ["", "## Grants", "", f"{len(ev.get('grants_ended') or [])} live grant(s) ended with the shoal"
          + (": " + ", ".join(ev["grants_ended"]) if ev.get("grants_ended") else "") + ".", "", "## Data", ""]
    for d in plan["data"]:
        gone = run.done(f"close:delete:{d['host']}:{d['path']}")
        L.append(f"- {'DELETED' if gone else 'kept'}: `{d['path']}` on {d['host']} ({d['kind']}, {gib(d['bytes'])}"
                 + (", job logs compressed" if d["outcome"] == "compress" else "") + ")")
    for key, rec in run.state["done"].items():
        if key.startswith("close:host:"):
            L += [f"- kept: `{p}` on {rec['host']} (found in the scratch directory)" for p in rec["tmp"]["kept"]]
            L += [f"- {n} (on {rec['host']})" for n in rec.get("notes") or []]
            L += [f"- removed worktree `{p}` on {rec['host']}" for p in rec["worktrees"]]
    L += ["- kept: every session transcript", "", "## Final report", "", str((run.done("close:report") or {}).get("report") or "none")]
    return "\n".join(L) + "\n"


# ---- verify ---------------------------------------------------------------------------------

def epoch(ts: str) -> float:
    return datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()


def spec_issues(spec, view, led) -> list[str]:
    """What the spec and the ledger of a retired shoal still leave open."""
    out = [f"the spec still names {r.get('slug')}'s session {str(r['session'])[:12]}" for r in spec.base.get("roles") or []
           if r.get("session")]
    out += [f"generation {g.get('gen')} has no end time" for g in spec.generations if not g.get("ended_utc")]
    out += [f"the {m} mode is still on in its ledger" for m in END_MODES if (view.modes.get(m) or {}).get("state") == "on"]
    if led.exists() and not (view.retirements and view.retirements[-1]["event"] == "shoal-retired"):
        out.append("its ledger has no shoal-retired event")
    if not os.path.exists(os.path.join(led.dir, NOTE_FILE)):
        out.append(f"there is no {NOTE_FILE} beside the spec")
    return out


def fix_spec(spec, path: str, led: Ledger, view: View) -> None:
    """Settle the spec and ledger of a shoal retired before this module: no data, no history changed."""
    from cli import persist_spec
    raw = spec.base.get("roles") or []
    named = [(str(r.get("slug")), str(r.get("session"))) for r in raw if r.get("session")]
    for r in spec.roles:
        if r.session:
            r.parked = dict(r.parked or {}, at=spec.retired_utc, by="retire", until="", session=r.session,
                            note=(r.parked or {}).get("note") or "the shoal retired", ended="drop")
            r.session = ""
    for g in spec.generations:
        g["ended_utc"] = g.get("ended_utc") or spec.retired_utc
    if named or spec.to_dict()["generations"] != (spec.base.get("generations") or []):
        persist_spec(spec, path, note="retirement leftovers")
    for mode in END_MODES:
        if (view.modes.get(mode) or {}).get("state") == "on":
            led.append(SYSTEM_WRITER, "system", mode=mode, state="off", note="the shoal is retired", _retiring=True)
    if led.exists() and not (view.retirements and view.retirements[-1]["event"] == "shoal-retired"):
        record_end(spec, "", led)
    note = os.path.join(led.dir, NOTE_FILE)
    if not os.path.exists(note):
        with open(note, "w") as fh:
            fh.write(f"# {spec.sid}: retired\n\n**When:** {spec.retired_utc}\n\nRetired before `shoal retire --plan` existed, so "
                     f"why and where each role went is not recorded here. Its spec and ledger stay here, read only.\n\n## Roles\n\n"
                     + "".join(f"- **{r.get('slug')}** (start doc `{r.get('doc') or 'none'}`"
                               + (f", last session {r.get('session')}" if r.get("session") else "") + ")\n" for r in raw))
        commit(led, [note], f"{spec.sid}: {NOTE_FILE}")


def cmd_verify(sid: str, fix: bool = False) -> int:
    import retire_hooks
    spec, path, led = retire_host.load(sid)
    if not spec.retired_utc:
        print(f"{sid} is not retired: `shoal retire --plan --shoal {sid}` starts it")
        return 1
    run = Run(sid)
    plan, view = run.plan or {}, run.view
    since = epoch(run.state.get("closed_utc") or spec.retired_utc)
    if plan and not run.state.get("closed_utc"):
        print(f"{sid}: its retirement stopped in the close step: run `shoal retire --apply PLAN` again to finish it")
        return 1
    failures: dict[str, str] = {}
    if fix:
        fix_spec(spec, path, led, view)
        need, more = hosts_of(spec, view, plan)
        for h in need + more:
            try:
                got = call_host(h, sid, "close", {"keep_worktrees": [w["path"] for w in plan.get("worktrees") or []
                                                                     if w["host"] == h and w["outcome"] == "keep"]})
            except Refused as exc:
                if h in need:
                    failures[h] = str(exc)
                continue
            for what, n in (("unit file(s)", len(got["units"])), ("process(es)", len(got["processes"])),
                            ("session(s)", len(got["sessions"])), ("worktree(s)", len(got["worktrees"])),
                            ("scratch entries", got["tmp"]["removed"])):
                if n:
                    print(f"fixed: {h}: {n} {what}")
            for p in got["tmp"]["kept"]:
                print(f"fixed: {h}: kept {p} (not shoal's own file)")
        run = Run(sid)
        spec, view, led = run.spec, run.view, run.led
    issues, notes, kept = spec_issues(spec, view, led), [], []
    issues += retire_hooks.warning_lines(led)
    issues += [h["text"] for h in unfinished_moves(spec, sources.live_specs(led.root)).values()]
    got, failed, skipped = survey(spec, view, plan, since=since)
    issues += [f"{h} was not checked: {w}" for h, w in failed.items()]
    notes += [f"{h} runs no role here and was not checked: {w}" for h, w in skipped.items()]
    keep_wt = {(w["host"], w["path"]) for w in plan.get("worktrees") or [] if w["outcome"] == "keep"}
    for h, s in got.items():
        issues += [x for x in job_wait_lines({h: s}) if x not in issues]
        issues += [f"{h}: unit {u}" for u in sorted(set(s["units"]) | set(s["loaded"]))]
        issues += [f"{h}: running job {u}" for u in s["jobs"]]
        issues += [f"{h}: process {p['pid']} `shoal {p['command']}`{' for ' + p['role'] if p['role'] else ''}" for p in s["processes"]]
        issues += [f"{h}: {x['role']}'s session {x['session'][:12]} is running" for x in s["sessions"]]
        issues += [f"{h}: scratch state with {len(s['tmp'])} entries: {', '.join(s['tmp'][:4])}"] if s["tmp"] else []
        issues += [f"{h}: {p} was written after the shoal ended" for p in s["rewritten"][:10]]
        for w in s["worktrees"]:
            (kept if (h, w["path"]) in keep_wt or w["kind"] != "pool" or w["unpushed"] or w["outputs"] else issues).append(
                f"{h}: worktree {w['path']}" + (f" ({w['unpushed'] or w.get('outputs')})" if w["unpushed"] or w.get("outputs") else ""))
        notes += [f"{h}: {u['unit']} still names this shoal and skips it: take it out of {u['file']}" for u in s["shared_units"]]
        notes += [f"{h}: {e['file']} names {e['value']} in {e['key']}" for e in s["host_config"]] + [f"{h}: {n}" for n in s["notes"]]
        kept += [f"{h}: {d['path']} ({d['kind']}, {gib(d['bytes'])})" for d in s["data"]]
    end = view.retirements[-1]["ts"] if view.retirements else ""
    late = {e["by"] for e in led.events() if end and e["ts"] > end and e.get("by") != SYSTEM_WRITER}
    if late:
        notes.append(f"{', '.join(sorted(late))} wrote to the ledger after it ended (from a clone that had not pulled yet)")
    docs = [r for r in spec.roles if r.doc and os.path.exists(r.doc) and (r.parked or {}).get("ended") != "archive"]
    notes += [f"{r.slug}'s start doc is still at {r.doc} (move it with `shoal archive` if nothing needs it there)" for r in docs]
    issues += [f"{h} could not be cleaned: {w}" for h, w in failures.items() if h not in failed]
    print(f"{sid}: retired {spec.retired_utc}")
    for title, rows in (("LEFT", issues), ("kept", [f"{led.dir} (spec, {len(led.events())} ledger events)"] + kept), ("note", notes)):
        for x in rows:
            print(f"  {title}: {x}")
    if issues:
        print(f"{sid}: NOT CLEAN: {len(issues)} left" + ("" if fix else f"; `shoal retire --verify --shoal {sid} --fix` cleans "
              f"what can be cleaned (never data, never transcripts)"))
        return 1
    print(f"{sid}: clean: nothing is left running or rewritten on {', '.join(sorted(got))}")
    return 0


# ---- commands -------------------------------------------------------------------------------

def default_plan_path(sid: str) -> str:
    from roles import data_dir
    return os.path.join(data_dir(sid), "retirement", "plan.json")


def cmd_plan(a) -> int:
    out = os.path.abspath(a.out or default_plan_path(retire_host.check_sid(a.sid)))
    if os.path.exists(out) and not a.overwrite:
        raise Refused(f"{out} exists, perhaps with your edits: pass --overwrite, or another --out")
    plan = draft(a.sid, a.note)
    text = render(plan)
    md = os.path.splitext(out)[0] + ".md"
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as fh:
        json.dump(plan, fh, indent=1)
        fh.write("\n")
    with open(md, "w") as fh:
        fh.write(text)
    print(text)
    print(f"plan: {out} (edit this), {md} (the same, to read)\nnext: shoal retire --apply {shlex.quote(out)} --dry-run")
    return 0


@contextlib.contextmanager
def one_at_a_time(sid: str):
    root = config.env("RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/shoal-{os.getuid()}", "shoal-handoff")
    os.makedirs(root, mode=0o700, exist_ok=True)
    with open(os.path.join(root, f"retire-{sid}.lock"), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Refused(f"another retirement of {sid} is running here") from exc
        yield


def cmd_apply(a) -> int:
    plan = read_plan(a.apply)
    sid = plan["shoal"]
    if a.sid and a.sid != sid:
        raise Refused(f"{a.apply} is the plan of {sid}, not of {a.sid}")
    with one_at_a_time(sid):
        run = Run(sid, plan, a.dry_run)
        if run.state.get("closed_utc"):
            print(f"{sid} is retired already: `shoal retire --verify --shoal {sid}`")
            return 0
        if run.spec.retired_utc and not run.done("close:ledger"):
            raise Refused(f"{sid} was retired without a plan (at {run.spec.retired_utc}): `shoal retire --verify --shoal {sid} --fix`")
        steps = [a.step] if a.step else list(STEPS)
        if not a.step and not a.dry_run:  # say it before the first role ends, not after the last
            missing = unconfirmed(run, a)
            if missing:
                raise Refused("the plan marks what cannot be undone, so nothing was started:\n  - " + "\n  - ".join(missing))
        waiting = [r["slug"] for r in plan["roles"] if moving(r) and not run.done("role:" + r["slug"])]
        if a.step == "archive" and waiting and not a.dry_run:
            raise Refused(f"the move step comes first: {', '.join(waiting)}")
        closing = bool(run.done("close:ledger"))
        if not a.dry_run and not run.done("settle"):
            run.save("retirement: started")
        rc = 0
        for step in steps:
            if closing and step != "close":
                continue
            # what settle checked may have changed (a wait, another day): it is read again before close, and before any
            # step run alone
            if not closing and (step == "settle" or a.step or (step == "close" and not a.dry_run)) and not step_settle(run):
                rc = 1
                if not a.dry_run:
                    return 1
            if step == "settle":
                continue
            if not {"move": step_move, "archive": step_archive, "close": lambda r: step_close(r, a)}[step](run):
                return 1
    return rc


def cmd_retire(a) -> int:
    """`shoal retire --plan | --apply PLAN | --verify` (cli.cmd_retire keeps the one-step form)."""
    try:
        if a.mode == "plan" and a.sid:
            return cmd_plan(a)
        if a.mode == "apply":
            return cmd_apply(a)
        if a.mode == "verify" and a.sid:
            return cmd_verify(a.sid, a.fix)
    except (Refused, LedgerError, OSError) as exc:
        print(f"REFUSED: {exc}")
        return 1
    print("usage: shoal retire --plan --shoal ID [--out FILE] | --apply PLAN [--step settle|move|archive|close] [--dry-run] | "
          "--verify --shoal ID [--fix]   (a small test shoal, in one step: --spec SPEC)")
    return 2


def cmd_unretire(a) -> int:
    """Bring the spec back, or cancel a retirement that has not closed. Each ended role is an ordinary parked role again;
    nothing is launched, and no grant returns."""
    from cli import persist_spec
    try:
        with one_at_a_time(retire_host.check_sid(a.sid)):
            run = Run(a.sid)
            spec, led = run.spec, run.led
            started = bool(run.plan)
            if not spec.retired_utc and not started:
                print(f"{a.sid} is not retired")
                return 0
            ended = {r.slug: r.parked["ended"] for r in spec.roles if (r.parked or {}).get("ended")}
            moved = [(r["slug"], moving(r)) for r in (run.plan or {}).get("roles") or [] if moving(r) and run.done("role:" + r["slug"])]
            if a.dry_run:
                print(f"[dry-run] bring {a.sid} back with {len(spec.roles)} role(s), all without a session; its grants stay ended")
                return 0
            was = spec.retired_utc
            if was:  # the event first: a shoal that is live again without it would have its old grants back
                led.append(SYSTEM_WRITER, "system", _retiring=True, event="shoal-unretired", retired_utc=was, note=a.note or None)
            for r in spec.roles:
                r.parked = {k: v for k, v in (r.parked or {}).items() if k != "ended"}
            spec.retired_utc = ""
            persist_spec(spec, run.spec_path, note="unretired")
            stamp, paths = (was or iso()).replace(":", "").replace("-", ""), []
            for name in (PROGRESS_FILE, NOTE_FILE):
                p = os.path.join(led.dir, name)
                if os.path.exists(p):
                    base, ext = os.path.splitext(p)
                    os.replace(p, f"{base}-{stamp}{ext}")
                    paths += [p, f"{base}-{stamp}{ext}"]
            if paths:
                commit(led, paths, f"{a.sid}: unretired, its retirement's record kept")
    except (Refused, LedgerError, OSError) as exc:
        print(f"REFUSED: {exc}")
        return 1
    print(f"{a.sid} is back: {len(spec.roles)} role(s), none with a session" + ("" if not was else "; every grant signed before "
          "now stays ended: sign again what is still needed (`shoal grant`)"))
    for slug, how in sorted(ended.items()):
        if how == "archive":
            print(f"  {slug}: its folder is in its repository's archive: restore it (`shoal archive --restore PATH`) before you unpark it")
    for slug, to in moved:
        print(f"  {slug} stays in {to}: `shoal move-role --from {to} --to {a.sid} --only {slug}` brings it back")
    print(f"next: `shoal unpark --spec {run.spec_path} --only <role>`, then `shoal install-systemd` on each of its hosts")
    return 0


def add_retire_args(p) -> None:
    import argparse

    class Mode(argparse.Action):
        def __call__(self, parser, ns, value, option=None):
            if getattr(ns, "mode", ""):
                parser.error("choose one of --plan, --apply and --verify")
            ns.mode = self.dest
            setattr(ns, self.dest, value or True)
    config.add_id_arg(p, default="")
    p.set_defaults(mode="")
    p.add_argument("--plan", action=Mode, nargs=0, default=False, help="draft the plan file to edit (reads only)")
    p.add_argument("--out", default="", metavar="FILE", help="--plan: where to write it (default: the shoal's data directory)")
    p.add_argument("--overwrite", action="store_true", help="--plan: replace an existing plan file")
    p.add_argument("--apply", action=Mode, default="", metavar="PLAN", help="run the plan: settle, move, archive, close (resumable)")
    p.add_argument("--step", choices=STEPS, default="", help="--apply: only this step")
    p.add_argument("--yes-delete", action="store_true", help="--apply: delete the bulk data the plan marks `delete`")
    p.add_argument("--yes-close-board", action="store_true", help="--apply: close the boards the plan marks `close`")
    p.add_argument("--verify", action=Mode, nargs=0, default=False, help="prove nothing is left running or rewritten on any host")
    p.add_argument("--fix", action="store_true", help="--verify: clean the leftovers (never data, never transcripts)")
    p.add_argument("--plain", action="store_true", help="one step: also for a shoal with more than a few roles")


def add_parsers(sub) -> None:
    p = sub.add_parser("unretire", help="bring a retired shoal's spec back, or cancel a retirement that has not closed")
    config.add_id_arg(p, required=True)
    p.add_argument("--note", default="", help="why, recorded in the ledger")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_unretire)
    retire_host.add_parser(sub)
