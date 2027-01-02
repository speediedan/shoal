#!/usr/bin/env python3
"""Host configuration: the one place a host-specific value is resolved.

Every setting resolves in the same order: an environment variable, then the host
config file, then a generic default that works on any host. The host config file is
`$SHOAL_CONFIG` when set, else `<repository root>/config/host.toml` (gitignored; see
`config/host.example.toml`). TOML is read with `tomllib` (Python 3.11+) or `tomli`;
when neither is importable the file is skipped with one warning on stderr.

  key            env var                                     generic default
  data_root      SHOAL_DATA_ROOT                             $XDG_DATA_HOME/shoal (else ~/.local/share/shoal)
  ledger_dir     SHOAL_LEDGER_DIR                            <data_root>/ledger
  ledger_repo    SHOAL_LEDGER_REPO                           "" (start / ledger-init then need --ledger-repo)
  tool_path      SHOAL_TOOL_PATH                             this process's PATH
  (harness CLIs) SHOAL_CLAUDE_BIN, SHOAL_CODEX_BIN, SHOAL_MUSE_BIN  looked up afresh at each launch: PATH, tool_path,
                                                                 then HARNESS_HOMES (harness_which)
  (launch wait)  SHOAL_LAUNCH_WAIT_S                         60 (s a launch waits for a missing harness CLI)
  lease_cmd      SHOAL_LEASE_CMD, GPU_LEASE_CMD              "" (no lease provider: lease waits read unknown)
  default_repos  (none)                                      [] (a spec's own `repos` still wins)
  cli            SHOAL_CLI                                   `shoal` when installed, else python3 <this package>/cli.py
  psi_out        SHOAL_PSI_OUT                               <data_root>/_instruments/psi_events.jsonl
  server         SHOAL_SERVER                                this host's name
  timezone       SHOAL_TZ                                    $TZ or /etc/timezone when it is an IANA name, else UTC
  default_owner  SHOAL_DEFAULT_OWNER                         "" (item keys keep every owner but the group's own repos')
  azure_org      SHOAL_AZURE_ORG                             "" (Azure pipeline sensors and GPU share need it)
  azure_project  SHOAL_AZURE_PROJECT                         ""
  azure_projects (none)                                      [azure_project] (projects an `az-build:<id>` is looked up in)
  azure_agent.* (SHOAL_AZURE_AGENT_PAT for the PAT path)     on when azure_org is set: a research reservation takes this
                                                                 host's Azure agent out of rotation (see azure_agent())
  login_shell_tools (none)                                   [] (tools whose calls run under `bash -lc`)
  worktree_root  SHOAL_WORKTREE_ROOT                         <data_root>/_pool/worktrees (placed jobs' staged checkouts)
  ci_envs        (none)                                      {} (named CI environments a placed job may ask for)
  pool           (none)                                      true (false: this host stays out of CI pool placement)
  lifecycle.trusted_repos (none)                             [] (repositories whose .shoal/lifecycle.toml hooks run here)
  provider_defaults.<eco> (none)                             {} (model and effort a session moved to that provider gets
                                                                 when none is named; empty: the provider's own default)
  ledger_pull_min (none)                                     0 (minutes between the graph feed's pulls of this host's
                                                                 ledger clone; 0: it never pulls, as a host running roles
                                                                 needs no extra pull)
  jobs.memory_max, jobs.slice_memory_high, jobs.slice_memory_max (none)
                                                             the spec's features.placement values, else 16G, 18G, 20G
                                                                 (lane job memory ceilings; 0 or "": off)
  jobs.research_gpu_no_swap (none)                           true (a `--class research` job that asks for GPUs runs
                                                                 with MemorySwapMax=0 unless it passes --swap)
  gpu_watch.*    (none)                                      see gpu_watch() (`shoal gpu-watch`: the paid and free
                                                                 models, the paid budget, daily caps, ladder thresholds)
  jobs.psi_guard, jobs.psi_guard_raise, jobs.psi_guard_full,
  jobs.psi_guard_seconds, jobs.psi_guard_cooldown_s (none)
                                                             true, true, 60, 30, 300 (`resources watch` stops the job thrashing
                                                                 shoal-jobs.slice: see jobs_psi_guard())
  jobs.psi_guard_stall_full, jobs.psi_guard_stall_min,
  jobs.psi_guard_stall_log_min (none)
                                                             15, 10, 10 (the guard also stops a job stalled at its own cap
                                                                 with idle GPUs and a silent log under host pressure)
  jobs.host_guard, jobs.host_guard_avail_frac,
  jobs.host_guard_stall_pct (none)
                                                             true, 0.25, 10 (the guard stops the largest job when the host
                                                                 itself runs out of memory because of it)
  jobs.session_units (none)                                  the units that hold agent sessions: see session_units()
  jobs.gpu_job_slice_frac (none)                             0.6 (`job run` refuses a GPU job whose memory is above this
                                                                 share of the target slice's MemoryHigh)

`lease_cmd` falls back to `GPU_LEASE_CMD` when `SHOAL_LEASE_CMD` is unset.

An empty environment variable counts as unset. Values are read at call time, so a test
that exports a variable before importing a module sees it.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import threading

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(PKG_DIR)
_CACHE: dict[str, dict] = {}
_WARNED: set[str] = set()


ENV_PREFIXES = ("SHOAL_",)


def names(suffix: str) -> tuple[str, ...]:
    """The environment variable names for one setting: `SHOAL_<suffix>`."""
    return tuple(p + suffix for p in ENV_PREFIXES)


def env(suffix: str, default: str = "") -> str:
    """`$SHOAL_<suffix>`, else `default` (empty counts as unset)."""
    for n in names(suffix):
        v = os.environ.get(n, "")
        if v:
            return v
    return default


def add_id_arg(parser, **kw):
    """`--shoal ID` on an argparse parser (dest `sid`)."""
    kw.setdefault("metavar", "ID")
    return parser.add_argument("--shoal", dest="sid", **kw)


def config_path() -> str:
    return env("CONFIG") or os.path.join(REPO_DIR, "config", "host.toml")


def _warn(key: str, msg: str) -> None:
    if key not in _WARNED:
        _WARNED.add(key)
        print(f"shoal config: {msg}", file=sys.stderr)


def file_values() -> dict:
    """The parsed host config file ({} when absent, unreadable or no TOML reader)."""
    path = config_path()
    # keyed by the file's mtime too: a long-lived process (a detached handoff that waited two hours, a watcher) reads
    # the file as it is now, not as it was when the process started (measured 2026-11-18: a handoff launched a role on
    # the provider default the operator had changed while it waited)
    try:
        key = f"{path}\0{os.path.getmtime(path)}"
    except OSError:
        key = path
    if key in _CACHE:
        return _CACHE[key]
    vals: dict = {}
    if os.path.isfile(path):
        try:
            import tomllib as _toml  # type: ignore[import-not-found]
        except ImportError:
            try:
                import tomli as _toml  # type: ignore[import-not-found,no-redef]
            except ImportError:
                _toml = None
        if _toml is None:
            _warn("reader", f"{path} skipped: neither tomllib nor tomli is importable")
        else:
            try:
                with open(path, "rb") as fh:
                    vals = _toml.load(fh)
            except Exception as exc:  # noqa: BLE001 - a bad file never takes a command down
                _warn("parse", f"{path} skipped: {exc}")
                vals = {}
    for k in [k for k in _CACHE if k.split("\0")[0] == path]:
        del _CACHE[k]
    _CACHE[key] = vals
    return vals


def _get(key: str, envs: tuple[str, ...], default):
    for e in envs:
        v = os.environ.get(e, "")
        if v:
            return v
    f = file_values()
    if key in f and f[key] not in (None, ""):
        return f[key]
    return default() if callable(default) else default


def _path(v: str) -> str:
    return os.path.expanduser(str(v)) if v else ""


def data_root() -> str:
    def dflt():
        xdg = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        return os.path.join(xdg, "shoal")
    return _path(_get("data_root", names("DATA_ROOT"), dflt))


def ledger_dir() -> str:
    return _path(_get("ledger_dir", names("LEDGER_DIR"), lambda: os.path.join(data_root(), "ledger")))


def ledger_repo() -> str:
    return str(_get("ledger_repo", names("LEDGER_REPO"), ""))


def tool_path() -> str:
    return str(_get("tool_path", names("TOOL_PATH"), lambda: os.environ.get("PATH", "")))


# Where each harness CLI's own installers put it, looked at after PATH and the tool path: the native installer's
# ~/.local/bin, an older per-user install, every node version nvm holds (the current one first), and the system
# prefixes. `SHOAL_<NAME>_BIN` (SHOAL_CLAUDE_BIN, SHOAL_CODEX_BIN, SHOAL_MUSE_BIN) names one outright.
HARNESS_HOMES = {
    "claude": ("~/.local/bin/claude", "~/.claude/local/claude", "<nvm>/claude", "/usr/local/bin/claude",
               "/opt/homebrew/bin/claude"),
    "codex": ("~/.local/bin/codex", "<nvm>/codex", "/usr/local/bin/codex", "/opt/homebrew/bin/codex"),
    "muse": ("~/.local/bin/muse",),
    "agy": ("~/.local/bin/agy",),
    "opencode": ("~/.opencode/bin/opencode", "~/.local/bin/opencode", "<nvm>/opencode"),
    "openchamber": ("~/.local/bin/openchamber", "<nvm>/openchamber"),
}


def _nvm_bins() -> list[str]:
    """nvm's node bin directories, the current one ($NVM_BIN) first, then the newest version first."""
    import glob
    import re as _re
    root = os.environ.get("NVM_DIR") or os.path.expanduser("~/.nvm")

    def ver(p: str) -> tuple:
        return tuple(int(x) for x in _re.findall(r"\d+", os.path.basename(os.path.dirname(p))))
    found = sorted(glob.glob(os.path.join(root, "versions", "node", "*", "bin")), key=ver, reverse=True)
    cur = os.environ.get("NVM_BIN", "")
    return ([cur] if cur else []) + [d for d in found if d != cur]


def harness_places(name: str) -> list[str]:
    """The known install locations of harness `name`, in lookup order (HARNESS_HOMES)."""
    out: list[str] = []
    for p in HARNESS_HOMES.get(name, ()):
        if p.startswith("<nvm>/"):
            out += [os.path.join(d, p[len("<nvm>/"):]) for d in _nvm_bins()]
        else:
            out.append(os.path.expanduser(p))
    return out


def _runnable(p: str) -> bool:
    return os.path.isfile(p) and os.access(p, os.X_OK)  # a dangling link is not a file


def harness_which(name: str) -> str | None:
    """Harness `name`'s executable, looked up afresh on every call and never kept: `SHOAL_<NAME>_BIN`, then this
    process's PATH, then the tool path, then its known install locations. An update replaces the binary and its link
    (measured 2026-11-25: an npm reinstall left nvm's `bin/claude` missing for about an hour), so a path found once may
    be gone at the next launch, and the next lookup may find the CLI somewhere else."""
    pinned = env(f"{name.upper()}_BIN")
    if pinned:
        return pinned
    found = shutil.which(name) or shutil.which(name, path=tool_env().get("PATH", ""))
    if found:
        return found
    return next((p for p in harness_places(name) if _runnable(p)), None)


def harness_missing(name: str) -> str:
    """"" when harness `name` resolves now; else what was looked at, naming a dangling link (an update half done, or a
    broken install) where one sits on the way."""
    if harness_which(name):
        return ""
    dirs = [d for d in (os.environ.get("PATH", "") + ":" + tool_path()).split(":") if d]
    looked = [os.path.join(d, name) for d in dict.fromkeys(dirs)] + harness_places(name)
    dangling = [p for p in dict.fromkeys(looked) if os.path.islink(p) and not os.path.exists(p)]
    why = f"no {name} executable on PATH, the tool path or its install locations ({', '.join(harness_places(name)) or 'none known'})"
    if dangling:
        why += f"; dangling link {dangling[0]} -> {os.readlink(dangling[0])} (an update in progress, or a broken install)"
    return why


EXEC_SCOPE_VAR = "HC_SCOPE"  # herdr-core's tag on everything a terminal or an `exec` started: it ends them all with it
MUX_ENV_PREFIXES = ("HERDR_", "ZELLIJ", EXEC_SCOPE_VAR)


def tool_env(base: dict | None = None) -> dict:
    """An environment whose PATH is `tool_path` ahead of the current PATH (duplicates dropped,
    first occurrence wins, so lookup order is unchanged). Terminal-multiplexer variables are
    dropped: a harness CLI started from a pane (a probe that happens to start the Claude daemon)
    must never carry pane identity into every session's hooks, nor the tag that ends it with the terminal
    (measured 2026-11-25: a rebuild of Herdr's role cards ended the Claude daemon a card's probe had started,
    with every session on the account)."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if not k.startswith(MUX_ENV_PREFIXES)}
    seen, parts = set(), []
    for p in (tool_path() + ":" + env.get("PATH", "")).split(":"):
        if p and p not in seen:
            seen.add(p)
            parts.append(p)
    env["PATH"] = ":".join(parts)
    for k, v in tool_env_extra().items():
        env.setdefault(k, v)  # an exported variable still wins, as everywhere in this file
    return env


def tool_env_extra() -> dict[str, str]:
    """`[tool_env]` in the host config: variables every tool call and systemd unit gets, for a host
    whose harness services sit somewhere non-default (a second host's OpenChamber server kept apart
    from the desktop app with OPENCHAMBER_DATA_DIR, 2026-10-19). Strings only; PATH stays `tool_path`."""
    v = file_values().get("tool_env") or {}
    if not isinstance(v, dict):
        return {}
    return {str(k): os.path.expanduser(str(x)) for k, x in v.items() if k != "PATH" and x not in (None, "")}


def provider_default(ecosystem: str) -> tuple[str, str]:
    """(model, effort) from `[provider_defaults.<ecosystem>]` in the host config, each "" when unset. A session handed to
    a provider with no model named had run on whatever that provider's client last saved as its own default (2026-11-14:
    Codex saves a model picked in its interactive client to its config, so a role moved to Codex ran that one), so a
    move between providers records these, and moving back gets them again rather than an earlier session's choice."""
    t = (file_values().get("provider_defaults") or {}).get(ecosystem) if isinstance(file_values().get("provider_defaults"), dict) else None
    if not isinstance(t, dict):
        return "", ""
    return str(t.get("model") or ""), str(t.get("effort") or "")


def ledger_pull_min() -> float:
    """`ledger_pull_min` in the host config: how often the graph feed pulls this host's ledger clone, in minutes; 0 (the
    default) never. A host that runs no role has nothing else that pulls, so what it shows of the shoals goes stale
    (2026-11-15: a laptop's clone was two weeks old); its feed can keep it current."""
    try:
        return max(0.0, float(file_values().get("ledger_pull_min") or 0))
    except (TypeError, ValueError):
        return 0.0


def prune_standalone() -> bool:
    """`prune_standalone` in the host config (env SHOAL_PRUNE_STANDALONE): whether a completed handoff of a saved
    standalone seat prunes that seat's older Claude jobs (prune.auto_standalone). Default true; false, 0, no or off
    turns it off."""
    v = _get("prune_standalone", names("PRUNE_STANDALONE"), True)
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def matcher_command() -> bool:
    """Whether the matcher's `command` backend may run here: `[matcher] command = true`, or SHOAL_MATCHER_COMMAND=1. Off when
    neither says so: the command comes with the group's settings, which whoever can push to the ledger can change."""
    v = file_values().get("matcher") or {}
    return bool(env("MATCHER_COMMAND")) or (isinstance(v, dict) and v.get("command") is True)


def matcher_urls() -> list[str]:
    """Where this host may send its matcher key: `[matcher] base_urls` (https only), whatever address the settings name."""
    v = file_values().get("matcher") or {}
    urls = v.get("base_urls") if isinstance(v, dict) else None
    return [str(u).rstrip("/") + "/" for u in urls if str(u).startswith("https://")] if isinstance(urls, list) \
        else ["https://opencode.ai/"]


def page_token_hosts() -> list[str]:
    """The ntfy servers this host sends its $SHOAL_NTFY_TOKEN to: `[pages] token_hosts`. A page to another one goes without."""
    v = file_values().get("pages") or {}
    hosts = v.get("token_hosts") if isinstance(v, dict) else None
    return [str(h).lower() for h in hosts] if isinstance(hosts, list) else ["ntfy.sh"]


def operator_seats() -> list[str]:
    """`[offline] operator_seats` in the host config: the saved standalone seats that act for the maintainer while
    they are offline, each `<label>` (a seat on this host) or `<label>@<host>`. `offline on` without `--proxy` records
    them, and `offline off` tells each one of the return. Default: none."""
    v = file_values().get("offline") or {}
    seats = v.get("operator_seats") if isinstance(v, dict) else None
    if isinstance(seats, str):
        seats = [seats]
    if not isinstance(seats, list):
        return []
    return [str(x).strip() for x in seats if str(x).strip()]


def self_notify() -> list[str]:
    """`[pages] self_notify` in the host config: the harnesses whose own client tells the maintainer that a session waits
    on them (a phone or desktop notification), so no page repeats it (health.run's waits digest). Default: none."""
    v = file_values().get("pages") or {}
    ecos = v.get("self_notify") if isinstance(v, dict) else None
    ecos = [ecos] if isinstance(ecos, str) else ecos if isinstance(ecos, list) else []
    return [str(x).strip().lower() for x in ecos if str(x).strip()]


CLAUDE_COMPACT_K = 600
GOOGLE_COMPACT_K = 480


def _compact_k(key: str, default: int) -> int:
    v = file_values().get("handover")
    v = v.get(key) if isinstance(v, dict) else None
    try:
        k = default if v is None or v == "" or isinstance(v, bool) else int(v)
    except (TypeError, ValueError):
        k = default
    return max(k, 100) if k > 0 else 0


def claude_compact_k() -> int:
    """`[handover] claude_compact_k` in the host config: the auto-compact window, in thousands of tokens, that every Claude
    session shoal starts gets (`claude --autocompact`). 0 leaves Claude Code's own default. That default went from 1M to
    400k on 2026-12-14 with a client update, so sessions compacted near 367k and a 400k handover limit never fired: the
    window is a safety net for one very long turn and belongs well above the limit. Claude Code takes 100k or more."""
    return _compact_k("claude_compact_k", CLAUDE_COMPACT_K)


def google_compact_k() -> int:
    """`[handover] google_compact_k` in the host config: the auto-compact threshold, in thousands of tokens, set via
    `AGY_CLI_AUTO_COMPACT_OVERRIDE` on every Google Antigravity turn shoal starts (512K context window; default 480K,
    well above shoal's handover limit; 0 leaves the CLI's own default)."""
    return _compact_k("google_compact_k", GOOGLE_COMPACT_K)


def google_remote_control() -> bool:
    """`[google] remote_control` in the host config (default True; env `SHOAL_AGY_REMOTE_CONTROL`): whether an
    attached interactive `agy` client gets `--remote-control`. Headless turns never do."""
    raw = env("AGY_REMOTE_CONTROL")
    if raw:
        return raw.strip().lower() not in ("0", "false", "no", "off")
    v = file_values().get("google")
    if isinstance(v, dict) and "remote_control" in v:
        return bool(v["remote_control"])
    return True


def claude_mcp_servers() -> dict[str, list[str]]:
    """`[claude_mcp.servers] <short name> = "<server name or URL pattern>"` (or a list of them): names for servers that the
    client knows by URL only, such as a claude.ai connector, for the lists and for `shoal mcp add`."""
    v = file_values().get("claude_mcp")
    v = v.get("servers") if isinstance(v, dict) else None
    out = {}
    for k, x in (v.items() if isinstance(v, dict) else ()):
        got = [str(y).strip() for y in (x if isinstance(x, list) else [x]) if str(y).strip()]
        if got:
            out[str(k)] = got
    return out


def claude_mcp(name: str, extra: tuple[str, ...] | list[str] = (), resolve: bool = True) -> list[str] | None:
    """The MCP servers a Claude session shoal starts may load: `[claude_mcp.sessions] <role slug or seat label>` in the host
    config, else `[claude_mcp] default`. None (neither is set, or the entry is "all") leaves the client's own set. An entry is
    a server's name, or a URL pattern, which is the only way to name a claude.ai connector or a plugin's server. `name` is
    the session's name: a role's carries its `-r<seq>`. `extra`: what the role added for itself (mcp_servers.py). A short
    name of `claude_mcp_servers` becomes what it stands for, unless `resolve` is False."""
    v = file_values().get("claude_mcp")
    v = v if isinstance(v, dict) else {}
    own = v.get("sessions") if isinstance(v.get("sessions"), dict) else {}
    slug = re.sub(r"-r\d+$", "", name)
    got = own.get(slug, v.get("default"))
    if not isinstance(got, list):
        if got not in (None, "all"):
            _warn(f"claude_mcp:{slug}", f"[claude_mcp] for {slug} is neither a list nor \"all\": every server is loaded")
        return None
    out = [str(x).strip() for x in got]
    bad = [x for x in out if "://" not in x and not re.fullmatch(r"[A-Za-z0-9_-]+", x)]
    if bad:  # the client drops such an entry without a word
        _warn(f"claude_mcp:{slug}", f"[claude_mcp] for {slug}: {', '.join(map(repr, bad))} is no server name (letters, digits, "
                                    f"- and _); name a claude.ai connector or a plugin's server by its URL")
    out = [x for x in dict.fromkeys([*out, *extra]) if x not in bad]
    if not resolve:
        return out
    short = claude_mcp_servers()
    return list(dict.fromkeys(y for x in out for y in short.get(x, [x])))


def agy_mcp_managed() -> list[str]:
    """`[agy_mcp] managed` in the host config: MCP server names shoal may switch on and off for Google Antigravity
    roles (`shoal/agy_mcp.py`). Any other server in `<home>/.gemini/config/mcp_config.json` is never touched.
    Empty or unset: the feature is off."""
    v = file_values().get("agy_mcp")
    raw = v.get("managed") if isinstance(v, dict) else None
    if raw is None:
        return []
    if not isinstance(raw, list):
        _warn("agy_mcp:managed", "[agy_mcp] managed is not a list: feature is off")
        return []
    out: list[str] = []
    for x in raw:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


def sheets() -> dict[str, str]:
    """`[sheets]` in the host config: OAuth token store read by `shoal sheets` (`shoal/sheets.py`).

    `token_file` points at an existing JSON file holding `{"<token_key>": {"client_id", "client_secret",
    "token_url", "token": {"access_token", "refresh_token", "expiry"}}}`. Shoal only reads that file.
    """
    v = file_values().get("sheets")
    t = v if isinstance(v, dict) else {}
    token_file = _path(str(t.get("token_file") or "").strip())
    token_key = str(t.get("token_key") or "").strip()
    return {"token_file": token_file, "token_key": token_key}


def sheets_configured() -> bool:
    """True when both `[sheets] token_file` and `[sheets] token_key` are set in the host config."""
    cfg = sheets()
    return bool(cfg["token_file"] and cfg["token_key"])


CLAUDE_SLICE_MAX = "25%"


def claude_slice_max():
    """`[claude_daemon] slice_memory_max` in the host config: the MemoryMax of `shoal-claude.slice`, which holds every
    Claude session of the host's daemon services and every command they run inline. As given (jobs.py and
    claude_daemon.py read sizes with pool.memory_size); default 25% of the host's memory, 0 for no limit."""
    v = file_values().get("claude_daemon")
    v = v.get("slice_memory_max") if isinstance(v, dict) else None
    return CLAUDE_SLICE_MAX if v is None else v


def lease_cmd() -> str:
    return _path(_get("lease_cmd", names("LEASE_CMD") + ("GPU_LEASE_CMD",), ""))


def default_repos() -> list[str]:
    v = file_values().get("default_repos") or []
    return [str(x) for x in v] if isinstance(v, list) else []


def cli() -> str:
    """The command line that runs the SHOAL CLI, as briefs, docs and units print it: `shoal`
    when that console script is on PATH, else `python3 <this package>/cli.py`."""
    def dflt():
        if shutil.which("shoal"):
            return "shoal"
        return f"python3 {os.path.join(PKG_DIR, 'cli.py')}"
    return str(_get("cli", names("CLI"), dflt))


def cli_exec() -> tuple[str, str]:
    """(interpreter-or-executable, script) for a unit ExecStart line. A `python3 <script>` cli
    runs under this interpreter (sys.executable); any other cli runs as its own executable
    (resolved on the tool PATH) with no separate script."""
    toks = shlex.split(cli())
    if toks and os.path.basename(toks[0]).startswith("python") and len(toks) > 1:
        return sys.executable, " ".join(toks[1:])
    exe = shutil.which(toks[0], path=tool_env()["PATH"]) if toks else None
    return (exe or (toks[0] if toks else sys.executable)), " ".join(toks[1:])


def cli_pkg_dir() -> str:
    """The package directory the cli runs from (units reference sibling scripts there)."""
    _, script = cli_exec()
    if script and script.endswith(".py") and os.path.isabs(script):
        return os.path.dirname(script)
    return PKG_DIR


def grant_key() -> str:
    """The maintainer's grant-signing private key (host config `grant_key`); empty when unset."""
    return _path(_get("grant_key", names("GRANT_KEY"), ""))


def grant_allowed_signers() -> str:
    """The ssh allowed_signers file grant signatures verify against (host config
    `grant_allowed_signers`, else ~/.config/shoal/allowed_signers)."""
    return _path(_get("grant_allowed_signers", names("GRANT_ALLOWED_SIGNERS"),
                      lambda: os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                                           "shoal", "allowed_signers")))


def psi_out() -> str:
    return _path(_get("psi_out", names("PSI_OUT"),
                      lambda: os.path.join(data_root(), "_instruments", "psi_events.jsonl")))


def skill_homes() -> list[str]:
    """Harness skill homes that receive this package's skills: `skill_homes` in the host config,
    else the standard homes that exist (Claude Code, the neutral ~/.agents, opencode)."""
    v = _get("skill_homes", names("SKILL_HOMES"), None)
    if v:
        homes = v if isinstance(v, list) else str(v).split(os.pathsep)
        return [os.path.expanduser(h) for h in homes]
    std = ["~/.claude/skills", "~/.agents/skills", "~/.config/opencode/skills", "~/.gemini/config/skills"]
    return [p for p in (os.path.expanduser(h) for h in std) if os.path.isdir(p)]


def server() -> str:
    import socket
    return str(_get("server", names("SERVER"), socket.gethostname))


def timezone() -> str:
    """IANA zone for local wall-clock display (telemetry `ts_pdt`, report times)."""
    def dflt():
        for cand in (os.environ.get("TZ", ""),):
            if "/" in cand:
                return cand.lstrip(":")
        try:
            with open("/etc/timezone") as fh:
                v = fh.read().strip()
            if "/" in v:
                return v
        except OSError:
            pass
        return "UTC"
    return str(_get("timezone", names("TZ"), dflt))


def tzinfo():
    """A tzinfo for `timezone()`, or None when zoneinfo cannot resolve it."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(timezone())
    except Exception:  # noqa: BLE001
        return None


def default_owner() -> str:
    """The owner stripped from item keys (`<owner>/<repo>#<n>` -> `<repo>#<n>`)."""
    return str(_get("default_owner", names("DEFAULT_OWNER"), "")).lower()


# The repositories of the group this process reads (its spec's `repos`), as {bare name: owner}: per thread, since the app's
# server folds several groups at once, with the latest of the process for a thread that folded none
_REPO_OWNERS: dict[str, str] = {}
_THREAD = threading.local()


def repo_owners(repos) -> dict[str, str]:
    """{bare repository name: owner} of a group's `<owner>/<name>` list. A name listed under two owners stands for the
    default owner's, if that is one of them, and else for neither ("")."""
    out: dict[str, str] = {}
    for r in repos or []:
        owner, _, name = str(r).strip().partition("/")
        if owner and name:
            had = out.setdefault(name.lower(), owner)
            if had.lower() != owner.lower():
                out[name.lower()] = default_owner() if default_owner() in (had.lower(), owner.lower()) else ""
    return out


def use_repos(owners: dict[str, str]) -> None:
    """Read bare repository names as this group's from here on (`ledger.View` calls it for the group it folds)."""
    global _REPO_OWNERS
    _REPO_OWNERS = _THREAD.owners = dict(owners)


def repo_owner(name: str, owners: dict[str, str] | None = None) -> str:
    """The owner a bare repository name stands for: the group's own repository of that name, else the default owner."""
    owners = getattr(_THREAD, "owners", _REPO_OWNERS) if owners is None else owners
    return owners.get(name.lower(), default_owner())


def azure_org() -> str:
    return str(_get("azure_org", names("AZURE_ORG"), ""))


def azure_project() -> str:
    return str(_get("azure_project", names("AZURE_PROJECT"), ""))


def azure_projects() -> list[str]:
    """The projects a bare `az-build:<id>` is looked up in, in order: `azure_projects`, else `azure_project`. A build id
    is unique in its organization, but `az pipelines build show` needs the project, and an id from another project reads
    "not found" (measured 2026-10-24: every second-project gate under a single-project default)."""
    v = file_values().get("azure_projects") or []
    out = [str(x) for x in v] if isinstance(v, list) else []
    return out or ([azure_project()] if azure_project() else [])


AZURE_AGENT_CAPS = ("ci-any-vendor",)
AZURE_WAITER_PATTERN = r"^azure-(?:.*-)?(\d+)$"
AZURE_LARGE_GPU_GIB = 16.0


def azure_agent() -> dict:
    """`[azure_agent]` in the host config: this host's Azure Pipelines self-hosted agent, which a research reservation
    takes out of rotation (shoal/agent_rotation.py). The agent is outside shoal, so its GPU job would take the host's
    leases itself and wait on a reserved device until its lease budget ran out (measured 2026-11-20 and 2026-11-21: two
    pull request gates failed that way behind an overnight reservation). Keys, all optional:

      enabled         false turns it off (default: on whenever `azure_org` is set)
      pat             the file holding a PAT with Agent Pools (Read & manage) and Build (Read & execute); env
                      SHOAL_AZURE_AGENT_PAT (a path, never the token). Default $XDG_CONFIG_HOME/shoal/azure-agent-pat
      name            the agent's name in the pool (default: this host's `server` name)
      pool            the agent pool (default "Default")
      capabilities    the user capabilities taken away while a reservation stands (default ["ci-any-vendor"])
      requeue         false: a build already waiting here on a reserved resource is left alone (default true)
      waiter_pattern  how a lease waiter names its Azure build: a regex whose group 1 is the build id
                      (default `^azure-(?:.*-)?(\\d+)$`, matching `azure-<id>` and `azure-<project tag>-<id>`)
      swap            false: when every pool host holds a reservation, the agent the last-agent guard keeps in rotation
                      is never swapped for one whose host has more usable free capacity (default true)
      large_gpu_gib   the VRAM a GPU needs to count as large in that comparison (default 16)"""
    t = file_values().get("azure_agent")
    t = t if isinstance(t, dict) else {}
    caps = t.get("capabilities")
    caps = [str(c) for c in caps if str(c)] if isinstance(caps, list) else list(AZURE_AGENT_CAPS)
    pat = env("AZURE_AGENT_PAT") or str(t.get("pat") or "") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "shoal", "azure-agent-pat")
    return {"enabled": t.get("enabled") is not False and bool(azure_org()) and bool(caps),
            "pat": _path(pat), "name": str(t.get("name") or "") or server(),
            "pool": str(t.get("pool") or "Default"), "capabilities": caps,
            "requeue": t.get("requeue") is not False,
            "waiter_pattern": str(t.get("waiter_pattern") or AZURE_WAITER_PATTERN),
            "swap": t.get("swap") is not False, "large_gpu_gib": _num(t.get("large_gpu_gib"), AZURE_LARGE_GPU_GIB)}


def _num(v, default: float) -> float:
    try:
        return float(v) if v is not None and not isinstance(v, bool) and float(v) > 0 else default
    except (TypeError, ValueError):
        return default


def login_shell_tools() -> list[str]:
    """Tools whose calls run under `bash -lc`, for a credential exported only from a login profile: a systemd unit gets no
    profile, and `az` without its token hangs to the timeout rather than failing (measured 2026-10-24 on a host where
    AZURE_DEVOPS_EXT_PAT comes from ~/.bashrc). The variable never enters a unit or a file."""
    v = file_values().get("login_shell_tools") or []
    return [str(x) for x in v] if isinstance(v, list) else []


def worktree_root() -> str:
    """Where `job run --place` stages a placed job's detached worktree on this host (and keeps a mirror
    clone per repository under `.mirrors/`)."""
    return _path(_get("worktree_root", names("WORKTREE_ROOT"), lambda: os.path.join(data_root(), "_pool", "worktrees")))


def pool_member() -> bool:
    """Top-level `pool = false` keeps this host out of CI pool placement (a session-only host): it is
    never a placement candidate, here or from another host, and takes no reservations. A route's own
    `pool = false` leaves that host out from this side without probing it."""
    return file_values().get("pool") is not False


def ci_envs() -> dict[str, dict]:
    """`[ci_envs.<name>]` in the host config: the CI environments this host offers placed jobs, each
    {"python": interpreter path, "repos": [owner/name it serves]} (both optional). A job that names an
    environment (`job run --ci-env NAME`) is placed only on hosts that have it."""
    v = file_values().get("ci_envs") or {}
    if not isinstance(v, dict):
        return {}
    out = {}
    for name, e in v.items():
        if not isinstance(e, dict):
            continue
        repos = e.get("repos") or []
        out[str(name)] = {"python": _path(str(e.get("python") or "")),
                          "repos": [str(x) for x in repos] if isinstance(repos, list) else []}
    return out


def jobs_memory() -> dict:
    """`[jobs]` in the host config: this host's lane job memory ceilings, as given (`memory_max`, a job unit's
    MemoryMax; `slice_memory_high` and `slice_memory_max`, the shared `shoal-jobs.slice`; `slice_reserve`, how far
    below the slice's MemoryMax a job's own MemoryMax must stay). Only the keys present; pool.memory_size reads the
    values, and they win over the spec's features.placement."""
    v = file_values().get("jobs") or {}
    if not isinstance(v, dict):
        return {}
    keys = {"memory_max": "job_memory_max", "slice_memory_high": "jobs_slice_memory_high",
            "slice_memory_max": "jobs_slice_memory_max", "slice_reserve": "jobs_slice_reserve"}
    return {keys[k]: v[k] for k in keys if k in v}


def jobs_slice_swap() -> bool:
    """`[jobs] slice_swap` in the host config: whether `shoal-jobs.slice` may swap. Default false: the slice unit
    carries `MemorySwapMax=0`, so its MemoryHigh reclaims page cache and throttles instead of swapping lane jobs out;
    true, 1, yes or on drops that line (systemd's default, swap allowed) on the host that launches the job."""
    v = file_values().get("jobs") or {}
    v = v.get("slice_swap", False) if isinstance(v, dict) else False
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def jobs_research_gpu_no_swap() -> bool:
    """`[jobs] research_gpu_no_swap` in the host config: whether a `--class research` job that asks for GPUs runs
    with `MemorySwapMax=0` when it passes neither `--no-swap` nor `--swap` (jobs.swap_choice). Default true; false,
    0, no or off keeps swap allowed for them on the host that launches the job."""
    v = file_values().get("jobs") or {}
    v = v.get("research_gpu_no_swap", True) if isinstance(v, dict) else True
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "false", "no", "off")


PSI_GUARD_DEFAULTS = {"enabled": True, "raise": True, "full": 60.0, "seconds": 30.0, "cooldown_s": 300.0, "slice_frac": 0.9,
                      "stall_full": 15.0, "stall_min": 10.0, "stall_log_min": 10.0,
                      "host": True, "host_avail": 0.25, "host_stall": 10.0}


SESSION_UNITS = ("shoal-claude.slice", "openchamber.service")


def session_units() -> tuple[str, ...]:
    """`[jobs] session_units` in the host config: this user's systemd units that hold agent sessions and every command they
    run inline, which `resources watch` reads against their own memory limits (host_memory.Sessions). Default: the slice
    of the Claude daemons and the OpenChamber service; a unit that does not run here is skipped."""
    v = file_values().get("jobs") or {}
    v = v.get("session_units") if isinstance(v, dict) else None
    return tuple(str(x) for x in v if x) if isinstance(v, (list, tuple)) else SESSION_UNITS


def outside_gib() -> float:
    """`[jobs] outside_gib` in the host config: from this size an agent's command outside every job unit is put first in
    line for an out-of-memory killer and reported (host_memory.Outside). Default 8; 0 turns it off."""
    v = file_values().get("jobs") or {}
    v = v.get("outside_gib") if isinstance(v, dict) else None
    try:
        n = 8.0 if v is None or isinstance(v, bool) else float(v)
    except (TypeError, ValueError):
        return 8.0
    return n if 0 <= n < float("inf") else 8.0


def jobs_psi_guard() -> dict:
    """`[jobs] psi_guard*` in the host config: the jobs-slice memory guard `resources watch` runs (slice_guard.py).
    {"enabled": `psi_guard` (default true; false, 0, no or off turns it off), "raise": `psi_guard_raise` (whether it
    raises the own cap of a job throttled there when the slice and the host have room; default true), "full": `psi_guard_full` (the slice's
    `full` avg10 memory pressure, percent, default 60), "seconds": `psi_guard_seconds` (how long it must stay there,
    default 30), "cooldown_s": `psi_guard_cooldown_s` (at most one stop per this many seconds, default 300),
    "slice_frac": `psi_guard_slice_frac` (below this share of the slice's ceiling in effective use, that is
    memory.current less inactive file cache, pressure from a job at its own cap is told, not stopped; default 0.9,
    at most 1), "stall_full": `psi_guard_stall_full` (the host's `full` avg300
    memory pressure, percent, above which a job stalled at its own cap is stopped; default 15), "stall_min":
    `psi_guard_stall_min` (how long that pressure, the job's idle GPUs and its silent log must all hold, minutes;
    default 10), "stall_log_min": `psi_guard_stall_log_min` (how long the job's log must have been silent, minutes;
    default 10, the PSI window: a healthy CPU-offloaded job also reads near 0% GPU, so host pressure is what tells
    them apart, and a job with a long quiet phase should print a progress line every few minutes), "host": `host_guard` (the host rule,
    default true), "host_avail": `host_guard_avail_frac` (it needs MemAvailable below this share of RAM, default 0.25, at
    most 1) and "host_stall": `host_guard_stall_pct` (and every task stalled on memory for this percent of the time since
    the last tick, default 10)}. A value that is not a positive number keeps its default."""
    v = file_values().get("jobs") or {}
    v = v if isinstance(v, dict) else {}
    out = dict(PSI_GUARD_DEFAULTS)
    for key, name in (("enabled", "psi_guard"), ("raise", "psi_guard_raise"), ("host", "host_guard")):
        on = v.get(name, True)
        out[key] = on if isinstance(on, bool) else str(on).strip().lower() not in ("0", "false", "no", "off")
    for key, name in (("full", "psi_guard_full"), ("seconds", "psi_guard_seconds"),
                      ("cooldown_s", "psi_guard_cooldown_s"), ("slice_frac", "psi_guard_slice_frac"),
                      ("stall_full", "psi_guard_stall_full"), ("stall_min", "psi_guard_stall_min"),
                      ("stall_log_min", "psi_guard_stall_log_min"),
                      ("host_avail", "host_guard_avail_frac"), ("host_stall", "host_guard_stall_pct")):
        try:
            n = float(v[name])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < n < float("inf") and not isinstance(v[name], bool) and (key not in ("slice_frac", "host_avail") or n <= 1):
            out[key] = n
    return out


GPU_JOB_SLICE_FRAC = 0.6


def jobs_gpu_slice_frac() -> float:
    """`[jobs] gpu_job_slice_frac` in the host config: the largest share of the target host's shoal-jobs.slice
    MemoryHigh a job that asks for GPUs may declare (--memory-gib) or have shown (its last guard-stopped run's memory
    peak) before `job run` refuses it (jobs.gpu_share_refusal). A GPU job that big offloads model layers to CPU RAM,
    sits at its own cap with its GPUs idle and stalls the slice and the host. Default 0.6; a value that is not a
    number in (0, 1] keeps the default."""
    v = file_values().get("jobs") or {}
    v = v.get("gpu_job_slice_frac") if isinstance(v, dict) else None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return GPU_JOB_SLICE_FRAC
    return n if 0 < n <= 1 and not isinstance(v, bool) else GPU_JOB_SLICE_FRAC


GPU_WATCH_DEFAULTS = {"model_host": "",
                      "model": "opencode-go/muse-spark-1.3-contributor", "free_model": "opencode-go/muse-ember-1.1-free",
                      "free_fallbacks": [], "free_until": {"opencode-go/muse-ember-1.1-free": "2026-12-15"},
                      "paid_budget_usd_day": 0.5, "paid_budget_calls_day": 10, "model_calls_day": 8,
                      "role_msgs_day": 3, "wakes_day": 2, "model_min": 20.0, "wake_grace_min": 30.0,
                      "escalate_grace_min": 30.0, "recheck_min": 120.0, "plan_soon_min": 60.0,
                      "lead_min": 0.0, "timeout_s": 300.0}


def gpu_watch() -> dict:
    """`[gpu_watch]` in the host config (`shoal gpu-watch`, gpu_watch.py). `model`: the paid model its L2 evaluation
    uses until today's paid budget is spent (`paid_budget_usd_day` when the route reports cost, else
    `paid_budget_calls_day` calls), then `free_model` for the rest of the UTC day (and as the paid model's fallback). Before each free call the model
    is checked to be still free (matcher.free_replacement); `free_fallbacks` is the order a replacement is picked in
    and the models tried next, in the same evaluation, when the free model's call fails; `free_until` maps a model id to the date (YYYY-MM-DD) its free period ends (not free from 00:00Z that day).
    Caps per armed set per UTC day: `model_calls_day`, `role_msgs_day`, `wakes_day`. Ladder defaults (an armed set
    may override them): `model_min`, `wake_grace_min`, `escalate_grace_min`, `recheck_min`, `lead_min`
    (0: off; else the `--notify` lead is woken after that many idle minutes whatever the model said). `plan_soon_min`: a
    request waiting on this host for the idle GPUs that starts (or has waited) within this long makes them spoken for,
    a `none` with no model call. `model_host`: the pool host that makes the calls for a host without the model CLI.
    `timeout_s`: one model call. A value of the wrong type keeps its default."""
    v = file_values().get("gpu_watch") or {}
    v = v if isinstance(v, dict) else {}
    out = dict(GPU_WATCH_DEFAULTS)
    for key in ("model", "free_model", "model_host"):
        if isinstance(v.get(key), str) and v[key].strip():
            out[key] = v[key].strip()
    if isinstance(v.get("free_until"), dict):  # replaces the default map: removing an entry is how it is lifted
        out["free_until"] = {str(k): str(d) for k, d in v["free_until"].items()}
    if isinstance(v.get("free_fallbacks"), list):
        out["free_fallbacks"] = [str(m).strip() for m in v["free_fallbacks"] if str(m).strip()]
    for key, dflt in GPU_WATCH_DEFAULTS.items():
        n = v.get(key)
        if isinstance(dflt, (int, float)) and isinstance(n, (int, float)) and not isinstance(n, bool) \
                and 0 <= n < float("inf"):
            out[key] = type(dflt)(n)
    return out


class TestGuardError(RuntimeError):
    """Raised when a guarded test tries to write to a live user, harness, runtime or host-config path."""


_HARNESS_DOTDIRS = (".claude", ".codex", ".gemini", ".muse", ".opencode", ".openchamber", ".agents", ".nvm")
_HARNESS_DOTPREFIXES = (".claude-", ".codex-", ".gemini-", ".muse-")


def _real_home() -> str:
    h = env("TEST_REAL_HOME")
    if h:
        return h
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # noqa: BLE001 - fallback when passwd entry is absent
        return ""


def _canon(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))


def _within(target: str, root: str) -> bool:
    r = _canon(root)
    return target == r or target.startswith(r + os.sep)


def guard_write(path) -> None:
    """Under SHOAL_TEST_GUARD=1, refuse writes to the real home's config, state, cache, share, harness homes,
    the live runtime directory, the live /tmp/shoal-ui-<uid> fallback or the repository host config. Raises
    TestGuardError (not OSError, so callers ignoring OSError cannot swallow it). No-op when unset."""
    if env("TEST_GUARD").lower() not in ("1", "true", "yes"):
        return
    target = _canon(str(path))
    uid = os.getuid()
    real_home = _real_home()
    if real_home:
        rh = _canon(real_home)
        for sub in (".config", ".local/share", ".local/state", ".cache", ".claude.json"):
            p = os.path.join(rh, sub)
            if _within(target, p):
                raise TestGuardError(f"test guard refused write to {target} (protected: {p})")
        if target.startswith(rh + os.sep):
            seg = target[len(rh) + 1:].split(os.sep, 1)[0]
            if seg in _HARNESS_DOTDIRS or seg.startswith(_HARNESS_DOTPREFIXES):
                p = os.path.join(rh, seg)
                raise TestGuardError(f"test guard refused write to {target} (protected harness home: {p})")
    for p in (os.path.join(REPO_DIR, "config", "host.toml"),
              os.path.join(REPO_DIR, "config", "usage.env"),
              f"/run/user/{uid}",
              f"/tmp/shoal-ui-{uid}"):
        if _within(target, p):
            raise TestGuardError(f"test guard refused write to {target} (protected: {p})")
    for extra in env("TEST_PROTECTED").split(os.pathsep):
        if extra and _within(target, extra):
            raise TestGuardError(f"test guard refused write to {target} (protected: {extra})")


def summary() -> dict:
    """Every resolved setting (doctor prints it)."""
    return {"config_file": config_path() + ("" if os.path.isfile(config_path()) else " (absent)"),
            "data_root": data_root(), "ledger_dir": ledger_dir(), "ledger_repo": ledger_repo(),
            "tool_path": tool_path(), "lease_cmd": lease_cmd(), "default_repos": default_repos(),
            "cli": cli(), "psi_out": psi_out(), "worktree_root": worktree_root(), "ci_envs": sorted(ci_envs())}


if __name__ == "__main__":
    for k, v in summary().items():
        print(f"{k} = {v}")
