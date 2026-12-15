#!/usr/bin/env python3
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""One JSON object covering the Python and npm dependency audits.

stdout is exactly one object:

    {repo, ran_at, tool: [{name, version}], ok, advisories: [...]}

``ok`` is false when a tool crashes, a vulnerability-service lookup still
fails after the same three attempts ``scripts/audit-python-deps.sh`` uses,
or docker / pip-audit / npm is missing. An empty advisory list is a clean
run, not a failure. A skipped dependency (pip-audit ``skip_reason``) is not
a clean run either: the package was not audited, which is how a PyPI skip
used to hide torch.

Default mode matches the shell script: both Python passes run in
``python:3.12-slim`` via Docker. ``--native`` audits the lock and the
current interpreter on this machine. Neither mode passes ``--ignore-vuln``.
Acceptances are applied here, from the curated blocks, so a lapsed Re-eval
stays listed with ``accepted.reeval`` set to that date.

Severity is taken from the source when it states one. npm's ``moderate`` is
its name for medium. pip-audit 2.10.1 does not emit a severity; the OSV
document's ``database_specific.severity`` label is used when present, and a
CVSS v3 vector is scored with the CVSS v3.1 qualitative scale. A CVSS v4
vector is not reduced to a label (that calculator is a lookup table this
wrapper does not approximate). Anything else is ``unknown``.

The process exits 0 when the object was written. Tool failure lives in
``ok``, so a missing docker still prints a valid report.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON_AUDIT = ROOT / "scripts" / "audit-python-deps.sh"
NPM_ACCEPT = ROOT / "scripts" / "audit-npm-ignores.txt"
LOCK_MANIFEST = "src/mcp/requirements.lock"
FRESH_MANIFEST = "src/mcp/requirements.txt"
NPM_MANIFEST = "src/web/package-lock.json"

REEVAL_WINDOW_DAYS = 90
LOOKUP_ATTEMPTS = 3
OSV_TIMEOUT_S = 20

_SEVERITY_RANK = {"unknown": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
_LABELS = {
    "critical": "critical",
    "high": "high",
    "moderate": "medium",  # npm's word for medium
    "medium": "medium",
    "low": "low",
}
_ID_RE = re.compile(r"CVE-\d{4}-\d+|GHSA-[A-Za-z0-9-]+|PYSEC-\d{4}-\d+")
_HEADER_RE = re.compile(r"^#\s*(" + _ID_RE.pattern + r")\b")
_ARRAY_RE = re.compile(r"^(?:NPM_)?IGNORES=\((.*?)\)", re.S | re.M)
_REEVAL_RE = re.compile(r"[Rr]e-eval:?\s*(\d{4}-\d{2}-\d{2})")
_CHECKED_RE = re.compile(r"checked\s+(\d{4}-\d{2}-\d{2})")
_GHSA_URL_RE = re.compile(r"(GHSA-[A-Za-z0-9-]+)")
_FRAME_RE = re.compile(
    r"CERID_PASS (\S+) (\d+)\n"
    r"CERID_STDOUT_BEGIN\n(.*?)CERID_STDOUT_END_7c1e\n"
    r"CERID_STDERR_BEGIN\n(.*?)CERID_STDERR_END_7c1e\n",
    re.S,
)


class Acceptance:
    def __init__(self, ident: str, reeval: date | None, checked: date | None, reach: bool, reason_ref: str):
        self.ident = ident
        self.reeval = reeval
        self.checked = checked
        self.reach = reach
        self.reason_ref = reason_ref

    def qualifies(self, ran_at: datetime) -> bool:
        """True when the curation itself is in force, including a lapsed date.

        The Re-eval date must fall at most 90 days after ``checked`` (or
        after ``ran_at`` when the entry has no checked date). A date that
        has already passed still qualifies: the advisory stays listed and
        keeps ``accepted``. A date set further out than 90 days does not.
        """
        if not self.reach or self.reeval is None:
            return False
        anchor = self.checked or ran_at.date()
        return (self.reeval - anchor) <= timedelta(days=REEVAL_WINDOW_DAYS)


def parse_acceptances(text: str, source: str) -> dict[str, Acceptance]:
    """Ids in the IGNORES / NPM_IGNORES array, documented by the comment above each id."""
    match = _ARRAY_RE.search(text)
    id_list = _ID_RE.findall(match.group(1)) if match else []
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    buf: list[str] = []

    def close() -> None:
        nonlocal current, buf
        if current is not None and current not in blocks:
            blocks[current] = buf
        current = None
        buf = []

    for line in text.splitlines():
        header = _HEADER_RE.match(line)
        if header:
            close()
            current = header.group(1)
            buf = [line]
        elif current is not None and line.startswith("#"):
            buf.append(line)
        elif current is not None:
            close()
    close()

    out: dict[str, Acceptance] = {}
    for ident in id_list:
        block = "\n".join(blocks.get(ident, []))
        reeval = _parse_date(_REEVAL_RE.search(block))
        checked = _parse_date(_CHECKED_RE.search(block))
        out[ident] = Acceptance(
            ident=ident,
            reeval=reeval,
            checked=checked,
            reach=_has_reach_case(block, ident),
            reason_ref=f"{source}#{ident}",
        )
    return out


def _parse_date(match: re.Match[str] | None) -> date | None:
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _has_reach_case(block: str, ident: str) -> bool:
    """Prose beyond the id and the Re-eval / checked dates.

    Three ordinary words is the bar: a bare ``Re-eval`` line is not a reach
    case, and every curated entry in the shell script clears it.
    """
    text = re.sub(r"^#\s?", "", block, flags=re.M)
    text = _REEVAL_RE.sub(" ", text)
    text = _CHECKED_RE.sub(" ", text)
    text = _ID_RE.sub(" ", text)
    words = re.findall(r"[A-Za-z]{4,}", text)
    return len(words) >= 3


def load_acceptances(root: Path) -> dict[str, Acceptance]:
    python_path = Path(os.environ.get("AUDIT_DEPS_ACCEPT_PY", str(PYTHON_AUDIT)))
    npm_path = Path(os.environ.get("AUDIT_DEPS_ACCEPT_NPM", str(NPM_ACCEPT)))
    if not python_path.is_absolute():
        python_path = root / python_path
    if not npm_path.is_absolute():
        npm_path = root / npm_path
    found: dict[str, Acceptance] = {}
    if python_path.is_file():
        rel = _relative(root, python_path)
        found.update(parse_acceptances(python_path.read_text(), rel))
    if npm_path.is_file():
        rel = _relative(root, npm_path)
        found.update(parse_acceptances(npm_path.read_text(), rel))
    return found


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def acceptance_for(
    adv_id: str, aliases: list[str], table: dict[str, Acceptance], ran_at: datetime
) -> dict[str, str] | None:
    for ident in (adv_id, *aliases):
        entry = table.get(ident)
        if entry is not None and entry.qualifies(ran_at):
            return {"reason_ref": entry.reason_ref, "reeval": entry.reeval.isoformat()}
    return None


def label_from_osv(document: dict) -> str | None:
    """An explicit severity word OSV stated, or a CVSS v3 qualitative rating.

    Returns None when the document supplies neither. CVSS v2 and v4 vectors
    are left unscored: v2 has no critical band that matches this contract,
    and v4's score is a macrovector table this wrapper does not approximate.
    """
    labels: list[str] = []
    for word in _explicit_severity_words(document):
        mapped = _LABELS.get(word.strip().lower())
        if mapped:
            labels.append(mapped)
    if labels:
        return _worse(*labels)
    scores: list[str] = []
    for vector in _cvss_v3_vectors(document):
        score = cvss_v3_base(vector)
        if score is not None:
            band = _qualitative(score)
            if band != "unknown":
                scores.append(band)
    if scores:
        return _worse(*scores)
    return None


def _explicit_severity_words(document: dict) -> list[str]:
    words: list[str] = []

    def take(node: object) -> None:
        if not isinstance(node, dict):
            return
        for key in ("database_specific", "ecosystem_specific"):
            block = node.get(key)
            if isinstance(block, dict) and isinstance(block.get("severity"), str):
                words.append(block["severity"])

    take(document)
    affected = document.get("affected")
    if isinstance(affected, list):
        for item in affected:
            take(item)
    return words


def _cvss_v3_vectors(document: dict) -> list[str]:
    found: list[str] = []

    def take(node: object) -> None:
        if not isinstance(node, dict):
            return
        entries = node.get("severity")
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") != "CVSS_V3":
                continue
            score = entry.get("score")
            if isinstance(score, str) and score.startswith("CVSS:3"):
                found.append(score)

    take(document)
    affected = document.get("affected")
    if isinstance(affected, list):
        for item in affected:
            take(item)
    return found


def _qualitative(score: Decimal) -> str:
    # CVSS "None" (0.0) has no contract bucket.
    if score <= 0:
        return "unknown"
    if score < Decimal("4.0"):
        return "low"
    if score < Decimal("7.0"):
        return "medium"
    if score < Decimal("9.0"):
        return "high"
    return "critical"


def _worse(*bands: str) -> str:
    return max(bands, key=lambda band: _SEVERITY_RANK[band])


def cvss_v3_base(vector: str) -> Decimal | None:
    """CVSS v3.0 / v3.1 base score, or None when the vector is incomplete."""
    metrics: dict[str, str] = {}
    for piece in vector.split("/"):
        if piece.startswith("CVSS:") or ":" not in piece:
            continue
        key, value = piece.split(":", 1)
        metrics[key] = value
    try:
        attack = {"N": Decimal("0.85"), "A": Decimal("0.62"), "L": Decimal("0.55"), "P": Decimal("0.2")}[
            metrics["AV"]
        ]
        complexity = {"L": Decimal("0.77"), "H": Decimal("0.44")}[metrics["AC"]]
        interaction = {"N": Decimal("0.85"), "R": Decimal("0.62")}[metrics["UI"]]
        impact_w = {"H": Decimal("0.56"), "L": Decimal("0.22"), "N": Decimal("0")}
        confidentiality = impact_w[metrics["C"]]
        integrity = impact_w[metrics["I"]]
        availability = impact_w[metrics["A"]]
        scope_changed = metrics["S"] == "C"
        if metrics["S"] not in {"C", "U"}:
            return None
        privilege = (
            {"N": Decimal("0.85"), "L": Decimal("0.68"), "H": Decimal("0.50")}
            if scope_changed
            else {"N": Decimal("0.85"), "L": Decimal("0.62"), "H": Decimal("0.27")}
        )[metrics["PR"]]
    except KeyError:
        return None
    exploitability = Decimal("8.22") * attack * complexity * privilege * interaction
    isc = Decimal(1) - (Decimal(1) - confidentiality) * (Decimal(1) - integrity) * (Decimal(1) - availability)
    if scope_changed:
        impact = Decimal("7.52") * (isc - Decimal("0.029")) - Decimal("3.25") * (isc - Decimal("0.02")) ** 15
    else:
        impact = Decimal("6.42") * isc
    if impact <= 0:
        return Decimal(0)
    if scope_changed:
        raw = min(Decimal("1.08") * (impact + exploitability), Decimal(10))
    else:
        raw = min(impact + exploitability, Decimal(10))
    return _cvss_roundup(raw)


def _cvss_roundup(value: Decimal) -> Decimal:
    """FIRST.org Roundup: ceiling to one decimal, with exact tenths unchanged."""
    scaled = (value * Decimal(100000)).to_integral_value(rounding=ROUND_HALF_UP)
    if scaled % 10000 == 0:
        return scaled / Decimal(100000)
    return (scaled // 10000 + 1) / Decimal(10)


def advisories_from_pip(document: dict, manifest: str) -> tuple[list[dict], list[str]]:
    """Return advisories and any skip reasons. Severity is filled in later."""
    advisories: list[dict] = []
    skips: list[str] = []
    deps = document.get("dependencies")
    if not isinstance(deps, list):
        return [], ["pip-audit JSON has no dependencies array"]
    for dep in deps:
        if not isinstance(dep, dict):
            continue
        if "skip_reason" in dep:
            name = dep.get("name") if isinstance(dep.get("name"), str) else "?"
            reason = dep.get("skip_reason")
            skips.append(f"{name}: {reason}")
            continue
        name = dep.get("name")
        version = dep.get("version")
        vulns = dep.get("vulns")
        if not isinstance(name, str) or not isinstance(version, str) or not isinstance(vulns, list):
            continue
        for vuln in vulns:
            if not isinstance(vuln, dict) or not isinstance(vuln.get("id"), str):
                continue
            aliases = [a for a in vuln.get("aliases") or [] if isinstance(a, str) and a != vuln["id"]]
            fixes = [v for v in vuln.get("fix_versions") or [] if isinstance(v, str)]
            advisories.append(
                {
                    "id": vuln["id"],
                    "aliases": sorted(set(aliases)),
                    "package": name,
                    "version": version,
                    "severity": "unknown",
                    "fixed_in": sorted(set(fixes)),
                    "manifest": manifest,
                }
            )
    return advisories, skips


def advisories_from_npm(document: dict, lock: dict, manifest: str) -> list[dict]:
    vulns = document.get("vulnerabilities")
    if not isinstance(vulns, dict):
        return []
    advisories: list[dict] = []
    for name, entry in vulns.items():
        if not isinstance(entry, dict):
            continue
        via = entry.get("via")
        if not isinstance(via, list):
            continue
        fixed = _npm_fixed_in(entry.get("fixAvailable"))
        for item in via:
            if not isinstance(item, dict):
                continue
            package = item.get("name") if isinstance(item.get("name"), str) else name
            adv_id = _npm_id(item, package)
            severity = _npm_severity(item.get("severity"), entry.get("severity"))
            for version in _lock_versions(lock, package):
                advisories.append(
                    {
                        "id": adv_id,
                        "aliases": [],
                        "package": package,
                        "version": version,
                        "severity": severity,
                        "fixed_in": list(fixed),
                        "manifest": manifest,
                    }
                )
    return advisories


def _npm_id(via: dict, package: str) -> str:
    url = via.get("url")
    if isinstance(url, str):
        match = _GHSA_URL_RE.search(url)
        if match:
            return match.group(1)
    source = via.get("source")
    if isinstance(source, str) and source:
        return source
    if isinstance(source, int):
        return str(source)
    return package


def _npm_severity(via_severity: object, entry_severity: object) -> str:
    for candidate in (via_severity, entry_severity):
        if isinstance(candidate, str) and candidate.strip():
            return _LABELS.get(candidate.strip().lower(), "unknown")
    return "unknown"


def _npm_fixed_in(fix_available: object) -> list[str]:
    # A bare true means npm knows a fix exists and does not name the version.
    if isinstance(fix_available, dict) and isinstance(fix_available.get("version"), str):
        return [fix_available["version"]]
    return []


def _lock_versions(lock: dict, package: str) -> list[str]:
    packages = lock.get("packages") if isinstance(lock, dict) else None
    if not isinstance(packages, dict):
        return [""]
    suffix = f"node_modules/{package}"
    found: list[str] = []
    for path, meta in packages.items():
        if not isinstance(path, str) or not isinstance(meta, dict):
            continue
        if path != suffix and not path.endswith("/" + suffix):
            continue
        version = meta.get("version")
        if isinstance(version, str) and version and version not in found:
            found.append(version)
    return found or [""]


def attach_acceptances(advisories: list[dict], table: dict[str, Acceptance], ran_at: datetime) -> None:
    for advisory in advisories:
        accepted = acceptance_for(advisory["id"], advisory["aliases"], table, ran_at)
        if accepted is not None:
            advisory["accepted"] = accepted


def apply_osv_severity(advisories: list[dict], documents: dict[str, dict]) -> None:
    for advisory in advisories:
        if advisory["severity"] != "unknown":
            continue
        for ident in (advisory["id"], *advisory["aliases"]):
            document = documents.get(ident)
            if not isinstance(document, dict):
                continue
            label = label_from_osv(document)
            if label:
                advisory["severity"] = label
                break


def dedupe(advisories: list[dict]) -> list[dict]:
    merged: dict[tuple[str, str, str, str], dict] = {}
    for advisory in advisories:
        key = (advisory["manifest"], advisory["id"], advisory["package"], advisory["version"])
        current = merged.get(key)
        if current is None:
            merged[key] = advisory
            continue
        current["aliases"] = sorted(set(current["aliases"]) | set(advisory["aliases"]))
        current["fixed_in"] = sorted(set(current["fixed_in"]) | set(advisory["fixed_in"]))
        current["severity"] = _worse(current["severity"], advisory["severity"])
        if "accepted" not in current and "accepted" in advisory:
            current["accepted"] = advisory["accepted"]
    return sorted(merged.values(), key=lambda item: (item["manifest"], item["package"], item["id"], item["version"]))


class AuditSettings:
    def __init__(self, image: str, pip_audit_version: str, transient: re.Pattern[str], delay_s: int, attempts: int):
        self.image = image
        self.pip_audit_version = pip_audit_version
        self.transient = transient
        self.delay_s = delay_s
        self.attempts = attempts


def load_audit_settings(text: str) -> AuditSettings:
    image = _shell_assign(text, "PYTHON_IMAGE")
    version = _shell_assign(text, "PIP_AUDIT_VERSION")
    transient = _shell_assign(text, "TRANSIENT_RE")
    delay_match = re.search(r"AUDIT_RETRY_BASE_DELAY:-\s*(\d+)", text)
    attempt_match = re.search(r'audit_attempt" -ge (\d+)', text)
    if delay_match is None or attempt_match is None:
        raise RuntimeError("scripts/audit-python-deps.sh retry settings were not found")
    env_delay = os.environ.get("AUDIT_RETRY_BASE_DELAY")
    delay = int(env_delay) if env_delay else int(delay_match.group(1))
    return AuditSettings(
        image=image,
        pip_audit_version=version,
        transient=re.compile(transient),
        delay_s=delay,
        attempts=int(attempt_match.group(1)),
    )


def _shell_assign(text: str, name: str) -> str:
    match = re.search(rf'^{re.escape(name)}="([^"]*)"', text, re.M)
    if match is None:
        raise RuntimeError(f"scripts/audit-python-deps.sh has no {name}")
    return match.group(1)


def resolve_python(root: Path) -> str:
    """Same rule as scripts/audit-python-deps.sh: PYTHON, then .venv, then python3."""
    candidate = os.environ.get("PYTHON", str(root / ".venv" / "bin" / "python"))
    if _python_runs(candidate, root):
        return candidate
    return "python3"


def _python_runs(program: str, root: Path) -> bool:
    try:
        proc = subprocess.run(
            [program, "-c", "1"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    return proc.returncode == 0


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return None


def parse_json_document(stdout: str) -> dict | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    return value


def run_with_retries(argv: list[str], cwd: Path, settings: AuditSettings) -> subprocess.CompletedProcess[str] | None:
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(1, settings.attempts + 1):
        last = _run(argv, cwd)
        if last is None:
            return None
        if parse_json_document(last.stdout) is not None:
            return last
        blob = f"{last.stdout}\n{last.stderr}"
        if attempt >= settings.attempts or settings.transient.search(blob) is None:
            return last
        time.sleep(attempt * settings.delay_s)
    return last


def pip_audit_argv(python: str, *, requirement: str | None) -> list[str]:
    argv = [
        python,
        "-m",
        "pip_audit",
        "--format",
        "json",
        "--aliases",
        "on",
        "--desc",
        "off",
        "--progress-spinner",
        "off",
        "--vulnerability-service",
        "osv",
    ]
    if requirement is not None:
        argv.extend(["-r", requirement, "--require-hashes", "--disable-pip"])
    return argv


def interpret_pip_pass(stdout: str, stderr: str, manifest: str) -> tuple[bool, list[dict], list[str]]:
    """A JSON manifest means the tool ran. Anything else is a crash or a failed lookup."""
    document = parse_json_document(stdout)
    if document is None:
        # The useful line of a traceback is the exception, which is last.
        detail = [line.strip() for line in (stderr or stdout or "").splitlines() if line.strip()]
        snippet = detail[-1][:400] if detail else "no output"
        return False, [], [f"{manifest}: pip-audit did not return JSON ({snippet})"]
    advisories, skips = advisories_from_pip(document, manifest)
    if skips:
        return False, advisories, [f"{manifest}: dependency skipped: {skip}" for skip in skips]
    return True, advisories, []


def collect_python_native(root: Path, settings: AuditSettings) -> tuple[dict, bool, list[dict], list[str]]:
    python = resolve_python(root)
    if not _python_runs(python, root):
        return ({"name": "pip-audit", "version": "missing"}, False, [], ["pip-audit: python interpreter is missing"])
    version_proc = _run([python, "-m", "pip_audit", "--version"], root)
    if version_proc is None:
        return ({"name": "pip-audit", "version": "missing"}, False, [], ["pip-audit: interpreter disappeared"])
    combined = f"{version_proc.stdout}\n{version_proc.stderr}"
    if version_proc.returncode != 0 or "No module named pip_audit" in combined:
        return ({"name": "pip-audit", "version": "missing"}, False, [], ["pip-audit: not installed"])
    version_match = re.search(r"pip-audit\s+(\S+)", version_proc.stdout or "")
    version = version_match.group(1) if version_match else "missing"
    tool = {"name": "pip-audit", "version": version}
    ok = True
    advisories: list[dict] = []
    notes: list[str] = []
    passes = (
        (pip_audit_argv(python, requirement=LOCK_MANIFEST), LOCK_MANIFEST),
        (pip_audit_argv(python, requirement=None), FRESH_MANIFEST),
    )
    for argv, manifest in passes:
        proc = run_with_retries(argv, root, settings)
        if proc is None:
            ok = False
            notes.append(f"{manifest}: pip-audit binary missing")
            continue
        pass_ok, found, pass_notes = interpret_pip_pass(proc.stdout, proc.stderr, manifest)
        advisories.extend(found)
        notes.extend(pass_notes)
        if not pass_ok:
            ok = False
    return tool, ok, advisories, notes


def docker_inner_script(version: str) -> str:
    """Both passes, JSON, no ``--ignore-vuln``. Retry matches the shell script."""
    return f"""
pip install --quiet --upgrade 'pip>=26.0' || {{ echo 'pip upgrade failed' >&2; exit 1; }}
pip install --quiet 'pip-audit=={version}' || {{ echo 'pip-audit install failed' >&2; exit 1; }}
echo "CERID_TOOL $(pip-audit --version)"
audit_with_retry_json() {{
  pass_out="$1"; shift
  pass_err="$1"; shift
  audit_attempt=1
  while :; do
    audit_out=$(mktemp)
    audit_err=$(mktemp)
    audit_rc=0
    "$@" >"$audit_out" 2>"$audit_err" || audit_rc=$?
    if [ "$audit_rc" -eq 0 ] || [ "$audit_attempt" -ge "$ATTEMPTS" ] || ! grep -Eq "$TRANSIENT_RE" "$audit_out" "$audit_err"; then
      cp "$audit_out" "$pass_out"
      cp "$audit_err" "$pass_err"
      rm -f "$audit_out" "$audit_err"
      return "$audit_rc"
    fi
    rm -f "$audit_out" "$audit_err"
    audit_delay=$((audit_attempt * AUDIT_RETRY_BASE_DELAY))
    echo "pip-audit: vulnerability-service lookup failed (attempt $audit_attempt of 3); retrying in ${{audit_delay}}s" >&2
    sleep "$audit_delay"
    audit_attempt=$((audit_attempt + 1))
  done
}}
run_pass() {{
  key="$1"; shift
  out=$(mktemp)
  err=$(mktemp)
  rc=0
  audit_with_retry_json "$out" "$err" "$@" || rc=$?
  printf 'CERID_PASS %s %s\\n' "$key" "$rc"
  echo CERID_STDOUT_BEGIN
  cat "$out"
  echo
  echo CERID_STDOUT_END_7c1e
  echo CERID_STDERR_BEGIN
  cat "$err"
  echo CERID_STDERR_END_7c1e
  rm -f "$out" "$err"
}}
run_pass lock pip-audit --format json --aliases on --desc off --progress-spinner off --vulnerability-service osv -r requirements.lock --require-hashes --disable-pip
fresh_err=$(mktemp)
if pip install --quiet -r requirements.txt >"$fresh_err" 2>&1 \\
   && pip install --quiet --upgrade 'setuptools>=83.0.0' >>"$fresh_err" 2>&1; then
  run_pass fresh pip-audit --format json --aliases on --desc off --progress-spinner off --vulnerability-service osv
else
  printf 'CERID_PASS %s %s\\n' fresh 1
  echo CERID_STDOUT_BEGIN
  echo
  echo CERID_STDOUT_END_7c1e
  echo CERID_STDERR_BEGIN
  cat "$fresh_err"
  echo CERID_STDERR_END_7c1e
fi
rm -f "$fresh_err"
"""


def collect_python_docker(root: Path, settings: AuditSettings) -> tuple[dict, bool, list[dict], list[str]]:
    if shutil.which("docker") is None:
        return (
            {"name": "docker", "version": "missing"},
            False,
            [],
            ["docker is required to audit deterministically (the lock is linux-resolved). Pass --native to audit this interpreter."],
        )
    version_proc = _run(["docker", "--version"], root)
    docker_version = (version_proc.stdout.strip() if version_proc and version_proc.stdout else "") or "missing"
    inner = docker_inner_script(settings.pip_audit_version)
    proc = _run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            "TRANSIENT_RE",
            "-e",
            "AUDIT_RETRY_BASE_DELAY",
            "-e",
            f"ATTEMPTS={settings.attempts}",
            "-v",
            f"{root / 'src' / 'mcp'}:/work",
            "-w",
            "/work",
            settings.image,
            "sh",
            "-c",
            inner,
        ],
        root,
    )
    # The retry regex and the delay travel in the environment, as the shell script does.
    # _run does not forward a custom env, so bake them into the script via the shell
    # that already exported them... they are not exported. Pass them on the command.
    if proc is None:
        return ({"name": "docker", "version": docker_version or "missing"}, False, [], ["docker: failed to execute"])
    return _interpret_docker(proc, docker_version)


def _interpret_docker(
    proc: subprocess.CompletedProcess[str], docker_version: str
) -> tuple[dict, bool, list[dict], list[str]]:
    tool_match = re.search(r"CERID_TOOL pip-audit (\S+)", proc.stdout or "")
    frames = list(_FRAME_RE.finditer(proc.stdout or ""))
    if tool_match is None or not frames:
        detail = (proc.stderr or proc.stdout or "docker produced no audit output").strip().splitlines()
        snippet = detail[-1][:400] if detail else "docker produced no audit output"
        return ({"name": "docker", "version": docker_version or "missing"}, False, [], [f"docker: {snippet}"])
    tool = {"name": "pip-audit", "version": tool_match.group(1)}
    ok = True
    advisories: list[dict] = []
    notes: list[str] = []
    manifests = {"lock": LOCK_MANIFEST, "fresh": FRESH_MANIFEST}
    for frame in frames:
        key, _rc, stdout, stderr = frame.group(1), frame.group(2), frame.group(3), frame.group(4)
        manifest = manifests.get(key, key)
        pass_ok, found, pass_notes = interpret_pip_pass(stdout, stderr, manifest)
        advisories.extend(found)
        notes.extend(pass_notes)
        if not pass_ok:
            ok = False
    return tool, ok, advisories, notes


def collect_npm(root: Path) -> tuple[dict, bool, list[dict], list[str]]:
    npm = shutil.which("npm")
    if npm is None:
        return ({"name": "npm", "version": "missing"}, False, [], ["npm: not installed"])
    version_proc = _run([npm, "--version"], root)
    version = (version_proc.stdout.strip() if version_proc and version_proc.returncode == 0 else "") or "missing"
    tool = {"name": "npm", "version": version}
    proc = _run([npm, "audit", "--omit=dev", "--json"], root / "src" / "web")
    if proc is None:
        return tool, False, [], ["npm: failed to execute"]
    document = parse_json_document(proc.stdout)
    if document is None:
        detail = [line.strip() for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
        snippet = detail[-1][:400] if detail else "no output"
        return tool, False, [], [f"npm audit did not return JSON ({snippet})"]
    if "error" in document and "vulnerabilities" not in document:
        err = document.get("error")
        summary = err.get("summary") if isinstance(err, dict) else err
        return tool, False, [], [f"npm audit lookup failed: {summary}"]
    lock_path = root / "src" / "web" / "package-lock.json"
    try:
        lock = json.loads(lock_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return tool, False, [], [f"npm: could not read package-lock.json ({exc})"]
    advisories = advisories_from_npm(document, lock if isinstance(lock, dict) else {}, NPM_MANIFEST)
    if "error" in document:
        err = document.get("error")
        summary = err.get("summary") if isinstance(err, dict) else err
        return tool, False, advisories, [f"npm audit lookup failed: {summary}"]
    return tool, True, advisories, []


def fetch_osv_documents(idents: list[str], settings: AuditSettings) -> tuple[dict[str, dict], list[str]]:
    base = os.environ.get("AUDIT_DEPS_OSV_URL", "https://api.osv.dev").rstrip("/")
    if base in {"", "off"}:
        return {}, []
    documents: dict[str, dict] = {}
    notes: list[str] = []
    for ident in dict.fromkeys(idents):
        document, failed = _fetch_one_osv(base, ident, settings)
        if document is not None:
            documents[ident] = document
        elif failed:
            notes.append(f"osv severity lookup failed for {ident}; severity left unknown")
    return documents, notes


def _fetch_one_osv(base: str, ident: str, settings: AuditSettings) -> tuple[dict | None, bool]:
    url = f"{base}/v1/vulns/{urllib.parse.quote(ident)}"
    last_failed = False
    for attempt in range(1, settings.attempts + 1):
        status, document = _http_json(url)
        if status == 200 and isinstance(document, dict) and isinstance(document.get("id"), str):
            return document, False
        transient = status == 0 or status == 429 or status >= 500
        last_failed = status != 404
        if not transient or attempt >= settings.attempts:
            return None, last_failed
        time.sleep(attempt * settings.delay_s)
    return None, last_failed


def _http_json(url: str) -> tuple[int, dict | None]:
    request = urllib.request.Request(url, headers={"User-Agent": "cerid-audit-deps-json"})
    try:
        with urllib.request.urlopen(request, timeout=OSV_TIMEOUT_S) as response:
            body = response.read().decode("utf-8", "replace")
            parsed = json.loads(body)
            return response.status, parsed if isinstance(parsed, dict) else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        return exc.code, parsed if isinstance(parsed, dict) else None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return 0, None


def repo_name(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return root.name
    if proc.returncode != 0:
        return root.name
    name = proc.stdout.strip().rstrip("/").rsplit("/", 1)[-1]
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    return name or root.name


def format_ran_at(when: datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_report(
    *,
    root: Path | None = None,
    native: bool = False,
    ran_at: datetime | None = None,
) -> tuple[dict, list[str]]:
    root = root or ROOT
    ran_at = ran_at or datetime.now(timezone.utc)
    notes: list[str] = []
    try:
        settings = load_audit_settings(PYTHON_AUDIT.read_text())
    except (OSError, RuntimeError) as exc:
        settings = None
        notes.append(str(exc))
    python_ok = False
    python_advisories: list[dict] = []
    if settings is None:
        tool = {"name": "pip-audit", "version": "missing"}
    elif native:
        tool, python_ok, python_advisories, python_notes = collect_python_native(root, settings)
        notes.extend(python_notes)
    else:
        tool, python_ok, python_advisories, python_notes = _collect_docker_with_env(root, settings)
        notes.extend(python_notes)
    npm_tool, npm_ok, npm_advisories, npm_notes = collect_npm(root)
    notes.extend(npm_notes)
    advisories = python_advisories + npm_advisories
    if settings is not None and python_advisories:
        idents = [a["id"] for a in python_advisories] + [alias for a in python_advisories for alias in a["aliases"]]
        documents, osv_notes = fetch_osv_documents(idents, settings)
        notes.extend(osv_notes)
        apply_osv_severity(advisories, documents)
    table = load_acceptances(root)
    attach_acceptances(advisories, table, ran_at)
    report = {
        "repo": repo_name(root),
        "ran_at": format_ran_at(ran_at),
        "tool": [tool, npm_tool],
        "ok": bool(python_ok and npm_ok and settings is not None),
        "advisories": dedupe(advisories),
    }
    return report, notes


def _collect_docker_with_env(root: Path, settings: AuditSettings) -> tuple[dict, bool, list[dict], list[str]]:
    """Run docker with the retry environment the inner script reads.

    A PATH without ``docker`` returns the missing-tool result immediately.
    The host environment is not mutated.
    """
    if shutil.which("docker") is None:
        return collect_python_docker(root, settings)
    version_proc = _run(["docker", "--version"], root)
    docker_version = (version_proc.stdout.strip() if version_proc and version_proc.stdout else "") or "missing"
    env = os.environ.copy()
    env["TRANSIENT_RE"] = settings.transient.pattern
    env["AUDIT_RETRY_BASE_DELAY"] = str(settings.delay_s)
    env["ATTEMPTS"] = str(settings.attempts)
    inner = docker_inner_script(settings.pip_audit_version)
    try:
        proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-e",
                "TRANSIENT_RE",
                "-e",
                "AUDIT_RETRY_BASE_DELAY",
                "-e",
                "ATTEMPTS",
                "-v",
                f"{root / 'src' / 'mcp'}:/work",
                "-w",
                "/work",
                settings.image,
                "sh",
                "-c",
                inner,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except FileNotFoundError:
        return ({"name": "docker", "version": "missing"}, False, [], ["docker: failed to execute"])
    return _interpret_docker(proc, docker_version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print one JSON object covering Python and npm dependency advisories.")
    parser.add_argument(
        "--native",
        action="store_true",
        help="audit the lock and the current interpreter instead of python:3.12-slim via Docker",
    )
    args = parser.parse_args(argv)
    report, notes = build_report(native=args.native)
    for note in notes:
        print(f"audit-deps-json: {note}", file=sys.stderr)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
