# Asks, and user-offline mode

## Raising an ask

**The session that needs the decision asks first-person**, with options that include a decline
or hold. Record the ask before surfacing it through the available question tool or the role
Asks view. A grant relayed by another session is unverifiable from where you sit.

1. **Run `next` first.** If it says USER OFFLINE, do not raise the question: record it with `shoal
   queue --ask "<question>"` and continue with unblocked work. It is raised when the maintainer
   returns.
2. **Record the ask and a `user-auth` (or `user-design`) wait before prompting.** Keep a running
   job or CI wait when the decision only affects later work. A blocking prompt holds the turn,
   and a tool that submits the question asynchronously leaves the decision pending until a reply
   arrives.
3. **Build the question sets with `shoal asks --shoal <id> --slug <you> --question-json`.** It
   labels every PR from live data (title, state, head, checks), so a question can never describe a
   different PR from the one being merged. Use the question tool exposed to the current turn that
   can reach the maintainer. Claude Code uses `AskUserQuestion`. In Codex, use the client question
   tool when callable and supported for this decision. Split each set to the tool's per-call limit.
   With no suitable tool or client, follow the headless path below.
4. **Every merge ask offers grant, defer, delegate and deny,** and names the stacked or parallel
   work you will do meanwhile. Never leave a bare merge-or-nothing choice.
5. **After the answers,** remove each answered ask with `queue --answered <n>` (or its id, which does
   not shift as you remove others), in the same `queue` write that records what you do next
   (`queue --answered <id> --wait remote-ci ...`, or with `--active`): one event. A write between
   the answer and the removal can show the maintainer the answered ask again, as a need. Run that
   `queue` unpiped, never through grep or head: an `ERROR` (an ask number out of range) is the only
   sign that it wrote nothing. An ask whose answer was a condition stays recorded until the
   condition holds.
6. **An ask the maintainer holds to a later time** ("hold until tonight", "ask me again tomorrow")
   is neither answered nor open: record it with `queue --hold-ask <n> --hold-until <ISO UTC time>`
   (at most 14 days out; pick a concrete time for "tonight" and say it in your reply). It leaves
   Needs you until then, an item blocked on it stays blocked, and at that time it is open again and
   you are woken to raise it. Do not leave a held ask open (it reads as a need all day) or drop it
   (nothing brings it back). Asking it again with `--ask` opens it early.
7. **An ask the maintainer defers with no time** ("I'll review drafts 2 and 3 and tell you",
   "later") is `queue --hold-ask <n> --hold-until maintainer`; a new question is recorded and held in
   one write (`queue --ask "<q>" --hold-ask "<q>" --hold-until maintainer`), and a time they give
   later is `--hold-ask h<k> --hold-until <ISO>`. Never leave it as an open ask you do not raise:
   that shows the maintainer Needs you with nothing on screen, and health wakes you to re-ask what
   they said they would come back to. It is never raised again by itself; `next` lists it as
   `[h<k> <id>] ... (held (deferred by the maintainer))`.
8. **When the maintainer comes back to a held ask:** an answer that names it (`next` says
   `your HELD ask h<k>`) is acted on and removed with `queue --answered <id>`; if they ask for it
   ("what did you need from me?"), open it with `queue --reopen-ask h<k>` and raise it with the
   available question path as in steps 2 to 5.

## Answers from the Asks dialog

The maintainer can answer your recorded asks from the viewer's Asks dialog instead of your
question, in any harness:

1. **The answer arrives as mail with a wake,** one line per ask:
   `re ask <n> [<id>] "<opening words>": <choice>. <detail>`. The id is a short hash of the ask's
   text and the quote is its opening words, as they were when the maintainer answered.
2. **Match on the id and the words, never on the number.** You may have reordered, replaced or
   re-raised your asks since. Under the message, `next` says which of your current asks each line
   answers (act on that one, then `queue --answered <its id>`). It may also say a line names
   an ask you no longer have: do not apply that answer to another ask. Tell the maintainer
   (`msg --to user`), and raise the ask again if it still applies. A line that opens like one of your
   asks whose text has changed (a new head SHA, say) is not a grant for the new text: confirm first.
3. **An Asks answer can close a Claude Code question.** If a Claude Code prompt is still open when
   a dialog answer arrives, SHOAL stops that turn and resumes you with the answer. Your wake then starts with
   YOUR OPEN QUESTION WAS CLOSED. Take the answer from `next`, and raise again only what it leaves
   open. If a client is attached to your session, the answer waits for the person there instead.

## Headless turns (Codex, Muse)

SHOAL's unattended `codex exec` and `muse exec` wakes have no attached client to answer a prompt.
Use the same route in any turn without a suitable question tool and client.

1. **Record the ask** with `shoal queue --ask "<question>"`: your role, the item, and for a merge the
   PR and its head SHA. Write the question, not the options: the viewer's Asks view shows every
   recorded ask with its answer set (grant, defer, delegate review and deny for a merge; grant,
   defer and deny otherwise), the same set `shoal asks` builds for the question tool. In the final
   response, give the full pending question, scope, choices and ask ID if known, and point the
   maintainer to that role's **Asks** view.
2. **Keep it recorded.** A still-valid ask from an earlier session of your role stays as it is:
   grants never transfer, but the ask is yours to keep, so do not clear it only to record it again.
3. **The answer arrives as mail**, `re ask <n> [<id>] "<opening words>": <choice>. <detail>`, read
   in `next` at your boundary (the maintainer's answer wakes you). Act on the ask `next` maps it to,
   then `queue --answered <its id>` (see "Answers from the Asks dialog" above).

## Dropping an ask

An ask that no longer applies is dropped with `queue --drop-ask <n> --drop-reason <why>`, after
checking the item itself (the PR, not a build id you remember). An unanswered drop is recorded, and
`next` lists it under DROPPED ASKS until you disclose it to the maintainer in your next question set.
`--asks-clear` also requires a reason.

## User-offline mode

The maintainer runs `shoal offline on` before stepping away and `shoal offline off` on return.

**While offline:**
- `next` and every wake carry the USER OFFLINE banner.
- Do not wait on the maintainer and raise no prompted question.
- Record each blocking ask with `queue --ask`, stack PRs where work depends on an unmerged one,
  and take the next unblocked item.
- An operator seat may act for the maintainer while they are away (the banner names it:
  `Operator seat(s) acting for them: ext:<label>`). A report or reply meant for that seat goes
  `shoal msg --to ext:<label> --by <you>`, plain mail, which its mail watch reads. Never send it
  `--to user`: only the maintainer reads that, and the seat never sees it.

**On return** (and whenever `next` prints ASKS TO RAISE). A role holding asks, or waiting on the
maintainer, is woken for this; every other role gets the return as mail, no wake, and at its next
boundary re-verifies what it deferred while they were away (recording any question as an ask).
1. Re-verify every recorded ask against current state. The LIKELY-STALE hints in `next` (merged
   or closed PRs, finished items) are a start, not a verdict.
2. Drop the ones that no longer apply, with a reason.
3. Surface the rest through the available question tool or the role Asks view as above.

## A question while your job runs

When a job unit or CI build of yours is running, that wait stays your status
(`queue --wait local-ci --target job:<name>` or `remote-ci`) and your question goes beside it
(`queue --ask "<question>"`). Do not switch to a `user-*` wait: the work is not blocked on the
maintainer, only your next decision is. Health and the viewer then read you as waiting on your job,
with an ask open.

