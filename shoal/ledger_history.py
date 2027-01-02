#!/usr/bin/env python3
"""What changed in a group's part of the ledger repository that an append cannot do.

    shoal ledger-history --shoal H [--from REV] [--json]

Ledger files only grow, and the group's settings are saved through `shoal` verbs. Whoever can push can do otherwise: remove
or change lines, rewrite the branch, edit the settings. `check` compares the remote branch with where this clone last looked
(a ref of its own, `refs/shoal/checked/<id>`, which also keeps the old commits from being collected) and says what it finds.
The home host's health quorum runs it and tells the operator seat. It never stops a reader, and it undoes nothing.

Measured 2027-01-02 over 66,104 ledger commits of live groups: one had removed lines, a planned migration. Of the last 600
settings commits 25 changed more than sessions and counters.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
from ledger import git, has_remote, short  # noqa: E402
from layout import GROUPS_DIR, SPEC_FILE  # noqa: E402

OWN_SAVES = "shoal-own-saves"  # in the clone's .git: the settings commits this host made, newest last
OWN_KEEP = 2000
WALK_MAX = 3000  # commits to go through one by one (about 16 s); a longer gap is judged from its two ends, with no commit named
# settings that change with every restart, park or move: no news
ROUTINE = {"incarnation", "gen", "generations", "tooling", "snapshot_utc", "canonical"}
ROLE_ROUTINE = {"session", "seq", "parked", "provider_moved", "provider_pin", "grants"}
# what decides where a role works, what it is told to obey, and where events go
WEIGHTY = {"dir", "ledger", "home", "features", "role added", "roles.doc", "roles.dir", "roles.server"}


def ref_name(sid: str) -> str:
    return f"refs/shoal/checked/{sid}"


def _out(root: str, *argv: str) -> str:
    """git's answer, "" when it fails."""
    r = git(root, *argv, check=False, timeout=120)
    return r.stdout if r.returncode == 0 else ""


def tip(root: str) -> str:
    """The commit to judge: the remote branch as last fetched, or HEAD in a repository with no remote."""
    branch = _out(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    name = f"refs/remotes/origin/{branch}" if has_remote(root) else "HEAD"
    return _out(root, "rev-parse", "--verify", "--quiet", name + "^{commit}").strip()


def note_own_save(root: str, sha: str = "") -> None:
    """Remember HEAD (or `sha`) as a settings commit this host made. The caller holds the clone's Lock and has just made that
    commit: a save with nothing to commit notes nothing, or the newest commit of somebody else would pass as this host's."""
    sha = sha or _out(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").strip()
    if not sha:
        return
    path = os.path.join(root, ".git", OWN_SAVES)
    had = own_saves(root)
    if sha in had[-20:]:
        return
    try:
        if len(had) >= OWN_KEEP:
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w") as fh:
                fh.write("\n".join(had[-OWN_KEEP // 2:] + [sha]) + "\n")
            os.replace(tmp, path)
        else:
            with open(path, "a") as fh:
                fh.write(sha + "\n")
    except OSError:
        pass  # the save stands; the next check only says that another host made it


def own_saves(root: str) -> list[str]:
    try:
        with open(os.path.join(root, ".git", OWN_SAVES)) as fh:
            return fh.read().split()
    except OSError:
        return []


def own_unsent(root: str, upstream: str) -> set[str]:
    """What a rebase leaves alone (author, time, subject) of this host's own settings commits that `upstream` does not have."""
    own = set(own_saves(root))
    rows = [ln.split("\x02", 1) for ln in _out(root, "log", "--format=%H%x02%an%x02%ae%x02%at%x02%s", f"{upstream}..HEAD").splitlines()] if own else []
    return {what for sha, what in rows if sha in own}


def own_rebased(root: str, upstream: str, unsent: set[str]) -> None:
    """After a rebase: the same commits under their new names. The caller holds the clone's Lock."""
    if unsent:
        for ln in _out(root, "log", "--reverse", "--format=%H%x02%an%x02%ae%x02%at%x02%s", f"{upstream}..HEAD").splitlines():
            sha, what = ln.split("\x02", 1)
            if what in unsent:
                note_own_save(root, sha)


NUMSTAT = ("--numstat", "--no-renames", "--text", "--no-ext-diff", "--no-textconv")  # `--text`: a NUL byte hides nothing


def _removed(text: str) -> dict[str, int]:
    """{path: lines removed} from `--numstat` lines."""
    out = {}
    for ln in text.splitlines():
        part = ln.split("\t", 2)
        if len(part) == 3 and part[1] not in ("0", ""):
            out[part[2]] = int(part[1]) if part[1].isdigit() else 1
    return out


def removals(root: str, sid: str, old: str, new: str, walk: bool = True) -> list[dict]:
    """[{commit, who, when, files: {writer: lines}}] for every step from `old` to `new` that took lines out of the group's
    ledger, and one with no commit for lines that are gone with no step that says so."""
    where = f"{GROUPS_DIR}/{sid}/ledger/"
    name = lambda p: os.path.basename(p.strip('"'))  # noqa: E731
    out, seen = [], set()
    log = _out(root, "log", "--first-parent", "-m", "--reverse", "--format=%x01%H%x02%an%x02%cI", *NUMSTAT, f"{old}..{new}",
               "--", where) if walk else ""
    for block in log.split("\x01")[1:]:
        head, _, rest = block.partition("\n")
        sha, who, when = head.split("\x02")
        gone = _removed(rest)
        if gone:
            seen |= set(gone)
            out.append({"commit": sha, "who": who, "when": when, "files": {name(p): n for p, n in gone.items()}})
    left = {name(p): n for p, n in _removed(_out(root, "diff", *NUMSTAT, old, new, "--", where)).items() if p not in seen}
    if left:
        out.append({"commit": "", "who": "", "when": "", "files": left})
    return out


def _spec_at(root: str, sid: str, rev: str) -> dict | None:
    """The settings as of a commit; {} when there are none, None when they cannot be read."""
    text = _out(root, "show", f"{rev}:{GROUPS_DIR}/{sid}/{SPEC_FILE}")
    if not text:
        return {}
    try:
        d = json.loads(text)
        {r["slug"] for r in d.get("roles") or []}
        return d
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _field(change: str) -> str:
    return change.split(": ", 1)[0]


def spec_changes(a: dict, b: dict) -> list[str]:
    """What changed between two versions of the settings beside sessions and counters, each as `<field>: <new value>`."""
    val = lambda v: short(json.dumps(v, ensure_ascii=True), 80)  # noqa: E731
    out = [f"{k}: {val(b.get(k))}" for k in sorted(set(a) | set(b)) if k not in ROUTINE | {"roles"} and a.get(k) != b.get(k)]
    ra, rb = ({r["slug"]: r for r in x.get("roles") or []} for x in (a, b))
    for s in sorted(set(ra) | set(rb)):
        if s not in rb:
            out.append(f"role removed: {s}")
        elif s not in ra:
            out.append(f"role added: {s} (doc {val(rb[s].get('doc'))})")
        else:
            out += [f"roles.{k}: {s} {val(rb[s].get(k))}" for k in sorted(set(ra[s]) | set(rb[s]))
                    if k not in ROLE_ROUTINE and ra[s].get(k) != rb[s].get(k)]
    return sorted(out, key=lambda c: (_field(c) not in WEIGHTY, not c.startswith("role")))  # a page names the first three


def settings(root: str, sid: str, old: str, new: str, walk: bool = True) -> list[dict]:
    """[{commit, who, when, changes, weighty}] for the settings commits from `old` to `new` that this host did not make and
    that changed more than sessions and counters."""
    own = set(own_saves(root))
    out = []
    if not walk:
        changes = spec_changes(_spec_at(root, sid, old) or {}, _spec_at(root, sid, new) or {})
        return [{"commit": "", "who": "", "when": "", "changes": changes, "weighty": any(_field(c) in WEIGHTY for c in changes)}] \
            if changes else []
    log = _out(root, "log", "--first-parent", "--reverse", "--format=%H%x02%an%x02%cI", f"{old}..{new}", "--",
               f"{GROUPS_DIR}/{sid}/{SPEC_FILE}")
    for ln in log.splitlines():
        sha, who, when = ln.split("\x02")
        if sha in own:
            continue
        was, now = _spec_at(root, sid, sha + "~1"), _spec_at(root, sid, sha)
        if now is None:
            changes = ["unreadable: the last version that reads is used"]
        else:
            changes = spec_changes(was or {}, now)
        if changes:
            weighty = now is None or any(_field(c) in WEIGHTY for c in changes)
            out.append({"commit": sha, "who": who, "when": when, "changes": changes, "weighty": weighty})
    return out


def check(root: str, sid: str, old: str = "", keep: bool = True) -> dict:
    """{old, new, rewritten, removals, settings} since the last look, and with `keep` this look is the last one from now on.
    The first look of a clone finds nothing: there is nothing to compare with."""
    new = tip(root)
    last = old or _out(root, "rev-parse", "--verify", "--quiet", ref_name(sid) + "^{commit}").strip()
    out = {"old": last, "new": new, "rewritten": 0, "removals": [], "settings": []}
    if new and last and new != last:
        if git(root, "merge-base", "--is-ancestor", last, new, check=False).returncode != 0:
            # commits that were on the branch and are not any more. What is missing is judged from the tips alone
            out["rewritten"] = int(_out(root, "rev-list", "--count", f"{new}..{last}").strip() or 1)
        walk = int(_out(root, "rev-list", "--count", f"{last}..{new}").strip() or 0) <= WALK_MAX
        out["removals"] = removals(root, sid, last, new, walk)
        out["settings"] = settings(root, sid, last, new, walk)
    if new and keep and new != last:
        git(root, "update-ref", ref_name(sid), new, check=False)
    return out


def describe(sid: str, got: dict) -> list[dict]:
    """[{kind: lines|settings, weighty, text}]: at most one of each kind for one look, the first three commits named."""
    out = []
    gone, parts = got["removals"], []
    if got["rewritten"]:
        parts.append(f"the branch was rewritten: {got['rewritten']} commit(s) this clone had seen are no longer on it")
    for r in gone[:3]:
        files = ", ".join(f"{n} of {f}" for f, n in sorted(r["files"].items())[:4]) + (" .." if len(r["files"]) > 4 else "")
        parts.append(f"lines removed or changed: {files} " + (f"by commit {r['commit'][:12]} ({short(r['who'], 30)}, {r['when']})"
                                                             if r["commit"] else "(no single commit says it)"))
    if len(gone) > 3:
        parts.append(f"and {len(gone) - 3} more commit(s)")
    if parts:
        out.append({"kind": "lines", "weighty": True, "text": f"the ledger of {sid} changed in a way no append can: " + "; ".join(parts)
                    + f". Nothing was undone. Look: `shoal ledger-history --shoal {sid} --from {got['old'][:12]}`"})
    rows = got["settings"]
    if rows:
        said = "; ".join((f"{r['commit'][:12]} ({short(r['who'], 30)}): " if r["commit"] else "since the last look: ") + ", ".join(short(c, 110) for c in r["changes"][:3])
                         + (f" and {len(r['changes']) - 3} more" if len(r["changes"]) > 3 else "") for r in rows[:3])
        out.append({"kind": "settings", "weighty": any(r["weighty"] for r in rows),
                    "text": f"settings of {sid} changed by a push from elsewhere, not saved on {config.server() or 'this host'}: {said}"
                            + (f"; and {len(rows) - 3} more" if len(rows) > 3 else "")
                            + f". Look: `shoal ledger-history --shoal {sid} --from {got['old'][:12]}`"})
    return out


def cmd_ledger_history(a) -> int:
    from ledger import Ledger, LedgerError
    from roles import ShoalSpec, find_spec
    try:
        spec = ShoalSpec.load(find_spec(a.sid, a.spec))
        led = Ledger(spec.sid, root=spec.ledger_dir, sync=not a.no_sync)
        led.pull()
    except (OSError, ValueError, LedgerError) as exc:
        print(f"ERROR: {exc}")
        return 1
    old = ""
    if a.rev:
        old = _out(led.root, "rev-parse", "--verify", "--quiet", "--end-of-options", a.rev + "^{commit}").strip()
        if not old:
            print(f"ERROR: no commit {a.rev!r} in {led.root}")
            return 1
    got = check(led.root, spec.sid, old, keep=False)
    if a.json:
        print(json.dumps(got, indent=2))
    elif not got["old"]:
        print(f"nothing to compare with: the home host has not looked yet (--from <commit> names a start); now at {got['new'][:12]}")
    elif not (got["rewritten"] or got["removals"] or got["settings"]):
        print(f"ok: {got['old'][:12]}..{got['new'][:12]}: lines were only added, and no settings came from elsewhere")
    else:
        if got["rewritten"]:
            print(f"REWRITTEN {got['rewritten']} commit(s) after {got['old'][:12]} are no longer on the branch")
        for r in got["removals"]:
            print(f"LINES {r['commit'][:12] or '(no commit)'} {r['when']} {short(r['who'], 40)}: "
                  + ", ".join(f"{n} of {f}" for f, n in sorted(r["files"].items())))
        for r in got["settings"]:
            print(f"SETTINGS {r['commit'][:12] or '(no commit)'} {r['when']} {short(r['who'], 40)}: " + "; ".join(r["changes"]))
    return 1 if got["rewritten"] or got["removals"] else 0


def add_parser(sub) -> None:
    p = sub.add_parser("ledger-history", help="what changed in the ledger that no append can: lines removed or changed, a "
                                              "rewritten branch, settings pushed from elsewhere (read-only)")
    config.add_id_arg(p, required=True)
    p.add_argument("--spec", default="")
    p.add_argument("--from", dest="rev", default="", help="the commit to compare with (default: the home host's last look)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-sync", action="store_true")
    p.set_defaults(func=cmd_ledger_history)
