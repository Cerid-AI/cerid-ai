# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The gateway hides the memory server's live schedule.

``/api/mcp/*`` proxies to the memory server and attaches ``X-API-Key``. The
schedule is a loopback read, so this edge answers 404 for that path and
anything under it, as the first step of the proxy's own ``route`` block.
Sibling ``handle`` blocks are reordered per site: on :8443 ``/api/mcp/*`` ran
first and served the schedule (2026-11-26). Sign-in is not waived for it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CADDY = REPO / "stacks" / "gateway" / "Caddyfile"

# The public tree keeps its own Caddyfile, without the suite routes these tests read.
pytestmark = pytest.mark.skipif(
    "(suite_routes)" not in CADDY.read_text(encoding="utf-8"),
    reason="this tree's Caddyfile has no suite routes",
)

# Exact, trailing slash, and anything under the path. Query is not part of a path match.
_PATHS = (
    "/api/mcp/jobs/expected",
    "/api/mcp/jobs/expected/",
    "/api/mcp/jobs/expected/*",
)


def _code(text: str) -> str:
    """Drop comments so a note cannot satisfy the assertion."""
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _snippet(text: str) -> str:
    code = _code(text)
    _head, marker, tail = code.partition("(suite_routes)")
    assert marker, "suite_routes snippet missing"
    return tail


def test_jobs_expected_404_is_the_first_step_inside_the_mcp_route():
    """Sibling handle blocks are reordered per site, so the 404 lives inside the proxy's own route block,
    whose order Caddy keeps, ahead of the prefix strip and the proxy."""
    snippet = _snippet(CADDY.read_text(encoding="utf-8"))
    lines = [line.strip() for line in snippet.splitlines()]
    start = lines.index("handle /api/mcp/* {")
    assert lines[start + 1] == "route {", lines[start : start + 3]
    assert lines[start + 2].startswith("respond /api/mcp/jobs/expected* ") and "404" in lines[start + 2]
    rest = lines[start + 3 :]
    assert rest.index("uri strip_prefix /api/mcp") < next(i for i, l in enumerate(rest) if l.startswith("reverse_proxy"))
    assert not any(line.startswith("handle /api/mcp/jobs") or (line.startswith("@") and "jobs/expected" in line) for line in lines)


def test_sign_in_is_not_waived_for_the_schedule():
    code = _code(CADDY.read_text(encoding="utf-8"))
    needs = next(line for line in code.splitlines() if "@needs_auth" in line and "not path" in line)
    assert "/api/mcp/jobs/expected" not in needs, needs
