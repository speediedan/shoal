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
- **Interactive observation and detach:** `shoal agy-tail --session <id>` follows `run.jsonl` read-only without taking
  the turn lock; interactive `agy --conversation <id>` is detected separately from headless turns (`-p` / `--print` /
  `--prompt` / `--input-format stream-json` / `--output-format stream-json|json`) by `agy_harness.attached_client` and
  `shoal detach`.

## State and environment

- Per-conversation scratch state: `/tmp/shoal-agy-<uid>/<conversation_id>/` (override `SHOAL_AGY_STATE`): `lock`,
  `run.jsonl`, `run.err`, `last.json`, `prompt-*.txt`, `runner.log`.
- `SHOAL_AGY_BIN` (default lookup: PATH, tool path, `~/.local/bin/agy`, looked up afresh on every turn),
  `SHOAL_AGY_DATA` (override `~/.gemini/antigravity-cli`), `SHOAL_AGY_ARGS` (extra flags on turns),
  `SHOAL_AGY_VIEW_ARGS` (override interactive flags), `SHOAL_AGY_MODEL` (default interactive model),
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
   `Paste the authorization code (or full callback URL) and press Enter:`.

## Tests

`tests/selftest_agy.sh` (stub `agy`, never calls the real CLI), plus Google coverage in
`tests/test_subscription_usage.py`, `tests/test_account_login.py`, and `tests/test_quota_fallback.py`.
