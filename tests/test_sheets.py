#!/usr/bin/env python3
"""Unit and CLI tests for `shoal sheets` (REST API helper, OAuth refresh/cache, safety checks)."""
from __future__ import annotations

import selftest_env  # noqa: F401

import datetime
import http.server
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
SHOALD = ROOT / "shoal"
sys.path.insert(0, str(SHOALD))

CLI = [sys.executable, str(SHOALD / "cli.py")]


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def _col_letter(idx: int) -> str:
    out = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _parse_a1(a1: str) -> tuple[str, int, int, int | None, int | None]:
    """Return (sheet, row1, col1, row2_or_None, col2_or_None) for fake server storage."""
    if "!" in a1:
        sheet, rng = a1.split("!", 1)
        if sheet.startswith("'") and sheet.endswith("'"):
            sheet = sheet[1:-1].replace("''", "'")
    else:
        return a1.strip("'"), 1, 1, None, None
    m = re.fullmatch(r"([A-Za-z]+)?(\d+)?(?::([A-Za-z]+)?(\d+)?)?", rng.strip())
    if not m:
        raise ValueError(f"bad range: {a1}")
    c1s, r1s, c2s, r2s = m.groups()
    if c2s is None and r2s is None:
        c2s, r2s = c1s, r1s
    c1 = _col_index(c1s) if c1s else 1
    r1 = int(r1s) if r1s else 1
    c2 = _col_index(c2s) if c2s else None
    r2 = int(r2s) if r2s else None
    return sheet, r1, c1, r2, c2


class FakeSheetsState:
    def __init__(self):
        self.lock = threading.Lock()
        self.spreadsheet_id = "sheet-abc123_XYZ"
        self.title = "Experiment Tracker"
        self.tabs: dict[str, list[list]] = {
            "Sheet1": [["Name", "Score", "Ok"], ["alpha", 1, True]],
            "EmptyTab": [],
            "My Notes": [],
        }
        self.valid_tokens = {"tok-initial-valid", "tok-refreshed-1"}
        self.refresh_response = {
            "access_token": "tok-refreshed-1",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
        self.refresh_status = 200
        self.refresh_calls: list[dict] = []
        self.api_calls: list[dict] = []
        self.tamper_on_readback: dict | None = None
        self.omit_updated_range = False

    def read_range(self, a1: str) -> list[list]:
        sheet, r1, c1, r2, c2 = _parse_a1(a1)
        grid = self.tabs.get(sheet, [])
        if not grid:
            return []
        end_r = r2 if r2 is not None else len(grid)
        out = []
        for r in range(r1 - 1, min(end_r, len(grid))):
            row = grid[r]
            end_c = c2 if c2 is not None else len(row)
            sliced = row[c1 - 1 : end_c]
            while sliced and sliced[-1] == "":
                sliced.pop()
            out.append(list(sliced))
        while out and not out[-1]:
            out.pop()
        return out

    def write_range(self, a1: str, values: list[list]) -> dict:
        sheet, r1, c1, _r2, _c2 = _parse_a1(a1)
        grid = self.tabs.setdefault(sheet, [])
        max_cols = 0
        for ri, row in enumerate(values):
            rr = r1 - 1 + ri
            while len(grid) <= rr:
                grid.append([])
            max_cols = max(max_cols, len(row))
            for ci, val in enumerate(row):
                cc = c1 - 1 + ci
                while len(grid[rr]) <= cc:
                    grid[rr].append("")
                grid[rr][cc] = val
        end_r = r1 + len(values) - 1
        end_c = c1 + max_cols - 1
        updated = f"{sheet}!{_col_letter(c1)}{r1}:{_col_letter(end_c)}{end_r}"
        return {
            "spreadsheetId": self.spreadsheet_id,
            "updatedRange": updated,
            "updatedRows": len(values),
            "updatedColumns": max_cols,
            "updatedCells": sum(len(r) for r in values),
        }

    def append_range(self, a1: str, values: list[list]) -> dict:
        sheet, r1, c1, _r2, _c2 = _parse_a1(a1)
        grid = self.tabs.setdefault(sheet, [])
        start_r = max(r1, len(grid) + 1)
        max_cols = 0
        for ri, row in enumerate(values):
            rr = start_r - 1 + ri
            while len(grid) <= rr:
                grid.append([])
            max_cols = max(max_cols, len(row))
            for ci, val in enumerate(row):
                cc = c1 - 1 + ci
                while len(grid[rr]) <= cc:
                    grid[rr].append("")
                grid[rr][cc] = val
        end_r = start_r + len(values) - 1
        end_c = c1 + max_cols - 1
        updated = f"{sheet}!{_col_letter(c1)}{start_r}:{_col_letter(end_c)}{end_r}"
        updates = {
            "spreadsheetId": self.spreadsheet_id,
            "updatedRows": len(values),
            "updatedColumns": max_cols,
            "updatedCells": sum(len(r) for r in values),
        }
        if not self.omit_updated_range:
            updates["updatedRange"] = updated
        return {"spreadsheetId": self.spreadsheet_id, "tableRange": a1, "updates": updates}


def make_handler(state: FakeSheetsState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def _send_json(self, code: int, payload: dict):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                self._send_json(401, {"error": {"message": "missing bearer token"}})
                return False
            tok = auth[len("Bearer ") :]
            if tok not in state.valid_tokens:
                self._send_json(401, {"error": {"message": "invalid bearer token"}})
                return False
            return True

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            if parsed.path == "/oauth/token":
                form = urllib.parse.parse_qs(body.decode())
                with state.lock:
                    state.refresh_calls.append({k: v[0] for k, v in form.items()})
                    code = state.refresh_status
                    resp = dict(state.refresh_response)
                self._send_json(code, resp)
                return
            if not self._check_auth():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path.endswith(":append"):
                prefix = f"/v4/spreadsheets/{state.spreadsheet_id}/values/"
                if not parsed.path.startswith(prefix):
                    self._send_json(404, {"error": {"message": "not found"}})
                    return
                rng_enc = parsed.path[len(prefix) : -len(":append")]
                rng = urllib.parse.unquote(rng_enc)
                data = json.loads(body.decode())
                with state.lock:
                    state.api_calls.append({"method": "POST", "path": parsed.path, "range": rng, "qs": qs, "body": data})
                    if qs.get("valueInputOption") != ["RAW"]:
                        self._send_json(400, {"error": {"message": "expected valueInputOption=RAW"}})
                        return
                    if qs.get("insertDataOption") != ["INSERT_ROWS"]:
                        self._send_json(400, {"error": {"message": "expected insertDataOption=INSERT_ROWS"}})
                        return
                    res = state.append_range(rng, data.get("values") or [])
                self._send_json(200, res)
                return
            self._send_json(404, {"error": {"message": "not found"}})

        def do_GET(self):  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            info_path = f"/v4/spreadsheets/{state.spreadsheet_id}"
            if parsed.path == info_path:
                with state.lock:
                    state.api_calls.append({"method": "GET", "path": parsed.path, "qs": qs})
                    sheets = [
                        {
                            "properties": {
                                "title": name,
                                "sheetId": idx,
                                "gridProperties": {"rowCount": 100, "columnCount": 26},
                            }
                        }
                        for idx, name in enumerate(state.tabs)
                    ]
                    payload = {
                        "spreadsheetId": state.spreadsheet_id,
                        "properties": {"title": state.title},
                        "sheets": sheets,
                    }
                self._send_json(200, payload)
                return
            prefix = f"/v4/spreadsheets/{state.spreadsheet_id}/values/"
            if parsed.path.startswith(prefix):
                rng = urllib.parse.unquote(parsed.path[len(prefix) :])
                with state.lock:
                    state.api_calls.append({"method": "GET", "path": parsed.path, "range": rng, "qs": qs})
                    vals = state.read_range(rng)
                    if state.tamper_on_readback is not None and vals:
                        target_r = state.tamper_on_readback["row"]
                        target_c = state.tamper_on_readback["col"]
                        if target_r < len(vals) and target_c < len(vals[target_r]):
                            vals[target_r][target_c] = state.tamper_on_readback["value"]
                        state.tamper_on_readback = None
                self._send_json(200, {"range": rng, "majorDimension": "ROWS", "values": vals})
                return
            self._send_json(404, {"error": {"message": "not found"}})

        def do_PUT(self):  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            prefix = f"/v4/spreadsheets/{state.spreadsheet_id}/values/"
            if parsed.path.startswith(prefix):
                rng = urllib.parse.unquote(parsed.path[len(prefix) :])
                data = json.loads(body.decode())
                with state.lock:
                    state.api_calls.append({"method": "PUT", "path": parsed.path, "range": rng, "qs": qs, "body": data})
                    if qs.get("valueInputOption") != ["RAW"]:
                        self._send_json(400, {"error": {"message": "expected valueInputOption=RAW"}})
                        return
                    res = state.write_range(rng, data.get("values") or [])
                self._send_json(200, res)
                return
            self._send_json(404, {"error": {"message": "not found"}})

    return Handler


class SheetsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = FakeSheetsState()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}/v4"
        self.token_url = f"http://127.0.0.1:{self.port}/oauth/token"

        self.data_root = self.root / "data"
        self.data_root.mkdir()
        self.token_file = self.root / "tokens.json"
        self.token_key = "sheets-oauth"
        self.host_toml = self.root / "host.toml"
        self._write_tokens(
            access_token="tok-initial-valid",
            refresh_token="ref-secret-xyz",
            expiry_offset_s=3600,
        )
        self._write_host_config(configured=True)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _write_tokens(self, access_token: str, refresh_token: str, expiry_offset_s: float):
        exp = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=expiry_offset_s)
        data = {
            self.token_key: {
                "client_id": "client-id-fake",
                "client_secret": "client-secret-topsecret",
                "token_url": self.token_url,
                "token": {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    # Go RFC3339Nano shape to verify Python 3.10+ parsing
                    "expiry": exp.strftime("%Y-%m-%dT%H:%M:%S.%f123Z"),
                },
            }
        }
        self.token_file.write_text(json.dumps(data, indent=2) + "\n")

    def _write_host_config(self, configured: bool = True, ledger_dir: str = ""):
        lines = [f'data_root = "{self.data_root}"']
        if ledger_dir:
            lines.append(f'ledger_dir = "{ledger_dir}"')
        if configured:
            lines += [
                "",
                "[sheets]",
                f'token_file = "{self.token_file}"',
                f'token_key = "{self.token_key}"',
            ]
        self.host_toml.write_text("\n".join(lines) + "\n")

    def _init_ledger(self, sid: str = "alpha") -> Path:
        bare = self.root / "ledger-remote.git"
        clone = self.root / "ledger-clone"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "config", "user.name", "selftest"], check=True)
        subprocess.run(["git", "-C", str(clone), "config", "user.email", "selftest@example.invalid"], check=True)
        import ledger as _ledger
        led = _ledger.Ledger(sid, root=str(clone), sync=False)
        led.init("test init")
        self._write_host_config(configured=True, ledger_dir=str(clone))
        return clone

    def _read_system_events(self, clone: Path, sid: str = "alpha") -> list[dict]:
        p = clone / "shoals" / sid / "ledger" / "shoal.jsonl"
        if not p.is_file():
            return []
        out = []
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("event") == "sheets-write":
                out.append(ev)
        return out

    def _env(self, extra: dict | None = None) -> dict:
        env = os.environ.copy()
        env["SHOAL_CONFIG"] = str(self.host_toml)
        env["SHOAL_DATA_ROOT"] = str(self.data_root)
        env["SHOAL_SHEETS_API_BASE"] = self.base_url
        if extra:
            env.update(extra)
        return env

    def _run(self, *args: str, stdin_text: str | None = None, env_extra: dict | None = None):
        return subprocess.run(
            [*CLI, "sheets", *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=self._env(env_extra),
            timeout=15,
        )

    def _rows_file(self, payload, name: str = "rows.json") -> str:
        p = self.root / name
        p.write_text(json.dumps(payload))
        return str(p)

    def test_missing_config_error_and_no_secret_leak(self):
        self._write_host_config(configured=False)
        r = self._run("info", self.state.spreadsheet_id)
        self.assertNotEqual(r.returncode, 0)
        combined = r.stdout + r.stderr
        self.assertIn("token_file", combined)
        self.assertIn("token_key", combined)
        self.assertNotIn("client-secret-topsecret", combined)
        self.assertNotIn("ref-secret-xyz", combined)

    def test_url_parsing_and_info(self):
        url = f"https://docs.google.com/spreadsheets/d/{self.state.spreadsheet_id}/edit#gid=0"
        r = self._run("info", url, "--json")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual(data["id"], self.state.spreadsheet_id)
        self.assertEqual(data["title"], "Experiment Tracker")
        self.assertEqual([s["title"] for s in data["sheets"]], ["Sheet1", "EmptyTab", "My Notes"])

        r_bad = self._run("info", "https://example.com/spreadsheets/d/not-allowed")
        self.assertNotEqual(r_bad.returncode, 0)

        r_text = self._run("info", f"https://docs.google.com/spreadsheets/u/0/d/{self.state.spreadsheet_id}/edit?usp=sharing")
        self.assertEqual(r_text.returncode, 0, r_text.stderr + r_text.stdout)
        self.assertIn("Experiment Tracker", r_text.stdout)
        self.assertIn("EmptyTab", r_text.stdout)

    def test_get_values_text_and_json(self):
        r = self._run("get", self.state.spreadsheet_id, "Sheet1!A1:C2", "--json")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual(data["values"], [["Name", "Score", "Ok"], ["alpha", 1, True]])

        r_txt = self._run("get", self.state.spreadsheet_id, "Sheet1!A1:C2")
        self.assertEqual(r_txt.returncode, 0, r_txt.stderr + r_txt.stdout)
        self.assertIn("Name", r_txt.stdout)
        self.assertIn("alpha", r_txt.stdout)

    def test_refresh_when_near_expiry_cache_reused_and_source_untouched(self):
        # Within 2 minutes of expiry (60s left) triggers refresh
        self._write_tokens(
            access_token="tok-stale-almost-expired",
            refresh_token="ref-secret-xyz",
            expiry_offset_s=60,
        )
        before_bytes = self.token_file.read_bytes()

        r1 = self._run("info", self.state.spreadsheet_id)
        self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
        self.assertEqual(len(self.state.refresh_calls), 1)
        call = self.state.refresh_calls[0]
        self.assertEqual(call["grant_type"], "refresh_token")
        self.assertEqual(call["refresh_token"], "ref-secret-xyz")
        self.assertEqual(call["client_id"], "client-id-fake")
        self.assertEqual(call["client_secret"], "client-secret-topsecret")

        # Source token file is strictly read-only (never modified)
        self.assertEqual(self.token_file.read_bytes(), before_bytes)

        # Cache file exists under shoal data_root with 0600 permissions
        cache_path = self.data_root / "_sheets" / "token_cache.json"
        self.assertTrue(cache_path.is_file())
        mode = stat.S_IMODE(cache_path.stat().st_mode)
        self.assertEqual(mode, 0o600, f"expected 0600, got {oct(mode)}")

        # Second call reuses cache without hitting token endpoint again
        r2 = self._run("get", self.state.spreadsheet_id, "Sheet1!A1:C1", "--json")
        self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
        self.assertEqual(len(self.state.refresh_calls), 1)

    def test_refused_refresh_reports_signin_error_without_secrets(self):
        self._write_tokens(
            access_token="tok-expired",
            refresh_token="ref-secret-xyz",
            expiry_offset_s=-30,
        )
        self.state.refresh_status = 400
        self.state.refresh_response = {
            "error": "invalid_grant",
            "error_description": "Token expired: ref-secret-xyz client-secret-topsecret",
        }
        r = self._run("info", self.state.spreadsheet_id)
        self.assertNotEqual(r.returncode, 0)
        combined = r.stdout + r.stderr
        self.assertIn("sign in again", combined.lower())
        self.assertIn("invalid_grant", combined)
        self.assertNotIn("ref-secret-xyz", combined)
        self.assertNotIn("client-secret-topsecret", combined)
        self.assertNotIn("tok-expired", combined)

    def test_update_empty_range_and_stdin_rows_object(self):
        payload = {"rows": [["label", 42, True], ["beta", 3.5, False]]}
        r = self._run("update", self.state.spreadsheet_id, "EmptyTab!A1:C2", "--from", "-", stdin_text=json.dumps(payload))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.state.tabs["EmptyTab"], [["label", 42, True], ["beta", 3.5, False]])
        puts = [c for c in self.state.api_calls if c["method"] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["qs"].get("valueInputOption"), ["RAW"])

    def test_update_refuses_non_empty_and_overwrite_allows_it(self):
        f = self._rows_file([["new", 9, False]])
        r_refuse = self._run("update", self.state.spreadsheet_id, "Sheet1!A2:C2", "--from", f)
        self.assertNotEqual(r_refuse.returncode, 0)
        self.assertIn("not empty", (r_refuse.stdout + r_refuse.stderr).lower())
        self.assertEqual(self.state.tabs["Sheet1"][1], ["alpha", 1, True])
        self.assertEqual([c for c in self.state.api_calls if c["method"] == "PUT"], [])

        r_over = self._run("update", self.state.spreadsheet_id, "Sheet1!A2:C2", "--from", f, "--overwrite")
        self.assertEqual(r_over.returncode, 0, r_over.stderr + r_over.stdout)
        self.assertEqual(self.state.tabs["Sheet1"][1], ["new", 9, False])

    def test_update_readback_mismatch_exits_nonzero(self):
        f = self._rows_file([["expected", 7, True]])
        self.state.tamper_on_readback = {"row": 0, "col": 1, "value": 999}
        r = self._run("update", self.state.spreadsheet_id, "EmptyTab!A1:C1", "--from", f)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("mismatch", (r.stdout + r.stderr).lower())

    def test_append_writes_and_reads_back(self):
        f = self._rows_file([["beta", 2, False], ["gamma", 3, True]])
        r = self._run("append", self.state.spreadsheet_id, "Sheet1!A1:C2", "--from", f)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(len(self.state.tabs["Sheet1"]), 4)
        self.assertEqual(self.state.tabs["Sheet1"][2], ["beta", 2, False])
        self.assertEqual(self.state.tabs["Sheet1"][3], ["gamma", 3, True])
        posts = [c for c in self.state.api_calls if c["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["qs"].get("insertDataOption"), ["INSERT_ROWS"])
        self.assertEqual(posts[0]["qs"].get("valueInputOption"), ["RAW"])

    def test_dry_run_writes_nothing_and_still_checks_emptiness(self):
        f = self._rows_file([["dry", 1, True]])
        # Non-empty update --dry-run must still refuse
        r_nonempty = self._run("update", self.state.spreadsheet_id, "Sheet1!A2:C2", "--from", f, "--dry-run")
        self.assertNotEqual(r_nonempty.returncode, 0)
        self.assertEqual([c for c in self.state.api_calls if c["method"] == "PUT"], [])

        # Empty update --dry-run prints plan and writes nothing
        r_upd = self._run("update", self.state.spreadsheet_id, "EmptyTab!A1:C1", "--from", f, "--dry-run")
        self.assertEqual(r_upd.returncode, 0, r_upd.stderr + r_upd.stdout)
        self.assertIn("dry-run", r_upd.stdout.lower())
        self.assertEqual(self.state.tabs["EmptyTab"], [])
        self.assertEqual([c for c in self.state.api_calls if c["method"] == "PUT"], [])

        # Append --dry-run prints plan and writes nothing
        r_app = self._run("append", self.state.spreadsheet_id, "Sheet1!A1:C2", "--from", f, "--dry-run")
        self.assertEqual(r_app.returncode, 0, r_app.stderr + r_app.stdout)
        self.assertIn("dry-run", r_app.stdout.lower())
        self.assertEqual(len(self.state.tabs["Sheet1"]), 2)
        self.assertEqual([c for c in self.state.api_calls if c["method"] == "POST"], [])

    def test_too_many_columns_refused(self):
        f = self._rows_file([["a", "b", "c"]])
        r_upd = self._run("update", self.state.spreadsheet_id, "EmptyTab!A1:B2", "--from", f)
        self.assertNotEqual(r_upd.returncode, 0)
        self.assertIn("column", (r_upd.stdout + r_upd.stderr).lower())
        self.assertEqual([c for c in self.state.api_calls if c["method"] == "PUT"], [])

        r_app = self._run("append", self.state.spreadsheet_id, "Sheet1!A1:B2", "--from", f)
        self.assertNotEqual(r_app.returncode, 0)
        self.assertIn("column", (r_app.stdout + r_app.stderr).lower())
        self.assertEqual([c for c in self.state.api_calls if c["method"] == "POST"], [])

    def test_bare_sheet_name_range_is_unbounded(self):
        import sheets
        for name in ("Contacts", "Data2024", "Sheet1", "'My Notes'"):
            self.assertIsNone(sheets.range_max_columns(name), name)
        self.assertEqual(sheets.range_max_columns("A1"), 1)
        self.assertEqual(sheets.range_max_columns("B2:D9"), 3)
        self.assertEqual(sheets.range_max_columns("A:M"), 13)
        self.assertEqual(sheets.range_max_columns("Contacts!A429:M446"), 13)
        f = self._rows_file([["a", "b", "c"]])
        r = self._run("append", self.state.spreadsheet_id, "Sheet1", "--from", f, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)

    def test_quoted_sheet_name_with_spaces(self):
        f = self._rows_file([["note 1", "ok"]])
        r = self._run("update", self.state.spreadsheet_id, "'My Notes'!A1:B1", "--from", f)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.state.tabs["My Notes"], [["note 1", "ok"]])

    def test_ledger_event_logged_without_cell_contents(self):
        clone = self._init_ledger("alpha")
        secret_cell = "SECRET_CELL_VALUE_999"
        f = self._rows_file([[secret_cell, 42, True]])

        # Role caller via $SHOAL_ID / $SHOAL_SLUG
        r_upd = self._run(
            "update", self.state.spreadsheet_id, "EmptyTab!A1:C1", "--from", f, "--no-sync",
            env_extra={"SHOAL_ID": "alpha", "SHOAL_SLUG": "worker"},
        )
        self.assertEqual(r_upd.returncode, 0, r_upd.stderr + r_upd.stdout)

        # Operator caller via --shoal / --by on append
        f2 = self._rows_file([["ANOTHER_PRIVATE_CELL", 7, False]])
        r_app = self._run(
            "append", self.state.spreadsheet_id, "Sheet1!A1:C2", "--from", f2,
            "--shoal", "alpha", "--by", "operator-1", "--no-sync",
        )
        self.assertEqual(r_app.returncode, 0, r_app.stderr + r_app.stdout)

        # Dry-run and mismatch must not log events
        r_dry = self._run(
            "append", self.state.spreadsheet_id, "Sheet1!A1:C2", "--from", f2,
            "--shoal", "alpha", "--slug", "worker", "--dry-run", "--no-sync",
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr + r_dry.stdout)

        self.state.tamper_on_readback = {"row": 0, "col": 1, "value": 999}
        r_bad = self._run(
            "update", self.state.spreadsheet_id, "EmptyTab!A2:C2", "--from", f,
            "--shoal", "alpha", "--slug", "worker", "--no-sync",
        )
        self.assertNotEqual(r_bad.returncode, 0)

        events = self._read_system_events(clone, "alpha")
        self.assertEqual(len(events), 2, events)
        upd_ev, app_ev = events
        self.assertEqual(upd_ev["type"], "system")
        self.assertEqual(upd_ev["by"], "shoal")
        self.assertEqual(upd_ev["op"], "update")
        self.assertEqual(upd_ev["spreadsheet_id"], self.state.spreadsheet_id)
        self.assertEqual(upd_ev["title"], "Experiment Tracker")
        self.assertEqual(upd_ev["range"], "EmptyTab!A1:C1")
        self.assertEqual(upd_ev["rows"], 1)
        self.assertEqual(upd_ev["cols"], 3)
        self.assertEqual(upd_ev["who"], "worker")

        self.assertEqual(app_ev["op"], "append")
        self.assertEqual(app_ev["range"], "Sheet1!A3:C3")
        self.assertEqual(app_ev["rows"], 1)
        self.assertEqual(app_ev["cols"], 3)
        self.assertEqual(app_ev["who"], "operator-1")

        raw_ledger = (clone / "shoals" / "alpha" / "ledger" / "shoal.jsonl").read_text()
        self.assertNotIn(secret_cell, raw_ledger)
        self.assertNotIn("ANOTHER_PRIVATE_CELL", raw_ledger)

    def test_brief_line_only_when_configured(self):
        from unittest.mock import patch
        import briefs
        import config
        from roles import Role, ShoalSpec

        spec = ShoalSpec(sid="alpha", incarnation=1, dir=str(self.root), ledger={"dir": str(self.root / "no-ledger")})
        roles = [
            Role(slug="a", title="A", ecosystem=eco, doc=str(self.root / "doc.md"), fill="self")
            for eco in ("claude", "codex", "muse", "google", "opencode")
        ]

        with patch.dict(os.environ, {"SHOAL_CONFIG": str(self.host_toml), "SHOAL_DATA_ROOT": str(self.data_root)}):
            self._write_host_config(configured=False)
            config._CACHE.clear()
            for role in roles:
                b = briefs.brief_for(role, spec)
                self.assertNotIn("SHEETS:", b, f"unexpected sheets line for {role.ecosystem} when unconfigured")

            self._write_host_config(configured=True)
            config._CACHE.clear()
            for role in roles:
                b = briefs.brief_for(role, spec)
                lines = [ln for ln in b.splitlines() if ln.startswith("SHEETS:")]
                self.assertEqual(len(lines), 1, f"expected one SHEETS line for {role.ecosystem}, got {lines}")
                self.assertIn("sheets", lines[0])
                self.assertIn("headless", lines[0])
                self.assertIn("MCP", lines[0])


if __name__ == "__main__":
    unittest.main()
