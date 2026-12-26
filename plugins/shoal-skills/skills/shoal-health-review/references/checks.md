# Checks per status

Every check is read-only. `<id>` is the group id, `<role>` a role slug, and `<state>` the per-group
state directory (`/tmp/<id>/` by default). Harness stores and the data root come from your host
map.

## Active

1. **Is the session mid-turn?**
   - Claude Code: use the job's `tempo` turn signal, which SHOAL normalizes. Both `status` and
     `state` in `claude agents --json` can report activity from background work (FM-1).
   - opencode: use the server's session status (`status:idle` or busy).
   - Codex and Muse: use the automated exec turn lock. When the viewer reports an attached
     native client, check recent writes to the Codex rollout JSONL or Muse `session.jsonl`
     before counting it as work. A quiet client can still hold wakes. Read the `WATCH` line in
     `shoal next --peek` and return the client to the read-only role card when it is safe
     (FM-21). While the maintainer is offline, the quorum can end a card's client after an
     hour (`detach_cards`). A longer hold warrants checking whether the client was started
     by hand, the detach failed, or the feature is off.
2. **Is it making progress?**
   - When it last wrote to the ledger (`shoal show`, last event).
   - The tail of its transcript: a recent tool call, and no long-pending tool call or question.
   - Any job units it started: `systemctl --user list-units 'shoal-<id>-<role>-*'`.
3. **Failure signatures:**
   - `active` with the turn `done`: the turn ended without a sleep status. The quorum should catch
     this as `turn-ended-active`; if it did not, the liveness probe is wrong.
   - `working` for hours with no tool progress: stuck mid-turn. Read what it is blocked on.

## Waiting

1. **The wait record:** `<state>/wait-<role>` (sub, holder, target, rescan) must agree with the
   ledger state event.
   - A wait with no target cannot resolve. Was the target lost (a re-declaration without one), or
     never given?
2. **The target is pending:** `next --peek` prints `WAIT TARGET RESOLVED` or `UNVERIFIABLE` when it
   is not. For `job:<name>`, check the unit (`systemctl --user show`), its rc file and its log
   progress. For GPU or host-memory work, check that it runs under the lease.
3. **A watcher will fire when it ends:**
   - For a harness waiter, verify the pid, target, timeout and completion delivery path.
     A parent chain to the session counts when the harness reports the command's completion.
   - For a headless Codex or Muse role, verify the SHOAL-managed ledger watcher via `WATCH`
     and check that it can resolve the recorded target. The same target check backs up
     harness waiters when `waittargets` is enabled. Check for an attached client holding delivery.
4. **History, before calling a monitor faulty:** compare each recent job unit's end time with
   the delivered wake (ledger watcher verdict or harness task notification), the role's next
   turn and its next ledger write.
   - A wake within seconds, followed by minutes of work, is healthy.
   - A long gap with no wake is the fault.
   - Long jobs (a runner that yields to CI, or lease queueing) are not faults.
5. **Stale blockers hidden by the wait:** a `local-ci` wait exempts the role from `parked-work`, so
   its next items' expired holds stay quiet while it chains jobs. List them and tell the role to
   re-verify them when the job ends.

## Idle

1. **Each blocker is true now:**
   - `<role>:<repo#n>`: is that item still open and in the named role's queue?
   - `upstream:<target>`: is the upstream issue or PR still open? An open PR is pending whatever its
     checks say.
   - `ask:`/`user:`: is an ask recorded in the queue, and has the maintainer answered elsewhere?
     (Read the role's harness question history.)
   - `job:`, `gh-run:`, `az-build:`, `time:`: the item's own run. Is it still running or scheduled?
     One that ended clears itself and wakes the role; the item is then free.
   - `order:<role>`: a rest on purpose. Does that role still mean to order it, and does it know (`ORDER AWAITED` in its
     `next`)? Plain mail does not end it, only a request or an offer.
   - `hold:<why>`: re-check the claim it makes. A hold that names the maintainer is an ask
     nobody raised. A hold that names a peer item is a role blocker in disguise. A hold that
     describes the item's own CI, gate or job is a run blocker in disguise (the board reads it
     blocked unless its words say so). A hold on a finished item is a finished item.
2. **Finished items:** any item in `next` that is done (by anyone) or closed must be dropped.
3. **Exhausted?** Compare the digest's rows for the role, plus your own read of its brief, against
   the board.
   - List unclaimed, unblocked items that fit the role and that it has not passed.
   - A role that only takes offers (`fill=assigned`) is legitimately idle with no offers. Offering
     it work is the maintainer's call: propose, do not offer unasked.
4. **A maintainer answer the role could not carry out** (for example "offer this to X", which only
   `user` can do): carry it out as the operator, and record it.

## Cross-cutting

- **Pages and wakes since the last review:** count them by condition. A condition that keeps
  climbing to a page while the role renews the same state is a mechanism gap, not a lane failure.
- **Orphaned waiters:** check for a missing owning session, a stale target or a lost delivery
  path. A detached SHOAL watcher can have init as its parent. List confirmed orphans with
  their start times and remove them only with the operator's approval.
- **Instruction drift:** a versioned instruction edit left uncommitted makes the sync hook fail
  every other lane's commit. Run the sync `status` across all harnesses.
- **Instrument availability:** a harness CLI that fails (for example during a self-update) blinds
  the liveness probe for that tick. Note it; do not read silence as health.
