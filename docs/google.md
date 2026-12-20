# Google Antigravity as a harness

Google Antigravity (`agy`) runs a shoal role as **one `agy --input-format stream-json` process per wake** (`ecosystem = "google"`,
adapter `shoal/agy_harness.py`, shared exec-per-wake helpers in `shoal/exec_harness.py`). Conversations are
durable on disk and the server's prompt cache survives across processes, so an idle role costs no process and
no tokens, and shoal runs the role's persistent watcher (`ledger-watch --wake exec:<conversation-id>`).
Sidecars are run by the Antigravity app only, not by the CLI, so shoal's watcher stays a user unit.
Subagents and background tasks live inside one turn. The SSH page is about the app's remote window, not about
the CLI.

## How it compares with the other harnesses

| | Claude | opencode | Muse | Codex | Google Antigravity |
| --- | --- | --- | --- | --- | --- |
| a turn | the live background session | the live server session | one `muse exec` process | one `codex exec` process | one `agy --input-format stream-json` process |
| session id | minted by Claude | minted by server | minted by shoal (UUIDv7) | minted on first event (`thread.started`) | minted on first event (`init`) |
| who runs the watcher | the role (`--wake direct`) | the role (`--wake send:<id>`) | **shoal** (`--wake exec:<id>`) | **shoal** (`--wake exec:<id>`) | **shoal** (`--wake exec:<id>`) |
| busy | `claude agents --json` | `openchamber session status` | per-session lock + client check | per-session lock + client check | per-session lock + client check |
| context gauge | transcript `usage` | none | none | none | `transcript.jsonl` `input_tokens + cache_read_tokens` |
| questions | prompted | prompted | none (`queue --ask`) | none (`queue --ask`) | none (`queue --ask`) |

## Turn lifecycle

1. **First turn (`create_session`):** starts
   `agy --input-format stream-json --output-format stream-json --dangerously-skip-permissions` under a temporary state
   key (`new-<hex>`) holding its `lock`, writes one `{"event":"user","message":{"content":...}}` line on stdin and
   closes stdin (so the prompt never appears in argv or `/proc/<pid>/cmdline` and is not bounded by Linux's 128 KiB
   single-argument limit). The runner reads `conversation_id` from the first
   event (`{"event":"init","conversation_id":"<uuid>",...}`), hard-links `lock` into `<state root>/<id>/lock` (same
   inode, so the conversation reads busy from that moment), switches `run.jsonl` there, and returns the id.
2. **Later turns (`start_run`):** passes `--conversation <id>` (never `-c`, which resolves by working directory) and
   sends the prompt on stdin as one `stream-json` user event. Each wake passes the spec's model and effort.
3. **Model and effort:** Antigravity model ids encode effort directly (`gemini-helium-xhigh`, `gemini-4-neon-high`).
   `agy_harness.resolve_model` accepts both `(model, effort)` and `model@effort` (including `[accounts.models]` entries
   such as `google:gemini-helium-xhigh@xhigh`), resolves to one `--model` id, and never passes `--effort`. Orchestrator
   ids without effort tiers are passed unchanged.
4. **Failure detection:** in headless mode, an action `agy` refuses for lack of permission is soft-denied, the run
   continues and exits 0, and `agy` writes a notice on stderr naming the tool and how to allow it (and reports
   `denied_actions` in JSON output). Terminal `result.status` values are `SUCCESS`, `ERROR`, `CANCELED`, `INTERRUPTED`,
   `INVALID`, `WAITING`, and `RUNNING`. The runner records a turn as failed (and returns non-zero) when:
   - the process exits without emitting a `result` event (interrupted turn),
   - `result.status` is not `SUCCESS`,
   - `result.status` is `SUCCESS` but a structured denial field (`result.denied_actions`, a step with `state`
     `DENIED`/`REJECTED`, `error.type` in `DENIED_ERROR_TYPES`, or a step error message saying the CLI cannot ask a
     user for approval / confirmation required) or the CLI's own headless auto-denial / pre-tool-hook stderr notice
     appears anywhere in the turn's stderr (lone hint lines and ordinary command failures whose output or stderr say
     "Permission denied" or "Operation not permitted" do NOT fail a `SUCCESS` turn),
   - `result.status` is `SUCCESS` with an empty response,
   - the CLI exits non-zero.
   Harmless keyring-fallback warnings on stderr (`composite_token_storage.go ... falling back to file`) are stripped so
   they do not pollute `last.json` errors or sign-in status lines.
5. **Quota and sign-out detection:** quota failures surface through `quota_hint` and `reconcile.limit_stop`. Signed-out
   turns record a sign-in failure in `accounts` (`source="turn"`) so balancing and the sign-in watch see it at once.
6. **Background tasks:** subagents and background tasks live inside one turn; `schedule`, daemons and CLI background
   tasks end with the `agy` process. Long work runs in `shoal job run` units and roles wait on
   `queue --wait ... --target job:<name>` (the same rule as Codex and Muse).

## Context gauge and compaction

- Antigravity appends one JSON object per step to
  `~/.gemini/antigravity-cli/brain/<conversation_id>/.system_generated/logs/transcript.jsonl`.
- In `result.usage`, token counts are cumulative across the conversation; per-call `input_tokens` excludes
  `cache_read_tokens`. So the context gauge (`agy_harness.context_tokens`, wired into `context.tokens`) reads the
  newest `PLANNER_RESPONSE` in `transcript.jsonl` (falling back to the newest `step_update.usage` in `run.jsonl`) and
  sums `input_tokens + cache_read_tokens`.
- Antigravity's context window is 512K tokens. Every turn sets `AGY_CLI_AUTO_COMPACT_OVERRIDE` from
  `[handover] google_compact_k` (default `480`, written as `480K`; `0` leaves the CLI default) so shoal's handover
  fires before the CLI compacts on its own. `context.above_compaction` warns when a role's handover limit is at or
  above `google_compact_k`.
- Daily spend snapshots (`shoal/spend_usage.py`) read `transcript.jsonl` per call (durable and timestamped; `run.jsonl`
  lacks step timestamps and only covers shoal-launched turns), counting `input_tokens + cache_read_tokens + output_tokens`,
  merging repeated `step_index` entries under their first timestamp with the latest counts and tool calls, never
  counting cumulative `result` lines, and normalizing capitalized JSON-quoted tool arguments (`CommandLine`, `Path`)
  for tool attribution.

## Accounts, usage, keepalive and sign-in watch

- **Quota meter (`subscription_usage.google_read`):** runs `agy usage --json` (costs zero tokens, requires a valid
  sign-in, and refreshes the 1 h access token). Leaves auto-update allowed so `agy` can self-update between turns on
  hosts where only shoal runs it. Normalizes both quota groups with the Gemini group first
  (`google/gemini`, `google/3p`) and `5h` before `week`; missing `reset_time` on an unused window stays `None` (counted
  fresh in `accounts.headroom`). Balancing and quota fallback read only the quota group that the role's or entry's
  model (or `[provider_defaults.google]`, defaulting to `gemini` when no model is known) draws from, via
  `accounts.QUOTA_BUCKET_HOOKS` (`agy_harness.quota_group_for`), keeping per-run fallback hold state separate per group,
  so a spent Claude and GPT (`3p`) group does not make a Gemini session look out of quota and vice versa. Compact status-bar name: `gg`.
- **Plan units (`accounts.PLAN_UNITS["google"]`):** `pro = 20`, `ultra = 125` (configurable in `[accounts.capacity]`).
- **Sign-in check and detached login:** `shoal accounts --check` runs `agy login --status`; `shoal accounts login
  --account google` runs `agy login --no-browser` in a detached unit, captures the `https://accounts.google.com/...`
  link, mails it to the maintainer, and accepts the authorization code via `--code -` on stdin.
- **Provider-neutral keepalive and sign-in watch:** `accounts.KEEPALIVE_PROBES["google"]` runs `agy usage --json` on
  each host when the access token is near expiry or at least every `keepalive_interval_h` hours (default 2 h,
  works for both file and OS keyring storage), leaving auto-update allowed so the CLI can update itself between turns.
  A probe notes sign-out immediately only when the CLI's output says signed out; any other failure (timeout, network
  error, or non-zero exit without sign-out wording) increments `probe_failures` in the same `signin.json` record and
  only takes the account out of balancing and pages (as "refresh failed", not "signed out") on the second failure in a
  row. `accounts.note_signin` records `signed_in_at` when a sign-in is made
  and preserves it across refreshes and failures so any fixed sign-in lifetime is visible. When any watched account on
  a host is signed out or fails two consecutive refreshes, `health.signin_watch_pages` mails the operator seat first
  and escalates to the maintainer if unanswered, with the exact login command and sign-in age.
- **Multiple accounts:** `agy` has no config-directory flag, so a declared second Google account uses a separate `HOME`
  overlay (`[accounts.<name>] provider = "google"`, `env = { HOME = "<dir>" }`); state lives under
  `<HOME>/.gemini/antigravity-cli`.

## Skills, rules and pruning

- **Skills:** `agy` reads `~/.agents/skills` natively (shared with Codex and Muse). `config.skill_homes()` also syncs
  to `~/.gemini/config/skills` when that directory exists.
- **Global rules:** `~/.gemini/AGENTS.md` (files over 24,000 bytes are truncated by the CLI with a marker).
- **Pruning (`shoal prune-incarnations --harness google`):** discovers saved conversations from `brain/<uuid>` and
  `conversations/<uuid>.db` (plus legacy `.pb`), refuses while the turn lock or an interactive client (`agy --conversation <id>`, `-r`,
  `--resume`) holds the conversation, and deletes through `agy conversations clean --yes <id>` (Antigravity has no
  archive API, so `prune` always purges, as for Claude).
- **Interactive observation, attach and detach:** `shoal agy-tail --session <id>` follows
  `transcript.jsonl` read-only without taking the turn lock (falling back to `run.jsonl` before `transcript.jsonl`
  exists). Pressing `i` while idle (or attaching an idle conversation via `shoal view`) opens
  `agy --conversation <id> --remote-control` in the role's or seat's working directory, holds automatic wakes while the
  client is open, and releases them on exit. Interactive `agy --conversation <id>` is detected separately from headless
  turns (`-p` / `--print` / `--prompt` / `--input-format stream-json` / `--output-format stream-json|json`) by
  `agy_harness.attached_client` and `shoal detach`.

## UI, usage bars, icon, remote control and standalone seats

- **Usage bars and settings:** `shoal ui set ecosystems` and `shoal ui set usage_providers` accept `google` (and
  `ui_status.usage_providers` expands declared Google accounts alongside `claude` and `codex`). Both quota groups render
  in the CLI table, the Herdr status bar (`google/gemini`, `google/3p`) and the Usage dashboard (`google · gemini`,
  `google · 3p`), with Gemini first and `5h` before `week`. An unused window with `used_percent = 0` and no `reset_time`
  is shown as `unused` rather than `?` or an error.
- **Icon and labels:** shoal ships an original 24x24 SVG (`shoal/ui/assets/google.svg`, installed into
  `<app_home>/shoal-icons/google.svg` with account-badged copies `shoal-icons/google-<n>.svg` by
  `ui_app.install_programs`), provider mark `gg` in `shoal-home`, and `google` in the `shoal-actions` provider pickers.
- **Remote control:**
  - Interactive clients opened by attach pass `--remote-control` by default; set `[google] remote_control = false` in
    `config/host.toml` (or `SHOAL_AGY_REMOTE_CONTROL=0`) to omit it. Headless turns (`run_argv`) never pass
    `--remote-control`.
  - `agy_harness.daemon_status` probes `agy server status` (dropping `SSH_*` variables) for running state, sign-in
    (`Auth: ok`), mode and active turns. `shoal doctor` and `shoal accounts --check` report it; `health.google_daemon_checks`
    emits a `google-daemon` condition handled as a note (`page_operator(..., note=True)`), never a page, because
    headless turns run in their own process and keep working when the daemon is stopped.
  - **Holding wakes during remote-control turns:** `agy` holds an OS `flock` on
    `<data_dir>/presence/<conversation_id>.lock` while an active process holds a conversation. `agy_harness.presence_held`
    checks that lock read-only via `/proc/locks` (`exec_harness.lock_held`, never calling `flock`), so `busy(session)`,
    `status_line(session)` and `start_run` treat a conversation with a held presence lock as busy and hold wakes until
    the lock releases. A browser or phone tab merely viewing an idle conversation with no active turn holds no presence
    lock and is not distinguishable read-only from an idle conversation.
- **Standalone seats:**
  - `shoal agy-new <name> --prompt ... [--cwd DIR] [--model M] [--effort E] [--account A] [--pick]` runs a first turn
    and optionally saves the conversation as a standalone seat (`ui pick --harness google --save`).
  - `ui_sessions.stored_sessions("google")` (and `GoogleBackend.sessions()`) discovers saved conversations read-only
    from disk (`agy_harness.list_conversations()`) enriched from `conversation_summaries.db` (titles and `file://`
    workspace paths, skipping subagent conversations).
  - Seat state (`ui_app.native_report`, `ui_herdr.standalone_state`) reads `status_line` for busy/idle and
    `agy_harness.transcript_state` from `transcript.jsonl` for needs-you states: an open `ask_question` tool call reads
    as `needs-you` (`question`), and a finished `PLANNER_RESPONSE` with text reads as `needs-you` (`your-turn`),
    dismissible via `shoal dismiss --session <seat>` until the next reply.
  - Context gauge (`handover.context_k`) reads `context.TOKEN_READERS["google"]` (`agy_harness.context_tokens`);
    `seat_watchdog.last_activity` reads `transcript.jsonl` mtime; Herdr app restarts restore the seat card from
    `ui-standalone.json` via `ui_app.plan`.

## State and environment

- Per-conversation scratch state: `/tmp/shoal-agy-<uid>/<conversation_id>/` (override `SHOAL_AGY_STATE`): `lock`,
  `run.jsonl`, `run.err`, `last.json`, `prompt-*.txt`, `runner.log`.
- `SHOAL_AGY_BIN` (default lookup: PATH, tool path, `~/.local/bin/agy`, looked up afresh on every turn),
  `SHOAL_AGY_DATA` (override `~/.gemini/antigravity-cli`), `SHOAL_AGY_ARGS` (extra flags on turns),
  `SHOAL_AGY_VIEW_ARGS` (override interactive flags), `SHOAL_AGY_MODEL` (default interactive model),
  `SHOAL_AGY_REMOTE_CONTROL` (override `[google] remote_control`, default `true`),
  `SHOAL_AGY_ALLOW_API_KEY=1` (otherwise `GEMINI_API_KEY` is stripped after applying the account overlay).
- **Shared CLI environment (`accounts.cli_env`, `accounts.CLI_ENV["google"]`):** every `agy` call (turns, watcher,
  quota read, keepalive, sign-in check, verify, login, prune, interactive client, and `view_argv` overlay) strips
  `SSH_CONNECTION`, `SSH_CLIENT` and `SSH_TTY` because `agy` hides its stored sign-in when any SSH session variable is
  present. Auto-update stays disabled (`AGY_CLI_DISABLE_AUTO_UPDATE=true`) for turns, logins, views, sign-in checks
  and pruning, and stays allowed for quota reads (`agy usage --json`) and keepalive probes so `agy` can self-update
  between turns on hosts where only shoal runs it.

## Live CLI verification

Measured against `agy` 1.6.1 in isolated temporary directories with `--model gemini-helium-low` (4 short live turns,
each cleaned afterward with `agy conversations clean --yes`):

1. **Create and stream-json schema (turn 1):** `agy -p ... --output-format stream-json --model gemini-helium-low
   --dangerously-skip-permissions` emitted `{"event":"init","conversation_id":"<uuid>",...}` first, followed by
   `step_update` (`user_input`, `agent_response` with `text_delta` and per-step `usage`) and `result`
   (`status: "SUCCESS"`, `response`, cumulative `usage`).
2. **Resume and cross-process prompt cache (turn 2):** resuming the same conversation in a new process with
   `--conversation <uuid>` returned `input_tokens: 2425` and `cache_read_tokens: 13695` in `step_update` and
   `transcript.jsonl`, while `result.usage.input_tokens` accumulated to `18317`, confirming both that the server cache
   survives across processes and that per-call context must be read from `transcript.jsonl` or `step_update.usage`
   rather than `result.usage`.
3. **Tool call recording and transcript schema (turn 3):** a `run_command` step emitted `step_update` with
   `step_type: "tool"`, `tool_name: "run_command"` and wrote `PLANNER_RESPONSE` entries with `created_at` and
   `tool_calls: [...]` to `brain/<uuid>/.system_generated/logs/transcript.jsonl`.
4. **Prompt flag and compaction override (turn 4):** bare `-p` does not read stdin (`flag needs an argument: -p`),
   while `-p=<prompt>` with `AGY_CLI_AUTO_COMPACT_OVERRIDE=500K` succeeded cleanly.
5. **Stream-json stdin turns and cross-process cache (2-turn live test):** `agy --input-format stream-json
   --output-format stream-json --dangerously-skip-permissions --model gemini-helium-low` with one
   `{"event":"user","message":{"content":...}}` line on stdin followed by EOF emitted the exact same `init`,
   `step_update`, and `result` events (`status: "SUCCESS"`, exit 0) without exposing the prompt in argv. Resuming the
   same conversation in a second process with `--conversation <uuid>` honoured the conversation (`num_turns: 2`,
   recalled the turn-1 token) and still read the server prompt cache (`input_tokens: 2449`, `cache_read_tokens: 13703`
   in `step_update.usage`).
6. **Non-turn probes:** `agy usage --json` returned both `Gemini Models` and `Claude and GPT models` groups when signed
   in and exited 1 (`Error: Please sign in to view account usage.`) under an empty `HOME`; `agy login --status` exited
   0 when signed in (with a harmless keyring warning on stderr) and exited 1 (`Error: not signed in`) under an empty
   `HOME`; `agy login --no-browser` printed an `https://accounts.google.com/o/oauth2/auth?...` link followed by
   `Paste the authorization code (or full callback URL) and press Enter:`; `agy server status` printed `Status: running`,
   `Mode: remote-control`, `Auth: ok` and `Active turns: 0` with the daemon running.
7. **Headless / interactive client handover (PTY test on `agy` 1.6.1, cleaned afterward):**
   - Headless turn 1 (`agy_harness.create_session` with `--model gemini-helium-low`) completed (`rc=0`), wrote
     `transcript.jsonl`, reported `context_tokens = 15902`, `transcript_state = {question: False, has_reply: True, ...}`,
     and `shoal agy-tail --session <id> --once` rendered the reply from `transcript.jsonl`.
   - Launching the interactive client (`agy --conversation <id> --remote-control --model gemini-helium-low`) in a
     pseudo-terminal in the temp workspace was detected by `attached_client` (exact PID match), marked `busy` and
     `status:busy attached active`, refused `start_run` with `BusyError`, and caused `ledger_watch.hold_reason` to hold
     wakes (`attached:<pid>`). After the client exited, `attached_client` returned 0, `busy` returned False,
     `hold_reason` cleared, and a subsequent headless turn resumed the conversation and recalled turn 1's token.
   - **First-run onboarding note:** on an account where the interactive TUI has not been opened before, `agy` 1.6.1
     opens a two-screen interactive onboarding wizard (theme selection `[Next]`, then Terms of Service / privacy
     opt-out `[Previous] [Done]`) before accepting typed prompts. The automated PTY test did not accept the Terms
     wizard on the user's behalf, so the typed interactive turn itself remains to be exercised after completing that
     one-time interactive onboarding.

## Tests

`tests/selftest_agy.sh` (stub `agy`, never calls the real CLI), plus Google coverage in
`tests/test_subscription_usage.py`, `tests/test_account_login.py`, `tests/test_quota_fallback.py`,
`tests/selftest_ui.sh`, and the Herdr app mod tests (`tests/herdr_app/test_shoal_*.mjs`).
