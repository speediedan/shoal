#!/usr/bin/env bash
# selftest_ui.sh: the UI read model (`ui status`/`ui line`), the viewer (`view`) and the Herdr adapter
# (docs/ui.md). Isolated like the other suites: scratch host config and data root, a local bare
# ledger remote, synthetic start docs, SHOAL_FAKE_SESSIONS for liveness, and a FAKE herdr socket
# server (a Python stub that records every method), so no herdr, claude, opencode or network is
# touched. Proves: the read model writes nothing (ledger HEAD and files unchanged), can_progress
# reasons from harness state, env hygiene of the viewer, idempotent `ui open`, a feed tick that
# reports state and tokens, and that the adapter never calls an input or close method.
#   usage: selftest_ui.sh [scratch-dir]
set -uo pipefail
TESTD="$(cd "$(dirname "$0")" && pwd)"
SHOALD="$(cd "$TESTD/../shoal" && pwd)"
. "$TESTD/selftest_lib.sh"
S="${1:-${TMPDIR:-/tmp}/shoal-ui-selftest-$$}"
exec 9>"/tmp/shoal-selftest-uiselftest.lock"; flock -w 1800 9 || { echo "SELFTEST FAIL: another uiselftest run holds the lock" >&2; exit 1; }
rm -rf "$S" /tmp/uiselftest; mkdir -p "$S/root" "$S/data" "$S/remote"
shoal_test_setup "$S"
export XDG_RUNTIME_DIR="$S/run"  # the UI status cache lives here; never the real one
ROOT="$S/root"; SID=uiselftest; SPEC="$ROOT/shoals/$SID/shoal.json"; A="$S/cloneA"
export SHOAL_SPEC="$SPEC"
H="python3 $SHOALD/cli.py"
fail() { echo "SELFTEST FAIL: $*" >&2; exit 1; }
BGPIDS=()
trap 'rc=$?; kill "${BGPIDS[@]}" 2>/dev/null; shoal_scratch_exit $rc "$S"' EXIT
check() { local pat=$1; shift; local out; out=$("$@" 2>&1 || true); grep -q -- "$pat" <<<"$out" || fail "expected '$pat' in: $* :: $(tail -c 800 <<<"$out")"; }

git init -q --bare "$S/remote/q.git"; git clone -q "$S/remote/q.git" "$A" 2>/dev/null
( cd "$A" && git commit -q --allow-empty -m init && git push -q origin HEAD 2>/dev/null )
mkdir -p "$ROOT/shoals/$SID"
DOC=$(shoal_doc uirole)
cat > "$SPEC" <<JSON
{"shoal":"$SID","dir":"$WORK","incarnation":2,"repos":["example/repo"],
 "ledger":{"repo":"$S/remote/q.git","dir":"$A"},
 "features":{"workwake":true,"waitgate":false},
 "roles":[
  {"slug":"cl","ecosystem":"claude","title":"cl","doc":"$DOC","fill":"self","session":"c1a2b3c4-0000"},
  {"slug":"oc","ecosystem":"opencode","title":"oc","doc":"$DOC","fill":"assigned","session":"ses_oc1"},
  {"slug":"dead","ecosystem":"claude","title":"dead","doc":"$DOC","fill":"self","session":"deadbeef-0000"},
  {"slug":"parked","ecosystem":"claude","title":"parked","doc":"$DOC","fill":"self","session":""},
  {"slug":"far","ecosystem":"claude","title":"far","doc":"$DOC","fill":"self","session":"farfar00","server":"other-host.invalid"}
 ],"generations":[{"gen":"r3","incarnation":2,"started_utc":"2026-10-01T00:00:00Z","ended_utc":"","sessions":{},"run":{}}]}
JSON
$H ledger-init --spec "$SPEC" >/dev/null || fail "ledger-init"
$H offer --shoal $SID --spec "$SPEC" --to oc --item example/repo#7:fix --no-sync >/dev/null || fail "offer"
$H queue --shoal $SID --spec "$SPEC" --slug cl --active example/repo#3:fix --next example/repo#4:fix --no-sync >/dev/null 2>&1 || true
export SHOAL_FAKE_SESSIONS='{"claude": [{"sessionId": "c1a2b3c4-0000-1111", "id": "c1a2b3c4", "pid": 4242, "state": "blocked", "waitingFor": "input needed", "name": "cl"},
  {"sessionId": "deadbeef-0000-2222", "state": "stopped", "name": "dead"},
  {"sessionId": "f00dface-9999", "pid": 777, "state": "idle", "name": "standalone-x"}],
  "opencode": {"ses_oc1": "ses_oc1 status:idle directory:/x"}}'

echo "== 1 read model: contract v1, reasons from harness state, and it writes nothing"
HEAD0=$(git -C "$A" rev-parse HEAD); SUM0=$(cat "$A"/shoals/$SID/ledger/*.jsonl | sha256sum)
OUT=$($H ui status --shoal $SID --ledger-root "$ROOT" --json) || fail "ui status rc"
python3 - "$OUT" <<'PY' || fail "status contract"
import json, sys
d = json.loads(sys.argv[1])
assert d["v"] == 1 and len(d["shoals"]) == 1, d
s = d["shoals"][0]
assert s["id"] == "uiselftest" and s["gen"] == "r3", s
r = {x["slug"]: x for x in s["roles"]}
assert r["cl"]["session"] == "blocked" and "blocked-on-question" in r["cl"]["can_progress"]["reasons"], r["cl"]
assert r["cl"]["needs_you"] is True
assert r["dead"]["session"] == "dead" and "dead-worker" in r["dead"]["can_progress"]["reasons"], r["dead"]
assert r["parked"]["status"] == "parked" and r["parked"]["can_progress"]["ok"], r["parked"]
assert r["oc"]["session"] == "idle" and r["oc"]["offers_open"] == 1, r["oc"]
assert r["cl"]["view"][-2:] == ["uiselftest", "cl"], r["cl"]["view"]
assert s["needs_you"] >= 2, s
# a role on another host has no local sidecar or harness row: never a local stall
assert r["far"]["session"] == "remote" and r["far"]["watcher"] == "remote", r["far"]
assert r["far"]["can_progress"]["ok"], r["far"]
print("contract ok")
PY
# A native prompt remains actionable when the harness tempo reads idle; an answer clears it.
python3 - "$SHOALD" "$ROOT" "$SID" <<'PY2' || fail "idle prompt classification"
import sys, os, json
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_status
fake = json.loads(os.environ["SHOAL_FAKE_SESSIONS"])
row = fake["claude"][0]
row["tempo"] = "idle"
for pending in (True, False):
    row["waitingFor"] = "input needed" if pending else None
    os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps(fake)
    doc = ui_status.status([sys.argv[3]], root=sys.argv[2], opencode_probe=False)
    role = next(r for r in doc["shoals"][0]["roles"] if r["slug"] == "cl")
    assert role["session"] == "idle"
    assert ("blocked-on-question" in role["can_progress"]["reasons"]) == pending, role
print("idle prompt classification ok")
PY2
# a stopped session while a restart holds the role's lock is the restart's window, not a dead worker: no Needs you
# (measured 2026-11-27: each handoff put its role in Needs you as dead-worker for about a minute)
python3 - "$SHOALD" "$ROOT" "$SID" <<'PY2' || fail "restart window reads restarting"
import fcntl, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_status
from roles import state_dir
os.makedirs(state_dir(sys.argv[3]), exist_ok=True)
lock = open(os.path.join(state_dir(sys.argv[3]), "context-restart-dead.lock"), "a")
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
try:
    doc = ui_status.status([sys.argv[3]], root=sys.argv[2], opencode_probe=False)
    role = next(r for r in doc["shoals"][0]["roles"] if r["slug"] == "dead")
    reasons = role["can_progress"]["reasons"]
    assert "restarting" in reasons and "dead-worker" not in reasons, role
    assert role["needs_you"] is False and role["agent"]["group"] == "working", role
    assert role["agent"]["state"] == "restarting" and ui_status.status_label(role) == "RESTARTING", role
finally:
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()
doc = ui_status.status([sys.argv[3]], root=sys.argv[2], opencode_probe=False)
role = next(r for r in doc["shoals"][0]["roles"] if r["slug"] == "dead")
assert "dead-worker" in role["can_progress"]["reasons"], "with no restart running it is dead again"
print("restart window ok")
PY2
# the overview table carries each role's ecosystem (claude, opencode, codex, muse) as its own column
TXT=$($H ui status --shoal $SID --ledger-root "$ROOT" --width 200) || fail "ui status text rc"
grep -Eq '\| role +\| host +\| ecosystem +\| status' <<<"$TXT" || fail "overview table has no host and ecosystem columns: $TXT"
# a role on another host is never attached from here (sessions resolve through this host's harness), and gets no card
check "far runs on other-host.invalid: attach from that host's viewer" $H view $SID far --spec "$SPEC" --dry-run
python3 - "$SHOALD" "$SPEC" <<'PY2' || fail "remote roles get no card"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr, ui_view
from roles import ShoalSpec
spec = ShoalSpec.load(sys.argv[2])
assert "far" not in {r.slug for r in ui_herdr.viewable_roles(spec)}
assert ui_view._remote_host(spec.sid, "far", sys.argv[2]) == "other-host.invalid"
assert ui_view._remote_host(spec.sid, "cl", sys.argv[2]) == ""
print("remote cards ok")
PY2
# ... unless this host has an ssh route to that host: then the card attaches by running that host's own
# `shoal view` over ssh (a stub ssh here records its argv and exits with $STUB_SSH_RC)
cat > "$S/ssh-stub" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${STUB_SSH_LOG:-/dev/null}"
case "$*" in *--rows-only*) [ -n "${STUB_SSH_OUT:-}" ] && cat "$STUB_SSH_OUT" ;; *"ui standalone"*) [ -n "${STUB_SSH_SA:-}" ] && cat "$STUB_SSH_SA" ;; esac
exit "${STUB_SSH_RC:-0}"
SH
chmod +x "$S/ssh-stub"
cp "$SHOAL_CONFIG" "$S/host-noroute.toml"
printf '\n[hosts."other-host.invalid"]\nssh = "u@other-host.invalid"\nresolve = "dns"\n' >> "$SHOAL_CONFIG"
OUT=$(SHOAL_SSH="$S/ssh-stub" $H view $SID far --spec "$SPEC" --dry-run) || fail "view far with a route rc :: $OUT"
python3 - "$OUT" "$S/ssh-stub" <<'PY2' || fail "view over a route"
import json, sys
a = json.loads(sys.argv[1])["argv"]
assert a[0] == sys.argv[2] and "-tt" in a and "BatchMode=yes" in a and "u@other-host.invalid" in a, a
assert a[-1] == "bash -lc 'shoal view uiselftest far'", a[-1]
print("view over a route ok")
PY2
STUB_SSH_LOG="$S/ssh.log" STUB_SSH_RC=0 SHOAL_SSH="$S/ssh-stub" python3 - "$SHOALD" "$SPEC" <<'PY2' || fail "routed cards"
import os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import routes, ui_herdr, ui_view
from roles import ShoalSpec
spec = ShoalSpec.load(sys.argv[2])
assert "far" in {r.slug for r in ui_herdr.viewable_roles(spec)}, "a routed remote role gets a card"
assert routes.reachable("other-host.invalid", force=True) is True
assert routes.reachable("nowhere.invalid") is None, "no route: None"
os.environ["STUB_SSH_RC"] = "255"
assert routes.reachable("other-host.invalid", force=True) is False
# an attach that fails fast says why and retries every ATTACH_RETRY_S; q gives up (no session is taken over)
ui_view.ATTACH_RETRY_S = 0
keys = iter(["r", "q"])
ui_view._getkey = lambda t, changed=None: next(keys)
import io, contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = ui_view.remote_attach("other-host.invalid", spec.sid, "far")
assert rc == 255 and buf.getvalue().count("host unreachable") == 2, buf.getvalue()
os.environ["STUB_SSH_RC"] = "1"
routes._store("reach-other-host.invalid", {"ok": True})
ui_view.routes = routes
orig = routes.reachable
routes.reachable = lambda server, force=False: True
keys = iter(["q"])
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = ui_view.remote_attach("other-host.invalid", spec.sid, "far")
assert rc == 1 and "attached elsewhere" in buf.getvalue(), buf.getvalue()
# reachable, but ssh's own exit 255: the connection ended, not a refused attach
os.environ["STUB_SSH_RC"] = "255"
keys = iter(["q"])
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = ui_view.remote_attach("other-host.invalid", spec.sid, "far")
assert rc == 255 and "connection ended" in buf.getvalue() and "attached elsewhere" not in buf.getvalue(), buf.getvalue()
os.environ["STUB_SSH_RC"] = "1"
routes.reachable = orig
attempts = [l for l in open(os.environ["STUB_SSH_LOG"]) if "shoal view uiselftest far" in l]
assert len(attempts) == 4, attempts
print("routed cards ok")
PY2
# live state of a routed remote role comes from its own host's rows (`ui status --rows-only`), pulled again once older
# than routes.STATUS_PULL_S (each feeder rebuild); a failed pull keeps the last good rows, marked stale
OUT=$($H ui status --shoal $SID --ledger-root "$ROOT" --rows-only --json) || fail "rows-only rc"
python3 - "$OUT" <<'PY2' || fail "rows-only is this host's rows only"
import json, sys
d = json.loads(sys.argv[1]); r = {x["slug"] for x in d["shoals"][0]["roles"]}
assert "far" not in r and "cl" in r and "usage" not in d, (r, list(d))
print("rows-only ok")
PY2
cat > "$S/far-rows.json" <<JSON
{"v": 1, "shoals": [{"id": "$SID", "roles": [{"slug": "far", "session_id": "farfar00", "session": "idle", "watcher": "alive",
 "can_progress": {"ok": true, "reasons": []}, "needs_you": false, "context_k": 42, "heartbeat_age_s": 30,
 "agent": {"group": "needs-you", "state": "question", "detail": "an open question prompt in its session"}}]}]}
JSON
rm -rf "$SHOAL_ROUTE_CACHE"
STUB_SSH_LOG="$S/pull.log" STUB_SSH_OUT="$S/far-rows.json" SHOAL_SSH="$S/ssh-stub" python3 - "$SHOALD" "$SPEC" "$ROOT" <<'PY2' || fail "remote status merge"
import os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import routes, ui_herdr, ui_status
def far():
    doc = ui_status.status(["uiselftest"], root=sys.argv[3])
    return next(x for x in doc["shoals"][0]["roles"] if x["slug"] == "far")
pulls = lambda: sum("--rows-only" in l for l in open(os.environ["STUB_SSH_LOG"]))
f = far()
assert f["session"] == "idle" and f["watcher"] == "alive" and f["context_k"] == 42, f
# one pull per feeder rebuild: a read inside STATUS_PULL_S reuses it, the next rebuild (one feed interval later) pulls
# again. At 30 s every other rebuild reused the last pull: a remote question reached the list once in 46 s (2026-11-25)
assert routes.STATUS_PULL_S < ui_herdr.FEED_INTERVAL_S and pulls() == 1, pulls()
far()
assert pulls() == 1, "a read inside STATUS_PULL_S pulls nothing"
import json
p = os.path.join(routes._cache_dir(), "status-other-host.invalid-uiselftest.json")
d = json.load(open(p)); d["t"] -= ui_herdr.FEED_INTERVAL_S; json.dump(d, open(p, "w"))
f = far()
assert pulls() == 2 and not f["remote_status"]["stale"], (pulls(), f["remote_status"])
# its group too: only its own host reads an open question from its transcript (2026-11-18: a role at a question on
# another host read working in the agents list here, from this host's own derivation)
assert f["agent"]["group"] == "needs-you" and f["agent"]["state"] == "question", f["agent"]
assert f["remote_status"]["ok"] and not f["remote_status"]["stale"], f["remote_status"]
# the host stops answering: the last good rows stay, marked stale once the cache has aged
os.environ["STUB_SSH_RC"] = "255"; os.environ.pop("STUB_SSH_OUT")
d = json.load(open(p)); d["t"] -= 60; d["pulled"] -= 200; json.dump(d, open(p, "w"))
f = far()
assert f["session"] == "idle" and f["remote_status"]["stale"] and not f["remote_status"]["ok"], f
# and a failed pull is retried at STATUS_CACHE_S, so a host that is down does not hold up every rebuild
n = pulls()
d = json.load(open(p)); d["t"] -= ui_herdr.FEED_INTERVAL_S; json.dump(d, open(p, "w"))
far()
assert pulls() == n, "one rebuild on: not retried"
d["t"] -= routes.STATUS_CACHE_S; json.dump(d, open(p, "w"))
far()
assert pulls() == n + 1
print("remote status merge ok")
PY2
# a spec written before the wake relay's retirement (features.relay, health.relay_fallback, a wake-relay role, local
# and on another host whose rows still carry relay_alive): it loads, and the UI shows no relay row, condition,
# summary field, tab-line segment or Herdr token
python3 - "$SPEC" "$S/relay-spec.json" <<'PY2' || fail "old relay spec"
import json, sys
d = json.load(open(sys.argv[1]))
d.setdefault("features", {})["relay"] = True
h = d["features"].get("health"); d["features"]["health"] = dict(h if isinstance(h, dict) else {}, relay_fallback=True)
d["roles"].append({"slug": "wake-relay", "ecosystem": "claude", "title": "wake-relay", "doc": d["roles"][0]["doc"],
                   "fill": "none", "session": "relay000", "server": "other-host.invalid"})
json.dump(d, open(sys.argv[2], "w"))
PY2
cat > "$S/relay-rows.json" <<JSON
{"v": 1, "shoals": [{"id": "$SID", "roles": [{"slug": "wake-relay", "session_id": "relay000", "session": "idle", "watcher": "none",
 "can_progress": {"ok": true, "reasons": []}, "needs_you": false, "context_k": null, "heartbeat_age_s": 5, "relay_alive": false}]}]}
JSON
rm -rf "$SHOAL_ROUTE_CACHE"
STUB_SSH_RC=0 STUB_SSH_OUT="$S/relay-rows.json" SHOAL_SSH="$S/ssh-stub" python3 - "$SHOALD" "$S/relay-spec.json" <<'PY2' || fail "old relay spec shows a relay"
import json, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_status, ui_herdr
from roles import ShoalSpec
s = ShoalSpec.load(sys.argv[2])
assert s.role("wake-relay") is None and not any(r.slug == "wake-relay" for r in ui_herdr.viewable_roles(s))
d = ui_status.shoal_doc(sys.argv[2], [], with_conditions=True, refresh_conditions=True)
assert "relay" not in d and all(r["slug"] != "wake-relay" for r in d["roles"]), d
assert all("relay" not in r and "relay_alive" not in r for r in d["roles"]), d["roles"]
assert not [c for c in (d.get("conditions") or {}).get("open", []) if "relay" in c["condition"] + c["slug"]], d["conditions"]
assert "shoal_relay" not in ui_herdr.shoal_tokens(d) and not [b for b in ui_status._shoal_bits(d) if "relay" in b]
doc = {"shoals": [d], "usage": {}}
assert "relay" not in ui_status.render_text(doc, 160) and "relay" not in ui_status.render_line(doc, 200)
print("old relay spec ok")
PY2
! $H ui herdr-config --client | grep -q 'shoal_relay' || fail "the Herdr client block still draws \$shoal_relay"
# standalone sessions saved on a routed host are mirrored here (label @host) and attach over ssh; a reachable
# host's list is the truth, an unreachable host's mirrors stay as they were
printf '{"v": 1, "host": "other-host.invalid", "sessions": [{"harness": "claude", "session": "abcd1234-5555", "label": "lapseat", "turn": "idle", "state": "idle"}]}' > "$S/sa.json"
rm -rf "$SHOAL_ROUTE_CACHE"
STUB_SSH_SA="$S/sa.json" SHOAL_SSH="$S/ssh-stub" XDG_CONFIG_HOME="$S/xdg-sa" python3 - "$SHOALD" <<'PY2' || fail "remote standalone"
import io, json, os, sys, contextlib; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import routes, ui_herdr
local = {"harness": "opencode", "session": "ses_local", "label": "mine"}
entries = [dict(local)]
changed, notes = ui_herdr.reconcile_remote_standalone(entries)
m = [e for e in entries if e.get("host")]
assert changed and len(m) == 1 and m[0]["label"] == "lapseat@other-host.invalid", entries
assert ui_herdr.standalone_argv(m[0])[-2:] == ["--host", "other-host.invalid"], ui_herdr.standalone_argv(m[0])
assert ui_herdr.remote_standalone_state(m[0]) == ("idle", "idle")
# the mirror never re-exports: this host's own list has only its local, open sessions
ui_herdr.save_standalone(entries + [{"harness": "claude", "session": "gone0000", "label": "closed", "dismissed": True}])
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ui_herdr.cmd_standalone(type("A", (), {"json": True})())
mine = json.loads(buf.getvalue())["sessions"]
assert [x["session"] for x in mine] == ["ses_local"], mine
# unreachable now: the mirror stays; reachable with an empty list: it goes
os.environ["STUB_SSH_RC"] = "255"; rm = routes._cache_dir(); [os.remove(os.path.join(rm, f)) for f in os.listdir(rm)]
changed, notes = ui_herdr.reconcile_remote_standalone(entries)
assert not changed and any(e.get("host") for e in entries) and "not reachable" in " ".join(notes), (entries, notes)
os.environ["STUB_SSH_RC"] = "0"; open(os.environ["STUB_SSH_SA"], "w").write('{"v": 1, "sessions": []}')
[os.remove(os.path.join(rm, f)) for f in os.listdir(rm)]
changed, notes = ui_herdr.reconcile_remote_standalone(entries)
assert changed and not any(e.get("host") for e in entries), entries
print("remote standalone ok")
PY2
cp "$S/host-noroute.toml" "$SHOAL_CONFIG"
# a single-host shoal reports no host beats even when the ledger holds an old one (a leftover read as a fault)
python3 - "$SHOALD" "$SPEC" "$S" <<'PY2' || fail "single-host beats"
import json, os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_status
from ledger import Ledger
from roles import ShoalSpec
spec = ShoalSpec.load(sys.argv[2])
Ledger(spec.sid, root=spec.ledger_dir, sync=False).append("shoal", "system", kind="host-beat", host="other-host.invalid",
                                                         instance="feedfacecafe")
d = json.load(open(sys.argv[2])); d["roles"] = [r for r in d["roles"] if r["slug"] != "far"]
one = os.path.join(sys.argv[3], "single-host-spec.json"); json.dump(d, open(one, "w"))
rows = ui_status.claude_rows()
multi = ui_status.shoal_doc(sys.argv[2], rows)
single = ui_status.shoal_doc(one, rows)
assert multi["multi_host"] and "other-host.invalid" in multi["hosts"], multi["hosts"]
assert not single["multi_host"] and single["hosts"] == {}, single["hosts"]
print("single-host beats ok")
PY2
# the fixture is multi-host (role far lives elsewhere): the host column names it, the header names home
grep -Eq '\| far +\| other-host.invalid +\| claude' <<<"$TXT" || fail "the remote role's host is not shown: $TXT"
grep -Eq '\| cl +\| [^|]+ +\| claude +\|' <<<"$TXT" || fail "cl row does not read ecosystem claude: $TXT"
grep -Eq '\| oc +\| [^|]+ +\| opencode +\|' <<<"$TXT" || fail "oc row does not read ecosystem opencode: $TXT"
grep -Eq '\| parked +\| [^|]+ +\| claude +\| parked +\| parked' <<<"$TXT" || fail "parked role missing from overview table: $TXT"
# the read model and the health quorum share their predicates: parked-work and watcher-dead agree
$H queue --shoal $SID --spec "$SPEC" --slug oc --wait user-feedback --holder maintainer --next example/repo#8:fix --no-sync >/dev/null 2>&1 || fail "park oc"
python3 - "$SHOALD" "$SPEC" <<'PY2' || fail "ui reasons drift from health.evaluate"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import health, ui_herdr, ui_status
from ledger import Ledger, View
from roles import ShoalSpec
spec = ShoalSpec.load(sys.argv[2])
view = View(Ledger(spec.sid, root=spec.ledger_dir, sync=False), spec)
rows = ui_status.claude_rows()
ev = {(c["slug"], c["condition"]) for c in health.evaluate(spec, view, health.claude_busy())
      if c["condition"] in ("parked-work", "watcher-dead")}
ui = set()
for r in spec.roles:
    if not r.session or ui_status.is_remote(r):
        continue
    row = ui_status.role_row(spec, view, r, rows, ui_status.utcnow())
    # its last ledger update as an absolute time (the card's shoal.updated): its last state or queue write
    want = max((view.current_queue(r.slug) or {}).get("ts", ""), (view.role_state(r.slug) or {}).get("ts", "")) or None
    assert row["status_ts"] == want and (want is None) == (row["status_age_s"] is None), (r.slug, row["status_ts"], want)
    if r.slug == "oc":
        assert want, "a role that wrote its queue has a last update"
    if row["session"] == "dead":
        continue  # the UI reports dead-worker; the quorum's dead-worker path is revive, not these two
    ui |= {(r.slug, c) for c in ("parked-work", "watcher-dead") if c in row["can_progress"]["reasons"]}
ev = {x for x in ev if x[0] not in ("dead", "far")}
assert ui == ev, (sorted(ui), sorted(ev))
assert ("oc", "parked-work") in ui, sorted(ui)
print("predicates agree:", sorted(ui))
# no watcher runs here, so every live role's is dead: one the quorum judges dormant reads watcher-dormant, never
# watcher-dead, and does not block (it read `!` beside a running job, 2026-11-07)
seen = 0
for r in spec.roles:
    if not r.session or ui_status.is_remote(r):
        continue
    for dormant in (True, False):
        health.watcher_dormant = lambda *a, d=dormant: d
        row = ui_status.role_row(spec, view, r, rows, ui_status.utcnow())
        rs = row["can_progress"]["reasons"]
        if dormant:
            assert "watcher-dead" not in rs, rs
            if "watcher-dormant" in rs:
                seen += 1
                assert row["needs_you"] or ui_herdr.herdr_state(row) != "blocked", (r.slug, rs)
        else:
            assert "watcher-dormant" not in rs, rs
assert seen, "some role's dead watcher was judged dormant"
PY2
HEAD0=$(git -C "$A" rev-parse HEAD); SUM0=$(cat "$A"/shoals/$SID/ledger/*.jsonl | sha256sum)
$H ui status --shoal $SID --ledger-root "$ROOT" --json >/dev/null || fail "ui status rc (2)"
[ "$(git -C "$A" rev-parse HEAD)" = "$HEAD0" ] || fail "ui status committed to the ledger"
[ "$(cat "$A"/shoals/$SID/ledger/*.jsonl | sha256sum)" = "$SUM0" ] || fail "ui status wrote a ledger line"
check "uiselftest: 3!" $H ui line --shoal $SID --ledger-root "$ROOT"
check "QUESTION" $H ui status --shoal $SID --ledger-root "$ROOT"
# a long-running pane reloads itself once shoal's code changes and the change has held for two checks
python3 - "$SHOALD" "$S" <<'PY2' || fail "CodeWatch"
import os, sys, time
sys.path.insert(0, sys.argv[1] + "/ui")
import ui_term
w = ui_term.CodeWatch(); w.pkg = sys.argv[2] + "/cw"; os.makedirs(w.pkg, exist_ok=True)
open(w.pkg + "/a.py", "w").write("x = 1\n"); w.stamp = w._stamp()
calls = []
os.execv = lambda *a: calls.append(a)
w.check(); assert not calls
os.utime(w.pkg + "/a.py", (time.time() + 5, time.time() + 5))
w.check(); assert not calls, "re-exec on the first sighting"
w.check(); assert calls, "no re-exec after the change held"
PY2
# colors follow the maintainer's scheme; idle with every next item blocked reads blocked:<kind>
python3 - "$SHOALD" <<'PY2' || fail "state colors / blocked label"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_status as u
assert u.state_color("BLOCKED") == u.RED and u.state_color("blocked:upstream") == u.RED and u.state_color("DEAD") == u.RED
assert u.state_color("wait:remote-ci") == u.ORANGE and u.state_color("idle") == u.ORANGE
assert u.state_color("active") == u.GREEN and u.state_color("working") == u.GREEN
r = {"can_progress": {"reasons": []}, "status": "idle", "sub": "",
     "next": [{"item": "a#1", "blocker": "upstream:gh-pr:o/r#1", "stale": None},
              {"item": "a#2", "blocker": "upstream:gh-pr:o/r#2", "stale": None}]}
assert u.status_label(r) == "blocked:upstream", u.status_label(r)
r["next"][1]["stale"] = True
assert u.status_label(r) == "idle"  # a stale blocker frees the item: not blocked
# a role waiting on its own job keeps the wait as its status even with a question out
q = {"can_progress": {"reasons": ["blocked-on-question", "waiting-on-you"]}, "status": "wait", "sub": "local-ci",
     "next": [], "session": "blocked", "needs_you": True}
assert u.status_label(q) == "wait:local-ci", u.status_label(q)
import ui_herdr
assert ui_herdr.herdr_state(q) == "blocked"  # a question beside its own job: the job runs on, and the question is yours
q["sub"] = "user-auth"
assert u.status_label(q) == "QUESTION" and ui_herdr.herdr_state(q) == "blocked"
t = u.ascii_table(["k", "v"], [["status", "idle"]], 40, paint={1: lambda v, row: u.state_color(v)})
assert u.ORANGE in t and all(len(l.replace(u.ORANGE, "").replace(u.RESET, "")) == len(t.splitlines()[0]) for l in t.splitlines())
PY2
# the prompt line editor: pre-filled default, cursor moves, insert, delete, paste, Escape cancels
OUT=$(python3 "$TESTD/ui_line_editor_check.py" "$SHOALD" 2>&1)
[ "$OUT" = "$(printf "%s\n" "'Y2026-10-13T09:00X-07:0pasted'" None "'keep'" "'abc'")" ] || fail "line editor :: $OUT"
# a role card is a field/value table
OUT=$(COLUMNS=90 python3 -c "import sys; sys.path.insert(0, '$SHOALD'); sys.path.insert(0, '$SHOALD/ui'); import ui_status, ui_view
ui_status.cached_status = lambda ids=None, force=False: ui_status.status(ids, '$ROOT', opencode_probe=False)
print(ui_view.card('$SID', 'cl'))" 2>&1)
grep -q '| field ' <<<"$OUT" && grep -q '| attention ' <<<"$OUT" || fail "card is not a table :: $OUT"
# the text view is an ASCII table fitted to the width it is given (wide: one table; narrow: two)
OUT=$($H ui status --shoal $SID --ledger-root "$ROOT" --width 160 2>&1)
grep -q '^| role ' <<<"$OUT" && grep -q '| attention ' <<<"$OUT" || fail "no status table :: $OUT"
awk -v w=160 'length($0) > w {exit 1}' <<<"$OUT" || fail "status table wider than 160"
OUT=$($H ui status --shoal $SID --ledger-root "$ROOT" --width 80 2>&1)
awk -v w=80 'length($0) > w && /^[|+]/ {exit 1}' <<<"$OUT" || fail "narrow status table wider than 80 :: $OUT"
grep -q '| last write ' <<<"$OUT" || fail "narrow layout missing its status table :: $OUT"
python3 - "$SHOALD" <<'PY2' || fail "ascii_table clipping"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_status
t = ui_status.ascii_table(["a", "b"], [["x" * 50, "keep"]], 30, flex=(0,))
assert all(len(l) <= 30 for l in t.splitlines()), t
assert "..." in t and "keep" in t, t
PY2
# a dashboard or card frame taller than its pane is fitted to it: no tick scrolls, so the scrollback never
# collects a copy of the usage table per refresh (a small VT model replays each frame)
python3 - "$SHOALD" <<'PY2' || fail "frame fit"
import os, re, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
os.environ["SHOAL_UI_COLOR"] = "1"  # SGR in the body: widths must be counted without it
import ui_status, ui_term

class Screen:
    """A small VT model: cursor home and CUP, ED 0/2/3, SGR ignored, deferred autowrap at `cols`, and a
    line feed on the last row that scrolls the top row into the scrollback (a tty maps \\n to CR LF)."""
    def __init__(self, cols, rows):
        self.cols, self.rows, self.x, self.y, self.wrap, self.scrolled = cols, rows, 0, 0, False, 0
        self.grid, self.scrollback = [[" "] * cols for _ in range(rows)], []
    def lf(self):
        self.x, self.wrap = 0, False
        if self.y == self.rows - 1:
            self.scrollback.append("".join(self.grid.pop(0)).rstrip()); self.grid.append([" "] * self.cols)
            self.scrolled += 1
        else:
            self.y += 1
    def write(self, s):
        for m in re.finditer(r"\x1b\[([0-9;?]*)([@-~])|(\n)|(\r)|([^\x1b\n\r])", s):
            if m.group(2):
                p, f = m.group(1), m.group(2)
                if f == "H":
                    r, _, c = p.partition(";")
                    self.y, self.x, self.wrap = int(r or 1) - 1, int(c or 1) - 1, False
                elif f == "J":
                    if p == "3":
                        self.scrollback = []
                    elif p == "2":
                        self.grid = [[" "] * self.cols for _ in range(self.rows)]
                    else:
                        raise AssertionError(f"ED {p!r} not modelled")
                elif f != "m":
                    raise AssertionError(f"CSI {p}{f} not modelled")
            elif m.group(3):
                self.lf()
            elif m.group(4):
                self.x, self.wrap = 0, False
            else:
                if self.wrap:
                    self.lf()
                self.grid[self.y][self.x] = m.group(5)
                if self.x == self.cols - 1:
                    self.wrap = True
                else:
                    self.x += 1
    def lines(self):
        return ["".join(r).rstrip() for r in self.grid]

now = time.time()
win = lambda pct: [{"name": n, "used_percent": pct, "resets_at": now + 3600 * (i + 1)} for i, n in enumerate(("5h", "week", "month"))]
usage = {"accounts": [{"provider": p, "stale": False, "age_s": 60, "rows": [{"bucket": p, "windows": win(10 * (i + 1))}]}
                      for i, p in enumerate(("codex", "claude", "muse", "opencode-go"))]}
roles = [{"slug": f"role-{i}", "harness": "claude", "host": "", "status": "idle", "sub": "", "session": "idle",
          "active": f"example/repo#{i}:fix", "next": [{"item": f"example/repo#{i + 10}:fix", "blocker": "", "stale": False}],
          "last_write_age_s": 60 * i, "asks": [], "offers_open": 0,
          "can_progress": {"ok": i % 2 == 0, "reasons": [] if i % 2 == 0 else ["parked-work"]}} for i in range(8)]
conds = [{"slug": f"role-{i % 8}", "condition": "watcher-dead", "detail": f"synthetic condition {i} " + "x" * 40} for i in range(16)]
doc = {"usage": usage, "shoals": [{"id": "example-shoal", "gen": "r1", "mode": {"offline": False, "freeze": False},
       "tooling": {"current": True}, "needs_you": 0, "stalled": 0, "asks_open": 0, "pages_24h": 0,
       "roles": roles, "conditions": {"open": conds}}]}
footer = "\x1b[2m12:00:00  [r] refresh  [m] menu  [q] shell\x1b[0m"
plain = lambda s: re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", s)
for cols, rows in ((160, 42), (100, 24), (60, 30)):
    body = ui_status.render_text(doc, width=cols)
    need = sum(max(1, -(-len(plain(ln)) // cols)) for ln in body.split("\n"))
    clipped = need > rows - 2  # the body, a blank row, the one-row footer
    assert clipped or cols == 160, (cols, rows, need)
    t = Screen(cols, rows)
    for _ in range(3):  # three refresh ticks
        t.write(ui_term.fit_frame(body, footer, cols, rows))
    shown = t.lines()
    assert t.scrolled == 0 and t.scrollback == [], (cols, rows, t.scrolled, t.scrollback[:3])
    assert sum(ln.startswith("Subscription usage") for ln in shown) == 1, (cols, rows, shown)
    assert shown[0].startswith("Subscription usage"), shown[0]
    assert shown[-1] == plain(footer), (cols, rows, shown[-1])
    assert any("more lines: enlarge the pane" in ln for ln in shown) == clipped, (cols, rows, need, shown)
# the model catches the bug: the old redraw (ED 2 and home, a frame taller than the pane) scrolls, and
# every tick leaves one more copy of the usage header in the scrollback
cols, rows = 100, 24
body = ui_status.render_text(doc, width=cols)
t = Screen(cols, rows)
for _ in range(3):
    t.write("\x1b[2J\x1b[H" + body + "\n\n" + footer + "\n")
assert sum(ln.startswith("Subscription usage") for ln in t.scrollback) > 1, t.scrollback
print("frame fit ok")
PY2
# a popup that fits closes on Enter (not only q), and the empty asks popup closes on one key
OUT=$(printf '\n' | python3 -c "import sys; sys.path.insert(0, '$SHOALD/ui'); import ui_term; ui_term.page('a\nb'); print('CLOSED')" 2>&1)
grep -q CLOSED <<<"$OUT" || fail "page() did not close on Enter :: $OUT"
grep -q 'act", "asks"]' "$TESTD/../plugins/shoal-herdr/herdr-plugin.toml" || fail "asks popup still double-paused"

# quiet-check classifies what a Claude transcript gained: turns, turn inputs, recaps
python3 - "$SHOALD" "$S/tx.jsonl" <<'PY2' || fail "transcript classification"
import json, sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_status
p = sys.argv[2]
open(p, "w").write(json.dumps({"type": "system", "subtype": "turn_duration"}) + "\n")
off = len(open(p, "rb").read())
with open(p, "a") as fh:
    for e in ({"type": "system", "subtype": "away_summary", "content": "recap"},
              {"type": "user", "message": {"content": [{"type": "text", "text": "wake"}]}},
              {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
              {"type": "assistant", "message": {"content": []}},
              {"type": "system", "subtype": "turn_duration"}):
        fh.write(json.dumps(e) + "\n")
t = ui_status.transcript_since(p, off)
assert t == {"turns": 1, "turn_inputs": 1, "recaps": 1, "other": 2}, t
print("transcript classes ok")
PY2

echo "== 2 viewer: argv per harness, never a resume; multiplexer env stripped; dead sessions refused"
check '"attach", "c1a2b3c4"' $H view $SID cl --spec "$SPEC" --dry-run
# a standalone Muse session: a UUID resumes; a name resumes or, the first time, starts a new session
check '"resume", "01a14091-3870-7923-b66b-d3bfd335dd4e"' env SHOAL_MUSE_BIN=/x/muse $H view --harness muse --session 01a14091-3870-7923-b66b-d3bfd335dd4e --dry-run
check '--disable-sandbox || exec' env SHOAL_MUSE_BIN=/x/muse $H view --harness muse --session infra-aux --dry-run
check '"resume", "01a14091-3870-7923-b66b-d3bfd335dd4e"' env SHOAL_CODEX_BIN=/x/codex $H view --harness codex --session 01a14091-3870-7923-b66b-d3bfd335dd4e --dry-run
check 'resume \\"$1\\" || exec' env SHOAL_CODEX_BIN=/x/codex $H view --harness codex --session infra-laptop --dry-run
# pick saves a seat without a 0.9.3 terminal and says how to open it; a dry run saves nothing; the job rides along
python3 - "$SHOALD" "$S" <<'PY2' || fail "pick saves without a 0.9.3 terminal"
import contextlib, io, os, sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
os.environ["XDG_CONFIG_HOME"] = os.path.join(sys.argv[2], "xdg-pick")
os.environ.pop("HERDR_SOCKET_PATH", None)
import ui_herdr
ns = lambda **k: types.SimpleNamespace(**{"harness": "claude", "session_id": "abcd1234-0000", "label": "notes", "cwd": "/srv/x",
                                          "job": "abcd1234", "save": True, "session": "", "dry_run": False, "no_open": False, **k})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_herdr.cmd_pick(ns(dry_run=True)) == 0
assert "[dry-run] would save" in buf.getvalue() and not ui_herdr.load_standalone(raw=True), buf.getvalue()
ui_herdr.Herdr = lambda *a: (_ for _ in ()).throw(AssertionError("no 0.9.3 here: nothing may open a card"))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_herdr.cmd_pick(ns()) == 0
e = next(x for x in ui_herdr.load_standalone(raw=True) if x["label"] == "notes")
assert e["job"] == "abcd1234" and e["cwd"] == "/srv/x" and "shoal ui app-open" in buf.getvalue(), (e, buf.getvalue())
PY2
# the app's Add session: a host's candidates as a view, and a plan that saves one there (a `ui pick`, which apply allows)
XDG_CONFIG_HOME="$S/xdg-addsess" python3 - "$SHOALD" <<'PY2' || fail "add-session plan"
import sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_actions, ui_herdr
ui_herdr.role_sessions = lambda: {"role-id"}
ui_herdr.candidates_standalone = lambda ex: (print("muse sessions unavailable: boom") or
                                             [{"harness": "claude", "session": "s1", "label": "notes", "state": "alive", "cwd": "/x", "job": "j1", "pid": 9}])
v = ui_actions.view("sessions", types.SimpleNamespace(shoal="", role=""))
assert v["sessions"] == [{"harness": "claude", "session": "s1", "label": "notes", "state": "alive", "cwd": "/x", "job": "j1", "model": "", "effort": ""}], v
assert v["notes"] == ["muse sessions unavailable: boom"], "a harness's complaint stays out of the JSON"
a = types.SimpleNamespace(harness="claude", session_id="s1", label="notes", cwd="/x", job="j1", model="", effort="", shoal="", role="")
args, cost, confirm = ui_actions.build("add-session", a)
assert args == ["ui", "pick", "--harness=claude", "--id=s1", "--label=notes", "--save", "--no-open", "--cwd=/x", "--job=j1"] and confirm, args
for bad in ({"harness": "nope"}, {"session_id": " "}, {"label": ""}):
    try:
        ui_actions.build("add-session", types.SimpleNamespace(**{**vars(a), **bad}))
        raise SystemExit(f"accepted {bad}")
    except ui_actions.ActError:
        pass
assert "add-session" in ui_actions.WRITE_VERBS and "sessions" in ui_actions.VIEW_VERBS
# New role: add-role from the dialog, checked before its plan (name, provider, commas, a start doc that briefs)
import os, tempfile
spec = types.SimpleNamespace(sid="sh-1", role=lambda s: object() if s == "core" else None)
ui_actions._spec = lambda sid: spec
import roles
roles.find_spec = lambda sid, explicit="": "/specs/sh-1/shoal.json"
d = tempfile.mkdtemp()
good = os.path.join(d, "plan_state.md")
open(good, "w").write("# lifecycle: plan_state\n\n## Mission\nx\n\n## Current state\ny\n\n## grants-needed\nnone\n")
r = lambda **k: types.SimpleNamespace(**{"shoal": "sh-1", "role": "", "slug": "lifecycle", "title": "role lifecycle", "doc": good,
                                         "ecosystem": "claude", "model": "", "effort": "high", "host": "", "fill": "", **k})
args, cost, confirm = ui_actions.build("add-role", r())
assert args == ["add-role", "--spec", "/specs/sh-1/shoal.json", f"--role=lifecycle,claude,role lifecycle,{good},effort=high"] and confirm, args
assert "first turn" in cost
ra = ui_actions.build("add-role", r(host="lane-b", fill="assigned"))
assert ra[0][-1].endswith(",effort=high,server=lane-b,fill=assigned") and "lane-b's checkout" in ra[1], ra
for bad, why in (({"slug": "Core!"}, "slug"), ({"slug": "core"}, "already a role"), ({"ecosystem": ""}, "provider"),
                 ({"title": "a, b"}, "comma"), ({"doc": os.path.join(d, "nope.md")}, "MISSING"), ({"fill": "x"}, "fill")):
    try:
        ui_actions.build("add-role", r(**bad))
        raise SystemExit(f"accepted {bad}")
    except ui_actions.ActError as exc:
        assert why in str(exc), (bad, exc)
open(good, "w").write("# notes\n")
try:
    ui_actions.build("add-role", r())
    raise SystemExit("a doc that would not brief was accepted")
except ui_actions.ActError as exc:
    assert "INCOMPLETE" in str(exc), exc
# the starter doc: New role writes one from guidance (doc-init), then adds the role; never over an existing file
import startdoc, contextlib, io
text = startdoc.starter("lifecycle", "Own the lifecycle verbs.\n\nKeep their docs honest.", "sh-1", "role lifecycle",
                        "read docs/handover.md; list the open issues", "push to branches (maintainer)", "Runs on claude.")
sd = os.path.join(d, "new", "plan_state.md")
os.makedirs(os.path.dirname(sd))
open(sd, "w").write(text)
assert startdoc.check(sd)["ok"], startdoc.check(sd)
import cli as _cli
assert not _cli._doc_problem(_cli.parse_role(f"lifecycle,claude,t,{sd}"), True) and not _cli._doc_problem(_cli.parse_role(f"lifecycle,claude,t,{sd}"), False), "it briefs"
assert "2. read docs/handover.md" in text and "- push to branches (maintainer)" in text and "## Mission\n\nOwn the lifecycle verbs." in text
assert "- None pending" in startdoc.starter("x", "m"), "no grants named: none pending"
na = lambda **k: types.SimpleNamespace(**{"path": sd, "role": "lifecycle", "mission": "m", "sid": "", "title": "", "next": "", "grants": "",
                                          "about": "", "force": False, "dry_run": False, **k})
with contextlib.redirect_stdout(io.StringIO()) as out:
    assert startdoc.cmd_doc_init(na()) == 1, "an existing file is refused"
assert open(sd).read() == text and "refused" in out.getvalue()
with contextlib.redirect_stdout(io.StringIO()):
    assert startdoc.cmd_doc_init(na(path=os.path.join(d, "x.txt"))) == 2, "a start doc is a .md file"
    assert startdoc.cmd_doc_init(na(path=os.path.join(d, "no", "such", "plan_state.md"))) == 2, "a typo makes no tree"
fresh = os.path.join(d, "fresh", "plan_state.md")
with contextlib.redirect_stdout(io.StringIO()):
    assert startdoc.cmd_doc_init(na(path=fresh, dry_run=True)) == 0 and not os.path.exists(fresh), "a dry run writes nothing"
    assert startdoc.cmd_doc_init(na(path=fresh)) == 0 and startdoc.check(fresh)["ok"]
# the plan: doc-init first, then add-role, previewed both, stopping at a failure
starter = r(doc=os.path.join(d, "later", "plan_state.md"), starter=True, guidance="own the lifecycle verbs", next_steps="a; b", grants="")
assert ui_actions.build("add-role", starter)[0][0] == "add-role", "a starter skips the doc check: the doc comes first"
pre = ui_actions.pre_steps("add-role", starter)
assert pre and pre[0][:2] == ["doc-init", os.path.join(d, "later", "plan_state.md")] and "--mission=own the lifecycle verbs" in pre[0], pre
assert ui_actions.pre_steps("add-role", r()) == [], "no starter: nothing before"
for bad, why in (({"guidance": ""}, "guidance"), ({"doc": sd}, "exists"), ({"host": "lane-b"}, "write and commit the doc first")):
    try:
        ui_actions.build("add-role", r(**{"starter": True, "guidance": "g", **bad}))
        raise SystemExit(f"accepted {bad}")
    except ui_actions.ActError as exc:
        assert why in str(exc), (bad, exc)
ran = []
ui_actions._shoal = lambda args, timeout=120: (ran.append(args) or types.SimpleNamespace(returncode=0, stdout="ok", stderr=""))
ui_actions._sweep = lambda: None
p = ui_actions.plan("add-role", starter)
assert [x[0] for x in ran] == ["doc-init", "add-role"] and all(x[-1] == "--dry-run" for x in ran), ran
assert p["command"].splitlines()[0].startswith("shoal doc-init") and p["command"].splitlines()[1].startswith("shoal add-role"), p["command"]
codes = iter([3, 0])
ui_actions._stream = lambda args, log, timeout=120: (next(codes), f"{args[0]} out")
ui_herdr.log_action = lambda args, code: None
res = ui_actions.apply(p["token"])
assert res["rc"] == 3 and "stopped: `doc-init` failed" in res["output"] and "add-role out" not in res["output"], res
# a name another session's seat holds is refused (pick --save would replace that seat); the same session again is fine
ui_herdr.load_standalone = lambda raw=False: [{"harness": "codex", "session": "other-9", "label": "notes"},
                                             {"harness": "claude", "session": "far-1", "label": "notes", "host": "lane-b"}]
try:
    ui_actions.build("add-session", a)
    raise SystemExit("a held name was accepted")
except ui_actions.ActError as exc:
    assert "already holds the codex session other-9" in str(exc), exc
ui_herdr.load_standalone = lambda raw=False: [{"harness": "claude", "session": "s1", "label": "notes"}]
assert ui_actions.build("add-session", a)[0][:2] == ["ui", "pick"], "re-adding the same session keeps its seat"
PY2
# a standalone seat's saved model and effort (ui pick --model/--effort, from muse-new --pick) ride every resume
mkdir -p "$S/xdg-view/shoal"
python3 - "$S" <<'PY2'
import json, sys
json.dump({"v": 1, "sessions": [{"harness": "muse", "session": "01a14091-3870-7923-b66b-d3bfd335dd4e",
           "label": "saved-seat", "model": "muse-test-9", "effort": "xhigh"}]},
          open(sys.argv[1] + "/xdg-view/shoal/ui-standalone.json", "w"))
PY2
check '"--model", "muse-test-9", "--reasoning-effort", "xhigh"' env XDG_CONFIG_HOME="$S/xdg-view" SHOAL_MUSE_BIN=/x/muse $H view --harness muse --session 01a14091-3870-7923-b66b-d3bfd335dd4e --label saved-seat --dry-run
check '"--reasoning-effort", "high"' env XDG_CONFIG_HOME="$S/xdg-view-none" SHOAL_MUSE_BIN=/x/muse $H view --harness muse --session 01a14091-3870-7923-b66b-d3bfd335dd4e --dry-run
# a blocked session with no prompt (waitingFor empty) is not a QUESTION, and keeps its ledger status
python3 - "$SHOALD" <<'PY2' || fail "blocked without a prompt"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_status
assert ui_status.pending_question({"waitingFor": "input needed"}, "x") is True
assert ui_status.pending_question({"state": "blocked"}, "x") is False
says = {"status": "idle", "sub": None, "next": [], "can_progress": {"reasons": ["blocked-says-waiting"]}}
assert ui_status.status_label(says) == "idle", ui_status.status_label(says)
assert ui_status.status_label({**says, "status": "wait", "sub": "queue-empty"}) == "wait:queue-empty"
import ui_herdr
mk = lambda s, n, r: {"session": s, "needs_you": n, "can_progress": {"reasons": r}}
assert ui_herdr.herdr_state(mk("working", True, ["waiting-on-you"])) == "working"  # busy wins over needs-you
assert ui_herdr.herdr_state(mk("blocked", True, ["blocked-on-question"])) == "blocked"
# Standalone cards use the same confirmed question detector as role cards, including idle
# tempo and active subagents. Answering clears QUESTION; raw blocked alone does not imply it.
entry = {"harness": "claude", "session": "fixture-session", "job": "fixture-job"}
base = {"sessionId": "fixture-session", "id": "fixture-job", "pid": 123, "state": "blocked"}
for tempo in ("blocked", "active", "idle"):
    row = dict(base, tempo=tempo, waitingFor="input needed")
    assert ui_herdr.standalone_state(entry, [row]) == ("QUESTION", "blocked")
assert ui_herdr.standalone_state(entry, [dict(base, state="done", tempo="idle")]) == ("idle", "idle")
assert ui_herdr.standalone_state(entry, [base]) == ("blocked", "blocked")
assert ui_herdr.standalone_state(entry, [dict(base, pid=None, waitingFor="input needed")])[0] == "dead"
# the feeder never waits on the provider probes behind conditions: a missing or stale cache returns at once
import json as _j, os as _o, tempfile, time as _t, types
cd = tempfile.mkdtemp(); st = types.SimpleNamespace(sid="condtest", ledger_dir="/nonexistent")
ui_status.BACKGROUND_CONDITIONS = True
t0 = _t.time(); r = ui_status.conditions(st, None, cd)
assert _t.time() - t0 < 1 and r.get("pending") and r["open"] == [], r
_j.dump({"ts": "2000-01-01T00:00:00Z", "open": [{"slug": "x"}]}, open(_o.path.join(cd, "ui-conditions.json"), "w"))
t0 = _t.time(); r = ui_status.conditions(st, None, cd)
assert _t.time() - t0 < 1 and r["open"] == [{"slug": "x"}], r  # the stale cache is served meanwhile
ui_status.BACKGROUND_CONDITIONS = False
# an open prompt on a session its subagents keep working is blocked; a job or CI wait still reads working
q = mk("working", True, ["blocked-on-question"])
assert ui_herdr.herdr_state(q) == "blocked", ui_herdr.herdr_state(q)
assert ui_herdr.herdr_state(dict(q, status="wait", sub="local-ci")) == "blocked"
assert ui_status.status_label(dict(q, status="wait", sub="user-auth", next=[], active="x")) == "QUESTION"
PY2
check 'CLAUDE_CODE_ENABLE_AWAY_SUMMARY' $H view $SID cl --spec "$SPEC" --dry-run
# the opencode viewer reads the server password from the server process's own environment
env OPENCODE_SERVER_PASSWORD=pw-selftest sleep 300 & SRVPID=$!; BGPIDS+=("$SRVPID")
OCV=$(SHOAL_FAKE_OPENCODE_SERVER="4096:$SRVPID" $H view $SID oc --spec "$SPEC" --dry-run)
kill $SRVPID 2>/dev/null
grep -q -- '"--server", "http://127.0.0.1:4096", "--session", "ses_oc1"' <<<"$OCV" || fail "opencode viewer argv: $OCV"
grep -q OPENCODE_PASSWORD <<<"$OCV" || fail "opencode viewer env: $OCV"
grep -q pw-selftest <<<"$OCV" && fail "viewer printed a credential value"
grep -q -- '--resume\|"resume"' <<<"$OCV$($H view $SID cl --spec "$SPEC" --dry-run)" && fail "a viewer resumes"
# a role whose worker is gone is still viewable: `claude attach` wakes it without a turn (section 7 checks the note);
# --dry-run here, so no real attach runs
check '"attach", "deadbeef"' $H view $SID dead --spec "$SPEC" --dry-run
check "no live session" $H view $SID parked --spec "$SPEC"
HERDR_PANE_ID=w1:p1 HERDR_SOCKET_PATH=/x ZELLIJ_SESSION_NAME=z python3 - "$SHOALD" <<'PY' || fail "env hygiene"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_view
e = ui_view.clean_env({"OPENCODE_PASSWORD": "x"})
assert not [k for k in e if k.startswith(("HERDR_", "ZELLIJ"))], sorted(e)
import config  # every harness probe's env (backends, claude_rows) drops pane identity too
assert not [k for k in config.tool_env() if k.startswith(("HERDR_", "ZELLIJ"))]
assert e["OPENCODE_PASSWORD"] == "x"
print("env ok")
PY

echo "== 3 herdr adapter against a recording fake socket: idempotent open, feed, allowed methods only"
export XDG_CONFIG_HOME="$S/xdg"; export SHOAL_HERDR_SESSION=uitest
SOCK="$XDG_CONFIG_HOME/herdr/sessions/uitest/herdr.sock"; mkdir -p "$(dirname "$SOCK")"
python3 - "$SOCK" "$S/herdr-calls.jsonl" "$SHOALD" <<'PY' &
import json, os, socket, sys
path, log, shoald = sys.argv[1], sys.argv[2], sys.argv[3]
ws, panes, n, fg = [], [], [0], {}
def walk(node, wid, tid, out):
    if node["type"] == "pane":
        n[0] += 1
        pid = f"{wid}:p{n[0]}"
        cmd = node.get("command") or ["bash"]
        # the real card process: the wrapper execs python on this checkout's cli.py
        fg[pid] = ([{"name": "python3", "argv": ["python3", os.path.join(shoald, "cli.py")] + cmd[1:]}]
                   if cmd[0].endswith("shoal-ui") else [{"name": os.path.basename(cmd[0]), "argv": cmd}])
        out.append({"pane_id": pid, "label": node.get("label"), "tab_id": tid, "workspace_id": wid})
    else:
        walk(node["first"], wid, tid, out); walk(node["second"], wid, tid, out)
def handle(req):
    m, p = req["method"], req.get("params") or {}
    open(log, "a").write(json.dumps({"method": m, "params": p}) + "\n")
    if m == "workspace.list":
        return {"workspaces": ws}
    if m == "workspace.create":
        w = {"workspace_id": f"w{len(ws) + 1}", "label": p.get("label"), "active_tab_id": f"w{len(ws) + 1}:t1"}
        ws.append(w); return {"workspace": w}
    if m == "workspace.rename":
        for w in ws:
            if w["workspace_id"] == p["workspace_id"]:
                w["label"] = p["label"]
        return {"type": "ok"}
    if m == "workspace.close":
        ws[:] = [w for w in ws if w["workspace_id"] != p["workspace_id"]]
        panes[:] = [q for q in panes if q["workspace_id"] != p["workspace_id"]]
        return {"type": "ok"}
    if m == "tab.close":
        panes[:] = [q for q in panes if q["tab_id"] != p["tab_id"]]
        return {"type": "ok"}
    if m == "pane.move":
        for q in panes:
            if q["pane_id"] == p["pane_id"]:
                q["tab_id"] = p["destination"]["tab_id"]
        return {"type": "ok"}
    if m == "tab.rename":
        return {"type": "ok"}
    if m == "test.close_pane":  # test hook: a card missing, as for a role added after the tab was built
        panes[:] = [q for q in panes if q["pane_id"] != p["pane_id"]]
        return {"type": "ok"}
    if m == "pane.get":
        return {"pane": next((q for q in panes if q["pane_id"] == p["pane_id"]), {})}
    if m == "layout.apply":
        if "tab_id" in p and "workspace_id" in p:
            return {"__error": "invalid_target"}
        wid = p.get("workspace_id") or p["tab_id"].split(":")[0]
        tid = p.get("tab_id") or f"{wid}:t{len(panes) + 9}"
        panes[:] = [q for q in panes if q["tab_id"] != tid]
        walk(p["root"], wid, tid, panes); return {"layout": {}}
    if m == "pane.list":
        return {"panes": [q for q in panes if not p.get("workspace_id") or q["workspace_id"] == p["workspace_id"]]}
    if m == "pane.process_info":
        return {"process_info": {"foreground_processes": fg.get(p["pane_id"], [{"name": "bash"}])}}
    if m == "test.set_fg":  # test hook: what an operator started in a pane
        fg[p["pane_id"]] = p["procs"]; return {"type": "ok"}
    return {"type": "ok"}
s = socket.socket(socket.AF_UNIX); s.bind(path); s.listen(8)
while True:
    c, _ = s.accept()
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = c.recv(65536)
        if not chunk: break
        buf += chunk
    if not buf: c.close(); continue
    req = json.loads(buf); res = handle(req)
    if "__error" in res:
        out = {"id": req["id"], "error": {"code": res["__error"], "message": "fake"}}
    else:
        out = {"id": req["id"], "result": res}
    c.sendall((json.dumps(out) + "\n").encode()); c.close()
PY
FAKE=$!; BGPIDS+=("$FAKE")
for i in 1 2 3 4 5 6 7 8 9 10; do [ -S "$SOCK" ] && break; sleep 0.3; done
[ -S "$SOCK" ] || fail "fake herdr socket did not start"
# an explicit session wins over a socket inherited from the pane the suite runs in
HERDR_SOCKET_PATH="$S/not-the-live-herdr.sock" \
  check "create workspace $SID: overview + 3 role cards" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
check "up to date (3 role cards)" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
# --reapply restarts idle cards on the current code, and refuses while a card is in use
check "re-apply roles tab: restart the cards on the current code" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone --reapply
python3 - "$SHOALD" <<'PY2' || fail "reapply must refuse an attached card"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
pid = next(p["pane_id"] for p in h.panes() if str(p.get("label", "")).endswith("/cl"))
h.call("test.set_fg", {"pane_id": pid, "procs": [{"name": "claude", "argv": ["claude", "attach", "x"]}]})
PY2
check "is in use" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone --reapply
# a role added while a card is attached opens in a tab of its own; the attached card is kept
python3 - "$SHOALD" "$S" <<'PY2' || fail "drop a card to stand in for a new role"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
gone = next(p for p in h.panes() if "/" in str(p.get("label", "")) and not str(p["label"]).endswith(("/cl", "/overview", "/ledger")))
h.call("test.close_pane", {"pane_id": gone["pane_id"]})
open(sys.argv[2] + "/gone", "w").write(gone["label"])
PY2
check "in a new tab" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
python3 - "$SHOALD" "$S" <<'PY2' || fail "new card in its own tab, attached card untouched"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
gone = open(sys.argv[2] + "/gone").read()
by = {p.get("label"): p for p in h.panes()}
cl = next(p for l, p in by.items() if str(l).endswith("/cl"))
assert gone in by and by[gone]["tab_id"] != cl["tab_id"], (gone, by.get(gone), cl)
print("attached add ok")
PY2
# the roles are now spread over two tabs though one holds them all: with the card still attached the
# stray card MOVES into the first tab (pane.move: nothing is replaced), instead of the refusal
check "move 1 card" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
python3 - "$SHOALD" <<'PY2' || fail "consolidated into one tab, attached card untouched"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
cards = [p for p in h.panes() if "/" in str(p.get("label", "")) and not str(p["label"]).endswith(("/overview", "/ledger"))]
assert len({p["tab_id"] for p in cards}) == 1, [(p["label"], p["tab_id"]) for p in cards]
assert any(str(p["label"]).endswith("/cl") for p in cards)
print("consolidate ok")
PY2
python3 - "$SHOALD" <<'PY2' || fail "reset the attached card"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
pid = next(p["pane_id"] for p in h.panes() if str(p.get("label", "")).endswith("/cl"))
h.call("test.set_fg", {"pane_id": pid, "procs": [{"name": "bash", "argv": ["bash"]}]})
PY2
# focused card: an action hands the focused pane to its popup; the popup resolves its role from it
python3 - "$SHOALD" <<'PY2' || fail "focused card"
import os, sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
pid = next(p["pane_id"] for p in h.panes() if str(p.get("label", "")).endswith("/cl"))
os.environ["SHOAL_UI_FOCUS_PANE"] = pid
assert ui_herdr.focused_role() == ("uiselftest", "cl"), ui_herdr.focused_role()
print("focused card ok")
# a workspace under the legacy `shoal:<id>` label is renamed to the short tag, not duplicated
h.call("workspace.create", {"label": "shoal:zz-20260101-000000"})
ws = ui_herdr.find_shoal_ws(h, "zz-20260101-000000")
assert ws and ws["label"] == "zz", ws
assert [w["label"] for w in h.workspaces()].count("zz") == 1
# a workspace labelled with the full id (an earlier stem collision) is renamed to the tag too
h.call("workspace.create", {"label": "yy-20260101-000000"})
ws = ui_herdr.find_shoal_ws(h, "yy-20260101-000000")
assert ws and ws["label"] == "yy" and not ui_herdr.find_ws(h, "yy-20260101-000000"), ws
print("legacy rename ok")
# the old shared `standalone` workspace closes only when every pane is ours (card, stub, idle shell)
w = h.call("workspace.create", {"label": "standalone"})["workspace"]
h.call("layout.apply", {"tab_id": w["active_tab_id"], "tab_label": "x", "root": {"type": "pane",
       "label": "standalone/old", "command": ui_herdr.shoal_argv("view", "--harness", "claude", "--session", "s", "--stub")}})
old = next(p for p in h.panes() if p.get("label") == "standalone/old")
assert ui_herdr.disposable(h, old["pane_id"])
h.call("test.set_fg", {"pane_id": old["pane_id"], "procs": [{"name": "vim", "argv": ["vim", "notes.md"]}]})
assert not ui_herdr.disposable(h, old["pane_id"])
msg = ui_herdr.migrate_standalone(h)
assert "in use" in msg[0] and ui_herdr.find_ws(h, "standalone"), msg
h.call("test.set_fg", {"pane_id": old["pane_id"], "procs": [{"name": "bash", "argv": ["bash"]}]})
assert "retire" in ui_herdr.migrate_standalone(h)[0] and not ui_herdr.find_ws(h, "standalone")
print("standalone migration allowlist ok")
# a retired shoal's workspace is released: closed when every pane is disposable, else relabelled
# with its full id, so a successor with the same stem never inherits it
import ui_status
real = ui_herdr.retired_ids
ui_herdr.retired_ids = lambda: ["old-20250101-000000"]
w1 = h.call("workspace.create", {"label": "old"})["workspace"]
h.call("layout.apply", {"tab_id": w1["active_tab_id"], "tab_label": "roles", "root": {"type": "pane",
       "label": "old-20250101-000000/r1", "command": ui_herdr.shoal_argv("view", "old-20250101-000000", "r1", "--stub")}})
busy = next(p for p in h.panes() if p.get("label") == "old-20250101-000000/r1")
h.call("test.set_fg", {"pane_id": busy["pane_id"], "procs": [{"name": "claude", "argv": ["claude", "attach", "x"]}]})
assert "relabel" in ui_herdr.release_retired(h, close=True)[0]
assert ui_herdr.find_ws(h, "old-20250101-000000") and not ui_herdr.find_ws(h, "old")
# a pane whose command exited (empty foreground: a dead stub) holds no work and must not keep the workspace
h.call("test.set_fg", {"pane_id": busy["pane_id"], "procs": []})
assert ui_herdr.disposable(h, busy["pane_id"]), "an empty foreground holds no work to lose"
assert "close" in ui_herdr.release_retired(h, close=True)[0]
assert not ui_herdr.find_ws(h, "old-20250101-000000")
ui_herdr.retired_ids = real
print("retired release ok")
PY2
# standalone sessions get one workspace each, named after the session; the old shared one retires
mkdir -p "$XDG_CONFIG_HOME/shoal"
printf '{"v":1,"sessions":[{"harness":"claude","session":"f00dface-9999","label":"my chat"}]}' > "$XDG_CONFIG_HOME/shoal/ui-standalone.json"
check "workspace 'my chat'" $H ui open --ledger-root "$ROOT" --shoal $SID
check "standalone standalone/my chat: open" $H ui open --ledger-root "$ROOT" --shoal $SID
[ "$(grep -c '"layout.apply"' "$S/herdr-calls.jsonl")" = 9 ] || fail "open is not idempotent (2 shoal tabs + 1 standalone + 2 test-made tabs + roles and overview on --reapply + overview on the refused --reapply + the attached-add tab; the consolidation moves the stray card, no apply): $(grep -c layout.apply "$S/herdr-calls.jsonl") applies"
# --reapply restarts an idle standalone stub on the current code too
check "restart on the current code standalone standalone/my chat" $H ui open --ledger-root "$ROOT" --shoal $SID --reapply
# a standalone session closed in the viewer stays closed across `ui open` (dismissed), and --show brings it back
python3 - "$SHOALD" <<'PY2' || fail "close the standalone workspace"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
w = next(w for w in h.workspaces() if w.get("label") == "my chat")
h.call("workspace.close", {"workspace_id": w["workspace_id"]})
PY2
check "standalone my chat: closed in the viewer, left closed" $H ui open --ledger-root "$ROOT" --shoal $SID
check "standalone my chat: closed in the viewer, left closed" $H ui open --ledger-root "$ROOT" --shoal $SID
python3 - "$SHOALD" "$XDG_CONFIG_HOME" <<'PY2' || fail "dismissed standalone stays closed"
import json, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
assert not any(p.get("label") == "standalone/my chat" for p in ui_herdr.Herdr().panes()), "re-created"
e = json.load(open(sys.argv[2] + "/shoal/ui-standalone.json"))["sessions"][0]
assert e["opened"] and e["dismissed"], e
# a fresh server (nothing labelled to compare with) never dismisses: a restore that lost every pane reopens them
class Fresh:
    def panes(self, *a): return []
    def call(self, m, p=None, timeout=0): raise AssertionError(m)
e2 = {"harness": "claude", "session": "feedface-1", "label": "x", "opened": True}
ui_herdr.open_standalone = lambda h, e, dry, reapply=False: "open " + e["label"]
assert ui_herdr.sync_standalone(Fresh(), [e2], set(), False, True, False) == ["open x"] and "dismissed" not in e2
assert "left closed" in ui_herdr.sync_standalone(Fresh(), [e2], set(), True, True, False)[0] and e2["dismissed"]
assert ui_herdr.sync_standalone(Fresh(), [e2], {"x"}, True, True, False) == ["open x"] and "dismissed" not in e2
print("dismissal ok")
PY2
check "open standalone standalone/my chat" $H ui open --ledger-root "$ROOT" --shoal $SID --show "my chat"
python3 -c "import json,sys; e=json.load(open(sys.argv[1]+'/shoal/ui-standalone.json'))['sessions'][0]; assert e['opened'] and 'dismissed' not in e, e" "$XDG_CONFIG_HOME" || fail "--show did not clear the dismissal"
# roles lay out in tabs of roles_per_tab cards; changing it re-lays them and closes a leftover tab
check "roles_per_tab = 2" $H ui set roles_per_tab 2
check "re-apply roles tabs: lay the roles out in tabs of the configured size" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
python3 - "$SHOALD" "$SID" <<'PY2' || fail "two role tabs"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
tabs = {p["tab_id"] for p in h.panes() if str(p.get("label", "")).startswith(sys.argv[2] + "/") and not p["label"].endswith(("/overview", "/ledger"))}
assert len(tabs) == 2, tabs
PY2
check "up to date (3 role cards in 2 tabs)" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
# auto_rebalance: `ui set` lays an open shoal's roles out at once (the feeder does within a minute)
check "uiselftest: re-apply roles tab: lay the roles out" env SHOAL_LEDGER_DIR="$ROOT" $H ui set roles_per_tab ""
check "up to date (3 role cards)" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
# the free card of a role no longer viewable is relaid away
python3 - "$SHOALD" "$SPEC" "$SID" <<'PY2' || fail "a removed role's card is relaid away"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
from roles import ShoalSpec
spec = ShoalSpec.load(sys.argv[2]); h = ui_herdr.Herdr(); sid = sys.argv[3]
cards = [p for p in h.panes() if str(p.get("label", "")).startswith(sid + "/") and not p["label"].endswith(("/overview", "/ledger"))]
nodes = [ui_herdr.role_node(spec, r) for r in ui_herdr.viewable_roles(spec)]
nodes.append(ui_herdr._node(sid + "/ghost", spec.dir, ui_herdr.shoal_argv("view", sid, "ghost", "--stub"), {}))
h.call("layout.apply", {"tab_id": cards[0]["tab_id"], "tab_label": "roles", "root": ui_herdr._grid(nodes)})
out = ui_herdr.ensure_shoal(h, spec)
assert any(f"remove {sid}/ghost" in ln for ln in out), out
assert not any(p.get("label") == sid + "/ghost" for p in h.panes()), "the ghost card was kept"
assert "up to date" in ui_herdr.ensure_shoal(h, spec)[0]
print("removed role ok")
PY2
check "up to date (3 role cards)" $H ui open --ledger-root "$ROOT" --shoal $SID --no-standalone
# role_order puts the named roles first; a card header shows the shoal tag and the role
check "role_order.$SID = cl" $H ui set role_order.$SID cl
python3 - "$SHOALD" "$SPEC" <<'PY2' || fail "role order"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
from roles import ShoalSpec
assert ui_herdr.role_tabs(ShoalSpec.load(sys.argv[2]))[0][1][0].slug == "cl"
PY2
$H ui set role_order.$SID "" >/dev/null
# the sidebar width setting reaches the client block, as columns or as a share the launcher resolves
check "sidebar_max_width = 50%" $H ui set sidebar_max_width 50%
check "# shoal-sidebar-max: 50%" $H ui herdr-config --client
check "sidebar_max_width = 48" $H ui set sidebar_max_width 48
check "^sidebar_max_width = 48" $H ui herdr-config --client
$H ui set sidebar_max_width "" >/dev/null
# the ledger strip takes ledger_share percent
python3 - "$SHOALD" "$SPEC" <<'PY2' || fail "ledger share"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr, ui_status
from roles import ShoalSpec
s = ShoalSpec.load(sys.argv[2])
o = ui_herdr.overview_root(s)
assert o["direction"] == "down" and o["ratio"] == 0.88, o
q = {"can_progress": {"reasons": ["stopped-active"]}, "status": "active", "sub": "", "next": []}
assert ui_status.status_label(q) == "ACTIVE?"
PY2
check "ui set: one of" $H ui set show_relay false  # the retired setting is refused
check '^agent_panel_sort = "priority"' $H ui herdr-config --client
check "agent_sort = spaces" $H ui set agent_sort spaces
check '^agent_panel_sort = "spaces"' $H ui herdr-config --client
$H ui set agent_sort "" >/dev/null
check "pane_borders = off" $H ui set pane_borders off
check '^pane_borders = "off"' $H ui herdr-config --client
$H ui set pane_borders "" >/dev/null
# a hidden shoal leaves every view (unless named) and its idle workspace closes; show brings it back
check "hidden shoals: $SID" $H ui hide $SID
OUT=$($H ui status --ledger-root "$ROOT" 2>&1); ! grep -q "$SID" <<<"$OUT" || fail "hidden shoal still in ui status :: $OUT"
check "$SID" $H ui status --ledger-root "$ROOT" --shoal $SID
check "close workspace 'uiselftest' of hidden shoal $SID" $H ui open --ledger-root "$ROOT" --no-standalone
check "hidden shoals: (none)" $H ui show $SID
check "create workspace" $H ui open --ledger-root "$ROOT" --no-standalone
SHOAL_LEDGER_DIR="$ROOT" $H ui feed --once >/dev/null || fail "feed --once"
python3 - "$S/herdr-calls.jsonl" <<'PY' || fail "feed reports / allowed methods"
import json, sys
calls = [json.loads(l) for l in open(sys.argv[1])]
ra = [c["params"] for c in calls if c["method"] == "pane.report_agent"]
assert {r["agent"] for r in ra} >= {"cl", "oc", "dead"}, ra
assert "far" not in {r["agent"] for r in ra}, ra  # a role on another host has no card here, so nothing to report
st = {r["agent"]: r["state"] for r in ra}
assert st["cl"] == "blocked" and st["dead"] == "blocked", st
md = [c["params"] for c in calls if c["method"] == "pane.report_metadata"]
assert all(m["source"] == "shoal" and m["ttl_ms"] > 0 for m in md) and md, md
assert any(m["tokens"].get("status") == "QUESTION" for m in md), md
assert all("mode" in m["tokens"] for m in md if m["tokens"].get("role")), md  # why a role reads working
assert any(c["method"] == "workspace.report_metadata" for c in calls)
allowed = {"workspace.list", "workspace.create", "layout.apply", "pane.list", "pane.process_info",
           "pane.report_agent", "pane.report_metadata", "workspace.report_metadata", "pane.get",
           "workspace.rename", "workspace.close", "tab.close", "tab.rename", "pane.move"}
md_shoal = {m["tokens"].get("shoal") for m in md if m["tokens"].get("role")}
assert md_shoal == {"uiselftest"}, md_shoal
bad = sorted({c["method"] for c in calls if not c["method"].startswith("test.")} - allowed)
assert not bad, bad
print("adapter ok")
PY
# a role pane whose foreground is a bare shell is not reported as an agent (Herdr clears such a report
# within a blink, so the role flashed into the agents list every tick); its tokens still go, and the card
# is reported again once something other than a shell runs in it
CLP=$(python3 - "$SHOALD" "$SID" <<'PY2'
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
h = ui_herdr.Herdr()
print(next(p["pane_id"] for p in h.panes() if str(p.get("label", "")).endswith("/cl")))
PY2
)
setfg() { python3 - "$SHOALD" "$CLP" "$1" <<'PY2'
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
ui_herdr.Herdr().call("test.set_fg", {"pane_id": sys.argv[2], "procs": [{"name": sys.argv[3], "argv": [sys.argv[3]]}]})
PY2
}
reports() { grep '"pane.report_agent"' "$S/herdr-calls.jsonl" | grep -c "\"agent\": \"cl\""; }
meta() { grep '"pane.report_metadata"' "$S/herdr-calls.jsonl" | grep -c '"role": "cl"'; }
setfg bash
R0=$(reports); M0=$(meta)
SHOAL_LEDGER_DIR="$ROOT" $H ui feed --once >/dev/null || fail "feed --once on a bare shell card"
[ "$(reports)" = "$R0" ] || fail "a bare shell card was reported as an agent"
[ "$(meta)" -gt "$M0" ] || fail "a bare shell card lost its tokens"
setfg python
SHOAL_LEDGER_DIR="$ROOT" $H ui feed --once >/dev/null || fail "feed --once on a live card"
[ "$(reports)" -gt "$R0" ] || fail "a live card was not reported as an agent"
echo "bare shell cards ok"
# state clarity: why a role reads working (mode glyph), attached-but-quiet Muse/Codex seats read idle, one card per label,
# and the legend says what the icons mean
python3 - "$SHOALD" <<'PY2' || fail "state clarity"
import json, os, sys, tempfile, time, types
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr, muse, codex_harness, backends
role = lambda **k: dict({"session": "idle", "status": "idle", "sub": "", "needs_you": False, "can_progress": {"reasons": []}}, **k)
assert ui_herdr.role_mode(role(session="working")) == ui_herdr.MODE_TURN
assert ui_herdr.role_mode(role(status="wait", sub="remote-ci")) == ui_herdr.MODE_JOB
assert ui_herdr.herdr_state(role(status="wait", sub="remote-ci")) == "working"
q = role(session="working", needs_you=True, can_progress={"reasons": ["blocked-on-question"]})
assert ui_herdr.role_mode(q) == "" and ui_herdr.herdr_state(q) == "blocked"
assert ui_herdr.role_mode(role()) == "" and ui_herdr.herdr_state(role()) == "idle"
# activity: an attached client with a journal that has not moved is quiet, a moving one active, an unreadable one unlabelled
d = tempfile.mkdtemp()
os.environ["SHOAL_MUSE_DATA"] = d
sid = "01a1aaaa-0000-7000-8000-000000000000"
os.makedirs(f"{d}/.msp-view-v1/{sid}")
j = f"{d}/.msp-view-v1/{sid}/journal-00000000.bin"
open(j, "w").write("x")
muse.busy = lambda s: True
muse.attached_client = lambda s: 4242
assert muse.status_line(sid).endswith("status:busy attached active"), muse.status_line(sid)
os.utime(j, (time.time() - 3600, time.time() - 3600))
assert muse.status_line(sid).endswith("status:busy attached quiet"), muse.status_line(sid)
os.remove(j)
assert muse.status_line(sid).endswith("status:busy attached"), muse.status_line(sid)
muse.attached_client = lambda s: 0
assert muse.status_line(sid).endswith("status:busy"), muse.status_line(sid)
# codex: the rollout file's age
cd = tempfile.mkdtemp()
os.environ["SHOAL_CODEX_HOME"] = cd
tid = "01a1bbbb-0000-7000-8000-000000000000"
os.makedirs(f"{cd}/sessions/2026/10/19")
rf = f"{cd}/sessions/2026/10/19/rollout-2026-10-19T00-00-00-{tid}.jsonl"
open(rf, "w").write("{}")
codex_harness.busy = lambda s: True
codex_harness.attached_client = lambda s: 99
assert codex_harness.status_line(tid).endswith("attached active")
os.utime(rf, (time.time() - 3600, time.time() - 3600))
assert codex_harness.status_line(tid).endswith("attached quiet")
# the standalone state follows those words
for line, want in (("x status:busy attached quiet", ("attached", "idle")), ("x status:busy attached active", ("working", "working")),
                   ("x status:busy", ("working", "working")), ("x status:idle", ("idle", "idle"))):
    backends.get = lambda harness, _l=line: types.SimpleNamespace(status=lambda *a, **k: _l)
    assert ui_herdr.standalone_state({"harness": "muse", "session": "s"}, []) == want, (line, want)
# one card per label: the later registration wins; pick --save replaces and says so
kept, dropped = ui_herdr.unique_by_label([{"harness": "codex", "session": "aaaa", "label": "seat"},
                                           {"harness": "claude", "session": "bbbb", "label": "seat"},
                                           {"harness": "muse", "session": "cccc", "label": "other"}])
assert [e["session"] for e in kept] == ["bbbb", "cccc"] and [e["session"] for e in dropped] == ["aaaa"]
before = ui_herdr.load_standalone(raw=True)
ns = lambda sess: types.SimpleNamespace(harness="claude", session_id=sess, label="dup-seat", cwd="", save=True, session="")
ui_herdr.cmd_pick(ns("dddd-1"))
ui_herdr.cmd_pick(ns("eeee-2"))
now = [e for e in ui_herdr.load_standalone(raw=True) if e.get("label") == "dup-seat"]
assert [e["session"] for e in now] == ["eeee-2"], now
ui_herdr.save_standalone(before)
# the legend and the sidebar row carry the mapping
lg = ui_herdr.legend_text(False)
assert "half-moon" in lg and ui_herdr.MODE_TURN in lg and ui_herdr.MODE_JOB in lg and "attached" in lg
assert "$mode" in ui_herdr.sidebar_block()
assert any(k == "legend" for k, _ in ui_herdr.MENU)
assert any(k == "grants" for k, _ in ui_herdr.MENU), "the palette manages standing grants"
print("state clarity ok")
PY2
kill $FAKE 2>/dev/null
# static guard: the adapter source never calls an input or close method on a pane
grep -nE 'call\("(pane\.send_|pane\.close|agent\.prompt|agent\.send_keys|pane\.run)' "$SHOALD/ui/"*.py \
  && fail "the UI adapter calls a pane input/close method"
unset SHOAL_HERDR_SESSION
# an empty scratch config from here on: the picker offers every saved standalone entry, so an unset
# XDG_CONFIG_HOME would read (and a --save would write) the operator's own registry
export XDG_CONFIG_HOME="$S/xdg-empty"

python3 - "$SHOALD" <<'PY2' || fail "picker filter / shoal tag"
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
slugs = {"cl", "oc", "tb-opencode"}
assert ui_herdr.internal_session("shoal-matcher-20261008T1200", slugs)
assert ui_herdr.internal_session("tb-opencode-r1", slugs) and ui_herdr.internal_session("cl-r12", slugs)
assert not ui_herdr.internal_session("Agent-ecosystem-neutrality Phase C", slugs)
assert not ui_herdr.internal_session("shoal-ui-explore", slugs)
ui_herdr._TAGS.clear(); ui_herdr._TAGS.update({"alpha-20260921-170946": "alpha"})
assert ui_herdr.shoal_tag("alpha-20260921-170946") == "alpha"
assert ui_herdr.shoal_tag("other-20261008-161310") == "other"
# a retired shoal with the same stem does not force the full id (the next incarnation retires it)
import json, os, tempfile, ui_status
root = tempfile.mkdtemp()
for sid, retired in (("grp-20260101-000000", "2026-01-02T00:00:00Z"), ("grp-20260201-000000", "")):
    os.makedirs(os.path.join(root, "shoals", sid))
    json.dump({"shoal": sid, "retired_utc": retired, "roles": []}, open(os.path.join(root, "shoals", sid, "shoal.json"), "w"))
os.environ["SHOAL_LEDGER_DIR"] = root
ui_herdr._TAGS.clear()
assert ui_herdr.shoal_tag("grp-20260201-000000") == "grp", ui_herdr._TAGS
assert "tab_bar_right" in ui_herdr.server_block() and "tab_bar_right" not in ui_herdr.client_block()
assert '"workspace"' not in ui_herdr.client_block().split("[ui.sidebar.spaces]")[0]
assert '$shoal"' in ui_herdr.client_block()
print("picker filter, tags and config placement ok")
# standalone naming: every harness gets a state from its own probe, so the feeder reports the
# session's label as its agent name (an unreported muse pane reads as the bare binary name)
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({
    "claude": [{"sessionId": "c1a2b3c4-0000-1111", "pid": 4242, "state": "blocked", "waitingFor": "input"}],
    "muse": {"mu-busy": "mu-busy status:busy attached", "mu-idle": "mu-idle status:idle last:ok rc:0"},
    "opencode": {"ses_oc9": "ses_oc9 status:busy directory:/x"}})
rows = ui_status.claude_rows()
assert ui_herdr.standalone_state({"harness": "claude", "session": "c1a2b3c4-0000"}, rows) == ("QUESTION", "blocked")
assert ui_herdr.standalone_state({"harness": "muse", "session": "mu-busy"}, rows) == ("working", "working")
assert ui_herdr.standalone_state({"harness": "muse", "session": "mu-idle"}, rows) == ("idle", "idle")
assert ui_herdr.standalone_state({"harness": "opencode", "session": "ses_oc9"}, rows) == ("working", "working")
assert ui_herdr.standalone_state({"harness": "muse", "session": "mu-absent"}, rows) == ("unknown", "idle")
print("standalone state ok")
PY2

echo "== 3b standalone picker: local Codex/Muse lists, metadata, errors and popup lifetime"
# a scratch registry: the operator's own saved seats must never reach the candidate list under test
XDG_CONFIG_HOME="$S/xdg-picker" python3 - "$SHOALD" "$S" <<'PY2' || fail "standalone picker"
import contextlib, io, json, os, pathlib, subprocess, sys, time, types
from unittest.mock import patch
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import backends, ui_herdr, ui_sessions, ui_status, ui_term, config
scratch = pathlib.Path(sys.argv[2])
server = scratch / "session-list-server"
log = scratch / "session-list-methods"
server.write_text("#!" + sys.executable + "\n" + '''import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    with open(os.environ['PICKER_TEST_LOG'], 'a') as f: f.write(method + '\\n')
    assert method in ('initialize', 'initialized', 'thread/list', 'session/list'), method
    if 'id' not in request: continue
    if method == 'initialize':
        assert request['params']['clientInfo']['name'] == 'shoal'
        result = {}
    else:
        if method == 'thread/list':
            assert not os.environ.get('OPENAI_API_KEY')
            # omitted, sourceKinds lists interactive threads only: a `codex-new` seat (codex exec) never shows
            assert 'exec' in request['params'].get('sourceKinds', []), request['params']
            result = {'data': [{'id': 'cd-seat', 'name': 'codex-seat', 'cwd': '/tmp/example'},
                               {'id': 'role-id', 'name': 'worker-r2', 'cwd': '/tmp/example'},
                               {'id': 'headless', 'source': 'exec', 'cwd': '/tmp/example'},
                               {'id': 'named-exec', 'name': 'exec-seat', 'source': 'exec', 'cwd': '/tmp/example'}]}
        else:
            assert not os.environ.get('META_API_KEY')
            result = {'sessions': [{'sessionId': 'mu-seat', 'name': 'muse-seat', 'kind': 'root',
                                   'workspaceRoot': '/tmp/example', 'modelId': 'example-model'},
                                  {'sessionId': 'child', 'name': 'child', 'kind': 'subagent'}]}
    print(json.dumps({'method': 'notice', 'params': {}}), flush=True)
    print(json.dumps({'id': request['id'], 'result': result}), flush=True)
''')
server.chmod(0o755)
env = {'SHOAL_CODEX_BIN': str(server), 'SHOAL_MUSE_BIN': str(server), 'PICKER_TEST_LOG': str(log),
       'OPENAI_API_KEY': 'synthetic-token', 'META_API_KEY': 'synthetic-token'}
# Each harness inherits its normal subscription environment with its own inference key removed.
with patch.dict(os.environ, env):
    codex = ui_sessions.stored_sessions('codex')
    muse = ui_sessions.stored_sessions('muse')
assert codex[0]['session'] == 'cd-seat' and codex[0]['label'] == 'codex-seat'
# a named headless thread is a seat; an unnamed one is a role turn or a matcher run
assert [e['session'] for e in codex] == ['cd-seat', 'role-id', 'named-exec'], codex
assert codex[-1]['label'] == 'exec-seat', codex[-1]
assert [e['session'] for e in muse] == ['mu-seat'] and muse[0]['model'] == 'example-model'
assert set(log.read_text().splitlines()) == {'initialize', 'initialized', 'thread/list', 'session/list'}
# A failed provider cannot hide another provider's sessions.
claude = {'sessionId':'cl-seat', 'pid':123, 'id':'job-123', 'name':'claude-seat', 'state':'working'}
with patch.object(backends.ClaudeBackend, '_agents', return_value=[claude]), \
     patch.object(ui_herdr, 'role_slugs', return_value={'worker'}), \
     patch.object(ui_herdr.subprocess, 'run', return_value=types.SimpleNamespace(stdout='{}', returncode=0)), \
     patch.object(ui_sessions, 'stored_sessions', side_effect=lambda h: {'codex': codex, 'muse': muse}.get(h, [])):
    cands = ui_herdr.candidates_standalone({'role-id'})
assert [(e['harness'], e['session']) for e in cands] == [('claude', 'cl-seat'), ('codex', 'cd-seat'), ('codex', 'named-exec'),
                                                     ('muse', 'mu-seat')], cands
# A registered backend participates without a menu branch or a particular transport.
class ExampleACP(backends.Backend):
    ecosystem = 'example-acp'
    def sessions(self):
        return [{'session':'acp-seat', 'label':'ACP seat', 'state':'saved', 'cwd':'/tmp/example'}]
with patch.dict(backends.BACKENDS, {'example-acp':ExampleACP}), \
     patch.object(backends.ClaudeBackend, '_agents', return_value=[]), \
     patch.object(ui_herdr, 'role_slugs', return_value=set()), \
     patch.object(ui_herdr.subprocess, 'run', return_value=types.SimpleNamespace(stdout='{}', returncode=0)), \
     patch.object(ui_sessions, 'stored_sessions', return_value=[]):
    assert ui_herdr.candidates_standalone(set())[0]['harness'] == 'example-acp'
assert backends.Backend().sessions() == [], 'unsupported discovery does not break other backends'

with patch.object(backends.ClaudeBackend, '_agents', return_value=[]), \
     patch.object(ui_herdr, 'role_slugs', return_value=set()), \
     patch.object(ui_herdr.subprocess, 'run', return_value=types.SimpleNamespace(stdout='{}', returncode=0)), \
     patch.object(ui_sessions, 'stored_sessions', side_effect=[codex, RuntimeError('listing failed'), []]):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf): available = ui_herdr.candidates_standalone({'role-id'})
    assert available[0]['harness'] == 'codex' and 'muse sessions unavailable' in buf.getvalue()

ns = types.SimpleNamespace(harness='', session_id='', label='', save=True, session='', pause=True, open=True)
opened = []
with patch.object(ui_herdr, 'candidates_standalone', return_value=cands), \
     patch.object(ui_herdr, '_choose', return_value=0), \
     patch.object(ui_herdr, 'load_standalone', return_value=[]), \
     patch.object(ui_herdr, 'save_standalone'), patch.object(ui_herdr, 'Herdr'), \
     patch.object(ui_herdr, 'open_standalone', side_effect=lambda h,e,**kw: opened.append(e) or 'opened'), \
     patch.object(ui_term, 'pause') as pause:
    assert ui_herdr.cmd_pick(ns) == 0
    assert opened[0]['job'] == 'job-123', 'interactive picks preserve the stable Claude job id'
    pause.assert_not_called()
    with patch.object(ui_herdr, '_choose', return_value=3):
        assert ui_herdr.cmd_pick(ns) == 0 and opened[-1]['model'] == 'example-model'
    with patch.object(ui_herdr, '_choose', return_value=None):
        assert ui_herdr.cmd_pick(ns) == 0
    pause.assert_not_called()
    with patch.object(ui_herdr, 'open_standalone', side_effect=ui_herdr.HerdrError('server unavailable')):
        assert ui_herdr.cmd_pick(ns) == 1
    pause.assert_called_once()
with patch.object(ui_herdr, 'candidates_standalone', return_value=[]), patch.object(ui_term, 'pause') as pause:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf): assert ui_herdr.cmd_pick(ns) == 1
    assert 'Codex, Muse' in buf.getvalue() and '--harness HARNESS --id ID' in buf.getvalue()
    pause.assert_called_once()
with patch.object(ui_herdr, 'focused_role', return_value=('', '')), \
     patch.object(ui_herdr, '_choose', return_value=next(i for i,x in enumerate(ui_herdr.MENU) if x[0]=='pick')), \
     patch.object(ui_herdr.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0)) as run:
    assert ui_herdr.cmd_menu(types.SimpleNamespace()) == 0
    assert run.call_args.args[0][-3:] == ['ui', 'pick', '--pause'], 'option 12 keeps failures visible'
start = time.monotonic()
try:
    ui_sessions._list([sys.executable, '-c', 'import time; time.sleep(60)'], config.tool_env(), 'thread/list', {}, timeout=0.05)
except TimeoutError:
    pass
else:
    raise AssertionError('listing timeout must be bounded')
assert time.monotonic()-start < 4, 'timed-out listing server is reaped promptly'
print('standalone picker ok')
PY2
# saved entries stay pickable when no harness lists them (a headless thread, an ended session) or they were
# dismissed; a re-pick keeps what was saved on the seat, and model/effort pass on only within one harness
XDG_CONFIG_HOME="$S/xdg-registry" python3 - "$SHOALD" <<'PY2' || fail "standalone registry picks"
import contextlib, io, json, os, sys, types
from unittest.mock import patch
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import backends, ui_herdr, ui_sessions
saved = [{'harness': 'codex', 'session': 'cx-unlisted', 'label': 'cx-seat', 'model': 'example-codex-model',
          'effort': 'high', 'doc': '/docs/cx.md', 'opened': True},
         {'harness': 'claude', 'session': 'cl-dismissed-1111', 'label': 'cl-seat', 'doc': '/docs/cl.md',
          'handover': 'pending', 'opened': True, 'dismissed': True},
         {'harness': 'claude', 'session': 'role-held-2222', 'label': 'held-seat', 'opened': True}]
ui_herdr.save_standalone(saved)
nothing = [patch.object(backends.ClaudeBackend, '_agents', return_value=[]),
           patch.object(ui_herdr, 'role_slugs', return_value=set()),
           patch.object(ui_herdr.subprocess, 'run', return_value=types.SimpleNamespace(stdout='{}', returncode=0)),
           patch.object(ui_sessions, 'stored_sessions', return_value=[])]
with contextlib.ExitStack() as st:
    for p in nothing:
        st.enter_context(p)
    cands = ui_herdr.candidates_standalone({'role-held'})
assert [(c['session'], c['state']) for c in cands] == [('cx-unlisted', 'registered'), ('cl-dismissed-1111', 'dismissed')], cands

def pick(cand):
    ns = types.SimpleNamespace(harness='', session_id='', label='', save=True, session='', pause=False, open=True)
    opened = []
    with patch.object(ui_herdr, 'candidates_standalone', return_value=[cand]), \
         patch.object(ui_herdr, 'role_sessions', return_value=set()), \
         patch.object(ui_herdr, '_choose', return_value=0), patch.object(ui_herdr, 'Herdr'), \
         patch.object(ui_herdr, 'open_standalone', side_effect=lambda h, e, **kw: opened.append(e) or 'opened'), \
         contextlib.redirect_stdout(io.StringIO()):
        assert ui_herdr._pick(ns) == 0
    return opened[0], {e['session']: e for e in ui_herdr.load_standalone(raw=True)}

# re-picking the dismissed entry reopens it with its doc and handover state; the dismissal is cleared
e, reg = pick({'harness': 'claude', 'session': 'cl-dismissed-1111', 'label': 'cl-seat', 'state': 'dismissed'})
got = reg['cl-dismissed-1111']
assert 'dismissed' not in got and got['doc'] == '/docs/cl.md' and got['handover'] == 'pending', got
assert e['doc'] == '/docs/cl.md', e
# a Claude session picked into the Codex seat's label keeps the seat's doc, never its Codex model or effort
e, reg = pick({'harness': 'claude', 'session': 'cl-new-3333', 'job': 'cl-new', 'label': 'cx-seat', 'state': 'idle'})
got = reg['cl-new-3333']
assert 'cx-unlisted' not in reg, 'one label, one card'
assert 'model' not in got and 'effort' not in got, got
assert got['doc'] == '/docs/cx.md', got
# within one harness the seat's model and effort carry over
ui_herdr.save_standalone(ui_herdr.load_standalone(raw=True) + [dict(saved[0], session='cx-old', label='cx2')])
e, reg = pick({'harness': 'codex', 'session': 'cx-new', 'label': 'cx2', 'state': 'saved'})
got = reg['cx-new']
assert got['model'] == 'example-codex-model' and got['effort'] == 'high' and got['doc'] == '/docs/cx.md', got
print('standalone registry picks ok')
PY2

echo "== 4 herdr config: managed block merges idempotently and refuses duplicate tables"
CFG="$S/herdr-config.toml"
printf '[theme]\nname = "nord"\n' > "$CFG"
$H ui herdr-config --client --write --path "$CFG" >/dev/null || fail "client block write"
$H ui herdr-config --client --write --path "$CFG" >/dev/null || fail "client block rewrite"
[ "$(grep -c 'shoal-ui managed block (shoal' "$CFG")" = 1 ] || fail "managed block duplicated"
grep -q 'name = "nord"' "$CFG" || fail "user config lost"
$H ui herdr-config --server --write --path "$S/server.toml" >/dev/null || fail "server block"
# both files are valid TOML (when this interpreter has a TOML reader; Python 3.10 may not)
python3 - "$CFG" "$S/server.toml" <<'PY2' || fail "managed config is not valid TOML"
import sys
try:
    import tomllib as t
except ImportError:
    try:
        import tomli as t
    except ImportError:
        print("toml check SKIP (no reader)"); sys.exit(0)
for f in sys.argv[1:]:
    d = t.loads(open(f).read())
assert d["session"]["resume_agents_on_restore"] is False
print("toml ok")
PY2
printf '[ui]\nfoo = 1\n' > "$S/conflict.toml"
check "already defines \[ui\]" $H ui herdr-config --client --write --path "$S/conflict.toml"
grep -q "resume_agents_on_restore = false" "$S/server.toml" || fail "server block lacks restore off"
head -1 "$S/server.toml" | grep -q "managed block" || fail "server block (top-level keys) must come first"

# doctor reads the config file this Herdr reads (HERDR_CONFIG_PATH), and an integration is a Claude HOOK:
# a permission rule that merely names a herdr script is not one
mkdir -p "$S/dochome/.claude"
printf '{"permissions": {"allow": ["Bash(/x/shoal-herdr-tmux.sh:*)"]}, "enabledPlugins": {"herdr-helper@x": true}}' > "$S/dochome/.claude/settings.json"
HOME="$S/dochome" HERDR_CONFIG_PATH="$S/server.toml" python3 - "$SHOALD" "$S/server.toml" <<'PY2' || fail "doctor config path and integrations"
import os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
def checks():
    return {n: (ok, d) for n, ok, d in ui_herdr.doctor_checks("doctorsess")}
c = checks()
assert c["agent resume on restore is off"] == (True, sys.argv[2]), c["agent resume on restore is off"]
assert c["no herdr agent integrations on this lane host"][0], c["no herdr agent integrations on this lane host"]
open(os.path.expanduser("~/.claude/settings.json"), "w").write('{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "herdr agent report"}]}]}}')
c = checks()
assert not c["no herdr agent integrations on this lane host"][0], c
os.environ["HERDR_CONFIG_PATH"] = os.path.join(os.path.dirname(sys.argv[2]), "absent.toml")
assert not checks()["agent resume on restore is off"][0]
print("doctor config path and integrations ok")
PY2

rm -rf /tmp/uiselftest
echo "== 5 local view provisioning (herdr-config --local, herdr-install --local) and the Herdr pin (herdr-get)"
# the local file: the user's own settings plus ONE merged block (server and client), idempotent, valid TOML
mkdir -p "$S/xdg-local/herdr"
printf '[theme]\nname = "nord"\n' > "$S/xdg-local/herdr/config.toml"
LC="$S/xdg-local/herdr/shoal-local.toml"
XDG_CONFIG_HOME="$S/xdg-local" SHOAL_LOCAL_HERDR_CONF="$LC" $H ui herdr-config --local --write >/dev/null || fail "local write"
cp "$LC" "$S/local-1.toml"
check "is current" env XDG_CONFIG_HOME="$S/xdg-local" SHOAL_LOCAL_HERDR_CONF="$LC" $H ui herdr-config --local --write
cmp -s "$LC" "$S/local-1.toml" || fail "local config not idempotent"
[ "$(grep -c 'shoal-ui managed block (shoal' "$LC")" = 1 ] || fail "local block duplicated"
grep -q 'name = "nord"' "$LC" || fail "user settings lost in the local file"
python3 - "$LC" <<'PY2' || fail "local config"
import sys
try:
    import tomllib as t
except ImportError:
    try:
        import tomli as t
    except ImportError:
        print("toml check SKIP (no reader)"); sys.exit(0)
d = t.loads(open(sys.argv[1]).read())
assert d["session"]["resume_agents_on_restore"] is False, "the server half (restore off) is in the local file"
assert "tab_bar_right" in d["ui"] and "sidebar" in d["ui"], "[ui] carries the server's status line and the client's sidebar"
print("local config ok")
PY2
# units carry HERDR_CONFIG_PATH; --dry-run reports and touches nothing
python3 - "$SHOALD" "$LC" <<'PY2' || fail "local units"
import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_herdr
for k in ("server", "feed"):
    t = ui_herdr.unit_text(k, sys.argv[2])
    assert f"Environment=HERDR_CONFIG_PATH={sys.argv[2]}" in t, t
assert "HERDR_CONFIG_PATH" not in ui_herdr.unit_text("server"), "a lane host's unit reads config.toml"
path = next(l for l in ui_herdr.unit_text("server").splitlines() if l.startswith("Environment=PATH="))[len("Environment=PATH="):]
assert len(path.split(":")) == len(set(path.split(":"))), f"duplicate PATH entries: {path}"
# doctor names where the plugin is really linked, and says when that is another checkout
listed = f"1 plugin installed:\n- shoal.herdr (shoal) enabled [local:{ui_herdr.PLUGIN_DIR}]\n"
assert ui_herdr.plugin_link_state(listed) == (True, ui_herdr.PLUGIN_DIR), ui_herdr.plugin_link_state(listed)
ok, why = ui_herdr.plugin_link_state("1 plugin installed:\n- shoal.herdr (shoal) enabled [local:/elsewhere/plugins/shoal-herdr]\n")
assert ok and "/elsewhere/plugins/shoal-herdr" in why and "this code is" in why, why
assert ui_herdr.plugin_link_state("0 plugins installed")[0] is False
print("local units ok")
PY2
printf '#!/bin/sh\necho "herdr ${FAKE_HERDR_VERSION:-0.9.3}"\n' > "$S/fake-herdr"; chmod +x "$S/fake-herdr"
UNITS0=$(ls ~/.config/systemd/user 2>/dev/null | md5sum)
OUT=$(XDG_CONFIG_HOME="$S/xdg-local" SHOAL_LOCAL_HERDR_CONF="$S/xdg-local/herdr/never.toml" SHOAL_HERDR_BIN="$S/fake-herdr" \
      $H ui herdr-install --local --dry-run) || fail "install --local --dry-run rc :: $OUT"
grep -q "\[dry-run\] local config .*never.toml: write" <<<"$OUT" || fail "dry-run plan :: $OUT"
[ ! -e "$S/xdg-local/herdr/never.toml" ] || fail "--dry-run wrote the local config"
[ "$(ls ~/.config/systemd/user 2>/dev/null | md5sum)" = "$UNITS0" ] || fail "--dry-run touched the user units"
# the pin: --check against a fake install (no network)
mkdir -p "$S/hprefix/bin"; cp "$S/fake-herdr" "$S/hprefix/bin/herdr"
check "installed=0.9.3 pin=0.9.3" env HERDR_PREFIX="$S/hprefix" $H ui herdr-get --check
if env HERDR_PREFIX="$S/hprefix" FAKE_HERDR_VERSION=0.9.2 $H ui herdr-get --check >/dev/null 2>&1; then fail "an off-pin herdr passed --check"; fi
python3 - "$SHOALD" <<'PY2' || fail "pin matches the plugin"
import re, sys; sys.path.insert(0, sys.argv[1] + "/ui")
import herdr_pin
m = re.search(r'min_herdr_version = "([^"]+)"', open(sys.argv[1] + "/../plugins/shoal-herdr/herdr-plugin.toml").read())
assert m and m.group(1) == herdr_pin.PIN, (m and m.group(1), herdr_pin.PIN)
print("pin ok")
PY2

echo "== 6 ui launch: the chooser from routes, both modes, fail fast on an unreachable host, never inside Herdr"
printf '#!/bin/sh\necho "herdr $*" >> "${STUB_HERDR_LOG:-/dev/null}"\n' > "$S/herdr-stub"; chmod +x "$S/herdr-stub"
cp "$SHOAL_CONFIG" "$S/host-launch.toml"
printf '\n[hosts."other-host.invalid"]\nssh = "u@other-host.invalid"\nresolve = "dns"\n' >> "$S/host-launch.toml"
LENV="SHOAL_CONFIG=$S/host-launch.toml SHOAL_SSH=$S/ssh-stub SHOAL_HERDR_BIN=$S/herdr-stub XDG_STATE_HOME=$S/state XDG_CONFIG_HOME=$S/xdg-launch"
check "not inside the Herdr viewer" env $LENV HERDR_SESSION=shoal $H ui launch --server local --dry-run
OUT=$(env -u HERDR_SOCKET_PATH -u HERDR_SESSION $LENV $H ui launch --server other-host.invalid --dry-run) || fail "launch remote dry-run :: $OUT"
grep -q "u@other-host.invalid 'bash -lc" <<<"$OUT" || fail "remote preparation over the route :: $OUT"
grep -q "exec $S/herdr-stub --remote u@other-host.invalid --session shoal --remote-keybindings server" <<<"$OUT" || fail "remote client argv :: $OUT"
OUT=$(env -u HERDR_SOCKET_PATH -u HERDR_SESSION $LENV $H ui launch --server local --dry-run) || fail "launch local dry-run :: $OUT"
grep -q "exec $S/herdr-stub --session shoal   (config $S/xdg-launch/herdr/shoal-local.toml)" <<<"$OUT" \
  || fail "a host with no shoal-herdr unit is provisioned for the local view :: $OUT"
[ ! -e "$S/state/shoal/launch.last" ] || fail "a dry run remembered a choice"
# a lane host (its unit reads config.toml): the server is left as it is; its own client reads the merged local file
mkdir -p "$S/xdg-lane/systemd/user" && printf '[Service]\nEnvironment=HERDR_SESSION=shoal\n' > "$S/xdg-lane/systemd/user/shoal-herdr.service"
OUT=$(env -u HERDR_SOCKET_PATH -u HERDR_SESSION $LENV XDG_CONFIG_HOME="$S/xdg-lane" $H ui launch --server local --dry-run) || fail "lane local dry-run :: $OUT"
grep -q "exec $S/herdr-stub --session shoal   (config $S/xdg-lane/herdr/shoal-local.toml)" <<<"$OUT" || fail "lane host client config :: $OUT"
[ ! -e "$S/xdg-lane/herdr/shoal-local.toml" ] || fail "a dry run wrote the lane client's config"
# unreachable: fails within the ssh timeout, says so with the doctor hint, never runs the client
rm -rf "$SHOAL_ROUTE_CACHE"
OUT=$(env -u HERDR_SOCKET_PATH -u HERDR_SESSION $LENV STUB_SSH_RC=255 STUB_HERDR_LOG="$S/herdr.log" \
      $H ui launch --server other-host.invalid 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "unreachable now .*shoal doctor" <<<"$OUT" || fail "unreachable host: rc $RC :: $OUT"
[ ! -s "$S/herdr.log" ] || fail "a client was attached to an unreachable host :: $(cat "$S/herdr.log")"
[ ! -e "$S/state/shoal/launch.last" ] || fail "a host that just failed became the remembered choice"
# attach-only probes too: no Herdr ssh error, the doctor hint instead
OUT=$(env -u HERDR_SOCKET_PATH -u HERDR_SESSION $LENV STUB_SSH_RC=255 STUB_HERDR_LOG="$S/herdr.log" \
      $H ui launch --server other-host.invalid --no-open 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "unreachable now .*shoal doctor" <<<"$OUT" && [ ! -s "$S/herdr.log" ] || fail "--no-open, unreachable: rc $RC :: $OUT"
# reachable: the client runs (the stub records it) and the choice is remembered
env -u HERDR_SOCKET_PATH -u HERDR_SESSION $LENV STUB_SSH_RC=0 STUB_HERDR_LOG="$S/herdr.log" \
      $H ui launch --server other-host.invalid --no-open >/dev/null 2>&1 || fail "reachable attach-only launch"
grep -q -- "--remote u@other-host.invalid --session shoal" "$S/herdr.log" || fail "the client did not run :: $(cat "$S/herdr.log")"
grep -qx "other-host.invalid" "$S/state/shoal/launch.last" || fail "a choice that worked was not remembered"
env $LENV python3 - "$SHOALD" "$S" <<'PY2' || fail "chooser"
import io, os, sys, contextlib; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import routes, ui_launch
assert ui_launch.candidates() == ["local", "other-host.invalid"], ui_launch.candidates()
routes._store("reach-other-host.invalid", {"ok": False})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    got = ui_launch.choose(read=lambda p: "")
import re
assert got == "other-host.invalid" and re.search(r"> remote +other-host\.invalid  \(unreachable now\) +2", buf.getvalue()), buf.getvalue()
# Original 36x13 ASCII outlines fit as a whole composition, or are omitted.
rows = [("local", "here, this host", False), ("remote", "other-host.invalid", True)]
assert len({len(r) for r in ui_launch._HEADER}) == 1
plain = ui_launch.dashboard(rows, 2, cols=200, lines=50, color=False, uni=True)
assert "███████╗" in plain and "\x1b[" not in plain and "▸ remote  other-host.invalid  (unreachable now)" in plain, plain
assert all(len(row) <= 200 for row in plain.split("\n"))
for cols, lines in ((72, 23), (90, 30), (160, 50)):
    picture = ui_launch.dashboard(rows, 1, cols=cols, lines=lines, color=False, uni=True).split("\n")
    assert len(picture) == lines and all(len(row) <= cols for row in picture)
    first = next(i for i, row in enumerate(picture) if row.strip())
    last = max(i for i, row in enumerate(picture) if row.strip())
    assert abs(first - (lines - 1 - last)) <= 1
    if cols < ui_launch._ASCII_COLS or lines < 40:
        assert not any(".---." in row for row in picture), "no tiny or partial fish"
for cols, lines in ((100, 30), (80, 24), (60, 20)):
    page = ui_launch.dashboard(rows, 1, cols=cols, lines=lines, color=False, uni=True)
    for text in ("which host serves the view?", "here, this host", "other-host.invalid", "stigmergic"):
        assert text in page, (cols, lines, text)
colored_full = ui_launch.dashboard(rows, 1, cols=160, lines=50, color=True, uni=True)
assert set(ui_launch._FISH_COLORS) <= set(re.findall(r"\x1b\[([\d;]+)m", colored_full))
full = ui_launch.dashboard(rows, 1, cols=120, lines=40, color=False, uni=True)
mw, mh = ui_launch.min_size(2)
assert (mw, mh) == (72, 23), "compact minimum, optional art never forces a giant window"
from unittest.mock import patch
with patch.object(ui_launch.os, "get_terminal_size", return_value=os.terminal_size((90, 30))), \
     patch.dict(os.environ, {"COLUMNS": "200", "LINES": "50"}):
    assert ui_launch.terminal_size() == (90, 30), "tty dimensions override stale inherited environment"
assert "\n" not in ui_launch._frame(full), "raw tty rendering never relies on newline conversion"
assert "\x1b[40;1H\x1b[2K" in ui_launch._frame(full), "each row is positioned and cleared explicitly"
feed = iter(["", "", "\x1b", "[", "B", "\r"])
assert ui_launch._choose_keys(["local", "other"], rows, 1, lambda: next(feed), lambda s: None, lambda: "") == "other", "poll timeouts redraw, never cancel"
drawn = []
feed = iter("\x1b[B\r")
assert ui_launch._choose_keys(["local", "other"], rows, 1, lambda: next(feed), drawn.append, lambda: "") == "other"
assert drawn == [1, 2], drawn
feed = iter("jkq")
assert ui_launch._choose_keys(["local", "other"], rows, 1, lambda: next(feed), lambda s: None, lambda: "") is None
feed = iter("t")
assert ui_launch._choose_keys(["local", "other"], rows, 1, lambda: next(feed), lambda s: None, lambda: "me@typed.example") == "me@typed.example"
feed = iter("2")
assert ui_launch._choose_keys(["local", "other"], rows, 1, lambda: next(feed), lambda s: None, lambda: "") == "other"
colored = ui_launch.dashboard(rows, 1, cols=100, color=True, uni=True)
assert len(set(re.findall(r"\x1b\[([\d;]+)m", colored))) >= 8, "each fish its own color, the header shaded"
narrow = ui_launch.dashboard(rows, 1, cols=40, color=False, uni=True)
assert "S H O A L" in narrow and "███" not in narrow and "_..-" not in narrow, narrow
assert all(len(l) <= 40 for l in narrow.splitlines()), [len(l) for l in narrow.splitlines()]
plain_ascii = ui_launch.dashboard(rows, 1, cols=100, color=False, uni=False)
assert plain_ascii.isascii() and "> local" in plain_ascii, "a stream that cannot encode box drawing gets ASCII"
with contextlib.redirect_stdout(io.StringIO()):
    assert ui_launch.choose(read=lambda p: "1") == "local"
    assert ui_launch.choose(read=lambda p: "me@typed.example") == "me@typed.example"
    assert ui_launch.choose(read=lambda p: "q") is None
assert ui_launch.is_local("local") and not ui_launch.is_local("other-host.invalid")
# a percent sidebar width becomes this window's columns
f = os.path.join(sys.argv[2], "sidebar.toml")
open(f, "w").write("[ui]\n# shoal-sidebar-max: 25%\nsidebar_max_width = 40\n")
ui_launch.resolve_sidebar(f, cols=200)
assert "sidebar_max_width = 50" in open(f).read(), open(f).read()
ui_launch.resolve_sidebar(f, cols=40)
assert "sidebar_max_width = 18" in open(f).read(), "floor of 18 columns"
# A real PTY reproduces inherited dimensions and disabled output newline conversion.
# Resize while selected, shrink below minimum, recover, then cancel an empty typed target.
import fcntl, pty, select, struct, subprocess, termios, time
master, slave = pty.openpty()
attrs = termios.tcgetattr(slave)
attrs[1] &= ~termios.OPOST
termios.tcsetattr(slave, termios.TCSANOW, attrs)
def resize(cols, lines):
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, cols, 0, 0))
resize(80, 24)
child = """import sys
sys.path.insert(0, sys.argv[1])
import ui_launch
rows = [('local', 'this host', False), ('remote', 'other-host.invalid', False)]
print('RESULT', ui_launch._choose_interactive(['local', 'other'], rows, 1), flush=True)
"""
env = dict(os.environ, COLUMNS="200", LINES="60")
env.pop("NO_COLOR", None)
p = subprocess.Popen([sys.executable, "-c", child, os.path.dirname(ui_launch.__file__)],
                     stdin=slave, stdout=slave, stderr=slave, env=env)
def read_until(marker):
    output = b""
    deadline = time.monotonic() + 8
    while marker not in output and time.monotonic() < deadline:
        if select.select([master], [], [], 0.1)[0]:
            output += os.read(master, 65536)
    assert marker in output, (marker, output[-2000:])
    return output
try:
    initial = read_until(b"\x1b[J")
    assert b"which host serves" in initial and b"Enlarge" not in initial
    assert b"\x1b[24;1H\x1b[2K" in initial and b"\n" not in initial
    os.write(master, b"j")
    selected_frame = read_until(b"\x1b[J")
    assert b"\x1b[1;7mremote" in selected_frame, "selection changes in the PTY"
    resize(32, 8)
    small = read_until(b"\x1b[J")
    assert b"Enlarge window to 72x23" in small and b"which host serves" not in small
    assert small.count(b"\x1b[8;23;72t") == 1, "one resize request, no loop"
    resize(110, 36)
    recovered = read_until(b"\x1b[J")
    assert b"\x1b[36;1H\x1b[2K" in recovered and b"\x1b[1;7mremote" in recovered
    os.write(master, b"t")
    read_until(b"ssh target: ")
    os.write(master, b"\n")
    assert b"which host serves" in read_until(b"\x1b[J"), "empty target repaints the overwritten frame"
    os.write(master, b"q")
    final = read_until(b"RESULT None")
    assert b"\x1b[?7h" in final and b"\x1b[?1049l" in final
    assert p.wait(timeout=5) == 0
    restored = termios.tcgetattr(slave)
    assert restored == attrs, "chooser restores the tty settings it inherited"
finally:
    if p.poll() is None:
        p.terminate()
        p.wait(timeout=5)
    os.close(master)
    os.close(slave)
print("launch chooser ok")
PY2

python3 "$TESTD/test_splash_graphics.py" || fail "splash graphics"
python3 "$TESTD/test_muse_view.py" || fail "Muse role viewing"

echo "== 6b repo skills: the .agents/skills vendored copies match the plugin masters"
REPO_ROOT=$(cd "$SHOALD/.." && pwd)
for s in shoal-protocol shoal-operator shoal-health-review; do
  diff -rq "$REPO_ROOT/plugins/shoal-skills/skills/$s" "$REPO_ROOT/.agents/skills/$s" >/dev/null \
    || fail ".agents/skills/$s drifted from plugins/ (edit under plugins/, then copy over)"
done
echo "repo skills ok"

echo "== 7 Claude identity: a /clear changes the conversation id, never the job; a retired worker is still viewable"
python3 - "$SHOALD" "$S" <<'PY2' || fail "claude identity"
import io, json, os, sys, contextlib; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
# job abcd1234 was started as abcd1234-0000 and has been /clear'ed to ffff0000-1111; job eeee5555 has no worker
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "abcd1234", "sessionId": "ffff0000-1111", "originalSessionId": "abcd1234-0000", "pid": 9, "status": "idle"},
    {"id": "eeee5555", "sessionId": "eeee5555-2222", "state": "done"}], "opencode": {}})
import backends, health, ui_herdr, ui_status, ui_view
rows = ui_status.claude_rows()
for stored in ("abcd1234-0000", "ffff0000-1111", "abcd1234"):
    assert (ui_status.claude_session(rows, stored) or {}).get("id") == "abcd1234", stored
assert (ui_status.claude_session(rows, "zzzz9999-0000", "abcd1234") or {}).get("id") == "abcd1234", "an explicit job wins"
assert ui_status.claude_session(rows, "zzzz9999-0000") is None, "never a guess"
busy = health.claude_busy()
assert {"ffff0000-1111", "abcd1234", "abcd1234-0000"} <= set(busy), sorted(busy)
assert backends.get("claude")._row("abcd1234-0000")["id"] == "abcd1234"
# a session with no worker is viewable (attach wakes it, no turn); one not listed is refused
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_view.verify_listed("claude", "eeee5555-2222") == ""
assert "attaching wakes its worker; no turn is taken" in buf.getvalue(), buf.getvalue()
assert "not listed" in ui_view.verify_listed("claude", "zzzz9999-0000")
assert ui_view.viewer("claude", "abcd1234")[0][-2:] == ["attach", "abcd1234"]
# the registry learns each Claude entry's job id while its stored id still resolves
entries = [{"harness": "claude", "session": "ffff0000-1111", "label": "seat"}, {"harness": "opencode", "session": "ses_x"}]
assert ui_herdr.record_claude_jobs(entries) and entries[0]["job"] == "abcd1234" and "job" not in entries[1], entries
assert ui_herdr.standalone_argv(entries[0])[-2:] == ["--job", "abcd1234"], ui_herdr.standalone_argv(entries[0])
print("claude identity ok")
PY2
# an interactive Claude session (a terminal seat, not --bg) cannot be attached: its card says where it runs,
# and no attach id is guessed for it
python3 - "$SHOALD" <<'PY2' || fail "interactive claude seat"
import json, os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"sessionId": "1111aaaa-2222", "pid": os.getpid(), "kind": "interactive", "name": "seat"}], "opencode": {}})
import backends, ui_view
why = ui_view.verify_listed("claude", "1111aaaa-2222")
assert f"running interactively in pid {os.getpid()}" in why and "--bg --resume 1111aaaa-2222" in why, why
try:
    argv, _env = ui_view.viewer("claude", "1111aaaa-2222")
except backends.UnsupportedError as exc:
    assert "interactively" in str(exc), exc
else:
    raise AssertionError(f"an interactive session got a `claude attach` argv: {argv[1:]}")
assert [(s["session"], s["state"]) for s in backends.get("claude").sessions()] == [("1111aaaa-2222", "interactive")]
# an unknown id never recorded with a job: an ended interactive session, resumable in the background
why = ui_view.verify_listed("claude", "2222bbbb-3333")
assert "not listed" in why and "--bg --resume 2222bbbb-3333" in why, why
# one recorded with a job is a background session that is gone: never a guess
why = ui_view.verify_listed("claude", "2222bbbb-3333", "2222bbbb")
assert "re-resolve, never guess" in why and "--bg --resume" not in why, why
print("interactive claude seat ok")
PY2
# Claude Code updated while attached: the client's binary is gone, its reconnect fails; one fresh reattach follows
python3 - "$SHOALD" "$S" <<'PY2' || fail "reattach after update"
import io, os, sys, contextlib; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_view
d = sys.argv[2]; old = os.path.join(d, "claude-old"); new = os.path.join(d, "claude-new"); log = os.path.join(d, "attach.log")
for p, rc in ((old, 1), (new, 0)):
    open(p, "w").write(f"#!/bin/sh\necho $0 >> {log}\nexit {rc}\n"); os.chmod(p, 0o755)
calls = iter([old, new])
ui_view.verify_listed = lambda *a, **k: ""
def viewer(h, s, label="", model="", effort=""):
    return [next(calls), "attach", s], dict(os.environ)
ui_view.viewer = viewer
orig_run = ui_view.subprocess.run
def run(argv, env=None):
    r = orig_run(argv, env=env)
    if argv[0] == old:
        os.remove(old)  # simulate the update landing during the attach
    return r
ui_view.subprocess.run = run
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = ui_view.run_viewer("claude", "abcd1234", "seat")
assert rc == 0 and "updated while attached" in buf.getvalue(), buf.getvalue()
assert open(log).read().split() == [old, new], open(log).read()
print("reattach after update ok")
PY2

echo "== 8 handover for standalone sessions, stale-worker upkeep, reattach after a service restart"
python3 - "$SHOALD" "$S" <<'PY2' || fail "handover"
import datetime, io, json, os, sys, contextlib; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
S = sys.argv[2]
os.environ["XDG_CONFIG_HOME"] = os.path.join(S, "xdg-handover")
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "seat0001", "sessionId": "seat0001-aaaa", "pid": 7, "tempo": "idle", "inFlight": {}, "name": "seat"}], "opencode": {}})
os.environ["SHOAL_FAKE_CONTEXT"] = json.dumps({"seat": 620000})
import handover, startdoc, ui_herdr
doc = os.path.join(S, "seat_plan_state.md")
# a doc that fails its contract (no grants-needed): opting in above the limit advises at once (one direct delivery)
open(doc, "w").write("# seat\n\n## Mission\n\nm\n\n## Current state\n\nLast updated: 2020-01-01T00:00Z\n\n## Next\n\n- n\n")
ui_herdr.save_standalone([{"harness": "claude", "session": "seat0001-aaaa", "job": "seat0001", "label": "seat"}])
A = type("A", (), {"target": "seat", "doc": doc, "mode": "auto", "k": 0, "list": False, "dry_run": False})()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert handover.cmd_handover(A) == 0
assert "advised (620k past 300k)" in buf.getvalue() and "limit 300k (default)" in buf.getvalue(), buf.getvalue()
e = ui_herdr.load_standalone(raw=True)[0]
assert e["handover_state"]["step"] == "advised" and e["doc"] == doc, e
# still failing its contract: no reset
assert handover.tick() == [] and ui_herdr.load_standalone(raw=True)[0]["handover_state"]["step"] == "advised"
# the doc meets its contract (its old stamp is fine: no freshness round trip): reset onto it; the registry follows
open(doc, "a").write("\n## grants-needed\n\n- None pending\n")
notes = handover.tick()
assert any("handed over: fake new job fe5e7000" in n for n in notes), notes
e = ui_herdr.load_standalone(raw=True)[0]
assert e["job"] == "fe5e7000" and e["handover_state"]["step"] == "reset" and e["handover_state"]["from"] == "seat0001", e
# the new session under its limit: complete
os.environ["SHOAL_FAKE_CONTEXT"] = json.dumps({"seat": 40000})
assert any("handover complete" in n for n in handover.tick())
assert "handover_state" not in ui_herdr.load_standalone(raw=True)[0]
# mode off clears it; advise mode never resets
A.mode = "off"
with contextlib.redirect_stdout(io.StringIO()):
    handover.cmd_handover(A)
assert ui_herdr.load_standalone(raw=True)[0]["handover"] == "off"
# a handover cut short between its launch and its record (2026-12-19: an upgrade restarted the feeder there, the new
# feeder launched a second session, and two ran as the seat): the next pass takes over the session already launched
import backends, datetime as _dt
os.environ["SHOAL_FAKE_CONTEXT"] = json.dumps({"seat": 620000})
old = {"id": "fe5e7000", "sessionId": "fe5e7000-0000", "tempo": "idle", "inFlight": {}, "name": "seat", "startedAt": 1000}
earlier = {"id": "0ld00001", "sessionId": "0ld00001-0000", "name": "seat", "startedAt": 500}
def listed(*rows):
    os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [old, earlier, *rows], "opencode": {}})
def seat_at(age_s, pid, **st):
    at = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=age_s)
    ui_herdr.save_standalone([{"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat", "doc": doc,
        "handover": "auto", "handover_state": {"step": "launching", "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "from": "fe5e7000",
                                               "pid": pid, **st}}])
    return {"id": "ad0b7000", "sessionId": "ad0b7000-0000", "pid": 11, "tempo": "active", "inFlight": {}, "name": "seat",
            "startedAt": (at.timestamp() + 2) * 1000}
saved = lambda: ui_herdr.load_standalone(raw=True)[0]
launches = []
_reset0 = backends.ClaudeBackend.reset
def _counted(self, *a, **k):
    launches.append(saved()["handover_state"])
    return _reset0(self, *a, **k)
backends.ClaudeBackend.reset = _counted
GONE = 2 ** 22 + 5  # above the kernel's largest pid
listed(seat_at(20, GONE))
notes = handover.tick()
assert any("took over job ad0b7000" in n and "stopped fe5e7000" in n for n in notes) and not launches, (notes, launches)
assert (saved()["job"], saved()["session"], saved()["handover_state"]["step"]) == ("ad0b7000", "ad0b7000-0000", "reset"), saved()
# its process still runs: left to it
listed(seat_at(20, os.getpid()))
assert handover.tick() == [] and saved()["handover_state"]["step"] == "launching" and not launches
# it started nothing: a moment's grace (the launch may still be listed), then the handover begins again, marked first
seat_at(20, GONE); listed()
assert handover.tick() == [] and not launches
seat_at(90, GONE)
assert any("handed over: fake new job" in n for n in handover.tick()) and len(launches) == 1, launches
assert launches[0]["step"] == "launching" and launches[0]["pid"] == os.getpid(), launches
# a launch that raised is looked up too, though its process lives on
listed(seat_at(20, os.getpid(), failed=True))
assert any("took over job ad0b7000" in n for n in handover.tick()) and len(launches) == 1
# a reset that raises is marked as failed, for the next pass
def _raises(self, *a, **k): raise RuntimeError("no id in the output")
backends.ClaudeBackend.reset = _raises
seat_at(90, GONE); listed()
assert any("reset FAILED" in n for n in handover.tick()) and saved()["handover_state"]["failed"] is True, saved()
backends.ClaudeBackend.reset = _reset0
# two processes: the one that read the entry before the other's mark launches nothing
seat_at(5, os.getpid())
stale = dict(saved()); stale.pop("handover_state")
assert "not reset" in handover._reset(stale, "seat", False)
ui_herdr.save_standalone([{"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat", "doc": doc,
                           "handover": "off"}])
# a doc that meets its contract: past the limit and idle, auto resets at once with no advice first (maintainer,
# 2026-11-11: no advise-then-refresh round trip)
os.environ["SHOAL_FAKE_CONTEXT"] = json.dumps({"seat": 620000})
A.mode = "auto"
# mid-turn: never reset, forced or not; it waits for an idle moment
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "fe5e7000", "sessionId": "fe5e7000-0000", "pid": 8, "tempo": "active", "inFlight": {}, "name": "seat"}], "opencode": {}})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert handover.cmd_handover(A) == 0
assert "waits for an idle moment" in buf.getvalue() and "handed over" not in buf.getvalue(), buf.getvalue()
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "fe5e7000", "sessionId": "fe5e7000-0000", "pid": 8, "tempo": "idle", "inFlight": {}, "name": "seat"}], "opencode": {}})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert handover.cmd_handover(A) == 0
assert "handed over:" in buf.getvalue() and "advised" not in buf.getvalue(), buf.getvalue()
assert ui_herdr.load_standalone(raw=True)[0]["handover_state"]["step"] == "reset"
A.mode = "off"
with contextlib.redirect_stdout(io.StringIO()):
    handover.cmd_handover(A)
os.environ["SHOAL_FAKE_CONTEXT"] = json.dumps({"seat": 40000})
# a stop+resume of a job whose id is not its conversation's prefix leaves two jobs on one conversation: the delivery
# follows the live copy, and the reset stops both (2026-10-24: b193724a stopped, 4decf3de live beside the new session)
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "old00001", "sessionId": "conv0001-aaaa", "name": "seat2", "startedAt": 1},
    {"id": "conv0001", "sessionId": "conv0001-aaaa", "pid": 9, "tempo": "idle", "inFlight": {}, "name": "seat2-state",
     "startedAt": 2}], "opencode": {}})
import backends
rows = backends.get("claude")._agents(include_stopped=True)
assert [r["id"] for r in backends.claude_holders(rows, "conv0001-aaaa", "old00001")] == ["conv0001", "old00001"]
e2 = {"harness": "claude", "session": "conv0001-aaaa", "job": "old00001", "label": "seat2"}
assert handover.follow(e2) and e2["job"] == "conv0001", e2
out = backends.get("claude").reset("conv0001-aaaa", "resume", label="seat2")
assert "stopped conv0001, old00001" in out["did"], out
# retire: a worker that comes back after its stop is stopped again each time it is back (at most RETIRE_MAX_RESTOPS
# rounds); one that stays up is reported
cb = backends.get("claude"); seen = {"stops": []}
live = {"old00001": [None, 5, None], "conv0001": [None, 6, 6, 6]}   # pid per _agents call after the stops
def fake_agents(include_stopped=False):
    return [{"id": j, "pid": (v.pop(0) if len(v) > 1 else v[0])} for j, v in live.items()]
cb.stop, cb._agents = (lambda j: seen["stops"].append(j) or ""), fake_agents
assert cb.retire(["old00001", "conv0001"], verify_s=5) == ["conv0001"]
assert seen["stops"].count("old00001") == 2, seen
assert seen["stops"].count("conv0001") == 1 + backends.RETIRE_MAX_RESTOPS, seen
del cb.stop, cb._agents
# a standalone card shows its registry entry's ids, not the ones on its command line
import ui_view
ui_herdr.save_standalone([{"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat"}])
assert ui_view.registry_follow("claude", "seat0001-aaaa", "seat", "seat0001") == ("claude", "fe5e7000-0000", "fe5e7000")
assert ui_view.registry_follow("claude", "zzz", "nobody", "z") == ("claude", "zzz", "z")
# a handover to another harness: the card follows the label onto it
ui_herdr.save_standalone([{"harness": "opencode", "session": "ses_new0001", "job": "", "label": "seat"}])
assert ui_view.registry_follow("claude", "fe5e7000-0000", "seat", "fe5e7000") == ("opencode", "ses_new0001", "")
# two entries on one label: the card's own harness wins
ui_herdr.save_standalone([{"harness": "opencode", "session": "ses_new0001", "label": "seat"},
                          {"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat"}])
assert ui_view.registry_follow("claude", "x", "seat", "") == ("claude", "fe5e7000-0000", "fe5e7000")
ui_herdr.save_standalone([{"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat"}])
# a seat whose only background task is its own mail watcher (2026-12-09: the operator seat kept one running and was never
# handed over, 634k against 500k): undeclared it holds the reset; declared with --waiter it does not, the reset names it
# in the new session's first message, and its wakes are not deferred for it either
os.environ["SHOAL_FAKE_CONTEXT"] = json.dumps({"seat": 620000})
watch = {"id": "fe5e7000", "sessionId": "fe5e7000-0000", "pid": 8, "tempo": "idle", "name": "seat",
         "inFlight": {"tasks": 1, "queued": 0, "kinds": ["local_bash"]},
         "fan": [{"id": "t1", "kind": "shell", "label": "bash /srv/op/eventwait.sh"}]}
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [watch], "opencode": {}})
seat = {"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat", "doc": doc, "handover": "auto"}
assert handover.idle_row(dict(seat)) is None
assert handover.idle_row(dict(seat, waiters=["eventwait.sh"])) is not None
# a waiter's name inside other work is still work: `eventwait.sh && <a test suite>`
work = dict(watch, fan=[{"id": "t1", "kind": "shell", "label": "bash /srv/op/eventwait.sh && bash tests/selftest_h4.sh"}])
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [work], "opencode": {}})
assert handover.idle_row(dict(seat, waiters=["eventwait.sh"])) is None
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [watch], "opencode": {}})
ui_herdr.save_standalone([dict(seat)])
A2 = type("A", (), {"target": "seat", "doc": "", "mode": "", "k": 0, "list": False, "dry_run": False,
                    "waiter": ["eventwait.sh"]})()
sent = {}
import backends as _b
_orig_reset = _b.ClaudeBackend.reset
def _fake_reset(self, session, prompt, label="", cwd="", dry_run=False):
    sent.update(prompt=prompt, label=label)
    return _orig_reset(self, session, prompt, label=label, cwd=cwd, dry_run=dry_run)
_b.ClaudeBackend.reset = _fake_reset
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert handover.cmd_handover(A2) == 0
_b.ClaudeBackend.reset = _orig_reset
assert "waiters eventwait.sh" in buf.getvalue() and "handed over:" in buf.getvalue(), buf.getvalue()
# the new job carries the seat's label as its name (the viewer showed a renamed seat's launch name, 2026-12-09)
assert sent["label"] == "seat" and "(seat)" in buf.getvalue(), (sent, buf.getvalue())
assert "waiters (eventwait.sh) stopped with it" in sent["prompt"], sent
assert ui_herdr.load_standalone(raw=True)[0]["waiters"] == ["eventwait.sh"]
A2.waiter = ["-"]
with contextlib.redirect_stdout(io.StringIO()):
    handover.cmd_handover(A2)
assert "waiters" not in ui_herdr.load_standalone(raw=True)[0]
# a wake to the seat: its declared watcher is stopped with the note that names it; undeclared, the wake waits
cb = backends.get("claude")
spec, role = handover._pseudo(dict(seat))
assert cb.deliver(spec, role, "fe5e7000-0000", "hi").startswith("deferred (background work in flight")
spec, role = handover._pseudo(dict(seat, waiters=["eventwait.sh"]))
assert cb.deliver(spec, role, "fe5e7000-0000", "hi") == "stop+resume (fake)"
assert "Your declared waiters ({waiters})" in backends.SEAT_WAITERS_NOTE
# limits: 300k for a standalone seat, OPERATOR_K for one of this host's operator seats, each overridable in the host
# config ([handover] standalone_k, operator_k), and the entry's own handover_k over both
def host_cfg(n, text):  # a new file each time: the config cache is keyed by mtime, which two quick writes can share
    os.environ["SHOAL_CONFIG"] = os.path.join(S, f"handover-host{n}.toml")
    open(os.environ["SHOAL_CONFIG"], "w").write(text)
host_cfg(1, "")
assert handover.limit_k({"label": "seat"}) == handover.DEFAULT_K == 300
host_cfg(2, '[offline]\noperator_seats = ["seat", "other@elsewhere"]\n')
assert handover.is_operator({"label": "seat"}) and not handover.is_operator({"label": "other"})
assert handover.limit_k({"label": "seat"}) == handover.OPERATOR_K
assert handover.limit_k({"label": "seat", "handover_k": 420}) == 420
host_cfg(3, '[offline]\noperator_seats = ["seat"]\n[handover]\noperator_k = 220\nstandalone_k = 350\n')
assert handover.limit_k({"label": "seat"}) == 220 and handover.limit_k({"label": "lane"}) == 350
del os.environ["SHOAL_CONFIG"]
ui_herdr.save_standalone([{"harness": "claude", "session": "fe5e7000-0000", "job": "fe5e7000", "label": "seat"}])
print("handover ok")
PY2
# a standalone seat declares what it waits on, and the maintainer dismisses its finished reply
python3 - "$SHOALD" "$S" <<'PY2' || fail "seat wait and dismiss"
import contextlib, io, json, os, sys, types; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
os.environ["XDG_CONFIG_HOME"] = os.path.join(sys.argv[2], "xdg-seatwait")
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "seat0009", "sessionId": "seat0009-aaaa", "pid": 7, "tempo": "blocked", "inFlight": {}, "name": "lc"}], "opencode": {}})
import ui_app, ui_herdr, ui_status
ui_herdr.save_standalone([{"harness": "claude", "session": "seat0009-aaaa", "job": "seat0009", "label": "lc"}])
W = lambda **k: types.SimpleNamespace(**dict({"target": "lc", "on": "", "target_ref": "", "sub": "", "why": "", "clear": False,
                                              "dry_run": False}, **k))
out = io.StringIO()
with contextlib.redirect_stdout(out):
    assert ui_app.cmd_seat_wait(W()) == 2, "a wait names what it waits on"
    assert ui_app.cmd_seat_wait(W(target="nobody", on="x")) == 1
    assert ui_app.cmd_seat_wait(W(on="ext:reviewer", target_ref="gh-pr:acme/app#9", why="review")) == 0
w = ui_herdr.load_standalone(raw=True)[0]["wait"]
assert w["on"] == "ext:reviewer" and w["target"] == "gh-pr:acme/app#9" and w["sub"] == "session-blocked" and w["since"], w
with contextlib.redirect_stdout(out):
    assert ui_app.cmd_seat_wait(W(clear=True)) == 0
assert "wait" not in ui_herdr.load_standalone(raw=True)[0]
# dismiss: only a finished reply (the listing's blocked, no prompt), recorded by when it ended; --undo brings it back
ui_status.pending_question = lambda r, s: False
ui_status.claude_rows = lambda: json.loads(os.environ["SHOAL_FAKE_SESSIONS"])["claude"]
ui_app.standalone_report = (lambda orig: lambda *a, **k: dict(orig(*a, **k), ended="2026-11-11T20:00:00.000Z"))(ui_app.standalone_report)
with contextlib.redirect_stdout(out):
    assert ui_app.cmd_seat_dismiss("lc") == 0
    assert ui_app.cmd_seat_dismiss("lc", undo=True) == 0
    assert ui_app.cmd_seat_dismiss("lc", undo=True) == 1, "nothing to bring back"
    assert ui_app.cmd_seat_dismiss("lc") == 0
assert ui_herdr.load_standalone(raw=True)[0]["needs_dismissed"] == {"ended": "2026-11-11T20:00:00.000Z"}
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "seat0009", "sessionId": "seat0009-aaaa", "pid": 7, "tempo": "active", "inFlight": {}, "name": "lc"}], "opencode": {}})
with contextlib.redirect_stdout(out):
    assert ui_app.cmd_seat_dismiss("lc") == 1, "a working seat has no finished reply to dismiss"
print("seat wait and dismiss ok")
PY2
python3 - "$SHOALD" "$SPEC" <<'PY2' || fail "stale upkeep"
import json, os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [
    {"id": "c1a2b3c4", "sessionId": "c1a2b3c4-0000-1111", "pid": 4242, "tempo": "idle", "inFlight": {}},
    {"id": "farfar00", "sessionId": "farfar00", "pid": 9, "tempo": "active", "inFlight": {}}], "opencode": {}})
os.environ["SHOAL_FAKE_ROSTER"] = json.dumps({"c1a2b3c4": {"cliVersion": "2.1.292"}})
os.environ["SHOAL_FAKE_CLAUDE_VERSION"] = "2.1.308"
import health
from roles import ShoalSpec
spec = ShoalSpec.load(sys.argv[2]); acts, state = [], {}
health.stale_worker_upkeep(spec, acts, False, state)
assert any(a[0] == "cl" and "runs Claude 2.1.292, installed 2.1.308" in a[2] and "no turn" in a[2] for a in acts), acts
os.environ["SHOAL_FAKE_ROSTER"] = json.dumps({"c1a2b3c4": {"cliVersion": "2.1.308"}})
acts = []; health.stale_worker_upkeep(spec, acts, False, state)
assert not acts, "a current worker is left alone"
print("stale upkeep ok")
PY2
python3 - "$SHOALD" "$S" <<'PY2' || fail "reattach after a service restart"
import io, os, sys, contextlib; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
d = os.path.join(sys.argv[2], "cc-restart"); os.makedirs(d, exist_ok=True); os.environ["CLAUDE_CONFIG_DIR"] = d
log = os.path.join(d, "daemon.log"); open(log, "w").write("")
first, second, calls = os.path.join(d, "a1"), os.path.join(d, "a2"), os.path.join(d, "calls")
open(first, "w").write("#!/bin/sh\necho a1 >> %s\nsleep 1\necho \"[$(date -u +%%Y-%%m-%%dT%%H:%%M:%%S.000Z)] [supervisor] ─── daemon start ─── version=x\" >> %s\nexit 0\n" % (calls, log))
open(second, "w").write("#!/bin/sh\necho a2 >> %s\nexit 0\n" % calls)
for p in (first, second): os.chmod(p, 0o755)
import ui_view
seq = iter([first, second])
ui_view.verify_listed = lambda *a, **k: ""
ui_view.viewer = lambda h, s, label="", model="", effort="": ([next(seq), "attach", s], dict(os.environ))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = ui_view.run_viewer("claude", "abcd1234", "seat")
assert rc == 0 and "background service just restarted" in buf.getvalue(), buf.getvalue()
assert open(calls).read().split() == ["a1", "a2"], open(calls).read()
# a restart long before the client ended is not why it ended: a detach stays detached
open(calls, "w").write("")
late = os.path.join(d, "a3")
open(late, "w").write("#!/bin/sh\necho a3 >> %s\necho \"[$(date -u +%%Y-%%m-%%dT%%H:%%M:%%S.000Z)] [supervisor] ─── daemon start ─── version=x\" >> %s\nsleep 3\nexit 0\n" % (calls, log))
os.chmod(late, 0o755)
ui_view.REATTACH_WINDOW_S = 1
ui_view.viewer = lambda h, s, label="", model="", effort="": ([late, "attach", s], dict(os.environ))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_view.run_viewer("claude", "abcd1234", "seat") == 0
assert open(calls).read().split() == ["a3"] and "restarted" not in buf.getvalue(), (open(calls).read(), buf.getvalue())
# a restart just as it ended, and a key pressed in the pause: stays on the card
ui_view.REATTACH_WINDOW_S = 60
open(calls, "w").write("")
ui_view._getkey = lambda t, changed=None: "x"
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_view.run_viewer("claude", "abcd1234", "seat") == 0
assert open(calls).read().split() == ["a3"] and "press a key" in buf.getvalue(), (open(calls).read(), buf.getvalue())
print("reattach after a service restart ok")
PY2

python3 "$TESTD/test_spend_snapshot.py" || fail "daily spend snapshot from synthetic usage stores"
echo "== 9 context-report: cost per session from transcripts, warm vs cold, payback, one snapshot per host and day"
python3 - "$SHOALD" "$S" <<'PY2' || fail "context-report"
import datetime as dt, json, os, sys; sys.path.insert(0, sys.argv[1])
S = sys.argv[2]; cc = os.path.join(S, "cc-cost"); os.environ["CLAUDE_CONFIG_DIR"] = cc
os.environ["SHOAL_DATA_ROOT"] = os.path.join(S, "data-cost")
os.makedirs(os.path.join(cc, "projects", "p"), exist_ok=True); os.makedirs(os.path.join(cc, "jobs", "abcd1234"), exist_ok=True)
json.dump({"sessionId": "abcd1234-0000", "respawnFlags": ["-n", "busy-seat"]}, open(os.path.join(cc, "jobs", "abcd1234", "state.json"), "w"))
now = dt.datetime.now(dt.timezone.utc)
def call(t, read, w1h, out=100):
    return json.dumps({"type": "assistant", "timestamp": t.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "message": {"model": "claude-opus-5-5",
        "usage": {"input_tokens": 2, "cache_read_input_tokens": read, "cache_creation_input_tokens": w1h, "output_tokens": out,
                  "cache_creation": {"ephemeral_1h_input_tokens": w1h, "ephemeral_5m_input_tokens": 0}}}})
lines = [call(now - dt.timedelta(hours=5), 0, 400000)]                       # cold: the whole context written
lines += [call(now - dt.timedelta(hours=3, minutes=i), 400000, 1000) for i in range(9)]   # warm, after a 2 h gap
open(os.path.join(cc, "projects", "p", "abcd1234-0000.jsonl"), "w").write("\n".join(lines) + "\n")
os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": [], "opencode": {}})
import context_cost
doc = context_cost.report(1.0)
r = next(x for x in doc["sessions"] if x["id"] == "abcd1234-0000")
assert r["name"] == "busy-seat" and r["calls"] == 10 and r["cold_calls"] == 1 and r["cold_wakes"] == 1, r
assert r["context_now_k"] == 401 and r["share"]["cold_writes"] > 0.4, r
assert r["payback"]["warm_calls"] > 0 and r["payback"]["cold_wakes"] < 1, r["payback"]
# one snapshot per host and day; a second call writes nothing
p = context_cost.write_snapshot(now.date())
assert p and os.path.exists(p) and context_cost.write_snapshot(now.date()) == "", p
assert json.load(open(p))["v"] == 3  # v3: per-call spend metrics
assert "busy-seat" in context_cost.render(doc)
# turns: a prompt with an origin starts one; tool results, meta records and a subagent's prompts do not
def rec(t, **kw):
    return json.dumps({"type": "user", "timestamp": t.strftime("%Y-%m-%dT%H:%M:%S.000Z"), **kw})
t0 = now - dt.timedelta(hours=12)
tl = [rec(t0 - dt.timedelta(minutes=1), origin={"kind": "human"}, message={"content": "go"}),
      rec(t0, message={"content": [{"type": "tool_result", "content": "x"}]}),
      rec(t0, isMeta=True, message={"content": [{"type": "text", "text": "skill body"}]}),
      rec(t0, isSidechain=True, origin={"kind": "human"}, message={"content": "subagent"})]
for i in range(12):   # turn i at t0 + i h, one call after it, the context 100k + 60k per turn
    t = t0 + dt.timedelta(hours=i)
    if i:
        tl.append(rec(t, origin={"kind": "task-notification" if i % 2 else "peer"}, message={"content": "wake"}))
    tl.append(call(t + dt.timedelta(minutes=1), 100000 + 60000 * i - 1000, 1000))
open(os.path.join(cc, "projects", "p", "eeee0000-0000.jsonl"), "w").write("\n".join(tl) + "\n")
calls, turns = context_cost.read_session(os.path.join(cc, "projects", "p", "eeee0000-0000.jsonl"), now - dt.timedelta(days=1), now)
assert len(turns) == 12 and len(calls) == 12, (len(turns), len(calls))
assert round(context_cost.growth_per_turn(calls, turns)) == 60000
h = context_cost.replay(calls, turns, 300)
# crosses 300k at turn 5 (from 100k), then a fresh 75k crosses again after 4 turns, 4 h later; 225k / 60k is 4 turns
assert (h["handovers"], h["first_after_turns"], h["turns_between"], h["hours_between"], h["turns_from_fresh"]) == \
    (2, 5, [4], [4.0], 4), h
r = next(x for x in context_cost.report(1.0, limits=(300, 500))["sessions"] if x["id"] == "eeee0000-0000")
assert r["turns"] == 12 and r["calls_per_turn"] == 1.0 and set(r["handover"]) == {"300", "500"}, r
assert "handover at a limit" in context_cost.render(context_cost.report(1.0))
# --handovers: the handovers that happened, from `handover` telemetry and the context-restart condition, costed by the
# same model (refresh turn at half the context, fresh first write at 2.0x)
def ev(mins, typ, sess, **kw):
    t = now - dt.timedelta(minutes=mins)
    e = dict(ts_utc=t.strftime("%Y-%m-%dT%H:%M:%SZ"), shoal="t1", session=sess, type=typ, **kw)
    d = os.path.join(S, "data-cost", "t1", "telemetry"); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, f"events-{t.strftime('%Y%m%d')}.jsonl"), "a").write(json.dumps(e) + "\n")
ev(30, "handover", "aaaa", slug="rl", phase="advised", context_k="520", limit_k="500")
ev(20, "handover", "aaaa", slug="rl", phase="doc-refreshed", context_k="534", since_advised_s="600")
ev(20, "health_condition", "health", slug="rl", event="open", condition="context-restart", key="session:aaaa")
ev(19, "handover", "aaaa", slug="rl", phase="restart", outcome="ok", old_session="aaaa", since_ready_s="2")
ev(17, "health_condition", "health", slug="rl", event="close", condition="context-restart", key="session:aaaa",
   duration_min="2.5")
ev(18, "handover", "bbbb", slug="rl", phase="first-turn", old_session="aaaa", new_session="bbbb", since_restart_s="45",
   fresh_context_k="80")
ev(10, "handover", "cccc", slug="r2", phase="advised", context_k="410", limit_k="400")
ev(5, "handover", "dddd", slug="r3", phase="restart", outcome="failed", old_session="dddd")
ev(60 * 30, "handover", "eeee", slug="r4", phase="advised", context_k="600")   # outside a one-day window
doc = context_cost.handovers(1.0)
hs = {h["slug"]: h for h in doc["handovers"]}
assert set(hs) == {"rl", "r2", "r3"}, hs
rl = hs["rl"]
assert rl["status"] == "complete" and rl["new_session"] == "bbbb" and rl["fresh_measured"], rl
assert (rl["context_k"], rl["fresh_k"], rl["advised_to_ready_s"], rl["ready_to_restart_s"], rl["restart_to_first_turn_s"],
        rl["condition_min"]) == (534, 80, 600, 2, 45, 2.5), rl
assert (rl["cost_m"], rl["payback_warm_calls"], rl["payback_cold_wakes"]) == (0.43, 9.4, 0.47), rl
# r2's fresh session was never measured: the median of the measured roles (rl's 80k) stands in, not the 75k constant
assert hs["r2"]["status"] == "advised" and not hs["r2"]["fresh_measured"] and hs["r2"]["fresh_assumed_k"] == 80, hs["r2"]
assert hs["r2"]["cost_m"] == round((0.5 * 410 + 2 * 80) / 1000, 2), hs["r2"]
assert hs["r3"]["status"] == "failed" and "cost_m" not in hs["r3"], hs["r3"]
assert {(r["slug"], r["handovers"], r["complete"], r["failed"]) for r in doc["roles"]} == \
    {("rl", 1, 1, 0), ("r2", 1, 0, 0), ("r3", 1, 0, 1)}, doc["roles"]
out = context_cost.render_handovers(doc)
assert "complete" in out and "~80k" in out and "total t1 rl" in out, out
assert "no handover events" in context_cost.render_handovers(context_cost.handovers(1.0, now - dt.timedelta(days=5)))
print("context-report ok")
PY2

echo "== 10 graph feed: nodes, edges and the event tail from a synthetic ledger; cursor round trip; writes nothing"
# Two shoals in one ledger repository: alpha (core, dist-ci, tune, a parked research) and beta (research, analysis).
# Every line is synthetic and timed relative to now, so the window counts are exact.
GR="$S/graph-root"; GL="$S/graph-ledger"; GA=uigraph-alpha; GB=uigraph-beta
rm -rf "$GR" "$GL" "/tmp/$GA" "/tmp/$GB"; mkdir -p "$GR/shoals/$GA" "$GR/shoals/$GB" "/tmp/$GA"
git init -q "$GL"
python3 - "$GR" "$GL" "$DOC" "$WORK" <<'PY2' || fail "graph fixture"
import datetime as dt, json, os, sys, time
GR, GL, DOC, WORK = sys.argv[1:5]
now = dt.datetime.now(dt.timezone.utc)
ago = lambda s: (now - dt.timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
def spec(sid, roles, home=""):
    d = {"shoal": sid, "home": home, "dir": WORK, "incarnation": 0, "repos": ["example-org/repo-one"], "ledger": {"dir": GL},
         "roles": [dict(ecosystem="claude", title=r[0], doc=DOC, slug=r[0], fill=r[1], session=r[2]) for r in roles],
         "generations": [{"gen": "r1", "incarnation": 0, "started_utc": ago(86400 * 3), "ended_utc": "", "sessions": {}, "run": {}}]}
    json.dump(d, open(os.path.join(GR, "shoals", sid, "shoal.json"), "w"))
spec("uigraph-alpha", [("core", "assigned", "c0re0000"), ("dist-ci", "assigned", "d15c0000"),
                       ("tune", "assigned", "t0ne0000"), ("research", "assigned", "")])
spec("uigraph-beta", [("research", "assigned", "r5ch0000"), ("analysis", "assigned", "an4l0000")],
     home="graph-host-b.invalid")   # beta runs on another host: its edges to alpha cross hosts
n = [0]
def ev(sid, writer, age, typ, **kw):
    n[0] += 1
    e = dict(ts=ago(age), by=kw.pop("by", writer), type=typ, id=f"g{n[0]:05d}", **kw)
    d = os.path.join(GL, "shoals", sid, "ledger"); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, f"{writer}.jsonl"), "a").write(json.dumps(e, separators=(",", ":")) + "\n")
A, B = "uigraph-alpha", "uigraph-beta"
ev(A, "shoal", 86400 * 2, "system", event="ledger-init")
ev(A, "user", 26 * 3600, "offer", to="core", item="repo-one#101", verb="fix", src="user")      # assigned roles claim
ev(A, "user", 26 * 3600, "offer", to="dist-ci", item="repo-one#103", verb="fix", src="user")   # only what is offered
ev(A, "user", 3 * 3600, "offer", to="tune", item="repo-one#871", verb="fix", src="user")
ev(A, "user", 5 * 3600, "grant", state="granted", role="core", scope="merge selftest PRs", kind="merge")
ev(A, "user", 4 * 3600, "grant", state="pending", role="tune", scope="push an image", kind="image")
ev(A, "core", 30 * 3600, "msg", to="dist-ci", text="old news", kind="info")         # outside the day
ev(A, "core", 3 * 3600, "msg", to="dist-ci", text="hourly", kind="info")
ev(A, "core", 1800, "msg", to="dist-ci", text="half an hour", kind="info")
ev(A, "core", 120, "msg", to="dist-ci", text="two minutes", kind="info")
ev(A, "core", 60, "msg", to="dist-ci", text="PR 103 rebased; please rerun the GPU leg", kind="info")
ev(A, "core", 600, "msg", to="*", text="queue v12: active repo-one#101:fix", kind="info")
ev(A, "core", 1200, "msg", to="ext:evolution", text="reply to the outside seat", kind="info")
ev(A, "core", 3 * 3600, "claim", item="repo-one#101", verb="fix")
ev(A, "core", 2 * 3600, "done", item="repo-one#99", verb="fix", kind="fix", url="https://github.com/example-org/repo-one/pull/120")
ev(A, "core", 7000, "queue", version=1, active="repo-one#101:fix", next=["repo-one#104:review"],
   next_blocked={"repo-one#104": "dist-ci:repo-one#103"}, status="active")
ev(A, "dist-ci", 3 * 3600, "claim", item="repo-one#103", verb="fix")
ev(A, "dist-ci", 900, "state", state="waiting", sub="local-ci", holder="job ci-1", target="job:ci-1")
ev(A, "dist-ci", 2400, "msg", to="ext:research", text="cross-shoal note", kind="info")
ev(A, "tune", 1500, "queue", version=1, active="repo-one#871:fix", asks=["approve image push scope?"], status="active")
ev(A, "tune", 1500, "state", state="waiting", sub="user-auth", holder="image push scope")
ev(A, "tune", 1500, "msg", to="user", text="approve image push scope?", kind="request")
ev(A, "shoal", 3000, "msg", to="user", text="health: tune waits on you", kind="health")
ev(A, "ext-evolution", 900, "msg", by="ext:evolution", to="core", text="a note from outside", kind="info")
ev(A, "ext-oldseat", 86400 * 20, "state", by="ext:oldseat", state="idle")  # a writer file weeks old: off the picture
ev(A, "wake-relay", 86400 * 2, "state", state="waiting", sub="queue-empty")
ev(B, "shoal", 86400, "system", event="ledger-init")
ev(B, "analysis", 7200, "msg", to="research", text="findings attached", kind="info")
# an ask raised in a later queue version (no msg): it counts as a message to you, once; asks already open in the first
# version the window sees are not counted again
ev(B, "analysis", 9000, "queue", version=1, asks=["older ask?"], status="idle")
ev(B, "analysis", 600, "queue", version=2, asks=["older ask?", "release the GPU?"], status="idle")
ev(B, "analysis", 300, "queue", version=3, asks=["older ask?", "release the GPU?"], status="idle")
# role-time native cache: core is mid-turn, dist-ci between turns (its CI wait comes from the ledger); tune has none
t = time.time()
nat = lambda st: {"native": {"state": st, "observed_at": t, "budget_s": 90.0, "wait_event": "", "raw": ""}}
json.dump({"v": 1, "shoal": A, "host": "h", "written_at": t, "roles": {"core": nat("turn"), "dist-ci": nat("between")},
           "errors": {}}, open(f"/tmp/{A}/role-time-native.json", "w"))
# analysis's native observation is past its budget: role-time reads unknown:stale-source, the graph its status
os.makedirs(f"/tmp/{B}", exist_ok=True)
json.dump({"v": 1, "shoal": B, "host": "h", "written_at": t - 1000, "roles": {"analysis": {"native": {
           "state": "between", "observed_at": t - 1000, "budget_s": 90.0, "wait_event": "", "raw": ""}}},
           "errors": {}}, open(f"/tmp/{B}/role-time-native.json", "w"))
# dist-ci's CI job: placed on a pool host and granted its lease (the job meta `job wait` keeps)
os.makedirs(f"/tmp/{A}/jobs", exist_ok=True)
json.dump({"unit": "shoal-uigraph-ci-1", "shoal": A, "slug": "dist-ci", "name": "ci-1", "cmd": ["true"],
           "started_utc": ago(800), "rc_file": f"/tmp/{A}/jobs/none.rc", "lease_granted": True,
           "placement": {"host": "graph-pool-c.invalid", "reason": "selftest"}},
          open(f"/tmp/{A}/jobs/shoal-uigraph-ci-1.json", "w"))
PY2
git -C "$GL" add -A && git -C "$GL" -c user.email=t@e -c user.name=t commit -qm fixture || fail "graph fixture commit"
touch "$GL/.git/FETCH_HEAD"   # the clone's last fetch: the ledger half of a role-time snapshot is fresh
snap() { (cd "$GL" && git rev-parse HEAD && git status --porcelain && find shoals -type f -printf '%p %s %T@\n' | sort); }
SNAP0=$(snap)
export SHOAL_FAKE_SESSIONS='{"claude": [], "opencode": {}}'
G0=$($H ui graph --ledger-root "$GR" --json) || fail "ui graph rc :: $(tail -c 600 <<<"$G0")"
[ "$(snap)" = "$SNAP0" ] || fail "ui graph wrote into the ledger clone"
python3 - "$G0" <<'PY2' || fail "graph contract"
import json, sys
d = json.loads(sys.argv[1]); A, B = "uigraph-alpha", "uigraph-beta"
assert d["v"] == 1 and d["kind"] == "shoal-graph" and d["cursor"], d.keys()
assert d["windows"] == {"rate_s": 300, "recent_s": 3600, "day_s": 86400}, d["windows"]
nodes = {n["id"]: n for n in d["nodes"]}
kinds = {i: n["kind"] for i, n in nodes.items()}
for i, k in {"user": "user", f"{A}:shoal": "system", f"{A}:core": "role", f"{A}:dist-ci": "role",
             f"{A}:tune": "role", f"{A}:research": "role", f"{B}:research": "role", f"{B}:analysis": "role",
             "ext:evolution": "external", "ext:research": "external"}.items():
    assert kinds.get(i) == k, (i, kinds.get(i))
# the retired wake relay's writer folds into the system node: no relay node, no writer node for it
assert not any(k in ("relay", "writer") for k in kinds.values()) and f"{A}:wake-relay" not in nodes, kinds
# outside seats: aliased to the role of the same slug in another shoal, or not at all
assert nodes["ext:research"]["alias_of"] == f"{B}:research" and nodes["ext:evolution"]["alias_of"] is None
# an outside seat that last wrote weeks ago is not drawn: its writer file alone does not make a node
assert "ext:oldseat" not in nodes, sorted(i for i in nodes if i.startswith("ext:"))
# role state: role-time over the cached native status where there is one, the status where there is none
st = lambda i: nodes[i]["state"]
assert (st(f"{A}:core")["class"], st(f"{A}:core")["event"], st(f"{A}:core")["source"]) == ("work", "turn", "role-time"), st(f"{A}:core")
assert (st(f"{A}:dist-ci")["class"], st(f"{A}:dist-ci")["event"], st(f"{A}:dist-ci")["group"]) == ("wait", "local-ci", "system"), st(f"{A}:dist-ci")
assert (st(f"{A}:tune")["event"], st(f"{A}:tune")["group"], st(f"{A}:tune")["source"]) == ("user-auth", "human", "status"), st(f"{A}:tune")
assert st(f"{A}:tune")["needs_you"] and "waiting-on-you" in st(f"{A}:tune")["reasons"], st(f"{A}:tune")
assert (st(f"{A}:research")["class"], st(f"{A}:research")["event"]) == ("excluded", "parked"), st(f"{A}:research")
assert st(f"{B}:analysis")["source"] == "status" and "role-time:stale-source" in st(f"{B}:analysis")["quality"], st(f"{B}:analysis")
assert st(f"{B}:analysis")["class"] != "unknown", st(f"{B}:analysis")
# work: item URLs from the spec's repos, done with the event's own url
w = nodes[f"{A}:core"]["work"]
assert w["active"] == {"item": "repo-one#101:fix", "url": "https://github.com/example-org/repo-one/issues/101"}, w
assert w["next"][0]["blocker"] == "dist-ci:repo-one#103" and w["next"][0]["url"].endswith("/repo-one/issues/104"), w
assert w["done_recent"] == [{"item": "repo-one#99", "url": "https://github.com/example-org/repo-one/pull/120",
                             "ts": w["done_recent"][0]["ts"]}], w
assert nodes[f"{A}:tune"]["work"]["asks"] == ["approve image push scope?"]
assert nodes["user"]["work"] == {"asks_open": 3, "grants_pending": 0}, nodes["user"]   # tune 1, analysis 2; no row lists grants
assert "grants_pending" not in nodes[f"{A}:core"]["work"] and "grants_pending_n" not in d["shoals"][0]["metrics"]
# a CI wait names its job: where it runs (a pool host here), placed, granted, started
j = st(f"{A}:dist-ci")["job"]
assert j["unit"] == "shoal-uigraph-ci-1" and j["host"] == "graph-pool-c.invalid" and j["placed"] and j["granted"], j
assert 790 <= j["started_age_s"] < 900 and st(f"{A}:dist-ci")["job_host"] == "graph-pool-c.invalid", j
assert "job" not in st(f"{A}:core") and "job_host" not in st(f"{A}:tune")
# hosts: this host, beta's home and the job's pool host, with per-host role aggregates
H = {h["name"]: h for h in d["hosts"]}
here = H[d["host"]]
assert here["home"] and (here["roles"], here["working"], here["waiting"], here["needs_you"]) == (4, 1, 2, 1), here
assert here["msgs_1h"] == 7 and here["id"] == "host:" + d["host"], here   # core 5, dist-ci 1, tune 1 in the hour
assert (H["graph-host-b.invalid"]["roles"], H["graph-host-b.invalid"]["home"]) == (2, False), H
assert H["graph-pool-c.invalid"]["roles"] == 0, H
assert nodes[f"{B}:research"]["host"] == "graph-host-b.invalid" and nodes["ext:research"]["host"] == "graph-host-b.invalid"
# edges
E = {(e["src"], e["dst"], e["class"]): e for e in d["edges"]}
m = E[(f"{A}:core", f"{A}:dist-ci", "msg")]
assert (m["n_rate"], m["n_1h"], m["n_24h"]) == (2, 3, 4) and m["last_age_s"] < 120 and m["shoal"] == A, m
assert m["id"] == f"{A}:core|{A}:dist-ci|msg" and m["rate_per_h"] > 0
# an edge's last events, newest first, capped at 3, from the last day only (the 30-hour-old message is out)
assert [r["summary"] for r in m["recent"]] == ["PR 103 rebased; please rerun the GPU leg", "two minutes", "half an hour"], m["recent"]
assert m["recent"][0]["kind"] == "info" and 50 <= m["recent"][0]["age_s"] < 120 and m["recent"][0]["ts"], m["recent"][0]
assert E[(f"{A}:core", f"{A}:*", "broadcast")]["n_24h"] == 1
bo = E[(f"{A}:core", f"{A}:dist-ci", "blocked-on")]
assert bo["structural"] and bo["last_ts"] is None and bo["stale"] is False, bo
ask = E[(f"{A}:tune", "user", "ask")]
assert ask["n_24h"] == 1 and ask["open"] == 1, ask
qa = E[(f"{B}:analysis", "user", "ask")]
assert (qa["n_1h"], qa["n_24h"]) == (1, 1) and qa["recent"][0]["summary"] == "release the GPU?", qa
assert nodes[f"{B}:analysis"]["metrics"]["msgs_out_1h"] == 1 and nodes[f"{B}:analysis"]["metrics"]["msgs_out_24h"] == 2, \
    nodes[f"{B}:analysis"]["metrics"]
assert E[(f"{A}:shoal", "user", "health")]["n_1h"] == 1
assert E[("user", f"{A}:tune", "offer")]["n_1h"] == 0 and E[("user", f"{A}:tune", "offer")]["n_24h"] == 1
assert E[("user", f"{A}:core", "grant")]["n_24h"] == 1
assert E[("ext:evolution", f"{A}:core", "msg")]["n_rate"] == 0 and E[("ext:evolution", f"{A}:core", "msg")]["n_1h"] == 1
assert E[(f"{A}:dist-ci", "ext:research", "msg")]["n_24h"] == 1
al = E[("ext:research", f"{B}:research", "alias")]
assert al["shoal"] is None and al["structural"] and al["cross_host"] is False, al
# cross_host: dist-ci (this host) writing to the outside seat that is beta's research (the other host)
assert E[(f"{A}:dist-ci", "ext:research", "msg")]["cross_host"] is True
assert E[(f"{A}:core", f"{A}:dist-ci", "msg")]["cross_host"] is False and E[(f"{A}:tune", "user", "ask")]["cross_host"] is False
assert E[(f"{B}:analysis", f"{B}:research", "msg")]["shoal"] == B
# shoal metrics
sm = {s["id"]: s for s in d["shoals"]}[A]["metrics"]
want = dict(roles=4, working=1, needs_you=1, asks_open=1, pages_24h=1, done_24h=1, done_7d=1, claims_24h=2,
            offers_24h=1, msgs_1h=9, msgs_24h=10, work_ratio_24h=None)
assert {k: sm[k] for k in want} == want, sm
# events: ts order, seq increasing, broadcast dst, the done carries its url
ev = d["events"]
assert [e["seq"] for e in ev] == sorted(e["seq"] for e in ev) and len({e["seq"] for e in ev}) == len(ev), ev
assert [e["ts"] for e in ev] == sorted(e["ts"] for e in ev)
b = next(e for e in ev if e["class"] == "broadcast")
assert b["dst"] == f"{A}:*" and b["type"] == "msg" and b["summary"].startswith("queue v12"), b
dn = next(e for e in ev if e["type"] == "done")
assert dn["url"].endswith("/pull/120") and dn["dst"] is None, dn
assert all(len(e["summary"]) <= 120 for e in ev)
assert not any(e["type"] in ("state", "queue") for e in ev)
print("graph contract ok")
PY2
CUR=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["cursor"])' "$G0")
SEQ0=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["events"][-1]["seq"])' "$G0")
G1=$($H ui graph --ledger-root "$GR" --json --since "$CUR") || fail "ui graph --since rc"
python3 - "$G1" <<'PY2' || fail "graph since: nothing new"
import json, sys; d = json.loads(sys.argv[1])
assert d["events"] == [] and len(d["nodes"]) > 5 and d["edges"] and d["shoals"], d["events"]
PY2
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
printf '{"ts":"%s","by":"core","type":"msg","id":"gnew0001","to":"dist-ci","text":"one more","kind":"info"}\n' "$NOW" \
  >> "$GL/shoals/$GA/ledger/core.jsonl"
G2=$($H ui graph --ledger-root "$GR" --json --since "$CUR") || fail "ui graph --since rc after append"
python3 - "$G2" "$SEQ0" "$CUR" <<'PY2' || fail "graph cursor round trip"
import json, sys; d = json.loads(sys.argv[1]); seq0 = int(sys.argv[2])
ev = d["events"]
assert len(ev) == 1 and ev[0]["summary"] == "one more" and ev[0]["seq"] == seq0 + 1, ev
assert d["cursor"] != sys.argv[3]
e = {(x["src"], x["dst"], x["class"]): x for x in d["edges"]}[("uigraph-alpha:core", "uigraph-alpha:dist-ci", "msg")]
assert e["n_rate"] == 3 and e["n_24h"] == 5, e
print("cursor round trip ok")
PY2
CUR2=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["cursor"])' "$G2")
G3=$($H ui graph --ledger-root "$GR" --json --since "$CUR2") || fail "ui graph --since newest rc"
python3 -c 'import json,sys; d=json.loads(sys.argv[1]); assert d["events"] == [], d["events"]' "$G3" || fail "graph since the newest cursor"
# the feed: an in-memory tail reads only appended whole lines, and the document lands beside the status cache
python3 - "$SHOALD" "$GR" "$GL" <<'PY2' || fail "graph builder incremental"
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_graph
b = ui_graph.GraphBuilder(root=sys.argv[2])
d1 = b.build()
p = os.path.join(sys.argv[3], "shoals", "uigraph-alpha", "ledger", "core.jsonl")
key = "uigraph-alpha/core.jsonl"
assert b.tail.files[key]["off"] == os.path.getsize(p)
with open(p, "a") as fh:  # a line still being written: no newline yet
    fh.write('{"ts":"2099-01-01T00:00:00Z","by":"core","type":"msg","id":"gnew0002","to":"*","text":"partial')
d2 = b.build()
assert d2["events"][-1]["seq"] == d1["events"][-1]["seq"] and b.tail.files[key]["off"] < os.path.getsize(p)
with open(p, "a") as fh:
    fh.write('","kind":"info"}\n')
d3 = b.build()
assert d3["events"][-1]["seq"] == d1["events"][-1]["seq"] + 1 and d3["events"][-1]["summary"] == "partial", d3["events"][-1]
assert b.tail.files[key]["off"] == os.path.getsize(p)
# grants the status rows list pass through to the role, the shoal and the maintainer node
sid = "uigraph-alpha"
rows = [dict(r, grants_pending=[{"item": "push an image", "kind": "image"}] if r["slug"] == "tune" else [])
        for r in b._rows[sid][1]]
b.use_cache = True
b._cached_shoals = lambda: {sid: {"id": sid, "roles": rows, "grants_pending_n": 1}}
d4 = b.build()
n = {x["id"]: x for x in d4["nodes"]}
assert n[sid + ":tune"]["work"]["grants_pending"] == [{"item": "push an image", "kind": "image"}], n[sid + ":tune"]["work"]
assert n["user"]["work"]["grants_pending"] == 1
assert {s["id"]: s for s in d4["shoals"]}[sid]["metrics"]["grants_pending_n"] == 1
# freshness: rows built here are as old as the harness listing they read; rows from the status cache as old as the cache
import routes, ui_status
f1 = d1["fresh"]
assert f1["stale_after_s"] == ui_status.STALE_AFTER_S and f1["age_s"] <= 1, f1
t0 = ui_graph._epoch(d4["ts"]) + 5
b._cached_shoals = lambda: {sid: {"id": sid, "roles": rows, "_read": t0 - 40}}
d5 = b.build("", t0)
assert d5["fresh"]["as_of"] == ui_graph._iso(t0 - 40) and d5["fresh"]["age_s"] == 40 and not d5["fresh"]["stale"], d5["fresh"]
assert not ui_status.is_stale(d5["fresh"], t0 + 30) and ui_status.is_stale(d5["fresh"], t0 + 60), "a reader judges it by its age"
# a role on a routed host whose live state was not read (rows built without the UI feeder's merge) is marked, and so is
# the doc; one whose host did not answer the last read too; a host with no route is never read, so it is not behind
routes.route = lambda h: {"ssh": "u@far.invalid"} if h == "far.invalid" else None
far = [dict(r, session="remote", host="far.invalid") if r["slug"] == "tune" else r for r in rows]
b._cached_shoals = lambda: {sid: {"id": sid, "roles": far, "_read": t0}}
d6 = b.build("", t0)
n6 = {x["id"]: x for x in d6["nodes"]}
assert n6[sid + ":tune"]["state"]["stale"] == "unread" and d6["fresh"]["stale"] and d6["fresh"]["reasons"] == ["unread"], d6["fresh"]
assert not any(x["state"].get("stale") for i, x in n6.items() if x["kind"] == "role" and i != sid + ":tune")
gone = [dict(r, remote_status={"ok": False, "age_s": 700, "stale": True}) if r["slug"] == "tune" else r for r in rows]
b._cached_shoals = lambda: {sid: {"id": sid, "roles": gone, "_read": t0}}
assert {x["id"]: x for x in b.build("", t0)["nodes"]}[sid + ":tune"]["state"]["stale"] == "host-old"
lone = [dict(r, session="remote", host="noroute.invalid") if r["slug"] == "tune" else r for r in rows]
b._cached_shoals = lambda: {sid: {"id": sid, "roles": lone, "_read": t0}}
d7 = b.build("", t0)
assert not d7["fresh"]["stale"] and "stale" not in {x["id"]: x for x in d7["nodes"]}[sid + ":tune"]["state"], d7["fresh"]
# the home screen's host card carries the graph's block as it is
import ui_launch
assert ui_launch.summarize(d6)["fresh"] == d6["fresh"] and "fresh" not in ui_launch.summarize({"shoals": [], "nodes": []})
print("incremental tail ok")
PY2
$H ui graph-feed --ledger-root "$GR" --once >/dev/null || fail "graph-feed --once rc"
GJ="$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/graph.json"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["v"] == 1 and d["kind"] == "shoal-graph"' "$GJ" \
  || fail "graph-feed did not write $GJ"
# the overview hides the ledger tail: a pane left from before closes, only with two panes and only one the plan does not want
python3 - "$SHOALD" <<'PY2' || fail "overview ledger pane"
import sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
did, said = [], []
labels = {"t1": "s/overview", "t2": "s/ledger"}
fg = {"foreground": {"name": "python3", "argv": ["python3", "/x/cli.py", "ui", "tail"]}}
ui_app.hc_get = lambda t: {"labels": {ui_app.PANE_LABEL: labels[t]}, **fg}
ui_app.app_do = lambda verb, args=None: did.append((verb, args))
rec = types.SimpleNamespace(say=said.append, dry_run=False)
drop = lambda doc, panes: ui_app.Reconciler._drop_ledger(rec, {"name": "s"}, doc, {"name": "overview", "panes": panes})
both = {"terminals": [{"terminal": "t1", "pane": "p1"}, {"terminal": "t2", "pane": "p2"}]}
drop(both, [{"label": "s/overview"}, {"label": "s/ledger"}])
assert not did, did  # the setting keeps it
drop({"terminals": both["terminals"][:1]}, [{"label": "s/overview"}])
assert not did, did
drop(both, [{"label": "s/overview"}])
assert did == [("pane.close", {"pane": "p2"})], did
did.clear()
fg = {"foreground": {"name": "vim", "argv": ["vim", "notes"]}}
ui_app.hc_get = lambda t: {"labels": {ui_app.PANE_LABEL: labels[t]}, **fg}
drop(both, [{"label": "s/overview"}])
assert not did, did  # someone typed a command there
fg = {"foreground": {"name": "python3", "argv": ["python3", "/x/cli.py", "ui", "tail"]}}
ui_app.hc_get = lambda t: {"labels": {ui_app.PANE_LABEL: labels[t]}, **fg}
rec.dry_run = True
drop(both, [{"label": "s/overview"}])
assert not did and said, (did, said)
PY2
# what the agents list says: an ask raised beside a job wait needs you (measured 2026-11-06: read Working for hours); a job alone is
# work, a finished job is not, and a role on a host that cannot be reached claims neither
python3 - "$SHOALD" <<'PY2' || fail "agents list state"
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app, ui_herdr, ui_status
base = dict(slug="lane", status="wait", sub="local-ci", session="idle", needs_you=False, asks=[], says="", next=[], active="repo#1:fix", host="host-a",
            fill="assigned", status_age_s=60, grants_pending=[], wait={"sub": "local-ci", "target": "job:pilot"}, can_progress={"ok": True, "reasons": []})
job = lambda **k: {**base, **k}
state = lambda r: ui_app.card_report(r, "t")
assert state(job())["state"] == "working"
asked = job(needs_you=True, asks=["Merge PR 1?"], can_progress={"ok": True, "reasons": ["waiting-on-you"]})
got = state(asked)
assert got["state"] == "blocked" and got["kind"] == "question" and "local-ci" in got["msg"], got  # and it still says the job runs
assert state(dict(asked, needs_you=False, dismissed=True))["state"] == "working", "a dismissed ask leaves the job"
assert state(job(session="working", needs_you=True, asks=["x"], can_progress={"ok": True, "reasons": ["waiting-on-you"]}))["state"] == "working", "a turn in progress stays work"
assert state(job(wait_done=True))["state"] == "idle" and ui_herdr.role_mode(job(wait_done=True)) == ""
assert ui_status.working_wait(job()) and not ui_status.working_wait(job(wait_done=True))
assert ui_status.job_ended("gh-run:o/r:1", "lane", "s") is False and ui_status.job_ended("", "lane", "s") is False
for rs in ({"ok": False, "stale": True, "age_s": None}, {"ok": False, "stale": True, "age_s": 121}):
    got = state(job(remote_status=rs))
    assert got["state"] == "idle" and "cannot be reached" in got["msg"] and "host-a" in got["msg"], got
    got = state(dict(asked, remote_status=rs))
    assert got["state"] == "idle" and got["kind"] == "", got
assert state(job(remote_status={"ok": True, "stale": False, "age_s": 5}))["state"] == "working"
assert state(job(remote_status={"ok": False, "stale": True, "age_s": 40}))["state"] == "working", "one failed pull keeps the row"
assert state(dict(asked, remote_status={"ok": False, "stale": True, "age_s": 40}))["state"] == "blocked", "and a real need stays shown"
# a unit that cannot be read is unknown, not ended: a failed read must not make a running job look finished
import jobs, providers
jobs.find_unit = lambda sid, slug, name: "shoal-s-lane-pilot"
jobs.unit_state = lambda unit: {}
assert providers.job("pilot", "lane", "s")[0] is None
assert ui_status.job_ended("job:pilot", "lane", "s") is False
jobs.unit_state = lambda unit: {"ActiveState": "active", "LoadState": "loaded"}
assert providers.job("pilot", "lane", "s")[0] is True and ui_status.job_ended("job:pilot", "lane", "s") is False
jobs.unit_state = lambda unit: {"ActiveState": "inactive", "LoadState": "loaded"}
assert ui_status.job_ended("job:pilot", "lane", "s") is True
PY2
# a client that died leaves mouse reporting on: the card restores the terminal; a Ctrl-C returns to the card rather than ending it
python3 - "$SHOALD" <<'PY2' || fail "after an attach"
import contextlib, io, subprocess, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_view
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_view.run_attached([sys.executable, "-c", "import sys; sys.exit(3)"]) == 3
assert "\x1b[?1003l" in buf.getvalue() and "\x1b[?1006l" in buf.getvalue() and "\x1b[?25h" in buf.getvalue(), repr(buf.getvalue())
assert "\x1b7\x1b[?1049l" in buf.getvalue(), "the cursor saved just before: on the normal screen the restore would move it"
real = subprocess.run
def interrupted(*a, **k):
    raise KeyboardInterrupt
subprocess.run = interrupted
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ui_view.run_attached(["x"]) == 130
assert "\x1b[?1003l" in buf.getvalue()
subprocess.run = real
# a client killed outright leaves the tty raw: its settings come back too
import os, pty, termios
master, slave = pty.openpty()
os.dup2(slave, 0)
sys.stdin = os.fdopen(0, "r", closefd=False)
before = termios.tcgetattr(0)
with contextlib.redirect_stdout(io.StringIO()):
    ui_view.run_attached([sys.executable, "-c", "import tty; tty.setraw(0)"])
assert termios.tcgetattr(0) == before, "the tty stayed raw"
sys.stdin = io.StringIO()
# on a dead host: only r retries, q and Ctrl-C leave, and a stray mouse report does nothing
import routes
routes.view_argv = lambda *a: ["x"]
routes.reachable = lambda *a, **k: False
ui_view.FAST_EXIT_S, ui_view.ATTACH_RETRY_S = 60, 1
runs = []
def attempt(argv):
    runs.append(1)
    return 255
ui_view.run_attached = attempt
keys = iter(["\x1b", "<", "q"])
ui_view._getkey = lambda t, changed=None: next(keys)
with contextlib.redirect_stdout(io.StringIO()):
    assert ui_view.remote_attach("h", "s", "r") == 255
assert len(runs) == 1, runs  # mouse bytes fired no attempt
runs.clear()
keys = iter(["r", "q"])
with contextlib.redirect_stdout(io.StringIO()):
    ui_view.remote_attach("h", "s", "r")
assert len(runs) == 2, runs
runs.clear()
def stopped(argv):
    runs.append(1)
    return 130
ui_view.run_attached = stopped
with contextlib.redirect_stdout(io.StringIO()):
    assert ui_view.remote_attach("h", "s", "r") == 130
assert len(runs) == 1, runs  # Ctrl-C gives up
# stdin at EOF returns from a read at once: the retries stay paced, and this ends under its own bound
import time
ui_view.ATTACH_RETRY_S = 1
ui_view._getkey = lambda t, changed=None: ""
runs.clear()
class Enough(Exception):
    pass
def bounded(argv):
    runs.append(1)
    if len(runs) >= 3:
        raise Enough()
    return 255
ui_view.run_attached = bounded
t0 = time.time()
try:
    with contextlib.redirect_stdout(io.StringIO()):
        ui_view.remote_attach("h", "s", "r")
except Enough:
    pass
assert len(runs) == 3 and time.time() - t0 >= 1.9, (len(runs), time.time() - t0)
tries = []
def flaky(*a, **k):
    tries.append(1)
    if len(tries) < 2:
        raise KeyboardInterrupt
    return 0
ui_view._stub_loop = flaky
assert ui_view.stub("s", "r") == 0 and len(tries) == 2
tries.clear()
ui_view._standalone_loop = flaky
assert ui_view.standalone_stub("claude", "x", "seat") == 0 and len(tries) == 2
PY2
# items carry their titles from this host's digest; every standalone space has a lattice tab
python3 - "$SHOALD" <<'PY2' || fail "item titles and the standalone lattice tab"
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app, ui_graph
dg = {"items": {"repo-one#7": {"title": "Make it fast", "source": "s"}, "repo-one#8": {"title": "", "source": "s"}}}
assert ui_graph.item_titles(dg) == {"repo-one#7": "Make it fast"}, ui_graph.item_titles(dg)
assert ui_graph.item_titles(None) == {}
sp = ui_app.standalone_space({"label": "seat", "session": "abcd1234", "harness": "claude"})
assert [t["name"] for t in sp["tabs"]] == ["session"], "no lattice tab per space: the top bar's Lattice opens the global one"
PY2
# a question badge from ledger asks says what they ask, asks first, inside the report's 200 characters
python3 - "$SHOALD" <<'PY2' || fail "asks in the card's message"
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
r = {"slug": "jl", "host": "", "status": "wait", "sub": "local-ci", "session": "idle", "active": "repo#927:fix", "next": [],
     "asks": ["#945: map attention as two layer-restricted components, or one?", "#925 step 7: may I publish the converted lens privately?"],
     "says": "", "needs_you": True, "dismissed": False, "wait_done": False, "grants_pending": 0, "fill": "self", "blocker_stale": False,
     "wait": {"sub": "local-ci", "target": "job:rec666a", "holder": None, "rescan_utc": None},
     "can_progress": {"ok": True, "reasons": ["waiting-on-you"]}}
rep = ui_app.card_report(r, "t")
assert rep["state"] == "blocked" and rep["kind"] == "question", rep
assert rep["msg"].startswith("2 asks: #945: map attention") and "#925 step 7" in rep["msg"] and len(rep["msg"]) <= 200, rep["msg"]
one = ui_app.card_report(dict(r, asks=["#945: which map?"]), "t")["msg"]
assert one.startswith("1 ask: #945: which map? ·"), one
assert not ui_app.card_report(dict(r, asks=[], needs_you=False, can_progress={"ok": True, "reasons": []}), "t")["msg"].startswith("0 ask")
# the badge's asks: the card says how many (its shoal.asks label); none for an open prompt, which is answered in the session
assert rep["asks"] == 2 and rep["asks_badge"] and ui_app.ASKS_LABEL == "shoal.asks"
prompt = dict(r, can_progress={"ok": False, "reasons": ["blocked-on-question", "waiting-on-you"]})
pr = ui_app.card_report(prompt, "t")
assert pr["asks"] == 2 and not pr["asks_badge"], "an open prompt beside asks: the badge focuses the pane, the right-click opens the asks"
helper = ui_app.AGENTS_HELPER
assert 'shoalDialog(a, cx, shoalHasAsks(a) ? "asks" : "dismiss")' in helper and 'labels?.["shoal.asks"]' in helper
assert 'function shoalAsks(a, cx) {\n  shoalDialog(a, cx, "asks");\n}' in helper, \
    "a role row's badge opens its Asks whatever made it ask (an open prompt too); the dialog falls back when there is none"
badge = next(n for o, n in ui_app.CLONES["agents"][1] if o == '.items_center().justify_center().child("!");')
assert "on_click((_e, cx) => shoalAsks(a, cx))" in badge and ".id(`shoal-badge-" in badge, badge
assert "when(Boolean(a.address), (el) => el.id(`shoal-badge-" in badge, "no id without an address: they would all collide"
# the agents list's groups: a role's derived agent state, Dismissed once dismissed; nothing until the status carries it
row = {"agent": {"group": "waiting", "state": "remote-ci", "detail": "on  acme/app#12\nCI"}, "dismissed": False}
assert ui_app.role_agent(row) == ("waiting", "remote-ci", "on acme/app#12 CI"), "the detail is one line, for a tooltip"
assert ui_app.role_agent(dict(row, dismissed=True)) == ("dismissed", "remote-ci", "on acme/app#12 CI")
assert ui_app.role_agent({}) == ("", "", "") and ui_app.role_agent({"agent": {"group": "odd"}}) == ("", "", "")
assert len(ui_app.role_agent({"agent": {"group": "held", "state": "held", "detail": "x" * 500}})[2]) == ui_app.DETAIL_MAX
# a standalone seat: working; needs you at a question and after a reply until dismissed (the dismissal lapses at the next
# reply); working while its own background tasks run (2026-11-14); blocked or waiting on what it declared, for the turn that declared it
seat = lambda **k: dict({"state": "idle", "kind": "", "turn": "idle", "msg": "alive, between turns"}, **k)
agent2 = lambda *a, **k: ui_app.standalone_agent(*a, **k)[:2]
assert agent2(seat(state="working", turn="working")) == ("working", "working")
assert agent2(seat(state="blocked", kind="question", turn="blocked")) == ("needs-you", "question")
assert agent2(seat(turn="blocked", ended="2026-11-11T20:00:00.000Z")) == ("needs-you", "your-turn")
seen = {"needs_dismissed": {"ended": "2026-11-11T20:00:00.000Z"}}
assert agent2(seat(turn="blocked", ended="2026-11-11T20:00:00.000Z"), entry=seen) == ("dismissed", "your-turn")
assert agent2(seat(turn="blocked", ended="2026-11-11T21:00:00.000Z"), entry=seen) == ("needs-you", "your-turn"), \
    "a dismissal lapses at the next reply"
assert agent2(seat()) == ("held", "idle") and agent2(seat(turn="dead")) == ("held", "stopped")
assert agent2(seat(turn="blocked"), dismissed=True) == ("dismissed", "your-turn")
assert agent2(seat(bg=2, msg="between turns: 2 background tasks running")) == ("working", "background")
review = {"wait": {"on": "ext:reviewer", "target": "gh-pr:acme/app#9", "since": "2026-11-11T20:00:00Z", "sub": "session-blocked"}}
g = ui_app.standalone_agent(seat(turn="blocked", ended="2026-11-11T20:00:05.000Z"), entry=review)
assert g[:2] == ("blocked", "session-blocked") and "on ext:reviewer" in g[2] and "acme/app#9" in g[2], g
assert agent2(seat(turn="blocked", ended="2026-11-11T22:00:00.000Z"), entry=review) == ("needs-you", "your-turn"), \
    "a later turn's end lapses a wait it did not declare again"
assert agent2(seat(), entry={"wait": {"target": "gh-run:acme/app:7", "sub": "remote-ci"}}) == ("waiting", "remote-ci")
assert agent2(seat(state="working", turn="working"), entry=review) == ("working", "working"), "a turn wins over a wait"
assert ui_app.standalone_agent(seat())[2] == "alive, between turns", "the report's message is the tooltip"
assert ui_app.standalone_agent(None) == ("", "", "")
# Muse and Codex seats: their status line; an attached client counts as a turn only while its journal moves
import muse as _muse
for line, want in (("ab status:busy", "working"), ("ab status:busy attached active", "working"),
                   ("ab status:busy attached quiet", "idle"), ("ab status:idle last:done rc:0", "idle")):
    orig_sl = _muse.status_line
    _muse.status_line = lambda s, line=line: line
    try:
        assert ui_app.native_report("muse", "s", "lc")["state"] == want, (line, want)
    finally:
        _muse.status_line = orig_sl
# 2026-12-10: an OpenCode seat's card reported nothing, so the seat left the agents list once its client was detached
# (Ctrl+C); its server's status line is there either way. An unknown session or an unreadable server gives no report.
import inspect as _inspect, json as _json, os as _os
import ui_view as _uv
_fs = _os.environ.get("SHOAL_FAKE_SESSIONS")
_os.environ["SHOAL_FAKE_SESSIONS"] = _json.dumps({"opencode": {"ses_b": "ses_b status:busy directory:/w",
                                                                "ses_i": "ses_i status:idle directory:/w"}})
try:
    assert ui_app.native_report("opencode", "ses_b", "oc")["state"] == "working"
    assert ui_app.native_report("opencode", "ses_i", "oc", "/w")["state"] == "idle"
    assert ui_app.native_report("opencode", "ses_gone", "oc") is None, "no line: no report, not a wrong idle"
finally:
    if _fs is None:
        _os.environ.pop("SHOAL_FAKE_SESSIONS", None)
    else:
        _os.environ["SHOAL_FAKE_SESSIONS"] = _fs
_loop = _inspect.getsource(_uv._standalone_loop)
import backends as _be_check
assert 'harness in _be.ecosystems()' in _loop and {"claude", "muse", "codex", "opencode", "google"} <= set(_be_check.ecosystems()), "every ecosystem's seat card reports its session"
# 2026-12-11: the seat watchdog, the safety net behind a seat's own wake path. Mail to ext:<label> that came after the
# seat's last activity and waited past the grace wakes it once; a turn with no activity past the hang limit and a harness
# that does not answer raise an alert, which puts the seat's row in needs you until it clears
import seat_watchdog as _wd
_orig_probe = _wd.probe
_turn = {"v": "idle"}
_wd.probe = lambda e, rows=None: _turn["v"]
_os.environ["SHOAL_FAKE_SEAT_ACTIVITY"] = _json.dumps({"op": 1000.0})
try:
    T0 = 1000.0
    iso = _wd.now_iso
    box = [{"ts": iso(T0 - 60), "id": "m-old", "by": "r", "text": "before its last activity", "sid": "s"},
           {"ts": iso(T0 + 60), "id": "m-new", "by": "r", "text": "after it", "sid": "s"}]
    sent = []
    wake = lambda label, text: sent.append((label, text)) or "woken: test"
    e = {"label": "op", "harness": "opencode", "session": "ses_x"}
    assert _wd.step(e, now=T0 + 60 + 5 * 60, mail=lambda l: box, wake=wake) == [] and not sent, "inside the grace: nothing"
    n = _wd.step(e, now=T0 + 60 + 16 * 60, mail=lambda l: box, wake=wake)
    assert len(sent) == 1 and "[m-new]" in sent[0][1] and "m-old" not in sent[0][1] and "ext:op" in sent[0][1], sent
    assert e["watchdog_state"]["woke"] == ["m-new"] and "woke it with 1" in n[0], (e, n)
    assert _wd.step(e, now=T0 + 60 + 30 * 60, mail=lambda l: box, wake=wake) == [] and len(sent) == 1, "once per message"
    e2 = {"label": "op", "harness": "opencode", "session": "ses_x"}
    _wd.step(e2, now=T0 + 60 + 16 * 60, mail=lambda l: box, wake=lambda l, t: "not woken: the seat is mid-turn")
    assert not (e2["watchdog_state"].get("woke")), "a wake that did not land is retried, not marked delivered"
    # hung: busy past the hang limit with no activity, cleared when the turn ends
    _turn["v"] = "working"
    e3 = {"label": "op", "harness": "opencode", "session": "ses_x"}
    _wd.step(e3, now=T0 + 100, mail=lambda l: [], wake=wake)
    assert "alert" not in e3["watchdog_state"] and e3["watchdog_state"]["busy_since"]
    n = _wd.step(e3, now=T0 + 100 + 46 * 60, mail=lambda l: [], wake=wake)
    assert e3["watchdog_state"]["alert"]["kind"] == "hung" and n, (e3, n)
    assert ui_app.standalone_agent(seat(state="working", turn="working"), entry=e3)[:2] == ("needs-you", "watchdog")
    assert _wd.step(e3, now=T0 + 100 + 50 * 60, mail=lambda l: [], wake=wake) == [], "one note per episode"
    _turn["v"] = "idle"
    _wd.step(e3, now=T0 + 100 + 55 * 60, mail=lambda l: [], wake=wake)
    assert "alert" not in e3["watchdog_state"] and "busy_since" not in e3["watchdog_state"]
    assert ui_app.standalone_agent(seat(), entry=e3)[:2] == ("held", "idle")
    # down: no answer past the limit; mail is not attempted while down; cleared when it answers
    _turn["v"] = "unknown"
    e4 = {"label": "op", "harness": "opencode", "session": "ses_x"}
    _wd.step(e4, now=T0, mail=lambda l: box, wake=wake)
    assert "alert" not in e4["watchdog_state"]
    _wd.step(e4, now=T0 + 11 * 60, mail=lambda l: box, wake=wake)
    assert e4["watchdog_state"]["alert"]["kind"] == "down" and len(sent) == 1, e4
    _turn["v"] = "idle"
    n = _wd.step(e4, now=T0 + 12 * 60, mail=lambda l: [], wake=wake)
    assert "alert" not in e4["watchdog_state"] and any("answering again" in x for x in n), (e4, n)
    # coverage: auto is on for this host's operator seats only; on and off as set
    assert _wd.enabled({"label": "op", "watchdog": "on"}) and not _wd.enabled({"label": "op", "watchdog": "off"})
finally:
    _wd.probe = _orig_probe
    _os.environ.pop("SHOAL_FAKE_SEAT_ACTIVITY", None)
tip = next(n for o, n in ui_app.CLONES["agents"][1] if o.startswith('\n        .on_click(() => run("pane.focus"'))
assert 'el.tooltip(shoalTip(a))' in tip and 'shoalLabel(a, "shoal.detail")' in helper, tip
# the clone's sections, run under Node on stand-in terminals: the group decides, Herdr's status where there is none
import os, shutil, subprocess, tempfile
if shutil.which("node"):
    js = "\n".join(l for l in helper[:helper.index("export default class Agents extends View {")].split("\n") if not l.startswith("import "))
    js = ('const shared = () => ({}); const run = () => null; const panes = () => []; const openOverlay = () => null;\n'
          'const FILES = {}; let fileReads = 0; const appHome = () => "/app";\n'
          'const readTextFile = async (p) => (fileReads++, FILES[p] ?? null);\n'
          'const T = { r1: { "shoal.group": "waiting", "shoal.state": "remote-ci", "shoal.pane": "alpha/core" },\n'
          '            r2: { "shoal.group": "dismissed", "shoal.state": "asked" }, s1: { "shoal.state": "your-turn" },\n'
          '            a1: { "shoal.group": "working", "shoal.state": "working", "shoal.pane": "alpha/core", "shoal.attached": "1" },\n'
          '            a2: { "shoal.group": "working", "shoal.state": "working", "shoal.pane": "standalone/seat", "shoal.attached": "1",\n'
          '                  "shoal.detail": "running a turn" }, a3: { "shoal.attached": "1" } };\n'
          'const Q = {}; let reads = 0;\n'
          'const terminals = () => (reads++, Object.entries(T).map(([address, labels]) => ({ address, labels, report: Q[address] })));\n'
          + js +
          'const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) { console.error(m, a, b); process.exit(1); } };\n'
          'eq(shoalRank({ address: "r1" }, 4), SHOAL_RANK.waiting, "the group wins over the reported status");\n'
          'eq(SHOAL_SECTION[shoalRank({ address: "r2" }, 4)], "Dismissed", "a dismissed row stands apart");\n'
          'eq(SHOAL_SECTION[shoalRank({ address: "x" }, 4)], "Needs you", "no group: Herdr\'s blocked is needs-you");\n'
          'eq(SHOAL_SECTION[shoalRank({ address: "x" }, 3)], "Done", "and its done keeps its section");\n'
          'eq(SHOAL_SECTION[shoalRank({ address: "x" }, 1)], "Idle", "and idle");\n'
          'const order = ["needs-you", "working", "waiting", "blocked", "held", "dismissed"].map((g) => SHOAL_RANK[g]);\n'
          'eq([...order].sort((a, b) => b - a), order, "sections in precedence order");\n'
          'eq(shoalMore({ address: "r1", space_name: "alpha" }, { role: "core" }, true, "x"), "alpha \\u00b7 remote-ci", "a role: space and state");\n'
          'eq(shoalMore({ address: "r1", space_name: "alpha" }, { role: "core" }, false, "x"), null, "under a space header: nothing");\n'
          'eq(shoalMore({ address: "s1" }, null, true, "session"), "your-turn", "a seat: its state");\n'
          'eq(shoalMore({ address: "y" }, null, true, "session"), "session", "another agent: its own detail");\n'
          'eq(shoalMore({ address: "a1", space_name: "alpha" }, { role: "core" }, true, "x"), "alpha \\u00b7 working \\u00b7 attached", "attached: said after the state");\n'
          'eq(shoalMore({ address: "a2" }, null, true, "session"), "working \\u00b7 attached", "an attached seat too");\n'
          'eq(shoalTip({ address: "a2" }), "attached \\u00b7 running a turn", "and its tooltip");\n'
          'eq(shoalTip({ address: "a3" }), "attached", "with no detail");\n'
          # the client attached under a card says blocked on a question: needs you at once, before the labels say so
          'Object.assign(T, { d1: { "shoal.group": "dismissed", "shoal.pane": "alpha/core" }, c1: { "shoal.group": "working", "shoal.pane": "alpha/core" },\n'
          '                   s2: { "shoal.group": "working", "shoal.pane": "standalone/seat" } });\n'
          'for (const x of ["r1", "d1", "s2"]) Q[x] = { app: "claude-code", kind: "question" };\n'
          'Q.c1 = { app: "core", kind: "question" };\n'
          'const b = (address, status = "blocked") => ({ address, status, space_name: "alpha" });\n'
          'eq(shoalClientNeed(b("r1")), "question", "its own client asks");\n'
          'eq([shoalRank(b("r1"), 2), shoalMore(b("r1"), { role: "core" }, true, "x"), shoalTrackKey(b("r1"))],\n'
          '   [SHOAL_RANK["needs-you"], "alpha \\u00b7 question", "shoal:needs-you"], "the row moves, says question and restarts its clock");\n'
          'eq(shoalTip(b("r1")), "its session asks you now (a question in its client)", "and says why");\n'
          'eq([shoalClientNeed(b("r1", "working")), shoalRank(b("r1", "working"), 2)], ["", SHOAL_RANK.waiting], "answered: the labels again");\n'
          'eq([shoalClientNeed(b("d1")), shoalRank(b("d1"), 4)], ["", SHOAL_RANK.dismissed], "a dismissed row stays dismissed");\n'
          'eq([shoalClientNeed(b("c1")), shoalRank(b("c1"), 2)], ["", SHOAL_RANK.working], "the card\'s own report is not the client\'s");\n'
          'eq(shoalClientNeed(b("s2")), "", "a seat\'s card reports its own");\n'
          # the row's host: the card's report title, else its host label (an attach client's report names none)
          'Object.assign(T, { h1: { "shoal.pane": "alpha/core", "shoal.host": "far" } });\n'
          'Q.h1 = { app: "core", title: "alpha/core@far2" };\n'
          'eq(shoalRole({ address: "h1" }).host, "far2", "the card\'s own report names the host");\n'
          'Q.h1 = { app: "claude-code", kind: "question" };\n'
          'eq(shoalRole({ address: "h1" }).host, "far", "under the client\'s report, the host label");\n'
          # and the other way: the client's turn runs after you answered there, while the labels still say asked
          'Object.assign(T, { n1: { "shoal.group": "needs-you", "shoal.state": "asked", "shoal.pane": "alpha/core" },\n'
          '                   n2: { "shoal.group": "needs-you", "shoal.state": "no-work", "shoal.pane": "alpha/core" },\n'
          '                   n3: { "shoal.group": "needs-you", "shoal.state": "question", "shoal.pane": "alpha/core" } });\n'
          'Q.n1 = { app: "claude-code", kind: "" }; Q.n2 = { app: "claude-code" }; Q.n3 = { app: "core" };\n'
          'eq([shoalRank(b("n1", "working"), 2), shoalMore(b("n1", "working"), { role: "core" }, true, "x"), shoalStale(b("n1", "working"))],\n'
          '   [SHOAL_RANK.working, "alpha \\u00b7 answered", SHOAL_STALE.answered], "answered in its client: working, greyed, until the labels catch up");\n'
          'eq(shoalTrackKey(b("n1", "working")), "shoal:working", "and its clock restarts there");\n'
          'Q.n1 = { app: "claude-code", kind: "question" };\n'
          'eq(shoalRank(b("n1"), 4), SHOAL_RANK["needs-you"], "the client asks again: needs you");\n'
          'eq(shoalRank(b("n2", "working"), 2), SHOAL_RANK["needs-you"], "a need that is not an ask stays");\n'
          'eq(shoalRank(b("n3", "working"), 2), SHOAL_RANK["needs-you"], "the card\'s own report is not the client\'s");\n'
          # one list a render: after shoalIndex no row reads the list again
          'shoalIndex(terminals());\n'
          'reads = 0;\n'
          'for (const a of Object.keys(T).map((x) => b(x))) { shoalRole(a); shoalRank(a, 2); shoalTip(a); shoalStale(a); shoalMore(a, null, true, "x"); shoalTrackKey(a); shoalBadge(a); }\n'
          'shoalFresh(Date.now());\n'
          'eq(reads, 0, "rows read the render\'s index, not the list");\n'
          'shoalHasAsks(b("r1")); eq(reads, 1, "a click reads the live list");\n'
          # an attached client's report keeps the card's own icon (its account badge), read from the program table
          'FILES["/app/programs.json"] = JSON.stringify({ programs: { core: { icon: "shoal-icons/claude-2.svg", tint: false } } });\n'
          'const plain = { key: "claude", icon: "icons/claude.svg", tint: false };\n'
          'Q.r1 = { app: "claude-code", kind: "question" };\n'
          'eq(shoalProgram({ address: "r1", program: plain }), plain, "before the table is read: the client\'s");\n'
          'await new Promise((r) => setTimeout(r, 10));\n'
          'eq(shoalProgram({ address: "r1", program: plain }).icon, "shoal-icons/claude-2.svg", "then the card\'s own badge");\n'
          'Q.c1 = { app: "core" };\n'
          'eq(shoalProgram({ address: "c1", program: plain }), plain, "the card\'s own report: Herdr\'s entry already is the card\'s");\n'
          'eq(shoalProgram({ address: "s2", program: plain }), plain, "a seat\'s card: its own");\n'
          'eq(fileReads, 1, "the table is read at most once a minute");\n')
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
        fh.write(js)
    r = subprocess.run(["node", fh.name], capture_output=True, text=True)
    os.unlink(fh.name)
    assert r.returncode == 0, r.stderr
# the issues and PRs an ask names: owner/repo#n, repo#n, a bare #n in the active item's repo; web links only, each once
import ui_actions, ui_graph
links = ui_actions.ask_links("#945 map it, see acme/other#3 and repo-one#7; again #945", "acme/repo-one#927:fix", {"repo-one": "acme/repo-one"})
assert [l["text"] for l in links] == ["acme/repo-one#945", "acme/other#3", "repo-one#7"], links
assert all(l["url"].startswith("https://github.com/") for l in links)
assert ui_actions.ask_links("no item here, just text", "", {}) == [] and ui_actions.ask_links("#5", "", {}) == [], "no repo: no link"
assert ui_actions.ask_links("gate #1916 failed; build #1929 passed; run #3; see #945", "acme/repo-one#927:fix", {})[0]["text"] == "acme/repo-one#945" \
    and len(ui_actions.ask_links("gate #1916 failed; build #1929 passed; run #3; see #945", "acme/repo-one#927:fix", {})) == 1, "build numbers are not issues"
assert ui_actions.ask_links("see lonely#4", "", {}) == [] or ui_graph.item_url("lonely#4", {}), "an owner it cannot name: no link"
PY2
# a dead watcher the role's next work re-arms is dormant: working on its job, not blocked; a dead watcher that matters
# still blocks, and every blocked card names its cause (a kind the core keeps, else the shoal.need label): no bare `!`
python3 - "$SHOALD" <<'PY2' || fail "dormant watcher and named needs"
import sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import health, ui_app, ui_herdr, ui_status
def row(reasons, session="idle", status="wait", sub="local-ci", **kw):
    r = {"slug": "r", "host": "", "status": status, "sub": sub, "session": session, "active": None, "next": [], "asks": [],
         "says": "", "needs_you": bool(set(reasons) & ui_status.NEEDS_REASONS), "dismissed": False, "wait_done": False,
         "wait": {"sub": sub, "target": "job:x", "holder": None, "rescan_utc": None} if status == "wait" else None,
         "can_progress": {"ok": False, "reasons": reasons}, "grants_pending": 0, "fill": "self", "blocker_stale": False}
    r.update(kw)
    return r
dormant = row(["watcher-dormant"])
assert ui_herdr.herdr_state(dormant) == "working" and ui_herdr.role_mode(dormant) == ui_herdr.MODE_JOB, ui_herdr.herdr_state(dormant)
assert ui_app.card_report(dormant, "t")["need"] == "" and ui_status.status_label(dormant) == "wait:local-ci"
dead = row(["watcher-dead"], status="active", sub=None)
rep = ui_app.card_report(dead, "t")
assert rep["state"] == "blocked" and rep["kind"] == "" and rep["need"] == "nowatch", rep
assert ui_app.card_report(row(["dead-worker"], session="dead", status="idle", sub=None), "t")["need"] == "dead"
assert ui_app.card_report(row(["blocker-role-cannot-take"], status="idle", sub=None), "t")["need"] == "stuck"
says = ui_app.card_report(row(["blocked-says-waiting"], session="blocked", status="idle", sub=None), "t")
assert says["state"] == "blocked" and says["kind"] == "question", says
assert ui_app.card_report(row([], status="idle", sub=None), "t")["need"] == ""
assert "watcher-dormant" in ui_status.ATTENTION
helper = ui_app.AGENTS_HELPER
assert 'SHOAL_NEED[term?.labels?.["shoal.need"]]' in helper and ui_app.NEED_LABEL == "shoal.need"
PY2
# the window's mark: SHOAL and its icon, through a patched copy of workspace-chrome that carries the icon file itself
python3 - "$SHOALD" "$S" <<'PY2' || fail "the SHOAL mark"
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
os.environ["HERDR_APP_HOME"] = os.path.join(sys.argv[2], "apphome-chrome")
import ui_app
name, (clone, patches) = "workspace-chrome", ui_app.CLONES["workspace-chrome"]
src = os.path.join(ui_app.app_home(), "mods", name)
os.makedirs(src)
open(os.path.join(src, "main.js"), "w").write("a" + patches[0][0] + 'svg("mods/workspace-chrome/search.svg")\n')
open(os.path.join(src, "search.svg"), "w").write("<svg/>")
ok, line = ui_app.install_clone(name)
dest = os.path.join(ui_app.app_home(), "mods", clone)
text = open(os.path.join(dest, "main.js")).read()
assert ok and 'child("SHOAL")' in text and "mods/shoal-chrome/shoal.png" in text and "mods/shoal-chrome/search.svg" in text, text
assert open(os.path.join(dest, "shoal.png"), "rb").read() == open(ui_app.CLONE_FILES[name]["shoal.png"], "rb").read()
assert os.path.exists(os.path.join(dest, "search.svg")) and ui_app.install_clone(name) == (True, ""), "current: nothing redone"
assert ui_app.LAYOUT_BLOCKS["workspace-chrome"] == clone
# the top bar: Home and Lattice beside Files and Changes, as the status bar's own commands
tname, (tclone, tpatches) = "tabs", ui_app.CLONES["tabs"]
tout = ui_app.patch_clone("x" + tpatches[0][0] + "\n" + tpatches[1][0] + 'svg("mods/tabs/win-min.svg")', tname, tpatches)
# the home space's lattice, board and usage tabs are left out of the tab strip: the top bar's buttons reach them
assert f'space?.name === "{ui_app.HOME_SPACE}"' in tout and '["lattice", "board", "usage"].includes(c.name)' in tout, tout
assert 'run("shoal-status.home")' in tout and 'run("shoal-status.lattice")' in tout and "mods/shoal-tabs/win-min.svg" in tout, tout
assert tout.index("shoal-lattice") < tout.index('panelButton("files"') and ui_app.LAYOUT_BLOCKS["tabs"] == "shoal-tabs"
assert 'run("mod.open", { name: "shoal-actions" })' in tout and tout.index("shoal-actions") < tout.index('panelButton("files"'), "Actions in the top bar too"
assert 'run("shoal-status.usage")' in tout and tout.index("shoal-actions") < tout.index("shoal-usage") < tout.index('panelButton("files"'), "Usage between Actions and Files"
assert 'run("shoal-status.board")' in tout and tout.index("shoal-lattice") < tout.index("shoal-board") < tout.index("shoal-actions"), "Board between Lattice and Actions"
assert ui_app.HOME_TABS == ("home", "lattice", "board", "usage") and "shoal-board" in ui_app.MODS
# the sidebar leaves out the home space on this computer (the top bar reaches it), and only that one
sname, (sclone, spatches) = "spaces", ui_app.CLONES["spaces"]
sout = ui_app.patch_clone("\n".join(o for o, _ in spatches), sname, spatches)
assert f'r.w.name === "{ui_app.HOME_SPACE}"' in sout and "r.w.machine == null" in sout, sout
PY2
# an idle subscription keeps its weekly reset (its last known schedule, rolled forward); ecosystems set aside drop out
XDG_CONFIG_HOME="$S/xdg-eco" python3 - "$SHOALD" <<'PY2' || fail "usage resets and ecosystems"
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import time
import subscription_usage as su, ui_status
T0 = time.time() - 3 * 604800 - 3600  # the last reading saw a weekly reset three weeks and an hour ago
seen = [{"bucket": "muse", "windows": [{"name": "5h", "used_percent": 40, "resets_at": T0 - 100, "minutes": 300},
                                       {"name": "week", "used_percent": 12, "resets_at": T0, "minutes": 10080}]}]
k = su.known_resets({}, seen)
assert k == {"muse/week": {"resets_at": T0, "minutes": 10080, "used_percent": 12}}, "a 5h window starts at first use: only the week"
assert su.known_resets({"known_resets": k}, [{"bucket": "muse", "windows": [], "idle": True}]) == k, "an idle reading keeps it"
row = {"rows": [{"bucket": "muse", "windows": [], "idle": True}], "known_resets": k}
now = time.time()
w = su.projected(row, now)["rows"][0]["windows"]
assert len(w) == 1 and w[0]["name"] == "week" and w[0]["used_percent"] == 0 and w[0]["projected"], w
assert now < w[0]["resets_at"] <= now + 604800 and abs((w[0]["resets_at"] - T0) / 604800 - round((w[0]["resets_at"] - T0) / 604800)) < 1e-9, w
assert su.projected({"rows": [{"bucket": "muse", "windows": [], "idle": True}]}, now)["rows"][0]["windows"] == [], "never seen: none"
line = su.render_lines({"accounts": [dict(su.projected(row, now), provider="muse")]})
assert "unused since its last reset" in line and "week 0%" in line, line
# ecosystems: the default is every one; one set aside drops its usage provider and is refused as a provider
assert set(ui_status.active_ecosystems()) == {"opencode", "claude", "codex", "muse", "google"}
ui_status.save_ui_config({"usage_providers": ["codex", "claude", "muse", "opencode-go"], "ecosystems": ["claude", "codex", "opencode"]})
ui_status.roles_on = lambda ecos: []
assert "muse" not in ui_status.active_ecosystems() and ui_status.usage_providers() == ["codex", "claude", "opencode-go"]
ui_status.roles_on = lambda ecos: ["sh-1/old-muse-role"] if "muse" in ecos else []
assert ui_status.usage_providers() == ["codex", "claude", "muse", "opencode-go"], "a live role still on it keeps its meter"
import types, ui_actions
spec = types.SimpleNamespace(sid="sh-1", home="", role=lambda s: None)
ui_actions._spec = lambda sid: spec
try:
    ui_actions.build("add-role", types.SimpleNamespace(shoal="sh-1", role="", slug="newrole", title="t", doc="/x.md", ecosystem="muse",
                                                       model="", effort="", host="", fill="", starter=False))
    raise SystemExit("a provider set aside was accepted")
except ui_actions.ActError as exc:
    assert "in use here" in str(exc), exc
# a change scheduled with --from takes over at its time (a subscription ending at its quota reset), with nothing to run
ui_status.save_ui_config({"ecosystems_from": {"at": now + 3600, "value": ["claude", "codex", "opencode"]}})
assert "muse" in ui_status.active_ecosystems(now) and "muse" not in ui_status.active_ecosystems(now + 3601)
assert ui_status.ecosystem_refusal("muse") == "" and ui_status.ecosystem_refusal("") == ""
ui_status.save_ui_config({"ecosystems": ["claude", "codex", "opencode"]})
assert "set aside on this host" in ui_status.ecosystem_refusal("muse") and ui_status.ecosystem_refusal("codex") == ""
import park
assert "set aside" in park._ecosystem_refusal("muse"), "handoff and add-role refuse one set aside"
# 2026-11-14: so do a standalone seat's handoff from the CLI and Add session (each had checked only the name)
import handoff_flow
try:
    handoff_flow.preflight("/nonexistent.md", "muse")
    raise SystemExit("a standalone handoff to a provider set aside was accepted")
except handoff_flow.HandoffError as exc:
    assert "set aside on this host" in str(exc), exc
try:
    ui_actions.build("add-session", types.SimpleNamespace(harness="muse", session_id="s-1", label="seat"))
    raise SystemExit("a seat on a provider set aside was accepted")
except ui_actions.ActError as exc:
    assert "set aside on this host" in str(exc), exc
import ui_herdr
assert ui_herdr.cmd_set(types.SimpleNamespace(key="ecosystems", value="claude,codex,opencode", from_utc="2026-11-16T00:00:00Z")) == 0
d = ui_status.ui_config()
assert d["ecosystems_from"]["utc"] == "2026-11-16T00:00:00Z" and d["ecosystems"] == ["claude", "codex", "opencode"], d
assert ui_herdr.cmd_set(types.SimpleNamespace(key="ecosystems", value="claude,codex,opencode,muse", from_utc="")) == 0
assert "ecosystems_from" not in ui_status.ui_config(), "a plain setting replaces a scheduled one"
assert ui_herdr.cmd_set(types.SimpleNamespace(key="ecosystems", value="claude", from_utc="tomorrow")) == 1
PY2
# the replay: the last day's tail events in ts order, numbered on their own, the live cursor untouched
python3 - "$SHOALD" <<'PY2' || fail "the graph replay"
import sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_graph
b = ui_graph.GraphBuilder()
now = time.time()
mk = lambda n, age, typ="msg": {"ts": ui_graph._iso(now - age), "type": typ, "by": "a", "to": "b", "_t": now - age, "_n": n,
                                 "_off": n, "_key": "s/a.jsonl", "_sid": "s", "_writer_file": "a"}
b.tail.files["s/a.jsonl"] = {"off": 0, "n": 4, "events": [mk(0, 90000), mk(1, 7200), mk(2, 60, "state"), mk(3, 30)]}
r = b._replay(now)
assert [e["seq"] for e in r["events"]] == [1, 2] and r["dropped"] == 0, r
assert r["events"][0]["ts"] < r["events"][1]["ts"] and r["from"] < r["to"], r
old = ui_graph.REPLAY_MAX
ui_graph.REPLAY_MAX = 1
try:
    r = b._replay(now)
    assert len(r["events"]) == 1 and r["dropped"] == 1 and r["events"][0]["ts"] == mk(3, 30)["ts"], r
finally:
    ui_graph.REPLAY_MAX = old
PY2
# standalone cards share one cached `claude agents` listing: a fresh one is read, a stale one is listed once, an empty one not kept
env -u SHOAL_FAKE_SESSIONS XDG_RUNTIME_DIR="$S/rows-run" python3 - "$SHOALD" <<'PY2' || fail "the shared session listing"
import os, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_status
calls = []
def listing():
    calls.append(1)
    return [{"sessionId": "s1", "pid": 7}] if len(calls) != 2 else []
ui_status.claude_rows = listing
t, rows = ui_status.claude_rows_cached()
assert rows == [{"sessionId": "s1", "pid": 7}] and len(calls) == 1
assert ui_status.claude_rows_cached() == (t, rows) and len(calls) == 1, "fresh: read, not listed"
t2, rows2 = ui_status.claude_rows_cached(max_age_s=-1)
assert len(calls) == 2 and rows2 == [], "stale: listed again"
p = os.path.join(os.path.dirname(ui_status.cache_path()), "claude-rows.json")
assert abs(__import__("json").load(open(p))["t"] - t) < 1e-6, "a failed listing does not replace the last good one"
assert os.stat(p).st_mode & 0o077 == 0, "the listing is private to its user"
PY2
# a local standalone Claude card reports its session: working, a question, idle, stopped; done once when a turn ends
python3 - "$SHOALD" <<'PY2' || fail "standalone card reports"
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import health, ui_app, ui_status, ui_view
rows = lambda st: [{"sessionId": "abcd1234-0000", "id": "abcd1234", "pid": 0 if st == "dead" else 7, "x": st}]
orig = (ui_status.claude_turn, ui_status.pending_question)
ui_status.claude_turn = lambda r: r["x"] if r.get("pid") else "dead"
ui_status.pending_question = lambda r, s: r.get("x") == "blocked"
try:
    sr = lambda st: ui_app.standalone_report(rows(st), "abcd1234-0000", "abcd1234", "seat")
    assert sr("working")["state"] == "working" and sr("idle")["state"] == "idle" and sr("dead")["msg"] == "stopped"
    b = sr("blocked")
    assert b["state"] == "blocked" and b["kind"] == "question" and b["msg"] == "waits at a question" and b["title"] == "standalone/seat", b
    # blocked with no prompt open: a seat's turn to be answered, not a question; idle, and it says so
    ui_status.pending_question = lambda r, s: False
    t = sr("blocked")
    assert t["state"] == "idle" and t["kind"] == "" and t["msg"] == "your turn: waiting for a reply", t
    ui_status.pending_question = lambda r, s: r.get("x") == "blocked"
    assert ui_app.standalone_report([], "abcd1234-0000", "", "seat") is None, "a failed listing says nothing"
    # the card: a turn it saw end is the `done`, once; an attach clears it
    seq = iter(["working", "idle", "idle", "working", "idle"])
    ui_status.claude_rows_cached = lambda: (0.0, rows(next(seq)))  # never the host's real cache file
    seat = ui_view._SeatReport(ui_app, "seat")
    got = [seat.text("abcd1234-0000", "abcd1234") for _ in range(3)]
    assert "state=working" in got[0] and "state=done" in got[1] and got[2] == "", got
    assert "state=working" in seat.text("abcd1234-0000", "abcd1234")
    seat.looked()
    assert "state=idle" in seat.text("abcd1234-0000", "abcd1234"), "seen after an attach: no done"
    # 2026-11-14: a Muse or Codex seat reports no turn end, so its declared wait lapses at one its card saw
    import ui_view as uv
    native = iter([{"state": "working"}, {"state": "idle"}])
    ui_app.native_report = lambda h, s, l, cwd="": dict({"kind": "", "turn": "idle", "msg": "", "bg": 0, "ended": "", "title": "",
                                                 "app": l}, **next(native))
    waited = {"wait": {"on": "ext:rev", "since": "2026-01-01T00:00:00Z", "sub": "session-blocked"}}
    uv._seat_entry = lambda label: waited
    marks = []
    uv._marks = lambda app, labels: marks.append(labels)
    mseat = uv._SeatReport(ui_app, "mseat")
    mseat.text("s-muse", "", harness="muse")
    mseat.text("s-muse", "", harness="muse")
    assert marks[-1][ui_app.STATE_LABEL] != "session-blocked", marks
finally:
    ui_status.claude_turn, ui_status.pending_question = orig
PY2
# 2026-11-25: Claude Code's own count of a seat's background tasks can hold shells and subagents that have ended; the
# seat then read working on its background with work that was over. Only what still runs counts: a shell whose output
# file a process holds open, a subagent its own record does not mark finished. The process scan (backends.task_writers)
# and Claude's tmp root (backends.claude_tmp_root) are faked at their function boundaries
python3 - "$SHOALD" "$S" <<'PY2' || fail "seat background tasks: only live ones"
import json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import backends, health, ui_app, ui_status
S = sys.argv[2]
SID = "5ea70000-0000-4000-8000-000000000001"
root = os.path.join(S, "claude-tmp")
tasks = os.path.join(root, "-work", SID, "tasks")
subs = os.path.join(S, "claude-home", "projects", "-work", SID, "subagents")
os.makedirs(tasks, exist_ok=True); os.makedirs(subs, exist_ok=True)
for t in ("bshellok", "bshelldone"):
    open(os.path.join(tasks, t + ".output"), "w").close()
for a, fin in (("aagentdone", True), ("aagentrun", False)):
    open(os.path.join(subs, f"agent-{a}.jsonl"), "w").close()
    json.dump({"finished": True} if fin else {"description": "x"}, open(os.path.join(subs, f"agent-{a}.meta.json"), "w"))
    os.symlink(os.path.join(subs, f"agent-{a}.jsonl"), os.path.join(tasks, a + ".output"))
backends.claude_tmp_root = lambda: root
backends.task_writers = lambda dirs: {"bshellok"} if dirs == [tasks] else set()
fan = [{"id": "bshellok", "kind": "shell", "label": "ci watch"}, {"id": "bshelldone", "kind": "shell", "label": "until .."},
       {"id": "aagentdone", "kind": "agent", "label": "a review"}, {"id": "aagentrun", "kind": "agent", "label": "a fix"},
       {"id": "todo:1", "kind": "todo", "label": "later"}, {"id": "bold", "kind": "shell", "doneAt": 1}]
row = {"sessionId": SID, "id": "5ea70000", "pid": 7, "tempo": "idle", "fan": fan,
       "inFlight": {"tasks": 4, "queued": 0, "kinds": ["local_bash", "local_agent"]}}
lt = backends.live_tasks(row, health.claude_job_state(row))
assert (lt["shells"], lt["agents"], lt["total"], lt["listed"], lt["ended"]) == (1, 1, 2, 4, 2), lt
orig = (ui_status.claude_turn, ui_status.pending_question)
ui_status.pending_question = lambda r, s: False
ui_status.claude_turn = lambda r: "idle"
try:
    rep = ui_app.standalone_report([row], SID, "5ea70000", "seat")
    assert rep["bg"] == 2 and rep["msg"] == ("between turns: 2 background tasks running (1 shell, 1 subagent); 2 more "
                                             "listed by Claude Code have ended"), rep
    assert ui_app.standalone_agent(rep)[:2] == ("working", "background")
    # every subagent finished and the shells ended: held, not working on a background that is over
    json.dump({"finished": True}, open(os.path.join(subs, "agent-aagentrun.meta.json"), "w"))
    backends.task_writers = lambda dirs: set()
    rep = ui_app.standalone_report([row], SID, "5ea70000", "seat")
    assert rep["bg"] == 0 and rep["msg"] == "alive, between turns", rep
    assert ui_app.standalone_agent(rep)[:2] == ("held", "idle"), ui_app.standalone_agent(rep)
finally:
    ui_status.claude_turn, ui_status.pending_question = orig
# the turn signal: a finished subagent Claude still counts no longer holds the session working
assert health.claude_liveness(row) == "idle", "a finished subagent"
json.dump({"description": "x"}, open(os.path.join(subs, "agent-aagentrun.meta.json"), "w"))
assert health.claude_liveness(row) == "busy", "a running one"
# Claude counting nothing (a stopped job keeps its last list): none, whatever the list says
assert backends.live_tasks(row, dict(health.claude_job_state(row), inFlight=None))["total"] == 0
# no task directory to check (another host's tmp, a reboot): as Claude lists it, never more than it counts
backends.claude_tmp_root = lambda: os.path.join(S, "no-such-tmp")
lt = backends.live_tasks(dict(row, inFlight={"tasks": 1, "kinds": ["local_bash"]}),
                         dict(health.claude_job_state(row), inFlight={"tasks": 1, "kinds": ["local_bash"]}))
assert lt["total"] == 1 and lt["ended"] == 3, lt
print("seat background tasks ok")
PY2
# a card says `done` once when its role finishes an item and rests; anything newer replaces it, an attach clears it
python3 - "$SHOALD" <<'PY2' || fail "the one-shot done report"
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
rep = lambda st="idle": {"state": st, "kind": "", "title": "t/r", "msg": "idle"}
row = lambda ts=None, item="repo#7:fix": {"slug": "r", "last_done": {"item": item, "ts": ts} if ts else None}
L = ui_app.DoneLatch()
assert L.apply(row("2026-01-01T00:00:00Z"), rep())["state"] == "idle", "what was done before the card started is not news"
got = L.apply(row("2026-01-01T01:00:00Z"), rep())
assert got["state"] == "done" and got["msg"].startswith("done repo#7:fix; ") and got["kind"] == "", got
assert L.apply(row("2026-01-01T01:00:00Z"), rep())["state"] == "done", "it holds while the role rests"
assert L.apply(row("2026-01-01T01:00:00Z"), rep("working"))["state"] == "working", "anything newer replaces it"
assert L.apply(row("2026-01-01T01:00:00Z"), rep())["state"] == "idle", "and it does not come back"
L.apply(row("2026-01-01T02:00:00Z"), rep())
L.looked()
assert L.apply(row("2026-01-01T02:00:00Z"), rep())["state"] == "idle", "an attach clears it"
assert L.apply(row("2026-01-01T03:00:00Z"), rep("working"))["state"] == "working", "finished and straight on: no done"
assert ui_app.DoneLatch().apply(row(), rep())["state"] == "idle", "a role with nothing done"
# the card writes a `done` once: the same `done` again would raise it after the operator looked
import ui_herdr
orig = ui_app.card_report
ui_app.card_report = lambda r, tag: rep()
try:
    L2 = ui_app.DoneLatch()
    assert ui_app.report_text(row("a"), "t", L2) and ui_app.report_text(row("a"), "t", L2, "x")
    first = ui_app.report_text(row("b"), "t", L2, "x")
    assert "state=done" in first, first
    assert ui_app.report_text(row("b"), "t", L2, first) == "", "not written twice"
    assert "state=idle" in ui_app.report_text(row("b"), "t", None, first), "a card with no latch reports as before"
finally:
    ui_app.card_report = orig
PY2
# Fill: `shoal set-fill` on one role, refused when it is already so; a renamed seat's session is that seat in the feed
python3 - "$SHOALD" <<'PY2' || fail "fill and the renamed seat"
import sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_actions, roles
role = types.SimpleNamespace(slug="core", fill="assigned", session="s")
spec = types.SimpleNamespace(sid="sh-1", roles=[role], role=lambda s: role if s == "core" else None)
ui_actions._spec = lambda sid: spec
roles.find_spec = lambda sid, explicit="": "/specs/sh-1/shoal.json"
a = lambda **k: types.SimpleNamespace(**{"shoal": "sh-1", "role": "core", "fill": "self", "note": "", **k})
args, cost, confirm = ui_actions.build("fill", a())
assert args == ["set-fill", "--spec", "/specs/sh-1/shoal.json", "--only", "core", "--fill", "self"] and confirm and "from the board" in cost, args
for bad, why in (({"fill": "assigned"}, "already"), ({"fill": "none"}, "self or assigned")):
    try:
        ui_actions.build("fill", a(**bad))
        raise SystemExit(f"accepted {bad}")
    except ui_actions.ActError as exc:
        assert why in str(exc), exc
# and the stored plan applies: every verb a plan builds is one the apply runs (Fill's set-fill was refused)
import tempfile, os as _os, ui_herdr
ran = []
ui_actions._stream = lambda argv, log, timeout=0: ran.append(argv) or (0, "fill assigned -> self")
ui_herdr.log_action = lambda argv, code: None
with tempfile.TemporaryDirectory() as d:
    r = ui_actions.execute({"verb": "fill", "argv": args}, _os.path.join(d, "progress.log"))
assert r["rc"] == 0 and ran == [args], (r, ran)
assert set(ui_actions.APPLY_VERBS) >= set(ui_actions.WRITE_VERBS) | {"set-fill"}
import ui_graph, ui_status, ui_herdr
ui_herdr.load_standalone = lambda raw=False: [{"harness": "claude", "session": "1136-aa", "job": "1136", "label": "shoal"},
                                             {"harness": "claude", "session": "2222-bb", "label": "other"}]
ui_status.claude_session = lambda rows, s, j="": {"1136-aa": {"name": "shoal-role-lifecycle"}, "2222-bb": {"name": "other"}}.get(s)
b = ui_graph.GraphBuilder()
b._harness_rows = lambda now: []
b._alias_seats(0)
assert ui_graph.EXT_ALIAS == {"shoal-role-lifecycle": "shoal"}, ui_graph.EXT_ALIAS
assert ui_graph.node_id("sh-1", "ext-shoal-role-lifecycle", set()) == "ext:shoal", "its writes land on the seat"
assert ui_graph.node_id("sh-1", "ext-unrelated", set()) == "ext:unrelated"
ui_status.claude_session = lambda rows, s, j="": {"1136-aa": {"name": "other"}}.get(s)
b._alias_seats(0)
assert ui_graph.EXT_ALIAS == {}, "a name another seat holds is left alone"
PY2
# the shoal icon goes into the user's icon theme under the launchers' name, once, keeping what was there
XDG_DATA_HOME="$S/icons-home" python3 - "$SHOALD" <<'PY2' || fail "the shoal icon"
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
theme = os.path.join(os.environ["XDG_DATA_HOME"], "icons", "hicolor")
old = os.path.join(theme, "scalable", "apps", "shoal.svg")
os.makedirs(os.path.dirname(old))
open(old, "w").write("<svg/>")
assert all(x.startswith("[dry-run] icon ") for x in ui_app.install_icon(True)) and open(old).read() == "<svg/>"
assert len(ui_app.install_icon()) == 3
assert open(old + ".bak-shoal").read() == "<svg/>" and "<title>shoal</title>" in open(old).read()
assert os.path.getsize(os.path.join(theme, "256x256", "apps", "shoal.png")) > 1000
assert ui_app.install_icon() == [], "a second install changes nothing"
assert ui_app.desktop_icon() == "shoal"
PY2
# a card keeps reporting through an attach, writes only a changed report, and stops when the attach ends
python3 - "$SHOALD" <<'PY2' || fail "report during attach"
import io, sys, time, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_herdr, ui_view
ui_view.CARD_REFRESH_S = 0.05
ui_herdr.shoal_tag = lambda sid: "tag"
state = {"v": "blocked"}
def fake_card(sid, slug, force=False, rows=None):
    rows.append({"state": state["v"], "ecosystem": state.get("eco", "claude")})
    return ""
ui_view.card = fake_card
def until(text, limit=10.0):  # the reporter's thread may start late on a busy host: wait for the report, not for a time
    end = time.monotonic() + limit
    while text not in out.getvalue() and time.monotonic() < end:
        time.sleep(0.01)
app = types.SimpleNamespace(report_text=lambda r, tag: f"<{r['state']}>")
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", app):
        until("<blocked>")
        state["v"] = "working"
        until("<working>")
        time.sleep(0.2)  # several refreshes more: a repeat would show
    n = out.getvalue()
    state["v"] = "idle"
    time.sleep(0.15)
    after = out.getvalue()
finally:
    sys.stdout = real
assert n == "<blocked><working>", n  # the answer shows while attached, and no repeats
assert after == n, after  # it stopped
out = io.StringIO()
state.update(v="blocked", eco="codex")
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", app):
        time.sleep(0.15)
finally:
    sys.stdout = real
assert out.getvalue() == "", out.getvalue()  # a client that reports itself is left to it
state["eco"] = "claude"
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", None):
        pass
    def boom(*a, **k):
        raise RuntimeError("no status")
    ui_view.card = boom
    with ui_view._report_during("s", "r", app):
        time.sleep(0.1)
finally:
    sys.stdout = real
assert out.getvalue() == "", out.getvalue()  # outside the app nothing; a failed read breaks nothing
PY2
# a card reads again on the status's rebuild, not only on its 15 s timer, attached or not: an open question reached the
# agents list up to a card refresh after the rebuild that saw it
XDG_RUNTIME_DIR="$S/rebuild-run" python3 - "$SHOALD" <<'PY2' || fail "card refresh on a rebuild"
import io, sys, time, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_herdr, ui_status, ui_view
ui_view.REBUILD_POLL_S = 0.02
t0 = time.time()
assert ui_view._getkey(0.1) == "" and time.time() - t0 >= 0.09, "no check: the whole timeout"
checks = []
t0 = time.time()
assert ui_view._getkey(5, lambda: checks.append(1) or len(checks) >= 3) == ""
assert time.time() - t0 < 1 and len(checks) == 3, (time.time() - t0, checks)
stamp = ui_status.cache_stamp()
assert stamp == 0, "no cache yet"
rebuilt = ui_view.rebuilt_since(stamp)
assert not rebuilt()
ui_status.write_cache({"v": 1, "ts": ui_status.iso(), "shoals": []})
assert rebuilt() and ui_status.cache_stamp() != stamp
ui_view.CARD_REFRESH_S = 30
ui_herdr.shoal_tag = lambda sid: "tag"
reads = []
app = types.SimpleNamespace(ATTACH_LABEL="x", report_text=lambda r, tag: "")
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", app, make=lambda: (reads.append(1), ("<x>", True))[1]):
        time.sleep(0.2)
        assert len(reads) == 1, reads
        time.sleep(0.01)
        ui_status.write_cache({"v": 1, "ts": ui_status.iso(), "shoals": []})
        time.sleep(0.2)
finally:
    sys.stdout = real
assert len(reads) == 2, ("the rebuild is read at once, not after CARD_REFRESH_S", reads)
assert out.getvalue() == "<x>", out.getvalue()
print("card refresh on a rebuild ok")
PY2
# the agents list's labels stay current through an attach, whatever the harness: they go through the core, not the terminal
HC_TERMINAL_ID=t9 python3 - "$SHOALD" <<'PY2' || fail "labels during attach"
import io, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app, ui_herdr, ui_view
ui_view.CARD_REFRESH_S = 0.05
ui_herdr.shoal_tag = lambda sid: "tag"
row = {"slug": "r", "ecosystem": "muse", "agent": {"group": "waiting", "state": "remote-ci", "detail": "acme/app#3"}}
ui_view.card = lambda sid, slug, force=False, rows=None: rows.append(dict(row)) or ""
ui_app.card_report = lambda r, tag: {"need": "", "asks": 0, "asks_badge": False}
marks = []
ui_app.hc_label = lambda t, labels: marks.append(dict(labels))
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", ui_app):
        time.sleep(0.2)
        row["agent"] = {"group": "needs-you", "state": "asked", "detail": "may I merge?"}
        time.sleep(0.2)
finally:
    sys.stdout = real
groups = [m.get(ui_app.GROUP_LABEL) for m in marks if ui_app.GROUP_LABEL in m]
assert groups == ["waiting", "needs-you"], marks  # written while attached, once per change
assert out.getvalue() == "", "a Muse client draws its own: no report on its terminal"
PY2
# a report the attached client took away goes back (measured 2026-11-25: Claude's attach client clears the terminal's
# report when the background service restarts under it, and a card writing only changes left the seat off the agents
# list while the person worked in it); a report the client wrote itself is left to it
HC_TERMINAL_ID=t9 python3 - "$SHOALD" <<'PY2' || fail "a lost report comes back during an attach"
import io, sys, time, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app, ui_view
ui_view.CARD_REFRESH_S = 0.05
core = {"status": {"app": "seat", "state": "working"}}
gets = []
def hc_get(t):
    gets.append(t)
    if core.get("unreadable"):
        raise ui_app.AppError("no core")
    return {"address": t, "status": core["status"]}
class Term(io.StringIO):
    """The terminal: what the card writes there, the core holds as the terminal's report."""
    def write(self, text):
        if "]7501;" in text:
            core["status"] = {"app": ui_view._osc_app(text), "state": "x"}
        return super().write(text)
app = types.SimpleNamespace(ATTACH_LABEL=ui_app.ATTACH_LABEL, hc_label=lambda t, l: None, hc_get=hc_get)
now = {"osc": ui_app.osc7501("working", "", "standalone/seat", "running a turn", app="seat"), "own": True}
def attach(steps, make=None):
    out = Term()
    real, sys.stdout = sys.stdout, out
    try:
        with ui_view._report_during("", "", app, make=make or (lambda: (now["osc"], now["own"]))):
            for step in steps:
                step()
                time.sleep(0.2)
    finally:
        sys.stdout = real
    return out.getvalue()
W = now["osc"]
X = ui_app.osc7501("idle", "", "standalone/seat", "between turns", app="seat")
# Claude: written once; the client clears the report (a service restart under it): written again, once
got = attach([lambda: None, lambda: core.update(status=None), lambda: None])
assert got == W * 2, repr(got)
assert gets and set(gets) == {"t9"}, "it reads its own terminal"
# and when the client reports the session itself, the card writes its own back (once: the core holds the card's again),
# so the row keeps the role's account badge and host (measured 2026-11-27: the row flipped at each turn boundary)
got = attach([lambda: None, lambda: core.update(status={"app": "claude-code", "state": "working"}), lambda: None])
assert got == W * 2, repr(got)
assert core["status"]["app"] == "seat", core
# but a client at a question or permission prompt keeps its report: the live signal of a question asked in it
got = attach([lambda: None, lambda: core.update(status={"app": "claude-code", "state": "blocked", "kind": "question"}),
              lambda: None])
assert got == W, repr(got)  # the first only
assert core["status"]["app"] == "claude-code", core
# a `done` already written (the card's text is "" after it) comes back as it was
seq = iter([ui_app.osc7501("done", "", "standalone/seat", "done its turn", app="seat")] + [""] * 1000)
got = attach([lambda: None, lambda: core.update(status=None), lambda: None], make=lambda: (next(seq), True))
assert got.count("state=done") == 2 and got.count("\x1b]7501;") == 2, repr(got)
# Codex: the client's own report is left to it, changes and all; a lost one is replaced by the card's, which is then
# kept current while the core holds it, until the client reports again
now.update(own=False)
core["status"] = {"app": "codex", "state": "working"}
got = attach([lambda: None, lambda: now.update(osc=X)])
assert got == "", repr(got)
now["osc"] = W
got = attach([lambda: core.update(status=None), lambda: now.update(osc=X),
              lambda: core.update(status={"app": "codex", "state": "working"}), lambda: now.update(osc=W)])
assert got == W + X, repr(got)
# a terminal that cannot be read: nothing is judged lost, and a Claude card writes its changes as before
now.update(own=True, osc=W)
core.update(unreadable=True, status=None)
got = attach([lambda: None, lambda: now.update(osc=X)])
assert got == W + X, repr(got)
assert ui_view._core_status(types.SimpleNamespace()) == (False, None), "an adapter with no reader: nothing known"
assert ui_view._osc_app(W) == "seat" and ui_view._osc_app(ui_app.OSC_CLEAR) == ""
PY2
# freshness (maintainer, 2026-11-22: at startup the agents list, lattice and rail showed status not live yet, ~30 s,
# with nothing to say so): one rule in ui_status; the card's shoal.stale label, `starting` until its first read lands
HC_TERMINAL_ID=t9 python3 - "$SHOALD" <<'PY2' || fail "freshness rule and the card's stale label"
import sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import routes, ui_app, ui_status, ui_view
now = 1_800_000_000.0
f = ui_status.freshness(now - 30, now)
assert f == {"as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)), "age_s": 30,
             "stale_after_s": ui_status.STALE_AFTER_S, "stale": False, "reasons": []}, f
assert not ui_status.is_stale(f, now) and not ui_status.is_stale(f, now + ui_status.STALE_AFTER_S - 31)
assert ui_status.is_stale(f, now + ui_status.STALE_AFTER_S), "a doc kept after its writer stopped goes stale by its age"
old = ui_status.freshness(now - ui_status.STALE_AFTER_S - 1, now, ["unread"])
assert old["stale"] and old["reasons"] == ["old", "unread"], old
assert ui_status.freshness(now, now, ["unread", "unread", ""])["reasons"] == ["unread"]
assert ui_status.is_stale({"stale": True, "as_of": "x"}) and not ui_status.is_stale(None), "no block (an older feed): not judged"
assert set(ui_status.STALE_REASONS) >= {"old", "unread", "host-old", "starting"}
# a row: only a role on another host can be behind, and only one this host has a route to
routes.route = lambda h: {"ssh": "u@far.invalid"} if h == "far" else None
assert ui_status.row_stale({"session": "remote", "host": "far"}) == "unread", "built without its host's live state"
assert ui_status.row_stale({"session": "remote", "host": "noroute"}) == "", "a host with no route is never read: not behind"
assert ui_status.row_stale({"session": "blocked", "host": "far", "remote_status": {"ok": True, "stale": False}}) == ""
assert ui_status.row_stale({"session": "blocked", "host": "far", "remote_status": {"ok": False, "stale": True}}) == "host-old"
assert ui_status.row_stale({"session": "idle", "host": "here"}) == ""
# the card's labels carry the row's reason; a card that leaves clears it with the rest
assert ui_app.STALE_LABEL == "shoal.stale" and ui_app.STALE_LABEL in ui_app.CARD_LABELS
row = {"slug": "r", "session": "remote", "host": "far", "agent": {"group": "needs-you", "state": "asked", "detail": "x"},
       "can_progress": {"ok": True, "reasons": []}}
ui_app.card_report = lambda r, tag: {"need": "", "asks": 0, "asks_badge": False}
assert ui_view._card_labels(ui_app, row)[ui_app.STALE_LABEL] == "unread"
# and the role's host, for the row while the attach client's report (no host in it) is the terminal's
assert ui_app.HOST_LABEL in ui_app.CARD_LABELS and ui_view._card_labels(ui_app, row)[ui_app.HOST_LABEL] == "far"
assert ui_view._card_labels(ui_app, dict(row, session="blocked", remote_status={"ok": True}))[ui_app.STALE_LABEL] == ""
# and when the role last wrote its state or queue, as an absolute time the list counts up ("" without one)
assert ui_app.UPDATED_LABEL == "shoal.updated" and ui_app.UPDATED_LABEL in ui_app.CARD_LABELS
assert ui_view._card_labels(ui_app, dict(row, status_ts="2026-12-03T09:31:00Z"))[ui_app.UPDATED_LABEL] == "2026-12-03T09:31:00Z"
assert ui_view._card_labels(ui_app, row)[ui_app.UPDATED_LABEL] == ""
# a card starts `starting` (in the call that clears a stale attached mark: no extra label write) and its first read
# clears it; `q` clears it too
marks = []
ui_app.hc_label = lambda t, labels: marks.append(dict(labels))
ui_view.card = lambda sid, slug, force=False, rows=None: rows.append(dict(row, session="blocked", remote_status={"ok": True})) or "body"
ui_view._remote_host = lambda *a: ""
ui_app.report_text = lambda r, tag, latch=None, sent=None: ""
import ui_herdr
ui_herdr.shoal_tag = lambda sid: "tag"
ui_view._getkey = lambda t, changed=None: "q"
import types, ui_term
ui_term.CodeWatch = lambda: types.SimpleNamespace(check=lambda: None)
ui_term.fit_frame = lambda body, keys: body
import io
real, sys.stdout = sys.stdout, io.StringIO()
try:
    ui_view.stub("s", "r")
finally:
    sys.stdout = real
assert marks[0] == {ui_app.ATTACH_LABEL: "", ui_app.STALE_LABEL: "starting"}, marks
first = next(m for m in marks[1:] if ui_app.STALE_LABEL in m)
assert first[ui_app.STALE_LABEL] == "" and first[ui_app.GROUP_LABEL] == "needs-you", marks
assert marks[-1][ui_app.STALE_LABEL] == "" and marks[-1][ui_app.GROUP_LABEL] == "", "leaving clears every status label"
assert marks[-1][ui_app.UPDATED_LABEL] == "", "the last update too"
# the agents list greys a row while its card says it is not live, and its tooltip says why before the last known detail
helper = ui_app.AGENTS_HELPER
name = next(n for o, n in ui_app.CLONES["agents"][1] if o.startswith(".text_color(idle ? t.muted"))
assert "shoalStale(a) ? t.muted" in name and "\u27f3" in name, name
tip = next(n for o, n in ui_app.CLONES["agents"][1] if o.startswith('\n        .on_click(() => run("pane.focus"'))
assert "el.tooltip(shoalTip(a))" in tip, tip
import shutil, subprocess, tempfile
if shutil.which("node"):
    js = "\n".join(l for l in helper[:helper.index("export default class Agents extends View {")].split("\n") if not l.startswith("import "))
    js = ('const shared = () => ({}); const run = () => null; const panes = () => []; const openOverlay = () => null;\n'
          'const T = { r1: { "shoal.stale": "starting", "shoal.detail": "asks: merge?" }, r2: { "shoal.stale": "unread" },\n'
          '            r3: { "shoal.detail": "on CI" }, r4: { "shoal.stale": "odd" } };\n'
          'const terminals = () => Object.entries(T).map(([address, labels]) => ({ address, labels }));\n'
          + js +
          'const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) { console.error(m, a, b); process.exit(1); } };\n'
          'eq(shoalTip({ address: "r1" }), "updating: its card is reading the status \\u00b7 last known: asks: merge?", "why, then the last known");\n'
          'eq(shoalTip({ address: "r2" }), "updating: its host\'s live state is not read yet", "a host not read");\n'
          'eq(shoalTip({ address: "r3" }), "on CI", "a live row: its detail");\n'
          'eq(shoalStale({ address: "r4" }), "odd", "a reason it does not know: said as it is");\n'
          'eq(shoalStale({ address: "r3" }), "", "live");\n')
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
        fh.write(js)
    r = subprocess.run(["node", fh.name], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
print("freshness ok")
PY2
# answered, refreshing (maintainer, 2026-11-24: three rows stayed in Needs you, asked, after their questions were
# answered): your reply since the role's last write answers its asks (waiting, answered); a card shows what it knows
# sooner (your reply written on its host, its session running again) greyed as `answered` or `resumed`; a new ask, a
# question still open or a held wake stays asked
HC_TERMINAL_ID=t9 env -u SHOAL_FAKE_SESSIONS python3 - "$SHOALD" "$S/answered" <<'PY2' || fail "answered, refreshing"
import datetime, os, sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
os.environ["XDG_RUNTIME_DIR"] = sys.argv[2]
import backends, ui_app, ui_herdr, ui_status, ui_view
now = datetime.datetime(2026, 11, 24, 20, 0, tzinfo=datetime.timezone.utc)
msg = lambda ts, text="", wake=None: {"ts": ts, "type": "msg", "by": "user", "to": "r", "text": text, "wake": wake}
A = ui_status.reply_answer
assert ui_status.reply_asks("re ask 2: Deny.\nre ask 1: Grant merge. ok") == [1, 2]
assert A([msg("2026-11-24T19:59:00Z", "re ask 1: Grant\nre ask 2: Defer")], ["a", "b"], now)["partial"] is False
part = A([msg("2026-11-24T19:59:00Z", "re ask 2: Defer")], ["a", "b"], now)
assert part["asks"] == [2] and part["partial"], part
assert A([msg("2026-11-24T19:59:00Z", "go ahead", True)], ["a", "b"], now)["asks"] == [1, 2], "a woken reply answers every ask"
assert A([msg("2026-11-24T19:59:00Z", "fyi")], ["a"], now) is None, "a plain note without a wake answers nothing"
assert A([msg("2026-11-24T19:59:00Z", "re ask 7: x")], ["a"], now) is None, "an ask it does not have"
assert A([msg("2026-11-24T19:40:00Z", "", True)], ["a"], now)["late"], "past ANSWER_PICKUP_S: not being taken up"
assert A([], ["a"], now) is None and A([msg("2026-11-24T19:59:00Z", "", True)], [], now) is None
# the agents list's state: answered while it is taken up; still asked for a part, a late one, or a reason that holds it
role = types.SimpleNamespace(fill="self")
q = {"asks": ["May I merge 12?", "Retire the lane?"]}
st = lambda reasons=(), sess="idle", answer=None: ui_status.agent_state(role, "waiting", "local-ci", {}, q, ["waiting-on-you", *reasons],
                                                                        sess, False, None, answer)
full = A([msg("2026-11-24T19:59:00Z", "re ask 1: y\nre ask 2: n")], q["asks"], now)
g = st(answer=full)
assert (g["group"], g["state"]) == ("waiting", "answered") and "May I merge 12?" in g["detail"], g
assert (st(answer=None)["group"], st(answer=None)["state"]) == ("needs-you", "asked")
assert st(sess="working", answer=full)["group"] == "working", "a turn running is working, as before"
# a turn that waits at an open question prompt waits on you, whatever its tempo: with ledger asks beside it the row read
# working (and Claude Code's own `?`) while the session sat in its question
g = st(["blocked-on-question"], sess="working")
assert (g["group"], g["state"]) == ("needs-you", "asked"), g
g = st(answer=part)
assert g["state"] == "asked" and "you answered ask 2 of 2" in g["detail"], g
g = st(answer=dict(full, late=True, age_s=1200))
assert g["state"] == "asked" and "you answered 20m ago" in g["detail"], g
for hold in ("wakes-held", "blocked-on-question", "dead-worker"):
    assert st([hold], answer=full)["group"] == "needs-you", hold
# a card's faster read: only while the status row says it needs your answer, and only from something newer than it
row = {"slug": "r", "session": "blocked", "needs_you": True, "asks": list(q["asks"]), "as_of": "2026-11-24T19:59:00Z",
       "agent": {"group": "needs-you", "state": "asked", "detail": "May I merge 12?"},
       "can_progress": {"ok": True, "reasons": ["blocked-on-question", "waiting-on-you"]}}
t = lambda iso: datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
v, why = ui_status.card_view(row, None, {"session": "working", "prompt": False, "t": t("2026-11-24T19:59:20Z")})
assert why == "answered" and (v["agent"]["group"], v["agent"]["state"]) == ("working", "answered") and not v["needs_you"], v
assert "blocked-on-question" not in v["can_progress"]["reasons"] and ui_herdr.herdr_state(dict(v, wait=None, sub=None)) == "working"
assert ui_status.card_view(row, None, {"session": "working", "prompt": True, "t": t("2026-11-24T19:59:20Z")}) == (row, ""), \
    "a question still open is still asked"
assert ui_status.card_view(row, None, {"session": "working", "prompt": False, "t": t("2026-11-24T19:58:00Z")}) == (row, ""), \
    "a read older than the status says nothing new"
asked = dict(row, can_progress={"ok": True, "reasons": ["waiting-on-you"]}, session="idle")
v, why = ui_status.card_view(asked, None, {"session": "working", "prompt": False, "t": t("2026-11-24T19:59:20Z")})
assert why == "resumed" and v["agent"]["state"] == "working", "running again with no question closed: resumed, not answered"
reply = {"ts": "2026-11-24T19:59:30Z", "wake": True, "asks": [1, 2]}
v, why = ui_status.card_view(asked, reply, None)
assert why == "answered" and (v["agent"]["group"], v["agent"]["state"]) == ("waiting", "answered") and not v["needs_you"], v
assert ui_status.card_view(asked, dict(reply, asks=[1], wake=False), None) == (asked, ""), "one ask of two: still asked"
assert ui_status.card_view(asked, dict(reply, ts="2026-11-24T19:58:00Z"), None) == (asked, ""), "a reply the status has seen"
assert ui_status.card_view(row, reply, None) == (row, ""), "a question open in its session holds a reply"
assert ui_status.card_view(dict(asked, agent={"group": "working", "state": "working"}), reply, None)[1] == ""
assert ui_status.card_view(dict(asked, as_of=None), reply, None)[1] == "", "a row without its status time is not judged"
# the reply hint: `shoal msg --by user` keeps it under the shoal's state dir; a card reads it
sid = "answered-test-" + str(os.getpid())
ui_status.note_reply(sid, "r", {"ts": "2026-11-24T19:59:30Z", "id": "e1", "wake": True, "text": "re ask 1: y"})
assert ui_status.read_reply(sid, "r") == {"ts": "2026-11-24T19:59:30Z", "id": "e1", "wake": True, "asks": [1], "refs": [[1, "", ""]]}
assert ui_status.read_reply(sid, "other") is None
import shutil
shutil.rmtree(ui_status.state_dir(sid), ignore_errors=True)
# the card's labels: why it is ahead, else the row's own reason; and the newest status time once per host
ui_app.card_report = lambda r, tag: {"need": "", "asks": 0, "asks_badge": False}
assert ui_view._card_labels(ui_app, v, "answered")[ui_app.STALE_LABEL] == "answered"
assert ui_app.ASOF_LABEL == "shoal.asof" and ui_app.ASOF_LABEL in ui_app.CARD_LABELS
assert ui_status.claim_asof("2026-11-24T19:59:00Z") and not ui_status.claim_asof("2026-11-24T19:59:00Z"), "one card per rebuild"
assert not ui_status.claim_asof("2026-11-24T19:58:00Z") and ui_status.claim_asof("2026-11-24T19:59:40Z") and not ui_status.claim_asof("")
marks = []
ui_app.hc_label = lambda term, labels: marks.append(dict(labels))
ui_view._mark_asof(ui_app, {"as_of": "2026-11-24T20:00:20Z"})
ui_view._mark_asof(ui_app, {"as_of": "2026-11-24T20:00:20Z"})
assert marks == [{ui_app.ASOF_LABEL: "2026-11-24T20:00:20Z"}], marks
# _card_row reads the session only while the row needs your answer, and never for a role on another host
seen = []
ui_status.live_turn = lambda sid, slug, spec="": seen.append(slug) or {"session": "working", "prompt": False, "t": t("2026-11-24T19:59:20Z")}
ui_status.read_reply = lambda sid, slug: None
assert ui_view._card_row("s", "r", "", row)[1] == "answered" and seen == ["r"]
assert ui_view._card_row("s", "r", "", dict(row, session="remote"))[1] == "" and seen == ["r"], "another host's role: the status only"
assert ui_view._card_row("s", "r", "", dict(row, agent={"group": "waiting", "state": "local-ci"})) [1] == "" and seen == ["r"]
# a status pass lists `claude agents` once per kind, however often its rows ask; outside a pass every call lists
calls = []
backends.subprocess = types.SimpleNamespace(run=lambda argv, **k: calls.append(argv) or types.SimpleNamespace(returncode=0, stdout='[{"id": "y"}]'),
                                            SubprocessError=Exception, TimeoutExpired=Exception)
backends.claude_agents(True)
backends.claude_agents(True)
assert len(calls) == 2, calls
calls.clear()
with backends.agents_memo():
    backends.memo_keep((True, None), [{"id": "x"}])
    assert backends.claude_agents(True) == [{"id": "x"}], "a listing the pass already took"
    assert backends.claude_agents(False) == [{"id": "y"}] and backends.claude_agents(False) == [{"id": "y"}]
    with backends.agents_memo():
        assert backends.memo_rows((True, None)) == [{"id": "x"}], "a nested pass shares the memo"
assert len(calls) == 1, calls
assert backends.memo_rows((True, None)) is None, "nothing kept after the pass"
print("answered, refreshing ok")
PY2
# answered in the client, read before the answer (maintainer, 2026-11-26: a role on another host, whose question was
# answered in its client attached under the card, came back into Needs you with the chime for one rebuild): the
# status's live fields were read up to its host's pull age and READ_LAG_S before its time, and the client's own report
# of its turn, newer than that read, keeps the row working; the card reports `working`, never `blocked`
HC_TERMINAL_ID=t9 env -u SHOAL_FAKE_SESSIONS python3 - "$SHOALD" "$S/answered-client" <<'PY2' || fail "answered in the client"
import datetime, io, os, sys, time, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
os.environ["XDG_RUNTIME_DIR"] = sys.argv[2]
import ui_app, ui_herdr, ui_status, ui_view
t = lambda iso: datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
# the synthetic timeline: question answered 12:00:30; the other host's pull, 4 s old at the rebuild of 12:00:38, was
# listed before the answer reached its service
row = {"slug": "r", "ecosystem": "claude", "session": "blocked", "needs_you": True, "asks": ["Where may I render the notebook?"],
       "status": "active", "sub": None, "wait": None, "as_of": "2026-01-05T12:00:38Z",
       "remote_status": {"ok": True, "age_s": 4, "stale": False},
       "agent": {"group": "needs-you", "state": "asked", "detail": "Where may I render the notebook?"},
       "can_progress": {"ok": False, "reasons": ["blocked-on-question", "waiting-on-you"]}}
assert ui_status.row_read_at(row) == t("2026-01-05T12:00:38Z") - 4 - ui_status.READ_LAG_S
assert ui_status.row_read_at(dict(row, remote_status=None)) == t("2026-01-05T12:00:38Z") - ui_status.READ_LAG_S
assert ui_status.row_read_at(dict(row, as_of=None)) is None
answered = {"session": "working", "prompt": False, "t": t("2026-01-05T12:00:30Z")}
v, why = ui_status.card_view(row, None, answered)
assert why == "answered" and (v["agent"]["group"], v["agent"]["state"]) == ("working", "answered") and not v["needs_you"], v
assert ui_herdr.herdr_state(v) == "working", "no blocked report, so no chime"
later = dict(row, as_of="2026-01-05T12:01:20Z", remote_status={"ok": True, "age_s": 2, "stale": False})
assert ui_status.card_view(later, None, answered) == (later, ""), "a row read after the answer is the status's to show"
assert ui_status.card_view(row, None, dict(answered, session="blocked", prompt=True)) == (row, ""), "the client asks again"
# the client's report as the card reads it from the core: its own report and none say nothing
cores = {"now": {"status": {"app": "claude-code", "state": "working"}, "status_ms": 1767614430000}}
def hc_get(term):
    if cores["now"] is None:
        raise RuntimeError("no core")
    return cores["now"]
app = types.SimpleNamespace(hc_get=hc_get)
assert ui_view._client_turn(app, "r") == {"session": "working", "prompt": False, "t": 1767614430.0}
cores["now"] = {"status": {"app": "claude-code", "state": "blocked", "kind": "question"}, "status_ms": 1767614440000}
assert ui_view._client_turn(app, "r")["prompt"] is True
cores["now"] = {"status": {"app": "r", "state": "blocked"}, "status_ms": 1767614440000}
assert ui_view._client_turn(app, "r") is None, "the card's own report is not the client's"
cores["now"] = {"status": None}
assert ui_view._client_turn(app, "r") is None
cores["now"] = None
assert ui_view._client_turn(app, "r") is None and ui_view._client_turn(types.SimpleNamespace(), "r") is None
# _card_row: the client's read is the only one for a role on another host, and the newer one for a local role
ui_status.read_reply = lambda sid, slug: None
remote = dict(row, session="remote")
assert ui_view._card_row("s", "r", "", remote)[1] == "", "no client read: the status only"
assert ui_view._card_row("s", "r", "", remote, answered)[1] == "answered"
ui_status.live_turn = lambda sid, slug, spec="": {"session": "blocked", "prompt": True, "t": t("2026-01-05T12:00:20Z")}
assert ui_view._card_row("s", "r", "", row, answered)[1] == "answered", "the listing was older than the client's report"
ui_status.live_turn = lambda sid, slug, spec="": {"session": "blocked", "prompt": True, "t": t("2026-01-05T12:00:35Z")}
assert ui_view._card_row("s", "r", "", row, answered)[1] == "", "a newer listing with the question open wins"
# through an attach: the card reads the client's report before it reports, so it writes working (the status still
# says asked), and hands that read on for after the detach
ui_view.CARD_REFRESH_S = 0.05
ui_herdr.shoal_tag = lambda sid: "tag"
ui_view.card = lambda sid, slug, force=False, rows=None: rows.append(dict(remote)) or ""
cores["now"] = {"status": {"app": "claude-code", "state": "working"}, "status_ms": 1767614430000}
fake = types.SimpleNamespace(ATTACH_LABEL=ui_app.ATTACH_LABEL, hc_get=hc_get, hc_label=lambda term, labels: None,
                             report_text=lambda r, tag: f"<{ui_herdr.herdr_state(r)}>")
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", fake) as seen:
        time.sleep(0.2)
finally:
    sys.stdout = real
assert out.getvalue() == "<working>", out.getvalue()
assert seen["client"] == {"session": "working", "prompt": False, "t": 1767614430.0}, seen
# the client's turn is read each second, not only at a refresh: an answer moves the report at once, and a detach seconds
# after it still hands the card the answer (measured 2026-11-26: the last refresh's read still had the question open)
ui_view.CARD_REFRESH_S, ui_view.REBUILD_POLL_S = 30, 0.02
ui_view._cache_stamp = lambda: 0
cores["now"] = {"status": {"app": "claude-code", "state": "blocked", "kind": "question"}, "status_ms": 1767614420000}
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", fake) as seen:
        time.sleep(0.15)
        cores["now"] = {"status": {"app": "claude-code", "state": "working"}, "status_ms": 1767614430000}
        time.sleep(0.15)
finally:
    sys.stdout = real
assert out.getvalue() == "<blocked><working>", out.getvalue()
assert seen["client"]["session"] == "working", seen
cores["now"] = {"status": {"app": "claude-code", "state": "blocked", "kind": "question"}, "status_ms": 1767614420000}
ui_view.REBUILD_POLL_S = 30  # no tick before the detach: only the read as the attach ends sees the answer
out = io.StringIO()
real, sys.stdout = sys.stdout, out
try:
    with ui_view._report_during("s", "r", fake) as seen:
        time.sleep(0.05)
        cores["now"] = {"status": {"app": "claude-code", "state": "working"}, "status_ms": 1767614430000}
finally:
    sys.stdout = real
assert seen["client"] == {"session": "working", "prompt": False, "t": 1767614430.0}, seen
ui_view.REBUILD_POLL_S = 1.0
with ui_view._report_during("s", "r", None) as none:
    pass
assert none == {}, "outside the app: nothing read"
print("answered in the client ok")
PY2
# the agents list: the badge opens Asks for every role row, the row's time is time in its section, the header says how
# old the status is and counts it up each second (a fake timer drives it), and a row shown ahead of its status is
# greyed with why
python3 - "$SHOALD" <<'PY2' || fail "agents list: badge, time and status age"
import os, pathlib, sys, tempfile
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app, ui_herdr, ui_status, ui_view
helper = ui_app.AGENTS_HELPER
assert f"SHOAL_CARD_S = {ui_view.CARD_REFRESH_S}, SHOAL_FEED_S = {int(ui_herdr.FEED_INTERVAL_S)}, SHOAL_OLD_S = {ui_status.STALE_AFTER_S}" in helper, \
    "the header's cadence is the code's"
patches = dict(ui_app.CLONES["agents"][1])
assert patches['      const s = a.status === "done" ? "idle" : a.status;\n'] == "      const s = shoalTrackKey(a);\n"
assert any("shoalWhenEl(" in n for n in patches.values()) and any("shoalHead(t, now, this)" in n for n in patches.values())
# the row's start (and the sort within a section) is shoalWhen's, and the render notes that the list is looking
assert "shoalWhen(a, this.changed[a.address]?.at ?? 0).at" in patches["  since(a) {\n    return this.changed[a.address]?.at ?? 0;\n  }\n"]
assert patches["    this.track(list, now);\n"].startswith("    shoalWatch(now);\n")
assert "function shoalTickStep(view, now, cx) {\n  shoalWatch(now);" in helper, "the tick notes it too, before any early return"
# the tick starts in init, after Herdr's own 30 s redraw, and the copy's close cancels it
init = patches["    cx.timer.every(30000, (cx) => cx.notify());\n  }\n"]
assert "    shoalTick(this, cx);\n  }\n" in init and "async close(_cx) {\n    shoalStop(this);\n  }" in init, init
# the header's tiers are the lattice's own motion budget, copied beside the clone
motion = ui_app.CLONE_FILES["agents"]["motion.js"]
assert motion == os.path.join(ui_app.MOD_DIR, "lattice-view", "motion.js") and os.path.exists(motion)
assert 'from "./motion.js";' in helper
with tempfile.TemporaryDirectory() as home:
    os.environ["HERDR_APP_HOME"] = home
    os.makedirs(os.path.join(home, "mods", "agents"))
    open(os.path.join(home, "mods", "agents", "main.js"), "w").write("\n".join(o for o, _ in ui_app.CLONES["agents"][1]))
    ok, _line = ui_app.install_clone("agents")
    copied = os.path.join(home, "mods", "shoal-agents", "motion.js")
    assert ok and open(copied).read() == open(motion).read(), "the clone carries the lattice's motion.js"
    assert ui_app.install_clone("agents") == (True, ""), "current: nothing redone"
assert set(ui_status.CARD_AHEAD) <= set(ui_status.STALE_REASONS)
import shutil, subprocess, tempfile
if shutil.which("node"):
    js = helper[:helper.index("export default class Agents extends View {")]
    js = "\n".join(line for line in js.split("\n") if not line.startswith("import "))
    js = (f'import {{ resolveTier, rendererFromProcess }} from "{pathlib.Path(motion).as_uri()}";\n'
          'let opened = []; const shared = () => ({}); const run = () => null; const panes = () => [];\n'
          'const openOverlay = (o) => opened.push(o.props.verb);\n'
          'const now = Date.parse("2026-11-24T20:00:00Z");\n'
          'const T = { r1: { "shoal.pane": "s1/a", "shoal.group": "needs-you", "shoal.asof": "2026-11-24T19:59:30Z" },\n'
          '            "m2/t1": { "shoal.pane": "s1/b", "shoal.asof": "2026-11-24T19:58:00Z", "shoal.stale": "answered" },\n'
          '            "m2/t2": { "shoal.pane": "s1/c", "shoal.asof": "2026-11-24T19:59:50Z" },\n'
          '            s9: { "shoal.pane": "standalone/x" }, r3: { "shoal.stale": "resumed" } };\n'
          'let reads = 0; const terminals = () => (reads++, Object.entries(T).map(([address, labels]) => ({ address, labels })));\n'
          # an element records its text, color and tooltip; the window, the layout and the probe are the test's
          'const el = () => { const e = { kids: [] }; const p = new Proxy(e, { get: (o, k) => k in o ? o[k] : (...a) => {\n'
          '  if (k === "child") o.kids.push(a[0]); else if (k === "text_color") o.color = a[0]; else if (k === "tooltip") o.tip = a[0];\n'
          '  else if (k === "when") { if (a[0]) a[1](p); } return p; } }); return p; };\n'
          'const h_flex = el; const div = el;\n'
          'let WIN = { platform: "linux", active: true }, NARROW = false, SIDEBAR = { id: "sidebar" };\n'
          'const window = () => WIN; const narrow = () => NARROW; const layout = () => ({ id: "root", children: [SIDEBAR] });\n'
          'const find = (n, id) => n?.id === id ? n : (n?.children ?? []).map((c) => find(c, id)).find(Boolean) ?? null;\n'
          'let ENV = "SHOAL_LATTICE_RENDERER=gpu\\0HOME=/x"; const readTextFile = async () => ENV;\n'
          + js +
          'const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) { console.error(m, a, b); process.exit(1); } };\n'
          'const cx = { stop_propagation: () => null };\n'
          'shoalAsks({ address: "r1" }, cx); shoalAsks({ address: "m2/t1" }, cx); shoalAsks({ address: "s9" }, cx);\n'
          'eq(opened, ["asks", "asks"], "every role row\'s badge opens Asks, whatever its asks-badge label; a seat\'s keeps its pane");\n'
          'eq(shoalTrackKey({ address: "r1", status: "blocked" }), "shoal:needs-you", "the clock follows the section");\n'
          'eq(shoalTrackKey({ address: "x", status: "done" }), "idle", "no group: Herdr\'s own key");\n'
          'eq(shoalWhenTip("Needs you", "6m"), "6m in Needs you: since this list saw the row move there", "what the time is");\n'
          # the row's time in its section; the role's last ledger update (shoal.updated) is in its tooltip only. Herdr's own
          # duration format; a row's elements as the stand-ins record them: [its section time, its ledger time], tooltip
          'const duration = (ms) => { const m = Math.floor(ms / 60000); if (m < 1) return "<1m"; if (m < 60) return `${m}m`;\n'
          '  const h = Math.floor(m / 60); return h < 24 ? `${h}h` : `${Math.floor(h / 24)}d`; };\n'
          'const at = (s) => Date.parse(`2026-11-24T${s}:00Z`);\n'
          'const times = (address, section, stamp, status = "idle") => { const e = shoalWhenEl({ dim: "dim" }, { address, status }, section, at(stamp), now, duration);\n'
          '  return [e.kids.map((k) => k.kids[0]), e.tip]; };\n'
          'Object.assign(T, { w1: { "shoal.pane": "s1/w", "shoal.group": "waiting", "shoal.updated": "2026-11-24T13:00:00Z" },\n'
          '  w2: { "shoal.pane": "s1/w", "shoal.group": "waiting", "shoal.updated": "2026-11-24T19:40:00Z" },\n'
          '  w3: { "shoal.pane": "s1/w", "shoal.group": "waiting" },\n'
          '  k1: { "shoal.pane": "s1/k", "shoal.group": "working", "shoal.updated": "2026-11-24T19:50:00Z" },\n'
          '  s8: { "shoal.pane": "standalone/y", "shoal.group": "held" } });\n'
          'const UPD = (d) => ` \\u00b7 last ledger update ${d} ago: its last state or queue write`;\n'
          'eq(times("w1", "Waiting", "06:00"), [["7h"], "7h in Waiting: since its last ledger update, which the list uses because it did not see the change itself" + UPD("7h")],\n'
          '   "the overnight case: a stamp older than the last update starts at the update");\n'
          'eq(shoalWhen({ address: "w1" }, at("06:00")), { at: at("13:00"), ledger: true, upd: at("13:00") }, "the sort uses it too");\n'
          'eq(times("w2", "Waiting", "19:44"), [["16m"], "16m in Waiting: since this list saw the row move there" + UPD("20m")],\n'
          '   "live: a stamp newer than the last update is the list\'s own, the update beside it");\n'
          'eq(times("w3", "Waiting", "06:00"), [["14h"], "14h in Waiting: since this list saw the row move there"], "no update label: as before");\n'
          'eq(times("s8", "Held", "06:00"), [["14h"], "14h in Held: since this list saw the row move there"], "a seat: as before");\n'
          'eq(times("zz", null, "06:00"), [["14h"], "14h in this state: since this list saw the row move there"], "Herdr\'s own agent: as before");\n'
          # Working: a write comes inside the turn, so the stamp stands while the list watched without a break since it
          'SHOAL_WATCHED = at("12:00"); SHOAL_LOOKED = at("19:00");\n'
          'eq(times("k1", "Working", "19:00", "working"), [["1h"], "1h in Working: since this list saw the row move there" + UPD("10m")],\n'
          '   "a write in a turn the list watched start moves nothing");\n'
          'shoalWatch(at("19:01")); eq(SHOAL_WATCHED, at("12:00"), "a look within the gap keeps the watch");\n'
          'shoalWatch(at("19:55")); eq(SHOAL_WATCHED, at("19:55"), "a pause past the gap (asleep) starts it again");\n'
          'eq(times("k1", "Working", "19:00", "working")[0], ["10m"], "after a sleep: since the last update");\n'
          'const f = shoalFresh(now);\n'
          'eq(f.text, "status 30s ago", "the oldest machine\'s newest status");\n'
          'eq(f.old, false, "within the limit");\n'
          'if (!f.tip.includes("this computer: 30s ago") || !f.tip.includes("m2: 10s ago") || !f.tip.includes("every 15 s") || !f.tip.includes("counts up each second")) { console.error(f.tip); process.exit(1); }\n'
          'eq(shoalFresh(now + 7900).text, "status 37s ago", "to the second, not in steps of 5");\n'
          'eq(shoalFresh(now + 120000).old, true, "past the limit: said in the warning color");\n'
          'eq(shoalFresh(now + 300000).text, "status 5 min ago", "minutes");\n'
          'eq(shoalTip({ address: "m2/t1" }), "updating: you answered; the status is catching up", "greyed with why");\n'
          'eq(shoalStale({ address: "r3" }), "its session is running again; the status is catching up", "resumed");\n'
          # the tick, on a fake timer: it asks for a redraw only when the header would change, once per change
          'const th = { dim: "dim", blocked: "warn" };\n'
          'const asof = (h) => h.kids[1];\n'
          'const view = {}; let every = null, cancelled = 0, spawned = [], notes = 0;\n'
          'const tcx = { timer: { every: (ms, fn) => { every = { ms, fn }; return { cancel: () => { cancelled++; } }; } },\n'
          '  spawn: (fn) => spawned.push(fn), notify: () => { notes++; } };\n'
          'const task = shoalTick(view, tcx);\n'
          'eq([every.ms, spawned.length, view.shoalTimer === task], [500, 1, true], "a half-second check and one renderer probe");\n'
          '(async () => {\n'
          '  await spawned[0](tcx);\n'
          '  eq(view.shoalRenderer, "gpu", "the probe reads the renderer as the lattice does");\n'
          '  let clock = now; const realNow = Date.now; Date.now = () => clock;\n'
          '  every.fn(tcx); eq(notes, 0, "nothing before the header is first drawn");\n'
          '  let head = shoalHead(th, clock, view);\n'
          '  eq([asof(head).kids[0], asof(head).color], ["status 30s ago", "dim"], "drawn");\n'
          '  const drawn = [];\n'
          '  for (let i = 0; i < 2 * 75; i++) {\n'  # 75 s of half-second checks, the list redrawn whenever asked
          '    clock += 500; const before = notes; every.fn(tcx);\n'
          '    if (notes > before) { head = shoalHead(th, clock, view); drawn.push([asof(head).kids[0], asof(head).color]); }\n'
          '  }\n'
          '  eq(drawn.length, 31, "one redraw a second to 59 s, one for the first minute, one past 90 s: " + JSON.stringify(drawn));\n'
          '  eq(drawn.slice(0, 3).map((d) => d[0]), ["status 31s ago", "status 32s ago", "status 33s ago"], "counting up by one");\n'
          '  eq(drawn[28], ["status 59s ago", "dim"], "the last second");\n'
          '  eq(drawn[29], ["status 1 min ago", "dim"], "minutes from 60 s, still within the limit");\n'
          '  eq(drawn[30], ["status 1 min ago", "warn"], "the warning color once past 90 s, at the check that crosses it");\n'
          '  eq(clock - now, 75000, "75 s of checks");\n'
          '  shoalIndex(terminals()); head = shoalHead(th, clock, view); reads = 0;\n'
          '  for (let i = 0; i < 4; i++) { clock += 500; every.fn(tcx); }\n'
          '  eq(reads, 0, "the tick reads no list: it compares the times the header drew"); SHOAL_TERMS = SHOAL_COLORS = null;\n'
          '  head = shoalHead(th, clock, view); notes = 0;\n'
          # a redraw asked for and not drawn (a hidden block, another tab): no more until the list draws again
          '  for (const k of ["r1", "m2/t1", "m2/t2"]) T[k]["shoal.asof"] = new Date(clock - 10000).toISOString();\n'
          '  head = shoalHead(th, clock, view);\n'
          '  eq(asof(head).kids[0], "status 10s ago", "a new status");\n'
          '  notes = 0; clock += 1000; every.fn(tcx); clock += 1000; every.fn(tcx); clock += 1000; every.fn(tcx);\n'
          '  eq(notes, 1, "one redraw asked for, none while it is undrawn");\n'
          '  shoalHead(th, clock, view); clock += 1000; every.fn(tcx); eq(notes, 2, "drawn again: it counts on");\n'
          '  shoalHead(th, clock, view);\n'
          # no header: a collapsed rail, a hidden sidebar
          '  notes = 0; NARROW = true; clock += 1000; every.fn(tcx); eq(notes, 0, "the rail has no header"); NARROW = false;\n'
          '  SIDEBAR.hidden = true; clock += 1000; every.fn(tcx); eq(notes, 0, "a hidden sidebar"); SIDEBAR.hidden = false;\n'
          '  every.fn(tcx); eq(notes, 1, "shown again: it catches up at once"); shoalHead(th, clock, view);\n'
          # the motion tiers: a software renderer, or an unknown one without focus, gives the coarse header
          '  eq(shoalTicks(view), true, "gpu, focused: full");\n'
          '  WIN.active = false; eq(shoalTicks(view), true, "gpu without focus: balanced, still ticks");\n'
          '  view.shoalRenderer = null; eq(shoalTicks(view), false, "unknown renderer without focus: low");\n'
          '  WIN.active = true; eq(shoalTicks(view), true, "unknown renderer, focused: balanced");\n'
          '  view.shoalRenderer = "cpu"; eq(shoalTicks(view), false, "a software renderer: low");\n'
          '  notes = 0; clock += 1000; every.fn(tcx); eq(notes, 1, "one redraw to say it stopped counting");\n'
          '  head = shoalHead(th, clock, view);\n'
          '  if (!asof(head).tip.includes("moves only when this list redraws")) { console.error(asof(head).tip); process.exit(1); }\n'
          '  for (let i = 0; i < 20; i++) { clock += 1000; every.fn(tcx); }\n'
          '  eq(notes, 1, "coarse: no redraws of its own, the seconds wait for the list");\n'
          '  view.shoalRenderer = "gpu"; clock += 1000; every.fn(tcx); eq(notes, 2, "back at full: it counts again"); shoalHead(th, clock, view);\n'
          # cleanup: the copy's close cancels the timer
          '  shoalStop(view); eq([cancelled, view.shoalTimer], [1, null], "close cancels the tick");\n'
          '  shoalStop(view); eq(cancelled, 1, "twice is harmless");\n'
          # no probe off Linux, or with a renderer already known
          '  spawned = []; shoalTick({ shoalRenderer: "gpu" }, tcx); WIN.platform = "macos"; shoalTick({}, tcx);\n'
          '  eq(spawned.length, 0, "the probe runs once, on Linux");\n'
          '  Date.now = realNow;\n'
          '})().catch((e) => { console.error(e); process.exit(1); });\n')
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
        fh.write(js)
    r = subprocess.run(["node", fh.name], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
print("agents list badge, time and status age ok")
PY2
# an attach marks the terminal, and a roles tab with a marked card is not rebuilt, though the core names the card as foreground
HC_TERMINAL_ID=t9 python3 - "$SHOALD" <<'PY2' || fail "attached label"
import sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app, ui_view
marks = []
app = types.SimpleNamespace(ATTACH_LABEL=ui_app.ATTACH_LABEL, report_text=lambda r, tag: "", hc_label=lambda t, labels: marks.append((t, labels)))
ui_view.card = lambda *a, **k: ""
with ui_view._report_during("s", "r", app):
    assert marks == [("t9", {"shoal.attached": "1"})], marks
assert marks[-1] == ("t9", {"shoal.attached": ""}), marks
def boom(*a):
    raise RuntimeError("no hc")
with ui_view._report_during("s", "r", types.SimpleNamespace(ATTACH_LABEL="x", report_text=lambda r, tag: "", hc_label=boom)):
    pass  # a failed label breaks nothing
card_fg = {"foreground": {"name": "python", "argv": ["python", "/x/cli.py", "view", "s", "r", "--stub"]}}
assert ui_app.foreground_kind(card_fg) == "card"
ui_app.hc_get = lambda t: {"labels": {ui_app.PANE_LABEL: "s/r", ui_app.ATTACH_LABEL: "1"}, **card_fg}
closed = []
ui_app.app_do = lambda verb, args=None: closed.append(verb) or {}
ui_app.app_ls = lambda: {"spaces": []}
said = []
rec = ui_app.Reconciler(None)
rec.say = said.append
space = {"name": "s", "tabs": [{"name": "roles", "panes": [{"label": "s/other", "argv": ["x"]}]}]}
got = {"id": "x", "tabs": [{"name": "roles", "terminals": [{"terminal": "t9", "pane": "p9"}]}]}
assert ui_app.Reconciler._relayout(rec, space, got, {}) is True
assert closed == ["tab.new"] and "in use" in said[0], (closed, said)  # the attached card's tab stays; the other role's card is added
PY2
# a blocked session's own words come from its job; nothing there reads as nothing
SAYS="$(mktemp -d)"
CLAUDE_CONFIG_DIR="$SAYS" python3 - "$SHOALD" "$SAYS" <<'PY2' || fail "says"
import json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_status
os.makedirs(sys.argv[2] + "/jobs/abcd1234")
json.dump({"state": "blocked", "needs": "reply yes to apply it"}, open(sys.argv[2] + "/jobs/abcd1234/state.json", "w"))
assert ui_status.claude_says({"id": "abcd1234"}, "ignored") == "reply yes to apply it"
assert ui_status.claude_says({}, "abcd1234-0000") == "reply yes to apply it"
assert ui_status.claude_says({}, "ffff0000") == ""
PY2
rm -rf "$SAYS"
# the bar's Home button: refuses plainly with no app, and shows the home tab of SHOAL-home with one
python3 - "$SHOALD" <<'PY2' || fail "app-home"
import contextlib, io, sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
a = types.SimpleNamespace(dry_run=True)
ui_app.app_running = lambda: False
out = io.StringIO()
with contextlib.redirect_stdout(out):
    assert ui_app.cmd_app_home(a) == 1
assert "not running" in out.getvalue(), out.getvalue()
ui_app.app_running = lambda: True
seen = []
ui_app.home_space = lambda dry_run=False, select="home": seen.append((dry_run, select)) or ["SHOAL-home: home"]
with contextlib.redirect_stdout(io.StringIO()):
    assert ui_app.cmd_app_home(a) == 0
assert seen == [(True, "home")], seen
PY2
# a current home space is selected with no plan of any machine; a missing or older tab goes the long way
python3 - "$SHOALD" <<'PY2' || fail "app-home fast path"
import importlib, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
space = {"id": "s1", "name": ui_app.HOME_SPACE, "tabs": [{"id": "t1", "name": "home"}, {"id": "t2", "name": "lattice"},
                                                       {"id": "t3", "name": "usage"}, {"id": "t4", "name": "board"}]}
ui_app.app_ls = lambda: {"spaces": [space]}
did = []
ui_app.app_do = lambda verb, args=None: did.append((verb, (args or {}).get("id")))
class Asked(Exception):
    pass
def asked():
    raise Asked()
ui_app.global_lattice_props = asked
current = {f"local/{ui_app.HOME_SPACE}/{n}": ui_app.TABS_V for n in ("home", "lattice", "board", "usage")}
ui_app.load_opened = lambda: {"_built": current}
assert ui_app.home_space() == [f"{ui_app.HOME_SPACE}: home"]
assert did == [("space.select", "s1"), ("tab.select", "t1")], did
did.clear()
assert ui_app.home_space(select="usage") == [f"{ui_app.HOME_SPACE}: usage"] and did[-1] == ("tab.select", "t3"), did
did.clear()
# the starting terminal left over: not current, and closed once Home stands in for it
space["tabs"].append({"id": "t0", "name": ui_app.LAUNCH_TAB})
assert not ui_app._home_current(space)
rec = ui_app.Reconciler(None)
ui_app._close_launch(rec, dry_run=False)
assert did == [("tab.close", "t0")] and "close its launch tab" in rec.out[-1], (did, rec.out)
space["tabs"].pop()
did.clear()
ui_app.home_space(dry_run=True)
assert not did, did
for opened in ({"_built": {**current, f"local/{ui_app.HOME_SPACE}/lattice": ui_app.TABS_V - 1}}, {}):
    ui_app.load_opened = lambda: opened
    try:
        ui_app.home_space()
    except Asked:
        continue
    raise AssertionError(f"went straight there with {opened}")
ui_app.load_opened = lambda: {"_built": current}
space["tabs"] = space["tabs"][:1]
try:
    ui_app.home_space()
except Asked:
    pass
else:
    raise AssertionError("went straight there with a tab missing")
PY2
# an outside writer says whether this host has a saved session for it, which decides whether the lattice offers Remove
python3 - "$SHOALD" "$GR" <<'PY2' || fail "external saved"
import json, os, sys, tempfile
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_graph, ui_herdr, ui_status
d = ui_graph.GraphBuilder(root=sys.argv[2]).build()
ext = [n for n in d["nodes"] if n["kind"] == "external"]
assert ext and not any(n["saved"] or n.get("standalone") for n in ext), ext
name = ext[0]["label"]
p = os.path.join(tempfile.mkdtemp(), "ui-standalone.json")
json.dump({"sessions": [{"label": name, "session": "s1-aaaaaaaaaaaaaaaa", "harness": "muse"},
                        {"label": "quiet-seat", "session": "s2", "harness": "claude"},
                        {"label": "elsewhere", "session": "s3", "host": "other"},
                        {"label": "dismissed-seat", "session": "s4", "harness": "claude", "dismissed": True}]}, open(p, "w"))
import standalone  # the registry's path lives in core; ui_herdr re-exports it
standalone.standalone_path = lambda: p
d = ui_graph.GraphBuilder(root=sys.argv[2]).build()
got = {n["label"]: n for n in d["nodes"] if n["kind"] == "external"}
# saved here shows whether or not it ever wrote to a ledger; saved on another host does not, and a plain writer stays unsaved
assert got[name]["saved"] and got[name]["standalone"] == {"harness": "muse", "id": "s1-aaaaaaaaa", "state": "unread", "dismissed": False}, got[name]
assert got["quiet-seat"]["saved"] and got["quiet-seat"]["standalone"]["state"] in ("stopped", "unread"), got["quiet-seat"]
assert "elsewhere" not in got and sum(bool(n["saved"]) for n in got.values()) == 3, got
assert got["dismissed-seat"]["standalone"]["dismissed"] is True and got["quiet-seat"]["standalone"]["dismissed"] is False, got
rows = [{"id": "aaaa1111", "sessionId": "aaaa1111-x", "state": "working", "status": "busy", "pid": 1},
        {"id": "bbbb2222", "sessionId": "bbbb2222-x", "state": "working", "status": "idle", "pid": 2},
        {"id": "cccc3333", "sessionId": "cccc3333-x", "state": "blocked", "status": "idle", "pid": 3},
        {"id": "dddd4444", "sessionId": "dddd4444-x", "state": "stopped"},
        {"id": "eeee5555", "sessionId": "eeee5555-x", "state": "done", "pid": 5},   # live by its pid, as Remove reads it
        {"id": "ffff6666", "sessionId": "ffff6666-x", "state": "blocked"},          # blocked with nothing running
        {"id": "aaaa7777", "sessionId": "shared-x", "state": "stopped"},            # the stopped copy of a conversation
        {"id": "bbbb8888", "sessionId": "shared-x", "state": "working", "pid": 8}]  # and its live one
state = lambda s, r=rows: ui_graph.standalone_doc({"session": s, "harness": "claude"}, r)["state"]
assert [state(s) for s in ("aaaa1111-x", "bbbb2222-x", "cccc3333-x", "dddd4444-x", "gone", "eeee5555-x", "ffff6666-x", "shared-x")] \
    == ["busy", "alive", "blocked", "stopped", "stopped", "alive", "stopped", "alive"]
assert state("aaaa1111-x", []) == "unread"  # a failed listing is not every seat stopped
PY2
# a shoal's boards: a link from the spec, and counts from this host's last digest; the four add up to the board
BD="$(mktemp -d)"
SHOAL_DATA_ROOT="$BD" python3 - "$SHOALD" <<'PY2' || fail "board summary"
import json, os, sys, types
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_graph
from digest import digest_path
spec = types.SimpleNamespace(sources=[{"kind": "github-project", "owner": "acme", "number": 7}, {"kind": "other"}])
rows = [{"active": "proj#1:fix", "next": [{"item": "proj#2:fix"}, {"item": "proj#9:fix"}]},
        {"active": "proj#8:fix", "next": [{"item": "proj#1:fix"}]}]
assert ui_graph.board_doc(types.SimpleNamespace(sources=[]), rows, None, 0) is None
link = ui_graph.board_doc(spec, rows, None, 0)
assert link == {"items": [{"id": "acme/7", "title": "", "url": "https://github.com/users/acme/projects/7"}]}, link
src = "github-project:acme/7"
doc = {"generated_utc": "2026-01-01T00:00:00Z", "unused": "x" * 100,
       "boards": [{"source": src, "title": "Priorities", "url": "https://github.com/orgs/acme/projects/7", "done": 5}],
       "items": {f"proj#{n}": {"source": src, "bodyText": "long"} for n in (1, 2, 3, 4)}}
doc["items"]["proj#2"]["title"] = "Make it fast"
b = ui_graph.GraphBuilder()
os.makedirs(os.path.dirname(digest_path("sid1")))
json.dump(doc, open(digest_path("sid1"), "w"))
got = b._digest("sid1")
assert "unused" not in got and got["items"]["proj#1"] == {"source": src}, got
assert got["items"]["proj#2"] == {"source": src, "title": "Make it fast"} and ui_graph.item_titles(got) == {"proj#2": "Make it fast"}, got
assert b._digest("nosuch") is None
t = ui_graph._epoch(doc["generated_utc"])
d = ui_graph.board_doc(spec, rows, got, t + 600)
e = d["items"][0]
assert e["title"] == "Priorities" and e["url"].startswith("https://github.com/orgs/"), e  # the page GitHub reported
# 1 is active and queued: in flight only. 8 and 9 are queued work off the board.
assert e["counts"] == {"done": 5, "open": 2, "in_flight": 1, "assigned": 1}, e
assert d["off_board"] == {"in_flight": 1, "assigned": 1} and d["age_s"] == 600 and d["stale"] is False, d
assert ui_graph.board_doc(spec, rows, got, t + 7200)["stale"] is True
# a digest from before boards were recorded: the link, no counts
assert "counts" not in ui_graph.board_doc(spec, rows, {"generated_utc": doc["generated_utc"], "items": doc["items"]}, t)["items"][0]
PY2
rm -rf "$BD"
check "needs you: tune" $H ui graph --ledger-root "$GR"
check "top edges" $H ui graph --ledger-root "$GR"
# only the test's own appends changed the clone: no file was added, committed or rewritten by a graph run
[ "$(cd "$GL" && git status --porcelain)" = " M shoals/$GA/ledger/core.jsonl" ] || fail "graph run changed the ledger clone"
# a ledger error is an error line and not a traceback, on withdraw as on the rest
for V in "withdraw --item x#1" "dismiss --role tune"; do
  OUT=$(env $H $V --shoal nosuch-shoal --ledger-dir "$S/no-such-ledger" --no-sync 2>&1); RC=$?
  [ "$RC" != 0 ] && ! grep -q Traceback <<<"$OUT" || fail "$V on no ledger, rc $RC :: $OUT"
done
# dismiss: display only, comes back on anything new, and a failure's dismissal lapses
SP="$GR/shoals/$GA/shoal.json"
DE="SHOAL_UI_LEDGER_ROOTS=$GR"
OUT=$(env $DE $H dismiss --shoal $GA --spec "$SP" --ledger-dir "$GL" --no-sync --role tune --dry-run) || fail "dismiss dry run :: $OUT"
grep -q "would clear needs-you" <<<"$OUT" || fail "dismiss dry run said :: $OUT"
OUT=$(env $DE $H dismiss --shoal $GA --spec "$SP" --ledger-dir "$GL" --no-sync --role tune --undo 2>&1); [ $? = 1 ] || fail "undo with nothing to undo :: $OUT"
OUT=$(env $DE $H dismiss --shoal $GA --spec "$SP" --ledger-dir "$GL" --no-sync --role tune) || fail "dismiss :: $OUT"
grep -q "within a minute" <<<"$OUT" || fail "dismiss said :: $OUT"
python3 - "$SHOALD" "$GR" "$GL" "$GA" <<'PY2' || fail "dismiss in the feed"
import json, os, subprocess, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_graph, ui_status
root, GL, GA = sys.argv[2:5]
node = lambda: next(n for n in ui_graph.GraphBuilder(root=root).build()["nodes"] if n["id"] == f"{GA}:tune")
n = node()
assert n["state"]["dismissed"] is True and n["state"]["needs_you"] is False, n["state"]
hub = next(x for x in ui_graph.GraphBuilder(root=root).build()["nodes"] if x["id"] == "user")
assert hub["work"]["asks_open"] == 2, hub["work"]   # the analysis role's two remain; the dismissed one is out
assert n["work"]["asks"], "the ask itself is still there"
# something new: a further ask raises it again
p = os.path.join(GL, "shoals", GA, "ledger", "tune.jsonl")
last = [json.loads(l) for l in open(p) if json.loads(l).get("type") == "queue"][-1]
with open(p, "a") as fh:
    fh.write(json.dumps({**last, "id": "aaaa000001", "version": last.get("version", 1) + 1, "ts": "2099-01-01T00:00:00Z",
                         "asks": list(last.get("asks") or []) + ["and this?"]}) + "\n")
n = node()
assert n["state"]["dismissed"] is False and n["state"]["needs_you"] is True, n["state"]
# the pure rules
fp = ui_status.needs_fingerprint(["waiting-on-you"], ["a"], "", "t")
assert fp != ui_status.needs_fingerprint(["waiting-on-you"], ["b"], "", "t") and fp != ui_status.needs_fingerprint(["waiting-on-you"], ["a"], "x", "t")
assert fp != ui_status.needs_fingerprint(["waiting-on-you"], ["a"], "", "t2") and fp != ui_status.needs_fingerprint(["dead-worker"], ["a"], "", "t")
assert fp == ui_status.needs_fingerprint(["waiting-on-you", "context-large"], ["a"], "", "t"), "a reason that needs nobody is not news"
assert fp != ui_status.needs_fingerprint(["waiting-on-you"], ["a"], "", "t", "toolu_2"), "a new question in the session is news"
long = "x" * 160
assert ui_status.needs_fingerprint([], [long + "a"], "", "") != ui_status.needs_fingerprint([], [long + "b"], "", ""), "past what a row shows"
# the newest open question in a transcript; a late answer does not reopen one
import health, tempfile
os.environ.pop("SHOAL_FAKE_SESSIONS", None)
tp = os.path.join(tempfile.mkdtemp(), "t.jsonl")
ask = lambda i: json.dumps({"message": {"content": [{"type": "tool_use", "name": "AskUserQuestion", "id": i}]}})
ans = lambda i: json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": i}]}})
health.claude_transcript = lambda s: tp
for lines, want, is_open in (([ask("q1")], "q1", True), ([ask("q1"), ask("q2")], "q2", True), ([ask("q1"), ans("q1")], "", False),
                             ([ask("q1"), ans("q1"), ask("q2")], "q2", True), ([], "", False)):
    open(tp, "w").write("\n".join(lines) + "\n")
    assert health.claude_open_prompt("s") == want and health.claude_prompt_open({}, "s") is is_open, (lines, want)
assert health.claude_prompt_open({"waitingFor": "input needed"}, "s") is True
ack = {"event": "needs-dismissed", "fp": fp}
assert ui_status.dismissed_now(ack, fp, ["waiting-on-you"], 10 ** 7) is True, "an ask's dismissal does not lapse"
assert ui_status.dismissed_now(ack, fp, ["dead-worker"], 3600) is True
assert ui_status.dismissed_now(ack, fp, ["dead-worker"], 86400) is False and ui_status.dismissed_now(ack, fp, ["watcher-dead"], 86400) is False
assert ui_status.dismissed_now({"event": "needs-restored", "fp": fp}, fp, ["waiting-on-you"], 1) is False
assert ui_status.dismissed_now(ack, "other", ["waiting-on-you"], 1) is False and ui_status.dismissed_now(None, fp, ["waiting-on-you"], 1) is False
import ui_herdr
row = {"needs_you": False, "dismissed": True, "can_progress": {"reasons": ["watcher-dead"]}, "status": "idle", "wait": None, "sub": None, "session": "dead", "active": None}
assert ui_herdr.herdr_state(row) == "idle", "a dismissed dead watcher does not read blocked"
PY2
rm -rf "/tmp/$GA" "/tmp/$GB"
echo "graph feed ok"

echo "== 11 standalone card after a Claude /bg: a new background job with a new id, followed only on evidence"
python3 - "$SHOALD" "$S" <<'PY2' || fail "bg successor"
import datetime as dt, glob, json, os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
S = sys.argv[2]
os.environ["XDG_CONFIG_HOME"] = os.path.join(S, "xdg-bg")      # a scratch registry, never the operator's
cc = os.path.join(S, "cc-bg"); os.environ["CLAUDE_CONFIG_DIR"] = cc  # scratch jobs/ and projects/
JOBS = os.path.join(cc, "jobs")
import ui_herdr, ui_view
ORIG = "11111111-1111-4111-8111-111111111111"
CWD = "/work/seat"
SEEN = "2026-11-01T00:00:00Z"
T = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc).timestamp()
def job(jid, lineage=True):
    os.makedirs(os.path.join(JOBS, jid), exist_ok=True)
    json.dump({"sessionId": jid + "-2222-4222-8222-222222222222", "resumeSessionId": jid + "-2222-4222-8222-222222222222",
               "interactiveLineage": lineage, "name": "seat", "nameSource": "user", "template": "bg", "cwd": CWD},
              open(os.path.join(JOBS, jid, "state.json"), "w"))
def bg(jid, name="seat", cwd=CWD, after=60, state="idle"):
    return {"id": jid, "sessionId": jid + "-2222-4222-8222-222222222222", "kind": "background", "name": name, "cwd": cwd,
            "startedAt": int((T + after) * 1000), "state": state, "status": "idle", "pid": 4100}
ITV = {"kind": "interactive", "sessionId": ORIG, "pid": os.getpid(), "name": "seat"}
for j in ("aaaa0001", "bbbb0001", "cccc0001", "dddd0001", "eeee0001", "44444444"):
    job(j)
job("ffff0001", lineage=False)
def setrows(rows):
    os.environ["SHOAL_FAKE_SESSIONS"] = json.dumps({"claude": rows, "opencode": {}})
def reset():
    ui_herdr.save_standalone([{"harness": "claude", "session": ORIG, "label": "seat", "cwd": CWD, "seen_utc": SEEN},
                              {"harness": "claude", "session": "44444444-2222-4222-8222-222222222222", "job": "44444444",
                               "label": "other"}])
def saved():
    return next(e for e in ui_herdr.load_standalone(raw=True) if e["label"] == "seat")
def backups():
    return glob.glob(ui_herdr.standalone_path() + ".bak-bgfollow-*")
tick = lambda pick=0: ui_view.standalone_tick("claude", ORIG, "seat", "", pick)

# 0 successors, the original not listed: refused, with the exit-first background resume and the /bg note
reset(); setrows([])
d = tick()
assert d["action"] == "refuse" and not d["successors"], d
m = d["message"]
assert "not listed" in m and "exit any terminal" in m and f"--bg --resume {ORIG} --name seat" in m and "/bg" in m, m
assert ui_view.verify_listed("claude", ORIG) == m
# 0 successors, the original live interactively: where it runs, exit first, then resume; its seen time is refreshed
setrows([ITV])
d = tick()
assert d["action"] == "refuse" and d["row"]["kind"] == "interactive", d
m = d["message"]
assert f"running interactively in pid {os.getpid()}" in m and "exit that interactive window first" in m, m
assert f"--bg --resume {ORIG} --name seat" in m and "forks a new session id" in m, m
assert saved()["seen_utc"] > SEEN and saved()["session"] == ORIG, saved()
assert "exit that interactive window first" in ui_view.interactive_where(ITV)

# exactly 1 successor, the original gone: followed, by atomic replace, with one backup
reset(); setrows([bg("aaaa0001")])
d = tick()
assert d["action"] == "followed" and d["message"] == "followed /bg successor aaaa0001 (was 11111111)", d
e = saved()
assert (e["session"], e["job"], e["bg_followed_from"]) == ("aaaa0001-2222-4222-8222-222222222222", "aaaa0001", ORIG), e
assert len(backups()) == 1 and not os.path.exists(ui_herdr.standalone_path() + ".tmp"), backups()
assert ORIG in open(backups()[0]).read(), "the backup holds the registry from before the follow"
assert ui_view.registry_follow("claude", ORIG, "seat", "") == ("claude", "aaaa0001-2222-4222-8222-222222222222", "aaaa0001")
assert ui_view.standalone_tick("claude", e["session"], "seat", "aaaa0001")["action"] == "attach"
# a second follow writes no second backup
reset(); d = tick()
assert d["action"] == "followed" and len(backups()) == 1, backups()
# a successor that has answered its first prompt reads `done` (idle, with a pid): live, and followed
reset(); setrows([bg("aaaa0001", state="done")])
d = tick()
assert d["action"] == "followed" and saved()["job"] == "aaaa0001" and not d.get("stopped"), (d, saved())

# 1 successor while the original still runs interactively: two live copies, a warning, nothing rewritten
reset(); setrows([ITV, bg("aaaa0001")])
d = tick()
assert d["action"] == "two-live" and saved()["session"] == ORIG and saved()["seen_utc"] == SEEN, (d, saved())
m = d["message"]
assert "two live copies" in m and f"pid {os.getpid()}" in m and "aaaa0001" in m and "2026-11-01T00:01:00Z" in m, m
assert "--bg --resume" not in m, m
assert "two live copies" in ui_view.verify_listed("claude", ORIG)

# 2 successors (a second /bg named "seat (2)"): listed, nothing guessed; a digit picks one
reset(); setrows([bg("aaaa0001"), bg("bbbb0001", name="seat (2)", after=120)])
d = tick()
assert d["action"] == "pick" and [c["id"] for c in d["successors"]] == ["aaaa0001", "bbbb0001"], d
assert "[1] aaaa0001" in d["message"] and "[2] bbbb0001" in d["message"] and saved()["session"] == ORIG, d
assert tick(pick=7)["action"] == "pick" and saved()["session"] == ORIG, "an out-of-range digit follows nothing"
d = tick(pick=2)
assert d["action"] == "followed" and saved()["job"] == "bbbb0001", (d, saved())

# excluded: another cwd, one another entry already holds, one started before seen_utc, no interactive lineage,
# and a stopped copy (named only, never followed)
reset(); setrows([bg("cccc0001", cwd="/work/elsewhere"), bg("44444444"), bg("dddd0001", after=-3600),
                  bg("ffff0001"), bg("eeee0001", state="stopped"), dict(bg("bbbb0001", name="seats"))])
d = tick()
assert d["action"] == "refuse" and not d["successors"] and [c["id"] for c in d["stopped"]] == ["eeee0001"], d
assert "Stopped copies: eeee0001 (`claude attach <id>` resumes one)" in d["message"], d["message"]
assert saved()["session"] == ORIG and len(backups()) == 1, saved()
# an unreadable state.json is accepted, and noted
e = saved(); ents = ui_herdr.load_standalone(raw=True)
c = ui_view.bg_successors([bg("abab0001")], e, ents, JOBS, (T, "seen_utc"))
assert [x["id"] for x in c] == ["abab0001"] and "unreadable" in c[0]["note"], c

# an entry with no seen_utc: a successor must start after the saved time, else the original transcript's first line
e = {"harness": "claude", "session": ORIG, "label": "seat", "cwd": CWD}
os.makedirs(os.path.join(cc, "projects", "p"), exist_ok=True)
open(os.path.join(cc, "projects", "p", ORIG + ".jsonl"), "w").write(json.dumps({"type": "user", "timestamp": SEEN}) + "\n")
assert ui_view.bg_since(e) == (T, "transcript"), ui_view.bg_since(e)
assert ui_view.bg_since(dict(e, saved_utc="2026-11-01T00:00:30Z")) == (T + 30, "saved_utc")
rows = [bg("dddd0001", after=-10), bg("aaaa0001", after=10)]
assert [x["id"] for x in ui_view.bg_successors(rows, e, [e], JOBS, ui_view.bg_since(e))] == ["aaaa0001"]
print("bg successor ok")
PY2

echo "== 12 Herdr app adapter: plan, reconcile over a fake herdr-app and hc, card status reports, the host list"
# one stub plays both herdr-app and hc (by its name), keeping the app's spaces in a JSON file and logging every call
cat > "$S/app-stub" <<'STUB'
#!/usr/bin/env python3
import json, os, sys
st_path = os.environ["STUB_APP_STATE"]
def load():
    try:
        return json.load(open(st_path))
    except (OSError, ValueError):
        return {"spaces": [], "terms": {}, "n": 0, "machines": []}
st = load()
me, args = os.path.basename(sys.argv[0]), sys.argv[1:]
open(os.environ["STUB_APP_LOG"], "a").write(json.dumps([me] + args) + "\n")
def save():
    json.dump(st, open(st_path, "w"))
def term(argv, space, tab):
    st["n"] += 1
    t = f"t{st['n']}"
    st["terms"][t] = {"labels": {}, "argv": argv}
    tab["terminals"].append({"terminal": t, "pane": "p" + t})
    return t
def find_tab(pane):
    for s in st["spaces"]:
        for tb in s["tabs"]:
            if any(x["pane"] == pane for x in tb["terminals"]):
                return s, tb
    return None, None
if args[:1] == ["--version"]:
    print(("herdr-app " if me == "herdr-app" else "hc ") + os.environ.get("STUB_APP_VERSION", "0.1.12" if me == "herdr-app" else "0.1.17"))
elif me == "herdr-app" and args[:1] == ["status"]:
    sys.exit(0 if os.environ.get("STUB_APP_UP", "1") == "1" else 1)
elif me == "herdr-app" and args[:1] == ["ls"]:
    print(json.dumps({"spaces": [{"id": s["id"], "name": s["name"], "machine": s["machine"],
                                  "tabs": [{"id": t["id"], "name": t["name"], "terminals": t["terminals"]} for t in s["tabs"]]}
                                 for s in st["spaces"]]}))
elif me == "herdr-app" and args[:1] == ["do"]:
    cmd, a = args[1], json.loads(args[2] if len(args) > 2 else "{}")
    out = {}
    if cmd == "space.new" and a.get("machine") and st.get("connecting", 0) < int(os.environ.get("STUB_CONNECTING", "0")):
        st["connecting"] = st.get("connecting", 0) + 1; save()  # a machine added a moment ago is still connecting
        print(json.dumps({"error": f"{a['machine']} is connecting"})); sys.exit(1)
    if cmd == "space.new":
        s = {"id": f"sp{len(st['spaces'])}", "name": a.get("name"), "machine": a.get("machine") or None, "tabs": []}
        tb = {"id": f"tb{s['id']}-0", "name": a.get("tab") or "1", "terminals": []}
        s["tabs"].append(tb); st["spaces"].append(s)
        out = {"space": s["id"], "tab": tb["id"], "terminal": term(a.get("argv"), s, tb)}
    elif cmd == "tab.new":
        s = next(x for x in st["spaces"] if x["id"] == a["space"])
        tb = {"id": f"tb{s['id']}-{len(s['tabs'])}", "name": a.get("name"), "terminals": [], "mod": a.get("mod")}
        s["tabs"].append(tb)
        out = {"space": s["id"], "tab": tb["id"]}
        if not a.get("mod"):
            out["terminal"] = term(a.get("argv"), s, tb)
    elif cmd == "pane.split":
        s, tb = find_tab(a["pane"])
        t = term(a.get("argv"), s, tb)
        out = {"pane": "p" + t, "terminal": t}
    elif cmd == "tab.close":
        for x in st["spaces"]:
            x["tabs"] = [tb for tb in x["tabs"] if tb["id"] != a["id"]]
    elif cmd == "pane.close":
        s, tb = find_tab(a["pane"])
        tb["terminals"] = [x for x in tb["terminals"] if x["pane"] != a["pane"]]
    save(); print(json.dumps(out))
elif me == "hc" and args[:1] == ["get"]:
    t = st["terms"].get(args[1]) or {}
    fg = os.environ.get("STUB_FG_" + args[1])
    argv = fg.split() if fg else ["/usr/bin/python3", "/x/shoal/cli.py", "view"]
    doc = {"address": args[1], "labels": t.get("labels", {}), "foreground": {"name": os.path.basename(argv[0]), "argv": argv}}
    # the terminal's own program (herdr-core puts a shell there for a lost one) and its creation time, when a test sets them
    if os.environ.get("STUB_TARGV_" + args[1]):
        doc["argv"] = os.environ["STUB_TARGV_" + args[1]].split()
    if os.environ.get("STUB_CREATED_" + args[1]):
        doc["created_ms"] = int(os.environ["STUB_CREATED_" + args[1]])
    print(json.dumps(doc))
elif me == "hc" and args[:1] == ["ls"]:
    k, v = args[args.index("--label") + 1].split("=", 1)
    live = {x["terminal"] for s in st["spaces"] for tb in s["tabs"] for x in tb["terminals"]}
    print(json.dumps({"terminals": [{"address": t, "agent": "shoal-ui"} for t, d in st["terms"].items()
                                    if t in live and d.get("labels", {}).get(k) == v]}))
elif me == "hc" and args[:1] == ["label"]:
    for kv in args[2:]:
        if "=" in kv:
            k, v = kv.split("=", 1); st["terms"].setdefault(args[1], {"labels": {}})["labels"][k] = v
    save(); print("{}")
elif me == "hc" and args[:2] == ["machine", "ls"]:
    print(json.dumps({"machines": [{"name": m} for m in st["machines"]]}))
elif me == "hc" and args[:2] == ["machine", "add"]:
    st["machines"].append(args[args.index("--name") + 1]); save(); print("{}")
else:
    print(json.dumps({"error": "stub: unknown " + " ".join(args)})); sys.exit(1)
STUB
chmod +x "$S/app-stub"; mkdir -p "$S/appbin"; ln -sf "$S/app-stub" "$S/appbin/herdr-app"; ln -sf "$S/app-stub" "$S/appbin/hc"
mkdir -p "$S/apphome/mods/lattice-view"
AENV="SHOAL_HERDR_APP_BIN=$S/appbin/herdr-app SHOAL_HC_BIN=$S/appbin/hc HERDR_APP_HOME=$S/apphome STUB_APP_STATE=$S/app.json STUB_APP_LOG=$S/app.log XDG_STATE_HOME=$S/state-app"
# the plan: a space per shoal (overview, roles; the top bar's Lattice replaced its lattice tab) and the cards' argv; read-only
OUT=$(env $AENV $H ui app-plan --json --no-standalone --ledger-root "$ROOT") || fail "app-plan :: $OUT"
python3 - "$OUT" "$SID" <<'PY3' || fail "app plan shape"
import json, sys
d = json.loads(sys.argv[1]); sid = sys.argv[2]
assert d["kind"] == "shoal-app-plan" and d["v"] == 1, d
s = next(x for x in d["spaces"] if x.get("shoal") == sid)
assert s["name"] == sid and [t["name"] for t in s["tabs"]] == ["overview", "roles"], s
cards = [p for p in s["tabs"][1]["panes"]]
assert any(p["label"] == f"{sid}/cl" and p["argv"][-4:] == ["view", sid, "cl", "--stub"] for p in cards), cards
print("app plan ok")
PY3
# no app running: app-open says so and changes nothing
OUT=$(env $AENV STUB_APP_UP=0 $H ui app-open --no-standalone --ledger-root "$ROOT" 2>&1); RC=$?
[ "$RC" = 1 ] && grep -q "not running here" <<<"$OUT" || fail "app-open without an app: rc $RC :: $OUT"
# a dry run lists what it would add; nothing structural is called
: > "$S/app.log"
OUT=$(env $AENV $H ui app-open --dry-run --no-standalone --ledger-root "$ROOT") || fail "app-open dry-run :: $OUT"
grep -q "\[dry-run\] space $SID" <<<"$OUT" && ! grep -q "\[dry-run\] tab lattice" <<<"$OUT" || fail "dry-run plan :: $OUT"
! grep -q '"do"' "$S/app.log" || fail "a dry run called herdr-app do :: $(cat "$S/app.log")"
# a real open: the space, its tabs, a split per further pane, every terminal labelled; then focus
OUT=$(env $AENV $H ui app-open --no-standalone --ledger-root "$ROOT") || fail "app-open :: $OUT"
python3 - "$S/app.json" "$S/app.log" "$SID" <<'PY4' || fail "app-open reconcile"
import json, sys
st = json.load(open(sys.argv[1])); log = [json.loads(l) for l in open(sys.argv[2])]; sid = sys.argv[3]
s = next(x for x in st["spaces"] if x["name"] == sid)
assert [t["name"] for t in s["tabs"]] == ["overview", "roles"], s["tabs"]
assert len(s["tabs"][0]["terminals"]) == 1, s["tabs"]
labels = sorted(t["labels"].get("shoal.pane", "") for t in st["terms"].values())
assert f"{sid}/overview" in labels and f"{sid}/ledger" not in labels and f"{sid}/cl" in labels, labels
cmds = [l[2] for l in log if l[:2] == ["herdr-app", "do"]]
assert cmds.count("space.new") == 1 and "space.select" in cmds and "tab.select" in cmds, cmds
assert not any(c in ("pane.close", "space.close", "tab.close", "terminal.kill") for c in cmds), cmds
print("app open ok")
PY4
# the roles tabs closed by hand: `ui status`, `shoal status` and the overview say which live roles have no card, and how
# to open them; with the tabs open they say nothing
OUT=$(env $AENV $H ui status --shoal "$SID" --ledger-root "$ROOT" --no-opencode-probe --width 200)
! grep -q "no card in the Herdr app" <<<"$OUT" || fail "every role has its card :: $OUT"
cp "$S/app.json" "$S/app-keep.json"
python3 -c 'import json,sys;p=sys.argv[1];st=json.load(open(p));[x.update(tabs=[t for t in x["tabs"] if t["name"]!="roles"]) for x in st["spaces"] if x["name"]==sys.argv[2]];json.dump(st,open(p,"w"))' "$S/app.json" "$SID"
OUT=$(env $AENV $H ui status --shoal "$SID" --ledger-root "$ROOT" --no-opencode-probe --width 200)
grep -q "live roles\? ha.* no card in the Herdr app (.*cl.*): shoal ui app-open --shoal $SID" <<<"$OUT" || fail "ui status hides a role with no card :: $OUT"
OUT=$(env $AENV $H status --spec "$ROOT/shoals/$SID/shoal.json" 2>&1)
grep -q "no card in the Herdr app (.*cl.*): shoal ui app-open --shoal $SID" <<<"$OUT" || fail "status hides a role with no card :: $OUT"
mv "$S/app-keep.json" "$S/app.json"
python3 "$TESTD/test_hidden_roles.py" >"$S/hidden-roles.out" 2>&1 || fail "live roles without a card (tests/test_hidden_roles.py): $(tail -c 1200 "$S/hidden-roles.out")"
echo "live roles without a card are said ok"
# a lattice tab shoal made in a shoal's space before the top bar's Lattice: closed once; one shoal did not make, left
for made in 1 0; do
python3 - "$S/app.json" "$S/state-app/shoal/app-open.json" "$SID" "$made" <<'PY4b' || fail "old lattice tab setup"
import json, sys
st = json.load(open(sys.argv[1])); sid = sys.argv[3]
s = next(x for x in st["spaces"] if x["name"] == sid)
s["tabs"] = [t for t in s["tabs"] if t["name"] != "lattice"] + [{"id": "tb-old-lattice", "name": "lattice", "terminals": [], "mod": "lattice-view"}]
json.dump(st, open(sys.argv[1], "w"))
o = json.load(open(sys.argv[2]))
built = o["opened"].setdefault("_built", {})
for k in [k for k in built if k.endswith(f"/{sid}/lattice")]:
    del built[k]
if sys.argv[4] == "1":
    built[f"local/{sid}/lattice"] = 1
json.dump(o, open(sys.argv[2], "w"))
PY4b
: > "$S/app.log"
OUT=$(env $AENV $H ui app-open --no-standalone --no-focus --ledger-root "$ROOT") || fail "app-open over an old lattice tab :: $OUT"
python3 - "$S/app.json" "$S/app.log" "$S/state-app/shoal/app-open.json" "$SID" "$made" <<'PY4c' || fail "old lattice tab (made=$made) :: $OUT"
import json, sys
st = json.load(open(sys.argv[1])); log = [json.loads(l) for l in open(sys.argv[2])]; sid = sys.argv[4]; made = sys.argv[5] == "1"
s = next(x for x in st["spaces"] if x["name"] == sid)
closed = [json.loads(l[3]) for l in log if l[:3] == ["herdr-app", "do", "tab.close"]]
if made:
    assert closed == [{"id": "tb-old-lattice", "confirmed": True}] and "lattice" not in [t["name"] for t in s["tabs"]], (closed, s["tabs"])
    built = json.load(open(sys.argv[3]))["opened"].get("_built", {})
    assert f"local/{sid}/lattice" not in built, built
else:
    assert not closed and "lattice" in [t["name"] for t in s["tabs"]], (closed, s["tabs"])
PY4c
done
# put the stub back as the open left it
python3 -c 'import json,sys;p=sys.argv[1];st=json.load(open(p));[x.update(tabs=[t for t in x["tabs"] if t["name"]!="lattice"]) for x in st["spaces"] if x["name"]==sys.argv[2]];json.dump(st,open(p,"w"))' "$S/app.json" "$SID"
echo "old lattice tab closed once ok"
# idempotent: a second open adds nothing
: > "$S/app.log"
OUT=$(env $AENV $H ui app-open --no-standalone --no-focus --ledger-root "$ROOT") || fail "app-open again :: $OUT"
grep -q "every planned space is open" <<<"$OUT" || fail "second open :: $OUT"
! grep -qE '"(space.new|tab.new|pane.split)"' "$S/app.log" || fail "second open changed the app :: $(cat "$S/app.log")"
# a card whose terminal came back as a bare shell is replaced; a pane running anything else is left alone
CL=$(python3 -c "import json,sys;st=json.load(open('$S/app.json'));print(next(t for t,v in st['terms'].items() if v['labels'].get('shoal.pane')=='$SID/cl'))")
OV=$(python3 -c "import json,sys;st=json.load(open('$S/app.json'));print(next(t for t,v in st['terms'].items() if v['labels'].get('shoal.pane')=='$SID/overview'))")
: > "$S/app.log"
OUT=$(env $AENV "STUB_FG_$CL=-bash" "STUB_FG_$OV=claude attach c1a2b3c4" $H ui app-open --no-standalone --no-focus --ledger-root "$ROOT") || fail "app-open repair :: $OUT"
grep -q "restart $SID/cl (its pane is a bare shell)" <<<"$OUT" || fail "bare shell card not restarted :: $OUT"
python3 - "$S/app.log" "p$CL" "p$OV" <<'PY8' || fail "bare shell repair touched the wrong panes :: $(cat "$S/app.log")"
import json, sys
do = [(l[2], json.loads(l[3])) for l in map(json.loads, open(sys.argv[1])) if l[:2] == ["herdr-app", "do"]]
assert ("pane.close", {"pane": sys.argv[2]}) in do, do
assert not any(a.get("pane") == sys.argv[3] for _, a in do), do
PY8
# after a reboot the quiet sync heals cards too: a bare shell whose terminal predates the boot, or that still carries a
# card's status labels, is replaced; a shell left with `q` this boot waits for app-open; a pane taken over (its card
# gone, another program in front) keeps running, relabelled, with a fresh card beside it; nothing else is touched
env $AENV python3 - "$SHOALD" "$S" "$SID" "$ROOT" <<'PY8b' || fail "app-sync heals cards after a reboot"
import json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_app
S, sid, root = sys.argv[2:5]
st_path, log_path = os.environ["STUB_APP_STATE"], os.environ["STUB_APP_LOG"]
boot = ui_app.boot_ms()
assert boot and boot < 10 ** 13, boot
def term(label):  # the live terminal with that label (a closed pane's terminal keeps its labels in the stub)
    st = json.load(open(st_path))
    live = [x["terminal"] for sp in st["spaces"] if sp["name"] == sid for tb in sp["tabs"] for x in tb["terminals"]]
    return next(t for t in live if st["terms"][t]["labels"].get("shoal.pane") == label)
def run(env, sync=True):
    for k in [k for k in os.environ if k.startswith(("STUB_FG_", "STUB_TARGV_", "STUB_CREATED_"))]:
        del os.environ[k]
    os.environ.update(env)
    open(log_path, "w").close()
    rc, out = ui_app.open_app("local", focus=False, sync=sync, ledger_root=root, standalone=False)
    assert rc == 0, out
    do = [(l[2], json.loads(l[3])) for l in map(json.loads, open(log_path)) if l[:2] == ["herdr-app", "do"]]
    keys = [l for l in map(json.loads, open(log_path)) if l[:1] == ["hc"] and l[1:2] in (["send"], ["keys"], ["kill"], ["interrupt"])]
    assert not keys, keys
    return out, do
cl, ov = term(f"{sid}/cl"), term(f"{sid}/overview")
after = str(boot + 60_000)
# a card left with `q` this boot (no status labels): the sync leaves the shell, app-open restores it
out, do = run({f"STUB_FG_{cl}": "-bash", f"STUB_CREATED_{cl}": after})
assert not do and not any("restart" in x for x in out), (out, do)
# the same pane restored by herdr-core after a reboot (created before the boot): the sync replaces it
out, do = run({f"STUB_FG_{cl}": "-bash", f"STUB_CREATED_{cl}": "1000", f"STUB_FG_{ov}": "-bash"})
assert f"{sid}/roles: restart {sid}/cl (its pane is a bare shell)" in out, out
assert ("pane.close", {"pane": "p" + cl}) in do and any(c == "pane.split" and a["pane"] == "p" + cl for c, a in do), do
assert not any(a.get("pane") == "p" + ov for _, a in do), "a shell left with q this boot (no created time, no labels) was kept"
# a card that died under its shell this boot (its status labels still set) is replaced too
cl = term(f"{sid}/cl")
ui_app.hc_label(cl, {"shoal.state": "working", "shoal.group": "working"})
out, do = run({f"STUB_FG_{cl}": "-bash", f"STUB_CREATED_{cl}": after})
assert ("pane.close", {"pane": "p" + cl}) in do, (out, do)
# taken over: its card gone (the terminal's own program is a shell) and `claude agents` in front, stale labels left
cl = term(f"{sid}/cl")
ui_app.hc_label(cl, {"shoal.state": "working", "shoal.group": "working", "shoal.attached": "1", "shoal.detail": "x"})
for sync in (True, False):
    t = term(f"{sid}/cl")
    out, do = run({f"STUB_FG_{t}": "claude agents", f"STUB_TARGV_{t}": "/bin/bash", f"STUB_CREATED_{t}": after}, sync)
    assert any("add " + f"{sid}/cl (its pane was taken over" in x for x in out), out
    labels = json.load(open(st_path))["terms"][t]["labels"]
    assert labels.get("shoal.pane") == "" and labels.get("shoal.pane.taken") == f"{sid}/cl", labels
    assert not any(labels.get(k) for k in ("shoal.state", "shoal.group", "shoal.attached", "shoal.detail")), labels
    assert not any(c in ("pane.close", "tab.close") and a.get("pane", "") == "p" + t for c, a in do), do
    assert [c for c, _ in do] == ["pane.split"] and do[0][1]["pane"] == "p" + t, do
    assert term(f"{sid}/cl") != t, "the fresh card carries the label"
    # put the label back for the explicit open's turn (the taken pane stays in the tab)
    ui_app.hc_label(term(f"{sid}/cl"), {"shoal.pane": ""})
    ui_app.hc_label(t, {"shoal.pane": f"{sid}/cl", "shoal.pane.taken": ""})
# a client attached under a live card (its terminal still runs the card) is not taken over, nor is an unlabelled shell
t = term(f"{sid}/cl")
out, do = run({f"STUB_FG_{t}": "claude --resume abc", f"STUB_TARGV_{t}": "/x/shoal-ui view s r --stub", f"STUB_CREATED_{t}": after})
assert not do, (out, do)
st = json.load(open(st_path))
live = [x["terminal"] for sp in st["spaces"] if sp["name"] == sid for tb in sp["tabs"] for x in tb["terminals"]]
spare = next(tt for tt in live if not st["terms"][tt]["labels"].get("shoal.pane"))  # a fresh card the test unlabelled
out, do = run({f"STUB_FG_{spare}": "-bash", f"STUB_CREATED_{spare}": "1000", f"STUB_TARGV_{spare}": "/bin/bash",
               f"STUB_FG_{t}": "claude --resume abc", f"STUB_TARGV_{t}": "/x/shoal-ui view s r --stub"})
assert not any(a.get("pane") == "p" + spare for _, a in do), do
print("app-sync reboot heal ok")
PY8b
# a remote host: its route becomes an app machine and its plan comes over ssh
cp "$SHOAL_CONFIG" "$S/host-app.toml"; printf '\n[hosts.lane-b]\nssh = "u@lane-b.invalid"\nresolve = "dns"\n' >> "$S/host-app.toml"
env $AENV $H ui app-plan --json --no-standalone --ledger-root "$ROOT" > "$S/plan-b.json" || fail "app-plan for the remote stub"
printf '#!/bin/sh\ncat "%s"\n' "$S/plan-b.json" > "$S/ssh-plan"; chmod +x "$S/ssh-plan"
OUT=$(env $AENV STUB_CONNECTING=2 SHOAL_CONFIG="$S/host-app.toml" SHOAL_SSH="$S/ssh-plan" $H ui app-open --machine lane-b --no-standalone --no-focus) \
  || fail "app-open remote :: $OUT"
python3 - "$S/app.json" "$SID" <<'PY5' || fail "remote machine space"
import json, sys
st = json.load(open(sys.argv[1]))
assert st["machines"] == ["lane-b"], st["machines"]
assert any(s["name"] == sys.argv[2] and s["machine"] == "lane-b" for s in st["spaces"]), st["spaces"]
print("app remote ok")
PY5
# the card's own status report (OSC 7501), the mapping, and the host list
python3 - "$SHOALD" <<'PY6' || fail "card report"
import base64, os, sys, tempfile; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
import ui_app
o = ui_app.osc7501("blocked", "auth", "lane/r", "wait user-auth")
assert o.startswith("\x1b]7501;state=blocked:kind=auth:app=shoal:title=") and o.endswith("\x1b\\"), repr(o)
assert base64.b64encode(b"wait user-auth").decode() in o
def row(**kw):
    r = {"slug": "r", "status": "idle", "sub": None, "wait": None, "active": None, "session": "idle", "needs_you": False,
         "asks": [], "can_progress": {"ok": True, "reasons": []}}
    r.update(kw); return r
# the app heads a pane with the reported `app`: a card names its role there
assert ":app=core:" in ui_app.report_text(row(slug="core"), "lane"), ui_app.report_text(row(slug="core"), "lane")
assert ui_app.card_report(row(), "lane")["state"] == "idle"
w = row(status="wait", sub="user-auth", needs_you=True, wait={"sub": "user-auth", "target": "gh"},
        can_progress={"ok": True, "reasons": ["waiting-on-you"]})
assert (ui_app.card_report(w, "lane")["state"], ui_app.card_report(w, "lane")["kind"]) == ("blocked", "auth")
q = row(session="working", needs_you=True, can_progress={"ok": False, "reasons": ["blocked-on-question"]})
assert (ui_app.card_report(q, "lane")["state"], ui_app.card_report(q, "lane")["kind"]) == ("blocked", "question")
# an open prompt is the thing to answer, even while the ledger wait is user-auth
qa = row(status="wait", sub="user-auth", needs_you=True, wait={"sub": "user-auth", "target": "gh"},
         can_progress={"ok": False, "reasons": ["blocked-on-question", "waiting-on-you"]})
assert ui_app.card_report(qa, "lane")["kind"] == "question", ui_app.card_report(qa, "lane")
j = row(status="wait", sub="local-ci", wait={"sub": "local-ci", "target": "job:build"})
rep = ui_app.card_report(j, "lane")
assert rep["state"] == "working" and "local-ci" in rep["msg"] and rep["title"] == "lane/r", rep
assert ui_app.card_report(row(host="a-host"), "lane")["title"] == "lane/r@a-host", "the role's own host travels in the report"
# a role left with no work reads idle in the agents list after the grace, unless it asks or cannot be woken
sv = lambda age, **kw: row(**{**dict(status="wait", sub="queue-empty", fill="assigned", needs_you=True, status_age_s=age, asks=[], next=[],
                                     can_progress={"ok": True, "reasons": ["waiting-on-you"]}), **kw})
assert ui_app.card_report(sv(60), "lane")["state"] == "blocked"
assert ui_app.card_report(sv(ui_app.STARVED_AFTER_S), "lane")["state"] == "idle"
assert ui_app.card_report(sv(ui_app.STARVED_AFTER_S, asks=["ok?"]), "lane")["state"] == "blocked"
assert ui_app.card_report(sv(ui_app.STARVED_AFTER_S, fill="self"), "lane")["state"] == "blocked"
assert ui_app.card_report(sv(ui_app.STARVED_AFTER_S, can_progress={"ok": False, "reasons": ["watcher-dead"]}), "lane")["state"] == "blocked"
# the launcher takes the app's own entry name, which is what a desktop shell matches a window to, and holds the pin
assert os.path.basename(ui_app.desktop_path()) == "herdr-app.desktop"
assert "ui" in ui_app.desktop_text() and "app-start" in ui_app.desktop_text() and "StartupWMClass=herdr-app" in ui_app.desktop_text()

# lattice tabs read the feed of the machine their space is on
assert ui_app.Reconciler("lane-m")._mod_props({"props": {"source": {"kind": "file", "path": "/f"}}})["source"]["on"] == "lane-m"
assert "on" not in ui_app.Reconciler(None)._mod_props({"props": {"source": {"kind": "file", "path": "/f"}}})["source"]
assert ui_app.Reconciler("lane-m")._mod_props({"props": {"source": {"kind": "file", "path": "/f", "on": "other"}}})["source"]["on"] == "other"

# roles tabs: laid out again when their roles change or they predate the grid, never over a card in use
calls, fg = [], {"t1": "card", "t2": "card"}
ui_app.app_do = lambda c, a: calls.append((c, a)) or {}
ui_app.app_ls = lambda: {"spaces": []}
ui_app.hc_get = lambda t: {"labels": {ui_app.PANE_LABEL: f"s/{t}"}, "foreground": {"name": "bash", "argv": ["bash", "x"] if fg[t] == "other" else ["-bash"]}}
pane = lambda t: {"label": f"s/{t}", "argv": ["x"]}
space = {"name": "tag", "kind": "shoal", "tabs": [{"name": "roles", "layout": "grid", "panes": [pane("t1"), pane("t2")]}]}
got = {"id": "sp", "tabs": [{"id": "tb", "name": "roles", "terminals": [{"terminal": "t1", "pane": "p1"}, {"terminal": "t2", "pane": "p2"}]}]}
rec = ui_app.Reconciler(None)
assert rec._relayout(space, got, {"local/tag": ui_app.TABS_V}) is False and not calls, "same roles, current build: left alone"
built = {}
assert rec._relayout(space, got, built) and ("tab.close", {"id": "tb", "confirmed": True}) in calls, calls
assert built["local/tag"] == ui_app.TABS_V and any(c == "tab.new" for c, _ in calls), "a tab from before the grid is rebuilt once"
calls.clear()
more = dict(space, tabs=[{"name": "roles", "layout": "grid", "panes": [pane("t1"), pane("t2"), pane("t3")]}])
assert rec._relayout(more, got, {"local/tag": ui_app.TABS_V}) and any(c == "tab.close" for c, _ in calls), "a new role lays out again"
calls.clear(); fg["t2"] = "other"
assert rec._relayout(more, got, {"local/tag": ui_app.TABS_V}) and "in use" in rec.out[-3], "an attached card keeps the tabs"
# ... and a role newly planned (unparked, added) gets its card in a new roles tab of its own, closing nothing
assert [c for c, _ in calls] == ["tab.new"] and calls[0][1]["name"] == "roles 2" and calls[0][1]["space"] == "sp", calls
assert ui_app.ROLE_TAB.match(calls[0][1]["name"]) and "tag: add s/t3 in a new tab roles 2" in rec.out[-2], rec.out
assert not rec.rebuilt and not any(c in ("tab.close", "pane.close") for c, _ in calls), calls
# the next pass finds that card shown and adds nothing more
calls.clear(); fg["t3"] = "card"
held = dict(got, tabs=got["tabs"] + [{"id": "tb2", "name": "roles 2", "terminals": [{"terminal": "t3", "pane": "p3"}]}])
assert rec._relayout(more, held, {"local/tag": ui_app.TABS_V}) and not calls and "in use" in rec.out[-1], (calls, rec.out)
# a dry run only says what it would add
dry = ui_app.Reconciler(None, dry_run=True)
assert dry._relayout(more, got, {"local/tag": ui_app.TABS_V}) and not calls, calls
assert "[dry-run] tag: add s/t3 in a new tab roles 2 (the tabs in use stay as they are)" in dry.out, dry.out
# every role parked: shoal closes the roles tabs and leaves no card recorded as shown; the quiet sync reopens them once a
# role is back (unparked), while roles tabs a person closed stay closed (measured 2026-12-04: a group parked whole, then
# two of its roles unparked, showed none of them). More in tests/test_hidden_roles.py
calls.clear(); fg.update(t1="card", t2="card")
built = {"local/tag": ui_app.TABS_V}
assert rec._relayout(dict(space, tabs=[]), got, built) and ("tab.close", {"id": "tb", "confirmed": True}) in calls, calls
assert rec.cards["local/tag"] == {"shown": {}, "closed": {}} and not any(c == "tab.new" for c, _ in calls), (rec.cards, calls)
calls.clear()
bare = {"id": "sp", "tabs": [{"id": "ov", "name": "overview", "terminals": []}]}
assert rec._relayout(space, bare, built, sync=True) and any(c == "tab.new" for c, _ in calls), calls
assert rec.cards["local/tag"]["shown"] == {"s/t1": "", "s/t2": ""}, rec.cards
calls.clear()
assert rec._relayout(space, bare, built, sync=True) is True and not calls, "closed by a person: left closed"
assert rec.closed == {"s/t1", "s/t2"}, "and known as closed, so it is said"
calls.clear(); fg["t2"] = "other"  # back to the card in use the cases below hold
# the new tab takes no name the plan or the space already uses, and the apply pass adds no planned roles tab by name
fg.update(t4="card", t5="card")
split = dict(space, tabs=[{"name": "roles", "layout": "grid", "panes": [pane("t1"), pane("t2")]},
                          {"name": "roles 2", "layout": "grid", "panes": [pane("t3"), pane("t4")]}])
ls_held = {"spaces": [dict(got, name="tag", machine=None, tabs=got["tabs"] + [{"id": "tbx", "name": "roles 3", "terminals": []}])]}
ui_app.app_ls = lambda: ls_held
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
app = ui_app.Reconciler(None)
out = app.apply({"spaces": [split]}, focus=False)
news = [a["name"] for c, a in calls if c == "tab.new"]
assert news == ["roles 4"] and not any(c in ("tab.close", "pane.close") for c, _ in calls), (calls, out)
assert any("add s/t3, s/t4 in a new tab roles 4" in x for x in out), out
ui_app.app_ls = lambda: {"spaces": []}
fg["t2"] = "card"; calls.clear()
# a terminal that cannot be read (a machine out of reach) may be anything: its tabs stay, whatever the labels say
real_get = ui_app.hc_get
def unreadable(t):
    if t == "t2":
        raise ui_app.AppError("no route")
    return real_get(t)
ui_app.hc_get = unreadable
rec.out.clear()
assert rec._relayout(more, got, {"local/tag": ui_app.TABS_V}) and not calls, "an unreadable terminal closed tabs"
assert not any("new tab" in x for x in rec.out), "an unreadable pane may hold the card: none added"
fg["t1"] = "other"  # an attached card beside it does not change that
assert rec._relayout(more, got, {"local/tag": ui_app.TABS_V}) and not calls and not any("new tab" in x for x in rec.out), calls
fg["t1"] = "card"
ui_app.hc_get = real_get
# someone closed every roles tab: the quiet sync leaves that, an explicit open brings them back
closed = bare
rec.cards["local/tag"] = {"shown": {"s/t1": "", "s/t2": ""}, "closed": {}}
assert rec._relayout(space, closed, {}, sync=True) and not calls, "the sync reopened closed roles tabs"
assert rec._relayout(space, closed, {}) and any(c == "tab.new" for c, _ in calls), "app-open restores them"
calls.clear()
two = ui_app.Reconciler(None, dry_run=True)
assert two._relayout(more, got, {}) and not calls and "lay the roles out again" in two.out[-1], "a dry run only says"

# the shoal layout: a patched copy of a shipped mod, or Herdr's own when the anchor moved
name, (clone, patches) = "agents", ui_app.CLONES["agents"]
text = "\n".join(o for o, _ in patches) + '\nsvg("mods/agents/x.svg"); openOverlay({ mod: "agents" })\n'
out = ui_app.patch_clone(text, name, patches)
assert "shoalRole" in out and 'mods/shoal-agents/x.svg' in out and 'mod: "shoal-agents"' in out, out
assert ui_app.patch_clone(text.replace("const more = detail.get(a.address);", "moved"), name, patches) is None
for k, (_c, ps) in ui_app.CLONES.items():
    assert all(o != n for o, n in ps), k
main = {"id": "root", "children": [{"id": "a", "content": {"mod": "agents"}}, {"id": "s", "content": {"mod": "workspace-status"}},
                                   {"id": "w", "content": {"mod": "spaces"}}, {"id": "f", "content": {"mod": "files"}}]}
doc = ui_app.shoal_layout_doc(main, {"shoal-agents", "shoal-status"})
assert [c["content"]["mod"] for c in doc["children"]] == ["shoal-agents", "shoal-status", "spaces", "files"] and doc["shoal_layout"], doc
assert main["children"][0]["content"]["mod"] == "agents", "Herdr's own document is not touched"
# with shoal's top bar in the layout, the status bar is told to leave Home and Lattice to it
st = next(c for c in ui_app.shoal_layout_doc(main, {"shoal-status", "shoal-tabs"})["children"] if c["content"]["mod"] == "shoal-status")
assert st["content"].get("props", {}).get("topbar") is True, st
st = next(c for c in ui_app.shoal_layout_doc(main, {"shoal-status"})["children"] if c["content"]["mod"] == "shoal-status")
assert "topbar" not in st["content"].get("props", {}), "no shoal top bar: the status bar keeps them"
assert ui_app.foreground_kind({"foreground": {"name": "bash", "argv": ["-bash"]}}) == "shell"
assert ui_app.foreground_kind({"foreground": {"name": "bash", "argv": ["bash", "-c", "x"]}}) == "other"
assert ui_app.foreground_kind({"foreground": {"name": "claude", "argv": ["claude", "attach", "x"]}}) == "other"
assert not ui_app.in_core_terminal({}) and ui_app.in_core_terminal({"HC_TERMINAL_ID": "t1"})
# a shoal's space lives on its home host only (every host reads every shoal through the shared ledger)
import config
Spec = lambda home: type("Spec", (), {"home": home})()
me = config.server() or os.uname().nodename.split(".")[0]
assert ui_app.home_here(Spec("")) and ui_app.home_here(Spec(me)) and not ui_app.home_here(Spec("elsewhere.invalid"))
print("card report ok")
PY6
OUT=$(env $AENV SHOAL_UI_LEDGER_ROOTS="$ROOT" HC_TERMINAL_ID=t1 timeout 4 $H view $SID cl --stub </dev/null 2>/dev/null); true
grep -q $'\x1b\]7501;state=' <<<"$OUT" || fail "a card in a core terminal reports no OSC 7501 :: $(tail -c 300 <<<"$OUT" | od -c | tail -5)"
OUT=$(env -u HC_TERMINAL_ID $AENV SHOAL_UI_LEDGER_ROOTS="$ROOT" timeout 4 $H view $SID cl --stub </dev/null 2>/dev/null); true
! grep -q $'\x1b\]7501' <<<"$OUT" || fail "a card outside the app wrote an OSC 7501 report"
OUT=$(env $AENV SHOAL_CONFIG="$S/host-app.toml" SHOAL_SSH="$S/ssh-stub" STUB_SSH_RC=255 $H ui launch --list --json) || fail "launch --list :: $OUT"
python3 - "$OUT" <<'PY7' || fail "launch list shape"
import json, sys
d = json.loads(sys.argv[1])
assert d["kind"] == "shoal-launch-list" and d["hosts"][0]["name"] == "local" and d["hosts"][0]["local"], d
b = next(h for h in d["hosts"] if h["name"] == "lane-b")
assert b["reachable"] is False and "shoal doctor" in b["hint"] and b["route"] == "u@lane-b.invalid", b
print("launch list ok")
PY7
OUT=$(env $AENV $H ui app-install --dry-run) || fail "app-install dry-run :: $OUT"
grep -q "shoal-graph-feed.service" <<<"$OUT" || fail "app-install plan :: $OUT"
# 2026-11-14: a card reports its role's name as its app, which no program in the app's table matches, so every card
# drew the generic agent robot; the sync gives each card an entry with its provider's icon, and leaves others' alone
python3 - "$SHOALD" "$S" <<'PY_PROGRAMS' || fail "card program icons"
import json, os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
home = os.path.join(sys.argv[2], "apphome-programs"); os.makedirs(home)
os.environ["HERDR_APP_HOME"] = home
import ui_app
mine = {"programs": {"lazygit": {"name": "Git"}, "core": {"name": "my own core"}}, "shells": ["xonsh"]}
json.dump(mine, open(os.path.join(home, "programs.json"), "w"))
assert ui_app.install_programs({"up": "codex", "seat": "claude", "core": "claude", "x": "nope"}, dry_run=True) == [
    "[dry-run] card icon seat: claude", "[dry-run] card icon up: codex"]
assert json.load(open(os.path.join(home, "programs.json"))) == mine, "a dry run writes nothing"
assert ui_app.install_programs({"up": "codex", "seat": "claude", "core": "claude"}) == ["card icon seat: claude", "card icon up: codex"]
d = json.load(open(os.path.join(home, "programs.json")))
assert d["programs"]["up"] == {"name": "up", "icon": "icons/codex.svg", "tint": False, "tile": "#1c1d21", "color": "#ffffff"}, d
assert d["programs"]["core"] == {"name": "my own core"} and d["programs"]["lazygit"] == {"name": "Git"} and d["shells"] == ["xonsh"], d
assert ui_app.install_programs({"up": "codex"}) == [], "unchanged: nothing written"
assert ui_app.install_programs({"up": "claude"}) == ["card icon up: claude"], "a handoff to another provider follows"
assert json.load(open(os.path.join(home, "programs.json")))["programs"]["up"]["icon"] == "icons/claude.svg"
assert ui_app.install_programs({"gcard": "google", "gcard2": "google#2"}) == [
    "card icon gcard: google", "card icon gcard2: google (account badge 2)"]
dg = json.load(open(os.path.join(home, "programs.json")))
assert dg["programs"]["gcard"]["icon"] == "shoal-icons/google.svg", dg
assert dg["programs"]["gcard2"]["icon"] == "shoal-icons/google-2.svg", dg
assert os.path.isfile(os.path.join(home, "shoal-icons/google.svg"))
assert "scale(0.74)" in open(os.path.join(home, "shoal-icons/google-2.svg")).read()
open(os.path.join(home, "programs.json"), "w").write("{not json")
assert ui_app.install_programs({"up": "codex"}) == ["programs.json does not read as JSON: card icons left as they are"]
PY_PROGRAMS
# mods go into the app home: a link, or a marked copy for one with pictures (the app loads no PNG through a link);
# a stale copy is refreshed, a folder shoal did not make is left alone
python3 - "$SHOALD" "$S" <<'PY9' || fail "mod install"
import os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
S = sys.argv[2]
os.environ["HERDR_APP_HOME"] = os.path.join(S, "apphome-mods")
import ui_app
src = os.path.join(S, "modsrc"); ui_app.MOD_DIR = src
for d in ("plain", "pics/assets"):
    os.makedirs(os.path.join(src, d), exist_ok=True)
open(os.path.join(src, "plain", "main.js"), "w").write("x")
open(os.path.join(src, "pics", "main.js"), "w").write("y")
open(os.path.join(src, "pics", "assets", "a.png"), "wb").write(b"png")
assert ui_app.install_mod("plain").startswith("link ") and ui_app.link_state("plain")[0]
assert ui_app.install_mod("pics").startswith("copy ") and ui_app.link_state("pics")[0]
dest = os.path.join(S, "apphome-mods", "mods", "pics")
assert not os.path.islink(dest) and os.path.exists(os.path.join(dest, ui_app.COPY_MARK))
open(os.path.join(dest, "herdr.d.ts"), "w").write("app-written")   # files the app writes never make it stale
assert ui_app.install_mod("pics") == "" and ui_app.install_mod("plain") == ""
open(os.path.join(src, "pics", "main.js"), "w").write("y2")
assert not ui_app.link_state("pics")[0] and "stale" in ui_app.link_state("pics")[1]
assert ui_app.install_mod("pics").startswith("copy ") and open(os.path.join(dest, "main.js")).read() == "y2"
mine = os.path.join(S, "apphome-mods", "mods", "plain")
os.remove(mine); os.makedirs(mine); open(os.path.join(mine, "main.js"), "w").write("operator's own")
assert "left as it is" in ui_app.install_mod("plain") and open(os.path.join(mine, "main.js")).read() == "operator's own"
# the timed sync refreshes copies and clones from this checkout (a pull alone left them on the last install's code);
# linked mods are the pull's, and nothing happens without the app or from a worktree
import ui_herdr
ui_app.MODS = ("plain", "pics")
bin_ = os.path.join(S, "appbin-refresh"); open(bin_, "w").write("")
real = (ui_app.app_bin, ui_app.install_layout, ui_herdr.from_worktree)
ui_app.app_bin, ui_app.install_layout, ui_herdr.from_worktree = (lambda: bin_), (lambda dry_run=False: ["mod shoal-tabs: patched copy of tabs"]), (lambda: False)
open(os.path.join(src, "pics", "main.js"), "w").write("y3")
got = ui_app.refresh_app_mods()
assert got[0].startswith("copy ") and open(os.path.join(dest, "main.js")).read() == "y3" and got[1:] == ["mod shoal-tabs: patched copy of tabs"], got
assert open(os.path.join(mine, "main.js")).read() == "operator's own", "a linked mod's folder is not the sync's"
ui_herdr.from_worktree = lambda: True
assert ui_app.refresh_app_mods() == [], "never from a worktree"
ui_app.app_bin, ui_app.install_layout, ui_herdr.from_worktree = real
print("mod install ok")
# the 0.9.3 paste keys: the app's defaults are swapped, other keys kept, a binding the person chose is left
import json
kp = os.path.join(S, "apphome-mods", "keys.json")
json.dump({"global": {"alt-1": "space.select:1"},
           "terminal": {"ctrl-v": "terminal.paste_image", "ctrl-shift-v": "terminal.paste", "ctrl-shift-c": "terminal.copy"}},
          open(kp, "w"))
lines = ui_app.install_keys()
k = json.load(open(kp))
assert k["terminal"]["ctrl-v"] == "terminal.paste" and k["terminal"]["ctrl-shift-v"] == "terminal.paste_image", k
assert k["terminal"]["ctrl-shift-c"] == "terminal.copy" and k["global"] == {"alt-1": "space.select:1"}, k
assert len(lines) == 2 and ui_app.keys_state()[0] and ui_app.install_keys() == [], lines
bak = json.load(open(kp + ".bak-shoal-paste"))  # a one-time backup of the file as it was
assert bak["terminal"]["ctrl-v"] == "terminal.paste_image", bak
open(kp + ".odd", "w").write(json.dumps({"terminal": ["not", "an", "object"]}))
os.replace(kp, kp + ".keep"); os.replace(kp + ".odd", kp)
assert "left as it is" in ui_app.install_keys()[0] and json.load(open(kp))["terminal"] == ["not", "an", "object"]
os.replace(kp + ".keep", kp)
k["terminal"]["ctrl-v"] = "send:x"; json.dump(k, open(kp, "w"))
assert "by you" in ui_app.install_keys()[0] and json.load(open(kp))["terminal"]["ctrl-v"] == "send:x"
print("paste keys ok")
# the shoal ocean theme: its file is shoal's own; settings.json's theme is set only when the person set none
sp = os.path.join(S, "apphome-mods", "settings.json")
json.dump({"zoom": 1.0}, open(sp, "w"))
lines = ui_app.install_theme()
assert json.load(open(sp)) == {"zoom": 1.0, "theme": "shoal-ocean"} and ui_app.theme_state()[0], lines
assert json.load(open(sp + ".bak-shoal-theme")) == {"zoom": 1.0}
th = json.load(open(os.path.join(S, "apphome-mods", "themes", "shoal-ocean.json")))
assert th["background"] == "#000000" and th["foreground"].startswith("#f") and len(th["ansi"]) == 16, th
assert ui_app.install_theme() == []
json.dump({"theme": "paper"}, open(sp, "w"))
assert "left as it is" in ui_app.install_theme()[0] and json.load(open(sp))["theme"] == "paper"
print("theme ok")
# Herdr's done sound: a silent file shoal writes, so only a needs-you dings; every other key is kept, the file is backed
# up once, a file the person chose is theirs, and `app_done_sound = herdr` takes shoal's back out
os.environ["XDG_CONFIG_HOME"] = os.path.join(S, "xdg-sounds")
import ui_status
person = {"zoom": 1.0, "theme": "paper", "sounds": {"enabled": True, "blocked": "mine/ask.mp3"}}
json.dump(person, open(sp, "w"))
for f in (sp + ".bak-shoal-sounds",):
    if os.path.exists(f): os.remove(f)
assert ui_app.install_sounds(dry_run=True) and json.load(open(sp)) == person, "a dry run writes nothing"
lines = ui_app.install_sounds()
got = json.load(open(sp))
assert got == {**person, "sounds": {"enabled": True, "blocked": "mine/ask.mp3", "done": ui_app.SILENT_SOUND}}, (got, lines)
assert json.load(open(sp + ".bak-shoal-sounds")) == person
mp3 = open(os.path.join(S, "apphome-mods", ui_app.SILENT_SOUND), "rb").read()
assert mp3 == ui_app.silent_mp3() and mp3[:2] == b"\xff\xfb" and len(mp3) == 1040 and not mp3[4:104].strip(b"\0"), "MPEG-1 Layer III frames, all zero"
assert ui_app.sounds_state()[0] and ui_app.install_sounds() == [], "idempotent"
got["sounds"]["done"] = "mine/done.mp3"; json.dump(got, open(sp, "w"))
assert "your own" in ui_app.install_sounds()[0] and json.load(open(sp))["sounds"]["done"] == "mine/done.mp3"
assert ui_app.sounds_state()[0], "the person's own file is theirs"
got["sounds"]["done"] = ui_app.SILENT_SOUND; json.dump(got, open(sp, "w"))
import types
assert ui_herdr.cmd_set(types.SimpleNamespace(key="app_done_sound", value="loud")) == 1 and ui_status.ui_config() == {}
assert ui_herdr.cmd_set(types.SimpleNamespace(key="app_done_sound", value="herdr")) == 0
assert ui_status.ui_config() == {"app_done_sound": "herdr"} and ui_app.done_sound_mode() == "herdr"
assert not ui_app.sounds_state()[0]
lines = ui_app.install_sounds()
assert json.load(open(sp)) == person and ui_app.sounds_state()[0], (lines, json.load(open(sp)))
assert ui_app.install_sounds() == []
assert json.load(open(sp + ".bak-shoal-sounds")) == person, "the backup is the first one"
ui_status.save_ui_config({})
json.dump({"sounds": "loud"}, open(sp, "w"))
assert "left as it is" in ui_app.install_sounds()[0] and json.load(open(sp)) == {"sounds": "loud"}
os.remove(sp)
assert ui_app.install_sounds()[-1].startswith("sounds: done ->") and json.load(open(sp)) == {"sounds": {"done": ui_app.SILENT_SOUND}}, "no settings yet"
print("done sound ok")
PY9
# the plugin wrapper (every 0.9.3 pane, app card and unit runs it) finds the Python of the `shoal` on PATH: from a
# python shebang, or from the exec line of a shell wrapper `shoal` (running cli.py under sh broke a host's units)
mkdir -p "$S/wrap-sh" "$S/wrap-py" "$S/wrap-none"
printf '#!/bin/sh\nexec %s /x/cli.py "$@"\n' "$(command -v python3)" > "$S/wrap-sh/shoal"
printf '#!%s\nimport sys\n' "$(command -v python3)" > "$S/wrap-py/shoal"
printf '#!/bin/sh\necho none\n' > "$S/wrap-none/shoal"
chmod +x "$S"/wrap-*/shoal
WRAP="$TESTD/../plugins/shoal-herdr/bin/shoal-ui"
for d in sh py none; do
  OUT=$(env -u SHOAL_PYTHON PATH="$S/wrap-$d:/usr/bin:/bin" sh -x "$WRAP" --help 2>&1 | grep '^+ exec' || true)
  want=$( [ "$d" = none ] && echo "python3" || command -v python3 )
  grep -q "^+ exec $want .*/shoal/cli.py --help" <<<"$OUT" || fail "shoal-ui interpreter for a $d shoal :: $OUT"
done
echo "plugin wrapper interpreter ok"

echo "== 13 actions without a terminal: act-plan previews a write verb under a one-time token, act-apply runs it once"
AE="SHOAL_UI_LEDGER_ROOTS=$ROOT"
OUT=$(env $AE $H ui act-plan msg --shoal $SID --role cl --text "from the dialog" --json) || fail "act-plan msg :: $OUT"
TOK=$(python3 - "$OUT" <<'PY10'
import json, os, stat, sys
d = json.loads(sys.argv[1])
assert d["kind"] == "shoal-act-plan" and d["confirm"] is True and d["cost"] == "", d
assert d["command"].startswith("shoal msg --shoal") and "--to cl" in d["command"], d
assert "dry-run" in d["preview"].lower(), d["preview"]
print(d["token"])
PY10
) || fail "plan shape"
P="$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/act-plans/$TOK.json"
[ "$(stat -c %a "$P")" = 600 ] || fail "a plan is stored private (mode $(stat -c %a "$P"))"
OUT=$(env $AE $H ui act-apply --token "$TOK" --json) || fail "act-apply :: $OUT"
grep -q '"kind": "shoal-act-result"' <<<"$OUT" && grep -q '"rc": 0' <<<"$OUT" || fail "apply result :: $OUT"
grep -q '"from the dialog"\|from the dialog' "$S/data/ui-actions.jsonl" || fail "apply is logged like the palette"
[ ! -e "$P" ] || fail "a plan is forgotten once applied"
OUT=$(env $AE $H ui act-apply --token "$TOK" --json 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "already applied, or expired" <<<"$OUT" || fail "a token applies once: rc $RC :: $OUT"
OUT=$(env $AE $H ui act-apply --token "../../etc/passwd" --json 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "not a plan token" <<<"$OUT" || fail "a token is only ever a token :: $OUT"
# a verb whose own dry run refuses gets no token (nothing to withdraw here)
N=$(ls "$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/act-plans" | wc -l)
OUT=$(env $AE $H ui act-plan withdraw --shoal $SID --item example/repo#999 --json 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "dry run refused it" <<<"$OUT" || fail "a refused dry run plans nothing: rc $RC :: $OUT"
[ "$(ls "$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/act-plans" | wc -l)" = "$N" ] || fail "a refused dry run stored a plan"
# an expired plan does not run
OUT=$(env $AE $H ui act-plan withdraw --shoal $SID --item example/repo#7 --json) || fail "act-plan withdraw :: $OUT"
TOK=$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["token"])' "$OUT")
P="$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/act-plans/$TOK.json"
python3 -c 'import json,sys;p=sys.argv[1];d=json.load(open(p));d["created"]-=3600;json.dump(d,open(p,"w"))' "$P"
OUT=$(env $AE $H ui act-apply --token "$TOK" --json 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "expired" <<<"$OUT" || fail "an expired plan is refused :: $OUT"
# the palette's rules: costs named, offline without a confirm, freeze --no-wake without a cost, roles checked
python3 - "$SHOALD" "$SID" "$SPEC" <<'PY11' || fail "act build rules"
import os, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/ui")
os.environ["SHOAL_SPEC"] = sys.argv[3]
import ui_actions
class A:
    def __init__(self, **kw):
        self.shoal = sys.argv[2]; self.role = ""; self.text = ""; self.item = ""; self.note = ""
        self.wake = False; self.state = ""; self.until = ""; self.no_wake = False
        self.__dict__.update(kw)
args, cost, ok = ui_actions.build("msg", A(role="*", text="all", wake=True))
assert "--wake" in args and "EVERY role" in cost and ok
args, cost, ok = ui_actions.build("offer", A(role="oc", item="example/repo#9:fix"))
assert args[:5] == ["offer", "--shoal", sys.argv[2], "--to", "oc"] and "wakes an idle role" in cost
args, cost, ok = ui_actions.build("offline", A(state="on", until="2026-11-04T09:00-08:00", note="out"))
assert args[:2] == ["offline", "on"] and "--until=2026-11-04T09:00-08:00" in args and "--note=out" in args and ok is False and cost == ""
assert ui_actions.build("withdraw", A(item="-odd"))[0][-1] == "--item=-odd"  # a value that starts with a dash stays a value
assert "every role" in ui_actions.build("freeze", A(state="on"))[1]
assert ui_actions.build("freeze", A(state="on", no_wake=True)) == (["freeze", "on", "--shoal", sys.argv[2], "--no-wake"], "", True)
for verb, kw in (("msg", dict(role="nope", text="x")), ("msg", dict(role="cl")), ("offer", dict(role="cl")),
                 ("freeze", dict(state="maybe")), ("withdraw", {})):
    try:
        ui_actions.build(verb, A(**kw)); raise SystemExit(f"{verb} {kw} accepted")
    except ui_actions.ActError:
        pass
print("act rules ok")
PY11
# the apply's timeout holds, and its return does not wait, with a detached child on the pipe; output arrives as it comes
python3 - "$SHOALD" <<'PY10' || fail "follow"
import io, subprocess, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/ui"]
import ui_actions
HOLD = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); print('verb said', flush=True)"
log = io.StringIO()
t = time.time()
rc, out = ui_actions._follow([sys.executable, "-c", HOLD], log, timeout=20)
assert rc == 0 and out == "verb said\n" and log.getvalue() == out and time.time() - t < 8, (rc, out, time.time() - t)
log = io.StringIO()
t = time.time()
try:
    ui_actions._follow([sys.executable, "-c", HOLD + "; import time; time.sleep(30)"], log, timeout=2)
except subprocess.TimeoutExpired:
    assert time.time() - t < 8 and log.getvalue() == "verb said\n", (time.time() - t, log.getvalue())
else:
    raise AssertionError("no timeout")
rc, out = ui_actions._follow([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], io.StringIO(), timeout=20)
assert rc == 3 and "out" in out and "err" in out, (rc, out)
PY10
# no preview asked for: no dry run, the same one-time token; the apply writes its output to the progress file as it runs
OUT=$(env $AE $H ui act-plan msg --shoal $SID --role cl --text "no preview" --no-preview --json) || fail "act-plan --no-preview :: $OUT"
read -r TOK PROG < <(python3 - "$OUT" <<'PY10'
import json, sys
d = json.loads(sys.argv[1])
assert d["kind"] == "shoal-act-plan" and d["preview"] == "" and d["progress"].endswith(".log") and d["token"] not in d["progress"], d
print(d["token"], d["progress"])
PY10
)
[ ! -e "$PROG" ] || fail "a progress file before the apply"
OUT=$(env $AE $H ui act-apply --token "$TOK" --json) || fail "act-apply no preview :: $OUT"
python3 - "$OUT" "$PROG" <<'PY10' || fail "progress file"
import json, sys
d = json.loads(sys.argv[1])
assert d["rc"] == 0 and d["output"] and d["output"] in open(sys.argv[2]).read(), (d, sys.argv[2])
PY10
# one verb across every shoal here: one token, each shoal's own preview, a confirm even for a verb that needs none alone
# (a real offline on wakes roles, so the plan is offline's and the apply is a freeze that wakes nobody)
OUT=$(env $AE $H ui act-plan offline --scope all --state on --json) || fail "act-plan offline --scope :: $OUT"
python3 -c 'import json,sys;d=json.loads(sys.argv[1]);assert d["kind"]=="shoal-act-plan" and d["confirm"] is True and d["scope"]=="all" and d["shoal"]=="" and d["preview"] and len(d["command"].splitlines())==1,d' "$OUT" || fail "scoped plan :: $OUT"
OUT=$(env $AE $H ui act-plan freeze --scope all --state on --no-wake --json) || fail "act-plan freeze --scope :: $OUT"
TOK=$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["token"])' "$OUT") || fail "scoped token :: $OUT"
OUT=$(env $AE $H ui act-apply --token "$TOK" --json) || fail "act-apply scoped :: $OUT"
grep -q '"rc": 0' <<<"$OUT" && grep -q "freeze on --shoal $SID" <<<"$OUT" || fail "scoped apply :: $OUT"
env $AE $H freeze off --shoal $SID --no-wake >/dev/null 2>&1 || fail "freeze off after the scoped test"
! env $AE $H ui act-plan msg --scope all --text x --json >/dev/null 2>&1 || fail "--scope took a verb that does not span shoals"
! env $AE $H ui act-plan offline --scope host:no-such-host --state on --json >/dev/null 2>&1 || fail "a scope with no shoal planned something"
OUT=$(env $AE $H ui act-plan next --shoal $SID --role cl --json) || fail "act-plan next :: $OUT"
grep -q '"kind": "shoal-act-view"' <<<"$OUT" && grep -q 'next for cl' <<<"$OUT" || fail "next view :: $(head -c 400 <<<"$OUT")"
LONG_ASK="May I squash-merge example/repo PR 948 (closes 934 and 986), pinned to head ed8d99ca9ef097ca55b3f428f10d638d12e3bfbc, after verifying its green checks and the gate that follows them? Defer keeps it open for another pass."
env $AE $H queue --shoal $SID --slug cl --ask "$LONG_ASK" --no-sync >/dev/null 2>&1 || fail "record a long ask"
OUT=$(env $AE $H ui act-plan asks --shoal $SID --json) || fail "act-plan asks :: $OUT"
python3 -c 'import json,sys;d=json.loads(sys.argv[1]);assert d["kind"]=="shoal-act-view" and isinstance(d["asks"],list),d' "$OUT" || fail "asks view"
# the Asks view reads each ask in full (the status row cuts one at 160 characters for its table cell)
python3 - "$OUT" "$LONG_ASK" <<'PYASK' || fail "asks view: the ask in full"
import json, sys
d, want = json.loads(sys.argv[1]), sys.argv[2]
row = next(r for r in d["asks"] if r["role"] == "cl")
assert want in row["asks"] and len(want) > 160, row["asks"]
assert len(row["options"]) == len(row["asks"]) == len(row["links"]), row
PYASK
N_ASK=$(python3 -c 'import json,sys;d=json.loads(sys.argv[1]);r=next(r for r in d["asks"] if r["role"]=="cl");print(r["asks"].index(sys.argv[2])+1)' "$OUT" "$LONG_ASK")
# your reply to it (the Asks view's form) answers it at once in the status, and leaves the hint a card on this host reads
sleep 1  # a reply in the ask's own second is not after it (ledger times are whole seconds)
env $AE $H msg --shoal $SID --to cl --text "re ask $N_ASK: Grant merge." --no-sync >/dev/null 2>&1 || fail "reply to the long ask"
[ -s "/tmp/$SID/reply-cl.json" ] || fail "msg --by user left no reply hint for the card"
IDLE_CL='{"claude": [{"sessionId": "c1a2b3c4-0000-1111", "id": "c1a2b3c4", "pid": 4242, "state": "done", "name": "cl"}]}'
OUT=$(env $AE SHOAL_FAKE_SESSIONS="$IDLE_CL" $H ui status --shoal $SID --ledger-root "$ROOT" --json) || fail "status after a reply"
python3 - "$OUT" "$N_ASK" <<'PYANS' || fail "a reply answers the ask in the status :: $(head -c 600 <<<"$OUT")"
import json, sys
r = next(x for x in json.loads(sys.argv[1])["shoals"][0]["roles"] if x["slug"] == "cl")
n = int(sys.argv[2])
assert r["answered"] and n in r["answered"]["asks"], r["answered"]
if len(r["asks"]) == 1:
    assert (r["agent"]["group"], r["agent"]["state"]) == ("waiting", "answered") and not r["needs_you"], r["agent"]
else:
    assert r["agent"]["state"] == "asked" and f"you answered ask {n} of" in r["agent"]["detail"], r["agent"]
PYANS
env $AE $H queue --shoal $SID --slug cl --answered "$N_ASK" --no-sync >/dev/null 2>&1 || fail "drop the long ask again"
OUT=$(env $AE $H ui act-plan roles --shoal $SID --json) || fail "act-plan roles :: $OUT"
python3 -c 'import json,sys;d=json.loads(sys.argv[1]);s=d["shoals"][0];assert d["kind"]=="shoal-act-roles" and "cl" in [r["slug"] for r in s["roles"]] and "parked" not in [r["slug"] for r in s["roles"]],d' "$OUT" \
  || fail "roles view (roles with a session only) :: $OUT"
echo "act plan and apply ok"

# the Queue dialog: one role's queue and candidates (read-only), and its batch as one plan
python3 - "$SHOALD" <<'PYQ' || fail "queue manager: state and batch"
"""ui_queue on a synthetic ledger: the read side's rows and sources, and the batch's steps."""
import datetime
import os
import sys
import types

D = sys.argv[1]
sys.path[:0] = [D, D + "/ui"]
os.environ.setdefault("SHOAL_DEFAULT_OWNER", "example")
import ui_queue  # noqa: E402
from ledger import View  # noqa: E402


class Led:
    def __init__(self, evs):
        self.evs = evs

    def events(self, reload=False):
        return self.evs

    def landed_order(self, ids):
        return {i: n for n, i in enumerate(ids)}


def R(slug, fill="self"):
    return types.SimpleNamespace(slug=slug, fill=fill, session="s-" + slug, scope={}, aux=False)


roles = [R("cl"), R("oc", "assigned"), R("cx")]
spec = types.SimpleNamespace(sid="qtest", roles=roles, features={}, sources=[], effective_repos=["example/repo"],
                             role=lambda s: next((r for r in roles if r.slug == s), None), ledger_dir="")
n = [0]
BASE = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0) - datetime.timedelta(days=2)


def ev(by, typ, **kw):
    n[0] += 1
    # relative to now: a release older than ui_queue.RELEASED_DAYS is no candidate, so fixed dates expire
    # (2026-11-22: the fixture's 2026-11-08 release aged out and every upgrade's selftest_ui failed)
    ts = (BASE + datetime.timedelta(minutes=10 * n[0])).strftime("%Y-%m-%dT%H:%M:%SZ")
    e = {"id": f"e{n[0]}", "ts": ts, "by": by, "type": typ, **kw}
    if typ == "queue":
        e["_writer_file"] = by
    return e


evs = [
    ev("user", "offer", to="cl", item="repo#1:fix", prio=50),
    ev("cl", "claim", item="repo#1:fix"),
    ev("user", "offer", to="cl", item="repo#2:fix", prio=50),    # queued offer
    ev("user", "offer", to="cl", item="repo#3:review", prio=40),  # an offer not in the queue yet
    ev("cl", "claim", item="repo#4:fix", src="board"),            # held, not in the queue
    ev("cl", "queue", active="repo#1:fix", next=["repo#2:fix", "repo#9:fix"], next_blocked={"repo#9:fix": "cx:repo#5"}),
    ev("cx", "claim", item="repo#5:fix", src="board"),            # another role's claim
    ev("user", "offer", to="oc", item="repo#6:fix", prio=50),     # another role's offer
    ev("oc", "claim", item="repo#7:fix"),                         # oc claims without offer: refused (assigned) -> not live
    ev("cx", "claim", item="repo#8:fix", src="board"),
    ev("cx", "release", item="repo#8:fix", kind="blocked", reason="needs a GPU"),
]
spec.ledger_dir = ""
view = View(Led(evs), spec)
st = ui_queue.state(spec, view, "cl")
q = [(r["item"], r["src"], r.get("blocked", ""), bool(r.get("active"))) for r in st["queue"]]
assert q == [("repo#1:fix", "held", "", True), ("repo#2:fix", "offer", "", False), ("repo#9:fix", "board", "cx:repo#5", False)], q
c = {r["key"]: (r["src"], r.get("owner"), r.get("how")) for r in st["candidates"]}
assert c["repo#3"] == ("offer", None, None), c
assert c["repo#4"] == ("held", None, None), c
assert c["repo#5"] == ("other", "cx", "claimed"), c
assert c["repo#6"] == ("other", "oc", "offered"), c
assert c["repo#8"][0] == "released", c
assert "repo#7" not in c and "repo#1" not in c, c
assert st["queue"][0]["url"] == "https://github.com/example/repo/issues/1", st["queue"][0]
assert st["transfers"] == [] and st["order"] is None and set(st["verbs"]) == {"transfer", "queue-order"}, st
assert "repo#5:fix" in ui_queue.text(st) and "(cx, claimed)" in ui_queue.text(st)

# the batch: reorder, add an offer, take another role's claim, add a released item, drop a held one, mark one blocked
b = ui_queue.batch(spec, view, "cl", ["repo#9:fix", "repo#3:review", "repo#5:fix", "repo#8:fix"], ["repo#2:fix", "repo#4:fix"],
                   ["repo#9:fix=waits on cx's repo#5"])
verbs = [a[0] for a in b["argvs"]]
assert verbs == ["withdraw", "offer", "transfer", "msg", "queue-order"], verbs
w, o, t, m, qo = b["argvs"]
assert w == ["withdraw", "--shoal", "qtest", "--item=repo#2:fix", "--to", "cl"], w
assert o[:6] == ["offer", "--shoal", "qtest", "--to", "cl", "--item=repo#8:fix"] and "--prio=13" in o, o
assert t[:5] == ["transfer", "--shoal", "qtest", "--item=repo#5:fix", "--to"] and t[5] == "cl" and "--prio=12" in t, t
assert "--kind" in m and "request" in m and "--ack" in m and "--wake" not in m and "repo#4:fix" in m[-1] and "waits on cx" in m[-1], m
assert qo == ["queue-order", "--shoal", "qtest", "--to", "cl", "--next=repo#9:fix,repo#3:review,repo#8:fix"], qo
assert b["placed"] == ["repo#9:fix", "repo#3:review", "repo#8:fix"] and b["transfer"] == ["repo#5:fix"] and b["offered"] == ["repo#8:fix"], b

# a fill=assigned role: a board item is offered first; an unchanged queue is no change; the rules refuse
st_oc = ui_queue.state(spec, view, "oc")
assert st_oc["fill"] == "assigned"
for args, why in ((["repo#2:fix", "repo#9:fix"], "no change"), (["repo#1:fix"], "active item"), (["repo#77:fix"], "neither"),
                  (["repo#3:review", "repo#3:fix"], "twice")):
    try:
        ui_queue.batch(spec, view, "cl", args, [], [])
        raise SystemExit(f"{args} accepted")
    except ui_queue.QueueError as exc:
        assert why in str(exc), (args, exc)
try:
    ui_queue.batch(spec, view, "cl", ["repo#2:fix", "repo#9:fix"], [], ["repo#2:fix"])
    raise SystemExit("blocked without a reason accepted")
except ui_queue.QueueError as exc:
    assert "item=reason" in str(exc), exc
# only a reorder: just the order, which wakes the role itself
b = ui_queue.batch(spec, view, "cl", ["repo#9:fix", "repo#2:fix"], [], [])
assert [a[0] for a in b["argvs"]] == ["queue-order"], b
# refusals by item
assert ui_queue.refusals("OK repo#1: x\nREFUSED repo#2:fix: not offered to cl\nnoise") == {"repo#2:fix": "not offered to cl"}


# arch-evo's View queries, when present, flow through
class V2(View):
    def transfers(self, slug=None):
        return [{"id": "t1", "item": "repo#5:fix", "from": "cx", "to": "cl", "prio": 12, "status": "pending", "req": "m1"},
                {"id": "t2", "item": "repo#6:fix", "from": "oc", "to": "cx", "status": "done"}]

    def queue_orders(self, slug):
        return {"id": "m2", "order": ["repo#9:fix"], "status": "pending", "ts": "x"}


st = ui_queue.state(spec, V2(Led(evs), spec), "cl")
assert [t["id"] for t in st["transfers"]] == ["t1"] and st["order"]["status"] == "pending", st
print("ui_queue ok")
PYQ
OUT=$(env $AE $H ui queue --shoal $SID --role cl --json) || fail "ui queue :: $OUT"
python3 -c 'import json,sys;d=json.loads(sys.argv[1]);assert d["kind"]=="shoal-act-view" and d["verb"]=="queue" and d["role"]=="cl" and isinstance(d["candidates"],list) and set(d["verbs"])=={"transfer","queue-order"},d' "$OUT" \
  || fail "ui queue shape :: $(head -c 400 <<<"$OUT")"
OUT=$(env $AE $H ui act-plan queue --shoal $SID --role cl --json) || fail "act-plan queue :: $OUT"
grep -q '"verb": "queue"' <<<"$OUT" || fail "act-plan queue view :: $(head -c 400 <<<"$OUT")"
env $AE $H offer --shoal $SID --to cl --item example/repo#31:fix >/dev/null 2>&1 || fail "offer for the queue test"
N=$(ls "$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/act-plans" | wc -l)
OUT=$(env $AE $H ui act-plan queue-set --shoal $SID --role cl --order=example/repo#31:fix --json 2>&1); RC=$?
if PYTHONPATH="$SHOALD:$SHOALD/ui" python3 -c 'import sys,ui_queue;sys.exit(0 if all(ui_queue.has_verbs().values()) else 1)' 2>/dev/null; then
  [ "$RC" = 0 ] && grep -q "queue-order --shoal $SID --to cl" <<<"$OUT" || fail "queue-set plans queue-order :: rc $RC :: $OUT"
else
  # before the queue verbs land, a plan that needs them says so and stores nothing
  [ "$RC" = 2 ] && grep -q "no \`queue-order\` yet" <<<"$OUT" || fail "queue-set without the verbs :: rc $RC :: $OUT"
  [ "$(ls "$XDG_RUNTIME_DIR/shoal-ui-$(id -u)/act-plans" | wc -l)" = "$N" ] || fail "queue-set without the verbs stored a plan"
fi
OUT=$(env $AE $H ui act-plan queue-set --shoal $SID --role cl --order=example/repo#999:fix --json 2>&1); RC=$?
[ "$RC" = 2 ] && grep -q "neither in cl's queue nor one of its candidates" <<<"$OUT" || fail "queue-set refuses an unknown item :: $OUT"
env $AE $H withdraw --shoal $SID --to cl --item example/repo#31:fix >/dev/null 2>&1 || fail "withdraw after the queue test"
echo "queue manager ok"

# the Board tab's read model and the digest's board history, on synthetic digests
python3 "$TESTD/test_board.py" >"$S/test-board.out" 2>&1 || fail "board graph: $(tail -c 800 "$S/test-board.out")"
echo "board graph ok"

# every routed card probes on its own: concurrent writes of one route cache entry never take a card down
python3 "$TESTD/route_cache_stress.py" "$SHOALD" "$S/route-stress" || fail "concurrent route cache writes"
echo "route cache writes ok"

# the lattice-view Herdr app mod's pure modules on its fixture (Node only; skipped without node)
if command -v node >/dev/null 2>&1; then
  node "$TESTD/herdr_app/test_lattice_view.mjs" >"$S/lattice-view.out" 2>&1 || fail "herdr-app lattice-view: $(tail -c 800 "$S/lattice-view.out")"
  echo "herdr-app lattice-view ok"
  node "$TESTD/herdr_app/test_shoal_home.mjs" >"$S/shoal-home.out" 2>&1 || fail "herdr-app shoal-home: $(tail -c 800 "$S/shoal-home.out")"
  echo "herdr-app shoal-home ok"
  node "$TESTD/herdr_app/test_shoal_actions.mjs" >"$S/shoal-actions.out" 2>&1 || fail "herdr-app shoal-actions: $(tail -c 800 "$S/shoal-actions.out")"
  echo "herdr-app shoal-actions ok"
  node "$TESTD/herdr_app/test_shoal_status.mjs" >"$S/shoal-status.out" 2>&1 || fail "herdr-app shoal-status: $(tail -c 800 "$S/shoal-status.out")"
  echo "herdr-app shoal-status ok"
  node "$TESTD/herdr_app/test_shoal_usage.mjs" >"$S/shoal-usage.out" 2>&1 || fail "herdr-app shoal-usage: $(tail -c 800 "$S/shoal-usage.out")"
  echo "herdr-app shoal-usage ok"
  node "$TESTD/herdr_app/test_shoal_board.mjs" >"$S/shoal-board.out" 2>&1 || fail "herdr-app shoal-board: $(tail -c 800 "$S/shoal-board.out")"
  echo "herdr-app shoal-board ok"
else
  echo "herdr-app lattice-view, shoal-home, shoal-actions: skipped (node not on PATH)"
fi

python3 "$TESTD/test_test_guard.py" || fail "test write guard (tests/test_test_guard.py)"
python3 "$TESTD/test_exec_quota_fallback.py" || fail "turn-end quota fallback (tests/test_exec_quota_fallback.py)"
python3 "$TESTD/test_handoff_flow.py" || fail "checkpoint-first and background handoff"
python3 "$TESTD/test_offline_apply.py" || fail "detached offline and freeze applies, and offline off at once (tests/test_offline_apply.py)"
python3 "$TESTD/test_graph_feed_pull.py" || fail "the graph feed's ledger pull (ledger_pull_min)"
python3 "$TESTD/test_sheets.py" || fail "shoal sheets REST helper (tests/test_sheets.py)"

echo "SELFTEST PASS ($S)"
