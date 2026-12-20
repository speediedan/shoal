#!/usr/bin/env python3
"""The first digest and pipeline runs after a boot wait for the network (netwait.py), and no other run does (measured
2026-12-07: both units failed 14 seconds after a boot, "error connecting to api.github.com"). No network is used: the probe
is a stand-in, or a listener on this host."""
from __future__ import annotations

import selftest_env  # noqa: F401
import contextlib
import io
import os
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / "shoal"
sys.path.insert(0, str(PACKAGE))
import digest  # noqa: E402
import netwait  # noqa: E402
import watchers  # noqa: E402

UNIT = {"INVOCATION_ID": "0f"}


class Net:
    """A network that comes up at `at` seconds; time passes only by sleeping."""

    def __init__(self, at):
        self.at, self.t, self.probes = at, 0.0, 0

    def probe(self, host):
        self.probes += 1
        return self.t >= self.at

    def sleep(self, s):
        self.t += s

    def wait(self, up=14.0, env=UNIT):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            waited = netwait.after_boot("svc.invalid", up, self.probe, self.sleep, lambda: self.t, env)
        return waited, err.getvalue()


class AfterBoot(unittest.TestCase):
    def test_it_waits_until_the_network_is_up(self):
        n = Net(20)
        waited, said = n.wait()
        self.assertTrue(20 <= waited <= 20 + netwait.EVERY_S, waited)
        self.assertIn("answers after", said)

    def test_a_network_already_up_is_no_wait(self):
        n = Net(0)
        self.assertEqual((n.wait(), n.probes), ((0.0, ""), 1))

    def test_a_normal_run_does_not_even_ask(self):
        for up, env in ((netwait.BOOT_S, UNIT), (9e5, UNIT), (14.0, {})):  # long up; or run by hand, not by a unit
            n = Net(1e9)
            self.assertEqual((n.wait(up, env), n.probes), ((0.0, ""), 0), (up, env))
        with patch.object(netwait, "uptime_s", lambda: None):
            self.assertEqual(Net(1e9).wait(None)[0], 0.0, "a host that does not say when it booted")

    def test_a_network_that_never_comes_is_not_waited_for_for_ever(self):
        waited, said = Net(1e9).wait()
        self.assertTrue(netwait.WAIT_S <= waited <= netwait.WAIT_S + netwait.EVERY_S)
        self.assertIn("going on", said)

    def test_the_probe(self):
        with socket.create_server(("127.0.0.1", 0)) as srv:
            port = srv.getsockname()[1]
            with patch.dict(os.environ, {"https_proxy": f"http://127.0.0.1:{port}"}):
                self.assertTrue(netwait.reachable("svc.invalid"), "through the proxy the environment names")
        with patch.dict(os.environ, {"https_proxy": f"http://127.0.0.1:{port}"}):
            self.assertFalse(netwait.reachable("svc.invalid", 0.5))
        self.assertEqual(netwait.target("https://dev.example.com/org", {}), ("dev.example.com", 443))
        self.assertEqual(netwait.target("api.github.com", {}), ("api.github.com", 443))

    def test_uptime(self):
        with tempfile.NamedTemporaryFile("w") as fh:
            fh.write("12.50 99.0\n")
            fh.flush()
            self.assertEqual(netwait.uptime_s(fh.name), 12.5)
        self.assertIsNone(netwait.uptime_s("/nonexistent/uptime"))


class Stop(Exception):
    pass


class Callers(unittest.TestCase):
    """Each unit's run waits for the service it reads before it reads anything."""

    def test_the_digest_refresh_and_only_it(self):
        with patch.object(netwait, "after_boot", side_effect=Stop) as wait, patch.object(digest, "_spec_view", side_effect=KeyError):
            with self.assertRaises(Stop):
                digest.cmd_digest(types.SimpleNamespace(refresh=True))
            wait.assert_called_once_with(netwait.GITHUB)
            with self.assertRaises(KeyError):  # a role reading the digest waits for nothing
                digest.cmd_digest(types.SimpleNamespace(refresh=False))

    def test_the_pipeline_watch(self):
        with patch.object(netwait, "after_boot", side_effect=Stop) as wait, patch.object(watchers, "tick"), \
                patch.object(watchers, "health"), patch.object(watchers, "state_dir", lambda sid: tempfile.gettempdir()), \
                patch.dict(watchers._ENV, {"AZURE_DEVOPS_EXT_PAT": "x"}):
            with self.assertRaises(Stop):
                watchers.cmd_pipeline("s", "ledger:s", ".", "https://dev.example.com/org", "p")
            wait.assert_called_once_with("https://dev.example.com/org")

    def test_the_reconcile(self):
        src = (PACKAGE / "telemetry" / "shoal-reconcile.py").read_text()
        self.assertIn("netwait.after_boot(netwait.GITHUB)", src)


if __name__ == "__main__":
    unittest.main()
