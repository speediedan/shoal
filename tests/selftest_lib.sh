# selftest_lib.sh: hermetic scratch setup shared by the selftests (sourced, not run).
#
# Every suite calls `shoal_test_setup "$S"` right after creating its scratch dir. It makes the
# run independent of this host and of the network:
#   - SHOAL_CONFIG points at a scratch host config, so the package's own config/host.toml
#     (data root, ledger clone, tool PATH, lease provider, cli) is never read;
#   - every other config variable is unset, so nothing leaks in from the caller's shell;
#   - WORK is a scratch git repository standing in for the spec's working dir;
#   - DOCS holds synthetic plan_state docs (with `## Current state` and `## grants-needed`),
#     written by shoal_doc, so no design-repo document is read;
#   - shoal_board_fixture writes a synthetic board and exports SHOAL_BOARD_FIXTURE, so no
#     board read reaches GitHub;
#   - SHOAL_FAKE_SESSIONS answers session-liveness probes without a harness CLI.
# `doctor`'s host preflight still calls `openchamber status` and `gh auth status` by design:
# probing those tools is what it is for (selftest_hermetic.sh lists them as justified).
# have_systemd says whether systemd --user job units can run here; sections that need them
# print `SKIP <reason>` otherwise (and always under SHOAL_TEST_NO_SYSTEMD=1).
# shoal_scratch_exit runs from each suite's EXIT trap: a passing run removes its scratch dir (thousands
# of files a run; /tmp is emptied at boot, and a few days of them stalled a boot for minutes), a failing
# one keeps it and prints its path. SHOAL_TEST_KEEP_SCRATCH=1 keeps it either way.

# shoal_scratch_exit RC DIR...: in an EXIT trap, as `trap 'shoal_scratch_exit $? "$S"' EXIT`
shoal_scratch_exit() {
  local rc=$1 d
  shift
  for d in "$@"; do
    [ -n "$d" ] && [ -d "$d" ] || continue
    if [ "$rc" = 0 ] && [ "${SHOAL_TEST_KEEP_SCRATCH:-0}" != 1 ]; then
      rm -rf "$d"
    else
      echo "selftest scratch kept (rc=$rc): $d" >&2
    fi
  done
}

shoal_test_setup() {
  local s=$1
  local v
  local real_home="${SHOAL_TEST_REAL_HOME:-$HOME}"
  if [ -z "${SHOAL_TEST_REAL_HOME:-}" ]; then
    local pw_home
    pw_home=$(python3 -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)' 2>/dev/null || true)
    [ -n "$pw_home" ] && real_home="$pw_home"
  fi
  export SHOAL_TEST_REAL_HOME="$real_home"
  # Keep user site-packages reachable (e.g. tomli on Python 3.10) before moving HOME.
  if [ -z "${PYTHONUSERBASE:-}" ]; then
    local py_ub
    py_ub=$(python3 -m site --user-base 2>/dev/null || true)
    [ -n "$py_ub" ] && export PYTHONUSERBASE="$py_ub"
  fi
  # Record live XDG, harness account and host config paths before redirecting them, so guard_write refuses them.
  local prot="${SHOAL_TEST_PROTECTED:-}" p
  for v in XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME XDG_RUNTIME_DIR CLAUDE_CONFIG_DIR CODEX_HOME SHOAL_CONFIG; do
    p="${!v:-}"
    case "$p" in
      ""|"$s"|"$s/"*) ;;
      *) prot="${prot:+$prot:}$p" ;;
    esac
  done
  [ -n "$prot" ] && export SHOAL_TEST_PROTECTED="$prot"
  unset CLAUDE_CONFIG_DIR CODEX_HOME
  for v in LEDGER_DIR LEDGER_REPO TOOL_PATH CLI LEASE_CMD PSI_OUT BOARD_FIXTURE SPEC CONFIG DATA_ROOT; do
    unset "SHOAL_$v"
  done
  unset GPU_LEASE_CMD
  mkdir -p "$s/home" "$s/xdg/config" "$s/xdg/data" "$s/xdg/state" "$s/xdg/cache" "$s/run"
  chmod 700 "$s/run"
  if [ ! -e "$s/home/.gitconfig" ]; then
    printf '[user]\n\tname = selftest\n\temail = selftest@example.invalid\n' > "$s/home/.gitconfig"
  fi
  export HOME="$s/home"
  export XDG_CONFIG_HOME="$s/xdg/config"
  export XDG_DATA_HOME="$s/xdg/data"
  export XDG_STATE_HOME="$s/xdg/state"
  export XDG_CACHE_HOME="$s/xdg/cache"
  export XDG_RUNTIME_DIR="$s/run"
  export SHOAL_TEST_GUARD=1
  # the harness that runs a suite must not leak into it: a Claude session id rebinds watchers, and a
  # systemd INVOCATION_ID changes how `claude` is launched; a Claude background job exports the away
  # summary setting a viewer sets itself, so the viewer's env_extra would read empty
  unset CLAUDE_CODE_SESSION_ID INVOCATION_ID CLAUDE_CODE_ENABLE_AWAY_SUMMARY
  # an operator often runs the suites (or `shoal upgrade`) from inside a terminal multiplexer pane:
  # nothing may reach the live herdr socket or another ledger clone from a selftest
  for v in $(env | sed -n 's/^\(HERDR_[A-Za-z0-9_]*\|ZELLIJ[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
  for v in UI_LEDGER_ROOTS HERDR_SESSION HERDR_BIN FAKE_OPENCODE_SERVER FAKE_OPENCHAMBER_API PRUNE_VERIFY_S; do unset "SHOAL_$v"; done
  # nothing may reach the live OpenChamber server (its HTTP API archives and deletes sessions): its instance files
  # are looked up under this data dir, which holds none
  export OPENCHAMBER_DATA_DIR="$s/no-openchamber"
  # nor the live herdr-core: a status asks it which roles have a card (a suite that wants one names its stub)
  unset HC_TERMINAL_ID
  export SHOAL_HC_BIN="$s/no-hc"
  mkdir -p "$s/data"
  printf 'data_root = "%s"\nledger_dir = "%s"\n' "$s/data" "$s/no-ledger-clone" > "$s/host.toml"
  export SHOAL_CONFIG="$s/host.toml"
  export SHOAL_DATA_ROOT="$s/data"
  export SHOAL_RESUME_SLOTS="$s/resume-slots"   # never the live watchers' slots
  # anything shoal spawns itself (the quorum re-arming a watcher) runs THIS checkout, never the live install
  export SHOAL_ROUTE_CACHE="$s/route-cache"   # never the live viewer's route cache
  # a job unit's shared memory slice file goes to scratch, never the user's systemd dir (no daemon-reload then)
  export SHOAL_SYSTEMD_USER_DIR="$s/systemd-user"
  export SHOAL_CLI="python3 $(cd "$(dirname "${BASH_SOURCE[0]}")/../shoal" && pwd)/cli.py"
  # never touch the real harness skill homes: upgrade syncs skills into these
  export SHOAL_SKILL_HOMES="$s/skillhomes/a:$s/skillhomes/b"; mkdir -p "$s/skillhomes/a" "$s/skillhomes/b"
  # session-liveness probes answer from an empty world (no harness knows the synthetic
  # session ids anyway), so no `claude agents` / `openchamber session status` call is made
  export SHOAL_FAKE_SESSIONS='{"claude": [], "opencode": {}}'
  # a launch whose harness CLI is missing fails at once here (it waits out an update on a real host: backends.harness_exe)
  export SHOAL_LAUNCH_WAIT_S=0
  unset SHOAL_CLAUDE_BIN
  WORK="$s/work"
  mkdir -p "$WORK"
  git init -q "$WORK"
  DOCS="$s/docs"
  mkdir -p "$DOCS"
}

# shoal_doc NAME: write a synthetic start doc for role NAME and print its path
shoal_doc() {
  local p="$DOCS/$1_plan_state.md"
  cat > "$p" <<EOF
# $1 live plan_state (selftest)

## Mission

Synthetic role \`$1\` for the shoal selftests.

## Current state

Written by the selftest; never read from a design repository.

## grants-needed

- Merge PRs in the selftest repository (scope: selftest; giver: the maintainer)
- None pending beyond the above

## Next

- nothing
EOF
  printf '%s\n' "$p"
}

# shoal_board_fixture PATH < JSON: write a synthetic board (a JSON list of items, board order)
shoal_board_fixture() {
  cat > "$1"
  export SHOAL_BOARD_FIXTURE="$1"
}

have_systemd() {
  [ "${SHOAL_TEST_NO_SYSTEMD:-0}" != 1 ] && systemctl --user show-environment >/dev/null 2>&1
}

skip_reason() {
  if [ "${SHOAL_TEST_NO_SYSTEMD:-0}" = 1 ]; then echo "SHOAL_TEST_NO_SYSTEMD=1"
  else echo "systemctl --user show-environment failed (no systemd --user session)"; fi
}
