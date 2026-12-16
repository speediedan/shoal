#!/usr/bin/env python3
"""`shoal doc-trim`: move a start doc's old incarnation blocks to its companion log (docs/start-doc.md, "doc-trim").
Deterministic: no model calls, no git, no network.

    shoal doc-trim <doc> [--log PATH] [--current rNN] [--bullets] [--dry-run] [--json]

A long-running role's start doc collects one block per incarnation (`**r53 (2026-12-02 06:2xZ on):**`, `### r58
(took over 00:20Z)`, `- **FIRST (r56): ...**`), and a successor re-reads all of them at every handover (2026-12-03: one
start doc was 113 KB, 885 lines, with 16 to 30 incarnation tags). doc-trim keeps the current incarnation's and the
previous one's blocks and moves every older one, verbatim, to the log, leaving one pointer line where each run of moved
blocks was. Nothing is lost: each moved span sits in the log between `<!-- doc-trim begin <id> -->` and
`<!-- doc-trim end <id> -->`, and `restore` puts every span back where its pointer is, byte for byte.

Incarnation tags: `r65`, `C72`, `<role>-r65` (one family per doc, `r` or `C`: the one the `Last updated` line names,
else the commoner one). The current incarnation is `--current`, else the tag shoal recorded for the role whose start
doc this is (its latest ledger state's `tag`), else the tag on the newest `Last updated` line, else the highest tag in
the doc. That last guess is refused when it is above every block's own tag by more than one: a start doc names other
roles' tags too (measured 2026-12-05: a lane at r19 mentioning a peer's `r38` read as r37). A block is led by a tag:
  - a heading below level 2 whose title names a tag: the heading and everything to the next heading at its level or above;
  - a list item at column 0 (`- `, `* `, `1. `) or a paragraph at column 0 whose lead names a tag. The lead is the first
    bold span (`**...**`), else a leading parenthesis (`(r64) ...`), else the first word (`r64:`, `lane-a-r64`).
    The block is the paragraph or item with every indented line after it (blank lines between included). A lead that is
    a whole line ending in a colon (`**r53 (on 06:2xZ):**`) labels what follows, so its block also takes the column-0
    items and tables after it, up to the next column-0 paragraph or heading.
A block's incarnation is the highest tag in its lead; it moves when that is older than the previous incarnation.

Never moved: the header (everything above the first `##` section: the doc's current state), any section or subsection
whose heading names a fixed section (mission, decisions, pointers, grants-needed, running or monitors), the generated
RUNNING block (between its `shoal:running` markers, wherever it sits), a block holding a `Last updated` line, and a `##`
section's heading or untagged text (only tagged blocks inside a section move, never the section).

`--bullets` (opt-in) also moves, from the fixed sections, the column-0 list items whose lead names a tag older than the
previous incarnation (`- (r41) decided X`, `- **r52**: watcher pid ...`), the same way: measured 2026-12-05, a first
adopter's trimmed doc still held 25 old tags inside "Decisions in force" and "Running monitors". Never from a MISSION or
GRANTS-NEEDED section (or a subsection under one), never the only item of its section, never one holding a `Last
updated` line. In a decisions section an old item is a decision still in force unless its first line marks it
superseded, retired, replaced by another, reversed, withdrawn or no longer in force (or strikes it through), so only
those move; the rest are reported as kept. Only list items: a fixed section's subheadings and paragraphs stay.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import startdoc  # noqa: E402

# a tag: r65, C72, lane-a-r65; never inside a word, a path, a job name (ab-r55-fit2) or an id (r12345678-ab12)
TAG = re.compile(r"(?<![A-Za-z0-9_./-])(?:[a-z][a-z0-9]*(?:-[a-z0-9]+)*-)?([rC])(\d{1,4})(?![A-Za-z0-9_]|-[A-Za-z0-9])")
HEAD = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
ITEM = re.compile(r"^(?:[-*+]|\d{1,3}[.)])\s+")
LABEL = re.compile(r"^\*\*[^*\n]+?(?::\*\*|\*\*\s*:)\s*$")
# headings that name a fixed section: their whole subtree stays (with --bullets, all but its old list items)
FIXED = ("mission", "decision", "pointer", "grants", "running", "monitor")
# fixed sections --bullets never takes an item from
NO_BULLETS = ("mission", "grants")
# a decision item's first line that marks it out of force; "superseding" (it replaced another) and "not superseded" do not
RETIRED = re.compile(r"(?i)(?<!not )(?<!never )\b(?:superseded|retired|reversed|withdrawn|rescinded|revoked|obsolete|"
                     r"replaced by|no longer (?:in force|applies|apply|holds|stands|current|valid|true|needed))\b")
POINTER = re.compile(r"^\s*(?:(?:[-*+]|\d{1,3}[.)])\s+)?\(doc-trim (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z): .*\bas (dt-\d{8}T\d{6}Z-\d+)\)\s*$")
BEGIN = "<!-- doc-trim begin {id}{flag} -->\n"
END = "<!-- doc-trim end {id} -->\n"
BEGIN_RE = re.compile(r"^<!-- doc-trim begin (dt-\d{8}T\d{6}Z-\d+)( \+nl)? -->\n", re.M)


def tags(text: str, family: str | None = None) -> list[tuple[str, int]]:
    """Every incarnation tag in `text` as (family, number), of `family` only when given."""
    return [(m.group(1), int(m.group(2))) for m in TAG.finditer(text) if family is None or m.group(1) == family]


def pointer_line(line: str) -> bool:
    return bool(POINTER.match(line))


def incarnation(text: str, override: str = "", guessed: list | None = None) -> tuple[str, int] | None:
    """(family, number) of the doc's current incarnation, or None when the doc names none. `guessed` (a list) gets an
    entry when the answer is the highest tag anywhere in the text, with no override and no tagged `Last updated` line."""
    if override:
        m = re.fullmatch(r"(?:.*-)?([rC])(\d{1,4})", override.strip())
        if not m:
            raise ValueError(f"--current {override!r} is not an incarnation tag (r67, C72)")
        return m.group(1), int(m.group(2))
    lines = text.splitlines(keepends=True)
    ok = startdoc.prose(lines)
    stamped: list[tuple[datetime.datetime, list]] = []
    seen: dict[str, list[int]] = {}
    for line, p in zip(lines, ok):
        if not p or pointer_line(line):
            continue
        m = startdoc.STAMP.match(line)
        if m:
            ts = startdoc.parse_ts(m.group(1))
            if ts is not None:
                stamped.append((ts, tags(line[m.end():])))
        for fam, n in tags(line):
            seen.setdefault(fam, []).append(n)
    if stamped:
        newest = max(stamped, key=lambda x: x[0])[1]
        if newest:
            fam = newest[-1][0]
            return fam, max(n for f, n in newest if f == fam)
    if guessed is not None:
        guessed.append(True)  # the weakest source: the highest tag anywhere, peers' mentions included
    if not seen:
        return None
    fam = max(seen, key=lambda f: (len(seen[f]), f == "r"))
    return fam, max(seen[fam])


def _lead(line: str) -> str:
    """The lead of a column-0 paragraph or item: its first bold span, a leading parenthesis, or its first word."""
    s = ITEM.sub("", line.strip(), count=1)
    if s.startswith("**"):
        end = s.find("**", 2)
        return s[2:end] if end > 2 else ""
    if s.startswith("("):
        end = s.find(")")
        return s[1:end] if end > 0 else ""
    return s.split(None, 1)[0] if s.split() else ""


def _fixed(title: str) -> bool:
    t = title.lower()
    return any(k in t for k in FIXED)


def retired(line: str) -> bool:
    """Whether a decision item's first line marks it out of force (superseded, retired, replaced by another, reversed,
    withdrawn, no longer in force, or struck through)."""
    body = ITEM.sub("", line.strip(), count=1)
    return body.startswith("~~") or bool(RETIRED.search(body))


def plan(text: str, current: str = "", bullets: bool = False) -> dict:
    """{family, current, keep_from, blocks, spans, kept}: what doc-trim would move. `blocks` are the tagged blocks older
    than the previous incarnation ({start, end, lead, tag, section, fixed}, 0-based line ranges, end exclusive); `spans`
    merge blocks that only blank lines separate (one pointer each). `bullets`: also the fixed sections' old list items
    (the module doc); `kept` lists the old ones it leaves there, each with its reason."""
    lines = text.splitlines(keepends=True)
    guessed: list = []
    inc = incarnation(text, current, guessed)
    out = {"family": inc[0] if inc else None, "current": inc[1] if inc else None, "blocks": [], "spans": [],
           "kept": [], "lines": len(lines), "bytes": len(text.encode())}
    if inc is None:
        return out
    fam, cur = inc
    out["keep_from"] = cur - 1
    ok = startdoc.prose(lines)
    n = len(lines)
    heads = {}
    for i, (line, p) in enumerate(zip(lines, ok)):
        m = HEAD.match(line.rstrip("\r\n")) if p else None
        if m:
            heads[i] = (len(m.group(1)), m.group(2))

    def head_end(i: int) -> int:
        level = heads[i][0]
        return next((j for j in sorted(heads) if j > i and heads[j][0] <= level), n)

    def blank(i: int) -> bool:
        return not lines[i].strip()

    def indented(i: int) -> bool:
        return lines[i][:1] in (" ", "\t")

    def fence_run(i: int) -> int:
        """The end (exclusive) of the fenced block whose opener is line i."""
        j = i + 1
        while j < n and not ok[j]:
            j += 1
        # the closer is the last non-prose line of the run: prose() marks opener, content and closer alike
        return j

    def listy(k: int) -> bool:
        return bool(ITEM.match(lines[k])) or lines[k].startswith("|")

    def body_end(i: int, label: bool) -> int:
        """Where the block led by line i ends: its paragraph and indented continuation (and, for a label, the
        column-0 items and tables after it)."""
        j = i + 1
        while j < n and j not in heads:
            if lines[j].strip() in (startdoc.RUN_BEGIN, startdoc.RUN_END):
                break  # the generated RUNNING block is never part of a block
            if not ok[j]:  # a fence: part of the block when indented under it, else the block ended
                if indented(j):
                    j = fence_run(j)
                    continue
                break
            if blank(j):
                k = j
                while k < n and blank(k):
                    k += 1
                if k < n and k not in heads and (indented(k) or (label and ok[k] and listy(k))):
                    j = k
                    continue
                break
            if indented(j) or (label and listy(j)):
                j += 1
                continue
            if ITEM.match(lines[j]) or lines[j].startswith(("**", "|")) or pointer_line(lines[j]):
                break
            j += 1  # a lazy continuation of the paragraph
        return j

    def running_end(i: int) -> int:
        """The end (exclusive) of the generated RUNNING block whose begin marker is line i (the doc's end when it has
        no end marker: nothing after a broken block is trusted to move)."""
        return next((j + 1 for j in range(i + 1, n) if ok[j] and lines[j].strip() == startdoc.RUN_END), n)

    blocks = []
    kept: list[dict] = []
    lead_tags: list[int] = []  # every block lead's own tag, moved or not (the refusal guard below)

    def fixed_items(h: int, section: str) -> None:
        """--bullets: the old column-0 list items in the subtree of the fixed section headed at line h."""
        stop = head_end(h)
        decision = "decision" in heads[h][1].lower()
        inner, inner_dec = h, decision
        found = []  # (start, end, lead, tag, innermost heading, in a decisions section)
        count: dict[int, int] = {}  # column-0 items under each innermost heading
        j = h + 1
        while j < stop:
            if j in heads:
                t = heads[j][1].lower()
                if any(k in t for k in NO_BULLETS):
                    j = head_end(j)
                    continue
                inner, inner_dec = j, decision or "decision" in t
                j += 1
                continue
            if not ok[j]:
                j = fence_run(j)
                continue
            if lines[j].strip() == startdoc.RUN_BEGIN:
                j = running_end(j)
                continue
            if ITEM.match(lines[j]) and not indented(j) and not pointer_line(lines[j]):
                end = body_end(j, False)
                count[inner] = count.get(inner, 0) + 1
                lead = _lead(lines[j])
                got = [t for f, t in tags(lead, fam)]
                lead_tags.extend(got)
                if got and max(got) < cur - 1:
                    found.append((j, end, lead, max(got), inner, inner_dec))
                j = end
                continue
            j += 1
        for start, end, lead, tag, region, dec in found:
            b = {"start": start, "end": end, "lead": lead, "tag": tag, "section": section, "fixed": True}
            why = ("the only item of its section" if count[region] == 1 else
                   "decision still in force" if dec and not retired(lines[start]) else "")
            if why:
                kept.append(dict(b, reason=why))
            else:
                blocks.append(b)

    section = ""
    # the header (above the first ## section) never moves
    i = next((j for j in sorted(heads) if heads[j][0] == 2), n)
    while i < n:
        if i in heads:
            level, title = heads[i]
            if level <= 2:
                section = title
            if _fixed(title):
                if bullets and not any(k in title.lower() for k in NO_BULLETS):
                    fixed_items(i, section)
                i = head_end(i)  # a fixed section's whole subtree stays (with --bullets, all but its old items)
                continue
            if level >= 3:
                got = [t for f, t in tags(title, fam)]
                lead_tags.extend(got)
                if got and max(got) < cur - 1:
                    blocks.append({"start": i, "end": head_end(i), "lead": title, "tag": max(got), "section": section})
                    i = head_end(i)
                    continue
            i += 1
            continue
        line = lines[i]
        if not ok[i]:
            i = fence_run(i)
            continue
        if line.strip() == startdoc.RUN_BEGIN:
            i = running_end(i)  # the generated RUNNING block is shoal's, rewritten in place, never moved
            continue
        starts = line.strip() and not indented(i) and not pointer_line(line) and (
            ITEM.match(line) or blank(i - 1) or (i - 1) in heads or line.startswith("**"))
        if not starts:
            i += 1
            continue
        lead = _lead(line)
        label = bool(LABEL.match(line.strip())) and not ITEM.match(line)
        end = body_end(i, label)
        got = [t for f, t in tags(lead, fam)]
        lead_tags.extend(got)
        if got and max(got) < cur - 1:
            blocks.append({"start": i, "end": end, "lead": lead, "tag": max(got), "section": section})
        i = end
    # a block that holds a Last updated stamp stays: the stamp is the handover's proof of refresh. One that holds an
    # earlier trim's pointer moves with it (the log then holds that pointer, and the earlier span is still in the log)
    stamped = [b for b in blocks if any(startdoc.STAMP.match(lines[k]) for k in range(b["start"], b["end"]))]
    kept += [dict(b, reason="holds the Last updated stamp") for b in stamped if b.get("fixed")]
    blocks = [b for b in blocks if b not in stamped]
    out["kept"] = sorted(kept, key=lambda b: b["start"])
    # guessed from the text (no --current, no recorded tag): when the current incarnation is above every block's own lead
    # tag by more than one, the guess came from a mention, not from this doc's blocks, and trimming would move the doc's
    # newest blocks. Refuse (measured 2026-12-05: a lane at r19 whose doc mentions a peer's `r38` read as current r37,
    # and its own r18 and r19 blocks would have moved).
    if guessed and lead_tags and max(lead_tags) < cur - 1:
        out["refused"] = (f"the current incarnation {fam}{cur} was guessed from the text and is above every block's own "
                          f"tag (newest {fam}{max(lead_tags)}): likely another role's tag; pass --current <your tag>")
        return out
    spans = []
    for b in blocks:
        if spans and all(blank(k) for k in range(spans[-1]["end"], b["start"])) and spans[-1]["section"] == b["section"]:
            spans[-1]["end"] = b["end"]
            spans[-1]["blocks"].append(b)
        else:
            spans.append({"start": b["start"], "end": b["end"], "section": b["section"], "blocks": [b]})
    for s in spans:
        s["lines"] = s["end"] - s["start"]
        s["bytes"] = len("".join(lines[s["start"]:s["end"]]).encode())
        s["tags"] = sorted({b["tag"] for b in s["blocks"]})
    out["blocks"], out["spans"] = blocks, spans
    return out


def _tag_text(fam: str, nums: list[int]) -> str:
    return f"{fam}{nums[0]}" if len(nums) == 1 else f"{fam}{nums[0]} to {fam}{nums[-1]}"


def _excerpt(lead: str, width: int = 60) -> str:
    s = " ".join(lead.replace("`", "").replace('"', "'").split())
    return s if len(s) <= width else s[:width - 3].rstrip() + "..."


def apply(text: str, log_text: str, p: dict, log_name: str, doc_name: str, now: datetime.datetime) -> tuple[str, str, list]:
    """(new doc text, text to append to the log, the spans with their ids). Pure: no files."""
    lines = text.splitlines(keepends=True)
    stamp = now.strftime("%Y-%m-%dT%H:%MZ")
    base = now.strftime("dt-%Y%m%dT%H%M%SZ")
    used = {m for m, _ in BEGIN_RE.findall(log_text)}
    fam = p["family"]
    chunks = []
    k = 0
    for s in p["spans"]:
        k += 1
        sid = f"{base}-{k}"
        while sid in used:
            k += 1
            sid = f"{base}-{k}"
        s["id"] = sid
        body = "".join(lines[s["start"]:s["end"]])
        flag = "" if body.endswith("\n") else " +nl"
        chunks.append(BEGIN.format(id=sid, flag=flag) + body + ("" if not flag else "\n") + END.format(id=sid))
    new = list(lines)
    for s in reversed(p["spans"]):
        last = lines[s["end"] - 1]
        ending = last[len(last.splitlines()[0]):]  # the line's own ending: "\n", "\r\n", or none at the doc's end
        first = lines[s["start"]]
        item = ITEM.match(first)
        lead = item.group(0) if item else first[:len(first) - len(first.lstrip(" \t"))]  # keep a list item a list item
        n_blocks = len(s["blocks"])
        ptr = (f"{lead}(doc-trim {stamp}: {n_blocks} block{'' if n_blocks == 1 else 's'} of "
               f"{_tag_text(fam, s['tags'])}, {s['lines']} line{'' if s['lines'] == 1 else 's'}, moved verbatim to `{log_name}` "
               f"(\"{_excerpt(s['blocks'][0]['lead'])}\") as {s['id']})")
        new[s["start"]:s["end"]] = [ptr + ending]
    head = (f"## {fam}{p['current']} doc-trim ({stamp}): {len(p['spans'])} span{'' if len(p['spans']) == 1 else 's'} "
            f"moved verbatim from `{doc_name}`\n\n"
            f"Moved by `shoal doc-trim`: incarnation blocks older than {fam}{p['current'] - 1}, the previous incarnation. "
            "Each span sits between its markers; the start doc keeps a one-line pointer naming its id.\n\n")
    add = ("" if not log_text or log_text.endswith("\n") else "\n") + ("\n" if log_text else "") + head + "\n".join(chunks)
    return "".join(new), add, p["spans"]


def restore(doc_text: str, log_text: str, ids: list[str] | None = None) -> str:
    """Put moved spans back where their pointers are (every pointer's, or only those of `ids`): the inverse of `apply`,
    the property its test checks."""
    out = []
    for line in doc_text.splitlines(keepends=True):
        m = POINTER.match(line.rstrip("\r\n")) if line.strip() else None
        if not m or (ids is not None and m.group(2) not in ids):
            out.append(line)
            continue
        sid = m.group(2)
        b = re.search(r"^<!-- doc-trim begin " + re.escape(sid) + r"( \+nl)? -->\n", log_text, re.M)
        e = log_text.find(END.format(id=sid), b.end()) if b else -1
        if not b or e < 0:
            raise ValueError(f"the log holds no span {sid}")
        body = log_text[b.end():e]
        out.append(body[:-1] if b.group(1) else body)
    return "".join(out)


def log_path(doc: str) -> str | None:
    """The doc's companion log: `<stem>_log.md` beside `<stem>_plan_state.md` or `<stem>_start*.md`, for a bare
    `plan_state.md` the directory's only `*_log.md`, else its `log.md`, else a log the doc declares (`Companion log: <name>_log.md`)."""
    d, b = os.path.dirname(doc), os.path.basename(doc)
    m = re.match(r"^(?P<stem>.+?)_(?:start(?:_[^/]*)?|plan_state)\.md$", b)
    if m and os.path.isfile(os.path.join(d, m.group("stem") + "_log.md")):
        return os.path.join(d, m.group("stem") + "_log.md")
    if b == "plan_state.md":
        logs = sorted(f for f in os.listdir(d or ".") if f.endswith("_log.md"))
        if len(logs) == 1:
            return os.path.join(d, logs[0])
        if os.path.isfile(os.path.join(d, "log.md")):
            return os.path.join(d, "log.md")
    try:
        with open(doc, errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    m = re.search(r"(?i)(?:companion log|history[^:\n]{0,40})\W{0,3}:?\s*`?([\w./-]+_log(?:_[\w-]+)?\.md)`?", text)
    if m:
        p = os.path.normpath(os.path.join(d, m.group(1)))
        if os.path.isfile(p):
            return p
    return None


def recorded_current(doc: str) -> str:
    """The incarnation tag shoal itself recorded for the role whose start doc this is (its latest ledger state's `tag`,
    such as `<slug>-r19`), or "" when no role names this doc or its ledger cannot be read. Authoritative where the text
    is not: a start doc names other roles' tags too."""
    try:
        import refs
        from ledger import Ledger, View
        from roles import ShoalSpec, find_spec
        path = os.path.normpath(os.path.abspath(os.path.expanduser(doc)))
        for w in refs.roots()["roots"].get(path, []):
            if w.get("kind") != "role":
                continue
            spec = ShoalSpec.load(find_spec(w["shoal"]))
            st = View(Ledger(w["shoal"], root=spec.ledger_dir, sync=False), spec).role_state(w["slug"]) or {}
            m = re.search(r"(?:^|-)([rC]\d{1,4})$", str(st.get("tag") or ""))
            if m:
                return m.group(1)
    except Exception:  # noqa: BLE001 - no record: the text decides, under the refusal guard
        return ""
    return ""


def cmd_doc_trim(a) -> int:
    doc = os.path.abspath(os.path.expanduser(a.path))
    try:
        with open(doc, newline="") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"doc-trim: cannot read {doc}: {exc}")
        return 2
    try:
        current, source = a.current, "--current" if a.current else ""
        if not current:
            current = recorded_current(doc)
            source = "the owning role's recorded incarnation" if current else ""
        if source:
            print(f"doc-trim: current incarnation {current} (from {source})", file=sys.stderr)
        p = plan(text, current, bullets=bool(getattr(a, "bullets", False)))
    except ValueError as exc:
        print(f"doc-trim: {exc}")
        return 2
    log = os.path.abspath(os.path.expanduser(a.log)) if a.log else log_path(doc)
    if p.get("refused"):
        print(f"doc-trim: refused: {p['refused']}")
        return 2
    if p["current"] is None:
        print(f"doc-trim: {doc} names no incarnation tag (r65, C72): nothing to trim; --current names one")
        return 0 if not a.json else (print(json.dumps({"ok": True, "moved": 0})) or 0)
    if not log:
        print(f"doc-trim: no companion log found for {doc} (`<stem>_log.md` beside it, or a `Companion log:` line): "
              "name one with --log")
        return 2
    lines = text.splitlines(keepends=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        with open(log, newline="") as fh:
            log_text = fh.read()
    except FileNotFoundError:
        log_text = ""
    except (OSError, UnicodeDecodeError) as exc:
        print(f"doc-trim: cannot read the log {log}: {exc}")
        return 2
    fam = p["family"]
    rows = [{"section": s["section"], "line": s["start"] + 1, "lines": s["lines"], "bytes": s["bytes"],
             "tags": [f"{fam}{t}" for t in s["tags"]], "leads": [_excerpt(b["lead"], 80) for b in s["blocks"]]}
            for s in p["spans"]]
    moved_b = sum(s["bytes"] for s in p["spans"])
    summary = {"doc": doc, "log": log, "current": f"{fam}{p['current']}", "keep_from": f"{fam}{p['current'] - 1}",
               "spans": rows, "moved_lines": sum(s["lines"] for s in p["spans"]), "moved_bytes": moved_b,
               "doc_bytes": p["bytes"], "dry_run": bool(a.dry_run), "bullets": bool(getattr(a, "bullets", False)),
               "kept": [{"section": b["section"], "line": b["start"] + 1, "tag": f"{fam}{b['tag']}",
                         "lead": _excerpt(b["lead"], 80), "reason": b["reason"]} for b in p["kept"]]}
    if p["spans"] and not a.dry_run:
        new, add, spans = apply(text, log_text, p, os.path.relpath(log, os.path.dirname(doc)), os.path.basename(doc), now)
        assert restore(new, log_text + add, [s["id"] for s in spans]) == text, "doc-trim: the trimmed doc and the log would not restore the original"
        # the log first: a failure between the two writes leaves a second copy in the log, never a lost block
        with open(log, "a", newline="") as fh:
            fh.write(add)
        with open(doc, newline="") as fh:
            if fh.read() != text:
                print(f"doc-trim: {doc} changed while it was trimmed: the log holds the spans, the doc is unchanged; run again")
                return 1
        tmp = doc + ".doc-trim.tmp"
        with open(tmp, "w", newline="") as fh:
            fh.write(new)
        os.replace(tmp, doc)
        summary["ids"] = [s["id"] for s in spans]
        summary["doc_bytes_after"] = len(new.encode())
    if a.json:
        print(json.dumps(summary, indent=1))
        return 0
    verb = "would move" if a.dry_run else "moved"
    if not p["spans"]:
        print(f"doc-trim: nothing to move in {doc} (current {fam}{p['current']}; blocks of {fam}{p['current'] - 1} and "
              f"later stay)")
        _print_kept(summary["kept"])
        return 0
    print(f"doc-trim: {verb} {len(p['spans'])} spans ({summary['moved_lines']} of {len(lines)} lines, {moved_b} of "
          f"{p['bytes']} bytes) of incarnations older than {fam}{p['current'] - 1} to {log}")
    for i, r in enumerate(rows):
        ident = f" as {summary['ids'][i]}" if summary.get("ids") else ""
        print(f"  line {r['line']}, {r['section'] or 'top'}: {r['lines']} lines, {', '.join(r['tags'])}{ident}")
        for lead in r["leads"]:
            print(f"    {lead}")
    _print_kept(summary["kept"])
    if not a.dry_run:
        print(f"  the doc is now {summary['doc_bytes_after']} bytes; commit both files by exact path")
    return 0


def _print_kept(rows: list[dict]) -> None:
    """--bullets: the old items it left in the fixed sections, each with its reason."""
    if not rows:
        return
    print(f"  kept {len(rows)} old item{'' if len(rows) == 1 else 's'} in fixed sections:")
    for r in rows:
        print(f"    line {r['line']}, {r['section'] or 'top'}, {r['tag']}: kept: {r['reason']} ({r['lead']})")


def add_parser(sub) -> None:
    p = sub.add_parser("doc-trim", help="move a start doc's incarnation blocks older than the previous incarnation to "
                                         "its companion log, leaving a pointer (deterministic; --dry-run shows the plan)")
    p.add_argument("path")
    p.add_argument("--log", default="", help="the log to append to (default: the doc's companion log)")
    p.add_argument("--current", default="", help="the current incarnation tag (default: from the Last updated line, "
                                                 "else the highest tag)")
    p.add_argument("--bullets", action="store_true",
                   help="also move old-tagged list items from the fixed sections (never mission or grants-needed, never "
                        "a section's only item; in decisions, only items marked superseded or retired)")
    p.add_argument("--dry-run", action="store_true", help="print what would move, write nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doc_trim)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    add_parser(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args()
    sys.exit(a.func(a))
