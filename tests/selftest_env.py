"""Test environment guard: import this before any shoal module in tests/test_*.py.

Sets SHOAL_TEST_GUARD=1, records the real home and any pre-existing live XDG, harness or host-config
paths before redirecting HOME and the XDG directories to a fresh temporary directory (removed at
exit), and clears inherited harness account variables so neither the test process nor any child
process can write to live settings or harness state.
"""
from __future__ import annotations

import atexit
import os
import pwd
import shutil
import tempfile

_SCRATCH = None
_PROTECTED_ENV = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
)


def _real_home() -> str:
    cur = os.environ.get("SHOAL_TEST_REAL_HOME")
    if cur:
        return cur
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return os.environ.get("HOME", "")


def _is_within(path: str, parent: str) -> bool:
    p = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    r = os.path.realpath(os.path.abspath(os.path.expanduser(parent)))
    return p == r or p.startswith(r + os.sep)


def install() -> str:
    """Activate the test guard once per process. Returns the temp home root (empty if already active)."""
    global _SCRATCH
    if os.environ.get("SHOAL_TEST_GUARD") == "1" and os.environ.get("SHOAL_TEST_REAL_HOME"):
        return ""
    real_home = _real_home()
    if real_home:
        os.environ["SHOAL_TEST_REAL_HOME"] = real_home
    # Keep user site-packages reachable (e.g. tomli on Python 3.10) before moving HOME.
    if not os.environ.get("PYTHONUSERBASE"):
        try:
            import site
            ub = site.getuserbase()
            if ub:
                os.environ["PYTHONUSERBASE"] = ub
        except Exception:  # noqa: BLE001 - optional
            pass
    root = tempfile.mkdtemp(prefix="shoal-test-home-")
    _SCRATCH = root
    atexit.register(shutil.rmtree, root, True)

    protected = [p for p in os.environ.get("SHOAL_TEST_PROTECTED", "").split(os.pathsep) if p]
    for var in _PROTECTED_ENV:
        val = os.environ.get(var, "")
        if val and not _is_within(val, root):
            protected.append(val)
    cfg = os.environ.get("SHOAL_CONFIG", "")
    if cfg and not _is_within(cfg, root):
        protected.append(cfg)
    if protected:
        os.environ["SHOAL_TEST_PROTECTED"] = os.pathsep.join(dict.fromkeys(protected))

    home = os.path.join(root, "home")
    xdg_cfg = os.path.join(root, "xdg", "config")
    xdg_data = os.path.join(root, "xdg", "data")
    xdg_state = os.path.join(root, "xdg", "state")
    xdg_cache = os.path.join(root, "xdg", "cache")
    xdg_run = os.path.join(root, "run")
    for d in (home, xdg_cfg, xdg_data, xdg_state, xdg_cache, xdg_run):
        os.makedirs(d, mode=0o700 if d == xdg_run else 0o755, exist_ok=True)
    # Minimal git identity so temp-repo commits in tests do not depend on the real ~/.gitconfig.
    gitconfig = os.path.join(home, ".gitconfig")
    if not os.path.exists(gitconfig):
        with open(gitconfig, "w") as fh:
            fh.write("[user]\n\tname = selftest\n\temail = selftest@example.invalid\n")

    os.environ["HOME"] = home
    os.environ["XDG_CONFIG_HOME"] = xdg_cfg
    os.environ["XDG_DATA_HOME"] = xdg_data
    os.environ["XDG_STATE_HOME"] = xdg_state
    os.environ["XDG_CACHE_HOME"] = xdg_cache
    os.environ["XDG_RUNTIME_DIR"] = xdg_run
    os.environ["SHOAL_CONFIG"] = os.path.join(root, "host.toml")
    os.environ["SHOAL_DATA_ROOT"] = os.path.join(root, "data")
    os.environ["SHOAL_RESUME_SLOTS"] = os.path.join(root, "resume-slots")
    os.environ["SHOAL_ROUTE_CACHE"] = os.path.join(root, "route-cache")
    os.environ["SHOAL_SYSTEMD_USER_DIR"] = os.path.join(root, "systemd-user")
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    os.environ.pop("CODEX_HOME", None)
    os.environ["SHOAL_TEST_GUARD"] = "1"
    return root


install()
