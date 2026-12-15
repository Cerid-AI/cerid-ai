#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

# Cerid AI - Environment Validation
# Run before starting work to verify the stack is ready.
#
# Usage:
#   ./scripts/validate-env.sh          # full validation
#   ./scripts/validate-env.sh --quick  # containers plus sidecar, rerank, embeddings
#   ./scripts/validate-env.sh --fix    # auto-start missing infrastructure

CERID_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Honour an already-set CERID_ENV_FILE so a fixture can be injected.
# Unset keeps the historical repo-root .env. The export below is unchanged.
ENV_FILE="${CERID_ENV_FILE:-$CERID_ROOT/.env}"
AGE_KEY="${CERID_AGE_KEY:-$HOME/.config/cerid/age-key.txt}"

# Counters are shared with the healthcheck library (which increments them
# via pass/fail/warn). Initialize BEFORE sourcing.
PASS=0
FAIL=0

# Shared health-check library — single source of truth for container,
# HTTP, Redis (auth-aware), and Neo4j (Cypher) probes.
export CERID_ENV_FILE="$ENV_FILE"
# shellcheck source=lib/healthcheck.sh
source "$CERID_ROOT/scripts/lib/healthcheck.sh"

QUICK=false
FIX=false

for arg in "$@"; do
    case "$arg" in
        --quick) QUICK=true ;;
        --fix)   FIX=true ;;
        *)
            echo "Unknown option: $arg"
            echo "Usage: $0 [--quick] [--fix]"
            exit 1
            ;;
    esac
done

# Cross-platform readlink — GNU readlink -f works on Linux, BSD readlink on macOS
resolve_link() {
    if readlink -f "$1" &>/dev/null; then
        readlink -f "$1"  # GNU readlink (Linux)
    else
        readlink "$1"      # BSD readlink (macOS)
    fi
}

echo "=== Cerid AI Environment Validation ==="
echo ""

# ── Check 0: disk headroom ────────────────────────────────────────────────────
# On 2026-08-14 the boot volume reached 100% (990 MB free of 808 GB) and Docker
# Desktop responded by shutting its VM down GRACEFULLY — no crash, no OOM, just
# a stack that was gone and a build that hung for 14 hours against a dead
# engine. Docker.raw living on an external volume does not help; the engine
# still writes its own state to the boot disk. Cheap to check, expensive to miss.
DISK_FREE_GB=$(df -g / 2>/dev/null | awk 'NR==2 {print $4}')
if [ -n "$DISK_FREE_GB" ]; then
    if [ "$DISK_FREE_GB" -lt 20 ]; then
        fail "Boot volume has ${DISK_FREE_GB}GB free (<20GB) — Docker shuts its VM down on ENOSPC; reclaim before starting the stack"
    else
        pass "Boot volume has ${DISK_FREE_GB}GB free"
    fi
fi

# ── Check 1: Docker daemon ────────────────────────────────────────────────────
if docker info > /dev/null 2>&1; then
    pass "Docker daemon is running"
else
    fail "Docker daemon is not running — start Docker Desktop or 'sudo systemctl start docker'"
fi

# ── Check 2: llm-network ──────────────────────────────────────────────────────
if docker network inspect llm-network > /dev/null 2>&1; then
    pass "Docker network 'llm-network' exists"
else
    if [ "$FIX" = true ]; then
        if docker network create llm-network > /dev/null 2>&1; then
            pass "Docker network 'llm-network' created (--fix)"
        else
            fail "Docker network 'llm-network' could not be created"
        fi
    else
        fail "Docker network 'llm-network' not found — run: docker network create llm-network"
    fi
fi

if [ "$QUICK" = false ]; then

    # ── Check 3: .env file and required vars ──────────────────────────────────
    if [ -f "$ENV_FILE" ]; then
        pass ".env file present at repo root"
        MISSING_VARS=()
        for var in NEO4J_PASSWORD OPENROUTER_API_KEY; do
            if ! grep -qE "^${var}=.+" "$ENV_FILE" 2>/dev/null; then
                MISSING_VARS+=("$var")
            fi
        done
        if [ ${#MISSING_VARS[@]} -eq 0 ]; then
            pass ".env contains required vars (NEO4J_PASSWORD, OPENROUTER_API_KEY)"
        else
            fail ".env is missing or has empty required vars: ${MISSING_VARS[*]}"
        fi
    else
        if [ -f "$CERID_ROOT/.env.age" ]; then
            warn ".env not found but .env.age exists — run: ./scripts/env-unlock.sh"
            fail ".env file not present (encrypted backup exists)"
        else
            fail ".env file not found at $ENV_FILE — copy .env.example and fill in values"
        fi
    fi

    # ── Check 4: age installed + key file (only relevant when encrypted .env.age exists) ──
    # Preserved from Charlie's guard — dev machines without encrypted backup
    # don't fail just because `age` is absent.
    if [ -f "$CERID_ROOT/.env.age" ]; then
        if command -v age > /dev/null 2>&1; then
            pass "'age' encryption tool is installed"
        else
            warn "'age' is not installed — secret encryption unavailable (brew install age)"
        fi

        if [ -f "$AGE_KEY" ]; then
            pass "age key file exists at $AGE_KEY"
        else
            warn "age key not found at $AGE_KEY — run: age-keygen -o $AGE_KEY"
        fi
    fi

fi  # end !QUICK for checks 3–4

# ── Check 5: Infrastructure containers ───────────────────────────────────────
# Container state + health (neo4j, chroma, redis). Uses the shared library so
# validate-env and start-cerid agree on what "healthy" means.
INFRA_COMPOSE="$CERID_ROOT/stacks/infrastructure/docker-compose.yml"
INFRA_CONTAINERS=(ai-companion-neo4j ai-companion-chroma ai-companion-redis)

for container in "${INFRA_CONTAINERS[@]}"; do
    if check_container "$container"; then
        continue
    fi
    if [ "$FIX" = true ]; then
        warn "Container $container not healthy — attempting auto-start (--fix)..."
        if docker compose -f "$INFRA_COMPOSE" --env-file "$ENV_FILE" up -d > /dev/null 2>&1; then
            pass "Infrastructure stack started via --fix (verify health in ~30s)"
            break  # siblings come up as a group
        else
            fail "Failed to auto-start infrastructure via $INFRA_COMPOSE"
            break
        fi
    else
        warn "Remediation: ./scripts/start-cerid.sh  (or re-run with --fix)"
    fi
done

# Authenticated Redis PING — catches the case where the container is healthy
# but REDIS_PASSWORD is wrong / stale. This is the check that used to be wrong
# in start-cerid.sh (reported UNREACHABLE). Now both scripts run the same probe.
if [ "$(_hc_container_status ai-companion-redis)" = "running" ]; then
    check_redis ai-companion-redis "${REDIS_PASSWORD:-}" || true
fi

# Authenticated Neo4j Cypher probe — same smoke test deps.py runs on startup.
if [ "$(_hc_container_status ai-companion-neo4j)" = "running" ]; then
    check_neo4j ai-companion-neo4j "${NEO4J_USER:-neo4j}" "${NEO4J_PASSWORD:-}" || true
fi

# ── Check 6: MCP container ────────────────────────────────────────────────────
if ! check_container ai-companion-mcp; then
    if [ "$FIX" = true ]; then
        warn "Container ai-companion-mcp not healthy — attempting auto-start (--fix)..."
        if docker compose -f "$CERID_ROOT/src/mcp/docker-compose.yml" --env-file "$ENV_FILE" up -d > /dev/null 2>&1; then
            pass "MCP stack started via --fix"
        else
            fail "Failed to auto-start MCP stack"
        fi
    else
        warn "Remediation: ./scripts/start-cerid.sh"
    fi
fi

# ── Optional: Ollama check ─────────────────────────────────────────────────
OLLAMA_ENABLED_VAL=$(grep -s '^OLLAMA_ENABLED=true' "$ENV_FILE" 2>/dev/null || echo "")
if [ -n "$OLLAMA_ENABLED_VAL" ]; then
    ollama_container_status="$(_hc_container_status cerid-ollama)"
    if [ "$ollama_container_status" = "running" ]; then
        check_container cerid-ollama || true
    elif [ "$ollama_container_status" = "missing" ]; then
        # Native Ollama on macOS lives outside Docker — probe the HTTP API.
        OLLAMA_URL_VAL=$(grep -s '^OLLAMA_URL=' "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- || echo "http://localhost:11434")
        # host.docker.internal is the container's name for this machine; on the host itself probe loopback.
        HOST_PROBE_URL=${OLLAMA_URL_VAL//host.docker.internal/127.0.0.1}
        if curl -sf --max-time 3 "$HOST_PROBE_URL/api/tags" >/dev/null 2>&1; then
            pass "OLLAMA_URL answers /api/tags at $HOST_PROBE_URL (Ollama-compatible API only; does not check sidecar, reranker or embeddings)"
        else
            warn "Local LLM enabled but not running — start with: launchctl kickstart -k gui/\$UID/com.cerid.quenchforge (quenchforge), or: ollama serve (native ollama), or: docker compose --profile ollama up -d"
        fi
    else
        warn "Container cerid-ollama is $ollama_container_status"
    fi
fi

# ── Sidecar, rerank provider, embedding pair ───────────────────────────────
# Config/reachability probes, same class as the Ollama tags probe, so they
# run under --quick (tests/beta/smoke.sh S-08) as well as the full pass.
#
# inference_config.sidecar_rerank_requested() treats an unset RERANK_PROVIDER
# as auto-detect, not as a request for the sidecar. settings.py does not
# define RERANK_PROVIDER or EMBEDDINGS_PROVIDER. Other readers default those
# strings to "sidecar"; a host that never named the sidecar is not failed
# when nothing listens. A consistent embedding pair follows
# core.utils.embeddings._same_vector_space (org prefix dropped, case folded).
# QUENCHFORGE_EMBED_MODEL has no default. The sidecar/in-process leg loads
# EMBEDDING_MODEL only as a HuggingFace repo id or all-MiniLM-L6-v2.
# Quenchforge health is GET {url}/health (quenchforge_client.quenchforge_health).
# Sidecar health is GET {url}/health (inference_sidecar_client.sidecar_health).
# The runtime URL fallback is OLLAMA_URL then http://localhost:11434
# (quenchforge_client). settings.py's import-time fallback is
# http://host.docker.internal:11434; inference_config.py does not define it.
# Host probes rewrite host.docker.internal to 127.0.0.1.

_trim() {
    printf '%s' "$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

_lower() {
    printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

# Last path segment, lowercased — embeddings._normalise_model_id.
_norm_model() {
    local name
    name="$(_trim "$1")"
    name="${name##*/}"
    printf '%s' "$name" | tr '[:upper:]' '[:lower:]'
}

# Print KEY's trimmed value from $ENV_FILE. Absent → print DEFAULT.
# A present-but-empty assignment stays empty (os.getenv does the same).
_env_get() {
    local key="$1"
    local default="$2"
    local line val
    if [ -f "$ENV_FILE" ]; then
        line=$(grep -s -E "^${key}=" "$ENV_FILE" | head -n 1 || true)
        if [ -n "$line" ]; then
            val="${line#*=}"
            _trim "$val"
            return 0
        fi
    fi
    printf '%s' "$default"
}

# True when KEY is in the file with a non-empty value.
_env_is_set() {
    local key="$1"
    local line val
    [ -f "$ENV_FILE" ] || return 1
    line=$(grep -s -E "^${key}=" "$ENV_FILE" | head -n 1 || true)
    [ -n "$line" ] || return 1
    val="$(_trim "${line#*=}")"
    [ -n "$val" ]
}

# True when the ONNX/chroma leg can load this EMBEDDING_MODEL.
# all-MiniLM-L6-v2 is the Chroma server default (no client download).
# Anything else must be a HuggingFace repo id (org/name); hf_hub_download
# rejects a bare Quenchforge slot name.
_embedding_model_loadable() {
    local model="$1"
    [ -n "$model" ] || return 1
    if [ "$model" = "all-MiniLM-L6-v2" ]; then
        return 0
    fi
    case "$model" in
        */*/*|*[[:space:]]*) return 1 ;;
        */*)
            [ -n "${model%%/*}" ] && [ -n "${model#*/}" ]
            ;;
        *) return 1 ;;
    esac
}

_host_probe_url() {
    printf '%s' "${1//host.docker.internal/127.0.0.1}"
}

# curl -sf so a non-2xx is a miss. --max-time 3 matches check_http.
_http_ok() {
    curl -sf --max-time 3 "$1" >/dev/null 2>&1
}

_load_inference_settings() {
    EMBEDDINGS_PROVIDER_VAL="$(_lower "$(_trim "$(_env_get EMBEDDINGS_PROVIDER "")")")"
    RERANK_PROVIDER_VAL="$(_lower "$(_trim "$(_env_get RERANK_PROVIDER "")")")"
    RERANK_MODE_VAL="$(_lower "$(_trim "$(_env_get RERANK_MODE "cross_encoder")")")"
    INFERENCE_MODE_VAL="$(_lower "$(_trim "$(_env_get INFERENCE_MODE "")")")"
    _SIDECAR_URL_EXPLICIT=0
    if _env_is_set CERID_SIDECAR_URL; then
        SIDECAR_URL="$(_trim "$(_env_get CERID_SIDECAR_URL "")")"
        SIDECAR_URL="${SIDECAR_URL%/}"
        _SIDECAR_URL_EXPLICIT=1
    else
        local port
        port="$(_trim "$(_env_get CERID_SIDECAR_PORT "8889")")"
        if [ -z "$port" ]; then
            port="8889"
        fi
        SIDECAR_URL="http://localhost:${port}"
    fi
    _SIDECAR_PROBED=0
    _SIDECAR_UP=0
    _SIDECAR_PROBE_URL=""
}

_sidecar_is_configured() {
    [ "$RERANK_PROVIDER_VAL" = "sidecar" ] && return 0
    [ "$EMBEDDINGS_PROVIDER_VAL" = "sidecar" ] && return 0
    [ "$INFERENCE_MODE_VAL" = "fastembed-sidecar" ] && return 0
    [ "$_SIDECAR_URL_EXPLICIT" -eq 1 ] && return 0
    return 1
}

_sidecar_requirement() {
    local why=""
    if [ "$RERANK_PROVIDER_VAL" = "sidecar" ]; then
        why="RERANK_PROVIDER=sidecar"
    fi
    if [ "$EMBEDDINGS_PROVIDER_VAL" = "sidecar" ]; then
        if [ -n "$why" ]; then
            why="${why}, EMBEDDINGS_PROVIDER=sidecar"
        else
            why="EMBEDDINGS_PROVIDER=sidecar"
        fi
    fi
    if [ "$INFERENCE_MODE_VAL" = "fastembed-sidecar" ]; then
        if [ -n "$why" ]; then
            why="${why}, INFERENCE_MODE=fastembed-sidecar"
        else
            why="INFERENCE_MODE=fastembed-sidecar"
        fi
    fi
    printf '%s' "$why"
}

_probe_sidecar() {
    if [ "$_SIDECAR_PROBED" -eq 1 ]; then
        return 0
    fi
    _SIDECAR_PROBED=1
    _SIDECAR_PROBE_URL="$(_host_probe_url "${SIDECAR_URL%/}")"
    if _http_ok "${_SIDECAR_PROBE_URL}/health"; then
        _SIDECAR_UP=1
    else
        _SIDECAR_UP=0
    fi
}

_check_embedding_pair() {
    local provider model qf norm_model norm_qf label
    provider="$EMBEDDINGS_PROVIDER_VAL"
    model="$(_trim "$(_env_get EMBEDDING_MODEL "Snowflake/snowflake-arctic-embed-m-v1.5")")"
    case "$provider" in
        quenchforge)
            qf="$(_trim "$(_env_get QUENCHFORGE_EMBED_MODEL "")")"
            if [ -z "$qf" ]; then
                fail "EMBEDDINGS_PROVIDER=quenchforge requires QUENCHFORGE_EMBED_MODEL to be set and to name the same model as EMBEDDING_MODEL (${model:-empty})"
                return 0
            fi
            norm_model="$(_norm_model "$model")"
            norm_qf="$(_norm_model "$qf")"
            if [ "$norm_model" != "$norm_qf" ]; then
                fail "EMBEDDING_MODEL=${model} and QUENCHFORGE_EMBED_MODEL=${qf} are not the same model under EMBEDDINGS_PROVIDER=quenchforge"
                return 0
            fi
            if ! _embedding_model_loadable "$model"; then
                fail "EMBEDDINGS_PROVIDER=quenchforge fallback cannot load EMBEDDING_MODEL=${model} (set EMBEDDING_MODEL to the HuggingFace repo id QUENCHFORGE_EMBED_MODEL=${qf} names)"
                return 0
            fi
            pass "EMBEDDINGS_PROVIDER=quenchforge matches EMBEDDING_MODEL=${model} and QUENCHFORGE_EMBED_MODEL=${qf}"
            ;;
        ""|sidecar|in-process)
            if [ -z "$provider" ]; then
                label="EMBEDDINGS_PROVIDER unset (in-process/default)"
            else
                label="EMBEDDINGS_PROVIDER=${provider}"
            fi
            if ! _embedding_model_loadable "$model"; then
                fail "${label} cannot load EMBEDDING_MODEL=${model:-empty} (sidecar/in-process loads a HuggingFace repo id or all-MiniLM-L6-v2)"
                return 0
            fi
            pass "${label} can load EMBEDDING_MODEL=${model}"
            ;;
        *)
            fail "EMBEDDINGS_PROVIDER=${provider} is not quenchforge, sidecar, or in-process"
            ;;
    esac
}

_check_sidecar() {
    local req
    _sidecar_is_configured || return 0
    _probe_sidecar
    if [ "$_SIDECAR_UP" -eq 1 ]; then
        pass "CERID_SIDECAR_URL answered /health at ${_SIDECAR_PROBE_URL}/health"
        return 0
    fi
    req="$(_sidecar_requirement)"
    if [ -n "$req" ]; then
        fail "CERID_SIDECAR_URL=${SIDECAR_URL} did not answer /health at ${_SIDECAR_PROBE_URL}/health (required by ${req})"
    else
        fail "CERID_SIDECAR_URL=${SIDECAR_URL} did not answer /health at ${_SIDECAR_PROBE_URL}/health"
    fi
}

_quenchforge_base() {
    local url setting
    url="$(_trim "$(_env_get QUENCHFORGE_URL "")")"
    setting="QUENCHFORGE_URL"
    if [ -z "$url" ]; then
        url="$(_trim "$(_env_get OLLAMA_URL "")")"
        if [ -n "$url" ]; then
            setting="OLLAMA_URL"
        else
            url="http://localhost:11434"
            setting="QUENCHFORGE_URL"
        fi
    fi
    url="${url%/}"
    printf '%s\n%s\n' "$setting" "$(_host_probe_url "$url")"
}

_check_rerank_provider() {
    local ce base setting probe_url model
    case "$RERANK_MODE_VAL" in
        cross_encoder) ;;
        none)
            pass "RERANK_MODE=none — rerank provider is not used"
            return 0
            ;;
        llm)
            pass "RERANK_MODE=llm — cross-encoder rerank provider is not probed"
            return 0
            ;;
        "")
            pass "RERANK_MODE is empty — rerank provider is not used"
            return 0
            ;;
        *)
            pass "RERANK_MODE=${RERANK_MODE_VAL} — rerank provider is not used"
            return 0
            ;;
    esac

    case "$RERANK_PROVIDER_VAL" in
        sidecar)
            _probe_sidecar
            if [ "$_SIDECAR_UP" -eq 1 ]; then
                pass "RERANK_PROVIDER=sidecar answered CERID_SIDECAR_URL (${_SIDECAR_PROBE_URL}/health)"
            elif ! _sidecar_is_configured; then
                fail "RERANK_PROVIDER=sidecar did not answer CERID_SIDECAR_URL (${_SIDECAR_PROBE_URL}/health)"
            fi
            ;;
        quenchforge)
            model="$(_trim "$(_env_get QUENCHFORGE_RERANK_MODEL "")")"
            if [ -z "$model" ]; then
                fail "RERANK_PROVIDER=quenchforge requires QUENCHFORGE_RERANK_MODEL to be set (it has no default)"
            fi
            base="$(_quenchforge_base)"
            setting="${base%%$'\n'*}"
            probe_url="${base#*$'\n'}"
            if _http_ok "${probe_url}/health"; then
                if [ -n "$model" ]; then
                    pass "RERANK_PROVIDER=quenchforge answered ${setting} (${probe_url}/health) for QUENCHFORGE_RERANK_MODEL=${model}"
                fi
            else
                fail "RERANK_PROVIDER=quenchforge did not answer ${setting} (${probe_url}/health)"
            fi
            ;;
        in-process)
            ce="$(_trim "$(_env_get RERANK_CROSS_ENCODER_MODEL "cross-encoder/ms-marco-MiniLM-L-6-v2")")"
            if [ -z "$ce" ]; then
                fail "RERANK_PROVIDER=in-process requires RERANK_CROSS_ENCODER_MODEL to be set"
            else
                pass "RERANK_PROVIDER=in-process has RERANK_CROSS_ENCODER_MODEL=${ce}"
            fi
            ;;
        "")
            # Auto-detect: use the sidecar when it answers, otherwise the
            # in-process model. A down sidecar is not a failure here.
            _probe_sidecar
            if [ "$_SIDECAR_UP" -eq 1 ]; then
                pass "RERANK_PROVIDER unset (auto-detect): sidecar answered CERID_SIDECAR_URL (${_SIDECAR_PROBE_URL}/health)"
            else
                ce="$(_trim "$(_env_get RERANK_CROSS_ENCODER_MODEL "cross-encoder/ms-marco-MiniLM-L-6-v2")")"
                if [ -z "$ce" ]; then
                    fail "RERANK_PROVIDER is unset (auto-detect) but RERANK_CROSS_ENCODER_MODEL is empty and CERID_SIDECAR_URL (${_SIDECAR_PROBE_URL}/health) did not answer"
                else
                    pass "RERANK_PROVIDER unset (auto-detect): in-process RERANK_CROSS_ENCODER_MODEL=${ce}"
                fi
            fi
            ;;
        *)
            fail "RERANK_PROVIDER=${RERANK_PROVIDER_VAL} is not sidecar, in-process, or quenchforge"
            ;;
    esac
}

_load_inference_settings
_check_embedding_pair
_check_sidecar
_check_rerank_provider

# A configured data root whose directory or volume is missing fails in every
# mode, quick included: the stack must not start on an empty root.
# shellcheck source=lib/data-root.sh
source "$CERID_ROOT/scripts/lib/data-root.sh"
DATA_ROOT="$(cerid_data_root "$CERID_ROOT" "$ENV_FILE")"
DATA_ROOT_MISSING=false
if ! DATA_ROOT_ERR="$(cerid_data_root_check "$CERID_ROOT" "$ENV_FILE")"; then
    DATA_ROOT_MISSING=true
    fail "$DATA_ROOT_ERR — mount the volume or unset CERID_DATA_ROOT; the stack must not start on an empty root"
fi

if [ "$QUICK" = false ]; then

    # ── Check 7: Data directories ─────────────────────────────────────────────
    if [ "$DATA_ROOT_MISSING" = true ]; then
        :  # already failed above
    elif [ -d "$DATA_ROOT" ]; then
        pass "Data directory exists at $DATA_ROOT"
        MISSING_SUBDIRS=()
        for subdir in neo4j chroma redis; do
            if [ ! -d "$DATA_ROOT/$subdir" ]; then
                MISSING_SUBDIRS+=("$subdir")
            fi
        done
        if [ ${#MISSING_SUBDIRS[@]} -eq 0 ]; then
            pass "All data subdirectories present (neo4j, chroma, redis)"
        else
            fail "Missing data subdirectories: ${MISSING_SUBDIRS[*]} — they will be created on first compose up"
        fi
    else
        fail "Data directory not found at $DATA_ROOT — run 'mkdir -p $DATA_ROOT/{neo4j,chroma,redis}'"
    fi

    # ── Check 8: Knowledge archive symlink ────────────────────────────────────
    ARCHIVE_DIR="$HOME/cerid-archive"
    DROPBOX_ARCHIVE="$HOME/Dropbox/cerid-archive"

    if [ -L "$ARCHIVE_DIR" ]; then
        LINK_TARGET="$(resolve_link "$ARCHIVE_DIR")"
        if [ -d "$ARCHIVE_DIR" ]; then
            FILE_COUNT="$(find -L "$ARCHIVE_DIR" -type f 2>/dev/null | wc -l | tr -d ' ')"
            pass "Archive symlink: $ARCHIVE_DIR → $LINK_TARGET ($FILE_COUNT files)"
        else
            fail "Archive symlink exists but target is missing: $ARCHIVE_DIR → $LINK_TARGET"
        fi
    elif [ -d "$ARCHIVE_DIR" ]; then
        if [ -d "$DROPBOX_ARCHIVE" ]; then
            fail "~/cerid-archive is a regular directory, not a symlink — run: rm -rf ~/cerid-archive && ln -s ~/Dropbox/cerid-archive ~/cerid-archive"
        else
            warn "~/cerid-archive exists as a directory (no Dropbox sync) — KB won't sync across machines"
            PASS=$((PASS + 1))
        fi
    else
        if [ -d "$DROPBOX_ARCHIVE" ]; then
            fail "Archive directory missing — run: ln -s ~/Dropbox/cerid-archive ~/cerid-archive"
        else
            fail "Archive directory missing — create ~/cerid-archive with domain subdirectories (coding, finance, general, inbox, personal, projects)"
        fi
    fi

    # ── Check 9: Sync directory ───────────────────────────────────────────────
    SYNC_DIR="${CERID_SYNC_DIR:-}"
    DEFAULT_SYNC="$HOME/Dropbox/cerid-sync"

    if [ -n "$SYNC_DIR" ]; then
        if [ -d "$SYNC_DIR" ]; then
            pass "Sync directory accessible at \$CERID_SYNC_DIR ($SYNC_DIR)"
        else
            fail "Sync directory \$CERID_SYNC_DIR set but not accessible: $SYNC_DIR"
        fi
    elif [ -d "$DEFAULT_SYNC" ]; then
        pass "Sync directory accessible at $DEFAULT_SYNC"
    else
        warn "No sync directory found (\$CERID_SYNC_DIR unset; $DEFAULT_SYNC does not exist) — set CERID_SYNC_DIR if needed"
    fi

    # ── Check 10: Sync directory writable ────────────────────────────────────
    SYNC_TEST_DIR="${CERID_SYNC_DIR:-$HOME/Dropbox/cerid-sync}"
    if [ -d "$SYNC_TEST_DIR" ]; then
        if [ -w "$SYNC_TEST_DIR" ]; then
            pass "Sync directory is writable: $SYNC_TEST_DIR"
        else
            fail "Sync directory exists but is not writable: $SYNC_TEST_DIR"
        fi
    fi

fi  # end !QUICK for checks 7–10

# ── Summary ───────────────────────────────────────────────────────────────────
echo ""
echo "=== Validation Summary ==="
TOTAL=$((PASS + FAIL))
echo -e "\033[32m$PASS passed\033[0m, \033[31m$FAIL failed\033[0m (of $TOTAL checks)"

if [ "$FAIL" -gt 0 ]; then
    echo ""
    echo "Stack may not be ready. Review the failures above or run:"
    echo "  ./scripts/validate-env.sh --fix   # auto-start missing infrastructure"
    echo "  ./scripts/start-cerid.sh          # full stack startup"
    exit 1
else
    echo ""
    echo "All checks passed. Stack looks ready."
    exit 0
fi
