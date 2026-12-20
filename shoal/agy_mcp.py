#!/usr/bin/env python3
"""Host-local MCP server switching for Google Antigravity (`agy`) roles.

Unlike Claude, `agy` has no per-process MCP switch: every session on one home reads
`<home>/.gemini/config/mcp_config.json`, where `"disabled": true` means off and no `disabled` key (or
`false`) means on. Every `agy` turn shoal runs is a new process that reads that file at start, so a
switch takes effect on the next turn without restarting the role.

Only servers listed in `[agy_mcp] managed` are ever touched. Holds live in
`<agy state root>/mcp-holds.json` (protected by `mcp-holds.lock` via `fcntl.flock`):

    {"<shoal id>/<role>": {"servers": {"<name>": "<until UTC or '' for kept>"}, "account": "<acct>", "at": "<UTC>"}}

Every function here never raises: failures print a one-line warning to stderr so a turn always starts.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_harness  # noqa: E402
import config  # noqa: E402

SWITCH_TIMEOUT_S = 15


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _warn(msg: str) -> None:
    print(f"shoal agy_mcp: warning: {msg}", file=sys.stderr)


def holds_path() -> str:
    return os.path.join(agy_harness.state_root(), "mcp-holds.json")


def _lock_path() -> str:
    return os.path.join(agy_harness.state_root(), "mcp-holds.lock")


def _config_path(data_dir: str, account: str = "") -> str:
    if (os.path.basename(data_dir) == "antigravity-cli"
            and os.path.basename(os.path.dirname(data_dir)) == ".gemini"):
        gemini_dir = os.path.dirname(data_dir)
    else:
        home = agy_harness.turn_env(account).get("HOME") or os.path.expanduser("~")
        gemini_dir = os.path.join(home, ".gemini")
    return os.path.join(gemini_dir, "config", "mcp_config.json")


def _read_holds(path: str) -> dict:
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - corrupt holds file never blocks a turn
        _warn(f"could not read {path}: {str(exc)[:140]}")
        return {}


def _write_holds(path: str, holds: dict) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(holds, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def _normalize_servers(servers: dict | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, val in (servers or {}).items():
        s = str(name).strip()
        if not s:
            continue
        until = str(val.get("until") or "") if isinstance(val, dict) else str(val or "")
        out[s] = until
    return out


def set_holds(sid: str, slug: str, servers: dict | None, account: str = "") -> None:
    """Replace `<sid>/<slug>`'s entry in the host-local holds file. Empty `servers` removes it."""
    if not config.agy_mcp_managed():
        return
    try:
        os.makedirs(agy_harness.state_root(), exist_ok=True)
        with open(_lock_path(), "a+") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            path = holds_path()
            holds = _read_holds(path)
            key = f"{sid}/{slug}"
            norm = _normalize_servers(servers)
            if norm:
                holds[key] = {"servers": norm, "account": str(account or ""), "at": _now()}
            else:
                holds.pop(key, None)
            _write_holds(path, holds)
    except Exception as exc:  # noqa: BLE001 - never raise
        _warn(f"could not update holds for {sid}/{slug}: {str(exc)[:140]}")


def _prune_holds(holds: dict, now: str) -> tuple[dict, bool]:
    changed = False
    out: dict = {}
    for key, rec in holds.items():
        if not isinstance(rec, dict) or not isinstance(rec.get("servers"), dict):
            changed = True
            continue
        kept = {
            str(n): str(u or "")
            for n, u in rec["servers"].items()
            if isinstance(n, str) and (not u or str(u) > now)
        }
        if len(kept) != len(rec["servers"]):
            changed = True
        if kept:
            out[key] = {**rec, "servers": kept}
        else:
            changed = True
    return out, changed


def _switch_server(name: str, turn_on: bool, account: str) -> str:
    verb = "enable" if turn_on else "disable"
    try:
        r = subprocess.run(
            [agy_harness.agy_bin(), "mcp", verb, name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=SWITCH_TIMEOUT_S,
            env=agy_harness.turn_env(account),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _warn(f"`agy mcp {verb} {name}` failed: {str(exc)[:140]}")
        return ""
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()
        msg = detail[-1][:140] if detail else f"exit {r.returncode}"
        _warn(f"`agy mcp {verb} {name}` failed: {msg}")
        return ""
    return f"{verb}:{name}"


def sync(now: str = "") -> list[str]:
    """Drop expired holds and switch each managed server on or off per `agy` home via `agy mcp`.

    Reads current state from `<home>/.gemini/config/mcp_config.json` and calls the CLI only when a
    managed server's state differs from what the live holds require. Returns actions taken; never raises."""
    managed = config.agy_mcp_managed()
    if not managed:
        return []
    now = now or _now()
    managed_set = set(managed)
    actions: list[str] = []
    try:
        os.makedirs(agy_harness.state_root(), exist_ok=True)
        with open(_lock_path(), "a+") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            path = holds_path()
            holds, changed = _prune_holds(_read_holds(path), now)
            if changed:
                _write_holds(path, holds)

            homes: list[tuple[str, str]] = []
            seen_homes: set[str] = set()
            for acct, data_dir in agy_harness.agy_homes():
                cfg = _config_path(data_dir, acct)
                hkey = os.path.realpath(cfg)
                if hkey not in seen_homes:
                    seen_homes.add(hkey)
                    homes.append((acct, cfg))

            wanted: dict[str, set[str]] = {}
            for rec in holds.values():
                acct = str(rec.get("account") or "")
                env = agy_harness.turn_env(acct)
                data_dir = agy_harness.agy_data_dir(env.get("HOME", "") if acct else "")
                cfg = _config_path(data_dir, acct)
                hkey = os.path.realpath(cfg)
                held_managed = {n for n in rec["servers"] if n in managed_set}
                if held_managed:
                    wanted.setdefault(hkey, set()).update(held_managed)

            for acct, cfg in homes:
                want = wanted.get(os.path.realpath(cfg), set())
                try:
                    with open(cfg) as fh:
                        data = json.load(fh)
                except FileNotFoundError:
                    if want:
                        _warn(f"missing {cfg} while holding {', '.join(sorted(want))}")
                    continue
                except Exception as exc:  # noqa: BLE001 - unreadable config skips this home only
                    _warn(f"could not read {cfg}: {str(exc)[:140]}")
                    continue
                servers = data.get("mcpServers") if isinstance(data, dict) else None
                if not isinstance(servers, dict):
                    _warn(f"{cfg} has no mcpServers object")
                    continue
                for name in managed:
                    entry = servers.get(name)
                    if not isinstance(entry, dict):
                        continue
                    is_on = not bool(entry.get("disabled"))
                    should_on = name in want
                    if is_on == should_on:
                        continue
                    did = _switch_server(name, should_on, acct)
                    if did:
                        actions.append(did)
    except Exception as exc:  # noqa: BLE001 - never raise
        _warn(f"sync failed: {str(exc)[:140]}")
    return actions
