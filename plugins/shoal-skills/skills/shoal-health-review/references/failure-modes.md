# Failure-mode catalog

One entry per failure mode a review has found. Add or update an entry in the same PR as the fix.
Status is `open` (detected by this review only), `guarded` (a check or refusal in code), or
`retired` (it can no longer occur). Fields: **signature** (what the reviewer sees), **detection**,
**metric** (references/metrics.md; a failure mode without one gets one), **fix**, **status**.

## FM-1: Claude liveness read from the wrong field (2026-09-29)
- **Signature:** a Claude role's status is `active`, nothing has run for hours, and the quorum is
  silent.
- **Detection:** `claude agents --json`, where `state` is `done` while `status` is `busy`.
- **Fix:** liveness maps the turn `state`; `status` reads busy whenever any background task runs.
- **Metric:** `FM1:active_silent_h`, `wake:turn-ended-active`
- **Status:** reopened 2026-10-08, fixed the same day. On Claude Code 2.1.286 `state` also reads
  `working` whenever a background task runs, so every idle role with a live watcher read as mid-turn
  again. The job's `tempo` (`<claude config dir>/jobs/<id>/state.json`) is the turn signal now:
  `active` mid-turn (positive control), `idle` between turns (6 of 6), `blocked` on a question.
  Liveness reads `tempo` first. The harness moves this signal without notice: re-measure after
  each harness upgrade (checks.md).

## FM-2: candidates hidden behind blocked next items (2026-09-29)
- **Signature:** an idle role with blocked next items, `next` showing no `BOARD` lines, and a queue
  reason "no further eligible items".
- **Detection:** the digest's rows for the role are non-empty.
- **Fix:** blocked items hold no slot; the default reason is checked against the candidates.
- **Metric:** `FM2:idle_all_next_blocked_h` (an overstatement until candidate counts are recorded)
- **Status:** retired.

## FM-3: stale free-text holds (2026-09-29)
- **Signature:** idle on holds that cite an ended offline mode, a free lease, a merged branch, or a
  peer dependency its owner has declared clear.
- **Fix:** `blockers` judges blockers by kind; holds expire; idle is refused beside candidates.
- **Metric:** `FM3:idle_on_hold_gt4h_h`
- **Status:** guarded.

## FM-4: a maintainer answer only `user` can carry out (2026-09-30)
- **Signature:** an ask dropped as "answered" whose answer is "offer it to X"; the role passes the
  item with `suggest=` to a role that only takes offers, and holds its dependent item forever.
- **Detection:** the role's harness question history.
- **Fix:** the operator makes the offer. Proposed: a pass suggesting an offer-only role becomes a
  pending offer the maintainer confirms in one step.
- **Third occurrence (2026-10-08), with a mechanism fix.** The maintainer answered seven merge asks
  with "delegate to the assigned reviewer, authorized to change, validate and merge". The lane sent
  the reviewer mail (a first copy to the wrong role), dropped all seven asks as answered and blocked
  three items on the reviewer. Mail does not wake a role under `workwake`, and a `fill=assigned`
  role cannot claim from mail, so nothing moved until the operator offered the seven items. Fix
  (shoal): `queue --blocked ITEM=<role>:<repo#n>` refuses a role that is `fill=assigned` or `none`
  and holds no offer, handoff or claim for that item (the refusal names handoff and ask as the two
  routes), and `msg` from a role naming an item prints that it is mail. The skill's work loop says
  a delegating answer is carried out by handoff.
- **Metric:** none yet (see metrics.md, gaps). The refusal makes the durable form unwritable; the
  remaining form (an ask dropped with no blocker at all) still needs the answered-ask record.
- **Status:** durable form fixed 2026-10-08; the pass-with-`suggest=` form open.

## FM-5: upstream PR read as resolved when its checks finish (2026-09-30)
- **Signature:** an `upstream:gh-pr:` blocker or `upstream` wait on an open, unmerged PR reads
  resolved and cannot be re-recorded.
- **Fix:** upstream semantics: an open PR is pending whatever its checks say.
- **Metric:** `wake:wait-resolved` (an upper bound)
- **Status:** guarded.

## FM-6: wait target blanked by a re-declaration (2026-10-01)
- **Signature:** `WAIT ... target=-` immediately after the role wrote a target; the job ended and
  nothing woke the role.
- **Detection:** the wait record's target is empty; the ledger shows a queue write with a target
  followed by a transition without one.
- **Fix:** a re-declaration without `--target` keeps the current target; with `waittargets`, a CI
  wait needs one.
- **Metric:** `FM6:target_blanked`
- **Status:** guarded.

## FM-7: detached job waiter (2026-10-01)
- **Signature:** the job ended (rc file present, the waiter's log has its verdict), the waiter
  process is gone, and the role is still waiting.
- **Detection:** the waiter was started with `setsid`/`nohup`/`&` in a harness that does not
  report background exits.
- **Fix:** with `waittargets`, the ledger watcher wakes the role when a `job:`, `lease:`, `time:`
  or `resv:` target resolves. The protocol says to arm waiters the session owns.
- **Metric:** `FM7:no_verdict_and_gap`
- **Status:** guarded.

## FM-8: finished items parked in next (2026-10-01)
- **Signature:** `next` lists items the role recorded done, behind holds such as "complete, merged,
  nothing further".
- **Fix:** `queue` refuses a finished item in `next`; `next` prints `GONE`.
- **Metric:** `FM8:done_items_in_next`, `FM8:done_in_next_h`
- **Status:** guarded.

## FM-9: holds renewed into maintainer pages (2026-10-01)
- **Signature:** `hold-long` pages for holds re-recorded several times; the maintainer is paged
  about lane state the lane could have converted.
- **Fix:** `hold-long` wakes the role first (convert it to an ask or a checkable blocker) and pages
  240 minutes later.
- **Metric:** `FM9:hold_renewals`, `page:hold-long`
- **Status:** guarded.

## FM-10: stale blockers hidden by a local-ci wait (2026-10-01)
- **Signature:** a role chaining job units keeps next-item holds that expired hours ago; no wake.
- **Detection:** `BLOCKER STALE` lines for a role whose status is `waiting/local-ci`.
- **Fix:** the review tells the role to re-verify them when its job ends. Candidate: carry stale
  blockers into the role's job-end wake.
- **Metric:** `FM10:localci_with_stale_hold_h`
- **Status:** open.

## FM-11: orphaned ad hoc waiters (2026-10-01)
- **Signature:** a polling loop reparented to init, waiting on a path that no longer exists.
- **Detection:** `ps` for poll loops with parent pid 1. The first review found two: a log poller on a
  retired path (removed on approval), and a log-tail loop about 11 days old.
- **Fix:** waiters go through `shoal job wait` (reapable); the operator removes orphans on
  approval.
- **Metric:** none (a snapshot check)
- **Status:** open.

## FM-12: uncommitted versioned instruction edit blocks every commit (2026-10-01)
- **Signature:** lanes report their commits blocked by the instruction-sync hook, while the sync
  status reads in sync.
- **Detection:** the versioned file is modified but not committed. The hook stashes unstaged files
  and compares the committed version against already-updated homes.
- **Fix:** commit the versioned edit in the same turn as the push.
- **Metric:** none (a snapshot check)
- **Status:** open (process).

## FM-13: liveness probe blind during a harness self-update (2026-10-01)
- **Signature:** a transient "native binary not installed" from the harness CLI.
- **Detection:** the probe returns nothing for one tick.
- **Fix:** none needed if the gap is short. A review must not read that silence as health.
- **Metric:** none (a probe-error event is proposed)
- **Status:** open.

## FM-14: background service restart reaps every Claude worker (2026-10-02)
- **Signature:** every Claude role and the wake relay stop together. `claude agents --json` stops
  listing them, and `--all` lists them `stopped` (detail "ended while the background service was
  off") with no `pid`. relay-dead pages, and every watcher-dead wake reports `no-adapter`.
- **Detection:** `~/.claude/daemon.log` holds `upgrade self-respawn failed to spawn` followed by
  `adopt: ... dead=N`; each job's `exit-cause` reads `ptyhost_orphan_watchdog`. A milder cousin:
  the service retires a session idle at its prompt for 8 h (`bg retire <id>: idle-prompt`).
- **Measured:** 2026-10-02T21:27Z, 5 workers reaped, the relay among them. Six days of relay-dead
  pages and 18 pathless wakes followed until the maintainer re-attached the sessions by hand.
- **Fix:** `features.health.revive` (shoal). The quorum relaunches a dead relay before paging,
  ahead of the role wakes it will carry, and respawns a role whose worker is gone
  (`claude respawn`, conversation kept) before queueing its wake for the relay. No new condition:
  the existing watcher-dead and relay-dead ladders gain the repair step. To keep a role down, park
  it or mark it `offline`; with revive on, a role that merely has a dead session is revived.
  Retire the flag (fold it into the default) after two clean weeks on a shoal that runs it.
- **Metric:** `FM14:wakes_no_path` (the failure), `FM14:respawns` and `FM14:relay_relaunches`
  (the repair firing).
- **Status:** fixed in shoal (2026-10). Left off in the shoal that hit it, by decision (a role there is held
  down by a dead session); on for the next shoal. **Retired 2026-11** with the wake relay: direct wake is the
  only Claude wake path, and it resumes a session with no worker on its next wake (`claude --bg --resume`),
  so a reaped worker no longer leaves a wake without a path, and there is no relay to relaunch.
  `features.health.revive` is ignored. `FM14:wakes_no_path` still counts any `no-adapter` wake;
  `FM14:respawns` and `FM14:relay_relaunches` read only historical events.

## FM-15: background watcher killed every 30 minutes, a turn each time (2026-10-08)
- **Signature:** an idle Claude role takes a turn every 30 minutes that only re-arms its watcher;
  the transcript shows the background task `killed`.
- **Detection:** a Bash background command's default timeout is 30 minutes (2 h at most with an
  explicit `timeout`). The briefs never set one, and the relay doc said a background command "has
  no timeout". Measured on the test shoal: armed 23:14:45Z, killed 23:44:40Z, re-armed by a full
  turn. One role stopped re-arming on 10-07 after three kills and declared itself blocked.
- **Fix:** the briefs, the relay doc and the protocol reference pass `timeout=7200000`. That cuts
  the cost to one turn per 2 h per idle Claude role (12 a day); the cap itself is the harness's.
  Lanes pick it up at their next restart or brief reload.
- **Metric:** none yet: watcher arm-to-exit durations from the sidecars (`armed_utc` to `exit`)
  would show it; proposed for fm_report.
- **Status:** mitigated (the 2 h cap remains). Under direct wake (2026-11) a Claude watcher runs detached
  (`--wake direct`) and has no time limit; only `direct_wake: dead` still arms the in-session watcher.

## FM-16: a detached watcher hides a dead Claude worker (2026-10-13)
- **Signature:** a Claude role's session is gone (`claude agents --json --all`: no pid), yet health
  raises no condition, because its `--wake relay` watcher is still running.
- **Cause:** a detached watcher (2ad1d5d) outlives the worker; health judged liveness by the watcher.
  The trigger was the daemon's idle retirement (`bg retire <id>: idle-prompt, idle 8h`), which takes
  any background session left idle at its prompt for 8 h, typically an assigned-only lane with no offers.
- **Fix:** 7e42172. A Claude watcher counts as dead when its session has no worker, so the
  watcher-dead ladder wakes the role and revive respawns it on the same session. The detached watcher
  stays bound to it, so no re-arm is needed. Verified on a reviewer role: respawned, woken by the relay
  and writing queue v51 within about 90 s, watcher untouched.
- **Metric:** `FM14:respawns` counts the repairs; idle retirements appear in the daemon log.
- **Status:** fixed, then **retired 2026-11**. With the relay gone, a detached `--wake direct` watcher
  resumes its session itself when work arrives, so a retired worker behind a live watcher is dormant, not
  stuck: the quorum raises nothing (waking it only to re-arm cost a cold turn), and the viewer shows it
  `dormant`. A `--wake relay` watcher still running from before is read as `--wake direct`.

## FM-17: a pull during another writer's queue write kills the watcher (2026-10-13)
- **Signature:** NOWATCH on a role whose watcher log ends in `LedgerError: rebase onto origin/main
  failed ... cannot rebase: You have unstaged changes`. Seen on two roles and both
  testbed roles; the clone was clean again by the time anyone looked.
- **Cause:** a `queue` write appends claim, state and queue lines, releasing the clone lock between
  appends, then commits them as one. A watcher pulling in that gap met an uncommitted line, `git rebase`
  refused, and the error escaped the watcher's loop.
- **Fix:** the pull rebases with `--autostash` (one file per writer, so the stashed line always
  re-applies), and a failed pull counts as a fetch failure that is retried, never fatal. Regression
  test in `selftest_ledger.sh`; without `--autostash` it fails with the production error.
- **Status:** fixed.

## FM-18: the account usage limit takes the relay down for the night (2026-10-14)
- **Signature:** relayed wakes end in a turn whose transcript entry is `"error": "rate_limit"` (with
  `quotaLimits.resetsAt`), or a session stops on the `[Usage limit reached; ...]` grace note. Afterwards the relay
  reads DEAD and `relay-queue` grows past its cursor (178 wakes overnight on one shoal).
- **Cause:** every wake and relaunch spent inside the limit was lost. The relay stopped on the grace note without
  sending the wake relay-watch had printed, which was lost because the cursor moved at print time. The single
  revive relaunch landed inside the limit; its first turn errored, it never armed relay-watch, and the ladder did
  not try again. A shoal whose relay survived (on another shoal) recovered only because its ladders re-fired after
  the reset.
- **Fix:**
  - Health reads the limit and its reset from the transcripts and holds Claude wakes and relay relaunches until
    the reset. It then wakes each role the limit touched once (`usage-limit reset:wake`), and the viewer shows
    `LIMITED until HH:MMZ`.
  - A relay still down is relaunched again every 30 min, and a tick younger than 3 min is the re-arm gap, not a
    death.
  - relay-watch moves its cursor only when the same relay session re-arms, and prints one wake per role (older
    ones merged).
  - Relay-mode watchers hold their wakes while the limit is in force.
  - Selftest H4 section 32, with negative controls.
- **Status:** fixed. The relay parts (relaunch-again, the relay-watch cursor) are **retired 2026-11** with the
  relay itself; the usage-limit hold of Claude wakes, the resume wake after the reset, and the hold in detached
  (`--wake direct`) watchers remain.

## FM-19: an operational request waits behind an unrelated CI wait
- **Signature:** resources are free, a lane waits for a mode-owner decision, and that owner's plain
  peer mail remains unread while it waits for a future CI run. Watchers are live; no lease cycle exists.
- **Cause:** informational mail has no wake semantics, so the administrative dependency is unrepresented.
- **Fix:** operational requests use `msg --kind request`, automatically requesting acknowledgment.
  The existing `unacked-work` ladder tracks them regardless of recipient status. A linked response
  from the actual recipient clears them; a queue write or unrelated reply does not.
- **Metric:** `unacked-work` health-condition intervals keyed `request:<event-id>` measure outstanding
  age, request-to-response latency and escalation cost. Compare those with idle host-resource intervals.
- **Status:** guarded for typed requests; historical plain mail still requires operator review.

## FM-20: a job monitor outlives its session's rescan promise
- **Signature:** a session is between turns, but one background `shoal job wait` stays in flight
  beyond `rescan_utc`; health wakes are retained and repeatedly deferred instead of being read.
- **Cause:** the job's lifetime and its observer's lifetime were coupled, though only the observer
  needed to yield for the role to revalidate its wait and answer operational requests.
- **Fix:** local and SSH `job wait` monitors yield at a stale wait proof (any job the monitor follows, since
  2026-12-12), returning
  exit 75 with `RESCAN-DUE`. The productive job unit continues. The role reads `next`, revalidates,
  writes its queue/wait and re-arms as needed. A completed unit's actual verdict takes precedence.
- **Metric:** `watch_event.kind=job-wait-yield`, compared with expired-rescan duration and deferred
  wake latency. A yield is not a failed computation or a resource release.
- **Status:** guarded for new monitors; an already-running old monitor needs a scoped operator action.

## FM-21: an idle native viewer holds automated role wakes
- **Signature:** offers or wake requests remain pending, the watcher is alive, and Muse reports
  `attached quiet` (or attachment with unknown activity) rather than a productive turn.
- **Detection:** compare the pending event time and watcher deferral with native journal mtime,
  native lock ownership and the exact interactive resume process. Attachment alone is not work.
- **Fix:** role cards always enter a lock-free live observer; native interaction requires an
  explicit idle-only action serialized with the automated turn lock. Modern journal discovery
  restores activity estimates; unreadable role activity stays unknown. Key readers retain a
  pending Enter across refresh and the observer has q/Escape/Ctrl+C return keys.
- **Second signature (2026-11-22):** a client opened from the card's explicit native key and left
  open held a user offer for 6 h. The watcher's sidecar `last_wake` stayed a day old while
  `last_tick` advanced, and health paged "offer ... not acknowledged (woken 2x without effect)":
  its two wakes were wake requests the watcher never delivered. The cause was found by hand
  (`pgrep` for `codex resume <thread>`).
- **Guard:** the watcher records the hold in its sidecar (`held_since`, `held_reason=attached:<pid>`,
  `held_events`, `held_client`); `next --peek` (WATCH line), `show` and the agents list
  (`wakes-held`) print it; health pages it once after 30 min (`wakes-held`) naming the client to
  exit, and holds the role's other ladders meanwhile, so no held wake is paged as one without
  effect. Once the client exits, those ladders count from the delivery.
- **Metric:** `wakes-held` condition intervals (telemetry condition open/close) give the
  held duration per hold; `page:wakes-held` counts the pages. Before the guard: snapshot count and
  age of pending offers/requests beside quiet attached viewers only.
- **Third signature (2026-11-22..24):** the same client left attached while the maintainer was
  offline stalled a Codex role for hours twice, and held a Claude role's automatic context restart
  for 13.5 h (its context grew to about 913k of a 1M window). Each time the operator confirmed the
  client ran under the role's card (its parents reach `shoal view`, `codex-tail` or `muse-tail`),
  sent SIGTERM to that client only, and the held wakes and the restart went through.
- **Second guard:** while the maintainer is offline, the quorum does the same
  (`features.health.detach_cards`, default on): a card's client held past 60 min (15 min for a
  Claude context restart at 1.3x its limit) gets one SIGTERM, recorded as a msg to `user`
  ("<role>: detached the card's interactive client (pid N, ...)"). A client whose parents do not
  reach the role's card is never touched; the run says "not a card's viewer". Online, it is paged
  only, except a context restart held at 1.3x its limit: one page that the restart is pending, then
  the card's client is ended 15 min after that page.
- **Status:** guarded for role-card observation; ended automatically for a card's client while the
  maintainer is offline; paged otherwise (online, or a client launched outside SHOAL), which still
  requires `/exit` before automatic wakes can proceed.

## Not a failure: long jobs that look like a faulty monitor (2026-10-01)
A research role's waits ran for hours. Every job's waiter woke the session 3 to 27 seconds after
the unit ended. The durations came from runners yielding to CI and from lease queueing. Check the
end-to-wake history (checks.md, Waiting, step 4) before suspecting the monitor.
