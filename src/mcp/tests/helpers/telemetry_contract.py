# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Contract checks for the memory server's vendored estate telemetry kit.

Later CA1 steps call these over this server's real output: a JSON log record,
a ``GET /healthz`` response, a ``job.finished`` record, and the ``/metrics``
exposition. Each returns the kit's problem list. An empty list means the
output meets ``docs/telemetry-standard.md``.
"""
from __future__ import annotations

from typing import Mapping

from core.telemetry_kit.estate_telemetry import check_healthz as _check_healthz
from core.telemetry_kit.estate_telemetry import check_job_finished as _check_job_finished
from core.telemetry_kit.estate_telemetry import check_record as _check_record
from core.telemetry_kit.estate_telemetry_metrics import check_exposition as _check_exposition

# Catalog owner for the memory server. Hyphens fold to underscores in metric
# names (``cerid_ai_internal_``), as in the telemetry standard §5.
OWNER = "cerid-ai-internal"


def check_record(obj: Mapping) -> list[str]:
    """Problems in one JSON log record, or an empty list when it meets §1."""
    return list(_check_record(obj))


def check_healthz(status_code: int, body: Mapping) -> list[str]:
    """Problems in one ``GET /healthz`` response, or an empty list when it meets §3."""
    return list(_check_healthz(status_code, body))


def check_job_finished(obj: Mapping) -> list[str]:
    """Problems in one ``job.finished`` record, or an empty list when it meets §4."""
    return list(_check_job_finished(obj))


def check_exposition(text: str, owner: str = OWNER) -> list[str]:
    """Problems in one OpenMetrics document, or an empty list when it meets §5.

    ``owner`` defaults to this server's catalog owner.
    """
    return list(_check_exposition(text, owner))
