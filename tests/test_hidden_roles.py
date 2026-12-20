#!/usr/bin/env python3
"""No live role is silently missing from the Herdr app (ui_app.Reconciler, hidden_roles, the overview and `ui status`).

Measured 2026-12-06: a group was parked whole on 12-02, so the app's sync closed its roles tabs, and recorded that as if a
person had. Five roles were unparked over the next two days and none had a card: the maintainer saw questions from roles
that were not in the agents list. Covers: that state healing by itself; a person's close respected at every later sync, and
said; a role unparked after it getting its own card back, not the closed ones; the record the app's status bar reads; and
the overview and status lines. An in-memory app and core stand in for `herdr-app` and `hc`."""

import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "ui")]
os.environ.setdefault("SHOAL_FAKE_SESSIONS", json.dumps({"claude": [], "opencode": {}}))
import park  # noqa: E402
import ui_app  # noqa: E402
import ui_herdr  # noqa: E402
import ui_status  # noqa: E402
from ledger import Ledger  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

SID = "alpha-20260101-000000"
CARD = {"name": "python3", "argv": ["python3", "/x/shoal/cli.py", "view"]}


class App:
    """One space `alpha` on a machine, its tabs, and the core's terminals with their labels."""

    def __init__(self, machine=None):
        self.machine, self.n, self.terms, self.tabs, self.fail_new = machine, 0, {}, [], False
        self.open, self.view, self.did = True, "other", []  # `view`: the space in view (`other` is the person's)
        self.tab("overview", f"{SID}/overview")

    def tab(self, name, *labels):
        self.n += 1
        tb = {"id": f"tb{self.n}", "name": name, "terminals": []}
        self.tabs.append(tb)
        for lab in labels:
            self.term(tb, lab)
        return tb

    def term(self, tb, lab=""):
        self.n += 1
        t = f"t{self.n}"
        self.terms[t] = {"labels": {ui_app.PANE_LABEL: lab} if lab else {}, "foreground": dict(CARD)}
        tb["terminals"].append({"terminal": t, "pane": "p" + t})
        return t

    def ls(self):
        return {"spaces": [{"id": "other", "name": "mine", "machine": None, "tabs": [], "active": self.view == "other"}] +
                ([{"id": "sp", "name": "alpha", "machine": self.machine, "active": self.view == "sp",
                   "tabs": json.loads(json.dumps(self.tabs))}] if self.open else [])}

    def do(self, cmd, a):
        self.did.append(cmd)
        if cmd in ("space.new", "tab.new"):  # the app shows what it makes at once
            self.view = "sp"
        if cmd == "space.select":
            self.view = a["id"]
        if cmd == "space.new":
            self.open, self.tabs = True, []
            tb = self.tab(a["tab"])
            return {"space": "sp", "terminal": self.term(tb)}
        if cmd == "tab.new":
            if self.fail_new:
                raise ui_app.AppError("the machine went away")
            return {"terminal": self.term(self.tab(a["name"]))}
        if cmd == "pane.split":
            tb = next(t for t in self.tabs if any(x["pane"] == a["pane"] for x in t["terminals"]))
            t = self.term(tb)
            return {"terminal": t, "pane": "p" + t}
        if cmd == "tab.close":
            self.tabs = [t for t in self.tabs if t["id"] != a["id"]]
        return {}

    def close_roles(self):
        """What a person does: every roles tab closed in the app."""
        self.tabs = [t for t in self.tabs if not ui_app.ROLE_TAB.match(t["name"])]

    def cards(self):
        return sorted(self.terms[x["terminal"]]["labels"].get(ui_app.PANE_LABEL, "").split("/")[-1]
                      for t in self.tabs if ui_app.ROLE_TAB.match(t["name"]) for x in t["terminals"])

    def core_ls(self, label):
        live = {x["terminal"] for t in self.tabs for x in t["terminals"]}
        return [{"address": t, "agent": os.path.basename(v["foreground"]["name"])} for t, v in self.terms.items()
                if t in live and v["labels"].get(ui_app.PANE_LABEL) == label]


class Fixture(unittest.TestCase):
    machine = "lane-b"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = App(self.machine)
        self.since = {}
        for p in (patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name, "XDG_CONFIG_HOME": self.tmp.name}),
                  patch.object(ui_app, "app_ls", self.app.ls), patch.object(ui_app, "app_do", self.app.do),
                  patch.object(ui_app, "hc_get", lambda t: self.app.terms[t]),
                  patch.object(ui_app, "hc_label", lambda t, labels: self.app.terms[t]["labels"].update(labels))):
            p.start()
            self.addCleanup(p.stop)

    def plan(self, *slugs):
        panes = [{"label": f"{SID}/{s}", "argv": ["card", s], **({"since": self.since[s]} if s in self.since else {})}
                 for s in slugs]
        tabs = [{"name": "overview", "layout": "stack", "panes": [{"label": f"{SID}/overview", "argv": ["dash"]}]}]
        return {"spaces": [{"name": "alpha", "kind": "shoal", "shoal": SID,
                            "tabs": tabs + ([{"name": "roles", "layout": "grid", "panes": panes}] if panes else [])}]}

    def sync(self, *slugs, sync=True):
        return ui_app.Reconciler(self.machine).apply(self.plan(*slugs), focus=False, sync=sync)

    def hidden(self):
        return [h["roles"] for h in (ui_app.load_opened().get("_hidden") or {}).values()]


class Closed(Fixture):
    def test_the_state_this_was_found_in_heals_by_itself(self):
        """An app-open.json from before the record: TABS_V for the space, no roles tab, live roles."""
        for old in (ui_app.TABS_V, "emptied"):
            self.app.close_roles()
            ui_app.save_opened({"_built": {f"{self.machine}/alpha": old}, self.machine: []})
            self.sync("core", "tune")
            self.assertEqual(self.app.cards(), ["core", "tune"], old)
            self.assertEqual(self.hidden(), [])

    def test_a_persons_close_is_respected_and_said(self):
        self.sync("core", "tune")
        self.app.close_roles()
        for _ in range(3):
            out = self.sync("core", "tune")
            self.assertEqual(self.app.cards(), [], "a sync reopened what a person closed")
            self.assertEqual(self.hidden(), [["core", "tune"]])
            self.assertIn(f"2 live roles have no card in the Herdr app (core, tune): shoal ui app-open --machine lane-b "
                          f"--shoal {SID}", out)
        self.sync("core", "tune", sync=False)
        self.assertEqual(self.app.cards(), ["core", "tune"], "an explicit open brings them back")
        self.assertEqual(self.hidden(), [])
        self.sync("core", "tune")
        self.assertEqual(self.app.cards(), ["core", "tune"])

    def test_a_role_back_after_the_close_gets_its_card_and_the_closed_ones_stay_closed(self):
        self.sync("core", "tune")  # docs is parked
        self.app.close_roles()
        self.sync("core", "tune")
        for _ in range(2):  # docs is unparked: its card comes back, and no later sync takes more back
            self.sync("core", "tune", "docs")
            self.assertEqual(self.app.cards(), ["docs"])
            self.assertEqual(self.hidden(), [["core", "tune"]])
        # tune was parked and unparked between two syncs (the app's computer slept): its plan says when it came back
        self.since["tune"] = "2026-12-04T10:00:00Z"
        self.sync("core", "tune", "docs")
        self.assertEqual(self.app.cards(), ["docs", "tune"])
        self.assertEqual(self.hidden(), [["core"]])
        # closing them again holds for those too, until one is unparked again
        self.app.close_roles()
        self.sync("core", "tune", "docs")
        self.assertEqual((self.app.cards(), self.hidden()), ([], [["core", "tune", "docs"]]))
        self.sync("core", "tune", "docs")
        self.assertEqual(self.app.cards(), [])
        # a role parked while its card is closed, seen parked by a sync, comes back with its card
        self.sync("core", "tune")
        self.sync("core", "tune", "docs")
        self.assertEqual(self.app.cards(), ["docs"])

    def test_a_group_parked_whole_comes_back(self):
        self.sync("core", "tune")
        self.sync()
        self.assertEqual((self.app.cards(), self.hidden()), ([], []))
        self.sync()
        self.sync("core")
        self.assertEqual(self.app.cards(), ["core"])

    def test_a_sync_that_dies_between_closing_and_opening_is_no_persons_close(self):
        self.sync("core", "tune")
        self.app.fail_new = True
        with self.assertRaises(ui_app.AppError):
            self.sync("core", "tune", "docs")
        self.assertEqual(self.app.cards(), [])
        self.app.fail_new = False
        self.sync("core", "tune", "docs")
        self.assertEqual(self.app.cards(), ["core", "docs", "tune"])

    def test_a_space_the_app_has_not_read_yet_is_not_closed(self):
        self.sync("core", "tune")
        tabs, self.app.tabs = self.app.tabs, []
        self.sync("core", "tune")
        self.app.tabs = tabs
        self.sync("core", "tune")
        self.assertEqual((self.app.cards(), self.hidden()), (["core", "tune"], []))

    def test_cards_opened_while_a_sync_ran_are_not_closed_again(self):
        self.sync("core", "tune")
        self.app.close_roles()
        self.sync("core", "tune")
        stale = ui_app.load_opened()  # what a sync in flight will write back over the open's record
        self.sync("core", "tune", sync=False)
        ui_app.save_opened(stale)
        self.sync("core", "tune")
        self.assertEqual((self.app.cards(), self.hidden()), (["core", "tune"], []))

    def test_a_closed_space_and_a_card_left_as_a_shell_are_said(self):
        self.sync("core", "tune")
        t = next(k for k, v in self.app.terms.items() if v["labels"].get(ui_app.PANE_LABEL) == f"{SID}/tune")
        self.app.terms[t]["foreground"] = {"name": "bash", "argv": ["-bash"]}
        self.sync("core", "tune")
        self.assertEqual(self.hidden(), [["tune"]], "left with q: the pane is a shell, the role is not on the agents list")
        self.app.open = False
        self.sync("core", "tune")
        self.assertEqual(self.hidden(), [["core", "tune"]], "the whole space closed")
        self.assertFalse(self.app.open, "a sync reopens no space")
        ui_app.Reconciler(self.machine).apply({"spaces": []}, focus=False, sync=True)
        self.assertEqual(self.hidden(), [], "a shoal the plan no longer has (retired, hidden) leaves the record")

    def test_a_new_live_shoal_is_opened_once_and_takes_no_focus(self):
        self.app.open = False
        self.assertIsNone(next(iter(self.hidden()), None))
        self.sync()  # made, no role live yet: nothing to show
        self.assertFalse(self.app.open)
        self.sync("core", "tune")
        self.assertTrue(self.app.open, "a live shoal the app has never shown")
        self.assertEqual((self.app.cards(), self.hidden()), (["core", "tune"], []))
        self.assertEqual(self.app.view, "other", "the space the person is in stays in view")
        self.assertGreaterEqual(self.app.did.count("space.select"), 2, "shown again after the space and after each tab")
        # closed by the person: closed at every later sync, with other roles too; an `app-open` still opens it
        self.app.open = False
        for slugs in (("core", "tune"), ("core", "tune", "new")):
            self.sync(*slugs)
            self.assertFalse(self.app.open)
            self.assertEqual(self.hidden(), [list(slugs)], "and said")
        self.sync("core", sync=False)
        self.assertTrue(self.app.open)

    def test_a_person_who_goes_elsewhere_while_it_opens_is_not_brought_back(self):
        self.app.open = False
        do = self.app.do

        def leave(cmd, a):
            out = do(cmd, a)
            if cmd == "pane.split":
                self.app.view = "third"
            return out
        with patch.object(ui_app, "app_do", leave), \
                patch.object(ui_app, "app_ls", lambda: {"spaces": self.app.ls()["spaces"] + [
                    {"id": "third", "name": "third", "machine": None, "tabs": [], "active": self.app.view == "third"}]}):
            self.sync("core", "tune")
        self.assertEqual((self.app.open, self.app.view), (True, "third"))

    def test_a_shoal_opened_before_there_was_a_record_or_hidden_here_is_not_opened(self):
        self.app.open = False
        for rec in ({"_built": {f"{self.machine}/alpha": ui_app.TABS_V}}, {"_cards": {"local/alpha": {"shown": {}, "closed": {}}}},
                    {"_shoals": [SID]}):
            ui_app.save_opened(rec)
            self.sync("core")
            self.assertFalse(self.app.open, rec)
        ui_app.save_opened({})
        with patch.object(ui_status, "hidden_shoals", lambda: {SID}):
            self.sync("core")
        self.assertFalse(self.app.open, "hidden")
        self.sync("core")
        self.assertTrue(self.app.open, "and shown once it is not")

    def test_a_space_seen_open_is_one_the_app_has_shown(self):
        self.sync("core")  # an `app-open` from before the record made it
        self.assertEqual(ui_app.load_opened()["_shoals"], [SID])

    def test_a_machine_taken_out_of_the_app_hides_nothing_any_more(self):
        self.app.open = False
        ui_app.save_opened({"_shoals": [SID]})  # shown before, and closed
        self.sync("core")
        with patch.object(ui_app, "_machines", side_effect=ui_app.AppError("no core")):
            ui_app.forget_machines()
        with patch.object(ui_app, "_machines", lambda: ["lane-b"]):
            ui_app.forget_machines()
        self.assertEqual(self.hidden(), [["core"]])
        with patch.object(ui_app, "_machines", lambda: []):
            ui_app.forget_machines()
        self.assertEqual(self.hidden(), [])

    def test_a_dry_run_records_nothing(self):
        self.sync("core")
        self.app.close_roles()
        before = ui_app.load_opened()
        ui_app.Reconciler(self.machine, dry_run=True).apply(self.plan("core"), focus=False, sync=True)
        self.assertEqual(ui_app.load_opened(), before)


class Seat(Fixture):
    """A saved standalone seat's space: the quiet sync opens a seat this app has never built a space for, once, and leaves
    one a person closed closed (2026-12-12: a seat saved after the last `app-open` was marked seen by a sync that never
    opened it, so it never showed in the app)."""

    def plan(self, *slugs):
        return {"spaces": [{"name": "alpha", "kind": "standalone", "standalone": "standalone/alpha",
                            "tabs": [{"name": "session", "layout": "stack",
                                      "panes": [{"label": "standalone/alpha", "argv": ["card"]}]}]}]}

    def test_a_new_seat_is_opened_once_then_a_close_is_kept(self):
        self.app.open, self.app.tabs = False, []
        self.sync()
        self.assertTrue(self.app.open, "a seat never shown here gets its space")
        self.assertIn("space.new", self.app.did)
        self.app.open = False  # a person closes it
        out = self.sync()
        self.assertFalse(self.app.open)
        self.assertTrue(any("closed in the app, left closed" in x for x in out), out)

    def test_the_stuck_record_heals(self):
        """The record the old sync left: the seat in `seen`, no space ever built for it."""
        self.app.open, self.app.tabs = False, []
        ui_app.save_opened({self.machine: ["standalone/alpha"]})
        self.sync()
        self.assertTrue(self.app.open)
        self.assertIn(f"{self.machine}/alpha", ui_app.load_opened()["_built"])

    def test_a_seat_on_screen_is_recorded_so_its_close_counts(self):
        """A seat opened before `_built` named seats: on screen now, so recorded, and its later close is kept."""
        ui_app.save_opened({self.machine: ["standalone/alpha"]})
        self.sync()
        self.assertIn(f"{self.machine}/alpha", ui_app.load_opened()["_built"])
        self.app.open = False
        self.sync()
        self.assertFalse(self.app.open)


class Said(Fixture):
    """The overview and the status output, on the shoal's home host (its core) and on the app's computer (its record)."""

    def setUp(self):
        super().setUp()
        root = os.path.join(self.tmp.name, "ledger")
        self.spec = ShoalSpec(sid=SID, dir=root, incarnation=1, ledger={"repo": "example.invalid/x.git", "dir": root},
                              roles=[Role(slug=s, ecosystem="claude", title=s, doc="/x.md", session=f"{s}-session")
                                     for s in ("core", "tune")]
                              + [Role(slug="docs", ecosystem="claude", title="docs", doc="/x.md", parked={"at": "x"})])
        self.path = os.path.join(self.tmp.name, "shoal.json")
        self.spec.save(self.path)
        self.up = True
        for p in (patch.object(ui_app, "core_terminals", self.app.core_ls), patch.object(ui_app, "core_up", lambda: self.up),
                  patch.object(ui_app, "app_running", lambda: False),
                  patch("ui_launch.this_server", lambda: "lane-b")):
            p.start()
            self.addCleanup(p.stop)

    def test_the_home_host_reads_its_own_core(self):
        want = (f"2 live roles have no card in the Herdr app (core, tune): shoal ui app-open --machine lane-b --shoal {SID}")
        self.assertEqual(ui_app.hidden_roles(self.spec)["line"], want, "a parked role is not missing")
        tb = self.app.tab("roles", f"{SID}/core", f"{SID}/tune")
        self.assertIsNone(ui_app.hidden_roles(self.spec))
        self.app.terms[tb["terminals"][1]["terminal"]]["foreground"] = {"name": "bash", "argv": ["-bash"]}
        self.assertEqual(ui_app.hidden_roles(self.spec)["roles"], ["tune"], "a bare shell is no card")
        self.app.tabs = []
        self.assertIsNone(ui_app.hidden_roles(self.spec), "no overview: this host's shoal is in no app that could say it")

    def test_the_apps_computer_reads_its_record(self):
        self.up = False
        self.sync("core", "tune")
        self.assertIsNone(ui_app.hidden_roles(self.spec))
        self.app.close_roles()
        self.sync("core", "tune")
        self.assertEqual(ui_app.hidden_roles(self.spec)["open"], f"shoal ui app-open --machine lane-b --shoal {SID}")
        self.spec.role("core").session = ""
        self.assertEqual(ui_app.hidden_roles(self.spec)["roles"], ["tune"], "parked since the last sync")

    def test_overview_and_status_print_it(self):
        row = {"id": SID, "spec": self.path, "gen": "r1", "roles": [], "needs_you": 0, "stalled": 0, "asks_open": 0,
               "pages_24h": 0, "mode": {"offline": False, "freeze": False}, "tooling": {"current": True}}
        doc = ui_app.note_no_card({"shoals": [dict(row), {"id": "x", "error": "broken"}]})
        self.assertEqual(doc["shoals"][0]["no_card"]["roles"], ["core", "tune"])
        self.assertIn("2 live roles have no card in the Herdr app (core, tune): shoal ui app-open", ui_status.render_text(doc, 200))
        self.assertNotIn("no card", ui_status.render_text({"shoals": [dict(row)]}, 200))
        shown = io.StringIO()
        with patch.object(ui_status, "cached_status", lambda ids: {"shoals": [dict(row)]}), \
                patch("ui_view._getkey", lambda s: "q"), contextlib.redirect_stdout(shown):
            ui_herdr.cmd_dash(types.SimpleNamespace(ids=[SID], interval=1))
        self.assertIn("2 live roles have no card", shown.getvalue())

    def test_the_plan_says_when_a_park_ended(self):
        led = Ledger(SID, root=self.spec.ledger_dir, sync=False)
        led.append("shoal", "system", _commit=False, event="role-unparked", role="tune", unparked_by="user")
        at = led.events()[-1]["ts"]
        self.assertEqual(park.unparked_at(SID, self.spec.ledger_dir), {"tune": at})
        panes = [p for t in ui_app.shoal_space(self.spec, {})["tabs"] if t["name"] == "roles" for p in t["panes"]]
        self.assertEqual([p.get("since") for p in panes], [None, at])

    def test_the_status_bars_reading(self):
        self.sync("core", "tune")
        self.app.close_roles()
        self.sync("core", "tune")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ui_app.cmd_app_sync(types.SimpleNamespace(json=True)), 0)
        self.assertEqual(json.loads(out.getvalue())["hidden"],
                         [{"shoal": SID, "machine": "lane-b", "space": "alpha", "roles": ["core", "tune"]}])


if __name__ == "__main__":
    unittest.main()
