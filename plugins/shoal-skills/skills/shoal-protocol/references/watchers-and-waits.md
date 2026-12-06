# Watchers and waits

## Your ledger watcher

Your brief gives the exact `shoal ledger-watch` command. Arm it in the way your harness supports:
- Claude Code (the default): a detached watcher (`--wake direct`, started once with
  `setsid nohup ... &`, not as a background command). It delivers each wake to you directly between
  your turns: your session is resumed with the wake as its prompt (stopped first when it sits idle at
  its prompt). The watcher keeps running: no re-arm after a wake, and no time limit. An older brief may
  say `--wake relay`; it means the same;
- Claude Code under `direct_wake: dead`: a background command that re-invokes you when it exits (the
  Bash tool with `run_in_background` and `timeout` 7200000, the 2 h maximum, never the Monitor tool,
  which expires). Every kill costs you a turn; a kill is a wake: re-arm;
- a detached process that sends its wake to your session id (opencode). It sends only between your
  turns and keeps running after each wake, so it needs no re-arm; arming it again while it runs prints
  `ALREADY ARMED` and changes nothing.

**Rules:**
- **Armed means proven.** Its pid is alive (`ps -p`) and matches the sidecar. Re-arm after every
  wake and prove it in the same turn. A lane that acted on a wake and never re-armed is deaf.
- **Prove a pid with two separate commands.** First read it: `cat /tmp/<id>/ledger-watch-<slug>.state`
  (the `pid=` line). Then run `ps -p <that number>`. Never use
  `$(...)` command substitution (`ps -p $(cat ...)`): it always needs a permission prompt in a
  harness with manual permissions, so the proof stalls on the maintainer.
- **An exit is not a kill.** `ledger-watch` exits by design on every wake it delivers, and logs a
  verdict line when it does. Tally kills only from notifications with status `killed`
  (`shoal kill-audit`).
- **Re-arm after a tool upgrade.** A running watcher keeps the code it loaded at spawn;
  `shoal doctor` flags STALE-CODE.
- **Record it in your plan_state** under `## Running monitors`: target, exact re-arm command,
  owning session. A successor cannot re-arm what was never written down.

## Waiting on CI, a lease, a job, or anything slow

Every wait has a watcher of its own that wakes you: a job waiter (`shoal job wait`), a CI waiter,
or a lease waiter. Each has one of two shapes:
- **self-wake**, for long waits: it notifies your session and exits;
- **foreground**, for short waits: a blocking poll inside the turn.

A detached process that only writes a log is not a watcher, because an idle session never reads
the log. That includes `setsid nohup shoal job wait ... &` in a harness whose background commands
do not report back: it finishes, writes its verdict to a file, and wakes nobody.

**A headless turn** (`codex exec`, `muse exec`) runs no waiter at all: a background command it
starts ends with the turn, unfinished (`exit -1`). Record the wait with its target (`queue --wait
<sub> --target job:<name>|gh-run:..|lease:..`) and end the turn: the watcher shoal runs for you
starts your next turn when the target resolves.

**Run CI on the best pool host.** For local CI expected to take more than a few minutes, let the
pool place it instead of queueing behind your own host's lease:

```bash
shoal job run --shoal <id> --slug <you> --name <job> --place auto --needs cpu|gpu[:N][:vendor][:vramGiB] \
  [--cpu-heavy] [--ci-env NAME] --repo <checkout> [--ref <sha>] --est <minutes> -- <cmd>
```

It picks the host with the earliest predicted finish (your own host on near-ties), stages your
**pushed** SHA there (commit and push first, or pass `--ref`; a dirty or unpushed tree stays home), wraps
the command in that host's lease with the right scope, and prints `JOB-PLACED`. Write results to
`$SHOAL_JOB_OUT`: `job wait` copies them back to your host at the verdict. Pin a host with
`--place <host>` for exact-hardware comparisons. Follow it with `job wait` and a `job:<name>` target as
below; the job may move to another host while still queued (`JOB-MOVED`), and its waiter follows it.

**CI jobs that hold a lease have a runtime budget** (90 min by default, from the lease grant). Past it
you are told once (`JOB-OVERRUN`) while the job progresses. A job with no progress for 20 min (idle CPU,
log unchanged), or still running at twice the budget, is stopped to free its lease, and you are woken
with the reason and its log's tail (`JOB-OVERRUN-STOPPED`): re-run it, split it, or run it as research.
A job that holds no lease and uses almost no CPU (a hosted-CI watcher) has no budget; one doing CPU work without a
lease (2+ cores for 10 min) is budgeted from its start: run CPU suites with `--cpu-light --place auto` instead.
Split a long suite, or run long experiments as `--class research` inside a reservation your role owns.
The operator (or you, where your grants allow) takes one with `shoal pool reserve --host <host> --resources gpu@<uuid>|gpus:N|cpu-heavy --for
<shoal>/<you> --until <ISO|job:<name>>`; a research job outside a reservation is refused. A request is all
or nothing: it waits holding nothing until every device it asked for is free (`RESERVE-WAITING <id>` on stderr),
and a device another reservation holds, even one of yours, is never granted to a second one. To drop a request
you no longer need, run `shoal pool release <id> --host <host>` on it (its `pool reserve` exits
`RESERVE-CANCELLED`); never kill its processes by hand. Requests on a host are granted in line (`pool status`
numbers them); only the operator reorders that line (`shoal pool move`): never move another role's request, and ask
the operator rather than cancelling and re-filing to get ahead. Release a reservation as soon as the research is done
(`shoal pool release <id> --host <host>`): it is taken out of everyone's CI. A job that reads `THROTTLED` in
`shoal job status` (or prints `JOB-THROTTLED` in its wait) is stalled on memory, not working: say so to the
operator rather than waiting it out. Never run research as a `ci` job or under the host's lease directly: in the lease's
first-come queue it sits ahead of CI builds, whose acquire steps then time out (measured 2026-11-08:
three chains of recovery runs held a CI GPU for six hours ahead of two gated builds). Wait on research
runs as `research-proto` (`--wait research-proto --target job:<name>`). A run that can stop working without
exiting (a fault it catches and logs, one card of a pool out of memory, a hang) takes `--alert-re '<regex>'` and
`--stall-min <N> [--stall-paths <dir>[:<dir>...]]` on its `job run`: a new log line matching the regex, or N minutes
with nothing written to the log or under those paths, ends your `job wait` with `JOB-ALERT` (exit 7) while the job
runs on, and your watcher wakes you for one no waiter reported. Act on it (stop the job, fix and re-run, or let it run
and re-arm the wait, which continues after that alert); do not write your own log-polling watcher for this.

**Write the wait in one `queue` call, with a checkable target** (`--wait local-ci --holder "job
<name>" --target job:<name>`). Do not follow it with a separate `shoal transition`: re-declaring a
wait without `--target` used to erase the target, and nothing could then tell the wait had ended.
Where the group sets `waittargets`, a CI wait without a target is refused, and your ledger watcher
also wakes you when a `job:` or `lease:` target resolves, as a backstop for a waiter that failed.

**A finished item leaves `next`.** Record it `--done` and drop it from `--next` in the same write; it
is never parked behind a hold. `queue` refuses a finished item in `next`.

**Waiter predicates must be total:**
- Watch terminal states at the level jobs actually fail at (matrix legs, steps), not only a
  rollup that can stay pending while legs fail underneath it.
- Name `cancelled` explicitly: a cancelled run is tolerated only if it is not on the current head
  (check the sha).
- An empty query result is an ERROR, never green.
- Read your predicate back when you arm it.

Pass a checkable `--target` on your `queue --wait`, so the health quorum can resolve the wait
itself and wake you if the target finished while your waiter died.

## The health quorum (what watches you)

Two health timers, run by the operator, evaluate every role on a schedule. They look for
unacknowledged work, resolved or expired waits, dead watchers, a turn that ended while `active`,
and blocking items left unscheduled. They wake you through your harness's adapter,
and page the maintainer when a wake has no effect. You never need a self-check timer of your own.


### A job monitor can yield before its job ends

`shoal job wait` yields with exit 75 and `RESCAN-DUE` when the role's matching job wait proof
expires. The job unit keeps running: this is a revalidation boundary, not a failed computation.
Run `next`, inspect the live target, write a fresh queue/wait and re-arm the monitor if still needed.
Do not mark the job failed or start duplicate work from this observer verdict.
