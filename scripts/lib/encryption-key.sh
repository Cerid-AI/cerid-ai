#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# Shell twin of src/mcp/utils/encryption_key.py (used by scripts/setup.sh when
# python3 is unavailable). Same rule:
#   * present = any non-comment line of the form
#       [ws] [export ws] CERID_ENCRYPTION_KEY [ws] = value
#     whose value is non-empty after trimming whitespace and stripping one pair
#     of matching quotes. When present the file is not touched at all.
#   * absent = every empty assignment line is replaced with a new key; if there
#     is none, one line is appended. Never edits a non-empty line.
#
# Usage: cerid_ensure_encryption_key <env-file>   -> prints "created" or "kept"
# Returns non-zero (printing nothing) if openssl is missing or the write fails.

_CERID_ENC_AWK_COMMON='
function trim(s) { sub(/^[[:space:]]+/, "", s); sub(/[[:space:]]+$/, "", s); return s }
function value_of(line,   v, q) {
    v = trim(substr(line, RLENGTH + 1))
    if (length(v) >= 2) {
        q = substr(v, 1, 1)
        if ((q == "\"" || q == "\047") && substr(v, length(v), 1) == q)
            v = trim(substr(v, 2, length(v) - 2))
    }
    return v
}
BEGIN { pat = "^[[:space:]]*(export[[:space:]]+)?CERID_ENCRYPTION_KEY[[:space:]]*=" }
'

cerid_ensure_encryption_key() {
    local file="$1" key tmp
    if [ -f "$file" ] && awk "$_CERID_ENC_AWK_COMMON"'
        match($0, pat) { if (value_of($0) != "") found = 1 }
        END { exit found ? 0 : 1 }' "$file"; then
        echo kept
        return 0
    fi
    command -v openssl >/dev/null 2>&1 || return 1
    key=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n') || return 1
    [ -n "$key" ] || return 1
    tmp=$(mktemp "${TMPDIR:-/tmp}/cerid-enc.XXXXXX") || return 1
    if [ -f "$file" ]; then
        awk -v k="$key" "$_CERID_ENC_AWK_COMMON"'
            match($0, pat) { print "CERID_ENCRYPTION_KEY=" k; n++; next }
            { print }
            END { if (!n) print "CERID_ENCRYPTION_KEY=" k }' "$file" > "$tmp" || { rm -f "$tmp"; return 1; }
    else
        printf 'CERID_ENCRYPTION_KEY=%s\n' "$key" > "$tmp" || { rm -f "$tmp"; return 1; }
    fi
    # Write in place (the file may be a single-file bind mount), keep mode 600.
    cat "$tmp" > "$file" || { rm -f "$tmp"; return 1; }
    rm -f "$tmp"
    chmod 600 "$file" 2>/dev/null || true
    echo created
}
