# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""One rule for whether a stored API key is usable.

Setup status, the configured-providers list, the credits probe, and the
wizard's persist path all ask this. A display sentinel or an obvious
placeholder must not count as configured, and must not be written back
over a real key.
"""

from __future__ import annotations

import re
import unicodedata

# Display-only sentinels the frontend round-trips when the user never
# typed a real key (the field shows e.g. "(from .env)" as a masked
# placeholder). Persisting these would clobber the real env value with
# the literal placeholder string and brick auth on the next restart.
KEY_PLACEHOLDERS = {"(from .env)", "(configured)", "__env__"}

# Every key-bearing provider in PROVIDER_REGISTRY (OpenRouter, OpenAI,
# Anthropic, xAI, Google) issues keys longer than this. Shorter values
# are placeholders, truncations, or test stubs, not credentials.
_MIN_USABLE_KEY_LENGTH = 16

# Docs and wizard templates: "your-api-key-here", "your_key_here",
# "YOUR.OPENROUTER.KEY.HERE".
_TEMPLATE_RE = re.compile(r"your[-_.\s_].*here", re.IGNORECASE)


def normalized_api_key(value: str | None) -> str:
    """Strip whitespace and one layer of surrounding quotes.

    Matches the quote-stripping ``get_configured_providers`` already
    applied before this rule existed, so a quoted env value is judged
    on the key inside the quotes.
    """
    if not isinstance(value, str):
        return ""
    return value.strip().strip('"').strip("'").strip()


def _has_whitespace_or_control(value: str) -> bool:
    for ch in value:
        if ch.isspace() or unicodedata.category(ch) == "Cc":
            return True
    return False


def is_usable_api_key(value: str | None) -> bool:
    """True when ``value`` is worth treating as a configured API key.

    Rejects empty values, display sentinels, internal whitespace or
    control characters, values shorter than 16 characters, angle-bracket
    placeholders, and ``your-...-here`` template text.
    """
    key = normalized_api_key(value)
    if not key or key in KEY_PLACEHOLDERS:
        return False
    if len(key) < _MIN_USABLE_KEY_LENGTH:
        return False
    if _has_whitespace_or_control(key):
        return False
    if "<" in key or ">" in key:
        return False
    if _TEMPLATE_RE.search(key):
        return False
    return True
