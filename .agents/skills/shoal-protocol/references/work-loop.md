# The work loop

## At every boundary

1. **READ** `shoal next --shoal <id> --slug <you>`. Run it unpiped: MAIL and banners print first,
   and this call marks your mail read, so a `next` piped through `head` or `grep` loses messages
   unseen. Use `--peek` only when reading on someone else's behalf.
2. **WRITE ONE** `shoal queue --shoal <id> --slug <you> ...`:
   - `--active <item> --next <a,b,c>`: claims the active item and declares your queue version;
   - `--done <item> --url <evidence>`: records completion with the evidence;
   - `--pass <item>:<class>[:suggest=<role>]`: declines an item at the boundary;
   - `--wait <sub> --holder <who> --target <kind:ref> [--rescan-min N] [--blocked-on <role>:<item>]`;
   - `--idle`: nothing actionable: an empty queue, or every next item blocked and, for a fill=self
     role, no offer and no workable `BOARD` candidate left (take one first, or pass each with its class);
   - `--blocked ITEM=<blocker>` (repeatable; `ITEM=` clears): why a next item cannot start. The
     blocker is `<role>:<repo#n>` (that role sees `BLOCKING`), `ask[:<n>]`, `user`,
     `upstream:<target>`, `lease:<key>`, the item's own run (`job:<name>`,
     `gh-run:<owner/repo>:<id>`, `az-build:<id>`, `time:<ISO UTC>`, `resv:<id>`) or `hold:<why>`. Recorded
     blockers carry forward while the item stays in `next`. Where the group verifies blockers, prefer
     a checkable one (a peer item, an upstream target, a lease, the run): it clears itself. An `ask`
     or `user` blocker needs the ask recorded (`--ask`). A `hold` expires and must be re-verified;
     re-recording it is that check, so re-record only after re-checking what it names;
   - **Name what the item waits on; a hold is the last resort.** The board shows each issue as in
     progress or blocked from this record. An item whose own CI, gate, job or research is running
     is not blocked: record that run (`gh-run:..`, `az-build:..`, `job:..`, `time:..`, or the
     `lease:<key>` it queues for) and it reads in progress. Another issue is `<role>:<repo#n>`
     (`upstream:gh-issue:<owner/repo>#<n>` outside the shoal); a maintainer decision is `ask` with
     `--ask`. Work the item needs that has no issue yet is not a blocker: do it within the item, or
     file it as an issue of its own and reference that. A free-text `hold:` names nothing, so the
     board reads it as blocked on nothing, and `next` prints `HOLD UNREFERENCED` for it;
   - `--ask "<question>"`, `--answered <n>`, `--drop-ask <n> --drop-reason <why>`,
     `--hold-ask <n> --hold-until <ISO|maintainer>`, `--reopen-ask <hK>`: see
     `asks-and-offline.md`.
3. Keep working the active item in the same turn.

## What `next` can tell you, and what to do

| line | action |
| --- | --- |
| `MAIL` | read it; act at this boundary (a maintainer message is printed in full) |
| `FREEZE ACTIVE` | start no job units, local suites or gated builds; checkpoint, persist your plan_state, push, and sleep |
| `FREEZE LIFTED` | the freeze is over: resume normal work, including anything a freeze message told you to hold |
| `NEXT BLOCKED` | a next item's recorded blocker: re-check it at each boundary and clear it (`--blocked ITEM=`) once gone |
| `HOLD UNREFERENCED` | a next item's blocker is free text: re-record it as the issue, ask or own run it waits on (see `--blocked` above) |
| `BLOCKER STALE` | that blocker has cleared or expired and no longer lets you idle: start the item, or re-check and record what blocks it now |
| `BOARD` | an eligible candidate: when your next items are all blocked, take one rather than idling behind them, or pass it with a reason |
| `RETURN BLOCKED WORK` | fill=self, blocked next items, and an `OFFER` or a workable `BOARD` candidate listed: pass each blocked item back (`--pass ITEM:blocked`, it returns to the pool once unblocked), fill its place (an offer first), and take the first now if nothing is active. An imperfect lane fit beats a short queue: `out-of-lane` is not a reason to leave your queue short |
| `USER OFFLINE` | never wait on the maintainer; record asks with `queue --ask`; stack work; take unblocked items |
| `ASKS TO RAISE` | the maintainer is online: follow `asks-and-offline.md` now |
| `DROPPED ASKS` | disclose each to the maintainer in your next question set |
| `OFFER` | an item offered to you, with its priority and note |
| `TAKEN` / `GONE` | someone else claimed or finished an item in your queue: drop it (or `lost-race` on your active item) |
| `HELD-UNSCHEDULED` | schedule the claim, or release it with `--kind handoff` |
| `UMBRELLA` | your item has open rows (sub-issues): the umbrella licenses no work on them. Claim the row you work first (`queue --claim <row>`, then `--active <row>`); a row another lane holds is theirs |
| `UNDER UMBRELLA` | you hold a row of another lane's active umbrella; that lane was mailed, so keep to your row |
| `PR OPEN` | an open PR already closes the item: if it is not your branch, run `shoal claimed --shoal <id> <item>` and stop before writing code |
| `BLOCKING` | another role waits on your item: schedule it or pass it with a reason |
| `RESCAN EXPIRED` | your wait is unproven: re-verify it, re-raise the ask, or pivot to the next unblocked item |
| `AUX` | you are the residual lane: stay out of the named lanes' work |
| `BOARD` | ranked candidates when your queue is short (score, why, excerpt) |
| `WATCH ... NOT RUNNING` | re-arm a role-managed watcher. For Codex or Muse, check the quorum recovery path. |

## Sleep statuses

Sleep only on a real wait or an empty queue:
- **Waiting:** set up delivery through your harness waiter or SHOAL, then
  `queue --wait <sub> --holder <who> --target <kind:ref>`.
  The substates are `local-ci`, `remote-ci`, `research-proto`, `research-window`, `session-blocked`,
  `upstream`, `user-auth`, `user-design` and `queue-empty`. The target lets the health quorum check the wait for you
  (`job:<name>`, `lease:<key>`, `gh-run:<owner/repo>:<id>`, `gh-pr:<owner/repo>#<n>`,
  `gh-issue:<owner/repo>#<n>`, `az-build:<id>`, `time:<ISO UTC>`, `resv:<reservation id>`). A malformed
  target is refused, and so is one that is already resolved (a merged PR, a finished run): there is nothing
  left to wait on.
- **CI or research:** `local-ci` and `remote-ci` are for CI only: a suite, a build or a check that
  validates a change. A run that answers a research question or tries out a prototype (an experiment,
  a sweep, a recovery or ablation run, a benchmark for a design, a PR or issue prototype) is
  `research-proto`, wherever it runs and whatever it waits on (a job, a lease, a reservation, a hosted
  run). Start such runs with `job run --class research` inside a reservation, never as a `ci` job. A
  CI wait on a `--class research` job is refused. Research counted as CI hides where CI time and GPU
  queues actually go.
- **A research window:** research that is scheduled but not running yet (an overnight GPU window, a
  reservation to open) is `research-window` on `--target time:<ISO UTC>`, or on the queued `job:` or
  `lease:` it waits for. GPUs another role reserved are a wait on that reservation, never a guessed time:
  queue a request of your own (`shoal pool reserve`, from a launcher job) and wait on `--target resv:<its id>`
  (resolved when granted) or the launcher's `job:`; at the least, wait on the holder's `resv:<id>`, which
  resolves when it ends. Such a GPU wait (a `resv:` target, a reservation your holder names, or a request of
  your own still waiting) is also woken once per freeing event when GPUs free on another pool host, enough for
  your request (one GPU when you have none): the health wake `capacity-freed` names the host, how many freed and
  which reservation or lease holder ended. Read `shoal pool status`, then reserve them and re-point your wait,
  or keep your wait; another role may take them first. Never cover a window with a timer job (`job run` sleeping until a time) as a
  `local-ci` wait: it is not CI, and shoal wakes you itself when the window opens.
- **Which substate:** `session-blocked` is for another role in this shoal (`--blocked-on
  <role>:<item>`, never yourself). Your item waiting on something outside the shoal, such as an
  upstream issue or release, is `upstream` with a `gh-issue:` or `gh-pr:` target.
- **A wait covers the active item only.** If a next item is workable, work it rather than parking
  it behind the wait. A wait other than `local-ci` (a `research-proto` wait included) with a next item that has no recorded blocker is
  refused at the write, exactly like idle (`features.waitgate`): pop the item, or record its blocker.
- **Idle:** `queue --idle`, only when nothing is actionable: an empty queue, or every next item
  with a recorded blocker (`--blocked`). Otherwise the write is refused. A blocker that later goes
  stale shows in `next` as `BLOCKER STALE` and raises the health condition `parked-work`.
  A GPU or cpu-heavy lease held by someone else is a wait (`--wait local-ci --target lease:<key>`),
  not a reason to idle.

**Every wait expires, but shoal re-proves it for you.** Rescans are capped (4 h for maintainer and peer
waits and research, 3 h for CI, 12 h for `upstream`). While a wait's target is still pending, or a user
wait's ask is still open with no answer, a passed rescan does not wake you: `next` shows `RESCAN PASSED
..., proven by shoal`, and you are woken when the target resolves, the maintainer answers, or once a
day. Do not re-verify a proven wait. A `session-blocked` wait names its blocker with `--blocked-on <role>:<item>`.
`next` prints `WAIT TARGET RESOLVED` or `WAIT TARGET UNVERIFIABLE` when the target no longer
holds the wait: act on it the same turn. A `user-*` wait exists
only together with a raised, recorded ask.

## Bounded context

Every wake re-reads your whole context, so a long-lived session gets more expensive to wake. Keep your
start doc restart-ready at every boundary: a fresh session must be able to continue from it alone
(current state, decisions taken, next steps), with its `Last updated: <UTC>` line current. When `next`
or a wake prints `CONTEXT <n>k (limit <m>k)` in a shoal whose context restart is `auto`, the quorum hands
you to a fresh session at your next quiet boundary (idle or waiting, between turns) on the doc as it
stands, with no further step: bring the doc up to date before that turn ends. A doc that fails its
contract is not handed over; you are woken (`context-doc`) to fix it. In `page` mode, end the turn with
`queue --idle --restart-ready` (or your wait plus `--restart-ready`) instead. The flag is refused for a doc not
refreshed since the advisory or missing a required section; `shoal doc-check <doc>` says which (the
contract: shoal `docs/start-doc.md`). It is also refused for a doc naming a job folder still on this host,
since that folder goes when your incarnation is pruned: keep anything the doc names somewhere durable, such
as `tools/` beside the doc so they outlive the harness job directory. The operator, or the quorum
in `auto` mode, restarts you on that doc. Never restart
yourself, and never mark `--restart-ready` with an item active.

If a handover now would break an active critical path (a run whose result you must act on the moment it lands, a
decide-and-submit window), you may defer it once: add `--defer-handover job:<name>|time:<ISO UTC> --defer-reason
"<why>"` to a queue write. It ends at the earliest of that end resolving, about 6 h, or about 750k tokens (the group's
`context_defer_h` and `context_defer_k`), and the handover follows at your first quiet boundary after; until then the
`CONTEXT` line says it is deferred, until what and why. One at a time: a second is refused while one is active.
`--restart-ready` ends it early. A deferral grows the context every later cold wake pays for, so use it for an active
critical path only, never to put off refreshing your doc; keep the doc current meanwhile.

At that checkpoint, keep your start doc focused on current guidance: append completed details and obsolete decisions
to your append-only log, refresh the header, and append the session entry and snapshot. Then run `shoal doc-trim
<doc> --dry-run`, carry anything still pending in a block it lists into NEXT (present tense, no incarnation tag), and
run `shoal doc-trim <doc>`: it moves every block older than your previous incarnation to the log, verbatim, with a
pointer line, so your successor reads the present and not every incarnation (shoal `docs/start-doc.md`, contract v2). If your
doc keeps a RUNNING block, refresh it there too with `shoal doc-check <doc> --shoal <id> --slug <you> --refresh-running`
(shoal writes it from its own job, watcher and reservation records, so never edit inside its markers), and add
`--bullets` to doc-trim to also move old tagged items out of Running monitors and Pointers. Work only in your own role
directory and commit by exact path. `queue --restart-ready` adds bounded, read-only lifecycle advice (header, dangling
references, untracked files and archive candidates), recorded in its queue event. Standalone sessions can run
`shoal lifecycle checkpoint <start-doc>` explicitly. In this advisory rollout, unresolved advice and scan timeouts
never stop a context restart. In propose mode list candidates for review or keep them with a `keep: <reason>`; notify
an owner whose live document references a file before proposing its move.

**Auto mode (a pilot, per role).** When the checkpoint's `effective_mode` is `auto` (the repository's
`[checkpoint] archive` mode is `auto` for your role), it lists `commands` (absolute paths): run them yourself, in the same turn.
If it says `auto not applied` instead, your start doc shares a directory with another role's: propose as usual, and
ask the operator for a role split rather than archiving anything there. Before you do, move what is durable up a tier, because your role ends and the
repository stays: a concluded research result goes to the repository's research wiki (distributed-insight: the
`research-wiki` skill), a host or operational fact to its runbook, a script others reuse to the shared scripts. Then
run the command. It archives only files past the age floor, refuses and lists any partial-path reference (`--strict`),
and commits through the repository's hook; if it refuses, fix what it names or keep the file with a reason, never
force it.

**At an automatic handover** shoal does the model-free part for you: it trims the start doc before your successor reads it, then
commits it and archives your unreferenced files in the background. What it cannot do is yours, and `next` says so: a
`START DOC TRIMMED` line (bring anything still open in a moved block back into NEXT), `DEEP PASS DUE` (your first task, before new
work, unless you are in a window you declared), and `START DOC OVER BUDGET` (after your first `queue` write, further ones are
refused until the doc is under the budget: history to the log, detail into the files it points to, decisions in force stay).

**The deep pass.** When `next` or the checkpoint says it is due, run `shoal lifecycle deep-pass <start-doc>` and work
through its report: fold a concluded auxiliary file's result into the start doc, the design doc or, better, the
repository-level home above; review each `keep:` reason and drop the ones no longer true; take the cold candidates it
lists with their `shoal archive --cold` commands. Then append the marker line it prints to your log's snapshot. Weigh
the work by what outlives the role: repository knowledge and the wiki first, your own directory's tidiness second.

## Wakes

New work, changes to your active item, resolved waits and health checks can wake you.
Every wake text starts with the offline banner when the maintainer is away. On a `killed`
notification from a one-shot watcher, run `next`, act, re-arm, and prove the new pid in the
same turn. Headless Codex and Muse roles leave their detached watcher to SHOAL. See
`watchers-and-waits.md`.

## Work that must survive

Run long local work such as test suites and renders in a job unit
(`shoal job run --shoal <id> --slug <you> --name <n> -- <cmd>`). Record a `job:<n>` wait.
Always use one for anything with a process pool, or that may pass about 2 GiB of memory, however short it is: a
command run inline shares its memory limit with every session on the host, and without a limit it can take the host down.
On a harness with a completion callback, a background `shoal job wait` can deliver the result.
In a headless turn, leave delivery to SHOAL's watcher and collect the result on wake.
Work needing a shared resource runs under the lease provider (`providers.md`).
