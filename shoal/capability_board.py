#!/usr/bin/env python3
"""User-level rolling capability board and ledger-driven shoal performance store.

Two JSON files at the top of the ledger repository (never under `shoals/<id>/`):
  - `capability/models.json`: settings (`enabled`, `raters`, `per_provider`, `window`, `max_age_days`) and rolling
    per-provider, per-`model@effort`, per-kind results written by any role whose current model is a rater, `user`, or
    an operator seat (`ext:<label>`).
  - `capability/shoal.json`: dated summaries of `shoal report messaging --save` (last 14) and free observations about
    shoal itself from `shoal capability note` (last 50).

Off by default. Commits and pushes follow the same locked pull/apply/commit/push/retry pattern as spec updates
(`shoal/cli.py:persist_spec`), never raw git from a role.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

MODELS_REL = "capability/models.json"
SHOAL_REL = "capability/shoal.json"

DEFAULT_PER_PROVIDER = 3
DEFAULT_WINDOW = 10
DEFAULT_MAX_AGE_DAYS = 30
RESULTS = ("clean", "fault")
NOTE_RESULTS = ("good", "fault")
SUGGESTED_KINDS = ("build", "review", "capture", "census", "research-read")
MESSAGING_LIMIT = 14
NOTE_LIMIT = 50
UNANSWERED_HOURS = 3.0

EXT_RE = re.compile(r"^ext:[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")


class BoardError(Exception):
    """Raised on refused, invalid, or unpushable board writes."""


# ---- time and keys -----------------------------------------------------------------------------

def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _fmt_utc(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def model_key(model: str, effort: str = "") -> str:
    """Canonical `model@effort` key, matching `capability.key_of` (drops effort when model id already ends in it)."""
    m = str(model or "").strip()
    e = str(effort or "").strip()
    if e and len(m) > len(e) + 1 and m.lower().endswith(f"-{e.lower()}"):
        e = ""
    return f"{m}@{e}" if e else m


def normalize_model_key(raw: str) -> str:
    """Normalize a user-supplied `model@effort` string (or bare `model`)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "@" in s:
        m, e = s.rsplit("@", 1)
        return model_key(m, e)
    return s


def parse_raters(raw: str) -> list[str]:
    """Parse a comma-separated list of `model@effort` raters, deduplicated in order."""
    out: list[str] = []
    for part in str(raw or "").split(","):
        k = normalize_model_key(part)
        if k and k not in out:
            out.append(k)
    return out


def role_model_key(role) -> str:
    """A Role's current `model@effort` key from its spec, or '' when the spec records no model."""
    if role is None:
        return ""
    return model_key(getattr(role, "model", ""), getattr(role, "effort", ""))


# ---- defaults & loading ------------------------------------------------------------------------

def default_models_doc() -> dict:
    return {
        "v": 1,
        "enabled": False,
        "settings": {
            "raters": [],
            "per_provider": DEFAULT_PER_PROVIDER,
            "window": DEFAULT_WINDOW,
            "max_age_days": DEFAULT_MAX_AGE_DAYS,
        },
        "models": {},
    }


def default_shoal_doc() -> dict:
    return {
        "v": 1,
        "messaging": [],
        "notes": [],
    }


def _pos_int(raw, default: int) -> int:
    try:
        v = int(raw)
        return v if v >= 1 else default
    except (TypeError, ValueError):
        return default


def settings_of(doc: dict | None) -> dict:
    raw = (doc or {}).get("settings") if isinstance(doc, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    raters = [normalize_model_key(r) for r in (raw.get("raters") or []) if normalize_model_key(r)]
    return {
        "raters": raters,
        "per_provider": _pos_int(raw.get("per_provider"), DEFAULT_PER_PROVIDER),
        "window": _pos_int(raw.get("window"), DEFAULT_WINDOW),
        "max_age_days": _pos_int(raw.get("max_age_days"), DEFAULT_MAX_AGE_DAYS),
    }


def is_enabled(doc: dict | None) -> bool:
    return bool(isinstance(doc, dict) and doc.get("enabled") is True)


def _read_json(path: str, default_fn) -> dict:
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else default_fn()
    except (OSError, ValueError):
        return default_fn()


def _write_json_atomic(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def read_models(root: str) -> dict:
    return _read_json(os.path.join(root, MODELS_REL), default_models_doc)


def read_shoal(root: str) -> dict:
    return _read_json(os.path.join(root, SHOAL_REL), default_shoal_doc)


# ---- multi-host safe JSON update ---------------------------------------------------------------

def _is_git_repo(root: str) -> bool:
    return bool(root) and os.path.isdir(os.path.join(root, ".git"))


def _file_in_head(root: str, rel: str) -> bool:
    from ledger import GIT_ENV
    return subprocess.run(
        ["git", "-C", root, "cat-file", "-e", f"HEAD:{rel}"],
        env=GIT_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def _has_parent_commit(root: str) -> bool:
    from ledger import GIT_ENV
    return subprocess.run(
        ["git", "-C", root, "rev-parse", "--verify", "--quiet", "HEAD~1"],
        env=GIT_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def update_json_file(root: str, rel: str, default_fn, mutate, commit_msg: str,
                     attempts: int = 5, sync: bool = True) -> tuple[dict, object, bool]:
    """Pull, apply `mutate(doc) -> (new_doc, result, changed)`, write, commit, push, and retry on push conflict.

    Returns `(doc, result, pushed)`. Raises `BoardError` if `mutate` refuses or if push conflicts exhaust all attempts.
    """
    from ledger import Lock, git as _git, has_remote, sync_pull_locked

    path = os.path.join(root, rel)
    is_repo = _is_git_repo(root)
    if not is_repo:
        doc = _read_json(path, default_fn)
        new_doc, result, changed = mutate(copy.deepcopy(doc))
        if changed:
            _write_json_atomic(path, new_doc)
        return new_doc, result, False

    remote = sync and has_remote(root)
    last_err = ""
    for attempt in range(max(1, attempts)):
        with Lock(root):
            online = True
            if remote:
                online = sync_pull_locked(root)
            doc = _read_json(path, default_fn)
            new_doc, result, changed = mutate(copy.deepcopy(doc))
            if not changed:
                return new_doc, result, (not remote) or online
            existed_in_head = _file_in_head(root, rel)
            _write_json_atomic(path, new_doc)
            _git(root, "add", "--", rel, check=False)
            c = _git(root, "commit", "--quiet", "-m", commit_msg[:72], "--", rel, check=False)
            if not remote:
                return new_doc, result, True
            if not online:
                return new_doc, result, False
            branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            p = _git(root, "push", "--quiet", "origin", branch, check=False, timeout=60)
            if p.returncode == 0:
                return new_doc, result, True
            last_err = (p.stdout + p.stderr).strip()[-200:]
            # Push rejected (another host pushed first): roll back ONLY our commit before pulling and retrying.
            if c.returncode == 0 and _has_parent_commit(root):
                _git(root, "reset", "--quiet", "--soft", "HEAD~1", check=False)
                if existed_in_head:
                    _git(root, "checkout", "--quiet", "HEAD", "--", rel, check=False)
                else:
                    _git(root, "rm", "-f", "--cached", "--quiet", "--", rel, check=False)
                    if os.path.exists(path):
                        os.unlink(path)
            if attempt == max(1, attempts) - 1:
                raise BoardError(f"push to {branch} failed after {attempts} attempt(s): {last_err}")
    raise BoardError(f"push failed: {last_err}")


# ---- pruning -----------------------------------------------------------------------------------

def prune_models(models: dict, *, window: int, max_age_days: int, per_provider: int,
                 now: dt.datetime | None = None) -> dict:
    """Apply rolling window, max-age, and per-provider recency caps. Returns a new dict."""
    ref = now or _utcnow()
    cutoff = ref - dt.timedelta(days=max(1, int(max_age_days)))
    win = max(1, int(window))
    cap = max(1, int(per_provider))
    out: dict[str, dict] = {}
    if not isinstance(models, dict):
        return out
    for provider, pdata in sorted(models.items()):
        if not isinstance(pdata, dict):
            continue
        kept: list[tuple[dt.datetime, str, dict]] = []
        for mkey, entry in pdata.items():
            kinds_raw = entry.get("kinds") if isinstance(entry, dict) else None
            if not isinstance(kinds_raw, dict):
                continue
            new_kinds: dict[str, list[dict]] = {}
            latest: dt.datetime | None = None
            for kind, lst in sorted(kinds_raw.items()):
                if not isinstance(lst, list):
                    continue
                indexed = []
                for idx, item in enumerate(lst):
                    if not isinstance(item, dict):
                        continue
                    t = _parse_utc(item.get("ts", ""))
                    if t is None:
                        continue
                    indexed.append((t, idx, item))
                indexed.sort(key=lambda x: (x[0], x[1]))
                trimmed = indexed[-win:]
                if not trimmed:
                    continue
                new_kinds[kind] = [x[2] for x in trimmed]
                last_k = trimmed[-1][0]
                if latest is None or last_k > latest:
                    latest = last_k
            if latest is None or latest < cutoff:
                continue
            kept.append((latest, mkey, {"last_ts": _fmt_utc(latest), "kinds": new_kinds}))
        kept.sort(key=lambda x: (x[0], x[1]), reverse=True)
        kept = kept[:cap]
        if kept:
            out[provider] = {mkey: val for _, mkey, val in kept}
    return out


# ---- authorization -----------------------------------------------------------------------------

def _is_ext(by: str) -> bool:
    return bool(EXT_RE.match(by)) and len(by) <= 36


def rater_refusal(raters: list[str], spec, by: str, *, mine: str = "", subject: str = "") -> str:
    """Return '' when `by` may record a rating or note, else a clear reason why it is refused."""
    by = str(by or "").strip()
    if not by:
        return "writer (--by) is required"
    if mine:
        mine_role = spec.role(mine) if spec is not None else None
        mine_key = role_model_key(mine_role)
        if not mine_key or mine_key not in raters:
            return (f"this is {mine}'s session ({mine_key or 'no model'}), which is not a rater model "
                    f"({', '.join(raters) or 'none'})")
        if by not in (mine, "user"):
            return f"this is {mine}'s session: record as `--by {mine}`"
    if subject and by == subject:
        return f"{by} may not rate its own work"
    if by == "user" or _is_ext(by):
        return ""
    if spec is None:
        return f"{by!r} is not `user` or `ext:<label>`, and no group spec was given to check its model"
    role = spec.role(by)
    if role is None:
        return f"{by!r} is not a role in {spec.sid} (nor `user` or `ext:<label>`)"
    key = role_model_key(role)
    if not key:
        return f"{by} has no model recorded in {spec.sid}'s spec"
    if key not in raters:
        return f"{by} runs {key}, which is not a rater model ({', '.join(raters) or 'none'})"
    return ""


# ---- formatting --------------------------------------------------------------------------------

def board_rows(doc: dict, now: dt.datetime | None = None) -> dict:
    """Compute a pruned, newest-first view of the capability board for display or JSON."""
    st = settings_of(doc)
    enabled = is_enabled(doc)
    if not enabled:
        return {"enabled": False, "settings": st, "providers": {}}
    pruned = prune_models(doc.get("models") or {}, window=st["window"],
                          max_age_days=st["max_age_days"], per_provider=st["per_provider"], now=now)
    providers: dict[str, list[dict]] = {}
    for provider, pdata in sorted(pruned.items()):
        rows = []
        for mkey, entry in pdata.items():
            kinds_out = {}
            for kind, lst in sorted((entry.get("kinds") or {}).items()):
                n = len(lst)
                clean = sum(1 for x in lst if x.get("result") == "clean")
                kinds_out[kind] = {"clean": clean, "n": n, "faults": n - clean}
            last_ts = str(entry.get("last_ts") or "")
            rows.append({
                "model": mkey,
                "last_ts": last_ts,
                "last_date": last_ts[:10] if len(last_ts) >= 10 else last_ts,
                "kinds": kinds_out,
            })
        rows.sort(key=lambda r: (r["last_ts"], r["model"]), reverse=True)
        providers[provider] = rows
    return {"enabled": True, "settings": st, "providers": providers}


def brief_line(role, spec) -> str:
    """One short brief line for a rater role when the user-level capability board is enabled; '' otherwise."""
    if role is None or spec is None:
        return ""
    root = getattr(spec, "ledger_dir", "") or config.ledger_dir()
    if not root:
        return ""
    doc = read_models(root)
    if not is_enabled(doc):
        return ""
    key = role_model_key(role)
    if not key or key not in settings_of(doc)["raters"]:
        return ""
    cli = config.cli()
    return (f"\n\nCAPABILITY: your model ({key}) is a rater: rate others' results you read with "
            f"`{cli} capability rate --shoal {spec.sid} --by {role.slug} --subject <role> "
            f"--task <kind> --result clean|fault --note \"<short>\"`, and note shoal faults with "
            f"`{cli} capability note --area <word> --result good|fault --note \"<short>\" "
            f"--by {role.slug} --shoal {spec.sid}`.")


def format_board(doc: dict, now: dt.datetime | None = None) -> str:
    """Compact per-provider text tables suitable for CLI output, briefs, or the daily spend note."""
    view = board_rows(doc, now=now)
    if not view["enabled"]:
        return ("capability board: disabled (enable with "
                "`shoal capability enable --raters <model@effort>[,...]`)")
    st = view["settings"]
    lines = [
        f"capability board (raters: {', '.join(st['raters']) or 'none'}; "
        f"window {st['window']}, max-age {st['max_age_days']}d, per-provider {st['per_provider']})"
    ]
    if not view["providers"]:
        lines.append("no ratings recorded")
        return "\n".join(lines)
    for provider, rows in view["providers"].items():
        all_kinds = sorted({k for r in rows for k in r["kinds"]})
        mwidth = max([len("model@effort")] + [len(r["model"]) for r in rows])
        kwidths = {k: max(len(k), max(len(f"{r['kinds'][k]['clean']}/{r['kinds'][k]['n']}")
                                      if k in r["kinds"] else 1 for r in rows)) for k in all_kinds}
        lines.append(f"[{provider}]")
        hdr = [f"{'model@effort':<{mwidth}}"] + [f"{k:>{kwidths[k]}}" for k in all_kinds] + ["last"]
        lines.append("  ".join(hdr))
        for r in rows:
            cells = [f"{r['model']:<{mwidth}}"]
            for k in all_kinds:
                if k in r["kinds"]:
                    cell = f"{r['kinds'][k]['clean']}/{r['kinds'][k]['n']}"
                else:
                    cell = "-"
                cells.append(f"{cell:>{kwidths[k]}}")
            cells.append(r["last_date"])
            lines.append("  ".join(cells))
    return "\n".join(lines)


# ---- CLI helpers -------------------------------------------------------------------------------

def _resolve_root(a, spec=None) -> str:
    return (getattr(a, "ledger_dir", "") or ""
            or (spec.ledger_dir if spec is not None else "")
            or config.ledger_dir())


def _pull_if_sync(root: str, no_sync: bool) -> None:
    from ledger import has_remote, sync_pull
    if not no_sync and os.path.isdir(root) and has_remote(root):
        sync_pull(root)


def _disabled_msg() -> str:
    return ("capability board is disabled; enable it with "
            "`shoal capability enable --raters <model@effort>[,...]` (nothing written)")


# ---- CLI commands ------------------------------------------------------------------------------

def cmd_enable(a) -> int:
    raters = parse_raters(a.raters)
    if not raters:
        print("ERROR: --raters must name at least one model@effort (nothing written)")
        return 1
    if a.per_provider < 1 or a.window < 1 or a.max_age_days < 1:
        print("ERROR: --per-provider, --window and --max-age-days must be >= 1 (nothing written)")
        return 1
    root = _resolve_root(a)
    new_settings = {
        "raters": raters,
        "per_provider": a.per_provider,
        "window": a.window,
        "max_age_days": a.max_age_days,
    }

    def mutate(doc: dict):
        doc["v"] = 1
        doc["enabled"] = True
        doc["settings"] = new_settings
        doc.setdefault("models", {})
        return doc, new_settings, True

    try:
        _, _, pushed = update_json_file(
            root, MODELS_REL, default_models_doc, mutate,
            f"capability: enable ({','.join(raters)})", sync=not a.no_sync,
        )
    except BoardError as exc:
        print(f"ERROR: {exc}")
        return 1
    suffix = "" if (pushed or a.no_sync) else " (saved locally; remote offline)"
    print(f"capability board enabled{suffix}: raters={', '.join(raters)}, "
          f"per-provider={a.per_provider}, window={a.window}, max-age-days={a.max_age_days}")
    return 0


def cmd_disable(a) -> int:
    root = _resolve_root(a)
    path = os.path.join(root, MODELS_REL)
    if not os.path.exists(path):
        print("capability board disabled (already off)")
        return 0

    def mutate(doc: dict):
        if not doc.get("enabled"):
            return doc, False, False
        doc["enabled"] = False
        return doc, True, True

    try:
        _, changed, pushed = update_json_file(
            root, MODELS_REL, default_models_doc, mutate,
            "capability: disable", sync=not a.no_sync,
        )
    except BoardError as exc:
        print(f"ERROR: {exc}")
        return 1
    if not changed:
        print("capability board disabled (already off)")
        return 0
    suffix = "" if (pushed or a.no_sync) else " (saved locally; remote offline)"
    print(f"capability board disabled{suffix}")
    return 0


def cmd_status(a) -> int:
    root = _resolve_root(a)
    _pull_if_sync(root, a.no_sync)
    doc = read_models(root)
    sdoc = read_shoal(root)
    st = settings_of(doc)
    enabled = is_enabled(doc)
    models = doc.get("models") if isinstance(doc.get("models"), dict) else {}
    n_models = sum(len(v) for v in models.values() if isinstance(v, dict))
    n_msg = len(sdoc.get("messaging") or []) if isinstance(sdoc.get("messaging"), list) else 0
    n_notes = len(sdoc.get("notes") or []) if isinstance(sdoc.get("notes"), list) else 0
    payload = {
        "enabled": enabled,
        "settings": st,
        "providers": len(models),
        "models": n_models,
        "messaging_summaries": n_msg,
        "notes": n_notes,
        "store": MODELS_REL,
        "shoal_store": SHOAL_REL,
    }
    if a.json:
        print(json.dumps(payload, indent=2))
        return 0
    state = "enabled" if enabled else "disabled"
    print(f"capability board: {state} ({MODELS_REL})")
    print(f"  raters: {', '.join(st['raters']) or 'none'}")
    print(f"  per-provider: {st['per_provider']}, window: {st['window']}, max-age-days: {st['max_age_days']}")
    print(f"  recorded: {n_models} model(s) across {len(models)} provider(s); "
          f"{n_msg} messaging summary(s), {n_notes} shoal note(s) ({SHOAL_REL})")
    return 0


def cmd_rate(a) -> int:
    from ledger_cli import session_role
    from roles import ShoalSpec, find_spec

    try:
        spec = ShoalSpec.load(find_spec(a.sid, a.spec))
    except OSError as exc:
        print(f"ERROR: no spec for {a.sid}: {exc}")
        return 1
    subject = str(a.subject or "").strip()
    role = spec.role(subject)
    if role is None:
        print(f"ERROR: {subject} is not a role in {spec.sid} (nothing written)")
        return 1
    skey = role_model_key(role)
    if not skey:
        print(f"ERROR: {subject} has no model recorded in {spec.sid}'s spec (nothing written)")
        return 1
    provider = str(role.ecosystem or "").strip() or "unknown"
    kind = str(a.task or "").strip()
    if not kind:
        print(f"ERROR: --task is required (e.g. {', '.join(SUGGESTED_KINDS)}) (nothing written)")
        return 1
    note = str(a.note or "").strip()
    mine = session_role(spec)
    by = str(a.by or "").strip() or (mine or "user")
    root = _resolve_root(a, spec)
    ts = _fmt_utc(_utcnow())

    def mutate(doc: dict):
        if not is_enabled(doc):
            raise BoardError(_disabled_msg())
        st = settings_of(doc)
        why = rater_refusal(st["raters"], spec, by, mine=mine, subject=subject)
        if why:
            raise BoardError(f"{why} (nothing written)")
        rec = {
            "ts": ts,
            "result": a.result,
            "kind": kind,
            "group": spec.sid,
            "subject": subject,
            "by": by,
            "note": note,
        }
        models = doc.setdefault("models", {})
        pdata = models.setdefault(provider, {})
        entry = pdata.setdefault(skey, {"last_ts": ts, "kinds": {}})
        kinds = entry.setdefault("kinds", {})
        kinds.setdefault(kind, []).append(rec)
        entry["last_ts"] = ts
        doc["models"] = prune_models(
            models, window=st["window"], max_age_days=st["max_age_days"],
            per_provider=st["per_provider"], now=_parse_utc(ts),
        )
        kept_entry = (doc["models"].get(provider) or {}).get(skey)
        kept_list = ((kept_entry or {}).get("kinds") or {}).get(kind) or []
        return doc, (rec, len(kept_list), st["window"]), True

    try:
        _, (rec, n_kept, win), pushed = update_json_file(
            root, MODELS_REL, default_models_doc, mutate,
            f"capability: rate {skey} {kind} {a.result} by {by}", sync=not a.no_sync,
        )
    except BoardError as exc:
        print(f"ERROR: {exc}")
        return 1
    suffix = "" if (pushed or a.no_sync) else " (saved locally; remote offline)"
    print(f"rated {provider} {skey} {kind} {a.result} (subject {subject} in {spec.sid}, by {by}; "
          f"{n_kept}/{win} in window){suffix}")
    return 0


def cmd_board(a) -> int:
    root = _resolve_root(a)
    _pull_if_sync(root, a.no_sync)
    doc = read_models(root)
    if a.json:
        print(json.dumps(board_rows(doc), indent=2))
        return 0
    print(format_board(doc))
    return 0


# ---- shoal notes (capability/shoal.json) -------------------------------------------------------

def cmd_note(a) -> int:
    from ledger_cli import session_role
    from roles import ShoalSpec, find_spec

    area = str(a.area or "").strip()
    if not area:
        print("ERROR: --area is required (nothing written)")
        return 1
    note = str(a.note or "").strip()
    if not note:
        print("ERROR: --note is required (nothing written)")
        return 1

    spec = None
    sid = str(getattr(a, "sid", "") or "").strip()
    spec_override = str(getattr(a, "spec", "") or "").strip()
    if sid or spec_override or os.environ.get("SHOAL_SPEC"):
        try:
            sp = spec_override or (find_spec(sid, "") if sid else os.environ["SHOAL_SPEC"])
            spec = ShoalSpec.load(sp)
            if not sid:
                sid = spec.sid
        except OSError as exc:
            if sid or spec_override:
                print(f"ERROR: no spec for {sid or spec_override}: {exc}")
                return 1
            spec = None

    mine = session_role(spec)
    by = str(a.by or "").strip() or (mine or "user")
    root = _resolve_root(a, spec)
    _pull_if_sync(root, a.no_sync)
    mdoc = read_models(root)
    if not is_enabled(mdoc):
        print(f"ERROR: {_disabled_msg()}")
        return 1
    st = settings_of(mdoc)
    why = rater_refusal(st["raters"], spec, by, mine=mine)
    if why:
        print(f"ERROR: {why} (nothing written)")
        return 1
    ts = _fmt_utc(_utcnow())
    entry = {
        "ts": ts,
        "area": area,
        "result": a.result,
        "note": note,
        "by": by,
        "group": sid,
    }

    def mutate(doc: dict):
        doc["v"] = 1
        doc.setdefault("messaging", [])
        notes = doc.get("notes")
        if not isinstance(notes, list):
            notes = []
        notes.append(entry)
        doc["notes"] = notes[-NOTE_LIMIT:]
        return doc, len(doc["notes"]), True

    try:
        _, count, pushed = update_json_file(
            root, SHOAL_REL, default_shoal_doc, mutate,
            f"capability: note {area} {a.result} by {by}", sync=not a.no_sync,
        )
    except BoardError as exc:
        print(f"ERROR: {exc}")
        return 1
    suffix = "" if (pushed or a.no_sync) else " (saved locally; remote offline)"
    print(f"noted {area} {a.result} by {by} ({count}/{NOTE_LIMIT} kept in {SHOAL_REL}){suffix}")
    return 0


# ---- ledger-driven messaging report ------------------------------------------------------------

OWN_RUN_TARGETS = ("job:", "resv:", "lease:", "gh-run:", "az-build:", "pool:")


def _percentile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return round(float(s[0]), 2)
    idx = q * (len(s) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    return round(float(s[lo] + (s[hi] - s[lo]) * (idx - lo)), 2)


def _roles_named_in(text: str, role_slugs: list[str], but: str = "") -> list[str]:
    if not text or not role_slugs:
        return []
    hits = []
    for slug in role_slugs:
        if slug == but:
            continue
        m = re.search(r"(?<![\w-])" + re.escape(slug) + r"(?![\w-])", text)
        if m:
            hits.append((m.start(), slug))
    return [s for _, s in sorted(hits)]


def _state_wait_holders(st: dict | None, role_slugs: list[str], role_set: set[str], slug: str) -> list[str]:
    if not st or st.get("state") != "waiting":
        return []
    if str(st.get("target") or "").startswith(OWN_RUN_TARGETS):
        return []
    out: list[str] = []
    b = str(st.get("blocked_on") or "").split(":", 1)[0].strip()
    if b and b != slug and b in role_set:
        out.append(b)
    for r in _roles_named_in(str(st.get("holder") or ""), role_slugs, but=slug):
        if r not in out:
            out.append(r)
    return out


def _holder_working_or_job(hs: dict | None) -> bool:
    if not hs:
        return False
    if hs.get("state") == "active":
        return True
    return (hs.get("state") == "waiting"
            and str(hs.get("target") or "").startswith(OWN_RUN_TARGETS))


def _fmt_dur(minutes: float | None) -> str:
    if minutes is None:
        return "-"
    if minutes >= 120:
        return f"{minutes / 60:.1f}h"
    if minutes >= 10:
        return f"{minutes:.0f}m"
    return f"{minutes:.1f}m"


def messaging_report(root: str, *, sid: str = "", pinned: dict | None = None,
                     hours: float = 72.0, now: dt.datetime | None = None) -> dict:
    """Compute peer request latency, unanswered requests (>3h), and peer wait hours from the ledger only."""
    from capability import _load_spec, group_ids
    from ledger import Ledger

    w1 = now or _utcnow()
    hrs = max(0.01, float(hours))
    w0 = w1 - dt.timedelta(hours=hrs)
    sids = [sid] if sid else group_ids(root)
    groups_read: list[str] = []
    pair_latencies: dict[str, list[float]] = {}
    pair_counts: dict[str, int] = {}
    unanswered: list[dict] = []
    wait_hours: dict[str, float] = {}
    stalled_by_role: dict[str, float] = {}
    total_requests = 0
    total_answered = 0
    total_wait_h = 0.0
    total_stalled_h = 0.0

    for gsid in sids:
        led = Ledger(gsid, root=root, sync=False)
        if not led.exists():
            continue
        spec = _load_spec(root, gsid, pinned)
        if spec is None:
            continue
        groups_read.append(gsid)
        role_harness = {r.slug: (r.ecosystem or "unknown") for r in spec.roles}
        role_slugs = list(role_harness.keys())
        role_set = set(role_slugs)

        parsed: list[tuple[dt.datetime, int, dict]] = []
        for idx, ev in enumerate(led.events(reload=True)):
            t = _parse_utc(ev.get("ts", ""))
            if t is not None:
                parsed.append((t, idx, ev))
        parsed.sort(key=lambda x: (x[0], x[1]))

        # 1) Requests between roles and time to first linked answer (--re) or addressee's next write.
        for pos, (t_req, _, ev) in enumerate(parsed):
            if ev.get("type") != "msg" or ev.get("kind") != "request":
                continue
            if not (w0 <= t_req <= w1):
                continue
            frm = str(ev.get("by") or "")
            to = str(ev.get("to") or "")
            if frm not in role_set or to not in role_set or frm == to:
                continue
            req_id = str(ev.get("id") or "")
            pair = f"{role_harness[frm]}->{role_harness[to]}"
            total_requests += 1
            pair_counts[pair] = pair_counts.get(pair, 0) + 1
            first_resp: dt.datetime | None = None
            for t_ev, _, other in parsed[pos + 1:]:
                if other.get("by") != to:
                    continue
                is_linked = bool(req_id and other.get("type") == "msg" and other.get("re") == req_id)
                is_next_write = (t_ev > t_req) or (t_ev == t_req)
                if is_linked or is_next_write:
                    first_resp = t_ev
                    break
            if first_resp is not None:
                lat_min = max(0.0, (first_resp - t_req).total_seconds() / 60.0)
                pair_latencies.setdefault(pair, []).append(lat_min)
                total_answered += 1
            else:
                age_h = (w1 - t_req).total_seconds() / 3600.0
                if age_h >= UNANSWERED_HOURS:
                    unanswered.append({
                        "group": gsid,
                        "id": req_id,
                        "ts": _fmt_utc(t_req),
                        "by": frm,
                        "to": to,
                        "pair": pair,
                        "age_h": round(age_h, 2),
                    })

        # 2) Peer wait hours and stalled peer wait hours from state timelines.
        state_events: dict[str, list[tuple[dt.datetime, dict]]] = {s: [] for s in role_slugs}
        for t_ev, _, ev in parsed:
            if ev.get("type") == "state":
                by = str(ev.get("by") or "")
                if by in role_set and t_ev <= w1:
                    state_events[by].append((t_ev, ev))

        def state_at(slug: str, at: dt.datetime) -> dict | None:
            cur = None
            for ts_s, sev in state_events.get(slug, []):
                if ts_s <= at:
                    cur = sev
                else:
                    break
            return cur

        for slug in role_slugs:
            evs = state_events.get(slug, [])
            if not evs:
                continue
            for i, (t_start, sev) in enumerate(evs):
                t_end = evs[i + 1][0] if i + 1 < len(evs) else w1
                seg_a = max(t_start, w0)
                seg_b = min(t_end, w1)
                if seg_b <= seg_a:
                    continue
                holders = _state_wait_holders(sev, role_slugs, role_set, slug)
                if not holders:
                    continue
                cuts = {seg_a, seg_b}
                for h in holders:
                    for ts_h, _ in state_events.get(h, []):
                        if seg_a < ts_h < seg_b:
                            cuts.add(ts_h)
                ordered = sorted(cuts)
                for a_t, b_t in zip(ordered, ordered[1:]):
                    dt_h = (b_t - a_t).total_seconds() / 3600.0
                    if dt_h <= 0:
                        continue
                    wait_hours[slug] = wait_hours.get(slug, 0.0) + dt_h
                    total_wait_h += dt_h
                    if not any(_holder_working_or_job(state_at(h, a_t)) for h in holders):
                        stalled_by_role[slug] = stalled_by_role.get(slug, 0.0) + dt_h
                        total_stalled_h += dt_h

    pairs_out: dict[str, dict] = {}
    for pair in sorted(pair_counts):
        lats = pair_latencies.get(pair, [])
        pairs_out[pair] = {
            "count": pair_counts[pair],
            "answered": len(lats),
            "p50_min": _percentile(lats, 0.5),
            "p90_min": _percentile(lats, 0.9),
        }

    unanswered.sort(key=lambda u: u["ts"])
    return {
        "ts": _fmt_utc(w1),
        "scope": sid or "all",
        "groups": groups_read,
        "hours": round(hrs, 2),
        "since": _fmt_utc(w0),
        "until": _fmt_utc(w1),
        "requests": total_requests,
        "answered": total_answered,
        "unanswered_count": len(unanswered),
        "unanswered": unanswered,
        "pairs": pairs_out,
        "wait_hours": {k: round(v, 3) for k, v in sorted(wait_hours.items())},
        "stalled_wait_hours_by_role": {k: round(v, 3) for k, v in sorted(stalled_by_role.items())},
        "total_wait_hours": round(total_wait_h, 3),
        "stalled_wait_hours": round(total_stalled_h, 3),
    }


def save_messaging_summary(root: str, report: dict, *, sync: bool = True) -> tuple[int, bool]:
    """Save a compact dated messaging summary to `capability/shoal.json`, keeping the last 14."""
    summary = {
        "ts": report["ts"],
        "scope": report["scope"],
        "groups": report["groups"],
        "hours": report["hours"],
        "requests": report["requests"],
        "answered": report["answered"],
        "unanswered_count": report["unanswered_count"],
        "pairs": report["pairs"],
        "total_wait_hours": report["total_wait_hours"],
        "stalled_wait_hours": report["stalled_wait_hours"],
    }

    def mutate(doc: dict):
        doc["v"] = 1
        doc.setdefault("notes", [])
        hist = doc.get("messaging")
        if not isinstance(hist, list):
            hist = []
        hist.append(summary)
        doc["messaging"] = hist[-MESSAGING_LIMIT:]
        return doc, len(doc["messaging"]), True

    _, count, pushed = update_json_file(
        root, SHOAL_REL, default_shoal_doc, mutate,
        f"capability: messaging summary {report['scope']} {report['ts'][:10]}", sync=sync,
    )
    return count, pushed


def format_messaging_summary(report: dict) -> str:
    """Three-line messaging summary for the daily spend note."""
    hrs = f"{report['hours']:g}"
    n_groups = len(report.get("groups") or [])
    line1 = (f"Messaging (last {hrs}h, {n_groups} group(s)): "
             f"{report['requests']} req(s), {report['unanswered_count']} unanswered >3h")
    pair_parts = [f"{p} {_fmt_dur(d['p50_min'])}/{_fmt_dur(d['p90_min'])}"
                  for p, d in sorted((report.get("pairs") or {}).items()) if d.get("answered")]
    line2 = "Latency p50/p90: " + (", ".join(pair_parts) if pair_parts else "none")
    line3 = (f"Peer waits: {report['total_wait_hours']:.1f}h total, "
             f"{report['stalled_wait_hours']:.1f}h with holder neither working nor running a job")
    return "\n".join((line1, line2, line3))


def format_messaging_report(report: dict) -> str:
    lines = [
        f"messaging report: scope={report['scope']} ({len(report['groups'])} group(s)), "
        f"last {report['hours']:g}h ({report['since']} to {report['until']})"
    ]
    if report["pairs"]:
        lines.append(f"{'pair':<20} {'req':>4} {'ans':>4} {'p50':>7} {'p90':>7}")
        for pair, d in sorted(report["pairs"].items()):
            lines.append(f"{pair:<20} {d['count']:>4} {d['answered']:>4} "
                         f"{_fmt_dur(d['p50_min']):>7} {_fmt_dur(d['p90_min']):>7}")
    else:
        lines.append("no peer requests in window")
    lines.append(f"unanswered >3h: {report['unanswered_count']}")
    for u in report["unanswered"]:
        lines.append(f"  {u['group']} {u['id']}: {u['by']}->{u['to']} ({u['pair']}), age {u['age_h']:.1f}h")
    lines.append(f"peer waits: {report['total_wait_hours']:.1f}h total, "
                 f"{report['stalled_wait_hours']:.1f}h stalled (holder neither working nor running a job)")
    for slug, wh in sorted(report["wait_hours"].items()):
        sh = report["stalled_wait_hours_by_role"].get(slug, 0.0)
        lines.append(f"  {slug}: {wh:.1f}h waiting ({sh:.1f}h stalled)")
    return "\n".join(lines)


def cmd_messaging_report(a) -> int:
    from roles import ShoalSpec, find_spec

    pinned: dict = {}
    spec = None
    sid = "" if a.all else str(getattr(a, "sid", "") or "").strip()
    if sid:
        try:
            spec = ShoalSpec.load(find_spec(sid, a.spec))
            pinned[spec.sid] = spec
            sid = spec.sid
        except OSError as exc:
            print(f"ERROR: no spec for {sid}: {exc}")
            return 1
    root = _resolve_root(a, spec)
    _pull_if_sync(root, a.no_sync)
    rep = messaging_report(root, sid=sid, pinned=pinned, hours=a.hours)
    saved_note = ""
    if a.save:
        try:
            count, pushed = save_messaging_summary(root, rep, sync=not a.no_sync)
            saved_note = f"saved ({count}/{MESSAGING_LIMIT} in {SHOAL_REL})" + (
                "" if (pushed or a.no_sync) else " [local only; remote offline]"
            )
        except BoardError as exc:
            print(f"ERROR: {exc}")
            return 1
    if a.json:
        print(json.dumps(rep, indent=2))
        return 0
    print(format_messaging_report(rep))
    if saved_note:
        print(saved_note)
    return 0


def main_messaging(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="shoal report messaging",
        description="ledger-driven peer request latency, unanswered requests (>3h), and peer wait hours",
    )
    config.add_id_arg(ap, default="", help="only this group (default: --all)")
    ap.add_argument("--all", action="store_true", help="every group in the ledger repository (default when --shoal omitted)")
    ap.add_argument("--spec", default="")
    ap.add_argument("--ledger-dir", default="")
    ap.add_argument("--hours", type=float, default=72.0, help="window length in hours (default 72)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--save", action="store_true", help=f"save a dated summary to {SHOAL_REL} (keeps last {MESSAGING_LIMIT})")
    ap.add_argument("--no-sync", action="store_true")
    a = ap.parse_args(argv)
    return cmd_messaging_report(a)


def add_subparsers(csub) -> None:
    q = csub.add_parser("enable", help="enable the user-level rolling capability board and set rater models")
    q.add_argument("--raters", required=True,
                   help="comma-separated rater model@effort entries (e.g. model-a@high,model-b@medium)")
    q.add_argument("--per-provider", type=int, default=DEFAULT_PER_PROVIDER,
                   help=f"most recent model@effort entries kept per provider (default {DEFAULT_PER_PROVIDER})")
    q.add_argument("--window", type=int, default=DEFAULT_WINDOW,
                   help=f"rolling results kept per (model@effort, kind) (default {DEFAULT_WINDOW})")
    q.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                   help=f"drop model@effort entries with no result for this many days (default {DEFAULT_MAX_AGE_DAYS})")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_enable)

    q = csub.add_parser("disable", help="turn off the user-level rolling capability board (keeps stored data)")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_disable)

    q = csub.add_parser("status", help="print settings and counts for the user-level capability board")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--json", action="store_true")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_status)

    q = csub.add_parser("rate", help="record one clean|fault result on the rolling capability board (rater model, "
                                     "user, or ext:<label>)")
    config.add_id_arg(q, required=True)
    q.add_argument("--spec", default="")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--subject", required=True, help="the role whose work is rated (its model/effort/provider come from its spec)")
    q.add_argument("--task", required=True,
                   help=f"short free task kind word (suggested: {', '.join(SUGGESTED_KINDS)})")
    q.add_argument("--result", required=True, choices=RESULTS)
    q.add_argument("--note", default="", help="short note on what was checked")
    q.add_argument("--by", default="", help="writer: rater role slug, user, or ext:<label>")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_rate)

    q = csub.add_parser("board", help="compact rolling capability table per provider, newest first")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--json", action="store_true")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_board)

    q = csub.add_parser("note", help="record a free observation about shoal itself (rater model, user, or ext:<label>)")
    q.add_argument("--area", required=True, help="short word naming the area (e.g. wake, handoff, brief)")
    q.add_argument("--result", required=True, choices=NOTE_RESULTS)
    q.add_argument("--note", required=True, help="short observation")
    q.add_argument("--by", default="", help="writer: rater role slug, user, or ext:<label>")
    config.add_id_arg(q, default="", help="group id when --by is a role slug")
    q.add_argument("--spec", default="")
    q.add_argument("--ledger-dir", default="")
    q.add_argument("--no-sync", action="store_true")
    q.set_defaults(func=cmd_note)
