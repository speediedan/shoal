# Watchers and waits

## Your ledger watcher

Your brief names the watcher and who maintains it.

- **Codex and Muse roles:** SHOAL owns the detached `--wake exec:<session>` watcher and starts one
  headless turn per wake. Leave arming, re-arming and recovery to SHOAL. The `WATCH` line in
  `shoal next` reports its health.
- **Claude Code with direct wake (default) and opencode:** arm the detached watcher from your brief
  with `setsid nohup ... &` in a foreground shell tool call. Claude uses `--wake direct` and
  opencode uses `--wake send:<session>`.
  Both deliver between turns and keep running across wakes. Re-arm when the watcher dies or needs
  a code refresh. An older Claude brief may say `--wake relay`, which uses direct delivery.
- **Claude Code with `direct_wake: dead`:** arm the one-shot watcher from the brief using the Bash
  tool's `run_in_background` and `timeout` 7200000 (two hours). Its exit wakes you. Re-arm after
  each exit, including a `killed` notification. Use the Bash tool here because the Monitor tool
  expires.

For a watcher you arm, read `/tmp/<id>/ledger-watch-<slug>.state` with `cat` and then run
`ps -p <pid>` as a separate command. Splitting the commands avoids command-substitution
permission prompts. A one-shot watcher exits on delivery and writes a verdict. Count kills only
from `killed` notifications (`shoal kill-audit`). A watcher keeps the code it loaded at spawn
(`shoal doctor` flags STALE-CODE). Record its target, owning session and exact re-arm command
under `## Running monitors` in your start doc. For a SHOAL-managed watcher, record that ownership.

## Waiting on CI, a lease, a job, or anything slow

Write a wait with a checkable target so SHOAL can resolve it. Keep short polls inside the
turn. For long waits use a durable job, a provider run or a lease and record its target
(`job:<name>`, `gh-run:<owner/repo>:<id>` or `lease:<key>`, for example).

- If your harness reports background command completion back to the session, a job, CI or
  lease waiter can provide that wake. A detached process that only writes a log needs a separate
  delivery path.
- In a headless `codex exec` or `muse exec` turn, use a SHOAL-managed job or lease for work
  that must outlive the turn. With `waittargets`, the ledger watcher checks job and lease
  verdicts and times. The health quorum checks recorded targets such as hosted CI. To check a completed
  job's result or collect its outputs, run `shoal job wait` when you wake.
- **opencode has no background commands:** a `shoal job wait` (or any long poll) in a foreground shell keeps your turn
  running, and every wake (mail, a handoff, your own rescan) queues behind it. Record the wait with its `job:` target
  and end the turn; the watcher wakes you when the job ends. (2026-12-12: an opencode role's foreground monitor held its
  turn 8.8 h past its rescan, and mail, a handoff and an operator request all waited behind it.)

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
`--place <host>` for exact-hardware comparisons. Record a `job:<name>` target and use the wait
path above. If the job moves to another host while queued (`JOB-MOVED`), the waiter follows it.

**Every job runs inside the host's `shoal-jobs.slice`.** Its `--memory-high` and `--memory-max` are capped to fit
the slice (a `(jobs slice: ...)` note says so). Declare a large job's working set with `--memory-gib N`: it sizes the
unit (MemoryHigh N, MemoryMax N plus a quarter) unless you give the ceilings yourself, placement
then skips a host whose slice lacks N GiB of headroom, and a job without `--place` is refused
(`JOB-REFUSED: shoal-jobs.slice holds ...`, exit 5, naming the jobs that hold it) when N does not fit beside them, or
the host itself has less left. Right after another launch it first waits, up to 90 s, until that job has its size.
Wait for one of those jobs to end, or place it; do not drop `--memory-gib` to get past the check.

**Threads.** A job gets its share of the cores as `OMP_NUM_THREADS` unless you set it (`--threads N`, or in the command).
Several jobs that each scan one large matrix slow each other through memory bandwidth whatever their threads: run two at a
time on a host, not five. `--critical "<why>"` (with `--memory-gib`) is for the one job a deadline hangs on: the other jobs
are slowed and ended before it.

**Size a GPU job's CPU offload from the jobs slice, not the host's RAM.** Layers offloaded to CPU live in your unit's
memory, under the slice's MemoryHigh (`shoal job status` and the `(jobs slice: ...)` note show it), however much RAM
the host has. A GPU job (`--needs gpu...`) that declares more than 60% of the target slice's MemoryHigh
(`[jobs] gpu_job_slice_frac`), or that the guard stopped at a larger peak last time, is refused (`JOB-REFUSED: this
GPU job declares ...`): offload less, use a smaller model or batch, or run it on a host with a larger slice. Only a
job that must run on that host (a numerics parity run on its GPUs) passes `--admit-over-slice "<reason>"`; the reason
is recorded and the operator is told. The memory guard STOPS a job that sits at its own memory cap with its GPUs idle
and its log silent for 10 minutes while the host's memory pressure stays high (`result=guard-stop`, the verdict says
STALLED and why): relaunch it from its last resume-safe checkpoint with a smaller footprint. A healthy offloaded job
also reads near 0% GPU, so print a progress line to the job's log at least every few minutes, also through a long
quiet phase (loading, a capture), or it reads as silent.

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
operator rather than waiting it out. A job whose wait ends `JOB-VERDICT ... result=guard-stop` was stopped by the
host's jobs-slice memory guard: it held `shoal-jobs.slice` in reclaim (the verdict and your mail give the pressure and
its memory peak). Do not re-run it unchanged on that host: place it on a host with a larger slice, or cut its resident
memory, and declare its working set with `--memory-gib N` so the slice check refuses it where it cannot fit. `result=host-oom`
means the host's own out-of-memory killer ended it, usually for a command someone ran outside every job unit, which the
verdict names: re-run it once there is room. Never start a model load or anything over 4 GiB as a plain command, over
`ssh` neither: no limit covers it, and it is ended first when memory runs out. Never run research as a `ci` job or under the host's lease directly: in the lease's
first-come queue it sits ahead of CI builds, whose acquire steps then time out (measured 2026-11-08:
three chains of recovery runs held a CI GPU for six hours ahead of two gated builds). Wait on research
runs as `research-proto` (`--wait research-proto --target job:<name>`). A run that can stop working without
exiting (a fault it catches and logs, one card of a pool out of memory, a hang) takes `--alert-re '<regex>'` and
`--stall-min <N> [--stall-paths <dir>[:<dir>...]]` on its `job run`: a new log line matching the regex, or N minutes
with nothing written to the log or under those paths, ends your `job wait` with `JOB-ALERT` (exit 7) while the job
runs on. The ledger watcher can deliver an alert a waiter did not report. Inspect the alert and decide
whether to stop and rerun the job or continue waiting. Use the job's existing alert mechanism.

**Write the wait in one `queue` call, with a checkable target** (`--wait local-ci --holder "job
<name>" --target job:<name>`). Do not follow it with a separate `shoal transition`: re-declaring a
wait without `--target` used to erase the target, and nothing could then tell the wait had ended.
Where the group sets `waittargets`, a CI wait without a target is refused, and your ledger watcher
also wakes you within a few minutes when a `job:`, `lease:` or `time:` target resolves, as a backstop for a waiter that failed.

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

`shoal job wait` yields with exit 75 and `RESCAN-DUE` when the role's wait proof expires
(its rescan deadline passed), whatever job the monitor follows. The job unit keeps running: this is a revalidation boundary, not a failed computation.
Run `next`, inspect the live target, write a fresh queue/wait and make sure the corresponding wake path is ready.
Do not mark the job failed or start duplicate work from this observer verdict.
