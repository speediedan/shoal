#!/usr/bin/env python3
"""Host maintenance windows: a deliberate reboot, reset or hang test on one host (architecture doc §5.3).

A lease and a pool reservation are held locks, so each one dies with the boot it protects (measured 2026-11-07: a
watchdog test's GPU hold ended at its first reboot, every lane pre-check then passed, and a two-card job started 13 s
before the planned reset). A window is therefore recorded where reboots cannot end it:

- a marker on the host itself, `<data root>/_pool/maintenance.json`, read there by `pool reserve`, the pool probe
  (so `pool status` and placement read the host as ineligible) and `job run` started on that host;
- a `maintenance:<server>` mode event in every shoal ledger of the clone the command runs from, so `next` on any host
  prints it, `job run --on/--place` refuses the host, and health holds that host's silence page.

    shoal maintenance on --server S --until <ISO|+90m|+2h> --note "<why>" [--wake]
    shoal maintenance off --server S
    shoal maintenance status [--server S] [--json]

A window ends at `off` or at `--until`, whichever comes first, so a forgotten `off` does not hold a host for good.

A SERVICE window (`--service <harness>:<account>`, what `shoal host-restart` opens while it replaces that service) is
narrower: the host stays eligible for jobs, reservations and placement (a job is a unit of its own and survives the
service), and only the sessions of that service on the host are affected. Every watcher of an affected local role holds
its wakes (`maintenance:<service>`, shown by `next` and `show`) instead of delivering into a daemon going away, and the
health quorum treats the role's dead worker, silence and dead watcher as expected (no wake, restart, re-arm or page)
until the window ends. Its marker is `<data root>/_pool/service-maintenance.json` (one record per service), and each
shoal ledger gets a `service-maintenance:<server>/<service>` mode event.

    shoal maintenance on --service claude:<account> [--server S] --until <ISO|+30m> --note "<why>"
    shoal maintenance off --service claude:<account> [--server S]
    shoal maintenance status --service claude:<account> [--server S] [--json]
"""
from __future__ import annotations

import datetime
import glob
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402

MODE_PREFIX = "maintenance:"
SERVICE_MODE_PREFIX = "service-maintenance:"  # not under MODE_PREFIX: a service window never reads as a host window
HOLD_PREFIX = "maintenance:"  # a watcher's hold reason in a service window: `maintenance:<service>`


def utc(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(ts: str) -> float | None:
    try:
        return datetime.datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def parse_until(text: str, now: float | None = None) -> str:
    """An ISO UTC time, or `+<n>m` / `+<n>h` from now, as ISO UTC. Raises ValueError."""
    now = time.time() if now is None else now
    m = re.fullmatch(r"\+(\d+(?:\.\d+)?)([mh])", (text or "").strip())
    if m:
        return utc(now + float(m.group(1)) * (60 if m.group(2) == "m" else 3600))
    t = _epoch(text)
    if t is None:
        raise ValueError(f"--until {text!r}: give an ISO UTC time (YYYY-MM-DDTHH:MM:SSZ) or +<n>m / +<n>h")
    if t <= now:
        raise ValueError(f"--until {text} is already past")
    return utc(t)


def active(rec: dict | None, now: float | None = None) -> bool:
    """True while a window is on and its `until` has not passed."""
    if not isinstance(rec, dict) or rec.get("state") != "on":
        return False
    end = _epoch(rec.get("until") or "")
    return end is None or (time.time() if now is None else now) < end


def describe(rec: dict) -> str:
    note = f": {rec['note']}" if rec.get("note") else ""
    return f"{rec.get('server') or '?'} under maintenance until {rec.get('until') or '(no end)'}{note}"


# ---- the marker on the host itself ----------------------------------------------------------------

def marker_path() -> str:
    return os.path.join(config.data_root(), "_pool", "maintenance.json")


def read_local(now: float | None = None) -> dict | None:
    """This host's window while it is active, else None."""
    try:
        with open(marker_path()) as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    return rec if active(rec, now) else None


def write_local(state: str, until: str = "", note: str = "", by: str = "user") -> dict:
    rec = {"server": config.server(), "state": state, "until": until, "note": note, "by": by, "ts": utc(time.time())}
    p = marker_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as fh:
        json.dump(rec, fh, indent=1)
    os.replace(p + ".tmp", p)
    return rec


# ---- the ledger's view, for every host --------------------------------------------------------------

def from_view(view, server: str, now: float | None = None) -> dict | None:
    """The active window the ledger records for `server`, else None."""
    e = (getattr(view, "modes", None) or {}).get(MODE_PREFIX + server)
    return e if active(e, now) else None


def all_from_view(view, now: float | None = None) -> list[dict]:
    return [e for k, e in sorted((getattr(view, "modes", None) or {}).items())
            if k.startswith(MODE_PREFIX) and active(e, now)]


def from_events(events, server: str, now: float | None = None) -> dict | None:
    """As from_view, from raw ledger events (health's host beats read events, not a view)."""
    last = None
    for e in events:
        if e.get("type") == "system" and e.get("mode") == MODE_PREFIX + server and e.get("by") == "user":
            if last is None or str(e.get("ts", "")) >= str(last.get("ts", "")):
                last = e
    return last if active(last, now) else None


def banner(view, now: float | None = None) -> str:
    lines = [f"HOST MAINTENANCE: {describe(e)}. Start nothing there (no job, block, lease or reservation) until it "
             f"ends; work elsewhere goes on" for e in all_from_view(view, now)]
    return "\n".join(lines)


def server_of(target: str) -> str:
    """The server name for an ssh target or a route name (`user@host` is matched to a route by its `ssh`)."""
    import routes
    if not target:
        return config.server()
    rs = routes.routes()
    if target in rs:
        return target
    for name, r in rs.items():
        if str(r.get("ssh")) == target:
            return name
    host = target.split("@", 1)[-1]
    return host if host in rs or host == config.server() else host


def refusal(view, target: str = "", now: float | None = None) -> str:
    """Why work must not start on `target` (an ssh target, route name, or "" for this host), or ""."""
    server = server_of(target)
    rec = from_view(view, server, now) if view is not None else None
    if rec is None and server == config.server():
        rec = read_local(now)
    return f"{describe(rec)} (`shoal maintenance status`)" if rec else ""


# ---- service windows ------------------------------------------------------------------------------

def parse_service(text: str, normalize: bool = True) -> str:
    """`<harness>:<account>` as a canonical service key: the harness, and the account as `accounts.name` shows it (the
    harness's own name for its default account). A bare harness means its default account. `normalize`: check the
    account against this host's declared accounts (a remote host's are its own). Raises ValueError."""
    harness, _, acct = (text or "").strip().partition(":")
    harness, acct = harness.strip(), acct.strip()
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", harness):
        raise ValueError(f"--service {text!r}: give <harness>:<account>, as `claude:<account>`")
    if normalize:
        import accounts
        acct = accounts.name(harness, accounts.normalize(harness, acct))
    acct = acct or harness
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", acct):
        raise ValueError(f"--service {text!r}: the account is not a plain name")
    return f"{harness}:{acct}"


def service_of(ecosystem: str, account: str = "") -> str:
    """The service key the sessions of `ecosystem` on `account` belong to (`claude:<account>`)."""
    import accounts
    return f"{ecosystem}:{accounts.name(ecosystem, account or '')}"


def service_marker_path() -> str:
    return os.path.join(config.data_root(), "_pool", "service-maintenance.json")


def _service_doc() -> dict:
    try:
        with open(service_marker_path()) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def read_services(now: float | None = None) -> dict[str, dict]:
    """This host's service windows while they are on: {service: record}."""
    return {k: v for k, v in sorted(_service_doc().items()) if active(v, now)}


def write_service(service: str, state: str, until: str = "", note: str = "", by: str = "user") -> dict:
    """Turn one service window on or off in this host's marker (ended windows are dropped as it is written)."""
    rec = {"server": config.server(), "service": service, "state": state, "until": until, "note": note, "by": by,
           "ts": utc(time.time())}
    d = {k: v for k, v in _service_doc().items() if active(v) and k != service}
    if state == "on":
        d[service] = rec
    p = service_marker_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as fh:
        json.dump(d, fh, indent=1)
    os.replace(p + ".tmp", p)
    return rec


def describe_service(rec: dict) -> str:
    note = f": {rec['note']}" if rec.get("note") else ""
    return (f"{rec.get('service') or '?'} on {rec.get('server') or '?'} under service maintenance until "
            f"{rec.get('until') or '(no end)'}{note}")


def service_hold(role, spec=None, now: float | None = None) -> str:
    """`maintenance:<service>` while a service window on this host covers the role's sessions (its harness and account),
    else "": its watcher holds its wakes, and health holds its ladders. Never raises."""
    try:
        if role is None or not getattr(role, "session", "") or not getattr(role, "ecosystem", ""):
            return ""
        if spec is not None:
            from roles import is_local
            if not is_local(role, spec):
                return ""
        wins = read_services(now)
        key = service_of(role.ecosystem, getattr(role, "account", "") or "") if wins else ""
        return HOLD_PREFIX + key if key in wins else ""
    except Exception:  # noqa: BLE001 - an unreadable marker never holds a wake
        return ""


def service_banner(view, now: float | None = None) -> str:
    lines = [f"SERVICE MAINTENANCE: {describe_service(e)}. Its sessions there are stopped between turns and resumed with "
             f"their context; jobs and reservations go on. End your turn at a clean boundary"
             for k, e in sorted((getattr(view, "modes", None) or {}).items())
             if k.startswith(SERVICE_MODE_PREFIX) and active(e, now)]
    return "\n".join(lines)


def set_service(server: str, service: str, state: str, until: str = "", note: str = "", by: str = "user",
                local_only: bool = False, no_sync: bool = False, say=print) -> int:
    """A service window on or off: the marker on `server` (through its route when it is another host), then a mode event
    in every shoal ledger of this clone. 0, or 2 when the marker could not be set."""
    if server == config.server():
        write_service(service, state, until, note, by=by)
    else:
        args = ["maintenance", state, "--service", service, "--server", server, "--local"] + (
            ["--until", until, "--note", note] if state == "on" else [])
        rc, out = _remote(server, args)
        if rc != 0:
            say(f"ERROR: could not set the service window on {server}: {out[-300:]}")
            return 2
    if local_only:
        return 0
    _ledger_events(by, SERVICE_MODE_PREFIX + f"{server}/{service}", f"service maintenance {state} {server} {service}",
                   no_sync, say, server=server, service=service, state=state, until=until or None, note=note or None)
    return 0


def _ledger_events(by: str, mode: str, subject: str, no_sync: bool, say, wake_text: str = "", **fields) -> bool:
    """One `system` mode event in every live shoal ledger of this clone (and a woken broadcast with `wake_text`)."""
    from ledger import Ledger, LedgerError, sync_push
    from roles import ShoalSpec
    roots = set()
    for path in _specs():
        try:
            spec = ShoalSpec.load(path)
            if getattr(spec, "retired_utc", ""):
                continue
            led = Ledger(spec.sid, root=spec.ledger_dir)
            led.append(by, "system", mode=mode, _commit=False, **fields)
            if wake_text:
                led.append(by, "msg", to="*", kind="info", wake=True, _commit=False, text=wake_text)
            led.commit_own(by, f"{spec.sid} {subject}")
            roots.add(led.root if led.sync else "")
        except (LedgerError, OSError, ValueError) as exc:
            say(f"WARNING: {os.path.basename(os.path.dirname(path))}: {exc}")
    return all(sync_push(r) for r in roots if r) if not no_sync else True


# ---- the command --------------------------------------------------------------------------------

def _specs() -> list[str]:
    return sorted(glob.glob(os.path.join(config.ledger_dir(), "shoals", "*", "shoal.json")))


def _remote(server: str, args: list[str], timeout: float = 60) -> tuple[int, str]:
    import subprocess
    import routes
    r = routes.route(server)
    if r is None:
        return 2, f"no route to {server} (`[hosts.{server}]` in the host config)"
    try:
        p = subprocess.run(routes.ssh_argv(r) + [routes.remote_cmd(r, *args)], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, str(exc)
    return p.returncode, (p.stdout + p.stderr).strip()


def cmd_maintenance(a) -> int:
    from ledger import Ledger, LedgerError, View, sync_push
    from roles import ShoalSpec
    now = time.time()
    server = a.server or config.server()
    local = server == config.server()
    if getattr(a, "service", ""):
        return cmd_service(a, server, local, now)
    if a.state == "status":
        if a.local or local:
            rec = read_local(now)
            if a.json:
                print(json.dumps(rec or {"server": config.server(), "state": "off"}))
            else:
                print(describe(rec) if rec else f"{config.server()}: no maintenance window")
            return 0
        rc, out = _remote(server, ["maintenance", "status", "--local", "--json"])
        try:
            rec = json.loads(out.splitlines()[-1]) if rc == 0 and out else None
        except ValueError:
            rec, rc = None, 2
        if a.json or rc != 0:
            print(out if rc == 0 else f"ERROR: could not read {server}'s window: {out[-300:]}")
        else:
            print(describe(rec) if active(rec) else f"{server}: no maintenance window")
        return 0 if rc == 0 else 2
    until = ""
    if a.state == "on":
        try:
            until = parse_until(a.until, now)
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 1
        if not a.note:
            print("ERROR: maintenance on needs --note (what the window is for)")
            return 1
    what = f"maintenance on {server} until {until}: {a.note}" if a.state == "on" else f"maintenance off on {server}"
    if a.dry_run:
        print(f"[dry-run] {what}: marker on {server}" + ("" if a.local else f", mode event in {len(_specs())} shoal(s)"))
        return 0
    # the marker first: it is what holds through the host's reboots
    if a.local or local:
        write_local(a.state, until, a.note or "", by="user")
    else:
        args = ["maintenance", a.state, "--server", server, "--local"] + (["--until", until, "--note", a.note] if until else [])
        rc, out = _remote(server, args)
        if rc != 0:
            print(f"ERROR: could not set the marker on {server}: {out[-300:]}")
            return 2
    if a.local:
        print(f"{what} (marker only)")
        return 0
    roots = set()
    for path in _specs():
        try:
            spec = ShoalSpec.load(path)
            if getattr(spec, "retired_utc", ""):
                continue
            led = Ledger(spec.sid, root=spec.ledger_dir)
            led.append("user", "system", mode=MODE_PREFIX + server, server=server, state=a.state, until=until or None,
                       note=a.note or None, _commit=False)
            if a.wake and a.state == "on":
                led.append("user", "msg", to="*", kind="info", wake=True, _commit=False,
                           text=f"HOST MAINTENANCE on {server} until {until}: {a.note}. Start no job, block, lease or "
                                f"reservation there until it ends; `next` shows when it does.")
            led.commit_own("user", f"{spec.sid} maintenance {a.state} {server}")
            roots.add(led.root if led.sync else "")
        except (LedgerError, OSError, ValueError) as exc:
            print(f"WARNING: {os.path.basename(os.path.dirname(path))}: {exc}")
    pushed = all(sync_push(r) for r in roots if r) if not a.no_sync else True
    print(what + ("" if pushed else " (push pending: `shoal sync`)"))
    return 0


def cmd_service(a, server: str, local: bool, now: float) -> int:
    """`maintenance on|off|status --service <harness>:<account>`: a service window (module docstring)."""
    try:
        service = parse_service(a.service, normalize=local)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    if a.state == "status":
        if a.local or local:
            rec = read_services(now).get(service)
            if a.json:
                print(json.dumps(rec or {"server": config.server(), "service": service, "state": "off"}))
            else:
                print(describe_service(rec) if rec else f"{config.server()}: no service window for {service}")
            return 0
        rc, out = _remote(server, ["maintenance", "status", "--service", service, "--local", "--json"])
        try:
            rec = json.loads(out.splitlines()[-1]) if rc == 0 and out else None
        except ValueError:
            rec, rc = None, 2
        if a.json or rc != 0:
            print(out if rc == 0 else f"ERROR: could not read {server}'s service window: {out[-300:]}")
        else:
            print(describe_service(rec) if active(rec) else f"{server}: no service window for {service}")
        return 0 if rc == 0 else 2
    until = ""
    if a.state == "on":
        try:
            until = parse_until(a.until, now)
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 1
        if not a.note:
            print("ERROR: maintenance on needs --note (what the window is for)")
            return 1
    what = (f"service maintenance on {server} for {service} until {until}: {a.note}" if a.state == "on"
            else f"service maintenance off on {server} for {service}")
    if a.dry_run:
        print(f"[dry-run] {what}: marker on {server}" + ("" if a.local else f", mode event in {len(_specs())} shoal(s)"))
        return 0
    if a.local:
        write_service(service, a.state, until, a.note or "", by="user")
        print(f"{what} (marker only)")
        return 0
    rc = set_service(server, service, a.state, until, a.note or "", no_sync=a.no_sync)
    if rc == 0:
        print(what)
    return rc


def add_parser(sub) -> None:
    p = sub.add_parser("maintenance", help="a host maintenance window (a deliberate reboot, reset or hang test): "
                                           "on|off|status; jobs, reservations and placement refuse the host. With "
                                           "--service: one service's window (its roles' wakes and health held)")
    p.add_argument("state", choices=["on", "off", "status"])
    p.add_argument("--service", default="", help="a service window, not a host one: <harness>:<account> "
                                                 "(claude:<account>); the host stays eligible for jobs")
    p.add_argument("--server", default="", help="the host (a server name; default this one)")
    p.add_argument("--until", default="", help="on: when it ends at the latest (ISO UTC, or +90m / +2h)")
    p.add_argument("--note", default="", help="on: what the window is for")
    p.add_argument("--wake", action="store_true", help="on: also wake every role with a session in each shoal")
    p.add_argument("--local", action="store_true", help="the marker on this host only (what --server uses remotely)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_maintenance)
