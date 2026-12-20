#!/usr/bin/env python3
"""`shoal standby` (shoal/standby.py): the standby operator seat. Whole episodes are played through `decide`, one check
every two minutes: a short outage, a real one, a flapping host, this host offline, a pause of the timer, a host that
still writes, a maintenance window, a seat held by its limit, a wake that never lands, the wake cap, the second and third
takeover of a day. Then `observe` and `tick` on a scratch ledger with a stub ssh and a stub wake: one wake, the ledger
records, the fence, the hand-back message. No model is called, no real host, unit or seat is touched."""

import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = tempfile.TemporaryDirectory()
T = Path(TMP.name)
SID = "sbtest"
SSH, UP = T / "ssh", T / "up"
CONF = T / "host.toml"
CONF.write_text('[standby]\nseat = "spare"\nprimary = "chief@host-a"\nbrief = "docs/spare.md"\n'
                'also_ssh = ["me@host-a-lan"]\n[hosts.host-a]\nssh = "me@host-a"\n')
os.environ.update({"SHOAL_DATA_ROOT": str(T / "data"), "SHOAL_CONFIG": str(CONF), "SHOAL_SERVER": "host-b",
                   "SHOAL_LEDGER_DIR": str(T / "ledger"), "SHOAL_STATE_ROOT": str(T / "state"), "SHOAL_SSH": str(SSH),
                   "SHOAL_ROUTE_CACHE": str(T / "routes"), "SHOAL_SYSTEMD_USER_DIR": str(T / "units"),
                   "XDG_CONFIG_HOME": str(T / "xdg")})
os.environ.pop("SHOAL_SLUG", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import standby as sb  # noqa: E402
import handoff_flow  # noqa: E402
import ledger  # noqa: E402
from ledger import Ledger  # noqa: E402
from roles import Role, ShoalSpec  # noqa: E402

T0 = 1_800_000_000.0
CFG = {**sb.DEFAULTS, "seat": "spare", "label": "chief", "host": "host-a", "primary": "chief@host-a", "brief": "",
       "also_ssh": []}
UPOBS = {"own_net": True, "up": True, "wrote_at": T0 - 60, "maintenance": False, "offline": False, "seat_stuck": "",
         "loud": [], "loud_since": None}


def play(obs_at, minutes, st=None, start=0, wake=True, step=2):
    """Run checks over `minutes`; returns (state, [(minute, action)]). `wake`: whether a seat wake lands."""
    st, log = st or {}, []
    for m in range(start, start + minutes, step):
        now = T0 + m * 60
        st, acts = sb.decide(st, {**UPOBS, **obs_at(m)}, now, CFG)
        for a in acts:
            log.append((m, a["do"]))
            act = st.get("acting")
            if a["do"] in ("takeover", "wake") and act:
                if wake:
                    act.update(awake=True, last_wake=now, wakes=act["wakes"] + 1, told=act["told"] + a["mail"])
                elif a["do"] == "takeover":
                    act["tries"] += 1
    return st, log


def down(a, b, **kw):
    return lambda m: {"up": not a <= m < b, **kw}


class Decide(unittest.TestCase):
    def test_short_outage_is_nothing(self):
        for length in (2, 10, 18):
            self.assertEqual(play(down(10, 10 + length), 90)[1], [], length)

    def test_long_outage_one_takeover_one_handback(self):
        st, log = play(down(10, 70), 120)
        self.assertEqual(log, [(30, "takeover"), (80, "standdown")])
        self.assertNotIn("acting", st)

    def test_a_flapping_host_is_never_taken_over(self):
        self.assertEqual(play(lambda m: {"up": m % 20 >= 18}, 600)[1], [])  # down 18 of every 20 min

    def test_flapping_while_acting_changes_nothing(self):
        # up for 6 min, down for 6: never steady for 10, so one takeover and no more
        _, log = play(lambda m: {"up": m > 40 and (m // 6) % 2 == 0}, 300)
        self.assertEqual(log, [(20, "takeover")])

    def test_own_network_down_counts_for_nothing(self):
        self.assertEqual(play(lambda m: {"up": False, "own_net": False}, 300)[1], [])
        # one lost fetch in the middle starts the count again
        _, log = play(lambda m: {"up": False, "own_net": m != 16}, 60)
        self.assertEqual(log, [(38, "takeover")])

    def test_a_pause_of_the_timer_counts_for_nothing(self):
        st, log = play(lambda m: {"up": False}, 4)
        st, more = play(lambda m: {"up": False}, 18, st=st, start=120)
        self.assertEqual(log + more, [])

    def test_a_host_that_still_writes_is_alive(self):
        beat = lambda m: {"up": False, "wrote_at": T0 + (m // 17 * 17) * 60}  # noqa: E731
        self.assertEqual(play(beat, 600)[1], [])
        # it stops writing at minute 40: 20 min from there, not from the first failed check
        _, log = play(lambda m: {"up": False, "wrote_at": T0 + min(m, 40) * 60}, 120)
        self.assertEqual(log, [(60, "takeover")])

    def test_maintenance_window(self):
        st, log = play(lambda m: {"up": False, "maintenance": m < 60}, 78)
        self.assertEqual(log, [])
        self.assertEqual(play(lambda m: {"up": False}, 20, st=st, start=78)[1], [(80, "takeover")])

    def test_mail_wakes_are_spaced_and_capped(self):
        mail = lambda m: {"up": False, "loud": [f"m{i}" for i in range(m // 2)], "loud_since": T0}  # noqa: E731
        _, log = play(mail, 400)
        wakes = [m for m, a in log if a in ("takeover", "wake")]
        self.assertEqual(len(wakes), CFG["max_wakes"])
        self.assertTrue(all(b - a >= 20 for a, b in zip(wakes, wakes[1:])), wakes)
        self.assertEqual([a for _, a in log if a == "page"], ["page"])

    def test_no_mail_no_wake(self):
        _, log = play(lambda m: {"up": False, "loud": ["a"] if m >= 50 else [], "loud_since": T0}, 300)
        self.assertEqual(log, [(20, "takeover"), (50, "wake")])

    def test_a_seat_that_cannot_be_woken_pages_once(self):
        _, log = play(lambda m: {"up": False}, 200, wake=False)
        self.assertEqual([a for _, a in log], ["takeover"] * 5 + ["page"])

    def test_second_takeover_waits_twice_third_pages(self):
        def obs(m):
            return {"up": not (0 <= m < 30 or 60 <= m < 120 or 200 <= m < 400)}
        _, log = play(obs, 500)
        self.assertEqual(log, [(20, "takeover"), (40, "standdown"), (100, "takeover"), (130, "standdown"), (240, "page")])

    def test_a_stuck_seat_only_while_the_maintainer_is_away(self):
        stuck = {"seat_stuck": "the usage limit", "loud": ["a"], "loud_since": T0}
        self.assertEqual(play(lambda m: stuck, 300)[1], [])
        _, log = play(lambda m: {**stuck, "offline": True, "seat_stuck": "the usage limit" if m < 150 else ""}, 300)
        self.assertEqual(log, [(60, "takeover"), (150, "standdown")])
        self.assertEqual(play(lambda m: {**stuck, "offline": True, "seat_stuck": ""}, 300)[1], [])
        # still stuck when the maintainer returns: it gives back all the same
        _, log = play(lambda m: {**stuck, "offline": m < 100}, 300)
        self.assertEqual(log, [(60, "takeover"), (100, "standdown")])


class Whole(unittest.TestCase):
    def setUp(self):
        UP.unlink(missing_ok=True)
        SSH.write_text(f"#!/bin/sh\n[ -e {UP} ] || exit 255\n"
                       f"case \"$*\" in *'standby seat'*) cat {T}/report;; esac\nexit 0\n")
        SSH.chmod(SSH.stat().st_mode | stat.S_IXUSR)
        for p in (Path(sb.state_path()),):
            p.unlink(missing_ok=True)
        import shutil
        shutil.rmtree(T / "ledger", ignore_errors=True)
        root = str(T / "ledger")
        os.makedirs(root)
        for argv in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", root, *argv], check=True)
        ShoalSpec(sid=SID, dir=root, incarnation=1, home="host-a", ledger={"repo": "", "dir": root},
                  roles=[Role(slug="near", server="host-b", doc="a.md", ecosystem="claude"),
                         Role(slug="far", doc="b.md", ecosystem="claude")]
                  ).save(str(T / "ledger" / "shoals" / SID / "shoal.json"))
        self.led = Ledger(SID, root=root, sync=False)
        self.woken = []
        pats = [mock.patch.object(handoff_flow, "wake_seat", self.wake)]
        for p in pats:
            p.start()
            self.addCleanup(p.stop)
        self.led.init()

    def wake(self, label, text, dry_run=False):
        self.woken.append((label, text))
        return "woken: send"

    def at(self, t, **kw):
        with mock.patch.object(ledger, "iso", lambda dt=None: sb.iso(t)):
            return self.led.append(**kw)

    def run_ticks(self, a, b, up=False):
        UP.touch() if up else UP.unlink(missing_ok=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for m in range(a, b, 2):
                with mock.patch.object(ledger, "iso", lambda dt=None, m=m: sb.iso(T0 + m * 60)):
                    self.assertEqual(sb.tick(now=T0 + m * 60), 0)
        return out.getvalue()

    def check(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return sb.cmd_check(None)

    def test_episode(self):
        self.at(T0 - 600, by="shoal", typ="system", kind="host-beat", host="host-a")
        self.at(T0 + 60, by="near", typ="msg", to="ext:chief", text="may I take both cards?", kind="request")
        self.at(T0 + 61, by="near", typ="msg", to="ext:chief", text="fine, thanks", kind="ack")
        self.at(T0 + 62, by="shoal", typ="msg", to="ext:chief", text="GPU-WATCH: one card idle", kind="info")
        self.assertEqual(self.check(), 1)
        self.run_ticks(0, 18)
        self.assertEqual(self.woken, [])
        self.run_ticks(18, 60)
        self.assertEqual(len(self.woken), 1)
        label, text = self.woken[0]
        self.assertEqual(label, "spare")
        self.assertIn("may I take both cards?", text)
        self.assertIn("(1):", text)  # neither the ack nor the routine report
        self.assertEqual(self.check(), 0)
        UP.touch()
        self.assertEqual(self.check(), 1, "the fence closes at the first answer, before the hand-back")
        out = self.run_ticks(60, 76, up=True)
        self.assertIn("gave back", out)
        modes = [(e["state"], e["stands_for"]) for e in self.led.events(reload=True) if e.get("mode") == sb.MODE]
        self.assertEqual(modes, [("on", "chief@host-a"), ("off", "chief@host-a")])
        back = [e for e in self.led.events() if "HAND-BACK" in str(e.get("text"))]
        self.assertEqual([e["to"] for e in back], ["ext:chief"])
        self.assertEqual(len(self.woken), 1)

    def test_a_write_of_a_role_there_holds_it(self):
        for m in range(0, 60, 10):  # `far` lives on the home host: it still writes
            self.at(T0 + m * 60, by="far", typ="msg", to="near", text="x")
        self.run_ticks(0, 64)
        self.assertEqual(self.woken, [])

    def test_the_second_path_counts(self):
        SSH.write_text("#!/bin/sh\ncase \"$*\" in *host-a-lan*) exit 0;; esac\nexit 255\n")
        self.run_ticks(0, 60)
        self.assertEqual(self.woken, [])

    def test_limit_while_away(self):
        (T / "report").write_text(json.dumps({"activity": T0 - 9000, "stuck": "the Claude usage limit"}) + "\n")
        self.at(T0 - 60, by="user", typ="system", mode="user-offline", state="on")
        self.at(T0, by="near", typ="msg", to="ext:chief", text="blocked on you", kind="request")
        self.run_ticks(2, 58, up=True)
        self.assertEqual(self.woken, [])
        self.run_ticks(58, 90, up=True)
        self.assertEqual(len(self.woken), 1)
        self.assertEqual(self.check(), 0)
        (T / "report").write_text(json.dumps({"activity": T0 + 5400, "stuck": ""}) + "\n")
        self.assertEqual(self.check(), 1, "the fence closes when the seat can act again, before the hand-back")
        self.assertIn("gave back", self.run_ticks(90, 94, up=True))

    def test_dry_run_changes_nothing(self):
        self.run_ticks(0, 18)
        before = Path(sb.state_path()).read_text()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            sb.tick(dry=True, now=T0 + 22 * 60)
        self.assertIn("would takeover", out.getvalue())
        self.assertEqual((Path(sb.state_path()).read_text(), self.woken), (before, []))

    def test_beat_and_late(self):
        self.run_ticks(0, 4, up=True)
        self.assertEqual(sb.beat(), {"standby": sb.iso(T0 + 120), "stands_for": "chief@host-a"})
        ev = {"ts": sb.iso(T0 + 600), **sb.beat()}
        with mock.patch.object(sb.config, "server", lambda: "host-a"):
            self.assertEqual(sb.late({"host-b": ev}, T0), [])
            self.assertEqual([h for h, _ in sb.late({"host-b": {**ev, "ts": sb.iso(T0 + 9000)}}, T0)], ["host-b"])

    def test_settings(self):
        self.assertEqual((sb.settings()["after_min"], sb.settings()["max_wakes"]), (20.0, 8))
        with mock.patch.object(sb.config, "file_values", lambda: {"standby": {"seat": "x", "primary": "chief@host-b"}}):
            self.assertRaises(ValueError, sb.settings)
            self.assertEqual(sb.beat(), {})
        with mock.patch.object(sb.config, "file_values", lambda: {}):
            self.assertEqual((sb.settings(), sb.beat()), ({}, {}))


class Spawn(unittest.TestCase):
    def test_a_turn_outlives_the_timer_unit_that_wakes_it(self):
        """The tick is a oneshot unit that ends right after the wake: a turn not yet in its own scope died with it (6 of 8
        in a probe unit, 2026-12-17). So Codex and Muse start turns through `spawn_detached`, which waits for that."""
        import backends
        import codex_harness
        import muse
        for mod in (codex_harness, muse):
            calls = []
            with mock.patch.object(backends, "spawn_detached", lambda argv, **kw: calls.append(kw)), \
                    mock.patch.object(mod, "attached_client", lambda *a, **k: None, create=True), \
                    mock.patch.object(mod, "sdir", lambda key, create=False: str(T)):
                mod.start_run("", str(T), "hello")
            self.assertEqual(len(calls), 1, mod.__name__)
            self.assertEqual(len(calls[0]["pass_fds"]), 1, "the turn inherits its lock")


if __name__ == "__main__":
    unittest.main(verbosity=1)
