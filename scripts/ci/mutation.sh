#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# The `mutation-check` job's work, extracted so the Linux-native path and the
# containerised macOS path run ONE definition (same shape as scripts/ci/test.sh).
#
# Run from the repo root.
set -euo pipefail

# Same pin as scripts/ci/test.sh. A floated requirements.txt installed
# sentry-sdk 3.x on 2026-12-03 and collection died on sentry_sdk.scrubber.
pip install --require-hashes -r src/mcp/requirements.lock
pip install --require-hashes -r src/mcp/requirements-dev.lock

python scripts/mutation_check.py
