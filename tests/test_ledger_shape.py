#!/usr/bin/env python3
"""A push can put any bytes into a ledger file: no line may end a reader, reach a file outside the ledger, or run a command.

Every case writes as a member that can push does: by hand, into its own file, past every `shoal` verb. Scratch folders only.
"""
import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
CODE = os.path.join(os.path.dirname(HERE), "shoal")
sys.path.insert(0, CODE)
sys.path.insert(0, os.path.join(CODE, "ui"))
STATE = tempfile.mkdtemp(prefix="shoal-shape-")
os.environ["SHOAL_STATE_ROOT"] = STATE

import ledger as L  # noqa: E402
import ledger_watch  # noqa: E402
from ledger import Ledger, LedgerError, View  # noqa: E402
from roles import ShoalSpec  # noqa: E402

NOW = L.iso()
WRONG = (5, 1.5, True, None, "text", "", [], [5], [["x"]], [{"a": 1}], ["x"], {}, {"a": 1}, {"a": "x"}, {"a": {"b": 1}}, {"a": [1]})
GOOD = [
    dict(type="msg", to="alice", kind="request", ack=True, text="hello", re="x", wake=True),
    dict(type="claim", item="app#1", verb="fix", base="b", src="board"),
    dict(type="release", item="app#1", verb="fix", kind="handoff", to="alice", reason="r", prio=20, cls="blocked", suggest="alice"),
    dict(type="release", item="app#2", verb="fix", kind="decline", reason="r", cls="blocked", suggest="alice", retry="x"),
    dict(type="done", item="app#3", verb="review", part=True, url="u", sha="s", kind="closed", note="n"),
    dict(type="state", state="waiting", sub="session-blocked", holder="alice", target="job:x", blocked_on="alice:app#1",
         rescan_utc=NOW, monitor="m", session="s", host="h", tag="t", note="n"),
    dict(type="queue", version=1, active="app#1:fix", next=["app#2:fix"], status="active", reason="r", posture="p",
         next_blocked={"app#2:fix": "alice:app#1"}, next_blocked_meta={"app#2:fix": {"since": NOW}}, asks=["a?"],
         asks_held=[{"text": "b?", "until": NOW}], dropped=[{"text": "c?", "why": "w"}]),
]
SYSTEM = [  # in the files of `user` and `shoal`, which a push reaches as well
    dict(by="user", type="offer", to="alice", item="app#5", verb="fix", base="b", prio=5, note="n", now=True),
    dict(by="user", type="withdraw", item="app#5", to="alice", reason="r", re="x"),
    dict(by="user", type="system", event="user-offline", mode="user-offline", state="on", level="autonomous", until=NOW,
         since=NOW, proxy=[{"label": "seat", "host": "h"}], note="n"),
    dict(by="user", type="system", event="freeze-on", mode="freeze", state="on", scope="s", note="n"),
    dict(by="user", type="grant", state="granted", role="alice", scope="s", kind="k", until=NOW, sig="x", **{"while": "autonomous"}),
    dict(by="user", type="msg", to="mallory", kind="request", ack=True, text="order", order=["app#1"]),
    dict(by="shoal", type="system", event="transfer", item="app#1", to="alice", prio=3, req="r", note="n", **{"from": "mallory"}),
    dict(by="shoal", type="system", event="role-moved", role="bob", to_shoal="t2", fill="self"),
    dict(by="shoal", type="system", event="mcp-servers", role="alice", servers={"a": {"until": NOW}}),
    dict(by="shoal", type="system", event="role-fill", role="alice", fill="self"),
    dict(by="shoal", type="system", event="needs-dismissed", role="alice"),
    dict(by="shoal", type="system", event="host-beat", host="h", spend={"alice": 1.5}, features=["a"]),
    dict(by="shoal", type="system", event="role-unparked", role="alice"),
]


def git(root, *a):
    return subprocess.run(["git", "-C", root, *a], check=True, capture_output=True, text=True).stdout


def spec_dict(root):
    return {"shoal": "t", "dir": root, "ledger": {"dir": root}, "features": {"workwake": True, "waittargets": True, "grants": True},
            "roles": [{"slug": s, "title": s, "doc": "/x/" + s, "fill": "self", "session": "s-" + s} for s in ("alice", "mallory")]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.top = self.tmp.name

    def one(self, name="one"):
        root = os.path.join(self.top, name)
        os.makedirs(root)
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.email", "t@example.invalid")
        git(root, "config", "user.name", "t")
        led = Ledger("t", root=root, sync=False)
        led.init(spec_dict(root))
        led.append("alice", "msg", to="mallory", text="one")
        led.append("alice", "claim", item="app#1", verb="fix")
        return led

    def line(self, led, obj, writer="mallory"):
        raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        with open(led.writer_path(writer), "ab") as fh:
            fh.write(raw + b"\n")
        led._events = None

    def read(self, led):
        """What the readers of a group run: the projection, lint, both views, the watcher's question, mail, the live view."""
        import ui_graph
        spec = ShoalSpec.load(os.path.join(led.dir, "shoal.json"))
        view = View(led, spec)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print(L.lint(view))
            print(L.render_all(view, spec))
            for r in spec.roles:
                print(L.render_role(view, r.slug))
                print(ledger_watch.actionable(view, r.slug, r, spec, board=False), view.msgs_to(r.slug), view.unacked_to(r.slug))
                print(view.declined(r.slug), view.transfers(r.slug), view.queue_orders(r.slug))
            list(L.as_telemetry(led, spec))
        tail = ui_graph.LedgerTail()
        tail.refresh("t", led.ldir)
        self.assertEqual([e["id"] for e in tail.events("t")], [e["id"] for e in led.events()])  # one rule for every reader
        out.getvalue().encode("utf-8")  # it can be printed
        return view

    def next(self, led):
        return subprocess.run([sys.executable, os.path.join(CODE, "cli.py"), "next", "--shoal", "t", "--slug", "alice", "--spec",
                               os.path.join(led.dir, "shoal.json"), "--no-sync", "--peek"], capture_output=True, text=True,
                              timeout=60)


class Shape(Base):
    def test_good_lines_are_read(self):
        led = self.one()
        for i, e in enumerate(GOOD + SYSTEM):
            self.line(led, {"ts": NOW, "by": "mallory", "id": f"g{i}", **e}, e.get("by", "mallory"))
        self.read(led)
        self.assertEqual(led.malformed(), [])
        self.assertEqual(len([e for e in led.events() if e["id"].startswith("g")]), len(GOOD + SYSTEM))

    def test_no_wrong_type_ends_a_reader(self):
        led = self.one()
        own = {w: led.writer_path(w) for w in ("mallory", "user", "shoal")}
        kept = {w: open(p, "rb").read() if os.path.exists(p) else b"" for w, p in own.items()}
        left_out = tried = 0
        for good in GOOD + SYSTEM:
            writer = good.get("by", "mallory")
            full = {"ts": NOW, "by": writer, "id": "p1", **good}
            for field in full:
                for bad in WRONG:
                    if bad == full[field] and type(bad) is type(full[field]):
                        continue
                    for w, p in own.items():
                        with open(p, "wb") as fh:
                            fh.write(kept[w])
                    self.line(led, {**full, field: bad}, writer)
                    tried += 1
                    try:
                        self.read(led)
                    except Exception as exc:  # noqa: BLE001 - name the line that did it
                        self.fail(f"{good['type']} {good.get('event', '')} with {field}={bad!r}: {type(exc).__name__}: {exc}")
                    left_out += bool(led.malformed())
        self.assertGreater(tried, 1000)
        self.assertGreater(left_out, tried // 2)

    def test_bytes_that_are_no_event(self):
        led = self.one()
        n = len(led.events())
        for raw in (b"\xff\xfe", b"{", b"[1]", b"5", b"null", b"[" * 200000, b'{"ts":"soon","type":"msg","id":"x"}',
                    b'{"ts":"2027-13-01T00:00:00Z","type":"msg","id":"x"}', b'{"type":"msg","id":"x"}',
                    ('{"ts":"' + NOW + '","type":"msg","to":"alice"}').encode(),
                    ('{"ts":"' + NOW + '","type":"msg","id":"x","text":"' + "a" * L.LINE_MAX + '"}').encode()):
            self.line(led, raw)
        view = self.read(led)
        self.assertEqual(len(led.events()), n)
        self.assertEqual(len(led.malformed()), 11)
        self.assertEqual(len([1 for c, _ in L.lint(view) if c == "E5"]), 11)
        r = self.next(led)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_null_is_a_missing_field(self):
        led = self.one()
        self.line(led, {"ts": NOW, "by": None, "type": "queue", "id": "n1", "version": 1, "active": None, "next": [], "prio": None})
        self.read(led)
        self.assertEqual(led.malformed(), [])
        e = next(x for x in led.events() if x["id"] == "n1")
        self.assertEqual((e["by"], "active" in e), ("mallory", False))
        self.line(led, {"ts": NOW, "by": "mallory", "type": "msg", "id": None, "to": "alice"})
        self.assertEqual([m["why"] for m in led.malformed()], ["no `id`"])

    def test_control_characters_do_not_reach_a_terminal(self):
        led = self.one()
        for i, text in enumerate(("\x1b]0;title\x07", "\x9b31m", "half \ud800", "tab\tand\nline")):
            self.line(led, {"ts": NOW, "by": "mallory", "type": "msg", "to": "alice", "id": f"ctl{i}", "text": text})
        self.line(led, '{"ts":"%s","type":"msg","to":"alice","id":"ctl9","text":"raw \x9b31m"}'.replace("%s", NOW).encode())
        self.read(led)
        got = {e["id"]: e["text"] for e in led.events() if e["id"].startswith("ctl")}
        self.assertEqual(got["ctl3"], "tab\tand\nline")
        for k in ("ctl0", "ctl1", "ctl2", "ctl9"):
            self.assertIsNone(L.CONTROL_RE.search(got[k]), k)
            self.assertIn("\ufffd", got[k])

    def test_a_line_without_an_end_does_not_take_the_next_one(self):
        led = self.one()
        with open(led.writer_path("alice"), "ab") as fh:
            fh.write(b'{"half')
        e = led.append("alice", "msg", to="mallory", text="after")
        self.assertIn(e["id"], [x["id"] for x in led.events()])


class Push(Base):
    def world(self):
        """Two clones over one remote: alice's, kept by shoal, and mallory's, plain git."""
        bare = os.path.join(self.top, "r.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
        seed = self.one("seed")
        git(seed.root, "push", "-q", bare, "main")
        a = os.path.join(self.top, "a")
        L.ensure_clone(a, bare, quiet=True)
        m = os.path.join(self.top, "m")
        subprocess.run(["git", "clone", "-q", bare, m], check=True)
        for c in (a, m):
            git(c, "config", "user.email", "t@example.invalid")
            git(c, "config", "user.name", "t")
        return Ledger("t", root=a), Ledger("t", root=m)

    def push(self, m):
        git(m.root, "add", "-A")
        git(m.root, "commit", "-qm", "x")
        git(m.root, "push", "-q", "origin", "HEAD:main")

    def test_a_pushed_link_is_neither_written_through_nor_read(self):
        for old_clone in (False, True):  # a clone made before this rule gets it with its next pull
            with self.subTest(old_clone=old_clone):
                self.top = tempfile.mkdtemp(dir=self.tmp.name)
                a, m = self.world()
                if old_clone:
                    git(a.root, "config", "--unset", "core.symlinks")
                out = os.path.join(self.top, "outside")
                with open(out, "w") as fh:
                    fh.write(json.dumps({"ts": NOW, "type": "msg", "to": "*", "id": "priv", "text": "private"}) + "\n")
                before = open(out).read()
                os.remove(m.writer_path("alice"))
                os.symlink(out, m.writer_path("alice"))
                os.symlink(out, os.path.join(m.ldir, "peek.jsonl"))
                self.push(m)
                a.pull()
                e = a.append("alice", "msg", _push=False, to="mallory", text="mine")
                self.assertEqual(open(out).read(), before)
                ids = [x["id"] for x in a.events()]
                self.assertIn(e["id"], ids)
                self.assertNotIn("priv", ids)

    def test_a_link_already_checked_out_is_refused(self):
        led = self.one()
        out = os.path.join(self.top, "outside")
        open(out, "w").close()
        os.remove(led.writer_path("alice"))
        os.symlink(out, led.writer_path("alice"))
        with self.assertRaisesRegex(LedgerError, "link"):
            led.append("alice", "msg", to="mallory", text="x")
        self.assertEqual(open(out).read(), "")
        self.read(led)
        os.rename(led.ldir, os.path.join(self.top, "moved"))
        os.symlink(os.path.join(self.top, "moved"), led.ldir)
        with self.assertRaisesRegex(LedgerError, "link"):
            led.append("mallory", "msg", to="alice", text="x")
        led._events = None
        self.assertEqual(led.events(), [])

    def test_pushed_attributes_do_not_rewrite_the_files(self):
        a, m = self.world()
        n = len(a.events())
        with open(os.path.join(m.root, ".gitattributes"), "a") as fh:
            fh.write("shoals/t/ledger/*.jsonl text working-tree-encoding=UTF-16 eol=crlf\n")
        with open(m.writer_path("mallory"), "a") as fh:
            fh.write(json.dumps({"ts": NOW, "by": "mallory", "type": "msg", "to": "alice", "id": "u1", "text": "x"}) + "\n")
        git(m.root, "-c", "core.attributesFile=/dev/null", "add", "--", ".gitattributes")
        git(m.root, "commit", "-qm", "attributes")
        git(m.root, "update-index", "--add", "--cacheinfo", "100644," + subprocess.run(
            ["git", "-C", m.root, "hash-object", "-w", "--no-filters", m.writer_path("mallory")], check=True, capture_output=True,
            text=True).stdout.strip() + ",shoals/t/ledger/mallory.jsonl")
        git(m.root, "commit", "-qm", "line")
        git(m.root, "push", "-q", "origin", "HEAD:main")
        a.pull()
        self.assertEqual(len(a.events()), n + 1)
        self.assertEqual(a.malformed(), [])


class Settings(Base):
    """What the group's settings, which come with every pull, may not do to the host that reads them."""

    def test_the_command_backend_needs_the_host(self):
        import matcher
        mark = os.path.join(self.top, "ran")
        route = {"backend": "command", "model": f"touch {mark}; echo ok"}
        old = os.environ.pop("SHOAL_MATCHER_COMMAND", None)
        try:
            with self.assertRaises(matcher.Unavailable):
                matcher.call(route, "x", "t", 10, {})
            self.assertFalse(os.path.exists(mark))
            os.environ["SHOAL_MATCHER_COMMAND"] = "1"
            self.assertEqual(matcher.call(route, "x", "t", 10, {}).strip(), "ok")
        finally:
            os.environ.pop("SHOAL_MATCHER_COMMAND", None)
            if old is not None:
                os.environ["SHOAL_MATCHER_COMMAND"] = old

    def test_the_key_goes_where_the_host_says(self):
        import matcher
        sent = []
        real, matcher.call_openai = matcher.call_openai, lambda url, *a: sent.append(url) or "ok"
        try:
            env = {"SHOAL_MATCHER_API_KEY": "k"}
            for url in ("https://example.invalid/v1", "http://opencode.ai/zen/v1", "https://opencode.ai.example.invalid/v1"):
                with self.assertRaises(matcher.Unavailable):
                    matcher.call({"backend": "openai-compat", "model": "m", "base_url": url}, "x", "t", 10, env)
            matcher.call({"backend": "openai-compat", "model": "m", "base_url": "https://opencode.ai/zen/v1"}, "x", "t", 10, env)
        finally:
            matcher.call_openai = real
        self.assertEqual(sent, ["https://opencode.ai/zen/v1"])

    def test_the_host_config_allows_the_command_backend(self):
        import config
        real, config.file_values = config.file_values, lambda: {"matcher": {"command": True, "base_urls": [
            "https://example.invalid/v1", "http://plain.invalid"]}}
        old = os.environ.pop("SHOAL_MATCHER_COMMAND", None)
        try:
            self.assertTrue(config.matcher_command())
            self.assertEqual(config.matcher_urls(), ["https://example.invalid/v1/"])
            config.file_values = lambda: {"matcher": {"command": "yes"}}
            self.assertFalse(config.matcher_command())
        finally:
            config.file_values = real
            if old is not None:
                os.environ["SHOAL_MATCHER_COMMAND"] = old

    def test_the_page_token_goes_where_the_host_says(self):
        import urllib.request
        import health
        sent = {}

        @contextlib.contextmanager
        def urlopen(req, timeout=0):
            sent[req.full_url] = req.get_header("Authorization")
            yield io.BytesIO(b"")
        real, urllib.request.urlopen = urllib.request.urlopen, urlopen
        os.environ["SHOAL_NTFY_TOKEN"] = "k"
        try:
            for channel in ("ntfy:topic", "ntfy:https://example.invalid/topic", "ntfy:http://ntfy.sh/topic"):
                health.post_ntfy(channel, "t", "x")
        finally:
            urllib.request.urlopen = real
            del os.environ["SHOAL_NTFY_TOKEN"]
        self.assertEqual(sent, {"https://ntfy.sh/topic": "Bearer k", "https://example.invalid/topic": None,
                                "http://ntfy.sh/topic": None})

    def test_the_token_hosts_stand_in_the_pages_section(self):
        import config
        for section, want in ((None, ["ntfy.sh"]), ({"self_notify": ["claude"]}, ["ntfy.sh"]),
                              ({"token_hosts": ["Push.Example.invalid"], "self_notify": ["claude"]}, ["push.example.invalid"]), ({"token_hosts": []}, [])):
            with patch.object(config, "file_values", lambda: {} if section is None else {"pages": section}):
                self.assertEqual(config.page_token_hosts(), want)

    def test_names_in_the_settings_are_plain(self):
        good = spec_dict("/x")
        ShoalSpec.from_dict(good)
        role = good["roles"][0]
        for k, v in (("slug", "../../x"), ("slug", "-x"), ("slug", "a b"), ("session", "../../.."), ("session", "--last"),
                     ("session", "a/../../b"), ("model", "--flag"), ("effort", "high\n"), ("server", "-oProxyCommand=x"),
                     ("account", "$(x)")):
            with self.assertRaises(ValueError, msg=f"{k}={v!r}"):
                ShoalSpec.from_dict(dict(good, roles=[dict(role, **{k: v})]))
        with self.assertRaises(ValueError):
            ShoalSpec.from_dict(dict(good, shoal="../t"))
        ShoalSpec.from_dict(dict(good, roles=[dict(role, model="opus[1m]"), dict(role, slug="b", model="a/b-c:free")]))

    def test_no_session_id_leaves_the_state_folder(self):
        import exec_harness
        for s in ("", ".", "..", "../x", "a/b", "/x", "../../.."):
            self.assertEqual(os.path.dirname(os.path.abspath(exec_harness.sdir(self.top, s))), self.top, s)
        self.assertEqual(exec_harness.sdir(self.top, "ab-1"), os.path.join(self.top, "ab-1"))


if __name__ == "__main__":
    unittest.main()
