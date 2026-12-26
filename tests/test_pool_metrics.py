"""Cross-host imbalance over compatible demand, with the pool planner's functions faked: no hosts,
probes or network."""

import selftest_env  # noqa: F401
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import jobs  # noqa: E402
import pool  # noqa: E402
import pool_cli  # noqa: E402
import pool_metrics as pm  # noqa: E402


def meta(unit, host, dem, granted=None):
    return {"unit": unit, "lease_granted": granted, "placement": {"host": host, "home": "h1", "demand": dem}}


HOSTS = [{"name": "h1", "vendor": "nvidia"}, {"name": "h2", "vendor": "amd"}]


def compatible(host, dem, home):
    """A fake planner rule: a pin ties a job to its host; a vendor must match the host's GPUs."""
    if dem.get("pin") and dem["pin"] != host["name"]:
        return ["pinned"]
    v = dem.get("vendor") or "any"
    return [] if v == "any" or v == host["vendor"] else ["vendor"]


class Imbalance(unittest.TestCase):
    def setUp(self):
        pm._last.update(t=None, text="")

    def run_with(self, metas, states):
        with mock.patch.object(pool_cli, "placed_metas", lambda sid="": metas), \
                mock.patch.object(pool_cli, "job_states", lambda ms: {m["unit"]: states[m["unit"]] for m in ms}), \
                mock.patch.object(pool_cli, "gather", lambda cache_s=20: {}), \
                mock.patch.object(pool_cli, "capacities", lambda probes, now, max_age_s=0: HOSTS), \
                mock.patch.object(pool, "compatible", compatible), \
                mock.patch("config.server", lambda: "h1"):
            return pm.waiting_compatible(1000.0), pm.render(1000.0, "h1")

    def test_only_compatible_queued_demand_counts(self):
        metas = [meta("any-gpu", "h1", {"gpus": 1, "vendor": "any"}),        # either host: counts for h2
                 meta("cuda", "h1", {"gpus": 1, "vendor": "nvidia"}),        # h2 is AMD: never counts
                 meta("pinned", "h1", {"gpus": 1, "vendor": "any", "pin": "h1"}),
                 meta("cpu", "h1", {"gpus": 0, "cpu_heavy": True}),          # cpu-heavy key
                 meta("plain", "h1", {"gpus": 0}),                           # takes no lease
                 meta("running", "h1", {"gpus": 1, "vendor": "any"}),
                 meta("granted", "h1", {"gpus": 1, "vendor": "any"}, granted="2026-11-02T00:00:00Z")]
        states = {m["unit"]: "queued" for m in metas}
        states["running"] = "running"
        (queued, counts), text = self.run_with(metas, states)
        self.assertEqual(queued, {"h1": 5})
        self.assertEqual(counts, {("h1", "h2", "gpu"): 1, ("h1", "h2", "cpu-heavy"): 1})
        self.assertIn('shoal_pool_waiting_compatible{host="h1",target="h2",key="gpu"} 1', text)
        self.assertIn('shoal_pool_placed_queued{host="h1"} 5', text)

    def test_nothing_queued_is_a_measured_zero_and_no_probe(self):
        with mock.patch.object(pool_cli, "gather", side_effect=AssertionError("no probe when nothing waits")):
            (_q, counts), text = self.run_with([], {})
        self.assertEqual(counts, {})
        self.assertIn('shoal_pool_placed_queued{host="h1"} 0', text)

    def test_recomputes_at_most_once_a_minute(self):
        self.run_with([], {})
        with mock.patch.object(pm, "waiting_compatible", side_effect=AssertionError("cached")):
            self.assertIn("shoal_pool_placed_queued", pm.render(1030.0, "h1"))


class JobStates(unittest.TestCase):
    """The states of all placed jobs from one question to each host (measured 2026-12-26: `pool status` took 70 s)."""

    def ask(self, metas, local="", remote=None):
        calls = []

        def ssh(host, script, timeout=60):
            calls.append(host)
            if remote is None:
                raise subprocess.TimeoutExpired("ssh", timeout)
            self.script = script
            return subprocess.CompletedProcess([], 0, remote, "")

        def systemctl(*argv):
            calls.append("here")
            return subprocess.CompletedProcess([], 0, local, "")
        with mock.patch.object(jobs, "_ssh", ssh), mock.patch.object(jobs, "_systemctl", systemctl), \
                mock.patch.object(jobs, "_read", lambda p: "x" if "u-held" in p else ""):
            with mock.patch.object(pool_cli, "placed_metas", lambda sid="": metas):
                return pool_cli.job_states(metas), [(j["id"], j["state"]) for j in pool_cli.local_jobs(skip="u-skip")], calls

    @staticmethod
    def show(**units):
        return "\n".join(f"Id=u-{u}.service\nActiveState={st}\n" for u, st in units.items())

    def far(self, name, granted=None):
        return dict(meta(f"u-{name}", "h2", {}, granted), host="far")

    def test_one_question_a_host_whatever_the_number_of_records(self):
        metas = [self.far(f"old{i}") for i in range(300)] + [self.far("wait"), self.far("mark"), self.far("ended", "2026-12-20T00:00:00Z")]
        metas += [meta("u-here", "h1", {}), meta("u-held", "h1", {}), meta("u-gone", "h1", {}, "2026-12-20T00:00:00Z")]
        remote = self.show(**{f"old{i}": "inactive" for i in range(300)}, wait="active", mark="active", ended="inactive") + "---\nu-mark\n"
        states, live, calls = self.ask(metas, self.show(here="activating", held="active", gone="inactive"), remote)
        self.assertEqual({k: v for k, v in states.items() if "old" not in k},
                         {"u-wait": "queued", "u-mark": "running", "u-ended": "done", "u-here": "queued", "u-held": "running",
                          "u-gone": "done"})
        self.assertEqual({states[f"u-old{i}"] for i in range(300)}, {"done"})
        self.assertEqual(sorted(live), [("u-held", "running"), ("u-here", "queued"), ("u-mark", "running"), ("u-wait", "queued")],
                         "a job that had its lease and ended is not running any more")
        self.assertEqual(sorted(calls), ["far", "far", "here", "here"], "one call a host, for each of the two readings")
        subprocess.run(["sh", "-n", "-c", self.script], check=True)

    def test_a_host_that_does_not_answer(self):
        states, live, _ = self.ask([self.far("wait"), self.far("held", "2026-12-26T00:00:00Z")])
        self.assertEqual(states, {"u-wait": "unknown", "u-held": "running"})
        self.assertEqual(live, [("u-held", "running")])

    def test_many_units_go_in_several_calls_and_none_in_none(self):
        self.assertEqual(self.ask([])[2], [])
        with mock.patch.object(jobs, "UNITS_PER_CALL", 2):
            self.assertEqual(self.ask([self.far(str(i)) for i in range(5)], remote="---\n")[2], ["far"] * 6)


if __name__ == "__main__":
    unittest.main()
