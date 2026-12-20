#!/usr/bin/env python3
"""Hermetic proof of the quota fallback between providers (quota_fallback, `[accounts.models]`).

With synthetic readings only: a role with a model set leaves its home provider when the measured burn runs it dry
before relief, not to even out spend; it does so online only when the config says so; it comes back once home would
last with it; a set of one never moves; a role without a set moves only offline under extreme pressure.
"""
from __future__ import annotations

import selftest_env  # noqa: F401
import os
import sys
import tempfile

T = tempfile.mkdtemp(prefix="shoal-fallback-test-")
SHOALD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "shoal")
CFG = os.path.join(T, "host.toml")
BASE = ('server = "host-a"\n\n[accounts]\nselect = "balance"\nquota_handoff = true\n%s\n'
        '[accounts.claude-2]\nprovider = "claude"\nenv = { CLAUDE_CONFIG_DIR = "~/.claude-2" }\n'
        '[accounts.capacity]\ncodex = "plus"\n%s')
SETS = ('[accounts.models]\ndata = ["claude:m-home@xhigh", "codex:m-codex@high"]\nlead = ["claude"]\n'
        'free = ["opencode:opencode/x-free@max", "claude", "codex"]\n')
os.environ.update(HOME=os.path.join(T, "home"), XDG_CONFIG_HOME=os.path.join(T, "xdg"), XDG_RUNTIME_DIR=os.path.join(T, "run"),
                  SHOAL_CONFIG=CFG, SHOAL_LEDGER_DIR=os.path.join(T, "ledgers"))
for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "SHOAL_FAKE_SESSIONS", "SHOAL_SERVER"):
    os.environ.pop(k, None)
os.makedirs(os.environ["HOME"], exist_ok=True)
sys.path[:0] = [SHOALD, os.path.join(SHOALD, "ui")]
import config  # noqa: E402


def configure(keys: str = "fallback_online = true", tail: str = SETS) -> None:
    with open(CFG, "w") as fh:
        fh.write(BASE % (keys, tail))
    for name in ("file_values", "_load", "load"):
        f = getattr(config, name, None)
        if hasattr(f, "cache_clear"):
            f.cache_clear()
    for name in ("_CACHE", "_FILE", "_VALUES"):
        c = getattr(config, name, None)
        if isinstance(c, dict):
            c.clear()


configure()
import accounts  # noqa: E402
import health  # noqa: E402
import quota_fallback as qf  # noqa: E402
import subscription_usage as su  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

NOW, H = 1_800_000_000.0, 3600.0


def check(cond, msg: str) -> None:
    if not cond:
        print(f"test_quota_fallback FAIL: {msg}", file=sys.stderr)
        sys.exit(1)


def row(acct: str, used: float, left_h: float, five: float = 0) -> dict:
    return {"provider": acct, "stale": False, "error": "", "rows": [{"bucket": acct, "windows": [
        {"name": "5h", "used_percent": five, "resets_at": NOW + 2 * H, "minutes": 300},
        {"name": "week", "used_percent": used, "resets_at": NOW + left_h * H, "minutes": 10080}]}]}


def ramp(acct: str, used: float, left_h: float, per_day: float, hours: float = 6) -> list:
    """Whole-percent readings every 10 min over `hours`, ending at `used`."""
    n = int(hours * 6)
    return [{"t": NOW - (n - i) * 600, "w": {f"{acct}/week": [float(int(used - per_day * (n - i) / 144 + 1e-9)),
                                                            NOW + left_h * H]}} for i in range(n + 1)]


def world(c1, c2, codex=(21, 110, 0)):
    """(snapshot, samples reader): per account (percent used, hours to reset, percent a day)."""
    spec = {"claude": c1, "claude-2": c2, "codex": codex}
    return ([row(a, v[0], v[1]) for a, v in spec.items()],
            lambda key: ramp(key, *spec[key]) if key in spec else [])


def role(slug: str, eco: str = "claude", **kw) -> Role:
    return Role(slug=slug, ecosystem=eco, title=slug, doc="d", session="s", **kw)


def pick(r, w, offline=False, held=61.0, since=0.0, burn=0.0):
    snap, smp = w
    return qf.pick(r, offline, lambda p, extra=0.0: qf.outlook(p, NOW, snap, since, smp, extra), lambda p: held, NOW, snap,
                   role_burn=burn)


# ---- the burn ------------------------------------------------------------------------------------------------------
lo, hi, hrs = qf.burn(ramp("claude", 30, 100, 40), NOW)
check(lo < 40 < hi and hi - lo <= 8.1 and abs(hrs - 6) < 0.01, f"40%/day within a percent either side: {lo} {hi} {hrs}")
check(qf.burn([], NOW) == (0.0, 0.0, 0.0), "no readings: no rate")
s = [{"t": NOW - 4 * H, "w": {"b/week": [96.0, NOW - 2 * H]}}, {"t": NOW - 3 * H, "w": {"b/week": [98.0, NOW - 2 * H]}},
     {"t": NOW, "w": {"b/week": [5.0, NOW + 166 * H]}}]
lo, hi, _ = qf.burn(s, NOW)
check(abs((lo + hi) / 2 - 42) < 0.01, f"a reset between readings: 2 before it and 5 after, over 4 h: {lo} {hi}")
check(qf.burn(ramp("claude", 30, 100, 40), NOW, since=NOW - H)[2] <= 1.0, "only readings after `since` count")

# ---- will it last: the shape of 2026-12-15 (one account fresh but spent at 40%/day, the other at 97%, back in 3.4 d) --
bad = world((10, 160, 40), (97, 82, 0))
o = qf.outlook("claude", NOW, bad[0], samples=bad[1])
check(o["short"] and not o["dry"] and not o["extreme"] and o["open"] and abs(o["relief_h"] - 82) < 0.1, f"will not last: {o}")
ok = world((10, 160, 15), (97, 82, 0))
check(not qf.outlook("claude", NOW, ok[0], samples=ok[1])["short"], "at 15%/day it reaches the other account's reset")
soon = world((60, 120, 40), (97, 10, 0))
check(not qf.outlook("claude", NOW, soon[0], samples=soon[1])["short"], "40%/day is fine when relief is 10 h away")
small = world((60, 120, 22), (40, 24, 0))
o = qf.outlook("claude", NOW, small[0], samples=small[1])
check(not o["short"] and abs(o["relief_h"] - 120) < 0.1,
      f"a small reset on the way is not the relief but its gain counts: {o}")
o = qf.outlook("claude", NOW, bad[0], samples=bad[1], since=NOW - H)
check(not o["short"] and "measuring" in o["why"], f"no verdict on an hour of readings (a role just moved): {o}")
gone = [dict(bad[0][0], stale=True), *bad[0][1:]]
check(not qf.outlook("claude", NOW, gone, samples=bad[1])["dry"], "an account that could not be read is not an empty one")
five = [row("claude", 10, 160, 99), row("claude-2", 97, 82, 99)]
o = qf.outlook("claude", NOW, five, samples=ok[1])
check(not o["dry"] and not o["open"], f"a spent 5 h window is not a dry provider: {o}")

# ---- the pick ------------------------------------------------------------------------------------------------------
got = pick(role("data"), bad)
check(got and (got["provider"], got["model"], got["effort"], got["kind"]) == ("codex", "m-codex", "high", "fallback")
      and "will not last" in got["why"], f"the role moves to its next entry, with that entry's model: {got}")
check(pick(role("data"), ok) is None, "no move for balance: a home that lasts keeps its role")
check(pick(role("data"), bad, held=30) is None, "short must hold for an hour first")
check(pick(role("lead"), bad) is None and pick(role("lead"), bad, offline=True) is None, "a set of one never moves")
check(pick(role("other"), bad) is None and pick(role("other"), bad, offline=True) is None, "nor a role with no set")
check(pick(role("data"), world((10, 160, 40), (97, 82, 0), (95, 110, 0))) is None, "nor onto a provider with no room")
check(pick(role("data", provider_pin={"provider": "claude"}), bad), "a hand move to its home does not stop the fallback")
check(pick(role("data", "codex", provider_pin={"provider": "codex"}), ok) is None, "a hand move away from home stays")
check(pick(role("data", provider_moved={"from": "codex", "to": "claude", "at": "2027-01-15T07:00:00Z"}), bad) is None,
      "it does not go back within the cooldown to the provider it just left")
calm = world((10, 160, 8), (97, 82, 0))
iso_old = {"from": "claude", "to": "codex", "at": "2027-01-14T00:00:00Z"}
got = pick(role("data", "codex", provider_moved=iso_old), calm, burn=3.0)
check(got and (got["provider"], got["model"], got["effort"], got["kind"]) == ("claude", "m-home", "xhigh", "return"),
      f"home lasts again with the role on it: it returns, to its own model and effort: {got}")
check(pick(role("data", "codex", provider_moved=iso_old), calm, burn=30.0) is None, "not when its own burn would end that")
check(pick(role("data", "codex", provider_moved=iso_old), ok, burn=3.0) is None, "nor with less than a quarter to spare")
check(pick(role("data", "codex", provider_moved=dict(iso_old, at="2027-01-15T07:00:00Z")), calm) is None,
      "nor within the cooldown of its last move")
spent = world((10, 160, 15), (97, 82, 0), (99, 110, 0))
check(pick(role("data", "codex", provider_moved=iso_old), spent)["provider"] == "claude", "a spent fallback sends it home")
dry = world((99, 160, 0), (99, 82, 0))
check(pick(role("data"), dry, held=-1)["provider"] == "codex", "a home with nothing left needs no hold")

configure("")
check(pick(role("data"), bad) is None and pick(role("data"), bad, offline=True), "by default only while offline")
configure('fallback = ["codex"]')
edge = world((90, 160, 60), (97, 82, 0))
o = qf.outlook("claude", NOW, edge[0], samples=edge[1])
check(o["extreme"], f"9% left at 60%/day is extreme: {o}")
check(pick(role("other"), edge, offline=True)["provider"] == "codex", "offline, under extreme pressure, a role with no set")
check(pick(role("other"), edge) is None and pick(role("other"), bad, offline=True) is None, "never online, nor when only short")
check(pick(role("lead"), edge, offline=True) is None, "and never a set of one")
configure('fallback = ["codex"]\npin = ["other"]')
check(pick(role("other"), edge, offline=True) is None, "nor a pinned slug")

configure()
real = qf.free_model
qf.free_model = lambda m: True
check(pick(role("free", "opencode", model="opencode/x-free"), ok) is None, "a free model keeps its role")
check(pick(role("free", provider_moved=iso_old), ok)["provider"] == "opencode", "and draws it back when it is free again")
qf.free_model = lambda m: False
got = pick(role("free", "opencode", model="opencode/x-free"), ok)
check(got and got["provider"] == "claude" and "no longer free" in got["why"], f"it leaves one that stopped being free: {got}")
check(pick(role("free"), bad)["provider"] == "codex", "and is never sent to one that is not")
qf.free_model = real

# ---- config that cannot be used ------------------------------------------------------------------------------------
configure('pin = ["both"]', '[accounts.models]\nboth = ["claude", "codex"]\nodd = ["nope"]\ntwice = ["claude", "claude:m"]\n'
                            'bare = ["opencode"]\nfine = ["claude", "codex", "google:gemini-helium-xhigh@xhigh"]\n')
check(sorted(p.split(":")[0] for p in qf.problems()) == ["bare", "both", "odd", "twice"] and list(qf.sets()) == ["fine"],
      f"each is named and ignored: {qf.problems()}")
check(qf.sets()["fine"][-1] == {"provider": "google", "model": "gemini-helium-xhigh", "effort": "xhigh"}, qf.sets()["fine"])
check(any("IGNORED both" in x for x in qf.lines(NOW, bad[0], [])), "and `shoal accounts` says so")

# ---- a move is seen by every host, and the meter keeps what the burn needs ------------------------------------------
configure()
spec = ShoalSpec(sid="t-1", roles=[role("data", provider_moved=iso_old)])
check(qf.changed_at("claude", [spec]) == qf.changed_at("codex", [spec]) == qf._ts(iso_old["at"]), "both sides' burn restarts")
check(Role.from_dict({**spec.roles[0].__dict__}).provider_moved == iso_old, "the record travels in the spec")
r = {"observed_at": NOW, "rows": row("claude", 10, 160)["rows"]}
su.keep_sample(r)
su.keep_sample(dict(r, observed_at=NOW + 60))
check(r["samples"] == [{"t": NOW, "w": {"claude/week": [10, NOW + 160 * H]}}], f"one sample, long windows only: {r}")
r["observed_at"] = NOW + 700
su.keep_sample(r)
r.update(observed_at=NOW + 1400, error="x")
su.keep_sample(r)
check(len(r["samples"]) == 2, "a failed reading is no sample")
r.update(observed_at=NOW + su.SAMPLE_KEEP_S + 100, error="")
su.keep_sample(r)
check(len(r["samples"]) == 2, "and old ones go")

# ---- the quorum: the hold is recorded, and the condition carries the model --------------------------------------------
snap, smp = bad
real_outlook = qf.outlook
qf.outlook = lambda p, now=None, snap_=None, since=0.0, samples=None, extra=0.0: real_outlook(p, NOW, snap, 0.0, smp, extra)
real_rank = accounts.rank
accounts.rank = lambda p, now=None, snap_=None: real_rank(p, NOW, snap)
accounts.live_specs = lambda: [spec]
accounts.balance_load = lambda specs=None, now=None: ({("claude", ""): 1.0}, {("claude", ""): 1}, {}, "roles")
st: dict = {}
health.balance_observe(st)
check(list(st.get("fallback_short") or {}) == ["claude"], f"the quorum records since when home is short: {st}")
check(health.fallback_pick(role("data"), False) is None, "which has just begun: no move yet")
health._BALANCE["state"]["fallback_short"]["claude"] = "2020-01-01T00:00:00Z"
check(health.fallback_pick(role("data"), False)["provider"] == "codex", "an hour later it moves")
import park  # noqa: E402
import startdoc  # noqa: E402
park._ecosystem_refusal = lambda e: ""
health.is_local = lambda r, s: True
startdoc.check = lambda d: {"ok": True}
c = health.quota_condition(spec, role("data"), {"ts": "2027-01-15T08:00:00Z"}, True)
check(c and c["kind"] == "fallback" and list(c["extra"])[:3] == ["--set-ecosystem=data:codex", "--set-model=data:m-codex",
                                                                 "--set-effort=data:high"], f"the handoff's arguments: {c}")

# ---- quota groups in fallback (google gemini vs 3p; provider without groups stays unchanged) -------------------------
check(qf.group_key("claude", "claude-opus-4-6") == "claude", "provider without groups keeps bare provider key")
check(qf.group_key("google", "gemini-helium-xhigh") == "google/gemini", qf.group_key("google", "gemini-helium-xhigh"))
check(qf.group_key("google", "claude-opus-5-5-high") == "google/3p", qf.group_key("google", "claude-opus-5-5-high"))

configure(tail=(SETS + 'g3p = ["google:claude-opus-5-5-high", "codex:m-codex@high"]\n'
                'ggem = ["google:gemini-helium-xhigh", "codex:m-codex@high"]\n'))


def g_world(gem=(10, 160, 5), tp=(10, 160, 40), codex=(21, 110, 0)):
    """Google snapshot + samples with independent gemini and 3p quota groups."""
    grow = {"provider": "google", "stale": False, "error": "", "rows": [
        {"bucket": "gemini", "windows": [
            {"name": "5h", "used_percent": 0, "resets_at": NOW + 2 * H, "minutes": 300},
            {"name": "week", "used_percent": gem[0], "resets_at": NOW + gem[1] * H, "minutes": 10080}]},
        {"bucket": "3p", "windows": [
            {"name": "5h", "used_percent": 0, "resets_at": NOW + 2 * H, "minutes": 300},
            {"name": "week", "used_percent": tp[0], "resets_at": NOW + tp[1] * H, "minutes": 10080}]}]}
    n = 36
    gsmp = [{"t": NOW - (n - i) * 600, "w": {
        "gemini/week": [float(int(gem[0] - gem[2] * (n - i) / 144 + 1e-9)), NOW + gem[1] * H],
        "3p/week": [float(int(tp[0] - tp[2] * (n - i) / 144 + 1e-9)), NOW + tp[1] * H],
    }} for i in range(n + 1)]
    snap_g = [grow, row("codex", codex[0], codex[1])]
    return snap_g, lambda key: gsmp if key == "google" else (ramp(key, *codex) if key == "codex" else [])


gsnap, gsmp = g_world(gem=(10, 160, 5), tp=(10, 160, 40))
qf.outlook = lambda p, now=None, snap_=None, since=0.0, samples=None, extra=0.0, *, model="": real_outlook(
    p, NOW, gsnap, 0.0, gsmp, extra, model=model)
accounts.rank = lambda p, now=None, snap_=None, *, model="": real_rank(p, NOW, gsnap, model=model)
r_3p = role("g3p", "google", model="claude-opus-5-5-high")
r_gem = role("ggem", "google", model="gemini-helium-xhigh")
gspec = ShoalSpec(sid="t-g", roles=[r_3p, r_gem])
accounts.live_specs = lambda: [gspec]
accounts.balance_load = lambda specs=None, now=None: ({("google", ""): 2.0}, {("google", ""): 2}, {}, "roles")
gst: dict = {}
health.balance_observe(gst)
check(list(gst.get("fallback_short") or {}) == ["google/3p"],
      f"only spent 3p group must be marked short, not gemini or bare google: {gst}")
check(health.fallback_pick(r_3p, False) is None, "3p short has just begun: no move yet")
health._BALANCE["state"]["fallback_short"]["google/3p"] = "2020-01-01T00:00:00Z"
got_3p = health.fallback_pick(r_3p, False)
check(got_3p and got_3p["provider"] == "codex" and got_3p["kind"] == "fallback",
      f"3p role must leave spent 3p group: {got_3p}")
check(health.fallback_pick(r_gem, False) is None, "gemini role must stay on google when only 3p is short")

# Away on codex: g3p must NOT return to google while 3p is still short (even though gemini has plenty of room)
r_3p_away = role("g3p", "codex", model="m-codex",
                 provider_moved={"from": "google", "to": "codex", "at": "2020-01-01T00:00:00Z"})
check(health.fallback_pick(r_3p_away, False) is None,
      "3p role must not return to google when 3p is still short and only gemini is fresh")
# Once 3p itself is calm, g3p returns home to google:claude-opus-5-5-high
gsnap, gsmp = g_world(gem=(10, 48, 2), tp=(10, 48, 2))
got_ret = health.fallback_pick(r_3p_away, False)
check(got_ret and (got_ret["provider"], got_ret["model"], got_ret["kind"]) == ("google", "claude-opus-5-5-high", "return"),
      f"3p role must return once 3p lasts: {got_ret}")
print("test_quota_fallback ok")
