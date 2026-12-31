"""The meter's finer and scoped readings, a provider's changed answer (usage_shape) and the worth of a point (quota_worth)."""

import selftest_env  # noqa: F401
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal/ui"))
import accounts
import quota_worth as q
import subscription_usage as u
import usage_shape as s

SOON = "2030-01-01T00:00:00Z"
NOW = 1_800_000_000.0


def limit(kind, whole, fine=None, scope=None, key=None):
    return {"kind": kind, "group": "session" if kind == "session" else "weekly", "percent": whole, "resets_at": SOON,
            "scope": scope, **({"percent_precise": fine} if fine is not None else {}), **({"scope_key": key} if key else {})}


def answer(fable=0.0, week=38.4):
    return {"five_hour": {"utilization": 10, "resets_at": SOON}, "seven_day": {"utilization": round(week), "resets_at": SOON},
            "limits": [limit("session", 10, 9.7), limit("weekly_all", round(week), week),
                       limit("weekly_scoped", round(fable), fable, {"model": {"id": None, "display_name": "Fable"}}, "fable")]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shoal-usage-watch-")
        self.env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.tmp.name, "SHOAL_DATA_ROOT": self.tmp.name + "/data"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class Meter(Base):
    def test_finer_percents_and_a_models_own_limit_are_read(self):
        rows = u.normalize("claude", answer(fable=42.5))
        self.assertEqual([w["used_percent"] for w in rows[0]["windows"]], [9.7, 38.4])
        self.assertEqual((rows[1]["scope"], rows[1]["windows"][0]["name"], rows[1]["windows"][0]["used_percent"]), ("fable", "week", 42.5))
        self.assertEqual(u.peer_rows(rows)[1]["scope"], "fable")

    def test_a_finer_number_on_another_scale_is_not_taken(self):
        d = {"five_hour": {"utilization": 38, "utilization_precise": .38, "resets_at": SOON}}
        self.assertEqual(u.normalize("claude", d)[0]["windows"][0]["used_percent"], 38)

    def test_the_new_list_alone_is_enough_and_junk_in_it_is_no_reading(self):
        d = answer()
        del d["five_hour"], d["seven_day"]
        self.assertEqual([w["used_percent"] for w in u.normalize("claude", d)[0]["windows"]], [9.7, 38.4])
        for junk in ({"limits": "x"}, {"limits": [None, 3]}, {"limits": []}):
            with self.subTest(junk), self.assertRaises(u.UsageError):
                u.normalize("claude", junk)

    def test_a_scoped_limit_binds_only_its_model(self):
        row = {"provider": "claude", "rows": u.normalize("claude", answer(fable=100.0))}
        now = u.stamp(SOON) - 3 * 86400
        self.assertEqual(accounts.near_limit(row, now, model="claude-fable-5-2"), "week 100% used")
        self.assertEqual(accounts.headroom(row, now, model="claude-fable-5-2")[0], 0.0)
        for other in ("", "claude-opus-5-6"):
            self.assertEqual(accounts.near_limit(row, now, model=other), "")
            self.assertGreater(accounts.room(row, now, model=other), .5)
        with patch.object(accounts.config, "provider_default", lambda p: ("claude-fable-5-2", "")):  # what "" runs on
            self.assertEqual(accounts.near_limit(row, now), "week 100% used")

    def test_an_unused_scoped_limit_takes_no_line_and_a_used_one_is_not_the_accounts(self):
        doc = lambda f: {"accounts": [{"provider": "claude", "age_s": 1, "rows": u.normalize("claude", answer(fable=f))}]}  # noqa: E731
        for render in (u.render_lines, u.render_table):
            self.assertNotIn("fable", render(doc(0.0)))
            self.assertIn("claude/fable", render(doc(12.0)))

    def test_the_status_bars_show_a_scoped_limit_only_when_asked(self):
        doc = {"accounts": [{"provider": "claude", "age_s": 1, "rows": u.normalize("claude", answer(fable=92.0))}, {"provider": "x", "rows": []}]}
        bar = u.apart(doc, False)
        self.assertEqual([[r["bucket"] for r in a["rows"]] for a in bar["accounts"]], [["claude"], []])
        self.assertEqual(([r["scope"] for r in bar["accounts"][0]["scoped"]], bar["accounts"][1]), (["fable"], doc["accounts"][1]))
        self.assertEqual(u.summary(bar).split(" | ")[0], "claude: 10%/38%/-")
        self.assertIs(u.apart(doc, True), doc)
        self.assertEqual(u.summary(doc).split(" | ")[0], "claude: 10%/38%/- fable 92%")
        self.assertEqual(u.with_scoped(bar["accounts"][0])["rows"], doc["accounts"][0]["rows"])  # another host's meter loses nothing
        self.assertEqual(u.with_scoped({"rows": [1], "scoped": "junk"})["rows"], [1])

    def test_the_setting_is_read_by_the_command_and_a_peer_reads_past_it(self):
        import contextlib
        import io
        import json
        import types
        import routes
        import ui_status
        rows = u.normalize("claude", answer(fable=92.0))
        a = types.SimpleNamespace(providers="claude", refresh=False, json=True)
        got = {}
        for value in (None, "off", "on", True):
            out = io.StringIO()
            with patch.object(u, "snapshot", lambda keys: {"accounts": [{"provider": "claude", "rows": rows}]}), \
                    patch.object(ui_status, "ui_config", lambda: {"usage_scoped": value}), contextlib.redirect_stdout(out):
                self.assertEqual(u.cmd_usage(a), 0)
            got[value] = out.getvalue()
        self.assertEqual({v: len(json.loads(o)["accounts"][0]["rows"]) for v, o in got.items()}, {None: 1, "off": 1, "on": 2, True: 2})
        with patch.object(routes, "routes", lambda: {"far": {}}), patch.object(routes, "ssh_argv", lambda r: []), \
                patch.object(routes, "remote_cmd", lambda *x: ""), \
                patch.object(u.subprocess, "run", lambda *x, **k: types.SimpleNamespace(returncode=0, stdout=got["off"])):
            self.assertEqual([len(r["rows"]) for _, r in u.read_peers("claude")], [2])

    def test_scoped_limits_are_not_sampled_as_burn(self):
        row = {"observed_at": NOW, "rows": u.normalize("claude", answer(fable=50))}
        u.keep_sample(row)
        self.assertEqual(list(row["samples"][0]["w"]), ["claude/week"])


class Shape(Base):
    def see(self, data, now=NOW, key="claude"):
        return s.observe("claude", key, data, now)

    def test_first_answer_is_the_baseline_and_no_value_is_kept(self):
        self.assertEqual(self.see(dict(answer(), account_email="someone@example.com", id="a1b2c3d4e5f6a7b8")), [])
        raw = Path(s.path()).read_text()
        for value in ("someone@example.com", "a1b2c3d4e5f6a7b8", "38.4", SOON):
            self.assertNotIn(value, raw)
        self.assertIn("limits[weekly_scoped:fable]", raw)

    def test_a_new_limit_is_told_once_as_one_section(self):
        self.see(answer())
        d = answer()
        d["limits"].append(limit("weekly_scoped", 3, 3.0, {"model": {"display_name": "Opus"}}, "opus"))
        self.assertEqual(self.see(d), ["new: limits[weekly_scoped:opus]"])
        self.assertEqual(self.see(d), [])

    def test_a_section_filled_for_the_first_time_is_news_a_first_scalar_is_not(self):
        self.see({"a": None, "b": None, "c": 1})
        self.assertEqual(self.see({"a": {"used": 1}, "b": SOON, "c": 1}), ["changed: a (was null, now object)"])
        self.assertEqual(self.see({"a": {"used": 1}, "b": SOON, "c": "1"}), ["changed: c (was number, now text)"])

    def test_gone_only_after_hours_of_answers_without_it_and_once(self):
        self.see(answer())
        d = answer()
        d["limits"].pop()
        self.assertEqual(self.see(d, NOW + 600), [])
        self.assertEqual(self.see(d, NOW + s.GONE_H * 3600 + 1), ["gone: limits[weekly_scoped:fable]"])
        self.see(answer(), NOW + 30 * 3600)
        self.assertEqual(self.see(d, NOW + 60 * 3600), [])

    def test_a_null_section_an_empty_list_and_an_unread_account_are_not_gone(self):
        full = {"w": {"x": 1}, "l": [{"y": 1}]}
        self.see(full)
        self.see(full, key="claude-2")
        for h in (1, 10, 20):
            self.assertEqual(self.see({"w": None, "l": []}, NOW + h * 3600), [])
        self.assertEqual(self.see(full, NOW + 21 * 3600), [])

    def test_a_reading_leaves_a_record_only_when_it_is_direct(self):
        with patch.object(u, "fetch", lambda k: answer()):
            u.collect(["claude"], fetcher=lambda k: answer(), force=True, now=NOW)
            self.assertFalse(os.path.exists(s.path()))
            u.collect(["claude"], force=True, now=NOW + 1)
        self.assertTrue(os.path.exists(s.path()))

    def test_a_failure_of_the_record_never_costs_the_reading(self):
        with patch.object(u, "fetch", lambda k: answer()), patch.object(s, "observe", side_effect=RuntimeError):
            doc = u.collect(["claude"], force=True, now=NOW)
        self.assertEqual(doc["accounts"]["claude"]["error"], "")

    def test_news_stays_until_it_was_sent(self):
        self.see({"a": 1})
        self.see({"a": 1, "z": {}})
        self.assertEqual(s.tell(lambda t: False), 0)
        self.assertEqual(s.tell(lambda t: 1 / 0), 0)
        got = []
        self.assertEqual(s.tell(lambda t: got.append(t) or True), 1)
        self.assertIn("claude changed. new: z.", got[0])
        self.assertEqual(s.tell(got.append), 0)


def sample(t, pct, reset=NOW + 5 * 86400, key="claude"):
    return {"t": t, "w": {f"{key}/week": [pct, reset]}}


def rec(per, points=10.0, hosts=("a",), to=NOW, **kw):
    return dict({"t": to, "account": "claude", "from": to - 43200, "to": to, "points": points, "err": .1, "reset": NOW + 86400,
                 "cost": round(per * points), "per_point": per, "hosts": list(hosts), "missing": []}, **kw)


class Worth(Base):
    def test_stretch_stays_inside_one_week_and_says_its_rounding(self):
        old = NOW - 86400
        got = q.stretch([sample(old, 90, NOW - 7200), sample(NOW, 2.0), sample(NOW + 60, 2.5), sample(NOW + 3600, 9.3, NOW + 5 * 86400 + 1)], "claude")
        self.assertEqual((got["points"], got["err"], got["from"]), (7.3, .55, NOW))
        self.assertIsNone(q.stretch([sample(NOW, 2.0)], "claude"))
        self.assertEqual(q.stretch([sample(NOW, 1.5), sample(NOW + 60, 2.5), sample(NOW + 99, 4.5)], "claude", NOW + 30)["points"], 2.0)

    def test_a_call_counts_once_at_its_last_record_and_only_in_the_span(self):
        base = Path(self.tmp.name) / "c1"
        (base / "projects/p/x/subagents").mkdir(parents=True)

        def line(i, out, at="2026-06-01T00:00:00Z", **cc):
            return json.dumps({"type": "assistant", "timestamp": at, "message": {"id": i, "model": "m", "usage": {
                "input_tokens": 1, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10, "output_tokens": out, **cc}}}) + "\n"
        (base / "projects/p/x.jsonl").write_text(line("a", 1) + line("a", 7) + line("z", 9, "2026-05-01T00:00:00Z") + "{broken \"usage\" \"assistant\"\n")
        (base / "projects/p/y.jsonl").write_text(line("a", 7))
        (base / "projects/p/x/subagents/s.jsonl").write_text(line("b", 2, cache_creation={"ephemeral_5m_input_tokens": 10}))
        t = u.stamp("2026-06-01T00:00:00Z")
        with patch.object(accounts, "homes", lambda p: [("", str(base))]):
            got = q.tokens(t - 10, t + 10)
        self.assertEqual(got, {"claude": {"m": [2, 2, 200, 10, 10, 9]}})
        self.assertAlmostEqual(q.cost(got["claude"]), 2 + 20 + 20 + 12.5 + 45)

    def test_hosts_that_do_not_answer_are_named_and_asked_once(self):
        asked = []

        def ask(r, a, b):
            asked.append(r["ssh"])
            return {"claude": {"m": [1, 1, 1, 1, 1, 1]}} if r["ssh"] == "far" else None
        import routes
        with patch.object(routes, "routes", lambda: {"far": {"ssh": "far"}, "off": {"ssh": "off"}}), patch.object(q, "_ask", ask), \
                patch.object(q, "tokens", lambda a, b: {"claude": {"m": [1, 0, 0, 0, 0, 1]}}):
            silent = set()
            for _ in range(2):
                total, hosts, missing = q.everywhere(0, 1, silent)
                self.assertEqual((total["claude"]["m"][0], missing), (2, ["off"]))
                self.assertIn("far", hosts)
        self.assertEqual(sorted(asked), ["far", "far", "off"])

    def test_a_change_needs_three_like_measurements_and_more_than_rounding(self):
        old = [rec(10e6), rec(11e6), rec(10e6)]
        self.assertIn("5.0M cost-equivalent tokens now, 10.0M in the 3 measurements before (-50%", q.changed(rec(5e6), old))
        self.assertEqual(q.changed(rec(5e6), old[:2]), "")
        self.assertEqual(q.changed(rec(9e6), old), "")
        self.assertEqual(q.changed(rec(5e6, hosts=("a", "b")), old), "")
        self.assertEqual(q.changed(rec(7e6, points=3.0, err=1.0), old), "")

    def test_check_records_when_due_and_tells_a_change(self):
        with patch.object(accounts, "of", lambda p: [""]):
            for i, per in enumerate((10e6, 10e6, 10e6, 5e6)):
                now = NOW + i * 13 * 3600
                self.assertEqual(len(q.check(now, lambda last, n, per=per: [rec(per, to=n)])), 1)
                self.assertEqual(q.check(now + 7200, lambda last, n: self.fail("not due")), [])
            small = NOW + 100 * 3600
            self.assertEqual(q.check(small, lambda last, n: [rec(5e6, points=1.0, to=n)]), [])
            self.assertEqual(q.check(small + 60, lambda last, n: self.fail("tried a minute ago")), [])
        got = []
        s.tell(lambda t: got.append(t) or True)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].startswith("One point of claude's week is worth 5.0M"), got)
        week = q.weeks(q.records())
        self.assertEqual([(w["n"], w["points"], w["per_point"]) for w in week], [(4, 40.0, 8750000)])


class Told(Base):
    def test_the_seat_is_told_once_across_hosts_and_worth_runs_only_beside_it(self):
        import health
        sent, ran = [], []
        led = types.SimpleNamespace(append=lambda by, event, **kw: sent.append(kw))
        view = types.SimpleNamespace(msgs=[])
        s.add_news("claude", "first", NOW)
        with patch.object(health, "page_seat_list", lambda v: [{"label": "op", "host": "h"}]), \
                patch.object(health, "seat_activity", lambda label: None), patch.object(q, "check", lambda now=None: ran.append(1)):
            self.assertEqual(health.usage_news(led, view), 1)
            self.assertEqual((sent[0]["to"], sent[0]["kind"], sent[0]["text"], ran), ("ext:op", "note", "first", []))
            view.msgs = [{"by": health.SYSTEM_WRITER, "text": "first", "ts": health.iso()}]
            s.add_news("claude", "first", NOW)
            self.assertEqual((health.usage_news(led, view), len(sent)), (1, 1))
            with patch.object(health, "seat_activity", lambda label: 1.0):
                health.usage_news(led, view)
            self.assertEqual(ran, [1])


if __name__ == "__main__":
    unittest.main()
