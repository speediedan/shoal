#!/usr/bin/env python3
"""The shoal observation contract (v1): one read-only status document for every shoal on a host.

  shoal ui status [--shoal ID ...] [--all] [--include-retired] [--conditions] [--pull] [--json]
  shoal ui line   [--shoal ID ...] [--all]

Every UI adapter (docs/ui.md) binds to this document and to nothing else, so shoal semantics live
in one place: claim and offer resolution, read-time permissions, status and blockers come from
`ledger.View`; liveness from the harness probes the health quorum already uses. The contract is
versioned (`v`) and additive: a reader ignores fields it does not know.

READ-ONLY by construction (design driver 1): no ledger pull unless `--pull`, no commit, no mail
marked read (this never calls `next`), no wake. `--conditions` runs the health quorum's own
`evaluate()` (it probes providers, so it is cached for `CONDITIONS_TTL_S` per shoal) and is the
only part that leaves the host.
"""
from __future__ import annotations

import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
for _p in (PKG, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import accounts  # noqa: E402
import ask_answers  # noqa: E402
import config  # noqa: E402
from layout import GROUPS_DIR, SPEC_FILE  # noqa: E402
from roles import ShoalSpec, state_dir  # noqa: E402

CONTRACT_V = 1
CONDITIONS_TTL_S = 300
PAGE_WINDOW_H = 24
USER_WAITS = ("user-auth", "user-design", "user-feedback")


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime | None = None) -> str:
    return (dt or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_s(ts: str, now: datetime.datetime | None = None) -> int | None:
    try:
        t = datetime.datetime.strptime((ts or "")[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return int(((now or utcnow()) - t).total_seconds())


# ---- discovery -------------------------------------------------------------------------

def ledger_root(explicit: str = "") -> str:
    return explicit or config.ledger_dir()


def ledger_roots(explicit: str = "") -> list[str]:
    """Where to look for shoals: the explicit root, else the host's ledger clone plus any extra
    roots in SHOAL_UI_LEDGER_ROOTS (colon-separated), so one UI can explore several ledger clones."""
    if explicit:
        return [explicit]
    roots = [config.ledger_dir()] + [r for r in config.env("UI_LEDGER_ROOTS").split(":") if r]
    return list(dict.fromkeys(os.path.expanduser(r) for r in roots))


def discover_all(explicit: str = "", ids: list[str] | None = None, include_retired: bool = False) -> list[str]:
    out = []
    for r in ledger_roots(explicit):
        out += [p for p in discover(r, ids, include_retired) if p not in out]
    return out


def ui_config_path() -> str:
    """The viewer's own settings (per user, per host): `{"hidden_shoals": [...]}`."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "shoal", "ui.json")


def ui_config() -> dict:
    try:
        d = json.load(open(ui_config_path()))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# a subscription provider's agent ecosystem (usage names opencode's account `opencode-go`)
USAGE_ECOSYSTEM = {"codex": "codex", "claude": "claude", "muse": "muse", "opencode-go": "opencode", "google": "google"}


def active_ecosystems(now: float | None = None) -> list[str]:
    """The agent ecosystems in use on this host (`shoal ui set ecosystems`; default every one shoal knows). One that
    is set aside drops out of usage, standalone discovery and the actions dialog's providers, and `handoff` and
    `add-role` refuse it; its roles keep running. A change set with `--from <UTC>` (`ecosystems_from`) takes over once
    that time has passed, so a subscription that ends at its quota reset is set aside at the reset, with nothing to run
    then."""
    import backends
    import time
    known = list(backends.ecosystems())
    d = ui_config()
    want = d.get("ecosystems")
    pending = d.get("ecosystems_from")
    if isinstance(pending, dict) and isinstance(pending.get("at"), (int, float)) and \
            (time.time() if now is None else now) >= pending["at"]:
        want = pending.get("value")
    return [e for e in known if e in want] if isinstance(want, list) and want else known


def ecosystem_refusal(ecosystem: str) -> str:
    """Why a role may not be started on or moved to `ecosystem` on this host ("" when it may)."""
    on = active_ecosystems()
    if not ecosystem or ecosystem in on:
        return ""
    return (f"{ecosystem} is set aside on this host (`shoal ui set ecosystems`; in use: {', '.join(on)}); "
            "pick one in use, or add it back to the setting")


def roles_on(ecosystems: set[str]) -> list[str]:
    """`<shoal id>/<role>` for every role with a session on one of `ecosystems`, in the shoals this host sees (specs
    only: no session probes)."""
    from roles import ShoalSpec
    out = []
    for p in discover_all():
        try:
            spec = ShoalSpec.load(p)
        except (OSError, ValueError):
            continue
        out += [f"{spec.sid}/{r.slug}" for r in spec.roles if r.session and r.ecosystem in ecosystems]
    return out


def usage_providers() -> list[str]:
    """The subscription providers to read: the `usage_providers` setting, less those of an ecosystem set aside, unless a
    live role still runs on it: its subscription is still being spent, so its meter stays until the role is handed off."""
    import subscription_usage
    on = set(active_ecosystems())
    want = ui_config().get("usage_providers", [])
    # each declared account of a provider read here has its own row, after the provider's (accounts.py)
    want = list(dict.fromkeys(
        x for p in want for x in [p, *(accounts.of(p)[1:] if p in subscription_usage.ACCOUNT_PROVIDERS else [])]))
    aside = {usage_ecosystem(p) for p in want} - on
    still = {e for e in aside if roles_on({e})} if aside else set()
    return [p for p in want if usage_ecosystem(p) in on | still]


def usage_ecosystem(key: str) -> str:
    """The ecosystem a usage key reads: a provider's, or a declared account's provider."""
    return USAGE_ECOSYSTEM.get(key) or accounts.provider_of(key) or key


def save_ui_config(d: dict) -> None:
    p = ui_config_path()
    config.guard_write(p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + f".{os.getpid()}.tmp", "w") as fh:
        json.dump(d, fh, indent=1)
    os.replace(p + f".{os.getpid()}.tmp", p)


def hidden_shoals() -> set[str]:
    return {str(x) for x in ui_config().get("hidden_shoals") or []}


def discover(root: str, ids: list[str] | None = None, include_retired: bool = False) -> list[str]:
    """Spec paths under `<root>/shoals/*/shoal.json`, filtered to `ids` when given. Retired groups are
    skipped unless asked for (they launch nothing and their roles are gone), and so are shoals the
    viewer hides (`shoal ui hide`) unless named in `ids`."""
    out = []
    hidden = hidden_shoals() if not ids else set()
    for p in sorted(glob.glob(os.path.join(root, GROUPS_DIR, "*", SPEC_FILE))):
        sid = os.path.basename(os.path.dirname(p))
        if ids and sid not in ids:
            continue
        if sid in hidden:
            continue
        if not include_retired and not ids:
            try:
                if json.load(open(p)).get("retired_utc"):
                    continue
            except (OSError, ValueError):
                continue
        out.append(p)
    return out


# ---- harness liveness (one probe per call, shared by every shoal) ----------------------

def claude_rows() -> list[dict]:
    """`claude agents --json --all` rows (stopped sessions included: no `pid` is a dead worker,
    FM-14), across every Claude account on this host. SHOAL_FAKE_SESSIONS answers it in tests."""
    from backends import claude_agents, fake_sessions, memo_keep, memo_rows
    fake = fake_sessions()
    if fake is not None:
        return list(fake.get("claude") or [])
    if accounts.several("claude"):
        try:
            return claude_agents(include_stopped=True)
        except (OSError, subprocess.SubprocessError):
            return []
    kept = memo_rows((True, None))  # inside a status pass: the listing it already took
    if kept is not None:
        return kept
    try:
        from backends import run_harness
        r = run_harness("claude", ["agents", "--json", "--all"], wait_s=0, capture_output=True, text=True,
                        timeout=30, env=config.tool_env())
        rows = json.loads(r.stdout or "[]") if r.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    memo_keep((True, None), rows if isinstance(rows, list) else [])
    return rows


ROWS_MAX_AGE_S = 25  # a standalone card refreshes every 30 s: one listing serves every card on the host


def claude_rows_cached(max_age_s: float = ROWS_MAX_AGE_S) -> tuple[float, list[dict]]:
    """(when it was listed, rows): one `claude agents` listing (about 0.4 s of CPU) shared by every standalone card on
    this host through a file beside the status cache, refreshed under a lock by whichever card finds it stale, so the
    others wait for it instead of listing too. A failed listing (no rows) is not kept, so the next reader tries again."""
    import fcntl
    from backends import fake_sessions
    if fake_sessions() is not None:
        return time.time(), claude_rows()
    p = os.path.join(os.path.dirname(cache_path()), "claude-rows.json")

    def fresh() -> tuple[float, list[dict]] | None:
        try:
            d = json.load(open(p))
            if isinstance(d.get("rows"), list) and 0 <= time.time() - float(d["t"]) <= max_age_s:
                return float(d["t"]), d["rows"]
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    got = fresh()
    if got is not None:
        return got
    config.guard_write(p)
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        with open(p + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            got = fresh()  # another card listed while this one waited
            if got is not None:
                return got
            t, rows = time.time(), claude_rows()
            if rows:
                tmp = p + f".{os.getpid()}.tmp"
                # every Claude session's id, name and folder: private wherever the runtime dir falls back to
                with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                    json.dump({"t": t, "rows": rows}, fh, default=str)
                os.replace(tmp, p)
            return t, rows
    except OSError:
        return time.time(), claude_rows()


def claude_session(rows: list[dict], session: str, job: str = "") -> dict | None:
    """The row a stored Claude id names (backends.claude_find: job id, current or original conversation id)."""
    from backends import claude_find
    return claude_find(rows, session, job)


# session_state() -> health.session_between_turns() semantics: True between turns, False mid-turn
# or on a question, None unknown
BETWEEN = {"idle": True, "working": False, "blocked": False}

LIVENESS = {"busy": "working", "blocked": "blocked", "idle": "idle"}


def claude_turn(row: dict) -> str:
    """working | blocked | idle | dead | unknown for one `claude agents --json --all` row. The turn
    signal is the health quorum's own (`health.claude_liveness`: the job's tempo, then state), never
    `state` alone, which reads `working` while a background watcher runs. No pid is a dead worker."""
    import health as _h
    if not row.get("pid"):
        return "dead"
    return LIVENESS.get(_h.claude_liveness(row), "unknown")


def is_remote(role, spec=None) -> bool:
    """A role whose session runs on another host (`roles.is_local`: its `server`, else the shoal's
    `home`): no local sidecar, no local harness row (as doctor)."""
    from roles import is_local
    return not is_local(role, spec)


def session_state(role, rows: list[dict], opencode_probe: bool, repo_dir: str = "", spec=None) -> str:
    """working | blocked | idle | dead | unknown | remote | parked (no session)."""
    if not role.session:
        return "parked"
    if is_remote(role, spec):
        return "remote"
    if role.ecosystem == "claude":
        e = claude_session(rows, role.session)
        if e is None:
            return "unknown"
        return claude_turn(e)
    import exec_harness as _eh
    if _eh.is_exec(role.ecosystem):
        try:
            from backends import get as get_backend
            s = get_backend(role.ecosystem).status(role.session, repo_dir or os.getcwd())
        except Exception:  # noqa: BLE001
            return "unknown"
        if "status:idle" in s or "attached quiet" in s:
            return "idle"
        if "attached" in s and "attached active" not in s:
            return "unknown"  # attachment without readable activity is not evidence of work
        return "working" if "status:busy" in s else "unknown"
    if role.ecosystem == "opencode" and opencode_probe:
        try:
            from backends import get as get_backend
            s = get_backend("opencode").status(role.session, repo_dir or os.getcwd())
        except Exception:  # noqa: BLE001
            return "unknown"
        if "status:idle" in s:
            return "idle"
        if "status:busy" in s or "status:running" in s or "status:working" in s:
            return "working"
        return "unknown"
    return "unknown"


# ---- per role --------------------------------------------------------------------------

def _client_holds(role, spec) -> bool:
    """A person's client is attached to the role's session, so the wake its ended wait is owed cannot be delivered
    (measured 2026-11-10: two Muse roles' waits ended two days before, behind native clients opened from their cards)."""
    try:
        if role.ecosystem == "claude":
            import park
            return bool(park._claude_client(role))
        import exec_harness as _eh
        if _eh.is_exec(role.ecosystem):
            from backends import get as get_backend
            return "attached" in get_backend(role.ecosystem).status(role.session, spec.dir or os.getcwd())
    except Exception:  # noqa: BLE001 - a read model never fails on an advisory
        pass
    return False


def _ctx_restart(spec, role) -> tuple[str, bool] | None:
    """(mode, over) for the context restart of this role: in `auto` mode the quorum hands it off itself once it is past
    its limit, so a restart-ready role needs nobody, over the limit or not (under it, restart-ready is only a checkpoint
    and no restart is due); only `page` mode waits on the operator. None when that cannot be read."""
    try:
        import context as _ctx
        return _ctx.mode(spec, role.slug), _ctx.over(spec, role) is not None
    except Exception:  # noqa: BLE001
        return None


def ledger_explains_stop(hstatus: str, q: dict) -> bool:
    """True when the ledger says why a role is not working: a recorded wait, no active item and a recorded blocker on
    every next item, or no active item and no open ask with only asks the maintainer held (measured 2026-12-03: a role
    whose only asks were deferred by the maintainer ended its turn naming them, and read says-waiting in Needs you with
    nothing to answer; a held ask is listed in Held, and raised again when its hold ends)."""
    if hstatus == "waiting":
        return True
    if q.get("asks_held") and not q.get("asks") and not q.get("active"):
        return True
    from ledger import item_key
    nxt = [item_key(x) for x in q.get("next") or []]
    blocked = {item_key(k) for k, v in (q.get("next_blocked") or {}).items() if v}
    return bool(nxt) and not q.get("active") and all(k in blocked for k in nxt)


def _short(s, n: int = 80) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "~"


def role_row(spec: ShoalSpec, view, role, rows: list[dict], now: datetime.datetime,
             opencode_probe: bool = True) -> dict:
    import blockers as _bl
    import health as _h
    from heartbeat import age_min, hb_path
    from ledger import item_key
    slug = role.slug
    q = view.current_queue(slug) or {}
    st = view.role_state(slug) or {}
    idle = view.is_idle(slug)
    # `hstatus` is the ledger's word (health's predicates take it); `status` is the contract's
    hstatus = st.get("state") or ("idle" if idle else "active")
    role_status = "wait" if hstatus == "waiting" else hstatus
    boundary = max(q.get("ts", ""), st.get("ts", ""))
    sub = st.get("sub", "")
    nb = q.get("next_blocked") or {}
    try:
        stale_nb = _bl.stale(spec, view, slug, q, live=False)
    except Exception:  # noqa: BLE001
        stale_nb = {}
    nxt = []
    for x in q.get("next") or []:
        k = item_key(x)
        b = next((v for kk, v in nb.items() if item_key(kk) == k), None)
        # stale: past its daily look (`expired`, still a blocker until re-checked) or cleared (`resolved`, the item is free)
        nxt.append({"item": x, "blocker": b, "stale": k in stale_nb or None,
                    "stale_kind": str(stale_nb[k]).split(":", 1)[0] if k in stale_nb else None})
    remote = is_remote(role, spec)
    alive, sc = (False, {}) if remote else _h.watcher_alive(spec.sid, slug)
    sess = session_state(role, rows, opencode_probe, spec.dir, spec)
    asks = list(q.get("asks") or [])
    mail = [m for m in view.msgs_to(slug, boundary)]
    # your reply to its asks since its last write: the asks stay recorded until its next turn takes them up
    answer = reply_answer([m for m in mail if m.get("by") == "user" and m.get("to") == slug], asks, now) if asks else None
    last = view.last_by.get(slug, "")
    hb = age_min(hb_path(spec.sid, slug))

    # can this role make progress? (the stalls measured 2026-10-08, in order of severity)
    reasons = []
    oc_question = None
    if not role.session:
        reasons.append("parked")
    else:
        if sess == "dead" and alive and role.ecosystem == "claude":
            # retired by the background service while idle; its detached watcher resumes it on work
            # (direct wake), so nothing is stuck and nothing is due from the maintainer
            reasons.append("dormant")
        elif sess == "dead" and not remote and _h.restart_lock_held(spec.sid, slug):
            # a restart or handoff has stopped the old session and not yet bound the new one (it holds the role's
            # restart lock throughout): nothing is dead and nothing is the maintainer's to do (measured 2026-11-27:
            # three handoffs each put a role in Needs you as dead-worker for a minute)
            reasons.append("restarting")
        elif sess == "dead":
            reasons.append("dead-worker")
        # A confirmed prompt can coexist with any live turn state, including idle tempo or
        # active subagents. Share the detector with standalone cards; raw blocked is not proof.
        e = claude_session(rows, role.session) if role.ecosystem == "claude" else None
        question = (role.ecosystem == "claude" and sess in ("blocked", "working", "idle")
                    and pending_question(e or {}, role.session))
        # OpenCode's question tool holds the turn open, so its server says busy while the question waits on you
        oc_question = opencode_question(role, sess, remote)
        question = question or oc_question is not None
        if question:
            reasons.append("blocked-on-question")
        elif sess == "blocked" and not ledger_explains_stop(hstatus, q):
            # Claude's own reading of a turn that ended sounding like it waits on you, with no prompt open. The ledger
            # is the role's record: a recorded wait, or a blocker on every next item, says why it stopped, and the role
            # reads by that instead (measured 2026-11-11: a role with both next items blocked upstream read
            # says-waiting in needs you). An answer it wants is a `queue --ask`, which needs you on its own
            reasons.append("blocked-says-waiting")
        # the quorum's own predicate; a session mid-turn (or on a question) arms its watcher at the
        # turn's end, and a dead worker is reported as dead-worker instead. As the quorum judges it, a dead
        # watcher whose role's next real work raises its own wake (lazy_rearm, nothing it would have woken
        # for) is dormant, not a need: it read `!` beside a running job (measured 2026-11-07, a local-ci wait)
        if not remote and sess != "dead" and \
                _h.watcher_dead(alive, hstatus, BETWEEN.get(sess)):
            reasons.append("watcher-dormant" if _h.watcher_dormant(spec, view, role, hstatus) else "watcher-dead")
        for x in q.get("next") or []:
            b = next((v for kk, v in nb.items() if item_key(kk) == item_key(x)), "")
            if b and _bl.kind(b) == "role" and _bl.takeable(spec, view, b):
                reasons.append("blocker-role-cannot-take")
                break
        # the quorum's own predicate, with blocker checks kept off the network (live=False)
        free, _ = _h.parked_free(spec, view, role, q, hstatus, sub, live=False)
        if free:
            reasons.append("parked-work")
        if asks or sub in USER_WAITS:
            reasons.append("waiting-on-you")
        if not q.get("active") and not q.get("next") and hstatus == "idle" and getattr(role, "fill", "") == "assigned" \
                and not view.queue(slug):
            # an assigned role with an empty queue and nothing offered: the next step is an offer. It stays in needs you
            # until dismissed, and a dismissal holds until the state changes. A fill=self role finds board work itself
            reasons.append("no-work")
        ctx = _ctx_restart(spec, role) if hstatus in ("idle", "waiting") and not remote else None
        if ctx is not None and (q.get("restart_ready") or ctx[0] == "auto"):
            # in `auto` any quiet boundary past the limit is a handover (no restart-ready needed): an attached client holds it
            if ctx[0] != "auto" and q.get("restart_ready"):
                reasons.append("handoff-pending")
            elif ctx is not None and ctx[1] and _client_holds(role, spec):
                # the quorum holds its automatic restart for an attached client (#150): detaching is the only step left
                reasons.append("restart-held")
        if hstatus == "active" and sess in ("idle", "dead"):
            # degenerate: the ledger says active, but no turn is running (health's turn-ended-active
            # wakes it; measured 2026-10-13: shoal-aux re-wrote active and stopped, again)
            reasons.append("stopped-active")
    ctx_k = None
    deferred = None
    if role.session and not remote:
        try:
            import context as _ctx
            t = _ctx.tokens(role)
            ctx_k = None if t is None else t // 1000
            if _ctx.over(spec, role) is not None:
                reasons.append("context-large")
            d = _ctx.deferral(spec, role, record=False)  # read only: the quorum records its end
            if d is not None:
                hours, cap_k = _ctx.defer_caps(spec, slug)
                deferred = {"until": d.get("until"), "why": _short(d.get("why"), 160), "set": d.get("set"),
                            "ends_by": _ctx._ts_add(d.get("set", ""), hours) or None, "cap_k": cap_k}
        except Exception:  # noqa: BLE001 - a read model never fails on an advisory
            pass
    wait_done = (not remote and role_status == "wait" and sub in CI_SUBS and job_ended(st.get("target") or "", slug, spec.sid))
    if wait_done and _client_holds(role, spec):
        reasons.append("wake-held")
    elif role.session and not remote:
        try:
            from ledger_watch import current_hold
            if current_hold(sc, alive).get("attached"):
                # its watcher holds new events for an attached client (the quorum pages it as wakes-held)
                reasons.append("wakes-held")
        except Exception:  # noqa: BLE001 - a read model never fails on a sidecar
            pass
    blocking = [r for r in reasons if r not in ("waiting-on-you", "parked", "dormant", "watcher-dormant", "context-large",
                                               "no-work", "handoff-pending", "restart-held")]
    words = (claude_says(claude_session(rows, role.session) or {}, role.session)
             if role.ecosystem == "claude" and "blocked-says-waiting" in reasons else "")
    prompt = (_h.claude_open_prompt(role.session)
              if role.ecosystem == "claude" and "blocked-on-question" in reasons else "")
    if role.ecosystem == "opencode" and "blocked-on-question" in reasons:
        prompt = oc_question or ""
    # its harness still says busy long after the role's last write put it to sleep: that is no running turn (a role ends
    # its turn on that write), so the row neither hides its asks nor reads working for it
    slept = sess_slept(sess, hstatus, boundary, now, "" if remote else turn_called(spec.sid, slug, sc))
    agent = agent_state(role, hstatus, sub, st, q, reasons, "idle" if slept else sess, wait_done, stale_nb, answer)
    if role.ecosystem == "claude" and sess == "blocked" and not {"blocked-says-waiting", "blocked-on-question"} & set(reasons):
        said = claude_says(claude_session(rows, role.session) or {}, role.session)
        if said:  # the words stay readable beside the ledger's reason, without making them a need
            agent["detail"] = _short(f"{agent['detail'] or ''}; its last turn: {said}".lstrip("; "), 160)
    needs_fp = needs_fingerprint(reasons, asks, words, boundary, prompt, agent["state"])
    ack = view.dismissals.get(slug)
    wanting = agent["group"] == "needs-you" or bool(set(reasons) & FAILURE_REASONS)
    dismissed = wanting and dismissed_now(ack, needs_fp, reasons, age_s(ack["ts"], now) if ack else None)
    return {
        "slug": slug, "tag": role.tag, "harness": role.ecosystem, "ecosystem": role.ecosystem,
        "model": role.model, "fill": role.fill, **({"account": role.account} if role.account else {}),
        "server": role.server or "", "host": _host_of(role, spec), "aux": bool(role.aux),
        "session_id": role.session or None,
        "status": role_status if role.session else "parked", "sub": sub or None,
        "status_age_s": age_s(boundary, now) if boundary else None,
        # when it last wrote its state or queue (UTC): the agents list counts its age up between reads (`shoal.updated`)
        "status_ts": boundary or None,
        "wait": ({"sub": sub, "target": st.get("target") or None, "holder": _short(st.get("holder"), 120) or None,
                  "rescan_utc": st.get("rescan_utc") or None, "blocked_on": st.get("blocked_on") or None}
                 if role_status == "wait" else None),
        "active": q.get("active") or None,
        "next": nxt,
        "last_done": ({"item": done[-1]["item"], "ts": done[-1]["ts"]} if (done := view.last_done(slug, 1)) else None),
        "blocker_stale": bool(stale_nb),
        "offers_open": len(view.queue(slug)),
        "mail_since_boundary": len(mail),
        "asks": [_short(a, 160) for a in asks],
        # asks the maintainer held to a time or deferred (`queue --hold-ask`): not open, so never Needs you; one held to a
        # time is open again then, one deferred (`until: maintainer`) waits for the maintainer to come back to it
        "asks_held": [{"ask": _short(h.get("ask"), 160), "until": h.get("until"), "id": ask_answers.ask_id(h.get("ask")),
                       "label": ask_answers.held_label(h)} for h in q.get("asks_held") or []],
        # each ask's id (ask_answers.ask_id of its full text): an answer names its ask by it, never by number alone
        "ask_ids": [ask_answers.ask_id(a) for a in asks],
        "answered": answer,
        "says": _short(words, 160),
        "wait_done": wait_done,
        "watcher": "remote" if remote else ("alive" if alive else ("none" if not sc else "dead")),
        "session": sess,
        # True while `session` says working but the role's sleep status is older than SLEPT_BUSY_GRACE_S (sess_slept)
        "session_stale": slept,
        "last_write_age_s": age_s(last, now) if last else None,
        "heartbeat_age_s": int(hb * 60) if hb is not None else None,
        "context_k": ctx_k,
        # an active handover deferral (`queue --defer-handover`): {until, why, set, ends_by (its time cap), cap_k}
        "handover_deferred": deferred,
        "can_progress": {"ok": not blocking, "reasons": reasons},
        "needs_you": agent["group"] == "needs-you" and not dismissed,
        "dismissed": dismissed,
        # the agents list's attention axis: a dismissed row keeps its group and state, shown apart until they change
        "agent": agent,
        "needs_fp": needs_fp,
        "view": [config.cli(), "view", spec.sid, slug],
    }


# ---- per shoal -------------------------------------------------------------------------

def tooling(spec: ShoalSpec) -> dict:
    sha = (spec.tooling or {}).get("sha", "")
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10, cwd=PKG)
        head = r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        head = ""
    return {"sha": sha[:12] or None, "head": head[:12] or None,
            "current": bool(sha and head and head.startswith(sha[:12]))}


# The feeder sets this: its tick must never wait on provider probes (az and gh, one subprocess per
# pending wait target). A refresh inside the tick once outlasted the token TTL, and every sidebar row
# lost its state for the duration (2026-10-14, 16:22 PDT). A stale cache is served while a background
# thread refreshes it.
BACKGROUND_CONDITIONS = False
_REFRESHING: set[str] = set()


def _refresh_conditions_async(spec: ShoalSpec, cache_dir: str) -> None:
    import threading
    if spec.sid in _REFRESHING:
        return
    _REFRESHING.add(spec.sid)

    def work() -> None:
        try:
            from ledger import Ledger, View
            led = Ledger(spec.sid, root=spec.ledger_dir, sync=False)
            _compute_conditions(spec, View(led, spec), cache_dir)
        except Exception:  # noqa: BLE001 - a failed refresh leaves the stale cache in place
            pass
        finally:
            _REFRESHING.discard(spec.sid)

    threading.Thread(target=work, daemon=True, name=f"conditions-{spec.sid}").start()


def conditions(spec: ShoalSpec, view, cache_dir: str, refresh: bool = False) -> dict:
    """The health quorum's live conditions, from its own `evaluate()` (the derivation, not a copy).
    It probes providers (gh) and the harnesses, so the result is cached per shoal for
    CONDITIONS_TTL_S and never computed on a keystroke path. Ladder step and age arrive with the
    `health_condition` telemetry event; until then this section carries instances only."""
    path = os.path.join(cache_dir, "ui-conditions.json")
    cached = None
    try:
        cached = json.load(open(path))
        a = age_s(cached.get("ts", ""))
        if not refresh and a is not None and a < CONDITIONS_TTL_S:
            cached["age_s"] = age_s(cached["ts"])
            return cached
    except (OSError, ValueError):
        pass
    if BACKGROUND_CONDITIONS and not refresh:
        _refresh_conditions_async(spec, cache_dir)
        if cached is not None:
            cached["age_s"] = age_s(cached.get("ts", "")) or 0
            return cached
        return {"source": "health-dry-run", "ts": "", "age_s": 0, "open": [], "pending": True}
    return _compute_conditions(spec, view, cache_dir)


def _compute_conditions(spec: ShoalSpec, view, cache_dir: str) -> dict:
    path = os.path.join(cache_dir, "ui-conditions.json")
    import health as _h
    try:
        inst = _h.evaluate(spec, view, _h.claude_busy())
    except Exception as exc:  # noqa: BLE001
        return {"source": "health-dry-run", "ts": iso(), "age_s": 0, "open": [], "error": _short(exc, 200)}
    out = {"source": "health-dry-run", "ts": iso(), "age_s": 0,
           "open": [{"slug": c["slug"], "condition": c["condition"], "since": c.get("since"),
                     "detail": _short(c.get("detail"), 200)} for c in inst]}
    try:
        os.makedirs(cache_dir, exist_ok=True)
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(out, fh)
        os.replace(tmp, path)
    except OSError:
        pass
    return out


def merge_remote(spec, roles: list[dict]) -> None:
    """Live state for roles on other hosts: their harness liveness and sidecars are readable only there,
    so a host with a route pulls that host's own rows (`ui status --rows-only`, cached 30 s) and takes
    their live fields (routes.LIVE_FIELDS). Each merged row gets `remote_status` {ok, age_s, stale}; a row
    whose host has no route keeps `session: remote`."""
    import routes
    by_host: dict[str, list[dict]] = {}
    for x in roles:
        if x.get("session") == "remote" and x.get("session_id"):
            by_host.setdefault(x["host"], []).append(x)
    for host, xs in by_host.items():
        if routes.route(host) is None:
            continue
        got, meta = routes.remote_rows(host, spec.sid)
        for x in xs:
            g = got.get(x["slug"])
            x["remote_status"] = dict(meta, found=g is not None)
            if g is None or g.get("session_id") != x.get("session_id"):
                continue  # a row for another incarnation is not this one's liveness
            for f in routes.LIVE_FIELDS:
                if f in g:
                    x[f] = g[f]


def shoal_doc(spec_path: str, rows: list[dict], with_conditions: bool = False, pull: bool = False,
              opencode_probe: bool = True, refresh_conditions: bool = False, rows_only: bool = False,
              remote: bool = True) -> dict:
    import health as _h
    from ledger import Ledger, View
    spec = ShoalSpec.load(spec_path)
    now = utcnow()
    led = Ledger(spec.sid, root=spec.ledger_dir or None, sync=pull)
    if pull:
        led.pull()
    if not led.exists():
        return {"id": spec.sid, "spec": spec_path, "error": f"no ledger at {led.ldir}"}
    view = View(led, spec)
    roles = [role_row(spec, view, r, rows, now, opencode_probe) for r in spec.roles]
    if rows_only:
        # what another host's viewer pulls over its route: this host's own roles, nothing else
        return {"id": spec.sid, "roles": [x for x in roles if x["session"] != "remote"]}
    if remote:
        merge_remote(spec, roles)
    pages = [m for m in view.msgs if m.get("to") == "user" and m.get("kind") == "health"
             and (age_s(m.get("ts", ""), now) if age_s(m.get("ts", ""), now) is not None else 10**9)
             < PAGE_WINDOW_H * 3600]
    off, frz = view.user_offline(), view.freeze()

    def proxy_names(m: dict | None) -> list[str]:
        here = config.server()
        return [str(p["label"]) + ("" if not p.get("host") or p["host"] == here else f"@{p['host']}")
                for p in ((m or {}).get("proxy") or []) if isinstance(p, dict) and p.get("label")]
    doc = {
        "id": spec.sid, "spec": spec_path, "incarnation": spec.incarnation,
        "gen": f"r{spec.incarnation + 1}", "retired": bool(spec.retired_utc), "dir": spec.dir,
        "mode": {"offline": bool(off), "autonomous": view.autonomous() is not None, "offline_until": (off or {}).get("until"),
                 # the operator seats recorded with the mode (`offline on --proxy`), as <label> or <label>@<host>
                 "offline_proxy": proxy_names(off),
                 "freeze": bool(frz), "limit_until": limit_until(spec.sid)},
        "pages_24h": len(pages),
        "last_page": _short(pages[-1].get("text"), 160) if pages else None,
        "asks_open": sum(len(r["asks"]) for r in roles),
        "needs_you": sum(1 for r in roles if r["needs_you"]),
        "stalled": sum(1 for r in roles if not r["can_progress"]["ok"] and r["session_id"]),
        "violations": len(view.violations), "contested": len(view.contested),
        "tooling": tooling(spec),
        "features": sorted((spec.features or {}).keys()),
        "home": spec.home or "",
        "this_host": config.server(),
        "multi_host": len({r["host"] for r in roles}) > 1,
        # beats are written only while a shoal's roles span hosts: a single-host shoal's last beat is a leftover
        # (it read as a day-old fault on another host's view, 2026-10-21), so it reports none
        "hosts": host_beats_doc(spec, led, now) if len({r["host"] for r in roles}) > 1 else {},
        "roles": roles,
    }
    if with_conditions:
        doc["conditions"] = conditions(spec, view, state_dir(spec.sid), refresh_conditions)
    return doc


def _host_of(role, spec) -> str:
    from roles import host_of
    return host_of(role, spec) or config.server()


def host_beats_doc(spec, led, now) -> dict:
    """{host: {"last_beat": ts, "age_s": n}} from the ledger's host-beat events (multi-host liveness)."""
    out: dict = {}
    try:
        for e in led.events():
            if e.get("type") == "system" and e.get("kind") == "host-beat" and e.get("host"):
                if e.get("ts", "") > out.get(e["host"], {}).get("last_beat", ""):
                    out[e["host"]] = {"last_beat": e["ts"], "age_s": age_s(e["ts"], now)}
    except Exception:  # noqa: BLE001 - a view never fails on liveness annotations
        pass
    return out


def status(ids: list[str] | None = None, root: str = "", include_retired: bool = False,
           with_conditions: bool = False, pull: bool = False, opencode_probe: bool = True,
           refresh_conditions: bool = False, rows_only: bool = False) -> dict:
    from backends import agents_memo
    with agents_memo():  # one `claude agents` listing per kind for the whole pass (backends._AGENTS_MEMO)
        return _status(ids, root, include_retired, with_conditions, pull, opencode_probe, refresh_conditions, rows_only)


def _status(ids, root, include_retired, with_conditions, pull, opencode_probe, refresh_conditions, rows_only) -> dict:
    import socket
    rows = claude_rows()
    shoals = []
    for p in discover_all(root, ids, include_retired):
        try:
            # rows_only is another host's pull: never pull further hosts from it (no ssh ping-pong)
            shoals.append(shoal_doc(p, rows, with_conditions, pull, opencode_probe, refresh_conditions,
                                    rows_only=rows_only, remote=not rows_only))
        except Exception as exc:  # noqa: BLE001 - one broken spec never hides the others
            shoals.append({"id": os.path.basename(os.path.dirname(p)), "spec": p, "error": _short(exc, 200)})
    if rows_only:
        return {"v": CONTRACT_V, "host": socket.gethostname(), "ts": iso(), "shoals": shoals}
    import subscription_usage
    return {"v": CONTRACT_V, "host": socket.gethostname(), "ts": iso(), "shoals": shoals,
            "usage": subscription_usage.snapshot(usage_providers())}


# ---- shared cache: one status computation per host, many readers -----------------------

CACHE_MAX_AGE_S = 45
# the row keys this code reads from the cache: bumped with any rename, so a cache an older feeder wrote is recomputed, not
# read (measured 2026-11-11: between a checkout's pull and the feeder's restart, role cards read rows without `status`)
CACHE_SCHEMA = 2


def cache_path() -> str:
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return os.path.join(base, f"shoal-ui-{os.getuid()}", "status.json")


def write_cache(doc: dict) -> None:
    p = cache_path()
    config.guard_write(p)
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        tmp = p + f".{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(dict(doc, cache_schema=CACHE_SCHEMA), fh, default=str)
        os.replace(tmp, p)
    except OSError:
        pass


def cache_stamp() -> int:
    """When the status cache was last written (its mtime, ns; 0 without one): a card compares it to refresh on a rebuild."""
    try:
        return os.stat(cache_path()).st_mtime_ns
    except OSError:
        return 0


def read_cache(max_age_s: float = CACHE_MAX_AGE_S) -> dict | None:
    """The all-shoal document the feeder last wrote when it is fresh, else None. Never computes:
    readers that must not probe (the graph feed) fall back on their own."""
    try:
        d = json.load(open(cache_path()))
        a = age_s(d.get("ts", ""))
        if d.get("v") == CONTRACT_V and d.get("cache_schema") == CACHE_SCHEMA and a is not None and a <= max_age_s:
            return d
    except (OSError, ValueError, AttributeError):
        pass
    return None


def cached_status(ids: list[str] | None = None, max_age_s: float = CACHE_MAX_AGE_S, force: bool = False) -> dict:
    """The all-shoal document the feeder last wrote, when fresh; else computed (and cached). Role
    cards, the overview and the status line read this, so N panes cost one computation per tick,
    not N. Filtered to `ids` after reading."""
    doc = None if force else read_cache(max_age_s)
    if doc is None:
        doc = status(None)
        write_cache(doc)
    if ids:
        doc = dict(doc, shoals=[s for s in doc["shoals"] if s.get("id") in ids])
    return doc


# ---- freshness: whether what a view shows is live yet -----------------------------------------

# A status read longer ago than this is not live. Readers take the status cache up to CACHE_MAX_AGE_S old and a feed
# file or a summary adds its own interval, so a live chain stays well under it; a writer that stopped (a host that
# slept, a feed unit that is down) passes it.
STALE_AFTER_S = 90
# why a status is not live, as feeds and card labels name it (the Herdr app's views say the same words)
STALE_REASONS = {
    "old": "read longer ago than the feed's limit: its writer has not written since",
    "unread": "runs on another host whose live state has not been read yet",
    "host-old": "runs on another host that did not answer the last read",
    "starting": "its card has not read the status yet",
}


def row_stale(row: dict) -> str:
    """Why one role row's live state (its session, its watcher, its agent group) is not current, or "" when it is.
    Only a role on another host can be behind: its live fields come from that host (`merge_remote`). `unread`: its row
    was built without them (no read yet, as the graph's own rows before the UI feeder's first status); `host-old`: the
    last read failed and the row holds an older one. A host with no route is never read, so it is not behind either."""
    rs = row.get("remote_status")
    if isinstance(rs, dict) and rs.get("stale"):
        return "host-old"
    if row.get("session") == "remote" and not rs:
        import routes
        if routes.route(str(row.get("host") or "")) is not None:
            return "unread"
    return ""


def freshness(as_of: float, now: float, reasons=()) -> dict:
    """The freshness block a UI feed carries: when the status it shows was read (`as_of`, the oldest source), its age
    then, the age past which a reader shows it as stale (`stale_after_s`), and whether it is stale already, with why
    (`reasons`, from STALE_REASONS). A reader that keeps the doc applies `is_stale` with its own clock."""
    age = max(0, int(now - as_of))
    rs = list(dict.fromkeys(str(r) for r in reasons if r))
    if age > STALE_AFTER_S and "old" not in rs:
        rs.insert(0, "old")
    return {"as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(as_of)), "age_s": age,
            "stale_after_s": STALE_AFTER_S, "stale": bool(rs), "reasons": rs}


def is_stale(fresh: dict | None, now: float | None = None) -> bool:
    """The one reader rule: stale when the feed said so, or when its `as_of` is older than its `stale_after_s` now.
    A doc without the block (an older feed) is not judged."""
    if not isinstance(fresh, dict):
        return False
    if fresh.get("stale"):
        return True
    a = age_s(str(fresh.get("as_of") or ""),
              datetime.datetime.fromtimestamp(now, datetime.timezone.utc) if now is not None else None)
    return a is not None and a > int(fresh.get("stale_after_s") or STALE_AFTER_S)


# ---- a card's own faster read: your answer before the status shows it -------------------------

# why a card shows a row ahead of the status it read (its `shoal.stale` label; the agents list greys the row): you
# answered (a reply sent, or the session's open question closed with its turn running again), or its session runs again
CARD_AHEAD = {"answered": "you answered; the status is catching up",
              "resumed": "its session is running again; the status is catching up"}
STALE_REASONS.update(CARD_AHEAD)


def _reply_path(sid: str, slug: str) -> str:
    return os.path.join(state_dir(sid), f"reply-{slug}.json")


def note_reply(sid: str, slug: str, ev: dict) -> None:
    """Record, on this host, that you just wrote to a role (`shoal msg --by user`): {ts, id, wake, asks}. A card here
    reads it on its next refresh, so the row says you answered before the status is rebuilt (the ledger event is the
    record; this is a hint next to it, under the shoal's state dir like its wake files)."""
    try:
        os.makedirs(state_dir(sid), exist_ok=True)
        p = _reply_path(sid, slug)
        tmp = p + f".{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump({"ts": ev.get("ts"), "id": ev.get("id"), "wake": bool(ev.get("wake")),
                       "asks": reply_asks(ev.get("text", "")),
                       # the asks it names as it names them (number, id, opening words): a card matches them to the
                       # role's asks by id or words, as the role does, so a reordered ask is not counted answered
                       "refs": [[r["n"], r["id"], r["lead"]] for r in ask_answers.parse(ev.get("text", ""))]}, fh)
        os.replace(tmp, p)
    except OSError:
        pass


def read_reply(sid: str, slug: str) -> dict | None:
    """Your last reply to a role as `note_reply` kept it on this host, or None."""
    try:
        d = json.load(open(_reply_path(sid, slug)))
        return d if isinstance(d, dict) and d.get("ts") else None
    except (OSError, ValueError):
        return None


def live_turn(sid: str, slug: str, spec_path: str = "") -> dict | None:
    """{session, prompt, t}: a role's session read now (`t`, epoch), for a role whose session runs on this host: Claude
    from the listing every card on the host shares (`claude_rows_cached`, at most ROWS_MAX_AGE_S old) with its open
    question from the transcript, Codex and Muse from their own turn lock (`session_state`). None for a role on another
    host, a parked one, or when it cannot be read."""
    from backends import agents_memo
    from roles import find_spec, is_local
    try:
        spec = ShoalSpec.load(find_spec(sid, spec_path))
        role = spec.role(slug)
        if role is None or not role.session or not is_local(role, spec):
            return None
        if role.ecosystem != "claude":
            t = time.time()
            return {"session": session_state(role, [], False, spec.dir, spec), "prompt": False, "t": t}
        t, rows = claude_rows_cached()
        if not rows:
            return None
        with agents_memo({(True, None): rows}):  # the transcript lookup reuses that listing
            sess = claude_turn(e) if (e := claude_session(rows, role.session)) else "unknown"
            prompt = sess in ("blocked", "working", "idle") and pending_question(e or {}, role.session)
        return {"session": sess, "prompt": bool(prompt), "t": t}
    except Exception:  # noqa: BLE001 - a card never fails on its faster read
        return None


def _epoch(ts: str) -> float | None:
    try:
        return datetime.datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


# How much earlier than its status time (`as_of`) a row's live fields may have been read: a status pass lists the
# sessions before it builds the rows, a role on another host was listed there before the pull returned, and the
# Claude service writes a session's turn state a few seconds after it changes. A row read before your answer then
# came back as asking after it (measured 2026-11-26: a question answered at 19:42:31Z, whose service state was next
# written at 19:42:39Z, chimed back into Needs you on the following rebuild).
READ_LAG_S = 10


def row_read_at(row: dict) -> float | None:
    """When a status row's live fields (session, question, group) were read at the latest, as an epoch: its status
    time, less the age of its host's pull for a role on another host (`remote_status.age_s`), less READ_LAG_S. None
    without a status time."""
    as_of = _epoch(row.get("as_of") or "")
    if as_of is None:
        return None
    rs = row.get("remote_status")
    age = rs.get("age_s") if isinstance(rs, dict) else None
    return as_of - (age if isinstance(age, (int, float)) and age > 0 else 0) - READ_LAG_S


def card_view(row: dict, reply: dict | None = None, live: dict | None = None) -> tuple[dict, str]:
    """(row, why) a card shows: the status row (`as_of`: when the status it came from was read), or, while that row
    still says the role needs your answer, what the card knows sooner, with why (CARD_AHEAD): your reply newer than
    the row's read (`reply`, `read_reply`) moves it to waiting, `answered`; its session running again, newer than the
    row's read (`live`: `live_turn`, or the client attached under the card reporting a turn) moves it to working,
    `answered` when its open question closed and `resumed` otherwise. The row's read is `row_read_at`, so a row read
    before your answer never brings the question back. Never the other way: a new ask, or a question still open, is
    the status's to show, and it shows it as asked."""
    agent = row.get("agent") if isinstance(row.get("agent"), dict) else {}
    as_of = row_read_at(row)
    if agent.get("group") != "needs-you" or agent.get("state") not in ("asked", "question") or as_of is None:
        return row, ""
    reasons = list((row.get("can_progress") or {}).get("reasons") or [])
    asks = list(row.get("asks") or [])
    first = f"; {asks[0]}" if asks else ""
    if live and live.get("session") == "working" and not live.get("prompt") and float(live.get("t") or 0) > as_of:
        closed = "blocked-on-question" in reasons
        why = "answered" if closed else "resumed"
        return dict(row, session="working", needs_you=False,
                    can_progress=dict(row.get("can_progress") or {}, reasons=[x for x in reasons if x != "blocked-on-question"]),
                    agent={"group": "working", "state": "answered" if closed else "working",
                           "detail": ("you answered its question and its turn runs again" if closed
                                      else "its session runs again") + first}), why
    t = _epoch((reply or {}).get("ts") or "")
    if t is not None and t > as_of and not set(reasons) & ANSWER_HOLDS:
        refs = [x for x in (reply or {}).get("refs") or [] if isinstance(x, list) and len(x) == 3]
        if not refs:  # a hint written before refs: the numbers it named
            refs = [[n, "", ""] for n in (reply or {}).get("asks") or [] if isinstance(n, int)]
        text = "\n".join(f"re ask {n}" + (f" [{i}]" if i else "") + (f' "{q}"' if q else "") + ":" for n, i, q in refs)
        msg = {"ts": reply["ts"], "wake": reply.get("wake"), "text": text}
        ans = reply_answer([msg], asks or ["(a question)"], None, row.get("ask_ids"))
        if ans and not ans["partial"]:
            return dict(row, needs_you=False, answered=ans,
                        agent={"group": "waiting", "state": "answered",
                               "detail": "you answered: its next turn takes your reply up" + first}), "answered"
    return row, ""


def claim_asof(ts: str) -> bool:
    """Whether this card is the one on this host to label the status's `ts` (`shoal.asof`, the agents list's header
    reads it): the first card to see a newer status takes it, so one label is written per host per rebuild, not one per
    card (each label written redraws the app)."""
    import fcntl
    if not ts:
        return False
    p = os.path.join(os.path.dirname(cache_path()), "asof-claim")
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        with open(p + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                last = open(p).read().strip()
            except OSError:
                last = ""
            if ts <= last:
                return False
            with open(p, "w") as fh:
                fh.write(ts + "\n")
            return True
    except OSError:
        return False


# ---- rendering -------------------------------------------------------------------------

def _age(s: int | None) -> str:
    if s is None:
        return "-"
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.1f}d"


def limit_until(sid: str) -> str:
    """The account usage limit's reset while it is in force (health holds Claude wakes until then)."""
    import health as _h
    return _h.limit_until_sid(sid)


CI_SUBS = ("local-ci", "remote-ci", "research-proto", "research-window")  # waits on a run (CI, research), or its window


def working_wait(r: dict) -> bool:
    """The role waits on something running for it (a job, a CI build), not on the maintainer, even
    when it also has a question out. A job that has ended is not running: the role has yet to take it up."""
    return r.get("status") == "wait" and r.get("sub") in CI_SUBS and not r.get("wait_done")


def job_ended(target: str, slug: str, sid: str) -> bool:
    """True when a `job:` or `time:` wait target has ended, the same check health's `wait-resolved` makes, and local.
    Other kinds take the network or a provider, so a status read leaves them to health."""
    if not str(target or "").startswith(("job:", "time:")):
        return False
    try:
        import providers
        return providers.resolve(target, slug, sid)[0] is False
    except Exception:  # noqa: BLE001 - a read model never fails on an advisory
        return False


def status_label(r: dict) -> str:
    """The one-word status a sidebar shows: DEAD, QUESTION (a prompt is open), NOWATCH, ACTIVE?,
    IDLE? (idle on free work), wait:<sub>, blocked:<kind>, else the ledger status."""
    reasons = r["can_progress"]["reasons"]
    if "dead-worker" in reasons:
        return "DEAD"
    if "restarting" in reasons:
        return "RESTARTING"
    if "dormant" in reasons:
        return "DORMANT"
    if working_wait(r):
        # waiting on its own job or CI: the work runs on, so the wait is the status and an open
        # question shows as attention (measured 2026-10-13: a role on a running job read QUESTION)
        return f"wait:{r['sub']}"
    if "blocked-on-question" in reasons:
        return "QUESTION"
    # a session that only reports itself blocked (no prompt open) keeps its ledger status: the ledger is
    # the protocol's record, and the self-report goes stale once the thing it waited for lands
    # (it-architect, 2026-10-13: idle in the ledger, BLOCKED in the viewer for a permission already added);
    # the self-report stays visible as attention
    if "watcher-dead" in reasons:
        return "NOWATCH"
    if "stopped-active" in reasons:
        return "ACTIVE?"
    if "parked-work" in reasons:
        return f"{r['status'].upper()}?"
    if r["status"] == "wait" and r["sub"]:
        return f"wait:{r['sub']}"
    nxt = r.get("next") or []
    if r["status"] == "idle" and nxt and all(n["blocker"] and not n["stale"] for n in nxt):
        # idle with every queued item behind a live blocker reads as blocked, by the blockers' kind
        # (it-upstream-issues-coordination, 2026-10-12: both next items waiting on upstream PRs)
        import blockers as _bl
        kinds = sorted({_bl.kind(n["blocker"]) for n in nxt})
        if kinds == ["run"]:  # every next item waits on its own run: nothing blocks it
            return "wait:run"
        return "blocked:" + (kinds[0] if len(kinds) == 1 else "mixed")
    return r["status"]


RED, ORANGE, GREEN, RESET = "\x1b[38;2;243;139;168m", "\x1b[38;2;250;179;135m", "\x1b[38;2;166;227;161m", "\x1b[0m"


def state_color(value: str) -> str:
    """The ANSI color for a status or session value: red when blocked or dead, orange when waiting or
    idle, green when active or working (the maintainer's scheme, 2026-10-12)."""
    v = (value or "").split()[0] if value else ""
    if v in ("DEAD", "QUESTION", "BLOCKED", "NOWATCH", "blocked", "dead") or v.startswith("blocked:"):
        return RED
    if v.startswith("wait") or v in ("idle", "IDLE?", "WAIT?") or v.endswith("?"):
        return ORANGE
    if v in ("active", "working"):
        return GREEN
    return ""


def use_color() -> bool:
    return os.environ.get("SHOAL_UI_COLOR") == "1" or (sys.stdout.isatty() and os.environ.get("NO_COLOR") is None)


ATTENTION = {"blocked-on-question": "question for you",
             "blocked-says-waiting": "says it waits on you (no prompt: reply by message or mail)",
             "stopped-active": "says active, but its turn ended (health wakes it; pages if it repeats)",
             "waiting-on-you": "waiting on you",
             "dead-worker": "session dead", "watcher-dead": "watcher dead",
             "watcher-dormant": "watcher stopped; its next work wakes it", "parked-work": "free next items it could start",
             "blocker-role-cannot-take": "blocker cannot move",
             "context-large": "context past its limit (hand over to a fresh session at a quiet boundary)"}


def term_width(default: int = 120) -> int:
    """The terminal's width even when stdout is a pipe (the status popup pipes into a pager): COLUMNS,
    else whichever of stderr, stdin or stdout is a terminal, else `default`."""
    if os.environ.get("COLUMNS", "").isdigit():
        return int(os.environ["COLUMNS"])
    for fd in (2, 0, 1):
        try:
            return os.get_terminal_size(fd).columns
        except OSError:
            continue
    return default


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else (s[: max(n - 3, 1)] + "..." if n > 3 else s[:n])


def ascii_table(headers: list[str], rows: list[list[str]], width: int, flex: tuple[int, ...] = (),
                paint: dict | None = None) -> str:
    """A plain-ASCII boxed table fitted to `width`: columns take their natural width, and when the
    table is too wide the `flex` columns (widest first) are clipped with `...`, never below 6; only
    when they are all at 6 do the other columns give way."""
    w = [max([len(h)] + [len(str(r[i])) for r in rows]) for i, h in enumerate(headers)]
    over = sum(w) + 3 * len(w) + 1 - width
    while over > 0:
        cand = [i for i in (flex or range(len(w))) if w[i] > 6] or [i for i in range(len(w)) if w[i] > 6]
        if not cand:
            break
        i = max(cand, key=lambda k: w[k])
        cut = min(over, w[i] - 6, max(1, w[i] // 4))
        w[i] -= cut
        over -= cut
    rule = "+" + "+".join("-" * (x + 2) for x in w) + "+"
    def cell(i: int, c, row) -> str:
        s = _clip(str(c), w[i]).ljust(w[i])
        fn = (paint or {}).get(i) if row is not None else None
        code = fn(str(c), row) if fn else ""
        return f"{code}{s}{RESET}" if code else s  # color after padding, so widths stay exact

    line = lambda cells, row=None: "| " + " | ".join(cell(i, c, row) for i, c in enumerate(cells)) + " |"  # noqa: E731
    return "\n".join([rule, line(headers), rule] + [line(r, r) for r in rows] + [rule])


def render_text(doc: dict, width: int = 0, usage: bool = True) -> str:
    """Per shoal: a summary line, one table row per role, then open health conditions as a table. `usage`: the
    subscription meters first (a shoal's overview leaves them to the app's Usage tab, which keeps it about the shoal)."""
    width = width or term_width()
    import subscription_usage
    meters = subscription_usage.render(doc.get("usage") or {}, color=use_color(), width=width) if usage else ""
    out = [meters, ""] if meters else []
    for s in doc["shoals"]:
        if s.get("error"):
            out.append(f"{s['id']}: ERROR {s['error']}")
            continue
        m = s["mode"]
        head = [s["id"], f"gen {s['gen']}"] + [x for x, on in ((offline_word(m), m["offline"]), ("FREEZE", m["freeze"])) if on]
        if m.get("offline_proxy"):
            head.append("proxy " + ", ".join(m["offline_proxy"]))
        if s.get("multi_host") or s.get("home"):
            here = s.get("this_host", "")
            hosts = sorted({r["host"] for r in s["roles"]} | ({s["home"]} if s.get("home") else set()))
            beat = lambda h: ("" if h == here or h not in s.get("hosts", {})  # noqa: E731
                              else f" beat {_age(s['hosts'][h].get('age_s'))} ago")
            head.append(f"home {s.get('home') or here}")
            if s.get("multi_host"):
                head.append("hosts " + ", ".join(f"{h}{' (here)' if h == here else ''}{beat(h)}" for h in hosts))
        if m.get("limit_until"):
            head.append(f"LIMITED until {m['limit_until'][11:16]}Z")  # the account usage limit: wakes are held
        if not s["tooling"]["current"]:
            head.append(f"tooling {s['tooling']['sha']} != head {s['tooling']['head']}")
        out.append("  ".join(head))
        out.append(f"needs you: {s['needs_you']}   stalled: {s['stalled']}   open asks: {s['asks_open']}   "
                   f"pages (24h): {s['pages_24h']}")
        if s.get("no_card"):  # live roles the Herdr app does not show: they work, and ask, where nobody looks
            line = s["no_card"]["line"] + "  (run it where the app runs, or click the count in its status bar)"
            out.append(f"{ORANGE}{line}{RESET}" if use_color() else line)
        rows = []
        for r in s["roles"]:  # parked roles (no session) still show: a held lane must read as held, not vanish
            att = [ATTENTION.get(x, x) for x in r["can_progress"]["reasons"] if x not in ("parked", "waiting-on-you")
                   or (x == "waiting-on-you" and not {"blocked-on-question", "blocked-says-waiting"}
                       & set(r["can_progress"]["reasons"]))]
            if r["asks"]:
                att.append(f"{len(r['asks'])} ask{'s' if len(r['asks']) > 1 else ''}")
            if r["offers_open"]:
                att.append(f"{r['offers_open']} offer{'s' if r['offers_open'] > 1 else ''}")
            nx = ", ".join(n["item"] + ("[B]" if n["blocker"] else "") + ("!" if n["stale"] else "") for n in r["next"])
            rows.append([r["slug"], r["harness"], status_label(r), r["session"], r["active"] or "-", nx or "-",
                         _age(r["last_write_age_s"]), ", ".join(att) or "-"])
        heads = ["role", "ecosystem", "status", "session", "active", "next", "last write", "attention"]
        # each role's asks by their first line, under the table: Needs you for asks always shows what to answer
        ask_rows = [f"  {r['slug']} ask [{i}]: {ask_answers.first_line(a, 140)}" for r in s["roles"]
                    for i, a in enumerate(r["asks"], 1)]
        ask_rows += [f"  {r['slug']} {h.get('label') or 'held'} [h{j}]: {ask_answers.first_line(h.get('ask'), 140)}"
                     for r in s["roles"] for j, h in enumerate(r.get("asks_held") or [], 1)]
        mh = bool(s.get("multi_host"))  # multi-host: a host column after the role (the role rows stay 8 wide)
        hosts_ = [r["host"] for r in s["roles"]]
        wide_h = heads[:1] + ["host"] + heads[1:] if mh else heads
        wide_r = [row[:1] + [h] + row[1:] for row, h in zip(rows, hosts_)] if mh else rows
        o = 1 if mh else 0
        natural = sum(max([len(h)] + [len(str(r[i])) for r in wide_r]) for i, h in enumerate(wide_h)) + 3 * len(wide_h) + 1
        sc = lambda v, row: state_color(v)  # noqa: E731
        pt = {2 + o: sc, 3 + o: sc} if use_color() else None
        if natural <= width or width >= 110:
            out.append(ascii_table(wide_h, wide_r, width, flex=(4 + o, 5 + o, 7 + o), paint=pt))
        else:  # a narrow terminal: status and work as two tables rather than one unreadable one
            nh = ["role"] + (["host"] if mh else []) + ["ecosystem", "status", "last write", "attention"]
            nr = [[r[0]] + ([h] if mh else []) + [r[1], r[2], r[6], r[7]] for r, h in zip(rows, hosts_)]
            out.append(ascii_table(nh, nr, width, flex=(4 + o, 0),
                                   paint={2 + o: sc} if pt else None))
            busy = [[r[0], r[4], r[5]] for r in rows if r[4] != "-" or r[5] != "-"]
            if busy:
                out.append(ascii_table(["role", "active", "next"], busy, width, flex=(2, 1, 0)))
        if ask_rows:
            out.append("asks (open ones are yours to answer; held ones wait for you or their time):")
            out += ask_rows
        conds = (s.get("conditions") or {}).get("open", [])
        if conds:
            out.append("open health conditions:")
            out.append(ascii_table(["role", "condition", "detail"],
                                   [[c["slug"], c["condition"], " ".join(str(c["detail"]).split())] for c in conds],
                                   width, flex=(2,)))
        out.append("next: [B] has a recorded blocker, ! that blocker is stale.   last write: the role's newest ledger line.")
        out.append("")
    return "\n".join(out).rstrip("\n")


LINE_WIDTH = 80  # columns the tab bar showed for the command segment (measured 2026-10-19: it clipped near 80)


def offline_word(mode: dict) -> str:
    """The offline mode's name on a screen, by its level."""
    return "AUTONOMOUS" if mode.get("autonomous") else "OFFLINE"


def _shoal_bits(s: dict) -> list[str]:
    m = s["mode"]
    bits = [f"{s['needs_you']}!" if s["needs_you"] else "ok"]
    if s["stalled"]:
        bits.append(f"{s['stalled']} stalled")
    if s["asks_open"]:
        bits.append(f"{s['asks_open']} asks")
    if m["offline"]:
        bits.append("AUTO" if m.get("autonomous") else "OFF")
    if m["freeze"]:
        bits.append("FRZ")
    if m.get("limit_until"):
        bits.append(f"LIMIT {m['limit_until'][11:16]}Z")
    return bits


def render_line(doc: dict, width: int = 0) -> str:
    """One line for a tab bar: each shoal's needs-you / stalled / asks and mode flags, then the usage
    quick view. With `width` (the tab bar clips a command segment, so the usage numbers of a provider
    cut off the end were simply not shown) it picks the richest form that fits, in order: every shoal
    with usage in full; only the shoals that need attention, usage in full; those shoals with compact
    usage; just a count of them with compact usage. Quiet shoals are not worth the room: usage first."""
    import re
    import subscription_usage
    full, flagged, short = [], [], []
    for s in doc["shoals"]:
        tag = re.sub(r"-[0-9]{8}-[0-9]{6}$", "", s["id"])
        if s.get("error"):
            part = f"{s['id'][:18]} ERR"
            full.append(part)
            flagged.append(part)
            short.append("ERR")
            continue
        bits = _shoal_bits(s)
        part = f"{tag}: {' '.join(bits)}"
        full.append(part)
        if bits != ["ok"]:
            flagged.append(part)
            short.append(f"{tag[:6]}: {' '.join(bits)}")
    meters = subscription_usage.apart(doc.get("usage") or {}, ui_config().get("usage_scoped") in (True, "on"))
    usage, compact = subscription_usage.summary(meters), subscription_usage.summary(meters, compact=True)

    def join(parts, u):
        return " | ".join([*parts, *([u] if u else [])]) or "no shoals"

    options = [join(full, usage), join(flagged, usage), join(flagged, compact), join(short[:1], compact) if short else compact or "ok"]
    if not width:
        return options[0]
    for o in options:
        if len(o) <= width:
            return o
    return options[-1][:width]


def add_args(p) -> None:
    p.add_argument("--shoal", dest="ids", action="append", default=[], help="a shoal id (repeatable); default all")
    p.add_argument("--all", action="store_true", help="every non-retired shoal in the ledger clone (the default)")
    p.add_argument("--include-retired", action="store_true")
    p.add_argument("--ledger-root", default="", help="ledger clone root (default: host config)")
    p.add_argument("--no-opencode-probe", action="store_true", help="skip the per-role OpenChamber status call")
    p.add_argument("--width", type=int, default=0, help="text table width (default: the terminal's)")


def cmd_status(a) -> int:
    doc = status(a.ids or None, a.ledger_root, a.include_retired, a.conditions, a.pull,
                 not a.no_opencode_probe, getattr(a, "refresh_conditions", False),
                 rows_only=getattr(a, "rows_only", False))
    if getattr(a, "rows_only", False):
        print(json.dumps(doc, default=str))
        return 0
    import ui_app
    ui_app.note_no_card(doc)
    print(json.dumps(doc, indent=1, default=str) if a.json else render_text(doc, getattr(a, "width", 0)))
    return 0 if not any(s.get("error") for s in doc["shoals"]) else 1


def cmd_line(a) -> int:
    width = a.width or int(ui_config().get("line_width") or LINE_WIDTH)
    print(render_line(cached_status(a.ids or None) if not a.ledger_root else
                      status(a.ids or None, a.ledger_root, False, False, False, False), width))
    return 0


# ---- quiet check: prove that viewing woke nobody ---------------------------------------

def opencode_question(role, sess: str, remote: bool) -> str | None:
    """The question an OpenCode role's session holds open (opencode_store.open_question: its text, "" when unreadable),
    or None. Read only while its server says a turn runs, since a question holds its turn open: a call left open by a
    session that has since died is no question to anyone. Measured 2026-12-13: an OpenCode role recorded a merge ask,
    put it to the maintainer through the question tool and read working (`asks you`) for 6.5 min, never Needs you,
    because only a Claude session's open question was read; the ledger ask beside a running turn reads as working."""
    if role.ecosystem != "opencode" or sess != "working" or remote or not role.session:
        return None
    try:
        import opencode_store
        return opencode_store.open_question(role.session)
    except Exception:  # noqa: BLE001 - a read model never fails on a harness's store
        return None


def pending_question(row: dict, session: str) -> bool:
    """A real question prompt is open (health.claude_prompt_open: waitingFor, or an unanswered
    AskUserQuestion in the transcript tail), as opposed to a session self-reported blocked."""
    import health as _h
    return _h.claude_prompt_open(row, session)


# ---- your reply to a role's asks ---------------------------------------------------------------

# A reply counts as taken up within this: the role's watcher pulls the ledger every 120 s and wakes it at once, and its
# turn starts in seconds. Past it, something holds the role (an attached client, a dead session), and the row says
# asked again, with when you answered.
ANSWER_PICKUP_S = 600
# a reason that keeps the reply from reaching the role: its row stays in needs you, by that reason or as asked
ANSWER_HOLDS = {"parked", "dead-worker", "wake-held", "wakes-held", "blocked-on-question"}
_REPLY_ASK = re.compile(r"\bre ask (\d+)\b", re.I)


def reply_asks(text: str) -> list[int]:
    """The asks a reply names: the Asks view writes `re ask <n>: ...`, one line per answered ask."""
    return sorted({int(n) for n in _REPLY_ASK.findall(str(text or ""))})


def reply_answer(replies: list[dict], asks: list, now: datetime.datetime | None = None,
                 ids: list | None = None) -> dict | None:
    """Whether your messages to a role, written since its last write (`replies`: msg events by `user` to it), answer its
    open asks: {ts, asks, partial, late, age_s}, or None. A reply answers the asks it names (`re ask <n> [<id>]
    "<words>"`, the Asks view's form, matched by id or words as ask_answers.resolve reads it, so an answer to an ask the
    role has since replaced answers nothing), else every ask when it wakes the role (a plain note without a wake answers
    nothing). `ids`: the asks' ids when `asks` are cut short (a status row). `partial`: some ask is left; `late`: older
    than ANSWER_PICKUP_S, so not being taken up."""
    if not asks:
        return None
    named: set[int] = set()
    every, ts = False, ""
    for m in replies:
        if reply_asks(m.get("text", "")):
            ns = ask_answers.answered(m.get("text", ""), asks, ids)
            if not ns:
                continue  # it names only asks the role no longer has
            named |= set(ns)
        elif m.get("wake"):
            every = True
        else:
            continue
        ts = max(ts, str(m.get("ts") or ""))
    if not ts:
        return None
    got = list(range(1, len(asks) + 1)) if every else sorted(n for n in named if 1 <= n <= len(asks))
    if not got:
        return None
    age = age_s(ts, now)
    return {"ts": ts, "asks": got, "partial": len(got) < len(asks),
            "late": age is not None and age > ANSWER_PICKUP_S, "age_s": age}


NEEDS_REASONS = {"dead-worker", "blocked-on-question", "blocked-says-waiting", "waiting-on-you", "blocker-role-cannot-take",
                 "wake-held", "wakes-held", "handoff-pending", "restart-held", "no-work"}
# The attention axis of the agents list (docs/ui.md): every role is in exactly one group, and its `state` says why
AGENT_GROUPS = ("needs-you", "working", "waiting", "blocked", "held")
BLOCKED_SUBS = ("session-blocked", "upstream")
SLEPT_BUSY_GRACE_S = 600


def turn_called(sid: str, slug: str, sidecar: dict) -> str:
    """When this host last called for a turn of the role: its watcher's last delivered wake or its last restart (UTC; "" for
    neither)."""
    import context as _ctx
    h = _ctx._load_handover(sid, slug)
    return max(sidecar.get("last_wake") or "", (h.get("restart") or "") if h.get("outcome") == "ok" else "")


def sess_slept(sess: str, status: str, boundary: str, now=None, called: str = "") -> bool:
    """Whether a session its harness reports working is in fact between turns: the role's last write is a sleep status
    (waiting or idle, the last write of every turn) older than SLEPT_BUSY_GRACE_S. Measured 2026-12-12: an OpenCode role
    sat 14.5 h in a user-auth wait with an open ask while its server said `status:busy` all along, so the agents list read
    it as mid-turn and never put it in Needs you; it took the maintainer's return wake within 76 s, so no turn was running. A wake or restart after that write
    (`called`, see turn_called) did start a turn, which writes nothing until it ends (measured 2026-12-17: two roles 25 and
    30 min into such a turn read as waiting)."""
    if sess != "working" or status not in ("idle", "waiting") or not boundary or called > boundary:
        return False
    age = age_s(boundary, now)
    return age is not None and age > SLEPT_BUSY_GRACE_S


def asks_text(asks: list) -> str:
    """Every open ask by its first line, for an `asked` row: Needs you for asks always says what to answer, a question
    on screen or not (measured 2026-12-02: a role read Needs you with an ask recorded and not raised)."""
    asks = [str(a) for a in asks or []]
    if len(asks) == 1:
        return ask_answers.first_line(asks[0])
    each = max(30, 150 // max(1, len(asks)))
    return f"{len(asks)} asks: " + "; ".join(f"[{i}] {ask_answers.first_line(a, each)}" for i, a in enumerate(asks, 1))


def agent_state(role, role_status: str, sub: str, st: dict, q: dict, reasons: list[str], sess: str,
                wait_done: bool, stale_nb: dict | None = None, answer: dict | None = None) -> dict:
    """{group, state, detail} for one role: an accurate state that does not collapse to the status word, in the group
    that says whose move it is. `idle` was the role's own word for every item blocked, nothing assigned, held and
    handoff pending alike (measured 2026-11-10: 7 of 14 roles read idle for five different reasons). The first match
    decides, in the order of the groups: needs you, working, waiting, blocked, held."""
    r = set(reasons)
    asks = q.get("asks") or []
    nb = q.get("next_blocked") or {}
    nxt = list(q.get("next") or [])

    def g(group, state, detail=""):
        return {"group": group, "state": state, "detail": _short(detail, 160) or None}
    if asks and sess == "working" and "parked" not in r and "blocked-on-question" not in r:
        # its turn is running: it is working now, and the ask (still its badge) is answered once the turn ends (measured
        # 2026-11-18: venngram-expert read needs-you, asked, through a whole turn of its own). Not at an open question
        # prompt: the turn waits there on you, whatever its subagents keep the tempo at, and with ledger asks beside it
        # the row read working (`?` badge) while the session sat in the question
        return g("working", "working", f"asks you: {asks[0]}")
    if asks and answer and not answer.get("partial") and not answer.get("late") and not r & ANSWER_HOLDS:
        # you replied to every ask since its last write: your move is made, and its watcher wakes it on your reply
        return g("waiting", "answered", f"you answered: its next turn takes your reply up; {asks[0]}")
    if asks:  # a parked role's ask too: answering it is the maintainer's move either way
        # a role can ask while it waits on something else (a CI run): say both, so "asked" beside remote-ci reads as one
        also = f"also waiting {sub}; " if role_status == "waiting" and sub and sub not in USER_WAITS else ""
        said = ""
        if answer and answer.get("partial"):
            said = f"you answered ask {', '.join(str(n) for n in answer['asks'])} of {len(asks)}; "
        elif answer and answer.get("late"):
            said = f"you answered {_age(answer.get('age_s'))} ago and it has not taken that up; "
        return g("needs-you", "asked", ("parked; " if "parked" in r else "") + said + also + asks_text(asks))
    if "parked" in r:
        return g("held", "parked", "parked by the operator: no session, no wakes")
    if "restarting" in r:
        return g("working", "restarting", "a restart is replacing its session")
    if "blocked-on-question" in r:
        return g("needs-you", "question", "an open question prompt in its session")
    if sub in USER_WAITS:
        return g("needs-you", "asked", f"{sub}: {st.get('holder') or ''}")
    # a dead watcher and a stopped active turn are the quorum's to fix (it re-arms and wakes): they count as stalled,
    # and the role keeps the group of what it is doing
    for why, text in (("dead-worker", "its session's worker is gone"),
                      ("blocker-role-cannot-take", "a blocker names a role that cannot take the item"),
                      ("wake-held", "its wait ended, but an attached client holds the wake"),
                      ("wakes-held", "an attached client holds its watcher's wakes: exit the client"),
                      ("handoff-pending", "restart-ready: waiting for its handoff"),
                      ("restart-held", "auto restart held by an attached client: detach its card"),
                      ("blocked-says-waiting", "its last turn ended saying it waits on you")):
        if why in r:
            return g("needs-you", why if why != "blocked-says-waiting" else "says-waiting", text)
    if "no-work" in r:
        return g("needs-you", "no-work", "nothing assigned or offered (fill=assigned)")
    if role_status == "active" or sess == "working":
        return g("working", "working", str(q.get("active") or ""))
    if role_status == "waiting" and sub in BLOCKED_SUBS:
        return g("blocked", sub, str(st.get("target") or st.get("holder") or ""))
    if role_status == "waiting":
        detail = str(st.get("target") or st.get("holder") or "")
        if wait_done:
            return g("waiting", f"{sub}: resolved", f"{detail}: ended; its wake is due")
        return g("waiting", sub or "waiting", detail)
    # a blocker only past its daily look is still a blocker: the role reads blocked, with the look due
    look = bool(stale_nb) and all(str(v).startswith("expired:") for v in stale_nb.values())
    if "parked-work" in r and not (look and nb):
        return g("waiting", "work-due", "an unblocked next item: its wake is due")
    if getattr(role, "fill", "") == "none" and not nxt:
        return g("held", "observer", "fill=none: works only what it is handed")
    import blockers as _bl
    kinds = [_bl.kind(v) for v in nb.values()]
    held = q.get("asks_held") or []
    if "ask" in kinds and held:
        # its ask is held (no open ask here, or the first branch took it): nothing for the maintainer to answer now, so
        # not Needs you; the Held section shows the ask and how it is held
        h = held[0]
        return g("held", "ask held", f"{ask_answers.held_label(h)}: {ask_answers.first_line(h.get('ask'))}")
    for k, state in (("ask", "asked"), ("role", "blocked: role"), ("upstream", "blocked: upstream"),
                     ("lease", "blocked: lease")):
        if k in kinds:
            v = next(v for v in nb.values() if _bl.kind(v) == k)
            return g("needs-you" if k == "ask" else "blocked", state, str(v) + ("; daily re-check due" if look else ""))
    if kinds:
        return g("held", "held", str(next(iter(nb.values()))))
    return g("held", role_status or "idle", str(q.get("reason") or ""))

# a dismissal over one of these lapses: it must not become a silent stall
FAILURE_REASONS = {"dead-worker", "watcher-dead"}
DISMISS_FAILURE_S = 86400


def needs_fingerprint(reasons, asks, says: str, boundary: str, prompt: str = "", state: str = "") -> str:
    """What a dismissal is of: why the role needs you, what it asks, which question its session has open, its derived
    state and its last status. A change to any is something new. The asks and words uncut: a row shows only their
    first part."""
    why = sorted(set(reasons) & (NEEDS_REASONS | FAILURE_REASONS))
    # with a derived state, a rewrite of the same state (a woken role writing the same empty queue again) is not new
    parts = [why, [str(a) for a in asks or []], says or "", "" if state else (boundary or ""), prompt or ""] + ([state] if state else [])
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def dismissed_now(ack: dict | None, fp: str, reasons, age_seconds) -> bool:
    """True while the role's latest dismissal covers what it needs now. Display only: health's conditions and pages do not read this."""
    if not ack or ack.get("event") != "needs-dismissed" or ack.get("fp") != fp:
        return False
    if set(reasons) & FAILURE_REASONS and (age_seconds is None or age_seconds >= DISMISS_FAILURE_S):
        return False
    return True


def claude_says(row: dict, session: str) -> str:
    """What a blocked Claude session told its harness it needs from you (its job's `needs`), else ""."""
    from backends import job_base
    job = str(row.get("id") or session)[:8]
    try:
        with open(os.path.join(job_base(job), "jobs", job, "state.json")) as fh:
            return str(json.load(fh).get("needs") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _claude_transcript(session: str) -> str:
    import health as _h
    return _h.claude_transcript(session)  # the current conversation's transcript, after any `/clear`


def _opencode_updated() -> dict[str, int]:
    from backends import fake_sessions
    if fake_sessions() is not None:
        return {}
    try:
        r = subprocess.run(["openchamber", "session", "list", "--limit", "50", "--json"], capture_output=True,
                           text=True, timeout=30, env=config.tool_env())
        return {s["id"]: int((s.get("time") or {}).get("updated") or 0)
                for s in json.loads(r.stdout or "{}").get("sessions", [])}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def quiet_snapshot(ids: list[str] | None = None) -> dict:
    """Per role: the harness's own activity evidence (Claude transcript size, opencode `updated`),
    the role's ledger line count and its status. Read-only."""
    from roles import ShoalSpec
    from ledger import Ledger
    oc = _opencode_updated()
    rows = claude_rows()
    snap = {"ts": iso(), "roles": {}}
    for p in discover_all("", ids):
        spec = ShoalSpec.load(p)
        led = Ledger(spec.sid, root=spec.ledger_dir or None, sync=False)
        for r in spec.roles:
            if not r.session:
                continue
            key = f"{spec.sid}/{r.slug}"
            lines = 0
            try:
                lines = sum(1 for _ in open(led.writer_path(r.slug), "rb"))
            except OSError:
                pass
            ev = {"harness": r.ecosystem, "ledger_lines": lines, "session": session_state(r, rows, False)}
            if r.ecosystem == "claude":
                t = _claude_transcript(r.session)
                ev["transcript"] = t or None
                ev["transcript_bytes"] = os.path.getsize(t) if t else None
            elif r.ecosystem == "opencode":
                ev["updated_ms"] = oc.get(r.session)
            snap["roles"][key] = ev
    return snap


def transcript_since(path: str, offset: int) -> dict[str, int]:
    """What a Claude transcript gained after `offset` bytes: completed turns (`turn_duration`),
    prompts and notifications that start turns (`user` entries that are not tool results), recaps
    (`away_summary`: a model call Claude Code makes when a client returns, not a turn) and other."""
    out = {"turns": 0, "turn_inputs": 0, "recaps": 0, "other": 0}
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read().decode(errors="replace")
    except OSError:
        return out
    for line in chunk.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        sub = e.get("subtype")
        if sub == "turn_duration":
            out["turns"] += 1
        elif sub == "away_summary":
            out["recaps"] += 1
        elif e.get("type") == "user" and not any(
                isinstance(c, dict) and c.get("type") == "tool_result"
                for c in ((e.get("message") or {}).get("content") or []) if isinstance(c, dict)):
            out["turn_inputs"] += 1
        else:
            out["other"] += 1
    return out


def cmd_quiet_check(a) -> int:
    """Compare two snapshots. A Claude role's transcript tail is classified (turns versus recaps),
    because `claude agents` state reads `working` while a background watcher runs, so the
    harness state is not an idle signal. Exit 1 when any role took a turn, ran a recap or wrote
    to its ledger file; a turn that an offer or wake explains is still reported, for review."""
    if a.save:
        snap = quiet_snapshot(a.ids or None)
        with open(a.save, "w") as fh:
            json.dump(snap, fh, indent=1)
        print(f"quiet-check: snapshot of {len(snap['roles'])} roles -> {a.save}")
        return 0
    if not a.compare:
        print("quiet-check: give --save FILE or --compare FILE")
        return 2
    old = json.load(open(a.compare))
    new = quiet_snapshot(a.ids or None)
    moved = 0
    print(f"quiet-check: {old['ts']} -> {new['ts']}")
    for key, o in sorted(old["roles"].items()):
        n = new["roles"].get(key)
        if n is None:
            print(f"  {key:<48} gone")
            continue
        grew = []
        if n.get("transcript") and (n.get("transcript_bytes") or 0) > (o.get("transcript_bytes") or 0):
            t = transcript_since(n["transcript"], o.get("transcript_bytes") or 0)
            grew += [f"{v} {k}" for k, v in t.items() if v]
        if (n.get("updated_ms") or 0) > (o.get("updated_ms") or 0):
            grew.append("opencode session updated")
        if n["ledger_lines"] > o["ledger_lines"]:
            grew.append(f"ledger +{n['ledger_lines'] - o['ledger_lines']}")
        moved += bool(grew)
        print(f"  {key:<48} {'MOVED: ' + ', '.join(grew) if grew else 'quiet'}")
    print("quiet-check: " + ("nothing moved" if not moved else f"{moved} role(s) moved: review each line"))
    return 1 if moved else 0
