# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The masked cloud fallback (approved 2026-11-24): every message bound for a
cloud model has its definite spans masked; a local model sees them unmasked."""
from __future__ import annotations

from typing import Any

from core.privacy.spans import mask_for_cloud


def _mask_content(content: Any, known: Any) -> Any:
    if isinstance(content, str):
        return mask_for_cloud(content, known)
    if isinstance(content, list):
        return [
            {**part, "text": mask_for_cloud(part["text"], known)}
            if isinstance(part, dict) and isinstance(part.get("text"), str) else part
            for part in content
        ]
    return content


def mask_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy of ``messages`` with every text part masked against one registry
    snapshot; the input is untouched. An unusable registry refuses the call."""
    from core.privacy.registry import known_values
    from core.routing.egress import EgressRefused

    known = known_values()
    if not known.ready:
        raise EgressRefused("cloud LLM call", f"the span registry is unavailable ({known.reason})")
    return [{**m, "content": _mask_content(m.get("content"), known)} if "content" in m else m for m in messages]
