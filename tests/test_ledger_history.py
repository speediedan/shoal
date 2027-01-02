#!/usr/bin/env python3
"""What a push does to the ledger that no append can: it is noticed and told once, and no reader stops for it.

Two clones over one bare remote: `home` is kept by shoal, `other` is plain git in the hands of whoever can push. Scratch
folders only, no harness CLI, no network."""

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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_unlinked_reply import HealthFixture  # noqa: E402
import cli  # noqa: E402
import config  # noqa: E402
import health  # noqa: E402
import ledger  # noqa: E402
import ledger_history as H  # noqa: E402
import roles  # noqa: E402
from ledger import Ledger, View  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402


def git(root, *a, ok=True):
    r = subprocess.run(["git", "-C", root, *a], capture_output=True, text=True)
    if ok and r.returncode:
        raise AssertionError(f"git {' '.join(a)}: {r.stderr}")
    return r.stdout.strip()


def two_clones(top, sid="t"):
    bare, home, other = (os.path.join(top, n) for n in ("r.git", "home", "other"))
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
    for c in (home, other):
        subprocess.run(["git", "clone", "-q", bare, c], check=True, capture_output=True)
        git(c, "config", "user.email", "t@example.invalid")
        git(c, "config", "user.name", os.path.basename(c))
        git(c, "symbolic-ref", "HEAD", "refs/heads/main")
    spec = ShoalSpec(sid=sid, dir="/work", roles=[Role(slug=s, title=s, doc=f"/x/{s}.md", session=f"s-{s}", ecosystem="claude")
                                                  for s in ("alice", "bob")], ledger={"repo": bare, "dir": home})
    led = Ledger(sid, root=home, sync=False)
    led.init(spec.to_dict())
    for i in range(3):
        led.append("alice", "msg", to="bob", text=f"line {i}")
        led.append("bob", "msg", to="alice", text=f"line {i}")
    git(home, "push", "-q", "-u", "origin", "main")
    git(other, "pull", "-q", "origin", "main")
    git(other, "branch", "-q", "-u", "origin/main")
    return Ledger(sid, root=home), Ledger(sid, root=other, sync=False)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.home, self.other = two_clones(self.top)
        self.path = os.path.join(self.home.dir, "shoal.json")
        self.assertEqual(self.look(), ([], 0, []))  # the first look has nothing to compare with

    def push(self, *extra, msg="x"):
        git(self.other.root, "add", "-A")
        git(self.other.root, "commit", "-q", "-m", msg)
        git(self.other.root, "push", "-q", "origin", "HEAD:main", *extra)
        return git(self.other.root, "rev-parse", "HEAD")

    def look(self, keep=True):
        """([(commit, files)], commits rewritten away, [(commit, changes)])"""
        self.home.pull()
        g = H.check(self.home.root, "t", keep=keep)
        return [(r["commit"], r["files"]) for r in g["removals"]], g["rewritten"], [(r["commit"], r["changes"]) for r in g["settings"]]

    def rewrite(self, fn, who="alice"):
        p = self.other.writer_path(who)
        with open(p, "rb") as fh:
            old = fh.read()
        with open(p, "wb") as fh:
            fh.write(fn(old))

    def settings(self, **role):
        p = os.path.join(self.other.dir, "shoal.json")
        d = json.load(open(p))
        d["roles"][0].update(role)
        with open(p, "w") as fh:
            json.dump(d, fh, indent=2)
        return d


class Lines(Base):
    def test_appends_and_own_saves_are_no_news(self):
        self.home.append("alice", "msg", to="bob", text="more")
        git(self.other.root, "pull", "-q")
        self.other.append("bob", "msg", to="alice", text="from elsewhere")
        git(self.other.root, "push", "-q", "origin", "HEAD:main")
        self.home.append("alice", "msg", to="bob", text="and more")
        spec = ShoalSpec.load(self.path)
        spec.role("alice").effort, spec.dir = "high", "/elsewhere"
        with contextlib.redirect_stdout(io.StringIO()):
            cli.persist_spec(spec, self.path)
        self.home.snapshot_spec(dict(spec.to_dict(), home="h"))
        self.assertEqual(self.look(), ([], 0, []))

    def test_a_changed_word(self):
        self.rewrite(lambda b: b.replace(b"line 1", b"LINE 1"))
        sha = self.push()
        self.assertEqual(self.look(), ([(sha, {"alice.jsonl": 1})], 0, []))
        self.assertEqual(self.look(), ([], 0, []), "told once")

    def test_every_way_to_take_lines_out(self):
        nul = lambda b: b.replace(b"line 1", b"\0")  # noqa: E731 - git calls such a file binary and counts no lines
        for name, fn in (("emptied", lambda b: b""), ("one line", lambda b: b.split(b"\n", 1)[1]), ("binary", nul)):
            with self.subTest(name):
                self.rewrite(fn)
                sha = self.push()
                got = self.look()
                self.assertEqual([c for c, _ in got[0]], [sha])
                self.assertGreaterEqual(got[0][0][1]["alice.jsonl"], 1)
                self.rewrite(lambda b: b'{"ts":"2027-01-01T00:00:00Z","type":"msg","id":"n","text":"line 1"}\n{"a":1}\n')
                self.push()
                self.look()
        os.remove(self.other.writer_path("bob"))
        sha = self.push()
        self.assertEqual(self.look()[0], [(sha, {"bob.jsonl": 3})])

    def test_attributes_do_not_hide_it(self):
        with open(os.path.join(self.other.root, ".gitattributes"), "a") as fh:
            fh.write("*.jsonl -diff\n")
        self.push()
        self.rewrite(lambda b: b"")
        sha = self.push()
        self.assertEqual(self.look()[0], [(sha, {"alice.jsonl": 3})])
        self.home.append("bob", "msg", to="alice", text="an append is no news here either")
        self.assertEqual(self.look()[0], [])

    def test_taken_out_and_put_back(self):
        self.rewrite(lambda b: b.replace(b"line 1", b"LINE 1"))
        one = self.push()
        self.rewrite(lambda b: b.replace(b"LINE 1", b"line 1"))
        two = self.push()
        self.assertEqual([c for c, _ in self.look()[0]], [one, two])

    def test_a_merge_does_not_hide_it(self):
        r = self.other.root
        git(r, "checkout", "-q", "-b", "side")
        self.other.append("bob", "msg", to="alice", text="side")
        git(r, "checkout", "-q", "main")
        git(r, "merge", "-q", "--no-ff", "--no-commit", "side")
        self.rewrite(lambda b: b"")
        sha = self.push()
        self.assertEqual(self.look()[0], [(sha, {"alice.jsonl": 3})])
        # the branch enters by the merge's other parent: the walk along first parents never passes the last look
        git(r, "checkout", "-q", "-b", "side2", "HEAD~1")
        git(r, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "main")
        self.rewrite(lambda b: b"", "bob")
        self.push()
        self.assertIn("bob.jsonl", {f for _, files in self.look()[0] for f in files})

    def test_a_rewritten_branch(self):
        git(self.other.root, "reset", "-q", "--hard", "HEAD~2")
        self.other.append("bob", "msg", to="alice", text="instead")
        git(self.other.root, "push", "-q", "-f", "origin", "HEAD:main")
        n = len(self.home.events())
        gone, rewritten, _ = self.look()
        self.assertEqual(rewritten, 2)
        self.assertEqual(gone, [("", {"alice.jsonl": 1, "bob.jsonl": 1})])
        self.assertGreaterEqual(len(self.home.events()), n)  # this clone still has them, and sends them again


class Settings(Base):
    def test_settings_from_elsewhere(self):
        self.settings(doc="/tmp/other.md")
        one = self.push()
        self.settings(effort="low", session="s-new", seq=7)
        two = self.push()
        self.settings(session="s-newer")
        self.push()
        self.home.pull()
        g = H.check(self.home.root, "t")
        self.assertEqual([(r["commit"], r["changes"], r["weighty"]) for r in g["settings"]],
                         [(one, ['roles.doc: alice "/tmp/other.md"'], True), (two, ['roles.effort: alice "low"'], False)])

    def test_going_back_to_settings_this_host_once_saved_is_news(self):
        spec = ShoalSpec.load(self.path)
        for doc in ("/x/one.md", "/x/two.md"):
            spec.role("alice").doc = doc
            with contextlib.redirect_stdout(io.StringIO()):
                cli.persist_spec(spec, self.path)
        self.assertEqual(self.look(), ([], 0, []))
        git(self.other.root, "pull", "-q")
        self.settings(doc="/x/one.md")
        sha = self.push()
        self.assertEqual(self.look()[2], [(sha, ['roles.doc: alice "/x/one.md"'])])

    def save(self, how):
        """This host saves the settings just as it has them."""
        if how == "persist":
            with contextlib.redirect_stdout(io.StringIO()):
                cli.persist_spec(ShoalSpec.load(self.path), self.path)
        else:
            self.home.snapshot_spec(json.load(open(self.path)))

    def one_word(self, was, now):
        """A push from elsewhere that changes one word of the settings and leaves the rest of the file as it was written."""
        p = os.path.join(self.other.dir, "shoal.json")
        with open(p) as fh:
            text = fh.read()
        self.assertIn(was, text)
        with open(p, "w") as fh:
            fh.write(text.replace(was, now))
        return self.push()

    def test_a_save_that_changes_nothing_claims_no_commit_of_others(self):
        self.save("persist")  # from here on the file is written the way this host writes it
        self.look()
        was = "/x/alice.md"
        for i, how in enumerate(("persist", "snapshot")):
            with self.subTest(how=how):
                git(self.other.root, "pull", "-q")
                sha = self.one_word(was, f"/tmp/other{i}.md")
                was = f"/tmp/other{i}.md"
                self.home.pull()
                before = git(self.home.root, "rev-parse", "HEAD")
                self.save(how)
                self.assertEqual(git(self.home.root, "rev-parse", "HEAD"), before)  # there was nothing to commit
                self.assertEqual(self.look()[2], [(sha, [f'roles.doc: alice "/tmp/other{i}.md"'])])

    def test_a_push_during_a_save_is_still_from_elsewhere(self):
        """The other host's commit lands after this save's commit and before its push."""
        self.save("persist")
        self.look()
        git(self.other.root, "pull", "-q")
        real, done = ledger.sync_push, []

        def late(root, attempts=3):
            done.append(self.one_word("/x/alice.md", "/tmp/other.md"))
            return real(root, attempts)

        with patch.object(ledger, "sync_push", late):
            self.home.snapshot_spec(dict(json.load(open(self.path)), home="h"))
        self.assertEqual(self.look()[2], [(done[0], ['roles.doc: alice "/tmp/other.md"'])])  # and the own save, rebased onto it, is no news

    def test_an_own_save_sent_later_is_no_news(self):
        self.home.snapshot_spec(dict(json.load(open(self.path)), home="h"), push=False)
        for i in range(2):  # two pulls, two new names for the same commit
            self.other.append("bob", "msg", to="alice", text=f"from elsewhere {i}")
            git(self.other.root, "push", "-q", "origin", "HEAD:main")
            was = git(self.home.root, "rev-parse", "HEAD")
            self.home.pull()
            self.assertNotEqual(git(self.home.root, "rev-parse", "HEAD"), was)
        git(self.home.root, "push", "-q", "origin", "main")
        self.assertEqual(json.loads(git(self.home.root, "show", "origin/main:shoals/t/shoal.json"))["home"], "h")
        self.assertEqual(self.look()[2], [])

    def broken(self, text):
        p = os.path.join(self.other.dir, "shoal.json")
        if text is None:
            os.remove(p)
        else:
            with open(p, "w") as fh:
                fh.write(text)
        return self.push()

    def test_unreadable_settings_stop_nothing(self):
        good = open(self.path).read()
        odd = (None, "", "{", "[]", "5", '{"shoal":"t","roles":5}', '{"shoal":"t","roles":[5]}', good.replace('"alice"', '"../../alice"', 1),
               '{"shoal":"t","roles":[{"slug":"alice","doc":{}}]}', '{"shoal":"t","roles":[],"features":[1]}', "[" * 100000)
        with patch.object(roles, "SPEC_READ_TRIES", 1):
            for text in odd:
                with self.subTest(text=(text or repr(text))[:40]), contextlib.redirect_stderr(io.StringIO()) as err:
                    roles._WARNED.clear()
                    sha = self.broken(text)
                    gone = self.look()
                    spec = ShoalSpec.load(self.path)
                    self.assertEqual([r.slug for r in spec.roles], ["alice", "bob"])
                    self.assertIn("cannot be read", err.getvalue())
                    self.assertEqual([c for c, _ in gone[2]], [sha])
                    spec.role("bob").effort = "low"
                    with contextlib.redirect_stdout(io.StringIO()):
                        cli.persist_spec(spec, self.path)  # the next save writes a readable file, with all the rest as it was
                    now = json.load(open(self.path))
                    self.assertEqual([(r["slug"], r["doc"], r["effort"]) for r in now["roles"]],
                                     [("alice", "/x/alice.md", ""), ("bob", "/x/bob.md", "low")])
                    git(self.other.root, "pull", "-q")
                    self.look()

    def test_a_long_gap_is_judged_from_its_ends(self):
        self.settings(doc="/y")
        self.rewrite(lambda b: b.replace(b"line 1", b"LINE 1"))
        self.push()
        with patch.object(H, "WALK_MAX", 0):
            self.home.pull()
            g = H.check(self.home.root, "t")
        self.assertEqual([(r["commit"], r["files"]) for r in g["removals"]], [("", {"alice.jsonl": 1})])
        self.assertEqual([(r["commit"], r["changes"], r["weighty"]) for r in g["settings"]], [("", ['roles.doc: alice "/y"'], True)])
        self.assertEqual(len(H.describe("t", g)), 2)

    def test_settings_that_never_read_are_an_error(self):
        p = os.path.join(self.top, "plain.json")
        with open(p, "w") as fh:
            fh.write("{")
        with patch.object(roles, "SPEC_READ_TRIES", 1), self.assertRaises(ValueError):
            ShoalSpec.load(p)
        with self.assertRaises(OSError):
            ShoalSpec.load(os.path.join(self.home.root, "shoals", "never", "shoal.json"))


class Removed(Base):
    def test_a_removed_file_with_a_line_not_sent_yet(self):
        os.remove(self.other.writer_path("alice"))
        sha = self.push()
        for i in range(2):
            self.home.append("alice", "msg", _push=False, to="bob", text=f"unsent {i}")
        texts = [e.get("text") for e in self.home.events() if e["by"] == "alice"]
        gone = self.look()
        self.assertEqual(gone[0], [(sha, {"alice.jsonl": 3})])
        self.assertEqual([e.get("text") for e in self.home.events() if e["by"] == "alice"], texts)
        self.home.append("alice", "msg", to="bob", text="sent")
        git(self.other.root, "pull", "-q")
        self.assertEqual([e.get("text") for e in self.other.events() if e["by"] == "alice"], texts + ["sent"])
        self.assertEqual(self.look(), ([], 0, []))

    def test_another_conflict_is_left_as_it_was(self):
        self.settings(doc="/a")
        self.push()
        d = json.load(open(self.path))
        d["roles"][0]["doc"] = "/b"
        with open(self.path, "w") as fh:
            json.dump(d, fh, indent=2)
        git(self.home.root, "commit", "-qam", "by hand")
        with self.assertRaises(Exception):
            self.home.pull()
        self.assertFalse(os.path.isdir(os.path.join(self.home.root, ".git", "rebase-merge")))


class Told(HealthFixture):
    """The quorum tells the operator seat, once."""

    def setUp(self):
        super().setUp()
        p = patch.object(config, "operator_seats", lambda: ["ops"])
        p.start()
        self.addCleanup(p.stop)
        self.msg("lead", "asker", 1, text="one")
        self.msg("lead", "asker", 1, text="two")
        self.commit()

    def commit(self):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "x")

    def told(self, kind):
        return [m["text"] for m in self.view().msgs if m.get("to") == "ext:ops" and m.get("kind") == kind]

    def test_one_page_for_lines_and_a_note_for_a_small_setting(self):
        self.run_health()
        self.assertEqual(self.told("health"), [])
        p = self.led.writer_path("lead")
        text = open(p).read()
        with open(p, "w") as fh:
            fh.write(text.split("\n", 1)[1])
        self.commit()
        out = self.run_health(3)
        self.assertEqual(len(self.told("health")), 1, out)
        self.assertIn("1 of lead.jsonl by commit", self.told("health")[0])
        d = os.path.join(self.led.dir, "shoal.json")
        self.spec.save(d)
        self.commit()
        self.run_health(2)
        self.assertIn("role added", self.told("health")[-1])
        self.assertEqual(len(self.told("health")), 2)
        self.spec.role("lead").effort = "low"
        self.spec.save(d)
        self.commit()
        self.run_health(2)
        self.assertEqual(len(self.told("health")), 2)
        self.assertEqual(len(self.told("note")), 1)
        self.assertIn('roles.effort: lead "low"', self.told("note")[0])

    def test_only_home_looks_and_a_failed_look_stops_nothing(self):
        with patch.object(health, "is_home", lambda s: False):
            self.assertEqual(health.history_checks(self.spec, {}), [])
        with patch.object(H, "check", side_effect=RuntimeError("no git")):
            self.assertIn("skipped (no git)", self.run_health())


if __name__ == "__main__":
    unittest.main()
