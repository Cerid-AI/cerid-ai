#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# The `test` job's work, extracted so the Linux-native path and the
# containerised macOS path run ONE definition instead of two copies that drift.
#
# Writes src/mcp/coverage.xml into the working tree; the Codecov upload stays a
# host-side workflow step, reading that file out of the mounted repo.
#
# Run from the repo root.
set -euo pipefail

# Shell scripts under test call the real jq (the backup tests fake only docker, age,
# ssh and rsync). Hosted runners ship jq; the python:3.12 image used by the
# containerised macOS path does not.
if ! command -v jq >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1 && [ "$(id -u)" = 0 ]; then
  apt-get update -qq && apt-get install -y -qq --no-install-recommends jq
fi

# The ranges in requirements.txt let this job resolve a newer sentry-sdk
# than the one the call sites and the lock are written against. The
# 2026-12-03 test job then failed at collection: sentry_sdk.scrubber is
# not in the 3.x the float installed. The image installs the lock with
# --require-hashes. mypy's job already does; this one has to as well.
# The dev lock carries the test-only writers (reportlab builds PDF
# fixtures) and the pytest pins. A third unpinned install upgrades the
# runtime pin the two locks just made.
pip install --require-hashes -r src/mcp/requirements.lock
pip install --require-hashes -r src/mcp/requirements-dev.lock

(
  cd src/mcp
  python -m pytest tests/ -m "not benchmark_slo and not integration" \
    -v --tb=short --cov=. --cov-report=term-missing \
    --cov-report=xml:coverage.xml --cov-fail-under=20
)

# The hermetic retrieval eval: ephemeral Chroma and the default ONNX embedder,
# no live stack. It is marked `integration` (it loads local models), so the run
# above deselects it; run it by path. -rP prints the recall report on a pass.
(
  cd src/mcp
  python -m pytest tests/eval/test_isolated_retrieval_eval.py -q -rP -p no:cacheprovider
)

python -m pytest scripts/tests/ -q

# The edge sign-in service (stacks/sso): stdlib only, so the suite's venv runs it.
python -m pytest stacks/sso/test_sso.py -q -p no:cacheprovider

# Hub collector. Stdlib plus pytest; the modules import siblings, so the
# working directory is the package.
if [ -d stacks/gateway/hub/collector ]; then
  (
    cd stacks/gateway/hub/collector
    python -m pytest -q -p no:cacheprovider
  )
else
  echo "stacks/gateway/hub absent (internal-only mirror); collector tests skipped"
fi

# The Studio MLX server (stacks/mlx-inference). Its own venv: mlx-lm pulls
# transformers, which must not reshuffle the pins the suite above ran against.
# MLX runs on Linux CPUs here; STRICT turns a dependency that failed to install
# into a failure instead of a skip. The stack is internal-only, so the public
# tree skips it.
if [ -d stacks/mlx-inference ]; then
  MLX_VENV="${RUNNER_TEMP:-/tmp}/mlx-stack-venv"
  python -m venv "$MLX_VENV"
  "$MLX_VENV/bin/pip" install -q -r stacks/mlx-inference/requirements-test.txt
  MLX_STACK_TESTS_STRICT=1 "$MLX_VENV/bin/python" -m pytest stacks/mlx-inference/tests/ -q -p no:cacheprovider
fi

# docker-gate cleanup() contract test — bash, so pytest's collection above
# never touches it. Needs no daemon (the function runs against a logging
# `docker` stub), so unlike the conflicts test below it runs everywhere.
bash scripts/tests/test_docker_gate_prune.sh

# detect_conflicts() contract test — a bash script, so pytest's collection
# above never touches it (RA-69). Spins throwaway docker containers, so it
# only runs where a docker daemon is actually reachable (the containerised
# macOS CI path runs this script inside python:3.12 without the docker
# socket mounted; skip there rather than fail on an unrelated gap).
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  bash scripts/tests/test_detect_conflicts.sh
else
  echo "scripts/ci/test.sh: docker unavailable — skipping scripts/tests/test_detect_conflicts.sh" >&2
fi
