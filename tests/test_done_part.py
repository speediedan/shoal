#!/usr/bin/env python3
"""A done of one role's share leaves the item open for the others.

Measured 2026-12-28: twice in a day a role finished its `:review` of an issue another role was to fix. The done closed the
issue for every role: the lead's claim and a handover were refused until the maintainer offered it again.

Synthetic throughout: a scratch ledger, no harness CLI, no network."""

import selftest_env  # noqa: F401
import argparse
import contextlib
import datetime
import io
import unittest

from test_held_asks import Fixture, Role, Ledger, iso
import ledger_cli
from ledger import done_is_part

NOW = datetime.datetime.now(datetime.timezone.utc)


class Rule(unittest.TestCase):
    def test_which_dones_are_a_share(self):
        self.assertTrue(done_is_part("review"))
        self.assertFalse(done_is_part("review", close=True))
        self.assertFalse(done_is_part("fix"))
        self.assertTrue(done_is_part("fix", part=True))
        self.assertFalse(done_is_part(""))


class Share(Fixture):
    def setUp(self):
        super().setUp()
        self.spec.roles.append(Role(slug="lead", ecosystem="claude", title="lead", doc="/x/l.md", fill="self", session="cafe0001-0001"))
        self.spec.roles[0].fill = "self"
        self.spec.save(self.spec_path)

    def put(self, by, typ, **kw):
        self.n = getattr(self, "n", 0) + 1  # a second apart, in the past: events of one second fold in file order
        return Ledger(self.sid, root=self.root, sync=False).append(by, typ, ts=iso(NOW - datetime.timedelta(seconds=600 - self.n)), **kw)

    def cli(self, *args):
        ap = argparse.ArgumentParser()
        ledger_cli.add_parsers(ap.add_subparsers(dest="cmd"))
        a = ap.parse_args([args[0], "--shoal", self.sid, "--spec", self.spec_path, "--no-sync", *args[1:]])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = a.func(a)
        return rc, out.getvalue()

    def test_a_review_in_the_queue_leaves_the_fix_claimable(self):
        self.put("r", "claim", item="app#3", verb="review")
        rc, out = self.queue("--idle", "--done", "app#3:review")
        self.assertEqual(rc, 0, out)
        self.assertIn("your share only", out)
        v = self.view()
        self.assertNotIn("app#3", v.done)
        self.assertIsNone(v.winner("app#3"), "the reviewer's claim ended")
        Ledger(self.sid, root=self.root, sync=False).append("lead", "claim", item="app#3", verb="fix")
        v = self.view()
        self.assertEqual(v.winner("app#3")["by"], "lead")
        self.assertEqual(v.violations, [])

    def test_another_roles_claim_and_offer_survive(self):
        self.put("user", "offer", to="r", item="app#4", verb="review")
        self.put("r", "claim", item="app#4", verb="review")
        self.put("lead", "claim", item="app#5", verb="fix")
        self.put("user", "offer", to="lead", item="app#4", verb="fix")
        rc, out = self.queue("--idle", "--done", "app#4:review", "--done", "app#5:review")
        self.assertEqual(rc, 0, out)
        v = self.view()
        self.assertEqual(v.winner("app#5")["by"], "lead")
        self.assertEqual({o["to"]: o["status"] for o in v.by_item["app#4"]}, {"r": "done", "lead": "open"})

    def test_a_fix_and_an_explicit_close_end_it_for_all(self):
        self.queue("--idle", "--done", "app#6:fix", "--done-close", "app#7:review", "--done-part", "app#8:fix")
        self.assertEqual(set(self.view().done), {"app#6", "app#7"})

    def test_the_role_goes_on_with_the_fix_after_its_review(self):
        self.put("r", "claim", item="app#9", verb="review")
        rc, out = self.queue("--active", "app#9:fix", "--done", "app#9:review")
        self.assertEqual(rc, 0, out)
        v = self.view()
        self.assertEqual((v.winner("app#9")["by"], v.winner("app#9")["verb"], v.violations), ("r", "fix", []))

    def test_the_done_verb(self):
        rc, out = self.cli("done", "--slug", "r", "--item", "app#3:review")
        self.assertEqual(rc, 0, out)
        self.assertIn("stays open for the others", out)
        self.assertNotIn("app#3", self.view().done)
        self.cli("done", "--slug", "r", "--item", "app#3:fix", "--part")
        self.assertNotIn("app#3", self.view().done)
        self.cli("done", "--slug", "r", "--item", "app#3:review", "--close")
        self.assertIn("app#3", self.view().done)

    def test_a_done_that_ends_another_roles_work_is_refused(self):
        self.put("lead", "claim", item="app#5", verb="fix")
        self.put("user", "offer", to="lead", item="app#6", verb="fix")
        for item, why in (("app#5:fix", "lead (holds it)"), ("app#6:fix", "lead (offered it)")):
            for rc, out in (self.queue("--idle", "--done", item), self.cli("done", "--slug", "r", "--item", item)):
                self.assertEqual(rc, 3, out)
                self.assertIn(why, out)
        self.assertEqual(self.view().done, {}, "nothing written")
        rc, out = self.queue("--idle", "--done-part", "app#5:fix", "--done-close", "app#6:fix")
        self.assertEqual(rc, 0, out)
        v = self.view()
        self.assertEqual((v.winner("app#5")["by"], set(v.done)), ("lead", {"app#6"}))
        rc, out = self.cli("done", "--slug", "r", "--item", "app#5:fix", "--close")
        self.assertEqual((rc, "app#5" in self.view().done), (0, True), out)

    def test_who_does_not_stand_in_the_way(self):
        self.put("user", "offer", to="*", item="app#10", verb="fix")  # an offer to all is anyone's to finish
        self.put("r", "claim", item="app#11", verb="fix")
        self.put("user", "offer", to="gone", item="app#12", verb="fix")  # no role of this group (it left)
        self.put("lead", "claim", item="app#13", verb="fix")
        rc, out = self.queue("--idle", "--done", "app#10:fix", "--done", "app#11:fix", "--done", "app#12:fix")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.view().others_on("app#13", "user"), [], "the maintainer ends an item for everyone")
        self.assertEqual(self.view().others_on("app#13", "r"), ["lead (holds it)"])

    def test_an_older_review_done_still_closes(self):
        self.put("r", "done", item="app#2", verb="review")  # written before the rule: no `part`
        self.assertIn("app#2", self.view().done)


if __name__ == "__main__":
    unittest.main()
