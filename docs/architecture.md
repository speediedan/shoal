# SHOAL architecture

This is a map of the components as the code implements them now. Commands are in
[`operator-cheatsheet.md`](operator-cheatsheet.md); the host contracts are in
[`providers.md`](providers.md); the reasoning behind the design is in
[`decisions.md`](decisions.md) and the failure modes each guard answers are in
[`guards.md`](guards.md). When this document and the code disagree, the code wins and this
document is wrong: fix it in the same change.

## Design drivers

Every mechanism below exists to serve one of these, in this order.

1. **Minimize cross-session communication and session wake-ups.** A wake is a model forward pass
   over a long context, so it is the dominant cost of running a group. Communication is therefore
   asynchronous and indirect:
   - sessions leave traces in a shared ledger instead of messaging each other;
   - a session is woken only when there is work for it, and mail never wakes it;
   - each boundary is one read and one write;
   - the health timers spend no model tokens unless they have to wake someone.
2. **Retain contextual efficiency.** Work is routed to the role whose accumulated context already
   fits it, so each session spends its context on one coherent area instead of re-learning a
   different one per item.
3. **Stay neutral across harnesses and models.** The ledger, the backlog and a small set of CLI
   verbs are the only shared surface. Anything specific to one agent ecosystem sits behind one
   interface, with one implementation per ecosystem.
4. **Recover without a coordinator.** No session holds the plan. Stalls, dead watchers and stale
   waits are detected from ledger and host evidence, and repaired by the timers.

**Scope today.** The design supports a swarm of sessions working efficiently through an ordered,
multi-repository body of work for **one maintainer**. Depending on how useful that proves, a future
incarnation may be refactored to accommodate shoals to which **several users contribute sessions**
while targeting one shared multi-repository work set; what that would need is in
[`limitations.md`](limitations.md), and the direction is sketched in [`roadmap.md`](roadmap.md).

## 1. Shape

A SHOAL group is a set of **semantically aligned roles**. A role is a stable area of expertise,
described by a short brief, that work is routed to so its context stays efficient. Each role is
held today by one live session in any supported agent harness (Claude Code and opencode today;
Codex is planned). The mapping is 1:1 for now, but it need not stay so: a future version could let
several sessions share one role's contextual expertise. The roles cooperate only through **one
append-only event ledger** and **one priority-ordered backlog**. Nobody coordinates: there is no
coordinator role, no queue file per role and no direct messaging between sessions. Each session
reads the traces the others left, acts, and writes one event per decision (stigmergy).

- **Each role owns its queue**: one active item and up to N next items (`features.workwake.next_max`,
  default 3), declared by the role itself as `queue` events in its own ledger file.
- **A session wakes only for work**: new work while it is idle, a change to its active item, the
  resolution of a wait it armed, or an intervention from the health quorum.
- **Per boundary a role makes one read (`shoal next`) and one write (`shoal queue`)**, then keeps
  working the active item.
- **The health quorum** is a pair of timers that use no model tokens unless they wake someone.
- **Telemetry** records every status change and every wake; reports are built from it.

An item is `<repo>#<n>:<verb>`, with verb `fix` or `review`. The backlog is currently a GitHub
Projects v2 board; its order is the priority, and SHOAL never reorders it. The board is one source
implementation (`shoal/sources.py`). A planned design step is to accept any ordered set of tasks
that meets a defined source protocol (stable item ids, an order, open or closed state, and a body
to match against), so a group can work from other trackers or a plain file.

## 2. Components

| component | code | enabled by | job |
| --- | --- | --- | --- |
| CLI | `shoal/cli.py` (`shoal`) | always | every verb; subcommands are defined by the modules below |
| host config | `shoal/config.py`, `config/host.toml` | always | every host-specific value (section 8) |
| spec | `shoals/<id>/shoal.json` in the ledger repository (`shoal/roles.py`, `shoal/layout.py`) | always | roles, sources, repos, `features`, generation history; read again for a second when a sync of the clone is rewriting it, and from the last commit that reads when a push left it unreadable or removed it (`ShoalSpec.read`) |
| ledger | `shoals/<id>/ledger/<writer>.jsonl` (`shoal/ledger.py`, `shoal/ledger_cli.py`) | always | all traffic between roles; one writer per file, and a line is read only in the file of the writer it names and only with the field types of `ledger.FIELD_TYPES` (`parse_line`, one rule for every reader) |
| commons | `shoal/commons.py` (`commons`; also by itself, with nothing else of shoal) | never by itself: every command is a person's or a role's | signed records shared between teams that stay apart, each in a public repository of its own ([`commons.md`](commons.md)). It reads no ledger and no spec, writes to none, and wakes nobody; its files are under `$COMMONS_HOME` (default `~/.local/share/commons`) |
| ledger history | `shoal/ledger_history.py` (`ledger-history`) | always, on the home host | compares the remote branch with where this clone last looked (`refs/shoal/checked/<id>` in the clone) and reports what no append can do: lines taken out or changed, a rewritten branch, and settings commits this host did not make (`shoal-own-saves` in the clone's `.git` lists its own, written when the commit is made and carried through the clone's rebases) that change more than sessions and counters. Health runs it each tick (`ledger-history`); it undoes nothing |
| capability record | `shoal/capability.py` (`capability record`, `capability show`, `capability value`, `capability cost`) | always (`features.capabilities` names the assessor and kinds) | sampled checks of each model's work as `capability` ledger events (with optional session cost from `--since`/`--until`, read locally or from the subject's host via `capability cost`), the state each (model, effort, task kind) has reached, and task cost/value across every group in the ledger repository (section 5) |
| role start doc | each role's `plan_state.md` | always | mission, current state, next steps, `grants-needed`, a `Last updated` stamp, a short header (the contract: [`start-doc.md`](start-doc.md); `shoal doc-check`, `shoal doc-head`); contract v2's advisory warnings (incarnation tags older than the previous incarnation, a dead monitor pid or a finished `job:` monitor, the live-doc budget `[tiers] doc_max_bytes`) |
| doc-trim | `shoal/doctrim.py` (`doc-trim`) | every relaunch of a role (`shoal/tidy.py`); on demand | deterministic, no model: moves a start doc's incarnation blocks older than the previous incarnation to its companion log between `doc-trim begin/end` markers, one pointer line per moved span; never the header, a fixed section or a section's own heading (opt-in `--bullets`: also a fixed section's old list items, never from mission or grants-needed, never a section's only item, in decisions only those marked superseded or retired; each kept one listed with its reason); the pointers and the log restore the original byte for byte ([`start-doc.md`](start-doc.md)) |
| RUNNING block | `shoal/runblock.py` (`doc-check --refresh-running`) | on demand (the role's checkpoint) | rewrites only the lines between a start doc's `shoal:running` markers from the role's job records (unit state here, or the cached remote read with a 5 s timeout, in parallel), its ledger watcher sidecar and liveness, and its pool reservations (here and each pool host's probe, same timeout); `--create-running` adds the block under the doc's Running heading or as a new `## Running` section; doc-trim never moves it ([`start-doc.md`](start-doc.md)) |
| lifecycle settings | `shoal/lifecycle.py` (`lifecycle show`), `<repository>/.shoal/lifecycle.toml` | always | a repository's role-document layout, tiers, header cap, cadences and hooks; hooks only for repositories in the host's `[lifecycle] trusted_repos` ([`lifecycle.md`](lifecycle.md)) |
| checkpoint advice | `shoal/checkpoint.py` (`lifecycle checkpoint`, `queue --restart-ready`) | restart-ready (unless checkpoint mode is `off`) | read-only doc and refs checks in a bounded child (15 s); the reference scan reads for at most 9 s, the directory's own files first, and past that reports `partial: N of M files` with candidates withheld instead of timing out; counts and samples in the queue event, always advisory; for a role whose `[checkpoint] archive` mode is `auto` (one mode, or per role), the `shoal archive --strict` command, with absolute paths, the role runs itself, never for a directory another role's start doc shares (scoped where a symlinked start doc's target lives); model distillation is the role's own work ([`lifecycle.md`](lifecycle.md)) |
| role moves | `shoal/move_role.py` (`move-role`) | on demand | takes a role to another shoal, or renames it in its own (`--to` the same shoal, `--as`), with its queue, claims, offers, asks, wait and mail, references rewritten, and optionally a new start doc (`--doc`); `role-moved` in both ledgers; a re-run finishes an interrupted move ("Moving a role to another shoal", below) |
| retirement hooks | `shoal/retire_hooks.py`, `retire`, `remove-role`, `remove-session`, `lifecycle retire-hook` | trusted `[hooks] on_retire` (opt-out: `--no-archive`) | lock and preflight before teardown, hook after root removal, fresh safety recheck, durable operator-visible outcomes and idempotent retry; routed workers retain the document-host lock ([`lifecycle.md`](lifecycle.md)) |
| archive | `shoal/archive.py` (`archive`, `--restore`, `--cold`, `--finish-staged`) | always | reference-aware warm archival of role documents: refuses roots and live-referenced files (a directory the run empties counts as a file), one commit of exactly its paths, an append-only manifest per directory, undone when the commit does not land, a refusing hook's output kept whole under the git directory, `--finish-staged` commits leftover staged archives whose copy matches `HEAD` and leaves anything else under the archive root reported, `--strict` still rewrites a unique partial path whose file name carries a date or time stamp, `--refusals FILE` records refused marks (never the documents that refer to them), forgets one not refused again for 72 h, and notifies the operator seat (and owning role as plain mail) once when a mark is still refused after 24 h (a sweep caller runs `--finish-staged` first, then passes `--refusals <git dir>/arc-refusals.json`) ([`archive.md`](archive.md)) |
| references | `shoal/refs.py` (`refs`) | always | read-only: the start-doc roots live specs and standalone sessions name, what names each file of a role directory (classes, archive candidates, untracked and dangling), and `--resolve`: where a path a document names is now (live, warm, cold, restored, gone), from the manifests checked against the tree; text files include data tables (`.csv`, `.tsv`) and any `[refs] text_ext`; owners are per start doc, a symlinked start doc's target is a root, and `--age-floor-all` holds back fresh history-only files ([`refs.md`](refs.md)) |
| deep pass | `shoal/deeppass.py` (`lifecycle deep-pass`) | always | read-only advice for a role directory's periodic pass: due (from the log's last `Deep pass` marker), keep reasons, consolidation and cold candidates, archive candidates by rule (`[deep_pass] read_and_superseded`, default `point_in_time/already_read/*`, whatever their age), the trend line; moves nothing ([`lifecycle.md`](lifecycle.md)) |
| handover tidying | `shoal/tidy.py` (`lifecycle tidy`) | every relaunch of a role with an earlier session (`features.tidy`, default on) | no model: `doc-trim` before the new session's brief; then, detached, the commit of the doc and its log through the trusted hook and the archive run over the role's own candidates where `[checkpoint] archive` is `auto`; `next` names the moved blocks, the deep pass as the session's first task when due, and an over-budget start doc; `queue` refuses the session's second and later writes while that doc is still over `[tiers] doc_max_bytes`, never in a declared window or under a freeze ([`lifecycle.md`](lifecycle.md#at-a-handover)) |
| log entries | `shoal/logentry.py` (`log-entry`) | always | read-only: one session's entries (or snapshots) from an append-only log by key, so the log is read an entry at a time ([`lifecycle.md`](lifecycle.md)) |
| standalone registry | `shoal/standalone.py` | always | the per-host list of saved standalone sessions (`ui-standalone.json`); the viewer re-exports it |
| briefs | `shoal/briefs.py` | always | the first prompt of every session, one shape for every role: only what is that role's own (label, start doc, fill, command lines, watcher, grants). The rules are the protocol skill's |
| work loop | `shoal/worker.py` (`next`, `queue`, `asks`, `offline`, `freeze`) | `workwake` | one read and one write per boundary |
| return wakes | `shoal/offline_return.py` (`offline off`, `offline status`) | always | a return's wakes in a detached process, seen by a watcher between its ticks, a few resumes at a time per host, timed (section 4) |
| session watcher | `shoal/ledger_watch.py` (`ledger-watch`) | always (work-only waking with `workwake`) | wakes its own session |
| health quorum | `shoal/health.py` (`health`, timers `health-a` and `health-b`) | `health` | detect and recover stalled roles, dead watchers, stale waits |
| daily context snapshot | `shoal/context_cost.py`, `shoal/spend_usage.py` (`context-report --snapshot`) | `features.health.context_snapshot` (default on), or by hand | one v3 file per host per completed UTC day with deduplicated call rates, fresh context and the cost share of each tool class. Reads local transcripts and token stores (Claude, Codex, Muse, OpenCode and Google) |
| spend trend | `shoal/spend_trend.py` (`context-report --trend`) | on demand | reads v2 and v3 snapshots, aggregates by host, day and harness, and compares each role on the latest day with its earlier daily median |
| session wake | `Backend.wake` in `shoal/backends.py`, one implementation per harness | always | put a wake in front of one role's session (section 7) |
| job units | `shoal/jobs.py` (`job run`, `wait`, `status`, `stop`) | always (brief guidance with `jobs`) | long local work outside the harness |
| pool placement | `shoal/pool.py` (pure planner), `shoal/pool_cli.py` (`pool probe`, `pool status`, `pool expire`, `pool plan`, `job run --place`) | always (queue transfers with `placement`) | place CI jobs across this host and its `[hosts]` routes by predicted queue wait (section 6) |
| idle-GPU watch | `shoal/gpu_watch.py` (`gpu-watch on`, `off`, `status`, `report`, `tick`; timer `shoal-gpu-watch`) | armed per host by the operator, for a bounded period | notice this host's GPUs idle (held or not) past a threshold and climb a measured ladder: facts and factual mail, a budgeted model evaluation, a wake only after that, one operator escalation (section 6, "Idle-GPU watch") |
| standby operator seat | `shoal/standby.py` (`standby on`, `off`, `status`, `check`, `tick`; timer `shoal-standby`) | `[standby]` in the host config of a second host | a saved seat there stands in for the operator seat of a host that hangs, about never, and gives back (section 7, "Standby operator seat") |
| board digest | `shoal/digest.py`, `shoal/sources.py` (`digest`, `triage`, `context`) | `digest` | one board read per group, ranked per role |
| semantic matcher | `shoal/matcher.py`, run by the digest (its transport also serves `gpu-watch`) | `matcher` (`live: false` is shadow) | a model scores items against each lane's brief |
| residual lane | a role with `aux: true`, `aux-init`, `aux-launch` (`shoal/aux.py`) | optional role | work no active lane covers |
| wait-target providers | `shoal/providers.py` | always | resolve `--target <kind>:<ref>` to pending, resolved or unknown |
| harness adapters | `shoal/backends.py` | always | create, message and probe sessions per harness |
| incarnation pruning | `shoal/prune.py` (`prune-incarnations`), `Backend.prune` per harness | by hand; automatic with `prune` (roles) and host `prune_standalone` (standalone seats, default on) | remove old role incarnations and a handed-off seat's older Claude jobs from each harness's session listing, behind guards (section 7) |
| sensors | `shoal/watchers.py` (`watch lanes`, `watch pipeline`) | always | harness server respawn, CI pipeline starvation |
| heartbeat daemon | `shoal/heartbeat.py` | when `health` is off | stall detection without the quorum |
| retirement | `shoal/retirement.py`, `shoal/retire_host.py` (`retire --plan`, `--apply`, `--verify`, `unretire`) | run by the operator | end a shoal in reviewed, resumable steps on every host (section 10) |
| live upgrade | `shoal/upgrade.py` (`upgrade`) | always | roll new code and feature edits into a running group |
| telemetry and reports | `shoal/telemetry/` (`transition`, `report`, reconcile) | always | events, ground truth, the review artifact |
| host instruments | `shoal/psi_watch.py`, `shoal/kill_audit.py` (`kill-audit`) | run by the operator | memory-pressure fires and harness reaps, joined |
| timers | `shoal/systemd.py` (`install-systemd`, `uninstall-systemd`) | per spec | systemd `--user` units named `shoal-<id>-<job>`; a run that reads a service (digest, pipeline, reconcile) within 15 minutes of a boot first waits, up to 4 minutes, until that service answers (`shoal/netwait.py`: a user unit cannot order after `network-online.target`) |
| Claude daemon service | `shoal/claude_daemon.py` (`claude-daemon`, `install-systemd --claude-daemon`) | per host, by hand | one durable `claude daemon` per Claude account as a systemd `--user` service (section 7) |
| preflight | `shoal/doctor.py` (`doctor`) | always | host checks, and group checks with `--spec` |
| state primitive | `shoal/state.py` (`transition`) | always | heartbeat, wait proof and telemetry in one command |
| operator UI | `shoal/ui/` (`ui status`, `ui line`, `view`, `ui open`, `ui feed`, `ui menu`), `plugins/shoal-herdr/` | run by the operator | a read-only status contract for every shoal on a host, a viewer that never resumes, and the Herdr adapter (section 12) |

**Where state lives.**

- **Ledger repository** (a git repository every host clones, `ledger_repo` / `ledger_dir`): the
  spec (`shoal.json`) and the ledger, under `shoals/<id>/`. `ledger-init` (on a new or an existing
  ledger) makes its `.gitignore` name the clone's flock file `.shoal-lock` and `*.tmp`, keeping
  existing lines and never duplicating one, and commits the change: an untracked lock file makes
  every rebase, and so every pull, refuse.
- **Data root** (`data_root`, never committed), per group under `<data_root>/<id>/`: `contexts/`,
  `roles/<slug>/plan_state.md` (generated start docs for the residual lane),
  `matcher/`, `briefs/`, `telemetry/`, `reports/`, `jobs/`, `board_digest.json` and, in shadow
  mode, `board_digest.semantic.json`.
- **Scratch** in `/tmp/<id>/`: heartbeats, wait proofs, watcher sidecars, timer ticks, wake
  requests, and the UI's cached health conditions (`ui-conditions.json`).
- **Operator UI state** (per host, never committed): saved standalone sessions in
  `~/.config/shoal/ui-standalone.json` (an entry closed in the viewer is marked `dismissed` and stays closed), UI-originated actions in `<data_root>/ui-actions.jsonl`.
- **Matcher key** (optional paid fallback only): `SHOAL_MATCHER_API_KEY`, from the environment
  or a gitignored `shoal/.env`.

**Row labels.** Wherever a role is shown, its label is the slug with the session tag in
parentheses, `<slug> (<slug>-r<N>)`. The slug is the stable identity; the tag says which
generation holds it.

## 3. The ledger

- **Eleven event types:** `offer withdraw claim release done msg state system queue grant capability`. Each is one
  CLI verb and one commit. A role writes only `<slug>.jsonl`; `user.jsonl` belongs to the
  maintainer and `shoal.jsonl` to the tooling. `git pull --rebase` never conflicts because no two
  writers share a file.
- **Permissions are read-time.** Every projection ignores a line its writer was not allowed to
  write, and `ledger-lint` reports it (E1). Only `user` and the system writer may `offer` or
  `withdraw`; a role-written offer is a violation. A `queue` event outside its role's own file,
  or a mode change by anyone but `user` or the system writer (`shoal`), is a violation. So is a
  `capability` event by anyone but `user` or the group's assessor, or by the assessor on its own work.
- **Claims are first-landed-wins.** `claim` checks before and after its push; a loser writes
  `release --kind lost-race`.
- **Declines are data.** `release --kind decline --reason .. --retry <condition>`; the item never
  re-surfaces to that role. A decline also ends a handoff made to that role: the item is free again, and mail tells
  the sender it is nobody's. The maintainer's offer stays open until `withdraw`.
- **One item, one key.** `item_key` drops the owner when the bare repository name stands for that repository: the one of
  that name in the spec's `repos`, else the `default_owner`'s. So `<owner>/<repo>#<n>` and `<repo>#<n>` are one item
  wherever it is claimed, offered or finished. The rule follows the group, through the ledger, not the host: a group whose
  repositories belong to another owner than the host's default had two keys for one item, and two roles held it at once.
- **Handoffs.** `release --kind handoff --to <role> [--prio N]` turns the holder's claim into an
  implicit offer to that role. It is the only way a role gives another role work.
- **Withdrawals never end a claim.** `withdraw` takes back an open or claimed offer; a claim on it
  stays live until its holder releases it, and the holder's watcher wakes it with `WITHDRAWN`, once, if the offer was
  made to it (or to all). What a watcher has told is kept oldest first, the newest 400 ids and any that still counts.
- **Transfers.** `shoal transfer --item X --to <role>` moves an item between roles. An item that is
  only offered moves at once (its offers withdrawn, a new offer to the target). A held item moves
  through its holder: a woken `request` asks it to hand the item off, and a `system` event
  `transfer` (`item from to prio req note`) records it. `View.transfers()` reads each one as
  `pending`, `done` (the handoff to the target landed), `failed` (released another way) or
  `superseded` (a later transfer, or `done`).
- **A `:review` done ends the writer's share only** (`part` in the event; `ledger.done_is_part`): its claim and the offers to
  it end, the item stays open for the others. `--done-part` (`shoal done --part`) does the same for one slice of any verb,
  `--done-close` (`done --close`) ends the item with a review. Every other done ends the item for every role, and only an
  offer from the maintainer opens it again. So a plain done of an item that another role holds or was offered
  (`View.others_on`) is refused and asks for one of the two. Measured 2026-12-28: twice in a day a role's finished review closed an issue
  that another role was to fix, and that role's claim was refused.
- **Completion is verified against GitHub** by reconcile, never taken from `done` events.

## 4. The work loop and wakes

**The queue stream.** A role's latest `queue` event (`active`, `next` of up to `next_max`, `asks`,
`reason`, `status`) is its queue and its status. The maintainer influences it with `offer`
(`--prio`, and `--now` to interrupt a busy role) and `withdraw`. shoal never writes a role's
queue: `shoal queue-order --to <role> --next a,b,c` checks each item (held, offered, or a board item
for a self-filler; never another role's, done, or the active item) and sends a woken `request`
carrying the `order`, which `next` shows first as `QUEUE-ORDER`. The role applies it with its own
`queue --next` and acks; `View.queue_orders()` reads each order as `pending`, `applied` or
`superseded`, and a replaced order leaves the `unacked-work` ladder. Both verbs print one
`REFUSED <item>: <reason>` line per refused item and write nothing when any is refused.

**Two verbs per boundary.**

- `shoal next` reads, in one call: the queue version, open offers, digest candidates when `next`
  is short, the integrity of the active and next items (taken, done elsewhere), unread mail, wait
  status, and whether the role's watcher is alive.
  It marks the unread mail it prints as read, so it leaves none out unsaid (`worker.mail_lines`): the maintainer's
  messages and a request that waits for an ack print in full, the newest five others up to 300 characters, older ones in
  a short line, and past 30 a count says how many are not listed. A request still unanswered at a later boundary stays
  listed (`UNANSWERED REQUEST <id>`) until a linked reply. Measured 2026-12-17: `next` printed the newest five of seven,
  and a lead's order for a free GPU was one of the two marked read unseen.
- `shoal queue` writes one ledger commit: `done`, claims (the active item is claimed if not held),
  passes with a reason class and an optional `suggest=<role>`, asks, the status, and the new
  queue version. Heartbeat, wait proof and telemetry are written locally in the same call.
- Every pop backfills `next` to `next_max` (default 3), from offers by priority and then digest
  candidates, or records why fewer. `next` shows candidates whenever the queue has an open slot: a
  next item with a recorded blocker holds no slot, and a role with no active item has one more.
  Without `--reason`, a short queue's default reason is checked against the candidates (`short
  queue: N eligible candidate(s) not taken` when there are any). A `fill=self` role with blocked next items gets
  `RETURN BLOCKED WORK` when an offer or a workable candidate is listed: blocked items do not hold places while there
  is work to fill them, so it passes each back to the board (`--pass ITEM:blocked`), fills their places (an offer
  first), and takes the first at once when it has no active item. It keeps a blocked item only when nothing listed is
  workable (maintainer, 2026-11-11).
- **Candidates are capacious.** A pass (`release --kind decline`, `queue --pass`) keeps a role off an item only for a
  while (`ledger.DECLINE_LAPSE_H`: `blocked` a day, `out-of-lane` three days, the rest a week), and every pass made
  before the role's latest fill change lapses at once. A role with fewer than `digest.FALLBACK_BELOW` ranked candidates
  gets back, last and weak, the items it passed on as out of lane or blocked, so a fill=self queue stays full: an
  imperfect lane match beats an idle role. With the semantic matcher the same holds: a lane short of fitting work also
  gets the board's other workable items the matcher scored as no fit for it. `digest.candidates` fills its limit with weaker rows after the strong ones
  instead of showing the strong ones alone. Weak rows (no lane fit, or passed on earlier) are listed, never a wake: a
  role's watcher wakes it only for strong digest candidates, and the weak ones wait in `next`'s BOARD list for its next
  boundary (measured 2026-11-20..26: 42 of 65 board wakes named only weak or declined-earlier candidates, and 35 of
  those 42 turns did nothing, 14.3M cost-eq).

**The role's status** is its own declared word: `active`, `waiting` with a substate (`wait` in the read models),
`idle`, `offline` or `parked`, from its last `state` event, else its queue version's `status`. It is the canonical
role state; `session` is the harness's status of the session, and the agents list's `agent` (group and state) is a
reading derived from both. A message you write to a role after its last write that names its asks (`re ask <n> [<id>]
"<opening words>"`, matched by id or words as `ask_answers.resolve` reads it, so a line naming an ask the role has since
replaced answers nothing) or wakes it answers them (`ui_status.reply_answer`; a status row keeps each ask's id in
`ask_ids` beside the asks it cuts short, and the reply hint keeps each line's `refs`): while its next turn takes the
reply up, the role reads `waiting`, `answered`, not `asked` ([`ui.md`](ui.md), Answered). It was called "posture" until 2026-11-11: queue events written before then store the
field as `posture`, and the readers of ledger history take `status`, then `posture`.

**Every turn ends in a sleep status:** `queue --wait <sub> --holder <who> --target <kind:ref>`
with the waiter armed first, `queue --idle`, or `queue --active <item>` and keep working. Idle is
refused while any next item lacks a recorded blocker (`queue --blocked ITEM=<blocker>`, carried
forward while the item stays in `next`; a role blocker shows its holder `BLOCKING`), because an
idle role is woken by nothing else.

**Verified blockers** (`blockers`, `true` or `{hold_ttl_min, peer_ttl_min, hold_page_min}`, defaults
240, 720 and 720 minutes). A recorded blocker is checked, not trusted: each carries metadata in the
queue event (`next_blocked_meta`: `since` it was last recorded, `first` it blocked the item, `n`
re-records), and `shoal/blockers.py` judges it by kind. `<role>:<repo#n>` clears once that item is
done; `upstream:<target>` and `lease:<key>` clear when their provider says the target is no longer
pending (an upstream `gh-pr` target stays pending while the PR is open, whatever its checks say); `ask:`/`user:` holds only while the queue records an ask, and is refused without one;
a bare provider target, `job:<name>`, `gh-run:<owner/repo>:<id>`, `az-build:<id>`, `time:<ISO UTC>` or
`resv:<reservation id>` (kind `run`), is the item's own run (its PR's CI, a gate, a research job or window): not a dependency, so the board reads the
item in progress, and it clears, waking the role once, when its provider says the run ended. `queue` normalizes it and
refuses a malformed one.
`order:<role>[:<why>]` is a rest on purpose until that role asks for the item. A request or an offer from it after the
blocker was recorded clears it (plain mail does not), waking the resting role once; it is refused, or stale, when that role
is parked or not in the shoal, and gets one look a day (`proven_max_min`). The named role's `next` prints `ORDER AWAITED`, so
the rest stays known to the one who can end it. Measured 2026-12-26: a role resting at its lead's word recorded a `hold:`,
which expired after 240 minutes and was paged as parked work; recording it again would have cost a cold turn every 4 h.
`hold:<why>` is unverifiable, so it expires after `hold_ttl_min`, and role and provider blockers
after `peer_ttl_min`. A hold is free text naming nothing shoal or the board can follow (measured 2026-11-19: 80 of
the 118 distinct holds recorded that day described the item's own job, hosted run or gate, and the board read every
one as blocked), so `queue` notes each hold it records and `next` prints `HOLD UNREFERENCED`: name another issue
(`<role>:<repo#n>`, `upstream:gh-issue:..`), the maintainer (`ask`), or the item's own run instead; work the item needs
that has no issue yet is done within the item, or filed as an issue of its own and referenced. A stale (cleared or expired) blocker parks nothing: `next` prints `BLOCKER
STALE`, the idle gate and `parked-work` treat its item as free, `blocker-resolved` wakes the role once if a role or provider blocker cleared (not when the role already has that news:
the blocker is its wait target, or the watcher or `wait-resolved` told it of that target), and recording a blocker that has
already cleared is refused. So is a `<role>:<repo#n>` blocker naming a `fill=assigned` or `fill=none`
role that holds no offer, handoff or claim for the item: nothing could ever end that wait (FM-4). Re-recording a blocker is its re-verification. A hold kept past
`hold_page_min` wakes the role to convert it, then pages the maintainer 240 minutes later if it still stands (`hold-long`). With the feature on, `queue --idle` is also
refused while `next` would offer strong-fit candidates, until each is taken, listed or passed with
a reason class, and a role's watcher wakes it for board candidates when every next item is blocked,
not only when `next` is empty. Measured 2026-09-29: two lanes idled 2.5 and 11.5 hours behind
blockers that were all stale, beside 2 and 8 eligible candidates. With
`continuation`, a role whose status is `active` while its session is proven between turns is
woken to continue after `after_min` (default 5).

**Wakes are work-only.** A role's `ledger-watch` wakes it for: an offer to it or to `*` while it is
idle or waiting on a `time:` target with no job unit of its own running (`ledger_watch.time_wait_idle`: its next
boundary may be hours away; measured 2026-12-08, a role slept 2.5 h on three offers), or a `--now` offer at any time; strong board candidates when it is idle with nothing queued; a lost
claim on, or withdrawal of, its active item; a health wake request. **Msgs are mail**: `next`
prints them, and they wake nobody unless `user` sends one with `--wake`, or a peer role sends a `request` with
`--ack` to a role between turns (idle, or waiting): that one wakes it at once rather than at the health ladder's
10-minute unacked-work wake (`ledger_watch.peer_request_wakes`). A system msg that carries `wake` wakes its role too
(`ledger_watch.system_wakes`): it is how one host wakes a role that lives on another (`health.request_wake_anywhere`: the
idle-GPU watch), since a direct wake works only on the role's own host, and how a role hears that a memory guard stopped
its job (`slice_guard.notify_owner`; a job that is only throttled, or whose cap was raised, is mail). A working role reads it at its boundary, and a Claude
role sees it before that: its watcher writes each unread request that asks for an ack to `/tmp/<id>/nudge-<slug>` at every
tick, and a PostToolUse hook in its launch settings shows it beside the next tool call's output, once, then every 10 minutes
while it is unread (`request_nudge.py`; never in a subagent's call, and one shell test when nothing waits). The hook comes
with a role's next start. The same note shows, once, a job of the role's own that failed 2 to 30 minutes ago
(`ledger_watch.own_job_fail_notes`, with `waittargets`), unless its wait names the job or a `JOB-FAILED` wake told it: that
wake is for a role that sleeps, and nothing is delivered in the middle of a turn (measured 2026-12-25: a job fell over early
in a 17 minute turn, its reservation ended with it, and the GPU stood empty until a peer wrote). A job that a memory guard or
the host's killer stopped leaves no exit code; its unread notice (`GUARD-STOP`, `HOST-OOM`) is shown the same way, once,
unless its wake was delivered (`request_nudge.stops`).
A direct msg from a role the waiter's wait names also wakes it, whatever its kind (`ledger_watch.holder_mail_wakes`):
the `blocked_on` role, and the roles its `holder` text names as whole slugs (`View.wait_holders`, `View.roles_named`),
unless it waits on a run of its own (a job, a reservation, a lease, CI). The blocker speaks for the wait itself (measured
2026-12-10, a handoff mail from the blocking role never woke the waiter, and the seat had to wake it as user; 2026-12-18,
a deciding result sent as info to a role whose research wait named its sender sat an hour unread).
The other direction is work too: recording a `session-blocked` wait on a role files a `request` with `--ack` from the
waiter to that holder, once per blocked target (`worker.blocked_requests`, field `blocked`), so it wakes the holder and
is chased while unacked; it stops being chased once the waiter no longer waits on that target (`View._still_blocked`).
Before, a holder that had the item queued but slept was woken by nothing (`blocking-unscheduled` covers only an item
missing from its queue): measured 2026-12-11, challenge-data waited 22+ minutes on an idle looped-lens-data. A request
between roles is acked by its recipient only: `msg --by user --re <it>` is refused (a role's ack signed `user` was not
counted, and health paged for an answered request).
`msg` refuses a text over 6,000 bytes or 50 lines (`msg_text.py`) and writes nothing, since the ledger is append-only and
pushed: backticks inside double quotes once put a command's 1,138 lines of output into a message. `--text-file <path>` (`-`
for stdin) passes a text that no shell reads, `--long` sends a long one on purpose. The app, the terminal menu and a
handoff's checkpoint request add `--long` by themselves; shoal's own mail does not go through the command.
So a peer's notice that a resource a waiting role needs is free goes as `--kind request --ack`: sent as `info`, it
waited for the role's next boundary (measured 2026-12-02: a role waiting on one reservation slept about 4 h beside a
GPU another had freed, its peer's mail saying so unread). `msg` keeps plain mail plain, and prints a one-line hint
(`ledger_cli._gpu_wait_hint`) when a role's `info` mail goes to a role in a research wait. Health wakes such a role
itself when GPUs free on the pool (`capacity-freed`, §7).
A message hands no item over, whatever it wakes: `ledger_cli._item_mail_note` says so when a role's msg names one. For
plain mail it adds that the target is not woken; for a request with an ack, or a msg to a role whose session-blocked
wait names the sender, it does not (both wake), and it stays silent when that target could claim the item itself.

**User-offline mode.** `offline on` is a `system` event from `user`. `next` then tells every role
never to wait on the maintainer, to record each blocking ask with `queue --ask`, to stack PRs where
work depends on an unmerged one, and to keep working. Roles waiting on the maintainer are woken
once to pivot, and maintainer pages are deferred. `offline off` prints every recorded ask per role,
with a likely-stale hint where the named item is merged, closed or done, wakes each role holding
asks (or waiting on the maintainer) to re-verify, drop or raise them as prompted question sets (at most four questions
per set), and delivers the deferred pages as one summary. Nobody else is woken: a return wake is a cold turn of about
3M cost-eq (25 of them, 74M, 2026-11-20..26, every one to a role holding asks). With `workwake` the others get one msg
to `*` from `shoal` (`worker.RETURN_MAIL`, mail, no wake) to re-verify what they deferred at their next boundary;
without it every msg wakes, so none is sent.

**Autonomous is a level of the same mode** (`offline on --autonomous`): the maintainer looks in now and then, and the
shoal decides what they signed for that state instead of keeping it for them. The event carries `level: autonomous`, and
everything that reads `view.user_offline()` (banner, held pages, `asks`, fallback, the question holds) works as before;
`view.autonomous()` is read in two places. (1) A grant signed `--while autonomous` is live only under it
(`grants.in_force`; `resting` otherwise in `shoal grants`), so it is signed once and serves every absence. Because
authority depends on it, the event is signed with the grant key too: without a signature that verifies (another writer,
no key on the host, the key in an agent, grants off) the level is shown, the command says why, and such grants rest.
(2) The banner, still opening `USER OFFLINE` for whatever looks for that, says to decide what a role's own grants cover,
names the holders of a live grant of kind `proxy` (a role, or a seat as `ext:<label>`) for what they do not, and leaves
`queue --ask` for the rest. The mode itself gives nobody anything: with no grant signed for it, it says so. `on` at the
other level changes it in place: the start (`since`), back time, note and seats stay, nobody is woken, and with
`workwake` one mail to `*` says so (`worker.LEVEL_MAIL`). `offline off` ends either level. Screens say `AUTONOMOUS`
(`mode.autonomous` in `ui status` and the graph; the app's Offline form has the toggle).

**A return is quick** (`worker._offline_toggle`, `offline_return.py`). One command takes several shoals (`--all`, or
`--shoal <id>,<id>`, which is what the app's scoped Offline runs): each is loaded (a clone holding several is pulled
once) and its mode recorded, one shoal that fails being said and never stopping the rest; the clone is pushed once; and
only then is anybody woken. `offline off` hands the wakes and the seats' messages to a detached process and lists the
asks, so the person waits for no session: the listing waits at most `worker.HINT_BUDGET_S` (5 s, over every shoal) for
GitHub. `--wait` runs the wakes in the command, before the listing, and `offline on` always does (what another host
says of an open question a client holds is for the person leaving). The process runs every shoal's wakes, every other
host's and the seats' at once, writes its plan and then its outcome to `/tmp/<id>/offline-job-<event>.json` (log beside
it), and mails the maintainer one ledger msg per shoal with a wake that failed; `shoal offline status` prints the mode
and that log. A process that cannot start leaves the wakes to the command. The exit code is the record's, never a wake's.
A record that could not be pushed asks no other host (it could not read it).

The larger wait was behind the command. A role with a live watcher is woken through its wake-request file, which the
watcher read only at its next tick, every 120 s: over the 14 wakes of two returns (2026-12-05 and 12-06, both hosts) the role was
reached a median of about 100 s after the record, 12 of them past 60 s, while the delivery itself takes 7 to 10 s for a
stop and resume (118 of them), 1 to 2 s for a resume and none for an exec turn. A sleeping watcher now looks at that
file every `WAKE_POLL_S` (2 s, one stat) and takes a tick at once for a return wake (`wait_tick`; condition
`user-offline-off`, every other wake keeps its tick), reading the clone as it is, because whoever wrote the wake had the
record in it first. The ticks had also spread the resumes by chance, so a toggle's stops and resumes on one host (its
watchers', a dead watcher's direct wake, an operator seat's) share `RESUMES_AT_ONCE` (3) flock slots
(`offline_return.resume_slot`, `/tmp/shoal-resume-slots-<uid>/`, or `SHOAL_RESUME_SLOTS`): the most wakes measured
landing within 10 s on one host before this. A wake that waited 60 s for one goes anyway.

**Where a toggle's time went** is in telemetry: `watch_event kind=offline-timing`, per shoal, with `phase=command` (what
the person waited for: `total_s`, and `stages` as `load:..+record:..+push:..+wakes:..+list:..`) and `phase=wakes` (what
went on after it: seconds per role and per `host-<name>`, and `failed`). A watcher's `ledger-wake` carries `wait_s` (from
the wake request to the delivery's start), `slot_s` and `deliver_s`. From there to a question on screen is the role's own
turn, which shoal cannot shorten (23 s to 2 min 20 s on 2026-12-06).

Each shoal's wakes run four at a time (`worker.OFFLINE_WAKES_AT_ONCE`) and each prints how it was delivered (`woke
<role>: <channel>`), the offline banner they carry read once, not per wake. A role on another host is woken by that host, never this one: the toggle asks each such host over its route
(`offline <state> --shoal <id> --wakes-here`, run there after the push) to pull the ledger and wake its own targets,
skipping a role that has written since the toggle, and prints each host's answer (`on <host> (<roles>): ...`). Left
to that host's quorum (`asks-on-return`, after its 3 min grace and its next tick) the return reached two roles 7
min late (2026-11-27); the quorum stays the fallback when a host cannot be reached. A parked role holding asks has no
session to wake: the toggle names it with the `unpark` line that brings it back to raise them. A saved standalone seat
is no role, so neither the wakes nor the return mail reach one. **Operator seats** (saved standalone seats that act
for the maintainer while they are away) are registered with the mode, by the maintainer's choice: `offline on --proxy
<label>[@<host>]` (repeatable; the host defaults to the one running the command), or, without `--proxy`, the host
config's `[offline] operator_seats` (`config.operator_seats`, empty by default). The seats go into the `user-offline`
event as `proxy: [{"label", "host"}]` (`worker.proxy_record`), so every host sees them; the offline banner in `next`
and in every wake names them, with the rule that mail meant for a seat goes `msg --to ext:<label>`, never `--to user`
(`worker.proxy_clause`; `ui status --json` carries them as `mode.offline_proxy`). `offline off` tells each operator
seat once (`worker.seats_to_tell`, `tell_seats`): the union of the seats recorded with the `on` event, this host's
configured ones, and the saved seats on this host that wrote to the shoal as `ext:<label>` since the offline record
(`proxy_seats`, kept for an unregistered seat). A seat on this host gets one message through `handoff_flow.wake_seat`,
only between its turns; a seat on another host is told by that host over its route (`tell_on_host`: `offline off
--shoal <id> --wakes-here --tell-seat <label> --seat-shoals <ids> --at <ts>`, which wakes no role and records nothing,
so it works on a host with no role of the shoal). A return to several shoals collects their seats into one plan and
tells each seat once, beside the wakes, naming every shoal it acted for. Each seat's outcome is printed (`seat <label>[@<host>]:
...`); a seat that cannot be told (not saved there, mid-turn, no route, `--no-sync`) never fails the toggle. Detection
alone missed the return twice: 2026-11-30 (the operator seat learned of a 15:53Z return only from the maintainer), and
2026-12-03, when the seat signed its proxy actions `--by user` (grants, mail), so it never wrote as `ext:<label>`,
and a toggle from another host could not read this host's registry. "Between its
turns" (`handoff_flow.between`, also the handoff's gate) includes a Claude background seat whose worker has exited:
the live listing omits such a job and `--all` lists it with no pid (`health.claude_worker_gone`), and the wake
resumes it. Read as unknown, it refused every wake and handoff to an idled-out seat (2026-12-01). `wake_seat` answers
`woken: <channel>` only when a channel ran: a delivery that deferred (mid-turn, at a question, background work in
flight, which includes a pending session cron a stop would drop) or failed answers `not woken: ...`, so a caller
that marks mail read on a wake retries it instead (2026-12-01: two reports to the overnight seat were marked read
while deferred). The hint's GitHub reads (one per referenced item, cached per process) run eight at a time
(`REF_READS_AT_ONCE`) from before the record is written, and the listing waits at most `HINT_BUDGET_S` (20 s) for
them: an ask whose item was not read by then is listed `(not checked: GitHub was slow)`. Two shoals with 28 asks read
one by one took 33 s of GitHub reads and wake texts, past the Herdr app's 30 s exec limit (measured 2026-11-20), and
3.5 s this way. A headless role (a `codex exec` or `muse exec` turn) has no question
tool, so its brief (`briefs.ask_clause`) has it keep the asks recorded instead: the viewer's Asks view shows each one
with the answer set `shoal asks` would put to the question tool (`worker.ask_options`: grant, defer, delegate review and
deny for a merge), and the maintainer's answers reach the role as mail with a wake, `re ask <n> [<id>] "<opening
words>": <choice>. <note>` a line per answered ask, every ask's answer sent at once from the role's Submit answers
(`model.batchAnswerText`). **An answer names its ask by id and words, not by number** (`shoal/ask_answers.py`): a role
re-raises and reorders its asks, and a number alone named a different ask three minutes later (measured 2026-11-25:
both of a role's merge asks were replaced at the same numbers after an answer). `<id>` is `ask_id`, the first six hex
digits of the SHA-1 of the ask's text with whitespace collapsed; the CLI sends each ask's id with the Asks view
(`ids`), and the dialog quotes the opening words the way `ask_lead` cuts them (at most eight words, sixty characters,
double quotes made single; `model.askLead` mirrors it). Under a maintainer's message `next` prints, for each `re ask`
line, which of the role's current asks it answers (`ask_answers.next_lines`): by id; by its quote when it carries no id;
by number only for a line with neither (typed by hand, or an older dialog), which it says; a quote that opens an ask
whose text has changed (`reworded`, a new head SHA say) is pointed at but not counted answered; a quote that opens
several asks is ambiguous; and a line that names no open ask is NOT one of its open asks, so the role tells the
maintainer instead of applying it to another ask. `queue --answered` takes an ask's id, which a removal before it does
not shift as it does a number, and `shoal asks --question-json` carries each question's `id` too. The protocol has a
role remove an answered ask in the same `queue` write that records its next wait or active item (one event: a write
between the answer and the removal shows the answered ask as a need again), run unpiped, since an `--answered` number
out of range is an `ERROR` that writes nothing (2026-11-26: `--answered 2` of one ask, piped through grep, left the
ask in the next write for 11 s). An ask the maintainer holds to a later time is `queue --hold-ask <n> --hold-until
<ISO>` (`asks_held` on the queue event, at most `worker.HOLD_MAX_DAYS` out): it is not an open ask, so it is no need, no
return or unraised-ask wake and no user wait, while an item blocked on it stays blocked (`blockers.check`). Once its
time passes `View.current_queue` puts it back among the open asks with no write by the role, so `asks-unraised` wakes
the role to raise it (measured 2026-11-28: an ask held until the evening sat in Needs you all day, since a role could
only keep it open or drop it). An ask the maintainer defers with no time ("I'll review drafts 2 and 3 and tell you") is
`--hold-until maintainer` (`ask_answers.HOLD_MAINTAINER`, `until: maintainer` on the held entry): `View.current_queue`
never opens it, so it is never Needs you and never raised by `asks-unraised` or `asks-on-return`; the maintainer comes
back to it, by an answer that names it (`next` maps a `re ask` line whose id or opening words match a held ask to it,
`ask_answers.next_lines`) and the role's `queue --answered <id|hK>`, or by asking for it, when the role opens it again
with `queue --reopen-ask <hK|id>` and raises it with the question tool. `--answered`, `--drop-ask` and `--hold-ask` take a
held ask by `h<k>`, id or text (an open ask keeps its number), so a deferred ask can be given a time later. `offline off`
lists each one deferred over `worker.HOLD_REMIND_H` (24 h) before as a plain reminder in its return summary
(`worker.deferred_reminders`), never a need. Measured 2026-12-02: a role recorded such a deferral as an open ask and did
not raise it, then sat in Needs you behind a remote-ci wait with no question on screen, and `asks-unraised` would have
re-asked what the maintainer said they would come back to. Held asks are listed, with `held (deferred by the
maintainer)` or `held until <time>`, in `next` (`[h<k> <id>]`), the role view (`shoal show --slug`, full text), the
status table (`shoal show` and `ui status`, first lines under the table), the role card (`held ask h<k>`), the Asks
view's text and `held` list, and a card message when the role has no open ask; an item blocked on a held ask reads
`held`/`ask held` in the agents list, not Needs you. And a role in Needs you for its open asks always shows what to
answer: the `asked` row's detail is every open ask by its first line (`ui_status.asks_text`), and `shoal show` lists
them (`ledger.ask_lines`). A harness that still reports a running turn more than ten minutes after the role's last
write put it to sleep (a waiting or idle status) is not taken as one (`ui_status.sess_slept`, the row's `session_stale`):
its open asks and user waits reach Needs you, and its card shows no turn mode (2026-12-12: an OpenCode role sat 14.5 h
in a user-auth wait with an open ask under `status:busy`, and answered the return wake within 76 s). A wake its watcher delivered, or a restart, after that write did start a turn,
so the role reads as working until it writes again (`ui_status.turn_called`). An OpenCode
session at its own question tool is read as one (`ui_status.opencode_question`, `opencode_store.open_question`: the
newest assistant message's `question` call has not returned, read only while the server says busy): the tool holds the
turn open, so the row has `blocked-on-question` and reads Needs you at once, not working behind its asks
(2026-12-13: a role recorded a merge ask, raised it there and read working for the 6.5 min until it was answered). An
open ask puts a role in Needs you whatever asks it also holds. `next` lists held
asks with their times. `next` prints every
unread message of the maintainer's beside the newest five (it marks them all read). A
prompting role is answered this way as well (`next` says which ask each line answers: `ask_answers.next_lines`), and the answer reaches it through an
open question (Wakes held for a person at the session, below). Each
ask's note box is made when the Asks view arrives (`makeNoteInputs`), never while it draws: the app refuses an
`InputState` made during render, which broke the dialog on its first ask. The
restart brief's GRANTS NEEDED block says the same to a headless role: record the grants as one ask, not one question. Nor does a headless turn run a waiter: a background command ends with its exec process, so its JOBS clause (`briefs.h4_disciplines`) records a `job:` wait and ends the turn for the watcher to wake it on the verdict, where a Claude role follows its job with an in-session `job wait` (a Codex role's in-turn waiters each ended `exit -1`). An opencode role gets the headless form too: it has no background commands, and its brief used to offer it that waiter, which in the foreground held a role's turn for 8.8 h (2026-12-12). Every role's JOBS clause sends a CPU-only suite to the pool (`--cpu-light --place auto --repo`): on 2026-11-18 local `cpu-light` lease waits ran a median 66 min on the host where most suites were started, against 13 on the other.

**Signed standing grants** (`features.grants`). A `grant` event from `user` carries an ssh
signature (`ssh-keygen -Y sign -n shoal-grant`, maintainer's key) over its canonical form;
readers verify against the host's `allowed_signers` and ignore anything unverified
(`ledger-lint` E4). Grants are keyed by role (or `"*"` for the shoal), never by session, so they
survive restarts and ecosystem changes; briefs and `next` print the verified set, and a
grants-needed item marked `[grant: <kind-or-id>]` is dropped from the restart ask when a live
grant matches. Revocation is a signed event naming the grant; expiry needs none. A grant may name a saved seat
(`--role ext:<label>`), and one signed `--while autonomous` holds only in that mode (above).

**Freeze mode.** `freeze on|off` is the same kind of `system` event, for a restart or maintenance
window. While it is on, `next` prints `FREEZE ACTIVE` (checkpoint, persist the plan_state, push,
sleep), `job run` refuses to start a unit, idle is allowed with a full queue, and `parked-work` is
suppressed. For 24 hours after `off`, `next` prints `FREEZE LIFTED`. Both edges wake every role. A
freeze is a mode rather than mail because a freeze message has no end: measured 2026-09-27, two
lanes kept honoring one for a day after the window closed, idle on full queues.

**Host maintenance windows** (`shoal/maintenance.py`). A freeze stops a whole shoal; a planned reboot, reset or hang
test touches one host, and it cannot be guarded by a lease or a pool reservation, because each one is a held lock that
dies with the boot it protects. Measured 2026-11-07: a watchdog test's GPU hold ended at its first reboot, every lane
pre-check then passed (lease, pool, CI agent, gates, freeze), and a two-card job started 13 s before the planned reset.
`shoal maintenance on --server S --until <ISO|+90m> --note <why> [--wake]` writes two records:

- **a marker on the host itself** (`<data root>/_pool/maintenance.json`), which its reboots do not end. There, `pool
  reserve` refuses, the pool probe carries it so `pool status` and placement read the host as ineligible, and `job run`
  started on that host refuses;
- **a `maintenance:<server>` mode event, by `user`, in every shoal ledger of the clone it runs from.** `next` prints
  `HOST MAINTENANCE` on every host, `job run --on/--place` naming the host refuses, and health holds that host's
  `host-silent` page.

A window ends at `maintenance off` or at `--until`, whichever comes first, so a forgotten `off` does not hold a host for
good. A remote host's marker is set through its route, and the command refuses when that host cannot be reached. What a
window does not stop: work already running, and anything that does not go through shoal (the CI agent's own jobs, a raw
lease): a test still holds the host's leases, and takes them again after each reboot.

**Priority windows** (`shoal/priority.py`). For a while the pool's GPUs and heavy CPU/memory belong to one role's program
(Looped Lens phase 1, 2026-12-02 to 12-05). Measured 2026-12-02: a role outside that program took speediedl's 4090
through the lease helper while looped-lens's own request for the card waited behind it, and another queued a 16 GB CPU
suite on the host where a 57-75 GB training job ran; broadcast rules alone stop neither. `shoal priority on --owner
<shoal>/<slug> --allow a,b --until <ISO|+2h> --note <why> [--cap-gib 4]` writes a marker on every pool host
(`<data root>/_pool/priority.json`, set on the others through their routes) and a `priority` system event in every shoal
ledger of the clone. While it is on, a role that is neither the owner nor allowed, and holds no approval for it:

- `job run` refuses a job that wants a GPU (`--needs gpu..`, or a command that leases one with `--gpus`, `--lease gpu` or a
  bare lease-helper call) or cpu-heavy work (`--cpu-heavy`, `--lease cpu-heavy`), and runs its other jobs under MemoryMax
  = the cap (4 GiB by default, unless asked for less);
- `pool reserve` refuses it;
- **the lease helper refuses it**: `on` installs `shoal priority gate` as the helper's gate
  (`$XDG_CONFIG_HOME/gpu_lease/gate`; the helper calls it for gpu and cpu-heavy requests and refuses only on its exit 77),
  so a direct call from a role's own shell is held to the same rule. The gate identifies the caller from its process
  ancestry: a job unit's name, a watcher scope (`shoal-watch-<slug>-<pid>.scope`, so a Codex or Muse turn), a research
  hold's or placed job's `GPU_LEASE_PROJECT`, or a role's Claude session id. It refuses only a caller it places as such a
  role; anyone else (CI, which runs as its own user with its own home, a person, a standalone seat) passes, and so does
  every caller when the gate fails or times out (the helper's 15 s). Each decision about a role is logged to
  `<data root>/_pool/priority-gate.jsonl`;
- `next` prints the window's rules to every role, and what it may do.

The owner approves with `shoal priority approve --to <slug> --what gpu,cpu-heavy --until <when> --note <why>
[--host H[,H]]` (the command reads who runs it from the process, as the gate does: only the owner or the maintainer
approves), and `revoke` takes one back. An approval with `--host` covers only those pool hosts (measured 2026-12-02: the
owner approved a role's run on one host's 4090 and declined the same role's 64G CPU run on the other, beside its
training); one without covers every host. The gate judges the host it runs on, `job run` the host the job runs on (`--on`,
a pinned `--place`; any approved host for `--place auto`, where the gate on the chosen host decides the rest), and `pool
reserve` its `--host`. A window ends at `priority off` or at `--until`. What it does not stop: work already running, and a
role of the program using GPUs for other work (that stays a rule by mail).

**Wait discipline** (`waitdiscipline`), enforced by `queue --wait` and `transition`:

- a `user-auth`, `user-design` or `user-feedback` wait is refused unless the queue records the ask;
- a `session-blocked` wait is refused without `--blocked-on <role>[:<repo#n>]` naming another
  role, and the blocker sees `BLOCKING` in its `next`. A wait on something outside the shoal is
  `upstream`, which needs a checkable target (`gh-issue:` or `gh-pr:`) and gets no periodic
  validity wakes: the quorum wakes the role when the target resolves;
- every wait target is normalized (`repo#n` or `repo:n` becomes `owner/repo#n`) and checked when
  written: a malformed target is refused, because nothing could ever check it, and so is one that
  is already resolved. `next` flags a target that has since resolved or cannot be checked, and
  notes when next items are parked behind a wait that covers only the active item;
- a `transition` that re-declares the current wait without `--target` keeps its target;
- with `waittargets`, a `local-ci`, `remote-ci` or `research-proto` wait needs a checkable target, and the role's
  `ledger-watch` wakes it when a `job:`, `lease:`, `time:` or `resv:` target resolves (a `research-window` wait's too). The wake
  comes on the second tick that sees the target resolved, so a session's own waiter acts first. Other targets are left to
  health's `wait-resolved`, 15 minutes later. Measured 2026-10-01: a
  detached job waiter reached no session, and the role slept for an hour past its job's end;
- `queue` refuses a finished item in `next` (`done` by any role), and `next` names it `GONE`;
- rescans are capped per substate (maintainer and peer waits 240 minutes, CI 180, research 240, `upstream` 720,
  `queue-empty` 360; overridable with `rescan_cap_min` in the spec);
- a passed rescan wakes the model only when shoal cannot prove the wait itself (`state.wait_proven`, used by
  health's `wait-expired`, `heartbeat` and the `next` line). A wait on a target is proven while its provider answers
  pending; a user wait while its ask is open in the latest queue and the maintainer has not written to the role
  since (the answer, or the return from offline, wakes it). Unknown is never proven, a job that went silent
  (`job run --stall-min`) proves nothing until it writes again, since its unit stays active while it hangs
  (`jobs.stalled_since`; the scanner notes a `resumed` record, which is no alert), the wake and `next` say why the wait
  is unproven, and nothing is proven past
  `proven_max_min` (default 1440) since the wait was written, so a sound wait still gets one look a day. `next` says
  `RESCAN PASSED ..., proven by shoal` instead of `RESCAN EXPIRED`. Recorded blockers follow the same rule
  (`blockers.check`): another role's open, takeable item and an upstream or lease target its provider answers
  pending stay live up to `proven_max_min`, rather than expiring after `peer_ttl_min`; a `hold:` still expires on
  its own age. Measured 2026-11-10: 178 rescans passed in 21 days, 87 on CI or research waits with a pending target
  and 77 on user waits with the ask open, each a model turn that wrote the same wait again;
- the converse: a wait before its rescan reads covered, but `shoal status` shows `wait=ended` when its target is a
  local `job:` or `lease:` that has finished (`state.wait_ended`, the same provider lookup, no network kinds), since
  a role that could not be woken (an attached client held it) otherwise read covered by a job that had exited an
  hour before (2026-11-14; health had paged it, the listing had not);
- held claims in neither the active nor the next list are flagged `HELD-UNSCHEDULED`.

## 5. Work selection

**Board:** the shared, priority-ordered list of work that one or more shoals draw from. It has its own short name, its own
life, and no owner among the shoals. A spec names its boards in `sources`.

*Today a board is a GitHub project or a label (`github-project:<owner>/<number>`, `github-label:<owner>/<repo>:<label>`).
The plan is to support any work list that meets a defined protocol later: an ordered read of its items with their state,
and a way to tell that it is closed. `shoal/sources.py` is the one place that reads or closes a board.*

- **A closed board offers nothing.** Each read asks the project whether it is closed. If so its items are never
  candidates, and `digest`, `next` and `fill` print `BOARD CLOSED <board>`.
- **Claims are per shoal.** They live in each shoal's ledger, so two live shoals on one board could take the same item.
  `doctor` and `status` warn when two share one and neither reads it through a filter (`:<owner>/<repo>`). Until claims are
  shared, give the second shoal a filter or its own label.
- **Retiring a shoal leaves its boards open**, unless the operator's plan says to close one (section 10).

**The board digest** (`digest`) is the only board read: a timer every 10 minutes plus
`digest --refresh` on demand, writing one file per group. For each open item it holds position,
repository, labels, a body excerpt, open blockers, parent and linked PRs, and per role a score
with its reasons and a rank that lets board order break ties. A pass with `suggest=<role>` lifts
the item for that role; a role never sees an item it passed on; items every self-filling role
passed are listed once as unowned. Watchers and `next` read the digest, never GitHub.
Both board reads (the digest's and `fill`'s) page through `sources.project_pages`: GitHub refuses some pages outright
("Something went wrong while executing your query") at a size it serves smaller, so a refused page is asked again at
half the size, down to one item, and the rest of the read keeps that size. Measured 2026-11-25: one board's 50-item
sixth page failed on every read for three days, so that group's digest never refreshed, while 40 items passed.

**Umbrellas** (`shoal/umbrella.py`). A claim protects one item id, so working a row (a sub-issue) under an
umbrella held as the active item never checked who held the row: two lanes built the same row for two hours
(measured 2026-11-12). The digest also keeps each issue's open rows (`rows`) and the open pull requests that close it
(`prs`, with their branches). `next` prints `UMBRELLA <item>` with every row and its holder for an active or next
umbrella (an umbrella licenses no work on its rows: claim the row first), `UNDER UMBRELLA` for a row its lane holds
under another lane's active umbrella, and `PR OPEN` for an open PR that already closes a queued item. A `queue` claim of
a row under another lane's active umbrella mails that lane. `shoal claimed --shoal <id> <item> [--slug <you>]` prints
the holder, any open offer, the umbrella and whose active item it is, the rows, and the open PRs, and exits 3 when
another lane holds the item or it is done; the protocol skill runs it before a lane's first push or PR for an issue.

**Working context.** Each role's spec `context` holds a `brief` (two to four sentences, the input
to the semantic matcher), optional `affinity` weights, and `never`, the only hard exclusion.
Contexts are edited as files in `<data_root>/<id>/contexts/<slug>.json` and loaded with
`context load` or `context set`.

**The semantic matcher** (`matcher`) scores every open item 0 to 3 against each lane's brief and
classes it `workable`, `needs-maintainer`, `blocked` or `parked`. Results are cached per item
content and lane brief, so a quiet board costs no model call. Model routes are tried cheapest first:
free models through `opencode run`, then the configured subscription fallbacks (`go_fallbacks`),
then an OpenAI-compatible paid fallback (`paid_fallback`, keyed by `SHOAL_MATCHER_API_KEY`). While a
paid route is active the free tier is re-probed every `free_recheck_min`; a switch is warned,
recorded as a ledger `system` event and paged at most once a day. With `live: false` the semantic
ranking is written beside the live digest and `digest --compare` measures it against the ledger's
own history; `upgrade --enable matcher.live` switches without a restart. `private_repos:
"withhold"` keeps private-repository items out of model calls.

**Keyword ranking, the fallback.** While the matcher is off, or in shadow mode, the live digest
ranks by the role's optional affinity weights (repos, labels, keywords, path prefixes), with board
order breaking ties. A role with no weights ranks by board order alone, and `next` says so
(`CONTEXT NONE`). With the matcher live, affinity weights are not used. Two terms apply to every
role: an item of its repository's **release in progress** (the lowest version among the milestones
of the repository's open items: `v2.15.0` before `v2.17.0`; a milestone that names no version is no
release) gains 3, and an **umbrella** (an issue with sub-issues, open or closed) loses 2, since
claiming it licenses none of its rows and its remaining work is named elsewhere. `next` prints `RELEASE <repo> <milestone>` with each of its items and who has it (claimed,
offered, handed, or free), so a lane sees why no release item is free and can ask for one.

**Sources.** A spec's `sources` are boards (`github-project`, read in board order) and labels
(`github-label`: the open issues carrying a label, such as a lane label, in the listed
repositories). Issues a label brings that are on no board follow the board items, marked
`unboarded` in their BOARD line and listed under the digest's `unboarded`, so a lane's work missing
from its board is still offered (measured 2026-11-17: ten `lane: fts-it-refactor` issues off
project 3 while two of its lanes idled) and the maintainer sees what to add. `shoal spec sources
--spec <spec> --add github-label:OWNER/REPO[|OWNER/REPO]:LABEL` changes a live shoal's sources;
`next`, `fill` and the idle check read them at the digest's next refresh.

**Effective priority** (with the matcher) is the order the digest ranks by: an item that blocks an
active role's work is lifted above it, an item named by a peer's `--blocked-on` wait goes to the
top, and an item with an open blocker sinks below every workable item.

**The residual lane** is an optional `fill=self` role with `aux: true` and no brief. It takes free
workable items that no active lane fits strongly (fit 2 or more), unblockers first, and `next`
names the lanes it stays out of.

**Fill modes.** `fill=self` roles pop the board when their queue is empty; `fill=assigned` roles
work only offers to them or to `*`; `fill=none` roles never claim.

### Capability record (`shoal capability`)

A group hands differently capable models different work. The record says which task kinds each model has
shown it does reliably, so the work given to a model can match what it has proven. It is kept on the
model and its effort, never on the role: a role moves between harnesses and models, and the evidence stays
with the model, where any later group that places it can read it. Design and alternatives:
[`decisions.md`](decisions.md#capability-is-recorded-per-model-by-the-groups-assessor).

- **One check, one event.** `shoal capability record --shoal <id> --by <assessor> --model <m> [--effort <e>]
  --task <kind> --result clean|fault [--deciding] [--subject <role>] [--since <UTC> [--until <UTC>]]
  [--evidence <ref>] --note "<what>"` appends a
  `capability` event (`model effort task result deciding subject evidence note`, plus optional `cost`) to the group's
  own ledger. `--model` may be left out when `--subject` names a role whose model the spec records; its effort comes
  with it. With `--since` (and optional `--until`, default now) and `--subject`, `shoal` reads that role's local
  sessions through the same spend readers (`spend_usage.role_usage`) across every provider (Claude, Codex, Muse,
  OpenCode, Google) and attaches `cost` (`new`, `cached`, `output`, `calls`, `minutes`, `since`, `until`, `account`,
  plus optional `w1h` and `w5m` for Claude cache writes). When `--subject` lives on another host, `record` runs
  `shoal capability cost --shoal <id> --subject <role> --since <UTC> --until <UTC> --json` there through
  `pool_reserve._remote` (same route config, quoting and `subscription_usage.PEER_TIMEOUT_S` timeout as other peer
  reads), returning `role_usage` plus `account`. When the window has no measured call, the host has no route, times
  out, or runs an older version without `cost`, the event is recorded without `cost` and the command says why. Without
  `--since`, the event is unchanged; old ledger readers ignore the extra field. `--dry-run` prints the record, cost note
  and state it would leave.
- **Who writes.** Only `user` or the group's assessor (`features.capabilities.assessor`, a role slug, or a list
  of them so that a former assessor's records still count), and never on its own work (`--subject` equal to
  `--by`). Inside a role's session, only the assessor's session may record. The verb refuses the rest, and
  every reader applies the same rule to the lines that land (`capability.refusal`): a refused line is ignored
  and `ledger-lint` lists it (E1). With no assessor named, only `user` records.
- **Kinds.** `features.capabilities.kinds` is the group's short list of task kinds; when it is set, `record`
  refuses a kind not on it. Read-time does not check kinds, so shortening the list keeps old records.
- **The state rule**, per (model, effort, task kind), over its records oldest first (`capability.state_of`):

  | state | when | results read by a stronger model |
  | --- | --- | --- |
  | `unproven` | no records, or fewer than K clean in a row and no fault since the kind was last widened | every one |
  | `second-read` | a fault since the kind was last widened, none of them on a deciding result | every one |
  | `narrowed` | a fault on a deciding result (`--deciding`) since the kind was last widened | every one; not handed to this model (next step) |
  | `sampled` | the latest K results clean in a row | one in M |

  K is `features.capabilities.widen_after` (default 5) and M is `features.capabilities.sample_every` (default 4).
  Reaching K clean in a row is what widens a kind; a fault after that starts again from `second-read` or
  `narrowed`. A plain fault after a deciding one never loosens `narrowed`.
- **Shared by reading.** `shoal capability show [--model <m>] [--task <kind>] [--json]` reads the `capability`
  events of every group under `shoals/` in the ledger clone, each group's lines checked against that group's
  own spec, and prints one row per model, effort and task kind: samples, clean, faults, the current clean
  streak, the last fault (time and note) and the state. `capability.key_of` drops an `effort` that the model id
  already ends in (for example, `gemini-helium-high` with `effort=high`), so records written with and without
  `--effort` share one row in both `show` and `value`; models whose id does not end in the effort are unchanged.
  Without `--shoal` it applies the defaults; `--shoal
  <id>` shows only that group's records under its K and M, and `--all-groups` with it applies that group's
  K and M to every group's records (the view the group would act on).
- **Cost and value.** `shoal capability value [--task <kind>] [--model <m>] [--json]` groups the honoured events by
  task kind and `model@effort`, reporting result count, clean count, clean share, median `new`, `cached` and `output`
  tokens, median minutes, and median cost in one unit across providers (`context_cost.weighted_cost`). When the host
  config supplies `[accounts.week_units]` and `[accounts.usd_month]` for the recorded account, it also prints the
  share of that plan's week and the dollar equivalent (`usd_month / 4.345`). Fewer than five results with a cost
  print the count and the observed median values marked `too few for a rate`, never a rate. Deterministic, no model
  call.
- **Designed, not built.** Enforcement at hand-out: `offer --task <kind>` prints the receiving role's model
  state for the kind and refuses a `narrowed` kind without `--override`; `next` tells the receiving role
  whether its result will be read and by whom (every result, or one in M). The assessor's brief would name
  the duty to record. These wait for the maintainer's review of the record itself.

### User-level capability board (`capability/models.json`)

Beside the per-group `capability` ledger events above, `shoal/capability_board.py` maintains an optional, lighter,
user-level store shared by every host at the top of the ledger repository (never under `shoals/<id>/`):
`capability/models.json` holds both its settings and its rolling per-provider ratings. It is off by default;
`shoal capability enable --raters <model@effort>[,...] [--per-provider 3] [--window 10] [--max-age-days 30]` turns it
on, `shoal capability disable` turns it off while keeping stored data, and `shoal capability status` prints the
settings and counts.

- **Who writes.** Any role in any group whose current `(model, effort)` in its spec is listed in `raters`, plus `user`
  and an operator seat (`--by ext:<label>`). A role never rates its own work. Inside a role's session, a non-rater
  cannot spoof `--by user`. Writes go through `shoal capability rate --shoal <id> --subject <role> --task <kind>
  --result clean|fault [--note "<short>"] [--by <who>]`, never raw git. The subject's model, effort and provider come
  from the subject role's spec. Task kinds are free short words (`build`, `review`, `capture`, `census`,
  `research-read`, ...); suggested, not enforced. Keys reuse `capability.key_of` semantics (dropping an effort suffix
  already present in the model id).
- **Concurrency.** Every write takes the ledger clone's lock, pulls, applies the edit onto the fresh JSON, commits
  that single file, pushes, and retries on push rejection by rolling back only its own commit before pulling and
  re-applying (same pattern as `persist_spec` in `shoal/cli.py`).
- **Pruning.** On every `rate` (and when rendering `board`), each `(model@effort, kind)` keeps only the last `window`
  results (default 10), any `model@effort` with no result within `max_age_days` (default 30) is dropped, and each
  provider keeps only its `per_provider` (default 3) most recently rated `model@effort` entries.
- **Reading.** `shoal capability board [--json]` prints one compact table per provider, newest first: `model@effort`,
  `clean/n` per kind, and the date of the last result.
- **Shoal performance (`capability/shoal.json`).** The second top-level file holds two bounded lists:
  1. `shoal report messaging [--shoal <id>|--all] [--hours 72] [--json] [--save]`, computed from the ledger only:
     peer request (`msg` with `kind=request`) latency to the first linked answer (`--re`) or addressee's next write
     as p50/p90 per harness pair (`claude`, `codex`, `opencode`, `google`, `muse`), requests unanswered after 3 h,
     and hours each role spent waiting on another role (with the share where the holder was neither active nor
     waiting on a run of its own). `--save` keeps the last 14 dated summaries.
  2. `shoal capability note --area <word> --result good|fault --note "<short>" [--by <who>] [--shoal <id>]`, for a
     rater role, `user`, or an operator seat (`ext:<label>`), recording free observations about shoal itself (keeps
     the last 50).
- **Visibility.** When enabled, the brief of a role whose current `(model, effort)` is a rater gets one short line
  naming `shoal capability rate` and `shoal capability note` (`capability_board.brief_line`); other roles get
  nothing. The daily spend check note mailed to the operator seat (`health.spend_check`) appends the board (if
  enabled) and a three-line messaging summary, and saves the messaging summary to `capability/shoal.json`.

## 6. Watchers and where work runs

| type | runs as | wakes | detected dead by |
| --- | --- | --- | --- |
| `ledger-watch` | setsid-detached, then in a scope of its own (`shoal-watch-<slug>-<pid>.scope`, §7 Claude daemon) (Claude: `--wake direct`; opencode: `--wake send:<own id>`; muse/codex: `--wake exec:<own id>`), or an in-session background command (Claude under `direct_wake: dead`: `--wake exit`) | its own session, for work only | sidecar pid; health `watcher-dead`; a hold for an attached client, health `wakes-held` (§7) |
| wait waiter (CI, lease, job) | an in-session background command, head-pinned, with verdict lines | its own session | a missing verdict; health `wait-resolved`, `wait-validity` |
| job unit and `job wait` | a `systemd-run --user` transient unit in `shoal-jobs.slice`, with a `MemoryHigh` cap and a `MemoryMax` ceiling | its own session, through the waiter | `JOB-VERDICT` line (`result=oom-kill` when a memory ceiling killed it, `result=guard-stop` when the jobs-slice memory guard stopped it); unit state; on another host, `HOST-REBOOTED` when its boot id changed under the job |
| `health-a`, `health-b` | systemd user timers | roles (through adapters), the maintainer | each checks the other's tick |
| lanes, pipeline, digest, reconcile, weekly report | systemd user timers | the health adapters (sensor fires) | `/tmp/<id>/tick-<job>` older than three intervals |

Every watcher wakes only its owner (or routes through the health adapters), logs a verdict line on
every designed exit, and names every terminal state in its predicate: a cancelled run is tolerated
only when superseded, and an empty query is an error, never green.

**Placement.** Anything whose loss costs work runs as a job unit (`job run ... -- <cmd>`) followed
by a `job wait` background waiter, because a harness may reap background commands and a job unit
survives that. With `--on user@host` (or a `[hosts.<server>]` name, whose route's ssh options then apply) the same unit runs on another host over ssh (the unit, log and rc
file under `~/shoal-jobs` there; the local meta records the host and `wait`, `status` and `stop` follow it
over ssh; the remote cwd, checkout, venv and any lease wrapping are the caller's to have in place: this
moves compute, not state), which is how a serialized local resource (`cpu-heavy`, the one big GPU) is
relieved by an idle second host without moving any role. `~/shoal-jobs` is the one location such a unit's
log, rc, result and grant files live on its host, for `--on` and `--place` alike (`jobs.remote_paths`), and
a reader on that host checks it too (`jobs.host_paths`): a role on the job's host whose launcher placed
the job from another host has no meta locally, so its `job wait` and its `job:` wait target read
whichever of the shoal's data dir and `~/shoal-jobs` holds the newer run. Reading only the data dir read a
clean finish as a kill (measured 2026-12-01: a research chain that ended rc=0 read `UNIT-GONE-NO-STATUS`
with `(no log)` and exit 1, and `next` called its wait target unverifiable for want of an rc file).

**Job memory ceilings.** Every job unit, local, `--on` or placed, has a `MemoryMax` (default 16G) and runs in the
user slice `shoal-jobs.slice`, whose `MemoryHigh` (18G) throttles and `MemoryMax` (20G) OOM-kills inside the slice, so
all lane jobs on a host together stay well below its RAM (measured 2026-11-19: lane jobs held 25 to 32 GiB beside a
21 to 27 GiB container build on a 62.6 GiB host with no ceiling anywhere, and the kernel livelocked for about 22
minutes). The per-job value is `job run --memory-max`, else `[jobs] memory_max` in the host config, else
`features.placement.job_memory_max`; the slice's are `[jobs] slice_memory_high` / `slice_memory_max`, else
`features.placement.jobs_slice_memory_high` / `jobs_slice_memory_max`. Values are systemd sizes (`16G`, `512M`,
`25%`; a bare number is GiB); 0 or empty turns that ceiling off, and with both slice values off a job runs outside the
slice. The slice unit file is written under the user's systemd config dir on whichever host runs the job. A local job
writes it when it is missing, or when it carries shoal's marker line and its limits changed, followed by one
`daemon-reload` and a `set-property --runtime` of the same limits: a reload alone left a running slice's cgroup at its
old limits (2026-12-11, `jobs.slice_live_props`). An `--on` or remote placed job (the same ssh call) only creates a
missing file: an existing slice there belongs to that host's own config, never the launcher's (measured 2026-12-12: a
placement from a host with a 32G/38G slice rewrote its peer's 80G/96G slice, and the peer's jobs thrashed in it). Such a
job is also fitted to the slice it runs in: its caps and the `--memory-gib` check read the target's live slice limits
(`jobs.adopt_target_slice`, one ssh read per launch), and its meta's `slice.source` says `live on <host>`; when that
slice is not running or unlimited, the launcher's limits stand. The `(jobs slice: ...)` note of an `--on` job waits for that
read and names the caps it runs under, not the launcher's (`fit_in_slice(say=False)`). A file without the marker is the operator's
and is left alone (`SHOAL_SYSTEMD_USER_DIR` redirects it, without a reload or a live change, for the selftests). An `ExecStopPost` records the unit's
`$SERVICE_RESULT` in `<unit>.result` beside its rc file, because a collected transient unit forgets its result and the
OOM stop kills the exit-code wrapper too: `job wait` then prints `JOB-VERDICT <unit> result=oom-kill exit=<rc|->`
with the ceilings the job ran under and what to change, instead of `UNIT-GONE-NO-STATUS`. The job meta records the
effective `memory_max` and `slice`. The hook's variables (`$SERVICE_RESULT $EXIT_CODE $EXIT_STATUS`), like the
exit-code wrapper's `$@`, `$?` and `$rc`, carry a single `$` inside a word, which systemd passes to `/bin/sh` as it is;
none is written `$$`. systemd 255 writes a transient unit's file with every `$` doubled, and a `daemon-reload` while
the unit runs reloads its commands from that file, so a `$$` reached `/bin/sh` as `$$`, its own pid (measured
2026-12-02: result files on a pool host read `<pid>SERVICE_RESULT <pid>EXIT_CODE <pid>EXIT_STATUS`, each from a job a
reload overlapped; the ssh quoting of `--on` and placed launches was sound). Every launch path (local, `--on`,
`--place` here or on another host) builds the hook with `jobs.result_hook`, and `tests/test_job_result_hook.py` runs
each path's exact systemd-run argv through a model of systemd's expansion, with and without that reload. A reader
(`job wait`, a reservation's `--until job:`) takes a malformed result line as a unit that ended with no exit code
(`jobs.unit_result`).

**A job fits inside the slice.** A job's own ceilings above the slice's buy it nothing and starve its neighbours
(measured 2026-12-11: a slice at `MemoryHigh=32G` / `MemoryMax=38G` held a job at `MemoryHigh=34G` / `MemoryMax=36G`,
and the slice sat in reclaim storms). `job run` (local, `--on` and placed alike, before the launch) therefore caps the
job's `MemoryHigh` at the slice's `MemoryHigh` and its `MemoryMax` at the slice's `MemoryMax` less a reserve
(`[jobs] slice_reserve`, else `features.placement.jobs_slice_reserve`, default 4G; the whole slice `MemoryMax` when
the reserve would leave nothing), so no single job can take the whole slice; a job with no ceiling of its own takes
the cap, and a slice limit that is off caps nothing (`jobs.slice_caps`). A cap prints one line on stderr,
`(jobs slice: MemoryHigh 34G -> 32G (the slice's MemoryHigh); MemoryMax ...)`, and the meta records the effective
`memory_high` and `memory_max` with what was asked for in `memory_requested`. `--memory-high` is read as a size like
`--memory-max` (a bad one is an error). A declared demand (`--memory-gib N`) also sizes the unit when those are not
given (`jobs.size_from_demand`): `MemoryHigh` N and `MemoryMax` N plus a quarter (at least 4G), rounded up, before the
slice caps; before 2026-12-12 it sized nothing, and a capture declaring 32 GiB ran under the default `MemoryMax` 16G and
was OOM-killed while loading. Without a demand, `MemoryHigh` defaults to 24G. Such a job also gets a usage check:
the slice's `memory.current`, its `memory.stat` `file` (page cache) and `slab_reclaimable` (inode and dentry caches),
and each child cgroup's `memory.current` (its occupants) are read live, here or over the `--on` ssh, by one shell
snippet (`jobs.slice_usage_script`). What the slice holds in use is `memory.current` less those two, which the kernel
reclaims before it throttles a job (2026-12-13: a slice holding 21 GiB of page cache refused jobs that fit three times,
until the operator wrote `memory.reclaim` by hand; 2026-12-19: an empty 32 GiB slice with 2.3 GiB of such slab refused
a 30 GiB job); without such a reading it is `memory.current`. When that in-use amount plus the declared demand would
exceed the slice's `MemoryHigh` (the smaller of the configured one and the cgroup's `memory.high`) the job is refused with
`JOB-REFUSED: shoal-jobs.slice holds <c> GiB of its MemoryHigh <h> GiB ...; Occupants: <unit> <GiB>, ...` and exit 5,
the convention of the freeze and maintenance refusals (`jobs.slice_admission`).

Two things make that reading wrong, and both are checked (shoal#367). **A job that has just started** holds almost nothing
yet: on 2026-12-17 three jobs with 43 GiB declared got into a 32 GiB slice, the third two seconds after the second, and one
that had run for 37 minutes was stopped for it. So each unit carries its declared size (`SHOAL_MEMORY_GIB`), and when the new
job fits only as long as jobs younger than 90 s (`SETTLE_S`) stay under theirs, `job run` says so, waits, and reads the slice
again every 5 s until they have their size or are older (`jobs.settled`); it never waits longer than that, and refuses then
if others keep starting. Counting declared sizes without waiting does not work: over 1,141 recorded admissions on two hosts
(2026-12-10 to 12-17) it would have refused 84 at an age limit of 5 min, and in 79 of them no stall of a full slice followed,
since most jobs take less than they declare. They take it fast, though: 80% of the peak within 12 s at the median and 4 min at the 90th
percentile. What it does not catch is a job that outgrows its declaration later; that stays the guard's. **The host** can have
less left than the slice, when commands outside every job hold memory: a job is refused when what is available less 4 GiB
(`HOST_RESERVE`) is under its declared size (`JOB-REFUSED: the host has ...`). In the same records that refuses four
admissions, all four just before available memory fell to 5 GiB. The headroom the pool places by is bounded the same way.

A job with no declared demand gets only
the caps; a slice with no `MemoryHigh`, or one that cannot be read, is not checked; `--dry-run` prints the verdict
(`[dry-run] slice check: would refuse: ...`) and refuses nothing. The meta records the verdict as `slice_admission`.
A placed job's check is the planner's (Pool placement: Demand), whose slice headroom leaves page cache out the same
way. A persistent `systemctl --user set-property` (no `--runtime`) writes a drop-in under
`<config>/systemd/user.control/shoal-jobs.slice.d/` that outranks both the slice file and every runtime change, so a
daemon-reload puts its value back (2026-12-13: one left from 2026-11-24 held a slice at 32G/38G through a week of raises
that read as applied). Shoal never removes one (it is the operator's), but the probe reads them
(`jobs.slice_control_dropins`) and `pool status` prints a `WARNING jobs slice limit set by a persistent set-property
drop-in ...` line per limit. The slice itself carries `MemorySwapMax=0`: at its
`MemoryHigh` the kernel then reclaims page cache and throttles rather than swapping lane jobs out; `[jobs] slice_swap =
true` in the launching host's config drops the line (a placed job's request carries the choice). A job unit's own
`MemorySwapMax=0` (below) is separate and unchanged.

**No swap for research GPU jobs.** A unit's `MemoryHigh` caps its page cache too, so a job that maps a store larger
than its `--memory-high` reclaims continuously, and with swap allowed the kernel swaps its anonymous memory as well
(measured 2026-12-01: two research fits mapping a 94 GB store under `MemoryHigh=60G` logged 2,090 `high` events and
26.9M reclaimed pages, and both died together on GPU page faults, `hipErrorIllegalAddress`, with swap the likely
cause). `job run --no-swap` adds `MemorySwapMax=0` to the unit (local, `--on` and placed alike, through
`jobs.unit_limits`), and it is the default for a `--class research` job that asks for GPUs: `--needs gpu...`, or,
placed, a reservation that holds GPUs (`jobs.swap_choice`). `--swap` opts such a job back in, and `[jobs]
research_gpu_no_swap = false` in the launching host's config turns the default off there; CI and CPU research jobs
keep swap as before. The meta records `no_swap` and `swap_reason` (a placed job's request carries both, so a move
keeps them), and `job status` shows `swap=off (<reason>)`. Without swap, `MemoryHigh` still evicts page cache, so a
research job mapping a large store should size `--memory-high` above the store it streams (the slice's `MemoryHigh`
caps it, so raise `[jobs] slice_memory_high` on such a host), or leave it off and rely on `MemoryMax`.

**Memory pressure.** A ceiling that throttles rather than kills is silent: a unit at its slice's `MemoryHigh` reads
`active` while its tasks stall on reclaim (measured 2026-11-25: `shoal-jobs.slice` sat above its 18G `MemoryHigh` for an
hour at full pressure avg10 65 to 80%, and a small GPU training job read 3 MB/s in D state, making no progress while its
research reservation sat idle). `job status` lists the jobs running now and those started in the last 6 h
(`jobs.STATUS_RECENT_H`; `--hours`, `--name` and `--all` show others), and says how many records it left out and which
host did not answer: a shoal keeps every record, and one ssh read for each of 1,880 took minutes (measured 2026-12-17).
It prints, for each running job, the `memory.pressure` of the job's
own cgroup and of its parent slice (`some` and `full`, avg10/avg60, from the unit's `ControlGroup` under
`/sys/fs/cgroup`, or `SHOAL_CGROUP_ROOT`; over the same ssh read for a job on another host), and marks the job
`THROTTLED` when its own cgroup's `full` avg60 is at least 50% (`jobs.THROTTLE_FULL_PCT`). `job wait` prints one
`JOB-THROTTLED <unit>: ...` line (and a `job-throttled` event) the first time it sees that, and a note beside the
verdict. Health raises `job-throttled` for a throttled job of the group on its own host: a WARN line at first sight,
a page if it is still throttled 30 min later.

**The jobs-slice memory guard.** A slice held at its ceiling can take the host with it, and nothing else acts in
time (measured 2026-12-12 on a 62 GiB host with 2 GiB swap: a GPU capture sat at the slice's ceiling for 20+
minutes and the slice, then the whole host, livelocked in reclaim, memory PSI full 97% while `MemAvailable` still read
about 20% because it counted hot page cache, until the kernel's global OOM killer fired; later that day two jobs sat
pinned at the ceiling for one to two hours at full 30 to 60%, GPUs idle, starving their neighbours, until a human
stopped them. earlyoom, which fires below 4% available, never acted, and systemd-oomd cannot watch a user slice on
systemd 249; where it can, see below). `resources watch` therefore runs a guard on its fast path (`shoal/slice_guard.py`, every 2 s, no
sudo): it reads `shoal-jobs.slice`'s own `memory.pressure` (the slice's `ControlGroup`, as `jobs.slice_usage_script`
finds it, looked up at most every 5 min and kept when systemd cannot be asked; under `SHOAL_CGROUP_ROOT` or
`/sys/fs/cgroup`) into each fast record (`jobs_slice`). When the slice's `full` avg10 stays at or above `[jobs]
psi_guard_full` (60%) for `psi_guard_seconds` (30 s) with no dip, it picks the job unit in the slice with the most
reclaim over that window (the child cgroup's `memory.stat` `pgscan` delta), or, where the kernel reports no
`pgscan`, the one with the largest `memory.current`, and runs `systemctl --user stop <unit>`. A job that holds under
a tenth of what the largest job holds is never picked (`PICK_MIN_FRAC`): one that starts under a full slice is the one
that reclaims, and its stop frees nothing (2026-12-17: 9 MB stopped for its neighbours' 33 GiB). Of the jobs it may pick,
one that started in the 10 min before (`FRESH_S`; by its record, else by its oldest process) goes in the place of the one
found that way when it holds at least half as much (`FRESH_MIN_FRAC`), the youngest first: it is what filled the slice, and
it loses minutes where the other loses its run. On 2026-12-24 that held in four of four stops: the job stopped had run
for 37, 66 and 84 minutes (one left no record), beside one 1.5 to 4 min old that held 0.6 to 1.6 times as much. The record of a stop lists what every job in the
slice held (`jobs`), so that this choice can be judged on later stops. Only a direct child of
the slice named like a job unit (`shoal-*.service`) is a candidate: never the slice, a session, a watcher or
anything outside it. At most one stop per `psi_guard_cooldown_s` (300 s), and after a stop the pressure must hold
for a fresh window before the next. Nor is a job stopped in the 15 s (`GONE_SETTLE_S`) after another left the slice under
pressure: what that one held has just come free. systemd-oomd is the case in point: on systemd 255 it does watch a user slice
with `ManagedOOMMemoryPressure=kill`, and at 60% for 30 s it has this guard's own limit and window. In three of those four
stops it had killed another job one second earlier. Its pick knows no critical job, no cap that could be raised and no fresh
one, so on such a host let the guard act first: `psi_guard_seconds = 20` (of 44 spells that reached 20 s in eight days of
records, 3 ended by themselves before 30), or a higher `ManagedOOMMemoryPressureLimit`. A job that left the slice under
pressure is looked up in systemd-oomd's journal (`host_memory.oomd_kills`); when it is named there, its record, its role and
the operator read `HOST-OOM ... ended by the host's systemd-oomd ..., not at a limit of its own`, where `result=oom-kill`
alone blamed the job's own ceilings (`SliceGuard.explain_oomd`). A job throttled at its OWN unit `MemoryHigh` shows in the slice's pressure too
(2026-12-13: a CPU fit at its own 6G cap read as 74% slice pressure while the slice held 9 GiB of 40, and was stopped).
So when the slice's use is below `[jobs] psi_guard_slice_frac` (0.9) of its own ceiling (`memory.high`,
else `memory.max`), the host's `full` avg10 (the cgroup root's `memory.pressure`) is below the threshold, and one or
more job units' `memory.events` `high` count rose over the window, the guard stops nothing. It raises each such job's
own cap instead (`SliceGuard.raise_cap`): MemoryHigh to 1.5 times its own with `systemctl --user set-property
--runtime`, so until the unit ends, and again after each further window the job is still throttled. A raise stays within
`psi_guard_slice_frac` of the slice's ceiling less what the neighbours use, for a GPU job also within `[jobs]
gpu_job_slice_frac` (unless `--admit-over-slice` waived that), and leaves 10% of the host's RAM available; MemoryMax
keeps its distance above MemoryHigh, at most the slice's MemoryMax. The job's record takes the new ceilings
(`memory_raised`, `jobs.record_raise`), a `job-cap-raised` event is emitted, and its role, not the operator, gets
`UNIT-CAP <unit> on <host>: ... raised it from ... to ...` with the size to declare next time (2026-12-16: the third
research GPU job in two days sat at its declared size with its GPU idle, beside half a slice free, until the operator
raised it by hand). Where less than 1 GiB more fits, an input cannot be read, or `[jobs] psi_guard_raise = false`, the
role and the operator get `UNIT-CAP ... NOT stopped, and its cap was not raised: <why>` (at most once per cooldown per
job). Both leave a `jobs_slice_guard_own_cap` journal line, and the window starts over. A slice's `full` counts only the
time that nothing in it runs, so working neighbours hide a job that stands still (2026-12-17: one stalled 48% of the
time at its 14 GiB cap for 13 min, beside 36 GiB of free slice, while the slice read 19%). So with the slice below the
threshold the guard also raises each job whose own `full` avg10 stays at or above 25% (`CHILD_RAISE_PCT`) for
`psi_guard_seconds`, at its cap and with its `high` count rising (`SliceGuard.job_tick`); that rule only raises, and
where there is no room it tells nobody. The slice comparison
uses its effective use, `memory.current` less the reclaimable `inactive_file` in its `memory.stat` (clamped at 0; the
plain current when stat reports none), because raw current counts file cache that costs nothing to drop (2026-12-15,
#347: 85 GiB of an 80 GiB ceiling, 60 of it inactive file, blocked this rule while the guard went on to stop a healthy
job). Independently, whatever the slice or the host holds, a child whose own `memory.pressure` full avg10 is at the
threshold and whose `memory.current` is at least 90% of its own `memory.high` is told the same way and nothing is
stopped, because that child explains the slice pressure by itself (the stall rule below may still stop it later on
its own evidence). Unless the slice is full as well: with its effective use at `psi_guard_slice_frac` of its ceiling or
more and no raise possible, telling ends nothing, so that child itself is stopped (`SliceGuard.no_room`, `picked_by`:
`own-cap`; never a critical job, and within the cooldown). On 2026-12-25 a job 4 minutes old stood at 15.7 GiB of its 14 GiB
cap in a full 88 GiB slice; its role was told, and 8 s later systemd-oomd ended a neighbour of 24 GiB that was at no limit. When any of the first rule's three inputs cannot be read it stops as before, and a stop never
takes a child whose own full avg10 reads near zero (under 1%): when any child reads stalled only those are
candidates, and when every readable child is near zero the guard stops nothing (a child whose pressure cannot be
read is excluded only when a readable stalled child exists; with no pressure readable anywhere it picks as before).
Before the stop it writes why to `<unit>.guard` beside the job's rc file (under
`~/shoal-jobs` for a job started there from another host, which `remote_state` and `host_paths` read): the slice's
pressure, the window, how the job was picked, its memory peak (`memory.peak`, else the largest `memory.current`
seen), its own full avg10, and the slice's own `memory.current`, `anon`, `file`, `inactive_file` and ceiling. `job wait` then prints `JOB-VERDICT <unit> result=guard-stop exit=<rc|-> (stopped by the shoal-jobs.slice
memory guard ...: re-run it on a host with a larger slice or cut its resident memory, and declare --memory-gib N)`
and exits 1, and `job status` shows `GUARD-STOPPED` for it; a record older than the run's start is ignored. The
owner is found from the unit's name (`jobs.unit_owner`: the shoal whose state dir holds the job's record, else the
shoal whose spec has a role the name continues with). Its role gets a ledger msg from `shoal` (kind `health`), the
operator a page (`health.page_user`; a plain ledger msg to `user` while they are offline), both in a background
thread so a slow ledger push never delays a sample, and a `job-guard-stop` event is emitted. The service's journal
gets one `jobs_slice_guard_stop` line, and the 15-minute `resources_summary` carries `jobs_full10_max` and
`guard_stops`. `[jobs] psi_guard = false` turns it off without a restart (the host config is read each tick);
`resources watch --no-slice-guard` leaves it out; a copied standalone sampler has none.

**A GPU job stalled at its own cap under host pressure is stopped.** The rule above reads the slice's avg10 and never
fired for the failure it was meant for (2026-12-14: on a host with a 32G/38G slice, two large-model GPU jobs offloaded
model layers to CPU RAM, sat at their own MemoryHigh at 26 and 31 GiB with their GPUs at 0% and no log output for 20 to
100 minutes, and held the host's memory PSI `full` avg300 near 22% for an hour, stalling every other job until the
operator stopped them; the guard only sent `UNIT-CAP`). So the guard also reads the host's `full` avg300 (the cgroup
root's `memory.pressure`) each tick, and once it has stayed above `[jobs] psi_guard_stall_full` (15%) for
`psi_guard_stall_min` (10 min) with no dip, it reads the job units at most every 30 s and stops one when ALL hold: its
`memory.events` `high` count rose over that window and its `memory.current` is at least 90% of its own `memory.high`;
every GPU it holds read under 5% utilization (gpu-watch's idle line) in every `resources watch` sample over the
window, the samples covering it; and its log (the job meta's `log`) has not been written for `psi_guard_stall_log_min`
(10 min). The GPUs it holds (`slice_guard.unit_gpus`) are the devices of each GPU lease in the newest sample whose pid
is in the unit's cgroup, plus the uuids its processes' `CUDA_VISIBLE_DEVICES` / `ROCR_VISIBLE_DEVICES` name; a job
known to use GPUs whose devices cannot be told apart (index selectors, or the meta's `gpus` from `--needs` or a
placement demand) counts every GPU on the host, so all must be idle; a job with no sign of a GPU is never stopped by
this rule. Idle GPUs and a quiet log prove nothing alone (a healthy CPU-offloaded job is PCIe-bound and reads near 0%
GPU, and a healthy capture can print nothing for an hour), so the host's sustained pressure is the discriminator and
the three are ANDed; a role running a long silent phase should print a progress line to the job's log at least every
few minutes. Anything that cannot be read (no samples, no GPU tied to the job, no log) stops nothing. The stop shares
`psi_guard_cooldown_s` with the rule above and goes through the same path: the `<unit>.guard` record (with `stall`:
true, the GPUs, their peak utilization, the log's silence, the unit cap and the host's avg300), `job wait`'s
`JOB-VERDICT ... result=guard-stop (... as STALLED: ...)` and `GUARD-STOP` to the role (which it wakes) and the operator, saying it
was the guard, why, and to relaunch from the last resume-safe checkpoint with less CPU offload (sized from the jobs
slice's MemoryHigh, not the host's RAM), a smaller model or batch, or on a host whose slice holds it.

**The host out of memory.** The slice bounds shoal's jobs, not the host: what a session runs inline, a container or another
user's build is in no job. `shoal/host_memory.py` covers the host as a whole, on the same fast path and from files only.
The rule (`HostShort`): `MemAvailable` under `[jobs] host_guard_avail_frac` (25%) of RAM while every task stood still on
memory (`/proc/pressure/memory`, the `full` running total) for at least `host_guard_stall_pct` (10%) of the time since the
last tick. The time that jobs spent stalled at their own `memory.high` is taken off first (`slice_guard.OwnStalls`): the host's
clock counts it, but it says nothing about the host. On 2026-12-17 a 13 GiB job loading at its own cap, with 15.7 GiB
available, had the largest job beside it killed, and stalled on just the same. So is the time the whole slice stood at ITS
`memory.high`, while 15% of RAM is available (`HOST_LOW_FRAC`, shoal#377): that is the slice rule's to judge, over its window.
On the same day a slice at 32.3 of 32 GiB, with 15.6 GiB available, had a job killed at once "because the HOST ran out of
memory". Over that week's records the spells led by the slice never had less than 21% available unless something outside the jobs filled the host. A job that itself holds 40% of RAM or more is
not excused, unless 15% of RAM would stay available with the slice grown to its `MemoryMax`: on 2026-12-12 a 35 GiB job did
fill a 62 GiB host, but on 2026-12-25 a full slice of 88 GiB left 28 of 123 GiB available, and one tick of stall had a 50 GiB
capture killed after 3 hours for a host that was not short. The rule uses no window: on 2026-12-16 the sampler itself froze 2 s after the first stall, with `full` avg10 at 2.7%.
The obvious rule, `full` avg10 at 40% or more for 4 s, fired in 47 spells over 188 hours of records from two hosts, nearly
all of them one job reclaiming inside its own slice; this one fired only in the spells of that week that led to a global
OOM kill or a host that stopped answering. Then:

- the largest job is stopped when it is what fills the host: it holds at least a tenth of RAM and more than anything
  outside the slice (`host_memory.others`: the sessions' units, containers, login scopes, other users). The kill is one
  write to its `cgroup.kill` (`systemctl stop` only where that fails), since starting a process is what such a host cannot
  do; the record, the job's verdict and the notices are those of a guard stop (`... because the HOST ran out of memory`).
  A stop for the slice's pressure names the other jobs that started in the 10 min before it.
  The next stop waits 15 s for the memory to come back, not the cooldown;
- otherwise nothing is stopped, and health pages `host-memory` naming what holds the memory. Four of that week's spells
  were commands run inside a session; stopping the largest job would have cost a role its work and freed as little as 2.5
  of 62 GiB.

**Threads, and a job that must not be slowed** (shoal#374). A math library starts a thread per core in every process: on
2026-12-17 five readers on one 32-thread host ran 31 to 47 threads each. So a job whose `OMP_NUM_THREADS` nothing sets gets
its share at its start, counted in its own unit on its own host (`jobs.THREADS_SH`): the host's cores over this job and the
others in the slice that hold 1 GiB or more, at least 4. A job alone gets every core, as before. The job's log says what was
set. `--threads N` chooses it and `--threads 0` leaves it alone, as do `--cpu-heavy` (it has the host to itself) and
`--ci-env` (its image decides). It is fixed at the start: a job does not give threads back when the next one comes.

**Large pages for numpy.** numpy asks for 2 MB pages for every array over 4 MB. On a host whose memory is too fragmented to
hold one, the kernel searches at every fault and fails, and a job far under its limit reads some 40 times slower, shown as
memory pressure with an idle card and disk (2026-12-31). So a job's wrapper counts the free blocks at its start
(`/proc/buddyinfo`, zone Normal; `jobs.PAGES_SH`) and under 1 GiB of them sets `NUMPY_MADVISE_HUGEPAGE=0`, with a line in the
log. Elsewhere large pages stay on: they make some steps up to twice as fast. A value the job sets itself stands, and a
`--ci-env` job is left alone.

`job run --critical "<why>" --memory-gib N` is for the one job others must not slow or end. Its unit gets `CPUWeight=1000`
(others 100; no effect where the user manager is not given the cpu controller), `OOMScoreAdjust=0` (measured: it
then has 100 and other jobs 200 under systemd 255, about a tenth of RAM and swap to any out-of-memory killer; under
systemd 249 all jobs have 0, so there it gains nothing from this one) and `MemoryLow` at its declared size, which the slice's reclaim takes from
last. The memory guard knows it by that `memory.low`: it picks such a job only when no other holds enough to help, and where
it alone stalls, the largest other one goes. The reason is in the meta and in `job status`. It does not buy memory
bandwidth: several jobs that each scan one large matrix slow each other whatever their weight.

**What runs beside the jobs** (`host_memory.Outside`, shoal#374). A unit of the user manager runs with `oom_score_adj` 200
and a command over ssh with 0, worth a fifth of RAM and swap to every out-of-memory killer. On 2026-12-17 a host's own
earlyoom ended three jobs of 15 to 17 GiB within 31 minutes, and spared the 47 GiB command over ssh that had filled the
host; each job read as `failed exit=143`, like a stop by hand. So each tick looks at the 24 largest processes:

- an agent's command outside every job unit, from `[jobs] outside_gib` (8, 0 for off), gets `oom_score_adj` 700 (raising one's
  own needs no privilege) and a `session-memory` note, once per command and directory an hour, also to its role where
  one can be named. That is a process in a session unit, or in a login scope with no terminal. A process at a
  terminal, an editor's remote server and what it started, a service of its own, a container and an agent's client are
  left alone;
- a job process that vanishes while `MemAvailable` was under 15% of RAM in the last 20 s is looked up in earlyoom's
  journal, beside the fast path (`slice_guard.explain_kill`). When it is named there, the job's `<unit>.guard` record
  says so: `JOB-VERDICT ... result=host-oom` with the killer, what was available and the largest command outside, `HOST-OOM`
  in `job status`, to the role and to the operator. `job wait` looks a second time after 8 s when a job ended on
  SIGTERM or SIGKILL with no record. A job that lost one process and goes on keeps no record; its role is told. Without
  earlyoom, or without the right to read its journal, nothing is claimed.

The sampler pins its own pages (`mlockall`, on fault only, where `RLIMIT_MEMLOCK` is 2 GiB or more), so that it does not
wait for its own code to be read back from disk. It also reads the units that hold agent sessions (`[jobs] session_units`,
default `shoal-claude.slice` and `openchamber.service`) against their own `memory.max`. What health reports goes to
`<data_root>/_resources/<host>/memory-events.jsonl`, and the quorum turns the last hour of it into conditions, once each,
from one shoal a host (`health.speaks_for_host`: the first live one by id):

- `host-memory`, a page to the operator seat: the host short with no job to stop, a gap of more than 60 s between two of
  the sampler's own records (the host stalled with it), or a sampler that has written nothing for 5 min;
- `session-memory`, a note that wakes nobody: a session unit at 80% of its limit, or a process killed at it, with the
  largest process, the role or session it works for (`priority.identify`) and its working directory. After a kill that
  role gets a message too: the command belongs in a job unit.

Low free swap is not a condition: the smaller of the two hosts spent 7.7% of that week under 5%, once for 5.8 hours,
working normally. `[jobs] host_guard = false` turns the host rule off, `psi_guard = false` the whole guard.

**A GPU job too large for the slice is refused at `job run`.** A job that asks for GPUs (`--needs gpu...`) and
declares (`--memory-gib`), or last showed, more than `[jobs] gpu_job_slice_frac` (0.6, read on the launching host) of
the target slice's MemoryHigh is refused (`JOB-REFUSED: this GPU job declares ... 25.0 GiB, more than 0.6 of
shoal-jobs.slice's MemoryHigh 32.0 GiB ...`, exit 5), however empty the slice is (`jobs.gpu_share_refusal`, run by
`admit` for a local and an `--on` job, the slice read once with the usage check). "Last showed" is the memory peak in
the guard's record of the job's previous run here, when the guard stopped it (`jobs.learned_peak_bytes`); a declared
`--memory-gib` wins over it, so a job whose footprint shrank says so. Placement applies the same share per host
(`pool.compatible`, the share carried in the demand as `gpu_slice_frac`), so `--place auto` picks a host whose slice
is large enough. `--admit-over-slice "<reason>"` waives it for a job that must run on that host (a numerics parity
run on its GPUs): the reason goes into the job meta (`gpu_share.override`, or the placement demand's
`gpu_slice_override`), a `gpu-share-waived` event and a ledger msg to `user` (`GPU-SHARE-WAIVED <unit> ...`); the
guard still stops it if it stalls. The meta records the verdict as `gpu_share` and the GPU count asked for as `gpus`.

**A job that stops working without exiting raises an alert.** A fit that catches and logs a device fault, a pool whose
one card ran out of memory while the rest of its chain runs on, or a hung collective leaves its unit `active`, and a
`job:` wait reads it as pending until its budget runs out (measured 2026-12-04: a fit's out-of-memory stop went unseen
about 4 h). `job run --alert-re REGEX --stall-min N [--stall-paths ...]` starts a scanner (`shoal/job_alert.py`, standard
library only, copied beside the log on another host) inside the job's unit, beside its command: one JSON record per
alert in `<unit>.alert` beside the rc file, for new log lines matching REGEX (one per poll, with the first line and the
count) or for N minutes with nothing written to the log or under the stall paths (once per quiet spell; a placed job's
clock starts at its lease grant). The wrapper stops the scanner when the command ends and waits for its last read, so a
fault printed in the final seconds is still recorded. `job wait` prints `JOB-ALERT <unit> ...` and exits 7 for a record
it has not reported, recording the highest reported number for that run in `<unit>.alert-seen`, so a re-armed wait
continues after it; the verdict notes records nobody reported. The ledger watcher of a role whose wait targets the job
emits a `JOB-ALERT` wake for unreported records on its second tick (a session's own waiter reports first; records
added meanwhile do not restart that grace, or a job that keeps failing would never wake its role), and a
delivered wake marks them reported. The remote state read carries the newest records for a job on another host.
An alert of a running job that the role's wait does not name wakes it too (`ledger_watch.own_job_alert_wakes`), once the
role has slept and written nothing for 5 minutes since; a job started over ssh by another host's own `job run` has no
record here and is not seen.

**A job that ends beside the waited one wakes its role.** A wait names one job, and a role often has several. The
ledger watcher (`ledger_watch.own_job_end_wakes`, with `waittargets`) emits a `JOB-FAILED` wake for each of the role's
own jobs that ended with a non-zero exit code while the role waits on something else or is idle, once the role has
written nothing to the ledger for 5 minutes after that end (its own waiter or a running turn goes first; any write by
the role since then ends the matter, and an end older than 6 hours is history). A job that ended well gives a
`JOB-ENDED` wake after 10 minutes, and only while a peer's wait names the role (`View.wait_holders`): the peer may be
waiting for that result, and with nobody waiting the role may sleep until its last job on purpose. A job on another host
counts when its record is here (`job run --on`, or `--place`): `jobs.remote_ends` reads the ends of all the role's jobs on
a host in one ssh call a minute, only while one of them, started in the last 3 days, is not known to have ended. A job
the role started there by ssh to that host's own `shoal job run` has no record here: `jobs.far_ended` asks each other
pool host for the shoal's ended jobs (`shoal job ended --shoal <id>`), once a minute for all the watchers of a host, which
share the answer in `<state dir>/jobs/far-ended-<host>`; a host that does not answer is asked again after 10 minutes.
Measured 2026-12-25 to 27: 200 such jobs of roles that live on the other host, 19 of them failed; in 6 cases the role
slept on for 7 to 21 minutes, and 7 more ended in a running turn over 5 minutes before its next write. A
stopped or guard-killed job leaves no exit code and keeps its own path. Measured 2026-12-13 to 17: 94 of 155 failed jobs
ended while their role slept on something else; 17 of those roles wrote nothing for over 10 minutes, two for nearly an
hour. Measured 2026-12-19: a capture on another host that a peer was blocked on had ended well, and both roles slept 30
minutes. Replayed over 1,686 ends in five days (six roles), 51 good ends
qualify, 18 on the busiest day; those that fell within a running turn would have woken nobody.

**A `job:` wait is verified where the job runs.** `providers.job` reads the job's record on this host (`jobs.job_host`:
its `host`, or its placement's host) and, for a job on another host, reads its unit and rc file there over the same
route (`jobs.remote_state_cached`: one ssh read per host and unit per minute in a process, an unreachable answer
included). Active there is pending, an rc there is resolved, and only a host that cannot be reached (or a unit missing
there with neither an rc nor a result file) is unknown. A unit gone with no rc but with its result line ended too: a
`job stop`, an OOM kill or the memory guard killed the wrapper before it wrote one. Measured 2026-12-17: a wait on a
stopped capture was taken as covered, and its role slept 43 minutes. Measured 2026-11-25: a role waiting on a job it placed on the other host, in both
directions, read `WAIT TARGET UNVERIFIABLE (unit ... not found and no rc file)` while the unit was active there.
A job with no record here at all (started by ssh to the other host's own `shoal job run`, so its meta, unit and rc
file are all there) is looked up on the other pool hosts when the unit is missing here: `jobs.find_elsewhere` runs
`shoal job state --shoal <id> --unit <unit>` on each route (that host's own systemd and status files as JSON,
`jobs.own_state`) and takes the first that knows the unit, cached a minute per unit. Measured 2026-12-14: a capture
started that way on one host, waited on from the other, read `not found and no rc file`, and the quorum kept asking
the role to re-verify a wait that its own background ssh wait covered.

Watchers stay small and idempotent: re-arming
never duplicates a side effect. A
`killed` notification is itself a wake: the role runs `next`, acts, re-arms and proves the new pid.

### Pool placement (`job run --place`, `shoal pool`)

The pool is this host plus every `[hosts.<server>]` route (section 8), less any host left out with
`pool = false`: on a route, that host is never probed from this side (a route's `cli` can point at a
pre-release checkout on that host for a trial before rollout: operator cheat-sheet); at the top level of a host's own
config, the host is never a candidate anywhere (its probe answers `pool: false` at once, and it takes
no reservations). `pool status` names the hosts outside the pool. `job run --place auto|<host>`
chooses where a job runs by predicted queue wait, stages it there and wraps it in that host's lease
helper; without `--place` a job runs exactly as above. `shoal/pool.py` is the pure planner
(unit-tested on synthetic N-host fixtures); `shoal/pool_cli.py` does the I/O. The states of all placed jobs come from
one question to each host (`pool_cli.job_states`, `jobs.units_active`): the records of ended jobs stay, and one ssh call
for each made `pool status` take 70 s (measured 2026-12-26).

- **Probe.** `shoal pool probe --json` describes one host: the lease helper's `--status --json` (the
  provider contract), the newest resource sample's devices (vendor, VRAM, an arch tag such as `sm_89` or
  `gfx1100`) and memory (a live read when no sample is fresh), its `shoal-jobs.slice` read live (`jobs_slice`: the
  slice's MemoryHigh, the smaller of the configured one and the cgroup's `memory.high`, its `memory.current`, the
  headroom between them and its largest occupants), cores, `ci_envs`, `worktree_root`, the
  lease helper's path, its holders' observed durations from the resource stream, and the probe time.
  Home runs it in process and over each route's ssh (20 s timeout, cached 20 s). A failed or stale
  probe (older than 120 s by home's receive time, so a skewed remote clock does not age it) makes the
  host ineligible, never an error; its reason is one line (a shoal too old to know `pool probe` reads
  `shoal on <host> has no pool probe (update its checkout)`). A held row's `orphan` verdict (the
  provider contract) rides with its holder, and `pool status` marks that holder `ORPHAN: <reason>`. A probe reads
  the host's research reservations as they stand and ends none (`pool probe --expire` sweeps first): see
  "Who sweeps" under research reservations.
- **Demand.** `--needs cpu|gpu[:N][:vendor][:vramGiB]` (a GPU job with no vendor keeps its home host's
  vendor; above one GPU is the whole host), `--cpu-heavy`, `--memory-gib`, `--ci-env NAME`,
  `--repo PATH [--ref SHA]` (default the checkout's HEAD), `--est MIN` (the duration prior),
  `--priority`, and `--place <host>` to pin. A host other than home needs a SHA on a remote-tracking
  branch and a clean tree (or an explicit `--ref`); otherwise only home is eligible. A `--memory-gib` demand needs
  that much host memory available and that much headroom in the host's job slice (its MemoryHigh less its current
  use): a host with the memory but not the headroom is ineligible (`jobs slice headroom <h> GiB < <d> GiB
  declared`), so the job places elsewhere or, with no host left, is refused. A slice that is unlimited, unread, or
  reported by a peer too old to send it is not judged. `pool status` shows each host's memory and slice headroom side
  by side.
- **Estimates.** p50 and p90 per (repo, normalized job name, host), learned from
  `<data_root>/_pool/history.jsonl` (one record per finished placed run, grant to exit) and shrunk toward
  `--est`; a running job's remaining time is `max(p50 - elapsed, tail)`, the tail growing once elapsed
  passes p90. Holders SHOAL cannot move (a CI agent) are estimated from their own observed lease
  episodes on that host.
- **Plan.** The host's lease queue is modelled as the helper runs it: FIFO tickets taking everything
  they want at once, a later ticket never passing an earlier one it overlaps. Pending jobs are list
  scheduled in (priority, submit time) order, each to the compatible host with the earliest predicted
  finish (staging, 120 s by default, added off home); home is kept when it finishes within the margin
  (180 s) of the best. The objective is the sum of predicted waits, plus staging per transfer.
- **Execution.** Off home, the target fetches the repository's origin into a mirror under its
  `worktree_root` and adds a detached worktree at the SHA; a SHA the remote does not have is refused
  (source is never copied). On home the job is staged the same way when it named its commit with
  `--ref`, so it tests the same commit wherever it lands; without `--ref` it runs in the `--cwd` or
  `--repo` checkout as it is. A successful run's staged worktree is removed at the verdict; a failed
  one's is kept for inspection. The command runs as an ordinary job unit (`--on` for another host) inside
  `<lease helper> <scope> --`: `--lease cpu-light` for a local CPU suite (`--cpu-light`: one per host, it
  yields to every cpu-heavy holder and waiter, so CI never waits behind it), `--lease cpu-heavy` for CPU
  work that asked for it (a bare `--cpu-heavy` would also take every GPU), `--gpus 1 [--min-vram G]` or `--gpus all` for GPU work, with
  `GPU_LEASE_PROJECT=<unit>` so the job's waiter and hold are recognizable. Inside the lease, before
  the command, the job takes its start claim (a directory: a move that took it first cancels this
  start), writes a grant-time marker, exports `SHOAL_JOB_OUT` (a per-job output dir), the CI
  environment (`SHOAL_CI_ENV`, `SHOAL_ENV_PYTHON`, its bin dir on `PATH`) and, for CPU work, empty
  `CUDA_VISIBLE_DEVICES`, `ROCR_VISIBLE_DEVICES` and `HIP_VISIBLE_DEVICES`. Without `--place` no lease is taken, so
  `--cpu-light` and `--cpu-heavy` are refused there (measured 2026-12-19: a job given `--cpu-light` alone ran 11 minutes
  at 5 cores with no lease and no word about it).
- **Record.** The job meta keeps the placement (hosts considered with their predicted starts, the
  choice, reason, SHA, lease scope, demand, submit time) and `lease_granted`, the marker's ISO UTC
  time, so time before it is lease wait and time after it is the job's own. `job wait` records the
  grant when it sees it, and at the verdict copies a remote job's `SHOAL_JOB_OUT` back to
  `<data_root>/<id>/jobs/<unit>.out`, appends the run to the history and removes a successful run's
  worktree. Each placement is a `placed` telemetry event.
- **Job class and runtime budget.** `job run --class ci|research` (default `ci`, placed or not). A
  `ci` job that holds a lease has a runtime budget, `features.placement.ci_budget_min` (default 90; 0
  turns it off), counted from its grant: a placed job's `lease_granted`, any other job's `since` on the
  lease provider's row whose holder pid is in the job's unit. A job holding no lease that uses
  `ci_unleased_cores` (2) or more cores over `ci_unleased_min` (10) minutes is CPU work all the same: it gets the
  budget from its unit's start, one `JOB-UNLEASED-CPU` / `unleased-cpu` event, and one msg telling its role to run CPU
  suites on the pool's lease (`--cpu-light --place auto`). A job holding no lease and using next to no CPU (a watcher
  of hosted CI) has no budget: nothing waits behind it. From one stall window before the budget,
  `job wait` samples the unit once a minute at most (systemd's `CPUUsageNSec` over its process tree and
  its log's size, over one ssh for a remote job). Past the budget a job still progressing gets one
  `JOB-OVERRUN`, an `overrun` event and a ledger `health` msg to its role, never a page. A job with no
  progress for `ci_stall_min` (20 min: under `ci_idle_cpu_s`, 30 s, of CPU and its log unchanged), or
  still running at `ci_cap_x` (2) times the budget, is stopped, which frees its lease for the queue:
  `JOB-OVERRUN-STOPPED`, an `overrun-stopped` event, and a msg plus a health wake to its role naming the
  reason and the log's tail. The maintainer is paged only when the stop leaves the unit active.
  `ci_autostop: false` keeps the message and never stops. The planner uses the
  budget as a soft ceiling on a CI job's predicted end (within the budget the prediction ends by the
  budget plus the tail floor; past it the ordinary overrun tail applies). A `research` job has no budget.
- **Research waits.** A role waiting on a research or prototyping run declares `research-proto`, not
  `local-ci` or `remote-ci`. It is followed like a CI wait (a checkable target, the watcher's wake when a
  `job:` or `lease:` target ends, validity wakes, a 240-minute rescan cap), but role time counts it as
  `wait:research-proto` in its own `research` group, whatever it waits on (a lease included), so CI time
  and CI efficiency leave it out. A CI wait on a `--class research` job is refused; a `research-proto`
  wait on a `ci` job gets a note to run research as `--class research`. Like `remote-ci`, it does not
  excuse parked next items.
- **Research windows.** Research that is scheduled but not yet running (an overnight GPU window, a reservation
  to open) is `research-window`, on a `time:<ISO UTC>` target (the `time` provider: pending until then) or on the
  queued `job:`, `lease:` or `resv:` it waits for. It needs a target, it is counted in role time's `research` group
  beside `research-proto`, and a `time:` target on any other substate is refused. It replaces the timer job (a `job run`
  sleeping until the window) that read as `local-ci` and was re-verified every 3 h (measured 2026-11-10: 4 to 6 turns
  a night for one role).
- **GPU waits on another role's reservation.** The `resv:<id>` target (the `resv` provider) is a pool reservation or
  request by id, read on whichever pool host holds it (`pool_reserve.live_records`: this host's file, the others'
  cached `pool probe`): another role's is pending while it stands (held, kept for a job on it, or waiting) and resolved
  once it is gone; the waiter's own request is pending until granted; found nowhere with a pool host unread is
  unknown. Measured 2026-11-26: a role waited twice on GPUs another role held, with no request of its own and a
  `time:` target guessing when they would free, and slept 99 min, then on past the reservation's end (four health runs
  read `ok`): its rescan passed, but the pending `time:` target proved the wait (`state.wait_proven`) and kept off the
  validity wakes. Now (`state.named_ended`) a research wait on a `time:` target whose holder names reservation ids is
  unproven once every one has ended (known on every host), and health raises `wait-resolved` keyed `resv:<ids>`
  for it; and the write of a research wait on another role's reservation (its `resv:` target, or one its holder names
  on a `time:` target) gets notes (`state.gpu_wait_notes`): wait on `resv:<id>` rather than a guessed time, and, when
  the pool shows no request of the role's own, queue one (`pool reserve` from a launcher job), so the pool grants it in
  order and its `resv:` wait resolves at the grant. A note at the write, not a health nudge: every such wait passes
  through `queue --wait`, and a nudge would cost a cold turn each rescan on a role that chose not to queue.
- **GPU capacity freed elsewhere** (`health.capacity_freed`). A wait target names one reservation, so a role waiting
  on it slept while the GPUs it needed freed elsewhere (measured 2026-12-02: about 4 h, beside a GPU another
  reservation released, while a peer's plain mail saying so could not wake it). The health quorum, while a local
  role is in a GPU wait (a research wait on a `resv:` target, on reservations its holder names, or with a pool
  request of its own still waiting), reads every pool host (`health.pool_probes`: this host's probe in process,
  which ends no reservation, as no probe does; the others' cached `pool probe`) and keeps each host's
  busy devices in its state (`gpu_free`): `pool_reserve.free_view` is what `pick` would not take (held or queued
  at the helper, listed by a live held reservation, all while the whole-server lease is held), and
  `pool_reserve.freed` is a device busy at the last reading and free now, with what held it. Each such change is a
  freeing event, kept while one of its devices stays free (at most 12 h); an unread host keeps its last reading and
  frees nothing. A role is raised `capacity-freed` for an event newer than its wait, on a host other than the one
  its own request waits on (the pool grants it there in order), when enough devices stand free there for its need
  (its waiting request's GPU count, else one), counting only cards with at least the memory of the smallest card on
  the host its request waits on (a request waiting for a 32 GB card is not woken by a 24 GB one freeing elsewhere;
  with no memory reported, count alone), and for devices neither its own reservation nor its `resv:` target
  or named reservations held (`wait-resolved` covers those). A role whose named reservations are all its own and
  granted is in no GPU wait (its job holds its GPUs). A wait is told of each holder on each host once (`gpu_free.told`,
  by role and wait start): a lease holder that takes and frees its devices in short cycles makes a new event each
  time, and a later one of these wakes nobody it already told. The condition is keyed by role and event, wakes once
  and is not held by `wake_gap_min`, so one freeing event wakes each waiting role at most once, through the usual
  delivery (a Claude role's watcher, never mid-turn). The wake names the host, how many devices of which
  reservation or lease holder ended, and how many stand free; the watcher delivers it with room past the offline
  banner (`ledger_watch.FACT_WAKES`). The role decides: reserve and re-point its wait, or keep it. With no role in
  a research wait, the pool is not read and the readings are dropped.
- **A granted reservation nobody uses** (`health.grant_idle`). A grant wakes its owner only when the owner's wait names
  that request. A role that waited on something else, or whose launcher had died, slept on while its cards stood reserved
  and unused (measured 2026-12-19: two 32 GB cards for 6 minutes, with a line behind them). The quorum reads the pool
  while a local role is waiting or idle, and raises `grant-idle` for a held reservation of such a role whose GPUs were
  all idle (`gpu_watch.gpu_idle`: measured utilization under 5% and under 1 GiB of memory used) in every reading since
  the grant: at least two readings 2 min apart, and 4 min after the grant (10 min while the role waits on a `job:`, which
  may still be preparing on the CPU). It wakes once per reservation and is not held by `wake_gap_min`. One busy reading
  ends it for that reservation (`grant_idle` in the quorum state): a card that falls idle after use is the GPU watch's
  matter, and so is a reservation first read more than 10 min after its grant. The wake names the reservation, the host,
  who waits behind it and the release command.
- **Research reservations** (`shoal/pool_reserve.py`). `shoal pool reserve [--host H] --resources
  gpu@<uuid>,...|gpus:N|cpu-heavy --for <shoal>/<role> --until <ISO|job:NAME> [--note] [--timeout-min M]` takes
  the leases on H with the helper's background-holder mode (`--hold --pidfile`): one hold per device (a
  named device is the helper's only candidate, through `GPU_LEASE_DEVICES`; `gpus:N` takes the N smallest free
  devices, the helper's best fit) and `cpu-heavy` as its own hold, so one GPU can stay with research while the rest
  of the host stays in the CI pool. Each request is recorded at once in H's `<data_root>/_pool/reservations.json`
  (state `waiting`, its `pool reserve` process and why it waits; `held` once granted), reported by `pool probe` and
  `pool status`, and a grant is a `reserved` event.
  **All or nothing.** A request holds nothing while it waits (measured 2026-11-25: two queued `gpus:2` requests each
  took one device as devices freed one at a time, then each waited for the other forever). It watches the helper's
  `--status --json` until everything it wants is free (not held, not wanted by a ticket already queued there, not
  listed by another live reservation), then takes each with a zero-wait hold (`--timeout 0`); if any is not granted,
  the ones taken are released at once and it watches again. The pick, the takes and the commit run under an flock on
  `_pool/acquire.lock`, so two requests never interleave their takes. Requests keep a fair order like the helper's
  queue: one does not try while an earlier request still waiting on the host wants any of the same (`gpus:N`
  overlaps every GPU request). A helper exit other than 75 (busy) is final. `pool reserve` prints
  `RESERVE-WAITING <id> ...` to stderr when it has to wait, with the cancel command.
  **Order.** A request's place in line is its record's `queued_ts` (the time it was filed), ties by id
  (`ahead_of`, `queue`); `pool status` shows each live waiting request's `position` (from `report`, so a peer's too).
  `shoal pool move <id> (--after <id2> | --before <id2> | --first | --last) [--note] [--by]`, run on the host the
  request waits on, gives it a new `queued_ts` between its new neighbours' (behind the last: between that one's and
  now, so a request filed later still comes after it; a later key that ties is nudged up), under `acquire.lock` and
  then the reservations lock, so no pick, take or commit is under way while it moves. It records `moved` (when, by,
  how, note) in the record and a `reservation-moved` event in the moved request's owner's telemetry and in each
  owner whose request it passed, and prints the new line. It refuses a held reservation, a request being cancelled
  or whose `pool reserve` is gone, an id not recorded on this host, and a move relative to a request it does not
  overlap (or `--first`/`--last` with no overlapping request): between those the order decides nothing. A waiting
  `pool reserve` takes its own `queued_ts` from the file at every poll and checks `ahead_of` again under
  `acquire.lock` before it picks, so a move holds from its next look without a restart, and a move just before a
  grant is honoured (measured 2026-12-06: reordering a host's queue meant `pool release` of a waiting request and a
  re-file, which ends its `pool reserve` with `RESERVE-CANCELLED` and so the launcher chained on it). The CLI has no
  permission model: the operator seat reorders, and roles are told never to move another role's request.
  **One device, one reservation.** The pick skips every device another live reservation lists, even when the helper
  reports it free, and the grant is committed under the reservations lock only when no other live record names one
  of its devices or `cpu-heavy`, so a second request for a held device waits (or times out), whichever role asks.
  Before granting a waiting reservation on a host, `_gpu_proc_guard` reads compute processes on the picked cards
  (`resource_usage.gpu_processes`: `nvidia-smi --query-compute-apps` for NVIDIA, KFD proc sysfs and DRM fdinfo for
  AMD). If a process using more than 1 GiB belongs to another role than the one being granted (its unit, its
  session, or the job of the reservation that just ended on that card, `_pool/last-ended.json`), the grant is held, `pool status`
  names which process of whom it waits for, and that owner is told once through the reservation message path. The
  hold lasts at most 10 minutes per process (`GPU_PROC_HOLD_S`); then the grant proceeds and says the process is
  still there (`granted_with_procs`). Unattributed processes and unreadable cards never hold a grant, CI leases and
  grants are untouched, and no process is ever killed.
  Each hold runs in its own `systemd-run --user --scope` where a user manager is reachable (`SHOAL_HOLD_SCOPE=0`
  turns it off): measured 2026-11-25, a hold taken from inside a launcher job unit died with that unit seconds
  later, the reservation was dropped as "holder gone" while its research job ran on, and the next reservation was
  granted the same device. A research job placed in a reservation is recorded in it (`pool attach`).
  **Ending.** `shoal pool release <id> [--host H]` releases it; on a request still waiting it cancels it (its `pool
  reserve` exits `RESERVE-CANCELLED`, rc 3, so a launcher chained on it stops) and leaves nothing behind; it also
  stops a request an older copy of this code was taking (its `holds/<id>.pending` marker and `holds/<id>-*.pid`
  holds). A reservation also ends at `--until` (a time passed, or the owner's job of that name ended on H after the
  grant), checked by the sweep (`pool_reserve.expire`, below), and is dropped when its holder died. A job
  ends when it writes an exit code, or when its unit's `ExecStopPost` writes the unit result with no exit code (a
  `job stop` or an OOM kill ends the wrapper before it writes one: measured 2026-12-02, research jobs stopped with
  `job stop` left their `--until job:` reservations held for up to an hour with a `success killed TERM` result and
  no exit file, five times on two pool hosts, so the owner's next request queued behind its own hold). Both files
  are read in this shoal's state dir and in `~/shoal-jobs` (a job started on H over ssh writes there), and a file
  present at the grant (`rc_marks`, its mtime) counts only once rewritten, so an earlier run of the same name never
  ends it; a record granted before result files were marked counts a result file only if it is newer than the grant.
  A job the sweep saw running since the grant (`job_seen`) whose unit is then gone with neither file (its user
  manager died, every process killed) ends 120 s after the sweep first found it so (`job_gone_since`); a job not
  started since the grant, or one whose unit state the user manager did not answer, is never gone. `job stop` of a job placed in a reservation names it and how to release it
  at once. Either way, while a job placed in it
  (its `job:<name>`, or one attached) is still running on H, it is kept (`kept` in the record, a
  `reservation-kept` event) and a lost hold is taken again where it can be, until that job ends. A waiting request
  whose `pool reserve` is gone is dropped: its owner gets a `reservation-lost` event and a line of mail, and the same
  request filed again within 30 min (same owner, same `--resources`) takes the old place in line, once
  (`_pool/lost-requests.json`). A `pool reserve` started from a Claude session first moves itself out of the daemon's
  unit into `shoal-reserve-<role>-<pid>.scope` (`watch_scope.move_request`), because a direct wake stops and resumes
  that session and ended every request waiting in its cgroup; under `nohup` it ignores a hangup. A command chained
  behind it in the session's shell still ends with the session, so a role waits on `resv:<id>`.
  **Extending.** `shoal pool extend <id> --until <ISO|job:NAME> [--host H] [--note] [--by] [--force]` gives a held
  reservation a later end in place: same id, holds and placed jobs (measured 2026-12-24: a holder whose scripts name
  the id could not take a new reservation instead). It writes the new `until`, takes the `rc_marks` again (so an exit
  file that already stands does not end a `job:` target) and records `extended` (when, by, the end it had, note), under
  `acquire.lock` and the reservations lock. The sweep releases only the grant and end it decided on
  (`release(seen=)`), so an extension that comes while a sweep is about to end the reservation stands. Refused: a
  request not granted yet, a holder that is gone, an earlier time, a `--by` (default `$SHOAL_SLUG`) that is another
  role, and, while another owner's request waiting on the host wants any of what it holds, everyone but the operator
  (`user` or `ext:<label>`) with `--force`. The owner, and each owner it was forced past, gets a
  `reservation-extended` event.
  A request whose record vanished while it waits (an older `expire`, in a `resources watch` started before an upgrade,
  drops a record with no holds) writes it back. A record written
  before states existed reads as `held`, so reservations standing at an upgrade carry on unchanged.
  **Who sweeps.** The sweep runs in H's `resources watch` sample (every `--interval`, 15 s), in `pool status` (this
  host's, before it reads) and `pool expire` (by hand; `pool probe --expire` too), and in a waiting `pool reserve`
  for the reservations that block it only. A `pool probe` reads (measured 2026-12-04: every probe, a peer's included,
  and every `pool reserve` swept the whole file, so many processes swept at once, and the double grant described in
  `pool_reserve.expire` involved one of them). So a reservation whose `--until` passed can read as standing for up to
  one sampler interval: the planner then counts its device as reserved a little longer, which is the safe side, and
  `job run --class research` refuses a reservation whose `--until` time has passed rather than place new work in it.
  A waiting request's own sweep (`only` the held reservations listing a device it wants, any GPU for `gpus:N`, or
  `cpu-heavy`; at once and then every 30 s) frees a due reservation's device even on a host whose sampler is not
  running; it never drops a waiting request (only the sampler, `pool status` and `pool expire` do) and does not tick
  the agent rotation (`pool reserve` does). `pool status` sweeps this host only: a peer's reservations are shown as
  its own sampler last swept them.
  The planner takes reserved devices and a reserved `cpu-heavy` out of what a
  CI job may use: a host whose fitting GPUs are all reserved is ineligible, a whole-host request is
  ineligible on a host with any reservation, a CI job wrapped for such a host only sees the unreserved
  fitting devices (`GPU_LEASE_DEVICES`), and a queued job whose host a reservation took is moved when
  another host can run it. CI never queues behind a research hold. A `research` job placed with
  `--place` must run inside a granted reservation its role owns (`--reservation <id>` picks one of several),
  on that host, with no lease of its own and only the reservation's devices visible
  (`CUDA_VISIBLE_DEVICES` for NVIDIA, `ROCR_VISIBLE_DEVICES` for AMD; the other vendor's selector, and
  `HIP_VISIBLE_DEVICES` beside ROCR, are unset, never set empty: ROCm PyTorch reads an empty
  `CUDA_VISIBLE_DEVICES` and sees no device); without one it is refused, and
  it never moves. A job without `--place` that names a reservation (here or with `--on`) is checked the same way: it is refused
  unless its role holds that reservation, granted and live, on the job's host, and is recorded in it. How it starts does
  not change (no staging, and its own command picks the devices). An empty `--reservation ""` is an error.
- **Azure agent rotation** (`shoal/agent_rotation.py`, `[azure_agent]` in the host config; on wherever
  `azure_org` is set). An Azure Pipelines self-hosted agent on a reserved host is outside the planner: its
  GPU job takes the host's leases itself and would wait on the reserved device until its lease budget ran
  out (measured 2026-11-20 and 2026-11-21: two pull request gates failed that way behind an overnight
  reservation). Azure admits a GPU job by demands on the agent's user capabilities, so while any
  reservation stands on the host (or is still taking its holds) shoal removes the configured user
  capabilities (`capabilities`, default `ci-any-vendor`: the job class an any-vendor gate demands) from the
  host's agent (named after the host, `name` overrides) and any-vendor jobs go to the other agent. Every
  reservation counts, a GPU or cpu-heavy one: a whole-server job (`--gpus all --cpu-heavy`) and a
  multi-device stage wait on any of them. What was removed is written with its value to
  `<data_root>/_pool/agent-rotation.json` before Azure is asked, and when the last reservation ends
  (release, `--until`, a holder that died, a reservation that failed to take its holds) exactly those
  capabilities are put back with those values, each only where it is still absent (a value set meanwhile
  wins). Only an agent the record names is ever restored. The state is level-triggered: every `resources watch`
  sample (and `pool status`, `pool expire`) compares "a reservation stands" with the record, so a crash between the
  record and Azure, or a refused change, is put right on a later tick (retried every 5 min; a reservation
  or release acts at once). The last enabled agent with those capabilities stays in rotation, since jobs
  demanding them would then fail at once instead of waiting.
  **Swap.** When every pool host whose agent shoal manages holds a reservation, that last agent should be
  the one whose host still has the most usable free CI capacity, not whichever reserved last (measured
  2026-11-21: one host had reserved one of its two 32 GB GPUs and left rotation; the other then reserved
  its 24 GB GPU, leaving an 8 GB card, and was kept in as the last agent, so a build needing one large GPU
  waited there while a 32 GB GPU sat free; the operator swapped them by hand). Hosts are ranked by
  (unreserved GPUs of at least `large_gpu_gib`, default 16; cpu-heavy unreserved; unreserved GPUs), in
  that order; a whole-server job cannot run on a reserved host either way. Each host changes only its own
  agent and runs its own reconcile, so they agree by computing the same choice from the same views: the
  `resources watch` tick (never another sweep's tick, so a host's sweep never probes a peer that sweeps) reads the
  other pool hosts' `pool probe` over their routes every 2 min while a reservation stands here and records
  them; any tick within 10 min uses that record. The chosen host, if out of rotation, puts back what it
  removed although its reservation stands (`kept IN rotation while reserved (swap)` in `pool status`);
  the host kept only by the last-agent guard then leaves on its next try (within 5 min) because another
  agent has the capabilities again, and its waiting build is re-queued as usual. The agent already in
  rotation keeps its place unless another host ranks strictly higher, so a VRAM difference alone (24 GB
  against 32 GB, both large) never swaps and repeated ticks never flap; among hosts that rank equal and
  are both in, the larger free GPU and then the name decide, the same on every host. The rule changes
  nothing when a host holds no reservation (the reserved ones leave, as before), when a peer's probe
  failed or is stale (a host kept in by the swap stays in), when an enabled agent with the capabilities
  belongs to no pool host whose agent shoal manages, or with `swap = false`. Its limits: the views are a
  few minutes old, so a choice made just as a reservation starts or ends can leave both reserved agents
  in rotation for one refresh; and a host learns its peers only over `[hosts.*]` routes, so each GPU host
  needs a route to the other. `ci-vendor-marked` is not removed by
  default: a vendor-pinned leg can run nowhere else, a short reservation can end inside its lease budget,
  and on a host whose stages can use an unreserved device it still passes; listing it in `capabilities`
  makes such a leg fail at once ("no agent matches demands") instead.
  **Re-queue.** A build waiting in the host's lease queue for something a reservation holds (its waiter
  label carries the build id: `waiter_pattern`, default `azure-[<tag>-]<id>`), running on this agent, is
  cancelled at its stage and the stage retried (`PATCH build/builds/<id>/stages/<stage>`, state `cancel`
  then `retry` once the stage completes), so the same build (pull request status, reason, parameters) is
  assigned again by its demands; a stage that cannot be cancelled is cancelled with its build. Only when
  the agent no longer meets the job's demands and another enabled agent does; a vendor-pinned job, one
  under `requeue = false`, or any while the agent is not out of rotation is left to wait. A build whose
  cancel was sent is followed up on every tick whatever the reservations and the rotation are by then, with
  no lease helper needed: its stage is retried once it reads completed, or after 15 min it is recorded
  cancelled and its owner told to rerun it. The record outlives the out-of-rotation period with the
  reservations it was cancelled for, so the owner is still told after they end (measured 2026-11-21: a
  reservation released 15 s after a stage cancel dropped the record, and the build stayed cancelled until
  the operator retried it by hand). Each build is
  handled once per out-of-rotation period, and its owners (roles on this host whose wait target names
  `az-build:<id>`, else `user` of the reservation's shoal) get a ledger message (`ci-requeued`,
  `ci-cancelled` when the retry failed, `ci-blocked` when it was left) and the reservation's shoal a
  telemetry event. **Credential.** A 0600 PAT file (`pat`, default `~/.config/shoal/azure-agent-pat`,
  env `SHOAL_AZURE_AGENT_PAT`) with Agent Pools (Read & manage) and Build (Read & execute); the token is
  never printed or logged. When it is missing or refused the reservation still succeeds, the record says
  the agent was NOT taken out of rotation, and `pool reserve`, `pool status` and `doctor` say so; a
  waiting build is then only reported. The log is `<data_root>/_pool/agent-rotation.jsonl`.
- **Queue transfer** (`features.placement`, off by default; `--place` works without it). While a
  placed job is still queued for its lease, its `job wait` (one per job holds a supervisor lock; re-armed
  copies only wait) re-plans every `interval_s` with this host's other queued placed jobs. On advice
  (another fresh, compatible host would start it sooner by more than the margin, staging included, and
  it has moved fewer than `max_moves` times) it takes the start claim where the job waits (so it can
  never start there), stops that unit (TERM ends the waiting lease request, which removes its ticket),
  restages and resubmits on the target with the original submit time kept, records a `moved` event and
  follows the job there. A job whose claim is already taken is running and never moves. `shoal pool
  status` shows each host's capacity, holders, queue and predicted drain; `shoal pool plan` shows the
  plan and the transfers it would advise, and never moves a job itself.

### Idle-GPU watch (`shoal gpu-watch`)

Motivating incident: one host's two GPUs sat idle for about four hours while another role's reservation waited ten
hours for a different host's cards, and nothing noticed. The pool grants reservations per host and the quorum's
`capacity-freed` wake fires only on a freeing event, so GPUs that never get taken, or that a lease holds while its
job is dead or never launched, are invisible to both. `shoal gpu-watch` (`shoal/gpu_watch.py`) is an opt-in watch
for periods when a long queue of GPU work is expected:

```
shoal gpu-watch on --shoal <id> [--gpus all|<uuid>,...] [--idle-min 10] [--model-min 20] [--wake-grace-min 30]
                   [--escalate-grace-min 30] [--recheck-min 120] [--lead-min 20] [--for 12h|always | --until ISO] [--notify <lead role>]
                   [--work-list PATH] [--no-wake] [--name NAME]
shoal gpu-watch off [--name NAME | --all]     shoal gpu-watch status [--json]     shoal gpu-watch tick [--dry-run]
shoal gpu-watch report [--days 7] [--within-min 30] [--json]
```

`on` arms a set of THIS host's GPUs for one shoal and writes the `shoal-gpu-watch` user timer (every 2 minutes,
`gpu-watch tick`) if it is missing; `off` disarms, and removes the timer once nothing is armed. A set past its
`--until` (default: 12 hours from arming) disarms itself on the next tick and tells the operator once; `--for always`
stays armed until `off`. The armed sets
and an append-only log of everything the watch did are host state under `<data_root>/_gpu_watch/` (`sets.json`,
`log.jsonl`). `status` shows per set: armed by and at, until, idle since, the episode's last step, holders, the last
verdict, and today's counts and spend per model. `tick --dry-run` prints what it would do and sends nothing, calls no
model and saves no state.

**Idle.** From this host's own `resource_sample` records (`resources watch`, every 15 s, under
`<data_root>/_resources/<host>/`): every sample in the last `--idle-min` shows the GPU under 5% utilization and 1 GiB of
VRAM (a missing utilization is never read as idle, except on a card whose `runtime_status` is `suspended`: amdgpu
refuses to read the busy counter of a sleeping card, and a sleeping card runs nothing, so it counts as idle, as it does
for placement), and the samples cover the whole window. A GPU a lease or
reservation holds counts as idle only when the same holder held it through the window, so a job that just got its
lease is not flagged while it loads, and a change of holder ends the episode (`lease-changed`). **Held but idle is a
primary failure mode** (the holder's job died, or it reserved and never launched): held GPUs go through the same
ladder as unheld ones, with the holder's role as the first target. Only a maintenance window (`maintenance.read_local`)
skips the watch and ends an episode; missing or stale samples (none for 3 minutes) skip a tick, logged once, and
leave the episode as it is. Busy is per GPU (2 consecutive busy samples; a single busy sample is a blip that changes
nothing): a GPU of the episode that gets busy leaves it (`gpu-busy` in the log) and the rest stay on the ladder, the
episode ends `busy` only when every GPU in it is busy, and a busy GPU outside the episode never hides an idle one
beside it (an `all` set on a host whose second card runs a job still sees the idle card).

**The work list.** The facts say what each role waits on, not what GPU work is left, so a model that reads them alone finds
every waiting role legitimately blocked: 204 evaluations in a week of real use led to no mail and no wake while cards sat
idle. `--work-list PATH` names a text file the lead keeps, ranked, one entry a line: owner, GPUs it needs, size, ready or
what it waits on. It is read anew for each evaluation, a change to it is a new fact, and the
model is given a compact form: links reduced to their words, a table cell shortened to 200 characters and any other line to
400, then its first 24,000 characters in whole lines, with the number of lines left out. `on` and `status` say so when lines
are left out, so keep open entries at the top and finished ones below. The model then wakes the owner of the highest ready entry that fits the idle GPUs. A list that does not read is said to the
model, never taken as empty. Arm GPUs that some work needs together as one set: the model sees only its own set's idle cards.

**The ladder.** No assumed backoff: each step is driven by how long the set has been idle and by whether the facts
changed. Thresholds are `[gpu_watch]` defaults that `on` flags override per set.

| step | when | what | model | wakes |
| --- | --- | --- | --- | --- |
| L1 | idle >= `idle_min` (10) | facts: pool reservations on every pool host (`pool_cli.gather`, cached 20 s), the armed shoal's role table (state, wait target, blocker, active and next items, asks, parked, last ledger event), offline mode. A factual mail where tier 1 can say something specific: the role holding an idle GPU (a reservation on this host naming the device, or a job unit `shoal-<id>-<role>-...`), the owner of a reservation WAITING on another host that the unheld idle GPUs fit (count, vendor, VRAM). The operator's note also lists the plans queued for the idle GPUs | no | no |
| L2 | idle >= `model_min` (20) | one model evaluation over the facts, which include `queued_plans`: GPU work already queued for the set's GPUs (pool requests waiting on this host, and the lease provider's queue here, each with its role, GPUs, place in line, waiting since and expected start when known), so a card spoken for does not read as every lane blocked; `nudge`, `wake` (or a nudge with `"runnable": true`) or `ask_lead` is one async mail to the named role or the `--notify` lead. When pool requests waiting here will take every idle GPU soon (expected start, or with none known time waited, within `plan_soon_min`, 60), the verdict is `none` (tier `1 (queued plan)`) with no model call | yes, unless a queued plan covers the GPUs | no |
| L3 | `wake_grace_min` (30) after an L2 `wake` verdict was mailed | wake that role (`health.request_wake`, condition `gpu-idle`) if it wrote nothing to the ledger since the mail, the GPUs are still idle and its session is not proven mid-turn (`health.session_between_turns`) | no | one per role per episode, `wakes_day` (2) per set |
| LL | `lead_min` (0: off) and longer, GPUs that nobody holds, no queued plan that will take them, and not within `wake_grace_min` of the first role the model named in this episode (a later verdict does not restart that grace) | wake the `--notify` lead (`health.request_wake`), whatever the model said, `none` and `unjudged` included; again every `recheck_min` while it lasts, at most 6 a day per set; not mid-turn | no | the lead |
| L4 | `escalate_grace_min` (30) after the wake, or after an L2 verdict other than `none` (`unjudged` included) when no wake applies, or after an LL wake | one `GPU-WATCH ESCALATE:` request to the operator | no | the operator, once per episode |

LL exists because a `none` used to end the matter (measured 2026-12-28: the lead's work list said that an empty card is no
fault, about fifty evaluations of a day answered `none`, and four GPUs were busy 4 to 46% of it). The model is also told
that such a remark is no reason for `none` (`LIST_RULE`, with a lead and a work list armed).

Any other wake happens only AFTER a model evaluation said one role has GPU work it can run now, that role was
mailed and given the grace, and it did nothing: never on idle time alone. A role mid-turn holds the wake (it is
working); past the wake and escalation graces together the wake is dropped and the escalation goes ahead.
`--no-wake` turns L3 off.

**Re-evaluation by fingerprint.** After L1 the facts are re-read at most every 10 minutes. Their fingerprint decides
whether L2 runs again, and it is deliberately coarse: the set's GPU holders (which unit or role holds which GPU) and
each role's lane state (working, waiting or idle, the kind of wait, the kind of wait target such as `gh-run` or
`lease` but not its id, the blocker, and the parked flag). Heartbeat times, last-event times, counters, the active and
next items' text and the pool's reservations elsewhere are left out: a fingerprint that moved with every turn spent a
day's model-call cap by 03:00Z and left two idle cards unwatched for the rest of that day. The same fingerprint means
no new model call, until `recheck_min` (120) passes or the queued plans that cover the idle GPUs change (a plan
cancelled or granted elsewhere sends the next facts read to the model). So a `none` verdict (the roles are
legitimately blocked, or the cards are spoken for) costs nothing more until something changes. Mail is keyed by
(role, fingerprint) within an episode, so one role never gets the same finding twice.

**The model and its spend.** `matcher.call_opencode` (one session on the OpenChamber-run opencode server, deleted
afterwards) with the facts as JSON and instructions; it also hands back the reply's own `cost` and `tokens` when the
route reports them. `[gpu_watch] model` (default `opencode-go/muse-spark-1.3-contributor`, a paid model) is used until
today's paid budget for the set is spent: `paid_budget_usd_day` (0.50) when the route reports cost, else
`paid_budget_calls_day` (10) calls. Then `free_model` (default `opencode-go/muse-ember-1.1-free`, which the operator
keeps current) runs for the rest of the UTC day; it is also the paid model's fallback on a failed call. Each switch is
logged (`model-switch`). When the free model's call fails, or its reply is no valid verdict, the same evaluation goes on to
each `[gpu_watch] free_fallbacks` entry that is known to be free (`gpu_watch.free_models`): a free tier refuses calls for
hours once its usage limit is reached (measured 2026-12-25 to 27: two gaps of 1.6 and 10.3 h, each after about 100 calls of
a day, every verdict `unjudged`). The refusal is read from the session's own messages (`matcher.refusal`: `session send`
reports only `idle`), and the account's free usage limit is a kind of its own (`matcher.Limited`, with the end the provider
names): it is one limit for all free models, so no other is asked, none is asked again before it ends (`free-limit.json`
in the watch's state dir; an hour when no end is named, a day at most), the evaluation runs again when it ends, and an
escalation waits for that verdict when the limit ends within 90 minutes of the last step. Any other failed call changes nothing for the next evaluation, which starts with `free_model`
again. At most `model_calls_day` (8) calls per set per day, every route tried counting.

A free model does not stay free (`opencode-go/muse-ember-1.1-free` stops being free on 2026-12-15, time of day
unknown, and may stay listed). So before each call on the free tier the model is checked by `matcher.free_replacement`
with three cheap signals, in order: a configured end date (`[gpu_watch] free_until`, a map of model id to
`YYYY-MM-DD`, default `{"opencode-go/muse-ember-1.1-free" = "2026-12-15"}`: the model counts as not free from 00:00Z
that day unless the operator removes or moves the entry; a `free_until` table in the host config replaces the default
map); the id still being listed by `opencode models` (the listing is cached for 6 hours under
`<data_root>/_gpu_watch/opencode_models.json`); and, for an `opencode/` id only, the Zen pricing table (fetched only
then, cached 6 hours in `free_pricing.json`; the table does not cover `opencode-go/` ids and `opencode models` reports
no price). A listed id with a `-free` suffix and no end date passed counts as free. A failed listing or fetch falls
back to its cache, whatever its age, and never blocks. A model that fails a check is not called: the first candidate
that passes the same checks replaces it, in `[gpu_watch] free_fallbacks` order, then the listed `-free` ids, then the
table's free rows (as `opencode/<name>`). The switch is recorded in `<data_root>/_gpu_watch/models.json` (later ticks
use the replacement until `free_model` in the host config names another model), logged (`free-model-replaced`), and
the operator told once with an async `GPU-WATCH:` note naming the old and new model and why, so they can update
`free_model`. With no free replacement the free tier is skipped (`free-model-none`, said once per model) and the L2
verdict is `unjudged`. A model the signals cannot place (no `-free` suffix, no table row) is unknown and still
called. `matcher.free_replacement` takes the model, a preference list, the end-date map and cache paths, so other
free-model users (the matcher) can call it too. `opencode` is looked up on PATH, then the configured tool PATH, then
`~/.opencode/bin/opencode` (`matcher.opencode_bin`), since a systemd unit's PATH lacks it. `opencode models` runs at
most once per 6 hours per host for this. The reply
must be one JSON object `{"verdict": "none"|"nudge"|"wake"|"ask_lead", "role", "reason", "message"}`, validated
strictly (an unknown verdict, a nudge or wake to a slug that is not a role, an `ask_lead` with no `--notify` role, a
missing message). A host without the CLI can name a pool host that has it, `[gpu_watch] model_host`: the call then runs
there (`gpu-watch ask`, the prompt on stdin, over the host's route). A refused reply, no route (a host without the CLI) or the daily call cap gives the verdict `unjudged`:
no mail, but L4 applies after its grace unless a later evaluation says `none`, since an evaluation that did not happen says
nothing about whether the GPUs have work. The cap reached in an episode a model has already judged is no new verdict: the last
one stands, with no note, until the next day's calls. Nothing beyond the facts bundle is sent.

**Messages.** Role mail is a plain ledger `msg` from the system writer, kind `info`, prefixed `GPU-IDLE:`, never
`--wake`. Under `features.workwake` the role's watcher treats it as mail (`ledger_watch.actionable` wakes only for a
user `--wake` msg, a peer's ack-requested request, or mail from the holder of a session-blocked wait, none of which a
system msg is), so the role reads it at its next boundary at no extra turn. Without workwake every msg wakes its role,
so the watch mails no role at all in such a shoal (as `offline off` does): `on` says so, and the operator note names
what would have been sent. Every report to the operator is an async `msg` to `user`, kind `info`, prefixed
`GPU-WATCH:` (one at L1, one per L2 evaluation, the expiry), which the operator's seat watcher does not wake on and
which never goes to a page channel. The only exception is the L4 escalation: kind `request`, prefixed `GPU-WATCH
ESCALATE:`, also delivered to the spec's page channels (`health.deliver_page`) while the maintainer is online, and
left as a ledger message read on return while offline, as `health.page_user` defers its pages. Per set per UTC day
at most `role_msgs_day` (3) role mails.

**Why wakes are late and rare.** A wake costs a turn that re-reads the role's whole context (200k to 500k tokens
cold), far more than a few idle GPU minutes are worth, and a role that is legitimately blocked gains nothing from it.
Mail costs nothing until the role's next boundary. So the ladder spends in order of cost: facts, then a capped model
call (paid only within a daily budget), then mail, and a wake only when a model evaluation found runnable work that
the mailed role left alone for the grace.

**Measurement.** The log records each episode's start (idle since, GPUs, holders), every step (type, target, model,
each call's cost and tokens, the woken role's context size from `context.tokens`) and its end (outcome: `busy`,
`lease-changed`, `maintenance`, `expired`, `disarmed`, `re-armed`; idle minutes; the last step and the minutes since
it; the last verdict, `none` reading as legitimately blocked). `shoal gpu-watch report` sums them: per step type, how
often the set got busy within `--within-min` (30) of it and the median minutes from the step to busy; outcomes; idle
minutes per episode; model calls, failures, cost and tokens per model; wakes and the context they re-read. The
thresholds above are starting values, meant to be tuned from these reports (a step rarely followed by busy GPUs is a
cost to cut; a long time to busy after L1 argues for an earlier L2).

## 7. Health quorum (`health`)

Two identical timers run `shoal health`, `health-a` at `*:0/5` and `health-b` at `*:2/5`, sharing
one state file under a lock so whichever runs first acts. Each run ticks and checks its peer's
tick, and pages the maintainer once if the peer is silent past 15 minutes. It replaces the
heartbeat daemon.

A condition instance is keyed by its evidence (offer id, dead pid, target, last boundary). Each
run takes at most one step per instance, and a cleared condition resets its ladder. While a
restart of a role runs (it holds `context-restart-<slug>.lock`), `request_wake` wakes nothing: the spec still names the
old session, and a wake would resume it beside the new one (measured 2026-12-16: one run started a context restart and
sent an `unacked-work` wake 2 s later, and two sessions held the role). The new session reads the ledger at its start.
An automatic restart or a handoff names the session it was decided for (`restart --replacing <session>`): when the detached
restart runs and the role no longer holds it, nothing starts, so a role parked in between stays parked (measured
2026-12-25: a pending context handover relaunched a role 11 s after its park, recorded as an unpark by the maintainer).

| condition | evidence | ladder (minutes) |
| --- | --- | --- |
| `unacked-work` | an unacknowledged operational request in any status, an offer to an idle role, a `--now` offer, or an outstanding wake request | wake 10, wake 30, page 60 (no page for a role's request whose recipient has written to its sender since, unlinked) |
| `wait-resolved` | a checkable wait target is no longer pending, or every reservation a research wait on a `time:` target names in its holder has ended (`state.named_ended`); a `job:` wait whose job ended while the role's other jobs run here names them (`jobs.running_siblings`), so the role re-points its wait | wake 15, restart 60 |
| `capacity-freed` | a role in a GPU wait, and a device another role's reservation, a lease holder or a queued ticket held at the last run is free now on a pool host where enough stand free for its need, counting only cards as large as those on the host its own request waits on (§6, "GPU capacity freed elsewhere"); not for a role whose named reservations are all its own and granted, nor for a holder this wait was already told of on that host; keyed by role and freeing event, live while a freed device stays free; not held by `wake_gap_min` | wake at sighting, once |
| `grant-idle` | a held pool reservation of a waiting or idle role whose GPUs were all idle in every reading since the grant (§6, "A granted reservation nobody uses"); not when its wait target is that request; keyed by reservation; not held by `wake_gap_min` | wake 4 min after the grant (10 while it waits on a job), once |
| `wait-validity` | any CI, lease or job wait (not `upstream`, and under wait discipline not one whose target is confirmed pending), every `validity_wake_min` (default 90); the ladder is keyed by the target, so re-declaring the same wait keeps escalating | wake, wake, restart, one interval apart |
| `lease-orphan` (when `watch_leases` is on) | a lease its provider marks `orphan` (the holder's owner is gone, such as an abandoned CI build whose container still holds the lock), one per holder, counted from when the owner ended; the provider's reaper had its window | page 30 |

The `restart` step of `wait-resolved` and `wait-validity` (`RESTART_NOT_PAGE`) hands a role that slept through its
wakes to a fresh session at its recorded wait, as `context_restart` does; it is held while the session is mid-turn,
and a failure of it is retried as below.
| `watcher-dead` | the `ledger-watch` pid is gone and the session is between turns, and (`lazy_rearm`) the role is active or has work its watcher would deliver, or its watcher is detached (a re-arm costs no turn) | wake 10 (a detached watcher: re-armed by the quorum instead; for a role with nothing to do, no wake at all), page 40 |
| `restart-retry` | a restart that failed (below) whose Claude session is not running, and no other restarting condition of the role raised this run | restart, once its backoff has passed |
| `harness-missing` | a harness CLI this host's roles need resolves nowhere (`config.harness_missing`), one per CLI | page 30 |
| `job-throttled` | a job of the group on this host whose own cgroup's `full` memory pressure averages 50% or more over 60 s (`jobs.throttled_jobs`), one per job run; a WARN line when first seen | page 30 |
| `claude-daemon` | a Claude account the group's roles use on this host whose daemon, or a session of it, carries a Herdr terminal's `HC_SCOPE` (`claude_daemon.exposure`), one per account and daemon | page 10 |
| `spend-check` | once yesterday's UTC snapshot exists, compare local roles with the previous seven calendar days. A metric needs three measured days. Cost per call, first context or a SHOAL coordination share (by 5 points of the role's cost at least) must exceed its median by `features.health.spend_creep_pct` (25%), or cost per active session-hour must exceed its median by 50%. `features.health.spend_check` defaults on | one note per host and day to the first operator seat, with all crossing roles, current and median values, and the driver. A note wakes no session |
| `usage-news` | a provider's usage answer changed its shape on this host, or the worth of a Claude point moved (`health.usage_news`, "What a point is worth" below) | one note to each operator seat, not repeated when another host said the same within three days. A note wakes no session |

**A failed restart stays due.** Every restart the quorum or `shoal handoff` runs (`context_restart`) first resolves
each harness CLI it needs (the old provider's for a Claude stop, the new provider's for the launch) and waits for one
that is missing, up to `backends.LAUNCH_WAIT_S` (60 s), looking again every 5 s, before anything stops: an update
replaces the binary and its link (measured 2026-11-25: a context restart failed with `[Errno 2] No such file or
directory: '<nvm>/bin/claude'` during a Claude Code update, the condition vanished with the listing, nothing tried
again, and the role reached twice its limit; an hour later a handoff stopped its role's session, then failed on the
same, leaving it with none). A stop interrupted that way is done once more after the CLI is back (a stop is
idempotent), so the launch still follows. Whatever fails is recorded on the role (`/tmp/<id>/context-restart-<slug>.json`:
the session it replaces, the restart's arguments, the failures in a row, the first, the last error, the next try),
and so is each launch; a launched restart that ends with the spec still naming the old session failed too, with the
line its log ends on (`restart_retries`). The ladder keeps its restart step: the next try waits 5, 10, 20, then every
30 minutes (`RESTART_BACKOFF_MIN`), any of the role's restarting conditions is held until then ("held (its restart
failed 2x in a row (last: ...); next try from 02:10Z)"), and after `RESTART_FAIL_PAGE` (3) failures in a row the
maintainer is paged once with the error and the log. When the role's condition is not raised (its Claude session was
stopped, or the listing that proves a quiet boundary failed), `restart-retry` tries the same restart again, which
relaunches the role from its start doc; a session listed as running is left to its own conditions, so no turn is cut
off. The record goes once the spec names a new session ("recovered: session <new> replaced <old> after N failed
attempt(s)"). A restart already under way (the role's restart lock) is not a failure.
| `wakes-held` | the role's live watcher holds new events for an interactive client attached to its exec session (`codex resume`, `muse resume`: a native view opened from the role's card and left open), as its sidecar records; keyed by the hold, so one page per hold. While it holds, the role's other ladders hold too (below). While the maintainer is offline, a card's client is ended at 60 (`detach_cards`, below) | page 30 (`ATTACHED_PAGE_MIN`) |
| `question-attached` | the maintainer is offline and the role's live watcher holds events at a Claude open question while a `claude attach` client is attached to the session (the watcher records it: `held_pid`, `held_pid_since`), for `features.health.question_attached_min` (default 10) since the watcher first saw that client; keyed by the client and the hold, so one page per hold. Detail: "held: client attached (pid N on <host>) with an open question; user offline", with the remedy `shoal detach --shoal <id> --slug <role>`. Paged to the operator seats `offline on --proxy` recorded (below), never detached from here | page 0, to the seats |
| `question-held` | the maintainer is offline and the role's live watcher has held events at a Claude open question with no client attached (`held_reason` `question`, no `held_pid`) for `features.health.question_held_min` (default 30) since its hold began; keyed by the hold, so one page per hold. Detail: "held: its session has sat at an open question for N min with no client attached; user offline", whether an answer is pending (`ledger_watch.pending_answers`: an `is_answer` msg its watcher has not delivered and its mail cursor does not cover, with `question_stays` when something keeps it), and the remedy: answer through the Asks path (`shoal msg --wake --text "re ask <n> [<id>] ..."`, the role's asks named), which the watcher delivers through the question, or attach and answer. Paged to the operator seats like `question-attached` | page 0, to the seats |
| `wakes-deferred` | the role's live watcher has held events for its Claude session's own background work (`deferred (background work in flight)`; the sidecar's `deferred_work_since`) for `features.health.deferred_work_min` (default 60). Detail: how long, how many events, and what Claude lists in flight, each task with shoal's own evidence (running, ended by its record, not verified: `backends.in_flight_text`). Online or offline; one page per episode, also when the role takes a turn in between (`defer_paged` in the health state). Never stops the session (below) | page 0, to the maintainer, or offline to the seats |
| `parked-live` | a role recorded as parked has, on this host, a running worker on the session it was parked with, a turn or client holding it (Codex, Muse, OpenCode), or a `ledger-watch` of its own; keyed by the park. Parked means no session, so this is work out of sight. An unpark under way has a watcher a moment before the spec says so, hence the grace | page 20 |
| `turn-ended-active` (`continuation`) | status `active`, session proven between turns | wake at `after_min`, wake 30 later, page 90 later |
| `checkout-stuck` (when `watch_checkouts` lists it) | a shared checkout has an operation left in progress, a local file differing from one its upstream changed, or commits on both sides; behind alone is not stuck | page 60 |
| `ledger-history` | since the last look lines were taken out of the ledger or changed, the branch was rewritten, or settings came by a push from elsewhere (home only; keyed by kind and branch tip, kept 24 h) | page 0 to the operator seat; a note when the settings that changed are none of `ledger_history.WEIGHTY` (a start doc, a folder, a role added, the features, the ledger) |
| `stale-active` (when `continuation` is off) | status `active`, no ledger write, session between turns | wake 90, page 180 |
| `wait-expired` (`waitdiscipline`) | a waiting status past its capped rescan | wake 0, wake 60, page 120 |
| `blocking-unscheduled` (`waitdiscipline`) | a peer's `session-blocked` wait names this role's item and the item is not in its queue (an item the peer holds itself never counts: it waits on this role, not on its queue; nor does one that is done, or that this role passed on since the peer recorded the wait: the peer's blocker is then stale, and the peer's to update) | wake 30, page 120 |
| `parked-work` | idle, or waiting on anything but `local-ci`, while a next item has no recorded blocker, or (`blockers`) only a stale one (not `fill=none`, not during a freeze); keyed by the items | wake 30, wake 90, page 180 |
| `blocker-resolved` (`blockers`) | as `parked-work`, for a next item whose `<role>:<repo#n>`, `upstream:`, `lease:` or own-run (`job:`, `gh-run:`, `az-build:`, `time:`) blocker cleared (not one that expired, not an `ask:`); keyed by item, blocker and when it was recorded: `queue` refuses to record a blocker that has cleared, so a new `since` means the role saw it pending again (a lease taken again, a build or run re-run under its id), and the same instance is woken at most once per `rewake_min`. Skipped, said once, when the role already has the news: the blocker is the target the role waits on (its waiter, the watcher's WAIT RESOLVED and `wait-resolved` cover that), the watcher delivered WAIT RESOLVED for it (its sidecar's `waitdone:` ids), or a `wait-resolved` wake named it (the quorum's `told`, kept `rewake_min`). Measured 2026-11-20..26: 165 such wakes, 59 naming the role's wait target; where one blocker cleared twice, it was mostly a re-run under one id that the role also waited on. A `time:` blocker the role set itself was the only one in 20 of the 165, so `time:` blockers are not held while offline; nor is the condition, since it needs only the role. The wake asks the role to look (mail, the item's notes) before starting: a cleared blocker is not by itself a go | wake at sighting, once; `parked-work` escalates if the role does nothing |
| `asks-on-return` | the maintainer came back (`user-offline` off, 3 min to 12 h ago) and a role holding asks (or waiting on the maintainer) has not written since; keyed by the return. `offline off` asks each other host to wake its own roles at once; this is the fallback when a host could not be reached; not held by the settle window | wake, once a return |
| `asks-unraised` | the maintainer is online and a role holds open asks while at a quiet boundary with no question open, 10 min after its last write (an ask recorded before a CI wait otherwise showed as needs-you with nothing to answer); keyed by its asks, so a new ask raises again. The wake keeps the role's recorded wait (no user-auth wait over it). Never for a headless role (Codex, Muse: no question tool; its asks are answered from the Asks view) | wake, again at 120 min |
| `hold-long` (`blockers`) | a `hold:` blocker kept past `hold_page_min` since it first blocked the item; keyed by item and first time | wake at sighting (convert it to an ask or a checkable blocker), page 240 later |
| `wait-chain` | a waiting role names a peer (`View.wait_chain`) that is itself neither active, nor waiting on a run of its own, nor waiting for a `time:` due within 2 h (within 12 h when the waiter's own `time:` ends at most 2 h after it: a wait timed to that check), nor (a Claude role on this host) in a running turn; keyed by the peer's state event, so a new stall is news again; `show` prints a `WAIT CHAIN` line | page the operator seat once both have stood 30 min, counted from the last thing the peer wrote or the time it waited for, if later, and again from each later write until the page is sent (measured 2026-12-15 to 12-18: 118 role-hours of waits on peers, 42 of them on a stalled peer) |

**Wakes held for a person at the session.** A detached watcher never delivers onto a person: it holds new events
while an interactive client is attached to an exec session (Codex, Muse: one owner per session), or while a Claude
session is at an open question, and delivers them at its first tick after. It records such a hold in its sidecar
(`held_since`, `held_reason` = `attached:<pid>` or `question`, `held_events`, `held_client`: the client's pid, its
`<harness> resume <thread>` and, when it runs under the role's observer, "opened from its card"), and clears it when
it delivers or nothing is held; a turn in flight is not recorded. `shoal next --peek` says it on its WATCH line
(`WATCH ledger-watch pid=<n> alive; holding 2 event(s) for an attached client pid <n> since 21:58Z; exit that client
...`), `shoal show` on the role's row (and `watcher:` line with `--slug`), `shoal status` on the watcher's line, and
the agents list as `wakes-held` (needs you). The quorum reads a hold only while the watcher and the client are alive.
For an attached client it pages once (`wakes-held`, after 30 min: "<role>: an interactive client (pid N, `codex
resume <thread>`, opened from its card) has held N wake(s) for M min; detach it (exit the client) so the watcher can
deliver"), and holds every other ladder of that role (not `watcher-dead` or the host and checkout conditions): a wake
from it would be held too, and its page would say "woken Nx without effect" of wakes that were never delivered
(measured 2026-11-22: a user offer sat 6 h behind a client opened from a card and left open, paged as just that). When
the client exits, each held ladder starts over from that moment, so it counts only wakes the role actually received.
An open question is the role's own ask, which the daily digest already carries, so it pages nothing of its own while
the maintainer is online (offline, a long one is paged to the seats: `question-held`, below); a page
that falls due while one holds the wakes says they wait undelivered at the question instead of "without effect".

**A client attached at an open question while the maintainer is offline (`question-attached`).** The maintainer's answer
goes through a Claude role's open question only while no `claude attach` client holds the session (below: the person
there answers in the chat). A card's view left open holds every answer for as long as it stays, and the maintainer keeps
a view per role open for days (measured 2026-12-05/06: a `shoal view` opened from another host held a role's answers for
9 h after `offline on`, and the operator seat's `msg --wake` answers with them; health showed only "unacked-work
step1:wake -> held (woken 12 min ago (gap 30))", nobody was paged, and the role's GPUs sat idle; ending the remote
`claude attach` let the watcher deliver within a minute). So:

- the watcher, holding at a question, records the attached client (`ledger_watch.note_question_client`: `held_pid`,
  `held_pid_since`, `held_client`, found by `detach.attached_clients`), and `next --peek`, `show` and `status` say it
  ("holding N event(s) at an open question since 21:58Z, a client attached (pid N)");
- health raises `question-attached` once the maintainer is offline and the client has been there
  `features.health.question_attached_min` (10 min): "held: client attached (pid N on <host>) with an open question; user
  offline", with the remedy. It is paged once a hold to the operator seats `offline on --proxy` recorded with the mode
  (`health.page_seats`: plain mail to each `ext:<label>`, which its mail watch reads, a wake for a seat saved on the
  role's host through `handoff_flow.wake_seat`, and the maintainer's return summary); with no seat recorded it is a
  maintainer page, deferred while offline. A wake step of another ladder held meanwhile names the client and the remedy;
- `shoal offline on` lists each role at an open question with a client attached, on each host (`detach.question_holds`),
  and detaches nothing: the person may be typing in it;
- `shoal detach --shoal <id> --slug <role> [--dry-run]` (detach.py) ends the client on the role's own host (here, or
  over its route with `--here`): SIGTERM to each process whose argv is the harness's attach form naming the role's
  session (`claude attach <job>`, the job id read from the harness only when a client names neither the session id nor
  its head; `codex resume <thread>`; `muse resume <session>`; `opencode --server URL --session <id>` or `opencode attach
  ... --session <id>`), as this user, and nothing else: never the session's worker, its watcher, an observer or a `shoal
  view`, here or on another host (that view returns to its card, or says it is detached). It prints each pid it ended.

**A long hold at a question with nobody attached while the maintainer is offline (`question-held`).** With no client
there, only an answer moves the hold, and with the maintainer offline nobody is told: health said only "unacked-work
step1:wake -> held (woken 12 min ago (gap 30))", every tick (measured 2026-12-06: a background session's question held
every wake for ten hours). So once the hold passes `features.health.question_held_min` (30 min) health pages the seats
`offline on --proxy` recorded, once a hold, saying whether an answer is already pending and the remedy (above), and a
wake step of another ladder held meanwhile says the wakes wait at the question and how to answer it.

**A long hold for the session's own background work (`wakes-deferred`).** A watcher defers a wake while the session has
background work in flight, trusting that work to end and wake the session itself. Work that never ends holds every wake
for good, and nothing said so (measured 2026-12-06: a role took no wake for 9 h, an operator's `msg --wake` and the end of
the job it waited on among them, while its watcher logged `delivered via deferred` every 2 min; another role, three days).
Three parts:

- **What is not work.** Claude Code arms a watch on each Artifact page a session publishes, which lasts as long as the
  session, and counts it in the job state: `artifact_watch` in `inFlight.kinds`, one in `tasks` and in
  `drainableMonitors`, no `fan` entry. `backends.in_flight` takes exactly that count off, as Claude Code does in its own
  test for retiring a worker; a worker started again for the session arms the watch again. Every reader of the count uses
  it (`work_in_flight`, `only_waiters`, `live_tasks`, stale-worker upkeep, a seat's handover). Any other kind still counts,
  a monitor and a session cron included. How it was found: both roles had published a page, had no background task
  running, and had the watch recorded as armed in their transcripts, and Claude Code's code (2.1.332) writes the state
  above; their own job states were gone before anyone read them.
- **Work proven over.** When nothing Claude lists is alive, no end is left to wake the session, so the wake is delivered
  (stop and resume, with `WORK_OVER_NOTE`: the tasks had ended, read their output). `backends.work_is_over` asks for all of
  it: the job state unchanged for 30 min (`QUEUED_STALE_S`; a task that just ended is Claude's to report), nothing queued,
  only shells and subagents, each itemised in `fan` and each ended by its own evidence (`task_evidence`: its output file
  is there and no process holds it open; its record says finished), and no shell running under the worker. Anything
  unknown is work, so a session with live work is never stopped for a wake.
- **The bound.** Past `features.health.deferred_work_min` health pages the episode once (`wakes-deferred`, above):
  `page_user` online, `page_seats` offline. The default is 60 min: work in flight is the normal case and most of it ends
  within the hour, unacked work pages at 60 too, and a legitimate longer run costs one page. An episode runs from the first
  such deferral to a delivery, or until nothing is left to deliver; a new session starts its own. A page of another ladder
  that falls due meanwhile says the wakes are held undelivered, not "without effect".

The watcher's log says `HELD, not delivered: N event(s) wait (<why>)` when a deferral starts or its reason changes (for
background work with what Claude lists in flight, `health.listed_in_flight`), `STILL
HELD, not delivered: ... since <time>, N tries` once an hour (`DEFER_SAY_MIN`), and `hold ended (...)`. The sidecar's
`last_wake` moves only with a delivery.

**The maintainer's answer goes through an open question.** A Claude role raises its recorded asks as an in-chat
question, and the maintainer may answer the same asks from the Asks dialog. That answer is a woken `user` msg, which a
watcher held until the question was answered in the chat too (measured 2026-11-25: an answer sat undelivered behind the
role's own question for the same two merges for 5 min, and nothing said so). So a `--wake direct` watcher delivers it
through the question: `ClaudeBackend.deliver(..., through_question=True, confirm=...)` stops the turn held there and
resumes the same conversation with the wake, which starts with `QUESTION_CLOSED_NOTE` (YOUR OPEN QUESTION WAS CLOSED:
take the answers from `next`, raise again only what is still open). Every other event keeps waiting for the question: a
broadcast, an offer, a queue order, a plain note. `ledger_watch.through_question` decides, and goes on only when all of
these hold:

- the answer is for an ask the role has now (`is_answer`: a `user` msg to the role itself, sent with a wake, not a
  request, naming an ask by its id or opening words). A number alone, or an ask since answered, replaced or reworded,
  stops nothing: it waits, and `next` reports it;
- the turn sits at a question of its own (`question_stays`): the transcript ends at an AskUserQuestion with no result,
  or the `claude agents` row says the session waits for input (`waitingFor` "input needed", or status `waiting` with no
  `waitingFor`; `health.claude_row_question`), never another kind of prompt (a `waitingFor` naming a permission, say,
  holds wakes but is not closed for an answer); nothing is in flight in the background but the role's own waiters, no
  `claude attach` client holds the session on this host (the person there answers in the chat; a session that cannot be
  read counts as held), and `features.health.direct_wake` is not `dead`. `deliver` reads whether the session is mid-turn again and asks
  `question_stays` again (`confirm`) right before the stop, so a question answered in the chat meanwhile is left alone and
  the answer is read at the role's boundary;
- it has not closed another question already: the sidecar's `through` keeps `<msg>@<question>` of the last answer
  delivered this way, beside the `delivered` ids. The question is the transcript's tool use id, or, when only the row
  shows it, a stand-in `row:<startedAt or pid>` (`health.claude_question_id`): the resume that delivers the answer starts
  a new worker, so a question after it has a new stand-in.

A background session's open AskUserQuestion is not in its transcript while it is open (measured 2026-12-06: ten hours
after the call the row said `waitingFor` "input needed", the transcript ended at the Bash call before it, and `claude
attach` showed the question live). The watcher's hold trusted the row and `question_stays` the transcript, so every
wake was held at the question and the maintainer's answer never went through it, until a person attached. Both now read
the question the same way. Nothing in the delivery needs the question's id: the stop names the job and the resume the
conversation, with the answer as its prompt.

A resume that fails after the stop returns `FAILED after stop ...` (it read `stop+FAILED ...` and counted as delivered),
so the watcher retries it at its next tick as a resume of a session with no worker, with the same note: the note goes on
whenever the transcript ends at a question nobody answered, or the row still says the session waits at one. A CLI call
that times out counts as a failure too. The closed question's tool use stays in the transcript without a result, so
`health.claude_open_prompt` also reads a prompt after it (a `user` entry that is no tool result, meta or sidechain
entry) as closing it; a message queued while a question is open is a queue operation there, never such an entry. What this cannot see: a person at the session from another client
than `claude attach` (Remote Control).

`shoal msg --by user --wake` naming asks prints what becomes of the answer, in its dry run too
(`ledger_cli._answer_notes`, shown in the Asks dialog before and after Confirm): each line that names none of the role's
asks now, and, for a Claude role at an open question, that its watcher closes the question at its next tick or why the
answer waits. The dialog says the same under the role's name (`model.askWhy`), and health's page for a hold at a question
names the dialog as a way through.

**A card's client left attached while the maintainer is offline (`features.health.detach_cards`, default on).** A
person who opens a role's session from its card (`i` in a Codex or Muse card's observer, Enter on a Claude card), answers
it and goes offline leaves the client attached: it holds a Codex or Muse role's wakes (above), or a Claude role's
automatic restart (`context_restart` `auto`, and the `restart` steps of `wait-resolved` and `wait-validity`), for as
long as it stays. Measured 2026-11-22..24: a Codex role stalled for hours twice this way, and a Claude role ran 13.5 h
attached, growing to about 913k tokens of a 1M window, before the operator ended each client by hand; the held wakes and
the restart then went through. The quorum does the same, when all of these hold:

1. the maintainer is offline (`shoal offline on`; online, the hold is only paged, as above, except far past the limit:
   below);
2. the hold has lasted `CARD_DETACH_MIN` (60 min, `{"after_min": N}` sets another), counted from when the watcher first
   held an event (`held_since`) or the restart was first held. An hour is twice the hold's page, so a maintainer who is
   online always hears of a hold first. A Claude context restart whose context is at `CARD_DETACH_FAR_X` (1.3) times its
   limit or more uses `CARD_DETACH_FAR_MIN` (15 min), counted from the hold's first sighting at that size (kept per session
   in the quorum's state as `far_holds`, since the condition and its ladder lapse each time the role takes a turn);
3. the client is a card's, positively: walking its parents (`ledger_watch.card_client`, at most 8) reaches the role's
   observer with native access allowed (`codex-tail --allow-interactive` or `muse-tail --allow-interactive` with the
   role's `--session`) or `shoal view` of the role (`<shoal> <role>`, or its session or job id), and it is this user's
   process on this host.

Then it sends SIGTERM to that client only (the wrapper's own child: the process whose exit returns the card to its view),
never to the session, the wrapper or anything else, and once a hold: a client that does not exit within 5 s is left as it
is (said in the run's output), and the hold's page stays due. A client started by hand (`codex resume` typed in a shell,
a terminal's `claude attach`) has no card above it and is never touched; the run says so once a hold ("not a card's
viewer"). The detach is recorded as a ledger msg to `user` (kind `health`; not delivered to the page channels while the
maintainer is offline): "<role>: detached the card's interactive client (pid N, `codex resume <thread>`) after M min
while you were offline; it held 2 wake(s); the card is back to its read-only view" (for Claude, "it held its context
restart"). The normal paths then resume: the watcher delivers what it held at its next tick, and the restart runs at the
quorum's next run. The card stays usable: a Codex or Muse observer prints "The native client was ended (SIGTERM)" and is
back on its live read-only view, with the terminal's settings restored (a client killed outright leaves the tty raw); a
Claude card's `shoal view` says the client was ended, does not reattach, and exits 0, so the card is back on its card.
`detach_cards: false` turns it off for a spec.

**A held context restart far past its limit, while the maintainer is online.** Online, a hold had no bound: the person
attached is the one who would detach, and a client left open while they work elsewhere let a role run on far past its
limit (2026-11-23/24: a role held overnight made 758 calls above 500k, up to 945k, about 43M cost-eq more than a
restart; 27 holds that week). Once the context reaches `CARD_DETACH_FAR_X` (1.3) times the limit, the attached person is
told by one page per hold (`page_user`: the page channels and the inbox): "<role>: context Nk is past 1.3x its Mk limit
and its context restart is pending, held by an attached client: <client>. Every turn re-reads that context. Detach the
client (its card or terminal) and it restarts at its next quiet boundary; a card's client is ended for it 15 min after
this page". `CARD_DETACH_FAR_MIN` after that page, a card's client is ended as above (only at a quiet boundary, since the
condition exists only then) and recorded as a msg to `user` ("... detached the card's interactive client (pid N, `claude
attach <job>`) M min after the page that its context passed 1.3x its limit; it held its context restart ..."); the card's
`shoal view` says the client was ended and is back on its card, and the restart runs at the quorum's next run. A client
started by hand is never ended: the page is all it gets. `detach_cards: false` leaves the page alone.

A role waiting on the maintainer is woken only by `wait-expired`, and the maintainer gets one daily
digest page listing each role's open ask.

**Parked roles.** A role with no `session` in the spec (parked or retired) raises no condition but `parked-live`, is
left out of the daily digest, and reads `parked (no session)` in the heartbeat classification;
`doctor` reports its heartbeat and `ledger-watch` rows as INFO, never WARN or FAIL, whatever a
leftover sidecar says.

Parked means no session: the role takes no wake, does no work and raises no question. There is no limited work while
parked: to have a parked role do something, unpark it, and park it again after. What it had before stays where it was:
its queue, offers, claims and blockers are kept, an ask it had already written is still listed for you to answer (the
role reads the answer once it is back), mail to it waits, and a job it started with `job run` is a systemd unit of its
own, so it runs to its end and its result waits too. The code holds this in four places:

- `park` stops the session and kills its watchers before it records the park. Only a Claude session can be stopped from
  here, so a role whose Codex, Muse or OpenCode session a turn or client holds is refused; with `--force` it is parked and
  that turn runs to its end, which `park` says. A restart that recorded a newer session meanwhile keeps it, and `park`
  then says the role is NOT parked and writes no event.
- A park recorded while a restart of that role runs stands (`cli.merge_spec`): the restart does not record the session it
  launched, and stops it (`cli.settle_parks`). Before, the role read as parked beside a live session.
- A relaunch of a parked role is saved as soon as the session exists, before its loop is proved (up to 10 minutes a role);
  until then the role worked while the spec still called it parked. A launch that fails or is deferred keeps the park
  record, so its `--until` still brings it back. `aux-launch` ends the park of the role it launches.
- A role new to the spec (`add-role`) is saved the same way, as soon as its session exists: its first `next` must find it.
  Saved only at the end, two new roles ran `next` against a spec without them, were refused, and offered to run
  `add-role --keep` on themselves. The refusal (`roles.not_a_role_text`, in `next`, `queue`, `transition` and the
  digest) tells a just-launched role to wait and run the command again, and never to add, restart or move itself.
- What the code cannot prevent is found: `parked-live` (above) pages when a role recorded as parked has a running session
  (someone resumed it by hand, or its stop did not take), a turn or client on it, or a `ledger-watch`
  (`park.live_while_parked`). Parking it again stops a Claude session that runs again.

Both ends of a park are in the ledger, written by `shoal`: `role-parked` {role, parked_by, note, until} and
`role-unparked` {role, unparked_by, cause, note, until, parked_at, parked_by, park_note, session}. `cause` is what ended it:
`unpark`, `restart` (`restart --only`), `move` (`move-role`), `aux-launch`, `until` (the quorum, its target resolved) or `offer` (the quorum, an
offer to an auto-parked role). `unparked_by` is `--by` (an operator seat gives its label), else `$SHOAL_SLUG`, else `user`;
`shoal` for the quorum. `show` lists the last five of both and `ui tail` names them. The maintainer is told of the automatic
ones (`until`, `offer`) once, as plain mail and not as a page: one `info` message for the roles that came back together
(`park.tell_unparked` waits up to 15 minutes for the others it started, and the message carries the ids of the events it
covers, so no run and no host tells them again). Before, nothing said that a park had ended: two roles came back when their
end time passed, and their questions read as coming from parked roles (measured 2026-12-06).

`shoal park` makes a role so on purpose (`park.py`): it stops the session, ends its
watchers with SIGKILL (no exit path can deliver a wake to the stopped session) and records `parked` {at, by,
note, until} beside the empty session, which `show` prints. A full restart keeps a parked role parked; naming
it (`restart --only`, `unpark`) relaunches it and clears the record. A relaunch starts on the account the role recorded;
`unpark --account <name>` passes restart's `--set-account` for each role, so a role parked to spare a nearly spent
account comes back on another one, not on the account it was parked to spare. Without `--account`, `unpark` and the
quorum's automatic unpark check the recorded account first (`accounts.relaunch_pick`): when its fresh reading scores
under `RELAUNCH_FLOOR` (0.05 of its average pace left to its reset: 97.9% of a week with 1.2 d left scores 0.006) or is
near a limit, and the selection policy names another account of the provider at or over the floor, the role relaunches
there and the line says why. A new session is not a move, so this holds whether or not `[accounts] rebalance` is on.
A recorded account whose sign-in is known to have failed is left first, whatever its reading (see "A sign-in that
failed" under provider accounts). `shoal remove-role` takes a role out for good (stops its session and watchers, prunes its incarnations
on every harness, withdraws the offers addressed to it so those items can be filled again, releases its claims so they stay
gone if the slug ever returns, removes it from the spec, writes
`role-removed`; the ledger keeps its history), and `shoal remove-session`
does the same for a saved standalone session. A retry after the harness already removed it (a Claude job gone from
`claude agents` and from its jobs directory) succeeds and forgets the entry; a refusal names the worktree that keeps
a Claude job. `shoal handoff` hands a live role to a fresh session
in place, optionally on another model or provider (the quorum's `context_restart` run by hand, under its gate: see
[`handover.md`](handover.md)). `shoal set-fill --only <role> --fill self|assigned|none` changes how a role gets its work
without a restart: it saves the spec, records a `role-fill` event, and wakes the role with what the new fill means, since
its brief keeps the old fill until its next restart. A running watcher reloads the spec when the file changes, so a
self-filling role's board wakes follow at its next tick. The aux lane always fills itself. A `parked.until` wait target is checked
by the quorum each run, outside a freeze: once its provider reads it resolved (unknown never counts), the role
is restarted, at most once per 30 minutes.

**Moving a role to another shoal.** `shoal move-role --from <shoal> --to <shoal> --only <role>[,<role>]` (`move_role.py`) runs on the role's own host (from another
host it goes over the route, or prints the command to run there). What moves:

- the role's definition: harness, model, account, host, start doc, fill, working context, its entries under
  `features.health` and `features.autopark`, and its `seq`, so its tags go on (`<role>-r4` there, `<role>-r5` here);
- its latest queue (active, next, blockers, open and held asks: an ask's id is a hash of its text, so it stays the same), its
  open claims, the offers addressed to it, its unread mail and unanswered requests, and its recorded wait.

References are rewritten. `<role>:<item>` keeps its form when that role moves in the same command or moved before, with its
new name; when it stays, it becomes `hold:<old shoal>/<role>:<item>`, since the new shoal may have a role of that name.
`job:<name>` becomes the full unit name. Mail from the maintainer keeps its writer; a peer's comes from `shoal` and
names the peer, and a reply goes to the old ledger as `ext:<role>`.

What does not move:

- **Grants.** They are signed per shoal. The plan prints the `shoal grant` command for each that the new shoal lacks, and nothing
  is signed.
- **History.** It stays in the old ledger. Both ledgers get a `role-moved` system event {role, `to_shoal` or `from_shoal`, other_role,
  other_event, tag, session}, which `show`, the digest (`moved`) and role-time (the end of its membership) read; the outgoing
  one also records the role's `fill`.
  A role that left the spec, moved or removed, has no last state or queue in the old shoal's `View.states` and `View.queues`,
  so nothing that lists roles by it names one that is gone: the daily "roles waiting on you" page (`health.user_waits`), the
  peers it waited on (`View.blocked_by`), the CI sweep's targets. It wrote there as a role until it left, so its earlier
  events are no permission violations (`View._departed`, with the recorded fill); one written under its name after the
  `role-moved` or `role-removed` event is.
- **The session.** It must be parked or at a boundary (idle, or waiting with no turn, no open question, no attached client and no
  background work but its own waiters). A live role is stopped and a fresh session starts in the new shoal from its
  start doc; a parked one arrives parked (`--launch` starts it). The archive hook does not run: the folder is in use.
- **An item the new shoal has done, or that another role there holds or was offered.** It is left out of the queue, printed as
  `LEFT` and named in the role's arrival message. An item outside the new shoal's repositories or board does move, and is
  printed as `outside`.
- **Passes, pool reservations and pending `transfer` requests**, which are about the old shoal.

**Running jobs carry on.** A job unit is named for the shoal that started it, and its record, log and exit code stay there.
The role's wait names the full unit (`job:shoal-<old shoal>-<role>-<name>`), and `jobs.unit_shoal` finds the files from that name, so
the wait resolves, wakes the role and shows the exit code as before. The job's record is also linked into the new shoal's job
directory, so `job status`, the RUNNING block and plain `job:<name>` find it until the role starts one of that name. Keep
the old shoal's state directory (`/tmp/<id>`) until these jobs have ended.

**An interruption is finished by the same command.** The steps are `stop`, `mark` (the old spec: no session, `parked.moving`,
the journal), `arrive` (the new spec: parked, the same record), `carry` (the new ledger), `leave` (the old ledger: a
goodbye, releases, withdrawals), `link` (both `role-moved` events), `drop` (the old spec), `settle` and `launch`. Event ids are
made from the move's id and the event carried, so a re-run writes only what is missing. From `mark` to `settle` the role has
no session, and `restart`, `unpark`, `park` and `remove-role` refuse both copies (`park.under_move`), so there are never two live
ones. The move holds the context restarter's lock for both names. `--dry-run` prints the whole plan from the local clone and
writes nothing: no pull, no lock. A source left with no roles takes no restart until it gets one or is retired. Claims are
per ledger: an item that moved is free in the old shoal, whose roles are told not to take it.

**A rename is a move within one shoal** (`--from` and `--to` the same shoal, `--as <new name>`; asked for on 2026-12-09, when a
research role's mission changed and the maintainer wanted it renamed at its handover with one role left, not two). The same
steps run on one spec and one ledger: the role arrives under its new name with its claims, offers, queue, asks, wait and
unread mail, the old name releases and is withdrawn from what it held, and its history stays under the old name. A peer's
`<role>:<item>` stays plain (it is in the same shoal), the goodbye asks peers that wait on it to name the new one, and a
peer's unanswered request comes with "answer <peer> here". Both `role-moved` events carry `renamed`, and `show` prints
"<old> renamed <new>". The old name's per-role entries under `features` go with it. `--doc <path>` (one role, a move or a
rename) points the role at another start doc, which must exist on its host; grants signed to the old name are listed to
sign again, as in a move.

**Timers in `doctor`.** Each `shoal-<id>-*.timer` is judged by its own `ActiveState`: `active`
(sub-state `waiting`, `running` or `elapsed`) is good, so a timer whose service is activating or
has just run never reads inactive. An inactive or failed timer is a FAIL; an active but disabled
one is a WARN.

**Direct session wake.** Every wake the quorum or a sensor decides goes through one interface,
`Backend.wake(spec, role, text)` in `shoal/backends.py`, which returns the channel it used. Each
harness implements it in its own way:

| harness | watcher alive | watcher dead |
| --- | --- | --- |
| opencode | a direct send to the session | the same |
| Claude Code | a wake-request file `/tmp/<id>/wake-<slug>`, delivered by the role's own `ledger-watch` and acknowledged by its next `queue` write, which answers only the requests the role has seen: delivered by its watcher (sidecar `wake:<ts>`) or written before its last `next` (`worker.ack_wakes`, by the read cursor's time); one that is neither stays to be delivered (2026-11-29: a boot turn's closing write removed the return wake queued 13 s after its `next`, and the role's ask was never raised) | a direct wake from the quorum (below) |

Claude needs a wake path of its own because a headless send to a running Claude session forks it
instead of waking it. A harness with no implementation returns `no-adapter`, and the condition
escalates to a page. Adding a harness means adding its `wake`, not changing the quorum.

**Direct Claude wake (`health.direct_wake`), the only Claude wake path.** A Claude session with **no
worker** is woken with no other session's turn: `claude --bg --resume <session> "<text>"` continues it
under the same id, with its saved options, and the text as its prompt (verified 2026-10-20; the prompt
cache is mostly kept). It forks a copy only while a worker is running, and shoal stops and removes any
copy that appears. Claude resumes a session only from the directory it was started in, and trusts a
directory only as a worktree of a trusted repository, so when that directory is gone shoal recreates it as
a detached worktree of the shoal's `dir` at its HEAD (`backends.restore_session_dir`), resumes there, and
prefixes the wake with a note that it is a placeholder; when it cannot (no `dir`, the parent is gone too),
the wake fails naming the missing directory (2026-11-21: fts-core had deleted the worktree its session
started in, and every wake failed "Workspace not trusted ... could not be resolved on disk"). Modes:

| `direct_wake` | a session with no worker | a live session idle at its prompt, nothing in flight | anything else (mid-turn, at a question, background work in flight) |
| --- | --- | --- | --- |
| `idle` (default) | resumed directly | stopped, then resumed directly (also when everything in flight is only its own waiters, or the only sign of work is a `queued` count left in a job state unchanged for 30 min with no task running: `backends.work_in_flight`; or only an artifact watch, or tasks proven over: `backends.work_holds`, "A long hold for the session's own background work") | deferred: delivered at a later tick (work in flight wakes the session itself when it ends; a long one is paged, `wakes-deferred`) |
| `dead` | resumed directly | deferred (a live worker is never stopped) | deferred |

Under `idle` a Claude watcher is detached (`--wake direct`) and delivers each wake through the same
path, so it outlives its worker usefully: a session the background service retired after 8 h idle is
**dormant**, not dead, and its next work resumes it. Under `dead` the watcher is an in-session
background command (`--wake exit`) whose exit wakes the live session. Direct wake is always on: any
other value, including the retired `off`, reads as `idle`. `--wake relay` (the retired wake relay's
mode) is read as `direct`, so a watcher armed before the retirement, or one that reloads itself in
place after an upgrade, keeps delivering with no re-arm. The wake relay (a `wake-relay` Claude role
whose `relay-watch` delivered wakes as cross-session messages, two turns per wake) is retired
([`decisions.md`](decisions.md)); a spec that still lists its role, `features.relay`,
`health.relay_fallback` or `health.revive` loads: the role is dropped at load and the keys are ignored
(a workerless session is resumed on its next wake, so `revive`'s respawn has nothing left to do). To
keep a role down, park it or mark it `offline`: a dead session alone is woken by its next work.

**One durable Claude daemon per account.** Every background session of a Claude account is a worker of that account's
one daemon (`<account dir>/daemon.lock`). Claude Code starts it on demand from whichever client finds none (`--bg`,
`attach`, `agents`, or an attached client that wins the race to restart it at an update), with that client's environment
and in its cgroup. herdr-core gives every terminal and `exec` a `HC_SCOPE` token and, when it ends, signals every process
that carries it, whatever its session or cgroup. A client in a role card therefore started a daemon that died with the
card, and its workers with it: a SIGHUP ends a daemon with no log line (verified 2026-11-25 on a daemon with a scratch
account directory; SIGTERM logs `cause=signal`), and both silent deaths that day, with 2 and 6 sessions, fell within 30 s
of Herdr ending cards. Two things keep it from happening:
- no Claude process shoal starts carries the token: `config.tool_env` and the viewers (`ui_view.clean_env`) drop
  `HC_SCOPE`, as `backends.detached()` does. A client typed into a Herdr shell still carries its own;
- `shoal claude-daemon install` (or `install-systemd --claude-daemon`; off unless asked for) runs each account's daemon as
  `shoal-claude-daemon@<account>.service`, in `shoal-claude.slice`, with the account's overlay and none of a client's
  environment. Every path that launches or resumes a session (`create`, `_resume`, `respawn`, a card's attach) calls
  `claude_daemon.ensure` first, which starts the unit and waits up to 10 s for a daemon; without the unit (or without
  systemd `--user`) it does nothing and Claude Code starts the daemon as before.

The unit's main process, `claude-daemon run`, starts `claude daemon run --origin foreground`: that origin never exits
when idle (an on-demand daemon exits 5 s after its last worker), an on-demand daemon yields to it, and none displaces it.
`--origin service` is not used: Claude Code offers no service install in this version, and that origin polls a remote flag
that stops every worker and removes the service. `run` leaves an on-demand daemon that already holds the account alone
until it has been gone for 3 s (an update restart is back in about 0.2 s), so installing on a host with live sessions
changes nothing for them. `shoal claude-daemon takeover --account <name>` moves it at once (SIGUSR1 to `run` alone): the
on-demand daemon yields, which closes its manager by the same call as its restart at an update, stopping no worker, and
the new one adopts the workers (its log's `bg adopt:` line counts them). The workers stay in the cgroup and with the
environment they were started with, so one that carries a token is safe only once it is stopped and resumed. After the
service has held an account, `run` takes it back from an on-demand daemon by itself. The unit is
`KillMode=process`: stopping, restarting or uninstalling it never stops a daemon or a session (`claude daemon stop --any`
does), and `OOMPolicy=continue`, so one session's OOM kill does not stop the rest.

**The sessions share one memory limit.** A command a session runs inline (its Bash tool, not a job unit) lives in the
daemon's cgroup, outside `shoal-jobs.slice` and its limits. On 2026-12-16 a six-worker pool run that way grew to about
40 GiB in two minutes and stalled a 62 GiB host for nine, until it ended. `claude-daemon install` therefore writes
`shoal-claude.slice` with `MemoryMax` from `[claude_daemon] slice_memory_max` in the host config (default 25% of the
host's memory, 0 for none) and `MemorySwapMax=0`, and applies both to the running slice. At the limit the kernel reclaims
page cache, then kills the largest process in the slice: measured on a throwaway slice with two stand-in sessions and a
four-worker runaway, one worker was killed 1.5 s in, its pool ended with `BrokenProcessPool`, and neither session paused
more than 0.21 s. There is no `MemoryHigh`: it would slow every session down with the command. The kernel goes by size, so
many small processes can still cost a session; work with a process pool, or past about 2 GiB, belongs in a job unit.

`shoal claude-daemon status` and `doctor` print what the slice holds against its limit (`WARN` with no limit, past 80%, or
after a kill), and each account's daemon pid, origin and cgroup: `WARN` for one started on
demand and for a daemon or session that carries a token. Health pages the second (`claude-daemon`).

**A watcher's own scope.** A Claude role arms its `ledger-watch` from a Bash call in its own session, and `setsid` gives
it a session of its own but not a cgroup, so it started in the cgroup of the account's daemon unit (measured 2026-12-02:
all eleven Claude watchers on two hosts). Whatever ends that unit's cgroup (a daemon replacement, `systemctl kill`, a stop
under another KillMode) would end those watchers with it, while job units, in their own cgroups, run on. So a persistent
watcher (`direct`, `send:`, `exec:`), once it has recorded its pid in its sidecar, asks the user manager for a transient
scope holding just its own pid (`watch_scope.py`: `StartTransientUnit` with `PIDs`, through `busctl`),
`shoal-watch-<slug>-<pid>.scope` in `shoal-watch.slice`, and waits up to 10 s for the move to land (systemd 255 queues
it). One path covers every arm: the role's own, the quorum's re-arm and shoal's Codex and Muse arms. A watcher already
running moves without a restart: it re-executes in place (same pid) once shoal's code changes, and the new code moves
it. Only the pid moves; children it starts later (a wake's short client call, a Codex or Muse turn) start in the scope,
and the scope is collected when the watcher exits. A move never stops a watcher: with no user manager (macOS, a
container) or a failed call it runs on where it is, and the sidecar's `scope_note=` says why. `status` prints each live
watcher's `scope=<unit>`, or `cgroup=<unit>` and the note. Off with `watch_scope = false` in the host config or
`SHOAL_WATCH_SCOPE=0`; off under `SHOAL_FAKE_SESSIONS` unless `SHOAL_WATCH_SCOPE=1`.

### Standby operator seat (`shoal standby`)

The operator seat and everything that wakes it live on one host. When that host hangs, the roles on the other hosts run on
with nobody to answer them or to arbitrate GPUs. `[standby]` on a second host names a saved seat there that stands in
(`shoal/standby.py`). It should act about never, so it is slow and sure, and costs no model call while it watches.

- **Takes over** when, for `after_min` (20, longer than a host-beat interval, so at least one beat is missing), in every
  2-minute check: the primary host answers neither its route nor any `also_ssh` path; this host has just fetched the
  ledger, so its own network works; nothing only that host can write (its host beat, a line of a role there or of the seat)
  has reached the ledger; and no maintenance window is open for it. A failed fetch, or a gap over 7 min between checks,
  starts the count again.
- **Second trigger:** the host is up and its seat cannot act (a usage limit, a watchdog alert). Only while the maintainer
  is offline, for mail that has waited `seat_min` (60). The primary host answers for its seat over ssh
  (`standby seat <label>`), asked only when mail is that old. Online, the maintainer already gets what the seat leaves.
- **Wakes:** one at the takeover, then only for mail that needs action (no note, plain ack or routine `GPU-WATCH:`
  report), at most one per `gap_min` (20) and `max_wakes` (8) in all; past that, one page to the maintainer. A wake that
  does not land is tried `wake_tries` (5) times, then paged once.
- **Gives back** once the primary has answered for `back_min` (10) without a break; from a stuck seat, as soon as that
  seat can act or the maintainer is back. The primary seat gets one message: from when
  to when, why, and where the log is.
- **No flapping:** within `again_h` (6) of the last stand-in the next one needs twice the time, and after `max_per_day` (2)
  in 24 h the maintainer is paged instead.
- **The fence:** the standby runs `shoal standby check` before every write. It exits 1 at the first answer of the primary
  host (for a stuck seat: once that seat can act), before the hand-back, so two seats do not act at once. Both changes are `seat-standin` events on every live shoal.
- **Who watches it:** its last sound check rides on its host's `host-beat`; health on the primary's host raises
  `standby-late` (a page to the operator seat) when a beat carries a check older than an hour.

The decision is one function of state, observation and time (`decide`), so the tests play whole episodes through it.
What it cannot do: revive the hung host. The seat should be in a harness and account other than the primary's, so that a
usage limit does not stop both.

### When roles wake, and what that costs

A role spends tokens only on a turn, and every turn re-reads its context: cheaply from cache when warm,
as a cache rebuild the size of the context when cold. So the measure that matters is **target turns**.
Free: ledger mail without `--wake`, ledger reads, `status`, the UI, pages, watchers polling. A turn: a
watcher's work wake (an offer, a handoff, a user `--wake` message, a resolved wait target, board
candidates for a self-fill role), the role's own background command ending, a health wake, a
cross-session message, a maintainer prompt. A direct wake is one turn (the role's own).

The quorum's wakes follow these rules (all under `features.health`):

| key | default | effect |
| --- | --- | --- |
| `lazy_rearm` | on | a dead watcher on a role that is not active and has nothing its watcher would wake it for raises no `watcher-dead`: its next real work raises its own condition |
| `rearm` | on | `watcher-dead` on a **detached** watcher (Claude `direct`, opencode `send:`, muse/codex `exec:`) is answered by the quorum starting the watcher itself, no wake; only an in-session (`exit`) watcher needs its role woken. A watcher re-armed within 15 min that is dead again climbs the ladder. Each arm counts fetch failures from zero, so a re-arm during an outage gets its full five attempts |
| `autopark` (a top-level feature) | off | a `fill=assigned` role holding nothing and quiet for `after_min` (default 60; `true`, or `{"after_min": 60, "exempt": ["<role>"]}`) is parked by the quorum `--until offer:<role>`, and the next offer to it relaunches it from its start doc. So an empty-queue episode costs at most that grace of `wait:assignment`, and parked time is excluded. It stays out for a queue, offer, claim or ask, a status other than idle, a message or session activity newer than the grace (direct chat writes nothing to the ledger), a turn, a `blocked` Claude row (a request may sit in its job's `needs`), an attached client or interactive session (`claude attach` for Claude, `session_held` for the others), a running job, a condition raised this run, an incomplete start doc, or a freeze. At most one park per quorum run. Only an offer relaunches: a `msg --wake` to a parked role does not. A park or relaunch changes the shoal's viewable roles, so the app rebuilds its roles tabs |
| `watch_checkouts` | off | paths of shared checkouts this host's quorum watches for `checkout-stuck`, each fetched per tick. List them on one spec, or each quorum pages about the same checkout. A path that is not a checkout on a host is skipped there |
| `watch_leases` | off | this host's quorum reads the lease provider's status each tick for `lease-orphan`. Turn it on in one spec per host, or each quorum pages about the same lease |
| `offline_hold` | `parked-work`, `hold-long`, `blocking-unscheduled` | these do not wake while the maintainer is offline (the step waits; pages were already deferred) |
| `rewake_min` | 720 | `parked-work` and `hold-long` wake once per item set or hold in this window; a re-opened instance on the same evidence is skipped |
| `online_settle_min` | 20 | no health wake for this long after the maintainer comes back (`offline off` already woke every role holding asks) |
| `wake_gap_min` | 30 | at least this long between two health wakes of one role (`capacity-freed` and `grant-idle` excepted: a freed GPU may be taken within minutes and a reserved one is kept from others, and each event or grant wakes a role once) |
| `wake_off` | none | conditions that never wake, only page (for example `["parked-work", "hold-long"]`) |
| `detach_cards` | on | while the maintainer is offline, a role card's native client left attached past 60 min (`{"after_min": N}`; 15 min for a Claude context restart at 1.3x its limit, and online too 15 min after the page that says so) is ended with SIGTERM, so the wakes or the restart it holds go through; recorded as a msg to `user`. Only a client whose parents reach the role's card (its observer or `shoal view`) is touched (§7, "A card's client left attached") |
| `stale_upkeep` | on | respawn an idle Claude worker that runs an older Claude Code than the installed one (no turn); report a busy one once per version. An old worker's updater keeps reinstalling the current version, and each reinstall restarts the background service and drops attached clients ([`handover.md`](handover.md), "Related upkeep") |

And every run sends **at most one wake per role**, carrying every condition then due.

**The wait gate (`features.waitgate`, default on).** `queue --wait` other than `local-ci` is refused
while a next item has no current blocker, exactly like `queue --idle`. Refused mid-turn, it costs
nothing; caught later by `parked-work` it cost a cold wake. `parked-work` remains for a recorded
blocker that goes stale afterwards, and with `wake_off` it pages instead of waking (a blocker that
cleared still wakes the role, through `blocker-resolved`, unless that is listed too). `waitgate: false`
restores the old write.

### Bounding context

A cold wake costs about the size of the session's context, so a long-lived lane is handed to a fresh
session at a quiet boundary rather than carried forward (`shoal/context.py`).

| key (`features.health`) | default | effect |
| --- | --- | --- |
| `context_restart_k` | 300 | the context size, in thousands of tokens, past which a role is advised to hand over; 0 is off. A dict sets it per role, with `"*"` as the default: `{"*": 300, "<slug>": 0}` exempts a session that needs a large context |
| `context_restart` | `page` | `page`: the quorum pages the operator to restart a restart-ready role. `auto`: the quorum stops the old session and its detached watcher, then runs `restart --only <role>`. While a client is attached to a Claude role's session (a card's `claude attach`), the restart is held rather than tried: an attached client keeps the worker alive, so the stop would fail and the ladder would move on to its page with no retry. It restarts once the client detaches, and pages once if the hold lasts 30 minutes; while the maintainer is offline, a card's client is ended after 60 minutes (15 at 1.3x the limit: `detach_cards`). At 1.3x the limit the hold is bounded online too: one page that the restart is pending, and a card's client ended 15 minutes after it. A dict sets it per role: `{"*": "page", "<slug>": "auto"}` |
| `context_defer_h` | 6 | the longest a handover deferral lasts, in hours from when it was set. A dict sets it per role |
| `context_defer_k` | 750 | the context size, in thousands of tokens, that ends a handover deferral. A dict sets it per role |
| `context_sleep_k` | 200 | the sleep handover's limit, in thousands of tokens, raised to twice the size the role's last fresh session started at; 0 is off. In `auto` mode, a waiting role past it whose next wake will be cold (its last turn ended `context_sleep_min` ago, or it waits on a `time:` target that far ahead) is handed over at that quiet boundary, under the condition key `sleep:<session>`. A start doc that fails its contract skips it (no wake to fix the doc). A dict sets it per role |
| `context_sleep_min` | 60 | minutes: the prompt cache's life, after which a wake rewrites the whole context. A dict sets it per role |

1. Past the limit, `next` and every wake carry a `CONTEXT <n>k (limit <m>k)` line (`next` records when the session was first
   shown it). No extra wake is spent on it. In `auto` it says the handover comes at the next quiet boundary on the start
   doc as it stands, so the role brings the doc up to date before its turn ends. In `page` it asks the role to refresh the
   doc and end with `queue --idle --restart-ready`, or with its wait plus `--restart-ready`. Between a restart and the spec
   naming the new session, no line is printed (`context.replaced`): the size on record is the old session's, and the fresh
   session is already reading its first `next`.
2. `auto`: a role past its limit at a quiet boundary (idle or waiting, between turns) raises `context-restart` and is
   restarted, with no restart-ready round trip (maintainer, 2026-11-11: the advise-then-refresh gap was one more step
   that could stall a handover). Its start doc must meet the contract: one that does not raises `context-doc`, which wakes
   the role to fix it and pages after an hour, instead of a blind handover. `page`: `--restart-ready` is refused unless the
   start doc meets the contract and its `Last updated` stamp is at or after that first advisory
   ([`start-doc.md`](start-doc.md)); a restart-ready role between turns raises `context-restart`, which pages, keyed by
   its session. A later queue write without the flag clears it.
3. The new incarnation reads that start doc: the doc each boundary leaves is the handoff.
4. The overview row carries `context_k`, and `context-large` is an informational reason.

**Sleep handover** (`context.sleep_over`; `auto` mode). Claude's prompt cache lasts an hour (`context_sleep_min`), so a
role woken after a longer sleep rewrites its whole context at twice the write price, and a fresh session costs less than
half of one such rewrite (measured 2026-12-08: 35 cold wakes cost 16% of both hosts' spend, at contexts of 280k to
450k). A waiting role past `context_sleep_k` (200k) is therefore handed over at that quiet boundary once its last turn
ended an hour ago, or at once when it waits on a `time:` target over an hour ahead. A job wait with no known end counts
only after the hour, since the job may end and wake it warm sooner. The condition is `context-restart`, keyed
`sleep:<session>` so its handovers can be counted apart. A start doc that fails its contract skips it: waking the role to
fix the doc would be the cold wake it saves. A deferral holds it as it holds the limit's handover.

The limit rises to twice the size the role's last fresh session started at (`context.sleep_limit_k`): the first turn
after a quorum restart records it (`fresh_k` in `/tmp/<id>/handover-<slug>`, kept through the later handovers). A
handover pays for the new session's start and for that session's own cold wake, so below twice that size it saves
nothing. Without this, a role whose fresh sessions already started past `context_sleep_k` and that waited on a far
`time:` target was handed over by each new session in turn (measured 2026-12-15: starts of 185k to 258k, five restarts of
one role in an hour). Until a first turn has been measured, `context_sleep_k` applies alone.

**Compaction window** (`config.claude_compact_k`, `config.google_compact_k`, `context.compaction_k`). Claude Code compacts a conversation by itself
about 33k below its auto-compact window. A client update on 2026-12-14 took the default window from 1M to 400k, so
sessions compacted near 367k: a 400k handover limit never fired, and a start doc was not refreshed for as long as its
role ran (measured: 15 compactions of one session in a day, none in the three weeks before). `ClaudeBackend.create` now
passes `--autocompact` with `[handover] claude_compact_k` (600k), so compaction is the safety net for one very long turn
and the handover comes first. Claude records the option with the job and every wake reuses it. A resume that names an
option starts a copy of the session instead, so a session that is already running gets the window only at its next
restart. A client too old for the option is started without it. For Google Antigravity (`google`, 512k context window,
[`google.md`](google.md)), each turn sets `AGY_CLI_AUTO_COMPACT_OVERRIDE` from `[handover] google_compact_k` (480k
default; 0 leaves the CLI default), and `context.tokens` reads per-call `input_tokens + cache_read_tokens` from
`transcript.jsonl`. `shoal doctor --spec` warns about any Claude or Google role whose handover limit is at or above its
compaction point. A deferral may still run past that point (`context_defer_k`), and is then compacted.

**MCP servers of a session** (`config.claude_mcp`, `backends.claude_mcp_flags`). A background Claude session announces the
tool names and instructions of every MCP server again each time it is resumed, and a role is resumed at every wake: 10k to
14k tokens a wake, 9% of all context written, for servers that took 85 of 11,697 tool calls (measured 2026-12-17).
`[claude_mcp] default` and `[claude_mcp.sessions] <slug or label>` in the host config list the servers a session starts
with; with neither set nothing changes. `ClaudeBackend.create` passes the list as an allowlist in `--settings`, which
the job records and every wake reuses: in the second wake of a test session with two servers listed, 1.8k tokens were
written, against 9.7k with no list. A plain name covers a server configured on the host. A claude.ai connector or a plugin's server is named by URL, and once a
list has a URL the client admits remote servers by URL only, so shoal adds the URL of each listed name it finds in the
account's `.claude.json`. `--strict-mcp-config` was not used: it needs the definitions, secrets included, and cannot name
a connector. A running session gets a changed list at its next restart. For one call to a server that is left out, a role
runs `claude -p` with `--allowedTools` from its shell; a server it needs often goes in its list.

**A server a role adds for itself** (`shoal mcp list|add|drop`, `mcp_servers.py`). The brief of a Claude role with a list names
the servers that are left out, because a tool search does not find them. `mcp add <name> --why "<for what>"` records the
role's additions as a `mcp-servers` system event in the ledger (`View.mcp`), so they hold across restarts and hosts: for
24 h, `--for <n>h`, or `--keep` for a standing duty, until `mcp drop`. The names are those of `[claude_mcp.servers]`
(for servers known by URL only), of the account's own client configuration, and the client's own two. A running session
cannot take a server in, so an addition made by the running session makes the quorum restart the role from its start doc
at its next quiet boundary (condition `context-restart`, key `mcp:<session>`), under the same terms as a context handover: the doc
must meet its contract, and a deferral holds it. The launch adds what is held then (`ClaudeBackend.mcp_extra`). A drop, an end
that comes or a longer time restarts nobody. `next` shows what is pending and what is held. A role changes its own only,
and a standalone seat's list stays in the host config.

For Google Antigravity (`agy`) roles (`shoal/agy_mcp.py`), `agy` has no per-process MCP switch: every session on one
home reads `<home>/.gemini/config/mcp_config.json`. `[agy_mcp] managed` in the host config lists the server names shoal
may switch; any other server in the file is never touched, and an empty or unset list disables the feature. Holds live
in `<agy state root>/mcp-holds.json` (locked with `fcntl.flock` on `mcp-holds.lock`), keyed by `<shoal id>/<role>` with
`servers`, `account` and `at`. `set_holds` replaces a role's entry; `sync` drops expired holds and empty entries, then
calls `agy mcp enable` or `agy mcp disable` (with that account's `turn_env`) only when a managed server's state in the
JSON file differs. It never raises: any failure prints a one-line warning to stderr. No restart is ever requested for a
Google role because every turn is a new `agy` process. `shoal mcp add|drop` writes the same `mcp-servers` ledger event
and, for a local role, calls `set_holds` and `sync` at once (for a remote role, the switch follows at its next launch);
launching a Google role refreshes its entry from the ledger via `mcp_servers.at_launch` and syncs, and
`agy_harness.start_run` calls `agy_mcp.sync()` (file only, no ledger read) before spawning every turn so lapsed holds go
off before the next process starts. A managed server is shoal's to switch: one turned on by hand, with no hold, goes
off at the next Google turn on that home (add a hold with `shoal mcp add ... --by <label>` instead). `next` names only the
servers the role holds; the brief names the rest once.

**Google Sheets REST helper** (`shoal/sheets.py`, `shoal sheets`). Hosted Sheets MCP servers ask a person to confirm
each write through a form that a headless turn cannot answer. `shoal sheets` calls the Sheets v4 REST API directly over
the Python standard library (`urllib`), using an existing OAuth sign-in on the host configured under `[sheets]`
(`token_file` and `token_key`). Shoal only reads `token_file`. When the access token is within two minutes of expiry, it
exchanges `refresh_token` (`grant_type=refresh_token`) and caches the fresh access token (mode `0600`, under
`<data_root>/_sheets/token_cache.json`, guarded by `config.guard_write` and `fcntl.flock`). Missing config or a refused
refresh fails with a clear message naming what to set or that the person must sign in again; tokens and secrets are never
printed. Commands accept either a spreadsheet id or a `docs.google.com` URL: `info` (title and tab names), `get`
(values), `update` (reads the range first, refuses non-empty ranges unless `--overwrite` is passed, writes with
`valueInputOption=RAW`, then reads back with `UNFORMATTED_VALUE` and exits non-zero on mismatch), and `append`
(`insertDataOption=INSERT_ROWS`, `RAW`, then reads back `updates.updatedRange` and compares). Both writes accept
`--dry-run` (after reading and checking emptiness on `update`) and refuse rows wider than the target range allows.
Every verified write logs one `sheets-write` system event in the caller's group ledger (`--shoal`/`--slug`, defaulting
to `$SHOAL_ID`/`$SHOAL_SLUG`, or `--by` for the operator) carrying the spreadsheet id, title, range, row and column
counts, and who wrote it; no cell contents are recorded. When `[sheets]` is configured on a host, `briefs.brief_for`
adds one short line to every role's brief directing sheet reads and writes through `shoal sheets`.

**Capped handover deferral** (`context.defer`, `context.deferral`). A role on an active critical path may defer its
handover once at a time: `queue ... --defer-handover job:<name>|time:<ISO UTC> --defer-reason "<why>"`. Asked for on
2026-12-03 by a research role whose handover at its fixed limit could land inside a decide-and-submit window, and
approved by the maintainer that day. It is not a higher limit: a deferral grows the context every later cold wake pays
for, so it is for an active critical path only, and the advisory says so.

- The end is a wait target shoal already resolves (`providers.resolve`). The deferral ends at the earliest of that end
  resolving, `context_defer_h` hours after it was set, or the context reaching `context_defer_k`; a handover of its session
  (a new session on the role) or a `queue --restart-ready` ends it too. An end that cannot be checked holds it, within the caps.
- Refused, with nothing written: a second while one is active (a new one after it ends is allowed), no `--defer-reason`, an
  end of another kind or already resolved, a role with no limit, a context already at the token cap, and together with
  `--restart-ready`. The check runs before the queue's ledger write; the deferral is set after it lands.
- While it holds, the quorum raises neither `context-restart` nor `context-doc` for the role, and the `CONTEXT` line says
  the handover is deferred (until what, why, and the caps). The quorum's run records the end once it comes; the handover
  then follows at the first quiet boundary after, exactly as without one. `quota-handoff` is not held by it.
- Visible: the quorum raises `handover-deferred`, a note with an empty ladder (no wake, no page; its open and close are
  `health_condition` events, and a run prints it as a NOTE when first seen); `next` and `show --slug` print it (and `show`
  the last one and how it ended); the status row carries `handover_deferred` and the role's card message names it.
- Recorded in the role's handover state (`/tmp/<id>/handover-<slug>`, key `deferral`: until, why, set, session, caps,
  and on its end `ended` and `end_reason`), which the other handover phases' rewrites keep, so a successor and `show`
  see the last deferral; as `handover` telemetry phases `deferred` and `deferral-ended`; and on the queue event that set it
  (`handover_deferral` in the ledger). A host reboot clears `/tmp`, and with it an active deferral: the handover then
  goes ahead as without one.

Today only Claude reports its context (the transcript's last `usage`).

**Pruning old incarnations** (`shoal/prune.py`; [`handover.md`](handover.md#pruning-old-incarnations)). A restart or
handover stops the old session but leaves it in its harness's listing, so retired `<slug>-r<N>` sessions pile up there
(and a Claude job keeps its `tmp/`). `Backend.prune(session, job, mode)` removes one: Claude writes a tombstone of the job
record under `~/.claude/archived_sessions/jobs/<job>/`, runs `claude rm` (the transcript stays), then re-runs the `retire`
re-stop check on every job sharing the conversation; Codex `thread/archive` (`thread/delete` with `--delete`); opencode
OpenChamber's archive flag over its HTTP API (opencode's `DELETE /api/session/<id>` with `--delete`); Muse moves the
session directory to `archived-sessions/`. `prune.py` decides what is safe: only sessions shoal created (a `<stem>-r<N>`
name or an id in a spec's generation history; standalone predecessors and `shoal-matcher-*` sessions on request), and
never one that is (a) a current or (b) parked role session in any spec, (c) in the viewer registry (by the session
and job ids an entry records, by label only for an entry that records neither), (d) live, (e) on a
conversation a live or protected job shares, (f) holding an existing worktree or a process's cwd, (g) the job the prune
runs in, or (h) locked or bound to a ledger-watch, nor anything younger than `--min-age`. With `features.prune` the
role's earlier incarnations (N-1 and before, on every harness) are pruned once incarnation N proves itself (its
`first-turn` handover event, run detached, or `verify_consumer` in `restart`), and a park prunes nothing. A completed
handoff of a saved standalone seat (`handoff_flow.standalone_handoff`, when the seat's old or new session is Claude)
prunes that seat's older Claude jobs at once (`prune.auto_standalone`, run detached with the hidden
`prune-incarnations --seat <label> --keep <old>,<new>`, logging to `/tmp/_host/prune-seat-<label>.log`): only jobs named
after the seat, keeping the session it left (the fallback until the new one proves itself) and the new one on top of
every guard. A failure there is noted and never fails the handoff; the host switch `prune_standalone` (env
`SHOAL_PRUNE_STANDALONE`, default on) turns it off. A job whose folder
a start doc names is kept (a role being removed: its own doc does not count), and `queue --restart-ready` refuses a doc that
names one still on this host and notes one that is not. Each removal is a
`pruned` telemetry event. The matcher deletes its own session after every run.

**Pages.** A page has one of two readers. (Measured 2026-12-16: nine pushes reached the maintainer's phone in two hours,
and one of them needed them.)

- **The operator seat first** (`health.page_operator`): mail to `ext:<label>` for each of this host's `[offline]
  operator_seats` (while the maintainer is offline, the seats `offline on` recorded), and no page channel. The seat's own
  mail watch wakes it, with the seat watchdog behind that. It is the same online and offline: nothing waits for the
  return. Every page not listed next takes this path: a ladder's last step, a job the slice guard stopped, a failing restart.
  So that a seat is woken only for what needs it: news with nothing to do about it yet is mail of kind `note`, which
  wakes nobody and is read at the next wake (the first notice in two hours about one role's jobs, since that role re-runs
  them itself, and the matcher's model changes); and an unacked request's page waits, up to 3 h, while its recipient is mid-turn.
- **The maintainer** (`health.page_user`): what only they can act on, which is the daily digest of roles waiting on them, a
  wait on them that expired or is held long (neither for a role whose harness is in the host's `[pages] self_notify`: its
  own client has told them), a sign-in about to end or ended, a silent host and a dead health peer; and
  what the seat leaves (`escalate_operator_pages`, each run): a page whose ladder still holds
  `features.health.operator_page_min` (60) minutes after it was mailed, with no linked answer from the seat (`msg --re
  <page id>`), once; and, on the seat's own host, a seat with no activity since a page that old reached it, once a
  silence, which also covers pages with no ladder and pages from other hosts.

With no seat configured, or `operator_page_min` 0, every page is the maintainer's.

A maintainer page is always a ledger `msg` to `user`. `features.health.page` names where else it
lands, as one channel string or a list of them: `"gh-issue:<owner/repo>#<n>"` also comments on
that issue (the inbox, reaching the maintainer through GitHub notifications), and
`"ntfy:<target>"` also publishes to an ntfy topic (a full URL, a `<host>/<topic>`, or a bare
topic on ntfy.sh; an access token rides `$SHOAL_NTFY_TOKEN`, never the spec), which reaches the
maintainer's phone through the ntfy app. Pages are deferred while the maintainer is offline, and at the return a deferred
page whose ladder has cleared since is counted, not sent.

The lanes and pipeline sensors route through the same adapters: pipeline starvation wakes the
roles waiting on remote CI, and a harness server respawn wakes every opencode role.

### Bounded operational requests

`msg --kind request --to <role>` records an acknowledgment-required operational request to one
live role. It does not assign project work or grant authority. Plain mail stays non-waking. The
existing `unacked-work` health ladder tracks a request even when its recipient waits on a long CI
job, with the same bounded wake/page policy as offers. The recipient answers with a message linked
by `--re <request-id>` before returning to a long wait, including when the action needs its own
maintainer grant. Only a response from that recipient clears it: a mail cursor, queue write or
third-party response cannot. The maintainer's side counts as one sender: a request signed `user` (the maintainer, or an
operator seat signing for them) is cleared by the recipient's linked reply to `user` or to any seat's `ext:<label>`, and
a seat's `ext:` request by one to `user` (`View.acknowledged`). A role's request whose recipient has since written to
its sender in a message linked to nothing is most likely answered: it stays open and its recipient is still woken, but it
does not page the maintainer (`View.answered_unlinked`; not for a request of the maintainer's side, nor for a
`session-blocked` wait's). `msg` names the open requests that a message leaves open, whether it is linked to nothing or to another message. No new timer, health condition or persistent flag is introduced. A role's `job wait` monitor, on any
job, also yields at the role's declared rescan deadline, with exit 75 and `RESCAN-DUE`; the job unit
continues. This frees the session to read retained wakes, revalidate the wait and re-arm the monitor,
instead of keeping a background task in flight indefinitely. Local and SSH job monitors share this
rule. A completed job still reports its actual verdict before the rescan check. The deadline is the session's promise,
not one job's: before 2026-12-12 only a monitor on the declared wait's own job yielded, and an opencode role whose wait
named job A ran a foreground monitor on job C for 8.8 h past its rescan, with every wake queued behind that turn.

## 8. Host configuration and providers

Every host-specific value resolves in one order: an environment variable, then
`config/host.toml` at the repository root (gitignored; `SHOAL_CONFIG` points elsewhere), then a
generic default.

| key | environment | default |
| --- | --- | --- |
| `data_root` | `SHOAL_DATA_ROOT` | `$XDG_DATA_HOME/shoal` |
| `ledger_dir` | `SHOAL_LEDGER_DIR` | `<data_root>/ledger` |
| `ledger_repo` | `SHOAL_LEDGER_REPO` | none (`start` and `ledger-init` then need `--ledger-repo`) |
| `tool_path` | `SHOAL_TOOL_PATH` | the current `PATH` |
| `lease_cmd` | `SHOAL_LEASE_CMD`, then `GPU_LEASE_CMD` | none (lease waits resolve as unknown) |
| `default_repos` | (file only) | `[]` |
| `cli` | `SHOAL_CLI` | `shoal` when installed, else `python3 <package>/cli.py` |
| `psi_out` | `SHOAL_PSI_OUT` | `<data_root>/_instruments/psi_events.jsonl` |
| `server` | `SHOAL_SERVER` | the host name |
| `timezone` | `SHOAL_TZ` | `$TZ` or `/etc/timezone`, else UTC |
| `default_owner` | `SHOAL_DEFAULT_OWNER` | none: the owner of a bare repository name the group's spec does not list in `repos` |
| `azure_org`, `azure_project` | `SHOAL_AZURE_ORG`, `SHOAL_AZURE_PROJECT` | none (the pipeline sensor needs them) |
| `worktree_root` | `SHOAL_WORKTREE_ROOT` | `<data_root>/_pool/worktrees`: where placed jobs are staged on this host |
| `[ci_envs.<name>]` | (file only) | none: CI environments this host offers placed jobs (`python`, `repos`) |
| `pool` | (file only) | `true`; `false` keeps this host out of CI pool placement (a route's own `pool = false` leaves that host out from this side) |
| `skill_homes` | `SHOAL_SKILL_HOMES` (path-separated) | the existing standard homes: `~/.claude/skills`, `~/.agents/skills`, `~/.config/opencode/skills` |
| `[tool_env]` | an exported variable of the same name wins | none: extra variables for every tool call and generated systemd unit (e.g. `OPENCHAMBER_DATA_DIR` for a server kept apart from a desktop app) |
| `[accounts.<name>]` | (file only) | none: another account of a provider (`provider`, `env`, optional `badge`); see below |
| `[pages] token_hosts` | (file only) | `["ntfy.sh"]`: the ntfy servers that get this host's `$SHOAL_NTFY_TOKEN`, over https only, whatever channel the group's settings name |
| `[matcher] command`, `base_urls` | (`SHOAL_MATCHER_COMMAND=1` for the first) | `false`; `["https://opencode.ai/"]`: whether the matcher's `command` backend may run here, and where the matcher key may be sent ([`guards.md`](guards.md)) |
| `[pages] self_notify` | (file only) | none: harnesses whose own client notifies the maintainer that a session waits on them (`config.self_notify`, section 8 "Pages") |
| `[offline] operator_seats` | (file only) | none: saved standalone seats (`<label>` here, or `<label>@<host>`) that `offline on` records as acting for the maintainer when it has no `--proxy`, and `offline off` tells of the return (section 4) |
| `[standby] seat`, `primary`, `brief`, `also_ssh`, and the limits above | (file only) | none: this host is nobody's standby. `seat` is a saved seat here, `primary` is `<label>@<host>` with a route in `[hosts]` |
| `[handover] standalone_k`, `operator_k` | (file only) | 300 each: a saved standalone seat's context handover limit in thousands of tokens, and an operator seat's (a label in `[offline] operator_seats`); a seat's own `ui handover --k` wins ([`handover.md`](handover.md)) |
| `[handover] claude_compact_k` | (file only) | 600: the auto-compact window, in thousands of tokens, of every Claude session shoal starts (`claude --autocompact`); 0 leaves Claude Code's own (section 7, "Compaction window") |
| `[handover] google_compact_k` | (file only) | 480: the auto-compact threshold, in thousands of tokens, passed via `AGY_CLI_AUTO_COMPACT_OVERRIDE` to every Google Antigravity turn; 0 leaves the CLI default (section 7, "Compaction window") |
| `[google] remote_control` | `SHOAL_AGY_REMOTE_CONTROL` | `true`: pass `--remote-control` when attaching an interactive `agy` client (headless turns never pass it); `false` or `0` omits it ([`google.md`](google.md)) |
| `[claude_mcp.servers] <short name>` | (file only) | none: a name for a server known by URL only, for the lists and for `shoal mcp add` |
| `[claude_mcp] default`, `[claude_mcp.sessions] <slug or label>` | (file only) | none: the MCP servers a Claude session shoal starts may load, by name or URL pattern; `"all"` for every one (section 7, "MCP servers of a session") |
| `[agy_mcp] managed` | (file only) | none: MCP server names shoal may switch on and off for Google Antigravity roles (`shoal/agy_mcp.py`); empty or unset turns the feature off |
| `[sheets] token_file`, `[sheets] token_key` | (file only) | none: read-only OAuth token store JSON path and key used by `shoal sheets` (`shoal/sheets.py`); refreshed tokens are cached mode `0600` under `<data_root>/_sheets/token_cache.json` |

**Provider accounts** (`shoal/accounts.py`). An account is a way to run one provider's CLI: the same CLI with an
environment overlay (`[accounts.claude-2] provider = "claude"`, `env = { CLAUDE_CONFIG_DIR = "~/.claude-2" }`). Every
provider keeps an implicit default account, named after it and recorded as empty, so a host that declares none behaves
as before, call for call. SHOAL never inspects or syncs what sits behind an account and enforces no provider limit: a
launch on an account that is not signed in fails with the provider's message. It needs one fact per provider, where an
account keeps its state (`accounts.HOME_VARS`: Claude's `CLAUDE_CONFIG_DIR`, default `~/.claude`; Codex's `CODEX_HOME`,
default `~/.codex`; and `accounts.STATE_SUBDIRS`: Google Antigravity's `~/.gemini/antigravity-cli`, where a second
account sets `HOME`).
- **Where it is recorded.** A role's `account` (spec), a standalone seat's `account` (registry, and in `lineage`).
  `restart --set-account SLUG:ACCOUNT`, `add-role --account` (or `account=` in `--role`), `handoff --account`, `ui pick
  --account` set it; moving to another provider clears it unless one is named. Another host's role is checked by that
  host's own declarations.
- **Reads find the account.** A session lives in exactly one account, so every reader of a Claude job, transcript or
  daemon roster looks in each account's directory (`backends.job_base`, `claude_bases`), and a host-wide listing
  (`backends.claude_agents`: health's busy map, the cards' shared listing, prune, discovery) runs `claude agents` once
  per account and labels each row (`_account`). A Codex thread is found by its rollout (`codex_harness.thread_account`),
  and a Google Antigravity conversation by its store (`agy_harness.conversation_account`).
- **Calls run in the account.** Every call on an existing session (resume, stop, respawn, `rm`, logs, attach, a Codex
  or Google turn) runs with the overlay of the account that holds it; a new session starts in the account it was made for
  (`backends.get(ecosystem, account)`); a reset keeps its account. The default account's environment drops any variable
  naming another declared account. Provider CLI calls share `accounts.cli_env` (`accounts.CLI_ENV`): dropped variables
  (such as `SSH_CONNECTION`, `SSH_CLIENT`, `SSH_TTY` for `agy`) and API keys are removed after the account overlay, and
  auto-update is disabled during turns and logins while left allowed for Google quota reads and keepalive probes.
  naming another account, so a command run from inside a second account's session still reaches the default's.
- **Jobs run in the account of the role that starts them.** systemd starts a unit without the caller's environment, so a
  provider CLI called inside a job used to run on the default account whatever the role was on (2026-12-19: about 1,000
  `claude -p` calls from one role's jobs took an account with no session on it to 97% of its 5 h window). `job run` now
  passes the session's account variables (`accounts.unit_env`), home-relative so they hold on another host and in a placed
  request; `--env` still names another. The launch line, the job record and `job status` say it (`accounts=claude:<name>`)
  on a host with more than one account of a provider. `shoal accounts` lists the job units calling a provider's CLI right
  now, under the account each one spends (`accounts.job_callers`, this host's processes): such calls may leave no
  transcript, so they are invisible to a search for sessions.
- **Usage.** Each declared Claude, Codex or Google account is a usage provider of its own, by name (`claude-2`), read
  with its own sign-in; `usage_providers` lists each declared account after its provider. Google Antigravity reads its
  two quota groups (`Gemini Models`, `Claude and GPT models`) via `agy usage --json`; balancing and quota fallback
  select only the group the role's or entry's model draws from through `accounts.QUOTA_BUCKET_HOOKS` (defaulting to
  `gemini` when no model is known) and keep per-run fallback hold state per group, leaving single-pool providers
  unchanged. The credential override
  (`SHOAL_USAGE_CLAUDE_OAUTH_TOKEN`) is the default account's only.
- **Keeping a sign-in fresh and watching for sign-outs.** Keepalive is provider-neutral (`accounts.KEEPALIVE_PROBES`):
  Claude's probe runs a minimal `claude -p` call when its ~8 h access token is within minutes of expiry; Google
  Antigravity's probe runs `agy usage --json` (zero tokens, refreshes its 1 h access token whether stored in a file or
  the OS keyring) at least every `[accounts] keepalive_interval_h` hours (default 2 h). `shoal accounts --keepalive`
  runs every due probe on the host; with `[accounts] keepalive = true`, `accounts.refresh_readings` runs the due
  probes on each health tick. Every sign-in observation records when the sign-in was made (`signed_in_at` in
  `signin.json`, preserved across refreshes and failures) so any fixed sign-in lifetime shows itself when a refresh
  fails. Provider-neutral `health.signin_watch_pages` mails the operator seat first (and escalates to the maintainer if
  unanswered) when any watched account on a host is signed out (noted at once on sign-out wording) or fails two
  consecutive keepalive probes (counted in the same `signin.json` record and paged as "refresh failed", not "signed
  out"), naming the exact login command and the sign-in age (`signin_paged.json` dedupes per host and episode).
- **A sign-in that failed.** A usage reading is not a sign-in. Measured 2026-12-01 on a host with two Claude accounts:
  the default account's login had expired for good (`claude -p` in its config dir: "Failed to authenticate: this login
  reached its time limit and cannot be renewed"; a session launched on it printed only "Login reached its time limit ·
  Please run /login"), yet its meter showed a week barely used, so `shoal accounts` named it for a new session, and an
  automatic health relaunch of a role whose session had died started there and failed; the operator turned
  `rebalance` and `quota_handoff` off by hand. Now every answer about a sign-in that shoal already gets from a CLI is
  kept for an hour (`accounts.SIGNIN_TTL_S`, in `signin.json` beside the usage cache): the sign-in report (`shoal
  accounts --check`), the keepalive's headless call, and the line a failed restart ends on (`health.log_failure`
  prefers that line). While a failure is kept the account is signed out (`accounts.signed_out`): `rank` marks it, and
  `choose`, `choose_any`, `shares` and `balance_pick` never pick it, whatever its reading says; the quota handoff and a
  rebalanced restart move a role off it as off an account near its limit (kind `limit`, held by no cooldown or
  settle); and a relaunch of a role recorded on it starts on another account of its provider (`accounts.signout_pick`:
  the best-scored with room, else one with no fresh reading, never one at its limit), with the reason in its line,
  whether or not `rebalance` is on: unpark (`relaunch_pick`), the quorum's restart (`health.rebalance`) and a retried
  restart whose arguments name that account (`health.signin_retarget`). Only a failure counts: no reading, an old one
  or an unclear answer excludes nothing, and the sign-in report (which reads only the stored sign-in, and said signed in
  for the dead login) never clears a failure a real call or launch found. Writing the account's credentials file
  (`claude auth login`) ends a failure at once. Each health run that refreshes the readings asks the CLI again about a
  failed account once its failure is 20 min old (`accounts.recheck_signins`: Claude by the keepalive's call, which a
  dead login refuses before any model use; another provider by its sign-in report), so the failure stays known while
  it lasts and no CLI call is added to a pick. `shoal accounts` prints such an account as `SIGNED OUT` with what the CLI
  said and the remedy (`CLAUDE_CONFIG_DIR=<its dir> claude auth login`; `env -u CLAUDE_CONFIG_DIR claude auth login`
  for the default account), and its `--json` carries `signed_out` and `remedy`.
- **The sign-in limit.** A Claude login also has a hard end: its refresh token's `refreshTokenExpiresAt` in
  `.credentials.json`, about 28 days after the login. Past it no call refreshes anything, and the keepalive renews only
  the access token, so it cannot help. Measured 2026-12-13: a lead's account passed its limit overnight; each relaunch
  started a session that died printing "Login reached its time limit · Please run /login", which read as a dead role
  again, and the quorum relaunched it three times without a page (the launch itself had succeeded, so no restart failed
  and nothing marked the account). Now `accounts.signin_limit` reads that time from the stored sign-in, and once it has
  passed the account is signed out (`signin_failure` source `limit`) with no call needed, until a new login writes a new
  limit. A restart of a role onto a signed-out account that no other account of its provider can take is held, not
  launched (`health.signout_hold`): its action line says why and how to sign in, and the operator is paged once per role,
  account and reason; the role restarts on the first run after the login. Ahead of it, each health run pages the operator
  once when an account on its host comes within 3 days of its limit and once within 1 day
  (`accounts.SIGNIN_WARN_DAYS`, `health.signin_limit_pages`), with the login command; the record
  (`signin_limit_paged.json` beside `signin.json`) is the host's, so every shoal's quorum there pages it once, and a new
  login starts it over (a limit that moved by under an hour is the same login: the stored time is computed from a relative
  expiry, so a token refresh can write it seconds off). `shoal accounts` prints each Claude account's `sign-in limit
  <time> (<days> d)`, marked `SIGN IN AGAIN SOON` within 3 days.
- **Renewing a sign-in** (`shoal accounts login --account <name>`, `account_login.py`). Only a person can renew it, in a
  browser; what kept failing was the rest: which config directory, which command, which host, and whether it worked. The
  command starts the provider's own login (`claude auth login` for Claude, `agy login --no-browser` for Google) with the
  account's environment, without any other
  sign-in or session variable the caller has, in a transient user unit (`shoal-login-<provider>-<account>`) that
  outlives the caller. It reads the sign-in link the CLI prints, prints it, and mails it to the maintainer (one ledger
  message to `user`, uncut) with the account and host. Both CLIs take the pasted authorization code at a prompt (Claude
  also listens on localhost for a browser callback), and end when input closes; so the CLI runs on a pseudo-terminal the
  unit holds, and `--code -` reads the code from stdin and hands it in (a code as an argument is refused). When a link
  only comes back to localhost, the message names the port and the port forward instead. The unit watches for 30 minutes
  (`--timeout-min`, at most 120). For Claude, success is a stored `refreshTokenExpiresAt` later than the one before by
  more than a minute; for Google (which stores no fixed refresh limit), success is exit 0 with an updated token file or
  passing `agy login --status`. Either way `note_signin` records `signed_in_at` (`source="login"`), clears any failure,
  and mails the outcome. A timeout, a refused code or an early end stops the login process and is
  mailed too; shoal never writes credentials itself, so the old sign-in
  stands. One login runs per account (a lock the unit holds; a second call prints the running one's link and starts
  nothing). Another provider is refused with its command. The link carries one-time OAuth state and the code is a
  credential: both pass between caller and unit over a socket in a directory only the user can enter (`shoal-login/`
  under the runtime directory), neither is on a command line shoal starts for the login or in any file but the
  maintainer's message (the link only), and the log beside it (mode 0600) holds the CLI's words only for a failure,
  redacted. `[accounts] login_at_page = true` (off by default) has the sign-in limit page start the login, once per
  account and limit, and carry its link, the command that makes a fresh one (a link lives only as long as its login) and
  the one to run by hand; when starting fails the page gives those commands and the reason. The link stays in
  the maintainer's ledger message: the page channels (`features.health.page`) are told only that it is there. It starts
  nothing while the maintainer is offline: the page waits for the return, and the next one may start
  it.
- **Balance (spend down).** As a window nears its limit its remaining quota is used, not avoided: an account leaves
  service only at the reserve (`[accounts] reserve_pct`, default 2: enough to restart a role on another account,
  erring towards now and then reaching the limit and taking the restart-ready handover). An account's headroom in a
  window is its free share above the reserve over the share of the window still to run (at least an hour of it, at
  most all of it): the rate it must be used at for that quota not to expire unused at the reset. So 30% free with 10 h
  of a week left scores 4.7 and beats 60% free with 6 days left (0.68), and 50% free with 1 h of a week left scores 81.
  Its tightest window is its score, so a nearly spent week binds however fresh the 5 h window is (97% of a week used
  with 3 days left scores 0.02 beside a 5 h window not started). A window not started yet (no reset time) is a whole
  unused one (0.98). A window at or within the reserve, or a reached limit, scores 0 (no new session starts there);
  being on course to run out at the current pace no longer does (until 2026-11-20 the score was paced, so a window used
  heavily early read as no room: on 2026-11-19 both Claude accounts read "no room" for hours while one held 18% of a
  week that reset 15.8 h later, and roles past 85% of a week were moved off). A window that resets within `[accounts]
  reset_grace_min` (30) counts as the fresh window it is about to become: its roles ride it out rather than move, though
  a new session still avoids an account within its reserve now. Ties (two fresh 5 h windows bind alike) go to the
  account whose longer windows would lose the most. An account with no fresh reading is ranked last and never picked. `[accounts] select = "balance"` (the default) makes the best-scored account the suggestion
  (`accounts.choose`): the Actions dialog pre-selects it with its reason, `--account auto` takes it on the command line,
  and `shoal accounts` prints every score. `select = "default"` suggests the provider's default. The CLI never changes
  an account unasked: a handoff with no `--account` keeps the current one. **Rebalance** (`[accounts] rebalance = true`,
  opt-in): the health quorum's automatic context restart (`features.health.context_restart = "auto"`) starts the new
  session on the account the quota handoff's pick moves the role to (`accounts.balance_pick`, below), within the role's
  provider (`health.rebalance`), else on the account it had, and says so in its action; never onto a Claude account
  that has not trusted the shoal's folder, and never for another host's role. It took the best-scored account
  (`choose`) until 2026-11-26, and the share move then sent the role back: one rule now serves both, so neither undoes
  the other. A new session placed by hand (`--account auto`, the dialog) still takes `choose`.
  **The pool** is every provider in use on
  the host (`ui set ecosystems`) less `[accounts] exclude` (a list of providers): `--ecosystem auto` on handoff and
  add-role takes the account with the most headroom of any provider in it (`accounts.choose_any`), the dialog names it
  under the provider choice, and an excluded provider is neither picked across providers nor balanced among its own
  accounts.
- **Capacity.** Headroom is a share of an account's own windows, so accounts of different plans are compared by what
  each window holds: `[accounts.capacity]` names each account's plan or units (a default account by its provider's
  name), in units where one Claude Max plan is 100 (`accounts.PLAN_UNITS`: Codex Plus 18 and Codex Pro 125, the
  maintainer's 2026-11-18 estimates of 0.15 to 0.2 and about 1.25 of a Max plan per 5 h and per week; a number or
  `{ plan, units }` overrides). An account with none is 100, so a host that declares nothing compares raw headroom as
  before. Every pick (`choose`, `choose_any`) ranks by headroom times units over 100.
- **Provider pins.** An explicit `shoal handoff --ecosystem <provider>` (the CLI, or the app's Handoff dialog, which
  runs it) records `provider_pin` {provider, by, at, via} on the role in the spec (`restart --set-provider-pin
  SLUG:PROVIDER`), and automatic balancing keeps the role on that provider (`accounts.pin_of`), as `[accounts] pin`
  keeps a slug: a quota handoff picks among that provider's accounts only, and rebalance never changes a provider
  anyway. A move made by hand otherwise lasted only until the next automatic restart (2026-11-25: a role handed to
  Codex went back to Claude at its next one). A later explicit handoff to another provider moves the pin; `--no-pin`
  moves without one and clears one the role had, as `--ecosystem auto` (balancing's own pick) does; a handoff naming no
  provider leaves it. `shoal show` prints it on the role's row (`fill`, pinned to <provider>) and, with `--slug`, on a
  `provider:` line, which names `[accounts] pin` too. `[accounts] pin` still works, with no spec change.
- **Quota handoff** (`[accounts] quota_handoff = true`, opt-in). Each account's share is its weighted headroom over
  its windows of a day or more (`headroom(held=True)`: a 5 h window moves placed roles only at its reserve, so its
  swings within a few hours do not churn them; capped at a fresh window's, its units over 100, so an account near its
  reset with room to spare does not draw every role) over the pool's total, times the load running on the pool
  (`accounts.shares`). The share fades to nothing as a window reaches the reserve, so crossing it is no jump that could
  pull a role back; an account with little left and days to its reset (nothing to lose by waiting) so cedes a share to
  one whose quota would expire. The cap was the units themselves until 2026-11-26, against a score in plans, so it
  never bound: a week half left a day before its reset scored 3.4 against a fresh week's 0.98, and on 2026-11-23 each
  account's share swung between 3.8 and 7.3 of eleven roles within a day.
  - **Load is spend** (`accounts.balance_load`, `role_spend.py`): each role weighs its cost-equivalent per day over the
    last `[accounts] spend_window_h` (24) hours, in M base input tokens (the `context_cost` weights), summed over every
    session it held in that window (the current one and those its spec's generations name) with their subagents. Only
    this host's transcripts are read, incrementally (a byte offset per transcript in `role-spend.json` beside the usage
    cache); each host's quorum publishes its roles' spend on its `host-beat` (`spend`), and another host weighs those
    roles by the newest beat (the ledger stays the only path between hosts). A role whose spend is not known (another
    provider; a single-host shoal on another host, which does not beat) weighs as the mean known role; with none known
    every role weighs 1, the role count as before. Counting roles moved a quiet role as readily as a busy one: on
    2026-11-23 a role that spent 21M all week was moved 10 times in a day, each move a fresh session with nothing to do.
  - **One pick** (`accounts.balance_pick`, the health condition `quota-handoff` at a quiet boundary and `rebalance` at a
    context restart). Off an account near a limit (a window at 98% used, 100 less the reserve, outside its reset grace;
    an explicit `near_5h` or `near_week` still overrides) to the account furthest under its share that is not near one
    and can take a new session now, whatever the role spends. For share, only with hysteresis: the role's account over
    its share by the margin (`[accounts] share_margin_pct`, 10% of the pool's load), over by it for `share_hold_min`
    (30 min, recorded by each run in the health state, `balance_over`), and the move must cut the imbalance (|over
    here| + |over there|, less both after the move) by the margin too. So the role's own spend, its account's excess and
    the destination's shortfall must each be at least half the margin: a quiet role is never moved for share, and no
    move overshoots so far that a move back would pay. Nor does a share move leave its destination more than 25% over
    that account's own share (`accounts.SHARE_OVERRUN`): an account with little of its week left has a small share, and
    a busy role moved there would spend it out and be moved back as near its limit. Nor does it go to an account with
    less than `share_min_room_pct` (10) percent of its long windows left above the reserve (`accounts.room`, the
    amount left, where the share follows `headroom`, a rate): on 2026-12-14 an account at 97% of its week with 9 h to
    its reset read a 42M/day share, took both Claude roles for share, and lost them 5 min later as near its limit. A move back to the account the role
    left within 24 h needs twice the margin. The shares are over the whole pool; a pinned role (below) takes destinations on its own provider only,
    and rebalance takes them on the role's provider only.
  - **Holds** (`health.balance_hold`). At most one quota move per quorum run. A share move also waits out the role's
    `quota_cooldown_min` (360, was 60) since its last move of any kind, and this host's settle: 15 min since any
    shoal's share move here (`balance-moves.json` beside the usage cache), so the specs and readings catch up before
    the next pick (on 2026-11-23 two shoals' quorums moved a role each in the same minute, and a third moved one back
    three minutes later). A restart's share move waits out the settle but not the cooldown (the restart is no extra
    session); a move off a limit waits for neither.
  - **Replayed** on the week to 2026-11-26 (the health journals' moves and recorded shares, each role's spend from its
    transcripts): 86 Claude account moves happened, 55 of them back within 6 h, with a mean spend imbalance of 16% of
    the pool. The new rule made 13 (3 off a limit, 10 for share), none back, at a mean imbalance of 6.5% (no moves at
    all: 22%); asked at each of the 86 moments, it would have made 9 and held 7 more by the cooldown. A 5% margin made
    26 moves (and bounces with a 60 min cooldown), 20% made 8 at an 11% imbalance; the 6 h cooldown changed nothing at
    10% and removed the bounces at 5%, so it stays as the backstop.

  `[accounts.prefer] <provider> = [<slugs>]` names the roles that may be moved onto that provider (a small plan suits
  roles with short items). A role is handed over as a context restart is: in `auto` context mode at any quiet boundary
  once its start doc meets its contract, else when it marked itself restart-ready; through `park.move_args`, as
  `shoal handoff` builds a move, so a role taken to another provider gets that provider's `[provider_defaults]` model
  and effort. `[accounts] pin` lists roles kept on their own provider, as a role's provider pin keeps it (above).
  `shoal accounts` prints each account's units and plan, and each account's roles and spend against its share.
- **Quota fallback** (`[accounts.models]`, `quota_fallback.py`, opt-in beside `quota_handoff`). Balancing shares roles
  out among accounts; this asks whether a role's provider will last at all. `<slug> = ["<provider>[:<model>[@<effort>]]",
  ...]` is a role's set, its home first, and a set of one never moves. It is no balancing rule: a provider that lasts
  keeps its roles however uneven the spend is, and a role with a set changes provider in no other way (for share it
  moves among its own provider's accounts).
  - **Will it last** (`outlook`). The usage meter keeps each account's readings of its windows of a day or more for 26 h
    (`subscription_usage.keep_sample`, at most one per 10 min). The burn is the sum of their rises per day over the
    provider's signed-in accounts, in percent times units, as a low and a high end, since a reading is a whole percent.
    Relief is the first reset that gives back at least half an account; smaller ones on the way add to what is left. The
    provider is short when the LOW end of the burn passes what is left by 10% before relief. It needs 3 h of readings,
    and one account nobody could read means no verdict. The case it was built for (2026-12-15): one account 6% into its
    week and burning about 40% a day, the other at 97% with 3.4 days to its reset.
  - **The move** (`pick`, through the quota handoff's path and quiet boundaries, at most one per quorum run). A provider
    short for 60 min (`fallback_short` in the health state), or with nothing left, sends the role to the first other
    entry of its set that can take it (`share_min_room_pct` of room, and whose short window lasts at least
    `[accounts] fallback_min_window_min`, default 90 min, or until it resets, at its present burn plus the moved role's
    recent rate), with that entry's model and effort. When an entry is skipped for its short window, the next entry is
    checked; with none left the role stays where it is and the reason is reported, unless its own provider can
    take no session now: then 30 min are enough. A spent 5 h
    window alone moves no role off its home; it does send a role away from the provider it fell back to. The role
    returns once its home, at the HIGH end of the burn and with the role's own added, would reach relief with a quarter
    to spare, and not within `quota_cooldown_min` of its last move.
  - **Turn-end trigger on exec harnesses** (`exec_harness.maybe_request_quota_fallback`, `health.check_quota_fallback`).
    When a Codex, Muse or Google Antigravity turn ends on a usage limit (`exec_harness.quota_hint`), the runner
    releases the turn lock and spawns `shoal quota-fallback-check --ecosystem <eco> --session <id>` in the background.
    That runs the same `health.py` decision (`balance_observe`, `quota_condition`, `balance_hold`, `context_restart`,
    `balance_moved`) for that role only, under `health.lock`, with the same model-set, pin, offline and one-move rules.
    If nothing moves, `health.json` stays untouched.
    A turn cut off this way leaves the role's status `active`, which the quiet boundary above does not cover, so
    `evaluate` asks the same decision for such a role on every later run too (`limit_ended`): the first check can
    still read a window just short of spent. Measured 2026-12-20: a role sat 21 min through ten health runs.
  - **One role at a time, on every host.** Each change of provider, by hand or automatic, is recorded on the role
    (`provider_moved` {from, to, at}), and the spec travels with the ledger. The burn is measured from the newest such
    move onto or off the provider, so a second role waits about 4 h for a rate that shows what the first move did.
  - **Who it may move.** Nothing while the maintainer is online unless `[accounts] fallback_online = true`. An explicit
    handoff to a provider other than the set's home keeps the role there. An `opencode` entry names its model and counts
    only while that model is free (`gpu_watch.free_check`); a role on one that stopped being free leaves it. With
    `[accounts] fallback = ["<provider>"]`, a role with no set may go there too, only while the maintainer is offline and
    its provider is within 6 h of empty, never one `[accounts] pin` names. A slug in both `pin` and `models`, an unknown
    provider or one named twice is ignored, and `shoal accounts` says so beside each outlook and set.
- **Readings on every host.** Balancing reads only the host's cached usage readings, which the UI feeder filled, and
  the feeder runs only on the operator's machine: measured 2026-11-25, a second host running five roles had no reading
  for a week, so its quorum never moved a role off an account near its limit, an automatic restart there could only
  fall back to the default account, and its declared accounts' sign-ins were never kept. Each health run on a host with
  a local role now calls `accounts.refresh_readings` when `quota_handoff`, `rebalance` or `keepalive` is on:
  `subscription_usage.collect` over every account balancing may choose among, under its host-wide lock and per-account
  poll interval (so at most one read per account per interval, beside the feeder's), with `keepalive` before a Claude
  account's read.

`doctor` prints every resolved value, the host profile (the harnesses of the roles that run here) and
the clock state. The providers (resource leases, wait targets, the board
source, harness adapters) and their contracts are in [`providers.md`](providers.md).

**Several hosts.** One shoal's roles may run on several hosts that share the ledger remote; the remote
is the only coordination path (no host-to-host connection is needed for correctness).
- **Locality.** The spec's `home` names the host for group duties; each role's `server` names its host,
  empty meaning home; an empty `home` is a single-host shoal. `roles.is_local(role, spec)` compares with
  config `server` and is the one test: health evaluates, sensors wake and `request_wake` delivers only for
  local roles, and `restart --only` and `aux-launch` refuse a remote role and print the
  `ssh <server> shoal ...` line. `start` and `add-role` record a remote role and launch only this host's
  roles; a full `restart` on a multi-host shoal restarts this host's roles. Mint on home, then launch each
  remote role on its host. A remote role is watched, woken and launched by its own host. A `next --peek` from
  another host names the role's host for its watcher instead of reading that host's stale or absent sidecar, and for
  its mail: the read cursor (`mail-read-<slug>` in the state directory) is on the role's host, so the peek gives the
  count since what it can see and the line to run there, and lists nothing as unread.
- **Shared files.** Role files have one writer. `user` and `shoal` are written from any host, so the
  append-only writer files merge by union: `ledger.sync_pull` ensures the rule in the clone's
  `.git/info/attributes` (in force for every rebase) and commits it to `.gitattributes`.
- **The spec** is JSON and cannot merge by union: `cli.persist_spec` pulls under the clone's lock, applies
  only its own changes (the spec as loaded, `ShoalSpec.base`, to as saved: `merge_spec`, roles by slug and
  field, generations by `gen`) onto the fresh copy, and on a rejected push undoes only its own commit and
  merges again. A key both hosts changed keeps this host's value and is printed as a conflict, with three
  exceptions for a writer whose base predates a newer write (a restart holds its base for minutes: it loads
  the spec, launches, verifies each launched role for up to 10 minutes, then saves). The `incarnation`
  (and `gen`) never decreases: a writer that moved it saves the larger of its own and the remote's. A role
  whose `session` both sides moved keeps the newer binding, ranked by the role's `seq`, then the
  incarnation, then that incarnation's launch time (`started_utc`); when the remote's ranks higher, none
  of this writer's binding fields (`session`, `seq`, `parked`) land, so a stale full-id adoption or park
  cannot rebind a relaunched role either. A generation record both sides changed keeps the remote's when
  the remote is at a higher incarnation, or at the same one with a record that started later. Measured 2026-12-01: a health relaunch saved 10 minutes after it
  loaded the spec, while another role's restart and an operator restart of the same role had landed. Its
  session change was a both-sides conflict that kept its own value, so the role went back to the relaunch's
  failed session, the incarnation went back one, the previous generation's end time was rewritten, and the
  next restart reused a generation number. A stale writer's relaunch of a role nobody else touched still
  lands; its generation record does when the remote holds none under that number.
- **Host names are labels, not identities.** A host's `server` (config, default its host name) is the name
  roles and beats use; nothing authenticates it (push access to the ledger remote is the only authority).
  It must be unique among the hosts of a shoal, or two hosts treat the same roles as local. That is
  detected, not prevented: every beat carries a hash of the machine id, and a host that sees its own
  name beaten by another machine raises `host-name-clash` (a page: rename one host). Role slugs are
  unique per shoal by spec validation, since a slug is a ledger writer file.
- **The overview** shows `home` and, on a multi-host shoal, each host's last beat in the header (the contract's `hosts`, empty on a single-host shoal) and a
  `host` column in the role table; the Herdr sidebar gets a `$host` token (empty on a single-host shoal).
  **One view for every host.** A session resolves only through its own host's harness (`claude agents`,
  its OpenChamber), so a viewer attaches a remote role by running that host's `shoal view` over ssh. Routes
  are private host configuration (`[hosts.<server>]`: `ssh`, optional `resolve`, `ssh_opts`, `cli`), never
  in a spec, and the ssh key is the only authority. A MagicDNS name is resolved with `tailscale ip -4` by
  default, so a host whose resolver does not accept tailnet DNS still reaches it. With a route, a remote
  role gets a card and `shoal view` attaches over ssh (a fast failure retries every 30 s rather than taking
  an exclusive attach over); `doctor` checks each route. Without one, `shoal view`, a stale card and the
  asks popup refuse to try (answer a remote role by mail).
- **Test write guard** (`SHOAL_TEST_GUARD`, `config.guard_write`, `tests/selftest_env.py`,
  `tests/selftest_lib.sh`). Both `selftest_lib.sh` and `tests/selftest_env.py` (imported first by
  every `tests/test_*.py`, enforced by `tests/test_test_guard.py`) record `SHOAL_TEST_REAL_HOME` and
  any pre-existing live XDG, harness or host-config paths in `SHOAL_TEST_PROTECTED`, redirect `HOME`,
  the XDG directories and `SHOAL_*` state paths into a fresh scratch directory, clear inherited
  `CLAUDE_CONFIG_DIR` and `CODEX_HOME`, and export `SHOAL_TEST_GUARD=1`. As a second line of defense,
  shared write helpers (`standalone.save_standalone`, `ui_status.save_ui_config`, `ui_status.write_cache`,
  `ui_status.claude_rows_cached`, `accounts._write_signin_doc`, `subscription_usage.collect`,
  `health.signin_limit_pages` and `signin_watch_pages`, `jobs.ensure_slice`, `claude_daemon.write_slice`,
  `priority.write_marker`, `ui_app.save_opened`, `ui_launch.remember`, `ui_runs.root`, and `ui_herdr`
  config and unit writers) call `config.guard_write(path)`, which resolves symlinks and raises
  `config.TestGuardError` (a `RuntimeError`, never swallowed by `except OSError:`) for any write under
  the real home's config, state, cache, share or harness homes, `/run/user/<uid>`,
  `/tmp/shoal-ui-<uid>`, the repository's `config/host.toml` or `config/usage.env`, or any path in
  `SHOAL_TEST_PROTECTED`.
- **Clocks.** Events are stamped by the writer's clock, the fold orders by them and conditions are ages:
  `doctor` fails a host that is not NTP-synchronized.
- **Per host:** `install-systemd` installs this host's set (health and lanes for its roles; the board digest on home
  and on every host where a self-filling role runs, since `next` reads its own host's digest; the pipeline sensor,
  reconcile and report on home only); every host with a live role writes a `host-beat`
  system event and home pages `host-silent` for one that stops; a Claude role's detached watcher runs
  on its own host and resumes its session there; `upgrade` off home leaves the spec's tooling and
  features to home. Still open: telemetry merge for reports ([`limitations.md`](limitations.md) section 2). The providers (resource leases, wait targets, the board
source, harness adapters) and their contracts are in [`providers.md`](providers.md).

**Harness-specific verbs**, the only non-neutral surface:

| verb | Claude Code | opencode |
| --- | --- | --- |
| start a session | `claude --bg` with the brief | a server session, the brief as its first prompt |
| wake own session from its watcher | the background command exits (task notification) | a send to its own session id |
| session wake (`Backend.wake`) | wake-request file, else a direct wake (`claude --bg --resume`) | a send |
| liveness, between turns | `claude agents --json` turn `state` (`done` between turns, `working` mid-turn, `blocked` on a question); never `status`, which reads `busy` while any background task (the role's own `ledger-watch`) runs | the server's session status |

## 9. Telemetry and reports

- **Streams:** `session_transition` events from `queue` and `transition`; `watch_event`s for
  ledger wakes (`ledger-wake`, emitted once per wake that reached the role, after its delivery took, with the
  `channel` it went by and its `causes`; `wake-deferred`, once when a deferral starts), health actions (condition and ladder step), job starts and verdicts, pool placements
  (`placed`, `moved`, `lease-granted`, `overrun`, `reserved`, `released`, each `placed` and `moved` carrying the hosts considered and
  their predicted starts), and digest refreshes; `handover` phases; one `pruned` event per removed incarnation (in the owning group's telemetry, or
  `<data_root>/_host/telemetry/` for standalone and matcher sessions); reconcile ground truth from GitHub (timer at 04:07 and 16:07); and the ledger itself.
- **Pin:** each event carries a `run` pin: the protocol skill's blob sha, the scripts' shas and the
  schema version, read from the checkout the package runs from.
- **Identity:** time in state is keyed by role slug; anything unresolvable counts as one
  `unresolved` bucket, never a row.
- **Reports** (`report`, and a weekly timer): outcomes, time in state, transition quality, wait
  discipline, wake efficiency (delivered wakes in classes A, B and C, below; §13 counts A and B), ledger economics, health actions, job units, digest refreshes, host
  memory-pressure fires and harness reaps, and a verdict section. Time in state there is ledger
  status time, not work time (see below).

### Role time accounting

`shoal/role_time.py` (`shoal role-time report`) charges every second of a configured foreground
role's membership to exactly one class and event: work, a non-idle wait, idle, unknown or excluded.
Average Active Roles (AAR) is work plus non-idle waits per elapsed second; Role Work Fraction is work
over eligible (non-excluded) role-time. Unknown time is never redistributed: reports carry lower
and upper bounds and coverage. The module is pure: adapters build observation snapshots from
host-local caches and the ledger clone, and it never fetches, probes a harness, calls a provider,
wakes a role or runs a model turn.

- **Work comes from the native turn state**, not ledger status: the ledger records the status a
  role sleeps in at the end of a turn (§4), so a turn inside an unchanged `waiting` status is work.
  Ledger `active` with no turn running accrues no work. A positively identified blocking phase
  inside a turn is a wait; an open native question is `wait:user-prompt`.
- **Between turns the ledger classifies** (policy `role-time/v5.1`): waiting substates map to wait
  events (a `lease:` target wins over the nominal CI substate; a `local-ci` wait on a `job:<name>`
  started with placement whose lease has not been granted yet is `wait:lease`: the home job meta's
  `lease_granted` decides, which the role's `job wait` supervisor copies back for a remote job, with
  this host's grant marker as a fallback for a local one), explicit `paused` and `offline` are
  excluded, and an idle status is classified by its queue. Any runnable item (no blocker, or a
  resolved or expired one under `blockers.py`) makes the role `wait:self`: it has work it is not
  doing. Only when every item is non-runnable is the role in a blocker wait, with the blockers'
  shared kind, `mixed`, or `unverified`. An empty queue (or `queue-empty`) names who owes the role
  work: a requested refill is `wait:refill`; a `fill: assigned` role is `wait:assignment`; a
  `fill: self` role whose recorded priority table is fresh and empty is `wait:sources` (both human
  waits); anything else stays `idle:no-work`. The table read is recorded by
  `worker.candidate_items` after a successful read (`<state_dir>/sources-<slug>.json`, believed for
  2 h), never fetched by the classifier. Park is excluded; freeze and user-offline are not
  exclusions.
- **Policy versions**: snapshots from a `role-time/v5` segment keep v5 semantics (without the two
  v5.1 rules above); snapshots read from a journal segment stamped `role-time/v4.1`, or from a
  journal written before segment headers, keep v4.1 semantics (`idle:ready-work`, `idle:no-work`
  for the cases above), so an old report reads the same. The observer closes a live segment
  written under another policy before appending, so a segment's header describes all of it.
- **Session-less roles** (v5.1): a role with no session recorded in the spec (not a missing process)
  whose declared status is `paused` or `offline` is excluded; one that is idle with no session stays
  `unknown:session-missing`, so a role that should be running but is not stays visible.
- **Dormant Claude sessions**: a background job whose turn ended (`done`, no worker pid) while its
  ledger watcher is alive and armed for the same session is between turns, not missing; the probe
  reports it as `between` and the ledger status classifies it. The watcher sidecar is host-local,
  so this is decided where the session runs and travels in the native cache.
- **Population exit**: a `role-removed` system event, or a `role-moved` one to another shoal (written by the `shoal` writer), ends the role's
  membership at its `ts`; a role added back later keeps its later spans. A role that leaves the
  spec without that event gets a closing membership record at the first tick that no longer finds
  it. Membership is rewritten whenever it changes, and the last record for a role wins.
- **Freshness and validity are separate**: each source carries its last successful read and a
  budget; past it the time is unknown. Wait and blocker expiry change the attribution, not the
  coverage. Intervals split at every source deadline and blocker expiry.
- **Two clocks**: `account()` is the reconciled event-time view; `Accumulator` is the live
  observation-time view, which never backdates a late record (it counts it), zero-initializes every
  role, class and event series, checkpoints atomically, charges a restart gap to `unknown:gap` and
  starts a new epoch when its checkpoint is lost. Its Prometheus text carries no host or session
  label, so a handoff does not split a role's series.
- The report reads observation JSONL (segment, membership and snapshot lines; line order is append
  order for same-time records). `--input` takes the live journal, its directory or one segment: the
  live path reads every closed daily segment beside it (compressed or not) and then the live file.
  The classification policy version travels with every report, beside the policies stamped in the
  segment headers it read (`segment_policies`; journals written before rotation carry none).
- **Adapters** (`shoal/role_time_adapters.py`) build those records and stay read-only toward every
  role: no queue write, no wake, no model turn, no live provider call. `shoal role-time
  native-status --spec S` probes the sessions running on the current host and writes a per-host
  cache (`resources watch` refreshes the same cache each sample for every live group with a role on its host): Claude through
  `health.claude_liveness`, Codex and Muse through their exec lock plus durable-session-file
  activity, opencode through its status line. An attached but idle interactive client is never work:
  quiet reads as between turns, moving or unreadable activity is a raw state the classifier charges
  to unknown. `shoal role-time observe --spec S [--watch S] [--prom-dir DIR]` is the home-side
  integrator: it folds the ledger clone (freshness is the clone's last fetch, `.git/FETCH_HEAD`
  mtime, believed for 180 s; `--pull` refreshes it on an interval), runs `blockers.check(...,
  live=False)` with each blocker's expiry and evidence kind, merges local probes with any
  `--native-cache` files and with every other host's own cache (freshest source timestamp wins; a
  stale cache is unknown time, visible in coverage), appends observation JSONL under the shoal's
  state directory, and
  writes the accumulator's Prometheus text atomically with source-timestamp, eligibility and
  observation-error series beside the counters. Population comes from spec and generation history:
  `fill: none` roles are background unless `features.role_time.foreground` names them, and
  `features.role_time.background` forces a role out. For roles whose session runs on another host
  (`server`), the observer reads that host's native-status cache each tick over its `[hosts]`
  route (§12; `ssh <route> cat <state_dir>/role-time-native.json`, a file read, never a harness
  probe), keeps a copy beside the journal, and reports `shoal_role_remote_cache_ok{server}`; a
  failed read keeps the last copy, whose per-role timestamps age into unknown time. A host without
  a route is not read. `--no-remote` turns this off. The journal rotates at the UTC day boundary:
  the live file becomes `<stem>-YYYYMMDD.jsonl` and is gzip-compressed (about 37x on real journals),
  and the new live file opens with a segment header (`{"type": "segment", "policy", "opened"}`) and
  every role's membership spans in full, so the last membership record for a role wins when
  segments are read together. A journal written before rotation existed closes under the day of its
  first snapshot. Compressed segments older than `--retain-days` (default 365) are removed; a
  closed segment left uncompressed by a crash is compressed at the next rotation. The live
  accumulator follows current membership every tick either way.

### CI wait by repository (`shoal ci-wait`)

`shoal/ci_wait.py` measures how long each configured repository makes a change wait for CI, and why,
from three sources. Repositories come from `features.ci_wait.repos` in a spec; nothing in the code
names one.

- **GitHub Actions**: per workflow job, queue time (job created to started) and run time, with the
  attempt, from `gh api` (the runs list is read one UTC day at a time, since it caps at 1,000
  results; a run's PR comes from `commits/{sha}/pulls`, cached, because a run's own `pull_requests`
  is often empty). A pass re-reads the last two days for late completions and reruns, and fetches
  jobs only for runs whose `updated_at` changed since the last pass (persisted).
- **The Azure Pipelines gate**: per build of the repository, the approval wait (the timeline's
  `Checkpoint.Approval` record, where a serial gate queues) or, with no approval, queue to first job
  start, plus run time. Builds link to their PR head through `triggerInfo` (`sourceVersion` is the
  merge commit). `az` runs under `bash -lc`, so its credential stays in the login environment.
- **Local CI**: `shoal job` records (a job's lease wait before `lease_granted` and run time after it: a placed job
  records its grant, an unplaced one gets it from its waiter's budget check once a process of its unit holds a lease;
  `unleased_cpu` marks one that did CPU work with none; the repository is the placement record's, else matched from the working directory by
  `local.paths`, else unattributed) and the resource sampler's observed lease reservations (direct
  test runs; the holder is matched to a repository by `local.holders`; a holder naming the gate's
  own build is marked `gate` and not counted twice). Research jobs are not CI.

Per PR head, **CI complete** is the last completion among every check counted on that head:
GitHub jobs plus gate builds, minus the repository's `ignore` patterns (workflow, job or pipeline
names), or exactly its `required` patterns when given. Records go to `<data_root>/_ci_wait/
<owner>__<name>.jsonl` (append-only; the last record for a key wins) with a cursor state beside them.
`shoal ci-wait observe --spec S` runs one incremental pass (`--watch S` repeats it, re-reading the
spec each pass; `--prom-out F` then writes Prometheus text atomically); `shoal ci-wait report --spec S
[--repo <owner>/<name>] --since T [--json]` prints push-to-CI-complete and gate wait (p50, p95),
GitHub queue and run time, local lease wait and run time, job-minutes per PR head and rerun share,
run time per PR head for the self-hosted GPU gate and for GitHub-hosted CPU CI (average, p50,
p95, max; a GitHub job on a `self-hosted` runner is not hosted time), and the counted checks
with the most wait per PR head. The Prometheus text holds gauges per
repository for 24 h and 7 d windows ending at the pass (quantiles do not aggregate, so they are
computed here): `shoal_ci_wait_pr_heads`, `shoal_ci_wait_push_to_complete_seconds` and
`shoal_ci_wait_gate_wait_seconds` (quantiles 0.5 and 0.95), `shoal_ci_wait_seconds` by source and
phase, `shoal_ci_wait_head_run_seconds` (source `gate` or `github_hosted`, stat `avg`, `p50`, `p95`,
`max`), `shoal_ci_wait_job_minutes_per_head`, `shoal_ci_wait_rerun_share`, and
`shoal_ci_wait_check_wait_per_head_seconds` for the ten checks with the most wait (7 d), plus
`shoal_ci_wait_source_errors_total` and `shoal_ci_wait_last_success_timestamp_seconds`. Labels never
carry a SHA or PR number. The weekly report (`telemetry/shoal_report.py`) adds one line per
configured repository from the same store, with no provider call.

### CI efficiency (`shoal efficiency snapshot`)

`shoal/efficiency.py` turns the ci-wait store and the role-time journal into one row per repository
and UTC day, and one per shoal and day, so CI rules and infrastructure are tuned against a number that
does not reward splitting work or skipping checks.

- **Throughput** is merged code lines: additions plus deletions of the PRs merged that UTC day, less
  paths matching exclusion globs (lockfiles, pinned CI requirements, notebooks, generated code,
  vendored trees; fnmatch, so `*` crosses `/`; `[efficiency] exclude` replaces the list). A PR count
  is never a throughput number on its own. The merged PRs come from one GitHub search per week of
  days (the query reads a day either side and keeps the merges inside the UTC days), paced for the
  search rate limit and retried after a backoff. Search does not follow a transfer or rename, so each
  configured repository is searched under its current name (one REST lookup, which follows the
  redirect; the configured name stays the rows' key). Each PR's file list comes from the files endpoint
  and is cached for good beside the rows, since a merged PR does not change. A file list read only in
  part is not counted (nor cached), and the row says how many PRs it could not count.
- **Cost** is the day's CI from the ci-wait store: job-minutes (counted GitHub jobs, gate builds,
  local `shoal job` runs and direct lease holds, whatever became of the change) and CI wait (push to
  CI complete per PR head that completed that day, plus local CI lease wait and run). Each merged PR
  also carries its own CI: every PR head the store saw for it, on any day.
- **Ratios** divide sums: lines per CI wait hour, lines per CI job-minute and job-minutes per merged
  PR, and again per PR size bucket (`[efficiency] buckets`, default under 50, 50 to 500, 500 or more
  counted lines) as the median over the bucket's PRs of each PR's own lines per CI cost, so many small
  PRs do not look efficient just because each is cheap. No CI minutes at all reads as not measured,
  never as free.
- **Guardrails** sit beside every ratio: rerun share (PR head minutes on attempts after the first),
  failed gate builds and gate approvals, merged reverts and PRs some later merge says it reverts
  (`Reverts <owner>/<name>#N`), and local CI jobs that did sustained CPU work without a lease (the
  job record's `unleased_cpu`; `unleased_cpu_observed` counts the records new enough to say).
- **Per shoal** (`--role-time-spec`, repeatable): the day's role time read from the observer's
  journal (`<role-time-dir>/<sid>/role-time-observations.jsonl`, else the shoal's state directory)
  the way `role-time report` reads it, with closed segments more than two days before the first day
  skipped and one difference: a role a segment header leaves out stopped being a member when that
  segment opened (the report keeps an older open span, charging a role removed from the spec as
  unknown ever after). The row holds work, wait and unknown seconds, the local-CI, remote-CI and
  lease waits, and the ratios: CI and lease share of eligible role time, AAR, RWF, coverage and the
  merged lines of the shoal's repositories (its spec's `repos`, else its ci-wait ones) per role CI
  and lease wait hour, and the lease share alone. Below `[efficiency] min_coverage` (default 0.5)
  the ratios are empty, not 0; a repository with no counted row that day is listed in
  `repos_uncounted`.
- **Sources** (`by_source` on a repository row): the day's seconds per source, the ledger the review
  ranks waste from: `github run`, `github queue` and `github rerun` per counted workflow and job,
  `gate wait` and `gate run` per pipeline, `local lease wait` and `local run` per host, and `direct
  hold` per lease key and host. Rows written before sources were kept have none, and a window
  without them reports a source metric as unknown, not zero.

`shoal efficiency snapshot --spec S [--day D] [--backfill N] [--role-time-spec R ...]` computes the N
days ending with D (default yesterday) for every repository in the spec's `features.ci_wait.repos`
(`--repo` narrows), replaces those days' rows in the JSONL (`--out`, else `[efficiency] out`, else
`<data_root>/_efficiency/efficiency.jsonl`) and prints one line per row (`--json` for the rows). A
day GitHub cannot give keeps a stored row that has its merges, else gets a row with `merged` empty,
and the command exits 1. Rollups over a window (`efficiency.rollup`) pair lines with the cost of
the same days only, and leave a shoal's low-coverage days out of its ratios. `--prom-out F` writes
gauges for the last stored day and the seven days ending there (`shoal_efficiency_merged_lines`,
`_merged_prs`, `_lines_per_ci_wait_hour`, `_lines_per_job_minute`, `_job_minutes_per_merged_pr`,
`_ci_job_minutes`, `_ci_wait_seconds`, the guardrails `_rerun_share`, `_failed_gates`,
`_reverted_prs` and `_unleased_cpu_jobs`, per size bucket `_merged_prs_by_size`,
`_bucket_lines_per_job_minute` and `_bucket_lines_per_ci_wait_hour`, per shoal `_ci_lease_share`,
`_aar`, `_role_work_fraction`, `_role_time_coverage` and `_lines_per_role_ci_wait_hour`); labels are
repository, shoal, window and bucket, never a PR number, title or SHA.

### Wake economy (`shoal/wake_economy.py`)

A wake is worth its turn only if the woken role does something with it. Measured 2026-11-03 to 12-03 over two shoals
(896 wakes read from the role transcripts): 25% of delivered wakes wrote nothing to the ledger or only bookkeeping, while
the old §13 rule (any ledger write within 30 minutes counts as action) flagged 0.8%, and the watcher's own telemetry
overstated wakes: it emitted `ledger-wake` before delivering, so a deferred delivery was logged again every tick (one role
logged 2,176 deferred attempts in a week that delivered 4).

- **Delivered wakes:** the watcher emits `watch_event kind=ledger-wake` after a delivery took (Claude `resume` or
  `stop+resume`, `exec`, `send`, `print`, `exit`), with `channel` and `causes`: the health condition names of a wake
  request, `msg`, `msg-request` (a peer's or the maintainer's request), `offer`, `board`, `job` or `lease` (a resolved
  wait target), `wait-resolved`, `claim-lost`, `withdrawn`, and the seconds it took (`wait_s`, `slot_s`, `deliver_s`;
  §4, "Where a toggle's time went"). `note` keeps the item classes (`HEALTH,MSG`) older readers
  split on. A failed delivery emits nothing; a deferred one emits `kind=wake-deferred` once per deferral episode (the
  sidecar's `deferred_since`, cleared by a delivery or when nothing is left to deliver). The health quorum's direct wakes
  (`<conditions> stepN:wake -> resume`, `stop+resume`, `opencode-send`, `codex-send`) count too; its `wake-file` wakes
  are the watcher's to deliver and are counted there. Events written before this rule (`channel=ledger`) are read with
  a repeat of the same note within 10 minutes collapsed.
- **Classes**, from the ledger alone (no transcript read, so every harness is measured the same way), over what the
  woken role wrote from the wake until its next wake or an hour: **A** no write; **B** only a same-target wait, an ack
  after a wake that was not a request, declines of what woke it, a queue whose active and next did not change (or whose
  reason says it was judged again), or other bookkeeping; **C** a claim, a done, an offer, a release that is not a
  decline, a wait on a new target, a queue whose active or next changed, a job start, or a substantive msg (60
  characters or more; an ack counts when a request woke the role). A and B are unproductive. `shoal report` §13 and its
  wake efficiency section use these classes.
- **Cost:** where a harness's transcripts can be read on the host (`COLD_READERS`: Claude today; another harness adds
  its two readers there), the cold-wake cost of a woken turn is its first call's cache write when more than half the
  context was written fresh, weighted as `context-report` weighs it, and a new incarnation's first turn is measured as
  the tokens it did not read from cache. A wake on a harness without a reader, or on another host, is `uncosted`, and the
  per role-day cost scales the costed wakes up to all of them rather than read the rest as free.
- **Rows:** `shoal efficiency snapshot --role-time-spec R` adds a `wakes` block to each shoal day row (delivered, role
  days, A, B, C, unproductive causes, cold cost, fresh first-turn tokens, and the role start docs whose header is over
  its repository's cap, `startdoc.header_stats`, as of the snapshot). A role-day is a role with a delivered wake or a
  ledger write that day. It reads the shoal's local telemetry and its ledger clone, never syncing or writing either.

### CI efficiency review (`shoal efficiency review`, `shoal efficiency experiment`)

`shoal/efficiency_review.py` reads only the snapshot rows and an experiments log (no GitHub, no
ledger, no model call). `shoal efficiency review [--day D] [--baseline START:END]` compares the seven
days ending with D (default the newest row) with the seven before and with a fixed baseline window
(`[efficiency] baseline`), per repository (lines per job-minute and per CI wait hour, job-minutes per
merged PR and per PR head, mean push to CI complete, gate wait per build, merged lines and job-minutes
per day, and the guardrails: rerun share, failed gates per gate build, reverts per merged PR, unleased
CPU jobs per day) and per shoal (CI and lease share, lease share, AAR, RWF, coverage, lines per role
CI wait hour, and the wake economy: delivered and unproductive wakes per role-day, the unproductive share, cold-wake
cost per role-day, fresh first-turn tokens per new incarnation, start docs over the header cap; with a table of the
current window's unproductive wakes by cause). Rows written before the wake economy have no `wakes` block, and a window
of them shows those metrics as `-`. It ranks the largest sources of waste in the current window from `by_source`, split
into CI time and waits, each with minutes per PR head against the previous and baseline windows. It
writes `efficiency-review-<D>.md` (`--report-dir`, else `[efficiency] report_dir`, else `reports/`
beside the rows) and prints the path; `--dry-run` prints the report and writes nothing.

The experiments log (`--experiments`, else `[efficiency] experiments`, else `experiments.jsonl`
beside the rows) holds one line per rule or infrastructure change: its scope (a repository or
`shoal:<id>`), the metric it should move (`source_minutes_per_head` takes a `source` glob), the
predicted change (relative, or a value `to` from a value `from`), the UTC day it took effect, and
optionally its `before` window and the first day of its `after` window. A later line with the same
`id` replaces it, so a pending change (no date) opens when logged again with its date; `shoal
efficiency experiment` appends one after checking the metric name. Each review judges every open
experiment once its after window (the first 14 days from the day after the change) holds three days:
`keep` when the metric moved the predicted way by at least half the prediction and more than the
noise floor (10%, `noise` per experiment), `revert` when it moved the other way by more than the
noise floor, else `inconclusive`; a guardrail of the scope worse by more than its tolerance turns a
keep into inconclusive, and experiments on one scope whose after windows start within a week of
each other are marked as overlapping (lines for one change, the same `ref`, are not). The verdict is
appended to the log (a re-run for the same day replaces its own); it is final once the after window
holds seven days, or after 28 days open, and a final verdict closes the experiment.

The review wakes no one by default. `--wake-seat <label>` (or `[efficiency] review_seat`) then
delivers one message to that saved standalone seat on this host, the way an operator handoff asks a
seat for a checkpoint and only between its turns, asking it to propose at most three experiments
for the log; the review itself never changes a rule.

## 10. Live upgrades

`shoal upgrade --spec <spec> [--pull] [--dry-run]` says how each change reaches a running group before it
changes anything. `--pull` first fast-forwards shoal's own checkout, here and on every other host the shoal's roles run
on (`upgrade --pull-only` over each `[hosts]` route), then upgrades on the code just pulled (it re-executes itself):
for any install that runs shoal from a git clone, with no configuration management of its own. It refuses a checkout
with uncommitted tracked changes, a detached HEAD, no upstream, or one that cannot fast-forward. A host whose shoal
predates `--pull-only` is pulled by hand once.

| class | what | how it arrives |
| --- | --- | --- |
| live | code loaded per run or invocation (health, digest, matcher, report, `next`, `queue`, `show`) | the next timer run or command |
| re-arm | code a running watcher executes (`ledger-watch`) | `--rearm lazy` (default): at each role's next wake (a detached watcher reloads itself in place when the code changes); `--rearm now`: one wake per stale `ledger-watch` |
| brief | `briefs.py` text | the next restart; `next` and `queue` output carry rule changes now |
| restart | a spec change a live session depends on (model, harness) | never done by `upgrade`; `restart --only` does it |
| ui | the operator UI's feeds (`shoal-ui-feed`, and the lattice's `shoal-graph-feed`) | each one running is restarted on any module change (they keep the protocol modules loaded); with `--pull`, on every host whose checkout moved too; they only read, so no session is woken |
| resources | the resource sampler (`shoal-resources`, `resources install`), which runs the reservation sweep | restarted on any module change when installed here (running, or enabled); with `--pull`, on every host whose checkout moved too; it wakes no session. It also re-executes itself when its code changes on disk ("Host resource observations", section 12), so a host pulled another way follows within about a minute |

A selftest's `upgrade` (its unit dir redirected by `SHOAL_SYSTEMD_USER_DIR`) restarts no unit: the user manager's
feeds and sampler are the live install's.

The command refuses a dirty package tree, runs the selftests (`upgrade.SELFTESTS`, each one's time printed; one that is not
finished within an hour is stopped and reported like a failure, with its last lines), diffs the package against the
spec's recorded `tooling.sha`, applies `--enable`, `--disable` and `--set` feature edits, records
the new sha with a ledger `system` event, and re-arms per `--rearm`. It also syncs the user-scope
copies of the package's skills into every `skill_homes` entry: sessions load `shoal-protocol` from
those copies, so a merged protocol change otherwise never reaches them. `--pull-only` syncs its host's copies
too, so `--pull` from the home host reaches the skills on every host it pulls (they were left stale there until an
upgrade ran on that host). `doctor` warns while any copy is stale.

The bundled protocol, operator and health review skills distinguish how each harness delivers wakes. SHOAL owns
the detached ledger watcher for Codex and Muse roles, whose headless turns wait on recorded targets and surface
decisions through the role's Asks view. A session with a supported client question tool records the same ask
before prompting. A standalone seat has no role watcher or role asks. Its saved registry entry supports
between-turn wake delivery from an external monitor.

`restart --only <slugs>` relaunches a subset. Its start-doc checks fail only on the roles it
relaunches; a problem in a kept role's doc prints as info. Once any session has launched, the spec
(new ids, seqs, incarnation and generation record) is saved whatever the exit code, so a launched
id is never lost. Effect-verification ignores a `ledger-watch` sidecar bound to a replaced session
or armed before the launch, and adopts a sidecar's id only when it is a longer form of the launched
id (a Claude short id against its full uuid) or the launched id is unknown. A replaced session cannot
take the watcher back: arming refuses a session the restart record names as replaced while the spec binds
another, and a running watcher whose bound session the restart record names as replaced exits
`SUPERSEDED` at its next tick (measured 2026-12-10: an attached client kept the old worker past a context
restart's stop verify, and it re-armed a watcher bound to itself beside the successor). A bare mismatch
refuses and exits nothing: a successor arms before the spec catches up, and a Claude session rebinds its
own id over a foreign `--session`.

### Retiring a shoal

A shoal ends in six steps, driven by one reviewed plan file: plan, settle, move, archive, close, verify. History is never
deleted: the ledger and the spec stay in place, read only, with `RETIRED.md` beside them.

```bash
shoal retire --plan --shoal <id> [--out plan.json]                 # reads only; writes plan.json and plan.md
shoal retire --apply plan.json --dry-run                           # what each step would do
shoal retire --apply plan.json [--step settle|move|archive|close] [--yes-delete] [--yes-close-board]
shoal retire --verify --shoal <id> [--fix]
shoal unretire --shoal <id>
```

**The plan** lists every role, claim, open offer, ask, running job, live grant, unit, worktree, data directory (with size and
kind), host-configuration entry and board the shoal has, on every host. Each entry carries a proposed outcome, and the
operator edits these:

| entry | outcomes | proposed |
| --- | --- | --- |
| role | `move:<shoal>`, `archive` (its repository's `on_retire` hook moves its folder), `drop` (end it, leave its folder) | `archive`, or `drop` when there is no hook or the folder also holds another live start doc, on any host |
| role `distill` | `true`: ask for one final checkpoint before it ends, and wait up to `distill_wait_min` | `false` |
| board | `keep`, `close` (GitHub projects only) | `keep` |
| bulk data | `keep`, `delete` | `keep` (reports, telemetry and records are always kept, job logs are compressed) |
| worktree | a role's: `check`, `keep`. A pool one: `remove`, `keep` | `check`; `remove`, or `keep` when a run left output in it |

It also needs a `why`, the first line of `RETIRED.md`. Applying the plan is the approval.

**The steps.** Each can be run again, and an interrupted run continues with the same command: progress is
`retirement.json` beside the spec, and every action checks whether it already happened.

1. **Settle** goes on only when nothing is in the way, and lists everything that is: a running job, an active item, an open
   or held ask of a role that ends, a worktree with unpushed work, a host that does not answer, or an archive hook the role's
   host does not trust (with the exact `[lifecycle] trusted_repos` line to add there), a folder to archive that another role
   or a standalone seat on any host uses, or a host that could not be read, so that nobody can say whether one does. The
   operator's host reads every host's start docs and passes them to each role's host, which adds its own view
   (`retire_hooks.live_roots`, `retire_host.hook_state`); sharing is checked before trust, so a plan never asks for the trust
   line of a folder in use (2026-12-07: a role's folder on one host was a live seat's on another, and the plan said only that
   the hook was not trusted). The archive step reads them again for each role. A moving role takes its worktrees and
   asks along (the plan notes unpushed work in them), and a parked one its active item. It is checked again before close, and before any step run alone.
2. **Move** runs `shoal move-role` for the `move:<shoal>` roles, all that go to one shoal together. A move that was interrupted
   is finished by this step, or by the command settle prints when the plan says something else. Until then the role is
   never ended or archived.
3. **Archive** ends each other role on its own host: the optional final checkpoint, then its session and watcher stop, its
   claims and offers go back, the spec records it as parked with `ended`, and its hook runs
   ([`lifecycle.md`](lifecycle.md), "Retirement and recovery").
4. **Close** writes the final report and marks the spec retired. It then removes units, processes, `/tmp/<id>` and pool
   worktrees on every host over the `[hosts]` routes, and writes `RETIRED.md`. A file in `/tmp/<id>` that shoal did not write
   moves to `state-kept/` in the data directory. Job logs are compressed and kept for good; no timer removes them. A moved
   role's job records and exit codes stay in the old shoal's `/tmp/<id>/jobs`, so close and `--verify` refuse, naming the role
   and target, while a live shoal's current wait, queue blocker or `parked.until` names a job of this shoal. Once the role has
   taken the result up, run the same command again. The links it brought to its new shoal (`moved-*`) go with the records.
5. **Verify** proves that nothing is left running or rewritten on any host, and lists what was kept. It exits 0 only when
   clean; a host a role ran on that does not answer is not clean. `--fix` cleans leftovers, also those of a shoal retired
   before these steps existed. It never removes data or transcripts.

**What cannot be undone.** Deleting data and closing a board happen only for entries the plan marks, and only with
`--yes-delete` and `--yes-close-board`. Each is printed. Only a top-level bulk entry of the shoal's own data directory can be
deleted, and a board that another live shoal draws on is never closed. Everything before close can be undone, and
`shoal unretire` then cancels the retirement. After close it brings the spec back with its remaining roles parked, but not
the grants.

**Grants end without the maintainer's key.** Giving authority takes a signature; ending it does not. The `shoal-retired`
event (system writer only) ends every grant signed up to then (`grants.ended_before`), and readers also treat every grant of
a retired shoal as ended. The signed records stay as history, and `shoal grants` shows them as `ended`. Bringing the shoal back
writes `shoal-unretired`, which ends them too, so what is still needed is signed again.

**A retired shoal is over.** `cli.main` asks `retirement.gate` first: every verb that writes or launches, and `next`, is
refused with one line (exit 1). Timers and watchers (`health`, `digest --refresh`, `ledger-watch`, `watch`, `heartbeat`,
reconcile) skip it with the same line (exit 0). `ci-wait observe` and `role-time observe` skip it on each pass, because their
services restart. `Ledger.append` refuses underneath. `show`, `grants`, `report` and the files still read.

A test shoal of at most three roles can still end in one step, `shoal retire --spec <spec>`. A larger one is refused with a
pointer to `--plan` (`--plain` overrides). Afterwards run `--verify --fix`.

## 11. Feature flags

A spec's `features` object switches components on per group: `workwake` (`true`, or an object
with `next_max`), `health` (`validity_wake_min`, `page`, `operator_page_min`, `direct_wake`), `continuation` (`after_min`),
`waitdiscipline` (`rescan_cap_min`), `jobs`, `digest`, and
`matcher` (`live`, `model`, `free_recheck_min`, `stale_hours`, `go_fallbacks`, `paid_fallback`,
`private_repos`), `capabilities` (`assessor`, `kinds`, `widen_after`, `sample_every`: the capability record, section 5;
`record` works without it, for `user` only), `placement` (`true`, or an object with `margin_s`, `staging_s`, `max_moves`, `interval_s`,
`max_age_s`: queue transfers of placed jobs, section 6, off until a manual trial passes; `ci_budget_min`, the CI
job runtime budget, and `job_memory_max`, `jobs_slice_memory_high`, `jobs_slice_memory_max`, `jobs_slice_reserve`, the job memory ceilings,
all read whether or not transfers are on), and `prune` (`true`, or `{"enabled": true, "delete": false}`: automatic N-1 pruning of old
incarnations, section 7; retirement condition: fold into the default after two clean weeks). An absent flag leaves the
component off.

## 12. Operator UI

In the lattice's global depth view, `sphere.js` caches directional light contours on a unit hemisphere.
Each contour uses at most six cubic arcs plus its move and close commands, rather than 80 polygon edges:
the script/native path bridge has a render deadline. The scene keeps its contour levels (48 since the globes became
glass, below), a soft reflection,
curved surface grid lines and role contact shadows
against a brighter depth-only background. Role coordinates stay anchored to their globe when yaw changes;
their size and fading follow the camera-facing normal. The local globe projection keeps the surface grid
and role centers within the same circular silhouette. The SVG preview accepts `--depth` and `--yaw`.
Native render checks must load the fixture before the first render: an asynchronous loading screen does
not exercise the depth scene or its path budget. `preview/check_depth.mjs` creates a temporary synchronous
fixture wrapper for repeated native checks, with depth, yaw and read-only graph snapshot options.

Depth mode draws each shoal's globe as glass. The globe's 48 nested light contours (`sphere.js`) each carry a small
alpha, solved from the total opacity wanted at that light level, so the shadow side is nearly clear (5 percent) and
the lit side a tinted veil (27 percent), with the floor grid and the globe's far-side grid lines showing through.
With the pointer anywhere on a globe, on its name or middle, or on one of its roles, items or edges, the globe goes a
little more opaque (16 and 56 percent): `main.js` reports the pointer on a globe as a `globe:<shoal>` hover id and
`scene.js` `focusedShoals` maps any hover or pin id to the shoals in focus. Transparency comes only from alpha on these
fills; the layer count went down, not up (the fixture's two globes take about 1,970 path commands, down from about
3,030), so the native render budget from PR #149 still holds. A role label that sits on a globe takes white or
near-black ink, whichever has the higher WCAG contrast against the glass under it as drawn (`sphere.js`
`glassColorAt`, `geom.js` `readableInk`); a needs-you label keeps its state hue. In depth mode every edge gets a dark
casing under its core and a little more core alpha (`scene.js` `edgeCasing`), so arrows read over a pale surface.

Per shoal, depth mode is a cutout sphere (`depth.js` `projectBowl`, geometry in `sphere.js`). The operator hub sits at
the middle of a sphere whose upper half is cut away, seen from above in perspective (the next paragraph). The cut edge
is a lit ellipse and everything inside it is the bowl's inner surface, lit as a hollow (the light pools lower right).
Each host is a lune of that inner surface, pole to rim, the lunes together tiling the whole bowl, washed and outlined
in the host color, its name just outside the outline. A host's roles sit on its own lune, spread across its azimuths
in label order (two rows from four roles), each held inside the part of the lune seen through the rim, so none is
hidden behind the near wall. Outside seats ring the rim in its plane, outside the sphere; a CI tether ends in the
middle of its host's lune. Edges and arrows are drawn over the bowl with the depth casing; `,` and `.` turn the bowl
about its axis. Projected, every circle on the bowl is an ellipse arc, so each lune is a few exact cubic arcs: the
bowl is about 160 path commands. Flat views are unchanged. `plugins/shoal-herdr-app/preview/check_depth.mjs` gained
`--shoal <id>` (the cutout sphere) and `--hover <id>` (a globe in focus), and now fails if the checked copy drew
another view or fell back to flat.

Depth mode now casts every floor shadow from one light. `depth.js` `lightWorld` turns `sphere.js` `LIGHT`, the screen
light the globes are shaded from (upper left, toward you), back through the camera into a world direction, and
`castShadow` puts each shadow where the line from that light through the caster's middle meets the floor: offset the
same way for every globe and lifted seat, by its height, and sized as a ball's shadow on a plane (its radius across
the light, its radius over the light's elevation along it). On screen, parallel rays converge a little in perspective,
as rails do. The floor now lies below the lowest globe's bottom (`FLOOR_CLEAR`, 0.45 plane gaps), so no globe sits
in its own shadow, and the fit keeps each shadow's middle in view. A shadow is a stack of concentric ellipses (`sphere.js`
`shadowLayers`, each one `geom.js` `conjugateEllipseCmds`, four cubics, turned to the light) whose 8-bit alphas are
solved from a smooth falloff: three in four layers fall in the penumbra, which widens and pales the higher the caster
floats. A globe's shadow has 16 layers, each adding under 7.5 percent, and a lifted seat's has 4. Idle globes are fainter
(5 percent on the shadow side, 27 lit, down from 7 and 34); the hovered step is unchanged (16 and 56). A globe's name
is 14 px (11 before) and sits 12 px clear above the globe and above any role body or badge on its top, with the
needs-you line between (`scene.js` `globeTitleAt`). The cutout sphere is now seen from above in perspective: the
camera hangs 2.4 sphere radii from the middle, off the bowl's axis by the camera's pitch less 30 degrees (22 in tilt,
28 in iso), so it looks down into the bowl over its near rim and the near wall hides next to nothing. The near
wall's outside shows only past the rim (a thin crescent in iso, none in tilt). The rim projects to an exact ellipse
(`bowlFrame` `rim`), each circle on the bowl is drawn as eighth-turn cubics fitted to its projection (within a pixel),
and a screen point maps back to the inner surface by the line of sight (`bowlSurfaceAt`). You, on the opening, are
drawn nearest and 1.25 times your flat size, and a role shrinks with its depth below the opening. The hosts' lunes
tile the inner surface (`depth.js` `bowlLunes`): each host's sector of the flat view is widened to the middle of the
gaps either side of it, so the spans add up to a whole turn and every point inside the rim belongs to one host. Roles
stay within their own sector. The washes are lighter (10 percent, outline 50), so edges and arrows over them read.
In the fixture, the global depth scene takes about 2,790 path commands (282 path layers: globes about 1,940, shadows
about 260), up from about 2,600; the per-shoal scene takes about 740, of which the bowl is about 160. The globes'
highlight went from 12 layers to 8 to make room. `check_depth.mjs` passes 12 of 12 in iso, tilt, turned, hovered and
per-shoal scenes.

The cutout sphere is now seen from the side as well as from above, so you and the inner surface behind you read apart
in depth. `sphere.js` `bowlFrame` turns the bowl's axis off the line of sight both ways: vertically by the camera's
pitch less 24 degrees (28 in tilt, 34 in iso) and horizontally by `BOWL_TURN`, 30 degrees (it now opens at 10 and -40
degrees: the orbit paragraph below), so the bowl's bottom lands below and to the left of you and its meridians run down to it there. Seen that obliquely, a hemisphere's near wall
would face the camera and hide the inside, so the cut is no longer the equator but a plane {u . n = h} whose normal
leans from the bowl's up toward the camera: the far wall keeps the hemisphere's rim and only the near wall is cut lower
(to about 70 degrees from the bottom), just far enough (3 degrees past the limit) that no kept point faces the camera
(u.z < 1 / d), so the whole inside is seen through the opening and the near wall's outside crescent is gone. The rim
(the cut circle) projects to an exact turned ellipse, found as the conic image of the circle; `rimNorm` is that
ellipse's own measure (1 on the rim), `rimTheta` gives the rim's polar angle at each azimuth, and a lune runs pole to
rim along two meridians and the cut circle between them. Roles stay on the inside, inside the rim and at least 0.2
radii behind you along the line of sight (`bowlReach`), drawn smaller with that depth, so you are still nearest and
largest. You cast a soft shadow (10 layers) on the inside from the one light, square on at the point opposite the
light, beside you and clear of you; eight faint meridians join the two circles of latitude in the grid. The inside is
a little clearer (base 12 percent, washes 8, from 16 and 10), and its glow is 48 layers of the rim's ellipse at 2 of
255 alpha each (from 20 at 5), shrinking toward the lit spot, with about the same total light: a step between two
layers is under one and a half color levels, so the bands no longer show. In the fixture the bowl takes about 450
path commands (about 160 before) and the per-shoal scene about 1,040 (about 740 before), well under the global depth
scene's 2,790, which is unchanged. `check_depth.mjs` passes 12 of 12 per shoal in iso, tilt and turned 60 degrees,
on the fixture's second shoal, and in the global scene.

The oblique bowl still read as a convex ball seen from outside: its only edge was one bright outline, like a sphere's
silhouette, and nothing on the inside said hollow. It now has an opening and a depth. The wall has a thickness
(`sphere.js` `BOWL_LIP`, 0.035 radii), so the cut face is a lip: a lit band between the rim and its outer edge (the
conic image of the outer circle), drawn as one closed path (`lipCmds`) with both edges stroked. The cut is set 9
degrees short of where the camera would see over the near wall (`CUT_MARGIN`), so the near wall's top shows from
outside as a thin crescent under the lip (`crescentCmds`, between the lip's outer edge and the outer wall's outline)
and only a sliver of the inside under the near lip, about 3 percent, is hidden; the lunes and meridians stop where
they leave the opening on screen (`seenTheta`). Inside, the light comes in through the opening from above and the
upper left (`bowlShadowLight`, the bowl's up and the screen light), so the wall under the upper-left lip is out of it:
`rimShade` is the shadow the lip casts there (the rim reflected through the light's line), a gradient dark at the rim,
while the glow still pools on the lower-right wall. Your shadow falls from the same light, near the bottom just down
and right of your foot on the axis, smaller and softer (peak 0.4 over a wide penumbra), not on the lit far wall. Four
rings of latitude round the bottom (15 to 60 degrees) are solid and stronger, and each bounds a cap that darkens what
is below it a little (5.5 percent), so the inside recedes to its bottom and every step of that shading sits under a
ring; the meridians stay faint and dashed. A whole circle of latitude is now drawn as its exact projected ellipse,
four cubics instead of eight, and the glow has 44 layers (from 48), so the bowl takes about 490 path commands (about
450 before) and the per-shoal scene about 1,080 in the fixture; the global scene is unchanged. `check_depth.mjs`
passes 12 of 12 per shoal in iso, tilt and turned 60 degrees, on the fixture's second shoal, on a live feed snapshot
and in the global scene.

The arrow keys now orbit the depth camera instead of panning (shift with an arrow pans, as a plain arrow still does in
flat, and drag pans in every view). `depth.js` `camera(name, yawTurn, orbit)` takes the orbit as {x, y} radians on
top of the preset, 8 degrees a press (`ORBIT_STEP`), and `orbitBy` keeps it to what the view shows, dropping a press
past a limit so the way back answers at once. In the global view x adds to the yaw (the turn `,` and `.` make, round
the planes' up) and y to the pitch, held between 24 and 80 degrees (`PITCH_RANGE`); with no orbit the global scene is
unchanged. Per shoal the orbit turns the bowl, not about its own axis (that stays `,` and `.`, the camera's `spin`)
but round the screen's two axes: y adds to the bowl's tilt (`bowlTilt`, `BOWL_HOME_TILT` plus y, `BOWL_ALPHA_RANGE`)
and x to its turn (`bowlTurn`, `BOWL_HOME_TURN` plus x, `BOWL_BETA_RANGE`), so its bottom always faces away (the
ranges, first 4.6 to 50 and -61 to 43 degrees, are now wider, below). The bowl opens (in tilt and iso alike) at the view the arrows first reached at their down
and left limits, 10 degrees tilt and -40 turn (the maintainer's pick, 2026-11-12), and the limits reach 30% further out
than they did from the earlier opening view (28 tilt, 30 turn). The inside's lit spot follows the bowl (`sphere.js`
`bowlLight`: the light in the bowl's own frame as it fell in that earlier view), so the bottom stays darkest as it
turns. You no longer sit at the sphere's middle, which projects onto the wall behind it from every angle and so read as
drawn on it: `bowlYou` lifts you 0.5 radii (`YOU_LIFT`) from the middle, leaning from the axis toward the camera two to
one, out past the cut and in front of the opening, so the wall behind you is the far one at every orbit; you are drawn
`YOU_GAIN` (1.2) larger again than a role at your depth, sized by your own perspective as well as `BOWL_GAIN`, and the
shadow you cast lands where the light's line through you leaves the sphere (`sphere.js` `bowlShadowAt`). A dashed plumb
line runs from you down the axis to a small ring at the bottom (`bowlPlumb`, the scene's `bowl-plumb` and
`bowl-foot`), and in the bowl an arrowhead is sized with the node it is at (the square root of its scale, 0.75 to
1.2), so an edge from you ends in a smaller head on the far wall. Roles keep their azimuth on the surface as the camera
orbits: a role's polar angle is the one the opening frame gives (`bowlTheta`'s `home`), capped by what the current
frame shows, and moved down the wall while you would cover it on screen. A camera far round the side cuts the near
wall low, so only the rings of latitude still whole are drawn (`bowlRings`). The SVG preview and `check_depth.mjs`
take `--orbit h,v` in degrees; `check_depth.mjs` passes 12 of 12 per shoal orbited in tilt and iso (to the limits), on
a live feed snapshot, and in the global scene orbited.

The bowl orbits further, and you read as floating in front of it. The tilt now runs -14 to 64 degrees and the turn -72
to 72 (`BOWL_ALPHA_RANGE`, `BOWL_BETA_RANGE`), and the two together keep the bowl's axis at most 72 degrees off the
line of sight (`BOWL_OFF_AXIS_MAX`: cos tilt cos turn kept above its cosine), past which the bowl goes edge-on and its
inside closes up. `depth.js` `bowlAngles` holds any orbit to that (the turn shortened to what the tilt leaves), and
`orbitBy` moves a press as far as the limit along it (bisection) and drops the rest, so the way back from a corner
answers at once. Orbited far round the side (`bowlSide`, easing in from 55 degrees off axis), you lean further toward
the camera (to 3.5 to 1) so you stay over the opening, a role near the bottom may sit up to 0.05 radii in front of the
middle rather than 0.2 behind it (`bowlBehind`; you are still well in front), and a role is moved down the wall until
it is clear of every role placed before it as well as of you. In the bowl you are a small glass ball (`sphere.js`
`glassBall`, 92 path commands): a clear body graded along the light to a deep limb, three soft limb strokes, twelve
layers each adding under 2 percent toward the lit point, a specular highlight, a crescent of gathered light inside the
far limb, a lit rim and a dark hairline; the halo and flat ring are kept for the flat and global views. Your shadow
falls from a key light by the camera (`youShadowLight`: the one light leaned toward you 2.2 to 1), so it lands on the
wall just down and right of you, offset by how far in front you float, larger and darker than before (`YOU_SHADOW`),
and it is drawn only where it lands inside the opening (`bowlShadowSeen`); lit from the opening it had fallen near the
bottom and read as the bowl's. An edge from you is a filled ribbon (`scene.js` `ribbonCmds`, five commands, with a
casing ribbon under it), its width and alpha tapered from you to the far wall by the two ends' perspective scales
(`taperOf`), its color a linear gradient along it; an arrowhead is sized by `headScaleOf` (the scale to the 0.9, 0.55
to 1.35). The glow is 16 layers (from 44) over one linear sweep toward the lit spot (`bowlSweep`, no steps), about the
same light, 168 commands fewer: the per-shoal scene is about 1,040 in the fixture (1,085 before) and 990 to 1,050 on a
live feed (1,015 to 1,060 before). The global view is as it was, but each globe's grid, six 96-point polylines (about
600 commands a globe), is now its six circles as cubic arcs (`globeCircle`, a cubic per quarter turn, split where each
crosses the outline): the global depth scene is about 1,620 in the fixture (2,750 before) and 2,000 on a two-shoal
live feed (3,130 before), under the 2,800 that never failed a native render.

Depth mode now has one physical light per view, a point, and every shadow is the ray from it through its caster (the
maintainer, 2026-11-13: your shadow in the global view read as misplaced, and the shadows disagreed). In the global view
it is `depth.js` `lightPoint`: `LIGHT_DIST` (7) scene radii from the middle toward `LIGHT_WORLD` (up, to the left and a
little toward the far side), fixed in the world, so it stays put as the camera orbits. Each globe is shaded from the
way to it from its middle as the camera sees it (`lightFrom`; `sphere.js` `sphereShade` and `glassColorAt` take the
light, `contoursFor` caches the contours per rounded direction), up and to the left at the presets as before.
`castShadow` puts a shadow where that ray meets the floor (`floorCast`), across the ray by the caster's radius grown
by how much further the floor is from the light, and along it over the cosine of the incidence. The camera-fixed
`lightWorld` had made your shadow, the highest caster, fall up and to the right among the globes; it now falls down and
to the right of your stem's foot. Per shoal the light is fixed to the bowl (`sphere.js` `BOWL_LIGHT`, `bowlLightAt`: 4
radii out, just above the camera at the opening view), and it replaces the three lights the bowl had
(`bowlLight` for the inside, `bowlShadowLight` for the lip's shade, `youShadowLight` by the camera for your shadow):
`bowlCast` finds where its ray through a point leaves the sphere, so your shadow (`ballShadow`, an ellipse in the wall's
tangent plane) is where the ray through you meets the wall; the lip's shade follows the ray past each rim point (its arc
ends where each rim point's own way to the light grazes it, so the shade stays inside the rim); the lit spot is where
the light falls brightest (`bowlLitAt`: the cosine over the squared distance); the glass you is lit from the way to it
from you. The bowl now stands over its own floor (`bowlFloor`: 1.45 radii below its middle, square to its axis, in its
frame), its shadow there the ray's through its middle (8 layers: the bowl hides most of it). Edges cast shadows too
(`scene.js` `EDGE_SHADOW`, `shadowCurve`): each end's shadow is the ray's through it (`projectLayout`'s `shadowOf`,
on the floor globally, on the inner wall per shoal, a role's end 0.07 radii off the wall, `EDGE_LIFT`), and the edge's
curve is carried there, a soft stroke under a core one with its arrowheads' shadows; a role's contact shadow is offset
the same way. The inside's depth caps are 18 at 6 of 255 (`BOWL_DEPTH`, `bowlCaps`, up to just under the rim's lowest
point), not 4 at 14 under the rings: those steps read as topographic rings. The rings stay as faint guides (10
percent). The inside's base is opaque (it hides the floor behind it), its sweep and caps stronger, and the far wall
rises 14 degrees past the equator (`BOWL_FAR_EXTRA`; the near wall's cut is unchanged), so more of the back shows. The
depth canvas is brighter (`scene.js` `DEPTH_BG`), so the dark shadows read. `model.js` `HOST_COLORS` are seven hues
round the wheel at one lightness (every pair at least 30 apart in Lab, the first two, azure and amber, 92), and a host's
wash is 17 percent (from 8): the two lunes at one point are about 12 apart, from about 3.5. In depth an edge's core is
its color lifted toward white over a darker casing (`EDGE_INK`). Pulses: a node faded by depth fog no longer stops
pulsing (only a hover's fading does); fog only makes the pulse fainter. Before, almost no needs-you role pulsed in
depth mode, though the legend promised it; and your halo still breathes behind the glass you at `full`. The live
two-host bowl takes at most about 1,190 path commands (1,020 before) and the global depth scene about 1,910 (1,750);
the tests hold them to 1,300 and 2,400.

The lattice opens in depth (`depth.js` `DEFAULT_DEPTH`, iso; the `depth` prop still takes `flat`, `tilt` or `iso`), and
`d` cycles iso, flat, tilt (`DEPTH_CYCLE`), so one press from the opening view is flat; the legend's hint lists the
cycle. The global view opens turned round from the iso preset (2026-11-20, the view the maintainer orbited to and asked
for, two shoals: two arrow presses right and one down from the 2026-11-18 opening of 95 and 10):
`GLOBAL_HOME` adds 111 degrees of yaw and 2 of pitch to the orbit there (`camera(name, yawTurn, orbit, global)`),
so an orbit of zero is that view and `orbitBy` holds the pitch range with its lift counted; roles keep their places
from the preset's eye. A fit of the global depth view is framed as that screenshot was (`GLOBAL_FRAME`: zoomed out to
0.607 about the canvas's middle, then moved up and left by 0.007 and 0.032 of the canvas, so the two globes span most
of its width and the floor and the shadows show), at the start and on `f`, `d` and a drill back. A turn by key (the arrows' orbit, `,` and `.`) re-projects at the
zoom and pan the view has and leaves auto-fit off (`main.js` `turned`): it used to call `setDepth`, whose refit to the
turned scene's extent zoomed in on every press. The bowl opens turned far round to the side, at -14 degrees tilt and -70 turn (`BOWL_HOME_TILT`,
`BOWL_HOME_TURN`; the view the maintainer orbited to from the old opening, 10 and -40, matched on the rim's aspect and
lean and where you and the bottom sit), with room to orbit on past it: the tilt runs -30 to 64, the turn -78 to 78, and
the two together at most 78 degrees off the line of sight (`BOWL_OFF_AXIS_MAX`). Your lean toward the camera far round
the side (`bowlSide`) is still whole at 72 degrees (`sphere.js` `SIDE_FULL`, shared with the cut since 2026-11-13),
so the opening view places you as the maintainer saw it. The bowl's light stays where it was in the bowl's world (`sphere.js` `BOWL_LIGHT`, placed from the
old opening view), so the opening view is lit as it was when picked: above and behind the opening, shining in onto the
bottom, the bowl's shadow on the floor to its right. More of the sphere's back shows: the cut is made 17 degrees past
the last that keeps no camera-facing point (`CUT_MARGIN`, from 9), so the outer wall shows as a shell beside the
opening, and the far wall rises 22 degrees past the equator (`BOWL_FAR_EXTRA`, from 14); roles still sit only where the
inside is seen (`bowlReach`). Where the fold of the lip's shade lands on wall the near wall hides, its edge runs just
inside the rim instead (`rimShade`), so the shade never spills over the shell.

**The bowl's shade grows in, soft; you are magenta; roles sit inside their lunes (2026-11-18).** The maintainer saw
the bowl's dark side switch on all at once at one angle, with a hard edge. Swept a degree at a time over the bowl's
tilt and turn, it had two causes. `sphere.js` `bowlFrame` set the cut's height `h` to 0 (a hemisphere) whenever the
leaning cut's lean clamped at nothing, with the axis within about 13 degrees of the line of sight, though the leaning
cut leaves the rim `BOWL_FAR_EXTRA` (29 degrees) past the equator there: the whole cut jumped as an orbit crossed that
angle, and the share of the inside in the lip's shade fell from about 0.5 to 0.24 in one degree. Now a cut with no lean
is square to the axis at that same height (`h = cos(max(toward + kappa, pi/2 - BOWL_FAR_EXTRA))`), so the cut moves
with the camera continuously. And the shade was one path under one linear gradient across its bounding box, dark at
the rim: along most of its edge (the fold of the rim through the light) it stood at 20 to 40 percent alpha, a step of up
to 40 of 255 levels between points 2 px apart. It is now a soft shadow (`rimShadeLayers`): `BOWL_SHADE_LAYERS` (14)
nested layers out from the rim, layer k reaching a fraction `s_k` of the way along the great circle from each facing rim
point to its fold (the rim point, its fold and the light's line lie in one plane through the middle), their alphas
solved by `shadowLayers` for a falloff from `BOWL.shade` (0.34) under the rim to nothing at the geometric edge, each 5 to
8 of 255. The sampler replays it exactly: `rimShadeRho` finds a wall point's fraction by meeting the plane through it and
the light's line with the rim, and `bowlColorAt` blends the layers that reach it. The facing arc grows from a single
point as the first rim point turns to the light, so the shade grows in, and when the whole rim faces the light it is
drawn round the whole rim instead of not at all. A layer is six to eight path commands (its rim side as arcs of the
rim's exact ellipse, its far edge in quarter turns), at most 112 in all, so the bowl's own paths stay under 500 at
every orbit and the lite scene keeps every layer. The facing arc is memoized on the frame, so the label inks' samples
no longer rebuild it, and a bowl renders a few ms faster than before. Near the axis the outer wall's top now shows all
round the lip as a thin ring (`crescentCmds`), drawn as the lip's outer ellipse and the outline wound the other way
(one loop of the edge, closed the short way, had filled the whole opening with the shell's tint, as it did already
wherever the facing edge ran more than half way round). The tests sweep the camera a degree at a time and hold the
shade's share and mean darkness to under 2 and 1 percent a degree (0.27 and 0.09 before), a layer's edge to 3 of 255
(4 with the wall's own gradient), and any step to 8. You are always magenta (`model.js` `nodeVisual`, `P.magenta`, the
needs-you color, the rail's), not the ink grey with nothing open, so the glass you no longer vanishes into the grey
glass bowl, and the glass ball's body is colored glass (`YOU_BODY`: 62 to 95 percent of your color, deepened at the far
limb) with its shading, highlight and shadow as before; the count badge says how much is open. Magenta is at least 33
apart in Lab from every host color and pastel (the rose host the nearest); a green you would be 22 from the mint pastel.
A role in the bowl kept a fifth of its lune's width in azimuth from either edge.

**A shoal can be dragged, like you (2026-12-07).** In the global depth view a press on a globe, a role on it or its name
grips the shoal (`main.js` `grip`, `dragGrip`, the one drag for you and the shoals): along the floor, with shift up and
down, `y` puts everything back. `projectLayout` takes the offsets (`shoalOffsets`, world units, kept by shoal id in the
shared state `lattice.shoals`) and moves the globe and everything placed from it; the camera, the light, the floor and
your place go by the layout's own places, so nothing else moves. A press on the empty canvas or an outside seat pans.

**The pointer on a shoal brings out its edges (2026-12-07).** With three shoals the global view's edges were too hard to
follow. `scene.js` `shoalFocus` reads the hover (or the pinned card) on a globe, its middle or its name as that shoal, and
`edgeBuckets` draws every edge with an end in it stronger and every other at the faded tier a role's hover uses. A role's
and an edge's own hover are as they were.

**A role's other names are the role, in the global view (2026-12-07).** A role that moved to another shoal left its old
name in the old ledger, and a role that writes to another shoal signs there as `ext:<slug>`. Each was a dashed node with
edges of its own, so three moved roles added seven nodes and ten edges to a picture of fourteen roles. The feed marks
them with `alias_of` (`ui_graph.moved_homes` for a move, `seat_home` for an outside seat) and `model.js` folds them: the
node is not drawn, its edges and broadcasts join the role's (`mergePairs`, each event once), what it wrote to its own
role is left out, and a packet to it flies to the role (`vm.foldOf`). A saved standalone session of a role's name keeps
its node, as its card has actions of its own, and a shoal's own view keeps the names in its ledger. `seat_home` takes the
role of the seat's slug in a shoal the seat did not write to, first one that did not mail it: a seat that the role's own
shoal had mailed as `ext:<slug>` had no alias at all before.

**A role is clear of the line between two hosts (2026-12-07).** That margin was an angle about the bowl's axis, and the
lines between the hosts' lunes meet at the bowl's bottom, where an angle is no distance: a role near the bottom passed it
lying on the line. A role's ball also stands in from the wall, so it is drawn nearer the bottom than where it touches. Over
the orbits and spins of one to nine roles on two and three hosts, 13 to 42 percent of the roles were drawn over a line, at
the opening view of a two-host shoal too. The margin is now a distance, `LUNE_MARGIN` (0.06 of the sphere's radius), from
the line to the role's edge, both along the surface (`depth.js` `meridianGap`) and as drawn. `projectBowl`'s `place` asks
for it together with the clearances from you, from every other role and from what is in view; a role whose place fails
one goes to the nearest place on its lune that meets them all (azimuth too, where an orbit moved it only along its
meridian before). A lune on the camera's side is seen only between the bottom and the near rim, a strip a role's width
across with the bottom 0.84 of the way out, so with two hosts or more the cut holds the bottom at 0.78
(`LUNES_POLE_SEEN`: the outer wall shows about 20 degrees at the opening view, from 25; one host is as before). Where the
strip is still too small for its roles, they go where the least of their clearances is largest, drawn down to 0.7 of their
size (`ROLE_SMALLEST`). Over the same views every role is now clear of every line, 19 in 20 of them by 0.05 or more. The
places found are kept (`PLACED`), as polls and orbits ask for the same ones again.

The global view floats you among the globes: `projectLayout` puts your world point at the height halfway between the
globes' middles, over the hub (your place in the layout, between the shoals), moved `YOU_FORWARD` (0.7) globe radii
toward the opening camera along the floor, so you sit just in front of the line between the globes; it keeps your
opening radius. It fixes that point for every turn and orbit, and uses it for your stem, arrows and shadow. (2026-11-14 to 15 it was moved
along the opening camera's sightline instead, which kept your opening screen position but put the point hundreds of
units beside the hub, so a turned or orbited view drew you far from every globe.) The floor clears the lowest globe by a
full plane gap and extends beneath every world point. The one lamp is 18 scene radii away, so its rays stay aligned
across the extended floor. The background bloom uses `shadowLayers` with violet ink and a full-radius falloff;
the optional ink participates in the cache key and the alpha solver handles lighter and darker ink. `canvasAt`
replays the same layers, keeping node backplates and label contrast consistent with the rendered background.

Every caster in depth has one point in the world, and it is drawn where that point projects (the maintainer's
screenshot, 2026-11-13: arrow shadows ending in empty floor beside the shadows of the roles they join, which no one light
can give). A role on a globe had been drawn at an orthographic offset from its globe's projected middle, at the middle's
perspective scale, up to 70 layout px from where its world point projects, while its shadow was cast from that point and
its edges, drawn from the offset, were lifted into the world that far from it; in the bowl a role was drawn at its surface
point, its edges lifted to a depth 7 percent off the wall on the line of sight through that point (not a point its own
cast used), and its "shadow" was a contact mark placed at the role. Now `projectLayout` keeps `world` (a point per node:
a role's on its globe's sphere, with rank 0 facing the preset's eye from the globe's middle, `spherePoint` with
`towardEye`, so it is drawn at the middle of its globe in perspective; in the bowl the middle of a ball sitting on the
wall, its drawn radius in from its place, `casts`), `pos` is that point's projection, `shade.depthOf` its depth (so an
edge's end, lifted, is the point again), and `shade.ball(w, r)` is the one caster of a ball's shadow (`castShadow` on
the floor; `sphere.js` `wallShadow`, `bowlCast` with `ballShadow` in perspective, on the inner wall), which `scene.js`
calls for every node at the radius it draws it (`nodeR`, in world units at its depth), so an edge drawn to a node's rim
is lifted to the ball's surface and its shadow ends in the node's (in depth an edge starts at its source's rim and stops
1.5 px short of its destination's, `EDGE_STANDOFF`). A globe is drawn as the circle of its perspective silhouette
(`globeOutline`: shifted outward and a little larger than its middle's scale gives, up to 5 percent, so a role at the
limb stays inside it). A ball on the wall throws a dark, sharp-edged shadow, you a paler, softer one (`wallShadowTone`,
by the caster's height, as `castShadow` already did on the floor), and nothing casts from under the lip on the light's
side, where the wall itself shades it (`bowlLit`; before, the far root gave a mark across the bowl). The tests hold every
edge shadow's end inside, or within 2 px of, its end nodes' drawn shadows (the worst is under a pixel), every node's
shadow middle at the cast of its world point, and every arrow on the projection of its 3D path; the fixture's bowls take
at most 1,376 path commands and its global scene 2,004 (2,110 at the fit and 1.6x zoom).

**Roles, outside seats and edges cast no shadow (2026-11-14).** After the passes below and above, arrow shadows still
dropped off short of the roles they joined on the far side of a globe, so the maintainer dropped them for simplicity:
`scene.js` draws only the globes' floor shadows (`shadow-c-`), the bowl's floor shadow, yours (`shadow-n-<you>` on the
floor, `bowl-shadow-` on the bowl's wall) and the stems' shadows of those casters; no `shadow-r-`, no seat shadow, no
`edge-shadow` strokes or heads (`castCurve`, `castHead`, `edgeShadowStrokes` and `EDGE_SHADOW` are gone, and
`buildScene`'s `edgeShadows` is empty). `projectLayout` still gives every node its one world point, `casts` and
`shadowOf`, so the arrows stay the projections of their 3D paths. What follows records how those shadows were built.

Every shadow is the one light's, and a role on a globe now casts one too (`projectLayout`'s `casts`, by `castShadow`
from the role's place in the world): the glass catches none, so a role's contact shadow is drawn only in the bowl, and
in the global view its shadow is on the floor, inside its globe's, where its edges' shadows already ended (2026-11-13:
the shadows of two outside seats, joined by their edge's, fell under a globe and read as its roles', cast the wrong
way; they were cast correctly, but the roles had none of their own). Each stem casts a faint dashed shadow from its foot
to its caster's (`stem-shadows`). A shadow is no longer a few visible rings: `sphere.js` `shadowLayers` cuts it into
equal steps of darkness as drawn (`SHADOW_STEP`, 2.2 percent), each layer's edge where the falloff (`shadowAt`) crosses
the middle of its step, so layers crowd in the penumbra and spread in the core. A finer step does not help: GPUI
blends each layer into an 8-bit target and rounds every channel, so a layer that would move a channel by under half a
level moves it not at all, and a stack of 1 percent layers stalls part way, pale. Each layer's 8-bit alpha is solved
by blending the rounded layers outside it over what is under the shadow's middle (`blend8`: the canvas, the floor
shadows already drawn there, or the bowl's wall), so the drawn color steps evenly by one or two levels to the
shadow's darkest. A small shadow takes fewer layers (`shadowSteps`: none narrower than `SHADOW_BAND_PX`, 3 px), each
layer is two arcs turned to the ellipse's axes (`geom.js` `ellipseArcCmds`, four commands; GPUI's arc rotation is in
degrees, as SVG's), and the bowl's floor shadow drops the layers its opaque inside covers whole (`bowlCovers`). An edge's
shadow is four strokes, 7 px down to 1.6, stepping up evenly (`edgeShadowStrokes`). In the fixture the global depth
scene takes 2,054 path commands (1,724 before) and the bowls at most 1,358 and 967 (1,161 and 830); the tests hold
them to 2,300 and 1,450, and every scene at the canvas fit and at the fit's largest zoom to 2,800 (`RENDER_CEILING`).

Edge shadows are physical (2026-11-13). Carrying the arrow's screen curve by its ends' shadow offsets (`shadowCurve`,
removed) made a translated, distorted copy of the arrow, and an edge to you, whose end floats far off the wall, threw a
shadow that matched no arrow. Now each edge has a path in the world: every point of the curve its arrow is drawn
along, lifted onto its line of sight at a depth between its two ends' (`projectLayout`'s `shade`: `depthOf` gives each
end's depth, `lift` the world point, `cast` where the light's ray through it meets the surface, `seen` whether that is
on the floor's grid or on the inside seen through the opening, `screen` where it is drawn). Per shoal a lifted point
is held just in front of the inner wall (`sphere.js` `bowlLift`, `BOWL_LIFT_CLEAR`), so no shadow is cast from beyond
the surface, and a seat on the ring, outside the sphere, has no depth there: its edges leave over the lip, and the part
near the opening threw long streaks across the inside. `scene.js` `castCurve` probes the arrow for the runs whose
shadow is seen (each end found by bisection; behind the near wall, outside the opening or off the floor it is clipped)
and fits each with cubics through cast points, matching the cast curve's direction at each knot and split until within
`EDGE_SHADOW_TOL` (1 px) of it, so a short or nearly straight shadow is one cubic and the four strokes still share one
list of commands; an arrowhead's shadow is its corners cast from its end's depth (`castHead`). The scene returns what it
cast (`edgeShadows`: each knot's path point, shadow and screen point). Every shadow now paints before every edge and
node: a role's contact shadow is drawn with the other shadows, after the bowl's inside, not with its role far to near
(a nearer role's lay over the roles behind it), and a node a shadow reaches (`shadowReaches`) stands on an opaque disc
of the surface's own color there (`under-`, a box: no path commands), so a faint body, a parked role's 22 percent veil,
no longer shows its contact shadow through it as if the shadow lay over it. The bowl shows more of its outside from the
side: the cut is made up to 26 degrees past the last that keeps no camera-facing point (`CUT_MARGIN_MAX`), 17 seen from
in front (`CUT_MARGIN_FRONT`), easing up with how far round the side the view is (`sideOf`, the 55 to 72 degree ease of
`bowlSide`), and held at each view so the bottom stays at most 0.84 of the way out to the rim (`BOWL_POLE_SEEN`; 0.78 with two hosts or more; the
frame's `cutMargin`: 24.8 degrees at the opening view, 18.4 at the furthest orbit); the far wall rises 29 degrees past
the equator (from 22). The taller near wall hides most of a lune on the camera's side, so a role not clear of you or of
another role is moved to the nearest clear place on its lune. In the fixture the global depth scene's worst case at the canvas fit and 1.6x zoom is 2,284 path commands
(2,278 before) and the bowls 1,428 and 1,005 (1,365 and 969).

Subscription meters are account observations, not per-role token estimates.
`subscription_usage.py` owns provider reads, normalization, one host-wide cache,
freshness, and warning thresholds. The UI status contract adds `usage`; overview
panes and the status line render that same snapshot (the overview as a table of bars, one row
per provider, falling back to text lines on a narrow terminal). An operator explicitly sets
`usage_providers` in the viewer settings to enable collection. No shoal feature
flag or role restart is needed for this read-only UI setting.

The existing feeder starts at most one background refresh. A file lock and
per-provider five-minute TTL deduplicate across processes and shoals. Network
reads never block a feeder tick or a pane. Failures back off up to one hour and
retain the last successful observation with a visible stale marker. No reset
time implies zero usage: an expired window waits for another provider reading.

Collectors call account endpoints only: Codex's native app-server
`account/rateLimits/read`, Claude's OAuth usage read, Muse's subscription key
metadata read, and OpenCode Go's quota endpoint. The Muse response's returned key
and identity fields are discarded immediately; only quota windows are cached.
Codex's process ends after the account RPC, without creating a thread or turn.
HTTP redirects are refused so credentials cannot follow another origin.
Credentials default to CLI-owned stores. Optional per-provider overrides come
from process environment or an owner-only, ignored `config/usage.env` (override
path: `SHOAL_USAGE_ENV_FILE`), parsed as data without shell execution. Cached
files contain normalized meter fields and safe diagnostics only. Direct account
reads require no browser, terminal scraping, always-running CLI session, model
request, or role wake.

Claude's answer is read from its older fields (`five_hour`, `seven_day`) and its newer list `limits`: the finer percent
of either is taken when it agrees with the rounded one within a point, and a limit with a scope of its own (one model's
week, such as Fable's) becomes a row with a `scope`. Such a row binds only a session whose model name carries the scope
(`accounts.in_scope`: placement, `near_limit`, `room`), so one model's spent limit never moves the other roles; it is
not sampled as burn, and a fallback between providers does not watch it. The meters show it once it is used. The status
line and the app's bar leave it out unless the UI setting `usage_scoped` is on: `ui usage --json` then hands such rows over
beside the others, under `scoped` (`subscription_usage.apart`), which the Usage page and another host's meter read.

**A changed answer is told.** The meter reads only the fields it knows, so a limit under a new field made no sound.
`usage_shape.py` keeps the paths and types of each provider's direct answers (`<data root>/_usage/shape.json`; no value,
except the enumerated label that tells a list's entries apart) and notes a path never seen, a section that was null
until now, a changed type, and a path gone from an account's answers for 6 h. The first answer is the baseline. The
health run mails each piece of news once to the operator seat as a note (`health.usage_news`).

**What a point is worth is measured.** `quota_worth.py` divides the cost-equivalent tokens of every Claude call
(`context_cost.WEIGHTS`, each message id once, from the transcripts of this host and of each host with a route:
`ui usage --tokens FROM TO` there) by the rise of the account's week between two kept readings of one week.
`shoal ui usage --worth` measures now, with the range that rounding leaves, and lists the recorded weeks. The health run
beside the operator seat records one measurement per account every 12 h once the week rose 3 points
(`<data root>/_usage/worth.jsonl`, token classes and models kept apart) and tells the seat when one leaves the median
of up to six earlier ones by 25% and its rounding. Only measurements over the same hosts are compared; a host that did
not answer is named, and use outside these hosts is not counted, which makes a point look cheaper than it is.

An account this host cannot read is read from another host's meter. The account is the same everywhere, but a
host can be signed out of it (its Codex `auth.json` gone: the app-server answers "authentication required", named
as "Codex is not signed in on this host") while another host reads it fine, and then the failed host kept showing its
last reading, 27% while Codex's own client said 98% (2026-11-18). After a failed direct read the collector asks each
`[hosts.*]` route to read it there (`shoal ui usage --providers <p> --refresh --no-peers --json`: an account RPC,
never a model turn, and `--no-peers` so no host asks another in turn) and takes the freshest one that host's own account API made (never a relayed one, so two failing
hosts cannot feed each other a stale value), observed after the last reading here and not in the future, its rows
whitelisted again. The cache keeps its original `observed_at`, labels the source (`<host> account API`) and keeps
this host's error as `local_error`; the meter reads "read on <host>; here: <why>". A host that answers keeps the
poll at five minutes rather than this host's failure backoff. Tests injecting a reader never ask other hosts.

An optional, operator-owned `usage_bridge` command supplies fallback observations
only after direct account reads and other hosts' readings fail. It is disabled by default, runs once per
due batch with failed providers on JSON stdin, and returns provider payloads on
stdout. The cache labels its source. SHOAL contains no browser credential reader;
a separately configured helper owns any additional authentication dependency.
Helpers returning cached readings include their original `observed_at` epoch;
collection never advances that timestamp. Invalid or future timestamps are
refused, so a passive reader of a CLI report cannot turn stale usage into an
apparently current account measurement.

Not every provider returns every window. Missing monthly meters are marked as
not reported, authentication failures are visible, and a Muse response with an active
subscription but no usage block is the server reporting no use in the current windows (the Muse
CLI's own `server_sent_no_usage`), shown as unused since reset: never a fabricated zero, and not a
read failure, so polling does not back off. Its week keeps the use last read in it until the week's own reset passes
(`known_resets` records each fixed window's last percent; `projected` carries it), since an idle reading speaks only
for the new short window. The ecosystems in use on a host (`ui set ecosystems`, `ui_status.active_ecosystems`, with
a scheduled `ecosystems_from` taking over at its time) bound usage, standalone discovery, the actions dialog's
providers and the CLI's `handoff` and `add-role` (`ui_status.ecosystem_refusal`). A malformed usage block stays an error. CLI account APIs
and local credential layouts are version-sensitive; hermetic fixtures exercise
their boundaries and live read-only verification establishes actual coverage.
OpenCode Go's current `percent` wire field maps to the same internal percentage
as older field names. Muse's interactive `/usage` is a token-free display of
the host's last observation, not a fresh quota API: a retained reading keeps
its original observation timestamp. The collector never submits `/usage` to
`muse exec`, where it is interpreted as a model prompt.

The UI is an operator's window onto the groups on one host. It is read-only except for explicit
operator verbs, it never wakes a role as a side effect of viewing, and it owns no session. Details
and the contract are in [`ui.md`](ui.md).

- **Read model** (`shoal/ui/ui_status.py`): `ui status` builds one versioned document (`v: 1`,
  additive) for every non-retired shoal under the ledger clone. Each role row is folded by
  `ledger.View` and probed the way the health quorum probes it (`claude agents --json --all`, the
  OpenChamber status, the watcher sidecar). Rows carry status, active and next items with
  blockers, asks, offers, liveness and `can_progress` with reasons: `dead-worker` (or `restarting` while a
  restart holds the role's restart lock, `health.restart_lock_held`: not a need),
  `blocked-on-question`, `watcher-dead`, `blocker-role-cannot-take`, `parked-work` and
  `waiting-on-you`. `watcher-dead` and `parked-work` call the quorum's own predicates
  (`health.watcher_dead` gated by `health.watcher_dormant`, else the informational `watcher-dormant`;
  `health.parked_free`), so the two never drift; the UI checks blockers
  without provider calls. `--conditions` adds the quorum's own `evaluate()` output, cached five minutes
  per shoal. It never pulls (unless `--pull`), commits or marks mail read.
- **Viewer** (`shoal/ui/ui_view.py`, `Backend.view_argv`): `view <shoal> <role>` runs the
  harness's own client on the live session (`claude attach`; the opencode TUI as a client of
  OpenChamber's server). It strips `HERDR_*` and `ZELLIJ*` from the client's environment and
  refuses a dead or unlisted session. `--stub` is a role card that attaches only on Enter.
  `claude attach` opens background jobs only, so a Claude seat running interactively in a terminal
  is not attachable: its card names the pid and tty to use instead, and the move to a background
  job (`claude --bg --resume <id>` once that terminal has ended; never while it runs, which starts
  a copy). A `/bg` inside the session forks a new job with a new id instead: a standalone card whose
  recorded session is not listed as a background job resolves it with `resolve_standalone` (name,
  cwd, `interactiveLineage`, start after the entry's `seen_utc`, not owned by another entry, not
  finished), follows a unique successor by rewriting its registry entry (atomic, one-time backup),
  warns when the original still runs beside one, and lets the operator pick among several
  ([`ui.md`](ui.md)). Cards and the overview dashboard redraw with `ui_term.fit_frame`: each frame is clipped
  to the pane with a marker for the cut lines and clears the scrollback, so a frame taller than its
  pane never piles copies of its top block into the scrollback on every refresh.
  Clients that take a model and effort per run (Muse, Codex) get the seat's own pair: a role's
  from its spec, a standalone seat's from its registry entry (saved by `ui pick --model/--effort`,
  which `muse-new`/`codex-new --pick` pass through), re-read on every attach like the entry's ids.
  Muse and Codex role cards always open a live observer, both during and between turns. The observer reads
  public output and tool activity incrementally without owning either session lock; `q`, Escape
  or Ctrl+C returns to the card. An explicit `i` opens native interaction only after acquiring the
  same lock as automated turns. It refuses while busy; `/exit` releases native ownership and
  returns to observation. A native client holds the session and the role's wakes until it exits, so
  `native_client.py` reports it apart from a turn (`held`, with pid, terminal and start) and offers `T`, which ends
  it unless the session was written to in the last two minutes. A client ended by SIGTERM (`T`, or the quorum while the
  maintainer is offline: §7, `detach_cards`) returns the observer to its live view with the terminal's settings as they
  were before the client (`ui_view.terminal_kept`, which a card's attach uses too). A Muse `/exit` while a turn runs cancels that turn
  (Muse records the command, then the run's terminal record as `cancelled`): on the way out the view says so and
  offers `c`, which runs the turn again headless (`muse.continue_cancelled`, only after such an exit) so the role
  finishes it and brings its own queue up to date. Standalone Muse and Codex cards retain native resume when idle. Native
  `--no-session-log` replay is not used: it permits unsaved divergent turns and does not follow
  ongoing work. Modern Muse journal freshness uses `sessions/YYYY/MM/DD/<id>/session.jsonl`;
  a native lock pid must own the locked file and an interactive resume process before it counts
  as an attached viewer. An exec owner is a running turn, not an interactive attachment. Quiet
  attachments read idle, and attachments without readable activity read unknown in role status.
  Key readers preserve pending input across refreshes instead of flushing a just-typed Enter.
- **Herdr adapter** (`shoal/ui/ui_herdr.py`, `plugins/shoal-herdr/`):
  - Layout: one workspace per shoal (an overview tab and a roles tab of cards) and a `standalone`
    workspace for non-shoal sessions. `ui open` is idempotent and re-applies a whole tab with
    `layout.apply`; it never types into a pane.
  - Feeder: the `shoal-ui-feed` unit rebuilds the status cache every 20 s after a pass (about 2 s: a pass lists
    `claude agents` once per kind, `backends.agents_memo`; each transcript and context read listed it again, 26 to
    28 times at 0.46 s, so a pass took 18 s and a rebuild came every 38 s, measured 2026-11-24), reports each role
    pane's state (`pane.report_agent`, source `shoal`) and tokens (`pane.report_metadata`, with a TTL, so a dead feeder shows no data rather
    than stale data). Each rebuild pulls a routed host's rows afresh (`routes.STATUS_PULL_S`, 15 s; a failed pull is
    retried after 30 s), and a role card re-reads the status on the rebuild (`ui_status.cache_stamp`,
    `ui_view.rebuilt_since`, checked each second; every 15 s at the latest), so an open question reaches the agents list
    within about one rebuild. A pane whose foreground is a bare shell gets tokens but no agent report:
    Herdr drops that report at once, so sending it only made the role flash in the agents list.
    The `mode` token (`▶` turn, `◷` waiting on a job or CI) says why a role reads working; an attached but
    quiet Muse or Codex seat reads idle (`status_line` adds `active` or `quiet` from the session file's age).
  - Actions: plugin actions open popups that run shoal verbs after a `--dry-run` preview and a
    confirm, and log them to `ui-actions.jsonl`.
  - The adapter never calls `pane.send_*`, `agent.prompt` or `pane.close`, and the UI selftest
    enforces this.
- **Standalone picker** (`Backend.sessions`, `shoal/ui/ui_sessions.py`, `ui_herdr.cmd_pick`): the
  menu enumerates the backend registry and uses one normalized discovery hook per ecosystem, so a
  future ACP backend needs no menu branch. Unsupported discovery contributes no candidates. It lists Claude background
  and live interactive sessions, OpenChamber sessions, Codex threads through `thread/list` (interactive
  sources plus named `exec`/`appServer` threads, since `codex-new` creates its seats headlessly; unnamed
  headless threads are role turns and matcher runs), and Muse root sessions through `session/list`.
  Every saved registry entry that no listing returned (dismissed, stopped or ended) is offered too, as
  `registered` or `dismissed`, so a seat can always be re-added. Re-picking a saved session keeps its
  fields (`doc`, handover settings) and clears only `dismissed`; a new session under an old label
  inherits its `doc` and handover settings, and its model and effort only from the same harness. Short-lived local stdio servers are bounded and reaped;
  listing never starts, resumes or locks a session or requests inference. Role/internal sessions
  and harness subagents are excluded. Interactive picks retain stable job ids and available model
  metadata. Palette and plugin popups pass `--pause`, keeping empty-list and server errors visible
  until dismissed; intentional cancellation closes normally. Explicit `--harness`/`--id` remains
  available for sessions outside the discovered lists.
- **Question classification:** role and standalone Claude cards use the same confirmed prompt
  detector (`health.claude_prompt_open`, exposed by `ui_status.pending_question`). A live standalone
  session with an open prompt displays `QUESTION`, even with idle tempo or active subagents; Herdr's
  transport state remains `blocked`. Answered prompts clear that label. Raw `blocked` alone is not
  proof of an open question, and dead sessions stay dead. Role CI/job waits retain their primary
  wait label with question attention separate. Other harnesses retain their existing probes until
  they expose an equally reliable structured prompt signal.
- **Launch chooser** (`shoal/ui/ui_launch.py`, `splash_graphics.py`): five transparent PNG creatures (three fish, a seahorse and a blowfish)
  sit around the SHOAL logo above the host menu, behind text at Kitty graphics z-index -1. An
  actual PNG query followed by a device-attributes fence selects image mode, with a bounded wait;
  terminal names alone are not proof of graphics support. PNGs travel in 4096-byte base64 chunks
  over the tty, so SSH needs no shared files or image helper. Successful uploads use fresh
  terminal-assigned ids, are cached across redraws and have only their own allocations deleted
  on exit or partial failure. One input owner consumes fragmented and late graphics replies while
  preserving keyboard input, including a target typed during negotiation.
  The images render at twice their base cell size where the window has room, else at 1.5x, else at
  base size (`image_scale`); the compact 72-by-23 minimum does not grow with the art.
  Unsupported or silent terminals fall back to three original 36-by-13 ASCII fish, in different
  colors with one facing left, only when all three fit intact (121 columns by 40 rows for two
  hosts). Smaller windows omit fish. `SHOAL_SPLASH_ART=ascii|none` bypasses the probe; `auto`
  is the default. Wheel package data includes both UI modules and the PNG assets.
  The complete composition stays centered on resize, with fish positions following the logo.
  Measured tty dimensions override inherited `COLUMNS` and `LINES`. Each redraw explicitly
  positions and clears every row with wrapping disabled, independent of output newline settings.
  The compact minimum for two hosts is 72 columns by 23 rows, including image space and help.
  Below it, a bounded enlargement prompt replaces the chooser and requests a resize once per
  small-window episode. Window-manager minimum sizes are not enforceable through the portable
  terminal interface; resizing back restores the centered chooser without losing selection.
- **Herdr app lattice view** (`plugins/shoal-herdr-app/mods/lattice-view/`): a mod for the Herdr app
  (the GPUI desktop window, not herdr 0.9.x) that draws the graph doc v1 (`shoal ui graph --json`)
  as an animated network: a global view of every shoal around the operator hub, a per-shoal view
  with host bands, a needs-you, shoal and host rail, and a compact `pulse` mode (an edge drawer:
  a row per shoal, then up to five needs-you roles; a role row sets the shared key `lattice.focus`,
  which every full copy honors by drilling in and pinning that role). A `shoal` prop opens a copy
  drilled into one shoal as its home view, so a per-shoal tab can read the one shared feed file
  instead of polling its own `exec`. It only reads: an
  `exec` of the feed (optionally `on` a herdr-core machine), a file, or its bundled fixture. Logic
  lives in pure modules tested under Node (`tests/herdr_app/test_lattice_view.mjs`, run by
  `selftest_ui.sh` when `node` is present); `main.js` turns their display list into native
  elements, and all motion is native (`loop`, `frames`, `transition`). Motion follows a budget
  tier (`full`, `balanced`, `low`, `off`, or `auto` from a renderer probe), because any animated
  element makes the window redraw and a frame is expensive on a software renderer; `low` and `off`
  animate nothing, and a data poll redraws only when what is shown changed. The probe trusts a
  forcing or selecting environment first, then the process maps hardware first (the Vulkan loader
  maps every installed ICD, lavapipe included). Positions are kept by node id: a poll with the
  same node set moves nothing, a changed one refines only new and retargeted nodes, and `f` relays
  out and fits the measured scene (labels and cluster titles included) inside the canvas. The `source` argv
  must stay a read-only shoal command. Encodings key on role-time class and event; unknown values
  render as "other" or "unknown". `wait:self` is drawn as its cause (an open question, held while the
  operator is offline, a session that ended, or idle with work queued), and accounting keeps the event. So does
  `wait:assignment`, which after two hours with no open question stops asking for attention (no halo, out of needs-you, a
  count on the rail; the agents list reads it as idle). States use five colors by what you would do, badges and hatches say
  which event, and the legend lists what is on screen, with the full key a click away. A research or prototyping run
  (`wait:research-proto`, role-time group `research`) spins like a CI wait but reads apart from both: a dashed outline, a
  wide hatch and `⚗`. A role waiting on something that does not need you (its own CI) but holding an open ask reads
  as an ask. The multi-shoal view draws one edge per pair of nodes (`model.mergePairs`): every class and both
  directions merge into it, drawn as its most important class (a blocker, then an ask) at its hottest tier, with an
  arrowhead at each end that receives traffic, and its hover card gives each direction's counts and kinds; a single
  shoal keeps its edges per class. A standalone seat's card names the host it runs on. Message counts (`n_1h`,
  `n_24h`, `msgs_*`) are counts in the window, and an ask raised in a queue version counts as an `ask` message to you
  ([`ui.md`](ui.md)). Each role's active, next and
  recently done items are satellites on short spokes: a next item with a recorded blocker is a ring in the Board's
  blocked color (so is one only past its daily re-check, `stale_kind: expired`), one whose blocker cleared
  (`resolved`) a red dot, and a hover shows the item's card (its title, what it waits on, how many are queued past those
  drawn) while a click opens its issue (an `http` or `https` link only, since a role writes it). A ring is the
  blocker as last recorded, judged stale by age as `ui status` does, so one that has cleared reads as held until
  re-recorded. A hover or
  click reaches a node, then an item, then an edge, then the middle of a shoal's circle, which is the shoal's status (the
  feed's writer node is not drawn). A right-click on a role opens `shoal-actions` on it; on a shoal's circle or
  title, on that shoal; anywhere else, across every shoal. An outside writer or parked role can be taken
  off the picture (shared `lattice.hidden`, restored from the rail). `r` replays the last 24 h (`replay.js`, the feed's `--replay`): its events as
  packets on the live picture, a quarter hour a second, under a bar of a quarter hour a column that seeks on a click.
  `d` is the depth mode (`depth.js`, P3b; per shoal, the cutout sphere described in section 12): each shoal (global) a translucent slab stacked in depth
  under a tilted camera seen in perspective (tilt, iso; `,` and `.` turn it, the arrows orbit it and shift with an arrow
  pans), over a floor grid with stems and shadows,
  each shoal a sphere in the global view with its roles placed on it by need, then activity, then recency (the side facing
  you holds what needs you), the operator and outside seats on a plane above; the layout
  is projected before the scene, so hit tests, packets and cards follow it, and a CPU renderer at low or off motion
  stays flat. While the doc's status is not live (its `fresh` block, below in the graph feed), the canvas header and the
  rail say `updating` and why, with a turning arc at `full` motion and a still mark below it, every role the doc marks
  not live (or, past the feed's limit, every role) is drawn at `STALE_OPACITY`, its needs-you and pulse rows dimmed and
  its card saying why; the reader rule is `fresh.js`, shared with the home screen. The rail warns when the feed's ledger
  clone is over an hour old, because the feed does not pull unless the host config's `ledger_pull_min` says how
  often to (for a host that runs no role, whose clone nothing else keeps current; the home card warns past six hours).
- **Herdr app home** (`plugins/shoal-herdr-app/mods/shoal-home/`): the splash and host chooser as
  a native mod. It reads `shoal ui launch --list --json --summary` (the terminal chooser's list,
  additive v1) every 20 s and on refresh, and draws a logo in original bold rounded glass letters on one baseline, each a small aquarium with water
  in a light blue to blue gradient, a bright waterline and a modest procedural reef (a pre-rendered `assets/logo.png`
  from `preview/gen_logo_image.mjs` and `logo_reef.mjs`, because a mod's render has a time limit and all that detail
  would pass it; the plain outlines in `glyphs.js`, filled, as a light vector fallback while the image is not available), the acronym tagline with each initial underlined, the
  five splash creatures with `image()` (placed like `image_rectangles`, scaled to the window; text only
  below 640 by 460 or without the assets), a kelp sea whose two sets are the shoals, joined by one direct tendril, with two solo vines for
  standalone sessions that weave through the letters and link to both sets (`ocean.js`, a static display
  list; only the solo vines cross the logo, none reaches the cards) and one card per host: reachability with the doctor hint, the last choice,
  per-shoal needs-you, working and waiting, and the pin check; a summary whose `fresh` block says it is not live greys its
  lines under an `updating` line (`fresh.js`, a verbatim copy of the lattice's). A click runs
  `shoal ui app-open --machine <name>` here and shows its result on the card; unreachable cards
  do not click. Motion uses the lattice budget (its `motion.js`, copied verbatim): a native drift
  only at `full`, stopped once a host is opened. Pure modules are tested under Node
  (`tests/herdr_app/test_shoal_home.mjs`, run by `selftest_ui.sh` when `node` is present).
- **Herdr app actions dialog** (`plugins/shoal-herdr-app/mods/shoal-actions/`): the operator
  actions in place of the 0.9.3 popup palette, a dialog overlay opened by `mod.open shoal-actions`
  (a key), a right-click on a lattice role node (`actionsOverlay` in lattice-view's `model.js`), or
  `openOverlay` with props `{shoal, role, machine}`. Without props it starts on the focused card
  (its `shoal.pane` label and its space's machine), else on the first needs-you role. It runs only
  `shoal ui act-plan roles|<verb> --json` and `shoal ui act-apply --token --json`, on the machine
  of the role's card (exec `on`). A write verb shows the plan's command, `--dry-run` preview and
  wake cost, and applies only on Confirm with the plan's one-use token (offline applies right
  after its plan, still shown); the token stays in memory, and the dialog never types into a pane.
  Read-only verbs (next, asks, status, conditions, upgrade) render the CLI's text; Answer on an ask
  opens Message to that role with wake on. The verbs sit in five labeled rows by what they are for (Talk, Work,
  Seat, Shoal, Inspect: `GROUPS` in `model.js`), and a long command is shown broken at its arguments with shell
  continuations (`commandLines`), since the text renderer's own wrap dropped the spaces at its breaks. Pure decisions
  in `model.js` are tested under Node (`tests/herdr_app/test_shoal_actions.mjs`); `props.fixture` answers from bundled
  fixtures.
- **Herdr app usage dashboard** (`plugins/shoal-herdr-app/mods/shoal-usage/`): the home space's `usage` tab, opened by
  the top bar's Usage (`shoal-status.usage`, else `ui app-usage`). It reads `shoal ui usage --json` (the cached meters;
  Refresh adds `--refresh`, the account APIs, never a model turn, one machine at a time) from every machine at once,
  keeping the best answer (`bestDoc`, as the status bar); an account read over an hour ago is a card that waits, with
  no meters (`USAGE_MAX_AGE_S`). Each provider
  account is a card of windows: used percent, reset (with its wall-clock time in the app machine's zone, from its
  offset: `clockTime`), and pace (how far into the window against how much is used, so a
  meter heading past 100% before its reset says when it runs out). The tightest meter is the headline. Panels by shoal,
  by role and by standalone seat read an optional `breakdown` in the same document and say so until shoal records
  each session's usage. A shoal's overview (`ui dash`) no longer prints the meters; `ui status` still does.
- **Herdr app board graph** (`plugins/shoal-herdr-app/mods/shoal-board/`, read model `shoal/ui/ui_board.py`): the home
  space's `board` tab, opened by the top bar's Board (`shoal-status.board`, which sets shared `board.focus` to the shoal
  in view, else `ui app-board`). It reads `shoal ui board --json` from the first machine with a board digest: per shoal
  and board, the digest's open items as nodes and `parent` (issue to sub-issue) and `blocks` (open blocker to the item)
  edges, a parent or blocker not open on the board kept as an `off_board` node. Each node's `work` comes from the status
  rows: `active` (a role's active item), `queued` at its `pos`, or `unqueued`. Its `state` is the issue's own
  (`ui_board.progress`, from what the role recorded, no other reads): `in-progress` for the active item of a role that
  works or waits on its own run (`why`: working, ci, research, window, lease) and for a queued item whose blocker is
  its own run (`job:`, `gh-run:`, `az-build:`, `time:`, `lease:`); `blocked` only on something outside its own work,
  with `why` `issue` (`on` the item: a peer's `<role>:<repo#n>`, a `session-blocked` wait), `upstream` (an `upstream:`
  blocker or wait), `maintainer` (an `ask`/`user` blocker, a `user-*` wait) or `hold` (a free-text hold naming
  nothing); `queued` (nothing recorded against it, or a blocker that cleared); `not-queued`. A free-text hold whose
  words describe the item's own run (CI, hosted, a gate, a job, queued, running) reads in progress with `inferred` set,
  for holds written before the run forms existed (measured 2026-11-19 on two live boards: the 7 issues the maintainer
  listed as wrongly blocked, each a role waiting on its own CI, gate or job, read in progress; the holds describing
  real blocks, an upstream key and a hub publish, stay blocked). The card draws a block on a hold dashed and one on a named issue, upstream or the maintainer
  solid, and says what an in-progress item runs (`▶ CI · role`). Metrics count `in_progress`, `queued`, `blocked`
  (`blocked_hold` of them on a hold) and `unqueued`; the mod reads a board from an older shoal by its `work`.
  The board is the root; the model puts prerequisites below (each item a layer below its parent and below every item it
  blocks, a blocks edge rising from the blocker into what it unblocks), wraps a wide layer into rows,
  and puts items in no dependency in a grid of their own below the graph. Hover shows an item's details in a card
  placed by `placeHover` inside the part of the canvas on screen (`visibleRect`, from the window boxes the pointer's
  moves report for the scrolling view and the canvas): beside the item, flipped to end level with its bottom near the
  view's bottom, above or below it when neither side has room, clamped inside, and capped to the room left with an
  internal scroll; it stays a moment after the pointer leaves the item, and while the pointer is on it. A click
  selects it (the side panel closes on its x or Esc) for Open on GitHub, Offer to a role (the actions dialog, its
  `item` prefilled; the role picked from a list) or Move to a role (that
  role's Queue, with `pick` set, so the plan transfers it). The metrics panel shows the rail card's counts, closes in
  seven days, the days to none open at that pace, and 14-day trends of open items and closes a day, from
  `board_history.jsonl`, which `digest.write` appends at most every half hour per board and keeps for 90 days.
  The graph draws as cards or as nodes (`DIMS.cards`, `DIMS.nodes`: a shape per repo, `repoShapes`, each state's
  shapes as one fill and one outline path), either at a zoom (`scaleDims`; `fitZoom` finds the largest zoom up to 1
  at which the whole tree fits the view, a smaller zoom fitting more items to a row). It is
  read line by line, so a torn or foreign line is dropped and the rest kept, and no error there fails the digest.
- **The plugin wrapper** (`plugins/shoal-herdr/bin/shoal-ui`): every 0.9.3 pane, Herdr app card and UI unit runs
  this checkout's `cli.py` through it, with `SHOAL_PYTHON`, else the Python of the `shoal` on PATH (its shebang,
  or the exec line when that `shoal` is a shell wrapper), else `python3`.
- **Rollout:** the UI modules are `live` code, except the feeder, which `upgrade` restarts on any
  module change. No session is woken.

### Graph feed (`shoal ui graph`)

`shoal/ui/ui_graph.py` turns the same read model into a network document (`kind: shoal-graph`,
`v: 1`, additive; contract in [`ui.md`](ui.md)). Role nodes take their rows from the status cache
(else `ui_status.role_row` over the graph's own View) and their state from `role_time.classify`
over cached native status only, so the graph speaks the role-time vocabulary; a CI or lease wait
carries its job's host from the local job meta. The maintainer, each shoal's system writer (which absorbs the retired relay's writer) and outside seats (`ext:<slug>`, aliased to a role in another shoal; drawn only with traffic in the last day or when saved as a standalone seat) are
nodes too. Edges aggregate ledger events per (src, dst, class) over a rate window, an hour and a
day, plus `blocked-on` and `alias` edges that need no event, each marked `cross_host`; an edge carries
its last three events' summaries for the lattice's edge hover card. Events are a
capped tail behind an opaque cursor of per-file byte offsets. `ui graph-feed` keeps those offsets
in memory and writes `graph.json` beside the status cache each tick, reading only appended bytes.
It is read-only like the rest of the UI: no pull, commit, wake, `next` or provider call. So a host that is no
shoal's home has a clone nothing refreshes; each shoal says how old its clone is (`ledger_age_s`), and the app's lattice
tabs read the feed of the machine their space is on. Each shoal also carries its priority boards (`boards`): a link for
each from the spec, and, from this host's last digest, its items as done, open, in flight (a role's active item) and assigned
(in a role's queue, nobody's active item). The feed never reads a board itself, so those counts are as old as the digest, and a
host that is not the shoal's home has the links alone. The digest records each board's title, page and done count for this.
Queue items match board items by `item_key`, which needs the repository in the spec's `repos`, or `default_owner` set: without
either a queue item keeps its owner, and reads as off the board. The same match gives a role's work items their board titles; an item not in the digest has none.
`next_total` counts the whole queue, since the lattice draws only the first few.
**Freshness** (`ui_status.freshness`, one rule for every view): the doc carries `fresh`, with `as_of` (when its rows' live
state was read: the status cache's `ts`, else the harness listing the graph's own rows read), `stale_after_s`
(`STALE_AFTER_S`, 90: the cache's 45 s plus a feed interval and a summary's cache stay under it) and `stale` with
`reasons`. A role on a routed host whose live fields were not merged is marked `state.stale: unread` (the graph's own rows
before the UI feeder's first status after a restart: measured 2026-11-22, four such roles read `user-auth` from the ledger
while they waited at a prompt), one whose host failed the last read `host-old` (`ui_status.row_stale`); a host with no route
is never read, so it is not marked. A reader also judges the doc by its age (`ui_status.is_stale`, the mods' `fresh.js`):
a `graph.json` whose writer stopped (a host asleep, a unit down) goes stale past `stale_after_s` with reason `old`.
A saved standalone session on this host is an `external` node whether or not it ever wrote to a ledger or was dismissed from the
app's spaces, and says which session it is and whether it runs now (`saved`, `standalone`). A ledger writer with no saved session has nothing to remove, so the lattice
offers only to hide it. A blocked Claude session's own words (its job's `needs`) travel with its row as `says`. `shoal dismiss` records a
`needs-dismissed` system event with a fingerprint of the role's reasons, asks, words and last status; while the fingerprint holds, the row's
`needs_you` is false and `dismissed` true, and any change raises it again. It is display only: health reads neither, and a dismissal over a
`dead-worker` or `watcher-dead` lapses after 24 hours.

### Herdr app adapter (`shoal ui app-*`)

`shoal/ui/ui_app.py` maps the same layout onto the Herdr app, whose spaces, tabs and terminals live in each
machine's herdr-core. Its `shoal` layout is Herdr's own `main` with five blocks swapped: `shoal-agents`,
`shoal-spaces` (which also leaves the home space out of the sidebar: the top bar reaches it), `shoal-chrome` (the window's
mark: SHOAL and its icon, a file the copy carries) and `shoal-tabs` (Home, Lattice, Board, Actions and Usage in the top bar,
beside Files and Changes) are patched copies of Herdr's mods, redone when the shipped text changes (a moved anchor leaves that
block on Herdr's mod), and name each role in its shoal's color on its real host, or offer host-wide actions;
`shoal-agents` also orders its Priority view by the derived agent state each card writes on its terminal
(`shoal.group`, `shoal.state`: `ui_app.role_agent` from a status row's `agent`, `ui_app.standalone_agent` from a seat's
report and registry entry: a Claude seat's job state with its background tasks and last turn's end, a Muse, Codex or
OpenCode seat's status line (`native_report`; OpenCode's from its server, so a seat detached with Ctrl+C stays listed), the wait it declared with `ui wait`, and a reply dismissed with `dismiss --session`,
[`ui.md`](ui.md)), with Herdr's status on the same scale for a row that has none. A role card whose terminal reports
its attached client (`app=claude-code`, kept at a question or permission prompt) keeps the card's own icon, its
provider's with the account's badge, from the app's `programs.json` (`shoalProgram`, read at most once a minute);
`shoal-status` adds the next needs-you agent (Ctrl+Alt+N, in the pulse's order), the way back to home (`ui app-home`) and to a lattice (`ui app-lattice`) and per-provider usage (its hover gives each window's time to reset, not the percentages the bars show; read with `ui usage --json` from every machine at once, keeping the best answer: most accounts read, then most fresh, the machine of the space in view first on a tie, and drawing at once one where every account is read and fresh, since a host whose cache no UI feed refreshes answers with stale rows and `not collected yet`; until a reading lands it says `usage …`, a reading over an hour old, `USAGE_MAX_AGE_S`, is drawn as waiting and not as a value, and in its first two minutes a pass with no complete answer is retried every 5 s while the other machines' connections come up), and runs `ui app-sync` on a
slow timer so roles tabs follow the roles, and this computer's copied mods and patched clones follow its checkout
(`refresh_app_mods`: a pull updates the linked mods but left the copies on the last install's code). A roles tab is rebuilt only when every card in it is idle. The work is split where the data lives. `ui app-plan` runs on the host with the shoals
and prints the spaces it wants (one per shoal: `overview` and the `roles` tabs of cards; one per saved standalone
session, with its `session` tab; the top bar's Lattice opens the global lattice, drilled into the shoal in view). `ui app-open` runs where the app runs: it reads the plan (in process, or over the
route for another host, which it first adds as a herdr-core machine named after the route), compares it with
`herdr-app ls`, and adds only what is missing with `herdr-app do`, labelling each terminal it starts
(`shoal.pane`). A labelled pane whose terminal came back as a bare shell is replaced; any other foreground
is left alone (the 0.9.3 allowlist). The quiet `ui app-sync` replaces such a pane too when its card did not leave by
itself: its terminal predates the machine's boot (herdr-core restored it after a reboot; the plan carries the host's
`boot_ms`) or still carries the status labels a card clears when it is left with `q`, so a reboot heals without an
operator (measured 2026-11-19: cards stayed bare shells for 35 minutes until a manual `app-open`); a shell left with
`q` this boot waits for `app-open`. A labelled pane someone took over (its card gone: the terminal predates the boot or
its own program is a bare shell, and another program in front, such as `claude agents` typed into a restored pane) is
never typed into, closed or restarted, since its foreground may be the parent of a harness's background daemon: on
`app-open` and the sync its `shoal.pane` label moves to `shoal.pane.taken`, the card's stale `shoal.*` status labels are
cleared, and a fresh card is split in beside it. A roles tab held as it is because a card in it is in use is still
repaired pane by pane, never added to; a planned role whose card is in none of the held tabs (unparked, or added with
`add-role`) gets it in one new tab of its own, the next free `roles N`, laid out like the others (`_add_held`), with
nothing closed, so the role reaches the agents list without waiting for every card to detach (measured 2026-11-22: an
unparked role stayed off the agents list while another card was attached); the next pass finds that card shown and adds
nothing more, and once nothing is in use the tabs are laid out to the plan again. This happens only when every terminal
in those tabs was read: one that cannot be read (a machine out of reach) may already hold that card.

**A live role without a card is said, never silent.** A person may close a shoal's roles tabs, and the sync respects it
card by card (`_relayout`): the app's record (`_cards` in `app-open.json`) holds the cards the last pass left on screen, so
a space with no roles tab left is one a person closed, and exactly those roles stay closed at every later sync. They closed
the tabs as they were then, so a role that comes back later gets its card: one added or unparked since is not among the
closed, and one parked and unparked between two syncs (the app's computer slept) is known by its pane's `since`, the time of
its last `role-unparked` event, which the plan carries. Only its own card comes back; the closed ones stay closed until
`ui app-open`, or their own next unpark. Tabs the sync itself closed because every role was parked leave no card recorded,
so they come back with the first role. A space with no such record and no roles tab (one made before the record, where the
two cases look the same) is laid out once: closing an unwanted tab is a click, while a hidden role works, and asks, where
nobody looks (measured 2026-12-06: five live roles with no card for two days). While any live role has no card, its
shoal says so, with the command that opens them (`ui_app.hidden_roles`): in the overview, `ui status` (and `no_card` in its
JSON) and `status`, read on the home host from its own herdr-core and on the app's computer from the sync's record
(`_hidden`); and in the app's status bar, which counts them over every machine (`ui app-sync --json`), a closed space's
roles included, and opens their cards on a click.

A whole shoal no one has seen is not one a person closed. The quiet sync opened no space at all, so a shoal made on
2026-12-07 was nowhere in the app until `app-open` was run by hand. The record now holds every shoal that has had a space
here, on any machine (`_shoals`; `_built` and `_cards` say so for one opened before it), and the sync opens a live shoal
that is not in it, once. One with no live role yet waits for its first; one hidden, on its home host or on the app's
computer, and a retired one are not opened. The app shows every space and tab at once as it makes them, so
`_in_background` shows the person's own space again after each, unless they went elsewhere meanwhile.

A saved standalone seat follows the same rule by its own record: one this app has never built a space for (no `_built`
entry) is opened once by the quiet sync, and one built and then gone was closed by a person and stays closed. Before
2026-12-12 the sync marked a new seat seen without opening it, so every later pass read it as closed and the seat never
showed; such a record (seen, never built) heals at the next sync, and a seat on screen with no `_built` entry (opened
before seats had one) is recorded so that its later close counts.

A role card in a herdr-core terminal (`HC_TERMINAL_ID` set) prints its
own OSC 7501 status each refresh, so the app's agents list, dots, sounds and toasts follow the role without a
feeder push; through an attach it writes a changed report (a Claude card) and, whatever the harness, writes its report
again when the core holds none for its terminal (`ui_view._report_during`, reading `hc get` each refresh): Claude Code's
attach client reports its session itself (`app=claude-code`) and clears that report when the background service restarts
under it, which took an attached seat's row off the agents list while the person worked in it (measured 2026-11-25), and
the app lists no agent for a terminal with no report, whatever its labels; an attached row reads `attached` after its
state and before its tooltip (`shoal.attached`, `shoalAttached`), and one whose client reports a question or permission
is in Needs you at once, ahead of its labels (`shoalClientNeed`; a dismissed row stays dismissed), while one whose client
reports its turn running under labels that still say `asked` or `question` is in Working, `answered`, greyed, until the
card's next read (`shoalClientAnswered`: you answered there); the clone reads the
terminal list once a render and not on the tick (`shoalIndex`; each row read it about 13 times, so a render took 44 ms or
more where Herdr's own takes 3 ms); a question from ledger asks also labels their count (`shoal.asks`), which the agents list's badge opens in the
actions dialog's Asks (per ask: Reply, and the issues or PRs it names); a blocked role names `auth`, `question` or `permission` (the only kinds herdr-core keeps), or, for a dead
session, a dead watcher or a blocker that cannot move, sets the terminal label `shoal.need` that the agents list's badge reads; a card sets `shoal.stale` while its row is not
live (`starting` from its start until its first status read lands, since a card back after a restart reads the status
cold for tens of seconds under the labels its last run left; `answered` or `resumed` while it shows the row ahead of
its status: your reply written on this host (`shoal msg --by user` leaves `/tmp/<id>/reply-<role>.json` beside the
ledger event) or the role's session running again (the host's listing, or the client attached under the card, whose
report the card reads each second through an attach, and once more as it ends, and keeps after it, `ui_view._client_turn`: the only
read for a role on another host), newer than the row's read, while the status still says it needs your answer
(`ui_status.card_view`), so the row leaves Needs you within one card refresh of the answer, and a status read before
the answer never brings it back with a `blocked` report and its chime (`ui_status.row_read_at`: the status time less
its host's pull age and `READ_LAG_S`, measured 2026-11-26 on an answered question that came back for a rebuild); else
`ui_status.row_stale`), and `shoal-agents` greys that
row, marks its name with `⟳` and puts why before the last known detail on its tooltip; the first card on a host to
read each status rebuild labels its time (`shoal.asof`, `ui_status.claim_asof`), and the list's header says how old the
status is (the oldest machine's newest, each on its tooltip), counting up by the second on a data timer that redraws
only when the header changes and only at the lattice's full and balanced motion tiers (`shoalTick`, `motion.js` copied
beside the clone); a row's time is its time in its section (`shoalTrackKey`
keys Herdr's stamp on `shoal.group`), started no earlier than the role's last state or queue write where the list could
not have seen it move (`shoalWhen`: the card's `shoal.updated`, from the row's `status_ts`), and a role row's tooltip
adds that last ledger update; a role row's badge opens the actions dialog on that role's Asks whatever made it
ask (ledger asks, an open question, a user wait), and the dialog falls back to its actions, saying so, only when there
is nothing there (`asksFallback`; its reopen at the remembered size keeps the verb, `resizeVerb`); and a role that finished an item and rests says
`done` once (`DoneLatch`, from the row's `last_done`), which the app holds until someone looks. A card reports its
role's or seat's name as its `app`, so the pane is headed by it; the app picks an agent's icon from its program table by
that name, and none matched, so every card drew the generic agent robot (2026-11-14). The plan names each card's
provider (`programs`), and `ui app-open` (and the quiet sync) gives each an entry of its own in the app's
`programs.json` (`install_programs`: headed by the card's name, with its provider's icon), never changing an entry
shoal did not write (those it wrote are listed in `.shoal-programs.json` beside it). A local standalone
Claude card reports its session too (`standalone_report` over `claude agents`; `done` when a turn it saw has ended),
and every such card on a host shares one listing (`ui_status.claude_rows_cached`, a locked file beside the status cache). `ui app-start` starts the app as a user
unit with its release feed pointed at a dead loopback URL (the pin: the app otherwise updates itself and then
its core), then opens a home space. `ui app-install` writes the `shoal-graph-feed` unit, installs the mods
into the app's home, and sets the 0.9.3 paste keys, the actions key and the `shoal-ocean` theme where the
person has not chosen their own, and points `settings.json`'s `sounds.done` at a silent MP3 it writes there
(`install_sounds`, `ui set app_done_sound herdr` undoes it), so a finished agent is silent and only one that needs you
plays Herdr's sound; it also installs the `shoal` icon (`shoal/ui/assets/shoal.svg`) into the user's icon
theme for every `Icon=shoal` launcher. `ui launch` in an app terminal opens the chosen host in the app, and `ui
launch --list --json [--summary]` gives the host list the app's home screen reads. Nothing here wakes a role,
types into a pane or writes the ledger; herdr 0.9.3 is untouched.

`shoal/ui/ui_actions.py` (`ui act-plan`, `ui act-apply`) is the palette without a terminal, for the app's
actions dialog. Its `add-role` verb starts a new role from the app (`shoal add-role`, its start doc checked before the
plan, or first written from guidance by `shoal doc-init`, the plan then stopping at a failed step), and its `sessions` view and `add-session` verb add a standalone seat: every machine's
candidates, saved by `ui pick --save` on the session's own machine, then opened with `ui app-open --show`. A write verb's plan builds the palette's argv, runs its `--dry-run`, names the wake cost, and
stores the argv under a one-time token (0600, runtime dir, ten minutes); apply runs only a stored argv, once,
and logs it like the palette. A caller can confirm what it was shown but cannot pass an argv of its own. The apply runs only the
CLI verbs the plans build (`ui_actions.APPLY_VERBS`: the dialog's verbs, and `set-fill` for Fill).
Read-only views (`next`, `status`, `conditions`, `asks`, `queue`, `upgrade`, `roles`) store nothing.

The Actions dialog's **Handoff** defaults to `handoff --prepare`. `handoff_flow.py` requests a role's own
restart-ready queue checkpoint through a woken ledger message, waits for a new checkpoint and a quiet
session, then calls the ordinary unforced handoff gate. It follows the restart log until a replacement
session is recorded. If a role's session changes while waiting and the spec's generation record shows a
restart of that same role on the same provider, account and host (its own context handover or restart,
not an unrecorded swap or a handoff elsewhere), `handoff_flow.py` says so, follows the new session, asks
it for the checkpoint if it is not restart-ready, and continues within the same total time limit, at
most twice (`MAX_SESSION_FOLLOWS`). Any other session change stops the handoff as before. Saved standalone seats use `handoff --session`: the current session refreshes its
start doc and finishes its turn before retirement and creation of its replacement. The saved seat label,
doc, viewer settings and space remain; provider-specific model defaults are not copied across providers.
Preview binds the current session id, and a changed seat is refused. A missing checkpoint times out.
A restart note (`handoff --note`, the dialog's Restart note) goes into the new session's first prompt after its start
doc: a role's restart gets it as `restart --note SLUG:TEXT`, set on the role for that run's brief only (`briefs.note_block`,
never saved with the spec), and a standalone seat's resume brief has it appended (`handoff_flow.resume_brief`). A role
whose Claude session has a client attached is refused before anything stops (`park._claude_client`): the client keeps
the worker alive, so the stop would report it still live and nothing would restart. A launch never runs a harness by a
path kept from earlier or by its bare name: `backends.harness_exe` looks it up afresh (`config.harness_which`:
`SHOAL_<NAME>_BIN`, PATH, the tool path, then its install locations: `~/.local/bin`, an older per-user install, every
nvm node version, the system prefixes) and waits out an update (above, "A failed restart stays due"). A role's
handoff whose restart ends without recording a new session says so at once (`FAILED: the restart of <role> FAILED:
<its log's line>. Its old session was stopped first, so <role> has no running session until a restart takes: the
health quorum relaunches it from its start doc within minutes, or run shoal restart ...`), rather than waiting out its
10 minutes; a standalone seat whose new session does not start after its old one stopped says the old one is STOPPED
and its checkpoint stands. Both check every CLI they need before anything stops.
A standalone seat can explicitly use `--no-prepare` when its checkpoint validates, has no live job-folder
references and the source is already idle. `OpenChamberBackend.create` sends a supplied resume brief with
the requested model and effort (`--variant`); role startup creates an empty session and sends separately,
with the role's model and effort on that send and on every later wake send (ledger-watch `send:`, backend
`wake`, heartbeat WAKEUP-READ, seat wakes and checkpoint requests). Measured 2026-12-11: the restart brief
and the wake sends dropped effort, so OpenCode roles restarted at variant `default` however the spec read,
and only a manual `/effort` in the TUI set the session's variant (a prompt sent with `--variant` sets it
persistently; the session update API ignores the field).

Three cases the 2026-11-09 seat moves hit by hand are now part of the flow:
- **An open question.** A Claude session stopped at a question prompt is never between turns, so a checkpoint
  request would wait to its deadline. `handoff_flow.question_open` refuses that at once, for a role and for a
  standalone seat. For a standalone Claude seat the operator may pass `--through-question`: the checkpoint request is
  then delivered with `ClaudeBackend.deliver(..., through_question=True)`, which stops the turn at the question and
  resumes the same conversation with the request (the question is dropped).
- **A seat handing itself off.** Stopping its own session would end the turn running the command. `is_self` matches
  the caller's Claude job folder or conversation (or `SHOAL_SELF_SESSION` for another harness). The seat writes its
  checkpoint first and opts in with `--no-prepare` (a self `--prepare` is refused); `detach_self` then checks that
  the start doc validates, and relaunches the handoff as a transient user unit
  (`systemd-run --user`, log in the handoff runtime dir) with `--no-prepare --await-idle` and the caller's `PATH`,
  config and `SHOAL_*` environment, since a transient unit starts from the manager's environment without the tool
  path. The unit waits until the seat is idle on two checks `POLL_S` apart, then hands off as usual.
- **Registry lineage.** Each standalone handoff appends the retired harness, session and job to the entry's
  `lineage` (the last ten), so a stale card, job or name-addressed message can be traced to the seat it belonged to.
  A leftover entry is removed with `shoal remove-session`.
- **A source stopped on its usage limit (2026-11-14).** Such a session answers no checkpoint request: each turn it is
  woken for ends at once (a Codex role claimed an issue and edited five files, then could record none of it). Waiting
  for its restart-ready mark runs to the deadline, and forcing loses what it did after its doc's stamp. `reconcile.py`
  reads each harness's own record of the last turn (`limit_stop`: Codex's `task_complete` with `usage_limit_exceeded`,
  or its headless `last.json`; a Claude transcript whose newest reply is a `rate_limit` error or the grace note; Muse's
  `quota_hint`). When it finds the stop and the session is between turns, `handoff_flow` sends no checkpoint request
  and `park.handoff`'s gate lets the handoff through without the mark or Force, adding a reconciliation brief to the new
  session's first prompt (`reconcile.brief`: the start doc's stamp, the predecessor's transcript, the tool calls it
  records after that stamp) and printing the same facts as the result. No separate dialog choice: the condition is
  detected, so Force keeps its one meaning (cut off a session that could still checkpoint).
- **Provider defaults (2026-11-14).** A move to another provider with no model or effort named records
  `config.provider_default(eco)` (`[provider_defaults.<eco>]` in the host config) on the role or seat, so the new
  session never inherits the provider client's last saved choice (Codex keeps a model picked in its interactive client
  as its default) and a later move back gets the configured default again. A role launched with no effort at all
  (`start`, `add-role`, a restart of such a role) gets the same default effort recorded (`cli.default_effort`,
  2026-12-11: an operator's `/effort medium` on a seat had saved medium for the model every Claude role shares).
- **Provider removal.** `ui_status.ecosystem_refusal` is checked by every path that starts a session on a provider:
  a role's handoff and `add-role`, a standalone seat's handoff (`handoff_flow.preflight`, from the CLI as well as the
  dialog) and Add session.

A standalone card follows its registry entry by label each tick (`ui_view.registry_follow`), harness included: a
seat moved from Claude to OpenCode or back switches its card in place, clears the app report of the old session, and
reports only while the seat is on Claude. A routed card's attach re-reads the registry on the seat's own host, so it
reaches the session the seat holds now rather than the one the card was opened with.
Through an attach the card keeps its agent labels current whatever the harness (`_report_during` with a `make` that
writes no OSC for a Muse or Codex client, which draws its own): they had frozen there, and a seat read
`session-blocked` for an hour after it cleared its wait (2026-11-14). A Muse or Codex seat's declared wait lapses at a
turn end its card saw (`_SeatReport.ended`), since those harnesses report none, and a Claude seat whose own background
tasks run between turns reads `working: background` (they are its work), not waiting.
**A standalone seat's own status counts only live tasks.** Claude Code counts a job's background tasks itself (its
state's `inFlight.tasks` and `fan`, one entry per task with `doneAt` once it ends), and that count can hold shells and
subagents that have ended (2026-11-25: an operator seat read several tasks and a subagent outstanding while two shells
were alive and every subagent had finished). Shoal cannot correct Claude Code's own panel (its attach view), but it
does not repeat the error: `backends.live_tasks` checks each entry Claude still lists against its own evidence. A
background shell writes to `<tmp>/claude-<uid>/<cwd>/<session>/tasks/<id>.output`, so it runs while a process holds
that file open (`/proc/<pid>/fd/1` or `2`); a subagent's record (`subagents/agent-<id>.meta.json`, the target of its
`.output` link there) says `finished: true` once it has. An entry with no evidence either way is taken as Claude lists
it, and the total never exceeds Claude's own count unless proven alive, so a stopped job's leftover list reads none.
`standalone_report` counts these (`between turns: 2 background tasks running (1 shell, 1 subagent); 4 more listed by
Claude Code have ended`), and `health.claude_liveness` holds a turn open only for a subagent that runs by this test
(`agents_in_flight`). A stale `queued` count is left out as everywhere (`work_in_flight`), and so is an artifact watch
(`in_flight`).
The app's reconciler (`ui_app.Reconciler._gaps`) also replaces a standalone card that sits at its own screen
with the harness and session it was opened with after its seat moved (`ui_app.seat_ids` read from the pane's
foreground argv against the plan), on `ui app-open` and on the quiet sync. A card with a harness client open in it is
left alone until the client exits.

`ui_runs.py` owns confirmed background actions: Handoff, Offline and Freeze (`ui_actions.DETACHED_TIMEOUT_S`, each
verb's own limit once detached), the verbs that can outrun the app's 30 s `exec` (an `offline off` reads every ask's
GitHub state, and `offline on` waits for its wakes). A scoped Offline is one command over its shoals (`--shoal
<id>,<id>`), so their records land together and a seat is told once; a scoped Freeze is one command per shoal. `act-apply --background` consumes the one-use token and
starts a detached worker; `act-status` returns the retained log and running or completed state (`--run`, or the newest
run for a target: a handoff's `--shoal --role` or `--session`, an offline or freeze's `--verb` with `--shoal` or
`--scope`). A running run returns its log's last 16 kB, a finished one its whole log; a scoped run's result names
each shoal (`== <id>` per command, `-- <id>` within a scoped Offline). A worker that disappears is reported as failed. The worker must not carry the app exec's `HC_SCOPE`: herdr-core ends every
process tagged with it once that exec returns, whatever its session or cgroup, so `backends.detached()` drops it
(`env -u`) for every detached launch, the worker and a Muse or Codex turn runner a dialog wake starts alike.
Reopening Handoff on the same target reconnects to its latest run;
closing the dialog does not cancel it. Reopening Offline or Freeze on the same shoal or scope follows a run still going,
and shows the result of one that ended in the last ten minutes once (`model.resumeShows`), then the form. The reply parser preserves progress paths for both background
handoffs and ordinary streamed actions. All lifecycle changes remain CLI verbs behind preview and confirm.

`shoal/ui/ui_queue.py` (`ui queue`, and `act-plan queue` and `queue-set`) is the queue manager's read side and batch. The read
is one role's queue from its latest queue version (active, next, recorded blockers) and its candidates, each with a source:
`offer`, `held` (a claim its queue omits), `board`, `released` (another role gave it up lately) or `other` (another role holds
or was offered it, with that owner). Pending transfers and the latest queue order come from `View.transfers` and
`View.queue_orders` where the ledger has them; their state rules live there. The batch turns a proposed layout into shoal
verbs, `withdraw`, `offer`, `transfer`, `msg --kind request` and `queue-order` last, each previewed by its own `--dry-run`,
with `REFUSED <item>: <reason>` lines returned by item. The plan stops at the first failed step. shoal never writes a role's
queue: the role applies the order with its own `queue` write.

### Host resource observations and placement pilot

Cross-host imbalance over compatible demand (`shoal/pool_metrics.py`): where the pool planner is
importable, the resource sampler's Prometheus text also carries `shoal_pool_placed_queued{host}`
(placed jobs queued for their lease) and `shoal_pool_waiting_compatible{host,target,key}`: those
queued jobs that `pool.compatible(target, demand, home)` says another pool host could run, by lease
key (a pinned job, or a vendor the target lacks, never counts). A rule then charges imbalance only
while the target holds nothing under that key. It recomputes at most once a minute, probes hosts
only when a placed job is queued (through the planner's probe cache), and reports a measured zero
when none is; a copied standalone sampler skips it.

`shoal resources sample|watch|report|balance|install` (`shoal/resource_usage.py`) maintains one
host stream outside git, under `<data_root>/_resources/<host>/`. The stdlib sampler can run as a
standalone file on compute-only hosts. It reads NVIDIA CSV or AMD DRM sysfs, host memory and the
configured lease-provider contract. GPU UUIDs join device observations to leases; exclusive global
GPU holds reserve all devices, shared global gates defer ownership to individual device claims,
and cpu-heavy is a separate host CPU/memory isolation scope. Raw command lines are not collected.

`watch` runs two paths: the full sample above every `--interval` (15 s) in its own thread, and a fast path
every `--fast-interval` (2 s) that reads files only (memory PSI, `MemAvailable`/`SwapFree`/`Dirty`, per-cgroup
`memory.current`/`memory.peak`/anon/file/`oom_kill` for `system.slice`, each user slice, the units under each user
manager's `app.slice` and every `docker-*.scope` under any user tree, and the top five processes by RSS with their
cgroup), so it keeps recording through a memory wedge that stops process creation (measured 2026-11-19: the
15-second sampler had no per-cgroup memory or PSI when a host livelocked). Fast records go to
`fast-YYYYMMDD.jsonl` beside the events, gzipped when the day closes and kept `--fast-retain-days` (7); the format
is in [resource telemetry](resources.md). The service's journal gets only its start, errors, an `oom_kill` line
when a cgroup's count rises and a summary every `--summary-min` (15), never each sample. The fast path also runs
the jobs-slice memory guard (Job memory ceilings above), which may stop one job unit in `shoal-jobs.slice`.

`watch` follows its own code. It imports the reservation sweep once, so a sweep fix reached a running sampler only
by a restart (measured 2026-12-04: one host's sampler had run 10 days on code from before several fixes, and a
double-booking fix took effect only after a manual `systemctl --user restart shoal-resources`). Every 60 s it stamps
the code files beside it (name, size, mtime of each `.py` module; a copied standalone sampler stamps itself only). A
stamp unlike the one it started on, read the same again 5 s later (a pull still writing is not new code yet), is
imported in a fresh interpreter first (the modules the sampler loads); if that fails, one
`resources_watch_reexec_refused` line is logged and the sampler runs on. Otherwise the full-sample thread finishes
the sample under way and stops, and between two fast records the process re-executes itself in place (`os.execv`,
same argv, same pid, so systemd keeps tracking it), logging one `resources_watch_reexec` line. Each stamp is tried
once: the stamps tried ride the exec in `SHOAL_RESOURCES_REEXEC_TRIED`, so a flapping tree or broken code never
re-executes it in a loop, and a later change is a new stamp. An exec that fails exits non-zero, and systemd's
`Restart=on-failure` starts the new code. `--no-reexec` keeps the code loaded at start. SIGTERM (a `systemctl
restart`) ends it the same way: no new sample starts, and the one under way has the join timeout to finish.

Daily JSONL contains resource samples and explicitly observed acquisition/release edges. Start
metadata is retained; release is bounded between successful observations. Failed probes cannot
close a lease. Short leases between samples can be missed. Reports time-weight per-device GPU
utilization and active fraction at a stated threshold, show memory pressure, cap interpolation gaps,
and expose coverage and open/censored intervals. They measure reservation overlap, not proven
process ownership. Missing metrics are null, never idle zeroes. Each observed episode has a distinct
identity, including when an unattributed claim later reappears.

The placement pilot is advisory: it checks fresh lease state, memory, unreserved fitting VRAM and declared GPU vendor compatibility,
queued requests and explicit session readiness. A compute-ready host without a provisioned harness
is not eligible for session migration. Recommendations retain the current eligible host within a
small score margin to limit churn. The advisor acquires no lease, changes no host mode or role spec,
and performs no handoff (CI job placement, which does act, is `job run --place`: section 6). `resources install --dry-run` previews one host service; `--enable` starts
it only when the operator applies the reviewed deployment, and restarts an already-running service so the new
unit file takes effect. See [resource telemetry](resources.md).

`sample` and `watch` also accept `--prom-out FILE`, writing each sample's GPU and lease projection
(utilization, VRAM, runtime-suspended state, held reservations and queue lengths with measured zeros for known idle keys, sample timestamp) as Prometheus text for a
textfile collector. Each sample refreshes the role-time native status cache of every live group
(not retired) with a foreground role on this host, read from the ledger clone each sample, so the
caches follow the specs; `--role-time-spec SPEC` adds one by path and `--no-role-time-live` keeps
only those (a copied standalone sampler refreshes none). `install` carries the flags into the
generated unit.

## 13. Known limitations

What this design does not handle yet, and the measurement that would trigger each change, is in
[`limitations.md`](limitations.md).

**A wake no longer waits behind a role's own waiters** (found live 2026-11-01, fixed 2026-11-18). A Claude role's
direct wake (`ClaudeBackend.deliver`, `shoal/backends.py`) was deferred `background work in flight` while its job
reported any in-flight background work, and a role that follows a long job with `job wait` has that work in flight
for the whole run, so an operator's `msg --wake` waited hours (2026-11-18: four roles' waiters held every wake, an
urgent message included). Now, when every task the job's state lists (`fan`) is one of its own waiters
(`backends.only_waiters`: each command a `shoal job wait`, `shoal ci-wait`, `gh run watch` or
`gh pr checks --watch`, beside loop keywords, `echo`, `sleep`, and output filters such as `tail`, `sed`, `grep`, `awk`), the wake stops and resumes the
session as for an idle one, and its prompt says the waiters were stopped and that the recorded waits cover the
jobs. The job units run on and the detached watcher wakes the role on each recorded `job:` or CI wait. Anything
else in flight (a test suite run in the session, a subagent, a task the state does not name) still defers, unless it is
an artifact watch or proven over, and a long deferral is paged (`wakes-deferred`). A background shell can outlive the
worker that started it: Claude Code takes it over when the session is resumed, and nothing of it runs under the new
worker. So when no shell runs there, the shells are found by the output file each holds open
(`backends.orphan_task_commands`), and they must account for every task Claude Code counts (2026-12-17: a polling script
survived the stop for one wake and held the next ones for 28 min). Two more waiters were counted as work until 2026-12-30:
a `job wait` on another role's job (its job runs on just the same; one held a wake for 55 min), and an `ssh <host>
'<loop>'` that only polls a log or a unit there, whose one process here is `ssh` (two guard notices waited 10 min behind
such loops). `backends.remote_waits` reads the script given to `ssh`: it must sleep, follow a file or run a waiter, and
otherwise hold only commands that write nothing (`REMOTE_READS`, `systemctl` queries); a script with a redirection to a
file, a program, or anything it cannot read is work. Measured on the watcher logs of 14 days in one group: 12 such holds, 168 min in all, about
90 of them behind these two kinds; of the roles' 337 background `ssh` commands it accepts 25 that were work before, each
a poll when read. A saved standalone seat adds its declared waiters (registry
`waiters`, `shoal ui handover <label> --waiter <command>`, such as an operator seat's own mail watch script): they count
as waiters for its wakes (`handover._pseudo` passes them to `deliver`, whose note then names them) and for its context
handover's idle check (`handover.idle_row`, through `work_holds`), so the reset stops them with the old job and asks the
new session to arm them again (2026-12-09: an operator seat's watcher kept it from a handover at 634k against 500k). The reset marks the
entry before it launches (`handover.mark_launch`), and a pass that finds a mark whose process is gone takes over the session that
was launched (`Backend.adopt`) instead of launching a second (2026-12-19: an upgrade restarted the feeder between the two).
