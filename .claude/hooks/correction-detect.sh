#!/bin/bash
# correction-detect.sh: UserPromptSubmit hook. When the prompt reads like a
# correction, append a stub to the repo's lessons inbox so the lesson is
# captured even when the session forgets to.
#
# Canonical engine. bin/sync-agent-config copies it from
# ~/dotfiles/templates/cerid-subproject/.claude/hooks/ into each repo; edit it
# there, then run `sync-agent-config hooks`.
#
# The inbox is gitignored and is the only file this hook writes. It refuses a
# path git tracks, so a prompt's text never lands in history or dirties the
# tree. Inbox path, repo-relative, first match wins:
#   1. $CLAUDE_LESSONS_INBOX
#   2. first non-comment line of .claude/lessons-inbox.path (next to this
#      hooks/ dir; never overwritten by the sync)
#   3. tasks/.lessons-inbox.md
# cerid-anneal keeps tasks/lessons-inbox.md: its loop folds that exact path
# into tasks/lessons.md.
#
# Payload: {"prompt": "..."} on stdin (Claude Code and Grok Build alike).
# Always exits 0; it never blocks a prompt. On a match it prints one line,
# which Claude Code adds to the model's context (Grok discards it).

HOOK_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
INPUT=$(cat)
if command -v python3 >/dev/null 2>&1; then
  PROMPT=$(printf '%s' "$INPUT" | python3 -I -c 'import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
p = d.get("prompt") if isinstance(d, dict) else None
sys.stdout.write(p if isinstance(p, str) else "")')
elif command -v jq >/dev/null 2>&1; then
  PROMPT=$(printf '%s' "$INPUT" | jq -r '.prompt // empty' 2>/dev/null)
else
  exit 0
fi
[ -n "$PROMPT" ] || exit 0

# Start-of-message corrections, then correction phrases in the first 400 chars.
# Tuned against "No rush", "Don't forget", "Stop the server", "No, thanks".
LEAD='^[[:space:]]*(no(pe)?[[:space:]]*[,.!:;]|no[[:space:]]+(that|this|it|you|not|don'\''?t|wrong|stop|wait)\b|stop[[:space:]]*[,.!:;]|stop[[:space:]]+(doing|that|it|adding|changing|making|using|writing|guessing|asking|touching)\b|(don'\''?t|do[[:space:]]+not)[[:space:]]+(do[[:space:]]+(that|this)|ever|again)\b|wrong\b|incorrect\b|actually[,:]|undo[[:space:]]+(that|this))'
ANY='(that'\''?s|that[[:space:]]+is|this[[:space:]]+is|it'\''?s)[[:space:]]+(wrong|incorrect|not[[:space:]]+(right|correct|what))|not[[:space:]]+what[[:space:]]+I[[:space:]]+(asked|meant|said|wanted)|I[[:space:]]+(told|asked)[[:space:]]+you|I[[:space:]]+said[[:space:]]+(not|don'\''?t|to)\b|you[[:space:]]+(broke|ignored|forgot|missed|deleted)\b|why[[:space:]]+did[[:space:]]+you|you[[:space:]]+should(n'\''?t|[[:space:]]+not)[[:space:]]+have'
EXCLUDE='^[[:space:]]*no[[:space:]]*,?[[:space:]]*(thanks|thank[[:space:]]+you|worries|problem|rush|need)\b'

HEAD=$(printf '%s\n' "$PROMPT" | head -c 400)
printf '%s\n' "$HEAD" | head -1 | grep -qiE "$EXCLUDE" && exit 0
if ! printf '%s\n' "$HEAD" | head -1 | grep -qiE "$LEAD" && ! printf '%s\n' "$HEAD" | grep -qiE "$ANY"; then
  exit 0
fi

ROOT="${CLAUDE_PROJECT_DIR:-$(pwd)}"
REL="${CLAUDE_LESSONS_INBOX:-}"
if [ -z "$REL" ] && [ -f "$HOOK_DIR/../lessons-inbox.path" ]; then
  REL=$(grep -v -E '^[[:space:]]*(#|$)' "$HOOK_DIR/../lessons-inbox.path" | head -1 | tr -d '[:space:]')
fi
REL="${REL:-tasks/.lessons-inbox.md}"
case "$REL" in /*|*..*) exit 0 ;; esac
INBOX="$ROOT/$REL"

if git -C "$ROOT" ls-files --error-unmatch -- "$REL" >/dev/null 2>&1; then
  exit 0
fi

mkdir -p "$(dirname "$INBOX")" || exit 0
SNIPPET=$(printf '%s' "$PROMPT" | head -c 200 | tr '\n' ' ')
{
  echo ""
  echo "## $(date '+%Y-%m-%d %H:%M') — correction pending review"
  echo ""
  echo "> User correction: \"$SNIPPET...\""
  echo ""
  echo "_Stub created by correction-detect. Capture the pattern, the rule that prevents it, and the reason in tasks/lessons.md, then delete this stub._"
} >> "$INBOX"
echo "correction-detect: stub added to $REL. If this corrects your work, record the lesson in tasks/lessons.md and delete the stub."
exit 0
