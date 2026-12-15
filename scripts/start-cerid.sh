#!/bin/bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

# Cerid AI - Startup Script
#
# Usage:
#   ./scripts/start-cerid.sh           # start all services (unified compose)
#   ./scripts/start-cerid.sh --build   # rebuild images before starting (after code changes)
#   ./scripts/start-cerid.sh --force   # bypass pre-flight checks
#   ./scripts/start-cerid.sh --legacy  # use legacy 4-step compose startup
#   ./scripts/start-cerid.sh --reclaim # take over container names held by a
#                                      # foreign project/dir (stop+rm them)

set -euo pipefail
CERID_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$CERID_ROOT/.env"

# Shared health-check library (container probes, auth-aware redis/neo4j,
# HTTP tri-state with skip, zombie cleanup). Sourced early so both
# preflight and Quick Health Check can use it.
# shellcheck source=lib/healthcheck.sh
export CERID_ENV_FILE="$ENV_FILE"
source "$CERID_ROOT/scripts/lib/healthcheck.sh"

BUILD_FLAG=""
FORCE_FLAG=""
LEGACY_FLAG=""
for arg in "$@"; do
    case "$arg" in
        --build) BUILD_FLAG="--build" ;;
        --force) FORCE_FLAG="1" ;;
        --legacy) LEGACY_FLAG="1" ;;
        --reclaim) export CERID_RECLAIM="true" ;;
        *)
            echo "Unknown option: $arg"
            echo "Usage: $0 [--build] [--force] [--legacy] [--reclaim]"
            exit 1
            ;;
    esac
done

# --- Lightweight Mode (8GB machines — skips Neo4j) ---
LIGHTWEIGHT_MODE="${CERID_LIGHTWEIGHT:-}"
# Also read from .env if not set in environment
if [ -z "$LIGHTWEIGHT_MODE" ] && [ -f "$ENV_FILE" ]; then
    LIGHTWEIGHT_MODE=$(grep -s '^CERID_LIGHTWEIGHT=' "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || echo "")
fi

if [ "$LIGHTWEIGHT_MODE" = "true" ]; then
    echo "=== Starting Cerid AI Stack (LIGHTWEIGHT MODE) ==="
    echo "  Neo4j disabled — graph features unavailable"
    echo "  RAM requirement: ~4-6GB (down from ~12-16GB)"
else
    echo "=== Starting Cerid AI Stack ==="
fi

# --- Prerequisites ---
# Docker Compose V2
if ! docker compose version >/dev/null 2>&1; then
    echo "Error: Docker Compose V2 is required (docker compose, not docker-compose)."
    echo "Install: https://docs.docker.com/compose/install/"
    exit 1
fi

# curl (used for health checks and sidecar detection)
if ! command -v curl >/dev/null 2>&1; then
    echo "Warning: curl not found — health checks and sidecar detection will be skipped."
fi

# python3 (needed for sidecar, optional)
if ! command -v python3 >/dev/null 2>&1; then
    echo "Note: python3 not found on host — sidecar GPU acceleration unavailable."
fi

# Port availability check (non-blocking warnings)
for PORT_CHECK in "${CERID_PORT_GUI:-3000}:GUI" "${CERID_PORT_MCP:-8888}:MCP"; do
    _PORT="${PORT_CHECK%%:*}"
    _NAME="${PORT_CHECK##*:}"
    if command -v lsof >/dev/null 2>&1 && lsof -iTCP:"$_PORT" -sTCP:LISTEN >/dev/null 2>&1 \
        && [ -z "$(docker ps -q --filter "publish=$_PORT" 2>/dev/null)" ]; then
        echo "Warning: Port $_PORT ($_NAME) is already in use. Docker may fail to bind."
    fi
done

# Docker Desktop memory check (macOS/Windows only)
if [ "$(uname -s)" = "Darwin" ]; then
    _DOCKER_MEM=$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo "0")
    _DOCKER_MEM_GB=$(( _DOCKER_MEM / 1073741824 ))
    if [ "$_DOCKER_MEM_GB" -gt 0 ] && [ "$_DOCKER_MEM_GB" -lt 4 ]; then
        echo ""
        echo "Warning: Docker Desktop has only ${_DOCKER_MEM_GB}GB RAM allocated."
        echo "  Cerid needs at least 4GB (8GB recommended)."
        echo "  Increase via: Docker Desktop → Settings → Resources → Memory"
        echo ""
    fi
fi

# Auto-decrypt .env if missing but .env.age exists
if [ ! -f "$ENV_FILE" ] && [ -f "$CERID_ROOT/.env.age" ]; then
    echo "[env] Decrypting secrets..."
    "$CERID_ROOT/scripts/env-unlock.sh"
fi

# Fresh install: create .env from the template and give it a field-encryption
# key. Only runs when .env does not exist; an existing .env is never touched.
if [ ! -f "$ENV_FILE" ] && [ -f "$CERID_ROOT/.env.example" ]; then
    cp "$CERID_ROOT/.env.example" "$ENV_FILE"
    echo "Created $ENV_FILE from .env.example"
    if command -v python3 >/dev/null 2>&1 && [ -f "$CERID_ROOT/src/mcp/utils/encryption_key.py" ]; then
        if [ "$(python3 "$CERID_ROOT/src/mcp/utils/encryption_key.py" ensure-env "$ENV_FILE")" = "created" ]; then
            echo "Generated CERID_ENCRYPTION_KEY and wrote it to .env - back it up; losing it makes encrypted values unreadable"
        fi
    fi
fi

if [ ! -f "$ENV_FILE" ]; then
    echo "Error: $ENV_FILE not found. Copy .env.example → .env and fill in values."
    exit 1
fi

# --- Port configuration (27E) ---
# Export with defaults so compose files and health checks use consistent values.
# Override in .env or environment to avoid port conflicts.
export CERID_PORT_GUI="${CERID_PORT_GUI:-3000}"
export CERID_PORT_MCP="${CERID_PORT_MCP:-8888}"
export CERID_PORT_NEO4J="${CERID_PORT_NEO4J:-7474}"
export CERID_PORT_NEO4J_BOLT="${CERID_PORT_NEO4J_BOLT:-7687}"
export CERID_PORT_CHROMA="${CERID_PORT_CHROMA:-8001}"
export CERID_PORT_REDIS="${CERID_PORT_REDIS:-6379}"

# Auto-detect host memory (GB) for setup wizard system check.
# Inside Docker Desktop for Mac/Windows, /proc/meminfo reports VM memory, not host.
# This passes the real host RAM into the container via HOST_MEMORY_GB env var.
if [ -z "${HOST_MEMORY_GB:-}" ]; then
    case "$(uname -s)" in
        Darwin)  HOST_MEMORY_GB=$(sysctl -n hw.memsize 2>/dev/null | awk '{printf "%.1f", $1/1073741824}') ;;
        Linux)   HOST_MEMORY_GB=$(awk '/MemTotal/{printf "%.1f", $2/1048576}' /proc/meminfo 2>/dev/null) ;;
    esac
fi
export HOST_MEMORY_GB="${HOST_MEMORY_GB:-}"

# Auto-detect host hardware (OS, CPU, GPU) for setup wizard system check.
# Container can only see Linux kernel — these env vars pass real host info.
if [ -z "${HOST_OS:-}" ]; then
    case "$(uname -s)" in
        Darwin)
            HOST_OS="macOS $(sw_vers -productVersion 2>/dev/null || echo '')"
            HOST_CPU="$(sysctl -n machdep.cpu.brand_string 2>/dev/null || echo 'Unknown')"
            HOST_CPU_CORES="$(sysctl -n hw.ncpu 2>/dev/null || echo '')"
            HOST_GPU="$(system_profiler SPDisplaysDataType 2>/dev/null | grep 'Chipset Model' | head -1 | sed 's/.*: //' || echo 'Unknown')"
            # Detect Apple Silicon vs Intel
            if sysctl -n machdep.cpu.brand_string 2>/dev/null | grep -q "Apple"; then
                HOST_GPU_ACCEL="metal"
            else
                HOST_GPU_ACCEL="none"
            fi
            ;;
        Linux)
            HOST_OS="Linux $(uname -r 2>/dev/null)"
            HOST_CPU="$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | sed 's/.*: //' || echo 'Unknown')"
            HOST_CPU_CORES="$(nproc 2>/dev/null || echo '')"
            if command -v nvidia-smi &>/dev/null; then
                HOST_GPU="$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1 || echo 'Unknown')"
                HOST_GPU_ACCEL="cuda"
            elif [ -d /dev/kfd ]; then
                HOST_GPU_ACCEL="rocm"
                HOST_GPU="AMD GPU (ROCm)"
            else
                HOST_GPU="None detected"
                HOST_GPU_ACCEL="none"
            fi
            ;;
        MINGW*|MSYS*|CYGWIN*)
            HOST_OS="Windows ($(uname -s))"
            HOST_CPU="Unknown"
            HOST_CPU_CORES="$(nproc 2>/dev/null || echo '')"
            HOST_GPU="Unknown"
            HOST_GPU_ACCEL="none"
            ;;
    esac
fi
export HOST_OS="${HOST_OS:-}"
export HOST_CPU="${HOST_CPU:-}"
export HOST_CPU_CORES="${HOST_CPU_CORES:-}"
export HOST_GPU="${HOST_GPU:-}"
export HOST_GPU_ACCEL="${HOST_GPU_ACCEL:-}"

# Source GPU detection for richer hardware-aware fields (CERID_GPU_TYPE +
# CERID_RECOMMENDED_LOCAL_BACKEND). Sourced here, not earlier, so the basic
# HOST_GPU* fallbacks above stay authoritative if detect-gpu.sh fails.
# detect-gpu.sh runs `set -euo pipefail` internally; we don't want a single
# sub-shell failure (e.g. system_profiler timeout) to abort start-up, so we
# source it inside a guarded subshell-equivalent.
if [ -f "$CERID_ROOT/scripts/detect-gpu.sh" ]; then
    # shellcheck disable=SC1091
    set +e
    # shellcheck source=scripts/detect-gpu.sh
    . "$CERID_ROOT/scripts/detect-gpu.sh" 2>/dev/null || true
    set -e
fi
export HOST_GPU_TYPE="${CERID_GPU_TYPE:-${HOST_GPU_TYPE:-}}"
export HOST_RECOMMENDED_LOCAL_BACKEND="${CERID_RECOMMENDED_LOCAL_BACKEND:-${HOST_RECOMMENDED_LOCAL_BACKEND:-}}"

# Auto-select ONNX model variant based on CPU architecture.
# AVX2 quantized model (23MB, int8) is 4x faster but only works on x86 with AVX2.
# Generic float32 model (91MB) works on any CPU including ARM64/Apple Silicon.
if [ -z "${RERANK_ONNX_FILENAME:-}" ]; then
    _arch="$(uname -m)"
    case "$_arch" in
        x86_64|amd64)
            # Check for AVX2 support
            if [ "$(uname -s)" = "Darwin" ]; then
                _has_avx2=$(sysctl -n hw.optional.avx2_0 2>/dev/null || echo "0")
            else
                _has_avx2=$(grep -c avx2 /proc/cpuinfo 2>/dev/null || echo "0")
            fi
            if [ "$_has_avx2" -gt 0 ] 2>/dev/null; then
                export RERANK_ONNX_FILENAME="onnx/model_quint8_avx2.onnx"
            else
                export RERANK_ONNX_FILENAME="onnx/model.onnx"
            fi
            ;;
        *)
            # ARM64, aarch64, or unknown — use generic float32 model
            export RERANK_ONNX_FILENAME="onnx/model.onnx"
            ;;
    esac
fi

# Persist HOST_* values to .env so `docker compose up` without start-cerid.sh
# still passes real host hardware info into containers.
# Uses delete+append (not sed substitution) to safely handle special chars
# in hardware strings like "Intel(R) Core(TM) i9-13900K @ 3.00GHz".
_persist_host_var() {
    local key="$1" val="$2" rc=0 before=0 after=0
    [ -z "$val" ] && return

    # Remove existing line (if any), then append the new value.
    #
    # The read is allowed to FAIL LOUDLY and abort this key. It used to be
    #     grep -v "^${key}=" "$ENV_FILE" > "${ENV_FILE}.tmp" 2>/dev/null || true
    # which silently tolerated an unreadable .env — the exact shape this volume
    # produces under its TCC failure mode, where stat() succeeds and read()
    # returns EPERM. The empty .tmp then got the new line appended and mv'd
    # over the top, replacing the operator's entire configuration with a single
    # HOST_* line. Losing one hardware hint costs a container some tuning;
    # truncating .env takes down every credential the install has.
    if [ ! -r "$ENV_FILE" ]; then
        echo "WARN: $ENV_FILE unreadable — not persisting $key" >&2
        return
    fi
    before=$(wc -l < "$ENV_FILE")

    set +e
    grep -v "^${key}=" "$ENV_FILE" > "${ENV_FILE}.tmp"
    rc=$?
    set -e
    # grep exits 1 when it filters every line — legitimate only for a .env that
    # held nothing but this key. Anything above 1 is a real read/write error.
    if [ "$rc" -gt 1 ]; then
        rm -f "${ENV_FILE}.tmp"
        echo "WARN: could not rewrite $ENV_FILE — not persisting $key" >&2
        return
    fi

    echo "${key}=${val}" >> "${ENV_FILE}.tmp"

    # Final guard: the rewrite may drop at most the one line it filtered.
    # Anything shorter means the read came back short and we are about to
    # destroy the file.
    after=$(wc -l < "${ENV_FILE}.tmp")
    if [ "$after" -lt "$before" ]; then
        rm -f "${ENV_FILE}.tmp"
        echo "WARN: refusing to shrink $ENV_FILE ($before -> $after) for $key" >&2
        return
    fi

    mv "${ENV_FILE}.tmp" "$ENV_FILE"
}
_persist_host_var HOST_MEMORY_GB "$HOST_MEMORY_GB"
_persist_host_var HOST_OS "$HOST_OS"
_persist_host_var HOST_CPU "$HOST_CPU"
_persist_host_var HOST_CPU_CORES "$HOST_CPU_CORES"
_persist_host_var HOST_GPU "$HOST_GPU"
_persist_host_var HOST_GPU_ACCEL "$HOST_GPU_ACCEL"
_persist_host_var HOST_GPU_TYPE "${HOST_GPU_TYPE:-}"
_persist_host_var HOST_RECOMMENDED_LOCAL_BACKEND "${HOST_RECOMMENDED_LOCAL_BACKEND:-}"
_persist_host_var RERANK_ONNX_FILENAME "$RERANK_ONNX_FILENAME"

# Platform-aware Ollama URL default (Section 4: Multi-OS)
# macOS/Windows Docker Desktop: host.docker.internal
# Linux Docker Engine: localhost (host network accessible)
if [ -z "${OLLAMA_URL:-}" ]; then
    case "$(uname -s)" in
        Darwin)  export OLLAMA_URL="http://host.docker.internal:11434" ;;
        MINGW*|MSYS*|CYGWIN*)  export OLLAMA_URL="http://host.docker.internal:11434" ;;
        Linux)
            # Docker Desktop supports host.docker.internal; native Docker Engine does not.
            if docker info 2>/dev/null | grep -q "Desktop"; then
                export OLLAMA_URL="http://host.docker.internal:11434"
            else
                # Native Docker Engine — use the default bridge gateway
                _bridge_ip=$(docker network inspect bridge --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}' 2>/dev/null || echo "172.17.0.1")
                export OLLAMA_URL="http://${_bridge_ip}:11434"
            fi
            ;;
    esac
fi

# --- Pre-flight checks (27B) ---
preflight_checks() {
    local fail=0

    # Bake src/mcp/VERSION from pyproject before anything boots. The compose
    # bind-mounts ./src/mcp over /app, which shadows the VERSION the image
    # generates at build time — without this, every mounted deployment
    # self-reports 0.0.0 (or whatever stale artifact the host tree carries).
    # Same logic as `make version-file`; fail-soft: version display is not
    # worth blocking a boot over.
    # Write to a temp file, not straight to VERSION: `> src/mcp/VERSION` is
    # truncated by the shell BEFORE python runs, so on an interpreter without
    # tomllib this "fail-soft" branch used to BLANK the version file rather
    # than leave it alone. Pick an interpreter that can actually parse the
    # file (the repo venv is 3.12; /usr/bin/python3 on macOS is 3.9).
    _version_py=""
    for _p in .venv/bin/python python3.12 python3.11 python3; do
        if command -v "$_p" >/dev/null 2>&1 && "$_p" -c 'import tomllib' >/dev/null 2>&1; then
            _version_py="$_p"; break
        fi
    done
    if [ -n "$_version_py" ] \
       && "$_version_py" -c "import tomllib,sys; sys.stdout.write(tomllib.load(open('pyproject.toml','rb'))['project']['version'])" \
            > src/mcp/VERSION.tmp 2>/dev/null \
       && [ -s src/mcp/VERSION.tmp ]; then
        mv src/mcp/VERSION.tmp src/mcp/VERSION
        echo "  Version file: $(cat src/mcp/VERSION)"
    else
        rm -f src/mcp/VERSION.tmp
        echo "  Warning: could not generate src/mcp/VERSION (no Python with tomllib, needs 3.11+); keeping existing file"
    fi

    # Check required env vars are non-empty
    # OPENROUTER_API_KEY is not required when a local inference backend
    # (ollama/quenchforge, both serving the Ollama API on :11434) is active.
    local llm_provider
    llm_provider=$(grep "^INTERNAL_LLM_PROVIDER=" "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || echo "")
    local local_llm_active=0
    if [ "$llm_provider" = "ollama" ] || [ "$llm_provider" = "quenchforge" ]; then
        if curl -sf http://127.0.0.1:11434/ >/dev/null 2>&1; then
            local_llm_active=1
        fi
    fi

    local required_vars="OPENROUTER_API_KEY"
    if [ "$local_llm_active" -eq 1 ]; then
        required_vars=""
        echo "  Local inference mode ($llm_provider): OpenRouter key not required."
    fi
    if [ "$LIGHTWEIGHT_MODE" != "true" ]; then
        required_vars="NEO4J_PASSWORD $required_vars"
    fi
    for var in $required_vars; do
        local val
        val=$(grep "^${var}=" "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || echo "")
        if [ -z "$val" ]; then
            if [ "$var" = "NEO4J_PASSWORD" ]; then
                # Auto-generate instead of failing so the README quickstart
                # (cp .env.example .env && ./scripts/start-cerid.sh) works as
                # written. Non-TTY safe — unlike setup.sh's interactive path.
                val=$(openssl rand -hex 16 2>/dev/null || head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 32)
                sed "s|^NEO4J_PASSWORD=.*|NEO4J_PASSWORD=$val|" "$ENV_FILE" > "$ENV_FILE.tmp" && mv "$ENV_FILE.tmp" "$ENV_FILE"
                echo "  Generated NEO4J_PASSWORD (random) and wrote it to .env"
            else
                echo "  ERROR: $var is empty in .env"
                fail=1
            fi
        fi
    done

    # Check port conflicts (skip ports owned by our containers)
    local our_containers="ai-companion-mcp|ai-companion-neo4j|ai-companion-chroma|ai-companion-redis|cerid-web"

    # Cross-platform port listener detection (macOS lsof, Linux ss/netstat)
    _port_in_use() {
        local port=$1
        if command -v ss &>/dev/null; then
            ss -tlnp 2>/dev/null | grep -q ":${port} " && return 0
        elif command -v lsof &>/dev/null; then
            # -iTCP, not -i: without the protocol restriction lsof lists UDP
            # sockets too (-sTCP:LISTEN only filters the TCP ones), and
            # DogCam's mediamtx holding UDP *:8001 blocked a chroma start on
            # TCP 8001 (2026-08-08). Same form as the earlier check above.
            lsof -iTCP:"${port}" -sTCP:LISTEN -t &>/dev/null && return 0
        elif command -v netstat &>/dev/null; then
            netstat -tlnp 2>/dev/null | grep -q ":${port} " && return 0
        fi
        return 1
    }

    check_port() {
        local port=$1 service=$2
        if _port_in_use "$port"; then
            # Skip if it's one of our own containers
            local cid
            cid=$(docker ps --filter "publish=$port" --format '{{.Names}}' 2>/dev/null || echo "")
            if echo "$cid" | grep -qE "$our_containers" 2>/dev/null; then
                return 0  # Our container — not a conflict
            fi
            echo "  ERROR: Port $port ($service) is already in use"
            # tr, not ${service^^}: that's bash-4 syntax and macOS ships 3.2,
            # so the error path itself died with "bad substitution".
            echo "    Fix: Stop the process or set CERID_PORT_$(printf '%s' "$service" | tr '[:lower:]' '[:upper:]') in .env"
            fail=1
        fi
    }
    check_port "$CERID_PORT_GUI" "gui"
    check_port "$CERID_PORT_MCP" "mcp"
    if [ "$LIGHTWEIGHT_MODE" != "true" ]; then
        check_port "$CERID_PORT_NEO4J" "neo4j"
    fi
    check_port "$CERID_PORT_CHROMA" "chroma"

    # Disk space warning (Docker data root) — cross-platform
    local docker_root avail_gb
    docker_root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo "/var/lib/docker")
    if [[ "$OSTYPE" == "darwin"* ]]; then
        avail_gb=$(df -g "$docker_root" 2>/dev/null | awk 'NR==2{print $4}' || echo "999")
    else
        # Linux df returns 1K-blocks by default
        local avail_kb
        avail_kb=$(df "$docker_root" 2>/dev/null | awk 'NR==2{print $4}' || echo "999999999")
        avail_gb=$((avail_kb / 1024 / 1024))
    fi
    if [ "${avail_gb:-999}" -lt 2 ] 2>/dev/null; then
        echo "  WARNING: Low disk space (${avail_gb}GB free) on Docker data root"
    fi

    if [ "$fail" -ne 0 ]; then
        echo ""
        echo "Pre-flight checks failed. Fix the issues above or use --force to bypass."
        return 1
    fi
    return 0
}

if [ -z "$FORCE_FLAG" ]; then
    echo "[preflight] Running pre-flight checks..."
    if ! preflight_checks; then
        exit 1
    fi
    echo "[preflight] All checks passed"
else
    echo "[preflight] Skipped (--force)"
fi

# --- Ollama Add-On Prompt ---
OLLAMA_PROFILE=""
OLLAMA_DEFAULT_MODEL="llama3.2:3b"

# Source GPU detection, guarded as above. macOS's bash 3.2 exits under
# `set -e` when `source` fails, `|| true` notwithstanding.
if [ -f "$CERID_ROOT/scripts/detect-gpu.sh" ]; then
    set +e
    # shellcheck source=scripts/detect-gpu.sh
    source "$CERID_ROOT/scripts/detect-gpu.sh" 2>/dev/null || true
    set -e
fi

# [0/4] Inference Sidecar — detect, auto-start, or offer install
SIDECAR_PORT="${CERID_SIDECAR_PORT:-8889}"
SIDECAR_URL="${CERID_SIDECAR_URL:-http://localhost:$SIDECAR_PORT}"
SIDECAR_INSTALLED=false

# Check if sidecar dependencies are installed (fastembed or onnxruntime + fastapi)
if python3 -c "import onnxruntime; import fastapi" 2>/dev/null; then
    SIDECAR_INSTALLED=true
fi

if curl -sf "$SIDECAR_URL/health" >/dev/null 2>&1; then
    # Sidecar already running
    echo "[sidecar] FastEmbed sidecar detected at $SIDECAR_URL"
    SIDECAR_HEALTH=$(curl -sf "$SIDECAR_URL/health" 2>/dev/null || echo "{}")
    echo "[sidecar] $(echo "$SIDECAR_HEALTH" | grep -o '"platform":"[^"]*"' | head -1 || echo "running")"
elif [ "$SIDECAR_INSTALLED" = "true" ]; then
    # Sidecar installed but not running — auto-start in background
    echo "[sidecar] Sidecar installed but not running — starting in background..."
    CERID_SIDECAR_PORT="$SIDECAR_PORT" nohup python3 "$CERID_ROOT/scripts/cerid-sidecar.py" \
        > "$CERID_ROOT/logs/sidecar.log" 2>&1 &
    SIDECAR_PID=$!
    echo "[sidecar] Started (PID $SIDECAR_PID, log: logs/sidecar.log)"
    # Give it a moment to start
    sleep 2
    if curl -sf "$SIDECAR_URL/health" >/dev/null 2>&1; then
        echo "[sidecar] Health check passed"
    else
        echo "[sidecar] Warning: sidecar started but not yet healthy (may still be loading models)"
    fi
else
    # Not installed — check if GPU acceleration would help
    OLLAMA_REACHABLE=false
    if curl -sf "http://localhost:11434/api/tags" >/dev/null 2>&1 || \
       curl -sf "http://host.docker.internal:11434/api/tags" >/dev/null 2>&1; then
        OLLAMA_REACHABLE=true
    fi

    if [ "$OLLAMA_REACHABLE" = "false" ] && [ "${FORCE_FLAG:-}" != "1" ]; then
        echo ""
        echo "[sidecar] No GPU acceleration detected (no sidecar, no Ollama)"
        echo "  The embedding sidecar runs natively and uses your GPU for faster ingestion."
        echo "  Hardware: ${CERID_GPU_LABEL:-Unknown}"
        echo ""
        SIDECAR_ANSWER=""
        if [ -t 0 ] && [ -r /dev/tty ]; then
            read -r -p "  Install embedding sidecar for faster ingestion? [Y/n]: " SIDECAR_ANSWER </dev/tty 2>/dev/null || SIDECAR_ANSWER=""
        else
            echo "  (non-interactive shell — skipping sidecar prompt; export CERID_INSTALL_SIDECAR=1 to force install)"
            [ "${CERID_INSTALL_SIDECAR:-}" = "1" ] && SIDECAR_ANSWER="y"
        fi
        # POSIX-portable lowercase (avoids bash 4+ ${VAR,,} which fails on macOS /bin/bash 3.2)
        SIDECAR_LOWER=$(printf '%s' "${SIDECAR_ANSWER:-n}" | tr '[:upper:]' '[:lower:]')
        if [ "$SIDECAR_LOWER" != "n" ]; then
            echo "[sidecar] Installing..."
            bash "$CERID_ROOT/scripts/install-sidecar.sh"
            # Start sidecar in background
            mkdir -p "$CERID_ROOT/logs"
            CERID_SIDECAR_PORT="$SIDECAR_PORT" nohup python3 "$CERID_ROOT/scripts/cerid-sidecar.py" \
                > "$CERID_ROOT/logs/sidecar.log" 2>&1 &
            echo "[sidecar] Started in background (PID $!, log: logs/sidecar.log)"
            sleep 3
            if curl -sf "$SIDECAR_URL/health" >/dev/null 2>&1; then
                echo "[sidecar] Health check passed"
            else
                echo "[sidecar] Warning: still loading models — will be detected on next health check"
            fi
        else
            echo "[sidecar] Skipped (Docker CPU embeddings will be used)"
            echo "[sidecar] Install later: bash scripts/install-sidecar.sh"
        fi
    else
        if [ "$OLLAMA_REACHABLE" = "true" ]; then
            echo "[sidecar] Ollama detected — using Ollama for LLM tasks (sidecar optional)"
        else
            echo "[sidecar] No sidecar detected (optional — Docker CPU embeddings will be used)"
        fi
        echo "[sidecar] Install with: bash scripts/install-sidecar.sh"
    fi
fi

# Check if Ollama is already configured
OLLAMA_CONFIGURED=$(grep -s '^OLLAMA_ENABLED=' "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || echo "")

if [ -z "$OLLAMA_CONFIGURED" ]; then
    # First run — prompt the user
    echo ""
    echo "[ollama] Local LLM Add-On Available"
    echo "  Model:    $OLLAMA_DEFAULT_MODEL (3B params, ~2GB download)"
    echo "  Purpose:  Local AI for verification context, smart routing, and extraction"
    echo "  Benefit:  Zero cloud cost for internal pipeline operations"
    echo "  Hardware: ${CERID_GPU_LABEL:-Unknown}"
    if [ "${CERID_OLLAMA_IMAGE:-}" = "native" ]; then
        echo "  Note:     macOS Metal detected — Ollama runs natively (not in Docker)"
        echo "            Install via: brew install cerid-ai/tap/quenchforge (recommended on AMD-Mac, see https://github.com/Cerid-AI/quenchforge) OR brew install ollama && ollama serve"
    fi
    echo ""
    OLLAMA_ANSWER="n"
    if [ -t 0 ] && [ -r /dev/tty ]; then
        read -r -p "  Install Ollama add-on? [y/N]: " OLLAMA_ANSWER </dev/tty 2>/dev/null || OLLAMA_ANSWER="n"
    else
        echo "  (non-interactive shell — skipping Ollama prompt; export CERID_INSTALL_OLLAMA=1 to force install)"
        [ "${CERID_INSTALL_OLLAMA:-}" = "1" ] && OLLAMA_ANSWER="y"
    fi

    if [[ "$OLLAMA_ANSWER" =~ ^[Yy]$ ]]; then
        echo "OLLAMA_ENABLED=true" >> "$ENV_FILE"
        echo "INTERNAL_LLM_PROVIDER=ollama" >> "$ENV_FILE"
        echo "INTERNAL_LLM_MODEL=$OLLAMA_DEFAULT_MODEL" >> "$ENV_FILE"
        if [ "${CERID_OLLAMA_IMAGE:-}" != "native" ]; then
            echo "OLLAMA_URL=http://cerid-ollama:11434" >> "$ENV_FILE"
        fi
        OLLAMA_CONFIGURED="true"
        echo "  [ollama] Enabled — will start with stack"
    else
        echo "OLLAMA_ENABLED=false" >> "$ENV_FILE"
        OLLAMA_CONFIGURED="false"
        echo "  [ollama] Skipped — enable later in Settings or re-run with OLLAMA_ENABLED=true"
    fi
fi

if [ "$OLLAMA_CONFIGURED" = "true" ] && [ "${CERID_OLLAMA_IMAGE:-}" != "native" ]; then
    OLLAMA_PROFILE="--profile ollama"
fi

# Ensure archive directory exists (MCP mounts it read-only)
ARCHIVE_DIR="${HOME}/cerid-archive"
if [ ! -d "$ARCHIVE_DIR" ] && [ ! -L "$ARCHIVE_DIR" ]; then
    echo "[setup] Creating archive directory at $ARCHIVE_DIR"
    mkdir -p "$ARCHIVE_DIR"/{coding,finance,projects,personal,general,inbox}
fi

# --- Detect LAN IP for remote access (iPad, other machines) ---
detect_lan_ip() {
    # Cross-platform LAN IP detection
    # 1. Linux: ip route (most reliable on Linux/WSL)
    if command -v ip &>/dev/null; then
        local ip_route
        ip_route=$(ip -4 route get 1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
        [ -n "$ip_route" ] && echo "ip-route:$ip_route" && return
    fi
    # 2. macOS: ipconfig on common interfaces
    if command -v ipconfig &>/dev/null; then
        for iface in en0 en1 en2 en3 en4 en5; do
            local ip
            ip=$(ipconfig getifaddr "$iface" 2>/dev/null) && [ -n "$ip" ] && echo "$iface:$ip" && return
        done
        # Fallback: first routable IPv4 from ifconfig (skip loopback, link-local, Docker)
        local scan_ip
        scan_ip=$(ifconfig 2>/dev/null | grep 'inet ' | grep -v '127\.' | grep -v '169\.254\.' | grep -v '172\.17\.' | awk '{print $2}' | head -1)
        [ -n "$scan_ip" ] && echo "ifconfig-scan:$scan_ip" && return
    fi
    # 3. Linux fallback: hostname -I
    if command -v hostname &>/dev/null; then
        local linux_ip
        linux_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
        [ -n "$linux_ip" ] && echo "hostname:$linux_ip" && return
    fi
    echo ""
}

if [ -z "${CERID_HOST:-}" ]; then
    _detected=$(detect_lan_ip)
    if [ -n "$_detected" ]; then
        _host_source="${_detected%%:*}"
        export CERID_HOST="${_detected#*:}"
    else
        _host_source="fallback"
        export CERID_HOST="localhost"
        echo "[net] WARNING: Could not detect LAN IP. LAN access will not work."
        echo "  Fix: Set CERID_HOST=<your-ip> in .env or export it before running this script."
    fi
else
    _host_source="env-override"
fi
echo "[net] CERID_HOST=$CERID_HOST (source: $_host_source)"

# LAN access is an explicit opt-in. Materialize the relevant settings from .env
# (the script reads specific keys; it does not source the whole file) so that
# `CERID_LAN_MODE=true` in .env actually takes effect.
for _k in CERID_LAN_MODE CERID_BIND_ADDR CERID_API_KEY CERID_PORTAL_PASSWORD CERID_GATEWAY CERID_TAILSCALE CERID_PORT_TAILNET; do
  if [ -z "${!_k:-}" ] && [ -f "$ENV_FILE" ]; then
    printf -v "$_k" '%s' "$(grep -s "^${_k}=" "$ENV_FILE" | head -1 | cut -d'=' -f2- || echo "")"
  fi
done

# When LAN access is enabled, bind the host-facing services (MCP + GUI) to all
# interfaces. The datastores (Neo4j/Chroma/Redis) stay pinned to 127.0.0.1 in
# docker-compose.yml regardless — clients only ever need the MCP API + GUI.
if [[ -n "$CERID_HOST" && "$CERID_HOST" != "localhost" && "$CERID_HOST" != "127.0.0.1" ]]; then
  if [[ "${CERID_LAN_MODE:-}" == "true" ]]; then
    # SECURITY GATE: never expose the knowledge base to the network without auth.
    if [[ -z "${CERID_API_KEY:-}" ]]; then
      echo "[FATAL] CERID_LAN_MODE=true requires CERID_API_KEY to be set."
      echo "        Refusing to expose an unauthenticated knowledge base on the LAN."
      echo "        Generate a key:  openssl rand -hex 32"
      echo "        Then add to .env: CERID_API_KEY=<key>   (and set it in the desktop client)"
      exit 1
    fi
    export CERID_BIND_ADDR="${CERID_BIND_ADDR:-0.0.0.0}"
    export CERID_API_KEY
    # HTTPS on by default for LAN (Caddy self-signed); set CERID_GATEWAY=false to opt out.
    if [[ -z "${CERID_GATEWAY:-}" ]]; then
      export CERID_GATEWAY="true"
    fi
    echo "[net] LAN mode ON — MCP(${CERID_PORT_MCP}) + GUI(${CERID_PORT_GUI}) bind to 0.0.0.0."
    echo "      Datastores stay on 127.0.0.1. Auth: X-API-Key required (CERID_API_KEY set)."
    if [[ "${CERID_GATEWAY:-}" == "true" ]]; then
      echo "      HTTPS: Caddy gateway at https://${CERID_HOST} (self-signed; trust its CA on clients)."
    else
      echo "      HTTPS disabled (CERID_GATEWAY=false) — traffic + API key travel in cleartext."
    fi
  else
    echo "    LAN IP detected ($CERID_HOST) but CERID_LAN_MODE is not set."
    echo "    Services will bind to 127.0.0.1 only. Set CERID_LAN_MODE=true in .env to enable LAN access."
  fi
fi

# The web port adds the API key to /api/mcp/* only after a session check.
# With no password, that session is a cookie issued to the GUI on localhost
# (or the caller sends the key). A network bind still needs a password: the
# cookie is not issued for any other host.
case "${CERID_BIND_ADDR:-127.0.0.1}" in
  127.0.0.1|localhost|::1)
    if [[ -z "${CERID_PORTAL_PASSWORD:-}" ]]; then
      echo "[net] WARNING: CERID_PORTAL_PASSWORD is not set."
      echo "      The GUI on localhost still works: this port gives it a session cookie."
      echo "      A bare request to /api/mcp/* on port ${CERID_PORT_GUI} gets 401."
      echo "      Scripts must send X-API-Key themselves. LAN access needs CERID_PORTAL_PASSWORD."
      echo "      Generate one with: openssl rand -hex 24"
    fi
    ;;
  *)
    if [[ -z "${CERID_PORTAL_PASSWORD:-}" ]]; then
      echo "[FATAL] Binding to ${CERID_BIND_ADDR} requires CERID_PORTAL_PASSWORD to be set."
      echo "        Refusing to put the web port (${CERID_PORT_GUI}) on the network without a sign-in:"
      echo "        after sign-in it adds the API key to /api/mcp/*."
      echo "        Generate a password:  openssl rand -hex 24"
      echo "        Then add to .env: CERID_PORTAL_PASSWORD=<password>"
      exit 1
    fi
    ;;
esac

# ── Tailscale trusted interface (opt-in) ────────────────────────────────
# Fronts the suite portal over the tailnet with real TLS at a DEDICATED HTTPS
# port (default 8443) so any existing `tailscale serve` config on :443 is left
# untouched. Trust = tailnet membership + verified Tailscale identity (no
# password). Serve only — never funnel. Proxies to the host-local Caddy tailnet
# listener on 127.0.0.1:${CERID_PORT_TAILNET}. No-op unless CERID_TAILSCALE=true,
# and tolerant of a missing/inactive tailscale CLI (so it never blocks startup
# — important: this script is synced to the public repo).
if [[ "${CERID_TAILSCALE:-}" == "true" ]]; then
  _ts_port="${CERID_PORT_TAILNET:-8443}"
  if ! command -v tailscale >/dev/null 2>&1; then
    echo "[tailscale] CERID_TAILSCALE=true but the 'tailscale' CLI is not on PATH — skipping."
  elif [[ "$(tailscale status --json 2>/dev/null | sed -n 's/.*"BackendState"[: ]*"\([^"]*\)".*/\1/p' | head -1)" != "Running" ]]; then
    echo "[tailscale] CERID_TAILSCALE=true but tailscaled is not Running — skipping. Run 'tailscale up' first."
  else
    _ts_host="$(tailscale status --json 2>/dev/null | sed -n 's/.*"DNSName"[: ]*"\([^"]*\)".*/\1/p' | head -1 | sed 's/\.$//')"
    if tailscale serve --bg --https="${_ts_port}" "http://127.0.0.1:${_ts_port}" >/dev/null 2>&1; then
      echo "[tailscale] trusted interface ON — https://${_ts_host}:${_ts_port} (tailnet-only, real TLS, identity-trusted)"
    else
      echo "[tailscale] 'tailscale serve' failed — check 'tailscale serve status'."
    fi
  fi
fi

# Runtime MCP URL for the web container: always the relative proxy path
# ("/api/mcp", served by nginx and the Caddy gateway) so the UI calls the API
# SAME-ORIGIN — no CORS, works over HTTPS, nginx injects X-API-Key, and the
# tailnet and desktop remote clients (which load this same served UI) inherit
# it. An absolute http://${CERID_HOST}:${CERID_PORT_MCP} broke every loopback
# stack on a host with a LAN IP: the browser dialled the LAN address while the
# API listened on 127.0.0.1 only.
export VITE_MCP_URL="/api/mcp"
# Absolute MCP URL for the LAN reachability probe below. /health/ping, not
# /health: the informative health payload (pack registry path, KB domains,
# internal inference URL) requires X-API-Key once the server binds off
# loopback, which is exactly what LAN mode does. /health/ping is the
# unconditionally exempt liveness probe — the same one the container
# HEALTHCHECK uses — and reachability is all this probe asks about.
_MCP_LAN_HEALTH_URL="http://${CERID_HOST}:${CERID_PORT_MCP}/health/ping"

# Surface the API key to the web container so the served UI carries X-API-Key.
# Without this, every browser/remote-client API call 401s when auth is on.
# Empty when no key is configured (local single-host use needs none).
export VITE_CERID_API_KEY="${CERID_API_KEY:-}"

# Force-recreate web container if VITE_MCP_URL changed (prevents stale IP bug)
WEB_RECREATE=""
CURRENT_MCP_URL=$(docker exec cerid-web cat /usr/share/nginx/html/env-config.js 2>/dev/null \
    | grep 'VITE_MCP_URL' | sed 's/.*VITE_MCP_URL: *"\([^"]*\)".*/\1/' || echo "")
if [ -n "$CURRENT_MCP_URL" ] && [ "$CURRENT_MCP_URL" != "$VITE_MCP_URL" ]; then
    echo "[net] MCP URL changed ($CURRENT_MCP_URL -> $VITE_MCP_URL), will recreate web container"
    WEB_RECREATE="--force-recreate"
fi

# Create the external Docker network that ALL compose files reference.
# Previously the root docker-compose.yml used "driver: bridge" which silently
# created a project-scoped "cerid-ai_llm-network" instead of reusing this
# network, splitting infra containers from MCP/web.  Now that the root compose
# also declares "external: true", this line is required for both unified and
# legacy startup modes.
docker network create llm-network 2>/dev/null || true

if [ -n "$BUILD_FLAG" ]; then
    echo "[build] Rebuilding images with local Dockerfiles..."
fi

UNIFIED_COMPOSE="$CERID_ROOT/docker-compose.yml"
LIGHTWEIGHT_OVERRIDE="$CERID_ROOT/docker-compose.lightweight.yml"

# Generate lightweight compose override (removes Neo4j dependency from mcp-server)
if [ "$LIGHTWEIGHT_MODE" = "true" ]; then
    cat > "$LIGHTWEIGHT_OVERRIDE" <<'LEOF'
# Auto-generated by start-cerid.sh for CERID_LIGHTWEIGHT=true
# Removes Neo4j service and dependency from mcp-server
services:
  neo4j:
    profiles: ["disabled"]
  mcp-server:
    depends_on:
      chromadb:
        condition: service_healthy
      redis:
        condition: service_healthy
LEOF
fi

# Ensure Docker bind-mount directories exist on the host.
# If these are missing, Docker creates them as root-owned dirs and services
# (especially ChromaDB's SQLite) fail with write permission errors.
# shellcheck source=lib/data-root.sh
source "$CERID_ROOT/scripts/lib/data-root.sh"
DATA_ROOT="$(cerid_data_root "$CERID_ROOT" "$ENV_FILE")"
# A configured root that is missing (volume unmounted) stops here: mkdir -p would
# build a stray empty tree on the boot disk and the stack would start on no data.
if ! _dr_err="$(cerid_data_root_check "$CERID_ROOT" "$ENV_FILE")"; then
    echo "ERROR: $_dr_err" >&2
    exit 1
fi
mkdir -p "$DATA_ROOT/chroma" "$DATA_ROOT/neo4j" "$DATA_ROOT/redis"

# Conflict preflight — a container from a DIFFERENT compose project or working
# dir (e.g. the public mirror run from its own clone) can hold our exact
# container_names while RUNNING, which cleanup_zombies (stopped-only) misses and
# `docker compose up` then dies on with a raw daemon error. Detect + reclaim
# (or abort with a precise fix) before we ever reach compose.
# Project identity is the basename of the repo dir — `cerid-ai-internal` here,
# `cerid-ai` in the public mirror. This file syncs verbatim to both, so it must
# NOT hardcode a name (see the docker-compose.yml note). Compose derives the same
# default from the compose file's dir, so OUR_PROJECT stays in step with it.
EXPECTED_PROJECT="$(basename "$CERID_ROOT")"
OUR_PROJECT="${COMPOSE_PROJECT_NAME:-$EXPECTED_PROJECT}"
# Identity assertion — a stale exported COMPOSE_PROJECT_NAME that doesn't match
# this repo's dir would repoint the whole stack (and its bind mounts) at a
# foreign project: the 2026-06-07 cross-wiring class. Refuse it.
if [ "$OUR_PROJECT" != "$EXPECTED_PROJECT" ]; then
    if [ -n "$FORCE_FLAG" ]; then
        echo "[identity] --force: launching as project '$OUR_PROJECT' (dir basename is '$EXPECTED_PROJECT')."
    else
        echo "Error: COMPOSE_PROJECT_NAME='$OUR_PROJECT' does not match this repo's" >&2
        echo "       directory ('$EXPECTED_PROJECT'). A mismatched project name repoints" >&2
        echo "       the stack and its data mounts at a foreign project. Unset" >&2
        echo "       COMPOSE_PROJECT_NAME or pass --force to override." >&2
        exit 1
    fi
fi
REQUIRED_NAMES=$(docker compose -f "$UNIFIED_COMPOSE" --env-file "$ENV_FILE" config --format json 2>/dev/null \
    | python3 -c 'import sys,json; d=json.load(sys.stdin); print(" ".join(s["container_name"] for s in d.get("services",{}).values() if s.get("container_name")))' 2>/dev/null || true)
# Fallback to the canonical set if config derivation is unavailable.
[ -z "$REQUIRED_NAMES" ] && REQUIRED_NAMES="ai-companion-neo4j ai-companion-chroma ai-companion-redis ai-companion-mcp cerid-web cerid-sso cerid-rspamd"
if ! detect_conflicts "$OUR_PROJECT" "$CERID_ROOT" $REQUIRED_NAMES; then
    if [ -n "$FORCE_FLAG" ]; then
        echo "[conflict] --force set — proceeding anyway (compose up may still fail)."
    else
        exit 1
    fi
fi
detect_port_conflicts "${CERID_PORT_GUI}" "${CERID_PORT_MCP}" "${CERID_PORT_NEO4J}" \
    "${CERID_PORT_NEO4J_BOLT}" "${CERID_PORT_CHROMA}" "${CERID_PORT_REDIS}"

# Data-dir collision preflight — refuse to start if a foreign running container
# already bind-mounts a store we'd open (two procs on one Redis AOF / Neo4j store
# corrupt it). This is the corruption half of the 2026-06-07 cross-wiring; the
# name half is handled by detect_conflicts above.
if ! detect_datadir_conflicts "$OUR_PROJECT" "$CERID_ROOT" \
        "$DATA_ROOT/redis" "$DATA_ROOT/neo4j" "$DATA_ROOT/chroma"; then
    if [ -n "$FORCE_FLAG" ]; then
        echo "[datadir] --force set — proceeding anyway (data CORRUPTION is likely)."
    else
        exit 1
    fi
fi

# Redis AOF self-heal — repair a corrupt append-only file before compose up so a
# crash-loop can't strand mcp/web in `Created` with no signal.
ensure_redis_aof_healthy "$DATA_ROOT/redis"

# Zombie-container cleanup — any ai-companion-*/cerid-* container in
# Exited/Dead/Created state holds its name, causing `docker compose up`
# to fail with an opaque conflict error. Remove them up front.
cleanup_zombies

# Generate VERSION file from pyproject.toml for Docker build
echo "[build] Generating src/mcp/VERSION file..."
make version-file

if [ -z "$LEGACY_FLAG" ] && [ -f "$UNIFIED_COMPOSE" ]; then
    # An ARRAY, not a string: these hold absolute paths, and this repo lives
    # under "/Volumes/Level 1/…". A string expanded unquoted below splits at
    # that space and docker receives "/Volumes/Level" as the compose file —
    # "unknown docker command: compose 1/Develop/…". The flag-only variables
    # further down carry no paths and stay word-split on purpose.
    COMPOSE_FILES=(-f "$UNIFIED_COMPOSE")
    if [ "$LIGHTWEIGHT_MODE" = "true" ]; then
        COMPOSE_FILES+=(-f "$LIGHTWEIGHT_OVERRIDE")
        echo "[unified] Starting services via docker-compose.yml + lightweight override..."
        echo "  Startup order: ChromaDB, Redis → MCP → Web (Neo4j SKIPPED)"
    else
        echo "[unified] Starting all services via root docker-compose.yml..."
        echo "  Startup order: Neo4j, ChromaDB, Redis → MCP → Web"
    fi
    echo "  (depends_on healthchecks enforce correct ordering)"
    docker compose "${COMPOSE_FILES[@]}" --env-file "$ENV_FILE" $OLLAMA_PROFILE up -d $BUILD_FLAG $WEB_RECREATE
else
    # --- Legacy 4-step startup (preserved for backward compatibility) ---
    echo "[legacy] Starting services in 4-step order..."
    if [ "$LIGHTWEIGHT_MODE" = "true" ]; then
        echo "[1/3] Starting Infrastructure (ChromaDB, Redis — Neo4j SKIPPED)..."
        docker compose -f "$CERID_ROOT/stacks/infrastructure/docker-compose.yml" --env-file "$ENV_FILE" up -d chromadb redis redis-exporter
    else
        echo "[1/3] Starting Infrastructure (Neo4j, ChromaDB, Redis)..."
        docker compose -f "$CERID_ROOT/stacks/infrastructure/docker-compose.yml" --env-file "$ENV_FILE" up -d
    fi

    echo "[2/3] Starting MCP Server..."
    docker compose -f "$CERID_ROOT/src/mcp/docker-compose.yml" --env-file "$ENV_FILE" up -d $BUILD_FLAG

    echo "[3/3] Starting React GUI..."
    docker compose -f "$CERID_ROOT/src/web/docker-compose.yml" --env-file "$ENV_FILE" up -d $BUILD_FLAG $WEB_RECREATE
    # The web port refuses API calls until its sign-in service answers.
    docker compose -f "$UNIFIED_COMPOSE" --env-file "$ENV_FILE" up -d --no-deps cerid-sso
fi

# cerid-sso runs the bind-mounted stacks/sso/sso.py on the stock python image, so
# --build never changes its image or config and compose leaves the old process
# running: the 1.0.8 sign-in limiter was on disk and not in effect until a
# manual restart. Sessions live in signed cookies, so a restart drops none.
if [ -n "$BUILD_FLAG" ]; then
    docker restart cerid-sso >/dev/null \
        || echo "[build] WARNING: could not restart cerid-sso; it may still run the previous sso.py"
fi

# Optional: Caddy reverse proxy for local HTTPS
GATEWAY_ENABLED=$(grep -s '^CERID_GATEWAY=true' "$ENV_FILE" 2>/dev/null || echo "")
if [ -n "${GATEWAY_ENABLED}" ] || [ "${CERID_GATEWAY:-}" = "true" ]; then
    echo "[6/6] Starting Caddy Gateway (HTTPS)..."
    docker compose -f "$CERID_ROOT/stacks/gateway/docker-compose.yml" --env-file "$ENV_FILE" up -d
    # Hub collector is LaunchAgent-hosted (internal). Warn only — never exit.
    if ! curl -sf -o /dev/null "http://127.0.0.1:${CERID_PORT_HUB:-8450}/__hub/status.json" 2>/dev/null; then
        echo "[hub] collector not listening on :8450 — launchctl bootstrap the Hub agent"
    fi
fi

# Optional: Cloudflare Tunnel for public demos
TUNNEL_TOKEN=$(grep -s '^CLOUDFLARE_TUNNEL_TOKEN=' "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || echo "")
if [ -n "${TUNNEL_TOKEN}" ] && [ "${TUNNEL_TOKEN}" != "" ]; then
    echo "[7/7] Starting Cloudflare Tunnel..."
    docker compose -f "$CERID_ROOT/stacks/tunnel/docker-compose.yml" --env-file "$ENV_FILE" up -d
fi

echo ""
echo "Waiting for services to initialize..."

wait_for_service() {
    local name="$1" url="$2" max_wait="${3:-60}" interval="${4:-3}"
    local elapsed=0
    while [ "$elapsed" -lt "$max_wait" ]; do
        if curl -sf -o /dev/null "$url" 2>/dev/null; then
            return 0
        fi
        sleep "$interval"
        elapsed=$((elapsed + interval))
    done
    return 1
}

CRITICAL_FAIL=0

if [ "$LIGHTWEIGHT_MODE" = "true" ]; then
    echo "  Neo4j... SKIPPED (lightweight mode)"
else
    echo -n "  Neo4j..."
    wait_for_service "Neo4j" "http://127.0.0.1:${CERID_PORT_NEO4J}" 60 && echo " ready" || echo " timeout"
fi
echo -n "  ChromaDB..."
wait_for_service "ChromaDB" "http://127.0.0.1:${CERID_PORT_CHROMA}/api/v2/heartbeat" 30 && echo " ready" || echo " timeout"
echo -n "  MCP..."
wait_for_service "MCP" "http://localhost:${CERID_PORT_MCP}/health/ping" 90 && echo " ready" || { echo " timeout"; CRITICAL_FAIL=1; }
echo -n "  React GUI..."
wait_for_service "React GUI" "http://localhost:${CERID_PORT_GUI}" 60 && echo " ready" || { echo " timeout"; CRITICAL_FAIL=1; }

# Ollama: wait for service + pull default model
if [ -n "$OLLAMA_PROFILE" ]; then
    echo -n "  Ollama..."
    if wait_for_service "Ollama" "http://127.0.0.1:11434/api/tags" 60; then
        echo " ready"
        # Pull default model if not already present
        local_models=$(curl -sf http://127.0.0.1:11434/api/tags 2>/dev/null | grep -c "$OLLAMA_DEFAULT_MODEL" || echo "0")
        if [ "$local_models" = "0" ]; then
            echo "  [ollama] Pulling $OLLAMA_DEFAULT_MODEL (~1GB)..."
            docker exec cerid-ollama ollama pull "$OLLAMA_DEFAULT_MODEL" 2>&1 | tail -1
        else
            echo "  [ollama] Model $OLLAMA_DEFAULT_MODEL already available"
        fi
    else
        echo " timeout (Ollama will be available later)"
    fi
elif [ "$OLLAMA_CONFIGURED" = "true" ] && [ "${CERID_OLLAMA_IMAGE:-}" = "native" ]; then
    # macOS native Ollama — check if it's running
    # OLLAMA_URL is the containers' address for the host's model server
    # (host.docker.internal), which does not resolve on the host itself, so
    # this probe reported a running server as down. Whichever server listens
    # there (the MLX server on the Mac Studio, quenchforge on the Mac Pro) is
    # started by its own LaunchAgent; `ollama serve` would fight it for the port.
    echo -n "  Local model server..."
    OLLAMA_NATIVE_URL=$(grep -s '^OLLAMA_URL=' "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || true)
    OLLAMA_HOST_URL=$(printf '%s' "${OLLAMA_NATIVE_URL:-http://localhost:11434}" | sed 's#host\.docker\.internal#localhost#')
    if wait_for_service "Local model server" "${OLLAMA_HOST_URL}/api/tags" 5 1; then
        echo " ready"
    else
        echo " not answering at ${OLLAMA_HOST_URL} (restart its LaunchAgent: com.sunrunner.cerid-mlx on the Mac Studio, com.cerid.quenchforge on the Mac Pro)"
    fi
fi

# Validate LAN reachability (the bug that prompted Phase 27). Only LAN mode
# binds off loopback, so only LAN mode can be reachable at ${CERID_HOST}.
if [ "$CERID_HOST" != "localhost" ] && [[ "${CERID_LAN_MODE:-}" == "true" ]]; then
    echo -n "  MCP (LAN)..."
    if wait_for_service "MCP-LAN" "${_MCP_LAN_HEALTH_URL}" 10 2; then
        echo " ready"
    else
        echo " UNREACHABLE"
        echo ""
        echo "  WARNING: MCP is healthy on localhost but not at ${_MCP_LAN_HEALTH_URL}"
        echo "  The React GUI will show 'Checking...' on other devices."
        echo "  Possible causes:"
        echo "    - macOS firewall blocking port $CERID_PORT_MCP"
        echo "    - VPN routing preventing LAN access"
        echo "    - Detected IP ($CERID_HOST) is incorrect — set CERID_HOST in .env"
    fi
fi

echo ""
echo "=== Service Status ==="
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"

echo ""
echo "=== Quick Health Check ==="

# All probes below delegate to scripts/lib/healthcheck.sh so that start-cerid
# and validate-env stay in lockstep. The library handles:
#   - Redis: authenticated PING via `docker exec`, honoring REDIS_PASSWORD
#   - Neo4j:  authenticated Cypher probe (not just HTTP, which ignores auth)

check_http "MCP"       "http://localhost:${CERID_PORT_MCP}/health/ping" || true
check_http "React GUI" "http://localhost:${CERID_PORT_GUI}"        || true

if [ "$LIGHTWEIGHT_MODE" = "true" ]; then
    skip "Neo4j — lightweight mode"
else
    check_neo4j ai-companion-neo4j "${NEO4J_USER:-neo4j}" "${NEO4J_PASSWORD:-}" || true
fi

check_http  "ChromaDB" "http://localhost:${CERID_PORT_CHROMA}/api/v2/heartbeat" || true
check_redis ai-companion-redis "${REDIS_PASSWORD:-}" || true

echo ""
echo "=== Access URLs ==="
echo "React GUI: http://localhost:${CERID_PORT_GUI}"
echo "MCP Docs:  http://localhost:${CERID_PORT_MCP}/docs"
if [ "$CERID_HOST" != "localhost" ] && [[ "${CERID_LAN_MODE:-}" == "true" ]]; then
    echo ""
    echo "=== LAN Access (iPad / other devices) ==="
    echo "React GUI: http://${CERID_HOST}:${CERID_PORT_GUI}"
    echo "MCP API:   http://${CERID_HOST}:${CERID_PORT_MCP}"
    if [ -n "${GATEWAY_ENABLED}" ] || [ "${CERID_GATEWAY:-}" = "true" ]; then
        echo "HTTPS:     https://${CERID_HOST} (Caddy, self-signed cert)"
    fi
fi

# Clean up generated lightweight override
if [ -f "$LIGHTWEIGHT_OVERRIDE" ]; then
    rm -f "$LIGHTWEIGHT_OVERRIDE"
fi

# A rebuild re-tags the images and leaves the previous ones dangling (about
# 10 GB for mcp-server each time); nothing else removes them, and on 2026-10-01
# they filled the Docker VM and took a sibling stack's Postgres down. Dangling
# only, as in scripts/ci/docker-gate.sh: never `-a`, never `system prune`. Only
# after a healthy start, so a failed rebuild keeps the previous image to re-tag.
if [ -n "$BUILD_FLAG" ] && [ "$CRITICAL_FAIL" -eq 0 ]; then
    echo ""
    echo "[build] Removing dangling images left by the rebuild..."
    docker image prune -f || echo "[build] WARNING: docker image prune failed; dangling images remain (see docker system df)"
fi

if [ "$CRITICAL_FAIL" -ne 0 ]; then
    echo ""
    echo "WARNING: One or more critical services failed to start. Check logs with:"
    echo "  docker logs <container-name>"
    exit 2
fi
