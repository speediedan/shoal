# Asks, and user-offline mode

Guidance and command forms for rule 6. `next` prints what to do with your asks: ASKS TO RAISE, ASKS HELD, DROPPED ASKS, USER OFFLINE.

## Raising an ask

1. Run `next`. If it says USER OFFLINE, record the ask with `shoal queue --ask "<question>"` and go on; it is raised on the
   maintainer's return.
2. Record the ask before the prompt, since a prompt holds your turn: with a `user-auth` or `user-design` wait when nothing else of
   yours runs, or beside the job or CI wait you already have.
3. `shoal asks --shoal <id> --slug <you> --question-json` builds the question sets from live PR data (title, state, head, checks),
   so a question cannot describe the wrong PR. Raise every set with your harness's question tool (Claude Code: `AskUserQuestion`),
   split to its limit per call.
4. A merge ask offers grant, defer, delegate and deny, and says what you will do meanwhile: nothing checks that last part.
5. After the answers, `queue --answered <n or id>` in the same write that records what you do next. An id does not shift as you
   remove others. An ask answered with a condition stays recorded until the condition holds.

**In a turn that cannot prompt** (an unattended `codex exec` or `muse exec`): record the question, not the options: your role, the
item, and for a merge the PR and its head SHA. The viewer's **Asks** view shows it with its answer set. Give the full question
and choices in your final response and point to that view. A still-valid ask from an earlier session of your role stays as it is.

## Answers from the Asks dialog

They arrive as mail with a wake, one line per ask: `re ask <n> [<id>] "<opening words>": <choice>. <detail>`. Under it `next` says
which of your current asks each line answers: act on that one, then `queue --answered <id>`. A line may name an ask you no longer
have, or one whose text has changed since (a new head SHA): that is not a grant for the new text. If the question still stands, ask again.

An answer can also close an open Claude Code prompt; your wake then starts with YOUR OPEN QUESTION WAS CLOSED. Take the answer
from `next`, and raise again only what it leaves open.

## An ask the maintainer puts off

| they say | record |
| --- | --- |
| "ask me again tonight" | `queue --hold-ask <n> --hold-until <ISO UTC>` (at most 14 days): out of Needs you until then, when you are woken to raise it |
| "I'll look and tell you" | `queue --hold-ask <n> --hold-until maintainer`: never raised again by itself. A new question can be recorded and held in one write (`--ask "<q>" --hold-ask "<q>" --hold-until maintainer`) |
| they come back to it | an answer that names it: `queue --answered <id>`. "What did you need?": `queue --reopen-ask h<k>`, then raise it |

Left open, a put-off ask reads as a need all day; dropped, nothing brings it back. One that no longer applies goes with
`queue --drop-ask <n> --drop-reason <why>`, after a look at the item itself; `next` lists it until you disclose it in your next set.

## User-offline mode

The maintainer runs `shoal offline on` before stepping away and `shoal offline off` on return. While it is on, stack PRs where
work depends on an unmerged one, and take the next unblocked item. An operator seat may act for them (the banner names it): what
is meant for it goes `shoal msg --to ext:<label> --by <you>`, since only the maintainer reads `--to user`.

**`USER OFFLINE, AUTONOMOUS`** (`offline on --autonomous`) is the same mode with authority handed over. Decide now what your
STANDING GRANTS cover, and log it for the maintainer's return. For what they do not cover, ask a holder the banner names, with
the item and your recommendation (a role: `msg --kind request --ack --wake`; an `ext:` seat takes plain mail, `msg --ack`, and
reads it by its own watch); its answer counts as the maintainer's within its grant's scope. Record as an
ask only what nobody's grant covers. A word from the maintainer does not end the mode, and a grant marked `while autonomous`
ends with it: do not act on one from memory after `next` stops listing it.

On return, a role that holds asks or waits on the maintainer is woken to raise them; every other role reads of it in its mail and
looks again at what it deferred. The LIKELY-STALE hints in `next` are a start, not a verdict.
