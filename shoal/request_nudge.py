"""A request that waits for an ack, an own job that failed and one that a memory guard stopped are shown to a role in the
middle of a turn, beside the output of its next tool call.

A role between turns is woken for such a request at once, but one in a long turn read it only at its next boundary: of 2,190
answered requests in one group's eight days 12% waited over 10 minutes, and for the role with the longest turns one in ten
waited over 39. Warnings against an irreversible step have come too late that way. A job that fails while its role is in a turn
told nobody either (measured 2026-12-25: a GPU empty for 15 minutes; `ledger_watch.own_job_fail_notes`). A job that a guard
stopped leaves no exit code, so that rule never sees it, and its notice wakes only between turns (2026-12-30: three notices
waited behind a long turn or the role's own background shells while the role went on loading a full host).

Two halves meet in one small file on the role's host, `/tmp/<id>/nudge-<slug>`:
- the role's own ledger watcher writes it at each tick (`write`): the requests that ask for an ack, are unread and unanswered,
  the unread notices of a stopped job (`stops`), and the failed jobs it is given;
- a PostToolUse hook in the session's launch settings (`hook`) shows each once, and a request again every REPEAT_S while it is unread.
The hook costs one shell test of the file while there is nothing to show, needs no network, and never fails a tool call."""
from __future__ import annotations

import json
import os
import shlex
import sys
import time

REPEAT_S = 600
CLIP = 160
LIMIT = 5  # requests, and jobs, shown in one note
JOB = "job:"  # what a failed job's row id begins with; a message id is plain hex
STOP = "stop:"  # ... and a stopped job's, before the id of its notice
STOP_WORDS = ("GUARD-STOP", "HOST-OOM")  # how the notice of a job that was ended begins (slice_guard.notice_text)
STOP_CLIP = 320


def path(sid: str, slug: str) -> str:
    from roles import state_dir
    return os.path.join(state_dir(sid), f"nudge-{slug}")


def pending(view, sid: str, slug: str) -> list[dict]:
    """Requests to this role that ask for an ack and are neither read (the mail cursor) nor answered (a linked reply)."""
    from roles import mail_read_since
    since = mail_read_since(sid, slug)
    return [m for m in view.msgs_to(slug, since_ts=since)
            if m.get("kind") == "request" and m.get("ack") and m.get("to") == slug and m.get("by") != slug
            and m.get("ts", "") > since and not view.acknowledged(m)]


def stops(view, sid: str, slug: str, told=()) -> list[dict]:
    """The system's notices that a job of this role was stopped by a memory guard or the host's killer, neither read (the
    mail cursor) nor delivered as a wake (`told`: the ids the watcher has delivered)."""
    from roles import mail_read_since
    since = mail_read_since(sid, slug)
    return [m for m in view.msgs_to(slug, since_ts=since)
            if m.get("by") == "shoal" and m.get("to") == slug and m.get("ts", "") > since and m["id"] not in told
            and str(m.get("text") or "").startswith(STOP_WORDS)]


def write(view, sid: str, slug: str, failed: list[tuple[str, str, str]] = (), told=()) -> int:
    """The watcher's half: the file as it should read now, gone when nothing waits. Returns how many rows it has. `failed`:
    (run, end in UTC, text) of the role's own jobs that failed; `told`: see `stops`."""
    p = path(sid, slug)
    rows = ["\t".join((m["id"], m["ts"], m["by"], " ".join(str(m.get("text") or "").split())[:CLIP]))
            for m in pending(view, sid, slug)]
    rows += ["\t".join((STOP + m["id"], m["ts"], m["by"], " ".join(str(m["text"]).split())[:STOP_CLIP]))
             for m in stops(view, sid, slug, told)]
    rows += ["\t".join((JOB + run, end, slug, " ".join(text.split()))) for run, end, text in failed]
    if not rows:
        for f in (p, p + ".shown"):
            if os.path.exists(f):
                os.remove(f)
        return 0
    new = "\n".join(rows) + "\n"
    try:
        with open(p, encoding="utf-8") as fh:
            if fh.read() == new:
                return len(rows)
    except OSError:
        pass
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(new)
    os.replace(tmp, p)
    return len(rows)


def hook(sid: str, slug: str) -> dict:
    """The `hooks` part of a Claude session's launch settings. The shell's test comes first: python starts only when
    something waits."""
    p = shlex.quote(path(sid, slug))
    cmd = f"[ -s {p} ] || exit 0; exec python3 {shlex.quote(os.path.abspath(__file__))} {shlex.quote(sid)} {shlex.quote(slug)}"
    return {"PostToolUse": [{"hooks": [{"type": "command", "command": cmd, "timeout": 5}]}]}


def add_to_flags(flags: list[str], hooks: dict | None) -> list[str]:
    """The launch options with these hooks in their `--settings` (one is added when there is none)."""
    if not hooks:
        return flags
    if "--settings" in flags:
        i = flags.index("--settings") + 1
        return [*flags[:i], json.dumps({**json.loads(flags[i]), "hooks": hooks}), *flags[i + 1:]]
    return ["--settings", json.dumps({"hooks": hooks}), *flags]


def note(sid: str, slug: str, now: float | None = None) -> str:
    """The hook's half: what to show now ("" for nothing), recorded as shown."""
    from roles import mail_read_since
    now = time.time() if now is None else now
    p = path(sid, slug)
    since = mail_read_since(sid, slug)  # the role may have read its mail since the watcher's last tick
    with open(p, encoding="utf-8") as fh:
        rows = [r for r in (line.rstrip("\n").split("\t", 3) for line in fh) 
                if len(r) == 4 and (r[0].startswith(JOB) or r[1] > since)]
    try:
        with open(p + ".shown", encoding="utf-8") as fh:
            shown = {k: float(v) for k, v in json.load(fh).items()}
    except (OSError, ValueError, AttributeError):
        shown = {}
    asks = [r for r in rows if not r[0].startswith((JOB, STOP)) and now - shown.get(r[0], 0) >= REPEAT_S][:LIMIT]
    fell = [r for r in rows if r[0].startswith(JOB) and r[0] not in shown][:LIMIT]  # once: nothing marks it as read
    ended = [r for r in rows if r[0].startswith(STOP) and r[0] not in shown][:LIMIT]  # once as well
    due = ended + asks + fell
    if not due:
        return ""
    keep = {r[0] for r in rows}
    with open(p + ".shown", "w", encoding="utf-8") as fh:
        json.dump({**{k: v for k, v in shown.items() if k in keep}, **{r[0]: now for r in due}}, fh)
    parts = []
    if ended:
        parts.append("SHOAL: a job of yours was STOPPED while this turn runs: " + " | ".join(r[3] for r in ended)
                     + " || Start nothing large on that host before you have looked (`shoal job status`); then re-run it "
                       "smaller, later or on another host.")
    if asks:
        parts.append("SHOAL: unread request(s) that wait for your ack, sent while this turn runs: "
                     + " | ".join(f"[{i}] {ts[11:16]}Z from {by}: {text}" for i, ts, by, text in asks)
                     + f" || Read them in full with `shoal next --shoal {sid} --slug {slug}` before any step you cannot take "
                       "back, else at a good point soon.")
    if fell:
        parts.append("SHOAL: your own job failed: " + " | ".join(r[3] for r in fell)
                     + " || If you did not know: a reservation held until its end is gone with it. Fix and re-run it, or let it be.")
    return "\n".join(parts)


def main(argv: list[str]) -> int:
    """`request_nudge.py <id> <slug>`, a hook's JSON on stdin. Whatever goes wrong, the tool call is not disturbed."""
    try:
        sid, slug = argv
        try:
            event = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            event = {}
        if event.get("agent_id"):  # a subagent's call: the note is for the role's own turn
            return 0
        text = note(sid, slug)
        if text:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}))
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv[1:]))
