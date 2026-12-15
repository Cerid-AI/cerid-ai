#!/bin/bash
# Contract tests for tests/beta/desktop-smoke.sh that need no packaged app.
#
# The smoke itself can only run on a Mac with Cerid AI.app installed, so the
# parts that are always testable — argument handling, the app-absent failure,
# and the ordering that keeps --reset from touching real state when the app is
# missing — are pinned here instead of being left to the one machine that can
# run the full smoke.
#
# Every case points $CERID_APP at a path that does not exist, so no case can
# launch the real app or take the CDP port.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SMOKE="${SCRIPT_DIR}/../desktop-smoke.sh"
ABSENT_APP="/nonexistent/Nope.app"

FAILURES=0
check() {
  local name="$1" cond="$2" detail="${3:-}"
  if [[ "$cond" == "true" ]]; then
    echo "PASS ${name}"
  else
    echo "FAIL ${name}${detail:+ — ${detail}}"
    FAILURES=$((FAILURES + 1))
  fi
}

# Removes one mktemp-created directory (always exists here, so no force flag).
drop_dir() { rm -r -- "$1"; }

# Each case gets a throwaway HOME so a regression in the --reset ordering
# deletes a temp file rather than this Mac's real connection.json.
new_home() {
  local h
  h="$(mktemp -d)"
  mkdir -p "${h}/Library/Application Support/cerid-desktop/secrets"
  echo '{"marker":"must-survive"}' > "${h}/Library/Application Support/cerid-desktop/connection.json"
  echo "$h"
}

# --- app absent: loud, non-zero, and never a green ---
H="$(new_home)"
OUT="$(HOME="$H" CERID_APP="$ABSENT_APP" bash "$SMOKE" 2>&1)"
RC=$?
check "absent-app-exit-nonzero" "$([[ $RC -ne 0 ]] && echo true || echo false)" "exit was ${RC}"
check "absent-app-no-pass-lines" "$(grep -q '^PASS ' <<<"$OUT" && echo false || echo true)" "printed a PASS while unable to run"
check "absent-app-names-path" "$(grep -q "$ABSENT_APP" <<<"$OUT" && echo true || echo false)" "message does not name the bundle it looked for"
# PlistBuddy chatters on stdout for a missing plist; that text must not end up
# inside the executable path the message reports.
check "absent-app-message-clean" "$(grep -qE "Will Create|Doesn't Exist" <<<"$OUT" && echo false || echo true)" "PlistBuddy noise leaked into the failure message"
drop_dir "$H"

# --- --help: usage, exit 0, no launch attempt ---
H="$(new_home)"
OUT="$(HOME="$H" CERID_APP="$ABSENT_APP" bash "$SMOKE" --help 2>&1)"
RC=$?
check "help-exit-zero" "$([[ $RC -eq 0 ]] && echo true || echo false)" "exit was ${RC}"
check "help-prints-usage" "$(grep -qi 'usage' <<<"$OUT" && echo true || echo false)" "no usage line"
check "help-does-not-probe-app" "$(grep -q 'FAIL launch' <<<"$OUT" && echo false || echo true)" "--help fell through to the app check"
drop_dir "$H"

# --- unknown argument: rejected, not silently ignored ---
H="$(new_home)"
OUT="$(HOME="$H" CERID_APP="$ABSENT_APP" bash "$SMOKE" --bogus-typo 2>&1)"
RC=$?
check "unknown-arg-exit-nonzero" "$([[ $RC -ne 0 ]] && echo true || echo false)" "exit was ${RC}"
check "unknown-arg-named" "$(grep -q -- '--bogus-typo' <<<"$OUT" && echo true || echo false)" "the rejected argument is not named"
# The absent app would exit non-zero on its own, so the exit code alone proves
# nothing here; the argument has to be rejected before the app is ever probed.
check "unknown-arg-rejected-before-app-probe" "$(grep -q 'FAIL launch' <<<"$OUT" && echo false || echo true)" "unknown argument fell through to the app check instead of being rejected"
drop_dir "$H"

# --- --reset must not touch state when the app is absent ---
H="$(new_home)"
HOME="$H" CERID_APP="$ABSENT_APP" bash "$SMOKE" --reset >/dev/null 2>&1
check "reset-guarded-by-app-check" \
  "$([[ -f "${H}/Library/Application Support/cerid-desktop/connection.json" ]] && echo true || echo false)" \
  "--reset deleted real state even though the app was missing"
drop_dir "$H"

# --- cases below use a FAKE app bundle (a script that records its environment
# and exits) and a stubbed `node`, so nothing real is launched and CDP port
# 9222 is never touched. The stub passes `node -e` (the playwright pre-check)
# through to the real node and only logs the CDP script invocations. ---
REAL_NODE="$(command -v node)"
SCRATCH="$(mktemp -d)"
FAKE_APP="${SCRATCH}/Fake.app"
mkdir -p "${FAKE_APP}/Contents/MacOS" "${SCRATCH}/bin" "${SCRATCH}/reports"
cat > "${FAKE_APP}/Contents/MacOS/Cerid AI" <<APP
#!/bin/bash
echo "launched userdata=\${CERID_DESKTOP_USER_DATA_DIR} server=\${CERID_DESKTOP_SERVER_URL}" >> "${SCRATCH}/app-launches.log"
[[ -n "\${CERID_DESKTOP_USER_DATA_DIR:-}" ]] && echo '{"seed":1}' > "\${CERID_DESKTOP_USER_DATA_DIR}/connection.json"
exit 0
APP
chmod +x "${FAKE_APP}/Contents/MacOS/Cerid AI"
cat > "${SCRATCH}/bin/node" <<STUB
#!/bin/bash
if [[ "\$1" == "-e" ]]; then exec "${REAL_NODE}" "\$@"; fi
echo "node \$* userdata=\${CERID_DESKTOP_USER_DATA_DIR} server=\${CERID_DESKTOP_SERVER_URL}" >> "${SCRATCH}/node-calls.log"
exit 0
STUB
chmod +x "${SCRATCH}/bin/node"
EMPTY_E2E="${SCRATCH}/empty-e2e"
mkdir -p "$EMPTY_E2E"
GOOD_E2E="${SCRATCH}/good-e2e"
mkdir -p "${GOOD_E2E}/node_modules/playwright"
echo '{"name":"e2e"}' > "${GOOD_E2E}/package.json"
echo 'module.exports = {}' > "${GOOD_E2E}/node_modules/playwright/index.js"

# --- playwright missing: exit non-zero, name the install command, launch nothing ---
H="$(new_home)"
OUT="$(HOME="$H" CERID_APP="$FAKE_APP" CERID_SMOKE_E2E_DIR="$EMPTY_E2E" CERID_SMOKE_REPORTS_DIR="${SCRATCH}/reports" \
  CERID_MCP_BASE="http://localhost:8898" bash "$SMOKE" --reset 2>&1)"
RC=$?
check "playwright-missing-exit-nonzero" "$([[ $RC -ne 0 ]] && echo true || echo false)" "exit was ${RC}"
check "playwright-missing-names-install" "$(grep -q 'npm install' <<<"$OUT" && grep -q 'playwright' <<<"$OUT" && echo true || echo false)" "message does not name the install command"
check "playwright-missing-launches-nothing" "$([[ ! -e "${SCRATCH}/app-launches.log" && ! -e "${SCRATCH}/node-calls.log" ]] && echo true || echo false)" "the app or the CDP script ran"
check "playwright-missing-reset-leaves-real-state" \
  "$([[ -f "${H}/Library/Application Support/cerid-desktop/connection.json" ]] && echo true || echo false)" \
  "--reset touched the real connection.json"
drop_dir "$H"

# --- full flow with stubs: --reset acts on the throwaway dir only ---
H="$(new_home)"
OUT="$(HOME="$H" PATH="${SCRATCH}/bin:${PATH}" CERID_APP="$FAKE_APP" CERID_SMOKE_E2E_DIR="$GOOD_E2E" \
  CERID_SMOKE_REPORTS_DIR="${SCRATCH}/reports" CERID_MCP_BASE="http://localhost:8898" bash "$SMOKE" --reset 2>&1)"
RC=$?
check "stubbed-run-exit-zero" "$([[ $RC -eq 0 ]] && echo true || echo false)" "exit was ${RC}: ${OUT}"
check "reset-leaves-real-connection-json" \
  "$([[ "$(cat "${H}/Library/Application Support/cerid-desktop/connection.json")" == '{"marker":"must-survive"}' ]] && echo true || echo false)" \
  "the real connection.json changed"
check "reset-leaves-real-secrets-dir" "$([[ -d "${H}/Library/Application Support/cerid-desktop/secrets" ]] && echo true || echo false)" "the real secrets dir was removed"
LAUNCH_LINE="$(head -n 1 "${SCRATCH}/app-launches.log" 2>/dev/null)"
UD="$(sed -n 's/.*userdata=\([^ ]*\) .*/\1/p' <<<"$LAUNCH_LINE")"
check "app-gets-throwaway-userdata" "$([[ -n "$UD" && "$UD" != "$H"* ]] && echo true || echo false)" "launch line: ${LAUNCH_LINE}"
check "app-gets-server-override" "$([[ "$LAUNCH_LINE" == *"server=http://localhost:8898" ]] && echo true || echo false)" "launch line: ${LAUNCH_LINE}"
check "throwaway-userdata-removed-on-exit" "$([[ -n "$UD" && ! -e "$UD" ]] && echo true || echo false)" "${UD} still exists"
check "cdp-script-gets-userdata-dir" "$(grep -q "stage=initial userdata=${UD} " "${SCRATCH}/node-calls.log" && echo true || echo false)" "$(cat "${SCRATCH}/node-calls.log" 2>/dev/null)"
check "cleanup-stage-runs-on-exit" "$(grep -q 'stage=cleanup' "${SCRATCH}/node-calls.log" && echo true || echo false)" "no --stage=cleanup invocation"
drop_dir "$H"
drop_dir "$SCRATCH"

echo ""
if [[ $FAILURES -gt 0 ]]; then
  echo "${FAILURES} check(s) failed"
  exit 1
fi
echo "all checks passed"
exit 0
