#!/bin/bash
# Beta harness target — the one place the harness knows which stack it is
# talking to. Source it before lib/assert.sh:
#   source "${SCRIPT_DIR}/lib/target.sh" || exit 2
#
#   BETA_TARGET=live      (default) the personal stack scripts/start-cerid.sh
#                         boots. No override is set, so the guard stays quiet
#                         and the harness reaches that stack.
#   BETA_TARGET=isolated  the sandbox overlay (scripts/start-sandbox.sh +
#                         docker-compose.sandbox.yml): the same services with
#                         a -sandbox suffix, on their own bridge, host ports
#                         offset by +10. This is an override. The defaults
#                         below do not name the live stack, so the guard passes.
#
# Inputs (unset, or set to the default below, is not an override — a child
# script such as smoke.sh sources this file again after run.sh has exported
# the resolved values, and that second source must not trip the guard):
#
#   BETA_CONTAINER_PREFIX  default ai-companion. mcp, neo4j, chroma and redis
#                          are ${PREFIX}-{mcp|neo4j|chroma|redis}${SUFFIX}.
#   BETA_WEB_PREFIX        default cerid-web. The web container is
#                          ${BETA_WEB_PREFIX}${SUFFIX} unless BETA_WEB_CONTAINER
#                          is set, which replaces that name entirely. cerid-web
#                          does not follow BETA_CONTAINER_PREFIX; the personal
#                          stack's web container is not an ai-companion name.
#   BETA_DOCKER_NETWORK    default: live llm-network, isolated
#                          cerid-sandbox-llm-network.
#   BETA_MCP_URL           host API base. Default http://localhost:${BETA_MCP_PORT}.
#   BETA_GUI_BASE          host GUI base. Default http://localhost:${BETA_GUI_PORT}.
#                          BETA_GUI_URL is an alias: if only BETA_GUI_URL is set
#                          it is the base; if both are set, BETA_GUI_BASE wins
#                          and BETA_GUI_URL is exported equal to it.
#   BETA_MCP_BASE          in-network MCP URL. Default http://ai-companion-mcp:8888.
#                          Every overlay aliases its MCP as ai-companion-mcp on
#                          its own bridge, and the container port never moves.
#                          That alias is a live reach only on the live network.
#   CERID_PORT_MCP, CERID_PORT_GUI, CERID_PORT_NEO4J, CERID_PORT_CHROMA,
#   CERID_PORT_REDIS       host ports. Live 8888, 3000, 7474, 8001, 6379.
#                          Isolated 8898, 3010, 7484, 8011, 6389.
#
# Fail-closed: when any override is set AND a resolved host URL is still a
# live origin (http or https, localhost or 127.0.0.1, port 8888 or 3000), OR
# a resolved container name is still a live one (ai-companion-mcp,
# ai-companion-neo4j, ai-companion-chroma, ai-companion-redis, cerid-web), OR
# the network is still llm-network, this file returns 1 and names each
# variable and the value that would reach the live stack. The in-network
# alias is allowed when the network is not llm-network, and is named in the
# error when an override leaves the network on llm-network.
#
# BETA_ON_LIVE_STACK=1 only when nothing above is an override (the pure live
# stack). smoke.sh runs validate-env.sh only then; that script probes the
# live stack by its own names.
#
# tests/beta/lib/target.py is the Python twin for the conftests;
# scripts/tests/test_beta_target.py holds the two to the same values.

BETA_TARGET="${BETA_TARGET:-live}"

# Snapshot inputs before any assignment. Empty counts as unset, matching
# ${VAR:-default}.
_IN_MCP_BASE="${BETA_MCP_BASE:-}"
_IN_GUI_BASE="${BETA_GUI_BASE:-}"
_IN_GUI_URL="${BETA_GUI_URL:-}"
_IN_MCP_URL="${BETA_MCP_URL:-}"
_IN_PREFIX="${BETA_CONTAINER_PREFIX:-}"
_IN_WEB_PREFIX="${BETA_WEB_PREFIX:-}"
_IN_WEB_CONTAINER="${BETA_WEB_CONTAINER:-}"
_IN_NETWORK="${BETA_DOCKER_NETWORK:-}"
_IN_PORT_MCP="${CERID_PORT_MCP:-}"
_IN_PORT_GUI="${CERID_PORT_GUI:-}"
_IN_PORT_NEO4J="${CERID_PORT_NEO4J:-}"
_IN_PORT_CHROMA="${CERID_PORT_CHROMA:-}"
_IN_PORT_REDIS="${CERID_PORT_REDIS:-}"

case "$BETA_TARGET" in
  live)
    BETA_CONTAINER_SUFFIX=""
    _DEFAULT_NETWORK="llm-network"
    BETA_START_HINT="scripts/start-cerid.sh"
    _DEFAULT_PORT_MCP=8888
    _DEFAULT_PORT_GUI=3000
    _DEFAULT_PORT_NEO4J=7474
    _DEFAULT_PORT_CHROMA=8001
    _DEFAULT_PORT_REDIS=6379
    ;;
  isolated)
    BETA_CONTAINER_SUFFIX="-sandbox"
    _DEFAULT_NETWORK="cerid-sandbox-llm-network"
    BETA_START_HINT="scripts/start-sandbox.sh"
    _DEFAULT_PORT_MCP=8898
    _DEFAULT_PORT_GUI=3010
    _DEFAULT_PORT_NEO4J=7484
    _DEFAULT_PORT_CHROMA=8011
    _DEFAULT_PORT_REDIS=6389
    # The sandbox is its own compose project; assert.sh keeps a project that
    # is already set instead of deriving the checkout's basename.
    export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-${CERID_SANDBOX_PROJECT:-cerid-sandbox}}"
    ;;
  *)
    echo "target.sh: unknown BETA_TARGET '${BETA_TARGET}' (expected live or isolated)" >&2
    return 1
    ;;
esac

if [ -n "$_IN_PORT_MCP" ]; then BETA_MCP_PORT="$_IN_PORT_MCP"; else BETA_MCP_PORT="$_DEFAULT_PORT_MCP"; fi
if [ -n "$_IN_PORT_GUI" ]; then BETA_GUI_PORT="$_IN_PORT_GUI"; else BETA_GUI_PORT="$_DEFAULT_PORT_GUI"; fi
if [ -n "$_IN_PORT_NEO4J" ]; then BETA_NEO4J_PORT="$_IN_PORT_NEO4J"; else BETA_NEO4J_PORT="$_DEFAULT_PORT_NEO4J"; fi
if [ -n "$_IN_PORT_CHROMA" ]; then BETA_CHROMA_PORT="$_IN_PORT_CHROMA"; else BETA_CHROMA_PORT="$_DEFAULT_PORT_CHROMA"; fi
if [ -n "$_IN_PORT_REDIS" ]; then BETA_REDIS_PORT="$_IN_PORT_REDIS"; else BETA_REDIS_PORT="$_DEFAULT_PORT_REDIS"; fi

if [ -n "$_IN_PREFIX" ]; then BETA_CONTAINER_PREFIX="$_IN_PREFIX"; else BETA_CONTAINER_PREFIX="ai-companion"; fi
if [ -n "$_IN_WEB_PREFIX" ]; then BETA_WEB_PREFIX="$_IN_WEB_PREFIX"; else BETA_WEB_PREFIX="cerid-web"; fi
if [ -n "$_IN_NETWORK" ]; then BETA_DOCKER_NETWORK="$_IN_NETWORK"; else BETA_DOCKER_NETWORK="$_DEFAULT_NETWORK"; fi

BETA_MCP_CONTAINER="${BETA_CONTAINER_PREFIX}-mcp${BETA_CONTAINER_SUFFIX}"
BETA_NEO4J_CONTAINER="${BETA_CONTAINER_PREFIX}-neo4j${BETA_CONTAINER_SUFFIX}"
BETA_CHROMA_CONTAINER="${BETA_CONTAINER_PREFIX}-chroma${BETA_CONTAINER_SUFFIX}"
BETA_REDIS_CONTAINER="${BETA_CONTAINER_PREFIX}-redis${BETA_CONTAINER_SUFFIX}"

_DEFAULT_WEB_CONTAINER="${BETA_WEB_PREFIX}${BETA_CONTAINER_SUFFIX}"
if [ -n "$_IN_WEB_CONTAINER" ]; then
  BETA_WEB_CONTAINER="$_IN_WEB_CONTAINER"
else
  BETA_WEB_CONTAINER="$_DEFAULT_WEB_CONTAINER"
fi

_DEFAULT_MCP_URL="http://localhost:${BETA_MCP_PORT}"
_DEFAULT_GUI_URL="http://localhost:${BETA_GUI_PORT}"
if [ -n "$_IN_MCP_URL" ]; then BETA_MCP_URL="$_IN_MCP_URL"; else BETA_MCP_URL="$_DEFAULT_MCP_URL"; fi
# BETA_GUI_BASE wins over the BETA_GUI_URL alias when both are set.
if [ -n "$_IN_GUI_BASE" ]; then
  BETA_GUI_BASE="$_IN_GUI_BASE"
elif [ -n "$_IN_GUI_URL" ]; then
  BETA_GUI_BASE="$_IN_GUI_URL"
else
  BETA_GUI_BASE="$_DEFAULT_GUI_URL"
fi
BETA_GUI_URL="$BETA_GUI_BASE"

BETA_CHROMA_URL="http://localhost:${BETA_CHROMA_PORT}"
BETA_NEO4J_URL="http://localhost:${BETA_NEO4J_PORT}"

_DEFAULT_MCP_BASE="http://ai-companion-mcp:8888"
if [ -n "$_IN_MCP_BASE" ]; then BETA_MCP_BASE="$_IN_MCP_BASE"; else BETA_MCP_BASE="$_DEFAULT_MCP_BASE"; fi

# An input is an override only when it changes the value this target would
# have produced. BETA_TARGET=isolated always counts: it selects the other stack.
_BETA_OVERRIDDEN=0
if [ "$BETA_TARGET" = "isolated" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_MCP_BASE" ] && [ "$_IN_MCP_BASE" != "$_DEFAULT_MCP_BASE" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_GUI_BASE" ] && [ "$_IN_GUI_BASE" != "$_DEFAULT_GUI_URL" ]; then _BETA_OVERRIDDEN=1; fi
if [ -z "$_IN_GUI_BASE" ] && [ -n "$_IN_GUI_URL" ] && [ "$_IN_GUI_URL" != "$_DEFAULT_GUI_URL" ]; then
  _BETA_OVERRIDDEN=1
fi
if [ -n "$_IN_MCP_URL" ] && [ "$_IN_MCP_URL" != "$_DEFAULT_MCP_URL" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_PREFIX" ] && [ "$_IN_PREFIX" != "ai-companion" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_WEB_PREFIX" ] && [ "$_IN_WEB_PREFIX" != "cerid-web" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_WEB_CONTAINER" ] && [ "$_IN_WEB_CONTAINER" != "$_DEFAULT_WEB_CONTAINER" ]; then
  _BETA_OVERRIDDEN=1
fi
if [ -n "$_IN_NETWORK" ] && [ "$_IN_NETWORK" != "$_DEFAULT_NETWORK" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_PORT_MCP" ] && [ "$_IN_PORT_MCP" != "$_DEFAULT_PORT_MCP" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_PORT_GUI" ] && [ "$_IN_PORT_GUI" != "$_DEFAULT_PORT_GUI" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_PORT_NEO4J" ] && [ "$_IN_PORT_NEO4J" != "$_DEFAULT_PORT_NEO4J" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_PORT_CHROMA" ] && [ "$_IN_PORT_CHROMA" != "$_DEFAULT_PORT_CHROMA" ]; then _BETA_OVERRIDDEN=1; fi
if [ -n "$_IN_PORT_REDIS" ] && [ "$_IN_PORT_REDIS" != "$_DEFAULT_PORT_REDIS" ]; then _BETA_OVERRIDDEN=1; fi

if [ "$_BETA_OVERRIDDEN" -eq 0 ]; then
  BETA_ON_LIVE_STACK=1
else
  BETA_ON_LIVE_STACK=0
fi

# Same origins and the same order as tests/beta/lib/target.py.
_beta_live_host_url() {
  local url
  url=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$url" in
    http://localhost:8888|http://localhost:8888/*) return 0 ;;
    http://127.0.0.1:8888|http://127.0.0.1:8888/*) return 0 ;;
    https://localhost:8888|https://localhost:8888/*) return 0 ;;
    https://127.0.0.1:8888|https://127.0.0.1:8888/*) return 0 ;;
    http://localhost:3000|http://localhost:3000/*) return 0 ;;
    http://127.0.0.1:3000|http://127.0.0.1:3000/*) return 0 ;;
    https://localhost:3000|https://localhost:3000/*) return 0 ;;
    https://127.0.0.1:3000|https://127.0.0.1:3000/*) return 0 ;;
  esac
  return 1
}

_beta_note() {
  if [ -n "${_BETA_HITS:-}" ]; then
    _BETA_HITS="${_BETA_HITS}, $1=$2"
  else
    _BETA_HITS="$1=$2"
  fi
}

_beta_cleanup() {
  unset _IN_MCP_BASE _IN_GUI_BASE _IN_GUI_URL _IN_MCP_URL _IN_PREFIX _IN_WEB_PREFIX
  unset _IN_WEB_CONTAINER _IN_NETWORK _IN_PORT_MCP _IN_PORT_GUI _IN_PORT_NEO4J
  unset _IN_PORT_CHROMA _IN_PORT_REDIS _DEFAULT_NETWORK _DEFAULT_PORT_MCP
  unset _DEFAULT_PORT_GUI _DEFAULT_PORT_NEO4J _DEFAULT_PORT_CHROMA _DEFAULT_PORT_REDIS
  unset _DEFAULT_WEB_CONTAINER _DEFAULT_MCP_URL _DEFAULT_GUI_URL _DEFAULT_MCP_BASE
  unset _BETA_OVERRIDDEN _BETA_HITS _net_lc _base_lc
  unset -f _beta_live_host_url _beta_note
}

if [ "$_BETA_OVERRIDDEN" -eq 1 ]; then
  _BETA_HITS=""
  if _beta_live_host_url "$BETA_MCP_URL"; then _beta_note BETA_MCP_URL "$BETA_MCP_URL"; fi
  if _beta_live_host_url "$BETA_GUI_BASE"; then _beta_note BETA_GUI_BASE "$BETA_GUI_BASE"; fi
  if _beta_live_host_url "$BETA_GUI_URL"; then _beta_note BETA_GUI_URL "$BETA_GUI_URL"; fi
  if _beta_live_host_url "$BETA_CHROMA_URL"; then _beta_note BETA_CHROMA_URL "$BETA_CHROMA_URL"; fi
  if _beta_live_host_url "$BETA_NEO4J_URL"; then _beta_note BETA_NEO4J_URL "$BETA_NEO4J_URL"; fi
  if [ "$BETA_MCP_CONTAINER" = "ai-companion-mcp" ]; then _beta_note BETA_MCP_CONTAINER "$BETA_MCP_CONTAINER"; fi
  if [ "$BETA_NEO4J_CONTAINER" = "ai-companion-neo4j" ]; then _beta_note BETA_NEO4J_CONTAINER "$BETA_NEO4J_CONTAINER"; fi
  if [ "$BETA_CHROMA_CONTAINER" = "ai-companion-chroma" ]; then _beta_note BETA_CHROMA_CONTAINER "$BETA_CHROMA_CONTAINER"; fi
  if [ "$BETA_REDIS_CONTAINER" = "ai-companion-redis" ]; then _beta_note BETA_REDIS_CONTAINER "$BETA_REDIS_CONTAINER"; fi
  if [ "$BETA_WEB_CONTAINER" = "cerid-web" ]; then _beta_note BETA_WEB_CONTAINER "$BETA_WEB_CONTAINER"; fi
  _net_lc=$(printf '%s' "$BETA_DOCKER_NETWORK" | tr '[:upper:]' '[:lower:]')
  if [ "$_net_lc" = "llm-network" ]; then
    _beta_note BETA_DOCKER_NETWORK "$BETA_DOCKER_NETWORK"
    _base_lc=$(printf '%s' "$BETA_MCP_BASE" | tr '[:upper:]' '[:lower:]')
    case "$_base_lc" in
      http://ai-companion-mcp|http://ai-companion-mcp:*|http://ai-companion-mcp/*)
        _beta_note BETA_MCP_BASE "$BETA_MCP_BASE"
        ;;
    esac
  fi
  if [ -n "$_BETA_HITS" ]; then
    echo "target.sh: fail-closed: override is set but the harness would still reach the live stack: ${_BETA_HITS}" >&2
    _beta_cleanup
    unset -f _beta_cleanup
    return 1
  fi
fi

export BETA_TARGET BETA_CONTAINER_SUFFIX BETA_CONTAINER_PREFIX BETA_WEB_PREFIX BETA_ON_LIVE_STACK
export BETA_DOCKER_NETWORK BETA_START_HINT
export BETA_MCP_CONTAINER BETA_NEO4J_CONTAINER BETA_CHROMA_CONTAINER BETA_REDIS_CONTAINER BETA_WEB_CONTAINER
export BETA_MCP_PORT BETA_GUI_PORT BETA_NEO4J_PORT BETA_CHROMA_PORT BETA_REDIS_PORT
export BETA_MCP_URL BETA_GUI_BASE BETA_GUI_URL BETA_CHROMA_URL BETA_NEO4J_URL BETA_MCP_BASE

_beta_cleanup
unset -f _beta_cleanup
return 0
