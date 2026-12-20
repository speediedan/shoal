"""MCP servers a Claude role adds to its own list for as long as it needs them (`shoal mcp`).

A Claude session shoal starts may load only the servers its host lists for it (`config.claude_mcp`), since each one is
announced again at every wake. A role that needs another says so here: the request is a `mcp-servers` event in the ledger,
so it holds across restarts and hosts, until the role drops it or its end comes (`--keep` for a standing duty: none).
A running session cannot take a server in, so the quorum restarts the role from its start doc at its next quiet boundary
(health.py, condition `context-restart`, key `mcp:<session>`), and the launch adds what the ledger holds. Dropping or
ending one restarts nobody: the next start is without it."""
from __future__ import annotations

import datetime
import json
import os
import sys

import config
import maintenance

EVENT = "mcp-servers"
DEFAULT_H = 24.0


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def catalog(account: str = "") -> list[str]:
    """The names a role on this host can ask for: `[claude_mcp.servers]`, the servers configured in the account's
    client, and the client's own two."""
    import backends
    return sorted({*config.claude_mcp_servers(), *backends.claude_configured_mcp(account), *backends.CLAUDE_OWN_MCP})


def held(view, slug: str, now: str = "") -> dict[str, dict]:
    """{name: {"until" ("" for none), "why", "at", "session"}} the role added and still holds."""
    now = now or _now()
    got = (view.mcp.get(slug) or {}).get("servers") if view is not None else None
    return {n: d for n, d in (got or {}).items() if isinstance(d, dict) and (not d.get("until") or d["until"] > now)}


def base(slug: str) -> list[str] | None:
    """The host's list for the role, None when its sessions load every server."""
    return config.claude_mcp(slug, resolve=False)


def at_launch(spec, role, led=None) -> tuple[str, ...]:
    """What a launch of the role adds to its host's list; () when the ledger cannot be read (a launch never fails on it).

    For a Google role with `[agy_mcp] managed` set, refreshes its host-local holds from the ledger and syncs so an add
    written on another host (or by the operator with `--by`) takes effect at launch; still returns ()."""
    if role.ecosystem == "google":
        if not config.agy_mcp_managed():
            return ()
        from ledger import Ledger, View
        import agy_mcp
        try:
            led = led or Ledger(spec.sid, root=spec.ledger_dir or None, sync=False)
            agy_mcp.set_holds(spec.sid, role.slug, held(View(led, spec), role.slug), role.account)
            agy_mcp.sync()
        except Exception as exc:  # noqa: BLE001
            print(f"  WARNING: the MCP servers {role.slug} added could not be refreshed ({str(exc)[:120]})")
        return ()
    if role.ecosystem != "claude" or base(role.slug) is None:
        return ()
    from ledger import Ledger, View
    try:
        led = led or Ledger(spec.sid, root=spec.ledger_dir or None, sync=False)
        return tuple(sorted(held(View(led, spec), role.slug)))
    except Exception as exc:  # noqa: BLE001
        print(f"  WARNING: the MCP servers {role.slug} added could not be read ({str(exc)[:120]}): started with its host's list")
        return ()


def pending(view, role) -> list[str]:
    """What the role's running session asked for and cannot have loaded: it was started before it asked."""
    if role.ecosystem != "claude" or not role.session or base(role.slug) is None:
        return []
    return sorted(n for n, d in held(view, role.slug).items() if d.get("session") == role.session)


def _until(d: dict) -> str:
    return f"until {d['until']}" if d.get("until") else "kept"


def brief_line(role, sid: str) -> str:
    """For the brief of a Claude role with a list, or a Google role with managed servers: what it has, what it can add,
    and how. "" for any other role."""
    if role.ecosystem == "google":
        managed = config.agy_mcp_managed()
        if not managed:
            return ""
        return (f"\n\nMCP SERVERS: {', '.join(managed)} are off unless added (while on, every session on this home sees "
                f"their tools). If your work needs one, add it: `{config.cli()} mcp add <name> --shoal {sid} "
                f"--slug {role.slug} --why \"<for what>\" --for <n>h` (default {DEFAULT_H:g} h, or `--keep` for a "
                f"standing duty). It counts from your next turn (end this turn with a short wait if you need it now). "
                f"`mcp drop <name>` when done.\n")
    own = base(role.slug) if role.ecosystem == "claude" else None
    if own is None:
        return ""
    more = [n for n in catalog(role.account) if n not in own]
    if not more:
        return ""
    return (f"\n\nMCP SERVERS: your session starts with {', '.join(own) or 'none'}, plus any you added (`next` lists them). "
            f"Left out here, so their tools are missing and no tool search finds them: {', '.join(more)}. If your work needs one, add "
            f"it yourself: `{config.cli()} mcp add <name> --shoal {sid} --slug {role.slug} --why \"<for what>\"` ("
            f"{DEFAULT_H:g} h; `--for <n>h`, or `--keep` for a standing duty), then put the work in your start doc and end "
            f"your turn asleep: you are restarted from the doc with the server loaded. `mcp drop <name>` when done.\n")


def lines(view, role, sid: str) -> list[str]:
    """For `next`: what waits for a restart (Claude), what is held, and for Google roles what can be added."""
    if role is not None and role.ecosystem == "google":
        managed = config.agy_mcp_managed()
        if not managed:
            return []
        have = held(view, role.slug)
        out = []
        if have:
            on = [f"{n} ({_until(d)}: {d.get('why', '')})" for n, d in sorted(have.items())]
            out.append(f"MCP SERVERS you added (on from next turn): {'; '.join(on)}. Done with one: `{config.cli()} mcp "
                       f"drop <name> --shoal {sid} --slug {role.slug}`")
        off = [n for n in managed if n not in have]
        if off:
            out.append(f"MCP SERVERS off unless added: {', '.join(off)}. Add one: `{config.cli()} mcp add <name> "
                       f"--shoal {sid} --slug {role.slug} --why \"<for what>\" --for <n>h` (counts from your next "
                       f"turn; drop when done)")
        return out
    if role is None or role.ecosystem != "claude" or base(role.slug) is None:
        return []
    have, wait = held(view, role.slug), pending(view, role)
    out = []
    if wait:
        out.append(f"MCP ADD PENDING: {', '.join(wait)}: loads when you are restarted from your start doc, at your next quiet "
                   f"boundary. Write in the doc what you need it for, then `queue --idle --restart-ready` (or your wait "
                   f"plus `--restart-ready`) and end the turn")
    on = [f"{n} ({_until(d)}: {d.get('why', '')})" for n, d in sorted(have.items()) if n not in wait]
    if on:
        out.append(f"MCP SERVERS you added: {'; '.join(on)}. Done with one: `{config.cli()} mcp drop <name> --shoal {sid} "
                   f"--slug {role.slug}`")
    return out


def _cmd_mcp_google(a, spec, role, led, view, caller: str) -> int:
    from ledger import SYSTEM_WRITER, LedgerError
    from roles import host_of, is_local
    managed = config.agy_mcp_managed()
    if not managed:
        print(f"{role.slug}: this host manages no MCP servers for Google roles ([agy_mcp] managed is unset): "
              f"there is nothing to add or drop")
        return 0
    have = held(view, role.slug)
    if a.what == "list":
        if a.json:
            print(json.dumps({"managed": managed, "added": have, "pending": [], "available": managed}))
            return 0
        print(f"{role.slug}: managed MCP servers (off unless added): {', '.join(managed)}")
        for n, d in sorted(have.items()):
            print(f"  added: {n} ({_until(d)}): {d.get('why', '')}")
        print(f"  can be added: {', '.join(n for n in managed if n not in have) or 'none'}")
        return 0
    names = list(dict.fromkeys(n.strip() for n in ",".join(a.names).split(",") if n.strip()))
    if not names:
        print("ERROR: name a server (`shoal mcp list` shows them)")
        return 2
    now, new = _now(), dict(have)
    local = is_local(role, spec)
    where = host_of(role, spec)
    if a.what == "drop":
        gone = [n for n in names if new.pop(n, None) is not None]
        miss = [n for n in names if n not in gone]
        if miss:
            print(f"not added by {role.slug}, so nothing to drop: {', '.join(miss)}")
        if not gone:
            return 2
        if local:
            said = f"dropped {', '.join(gone)}: off for this host from the next turn once no other role holds it"
        else:
            said = f"dropped {', '.join(gone)}: {role.slug} runs on {where}, so the switch follows at that role's next launch"
    else:
        bad = [n for n in names if n not in managed]
        if bad:
            print(f"ERROR: this host manages no Google MCP server {', '.join(map(repr, bad))}; it manages "
                  f"{', '.join(managed)} ([agy_mcp] managed in the host config)")
            return 2
        why = " ".join(a.why.split())
        if not why:
            print("ERROR: --why: say what the server is needed for (the next session and the operator read it)")
            return 2
        try:
            until = "" if a.keep else maintenance.parse_until("+" + a.hours.lstrip("+"))
        except ValueError:
            print(f"ERROR: --for {a.hours!r}: give a time such as 6h or 90m")
            return 2
        for n in names:
            new[n] = {"until": until, "why": why[:300], "at": now, "session": (have.get(n) or {}).get("session", role.session)}
        if local:
            end_txt = f"it goes off at {until}" if until else "it stays on until dropped"
            said = (f"added {', '.join(names)} ({_until(new[names[0]])}): on for this host from your next turn: "
                    f"end this turn with a short wait if you need it now; `mcp drop {', '.join(names)}` when done, "
                    f"or {end_txt}")
        else:
            said = (f"added {', '.join(names)} ({_until(new[names[0]])}): {role.slug} runs on {where}, "
                    f"so the switch follows at that role's next launch")
    if a.dry_run:
        print(f"[dry-run] {said}")
        return 0
    try:
        led.append(SYSTEM_WRITER, "system", event=EVENT, role=role.slug, servers=new, set_by=a.by or caller or role.slug,
                   note=f"{a.what} {','.join(names)}")
    except LedgerError as exc:
        print(f"ERROR: {exc}")
        return 4
    if local:
        import agy_mcp
        agy_mcp.set_holds(spec.sid, role.slug, new, role.account)
        agy_mcp.sync(now)
    print(said)
    return 0


def cmd_mcp(a) -> int:
    import ledger_cli
    from ledger import SYSTEM_WRITER, LedgerError, View
    spec = ledger_cli._spec(a)
    role = spec.role(a.slug) if spec else None
    if role is None:
        print(f"ERROR: no role {a.slug!r} in shoal {a.sid}")
        return 2
    caller = ledger_cli.session_role(spec)
    if a.what != "list" and caller and caller != role.slug:
        print(f"ERROR: this is {caller}'s session: a role changes its own MCP servers only (nothing written)")
        return 3
    try:
        led = ledger_cli._ledger(a, spec)
        if led.sync:
            led.pull()
    except LedgerError as exc:
        print(f"ERROR: {exc}")
        return 4
    view = View(led, spec)
    if role.ecosystem == "google":
        return _cmd_mcp_google(a, spec, role, led, view, caller)
    own, have = base(role.slug), held(view, role.slug)
    if role.ecosystem != "claude" or own is None:
        print(f"{role.slug}: " + (f"a {role.ecosystem} session is not limited by shoal" if role.ecosystem != "claude" else
                                  "its sessions load every MCP server of this host") + ": there is nothing to add or drop")
        return 0
    if a.what == "list":
        if a.json:
            print(json.dumps({"host": own, "added": have, "pending": pending(view, role), "available": catalog(role.account)}))
            return 0
        print(f"{role.slug}: from the host: {', '.join(own) or 'none'}")
        for n, d in sorted(have.items()):
            print(f"  added: {n} ({_until(d)}): {d.get('why', '')}" + (" [loads at the next restart]" if n in pending(view, role) else ""))
        print(f"  can be added: {', '.join(n for n in catalog(role.account) if n not in own and n not in have) or 'none'}")
        return 0
    names = list(dict.fromkeys(n.strip() for n in ",".join(a.names).split(",") if n.strip()))
    if not names:
        print("ERROR: name a server (`shoal mcp list` shows them)")
        return 2
    now, new = _now(), dict(have)
    if a.what == "drop":
        gone = [n for n in names if new.pop(n, None) is not None]
        miss = [n for n in names if n not in gone]
        if miss:
            print(f"not added by {role.slug}, so nothing to drop: {', '.join(miss)}")
        if not gone:
            return 2
        said = f"dropped {', '.join(gone)}: your next start is without it; nothing restarts now"
    else:
        known = catalog(role.account)
        bad = [n for n in names if n not in known]
        if bad:
            print(f"ERROR: this host knows no MCP server {', '.join(map(repr, bad))}; it has {', '.join(known)}. Another one is "
                  f"the operator's to add ([claude_mcp.servers] in the host config)")
            return 2
        why = " ".join(a.why.split())
        if not why:
            print("ERROR: --why: say what the server is needed for (the next session and the operator read it)")
            return 2
        try:
            until = "" if a.keep else maintenance.parse_until("+" + a.hours.lstrip("+"))
        except ValueError:
            print(f"ERROR: --for {a.hours!r}: give a time such as 6h or 90m")
            return 2
        names = [n for n in names if n not in own]
        if not names:
            print(f"{role.slug}'s host list has it already: nothing to add")
            return 0
        for n in names:  # one already loaded keeps the session it was asked in: a longer time restarts nobody
            new[n] = {"until": until, "why": why[:300], "at": now, "session": (have.get(n) or {}).get("session", role.session)}
        fresh = [n for n in names if new[n]["session"] == role.session]
        said = f"added {', '.join(names)} ({_until(new[names[0]])})" + (
            ". It loads when you are restarted from your start doc: write there what you need it for, then end your turn with "
            "`queue --idle --restart-ready` (or your wait plus `--restart-ready`). One call only? `claude -p` with "
            "`--allowedTools` from your shell needs no restart" if fresh else ": loaded already, no restart")
    if a.dry_run:
        print(f"[dry-run] {said}")
        return 0
    try:
        led.append(SYSTEM_WRITER, "system", event=EVENT, role=role.slug, servers=new, set_by=a.by or caller or role.slug,
                   note=f"{a.what} {','.join(names)}")
    except LedgerError as exc:
        print(f"ERROR: {exc}")
        return 4
    print(said)
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("mcp", help="the MCP servers of a Claude or Google role: list, add or drop them")
    p.add_argument("what", choices=["list", "add", "drop"])
    p.add_argument("names", nargs="*", help="server names, as `mcp list` prints them")
    config.add_id_arg(p, required=True)
    p.add_argument("--slug", default=os.environ.get("SHOAL_SLUG", ""), help="the role (default $SHOAL_SLUG)")
    p.add_argument("--why", default="", help="add: what it is needed for")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--for", dest="hours", default=f"{DEFAULT_H:g}h", help="add: how long, such as 6h (default 24h)")
    g.add_argument("--keep", action="store_true", help="add: until dropped, across restarts: for a standing duty")
    p.add_argument("--by", default="", help="who writes it, when not the role itself")
    p.add_argument("--json", action="store_true")
    p.add_argument("--spec", default="")
    p.add_argument("--ledger-dir", default="")
    p.add_argument("--no-sync", action="store_true", help="local clone only (tests/offline)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_mcp)


if __name__ == "__main__":
    sys.exit("run `shoal mcp`")
