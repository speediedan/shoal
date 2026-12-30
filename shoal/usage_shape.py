#!/usr/bin/env python3
"""Whether a provider changed its usage answer: each answer's paths and types against those seen before, never a value.

The meter reads only the fields it knows (`subscription_usage.normalize`), so a limit under a new field is silent: for
weeks Claude's answer carried a weekly limit of one model that no meter showed (2026-12-30). `observe` runs on every
direct reading. News is a path never seen for the provider, a section that was null until now, a field whose type
changed, or a path gone from an account's answers for GONE_H; each is told once, to the operator seat (`health.usage_news`).
The first answer of a provider is its baseline.

A list's entries are told apart by an enumerated label they carry (LABELS), the one part of a value that is kept.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import config  # noqa: E402

GONE_H = 6.0
LABELS = ("kind", "scope_key", "window", "key")
MAX_PATHS = 2000
_ID = re.compile(r"\d.*|[0-9a-fA-F-]{12,}")  # a key that is itself data: a date, a count, an id
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}|\d{1,3}[a-z]{1,3}")  # `weekly_scoped`, `5h`


def path() -> str:
    return os.path.join(config.data_root(), "_usage", "shape.json")


def _type(v) -> str:
    return ("null" if v is None else "boolean" if isinstance(v, bool) else "number" if isinstance(v, (int, float))
            else "text" if isinstance(v, str) else "list" if isinstance(v, list) else "object")


def paths(data, at: str = "", out: dict | None = None) -> dict[str, str]:
    """{path: type} of an answer: `a.b`, and `a[label]` for a list's entries."""
    out = {} if out is None else out
    if isinstance(data, dict):
        for k, v in data.items():
            k = "*" if _ID.fullmatch(str(k)) else "".join(c for c in str(k) if c.isprintable())[:60]
            _add(f"{at}.{k}" if at else k, v, out)
    elif isinstance(data, list):
        for v in data:
            got = [v[n] for n in LABELS if isinstance(v.get(n), str) and _LABEL.fullmatch(v[n])] if isinstance(v, dict) else []
            _add(f"{at}[{':'.join(got)}]", v, out)
    return out


def _add(p: str, v, out: dict) -> None:
    if len(out) >= MAX_PATHS:
        return
    if out.get(p) in (None, "null"):  # entries that share a label: the first that is not null gives the type
        out[p] = _type(v)
    paths(v, p, out)


def _parent(p: str) -> str:
    return p[:max(p.rfind("."), p.rfind("["), 0)]


def _tops(ps) -> list[str]:
    """The paths with no ancestor among them: a new section is told once, not field by field."""
    ps = set(ps)

    def under(p: str) -> bool:
        while p := _parent(p):
            if p in ps:
                return True
        return False
    return sorted(p for p in ps if not under(p))


def compare(rec: dict, key: str, got: dict[str, str], now: float) -> list[str]:
    """Take one answer of the account `key` into a provider's record ({path: {types, seen: {key: t}, gone}}); what
    changed, in words. The first answer changes nothing."""
    first, new, turned = not rec, [], []
    for p, ty in got.items():
        r = rec.get(p)
        if r is None:
            r = rec[p] = {"types": [ty], "seen": {}}
            new.append(p)
        elif ty not in r["types"]:
            real = [x for x in r["types"] if x != "null"]
            if ty != "null" and (real or ty in ("object", "list")):  # a scalar's first value is no news, a new section is
                turned.append(f"{p} (was {' or '.join(r['types'])}, now {ty})")
                new += [p] if not real else []
            r["types"].append(ty)
        r["seen"][key] = now
    gone = []
    for p, r in rec.items():
        if p in got or key not in r["seen"]:
            continue
        up = _parent(p)
        # its section is null or gone itself, or it is a plain list's entry (a list may be empty): nothing to say of it
        if up and got.get(up) not in ("object", "list") or p.endswith("[]"):
            r["seen"][key] = now
        elif now - r["seen"][key] >= GONE_H * 3600 and not r.get("gone"):
            r["gone"] = True
            gone.append(p)
    if first:
        return []
    named = {t.split(" (")[0] for t in turned}
    return ([f"new: {', '.join(x)}"] if (x := [p for p in _tops(new) if p not in named]) else []) + \
        ([f"changed: {', '.join(turned)}"] if turned else []) + ([f"gone: {', '.join(_tops(gone))}"] if gone else [])


def _edit(fn):
    """Run `fn(doc)` on the record under its lock and save it, whole."""
    f = path()
    config.guard_write(f)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    with open(f + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(f) as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            doc = {}
        if not isinstance(doc, dict) or doc.get("v") != 1:
            doc = {"v": 1, "providers": {}, "news": []}
        out = fn(doc)
        with open(f + ".tmp", "w") as fh:
            json.dump(doc, fh)
        os.replace(f + ".tmp", f)
        return out


def observe(provider: str, key: str, data, now: float) -> list[str]:
    """Compare one direct answer of `provider` (the account `key`) with those before, and keep what is new to be told."""
    got = paths(data)
    if not got:
        return []

    def fn(doc):
        said = compare(doc["providers"].setdefault(provider, {}), key, got, now)
        if said:
            doc["news"].append({"t": now, "provider": provider, "text": "; ".join(said)[:1200]})
        return said
    return _edit(fn)


def add_news(provider: str, text: str, now: float) -> None:
    """News of another kind for the same reader (quota_worth)."""
    _edit(lambda doc: doc["news"].append({"t": now, "provider": provider, "text": text[:1200], "plain": True}))


def tell(send) -> int:
    """Hand each untold piece of news to `send(text)`; one it returns False for, or fails on, stays for the next run."""
    try:
        with open(path()) as fh:
            if not json.load(fh).get("news"):
                return 0
    except (OSError, ValueError, AttributeError):
        return 0

    def fn(doc):
        left = []
        for n in doc["news"]:
            text = n["text"] if n.get("plain") else (
                f"The usage answer of {n['provider']} changed. {n['text']}. The meter reads only the fields it knows "
                "(subscription_usage.normalize): see whether a limit is missing from it")
            try:
                ok = send(text)
            except Exception:  # noqa: BLE001 - told at the next run
                ok = False
            if not ok:
                left.append(n)
        told, doc["news"] = len(doc["news"]) - len(left), left
        return told
    return _edit(fn)
