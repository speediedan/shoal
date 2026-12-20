#!/usr/bin/env python3
"""Checkpoint advice is read-only and bounded, with a real repo and queue integration in selftest_h4. A scan past its
budget returns `partial` with candidates withheld, never a timeout."""
from __future__ import annotations

import selftest_env  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import checkpoint
import refs


with tempfile.TemporaryDirectory(prefix="shoal-checkpoint-") as tmp:
    root = Path(tmp)
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def git(*args):
        return subprocess.run(["git", "-C", tmp, *args], env=env, capture_output=True, text=True, check=True).stdout

    git("init", "-q")
    git("config", "user.name", "tester")
    git("config", "user.email", "tester@example.invalid")
    lane = root / "lane"
    lane.mkdir()
    doc = lane / "plan_state.md"
    doc.write_text("# Lane\nLast updated: 2020-01-01T00:00Z\nCurrent summary.\n\n"
                   "## Mission\nWork.\n## Current state\n[missing](missing.md)\n"
                   "## Next steps\nContinue.\n## grants-needed\nNone.\n")
    (lane / "notes_log.md").write_text("Old [result](result.md).\n[kept](kept.md)\n")
    (lane / "result.md").write_text("Concluded.\n")
    (lane / "kept.md").write_text("---\nkeep: comparison baseline\n---\nResult.\n")
    (root / ".shoal").mkdir()
    config = root / ".shoal/lifecycle.toml"
    config.write_text('[checkpoint]\narchive = "propose"\n[tiers]\nheader_max_lines = 2\n')
    git("add", "--", "lane", ".shoal/lifecycle.toml")
    git("commit", "-qm", "fixture")
    (lane / "scratch.py").write_text("pass\n")
    before = git("status", "--porcelain"), git("rev-parse", "HEAD")
    known = {"notes": [], "hosts": ["host-a"], "specs_live": 1, "roots": {str(doc): []}}
    # Real graph extraction and configuration, synthetic roots only: no live host state or network.
    known["roots"][str(doc)] = [{"kind": "standalone", "label": "lane", "host": "host-a"}]
    with mock.patch.object(refs, "roots", return_value=known):
        r = checkpoint.probe(str(doc))
    assert not r["ok"] and r["advisory"] and r["effective_mode"] == "propose", r
    assert r["counts"]["candidates"] == 1 and r["samples"]["candidates"] == ["lane/result.md"], r
    assert r["counts"]["dangling"] and r["counts"]["untracked"] == 1, r
    assert any("cap" in n for n in r["notes"]), r
    assert before == (git("status", "--porcelain"), git("rev-parse", "HEAD"))
    config.write_text('[checkpoint]\narchive = "auto"\n')
    with mock.patch.object(refs, "roots", return_value=known):
        r = checkpoint.probe(str(doc))
    assert r["effective_mode"] == "auto", r  # a plain string is the mode for every role
    # per role (the context_restart shape): another role's auto leaves this one proposing
    config.write_text('[checkpoint]\narchive = { "*" = "propose", "other" = "auto" }\n')
    with mock.patch.object(refs, "roots", return_value=known):
        r = checkpoint.probe(str(doc))
    assert r["effective_mode"] == "propose" and "commands" not in r, r
    # this role auto: its archive command, with --strict, and fresh history-only files held back
    config.write_text('[checkpoint]\narchive = { "*" = "propose", "lane" = "auto" }\ncross_owner = "rewrite"\n')
    with mock.patch.object(refs, "roots", return_value=known):
        r = checkpoint.probe(str(doc))
    assert r["effective_mode"] == "auto" and r["roles"] == ["lane"], r
    assert r["counts"]["candidates"] == 0 and "commands" not in r, r  # result.md is history-only and younger than 7 days
    config.write_text('[checkpoint]\narchive = { "*" = "propose", "lane" = "auto" }\ncross_owner = "rewrite"\nmin_age_days = 0\n')
    with mock.patch.object(refs, "roots", return_value=known):
        r = checkpoint.probe(str(doc))
    assert r["commands"] == [f"shoal archive {os.path.realpath(tmp)}/lane/result.md --cross-owner rewrite --strict "
                             "--reason 'checkpoint auto'"], r  # absolute: it works from any working directory
    with contextlib.redirect_stdout(io.StringIO()) as stream:
        checkpoint.report(r)
    assert "auto (lane): shoal archive /" in stream.getvalue(), stream.getvalue()
    assert before[1] == git("rev-parse", "HEAD"), "auto advice moves nothing itself"
    # a shared directory is never one role's auto scope: another role's start doc beside this one keeps it proposing
    shared = dict(known, roots=dict(known["roots"], **{str(lane / "other_start.md"): [
        {"kind": "role", "slug": "other", "shoal": "g9"}]}))
    with mock.patch.object(refs, "roots", return_value=shared):
        r = checkpoint.probe(str(doc))
    assert r["effective_mode"] == "propose" and "commands" not in r, r
    why = [x for x in r["notes"][:2] if x.startswith("auto not applied")]  # first after the deep-pass command, if any
    assert why and "role other of g9" in why[0], r["notes"]
    # a start doc named through a symlink is scoped where its target lives, whatever the link's directory holds
    hub = root / "hub"
    hub.mkdir()
    (hub / "lane_link.md").symlink_to(doc)
    linked = dict(known, roots={str(hub / "lane_link.md"): [{"kind": "standalone", "label": "lane", "host": "host-a"}],
                                str(hub / "x_start.md"): [{"kind": "role", "slug": "x", "shoal": "g9"}]})
    with mock.patch.object(refs, "roots", return_value=linked):
        r = checkpoint.probe(str(hub / "lane_link.md"))
    assert r["effective_mode"] == "auto" and r["roles"] == ["lane"], r
    assert r["commands"] and r["commands"][0].split()[2].endswith("/lane/result.md"), r["commands"]
    assert checkpoint.shared_with(linked["roots"], str(hub), {"lane"}) == ["role x of g9"], "the hub itself is shared"
    # a scan past its budget stops reading and says partial: candidates withheld (never guessed), no auto command, and
    # the rest of the check (dangling, untracked, doc notes) still reported, well inside the child's bound
    with mock.patch.object(refs, "roots", return_value=linked):
        r = checkpoint.probe(str(hub / "lane_link.md"), budget_s=0)
    assert r["partial"].startswith("partial: 0 of ") and r["partial"].endswith(" files read for references"), r
    assert "candidates" not in r["counts"] and "candidates" not in r["samples"] and "commands" not in r, r
    assert "untracked" in r["counts"] and not r["ok"], r
    assert any(n.startswith(r["partial"] + " within the 0 s scan budget; archive candidates withheld") for n in r["notes"])
    with contextlib.redirect_stdout(io.StringIO()) as stream:
        checkpoint.report(r)
    assert stream.getvalue().startswith("lifecycle checkpoint (advisory): partial: 0 of "), stream.getvalue()
    full = refs.scan(str(lane), docs=[str(doc)])
    cut = refs.scan(str(lane), docs=[str(doc)], deadline=0.0)
    assert "partial" not in full and cut["partial"] == {"read": 0, "of": cut["partial"]["of"]} and cut["partial"]["of"] > 0
    roomy = refs.scan(str(lane), docs=[str(doc)], deadline=time.monotonic() + 60)
    assert "partial" not in roomy and roomy["candidates"] == full["candidates"], "a budget that suffices changes nothing"
    config.write_text('[checkpoint]\narchive = "off"\n')
    with mock.patch.object(refs, "scan", side_effect=AssertionError("off must not scan")):
        assert checkpoint.probe(str(doc))["skipped"]
    # A bounded child for the actual command, and failure paths that cannot reject restart-ready.
    assert checkpoint.run(str(doc))["skipped"]
    for failure in (subprocess.TimeoutExpired("probe", 0.01), OSError("cannot spawn")):
        with mock.patch.object(checkpoint.subprocess, "run", side_effect=failure):
            r = checkpoint.run(str(doc), timeout=0.01)
        assert r["advisory"] and not r["ok"] and "unavailable" in r["notes"][0], r
        checkpoint.report(r)
    with mock.patch.object(checkpoint.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "bad JSON")):
        assert not checkpoint.run(str(doc))["ok"]
    for count in (10, 12):
        output = json.dumps({"notes": ["n" * 300] * count})
        with mock.patch.object(checkpoint.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)):
            bounded = checkpoint.run(str(doc))["notes"]
        assert len(bounded) == 10 and all(len(n) <= 200 for n in bounded), bounded
        assert bounded[0] == "n" * 197 + "...", bounded
        assert bounded[-1] == ("(3 more)" if count == 12 else "n" * 197 + "..."), bounded
    with contextlib.redirect_stdout(io.StringIO()) as stream:
        from argparse import Namespace
        assert checkpoint.cmd_checkpoint(Namespace(path=str(doc), json=True)) == 0
    assert json.loads(stream.getvalue())["skipped"]

print("checkpoint read-only, proposals, keep reasons, off, timeout and failures ok")
