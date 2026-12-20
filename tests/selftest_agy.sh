#!/usr/bin/env bash
# Google Antigravity selftest (shoal/agy_harness.py): the exec-per-wake harness. Everything runs against a STUB
# `agy` (a python script that records its argv, environment and cwd, writes a synthetic transcript, and prints
# `stream-json` events matching the real CLI), so no network, no account and no install is needed.
#
# Covered: a conversation's first turn (conversation_id from the first event, flags, model/effort resolution,
# environment cleanup: no GEMINI_API_KEY, no Claude session identity, auto-update off), lock hard-linking into
# the conversation's own state directory, resume turns (--conversation, never -c), run lock (a second send
# refused, free after), interrupted turns (no result event), SUCCESS with a denied action, SUCCESS with an
# empty response, quota stop, signed-out stop, harmless keyring stderr filtering, context token reading from
# transcript and run.jsonl, attached interactive client (distinct from headless -p), viewer argv and agy-tail,
# and pruning via `agy conversations clean --yes`.
set -uo pipefail
TESTD="$(cd "$(dirname "$0")" && pwd)"
SHOALD="$(cd "$TESTD/../shoal" && pwd)"
. "$TESTD/selftest_lib.sh"
S="${1:-${TMPDIR:-/tmp}/shoal-agy-selftest-$$}"
exec 9>"/tmp/shoal-selftest-agy.lock"; flock -w 600 9 || { echo "SELFTEST FAIL: another agy selftest holds the lock" >&2; exit 1; }
rm -rf "$S"; mkdir -p "$S"
trap 'shoal_scratch_exit $? "$S"' EXIT
shoal_test_setup "$S"
export XDG_RUNTIME_DIR="$S/run"; mkdir -p "$S/run"; chmod 700 "$S/run"  # never write live signin.json or usage cache
export SHOAL_AGY_STATE="$S/agy-state" SHOAL_AGY_DATA="$S/agy-data" FAKE_AGY_LOG="$S/agy-calls.jsonl"
H="python3 $SHOALD/cli.py"; export SHOALD PYTHONPATH="$SHOALD"
fail() { echo "SELFTEST FAIL: $*" >&2; exit 1; }

cat > "$S/agy" <<'PY'
#!/usr/bin/env python3
import json, os, shutil, sys, time, uuid
a = sys.argv[1:]
data_dir = os.environ["SHOAL_AGY_DATA"]
open(os.environ["FAKE_AGY_LOG"], "a").write(json.dumps({
    "argv": a,
    "gemini_key": os.environ.get("GEMINI_API_KEY"),
    "no_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
    "compact": os.environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE"),
    "ssh": {k: os.environ[k] for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in os.environ},
    "claude": [k for k in os.environ if k.startswith("CLAUDE_CODE_") or k == "CLAUDECODE"],
    "cwd": os.getcwd(),
}) + "\n")

if a[:2] == ["login", "--status"]:
    if os.environ.get("FAKE_AGY_SIGNED_OUT"):
        sys.stderr.write("W1219 18:00:00.000000 1 composite_token_storage.go:905] Failed to load stored token from keyring, falling back to file: locked\n")
        print("Error: not signed in; run 'agy login' to sign in")
        sys.exit(1)
    sys.stderr.write("W1219 18:00:00.000000 1 composite_token_storage.go:905] Failed to load stored token from keyring, falling back to file: locked\n")
    print("Signed in as test@example.com (Google OAuth).")
    sys.exit(0)

if a[:2] == ["usage", "--json"]:
    if os.environ.get("FAKE_AGY_SIGNED_OUT"):
        sys.stderr.write("Error: Please sign in to view account usage.\n")
        sys.exit(1)
    if os.environ.get("FAKE_AGY_NET_ERR"):
        sys.stderr.write("Error: dial tcp: i/o timeout\n")
        sys.exit(1)
    tok = os.path.join(data_dir, "antigravity-oauth-token-unified")
    os.makedirs(data_dir, exist_ok=True)
    open(tok, "w").write(json.dumps({"token": {"expiry": "2099-01-01T00:00:00.123456789Z"}}))
    print(json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.95, "reset_time": "2099-01-07T00:00:00Z"},
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.90, "reset_time": "2099-01-01T05:00:00Z"},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0},
            ]},
        ]}},
    }))
    sys.exit(0)

if a[:2] == ["conversations", "clean"]:
    cid = a[-1]
    shutil.rmtree(os.path.join(data_dir, "brain", cid), ignore_errors=True)
    for ext in (".db", ".pb"):
        cp = os.path.join(data_dir, "conversations", f"{cid}{ext}")
        if os.path.exists(cp):
            os.unlink(cp)
    print(f"cleaned {cid}")
    sys.exit(0)

prompt = ""
cid = ""
model = ""
input_fmt = ""
i = 0
while i < len(a):
    if a[i].startswith("-p="):
        prompt = a[i][3:]
    elif a[i] == "-p" and i + 1 < len(a):
        prompt = a[i + 1]; i += 1
    elif a[i] == "--input-format" and i + 1 < len(a):
        input_fmt = a[i + 1]; i += 1
    elif a[i].startswith("--input-format="):
        input_fmt = a[i].split("=", 1)[1]
    elif a[i] == "--conversation" and i + 1 < len(a):
        cid = a[i + 1]; i += 1
    elif a[i] == "--model" and i + 1 < len(a):
        model = a[i + 1]; i += 1
    i += 1
if input_fmt == "stream-json":
    raw_in = sys.stdin.read()
    lines_in = [ln for ln in raw_in.splitlines() if ln.strip()]
    assert len(lines_in) == 1, f"expected 1 NDJSON line on stdin, got {len(lines_in)}"
    msg = json.loads(lines_in[0])
    assert msg.get("event") == "user", msg
    prompt = str((msg.get("message") or {}).get("content") or "")

mode = os.environ.get("FAKE_AGY_MODE", "ok")
if mode == "keyring_warn":
    sys.stderr.write("W1219 18:00:00.000000 1 composite_token_storage.go:905] Failed to load stored token from keyring, falling back to file: locked\n")
if mode == "no_init":
    sys.stderr.write("Error: not signed in; run 'agy login' to sign in\n")
    sys.exit(1)

if not cid:
    cid = os.environ.get("FAKE_AGY_CID") or str(uuid.uuid4())

def ev(o):
    print(json.dumps(o), flush=True)

ev({"event": "init", "conversation_id": cid, "init": {"model": model or "gemini-helium-low", "cwd": os.getcwd(), "permission_mode": "always-proceed"}})
time.sleep(float(os.environ.get("FAKE_AGY_SLEEP", "0")))
ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 0, "state": "DONE", "step_type": "user_input"}})

if mode == "interrupted":
    sys.exit(137)

if mode == "denied_step":
    ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 1, "state": "ERROR", "step_type": "tool", "tool_name": "run_command", "error": {"type": "permission_denied", "message": "tool blocked"}}})
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "Could not run command."}})
    sys.exit(0)

if mode == "denied_result":
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "Could not write.", "denied_actions": [{"tool_name": "write_file", "reason": "headless auto-denied"}]}})
    sys.exit(0)

if mode == "denied_stderr":
    sys.stderr.write("the run_command tool(s) required approval that headless mode cannot prompt for, so they were auto-denied. Settings allow-rules do not apply; re-run with --dangerously-skip-permissions to auto-approve all tools.\n")
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok"}})
    sys.exit(0)

if mode == "denied_stderr_buried":
    sys.stderr.write("the run_command tool(s) required approval that headless mode cannot prompt for, so they were auto-denied.\n")
    sys.stderr.write(("subsequent diagnostic stderr line\n") * 200)
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok"}})
    sys.exit(0)

if mode == "lone_hint_stderr":
    sys.stderr.write("Add an allow-rule under permissions.allow in settings.json\n")
    sys.stderr.write("re-run with --dangerously-skip-permissions to auto-approve all tools\n")
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok"}})
    sys.exit(0)

if mode == "denied_cannot_ask":
    ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 1, "state": "ERROR", "step_type": "tool", "tool_name": "run_command", "error": {"type": "tool_error", "message": "run_command was denied automatically: this session cannot ask a user for approval"}}})
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "Could not run command."}})
    sys.exit(0)

if mode == "cmd_perm_denied":
    # Ordinary failed shell command whose output, error message, and stderr say Permission denied / Operation not permitted
    ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 1, "state": "ERROR", "step_type": "tool", "tool_name": "run_command", "error": {"type": "command_error", "message": "Operation not permitted"}, "tool_info": {"name": "run_command", "output": "cat: /root/secret: Permission denied\nssh: Permission denied (publickey)\n"}}})
    sys.stderr.write("Permission denied\n")
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "Handled the failed command and finished."}})
    sys.exit(0)

if mode == "canceled":
    ev({"event": "result", "result": {"conversation_id": cid, "status": "CANCELED", "error": {"type": "user_canceled", "message": "turn canceled"}}})
    sys.exit(0)

if mode == "empty":
    ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "   \n"}})
    sys.exit(0)

if mode == "quota":
    msg = os.environ.get("FAKE_AGY_MSG", "You have reached your 5-hour limit. Try again in 2 hours 10 minutes.")
    ev({"event": "result", "result": {"conversation_id": cid, "status": "ERROR", "error": msg}})
    sys.stderr.write(msg + "\n")
    sys.exit(1)

if mode == "signed_out":
    msg = "Error: not signed in; run 'agy login' to sign in"
    ev({"event": "result", "result": {"conversation_id": cid, "status": "ERROR", "error": msg}})
    sys.stderr.write(msg + "\n")
    sys.exit(1)

inp = int(os.environ.get("FAKE_AGY_IN", "2400"))
cr = int(os.environ.get("FAKE_AGY_CR", "13600"))
# Write synthetic transcript and conversation file
logs_dir = os.path.join(data_dir, "brain", cid, ".system_generated", "logs")
os.makedirs(logs_dir, exist_ok=True)
os.makedirs(os.path.join(data_dir, "conversations"), exist_ok=True)
open(os.path.join(data_dir, "conversations", f"{cid}.db"), "ab").write(b"db")
with open(os.path.join(logs_dir, "transcript.jsonl"), "a") as tf:
    tf.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                         "created_at": "2026-12-20T02:00:00Z", "content": prompt}) + "\n")
    tf.write(json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                         "created_at": "2026-12-20T02:00:01Z", "model": model or "gemini-helium-low",
                         "input_tokens": inp, "cache_read_tokens": cr, "output_tokens": 20,
                         "tool_calls": [{"name": "run_command"}],
                         "content": "stub: " + prompt[:40]}) + "\n")

ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command"}})
ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 2, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "stub: " + prompt[:40]}})
ev({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 2, "state": "DONE", "step_type": "agent_response", "text_delta": "\n", "usage": {"input_tokens": inp, "cache_read_tokens": cr, "output_tokens": 20}}})
ev({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "stub: " + prompt[:40] + "\n", "num_turns": 1, "usage": {"input_tokens": inp * 5, "cache_read_tokens": cr, "output_tokens": 20}}})
PY
chmod +x "$S/agy"
export SHOAL_AGY_BIN="$S/agy"
mkdir -p "$S/ws"

echo "== 1 model/effort resolution (no --effort flag)"
python3 - <<'PY' || fail "model resolution"
import os, sys
sys.path.insert(0, os.environ["SHOALD"])
import agy_harness as agy
assert agy.resolve_model("gemini-helium-xhigh", "xhigh") == "gemini-helium-xhigh"
assert agy.resolve_model("gemini-helium", "xhigh") == "gemini-helium-xhigh"
assert agy.resolve_model("gemini-helium-high", "xhigh") == "gemini-helium-xhigh"
assert agy.resolve_model("gemini-helium-xhigh@xhigh", "") == "gemini-helium-xhigh"
assert agy.resolve_model("gemini-4-neon@high", "") == "gemini-4-neon-high"
assert agy.resolve_model("gemini-pro-orchestrator", "high") == "gemini-pro-orchestrator"
assert agy.resolve_model("", "high") == ""
assert not hasattr(agy, "_is_print_argv"), "_is_print_argv alias should be removed"
# Headless argv detection: only -p/--print/--prompt, --input-format stream-json, --output-format stream-json|json
assert agy.is_headless_argv(["-p", "hi"])
assert agy.is_headless_argv(["--print=hi"])
assert agy.is_headless_argv(["--prompt", "hi"])
assert agy.is_headless_argv(["--input-format", "stream-json"])
assert agy.is_headless_argv(["--input-format=stream-json"])
assert agy.is_headless_argv(["--output-format", "stream-json"])
assert agy.is_headless_argv(["--output-format=stream-json"])
assert agy.is_headless_argv(["--output-format", "json"])
assert agy.is_headless_argv(["--output-format=json"])
assert not agy.is_headless_argv(["--conversation", "abc", "--input-format=text"])
assert not agy.is_headless_argv(["--conversation", "abc", "--input-format", "text"])
assert not agy.is_headless_argv(["--conversation", "abc", "--output-format", "text"])
assert not agy.is_headless_argv(["--conversation", "abc", "--output-format=text"])
assert not agy.is_headless_argv(["--conversation", "abc", "--input-format", "json"])
import detach
assert detach.client_form(["agy", "--conversation", "cid1", "--input-format=text"], "google", ("cid1",)) == "agy --conversation cid1"
assert detach.client_form(["agy", "--conversation", "cid1", "--output-format", "text"], "google", ("cid1",)) == "agy --conversation cid1"
assert detach.client_form(["agy", "--conversation", "cid1", "--output-format=json"], "google", ("cid1",)) == ""
print("model resolution ok")
PY

echo "== 2 first turn: conversation id from init event, flags, env, lock, transcript context"
SSH_CONNECTION="1.2.3.4 1 5.6.7.8 22" SSH_CLIENT="1.2.3.4 1 22" SSH_TTY="/dev/pts/0" \
GEMINI_API_KEY=SECRET CLAUDE_CODE_SESSION_ID=abc12345 CLAUDECODE=1 FAKE_AGY_SLEEP=1 FAKE_AGY_MODE=keyring_warn \
python3 - "$S" <<'PY' || fail "first turn"
import json, os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
S = sys.argv[1]
import accounts, agy_harness as agy
assert accounts.signin_path().startswith(S + "/run/"), f"signin_path must stay inside scratch: {accounts.signin_path()}"
cid = agy.create_session(S + "/ws", "the first brief", model="gemini-helium", effort="xhigh")
assert agy.UUID_RE.match(cid), cid
open(S + "/cid1", "w").write(cid)
assert agy.busy(cid), "must read busy while first turn still runs"
for _ in range(100):
    if not agy.busy(cid):
        break
    time.sleep(0.1)
assert not agy.busy(cid), "still busy"
last = agy.last_run(cid)
assert last.get("terminal") == "completed" and last.get("rc") == 0, last
assert last.get("error") == "", f"keyring warning leaked into error: {last}"
assert "stub: the first brief" in last["text"], last
call = [json.loads(l) for l in open(S + "/agy-calls.jsonl")][0]
a = call["argv"]
assert "--input-format" in a and a[a.index("--input-format") + 1] == "stream-json", a
assert "--output-format" in a and a[a.index("--output-format") + 1] == "stream-json", a
assert "--dangerously-skip-permissions" in a, a
assert "--effort" not in a, f"must never pass --effort: {a}"
assert "-c" not in a and "--continue" not in a, a
assert "--model" in a and a[a.index("--model") + 1] == "gemini-helium-xhigh", a
assert not any("the first brief" in x or x.startswith("-p") for x in a), f"prompt must stay off argv: {a}"
assert call["gemini_key"] is None, "GEMINI_API_KEY leaked into turn"
assert call["ssh"] == {}, f"SSH vars leaked into turn: {call['ssh']}"
assert call["no_update"] == "true", call
assert call["claude"] == [], "Claude session identity leaked into turn"
# Watcher, interactive client, and account overlay ordering (API key dropped AFTER account overlay)
tenv = agy.turn_env()
for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY"):
    assert k not in tenv, (k, tenv)
assert tenv.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", tenv
acct_cfg = os.path.join(S, "acct-order.toml")
open(acct_cfg, "w").write(f'[accounts.google-2]\nprovider = "google"\nenv = {{ HOME = "{S}/g2", GEMINI_API_KEY = "FROM_ACCT" }}\n')
old_cfg = os.environ.get("SHOAL_CONFIG")
os.environ["SHOAL_CONFIG"] = acct_cfg
try:
    e2 = agy.turn_env(account="google-2")
    assert e2.get("HOME") == f"{S}/g2" and "GEMINI_API_KEY" not in e2, e2
    os.environ["SHOAL_AGY_ALLOW_API_KEY"] = "1"
    e2_allow = agy.turn_env(account="google-2")
    assert e2_allow.get("GEMINI_API_KEY") == "FROM_ACCT", e2_allow
finally:
    os.environ.pop("SHOAL_AGY_ALLOW_API_KEY", None)
    os.environ["SHOAL_CONFIG"] = old_cfg
assert agy.context_tokens(cid) == 16000, f"expected 2400+13600=16000 (not cumulative result), got {agy.context_tokens(cid)}"
print("first turn ok")
PY

echo "== 3 resume turn, run lock, second send refused, status line and messages"
FAKE_AGY_SLEEP=1.5 python3 - "$S" "$(cat "$S/cid1")" <<'PY' || fail "resume and lock"
import json, os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
import agy_harness as agy
S, cid = sys.argv[1], sys.argv[2]
agy.start_run(cid, S + "/ws", "-leading-dash prompt", model="gemini-helium-low")
assert agy.busy(cid), "busy from the instant start_run returns"
try:
    agy.start_run(cid, S + "/ws", "third")
    raise SystemExit("second send must be refused while a turn runs")
except agy.BusyError:
    pass
assert "status:busy" in agy.status_line(cid), agy.status_line(cid)
for _ in range(100):
    if not agy.busy(cid):
        break
    time.sleep(0.1)
assert not agy.busy(cid)
calls = [json.loads(l) for l in open(S + "/agy-calls.jsonl")]
a = calls[-1]["argv"]
assert "--conversation" in a and a[a.index("--conversation") + 1] == cid, a
assert "--input-format" in a and a[a.index("--input-format") + 1] == "stream-json", a
assert not any("-leading-dash prompt" in x for x in a), f"prompt must stay off argv: {a}"
assert "status:idle" in agy.status_line(cid) and "last:completed" in agy.status_line(cid)
assert "stub: -leading-dash prompt" in agy.messages(cid, 5), agy.messages(cid, 5)
# Prompts larger than Linux's 128 KiB single-argument limit succeed over stream-json stdin
big_prompt = "BIG-" + ("x" * 160000)
agy.start_run(cid, S + "/ws", big_prompt, model="gemini-helium-low")
for _ in range(100):
    if not agy.busy(cid):
        break
    time.sleep(0.1)
last_big = agy.last_run(cid)
assert last_big["terminal"] == "completed" and last_big["rc"] == 0 and "stub: BIG-" in last_big["text"], last_big
print("resume and lock ok")
PY

echo "== 4 error cases: interrupted, denied action (step and stderr), empty response, quota stop, signed-out stop"
python3 - "$S" "$(cat "$S/cid1")" <<'PY' || fail "error cases"
import os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
import accounts, agy_harness as agy
S, cid = sys.argv[1], sys.argv[2]
def run(mode, msg=""):
    os.environ["FAKE_AGY_MODE"] = mode
    if msg:
        os.environ["FAKE_AGY_MSG"] = msg
    else:
        os.environ.pop("FAKE_AGY_MSG", None)
    agy.start_run(cid, S + "/ws", "x")
    for _ in range(100):
        if not agy.busy(cid):
            break
        time.sleep(0.1)
    os.environ.pop("FAKE_AGY_MODE", None)
    return agy.last_run(cid)

# Interrupted (no result event)
last = run("interrupted")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "interrupted" in (last.get("reason") or "").lower(), last

# Ordinary failed tool command saying "Permission denied" / "Operation not permitted" in a SUCCESS turn -> completed
last = run("cmd_perm_denied")
assert last["terminal"] == "completed" and last["rc"] == 0, f"ordinary Permission denied must not fail turn: {last}"

# SUCCESS with structured denied tool step -> failed
last = run("denied_step")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "denied" in (last.get("reason") or "").lower(), last

# SUCCESS with result.denied_actions -> failed
last = run("denied_result")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "write_file" in (last.get("reason") or ""), last

# SUCCESS with CLI's headless auto-denial notice on stderr -> failed
last = run("denied_stderr")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "denied" in (last.get("reason") or "").lower(), last

# Real auto-denial notice buried before > 2 KB of further stderr -> still failed
last = run("denied_stderr_buried")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "denied" in (last.get("reason") or "").lower(), last

# Lone hint lines on stderr without the auto-denial clause -> must NOT fail a SUCCESS turn
last = run("lone_hint_stderr")
assert last["terminal"] == "completed" and last["rc"] == 0, f"lone hint line failed turn: {last}"

# Structured step error whose message says the CLI cannot ask a user for approval -> failed
last = run("denied_cannot_ask")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "cannot ask a user for approval" in (last.get("reason") or "").lower(), last

# Non-SUCCESS terminal status (CANCELED) with structured error object -> failed with clean reason
last = run("canceled")
assert last["terminal"] == "failed" and "turn canceled" in (last.get("reason") or ""), last

# SUCCESS with empty response -> failed
last = run("empty")
assert last["terminal"] == "failed" and last["rc"] != 0, last
assert "empty" in (last.get("reason") or "").lower(), last

# Quota stop
last = run("quota", "You have reached your 5-hour limit. Try again in 2 hours 10 minutes.")
assert last["terminal"] == "failed", last
assert "2 hours" in agy.quota_hint(cid), agy.quota_hint(cid)

# Signed-out stop (also records signin failure in accounts)
last = run("signed_out")
assert last["terminal"] == "failed", last
assert agy.quota_hint(cid) == "", agy.quota_hint(cid)
assert "not signed in" in agy.signed_out_hint(cid).lower(), agy.signed_out_hint(cid)
assert accounts.signed_out("google"), "signed-out turn must record sign-in failure"
print("error cases ok")
PY

echo "== 5 attached interactive client holds conversation (headless -p and stream-json do not), runner exits 75"
cat > "$S/agy-client" <<'PY'
#!/usr/bin/env python3
import time
time.sleep(60)
PY
mkdir -p "$S/bin"; cp "$S/agy-client" "$S/bin/agy"; chmod +x "$S/bin/agy"
SIDA=01a00000-0000-4000-8000-00000000aaaa
"$S/bin/agy" -p="headless" --conversation "$SIDA" & HEADLESS_PID=$!
sleep 0.3
python3 - "$SIDA" <<'PY' || { kill $HEADLESS_PID 2>/dev/null; fail "headless -p must not count as attached"; }
import os, sys
sys.path.insert(0, os.environ["SHOALD"])
import agy_harness as agy
assert not agy.attached_client(sys.argv[1]), "headless -p counted as attached client"
PY
kill $HEADLESS_PID 2>/dev/null; wait $HEADLESS_PID 2>/dev/null

"$S/bin/agy" --input-format stream-json --output-format stream-json --conversation "$SIDA" & HEADLESS2_PID=$!
sleep 0.3
python3 - "$SIDA" <<'PY' || { kill $HEADLESS2_PID 2>/dev/null; fail "headless stream-json must not count as attached"; }
import os, sys
sys.path.insert(0, os.environ["SHOALD"])
import agy_harness as agy
assert not agy.attached_client(sys.argv[1]), "headless stream-json counted as attached client"
PY
kill $HEADLESS2_PID 2>/dev/null; wait $HEADLESS2_PID 2>/dev/null

"$S/bin/agy" --conversation "$SIDA" & CLI_PID=$!
sleep 0.4
python3 - "$S" "$SIDA" <<'PY' || { kill $CLI_PID 2>/dev/null; fail "attached client"; }
import os, sys
sys.path.insert(0, os.environ["SHOALD"])
import agy_harness as agy
sid = sys.argv[2]
assert agy.attached_client(sid), "interactive client not seen"
assert agy.busy(sid) and "attached" in agy.status_line(sid), agy.status_line(sid)
try:
    agy.start_run(sid, sys.argv[1] + "/ws", "x")
    raise SystemExit("turn started under attached client")
except agy.BusyError:
    pass
assert not agy.attached_client("01a00000-0000-4000-8000-00000000bbbb")
print("attached client ok")
PY
$H agy-run --key "$SIDA" --session "$SIDA" --dir "$S/ws" --prompt-file "$S/agy-calls.jsonl" >/dev/null 2>&1; [ $? = 75 ] || { kill $CLI_PID; fail "runner must exit 75 under an attached client"; }
kill $CLI_PID 2>/dev/null; wait $CLI_PID 2>/dev/null

echo "== 6 viewer argv, agy-tail, no-init failure, list and prune"
OUT=$($H agy-tail --session "$(cat "$S/cid1")" --once 2>&1)
grep -q "stub: the first brief" <<<"$OUT" || fail "agy-tail missing output :: $OUT"
grep -q "\[tool:run_command\]" <<<"$OUT" || fail "agy-tail missing tool name :: $OUT"
python3 - "$S" "$(cat "$S/cid1")" <<'PY' || fail "viewer, no-init and prune"
import os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
import agy_harness as agy
S, cid = sys.argv[1], sys.argv[2]
argv = agy.view_argv(cid, model="gemini-helium", effort="xhigh")
assert "--conversation" in argv and cid in argv and "gemini-helium-xhigh" in argv and "--effort" not in argv, argv
assert "--remote-control" in argv, argv
assert "--remote-control" not in agy.run_argv(cid, S + "/ws", model="gemini-helium", effort="xhigh")
os.environ["SHOAL_AGY_REMOTE_CONTROL"] = "0"
try:
    assert "--remote-control" not in agy.view_argv(cid, model="gemini-helium", effort="xhigh")
finally:
    os.environ.pop("SHOAL_AGY_REMOTE_CONTROL", None)
obs = agy.observer_argv(cid, model="gemini-helium", effort="xhigh")
assert "agy-tail" in obs and "--allow-interactive" in obs, obs
# presence/<cid>.lock held by another process (e.g. remote-control daemon) reads busy and holds wakes
import fcntl
pdir = os.path.join(S, "agy-data", "presence")
os.makedirs(pdir, exist_ok=True)
plock = os.path.join(pdir, f"{cid}.lock")
with open(plock, "a+") as pfh:
    fcntl.flock(pfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert agy.presence_held(cid) and agy.busy(cid)
    try:
        agy.start_run(cid, S + "/ws", "blocked")
        raise AssertionError("start_run must refuse when presence lock is held")
    except agy.BusyError:
        pass
assert not agy.presence_held(cid) and not agy.busy(cid)
listed = agy.list_conversations()
assert any(r["id"] == cid for r in listed), listed
did = agy.prune_conversation(cid)
assert "deleted" in did and not any(r["id"] == cid for r in agy.list_conversations()), (did, agy.list_conversations())
os.environ["FAKE_AGY_MODE"] = "no_init"
try:
    agy.create_session(S + "/ws", "x")
    raise SystemExit("expected failure when no init event")
except RuntimeError as exc:
    assert "not signed in" in str(exc).lower() or "conversation" in str(exc).lower(), exc
print("viewer, no-init and prune ok")
PY
echo "== 7 backends, roles, briefs, wakes, watch, compaction and skill homes"
python3 - "$S" <<'PY' || fail "backends/briefs/watch"
import json, os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
S = sys.argv[1]
import agy_harness as agy, backends, briefs, config, ledger_watch, roles

assert "google" in roles.ECOSYSTEMS and "google" in backends.ecosystems()
be = backends.get("google")
assert be.create("demo", S + "/ws", dry_run=True).startswith("gg_DRYRUN_")
cid = be.create("demo", S + "/ws", brief="backend brief", model="gemini-helium", effort="high")
assert agy.UUID_RE.match(cid), cid
for _ in range(100):
    if not agy.busy(cid):
        break
    time.sleep(0.1)
assert "status:idle" in be.status(cid, S + "/ws")
assert "stub: backend brief" in be.messages(cid, S + "/ws", 5)
argv, env = be.view_argv(cid, model="gemini-helium", effort="xhigh")
assert "--conversation" in argv and "gemini-helium-xhigh" in argv and env.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", (argv, env)
for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY"):
    assert k in env and env[k] is None, f"view_argv overlay must unset {k}: {env}"
sys.path.insert(0, os.path.join(os.environ["SHOALD"], "ui"))
import ui_view
cleaned = ui_view.clean_env(env, base={"SSH_CONNECTION": "1 2 3 4", "SSH_CLIENT": "1 2 3", "SSH_TTY": "/dev/pts/1",
                                       "GEMINI_API_KEY": "k", "KEEP": "yes"})
assert cleaned.get("KEEP") == "yes" and cleaned.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", cleaned
for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY"):
    assert k not in cleaned, (k, cleaned)
assert "would delete google conversation" in be.prune(cid, dry_run=True)

# Briefs: headless, no question tool, exec watcher, no background job wait
spec = roles.ShoalSpec(sid="t", dir=S + "/ws", features={"jobs": True},
                       roles=[roles.Role(slug="r1", ecosystem="google", title="R1", doc=S + "/ws/doc.md",
                                         model="gemini-helium-xhigh", effort="xhigh")])
b = briefs.brief_for(spec.roles[0], spec)
assert "HEADLESS TURNS (Google Antigravity)" in b and "`agy --input-format stream-json`" in b, b
assert "--wake exec:<your-session-id>" in b, b
assert "Never run `job wait`" in b, b
assert "you never prompt" in b, b

# ledger_watch fire passes model/effort on google wakes
ok = ledger_watch.fire(f"exec:{cid}", "wake prompt", S + "/ws", ecosystem="google",
                       model="gemini-helium", effort="medium")
assert ok
for _ in range(100):
    if not agy.busy(cid):
        break
    time.sleep(0.1)
calls = [json.loads(l) for l in open(S + "/agy-calls.jsonl")]
last_call = calls[-1]
assert "--model" in last_call["argv"] and "gemini-helium-medium" in last_call["argv"], last_call["argv"]
assert last_call["compact"] == "480K", last_call
assert ledger_watch.hold_reason(f"exec:{cid}", cid, "google", S + "/ws") == ""
assert ledger_watch.card_wrapper(["python3", "cli.py", "agy-tail", "--session", cid, "--allow-interactive"],
                                 sessions=(cid,)) == "agy-tail --allow-interactive"
assert ledger_watch.client_cmd(["/usr/local/bin/agy", "--conversation", cid]) == f"agy --conversation {cid}"

# skill_homes includes ~/.gemini/config/skills when present
ghome = os.path.join(S, "fake-home")
os.makedirs(os.path.join(ghome, ".gemini", "config", "skills"), exist_ok=True)
old_home, old_sh = os.environ.get("HOME"), os.environ.pop("SHOAL_SKILL_HOMES", None)
os.environ["HOME"] = ghome
try:
    homes = config.skill_homes()
    assert any(h.endswith("/.gemini/config/skills") for h in homes), homes
finally:
    if old_home is not None:
        os.environ["HOME"] = old_home
    if old_sh is not None:
        os.environ["SHOAL_SKILL_HOMES"] = old_sh
be.prune(cid)
print("backends/briefs/watch ok")
PY
echo "== 8 accounts, usage keepalive, sign-in watch (operator seat then maintainer) and plan units"
python3 - "$S" <<'PY' || fail "accounts and signin watch"
import json, os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
S = sys.argv[1]
import accounts, health, ledger, roles, subscription_usage as su

assert accounts.PLAN_UNITS["google"]["ultra"] == 125 and accounts.PLAN_UNITS["google"]["pro"] == 20
# Clean prior signin state from section 4
sp = accounts.signin_path()
if os.path.exists(sp):
    os.unlink(sp)

# Sign-in check (strips keyring warning), verify, quota read, and keepalive via `agy usage --json`
# Verify SSH vars are dropped on all of them, and auto-update is off on signin/verify/prune but ON on quota/keepalive
os.environ.pop("FAKE_AGY_SIGNED_OUT", None)
for k, v in (("SSH_CONNECTION", "1 2 3 4"), ("SSH_CLIENT", "1 2 3"), ("SSH_TTY", "/dev/pts/0"),
             ("GEMINI_API_KEY", "SECRET"), ("AGY_CLI_DISABLE_AUTO_UPDATE", "true")):
    os.environ[k] = v
try:
    before_n = len(open(S + "/agy-calls.jsonl").readlines())
    said = accounts.signin("google")
    assert "Signed in as test@example.com" in said and "composite_token_storage" not in said, said
    assert not accounts.signed_out("google")
    assert accounts.verify_signin("google") is True
    got_usage = su.google_read()
    assert got_usage.get("status") == "SUCCESS", got_usage
    ka = accounts.keepalive("google", min_hours=float("inf"))
    assert "ok" in ka or "refreshed" in ka, ka
    calls_8 = [json.loads(l) for l in open(S + "/agy-calls.jsonl").readlines()[before_n:]]
    assert len(calls_8) == 4, calls_8
    # [0]=signin, [1]=verify_signin -> auto-update off; [2]=google_read, [3]=keepalive -> auto-update ON
    for c in calls_8:
        assert c["ssh"] == {} and c["gemini_key"] is None, c
    assert calls_8[0]["no_update"] == "true" and calls_8[1]["no_update"] == "true", calls_8[:2]
    assert calls_8[2]["no_update"] is None and calls_8[3]["no_update"] is None, calls_8[2:]
finally:
    for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY", "AGY_CLI_DISABLE_AUTO_UPDATE"):
        os.environ.pop(k, None)
assert accounts.token_hours("google") > 1000, accounts.token_hours("google")
since = accounts.signin_since("google")
assert since is not None and "signed in" in accounts.signin_age_text("google"), (since, accounts.signin_age_text("google"))
# Second immediate keepalive skips cleanly (fresh within interval)
assert accounts.keepalive("google").startswith("fresh "), accounts.keepalive("google")

# Setup scratch ledger/spec for sign-in watch checks
import subprocess
lroot = os.path.join(S, "watch-ledger")
os.makedirs(os.path.join(lroot, "shoals", "sw1", "ledger"), exist_ok=True)
subprocess.run(["git", "init", "-q"], cwd=lroot, check=True)
subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=lroot, check=True)
subprocess.run(["git", "config", "user.name", "Test"], cwd=lroot, check=True)
spec = roles.ShoalSpec(sid="sw1", dir=S + "/ws", ledger={"dir": lroot},
                       features={"health": {"operator_page_min": 5}},
                       roles=[roles.Role(slug="r1", ecosystem="google", title="R1", session="11111111-1111-4111-8111-111111111111")])
spec_path = os.path.join(lroot, "shoals", "sw1", "shoal.json")
spec.save(spec_path)
cfg_path = os.path.join(S, "watch-host.toml")
open(cfg_path, "w").write('server = "testhost"\n[offline]\noperator_seats = ["op-seat"]\n')
old_cfg = os.environ.get("SHOAL_CONFIG")
os.environ["SHOAL_CONFIG"] = cfg_path
state = {}
user_pages = []
orig_deliver = health.deliver_page
health.deliver_page = lambda sp_, txt: user_pages.append(txt) or "test-channel"
try:
    # Single non-sign-out probe failure (network error): NOT signed out, NOT paged, count kept in same record
    os.environ["FAKE_AGY_NET_ERR"] = "1"
    ka_net1 = accounts.keepalive("google", min_hours=float("inf"))
    assert "refresh failed" in ka_net1 and "1st failure" in ka_net1, ka_net1
    assert not accounts.signed_out("google"), "one failed probe must not mark signed out"
    rec1 = json.load(open(sp))["google/"]
    assert rec1.get("probe_failures") == 1 and rec1.get("ok") is True and rec1.get("signed_in_at") == since, rec1
    assert health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path) == []

    # A success resets the consecutive failure count back to 0
    os.environ.pop("FAKE_AGY_NET_ERR", None)
    ka_ok = accounts.keepalive("google")  # pending_retry ensures it probes even within interval
    assert "ok" in ka_ok or "refreshed" in ka_ok, ka_ok
    assert not json.load(open(sp))["google/"].get("probe_failures")

    # Two consecutive non-sign-out failures -> failure noted and paged as "refresh failed", NOT "signed out"
    os.environ["FAKE_AGY_NET_ERR"] = "1"
    accounts.keepalive("google", min_hours=float("inf"))
    assert not accounts.signed_out("google"), "first failure after reset must still not mark failed"
    ka_net2 = accounts.keepalive("google")  # 2nd in a row
    assert "refresh failed" in ka_net2 and "2 consecutive" in ka_net2, ka_net2
    assert accounts.signed_out("google"), "2nd consecutive failure must mark account unavailable"
    assert accounts.signin_since("google") == since, "signed_in_at must persist across refresh failure"
    ch_rf = health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path)
    assert len(ch_rf) == 1 and "page seat op-seat" in ch_rf[0], ch_rf
    led = ledger.Ledger("sw1", root=lroot, sync=False)
    view = ledger.View(led, spec)
    rf_msgs = [m for m in view.msgs if m.get("to") == "ext:op-seat"]
    assert len(rf_msgs) == 1 and "refresh failed" in rf_msgs[-1]["text"] and "signed out" not in rf_msgs[-1]["text"].lower(), rf_msgs[-1]["text"]
    # Deduped on repeat refresh_failed
    assert health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path) == []

    # Recovery after refresh_failed preserves signed_in_at (sign-in age)
    os.environ.pop("FAKE_AGY_NET_ERR", None)
    accounts.keepalive("google", min_hours=float("inf"))
    assert accounts.signin_since("google") == since, f"recovery after refresh_failed reset signed_in_at: {accounts.signin_since('google')} vs {since}"
    assert health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path) == []

    # Explicit sign-out AFTER a refresh_failed page (without recovering in between) must STILL page
    os.environ["FAKE_AGY_NET_ERR"] = "1"
    accounts.keepalive("google", min_hours=float("inf"))
    accounts.keepalive("google")
    assert len(health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path)) == 1
    os.environ.pop("FAKE_AGY_NET_ERR", None)
    os.environ["FAKE_AGY_SIGNED_OUT"] = "1"
    ka_fail = accounts.keepalive("google", min_hours=float("inf"))
    assert "not refreshed" in ka_fail and "agy login --no-browser" in ka_fail, ka_fail
    assert accounts.signed_out("google")
    assert accounts.signin_since("google") == since, "signed_in_at must persist across failure"

    # Provider-neutral sign-in watch: mails operator seat first, then escalates to maintainer
    ch = health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path)
    assert len(ch) == 1 and "page seat op-seat" in ch[0], ch
    # Episode id for signed_out keeps the old form (`<since>`) so upgrades do not re-page
    pages_doc = json.load(open(os.path.join(os.path.dirname(sp), "signin_paged.json")))
    assert pages_doc["google/"]["episode"] == f"{since:.0f}", pages_doc
    # Deduped on repeat
    assert health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path) == []

    # Network failure AFTER a recorded sign-out must NOT replace signed_out with refresh_failed
    os.environ.pop("FAKE_AGY_SIGNED_OUT", None)
    os.environ["FAKE_AGY_NET_ERR"] = "1"
    accounts.keepalive("google", min_hours=float("inf"))
    accounts.keepalive("google", min_hours=float("inf"))
    rec_after_net = json.load(open(sp))["google/"]
    assert rec_after_net.get("ok") is False and rec_after_net.get("kind") != "refresh_failed", rec_after_net
    assert "sign in" in (rec_after_net.get("why") or "").lower(), rec_after_net
    assert health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path) == []
    os.environ.pop("FAKE_AGY_NET_ERR", None)
    os.environ["FAKE_AGY_SIGNED_OUT"] = "1"

    # Check operator seat mail carries exact login command, "signed out", and sign-in age
    view = ledger.View(ledger.Ledger("sw1", root=lroot, sync=False), spec)
    op_msgs = [m for m in view.msgs if m.get("to") == "ext:op-seat"]
    assert len(op_msgs) == 3, op_msgs
    msg = op_msgs[-1]["text"]
    assert "signed out:" in msg and "shoal accounts login --account google" in msg and "agy login --no-browser" in msg, msg
    assert "signed in " in msg, msg
    # Age the operator page past operator_page_min -> escalates to maintainer
    state["operator_pages"][-1]["ts"] = "2020-01-01T00:00:00Z"
    esc = health.escalate_operator_pages(spec, view, state, set(), dry_run=False)
    assert len(esc) >= 1 and len(user_pages) >= 1, (esc, user_pages)
    assert "account google on testhost" in user_pages[-1], user_pages[-1]
    # Signing in again clears the paged episode
    os.environ.pop("FAKE_AGY_SIGNED_OUT", None)
    assert "ok" in accounts.keepalive("google", min_hours=float("inf")) or "refreshed" in accounts.keepalive("google", min_hours=float("inf"))
    assert health.signin_watch_pages(spec, state, dry_run=False, spec_path=spec_path) == []
finally:
    os.environ.pop("FAKE_AGY_NET_ERR", None)
    os.environ.pop("FAKE_AGY_SIGNED_OUT", None)
    health.deliver_page = orig_deliver
    if old_cfg is not None:
        os.environ["SHOAL_CONFIG"] = old_cfg
    else:
        os.environ.pop("SHOAL_CONFIG", None)
print("accounts and signin watch ok")
PY
echo "== 8b two quota groups: balancing reads only the group the model draws from (gemini vs 3p)"
python3 - "$S" <<'PY' || fail "two quota groups"
import os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
S = sys.argv[1]
import accounts

now = 1_800_000_000.0
def g_row(provider, gem_used, tp_used, tp_blocked=False):
    return {
        "provider": provider,
        "stale": False,
        "error": "",
        "rows": [
            {"bucket": "gemini", "plan": "Gemini Models", "windows": [
                {"name": "5h", "used_percent": gem_used, "resets_at": now + 3 * 3600, "minutes": 300},
                {"name": "week", "used_percent": gem_used, "resets_at": now + 5 * 86400, "minutes": 10080},
            ]},
            {"bucket": "3p", "plan": "Claude and GPT models", "blocked": tp_blocked, "windows": [
                {"name": "5h", "used_percent": tp_used, "resets_at": now + 3 * 3600, "minutes": 300},
                {"name": "week", "used_percent": tp_used, "resets_at": now + 5 * 86400, "minutes": 10080},
            ]},
        ],
    }

# Spent 3p group (100% / blocked) must NOT make a Gemini session (or default when no model is known) look out of quota
row = g_row("google", gem_used=10.0, tp_used=100.0, tp_blocked=True)
h_def, why_def = accounts.headroom(row, now)
assert h_def is not None and h_def > 0.5, (h_def, why_def)
assert accounts.near_limit(row, now) == "", accounts.near_limit(row, now)
assert accounts.room(row, now) > 0.8, accounts.room(row, now)

# Explicit Claude/GPT model on Google reads the 3p group instead
assert accounts.quota_bucket("google", "gemini-helium-xhigh") == "gemini"
assert accounts.quota_bucket("google", "claude-opus-5-5-high") == "3p"
assert accounts.quota_bucket("google", "gpt-6-luna") == "3p"
h_3p, why_3p = accounts.headroom(row, now, model="claude-opus-5-5-high")
assert h_3p == 0.0 and "3p" in why_3p, (h_3p, why_3p)
assert accounts.near_limit(row, now, model="claude-opus-5-5-high") != ""
assert accounts.room(row, now, model="gpt-6-luna") == 0.0

# Balancing across two Google accounts: default/Gemini role stays on google (3p spent, gemini fresh);
# 3p role leaves google for google-2 (where 3p is fresh)
cfg = os.path.join(S, "quota-groups.toml")
open(cfg, "w").write(f'[accounts.google-2]\nprovider = "google"\nenv = {{ HOME = "{S}/g2-q" }}\n')
old_cfg = os.environ.get("SHOAL_CONFIG")
os.environ["SHOAL_CONFIG"] = cfg
try:
    snap = [
        g_row("google", gem_used=10.0, tp_used=99.5),
        g_row("google-2", gem_used=10.0, tp_used=5.0),
    ]
    load = {("google", ""): 1, ("google", "google-2"): 1}
    assert accounts.balance_pick("google", "", load, True, ["google"], now, snap, model="gemini-helium-xhigh") is None
    pick_3p = accounts.balance_pick("google", "", load, True, ["google"], now, snap, model="claude-opus-5-5-high")
    assert pick_3p is not None and pick_3p[:2] == ("google", "google-2"), pick_3p

    # [provider_defaults.google] model = "claude-..." shifts the default group to 3p when role model is empty
    open(cfg, "a").write('\n[provider_defaults.google]\nmodel = "claude-opus-5-5-high"\n')
    assert accounts.quota_bucket("google") == "3p"
    assert accounts.near_limit(row, now) != ""
finally:
    os.environ["SHOAL_CONFIG"] = old_cfg

# Other providers (claude) remain unchanged: every bucket still binds
claude_row = {
    "provider": "claude",
    "stale": False,
    "error": "",
    "rows": [
        {"bucket": "claude", "windows": [{"name": "week", "used_percent": 10.0, "resets_at": now + 5 * 86400, "minutes": 10080}]},
        {"bucket": "opus", "windows": [{"name": "week", "used_percent": 99.0, "resets_at": now + 5 * 86400, "minutes": 10080}]},
    ],
}
assert accounts.quota_bucket("claude", "claude-opus-5-5") == ""
assert accounts.near_limit(claude_row, now) == "week 99% used"
assert accounts.headroom(claude_row, now)[0] == 0.0
print("two quota groups ok")
PY
echo "== 9 health, context/handover, park, detach, reconcile, role_time, prune, doctor, host_memory"
python3 - "$S" <<'PY' || fail "step 4 integrations"
import datetime, json, os, sys, time
sys.path.insert(0, os.environ["SHOALD"])
S = sys.argv[1]
import agy_harness as agy, context, detach, doctor, health, host_memory, park, prune, reconcile, role_time_adapters as rta, roles, upgrade

assert doctor.ECOSYSTEM_TOOLS["google"] == "agy"
assert "agy" in host_memory.CLIENTS
assert "selftest_agy.sh" in upgrade.SELFTESTS
assert "google" in prune.HARNESSES and prune.mode_for("google", False) == "purge"

# Create a synthetic Google conversation with transcript + tool_calls + high context
cid = "22222222-2222-4222-8222-222222222222"
logs_dir = os.path.join(S, "agy-data", "brain", cid, ".system_generated", "logs")
os.makedirs(logs_dir, exist_ok=True)
os.makedirs(os.path.join(S, "agy-data", "conversations"), exist_ok=True)
open(os.path.join(S, "agy-data", "conversations", f"{cid}.pb"), "wb").write(b"pbdata")
tr = os.path.join(logs_dir, "transcript.jsonl")
with open(tr, "w") as fh:
    fh.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                         "created_at": "2026-12-20T02:00:00Z", "content": "hi"}) + "\n")
    fh.write(json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                         "created_at": "2026-12-20T02:05:00Z", "model": "gemini-helium-xhigh",
                         "input_tokens": 20000, "cache_read_tokens": 310000, "output_tokens": 50,
                         "tool_calls": [{"name": "run_command"}, {"name": "read_file"}]}) + "\n")

role = roles.Role(slug="g1", ecosystem="google", title="G1", session=cid, model="gemini-helium-xhigh")
spec = roles.ShoalSpec(sid="s4", dir=S + "/ws", features={"health": {"context_restart_k": 300}}, roles=[role])

# Context gauge and compaction warning
assert context.tokens(role) == 330000, context.tokens(role)
assert context.over(spec, role) == (330, 300), context.over(spec, role)
assert context.compaction_k("google") == 480
spec_hi = roles.ShoalSpec(sid="s4", dir=S + "/ws", features={"health": {"context_restart_k": 500}}, roles=[role])
assert context.above_compaction(spec_hi) == ["g1 500k"], context.above_compaction(spec_hi)

# Health between-turns, park, role_time_adapters
assert health.session_between_turns(role, {}, S + "/ws") is True
assert park.session_held(role, S + "/ws") is False
assert park._session_active_min(role) is not None and park._session_active_min(role) < 5
native, _ms, errs = rta.probe_native(spec, [role])
assert not errs and native["g1"]["state"] in ("absent", "between"), (native, errs)

# Quorum re-arm of a Google watcher uses the provider environment (strips SSH_*, GEMINI_API_KEY, CLAUDE_CODE_*)
import backends as _be
captured_rearm = []
orig_spawn = _be.spawn_detached
_be.spawn_detached = lambda argv, **kw: captured_rearm.append((argv, kw.get("env") or {}))
for k, v in (("SSH_CONNECTION", "1 2 3 4"), ("SSH_CLIENT", "1 2 3"), ("SSH_TTY", "/dev/pts/0"),
             ("GEMINI_API_KEY", "SECRET"), ("CLAUDE_CODE_SESSION_ID", "leak")):
    os.environ[k] = v
    health._ENV[k] = v
try:
    rearm_msg = health.rearm_watcher(spec, role, {})
    assert "re-armed" in rearm_msg and len(captured_rearm) == 1, (rearm_msg, captured_rearm)
    renv = captured_rearm[0][1]
    for bad in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY", "CLAUDE_CODE_SESSION_ID"):
        assert bad not in renv, f"{bad} leaked into re-armed Google watcher"
    assert renv.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", renv.get("AGY_CLI_DISABLE_AUTO_UPDATE")
finally:
    _be.spawn_detached = orig_spawn
    for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "GEMINI_API_KEY", "CLAUDE_CODE_SESSION_ID"):
        os.environ.pop(k, None)
        health._ENV.pop(k, None)

# Detach matching (interactive vs headless -p / stream-json vs agy-tail)
assert detach.client_form(["agy", "--conversation", cid], "google", (cid,)) == f"agy --conversation {cid}"
assert detach.client_form(["/usr/bin/agy", "-r", cid], "google", (cid,)) == f"agy --conversation {cid}"
assert detach.client_form(["agy", f"--resume={cid}"], "google", (cid,)) == f"agy --conversation {cid}"
assert detach.client_form(["agy", "-p=hi", "--conversation", cid], "google", (cid,)) == ""
assert detach.client_form(["agy", "--input-format", "stream-json", "--output-format", "stream-json", "--conversation", cid], "google", (cid,)) == ""
assert detach.client_form(["agy", "--input-format=stream-json", "--conversation", cid], "google", (cid,)) == ""
assert detach.client_form(["python3", "cli.py", "agy-tail", "--session", cid], "google", (cid,)) == ""

# Reconcile transcript and tool_calls_since (created_at)
assert reconcile.transcript("google", cid) == tr
since = datetime.datetime(2026, 12, 20, 2, 1, 0, tzinfo=datetime.timezone.utc)
assert reconcile.tool_calls_since("google", tr, since) == 2

# Prune candidate discovery: both legacy .pb and current .db conversation files (including .db without brain/ dir)
cid_db = "33333333-3333-4333-8333-333333333333"
db_file = os.path.join(S, "agy-data", "conversations", f"{cid_db}.db")
open(db_file, "wb").write(b"d" * 4096)
old = time.time() - 200000
os.utime(tr, (old, old))
os.utime(os.path.join(S, "agy-data", "brain", cid), (old, old))
os.utime(os.path.join(S, "agy-data", "conversations", f"{cid}.pb"), (old, old))
os.utime(db_file, (old, old))
# Also check conversation_account finds a .db-only conversation in a declared second Google account
cid_acct_db = "44444444-4444-4444-8444-444444444444"
g2_conv = os.path.join(S, "g2-db-home", ".gemini", "antigravity-cli", "conversations")
os.makedirs(g2_conv, exist_ok=True)
open(os.path.join(g2_conv, f"{cid_acct_db}.db"), "wb").write(b"x" * 1024)
db_cfg = os.path.join(S, "db-acct.toml")
open(db_cfg, "w").write(f'[accounts.google-2]\nprovider = "google"\nenv = {{ HOME = "{S}/g2-db-home" }}\n')
old_cfg = os.environ.get("SHOAL_CONFIG")
os.environ["SHOAL_CONFIG"] = db_cfg
try:
    assert agy.conversation_account(cid_acct_db) == "google-2", agy.conversation_account(cid_acct_db)
    assert agy.conversation_account(cid) == "", agy.conversation_account(cid)
    listed_ids = {r["id"]: r for r in agy.list_conversations()}
    assert cid in listed_ids and cid_db in listed_ids and cid_acct_db in listed_ids, listed_ids.keys()
    assert listed_ids[cid_db]["db_path"] == db_file and listed_ids[cid]["pb_path"].endswith(".pb")
finally:
    os.environ["SHOAL_CONFIG"] = old_cfg
w = prune.World.__new__(prune.World)
w.origin = lambda name, ids: ("role", "s4", "g1", 1) if any(x in (cid, cid_db) for x in ids) else ("", "", "", 0)
w.wanted = lambda c: True
w.protected = lambda ids, name: ""
w.bound_to = lambda ids: 0
listed, cands = prune.google_candidates(w, min_age=3600)
by_id = {c.session: c for c in cands}
assert listed >= 2 and cid in by_id and cid_db in by_id, (listed, by_id)
assert by_id[cid].verdict == "prune" and by_id[cid_db].verdict == "prune"
assert by_id[cid_db].nbytes == 4096, f"expected .db size 4096, got {by_id[cid_db].nbytes}"
assert by_id[cid].nbytes >= len(b"pbdata") + os.path.getsize(tr), by_id[cid].nbytes
# daemon_status, doctor.google_daemons, health.google_daemon_checks, and ui_view observer/attach SSH stripping
sys.path.insert(0, os.path.join(os.environ["SHOALD"], "ui"))
import io
from contextlib import redirect_stdout
import ui_view
daemon_stub = os.path.join(S, "agy-daemon-stub")
open(daemon_stub, "w").write(f"""#!{sys.executable}
import os, sys
if sys.argv[1:3] == ["server", "status"]:
    mode = os.environ.get("FAKE_DAEMON", "ok")
    if mode == "stopped":
        print("Status: stopped")
        sys.exit(1)
    auth = "ok" if mode == "ok" else "not signed in"
    print("Status: running")
    print("Mode: remote-control")
    print("Auth: " + auth)
    print("Active turns: 0")
    sys.exit(0)
""")
os.chmod(daemon_stub, 0o700)
old_bin = os.environ.get("SHOAL_AGY_BIN")
old_fake = os.environ.pop("SHOAL_FAKE_SESSIONS", None)
os.environ["SHOAL_AGY_BIN"] = daemon_stub
os.environ["SSH_CONNECTION"] = "1.2.3.4 1 5.6.7.8 22"
try:
    os.environ["FAKE_DAEMON"] = "ok"
    assert agy.daemon_status()["running"] and agy.daemon_status()["signed_in"] is True
    os.environ["FAKE_DAEMON"] = "stopped"
    assert not agy.daemon_status()["running"]
    d = doctor.Doc()
    buf = io.StringIO()
    with redirect_stdout(buf):
        doctor.google_daemons(d)
    assert d.warns == 0 and d.fails == 0 and "INFO google daemon" in buf.getvalue(), buf.getvalue()
    sp_g = roles.ShoalSpec(sid="sd", dir=S + "/ws", roles=[roles.Role(slug="g1", ecosystem="google", session=cid)])
    gconds = health.google_daemon_checks(sp_g)
    assert len(gconds) == 1 and gconds[0]["condition"] == "google-daemon", gconds
    argv_obs, env_obs = ui_view.viewer("google", cid, observe=True)
    assert "agy-tail" in argv_obs and "SSH_CONNECTION" not in env_obs, (argv_obs, env_obs)
    argv_att, env_att = ui_view.viewer("google", cid, observe=False)
    assert "--remote-control" in argv_att and "SSH_CONNECTION" not in env_att, (argv_att, env_att)
finally:
    os.environ.pop("FAKE_DAEMON", None)
    os.environ.pop("SSH_CONNECTION", None)
    if old_fake is not None:
        os.environ["SHOAL_FAKE_SESSIONS"] = old_fake
    if old_bin is None:
        os.environ.pop("SHOAL_AGY_BIN", None)
    else:
        os.environ["SHOAL_AGY_BIN"] = old_bin

# Standalone seats: discovery (skipping subagents), states (idle/question/your-turn/dismissed/working),
# context gauge, watchdog activity, and app restart plan
import backends, sqlite3, ui_app, ui_herdr, handover, seat_watchdog
seat_xdg = os.path.join(S, "seat-xdg")
seat_herdr = os.path.join(S, "seat-herdr")
seat_led = os.path.join(S, "seat-ledgers")
os.makedirs(seat_led, exist_ok=True)
sub_cid = "44444444-4444-4444-8444-444444444444"
os.makedirs(os.path.join(S, "agy-data", "brain", sub_cid, ".system_generated", "logs"), exist_ok=True)
open(os.path.join(S, "agy-data", "conversations", f"{sub_cid}.db"), "wb").write(b"sub")
sdb = os.path.join(S, "agy-data", "conversation_summaries.db")
with sqlite3.connect(sdb) as scon:
    scon.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id text, title text, workspace_uris text, parent_conversation_id text, nesting_depth integer)")
    scon.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                 (cid, "Seat Title", json.dumps([f"file://{S}/ws"]), "", 0))
    scon.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                 (sub_cid, "Subagent", json.dumps([f"file://{S}/ws"]), cid, 1))
old_xdg = os.environ.get("XDG_CONFIG_HOME")
old_herdr = os.environ.get("HERDR_APP_HOME")
os.environ["XDG_CONFIG_HOME"] = seat_xdg
os.environ["HERDR_APP_HOME"] = seat_herdr
try:
    s_listed = backends.get("google").sessions()
    s_by_id = {x["session"]: x for x in s_listed}
    assert cid in s_by_id and sub_cid not in s_by_id, s_by_id
    assert s_by_id[cid]["label"] == "Seat Title" and s_by_id[cid]["cwd"] == f"{S}/ws", s_by_id[cid]
    ui_herdr.save_standalone([{"harness": "google", "session": cid, "label": "gseat", "cwd": f"{S}/ws", "model": "gemini-helium-low"}])
    pl = ui_app.plan([], seat_led, True)
    assert pl["programs"].get("gseat") == "google", pl["programs"]
    assert any(sp["kind"] == "standalone" and sp["name"] == "gseat" for sp in pl["spaces"]), pl["spaces"]
    se = ui_herdr.load_standalone(raw=True)[0]
    with open(tr, "a") as fh:
        fh.write(json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T03:00:05Z",
                             "input_tokens": 12000, "cache_read_tokens": 38000, "tool_calls": [{"name": "ask_question"}]}) + "\n")
    srep = ui_app.native_report("google", cid, "gseat", f"{S}/ws")
    assert ui_app.standalone_agent(srep, entry=se)[:2] == ("needs-you", "question"), srep
    assert ui_herdr.standalone_state(se, []) == ("QUESTION", "blocked")
    assert handover.context_k(se) == 50, handover.context_k(se)
    assert seat_watchdog.last_activity(se) is not None
    with open(tr, "a") as fh:
        fh.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T03:01:00Z",
                             "input_tokens": 15000, "cache_read_tokens": 45000, "content": "Done."}) + "\n")
    srep = ui_app.native_report("google", cid, "gseat", f"{S}/ws")
    assert ui_app.standalone_agent(srep, entry=se)[:2] == ("needs-you", "your-turn"), srep
    assert ui_app.cmd_seat_dismiss("gseat") == 0
    se = ui_herdr.load_standalone(raw=True)[0]
    assert ui_app.standalone_agent(srep, entry=se)[:2] == ("dismissed", "your-turn")
    with agy.exec_harness.acquire_lock(agy.sdir(cid, create=True), "test"):
        srep = ui_app.native_report("google", cid, "gseat", f"{S}/ws")
        assert ui_app.standalone_agent(srep, entry=se)[:2] == ("working", "working"), srep
finally:
    if old_xdg is None:
        os.environ.pop("XDG_CONFIG_HOME", None)
    else:
        os.environ["XDG_CONFIG_HOME"] = old_xdg
    if old_herdr is None:
        os.environ.pop("HERDR_APP_HOME", None)
    else:
        os.environ["HERDR_APP_HOME"] = old_herdr
print("step 4 integrations ok")
PY
python3 "$TESTD/test_agy_mcp_switch.py" || fail "on-demand MCP server switching for Google roles (tests/test_agy_mcp_switch.py)"
echo "SELFTEST AGY OK ($S)"
