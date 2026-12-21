#!/usr/bin/env python3
"""The capability record: which task kinds each model has proven it does reliably (design: docs/decisions.md,
"Capability is recorded per model, by the group's assessor").

    shoal capability record --shoal H --by ASSESSOR [--model M] [--effort E] --task KIND --result clean|fault
                            [--deciding] [--subject ROLE] [--since UTC [--until UTC]] [--evidence REF] --note TEXT
                            [--dry-run]
    shoal capability show [--model M] [--task KIND] [--shoal H [--all-groups]] [--json]
    shoal capability value [--task KIND] [--model M] [--shoal H [--all-groups]] [--json]
    shoal capability cost --shoal H --subject ROLE --since UTC [--until UTC] [--json]

One sampled check is one `capability` event in the group's own ledger, written only by the group's assessor
(`features.capabilities.assessor`, a role slug or a list of them) or by `user`. A role never records a check on its own
work. The record is keyed on the model and its effort, not on the role: roles move between harnesses and models, and the
evidence stays with the model, where any later group can read it. `show` reads the `capability` events of every group in
the ledger repository.

The state of one (model, effort, task kind), from its records in time order (`state_of`):

- `unproven`: no records, or clean ones short of the widening streak, and no fault since the kind was last widened.
- `second-read`: a fault since it was last widened, none of them deciding. Every result is read by a stronger model.
- `narrowed`: a fault on a deciding result (`--deciding`) since it was last widened. Every result is read by a stronger
  model, and the kind is not handed to this model (enforcement at hand-out is the next step, not built yet).
- `sampled`: the latest K results came back clean in a row (K = `features.capabilities.widen_after`, default 5). One
  result in M is read (M = `features.capabilities.sample_every`, default 4). A later fault takes it back to
  `second-read` or `narrowed`, and K clean in a row widen it again.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import math
import os
from statistics import median
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

RESULTS = ("clean", "fault")
STATES = ("unproven", "second-read", "narrowed", "sampled")
WIDEN_AFTER = 5   # clean results in a row that widen a kind to `sampled`
SAMPLE_EVERY = 4  # once sampled, one result in this many is read
MIN_VALUE_SAMPLES = 5  # fewer results with a cost: print counts and values marked too few, never a rate
WEEKS_PER_MONTH = 4.345


# ---- settings ----------------------------------------------------------------------------------

def _cfg(spec) -> dict:
    raw = (getattr(spec, "features", None) or {}).get("capabilities") if spec is not None else None
    return raw if isinstance(raw, dict) else {}


def _pos_int(raw, default: int) -> int:
    try:
        return max(1, int(raw)) if raw is not None else default
    except (TypeError, ValueError):
        return default


def assessors(spec) -> list[str]:
    """The role slugs that may record capability in this group (`features.capabilities.assessor`, a slug or a list).
    `user` always may, and is not listed here."""
    raw = _cfg(spec).get("assessor")
    vals = [raw] if isinstance(raw, str) else list(raw or []) if isinstance(raw, (list, tuple)) else []
    return [str(v).strip() for v in vals if str(v).strip()]


def kinds(spec) -> list[str]:
    """The group's task kinds (`features.capabilities.kinds`); empty: any kind is accepted."""
    raw = _cfg(spec).get("kinds")
    return [str(k).strip() for k in raw if str(k).strip()] if isinstance(raw, (list, tuple)) else []


def widen_after(spec) -> int:
    return _pos_int(_cfg(spec).get("widen_after"), WIDEN_AFTER)


def sample_every(spec) -> int:
    return _pos_int(_cfg(spec).get("sample_every"), SAMPLE_EVERY)


# ---- permissions (the same rule at write time and at read time) ---------------------------------

def refusal(spec, by: str, subject: str = "", writer_file: str | None = None) -> str:
    """Why `by` may not record this check ('' when it may): only `user` or the group's assessor records capability, in
    its own ledger file, and never on its own work. `View` ignores a line this refuses, and `ledger-lint` lists it."""
    if writer_file is not None and writer_file != by:
        return f"capability event by {by} not in its own ledger file"
    if by != "user" and by not in assessors(spec):
        named = ", ".join(assessors(spec)) or "none named"
        return (f"{by} is not this group's assessor ({named}): only the assessor or user records capability "
                f"(features.capabilities.assessor)")
    if subject and subject == by:
        return f"{by} may not record a check on its own work"
    return ""


def malformed(e: dict) -> str:
    """Why a capability event cannot be read ('' when it can)."""
    if not str(e.get("model") or "").strip() or not str(e.get("task") or "").strip():
        return "capability event without model or task"
    if e.get("result") not in RESULTS:
        return f"capability event result {e.get('result')!r} not in {RESULTS}"
    return ""


# ---- the state rule ----------------------------------------------------------------------------

def reads(state: str, every: int = SAMPLE_EVERY) -> str:
    """How many of the model's results a stronger model reads in this state."""
    return f"1 in {every}" if state == "sampled" else "every result"


def state_of(records: list[dict], k: int = WIDEN_AFTER) -> dict:
    """Fold one (model, effort, task) series, oldest first, into its counts and state (module docstring)."""
    clean = faults = streak = 0
    fault_since = deciding_since = False  # a fault (a deciding one) since the kind was last widened
    last_fault: dict | None = None
    for e in records:
        if e.get("result") == "clean":
            clean += 1
            streak += 1
            if streak >= k:
                fault_since = deciding_since = False
        else:
            faults += 1
            streak = 0
            fault_since = True
            deciding_since = deciding_since or bool(e.get("deciding"))
            last_fault = e
    if not records:
        state = "unproven"
    elif streak >= k:
        state = "sampled"
    elif deciding_since:
        state = "narrowed"
    elif fault_since:
        state = "second-read"
    else:
        state = "unproven"
    lf = {"ts": last_fault["ts"], "note": last_fault.get("note", ""), "shoal": last_fault.get("_shoal", ""),
          "deciding": bool(last_fault.get("deciding"))} if last_fault else None
    return {"samples": clean + faults, "clean": clean, "faults": faults, "streak": streak, "last_fault": lf,
            "state": state}


def key_of(e: dict) -> tuple[str, str, str]:
    """(model, effort, task). When a model id already ends in `-<effort>` (as Google ids do), drop the redundant
    effort so records written with and without `--effort` share one row."""
    model = str(e.get("model") or "").strip()
    effort = str(e.get("effort") or "").strip()
    task = str(e.get("task") or "").strip()
    if effort and len(model) > len(effort) + 1 and model.lower().endswith(f"-{effort.lower()}"):
        effort = ""
    return (model, effort, task)


def table(records: list[dict], k: int = WIDEN_AFTER, m: int = SAMPLE_EVERY) -> list[dict]:
    """One row per (model, effort, task) over records from any number of groups, each with its state."""
    series: dict[tuple, list[dict]] = {}
    for e in sorted(records, key=lambda e: (e["ts"], e.get("_shoal", ""), e.get("_n", 0))):
        series.setdefault(key_of(e), []).append(e)
    rows = []
    for (model, effort, task), evs in sorted(series.items()):
        row = {"model": model, "effort": effort, "task": task, **state_of(evs, k)}
        row["reads"] = reads(row["state"], m)
        row["shoals"] = sorted({e.get("_shoal", "") for e in evs} - {""})
        rows.append(row)
    return rows


# ---- reading every group -----------------------------------------------------------------------

def group_ids(root: str) -> list[str]:
    """Every group with a ledger in the clone at `root` (`shoals/<id>/ledger`, layout.py)."""
    from layout import GROUPS_DIR
    return sorted(os.path.basename(os.path.dirname(p))
                  for p in glob.glob(os.path.join(root, GROUPS_DIR, "*", "ledger")) if os.path.isdir(p))


def _load_spec(root: str, sid: str, pinned: dict | None = None):
    from layout import spec_path
    from roles import ShoalSpec
    if pinned and sid in pinned:
        return pinned[sid]
    try:
        return ShoalSpec.load(spec_path(root, sid))
    except (OSError, ValueError, TypeError, KeyError):
        return None  # no readable spec: only `user` records are honoured (refusal)


def collect(root: str, sids: list[str] | None = None, pinned: dict | None = None) -> tuple[list[dict], list[str]]:
    """(the honoured capability events of each group, the groups read). Each event carries `_shoal`. A group's own spec
    decides who may write there; `pinned` supplies specs that do not live in the clone."""
    from ledger import Ledger, View
    out, read = [], []
    for sid in (sids if sids is not None else group_ids(root)):
        led = Ledger(sid, root=root, sync=False)
        if not led.exists():
            continue
        read.append(sid)
        for e in View(led, _load_spec(root, sid, pinned)).capability_events:
            out.append(dict(e, _shoal=sid))
    return out, read


# ---- cost and value ----------------------------------------------------------------------------

def _parse_utc(raw: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _fmt_utc(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cost_table(key: str) -> dict[str, float]:
    """Read an optional positive numeric map from `[accounts.<key>]` in host config."""
    accts = config.file_values().get("accounts")
    raw = accts.get(key) if isinstance(accts, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in raw.items():
        if isinstance(v, bool):
            continue
        try:
            num = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num) and num > 0:
            out[str(k)] = num
    return out


def _valid_cost(c) -> bool:
    if not isinstance(c, dict):
        return False
    for k in ("new", "cached", "output", "calls", "minutes"):
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            return False
    return c["calls"] > 0


def cost_units(cost: dict) -> float:
    """Weighted base-input token cost of a recorded `cost` block, reusing context_cost.weighted_cost."""
    from context_cost import weighted_cost
    w1h = int(cost.get("w1h") or 0)
    w5m = int(cost.get("w5m") or 0)
    new_base = max(0, int(cost.get("new") or 0) - w1h - w5m)
    return weighted_cost(new=new_base, cached=int(cost.get("cached") or 0),
                         output=int(cost.get("output") or 0), w1h=w1h, w5m=w5m)


def _remote_cost(host: str, sid: str, slug: str, since: dt.datetime, until: dt.datetime,
                 role) -> tuple[dict | None, str]:
    """Ask `host` for `slug`'s spend in `[since, until)` via `shoal capability cost` over `pool_reserve._remote`.
    Never raises; timeout, missing route, or an older peer without `cost` leaves the record uncosted with a reason."""
    import accounts
    import pool_reserve
    import subscription_usage
    timeout = subscription_usage.PEER_TIMEOUT_S
    since_s, until_s = _fmt_utc(since), _fmt_utc(until)
    args = ["capability", "cost", "--shoal", sid, "--subject", slug,
            "--since", since_s, "--until", until_s, "--json"]
    rc, data, err = pool_reserve._remote(host, args, timeout=timeout)
    if rc != 0 or not isinstance(data, dict):
        low = (err or "").lower()
        if "no [hosts." in low:
            return None, f"cost not recorded: {slug} lives on {host}, no route configured (no [hosts.{host}] route)"
        if "invalid choice" in low and "cost" in low:
            return None, f"cost not recorded: {host} runs an older shoal without `capability cost`"
        if "timed out" in low or "timeoutexpired" in low:
            return None, f"cost not recorded: {host} did not answer within {timeout}s"
        if isinstance(data, dict) and data.get("error"):
            return None, f"cost not recorded: {host}: {data['error']}"
        return None, f"cost not recorded: {host} failed ({err or f'exit {rc}'})"
    if data.get("error"):
        return None, f"cost not recorded: {host}: {data['error']}"
    if not data.get("calls"):
        return None, (f"cost not recorded: no measured calls for {slug} on {host} in "
                      f"{since_s} to {until_s}")
    cost: dict = {k: data.get(k) for k in ("new", "cached", "output", "calls", "minutes")}
    for opt in ("w1h", "w5m"):
        v = data.get(opt)
        if type(v) is int and v > 0:
            cost[opt] = v
    if not _valid_cost(cost):
        return None, f"cost not recorded: {host} returned invalid cost data"
    cost["since"] = since_s
    cost["until"] = until_s
    acct = str(data.get("account") or "").strip()
    if acct:
        cost["account"] = acct
    elif role.ecosystem:
        cost["account"] = accounts.name(role.ecosystem, role.account)
    note = (f"cost: {cost['new']} new, {cost['cached']} cached, {cost['output']} out, "
            f"{cost['calls']} call(s), {cost['minutes']:g} min on {host} ({since_s} to {until_s})")
    return cost, note


def _measure_cost(spec, role, since: dt.datetime, until: dt.datetime) -> tuple[dict | None, str]:
    """(cost dict or None, human note). Measures locally, or asks the role's host through `capability cost`.
    Never raises on missing transcripts, unreachable peers, or older peer versions."""
    import accounts
    from roles import host_of, is_local
    import spend_usage
    if not is_local(role, spec):
        return _remote_cost(host_of(role, spec), spec.sid, role.slug, since, until, role)
    usage = spend_usage.role_usage(spec, role.slug, since, until)
    if not usage or not usage.get("calls"):
        return None, (f"cost not recorded: no measured calls for {role.slug} in "
                      f"{_fmt_utc(since)} to {_fmt_utc(until)}")
    cost = dict(usage, since=_fmt_utc(since), until=_fmt_utc(until))
    if role.ecosystem:
        cost["account"] = accounts.name(role.ecosystem, role.account)
    note = (f"cost: {cost['new']} new, {cost['cached']} cached, {cost['output']} out, "
            f"{cost['calls']} call(s), {cost['minutes']:g} min ({_fmt_utc(since)} to {_fmt_utc(until)})")
    return cost, note


def value_table(records: list[dict], *, week_units: dict[str, float] | None = None,
                usd_month: dict[str, float] | None = None, min_samples: int = MIN_VALUE_SAMPLES) -> list[dict]:
    """Per (task, model, effort): counts, clean share, median token/time/cost values, and optional plan week share
    and USD when `cost_samples >= min_samples`. Fewer than `min_samples` results with a cost never carry a rate."""
    w_map = _cost_table("week_units") if week_units is None else week_units
    u_map = _cost_table("usd_month") if usd_month is None else usd_month
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for e in records:
        model, effort, task = key_of(e)
        groups.setdefault((task, model, effort), []).append(e)
    rows = []
    for (task, model, effort), evs in sorted(groups.items()):
        results = len(evs)
        clean = sum(1 for e in evs if e.get("result") == "clean")
        costed = [e["cost"] for e in evs if _valid_cost(e.get("cost"))]
        n_cost = len(costed)
        rated = n_cost >= min_samples
        row = {
            "task": task,
            "model": model,
            "effort": effort,
            "model_effort": f"{model}@{effort}" if effort else model,
            "results": results,
            "clean": clean,
            "share_clean": (clean / results) if (rated and results) else None,
            "cost_samples": n_cost,
            "rated": rated,
            "status": "ok" if rated else ("too few for a rate" if n_cost else "no cost"),
            "median_new": None,
            "median_cached": None,
            "median_output": None,
            "median_minutes": None,
            "median_cost_units": None,
            "week_share": None,
            "usd": None,
        }
        if costed:
            units_list = [cost_units(c) for c in costed]
            row["median_new"] = median(c["new"] for c in costed)
            row["median_cached"] = median(c["cached"] for c in costed)
            row["median_output"] = median(c["output"] for c in costed)
            row["median_minutes"] = round(float(median(c["minutes"] for c in costed)), 2)
            row["median_cost_units"] = round(float(median(units_list)), 1)
            if rated:
                week_shares = []
                usds = []
                for c, u in zip(costed, units_list):
                    acct = str(c.get("account") or "")
                    wu = w_map.get(acct)
                    if wu:
                        ws = u / wu
                        week_shares.append(ws)
                        um = u_map.get(acct)
                        if um:
                            usds.append(ws * (um / WEEKS_PER_MONTH))
                if week_shares:
                    row["week_share"] = round(float(median(week_shares)), 6)
                if usds:
                    row["usd"] = round(float(median(usds)), 4)
        rows.append(row)
    return rows


# ---- CLI ---------------------------------------------------------------------------------------

def _fmt_row(r: dict) -> str:
    lf = r["last_fault"]
    last = f"{lf['ts']} {lf['note']}" if lf else "-"
    return (f"{r['model']:<22} {r['effort'] or '-':<7} {r['task']:<16} {r['samples']:>7} {r['clean']:>5} {r['faults']:>6} "
            f"{r['streak']:>6}  {r['state']:<11} {r['reads']:<12} {last}")


def _fmt_tok(val) -> str:
    if val is None:
        return "-"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1000:
        return f"{val / 1000:.1f}k"
    return f"{val:g}"


def _fmt_value_row(r: dict) -> str:
    clean_pct = f"{100 * r['share_clean']:.0f}%" if r["share_clean"] is not None else "-"
    mins = "-" if r["median_minutes"] is None else f"{r['median_minutes']:g}"
    wk = f"{100 * r['week_share']:.2f}%" if r["week_share"] is not None else "-"
    usd = f"${r['usd']:.2f}" if r["usd"] is not None else "-"
    status = "" if r["rated"] else r["status"]
    return (f"{r['task']:<16} {r['model_effort']:<28} {r['clean']}/{r['results']:<5} {clean_pct:>6} "
            f"{r['cost_samples']:>6} {_fmt_tok(r['median_new']):>8} {_fmt_tok(r['median_cached']):>9} "
            f"{_fmt_tok(r['median_output']):>8} {mins:>7} {_fmt_tok(r['median_cost_units']):>9} "
            f"{wk:>7} {usd:>7}  {status}")


VALUE_HEADER = (f"{'task':<16} {'model@effort':<28} {'clean/n':<7} {'clean%':>6} {'cost_n':>6} {'med_new':>8} "
                f"{'med_cache':>9} {'med_out':>8} {'med_min':>7} {'units':>9} {'week%':>7} {'usd':>7}  status")


HEADER = (f"{'model':<22} {'effort':<7} {'task':<16} {'samples':>7} {'clean':>5} {'faults':>6} {'streak':>6}  "
          f"{'state':<11} {'reads':<12} last fault")


def cmd_record(a) -> int:
    from ledger import Ledger, LedgerError, View
    from ledger_cli import session_role
    from roles import ShoalSpec, find_spec
    try:
        spec = ShoalSpec.load(find_spec(a.sid, a.spec))
    except OSError as exc:
        print(f"ERROR: no spec for {a.sid}: {exc}")
        return 1
    by = a.by.strip()
    mine = session_role(spec)
    if mine and mine not in assessors(spec):
        print(f"ERROR: this is {mine}'s session, and only the assessor or user records capability (nothing written)")
        return 1
    if mine and by not in (mine, "user"):
        print(f"ERROR: this is {mine}'s session: record as `--by {mine}` (nothing written)")
        return 1
    subject = (a.subject or "").strip()
    why = refusal(spec, by, subject)
    if why:
        print(f"ERROR: {why} (nothing written)")
        return 1
    role = spec.role(subject) if subject else None
    if subject and role is None:
        print(f"ERROR: {subject} is not a role in {spec.sid} (nothing written)")
        return 1
    model, effort = (a.model or "").strip(), (a.effort or "").strip()
    if not model and role is not None and role.model:
        model, effort = role.model, effort or role.effort  # the subject's recorded model, so the key matches its roster
    if not model:
        print("ERROR: name the model (`--model`), or a `--subject` whose role records one (nothing written)")
        return 1
    known = kinds(spec)
    if known and a.task not in known:
        print(f"ERROR: {a.task!r} is not one of {spec.sid}'s task kinds ({', '.join(known)}; "
              f"features.capabilities.kinds) (nothing written)")
        return 1
    if not a.note.strip():
        print("ERROR: say what was checked (`--note`) (nothing written)")
        return 1
    since_raw = (getattr(a, "since", "") or "").strip()
    until_raw = (getattr(a, "until", "") or "").strip()
    if until_raw and not since_raw:
        print("ERROR: --until requires --since (nothing written)")
        return 1
    cost = None
    cost_note = ""
    if since_raw:
        if not subject:
            print("ERROR: --since requires --subject <role> (nothing written)")
            return 1
        since = _parse_utc(since_raw)
        if since is None:
            print(f"ERROR: invalid UTC time for --since: {since_raw!r} (use ISO 8601 with Z or offset) (nothing written)")
            return 1
        until = _parse_utc(until_raw) if until_raw else dt.datetime.now(dt.timezone.utc)
        if until is None:
            print(f"ERROR: invalid UTC time for --until: {until_raw!r} (use ISO 8601 with Z or offset) (nothing written)")
            return 1
        if until <= since:
            print("ERROR: --until must be after --since (nothing written)")
            return 1
        cost, cost_note = _measure_cost(spec, role, since, until)
    led = Ledger(spec.sid, root=a.ledger_dir or spec.ledger_dir, sync=not a.no_sync)
    if not led.exists():
        print(f"ERROR: no ledger for {spec.sid} at {led.ldir}")
        return 1
    if led.sync:
        led.pull()
    fields = dict(model=model, effort=effort or None, task=a.task, result=a.result, deciding=True if a.deciding else None,
                  subject=subject or None, evidence=a.evidence or None, note=a.note.strip(), cost=cost)
    k, m = widen_after(spec), sample_every(spec)
    have = [e for e in View(led, spec).capability_events
            if key_of(e) == key_of({"model": model, "effort": effort, "task": a.task})]
    label = f"{model}{'/' + effort if effort else ''} {a.task}"
    if a.dry_run:
        probe = dict({x: v for x, v in fields.items() if v is not None}, ts="9999-12-31T23:59:59Z", by=by)
        after = state_of(have + [probe], k)
        print(f"[dry-run] would record by {by}: {label} {a.result}{' (deciding)' if a.deciding else ''}"
              f"{' on ' + subject if subject else ''}: {a.note.strip()}")
        if cost_note:
            print(f"[dry-run] {cost_note}")
        print(f"[dry-run] {label} in {spec.sid}: {state_of(have, k)['state']} -> {after['state']} "
              f"(reads {reads(after['state'], m)})")
        return 0
    try:
        ev = led.append(by, "capability", **fields)
    except LedgerError as exc:
        print(f"ERROR: {exc}")
        return 1
    after = state_of(have + [ev], k)
    print(f"capability {ev['id']}: {label} {a.result}{' (deciding)' if a.deciding else ''}")
    if cost_note:
        print(cost_note)
    print(f"{label} in {spec.sid}: {after['state']} ({after['clean']} clean, {after['faults']} fault(s), "
          f"streak {after['streak']}; reads {reads(after['state'], m)}). `shoal capability show` reads every group")
    return 0


def cmd_show(a) -> int:
    from ledger import sync_pull, has_remote
    from roles import ShoalSpec, find_spec
    spec, pinned = None, {}
    if a.sid:
        try:
            spec = ShoalSpec.load(find_spec(a.sid, a.spec))
        except OSError as exc:
            print(f"ERROR: no spec for {a.sid}: {exc}")
            return 1
        pinned[spec.sid] = spec
    root = a.ledger_dir or (spec.ledger_dir if spec is not None else "") or config.ledger_dir()
    if not a.no_sync and os.path.isdir(root) and has_remote(root):
        sync_pull(root)
    sids = [spec.sid] if spec is not None and not a.all_groups else None
    records, read = collect(root, sids, pinned)
    if a.model:
        records = [e for e in records if key_of(e)[0] == a.model]
    if a.task:
        records = [e for e in records if key_of(e)[2] == a.task]
    k = widen_after(spec) if spec is not None else WIDEN_AFTER
    m = sample_every(spec) if spec is not None else SAMPLE_EVERY
    rows = table(records, k, m)
    if a.json:
        print(json.dumps({"groups": read, "rules_from": spec.sid if spec is not None else "", "widen_after": k,
                          "sample_every": m, "rows": rows}, indent=2))
        return 0
    scope = f"{spec.sid}'s rules" if spec is not None else "default rules"
    print(f"capability record: {len(read)} group(s), {len(records)} record(s); {scope}: widen after {k} clean in a row, "
          f"then read 1 in {m}")
    if not rows:
        print("no records" + (" match" if a.model or a.task else ""))
        return 0
    print(HEADER)
    for r in rows:
        print(_fmt_row(r))
    return 0


def cmd_value(a) -> int:
    from ledger import sync_pull, has_remote
    from roles import ShoalSpec, find_spec
    spec, pinned = None, {}
    if a.sid:
        try:
            spec = ShoalSpec.load(find_spec(a.sid, a.spec))
        except OSError as exc:
            print(f"ERROR: no spec for {a.sid}: {exc}")
            return 1
        pinned[spec.sid] = spec
    root = a.ledger_dir or (spec.ledger_dir if spec is not None else "") or config.ledger_dir()
    if not a.no_sync and os.path.isdir(root) and has_remote(root):
        sync_pull(root)
    sids = [spec.sid] if spec is not None and not a.all_groups else None
    records, read = collect(root, sids, pinned)
    if a.model:
        records = [e for e in records if key_of(e)[0] == a.model]
    if a.task:
        records = [e for e in records if key_of(e)[2] == a.task]
    rows = value_table(records)
    if a.json:
        print(json.dumps({"groups": read, "min_samples": MIN_VALUE_SAMPLES, "weeks_per_month": WEEKS_PER_MONTH,
                          "rows": rows}, indent=2))
        return 0
    print(f"capability value: {len(read)} group(s), {len(records)} record(s) (rates require >= {MIN_VALUE_SAMPLES} "
          f"results with a cost; units are weighted base-input tokens)")
    if not rows:
        print("no records" + (" match" if a.model or a.task else ""))
        return 0
    print(VALUE_HEADER)
    for r in rows:
        print(_fmt_value_row(r))
    return 0


def cmd_cost(a) -> int:
    """Read-only: return `spend_usage.role_usage` for a local role plus its account name."""
    import accounts
    from roles import ShoalSpec, find_spec, host_of
    import spend_usage

    def _fail(msg: str) -> int:
        print(json.dumps({"error": msg}) if a.json else f"ERROR: {msg}")
        return 1

    try:
        spec = ShoalSpec.load(find_spec(a.sid, a.spec))
    except OSError as exc:
        return _fail(f"no spec for {a.sid}: {exc}")
    subject = a.subject.strip()
    role = spec.role(subject)
    if role is None:
        return _fail(f"{subject} is not a role in {spec.sid}")
    since = _parse_utc(a.since)
    if since is None:
        return _fail(f"invalid UTC time for --since: {a.since!r} (use ISO 8601 with Z or offset)")
    until = _parse_utc(a.until) if a.until else dt.datetime.now(dt.timezone.utc)
    if until is None:
        return _fail(f"invalid UTC time for --until: {a.until!r} (use ISO 8601 with Z or offset)")
    if until <= since:
        return _fail("--until must be after --since")
    usage = spend_usage.role_usage(spec, role.slug, since, until)
    if usage is None:
        return _fail(f"{role.slug} lives on {host_of(role, spec)}, not {config.server()}")
    payload = dict(usage)
    if role.ecosystem:
        payload["account"] = accounts.name(role.ecosystem, role.account)
    if a.json:
        print(json.dumps(payload))
    elif not payload.get("calls"):
        print(f"no measured calls for {role.slug} in {_fmt_utc(since)} to {_fmt_utc(until)}")
    else:
        print(f"{role.slug}: {payload['new']} new, {payload['cached']} cached, {payload['output']} out, "
              f"{payload['calls']} call(s), {payload['minutes']:g} min ({_fmt_utc(since)} to {_fmt_utc(until)})")
    return 0


def add_parsers(sub) -> None:
    p = sub.add_parser("capability", help="the per-model capability record: sampled checks and the task kinds each "
                                          "model has proven (record: the assessor; show, value, cost: read-only)")
    csub = p.add_subparsers(dest="capability_cmd", required=True)

    q = csub.add_parser("record", help="record one sampled check of a model's work (the group's assessor, or user)")
    config.add_id_arg(q, required=True)
    q.add_argument("--spec", default="")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--by", required=True, help="the writer: the group's assessor (features.capabilities.assessor) or user")
    q.add_argument("--model", default="", help="the model whose work was checked (default: the --subject role's model)")
    q.add_argument("--effort", default="", help="its effort, when the model was run at one")
    q.add_argument("--task", required=True, help="the task kind (one of features.capabilities.kinds when that is set)")
    q.add_argument("--result", required=True, choices=RESULTS)
    q.add_argument("--deciding", action="store_true", help="the result decided something: a fault narrows the kind")
    q.add_argument("--subject", default="", help="the role whose work was checked")
    q.add_argument("--since", default="", help="UTC start time (ISO 8601) to attach --subject's session spend")
    q.add_argument("--until", default="", help="UTC end time (ISO 8601, default now) for --since")
    q.add_argument("--evidence", default="", help="a link or id for what was checked")
    q.add_argument("--note", required=True, help="what was checked and what was found")
    q.add_argument("--no-sync", action="store_true")
    q.add_argument("--dry-run", action="store_true")
    q.set_defaults(func=cmd_record)

    q = csub.add_parser("show", help="per model and task kind: samples, faults, clean streak and state, over every group")
    config.add_id_arg(q, default="", help="only this group's records, under its rules (with --all-groups: every "
                                          "group's records under its rules)")
    q.add_argument("--spec", default="")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--all-groups", action="store_true")
    q.add_argument("--model", default="")
    q.add_argument("--task", default="")
    q.add_argument("--json", action="store_true")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_show)

    q = csub.add_parser("value", help="per task kind and model@effort: clean share, median tokens, minutes and weighted cost")
    config.add_id_arg(q, default="", help="only this group's records (with --all-groups: every group's records)")
    q.add_argument("--spec", default="")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--all-groups", action="store_true")
    q.add_argument("--model", default="")
    q.add_argument("--task", default="")
    q.add_argument("--json", action="store_true")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_value)

    q = csub.add_parser("cost", help="read-only: measure one local role's session spend in a UTC window")
    config.add_id_arg(q, required=True)
    q.add_argument("--spec", default="")
    q.add_argument("--subject", required=True, help="the local role whose spend to measure")
    q.add_argument("--since", required=True, help="UTC start time (ISO 8601)")
    q.add_argument("--until", default="", help="UTC end time (ISO 8601, default now)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_cost)

    import capability_board
    capability_board.add_subparsers(csub)
