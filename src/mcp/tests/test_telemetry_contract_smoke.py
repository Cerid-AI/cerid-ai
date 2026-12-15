# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Smoke: the contract harness imports the vendored checks and rejects a bad record.

Later steps call ``tests.helpers.telemetry_contract`` on the memory server's
real output. This does not exercise that output.
"""
from __future__ import annotations

import pytest

from tests.helpers.telemetry_contract import (
    check_exposition,
    check_healthz,
    check_job_finished,
    check_record,
)


@pytest.mark.unit
def test_checks_import_and_reject_a_bad_record():
    imported = (check_record, check_healthz, check_job_finished, check_exposition)
    assert all(callable(fn) for fn in imported)

    problems = check_record({"level": "warning", "msg": "", "time": "yesterday"})
    assert "msg is required" in problems
    assert any(item.startswith("time must be") for item in problems)
    assert any(item.startswith("level must be") for item in problems)
