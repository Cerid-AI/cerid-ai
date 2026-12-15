# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Contract tests for ``make audit-deps-json`` / scripts/audit_deps_json.py.

The command's stdout is one JSON object. A crashed tool, non-JSON output, or
a missing binary is ``ok: false``. An accepted advisory whose Re-eval date
has passed stays in the list with that date. The object validates against
scripts/audit-deps-json.schema.json.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("audit_deps_json", ROOT / "scripts" / "audit_deps_json.py")
assert _SPEC and _SPEC.loader
audit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit)

SCHEMA = json.loads((ROOT / "scripts" / "audit-deps-json.schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA)

RAN_AT = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

_FAKE_PY = """#!/bin/bash
[ "$1" = "-c" ] && exit 0
if [ "$1" = "-m" ] && [ "$2" = "pip_audit" ]; then
  shift 2
  mode="${AUDIT_FAKE_MODE:-clean}"
  if [ "$mode" = "missing" ]; then
    echo "No module named pip_audit" >&2
    exit 1
  fi
  printf '%s\\n' "$*" >> "$AUDIT_FAKE_LOG"
  if [ "$1" = "--version" ]; then
    echo "pip-audit 2.10.1"
    exit 0
  fi
  case "$*" in
    *requirements.lock*) key=lock ;;
    *) key=env ;;
  esac
  nfile="$AUDIT_FAKE_DIR/$key"
  n=0
  # PATH is only this bindir, so the counter is read with a bash builtin.
  if [ -f "$nfile" ]; then
    IFS= read -r n < "$nfile" || n=0
  fi
  n=$((n + 1))
  echo "$n" > "$nfile"
  if [ "$mode" = "traceback" ]; then
    echo "Traceback (most recent call last):" >&2
    echo "KeyError: 'ranges'" >&2
    exit 1
  fi
  if [ "$mode" = "text" ]; then
    echo "No known vulnerabilities found"
    exit 0
  fi
  if [ "$mode" = "transient" ] && [ "$n" -le "${AUDIT_FAKE_FAILS:-99}" ]; then
    echo "requests.exceptions.HTTPError: 503 Server Error: Service Unavailable" >&2
    exit 1
  fi
  if [ "$mode" = "vuln" ]; then
    echo "$(<"$AUDIT_FAKE_JSON")"
    exit 1
  fi
  if [ "$mode" = "skip" ]; then
    echo '{"dependencies":[{"name":"torch","skip_reason":"not found on PyPI"}],"fixes":[]}'
    exit 0
  fi
  echo '{"dependencies":[],"fixes":[]}'
  exit 0
fi
echo "unexpected python invocation" >&2
exit 97
"""

_FAKE_NPM = """#!/bin/bash
if [ "$1" = "--version" ]; then
  echo "10.9.2"
  exit 0
fi
if [ "$1" = "audit" ]; then
  if [ -n "${AUDIT_NPM_JSON:-}" ]; then
    echo "$(<"$AUDIT_NPM_JSON")"
    exit "${AUDIT_NPM_RC:-1}"
  fi
  echo '{"auditReportVersion":2,"vulnerabilities":{}}'
  exit 0
fi
exit 1
"""

_LAPSED = """
# CVE-2099-0001 The fixture reaches this id through the fake audit output.
#               Bounded by the test process. Residual: none.
#               Re-eval 2020-04-01 (checked 2020-01-15).
IGNORES=(
  CVE-2099-0001
)
"""

_VULN_JSON = json.dumps(
    {
        "dependencies": [
            {
                "name": "demo",
                "version": "1.0.0",
                "vulns": [{"id": "CVE-2099-0001", "fix_versions": ["1.0.1"], "aliases": ["GHSA-demo-demo-demo"]}],
            }
        ],
        "fixes": [],
    }
)


def _install_fakes(tmp_path: Path, python_body: str | None, npm: bool) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    if python_body is not None:
        program = bindir / "python"
        program.write_text(python_body)
        program.chmod(0o755)
    if npm:
        program = bindir / "npm"
        program.write_text(_FAKE_NPM)
        program.chmod(0o755)
    return bindir


def _run(
    tmp_path: Path,
    *args: str,
    mode: str = "clean",
    python: bool = True,
    npm: bool = True,
    extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bindir = _install_fakes(tmp_path, _FAKE_PY if python else None, npm)
    (tmp_path / "calls").mkdir()
    env = os.environ.copy()
    env["PATH"] = str(bindir)
    env["AUDIT_DEPS_OSV_URL"] = "off"
    env["AUDIT_RETRY_BASE_DELAY"] = "0"
    env["AUDIT_FAKE_MODE"] = mode
    env["AUDIT_FAKE_LOG"] = str(tmp_path / "calls.log")
    env["AUDIT_FAKE_DIR"] = str(tmp_path / "calls")
    env["AUDIT_FAKE_JSON"] = str(tmp_path / "vuln.json")
    (tmp_path / "vuln.json").write_text(_VULN_JSON)
    if python:
        env["PYTHON"] = str(bindir / "python")
    else:
        env["PYTHON"] = str(tmp_path / "no-such-python")
    if extra:
        env.update(extra)
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "audit_deps_json.py"), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _report(proc: subprocess.CompletedProcess[str]) -> dict:
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_schema_itself_is_a_draft2020_schema() -> None:
    Draft202012Validator.check_schema(SCHEMA)


def test_traceback_is_not_a_clean_result(tmp_path: Path) -> None:
    proc = _run(tmp_path, "--native", mode="traceback")
    report = _report(proc)
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert "KeyError" in proc.stderr
    # A crash is not a lookup failure, so each pass is attempted once.
    assert (tmp_path / "calls" / "lock").read_text().strip() == "1"
    assert (tmp_path / "calls" / "env").read_text().strip() == "1"


def test_non_json_text_is_not_a_clean_result(tmp_path: Path) -> None:
    report = _report(_run(tmp_path, "--native", mode="text"))
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert report["advisories"] == []


def test_missing_pip_audit_module_is_not_ok(tmp_path: Path) -> None:
    report = _report(_run(tmp_path, "--native", mode="missing"))
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert report["tool"][0] == {"name": "pip-audit", "version": "missing"}


def test_missing_python_binary_is_not_ok(tmp_path: Path) -> None:
    report = _report(_run(tmp_path, "--native", python=False))
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert report["tool"][0]["version"] == "missing"


def test_missing_docker_is_not_ok(tmp_path: Path) -> None:
    report = _report(_run(tmp_path, mode="clean"))
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert report["tool"][0] == {"name": "docker", "version": "missing"}
    assert report["tool"][1]["name"] == "npm"


def test_missing_npm_is_not_ok(tmp_path: Path) -> None:
    report = _report(_run(tmp_path, "--native", npm=False))
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert report["tool"][1] == {"name": "npm", "version": "missing"}


def test_lookup_failure_stops_after_three_attempts(tmp_path: Path) -> None:
    proc = _run(tmp_path, "--native", mode="transient", extra={"AUDIT_FAKE_FAILS": "99"})
    report = _report(proc)
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert (tmp_path / "calls" / "lock").read_text().strip() == "3"
    assert (tmp_path / "calls" / "env").read_text().strip() == "3"


def test_transient_lookup_failure_then_succeeds(tmp_path: Path) -> None:
    report = _report(_run(tmp_path, "--native", mode="transient", extra={"AUDIT_FAKE_FAILS": "2"}))
    VALIDATOR.validate(report)
    assert report["ok"] is True
    assert (tmp_path / "calls" / "lock").read_text().strip() == "3"


def test_json_pass_does_not_pass_ignore_vuln_and_covers_both_manifests(tmp_path: Path) -> None:
    accept = tmp_path / "ignores.txt"
    accept.write_text(_LAPSED)
    npm_json = tmp_path / "npm.json"
    npm_json.write_text(
        '{"auditReportVersion":2,"vulnerabilities":{"left-pad":{"name":"left-pad","severity":"moderate",'
        '"via":[{"source":1,"name":"left-pad","severity":"moderate",'
        '"url":"https://github.com/advisories/GHSA-ffff-ffff-ffff","range":"<9.9.9"}],'
        '"fixAvailable":{"name":"left-pad","version":"9.9.9"},'
        '"nodes":["node_modules/left-pad"]}}}'
    )
    proc = _run(
        tmp_path,
        "--native",
        mode="vuln",
        extra={"AUDIT_DEPS_ACCEPT_PY": str(accept), "AUDIT_NPM_JSON": str(npm_json), "AUDIT_NPM_RC": "1"},
    )
    report = _report(proc)
    VALIDATOR.validate(report)
    assert report["ok"] is True
    log = (tmp_path / "calls.log").read_text()
    assert "--ignore-vuln" not in log
    assert "requirements.lock" in log
    assert "--format json" in log
    assert "--vulnerability-service osv" in log
    listed = [item for item in report["advisories"] if item["id"] == "CVE-2099-0001"]
    assert {item["manifest"] for item in listed} == {
        "src/mcp/requirements.lock",
        "src/mcp/requirements.txt",
    }
    assert all(item["accepted"]["reeval"] == "2020-04-01" for item in listed)
    npm = next(item for item in report["advisories"] if item["id"] == "GHSA-ffff-ffff-ffff")
    assert npm["severity"] == "medium"
    assert npm["manifest"] == "src/web/package-lock.json"
    assert npm["fixed_in"] == ["9.9.9"]
    assert "accepted" not in npm


def test_skipped_dependency_is_not_a_clean_result(tmp_path: Path) -> None:
    proc = _run(tmp_path, "--native", mode="skip")
    report = _report(proc)
    VALIDATOR.validate(report)
    assert report["ok"] is False
    assert report["advisories"] == []
    assert "skipped" in proc.stderr


def test_lapsed_reeval_stays_listed_with_that_date() -> None:
    table = audit.parse_acceptances(_LAPSED, "scripts/audit-python-deps.sh")
    document = json.loads(_VULN_JSON)
    advisories, skips = audit.advisories_from_pip(document, "src/mcp/requirements.lock")
    assert skips == []
    audit.attach_acceptances(advisories, table, RAN_AT)
    assert len(advisories) == 1
    assert advisories[0]["accepted"] == {
        "reason_ref": "scripts/audit-python-deps.sh#CVE-2099-0001",
        "reeval": "2020-04-01",
    }
    report = {
        "repo": "cerid-ai-internal",
        "ran_at": "2026-12-12T12:00:00Z",
        "tool": [{"name": "pip-audit", "version": "2.10.1"}, {"name": "npm", "version": "10.9.2"}],
        "ok": True,
        "advisories": advisories,
    }
    VALIDATOR.validate(report)


def test_reeval_more_than_90_days_after_checked_is_listed_without_accepted() -> None:
    text = """
# CVE-2099-0002 The fixture reaches this id through the parser.
#               Bounded by the test. Residual: none.
#               Re-eval 2020-06-01 (checked 2020-01-15).
IGNORES=(
  CVE-2099-0002
)
"""
    table = audit.parse_acceptances(text, "scripts/audit-python-deps.sh")
    assert table["CVE-2099-0002"].qualifies(RAN_AT) is False
    document = {
        "dependencies": [
            {"name": "demo", "version": "1", "vulns": [{"id": "CVE-2099-0002", "fix_versions": [], "aliases": []}]}
        ],
        "fixes": [],
    }
    advisories, _skips = audit.advisories_from_pip(document, "src/mcp/requirements.lock")
    audit.attach_acceptances(advisories, table, RAN_AT)
    assert len(advisories) == 1
    assert "accepted" not in advisories[0]


def test_a_date_without_a_reach_case_is_not_accepted() -> None:
    text = """
# CVE-2099-0003 Re-eval 2026-02-01 (checked 2026-01-01).
IGNORES=(
  CVE-2099-0003
)
"""
    table = audit.parse_acceptances(text, "scripts/audit-python-deps.sh")
    assert table["CVE-2099-0003"].reach is False
    assert table["CVE-2099-0003"].qualifies(RAN_AT) is False


def test_exactly_90_days_is_accepted_and_91_is_not() -> None:
    def block(reeval: str) -> str:
        return f"""
# CVE-2099-0004 The fixture reaches this id through the parser.
#               Bounded by the test. Residual: none.
#               Re-eval {reeval} (checked 2026-01-01).
IGNORES=(
  CVE-2099-0004
)
"""

    on_the_day = audit.parse_acceptances(block("2026-04-01"), "scripts/audit-python-deps.sh")
    past_the_day = audit.parse_acceptances(block("2026-04-02"), "scripts/audit-python-deps.sh")
    assert on_the_day["CVE-2099-0004"].qualifies(RAN_AT) is True
    assert past_the_day["CVE-2099-0004"].qualifies(RAN_AT) is False


def test_real_ignore_block_parses_with_its_reach_cases() -> None:
    text = (ROOT / "scripts" / "audit-python-deps.sh").read_text()
    table = audit.parse_acceptances(text, "scripts/audit-python-deps.sh")
    expect = {
        "CVE-2026-45829": ("2027-03-02", "2026-12-02"),
        "CVE-2026-45830": ("2027-03-02", None),
        "CVE-2026-45831": ("2027-03-02", "2026-12-02"),
        "CVE-2026-45833": ("2027-03-02", "2026-12-02"),
        "PYSEC-2026-4403": ("2027-01-12", "2026-12-12"),
        "PYSEC-2026-4404": ("2027-01-12", "2026-12-12"),
        "PYSEC-2026-4405": ("2027-01-12", "2026-12-12"),
        "PYSEC-2026-4406": ("2027-01-12", "2026-12-12"),
    }
    assert set(table) == set(expect)
    for ident, (reeval, checked) in expect.items():
        entry = table[ident]
        assert entry.reeval.isoformat() == reeval
        assert (None if entry.checked is None else entry.checked.isoformat()) == checked
        assert entry.reach is True
        assert entry.qualifies(RAN_AT) is True
        assert entry.reason_ref == f"scripts/audit-python-deps.sh#{ident}"


def test_cvss_v3_qualitative_scale() -> None:
    assert audit.cvss_v3_base("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") == audit.Decimal("9.8")
    assert audit.cvss_v3_base("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H") == audit.Decimal("10.0")
    assert audit.cvss_v3_base("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:N") == audit.Decimal("0")
    critical = audit.label_from_osv(
        {"severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}
    )
    assert critical == "critical"
    # An explicit label wins over a vector, and a v4-only document is not guessed.
    assert audit.label_from_osv(
        {
            "database_specific": {"severity": "MODERATE"},
            "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
        }
    ) == "medium"
    assert (
        audit.label_from_osv(
            {"severity": [{"type": "CVSS_V4", "score": "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"}]}
        )
        is None
    )


def test_npm_info_severity_is_unknown_and_boolean_fix_is_not_a_version() -> None:
    document = {
        "vulnerabilities": {
            "demo": {
                "name": "demo",
                "severity": "info",
                "via": [{"name": "demo", "severity": "info", "url": "https://github.com/advisories/GHSA-abcd-efgh-ijkl"}],
                "fixAvailable": True,
            }
        }
    }
    found = audit.advisories_from_npm(document, {"packages": {"node_modules/demo": {"version": "0.1.0"}}}, "src/web/package-lock.json")
    assert found == [
        {
            "id": "GHSA-abcd-efgh-ijkl",
            "aliases": [],
            "package": "demo",
            "version": "0.1.0",
            "severity": "unknown",
            "fixed_in": [],
            "manifest": "src/web/package-lock.json",
        }
    ]


def test_schema_rejects_a_severity_outside_the_enum() -> None:
    report = {
        "repo": "cerid-ai-internal",
        "ran_at": "2026-12-12T12:00:00Z",
        "tool": [{"name": "npm", "version": "10.9.2"}],
        "ok": True,
        "advisories": [
            {
                "id": "GHSA-abcd-efgh-ijkl",
                "aliases": [],
                "package": "demo",
                "version": "1",
                "severity": "moderate",
                "fixed_in": [],
                "manifest": "src/web/package-lock.json",
            }
        ],
    }
    with pytest.raises(ValidationError):
        VALIDATOR.validate(report)


def test_docker_script_emits_json_and_does_not_ignore_vulns() -> None:
    script = audit.docker_inner_script("2.10.1")
    assert "--format json" in script
    assert "--ignore-vuln" not in script
    assert "pip-audit==2.10.1" in script
    assert "printf 'CERID_PASS %s %s\\n'" in script


def test_shell_retry_settings_are_what_the_wrapper_reads() -> None:
    settings = audit.load_audit_settings((ROOT / "scripts" / "audit-python-deps.sh").read_text())
    assert settings.pip_audit_version == "2.10.1"
    assert settings.image == "python:3.12-slim"
    assert settings.attempts == 3
    assert settings.transient.search("requests.exceptions.HTTPError: 503 Server Error")
    assert settings.transient.search("KeyError: 'ranges'") is None
