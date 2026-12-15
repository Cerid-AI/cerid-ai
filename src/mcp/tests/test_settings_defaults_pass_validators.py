# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Every config default and every frontend settings default must pass its validator.

Backstops the class of bug where a validator constraint (``ge=``, ``le=``,
``pattern=``) excludes the value the system actually defaults to or that the
settings UI would PATCH. The 2026-04-23 incident: ``auto_inject_threshold``
had ``ge=0.5`` while the runtime default was 0.15 — so PATCH /settings 422'd
the moment a user touched a control.

Two checks:
1. Every field on ``SettingsUpdateRequest`` whose corresponding
   ``config.<NAME>`` constant exists must satisfy the field's bounds.
2. Each settings-registry control that writes with ``settings-patch`` must
   declare a ``default`` that passes the request validator. Those defaults
   live in ``src/web/src/lib/settings-registry/*.ts`` (the source the UI
   resets to and PATCHes). A missing registry, or a patch writer with no
   parseable default, fails the test. Skipping is not a stand-in for coverage.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_DIR = REPO_ROOT / "src" / "web" / "src" / "lib" / "settings-registry"

# ``writer: { kind: "settings-patch", key: "<field>" }`` on one line, as the
# registry files write it. The type-only union in ``types.ts`` uses semicolons
# and no ``writer:`` prefix, so it does not match.
_WRITER_RE = re.compile(
    r'writer:\s*\{\s*kind:\s*"settings-patch"\s*,\s*key:\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*\}'
)
_ID_RE = re.compile(r'id:\s*"([^"]+)"')
_DEFAULT_RE = re.compile(
    r'(?m)^[ \t]*default:\s*('
    r'"[^"\\\n]*"'
    r"|true"
    r"|false"
    r"|-?\d+(?:\.\d+)?"
    r")\s*,"
)


def _setting_span(text: str, index: int) -> tuple[int, int]:
    """Bounds of the ``SettingDef`` object that contains ``index``.

    Registry objects are indented two spaces. Nested objects (``writer``,
    ``scopeOfEffect``, ``dependsOn``) are indented further, so the nearest
    ``\\n  {`` / ``\\n  }`` pair is the setting itself.
    """
    start = text.rfind("\n  {", 0, index)
    if start < 0:
        start = 0
    else:
        start += 1
    end = text.find("\n  }", index)
    if end < 0:
        end = len(text)
    return start, end


def _registry_patch_defaults() -> tuple[list[tuple[str, str, object]], list[str]]:
    """Return ``(cases, problems)`` for every settings-patch default.

    ``cases`` is ``(label, field, value)``. ``problems`` is non-empty when
    the registry is missing or a patch writer has no literal default — the
    caller fails on that instead of dropping the control.
    """
    if not REGISTRY_DIR.is_dir():
        return [], [f"settings registry directory is missing: {REGISTRY_DIR}"]

    files = sorted(REGISTRY_DIR.glob("*.ts"))
    if not files:
        return [], [f"settings registry directory has no .ts files: {REGISTRY_DIR}"]

    cases: list[tuple[str, str, object]] = []
    problems: list[str] = []
    for ts_file in files:
        text = ts_file.read_text(encoding="utf-8")
        for match in _WRITER_RE.finditer(text):
            field = match.group(1)
            span = text[slice(*_setting_span(text, match.start()))]
            id_match = _ID_RE.search(span)
            setting_id = id_match.group(1) if id_match else f"{ts_file.name}@{match.start()}"
            label = f"{ts_file.name}:{setting_id}"
            default_match = _DEFAULT_RE.search(span)
            if default_match is None:
                problems.append(f"{label}: settings-patch key {field!r} has no literal default")
                continue
            raw = default_match.group(1)
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as exc:
                problems.append(f"{label}: default {raw!r} is not JSON ({exc})")
                continue
            cases.append((label, field, value))

    if not cases and not problems:
        problems.append(
            f"no settings-patch defaults found under {REGISTRY_DIR}"
        )
    return cases, problems


_CASES, _PROBLEMS = _registry_patch_defaults()
# An empty parameter list makes pytest skip the test. A missing source has
# to fail, so substitute one parameter the test body rejects.
if not _CASES:
    _CASES = [("settings-registry", "", None)]


# ---------------------------------------------------------------------------
# Test 1 — runtime defaults satisfy their validators
# ---------------------------------------------------------------------------


def test_runtime_defaults_satisfy_settings_validators():
    """Every config default is a value the user could PATCH and have accepted.

    Walks ``SettingsUpdateRequest`` fields, looks up the matching config
    constant (uppercase form), and validates a single-field PATCH payload.
    A failure means: the system *boots* with a value that PATCH /settings
    would *reject* — the exact 2026-04-23 ``auto_inject_threshold`` bug.
    """
    import config
    from app.routers.settings import SettingsUpdateRequest

    failures: list[str] = []
    for field_name in SettingsUpdateRequest.model_fields:
        upper = field_name.upper()
        if not hasattr(config, upper):
            continue
        value = getattr(config, upper)
        if value is None:
            continue
        try:
            SettingsUpdateRequest(**{field_name: value})
        except ValidationError as exc:
            failures.append(f"  {field_name}={value!r}: {exc.errors()[0]['msg']}")

    if failures:
        pytest.fail(
            "Config defaults rejected by their own SettingsUpdateRequest validators:\n"
            + "\n".join(failures)
            + "\n\nEither relax the validator bound or fix the default — but they "
              "must agree. (See 2026-04-23 auto_inject_threshold incident.)",
        )


# ---------------------------------------------------------------------------
# Test 2 — every frontend settings-registry default passes the validator
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label,field,value", _CASES)
def test_registry_default_passes_settings_validator(label: str, field: str, value: object):
    """Each settings-registry default must be a value PATCH /settings accepts.

    The UI resets a control to ``default`` and writes it with the
    ``settings-patch`` key. A failure is the 2026-04-23 bug in its current
    form: the value on the control is one the request model rejects.
    """
    if _PROBLEMS or not field:
        pytest.fail(
            "Settings registry defaults could not be read:\n"
            + "\n".join(f"  {problem}" for problem in _PROBLEMS)
        )

    from app.routers.settings import SettingsUpdateRequest

    if field not in SettingsUpdateRequest.model_fields:
        pytest.fail(
            f"{label}: settings-patch key {field!r} is not a SettingsUpdateRequest field"
        )
    try:
        SettingsUpdateRequest(**{field: value})
    except ValidationError as exc:
        pytest.fail(
            f"Registry default {label} fails SettingsUpdateRequest validator:\n"
            f"  {field}={value!r}\n"
            f"  errors: {exc.errors()}",
        )
