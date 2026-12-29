#!/usr/bin/env python3
"""shoal subcommands over the ledger (ledger.py): the verbs every role and
the maintainer use. Each is one command, one event, one commit, one push.

  offer     --shoal H --to SLUG|* --item repo#n:verb [--base repo@sha --prio N --note ..] [--by user]
  withdraw  --shoal H --item repo#n [--to SLUG --reason ..]
  claim     --shoal H --slug S --item repo#n:verb [--base ..]     first landed wins; loser told
  release   --shoal H --slug S --item repo#n --kind decline|blocked|handoff|lost-race [--reason .. --retry ..]
  done      --shoal H --slug S --item repo#n:verb [--kind merge|fix|.. --url .. --sha ..]
  msg       --shoal H --by S --to SLUG|*|user --text .. [--kind .. --re ID --ack]
  queue-order --shoal H --to SLUG --next a,b,c [--note ..]          the maintainer reorders a role's next items
  transfer  --shoal H --item repo#n[:verb] --to SLUG [--prio N --note ..]   move an item to another role
  show      --shoal H [--slug S] [--board] [--json]                the status table / one role's view
  fill      --shoal H --slug S [--limit N] [--claim-top]           board candidates for a self-filler
  sync      --shoal H                                              pull + push pending ledger commits
  ledger-init  --spec <spec>                                    create shoals/<id>/ in the ledger repo
  ledger-lint  --shoal H                                           permission violations, contested claims

`--by` defaults to `user` for offer/withdraw/msg when run by a human; roles
pass their own slug to `msg`. A role that is not in the spec is refused as a
writer, and only `user` (or `shoal`) may offer or withdraw (flattened only).
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from ledger import OFFER_WRITERS, SYSTEM_WRITERS  # noqa: E402
import config  # noqa: E402
import msg_text  # noqa: E402

from ledger import (DEFAULT_PRIO, Ledger, LedgerError, View, done_is_part, ensure_clone, ensure_gitattributes, ensure_gitignore, fmt_item,  # noqa: E402
                    item_key, lint, render_all, render_role, split_item,
                    sync_pull, sync_push, unpushed)
from roles import DEFAULT_LEDGER, ShoalSpec, find_spec, state_dir  # noqa: E402


def _spec(a) -> ShoalSpec | None:
    try:
        return ShoalSpec.load(find_spec(a.sid, getattr(a, "spec", "")))
    except OSError:
        return None


def _ledger(a, spec: ShoalSpec | None) -> Ledger:
    root = getattr(a, "ledger_dir", "") or (spec.ledger_dir if spec else "")
    if spec and spec.ledger and spec.ledger.get("repo") and not os.path.isdir(root):
        ensure_clone(root, spec.ledger["repo"])
    led = Ledger(a.sid, root=root or None, sync=not getattr(a, "no_sync", False))
    if not led.exists() and led.sync:
        led.pull()  # a fresh clone on another host: the ledger may simply not be fetched yet
    if not led.exists():
        raise LedgerError(f"no ledger for {a.sid} at {led.ldir}: run `shoal ledger-init --spec <shoal.json>`"
                          + (" (or `shoal sync` if this clone is behind)" if not led.sync else ""))
    return led


EXT_RE = re.compile(r"^ext:[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")


def session_role(spec: ShoalSpec | None) -> str:
    """The role whose session runs this command ("" when none can be told): a Claude session by its conversation or
    background job, any harness by `SHOAL_SELF_SESSION`."""
    if spec is None:
        return ""
    mine = {os.environ.get("CLAUDE_CODE_SESSION_ID", ""), os.environ.get("SHOAL_SELF_SESSION", "")} - {""}
    job = os.path.basename(os.environ.get("CLAUDE_JOB_DIR", "").rstrip("/"))
    for r in spec.roles:
        if r.session and (r.session in mine or (job and r.session[:8] == job)):
            return r.slug
    return ""


def _writer(a, spec: ShoalSpec | None, attr: str = "by", default: str = "user", allow_ext: bool = False) -> str:
    if attr == "by" and not getattr(a, "by", ""):
        # `--by` left out from inside a role's session wrote under the maintainer's name (measured 2026-11-17: it-tune
        # mail to fts-tutorial as `user`): a role names itself, or names `user` for a recorded first-person approval
        role = session_role(spec)
        if role:
            raise LedgerError(f"this is {role}'s session: name the writer, `--by {role}` (or `--by user` only to "
                              f"record the maintainer's own words) (nothing written)")
    by = getattr(a, attr, "") or default
    if allow_ext and EXT_RE.match(by) and len(by) <= 36:
        return by  # an outside seat (a standalone session): mail only, see cmd_msg
    if spec is not None and by not in OFFER_WRITERS and spec.role(by) is None:
        raise LedgerError(f"writer {by!r} is not a role in {spec.sid} ({[r.slug for r in spec.roles]})")
    return by


def _guard(fn):
    def wrapped(a):
        try:
            return fn(a)
        except LedgerError as exc:
            print(f"ERROR: {exc}")
            return 1
    return wrapped


@_guard
def cmd_offer(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    by = _writer(a, spec)
    led.pull()
    view = View(led, spec)
    if not view.perms.may_offer(by, a.to):
        print(f"ERROR: {by} may not offer to {a.to} (only user offers work; a role hands its own "
              f"claim to a peer with `release --kind handoff --to <role>`)")
        return 1
    key = item_key(a.item)
    if key in view.done and by != "user":
        print(f"ERROR: {key} is already done ({view.done[key]['ts']} by {view.done[key]['by']})")
        return 1
    if key in view.done:
        print(f"reopens {key}: done {view.done[key]['ts']} by {view.done[key]['by']}; this offer starts a new round")
    dup = [o for o in view.by_item.get(key, []) if o["status"] == "open" and o["to"] == a.to]
    if dup and not a.force:
        print(f"already offered to {a.to}: {fmt_item(dup[0])} [{dup[0]['id']}] (pass --force to add another)")
        return 0
    if a.dry_run:
        print(f"[dry-run] offer {a.item} to {a.to} by {by} prio={a.prio} base={a.base or '-'}")
        return 0
    ev = led.append(by, "offer", to=a.to, item=a.item, base=a.base, prio=int(a.prio),
                    note=a.note, src=a.src or by, now=(True if getattr(a, "now", False) else None))
    print(f"offered {fmt_item(ev)} to {a.to} by {by} [{ev['id']}]" + ("" if led.sync else " (local only)"))
    return 0


@_guard
def cmd_dismiss(a) -> int:
    """Clear a role's needs-you from the lists until something new is raised. It stays as it is, and health is unchanged.
    `--session`: a standalone seat's finished reply instead, until its next reply."""
    if a.session:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
        import ui_app
        return ui_app.cmd_seat_dismiss(a.session, a.undo, a.dry_run)
    if not (a.sid and a.role):
        print("ERROR: dismiss needs --shoal and --role, or --session for a standalone seat")
        return 2
    spec = _spec(a)
    led = _ledger(a, spec)
    if spec is None or spec.role(a.role) is None:
        print(f"ERROR: no role {a.role} in {a.sid}")
        return 2
    led.pull()
    view = View(led, spec)
    if a.undo:
        if (view.dismissals.get(a.role) or {}).get("event") != "needs-dismissed":
            print(f"{a.role}: nothing to bring back")
            return 1
        if a.dry_run:
            print(f"[dry-run] {a.role}: would show as needing you again if it still does")
            return 0
        led.append("user", "system", event="needs-restored", role=a.role)
        print(f"{a.role}: shows as needing you again if it still does")
        return 0
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
    import ui_status
    doc = ui_status.status([spec.sid], opencode_probe=False)
    row = next((r for s in doc.get("shoals", []) for r in s.get("roles", []) if r.get("slug") == a.role), None)
    if row is None:
        print(f"ERROR: no status for {a.role} in {spec.sid}")
        return 2
    if row.get("dismissed"):
        print(f"{a.role}: already dismissed")
        return 0
    if (row.get("remote_status") or {}).get("stale"):
        print(f"{a.role}: its host's status is out of date here, so a dismissal could not match what it needs now: try again shortly")
        return 1
    reasons = (row.get("can_progress") or {}).get("reasons") or []
    why = sorted(set(reasons) & (ui_status.NEEDS_REASONS | ui_status.FAILURE_REASONS))
    if not why:
        print(f"{a.role}: does not need you now, so there is nothing to dismiss")
        return 1
    lapse = sorted(set(reasons) & ui_status.FAILURE_REASONS)
    until = (f"; because of {', '.join(lapse)} this lapses after {ui_status.DISMISS_FAILURE_S // 3600} h" if lapse else "")
    if a.dry_run:
        print(f"[dry-run] {a.role}: would clear needs-you ({', '.join(why)}) until something new is raised{until}")
        return 0
    led.append("user", "system", event="needs-dismissed", role=a.role, fp=row.get("needs_fp"), reasons=why)
    print(f"{a.role}: needs-you dismissed ({', '.join(why)}) until something new is raised{until}. The row clears within a minute or so. "
          "It stays as it is; health is unchanged")
    return 0


@_guard
def cmd_withdraw(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    by = _writer(a, spec)
    led.pull()
    view = View(led, spec)
    key = item_key(a.item)
    targets = [o for o in view.by_item.get(key, []) if o["status"] in ("open", "claimed")
               and (not a.to or o["to"] == a.to)]
    if not targets:
        print(f"nothing to withdraw: no open offer of {key}" + (f" to {a.to}" if a.to else ""))
        return 1
    for o in targets:
        if not view.perms.may_withdraw(by, o):
            print(f"ERROR: {by} may not withdraw {o['id']} (offered by {o['by']}; only user withdraws)")
            return 1
    if a.dry_run:
        print(f"[dry-run] withdraw {key} ({len(targets)} offer(s)) by {by}")
        return 0
    ev = led.append(by, "withdraw", item=key, to=a.to, reason=a.reason)
    print(f"withdrew {key}" + (f" from {a.to}" if a.to else "") + f" [{ev['id']}]")
    return 0


@_guard
def cmd_claim(a) -> int:
    """First landed wins: check, append+push, re-check. A loser writes its own
    lost-race release so nobody has to notice for it."""
    spec = _spec(a)
    led = _ledger(a, spec)
    by = _writer(a, spec, "slug", "")
    if not by:
        print("ERROR: claim needs --slug")
        return 1
    led.pull()
    view = View(led, spec)
    key, verb = split_item(a.item)
    key = item_key(key)
    w = view.winner(key)
    if w is not None and w["by"] != by:
        print(f"CLAIM-REFUSED {key}: held by {w['by']} since {w['ts']} [{w['id']}]")
        return 4
    if w is not None and w["by"] == by:
        print(f"already held by {by}: {fmt_item(w)} [{w['id']}]")
        return 0
    if key in view.done:
        print(f"CLAIM-REFUSED {key}: done {view.done[key]['ts']} by {view.done[key]['by']}" + "; an issue still open with work left: ask the maintainer to offer it again (a user offer reopens a done item)")
        return 4
    addressed = next((o["to"] for o in view.by_item.get(key, []) if o["status"] == "open"), None)
    if addressed is None and view.declined_handoff(key, by):
        addressed = by
    if not view.perms.may_claim(by, addressed, a.src):
        print(f"CLAIM-REFUSED {key}: {by} (fill={view.perms.roles.get(by, {}).get('fill')}) may not claim "
              f"{'an unoffered item' if addressed is None else 'an offer to ' + addressed}")
        return 4
    if a.dry_run:
        print(f"[dry-run] claim {key}:{verb or '?'} by {by}")
        return 0
    role = spec.role(by) if spec else None
    ev = led.append(by, "claim", item=key, verb=verb or a.verb, base=a.base,
                    src=a.src or ("offer" if addressed else "board"),
                    session=(role.session if role else ""), _push=False)
    pushed = sync_push(led.root) if led.sync else True
    led.pull()
    view = View(led, spec)
    w = view.winner(key)
    if w is not None and w["by"] != by:
        led.append(by, "release", item=key, kind="lost-race",
                   reason=f"{w['by']} landed first [{w['id']}]")
        print(f"CLAIM-LOST {key}: {w['by']} landed first; released (lost-race)")
        return 4
    print(f"claimed {key}:{verb or a.verb or '?'} by {by} [{ev['id']}]"
          + ("" if pushed else " (push pending: run `shoal sync`)"))
    return 0


@_guard
def cmd_release(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    by = _writer(a, spec, "slug", "")
    led.pull()
    view = View(led, spec)
    key = item_key(a.item)
    if not any(c["by"] == by for c in view.active(by) if item_key(c["item"]) == key) and a.kind != "decline":
        print(f"note: {by} holds no live claim on {key}; recording the {a.kind} anyway")
    to = getattr(a, "to", "") or ""
    if to:
        if a.kind != "handoff":
            print("ERROR: --to is only for --kind handoff (hand your own claim to a named role)")
            return 1
        if spec is not None and spec.role(to) is None:
            print(f"ERROR: --to {to!r} is not a role in {spec.sid}")
            return 1
        if not any(item_key(c["item"]) == key for c in view.active(by)):
            print(f"ERROR: {by} holds no live claim on {key}; only the holder can hand it off")
            return 1
    if a.dry_run:
        print(f"[dry-run] release {key} kind={a.kind} by {by}" + (f" -> offered to {to}" if to else ""))
        return 0
    ev = led.append(by, "release", item=key, kind=a.kind, reason=a.reason, retry=a.retry, to=to or None,
                    prio=(int(a.prio) if to and getattr(a, "prio", 0) else None))
    for sender, text in (view.decline_mail(by, [(key, a.reason or "")]) if a.kind == "decline" else []):
        led.append(by, "msg", to=sender, kind="info", text=text)
    if to:
        print(f"handed {key} to {to} (an implicit offer; {to} claims it at its next boundary, woken if idle)")
    print(f"released {key} ({a.kind}) by {by} [{ev['id']}]")
    return 0


def open_in_digest(spec: ShoalSpec | None, key: str) -> str:
    """The digest's time when its last read had this issue open, else "" (no read here: the digest is at most
    DIGEST_MAX_AGE_MIN old, and a done just after the merge that closed the issue may still see it open)."""
    if spec is None:
        return ""
    try:
        import digest
        doc = digest.load(spec.sid) or {}
    except Exception:  # noqa: BLE001 - a note never fails a done
        return ""
    for name, it in (doc.get("items") or {}).items():
        if item_key(name) == key and it.get("kind") == "issue" and it.get("state") == "OPEN":
            return f"as of {doc.get('generated_utc', '?')}"
    return ""


@_guard
def cmd_done(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    by = _writer(a, spec, "slug", "")
    led.pull()
    key, verb = split_item(a.item)
    part = done_is_part(verb, a.part, a.close)
    others = [] if part or a.close else View(led, spec).others_on(key, by)
    if others:
        print(f"ERROR: this done would end {key} for another role: {', '.join(others)}. If only your share is finished: --part. "
              f"If the whole item is: --close (nothing written)")
        return 3
    if a.dry_run:
        print(f"[dry-run] done {key}:{verb} by {by}{' (own share only)' if part else ''}")
        return 0
    ev = led.append(by, "done", item=key, verb=verb, kind=a.kind or verb, url=a.url, sha=a.sha, note=a.note,
                    part=part or None)
    if part:
        print(f"done {fmt_item(ev)} by {by} [{ev['id']}]: your share only, {key} stays open for the others "
              f"(--close ends it for every role)")
        return 0
    print(f"done {fmt_item(ev)} by {by} [{ev['id']}] (reconcile verifies against GitHub)")
    still = open_in_digest(spec, key)
    if still:
        # measured 2026-11-17: a done for one slice of an issue that stayed open refused every later slice to every lane
        print(f"NOTE: the board digest ({still}) shows {key} still OPEN. A done closes the item for every lane: if your "
              f"PR only advanced it (one slice of several), the next slice cannot be claimed until the maintainer "
              f"offers it again; record a slice with --part instead")
    return 0


@_guard
def cmd_msg(a) -> int:
    path = getattr(a, "text_file", "")
    if path:
        try:
            a.text = msg_text.read(path)
        except (OSError, UnicodeDecodeError) as e:
            print(f"ERROR: --text-file {path}: {e} (nothing written)")
            return 1
    if path and not a.text.strip():
        print(f"ERROR: --text-file {path} holds no text (nothing written)")
        return 1
    over = "" if getattr(a, "long", False) else msg_text.oversize(a.text)
    if over:
        # the text itself is not printed: a slip may have put something into it that belongs in no log either
        print(f"ERROR: the text is {over} (nothing written). Was command output meant to be in it? Backticks and $( ) "
              "inside double quotes run in your shell: write the text to a file and pass --text-file <path>. Put long "
              "results in a document or an issue and send its link; --long sends the text as it is")
        return 1
    spec = _spec(a)
    led = _ledger(a, spec)
    by = _writer(a, spec, allow_ext=True)
    if by.startswith("ext:"):
        # a standalone session outside the group (maintainer-sanctioned cross-session mail): plain mail to one
        # role or the user, never a broadcast, a wake or an ask, and never authorization for anything
        if a.to == "*" or getattr(a, "wake", False) or a.kind not in ("", "info", "note"):
            print("ERROR: an outside seat (ext:<name>) may send plain mail to one role or user: no broadcast, "
                  "--wake or special kind")
            return 1
    to_ext = bool(EXT_RE.match(a.to or "")) and len(a.to) <= 36
    if to_ext and (getattr(a, "wake", False) or a.kind not in ("", "info", "note", "ack")):
        # an outside seat is reached by plain mail it reads with `show --slug ext:<name>`: a reply, never a wake
        print("ERROR: mail to an outside seat (ext:<name>) is plain: no --wake or special kind")
        return 1
    if by == a.to:
        # `--by` defaults to user, so a role that leaves it out and writes to user signs as the maintainer writing to
        # themselves (2026-11-15: fts-core's ack of a request read `user -> user`, a self-loop in the lattice)
        print(f"ERROR: a message from {by} to {by}: a role signs its own mail with --by <its slug>")
        return 1
    if by == "user" and getattr(a, "re", "") and spec is not None:
        # a request from one role to another is acked by its recipient, never by the maintainer's name: an ack signed
        # `--by user` is not counted (health kept chasing it and paged), and it reads as the maintainer speaking
        # (2026-12-11: jlens-research acked looped-lens's R9700 order as `user` from its OpenCode session, whose shell
        # does not tell shoal which role runs it)
        req = next((m for m in View(led, spec).msgs if m.get("id") == a.re), None)
        if req and req.get("kind") == "request" and spec.role(req.get("to") or "") is not None:
            print(f"ERROR: {a.re} is {req['by']}'s request to {req['to']}: only {req['to']} acks it, signed "
                  f"`--by {req['to']}` (`--by user` is the maintainer's own words, never a role's reply) (nothing written)")
            return 1
    if spec is not None and a.to not in ("*", "user") and not to_ext and spec.role(a.to) is None:
        print(f"ERROR: unknown target {a.to!r} (roles: {[r.slug for r in spec.roles]}, or * / user)")
        return 1
    if a.kind == "request":
        target = spec.role(a.to) if spec is not None else None
        if target is None or not target.session or by == a.to:
            print("ERROR: a request needs one live role as its recipient, distinct from its sender; "
                  "use queue --ask for the maintainer, or an offer/handoff for project work")
            return 1
    if a.dry_run:
        print(f"[dry-run] msg {by}->{a.to} [{a.kind}] {a.text[:80]}")
        for line in _answer_notes(spec, led, {"by": by, "to": a.to, "kind": a.kind, "wake": getattr(a, "wake", False), "text": a.text}):
            print(line)
        return 0
    ev = led.append(by, "msg", to=a.to, text=a.text, kind=a.kind, re=a.re,
                    ack=(True if a.ack or a.kind == "request" else None),
                    wake=(True if getattr(a, "wake", False) else None))
    print(f"msg {by}->{a.to} [{a.kind}] [{ev['id']}]")
    target = spec.role(a.to) if spec is not None and a.to not in ("*", "user") and not to_ext else None
    if target is not None and by == "user":
        # a reply to its asks: this host's card shows it answered on its next refresh, before the status is rebuilt
        try:
            ui_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
            if ui_dir not in sys.path:
                sys.path.insert(0, ui_dir)
            import ui_status
            ui_status.note_reply(spec.sid, target.slug, ev)
        except Exception:  # noqa: BLE001 - a display hint never fails a message
            pass
    if a.to == "*" and getattr(a, "wake", False) and by == "user" and spec is not None:
        # broadcast: every role's watcher delivers a user --wake msg; a role whose watcher is dead gets it
        # through the quorum's adapter instead (a direct wake)
        from health import request_wake, watcher_alive
        from roles import is_local
        for r in spec.roles:
            # a remote role's watcher runs on its own host: its sidecar is not here to check
            if r.session and is_local(r, spec) and not watcher_alive(spec.sid, r.slug)[0]:
                print(f"wake via {request_wake(spec, r.slug, 'user message ' + ev['id'] + ': ' + a.text, 'user-msg')} "
                      f"({r.slug}'s ledger-watch is not running)")
    if target is not None and getattr(a, "wake", False) and by == "user" and target.session:
        _wake_fallback(spec, target, ev)
    for line in _answer_notes(spec, led, ev):
        print(line)
    hint = _gpu_wait_hint(spec, led, target, by, a.kind)
    if hint:
        print(hint)
    for note in (_item_mail_note(spec, led, target, by, ev), _unlinked_note(spec, led, target, by, ev)):
        if note:
            print(note)
    return 0


def _unlinked_note(spec, led, target, by: str, ev: dict) -> str:
    """A role's message to another that leaves requests of that role open with it: linked to nothing, or to another
    message. If it answers one of them, nothing says so, and the request is chased on (2026-12-16: a lead answered its
    peers' requests in plain messages, and they stayed open; 2026-12-27: one answer to two requests, linked to a third
    message, cost its role a wake). Names them, so that the link costs one short ack. '' when there is nothing to say."""
    if target is None or by in ("user",) + SYSTEM_WRITERS:
        return ""
    try:
        open_ = [m for m in View(led, spec).unacked_to(by) if m.get("by") == target.slug and m["id"] != ev.get("re")]
    except Exception:  # noqa: BLE001 - a note never fails a message
        return ""
    if not open_:
        return ""
    ids = ", ".join(m["id"] for m in open_[-5:]) + (f" and {len(open_) - 5} older" if len(open_) > 5 else "")
    return (f"note: {target.slug} still has {len(open_)} request(s) open with you ({ids}), and this message links to "
            f"{'another one' if ev.get('re') else 'none'}. "
            f"If it answers one, close it: `msg --to {target.slug} --kind ack --re <id> --text answered`.")


def _item_mail_note(spec, led, target, by: str, ev: dict) -> str:
    """What a role's msg that names an item does not do: hand that item over (FM-4, measured 2026-10-08: a lane
    delegated seven items to an assigned reviewer by mail). Plain mail does not wake the target either. A request with
    an ack does, and so does any msg to a role whose session-blocked wait names the sender: there the note is only for
    a target that cannot claim the item itself, and it does not say "mail" (measured 2026-12-16: a lead was told that
    its request woke no one while both roles started within two minutes). '' when there is nothing to say."""
    if target is None or by in ("user",) + SYSTEM_WRITERS or not re.search(r"#\d+", ev.get("text") or ""):
        return ""
    wakes = ev.get("kind") == "request" and bool(ev.get("ack"))
    if not wakes:
        try:
            from ledger_watch import holder_mail_wakes
            wakes = holder_mail_wakes(View(led, spec), target.slug, ev)
        except Exception:  # noqa: BLE001 - a note never fails a message
            pass
    if wakes and target.fill == "self":
        return ""
    takes = f"as fill={target.fill} it can take only items offered or handed to it"
    if wakes:
        head = f"note: this wakes {target.slug} between turns, but hands over no item: {takes}"
    else:
        head = (f"note: this is mail. {target.slug} reads it at its next `next`; it is not woken by it"
                + (" (workwake)" if (spec.features or {}).get("workwake") else "")
                + (f", and {takes}" if target.fill != "self" else ""))
    return (head + f". To pass an item you hold: `release --item <repo#n> --kind handoff --to {target.slug}` (wakes it, "
            f"and it may claim). An item you do not hold needs a user offer: record an ask.")


def _gpu_wait_hint(spec, led, target, by: str, kind: str) -> str:
    """A one-line hint when a role's plain mail goes to a role in a research wait: that mail wakes nothing, so a notice
    that a resource it waits on is free should be a request with an ack, which wakes it between turns (measured
    2026-12-02: a peer's mail saying a GPU was free sat about 4 h beside a role waiting on another reservation). No
    behaviour changes: the mail is sent as written. '' when there is nothing to say."""
    if target is None or by in ("user",) + SYSTEM_WRITERS or kind not in ("", "info", "note"):
        return ""
    try:
        from state import RESEARCH_SUBS
        st = View(led, spec).role_state(target.slug) or {}
    except Exception:  # noqa: BLE001 - a hint never fails a message
        return ""
    if st.get("state") != "waiting" or st.get("sub") not in RESEARCH_SUBS:
        return ""
    return (f"hint: {target.slug} is in a {st.get('sub')} wait, and plain mail does not wake it. If this says a "
            f"resource it waits on is free, send it as `msg --kind request --ack`, which wakes it between turns.")


def _wake_fallback(spec: ShoalSpec, target, ev: dict) -> None:
    """The role's ledger-watch delivers a user --wake msg; with that watcher dead nothing would, so the wake goes
    through the same adapter the health quorum uses (measured 2026-10-08: an operator wake to a role whose watcher had
    died a day earlier reached no one)."""
    from health import request_wake, watcher_alive
    from roles import host_of, is_local
    if not is_local(target, spec):
        print(f"{target.slug} runs on {host_of(target, spec)}: its own watcher delivers this --wake at its next tick")
    elif not watcher_alive(spec.sid, target.slug)[0]:
        print(f"wake via {request_wake(spec, target.slug, 'user message ' + ev['id'] + ': ' + ev.get('text', ''), 'user-msg')} "
              f"({target.slug}'s ledger-watch is not running)")


def _answer_notes(spec: ShoalSpec | None, led: Ledger, msg: dict) -> list[str]:
    """What becomes of your answer to a role's asks (a woken `re ask` message; the Asks dialog shows these lines): each
    line that names no ask the role has now, and, for a Claude role at an open question, whether its watcher closes
    that question to deliver it or why the answer waits. Measured 2026-11-25: an answer sat undelivered behind the role's
    own question, and nothing said so."""
    import ask_answers
    target = spec.role(msg["to"]) if spec is not None and msg.get("by") == "user" and msg.get("wake") else None
    if target is None:
        return []
    asks = list((View(led, spec).current_queue(target.slug) or {}).get("asks") or [])
    rs = ask_answers.resolve(msg.get("text", ""), asks)
    out = [f"note: `{ask_answers.name(r)}` names none of {target.slug}'s asks now"
           + (f" (ask {r['now']} opens the same, but its text has changed)" if r["how"] == "reworded" else
              " alone (it opens several)" if r["how"] == "ambiguous" else "") + f": {target.slug} is told not to guess"
           for r in rs if r["how"] in ("gone", "reworded", "ambiguous")]
    if not rs or target.ecosystem != "claude":
        return out
    try:
        ui_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
        if ui_dir not in sys.path:
            sys.path.insert(0, ui_dir)
        import ledger_watch
        import ui_status
        # the listing every card on this host shares (at most a few seconds old): a dialog's call is short
        if not (ui_status.live_turn(spec.sid, target.slug) or {}).get("prompt"):
            return out
        why = ("it names none of its asks by id or words" if not ledger_watch.is_answer(msg, target.slug, asks) else
               ledger_watch.question_stays(spec, target, target.session))
    except Exception:  # noqa: BLE001 - a note never fails a message
        return out
    return out + [f"note: {target.slug}'s session is at an open question: " + (
        f"this waits until the question is answered in its chat ({why})" if why else
        "its watcher closes the question at its next tick and resumes the turn with this answer")]


def _refusals(rows: list[tuple[str, str, str]], dry_run: bool) -> bool:
    """Print one `REFUSED <item>: <reason>` line per refused item (and, in a dry run, `OK <item>: <plan>` for the
    rest), so a caller can mark each row. True when anything was refused: then nothing is written."""
    for verdict, item, why in rows:
        if verdict == "REFUSED" or dry_run:
            print(f"{verdict} {item}: {why}")
    return any(r[0] == "REFUSED" for r in rows)


@_guard
def cmd_queue_order(a) -> int:
    """The maintainer reorders a role's next items. shoal never writes a role's queue: this is a woken request the
    role applies with its own `queue --next` and acks, chased like any request (`unacked-work`). Each item is checked
    here, so the role is never handed an order it cannot follow; a later order replaces a pending one."""
    from ledger import queue_next_max
    spec = _spec(a)
    led = _ledger(a, spec)
    led.pull()
    view = View(led, spec)
    role = spec.role(a.to) if spec is not None else None
    if role is None:
        print(f"ERROR: unknown role {a.to!r}" + (f" (roles: {[r.slug for r in spec.roles]})" if spec else ""))
        return 1
    if not role.session:
        print(f"ERROR: {a.to} has no live session to apply an order")
        return 1
    items = [x.strip() for x in (a.next or "").split(",") if x.strip()]
    q = view.current_queue(a.to) or {}
    active = item_key(q["active"]) if q.get("active") else ""
    held = {item_key(c["item"]) for c in view.active(a.to)}
    offered = {item_key(o["item"]) for o in view.queue(a.to)}
    listed = {item_key(x) for x in (q.get("next") or [])}
    others = {k: ", ".join(sorted({o["to"] for o in os_ if o["status"] == "open" and o["to"] not in (a.to, "*")}))
              for k, os_ in view.by_item.items()}
    cap = queue_next_max(spec)
    rows, seen = [], set()
    for n, it in enumerate(items, 1):
        key = item_key(it)
        w = view.winner(key)
        if key in seen:
            rows.append(("REFUSED", it, "listed twice"))
        elif n > cap:
            rows.append(("REFUSED", it, f"past the group's next_max ({cap})"))
        elif key == active:
            rows.append(("REFUSED", it, "it is the active item; next lists what follows it"))
        elif key in view.done:
            rows.append(("REFUSED", it, f"done by {view.done[key]['by']}"))
        elif w is not None and w["by"] != a.to:
            rows.append(("REFUSED", it, f"held by {w['by']}; transfer it first"))
        elif key not in offered and others.get(key):
            rows.append(("REFUSED", it, f"offered to {others[key]}; transfer it first"))
        elif key in held:
            rows.append(("OK", it, f"held by {a.to}, position {n}"))
        elif key in offered:
            rows.append(("OK", it, f"offered to {a.to}, position {n}; claimed when reached"))
        elif key in listed or role.fill == "self":
            rows.append(("OK", it, f"{'in its queue' if key in listed else 'a board item it may claim'}, position {n}"))
        else:
            rows.append(("REFUSED", it, f"not held by or offered to {a.to} (fill={role.fill}); offer it first"))
        seen.add(key)
    if _refusals(rows, a.dry_run):
        return 1
    csv = ",".join(items)
    if a.dry_run:
        print(f"[dry-run] queue-order to {a.to}: next={csv or '(none)'}; a woken request it applies and acks")
        return 0
    why = f": {a.note}" if a.note else ""
    text = (f"QUEUE ORDER from the maintainer{why}: set your next items to {csv or '(none)'}, in that order, and keep "
            f"your active item. Write it now with `queue --shoal {spec.sid} --slug {a.to} --next '{csv}'`, then ack "
            f"with `msg --kind ack --to user --re <this request's id>`. An item you do not hold yet you claim when you reach it.")
    ev = led.append("user", "msg", to=a.to, kind="request", ack=True, wake=True, order=items, note=a.note or None,
                    text=text)
    print(f"queue-order to {a.to}: next={csv or '(none)'} [{ev['id']}] (woken to apply and ack it)")
    _wake_fallback(spec, role, ev)
    return 0


@_guard
def cmd_transfer(a) -> int:
    """Move an item to another role. A withdraw never ends a claim, so an item a role holds moves only when its holder
    releases it: the holder gets a woken request to hand it off (`release --kind handoff --to`, the implicit offer to
    the target), and a `transfer` record tracks it until that release lands (View.transfers). An item that is only
    offered moves at once: its offers are withdrawn and it is offered to the target."""
    spec = _spec(a)
    led = _ledger(a, spec)
    led.pull()
    view = View(led, spec)
    target = spec.role(a.to) if spec is not None else None
    if target is None:
        print(f"ERROR: unknown role {a.to!r}" + (f" (roles: {[r.slug for r in spec.roles]})" if spec else ""))
        return 1
    key, verb = split_item(a.item)
    key = item_key(key)
    w = view.winner(key)
    holder = spec.role(w["by"]) if w is not None else None
    offers = [o for o in view.by_item.get(key, []) if o["status"] in ("open", "claimed") and o["to"] != a.to]
    prio = int(a.prio)
    if key in view.done:
        why = f"done by {view.done[key]['by']}"
    elif target.fill == "none":
        why = f"{a.to} has fill=none and never claims"
    elif w is not None and w["by"] == a.to:
        why = f"already held by {a.to}"
    elif w is not None and (holder is None or not holder.session):
        why = f"held by {w['by']}, which has no live session to hand it over"
    elif w is None and not offers:
        why = "nobody holds it or is offered it; offer it instead"
    else:
        why = ""
    plan = (f"{w['by']} is asked to hand it to {a.to} (prio {prio})" if w is not None
            else f"withdrawn from {', '.join(sorted({o['to'] for o in offers}))}, offered to {a.to} (prio {prio})")
    if _refusals([("REFUSED", a.item, why) if why else ("OK", a.item, plan)], a.dry_run):
        return 1
    if a.dry_run:
        print(f"[dry-run] transfer {key} to {a.to}: {plan}")
        return 0
    note = f": {a.note}" if a.note else ""
    for to in sorted({o["to"] for o in offers}):
        led.append("user", "withdraw", item=key, to=to, reason=f"transfer to {a.to}{note}")
    req = None
    if w is not None:
        text = (f"TRANSFER {key} to {a.to} (the maintainer{note}): hand it over with `release --shoal {spec.sid} --slug "
                f"{w['by']} --item {key} --kind handoff --to {a.to} --prio {prio}` (checkpoint first if it is your "
                f"active item), drop it from your queue, then ack with `msg --kind ack --to user --re <this request's id>`.")
        rq = led.append("user", "msg", to=w["by"], kind="request", ack=True, wake=True, text=text)
        req = rq["id"]
        _wake_fallback(spec, holder, rq)
    elif not any(o["status"] == "open" and o["to"] == a.to for o in view.by_item.get(key, [])):
        led.append("user", "offer", to=a.to, item=f"{key}:{verb}" if verb else key, prio=prio,
                   note=f"transfer{note}", src="user")
    src = w["by"] if w is not None else ",".join(sorted({o["to"] for o in offers}))
    ev = led.append("user", "system", event="transfer", item=key, to=a.to, prio=prio, req=req, note=a.note or None,
                    **{"from": src})
    print(f"transfer {key} to {a.to}: {plan} [{ev['id']}]" + (" (pending the holder's handoff)" if req else ""))
    return 0


def _candidates(spec: ShoalSpec | None, view: View, slug: str, limit: int = 3):
    if spec is None:
        return []
    role = spec.role(slug)
    if role is None or role.fill != "self":
        return []
    from sources import candidates
    return candidates(spec.sources, role.scope, view.taken() | view.offered_open(),
                      set(view.declined(slug)), limit=limit)


@_guard
def cmd_show(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    if not a.no_pull:
        led.pull()
    view = View(led, spec)
    from heartbeat import age_min, hb_path
    import retire_hooks
    if a.json:
        out = {"shoal": a.sid, "roles": {}}
        for r in (spec.roles if spec else []):
            out["roles"][r.slug] = {"state": view.role_state(r.slug), "active": view.active(r.slug),
                                    "queue": view.queue(r.slug), "last_done": view.last_done(r.slug)}
        out["contested"] = view.contested
        out["violations"] = [(e, w) for e, w in view.violations]
        failed_hooks = retire_hooks.operator_failures(led)
        if failed_hooks:
            out["retire_hooks"] = failed_hooks
        print(json.dumps(out, default=str, indent=1))
        return 0
    retire_hooks.print_warnings(led)
    if a.slug:
        cands = None
        if a.board:
            try:
                cands = _candidates(spec, view, a.slug, limit=5)
            except Exception as exc:  # noqa: BLE001
                cands = []
                print(f"(board unavailable: {exc})")
        print(render_role(view, a.slug, cands, age_min(hb_path(a.sid, a.slug))))
        role = spec.role(a.slug) if spec else None
        if role is not None:
            try:  # a handover deferral (context.py `defer`): the active one, else the last one and how it ended
                import context as _ctx
                line = _ctx.deferral_line(spec, role)
                if line:
                    print(line)
            except Exception:  # noqa: BLE001 - `show` never fails on an advisory
                pass
        return 0
    if spec is None:
        print("show --spec needs a spec for the table; give --slug for one role")
        return 1
    hb = {r.slug: age_min(hb_path(a.sid, r.slug)) for r in spec.roles}
    cf = None
    if a.board:
        def cf(slug):  # noqa: E306
            try:
                return _candidates(spec, view, slug, limit=3)
            except Exception:
                return []
    print(render_all(view, spec, cf, hb))
    n = unpushed(led.root)
    if n:
        print(f"\n(unpushed ledger commits on this host: {n} — `shoal sync --shoal {a.sid}`)")
    return 0


@_guard
def cmd_fill(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    led.pull()
    view = View(led, spec)
    role = spec.role(a.slug) if spec else None
    if role is None or role.fill != "self":
        print(f"{a.slug} is not a self-filling role (fill={getattr(role, 'fill', '?')}); nothing to fill")
        return 1
    if view.queue(a.slug) and not a.force:
        print(f"{a.slug} still has {len(view.queue(a.slug))} offered item(s); self-fill applies to an empty queue "
              "(pass --force to list candidates anyway)")
        return 0
    cands = _candidates(spec, view, a.slug, limit=a.limit)
    from sources import closed_notes
    for line in closed_notes(spec.sources):
        print(line)
    if not cands:
        print("no eligible board candidates (all taken, declined, closed, or out of scope)")
        return 0
    for c in cands:
        print(f"{c['pos']:3d} {c['item']}:{c['verb']}  {c['title'][:70]}  {c['url']}")
    if a.claim_top:
        c = cands[0]
        a.item, a.base, a.src, a.verb = f"{c['item']}:{c['verb']}", "", "board", c["verb"]
        return cmd_claim(a)
    return 0


@_guard
def cmd_sync(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    ok = sync_pull(led.root)
    n = unpushed(led.root)
    pushed = sync_push(led.root) if n else True
    print(f"pull {'ok' if ok else 'FAILED (offline?)'}; unpushed before: {n}; push {'ok' if pushed else 'FAILED'}")
    return 0 if ok and pushed else 2


@_guard
def cmd_ledger_init(a) -> int:
    spec = ShoalSpec.load(a.spec)
    if not spec.ledger:
        spec.ledger = {"repo": a.repo or DEFAULT_LEDGER["repo"],
                       "dir": a.ledger_dir or DEFAULT_LEDGER["dir"]}
    elif a.repo and not spec.ledger.get("repo"):
        spec.ledger["repo"] = a.repo
    root = a.ledger_dir or spec.ledger_dir
    if not spec.ledger.get("repo") and not os.path.isdir(os.path.join(root, ".git")):
        print(f"ledger-init: no ledger repo and no clone at {root}: pass --ledger-repo URL (or set "
              "`ledger_repo` in the host config / SHOAL_LEDGER_REPO)")
        return 1
    if a.dry_run:
        print(f"[dry-run] ledger for {spec.sid}: clone {spec.ledger.get('repo')} at {root}, "
              f"create shoals/{spec.sid}/ledger/, snapshot spec, write ledger into {a.spec}")
        return 0
    ensure_clone(root, spec.ledger["repo"])
    added = ensure_gitignore(root)  # also on an existing ledger: a clone made before this rule
    if added:
        print(f"{root}/.gitignore: added {', '.join(added)}")
    for path in ensure_gitattributes(root):
        print(f"{path}: append-only writer files merge by union")
    led = Ledger(spec.sid, root=root, sync=not a.no_sync)
    if led.exists() and not a.force:
        print(f"ledger already exists at {led.ldir} (pass --force to re-snapshot the spec)")
    else:
        led.pull()
        led.init(spec.snapshot(), note=f"init from {a.spec}")
        print(f"initialized {led.ldir}")
    if a.force:
        led.snapshot_spec(spec.snapshot(), push=not a.no_sync)
    if led.sync:
        sync_push(root)
    spec.save(a.spec)
    print(f"spec {a.spec} now carries ledger={spec.ledger}")
    return 0


@_guard
def cmd_ledger_lint(a) -> int:
    spec = _spec(a)
    led = _ledger(a, spec)
    if not a.no_pull:
        led.pull()
    view = View(led, spec)
    findings = lint(view)
    if not findings:
        print(f"ok: {len(led.events())} events, no violations, no contested claims")
        return 0
    rc = 0
    for code, msg in findings:
        print(f"{code} {msg}")
        if code.startswith("E"):
            rc = 1
    return rc


def add_parsers(sub: argparse._SubParsersAction) -> None:
    def common(p, slug=False, by=False):
        config.add_id_arg(p, required=True)
        p.add_argument("--spec", default="")
        p.add_argument("--ledger-dir", default="")
        p.add_argument("--no-sync", action="store_true", help="local clone only (tests/offline)")
        p.add_argument("--dry-run", action="store_true")
        if slug:
            p.add_argument("--slug", required=True, help="the role acting")
        if by:
            p.add_argument("--by", default="", help="writer: user (the default outside a role's session) or a role "
                                                    "slug; required inside a role's session")

    p = sub.add_parser("offer", help="put work on a role's queue (user only)")
    common(p, by=True)
    p.add_argument("--to", required=True, help="role slug or * (pool)")
    p.add_argument("--item", required=True, help="repo#n:verb")
    p.add_argument("--base", default="", help="repo@sha the item is valid against")
    p.add_argument("--prio", type=int, default=DEFAULT_PRIO, help="lower runs sooner (default 50)")
    p.add_argument("--note", default="")
    p.add_argument("--src", default="", help="user|board|peer (default: the writer)")
    p.add_argument("--now", action="store_true",
                   help="wake the target even while it is busy (honoured for user offers)")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_offer)

    p = sub.add_parser("withdraw", help="take an offer back")
    common(p, by=True)
    p.add_argument("--item", required=True)
    p.add_argument("--to", default="")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_withdraw)

    p = sub.add_parser("dismiss", help="clear a role's needs-you until something new is raised, or a standalone seat's "
                       "finished reply until its next one; it stays as it is, and health is unchanged")
    config.add_id_arg(p, default="")
    p.add_argument("--spec", default="")
    p.add_argument("--ledger-dir", default="")
    p.add_argument("--no-sync", action="store_true", help="local clone only (tests/offline)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--role", default="", help="with --shoal: the role")
    p.add_argument("--session", default="", help="instead: a saved standalone seat (label, job or session id)")
    p.add_argument("--undo", action="store_true", help="show it as needing you again, if it still does")
    p.set_defaults(func=cmd_dismiss)

    p = sub.add_parser("claim", help="own an item (first landed wins)")
    common(p, slug=True)
    p.add_argument("--item", required=True, help="repo#n:verb")
    p.add_argument("--base", default="")
    p.add_argument("--verb", default="")
    p.add_argument("--src", default="")
    p.set_defaults(func=cmd_claim)

    p = sub.add_parser("release", help="give an item up (decline|blocked|handoff|lost-race)")
    common(p, slug=True)
    p.add_argument("--item", required=True)
    p.add_argument("--kind", required=True, choices=("decline", "blocked", "handoff", "lost-race"))
    p.add_argument("--to", default="", help="handoff only: the role that should take your claim (an implicit offer)")
    p.add_argument("--prio", type=int, default=0, help="handoff only: the implicit offer's priority (default 20)")
    p.add_argument("--reason", default="")
    p.add_argument("--retry", default="", help="condition under which to retry")
    p.set_defaults(func=cmd_release)

    p = sub.add_parser("done", help="record completion (reconcile verifies against GitHub)")
    common(p, slug=True)
    p.add_argument("--item", required=True, help="repo#n:verb")
    p.add_argument("--kind", default="")
    p.add_argument("--url", default="")
    p.add_argument("--sha", default="")
    p.add_argument("--note", default="")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--part", action="store_true", help="your share only: the item stays open for the others (the default "
                                                       "for `:review`)")
    g.add_argument("--close", action="store_true", help="ends the item for every role: a `:review`, or an item another role holds or was offered")
    p.set_defaults(func=cmd_done)

    p = sub.add_parser("msg", help="message a role, everyone (*), or the user")
    common(p, by=True)
    p.add_argument("--to", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", default="")
    g.add_argument("--text-file", default="", metavar="PATH",
                   help="read the text from a file (- for stdin), so that no shell reads it")
    p.add_argument("--long", action="store_true",
                   help=f"send a text over {msg_text.MAX_BYTES} bytes or {msg_text.MAX_LINES} lines")
    p.add_argument("--wake", action="store_true",
                   help="wake the target now (honoured only when sent by user; msgs are otherwise mail)")
    p.add_argument("--kind", default="info", help="request: operational response tracked by the health ladder; info: plain mail")
    p.add_argument("--re", default="", help="event id this answers (acks)")
    p.add_argument("--ack", action="store_true", help="ask the target to ack")
    p.set_defaults(func=cmd_msg)

    p = sub.add_parser("queue-order", help="the maintainer reorders a role's next items: a woken request it applies "
                                           "and acks")
    common(p)
    p.add_argument("--to", required=True, help="the role")
    p.add_argument("--next", required=True, help="comma list, in order (empty: no next items)")
    p.add_argument("--note", default="", help="why, for the role")
    p.set_defaults(func=cmd_queue_order)

    p = sub.add_parser("transfer", help="move an item to another role: an offer moves at once, a held item through "
                                        "its holder's handoff")
    common(p)
    p.add_argument("--item", required=True, help="repo#n[:verb]")
    p.add_argument("--to", required=True, help="the role that should get it")
    p.add_argument("--prio", type=int, default=DEFAULT_PRIO, help="lower runs sooner (default 50)")
    p.add_argument("--note", default="", help="why, for the roles")
    p.set_defaults(func=cmd_transfer)

    p = sub.add_parser("show", help="status table (all roles) or one role's view")
    common(p)
    p.add_argument("--slug", default="")
    p.add_argument("--board", action="store_true", help="include board candidates for self-fillers")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-pull", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("fill", help="board candidates for a self-filling role (optionally claim the top)")
    common(p, slug=True)
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--claim-top", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--item", default="")
    p.add_argument("--base", default="")
    p.add_argument("--verb", default="")
    p.add_argument("--src", default="")
    p.set_defaults(func=cmd_fill)

    p = sub.add_parser("sync", help="pull + push pending ledger commits")
    common(p)
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("ledger-init", help="create shoals/<id>/ in the ledger repo")
    p.add_argument("--spec", required=True)
    p.add_argument("--ledger-repo", "--repo", dest="repo", default="",
                   help="ledger repo url (default: config `ledger_repo`; required when that is empty)")
    p.add_argument("--ledger-dir", default="")
    p.add_argument("--force", action="store_true", help="re-snapshot the spec into an existing ledger")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_ledger_init)

    p = sub.add_parser("ledger-lint", help="violations, contested claims, missing verbs/bases")
    common(p)
    p.add_argument("--no-pull", action="store_true")
    p.set_defaults(func=cmd_ledger_lint)
