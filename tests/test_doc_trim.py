#!/usr/bin/env python3
"""Hermetic proof of `shoal doc-trim` (shoal/doctrim.py) and contract v2's doc-check warnings (shoal/startdoc.py):

- the tags it reads (`r65`, `C72`, `<role>-r65`, never a job name, a path, a request id or a card name) and the current
  incarnation (the newest `Last updated` line's tag, else the highest);
- the blocks it moves (a tagged subheading, a bold-lead paragraph with its indented continuation, a label with the
  list under it, a tagged list item), only those older than the previous incarnation, and never the header, a fixed
  section (mission, decisions, pointers, grants-needed, running, monitors) or a section's own heading;
- `--bullets`: a fixed section's old list items move too, never from mission or grants-needed, never a section's only
  item or one holding a stamp, in decisions only those marked out of force (the rest listed as kept, with the reason);
  the generated RUNNING block never;
- the property: the trimmed doc plus the moved spans restore the original byte for byte, over many generated docs
  (CRLF, no final newline, fences holding heading- and tag-shaped lines), and a second trim moves nothing; with
  `--bullets` too;
- the command: --dry-run writes nothing, a run appends to the log (its old text kept) and leaves one pointer per span,
  no log found exits 2, --log names one, a doc with no tags moves nothing;
- doc-check's advisory warnings: old tags, a dead monitor pid, a finished `job:` monitor, the live-doc budget
  (`[tiers] doc_max_bytes`), and none of them fails the check.

Synthetic docs shaped like long-running roles' start docs; no real content, paths or ids."""
from __future__ import annotations

import selftest_env  # noqa: F401
import datetime
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile

SHOALD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "shoal")
sys.path.insert(0, SHOALD)
import doctrim  # noqa: E402
import startdoc  # noqa: E402

T = tempfile.mkdtemp(prefix="shoal-doc-trim-test-")
NOW = datetime.datetime(2026, 12, 5, 4, 10, 3, tzinfo=datetime.timezone.utc)


def run(*args: str) -> tuple[int, str]:
    r = subprocess.run([sys.executable, os.path.join(SHOALD, "cli.py"), *args], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


# ---- tags -------------------------------------------------------------------------------------------------------------

assert doctrim.tags("r65 and lane-a-r66, (r64), r63's, C72") == [("r", 65), ("r", 66), ("r", 64), ("r", 63), ("C", 72)]
for not_a_tag in ("ab-r55-fit2", "tools_r55/x.py", "r65_sim.py", "r12345678-ab12", "R7000s", "r1234abcd",
                  "issuecomment-1234567890", "jobs/r12/x", "C1a2b3c4d5"):
    assert doctrim.tags(not_a_tag) == [], (not_a_tag, doctrim.tags(not_a_tag))
assert doctrim.incarnation("# x\n\nLast updated: 2026-12-05T04:05:00Z (lane-a-r67)\n\nr70 is a typo\n") == ("r", 67)
assert doctrim.incarnation("# x\n\nLast updated: 2026-12-05T04:05Z\n\nr3 then r9 then r4\n") == ("r", 9)
assert doctrim.incarnation("# x\nC71, C72 and r5\n") == ("C", 72)  # the commoner family
assert doctrim.incarnation("# x\nno tags\n") is None
assert doctrim.incarnation("anything", "lane-a-r40") == ("r", 40)

# ---- a doc shaped like a long-running role's ----------------------------------------------------------------------------

HEADER = """# lane-a: plan state

Last updated: 2026-12-05T04:05:00Z (lane-a-r67)

**r67 (took over 00:15Z; watcher pid 4194300).** One line of state. r12 is named here and stays.
**Next (r67 and successors):** watch the fit.

"""
DOC = HEADER + """## Mission

Make the thing. Decided by r3, still true.

## Current state

**r66's tools (yesterday):** `tools/t66.py` built and tested,
  with one indented continuation line.

**r57's tools (2026-12-02):** `tools/t57.py` = the trainer plus one option,
  an indented continuation that names r12 too.

**State (r56, 19:3xZ; superseded by r58's header).** Q-old was our best.
  1. **Q-old RUNNING** (`fits/q_old.md`): part 1, then part 2.
  2. More detail.

**r53 (2026-12-02 06:2xZ on):**

- **Found (r53):** a table stored strings.
- **Q61 pre-registered:** with its tools.

**Goal 2, the stack.** Untagged: it stays.

| entry | score |
| --- | --- |
| v15 | 0.67 |

### r40 snapshot (kept for its method)

Old method notes.

```
### r10 heading-shaped line inside a fence
**r9 (bold-shaped):** also fenced
```

### Running now

- **r20 (watcher)**: a running-now subsection is fixed and stays.

## Next steps

**FIRST (r65 handover): close out.**

  (a) Post the comment.
  (b) Lead stage 1.
- **Every chain runs under a stop watch:** an untagged item right after r65's block stays.

0. **Q61: steps DONE by r54**
   **Submission timing:** one per 6 h.
1. **#38 (this lane's track):** untagged, stays.
- (r64) a parenthesis-led item: r64 is older than r66, so it moves.
- r66: the previous incarnation's item stays.

## Decisions in force

- **(r12, still in force)** a decision with an old tag stays: decisions are fixed.

## Running monitors

- Ledger watcher (r30 session, pid 4194301): fixed, stays.
- Jobs: `job:fit-a-watch` (waited on).

## grants-needed

- None pending
"""


def fixed_sections(text: str) -> list[str]:
    """The header and the fixed sections' text, which no trim may change."""
    out = [startdoc.header(text)]
    for part in text.split("\n## ")[1:]:
        title = part.split("\n", 1)[0].lower()
        if any(k in title for k in doctrim.FIXED):
            out.append(part)
    return out


p = doctrim.plan(DOC)
assert (p["family"], p["current"], p["keep_from"]) == ("r", 67, 66), p
leads = [b["lead"] for b in p["blocks"]]
assert leads == ["r57's tools (2026-12-02):", "State (r56, 19:3xZ; superseded by r58's header).",
                 "r53 (2026-12-02 06:2xZ on):", "r40 snapshot (kept for its method)", "FIRST (r65 handover): close out.",
                 "Q61: steps DONE by r54", "r64"], leads
# r57, r56 and r53 sit next to each other: one span, one pointer; the subheading follows untagged text, so its own span
assert [len(s["blocks"]) for s in p["spans"]] == [3, 1, 1, 1, 1], p["spans"]
lines = DOC.splitlines(keepends=True)
label = next(b for b in p["blocks"] if b["lead"].startswith("r53"))
assert "".join(lines[label["start"]:label["end"]]).rstrip().endswith("with its tools."), "a label takes its list"
first = next(b for b in p["blocks"] if b["lead"].startswith("FIRST"))
assert "".join(lines[first["start"]:first["end"]]).rstrip().endswith("(b) Lead stage 1."), "indented items, not the next item"
heading = next(b for b in p["blocks"] if b["lead"].startswith("r40"))
assert "inside a fence" in "".join(lines[heading["start"]:heading["end"]]), "a subheading takes its fenced text"
assert not any("r10" in b["lead"] or "r9 " in b["lead"] or "r20" in b["lead"] for b in p["blocks"]), "fenced or fixed"

new, add, spans = doctrim.apply(DOC, "", p, "lane_log.md", "lane_plan_state.md", NOW)
assert doctrim.restore(new, add) == DOC
assert fixed_sections(new) == fixed_sections(DOC), "the header and fixed sections are untouched"
for kept in ("**r66's tools (yesterday):**", "**Goal 2, the stack.**", "| v15 | 0.67 |", "- **Every chain runs under",
             "1. **#38 (this lane's track):**", "- r66: the previous", "## Current state", "## Next steps"):
    assert kept in new, kept
assert new.count("(doc-trim 2026-12-05T04:10Z: ") == len(p["spans"]) == len(spans)
assert sum(doctrim.pointer_line(x) for x in new.splitlines()) == len(spans)
assert "\n(doc-trim 2026-12-05T04:10Z: 3 blocks of r53 to r58, " in new and "\n0. (doc-trim " in new, new
assert add.startswith("## r67 doc-trim (2026-12-05T04:10Z): 5 spans moved verbatim from `lane_plan_state.md`"), add[:120]
assert doctrim.plan(new)["spans"] == [], "a second trim moves nothing"
# a kept block can hold an old one; at the next incarnation the kept block moves too, the earlier pointer inside it,
# and restoring both runs (newest first) gives the first doc back
nested = HEADER + "## Current state\n\n### r66 notes\n\nkept.\n\n**r50 (old):** moved first.\n\n## grants-needed\n\n- None\n"
p1 = doctrim.plan(nested)
assert [b["lead"] for b in p1["blocks"]] == ["r50 (old):"], p1["blocks"]
step1, log1, s1 = doctrim.apply(nested, "", p1, "lane_log.md", "lane_plan_state.md", NOW)
p2 = doctrim.plan(step1, "r68")
assert [b["lead"] for b in p2["blocks"]] == ["r66 notes"], p2["blocks"]
step2, log2, s2 = doctrim.apply(step1, log1, p2, "lane_log.md", "lane_plan_state.md", NOW + datetime.timedelta(hours=1))
both = log1 + log2
assert doctrim.restore(doctrim.restore(step2, both, [s["id"] for s in s2]), both, [s["id"] for s in s1]) == nested
assert doctrim.restore(doctrim.restore(step2, both), both) == nested, "all pointers, run after run"

# ---- --bullets: old items inside the fixed sections ---------------------------------------------------------------------
# measured 2026-12-05: a first adopter's trimmed doc still held 25 old tags in "Decisions in force" and "Running monitors"

FIXED_DOC = HEADER + """## Current state

- (r66) the previous incarnation's state.

## Decisions in force

- (r41) decided X: still in force, so it stays.
- (r42) decided Y; superseded by r60's rule.
  Its indented reasoning moves with it.
- ~~**r43**: an old rule~~ struck through.
- (r44) we no longer use the remote backend: a decision in force, worded with "no longer".
- (r45) superseding the 12-01 rule: it replaced another, it is in force.
- **(r46, not superseded)** still in force.
- (r66) a recent decision stays.

### Standing rules

- (r30, retired) the only item of its section stays.

## Running monitors

- **r52**: watcher pid 4194302, long gone
  with an indented continuation.
- **r53 job**: `job:fit-old` ended.
- **r66 watcher**: the previous incarnation's watcher stays.
- **r50 (stamped)**: a block that holds a stamp stays,
  Last updated: 2026-12-01T00:00Z (lane-a-r50)
<!-- shoal:running begin -->
- **r12 generated**: never read as an item.
<!-- shoal:running end -->

### Running now

- **r20 (watcher)**: the only item of its section stays.

## Pointers

- (r40) `fits/r40.md`: a pointer of r40.
- `timeline.md`: untagged, stays.

## Mission

- (r3) a mission item never moves.
- (r4) nor this one.

## grants-needed

- (r10) a grant item never moves.
- (r11) nor this one.
"""

assert [b["lead"] for b in doctrim.plan(FIXED_DOC)["blocks"]] == [], "without --bullets the fixed sections stay whole"
pb = doctrim.plan(FIXED_DOC, bullets=True)
assert [b["lead"] for b in pb["blocks"]] == ["r42", "~~**r43**:", "r52", "r53 job", "r40"], pb["blocks"]
assert all(b["fixed"] for b in pb["blocks"])
kept = {b["lead"]: b["reason"] for b in pb["kept"]}
assert kept == {"r41": "decision still in force", "r44": "decision still in force", "r45": "decision still in force",
                "(r46, not superseded)": "decision still in force", "r30, retired": "the only item of its section",
                "r50 (stamped)": "holds the Last updated stamp", "r20 (watcher)": "the only item of its section"}, kept
assert not {b["tag"] for b in pb["blocks"] + pb["kept"]} & {3, 4, 10, 11, 12}, "mission, grants, the generated block"
# r42 and r43 sit next to each other (one span), r52 and r53 too
assert [len(s["blocks"]) for s in pb["spans"]] == [2, 2, 1], pb["spans"]
fl = FIXED_DOC.splitlines(keepends=True)
r42 = pb["blocks"][0]
assert "".join(fl[r42["start"]:r42["end"]]).rstrip().endswith("moves with it."), "an item takes its indented lines"
newb, addb, sb = doctrim.apply(FIXED_DOC, "", pb, "lane_log.md", "lane_plan_state.md", NOW)
assert doctrim.restore(newb, addb) == FIXED_DOC
untouched = lambda t: [startdoc.header(t)] + [x for x in t.split("\n## ")[1:] if x.lower().startswith(("mission", "grants"))]
assert untouched(newb) == untouched(FIXED_DOC), "the header, mission and grants-needed are never touched"
for kept_text in ("- (r41) decided X", "- (r44) we no longer", "- (r45) superseding", "- **(r46, not superseded)**",
                  "- (r66) a recent", "- (r30, retired)", "- **r66 watcher**", "- **r50 (stamped)**", "- **r12 generated**",
                  "- **r20 (watcher)**", "- `timeline.md`"):
    assert kept_text in newb, kept_text
assert "\n- (doc-trim 2026-12-05T04:10Z: 2 blocks of r42 to r43, 3 lines" in newb, newb
assert doctrim.plan(newb, bullets=True)["spans"] == [], "a second trim moves nothing"
assert len(doctrim.plan(newb, bullets=True)["kept"]) == len(pb["kept"]), "and keeps the same items"
for line, want in (("- (r9, superseded) x", True), ("- **r9 (retired 12-01)**", True), ("- (r9) replaced by Z", True),
                   ("- (r9) no longer in force", True), ("- ~~(r9) x~~", True), ("- (r9) superseding W", False),
                   ("- (r9) we no longer do V", False), ("- (r9, not superseded)", False), ("- (r9) we replaced V", False)):
    assert doctrim.retired(line) is want, (line, want)

# ---- the property: moved spans plus pointers restore the original, over many generated docs -----------------------------

PIECES = [
    lambda r, t: f"**r{t}'s note ({r.randint(0, 23):02d}:1xZ):** text naming r{r.randint(1, 9)} and `ab-r{t}-job`,\n  continued.\n",
    lambda r, t: f"**State (r{t}, superseded by r{t + 1}).** Q-old.\n  1. item one\n  2. item two\n",
    lambda r, t: f"**r{t} (on {r.randint(0, 23):02d}:2xZ):**\n\n- **Found (r{t}):** a.\n- b, untagged.\n",
    lambda r, t: f"- **FIRST (r{t}):** an item\n  with continuation\n",
    lambda r, t: f"0. **Steps DONE by lane-a-r{t}**\n   **Timing:** indented.\n",
    lambda r, t: f"- (r{t}) a parenthesis-led item\n",
    lambda r, t: f"r{t}: a word-led paragraph\nwith a lazy continuation\n",
    lambda r, t: "**Untagged lead.** stays.\n",
    lambda r, t: "| a | b |\n| --- | --- |\n| 1 | 2 |\n",
    lambda r, t: f"```\n## r{t} fenced heading\n**r{t} (fenced):** x\n```\n",
    lambda r, t: f"  ```bash\n  # r{t} indented fence\n  ```\n",
    lambda r, t: f"### r{t} subheading\n\nbody of r{t}.\n",
    lambda r, t: f"(doc-trim 2026-12-01T00:00Z: 1 block of r{t}, 3 lines, moved verbatim to `x_log.md` (\"y\") as dt-20261201T000000Z-1)\n",
    lambda r, t: "plain prose with no tag at all\n",
    lambda r, t: f"- (r{t}, superseded by a later rule) an old decision\n  its reasoning.\n",
    lambda r, t: f"- ~~(r{t}) a struck rule~~\n",
    lambda r, t: f"<!-- shoal:running begin -->\n- **r{t} generated**: x\n\n- `job:a-r{t}-b` running\n<!-- shoal:running end -->\n",
]
SECTIONS = ["Mission", "Current state", "Next steps", "Decisions in force", "Running monitors", "Pointers", "Timeline",
            "NOW", "grants-needed", "Collaborators"]


def generate(r: random.Random) -> str:
    cur = r.randint(5, 80)
    parts = [f"# lane-{r.randint(1, 9)}\n\nLast updated: 2026-12-05T0{r.randint(0, 9)}:00Z (lane-r{cur})\n\n"
             f"**r{cur - r.randint(0, 9)}** header text.\n\n"]
    for title in r.sample(SECTIONS, r.randint(3, len(SECTIONS))):
        parts.append(f"## {title}\n\n")
        for _ in range(r.randint(0, 6)):
            parts.append(r.choice(PIECES)(r, r.randint(1, cur)))
            parts.append("\n" * r.choice((0, 1, 1, 2)))
    text = "".join(parts)
    if r.random() < 0.3:
        text = text.replace("\n", "\r\n")
    if r.random() < 0.3:
        text = text.rstrip("\r\n")
    return text


rng = random.Random(20261205)
moved_any = moved_bullets = 0
for case in range(400):
    doc = generate(rng)
    p = doctrim.plan(doc)
    old_log = rng.choice(("", "# log\n\n## r1 start\n", "# log without a final newline"))
    if p["spans"]:
        moved_any += 1
        new, add, spans = doctrim.apply(doc, old_log, p, "lane_log.md", "lane_plan_state.md", NOW)
        assert doctrim.restore(new, old_log + add, [s["id"] for s in spans]) == doc, (case, doc)
        assert fixed_sections(new.replace("\r\n", "\n")) == fixed_sections(doc.replace("\r\n", "\n")), case
        for b in p["blocks"]:
            assert b["tag"] < p["current"] - 1, (case, b)
            assert "generated" not in b["lead"], (case, b)
        assert doctrim.plan(new)["spans"] == [], (case, doc)
    # --bullets: the same property, and the header, mission and grants-needed untouched, a decision moved only when
    # marked out of force, the generated block never
    pb = doctrim.plan(doc, bullets=True)
    if pb["spans"]:
        moved_bullets += len(pb["blocks"]) > len(p["blocks"])
        new, add, spans = doctrim.apply(doc, old_log, pb, "lane_log.md", "lane_plan_state.md", NOW)
        assert doctrim.restore(new, old_log + add, [s["id"] for s in spans]) == doc, (case, doc)
        assert untouched(new.replace("\r\n", "\n")) == untouched(doc.replace("\r\n", "\n")), case
        dl = doc.splitlines(keepends=True)
        for b in pb["blocks"]:
            assert b["tag"] < pb["current"] - 1, (case, b)
            assert "generated" not in b["lead"], (case, b)
            if b.get("fixed") and "decision" in b["section"].lower():
                assert doctrim.retired(dl[b["start"]]), (case, b)
        assert doctrim.plan(new, bullets=True)["spans"] == [], (case, doc)
assert moved_any > 200 and moved_bullets > 100, (moved_any, moved_bullets)

# ---- the command ----------------------------------------------------------------------------------------------------

d = os.path.join(T, "lane")
os.makedirs(d)
doc_path, log_path = os.path.join(d, "lane_plan_state.md"), os.path.join(d, "lane_log.md")
with open(doc_path, "w") as fh:
    fh.write(DOC)
with open(log_path, "w") as fh:
    fh.write("# lane: log\n\n## r66 (took over)\n\nentry.\n")
before_log = open(log_path).read()
rc, out = run("doc-trim", doc_path, "--dry-run")
assert rc == 0 and "would move 5 spans" in out and "FIRST (r65 handover): close out." in out, out
assert open(doc_path).read() == DOC and open(log_path).read() == before_log, "--dry-run writes nothing"
rc, out = run("doc-trim", doc_path, "--dry-run", "--json")
j = json.loads(out)
assert j["current"] == "r67" and j["keep_from"] == "r66" and len(j["spans"]) == 5 and j["dry_run"], j
rc, out = run("doc-trim", doc_path)
assert rc == 0 and "moved 5 spans" in out and " as dt-" in out and "commit both files" in out, out
after_doc, after_log = open(doc_path).read(), open(log_path).read()
assert after_log.startswith(before_log), "the log is append-only"
assert doctrim.restore(after_doc, after_log) == DOC
rc, out = run("doc-trim", doc_path)
assert rc == 0 and "nothing to move" in out and open(log_path).read() == after_log, out
# a bare plan_state.md finds the directory's only *_log.md; none found exits 2; --log names (and may create) one
d2 = os.path.join(T, "lane2")
os.makedirs(d2)
bare = os.path.join(d2, "plan_state.md")
with open(bare, "w") as fh:
    fh.write(DOC)
rc, out = run("doc-trim", bare)
assert rc == 2 and "--log" in out and open(bare).read() == DOC, out
new_log = os.path.join(d2, "history_log.md")
rc, out = run("doc-trim", bare, "--log", new_log)
assert rc == 0 and os.path.isfile(new_log) and doctrim.restore(open(bare).read(), open(new_log).read()) == DOC, out
assert doctrim.log_path(bare) == new_log, "a bare plan_state.md's only *_log.md"
with open(bare, "w") as fh:
    fh.write("# x\n\nLast updated: 2026-12-05T00:00Z\n\n## Mission\n\nno tags.\n")
rc, out = run("doc-trim", bare)
assert rc == 0 and "names no incarnation tag" in out, out
# --bullets: the old items in the fixed sections, and what it keeps there and why
fdoc = os.path.join(d, "fixed_plan_state.md")
with open(fdoc, "w") as fh:
    fh.write(FIXED_DOC)
rc, out = run("doc-trim", fdoc, "--log", os.path.join(d, "fixed_log.md"), "--dry-run")
assert rc == 0 and "nothing to move" in out and "kept" not in out, out
rc, out = run("doc-trim", fdoc, "--log", os.path.join(d, "fixed_log.md"), "--bullets", "--dry-run")
assert rc == 0 and "would move 3 spans" in out and "kept 7 old items in fixed sections" in out, out
assert "Decisions in force, r41: kept: decision still in force" in out and "kept: the only item of its section" in out, out
rc, out = run("doc-trim", fdoc, "--log", os.path.join(d, "fixed_log.md"), "--bullets", "--dry-run", "--json")
j = json.loads(out)
assert j["bullets"] and len(j["spans"]) == 3 and len(j["kept"]) == 7 and j["kept"][0]["reason"] == "decision still in force", j
rc, out = run("doc-trim", fdoc, "--log", os.path.join(d, "fixed_log.md"), "--bullets")
assert rc == 0 and "moved 3 spans" in out, out
assert doctrim.restore(open(fdoc).read(), open(os.path.join(d, "fixed_log.md")).read()) == FIXED_DOC
w = "\n".join(startdoc.v2_warnings("x.md", FIXED_DOC, cap=10 ** 6))
assert "`--bullets` also moves 5 old items from the fixed sections" in w, w

# ---- doc-check warnings (advisory) ----------------------------------------------------------------------------------

dead = subprocess.Popen([sys.executable, "-c", "pass"])
dead.wait()
sid = f"doctrimtest{os.getpid()}"
state = os.path.join("/tmp", sid, "jobs")
os.makedirs(state, exist_ok=True)
for name, rc_text in (("fit-a-watch", "0\n"), ("fit-b", None)):
    unit = f"shoal-{sid}-lane-{name}"
    meta = {"unit": unit, "shoal": sid, "slug": "lane", "name": name, "rc_file": os.path.join(state, unit + ".rc")}
    with open(os.path.join(state, unit + ".json"), "w") as fh:
        json.dump(meta, fh)
    if rc_text is not None:
        with open(meta["rc_file"], "w") as fh:
            fh.write(rc_text)
monitored = DOC.replace("pid 4194301", f"pid {dead.pid}").replace("watcher pid 4194300", f"watcher pid {os.getpid()}")
monitored = monitored.replace("- Jobs: `job:fit-a-watch` (waited on).", "- Jobs: `job:fit-a-watch` (waited on), `job:fit-b`.")
monitored += "\n" + ("padding line for the budget\n" * 1500)
wdoc = os.path.join(T, "warn_plan_state.md")
with open(wdoc, "w") as fh:
    fh.write(monitored)
r = startdoc.check(wdoc, sid=sid)
w = "\n".join(r["warnings"])
assert r["ok"] and not r["problems"], r  # every v2 check is advisory
assert "incarnation tags older than the previous incarnation r66 (r3 to r65; advisory)" in w, w
assert f"`shoal doc-trim {wdoc}` moves the 7 blocks" in w, w
assert f"monitor pid {dead.pid} " in w and f"monitor pid {os.getpid()} " not in w, w
assert "job:fit-a-watch (line" in w and "has finished (exit 0)" in w and "job:fit-b" not in w, w
assert "over the 40 KB live-doc budget" in w, w
assert "job:fit-a-watch" not in "\n".join(startdoc.check(wdoc)["warnings"]), "no shoal named: jobs are not read"
rc, out = run("doc-check", wdoc)
assert rc == 0 and "live-doc budget" in out and "note:" in out, out
# the budget is a repository setting: [tiers] doc_max_bytes
repo = os.path.join(T, "repo")
os.makedirs(os.path.join(repo, ".shoal"))
subprocess.run(["git", "init", "-q", repo], check=True)
with open(os.path.join(repo, ".shoal", "lifecycle.toml"), "w") as fh:
    fh.write("[tiers]\ndoc_max_bytes = 1024\n")
small = os.path.join(repo, "plan_state.md")
with open(small, "w") as fh:
    fh.write(DOC)
assert "over the 1 KB live-doc budget" in "\n".join(startdoc.check(small)["warnings"])
with open(os.path.join(repo, ".shoal", "lifecycle.toml"), "w") as fh:
    fh.write("[tiers]\ndoc_max_bytes = 0\n")  # below its floor: the default is kept, and reported
assert "live-doc budget" not in "\n".join(startdoc.check(small)["warnings"])

# 2026-12-05: a lane at r19 whose doc mentions a peer's r38 read as current r37, and its own r18/r19 blocks would have
# moved. A current guessed from the text above every block's own tag is refused; the role's recorded tag is used first.
peer_doc = ("# lane plan\n\nLast updated: 2026-12-05T17:00:00Z\n\n## Current state\n\n"
            "**r19 (now)**: working; asked circuit-tracer-dev r38 about the map.\n\n"
            "**r18**: the handover.\n\n**r12**: old notes.\n\n## Log pointers\n\nsee the log\n")
p_guess = doctrim.plan(peer_doc)
assert p_guess.get("refused") and "pass --current" in p_guess["refused"] and not p_guess["spans"], p_guess
p_ok = doctrim.plan(peer_doc, "r19")
assert not p_ok.get("refused") and [b["tag"] for b in p_ok["blocks"]] == [12], p_ok["blocks"]
import unittest.mock as _mock
with _mock.patch.object(doctrim, "recorded_current", return_value="r19"):
    d = os.path.join(T, "peer_plan_state.md")
    with open(d, "w") as fh:
        fh.write(peer_doc)
    r = subprocess.run([sys.executable, os.path.join(SHOALD, "cli.py"), "doc-trim", d, "--dry-run"],
                       capture_output=True, text=True)
# the subprocess cannot see the mock: without a recorded tag (no spec names this doc) it refuses, and says how to fix it
assert r.returncode == 2 and "refused" in r.stdout and "pass --current" in r.stdout, (r.returncode, r.stdout, r.stderr)
assert doctrim.recorded_current(os.path.join(T, "no-such-doc.md")) == ""

shutil.rmtree(os.path.join("/tmp", sid), ignore_errors=True)
shutil.rmtree(T, ignore_errors=True)
print("doc-trim ok")
