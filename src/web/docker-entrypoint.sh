#!/bin/sh
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

# Generate runtime environment config for the SPA.
# This allows VITE_MCP_URL to be overridden at
# container startup without rebuilding the Docker image.
# NOTE: Pure shell — no python3 dependency (nginx:alpine doesn't have it).

CACHE_BUST=$(date +%s)
# Output paths overridable via env so tests can run the script outside the image.
HTML="${CERID_HTML_PATH:-/usr/share/nginx/html/index.html}"
ENV_JS="${CERID_ENV_JS_PATH:-/usr/share/nginx/html/env-config.js}"
VERSION_JS="${CERID_VERSION_JS_PATH:-/usr/share/nginx/html/version.json}"

# [project].version from a pyproject.toml. nginx:alpine has no Python, so this
# is awk. Double quotes are what this repo writes; single quotes are accepted
# too. Prints nothing when the table has no version.
pyproject_project_version() {
  awk '
    /^\[project\][[:space:]]*$/ { inp = 1; next }
    /^\[/ { inp = 0 }
    inp && /^version[[:space:]]*=/ {
      v = $0
      sub(/^version[[:space:]]*=[[:space:]]*["'"'"']/, "", v)
      sub(/["'"'"'].*$/, "", v)
      print v
      exit
    }
  ' "$1" 2>/dev/null
}

# Walk up from $1. The first pyproject.toml with a [project] version wins.
# From src/web that is the repo root — the file get_version() reports, and
# the file `make version-file` / the API image copy into src/mcp/VERSION.
release_version_from_tree() {
  dir=$1
  while [ -n "$dir" ] && [ "$dir" != "/" ]; do
    if [ -f "$dir/pyproject.toml" ]; then
      found=$(pyproject_project_version "$dir/pyproject.toml")
      if [ -n "$found" ]; then
        printf '%s' "$found"
        return 0
      fi
    fi
    dir=$(dirname "$dir")
  done
  return 1
}

# An explicit VITE_APP_VERSION wins, even over the file. Empty (what compose
# passes as ${VITE_APP_VERSION:-}) is not explicit. Otherwise:
#   1. pyproject.toml walked from this script (a checkout, and these tests)
#   2. /etc/cerid/pyproject.toml (compose mounts the repo file; the image's
#      copy of this script lives at / and has no parent checkout)
#   3. /etc/cerid/release-version (Dockerfile build arg, when one was pinned)
resolve_app_version() {
  if [ -n "${VITE_APP_VERSION:-}" ]; then
    printf '%s' "$VITE_APP_VERSION"
    return 0
  fi
  script_dir=$(CDPATH= cd -- "$(dirname "$0")" && pwd) || script_dir=""
  if [ -n "$script_dir" ]; then
    found=$(release_version_from_tree "$script_dir") || found=""
    if [ -n "$found" ]; then
      printf '%s' "$found"
      return 0
    fi
  fi
  if [ -f /etc/cerid/pyproject.toml ]; then
    found=$(pyproject_project_version /etc/cerid/pyproject.toml)
    if [ -n "$found" ]; then
      printf '%s' "$found"
      return 0
    fi
  fi
  if [ -f /etc/cerid/release-version ]; then
    found=$(tr -d ' \t\r\n' < /etc/cerid/release-version)
    if [ -n "$found" ]; then
      printf '%s' "$found"
      return 0
    fi
  fi
  return 0
}

# Write env config — values are JSON-escaped below before interpolation
MCP_URL="${VITE_MCP_URL:-/api/mcp}"
API_KEY="${VITE_CERID_API_KEY:-}"
SENTRY_DSN_WEB="${VITE_SENTRY_DSN_WEB:-}"
APP_VERSION=$(resolve_app_version)

# Each value lands inside a double-quoted JS string in env-config.js. Escape
# backslash + double-quote and strip CR/LF so an operator-supplied value can
# never terminate the string and inject script — it stays data, verbatim.
json_escape() {
  printf '%s' "$1" | tr -d '\r\n' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

# The API key is also written into an nginx conf include, where a quote or
# newline would inject directives. Those characters never appear in a real
# key — treat them as operator misconfiguration and refuse to start.
case "$API_KEY" in
  *'"'* | *'\'* | *[[:space:]]*)
    echo "[entrypoint] ERROR: VITE_CERID_API_KEY contains a double-quote, backslash, or whitespace — refusing to start. Fix the key and restart the container." >&2
    exit 1
    ;;
esac

# The proxy forwards only for the names this host is reached by. Anything else
# is a page on another site whose name was re-pointed at this address (DNS
# rebinding), which the browser would treat as same-origin with itself.
# CERID_HOST lands in an nginx map, where a space adds an entry, "~" starts a
# pattern and four words are directives.
WEB_HOST=$(printf '%s' "${CERID_HOST:-}" | tr 'A-Z' 'a-z')
WEB_HOST="${WEB_HOST#[}"
WEB_HOST="${WEB_HOST%]}"
case "$WEB_HOST" in
  *[!a-z0-9.:-]* | default | include | hostnames | volatile)
    echo "[entrypoint] ERROR: CERID_HOST must be a single hostname or IP address — refusing to start. Fix CERID_HOST and restart the container." >&2
    exit 1
    ;;
  *:*) WEB_HOST="[$WEB_HOST]" ;;
esac
KNOWN_HOSTS="localhost 127.0.0.1 [::1] cerid-web"
case " $KNOWN_HOSTS " in
  *" $WEB_HOST "*) ;;
  *) [ -n "$WEB_HOST" ] && KNOWN_HOSTS="$KNOWN_HOSTS $WEB_HOST" ;;
esac
HOSTS_INC="${CERID_HOSTS_INC_PATH:-/etc/nginx/conf.d/cerid-hosts.inc}"
: > "$HOSTS_INC"
for name in $KNOWN_HOSTS; do
  printf '%s 1;\n' "$name" >> "$HOSTS_INC"
done

# The API key is a REUSABLE credential and env-config.js is served to anyone
# who can reach this container. On a LAN bind that published the key next door
# to the API it protects, cancelling the /mcp auth gate. So:
#
#   * relative MCP_URL (the default, "/api/mcp") — the SPA is same-origin and
#     nginx adds the header itself; the browser never receives the key.
#   * absolute MCP_URL — the operator has pointed the SPA straight at the API,
#     bypassing this proxy, so the browser genuinely needs the key and keeping
#     it out would just break them. Unchanged, and now a deliberate choice.
KEY_INC="${CERID_KEY_INC_PATH:-/etc/nginx/conf.d/cerid-api-key.inc}"
ENV_GUARD_INC="${CERID_ENV_GUARD_INC_PATH:-/etc/nginx/conf.d/cerid-env-config.inc}"
: > "$ENV_GUARD_INC"
case "$MCP_URL" in
  /*)
    BROWSER_API_KEY=""
    if [ -n "$API_KEY" ]; then
      printf 'proxy_set_header X-API-Key "%s";\n' "$API_KEY" > "$KEY_INC"
      echo "[entrypoint] X-API-Key injected at the proxy (not exposed to the browser)"
    else
      : > "$KEY_INC"
    fi
    ;;
  *)
    BROWSER_API_KEY="$API_KEY"
    : > "$KEY_INC"
    if [ -n "$API_KEY" ]; then
      echo "[entrypoint] WARNING: absolute VITE_MCP_URL — the API key is served to the browser in env-config.js"
      printf 'if ($cerid_known_host = 0) { return 421; }\n' > "$ENV_GUARD_INC"
    fi
    ;;
esac

cat > "$ENV_JS" <<EOF
window.__ENV__ = {VITE_MCP_URL: "$(json_escape "$MCP_URL")", VITE_CERID_API_KEY: "$(json_escape "$BROWSER_API_KEY")", VITE_SENTRY_DSN_WEB: "$(json_escape "$SENTRY_DSN_WEB")", VITE_APP_VERSION: "$(json_escape "$APP_VERSION")"};
EOF

# Write version manifest (used by stale-cache detection)
cat > "$VERSION_JS" <<EOF
{"build":"$CACHE_BUST"}
EOF

# Update env-config script tag with cache-busting query param
sed -i "s|env-config\.js[^\"]*|env-config.js?v=$CACHE_BUST|" "$HTML"

# Inject a stale-cache detector BEFORE the main bundle.
if ! grep -q "cerid-stale-check" "$HTML"; then
  DETECTOR="<script id=\"cerid-stale-check\">(function(){var b=\"$CACHE_BUST\",k=\"cerid-reload-\"+b;if(sessionStorage.getItem(k))return;fetch(\"/version.json?_=\"+Date.now(),{cache:\"no-store\"}).then(function(r){return r.json()}).then(function(d){if(d.build!==b){console.warn(\"[cerid] Stale cache detected, reloading...\");sessionStorage.setItem(k,\"1\");location.reload()}}).catch(function(){});})()</script>"
  sed -i "s|</head>|$DETECTOR</head>|" "$HTML"
fi

echo "[entrypoint] Generated env-config.js + version.json (v=$CACHE_BUST)"

# Start nginx
exec nginx -g 'daemon off;'
