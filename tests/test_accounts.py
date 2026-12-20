#!/usr/bin/env python3
"""Hermetic proof of provider accounts (shoal/accounts.py): with none declared every path is the one it was; with a
second Claude account declared, listings, job records, transcripts, the daemon roster and usage are read from both
accounts' directories, every call on an existing job runs in the account that holds it, a new job starts in the account
it was made for, and the default account is reached even from inside the second account's session.

`claude` is a fake script first on PATH that answers from `$CLAUDE_CONFIG_DIR/fake-agents.json` and logs the account
each call ran in; HOME is a scratch directory, so the default account is `$HOME/.claude`. Synthetic ids only."""
from __future__ import annotations

import selftest_env  # noqa: F401
import json
import os
import subprocess
import sys
import tempfile

T = tempfile.mkdtemp(prefix="shoal-accounts-test-")
SHOALD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "shoal")
HOME = os.path.join(T, "home")
D1, D2 = os.path.join(HOME, ".claude"), os.path.join(HOME, ".claude-2")
CX1, CX2 = os.path.join(HOME, ".codex"), os.path.join(HOME, ".codex-2")
BIN, LOG = os.path.join(T, "bin"), os.path.join(T, "calls.log")
for d in (D1, D2, CX1, CX2, BIN, os.path.join(T, "xdg")):
    os.makedirs(d, exist_ok=True)

NONE_CFG = os.path.join(T, "none.toml")
TWO_CFG = os.path.join(T, "two.toml")
open(NONE_CFG, "w").write('server = "testhost"\n')
open(TWO_CFG, "w").write('server = "testhost"\n\n[accounts]\nselect = "balance"\n\n'
                         '[accounts.claude-2]\nprovider = "claude"\nenv = { CLAUDE_CONFIG_DIR = "~/.claude-2" }\n\n'
                         '[accounts.codex-b]\nprovider = "codex"\nenv = { CODEX_HOME = "~/.codex-2" }\nbadge = "b"\n')

with open(os.path.join(BIN, "claude"), "w") as fh:
    fh.write(f"""#!/bin/bash
echo "${{CLAUDE_CONFIG_DIR:-default}}|$*" >> {LOG}
d="${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}"
case "$1" in
  agents) cat "$d/fake-agents.json" ;;
  --bg) echo "backgrounded · ${{FAKE_NEW_ID:-feedf00d}}" ;;
  stop|rm|respawn|logs) echo "ok $1 $2" ;;
  auth) # the sign-in report reads the stored sign-in: it says signed in even for a login that cannot be renewed
      if [ -e "$d/logged-out" ]; then echo '{{"loggedIn": false}}'; else echo '{{"loggedIn": true, "subscriptionType": "max"}}'; fi ;;
  -p) if [ -e "$d/dead" ]; then # a login past its time limit (2026-12-01): the call fails at sign-in
        echo 'Failed to authenticate: this login reached its time limit and cannot be renewed. Run `claude auth login`' >&2
        exit 1
      fi
      # a headless call refreshes an expired token, as the real CLI does (and only then)
      python3 - "$d/.credentials.json" <<'PY'
import json, sys, time
p = sys.argv[1]
d = json.load(open(p))
o = d.setdefault("claudeAiOauth", {{}})
if o.get("expiresAt", 0) / 1000 - time.time() < 300:
    o["expiresAt"] = int((time.time() + 8 * 3600) * 1000)
    json.dump(d, open(p, "w"))
PY
      echo OK ;;
esac
""")
os.chmod(os.path.join(BIN, "claude"), 0o755)

os.environ.update(HOME=HOME, PATH=BIN + ":" + os.environ.get("PATH", ""), XDG_CONFIG_HOME=os.path.join(T, "xdg"),
                  XDG_RUNTIME_DIR=os.path.join(T, "run"), SHOAL_TOOL_PATH=BIN, SHOAL_CONFIG=NONE_CFG)
for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "SHOAL_CODEX_HOME", "SHOAL_FAKE_SESSIONS", "SHOAL_FAKE_ROSTER",
          "SHOAL_USAGE_CLAUDE_OAUTH_TOKEN"):
    os.environ.pop(k, None)
sys.path[:0] = [SHOALD, os.path.join(SHOALD, "ui")]

import accounts  # noqa: E402
import backends  # noqa: E402
import codex_harness  # noqa: E402
import config  # noqa: E402
import health  # noqa: E402
import subscription_usage  # noqa: E402
import ui_app  # noqa: E402
import ui_status  # noqa: E402
import ui_view  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402


def fail(msg: str) -> None:
    print(f"test_accounts FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def check(cond, msg: str) -> None:
    if not cond:
        fail(msg)


def use(cfg: str) -> None:
    os.environ["SHOAL_CONFIG"] = cfg


def calls() -> list[str]:
    try:
        return [ln.rstrip("\n") for ln in open(LOG)]
    except OSError:
        return []


def job(base: str, jid: str, name: str) -> str:
    conv = f"{jid}-0000-4000-8000-000000000000"
    os.makedirs(os.path.join(base, "jobs", jid), exist_ok=True)
    json.dump({"sessionId": conv, "name": name, "respawnFlags": ["-n", name, "--model", "m-test"]},
              open(os.path.join(base, "jobs", jid, "state.json"), "w"))
    os.makedirs(os.path.join(base, "projects", "-w"), exist_ok=True)
    open(os.path.join(base, "projects", "-w", f"{conv}.jsonl"), "w").write('{"type":"user"}\n')
    return conv


A1 = job(D1, "aaaa1111", "role-a")
B2 = job(D2, "bbbb2222", "role-b")
json.dump([{"id": "aaaa1111", "sessionId": A1, "name": "role-a", "pid": 11, "state": "working", "cwd": T}],
          open(os.path.join(D1, "fake-agents.json"), "w"))
json.dump([{"id": "bbbb2222", "sessionId": B2, "name": "role-b", "pid": 22, "state": "working", "cwd": T}],
          open(os.path.join(D2, "fake-agents.json"), "w"))
for d, jid in ((D1, "aaaa1111"), (D2, "bbbb2222")):
    os.makedirs(os.path.join(d, "daemon"), exist_ok=True)
# a flat map (older services), and the nested shape the service writes now ({proto, ..., workers: {job: ...}})
json.dump({"aaaa1111": {"pid": 1, "cliVersion": "9.9.9"}}, open(os.path.join(D1, "daemon", "roster.json"), "w"))
json.dump({"proto": 1, "supervisorPid": 5, "updatedAt": 1, "workers": {"bbbb2222": {"pid": 2, "cliVersion": "9.9.9"}}},
          open(os.path.join(D2, "daemon", "roster.json"), "w"))

# ---- 1. nothing declared: one account, the old paths and environment ---------------------------------------------
use(NONE_CFG)
check(accounts.of("claude") == [""] and not accounts.several("claude"), "no account declared reads as one")
check(backends.claude_env("") is backends._ENV, "with no account declared, a claude call gets the very same environment")
check(backends.claude_bases() == [D1] and backends.job_base("bbbb2222") == D1, "one Claude home, the default")
rows = backends.claude_agents()
check([r["id"] for r in rows] == ["aaaa1111"] and accounts.ROW_KEY not in rows[0], "the default listing, unlabeled")
check(calls() == ["default|agents --json"], f"one listing, in the default account: {calls()}")
check(backends.ClaudeBackend.view_argv(backends.ClaudeBackend(), A1)[1] == {"CLAUDE_CODE_ENABLE_AWAY_SUMMARY": "0"},
      "the attach environment is unchanged")
check(subscription_usage.account_key("claude-2") is None and not subscription_usage.known("claude-2"),
      "an undeclared account is not a usage provider")
try:
    accounts.normalize("claude", "claude-2")
    fail("an undeclared account was accepted")
except ValueError as exc:
    check("no account 'claude-2' is declared" in str(exc), f"the refusal names the account: {exc}")
check(accounts.normalize("claude", "claude") == "" and accounts.normalize("claude", "") == "", "the default is ''")

# ---- 2. claude-2 declared ------------------------------------------------------------------------------------------
use(TWO_CFG)
open(LOG, "w").close()
check(accounts.of("claude") == ["", "claude-2"] and accounts.several("claude"), "claude has two accounts")
check(accounts.normalize("claude", "claude-2") == "claude-2", "a declared account is accepted")
try:
    accounts.normalize("codex", "claude-2")
    fail("an account of another provider was accepted")
except ValueError as exc:
    check("is a claude account" in str(exc), f"refused as another provider's: {exc}")
check(accounts.badge("claude", "claude-2") == "2" and accounts.badge("codex", "codex-b") == "b", "badges")
check(accounts.setting("select") == "balance", "a scalar of [accounts] is a setting, not an account")
check([r["name"] for r in accounts.describe()] == ["claude", "claude-2", "codex", "codex-b"], "describe")

# the default account from inside the second account's session: its variable is dropped, not inherited
os.environ["CLAUDE_CONFIG_DIR"] = D2
check("CLAUDE_CONFIG_DIR" not in accounts.env("claude", ""), "the default drops another account's variable")
check(accounts.env("claude", "claude-2")["CLAUDE_CONFIG_DIR"] == D2, "the second account sets its own")
check(accounts.home("claude", "") == D1 and accounts.home("claude", "claude-2") == D2, "each account's home")
check(accounts.env_account("claude") == "claude-2", "the process's own account is recognized")
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(T, "elsewhere")  # an operator's own default directory is kept
check(accounts.env("claude", "")["CLAUDE_CONFIG_DIR"] == os.path.join(T, "elsewhere"), "a non-account variable stays")
os.environ["CLAUDE_CONFIG_DIR"] = D2

rows = backends.claude_agents(include_stopped=True)
check({r["id"]: r.get(accounts.ROW_KEY, "") for r in rows} == {"aaaa1111": "", "bbbb2222": "claude-2"},
      f"both accounts listed, the second's rows labeled: {rows}")
check(calls() == ["default|agents --json --all", f"{D2}|agents --json --all"], f"one listing per account: {calls()}")
check(backends.job_base("bbbb2222") == D2 and backends.job_base("aaaa1111") == D1, "a job's record is found in its account")
check(backends._state_of("bbbb2222").get("name") == "role-b", "the second account's job record reads")
check(backends.claude_original("bbbb2222") == B2, "its original conversation reads")
check(health.claude_transcript(B2).startswith(D2) and health.claude_transcript(A1).startswith(D1),
      "transcripts are found in their own account")
check(set(health.claude_roster()) == {"aaaa1111", "bbbb2222"}, "the rosters of both services merge")
busy = health.claude_busy()
check(B2 in busy and A1 in busy, f"health sees both accounts' sessions: {sorted(busy)}")
check(ui_status.claude_says({"id": "bbbb2222"}, B2) == "", "a seat's needs read from its account (none here)")
check(ui_view._job_state(ui_view.claude_jobs_dir(), "bbbb2222").get("name") == "role-b",
      "the viewer reads a second account's job from the host's jobs directory")

open(LOG, "w").close()
backends.ClaudeBackend.stop("bbbb2222")
backends.ClaudeBackend.stop("aaaa1111")
check(calls() == [f"{D2}|stop bbbb2222", "default|stop aaaa1111"], f"each stop runs in the job's account: {calls()}")

open(LOG, "w").close()
os.environ["FAKE_NEW_ID"] = "c0ffee22"
new = backends.get("claude", "claude-2").create("t", T, brief="hello", name="role-c")
check(new == "c0ffee22" and calls() == [f"{D2}|--bg -n role-c --autocompact 600000 hello"], f"a new job starts in its account: {calls()}")
open(LOG, "w").close()
backends.get("claude").create("t", T, brief="hi", name="role-d")
check(calls() == ["default|--bg -n role-d --autocompact 600000 hi"], f"the default account's new job drops the variable: {calls()}")

argv, extra = backends.ClaudeBackend().view_argv("bbbb2222")
check(argv[-1] == "bbbb2222" and extra.get("CLAUDE_CONFIG_DIR") == D2, f"an attach runs in the job's account: {extra}")
argv, extra = backends.ClaudeBackend().view_argv("aaaa1111")
check("CLAUDE_CONFIG_DIR" in extra and extra["CLAUDE_CONFIG_DIR"] is None, "a default attach unsets the variable")
check("CLAUDE_CONFIG_DIR" not in ui_view.clean_env(extra), "the viewer's environment drops an unset variable")

# workspace trust is per account: a handoff refuses before it stops anything when the new account has not trusted it
REPO = os.path.join(T, "repo")
os.makedirs(os.path.join(REPO, "sub"), exist_ok=True)
json.dump({"projects": {REPO: {"hasTrustDialogAccepted": True}}}, open(os.path.join(HOME, ".claude.json"), "w"))
json.dump({"projects": {}}, open(os.path.join(D2, ".claude.json"), "w"))
check(backends.claude_untrusted("", os.path.join(REPO, "sub")) == "", "the default trusts it (a parent covers its subfolders)")
why = backends.claude_untrusted("claude-2", REPO)
check("claude-2 account has not trusted" in why and f"CLAUDE_CONFIG_DIR={D2} claude" in why, f"claude-2 has not: {why}")
use(NONE_CFG)
check(backends.claude_untrusted("", os.path.join(T, "elsewhere")) == "", "with one account nothing is checked")
use(TWO_CFG)

sess = {s["job"]: s.get("account", "") for s in backends.ClaudeBackend().sessions()}
check(sess == {"aaaa1111": "", "bbbb2222": "claude-2"}, f"discovery labels each session's account: {sess}")

# ---- 3. Codex: a thread runs in the account whose store holds it --------------------------------------------------
os.makedirs(os.path.join(CX2, "sessions", "2026", "11", "14"), exist_ok=True)
TID = "019a0000-0000-7000-8000-00000000c0de"
open(os.path.join(CX2, "sessions", "2026", "11", "14", f"rollout-2026-11-14T00-00-00-{TID}.jsonl"), "w").write("{}\n")
check(codex_harness.thread_account(TID) == "codex-b", "a thread is found in its account's store")
check(codex_harness.turn_env(session=TID).get("CODEX_HOME") == CX2, "its turns run with that CODEX_HOME")
check("CODEX_HOME" not in codex_harness.turn_env(account=""), "a new thread on the default account sets none")
check(codex_harness.turn_env(account="codex-b")["CODEX_HOME"] == CX2, "a new thread on an account sets its home")
check(codex_harness.rollouts(TID), "rollouts are read across accounts")

# ---- 4. usage: one row per account, each read with its own sign-in -------------------------------------------------
json.dump({"claudeAiOauth": {"accessToken": "tok-one"}}, open(os.path.join(D1, ".credentials.json"), "w"))
json.dump({"claudeAiOauth": {"accessToken": "tok-two"}}, open(os.path.join(D2, ".credentials.json"), "w"))
seen = []
subscription_usage.http_json = lambda url, token, **kw: seen.append(token) or {}
os.environ["SHOAL_USAGE_CLAUDE_OAUTH_TOKEN"] = "tok-override"
subscription_usage.fetch("claude-2")
subscription_usage.fetch("claude")
check(seen == ["tok-two", "tok-override"], f"the override is the default account's only: {seen}")
os.environ.pop("SHOAL_USAGE_CLAUDE_OAUTH_TOKEN")
data = {"five_hour": {"utilization": 10, "resets_at": "2026-11-15T00:00:00Z"}}
rows = subscription_usage.normalize_key("claude-2", data)
check(rows and rows[0]["bucket"] == "claude-2", f"an account's bucket is named after it: {rows}")
check(subscription_usage.compact_account("claude-2", True) == "cl2", "the compact status-bar name")
os.makedirs(os.path.dirname(ui_status.ui_config_path()), exist_ok=True)
json.dump({"usage_providers": ["codex", "claude"]}, open(ui_status.ui_config_path(), "w"))
check(ui_status.usage_providers() == ["codex", "codex-b", "claude", "claude-2"],
      f"each declared account follows its provider: {ui_status.usage_providers()}")

# ---- 5. quota balance: spend-down headroom, the policy's pick, `auto` ------------------------------------------------
NOW = 1_800_000_000.0
WEEK = 10080


def reading(used: float, left_h: float, minutes: int = WEEK, **kw) -> dict:
    return {"rows": [{"bucket": "b", "windows": [{"name": "week", "used_percent": used, "resets_at": NOW + left_h * 3600,
                                                  "minutes": minutes}], **kw}], "stale": False, "error": ""}


# headroom is the free share above the 2% reserve over the share of the window left: the rate the account must be used
# at for its quota not to expire unused
h_a, _ = accounts.headroom(reading(50, 1), NOW)
h_b, why = accounts.headroom(reading(40, 144), NOW)
check(round(h_a) == 81 and round(h_b, 2) == 0.68 and h_a > h_b, f"the maintainer's example: {h_a} vs {h_b}")
check(why == "week 40% used, resets in 6.0 d", f"on course to run out is no longer ineligible, and the window is named: {why}")
# 2026-11-17: claude-2 at 40% of its week with 2.5 days left (carrying every Claude role) against the default at 0% with
# 5.5 days left. The paced score of 2026-11-17 sent new sessions to the idle default; spending down, claude-2's quota is
# the one that expires sooner, so it is picked (both keep a share of the roles: `shares`)
idle, busy = accounts.headroom(reading(0, 132), NOW)[0], accounts.headroom(reading(40, 60), NOW)[0]
check(round(idle, 2) == 1.25 and round(busy, 2) == 1.62, f"idle and busy: {idle} {busy}")
snap = [dict(reading(0, 132), provider="claude"), dict(reading(40, 60), provider="claude-2")]
check(accounts.choose("claude", NOW, snap)[0] == "claude-2", "the account whose quota expires sooner wins")
# a window not started yet (no reset time: the 5 h one of an account idle for hours) is a whole unused window, not
# no limit at all: before, it was skipped and the account was scored on its week alone
fresh = {"rows": [{"bucket": "b", "windows": [{"name": "5h", "used_percent": 0, "resets_at": None, "minutes": 300},
                                               {"name": "week", "used_percent": 40, "resets_at": NOW + 60 * 3600,
                                                "minutes": WEEK}]}]}
h, why = accounts.headroom(fresh, NOW)
check(h == 0.98 and why == "5h not started", f"a window not started is a whole one, less the reserve: {h} {why}")
# a 5 h window used heavily early (60% in its first 2 h) was "on course to run out" and scored 0: now it has room
early = {"rows": [{"bucket": "b", "windows": [{"name": "5h", "used_percent": 60, "resets_at": NOW + 3 * 3600,
                                               "minutes": 300}]}]}
check(round(accounts.headroom(early, NOW)[0], 2) == 0.63, f"heavy early use is still eligible: {accounts.headroom(early, NOW)}")
check(accounts.headroom(reading(99, 2), NOW)[0] == 0.0, "within the 2% reserve is ineligible")
check(accounts.headroom(reading(10, 1, blocked=True), NOW)[0] == 0.0, "a reached limit is ineligible")
check(accounts.headroom({"stale": True}, NOW)[0] is None, "a stale reading has no score")
two = {"rows": [{"bucket": "b", "windows": [{"name": "5h", "used_percent": 90, "resets_at": NOW + 3600, "minutes": 300},
                                             {"name": "week", "used_percent": 10, "resets_at": NOW + 3600, "minutes": WEEK}]}]}
check(accounts.headroom(two, NOW)[1].startswith("5h"), "the tightest window binds")
snap = [dict(reading(94, 46), provider="claude"), dict(reading(1, 160), provider="claude-2")]
check(accounts.choose("claude", NOW, snap)[0] == "claude-2", "balance picks the account with more headroom")
snap = [dict(reading(10, 46), provider="claude"), {"provider": "claude-2", "stale": True}]
check(accounts.choose("claude", NOW, snap)[0] == "", "an unread account is never chosen")
check(accounts.rank("claude", NOW, snap)[-1]["account"] == "claude-2", "and is ranked last")
check(accounts.choose("codex", NOW, [])[0] == "", "no reading at all: the default")

# the pool: every provider in use less `[accounts] exclude`; `auto` picks the best account of any of them
snap = [dict(reading(94, 46), provider="claude"), dict(reading(50, 160), provider="claude-2"),
        dict(reading(0, 1), provider="opencode-go"), dict(reading(20, 100), provider="codex")]
p, a, why = accounts.choose_any(["claude", "codex", "opencode"], NOW, snap)
check((p, a) == ("opencode", ""), f"with nothing excluded the freshest headroom wins: {p} {a}")
EXCL_CFG = os.path.join(T, "excl.toml")
open(EXCL_CFG, "w").write(open(TWO_CFG).read().replace('select = "balance"', 'select = "balance"\nexclude = ["opencode"]'))
use(EXCL_CFG)
check(accounts.excluded() == ["opencode"] and accounts.pool(["claude", "codex", "opencode"]) == ["claude", "codex"],
      "exclude keeps a provider out of the pool")
p, a, why = accounts.choose_any(["claude", "codex", "opencode"], NOW, snap)
check((p, a) == ("codex", ""), f"an excluded provider is never picked: {p} {a} ({why})")
check(accounts.choose("opencode", NOW, snap)[1].startswith("excluded"), "nor balanced within")
check(list(accounts.declared()) == ["claude-2", "codex-b"], "a list under [accounts] is a setting, not an account")
use(TWO_CFG)

# a usage limit is one account's: it holds only that account's roles
import datetime as _dt  # noqa: E402
soon = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
lim = {"reset": soon, "accounts": {"claude": soon}}
check(health.limit_until(lim, "") == soon and health.limit_until(lim, "claude-2") == "", "a limit holds its own account only")
check(health.limit_until(lim) == soon, "without an account, the shoal-wide reset as before")
check(health.limit_until({"reset": soon}, "claude-2") == soon, "a reading from before accounts still holds everyone")

# ---- keepalive: a lapsed sign-in is refreshed by the CLI itself, before the meter reads it ----------------------------
import time as _time  # noqa: E402


def creds(base: str, hours: float) -> None:
    json.dump({"claudeAiOauth": {"accessToken": "tok", "expiresAt": int((_time.time() + hours * 3600) * 1000)}},
              open(os.path.join(base, ".credentials.json"), "w"))


creds(D1, -51)  # two days lapsed, as the default account was with no session on it
creds(D2, 5)
check(round(accounts.token_hours("claude", "")) == -51 and round(accounts.token_hours("claude", "claude-2")) == 5, "hours left")
open(LOG, "w").close()
said = accounts.keepalive("claude", "claude-2")
check(said.startswith("fresh") and calls() == [], f"a fresh sign-in is left alone, no call: {said} {calls()}")
said = accounts.keepalive("claude", "")
check(said.startswith("refreshed") and accounts.token_hours("claude", "") > 7, f"a lapsed one is refreshed: {said}")
check(calls() and calls()[0].startswith("default|-p ") and "--no-session-persistence" in calls()[0] and "haiku" in calls()[0],
      f"by one headless call on the smallest model, in the account's own environment, saving no session: {calls()}")
check(not accounts.keepalive_on(), "keepalive is opt-in")
KEEP_CFG = os.path.join(T, "keep.toml")
open(KEEP_CFG, "w").write(open(TWO_CFG).read().replace('select = "balance"', 'select = "balance"\nkeepalive = true'))
use(KEEP_CFG)
check(accounts.keepalive_on(), "[accounts] keepalive = true")
creds(D2, -3)
open(LOG, "w").close()
got = []
subscription_usage.http_json = lambda url, token, **kw: got.append(token) or {}
subscription_usage.fetch("claude-2")
check(any(c.startswith(f"{D2}|-p ") for c in calls()) and accounts.token_hours("claude", "claude-2") > 7,
      f"the meter refreshes a lapsed account before it reads: {calls()}")
use(TWO_CFG)

# ---- rebalance: the quorum's automatic restart takes the quota handoff's pick (balance_pick) ---------------------------
RSPEC = ShoalSpec(sid="acct-reb", dir=T, roles=[Role(slug="x", ecosystem="claude", account="claude-2"),
                                               Role(slug="c", ecosystem="codex", account="")])
_snapshot, _bload = subscription_usage.snapshot, accounts.balance_load
subscription_usage.snapshot = lambda keys, now=None: {"accounts": [dict(reading(0, 132), provider="claude"),
                                                                   dict(reading(90, 140), provider="claude-2")]}
# claude-2, with a tenth of the headroom, carries two of the three roles: clearly over its share
accounts.balance_load = lambda specs=None, now=None: ({("claude", ""): 1, ("claude", "claude-2"): 2},
                                                      {("claude", ""): 1, ("claude", "claude-2"): 2}, {}, "roles")
check(not accounts.rebalance_on() and health.rebalance(RSPEC, RSPEC.roles[0]) == (), "rebalance is opt-in")
REB_CFG = os.path.join(T, "reb.toml")
open(REB_CFG, "w").write(open(TWO_CFG).read().replace('select = "balance"', 'select = "balance"\nrebalance = true'))
use(REB_CFG)
json.dump({"projects": {}}, open(os.path.join(HOME, ".claude.json"), "w"))
check(health.rebalance(RSPEC, RSPEC.roles[0]) == (), "never onto an account that has not trusted the folder")
json.dump({"projects": {T: {"hasTrustDialogAccepted": True}}}, open(os.path.join(HOME, ".claude.json"), "w"))
moved = health.rebalance(RSPEC, RSPEC.roles[0])
check(moved and moved[0] == "--set-account=x:claude" and "claude-2 -> claude" in moved[1] and moved[2:] ==
      ("share", "claude/claude-2"), f"moved: {moved}")
check(health.rebalance(RSPEC, RSPEC.roles[1]) == (), "a provider with its pick already on record stays")
RSPEC.roles[0].account = ""
check(health.rebalance(RSPEC, RSPEC.roles[0]) == (), "a role already on the pick stays")
RSPEC.roles[0].account = "claude-2"
accounts.balance_load = lambda specs=None, now=None: ({("claude", ""): 10, ("claude", "claude-2"): 1},
                                                      {("claude", ""): 10, ("claude", "claude-2"): 1}, {}, "roles")
check(health.rebalance(RSPEC, RSPEC.roles[0]) == (),
      "an account at its share keeps its role through a restart, however much better another scores (the restart "
      "used to take the best-scored account, which the quota handoff then moved back)")
RSPEC.roles[0].account = ""
out = health.context_restart(RSPEC, "/s.json", RSPEC.roles[0], True, ("--set-account=x:claude-2",))
check(out.endswith("--set-account=x:claude-2"), f"the restart carries the account: {out}")
subscription_usage.snapshot, accounts.balance_load = _snapshot, _bload
use(TWO_CFG)

# ---- a sign-in that failed: never picked, its roles relaunch elsewhere (2026-12-01) ----------------------------------
# The default account's login had reached its time limit: `claude -p` failed at sign-in, sessions launched on it
# printed only "Login reached its time limit · Please run /login", yet its meter showed a week barely used, so balancing
# named it for new sessions and an automatic relaunch started a role there, which failed.
import contextlib  # noqa: E402
import io  # noqa: E402
import types  # noqa: E402

for said_, bad_ in (("Failed to authenticate: this login reached its time limit and cannot be renewed. Run `claude "
                     "auth login`", True), ("Login reached its time limit · Please run /login", True),
                    ("API Error: 401 {\"type\":\"authentication_error\"}", True), ("Not logged in", True),
                    ("OK", False), ("You've hit your usage limit · resets 3pm", False), ("HTTP 429", False), ("", False),
                    ("HTTP 401: login rejected", True), ("restart failed: see example#401", False)):
    check(bool(accounts.signed_out_line(said_)) == bad_, f"a sign-in failure is told from other output: {said_!r}")
os.remove(accounts.signin_path()) if os.path.exists(accounts.signin_path()) else None
SPENT_2 = [dict(reading(0, 132), provider="claude"), dict(reading(90, 140), provider="claude-2")]
check(accounts.choose("claude", NOW, SPENT_2)[0] == "" and accounts.signed_out("claude", "") == "" and
      accounts.relaunch_pick("claude", "", NOW, SPENT_2) is None,
      "no sign-in reading excludes nothing: the default, with the most room, is the pick")
# the keepalive's call fails at sign-in: kept, with the remedy in the account's own config dir
creds(D1, -1)
open(os.path.join(D1, "dead"), "w").close()
said = accounts.keepalive("claude", "")
check(said.startswith("not refreshed (Failed to authenticate") and "`env -u CLAUDE_CONFIG_DIR claude auth login`" in said,
      f"the keepalive says the login is gone and how to sign in again: {said}")
gone = accounts.signed_out("claude", "")
check("cannot be renewed" in gone and gone.endswith("(keepalive)"), f"and the failure is kept: {gone!r}")
check(accounts.signin_remedy("claude", "claude-2") == f"CLAUDE_CONFIG_DIR={D2} claude auth login",
      "a declared account signs in again in its own config dir")
row = next(r for r in accounts.rank("claude", NOW, SPENT_2) if r["account"] == "")
check(row["score"] > 1 and row["signout"] == gone, f"its meter still shows room, but rank marks it: {row}")
acct, why = accounts.choose("claude", NOW, SPENT_2)
check(acct == "claude-2", f"balancing never picks it, whatever its meter says: {acct} ({why})")
check(accounts.choose_any(["claude"], NOW, SPENT_2)[1] == "claude-2", "nor does `--ecosystem auto`")
got = accounts.relaunch_pick("claude", "", NOW, SPENT_2)
check(got and got[0] == "claude-2" and got[1].startswith("claude is signed out (Failed to authenticate"),
      f"a relaunch of a role recorded on it goes to the working account and says why: {got}")
got = accounts.relaunch_pick("claude", "", NOW, [SPENT_2[0], {"provider": "claude-2", "stale": True}])
check(got and got[0] == "claude-2" and "no fresh reading, and not known to be signed out" in got[1],
      f"even to an account with no fresh reading: a launch there may start, one on the signed-out account cannot: {got}")
check(accounts.relaunch_pick("claude", "claude-2", NOW, SPENT_2) is None, "a working account keeps its roles")
plan = accounts.shares({("claude", ""): 2, ("claude", "claude-2"): 1}, ["claude"], NOW, SPENT_2)
check(plan[("claude", "")]["weighted"] == 0 and not plan[("claude", "")]["open"], f"it takes no share: {plan}")
got = accounts.balance_pick("claude", "", {("claude", ""): 1, ("claude", "claude-2"): 2}, True, ["claude"], NOW, SPENT_2)
check(got and got[1] == "claude-2" and "claude is signed out (" in got[2],
      f"the quota handoff and the rebalanced restart move a role off it, however its share stands: {got}")
check(accounts.balance_pick("claude", "claude-2", {("claude", ""): 0, ("claude", "claude-2"): 3}, True, ["claude"],
                            NOW, SPENT_2) is None, "and never onto it")
# the quorum's restart of a role recorded on it: onto the working account with rebalance off, and it says why
_snapshot = subscription_usage.snapshot
subscription_usage.snapshot = lambda keys, now=None: {"accounts": SPENT_2}
check(not accounts.rebalance_on(), "rebalance is off here")
RSPEC.roles[0].account = ""
check(health.rebalance(RSPEC, RSPEC.roles[0]) == (), "never onto an account that has not trusted the folder")
json.dump({"projects": {T: {"hasTrustDialogAccepted": True}}}, open(os.path.join(D2, ".claude.json"), "w"))
moved = health.rebalance(RSPEC, RSPEC.roles[0])
check(moved and moved[0] == "--set-account=x:claude-2" and moved[1].startswith("account claude -> claude-2 (claude is "
                                                                                "signed out (") and moved[2] == "limit",
      f"a restart leaves a signed-out account whether or not rebalance is on: {moved}")
extra, did = health.signin_retarget(RSPEC, RSPEC.roles[0], ("--set-account=x:claude", "--note=x:hi"))
check(extra == ("--note=x:hi", "--set-account=x:claude-2") and did,
      f"a retried restart whose arguments name the signed-out account goes to the working one: {extra}")
check(health.signin_retarget(RSPEC, RSPEC.roles[0], ("--set-account=x:claude-2",)) == (("--set-account=x:claude-2",), ""),
      "a restart already bound for a working account is left as it is")
# the sign-in report reads the stored sign-in and says signed in: that does not clear what the CLI's call found
check(accounts.signin("claude", "").startswith("signed in") and accounts.signed_out("claude", ""),
      "a weaker answer does not clear a failure a real call found")
# a new sign-in (the credentials file written after the failure) ends it at once
creds(D1, 8)
os.utime(os.path.join(D1, ".credentials.json"), (_time.time() + 1, _time.time() + 1))
check(accounts.signed_out("claude", "") == "" and accounts.choose("claude", NOW, SPENT_2)[0] == "",
      "once signed in again it is picked as before")
# a failure older than the TTL is no reading
accounts.note_signin("claude", "", False, "Not logged in", "keepalive", now=_time.time() - accounts.SIGNIN_TTL_S - 5)
check(accounts.signed_out("claude", "") == "", "an old failure excludes nothing")
# the line a failed restart ends on counts too: kept for the account that restart was starting on
os.remove(os.path.join(D1, "dead"))
health.note_restart_failure(RSPEC, Role(slug="x", ecosystem="claude", account="", session="s-1"),
                            "the detached restart ended without recording a new session: Login reached its time limit "
                            "· Please run /login", ("--set-account=x:claude-2",))
check("Please run /login" in accounts.signed_out("claude", "claude-2") and accounts.signed_out("claude", "") == "",
      "a launch that could not sign in marks the account it launched on")
check(accounts.signout_pick("claude", "claude-2", NOW, [SPENT_2[0], dict(reading(99.5, 2), provider="claude-2")]) ==
      ("", accounts.signout_pick("claude", "claude-2", NOW, SPENT_2)[1]), "the default takes its roles")
logf = os.path.join(T, "restart.log")
open(logf, "w").write("restarting x\nLogin reached its time limit · Please run /login\nFAIL: x: no session recorded\n")
check(health.log_failure(logf, 0) == "Login reached its time limit · Please run /login",
      "a restart log names the sign-in failure before its FAIL line")
# both signed out: nowhere better, so the record stands (and a launch fails with the provider's own message)
accounts.note_signin("claude", "", False, "Not logged in", "keepalive")
check(accounts.signout_pick("claude", "", NOW, SPENT_2) is None, "with no working account the recorded one stays")
# the quorum asks the CLI again about a failed account when due, and only about one
accounts.note_signin("claude", "claude-2", True, "", "keepalive")
asked = []
check(accounts.recheck_signins(["claude"], probe=lambda p, a: asked.append(a) or "x") == [] and asked == [],
      "a fresh failure is not asked about again")
_old = _time.time() - accounts.SIGNIN_RECHECK_S - 60  # signed in before the failure, not since
os.utime(os.path.join(D1, ".credentials.json"), (_old, _old))
accounts.note_signin("claude", "", False, "Not logged in", "keepalive", now=_time.time() - accounts.SIGNIN_RECHECK_S - 5)
accounts.recheck_signins(["claude"], probe=lambda p, a: asked.append(a) or "x")
check(asked == [""], f"a failure read {accounts.SIGNIN_RECHECK_S} s ago is asked again, a working account never: {asked}")
creds(D1, -1)
open(os.path.join(D1, "dead"), "w").close()
_old = _time.time() - accounts.SIGNIN_RECHECK_S - 60  # signed in before the failure, not since
os.utime(os.path.join(D1, ".credentials.json"), (_old, _old))
accounts.note_signin("claude", "", False, "Not logged in", "keepalive", now=_time.time() - accounts.SIGNIN_RECHECK_S - 5)
open(LOG, "w").close()
said = accounts.recheck_signins(["claude"])
check(said and "cannot be renewed" in said[0] and any(c.startswith("default|-p ") for c in calls()) and
      "cannot be renewed" in accounts.signed_out("claude", ""),
      f"by the keepalive's call, whatever the token's hours, and the answer is kept: {said} {calls()}")
# `shoal accounts`: the account reads signed out with the remedy, and a new session goes elsewhere
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    accounts.cmd_accounts(types.SimpleNamespace(json=False, check=False, keepalive=False))
shown = buf.getvalue()
check("SIGNED OUT: Failed to authenticate" in shown and "until `env -u CLAUDE_CONFIG_DIR claude auth login`" in shown,
      f"`shoal accounts` shows it signed out, with the remedy: {shown}")
check("claude: a new session would go to claude-2 (most quota" in shown and "; signed out: claude;" in shown,
      f"and says a new session goes to the working account: {shown}")
os.remove(os.path.join(D1, "dead"))
os.remove(accounts.signin_path())
subscription_usage.snapshot = _snapshot
RSPEC.roles[0].account = "claude-2"

# ---- the sign-in limit: a login's refresh token has a hard end (refreshTokenExpiresAt), read ahead (2026-12-13) --------


def creds_limit(base: str, days: float, hours: float = 8) -> None:
    json.dump({"claudeAiOauth": {"accessToken": "tok", "expiresAt": int((_time.time() + hours * 3600) * 1000),
                                 "refreshTokenExpiresAt": int((_time.time() + days * 86400) * 1000)}},
              open(os.path.join(base, ".credentials.json"), "w"))


if os.path.exists(accounts.signin_path()):
    os.remove(accounts.signin_path())
creds_limit(D1, -0.1)  # the default's login passed its limit; no call has failed yet
creds_limit(D2, 20)
check(accounts.signin_limit("claude", "claude-2") and accounts.signin_limit("codex", "") is None, "the limit is read")
gone = accounts.signed_out("claude", "")
check(gone.startswith("sign-in limit PASSED ") and gone.endswith("(limit)") and accounts.signed_out("claude", "claude-2") == "",
      f"a passed limit is signed out with no failed call: {gone!r}")
check(accounts.signout_pick("claude", "", NOW, SPENT_2) is not None, "and a role on it relaunches on the working account")
check(accounts.signin_limit_text(_time.time() + 2.5 * 86400).endswith("(2.5 d)") and accounts.signin_limit_text(None) == "",
      "the limit as text")
# a restart onto a signed-out account with nowhere better is held and paged once (no relaunch into the wall)
creds_limit(D2, -0.1)
pages = []
_page = health.page_user
health.page_user = lambda spec, text, state, dry_run=False, **kw: pages.append(text) or "paged"
role_x = Role(slug="x", ecosystem="claude", account="", session="s-2")
st = {}
held = health.signout_hold(RSPEC, role_x, (), st, False)
check(held.startswith("restart held: account claude is signed out (sign-in limit PASSED") and held.endswith("; paged")
      and "`env -u CLAUDE_CONFIG_DIR claude auth login`" in held and len(pages) == 1, f"held and paged: {held!r}")
check(health.signout_hold(RSPEC, role_x, (), st, False).startswith("restart held") and len(pages) == 1,
      "held again on the next run, paged once")
creds_limit(D1, 28)
check(health.signout_hold(RSPEC, role_x, (), st, False) == "", "a new login lets the restart go ahead")
# pages ahead of the limit: once at 3 days, once at 1 day, again after a new login's limit comes near
pages.clear()
paged_file = os.path.join(os.path.dirname(accounts.signin_path()), "signin_limit_paged.json")
if os.path.exists(paged_file):
    os.remove(paged_file)
creds_limit(D2, 2.5)
health.signin_limit_pages(RSPEC, {}, False)
check(len(pages) == 1 and "claude-2" in pages[0] and "(2.5 d)" in pages[0] and
      f"`CLAUDE_CONFIG_DIR={D2} claude auth login`" in pages[0], f"paged at 3 days: {pages}")
health.signin_limit_pages(RSPEC, {}, False)
check(len(pages) == 1, "once per threshold (the record is the host's, shared by every quorum)")
_lim = accounts.signin_limit("claude", "claude-2")
json.dump({"claudeAiOauth": {"accessToken": "tok", "refreshTokenExpiresAt": int((_time.time() + 0.5 * 86400) * 1000)}},
          open(os.path.join(D2, ".credentials.json"), "w"))
health.signin_limit_pages(RSPEC, {}, False)
health.signin_limit_pages(RSPEC, {}, False)
check(len(pages) == 2 and "(0.5 d)" in pages[1], f"and once more at 1 day: {pages}")
creds_limit(D2, 28)
health.signin_limit_pages(RSPEC, {}, False)
check(len(pages) == 2, "a fresh login is far from its limit: no page")
health.signin_limit_pages(RSPEC, {}, True)
check(len(pages) == 2, "dry run pages nothing new")
health.page_user = _page
buf = io.StringIO()
creds_limit(D1, 1.5)
with contextlib.redirect_stdout(buf):
    accounts.cmd_accounts(types.SimpleNamespace(json=False, check=False, keepalive=False))
check("sign-in limit " in buf.getvalue() and "(1.5 d)  SIGN IN AGAIN SOON" in buf.getvalue(),
      f"`shoal accounts` shows each limit and marks a near one: {buf.getvalue()}")
os.remove(paged_file)
if os.path.exists(accounts.signin_path()):
    os.remove(accounts.signin_path())
creds(D1, 8)
creds(D2, 8)

# ---- capacity: a plan's units weigh its headroom; shares and the quota handoff ---------------------------------------
check(accounts.capacity("claude", "") == (100, "") and accounts.capacity("codex", "") == (100, ""),
      "an account with no capacity declared is the base, so raw headroom compares as before")
CAP_CFG = os.path.join(T, "cap.toml")
open(CAP_CFG, "w").write(open(TWO_CFG).read().replace(
    'select = "balance"', 'select = "balance"\nquota_handoff = true\npin = ["pinned"]\nnear_5h = 75') +
    '\n[accounts.capacity]\nclaude = "max"\nclaude-2 = 100\ncodex = "plus"\ncodex-b = { plan = "pro", units = 120 }\n')
use(CAP_CFG)
check(accounts.capacity("claude", "") == (100, "max") and accounts.capacity("claude", "claude-2") == (100, ""),
      "a plan name, or bare units")
check(accounts.capacity("codex", "") == (18, "plus") and accounts.capacity("codex", "codex-b") == (120, "pro"),
      "Codex Plus is 18 units of a Claude Max plan's 100; units given with a plan win")
check("capacity" not in accounts.declared(), "the capacity table is a setting, not an account")
check(accounts.near_threshold("5h") == 75 and accounts.near_threshold("week") == 98,
      "an explicit near_5h still overrides; the week is near at the reserve (98% used)")


def five(used: float, left_h: float) -> dict:
    return {"rows": [{"bucket": "b", "windows": [{"name": "5h", "used_percent": used, "resets_at": NOW + left_h * 3600,
                                                  "minutes": 300}]}], "stale": False, "error": ""}


# the same headroom on Codex Plus and a Claude Max account: the Max account holds five times more
snap = [dict(five(5, 4), provider="claude"), dict(five(5, 4), provider="claude-2"), dict(five(5, 4), provider="codex"),
        dict(five(5, 4), provider="codex-b")]
p, a, why = accounts.choose_any(["claude", "codex"], NOW, snap)
check((p, a) == ("codex", "codex-b") and "120 units" in why, f"capacity weighs the pick: {p} {a} ({why})")
check(accounts.near_limit(five(76, 2)) == "5h 76% used" and accounts.near_limit(five(70, 2)) == "",
      "near is the configured share of a window used")
# shares: two Max accounts and Codex Plus (codex-b left unread), eleven roles running
snap = [dict(five(10, 4), provider="claude"), dict(five(10, 4), provider="claude-2"), dict(five(10, 4), provider="codex"),
        {"provider": "codex-b", "stale": True}]
load = {("claude", ""): 7, ("claude", "claude-2"): 1, ("codex", ""): 3}
sh = accounts.shares(load, ["claude", "codex"], NOW, snap)
check(round(sh[("codex", "")]["target"], 1) == 0.9 and round(sh[("claude", "")]["target"], 1) == 5.0,
      f"each account's share of the roles follows its weighted capacity: {sh}")
check(sh[("codex", "codex-b")]["target"] == 0 and sh[("codex", "codex-b")]["load"] == 0, "an unread account takes no share")
pick = accounts.balance_pick("codex", "", load, False, ["claude", "codex"], NOW, snap)
check(pick and pick[:2] == ("claude", "claude-2") and "3 roles against a 0.9-role share" in pick[2],
      f"a role over its account's share moves to the account furthest under: {pick}")
check(accounts.balance_pick("claude", "claude-2", load, False, ["claude", "codex"], NOW, snap) is None,
      "a role on an account under its share stays")
even = {("claude", ""): 5, ("claude", "claude-2"): 5, ("codex", ""): 1}
check(accounts.balance_pick("claude", "", even, False, ["claude", "codex"], NOW, snap) is None,
      "under a whole role either way, nothing moves (no swaps)")
# hysteresis: one role over a 5.0-role share is no clear margin (10% of the pool's eleven), so nothing moves
check(accounts.balance_pick("claude", "", {("claude", ""): 6, ("claude", "claude-2"): 5, ("codex", ""): 0}, False,
                            ["claude", "codex"], NOW, snap) is None, "a one-role excess is not a clear margin")
# 1.5 roles over: a move to claude-2 (0.5 under) would cut the imbalance by 1.0, under the 1.2 margin; Codex Plus,
# idle against its 1.0-role share, takes the role (a cut of 2.0)
back = {("claude", ""): 7, ("claude", "claude-2"): 5, ("codex", ""): 0}
pick = accounts.balance_pick("claude", "", back, False, ["claude", "codex"], NOW, snap, slug="short")
check(pick and pick[:2] == ("codex", "") and "cuts the imbalance by 2.0 (margin 1.2)" in pick[2],
      f"the move that cuts the imbalance most, by at least the margin: {pick}")
PREF_CFG = os.path.join(T, "pref.toml")
open(PREF_CFG, "w").write(open(CAP_CFG).read() + '\n[accounts.prefer]\ncodex = ["short"]\n')
use(PREF_CFG)
check(accounts.preferred("codex") == ["short"] and accounts.preferred("claude") is None, "[accounts.prefer] by provider")
check(accounts.balance_pick("claude", "", back, False, ["claude", "codex"], NOW, snap, slug="short")[:2] == ("codex", ""),
      "a preferred role may move onto the provider")
check(accounts.balance_pick("claude", "", back, False, ["claude", "codex"], NOW, snap, slug="long") is None,
      "a role the provider does not name never moves onto it (and claude-2 is at its share)")
use(CAP_CFG)
hot = [dict(five(80, 2), provider="claude"), dict(five(10, 4), provider="claude-2"), dict(five(10, 4), provider="codex")]
pick = accounts.balance_pick("claude", "", even, False, ["claude", "codex"], NOW, hot)
check(pick and pick[:2] == ("claude", "claude-2") and "near its limit (5h 80% used)" in pick[2],
      f"an account near a limit hands its role to one with room: {pick}")
pick = accounts.balance_pick("codex", "", even, True, ["claude", "codex"], NOW,
                           [dict(five(90, 2), provider="codex"), dict(five(10, 4), provider="claude")])
check(pick is None, "a pinned role never leaves its provider (and Codex has no other account with a reading)")
allhot = [dict(five(90, 2), provider="claude"), dict(five(90, 2), provider="claude-2"), dict(five(90, 2), provider="codex")]
check(accounts.balance_pick("claude", "", even, False, ["claude", "codex"], NOW, allhot) is None,
      "every account near its limit: nowhere better, the role stays")
check(accounts.balance_pick("claude", "", even, False, ["claude", "codex"], NOW,
                          [{"provider": "claude", "stale": True}, dict(five(10, 4), provider="claude-2")]) is None,
      "no fresh reading of its own account: the role stays")

# the quorum reads the clock: readings around it
def five_now(used: float, left_h: float) -> dict:
    return {"rows": [{"bucket": "b", "windows": [{"name": "5h", "used_percent": used, "minutes": 300,
                                                  "resets_at": _time.time() + left_h * 3600}]}], "stale": False, "error": ""}


hot = [dict(five_now(80, 2), provider="claude"), dict(five_now(10, 4), provider="claude-2"),
       dict(five_now(10, 4), provider="codex")]
json.dump({"projects": {T: {"hasTrustDialogAccepted": True}}}, open(os.path.join(D2, ".claude.json"), "w"))
# the quorum: a quiet role on an account near its limit is handed over, once per run and per cooldown
QSPEC = ShoalSpec(sid="acct-quota", dir=T, roles=[Role(slug="q1", ecosystem="claude", account="", session="s-q1"),
                                                 Role(slug="pinned", ecosystem="codex", account="", session="s-p")])
subscription_usage.snapshot = lambda keys, now=None: {"accounts": hot}
_load, _ref = accounts.balance_load, __import__("park")._ecosystem_refusal
accounts.balance_load = lambda specs=None, now=None: (even, even, {}, "roles")
__import__("park")._ecosystem_refusal = lambda eco: ""
c = health.quota_condition(QSPEC, QSPEC.roles[0], {}, False)
check(c is None, "page mode: only a role that marked itself restart-ready is handed over")
c = health.quota_condition(QSPEC, QSPEC.roles[0], {"restart_ready": True, "ts": "2026-11-18T00:00:00Z"}, False)
check(c and c["condition"] == "quota-handoff" and c["extra"] == ["--set-account=q1:claude-2"]
      and c["key"] == "session:s-q1:claude/claude-2", f"the handoff names the account to set: {c}")
subscription_usage.snapshot = lambda keys, now=None: {"accounts": [dict(five_now(10, 4), provider="claude"),
                                                                   dict(five_now(10, 4), provider="claude-2"),
                                                                   dict(five_now(80, 2), provider="codex")]}
codexed = health.quota_condition(QSPEC, Role(slug="cx", ecosystem="codex", account="", session="s-cx"),
                                 {"restart_ready": True}, False)
check(codexed and codexed["extra"][0] == "--set-ecosystem=cx:claude" and "--set-model=cx:" in codexed["extra"][1],
      f"a move to another provider sets it, with that provider's default model: {codexed}")
check(health.quota_condition(QSPEC, QSPEC.roles[1], {"restart_ready": True}, False) is None,
      "a pinned role on a provider with no other account stays")
off = os.path.join(T, "capoff.toml")
open(off, "w").write(open(CAP_CFG).read().replace("quota_handoff = true\n", ""))
use(off)
check(health.quota_condition(QSPEC, QSPEC.roles[0], {"restart_ready": True}, False) is None, "quota_handoff is opt-in")
use(CAP_CFG)
accounts.balance_load, __import__("park")._ecosystem_refusal = _load, _ref
subscription_usage.snapshot = _snapshot
use(TWO_CFG)

# ---- spend down (2026-11-20): use what is left as a limit nears; leave only at the reserve ---------------------------
check(accounts.reserve_pct() == 2 and accounts.near_threshold("week") == 98 and accounts.near_threshold("5h") == 98,
      "the reserve (2%) replaces the old 70/85 defaults")
pair = {("claude", ""): 2, ("claude", "claude-2"): 2}
# (a) a week at 90% with 15 h left is still chosen and keeps its roles (it was near at 85%, and paced to nothing)
a_snap = [dict(reading(90, 15), provider="claude-2"), dict(reading(50, 120), provider="claude")]
check(accounts.choose("claude", NOW, a_snap)[0] == "claude-2", f"(a) chosen: {accounts.choose('claude', NOW, a_snap)}")
check(accounts.near_limit(reading(90, 15), NOW) == "", "(a) not near its limit")
check(accounts.balance_pick("claude", "claude-2", pair, False, ["claude"], NOW, a_snap) is None, "(a) keeps its roles")
# (b) at 98.5% used its roles move off, and a new session goes elsewhere
b_snap = [dict(reading(98.5, 15), provider="claude-2"), dict(reading(50, 120), provider="claude")]
pick = accounts.balance_pick("claude", "claude-2", pair, False, ["claude"], NOW, b_snap)
check(pick and pick[:2] == ("claude", "") and "near its limit (week 98.5% used)" in pick[2], f"(b) moves off: {pick}")
check(accounts.choose("claude", NOW, b_snap)[0] == "", "(b) new sessions avoid it")
spent = [dict(reading(98.5, 15), provider="claude-2"), dict(reading(99, 120), provider="claude")]
check(accounts.choose("claude", NOW, spent) == ("", "no account has a fresh reading with room left: the default"),
      "both within the reserve: the default, as before")
# (c) 30% free resetting in 10 h is preferred to 60% free resetting in 6 days: it loses its quota soonest
c_snap = [dict(reading(40, 144), provider="claude"), dict(reading(70, 10), provider="claude-2")]
check(round(accounts.headroom(reading(70, 10), NOW)[0], 1) == 4.7, "(c) 28% above the reserve over 10/168 of a week")
check(accounts.choose("claude", NOW, c_snap)[0] == "claude-2", "(c) the account that resets sooner is preferred")
check(accounts.choose_any(["claude"], NOW, c_snap)[:2] == ("claude", "claude-2"), "(c) across the pool too")
sh = accounts.shares(pair, ["claude"], NOW, c_snap)
check(sh[("claude", "claude-2")]["share"] > sh[("claude", "")]["share"] > 0, f"(c) and the larger share: {sh}")
# (d) readings either side of the threshold do not swing a role back and forth: the share fades to nothing at the
# reserve (no jump to pull a role back), and a role moved off is never drawn back by a reading just under it
load = dict(pair)
seq = [98.1, 97.9, 98.1, 97.9]
moves = []
for used in seq:
    snap_d = [dict(reading(used, 15), provider="claude-2"), dict(reading(50, 120), provider="claude")]
    for acct in ("claude-2", ""):
        if load[("claude", acct)] and (pick := accounts.balance_pick("claude", acct, load, False, ["claude"], NOW, snap_d)):
            load[("claude", acct)] -= 1
            load[pick[:2]] = load.get(pick[:2], 0) + 1
            moves.append((acct, pick[1]))
            break  # one quota move per quorum run
check(moves and all(m == ("claude-2", "") for m in moves), f"(d) every move is off the spent account: {moves}")
check(load == {("claude", ""): 4, ("claude", "claude-2"): 0}, f"(d) and none comes back: {load}")
sh = accounts.shares(load, ["claude"], NOW, [dict(reading(97.9, 15), provider="claude-2"),
                                             dict(reading(50, 120), provider="claude")])
check(round(sh[("claude", "claude-2")]["target"]) == 0, f"(d) a reading just under the reserve draws nothing: {sh}")
# the 5 h window against the week: a nearly spent week binds a fresh 5 h window; a 5 h window near its own reset does
# not move roles; a 5 h window part used shares out placed roles by the week alone
both = lambda u5, l5, uw, lw: {"rows": [{"bucket": "b", "windows": [  # noqa: E731
    {"name": "5h", "used_percent": u5, "resets_at": None if l5 is None else NOW + l5 * 3600, "minutes": 300},
    {"name": "week", "used_percent": uw, "resets_at": NOW + lw * 3600, "minutes": WEEK}]}], "stale": False, "error": ""}
h, why = accounts.headroom(both(0, None, 97, 72), NOW)
check(round(h, 3) == 0.023 and why.startswith("week 97%"), f"a nearly spent week binds a fresh 5 h window: {h} {why}")
ride = both(99, 1 / 6, 40, 100)  # 5 h at 99%, resetting in 10 min
check(accounts.near_limit(ride, NOW) == "", "a 5 h window at its limit but resetting within the grace: its roles ride it out")
check(accounts.headroom(ride, NOW)[0] == 0.0, "but a new session does not start there")
check(accounts.near_limit(both(99, 2, 40, 100), NOW) == "5h 99% used", "with 2 h to go it is near, and its roles move")
r_snap = [dict(ride, provider="claude-2"), dict(reading(40, 100), provider="claude")]
check(accounts.balance_pick("claude", "claude-2", pair, False, ["claude"], NOW, r_snap) is None, "no churn at a 5 h reset")
check(accounts.balance_pick("claude", "", pair, False, ["claude"], NOW, r_snap) is None,
      "nor onto it: an account within its reserve now takes no new session")
part = both(70, 3, 40, 100)
check(accounts.headroom(part, NOW, held=True)[1].startswith("week") and accounts.headroom(part, NOW)[1].startswith("5h"),
      "placed roles are shared by the week; a new session is placed by the tighter 5 h window")
# 2026-11-19, 21:12Z: claude-2 at 82% of its week with 15.8 h left, both 5 h windows fresh. The paced score read "no
# account has room" for both; now claude-2, whose 16% above the reserve would expire soonest, is picked on the tie
n_snap = [dict(both(0, None, 30, 96), provider="claude"), dict(both(0, None, 82, 15.8), provider="claude-2")]
acct, why = accounts.choose("claude", NOW, n_snap)
check(acct == "claude-2", f"the 2026-11-19 case spends claude-2 down: {acct} ({why})")
RES_CFG = os.path.join(T, "res.toml")
open(RES_CFG, "w").write(open(TWO_CFG).read().replace('select = "balance"', 'select = "balance"\nreserve_pct = 5'))
use(RES_CFG)
check(accounts.near_threshold("week") == 95 and accounts.near_limit(reading(96, 15), NOW) == "week 96% used",
      "[accounts] reserve_pct sets the reserve")
use(TWO_CFG)

# ---- 6. records and icons ------------------------------------------------------------------------------------------
spec = ShoalSpec.from_dict({"sid": "acct-test", "roles": [{"slug": "x", "ecosystem": "claude", "account": "claude-2"}]}) \
    if hasattr(ShoalSpec, "from_dict") else None
r = spec.roles[0] if spec else Role(slug="x", ecosystem="claude", account="claude-2")
check(r.account == "claude-2", "a role records its account")
check(spec is None or spec.to_dict()["roles"][0]["account"] == "claude-2", "and saves it")
from cli import parse_role  # noqa: E402
check(parse_role("x,claude,X,/d.md,account=claude-2").account == "claude-2", "--role takes account=")
check(ui_app.program_key("claude", "claude-2") == "claude#2" and ui_app.program_key("claude", "") == "claude",
      "a plan names a second account's card with its badge")
svg = '<svg viewBox="0 0 24 24"><path d="M0 0"/></svg>'
b = ui_app.badged_svg(svg, "2")
check(b.endswith("</svg>") and "<circle" in b and b.count("M") == 1 + 5, "a badge: a disc and the digit's five strokes")
check(ui_app.badged_svg(svg, "x").count("<path") == 1, "a non-digit badge is a plain disc")

print("test_accounts: ok")
