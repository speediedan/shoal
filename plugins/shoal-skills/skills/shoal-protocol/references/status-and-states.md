# Status blocks and row states

## Row states

- **active:** executing toward the named item right now, subagents included (`queue --active <item>` before you send them). End a
  turn with subagents in flight only if your harness reports back when they finish.
- **waiting (<reason>):** not working, for a named reason: `local CI`, `remote CI`, `shared resources: <lease>`, `blocked on
  <role>: <what>`, `user feedback`, `user auth`.
- **idle:** alive, unblocked, nothing workable.
- **offline:** the session has ended. Its row says what is unfinished: branch, worktree, base commit, and what is committed,
  unpushed and remaining.

The `queue` write that carries a change is your heartbeat and your wait proof. A harness's own busy or idle word describes the
process, not the queue.

## The status block

It describes the status you sleep in; what you did this turn goes in your prose. The template is in the skill.

- Three rows: a missing one hides gate status or where the work is.
- Every item is a link with a verb, `:fix` or `:review`. `next` shows the group's `next_max` items, or `(queue empty: deliberate)`.
- The Worktrees row names every tree you read or write, your active one first, and who shares it. A tree leaves the row once its
  branch is merged and `git worktree prune` confirmed the removal.
- **Leave the directory your own session started in where it is.** Your harness resumes the session only from there, so without
  it wakes fail. To replace that worktree, make the new one beside it and work there by absolute path until your next restart.
