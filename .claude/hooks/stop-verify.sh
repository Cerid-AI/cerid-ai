#!/bin/bash
# stop-verify.sh: Stop-hook gate. When a turn ends with files that differ
# from HEAD, run the repo's lint and typecheck commands and block the turn
# (exit 2, stderr fed back to the model) until they pass, so "done" means green.
#
# Canonical engine. bin/sync-agent-config copies it from
# ~/dotfiles/templates/cerid-subproject/.claude/hooks/ into each repo; edit it
# there, then run `sync-agent-config hooks`. The repo's checks are data, kept
# next to this hooks/ dir in .claude/stop-verify.checks (never overwritten by
# the sync). No checks file means no gate: exit 0.
#
# stop-verify.checks: one check per line, three TAB-separated fields
#   <path-regex> TAB <working-dir> TAB <command>
#   path-regex   ERE matched against each changed path (repo-relative,
#                tracked changes including deletions, plus untracked files)
#   working-dir  where the command runs, relative to the repo root ("." = root)
#   command      run with `bash -c`; non-zero exit is a failure
# Blank lines and lines starting with # are ignored. Runs of tabs count as one.
# Example:
#   src/web/.*\.(ts|tsx)$	src/web	npx eslint . && npx tsc -b
#
# A fingerprint of the tree (HEAD + diff + untracked blobs) is cached under
# $TMPDIR/claude-stop-verify, so an unchanged tree never re-pays the checks.
# Failures block on attempts 1 and 2 of a stop-hook chain; the 3rd yields
# (exit 0, with a systemMessage for the operator) instead of looping. A green
# run resets the count, and so does a new turn (stop_hook_active false), so a
# yield is never carried into the next turn.
#
# Runs under Claude Code and Grok Build (Claude-compat hooks): Grok's extra
# session-end Stop (reason other than "end_turn") is ignored.

HOOK_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CHECKS_FILE="$HOOK_DIR/../stop-verify.checks"
MAX_BLOCKS=2

INPUT=$(cat)
[ -f "$CHECKS_FILE" ] || exit 0

ACTIVE=unknown
REASON=-
if command -v python3 >/dev/null 2>&1; then
  read -r ACTIVE REASON < <(printf '%s' "$INPUT" | python3 -I -c 'import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    d = {}
d = d if isinstance(d, dict) else {}
a = d.get("stop_hook_active", d.get("stopHookActive"))
r = d.get("reason")
print("unknown" if a is None else str(bool(a)).lower(), r if isinstance(r, str) and r else "-")')
fi
case "$REASON" in -|end_turn) ;; *) exit 0 ;; esac

ROOT="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
cd "$ROOT" 2>/dev/null || exit 0
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || exit 0

CHANGED=$( { git diff --name-only HEAD --diff-filter=ACMRD; git ls-files --others --exclude-standard; } 2>/dev/null | sort -u)
[ -n "$CHANGED" ] || exit 0

FP=$( { git rev-parse HEAD; git diff HEAD; git ls-files --others --exclude-standard | git hash-object --stdin-paths; cat "$CHECKS_FILE"; } 2>/dev/null | shasum -a 256 | cut -c1-16)
STATE_DIR="${TMPDIR:-/tmp}/claude-stop-verify"
mkdir -p "$STATE_DIR"
STATE="$STATE_DIR/$(printf '%s' "$ROOT" | shasum -a 256 | cut -c1-16)"
LAST_FP=""; LAST_STATUS=""; LAST_BLOCKS=0
[ -f "$STATE" ] && read -r LAST_FP LAST_STATUS LAST_BLOCKS < "$STATE"
if [ "$FP" = "$LAST_FP" ]; then
  case "$LAST_STATUS" in pass|yield) exit 0 ;; esac
fi

BLOCKS=0
if [ "$LAST_STATUS" = "fail" ] && [ "$ACTIVE" != "false" ]; then
  BLOCKS=${LAST_BLOCKS:-0}
fi

if [ "$FP" = "$LAST_FP" ] && [ "$LAST_STATUS" = "fail" ]; then
  OUT=$(cat "$STATE.out" 2>/dev/null)
  RC=1
else
  OUT=""; RC=0; RAN=0; N=0
  while IFS= read -r line || [ -n "$line" ]; do
    N=$((N + 1))
    case "$line" in ''|'#'*) continue ;; esac
    IFS=$'\t' read -r re dir cmd <<< "$line"
    if [ -z "$re" ] || [ -z "$dir" ] || [ -z "$cmd" ]; then
      RC=1; RAN=1
      OUT+="── MALFORMED: .claude/stop-verify.checks line $N needs <path-regex> TAB <working-dir> TAB <command>"$'\n'
      continue
    fi
    printf '%s\n' "$CHANGED" | grep -qE -- "$re" || continue
    RAN=1
    if ! step=$(cd "$ROOT/$dir" && bash -c "$cmd" 2>&1 </dev/null); then
      RC=1
      OUT+="── FAILED (in $dir): $cmd"$'\n'"$(printf '%s\n' "$step" | tail -60)"$'\n'
    fi
  done < "$CHECKS_FILE"
  [ "$RAN" = 1 ] || exit 0
fi

if [ "$RC" = 0 ]; then
  printf '%s pass 0\n' "$FP" > "$STATE"
  rm -f "$STATE.out"
  exit 0
fi

BLOCKS=$((BLOCKS + 1))
printf '%s' "$OUT" > "$STATE.out"

if [ "$BLOCKS" -gt "$MAX_BLOCKS" ]; then
  printf '%s yield %s\n' "$FP" "$BLOCKS" > "$STATE"
  MSG="[stop-verify] lint/typecheck still failing after $MAX_BLOCKS fix attempts; yielding to the operator. The change is NOT verified."$'\n'"$(printf '%s\n' "$OUT" | head -40)"
  if command -v python3 >/dev/null 2>&1; then
    printf '%s' "$MSG" | python3 -I -c 'import json, sys; print(json.dumps({"systemMessage": sys.stdin.read()}))'
  else
    printf '%s\n' "$MSG" >&2
  fi
  exit 0
fi

printf '%s fail %s\n' "$FP" "$BLOCKS" > "$STATE"
{
  echo "[stop-verify] lint/typecheck failed (attempt $BLOCKS of $MAX_BLOCKS). Fix before finishing;"
  echo "do not report the work as done or verified until this gate passes."
  printf '%s\n' "$OUT"
} >&2
exit 2
