"""Compare completed UTC snapshot days, and describe departures from a role's daily baseline."""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
from collections import defaultdict
from statistics import median

import config
from context_cost import TOOL_CLASSES, WEIGHTS, _slug

DAYS = 8
CREEP_PCT = 25
HOUR_PCT = 50
SHARE_POINTS = 5  # a coordination share also grows by this much of the role's cost: 0.3% to 0.6% is no news
MIN_HISTORY = 3
METRICS = ("cost_per_hour_m", "calls_per_hour", "cost_per_call_k", "first_ctx_k", "one_tool_share")
COORDINATION = tuple(label for label, _, _, coordination in TOOL_CLASSES if coordination)


def snapshots(first: dt.date, last: dt.date, host: str = "") -> list[dict]:
    docs = []
    for path in glob.glob(os.path.join(config.data_root(), "_context", "*.json")):
        try:
            day = dt.date.fromisoformat(path[-15:-5])
            if not first <= day <= last or (host and os.path.basename(path) != f"{host}-{day}.json"):
                continue
            with open(path) as fh:
                doc = json.load(fh)
            if doc.get("v") in (2, 3) and doc.get("host") and isinstance(doc.get("sessions"), list):
                docs.append({**doc, "day": day.isoformat()})
        except (OSError, ValueError, AttributeError):
            continue
    return sorted(docs, key=lambda d: (d["host"], d["day"]))


def _cost(row):
    if "spend_tokens" in row:
        return row["spend_tokens"]
    if "tokens" in row:  # v2 stored the component counts before rounding the cost in millions
        return sum(row["tokens"].get(key, 0) * WEIGHTS[component] for key, component in
                   (("cache_read", "read"), ("cache_write_1h", "w1h"), ("cache_write_5m", "w5m"),
                    ("input", "in"), ("output", "out")))
    return row["cost_eq_m"] * 1_000_000


def _aggregate(rows):
    measured = [r for r in rows if r.get("measured", True) and r.get("calls")]
    cost = sum(_cost(r) for r in measured)
    calls = sum(r["calls"] for r in measured)
    hours = sum(r["active_hours"] for r in measured)
    starts = [r["first_ctx_k"] for r in measured if r.get("first_ctx_k") is not None]
    shares = None
    if cost and all(r.get("by_tool") is not None for r in measured):
        shares = {label: sum(_cost(r) * r["by_tool"].get(label, 0) for r in measured) / cost
                  for label, *_ in TOOL_CLASSES}
    return {"measured": len(measured), "unmeasured": [r["name"] for r in rows if not r.get("measured", True)],
            "calls": calls if measured else None, "active_hours": hours if measured else None,
            "cost_per_hour_m": cost / hours / 1_000_000 if hours else None,
            "calls_per_hour": calls / hours if hours else None,
            "cost_per_call_k": cost / calls / 1000 if calls else None,
            "first_ctx_k": median(starts) if starts else None,
            "one_tool_share": sum(r["one_tool_share"] * r["calls"] for r in measured) / calls
            if calls and all(r.get("one_tool_share") is not None for r in measured) else None,
            "by_tool": shares}


def _baseline(days):
    def values(key):
        return [d[key] for d in days if d.get(key) is not None]

    out = {k: median(v) if (v := values(k)) else None for k in METRICS}
    counts = {k: len(values(k)) for k in METRICS}
    shares = values("by_tool")
    out["by_tool"] = {label: median(s[label] for s in shares) for label, *_ in TOOL_CLASSES} if shares else None
    counts["by_tool"] = len(shares)
    return out, counts


def trend(days: int = DAYS, *, last: dt.date | None = None, host: str = "") -> dict:
    last = last or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).date()
    first = last - dt.timedelta(days=days - 1)
    docs = snapshots(first, last, host)
    identities = defaultdict(set)
    aliases = defaultdict(set)
    for doc in docs:
        for r in doc["sessions"]:
            if r.get("shoal") and r.get("slug"):
                identity = (r["shoal"], r["slug"])
                identities[doc["host"], r.get("id")].add(identity)
                aliases[doc["host"], r["shoal"].rsplit("-", 2)[0], r["slug"]].add(identity)

    def role(doc, row):
        if row.get("shoal") and row.get("slug"):
            return row["shoal"], row["slug"]
        if doc["v"] == 2:
            name = row.get("name", "")
            slug, short = _slug(name), name.partition("@")[2]
            matches = identities[doc["host"], row.get("id")] or aliases[doc["host"], short, slug]
            if len(matches) == 1:
                return next(iter(matches))
            if row.get("kind") == "role":
                return short, slug
        return None

    history = defaultdict(dict)
    daily = []
    latest = {}
    for doc in docs:
        host, day = doc["host"], doc["day"]
        latest[host] = day
        by_harness = defaultdict(list)
        by_role = defaultdict(list)
        for row in doc["sessions"]:
            harness = row.get("harness", "claude")
            unit = row.get("unit", "base-input")
            by_harness[harness, unit].append(row)
            if (owner := role(doc, row)) is not None:
                by_role[(*owner, harness, unit)].append(row)
        daily.append({"host": host, "day": day, "v": doc["v"],
                      "harnesses": [{"harness": h, "unit": u, **_aggregate(rows)}
                                    for (h, u), rows in sorted(by_harness.items())]})
        for key, rows in by_role.items():
            history[(host, *key)][day] = _aggregate(rows)
    roles = []
    for (host, shoal, slug, harness, unit), observed in sorted(history.items()):
        day = latest[host]
        if day not in observed:
            continue
        earlier = [d for date, d in observed.items() if date < day and d["measured"]]
        baseline, counts = _baseline(earlier)
        roles.append({"host": host, "day": day, "shoal": shoal, "slug": slug, "harness": harness, "unit": unit,
                      "current": observed[day], "median": baseline, "earlier_days": len(earlier), "samples": counts})
    return {"since": first.isoformat(), "until": last.isoformat(), "days": daily, "roles": roles}


def increases(role: dict, pct: float = CREEP_PCT) -> list[tuple]:
    """Each crossing as (driver, latest, median), in the display units for that driver."""
    now, base, samples = role["current"], role["median"], role["samples"]
    candidates = [("M/hour", now["cost_per_hour_m"], base["cost_per_hour_m"], "cost_per_hour_m", HOUR_PCT),
                  ("k/call", now["cost_per_call_k"], base["cost_per_call_k"], "cost_per_call_k", pct),
                  ("first context k", now["first_ctx_k"], base["first_ctx_k"], "first_ctx_k", pct)]
    if now.get("by_tool") is not None and base.get("by_tool") is not None:
        candidates += [(f"{label} share %", now["by_tool"][label] * 100, base["by_tool"][label] * 100, "by_tool", pct)
                       for label in COORDINATION
                       if now["by_tool"][label] - base["by_tool"][label] >= SHARE_POINTS / 100]
        whole = [sum(d["by_tool"][label] for label in COORDINATION) * 100 for d in (now, base)]
        if len(candidates) == 3 and whole[0] - whole[1] >= SHARE_POINTS:  # spread over several commands
            candidates.append(("coordination share %", *whole, "by_tool", pct))
    return [(label, value, middle) for label, value, middle, key, limit in candidates
            if samples[key] >= MIN_HISTORY and value is not None and middle is not None
            and value > middle * (1 + limit / 100)]


def alert(role: dict, pct: float = CREEP_PCT) -> str:
    drivers = increases(role, pct)
    if not drivers:
        return ""
    now, base = role["current"], role["median"]
    calls, old_calls = now["calls_per_hour"], base["calls_per_hour"]
    cost, old_cost = now["cost_per_call_k"], base["cost_per_call_k"]
    if cost > old_cost * (1 + pct / 100):
        kind = "dearer work"
    elif any(label == "M/hour" for label, _, _ in drivers):
        kind = "more work"
    else:
        kind = "same cost per call, spent differently"
    detail = ", ".join(f"{label} {value:.4g} vs {middle:.4g}" for label, value, middle in drivers)
    return (f"{role['slug']}@{role['shoal']} ({role['harness']}, {role['unit']}): {kind}, {detail}. "
            f"Calls/hour {calls:.4g} vs {old_calls:.4g}, k/call {cost:.4g} vs {old_cost:.4g}.")


def _line(row):
    def show(value, suffix=""):
        return "n/a" if value is None else f"{value:.4g}{suffix}"

    if row.get("measured") == 0:
        return "not measured"
    shares = row.get("by_tool")
    tools = ", ".join(f"{label} {show(share * 100, '%')}" for label, share in shares.items()) if shares else "n/a"
    one = row.get("one_tool_share")
    return (f"{show(row['cost_per_hour_m'])} M/hour, {show(row['calls_per_hour'])} calls/hour, "
            f"{show(row['cost_per_call_k'])} k/call, first context {show(row['first_ctx_k'], 'k')}, "
            f"one tool {show(None if one is None else one * 100, '%')}. Tool shares {tools}")


def render(doc: dict) -> str:
    lines = [f"Spend trend {doc['since']} through {doc['until']} UTC (per active session-hour)"]
    for day in doc["days"]:
        for r in day["harnesses"]:
            lines.append(f"{day['host']} {day['day']} {r['harness']} ({r['unit']})  {_line(r)}")
            if r["unmeasured"]:
                lines.append("  Not measured: " + ", ".join(r["unmeasured"]))
        if not day["harnesses"]:
            lines.append(f"{day['host']} {day['day']}  no session usage")
    if doc["roles"]:
        lines.append("Roles on each host's latest day and their prior daily median")
    for r in doc["roles"]:
        lines.extend([f"{r['host']} {r['day']} {r['slug']}@{r['shoal']} ({r['harness']}, {r['unit']})  {_line(r['current'])}",
                      f"  Median ({r['earlier_days']} earlier days)  {_line(r['median'])}"])
    if not doc["days"]:
        lines.append("No snapshots in the window.")
    return "\n".join(lines)
