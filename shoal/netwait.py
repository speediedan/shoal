"""Wait for the network after a boot, in a unit's own run.

A systemd user unit cannot order after the system's `network-online.target`, and a Persistent timer fires within seconds
of a boot (measured 2026-12-07: 14 seconds after it), so the first board digest and pipeline runs failed with "error
connecting to api.github.com" and left failed units behind. The runs that read a service call `after_boot` with its host
first. It asks nothing of the network unless systemd started this run and the host booted under BOOT_S ago, so a normal run
is not delayed at all; then it returns as soon as the host answers, and after WAIT_S the run goes on and says what it finds.
Units already installed need no rewrite.
"""
from __future__ import annotations

import os
import socket
import sys
import time
from urllib.parse import urlsplit

BOOT_S = 900     # how long after a boot the network may still be coming up
WAIT_S = 240     # how long one run waits for it
EVERY_S = 3
GITHUB = "api.github.com"


def uptime_s(path: str = "/proc/uptime") -> float | None:
    """Seconds since the boot, or None where the host does not say."""
    try:
        with open(path) as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def target(host: str, env=None) -> tuple[str, int]:
    """Where a run reaches `host` (a name or a URL): the host itself, or the HTTPS proxy this environment names."""
    env = os.environ if env is None else env
    proxy = env.get("https_proxy") or env.get("HTTPS_PROXY") or ""
    u = urlsplit(proxy if "//" in proxy else f"//{proxy}") if proxy else urlsplit(host if "//" in host else f"//{host}")
    return u.hostname or host, u.port or (8080 if proxy else 443)


def reachable(host: str, timeout: float = 3) -> bool:
    try:
        socket.create_connection(target(host), timeout=timeout).close()
        return True
    except (OSError, ValueError):
        return False


def after_boot(host: str, up: float | None = None, probe=reachable, sleep=time.sleep, clock=time.monotonic, env=None) -> float:
    """Wait until `host` answers when this run is a unit's, soon after a boot. The seconds waited."""
    env = os.environ if env is None else env
    up = uptime_s() if up is None else up
    if not env.get("INVOCATION_ID") or up is None or up >= BOOT_S or probe(host):
        return 0.0
    t0 = clock()
    print(f"network: {host} does not answer {up:.0f} s after the boot; waiting up to {WAIT_S} s", file=sys.stderr, flush=True)
    while clock() - t0 < WAIT_S:
        sleep(EVERY_S)
        if probe(host):
            print(f"network: {host} answers after {clock() - t0:.0f} s", file=sys.stderr, flush=True)
            break
    else:
        print(f"network: {host} still does not answer; going on", file=sys.stderr, flush=True)
    return clock() - t0
