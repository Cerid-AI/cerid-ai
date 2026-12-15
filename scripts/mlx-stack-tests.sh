#!/usr/bin/env bash
# The MLX server's tests (stacks/mlx-inference/tests) as ci-local runs them.
#
# On Apple silicon, the host that serves MLX, they run in a venv built from requirements-test.txt with
# MLX_STACK_TESTS_STRICT=1, as CI runs them: the repo venv has neither mlx nor openai-harmony, so 63 of 142
# skipped there and the Studio never ran the tests for the server it hosts (finding fnd-b2b7). The venv is
# cached outside the checkout, shared by every worktree, and rebuilt from scratch when requirements-test.txt
# changes. Elsewhere (Intel macOS has no MLX or harmony wheel) they run in the repo venv and those cases skip.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
REQ=stacks/mlx-inference/requirements-test.txt
TESTS=stacks/mlx-inference/tests/

if [ "$(uname -sm)" != "Darwin arm64" ]; then
  echo "  (not Apple silicon: cases needing MLX or openai-harmony skip here; CI runs them)"
  exec .venv/bin/pytest "$TESTS" -q -p no:cacheprovider
fi

VENV="${CERID_MLX_TEST_VENV:-${XDG_CACHE_HOME:-$HOME/.cache}/cerid-ai/mlx-stack-venv}"
STAMP="$VENV/.requirements-test.sha256"
want="$(shasum -a 256 "$REQ" | cut -d' ' -f1)"
if [ ! -x "$VENV/bin/python" ] || [ "$(cat "$STAMP" 2>/dev/null)" != "$want" ]; then
  # uv is needed to build the venv, not to run it: anneal's confined landed-main gate has no uv on its PATH and
  # cannot write the cache, so it runs a current venv and fails here only when the venv must be rebuilt.
  command -v uv >/dev/null || { echo "mlx-stack-tests: uv is required on Apple silicon to build the MLX test venv at $VENV" >&2; exit 2; }
  echo "  (building the MLX test venv at $VENV from $REQ)"
  rm -rf "$VENV"
  uv venv -q -p 3.12 "$VENV"
  uv pip install -q --python "$VENV/bin/python" -r "$REQ"
  echo "$want" >"$STAMP"
fi
MLX_STACK_TESTS_STRICT=1 exec "$VENV/bin/python" -m pytest "$TESTS" -q -p no:cacheprovider
