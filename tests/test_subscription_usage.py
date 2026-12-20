"""Hermetic regression controls for account meters, not model token counters."""

import selftest_env  # noqa: F401
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal/ui"))
import subscription_usage as u

FUTURE = 2000000000


def codex(percent=32):
    return {"rateLimits": {"planType": "plus", "primary": {
        "usedPercent": percent, "windowDurationMins": 300, "resetsAt": FUTURE}},
        "api_key": "secret-must-not-land", "accountId": "private-account"}


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-usage-test-")
        self.env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_normalizes_all_providers_and_retains_real_zero(self):
        c = u.normalize("codex", codex())[0]
        self.assertEqual(c["windows"][0]["name"], "5h")
        self.assertEqual(c["windows"][0]["used_percent"], 32)
        cl = u.normalize("claude", {"five_hour": {"utilization": 0, "resets_at": None},
                                   "seven_day": {"utilization": 85, "resets_at": "2030-01-01T00:00:00Z"}})[0]
        self.assertEqual(cl["windows"][0]["used_percent"], 0)
        self.assertEqual(cl["windows"][1]["name"], "week")
        m = u.normalize("muse", {"is_subs_active": True, "subs_tier_name": "Power",
            "subs_usage": {"window": {"used_percent": 101, "resets_at": FUTURE, "window_duration_mins": 300},
                           "weekly": {"used_percent": 55, "resets_at": FUTURE}}})[0]
        self.assertEqual(m["windows"][0]["used_percent"], 101)
        go = u.normalize("opencode-go", {"usage": {
            "rolling": {"usagePercent": .5, "resetAt": FUTURE},
            "weekly": {"used": 3, "limit": 10, "resetAt": FUTURE},
            "monthly": {"usedPercent": 40, "resetsAt": FUTURE}}})[0]
        self.assertEqual([w["used_percent"] for w in go["windows"]], [.5, 30, 40])

    def test_codex_buckets_and_server_denial(self):
        d = codex()
        d["rateLimitsByLimitId"] = {"shared": d["rateLimits"], "other": {
            "primary": {"usedPercent": 5, "windowDurationMins": 60}}}
        d["ordinaryUsageAllowed"] = False
        rows = u.normalize("codex", d)
        self.assertEqual([r["bucket"] for r in rows], ["shared", "other"])
        self.assertTrue(all(r["blocked"] for r in rows))
        self.assertEqual(u.severity({"stale": False}, rows[1]), "critical")

    def test_partial_payload_never_invents_a_window(self):
        rows = u.normalize("claude", {"five_hour": {"utilization": 10}, "seven_day": None})
        self.assertEqual(len(rows[0]["windows"]), 1)
        for provider, data in [("codex", {}), ("claude", {}), ("opencode-go", {}),
                               ("muse", {"is_subs_active": True, "subs_usage": "malformed"}),
                               ("muse", {"is_subs_active": False})]:
            with self.subTest(provider=provider), self.assertRaises(u.UsageError):
                u.normalize(provider, data)

    def test_muse_without_usage_block_is_idle_not_zero_or_error(self):
        # an active subscription whose response carries no subs_usage: no use in the current windows
        rows = u.normalize("muse", {"is_subs_active": True, "subs_tier_name": "Power"})
        self.assertEqual(rows, [{"bucket": "muse", "plan": "Power", "windows": [], "idle": True}])
        doc = {"accounts": [{"provider": "muse", "stale": False, "age_s": 60, "rows": rows}]}
        self.assertEqual(u.summary(doc), "muse: idle")
        self.assertIn("muse: unused since reset", u.render_lines(doc))
        self.assertIn("unused since reset", u.render_table(doc))
        self.assertNotIn("0%", u.render_table(doc))
        self.assertEqual(u.severity(doc["accounts"][0], rows[0]), "ok")

    def test_idle_muse_reading_keeps_the_week_it_last_read_until_the_week_resets(self):
        # a week at 79% read 0% once Muse omitted its usage block at the start of a new short window
        now = time.time()
        week_end = now + 86400
        used = {"is_subs_active": True, "subs_tier_name": "Power", "subs_usage": {
            "window": {"used_percent": 0, "resets_at": now + 3600, "window_duration_mins": 300},
            "weekly": {"used_percent": 79, "resets_at": week_end}}}
        u.collect(["muse"], fetcher=lambda _: used, now=now)
        u.collect(["muse"], force=True, fetcher=lambda _: {"is_subs_active": True, "subs_tier_name": "Power"}, now=now + 60)
        row = u.snapshot(["muse"], now=now + 120)["accounts"][0]["rows"][0]
        self.assertTrue(row["idle"])
        self.assertEqual([(w["name"], w["used_percent"], w.get("carried")) for w in row["windows"]], [("week", 79, True)])
        self.assertIn("week 79%", u.render_lines(u.snapshot(["muse"], now=now + 120)))
        # once the week's reset has passed, nothing read since says otherwise: unused, the next reset rolled forward
        row = u.snapshot(["muse"], now=week_end + 60)["accounts"][0]["rows"][0]
        self.assertEqual([(w["name"], w["used_percent"], w.get("projected")) for w in row["windows"]], [("week", 0, True)])
        self.assertGreater(row["windows"][0]["resets_at"], week_end)

    def test_status_line_retains_denial_without_a_meter_or_in_another_bucket(self):
        rows = u.normalize("codex", {"ordinaryUsageAllowed": False})
        self.assertEqual("codex: LIMIT", u.summary({"accounts": [{"provider": "codex", "rows": rows}]}))
        d = codex()
        d["rateLimitsByLimitId"] = {"normal": d["rateLimits"], "denied": {
            "spendControlReached": True, "primary": {"usedPercent": 5}}}
        rows = u.normalize("codex", d)
        line = u.summary({"accounts": [{"provider": "codex", "rows": rows}]})
        self.assertTrue(line.startswith("codex: 32%/") and line.endswith(" LIMIT"), line)

    def test_bad_percent_is_not_a_green_meter(self):
        for value in [None, "0", True, -1, float("nan"), float("inf")]:
            with self.subTest(value=value), self.assertRaises(u.UsageError):
                u.normalize("codex", codex(value))

    def test_unsupported_extra_spend_and_model_weekly_are_distinct(self):
        rows = u.normalize("claude", {"five_hour": {"utilization": 7},
            "seven_day_opus": {"utilization": 91},
            "extra_usage": {"is_enabled": False, "utilization": 0}})
        self.assertEqual(rows[1]["bucket"], "opus")
        self.assertEqual(len(rows[0]["windows"]), 1)
        rows = u.normalize("claude", {"extra_usage": {"is_enabled": True, "utilization": 25}})
        self.assertEqual(rows[0]["windows"][0]["name"], "extra month")

    def test_shared_cache_deduplicates_and_never_persists_raw_response(self):
        calls = []
        def fetch(p):
            calls.append(p)
            return codex()
        u.collect(["codex", "codex"], fetcher=fetch, now=1000)
        u.collect(["codex"], fetcher=fetch, now=1100)
        self.assertEqual(calls, ["codex"])
        u.collect(["codex"], fetcher=fetch, now=1300)
        self.assertEqual(calls, ["codex", "codex"])
        raw = u.cache_path().read_text()
        self.assertNotIn("secret-must-not-land", raw)
        self.assertNotIn("private-account", raw)
        self.assertEqual(u.cache_path().stat().st_mode & 0o777, 0o600)

    def test_failure_keeps_last_measurement_and_backs_off(self):
        u.collect(["codex"], fetcher=lambda _: codex(), now=1000)
        def fail(_):
            raise RuntimeError("secret-in-exception")
        d = u.collect(["codex"], fetcher=fail, now=1300)
        a = d["accounts"]["codex"]
        self.assertEqual(a["observed_at"], 1000)
        self.assertEqual(a["rows"][0]["windows"][0]["used_percent"], 32)
        self.assertNotIn("secret-in-exception", u.cache_path().read_text())
        self.assertTrue(u.snapshot(["codex"], now=1301)["accounts"][0]["stale"])
        d = u.collect(["codex"], fetcher=fail, now=1600)
        self.assertEqual(d["accounts"]["codex"]["next_poll_at"], 2200)

    def test_host_lock_makes_second_collector_a_reader(self):
        path = u.cache_path()
        path.parent.mkdir(parents=True)
        with open(str(path) + ".lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            def forbidden(_):
                self.fail("second collector reached the network")
            d = u.collect(["codex"], fetcher=forbidden, force=True)
            self.assertEqual(d["accounts"], {})

    def test_fresh_cache_and_expired_reset_are_never_inferred_to_zero(self):
        u.collect(["codex"], fetcher=lambda _: codex(100), now=time.time())
        doc = u.snapshot(["codex"])
        w = doc["accounts"][0]["rows"][0]["windows"][0]
        w["resets_at"] = time.time() - 1
        rendered = u.render(doc)
        self.assertIn("~100%", rendered)
        self.assertIn("refresh due", rendered)
        self.assertRegex(u.summary(doc), r"^codex~: 100%/")  # past its reset: marked, never read as fresh

    def test_ui_readers_are_cache_only_and_unknown_is_visible(self):
        import ui_status
        with patch.object(u, "fetch", side_effect=AssertionError("reader did network")):
            doc = u.snapshot(["muse", "opencode-go"])
            rendered = ui_status.render_text({"shoals": [], "usage": doc})
            line = ui_status.render_line({"shoals": [], "usage": doc})
        self.assertIn("? unavailable", rendered)
        self.assertIn("muse: not collected yet", rendered)
        self.assertIn("opencode: ?", line)
        self.assertNotIn("0%", rendered)

    def test_colours_and_local_zone(self):
        a = {"provider": "codex", "stale": False, "rows": u.normalize("codex", codex(70))}
        with patch.object(u.config, "timezone", return_value="America/Los_Angeles"):
            rendered = u.render({"accounts": [a]}, color=True)
        self.assertIn("\x1b[33m", rendered)
        self.assertIn("America/Los_Angeles", rendered)
        a["rows"][0]["windows"][0]["used_percent"] = 90
        self.assertIn("\x1b[31m", u.render({"accounts": [a]}, color=True))
        self.assertRegex(rendered, r"week\s+\| month")  # the missing windows read as --, never as 0
        self.assertIn("| --   | --    |", rendered)

    def test_status_line_is_percent_numbers_only(self):
        now = time.time()
        w = lambda n, p: {"name": n, "used_percent": p, "resets_at": now + 3600}  # noqa: E731
        doc = {"accounts": [
            {"provider": "codex", "stale": False, "rows": [{"bucket": "codex", "windows": [w("5h", 4.2), w("week", 22.6)]}]},
            {"provider": "claude", "stale": False, "rows": [{"bucket": "claude", "windows": [w("5h", 10), w("week", 87)]}]},
            {"provider": "opencode-go", "stale": False, "rows": [{"bucket": "opencode-go", "windows": [w("5h", 4), w("week", 10), w("month", 13)]}]},
            {"provider": "muse", "stale": True, "rows": [{"bucket": "muse", "windows": [w("5h", 7)]}]}]}
        self.assertEqual(u.summary(doc), "codex: 4%/23%/- | claude: 10%/87%/- | opencode: 4%/10%/13% | muse~: 7%/-/-")
        self.assertNotIn("@", u.summary(doc))  # no reset times in the status bar

    def test_compact_status_line_and_adaptive_width(self):
        import ui_status
        now = time.time()
        w = lambda n, p: {"name": n, "used_percent": p, "resets_at": now + 3600}  # noqa: E731
        usage = {"accounts": [
            {"provider": "codex", "stale": False, "rows": [{"bucket": "codex", "windows": [w("5h", 4), w("week", 23)]}]},
            {"provider": "claude", "stale": False, "rows": [{"bucket": "claude", "windows": [w("5h", 10), w("week", 87)]}]},
            {"provider": "muse", "stale": False, "rows": [{"bucket": "muse", "windows": [w("5h", 17), w("week", 22)]}]},
            {"provider": "opencode-go", "stale": False, "rows": [{"bucket": "opencode-go", "windows": [w("5h", 0), w("week", 0), w("month", 6)]}]}]}
        self.assertEqual(u.summary(usage, compact=True), "cx 4/23/- cl 10/87/- mu 17/22/- oc 0/0/6")
        shoal = lambda sid, needs, stalled: {"id": sid, "mode": {"offline": False, "freeze": False}, "needs_you": needs,  # noqa: E731
                                              "stalled": stalled, "asks_open": 0}
        calm = {"shoals": [shoal("alpha-20261012-165047", 0, 0), shoal("beta-20260921-170946", 0, 0)], "usage": usage}
        line = ui_status.render_line(calm, 80)
        self.assertTrue(line.startswith("codex: 4%/23%/-") and "opencode: 0%/0%/6%" in line and len(line) <= 80, line)
        self.assertNotIn("alpha", line)  # quiet shoals give way to the usage numbers
        busy = {"shoals": [shoal("alpha-20261012-165047", 0, 0), shoal("beta-20260921-170946", 1, 2)], "usage": usage}
        line = ui_status.render_line(busy, 80)
        self.assertTrue(line.startswith("beta: 1! 2 stalled | ") and "oc 0/0/6" in line and len(line) <= 80, line)
        self.assertEqual(ui_status.render_line(busy, 200), "alpha: ok | beta: 1! 2 stalled | " + u.summary(usage))
        self.assertEqual(ui_status.render_line(busy), ui_status.render_line(busy, 200))  # no width: everything

    def test_table_puts_all_windows_of_a_provider_on_one_line(self):
        now = time.time()
        w = lambda n, p, off: {"name": n, "used_percent": p, "resets_at": now + off}  # noqa: E731
        doc = {"accounts": [
            {"provider": "codex", "stale": False, "age_s": 240, "rows": [{"bucket": "codex", "windows": [w("5h", 10, 3600), w("week", 23, 90000)]}]},
            {"provider": "opencode-go", "stale": False, "age_s": 7500,
             "rows": [{"bucket": "opencode-go", "windows": [w("5h", 0, 3600), w("week", 0, 90000), w("month", 6, 900000)]}]}]}
        out = u.render(doc, width=200, color=False)
        rows = {ln.split("|")[1].strip(): ln for ln in out.splitlines() if ln.startswith("| ") and "provider" not in ln}
        self.assertEqual(set(rows), {"codex", "opencode-go"})
        self.assertEqual(rows["codex"].count("%"), 2)
        self.assertEqual(rows["opencode-go"].count("%"), 3)  # 5h, week and month in one row
        self.assertIn("10%", rows["codex"])
        self.assertIn("2h ago", rows["opencode-go"])
        self.assertEqual(len({len(ln) for ln in out.splitlines() if ln.startswith(("|", "+"))}), 1)  # aligned box

    def test_colour_does_not_change_column_alignment(self):
        import re
        now = time.time()
        doc = {"accounts": [{"provider": "claude", "stale": False, "age_s": 60, "rows": [
            {"bucket": "claude", "windows": [{"name": "5h", "used_percent": 95, "resets_at": now + 600},
                                              {"name": "week", "used_percent": 75, "resets_at": now + 90000}]}]}]}
        plain = u.render(doc, width=200, color=False)
        coloured = re.sub(r"\x1b\[[0-9;]*m", "", u.render(doc, width=200, color=True))
        self.assertEqual(plain, coloured)

    def test_bars_never_read_as_empty_or_full_by_rounding(self):
        glyphs = ("#", "-")
        self.assertEqual(u.bar(0, 8, glyphs), ("", "-" * 8))
        self.assertEqual(u.bar(3, 8, glyphs), ("#", "-" * 7))  # a nonzero reading shows
        self.assertEqual(u.bar(99.6, 8, glyphs), ("#" * 7, "-"))  # not yet at the limit
        self.assertEqual(u.bar(100, 8, glyphs), ("#" * 8, ""))
        self.assertEqual(u.bar(150, 4, glyphs), ("#" * 4, ""))

    def test_table_shrinks_its_bars_then_falls_back_to_lines(self):
        now = time.time()
        doc = {"accounts": [{"provider": "muse", "stale": False, "age_s": 60, "rows": [
            {"bucket": "muse", "windows": [{"name": s, "used_percent": 50, "resets_at": now + 3600} for s in ("5h", "week", "month")]}]}]}
        widths = {}
        for width in (200, 116, 104):
            out = u.render(doc, width=width, color=False)
            self.assertTrue(out.startswith("Subscription usage"))
            widths[width] = max(len(ln) for ln in out.splitlines()[1:])
            self.assertLessEqual(widths[width], width)
        self.assertGreater(widths[200], widths[104])
        narrow = u.render(doc, width=60, color=False)
        self.assertNotIn("+--", narrow)  # too narrow for a table: one line per provider
        self.assertIn("muse: 5h 50%", narrow)

    def test_async_refresh_does_not_block_ui(self):
        gate = threading.Event()
        entered = threading.Event()
        def slow(_, **kwargs):
            entered.set()
            gate.wait(2)
        with patch.object(u, "collect", side_effect=slow):
            started = time.monotonic()
            u.refresh_async(["codex"])
            self.assertLess(time.monotonic() - started, .2)
            self.assertTrue(entered.wait(1))
            u.refresh_async(["codex"])
            gate.set()
            for _ in range(100):
                if not u._RUNNING:
                    break
                time.sleep(.01)
        self.assertFalse(u._RUNNING)

    def test_one_bridge_read_covers_multiple_accounts_and_hides_raw_errors(self):
        command = [sys.executable, "-c", "import json; print(json.dumps({'muse': {'error': 'secret-error'}, "
                   "'opencode-go': {'usage': {'monthly': {'usedPercent': 25, 'resetAt': 2000000000}}}}))"]
        bridge = {"command": command, "providers": ["muse", "opencode-go"]}
        def unavailable(_):
            raise u.UsageError("native quota unavailable")
        with patch.object(u, "read_bridge", wraps=u.read_bridge) as reader:
            d = u.collect(["muse", "opencode-go"], bridge=bridge, fetcher=unavailable, now=1000)
        self.assertEqual(reader.call_count, 1)
        self.assertIn("fallback quota reader unavailable", d["accounts"]["muse"]["error"])
        self.assertNotIn("secret-error", u.cache_path().read_text())
        self.assertEqual(d["accounts"]["opencode-go"]["source"], "fallback reader")
        with patch.object(u, "read_bridge", side_effect=AssertionError("cached bridge was polled")):
            u.collect(["muse", "opencode-go"], bridge=bridge, fetcher=unavailable, now=1010)

    def test_bridge_failure_is_visible_and_never_runs_a_shell(self):
        bridge = {"command": [sys.executable, "-c", "raise SystemExit(2)"], "providers": ["muse"]}
        def unavailable(_):
            raise u.UsageError("native quota unavailable")
        d = u.collect(["muse"], bridge=bridge, fetcher=unavailable, now=1000)
        self.assertIn("fallback quota reader unavailable", d["accounts"]["muse"]["error"])
        self.assertNotIn("rows", d["accounts"]["muse"])

    def test_direct_success_never_reads_optional_fallback(self):
        bridge = {"command": ["unused"], "providers": ["codex", "muse"]}
        with patch.object(u, "read_bridge", side_effect=AssertionError("fallback was called")):
            d = u.collect(["codex"], bridge=bridge, fetcher=lambda _: codex(), now=1000)
        self.assertEqual(d["accounts"]["codex"]["source"], "account API")

    def test_fallback_keeps_its_original_observation_time(self):
        bridge = {"command": ["unused"], "providers": ["codex"]}
        def unavailable(_):
            raise u.UsageError("native quota unavailable")
        for observed in (1000, 5001, "invalid"):
            with patch.object(u, "read_bridge", return_value={"codex": dict(codex(), observed_at=observed)}):
                d = u.collect(["codex"], bridge=bridge, fetcher=unavailable, force=True, now=4000)
            if observed == 1000:
                self.assertEqual(d["accounts"]["codex"]["observed_at"], 1000)
                self.assertTrue(u.snapshot(["codex"], now=4001)["accounts"][0]["stale"])
            else:
                self.assertIn("fallback quota reader unavailable", d["accounts"]["codex"]["error"])

    def test_fallback_gets_only_failed_due_providers_on_stdin(self):
        command = [sys.executable, "-c", "import sys,json; d=json.load(sys.stdin); "
                   "assert d['providers']==['muse']; print('{}')"]
        bridge = {"command": command, "providers": ["codex", "muse"]}
        def native(p):
            if p == "muse":
                raise u.UsageError("quota omitted")
            return codex()
        with patch.object(u, "read_bridge", wraps=u.read_bridge) as reader:
            u.collect(["codex", "muse"], bridge=bridge, fetcher=native, now=1000)
        self.assertEqual(reader.call_args.args[1], ["muse"])

    def test_credentials_are_private_data_and_never_shell_code(self):
        path = Path(self.tmp.name) / "usage.env"
        name = "SHOAL_USAGE_OPENCODE_GO_API_KEY"
        path.write_text("# comment\n" + name + "='$(touch never-run)`literal`'\n")
        path.chmod(0o600)
        with patch.dict(os.environ, {"SHOAL_USAGE_ENV_FILE": str(path)}):
            self.assertEqual(u.credential("opencode-go"), "$(touch never-run)`literal`")
            with patch.dict(os.environ, {name: "environment-override"}):
                self.assertEqual(u.credential("opencode-go"), "environment-override")
            path.chmod(0o644)
            with self.assertRaises(u.UsageError):
                u.credential("opencode-go")
            path.chmod(0o600)
            path.write_text("UNRECOGNIZED_KEY=secret\n")
            with self.assertRaises(u.UsageError):
                u.credential("opencode-go")
            path.unlink()
            path.symlink_to(Path(self.tmp.name) / "absent")
            with self.assertRaises(u.UsageError):
                u.credential("opencode-go")

    def test_api_key_override_bypasses_native_store_and_never_enters_cache(self):
        name = "SHOAL_USAGE_OPENCODE_GO_API_KEY"
        with patch.dict(os.environ, {name: "private-test-key"}), \
                patch.object(u, "go_key", side_effect=AssertionError("native key was read")), \
                patch.object(u, "http_json", return_value={"usage": {"weekly": {"usedPercent": 10}}}) as call:
            u.collect(["opencode-go"], now=1000)
        self.assertEqual(call.call_args.args, ("https://opencode.ai/zen/go/v1/usage", "private-test-key"))
        self.assertNotIn("private-test-key", u.cache_path().read_text())

    def test_reset_display_rounds_up_instead_of_inviting_an_early_restart(self):
        with patch.object(u.config, "timezone", return_value="UTC"):
            self.assertEqual(u.reset_text(1792447199.9), "Oct 19 22:00")

    def test_go_current_endpoint_percent_shape(self):
        rows = u.normalize("opencode-go", {"usage": {
            "rolling": {"status": "ok", "percent": 0, "resetsAt": None},
            "weekly": {"status": "ok", "percent": 12, "resetsAt": "2030-01-01T00:00:00Z"},
            "monthly": {"status": "exceeded", "percent": 101, "resetsAt": "2030-02-01T00:00:00Z"}}})
        self.assertEqual([w["used_percent"] for w in rows[0]["windows"]], [0, 12, 101])
        self.assertEqual(u.severity({"stale": False}, rows[0]), "critical")

    def test_codex_transport_never_starts_a_thread_or_turn(self):
        fake = Path(self.tmp.name) / "codex-fixture"
        methods = Path(self.tmp.name) / "methods"
        fake.write_text("#!/usr/bin/env python3\n" + '''import json,sys,os
for line in sys.stdin:
 d=json.loads(line)
 with open(os.environ['USAGE_METHODS'],'a') as f:f.write(d['method']+'\\n')
 if 'id' not in d:continue
 if d['method']=='initialize':r={}
 elif d['method']=='account/rateLimits/read':r={'rateLimits':{'primary':{'usedPercent':12}}}
 else:sys.exit(9)
 print(json.dumps({'id':d['id'],'result':r}),flush=True)
''')
        fake.chmod(0o700)
        with patch.dict(os.environ, {"SHOAL_CODEX_BIN": str(fake), "USAGE_METHODS": str(methods)}):
            d = u.codex_read()
        self.assertEqual(d["rateLimits"]["primary"]["usedPercent"], 12)
        self.assertEqual(methods.read_text().splitlines(), ["initialize", "initialized", "account/rateLimits/read"])

    def test_a_signed_out_codex_host_says_so(self):
        """The server's 'authentication required' reply is named (2026-11-18: a host whose auth.json was gone read as
        a bare 'RPC failed' while its meter kept an old 27% and Codex's own client said 98%)."""
        fake = Path(self.tmp.name) / "codex-signed-out"
        fake.write_text("#!/usr/bin/env python3\n" + '''import json,sys
for line in sys.stdin:
 d=json.loads(line)
 if 'id' not in d:continue
 if d['method']=='initialize':print(json.dumps({'id':d['id'],'result':{}}),flush=True)
 else:print(json.dumps({'id':d['id'],'error':{'code':-32600,'message':'codex account authentication required to read rate limits'}}),flush=True)
''')
        fake.chmod(0o700)
        with patch.dict(os.environ, {"SHOAL_CODEX_BIN": str(fake)}):
            with self.assertRaisesRegex(u.UsageError, "not signed in on this host"):
                u.codex_read()

    def test_an_account_this_host_cannot_read_is_read_from_another_host(self):
        """A failed read takes the freshest direct reading another host holds; the meter says where and why."""
        u.collect(["codex"], fetcher=lambda _: codex(27), now=1000)

        def signed_out(_):
            raise u.UsageError("Codex is not signed in on this host (`codex login`)")

        def peer(observed, percent, source="account API", error=""):
            return {"provider": "codex", "observed_at": observed, "source": source, "error": error,
                    "rows": [{"bucket": "codex", "plan": "plus", "secret": "x",
                              "windows": [{"name": "5h", "used_percent": percent, "resets_at": FUTURE, "minutes": 300}]}]}

        peers = lambda p: [("relay", peer(1290, 50, source="hostb account API")), ("broken", peer(1295, 60, error="x")),
                           ("hostb", peer(1280, 98)), ("future", peer(9999, 70))]
        d = u.collect(["codex"], fetcher=signed_out, peers=peers, force=True, now=1300)
        a = d["accounts"]["codex"]
        self.assertEqual(a["rows"][0]["windows"][0]["used_percent"], 98)  # the direct reading, not the relayed one
        self.assertNotIn("secret", a["rows"][0])
        self.assertEqual((a["source"], a["observed_at"], a["error"]), ("hostb account API", 1280, ""))
        self.assertIn("not signed in", a["local_error"])
        self.assertEqual(a["next_poll_at"], 1300 + u.POLL_S)
        snap = u.snapshot(["codex"], now=1301)
        self.assertFalse(snap["accounts"][0]["stale"])
        self.assertIn("read on hostb; here: Codex is not signed in", u.render_table(snap))
        self.assertIn("read on hostb; here: Codex is not signed in", u.render_lines(snap))
        # nothing newer anywhere: this host's error shows, the peer is asked again at the normal rate
        d = u.collect(["codex"], fetcher=signed_out, peers=lambda p: [("hostb", peer(1280, 98))], force=True, now=1400)
        a = d["accounts"]["codex"]
        self.assertTrue(a["error"].startswith("Codex is not signed in"))
        self.assertEqual((a["observed_at"], a["next_poll_at"]), (1280, 1400 + u.POLL_S))
        # a direct read here again clears the note
        a = u.collect(["codex"], fetcher=lambda _: codex(99), force=True, now=1500)["accounts"]["codex"]
        self.assertEqual((a["source"], a["local_error"]), ("account API", ""))

    def test_an_injected_fetcher_never_asks_other_hosts(self):
        with patch.object(u, "read_peers", side_effect=AssertionError("no ssh under an injected fetcher")):
            def fail(_):
                raise u.UsageError("down")
            d = u.collect(["codex"], fetcher=fail, now=1000)
        self.assertEqual(d["accounts"]["codex"]["error"], "down")

    def test_a_host_asked_by_another_never_asks_in_turn(self):
        """`--no-peers` (peers=False), the form a peer is asked in, keeps the real reader from asking other hosts."""
        def fail(_):
            raise u.UsageError("down")
        with patch.object(u, "fetch", fail), \
                patch.object(u, "read_peers", side_effect=AssertionError("asked another host")) as peers:
            d = u.collect(["codex"], peers=False, now=1000)
            self.assertEqual(d["accounts"]["codex"]["error"], "down")
            peers.assert_not_called()
            peers.side_effect = None
            peers.return_value = []
            u.collect(["codex"], force=True, now=1100)
            peers.assert_called_once_with("codex")


    def test_google_usage_normalization_and_read(self):
        payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {"name": "Claude and GPT models", "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.95},
                        ]},
                        {"name": "Gemini Models", "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9875,
                             "reset_time": "2030-01-07T00:00:00Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.96,
                             "reset_time": "2030-01-01T05:00:00Z"},
                        ]},
                    ]
                },
            },
        }
        rows = u.normalize("google", payload)
        # Gemini group comes first regardless of input order; 5h window comes before week
        self.assertEqual([r["bucket"] for r in rows], ["gemini", "3p"])
        self.assertEqual([(w["name"], w["used_percent"]) for w in rows[0]["windows"]], [("5h", 4.0), ("week", 1.25)])
        self.assertEqual([(w["name"], w["used_percent"], w["resets_at"]) for w in rows[1]["windows"]],
                         [("5h", 5.0, None), ("week", 0.0, None)])
        doc = {"accounts": [{"provider": "google", "stale": False, "age_s": 10, "rows": rows}]}
        self.assertEqual(u.summary(doc), "google: 5%/1%/-")
        self.assertEqual(u.summary(doc, compact=True), "gg 5/1/-")
        self.assertIn("google/gemini", u.render_table(doc))
        self.assertIn("google/3p", u.render_table(doc))
        # unused window without reset_time reads as "unused", not "reset ?"
        tbl = u.render_table(doc)
        lines = u.render_lines(doc)
        self.assertIn("0% unused", tbl)
        self.assertIn("week 0% (unused)", lines)
        self.assertIn("5% reset ?", tbl)
        # ui set ecosystems and usage_providers accept google, and ui_status.usage_providers keeps google
        ui_dir = str(Path(u.__file__).resolve().parent / "ui")
        if ui_dir not in sys.path:
            sys.path.insert(0, ui_dir)
        import types
        import ui_herdr
        import ui_status
        xdg = Path(self.tmp.name) / "xdg"
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            self.assertEqual(ui_herdr.cmd_set(types.SimpleNamespace(key="ecosystems", value="claude,google", from_utc="")), 0)
            self.assertEqual(ui_herdr.cmd_set(types.SimpleNamespace(key="usage_providers", value="claude,google", from_utc="")), 0)
            self.assertEqual(ui_status.active_ecosystems(), ["claude", "google"])
            self.assertEqual(ui_status.usage_providers(), ["claude", "google"])
            self.assertEqual(ui_status.usage_ecosystem("google"), "google")
        # google_read through a fake agy binary: drops SSH vars & GEMINI_API_KEY, leaves updates ON, writes signin in tmp
        import accounts
        self.assertTrue(str(accounts.signin_path()).startswith(self.tmp.name))
        fake = Path(self.tmp.name) / "agy"
        env_log = Path(self.tmp.name) / "agy-env.json"
        fake.write_text(f"""#!{sys.executable}
import json, os, sys
open({str(env_log)!r}, "w").write(json.dumps({{
    "ssh": [k for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in os.environ],
    "gemini_key": os.environ.get("GEMINI_API_KEY"),
    "no_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
}}))
if os.environ.get("FAKE_AGY_OUT"):
    print("Error: Please sign in to view account usage.", file=sys.stderr)
    sys.exit(1)
print(json.dumps({payload!r}))
""")
        fake.chmod(0o700)
        with patch.dict(os.environ, {
            "SHOAL_AGY_BIN": str(fake),
            "SSH_CONNECTION": "1.2.3.4 1 5.6.7.8 22",
            "SSH_CLIENT": "1.2.3.4 1 22",
            "SSH_TTY": "/dev/pts/0",
            "GEMINI_API_KEY": "secret",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }):
            got = u.google_read()
            self.assertEqual(got["status"], "SUCCESS")
            seen = json.loads(env_log.read_text())
            self.assertEqual(seen["ssh"], [])
            self.assertIsNone(seen["gemini_key"])
            self.assertIsNone(seen["no_update"])
            with patch.dict(os.environ, {"FAKE_AGY_OUT": "1"}):
                with self.assertRaisesRegex(u.UsageError, "not signed in on this host"):
                    u.google_read()


if __name__ == "__main__":
    unittest.main()
