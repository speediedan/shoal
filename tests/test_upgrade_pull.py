#!/usr/bin/env python3
"""`shoal upgrade --pull` fast-forwards the checkout shoal runs from: current, behind, dirty, diverged, no upstream."""

import selftest_env  # noqa: F401
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import upgrade  # noqa: E402

ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
           GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True, check=True).stdout.strip()


with tempfile.TemporaryDirectory(prefix="shoal-pull-") as tmp, patch.dict(os.environ, ENV):
    up, a, b = Path(tmp, "up.git"), Path(tmp, "a"), Path(tmp, "b")
    git(tmp, "init", "-q", "--bare", "-b", "main", str(up))
    git(tmp, "clone", "-q", str(up), str(a))
    (a / "shoal").mkdir()
    (a / "shoal" / "x.py").write_text("x = 1\n")
    git(a, "add", ".")
    git(a, "commit", "-qm", "one")
    git(a, "push", "-q", "origin", "HEAD:main")
    git(tmp, "clone", "-q", str(up), str(b))
    with patch.object(upgrade, "HERE", str(b / "shoal")):
        rc, what, moved = upgrade.pull_here()
        assert rc == 0 and not moved and "already at" in what, what
        (a / "shoal" / "x.py").write_text("x = 2\n")
        git(a, "commit", "-qam", "two")
        git(a, "push", "-q", "origin", "HEAD:main")
        rc, what, moved = upgrade.pull_here(dry_run=True)
        assert rc == 0 and not moved and "1 commit(s) behind" in what, what
        rc, what, moved = upgrade.pull_here()
        assert rc == 0 and moved and "->" in what and (b / "shoal" / "x.py").read_text() == "x = 2\n", what
        (b / "shoal" / "x.py").write_text("x = 3\n")
        rc, what, _ = upgrade.pull_here()
        assert rc == 1 and "uncommitted" in what, what
        git(b, "checkout", "-q", "--", ".")
        git(b, "checkout", "-q", "--detach")
        rc, what, _ = upgrade.pull_here()
        assert rc == 1 and "no upstream" in what, what
    with patch.object(upgrade, "HERE", tmp):
        rc, what, _ = upgrade.pull_here()
        assert rc == 2 and "not a git checkout" in what, what

# both UI feeds are restart candidates (the graph feed was missed: it ran a day-old ui_graph through three upgrades),
# only the active ones restart, and `--pull-only` restarts them on a host whose checkout moved
import types  # noqa: E402

assert upgrade.UI_FEED_UNITS == ("shoal-ui-feed.service", "shoal-graph-feed.service")
assert upgrade.classify(["shoal/ui/ui_graph.py"])[upgrade.UI_KEY] == ["ui_graph.py"]
calls = []


def fake_run(argv, **_kw):
    calls.append(argv)
    active = argv[2] == "is-active" and argv[3] == "shoal-graph-feed.service"
    enabled = argv[2] == "is-enabled" and argv[3] == upgrade.RESOURCES_UNIT  # installed, stopped by a crash
    return types.SimpleNamespace(returncode=0, stdout="active\n" if active else "enabled\n" if enabled else
                                 "inactive\n", stderr="")


# a selftest's upgrade (its unit dir redirected to scratch) never reaches the user manager: the live feeds and the
# resource sampler are not restarted by a test run
with patch.object(upgrade.subprocess, "run", fake_run), patch.dict(os.environ, {"SHOAL_SYSTEMD_USER_DIR": "/scratch"}):
    assert upgrade.ui_feeds_active() == [] and upgrade.resources_installed() is False and calls == [], calls

with patch.object(upgrade.subprocess, "run", fake_run), patch.dict(os.environ, {"SHOAL_SYSTEMD_USER_DIR": ""}):
    assert upgrade.ui_feeds_active() == ["shoal-graph-feed.service"]
    assert upgrade.resources_installed() is True
    calls.clear()
    import contextlib  # noqa: E402
    import io  # noqa: E402
    import skills  # noqa: E402
    out = io.StringIO()
    with patch.object(upgrade, "pull_here", return_value=(0, "pulled", True)), \
            patch.object(skills, "sync", return_value=["h/a", "h/b"]) as synced, contextlib.redirect_stdout(out):
        assert upgrade.cmd_upgrade(types.SimpleNamespace(pull_only=True, dry_run=False)) == 0
    # the host's own skill copies are synced, on the line `--pull` prints from it
    assert synced.called and out.getvalue().splitlines()[0] == "pulled; skills: synced 2 copies", out.getvalue()
    assert ["systemctl", "--user", "restart", "shoal-graph-feed.service"] in calls, calls
    assert not any(c[2] == "restart" and c[3] == "shoal-ui-feed.service" for c in calls), "an inactive feed stays"
    # the resource sampler runs the reservation sweep: it restarts on the pulled code too
    assert ["systemctl", "--user", "restart", upgrade.RESOURCES_UNIT] in calls, calls
    assert f"resources: {upgrade.RESOURCES_UNIT} restarted" in out.getvalue(), out.getvalue()
    calls.clear()
    with patch.object(upgrade, "pull_here", return_value=(0, "already at", False)), \
            patch.object(skills, "sync", return_value=[]):
        upgrade.cmd_upgrade(types.SimpleNamespace(pull_only=True, dry_run=False))
    assert not any(c[2] == "restart" for c in calls), "nothing moved: nothing restarts"

print("upgrade --pull: current, behind, dirty, detached and not a clone ok; UI feeds and the resource sampler restart "
      "and skills sync where pulled")

# the selftests: each one's time, a failure with its last lines, and one that does not finish is ended with what it started
import contextlib  # noqa: E402
import io  # noqa: E402
import time  # noqa: E402

with tempfile.TemporaryDirectory(prefix="shoal-suites-") as tmp:
    Path(tmp, "good.sh").write_text("echo fine\n")
    Path(tmp, "bad.sh").write_text("echo out; echo why >&2; exit 3\n")
    Path(tmp, "slow.sh").write_text(f"echo section 7\nsleep 60 & echo $! > {tmp}/pid\nwait\n")
    said = io.StringIO()
    with patch.object(upgrade, "TESTS_DIR", tmp), contextlib.redirect_stdout(said):
        with patch.object(upgrade, "SELFTESTS", ("good.sh",)):
            assert upgrade.run_selftests() == (True, "selftests passed: good.sh")
        with patch.object(upgrade, "SELFTESTS", ("good.sh", "bad.sh")):
            ok, what = upgrade.run_selftests()
            assert not ok and what.startswith("bad.sh FAILED: out") and what.endswith("why"), what
        with patch.object(upgrade, "SELFTESTS", ("slow.sh", "good.sh")):
            t0 = time.monotonic()
            ok, what = upgrade.run_selftests(limit_s=1.5)
            assert not ok and what.startswith("slow.sh NOT FINISHED") and what.endswith("section 7"), what
            assert time.monotonic() - t0 < 10, "waited for what the suite left running"
    assert said.getvalue().count("good.sh: passed in ") == 2, said.getvalue()
    pid = int(Path(tmp, "pid").read_text())
    for _ in range(50):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except OSError:
            break
        if state == "Z":
            break
        time.sleep(0.1)
    else:
        raise AssertionError("the suite's own process outlived it")
