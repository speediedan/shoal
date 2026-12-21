#!/usr/bin/env python3
"""Brief builders: the exact first prompt each started session gets.

ONE brief shape for every role (`ledger_brief`). It names what is this role's own: its label, start document, queue size, fill
rule, command lines, watcher and grants. The rules themselves are the `shoal-protocol` skill's, and what `next` prints is not
said here too. Grants-needed items are extracted from the start document at brief time, so the doc is the only place they are
configured. Model/effort ride along as launch config.
"""
from __future__ import annotations

import os
import re

import config
from ledger import queue_next_max
from roles import ShoalSpec, Role, state_dir

SHOAL_CLI = config.cli()  # the command line every brief tells a session to run


def pid_proof(pidfile: str, sidecar: bool = False) -> str:
    """How a session proves a watcher pid: two separate commands, never `$(...)`. A session in
    manual permission mode combined them as `ps -p $(cat <pidfile>)`, and command substitution
    always needs the user's approval there (measured 2026-09-28)."""
    read = (f"`cat {pidfile}` and take the number on its `pid=` line" if sidecar
            else f"`cat {pidfile}` to read the pid")
    return (f"prove the pid with TWO separate commands: first {read}, then `ps -p <that number>`; never use "
            f"$(...) command substitution (it always needs a permission prompt)")


def watch_sidecar(sid: str, slug: str) -> str:
    return os.path.join(state_dir(sid), f"ledger-watch-{slug}.state")


def extract_grants(doc: str) -> list[str]:
    """Bullets under the doc's grants-needed heading (excludes Nones)."""
    try:
        text = open(doc).read()
    except OSError:
        return []
    m = re.search(r"^#+\s*grants-needed.*$", text,
                  flags=re.M | re.I)
    if not m:
        return []
    grants = []
    for line in text[m.end():].splitlines():
        if re.match(r"^#+\s", line):
            break
        b = re.match(r"^\s*-\s+(.+?)\s*$", line)
        if not b:
            continue
        item = b.group(1).strip()
        low = item.lower()
        if re.match(r"none\b", low) or low.startswith("upcoming:") \
                or low.startswith("pre-authorized") or low.startswith("standing:"):
            continue  # recorded, never asked: Nones, UPCOMING, PRE-AUTHORIZED, STANDING
        grants.append(item)
    return grants


def launch_config(role: Role) -> str:
    if not role.model and not role.effort:
        return ""
    return (f"\nLaunch config — model: {role.model or '(harness default)'}, "
            f"effort: {role.effort or '(default)'} (pace/depth knob; honored "
            f"natively where the harness supports it).")


def grants_block(role: Role, spec=None, view=None) -> str:
    needed = extract_grants(role.doc) if role.doc else []
    standing: list[str] = []
    live: list[dict] = []
    try:
        import grants as _g
        if spec is not None and _g.enabled(spec):
            if view is None:
                from ledger import Ledger, View
                led = Ledger(spec.sid, root=spec.ledger_dir or None, sync=False)
                view = View(led, spec) if led.exists() else None
            if view is not None:
                live = _g.grants_for(view, spec, role.slug)
                standing = _g.grants_lines(view, spec, role.slug)
                needed = [g for g in needed if not _g.covered(g, live)]
    except Exception:  # noqa: BLE001 - grants never break a brief; the ask remains
        standing, live = [], []
    out = ""
    if standing:
        out += "\n" + "\n".join(standing)
    if not needed:
        return out
    items = "\n".join(f"- {g}" for g in needed)
    if role.ecosystem in HEADLESS:
        # no question tool in a headless turn: the grants go on record, and the Asks view puts them to the maintainer
        return out + (
            "\nGRANTS NEEDED: record them first-person with `queue --ask`, one ask naming every item (the Asks view "
            "gives the maintainer a grant / defer / deny choice), and do only work no item gates until the answer "
            "arrives as mail. Ask only for what no standing grant above covers:\n" + items)
    return out + (
        "\nGRANTS NEEDED: before starting any work, ask the maintainer directly (first-person), all items in ONE question with "
        "a grant / defer / deny option on each. Ask only for what no standing grant above covers:\n" + items)


HEADLESS_INFO = {
    "muse": ("Muse", "muse exec"),
    "codex": ("Codex", "codex exec"),
    "google": ("Google Antigravity", "agy --input-format stream-json"),
}
HEADLESS = tuple(HEADLESS_INFO)  # turns are headless exec processes: no terminal, no question tool (watch_clause)


def watch_clause(role: Role, spec: ShoalSpec, arm: str, how_arm: str) -> str:
    """The WATCH instruction of the work-loop brief. Exec-per-wake roles (Muse, Codex, Google Antigravity)
    differ in three ways: shoal runs their watcher, their turns are headless processes (nobody answers a
    prompted question), and their session continues across turns as a durable file."""
    info = HEADLESS_INFO.get(role.ecosystem)
    if info is not None:
        hname, hcmd = info
        return (
            f"HEADLESS TURNS ({hname}): each of your turns is a `{hcmd}` process that shoal starts, one per wake, "
            "and your session continues across them. There is no terminal and nobody to answer a prompted "
            "question (the question tool is unavailable): never ask one; record each ask with `queue --ask` and the "
            "maintainer raises it. You never arm, re-arm or kill a ledger-watch: shoal runs your watcher "
            f"(`{SHOAL_CLI} ledger-watch ... --wake exec:<your-session-id>`), which starts your next turn when there "
            "is work and never while a turn runs; it needs no `--test` and no pid proof. A background process you "
            "start inside a turn does not outlive it unless it is a `job run` unit or a lease waiter: wait on those "
            "(`queue --wait .. --target job:..|lease:..`) and end the turn, and the watcher wakes you when the "
            "target resolves. ")
    return (f"WATCH (first act after reading): arm `{arm}` {how_arm}. To prove it runs, "
            f"{pid_proof(watch_sidecar(spec.sid, role.slug), sidecar=True)}. "
            + ("You have NO background commands: a `job wait` or any long poll in a turn keeps it open, and every wake queues "
               "behind it. " if role.ecosystem == "opencode" else ""))


def ask_clause(role: Role) -> str:
    """How this harness puts a decision to the maintainer. A role that can prompt raises question sets (`next` prints the
    steps as ASKS TO RAISE); a headless one leaves them recorded, and the viewer's Asks view shows each with its answer set
    (worker.ask_options). Either way an answer from that view comes back as mail, and `next` maps it to the ask it answers
    (ask_answers.next_lines)."""
    if role.ecosystem in HEADLESS:
        return ("ASKS: you never prompt. Record each decision you need with `queue --ask` (first-person: your role, the item, a "
                "PR's head SHA): the Asks view puts it to the maintainer with its answer set, so write the ask, not the "
                "options. Never clear a still-valid ask only to record it again. ")
    return ("ASKS: put a decision to the maintainer yourself, with the question tool, after recording it with `queue --ask`; "
            "run `next` first, and if it says USER OFFLINE only record it. ")


def arming(role: Role, spec: ShoalSpec) -> tuple[str, str]:
    """(--wake value, how to arm it) for a role's ledger-watch. opencode: a detached watcher that sends
    each wake. Claude: a detached watcher that delivers each wake directly (resume, or stop and resume an
    idle session), so no lane holds a background command (the harness kills those at 2 h at most, a turn
    per kill; maintainer-approved 2026-10-13). Claude under direct_wake `dead` (never stop a live worker):
    a background Bash command (exit), whose exit wakes the live session."""
    sid = spec.sid
    detached = ("setsid-detached (`setsid nohup <cmd> >>/tmp/" + sid + "/ledger-watch-" + role.slug
                + ".log 2>&1 < /dev/null &`, run once with the Bash tool, NOT as a background command and never "
                "the Monitor tool)")
    info = HEADLESS_INFO.get(role.ecosystem)
    if info is not None:
        return "exec:<your-session-id>", (f"run by shoal itself (not by you): a detached watcher that starts a "
                                          f"`{info[1]}` turn per wake")
    if role.ecosystem == "opencode":
        return "send:<your-session-id>", (detached + "; it sends each wake to your session id between your turns "
                                          "and keeps running, so it needs no re-arm after a wake (re-arming while it "
                                          "runs prints ALREADY ARMED); re-arm only if `next` or health says it is dead")
    from backends import direct_wake_mode
    # detached needs a way into a live idle session: direct_wake `idle` (stop and resume); under `dead`
    # alone it would hold a wake to a live idle session until its worker retired
    if direct_wake_mode(spec) == "idle":
        return "direct", (detached + "; between your turns each wake reaches you as your next prompt (your session "
                          "is resumed directly when it can take it), and "
                          "the watcher keeps running, so it needs no re-arm after a wake and is never killed at a "
                          "time limit (re-arming while it runs prints ALREADY ARMED); re-arm only if `next` or health "
                          "says it is dead")
    return "exit", ("with the Bash tool, run_in_background=true and timeout=7200000 (the 2 h maximum: the default "
                    "30 min kill costs you a turn every 30 min; no trailing `&`, never the Monitor tool, which expires "
                    "and costs a turn per expiry): it re-invokes you when it exits or is killed at that timeout, and a "
                    "kill is a wake: re-arm")


FILL_SENTENCE = {"self": "You fill your own queue: from offers first (by prio), then your digest/board candidates.",
                 "assigned": "You work only offers addressed to you (or `*`); you never pop the board.",
                 "none": "You never claim."}


def ledger_brief(role: Role, spec: ShoalSpec) -> str:
    """The one brief shape, whatever the ecosystem. Differences are data: fill mode, watcher, harness clauses."""
    sid = spec.sid
    wake, how_arm = arming(role, spec)
    arm = (f"{SHOAL_CLI} ledger-watch --shoal {sid} --slug {role.slug} --wake {wake} "
           f"--session <your-full-session-id> --interval 120")
    fill = FILL_SENTENCE.get(role.fill, "")
    if getattr(role, "aux", False):
        fill += " You are the RESIDUAL lane (aux): `next` prints an AUX line naming the lanes you stay out of."
    return (
        f"FIRST, load the `shoal-protocol` skill and follow it: its eleven rules bind you, and this brief adds only what is "
        f"yours. You are {role.label} in shoal {sid} (incarnation {spec.incarnation}). Read your start doc {role.doc} "
        f"(mission, current state, decisions, grants-needed, next; keep its `Last updated: <UTC>` line current), then the "
        f"skill's references `work-loop.md` and `watchers-and-waits.md`. You work through a QUEUE: one active item and up to "
        f"{queue_next_max(spec)} next items, declared by you in the ledger. {fill} "
        f"AT EVERY BOUNDARY read `{SHOAL_CLI} next --shoal {sid} --slug {role.slug}`, then write one `{SHOAL_CLI} queue "
        f"--shoal {sid} --slug {role.slug} --active <repo#n:verb> --next <a,b,c> [--done <item> --url <evidence>] "
        f"[--pass <item>:<class>[:suggest=<role>]] [--wait <sub> --holder <who> --target <kind:ref>] | --idle`, and go on in "
        f"the SAME turn. "
        f"{watch_clause(role, spec, arm, how_arm)}{ask_clause(role)}{h4_disciplines(role, spec)}").rstrip()


NO_BACKGROUND = HEADLESS + ("opencode",)  # no in-turn waiter can bring a verdict: it dies with the turn, or holds it open


def h4_disciplines(role: Role, spec: ShoalSpec) -> str:
    """The JOBS clause: the role's own `job run` line and how its harness gets the verdict; empty without `features.jobs`."""
    if not (getattr(spec, "features", {}) or {}).get("jobs"):
        return ""
    sid = spec.sid
    run = (f"JOBS: heavy work (rule 7) is `{SHOAL_CLI} job run --shoal {sid} --slug {role.slug} --name <short> --memory-gib <N> "
           f"-- <cmd>`; a CPU-only suite adds `--cpu-light --place auto --repo <your checkout>` after pushing its commit, so it "
           f"runs on the host that finishes it first; ")
    if role.ecosystem in NO_BACKGROUND:
        # an in-turn `job wait` dies with the exec process (measured 2026-11-18: a Codex role's three waiters each ended
        # `Failed (exit -1)`), and in opencode it holds the turn (2026-12-12: 8.8 h, every wake queued behind it)
        return run + ("then record `queue --wait local-ci --target job:<short>` and end your turn: your watcher wakes you with "
                      "the verdict. Never run `job wait` (or any waiter) inside a turn to wait for it. ")
    return run + (f"then follow it with `{SHOAL_CLI} job wait --shoal {sid} --slug {role.slug} --name <short>` as your "
                  f"background waiter: it is safe to re-arm and prints one JOB-VERDICT line. ")


def brief_for(role: Role, spec: ShoalSpec) -> str:
    body = ledger_brief(role, spec)
    try:
        import mcp_servers
        body += mcp_servers.brief_line(role, spec.sid)
    except Exception:  # noqa: BLE001 - a brief never fails on it
        pass
    try:
        import capability_board
        body += capability_board.brief_line(role, spec)
    except Exception:  # noqa: BLE001 - a brief never fails on it
        pass
    try:
        import sheets
        body += sheets.brief_line(role, spec.sid)
    except Exception:  # noqa: BLE001 - a brief never fails on it
        pass
    return body + launch_config(role) + grants_block(role, spec) + note_block(role)


def note_block(role: Role) -> str:
    """An operator's note for this one restart (`restart --note`, the Handoff dialog's restart note): set on the role for
    the run only, never saved with the spec."""
    note = str(getattr(role, "restart_note", "") or "").strip()
    return f"\n\n## A note from the operator for this restart\n\n{note}\n" if note else ""


if __name__ == "__main__":
    import sys
    print("\n".join(f"- {g}" for g in extract_grants(sys.argv[1])))

