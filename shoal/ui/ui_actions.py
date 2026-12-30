#!/usr/bin/env python3
"""Operator actions without a terminal: plan, then apply (the Herdr app's actions dialog; docs/ui.md).

    shoal ui act-plan VERB [--shoal ID | --scope all|host:NAME] [--role SLUG] [--text T] [--item I] [--note N] [--wake]
                      [--state on|off] [--until ISO] [--no-wake] [--model M] [--effort X] [--ecosystem E] [--force] [--json]
    shoal ui act-apply --token T [--json]

The 0.9.3 palette (`ui_herdr.act`) asks in a terminal, previews a write verb with its own `--dry-run`, names its
wake cost and runs it after a typed confirm. A dialog cannot hold a terminal, so the same steps are split:

- **plan** builds the same shoal argv the palette builds, runs its `--dry-run`, names the cost, and stores the
  argv under a one-time token (mode 0600, in the per-user runtime dir, ten minutes). Read-only verbs (`next`,
  `status`, `conditions`, `asks`, `upgrade`, `roles`) return their text or data at once and store nothing.
- **apply** runs exactly the stored argv once, logs it to `ui-actions.jsonl` like the palette, and forgets the
  token. A caller can only confirm a plan it was shown; it cannot pass its own argv.

Every write is still a shoal CLI verb, which does its own checks. Nothing here types into a pane or wakes a
role except the verbs that say so in their cost note.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
for _p in (PKG, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import ask_answers  # noqa: E402
import msg_text  # noqa: E402

V = 1
PLAN_TTL_S = 600
WRITE_VERBS = ("msg", "offer", "withdraw", "offline", "freeze", "handoff", "remove-role", "remove-session", "dismiss",
               "add-session", "add-role", "fill")
# the CLI verbs a stored plan may run: the dialog's verbs, under the name the CLI gives them where it differs (the dialog's
# Fill plans `shoal set-fill`, which the apply refused, so no Fill ever applied: measured 2026-11-11)
APPLY_VERBS = WRITE_VERBS + ("set-fill",)
SLUG_RE = r"^[a-z0-9][a-z0-9-]{1,47}$"
SCOPED_VERBS = ("offline", "freeze")  # the verbs `--scope` applies across shoals
# the verbs the dialog applies detached (`act-apply --background`, ui_runs) and follows with `act-status`: Herdr's exec
# ends a call at 30 s, and these can run longer (a handoff waits for a checkpoint; `offline off` across shoals pushes its
# records and reads every ask's GitHub state, `offline on` waits for its wakes). Each verb's own limit once detached:
DETACHED_TIMEOUT_S = {"handoff": 4800, "offline": 1800, "freeze": 1800}
# what the Asks view says of a role whose session holds an open question (its watcher's answer path: ledger_watch
# through_question; the dialog's own line is model.js askWhy)
QUESTION_OPEN_NOTE = ("a question is open in its session: answer it in its chat (attach), or here: answers to its asks "
                      "(`re ask <n> ...`) close that question, its turn stopped and resumed with your answer, unless a "
                      "client is attached")
VIEW_VERBS = ("roles", "next", "status", "conditions", "asks", "upgrade", "sessions", "queue")
# providers whose turns are headless exec processes (briefs.watch_clause): no question tool, so the Asks view answers them
import exec_harness as _exec_harness
HEADLESS = tuple(_exec_harness.SPECS)
SESSION_KEYS = ("harness", "session", "label", "state", "cwd", "job", "model", "effort", "account")
QUEUE_SET = "queue-set"  # the Queue dialog's batch (ui_queue.batch): several verbs under one token


class ActError(ValueError):
    def __init__(self, msg: str, refused: dict | None = None):
        super().__init__(msg)
        self.refused = refused or {}  # {item: reason} a verb's dry run refused, for the dialog to mark its rows


def plans_dir() -> str:
    import ui_status
    d = os.path.join(os.path.dirname(ui_status.cache_path()), "act-plans")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _plan_path(token: str) -> str:
    if not token or not all(c in "0123456789abcdef" for c in token) or len(token) != 32:
        raise ActError("not a plan token")
    return os.path.join(plans_dir(), token + ".json")


def _store(plan: dict) -> str:
    token = secrets.token_hex(16)
    path = _plan_path(token)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(dict(plan, created=time.time()), fh)
    return token


def _progress_path(token: str) -> str:
    """Where an apply writes its output as it runs, for a dialog to follow. Not the token: that stays out of anything shown."""
    return os.path.join(plans_dir(), hashlib.sha256(token.encode()).hexdigest()[:24] + ".log")


def _sweep() -> None:
    """Drop plans and progress logs past their time (a dialog closed without confirming leaves a plan behind)."""
    try:
        for f in os.listdir(plans_dir()):
            p = os.path.join(plans_dir(), f)
            if f.endswith((".json", ".log")) and time.time() - os.path.getmtime(p) > PLAN_TTL_S:
                os.remove(p)
    except OSError:
        pass


def _spec(sid: str):
    from roles import ShoalSpec, find_spec
    if not sid:
        raise ActError("--shoal is required")
    try:
        return ShoalSpec.load(find_spec(sid))
    except Exception as exc:  # noqa: BLE001 - a bad id is the caller's error, said plainly
        raise ActError(f"no shoal {sid}: {exc}") from exc


def _role(spec, slug: str, allow_all: bool = False) -> str:
    slugs = [r.slug for r in spec.roles if r.session]
    if allow_all and slug == "*":
        return slug
    if slug not in slugs:
        raise ActError(f"{slug or '(none)'} is not a role of {spec.sid} with a session"
                       + (" (use * for everyone)" if allow_all else ""))
    return slug


def build(verb: str, a) -> tuple[list[str], str, bool]:
    """(shoal argv, cost note, confirm) for one write verb, as `ui_herdr.act` builds it."""
    if verb == "add-session":
        # saved on the host the dialog ran this on, the session's own: its card, /bg following, model and effort live there
        import backends
        if a.harness not in backends.ecosystems():
            raise ActError(f"add-session needs --harness ({'|'.join(backends.ecosystems())})")
        import ui_status
        if ui_status.ecosystem_refusal(a.harness):  # a seat there would spend a subscription set aside on this host
            raise ActError(ui_status.ecosystem_refusal(a.harness))
        if not (a.session_id or "").strip():
            raise ActError("add-session needs --id (the session)")
        if not (a.label or "").strip():
            raise ActError("add-session needs --label (the seat's name)")
        # one name, one card: `ui pick --save` would replace the seat that holds it, so a different session's is refused
        import ui_herdr
        held = next((x for x in ui_herdr.load_standalone(raw=True) if not x.get("host")
                     and (x.get("label") or x["session"][:12]) == a.label.strip() and x["session"] != a.session_id.strip()), None)
        if held:
            raise ActError(f"the seat {a.label.strip()} already holds the {held['harness']} session {held['session'][:12]} here: "
                           "pick another name (one name, one card)")
        args = ["ui", "pick", f"--harness={a.harness}", f"--id={a.session_id.strip()}", f"--label={a.label.strip()}",
                "--save", "--no-open"]
        for k in ("cwd", "job", "model", "effort", "account"):
            if (getattr(a, k, "") or "").strip():
                args.append(f"--{k}={getattr(a, k).strip()}")
        return args, "", True
    if verb == "remove-session":
        if not a.session:
            raise ActError("remove-session needs --session")
        return (["remove-session", f"--session={a.session}"] + (["--force"] if a.force else []),
                "permanent: stops this session if it runs and removes it from its harness's list", True)
    if verb == "handoff" and getattr(a, "session", ""):
        import handoff_flow
        try:
            entry = handoff_flow.standalone_entry(a.session)
        except handoff_flow.HandoffError as exc:
            raise ActError(str(exc)) from exc
        prepare = not getattr(a, "no_prepare", False)
        args = ["handoff", f"--session={a.session}", "--prepare" if prepare else "--no-prepare", f"--expected-session={entry['session']}"]
        for key in ("doc", "model", "effort", "ecosystem", "account", "note"):
            if getattr(a, key, ""):
                args.append(f"--{key}={getattr(a, key)}")
        if getattr(a, "through_question", False):
            if not prepare:
                raise ActError("--through-question delivers a checkpoint request: keep checkpoint-first on")
            args.append("--through-question")
        if a.force:
            raise ActError("standalone handoff always verifies a checkpoint; turn off Force")
        if a.ecosystem:
            import ui_status
            if a.ecosystem not in ui_status.active_ecosystems():
                raise ActError(f"{a.ecosystem} is set aside on this host: choose a provider in use")
        cost = "requests a checkpoint turn" if prepare else "uses the existing checkpoint, only if the source is already idle"
        return args, cost + ", then starts a fresh session from its start doc; continues in the background", True
    if verb == "dismiss" and getattr(a, "session", ""):
        # a standalone seat: its finished reply, until its next one
        return ["dismiss", f"--session={a.session}"] + (["--undo"] if getattr(a, "undo", False) else []), "", False
    spec = _spec(a.shoal)
    sid = spec.sid
    if verb == "msg":
        role = _role(spec, a.role, allow_all=True)
        if not (a.text or "").strip():
            raise ActError("msg needs --text")
        args = ["msg", "--shoal", sid, "--by", "user", "--to", role, f"--text={a.text}"] + (["--wake"] if a.wake else []) \
            + msg_text.long_flag(a.text)
        cost = ("a * message with --wake starts a turn in EVERY role" if role == "*" and a.wake else
                "a --wake starts one turn of that role (tokens)" if a.wake else "")
        return args, cost, True
    if verb == "offer":
        role = _role(spec, a.role)
        if not (a.item or "").strip():
            raise ActError("offer needs --item (repo#n:fix|review)")
        args = ["offer", "--shoal", sid, "--to", role, f"--item={a.item}"] + ([f"--note={a.note}"] if a.note else [])
        return args, "an offer wakes an idle role (one turn)", True
    if verb == "dismiss":
        role = _role(spec, a.role)
        return ["dismiss", "--shoal", sid, "--role", role] + (["--undo"] if getattr(a, "undo", False) else []), "", False
    if verb == "withdraw":
        if not (a.item or "").strip():
            raise ActError("withdraw needs --item")
        return ["withdraw", "--shoal", sid, f"--item={a.item}"], "", True
    if verb in ("offline", "freeze"):
        if a.state not in ("on", "off"):
            raise ActError(f"{verb} needs --state on|off")
        args = [verb, a.state, "--shoal", sid]
        if verb == "offline" and a.state == "on" and getattr(a, "autonomous", False):
            args.append("--autonomous")
        if verb == "offline" and a.state == "on" and a.until:
            args += [f"--until={a.until}"]
        if a.note:
            args += [f"--note={a.note}"]
        if verb == "offline":
            # the palette runs offline without a confirm (maintainer, 2026-10-13); the dialog applies at once too
            return args, "", False
        if a.no_wake:
            return args + ["--no-wake"], "", True
        return args, "toggling a freeze wakes every role once (tokens)", True
    if verb == "remove-role":
        import roles
        if a.role not in [r.slug for r in spec.roles]:
            raise ActError(f"{a.role or '(none)'} is not a role of {sid}")
        return (["remove-role", "--spec", roles.find_spec(sid), "--only", a.role] + (["--force"] if a.force else []),
                "permanent: stops its session and removes it from the shoal and its harness's list; the ledger keeps its history", True)
    if verb == "add-role":
        # a new session as a role of this shoal, from its start doc: `add-role` briefs and launches it (on its host)
        import re
        import backends
        import roles
        import cli as _cli
        slug, title = (a.slug or "").strip(), (a.title or "").strip()
        doc = os.path.abspath(os.path.expanduser((a.doc or "").strip())) if (a.doc or "").strip() else ""
        if not re.match(SLUG_RE, slug):
            raise ActError("the role's name (slug) is 2 to 48 of a-z, 0-9 and -, starting with a letter or digit")
        if spec.role(slug) is not None:
            raise ActError(f"{slug} is already a role of {sid}: pick another name (or hand it off to restart it)")
        import ui_status
        if a.ecosystem not in ui_status.active_ecosystems():
            raise ActError(f"pick a provider in use here ({'|'.join(ui_status.active_ecosystems())}; `shoal ui set ecosystems`)")
        if not title:
            raise ActError("add-role needs --title (what the role is for)")
        if not doc:
            raise ActError("add-role needs --doc (the role's start doc, its plan_state.md on this host)")
        starter = bool(getattr(a, "starter", False))
        if starter and not (getattr(a, "guidance", "") or "").strip():
            raise ActError("a starter doc needs --guidance (what the role is for and delivers)")
        host = (getattr(a, "host", "") or "").strip()
        import config
        remote = bool(host) and host != (getattr(spec, "home", "") or config.server() or "")
        if starter and remote:
            # the doc is written here, uncommitted, and a session on another host reads its own checkout
            raise ActError(f"a starter doc is written on this host, and a role on {host} reads its doc from {host}'s checkout: "
                           "write and commit the doc first, then add the role (or leave Host empty)")
        if starter and os.path.exists(doc):
            raise ActError(f"{doc} exists: turn off the starter doc to use it, or give another path (it is never overwritten)")
        extra = [(k, (getattr(a, k, "") or "").strip()) for k in ("model", "effort", "host", "fill", "account")]
        if any("," in x for x in [title, doc] + [v for _, v in extra]):
            raise ActError("a comma cannot go in a role's title, doc, model, effort or host (the role spec is comma-separated)")
        fill = dict(extra)["fill"]
        if fill and fill not in ("self", "assigned", "none"):
            raise ActError("fill is self, assigned or none")
        role = _cli.parse_role(",".join([slug, a.ecosystem, title, doc]))
        problem = "" if starter else _cli._doc_problem(role, True) or _cli._doc_problem(role, False)
        if problem:
            # the dry run only says it would verify the doc: refuse here, before a plan with nothing behind it
            raise ActError(f"{problem}; write it first (## Mission, ## Current state, a grants-needed section)")
        tokens = [f"{'server' if k == 'host' else k}={v}" for k, v in extra if v]
        args = ["add-role", "--spec", roles.find_spec(sid), "--role=" + ",".join([slug, a.ecosystem, title, doc] + tokens)]
        where = dict(extra)["host"] or "the shoal's home host"
        cost = f"starts a new {a.ecosystem} session for {slug} on {where}: its first turn (tokens)"
        if remote:
            cost += f"; it reads {doc} from {host}'s checkout, which must have it (committed and pulled there)"
        return args, cost, True
    if verb == "fill":
        # where its work comes from: the board (self) or offers (assigned); `shoal set-fill` tells the role, woken
        import roles
        role = _role(spec, a.role)
        if a.fill not in ("self", "assigned"):
            raise ActError("fill is self or assigned")
        was = spec.role(role).fill
        if was == a.fill:
            raise ActError(f"{role} already takes its work {'from the board' if was == 'self' else 'from offers'} (fill={was})")
        args = ["set-fill", "--spec", roles.find_spec(sid), "--only", role, "--fill", a.fill] + ([f"--note={a.note}"] if a.note else [])
        return args, f"wakes {role} once to tell it (a turn); it takes work {'from the board' if a.fill == 'self' else 'only from offers'} from now", True
    if verb == "handoff":
        import roles
        role = _role(spec, a.role)
        args = ["handoff", "--spec", roles.find_spec(sid), "--only", role, f"--expected-session={spec.role(role).session}"]
        if not getattr(a, "no_prepare", False):
            args.append("--prepare")
        if a.model:
            args.append(f"--model={a.model}")
        if a.effort:
            args.append(f"--effort={a.effort}")
        if (getattr(a, "note", "") or "").strip():
            args.append(f"--note={a.note.strip()}")
        if (getattr(a, "account", "") or "").strip():
            args.append(f"--account={a.account.strip()}")
        if getattr(a, "through_question", False):
            raise ActError("--through-question is for standalone seats; a role's open question is answered first")
        if a.ecosystem:
            import ui_status
            if a.ecosystem not in ui_status.active_ecosystems():
                raise ActError(f"{a.ecosystem} is set aside on this host (`shoal ui set ecosystems`): hand off to one in use")
            args.append(f"--ecosystem={a.ecosystem}")
        if getattr(a, "no_pin", False):
            args.append("--no-pin")
        if a.force:
            if not getattr(a, "no_prepare", False):
                raise ActError("turn off checkpoint-first before choosing Force")
            args.append("--force")
        cost = ("requests a restart-ready checkpoint if needed, then starts a fresh session from its start doc"
                if "--prepare" in args else "stops this session and starts a fresh one from its start doc")
        return args, cost + "; continues in the background", True
    raise ActError(f"unknown write verb {verb}")


def _shoal(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """One shoal verb of this checkout, captured, without color."""
    return subprocess.run([sys.executable, os.path.join(PKG, "cli.py"), *args], capture_output=True, text=True,
                          timeout=timeout, env=dict(os.environ, NO_COLOR="1"), stdin=subprocess.DEVNULL)


def _follow(argv: list[str], log, timeout: int = 120) -> tuple[int, str]:
    """Run `argv`, its output written to `log` line by line as it comes. (rc, output). A detached child can hold the pipe long
    after the verb ended, so the read runs aside: the verb's own end, or the deadline, decides when this returns."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL,
                         env=dict(os.environ, NO_COLOR="1", PYTHONUNBUFFERED="1"))
    lines: list[str] = []
    done = threading.Event()

    def read() -> None:
        for line in p.stdout:
            if done.is_set():
                return
            lines.append(line)
            log.write(line)
            log.flush()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    deadline = time.time() + timeout
    while reader.is_alive():
        reader.join(0.2)
        if p.poll() is not None:
            reader.join(1.0)  # what the verb itself wrote is already in the pipe
            break
        if time.time() > deadline:
            p.kill()
            p.wait()
            reader.join(1.0)
            done.set()
            raise subprocess.TimeoutExpired(argv, timeout)
    rc = p.wait()
    done.set()
    return rc, "".join(lines)


def _stream(args: list[str], log, timeout: int = 120) -> tuple[int, str]:
    """One shoal verb of this checkout, through `_follow`."""
    return _follow([sys.executable, os.path.join(PKG, "cli.py"), *args], log, timeout)


def scope_shoals(scope: str) -> list[str]:
    """The shoal ids of a scope: `all` (every live shoal this host sees) or `host:<name>` (those whose home it is).
    Hidden shoals are left out, as they are from the app's spaces."""
    import ui_status
    from roles import ShoalSpec
    if scope != "all" and not (scope.startswith("host:") and scope[5:]):
        raise ActError(f"unknown scope {scope!r} (all, or host:<name>)")
    hidden = ui_status.hidden_shoals()
    out = []
    for p in ui_status.discover_all("", None):
        try:
            spec = ShoalSpec.load(p)
        except Exception:  # noqa: BLE001 - one broken spec never blocks the others
            continue
        if spec.retired_utc or spec.sid in hidden or (scope != "all" and (spec.home or "") != scope[5:]):
            continue
        out.append(spec.sid)
    if not out:
        raise ActError(f"no live shoal in scope {scope}")
    return out


def plan_scope(verb: str, a) -> dict:
    """One verb across shoals, under one token. With a preview: every shoal's own dry run, and any refusal refuses the
    whole plan. Without one, each shoal's verb runs at the apply and the output says which refused, so a shoal already
    offline does not stop the others. Offline is one command over every shoal (`--shoal a,b`): their records go first, in
    one push, and an operator seat is told once (run one shoal after another, the second's record came 18 s after the
    first's and the seat was told twice: 2026-12-06)."""
    if verb not in SCOPED_VERBS:
        raise ActError(f"--scope applies to {', '.join(SCOPED_VERBS)}, not {verb}")
    argvs, previews, cost = [], [], ""
    sids = scope_shoals(a.scope)
    for sid in sids:
        a.shoal = sid
        args, c, _confirm = build(verb, a)
        argvs.append(args)
        cost = cost or c
    if verb == "offline":
        joined = list(argvs[0])
        joined[joined.index("--shoal") + 1] = ",".join(sids)
        argvs = [joined]
    for args in [] if getattr(a, "no_preview", False) else argvs:
        sid = args[args.index("--shoal") + 1]
        pv = _shoal(args + ["--dry-run"])
        if pv.returncode != 0:
            raise ActError(f"{sid}: the dry run refused it (exit {pv.returncode}): {(pv.stdout + pv.stderr).strip()[-400:]}")
        previews.append(f"{sid}:\n{(pv.stdout + pv.stderr).strip() or '(no preview output)'}")
    _sweep()
    token = _store({"verb": verb, "shoal": "", "scope": a.scope, "role": "", "argvs": argvs})
    return {"v": V, "kind": "shoal-act-plan", "verb": verb, "shoal": "", "scope": a.scope, "role": "",
            "command": "\n".join("shoal " + shlex.join(x) for x in argvs), "preview": "\n\n".join(previews),
            "preview_rc": 0, "cost": cost, "confirm": True, "token": token, "progress": _progress_path(token), "expires_s": PLAN_TTL_S}


def pre_steps(verb: str, a) -> list[list[str]]:
    """Verbs a plan runs before its own, each previewed with --dry-run: New role's starter doc (`doc-init`)."""
    if verb != "add-role" or not getattr(a, "starter", False):
        return []
    doc = os.path.abspath(os.path.expanduser(a.doc.strip()))
    about = f"Runs on {a.ecosystem}" + (f" {a.model.strip()}" if (a.model or "").strip() else "") \
        + (f" ({a.effort.strip()} effort)" if (a.effort or "").strip() else "") \
        + f", on {(a.host or '').strip() or 'the shoal home host'}; its work comes from {'offers' if a.fill == 'assigned' else 'the board'}."
    return [["doc-init", doc, f"--role={a.slug.strip()}", f"--shoal={a.shoal}", f"--title={(a.title or '').strip()}",
             f"--mission={a.guidance.strip()}", f"--next={(getattr(a, 'next_steps', '') or '').strip()}",
             f"--grants={(getattr(a, 'grants', '') or '').strip()}", f"--about={about}"]]


def _view_of(spec):
    from ledger import Ledger, View
    return View(Ledger(spec.sid, root=spec.ledger_dir or None, sync=False), spec)


def plan_queue(a) -> dict:
    """The Queue dialog's proposed queue as one plan (ui_queue.batch), each step previewed with its --dry-run.
    A step's `REFUSED <item>: <reason>` lines come back by item, and no token is handed out."""
    import ui_queue
    from ledger import item_key
    spec = _spec(a.shoal)
    role = _role(spec, a.role)
    try:
        b = ui_queue.batch(spec, _view_of(spec), role, ui_queue._items(a.order), ui_queue._items(a.drop),
                           list(a.blocked or []), a.note)
    except ui_queue.QueueError as exc:
        raise ActError(str(exc)) from exc
    have = ui_queue.has_verbs()
    missing = sorted({x[0] for x in b["argvs"] if x[0] in have and not have[x[0]]})
    if missing:
        raise ActError(f"this host's shoal has no `{'` or `'.join(missing)}` yet (the queue verbs land in their own PR): "
                       "nothing can be applied here until they do")
    preview, refused = [], {}
    first = {item_key(x) for x in b["offered"]}
    if not getattr(a, "no_preview", False):
        for step in b["argvs"]:
            pv = _shoal(step + ["--dry-run"])
            out = (pv.stdout + pv.stderr).strip()
            got = ui_queue.refusals(out)
            if step[0] == "queue-order":
                # an item this plan offers first is not offered yet in a dry run: its refusal is expected
                got = {k: v for k, v in got.items() if item_key(k) not in first}
                ok = not got and (pv.returncode == 0 or bool(ui_queue.refusals(out)))
            else:
                ok = pv.returncode == 0 and not got
            if not ok and not got:
                raise ActError(f"`{step[0]}` dry run refused it (exit {pv.returncode}): {out[-400:]}")
            refused.update(got)
            preview.append(f"$ shoal {shlex.join(step)}\n{out or '(no preview output)'}")
    if refused:
        raise ActError("refused: " + "; ".join(f"{k}: {v}" for k, v in refused.items()), refused)
    _sweep()
    token = _store({"verb": QUEUE_SET, "shoal": spec.sid, "role": role, "argvs": b["argvs"], "stop_on_fail": True})
    woken = [role] if any(x[0] in ("queue-order", "offer") or "--wake" in x for x in b["argvs"]) else []
    cost = "; ".join(filter(None, [
        f"wakes {role} once to apply it (a turn); the order is a request it acks" if woken else "",
        f"each move wakes the holder once to hand the item off ({len(b['transfer'])})" if b["transfer"] else ""]))
    return {"v": V, "kind": "shoal-act-plan", "verb": QUEUE_SET, "shoal": spec.sid, "role": role,
            "command": "\n".join("shoal " + shlex.join(x) for x in b["argvs"]), "preview": "\n\n".join(preview),
            "preview_rc": 0, "cost": cost, "confirm": True, "token": token, "progress": _progress_path(token),
            "expires_s": PLAN_TTL_S, "summary": b["summary"], "placed": b["placed"], "transfer": b["transfer"]}


def plan(verb: str, a) -> dict:
    if verb in VIEW_VERBS:
        return view(verb, a)
    if verb == QUEUE_SET:
        return plan_queue(a)
    if verb not in WRITE_VERBS:
        raise ActError(f"unknown verb {verb} (write: {', '.join(WRITE_VERBS)}; view: {', '.join(VIEW_VERBS)})")
    if getattr(a, "scope", ""):
        return plan_scope(verb, a)
    args, cost, confirm = build(verb, a)
    pre = pre_steps(verb, a)
    preview, preview_rc = "", 0
    if not getattr(a, "no_preview", False):
        shown = []
        for step in pre + [args]:
            pv = _shoal(step + ["--dry-run"])
            if pv.returncode != 0:
                # the verb would refuse it too: say why, and hand out no token
                raise ActError(f"the dry run refused it (exit {pv.returncode}): {(pv.stdout + pv.stderr).strip()[-400:]}")
            shown.append((pv.stdout + pv.stderr).strip() or "(no preview output)")
        preview = "\n\n".join(shown)
    _sweep()
    # with steps before it, the plan stops at the first failure: a role is not added without the doc it starts from
    token = _store({"verb": verb, "shoal": a.shoal, "role": a.role or "", "argvs": pre + [args], "stop_on_fail": bool(pre)}
                   if pre else {"verb": verb, "shoal": a.shoal, "role": a.role or "", "session": getattr(a, "session", ""), "argv": args})
    return {"v": V, "kind": "shoal-act-plan", "verb": verb, "shoal": a.shoal, "role": a.role or "",
            "command": "\n".join("shoal " + shlex.join(x) for x in pre + [args]), "preview": preview,
            "preview_rc": preview_rc, "cost": cost, "confirm": confirm, "token": token, "progress": _progress_path(token), "expires_s": PLAN_TTL_S}


def take_plan(token: str) -> dict:
    path = _plan_path(token)
    try:
        with open(path) as fh:
            p = json.load(fh)
        os.remove(path)  # one time: a second confirm finds nothing
    except FileNotFoundError as exc:
        raise ActError("no such plan (already applied, or expired): plan it again") from exc
    if time.time() - float(p.get("created", 0)) > PLAN_TTL_S:
        raise ActError("the plan expired: plan it again")
    return p


def execute(p: dict, progress: str) -> dict:
    import ui_herdr
    argvs = [[str(x) for x in argv] for argv in (p.get("argvs") or [p["argv"]])]
    import ui_queue
    if not all(args and (args[0] in APPLY_VERBS + ui_queue.BATCH_VERBS or args[0] == "doc-init" or args[:2] == ["ui", "pick"])
               for args in argvs):
        raise ActError("a stored plan names no write verb")
    rc, outs = 0, []
    fd = os.open(progress, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "w") as log:
        for args in argvs:  # each shoal's verb runs even when another's failed: the output says which
            head = ""
            if len(argvs) > 1:
                head = f"== {args[args.index('--shoal') + 1] if p.get('scope') and '--shoal' in args else args[0]}"
                log.write(head + "\n")
                log.flush()
            code, out = _stream(args, log, timeout=DETACHED_TIMEOUT_S.get(args[0], 120))
            ui_herdr.log_action(args, code)
            rc = rc or code
            # a scoped plan's result names each shoal, as its progress log does: `offline off` prints no shoal id itself
            outs.append(f"{head}\n{out.strip()}" if head and p.get("scope") else out.strip())
            if code and p.get("stop_on_fail"):
                outs.append(f"stopped: `{args[0]}` failed (exit {code}), so nothing after it ran")
                break
    return {"v": V, "kind": "shoal-act-result", "verb": p.get("verb"), "shoal": p.get("shoal"), "role": p.get("role"),
            "rc": rc, "command": "\n".join("shoal " + shlex.join(x) for x in argvs), "output": "\n\n".join(outs)}


def apply(token: str) -> dict:
    return execute(take_plan(token), _progress_path(token))


ITEM_RE = r"(?<![\w/#])((?:[A-Za-z0-9][\w.-]*/)?[A-Za-z0-9][\w.-]*)?#(\d+)\b"
# a bare #n right after one of these is a build, run or gate number, not an issue: no link for it
NOT_ISSUE = ("gate", "build", "run", "job", "pipeline", "workflow", "ci", "pr head", "attempt")


def ask_links(text: str, active: str, repos: dict) -> list[dict]:
    """[{text, url}] for the issues and PRs an ask names: `owner/repo#n`, `repo#n`, or a bare `#n`, read in the repo of
    the role's active item (the one an ask is usually about). At most four, in order, each once."""
    import re
    import ui_graph
    here = active.split("#", 1)[0] if "#" in active else ""
    out, seen = [], set()
    for m in re.finditer(ITEM_RE, text or ""):
        if not m.group(1) and re.search(r"\b(" + "|".join(NOT_ISSUE) + r")\s*$", (text or "")[max(0, m.start() - 14):m.start()], re.I):
            continue
        repo = m.group(1) or here
        if not repo:
            continue
        item = f"{repo}#{m.group(2)}"
        url = ui_graph.item_url(item, repos)
        if url and url not in seen and url.startswith("https://"):
            seen.add(url)
            out.append({"text": item, "url": url})
        if len(out) == 4:
            break
    return out


def _role_docs(s: dict) -> dict:
    """slug -> start doc of a status shoal's roles, from its spec (what a handoff resumes from); {} when unreadable."""
    try:
        from roles import ShoalSpec
        return {r.slug: r.doc or "" for r in ShoalSpec.load(s["spec"]).roles}
    except Exception:  # noqa: BLE001 - the dialog then says "its saved start doc"
        return {}


def view(verb: str, a) -> dict:
    import ui_status
    base = {"v": V, "kind": "shoal-act-view", "verb": verb, "shoal": a.shoal or "", "role": a.role or ""}
    if verb == "roles":
        import ui_herdr
        doc = ui_status.cached_status([a.shoal] if a.shoal else None)
        hidden = set() if a.shoal else ui_status.hidden_shoals()
        shoals = []
        for s in doc.get("shoals", []):
            if s.get("error") or s.get("retired") or s["id"] in hidden:
                continue
            docs = _role_docs(s)
            shoals.append({"id": s["id"], "tag": ui_herdr.shoal_tag(s["id"]), "roles": [
                {"slug": r["slug"], "host": r.get("host") or "", "needs_you": bool(r.get("needs_you")),
                 "status": ui_status.status_label(r), "doc": docs.get(r["slug"], ""),
                 "ecosystem": r.get("ecosystem") or "", "account": r.get("account") or ""}
                for r in s.get("roles", []) if r.get("session_id")]})
        import accounts
        # each provider's accounts on this host, by name (the default named after the provider), for one with several
        accts = {e: [accounts.name(e, x) for x in accounts.of(e)] for e in ui_status.active_ecosystems() if accounts.several(e)}
        # the policy's pick per provider (quota balance), which the dialog pre-selects, and why
        best = {}
        for e in accts:
            try:
                a_, why = accounts.choose(e)
                best[e] = {"account": accounts.name(e, a_), "why": why}
            except Exception:  # noqa: BLE001 - no usage reading: no suggestion
                pass
        pool_best = {}
        try:  # the balancing pool's pick across providers (`--ecosystem auto`), shown under the provider choice
            p, a_, why = accounts.choose_any()
            if p:
                pool_best = {"ecosystem": p, "account": accounts.name(p, a_), "why": why}
        except Exception:  # noqa: BLE001 - no usage reading: no hint
            pass
        return {"v": V, "kind": "shoal-act-roles", "shoals": shoals, "ecosystems": ui_status.active_ecosystems(),
                **({"accounts": accts} if accts else {}), **({"account_best": best} if best else {}),
                **({"pool_best": pool_best} if pool_best else {})}
    if verb == "sessions":
        # this host's sessions a seat could be made of: the 0.9.3 picker's own list (roles, old incarnations and
        # internal runs left out; saved seats stay, so one closed can be added back)
        import contextlib
        import io
        import config
        import ui_herdr
        with contextlib.redirect_stdout(io.StringIO()) as said:  # a harness that cannot list says so on stdout
            cands = ui_herdr.candidates_standalone(ui_herdr.role_sessions())
        rows = [{k: str(c.get(k) or "") for k in SESSION_KEYS if k != "account" or c.get(k)} for c in cands]
        return dict(base, host=config.server() or "", sessions=rows, notes=[x for x in said.getvalue().splitlines() if x.strip()],
                    text="\n".join(f"{r['harness']:<8} {r['label']:<40} {r['state'] or '?':<10} {r['cwd']}" for r in rows)
                    or "no standalone sessions here")
    spec = _spec(a.shoal)
    if verb == "next":
        role = _role(spec, a.role)
        r = _shoal(["next", "--shoal", spec.sid, "--slug", role, "--peek", "--no-sync"])
        return dict(base, text=(r.stdout + r.stderr).rstrip())
    if verb == "status":
        r = _shoal(["ui", "status", "--shoal", spec.sid, "--conditions", "--width", "110"])
        return dict(base, text=(r.stdout + r.stderr).rstrip())
    if verb == "conditions":
        from ledger import Ledger, View
        from roles import state_dir
        c = ui_status.conditions(spec, View(Ledger(spec.sid, root=spec.ledger_dir or None, sync=False), spec),
                                 state_dir(spec.sid), refresh=True)
        lines = [f"{x['slug']}: {x['condition']}: {x['detail']}" for x in c.get("open", [])]
        lines.append(f"{len(c.get('open', []))} open condition(s) (the health quorum's own evaluate, refreshed now)")
        return dict(base, text="\n".join(lines), conditions=c.get("open", []))
    if verb == "asks":
        import ui_graph
        from worker import ask_options
        doc = ui_status.status([spec.sid], opencode_probe=False)
        s = doc["shoals"][0] if doc.get("shoals") else {}
        here = s.get("this_host", "")
        repos = ui_graph.repo_map(spec)
        view = _view_of(spec)
        rows = []
        for r in s.get("roles", []):
            if a.role and r["slug"] != a.role:
                continue  # one role's asks (its badge in the agents list opens them)
            reasons = set(r["can_progress"]["reasons"])
            # every way a role asks you: ledger asks (a headless role's too), an open question, words that wait on you,
            # and a wait it recorded on you (user-auth and the like), so its row's badge always has something here
            waits = r.get("sub") in ui_status.USER_WAITS and r.get("status") == "wait"
            if r["asks"] or {"blocked-on-question", "blocked-says-waiting"} & reasons or waits:
                # each ask in full from the role's queue: the status row cuts one at 160 characters for a table cell,
                # and this view is where it is read and answered
                full = list((view.current_queue(r["slug"]) or {}).get("asks") or [])
                asks = full if len(full) == len(r["asks"]) else list(r["asks"])
                # each ask's id (ask_answers.ask_id): the answer names its ask by id and opening words, not by number
                ids = ([ask_answers.ask_id(q) for q in asks] if asks is full
                       else list(r.get("ask_ids") or [ask_answers.ask_id(q) for q in asks]))
                rows.append({"role": r["slug"], "host": r.get("host") or "", "remote": bool(r.get("host")) and r.get("host") != here,
                             "asks": asks, "ids": ids, "question": "blocked-on-question" in reasons,
                             "says_waiting": "blocked-says-waiting" in reasons, "says": r.get("says") or "",
                             "waits": (f"{r['sub']}: {(r.get('wait') or {}).get('holder') or ''}".rstrip(": ") if waits else ""),
                             "links": [ask_links(q, r.get("active") or "", repos) for q in asks],
                             # each ask's answer set (worker.ask_options): a headless role cannot prompt, so its asks
                             # are answered here, from the choices a prompting role's question tool would offer
                             "options": [[o["label"] for o in ask_options(q)] for q in asks],
                             "headless": (getattr(spec.role(r["slug"]), "ecosystem", "") or "") in HEADLESS})
        text = "\n".join([f"{x['role']}" + (f"  ({QUESTION_OPEN_NOTE})" if x["question"] else "")
                          + (f"\n  it says: {x['says']}" if x["says"] else "")
                          + (f"\n  it waits on you: {x['waits']}" if x["waits"] else "")
                          + "".join(f"\n  ask {i}: {q}\n    answer: {' | '.join(o)}" for i, (q, o)
                                    in enumerate(zip(x["asks"], x["options"]), 1)) for x in rows]) \
            or "no open asks and no role waiting on a question"
        # asks the maintainer held or deferred (`queue --hold-ask`): not open and never raised, listed in full so a
        # deferred one can still be found and answered (`shoal msg --to <role>` naming it)
        held = [(r["slug"], j, h) for r in s.get("roles", []) if not a.role or r["slug"] == a.role
                for j, h in enumerate((view.current_queue(r["slug"]) or {}).get("asks_held") or [], 1)]
        if held:
            text += "\n" + "\n".join(f"{slug} held ask h{j} [{ask_answers.ask_id(h.get('ask'))}], "
                                     f"{ask_answers.held_label(h)}: {' '.join(str(h.get('ask') or '').split())}"
                                     for slug, j, h in held)
        return dict(base, text=text, asks=rows,
                    held=[{"role": slug, "ask": h.get("ask"), "id": ask_answers.ask_id(h.get("ask")),
                           "until": h.get("until"), "label": ask_answers.held_label(h)} for slug, j, h in held])
    if verb == "queue":
        import ui_queue
        try:
            st = ui_queue.state(spec, _view_of(spec), _role(spec, a.role))
        except ui_queue.QueueError as exc:
            raise ActError(str(exc)) from exc
        return dict(base, text=ui_queue.text(st), **st)
    if verb == "upgrade":
        from roles import find_spec
        r = _shoal(["upgrade", "--spec", find_spec(spec.sid), "--dry-run", "--skip-selftests"], timeout=300)
        return dict(base, text="Upgrades stay a CLI step (operator only). Preview of what this commit would roll out:\n\n"
                    + (r.stdout + r.stderr).rstrip())
    raise ActError(f"unknown view {verb}")


def _emit(doc: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(doc, indent=1))
        return
    kind = doc.get("kind")
    if kind == "shoal-act-plan":
        print(f"$ {doc['command']}\n{doc['preview']}" + (f"\n{doc['cost']}" if doc["cost"] else "")
              + f"\nconfirm: shoal ui act-apply --token {doc['token']}   (within {doc['expires_s'] // 60} minutes)")
    elif kind == "shoal-act-result":
        print(f"$ {doc['command']}  (exit {doc['rc']})\n{doc['output']}")
    elif kind == "shoal-act-roles":
        for s in doc["shoals"]:
            print(f"{s['tag']}: " + ", ".join(r["slug"] + ("!" if r["needs_you"] else "") for r in s["roles"]))
    else:
        print(doc.get("text") or doc.get("error") or "")


def cmd_act_plan(a) -> int:
    try:
        _emit(plan(a.verb, a), a.json)
        return 0
    except (ActError, subprocess.TimeoutExpired) as exc:
        _emit({"v": V, "kind": "shoal-act-error", "error": str(exc), **({"refused": exc.refused} if getattr(exc, "refused", None) else {})},
              a.json)
        return 2


def cmd_act_apply(a) -> int:
    try:
        if getattr(a, "background", False):
            import ui_runs
            doc = ui_runs.start(a.token)
        else:
            doc = apply(a.token)
        _emit(doc, a.json)
        return 0 if doc["rc"] == 0 else 1
    except (ActError, subprocess.TimeoutExpired) as exc:
        _emit({"v": V, "kind": "shoal-act-error", "error": str(exc)}, a.json)
        return 2


def add_parsers(u) -> None:
    q = u.add_parser("act-plan", help="an operator verb without a terminal: a write verb's preview and confirm token, "
                     "or a read-only view (the Herdr app's actions dialog)")
    q.add_argument("verb", help=f"write: {', '.join(WRITE_VERBS + (QUEUE_SET,))}; view: {', '.join(VIEW_VERBS)}")
    q.add_argument("--shoal", default="")
    q.add_argument("--role", default="", help="role slug (msg also takes *)")
    q.add_argument("--text", default="")
    q.add_argument("--item", default="")
    q.add_argument("--note", default="")
    q.add_argument("--wake", action="store_true")
    q.add_argument("--state", default="", help="offline, freeze: on|off")
    q.add_argument("--until", default="", help="offline on: expected return")
    q.add_argument("--autonomous", action="store_true", help="offline on: at the level autonomous (grants signed for it hold)")
    q.add_argument("--no-wake", action="store_true", help="freeze: record it without waking every role")
    q.add_argument("--session", default="", help="remove-session: a saved standalone session's label")
    q.add_argument("--harness", default="", help="add-session: the session's harness")
    q.add_argument("--id", dest="session_id", default="", help="add-session: the session's id")
    q.add_argument("--label", default="", help="add-session: the seat's name")
    q.add_argument("--cwd", default="", help="add-session: the session's folder")
    q.add_argument("--job", default="", help="add-session: a Claude background job id")
    q.add_argument("--slug", default="", help="add-role: the new role's name")
    q.add_argument("--title", default="", help="add-role: what the role is for")
    q.add_argument("--doc", default="", help="add-role: its start doc (plan_state.md) on the shoal's home host")
    q.add_argument("--host", default="", help="add-role: the host it runs on (a [hosts.*] route; empty: the home)")
    q.add_argument("--fill", default="", help="add-role: self (default), assigned or none; fill: self or assigned")
    q.add_argument("--starter", action="store_true", help="add-role: write its start doc first, from --guidance (doc-init)")
    q.add_argument("--guidance", default="", help="add-role --starter: what the role is for and delivers")
    q.add_argument("--next", dest="next_steps", default="", help="add-role --starter: first steps, separated by ;")
    q.add_argument("--grants", default="", help="add-role --starter: authorizations it needs, separated by ;")
    q.add_argument("--scope", default="", help="offline, freeze: across shoals, `all` or `host:<name>`, in place of --shoal")
    q.add_argument("--model", default="", help="handoff: the new session's model")
    q.add_argument("--effort", default="", help="handoff: the new session's effort")
    q.add_argument("--ecosystem", default="", help="handoff, add-role: the new session's provider")
    q.add_argument("--account", default="", help="handoff, add-role, add-session: the provider account (`shoal accounts`)")
    q.add_argument("--force", action="store_true", help="handoff: even though the role has not said it is restart-ready")
    q.add_argument("--no-prepare", action="store_true", help="handoff: skip requesting a checkpoint first")
    q.add_argument("--no-pin", action="store_true",
                   help="handoff: a provider move that balancing may undo (no provider pin; clears one)")
    q.add_argument("--through-question", action="store_true",
                   help="standalone Claude handoff: a seat at an open question is stopped and resumed with the request")
    q.add_argument("--undo", action="store_true", help="dismiss: show the role as needing you again")
    q.add_argument("--order", default="", help=f"{QUEUE_SET}: the proposed next items, in order, comma-separated")
    q.add_argument("--drop", default="", help=f"{QUEUE_SET}: items to take out of the role's queue, comma-separated")
    q.add_argument("--blocked", action="append", default=[], help=f"{QUEUE_SET}: item=what it waits on (repeatable)")
    q.add_argument("--no-preview", action="store_true", help="a write verb: skip its dry run (the apply reports any refusal)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_act_plan)
    q = u.add_parser("act-apply", help="run a planned write verb once, by its token (from act-plan)")
    q.add_argument("--token", required=True)
    q.add_argument("--background", action="store_true",
                   help=f"detach it ({', '.join(DETACHED_TIMEOUT_S)}) and follow it with act-status")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_act_apply)
    import ui_runs
    ui_runs.add_parsers(u)
