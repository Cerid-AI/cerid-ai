#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# move-data-root.sh — cut the Chroma, Neo4j and Redis stores over from the
# repo-local ./stacks/infrastructure/data to /Volumes/Work/cerid-data.
# Host-run, unattended, from the main checkout. Never run inside a sandbox.
#
# Usage:
#   scripts/move-data-root.sh [--status FILE] [--dest /Volumes/Work/cerid-data]
#
# Status file: --status, else $CERID_MOVE_STATUS, else
#   <repo>/backups/move-data-root-status.json
#
# Order:
#   1. precondition   Work is mounted, destination is exactly <Work>/cerid-data,
#                     sources exist, destination stores are empty, space suffices,
#                     .env is writable and names no other CERID_DATA_ROOT.
#   2. stop           API, chromadb, neo4j and redis containers are stopped
#                     (docker stop; a copy of a live store is not the cutover).
#   3. copy           cp -Rp per store, permissions preserved.
#   4. verify-copy    per store, file count and total bytes equal the source.
#   5. vm-visibility  the Colima VM sees one real file from each store. A path
#                     outside the VM mounts is an empty directory there, and
#                     Chroma would create a new 384-d store while the host copy
#                     stayed 768.
#   6. env            CERID_DATA_ROOT=<dest> appended to .env when absent. No other
#                     line is read into the log or rewritten.
#   7. start          scripts/start-cerid.sh on the new root.
#   8. health         API /health returns 200, and the embedding vector-space probe
#                     (embedding_vector_space in /health, app.startup.invariants.
#                     probe_vector_space) reports "ok".
#   9. delete         only now, the three repo-local store copies are removed.
# Any failure in 2..8 rolls back: stop, take the line back out of .env, start on
# the old root, leave both copies in place. Failure in 1 touches nothing.
#
# Container logs stay at ~/Library/Logs/cerid-neo4j. No memory limit is touched.
#
# Test seams (the host job sets none of these): CERID_MOVE_WORK_VOLUME (default
# /Volumes/Work), CERID_MOVE_WAIT_S, CERID_MOVE_POLL_S, CERID_MOVE_STOP_TIMEOUT_S.

set -uo pipefail

CERID_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$CERID_ROOT/.env"
# shellcheck source=lib/data-root.sh
source "$CERID_ROOT/scripts/lib/data-root.sh"

WORK_VOLUME="${CERID_MOVE_WORK_VOLUME:-/Volumes/Work}"
DEST_ROOT="$WORK_VOLUME/cerid-data"
SRC_ROOT="$CERID_ROOT/$CERID_DATA_ROOT_DEFAULT_REL"
STORES=(chroma neo4j redis)
CONTAINERS=(ai-companion-mcp ai-companion-chroma ai-companion-neo4j ai-companion-redis)
WAIT_S="${CERID_MOVE_WAIT_S:-900}"
POLL_S="${CERID_MOVE_POLL_S:-5}"
STOP_TIMEOUT_S="${CERID_MOVE_STOP_TIMEOUT_S:-120}"
STATUS_FILE="${CERID_MOVE_STATUS:-$CERID_ROOT/backups/move-data-root-status.json}"
WANT_DEST="$DEST_ROOT"

while [ $# -gt 0 ]; do
    case "$1" in
        --status) STATUS_FILE="${2:-}"; shift 2 || { echo "ERROR: --status needs a path" >&2; exit 2; } ;;
        --dest)   WANT_DEST="${2:-}"; shift 2 || { echo "ERROR: --dest needs a path" >&2; exit 2; } ;;
        -h|--help) sed -n 2,40p "$0"; exit 0 ;;
        *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$STATUS_FILE" ] || { echo "ERROR: empty status path" >&2; exit 2; }

# ── status ───────────────────────────────────────────────────────────────────
PHASE="init"
OK=false
ERROR=""
ENV_ADDED=false
ROLLED_BACK=false
ROLLBACK_OK=null
OLD_REMOVED=false
HEALTH_OK=false
HEALTH_HTTP=""
PROBE_STATUS=""
PROBE_OK=false
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
# bash 3.2 (the macOS system bash) has no associative arrays: per-store scalars
# SF_<store> (source files), SB_ (source bytes), DF_/DB_ (destination), MA_ (match),
# RM_ (old copy removed), read and written through getv/setv.
setv() { printf -v "$1" %s "$2"; }
getv() { printf %s "${!1}"; }
for s in "${STORES[@]}"; do
    setv "SF_$s" null; setv "SB_$s" null; setv "DF_$s" null; setv "DB_$s" null
    setv "MA_$s" false; setv "RM_$s" false
done

write_status() {
    mkdir -p "$(dirname "$STATUS_FILE")" 2>/dev/null || true
    local tmp="$STATUS_FILE.tmp.$$" s
    for s in "${STORES[@]}"; do
        export "M_${s}_sf=$(getv "SF_$s")" "M_${s}_sb=$(getv "SB_$s")" \
               "M_${s}_df=$(getv "DF_$s")" "M_${s}_db=$(getv "DB_$s")" \
               "M_${s}_match=$(getv "MA_$s")" "M_${s}_removed=$(getv "RM_$s")"
    done
    M_ok="$OK" M_phase="$PHASE" M_error="$ERROR" M_env_added="$ENV_ADDED" \
    M_rolled_back="$ROLLED_BACK" M_rollback_ok="$ROLLBACK_OK" M_old_removed="$OLD_REMOVED" \
    M_health_ok="$HEALTH_OK" M_health_http="$HEALTH_HTTP" M_probe_status="$PROBE_STATUS" \
    M_probe_ok="$PROBE_OK" M_started="$STARTED_AT" M_dest="$DEST_ROOT" M_src="$SRC_ROOT" \
    M_finished="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    python3 -I -c '
import json, os, sys
e = os.environ
def num(v):
    return None if v in ("", "null") else int(v)
def flag(v):
    return None if v == "null" else v == "true"
stores = {}
for s in ("chroma", "neo4j", "redis"):
    p = "M_%s_" % s
    stores[s] = {
        "source_files": num(e[p + "sf"]), "source_bytes": num(e[p + "sb"]),
        "dest_files": num(e[p + "df"]), "dest_bytes": num(e[p + "db"]),
        "match": e[p + "match"] == "true", "old_copy_removed": e[p + "removed"] == "true",
    }
doc = {
    "ok": e["M_ok"] == "true",
    "phase": e["M_phase"],
    "error": e["M_error"] or None,
    "source_root": e["M_src"],
    "dest_root": e["M_dest"],
    "stores": stores,
    "health": {"ok": e["M_health_ok"] == "true", "http_status": num(e["M_health_http"])},
    "vector_space_probe": {"status": e["M_probe_status"] or None, "ok": e["M_probe_ok"] == "true"},
    "env_line_added": e["M_env_added"] == "true",
    "rolled_back": e["M_rolled_back"] == "true",
    "rollback_ok": flag(e["M_rollback_ok"]),
    "old_copies_removed": e["M_old_removed"] == "true",
    "started_at": e["M_started"],
    "finished_at": e["M_finished"],
}
json.dump(doc, sys.stdout, indent=2)
print()
' > "$tmp" 2>/dev/null && mv "$tmp" "$STATUS_FILE"
}

log() { echo "[move-data-root] $*"; }

# ── helpers ──────────────────────────────────────────────────────────────────
count_files() { find "$1" -type f 2>/dev/null | wc -l | tr -d ' '; }
sum_bytes() {
    find "$1" -type f -exec ls -ln {} + 2>/dev/null | awk '{ s += $5 } END { printf "%d\n", s }'
}

# One key's value from .env. Only that line is read.
env_value() {
    grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2-
}

container_state() {
    docker inspect --format '{{.State.Status}}' "$1" 2>/dev/null || echo absent
}

stop_containers() {
    local c st rc=0
    for c in "${CONTAINERS[@]}"; do
        st="$(container_state "$c")"
        [ "$st" = absent ] && { log "$c: absent, nothing to stop"; continue; }
        [ "$st" = paused ] && docker unpause "$c" >/dev/null 2>&1
        if [ "$st" != exited ] && [ "$st" != created ]; then
            docker stop -t "$STOP_TIMEOUT_S" "$c" >/dev/null 2>&1 || rc=1
        fi
        st="$(container_state "$c")"
        case "$st" in
            exited|created|absent) log "$c: stopped" ;;
            *) log "$c: still $st after stop"; rc=1 ;;
        esac
    done
    return $rc
}

start_stack() { bash "$CERID_ROOT/scripts/start-cerid.sh"; }

env_remove_line() {
    local tmp
    tmp="$(mktemp "${TMPDIR:-/tmp}/move-data-root-env.XXXXXX")" || return 1
    grep -vxF "CERID_DATA_ROOT=$DEST_ROOT" "$ENV_FILE" > "$tmp"
    # grep exits 1 when every line was filtered out: legitimate for a one-line file.
    if [ $? -gt 1 ]; then rm -f "$tmp"; return 1; fi
    cat "$tmp" > "$ENV_FILE"   # same inode, same mode and owner
    rm -f "$tmp"
}

rollback() {
    log "ROLLBACK: $ERROR"
    ROLLED_BACK=true; ROLLBACK_OK=false
    PHASE="rollback"; write_status
    local ok=true
    stop_containers || ok=false
    if [ "$ENV_ADDED" = true ]; then
        env_remove_line && ENV_ADDED=false || { log "could not remove CERID_DATA_ROOT from .env"; ok=false; }
    fi
    unset CERID_DATA_ROOT
    start_stack || { log "start on the old root failed"; ok=false; }
    ROLLBACK_OK=$ok
    PHASE="rolled-back"
    log "repo-local copies and any partial destination copy are left in place"
}

# fail PHASE_ROLLS_BACK(true|false) message
fail() {
    ERROR="$2"
    log "FAILED in phase $PHASE: $ERROR"
    if [ "$1" = true ]; then rollback; fi
    OK=false
    write_status
    exit 1
}

# ── 1. preconditions ─────────────────────────────────────────────────────────
PHASE="precondition"; write_status

if [ "$WANT_DEST" != "$DEST_ROOT" ]; then
    fail false "destination must be exactly $DEST_ROOT (got: $WANT_DEST)"
fi
if ! mount 2>/dev/null | grep -qF " on $WORK_VOLUME ("; then
    fail false "$WORK_VOLUME is not mounted"
fi
if [ ! -d "$WORK_VOLUME" ] || [ ! -w "$WORK_VOLUME" ]; then
    fail false "$WORK_VOLUME is not a writable directory"
fi
[ -f "$ENV_FILE" ] && [ -w "$ENV_FILE" ] || fail false ".env is missing or not writable in $CERID_ROOT"
command -v docker >/dev/null 2>&1 || fail false "docker is not on PATH"
command -v python3 >/dev/null 2>&1 || fail false "python3 is not on PATH"
[ -f "$CERID_ROOT/scripts/start-cerid.sh" ] || fail false "scripts/start-cerid.sh is missing"

if [ -n "${CERID_DATA_ROOT:-}" ] && [ "${CERID_DATA_ROOT%/}" != "$DEST_ROOT" ]; then
    fail false "CERID_DATA_ROOT in the environment names another root; unset it first"
fi
unset CERID_DATA_ROOT
cur="$(env_value CERID_DATA_ROOT)"
cur="${cur%\"}"; cur="${cur#\"}"
if [ -n "$cur" ] && [ "${cur%/}" != "$DEST_ROOT" ]; then
    fail false ".env already sets CERID_DATA_ROOT to another root; this script does not rewrite it"
fi

need_kb=0
for s in "${STORES[@]}"; do
    if [ -L "$SRC_ROOT/$s" ] || [ ! -d "$SRC_ROOT/$s" ]; then
        fail false "source store $SRC_ROOT/$s is not a plain directory"
    fi
    if [ -e "$DEST_ROOT/$s" ] && [ -n "$(ls -A "$DEST_ROOT/$s" 2>/dev/null)" ]; then
        fail false "destination store $DEST_ROOT/$s is not empty; inspect it, then remove it by hand"
    fi
    kb="$(du -sk "$SRC_ROOT/$s" 2>/dev/null | cut -f1)"
    need_kb=$(( need_kb + ${kb:-0} ))
done
mkdir -p "$DEST_ROOT" || fail false "cannot create $DEST_ROOT"
avail_kb="$(df -k "$DEST_ROOT" 2>/dev/null | awk 'NR==2 { print $4 }')"
if [ -n "$avail_kb" ] && [ "$avail_kb" -lt $(( need_kb + need_kb / 10 + 1024 )) ]; then
    fail false "destination has ${avail_kb} KB free; the stores need about ${need_kb} KB plus margin"
fi

# ── 2. stop ──────────────────────────────────────────────────────────────────
PHASE="stop"; write_status
stop_containers || fail true "a container did not stop"

# ── 3. copy ──────────────────────────────────────────────────────────────────
PHASE="copy"; write_status
for s in "${STORES[@]}"; do
    setv "SF_$s" "$(count_files "$SRC_ROOT/$s")"
    setv "SB_$s" "$(sum_bytes "$SRC_ROOT/$s")"
    mkdir -p "$DEST_ROOT/$s" || fail true "cannot create $DEST_ROOT/$s"
    log "copying $s ($(getv "SF_$s") files, $(getv "SB_$s") bytes)"
    cp -Rp "$SRC_ROOT/$s/." "$DEST_ROOT/$s/" || fail true "copy of $s failed"
done
write_status

# ── 4. verify the copy ───────────────────────────────────────────────────────
PHASE="verify-copy"; write_status
bad=""
for s in "${STORES[@]}"; do
    setv "DF_$s" "$(count_files "$DEST_ROOT/$s")"
    setv "DB_$s" "$(sum_bytes "$DEST_ROOT/$s")"
    if [ "$(getv "DF_$s")" = "$(getv "SF_$s")" ] && [ "$(getv "DB_$s")" = "$(getv "SB_$s")" ]; then
        setv "MA_$s" true
    else
        bad="$bad $s"
    fi
done
write_status
[ -z "$bad" ] || fail true "copy does not match its source for:$bad"

# ── 5. the VM must see the host copy ─────────────────────────────────────────
# Colima bind-mounts only the directories in its mount list. Docker then
# creates any other path inside the VM, so a container can serve a new empty
# store while the host directory holds the real files.
PHASE="vm-visibility"; write_status
for s in "${STORES[@]}"; do
    # wc -c, not stat: BSD and GNU stat take different flags, and the test runs on Linux.
    host_file="$(find "$DEST_ROOT/$s" -type f -exec wc -c {} \; 2>/dev/null | sort -n | tail -n 1 | sed -E 's/^ *[0-9]+ //')"
    [ -n "$host_file" ] || fail true "no file in $s to check that the VM can see the copy"
    host_sz="$(wc -c < "$host_file" | tr -d '[:space:]')"
    vm_sz="$(docker run --rm --entrypoint stat -v "$host_file:/vm-check:ro" \
        "${CERID_MOVE_STAT_IMAGE:-chromadb/chroma:1.5.9}" -c %s /vm-check 2>/dev/null | tr -d '[:space:]' || true)"
    if [ -z "$vm_sz" ] || [ "$vm_sz" != "$host_sz" ]; then
        fail true "the VM cannot see $s (host ${host_sz} bytes, vm ${vm_sz:-none}). Mount /Volumes/Work into the Colima VM and retry"
    fi
    log "$s is visible in the VM ($host_sz bytes)"
done
write_status

# ── 6. .env ──────────────────────────────────────────────────────────────────
PHASE="env"; write_status
if [ -z "$cur" ]; then
    # Add a newline first only when the last byte is not one.
    if [ -s "$ENV_FILE" ] && [ -n "$(tail -c1 "$ENV_FILE")" ]; then printf '\n' >> "$ENV_FILE"; fi
    if printf 'CERID_DATA_ROOT=%s\n' "$DEST_ROOT" >> "$ENV_FILE"; then
        ENV_ADDED=true
    else
        fail true "could not write CERID_DATA_ROOT to .env"
    fi
else
    log ".env already names $DEST_ROOT"
fi
write_status

# ── 7. start on the new root ─────────────────────────────────────────────────
PHASE="start"; write_status
start_stack || fail true "start-cerid.sh failed on the new root"

# ── 8. health and vector-space probe ─────────────────────────────────────────
PHASE="health"; write_status
port="$(env_value CERID_PORT_MCP)"; port="${port:-${CERID_PORT_MCP:-8888}}"
URL="${CERID_MOVE_API_URL:-http://127.0.0.1:$port}/health"
body="$(mktemp "${TMPDIR:-/tmp}/move-data-root-health.XXXXXX")" || fail true "no temp file"
deadline=$(( $(date +%s) + WAIT_S ))
while :; do
    HEALTH_HTTP="$(curl -s -o "$body" -w '%{http_code}' --max-time 20 "$URL" 2>/dev/null || true)"
    HEALTH_HTTP="${HEALTH_HTTP:-000}"
    if [ "$HEALTH_HTTP" = 200 ]; then HEALTH_OK=true; else HEALTH_OK=false; fi
    PROBE_STATUS="$(python3 -I -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print((d.get("invariants", {}).get("embedding_vector_space") or d.get("embedding_vector_space") or {}).get("status", ""))
except Exception:
    print("")
' "$body" 2>/dev/null)"
    [ "$PROBE_STATUS" = ok ] && PROBE_OK=true || PROBE_OK=false
    write_status
    if [ "$HEALTH_OK" = true ] && [ "$PROBE_OK" = true ]; then break; fi
    if [ "$PROBE_STATUS" = mismatch ]; then
        rm -f "$body"
        PHASE="vector-space-probe"
        fail true "vector-space probe reports mismatch: the stored collection does not match the serving model"
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
        rm -f "$body"
        fail true "health did not pass within ${WAIT_S}s (http=$HEALTH_HTTP, vector-space=${PROBE_STATUS:-none})"
    fi
    sleep "$POLL_S"
done
rm -f "$body"
log "health 200 and vector-space probe ok"

# ── 9. delete the repo-local copies, only after every check passed ───────────
PHASE="delete"; write_status
for s in "${STORES[@]}"; do
    src="$SRC_ROOT/$s"
    case "$src" in
        "$CERID_ROOT/$CERID_DATA_ROOT_DEFAULT_REL/$s") ;;
        *) fail false "refusing to delete unexpected path $src" ;;
    esac
    if [ -L "$src" ] || [ "$src" = "$DEST_ROOT/$s" ]; then fail false "refusing to delete $src"; fi
    if rm -rf "$src"; then setv "RM_$s" true; else fail false "could not remove $src"; fi
    write_status
done
OLD_REMOVED=true
PHASE="done"; OK=true; ERROR=""
write_status
log "done: stores live on $DEST_ROOT; repo-local copies removed; status in $STATUS_FILE"
exit 0
