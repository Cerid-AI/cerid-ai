# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""SearXNG stays on the 2026.11.23 pin and takes open_metrics from the environment.

The pinned image has no environment name for general.open_metrics. The
compose entrypoint copies settings.yml off the bind mount and fills the
copy. An empty SEARXNG_OPEN_METRICS leaves /metrics off. The published
port stays on host loopback.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
_PORT = "127.0.0.1:${CERID_PORT_SEARXNG:-8080}:8080"
_QUOTED_SECRET = re.compile(r"(?i)\b(password|secret|token)\s*[:=]\s*['\"]")


def _load():
    path = REPO / "stacks" / "infrastructure" / "searxng" / "apply_open_metrics.py"
    spec = importlib.util.spec_from_file_location("apply_open_metrics", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _service() -> dict:
    text = (REPO / "docker-compose.yml").read_text()
    return yaml.safe_load(text)["services"]["searxng"]


def test_searxng_keeps_the_pinned_image_and_loopback_port() -> None:
    service = _service()
    # Dated and hashed, never a floating tag; Dependabot moves the date.
    assert re.fullmatch(r"searxng/searxng:\d{4}\.\d{1,2}\.\d{1,2}-[0-9a-f]{9}", service["image"]), service["image"]
    assert service["ports"] == [_PORT]
    assert all(str(port).startswith("127.0.0.1:") for port in service["ports"])
    assert service["entrypoint"] == ["/bin/sh", "/etc/searxng/open-metrics-entrypoint.sh"]
    assert "SEARXNG_OPEN_METRICS=${SEARXNG_OPEN_METRICS:-}" in service["environment"]


def test_committed_settings_leave_open_metrics_off() -> None:
    settings = (REPO / "stacks" / "infrastructure" / "searxng" / "settings.yml").read_text()
    assert re.search(r'(?m)^\s*open_metrics:\s*""\s*$', settings)
    assert _QUOTED_SECRET.search(settings) is None
    script = (REPO / "stacks" / "infrastructure" / "searxng" / "open-metrics-entrypoint.sh").read_text()
    assert "runtime=/tmp/searxng-runtime" in script
    assert 'cp /etc/searxng/settings.yml "$runtime/settings.yml"' in script
    assert "export SEARXNG_SETTINGS_PATH=" in script
    assert "exec /usr/local/searxng/entrypoint.sh" in script
    assert _QUOTED_SECRET.search(script) is None


def test_rewrite_quotes_a_value_and_leaves_empty_off() -> None:
    module = _load()
    source = 'general:\n  open_metrics: ""\nsearch:\n  formats:\n    - html\n'
    assert module.rewrite(source, "") == source
    assert module.rewrite(source, "on") == source.replace('""', '"on"')
    escaped = module.rewrite(source, 'a"b\\c')
    assert 'open_metrics: "a\\"b\\\\c"' in escaped
    with pytest.raises(module.OpenMetricsError):
        module.rewrite(source, "a\nb")
    with pytest.raises(module.OpenMetricsError):
        module.rewrite("general:\n  open_metrics: \"\"\n  open_metrics: \"\"\n", "on")
    with pytest.raises(module.OpenMetricsError):
        module.rewrite("server:\n  limiter: false\n", "on")


def test_apply_file_refuses_the_bind_mount_and_writes_a_copy(tmp_path: Path) -> None:
    module = _load()
    with pytest.raises(module.OpenMetricsError):
        module.apply_file(Path("/etc/searxng/settings.yml"), "on")
    target = tmp_path / "settings.yml"
    target.write_text('general:\n  open_metrics: ""\n', encoding="utf-8")
    module.apply_file(target, "on")
    assert target.read_text(encoding="utf-8") == 'general:\n  open_metrics: "on"\n'
