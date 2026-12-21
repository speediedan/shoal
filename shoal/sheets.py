#!/usr/bin/env python3
"""Google Sheets REST API helper (`shoal sheets`): headless reads and writes without MCP form prompts.

Reads an existing OAuth token store configured in `config/host.toml`:

    [sheets]
    token_file = "<path>"
    token_key = "<key>"

The token file is read-only. When its access token is within two minutes of expiry, shoal refreshes
it with `grant_type=refresh_token` and caches the fresh access token (mode 0600) under its
host-local data root (`<data_root>/_sheets/token_cache.json`). Tokens and secrets are never printed.

Standard library only (`urllib`). Tests may override the API base URL with `SHOAL_SHEETS_API_BASE`.
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

DEFAULT_API_BASE = "https://sheets.googleapis.com/v4"
EXPIRY_MARGIN_S = 120
HTTP_TIMEOUT_S = 30
WRITE_EVENT = "sheets-write"
_SAFE_ERR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_URL_PATH_RE = re.compile(r"^/spreadsheets/(?:u/\d+/)?d/([A-Za-z0-9_-]+)(?:/|$)")
_CELL_PART_RE = re.compile(r"^([A-Za-z]+)?(\d+)?(?::([A-Za-z]+)?(\d+)?)?$")
_FRAC_RE = re.compile(r"\.(\d+)")
_BARE_CELLS_RE = re.compile(r"^[A-Za-z]{0,3}(?:\d+(?::[A-Za-z]{0,3}\d*)?|:[A-Za-z]{0,3}\d*)$")


class SheetsError(RuntimeError):
    """User-facing error from `shoal sheets` (guaranteed free of tokens and secrets)."""


def api_base() -> str:
    return (config.env("SHEETS_API_BASE") or DEFAULT_API_BASE).rstrip("/")


def state_dir() -> str:
    return os.path.join(config.data_root(), "_sheets")


def cache_path() -> str:
    return os.path.join(state_dir(), "token_cache.json")


def _lock_path() -> str:
    return os.path.join(state_dir(), "token_cache.lock")


def _cache_key(token_file: str, token_key: str) -> str:
    raw = f"{os.path.realpath(token_file)}\0{token_key}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _now_ts() -> float:
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def _parse_expiry(raw) -> float | None:
    """Parse an OAuth expiry (epoch seconds or RFC3339 string, including nanoseconds on Python 3.10)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if math.isfinite(raw) else None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # Truncate fractional seconds to 6 digits (Python 3.10 fromisoformat rejects nanoseconds).
    s = _FRAC_RE.sub(lambda m: "." + (m.group(1)[:6]).ljust(6, "0"), s, count=1)
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _read_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(path: str, data: dict) -> None:
    config.guard_write(path)
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    config.guard_write(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_token_entry() -> tuple[str, str, dict]:
    cfg = config.sheets()
    token_file = cfg["token_file"]
    token_key = cfg["token_key"]
    if not token_file or not token_key:
        missing = [k for k in ("token_file", "token_key") if not cfg[k]]
        raise SheetsError(
            f"Google Sheets is not configured on this host: set [sheets] {', '.join(missing)} "
            f"in {config.config_path()}"
        )
    try:
        with open(token_file, encoding="utf-8") as fh:
            store = json.load(fh)
    except FileNotFoundError as exc:
        raise SheetsError(f"[sheets] token_file does not exist: {token_file}") from exc
    except OSError as exc:
        raise SheetsError(f"[sheets] token_file could not be read: {token_file} ({exc.strerror or type(exc).__name__})") from exc
    except ValueError as exc:
        raise SheetsError(f"[sheets] token_file is not valid JSON: {token_file}") from exc
    if not isinstance(store, dict) or not isinstance(store.get(token_key), dict):
        raise SheetsError(f"[sheets] token_key {token_key!r} not found in {token_file}")
    return token_file, token_key, store[token_key]


def _refresh_access_token(entry: dict) -> tuple[str, float]:
    token_obj = entry.get("token") if isinstance(entry.get("token"), dict) else {}
    token_url = str(entry.get("token_url") or "").strip()
    client_id = str(entry.get("client_id") or "").strip()
    client_secret = str(entry.get("client_secret") or "")
    refresh_token = str(token_obj.get("refresh_token") or "")
    if not token_url or not client_id or not refresh_token:
        raise SheetsError(
            "OAuth token entry is missing token_url, client_id, or refresh_token; "
            "the person must sign in again on this host"
        )
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        form["client_secret"] = client_secret
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_code = ""
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
            candidate = str(body.get("error") or "") if isinstance(body, dict) else ""
            if _SAFE_ERR_CODE_RE.match(candidate):
                err_code = candidate
        except Exception:  # noqa: BLE001
            err_code = ""
        detail = f" ({err_code})" if err_code else ""
        raise SheetsError(
            f"OAuth token refresh was refused (HTTP {exc.code}){detail}; "
            "the person must sign in again on this host"
        ) from None
    except urllib.error.URLError as exc:
        raise SheetsError(f"OAuth token refresh failed: {exc.reason}") from None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise SheetsError("OAuth token refresh returned invalid JSON; the person must sign in again on this host") from exc
    access_token = str(payload.get("access_token") or "") if isinstance(payload, dict) else ""
    if not access_token:
        raise SheetsError("OAuth token refresh returned no access_token; the person must sign in again on this host")
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and expires_in > 0:
        expiry = _now_ts() + float(expires_in)
    else:
        expiry = 0.0
    return access_token, expiry


def get_access_token() -> str:
    """Return a valid Bearer access token, refreshing into shoal's 0600 cache when within 2 minutes of expiry."""
    token_file, token_key, entry = _load_token_entry()
    ckey = _cache_key(token_file, token_key)
    cpath = cache_path()
    lpath = _lock_path()
    config.guard_write(lpath)
    os.makedirs(os.path.dirname(lpath), exist_ok=True)
    with open(lpath, "a+") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        now = _now_ts()
        cache = _read_cache(cpath)
        cached = cache.get(ckey) if isinstance(cache.get(ckey), dict) else {}
        cached_tok = str(cached.get("access_token") or "")
        cached_exp = _parse_expiry(cached.get("expiry"))
        if cached_tok and cached_exp is not None and (cached_exp - now) > EXPIRY_MARGIN_S:
            return cached_tok

        token_obj = entry.get("token") if isinstance(entry.get("token"), dict) else {}
        file_tok = str(token_obj.get("access_token") or "")
        file_exp = _parse_expiry(token_obj.get("expiry"))
        if file_tok and file_exp is not None and (file_exp - now) > EXPIRY_MARGIN_S:
            return file_tok

        fresh_tok, fresh_exp = _refresh_access_token(entry)
        if fresh_exp > 0:
            exp_iso = datetime.datetime.fromtimestamp(fresh_exp, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cache[ckey] = {"access_token": fresh_tok, "expiry": fresh_exp, "expires_at": exp_iso}
            _write_cache(cpath, cache)
        return fresh_tok


def extract_spreadsheet_id(ref: str) -> str:
    """Accept a spreadsheet id or a docs.google.com/spreadsheets URL and return the spreadsheet id."""
    s = str(ref or "").strip()
    if not s:
        raise SheetsError("spreadsheet id or URL is required")
    if "://" in s:
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or host != "docs.google.com":
            raise SheetsError(f"unsupported spreadsheet URL host: {parsed.hostname or '(none)'} (expected docs.google.com)")
        m = _URL_PATH_RE.match(parsed.path)
        if not m:
            raise SheetsError("could not extract spreadsheet id from docs.google.com URL")
        return m.group(1)
    if not _SHEET_ID_RE.match(s):
        raise SheetsError(f"invalid spreadsheet id: {s!r}")
    return s


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def range_max_columns(a1: str) -> int | None:
    """Maximum number of columns allowed by an A1 range, or None when unbounded."""
    s = str(a1 or "").strip()
    if not s:
        raise SheetsError("A1 range is required")
    if "!" in s:
        _sheet, part = s.rsplit("!", 1)
    else:
        # Without "!", a bare word is a sheet name (unbounded) unless it reads as cells: at most three
        # column letters, then a row number or a ":" (`A1`, `B2:D9`, `A:M`); `Contacts` and `Data2024` are sheets.
        part = s
        if not _BARE_CELLS_RE.match(part):
            return None
    part = part.strip()
    if not part:
        return None
    m = _CELL_PART_RE.match(part)
    if not m:
        raise SheetsError(f"invalid A1 range: {a1!r}")
    c1s, r1s, c2s, r2s = m.groups()
    if not c1s and not c2s:
        return None
    if c1s and not c2s and not r2s and ":" not in part:
        return 1
    if c1s and not c2s:
        return None
    if not c1s and c2s:
        return None
    c1 = _col_index(c1s)
    c2 = _col_index(c2s)
    if c2 < c1:
        raise SheetsError(f"invalid A1 range (end column precedes start column): {a1!r}")
    return c2 - c1 + 1


def _load_rows(source: str) -> list[list]:
    if source == "-":
        raw = sys.stdin.read()
        label = "stdin"
    else:
        try:
            with open(source, encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as exc:
            raise SheetsError(f"could not read --from file {source!r}: {exc.strerror or type(exc).__name__}") from exc
        label = source
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SheetsError(f"invalid JSON in {label}: {exc}") from exc
    if isinstance(data, dict):
        if "rows" not in data:
            raise SheetsError(f"JSON object in {label} must have a 'rows' key")
        rows = data["rows"]
    elif isinstance(data, list):
        rows = data
    else:
        raise SheetsError(f"JSON in {label} must be a list of rows or an object with a 'rows' key")
    if not isinstance(rows, list) or not rows:
        raise SheetsError(f"rows in {label} must be a non-empty list of rows")
    clean: list[list] = []
    for ri, row in enumerate(rows, start=1):
        if not isinstance(row, list):
            raise SheetsError(f"row {ri} in {label} must be a list")
        crow: list = []
        for ci, cell in enumerate(row, start=1):
            if isinstance(cell, (str, bool)):
                crow.append(cell)
            elif isinstance(cell, (int, float)):
                if not math.isfinite(cell):
                    raise SheetsError(f"row {ri} col {ci} in {label} must be a finite number")
                crow.append(cell)
            else:
                raise SheetsError(f"row {ri} col {ci} in {label} must be a string, number, or boolean")
        clean.append(crow)
    return clean


def _check_columns(a1: str, rows: list[list]) -> int:
    max_cols = range_max_columns(a1)
    width = max((len(r) for r in rows), default=0)
    if max_cols is not None:
        for ri, row in enumerate(rows, start=1):
            if len(row) > max_cols:
                raise SheetsError(
                    f"row {ri} has {len(row)} columns, but range {a1!r} allows at most {max_cols}"
                )
    return width


def _api_request(method: str, path: str, token: str, query: dict | None = None, body: dict | None = None) -> dict:
    url = api_base() + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        msg = ""
        try:
            err_body = json.loads(exc.read().decode("utf-8", errors="replace"))
            if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
                msg = str(err_body["error"].get("message") or "")[:200]
        except Exception:  # noqa: BLE001
            msg = ""
        suffix = f": {msg}" if msg else ""
        if exc.code == 401:
            raise SheetsError(f"Sheets API rejected authorization (HTTP 401){suffix}; the person may need to sign in again") from None
        raise SheetsError(f"Sheets API {method} failed (HTTP {exc.code}){suffix}") from None
    except urllib.error.URLError as exc:
        raise SheetsError(f"Sheets API request failed: {exc.reason}") from None
    try:
        out = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError as exc:
        raise SheetsError("Sheets API returned invalid JSON") from exc
    return out if isinstance(out, dict) else {}


def _fetch_info(spreadsheet_id: str, token: str) -> dict:
    data = _api_request(
        "GET",
        f"/spreadsheets/{urllib.parse.quote(spreadsheet_id, safe='')}",
        token,
        query={"fields": "spreadsheetId,properties.title,sheets.properties(title,sheetId,gridProperties)"},
    )
    props = data.get("properties") if isinstance(data.get("properties"), dict) else {}
    sheets = []
    for item in data.get("sheets") or []:
        sp = item.get("properties") if isinstance(item, dict) and isinstance(item.get("properties"), dict) else {}
        gp = sp.get("gridProperties") if isinstance(sp.get("gridProperties"), dict) else {}
        sheets.append({
            "title": str(sp.get("title") or ""),
            "sheetId": sp.get("sheetId"),
            "rows": gp.get("rowCount"),
            "cols": gp.get("columnCount"),
        })
    return {
        "id": str(data.get("spreadsheetId") or spreadsheet_id),
        "title": str(props.get("title") or ""),
        "sheets": sheets,
    }


def _fetch_values(spreadsheet_id: str, a1: str, token: str, render_option: str = "") -> tuple[str, list[list]]:
    query = {"valueRenderOption": render_option} if render_option else None
    data = _api_request(
        "GET",
        f"/spreadsheets/{urllib.parse.quote(spreadsheet_id, safe='')}/values/{urllib.parse.quote(a1, safe='')}",
        token,
        query=query,
    )
    vals = data.get("values")
    return str(data.get("range") or a1), vals if isinstance(vals, list) else []


def _is_empty(values: list[list]) -> bool:
    for row in values:
        if isinstance(row, list):
            for cell in row:
                if cell is not None and cell != "":
                    return False
    return True


def _cells_equal(expected, actual) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return isinstance(expected, bool) and isinstance(actual, bool) and expected is actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return expected == actual
    return type(expected) is type(actual) and expected == actual


def _compare_values(expected: list[list], actual: list[list]) -> list[str]:
    """Compare written rows against read-back values; return human-readable mismatch strings."""
    mismatches: list[str] = []
    for ri, exp_row in enumerate(expected):
        act_row = actual[ri] if ri < len(actual) and isinstance(actual[ri], list) else []
        for ci, exp_val in enumerate(exp_row):
            act_val = act_row[ci] if ci < len(act_row) else ""
            if not _cells_equal(exp_val, act_val):
                mismatches.append(f"row {ri + 1} col {ci + 1}: expected {exp_val!r}, got {act_val!r}")
                if len(mismatches) >= 10:
                    return mismatches
    return mismatches


def _format_cell(val) -> str:
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    return str(val)


def brief_line(role=None, sid: str = "") -> str:
    """One short brief line when `[sheets]` is configured on this host; '' otherwise."""
    if not config.sheets_configured():
        return ""
    return (f"\n\nSHEETS: read and write Google Sheets with `{config.cli()} sheets` "
            f"(no confirmation form, works headless); prefer it to an MCP server for writes.")


def _log_write(args, op: str, spreadsheet_id: str, title: str, written_range: str, row_count: int, col_count: int) -> int:
    sid = str(getattr(args, "sid", "") or "").strip()
    who = str(getattr(args, "by", "") or getattr(args, "slug", "") or "").strip()
    if not sid or not who:
        return 0
    from ledger import Ledger, LedgerError, SYSTEM_WRITER
    led = Ledger(sid, root=(args.ledger_dir or None), sync=not args.no_sync)
    if not led.exists():
        print(f"WARNING: ledger for {sid} not found; {WRITE_EVENT} event not logged", file=sys.stderr)
        return 0
    try:
        led.append(
            SYSTEM_WRITER,
            "system",
            event=WRITE_EVENT,
            op=op,
            spreadsheet_id=spreadsheet_id,
            title=title,
            range=written_range,
            rows=row_count,
            cols=col_count,
            who=who,
        )
    except LedgerError as exc:
        print(f"ERROR: write succeeded, but logging {WRITE_EVENT} failed: {exc}", file=sys.stderr)
        return 4
    return 0


def cmd_sheets(args) -> int:
    try:
        sid = extract_spreadsheet_id(args.spreadsheet)
        if args.sheets_cmd == "info":
            token = get_access_token()
            info = _fetch_info(sid, token)
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                print(f"{info['title']} ({info['id']})")
                for s in info["sheets"]:
                    print(f"  - {s['title']}")
            return 0

        if args.sheets_cmd == "get":
            token = get_access_token()
            rng, values = _fetch_values(sid, args.range, token)
            if args.json:
                print(json.dumps({"id": sid, "range": rng, "values": values}, indent=2))
            else:
                for row in values:
                    print("\t".join(_format_cell(c) for c in row))
            return 0

        rows = _load_rows(args.from_file)
        width = _check_columns(args.range, rows)
        token = get_access_token()
        info = _fetch_info(sid, token)
        title = info["title"]

        if args.sheets_cmd == "update":
            _rng, existing = _fetch_values(sid, args.range, token)
            if not _is_empty(existing) and not args.overwrite:
                raise SheetsError(
                    f"range {args.range!r} in {sid} is not empty; pass --overwrite to replace it"
                )
            if args.dry_run:
                mode = " (overwrite)" if args.overwrite else ""
                print(f"[dry-run] would update {title!r} ({sid}) range {args.range}: {len(rows)} row(s), {width} col(s){mode}")
                return 0
            _api_request(
                "PUT",
                f"/spreadsheets/{urllib.parse.quote(sid, safe='')}/values/{urllib.parse.quote(args.range, safe='')}",
                token,
                query={"valueInputOption": "RAW"},
                body={"range": args.range, "majorDimension": "ROWS", "values": rows},
            )
            _rb_rng, readback = _fetch_values(sid, args.range, token, render_option="UNFORMATTED_VALUE")
            mismatches = _compare_values(rows, readback)
            if mismatches:
                print(f"ERROR: read-back mismatch after update on {args.range}:", file=sys.stderr)
                for m in mismatches:
                    print(f"  {m}", file=sys.stderr)
                return 1
            print(f"updated {title!r} ({sid}) range {args.range}: {len(rows)} row(s), {width} col(s) (verified)")
            return _log_write(args, "update", sid, title, args.range, len(rows), width)

        if args.sheets_cmd == "append":
            _rng, existing = _fetch_values(sid, args.range, token)
            if args.dry_run:
                print(
                    f"[dry-run] would append to {title!r} ({sid}) table {args.range} "
                    f"(currently {len(existing)} row(s)): {len(rows)} row(s), {width} col(s)"
                )
                return 0
            res = _api_request(
                "POST",
                f"/spreadsheets/{urllib.parse.quote(sid, safe='')}/values/{urllib.parse.quote(args.range, safe='')}:append",
                token,
                query={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                body={"majorDimension": "ROWS", "values": rows},
            )
            updates = res.get("updates") if isinstance(res.get("updates"), dict) else {}
            updated_range = str(updates.get("updatedRange") or "")
            if not updated_range:
                raise SheetsError("Sheets API append returned no updates.updatedRange to verify")
            _rb_rng, readback = _fetch_values(sid, updated_range, token, render_option="UNFORMATTED_VALUE")
            mismatches = _compare_values(rows, readback)
            if mismatches:
                print(f"ERROR: read-back mismatch after append on {updated_range}:", file=sys.stderr)
                for m in mismatches:
                    print(f"  {m}", file=sys.stderr)
                return 1
            print(f"appended to {title!r} ({sid}) range {updated_range}: {len(rows)} row(s), {width} col(s) (verified)")
            return _log_write(args, "append", sid, title, updated_range, len(rows), width)

        raise SheetsError(f"unknown sheets command: {args.sheets_cmd}")
    except SheetsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


def _add_write_args(parser) -> None:
    parser.add_argument("--from", dest="from_file", required=True, metavar="FILE_OR_DASH")
    parser.add_argument("--dry-run", action="store_true", help="check and print plan without writing")
    config.add_id_arg(parser, default=os.environ.get("SHOAL_ID", ""), help="group id for sheets-write ledger event (default $SHOAL_ID)")
    parser.add_argument("--slug", default=os.environ.get("SHOAL_SLUG", ""), help="role slug (default $SHOAL_SLUG)")
    parser.add_argument("--by", default="", help="operator label when not writing as a role")
    parser.add_argument("--ledger-dir", default="")
    parser.add_argument("--no-sync", action="store_true", help="local clone only (tests/offline)")


def add_parser(sub) -> None:
    p = sub.add_parser("sheets", help="read and write Google Sheets via the REST API (headless)")
    ssub = p.add_subparsers(dest="sheets_cmd", required=True)

    pi = ssub.add_parser("info", help="show spreadsheet title and tab names")
    pi.add_argument("spreadsheet", metavar="ID_OR_URL")
    pi.add_argument("--json", action="store_true")
    pi.set_defaults(func=cmd_sheets)

    pg = ssub.add_parser("get", help="read values from an A1 range")
    pg.add_argument("spreadsheet", metavar="ID_OR_URL")
    pg.add_argument("range", metavar="RANGE")
    pg.add_argument("--json", action="store_true")
    pg.set_defaults(func=cmd_sheets)

    pu = ssub.add_parser("update", help="write rows to an empty range (or with --overwrite), then verify")
    pu.add_argument("spreadsheet", metavar="ID_OR_URL")
    pu.add_argument("range", metavar="RANGE")
    pu.add_argument("--overwrite", action="store_true", help="allow writing into a non-empty range")
    _add_write_args(pu)
    pu.set_defaults(func=cmd_sheets)

    pa = ssub.add_parser("append", help="append rows to a table range, then verify")
    pa.add_argument("spreadsheet", metavar="ID_OR_URL")
    pa.add_argument("range", metavar="RANGE")
    _add_write_args(pa)
    pa.set_defaults(func=cmd_sheets)


if __name__ == "__main__":
    sys.exit("run `shoal sheets`")
