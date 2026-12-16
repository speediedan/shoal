# The start doc (plan_state)

Every session that shoal hands over keeps one **start doc**: a present-tense live plan from which a fresh session can
continue with nothing else. A role's start doc is its spec `doc`. Its brief names it, `shoal next` prints the context advisory
that asks for it to be refreshed, and the new incarnation reads it first. The handover is only as good as this document, so
shoal states what it must hold and checks it: `shoal doc-check <path>`.

## Required

| Section | What it holds |
|---|---|
| `Last updated: <UTC timestamp>` | A line anywhere in the doc, for example `Last updated: 2026-10-22T19:05Z`. Update it whenever the doc is refreshed. The newest stamp counts. It is the handover's proof of refresh |
| Mission | What the session is for and what it delivers |
| Current state | Where things stand now, dated. A "Resume here" section counts |
| Next steps | What to do next, in order. A "Resume here" section counts |
| grants-needed | One line per authorization a successor needs (scope and giver); `- None pending` when there is none |

## Recommended

| Section | What it holds |
|---|---|
| Decisions in force | What was decided, so a successor does not reopen it |
| Running monitors | Every watcher or background job that must survive, with its re-arm command |

**An append-only companion log** with the same file stem is recommended for everything that is history: session
narratives, negative results with their measurements, superseded state. Moving history there keeps the start doc short, which
is what makes a handover cheap. Shoal appends to the log only through `shoal doc-trim`, and reads only its deep-pass markers.

**The header** is everything above the first `##` section: the title, the `Last updated` stamp and a few lines of current
state (status, the active item and its blocker, open asks). A peer that needs only a role's state reads just this, with
`shoal doc-head <path>` or `shoal doc-head --shoal <id> --slug <role>`, so it is kept short: at most 40 lines and 3 KB unless
the repository's [`lifecycle.md`](lifecycle.md) settings say otherwise. `doc-check` warns on a header over its cap, or one
holding only the title and stamp; it does not fail on either. `shoal doc-head --all` reports every root start doc's header
against its cap.

Sections are found by keyword in the headings, case-insensitive. `Mission and deliverables`, `Current state (2026-10-22)` and
`Grants-needed` all qualify.

## Contract v2: a doc that stays small

A long-running role's start doc grows without bound when each incarnation adds its own block and none is taken out. On
2026-12-03, 3 of 13 role start docs were over the header cap; the largest was 113 KB and 885 lines, with 16 to 30
incarnation tags, and its handovers read 125k to 230k tokens in their first turn. Contract v2 keeps the doc to the
present and sends history to the companion log.

**Fixed sections, overwritten, never appended to.** One `Last updated: <UTC> (<incarnation>)` line, then:

| Section | What it holds |
|---|---|
| NOW | At most about 15 lines: running jobs, the recorded wait, the watcher, a one-line state |
| NEXT | Ordered steps, each an exact command or a pointer |
| DECISIONS IN FORCE | One line each, with a pointer to the file that holds the reasoning |
| POINTERS | The topic homes in the role directory: timeline, decisions, one file per experiment |
| GRANTS-NEEDED | As in contract v1 |
| MISSION | As in contract v1 |

No incarnation tags inside the sections: a successor needs what is true now, not which incarnation found it. Contract
v1's keyword matching still applies, so `## NOW` counts as the current state and `## NEXT` as the next steps.

**`shoal doc-trim <doc>`** moves the history out, deterministically (no model): every incarnation block older than the
previous incarnation goes, verbatim, to the companion log, and one pointer line takes its place:

```
(doc-trim 2026-12-05T04:17Z: 3 blocks of r54 to r57, 91 lines, moved verbatim to `lane_log.md` ("FIRST (r57): ...") as dt-20261205T041743Z-3)
```

- **Tags**: `r65`, `C72` and `<role>-r65`; one family per doc (the one the `Last updated` line names, else the commoner
  one). Job names (`ab-r55-fit2`), paths (`tools_r55/`), request ids and card names are not tags. The current
  incarnation is `--current r67` when given, else the tag shoal recorded for the role whose start doc it is, else the tag on
  the newest `Last updated` line, else the highest tag; that last guess is refused when it is above every block's own tag
  by more than one (a doc names other roles' tags too).
- **Blocks**: a subheading (level 3 or deeper) whose title names a tag, with everything to the next heading at its level
  or above; a column-0 paragraph or list item whose lead names a tag (the lead is the first `**bold**` span, else a
  leading parenthesis such as `(r64)`, else the first word such as `r64:`), with its indented continuation. A lead that
  is a whole line ending in a colon (`**r53 (on 06:2xZ):**`) labels the list under it, which moves with it. A block's
  incarnation is the highest tag in its lead, and it moves when that is older than the previous incarnation (at `r67`,
  `r65` and older move; `r66` and `r67` stay). Blocks that only blank lines separate move as one span, under one pointer.
- **Never moved**: the header (everything above the first `##` section); any section or subsection whose heading names
  mission, decisions, pointers, grants-needed, running or monitors (except, with `--bullets`, their old items); the
  generated RUNNING block, wherever it sits; a block that holds a `Last updated` line; a `##` section's own heading and
  its untagged text. Text in fenced blocks is never a lead.
- **`--bullets`** (opt-in) also moves the fixed sections' old column-0 list items: an item whose lead names a tag older
  than the previous incarnation (`- (r41) decided X`, `- **r52**: watcher pid ...`), with its indented lines. Measured
  2026-12-05: a first adopter's trimmed doc still held 25 old tags inside "Decisions in force" and "Running monitors".
  Never from MISSION or GRANTS-NEEDED (or a subsection under one), never the only item of its section, never an item
  holding a `Last updated` line; subheadings and paragraphs in a fixed section stay. In a decisions section an old item
  is a decision still in force, so only one whose first line marks it out of force moves (superseded, retired, reversed,
  withdrawn, `replaced by`, `no longer in force`, or struck through with `~~`); "superseding" and "not superseded" do
  not count. The rest are listed as `kept: decision still in force`, with the other kept items and their reasons, so the
  role can rewrite them without a tag or mark them.
- **Nothing is lost**: the log entry (`## r67 doc-trim (<UTC>): N spans moved verbatim from <doc>`) holds each span between
  `<!-- doc-trim begin <id> -->` and `<!-- doc-trim end <id> -->`, so the pointers and the log restore the original
  byte for byte (the test checks this property over generated docs). The log is written before the doc, so a failure
  between the two leaves a second copy, never a lost block. Read one back with `shoal log-entry <log> r67 --any`.
- **The log**: `<stem>_log.md` beside `<stem>_plan_state.md` or `<stem>_start*.md`; for a bare `plan_state.md` the
  directory's only `*_log.md`, else its `log.md`; else a log the doc names (`Companion log: <name>_log.md`); else `--log <path>`.

```bash
shoal doc-trim <doc> --dry-run    # what would move, span by span; writes nothing
shoal doc-trim <doc>              # move it; prints each span's id; commit the doc and the log by exact path
shoal doc-trim <doc> --json
shoal doc-trim <doc> --bullets --dry-run    # also the fixed sections' old items, and each one it keeps, with why
```

Shoal runs it itself when it relaunches a role ([`lifecycle.md`](lifecycle.md#at-a-handover)), and the new session's `next` names
the blocks that moved. A role runs it at its restart-ready checkpoint, after `--dry-run`: anything still pending in a block it would move goes
into NEXT first, in the present tense, without a tag.

**doc-check's v2 warnings** are advisory, like the header cap: they print as notes and never fail the check.

- Incarnation tags older than the previous incarnation, with how many blocks `doc-trim` would move.
- A monitor that names a dead pid (`pid <n>` in the header, a NOW section, or a section about running work or monitors,
  checked with `os.kill(pid, 0)` on this host), or, with `--shoal <id>`, a `job:<name>` there whose shoal job has
  recorded its exit code.
- The live-doc budget: a start doc over `[tiers] doc_max_bytes` (default 40960 bytes,
  [`lifecycle.md`](lifecycle.md)).

**Staged enforcement.** The existing rule stands: advisory until measured. For one measured week the v2 checks only warn,
with the weekly efficiency review's metrics (first-turn fresh tokens per handover, docs over the header cap). Then
`--restart-ready` and the automatic handover may refuse an over-cap header or dead monitors; never total size alone. Total
size is asked of the next session instead: one launched on a doc over the live-doc budget has its second and later `queue`
writes refused until the doc is under it ([`lifecycle.md`](lifecycle.md#at-a-handover)).

**The RUNNING block.** What runs for a role now, regenerated from shoal's own records so dead pids and finished jobs
cannot accumulate in the doc. Shoal rewrites only the lines between its two markers:

```
<!-- shoal:running begin -->
_Generated from shoal's records by `shoal doc-check --refresh-running` at <UTC>; ..._

- ledger watcher: running, pid <n> (armed <UTC>)
- `job:<name>` on <host>: running since <UTC> :: <command>
- ended jobs (not running): 4; newest `<name>` exit 0 at <UTC>, ...
- reservation <id> on <host>: held, 2 GPUs, until job:<name>
<!-- shoal:running end -->
```

- **Sources**: the role's job records (each job's unit on this host, or for a job placed on another host the cached
  remote read with a 5 s timeout, in parallel; a host that does not answer is named and the job's state left unknown),
  its ledger watcher's sidecar and whether that pid is a live watcher, and its pool reservations (this host's, and each
  other pool host's `pool probe`, with the same short timeout). Running jobs get a line each; ended ones are one count
  line naming the newest three. A dead watcher reads `NOT RUNNING ...: re-arm it`.
- **Refresh**: `shoal doc-check <doc> --shoal <id> --slug <role> --refresh-running`, at each checkpoint; then the doc is
  checked as usual. A doc without the markers is left alone (a note says so) unless `--create-running` asks for the
  block: it goes under the doc's `## ...Running...` heading, else in a new `## Running` section above the first
  section. Unpaired markers are refused, never guessed at; markers quoted in a fenced block are not the block.
- doc-trim never moves the block, and doc-check's monitor notes read it like any running section.

## How shoal uses it

- **The context advisory.** Past `features.health.context_restart_k`, `next` and every wake ask the role to refresh its start
  doc, update `Last updated`, and end with `queue --idle --restart-ready`.
- **Durable references.** Everything the doc names must outlive the session: scripts in `tools/` beside the doc, data in a repo
  or a data directory. A job folder goes when its incarnation is pruned, so `queue --restart-ready` refuses a doc that names one
  still on this host, and notes one that is not. Prune keeps a job its doc names until the doc stops naming it.
- **The proof of refresh.** `queue --restart-ready` runs this check. It refuses a doc that misses a required section, or whose
  stamp predates the first time this session was shown the advisory (or, if it never was, its previous boundary). A refused
  handover costs nothing: the role is mid-turn and fixes the doc.
- **The restart.** In `page` mode the operator restarts the role. In `auto` mode the quorum does: it stops the old session
  and runs `restart --only <role>`. The new session reads the start doc first.

A new role's first doc can be written from a few lines of guidance: `shoal doc-init <path> --role <slug> --mission "<what
it is for>" [--shoal <id>] [--title T] [--next "a; b"] [--grants "scope (giver); ..."]` writes one that meets this contract
(the Herdr app's New role does the same with "Write a starter doc"). It never overwrites an existing file, and the new
session is expected to make it its own at its first boundary.

```bash
shoal doc-init <path> --role <slug> --mission "<guidance>"   # a starter doc; --dry-run prints it
shoal doc-check <path>                          # ok, or each missing section
shoal doc-check <path> --since 2026-10-22T19:00Z   # also: stamped at or after this time
shoal doc-check <path> --json
shoal doc-check <path> --shoal <id>             # also: job: monitors whose job has finished
shoal doc-check <path> --shoal <id> --slug <role> --refresh-running [--create-running]   # rewrite the RUNNING block
shoal doc-trim <path> [--dry-run]               # old incarnation blocks to the companion log (contract v2)
shoal doc-trim <path> --bullets [--dry-run]     # also the fixed sections' old items (decisions: only marked superseded)
shoal doc-head <path>                           # the header only (a role's state, cheaply)
shoal doc-head --all                            # every root start doc's header against its cap
```

The whole handover, including opt-in handover for standalone sessions and the reset per harness: [`handover.md`](handover.md).
What names each file in a start doc's directory, before anything there is moved: [`refs.md`](refs.md).
