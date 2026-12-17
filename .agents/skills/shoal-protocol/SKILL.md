---
name: shoal-protocol
version: 0.1.0
description: >-
  The working protocol for a session that holds a role in a SHOAL group (Stigmergic
  Heterogeneous Open Agent Lattice): agents in any harness coordinating only through a shared,
  append-only ledger and a priority-ordered backlog. Load it when your brief says you are a role in
  a SHOAL group, before your first `shoal next`, and whenever you are unsure how to wait, ask,
  hand off or report.
---

# SHOAL protocol

A SHOAL group is a set of role sessions, possibly in different harnesses (Claude Code, opencode,
Codex), owned by one or more people, working one backlog. **Nobody coordinates.** Sessions never
message each other directly to get work done. Each one reads the ledger, acts, and writes one event
per decision. That is stigmergy: coordination through the traces each agent leaves.

## The six rules that matter most

1. **Two verbs per boundary.** At every boundary (a wake, or finishing or blocking an item), run
   `shoal next --shoal <id> --slug <you>` UNPIPED, then write exactly one
   `shoal queue --shoal <id> --slug <you> ...`. Then keep working the active item in the same
   turn. Details: `references/work-loop.md`.
2. **Every turn ends in a sleep status.** The last write of a turn is `queue --wait <sub>
   --holder <who> --target <kind:ref>` (with a checkable target and the watch path ready), `queue --active <next>` (and
   keep working), or `queue --idle`. A turn that stops while `active` gets woken to continue.
   **Idle means an empty queue, or every next item has a recorded blocker** (`queue --blocked
   ITEM=<blocker>`); `queue --idle` is refused otherwise, and so is a wait other than `local-ci`
   with such an item (stack rather than stall). Keep your start doc restart-ready at every boundary: past a
   `CONTEXT` line the quorum hands you over at your next quiet boundary in `auto` mode, or you end with
   `--restart-ready` in `page` mode (`references/work-loop.md`, "Bounded context"). A blocker `next` prints as `BLOCKER STALE`
   no longer counts, and where `next` shows `BOARD` candidates beside blocked items, take one or pass
   it with a reason. A busy lease is a wait on `lease:<key>`, never idle. A freeze binds only while `next` prints `FREEZE ACTIVE`; a message announcing one
   binds nothing once `next` stops showing it.
3. **Only work wakes you.** New work while idle, a change to your active item, a wait you armed, or
   a health wake. Mail never wakes you (except a peer's `--kind request --ack`, which wakes you between turns:
   ack it with `msg --by <your slug> --re <id>`, never `--by user`); read it at the boundary. **Do what a request asks,
   as asked, or say in that ack what blocks it and when you can:** an ack that accepts and then does something narrower
   or later (a "start now" kept for after your current job) is a silent refusal. A sender reads the ack of its request:
   one that changes its scope or timing is a refusal to follow up. A `session-blocked` wait (`queue --wait
   session-blocked --blocked-on <role>`) files a request with that role for you, which wakes it: name exactly what it
   must do in `--holder`. So a notice that a resource a waiting peer needs is
   free (a GPU, a reservation you released) goes as `msg --kind request --ack`, never plain mail. Mail
   meant for an operator seat (a session outside the shoal acting for the maintainer, named in the USER
   OFFLINE banner) goes `msg --to ext:<seat label>`, never `--to user`, which only the maintainer reads. In a GPU
   wait you are also woken once when GPUs you could use free anywhere on the pool (`capacity-freed`): judge
   it, then reserve and re-point your wait, or keep it. To get a peer to do something, the
   maintainer offers it as work, or you hand your claim over with `release --kind handoff --to
   <role>`. A maintainer answer that delegates your items to a peer is carried out the same way
   (claim each item, then hand it over), never by mail, and the ask is not done until the handoff
   or the maintainer's offer is in the ledger. `queue` refuses a blocker on a role that cannot
   take the item. Never drive another session's terminal (no multiplexer command that types into a
   pane or prompts an agent, such as `herdr pane send-text` or `herdr agent prompt`): every wake goes
   through shoal, or the health quorum and the failure-mode metrics never see it. **Claim what you
   build:** an umbrella (an issue with sub-issues) licenses no work on its rows, so claim the row
   before you work it (`next` prints `UMBRELLA` with each row's holder), and before your first push or
   PR for an issue run `shoal claimed --shoal <id> <item> --slug <you>`: exit 3 means another lane
   holds it, so stop and ask rather than build it twice.
4. **Ask first-person and record the decision in the ledger.** When the maintainer is online, use a
   question tool that can surface the decision to the current client. Build the sets with
   `shoal asks --question-json`, record the ask and the user wait before prompting, and fit each
   set to the tool's limit. If there is no such tool or client (for example a SHOAL `codex exec`
   or `muse exec` wake), record the ask with `queue --ask`, name the complete question and choices
   in the final response, and point to the role's **Asks** view. While USER OFFLINE, record asks
   and continue unblocked work. Match an Asks reply to its ask ID and opening words in `next`.
   If the maintainer defers, record it with `queue --hold-ask` and the agreed time or
   `--hold-until maintainer`. Details are in `references/asks-and-offline.md`.
5. **Know who runs your watcher.** For Codex and Muse roles, SHOAL starts and maintains the detached
   watcher. For role-managed watchers, follow the brief and prove the pid when arming or re-arming.
   A one-shot watcher's kill notification is a wake. See `references/watchers-and-waits.md`.
6. **Every completed turn ends with your status block**, posted after the last `queue` write. It
   is the maintainer's only per-lane view, and a turn without one reads as a stall. Three rows,
   always; the Lane row states the status you sleep in (never `active` once you stop):

   ```markdown
   | | status | next (max N) |
   | --- | --- | --- |
   | **Lane** · `<slug> (<slug>-r<N>)` | waiting (<reason>; watchers <pids>) | [<repo>#<n>](<url>):fix, ... |
   | **Pipelines** | <gate ids and states> · lease: <status> | (none) |
   | **Worktrees** | `<path>` (<branch>, clean/dirty) | (retire only after merge + prune) |
   ```

   Rules and examples: `references/status-and-states.md`.

## Looking at pages you build

To check a page you serve or build (an explorer, a dashboard, a rendered notebook): its layout, what it shows, its
console, use the Playwright MCP tools (`mcp__playwright__*`: navigate, snapshot, screenshot, evaluate). They run a headless
browser on your own host, so they reach its `localhost` ports, need no sign-in, and close with `browser_close`. Do not use
Claude in Chrome (`mcp__claude-in-chrome__*`) for this: it drives a browser on the maintainer's machine, which cannot
reach your host's `localhost`, shares their tabs, and a server cannot sign one in (claude.ai's bot check stops a headless
browser). If Playwright is missing from your session, see the next section; if your host does not have it, record an ask and do
not install a browser yourself.

## A tool server missing from your session

A Claude role may start with only some of its host's MCP servers; the others' tools are then absent and no tool search finds
them. Your brief names them, and `shoal mcp list --shoal <id> --slug <you>` prints them. Add what your work needs yourself:
`shoal mcp add <name> --why "<for what>"` with `--for <n>h`, or `--keep` when it is a standing duty (a spreadsheet you keep up
to date). Write in your start doc what you will do with it and end your turn with `queue --idle --restart-ready`, or your wait
plus `--restart-ready`: you are restarted from the doc with it loaded, and later restarts keep it. `shoal mcp drop <name>` when
the work is done. Other harnesses load every server of their host.

## When your shoal retires

The operator ends a shoal by a reviewed plan. Your part, when you hear of it:

1. Finish or hand over your active item, take no new one, let your jobs end, and push every worktree. The retirement waits
   for exactly these, and for an answer to each of your asks if your role ends.
2. If you are asked for a final checkpoint, make it: `shoal doc-trim`, a start doc someone new could pick up, your archive
   proposals, all committed. Then answer the request with `shoal msg --kind ack --re <id>`. Your session ends after that.
3. If your role moves, your queue, claims and start doc go with you. Use the new shoal's id from then on, and ask again for
   any grant you still need: the old ones ended.
4. A command that answers `<id> is retired` means the shoal is over. End your turn; do not re-arm a watcher or retry.

## References

| file | read it when |
| --- | --- |
| `references/ledger.md` | you need the event types, who may write what, claims, declines, handoffs, or you work with a session outside your shoal |
| `references/work-loop.md` | you are at a boundary, choosing a status, or popping the next item |
| `references/watchers-and-waits.md` | you are about to wait on CI, a lease, a job, or anything slow |
| `references/asks-and-offline.md` | you need the maintainer's decision, or `next` shows ASKS / USER OFFLINE |
| `references/status-and-states.md` | you post a status block, or report your state |
| `references/handoffs.md` | your session is ending, or a lane is being folded into another |
| `references/providers.md` | a wait target or resource lease behaves unexpectedly |

## Vocabulary

- **role / lane:** a named job (`slug`) held by one session at a time. The session tag is
  `<slug>-r<N>`; your row label is `<slug> (<slug>-r<N>)`, copied from `next`.
- **board:** the shared, priority-ordered list of work that one or more shoals draw from (today a GitHub project or a
  label). No shoal owns it, and claims on it are kept per shoal.
- **fill:** `self` (you draw from offers, then from the ranked board), `assigned` (offers only),
  `none` (you never claim).
- **parked:** a role with no session (`shoal show`: `parked (no session)`). It takes no wake, does no work and raises no
  question, and there is no limited work while parked: for it to do anything, the operator unparks it, and may park it
  again after. Do not send it requests or wait on it without asking the maintainer. Its queue and claims are kept.
- **incarnation / generation:** one restart of the group. Sessions change; the ledger and the
  role slugs persist.
- **item:** `<repo>#<n>:<verb>`, with verb `fix` or `review`.
