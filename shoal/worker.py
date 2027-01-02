#!/usr/bin/env python3
"""The role's work loop: two verbs per boundary (architecture doc §3.2), plus user-offline mode.

    shoal next  --shoal H --slug S                        # READ: everything this boundary needs, one call
    shoal queue --shoal H --slug S --active X:verb --next a,b,c [--done Y --url U] [--claim ..]
                 [--pass ..:class[:suggest=R]] [--wait SUB --holder .. --target .. --rescan N]
                 [--idle] [--ask TEXT] [--reason TEXT]   # WRITE: one ledger commit
    shoal offline on|off|status --shoal H [--until TS] [--note ..] [--wait]

`queue` folds claim, triage passes, done and transition into ONE commit that ends in a new
version of the role's own `queue` event: `{version, active, next (<= 3), asks, reason}`. The
latest version IS the role's queue and status; others influence it only through offers
(`--now` to interrupt a busy role) and withdrawals. Idle = no active item: only then does new
work wake the role.

`offline on --autonomous` is the same mode one level up: grants the maintainer signed `--while autonomous` hold while it
is on, so their holders decide what `offline` alone would keep as an ask (autonomy_clause, grants.in_force).

User-offline mode (`offline on`) tells every role the maintainer is away: record blocking asks
with `queue --ask` instead of waiting on them, stack PRs, and proceed with unblocked work.
Roles waiting on the user are woken once so they pivot. `offline off` is the RETURN protocol:
it records the mode and leaves the wakes to a detached process (offline_return.py; `--wait` keeps them in the command),
prints every open ask with a staleness hint (the GitHub state of the items the ask names, and
the ledger's done items), and wakes the roles holding asks to (1) re-verify each ask and drop the
ones that no longer apply (`queue --drop-ask <n>`), then (2) raise the rest first-person as
prompted question sets: one question per ask, at most four per set, as many sets as needed. `next`
repeats that instruction while the role holds asks and the maintainer is online.
"""
from __future__ import annotations

import argparse
import datetime
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "telemetry"))
import ask_answers  # noqa: E402
import config  # noqa: E402
import offline_return  # noqa: E402

from ledger import (DEFAULT_PRIO, QUEUE_NEXT_MAX, queue_next_max, Ledger, LedgerError, View, done_is_part, fmt_item,  # noqa: E402
                    item_key, short, split_item, sync_push, SYSTEM_WRITER)
from roles import ShoalSpec, find_spec, mail_read_since, not_a_role_text, state_dir  # noqa: E402

PASS_CLASSES = ("out-of-lane", "blocked", "needs-maintainer", "needs-hardware", "duplicate-or-stale")
# the item's own run as a next-item blocker (blockers.RUN_KINDS): the board reads it in progress, not blocked
RUN_FORMS = "job:<name>, gh-run:<owner/repo>:<id>, az-build:<id>, time:<ISO UTC> or resv:<reservation id>"
# a free-text hold names nothing shoal can check, and the board can only read it as blocked (measured 2026-11-19: most
# holds described the item's own CI or job, and one described work that belonged in the issue itself or in an issue of
# its own), so `queue` and `next` say what to record instead
HOLD_ADVICE = ("a hold is free text, so the board shows the item blocked on nothing it can name. Record what it "
               "waits on instead: another issue (`<role>:<repo#n>`, or `upstream:gh-issue:<owner/repo>#<n>` outside "
               "the shoal), the maintainer (`ask` with `--ask`), or the item's own run (" + RUN_FORMS + ", "
               "`lease:<key>`), which reads as in progress. Work the item needs that has no issue yet is done "
               "within the item, or filed as an issue of its own and referenced. An item that rests until a role asks "
               "for it is `order:<role>[:<why>]`")


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load(a, pull: bool = True, pulled: set | None = None, strict: bool = False):
    """(spec, ledger, view) of `a`'s shoal. `pulled`: the clones a command over several shoals has pulled already (one
    clone usually holds them all), each pulled once. `strict`: settings that do not read are an error (ShoalSpec.read)."""
    spec = ShoalSpec.load(find_spec(a.sid, getattr(a, "spec", "")), strict=strict)
    led = Ledger(spec.sid, root=getattr(a, "ledger_dir", "") or spec.ledger_dir or None,
                 sync=not getattr(a, "no_sync", False))
    if not led.exists():
        raise LedgerError(f"no ledger for {spec.sid} at {led.ldir}")
    if pull and led.sync and led.root not in (pulled or ()):
        led.pull()
        if pulled is not None:
            pulled.add(led.root)
    return spec, led, View(led, spec)


def freeze_banner(view: View) -> str:
    m = view.freeze()
    if m is not None:
        note = f" ({m['note']})" if m.get("note") else ""
        return (f"FREEZE ACTIVE since {m['ts']}{note}: start no job units, local suites or gated builds; finish or "
                f"checkpoint the current step, persist your plan_state, push committed work, and sleep. It lasts "
                f"until the maintainer lifts it (this banner disappears).")
    m = view.freeze_lifted()
    if m is not None:
        return (f"FREEZE LIFTED at {m['ts']}: resume normal work (job units and gated builds allowed); a freeze "
                f"binds nothing once lifted, including instructions from mail sent while it was on.")
    return ""


def offline_banner(view: View) -> str:
    """The mode as every role reads it. At the level `autonomous` (`offline on --autonomous`) it differs in one thing: what
    a live grant covers is decided now, by its holder, instead of kept for the maintainer. It opens the same way, so
    whatever looks for USER OFFLINE finds both."""
    m = view.user_offline()
    if m is None:
        return ""
    auto = view.autonomous() is not None
    until = f" until {m['until']}" if m.get("until") else ""
    note = f" ({m['note']})" if m.get("note") else ""
    return (f"USER OFFLINE{', AUTONOMOUS' if auto else ''} since {m.get('since') or m['ts']}{until}{note}: do not wait on "
            f"the maintainer and raise NO prompted question now (merge asks included). "
            + (autonomy_clause(view) if auto else "Record each blocking auth/design ask with `queue --ask`, stack ")
            + "PRs where the work depends on an unmerged one, and proceed with unblocked items. A role holding asks "
            "(or waiting on the maintainer) is woken when they return; every other role reads the return in its "
            "mail." + proxy_clause(m))


def autonomy_clause(view: View) -> str:
    """The autonomous banner's rule: who decides what. Authority comes from live signed grants alone, never from the
    mode, so a shoal with no such grant reads exactly what `offline` says, and is told so."""
    try:
        import grants
        who = grants.proxies(view, view.spec)
    except Exception:  # noqa: BLE001 - a wake never fails on its banner
        who = []
    # a role takes a request that wakes it; mail to a saved seat is plain (ledger_cli.cmd_msg), its own watch reads it
    ways = "; ".join(f"{h}: `msg --to {h} {'--ack' if h.startswith('ext:') else '--kind request --ack --wake'}`" for h in who)
    return ("They look in now and then: a word from them does not end this mode, only `offline off` does. Decide now what "
            "your STANDING GRANTS cover. "
            + (f"What they do not cover, ask a holder of the maintainer's authority, with the item and your recommendation: "
               f"{ways}. " if who else
               "No role or seat holds the maintainer's own authority (no live grant of kind `proxy`). ")
            + "Record with `queue --ask` only what nobody's grant covers, stack ")


def proxy_clause(m: dict) -> str:
    """The offline banner's line naming the operator seats recorded with the mode (`offline on --proxy`, or the
    host's `[offline] operator_seats`): mail meant for one goes to `ext:<label>`, which its mail watch reads."""
    labels = sorted({str(s.get("label")) for s in (m.get("proxy") or []) if isinstance(s, dict) and s.get("label")})
    if not labels:
        return ""
    return (f" Operator seat(s) acting for them: {', '.join('ext:' + x for x in labels)}; mail meant for a seat goes "
            f"`msg --to ext:<label>`, never `--to user`.")


LEVEL_MAIL = {"autonomous": "USER OFFLINE is now AUTONOMOUS: the maintainer looks in now and then and stays away. Run `next` "
                            "at your next boundary: its first line says who decides what. No wake, nothing else changes.",
              "offline": "USER OFFLINE is no longer AUTONOMOUS: grants signed for the autonomous mode rest from now on. "
                         "Record what needs the maintainer as `queue --ask`, as `next` says. No wake."}
RETURN_MAIL = ("USER-ONLINE: the maintainer is back. Roles holding asks or waiting on them were woken to raise them; "
               "this is mail for the rest, no wake: at your next boundary, re-verify what you deferred while they were "
               "away (stacked PRs, merge or design questions you did not record as asks) and record any as `queue "
               "--ask`.")


HOLD_MAX_DAYS = 14  # an ask held further out than this is a decision to drop it (`--drop-ask`), not a hold
HOLD_REMIND_H = 24  # a hold the maintainer deferred with no time is listed again at their return once this old


def parse_hold_until(text: str) -> tuple[str, str]:
    """(until as `YYYY-MM-DDTHH:MM:SSZ`, '') for `--hold-until`, or ('', why not): an ISO UTC time in the future, at
    most HOLD_MAX_DAYS away, or `maintainer` (ask_answers.HOLD_MAINTAINER): held, with no time, until the maintainer
    comes back to it."""
    t = (text or "").strip()
    if not t:
        return "", "no time given"
    if t.lower() == ask_answers.HOLD_MAINTAINER:
        return ask_answers.HOLD_MAINTAINER, ""
    try:
        dt = datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return "", f"{t!r} is not an ISO time (e.g. 2026-11-29T03:00Z)"
    if dt.tzinfo is None:
        return "", f"{t!r} has no zone: give it in UTC with a trailing Z"
    dt = dt.astimezone(datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    if dt <= now:
        return "", f"{t!r} has passed"
    if dt - now > datetime.timedelta(days=HOLD_MAX_DAYS):
        return "", f"{t!r} is more than {HOLD_MAX_DAYS} days away (drop the ask instead, with --drop-ask)"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), ""


ASK_REF = re.compile(r"(?<![\w/])(?:(?P<owner>[A-Za-z0-9_.-]+)/)?(?P<repo>[A-Za-z0-9_.-]+)?#(?P<n>\d+)")
ASKS_PER_SET = 4  # AskUserQuestion takes at most four questions per call
RETURN_PROTOCOL = (
    "the maintainer is online. (1) Re-verify every recorded ask against current state (merged or closed "
    "PRs, finished items, rulings already given) and drop each one that no longer applies with `queue "
    "--drop-ask <n> --drop-reason <why>`, verifying live state first (a gate id is not a PR); the "
    "LIKELY-STALE hints are a starting point, not a verdict. (2) Build the question sets with `shoal asks "
    "--question-json` (live PR titles and checks; never label a PR from memory), record a user-auth wait (not over a "
    "job or CI wait still running: keep that one), "
    f"then raise EVERY set, one question-tool call per set (at most {ASKS_PER_SET} questions each). (3) Remove "
    "each answered ask with `queue --answered <n>`, in the same write that records your next wait or active item; "
    "an ask the maintainer answered with a hold until a later time is `queue --hold-ask <n> --hold-until <ISO UTC>` "
    "(out of Needs you until then, raised again at that time), and one they deferred with no time (\"I'll review it and "
    "tell you\") is `--hold-until maintainer` (never raised again until they come back to it), not left open; disclose "
    "any DROPPED ASKS in your last set.")


def ask_refs(ask: str, default_repo: str, known: dict[str, str] | None = None) -> list[str]:
    """`owner/repo#n` for every issue/PR reference in an ask. `#n` alone means the shoal's first
    repo; a bare `Repo#n` resolves through `known` (repo name -> owner/repo) and is skipped when
    unknown, never guessed."""
    out = []
    known = {k.lower(): v for k, v in (known or {}).items()}
    for m in ASK_REF.finditer(ask or ""):
        if m.group("owner") and m.group("repo"):
            full = f"{m.group('owner')}/{m.group('repo')}"
        elif m.group("repo"):
            full = known.get(m.group("repo").lower(), "")
        else:
            full = default_repo
        if full and f"{full}#{m.group('n')}" not in out:
            out.append(f"{full}#{m.group('n')}")
    return out


def known_repos(spec: ShoalSpec) -> dict[str, str]:
    """Repo name -> owner/repo from the spec and the board digest's items."""
    out = {r.split("/", 1)[-1]: r for r in spec.effective_repos if "/" in r}
    try:
        from digest import load
        doc = load(spec.sid, max_age_min=1e9) or {}
        for it in (doc.get("items") or {}).values():
            if "/" in it.get("repo", ""):
                out.setdefault(it["repo"].split("/", 1)[1], it["repo"])
    except Exception:  # noqa: BLE001
        pass
    return out


_REF_STATE: dict[str, str] = {}


def ref_state(ref: str, live: bool = True) -> str:
    """OPEN | CLOSED | MERGED | UNKNOWN for one issue or PR (cached per process; thread-safe, so a caller may read
    several at once). `live=False` answers from the cache only. SHOAL_FAKE_REF_STATE (JSON {ref: state}) replaces
    GitHub in selftests."""
    fake = config.env("FAKE_REF_STATE")
    if fake:
        import json
        return json.loads(fake).get(ref, "UNKNOWN")
    if ref not in _REF_STATE:
        if not live:
            return "UNKNOWN"
        import subprocess
        repo, _, n = ref.partition("#")
        try:
            r = subprocess.run(["gh", "api", f"repos/{repo}/issues/{n}", "--jq",
                                '.state + (if .pull_request.merged_at then " merged" else "" end)'],
                               capture_output=True, text=True, timeout=30)
            out = r.stdout.strip().lower()
            _REF_STATE[ref] = ("MERGED" if out.endswith("merged") else out.upper()) if r.returncode == 0 and out else "UNKNOWN"
        except Exception:  # noqa: BLE001
            _REF_STATE[ref] = "UNKNOWN"
    return _REF_STATE[ref]


def ask_hint(spec: ShoalSpec, view: View, ask: str, known: dict[str, str] | None = None, live: bool = True) -> str:
    """` (LIKELY STALE: ...)` when an item the ask names is merged, closed or done; else ``. `known`: known_repos(spec),
    when the caller already has it; `live=False` reads GitHub states from the cache only (ref_state)."""
    default = (spec.effective_repos or [""])[0]
    why = []
    for ref in ask_refs(ask, default, known_repos(spec) if known is None else known):
        if item_key(ref) in view.done:
            why.append(f"{ref.split('/', 1)[1]} done by {view.done[item_key(ref)]['by']}")
            continue
        st = ref_state(ref, live)
        if st in ("MERGED", "CLOSED"):
            why.append(f"{ref.split('/', 1)[1]} {st.lower()}")
    return f" (LIKELY STALE: {'; '.join(why)})" if why else ""


def recent_drops(view: View, slug: str, hours: float = 24.0) -> list[dict]:
    """Unanswered asks the role dropped in the last `hours` (from its queue events), for disclosure."""
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    out = []
    for e in view.ledger.events():
        if e.get("type") == "queue" and e.get("by") == slug and e.get("ts", "") >= cutoff:
            for d in e.get("dropped") or []:
                if not d.get("answered"):
                    out.append(dict(d, ts=e["ts"]))
    return out


def pr_live(ref: str) -> dict:
    """Live facts for a PR reference (owner/repo#n): title, state, head, checks; {} when not a PR."""
    import json
    import subprocess
    fake = config.env("FAKE_PR")
    if fake:
        return json.loads(fake).get(ref, {})
    repo, _, n = ref.partition("#")
    try:
        r = subprocess.run(["gh", "pr", "view", n, "--repo", repo, "--json",
                            "number,title,state,headRefOid,mergeable,isDraft"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {}
        d = json.loads(r.stdout)
        c = subprocess.run(["gh", "pr", "checks", n, "--repo", repo, "--json", "bucket"],
                           capture_output=True, text=True, timeout=30)
        buckets = [x.get("bucket") for x in json.loads(c.stdout or "[]")] if c.returncode in (0, 8) else []
        d["checks"] = {b: buckets.count(b) for b in sorted(set(buckets))}
        return d
    except Exception:  # noqa: BLE001
        return {}


def ask_options(ask: str) -> list[dict]:
    """The answer set of one recorded ask: grant, defer, delegate and deny for a merge, else grant, defer and deny.
    The question tool shows it for a role that can prompt; the viewer's Asks view shows it for every role, so a headless
    one (a Codex or Muse turn, which has no question tool) is answered from the same choices."""
    if "merge" in ask.lower():
        return [{"label": "Grant merge", "description": "Merge now (explicit squash subject and body)."},
                {"label": "Defer review", "description": "Keep it open; the lane stacks or continues other work."},
                {"label": "Delegate review", "description": "Offer a review to another role (name it)."},
                {"label": "Deny", "description": "Do not merge; say what should change."}]
    return [{"label": "Grant", "description": "Proceed as asked."},
            {"label": "Defer", "description": "Not now; the lane continues other work."},
            {"label": "Deny", "description": "Do not proceed; say what should change."}]


def question_sets(spec: ShoalSpec, view: View, slug: str) -> dict:
    """The role's recorded asks as prompted question sets: at most ASKS_PER_SET questions per set, each
    labelled from LIVE PR data (title, state, head, checks), never from the model's memory (measured
    2026-09-24: a hand-written merge question described another PR, and the grant merged the wrong
    description onto main)."""
    q = view.current_queue(slug) or {}
    default = (spec.effective_repos or [""])[0]
    known = known_repos(spec)
    questions = []
    for i, ask in enumerate(q.get("asks") or [], 1):
        facts = []
        for ref in ask_refs(ask, default, known):
            live = pr_live(ref)
            if live:
                checks = ", ".join(f"{k} {v}" for k, v in (live.get("checks") or {}).items()) or "no checks"
                facts.append(f"PR {ref.split('/', 1)[1]} is \"{live.get('title')}\" ({live.get('state')}"
                             f"{', draft' if live.get('isDraft') else ''}, head {str(live.get('headRefOid'))[:8]}, "
                             f"mergeable {live.get('mergeable')}, checks: {checks})")
        hint = ask_hint(spec, view, ask)
        questions.append({"ask": i, "id": ask_answers.ask_id(ask), "header": f"Ask {i}", "multiSelect": False,
                          "question": ask + (hint or "") + ("\n\nLive: " + "; ".join(facts) if facts else ""),
                          "options": ask_options(ask)})
    sets = [questions[k:k + ASKS_PER_SET] for k in range(0, len(questions), ASKS_PER_SET)]
    return {"role": slug, "sets": sets, "dropped_unanswered": recent_drops(view, slug),
            "rule": (f"Raise every set, one question-tool call per set, in order; at most {ASKS_PER_SET} per set. "
                     "Before the first call record a user-auth wait (`queue --wait user-auth ...`): the question "
                     "tool blocks your turn. After the answers, `queue --answered N` per answered ask, in the same "
                     "write that records your next wait or active item. Disclose "
                     "every dropped_unanswered ask in the last set.")}


def cmd_asks(a) -> int:
    import json
    try:
        spec, led, view = _load(a)
    except (LedgerError, OSError) as exc:
        print(f"ERROR: {exc}")
        return 1
    if view.user_offline() is not None and not a.force:
        print("USER OFFLINE: do not raise questions now; record asks with `queue --ask` (they are raised on return). "
              "--force to print the sets anyway")
        return 3
    doc = question_sets(spec, view, a.slug)
    if a.question_json:
        print(json.dumps(doc, indent=1))
        return 0
    n = sum(len(x) for x in doc["sets"])
    print(f"# {a.slug}: {n} ask(s) in {len(doc['sets'])} set(s) of at most {ASKS_PER_SET}")
    for k, qs in enumerate(doc["sets"], 1):
        print(f"SET {k}:")
        for q in qs:
            print(f"  [{q['ask']}] {q['question']}")
    for d in doc["dropped_unanswered"]:
        print(f"DROPPED (disclose): {d['ask']} [{d['ts']}: {d['reason']}]")
    print("RULE: " + doc["rule"])
    return 0


def candidates_for(spec: ShoalSpec, view: View, slug: str, exclude: set[str], limit: int) -> list[str]:
    taken = view.taken() | view.offered_open() | exclude
    declined = set(view.declined(slug))
    try:
        if (spec.features or {}).get("digest"):
            from digest import candidates as dc, closed_boards, fmt_candidate, load as load_digest
            got = dc(spec.sid, slug, taken, declined, limit=limit)
            if got is not None:
                return [fmt_candidate(c, excerpt=160) for c in got] or closed_boards(load_digest(spec.sid))
        role = spec.role(slug)
        if role is None or role.fill != "self":
            return []
        from sources import candidates, closed_notes
        return [f"BOARD {c['item']}:{c['verb']} pos={c['pos']} :: {short(c['title'], 80)}"
                for c in candidates(spec.sources, role.scope, taken, declined, limit=limit)] or closed_notes(spec.sources)
    except Exception as exc:  # noqa: BLE001
        return [f"(candidates unavailable: {short(str(exc), 100)})"]


# How long a recorded priority-table read may be believed by role-time accounting.
SOURCES_CACHE_BUDGET_S = 7200.0


def record_sources(sid: str, slug: str, items: list[str], origin: str, now: float | None = None) -> None:
    """Cache what a fill=self role's priority table offered when it was last read, so role-time
    accounting can charge `wait:sources` while a fresh read was empty without calling a provider
    itself. Written only after a successful read; never fails the caller."""
    import json
    import time
    now = time.time() if now is None else float(now)
    path = os.path.join(state_dir(sid), f"sources-{slug}.json")
    doc = {"checked_at": now, "checked_utc": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
           .strftime("%Y-%m-%dT%H:%M:%SZ"), "candidates": len(items), "sources": [origin],
           "budget_s": SOURCES_CACHE_BUDGET_S}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp{os.getpid()}"
        with open(tmp, "w") as fh:
            fh.write(json.dumps(doc, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def candidate_items(spec: ShoalSpec, view: View, slug: str, exclude: set[str], limit: int = 5) -> list[str]:
    """`repo#n:verb` for the role's eligible, strong-fit candidates (digest, else the board source);
    [] when there are none or they cannot be read. The same selection `next` prints, minus the
    weak-fit fallback, so a claim about "no eligible items" can be checked against it. A successful
    read for a fill=self role is recorded for role-time accounting (`record_sources`)."""
    taken = view.taken() | view.offered_open() | exclude
    declined = set(view.declined(slug))
    try:
        role = spec.role(slug)
        self_fill = role is not None and role.fill == "self"
        if (spec.features or {}).get("digest"):
            from digest import candidates as dc
            got = dc(spec.sid, slug, taken, declined, limit=limit)
            if got is not None:
                out = [f"{c['item']}:{c['verb']}" for c in got if not c.get("weak")]
                if self_fill:
                    record_sources(spec.sid, slug, out, "digest")
                return out
        if not self_fill:
            return []
        from sources import candidates
        out = [f"{c['item']}:{c['verb']}" for c in candidates(spec.sources, role.scope, taken, declined, limit=limit)]
        record_sources(spec.sid, slug, out, "board")
        return out
    except Exception:  # noqa: BLE001 - a candidate read never blocks a queue write
        return []


MAIL_FULL = 5    # the newest peer messages print up to 300 characters
MAIL_LINES = 30  # ... and the ones before them one short line each, up to this many in all


def mail_lines(mail: list[dict], unacked: set, slug: str, answers=lambda m: []) -> list[str]:
    """The lines `next` prints for unread mail. Printing marks it ALL read, so nothing is left out unsaid: the
    maintainer's mail and a request that waits for an ack (`unacked`: their ids) print in full, the newest five others
    up to 300 characters, older ones in one short line, and past MAIL_LINES a count says how many are not listed.
    Measured 2026-12-17: `next` printed the newest five of seven, marked seven read, and one of the two it dropped was
    the lead's order for an idle GPU."""
    out, peers = [], [m["id"] for m in mail if m.get("by") != "user" and m["id"] not in unacked]
    listed, full = set(peers[-MAIL_LINES:]), set(peers[-MAIL_FULL:])
    if len(peers) > MAIL_LINES:
        out.append(f"  {len(peers) - MAIL_LINES} older message(s) NOT listed here, none of them an unanswered request: "
                   f"`shoal show --slug {slug}`")
    for m in mail:
        text, tail = m.get("text", ""), ""
        if m["id"] in unacked:
            tail = f" (NEEDS AN ACK: `msg --re {m['id']}`)"
        elif m.get("by") != "user":
            if m["id"] not in listed:
                continue
            n = 300 if m["id"] in full else 120
            text, tail = short(text, n), (f" (cut; id {m['id']})" if len(text) > n else "")
        out.append(f"  {m['ts']} {m['by']}->{m['to']} [{m.get('kind', 'info')}] {text}{tail}")
        if m.get("by") == "user" and m.get("to") == slug:  # which of its asks an answer names NOW, or none
            out += answers(m)
    return out


def cmd_next(a) -> int:
    try:
        spec, led, view = _load(a)
    except (LedgerError, OSError) as exc:
        print(f"ERROR: {exc}")
        return 1
    slug = a.slug
    if spec.role(slug) is None:
        print(f"ERROR: {not_a_role_text(spec, slug)}")
        return 1
    me = spec.role(slug)
    out = [f"# next for {me.label} in shoal {spec.sid} (incarnation {spec.incarnation}) at {now_iso()}",
           f"IDENTITY: your Lane row label is `{me.label}` (base name, then your session tag; never the "
           f"incarnation number)"]
    import maintenance
    import priority
    try:
        prio = priority.banner(slug)
    except Exception:  # noqa: BLE001 - the window's banner never breaks `next`
        prio = ""
    for banner in (freeze_banner(view), offline_banner(view), maintenance.banner(view), prio):
        if banner:
            out.append(banner)
    try:
        import grants as _g
        out += _g.grants_lines(view, spec, slug)
    except Exception:  # noqa: BLE001 - grants never break `next`
        pass
    try:
        import context as _ctx
        adv = _ctx.advisory(spec, me)
        if adv:
            out.append(adv)
            if not getattr(a, "peek", False):
                _ctx.mark_advised(spec, me)
        elif _ctx.deferral(spec, me) is not None:  # deferred while under its limit: the advisory names it once past
            out.append(_ctx.deferral_line(spec, me) + ". " + _ctx.DEFER_COST)
    except Exception:  # noqa: BLE001 - an advisory never breaks `next`
        pass
    try:
        import mcp_servers as _mcp
        out += _mcp.lines(view, me, spec.sid)
    except Exception:  # noqa: BLE001 - an advisory never breaks `next`
        pass
    try:
        import tidy as _tidy
        out += _tidy.lines(spec, me, view)
    except Exception:  # noqa: BLE001 - what the role's documents owe never breaks `next`
        pass
    # the maintainer's queue order comes first: it changes what the role does next (a request, chased by unacked-work)
    for o in view.queue_orders(slug):
        if o["status"] == "pending":
            out.append(f"QUEUE-ORDER {o['id']} from the maintainer: next={','.join(o['order']) or '(none)'}, in that "
                       f"order; keep your active item" + (f" ({o['note']})" if o["note"] else "")
                       + f". Apply it now: `queue --shoal {spec.sid} --slug {slug} --next '{','.join(o['order'])}'`, "
                       f"then `msg --kind ack --to user --re {o['id']} --text applied`")
    # MAIL prints right after the identity and offline lines: a `next` piped through `head` must still
    # show it, because this call marks it read (measured 2026-09-24: a lane's piped `next` consumed a
    # maintainer rules update unseen). Maintainer mail prints in full; peer mail is shortened.
    marker = os.path.join(state_dir(spec.sid), f"mail-read-{slug}")
    since = mail_read_since(spec.sid, slug)  # the watcher skips a msg only when this cursor covers it
    mail = view.msgs_to(slug, since_ts=since)
    if not getattr(a, "peek", False):  # a reviewer's read must not consume the role's mail
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w") as fh:
            fh.write(max([since] + [m["ts"] for m in mail]) + "\n")
    from roles import host_of, is_local
    if getattr(a, "peek", False) and not is_local(me, spec):
        # its read cursor lives on its own host: from here the last 24 h all read as unread (measured 2026-12-17: 402
        # unread for a role on another host that had read them all), so say where the count is, and list nothing
        if mail:
            h = host_of(me, spec)
            out.append(f"MAIL: {slug}'s read cursor is on {h}, not here: {len(mail)} msg(s) to it since {since}, read or "
                       f"not; the unread ones: ssh {h} shoal next --shoal {spec.sid} --slug {slug} --peek")
        mail = []
    if mail:
        out.append(f"MAIL {len(mail)} unread since your last `next` (read it now; "
                   + ("--peek: left unread for the role; " if getattr(a, "peek", False) else "this call marked it read; ")
                   + "mail never wakes you):")
        now_q = view.current_queue(slug) or {}
        now_asks, now_held = list(now_q.get("asks") or []), list(now_q.get("asks_held") or [])
        out += mail_lines(mail, {m["id"] for m in view.unacked_to(slug)}, slug,
                          lambda m: ask_answers.next_lines(m.get("text", ""), now_asks, spec.sid, slug, now_held))
    # a request read at an earlier boundary and still unanswered: that read was the only time it was shown
    seen = {m["id"] for m in mail} | {o["id"] for o in view.queue_orders(slug)}
    for m in view.unacked_to(slug):
        if m["id"] not in seen:
            out.append(f"UNANSWERED REQUEST {m['id']} from {m['by']} {m['ts']}: {short(m.get('text', ''), 300)} "
                       f"(act on it or say why not, with `msg --re {m['id']}`)")
    dropped = recent_drops(view, slug)
    if dropped:
        out.append("DROPPED ASKS (not answered; disclose each to the maintainer in your next question set): "
                   + " | ".join(f"{d['ask']} [dropped {d['ts']}: {d['reason']}]" for d in dropped))
    q = view.current_queue(slug) or {}
    active = q.get("active") or ""
    nxt = list(q.get("next") or [])
    out.append(f"QUEUE v{q.get('version', 0)} ({q.get('ts', 'never written')}): active={active or '-'} "
               f"next={','.join(nxt) or '-'}" + (f" reason={q['reason']}" if q.get("reason") else ""))
    if q.get("asks"):
        online = view.user_offline() is None
        out.append("ASKS (open): " + " | ".join(
            f"[{i}] {x}" + (ask_hint(spec, view, x) if online else "") for i, x in enumerate(q["asks"], 1)))
        if online:
            out.append("ASKS TO RAISE: " + RETURN_PROTOCOL)
    if q.get("asks_held"):
        out.append("ASKS HELD by the maintainer (not raised, not Needs you; one held until a time opens again then and "
                   "is raised; one deferred by the maintainer is never raised until they come back to it: an answer "
                   "naming it, or their asking for it, which you `--reopen-ask` and raise): " + " | ".join(
                       f"[h{j} {ask_answers.ask_id(h.get('ask'))}] {h.get('ask')} ({ask_answers.held_label(h)})"
                       for j, h in enumerate(q["asks_held"], 1)))
    # integrity of what the role holds or intends
    for it in ([active] if active else []) + nxt:
        key = item_key(it)
        w = view.winner(key)
        if key in view.done:
            out.append(f"GONE {it}: done by {view.done[key]['by']} {view.done[key]['ts']} (drop it from "
                       f"your queue; `queue` refuses a finished item in next)")
        elif w is not None and w["by"] != slug:
            out.append(f"TAKEN {it}: claimed by {w['by']} {w['ts']}"
                       + (" (you lost the race on your ACTIVE item: release kind=lost-race)" if it == active else " (drop it)"))
    try:  # an umbrella's rows and who holds each; open PRs that already close what you hold or intend
        import umbrella
        out += umbrella.next_lines(spec, view, slug, active, nxt)
    except Exception:  # noqa: BLE001 - an umbrella note never breaks `next`
        pass
    held = view.held_unscheduled(slug) if q else [
        fmt_item(c) for c in view.active(slug) if item_key(c["item"]) != item_key(active)]
    if held:
        out.append(f"HELD-UNSCHEDULED {', '.join(held)}: you hold these claims but your queue does not list them "
                   f"(schedule them, or release them with --kind handoff so another role can take them)")
    import blockers as _bl
    try:
        stale_nb = _bl.stale(spec, view, slug, q or {})
    except Exception:  # noqa: BLE001 - a blocker check never breaks `next`
        stale_nb = {}
    holds = []
    for k, v in sorted(((q or {}).get("next_blocked") or {}).items()):
        out.append(f"NEXT BLOCKED {k} <- {v}")
        if _bl.kind(v) == "hold" and k not in stale_nb:
            holds.append(k)
        if k in stale_nb:
            out.append(f"BLOCKER STALE {k} <- {v} ({stale_nb[k]}): start the item, or re-verify the blocker and "
                       f"record it again (`--blocked {k}=<blocker>`); a stale blocker does not let you idle")
    if holds:
        out.append(f"HOLD UNREFERENCED {', '.join(holds)}: {HOLD_ADVICE}. Re-record it at this boundary if one fits")
    for o in _bl.orders_awaited(spec, view, slug):
        out.append(f"ORDER AWAITED {o['role']} rests {o['item']} since {o['since']} until you ask for it"
                   + (f" ({o['why']})" if o["why"] else "") + ": a request or an offer from you starts it; nothing to do otherwise")
    for b in view.blocked_by(slug):
        mine = b["item"] and item_key(b["item"]) in {item_key(x) for x in [active] + nxt if x}
        if b.get("own"):
            # the waiter holds the item itself and waits on this role (an approval, a slot): nothing to schedule here
            out.append(f"BLOCKING {b['role']} since {b['since']} on its own {b['own']}: it waits on you, not on your "
                       f"queue (answer it, or tell it what it waits for); do not schedule its item")
            continue
        out.append(f"BLOCKING {b['role']} since {b['since']} on {b['item'] or '(item unnamed)'}"
                   + ("" if mine or not b["item"] else " -- NOT in your queue: schedule it (active or next) or say why in a pass"))
    st = view.role_state(slug) or {}
    import state as _st
    proven = (st.get("state") == "waiting" and st.get("rescan_utc") and st["rescan_utc"] < now_iso()
              and _st.wait_proven(spec, view, slug, st))
    if proven and proven[0]:
        out.append(f"RESCAN PASSED {st['rescan_utc']}, proven by shoal ({proven[1]}): no need to re-verify; you are "
                   "woken when it changes")
    elif st.get("state") == "waiting" and st.get("rescan_utc") and st["rescan_utc"] < now_iso():
        out.append(f"RESCAN EXPIRED {st['rescan_utc']}: your {st.get('sub')} wait is unproven"
                   + (f" ({proven[1]})" if proven and proven[1] else "") + "; re-verify it"
                   + (" and re-raise the prompted ask" if st.get("sub", "").startswith("user-") else "")
                   + ", then write a fresh `queue --wait` (or pivot to the next unblocked item)")
    offers = [o for o in view.queue(slug) if item_key(o["item"]) not in {item_key(x) for x in [active] + nxt if x}]
    for o in offers:
        out.append(f"OFFER {fmt_item(o)} prio={o.get('prio', DEFAULT_PRIO)} by={o['by']}"
                   + (" NOW" if o.get("now") else "") + (f" base={o['base']}" if o.get("base") else "")
                   + (f" :: {short(o.get('note', ''), 100)}" if o.get("note") else ""))
    if getattr(me, "aux", False):
        try:
            from aux import header as aux_header
            out.append(aux_header(spec, slug))
        except Exception as exc:  # noqa: BLE001
            out.append(f"AUX: (header unavailable: {short(str(exc), 100)})")
    if me.fill == "self" and (spec.features or {}).get("digest"):
        try:
            from digest import release_lines
            out += release_lines(spec.sid, slug)
        except Exception as exc:  # noqa: BLE001 - a release note never breaks `next`
            out.append(f"(release items unavailable: {short(str(exc), 100)})")
        if not me.working_context():
            # measured 2026-11-17: every fts-it-refactor role had `context: {}`, so its candidates came in board order
            # alone and its own lane's work ranked no higher than anyone's
            out.append(f"CONTEXT NONE: you have no working context, so BOARD candidates rank by board order alone. "
                       f"Record your lane (`shoal context set --shoal {spec.sid} --slug {slug} --file <json>`: a "
                       f"brief and affinity weights for repos, labels, keywords) so your own work ranks first")
    # slots candidates may fill: next items with a recorded blocker hold no slot, and a role with no
    # active item has one more (it pops a next item or takes a candidate). Counting blocked items and
    # subtracting for an idle role hid every candidate from a role idle behind two blocked items
    # (measured 2026-09-29: two idle lanes, 2 of 3 next items each, all blocked, 2 and 8 digest
    # candidates each, none shown).
    nbk_q = {item_key(k) for k in ((q or {}).get("next_blocked") or {})}
    nbk_q -= set(stale_nb)
    short_by = queue_next_max(spec) - len([x for x in nxt if item_key(x) not in nbk_q]) + (0 if active else 1)
    if short_by > 0:
        excl = {item_key(x) for x in [active] + nxt if x} | {item_key(o["item"]) for o in offers}
        cands = candidates_for(spec, view, slug, excl, limit=max(short_by, 3))
        out += cands
        # a fill=self role idle behind blocked next items read the BOARD lines as optional and went idle (measured
        # 2026-11-11: both next items blocked upstream, workable candidates listed): say it is the move
        workable = [c for c in cands if c.startswith("BOARD ") and " blocked-by=" not in c.split(" :: ")[0]]
        blocked_next = [x for x in nxt if item_key(x) in nbk_q]
        if me.fill == "self" and (offers or workable) and blocked_next:
            # blocked items go back to the board while there is work to fill their places (maintainer, 2026-11-11): a
            # pass of class `blocked` returns each to the pool (it lapses in a day, so it comes back once unblocked),
            # and a blocked item stays in a queue only when nothing listed is workable
            first = "an OFFER above first, else the BOARD items" if offers else "the BOARD items above"
            back = " ".join(f"--pass {split_item(x)[0]}:blocked" for x in blocked_next)
            out.append(f"RETURN BLOCKED WORK: you fill your own queue and work is listed, so blocked items do not hold "
                       f"places in it. Pass {', '.join(blocked_next)} back to the board ({back}) and fill their places "
                       f"from {first}" + ("" if active else ", taking the first now (`queue --claim <item>`, then "
                       f"`queue --active <item>`)") + ". A lane fit need not be perfect: an imperfect match beats a "
                       f"short queue. Keep a blocked item only when nothing listed is workable")
    try:
        from state import wait_status
        ws, w = wait_status(spec.sid, slug)
        if w:
            out.append(f"WAIT {ws}: {w.get('sub')} holder={w.get('holder')} target={w.get('target') or '-'} "
                       f"rescan={w.get('rescan_utc')}")
            if w.get("target"):
                import providers
                pending, why = providers.resolve(w["target"], slug, spec.sid, upstream=(w.get("sub") == "upstream"))
                if pending is False:
                    out.append(f"WAIT TARGET RESOLVED ({why}): this wait holds nothing any more; pivot to the "
                               f"next item, or re-wait on a target that is pending")
                elif pending is None:
                    out.append(f"WAIT TARGET UNVERIFIABLE ({why}): re-declare it in a checkable form "
                               f"(gh-pr:<owner/repo>#<n>, gh-issue:<owner/repo>#<n>, gh-run:<owner/repo>:<id>, "
                               f"az-build:<id>, lease:<key>, job:<name>)")
            nbk = {item_key(k) for k in ((q or {}).get("next_blocked") or {})}
            free = [x for x in nxt if item_key(x) not in nbk]
            if free and w.get("sub") not in ("user-auth", "user-design", "user-feedback"):
                out.append(f"NOTE: this wait covers the active item only; {', '.join(free)} are not blocked by it. "
                           f"Work one now (`queue --active <item>`), or record why it cannot start "
                           f"(`--blocked ITEM=BLOCKER`); the health quorum wakes parked work")
    except Exception:
        pass
    try:
        from ledger_watch import load_sidecar, sidecar_path
        from roles import host_of, is_local
        role = spec.role(slug)
        if role is not None and not is_local(role, spec):
            # its sidecar and /proc live on its own host: a peek from here read a stale copy (or none)
            # and reported a live watcher as NOT RUNNING (measured 2026-11-01, a role moved to another host)
            out.append(f"WATCH ledger-watch runs on {host_of(role, spec)}: check it there "
                       f"(ssh {host_of(role, spec)} shoal next --shoal {spec.sid} --slug {slug} --peek)")
        else:
            from ledger_watch import current_hold, hold_text
            sc = load_sidecar(sidecar_path(spec.sid, slug))
            pid = sc.get("pid", "")
            alive = bool(pid) and os.path.exists(f"/proc/{pid}")
            # a hold for a person at the session (an attached client, an open question) says so: nothing else did
            # (measured 2026-11-22: a client opened from a card held a user offer for 6 h, found by hand with pgrep)
            held = hold_text(current_hold(sc, alive))
            out.append(f"WATCH ledger-watch pid={pid or '-'} {'alive' if alive else 'NOT RUNNING: re-arm after this boundary'}"
                       + (f"; {held}" + ("; exit that client to let them through" if "attached" in held else "")
                          if held else ""))
    except Exception:
        pass
    out.append(f"# THEN ONE WRITE: shoal queue --shoal {spec.sid} --slug {slug} --active .. --next .. [--done .. --url ..] "
               f"[--claim ..] [--pass ..] [--wait ..|--idle]. END EVERY TURN IN A SLEEP STATUS (--wait, or --idle; a turn that "
               f"stops while active is woken to continue), then post your status block: Lane `{me.label if me else slug}`, "
               f"Pipelines, Worktrees, up to {queue_next_max(spec)} linked next items with verbs")
    print("\n".join(out))
    return 0


def _items(csv: str) -> list[str]:
    return [x.strip() for x in (csv or "").split(",") if x.strip()]


def blocked_requests(spec, view, slug: str, a) -> list[tuple[str, str, str]]:
    """(holder, key, text) for the request a `session-blocked` wait files with the role it names, once per blocked
    target. A wait declared on another role used to wake nobody: challenge-data (2026-12-11) waited 22+ minutes on an
    idle looped-lens-data, which had only plain mail about it, while `next` printed `BLOCKING challenge-data`. The
    request wakes the holder between turns and is chased while unacked like any other (health `unacked-work`).
    Nothing is filed for a holder with no session (parked: `next` and health already name it) or when this role
    already filed one for the same target."""
    if (a.wait or "") != "session-blocked" or not (a.blocked_on or ""):
        return []
    holder, _, item = a.blocked_on.partition(":")
    r = spec.role(holder)
    if holder == slug or r is None or not r.session:
        return []
    key = a.target or a.blocked_on
    if any(m.get("by") == slug and m.get("to") == holder and m.get("blocked") == key for m in view.msgs):
        return []
    text = (f"{slug} is blocked on you{f' for {item}' if item else ''}: {a.holder or 'see its wait'}"
            f"{f' (target {a.target})' if a.target else ''}. It cannot continue until you act. Do it now if you can, "
            f"or reply with `msg --re <this id>` saying what blocks it and when you expect to")
    return [(holder, key, text)]


def cmd_queue(a) -> int:  # noqa: C901 - one verb, one commit, deliberately linear
    try:
        spec, led, view = _load(a)
    except (LedgerError, OSError) as exc:
        print(f"ERROR: {exc}")
        return 1
    slug = a.slug
    role = spec.role(slug)
    if role is None:
        print(f"ERROR: {not_a_role_text(spec, slug)}")
        return 1
    if a.idle and a.active:
        print("ERROR: --idle and --active are exclusive")
        return 1
    try:
        import tidy as _tidy
        owed = _tidy.gate(spec, role, view)
    except Exception:  # noqa: BLE001 - a gate that cannot be read refuses nothing
        owed = ""
    if owed:
        print(f"ERROR: {owed} (nothing written)")
        return 3
    prev = view.current_queue(slug) or {}
    active = "" if a.idle else (a.active or (prev.get("active") or ""))
    nxt = _items(a.next) if a.next is not None else [x for x in (prev.get("next") or [])]
    n_next = queue_next_max(spec)
    if len(nxt) > n_next:
        print(f"ERROR: at most {n_next} next items (got {len(nxt)}; the group's `features.workwake.next_max`)")
        return 1
    if active and item_key(active) in {item_key(x) for x in nxt}:
        print("ERROR: the active item is also listed in --next")
        return 1
    # a finished item is dropped, never parked: kept in next it reads as pending work, and a role
    # held two such items behind invented holds for 4 h (measured 2026-10-01)
    done_next = [f"{x} (done {view.done[item_key(x)]['ts']} by {view.done[item_key(x)]['by']})"
                 for x in nxt if item_key(x) in view.done]
    if done_next:
        print(f"ERROR: --next lists finished items: {', '.join(done_next)}. Drop them from --next "
              f"(nothing written)")
        return 3
    # finished here: (item, own share only, closes a review too)
    dones = ([(d, False, False) for d in a.done or []] + [(d, True, False) for d in getattr(a, "done_part", None) or []]
             + [(d, False, True) for d in getattr(a, "done_close", None) or []])
    shared = [f"{d}: {', '.join(o)}" for d, part, close in dones if not close and not done_is_part(split_item(d)[1], part)
              and (o := view.others_on(item_key(d), slug))]
    if shared:
        print(f"ERROR: --done would end an item for another role: {'; '.join(shared)}. If only your share is finished: "
              f"--done-part <item>. If the whole item is: --done-close <item> (nothing written)")
        return 3
    parted = {item_key(d) for d, part, close in dones if done_is_part(split_item(d)[1], part, close)}
    # claims: explicit ones plus the active item when the role does not hold it yet (or its share of it ends here)
    claims = list(a.claim or [])
    if active and (item_key(active) in parted or not any(item_key(c["item"]) == item_key(active) for c in view.active(slug))) \
            and item_key(active) not in {item_key(c) for c in claims}:
        claims.append(active)
    for c in claims:
        key = item_key(c)
        w = view.winner(key)
        if w is not None and w["by"] != slug:
            print(f"CLAIM-REFUSED {key}: held by {w['by']} since {w['ts']} (nothing written)")
            return 4
        if key in view.done:
            print(f"CLAIM-REFUSED {key}: done {view.done[key]['ts']} by {view.done[key]['by']} (nothing written); an "
                  f"issue still open with work left: ask the maintainer to offer it again (a user offer reopens a done "
                  f"item)")
            return 4
        addressed = next((o["to"] for o in view.by_item.get(key, []) if o["status"] == "open"), None)
        if addressed is None and view.declined_handoff(key, slug):
            addressed = slug
        if not view.perms.may_claim(slug, addressed, ""):
            print(f"CLAIM-REFUSED {key}: {slug} may not claim "
                  f"{'an unoffered item' if addressed is None else 'an offer to ' + addressed} (nothing written)")
            return 4
    passes = []
    for p in a.pass_ or []:
        parts = p.split(":")
        if len(parts) > 2 and parts[1] not in PASS_CLASSES and parts[2] in PASS_CLASSES:
            parts = [parts[0]] + parts[2:]  # ITEM:VERB:CLASS, the item as `next` names it: the verb plays no part
        if len(parts) < 2 or parts[1] not in PASS_CLASSES:
            print(f"ERROR: --pass {p!r}: want ITEM:CLASS[:suggest=ROLE][:note=TEXT], CLASS in {PASS_CLASSES}")
            return 1
        rec = {"item": parts[0], "cls": parts[1], "suggest": "", "note": ""}
        for extra in parts[2:]:
            k, _, v = extra.partition("=")
            if k in ("suggest", "note"):
                rec[k] = v
        for s in filter(None, rec["suggest"].split(",")):
            if spec.role(s) is None:
                print(f"ERROR: suggest={s!r} is not a role in {spec.sid}")
                return 1
        passes.append(rec)
    if a.wait and not a.holder:
        print("ERROR: --wait needs --holder (who or what clears it)")
        return 1
    asks = list(prev.get("asks") or [])
    dropped: list[dict] = []
    if a.asks_clear and asks:
        if not a.drop_reason:
            print("ERROR: --asks-clear drops every recorded ask: give --drop-reason, or use --answered N per ask "
                  "(a blind clear erased an unanswered merge ask on 2026-09-24)")
            return 1
        dropped += [{"ask": x, "reason": a.drop_reason, "answered": False} for x in asks]
        asks = []

    # an ask the maintainer answered "hold until <time>": kept, out of the open asks (no Needs you, no raise wake)
    # until then, when the ledger view puts it back among them (View.current_queue). Measured 2026-11-28: an ask held
    # until the evening sat in Needs you all day, because a role could only keep it open or drop it. `--hold-until
    # maintainer` holds it with no time, until the maintainer comes back to it (ask_answers.HOLD_MAINTAINER)
    held = [dict(h) for h in (prev.get("asks_held") or [])]
    # new asks first, after the open ones (their numbers do not shift), so one write can record and hold an ask
    asks += [x for x in a.ask or [] if x not in asks]

    def _find(d: str) -> tuple[str, int] | None:
        """("open", i) or ("held", j) for an ask reference: an open ask's number, `h<k>` for a held one, or either's id
        or text."""
        if d.isdigit() and 1 <= int(d) <= len(asks):
            return "open", int(d) - 1
        m = re.fullmatch(r"[hH](\d+)", d)
        if m and 1 <= int(m.group(1)) <= len(held):
            return "held", int(m.group(1)) - 1
        for kind, texts in (("open", asks), ("held", [h["ask"] for h in held])):
            for known in ([ask_answers.ask_id(x) for x in texts], texts):  # its id, or its text
                if d in known:
                    return kind, known.index(d)
        return None

    def _idx(d: str, flag: str, kinds: tuple = ("open", "held")) -> tuple[str, int] | None:
        got = _find(d)
        if got is None or got[0] not in kinds:
            want = ", ".join(filter(None, (f"an open ask's number (1..{len(asks)})" if "open" in kinds else "",
                                           f"a held ask's h<k> (h1..h{len(held)})" if "held" in kinds and held else "")))
            print(f"ERROR: {flag} {d!r}: not {want or 'an ask'}, ask id or ask text (nothing written)")
            return None
        return got

    def _text(got: tuple[str, int]) -> str:
        return asks[got[1]] if got[0] == "open" else held[got[1]]["ask"]
    drop: dict[tuple, dict] = {}
    for d in a.answered or []:
        got = _idx(d, "--answered")  # a held ask too: the maintainer came back to it with the answer
        if got is None:
            return 1
        drop[got] = {"ask": _text(got), "reason": "answered", "answered": True}
    for d in a.drop_ask or []:
        if not a.drop_reason:
            print("ERROR: --drop-ask needs --drop-reason (why it no longer applies); an answered ask is "
                  "--answered N. A silent drop lost a ripe merge ask on 2026-09-24.")
            return 1
        got = _idx(d, "--drop-ask")
        if got is None:
            return 1
        drop[got] = {"ask": _text(got), "reason": a.drop_reason, "answered": False}
    hold_ix: dict[tuple, dict] = {}
    if a.hold_ask:
        until, why = parse_hold_until(getattr(a, "hold_until", "") or "")
        if why:
            print(f"ERROR: --hold-ask needs --hold-until <ISO UTC time | maintainer>: {why} (nothing written)")
            return 1
        for d in a.hold_ask:
            got = _idx(d, "--hold-ask")  # a held ask too: its hold changes (the maintainer gave a time after all)
            if got is None:
                return 1
            if got in drop:
                print(f"ERROR: --hold-ask {d!r}: that ask is also answered or dropped in this write (nothing written)")
                return 1
            hold_ix[got] = {"ask": _text(got), "until": until, "at": now_iso()}
    reopen: list[tuple] = []
    for d in getattr(a, "reopen_ask", None) or []:
        # the maintainer came back to a held ask (asked for it): open again, to raise with the question tool
        got = _idx(d, "--reopen-ask", ("held",))
        if got is None:
            return 1
        if got in drop or got in hold_ix:
            print(f"ERROR: --reopen-ask {d!r}: that ask is also answered, dropped or held in this write (nothing "
                  f"written)")
            return 1
        reopen.append(got)
    dropped += [drop[k] for k in sorted(drop)]
    reopened = [held[j]["ask"] for _, j in sorted(reopen)]
    gone = set(drop) | set(hold_ix) | set(reopen)
    fresh = [hold_ix[k] for k in sorted(hold_ix)]
    held = [h for j, h in enumerate(held) if ("held", j) not in gone and h["ask"] not in {f["ask"] for f in fresh}]
    held += fresh
    asks = [x for i, x in enumerate(asks) if ("open", i) not in gone]
    asks += [x for x in reopened if x not in asks]
    held = [h for h in held if h["ask"] not in asks]  # asked again in this write: open, not held
    rescan_min = a.rescan_min
    if a.wait:
        import state as _st
        rescan_min, notes, refusal = _st.check_wait(spec, slug, a.wait, a.rescan_min, a.blocked_on or "", asks)
        for n in notes:
            print(f"note: {n}")
        if refusal:
            print(f"ERROR: {refusal} (nothing written)")
            return 3
        a.target, tnotes, trefusal = _st.check_target(a.wait, a.target or "", slug, spec.sid,
                                                      require_ci=_st.wait_targets(spec), holder=a.holder or "")
        for n in tnotes:
            print(f"note: {n}")
        if trefusal:
            print(f"ERROR: {trefusal} (nothing written)")
            return 3
    planned = {item_key(x) for x in [active] + nxt if x} | {item_key(c) for c in claims}
    for h in view.held_unscheduled(slug):
        if h not in planned:
            print(f"note: HELD-UNSCHEDULED {h}: you hold its claim but neither active nor next lists it; "
                  f"schedule it, or release it (`release --kind handoff|blocked`) so another role can take it")
    role_status = "waiting" if a.wait else ("idle" if not active else "active")
    # per-item blockers for next items: carried forward while the item stays in next, then
    # --blocked edits applied. They make a parked item's reason visible (a peer blocker shows the
    # peer BLOCKING) and are what lets a role sleep with a non-empty next.
    nb = {item_key(k): v for k, v in (prev.get("next_blocked") or {}).items()}
    recorded: set[str] = set()
    holds: list[str] = []
    import blockers as _bl
    for spec_b in a.blocked or []:
        item, sep, blocker = spec_b.partition("=")
        if not sep or not item.strip():
            print(f"ERROR: --blocked wants ITEM=BLOCKER (got {spec_b!r})")
            return 3
        blocker = blocker.strip()
        who = blocker.split(":", 1)[0]
        if blocker and who in _bl.RUN_KINDS:
            # the item's own run: a checkable provider target, so the board reads the item in progress and the
            # blocker clears itself when the run ends
            import providers
            blocker, err = providers.normalize(blocker)
            if err:
                print(f"ERROR: --blocked {spec_b}: {err}")
                return 3
        elif blocker and who == "order":
            why_o = _bl.cannot_order(spec, slug, _bl.orderer(blocker))
            if why_o:
                print(f"ERROR: --blocked {spec_b}: {why_o}: order:<role>[:<why>] names the role whose request or offer "
                      f"starts the item (nothing written)")
                return 3
        elif blocker and who not in ("ask", "user", "upstream", "lease", "hold"):
            if spec.role(who) is None or who == slug:
                print(f"ERROR: --blocked {spec_b}: BLOCKER must be another role (<role>:<repo#n>), ask[:..], "
                      f"upstream:<target>, lease:<key>, order:<role>[:<why>], the item's own run ({RUN_FORMS}) or hold:<why>")
                return 3
        if blocker and _bl.kind(blocker) == "hold":
            holds.append(item_key(item))
        if blocker:
            nb[item_key(item)] = blocker
            recorded.add(item_key(item))
        else:
            nb.pop(item_key(item), None)
            recorded.discard(item_key(item))
    nb = {k: v for k, v in nb.items() if k in {item_key(x) for x in nxt}}
    # verified blockers (features.blockers): a blocker recorded now must hold now, and one carried
    # forward that has resolved or expired no longer parks its item
    bcfg = _bl.cfg(spec)
    nb_meta = _bl.next_meta(prev, nb, recorded, now_iso()) if bcfg is not None else {}
    stale_nb: dict[str, str] = {}
    if bcfg is not None:
        for k, b in nb.items():
            if _bl.kind(b) == "ask" and not asks and not held:
                print(f"ERROR: --blocked {k}={b}: a maintainer blocker needs its ask recorded in this queue "
                      f"(`--ask \"<one first-person question>\"`); a blocker nobody was asked about is not a "
                      f"blocker (nothing written)")
                return 3
        cq = dict(prev, asks=asks, next_blocked=nb, next_blocked_meta=nb_meta)
        for k, b in nb.items():
            if k in recorded and _bl.kind(b) == "role":
                why_t = _bl.takeable(spec, view, b)
                if why_t:
                    print(f"ERROR: --blocked {k}={b}: {why_t} (nothing written)")
                    return 3
            st_b, why_b = _bl.check(spec, view, slug, cq, k, b, nb_meta.get(k))
            if st_b == "resolved" and k in recorded:
                print(f"ERROR: --blocked {k}={b}: that blocker has already cleared ({why_b}): start the item, or "
                      f"record what actually blocks it now (nothing written)")
                return 3
            if st_b in ("resolved", "expired") and k not in recorded:
                stale_nb[k] = f"{st_b}: {why_b}"
    unblocked = [x for x in nxt if item_key(x) not in nb or item_key(x) in stale_nb]
    if role_status == "idle" and unblocked and view.freeze() is None:
        stale_txt = "".join(f"; {k} <- {nb[k]} is stale ({stale_nb[k]}), re-verify it or start the item"
                            for k in sorted(stale_nb))
        print(f"ERROR: idle with unblocked next items ({', '.join(unblocked)}): idle is only for an empty queue or "
              f"one whose every next item has a recorded blocker{stale_txt}. Pop one (`--active <item>`), or record "
              f"why each cannot start (`--blocked ITEM=<role>:<repo#n>|ask:..|upstream:<target>|lease:<key>|order:<role>|"
              f"<its own run: {RUN_FORMS}>|hold:<why>`); a busy lease is a wait (`--wait local-ci --target lease:<key>`), never idle "
              f"(nothing written)")
        return 3
    if role_status == "waiting" and a.wait != "local-ci" and unblocked and view.freeze() is None \
            and (spec.features or {}).get("waitgate", True) is not False:
        # the same gate for a wait: a role waiting on CI, a peer, upstream or the maintainer while a next
        # item could start is parked work. Refused here, mid-turn, it costs nothing; caught later by the
        # quorum it cost a cold wake each time (2026-10-20). A local-ci job usually holds what the next
        # items need, so it is exempt, as in parked-work.
        stale_txt = "".join(f"; {k} <- {nb[k]} is stale ({stale_nb[k]})" for k in sorted(stale_nb))
        print(f"ERROR: waiting ({a.wait}) with unblocked next items ({', '.join(unblocked)}){stale_txt}: stack "
              f"rather than stall, as parked-work would ask you to. Pop one (`--active <item>`), or record why each "
              f"cannot start (`--blocked ITEM=<role>:<repo#n>|ask:..|upstream:<target>|lease:<key>|order:<role>|"
              f"<its own run: {RUN_FORMS}>|hold:<why>`) (nothing written)")
        return 3
    if a.restart_ready and role_status == "active":
        print("ERROR: --restart-ready marks a quiet boundary: idle or waiting, never with an active item "
              "(nothing written)")
        return 3
    deferral = None
    defer_until = getattr(a, "defer_handover", "") or ""
    if getattr(a, "defer_reason", "") and not defer_until:
        print("ERROR: --defer-reason goes with --defer-handover (nothing written)")
        return 1
    if defer_until:
        # a capped handover deferral (context.py `defer`): checked here, set once the ledger write has landed
        if a.restart_ready:
            print("ERROR: --defer-handover and --restart-ready contradict each other: defer the handover, or be ready "
                  "for it (nothing written)")
            return 1
        import context as _ctx
        deferral, why_d = _ctx.defer(spec, role, defer_until, getattr(a, "defer_reason", ""), check_only=True)
        if deferral is None:
            print(f"ERROR: {why_d} (nothing written)")
            return 3
        if why_d:
            print(why_d)
    checkpoint_result = None
    if a.restart_ready:
        # the proof of refresh (docs/start-doc.md): the start doc meets the contract and was stamped since this session
        # was first advised (else since its previous boundary), so the fresh session continues from current state
        import context as _ctx
        import startdoc as _sd
        since_s = _ctx.advised_since(spec, role) or prev.get("ts", "")
        r = _sd.check(role.doc, _sd.parse_ts(since_s) if since_s else None) if role.doc else \
            {"ok": False, "problems": ["the role has no start doc in the spec"]}
        if not r["ok"]:
            print(f"ERROR: --restart-ready needs a refreshed start doc ({role.doc or 'none'}): "
                  + "; ".join(r["problems"]) + " (nothing written)")
            return 3
        held, absent = _sd.split_job_folders(role.doc)
        if held:
            print(f"ERROR: --restart-ready: the start doc names job folder(s) {', '.join(held)}, which go when an incarnation "
                  "is pruned: move what the next session needs somewhere durable (`tools/` beside the doc for scripts, a "
                  "repo, a data directory) and update the doc, or drop the reference (nothing written)")
            return 3
        if absent:
            print(f"note: the start doc names job folder(s) {', '.join(absent)}, not on this host: a next session here "
                  "will not find them, so update those references")
        import checkpoint as _checkpoint
        checkpoint_result = _checkpoint.run(role.doc)
        _checkpoint.report(checkpoint_result)
    if bcfg is not None and role_status == "idle" and view.freeze() is None and role.fill == "self":
        # a short queue is not a reason to idle while the board offers eligible work (measured
        # 2026-09-29: two lanes idle 2.5 h and 11.5 h beside 2 and 8 eligible candidates)
        excl = {item_key(x) for x in nxt} | {item_key(p["item"]) for p in passes}
        cands = candidate_items(spec, view, slug, excl)
        if cands:
            print(f"ERROR: idle while the board offers eligible items ({', '.join(cands)}): take one "
                  f"(`--active <item>`), list it in `--next`, or pass each with its reason "
                  f"(`--pass ITEM:CLASS[:suggest=ROLE][:note=TEXT]`, CLASS in {', '.join(PASS_CLASSES)}) "
                  f"(nothing written)")
            return 3
    reason = a.reason
    if not reason and len(nxt) < n_next:
        # the default reason is a claim about the board: check it rather than assert it (measured
        # 2026-09-29: two idle lanes carried "no further eligible items" beside 2 and 8 candidates)
        excl = {item_key(x) for x in [active] + nxt if x} | {item_key(p["item"]) for p in passes}
        cands = candidate_items(spec, view, slug, excl) if role.fill == "self" else []
        reason = (f"short queue: {len(cands)} eligible candidate(s) not taken ({', '.join(cands[:3])})"
                  if cands else "no further eligible items")
    version = int(prev.get("version", 0)) + 1
    plan = (f"{slug} queue v{version}: active={active or '-'} next={','.join(nxt) or '-'} status={role_status}"
            + (f"/{a.wait}" if a.wait else "") + f" claims={claims or '-'} done={[d for d, _, _ in dones] or '-'} "
            f"passes={[p['item'] + ':' + p['cls'] for p in passes] or '-'} asks={len(asks)}")
    if a.dry_run:
        print("[dry-run] " + plan)
        return 0
    # 1. local status: heartbeat, wait proof, telemetry (the ledger state event rides in the batch)
    import state as _state
    tns = argparse.Namespace(
        sid=spec.sid, slug=slug, to=role_status, sub=a.wait or "", holder=a.holder or "",
        rescan_min=rescan_min, monitor=a.monitor or "", target=a.target or "", from_state="", asks=asks,
        blocked_on=a.blocked_on or "",
        note=f"queue v{version}", channel="within-ecosystem", session="", ecosystem="", spec=getattr(a, "spec", ""),
        dir=None, no_ledger=True, ledger_dir="", dry_run=False)
    rc = _state.cmd_transition(tns)
    if rc != 0:
        return rc
    # 2. one ledger commit: done, claims, passes, state, queue
    sess = role.session
    for d, part, close in dones:
        key, verb = split_item(d)
        part = done_is_part(verb, part, close)
        led.append(slug, "done", _commit=False, item=key, verb=verb, kind=verb, url=a.url, sha=a.sha, part=part or None)
        if part:
            print(f"done {d}: your share only, {key} stays open for the others (--done-close ends it for every role)")
    for c in claims:
        key, verb = split_item(c)
        led.append(slug, "claim", _commit=False, item=key, verb=verb, src="queue", session=sess)
    try:  # a row claimed under another lane's active umbrella: that lane is told the row is not theirs to build
        import umbrella
        for to, text in umbrella.claim_mail(spec, view, slug, claims):
            led.append(slug, "msg", _commit=False, to=to, kind="info", text=text)
    except Exception:  # noqa: BLE001 - an umbrella note never fails a queue write
        pass
    for sender, text in view.decline_mail(slug, [(p["item"], p["note"] or p["cls"]) for p in passes]):
        led.append(slug, "msg", _commit=False, to=sender, kind="info", text=text)
    for p in passes:
        led.append(slug, "release", _commit=False, item=item_key(p["item"]), kind="decline", cls=p["cls"],
                   suggest=p["suggest"] or None, reason=p["note"] or p["cls"])
    for to, key, text in blocked_requests(spec, view, slug, a):
        # the holder hears it as work, not mail: a request wakes it, and health chases it unacked (wake, wake, page)
        led.append(slug, "msg", _commit=False, to=to, kind="request", ack=True, blocked=key, text=text)
        print(f"{to}: told you are blocked on it (request, wakes it; ack expected)")
    w = _state.read_wait(spec.sid, slug) if a.wait else None
    led.append(slug, "state", _commit=False, state=role_status, sub=a.wait or "", holder=a.holder or "",
               rescan_utc=(w or {}).get("rescan_utc", ""), target=a.target or "", note=f"queue v{version}",
               blocked_on=(a.blocked_on or None) if a.wait else None, tag=role.tag,
               session=sess, host=os.uname().nodename)
    qev = led.append(slug, "queue", _commit=False, version=version, active=active or None, next=nxt,
                     asks=asks or None, asks_held=held or None, reason=reason or None, status=role_status,
                     session=sess, tag=role.tag,
                     dropped=dropped or None, next_blocked=nb or None, next_blocked_meta=nb_meta or None,
                     restart_ready=True if a.restart_ready else None, lifecycle_checkpoint=checkpoint_result,
                     handover_deferral=({k: deferral[k] for k in ("until", "why", "cap_h", "cap_k", "expires")}
                                        if deferral else None))
    led.commit_own(slug, f"{spec.sid} {slug} queue v{version}")
    pushed = sync_push(led.root) if led.sync else True
    try:  # handover telemetry: a refreshed doc at a restart-ready boundary, and a new incarnation's first turn
        import context as _ctx
        if a.restart_ready:
            if _ctx.deferral(spec, role) is not None:  # ready for it after all: the deferral ends here
                _ctx.end_deferral(spec, role, "restart-ready")
            _ctx.note_ready(spec, role)
        _ctx.note_first_turn(spec, role)
    except Exception:  # noqa: BLE001 - telemetry never fails a queue write
        pass
    if deferral:
        import context as _ctx
        got, why_d = _ctx.defer(spec, role, defer_until, getattr(a, "defer_reason", ""))
        print(f"HANDOVER DEFERRED: {_ctx.deferral_text(spec, role, got)}. {_ctx.DEFER_COST}" if got is not None
              else f"WARNING: the handover deferral was not recorded: {why_d}")
    # 3. first-landed-wins re-check for the claims just made
    lost = []
    if claims:
        led.pull()
        v2 = View(led, spec)
        for c in claims:
            w2 = v2.winner(item_key(c))
            if w2 is not None and w2["by"] != slug:
                led.append(slug, "release", item=item_key(c), kind="lost-race", reason=f"{w2['by']} landed first [{w2['id']}]")
                lost.append(item_key(c))
    print(plan + f" [{qev['id']}]" + ("" if pushed else " (push pending: `shoal sync`)")
          + (f" CLAIM-LOST {lost}: re-run `next` and repick" if lost else ""))
    if active:
        try:
            import umbrella
            for line in umbrella.next_lines(spec, view, slug, active, []):
                if line.startswith("UMBRELLA "):
                    print(line)
        except Exception:  # noqa: BLE001
            pass
    if holds:
        print(f"note: {', '.join(sorted(holds))}: {HOLD_ADVICE}")
    if role_status == "active":
        print("note: status ACTIVE means you keep working in this turn. The LAST write of every turn is a sleep "
              "status: `queue --wait <sub> --holder .. --target ..` (arm the waiter first) or `queue --idle`, or "
              "`--active <next item>` and continue. A turn that ends while active is woken to CONTINUE.")
    ack_wakes(spec.sid, slug)
    return 4 if lost else 0


def ack_wakes(sid: str, slug: str) -> None:
    """A `queue` write answers the pending wake requests (`/tmp/<id>/wake-<slug>`) the role has seen: those its watcher
    delivered (sidecar `wake:<ts>` ids), and those written before its last `next` (the read cursor's time, which every
    non-peek `next` rewrites). One that is neither stays for the watcher to deliver. Measured 2026-11-29: a role's fresh session read `next` while the maintainer was
    offline, `offline off` queued its return wake 13 s later, and the boot turn's closing `queue` write removed that
    wake unseen, so the role's saved ask was never raised."""
    import json as _json
    path = os.path.join(state_dir(sid), f"wake-{slug}")
    try:
        read_at = datetime.datetime.fromtimestamp(os.path.getmtime(os.path.join(state_dir(sid), f"mail-read-{slug}")),
                                                  datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        read_at = ""  # never read here: every pending request is answered, as before
    try:  # the requests the role's watcher has delivered (`wake:<ts>` ids): the role saw those in its prompt
        from ledger_watch import load_sidecar, sidecar_path
        delivered = set(filter(None, load_sidecar(sidecar_path(sid, slug)).get("delivered", "").split(",")))
    except Exception:  # noqa: BLE001 - no sidecar: nothing is known delivered
        delivered = set()
    keep = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    ts = str(_json.loads(line).get("ts") or "")
                except ValueError:
                    continue
                if read_at and ts > read_at and f"wake:{ts}" not in delivered:
                    keep.append(line if line.endswith("\n") else line + "\n")
    except OSError:
        return
    try:
        if not keep:
            os.remove(path)
            return
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            fh.writelines(keep)
        os.replace(tmp, path)
        print(f"note: {len(keep)} wake request(s) arrived after your last `next` and stay pending: run `shoal next` "
              f"now and act on them")
    except OSError:
        pass


def cmd_freeze(a) -> int:
    """`freeze on|off`: a mode event from the maintainer, shown by every role's `next` (FREEZE ACTIVE,
    then FREEZE LIFTED for a day) and enforced by `job run`. Both edges wake every role with a
    session (--no-wake to skip): on, so each reaches a checkpoint; off, so each resumes."""
    try:
        spec, led, view = _load(a)
    except (LedgerError, OSError) as exc:
        print(f"ERROR: {exc}")
        return 1
    on = a.state == "on"
    if on == (view.freeze() is not None):
        print(f"freeze already {'on' if on else 'off'}; nothing to do")
        return 0
    text = (f"FREEZE {'ON' if on else 'LIFTED'}" + (f": {a.note}" if a.note else "")
            + (". Run `next` for what it binds." if on else ". Resume normal work; run `next`."))
    if a.dry_run:
        print(f"[dry-run] freeze {a.state}" + ("" if a.no_wake else "; wake every role with a session") + f" :: {text}")
        return 0
    led.append("user", "system", mode="freeze", state=a.state, note=a.note or None, _commit=False)
    if not a.no_wake:
        led.append("user", "msg", to="*", kind="info", text=text, wake=True, _commit=False)
    led.commit_own("user", f"{spec.sid} freeze {a.state}")
    pushed = sync_push(led.root) if led.sync and not a.no_sync else True
    print(f"freeze {a.state}" + ("" if a.no_wake else " (every role woken)") + ("" if pushed else " (push pending: `shoal sync`)"))
    return 0


def offline_defaults(a) -> None:
    """Fill --until/--note from the viewer config's `offline_defaults` when the command line
    leaves them empty (command line always wins)."""
    try:
        sys.path.insert(0, os.path.join(HERE, "ui"))
        import ui_status
        d = ui_status.ui_config().get("offline_defaults") or {}
    except Exception:  # noqa: BLE001 - config is a convenience, never a precondition
        return
    if isinstance(d, dict):
        a.until = a.until or str(d.get("until") or "")
        a.note = a.note or str(d.get("note") or "")


def cmd_offline_all(a) -> int:
    """`offline on|off --all`: every live shoal in this host's Herdr view (discovered specs,
    retired and viewer-hidden shoals excluded, the set `ui open` lays out). One shoal failing
    never stops the batch; the exit code says whether any failed."""
    sys.path.insert(0, os.path.join(HERE, "ui"))
    import ui_status
    paths = ui_status.discover_all("", None, False)
    if not paths:
        print("offline --all: no live shoals in view on this host")
        return 0
    print(f"offline {a.state} --all: {len(paths)} shoal(s) in view")
    shoals = [(os.path.basename(os.path.dirname(p)), p) for p in paths]
    return _offline_status(a, shoals) if a.state == "status" else _offline_toggle(a, shoals)


def cmd_offline(a) -> int:
    if bool(getattr(a, "all_shoals", False)) == bool(getattr(a, "sid", "")):
        print("ERROR: offline takes exactly one of --shoal ID or --all")
        return 1
    if getattr(a, "deliver", ""):
        return offline_return.run_file(a.deliver)  # the detached half of a return already recorded
    if a.state != "status":
        offline_defaults(a)
    if a.all_shoals:
        return cmd_offline_all(a)
    sids = list(dict.fromkeys(x.strip() for x in a.sid.split(",") if x.strip()))
    if len(sids) > 1 and (a.spec or getattr(a, "wakes_here", False)):
        print("ERROR: --spec and --wakes-here take one --shoal ID")
        return 1
    if a.state == "status":
        return _offline_status(a, [(x, a.spec) for x in sids])
    return _offline_toggle(a, [(x, "") for x in sids]) if len(sids) > 1 else _offline_one(a)


def _offline_status(a, shoals: list[tuple[str, str]]) -> int:
    """`offline status`: each shoal's mode, and how the wakes of its last detached return went on this host."""
    import copy
    rc, pulled = 0, set()
    for sid, path in shoals:
        one = copy.copy(a)
        one.sid, one.spec = sid, path
        try:
            _spec, _led, view = _load(one, pulled=pulled)
        except Exception as exc:  # noqa: BLE001 - one bad shoal never stops the rest
            print(f"{sid}: ERROR: {exc}")
            rc = 1
            continue
        m = view.modes.get("user-offline") or {}
        print(f"{sid}: " + (offline_banner(view).split(": do not wait", 1)[0] if m.get("state") == "on" else
                            "you are online" + (f" since {m['ts']}" if m.get("ts") else "")))
        for line in offline_return.status_lines(sid):
            print(line)
    return rc


# `offline off` across two shoals, ~8 roles holding ~30 asks, ran past the Herdr app's 30 s exec limit (2026-11-20):
# one GitHub read per ask reference in a row (0.3 to 0.4 s each, 22 s of the 33 s measured) and a ledger re-read per
# wake. The reads and the wakes now run a few at a time, and the listing waits a bounded time for GitHub.
OFFLINE_WAKES_AT_ONCE = 4  # a shoal's wakes; the sessions they stop and resume share the host's offline_return slots
REF_READS_AT_ONCE = 8  # GitHub reads for the return listing's staleness hints
# how long the command waits for them, over every shoal: the person is waiting too, and the woken roles check every ask
# again themselves. An ask not checked by then is listed without a hint
HINT_BUDGET_S = 5.0


def offline_targets(spec, view, on: bool) -> list[str]:
    """Who an offline toggle wakes. Going offline: roles waiting on the user (so they pivot). Coming back: roles holding
    open asks or waiting on the user (so they raise them now). Nobody else: a return wake is a cold turn of about 3M
    cost-eq (measured 2026-11-20..26: 25 of them, 74M), so every other role reads the return as mail at its next
    boundary."""
    out = []
    for r in spec.roles:
        q = view.current_queue(r.slug) or {}
        st = view.role_state(r.slug) or {}
        user_wait = st.get("state") == "waiting" and st.get("sub") in ("user-auth", "user-design", "user-feedback")
        if (on and user_wait) or (not on and (q.get("asks") or user_wait)):
            out.append(r.slug)
    return out


def split_targets(spec, targets: list[str]) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """(woken on this host, {other host: its roles}, parked roles). A remote role is woken by its own host, never this
    one. A parked role has no session to wake: it raises what it holds once unparked, so the toggle names it rather
    than report a wake that did nothing (measured 2026-11-27: a parked role holding a merge ask)."""
    from roles import host_of, is_local
    roles = {r.slug: r for r in spec.roles}
    here, remote, parked = [], {}, []
    for slug in targets:
        r = roles[slug]
        if getattr(r, "parked", None):
            parked.append(slug)
        elif is_local(r, spec):
            here.append(slug)
        else:
            remote.setdefault(host_of(r, spec), []).append(slug)
    return here, remote, parked


def parked_note(spec, view, slug: str, on: bool) -> str:
    if on:
        return "parked: no session to wake"
    n = len((view.current_queue(slug) or {}).get("asks") or [])
    held = f"{n} ask(s)" if n else "a wait on you"
    path = getattr(spec, "path", "") or "<spec>"
    return f"parked, so not woken; it holds {held} and raises them once back (`shoal unpark --spec {path} --only {slug}`)"


REMOTE_WAKE_TIMEOUT_S = 300  # another host's wakes: a few Claude stop+resumes of up to a minute each, a few at a time


def wakes_on_host(host: str, sid: str, state: str) -> str:
    """Ask `host` to wake its own roles for the toggle just recorded (`offline <state> --wakes-here`, which pulls the
    ledger first). Returns what it printed, or why it could not; its quorum still wakes them on a failure."""
    return _on_host(host, ["offline", state, "--shoal", sid, "--wakes-here"], "its quorum wakes them within minutes")


def _on_host(host: str, args: list[str], later: str) -> str:
    """Run one shoal command on `host` over its route. Returns what it printed, or why it could not (`later`: what
    happens instead)."""
    import subprocess
    import routes
    r = routes.route(host)
    if r is None:
        return f"no route to {host} (`[hosts.{host}]` in the host config); {later}"
    argv = routes.ssh_argv(r) + [routes.remote_cmd(r, *args)]
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=REMOTE_WAKE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"FAILED ({str(exc)[:120]}); {later}"
    out = " | ".join(x.strip() for x in (p.stdout + p.stderr).splitlines() if x.strip())
    return (out or "done") if p.returncode == 0 else f"FAILED rc={p.returncode} ({out[-200:]}); {later}"


def _wake_here(spec, led, slugs: list[str], on: bool, tag: str = "") -> dict:
    """Wake each of this host's `slugs` for the toggle, a few at a time; one role's failure never stops the rest.
    {slug: {"how", "s"}}. `tag` names the shoal in each line when a toggle covers several."""
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from health import request_wake
    reason = "USER-OFFLINE: the maintainer is away" if on else "USER-ONLINE: " + RETURN_PROTOCOL
    condition = "user-offline-on" if on else offline_return.RETURN_CONDITION
    banner = offline_banner(View(led, spec))  # read once (after the record), not once per wake
    print(f"waking {', '.join(slugs)}{tag}", flush=True)
    out = {}

    def wake(slug: str) -> dict:
        t = time.monotonic()
        try:
            how = request_wake(spec, slug, reason, condition, False, banner)
        except Exception as exc:  # noqa: BLE001 - one role's wake never stops the others or the listing
            how = f"FAILED ({str(exc)[:120]})"
        return {"how": how, "s": round(time.monotonic() - t, 1)}
    with ThreadPoolExecutor(max_workers=OFFLINE_WAKES_AT_ONCE) as pool:
        woken = {pool.submit(wake, s): s for s in slugs}
        for f in as_completed(woken):
            out[woken[f]] = f.result()
            print(f"  woke {woken[f]}{tag}: {out[woken[f]]['how']}", flush=True)
    return out


def _wakes_here(a) -> int:
    """`offline <state> --wakes-here`: this host's half of a toggle recorded on another one. It wakes this host's
    roles for the mode the ledger now shows and records nothing. A role that has written since the toggle has read it
    already, and is skipped."""
    try:
        spec, led, view = _load(a)
    except (LedgerError, OSError) as exc:
        print(f"ERROR: {exc}")
        return 1
    on = a.state == "on"
    m = (getattr(view, "modes", None) or {}).get("user-offline") or {}
    if m.get("state") != a.state or m.get("by") != "user":
        print(f"the ledger here does not show user-offline {a.state} yet; the quorum wakes these roles once it does")
        return 0
    since = str(m.get("ts") or "")
    here, _remote, parked = split_targets(spec, offline_targets(spec, view, on))
    fresh = [s for s in here if not (since and (view.last_by.get(s, "") or "") >= since)]
    if a.dry_run:
        print(f"[dry-run] would wake {fresh or 'nobody'}")
        return 0
    if fresh:
        _wake_here(spec, led, fresh, on)
    skipped = [s for s in here if s not in fresh]
    print(f"woke {fresh or 'nobody'}" + (f"; written since, not woken: {skipped}" if skipped else "")
          + (f"; parked: {parked}" if parked else ""))
    if on:
        print_question_holds(spec)
    return 0


def print_question_holds(spec) -> None:
    """`offline on`: each role on this host whose session is at an open question while a client is attached to it. The
    answer you or a seat send then waits for that client (ledger_watch.question_stays), so it is said now, with the
    command that ends it; nothing is detached for you, since you may be typing in it (2026-12-05/06: a view left open
    from another host held a role's answers for 9 hours after the maintainer went offline)."""
    try:
        import detach
        lines = detach.question_hold_lines(spec)
    except Exception as exc:  # noqa: BLE001 - the toggle never fails on this note
        lines = [f"  open questions with a client attached: not checked ({short(str(exc), 100)})"]
    for line in lines:
        print(line, flush=True)


def proxy_seats(view, since: str) -> list[str]:
    """Saved standalone seats on this host that wrote to this shoal (as `ext:<label>`) since `since`: the seats that
    acted for the maintainer while they were offline, found without a registration. A seat that signs its proxy
    actions `--by user` is not found here: register it (`offline on --proxy`, `[offline] operator_seats`)."""
    from standalone import load_standalone
    labels = {e["label"] for e in load_standalone() if e.get("label") and not e.get("host") and not e.get("dismissed")}
    wrote = {str(e.get("by"))[4:] for e in view.ledger.events()
             if str(e.get("by") or "").startswith("ext:") and str(e.get("ts") or "") >= since}
    return sorted(labels & wrote)


SEAT_LABEL_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")  # a seat label, as `ext:<label>` takes it


def parse_seat(text, here: str) -> dict | None:
    """{"label", "host"} for `<label>[@<host>]` (an `ext:` prefix is allowed) or a recorded {"label", "host"}, the
    host defaulting to `here`. None when the label is not one an outside seat can write as (`ext:<label>`)."""
    if isinstance(text, dict):
        label, host = str(text.get("label") or ""), str(text.get("host") or "")
    else:
        label, _, host = str(text or "").strip().partition("@")
    label, host = label.strip(), host.strip()
    label = label[4:] if label.startswith("ext:") else label
    if not SEAT_LABEL_RE.match(label) or len(label) > 32:
        return None
    return {"label": label, "host": host or here}


def seat_name(s: dict, here: str) -> str:
    return s["label"] if s["host"] == here else f"{s['label']}@{s['host']}"


def proxy_record(a, here: str) -> tuple[list[dict], str]:
    """(the seats `offline on` records, error): `--proxy` as given, else this host's `[offline] operator_seats` (an
    entry that is not `<label>[@<host>]` is skipped with a note). In the ledger, every host sees them."""
    given = list(getattr(a, "proxy", None) or [])
    out, seen = [], set()
    for text in given or config.operator_seats():
        s = parse_seat(text, here)
        if s is None:
            if given:
                return [], f"--proxy {text!r} is not <label>[@<host>] (a seat label: lowercase words joined by -)"
            print(f"  [offline] operator_seats: {text!r} skipped (not <label>[@<host>])")
            continue
        if (s["label"], s["host"]) not in seen:
            seen.add((s["label"], s["host"]))
            out.append(s)
    return out, ""


def seats_to_tell(view, cur: dict, here: str) -> list[dict]:
    """Every operator seat the return tells, each once: the union of the seats recorded with the offline mode
    (`offline on --proxy`, or the config of the host that ran it), this host's `[offline] operator_seats`, and the
    saved seats here that wrote to the shoal as `ext:<label>` while the maintainer was away (proxy_seats). A seat
    acting for the maintainer signs `--by user`, so only its registration finds it (2026-12-03)."""
    found: dict[tuple[str, str], dict] = {}
    texts = list(cur.get("proxy") or []) + config.operator_seats() + proxy_seats(view, str(cur.get("since") or cur.get("ts") or ""))
    for text in texts:
        s = parse_seat(text, here)
        if s is not None:
            found.setdefault((s["label"], s["host"]), s)
    return sorted(found.values(), key=lambda s: (s["host"] != here, s["host"], s["label"]))


def seat_return_text(sids: list[str], at: str, label: str) -> str:
    return (f"SHOAL {', '.join(sids)}: the maintainer is back (offline off at {at}). You acted for them while they "
            f"were away: report what you did and what is left to them now, and treat any overnight latitude as ended "
            f"unless they renew it. Roles' mail for you: `shoal show --shoal <id> --slug ext:{label}`.")


def tell_seat_here(label: str, sids: list[str], at: str) -> str:
    """One return message to a seat saved on this host, only between its turns (handoff_flow.wake_seat)."""
    import handoff_flow
    try:
        with offline_return.resume_slot():  # a seat is stopped and resumed like a role
            return handoff_flow.wake_seat(label, seat_return_text(sids, at, label))
    except Exception as exc:  # noqa: BLE001 - a seat that cannot be told never fails the toggle
        return f"not woken: {short(str(exc), 120)}"


def tell_on_host(host: str, label: str, sids: list[str], at: str) -> str:
    """Ask `host` to tell its own saved seat `label` of the return (`offline off --wakes-here --tell-seat`): a seat is
    woken only by its own host's harness, as a role is."""
    return _on_host(host, ["offline", "off", "--shoal", sids[0], "--wakes-here", "--tell-seat", label,
                           "--seat-shoals", ",".join(sids), "--at", at], "the seat is not told")


def note_seats(plan: dict, seats: list[dict], sid: str, at: str) -> None:
    """Add this shoal's return to `plan` ({(label, host): {"sids", "at"}}), so a return to several shoals tells each
    seat once, naming every shoal it acted for."""
    for s in seats:
        row = plan.setdefault((s["label"], s["host"]), {"sids": [], "at": at})
        if sid not in row["sids"]:
            row["sids"].append(sid)
        row["at"] = max(row["at"], at)


def tell_seats(plan: dict, here: str, sync: bool = True) -> list[tuple[str, str]]:
    """`offline off`: one message to each operator seat in `plan` (note_seats), wherever it lives: a seat here through
    handoff_flow.wake_seat, one on another host by that host (tell_on_host). A seat is no shoal role, so the return
    wakes and mail never reach one (2026-11-30: the operator seat learned of a 15:53Z return only from the
    maintainer; 2026-12-03: a seat signing `--by user`, the toggle on another host). [(seat, what happened)]; a seat
    that cannot be told never fails the toggle."""
    from concurrent.futures import ThreadPoolExecutor
    if not plan:
        return []
    out, jobs = [], {}
    with ThreadPoolExecutor(max_workers=min(OFFLINE_WAKES_AT_ONCE, len(plan))) as pool:
        for (label, host), row in sorted(plan.items(), key=lambda kv: (kv[0][1] != here, kv[0][1], kv[0][0])):
            name = seat_name({"label": label, "host": host}, here)
            if host == here:
                jobs[name] = pool.submit(tell_seat_here, label, row["sids"], row["at"])
            elif sync:
                jobs[name] = pool.submit(tell_on_host, host, label, row["sids"], row["at"])
            else:
                jobs[name] = None
        for name, f in jobs.items():
            if f is None:
                said = "not told: --no-sync, so its host is not asked"
            else:
                try:
                    said = f.result()
                except Exception as exc:  # noqa: BLE001 - a seat that cannot be told never fails the toggle
                    said = f"not told: {short(str(exc), 120)}"
            out.append((name, said))
    return out


def _tell_seats_here(a) -> int:
    """`offline off --wakes-here --tell-seat <label>`: this host's half of a return recorded on another host, for a
    seat saved here, on a host that may have no role to wake. It records nothing and wakes no role."""
    sids = [x for x in str(getattr(a, "seat_shoals", "") or a.sid or "").split(",") if x]
    for label in a.tell_seat:
        if a.dry_run:
            print(f"[dry-run] would tell seat {label} of the return to {', '.join(sids)}")
            continue
        print(f"seat {label}: {tell_seat_here(label, sids, getattr(a, 'at', '') or 'now')}", flush=True)
    return 0


def deferred_reminders(spec: ShoalSpec, view: View, now: datetime.datetime | None = None) -> list[str]:
    """The return summary's reminder of asks the maintainer deferred with no time (`--hold-until maintainer`) at least
    HOLD_REMIND_H ago: listed for them, never raised to them and never Needs you (they said they would come back)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cut = (now - datetime.timedelta(hours=HOLD_REMIND_H)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for r in spec.roles:
        for j, h in enumerate((view.current_queue(r.slug) or {}).get("asks_held") or [], 1):
            if ask_answers.held_by_maintainer(h) and str(h.get("at") or "") <= cut:
                out.append(f"  DEFERRED by you since {h.get('at') or '?'} (a reminder, not raised): {r.slug} [h{j} "
                           f"{ask_answers.ask_id(h.get('ask'))}] {ask_answers.first_line(h.get('ask'), 200)}")
    if out:
        out.append(f"{len(out)} ask(s) you deferred over {HOLD_REMIND_H} h ago: when ready, answer each with `shoal msg "
                   f"--to <role>` naming it, or ask the role to raise it")
    return out


def _offline_one(a) -> int:
    if getattr(a, "wakes_here", False):
        return _tell_seats_here(a) if getattr(a, "tell_seat", None) else _wakes_here(a)
    return _offline_toggle(a, [(a.sid, a.spec)])


def _offline_plan(a, on: bool, me: str, proxies: list[dict], pulled: set) -> dict | None:
    """What a toggle does in one shoal, read before its record; None when there is nothing to do (said). Raises when
    the shoal cannot be read."""
    spec, led, view = _load(a, pulled=pulled, strict=True)
    cur = view.user_offline()
    level = "autonomous" if on and getattr(a, "autonomous", False) else "offline"
    was = "" if cur is None else str(cur.get("level") or "offline")
    if on and cur is not None and level == was and not a.force:
        print(f"already {'offline' if was == 'offline' else 'offline, autonomous,'} since {cur.get('since') or cur['ts']} (pass --force to restate)")
        return None
    if not on and cur is None:
        print("maintainer already online; nothing to do")
        return None
    # one level to the other is no departure: the roles that waited on the maintainer have pivoted, so nobody is woken
    switch = bool(on and was and level != was)
    here, remote, parked = ([], {}, []) if switch else split_targets(spec, offline_targets(spec, view, on))
    if switch:  # what this command does not say again stays as it was
        a.until, a.note = a.until or str(cur.get("until") or ""), a.note or str(cur.get("note") or "")
        if not getattr(a, "proxy", None):
            proxies = list(cur.get("proxy") or []) or proxies
    asks = [] if on else [(r.slug, i, ask) for r in spec.roles
                          for i, ask in enumerate((view.current_queue(r.slug) or {}).get("asks") or [], 1)]
    seats = [] if on or cur is None else seats_to_tell(view, cur, me)
    if a.dry_run:
        print(f"[dry-run] user-offline {a.state}{f' (from {was} to {level})' if switch else ' (autonomous)' if level == 'autonomous' else ''}; would wake {here or 'nobody'}"
              + "".join(f"; would ask {h} to wake {', '.join(ss)}" for h, ss in sorted(remote.items()))
              + (f"; would list {len(asks)} recorded ask(s)" if asks else "")
              + (f"; would record operator seat(s) {', '.join(seat_name(s, me) for s in proxies)}" if proxies else "")
              + (f"; would tell seat(s) {', '.join(seat_name(s, me) for s in seats)}" if seats else ""))
        for slug in parked:
            print(f"  {slug}: {parked_note(spec, view, slug, on)}")
        if on:
            print_question_holds(spec)
        for line in rest_lines(view, spec, level if on else "", signed=can_sign(spec)[0] if level == "autonomous" else False):
            print(line)
        return None
    default, known = (spec.effective_repos or [""])[0], known_repos(spec)
    return {"spec": spec, "led": led, "view": view, "here": here, "remote": remote, "parked": parked, "asks": asks,
            "deferred": [] if on else deferred_reminders(spec, view), "seats": seats, "known": known,
            "level": level, "switch": switch, "proxies": proxies, "since": (cur.get("since") or cur["ts"]) if switch else None,
            "refs_of": [ask_refs(ask, default, known) for _, _, ask in asks]}


def can_sign(spec) -> tuple[bool, str]:
    """(whether this host can sign the autonomous mode for `spec`, why not): grants on, the maintainer's key here, and
    not held by an agent any session could sign with (grants.cmd_grant refuses that too)."""
    import grants
    key = grants.key_path()
    if not grants.enabled(spec):
        return False, "signed grants are off for this shoal"
    if not key or not os.path.exists(key):
        return False, "the grant key is not on this host"
    if grants.key_loaded(key):
        return False, "the grant key is loaded in ssh-agent (`ssh-add -d` it)"
    return True, ""


def rest_lines(view, spec, level: str, signed: bool) -> list[str]:
    """What the mode does to the grants signed `--while autonomous`, one line each way; nothing when there is none."""
    import grants
    if not grants.enabled(spec):
        return []
    mine = [e for e in view.grant_events if e.get("while") == "autonomous" and grants.state_of(view, spec, e) in ("active", "resting")]
    if not mine:
        return ["  no grant is signed for this mode (`shoal grant ... --while autonomous`): it gives nobody more authority"] \
            if level == "autonomous" else []
    names = ", ".join(f"{e['id']} [{e.get('role')}{' ' + e['kind'] if e.get('kind') else ''}]" for e in mine)
    return [f"  grants signed for the autonomous mode {'hold now' if level == 'autonomous' and signed else 'rest'}: {names}"]


def _offline_record(a, p: dict, proxies: list[dict]) -> dict:
    """The mode's record, committed here and not yet pushed (_offline_push pushes every shoal's at once). The autonomous
    level is signed, since grants depend on it; where it cannot be, the mode is still set and those grants rest."""
    import grants
    spec, led, auto = p["spec"], p["led"], p["level"] == "autonomous"
    ok, why = can_sign(spec) if auto else (False, "")
    fields = dict(mode="user-offline", state=a.state, until=a.until or None, note=a.note or None, proxy=proxies or None,
                  level="autonomous" if auto else None, since=p["since"])
    try:
        ev = led.append("user", "system", _push=False, _finalize=grants._sign_into if ok else None, **fields)
    except ValueError as exc:
        ok, why = False, str(exc)
        ev = led.append("user", "system", _push=False, **fields)
    if auto and ok and not grants.verify(ev):
        ok, why = False, "the signature does not verify against this host's allowed signers"
    if auto and not ok:
        print(f"  the autonomous mode is set but not signed ({why}): grants signed for it rest, and roles record asks as offline")
    p["signed"] = ok
    if p["switch"] and (getattr(spec, "features", None) or {}).get("workwake"):
        try:
            led.append(SYSTEM_WRITER, "msg", _push=False, to="*", kind="info", text=LEVEL_MAIL[p["level"]])
        except Exception as exc:  # noqa: BLE001 - the mode is recorded, and `next` says it
            print(f"  the mail about it was not written ({short(str(exc), 120)})", flush=True)
    if a.state == "off" and (getattr(spec, "features", None) or {}).get("workwake"):
        # mail, never a wake (features.workwake): the roles not woken re-verify what they deferred at their next
        # boundary. Without workwake every msg wakes its role, so none is sent
        try:
            led.append(SYSTEM_WRITER, "msg", _push=False, to="*", kind="info", text=RETURN_MAIL)
        except Exception as exc:  # noqa: BLE001 - the mode is recorded: its wakes go on
            print(f"  the return mail was not written ({short(str(exc), 120)})", flush=True)
    return ev


def _offline_push(plans: list[dict]) -> None:
    """Push each clone once, whatever the number of shoals in it. Another host cannot read a record that is not pushed,
    so it is not asked to wake: its quorum does, once the record arrives."""
    done = {}
    for p in plans:
        led = p["led"]
        why = "--no-sync"
        if led.sync:
            if led.root not in done:
                try:
                    done[led.root] = sync_push(led.root)
                except Exception as exc:  # noqa: BLE001 - recorded here: the local wakes go on
                    print(f"  push failed: {short(str(exc), 120)}", flush=True)
                    done[led.root] = False
            if done[led.root]:
                continue
            why = "push pending (`shoal sync`)"
            print(f"  {p['spec'].sid}: {why}", flush=True)
        if p["remote"]:
            print(f"  {why}: the record is not pushed, so {', '.join(sorted(p['remote']))} cannot read it yet; each "
                  f"host's quorum wakes its roles after `shoal sync`", flush=True)
            p["remote"] = {}


def _offline_list(p: dict, pending: dict, until: float) -> None:
    """The return listing of one shoal: every recorded ask with its staleness hint, waiting for GitHub until `until`
    (time.monotonic) at most, then the asks the maintainer deferred."""
    import time
    from concurrent.futures import wait
    spec, view, asks = p["spec"], p["view"], p["asks"]
    if asks:
        mine = {ref: pending[ref] for rs in p["refs_of"] for ref in rs if ref in pending}
        wait(list(mine.values()), timeout=max(0.0, until - time.monotonic()))
        late = {ref for ref, f in mine.items() if not f.done()}
        stale = unchecked = 0
        for (slug, i, ask), rs in zip(asks, p["refs_of"]):
            slow = bool(late.intersection(rs))
            hint = ask_hint(spec, view, ask, p["known"], live=False)  # every state read above, or left out as late
            stale += bool(hint)
            unchecked += slow
            print(f"  ASK {slug} [{i}]: {ask}{hint}" + (" (not checked: GitHub was slow)" if slow else ""))
        print(f"{len(asks)} recorded ask(s), {stale} likely stale"
              + (f", {unchecked} not checked against GitHub within {HINT_BUDGET_S:g} s" if unchecked else "")
              + ". Each woken role re-verifies its asks, drops the stale ones, and raises the rest to you as "
              f"prompted question sets (at most {ASKS_PER_SET} per set).")
    for line in p["deferred"]:
        print(line)
    sys.stdout.flush()


def _offline_toggle(a, shoals: list[tuple[str, str]]) -> int:
    """`offline on|off` over `shoals` ([(id, spec path or '')]): every shoal's record first, pushed once, then every
    wake, then the listing. At a return the wakes go on in a detached process (offline_return.start), so the person waits
    for none of them; `--wait`, and `offline on` always (what another host says of an open question a client holds is
    for the person leaving), run them in the command. One shoal that fails is said and never stops the rest; the exit
    code says whether any did, never whether a wake did (measured 2026-12-06: 26.5 s for two shoals, one after the
    other)."""
    import copy
    import time
    from concurrent.futures import ThreadPoolExecutor
    on, me, many = a.state == "on", config.server(), len(shoals) > 1
    if getattr(a, "autonomous", False) and not on:
        print("ERROR: --autonomous goes with `offline on`; `offline off` ends either level")
        return 1
    if getattr(a, "proxy", None) and not on:
        print("ERROR: --proxy registers operator seats with `offline on`; `offline off` tells every registered seat")
        return 1
    proxies, err = proxy_record(a, me) if on else ([], "")
    if err:
        print(f"ERROR: {err}")
        return 1
    clock, pulled, plans, seat_plan, rc = offline_return.Stages(), set(), [], {}, 0
    reads, pending, refs_until = None, {}, 0.0
    try:
        for sid, path in shoals:
            if many:
                print(f"-- {sid}", flush=True)
            one, t = copy.copy(a), time.monotonic()
            one.sid, one.spec = sid, path
            try:
                with clock.stage("load"):
                    p = _offline_plan(one, on, me, proxies, pulled)
                if p is None:
                    continue
                refs = sorted({r for rs in p["refs_of"] for r in rs if item_key(r) not in p["view"].done} - set(pending))
                if refs:
                    # the GitHub reads start now: they wake nobody, so they run while the records are written
                    reads = reads or ThreadPoolExecutor(max_workers=REF_READS_AT_ONCE)
                    pending.update({ref: reads.submit(ref_state, ref) for ref in refs})
                # the record first: every wake below reads, and a role woken by it finds, the new mode in the ledger
                with clock.stage("record"):
                    p["ev"] = _offline_record(one, p, p["proxies"])
            except Exception as exc:  # noqa: BLE001 - one bad shoal never stops the rest
                print(f"ERROR: {exc}", flush=True)
                rc = 1
                continue
            p["took"] = time.monotonic() - t
            plans.append(p)
            print(f"user-offline {a.state} [{p['ev']['id']}] recorded: you are "
                  + (("away, autonomous" if p["level"] == "autonomous" else "away") if on else "online"), flush=True)
            for line in rest_lines(p["view"], p["spec"], p["level"] if on else "", p.get("signed", False)):
                print(line, flush=True)
            for slug in p["parked"]:
                print(f"  {slug}: {parked_note(p['spec'], p['view'], slug, on)}", flush=True)
            note_seats(seat_plan, p["seats"], p["spec"].sid, p["ev"].get("ts") or "now")
        if not plans:
            return rc
        refs_until = time.monotonic() + HINT_BUDGET_S
        with clock.stage("push"):
            _offline_push(plans)
        job = {"state": a.state, "sync": all(p["led"].sync for p in plans),
               "seats": [{"label": k[0], "host": k[1], **row} for k, row in seat_plan.items()],
               "shoals": [{"sid": p["spec"].sid, "spec": getattr(p["spec"], "path", "") or "",
                           "ledger_dir": getattr(a, "ledger_dir", "") or "", "id": p["ev"]["id"],
                           "at": p["ev"].get("ts") or "", "here": p["here"], "remote": p["remote"],
                           "parked": p["parked"], "proxies": [seat_name(s, me) for s in p["proxies"]]} for p in plans]}
        with clock.stage("wakes"):
            _offline_wakes(a, job, plans, wait=on or bool(getattr(a, "wait", False)))
        with clock.stage("list"):
            for p in plans:
                if many and (p["asks"] or p["deferred"]):
                    print(f"-- {p['spec'].sid}: asks")
                _offline_list(p, pending, refs_until)
        for p in plans:
            offline_return.emit(p["spec"].sid, a.state, "command", clock.total(), clock.s, shoals=len(plans),
                                shoal_s=f"{p['took']:.2f}", asks=len(p["asks"]), refs=len(pending))
    finally:
        if reads:
            reads.shutdown(wait=False, cancel_futures=True)
    return rc


def _offline_wakes(a, job: dict, plans: list[dict], wait: bool) -> None:
    """The toggle's wakes: in this command when `wait`, or when a detached process cannot start; else in one."""
    owed = bool(job["seats"]) or any(s["here"] or s["remote"] for s in job["shoals"])
    if owed and not wait:
        try:
            log = offline_return.start(job)
            names = [r + (f" on {h}" if h else "") for s in job["shoals"]
                     for h, rs in [("", s["here"]), *sorted(s["remote"].items())] for r in rs]
            names += [f"seat {seat_name(s, config.server())}" for s in job["seats"]]
            print(f"waking in the background: {', '.join(names)}\n  how it went: `shoal offline status --shoal "
                  f"{','.join(s['sid'] for s in job['shoals'])}` ({log})", flush=True)
            return
        except Exception as exc:  # noqa: BLE001 - the wakes are owed: run them here
            print(f"  the wakes could not go to the background ({short(str(exc), 120)}): waking from here", flush=True)
    offline_return.run(job, {p["spec"].sid: (p["spec"], p["led"]) for p in plans})
    if job["state"] == "on":
        for p in plans:
            print_question_holds(p["spec"])


def add_parsers(sub) -> None:
    p = sub.add_parser("next", help="READ at a boundary: queue, offers, candidates, mail, waits (one call)")
    config.add_id_arg(p, required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--peek", action="store_true", help="read-only view for operators/reviewers: mail stays unread")
    p.add_argument("--spec", default="")
    p.add_argument("--no-sync", action="store_true")
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("queue", help="WRITE at a boundary: done/claims/passes/status + queue version, one commit")
    config.add_id_arg(p, required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--spec", default="")
    p.add_argument("--active", default="", help="the item worked now, repo#n:verb (claimed if not held)")
    p.add_argument("--next", default=None, help=f"comma list, at most the group's next_max (default {QUEUE_NEXT_MAX}); omit to keep the previous")
    p.add_argument("--idle", action="store_true", help="no active item (refused while a next item has no recorded "
                                                          "blocker: pop it or record it with --blocked)")
    p.add_argument("--blocked", action="append", default=[],
                   help="ITEM=BLOCKER for a next item that cannot start yet. BLOCKER is <role>:<repo#n> (a peer; it "
                        "sees BLOCKING), ask[:<what>] (your raised maintainer ask), upstream:<target>, lease:<key>, "
                        "order:<role>[:<why>] (it rests until that role sends you a request or an offer), "
                        "the item's own run (job:<name>, gh-run:<owner/repo>:<id>, az-build:<id>, time:<ISO UTC>) or "
                        "hold:<why> (free text: name an issue, an ask or a run instead when there is one); ITEM= "
                        "(empty) clears it. Recorded blockers persist while the item stays in next")
    p.add_argument("--done", action="append", help="repo#n:verb completed at this boundary (repeatable)")
    p.add_argument("--done-part", action="append", metavar="ITEM", help="as --done, for your share only: the item stays open for "
                   "the others (the default for `:review`)")
    p.add_argument("--done-close", action="append", metavar="ITEM", help="as --done, also for a `:review` or an item "
                   "another role holds or was offered: ends the item for every role")
    p.add_argument("--url", default="", help="evidence URL for --done")
    p.add_argument("--sha", default="")
    p.add_argument("--claim", action="append", help="extra claims (repeatable)")
    p.add_argument("--pass", dest="pass_", action="append", help="ITEM:CLASS[:suggest=ROLE][:note=TEXT]")
    p.add_argument("--wait", default="", help="waiting substate: local-ci|remote-ci|research-proto|research-window|session-blocked|user-auth|...")
    p.add_argument("--holder", default="")
    p.add_argument("--target", default="", help="lease:<key>|job:<name>|gh-run:<owner/repo>:<id>|gh-pr:<owner/repo>#<n>|gh-issue:<owner/repo>#<n>|"
                        "az-build:<id>; malformed or already-resolved targets are refused")
    p.add_argument("--rescan-min", type=float, default=90)
    p.add_argument("--blocked-on", default="", help="session-blocked waits: the blocking role[:repo#n]")
    p.add_argument("--monitor", default="")
    p.add_argument("--ask", action="append", help="record a blocking maintainer ask (user-offline mode)")
    p.add_argument("--asks-clear", action="store_true",
                   help="drop every recorded ask; needs --drop-reason (use --answered N per answered ask)")
    p.add_argument("--drop-ask", action="append", default=[], metavar="N|TEXT",
                   help="drop an ask that no longer applies, by number (1-based) or text; needs --drop-reason. "
                        "Unanswered drops are shown in `next` for disclosure to the maintainer")
    p.add_argument("--drop-reason", default="", help="why the dropped asks no longer apply (required)")
    p.add_argument("--answered", action="append", default=[], metavar="N|ID|TEXT",
                   help="remove an ask the maintainer answered (repeatable); prefer this to --asks-clear")
    p.add_argument("--hold-ask", action="append", default=[], metavar="N|hK|ID|TEXT",
                   help="an ask the maintainer answered 'hold until <time>' or deferred ('I'll review it and tell you'): "
                        "kept, out of Needs you and never raised until --hold-until (repeatable)")
    p.add_argument("--hold-until", default="", metavar="ISO|maintainer",
                   help=f"when held asks open again: an ISO UTC time (e.g. 2026-11-29T03:00Z), at most {HOLD_MAX_DAYS} "
                        "days away, or `maintainer`: no time, held until the maintainer comes back to it (an answer "
                        "naming it, or their asking for it)")
    p.add_argument("--reopen-ask", action="append", default=[], metavar="hK|ID|TEXT",
                   help="a held ask the maintainer came back to (asked for it): open again, to raise with the question "
                        "tool (repeatable)")
    p.add_argument("--reason", default="", help="why next is shorter than the maximum")
    p.add_argument("--restart-ready", action="store_true",
                   help="your start doc is refreshed and nothing is mid-flight: hand over to a fresh session here "
                        "(asked for by a CONTEXT line in `next` or a wake)")
    p.add_argument("--defer-handover", default="", metavar="job:<name>|time:<ISO UTC>",
                   help="hold your context handover until this end, for an active critical path only (a deferral grows "
                        "the context every later cold wake pays for): one at a time, ending at the earliest of this end, "
                        "features.health.context_defer_h (6 h) or context_defer_k (750k); needs --defer-reason")
    p.add_argument("--defer-reason", default="", help="why the handover cannot happen now (with --defer-handover)")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_queue)

    p = sub.add_parser("asks", help="a role's recorded asks as prompted question sets (live PR labels)")
    config.add_id_arg(p, required=True)
    p.add_argument("--spec", default="")
    p.add_argument("--slug", required=True)
    p.add_argument("--question-json", action="store_true", help="emit the sets as JSON for the question tool")
    p.add_argument("--force", action="store_true", help="print even while the maintainer is offline")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--ledger-dir", default="")
    p.set_defaults(func=cmd_asks)

    p = sub.add_parser("freeze", help="freeze mode for every role (before a restart or maintenance window): on|off")
    p.add_argument("state", choices=["on", "off"])
    config.add_id_arg(p, required=True)
    p.add_argument("--spec", default="")
    p.add_argument("--note", default="")
    p.add_argument("--no-wake", action="store_true", help="record the mode without waking every role")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_freeze)

    p = sub.add_parser("offline", help="user-offline mode for every role: on|off|status (--shoal ID[,ID], or --all in view)")
    p.add_argument("state", choices=["on", "off", "status"],
                   help="status: the mode, and how the wakes of the last return went")
    config.add_id_arg(p, required=False, default="")
    p.add_argument("--all", dest="all_shoals", action="store_true",
                   help="every live shoal in this host's Herdr view (hidden and retired excluded)")
    p.add_argument("--ledger-dir", default="")
    p.add_argument("--spec", default="")
    p.add_argument("--autonomous", action="store_true",
                   help="with `on`: you look in now and then, and the shoal decides what grants signed `--while "
                        "autonomous` cover instead of keeping it for you. From plain offline (or back, with `on` alone) "
                        "it changes the level and wakes nobody")
    p.add_argument("--until", default="", help="expected return (free text or ISO time)")
    p.add_argument("--note", default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--proxy", action="append", default=[], metavar="LABEL[@HOST]",
                   help="with `on`: a saved standalone seat acting for you while you are away (repeatable; HOST "
                        "defaults to this host). Recorded in the ledger, so `offline off` from any host tells it of "
                        "your return. Default: the host config's [offline] operator_seats")
    p.add_argument("--wait", action="store_true",
                   help="with `off`: wake the roles and tell the seats in this command, and return once each has been "
                        "(default: in the background, `offline status` says how it went; `on` always waits)")
    p.add_argument("--deliver", default="", help=argparse.SUPPRESS)  # the detached half of a return: its job file
    p.add_argument("--wakes-here", action="store_true", help=argparse.SUPPRESS)  # this host's half of a remote toggle
    # with --wakes-here: tell this host's saved seat of the return (no role is woken by that call)
    p.add_argument("--tell-seat", action="append", default=[], help=argparse.SUPPRESS)
    p.add_argument("--seat-shoals", default="", help=argparse.SUPPRESS)  # every shoal the seat acted for
    p.add_argument("--at", default="", help=argparse.SUPPRESS)  # the return's time, for the seat's message
    p.set_defaults(func=cmd_offline)
