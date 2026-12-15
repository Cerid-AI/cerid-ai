#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# The `typecheck` job's work, extracted so the Linux-native path and the
# containerised macOS path run ONE definition instead of two copies that drift.
# Same reasoning as scripts/check-bundle-size.sh.
#
# Run from the repo root. Assumes python + pip are already on PATH (supplied by
# actions/setup-python on a Linux runner, or by the python:3.12-slim image).
set -euo pipefail

# The image installs requirements.lock with --require-hashes. The ranges in
# requirements.txt let this job resolve a newer sentry-sdk than the one the
# call sites and the local venv are written against, so mypy fails here while
# a local run stays green. mypy itself is in the dev lock, not the runtime lock.
pip install --require-hashes -r src/mcp/requirements.lock
pip install --require-hashes -r src/mcp/requirements-dev.lock
cd src/mcp && python -m mypy . --config-file ../../pyproject.toml
