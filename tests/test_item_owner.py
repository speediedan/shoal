#!/usr/bin/env python3
"""One item has one key, however its repository is written: a bare name stands for the group's own repository of that
name (the spec's `repos`), else for the default owner's. And a handoff its recipient declines is over.

Measured 2026-12-19: a group whose repositories belong to another owner than the host's default wrote one issue as
`<owner>/<repo>#n` and as `<repo>#n`; `claimed` called it free while a peer held it, and two roles held one item. The
handoff one of them then declined stayed open, and kept everyone else off the item.

Synthetic throughout: a scratch ledger, no harness CLI, no network."""

import selftest_env  # noqa: F401
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
SCRATCH = tempfile.TemporaryDirectory()
for k, v in (("SHOAL_CONFIG", "host.toml"), ("SHOAL_DATA_ROOT", "data")):
    os.environ.setdefault(k, os.path.join(SCRATCH.name, v))
import config  # noqa: E402
import ledger_cli  # noqa: E402
import providers  # noqa: E402
from ledger import Ledger, View, item_key  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

SID = "owner-test-20261219-000000"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        had = os.environ.get("SHOAL_DEFAULT_OWNER")
        os.environ["SHOAL_DEFAULT_OWNER"] = "me"
        self.addCleanup(lambda: os.environ.update(SHOAL_DEFAULT_OWNER=had) if had is not None
                        else os.environ.pop("SHOAL_DEFAULT_OWNER", None))
        self.addCleanup(config.use_repos, {})
        self.n = 0

    def spec(self, *repos, sid=SID, fill="self"):
        roles = [Role(slug=s, ecosystem="claude", title=s, doc="/x/r.md", fill=fill, session=f"{s}0000") for s in ("one", "two")]
        return ShoalSpec(sid=sid, dir=self.tmp.name, incarnation=1, roles=roles, repos=list(repos),
                         ledger={"repo": "example.invalid/x.git", "dir": self.tmp.name})

    def ev(self, by, typ, **kw):
        self.n += 1
        return dict(ts=f"2026-12-19T10:{self.n // 60:02d}:{self.n % 60:02d}Z", by=by, type=typ, id=f"e{self.n:09d}", _writer_file=by, **kw)

    def view(self, spec, events):
        led = Ledger(spec.sid, root=self.tmp.name, sync=False)
        led._events = events
        return View(led, spec)


class OneKey(Fixture):
    def test_the_groups_own_repository_is_the_bare_name(self):
        v = self.view(self.spec("org/app"), [self.ev("one", "claim", item="app#1"), self.ev("two", "claim", item="Org/App#1:fix")])
        self.assertEqual(list(v.claims), ["app#1"])
        self.assertEqual(v.winner("org/app#1")["by"], "one")
        self.assertIn("app#1", v.contested)
        self.assertEqual(item_key("org/app#1:fix"), "app#1")

    def test_the_default_owner_keeps_its_meaning_elsewhere(self):
        v = self.view(self.spec("org/app"), [])
        self.assertEqual(v.key("me/tool#2"), "tool#2")       # not a repository of the group: the default owner's
        self.assertEqual(v.key("me/app#1"), "me/app#1")      # a fork of the group's repository is another item
        self.assertEqual(v.key("else/tool#2"), "else/tool#2")
        none = self.view(self.spec(), [])
        self.assertEqual((none.key("me/app#1"), none.key("org/app#1")), ("app#1", "org/app#1"))

    def test_a_name_listed_under_two_owners(self):
        self.assertEqual(self.view(self.spec("org/app", "me/app"), []).key("org/app#1"), "org/app#1")
        self.assertEqual(self.view(self.spec("org/app", "me/app"), []).key("me/app#1"), "app#1")
        both = self.view(self.spec("org/app", "else/app"), [])
        self.assertEqual((both.key("org/app#1"), both.key("else/app#1")), ("org/app#1", "else/app#1"))

    def test_two_groups_in_one_process_keep_their_own(self):
        a = self.view(self.spec("org/app"), [self.ev("one", "claim", item="org/app#1")])
        b = self.view(self.spec("me/app", sid="other-20261219-000000"), [self.ev("two", "claim", item="org/app#1")])
        self.assertEqual((a.winner("app#1") or {}).get("by"), "one")
        self.assertIsNone(b.winner("app#1"))
        self.assertEqual(b.winner("org/app#1")["by"], "two")

    def test_threads_do_not_share_the_group(self):
        self.view(self.spec("org/app"), [])
        seen = []

        def other():
            self.view(self.spec("me/app"), [])
            seen.append(item_key("org/app#1"))
        t = threading.Thread(target=other)
        t.start()
        t.join()
        self.assertEqual(seen, ["org/app#1"])
        self.assertEqual(item_key("org/app#1"), "app#1")

    def test_a_bare_wait_target_is_the_groups_repository(self):
        self.view(self.spec("org/app"), [])
        self.assertEqual(providers.normalize("gh-pr:app#5"), ("gh-pr:org/app#5", ""))
        self.assertEqual(providers.normalize("gh-pr:tool#5"), ("gh-pr:me/tool#5", ""))


class DeclinedHandoff(Fixture):
    def handed(self, fill="self"):
        spec = self.spec("org/app", fill=fill)
        evs = [self.ev("user", "offer", to="one", item="app#1"), self.ev("one", "claim", item="app#1"),
               self.ev("one", "release", item="app#1", kind="handoff", to="two", reason="yours")]
        return spec, evs

    def test_a_declined_handoff_is_over_and_the_item_free(self):
        spec, evs = self.handed()
        self.assertEqual([o["to"] for o in self.view(spec, evs).queue("two")], ["two"])
        evs.append(self.ev("two", "release", item="org/app#1", kind="decline", reason="not mine"))
        v = self.view(spec, evs)
        self.assertEqual((v.queue("two"), v.offered_open()), ([], set()))
        evs.append(self.ev("one", "claim", item="app#1"))
        v = self.view(spec, evs)
        self.assertEqual((v.winner("app#1")["by"], v.violations), ("one", []))

    def test_its_recipient_may_change_its_mind(self):
        spec, evs = self.handed(fill="assigned")
        evs += [self.ev("two", "claim", item="app#1"), self.ev("two", "release", item="app#1", kind="decline")]
        evs.append(self.ev("two", "claim", item="app#1"))
        v = self.view(spec, evs)
        self.assertEqual((v.winner("app#1")["by"], v.violations), ("two", []))

    def test_a_late_withdraw_of_it_is_no_violation(self):
        spec, evs = self.handed()
        evs += [self.ev("two", "release", item="app#1", kind="decline"), self.ev("user", "withdraw", item="app#1", to="two")]
        self.assertEqual(self.view(spec, evs).violations, [])

    def test_the_maintainers_offer_stays_theirs(self):
        spec = self.spec("org/app")
        evs = [self.ev("user", "offer", to="two", item="app#1"), self.ev("two", "release", item="app#1", kind="decline")]
        self.assertEqual(self.view(spec, evs).offered_open(), {"app#1"})

    def test_the_sender_is_told(self):
        spec, evs = self.handed()
        v = self.view(spec, evs)
        (to, text), = v.decline_mail("two", [("org/app#1:fix", "not mine")])
        self.assertEqual(to, "one")
        self.assertIn("two declined the app#1 you handed over", text)
        self.assertIn("not mine", text)
        self.assertEqual(v.decline_mail("one", [("app#1", "x")]), [])

    def test_the_release_verb_mails_it(self):
        spec, evs = self.handed()
        led = Ledger(spec.sid, root=self.tmp.name, sync=False)
        led._events, wrote = evs, []
        led.append = lambda by, typ, **kw: wrote.append((by, typ, kw)) or {"id": "x"}
        led.pull = lambda *a, **k: None
        a = types.SimpleNamespace(sid=spec.sid, slug="two", by="two", item="app#1", kind="decline", reason="busy", retry="", to="", prio=0, dry_run=False)
        keep = ledger_cli._spec, ledger_cli._ledger, ledger_cli._writer
        self.addCleanup(lambda: [setattr(ledger_cli, n, f) for n, f in zip(("_spec", "_ledger", "_writer"), keep)])
        ledger_cli._spec, ledger_cli._ledger, ledger_cli._writer = lambda a: spec, lambda a, s: led, lambda *x: "two"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ledger_cli.cmd_release(a), 0)
        self.assertEqual([(t, k.get("to")) for _, t, k in wrote], [("release", None), ("msg", "one")])


if __name__ == "__main__":
    unittest.main()
