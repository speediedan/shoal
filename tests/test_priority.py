"""A priority window (shoal/priority.py): for a while the pool's GPUs and heavy CPU/memory belong to one role's program.
Roles outside it are refused by `job run`, `pool reserve` and the lease helper's gate, unless the owner approved them,
and their other jobs run under a memory cap. The gate refuses only a caller it positively identifies as such a role.

Measured 2026-12-02: a role outside the Looped Lens program took a 4090 through the lease helper while looped-lens's own
request for it waited, and another queued a 16 GB suite beside a 57-75 GB training job.

Every file lands in a scratch dir (host config, data root, ledger clone, XDG config); no other host is called."""

import selftest_env  # noqa: F401
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

SHOALD = Path(__file__).resolve().parents[1] / "shoal"
sys.path.insert(0, str(SHOALD))
import priority  # noqa: E402

SID, OTHER = "lens-t", "fts-t"
ROLES = {SID: [("looped-lens", "aaaa1111-0000"), ("jlens-research", "bbbb2222-0000"), ("it-mvp-builder", "cccc3333-0000")],
         OTHER: [("fts-core", "dddd4444-0000"), ("fts-core-docs", "eeee5555-0000")]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.d = Path(self.tmp.name)
        (d / "data").mkdir()
        led = d / "ledgers"
        for sid, roles in ROLES.items():
            (led / "shoals" / sid).mkdir(parents=True)
            (led / "shoals" / sid / "shoal.json").write_text(json.dumps(
                {"shoal": sid, "roles": [{"slug": s, "session": sess} for s, sess in roles]}))
        (d / "host.toml").write_text(f'data_root = "{d / "data"}"\nledger_dir = "{led}"\npool = true\n')
        self.env = {"SHOAL_CONFIG": str(d / "host.toml"), "SHOAL_DATA_ROOT": str(d / "data"),
                    "XDG_CONFIG_HOME": str(d / "xdg"), "CLAUDE_CODE_SESSION_ID": "", "GPU_LEASE_PROJECT": ""}
        p = mock.patch.dict(os.environ, self.env)
        p.start()
        self.addCleanup(p.stop)

    def window(self, **kw):
        rec = {"state": "on", "owner": f"{SID}/looped-lens", "allow": ["jlens-research"], "until": "2099-01-01T00:00:00Z",
               "note": "phase 1", "cap_gib": 4, "approvals": []}
        rec.update(kw)
        priority.write_marker(rec)
        return rec

    def child(self, **env):
        """A live process with this environment (identify reads /proc)."""
        e = dict(os.environ, **env)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=e)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        time.sleep(0.2)
        return p.pid


class TestRule(Base):
    def test_owner_allowed_and_others(self):
        rec = self.window()
        self.assertEqual(priority.decide(rec, "looped-lens", ["gpu"]), "")
        self.assertEqual(priority.decide(rec, "jlens-research", ["gpu", "cpu-heavy"]), "")
        why = priority.decide(rec, "fts-core", ["gpu"])
        self.assertIn("PRIORITY WINDOW", why)
        self.assertIn("priority approve --to fts-core --what gpu", why)
        self.assertEqual(priority.decide(rec, "", ["gpu"]), "")  # unknown: allowed

    def test_approval_and_its_end(self):
        rec = self.window(approvals=[{"slug": "fts-core", "what": ["gpu"], "until": "2099-01-01T00:00:00Z"},
                                     {"slug": "it-mvp-builder", "what": ["cpu-heavy"], "until": "2000-01-01T00:00:00Z"}])
        self.assertEqual(priority.decide(rec, "fts-core", ["gpu"]), "")
        self.assertIn("cpu-heavy", priority.decide(rec, "fts-core", ["gpu", "cpu-heavy"]))
        self.assertIn("cpu-heavy", priority.decide(rec, "it-mvp-builder", ["cpu-heavy"]))  # expired

    def test_off_or_ended_window_allows_all(self):
        rec = self.window(until="2000-01-01T00:00:00Z")
        self.assertIsNone(priority.read_local())
        self.assertEqual(priority.decide(rec, "fts-core", ["gpu"]), "")
        self.window(state="off")
        self.assertEqual(priority.job_refusal("fts-core", ["gpu"]), "")

    def test_job_wants(self):
        w = priority.job_wants
        self.assertEqual(w("gpu:1", False, ["python", "x.py"]), ["gpu"])
        self.assertEqual(w("cpu", False, ["/x/gpu_lease.sh", "--gpus", "1", "--", "python"]), ["gpu"])
        self.assertEqual(w("cpu", False, ["gpu_lease.sh", "--lease", "cpu-heavy", "--", "make"]), ["cpu-heavy"])
        self.assertEqual(w("cpu", True, ["make"]), ["cpu-heavy"])
        self.assertEqual(w("cpu", False, ["/x/gpu_lease.sh", "--", "pytest"]), ["gpu"])  # bare: the whole server
        self.assertEqual(w("cpu", False, ["/x/gpu_lease.sh", "--lease", "cpu-light", "--", "pytest"]), [])
        self.assertEqual(w("cpu", False, ["pytest", "-k", "x"]), [])

    def test_memory_cap(self):
        self.window(approvals=[{"slug": "it-mvp-builder", "what": ["cpu-heavy"], "until": "2099-01-01T00:00:00Z"}])
        self.assertEqual(priority.capped_max("fts-core", "16G"), "4G")
        self.assertEqual(priority.capped_max("fts-core", ""), "4G")
        self.assertEqual(priority.capped_max("fts-core", "2G"), "")
        self.assertEqual(priority.capped_max("looped-lens", "64G"), "")
        self.assertEqual(priority.capped_max("it-mvp-builder", "64G"), "")  # approved for cpu-heavy

    def test_banner(self):
        self.window()
        self.assertIn("You are its owner", priority.banner("looped-lens"))
        self.assertIn("for that program's work only", priority.banner("jlens-research"))
        b = priority.banner("fts-core")
        self.assertIn("take no GPU", b)
        self.assertIn("MemoryMax 4G", b)


class TestIdentify(Base):
    def test_claude_session(self):
        pid = self.child(CLAUDE_CODE_SESSION_ID="dddd4444-0000-0000-0000-000000000000")
        self.assertEqual(priority.identify(pid)[0], "fts-core")

    def test_research_hold_project(self):
        pid = self.child(GPU_LEASE_PROJECT=f"research:{SID}/looped-lens")
        self.assertEqual(priority.identify(pid)[0], "looped-lens")

    def test_placed_job_project(self):
        pid = self.child(GPU_LEASE_PROJECT=f"shoal-{OTHER}-fts-core-docs-render")
        self.assertEqual(priority.identify(pid)[0], "fts-core-docs")  # the longest slug that fits

    def test_unit_and_scope_names(self):
        roles = priority.known_roles()
        self.assertEqual(priority._from_unit(f"shoal-{OTHER}-fts-core-fts140c-render", roles), "fts-core")
        self.assertEqual(priority._from_unit("shoal-claude-daemon@claude", roles), "")
        self.assertEqual(priority.WATCH_RE.match("shoal-watch-it-mvp-builder-381939.scope").group(1), "it-mvp-builder")

    def test_unknown(self):
        pid = self.child(CLAUDE_CODE_SESSION_ID="ffff9999-0000")
        self.assertEqual(priority.identify(pid), ("", "unknown"))


class TestGate(Base):
    def test_gate_refuses_a_role_outside_and_logs(self):
        self.window()
        pid = self.child(CLAUDE_CODE_SESSION_ID="dddd4444-0000")
        rc, msg = priority.gate(pid, ["gpu"], "1", "x")
        self.assertEqual(rc, priority.DENY_RC)
        self.assertIn("fts-core has no approval", msg)
        log = [json.loads(x) for x in Path(priority.log_path()).read_text().splitlines()]
        self.assertEqual((log[-1]["slug"], log[-1]["decision"]), ("fts-core", "deny"))

    def test_gate_allows_owner_unknown_and_cpu_light(self):
        self.window()
        self.assertEqual(priority.gate(self.child(GPU_LEASE_PROJECT=f"research:{SID}/looped-lens"), ["gpu"])[0], 0)
        self.assertEqual(priority.gate(self.child(CLAUDE_CODE_SESSION_ID="ffff9999-0000"), ["gpu"])[0], 0)
        self.assertEqual(priority.gate(self.child(CLAUDE_CODE_SESSION_ID="dddd4444-0000"), ["cpu-light"])[0], 0)

    def test_gate_with_no_window_allows(self):
        self.assertEqual(priority.gate(self.child(CLAUDE_CODE_SESSION_ID="dddd4444-0000"), ["gpu"]), (0, ""))

    def test_gate_command_fails_open(self):
        self.window()
        with mock.patch.object(priority, "gate", side_effect=RuntimeError("boom")):
            a = mock.Mock(state="gate", pid=1, want="gpu", gpus="1", project="x")
            self.assertEqual(priority.cmd_priority(a), 0)


class TestCommand(Base):
    def run_cli(self, *args) -> tuple[int, str]:
        r = subprocess.run([sys.executable, str(SHOALD / "cli.py"), *args], capture_output=True, text=True,
                           env=dict(os.environ), timeout=60)
        return r.returncode, r.stdout + r.stderr

    def test_on_approve_revoke_off(self):
        rc, out = self.run_cli("priority", "on", "--owner", f"{SID}/looped-lens", "--allow", "jlens-research",
                               "--until", "+2h", "--note", "phase 1", "--no-event")
        self.assertEqual(rc, 0, out)
        gate = Path(priority.gate_file())
        self.assertIn("priority gate", gate.read_text())
        rc, out = self.run_cli("priority", "approve", "--to", "fts-core", "--what", "gpu", "--until", "+1h",
                               "--note", "render", "--no-event")
        self.assertEqual(rc, 0, out)
        rec = priority.read_local()
        self.assertEqual([(x["slug"], x["what"], x["by"]) for x in rec["approvals"]], [("fts-core", ["gpu"], "user")])
        self.assertEqual(priority.decide(rec, "fts-core", ["gpu"]), "")
        rc, out = self.run_cli("priority", "approve", "--to", "fts-core", "--what", "gpus", "--no-event")
        self.assertEqual(rc, 1, out)
        rc, out = self.run_cli("priority", "revoke", "--to", "fts-core", "--no-event")
        self.assertEqual((rc, priority.read_local()["approvals"]), (0, []), out)
        rc, out = self.run_cli("priority", "status")
        self.assertIn("priority window for", out)
        rc, out = self.run_cli("priority", "off", "--no-event")
        self.assertEqual(rc, 0, out)
        self.assertIsNone(priority.read_local())
        self.assertFalse(gate.exists())

    def test_a_shoal_qualified_approval_names_the_bare_slug(self):
        """2026-12-05: `--to <shoal>/<slug>` was recorded as given, and `job run` (which looks roles up by bare slug)
        still refused the role."""
        rc, out = self.run_cli("priority", "on", "--owner", f"{SID}/looped-lens", "--allow", "jlens-research",
                               "--until", "+2h", "--note", "phase 1", "--no-event")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli("priority", "approve", "--to", "other-shoal/fts-core", "--what", "cpu-heavy",
                               "--until", "+1h", "--no-event")
        self.assertEqual(rc, 0, out)
        self.assertIn("recorded as fts-core", out)
        rec = priority.read_local()
        self.assertEqual([x["slug"] for x in rec["approvals"]], ["fts-core"])
        self.assertEqual(priority.decide(rec, "fts-core", ["cpu-heavy"]), "")
        # a record an older copy of this code wrote with the prefix still counts, and revoke by either name clears it
        rec["approvals"][0]["slug"] = "other-shoal/fts-core"
        self.assertIsNotNone(priority.approval(rec, "fts-core", "cpu-heavy"))
        self.assertEqual(priority.role_slug("other-shoal/fts-core"), "fts-core")

    def test_a_role_other_than_the_owner_cannot_approve(self):
        self.window()
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID="dddd4444-0000")
        r = subprocess.run([sys.executable, str(SHOALD / "cli.py"), "priority", "approve", "--to", "fts-core", "--what",
                            "gpu", "--no-event"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("only the window's owner", r.stdout)

    def test_job_run_refuses_and_caps(self):
        self.window()
        rc, out = self.run_cli("job", "run", "--shoal", OTHER, "--slug", "fts-core", "--name", "r", "--dry-run",
                               "--needs", "gpu", "--", "python", "x.py")
        self.assertEqual(rc, 5, out)
        self.assertIn("JOB-REFUSED: PRIORITY WINDOW", out)
        rc, out = self.run_cli("job", "run", "--shoal", OTHER, "--slug", "fts-core", "--name", "r", "--dry-run",
                               "--memory-max", "16G", "--", "pytest", "-q")
        self.assertEqual(rc, 0, out)
        self.assertIn("MemoryMax=4G", out)
        rc, out = self.run_cli("job", "run", "--shoal", SID, "--slug", "looped-lens", "--name", "r", "--dry-run",
                               "--memory-max", "64G", "--needs", "gpu", "--", "python", "train.py")
        self.assertEqual(rc, 0, out)
        # the window leaves the owner's ceiling alone; only the jobs slice caps it (20G slice MemoryMax less 4G)
        self.assertNotIn("priority window", out)
        self.assertIn("MemoryMax=16G", out)
        self.assertIn("MemoryMax 64G -> 16G", out)

    def test_pool_reserve_refuses(self):
        self.window()
        rc, out = self.run_cli("pool", "reserve", "--resources", "gpus:1", "--for", f"{OTHER}/fts-core", "--until",
                               "+1h")
        self.assertEqual(rc, 5, out)
        self.assertIn("RESERVE-FAILED: PRIORITY WINDOW", out)


class TestHosts(Base):
    """An approval may name hosts (2026-12-02: looped-lens approved a role's 4090 run on one host and declined the same
    role's 64G CPU run on the other; an approval without hosts could not say that)."""

    def setUp(self):
        super().setUp()
        self.rec = self.window(approvals=[{"slug": "it-mvp-builder", "what": ["gpu", "cpu-heavy"], "hosts": ["hostA"],
                                           "until": "2099-01-01T00:00:00Z"},
                                          {"slug": "fts-core", "what": ["gpu"], "until": "2099-01-01T00:00:00Z"}])

    def test_named_host_only(self):
        d = priority.decide
        self.assertEqual(d(self.rec, "it-mvp-builder", ["gpu"], host="hostA"), "")
        why = d(self.rec, "it-mvp-builder", ["gpu"], host="hostB")
        self.assertIn("no approval for it on hostB", why)
        self.assertIn("--host <host>", why)
        self.assertEqual(d(self.rec, "it-mvp-builder", ["gpu", "cpu-heavy"], host="*"), "")  # --place auto

    def test_this_host_by_default(self):
        with mock.patch.dict(os.environ, {"SHOAL_SERVER": "hostB"}):
            self.assertIn("on hostB", priority.decide(self.rec, "it-mvp-builder", ["cpu-heavy"]))
        with mock.patch.dict(os.environ, {"SHOAL_SERVER": "hostA"}):
            self.assertEqual(priority.decide(self.rec, "it-mvp-builder", ["cpu-heavy"]), "")

    def test_no_hosts_covers_every_host(self):
        for h in ("hostA", "hostB", "*", None):
            self.assertEqual(priority.decide(self.rec, "fts-core", ["gpu"], host=h), "")

    def test_memory_cap_per_host(self):
        self.assertIsNone(priority.memory_cap(self.rec, "it-mvp-builder", host="hostA"))
        self.assertEqual(priority.memory_cap(self.rec, "it-mvp-builder", host="hostB"), 4 * 1024 ** 3)
        self.assertEqual(priority.capped_max("it-mvp-builder", "64G", host="hostB"), "4G")
        self.assertEqual(priority.capped_max("it-mvp-builder", "64G", host="hostA"), "")

    def test_banner_names_hosts(self):
        self.assertIn("gpu on hostA until", priority.banner("it-mvp-builder"))

    def test_job_run_on_another_host_refused(self):
        r = subprocess.run([sys.executable, str(SHOALD / "cli.py"), "job", "run", "--shoal", SID, "--slug",
                            "it-mvp-builder", "--name", "x", "--place", "hostB", "--needs", "gpu", "--dry-run", "--",
                            "python", "x.py"], capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("on hostB", r.stdout)

    def test_approve_host_flag(self):
        import config
        here = config.server()
        r = subprocess.run([sys.executable, str(SHOALD / "cli.py"), "priority", "approve", "--to", "fts-core", "--what",
                            "gpu", "--host", here, "--no-event", "--local"], capture_output=True, text=True,
                           env=dict(os.environ), timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ap = [x for x in priority.read_local()["approvals"] if x["slug"] == "fts-core"]
        self.assertEqual(ap[0]["hosts"], [here])
        r = subprocess.run([sys.executable, str(SHOALD / "cli.py"), "priority", "approve", "--to", "fts-core", "--what",
                            "gpu", "--host", "nosuchhost", "--no-event", "--local"], capture_output=True, text=True,
                           env=dict(os.environ), timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("not a pool host", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
