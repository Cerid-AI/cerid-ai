# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Write general.open_metrics on a copy of SearXNG's settings.yml.

The committed file keeps the value empty, which leaves /metrics off.
The entrypoint copies settings.yml off the bind mount and points this
script at the copy. SEARXNG_OPEN_METRICS empty or unset stays off.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_LINE = re.compile(r"^(\s*)open_metrics:\s*(.*?)\s*$")


class OpenMetricsError(RuntimeError):
    """The copy cannot be rewritten safely."""


def assert_off_mount(path: Path) -> None:
    """Refuse the directory compose bind-mounts over /etc/searxng."""
    candidates = [path, path.resolve()]
    for candidate in candidates:
        parts = candidate.parts
        under_etc = len(parts) >= 3 and parts[0] == "/" and parts[1] == "etc" and parts[2] == "searxng"
        under_private_etc = (
            len(parts) >= 4
            and parts[0] == "/"
            and parts[1] == "private"
            and parts[2] == "etc"
            and parts[3] == "searxng"
        )
        if under_etc or under_private_etc:
            raise OpenMetricsError(f"refusing to edit the bind mount: {candidate}")


def quote_scalar(value: str) -> str:
    if any(ord(char) < 32 for char in value):
        raise OpenMetricsError("SEARXNG_OPEN_METRICS must be a single line")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def rewrite(text: str, value: str) -> str:
    quoted = quote_scalar(value)
    found = False
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        ending = ""
        body = line
        if body.endswith("\r\n"):
            ending = "\r\n"
            body = body[:-2]
        elif body.endswith("\n"):
            ending = "\n"
            body = body[:-1]
        match = _LINE.match(body)
        if match is None:
            out.append(line)
            continue
        if found:
            raise OpenMetricsError("open_metrics is set more than once")
        found = True
        out.append(f"{match.group(1)}open_metrics: {quoted}{ending}")
    if not found:
        raise OpenMetricsError("open_metrics is missing from settings")
    return "".join(out)


def apply_file(path: Path, value: str) -> None:
    assert_off_mount(path)
    path.write_text(rewrite(path.read_text(encoding="utf-8"), value), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: apply_open_metrics.py SETTINGS.yml", file=sys.stderr)
        return 2
    try:
        apply_file(Path(argv[1]), os.environ.get("SEARXNG_OPEN_METRICS", ""))
    except OpenMetricsError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
