# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Test helpers for the span review queue, which the detector no longer feeds."""
from __future__ import annotations

from core.privacy.spans import MaskedSpan


def candidates(text: str, value: str, kind: str = "address") -> list[MaskedSpan]:
    """A queued candidate for each place ``value`` appears in ``text``."""
    out: list[MaskedSpan] = []
    start = text.find(value)
    while start >= 0:
        out.append(MaskedSpan(kind, start, start + len(value), "candidate", value, "", "", f"[{kind}]"))
        start = text.find(value, start + len(value))
    return out
