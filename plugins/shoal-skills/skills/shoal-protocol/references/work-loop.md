# The work loop

Guidance and command forms for rules 1, 2 and 9. `next` names what needs you at a boundary and the command for it; each line is
to be acted on at that boundary.

## The forms of `queue`

- `--active <item> --next <a,b,c>`: claims the active item and declares your queue version. Fill `next` up to the group's limit
  (`next` prints it), or say why it is shorter with `--reason`.
- `--done <item> --url <evidence>`: records completion; drop the item from `--next` in the same write. It ends the item for
  every role, except a `:review`, which ends your share only. `--done-part <item>` ends your share of any item (one slice of
  several); `--done-close <item>` ends the item with your review. A `--done` of an item that another role holds or was offered
  is refused: choose one of the two.
- `--pass <item>:<class>[:suggest=<role>]`: declines an item (classes: `ledger.md`).
- `--wait <sub> --holder <who> --target <kind:ref> [--rescan-min N] [--blocked-on <role>:<item>]`
- `--idle`: an empty queue, or every next item blocked and, if you fill your own queue, no offer or workable `BOARD` candidate.
- `--blocked ITEM=<blocker>` (repeatable; `ITEM=` clears it): why a next item cannot start.
- `--ask`, `--answered`, `--drop-ask`, `--hold-ask`, `--reopen-ask`: `asks-and-offline.md`.

`next --peek` reads on someone else's behalf and marks nothing read.

## Naming a blocker

| the item waits on | blocker |
| --- | --- |
| another role's item | `<role>:<repo#n>` (that role sees `BLOCKING`) |
| its own run | `job:<name>`, `gh-run:<owner/repo>:<id>`, `az-build:<id>`, `time:<ISO UTC>`, `resv:<id>`: the board shows it in progress |
| a lease | `lease:<key>` |
| something outside the shoal | `upstream:gh-issue:<owner/repo>#<n>` or `upstream:gh-pr:..` |
| a maintainer decision | `ask[:<n>]`, with the ask recorded |
| another role's word: it rests on purpose until that role asks | `order:<role>[:<why>]`: cleared by a request or an offer from it, looked at once a day; its `next` shows `ORDER AWAITED` |
| none of these | `hold:<why>`: the last resort. It names nothing, never clears by itself and expires; re-record it only after re-checking what it says |

A checkable blocker clears itself. Work the item needs that has no issue yet is not a blocker: do it within the item, or file
it. When every next item is blocked and `next` shows a candidate, an imperfect lane fit beats a short queue.

## Wait kinds

| substate | for |
| --- | --- |
| `local-ci`, `remote-ci` | CI only: a suite, build or check that validates a change. A busy GPU or cpu-heavy lease is a `local-ci` wait on `lease:<key>`, not a reason to idle |
| `research-proto` | a run that answers a research question or tries out a prototype, wherever it runs |
| `research-window` | research scheduled but not running: `time:<ISO UTC>`, or the `job:`, `lease:` or `resv:` it waits for |
| `session-blocked` | another role of this shoal, with `--blocked-on <role>:<item>`. It files a request with that role, so say in `--holder` exactly what it must do |
| `upstream` | something outside the shoal, with a `gh-issue:` or `gh-pr:` target |
| `user-auth`, `user-design` | a recorded and raised ask |

The target kinds are in `providers.md`. A wait covers the active item only: with a workable next item, go on with that. Waits
expire (4 h for maintainer, peer and research waits, 3 h for CI, 12 h for `upstream`), but shoal re-proves a pending target
itself and wakes you when it resolves.

For GPUs another role reserved, queue a request of your own (`watchers-and-waits.md`) and wait on `resv:<its id>`, or wait on the
holder's. Such a wait is also woken once when GPUs free on another pool host (`capacity-freed`): read `shoal pool status`, then
reserve them and re-point your wait, or keep it; another role may take them first.

## Your start doc and a handover

Every wake re-reads your whole context, so a long session gets expensive, and shoal hands you to a fresh session on your start
doc (contract: shoal `docs/start-doc.md`; check: `shoal doc-check <doc>`).

- **`auto` mode:** at your next quiet boundary after `next` prints `CONTEXT <n>k (limit <m>k)`, with no step of yours. Bring the
  doc up to date before that turn ends. A doc that fails its contract is not handed over; you are woken to fix it.
- **`page` mode:** end the turn with `queue --idle --restart-ready`, or your wait plus `--restart-ready`.
- Never restart yourself. Keep what the doc names in a place that outlives a session's job folder, such as `tools/` beside it.
- **Deferring it once:** `--defer-handover job:<name>|time:<ISO UTC> --defer-reason "<why>"` on a `queue` write, for a critical
  path only (a result you must act on the moment it lands). It ends at that target, about 6 h, or about 750k tokens.

**At the checkpoint** move finished detail to your append-only log, then `shoal doc-trim <doc> --dry-run`, carry anything still
open in a listed block into NEXT, and run it without `--dry-run`. `shoal doc-check <doc> --shoal <id> --slug <you>
--refresh-running` rewrites a RUNNING block from shoal's own records (edits inside its markers are lost), and `--bullets` also
moves old items out of Running monitors and Pointers. A list you read only when choosing the next piece of work (follow-ups, ideas, candidate
experiments) may live in a sibling file the start doc links to; what the next session must act on stays in the start doc.

**After an automatic handover** shoal has trimmed and committed the doc. `next` then prints what is left for the new session:
`START DOC TRIMMED`, `DEEP PASS DUE`, `START DOC OVER BUDGET`.

**Archiving.** `queue --restart-ready` (or `shoal lifecycle checkpoint <start-doc>`) adds read-only advice: header, dangling
references, untracked files, archive candidates. In propose mode list the candidates, or keep one with `keep: <reason>`; tell an
owner whose live document references a file before you propose its move. When `effective_mode` is `auto` it lists `commands`: move
what outlives your role up a tier first (a research result to the repository's wiki, a host fact to its runbook, a shared script
to the shared scripts), then run them. If one refuses, fix what it names or keep the file with a reason. `auto not applied` means
your start doc shares a directory with another role's: propose, and ask the operator for a split.

**The deep pass.** `shoal lifecycle deep-pass <start-doc>` reports what to fold into the start doc or a repository-level home,
which `keep:` reasons to review and which cold candidates to take. Append the marker line it prints to your log.
