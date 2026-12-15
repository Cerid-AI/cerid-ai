#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# data-root.sh — one answer to "where do Chroma, Neo4j and Redis keep their data".
#
#   source "$CERID_ROOT/scripts/lib/data-root.sh"
#   DATA_ROOT="$(cerid_data_root "$CERID_ROOT" "$ENV_FILE")"
#
# CERID_DATA_ROOT from the environment wins, then the CERID_DATA_ROOT line of
# the env file (only that one line is read, nothing else is parsed or echoed),
# then the repo-local default. The same precedence docker compose applies to
# ${CERID_DATA_ROOT:-./stacks/infrastructure/data}. A relative value resolves
# against the repo root, as compose resolves it against the project directory.

CERID_DATA_ROOT_DEFAULT_REL="stacks/infrastructure/data"

# cerid_data_root_configured ROOT ENV_FILE — print the explicit value, or nothing.
cerid_data_root_configured() {
    local root="$1" env_file="${2:-}" val="${CERID_DATA_ROOT:-}"
    if [ -z "$val" ] && [ -n "$env_file" ] && [ -f "$env_file" ]; then
        val="$(grep -E '^CERID_DATA_ROOT=' "$env_file" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
        val="${val%\"}"; val="${val#\"}"; val="${val%\'}"; val="${val#\'}"
    fi
    case "$val" in
        "") return 0 ;;
        /*) printf '%s\n' "${val%/}" ;;
        *)  printf '%s\n' "$root/${val#./}" ;;
    esac
}

# cerid_data_root ROOT ENV_FILE — print the data root (configured or default).
cerid_data_root() {
    local root="$1" val
    val="$(cerid_data_root_configured "$root" "${2:-}")"
    if [ -n "$val" ]; then printf '%s\n' "$val"; else printf '%s\n' "$root/$CERID_DATA_ROOT_DEFAULT_REL"; fi
}

# cerid_data_root_check ROOT ENV_FILE — when CERID_DATA_ROOT is set, its directory
# and volume must exist. Prints the reason and returns 1 otherwise. Unset is fine.
cerid_data_root_check() {
    local val vol
    val="$(cerid_data_root_configured "$1" "${2:-}")"
    [ -z "$val" ] && return 0
    case "$val" in
        /Volumes/*)
            vol="/Volumes/$(printf '%s' "${val#/Volumes/}" | cut -d/ -f1)"
            if [ ! -d "$vol" ]; then
                echo "CERID_DATA_ROOT=$val is on volume $vol, which is not mounted"
                return 1
            fi ;;
    esac
    if [ ! -d "$val" ]; then
        echo "CERID_DATA_ROOT=$val does not exist (volume unmounted, or the move has not run)"
        return 1
    fi
    return 0
}
