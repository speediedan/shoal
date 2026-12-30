#!/usr/bin/env python3
"""Offline mode's level `autonomous`: it opens grants signed for it and nothing else, only under the maintainer's
signature, and changing the level wakes nobody (docs/decisions.md, "Autonomous is a level of offline mode").

Synthetic throughout: a scratch ledger, a throwaway key, no session, no network."""

import selftest_env  # noqa: F401
import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_unlinked_reply import Fixture  # noqa: E402
import cli  # noqa: E402
import grants  # noqa: E402
import offline_return  # noqa: E402
import worker  # noqa: E402


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class Autonomous(Fixture):
    def setUp(self):
        super().setUp()
        self.spec.features.update(grants=True, workwake=True)
        self.spec.save(self.spec_path)
        key = os.path.join(self.root, "key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
        with open(os.path.join(self.root, "signers"), "w") as fh:
            fh.write(f"{grants.NS} {open(key + '.pub').read()}")
        self.msg("asker", "lead", 5)  # the ledger's first record
        self.jobs = []
        for p in (patch.dict(os.environ, SHOAL_GRANT_KEY=key, SHOAL_GRANT_ALLOWED_SIGNERS=fh.name),
                  patch.object(grants, "key_loaded", lambda k: False),
                  patch.object(offline_return, "run", lambda job, *a: self.jobs.append(job)),
                  patch.object(worker, "print_question_holds", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def shoal(self, *args, rc=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got = cli.main([args[0], "--shoal", self.sid, "--spec", self.spec_path, "--no-sync", *args[1:]])
        self.assertEqual(got or 0, rc, out.getvalue())
        return out.getvalue()

    def grant(self, role="lead", scope="merge what is green", *more):
        return self.shoal("grant", "--role", role, "--scope", scope, "--while", "autonomous", *more).split()[1]

    def live(self):
        return [g["id"] for g in grants.live_grants(self.view(), self.spec)]

    def test_a_grant_for_the_mode_holds_only_while_it_is_on(self):
        plain = self.shoal("grant", "--role", "lead", "--scope", "always").split()[1]
        g = self.grant()
        self.assertEqual(self.live(), [plain])
        self.assertIn("resting", self.shoal("grants"))
        self.shoal("offline", "on")
        self.assertEqual(self.live(), [plain], "plain offline gives nothing")
        self.assertIn(f"hold now: {g}", self.shoal("offline", "on", "--autonomous"))
        self.assertEqual(self.live(), [plain, g])
        self.assertIn(f"{g} (role lead) merge what is green while autonomous", self.shoal("next", "--slug", "lead", "--peek"))
        self.assertIn(f"rest: {g}", self.shoal("offline", "off"))
        self.assertEqual(self.live(), [plain])
        self.shoal("offline", "on", "--autonomous")
        self.assertEqual(self.live(), [plain, g], "signed once, it serves the next absence too")

    def test_the_mode_needs_the_signature_and_the_shoal_runs_on_without(self):
        g = self.grant()
        self.led.append("user", "system", _commit=False, mode="user-offline", state="on", level="autonomous")
        self.assertIsNotNone(self.view().autonomous())
        self.assertEqual(self.live(), [], "anybody can write the mode; only its signature opens a grant")
        with patch.dict(os.environ, SHOAL_GRANT_KEY="/nowhere"):
            out = self.shoal("offline", "on", "--autonomous", "--force")
        self.assertIn("set but not signed (the grant key is not on this host)", out)
        self.assertIn(f"rest: {g}", out)
        self.assertEqual(self.live(), [])
        self.assertIn("No role or seat holds", worker.offline_banner(self.view()))
        self.shoal("offline", "on", "--autonomous", "--force")
        self.assertEqual(self.live(), [g])

    def test_a_changed_mode_or_an_unknown_condition_opens_nothing(self):
        self.grant()
        self.shoal("offline", "on", "--autonomous")
        view = self.view()
        self.assertTrue(grants.in_force(view, {"while": "autonomous"}))
        view.modes["user-offline"]["note"] = "another"
        self.assertFalse(grants.in_force(view, {"while": "autonomous"}))
        self.assertFalse(grants.in_force(self.view(), {"while": "moonlight"}))

    def test_revoked_or_expired_stays_so_under_the_mode(self):
        gone, late = self.grant(), self.grant("lead", "x", "--until", "2020-01-01T00:00:00Z")
        self.shoal("revoke", "--id", gone)
        self.shoal("offline", "on", "--autonomous")
        self.assertEqual(self.live(), [])
        view = self.view()
        self.assertEqual({e["id"]: grants.state_of(view, self.spec, e) for e in view.grant_events if e.get("state") == "granted"},
                         {gone: "revoked", late: "expired"})

    def test_the_banner_names_who_decides_and_still_reads_as_offline(self):
        self.shoal("grant", "--role", "ext:ops", "--scope", "act for me", "--kind", "proxy", "--while", "autonomous")
        self.grant("asker", "act for me", "--kind", "proxy")
        self.shoal("offline", "on", "--until", "later", "--note", "flights", "--proxy", "ops")
        plain = worker.offline_banner(self.view())
        self.assertTrue(plain.startswith("USER OFFLINE since ") and "Record each blocking auth/design ask" in plain, plain)
        self.shoal("offline", "on", "--autonomous")
        auto = worker.offline_banner(self.view())
        self.assertTrue(auto.startswith("USER OFFLINE, AUTONOMOUS since "), auto)
        for part in ("until later (flights)", "only `offline off` does", "ext:ops; mail meant"):
            self.assertIn(part, auto)
        self.assertIn("USER OFFLINE, AUTONOMOUS since", self.shoal("offline", "status"))
        ways = re.findall(r"`(msg --to (?!ext:<)[^`]+)`", auto)
        self.assertEqual([w.split()[2] for w in ways], ["asker", "ext:ops"])
        for way in ways:  # a role can run what the banner tells it to, as written
            verb, *rest = way.split()
            self.assertIn(f"->{rest[1]}", self.shoal(verb, "--by", "lead", *rest, "--text", "may I?", "--dry-run"))

    def test_a_change_of_level_wakes_nobody_keeps_the_rest_and_is_mailed(self):
        self.led.append("lead", "state", _commit=False, state="waiting", sub="user-auth", reason="x")
        self.shoal("offline", "on", "--until", "later", "--note", "flights", "--proxy", "ops")
        first = self.view().user_offline()
        self.assertEqual(self.jobs[-1]["shoals"][0]["here"], ["lead"], "leaving wakes who waits on them")
        self.assertIn("already offline since", self.shoal("offline", "on"))
        for args, level in ((("--autonomous",), "autonomous"), ((), None)):
            self.shoal("offline", "on", *args)
            m = self.view().user_offline()
            self.assertEqual((m.get("level"), m["since"], m["until"], m["note"], m["proxy"][0]["label"]),
                             (level, first["ts"], "later", "flights", "ops"))
            self.assertEqual((self.jobs[-1]["shoals"][0]["here"], self.jobs[-1]["shoals"][0]["remote"]), ([], {}))
            mail = [x for x in self.view().msgs if x.get("to") == "*"][-1]
            self.assertEqual((mail["text"], mail.get("wake")), (worker.LEVEL_MAIL[level or "offline"], None))
        self.assertIn("already offline since", self.shoal("offline", "on"))

    def test_a_dry_run_writes_nothing_and_off_takes_no_level(self):
        self.shoal("offline", "on")
        self.grant()
        n = len(self.view().ledger.events())
        out = self.shoal("offline", "on", "--autonomous", "--dry-run")
        self.assertIn("from offline to autonomous", out)
        self.assertIn("hold now", out)
        self.assertEqual(len(self.view().ledger.events()), n)
        self.assertIn("goes with `offline on`", self.shoal("offline", "off", "--autonomous", rc=1))

    def test_a_grant_goes_to_a_role_or_a_seat_only(self):
        self.assertIn("is not a role", self.shoal("grant", "--role", "nobody", "--scope", "x", rc=1))
        self.assertIn("is not a role", self.shoal("grant", "--role", "ext:Not A Seat", "--scope", "x", rc=1))

    def test_the_screens_say_the_level(self):
        import ui_status
        self.assertEqual([ui_status.offline_word(m) for m in ({"offline": True}, {"offline": True, "autonomous": True})],
                         ["OFFLINE", "AUTONOMOUS"])
        import ui_actions
        import types
        a = types.SimpleNamespace(state="on", autonomous=True, until="", note="", no_wake=False, shoal=self.sid)
        with patch.object(ui_actions, "_spec", lambda sid: self.spec, create=True):
            self.assertEqual(ui_actions.build("offline", a)[0][:5], ["offline", "on", "--shoal", self.sid, "--autonomous"])


if __name__ == "__main__":
    unittest.main()
