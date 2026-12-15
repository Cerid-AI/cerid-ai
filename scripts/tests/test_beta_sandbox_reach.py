# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""The beta scripts honour a sandbox override without reaching the live stack.

No docker daemon and no network. docker, curl, npx, npm and python3 are
replaced with argv loggers. run.sh, smoke.sh, performance.sh and security.sh
are then run with a full sandbox override. The argument log must not contain
the live ports or a live container name, and a half-override must be refused
before any of those commands run.

Collected with the rest of scripts/tests by `pytest scripts/tests/`, which
scripts/ci/test.sh runs from the `test` job in .github/workflows/ci.yml.

# sync-manifest: allow-internal-ref — scripts/start-sandbox.sh appears only as
# the BETA_START_HINT string tests/beta/lib/target.sh prints; nothing here runs
# it, so the test works unchanged in the mirror.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BETA = REPO / "tests" / "beta"
RUN_SH = BETA / "run.sh"

# Live reaches the guard and the argv log both have to stay clear of.
# Substring on purpose: ai-companion-mcp-sandbox still contains the live name.
FORBIDDEN = (
    "8888",
    "3000",
    "ai-companion-mcp",
    "ai-companion-neo4j",
    "ai-companion-chroma",
    "ai-companion-redis",
    "cerid-web",
    "llm-network",
    "cerid-gateway",
    ":443",
)

SANDBOX = {
    "BETA_TARGET": "isolated",
    "BETA_CONTAINER_PREFIX": "box",
    "BETA_WEB_PREFIX": "box-gui",
    "BETA_DOCKER_NETWORK": "box-bridge",
    "BETA_MCP_URL": "http://127.0.0.1:19091",
    "BETA_GUI_BASE": "http://127.0.0.1:19092",
    "BETA_MCP_BASE": "http://box-mcp:9091",
    "CERID_PORT_NEO4J": "17474",
    "CERID_PORT_CHROMA": "18011",
    "CERID_PORT_REDIS": "16389",
}

# Logs every argv, then behaves just well enough for the four scripts to walk
# every check. python3 is delegated to this interpreter so the time fallback
# and the junit parser still run; it does not speak HTTP. The python HTTP
# call in run.sh is an argument of `docker run`, which this logger records.
SHIM = r"""#!/bin/bash
set -u
name=$(basename "$0")
lock="${BETA_ARGV_LOCK:?}"
while ! mkdir "$lock" 2>/dev/null; do
  sleep 0.01
done
{
  printf 'CMD'
  printf ' %q' "$name" "$@"
  printf '\n'
  for v in BETA_TARGET BETA_MCP_URL BETA_GUI_URL BETA_GUI_BASE BETA_MCP_BASE \
      BETA_MCP_CONTAINER BETA_NEO4J_CONTAINER BETA_CHROMA_CONTAINER \
      BETA_REDIS_CONTAINER BETA_WEB_CONTAINER BETA_DOCKER_NETWORK CERID_WEB_URL; do
    eval "printf 'ENV %s=%s\\n' \"\$v\" \"\${$v-}\""
  done
} >> "${BETA_ARGV_LOG:?}"
rmdir "$lock" 2>/dev/null || true

case "$name" in
  python3)
    exec "${BETA_REAL_PYTHON3:?}" "$@"
    ;;
  npx|npm)
    exit 0
    ;;
  curl)
    writeout=""
    prev=""
    swallow_body=0
    headers=0
    for a in "$@"; do
      if [ "$prev" = "-w" ]; then writeout=$a; fi
      case "$a" in
        -o) swallow_body=1 ;;
        -D|-D-) headers=1 ;;
        -I|-sI) headers=1 ;;
      esac
      prev=$a
    done
    body='{"status":"healthy","total":1}'
    case "$*" in
      */health*) body='{"status":"healthy"}' ;;
      */collections*) body='{"total":1}' ;;
    esac
    case "$writeout" in
      *time_total*) printf '0.01\n' ;;
      *http_code*)
        if [ "$swallow_body" -eq 1 ]; then
          printf '200'
        else
          printf '%s\n200\n' "$body"
        fi
        ;;
      *)
        if [ "$headers" -eq 1 ]; then
          printf 'HTTP/1.1 200 OK\r\nX-Content-Type-Options: nosniff\r\nAccess-Control-Allow-Origin: http://box.invalid\r\n\r\n'
        else
          printf '%s\n' "$body"
        fi
        ;;
    esac
    exit 0
    ;;
  docker)
    case "${1:-}" in
      --version|version)
        printf 'Docker version sandbox-shim\n'
        ;;
      inspect)
        flat="$*"
        if [[ "$flat" == *Running* ]]; then
          printf 'false\n'
        elif [[ "$flat" == *NetworkSettings* ]]; then
          printf '%s\n' "${BETA_DOCKER_NETWORK:-}"
        fi
        ;;
      compose)
        printf '%s running\n' \
          "${BETA_MCP_CONTAINER:-}" "${BETA_NEO4J_CONTAINER:-}" \
          "${BETA_CHROMA_CONTAINER:-}" "${BETA_REDIS_CONTAINER:-}"
        ;;
      exec)
        authed=0
        for a in "$@"; do
          if [ "$a" = "-a" ]; then authed=1; fi
        done
        if [ "$authed" -eq 1 ]; then
          printf 'PONG\n'
        else
          printf 'NOAUTH Authentication required.\n'
        fi
        ;;
    esac
    exit 0
    ;;
esac
exit 0
"""


def _letters(n: int = 16) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _snapshot(root: Path) -> dict[Path, bytes]:
    if not root.exists():
        return {}
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _restore(root: Path, before: dict[Path, bytes]) -> None:
    if root.exists():
        for path in sorted(root.rglob("*"), reverse=True):
            if path.is_file() and path not in before:
                path.unlink()
    for path, data in before.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _install_shims(directory: Path) -> None:
    script = directory / "beta-argv-shim"
    script.write_text(SHIM)
    script.chmod(0o755)
    for name in ("docker", "curl", "npx", "npm", "python3"):
        link = directory / name
        link.symlink_to(script)


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )


_HELP_INPUTS = (
    "BETA_TARGET",
    "BETA_CONTAINER_PREFIX",
    "BETA_WEB_PREFIX",
    "BETA_WEB_CONTAINER",
    "BETA_DOCKER_NETWORK",
    "BETA_MCP_URL",
    "BETA_GUI_BASE",
    "BETA_MCP_BASE",
    "CERID_PORT_MCP",
    "CERID_PORT_GUI",
    "CERID_PORT_NEO4J",
    "CERID_PORT_CHROMA",
    "CERID_PORT_REDIS",
)

_HELP_LIVE = {
    "BETA_TARGET": "live",
    "BETA_CONTAINER_PREFIX": "ai-companion",
    "BETA_CONTAINER_SUFFIX": "<empty>",
    "BETA_WEB_PREFIX": "cerid-web",
    "BETA_WEB_CONTAINER": "cerid-web",
    "BETA_MCP_CONTAINER": "ai-companion-mcp",
    "BETA_NEO4J_CONTAINER": "ai-companion-neo4j",
    "BETA_CHROMA_CONTAINER": "ai-companion-chroma",
    "BETA_REDIS_CONTAINER": "ai-companion-redis",
    "BETA_DOCKER_NETWORK": "llm-network",
    "BETA_MCP_PORT": "8888",
    "BETA_GUI_PORT": "3000",
    "BETA_NEO4J_PORT": "7474",
    "BETA_CHROMA_PORT": "8001",
    "BETA_REDIS_PORT": "6379",
    "BETA_MCP_URL": "http://localhost:8888",
    "BETA_GUI_BASE": "http://localhost:3000",
    "BETA_GUI_URL": "http://localhost:3000",
    "BETA_CHROMA_URL": "http://localhost:8001",
    "BETA_NEO4J_URL": "http://localhost:7474",
    "BETA_MCP_BASE": "http://ai-companion-mcp:8888",
    "BETA_START_HINT": "scripts/start-cerid.sh",
    "BETA_ON_LIVE_STACK": "1",
    "COMPOSE_PROJECT_NAME": "(unset)",
}

_HELP_ISOLATED = {
    "BETA_TARGET": "isolated",
    "BETA_CONTAINER_PREFIX": "ai-companion",
    "BETA_CONTAINER_SUFFIX": "-sandbox",
    "BETA_WEB_PREFIX": "cerid-web",
    "BETA_WEB_CONTAINER": "cerid-web-sandbox",
    "BETA_MCP_CONTAINER": "ai-companion-mcp-sandbox",
    "BETA_NEO4J_CONTAINER": "ai-companion-neo4j-sandbox",
    "BETA_CHROMA_CONTAINER": "ai-companion-chroma-sandbox",
    "BETA_REDIS_CONTAINER": "ai-companion-redis-sandbox",
    "BETA_DOCKER_NETWORK": "cerid-sandbox-llm-network",
    "BETA_MCP_PORT": "8898",
    "BETA_GUI_PORT": "3010",
    "BETA_NEO4J_PORT": "7484",
    "BETA_CHROMA_PORT": "8011",
    "BETA_REDIS_PORT": "6389",
    "BETA_MCP_URL": "http://localhost:8898",
    "BETA_GUI_BASE": "http://localhost:3010",
    "BETA_GUI_URL": "http://localhost:3010",
    "BETA_CHROMA_URL": "http://localhost:8011",
    "BETA_NEO4J_URL": "http://localhost:7484",
    "BETA_MCP_BASE": "http://ai-companion-mcp:8888",
    "BETA_START_HINT": "scripts/start-sandbox.sh",
    "BETA_ON_LIVE_STACK": "0",
    "COMPOSE_PROJECT_NAME": "cerid-sandbox",
}


def _help_block(lines: list[str], header: str, end: str) -> dict[str, str]:
    """The `  NAME  value` rows under `header`, up to the line `end` (a blank line when empty)."""
    rows: dict[str, str] = {}
    for line in lines[lines.index(header) + 1 :]:
        if line == end:
            break
        match = re.fullmatch(r"  (\S+)\s+(.+)", line)
        if match:
            assert match.group(1) not in rows, f"{match.group(1)} printed twice under {header}"
            rows[match.group(1)] = match.group(2)
    return rows


def test_help_documents_every_override_and_the_fail_closed_rule():
    proc = _run(
        ["bash", str(RUN_SH), "--help"],
        {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")},
    )
    assert proc.returncode == 0, proc.stderr
    text = proc.stdout
    lines = text.splitlines()
    # Every input is documented at the start of a line in the Inputs list.
    inputs = lines[lines.index("Inputs:") + 1 : lines.index("Defaults, from a clean resolve:")]
    documented = {m.group(1) for line in inputs if (m := re.match(r"  ([A-Z][A-Z0-9_]+)\b", line))}
    for name in _HELP_INPUTS:
        assert name in documented, f"{name} is not documented in the Inputs list"
    assert "BETA_GUI_URL is an alias of it" in text
    # The defaults are the exact lines printed under each target's heading, so
    # a sandbox value cannot satisfy a live one.
    live = _help_block(lines, "live:", "isolated:")
    isolated = _help_block(lines, "isolated:", "")
    assert live == _HELP_LIVE
    assert isolated == _HELP_ISOLATED
    # The rule is printed capitalised, as its own paragraph.
    assert any(line.startswith("Fail-closed: if any override is set") for line in lines)
    assert "BETA_ON_LIVE_STACK is 1 only for the pure live defaults." in text


def test_sandbox_overrides_never_name_the_live_stack(tmp_path: Path):
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    _install_shims(shim_dir)
    log_path = tmp_path / "argv.log"
    reports = BETA / "reports"
    neterr = Path("/tmp/cerid-beta-neterr")
    saved_reports = _snapshot(reports)
    saved_neterr = neterr.read_bytes() if neterr.exists() else None
    env = {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C",
        "TMPDIR": str(tmp_path),
        "BETA_ARGV_LOG": str(log_path),
        "BETA_ARGV_LOCK": str(tmp_path / "argv.lock"),
        "BETA_REAL_PYTHON3": sys.executable,
        "CERID_API_KEY": _letters(),
        "REDIS_PASSWORD": _letters(),
        **SANDBOX,
    }
    invocations = (
        ["bash", str(RUN_SH), "--skip-browser", "--skip-performance"],
        ["bash", str(BETA / "smoke.sh")],
        ["bash", str(BETA / "performance.sh")],
        ["bash", str(BETA / "security.sh")],
    )
    try:
        for argv in invocations:
            proc = _run(argv, env)
            assert proc.returncode == 0, f"{argv[1]} exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
        log = log_path.read_text()
    finally:
        _restore(reports, saved_reports)
        if saved_neterr is None:
            neterr.unlink(missing_ok=True)
        else:
            neterr.write_bytes(saved_neterr)

    assert "CMD docker" in log
    assert "CMD curl" in log
    assert "http://box-mcp:9091" in log
    assert "http://127.0.0.1:19091" in log
    assert "box-redis-sandbox" in log
    assert "box-bridge" in log
    for needle in FORBIDDEN:
        assert needle not in log, f"{needle} reached a command:\n{log}"


def test_a_half_override_is_refused_before_any_command(tmp_path: Path):
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    _install_shims(shim_dir)
    log_path = tmp_path / "argv.log"
    env = {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "BETA_ARGV_LOG": str(log_path),
        "BETA_ARGV_LOCK": str(tmp_path / "argv.lock"),
        "BETA_REAL_PYTHON3": sys.executable,
        # Network moved, everything else still the live stack.
        "BETA_DOCKER_NETWORK": "box-bridge",
    }
    proc = _run(["bash", str(BETA / "smoke.sh")], env)
    assert proc.returncode != 0
    assert "fail-closed:" in proc.stderr
    assert "BETA_MCP_URL=http://localhost:8888" in proc.stderr
    assert "BETA_DOCKER_NETWORK=box-bridge" not in proc.stderr
    assert not log_path.exists()
