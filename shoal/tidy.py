#!/usr/bin/env python3
"""Tidying a role's documents at its handover (docs/lifecycle.md, "At a handover"). No model calls here.

    shoal lifecycle tidy <start-doc> [--by WHO] [--commit-docs] [--record SHOAL:SLUG] [--dry-run] [--json]

A role handed over automatically never passes `queue --restart-ready`, so what that checkpoint asks of it (trim the start
doc, archive what nothing names, the deep pass when due) was never done: on 2026-12-16 no start doc of a group whose roles
restart every 1.5 to 2 h had been trimmed for weeks, and one deep pass was on record. So the relaunch does it:

1. `at_launch`, before the new session's brief: `doc-trim` on the start doc (lossless; seconds), and a record of what the
   new session owes (`tidy-<slug>.json` in the group's state directory).
2. `finish`, detached once the session is launched, so that the handover does not wait for it: commit the trimmed doc and its
   log through the repository's hook, then archive the role's own candidates where `[checkpoint] archive` is `auto`.
3. `lines`, in the new session's `next`: what was moved; the deep pass as its first task when `[deep_pass]` says it is
   due, until the log holds the marker; and a start doc over `[tiers] doc_max_bytes`.
4. `gate`, in `queue`: the first write of the session passes, a later one is refused while the doc it was launched on is
   still over the budget. The handover itself is never refused, and nothing is refused in a window the role declared
   (an active `--defer-handover`, or a `research-window` wait on a time at most WINDOW_MIN ahead) or under a freeze.

`features.tidy` false turns all four off. Nothing here may fail a launch, a `next` or a queue write."""
from __future__ import annotations

import datetime
import json
import os
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

TRIM_TIMEOUT_S = 60
WINDOW_MIN = 90
SINGLES_MAX = 40  # candidates tried one by one after a run over all of them was refused


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(ts: str) -> float | None:
    try:
        return datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def enabled(spec) -> bool:
    return (getattr(spec, "features", {}) or {}).get("tidy", True) is not False


def record_path(sid: str, slug: str) -> str:
    from roles import state_dir
    return os.path.join(state_dir(sid), f"tidy-{slug}.json")


def load(sid: str, slug: str) -> dict:
    try:
        with open(record_path(sid, slug)) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(sid: str, slug: str, d: dict) -> None:
    p = record_path(sid, slug)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as fh:
            json.dump(d, fh)
        os.replace(p + ".tmp", p)
    except OSError:
        pass


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _kb(n: int) -> str:
    return f"{n / 1024:.0f} KB"


def untrusted(lc: dict) -> str:
    """Why nothing here may write to this repository ('' when it may): it names a commit hook this host does not trust, and a
    plain `git commit` beside a declared hook is what the hook exists to prevent."""
    return next((n for n in lc["notes"] if n.startswith("hooks.commit ignored")), "")


def deep_due(doc: str, lc: dict, now: float | None = None) -> dict:
    """`deeppass.due` from the log beside the doc on disk. With no marker yet the pass is due only once the doc itself is
    `every_days` old: a new role has nothing to fold."""
    import deeppass
    import doctrim
    import refs
    now = time.time() if now is None else now
    dp = lc["values"]["deep_pass"]
    log = doctrim.log_path(doc)
    text = ""
    if log:
        with open(log, errors="replace") as fh:
            text = fh.read()
    d = deeppass.due(text, dp["every_days"], dp["every_restarts"], now)
    if not lc["repo"]:
        d.update(due=False, why="the start doc is in no git repository")
    elif d["last"] is None:
        born = refs._git(lc["repo"], "log", "--format=%ct", "--", os.path.realpath(doc)).split()
        if not born or now - float(born[-1]) < dp["every_days"] * 86400:
            d.update(due=False, why="no deep pass recorded, and the start doc is newer than one cadence")
    return d


def trim(doc: str, dry_run: bool = False) -> dict:
    """`shoal doc-trim --json` in a child: {spans, bytes, tags, log} moved, or {note: why nothing was}."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "cli.py"), "doc-trim", doc, "--json"]
                           + (["--dry-run"] if dry_run else []), capture_output=True, text=True, timeout=TRIM_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"note": f"doc-trim did not run: {str(exc)[:160]}"}
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return {"note": (r.stdout.strip() or r.stderr.strip() or f"doc-trim exited {r.returncode}").splitlines()[-1][:300]}
    if r.returncode or not d.get("spans"):
        return {}
    tags = sorted({t for s in d["spans"] for t in s["tags"]}, key=lambda t: int(t[1:]))
    return {"spans": len(d["spans"]), "bytes": d["moved_bytes"], "tags": [tags[0], tags[-1]], "log": d["log"]}


def at_launch(spec, role, last_host: str = "") -> dict:
    """Before the brief of a relaunched role: trim its start doc and record what the new session owes. {} when there is
    nothing to do. `last_host`: where the role last wrote; another host's checkout may not have its last edits, so a
    doc that comes from there is measured but not trimmed."""
    doc = os.path.abspath(os.path.expanduser(role.doc)) if role.doc else ""
    if not enabled(spec) or not os.path.isfile(doc):
        return {}
    import lifecycle
    lc = lifecycle.load(doc)
    rec: dict = {"at": _now(), "doc": doc, "cap": lc["values"]["tiers"]["doc_max_bytes"]}
    moved_here = bool(last_host) and last_host != os.uname().nodename
    if moved_here:
        rec["note"] = f"not trimmed: the role last wrote on {last_host}"
    elif untrusted(lc):
        rec["note"] = f"not trimmed: {untrusted(lc)}"
    else:
        got = trim(doc)
        if got.get("note"):
            rec["note"] = got["note"]
        elif got:
            rec["trim"] = got
    rec["finish"] = bool(lc["repo"]) and not moved_here and not untrusted(lc)
    d = deep_due(doc, lc)
    rec["deep"] = d["why"] if d["due"] else ""
    rec["bytes"] = _size(doc)
    rec["over"] = rec["bytes"] > rec["cap"]
    save(spec.sid, role.slug, rec)
    import context
    t = rec.get("trim") or {}
    context.emit_handover(spec, role, "tidied", spans=t.get("spans", 0), moved_bytes=t.get("bytes", 0), doc_bytes=rec["bytes"],
                          over=int(rec["over"]), deep_pass_due=int(bool(rec["deep"])), note=str(rec.get("note", ""))[:160])
    return rec


def finish(spec, role) -> str:
    """Start the detached half (the commit and the archive run) for the record `at_launch` just wrote."""
    import config
    from backends import spawn_detached
    from roles import state_dir
    rec = load(spec.sid, role.slug)
    if not rec.get("finish"):
        return ""
    log = os.path.join(state_dir(spec.sid), f"tidy-{role.slug}.log")
    argv = shlex.split(config.cli()) + ["lifecycle", "tidy", rec["doc"], "--by", role.slug, "--record", f"{spec.sid}:{role.slug}"]
    if rec.get("trim"):
        argv.append("--commit-docs")
    with open(log, "a") as fh:
        spawn_detached(argv, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, cwd=os.path.dirname(rec["doc"]))
    return f"tidying its documents in the background (log {log})"


def launch_text(rec: dict) -> str:
    """One line for the restart's own log."""
    t = rec.get("trim")
    bits = [f"doc-trim moved {t['spans']} span(s), {_kb(t['bytes'])}" if t else rec.get("note") or "nothing to trim",
            f"start doc {_kb(rec['bytes'])}" + (f", over {_kb(rec['cap'])}" if rec["over"] else "")]
    return "; ".join(bits + (["deep pass due"] if rec.get("deep") else []))


# ---- what the new session reads, and the gate -------------------------------------------------------

def window(spec, role, view) -> str:
    """The window the role declared and is in now ('' for none): an active handover deferral, or a research-window wait on a
    time at most WINDOW_MIN ahead. A wait on a job is no window: the wait is when a role has the time."""
    import context
    d = context.deferral(spec, role, record=False)
    if d is not None:
        return f"your handover deferral until {d.get('until', '?')}"
    st = view.role_state(role.slug) or {}
    kind, _, ref = str(st.get("target") or "").partition(":")
    end = _epoch(ref.strip()) if kind == "time" else None
    if st.get("state") == "waiting" and st.get("sub") == "research-window" and end is not None \
            and 0 <= end - time.time() <= WINDOW_MIN * 60:
        return f"your research window at {ref.strip()}"
    return ""


def _wrote(view, slug: str, rec: dict) -> bool:
    """The session launched at `rec` has written its queue at least once."""
    return str((view.queues.get(slug) or {}).get("ts") or "") > rec["at"]


def _log_name(doc: str) -> str:
    import doctrim
    log = doctrim.log_path(doc)
    return log or os.path.join(os.path.dirname(doc), "log.md") + " (create it and commit it)"


def lines(spec, role, view) -> list[str]:
    rec = load(spec.sid, role.slug) if enabled(spec) else {}
    if not rec or not os.path.isfile(rec["doc"]):
        return []
    import config
    import lifecycle
    out, doc, n = [], rec["doc"], _size(rec["doc"])
    win = window(spec, role, view)
    t = rec.get("trim")
    if t and not _wrote(view, role.slug, rec):
        span = t["tags"][0] if t["tags"][0] == t["tags"][1] else f"{t['tags'][0]} to {t['tags'][1]}"
        out.append(f"START DOC TRIMMED at your launch: {t['spans']} old block(s) ({span}, {_kb(t['bytes'])}) moved verbatim to "
                   f"{t['log']}, a pointer line in each place. If one still holds open work, write it into NEXT.")
    over = rec.get("over") and n > rec["cap"]
    if rec.get("deep") and deep_due(doc, lifecycle.load(doc))["due"]:
        when = f"right after {win}" if win else "the FIRST task of this session, before new work"
        out.append(f"DEEP PASS DUE ({rec['deep']}): {when}. One turn: rewrite {doc} to what is true now (history goes to "
                   f"{_log_name(doc)}; under {_kb(rec['cap'])}, now {_kb(n)}), run `{config.cli()} lifecycle deep-pass {doc}` and work "
                   "through its report, append the marker line it prints to the log, and commit by exact path. This line stays "
                   "until the log holds the marker.")
    if over:
        out.append(f"START DOC OVER BUDGET: {_kb(n)}, limit {_kb(rec['cap'])}. After this session's first `queue` write, further "
                   f"ones are refused until it is under" + (f" (not during {win})" if win else "") + f". Move history to "
                   f"{_log_name(doc)} and detail into the files it points to; never drop a decision in force.")
    return out


def gate(spec, role, view) -> str:
    """Why this `queue` write is refused ('' when it goes ahead). A doc brought under the budget once clears the gate for the
    rest of the session: growing again is the next launch's business."""
    rec = load(spec.sid, role.slug) if enabled(spec) else {}
    if not rec.get("over"):
        return ""
    n = _size(rec["doc"])
    if n <= rec["cap"]:
        save(spec.sid, role.slug, dict(rec, over=False, cleared=_now()))
        return ""
    if not _wrote(view, role.slug, rec) or view.freeze() is not None or window(spec, role, view):
        return ""
    return (f"your start doc is {_kb(n)}, over the {_kb(rec['cap'])} budget it was already over when this session was launched on it: "
            f"every later session reads it whole. Bring {rec['doc']} under the budget now (history to {_log_name(rec['doc'])}, "
            f"detail into the files it points to, decisions in force stay), commit both, then repeat this write")


# ---- the detached half ------------------------------------------------------------------------------

def _dirty(root: str, paths: list[str]) -> list[str]:
    r = subprocess.run(["git", "-C", root, "status", "--porcelain", "--", *paths], capture_output=True, text=True, timeout=60)
    return paths if r.returncode == 0 and r.stdout.strip() else []


def commit_docs(doc: str, lc: dict, by: str, dry_run: bool = False) -> str:
    """Commit the trimmed start doc and its log by exact path, through the repository's hook when it has one."""
    import archive
    import doctrim
    import refs
    repo = refs.Repo(os.path.dirname(doc))
    paths = [repo.rel(p) for p in (doc, doctrim.log_path(doc)) if p]
    paths = [p for p in paths if p]
    if not paths or any(p not in repo.mode for p in paths):
        return "not committed: the start doc or its log is not tracked"
    if not _dirty(repo.root, paths):
        return "nothing to commit"
    if dry_run:
        return f"would commit {', '.join(paths)}"
    rc, out = archive.hook_commit(repo.root, lc, f"{by}: start doc trimmed at its handover", paths)
    return f"committed {', '.join(paths)}" if rc == 0 else f"commit failed ({rc}): {archive._failure_excerpt(out)[:400]}"


def archive_candidates(doc: str, by: str, dry_run: bool = False) -> dict:
    """Archive the role's own candidates (`checkpoint.probe` in auto mode, unbounded). One refused file must not keep the
    others: when the whole run is refused, each is tried alone and the rest go together."""
    import archive
    import checkpoint
    cp = checkpoint.probe(doc)
    if cp.get("effective_mode") != "auto":
        return {"archived": [], "why": cp.get("skipped") or next(iter(cp["notes"]), "") or "archive mode is not auto"}
    argv = shlex.split(cp["commands"][0]) if cp.get("commands") else []
    if not argv:
        return {"archived": [], "why": "no candidates"}
    paths = argv[2:argv.index("--cross-owner")]
    policy = argv[argv.index("--cross-owner") + 1]
    reason = "unreferenced at a handover"

    def plan(ps):
        return archive.plan_archive(ps, reason, by, cross_owner=policy, strict=True)
    refused = {}
    try:
        p = plan(paths)
    except archive.Refused as exc:
        good = []
        for one in paths[:SINGLES_MAX] if len(paths) > 1 else []:
            try:
                plan([one])
                good.append(one)
            except archive.Refused as e:
                refused[one] = str(e).splitlines()[0][:300]
        if not good:
            return {"archived": [], "why": str(exc).splitlines()[0][:300], "refused": refused}
        paths = good
        try:
            p = plan(paths)
        except archive.Refused as e:
            return {"archived": [], "why": str(e).splitlines()[0][:300], "refused": refused}
    done = [a for a, _ in p.moves]
    if dry_run:
        return {"archived": done, "dry_run": True, "refused": refused}
    try:
        archive.apply(p, f"{by}: archive {len(done)} file(s) nothing names ({reason})")
    except archive.Refused as exc:
        return {"archived": [], "why": str(exc).splitlines()[0][:300], "refused": refused}
    return {"archived": done, "refused": refused}


def cmd_tidy(a) -> int:
    import lifecycle
    doc = os.path.abspath(os.path.expanduser(a.path))
    if not os.path.isfile(doc):
        print(f"tidy: no start doc at {doc}")
        return 2
    lc = lifecycle.load(doc)
    by = a.by or os.environ.get("SHOAL_SLUG") or "user"
    out: dict = {"doc": doc, "at": _now(), "dry_run": bool(a.dry_run)}
    why = "not in a git repository" if not lc["repo"] else untrusted(lc)
    if why:
        out["skipped"] = why
    else:
        try:
            if a.commit_docs:
                out["docs"] = commit_docs(doc, lc, by, a.dry_run)
            else:
                out["trim"] = trim(doc, a.dry_run)
                if out["trim"].get("spans"):
                    out["docs"] = commit_docs(doc, lc, by, a.dry_run) if not a.dry_run else "would commit the doc and its log"
            out["archive"] = archive_candidates(doc, by, a.dry_run)
        except Exception as exc:  # noqa: BLE001 - said in the record and the log; the next handover tries again
            out["error"] = str(exc)[:400]
    if a.record and not a.dry_run:
        sid, _, slug = a.record.partition(":")
        rec = load(sid, slug)
        if rec.get("doc") == doc:
            save(sid, slug, dict(rec, finished={k: v for k, v in out.items() if k != "doc"}))
    print(json.dumps(out, indent=1))
    return 1 if out.get("error") else 0


def add_parser(s) -> None:
    q = s.add_parser("tidy", help="what a handover does to a role's documents: trim the start doc, commit it and its log, "
                                  "archive the role's own candidates where the repository's archive mode is auto")
    q.add_argument("path")
    q.add_argument("--by", default="", help="who, in the commit message and the manifest (default $SHOAL_SLUG, else user)")
    q.add_argument("--commit-docs", action="store_true", help="the doc is trimmed already: commit it and its log first")
    q.add_argument("--record", default="", metavar="SHOAL:SLUG", help="add the outcome to the role's tidy record")
    q.add_argument("--dry-run", action="store_true")
    q.add_argument("--json", action="store_true", help="accepted for symmetry: the output is always JSON")
    q.set_defaults(func=cmd_tidy)
