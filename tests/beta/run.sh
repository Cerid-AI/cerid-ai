#!/bin/bash
# Cerid AI Beta Test Harness — Main Orchestrator
#
# Usage:
#   ./tests/beta/run.sh                    # Run all tiers
#   ./tests/beta/run.sh --smoke            # Smoke only
#   ./tests/beta/run.sh --functional       # Smoke + Functional
#   ./tests/beta/run.sh --skip-browser     # Skip Playwright E2E
#   ./tests/beta/run.sh --auth             # Include multi-user auth tests
#   ./tests/beta/run.sh --skip-performance # Skip performance benchmarks
#   ./tests/beta/run.sh --eval             # Evaluation & efficacy suite only
#   ./tests/beta/run.sh --full             # All tiers + evaluation suite
#   ./tests/beta/run.sh --eval --browser   # Eval + browser E2E
#   ./tests/beta/run.sh --desktop          # Packaged-app first-run smoke
#                                           # only (opt-in; not part of
#                                           # --full — needs the app
#                                           # installed, see desktop-smoke.sh)
#   ./tests/beta/run.sh --help             # Variables, defaults, fail-closed
#
# Exit codes: 0 = all P0 pass, 1 = P0 failure, 2 = run error

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# Printed before target.sh is sourced, so a half-override already in the
# environment can still ask for help. The defaults come from a clean resolve
# of lib/target.sh; this file does not keep a port or a container name.
beta_print_help() {
  local src="$SCRIPT_DIR/lib/target.sh"
  cat <<'EOF'
Usage: ./tests/beta/run.sh [--smoke|--functional|--skip-browser|--skip-performance|--auth|--eval|--full|--browser|--desktop [--reset]]

The harness talks to one stack. lib/target.sh (and lib/target.py for the
tiers that run inside docker) resolve the variables below. A value left
unset, or set equal to the default for the selected BETA_TARGET, is not an
override: run.sh exports the resolved values and the tier scripts source the
resolver again.

Inputs:
  BETA_TARGET             live (default) or isolated
  BETA_CONTAINER_PREFIX   names mcp, neo4j, chroma and redis
                          (${PREFIX}-{service}${SUFFIX}). Default is the
                          personal stack's service prefix, printed below.
  BETA_WEB_PREFIX         web container is ${BETA_WEB_PREFIX}${SUFFIX}.
                          Default is the personal stack's web name, printed
                          below. It does not follow BETA_CONTAINER_PREFIX.
  BETA_WEB_CONTAINER      when set, replaces the web name above
  BETA_DOCKER_NETWORK     docker network the MCP container is on
  BETA_MCP_URL            host API base URL
  BETA_GUI_BASE           host GUI base URL. BETA_GUI_URL is an alias of it:
                          if only BETA_GUI_URL is set, it is the base; if
                          both are set, BETA_GUI_BASE wins and BETA_GUI_URL
                          is exported equal to it
  BETA_MCP_BASE           in-network MCP URL used by the docker tiers
  CERID_PORT_MCP          host MCP port (builds the default BETA_MCP_URL)
  CERID_PORT_GUI          host GUI port (builds the default BETA_GUI_BASE)
  CERID_PORT_NEO4J        host Neo4j port
  CERID_PORT_CHROMA       host Chroma port
  CERID_PORT_REDIS        host Redis port

Derived (not inputs): BETA_CONTAINER_SUFFIX, the four service container
names, BETA_CHROMA_URL, BETA_NEO4J_URL, BETA_START_HINT, COMPOSE_PROJECT_NAME
(isolated only), and BETA_ON_LIVE_STACK (1 only when no override is set).

Defaults, from a clean resolve:

EOF
  _beta_help_dump() {
    env -i PATH="$PATH" HOME="${HOME:-/tmp}" BETA_TARGET="$1" \
      bash --noprofile --norc -c '
        set -eu
        source "$1"
        _p() { printf "  %-24s %s\n" "$1" "$2"; }
        _p BETA_TARGET "$BETA_TARGET"
        _p BETA_CONTAINER_PREFIX "$BETA_CONTAINER_PREFIX"
        _p BETA_CONTAINER_SUFFIX "${BETA_CONTAINER_SUFFIX:-<empty>}"
        _p BETA_WEB_PREFIX "$BETA_WEB_PREFIX"
        _p BETA_WEB_CONTAINER "$BETA_WEB_CONTAINER"
        _p BETA_MCP_CONTAINER "$BETA_MCP_CONTAINER"
        _p BETA_NEO4J_CONTAINER "$BETA_NEO4J_CONTAINER"
        _p BETA_CHROMA_CONTAINER "$BETA_CHROMA_CONTAINER"
        _p BETA_REDIS_CONTAINER "$BETA_REDIS_CONTAINER"
        _p BETA_DOCKER_NETWORK "$BETA_DOCKER_NETWORK"
        _p BETA_MCP_PORT "$BETA_MCP_PORT"
        _p BETA_GUI_PORT "$BETA_GUI_PORT"
        _p BETA_NEO4J_PORT "$BETA_NEO4J_PORT"
        _p BETA_CHROMA_PORT "$BETA_CHROMA_PORT"
        _p BETA_REDIS_PORT "$BETA_REDIS_PORT"
        _p BETA_MCP_URL "$BETA_MCP_URL"
        _p BETA_GUI_BASE "$BETA_GUI_BASE"
        _p BETA_GUI_URL "$BETA_GUI_URL"
        _p BETA_CHROMA_URL "$BETA_CHROMA_URL"
        _p BETA_NEO4J_URL "$BETA_NEO4J_URL"
        _p BETA_MCP_BASE "$BETA_MCP_BASE"
        _p BETA_START_HINT "$BETA_START_HINT"
        _p BETA_ON_LIVE_STACK "$BETA_ON_LIVE_STACK"
        if [ -n "${COMPOSE_PROJECT_NAME:-}" ]; then
          _p COMPOSE_PROJECT_NAME "$COMPOSE_PROJECT_NAME"
        else
          _p COMPOSE_PROJECT_NAME "(unset)"
        fi
      ' _ "$src"
  }
  echo "live:"
  _beta_help_dump live
  echo "isolated:"
  _beta_help_dump isolated
  cat <<'EOF'

Fail-closed: if any override is set and a resolved host URL is still a live
origin (the personal stack's MCP or GUI port, on localhost or 127.0.0.1), or
a resolved container name is still a live container, or BETA_DOCKER_NETWORK
is still the live network, the harness stops and names each variable and the
value that would reach the live stack. BETA_MCP_BASE's default host is an
alias every overlay publishes on its own bridge. That alias is allowed when
BETA_DOCKER_NETWORK is not the live network, and it is refused when an
override leaves the network on the live one.

BETA_ON_LIVE_STACK is 1 only for the pure live defaults. smoke.sh runs
scripts/validate-env.sh only then, because that script probes the live stack
by its own names.

See tests/beta/README.md.
EOF
}

for arg in "$@"; do
  case "$arg" in
    --help|-h)
      beta_print_help
      exit 0
      ;;
  esac
done

source "${SCRIPT_DIR}/lib/report.sh"
# Which stack: BETA_TARGET=live (default) or isolated. Every URL, network and
# container name below comes from here; the tiers that run inside docker get
# the same answer through lib/target.py.
# shellcheck source=lib/target.sh
source "${SCRIPT_DIR}/lib/target.sh" || exit 2

# Auth: the MCP enforces X-API-Key on /api routes. Resolve the key from the
# environment, falling back to the repo .env, and forward it into the Docker
# test containers below (conftest.py reads CERID_API_KEY → sets X-API-Key).
# Backward-compatible: an empty key leaves tests running unauthenticated.
# A worktree has no .env of its own: fall back to the main checkout's.
_ENV_FILE="${REPO_ROOT}/.env"
if [ ! -f "$_ENV_FILE" ]; then
  _COMMON_GIT="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
  [ -n "$_COMMON_GIT" ] && _ENV_FILE="$(dirname "$_COMMON_GIT")/.env"
fi
CERID_API_KEY="${CERID_API_KEY:-$(grep -E '^CERID_API_KEY=' "$_ENV_FILE" 2>/dev/null | cut -d= -f2-)}"
export CERID_API_KEY

# Parse flags
RUN_SMOKE=true
RUN_FUNCTIONAL=true
RUN_INTEGRATION=true
RUN_PERFORMANCE=true
RUN_SECURITY=true
RUN_BROWSER=true
RUN_AUTH=false
RUN_EVAL=false
RUN_DESKTOP=false
DESKTOP_ARGS=()
STOP_AFTER=""

for arg in "$@"; do
  case "$arg" in
    --smoke) STOP_AFTER="smoke" ;;
    --functional) STOP_AFTER="functional" ;;
    --skip-browser) RUN_BROWSER=false ;;
    --skip-performance) RUN_PERFORMANCE=false ;;
    --auth) RUN_AUTH=true ;;
    --eval) RUN_EVAL=true; RUN_SMOKE=false; RUN_FUNCTIONAL=false; RUN_INTEGRATION=false; RUN_PERFORMANCE=false; RUN_SECURITY=false; RUN_BROWSER=false ;;
    --full) RUN_EVAL=true ;;
    --browser) RUN_BROWSER=true ;;
    --desktop) RUN_DESKTOP=true ;;
    --reset) DESKTOP_ARGS+=("--reset") ;;
  esac
done

# Opt-in and standalone: the packaged desktop app is a different target
# entirely (a macOS install, not the Docker stack), so it never combines
# with the other tiers — see tests/beta/desktop-smoke.sh.
if $RUN_DESKTOP; then
  exec bash "${SCRIPT_DIR}/desktop-smoke.sh" "${DESKTOP_ARGS[@]}"
fi

# ─────────────────────────────────────────────────
# Docker-network resolution + MCP reachability (shared by container tiers)
# ─────────────────────────────────────────────────
# The MCP container runs on BETA_DOCKER_NETWORK (live: the personal stack's
# bridge; isolated: the sandbox's own bridge). Resolve that name from
# the running container instead of guessing — a wrong network makes every
# in-container test fail with ConnectError ("Name or service not known"),
# which reads as a mass test failure when it is really ONE infra problem. So we
# resolve, then probe /health once up front, and skip the whole tier with a
# single clear message rather than emitting N identical per-case connection
# errors (the 2026-07-08 eval run's "65 failures" were exactly this).
resolve_mcp_network() {
  docker inspect "$BETA_MCP_CONTAINER" \
    --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}' 2>/dev/null \
    | grep -m1 -F "$BETA_DOCKER_NETWORK"
}

mcp_reachable() {  # $1 = docker network name
  docker run --rm --network "$1" python:3.11-slim \
    python -c "import urllib.request; urllib.request.urlopen('${BETA_MCP_BASE}/health/ping', timeout=10)" \
    >/dev/null 2>&1
}

# Echo the resolved network on success; on failure print the reason to stderr
# and return 1. Callers: DOCKER_NETWORK=$(mcp_network_or_skip 2>err) || skip.
mcp_network_or_skip() {
  local net
  net=$(resolve_mcp_network)
  if [[ -z "$net" ]]; then
    echo "${BETA_MCP_CONTAINER} container not found on ${BETA_DOCKER_NETWORK} — is the ${BETA_TARGET} stack up? (docker ps | grep ${BETA_MCP_CONTAINER})" >&2
    return 1
  fi
  if ! mcp_reachable "$net"; then
    echo "${BETA_MCP_BASE}/health/ping unreachable on network '$net' — stack unhealthy or misattached network." >&2
    return 1
  fi
  echo "$net"
}

# Ensure reports directory exists
mkdir -p "${SCRIPT_DIR}/reports"

# Clean old results files
rm -f "${SCRIPT_DIR}/reports/"*.results

echo ""
echo "╔══════════════════════════════════════════════╗"
echo "║   CERID AI — BETA TEST HARNESS v1.0.0       ║"
echo "╚══════════════════════════════════════════════╝"
echo ""

# Initialize report (report_init runs in subshell via $(), so re-set globals)
REPORT=$(report_init)
REPORT_FILE="$REPORT"
REPORT_DIR="$(dirname "$REPORT_FILE")"
echo "Report: ${REPORT}"
echo ""

OVERALL_EXIT=0

# Resolve the MCP docker network + verify reachability up front (informational).
# Each container tier (functional / integration / eval) RE-probes right before
# it runs via mcp_network_or_skip — the tiers run over many minutes and the MCP
# can restart under load mid-run (observed 2026-07-08: RestartCount=2 during a
# --full run), so a stale up-front check would let a tier fire 65 per-case
# ConnectErrors against a down MCP. Re-probing per tier turns that into ONE
# clean skip. Host-side tiers (smoke / performance / security / e2e) hit
# localhost and don't need it.
MCP_NET=""
MCP_NET_ERR=""
if MCP_NET=$(mcp_network_or_skip 2>/tmp/cerid-beta-neterr); then
  echo "MCP network: ${MCP_NET} (${BETA_MCP_BASE} reachable)"
else
  MCP_NET_ERR=$(cat /tmp/cerid-beta-neterr 2>/dev/null)
  MCP_NET=""
  echo "⛔ ${MCP_NET_ERR}"
fi
echo ""

# Emit a skip section for a container tier when the MCP is unreachable.
# $1 = report section title, $2 = short tier name for the issue id.
skip_tier_mcp_unreachable() {
  report_section "$1"
  report_text "\n> **MCP unreachable — ${2} tier skipped:** ${MCP_NET_ERR:-docker/stack unavailable}\n"
  report_issue "critical" "MCP unreachable (${2})" "infrastructure" "INFRA-NET" "infra" \
    "Bring up the ${BETA_TARGET} stack (${BETA_START_HINT}), then rerun" \
    "${BETA_MCP_BASE} reachable on ${BETA_DOCKER_NETWORK}" "${MCP_NET_ERR:-unavailable}"
  OVERALL_EXIT=1
}

# ─────────────────────────────────────────────────
# TIER 1: SMOKE TESTS
# ─────────────────────────────────────────────────
if $RUN_SMOKE; then
  cd "$REPO_ROOT"
  bash "${SCRIPT_DIR}/smoke.sh"
  SMOKE_EXIT=$?

  report_section "Smoke Tests (P0)"
  report_append_results "${SCRIPT_DIR}/reports/smoke.results"

  # Log issues for failures
  while IFS='|' read -r status id name duration notes; do
    if [[ "$status" == "FAIL" ]]; then
      report_issue "critical" "$name failed" "infrastructure" "$id" "infra" \
        "Run smoke test $id" "PASS" "$notes"
    fi
  done < "${SCRIPT_DIR}/reports/smoke.results"

  if [[ $SMOKE_EXIT -ne 0 ]]; then
    echo ""
    echo "⛔ Smoke tests FAILED — aborting remaining tiers."
    report_text "\n> **Smoke tests failed. Remaining tiers were not executed.**\n"
    report_finalize
    exit 1
  fi

  [[ "$STOP_AFTER" == "smoke" ]] && { report_finalize; exit 0; }
fi

# The in-container pytest resolves the target again. Forward every input the
# resolver reads so a sandbox override is the same config on both sides of
# the docker boundary. A blank CERID_PORT_* is not an override; omit it.
beta_docker_env() {
  BETA_DOCKER_ENV=(
    -e CERID_API_KEY
    -e BETA_TARGET
    -e BETA_MCP_BASE
    -e BETA_MCP_URL
    -e BETA_GUI_BASE
    -e BETA_GUI_URL
    -e BETA_CONTAINER_PREFIX
    -e BETA_WEB_PREFIX
    -e BETA_WEB_CONTAINER
    -e BETA_DOCKER_NETWORK
  )
  if [ -n "${CERID_PORT_MCP:-}" ]; then BETA_DOCKER_ENV+=(-e CERID_PORT_MCP); fi
  if [ -n "${CERID_PORT_GUI:-}" ]; then BETA_DOCKER_ENV+=(-e CERID_PORT_GUI); fi
  if [ -n "${CERID_PORT_NEO4J:-}" ]; then BETA_DOCKER_ENV+=(-e CERID_PORT_NEO4J); fi
  if [ -n "${CERID_PORT_CHROMA:-}" ]; then BETA_DOCKER_ENV+=(-e CERID_PORT_CHROMA); fi
  if [ -n "${CERID_PORT_REDIS:-}" ]; then BETA_DOCKER_ENV+=(-e CERID_PORT_REDIS); fi
}

# ─────────────────────────────────────────────────
# TIER 2: FUNCTIONAL API TESTS
# ─────────────────────────────────────────────────
if $RUN_FUNCTIONAL && DOCKER_NETWORK=$(mcp_network_or_skip 2>/tmp/cerid-beta-neterr); then
  echo ""
  echo "╔══════════════════════════════════════╗"
  echo "║   FUNCTIONAL API TESTS               ║"
  echo "╚══════════════════════════════════════╝"
  echo ""

  # Run functional tests in Docker
  FUNC_AUTH_FLAG=""
  if $RUN_AUTH; then
    FUNC_AUTH_FLAG="functional_auth.py"
  fi

  beta_docker_env
  docker run --rm --network "$DOCKER_NETWORK" \
    "${BETA_DOCKER_ENV[@]}" \
    -v "${SCRIPT_DIR}:/tests" -w /tests \
    python:3.11-slim bash -c "
      pip install -q httpx pytest 2>/dev/null
      python -m pytest functional.py ${FUNC_AUTH_FLAG} -v --tb=short \
        --junitxml=reports/functional.xml 2>&1
    "
  FUNC_EXIT=$?

  # Convert junit XML to results format if possible
  report_section "Functional API Tests"
  if [[ -f "${SCRIPT_DIR}/reports/functional.xml" ]]; then
    # Parse junit XML for pass/fail counts
    python3 -c "
import xml.etree.ElementTree as ET
import sys
tree = ET.parse('${SCRIPT_DIR}/reports/functional.xml')
root = tree.getroot()
for suite in root.iter('testsuite'):
    pass
for tc in root.iter('testcase'):
    name = tc.get('name', 'unknown')
    time_val = tc.get('time', '0')
    failure = tc.find('failure')
    skip = tc.find('skipped')
    tid = name.replace('test_', '').upper().replace('_', '-', 1).split('-')[0] + '-' + name.replace('test_', '').upper().replace('_', '-', 1).split('-')[1] if '-' in name.replace('test_', '').upper().replace('_', '-', 1) else name
    if failure is not None:
        msg = (failure.get('message', '') or '')[:80]
        print(f'FAIL|{tid}|{name}|{time_val}s|{msg}')
    elif skip is not None:
        print(f'SKIP|{tid}|{name}|{time_val}s|skipped')
    else:
        print(f'PASS|{tid}|{name}|{time_val}s|')
" > "${SCRIPT_DIR}/reports/functional.results" 2>/dev/null || true
    report_append_results "${SCRIPT_DIR}/reports/functional.results"
  fi

  # Log functional failures as issues
  if [[ -f "${SCRIPT_DIR}/reports/functional.results" ]]; then
    while IFS='|' read -r status id name duration notes; do
      if [[ "$status" == "FAIL" ]]; then
        # Determine severity by test ID prefix
        severity="high"
        echo "$name" | grep -qE "f0[0-9]|f1[0-9]" && severity="critical"
        report_issue "$severity" "$name failed" "functionality" "$id" "backend" \
          "Run functional test $name" "PASS" "${notes:-Test failed}"
      fi
    done < "${SCRIPT_DIR}/reports/functional.results"
  fi

  if [[ $FUNC_EXIT -ne 0 ]]; then
    OVERALL_EXIT=1
    echo ""
    echo "⚠️  Some functional tests failed."
  fi

  [[ "$STOP_AFTER" == "functional" ]] && { report_finalize; exit $OVERALL_EXIT; }
elif $RUN_FUNCTIONAL; then
  MCP_NET_ERR=$(cat /tmp/cerid-beta-neterr 2>/dev/null)
  skip_tier_mcp_unreachable "Functional API Tests" "functional"
  [[ "$STOP_AFTER" == "functional" ]] && { report_finalize; exit $OVERALL_EXIT; }
fi

# ─────────────────────────────────────────────────
# TIER 3: INTEGRATION TESTS
# ─────────────────────────────────────────────────
if $RUN_INTEGRATION && DOCKER_NETWORK=$(mcp_network_or_skip 2>/tmp/cerid-beta-neterr); then
  echo ""
  echo "╔══════════════════════════════════════╗"
  echo "║   INTEGRATION TESTS                  ║"
  echo "╚══════════════════════════════════════╝"
  echo ""

  beta_docker_env
  docker run --rm --network "$DOCKER_NETWORK" \
    "${BETA_DOCKER_ENV[@]}" \
    -v "${SCRIPT_DIR}:/tests" -w /tests \
    python:3.11-slim bash -c "
      pip install -q httpx pytest 2>/dev/null
      python -m pytest integration.py -v --tb=short \
        --junitxml=reports/integration.xml 2>&1
    "
  INT_EXIT=$?

  report_section "Integration Tests"
  if [[ -f "${SCRIPT_DIR}/reports/integration.xml" ]]; then
    python3 -c "
import xml.etree.ElementTree as ET
tree = ET.parse('${SCRIPT_DIR}/reports/integration.xml')
root = tree.getroot()
for tc in root.iter('testcase'):
    name = tc.get('name', 'unknown')
    time_val = tc.get('time', '0')
    failure = tc.find('failure')
    skip = tc.find('skipped')
    tid = name.replace('test_', '').upper().replace('_', '-', 1).split('-')[0] + '-' + name.replace('test_', '').upper().replace('_', '-', 1).split('-')[1] if '-' in name.replace('test_', '').upper().replace('_', '-', 1) else name
    if failure is not None:
        msg = (failure.get('message', '') or '')[:80]
        print(f'FAIL|{tid}|{name}|{time_val}s|{msg}')
    elif skip is not None:
        print(f'SKIP|{tid}|{name}|{time_val}s|skipped')
    else:
        print(f'PASS|{tid}|{name}|{time_val}s|')
" > "${SCRIPT_DIR}/reports/integration.results" 2>/dev/null || true
    report_append_results "${SCRIPT_DIR}/reports/integration.results"
  fi

  if [[ -f "${SCRIPT_DIR}/reports/integration.results" ]]; then
    while IFS='|' read -r status id name duration notes; do
      if [[ "$status" == "FAIL" ]]; then
        report_issue "high" "$name failed" "integration" "$id" "integration" \
          "Run integration test $name" "PASS" "${notes:-Test failed}"
      fi
    done < "${SCRIPT_DIR}/reports/integration.results"
  fi

  [[ $INT_EXIT -ne 0 ]] && OVERALL_EXIT=1
elif $RUN_INTEGRATION; then
  MCP_NET_ERR=$(cat /tmp/cerid-beta-neterr 2>/dev/null)
  skip_tier_mcp_unreachable "Integration Tests" "integration"
fi

# ─────────────────────────────────────────────────
# TIER 4: PERFORMANCE TESTS
# ─────────────────────────────────────────────────
if $RUN_PERFORMANCE; then
  echo ""
  cd "$REPO_ROOT"
  bash "${SCRIPT_DIR}/performance.sh"
  PERF_EXIT=$?
  # Folded into the overall verdict like INT_EXIT and EVAL_EXIT are. Captured
  # but never folded, this tier could fail while `run.sh --full` exited 0 —
  # and the GA checklist gates on exactly that command's exit status.
  [[ $PERF_EXIT -ne 0 ]] && OVERALL_EXIT=1

  report_section "Performance Tests"
  [[ -f "${SCRIPT_DIR}/reports/performance.results" ]] && \
    report_append_results "${SCRIPT_DIR}/reports/performance.results"

  if [[ -f "${SCRIPT_DIR}/reports/performance.results" ]]; then
    while IFS='|' read -r status id name duration notes; do
      if [[ "$status" == "FAIL" ]]; then
        report_issue "medium" "$name exceeded threshold" "performance" "$id" "backend" \
          "Run performance benchmark $id" "Within threshold" "${notes:-Exceeded latency threshold}"
      fi
    done < "${SCRIPT_DIR}/reports/performance.results"
  fi
fi

# ─────────────────────────────────────────────────
# TIER 5: SECURITY TESTS
# ─────────────────────────────────────────────────
if $RUN_SECURITY; then
  echo ""
  cd "$REPO_ROOT"
  bash "${SCRIPT_DIR}/security.sh"
  SEC_EXIT=$?
  # Same: a failing SECURITY tier must not report green. See PERF_EXIT above.
  [[ $SEC_EXIT -ne 0 ]] && OVERALL_EXIT=1

  report_section "Security Tests"
  [[ -f "${SCRIPT_DIR}/reports/security.results" ]] && \
    report_append_results "${SCRIPT_DIR}/reports/security.results"

  if [[ -f "${SCRIPT_DIR}/reports/security.results" ]]; then
    while IFS='|' read -r status id name duration notes; do
      if [[ "$status" == "FAIL" ]]; then
        report_issue "high" "$name" "security" "$id" "infra" \
          "Run security check $id" "Secure" "${notes:-Security check failed}"
      fi
    done < "${SCRIPT_DIR}/reports/security.results"
  fi
fi

# ─────────────────────────────────────────────────
# TIER 6: BROWSER E2E (Playwright — E-01 through E-10)
# ─────────────────────────────────────────────────
if $RUN_BROWSER; then
  report_section "Browser E2E Tests"

  E2E_DIR="${SCRIPT_DIR}/e2e"
  if [[ ! -f "${E2E_DIR}/playwright.config.ts" ]]; then
    report_text "\n> Playwright config not found at ${E2E_DIR}/playwright.config.ts — tier skipped.\n"
  else
    # Install Playwright + browsers on first run; subsequent invocations
    # are a no-op once node_modules is populated.
    if [[ ! -d "${E2E_DIR}/node_modules" ]]; then
      report_text "\n> Installing Playwright + Chromium (first run only)...\n"
      (cd "${E2E_DIR}" && npm install --silent && npx playwright install chromium --with-deps 2>&1 | tail -3)
    fi

    mkdir -p "${SCRIPT_DIR}/reports"
    # Use the reporters declared in playwright.config.ts (list + junit→
    # ../reports/e2e.xml + html). Passing --reporter here overrides the config
    # and drops the junit outputFile, leaving the report's E2E table empty.
    # The specs drive the target's GUI; playwright.config.ts reads this URL.
    CERID_WEB_URL="${CERID_WEB_URL:-$BETA_GUI_URL}" \
      bash -c "cd '${E2E_DIR}' && npx playwright test 2>&1"
    E2E_EXIT=$?

    if [[ -f "${SCRIPT_DIR}/reports/e2e.xml" ]]; then
      python3 -c "
import xml.etree.ElementTree as ET
tree = ET.parse('${SCRIPT_DIR}/reports/e2e.xml')
root = tree.getroot()
for tc in root.iter('testcase'):
    name = tc.get('name', 'unknown').replace('|', ' ')
    time_val = tc.get('time', '0')
    failure = tc.find('failure')
    error = tc.find('error')
    skip = tc.find('skipped')
    if failure is not None or error is not None:
        msg = ((failure or error).get('message', '') or '')[:80]
        print(f'FAIL|E2E|{name}|{time_val}s|{msg}')
    elif skip is not None:
        print(f'SKIP|E2E|{name}|{time_val}s|skipped')
    else:
        print(f'PASS|E2E|{name}|{time_val}s|')
" > "${SCRIPT_DIR}/reports/e2e.results" 2>/dev/null || true
      report_append_results "${SCRIPT_DIR}/reports/e2e.results"
    fi

    if [[ "${E2E_EXIT:-0}" -ne 0 ]]; then
      # The e2e tier counts toward GO/NO-GO — a green API surface with a red
      # browser surface is not a passing run (V1 Task 6.1: "50/50 GO" was
      # printed on 2026-06-28 while e2e failed 6/17).
      OVERALL_EXIT=1
      report_issue "high" "playwright_e2e" "browser_e2e" "E-XX" "infra" \
        "Investigate failing E2E test(s) in tests/beta/reports/e2e-html/" \
        "All E-01..E-17 pass" \
        "Playwright reported failures — open the HTML report or rerun with --headed."
    fi
  fi
fi

# ─────────────────────────────────────────────────
# TIER 7: EVALUATION & EFFICACY SUITE
# ─────────────────────────────────────────────────
if ${RUN_EVAL:-false} && DOCKER_NETWORK=$(mcp_network_or_skip 2>/tmp/cerid-beta-neterr); then
  echo ""
  echo "╔══════════════════════════════════════╗"
  echo "║   EVALUATION & EFFICACY SUITE        ║"
  echo "╚══════════════════════════════════════╝"
  echo ""

  mkdir -p "${SCRIPT_DIR}/eval/reports"
  EVAL_EXIT=0
  # Entity-extraction recall runs inside the MCP container: it needs the
  # production extractor and the configured local model, which the slim
  # pytest container cannot import.
  # The runner probes the inference server first and exits 0 with a
  # "recall SKIPPED" line when it is loaded or unreachable: nothing was
  # measured, so the tier neither fails nor reports the floor as met.
  if docker exec -e CERID_LIVE_EXTRACTION_EVAL=1 "$BETA_MCP_CONTAINER" python -m tests.eval.entity_recall_runner \
      > "${SCRIPT_DIR}/eval/reports/entity-recall.log" 2>&1; then
    if recall_skip=$(grep -F "recall SKIPPED" "${SCRIPT_DIR}/eval/reports/entity-recall.log"); then
      report_text "\n> Entity-extraction recall: NOT MEASURED — ${recall_skip#recall SKIPPED: }\n"
    else
      report_text "\n> Entity-extraction recall: all annotated fixtures at or above the floor (best-of-3; see eval/reports/entity-recall.log for spread).\n"
    fi
  else
    recall_actual=$(grep -F "[FAIL]" "${SCRIPT_DIR}/eval/reports/entity-recall.log" | paste -sd '; ' -)
    [[ -z "$recall_actual" ]] && recall_actual="entity_recall_runner exited non-zero; see eval/reports/entity-recall.log"
    report_issue "medium" "entity_recall" "eval" "EV-RECALL" "quality" \
      "Entity-extraction recall below floor or forbidden junk extracted; see eval/reports/entity-recall.log" \
      "every annotated fixture at or above RECALL_FLOOR with no forbidden hits" \
      "$recall_actual"
    EVAL_EXIT=1
  fi

  # --reruns 1: absorb seed/cleanup boundary flakes from neighboring cases
  # (same convention as the e2e tier's retries:1 — verified 2026-07-10:
  # V-05 passes 4/4 isolated, ~20% flaky only mid-tier under concurrent
  # seeding churn). Systematic failures still fail: a rerun under the
  # same defect fails again.
  beta_docker_env
  docker run --rm --network "$DOCKER_NETWORK" \
    "${BETA_DOCKER_ENV[@]}" \
    -v "${SCRIPT_DIR}:/tests" -w /tests \
    python:3.11-slim bash -c "
      pip install -q httpx pytest 'pytest-asyncio>=0.23' pytest-rerunfailures 2>/dev/null
      cd eval && python -m pytest . -v --tb=short -rP \
        --reruns 1 --reruns-delay 5 \
        --junitxml=reports/eval.xml 2>&1
    "
  PYTEST_EXIT=$?
  # Both halves count: assigning $? to EVAL_EXIT here would overwrite the recall
  # result, and a recall failure beside a green pytest run would pass the tier.
  [[ $PYTEST_EXIT -ne 0 ]] && EVAL_EXIT=1

  report_section "Evaluation & Efficacy Suite"
  if [[ -f "${SCRIPT_DIR}/eval/reports/eval.xml" ]]; then
    python3 -c "
import xml.etree.ElementTree as ET
tree = ET.parse('${SCRIPT_DIR}/eval/reports/eval.xml')
root = tree.getroot()
for tc in root.iter('testcase'):
    name = tc.get('name', 'unknown')
    time_val = tc.get('time', '0')
    failure = tc.find('failure')
    error = tc.find('error')  # collection/import errors — must NOT score as PASS
    skip = tc.find('skipped')
    if failure is not None or error is not None:
        node = failure if failure is not None else error
        msg = (node.get('message', '') or '')[:80]
        print(f'FAIL|EVAL|{name}|{time_val}s|{msg}')
    elif skip is not None:
        print(f'SKIP|EVAL|{name}|{time_val}s|skipped')
    else:
        print(f'PASS|EVAL|{name}|{time_val}s|')
" > "${SCRIPT_DIR}/eval/reports/eval.results" 2>/dev/null || true
    report_append_results "${SCRIPT_DIR}/eval/reports/eval.results"
  fi

  # Generate structured markdown report
  EVAL_REPORT="${SCRIPT_DIR}/eval/reports/eval-report-$(date +%Y%m%d-%H%M%S).md"
  python3 -c "
import xml.etree.ElementTree as ET, sys, os
from datetime import datetime

xml_path = '${SCRIPT_DIR}/eval/reports/eval.xml'
if not os.path.exists(xml_path):
    sys.exit(0)
tree = ET.parse(xml_path)
root = tree.getroot()

ts = root.get('timestamp', datetime.now().isoformat())
total = int(root.get('tests', 0))
failures = int(root.get('failures', 0))
errors = int(root.get('errors', 0))
skipped = int(root.get('skips', root.get('skip', '0')))
passed = total - failures - errors - skipped

tiers = {'verification_efficacy': [], 'rag_benchmark': [], 'routing_validation': []}
for tc in root.iter('testcase'):
    name = tc.get('name', '')
    classname = tc.get('classname', '')
    time_val = tc.get('time', '0')
    fail = tc.find('failure')
    skip = tc.find('skipped')
    status = 'FAIL' if fail is not None else ('SKIP' if skip is not None else 'PASS')
    detail = (fail.get('message','') if fail is not None else '')[:120]
    matched = False
    for tier_key in tiers:
        if tier_key in classname:
            tiers[tier_key].append((name, status, time_val, detail))
            matched = True
            break
    if not matched:
        tiers.setdefault('other', []).append((name, status, time_val, detail))

verdict = 'GO' if failures == 0 and errors == 0 else ('GO WITH CAVEATS' if failures <= 3 else 'NO-GO')
lines = ['# Evaluation & Efficacy Report', '', '**Date:** ' + ts, '**Verdict:** ' + verdict, '',
         '## Summary', '', '| Metric | Value |', '|--------|-------|',
         '| Total | ' + str(total) + ' |', '| Passed | ' + str(passed) + ' |',
         '| Failed | ' + str(failures) + ' |', '| Errors | ' + str(errors) + ' |',
         '| Skipped | ' + str(skipped) + ' |', '']
for tier_name, results in tiers.items():
    if not results:
        continue
    lines.append('## ' + tier_name.replace('_', ' ').title())
    lines.append('')
    lines.append('| Test | Status | Duration | Notes |')
    lines.append('|------|--------|----------|-------|')
    for n, s, t, d in results:
        emoji = 'PASS' if s == 'PASS' else ('SKIP' if s == 'SKIP' else 'FAIL')
        lines.append('| ' + n + ' | ' + emoji + ' | ' + t + 's | ' + d + ' |')
    lines.append('')
with open('${SCRIPT_DIR}/eval/reports/eval-report-latest.md', 'w') as f:
    f.write('\n'.join(lines))
print('Report: eval/reports/eval-report-latest.md')
" 2>/dev/null || true
  [[ -f "${SCRIPT_DIR}/eval/reports/eval-report-latest.md" ]] && \
    cp "${SCRIPT_DIR}/eval/reports/eval-report-latest.md" "$EVAL_REPORT"

  [[ $EVAL_EXIT -ne 0 ]] && OVERALL_EXIT=1
elif ${RUN_EVAL:-false}; then
  MCP_NET_ERR=$(cat /tmp/cerid-beta-neterr 2>/dev/null)
  skip_tier_mcp_unreachable "Evaluation & Efficacy Suite" "eval"
fi

# ─────────────────────────────────────────────────
# FINALIZE
# ─────────────────────────────────────────────────
echo ""
report_finalize

exit $OVERALL_EXIT
