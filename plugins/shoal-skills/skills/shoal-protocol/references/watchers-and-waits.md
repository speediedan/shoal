# Watchers, jobs and waits

Guidance and command forms for rules 2 and 7.

## Your ledger watcher

Your brief names your watcher, its exact command and who maintains it; `next` prints a `WATCH` line when it needs you.

| role | watcher |
| --- | --- |
| Codex, Muse | shoal runs it (`--wake exec:<session>`) and starts one headless turn per wake: leave arming and recovery to shoal |
| Claude Code, opencode | detached, started once with `setsid nohup .. &` in a foreground shell call (`--wake direct`, `--wake send:<session>`). It keeps running across wakes; re-arm it only when `next` or health says it is dead |
| Claude Code under `direct_wake: dead` | one-shot: the Bash tool with `run_in_background` and `timeout` 7200000, not the Monitor tool, which expires. Its exit, a kill included, is a wake: re-arm it then |

To prove a pid, `cat /tmp/<id>/ledger-watch-<slug>.state`, then `ps -p <pid>` as a separate command: `$(...)` needs a permission
prompt. Note a watcher you arm, with its re-arm command, under `## Running monitors` in your start doc. `shoal kill-audit` counts
real kills.

The health quorum watches for unacknowledged work, resolved or expired waits, dead watchers and turns that ended while `active`,
and wakes you. A self-check timer of your own adds nothing.

## Waiting

Write the wait in one `queue` call with a checkable target (`--wait local-ci --holder "job <name>" --target job:<name>`). The
watcher wakes you within minutes of a `job:`, `lease:` or `time:` target resolving; the health quorum checks the others.

- **Claude Code** can also run `shoal job wait` as a background command, whose exit brings the verdict at once.
- **Codex and Muse:** a process started in a turn ends with it. Record the wait and end the turn; run `shoal job wait` when you
  wake, to collect the result.
- **opencode has no background commands:** a `shoal job wait`, or any long poll, in a foreground shell keeps your turn running, and
  every wake queues behind it (2026-12-12: one held a role's turn for 8.8 h). Record the wait and end the turn.
- `job wait` can end before its job: exit 75, `RESCAN-DUE`, when your wait's rescan deadline passed. The job runs on. Run `next`,
  look at the target, and write a fresh wait; do not start the work again.

If you must judge a run's state yourself: look at the level jobs fail at (matrix legs, steps), since a rollup can stay pending
above a failure; a cancelled run counts only if it is on the current head; an empty result is an error, never green.

## Starting a job

```bash
shoal job run --shoal <id> --slug <you> --name <job> --place auto --needs cpu|gpu[:N][:vendor][:vramGiB] \
  --memory-gib <N> [--cpu-light] [--ci-env NAME] --repo <checkout> [--ref <sha>] --est <minutes> -- <cmd>
```

`--place auto` picks the host with the earliest predicted finish, stages your **pushed** SHA there (a dirty or unpushed tree
stays home), takes that host's lease with the right scope, and prints `JOB-PLACED`. Write results to `$SHOAL_JOB_OUT`: `job wait`
copies them back. `--place <host>` pins a host for an exact-hardware comparison. A queued job may move (`JOB-MOVED`); its waiter
follows. A CPU suite takes `--cpu-light`, which yields to CI.

**Memory.** `--memory-gib N` is the job's true working set: it sizes the unit (MemoryHigh N, MemoryMax N plus a quarter), and
the job is refused (`JOB-REFUSED`, exit 5, naming the jobs that hold the slice) or placed elsewhere when N does not fit in the
host's `shoal-jobs.slice` beside the others, or the host itself has less left. Right after another launch it first waits up to
90 s, until that job has its size. Wait for one to end, or place it; a smaller number only moves the failure to run time. Outside
a job unit no limit covers a process, and it is ended first when the host runs out of memory.

**Model calls.** A provider CLI called in a job spends your own account, which other roles may share (`accounts=` in the launch
line). Before a batch, check that your group allows it on that account, and keep the calls at once few.

**Threads.** A job gets its share of the cores as `OMP_NUM_THREADS` unless you set it (`--threads N`). Jobs that each scan one
large matrix slow each other through memory bandwidth whatever their threads: two at a time on a host, not five. `--critical
"<why>"` (with `--memory-gib`) is for the one job a deadline hangs on: the others are slowed and ended before it.

**GPU jobs that offload to the CPU.** The offloaded layers count against the slice, not the host's RAM: size the offload from the
`(jobs slice: ...)` note. More than 60% of the slice is refused, unless the job must run on that host: `--admit-over-slice
"<reason>"`, which the operator is told about. **Print a progress line to the log every few minutes,** through loading and captures
too: a job at its own memory cap, with idle GPUs and a silent log for 10 minutes, is stopped as stalled.

**Verdicts that ask something of you:**

| verdict | what to do |
| --- | --- |
| `result=guard-stop` | the memory guard stopped it. Not again unchanged on that host: a larger slice, or less memory, declared; from its last checkpoint |
| `result=host-oom` | the host's killer ended it, usually for a command outside every unit: run it again once there is room |
| `JOB-OVERRUN-STOPPED` | it held a lease without progress, or for twice its budget (90 min by default): run it again, split it, or run it as research |
| `JOB-ALERT` (exit 7) | the job runs on; look at the alert and decide whether to stop it |

`JOB-ALERT` comes from `--alert-re '<regex>'` and `--stall-min <N> [--stall-paths <dir>[:<dir>...]]` on `job run`: worth giving to
a run that can stop working without exiting (a fault it catches and logs, one card out of memory, a hang).

## Research and reservations

Research is `job run --class research` inside a reservation your role owns, and waits as `research-proto`. In the lease's queue it
would sit ahead of CI builds (2026-11-08: a CI GPU held for six hours ahead of two gated builds).

- Take one with `shoal pool reserve --host <host> --resources gpu@<uuid>|gpus:N|cpu-heavy --for <shoal>/<you> --until
  <ISO|job:<name>>`, if your grants allow it; otherwise the operator does. It is all or nothing: the request holds nothing until
  every device is free (`RESERVE-WAITING <id>`). Start it with `setsid nohup ... &` and wait on `resv:<id>`: it outlives a wake
  that stops your session, but a command chained behind it does not. If it is lost all the same, you are told: file the
  same request again within 30 min and it keeps its place.
- Release it, or drop a request you no longer need, with `shoal pool release <id> --host <host>`, as soon as the research is done:
  its devices are out of everyone's CI.
- Need it longer? `shoal pool extend <id> --until <ISO|job:<name>> --host <host>` keeps the id and the devices. It is refused while
  another role's request waits for any of them: then ask the operator.
- Requests are granted in line (`pool status` numbers them). Only the operator reorders it: ask, rather than cancel and file
  again to get ahead.
