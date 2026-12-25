# Context handover

A cold turn re-reads the session's whole context, so a session whose context has grown large is cheaper to hand to a fresh
session than to keep. The handover is the same protocol for every session that keeps a start doc ([`start-doc.md`](start-doc.md)):

1. **Keep the doc current.** A session keeps its start doc restart-ready at every boundary, so a handover can happen at
   any quiet one. Past its limit, the `CONTEXT` advice says the handover comes at the next quiet boundary.
2. **Verify.** The start doc meets the contract (`shoal doc-check`). A doc that fails it is not handed over blind: the
   session is asked to fix it first.
3. **Reset.** At the next quiet boundary past the limit (idle or waiting, between turns), a new conversation starts in the
   same seat, with the start doc as its first message, and the old one is retired.

In `auto` there is no advise-then-refresh round trip and no freshness stamp to prove (maintainer, 2026-11-11): it was one
more step between the limit and the restart that could stall a handover. `page` keeps the operator's step: the role
marks the boundary with `queue --restart-ready`, which proves a refreshed doc, and the operator restarts it.

## Shoal roles

Configured per shoal and per role in `features.health`:
- `context_restart_k`: the limit, in thousands of tokens. A dict sets it per role; 0 exempts a role.
- `context_restart`: `page` (the operator restarts) or `auto` (the quorum restarts). A dict sets it per role:
  `{"*": "page", "<slug>": "auto"}`. In `auto`, the quorum restarts a role past its limit at its next quiet boundary
  (idle or waiting, between turns; `restart-ready` is not needed) once its start doc meets the contract, and wakes it
  to fix a doc that does not (`context-doc`, paging after an hour). A Claude role with a client attached (a card's
  `claude attach`) waits for it to detach, and pages once if that takes 30 minutes.

The advice is the `CONTEXT` line in `next` and in wakes. In `page` mode the proof of refresh is `queue --restart-ready`.
The reset is `restart --only <role>`, a new incarnation. See architecture §7, "Bounding context".

`shoal handoff --spec <spec> --only <role> [--model M] [--effort X] [--ecosystem E] [--force] [--dry-run]` runs the same reset by hand,
on the role's own host, optionally moving it to another model or provider (also the actions dialog's Hand off):

- **It proves what it can first.** The role is at a boundary (restart-ready, status idle or waiting, between turns), and the
  new provider's tool and the start doc are in order. `--force` skips only the boundary check, and can cut off a Claude turn.
- **It refuses a session it cannot stop.** Only a Claude session is stopped from here. A Muse, Codex or opencode session held
  by a running turn or an attached client would go on writing as the role beside the new one, so it refuses, even forced.
  A Claude session with a client attached is refused too: the client keeps its worker alive, so the stop would fail.
- **A note for the new session.** `--note TEXT` goes into its first prompt after the start doc, this handoff only.
- **One at a time.** It shares a per-role lock with the quorum's restart, held until the detached restart exits.
  A role parked before that restart runs stays parked.
- **What it does not prove.** A login on the new provider is not checked, and the restart runs detached: a failure after the
  old session stops shows in `context-restart-<role>.log` and as the role's health conditions. On a provider change the model and effort,
  unless given, go back to the provider's defaults, and the old provider's incarnations are not auto-pruned
  (`prune-incarnations` removes them by hand).

### A role that is not restart-ready

A role that cannot reach a boundary by itself (its provider's usage limit failing every turn, a stuck session, a move
the maintainer orders now) is recovered from its conversation log before `--force`, so the new session starts from what
the old one actually did:

1. **Find the last real work.** The session's log: Claude `~/.claude*/projects/<dir>/<session>.jsonl`, Codex
   `~/.codex/sessions/<y>/<m>/<d>/rollout-*-<thread>.jsonl` (its last `task_complete` without an `error`, and the
   last assistant message), Muse/opencode their session view. Compare it with the start doc's `Last updated` and the
   role's latest ledger writes (`queue`, `state`, `claim`, `done`).
2. **Reconcile.** Write into the start doc whatever the log shows after its last update (a PR opened, a job started, a
   claim released). When the doc is current to the last real work, leave it.
3. **Note what happened since.** CI verdicts, mail and asks that arrived after the last real work go in `--note`, with
   any mismatch between the doc and the ledger (an active item, the queue), so the new session checks them first.
4. **Check the target.** `shoal accounts` on the role's host; `--keepalive` refreshes a lapsed Claude sign-in.
5. **Hand off.** `shoal handoff --only <role> [--ecosystem E --account A --model M --effort X] --force --note "..."`,
   dry run first, then confirm the new session, its watcher and its first ledger write.

## Standalone sessions (opt-in)

A session saved in the viewer registry (`shoal ui pick --save`) opts in with its start doc:

```bash
shoal ui handover <label|job> --doc <plan_state.md> --mode auto   # or advise; --k N (default below)
shoal ui handover <label|job> --waiter <command>                  # its own waiters (repeatable; `-` clears)
shoal ui handover <label|job> --mode off                          # turn it off
shoal ui handover --list                                          # every saved session: mode, limit, context, step
```

- **The limit.** The entry's own `--k`, else 300k, as a shoal role's (maintainer, 2026-12-09; it was 500k). An operator
  seat (a label in the host's `[offline] operator_seats`) has a setting of its own, also 300k by default: the host config
  moves each (`[handover] operator_k`, `standalone_k`). An operator seat is woken often and each wake re-reads its whole
  context: measured 2026-12-09, one ran at 535k on average and spent 13% of both hosts' tokens overnight.
- **Its waiters.** A seat that keeps a background watcher (a mail watch script of its own) always has a task in flight.
  Undeclared, that task held every wake to the seat and kept it from its handover for as long as it ran (measured
  2026-12-09: 634k against a 500k limit, never reset). `--waiter <command>` declares a distinctive part of the command
  line (`eventwait.sh`): a task whose every command is a declared waiter, a job or CI wait, or a filter beside one does not
  hold a wake or the reset, as a role's own waiters do not hold its wakes (`backends.only_waiters`). The task stops with
  the old job; a wake says which waiters were stopped, and the reset's first message asks the new session to arm them
  again as its start doc says. Anything else in the same command (`watch.sh && <a test suite>`) is still work.

- **Live toggle:** it works on a live session. Opting in while past the limit starts at once: in `auto` a Claude seat whose
  doc meets the contract is reset at its next idle moment (never mid-turn); otherwise it is advised, one turn delivered
  directly (an idle session is stopped and resumed with the message).
- **Who drives it:** the feeder (`shoal ui feed`) checks every opted-in session about every 5 minutes, with no model calls.
  In `auto` mode it resets a Claude seat past its limit and idle at its prompt (no turn running, and no background task
  beyond its waiters or tasks proven over) on its doc as it stands; it advises only when the doc fails the contract, and
  resets once it meets it.
- **A reset cut short.** The feeder marks the entry (`handover_state.step = launching`, with its pid) before it launches the
  new session, and names that session in the registry only once the old one is stopped. A feeder restarted in between, by an
  upgrade for instance, takes over the session already launched instead of launching a second one (measured 2026-12-19: two
  sessions ran as one operator seat). When none was launched, the reset begins again after a minute. A hand-run
  `shoal handoff` sets the same mark, so the feeder leaves the seat alone until that command ends.
- **`advise` mode** stops after the advice, and you reset by hand. So do Muse, Codex and opencode seats in `auto`, whose
  reset is not automatic yet.
- **A failing doc** three hours after the advice shows as `STALLED` in `--list`.

### Watchdog

A seat's own mail watch (a harness task, or an external timer for a headless seat) is what wakes it. The watchdog is
the safety net behind that path, run by the same feeder pass with no model calls (`shoal/ui/seat_watchdog.py`). It was
built after the OpenCode operator seat went silent for an hour on 2026-12-11 and nothing noticed but the maintainer.

```bash
shoal ui watchdog --list                          # every saved session: setting, alert, last wake
shoal ui watchdog <label|job> --mode on|off|auto  # auto (default) covers this host's operator seats only
shoal ui watchdog --once [--dry-run]              # one pass now, as the feeder runs it every 5 minutes
```

- **Mail its watch missed.** Messages to `ext:<label>` in this host's shoals that arrived after the seat's last
  recorded activity (its Claude transcript, its OpenCode message store, its Muse or Codex session file) and have waited
  `mail_grace_min` (15) wake the seat between its turns, once per message, with the messages quoted. A wake that does not
  land is retried at the next pass.
- **A hung turn.** A turn that has run `hang_min` (45) with no activity raises an alert: the seat's row in the agents
  list needs you (state `watchdog`) until the turn ends or moves again. Nothing is stopped for it.
- **A harness that does not answer.** No answer to a status probe for `down_min` (10) raises the same alert, and keeps
  the seat's row listed while nothing else reports it. Mail that came meanwhile is delivered once the harness answers.

The limits are host settings in minutes (`[watchdog] mail_grace_min`, `hang_min`, `down_min`); the state is the
registry entry's `watchdog_state`.

## The reset, per harness

`Backend.reset(session, prompt)` is ecosystem neutral: a new conversation in the same seat, whose first message names the start
doc. Each harness implements it in its own way:

| Harness | Reset |
|---|---|
| Claude | a new background job on the prompt, named with the seat's registry label (so a renamed seat's card and the agents list show its current name), with the old job's saved model and effort, in its directory; then `claude stop` on every job holding the old conversation, watched for 20 s and stopped again if a worker comes back (still live ones show in `--list`). The registry follows the new job, and the session's card follows the registry |
| opencode, Muse, Codex | not yet: the handover stops after the advice, and the reset is done by hand |
| ACP client | the target form: `session/new` (same cwd and MCP servers), then `session/prompt` with the start doc. Any harness reachable over ACP gets a reset with no harness code |

**Why Claude's reset is not `/clear`.** Measured 2026-10-22 on a probe session:
- `/clear` can be delivered headlessly and does clear.
- But a background job that was cleared and later stopped splits in two: the job maps back to its original conversation,
  and the cleared conversation becomes a separate job when resumed.
- Waking the original then fails while the other runs.

So a session cleared by hand runs fine until its worker is retired. A new job does not have that problem.

**Copies of one conversation.** Delivering the advice to an idle session stops and resumes it. When the job's id is not its
conversation's prefix (a long-lived job whose conversation was replaced), the resume starts a second job on the same
conversation. Measured 2026-10-24: the advice resumed b193724a's conversation as job 4decf3de, the reset stopped only
b193724a, and the copy stayed beside the new session. So the delivery follows the live copy, the reset stops every copy,
and the reset removes nothing: `claude rm` of the copy made the background service respawn the stopped original. To clean
up by hand, `claude stop` each copy; do not `claude rm` one while another job holds the conversation. Removal is left to
the guarded prune below, which refuses a job whose conversation a live or protected job shares, and stops every job on
the conversation again after each removal.

## Pruning old incarnations

A reset or restart stops the old session and leaves it in its harness's listing. Over weeks the listings fill with retired
`<slug>-r<N>` sessions. A first dry run on one host (2026-11-01, `--all-specs --standalone --matcher`) found 56 prunable
Claude jobs of 74 shoal created, holding 69 GB (mostly in their `tmp/`), and 66 prunable opencode sessions, 63 of them
matcher sessions leaked before the matcher deleted its own. A prune removes them, preferring purge to an archive that
would only duplicate:

| Harness | Prune |
|---|---|
| Claude | no archive exists, so a purge: a tombstone first (`~/.claude/archived_sessions/jobs/<job>/`: `state.json`, `timeline.jsonl`, `ARCHIVE_INFO.txt`; never `tmp/`), then `claude rm <job>`. The transcript under `~/.claude/projects/` stays (Claude Code expires it after 30 days, and `context-report` reads it). Every other job on the conversation is then stopped again and watched, as a reset does |
| Codex | `thread/archive` through `codex app-server` (a flag on the one stored rollout; `codex unarchive` restores it); `--delete`: `thread/delete` |
| opencode | OpenChamber's archive flag (`POST /api/openchamber/sessions/archive`: opencode 2 has no route that sets `time.archived`); `--delete`: opencode's `DELETE /api/session/<id>`, proxied by OpenChamber. Never the opencode CLI |
| Muse | no API: the session directory moves to `archived-sessions/` beside `sessions/` (same date layout); `--delete` removes it. Refused while `.session.lock` is held |

**What is considered.** Only sessions shoal created: a name `<stem>-r<N>` whose stem is a role slug or title in a spec,
or an id in a spec's generation history. `--standalone` adds Claude predecessors of saved standalone seats (the reset
names the new job after the seat, so an older job of the same name); `--matcher` adds leftover `shoal-matcher-*` opencode
sessions.

**What is kept**, with the reason in the table:
- (a) the current session of any role in any spec, retired ones included, matched by job id and by current and original
  conversation id; (b) any role's parked session; (c) any entry in the viewer registry, dismissed ones too, matched
  by the session and job ids it records (a job that only shares the seat's name, such as a stopped `/bg` fork or an
  older job, is not the seat; only an entry that records neither id is matched by its label);
- (d) a live worker, or state working, blocked or idle; (e) a conversation shared with a job that has a worker or is
  protected;
- (f) a recorded worktree that still exists, a git worktree under the job's `tmp/`, or a process running inside either;
- (g) the job the prune runs in; (h) a held Muse `.session.lock` or shoal turn lock, or a ledger-watch still bound to it;
- anything changed more recently than `--min-age` (default 24 h).

**By hand**, dry-run first:

```bash
shoal prune-incarnations --all-specs --dry-run                       # table per harness: id, name, keep/prune, reason, bytes
shoal prune-incarnations --spec <spec> --harness claude,codex        # apply, 10 per batch (--batch N)
shoal prune-incarnations --all-specs --standalone --matcher --delete --min-age 2d
```

**Automatic** (`features.prune`, default off): once incarnation N proves itself (its first queue write after a quorum
restart, the `first-turn` handover event, or `verify_consumer` in `restart`), the role's earlier incarnations (N-1 and before) are pruned,
on every harness, with each harness's default mode. That removes the fallback generation as soon as the first turn proves
itself, and that proof is thin: a Codex archive or a Muse directory move can be undone, but a Claude N-1 is `claude rm`, which leaves
only its transcript until Claude Code expires it. It runs on the host doing the restart, so a role moved between hosts keeps its
old incarnations on the host it left (`prune-incarnations` there). A job whose folder a role's or seat's start doc names is kept until the doc stops naming it,
and `queue --restart-ready` refuses a doc that names one still on this host: what the next session needs belongs somewhere
durable, such as `tools/` beside the doc, not in a job folder that goes with its incarnation. It notes one that is not on this
host without refusing, since that cannot be moved. Removing a role is the one exception: its own doc does not keep its jobs. A park never prunes. `{"enabled": true,
"delete": true}` deletes instead of archiving where a harness can. Retirement condition: fold into the default after two
clean weeks.

**Automatic for a standalone seat** (host switch `prune_standalone`, env `SHOAL_PRUNE_STANDALONE`, default on): once
`shoal handoff` of a saved seat completes and the seat's old or new session is Claude, that seat's older Claude jobs are
pruned at once, detached from the handoff (`prune-incarnations --standalone --harness claude --seat <label> --keep
<old>,<new> --min-age 0 --trigger handoff`, log `/tmp/_host/prune-seat-<label>.log`). Only jobs named after the seat are
considered; the session it left (the fallback until the new one proves itself, as N-1 is for a role) and the new one
are kept, and every guard above still applies. A prune that fails is noted in the handoff's output and never fails the
handoff. Without it, standalone predecessors piled up until a hand prune (19 old jobs of one seat on one host). Set
`prune_standalone = false` in the host config, or `SHOAL_PRUNE_STANDALONE=0`, to keep them for a hand prune.

Each removal is one `pruned` telemetry event. A pruned Claude incarnation keeps its name in `context-report`, from its
tombstone and from the spec's generation history.

## Setting the limit

Context cost is measured, not guessed: `shoal context-report [--days N] [--json]` reads this host's Claude transcripts, with no
model calls. A call is one model reply, counted once by its message id: Claude Code writes one transcript record per
content block, each repeating the reply's usage, and before 2026-12 every record counted, so reports, snapshots
(`"v": 1`) and handover paybacks from then read about 2x high (1.8x to 2.3x measured). Old snapshot files are kept as
written. V2 counts deduplicated replies and v3 adds the daily spend fields. Per session it reports:
- calls and calls per day;
- calls per active UTC hour, cost per call, and first-call input context for sessions that began in the window;
- the fraction of calls that ran one tool and the share of cost by tool class. Each tool on a multi-tool reply gets an
  equal fraction of that reply's cost. Text-only calls go to `other`;
- cold calls (more than half the context written fresh) and cold wakes (gaps over the cache's hour);
- average and current context;
- the cost split (warm reads, writes, cold writes, output), and the cost in base-input tokens (cache read 0.1, 1 h write
  2.0, output 5.0);
- the payback of a handover at the current context, in warm calls and in cold wakes;
- turns (each prompt from the maintainer, a peer or a task notification starts one), calls per turn, and the context
  growth per turn;
- for each candidate limit (`--limits`, default 300,400,500), a replay of the window with a handover at that limit: how many
  would have fired, the turns and hours between them, and the turns a fresh session takes to reach the limit at that growth;
- the sessions Claude Code compacted by itself, how often and at what size. A limit above that size never fires: the window
  is `[handover] claude_compact_k` (600k, so compaction near 567k), set when shoal starts a session.

The payback and the replay start a fresh session at its measured size: the context each role's latest fresh session had at its
first turn (the last 7 days of `handover` telemetry), the median of those for any other session, and 75k only where nothing
was measured. The constant alone read far too low once starts grew (165k to 259k measured 2026-12-15).

The turn count is what a limit means to the session: how often it would be asked to refresh its start doc. Measured
2026-10-24 over three days on one host: the busiest standalone seat grew about 19k per turn, so a 500k limit would have
handed it over every 16 to 27 turns (11 to 13 h); most roles grew 12k to 20k per turn (a fresh role reaches 500k in 21 to
34 turns, one role at 35k per turn in 12); the wake relay (since retired) grew under 3k per turn and would not reach it
for 150 turns.

The first health run on each host after midnight UTC writes yesterday's v3 snapshot to
`<data_root>/_context/<server>-<YYYY-MM-DD>.json` (`features.health.context_snapshot`, default on; `context-report
--snapshot` by hand). Daily snapshots keep even one-call sessions and include Claude subagent spend under the parent role.
The fresh-context metric uses main sessions. For tracked roles and saved local seats, the snapshot also reads Codex
rollout usage, Muse completed-model events, OpenCode's message store and Google Antigravity's `transcript.jsonl`.
Where there is no usable per-call record in
the window, the session is listed as **not measured**; one whose records all lie outside it was idle and is left
out. Native counts are labeled as raw tokens. Claude's rates use its cost weights.

`shoal context-report --trend [--days 8] [--json]` reads completed snapshots from the local data root and shows each
host and day's M per hour, calls per hour, k per call, median first context and tool shares by harness. An active
session-hour is a UTC hour with a measured call in that session. The report sums these hours across sessions.
It shows each role on the latest snapshot day for its host beside its earlier daily median. V2 contributes call rates
and costs. Fresh context and tool shares are available from v3 when measured.

After yesterday's snapshot, `features.health.spend_check` (default on) checks each role against the median of the
previous seven calendar days. Each metric needs three measured baseline days. A note is due if k per call, first
context, or a SHOAL coordination share increases by more than `features.health.spend_creep_pct` (default 25%), or
M per hour rises by more than 50%. The coordination shares cover `next`, `queue`, `msg`, `show`, `claim`, `release`
and `job`/`pool`, each one alone or else all together, and a share must also grow by at least 5 points of the role's
cost. The note says **dearer work** if cost per call is over its limit, **more work** if only the hourly cost is, and
otherwise names what changed at the same cost per call. All crossings fit in one host-day note to the first operator
seat, read when the seat next checks its mail.

Two regimes were measured (2026-10-22):
- **A busy interactive session** pays 70 to 80% of its cost in warm reads, a tenth of its context on every call. A handover
  at 850k repays after about 8 calls.
- **A mostly idle role** pays mostly in cold rebuilds, twice its context per wake. A handover repays on its first cold wake.

So the token case for a handover arrives early in both. The limit is mostly a judgment about continuity: how well the
start doc carries a session.

## Related upkeep

**Stale workers** (`features.health.stale_upkeep`, default on). A Claude worker running an older Claude Code than the
installed one runs its own updater, which reinstalls the current version. Every reinstall restarts the background service
and drops every attached client: measured 2026-10-22, 124 restarts in a day, driven by three old workers.
- The quorum respawns such a worker when it is idle. That takes no turn: a new worker on the same conversation, idle at its
  prompt.
- A busy one is reported once per version, to be relaunched at a quiet moment.
- The running version comes from the background service's roster (`~/.claude/daemon/roster.json`).

**Reattach.** When the background service restarts as an attached client ends (within a minute), the card reattaches the same
session, up to three times, after saying so and giving three seconds to press a key and stay on the card. The service restarts
every 30 minutes and most restarts leave a client running, so a detach at any other time returns to the card. A card whose client binary was replaced by an update reattaches once on the new version.
