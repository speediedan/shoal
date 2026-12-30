---
name: shoal-operator
version: 0.1.0
description: >-
  Duties of the person (or agent acting for them) who operates a SHOAL group: starting,
  restarting and upgrading it, going offline and coming back, and answering the inbox where
  health pages land. Load it before running any `shoal` lifecycle command, when a page arrives, or
  when asked how to steer a group's roles.
---

# SHOAL operator

Every command, with placeholders, is in `docs/operator-cheatsheet.md`. The components behind them
are in `docs/architecture.md`. Every write verb takes `--dry-run`: run it first.

## Start

1. `shoal doctor` passes on the host (config in `config/host.toml`, tools on `PATH`).
2. Each role has a start doc (`plan_state.md`) with a `## grants-needed` section.
3. `shoal start ... --dry-run`, then without `--dry-run`, then
   `shoal install-systemd --spec <spec> --enable` for the timers.
4. Each new role asks for any grants still needed from its start doc. Answer through the current
   client's question tool if the role surfaced a prompt, or from the role's **Asks** view for a
   headless wake such as `codex exec` or `muse exec`.

## Restart

`shoal restart --spec <spec> [--only <role>,...] --dry-run`, then for real. Grants do not carry
over: each restarted session asks again. The residual lane restarts alone with `aux-launch`, without
a new incarnation. Each role uses the wake path configured for its harness.

Old incarnations stay in each harness's session list until pruned. With `features.prune` on, a
restart or handover prunes the role's earlier incarnations once the new one is proven.
For a one-off cleanup: `shoal prune-incarnations --all-specs [--standalone] [--matcher] --dry-run`,
read the keep/prune table, then run it without `--dry-run`. It never removes a current, parked or
registered session, a live one, or one whose worktree still exists. For a Claude seat, handoff prunes its older jobs automatically, keeping the session it left and the new one
(host `prune_standalone`, default on; `SHOAL_PRUNE_STANDALONE=0` keeps them for a hand prune).

## Retire

Propose it to the maintainer when a shoal has no open items, or when all its remaining work belongs to another shoal. Never
start it on your own: the maintainer decides which roles move or end, what happens to each board, and which bulk data goes.

1. `shoal retire --plan --shoal <id> --note "<why>" --out plan.json` reads every host and drafts the outcomes. Go through them
   with the maintainer and edit `plan.json`. `distill` is off; turn it on for a role whose start doc needs a last clean-up.
2. `shoal retire --apply plan.json --dry-run`, then `--step settle` until nothing is listed, then the whole `--apply`. Run the
   same command again if it stops. `--yes-delete` and `--yes-close-board` need the maintainer's word for each entry they
   cover, and neither can be undone. If close says that a moved role still waits on a job of this shoal, let that role take the
   result up first.
3. `shoal retire --verify --shoal <id>` must exit 0. Then edit the shared units and host configuration it names, and report
   what was kept.

Every grant ends with the shoal; a moved role that still needs one gets it signed again in its new shoal. `shoal unretire`
brings the spec back, not the grants. For a shoal retired before these steps existed, run `--verify`, then `--verify --fix`.

## Accounts

A provider can have more than one account on a host: declare each extra one in the host config
(`[accounts.<name>]` with `provider` and the `env` that selects it), then `shoal accounts --check` lists
them with each provider's own sign-in answer. A role or seat records its account; to move one to another
account of the same provider, `shoal handoff --spec <spec> --only <role> --account <name> --prepare`
(a seat: `--session <label>`), dry-run first. It keeps the host, model and effort. The default account
is named after its provider (`--account claude`). A role never chooses its own account. Moving a role to
another provider (`handoff --ecosystem <provider>`, or the Handoff dialog's provider) pins it there: automatic
balancing (quota handoffs) keeps it on that provider until a later explicit handoff moves it, and `shoal show`
prints the pin. Add `--no-pin` to move it without one (it also clears a pin); `[accounts] pin = [<slugs>]` in the
host config pins by slug without a handoff. `[accounts.models] <slug> = ["claude", "codex"]` instead lets a role
fall back to the next provider when its own will not last until its next reset, and come back after; `shoal accounts`
prints each provider's outlook. While you are online it moves nothing unless `[accounts] fallback_online = true`. An
explicit handoff to a provider that is not the role's first keeps it there. SHOAL does not
check a provider's account limits: a launch on an account that is not signed in fails with the
provider's message, so read `accounts --check` first. A meter that reads `HTTP 401: login rejected` for an
account no session runs on is usually a lapsed access token, not a lost sign-in: `shoal accounts --keepalive`
refreshes it through the CLI (and `[accounts] keepalive = true` lets the meter do it itself).

A Claude sign-in ends about 28 days after its login whatever the keepalive does, and only the maintainer can renew it, in
a browser; health pages 3 days and 1 day before. On the account's host run `shoal accounts login --account <name>`
(`--dry-run` first): it starts the login detached, and prints and mails the maintainer the link. They sign in there and
hand in the code the page shows themselves, with `shoal accounts login --account <name> --code -` on that host, which reads
it from stdin. Never ask for a password, an MFA code or that code in mail or chat, and never put the code in a command's
arguments. The login is watched for 30 minutes and its outcome is mailed; until it completes the old sign-in stands. The
link dies with its login: the first command makes a fresh one. `[accounts] login_at_page = true` lets the page start it.

## Upgrade

`shoal upgrade --spec <spec> --dry-run` first. It names each change's rollout class (live, re-arm,
brief, restart), runs the selftests and applies feature edits. A restart class is never done by
`upgrade`: follow it with `restart --only`. `--pull` fast-forwards shoal's checkout here and on the
shoal's other hosts first, so a merged change is rolled out in one command.

## Offline and back

Before you leave: `shoal offline on --shoal <id> --until "<when>"`. Roles then record their asks
and keep working, and pages are held. When you return: `shoal offline off --shoal <id>` (`<id>,<id>` or
`--all` for several), then answer the question sets each role raises (stale asks are dropped first).

The command returns within seconds: the mode is recorded in every shoal and the asks are listed,
while the roles are woken in the background. `shoal offline status --shoal <id>` says how each wake
went. A wake that failed is mailed to the maintainer as well, and the role's own quorum wakes it within
minutes, so do not toggle again for one. A script that needs the wakes done when the command returns
passes `--wait`. If a return was slow, read its `offline-timing` events and the `wait_s`, `slot_s` and
`deliver_s` of the `ledger-wake` events after it in the shoal's telemetry before guessing at a cause.

**Autonomous** (`shoal offline on --autonomous`) is offline mode one level up, for an absence in which the shoal should decide
without the maintainer. Its authority is in grants they signed for it (`shoal grant --while autonomous`; `--kind proxy` for a role
or `ext:<seat>` that decides in their place), which rest whenever the mode is off. Never set the level, or sign such a grant,
without their first-person word. `shoal grants --shoal <id>` shows what holds and what rests. `offline on` alone goes back to
plain offline, `offline off` ends both; a change of level wakes nobody.

**An operator seat acting as proxy.** A saved standalone seat that keeps the group for the
maintainer while they are away is told of their return only if `offline off` can find it, so
register it when they leave: `shoal offline on ... --proxy <your label>` (`<label>@<host>` for a
seat on another host; repeatable), or once in the host config, `[offline] operator_seats =
["<your label>"]`, which `offline on` records when it has no `--proxy`. The registration is in the
ledger, so a return toggled from any host (the laptop app included) tells the seat once, between
its turns, naming every shoal. Registered, the seat may sign the maintainer's actions it carries out
`--by user` (grants, mail) without losing the return message; an unregistered seat is found only
when it wrote as `ext:<label>`. Roles send mail meant for the seat to `ext:<label>`, and the
offline banner says so: read it with `shoal show --shoal <id> --slug ext:<label>` (or your mail
watch). On the return message, report to the maintainer what you did and what is left, and treat
any overnight latitude as ended unless they renew it.

**A Claude client left at an open question.** An attached `claude attach` client holds an Asks
answer until the client exits or answers the question. For a headless Codex or Muse role, the
Asks reply is a wake that waits for the native client (`codex resume` or `muse resume`) to exit.
Use the read-only role card to follow a role without holding its wakes.

For a Claude question hold, `offline on` lists each such role
("QUESTION HELD: <role> ... (pid N, ..., on <host>)") and detaches nothing, since the maintainer may
be typing in it. While they are offline, a hold past `features.health.question_attached_min` (10 min)
is mailed to each registered seat once ("<role>: held: client attached (pid N on <host>) with an
open question; user offline ..."). Then run the remedy it names, `shoal detach --shoal <id> --slug
<role>` (`--dry-run` first if unsure): it ends that client only, on the role's own host, never the
session, its watcher or a view elsewhere, and prints what it killed. The watcher delivers at its next
tick; confirm with `shoal next --shoal <id> --slug <role> --peek` (no `holding` on its WATCH line).

**A Claude question with nobody attached.** With no client there, only an answer moves the hold. While the
maintainer is offline, a hold past `features.health.question_held_min` (30 min) is mailed to each
registered seat once ("<role>: held: its session has sat at an open question for N min with no
client attached; user offline ..."), saying whether an answer is already pending. A pending answer
goes through the question at the watcher's next tick (the page says what keeps it otherwise). With
none, answer within the latitude the maintainer gave you, from the Asks path (`shoal msg --shoal
<id> --to <role> --wake --text "re ask <n> [<id>] <answer>"`, the asks the page names), which the
watcher delivers through the question; or leave it for their return.

## Freeze for a window

Before a restart or maintenance window: `shoal freeze on --shoal <id> --note "<why>"`. Every role
is woken to checkpoint and sleep, and `job run` refuses new units. Wait for sleep statuses and no
running job units. Afterwards: `shoal freeze off --shoal <id>`, which wakes every role to resume.
Never announce a freeze by message alone: a message has no end, and lanes honor it indefinitely.

## A deliberate reboot, reset or hang test on one host

Open a window first: `shoal maintenance on --server <host> --until +90m --note "<why>" --wake`. Jobs,
reservations and placement then refuse the host, and every role's `next` names it. A lease or pool
hold is not enough on its own: each one dies at the host's first reboot. Still hold the host's
`gpu` and `cpu-heavy` leases for the CI agent, and take them again after every boot in the window.
End it with `shoal maintenance off --server <host>`, then wake any role that did not come back.

## A long queue of GPU work

When GPU work is expected to keep a host busy for hours, arm the idle-GPU watch on that host:
`shoal gpu-watch on --shoal <id> --for 12h --notify <lead role>` (`--gpus <uuid>,...` for some of its GPUs,
`--no-wake` to never wake a role, `--for always` to keep it on). Give it `--work-list <path>`, a ranked text list the lead
keeps of the GPU work still to run (owner, GPUs, ready or what it waits on; open entries at its top, since `gpu-watch status` notes lines the model does not see): without one the model sees only waiting roles
and finds nobody to tell. Arm cards that some work needs together as one set. It treats a GPU held by a lease yet idle like an unheld one, mails the holder or
the owner of a reservation waiting elsewhere first, asks a budgeted model only after `--model-min`, and wakes a role
only after that model found runnable work the mailed role left alone. Its routine notes to you are async info
prefixed `GPU-WATCH:`; only `GPU-WATCH ESCALATE:` (a request, at most once per idle episode) needs you: the steps did
not get the GPUs used. `shoal gpu-watch status` shows what it found and spent, `shoal gpu-watch report` how each step
did; `shoal gpu-watch off --all` when the queue is done (it also ends at `--for`). Update `[gpu_watch] free_model`
in the host config when a better free model appears, or when a `GPU-WATCH:` note says the free model
stopped being free and names its replacement.

## Inbox

Health pages come to the operator seat first, as mail to `ext:<label>` (the host's `[offline] operator_seats`), online and
offline alike. The maintainer gets only what they alone can act on, and what the seat leaves: a page whose condition still
holds an hour later (`features.health.operator_page_min`) goes to them as a message to `user` and on the spec's
`features.health.page` channels (an issue, a phone push). So act on each page within the hour; when the right action is to
leave it, say why in a linked answer (`shoal msg --shoal <id> --by ext:<label> --to <role> --re <page id> --text "<why>"`),
which closes it. With no seat configured every page is the maintainer's. For each page: read `shoal show --shoal <id>` and the named role's `shoal next --shoal <id> --slug <role>
--peek`, then act (offer, withdraw, `msg --wake`, restart the role) or record why not. A page that
repeats means the ladder ran out: the role could not recover by itself. A `wakes-held` page ("an
interactive client (pid N, ...) has held N wake(s)") means a native client you or someone opened on
the role's session is still attached. Exit that client (for example, `/exit` in Claude Code or
Codex) and return to the read-only role card. The watcher delivers pending events at its next
tick. If authorized to detach for someone else, preview `shoal detach --shoal <id> --slug <role>
--dry-run` and confirm the named client first. While you are offline the quorum does this for you: a card's
client left attached for an hour (15 min for a Claude context restart at 1.3x its limit) gets a
SIGTERM, to that client only, and a msg to you says so ("<role>: detached the card's interactive
client (pid N, ...) after M min while you were offline"). Online, a context restart held at 1.3x its
limit pages you once that the restart is pending; detach within 15 min, or a card's client is ended
for it then. The card is back on its read-only view; reopen
the client from it if you still need it. A client you started by hand in a terminal is never ended.
`features.health.detach_cards: false` turns this off for a spec.

A `wakes-deferred` page covers Claude's own background work. It comes once per episode,
past `features.health.deferred_work_min` (60 min). Verify the task list and leave productive
work running. If a stale task is holding wakes, stop that task through Claude's `/tasks`
after verifying it. Another wake queues behind the same hold. For Codex and Muse, inspect the
exec turn lock and the native client separately. For a live turn, check the transcript and
job state before intervening. For an attached client, use the `wakes-held` path above. Run
durable work in SHOAL job units and wait on the recorded target so a headless turn can end.

A failed restart stays due: the quorum retries it after 5, 10, 20, then every 30 minutes, and pages once
after three failures in a row ("<role>: its restart has failed 3 times in a row since ...; last error: ...").
Read the error and its restart log. A missing harness CLI (for example a dangling executable link during an update) can be transient: each launch
looks the CLI up afresh and waits up to a minute for it. `shoal doctor` says where it looked; a
`harness-missing` page (30 min) means the install is broken: reinstall it, and the next retry relaunches the
role from its start doc. A handoff whose restart failed prints `FAILED: the restart of <role> FAILED ...`:
the old session was stopped, and the quorum relaunches the role within minutes, or run `shoal restart --spec
<spec> --only <role>`.

For Claude seats and roles, a `claude-daemon` page says closing a Herdr terminal would end a Claude account's daemon, or some of its sessions
(they carry the terminal's `HC_SCOPE`): keep that terminal open, run `shoal claude-daemon takeover --account <account>`
(`install` first if `status` says it is not installed), then stop and resume each named session at a quiet moment.

A `job-throttled` WARN in the health journal (a page if it lasts 30 min) names a job whose own cgroup stalls on
memory: it reads `active` and makes little progress. `shoal job status --shoal <id>` shows its pressure and its
slice's; stop a job sharing `shoal-jobs.slice`, or raise `[jobs] slice_memory_high` in the host config. A
`GUARD-STOP <unit> on <host>` page means the jobs-slice memory guard already stopped that job (the slice's full
pressure held at 60% or more for 30 s): nothing to stop by hand; see that its role re-runs it on a larger slice or
smaller, and tune `[jobs] psi_guard*` in that host's config if it fired on work that should have run. A `host-memory` page means the host itself
ran out of memory, or stalled, through something that is no shoal job (it names what held the most): find that command's
owner and have it run as a job unit. A note `a command outside every job unit holds N GiB` is the early form of it, and
`HOST-OOM <unit>` says the host's own killer ended that job and for what. A research
request that should not run any more is cancelled with `shoal pool release <id> --host <host>` even before its
grant (`pool status` lists it as `waiting ..., holding nothing`); never kill its hold processes by pid.

A role that needs its reservation longer runs `shoal pool extend <id> --until <ISO|job:NAME> --host <host>`: same id, same
holds. While another owner's request waits for any of it the command refuses, and the role asks you: decide between the two,
then extend it with `--force`, or let it end.

Waiting research requests on a host are granted in line (`pool status` numbers them, `waiting 1. <id>`). As the GPU
arbiter, reorder that line with `shoal pool move <id> --after <id2>` (or `--before <id2>`, `--first`, `--last`) on
the host the requests wait on, with `--note "<why>"`: the request keeps waiting with its launcher intact and takes its
new place within one poll; do not cancel and ask for a re-file, which kills the role's launcher. It prints the new
line and tells each affected owner (`reservation-moved`). It refuses a held reservation and a move between requests
that want nothing in common. Only the operator seat reorders: a role must not move another role's request.

## Standby seat

A second host can hold a standby for the operator seat (`[standby]` in its config, `shoal standby status` there). It takes
over only after its 20 min limit of complete silence from your host, or, while the maintainer is offline, when your seat
cannot act and mail has waited an hour. If you are the primary and find a `STANDBY HAND-BACK` message, read the standby's
log before you act: what it answered or moved is done. Open a maintenance window before a planned reboot, or it may step in.
If you are the standby, run `shoal standby check` before EVERY write and stop when it fails. A `standby-late` page means it has stopped looking: check its timer on its host.

## Health review

On a schedule, after an upgrade, or when pages repeat, run the review in `shoal-health-review`. It
proves each role's status, restarts stalled roles, and feeds every failure mode back into shoal
and into the review itself. Read `shoal capability board` (enable the optional rolling board once
with `shoal capability enable --raters <model@effort>[,...]`) and `shoal report messaging --all`
during the review to spot model regressions, unanswered peer requests, and stalled peer waits.

## Steering

Give work with `offer` (`--now` only when it cannot wait), take it back with `withdraw`, and
message with `msg` (mail does not wake a role; `--wake` does). Never write to a role's own ledger
file.

**Parked means no session.** A parked role takes no wake, does no work and raises no question; there is no limited work
while parked. To have a parked role do something, unpark it (`shoal unpark --spec <spec> --only <role> --by <your label>
--note "<why>"`), and park it again after if it should rest. Its queue, claims and open asks are kept, mail to it waits, and
a job it started runs to its end. So a question from a role you think is parked means it is not: `shoal show` lists the last
parks and unparks with who or what did each (`role-parked` and `role-unparked` in the ledger). A park with `--until` ends by
itself when its target resolves, and the maintainer gets one plain message about the roles that came back that way.

A `parked-live` page means a role recorded as parked still has a running session, client or watcher: someone resumed it by
hand, or its stop did not take. Detach any client and `shoal park` it again, or unpark it if it should work.

The overview and `shoal ui status` say when live roles have no card in the Herdr app (their tabs were closed), with the
`shoal ui app-open` line that opens them; the app's status bar counts them too, and a click there opens them.

**To move a role to another shoal**, use `shoal move-role --from <shoal> --to <shoal> --only <role>[,<role>]`, never
`remove-role` and `add-role` by hand: those drop its queue, claims and asks, and run the archive hook on a folder still in use.
Run it with `--dry-run` first and show the maintainer the plan: `LEFT` items cannot come, `outside` items are not covered by
the new shoal's board, and each `GRANT` line is one only the maintainer can sign there. Name roles that wait on each other in
one command. The role must be parked or at a boundary; wait for that rather than cut a turn off. If the command stops
halfway, run it again: it finishes the move, and until then both copies refuse to start. **To rename a role** (its mission changed),
run the same command with `--to` the same shoal and `--as <new name>`, `--doc <start doc>` if it gets a new one: it keeps its
open work, its history stays under the old name, and one role is left. Grants signed to the old name are listed to sign again.

With `features.autopark`, an idle role holding nothing is parked after a grace (`parked until
offer:<role>` in `show`). Offer it work and the quorum relaunches it from its start doc within a
few minutes; a message alone does not. An attached client keeps a role out, so a role you leave
attached never auto-parks.

## A standalone seat's own status

A standalone seat has no role queue. Check its session and registry state with
`shoal ui standalone`. Keep its start doc current and verify its mail and check-in wake path at
handoff. A seat's backlog of follow-ups, read only when it picks what to build next, can live in a sibling file the start
doc links to (the protocol's work loop, at the checkpoint). A Claude seat can use a harness task that re-invokes it on completion. For a headless
Codex or Muse seat, use an external event watcher, such as a user systemd timer that delivers
through SHOAL's saved-seat wake path between turns. Keep pending events until delivery succeeds.
Behind that path, the UI feeder's watchdog (`shoal ui watchdog --list`; on by default for operator
seats) wakes the seat with `ext:<label>` mail its watch missed for 15 minutes, and raises a needs-you
alert on its row for a turn with no activity for 45 minutes or a harness that stops answering.
Standalone wait declarations below describe status. A separate watcher or peer delivery
must provide the wake. Automatic context reset of a saved seat currently uses Claude's
context gauge and idle state. In another harness, checkpoint the start doc and use a
manual `shoal handoff --session <label>` at a quiet boundary (see `docs/handover.md`).

The agents list shows:

- **working** while a turn runs, and (**working: background**) for a Claude seat with verified live harness tasks between turns.
- **blocked: session-blocked** or **waiting** when it declares a wait. End a turn that waits on another session (a
  review, a lock) or on a target with `shoal ui wait <your label> --on <session or role> [--target gh-pr:<owner/repo>#<n>]
  [--why "<a few words>"]`, or `--target` alone for a PR or run. It covers the turn that declares it: declare it again at
  each turn's end while it still holds, and `shoal ui wait <your label> --clear` when it is over. Without it, a seat
  waiting on a review reads as idle.
- **needs you: question** at an open prompt, and **needs you: your-turn** after a reply, until the maintainer dismisses
  it (`shoal dismiss --session <label>`); the dismissal lapses at the next reply.
- **held** when idle with nothing declared, or stopped.

A standalone seat raises its own decisions through a supported question tool in the attached
client. In a headless turn, put the full question and choices in the final response and keep
the pending decision in the start doc. The maintainer replies on the saved seat's card. Hold
the dependent action until they answer.
