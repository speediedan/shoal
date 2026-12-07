#!/usr/bin/env python3
"""Priority-table sources for self-filling roles (readme 5.k, 2026-09-20).

A source names a **board**: the shared, priority-ordered list of work that one or more shoals
draw from. It has its own name and life, and no owner among the shoals. Today a board is a
GitHub project or a label; the plan is to support any work list that meets a defined protocol.

A source is where a self-filling role looks when its queue is empty. The
only kind read here is a GitHub Projects (v2) board, in board order:
item order IS the priority (board convention: "the sessions pop
from the top"). Reading uses `gh api graphql` so the item's open/closed
state and repository come back in one call (`gh project item-list` omits
state, and a closed issue left on the board is the measured hygiene gap).

Spec shape (shoal.json `sources`):
  [{"kind": "github-project", "owner": "<owner>", "number": <project number>,
    "repos": ["<owner>/<repo>", ...],               # optional filter
    "skip_status": ["Done"]}]                        # optional

Per-role `scope` narrows further: {"repos": [...], "labels_any": [...],
"labels_none": [...]}. Candidates are returned in board order with their
position; the caller subtracts what the ledger already shows as taken.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import config  # sibling module: the package dir is on sys.path wherever this is imported

GH_ENV = dict(os.environ, PATH="/usr/bin:/bin:/usr/local/bin:" + os.environ.get("PATH", ""))
_CACHE: dict[str, tuple[float, list[dict]]] = {}
CLOSED: dict[str, bool] = {}  # `<owner>/<number>` -> whether its last read said the board is closed

QUERY = """
query($login:String!, $number:Int!, $after:String, $first:Int!) {
  %s(login:$login) {
    projectV2(number:$number) {
      title
      closed
      items(first:$first, after:$after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          status: fieldValueByName(name:"Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          content {
            __typename
            ... on Issue { number title state url
              repository { nameWithOwner }
              labels(first:20) { nodes { name } }
              milestone { title }
              assignees(first:5) { nodes { login } } }
            ... on PullRequest { number title state isDraft url
              repository { nameWithOwner }
              labels(first:20) { nodes { name } } }
          }
        }
      }
    }
  }
}
"""


def gh_graphql(query: str, **vars) -> dict:
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in vars.items():
        argv += (["-F", f"{k}={v}"] if isinstance(v, int) else ["-f", f"{k}={v}"])
    r = subprocess.run(argv, capture_output=True, text=True, timeout=90, env=GH_ENV)
    if r.returncode != 0:
        raise RuntimeError(f"gh api graphql failed: {r.stderr.strip()[-300:]}")
    return json.loads(r.stdout)


def project_pages(query: str, owner: str, number: int, first: int):
    """Each page of a board read, in board order: the `projectV2` node of `query` (a template whose `%s` is the owner
    kind, taking $login, $number, $after and $first), as a user project or else an organization one (the first page
    that reads decides). GitHub refuses some pages outright ("Something went wrong while executing your query") at a
    size it serves smaller: measured 2026-11-25, one board's 50-item page 6 failed on every read for three days, so
    that board's digest never refreshed, while 40 items passed and each item read alone. A refused page is asked again
    at half the size, down to one item, and the rest of the read keeps the smaller size."""
    after, scope, size = "", None, max(1, int(first))
    while True:
        data, err = None, ""
        for s in ([scope] if scope else ["user", "organization"]):
            try:
                d = gh_graphql(query % s, login=owner, number=int(number), after=after, first=size)
            except RuntimeError as exc:
                err = str(exc)
                continue
            node = (d.get("data") or {}).get(s) or {}
            if node.get("projectV2"):
                data, scope = node["projectV2"], s
                break
        if data is None:
            if err and size > 1:
                size = max(1, size // 2)
                continue
            raise RuntimeError(f"project {owner}/{number} not readable as user or organization project"
                               + (f": {err[-200:]}" if err else ""))
        CLOSED[f"{owner}/{number}"] = bool(data.get("closed"))
        if data.get("closed"):
            return  # a closed board offers nothing, whatever it still lists
        yield data
        pi = data["items"]["pageInfo"]
        if not pi.get("hasNextPage"):
            return
        after = pi.get("endCursor") or ""


def fixture_closed(owner: str, number) -> bool:
    """Test hook beside the board fixture: `SHOAL_BOARD_CLOSED=<owner>/<number>[,...]` names the closed boards."""
    key = f"{owner}/{number}"
    CLOSED[key] = key in (config.env("BOARD_CLOSED") or "").split(",")
    return CLOSED[key]


def closed_notes(sources: list[dict]) -> list[str]:
    """One line per board of these sources that its last read in this process found closed."""
    return [f"BOARD CLOSED {board_name(s)}: its items are not offered (reopen it, or take it out with "
            f"`shoal spec sources --remove`)" for s in sources or []
            if s.get("kind") == "github-project" and CLOSED.get(f"{s.get('owner')}/{s.get('number')}")]


def close_board(owner: str, number) -> None:
    """Close a GitHub project (`gh project close`): the only place shoal closes a board."""
    r = subprocess.run(["gh", "project", "close", str(number), "--owner", str(owner)], capture_output=True, text=True,
                       timeout=90, env=GH_ENV)
    if r.returncode != 0:
        raise RuntimeError(f"gh project close {number} --owner {owner} failed: {(r.stderr or r.stdout).strip()[-300:]}")


def board_name(src: dict) -> str:
    """A source's board in the form `--source` takes, without its filter."""
    if src.get("kind") == "github-label":
        return f"github-label:{'|'.join(src.get('repos') or []) or src.get('owner', '')}:{src.get('label')}"
    return f"github-project:{src.get('owner')}/{src.get('number')}"


def same_board(a: dict, b: dict) -> bool:
    """Whether two sources draw on one board: the same project, or the same label in a repository both read."""
    if a.get("kind") != b.get("kind"):
        return False
    if a.get("kind") == "github-label":
        ra, rb = ({r.lower() for r in x.get("repos") or []} for x in (a, b))
        return str(a.get("label")) == str(b.get("label")) and (bool(ra & rb) or not ra or not rb)
    return (str(a.get("owner")).lower(), str(a.get("number"))) == (str(b.get("owner")).lower(), str(b.get("number")))


def board_users(src: dict, specs: list, but: str = "") -> list[str]:
    """The live shoals among `specs` that draw on this source's board, except `but`."""
    return sorted({s.sid for s in specs if s.sid != but and not s.retired_utc
                   and any(same_board(src, x) for x in s.sources or [])})


def unfiltered_sharing(spec, specs: list) -> list[str]:
    """One warning per live shoal that shares a board with `spec` where neither reads it through a filter (a project
    source's `repos`). Claims live in each shoal's own ledger, so both could claim one item."""
    out = []
    for src in spec.sources or []:
        for sid in [] if spec.retired_utc else board_users(src, specs, but=spec.sid):
            theirs = [x for s in specs if s.sid == sid for x in s.sources or [] if same_board(src, x)]
            project = src.get("kind") != "github-label"
            if project and (src.get("repos") or all(x.get("repos") for x in theirs)):
                continue
            out.append(f"{board_name(src)} is shared with {sid}{' and neither filters it' if project else ''}: claims are "
                       f"kept per shoal, so both could take one item (give one shoal a filter: "
                       + ("a source with `:<owner>/<repo>`" if project else "a label of its own") + ")")
    return out


def live_specs(root: str = "") -> list:
    """Every live shoal's spec in the ledger clone (this host's, or `root`); one that does not load is left out."""
    import glob
    import layout
    from roles import ShoalSpec
    out = []
    for p in sorted(glob.glob(layout.spec_path(root or config.ledger_dir(), "*"))):
        try:
            s = ShoalSpec.load(p)
        except Exception:  # noqa: BLE001 - one unreadable spec never hides the others
            continue
        s.sid = s.sid or os.path.basename(os.path.dirname(p))
        if not s.retired_utc:
            out.append(s)
    return out


def board_fixture() -> list[dict] | None:
    """Test hook: `SHOAL_BOARD_FIXTURE=<path to a JSON list of items>` replaces every board read
    (this module and digest.fetch_board) with those items, in file order. Each item needs at
    least `repo` and `number`; the other board fields get neutral defaults. None when unset."""
    path = config.env("BOARD_FIXTURE")
    if not path:
        return None
    with open(path) as fh:
        raw = json.load(fh)
    return [fixture_item(d, i + 1) for i, d in enumerate(raw)]


def fixture_item(d: dict, pos: int) -> dict:
    """A test item (`repo` and `number` at least) with neutral defaults for every other board field."""
    repo = d.get("repo", "")
    short = repo.split("/", 1)[1] if "/" in repo else repo
    it = {"item": f"{short}#{d['number']}", "repo": repo, "number": d["number"], "kind": "issue",
          "title": "", "state": "OPEN", "status": "", "labels": [], "milestone": "", "assignees": [],
          "url": "", "draft": False, "project_item_id": "", "updated": "", "excerpt": "",
          "blocked_by": [], "parent": "", "sub_issues": 0, "linked_prs": []}
    it.update(d)
    it["pos"] = pos
    return it


def github_project_items(owner: str, number: int, ttl_s: float = 120) -> list[dict]:
    """Board items in board order: [{pos, item, repo, number, kind, title,
    state, status, labels, url, draft}]. Cached per process for ttl_s."""
    fixture = board_fixture()
    if fixture is not None:
        return [] if fixture_closed(owner, number) else fixture
    ck = f"{owner}/{number}"
    now = time.time()
    if ck in _CACHE and now - _CACHE[ck][0] < ttl_s:
        return _CACHE[ck][1]
    items: list[dict] = []
    for data in project_pages(QUERY, owner, number, 100):
        for n in data["items"]["nodes"]:
            c = n.get("content") or {}
            if not c or "number" not in c:
                continue  # draft notes
            repo = (c.get("repository") or {}).get("nameWithOwner", "")
            short = repo.split("/", 1)[1] if "/" in repo else repo
            items.append({
                "pos": len(items) + 1,
                "item": f"{short}#{c['number']}",
                "repo": repo, "number": c["number"],
                "kind": "pr" if c.get("__typename") == "PullRequest" else "issue",
                "title": c.get("title", ""), "state": c.get("state", ""),
                "status": ((n.get("status") or {}).get("name") or ""),
                "labels": [l["name"] for l in (c.get("labels") or {}).get("nodes", [])],
                "milestone": ((c.get("milestone") or {}).get("title") or ""),
                "assignees": [a["login"] for a in (c.get("assignees") or {}).get("nodes", [])],
                "url": c.get("url", ""), "draft": bool(c.get("isDraft")),
                "project_item_id": n.get("id", ""),
            })
    _CACHE[ck] = (now, items)
    return items


def candidates(sources: list[dict], scope: dict | None, taken: set[str],
               declined: set[str], limit: int = 5, ttl_s: float = 120) -> list[dict]:
    """Board-ordered eligible items for one role: open, not skip-status, in
    scope, not taken by anyone in the ledger, not declined by this role."""
    scope = scope or {}
    want_repos = {r.lower() for r in (scope.get("repos") or [])}
    any_l = set(scope.get("labels_any") or [])
    none_l = set(scope.get("labels_none") or [])
    out: list[dict] = []
    for src in sources or []:
        if src.get("kind") != "github-project":
            continue  # a `github-label` source is read by the digest (digest.fetch_label)
        src_repos = {r.lower() for r in (src.get("repos") or [])}
        skip = set(src.get("skip_status") or ["Done"])
        for it in github_project_items(src["owner"], int(src["number"]), ttl_s=ttl_s):
            if it["state"] not in ("OPEN", ""):
                continue
            if it["status"] in skip:
                continue
            if src_repos and it["repo"].lower() not in src_repos:
                continue
            if want_repos and not ({it["repo"].lower(), it["item"].split("#")[0].lower()} & want_repos):
                continue
            labels = set(it["labels"])
            if any_l and not (labels & any_l):
                continue
            if none_l and (labels & none_l):
                continue
            key = it["item"].lower()
            if key in taken or key in declined:
                continue
            out.append(dict(it, verb="review" if it["kind"] == "pr" else "fix",
                            source=f"github-project:{src['owner']}/{src['number']}"))
            if len(out) >= limit:
                return out
    return out


def project_url(src: dict) -> str:
    """A user project's board page. A digest records the page GitHub reports, which also covers an organization's."""
    return f"https://github.com/users/{src['owner']}/projects/{src['number']}"


def parse_source(spec: str) -> dict:
    """CLI forms: github-project:OWNER/NUMBER[:repo1|repo2], github-label:OWNER/REPO[|OWNER/REPO]:LABEL (the label is
    everything after the second colon, so a lane label such as `lane: x` keeps its own)."""
    if spec.startswith("github-label:"):
        _, repos, label = (spec.split(":", 2) + ["", ""])[:3]
        if not repos or "/" not in repos or not label.strip():
            raise ValueError(f"bad --source {spec!r} (want github-label:OWNER/REPO[|OWNER/REPO]:LABEL)")
        return {"kind": "github-label", "label": label.strip(), "repos": repos.split("|")}
    parts = spec.split(":")
    if len(parts) < 2 or parts[0] != "github-project" or "/" not in parts[1]:
        raise ValueError(f"bad --source {spec!r} (want github-project:OWNER/NUMBER[:repo|repo])")
    owner, number = parts[1].split("/", 1)
    src = {"kind": "github-project", "owner": owner, "number": int(number)}
    if len(parts) > 2 and parts[2]:
        src["repos"] = parts[2].split("|")
    return src


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("usage: sources.py OWNER PROJECT_NUMBER")
        sys.exit(2)
    owner, number = sys.argv[1:3]
    for it in github_project_items(owner, int(number)):
        print(f"{it['pos']:3d} {it['item']:<28} {it['state']:<6} {it['status']:<10} {it['title'][:60]}")
