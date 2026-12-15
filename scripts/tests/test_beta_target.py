# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""The beta harness reaches the stack BETA_TARGET names, from one place.

tests/beta/lib/target.sh resolves the API URL, GUI URL, docker network and
container names for `live` (the personal stack) and `isolated` (the sandbox
overlay). tests/beta/lib/target.py is its Python twin for the conftests.
Both read the same overrides (host URLs, container prefix, web container,
docker network, CERID_PORT_*, BETA_MCP_BASE). A value that still names the
live stack while any override is set is refused, in the same words, by both.
Nothing else under tests/beta keeps a port or a container name.

# sync-manifest: allow-internal-ref — the sandbox overlay and start script are
# internal-only; the comparison against them skips where they are not shipped,
# and the rest of this file guards the public-bound tests/beta.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BETA = REPO / "tests" / "beta"
TARGET_SH = BETA / "lib" / "target.sh"

VARS = (
    "BETA_TARGET",
    "BETA_CONTAINER_SUFFIX",
    "BETA_CONTAINER_PREFIX",
    "BETA_WEB_PREFIX",
    "BETA_ON_LIVE_STACK",
    "BETA_MCP_CONTAINER",
    "BETA_NEO4J_CONTAINER",
    "BETA_CHROMA_CONTAINER",
    "BETA_REDIS_CONTAINER",
    "BETA_WEB_CONTAINER",
    "BETA_DOCKER_NETWORK",
    "BETA_MCP_PORT",
    "BETA_GUI_PORT",
    "BETA_NEO4J_PORT",
    "BETA_CHROMA_PORT",
    "BETA_REDIS_PORT",
    "BETA_MCP_URL",
    "BETA_GUI_BASE",
    "BETA_GUI_URL",
    "BETA_CHROMA_URL",
    "BETA_NEO4J_URL",
    "BETA_MCP_BASE",
    "COMPOSE_PROJECT_NAME",
)


def _shell(env: dict[str, str]) -> dict[str, str]:
    """Source target.sh in a clean environment and read back every export."""
    printer = "; ".join(f'printf "%s=%s\\n" {v} "${{{v}:-}}"' for v in VARS)
    proc = subprocess.run(
        ["bash", "-c", f'source "$0" && {printer}', str(TARGET_SH)],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return dict(line.split("=", 1) for line in proc.stdout.splitlines())


def _python(env: dict[str, str]) -> dict[str, str]:
    sys.path.insert(0, str(BETA))
    try:
        from lib.target import resolve_target
    finally:
        sys.path.pop(0)
    target = resolve_target(env)
    return {
        "BETA_TARGET": target.name,
        "BETA_CONTAINER_SUFFIX": target.container_suffix,
        "BETA_MCP_CONTAINER": target.mcp_container,
        "BETA_NEO4J_CONTAINER": target.neo4j_container,
        "BETA_CHROMA_CONTAINER": target.chroma_container,
        "BETA_REDIS_CONTAINER": target.redis_container,
        "BETA_WEB_CONTAINER": target.web_container,
        "BETA_DOCKER_NETWORK": target.docker_network,
        "BETA_MCP_PORT": str(target.mcp_port),
        "BETA_GUI_PORT": str(target.gui_port),
        "BETA_NEO4J_PORT": str(target.neo4j_port),
        "BETA_CHROMA_PORT": str(target.chroma_port),
        "BETA_REDIS_PORT": str(target.redis_port),
        "BETA_MCP_URL": target.mcp_url,
        "BETA_GUI_URL": target.gui_url,
        "BETA_GUI_BASE": target.gui_base,
        "BETA_CHROMA_URL": target.chroma_url,
        "BETA_NEO4J_URL": target.neo4j_url,
        "BETA_MCP_BASE": target.mcp_base,
        "BETA_CONTAINER_PREFIX": target.container_prefix,
        "BETA_WEB_PREFIX": target.web_prefix,
        "BETA_ON_LIVE_STACK": "1" if target.on_live_stack else "0",
        "COMPOSE_PROJECT_NAME": target.compose_project or "",
    }


def _default(script: Path, var: str) -> str:
    """The `${VAR:-default}` a start script or compose file reads for VAR."""
    match = re.search(r"\$\{" + var + r":-(\d+)\}", script.read_text())
    assert match, f"{script.name} does not read {var}"
    return match.group(1)


def test_live_is_the_default_and_names_the_personal_stack():
    got = _shell({})
    compose = REPO / "docker-compose.yml"
    assert got["BETA_TARGET"] == "live"
    assert got["BETA_CONTAINER_SUFFIX"] == ""
    assert got["BETA_MCP_CONTAINER"] == "ai-companion-mcp"
    assert got["BETA_REDIS_CONTAINER"] == "ai-companion-redis"
    assert got["BETA_WEB_CONTAINER"] == "cerid-web"
    assert got["BETA_DOCKER_NETWORK"] == "llm-network"
    assert got["BETA_MCP_PORT"] == _default(compose, "CERID_PORT_MCP")
    assert got["BETA_GUI_PORT"] == _default(compose, "CERID_PORT_GUI")
    assert got["BETA_CHROMA_PORT"] == _default(compose, "CERID_PORT_CHROMA")
    assert got["BETA_MCP_URL"] == f"http://localhost:{got['BETA_MCP_PORT']}"
    assert got["BETA_GUI_URL"] == f"http://localhost:{got['BETA_GUI_PORT']}"
    assert got["BETA_GUI_BASE"] == got["BETA_GUI_URL"]
    assert got["BETA_CONTAINER_PREFIX"] == "ai-companion"
    assert got["BETA_WEB_PREFIX"] == "cerid-web"
    assert got["BETA_ON_LIVE_STACK"] == "1"
    # The live project stays whatever assert.sh derives from the checkout.
    assert got["COMPOSE_PROJECT_NAME"] == ""


def test_isolated_names_the_sandbox_overlay():
    start = REPO / "scripts" / "start-sandbox.sh"
    overlay_path = REPO / "docker-compose.sandbox.yml"
    if not (start.is_file() and overlay_path.is_file()):
        pytest.skip("sandbox overlay and start script are internal-only; nothing to compare against here")
    got = _shell({"BETA_TARGET": "isolated"})
    assert got["BETA_ON_LIVE_STACK"] == "0"
    assert got["BETA_CONTAINER_PREFIX"] == "ai-companion"
    assert got["BETA_GUI_BASE"] == got["BETA_GUI_URL"]
    overlay = overlay_path.read_text()
    assert got["BETA_CONTAINER_SUFFIX"] == "-sandbox"
    assert f"container_name: {got['BETA_MCP_CONTAINER']}" in overlay
    assert f"container_name: {got['BETA_REDIS_CONTAINER']}" in overlay
    assert f"container_name: {got['BETA_WEB_CONTAINER']}" in overlay
    assert f"name: {got['BETA_DOCKER_NETWORK']}" in overlay
    assert got["BETA_MCP_PORT"] == _default(start, "CERID_PORT_MCP")
    assert got["BETA_GUI_PORT"] == _default(start, "CERID_PORT_GUI")
    assert got["BETA_NEO4J_PORT"] == _default(start, "CERID_PORT_NEO4J")
    assert got["BETA_CHROMA_PORT"] == _default(start, "CERID_PORT_CHROMA")
    assert got["BETA_REDIS_PORT"] == _default(start, "CERID_PORT_REDIS")
    assert got["BETA_MCP_URL"] == f"http://localhost:{got['BETA_MCP_PORT']}"
    assert got["COMPOSE_PROJECT_NAME"] == "cerid-sandbox"


@pytest.mark.parametrize("target", ["live", "isolated"])
def test_port_overrides_are_the_ones_the_stack_scripts_read(target: str):
    env = {"BETA_TARGET": target, "CERID_PORT_MCP": "18888", "CERID_PORT_GUI": "13000"}
    if target == "live":
        # A port override arms the guard, so the live container names and the
        # live network have to move as well or the resolver refuses.
        env.update(
            {
                "BETA_CONTAINER_PREFIX": "box",
                "BETA_WEB_PREFIX": "box-gui",
                "BETA_DOCKER_NETWORK": "box-bridge",
            }
        )
    got = _shell(env)
    assert got["BETA_MCP_PORT"] == "18888"
    assert got["BETA_GUI_PORT"] == "13000"
    assert got["BETA_MCP_URL"] == "http://localhost:18888"
    assert got["BETA_GUI_URL"] == "http://localhost:13000"


@pytest.mark.parametrize("target", ["live", "isolated"])
def test_in_network_url_is_the_alias_every_stack_carries(target: str):
    # Every overlay aliases its MCP container as ai-companion-mcp on its own
    # bridge, and the container port never moves; only the host port does.
    got = _shell({"BETA_TARGET": target})
    assert got["BETA_MCP_BASE"] == "http://ai-companion-mcp:8888"


def test_an_unknown_target_is_refused():
    proc = subprocess.run(
        ["bash", "-c", 'source "$0"', str(TARGET_SH)],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "BETA_TARGET": "staging"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "staging" in proc.stderr
    with pytest.raises(ValueError, match="staging"):
        _python({"BETA_TARGET": "staging"})


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"BETA_TARGET": "isolated"},
        {
            "BETA_TARGET": "live",
            "CERID_PORT_MCP": "18888",
            "CERID_PORT_GUI": "13010",
            "CERID_PORT_REDIS": "16379",
            "BETA_CONTAINER_PREFIX": "box",
            "BETA_WEB_PREFIX": "box-gui",
            "BETA_DOCKER_NETWORK": "box-bridge",
        },
        {"BETA_TARGET": "isolated", "CERID_PORT_GUI": "13000"},
        {"BETA_TARGET": "isolated", "BETA_MCP_BASE": "http://127.0.0.1:19091"},
        {
            "BETA_TARGET": "isolated",
            "BETA_CONTAINER_PREFIX": "box",
            "BETA_WEB_PREFIX": "box-gui",
            "BETA_WEB_CONTAINER": "box-frontend",
            "BETA_DOCKER_NETWORK": "box-bridge",
            "BETA_MCP_URL": "http://127.0.0.1:19091",
            "BETA_GUI_URL": "http://127.0.0.1:19092",
            "BETA_MCP_BASE": "http://box-mcp:9091",
        },
        {
            "BETA_TARGET": "isolated",
            "BETA_GUI_BASE": "http://127.0.0.1:19092",
            "BETA_GUI_URL": "http://127.0.0.1:19999",
        },
    ],
    ids=[
        "live",
        "isolated",
        "live-overrides",
        "isolated-override",
        "base-override",
        "sandbox-overrides",
        "gui-base-wins",
    ],
)
def test_python_twin_resolves_what_the_shell_does(env: dict[str, str]):
    assert _python(env) == _shell(env)


def test_gui_base_wins_and_the_url_alias_follows_it():
    env = {
        "BETA_TARGET": "isolated",
        "BETA_GUI_BASE": "http://127.0.0.1:19092",
        "BETA_GUI_URL": "http://127.0.0.1:19999",
    }
    got = _shell(env)
    assert got["BETA_GUI_BASE"] == "http://127.0.0.1:19092"
    assert got["BETA_GUI_URL"] == "http://127.0.0.1:19092"
    assert _python(env) == got


def test_in_network_alias_is_allowed_on_a_sandbox_network():
    # The alias is every overlay's MCP name on its own bridge. Moving the
    # network off the live one does not make that name a live reach.
    got = _shell({"BETA_TARGET": "isolated", "BETA_DOCKER_NETWORK": "box-bridge"})
    assert got["BETA_DOCKER_NETWORK"] == "box-bridge"
    assert got["BETA_MCP_BASE"] == "http://ai-companion-mcp:8888"
    assert got["BETA_ON_LIVE_STACK"] == "0"
    assert _python({"BETA_TARGET": "isolated", "BETA_DOCKER_NETWORK": "box-bridge"}) == got


def test_sourcing_twice_does_not_arm_the_guard_on_the_pure_live_stack():
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" && source "$0" && printf "%s" "$BETA_ON_LIVE_STACK"', str(TARGET_SH)],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "1"


def _refusal(env: dict[str, str]) -> str:
    """Shell and Python refuse with the same sentence, naming variable=value."""
    proc = subprocess.run(
        ["bash", "-c", 'source "$0"', str(TARGET_SH)],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, proc.stdout
    shell_msg = proc.stderr.strip().removeprefix("target.sh: ")
    assert shell_msg.startswith("fail-closed:")
    sys.path.insert(0, str(BETA))
    try:
        from lib.target import resolve_target
    finally:
        sys.path.pop(0)
    with pytest.raises(ValueError) as caught:
        resolve_target(env)
    assert str(caught.value) == shell_msg
    return shell_msg


def test_a_half_override_is_refused_and_names_what_still_reaches_live():
    message = _refusal({"BETA_DOCKER_NETWORK": "box-bridge"})
    assert "BETA_MCP_URL=http://localhost:8888" in message
    assert "BETA_GUI_URL=http://localhost:3000" in message
    assert "BETA_GUI_BASE=http://localhost:3000" in message
    assert "BETA_MCP_CONTAINER=ai-companion-mcp" in message
    assert "BETA_NEO4J_CONTAINER=ai-companion-neo4j" in message
    assert "BETA_CHROMA_CONTAINER=ai-companion-chroma" in message
    assert "BETA_REDIS_CONTAINER=ai-companion-redis" in message  # pragma: allowlist secret
    assert "BETA_WEB_CONTAINER=cerid-web" in message
    # The network was moved, and the in-network alias is allowed there.
    assert "BETA_DOCKER_NETWORK=" not in message
    assert "BETA_MCP_BASE=" not in message


def test_the_in_network_alias_is_refused_on_the_live_network():
    message = _refusal({"BETA_TARGET": "isolated", "BETA_DOCKER_NETWORK": "llm-network"})
    assert "BETA_DOCKER_NETWORK=llm-network" in message
    assert "BETA_MCP_BASE=http://ai-companion-mcp:8888" in message
    assert "BETA_MCP_URL=" not in message
    assert "BETA_MCP_CONTAINER=" not in message


def test_an_isolated_port_pushed_back_to_the_live_origin_is_refused():
    message = _refusal({"BETA_TARGET": "isolated", "CERID_PORT_MCP": "8888"})
    assert "BETA_MCP_URL=http://localhost:8888" in message
    assert "BETA_GUI_URL=" not in message
    assert "BETA_DOCKER_NETWORK=" not in message


# Only the resolver may know a port or a container name; the README documents
# them for humans. Everything else must read the target, or a second stack is
# one forgotten literal away from testing the wrong one.
_ALLOWED = {
    Path("lib/target.sh"),
    Path("lib/target.py"),
    Path("README.md"),
    Path("e2e/package-lock.json"),
}
_SKIP_DIRS = {"node_modules", "reports", "__pycache__", "test-results", ".pytest_cache"}
_LITERAL = re.compile(r"(?<!\d)(8888|3000)(?!\d)|ai-companion-(?:mcp|neo4j|chroma|redis)")


def test_no_file_under_tests_beta_keeps_a_literal_port_or_container_name():
    offenders: list[str] = []
    for path in sorted(BETA.rglob("*")):
        if not path.is_file() or _SKIP_DIRS & set(path.relative_to(BETA).parts):
            continue
        rel = path.relative_to(BETA)
        if rel in _ALLOWED:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if _LITERAL.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, "literal port/container name outside lib/target.sh:\n" + "\n".join(offenders)
