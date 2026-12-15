#!/bin/bash
# Cerid AI Beta — Packaged Desktop App Smoke
#
# Drives a real installed Cerid AI.app through first-run, over the Chrome
# DevTools Protocol (tests/beta/desktop/first-run.cdp.mjs). Opt-in only —
# it needs a macOS install of the app and the MCP of the stack BETA_TARGET
# names (lib/target.sh); it is not part of tests/beta/run.sh's default tiers
# or --full.
#
# Usage:
#   ./tests/beta/desktop-smoke.sh            # smoke the installed app
#   ./tests/beta/desktop-smoke.sh --reset    # also wipe this Mac's saved
#                                             # connection and setup-complete
#                                             # state first, to force the
#                                             # first-run flow
#
# $CERID_APP overrides the app bundle path (default: /Applications/Cerid AI.app).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
REPORTS_DIR="${CERID_SMOKE_REPORTS_DIR:-${SCRIPT_DIR}/reports}"
E2E_DIR="${CERID_SMOKE_E2E_DIR:-${SCRIPT_DIR}/e2e}"
# The CDP script writes its state file here too.
export CERID_SMOKE_REPORTS_DIR="$REPORTS_DIR"

usage() {
  cat <<'USAGE'
Usage: desktop-smoke.sh [--reset] [--help]

  --reset   Clear connection.json, secrets/ and Local Storage (where the
            cerid-desktop-setup-complete flag lives) in the run's own
            throwaway user-data dir, to force the first-run flow. The app is
            launched with CERID_DESKTOP_USER_DATA_DIR pointing at that dir,
            so this Mac's real Application Support data is never read or
            changed. Only acts on an app that is actually installed.
  --help    Show this message.

$CERID_APP overrides the app bundle path (default: /Applications/Cerid AI.app).
The app is also launched with CERID_DESKTOP_SERVER_URL=$CERID_MCP_BASE, so it
talks only to the stack BETA_TARGET names. It needs an app build that honours
CERID_DESKTOP_USER_DATA_DIR / CERID_DESKTOP_SERVER_URL; the CDP script aborts
with FAIL target-mismatch on one that does not.
USAGE
}

# Arguments are validated before anything else so a typo ("--rest") is rejected
# rather than silently running without the flag the operator meant to pass.
# This has to precede the app probe, or the only feedback on a machine without
# the app installed would be the launch failure.
RESET=false
for arg in "$@"; do
  case "$arg" in
    --reset) RESET=true ;;
    --help|-h) usage; exit 0 ;;
    *)
      echo "desktop-smoke: unknown argument '${arg}'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

mkdir -p "$REPORTS_DIR"

APP_PATH="${CERID_APP:-/Applications/Cerid AI.app}"
# PlistBuddy reports a missing plist on stdout, not stderr, so 2>/dev/null does
# not stop that text from being captured as the bundle's executable name. Only
# ask it when the plist is actually there; otherwise the failure message below
# reports a path with PlistBuddy's chatter embedded in it.
PLIST_PATH="${APP_PATH}/Contents/Info.plist"
BIN_NAME=""
if [[ -f "$PLIST_PATH" ]]; then
  BIN_NAME="$(/usr/libexec/PlistBuddy -c "Print :CFBundleExecutable" "$PLIST_PATH" 2>/dev/null | head -n 1)"
fi
[[ -n "$BIN_NAME" ]] || BIN_NAME="Cerid AI"
BIN_PATH="${APP_PATH}/Contents/MacOS/${BIN_NAME}"
PKILL_PATTERN="${APP_PATH}/Contents/MacOS/${BIN_NAME}"

if [[ ! -x "$BIN_PATH" ]]; then
  echo "FAIL launch — no executable at ${BIN_PATH}" >&2
  echo "  The packaged app is not installed at ${APP_PATH}." >&2
  echo "  Install it, or set \$CERID_APP to a built bundle. This smoke drives a" >&2
  echo "  packaged app only; it cannot run against a dev server." >&2
  exit 2
fi

# Same resolution as run.sh: env wins, fall back to the repo .env.
# A worktree has no .env of its own: fall back to the main checkout's.
_ENV_FILE="${REPO_ROOT}/.env"
if [ ! -f "$_ENV_FILE" ]; then
  _COMMON_GIT="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
  [ -n "$_COMMON_GIT" ] && _ENV_FILE="$(dirname "$_COMMON_GIT")/.env"
fi
CERID_API_KEY="${CERID_API_KEY:-$(grep -E '^CERID_API_KEY=' "$_ENV_FILE" 2>/dev/null | cut -d= -f2-)}"
export CERID_API_KEY

# The CDP script reaches the MCP over the host port of the stack BETA_TARGET
# names; it takes the URL from the environment rather than keeping its own.
# shellcheck source=lib/target.sh
source "${SCRIPT_DIR}/lib/target.sh" || exit 2
export CERID_MCP_BASE="${CERID_MCP_BASE:-$BETA_MCP_URL}"

# The CDP script needs playwright from tests/beta/e2e. Check it BEFORE anything
# is launched, so a missing install cannot leave an app running with nothing
# driving it.
if ! node -e 'require("node:module").createRequire(process.argv[1])("playwright")' "${E2E_DIR}/package.json" >/dev/null 2>&1; then
  echo "FAIL precheck — the 'playwright' package does not resolve from ${E2E_DIR}" >&2
  echo "  Install it:  (cd ${E2E_DIR} && npm install)" >&2
  echo "  Nothing was launched." >&2
  exit 2
fi

# The app runs against a throwaway userData dir and the named stack only. The
# real ~/Library/Application Support/cerid-desktop is never read or changed.
USER_DATA_DIR="$(mktemp -d "${TMPDIR:-/tmp}/cerid-desktop-smoke.XXXXXX")" || exit 2
export CERID_DESKTOP_USER_DATA_DIR="$USER_DATA_DIR"
export CERID_DESKTOP_SERVER_URL="$CERID_MCP_BASE"
LAUNCHED=false

if $RESET; then
  # Local Storage holds the renderer's cerid-desktop-setup-complete flag
  # (desktop-setup.tsx), independent of connection.json. The dir is fresh, so
  # this is normally a no-op; it acts on the throwaway dir and nothing else.
  echo "--reset: clearing connection.json, secrets/ and Local Storage in ${USER_DATA_DIR}"
  rm -f "${USER_DATA_DIR}/connection.json"
  rm -rf "${USER_DATA_DIR}/secrets"
  rm -rf "${USER_DATA_DIR}/Local Storage"
fi

quit_app() {
  pkill -f "$PKILL_PATTERN" 2>/dev/null || true
  for _ in $(seq 1 20); do
    pgrep -f "$PKILL_PATTERN" >/dev/null 2>&1 || return 0
    sleep 0.5
  done
  pkill -9 -f "$PKILL_PATTERN" 2>/dev/null || true
}

# Runs on every exit path: stop the app, delete any conversation the run
# created (API only, so it works even if the app never came back), then drop
# the throwaway user-data dir. A failing exit status is preserved.
on_exit() {
  local rc=$?
  trap - EXIT
  quit_app
  if $LAUNCHED; then
    node "${SCRIPT_DIR}/desktop/first-run.cdp.mjs" --stage=cleanup 2>&1 | tee -a "${RESULTS2:-${REPORTS_DIR}/desktop-smoke-cleanup.results}"
    [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
  fi
  [[ -n "${USER_DATA_DIR:-}" && -d "$USER_DATA_DIR" ]] && rm -rf "$USER_DATA_DIR"
  exit "$rc"
}
trap on_exit EXIT

launch_app() {
  local log="$1"
  LAUNCHED=true
  "$BIN_PATH" --remote-debugging-port=9222 > "$log" 2>&1 &
  disown
}

# Belt-and-suspenders: a stale instance from a previous run would already
# hold the debugging port and connection.json, which would make every
# check below observe the WRONG process. Never leave one running.
quit_app

echo ""
echo "╔══════════════════════════════════════════════╗"
echo "║   DESKTOP PACKAGED-APP SMOKE (CDP)           ║"
echo "╚══════════════════════════════════════════════╝"
echo "App:  ${APP_PATH}"
echo "Reset: ${RESET}"
echo ""

LOG1="${REPORTS_DIR}/desktop-smoke-launch1-$(date +%Y%m%d-%H%M%S).log"
RESULTS1="${REPORTS_DIR}/desktop-smoke-checks1.results"
echo "Launching (log: ${LOG1})..."
launch_app "$LOG1"

node "${SCRIPT_DIR}/desktop/first-run.cdp.mjs" --stage=initial 2>&1 | tee "$RESULTS1"
EXIT1=${PIPESTATUS[0]}

echo ""
echo "Quitting and relaunching for the relaunch check..."
quit_app

LOG2="${REPORTS_DIR}/desktop-smoke-launch2-$(date +%Y%m%d-%H%M%S).log"
RESULTS2="${REPORTS_DIR}/desktop-smoke-checks2.results"
launch_app "$LOG2"

node "${SCRIPT_DIR}/desktop/first-run.cdp.mjs" --stage=post-relaunch 2>&1 | tee "$RESULTS2"
EXIT2=${PIPESTATUS[0]}

quit_app

echo ""
PASS_COUNT=$(cat "$RESULTS1" "$RESULTS2" 2>/dev/null | grep -c '^PASS ' || true)
FAIL_COUNT=$(cat "$RESULTS1" "$RESULTS2" 2>/dev/null | grep -c '^FAIL ' || true)
SKIP_COUNT=$(cat "$RESULTS1" "$RESULTS2" 2>/dev/null | grep -c '^SKIP ' || true)
echo "Desktop smoke results: ${PASS_COUNT} passed, ${FAIL_COUNT} failed, ${SKIP_COUNT} skipped"

if [[ $EXIT1 -ne 0 || $EXIT2 -ne 0 ]]; then
  exit 1
fi
exit 0
