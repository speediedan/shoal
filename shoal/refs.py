#!/usr/bin/env python3
"""The reference graph of a role directory, and the start-doc roots this host knows (docs/refs.md). Read-only; no model
calls.

    shoal refs --roots [--all-hosts] [--json]
    shoal refs [<dir>] [--doc PATH | --shoal ID --slug S [--spec P]] [--root PATH ...] [--scope repo|dir]
               [--min-age-days N] [--history GLOB ...] [--exclude GLOB ...] [--json] [--check]
    shoal refs --resolve PATH [--from DOC] [--json]

`--resolve` says where a path a document names is now (`live`, `warm`, `cold`, `restored`, or `gone` when it was deleted
outside the archive protocol), from the manifests checked against the tree, with the command that reads or restores
it. It exits 1 when nothing resolves or the manifest and the tree disagree (`archive.resolve`).

`--roots` lists every start-doc path a live spec (not retired; any role, parked included, since an offer relaunches a
parked role from its doc) or a saved standalone session names. Archiving one of them breaks the next launch or
handover, and no file in the repository holding it says so.

`refs <dir>` classifies each tracked file in a role directory by what names it: `root` (a start doc, a brief, any
`--roots` path inside the directory), `live` (reachable from a root through live documents, or named by a live document
outside the directory), `history-only` (named only by history documents, such as the companion log), `superseded`
(front matter `status: superseded`, nothing live names it), `unreferenced`. It also reports untracked files, tracked
files deleted from the working tree, and dangling references from roots and live files. `--check` exits 1 on any of
those three. The classes are the input of archival: a root or live file is never a candidate.

A reference is any path-shaped token in a text file (a markdown link, a backticked path, plain prose), resolved relative
to the naming file (so a bare filename names its sibling), relative to the repository root, or as an absolute path into
the repository; a partial path of two or more components counts when no other tracked path ends with it. Tracked
symlinks reference their targets. Paths resolve against `git ls-files`, never the disk alone.
"""
from __future__ import annotations

import datetime
import fnmatch
import glob
import json
import os
import posixpath
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import config  # noqa: E402
import lifecycle  # noqa: E402
import layout  # noqa: E402
import standalone  # noqa: E402

ROOTS_V = 1
REFS_V = 1
# data tables too: a .csv or .tsv field that records a path (a data_dir column) is a reference a generator follows;
# TOKEN already stops at commas, tabs and quotes, so a field is a token
TEXT_EXT = {".md", ".sh", ".py", ".yaml", ".yml", ".json", ".jsonl", ".toml", ".txt", ".cfg", ".ini", ".csv", ".tsv"}
# the characters a path uses, so link syntax, backticks, quotes and brackets all delimit one
TOKEN = re.compile(r"[A-Za-z0-9_.~/+@%-]*[A-Za-z0-9_/]")
MD_LINK = re.compile(r"\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
FRONT = re.compile(r"^(status|keep)\s*:\s*(.+?)\s*$", re.I | re.M)
# outside Markdown the same fields may sit in a leading comment (`# keep: <reason>` after a shebang, `;;`, `///`); in
# Markdown `# keep:` is a heading, so only the bare form counts there
FRONT_COMMENT = re.compile(r"^(?:(?:#+|/{2,}|-{2,}|;+)\s*)?(status|keep)\s*:\s*(.+?)\s*$", re.I | re.M)
MD_EXT = {".md", ".markdown", ".mdx"}


DATA_EXT = {".csv", ".tsv"}
DATA_MAX_BYTES = 4 * 1024 * 1024


def readable(repo: "Repo", paths: list[str], values: dict) -> tuple[list[str], list[str]]:
    """(read, skipped): a data table (.csv, .tsv) larger than `[refs] data_max_bytes` is not read for references, so a
    large tracked dataset does not slow every scan; each caller says what it skipped."""
    cap = values.get("refs", {}).get("data_max_bytes", DATA_MAX_BYTES)
    read, skipped = [], []
    for p in paths:
        if posixpath.splitext(p)[1].lower() in DATA_EXT:
            try:
                size = os.path.getsize(os.path.join(repo.root, p))
            except OSError:
                size = 0
            if size > cap:
                skipped.append(p)
                continue
        read.append(p)
    return read, skipped


def text_ext(values: dict) -> set[str]:
    """The extensions read for references: TEXT_EXT plus the repository's `[refs] text_ext` (lifecycle values)."""
    extra = {e.lower() if e.startswith(".") else "." + e.lower() for e in values.get("refs", {}).get("text_ext", []) if e}
    return TEXT_EXT | extra


# ---- roots -----------------------------------------------------------------------------

def _spec_files() -> tuple[list[str], str]:
    root = config.ledger_dir()
    files = sorted(glob.glob(os.path.join(root, layout.GROUPS_DIR, "*", layout.SPEC_FILE)))
    pin = config.env("SPEC")
    if pin and os.path.isfile(pin) and os.path.abspath(pin) not in map(os.path.abspath, files):
        files.append(pin)
    return files, root


def _entry_docs(e: dict) -> list[str]:
    """The docs a standalone entry names: `doc`, and any other `*_doc` field (a handover doc)."""
    return [v for k, v in e.items() if (k == "doc" or k.endswith("_doc")) and isinstance(v, str) and v.strip()]


def roots(all_hosts: bool = False, refresh: bool = False) -> dict:
    """{v, hosts, unreachable, named, specs_from, specs_live, notes, roots: {abs path: [who, ...]}}. `who` is a dict: kind
    `role` (shoal, slug, parked) or kind `standalone` (label, host). The registry is per host, so without `all_hosts`
    other hosts' standalone seats are not seen; `hosts` says which were. With it, each routed host answers for itself
    (`_remote_roots`), and one that cannot is in `unreachable` with the reason. `named`: the hosts the live specs name, read
    or not, routed from here or not."""
    if refresh:
        from ledger import Ledger
        led = Ledger("roots", root=config.ledger_dir())
        if os.path.exists(os.path.join(led.root, ".git")) and not led.pull():
            raise RuntimeError("cannot refresh the ledger's live roots")
    here = config.server()
    out: dict = {"v": ROOTS_V, "hosts": [here], "unreachable": [], "named": [], "specs_from": "", "specs_live": 0, "notes": [],
                 "roots": {}}

    def add(path: str, base: str, who: dict) -> None:
        p = os.path.expanduser(path)
        if not os.path.isabs(p):
            if not base:
                # resolving against this process's cwd would name a file nobody meant: report it instead
                out["notes"].append(f"relative doc {path!r} of {who_text(who)} has no directory to resolve against")
                return
            p = os.path.join(os.path.expanduser(base), p)
        p = os.path.normpath(p)
        if who not in out["roots"].setdefault(p, []):
            out["roots"][p].append(who)

    files, out["specs_from"] = _spec_files()
    for f in files:
        try:
            d = json.load(open(f))
        except (OSError, ValueError) as exc:
            out["notes"].append(f"unreadable spec {f}: {exc}")
            continue
        if d.get("retired_utc"):
            continue
        out["specs_live"] += 1
        sid = d.get("shoal") or os.path.basename(os.path.dirname(f))
        out["named"] = sorted(set(out["named"]) | {str(x) for x in [d.get("home")] + [r.get("server") for r in d.get("roles", [])] if x})
        for r in d.get("roles", []):
            if (r.get("parked") or {}).get("ended"):
                continue  # a role its shoal's retirement has ended: its folder is the archive hook's to move
            if r.get("doc"):
                add(r["doc"], d.get("dir", ""), {"kind": "role", "shoal": sid, "slug": r.get("slug", ""),
                                                 "parked": bool(r.get("parked"))})
    for e in standalone.load_standalone(raw=True):
        for doc in _entry_docs(e):
            add(doc, e.get("cwd") or "", {"kind": "standalone", "label": e.get("label") or str(e.get("session", ""))[:12],
                                          "host": e.get("host") or here})
    if all_hosts:
        import routes
        for server in sorted(routes.routes()):
            if server == here:
                continue
            got, why = _remote_roots(server, True) if refresh else _remote_roots(server)
            if got is None:
                out["unreachable"].append({"host": server, "reason": why})
                continue
            out["hosts"] += [h for h in got.get("hosts") or [server] if h not in out["hosts"]]
            out["named"] = sorted(set(out["named"]) | set(got.get("named") or []))
            for p, whos in (got.get("roots") or {}).items():
                for w in whos:
                    if w not in out["roots"].setdefault(p, []):
                        out["roots"][p].append(w)
    return out


ROOTS_CACHE_S = 120


def _remote_roots(server: str, refresh: bool = False) -> tuple[dict | None, str]:
    """(the routed host's own `refs --roots --json`, "") or (None, why not). Its standalone listing carries no docs,
    so the host is asked for its roots directly: its registry and its specs, from its own clone. Cached briefly, so a
    commit hook run in a burst asks once."""
    import routes
    r = routes.route(server)
    if r is None:
        return None, "no route"
    key = f"refs-roots-{server}"
    c = None if refresh else routes._cached(key, ROOTS_CACHE_S)
    if c is not None and isinstance(c.get("got"), dict):
        return c["got"], ""
    try:
        args = ["refs", "--roots", "--json"] + (["--refresh"] if refresh else [])
        res = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, *args)],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"no answer ({exc.__class__.__name__})"
    if res.returncode != 0:
        tail = (res.stderr.strip().splitlines() or [f"exit {res.returncode}"])[-1][:160]
        return None, f"`refs --roots` failed there ({tail}): unreachable, or a shoal too old to have it"
    try:
        got = json.loads(res.stdout)
    except ValueError:
        return None, "its answer is not JSON"
    if not isinstance(got, dict) or got.get("v") != ROOTS_V:
        return None, f"its answer is contract v{got.get('v') if isinstance(got, dict) else '?'}, this host reads v{ROOTS_V}"
    routes._store(key, {"got": got})
    return got, ""


def who_text(w: dict) -> str:
    if w.get("kind") == "role":
        return f"role {w.get('slug')} of {w.get('shoal')}" + (" (parked)" if w.get("parked") else "")
    return f"standalone session {w.get('label')} on {w.get('host')}"


# ---- the repository ----------------------------------------------------------------------

GIT_TIMEOUT_S = 60


def _git(repo: str, *args: str) -> str:
    """A git call that cannot hang its caller (a commit hook among them) on a held lock."""
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args)}: no answer in {GIT_TIMEOUT_S} s (a held lock?)") from None
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def _matches(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) or fnmatch.fnmatchcase(posixpath.basename(path), g) for g in globs)


class Repo:
    def __init__(self, any_path: str):
        d = any_path if os.path.isdir(any_path) else os.path.dirname(any_path)
        self.root = os.path.realpath(_git(d, "rev-parse", "--show-toplevel").strip())
        self.mode: dict[str, str] = {}
        for rec in _git(self.root, "ls-files", "-s", "-z").split("\0"):
            if rec:
                meta, path = rec.split("\t", 1)
                self.mode[path] = meta.split()[0]
        self.dirs = set()
        for p in self.mode:
            d = posixpath.dirname(p)
            while d and d not in self.dirs:
                self.dirs.add(d)
                d = posixpath.dirname(d)

    def rel(self, path: str) -> str | None:
        p = os.path.expanduser(path)
        if os.path.isabs(p):
            # resolve the directory, never the file: a start doc that is a symlink is named by its own path
            p = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
        if os.path.isabs(p):
            return os.path.relpath(p, self.root) if (p + "/").startswith(self.root + "/") else None
        return posixpath.normpath(p)

    def exists(self, rel: str) -> bool:
        return rel in self.mode or rel in self.dirs

    def read(self, rel: str) -> str:
        try:
            with open(os.path.join(self.root, rel), errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""


def link_target(repo: "Repo", rel: str) -> str | None:
    """The repository-relative path a tracked symlink resolves to, through any chain and whether its link text is
    relative or absolute; None when it leaves the repository or cannot be read."""
    try:
        t = repo.rel(os.path.realpath(os.path.join(repo.root, rel)))
    except OSError:
        return None
    return t if t and not t.startswith("..") and t != rel else None


def candidates(token: str, here: str, repo: Repo) -> set[str]:
    """Repository-relative paths a token could name from a file in directory `here`."""
    tok = token.split("#", 1)[0].rstrip(".,:;")
    if not tok or "://" in tok or tok.startswith(("http:", "https:", "mailto:")):
        return set()
    if tok.startswith(("/", "~")):
        r = repo.rel(tok)
        return {r.rstrip("/")} if r and not r.startswith("..") else set()
    out = {posixpath.normpath(posixpath.join(here, tok)), posixpath.normpath(tok)}
    return {c.rstrip("/") for c in out if not c.startswith("..") and c != "."}


def edges_to(repo: "Repo", targets: list[str], referrers: list[str], tier,
             progress: dict | None = None) -> dict[str, list[dict]]:
    """{target: [{file, line, tier}]}: where each target path is named, by the extraction contract (module docstring),
    among the `referrers` (text files) and every tracked symlink that is not excluded. `tier(path)` classes a referrer.
    `progress`: a scan budget (`reference_spans`)."""
    edges: dict[str, list[dict]] = {p: [] for p in targets}
    for s in reference_spans(repo, targets, referrers, tier, progress=progress):
        edges[s["target"]].append({"file": s["file"], "line": s["line"], "tier": s["tier"]})
    return edges


# a run of the characters a path component uses: TOKEN's characters without `/`
COMPONENT = re.compile(r"[A-Za-z0-9_.~+@%-]+")
COMPONENT_TAIL = ".~+@%-"  # what TOKEN drops from a token's end (it ends on a letter, digit, `_` or `/`)


def _components(text: str) -> set[str]:
    """Every path component any token of `text` can have: each run of component characters, and the run without the
    trailing characters a token cannot end on. A token that names a target resolves to a path whose basename is one of
    its components, so this set holds every basename the text can name, from one regex pass in C instead of a
    substring search per target (800 targets took 4 s over a 2,800-file synthetic repository, 2026-12-05)."""
    out = set(COMPONENT.findall(text))
    out |= {c.rstrip(COMPONENT_TAIL) for c in out if c[-1] in COMPONENT_TAIL}
    return out


def reference_spans(repo: "Repo", targets: list[str], referrers: list[str], tier, dirs: frozenset = frozenset(),
                    progress: dict | None = None):
    """Every reference to a target, one dict each: `file`, `line`, `tier`, `target`, `form`, `written`, `ambiguous`.

    A text reference also has `start` and `end`, character offsets into the file's text of the token's path part (the
    token without an `#anchor` or trailing `.,:;`, which is what resolves), and `written` is that text; `form` is how it
    names the target: `relative` to the naming file, `repo` (relative to the repository root), `absolute`, `home` (`~/`)
    or `suffix` (a unique partial path). A tracked symlink has `form` `symlink`, `line` 0 and its link text as `written`.
    `ambiguous` marks a token that resolves to more than one target. `edges_to` and `shoal archive --cross-owner
    rewrite` share this one extraction, so what counts as a reference and what gets rewritten cannot disagree.

    A target in `dirs` is a directory: it is named only by a token written with a `/` (`archive/`, `x/archive`), since a
    bare word (prose's "archive") would resolve beside the naming file and has no extension to tell it from a name.

    `progress` ({"deadline": monotonic time}) bounds the read: referrers are read in order until the deadline passes,
    then the rest are skipped; it records `read` (referrers read, summed over calls) and `stopped` (True once any were
    skipped), so the caller can say its result is partial."""
    # every way of naming a target contains its basename, so one search skips the files, lines and tokens that cannot
    # hold a reference before any path is resolved (substring tests, not one regex alternation: Python's re tries every
    # alternative at every position, which cost 10 s on a 55-file directory against a 28 MB repository; `in` takes 1)
    names = sorted({posixpath.basename(p) for p in targets})
    tails: dict[str, int] = {}
    for q in list(repo.mode) + sorted(repo.dirs):  # directories too: an emptied directory is a target like a file
        parts = q.split("/")
        for k in range(2, len(parts) + 1):  # the whole path too, so a root-level `a/b.md` makes `x/a/b.md` ambiguous
            t = "/".join(parts[-k:])
            tails[t] = tails.get(t, 0) + 1
    suffixes = {"/".join(p.split("/")[-k:]): p for p in targets for k in range(2, len(p.split("/")))
                if tails.get("/".join(p.split("/")[-k:])) == 1}
    wanted = set(targets)
    # every target a directory (scan's subdirectory pass): only a token with a `/` can name one outside a data table.
    # Their basenames are short common words (`tools`, `a`), so without this every token of every file was resolved:
    # 17 of 22 s of a checkpoint on a synthetic 800-file, 7 MB role directory (2026-12-05)
    only_dirs = bool(wanted) and wanted <= set(dirs)
    name_set = set(names)
    # few names (the subdirectory pass): a substring test per name is cheaper than splitting the text
    few = len(names) <= 64
    for src in referrers:
        if progress is not None:
            if progress.get("stopped") or time.monotonic() > progress["deadline"]:
                progress["stopped"] = True
                break
            progress["read"] = progress.get("read", 0) + 1
        text = repo.read(src)
        present = [x for x in names if x in text] if few else sorted(name_set & _components(text))
        if not present:
            continue
        here = posixpath.dirname(src)
        data = posixpath.splitext(src)[1].lower() in DATA_EXT
        offset = 0
        for n, line in enumerate(text.splitlines(True), 1):
            at, offset = offset, offset + len(line)
            if only_dirs and not data and "/" not in line:
                continue
            if not any(x in line for x in present):
                continue
            for m in TOKEN.finditer(line):
                if line[m.end():m.end() + 1] in ("<", "{", "*", "$"):
                    continue  # a placeholder or glob continues the token
                tok = m.group(0)
                if only_dirs and not data and "/" not in tok:
                    continue  # a bare word names no directory (below), so it cannot name any of these targets
                if not any(x in tok for x in present):
                    continue
                written = tok.split("#", 1)[0].rstrip(".,:;")
                named, form = candidates(tok, here, repo) & wanted, ""
                if not named and tok.rstrip("/.,:;") in suffixes:
                    named, form, written = {suffixes[tok.rstrip("/.,:;")]}, "suffix", tok.rstrip("/.,:;")
                named -= {src}
                if "/" not in written and not (data and _whole_field(line, m.start(), m.start() + len(written))):
                    named -= dirs  # a bare word names no directory; a whole data-table field may (a data_dir column)
                for t in sorted(named):
                    yield {"file": src, "line": n, "tier": tier(src), "target": t, "start": at + m.start(),
                           "end": at + m.start() + len(written), "written": written,
                           "form": form or _form(written, here, t), "ambiguous": len(named) > 1}
    for p, mode in repo.mode.items():
        if mode == "120000" and tier(p) != "excluded":
            link = os.readlink(os.path.join(repo.root, p))
            t = posixpath.normpath(posixpath.join(posixpath.dirname(p), link))
            if t in wanted and t != p:
                yield {"file": p, "line": 0, "tier": "symlink", "target": t, "written": link, "form": "symlink",
                       "ambiguous": False}


def _whole_field(line: str, start: int, end: int) -> bool:
    """True when line[start:end] is a whole delimited field: a comma, tab or quote (or the line's edge) on both sides,
    spaces between them aside."""
    body = line.rstrip("\r\n")
    # spaces may sit between a delimiter and the field (`a, run1`); a tab is a delimiter, not padding
    before, after = body[:start].rstrip(" "), body[end:].lstrip(" ")
    return (not before or before[-1] in ',\t"') and (not after or after[0] in ',\t"')


def _form(written: str, here: str, target: str) -> str:
    """How a token that `candidates` resolved to `target` names it, from a file in directory `here`."""
    if written.startswith("/"):
        return "absolute"
    if written.startswith("~"):
        return "home"
    return "relative" if posixpath.normpath(posixpath.join(here, written)) == target else "repo"


COMPANION = re.compile(r"^(?P<stem>.+?)_(?:start(?:_[^/]*)?|plan_state)\.md$")


def companion_log(root: str, tracked) -> str | None:
    """The companion log the start-doc contract recommends beside a start doc: `<stem>_log.md` for `<stem>_start*.md` or
    `<stem>_plan_state.md`, and for a bare `plan_state.md` the directory's only `*_log.md`, else its `log.md`. Live by contract, linked or
    not: a role's own log is not an archive candidate while its start doc is a root."""
    d, b = posixpath.dirname(root), posixpath.basename(root)
    m = COMPANION.match(b)
    if m:
        c = posixpath.join(d, m.group("stem") + "_log.md")
        return c if c in tracked else None
    if b == "plan_state.md":
        logs = [p for p in tracked if posixpath.dirname(p) == d and p.endswith("_log.md")]
        plain = posixpath.join(d, "log.md")
        return logs[0] if len(logs) == 1 else plain if plain in tracked else None
    return None


def scan(directory: str, docs: list[str] | None = None, extra_roots: list[str] | None = None, scope: str = "repo",
         min_age_days: float | None = None, history: list[str] | None = None, exclude: list[str] | None = None,
         known_roots: dict | None = None, now: float | None = None, age_floor_all: bool = False,
         deadline: float | None = None) -> dict:
    """Classify a role directory's files and list its archive candidates (docs/refs.md). `age_floor_all` applies
    `min_age_days` to every candidate class, not only `unreferenced`: an automatic pass must not take a history-only
    file of work still running (a script written hours ago is history-only too).

    `deadline` (a `time.monotonic()` value) bounds reading referrers: the directory's own files first, then the rest
    of the repository. When it passes, the scan stops reading and returns `partial` ({read, of}); its classes and
    candidates then rest on the files read, so a file only an unread one names reads as unreferenced: a caller treats a
    partial scan's candidates as unknown."""
    repo = Repo(directory)
    d = repo.rel(os.path.abspath(directory))
    if d is None:
        raise RuntimeError(f"{directory} is not inside {repo.root}")
    d = "" if d == "." else d
    # the repository's own tiers (.shoal/lifecycle.toml) unless the caller names them: a repository whose history and
    # excluded trees differ from the defaults otherwise reads its logs and generated output as live
    lc = lifecycle.load(repo.root)
    history = list(history or lc["values"]["tiers"]["history"])
    exclude = list(exclude or lc["values"]["tiers"]["exclude"])
    exts = text_ext(lc["values"])
    min_age_days = lc["values"]["checkpoint"]["min_age_days"] if min_age_days is None else min_age_days
    inside = (lambda p: p.startswith(d + "/")) if d else (lambda p: True)

    def tier(p: str) -> str:
        return "excluded" if _matches(p, exclude) else "history" if _matches(p, history) else "live"

    files = sorted(p for p in repo.mode if inside(p) and tier(p) != "excluded")
    root_paths: dict[str, list[str]] = {}
    for doc in docs or []:
        r = repo.rel(os.path.abspath(os.path.expanduser(doc)))
        if r:
            root_paths.setdefault(r, []).append("start doc")
    for x in extra_roots or []:
        r = repo.rel(os.path.abspath(os.path.expanduser(x)))
        if r:
            root_paths.setdefault(r, []).append("--root")
    # owners, per start doc first: a directory can hold several roles' start docs, so the first one found does not
    # speak for the rest
    owners: dict[str, list[str]] = {}       # start-doc directory -> the roles whose start docs live there
    doc_owner: dict[str, str] = {}          # start doc (and a symlinked one's target) -> its role
    for p, whos in (known_roots or {}).items():
        r = repo.rel(p)
        if r is None:
            continue
        docs_here = [r]
        t = link_target(repo, r) if repo.mode.get(r) == "120000" else None
        if t:
            # a start doc named through a symlink is the target too, wherever the target lives
            docs_here.append(t)
            if inside(t):
                root_paths.setdefault(t, []).extend(f"{who_text(w)} (through {r})" for w in whos)
        for x in docs_here:
            doc_owner.setdefault(x, who_text(whos[0]))
            names = owners.setdefault(posixpath.dirname(x), [])
            if who_text(whos[0]) not in names:
                names.append(who_text(whos[0]))
        if inside(r):
            root_paths.setdefault(r, []).extend(who_text(w) for w in whos)
    # a symlinked root's target is a root too: it is what the session reads
    for r in list(root_paths):
        t = link_target(repo, r) if repo.mode.get(r) == "120000" else None
        if t:
            root_paths.setdefault(t, []).append(f"target of {r}")

    referrers = sorted(p for p in repo.mode if (scope == "repo" or inside(p)) and repo.mode[p] != "120000"
                       and posixpath.splitext(p)[1].lower() in exts and tier(p) != "excluded")
    referrers, skipped = readable(repo, referrers, lc["values"])
    subdirs = sorted(x for x in repo.dirs if x.startswith(d + "/")) if d else []  # not at the repository root
    progress = second = None
    if deadline is not None:
        # the directory's own files first: under a deadline they are what reaches its files from its roots. The file
        # pass gets most of the time; the subdirectory pass (only tokens with a `/`) rereads what it read
        referrers = sorted(referrers, key=lambda p: not inside(p))
        start = time.monotonic()
        progress = {"deadline": start + (deadline - start) * (0.85 if subdirs else 1.0), "read": 0}
        second = {"deadline": deadline, "read": 0}
    edges = edges_to(repo, files, referrers, tier, progress)
    read = referrers[:progress["read"]] if progress else referrers
    # a reference to a subdirectory reaches every file under it: a data table's data_dir column, or `runs/r1/`, keeps
    # the run's files live as surely as naming each one would (the directory rules of reference_spans apply)
    if subdirs:
        for s in reference_spans(repo, subdirs, read, tier, frozenset(subdirs), progress=second):
            for f in files:
                if f.startswith(s["target"] + "/") and s["file"] != f:
                    edges[f].append({"file": s["file"], "line": s["line"], "tier": s["tier"], "dir": s["target"]})
    dangling: list[dict] = []
    in_dir = set(files)

    # live: reachable from a root through live documents inside the directory, or named by a live document (or a
    # symlink) outside it
    live = {r for r in root_paths if r in in_dir}
    live |= {c for c in (companion_log(r, repo.mode) for r in root_paths) if c and c in in_dir}
    for t, es in edges.items():
        if any(not inside(e["file"]) and e["tier"] in ("live", "symlink") for e in es):
            live.add(t)
    grew = True
    while grew:
        grew = False
        for t, es in edges.items():
            if t not in live and any(e["file"] in live and e["tier"] in ("live", "symlink") for e in es):
                live.add(t)
                grew = True

    # dangling, from root and live markdown only: an unresolved local markdown link, or a path token that names this
    # directory explicitly (repository-relative or absolute) and nothing tracked. A bare relative path is not judged: it is
    # as often a path in another repository (`config/host.toml`) as one here.
    for src in sorted(live | set(root_paths)):
        # a history document that a live one links still records old paths as written: not dangling
        if src not in repo.mode or not src.endswith(".md") or tier(src) != "live":
            continue
        here = posixpath.dirname(src)
        for n, line in enumerate(repo.read(src).splitlines(), 1):
            for m in MD_LINK.finditer(line):
                dest = m.group(1)
                if dest.startswith("#") or ":" in dest.split("/", 1)[0] or not re.search(r"\.\w+$|/$", dest.split("#")[0]):
                    continue
                c = candidates(dest, here, repo)
                if c and not any(repo.exists(x) for x in c):
                    dangling.append({"file": src, "line": n, "target": dest})
            for m in TOKEN.finditer(line):
                tok = m.group(0)
                if "/" not in tok or line[m.end():m.end() + 1] in ("<", "{", "*", "$"):
                    continue
                bare = tok.split("#")[0].rstrip(".,:;")
                explicit = candidates(bare, here, repo) if bare.startswith(("/", "~")) else {posixpath.normpath(bare)}
                if d and any(inside(x) for x in explicit) and not any(repo.exists(x) for x in explicit) \
                        and re.search(r"\.\w+$", bare):
                    dangling.append({"file": src, "line": n, "target": tok})

    born = _first_commit_times(repo, d)
    now = now if now is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    out_files, candidates_out = [], []
    for p in files:
        ext = posixpath.splitext(p)[1].lower()
        text = repo.read(p) if ext in exts else ""
        front_re = FRONT if ext in MD_EXT else FRONT_COMMENT
        front = {k.lower(): v for k, v in front_re.findall("\n".join(text.splitlines()[:12]))}
        es = edges[p]
        if p in root_paths:
            cls = "root"
        elif p in live:
            cls = "live"
        elif front.get("status", "").lower() == "superseded":
            cls = "superseded"
        elif any(e["tier"] == "history" for e in es):
            cls = "history-only"
        else:
            cls = "unreferenced"
        age = (now - born[p]) / 86400 if p in born else None
        rec = {"path": p, "class": cls, "age_days": None if age is None else round(age, 1),
               "referrers": [dict(e, owner=_owner(owners, doc_owner, e["file"], d)) for e in es]}
        if p in root_paths:
            rec["roots"] = root_paths[p]
        if front.get("keep"):
            rec["keep"] = front["keep"]
        old_enough = age is None or age >= min_age_days
        candidate = ((cls in ("history-only", "superseded") and (old_enough or not age_floor_all))
                     or (cls == "unreferenced" and old_enough))
        if candidate and not rec.get("keep"):
            candidates_out.append(p)
        out_files.append(rec)
    untracked = [x for x in _git(repo.root, "ls-files", "-o", "--exclude-standard", "-z", "--", d or ".").split("\0") if x]
    deleted = [x for x in _git(repo.root, "ls-files", "--deleted", "-z", "--", d or ".").split("\0") if x]
    return {"v": REFS_V, "repo": repo.root, "dir": d, "scope": scope,
            "lifecycle": {"file": lc["file"], "found": lc["found"], "notes": lc["notes"]},
            "tiers": {"history": history, "exclude": exclude, "min_age_days": min_age_days},
            "roots": sorted(root_paths), "files": out_files,
            "candidates": candidates_out, "dangling": dangling, "untracked": untracked, "deleted": deleted,
            "skipped": skipped, "ok": not (dangling or untracked or deleted),
            **({"partial": {"read": second["read"] if subdirs else progress["read"], "of": len(referrers)}}
               if progress and (progress.get("stopped") or second.get("stopped")) else {})}


def _owner(owners: dict[str, list[str]], doc_owner: dict[str, str], path: str, d: str) -> str:
    """Who owns `path`: the role whose start doc it is; else the roles whose start-doc directory holds it (the longest
    such directory, unless it is this one), all of them when several share it."""
    if path in doc_owner and posixpath.dirname(path) != d:
        return doc_owner[path]
    best = max((od for od in owners if od and od != d and path.startswith(od + "/")), key=len, default=None)
    return ", ".join(owners[best]) if best is not None else ""


def _first_commit_times(repo: Repo, d: str) -> dict[str, float]:
    """When each path under `d` was first added (commit time), in one `git log`."""
    out: dict[str, float] = {}
    ts = None
    log = _git(repo.root, "log", "--no-renames", "--diff-filter=A", "--format=@%ct", "--name-only", "--", d or ".")
    for line in log.splitlines():
        if line.startswith("@"):
            ts = float(line[1:])
        elif line.strip() and ts is not None:
            out[line.strip()] = ts  # git log runs newest first, so the last write is the first add
    return out


# ---- the command -------------------------------------------------------------------------

def cmd_refs(a) -> int:
    if a.resolve:
        import archive  # lazily: archive imports refs
        try:
            r = archive.resolve(a.resolve, a.from_doc)
        except archive.Refused as exc:
            print(json.dumps({"ok": False, "refused": str(exc)}) if a.json else f"refs --resolve: {exc}")
            return 2
        print(json.dumps(r, indent=1) if a.json else "\n".join(archive.resolve_text(r)))
        return 0 if r["ok"] else 1
    if a.from_doc:
        print("refs: --from goes with --resolve")
        return 2
    if a.roots:
        r = roots(a.all_hosts, a.refresh)
        if a.json:
            print(json.dumps(r, indent=1))
            return 0
        print(f"start-doc roots seen from {', '.join(r['hosts'])} (specs from {r['specs_from']})"
              + (f"; unreachable: {', '.join(u['host'] + ' (' + u['reason'] + ')' for u in r['unreachable'])}"
                 if r["unreachable"] else "")
              + ("" if a.all_hosts else "; other hosts' standalone sessions not read (--all-hosts)"))
        for p, whos in sorted(r["roots"].items()):
            print(f"  {p}  ({'; '.join(who_text(w) for w in whos)})")
        for n in r["notes"]:
            print(f"  note: {n}")
        return 0
    docs, directory = list(a.doc or []), a.dir
    if a.slug:
        from roles import ShoalSpec, find_spec, home_dir
        spec = ShoalSpec.load(find_spec(a.sid, a.spec))
        role = spec.role(a.slug)
        if role is None or not role.doc:
            print(f"refs: no start doc for role {a.slug!r} in {spec.sid}")
            return 2
        docs.append(role.doc)
        brief = os.path.join(home_dir(spec.sid), "briefs", f"{role.tag}.md")
        if os.path.isfile(brief):
            docs.append(brief)
        directory = directory or os.path.dirname(os.path.expanduser(role.doc))
    if not directory:
        print("refs: name a directory, or --shoal/--slug for a role, or --roots")
        return 2
    known = roots(False) if not a.no_known_roots else None
    try:
        r = scan(directory, docs, a.root, a.scope, a.min_age_days, a.history or None, a.exclude or None,
                 known_roots=known["roots"] if known else {}, age_floor_all=a.age_floor_all)
    except RuntimeError as exc:
        print(f"refs: {exc}")
        return 2
    # an empty roots list would make other roles' start docs in this directory look unreferenced: say so, always
    r["known_roots"] = ({"specs_from": known["specs_from"], "specs_live": known["specs_live"], "hosts": known["hosts"]}
                        if known else None)
    if a.json:
        print(json.dumps(r, indent=1))
    else:
        print(f"{r['repo']}/{r['dir']}: {len(r['files'])} tracked files, {len(r['candidates'])} archive candidates"
              f"{'' if r['ok'] else ', NOT CLEAN'}")
        k = r["known_roots"]
        if k is None:
            print("  WARNING: --no-known-roots: start docs that specs name are not protected as roots here")
        elif not k["specs_live"]:
            print(f"  WARNING: no live spec found under {k['specs_from']}: roles' start docs in this directory would read as "
                  "unreferenced (is this host's config the one the shoals use?)")
        else:
            print(f"  roots from {k['specs_live']} live specs ({k['specs_from']}) and {', '.join(k['hosts'])}'s standalone sessions")
        for x in r["skipped"]:
            print(f"  not read for references (a data table over [refs] data_max_bytes): {x}")
        order = ("root", "live", "history-only", "superseded", "unreferenced")
        for cls in order:
            group = [f for f in r["files"] if f["class"] == cls]
            if group:
                print(f"  {cls} ({len(group)})")
                for f in group:
                    mark = " [candidate]" if f["path"] in r["candidates"] else f" [keep: {f['keep']}]" if f.get("keep") else ""
                    out = [e for e in f["referrers"] if e.get("owner")]
                    by = f"  named by {out[0]['owner']} ({out[0]['file']})" if out else ""
                    print(f"    {posixpath.relpath(f['path'], r['dir'] or '.')}{mark}{by}")
        for x in r["dangling"]:
            print(f"  dangling: {x['file']}:{x['line']} -> {x['target']}")
        for x in r["untracked"]:
            print(f"  untracked: {x} (a checkout or an archive loses it: commit or delete it)")
        for x in r["deleted"]:
            print(f"  deleted, not committed: {x}")
    return 1 if a.check and not r["ok"] else 0


def add_parser(sub) -> None:
    p = sub.add_parser("refs", help="what names each file of a role directory, and the start-doc roots (read-only)")
    p.add_argument("dir", nargs="?", default="")
    p.add_argument("--roots", action="store_true", help="list the start-doc paths live specs and standalone sessions name")
    p.add_argument("--all-hosts", action="store_true", help="with --roots: also read each routed host's standalone sessions")
    p.add_argument("--refresh", action="store_true", help="with --roots: refresh ledger snapshots and bypass routed-root caches")
    p.add_argument("--doc", action="append", default=[], help="a start doc of the directory (repeatable)")
    p.add_argument("--shoal", dest="sid", default="", help="with --slug: take the role's start doc and brief")
    p.add_argument("--spec", default="")
    p.add_argument("--slug", default="")
    p.add_argument("--root", action="append", default=[], help="another root document (repeatable)")
    p.add_argument("--scope", choices=("repo", "dir"), default="repo",
                   help="look for references in the whole repository (default) or the directory only")
    p.add_argument("--age-floor-all", action="store_true",
                   help="apply --min-age-days to every candidate class, history-only and superseded too (an automatic pass)")
    p.add_argument("--min-age-days", type=float, default=None,
                   help="an unreferenced file younger than this is not a candidate yet")
    p.add_argument("--history", action="append", default=[], help="a history-document glob (default: the repository's .shoal/lifecycle.toml, else *_log.md)")
    p.add_argument("--exclude", action="append", default=[], help="a glob not scanned (default: the repository's .shoal/lifecycle.toml, else archive/*)")
    p.add_argument("--no-known-roots", action="store_true", help="do not treat --roots paths inside the directory as roots")
    p.add_argument("--json", action="store_true")
    p.add_argument("--check", action="store_true", help="exit 1 on dangling references, untracked or uncommitted deletions")
    p.add_argument("--resolve", default="", metavar="PATH", help="where a path a document names is now: live, warm, cold, "
                   "restored or gone, with the command that reads or restores it")
    p.add_argument("--from", dest="from_doc", default="", metavar="DOC",
                   help="with --resolve: read PATH as written in this document")
    p.set_defaults(func=cmd_refs)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    add_parser(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args()
    sys.exit(a.func(a))
