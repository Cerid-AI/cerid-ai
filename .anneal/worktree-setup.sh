#!/usr/bin/env bash
# Provision a leased worktree so the registered suite can run.
#
# A git worktree is a tracked-files checkout: no .venv and no src/web/node_modules.
# The primary checkout already has both. Link them here. Tool caches stay as real
# directories in this lease so a run never writes them back into the primary.
# Idempotent: mkdir -p and ln -sfn only.
set -euo pipefail

worktree="$(git rev-parse --show-toplevel)"
cd "$worktree"

primary="$(cd "$(dirname "$(git rev-parse --git-common-dir)")" && pwd)"
if [ "$primary" = "$worktree" ]; then
  echo "primary checkout — nothing to provision"
  exit 0
fi

if [ ! -e .venv ] && [ ! -L .venv ]; then
  ln -sfn "$primary/.venv" .venv
fi

src="$primary/src/web/node_modules"
dest="src/web/node_modules"
mkdir -p "$dest"
for cache in .vite .vitest .vite-temp .cache .tmp; do
  mkdir -p "$dest/$cache"
done

if [ -d "$src" ]; then
  for entry in "$src"/* "$src"/.[!.]*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    base="$(basename "$entry")"
    case "$base" in
      .vite|.vitest|.vite-temp|.cache|.tmp)
        ;;
      *)
        ln -sfn "$entry" "$dest/$base"
        ;;
    esac
  done
fi

echo "worktree provisioned from $primary"
