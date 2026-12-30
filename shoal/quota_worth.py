#!/usr/bin/env python3
"""What one point (one percent) of a Claude account's week is worth, in cost-equivalent tokens.

A plan of effort divides the points left by what the roles spend, so it rests on this number, and the provider can
change it without a word (a doubled allowance that ends, another weight for a model). It is measured, not assumed: the
rise of the account's weekly meter between two kept readings (`subscription_usage.samples`) against every call its
sessions made in between, on this host and each host with a route, weighted as in `context_cost.WEIGHTS`.

`shoal ui usage --worth` measures now and lists the recorded weeks. The health quorum records one measurement per
account about twice a day on the operator seat's host (`check`), and tells the seat when a new one leaves the earlier
ones by CHANGE_PCT. A record keeps the token classes and the models apart, so another weighting can be tried on it
later. Use outside these hosts (another computer, the web client) raises the meter and is not counted: it makes a point
look cheaper than it is.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import glob
import json
import os
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import config  # noqa: E402

EVERY_H = 12.0
RETRY_S = 3600
MIN_POINTS = 3.0  # a smaller rise is mostly rounding: wait for more
CHANGE_PCT = 25.0
COMPARE = 6  # with the median of this many earlier measurements, at least three
CLASSES = ("in", "read", "w1h", "w5m", "out")
SAME_RESET_S = 7200  # a reset time the provider reports a little differently is the same week


def record_path() -> str:
    return os.path.join(config.data_root(), "_usage", "worth.jsonl")


# ---- the tokens ------------------------------------------------------------------------------------------------------

def _classes(u: dict) -> list[int]:
    n = lambda d, k: int(d.get(k) or 0)  # noqa: E731
    cc = u.get("cache_creation") or {}
    w1h, w5m = n(cc, "ephemeral_1h_input_tokens"), n(cc, "ephemeral_5m_input_tokens")
    if not (w1h or w5m):
        w1h = n(u, "cache_creation_input_tokens")  # older records carry only the total
    return [n(u, "input_tokens"), n(u, "cache_read_input_tokens"), w1h, w5m, n(u, "output_tokens")]


def tokens(t0: float, t1: float) -> dict:
    """{account: {model: [calls, *CLASSES]}} of every Claude call on this host from t0 to t1, by the account whose state
    directory holds its transcript. A call is written once per content block, and again in a resumed copy of its
    session: it counts once, at its last record."""
    import accounts
    calls: dict[str, tuple] = {}
    for acct, base in accounts.homes("claude"):
        key = accounts.usage_key("claude", acct)
        for f in glob.iglob(os.path.join(glob.escape(base), "projects", "**", "*.jsonl"), recursive=True):
            try:
                if os.path.getmtime(f) < t0:
                    continue
                with open(f, errors="replace") as fh:
                    for line in fh:
                        if '"usage"' not in line or '"assistant"' not in line:
                            continue
                        try:
                            d = json.loads(line)
                            m = d.get("message") or {}
                            t = dt.datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00")).timestamp()
                            if t0 <= t < t1 and isinstance(m.get("usage"), dict) and m.get("id"):
                                calls[m["id"]] = (key, str(m.get("model") or "?"), _classes(m["usage"]))
                        except (ValueError, TypeError, AttributeError):
                            continue
            except OSError:
                continue
    out: dict = {}
    for key, model, c in calls.values():
        row = out.setdefault(key, {}).setdefault(model, [0] * (1 + len(CLASSES)))
        for i, v in enumerate([1, *c]):
            row[i] += v
    return out


def _ask(r: dict, t0: float, t1: float) -> dict | None:
    """tokens() on the host of a route; None when it does not answer (unreachable, or a shoal older than this)."""
    import routes
    from subscription_usage import MAX_BYTES
    try:
        p = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, "ui", "usage", "--tokens", str(t0), str(t1))],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        if p.returncode or len(p.stdout) > MAX_BYTES:
            return None
        return {str(k): {str(m): [int(c[i]) for i in range(1 + len(CLASSES))] for m, c in models.items()}
                for k, models in json.loads(p.stdout)["tokens"].items()}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None


def everywhere(t0: float, t1: float, silent: set | None = None) -> tuple[dict, list[str], list[str]]:
    """(tokens over this host and each host with a route, the hosts counted, the hosts that did not answer). The hosts
    are read at the same time; one in `silent` is not asked again, and one that does not answer is added to it."""
    import routes
    from concurrent.futures import ThreadPoolExecutor
    silent = set() if silent is None else silent
    ask = {s: r for s, r in routes.routes().items() if s not in silent}
    with ThreadPoolExecutor(max(len(ask), 1)) as pool:
        jobs = {s: pool.submit(_ask, r, t0, t1) for s, r in ask.items()}
        total, hosts = tokens(t0, t1), [config.server() or "here"]
        for server, job in jobs.items():
            got = job.result()
            if got is None:
                silent.add(server)
                continue
            hosts.append(server)
            for key, models in got.items():
                for model, c in models.items():
                    row = total.setdefault(key, {}).setdefault(model, [0] * (1 + len(CLASSES)))
                    for i, v in enumerate(c):
                        row[i] += v
    return total, sorted(hosts), sorted(silent)


def cost(models: dict) -> float:
    from context_cost import weighted_cost
    return sum(weighted_cost(c[1], c[2], c[5], c[3], c[4]) for c in models.values())


# ---- the meter -------------------------------------------------------------------------------------------------------

def stretch(samples: list, key: str, since: float = 0.0) -> dict | None:
    """The longest run of readings of the account's present week after `since`: {from, to, points, err, reset}. `err` is
    what rounding can hide: half a point at each end that was read in whole percents."""
    got = [(s["t"], *s["w"][f"{key}/week"]) for s in samples or [] if s.get("t", 0) >= since and f"{key}/week" in (s.get("w") or {})]
    if not got:
        return None
    last = got[-1]
    run = [g for g in got if (g[2] is None) == (last[2] is None) and (g[2] is None or abs(g[2] - last[2]) <= SAME_RESET_S)]
    if len(run) < 2:
        return None
    a, b = run[0], run[-1]
    err = sum(0.5 if float(x[1]).is_integer() else 0.05 for x in (a, b))
    return {"from": a[0], "to": b[0], "points": round(b[1] - a[1], 2), "err": round(err, 2), "reset": b[2]}


def measure(since: dict | None = None, now: float | None = None) -> list[dict]:
    """One measurement per Claude account whose meter rose since `since[account]` (default: its oldest kept reading)."""
    import accounts
    import subscription_usage as su
    now = time.time() if now is None else now
    spans = {}
    for acct in accounts.of("claude"):
        key = accounts.usage_key("claude", acct)
        s = stretch(su.samples(key), key, (since or {}).get(key, 0.0))
        if s and s["points"] > 0:
            spans[key] = s
    out, silent = [], set()
    for key, s in spans.items():
        total, hosts, missing = everywhere(s["from"], s["to"], silent)
        models = total.get(key) or {}
        c = cost(models)
        out.append({"t": now, "account": key, **s, "cost": round(c), "per_point": round(c / s["points"]),
                    "models": models, "hosts": hosts, "missing": missing})
    return out


# ---- the record ------------------------------------------------------------------------------------------------------

def records() -> list[dict]:
    out = []
    try:
        with open(record_path()) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    if isinstance(r, dict) and r.get("account") and r.get("per_point"):
                        out.append(r)
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def changed(new: dict, old: list[dict]) -> str:
    """What to tell when a measurement leaves the earlier ones of its account, counted on the same hosts; "" if not."""
    same = [r["per_point"] for r in old if r["account"] == new["account"] and r.get("hosts") == new["hosts"]][-COMPARE:]
    if len(same) < 3:
        return ""
    was = statistics.median(same)
    slack = 100 * new["err"] / new["points"]
    pct = 100 * (new["per_point"] / was - 1)
    if abs(pct) < CHANGE_PCT + slack:
        return ""
    return (f"One point of {new['account']}'s week is worth {new['per_point'] / 1e6:.1f}M cost-equivalent tokens now, "
            f"{was / 1e6:.1f}M in the {len(same)} measurements before ({pct:+.0f}%; {new['points']:g} points over "
            f"{(new['to'] - new['from']) / 3600:.0f} h). Plans of effort that count points need the new number; "
            "`shoal ui usage --worth` lists the measurements")


def check(now: float | None = None, measure_=None) -> list[dict]:
    """Record a measurement of each account whose last one ended EVERY_H ago or more, once its week rose MIN_POINTS.
    One process at a time; a run that finds nothing due only reads the record's last lines. What a health run calls."""
    import accounts
    import usage_shape
    now = time.time() if now is None else now
    path = record_path()
    config.guard_write(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        lock.seek(0)
        try:
            tried = float(lock.read() or 0)
        except ValueError:
            tried = 0.0
        old = records()
        last = {r["account"]: r["to"] for r in old}
        keys = [accounts.usage_key("claude", a) for a in accounts.of("claude")]
        if now - tried < RETRY_S or not any(now - last.get(k, 0) >= EVERY_H * 3600 for k in keys):
            return []
        lock.seek(0)
        lock.truncate()
        lock.write(str(now))
        lock.flush()
        new = [r for r in (measure_ or measure)(last, now) if r["points"] >= MIN_POINTS and r["cost"] > 0
               and now - last.get(r["account"], 0) >= EVERY_H * 3600]
        with open(path, "a") as fh:
            for r in new:
                fh.write(json.dumps(r) + "\n")
        for r in new:
            if said := changed(r, old):
                usage_shape.add_news("claude", said, now)
        return new


def weeks(rows: list[dict]) -> list[dict]:
    """The records summed by account and week (their reset), the newest week last."""
    by: dict = {}
    for r in rows:
        k = (r["account"], round((r.get("reset") or 0) / SAME_RESET_S))
        w = by.setdefault(k, {"account": r["account"], "reset": r.get("reset"), "points": 0.0, "cost": 0, "n": 0, "missing": set()})
        w["points"] += r["points"]
        w["cost"] += r["cost"]
        w["n"] += 1
        w["missing"] |= set(r.get("missing") or [])
    return [dict(w, points=round(w["points"], 1), per_point=round(w["cost"] / w["points"]), missing=sorted(w["missing"]))
            for w in sorted(by.values(), key=lambda w: (w["account"], w["reset"] or 0)) if w["points"] > 0]


def cmd(a) -> int:
    if a.tokens:
        print(json.dumps({"tokens": tokens(*a.tokens)}))
        return 0
    now, wk = measure(), weeks(records())
    if a.json:
        print(json.dumps({"now": now, "weeks": wk}))
        return 0
    print("One point of a Claude week, in millions of cost-equivalent tokens (context_cost.WEIGHTS)")
    for r in now:
        lo, hi = (r["cost"] / (r["points"] + s * r["err"]) / 1e6 for s in (1, -1)) if r["points"] > r["err"] else (0, 0)
        print(f"  {r['account']}: {r['per_point'] / 1e6:.1f}M" + (f" ({lo:.1f} to {hi:.1f})" if hi else " (too small a rise to say)")
              + f", from {r['points']:g} points over the last {(r['to'] - r['from']) / 3600:.0f} h on {', '.join(r['hosts'])}"
              + (f"; NOT counted: {', '.join(r['missing'])}" if r["missing"] else ""))
    if not now:
        print("  no rise of a weekly meter in the kept readings")
    for w in wk:
        end = dt.datetime.fromtimestamp(w["reset"], dt.timezone.utc).strftime("%Y-%m-%d") if w["reset"] else "?"
        print(f"  {w['account']}, week to {end}: {w['per_point'] / 1e6:.1f}M, from {w['points']:g} points in {w['n']} "
              "measurement(s)" + (f"; not counted at times: {', '.join(w['missing'])}" if w["missing"] else ""))
    return 0
