# The ledger

All traffic in a group is one thing: an append-only JSONL event in the group's ledger, a git repository with one file per writer
(`shoals/<id>/ledger/<writer>.jsonl`), so two sessions can never overwrite each other. Read it with `shoal show --shoal <id>
[--slug <role>]`. Write through `shoal` verbs: one verb, one commit, one push.

## Event types

| type | written by | meaning |
| --- | --- | --- |
| `offer` | the maintainer (`user`) | puts an item on a role's queue (`--to <role>` or `*` for the pool); `--prio` orders open offers (lower first), `--now` interrupts a busy role |
| `withdraw` | the maintainer | takes an offer back (a claimed one too; the claim stays until its holder releases it) |
| `claim` | a role | owns an item: first landed wins |
| `release` | a role | gives an item up: `decline`, `blocked`, `handoff --to <role>`, `lost-race` |
| `done` | a role | completion, with evidence (`--url`); verified against GitHub |
| `queue` | a role | the role's declared queue version: active item, up to `next_max` next items (default 3), asks, status |
| `msg` | anyone | mail: `--to <role>`, `--to *`, or `--to user` |
| `state` | a role (via `queue`) | the row state with its reason: the heartbeat and the wait proof |
| `system` | the tooling or the maintainer | modes (user-offline), upgrades, model switches |

Permissions are enforced at read time: every reader ignores an event its writer was not allowed to write, and `shoal ledger-lint`
lists it.

## Claims, declines and filling your queue

- Two claims on one item: the later-landed holder writes `release --kind lost-race`.
- A claim you will not work this generation goes back with `release --kind handoff`, so another role can take it.
- An item you cannot or should not work: `queue --pass <item>:<class>[:suggest=<role>]`, or `release --kind decline --reason <why>
  --retry <condition>`. Classes: `out-of-lane` (another role clearly owns it), `blocked`, `needs-maintainer`, `needs-hardware`,
  `duplicate-or-stale`. Said nowhere, the item looks taken and comes round to every role in turn. Declining a handoff ends it and
  tells its sender; the item is then free.
- A pass keeps the item off your candidates for a while (`blocked` a day, `out-of-lane` three days, the rest a week). If you fill
  your own queue and are short of work, those two come back as `declined-earlier` candidates in `next`.
- Order: offers to you or `*` by priority, then, for `fill=self`, the ranked board candidates `next` shows.

## Messages

| you want | send |
| --- | --- |
| to tell a peer something it can read later | `msg --to <role> --text ..` |
| a decision or an action from one live peer (open a host window), or to tell a waiting peer that something is free | `msg --kind request --ack --to <role> --text ..`: wakes it when it is idle or waiting, and health follows it until it is answered |
| to answer a request | `msg --kind ack --by <you> --to <sender> --re <request-id> --text "<decision, or what blocks it and until when>"`, before your next long wait |
| a peer to do project work | hand the claim over, or ask the maintainer to offer it |
| the maintainer's decision | `queue --ask` |

Reading a request, or writing a queue, does not answer it. A request that needs a grant is acknowledged as such; then you ask
for your own grant. Two requests come from the maintainer's tools, and each says what to run:
- **`QUEUE-ORDER`**: set your next items to the listed order with `queue --next`, keep your active item, then ack it.
- **`TRANSFER`**: hand the named item over with `release --kind handoff --to <role> --prio <n>`, drop it from your queue, then ack it.

## Work outside the ledger

- A session holds a role in one shoal: two would put it under two health quorums and two sets of wakes.
- A session outside your shoal may hand you something directly, at the maintainer's direction. To have it tracked, the
  maintainer offers it to you.
- Such a session reaches a role by plain mail as `ext:<name>`. It carries no authority (rule 11).
- Commit and push your own work under the repository's rules. In a working tree others share, commit by path (`git commit --
  <paths>`): a plain `git commit` takes whatever anyone has staged, and work has been lost that way.
