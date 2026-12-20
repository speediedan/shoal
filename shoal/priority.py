#!/usr/bin/env python3
"""A priority window: for a while, the pool's GPUs and heavy CPU/memory belong to one role's program (architecture doc
§6, "Priority window").

    shoal priority on --owner <shoal>/<slug> [--allow a,b,c] --until <ISO|+2h> --note "<why>" [--cap-gib 4]
    shoal priority approve --to <slug> --what gpu,cpu-heavy --until <ISO|+2h> --note "<why>" [--host H[,H]]
                                                    (the owner, or the maintainer; --host: only on those hosts)
    shoal priority revoke --to <slug>
    shoal priority off
    shoal priority status [--json]
    shoal priority gate --pid P --want gpu[,cpu-heavy] [--gpus N] [--project P]   (the lease helper's gate)

Measured 2026-12-02: a role outside the Looped Lens program took speediedl's 4090 for a render through the lease
helper, while looped-lens's own request for that card waited behind it, and another queued a 16 GB CPU suite on the
host where a 57-75 GB training job ran. Mail alone stops neither.

While a window is on, a role that is neither the owner nor allowed, and holds no approval from the owner for it:
  - `job run` refuses a job that wants a GPU (`--needs gpu..`, or a command that leases one: `--gpus`) or CPU-heavy
    work (`--cpu-heavy`, `--lease cpu-heavy`), and runs its other jobs under MemoryMax = the cap (default 4 GiB);
  - `pool reserve` refuses it;
  - the host's lease helper refuses its gpu and cpu-heavy requests: `on` installs this module's `gate` as the helper's
    gate (`$XDG_CONFIG_HOME/gpu_lease/gate`), so a direct call from a role's own shell is held to the same rule;
  - `next` prints the window's rules to every role, with what it may do.

The window is a marker on every pool host (`<data root>/_pool/priority.json`), with the approvals in it, so the gate
reads one local file: no ledger, no git, in a lease's path. `on`, `approve`, `revoke` and `off` write it here and on every
other pool host over its route, and record a system event in every shoal ledger of the clone.

The gate refuses only on a positive identification of the caller as a role (exit 77, its reason on stdout). It walks the
caller's process ancestry: a job unit (`shoal-<shoal>-<slug>-<name>.service`), a watcher's scope
(`shoal-watch-<slug>-<pid>.scope`: a Codex or Muse turn), `GPU_LEASE_PROJECT` (a research hold: `research:<shoal>/<slug>`;
a placed job: its unit), or the Claude session id of a role's session. Anything it cannot place (CI, a person's shell,
a standalone seat) is allowed, and so is every caller when it fails: an error, an unreadable marker, a timeout in the
helper. Every decision about a role is logged to `<data root>/_pool/priority-gate.jsonl`.
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402

DENY_RC = 77  # EX_NOPERM: the lease helper exits with it, and says why
DEFAULT_CAP_GIB = 4.0
WANTS = ("gpu", "cpu-heavy")
MODE = "priority"


def utc(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(ts: str) -> float | None:
    try:
        return datetime.datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def parse_until(text: str, now: float | None = None) -> str:
    import maintenance
    return maintenance.parse_until(text, now)


# ---- the marker -----------------------------------------------------------------------------------

def marker_path() -> str:
    return os.path.join(config.data_root(), "_pool", "priority.json")


def log_path() -> str:
    return os.path.join(config.data_root(), "_pool", "priority-gate.jsonl")


def gate_file() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "gpu_lease", "gate")


def active(rec: dict | None, now: float | None = None) -> bool:
    if not isinstance(rec, dict) or rec.get("state") != "on":
        return False
    end = _epoch(rec.get("until") or "")
    return end is None or (time.time() if now is None else now) < end


def read_marker() -> dict | None:
    try:
        with open(marker_path()) as fh:
            rec = json.load(fh)
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def read_local(now: float | None = None) -> dict | None:
    """This host's window while it is on, else None."""
    rec = read_marker()
    return rec if active(rec, now) else None


def write_marker(rec: dict) -> None:
    p = marker_path()
    config.guard_write(p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as fh:
        json.dump(rec, fh, indent=1)
    os.replace(p + ".tmp", p)


def gate_argv() -> list[str]:
    """The gate's command, every word that names a program made absolute: the lease helper runs it from whatever PATH its
    caller has (a systemd unit's is short)."""
    import shlex
    import shutil
    words = shlex.split(config.cli())
    for i, w in enumerate(words):
        if os.sep not in w and shutil.which(w):
            words[i] = shutil.which(w)
        elif w.endswith(".py") and not os.path.isabs(w):
            words[i] = os.path.abspath(w)
        if i == 0 and os.path.basename(words[0]) not in ("python", "python3", "env") and not words[0].startswith("python"):
            break
    return words + ["priority", "gate"]


def install_gate(on: bool) -> str:
    """Point the host's lease helper at this module's gate, or take it away. Returns what was done."""
    f = gate_file()
    if on:
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f + ".tmp", "w") as fh:
            fh.write(" ".join(gate_argv()) + "\n")
        os.replace(f + ".tmp", f)
        return f"gate installed ({f})"
    try:
        os.remove(f)
        return f"gate removed ({f})"
    except FileNotFoundError:
        return "no gate installed"


# ---- the rule -------------------------------------------------------------------------------------

def owner_slug(rec: dict) -> str:
    return str(rec.get("owner") or "").split("/")[-1]


def privileged(rec: dict, slug: str) -> bool:
    return bool(slug) and (slug == owner_slug(rec) or slug in (rec.get("allow") or []))


def role_slug(name) -> str:
    """The role an approval names: `--to` takes a bare slug or `<shoal>/<slug>`, and the gate and `job run` look roles up by
    their bare slug, so the shoal prefix is dropped. Measured 2026-12-05: an operator approved `<shoal>/<slug>`; the record
    read fine in `status` but every `job run` of that role was still refused, so the approval did nothing."""
    return str(name or "").rsplit("/", 1)[-1]


def approval(rec: dict, slug: str, want: str, now: float | None = None, host: str | None = None) -> dict | None:
    """The owner's approval of `want` ("gpu" or "cpu-heavy") for `slug` on `host` while it lasts, else None. An approval
    that names hosts covers only those; one that names none covers every host. `host` defaults to this one; "*" asks
    whether any host is approved (`job run --place auto`: the gate on the host it lands on decides the rest)."""
    now = time.time() if now is None else now
    host = config.server() if host is None else host
    for ap in rec.get("approvals") or []:
        if role_slug(ap.get("slug")) != slug or want not in (ap.get("what") or []):
            continue
        hosts = [h for h in ap.get("hosts") or [] if h]
        if hosts and host != "*" and host not in hosts:
            continue
        end = _epoch(ap.get("until") or "")
        if end is None or now < end:
            return ap
    return None


def decide(rec: dict | None, slug: str, wants, now: float | None = None, host: str | None = None) -> str:
    """'' when `slug` may have `wants` on `host` (default this one) now, else why not."""
    if not active(rec, now) or not slug or privileged(rec, slug):
        return ""
    missing = [w for w in wants if w in WANTS and approval(rec, slug, w, now, host) is None]
    if not missing:
        return ""
    where = config.server() if host is None else host
    return (f"PRIORITY WINDOW until {rec.get('until')}: {' and '.join(missing)} on this pool is for "
            f"{owner_slug(rec)}'s program ({rec.get('note') or 'no note'}); {slug} has no approval for it"
            + ("" if where == "*" else f" on {where}") + f". Ask "
            f"{owner_slug(rec)} first (`shoal msg --to {owner_slug(rec)} --kind request --ack`: what, where, how long, "
            f"why); it approves with `shoal priority approve --to {slug} --what {','.join(missing)} --until <when> "
            f"[--host <host>]`")


def memory_cap(rec: dict | None, slug: str, now: float | None = None, host: str | None = None) -> int | None:
    """The MemoryMax (bytes) a job of `slug` gets on `host` (default this one) under the window, None when no cap
    applies."""
    if (not active(rec, now) or not slug or privileged(rec, slug)
            or approval(rec, slug, "cpu-heavy", now, host)):
        return None
    try:
        gib = float(rec.get("cap_gib", DEFAULT_CAP_GIB))
    except (TypeError, ValueError):
        gib = DEFAULT_CAP_GIB
    return int(gib * 1024 ** 3) if gib > 0 else None


def size_bytes(v: str) -> float | None:
    """A systemd size ("16G", "512M", "25%") in bytes; None for "" (no limit) or one that cannot be read."""
    s = str(v or "").strip()
    if not s or s == "infinity":
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", s, re.I)
    if m:
        return float(m.group(1)) * 1024 ** "BKMGT".index((m.group(2) or "B").upper())
    m = re.fullmatch(r"(\d+(?:\.\d+)?)%", s)
    if m:
        for line in _read("/proc/meminfo").splitlines():
            if line.startswith("MemTotal:"):
                return float(m.group(1)) / 100 * int(line.split()[1]) * 1024
    return None


def capped_max(slug: str, memory_max: str, now: float | None = None, host: str | None = None) -> str:
    """The MemoryMax a job of `slug` must run under on `host` instead of `memory_max`, '' when it may keep its own."""
    cap = memory_cap(read_local(now), slug, now, host)
    if not cap:
        return ""
    cur = size_bytes(memory_max)
    return "" if cur is not None and cur <= cap else f"{cap / 1024 ** 3:g}G"


def job_wants(needs: str, cpu_heavy: bool, cmd: list[str]) -> list[str]:
    """What a `job run` asks of the window: its --needs and --cpu-heavy, and a lease its own command takes."""
    out = []
    if str(needs or "cpu").split(":")[0] == "gpu":
        out.append("gpu")
    words = [str(x) for x in cmd or []]
    if any(w == "--gpus" or w.startswith("--gpus=") for w in words):
        out.append("gpu")
    for i, w in enumerate(words):
        if w in ("--lease",) and i + 1 < len(words):
            keys = words[i + 1].split(",")
            if "gpu" in keys:
                out.append("gpu")
            if "cpu-heavy" in keys:
                out.append("cpu-heavy")
        if w == "--cpu-heavy":
            out.append("cpu-heavy")
    if cpu_heavy:
        out.append("cpu-heavy")
    # a bare lease helper call (no --lease, no --gpus) takes the whole GPU server
    if any(os.path.basename(w) == "gpu_lease.sh" for w in words) and not any(
            w in ("--lease", "--gpus", "--status", "--wait-only", "--release", "--doctor") for w in words):
        out.append("gpu")
    return list(dict.fromkeys(out))


def job_refusal(slug: str, wants, now: float | None = None, host: str | None = None) -> str:
    try:
        return decide(read_local(now), slug, wants, now, host)
    except Exception:  # noqa: BLE001 - a broken window never blocks a job
        return ""


def _on(ap: dict) -> str:
    hosts = [h for h in ap.get("hosts") or [] if h]
    return f" on {','.join(hosts)}" if hosts else ""


def banner(slug: str, now: float | None = None) -> str:
    """`next`'s lines for `slug` while a window is on here, '' otherwise."""
    rec = read_local(now)
    if rec is None:
        return ""
    own = owner_slug(rec)
    head = (f"PRIORITY WINDOW until {rec.get('until')}: GPUs and heavy CPU/memory on this pool are for {own}'s program "
            f"({rec.get('note') or 'no note'}).")
    if privileged(rec, slug):
        return head + (" You are its owner: you approve other roles' GPU or cpu-heavy use "
                       "(`shoal priority approve --to <slug> --what gpu,cpu-heavy --until <when> --note ...`)."
                       if slug == own else " You may use them for that program's work only; other use needs "
                       f"{own}'s approval.")
    aps = [f"{w}{_on(x)} until {x.get('until')}" for w in WANTS for x in [approval(rec, slug, w, now, "*")] if x]
    cap = memory_cap(rec, slug, now)
    return (head + f" You ({slug}) take no GPU and run no cpu-heavy work without {own}'s approval (ask: `shoal msg --to "
            f"{own} --kind request --ack`); job run, pool reserve and the lease helper refuse it."
            + (f" Approved: {'; '.join(aps)}." if aps else "")
            + (f" Your jobs here run under MemoryMax {cap / 1024 ** 3:g}G." if cap else "")
            + " Low-resource work goes on: docs, reading, triage, planning, small checks.")


# ---- who is asking (the gate) ---------------------------------------------------------------------

def _read(path: str, binary: bool = False):
    try:
        with open(path, "rb" if binary else "r") as fh:
            return fh.read()
    except OSError:
        return b"" if binary else ""


def _cgroup_leaf(pid: int) -> str:
    for line in _read(f"/proc/{pid}/cgroup").splitlines():
        if line.startswith("0::"):
            return line[3:].strip().rstrip("/").rsplit("/", 1)[-1]
    return ""


def _environ(pid: int) -> dict:
    out = {}
    for kv in _read(f"/proc/{pid}/environ", binary=True).split(b"\0"):
        if b"=" in kv:
            k, v = kv.split(b"=", 1)
            out[k.decode(errors="replace")] = v.decode(errors="replace")
    return out


def _ppid(pid: int) -> int:
    stat = _read(f"/proc/{pid}/stat")
    try:
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (IndexError, ValueError):
        return 0


def known_roles() -> list[dict]:
    """[{sid, slug, session}] of every live shoal in this host's ledger clone."""
    out = []
    for p in sorted(glob.glob(os.path.join(config.ledger_dir(), "shoals", "*", "shoal.json"))):
        try:
            with open(p) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if d.get("retired_utc"):
            continue
        sid = str(d.get("shoal") or os.path.basename(os.path.dirname(p)))
        for r in d.get("roles") or []:
            if isinstance(r, dict) and r.get("slug"):
                out.append({"sid": sid, "slug": str(r["slug"]), "session": str(r.get("session") or "")})
    return out


def _from_unit(name: str, roles: list[dict]) -> str:
    """The slug a `shoal-<sid>-<slug>-<name>` unit name belongs to ('' when none): the longest slug that fits."""
    best = ""
    for r in roles:
        if name.startswith(f"shoal-{r['sid']}-{r['slug']}-") and len(r["slug"]) > len(best):
            best = r["slug"]
    return best


WATCH_RE = re.compile(r"^shoal-watch-(.+)-\d+\.scope$")


def identify(pid: int, roles: list[dict] | None = None, max_depth: int = 64) -> tuple[str, str]:
    """(slug, how) of the role a process works for, nearest ancestor first; ("", "unknown") when none is found."""
    roles = known_roles() if roles is None else roles
    slugs = {r["slug"] for r in roles}
    sessions = [(r["session"][:8], r["slug"]) for r in roles if len(r["session"]) >= 8]
    p, seen = pid, 0
    while p > 1 and seen < max_depth:
        seen += 1
        leaf = _cgroup_leaf(p)
        if leaf.endswith(".service"):
            s = _from_unit(leaf[: -len(".service")], roles)
            if s:
                return s, f"job unit {leaf}"
        m = WATCH_RE.match(leaf)
        if m and m.group(1) in slugs:
            return m.group(1), f"watcher scope {leaf}"
        env = _environ(p)
        proj = env.get("GPU_LEASE_PROJECT", "")
        if proj.startswith("research:") and "/" in proj:
            s = proj.split("/")[-1]
            if s in slugs:
                return s, f"GPU_LEASE_PROJECT={proj}"
        elif proj.startswith("shoal-"):
            s = _from_unit(proj, roles)
            if s:
                return s, f"GPU_LEASE_PROJECT={proj}"
        sess = env.get("CLAUDE_CODE_SESSION_ID", "")
        if len(sess) >= 8:
            for pre, s in sessions:
                if sess.startswith(pre):
                    return s, f"Claude session {sess[:8]}"
        p = _ppid(p)
    return "", "unknown"


def log_decision(entry: dict) -> None:
    try:
        p = log_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def gate(pid: int, wants, gpus: str = "", project: str = "", now: float | None = None) -> tuple[int, str]:
    """(exit code, message) for the lease helper: DENY_RC refuses, 0 allows."""
    now = time.time() if now is None else now
    rec = read_local(now)
    if rec is None:
        return 0, ""
    wants = [w for w in wants if w in WANTS]
    if not wants:
        return 0, ""
    slug, how = identify(pid)
    if not slug:
        return 0, ""
    why = decide(rec, slug, wants, now)
    log_decision({"ts": utc(now), "pid": pid, "slug": slug, "how": how, "want": wants, "gpus": gpus,
                  "project": project, "decision": "deny" if why else "allow"})
    return (DENY_RC, why) if why else (0, "")


# ---- the command ----------------------------------------------------------------------------------

def _specs() -> list[str]:
    return sorted(glob.glob(os.path.join(config.ledger_dir(), "shoals", "*", "shoal.json")))


def _others() -> list[str]:
    import pool_cli
    return [h for h in pool_cli.pool_names() if h != config.server()]


def _remote_set(server: str, rec: dict) -> tuple[int, str]:
    import maintenance
    return maintenance._remote(server, ["priority", "set-local", "--json-record", json.dumps(rec)])


def _record(rec: dict, what: str, no_sync: bool = False) -> None:
    """A system event in every live shoal ledger of the clone, so `next` history and the digest show it."""
    from ledger import Ledger, LedgerError, sync_push
    from roles import ShoalSpec
    roots = set()
    for path in _specs():
        try:
            spec = ShoalSpec.load(path)
            if getattr(spec, "retired_utc", ""):
                continue
            led = Ledger(spec.sid, root=spec.ledger_dir)
            led.append("user", "system", mode=MODE, state=rec.get("state"), owner=rec.get("owner"),
                       until=rec.get("until") or None, note=what, _commit=False)
            led.commit_own("user", f"{spec.sid} {what}")
            roots.add(led.root if led.sync else "")
        except (LedgerError, OSError, ValueError) as exc:
            print(f"WARNING: {os.path.basename(os.path.dirname(path))}: {exc}")
    if not no_sync:
        for r in roots:
            if r:
                sync_push(r)


def _apply(rec: dict, what: str, a) -> int:
    """Write `rec` here and on every other pool host, then record it; the gate follows the window's state."""
    if a.dry_run:
        print(f"[dry-run] {what}: marker here" + ("" if a.local else f" and on {', '.join(_others()) or 'no other pool host'}"))
        return 0
    write_marker(rec)
    print(f"{config.server()}: marker written; {install_gate(rec.get('state') == 'on')}")
    rc = 0
    for h in ([] if a.local else _others()):
        r, out = _remote_set(h, rec)
        print(f"{h}: {out.splitlines()[-1] if out else ''}" if r == 0 else f"ERROR on {h}: {out[-300:]}")
        rc = rc or (0 if r == 0 else 2)
    if not (a.no_event or a.local):
        _record(rec, what, a.no_sync)
    print(what + ("" if rc == 0 else " (NOT on every host: run it again)"))
    return rc


def describe(rec: dict | None, now: float | None = None) -> str:
    if not active(rec, now):
        return "no priority window"
    aps = [f"{x.get('slug')}: {','.join(x.get('what') or [])}{_on(x)} until {x.get('until')}"
           for x in rec.get("approvals") or [] if (_epoch(x.get("until") or "") or 1e18) > (now or time.time())]
    return (f"priority window for {rec.get('owner')} until {rec.get('until')} ({rec.get('note') or 'no note'}); allowed: "
            f"{', '.join(rec.get('allow') or []) or 'none'}; others' jobs capped at {rec.get('cap_gib', DEFAULT_CAP_GIB)}G; "
            f"approvals: {'; '.join(aps) or 'none'}")


def cmd_priority(a) -> int:
    now = time.time()
    if a.state == "gate":
        try:
            rc, msg = gate(a.pid or os.getppid(), [w for w in (a.want or "").split(",") if w], a.gpus, a.project)
        except Exception as exc:  # noqa: BLE001 - fail open
            print(f"gate error (allowed): {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
            return 0
        if msg:
            print(msg)
        return rc
    if a.state == "set-local":
        try:
            rec = json.loads(a.json_record)
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 2
        write_marker(rec)
        print(f"{config.server()}: marker written; {install_gate(active(rec))}")
        return 0
    if a.state == "status":
        rec = read_local(now)
        print(json.dumps(rec or {"state": "off"}) if a.json else f"{config.server()}: {describe(rec, now)}")
        return 0
    cur = read_marker() or {}
    if a.state == "on":
        if not a.owner or "/" not in a.owner:
            print("ERROR: --owner <shoal>/<slug> is required")
            return 1
        if not a.note:
            print("ERROR: priority on needs --note (what the window is for)")
            return 1
        try:
            until = parse_until(a.until, now)
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 1
        rec = {"state": "on", "owner": a.owner, "allow": [s for s in (a.allow or "").split(",") if s], "until": until,
               "note": a.note, "cap_gib": a.cap_gib, "by": "user", "ts": utc(now),
               "approvals": list(cur.get("approvals") or []) if active(cur, now) else []}
        return _apply(rec, f"priority on for {a.owner} until {until}", a)
    if a.state == "off":
        rec = dict(cur, state="off", ts=utc(now), by="user")
        return _apply(rec, "priority off", a)
    if not active(cur, now):
        print("ERROR: no priority window is on here")
        return 1
    # who asks is read from the process, as the gate reads it: a role's session cannot approve for the owner
    who, how = identify(os.getpid())
    by = who or "user"
    if by not in (owner_slug(cur), "user"):
        print(f"ERROR: only the window's owner ({owner_slug(cur)}) or the maintainer approves; this is {by} ({how})")
        return 1
    if not a.to:
        print("ERROR: --to <slug> is required")
        return 1
    if role_slug(a.to) != a.to:
        print(f"(--to {a.to}: approvals name the role by its bare slug; recorded as {role_slug(a.to)})", file=sys.stderr)
        a.to = role_slug(a.to)
    aps = [x for x in cur.get("approvals") or [] if role_slug(x.get("slug")) != a.to]
    if a.state == "approve":
        what = [w for w in (a.what or "").split(",") if w]
        bad = [w for w in what if w not in WANTS]
        if not what or bad:
            print(f"ERROR: --what takes {','.join(WANTS)}")
            return 1
        try:
            until = parse_until(a.until, now) if a.until else cur.get("until")
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 1
        hosts = [h.strip() for h in (getattr(a, "host", "") or "").split(",") if h.strip()]
        import pool_cli
        unknown = [h for h in hosts if h not in pool_cli.pool_names()]
        if unknown:
            print(f"ERROR: --host {','.join(unknown)} is not a pool host (pool: {', '.join(pool_cli.pool_names())})")
            return 1
        ap = {"slug": a.to, "what": what, "until": until, "note": a.note or "", "by": by, "ts": utc(now)}
        if hosts:
            ap["hosts"] = hosts
        aps.append(ap)
        label = (f"priority approve {a.to}: {','.join(what)}{_on(ap)} until {until} by {by}"
                 + (f" ({a.note})" if a.note else ""))
    else:
        label = f"priority revoke {a.to} by {by}"
    rec = dict(cur, approvals=aps, ts=utc(now))
    return _apply(rec, label, a)


def add_parser(sub) -> None:
    p = sub.add_parser("priority", help="a priority window: the pool's GPUs and heavy CPU/memory for one role's program "
                                        "(on|off|status|approve|revoke; gate: the lease helper's check)")
    p.add_argument("state", choices=["on", "off", "status", "approve", "revoke", "gate", "set-local"])
    p.add_argument("--owner", default="", help="on: <shoal>/<slug> whose program the window is for (it approves)")
    p.add_argument("--allow", default="", help="on: comma slugs that may use GPUs and heavy CPU for that program")
    p.add_argument("--until", default="", help="on/approve: when it ends (ISO UTC, or +90m / +2h)")
    p.add_argument("--note", default="", help="on: what the window is for; approve: why")
    p.add_argument("--cap-gib", type=float, default=DEFAULT_CAP_GIB,
                   help="on: MemoryMax for jobs of roles outside the window (0: none)")
    p.add_argument("--to", default="", help="approve/revoke: the role's slug")
    p.add_argument("--what", default="", help="approve: gpu, cpu-heavy or both (comma)")
    p.add_argument("--host", default="", help="approve: only on these pool hosts (comma; default every host)")
    p.add_argument("--pid", type=int, default=0, help="gate: the requesting process")
    p.add_argument("--want", default="", help="gate: the requested keys (gpu, cpu-heavy)")
    p.add_argument("--gpus", default="", help="gate: the request's --gpus")
    p.add_argument("--project", default="", help="gate: the request's project")
    p.add_argument("--json-record", default="", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true")
    p.add_argument("--local", action="store_true", help="this host's marker only (no other pool host, no events)")
    p.add_argument("--no-event", action="store_true", help="no ledger events (tests)")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_priority)

