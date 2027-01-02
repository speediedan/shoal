# SHOAL operator cheat-sheet

Commands for the person operating a SHOAL group. Placeholders: `<id>` is the group id, `<role>` a role
slug, `<repo>#<n>:<verb>` an item (verb `fix` or `review`), `<...>` text is yours to write. Every
write verb takes `--dry-run`. `--by` defaults to `user` (you).

## Setup (once per shell)

```bash
export S=<id> SPEC=<path to the group's spec>
```

## Look (read-only)

- The whole group, one row per role (status, active and next items, flags):

    ```bash
    shoal show --shoal $S
    ```

- One role in depth, or its boundary view exactly as the role sees it (`--peek` leaves its mail
  unread; run it on the role's own host, where its mail cursor and watcher are):

    ```bash
    shoal show --shoal $S --slug <role>
    shoal next --shoal $S --slug <role> --peek
    ```

- Health: host and group checks, what the health quorum would do now, and ledger permissions:

    ```bash
    shoal doctor --spec $SPEC
    shoal health --spec $SPEC --instance a --dry-run
    shoal ledger-lint --shoal $S
    shoal ledger-history --shoal $S --from <commit>   # lines taken out, a rewritten branch, settings pushed from elsewhere
    ```

- The board as a role sees it (ranked candidates, the semantic ranking, the switch bar):

    ```bash
    shoal digest --shoal $S --slug <role>
    shoal digest --shoal $S --slug <role> --semantic
    shoal digest --shoal $S --compare
    ```

- Accounts and quota balance: each account's sign-in, units and headroom, where a new session would go,
  and each account's roles against its share (architecture doc, "Balance (spend down)"). An account is
  spent down: its roles stay until a window has `[accounts] reserve_pct` (2) percent left, then move
  at a quiet boundary; the account whose quota would expire unused soonest is preferred. Shares are of
  each role's spend (cost-equivalent per day over `spend_window_h`, 24), not of role counts, and a role
  moves for share only when its account is over by `share_margin_pct` (10) percent of the pool's spend
  for `share_hold_min` (30) minutes and the move cuts that much, onto an account with at least
  `share_min_room_pct` (10) percent of its week left above the reserve; then it stays `quota_cooldown_min`
  (360) minutes. A context restart (`rebalance`) uses the same pick. A role with a model set
  (`[accounts.models]`) also falls back to its next provider when its own will not last until its next
  reset; the `fallback` lines give that outlook (architecture doc, "Quota fallback"):

    ```bash
    shoal accounts [--check] [--json]
    ```

- A Claude login has a hard end about 28 days after it (`sign-in limit <time> (<days> d)` in `shoal accounts`;
  `SIGN IN AGAIN SOON` within 3 days). The keepalive cannot extend it. You are paged at 3 days and at 1 day with the
  command. Renew it on the account's host (over ssh is fine; `claude` names the default account):

    ```bash
    shoal accounts login --account <name>            # prints the sign-in link and mails it to you; --dry-run first
    shoal accounts login --account <name> --code -   # then paste the code the page shows (stdin only, never as an argument)
    ```

  The login runs detached and is watched for 30 minutes (`--timeout-min`); the new limit, or that it was not completed,
  is mailed to you. Until it completes the old sign-in stays as it was. One runs per account at a time. The link works
  only while its login is watched: run the first command again for a fresh one. With `[accounts] login_at_page = true`
  in the host config the page itself starts the login, once per limit, and carries the link. By hand it is
  `CLAUDE_CONFIG_DIR=<dir> claude auth login` on that host; a provider other than Claude is by hand only. Past it the account is signed out: roles move to
  another account of the provider, and a role with none left is not relaunched (`restart held: ...`, paged once)
  until you sign in.

## Operator UI (Herdr; details in [`ui.md`](ui.md))

- Everything above as one read-only document for every shoal on the host, or one line:

    ```bash
    shoal ui status [--shoal $S] [--conditions] [--json]
    shoal ui line
    shoal ui usage [--refresh] [--json]   # the account meters
    shoal ui usage --worth            # what one point of a Claude week is worth in tokens: now, and each recorded week
    ```

- Watch or answer one role in its own harness client (never a resume, never a wake; detach to
  leave it running), or any standalone session:

    ```bash
    shoal view $S <role>
    shoal view --harness claude|opencode --session <id>
    ```

- The Herdr workspace (once on the lane host; any terminal then opens the view with `shoal ui launch`, which asks
  which host serves it, or `herdr --remote <host> --session shoal --remote-keybindings server` by hand):

    ```bash
    shoal ui herdr-get                # the pinned Herdr release, checksum-verified (every host)
    shoal ui herdr-install            # config block, plugin link, herdr + feeder units, layouts
    shoal ui launch                   # open the view from a terminal: local, or a routed host
    shoal ui doctor                   # restore off, no integrations, schema, units
    shoal ui open                     # re-apply layouts after adding a role (fills gaps only)
    ```

## Give work and steer roles

- Offer an item. The simplest form, then with a note, then every optional flag (`--base` records
  the commit you judged against, and `--prio` orders open offers, lower first, default 50):

    ```bash
    shoal offer --shoal $S --to <role> --item <repo>#<n>:<verb>
    shoal offer --shoal $S --to <role> --item <repo>#<n>:<verb> --note "<context the role needs>"
    shoal offer --shoal $S --to <role> --item <repo>#<n>:<verb> --base <repo>@<sha> --prio 10 --note "<context>"
    ```

- Interrupt a busy role with work that cannot wait (use sparingly), or take an offer back:

    ```bash
    shoal offer --shoal $S --to <role> --item <repo>#<n>:<verb> --now --note "<why it cannot wait>"
    shoal withdraw --shoal $S --to <role> --item <repo>#<n> --reason "<why>"
    ```

- Message a role. Mail never wakes it; `--wake` does. Every wake is a turn, and a cold turn re-reads the
  role's whole context, so prefer mail and batch what you send (architecture doc §7, "When roles wake"):

    ```bash
    shoal msg --shoal $S --to <role> --text "FYI: <note>"
    shoal msg --shoal $S --to <role> --wake --text "<question>? Answer first-person."
    shoal msg --shoal $S --to <role> --text-file <path>   # no shell reads the text; over 6,000 bytes or 50 lines: --long
    ```

  Between roles, `--wake` is not honoured: a peer's `--kind request --ack` is what wakes a role that is idle or
  waiting (between turns). A notice that a resource a waiting peer needs is free (a GPU, a released reservation)
  goes that way; as plain `info` mail it is read only at the peer's next boundary (measured 2026-12-02: a role
  slept about 4 h beside a free GPU a peer had mailed it about). `msg` prints a one-line hint when plain mail
  goes to a role in a research wait, and a note when a message names an item its target cannot take from it: a
  message never hands an item over. A role in a GPU wait is also woken by health itself when GPUs free on a pool
  host (`capacity-freed`, below).

- A role's recorded asks as the question sets it will raise (live PR labels):

    ```bash
    shoal asks --shoal $S --slug <role>
    ```

- Deferring an answer ("I'll review it and tell you", "ask me tonight"): the role holds that ask with `queue --hold-ask
  <n> --hold-until <ISO time | maintainer>`. A held ask is out of Needs you and is not raised again (one held until a
  time is raised at that time). `shoal show --shoal $S --slug <role>` and the role's card list it as `held (deferred by
  the maintainer)` with its text; answer it when ready with `shoal msg --to <role>` naming it, or ask the role to raise
  it. `offline off` reminds you of each one deferred over 24 h ago.

- Clearing a "needs you" you have seen: `shoal dismiss --shoal $S --role R` (right-click in the app's agents list). It comes back when
  something new is raised; `--undo` brings it back now. The role keeps running, and health is unchanged. To stop a role, `shoal park`.
- Going away and coming back. Roles record their asks while you are offline; on return each one holding asks
  (or waiting on you) is woken, drops the stale asks and raises the rest as question sets. The others get the
  return as mail, no wake, and re-verify at their next boundary:

    ```bash
    shoal offline on --shoal $S --until "<when>" --note "<why>"
    shoal offline off --shoal $S
    shoal offline on --all          # every live shoal in this host's Herdr view at once
    shoal offline off --all         # or --shoal <id>,<id>
    shoal offline status --all      # the mode, and how the wakes of your last return went
    ```

- Away, but the shoal should decide without you: **autonomous**, a level of the same mode. Sign what it may decide once;
  the grant rests whenever the mode is off, so it serves every absence:

    ```bash
    shoal grant --shoal $S --role <role> --while autonomous --scope "<what it may decide>"
    shoal grant --shoal $S --role ext:<seat label> --kind proxy --while autonomous --scope "<...>"  # decides for you; the banner names it
    shoal offline on --all --autonomous   # from offline too: nobody is woken, back time and note stay
    shoal offline on --all                # back to plain offline: those grants rest, asks are kept for you
    shoal offline off --all               # you are back: ends either level
    ```

  You may write and answer while it is on; only `offline off` ends it. The mode is signed with your grant key: run it
  where the key is, or it is set unsigned and those grants rest (the command says so).

  `--all` takes the otherwise-default arguments; standing defaults live in the viewer config
  (`~/.config/shoal/ui.json`, key `offline_defaults`: `{"until": ..., "note": ...}`) and
  `--until`/`--note` on the command line override them. Hidden and retired shoals are left out.
  `offline off` takes a few seconds. It records every shoal first (`recorded: you are online`), names each parked role
  still holding asks with the `unpark` line that brings it back to raise them, and lists every ask; an ask whose GitHub
  state did not come back within 5 s is listed without a stale hint, marked `(not checked: GitHub was slow)`. The wakes
  go on in the background: each role gets yours within seconds (a few sessions are resumed at a time on each host), and
  its questions follow when its turn has checked its asks, usually half a minute to two minutes later. `shoal offline
  status` says how each role was woken (`woke <role>: <channel>`; a role on another host is woken by that host, over its
  route, and its line reads `on <host> (<roles>): ...`). A wake that failed is also mailed to you, and the role's own
  quorum wakes it within minutes. `--wait` keeps the wakes in the command, for a script that needs them done when it
  returns; the exit code says whether every shoal was recorded, with or without it.
  From the app (Actions, Offline), the change is followed in the dialog: close it if you like, and open Offline again
  on the same shoal or scope to read the result and the asks.

  An operator seat (a saved standalone seat acting for you while you are away) is told of your return only if
  `offline off` can find it. Register it when you leave, or once in the host config:

    ```bash
    shoal offline on --shoal $S --until "<when>" --proxy <seat label>              # a seat on this host
    shoal offline on --all --proxy <seat label> --proxy <other label>@<host>       # repeatable; any host
    # host.toml, used when `on` has no --proxy:  [offline] operator_seats = ["<seat label>"]
    # the same seats get health pages first, online too; the maintainer gets what a seat leaves open for 60 min
    # (spec: features.health.operator_page_min, 0 = every page to the maintainer). To leave one on purpose, answer it:
    shoal msg --shoal <id> --by ext:<seat label> --to <role> --re <page id> --text "<why>"
    ```

  The seats are recorded in the ledger, so `offline off` from any host (the laptop app included) tells each one once,
  a seat on another host through that host's route, with one message naming every shoal (`--all`). Each seat's outcome
  is in `shoal offline status` (`seat <label>: ...`); one that cannot be told never fails the toggle. A seat that wrote as
  `ext:<label>` while you were away is found and told even when unregistered. `next` names the seats in its offline
  banner, and roles send mail meant for a seat `--to ext:<label>`.

  A view left open at a role's open question holds every answer to it: its watcher closes the question with your
  answer only while no client is attached (the person there may be typing). `offline on` lists each such role on
  each host ("QUESTION HELD: <role> is at an open question with a client attached (pid N, claude attach <job>, on
  <host>) ...") and detaches nothing. While you are offline, a hold past `features.health.question_attached_min` (10
  min) is a health finding (`question-attached`: "held: client attached (pid N on <host>) with an open question; user
  offline"), mailed once a hold to each seat `offline on --proxy` recorded (`ext:<label>`; a seat on the role's host
  is woken with it too). The remedy ends that one client on the role's host (here, or over its route), never the
  session, its watcher or a `shoal view` on another host; the watcher then delivers at its next tick:

    ```bash
    shoal detach --shoal $S --slug <role> --dry-run   # which client it would end
    shoal detach --shoal $S --slug <role>
    ```

- A `wakes-deferred` page ("<role>: its watcher has held N event(s) for M min, undelivered: its session has background
  work in flight. Claude lists ...") means the role hears nothing until that work ends: your `msg --wake` waits too. It
  comes once an episode, past `features.health.deferred_work_min` (60 min), to you, or while you are offline to each seat
  `offline on --proxy` recorded. Judge the tasks it names: leave real work (a suite, a build) to finish; attach and stop
  (`/tasks`) a hung shell or a monitor nobody needs, and the watcher delivers at its next tick. Shoal never stops live work
  for a wake. The watcher's log has the same hold as `HELD, not delivered` and, hourly, `STILL HELD`:

    ```bash
    grep -E "HELD|hold ended|delivered via" /tmp/$S/ledger-watch-<role>.log | tail   # on the role's host
    ```

- Hand a claimed item from one role to another. The holding role runs this itself:

    ```bash
    shoal release --shoal $S --slug <holding-role> --item <repo>#<n> --kind handoff --to <new-role> --reason "<why>"
    ```

- Record a sampled check of a model's work, and read what each model has proven (architecture doc §5, "Capability
  record"). Only you or the group's assessor (`features.capabilities.assessor`) record, never on its own work;
  `--deciding` marks a result that decided something, and a fault on one narrows the kind. `show` reads every group:

    ```bash
    shoal capability record --shoal $S --by <assessor|user> --subject <role> --task <kind> --result clean|fault [--deciding] [--since <UTC> [--until <UTC>]] --evidence <ref> --note "<what was checked>" --dry-run
    shoal capability show [--model <m>] [--task <kind>] [--shoal $S [--all-groups]] [--json]
    shoal capability value [--task <kind>] [--model <m>] [--shoal $S [--all-groups]] [--json]
    shoal capability cost --shoal $S --subject <role> --since <UTC> [--until <UTC>] [--json]
    ```

- Optional user-level rolling capability board (`capability/models.json` at the top of the ledger repo, off by
  default). Any role whose current model is listed in `--raters`, `user`, or an operator seat (`--by ext:<label>`)
  may rate another role's work; the subject's model, effort and provider come from its spec:

    ```bash
    shoal capability enable --raters <model@effort>[,...] [--per-provider 3] [--window 10] [--max-age-days 30]
    shoal capability disable
    shoal capability status [--json]
    shoal capability rate --shoal $S --subject <role> --task <kind> --result clean|fault [--note "<short>"] [--by <who>]
    shoal capability board [--json]
    shoal capability note --area <word> --result good|fault --note "<short>" [--by <who>] [--shoal $S]
    shoal report messaging [--shoal $S|--all] [--hours 72] [--json] [--save]
    ```

## Group lifecycle

- Start a group (dry-run first). `--role` is `SLUG,ECOSYSTEM,TITLE,DOC[,fill=self|assigned|none][,aux][,model=M][,effort=E]`:

    ```bash
    shoal start --name <name> --dir <working repo> \
      --role "<role>,opencode,<title>,<plan_state.md>,fill=self,model=<model>" \
      --role "<role>,claude,<title>,<plan_state.md>,fill=assigned,model=<model>" \
      --repo <owner/repo> --source github-project:<owner>/<number> --dry-run
    ```

- Several hosts: start the shoal on its home host with `--home <server>` and give remote roles
  `server=<host>`; run lifecycle verbs for a role on that role's host (a remote target is refused with
  the line to run). Each host needs its own `config/host.toml` (`server`, `data_root`, `ledger_dir`,
  `tool_path`, `[tool_env]`), harness CLIs and logins, an NTP-synced clock, and a passing `shoal doctor`:

    ```bash
    shoal start --name <name> --home <this server> --dir <repo> --role "<role>,claude,<title>,<doc>,server=<other host>"
    ssh <other host> shoal restart --spec <its ledger clone>/shoals/<id>/shoal.json --only <role>
    ```

- Park a role (dormant on purpose), and unpark it. **Parked means no session: the role takes no wake, does no work and
  raises no question.** There is no limited work while parked: to have a parked role do something, unpark it (and park it
  again after). Its queue, offers, claims and blockers are kept, an ask it had already written stays listed, mail to it
  waits, and a job it started runs to its end. A question from a role you thought was parked means it is not parked:
  `shoal show` lists the last parks and unparks, with who or what did each.
  Park stops the session (every Claude job on its conversation, verified), ends any
  ledger-watch still bound to it, clears the session in the spec and writes a `role-parked` ledger event. A role with
  an active item, or a Codex, Muse or OpenCode role mid-turn (nothing can stop that turn), is refused without `--force`.
  A full restart keeps parked roles parked. With `--until <target>` the
  health quorum unparks the role once that wait target resolves. Every unpark writes a `role-unparked` event (who, what
  ended the park, the note), and you get one plain message about roles that came back by themselves. A `parked-live` page
  means a role recorded as parked still has a running session or watcher: end it (detach any client, then `park` again):

    ```bash
    shoal park --spec <spec> --only <role> --note "<why>" [--until gh-pr:<owner/repo>#<n>] [--dry-run]
    # features.autopark parks an idle role with nothing queued, until offer:<role>; offering to it relaunches it
    shoal unpark --spec <spec> --only <role> [--account <name>] [--by <seat>] [--note "<why>"]   # restart --only
                                                  # <role>; --account: relaunch on that account of its provider, not
                                                  # the one it recorded; --by, --note: for the role-unparked event
    shoal ui app-open [--machine <host>] --shoal <id>   # cards for live roles the Herdr app does not show (the overview
                                                  # and `ui status` say when; a click on the status bar's count does it)
    shoal handoff --spec <spec> --only <role> [--ecosystem E] [--model M] [--effort X] [--force] [--dry-run]
                                                  # a fresh session from its start doc, on its own host
    shoal remove-role --spec <spec> --only <role> [--force] [--dry-run]    # out for good; the ledger keeps its history
    shoal set-fill --spec <spec> --only <role> --fill self|assigned|none [--note N] [--no-wake] [--dry-run]   # no restart
    shoal queue-order --shoal <id> --to <role> --next a,b,c [--note N] [--dry-run]   # the role applies and acks it
    shoal transfer --shoal <id> --item <repo#n> --to <role> [--prio N] [--note N] [--dry-run]   # a held item via its holder
    shoal remove-session --session <label> [--force] [--dry-run]           # a saved standalone session, out for good
    ```

- Move a role to another shoal, with its queue, claims, offers, asks, wait and unread mail. It must be parked or at a
  boundary; a live role starts fresh there from its start doc, a parked one stays parked. Read the plan first: `LEFT` is an
  item that cannot come (done there, or in another role's hands), `outside` one the new shoal's board does not cover, `GRANT`
  one you would sign there yourself (grants never move). History stays in the old ledger, and `show` in both says where
  the role went. Interrupted: run the same command again; until then nothing else can start either copy:

    ```bash
    shoal move-role --from <shoal> --to <shoal> --only <role>[,<role>] --dry-run   # the whole plan; writes nothing
    shoal move-role --from <shoal> --to <shoal> --only <role>[,<role>] [--as <new name>] [--doc <start doc>] [--launch] [--yes]
                                                  # name roles that wait on each other in one command; --as <role>=<new>
                                                  # with several; --launch starts a parked one; --doc: a new start doc
    shoal move-role --from <shoal> --to <shoal> --only <role> --as <new name> [--doc <start doc>] --dry-run
                                                  # the same shoal twice: a rename, with its open work and one role left
    ```

- A role past its context limit may defer its own handover once at a time, for an active critical path only (a
  deferral grows the context every later cold wake pays for). It ends at the earliest of its end resolving,
  `features.health.context_defer_h` (6 h) or `context_defer_k` (750k); the handover follows at the first quiet boundary
  after. The quorum prints a `handover-deferred` NOTE (no wake, no page) and the role's card names it:

    ```bash
    shoal queue --shoal <id> --slug <role> ... --defer-handover job:<name>|time:<ISO UTC> --defer-reason "<why>"
    shoal show --shoal <id> --slug <role>         # HANDOVER DEFERRED: until what, why, the caps (or the last one)
    shoal handoff --spec <spec> --only <role>     # an operator's handoff is not held by a deferral
    ```

- Restart into the next incarnation (all roles, or `--only` some); add a role:

    ```bash
    shoal restart --spec $SPEC [--only <role>,<role>] --dry-run
    shoal add-role --spec $SPEC --role "<role>,<ecosystem>,<title>,<plan_state.md>,fill=self,model=<model>" --dry-run
    ```

- Retire a shoal. Edit the plan before you apply it: each role's `outcome` (`move:<shoal>`, `archive`, `drop`), each board's
  (`keep`, `close`) and each bulk data entry's (`keep`, `delete`). Run the same `--apply` again after an interruption or
  once you have settled what it lists ([`architecture.md`](architecture.md#retiring-a-shoal)):

    ```bash
    shoal retire --plan --shoal <id> --note "<why>" --out plan.json   # reads only; plan.md is the same, to read
    shoal retire --apply plan.json --dry-run
    shoal retire --apply plan.json --step settle                      # only list what is in the way
    shoal retire --apply plan.json [--yes-delete] [--yes-close-board] # settle, move, archive, close
    shoal retire --verify --shoal <id>                                # exit 0: nothing left on any host
    shoal retire --verify --shoal <id> --fix                          # clean leftovers (never data or transcripts)
    shoal unretire --shoal <id>                                       # the spec comes back; its grants do not
    shoal retire --spec <spec> --note "<why>" --dry-run               # one step, for a test shoal of up to three roles
    ```

- See a shoal's boards, or give one a filter when `status` warns that two live shoals share it unfiltered:

    ```bash
    shoal spec sources --spec $SPEC
    shoal spec sources --spec $SPEC --add github-project:<owner>/<n>:<owner>/<repo> --remove github-project:<owner>/<n>
    ```

- Prune old incarnations from each harness's session listing (guarded: never a current, parked, registered, live,
  locked or recent session; Claude jobs leave a tombstone, the others are archived unless `--delete`). Dry-run first;
  `features.prune` does it automatically for N-2 once N proves itself ([`handover.md`](handover.md#pruning-old-incarnations)):

    ```bash
    shoal prune-incarnations --all-specs --dry-run
    shoal prune-incarnations --spec $SPEC [--harness claude,codex,opencode,muse] [--standalone] [--matcher] \
      [--delete] [--min-age 24h] [--batch 10]
    shoal upgrade --spec $SPEC --enable prune      # automatic N-2 pruning (default off)
    ```

  A saved standalone seat's handoff prunes that seat's older Claude jobs by itself (kept: the session it left and the
  new one; every guard applies; log `/tmp/_host/prune-seat-<label>.log`). Host config `prune_standalone = false` or
  `SHOAL_PRUNE_STANDALONE=0` turns that off.

- Keep a long-running role's start doc small, so a handover reads the current state and not every incarnation's
  ([`start-doc.md`](start-doc.md#contract-v2-a-doc-that-stays-small)). Every relaunch trims the doc, commits it,
  archives what nothing names (archive mode `auto`) and gives the new session the deep pass when it is due
  ([`lifecycle.md`](lifecycle.md#at-a-handover); `features.tidy`: false turns it off). By hand, for one role:

    ```bash
    shoal doc-check <doc> [--shoal <id>]            # advisory notes: old incarnation tags, dead monitor pids, finished
                                                    # job: monitors (with --shoal), over the 40 KB live-doc budget
    shoal doc-trim <doc> --dry-run                  # the incarnation blocks older than the previous one it would move
    shoal doc-trim <doc> [--log <log>]              # move them to the companion log, a pointer line in each place
    shoal doc-trim <doc> --bullets --dry-run        # also old items inside fixed sections (running, monitors,
                                                    # pointers; decisions only when marked superseded), and each kept one
    shoal doc-check <doc> --shoal <id> --slug <role> --refresh-running [--create-running]
                                                    # rewrite the doc's RUNNING block from the role's jobs, watcher
                                                    # and reservations (5 s a remote read; never edit inside it)
    shoal lifecycle tidy <doc> [--dry-run]          # what a relaunch does: trim, commit, archive
    shoal lifecycle checkpoint <doc>                # bounded (15 s); a large directory reads "partial: N of M files"
    shoal lifecycle deep-pass <doc>                 # includes point_in_time/already_read/ files as archive candidates
    ```

- The residual lane, started alone (no incarnation bump):

    ```bash
    shoal aux-init --shoal $S && shoal aux-launch --shoal $S
    ```

- Timers (health quorum, digest, reconcile, reports), from the spec:

    ```bash
    shoal install-systemd --spec $SPEC --dry-run
    shoal install-systemd --spec $SPEC --enable
    ```

- Run each Claude account's daemon as a service, so no client or terminal that ends takes every session with it (per
  host, once; safe with live sessions, which stay where they are):

    ```bash
    shoal claude-daemon status
    shoal claude-daemon install --dry-run
    shoal claude-daemon install                        # also sets the sessions' shared memory limit; run it again after changing it
    shoal claude-daemon takeover --account <account>   # move an on-demand daemon that is live now; sessions keep running
    ```

- Upgrade a running group. It prints each change's rollout class (live, re-arm, brief, restart),
  runs the tests, and applies feature edits:

    ```bash
    shoal upgrade --spec $SPEC --dry-run
    shoal upgrade --spec $SPEC --set 'matcher={"live": false}'
    shoal upgrade --spec $SPEC --enable matcher.live
    shoal upgrade --spec $SPEC --enable blockers --rearm now   # verified blockers; idle checked against the board
    shoal upgrade --spec $SPEC --enable waittargets --rearm now   # CI waits need a target; watchers wake on job/lease/time ends
    shoal upgrade --spec $SPEC --set health.direct_wake='"dead"'   # Claude: never stop a live worker to wake it (default idle)
    ```

  On any module change it also restarts the UI feeds and the `shoal-resources` sampler where they run (with
  `--pull`, on each host whose checkout moved). The sampler also re-executes itself within about a minute of its code
  changing on disk (one `resources_watch_reexec` journal line; `resources_watch_reexec_refused` when the new code does
  not import, and it runs on): `journalctl --user -u shoal-resources | grep reexec`.

## Reports

```bash
shoal report --spec $SPEC --gen <generation>
shoal report --spec $SPEC --hours 168
shoal kill-audit --no-record
shoal ci-wait report --spec $SPEC --since <ISO time>       # CI wait by repository over a window
shoal efficiency snapshot --spec $SPEC                       # yesterday's CI efficiency rows (merged lines per CI cost)
shoal efficiency snapshot --spec $SPEC --backfill 14 --role-time-spec $SPEC --role-time-dir <observer state dir> \
  --out <dir>/efficiency.jsonl --prom-out <textfile dir>/shoal_efficiency.prom   # a backfill, with per-shoal role time
```

`efficiency snapshot` reads GitHub (`gh api`, paced for the search rate limit) and the local ci-wait store and
role-time journal; it exits 1 when GitHub could not give a day's merges (a stored row for that day is kept).

```bash
shoal efficiency review --baseline <YYYY-MM-DD>:<YYYY-MM-DD> --dry-run   # this week vs last and the baseline, waste ranked
shoal efficiency review --baseline <start>:<end>                          # writes reports/efficiency-review-<day>.md, judges experiments
shoal efficiency experiment --id <slug> --scope <owner>/<name> --metric job_minutes_per_head \
  --predict-change -0.2 --date <YYYY-MM-DD> --ref <owner>/<name>#<n> --change "<what changed>"   # no --date: pending
```

## Jobs

```bash
shoal job status --shoal $S                  # running now, or started in the last 6 h (--hours <n>, --name <job>, --all)
shoal job stop --shoal $S --slug <role> --name <job> --dry-run
```

## CI pool placement (architecture doc section 6)

The pool is this host plus every `[hosts.<server>]` route; each pool host needs a shoal checkout, a
`worktree_root` with room for staged worktrees, and its own lease helper in `lease_cmd`.

```bash
shoal pool probe --json                   # this host as the pool sees it (run it on each host once); reads only
shoal pool status                         # per host: capacity, holders (external ones marked), queue, predicted drain
shoal pool expire                         # sweep this host's reservations now (the resources sampler does, every 15 s)
shoal pool plan --shoal $S --dry-run      # the plan over this host's queued placed jobs, and transfers it would advise
shoal job run --shoal $S --slug <role> --name <job> --place auto --needs gpu:1:nvidia:16 \
  --repo <checkout> --est 30 --dry-run -- <cmd>   # the decision, staging and wrapped command; nothing starts
shoal upgrade --spec $SPEC --enable placement    # queue transfers of placed jobs (after a manual trial)
shoal pool reserve --host <host> --resources gpu@<uuid> --for $S/<role> --until job:<job>   # one GPU for research
shoal pool reserve --host <host> --resources gpus:2 --for $S/<role> --until job:<job>  # two, all or nothing
shoal pool release <id> --host <host>            # also cancels a request still waiting (it holds nothing)
shoal pool extend <id> --until <ISO|job:NAME> --host <host>   # a later end, same id; --force past a waiting request (operator)
shoal pool move <id> --after <id2> --note "<why>"  # on the host: put a waiting request behind another (operator only)
shoal pool move <id> --before <id2>|--first|--last # ahead of another, or first or last in this host's line
shoal maintenance on --server <host> --until +90m --note "<why>" --wake   # before a deliberate reboot, reset or hang test
shoal maintenance status --server <host>         # jobs, reservations and placement refuse the host while it is on
shoal maintenance off --server <host>            # (also ends at --until); a test still holds the host's leases itself
shoal job run --shoal $S --slug <role> --name <job> --class research --place auto -- <cmd>   # runs inside it
shoal gpu-watch on --shoal $S --for 12h --notify <lead>   # opt-in idle-GPU watch on THIS host (all GPUs)
shoal gpu-watch on --shoal $S --gpus <uuid>,<uuid> --name <set> --no-wake   # some GPUs; never wake a role
shoal gpu-watch on --shoal $S --for always --notify <lead> --work-list <path>   # until off; wakes owners of ready work
shoal gpu-watch status                           # per set: idle since, last step, holders, verdict, today's spend
shoal gpu-watch report --days 7                  # which steps were followed by busy GPUs, spend, wakes, idle minutes
shoal gpu-watch tick --dry-run                   # what the next tick would do: nothing sent, no model call
shoal gpu-watch off --name <set>                 # or --all; the timer goes when nothing is armed
shoal mcp list --shoal <id> --slug <role>        # a Claude or Google role's MCP servers: listed/managed, added, available
shoal mcp add <name> --shoal <id> --slug <role> --by <your label> --why "<why>" [--for 6h | --keep]   # Claude restarts once; Google switches on from next turn
shoal mcp drop <name> --shoal <id> --slug <role> --by <your label>   # Google switches off once no other role holds it
# host.toml, for Google roles (empty or unset: off; only listed servers are touched):  [agy_mcp] managed = ["<server>"]
# a managed server switched on by hand, with no hold, goes off at the next Google turn on that home
shoal sheets info <id|URL> [--json]              # spreadsheet title and tab names (uses [sheets] in host.toml)
shoal sheets get <id|URL> <A1 range> [--json]    # read values via the Sheets REST API (headless, no MCP form)
shoal sheets update <id|URL> <A1 range> --from <file.json|-> [--overwrite] [--dry-run]   # refuses non-empty unless --overwrite; RAW + read-back check
shoal sheets append <id|URL> <A1 range> --from <file.json|-> [--dry-run]                 # INSERT_ROWS, RAW + read-back check
# writes log a `sheets-write` ledger event (no cell contents) when --shoal/$SHOAL_ID and --slug/$SHOAL_SLUG (or --by) are set
# host.toml:  [sheets] token_file = "<path to OAuth JSON>"  token_key = "<key>"  (read-only; refreshed tokens cached 0600)
shoal standby status                             # on the standby's host: watching or acting, last check, past stand-ins
shoal standby on --dry-run                       # then without: [standby] seat and primary in this host's config first
shoal standby tick --dry-run                     # what the next check would do: nobody woken, nothing recorded
```

- `gpu-watch` climbs a ladder while this host's GPUs stay idle, held by a lease or not: at `--idle-min` (10) the
  facts and a factual mail to the role holding an idle GPU or owning a reservation waiting elsewhere that these fit;
  at `--model-min` (20) one model evaluation (paid model within `[gpu_watch] paid_budget_*`, then `free_model`, then each `free_fallbacks` entry if that call fails) that
  may mail one role or the `--notify` lead, skipped when a request waiting here will take the idle GPUs soon, and
  repeated only when a lane state or a GPU holder changes (or after `--recheck-min`); a wake only when that evaluation found runnable work and the mailed role
  did nothing for `--wake-grace-min` (30); then one `GPU-WATCH ESCALATE:` request to you (also when no model
  answered, verdict `unjudged`). Every other note to you is
  async info prefixed `GPU-WATCH:`, including a free model that stopped being free and what replaced it (then
  update `[gpu_watch] free_model`). Roles are mailed only in a `workwake` shoal. Details: architecture section 6,
  "Idle-GPU watch".

- A placed job's meta records the hosts considered, their predicted starts, the choice and
  `lease_granted`; `job status` shows `lease_granted=`.
- A reservation is taken all or nothing: a request waits holding nothing (`pool status` lists it as `waiting ...,
  holding nothing (<why>)`), then takes every device at once; a device another live reservation holds is never
  granted again, whichever role asks. `pool reserve` prints `RESERVE-WAITING <id>` when it has to wait; `pool release
  <id>` cancels it, and its `pool reserve` exits `RESERVE-CANCELLED`. A request whose process ended is dropped, its owner is told, and the
  same request filed again within 30 min keeps its place. A reservation whose `--until` passed, or whose
  holder died, is kept while a job placed in it still runs (`kept while <unit> runs` in `pool status`).
- A held reservation that needs longer is extended, not reserved again: `shoal pool extend <id> --until <ISO|job:NAME>`
  keeps its id and holds, so scripts that name it go on. Its owner or the operator may; while another owner's request
  waits on that host for any of what it holds, only the operator with `--force`.
- Waiting requests on a host are granted in line, first filed first, each waiting only for those ahead of it that
  want any of the same (`gpus:N` competes with every GPU request); `pool status` numbers them (`waiting 1. <id>`).
  To reorder, run `shoal pool move <id> --after|--before <id2>` (or `--first`, `--last`) on that host: the request
  keeps waiting, its `pool reserve` and any launcher chained on it are untouched, and it takes the new place at its
  next look (5 s). It prints the new line and records a `reservation-moved` event for the moved request's owner and
  each owner it passed. Refused, with the reason: a held reservation, an id not waiting on this host, and a move
  relative to a request it wants nothing in common with (their order decides nothing). There is no permission
  model: the operator seat reorders; a role never moves another role's request.
- Reservations are swept (ended at `--until`, dropped when their holder or their `pool reserve` died) by each host's
  `shoal-resources` sampler, by `pool status` (this host, before it reads) and `pool expire`; a waiting `pool reserve`
  sweeps only the reservations blocking it. `pool probe` only reads, so a reservation past its `--until` can show for
  up to one sample (15 s) on a peer. A pool host without the sampler: install it (`shoal resources install
  --enable`), or run `ssh <route> shoal pool expire`.
- A role in a GPU wait (a research wait on a `resv:` target, on reservations its holder names, or with a pool
  request of its own still waiting) is woken once per freeing event when GPUs free on a pool host: a device
  another role's reservation, a lease holder or a queued ticket held at the quorum's last run is free now, with
  enough free there for the role's request (one GPU when it has none). The health wake `capacity-freed` names the
  host, how many freed and which reservation or lease holder ended; the role decides. Not for the host where its
  own request waits (the pool grants it there in order), nor for its own `resv:` target ending (`wait-resolved`).
- A role asleep on something else while a reservation of its own was granted is woken once (`grant-idle`) when the
  GPUs have done nothing since the grant, about 5 min after it.
- Lease scope: a local CPU suite takes `--lease cpu-light` (`--needs cpu --cpu-light`), which yields to
  CI; CPU work that must hold the host takes `--lease cpu-heavy` (`--needs cpu --cpu-heavy`); a bare
  `--cpu-heavy` on the helper also reserves every GPU. Both flags need `--place auto|<host>`; a job without it
  wraps its command in the helper itself.
- A `ci` job (the default `--class`) that holds a lease and runs past `features.placement.ci_budget_min`
  (90 min from its grant) tells its role once (`JOB-OVERRUN`) while it progresses; with no progress for 20
  min, or at twice the budget, it is stopped and its role woken (`JOB-OVERRUN-STOPPED`). You are paged only
  if the stop fails; `ci_autostop: false` never stops. A job holding no lease has no budget unless it does
  CPU work (2+ cores over 10 min): then it is budgeted from its start and its role told to use
  `--cpu-light --place auto`. Long research runs use `--class research`.
- Every job unit has a memory ceiling: `MemoryMax` 16G per job, inside `shoal-jobs.slice` (18G high, 20G max for all
  lane jobs on the host together). Set them per host under `[jobs]` in the host config, per group in
  `features.placement`, per job with `--memory-max` (0 or '' turns a ceiling off). A job its ceiling killed ends with
  `JOB-VERDICT ... result=oom-kill`; `systemctl --user status shoal-jobs.slice` shows the slice's current use.
- A job fits inside the slice: its `--memory-high` is capped at the slice's MemoryHigh and its `--memory-max` at the
  slice's MemoryMax less `[jobs] slice_reserve` (default 4G), with one `(jobs slice: ...)` note on stderr when a cap
  applies. A job that declares `--memory-gib N` is refused (`JOB-REFUSED: shoal-jobs.slice holds ...`, exit 5, naming
  the occupants) when the slice's current use plus N would pass its MemoryHigh, or when the host itself has less than N
  plus 4 GiB available. Beside a job that started in the last 90 s and is still under its declared size, the launch waits
  for it to settle before it decides. When refused, wait for an occupant to end or use
  `--place auto`, which skips hosts without that much slice headroom. `--memory-gib N` also sets the unit's
  MemoryHigh to N and its MemoryMax to N plus a quarter (at least 4G) unless `--memory-high` / `--memory-max` are
  given. No `--memory-gib`: caps only. `--dry-run`
  prints the verdict and refuses nothing. The slice's page cache does not count as in use (the kernel reclaims it
  first), for the check and for the headroom `pool status` shows beside each host's memory.
- To change the slice's limits by hand, use `systemctl --user set-property shoal-jobs.slice MemoryHigh=.. MemoryMax=..`
  WITHOUT `--runtime`, and restore it the same way (and `[jobs] slice_memory_*` in the host config). A `--runtime`
  change loses to any persistent one at the next daemon-reload (job launches reload), and `pool status` warns when such
  a persistent drop-in sets the slice's limits.
- A job started on another host (`--on`, or placed there) is capped and checked against that host's live slice, and
  never rewrites that host's slice file (it creates one only where none exists).
- The slice runs without swap (`MemorySwapMax=0` on `shoal-jobs.slice`); `[jobs] slice_swap = true` in the host
  config restores it.
- `--no-swap` runs a job with `MemorySwapMax=0`; a `--class research` job that asks for GPUs gets it by default
  (`--swap` opts back in; `[jobs] research_gpu_no_swap = false` turns the default off on a host). `MemoryHigh` also
  caps page cache, so give a job that maps a large store a `--memory-high` above it (the slice's MemoryHigh caps it:
  raise `[jobs] slice_memory_high` on such a host).
- `job status` shows each running job's memory pressure and its slice's (`some`/`full`, avg10/avg60) and marks a job
  `THROTTLED` when its own `full` avg60 is 50% or more: it reads `active` but stalls on memory. `job wait` prints
  `JOB-THROTTLED` once; health logs a WARN (`job-throttled`) and pages if it lasts 30 min. Stop a job sharing the
  slice, or raise `[jobs] slice_memory_high` in the host config.
- The jobs-slice memory guard (in `resources watch`, the `shoal-resources` user service) stops the job thrashing
  `shoal-jobs.slice` when the slice's own `full` memory pressure (avg10) stays at or above 60% for 30 s: the job unit
  in the slice with the most reclaim (`pgscan`), else the largest, never one that holds next to nothing, at most one per 5 min, never anything outside the
  slice. You get a page (`GUARD-STOP <unit> on <host>: ...`, with the pressure and the job's memory peak), its role a
  ledger msg, and its `job wait` reads `JOB-VERDICT ... result=guard-stop`. A job throttled only at its own unit cap,
  with the slice below 90% of its ceiling in effective use (current less inactive file cache) and the host calm, is
  not stopped: the guard raises that cap by half until the unit ends, within 90% of the slice (60% for a GPU job) and
  leaving 10% of the host's RAM, and its role gets `UNIT-CAP <unit> on <host>: ... raised it from ... to ...` (no page).
  It does the same for one job stalled at its own cap (its own `full` avg10 at 25% for 30 s) while the slice is calm.
  Where there is no room, or with `psi_guard_raise = false`, you and its role get `UNIT-CAP ... not raised: <why>`
  (relaunch it smaller, or with a larger `--memory-gib` where that fits). The same handling fires whatever the slice holds when that one job's own pressure is at the threshold
  and it sits at its own cap, but in a full slice, where no raise is possible, that job is stopped (`it stood still at its OWN
  cap`: relaunch it with a larger `--memory-gib`); and a stop never takes a job whose own pressure reads near zero. Tune or turn it off under `[jobs]` in the
  host config: `psi_guard = false`, `psi_guard_full = 60`, `psi_guard_seconds = 30`, `psi_guard_cooldown_s = 300`,
  `psi_guard_slice_frac = 0.9` (read each tick; no restart). The journal lines are `jobs_slice_guard_stop` and
  `jobs_slice_guard_own_cap`. It also stops a job STALLED at its own cap: the host's memory pressure (full avg300)
  above `psi_guard_stall_full = 15` for `psi_guard_stall_min = 10` minutes, the job's GPUs idle over that window and
  its log silent for `psi_guard_stall_log_min = 10` minutes, all at once (`GUARD-STOP ... as STALLED`).
- When the HOST runs out of memory the same guard stops the largest job at once if that job is what fills it (`GUARD-STOP
  ... because the HOST ran out of memory`). If something else holds more, nothing is stopped and you get a `host-memory`
  page naming it: find that command's owner and have it run as a job unit. The same page says when the host stalled so
  hard that the sampler could not write, or that the sampler stopped. A note (no wake) tells you when a command neared or
  was killed at the memory limit the sessions share, or when one outside every job unit passes `outside_gib = 8`: it is then
  ended before any job if memory runs out. `HOST-OOM <unit>` says that the host's own killer ended a job: earlyoom, and
  what held the most, or systemd-oomd, for the pressure of the whole jobs slice. Where systemd-oomd watches that slice
  (`systemctl --user show shoal-jobs.slice -p ManagedOOMMemoryPressure` reads `kill`), set `psi_guard_seconds = 20`, so that
  the guard, which chooses better, acts before its 30 s. `[jobs] host_guard`, `host_guard_avail_frac`, `host_guard_stall_pct`
  and `session_units` in the host config.
- `job run` sets `OMP_NUM_THREADS` to the job's share of the host's cores when nothing else does (`--threads N` to choose, 0
  to leave it alone). `job run --critical "<why>" --memory-gib N` makes a job the last one the memory guard and the host's
  killer end, with ten times the CPU weight: for the one job a deadline hangs on, not for a class of jobs. `job status`
  shows who uses it.
- `job run` sets `NUMPY_MADVISE_HUGEPAGE=0` on a host with hardly any free 2 MB pages, where numpy would crawl (`--env
  NUMPY_MADVISE_HUGEPAGE=1` to keep them). As root, `echo 1 > /proc/sys/vm/compact_memory` may bring some back.
- `job run` refuses a GPU job (`--needs gpu...`) whose `--memory-gib`, or last guard-stopped peak, is over
  `[jobs] gpu_job_slice_frac = 0.6` of the target slice's MemoryHigh. A role that must run one there passes
  `--admit-over-slice "<reason>"`; you get a ledger msg `GPU-SHARE-WAIVED <unit> ...` with the reason.
- `job run --alert-re REGEX --stall-min N [--stall-paths DIR[:DIR...]]` watches a job that can stop working without
  exiting (a fault caught and logged, one card of a pool out of memory, a hang). A scanner inside the unit records an
  alert on a new log line matching REGEX, or after N minutes with nothing written to the log or under the paths (a
  placed job's clock starts at its lease grant). `job wait` exits 7 with `JOB-ALERT <unit> ...` while the job runs on,
  and a re-armed wait continues after it; the watcher of a role waiting on `job:<name>` wakes it for an alert no waiter
  reported, and after 5 minutes for one of its other running jobs. `job status` shows each such job's alert count and newest alert; alerts nobody saw are noted beside the
  verdict. The scanner is copied to another host with the job, so it needs only `python3` there.
- A host whose probe fails or is stale is ineligible, never an error: check it with
  `ssh <route> shoal pool probe --json`.
- A research reservation takes the host's Azure agent out of rotation (`ci-any-vendor` removed, so
  any-vendor gates go to the other agent) and restores exactly that when the last reservation there ends;
  a build already waiting there on the reserved device is cancelled and its stage retried, so it runs on
  the other agent. `pool reserve` and `pool status` print the agent's state (`OUT of rotation since ...`,
  or `NOT out of rotation: <why>`), and `doctor` checks the credential. It needs, on each GPU host, a PAT
  with **Agent Pools (Read & manage)** and **Build (Read & execute)** in a 0600 file:
  `install -m 600 /dev/stdin ~/.config/shoal/azure-agent-pat` (or `[azure_agent] pat = "<path>"`). Without
  it the reservation still succeeds and the agent stays in rotation. The record and log are
  `<data_root>/_pool/agent-rotation.json` and `.jsonl`.
- When every GPU host holds a reservation, one agent must stay in rotation. shoal keeps the one whose host
  has the most usable free capacity (unreserved GPUs of at least `[azure_agent] large_gpu_gib`, default 16,
  then cpu-heavy free, then unreserved GPUs) and swaps on its own: the better host's agent comes back in
  (`pool status`: `kept IN rotation while reserved (swap)`), and the other leaves within 5 min. No swap on a
  VRAM difference alone. It needs each GPU host to have a route to the other (it reads their `pool probe`);
  an unreadable peer changes nothing. `swap = false` under `[azure_agent]` turns it off; putting
  `ci-any-vendor` back by hand on the better agent still works as before.
- A build shoal cancelled to move it is retried even if the reservation ends before the cancel completes;
  if the stage never completes within 15 min the owner gets `ci-cancelled` and reruns it.
- **Trial before rollout.** Point a route's `cli` at a pre-release checkout on that host, so the trial
  runs there without upgrading its live install, then remove the line after the rollout:
  `[hosts.<server>]` with `cli = "python3 /path/to/pre-release-checkout/shoal/cli.py"`. Run home's side
  from the same pre-release checkout (`python3 <checkout>/shoal/cli.py pool status`).
