# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Python twin of tests/beta/lib/target.sh for the conftests.

Same inputs, same defaults, same fail-closed guard. scripts/tests/test_beta_target.py
holds the two files to each other, including the text of a refusal.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

_PORT_DEFAULTS: dict[str, dict[str, int]] = {
    "live": {"MCP": 8888, "GUI": 3000, "NEO4J": 7474, "CHROMA": 8001, "REDIS": 6379},
    "isolated": {"MCP": 8898, "GUI": 3010, "NEO4J": 7484, "CHROMA": 8011, "REDIS": 6389},
}
_SUFFIX = {"live": "", "isolated": "-sandbox"}
_NETWORK = {"live": "llm-network", "isolated": "cerid-sandbox-llm-network"}
_DEFAULT_PREFIX = "ai-companion"
_DEFAULT_WEB_PREFIX = "cerid-web"
_DEFAULT_MCP_BASE = "http://ai-companion-mcp:8888"
_PORT_ENV = {
    "MCP": "CERID_PORT_MCP",
    "GUI": "CERID_PORT_GUI",
    "NEO4J": "CERID_PORT_NEO4J",
    "CHROMA": "CERID_PORT_CHROMA",
    "REDIS": "CERID_PORT_REDIS",
}
# Host origins that are the personal stack. 127.0.0.1 is the same host as
# localhost. Matched case-insensitively, with or without a path. The shell
# twin's case arms are this list.
_LIVE_ORIGINS = (
    "http://localhost:8888",
    "http://127.0.0.1:8888",
    "https://localhost:8888",
    "https://127.0.0.1:8888",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "https://localhost:3000",
    "https://127.0.0.1:3000",
)
_LIVE_CONTAINERS = (
    ("BETA_MCP_CONTAINER", "ai-companion-mcp"),
    ("BETA_NEO4J_CONTAINER", "ai-companion-neo4j"),
    ("BETA_CHROMA_CONTAINER", "ai-companion-chroma"),
    ("BETA_REDIS_CONTAINER", "ai-companion-redis"),
    ("BETA_WEB_CONTAINER", "cerid-web"),
)
_FAIL = "fail-closed: override is set but the harness would still reach the live stack: "


def _nonempty(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    if value is None or value == "":
        return None
    return value


def _is_live_host_url(url: str) -> bool:
    lowered = url.lower()
    return any(lowered == origin or lowered.startswith(origin + "/") for origin in _LIVE_ORIGINS)


def _is_live_alias(url: str) -> bool:
    """The in-network MCP alias. A live reach only when the network is llm-network."""
    lowered = url.lower()
    prefix = "http://ai-companion-mcp"
    return lowered == prefix or lowered.startswith(prefix + ":") or lowered.startswith(prefix + "/")


@dataclass(frozen=True)
class BetaTarget:
    name: str
    container_suffix: str
    container_prefix: str
    web_prefix: str
    docker_network: str
    compose_project: str | None
    mcp_port: int
    gui_port: int
    neo4j_port: int
    chroma_port: int
    redis_port: int
    mcp_base: str
    mcp_url: str
    gui_base: str
    web_container: str
    on_live_stack: bool

    @property
    def gui_url(self) -> str:
        """Alias of gui_base. Scripts that still read BETA_GUI_URL keep working."""
        return self.gui_base

    @property
    def mcp_container(self) -> str:
        return f"{self.container_prefix}-mcp{self.container_suffix}"

    @property
    def neo4j_container(self) -> str:
        return f"{self.container_prefix}-neo4j{self.container_suffix}"

    @property
    def chroma_container(self) -> str:
        return f"{self.container_prefix}-chroma{self.container_suffix}"

    @property
    def redis_container(self) -> str:
        return f"{self.container_prefix}-redis{self.container_suffix}"

    @property
    def chroma_url(self) -> str:
        return f"http://localhost:{self.chroma_port}"

    @property
    def neo4j_url(self) -> str:
        return f"http://localhost:{self.neo4j_port}"


def resolve_target(env: Mapping[str, str] | None = None) -> BetaTarget:
    env = os.environ if env is None else env
    name = env.get("BETA_TARGET") or "live"
    if name not in _PORT_DEFAULTS:
        raise ValueError(f"unknown BETA_TARGET '{name}' (expected live or isolated)")

    def port(service: str) -> int:
        raw = _nonempty(env, _PORT_ENV[service])
        if raw is None:
            return _PORT_DEFAULTS[name][service]
        return int(raw)

    mcp_port = port("MCP")
    gui_port = port("GUI")
    neo4j_port = port("NEO4J")
    chroma_port = port("CHROMA")
    redis_port = port("REDIS")
    suffix = _SUFFIX[name]
    prefix = _nonempty(env, "BETA_CONTAINER_PREFIX") or _DEFAULT_PREFIX
    web_prefix = _nonempty(env, "BETA_WEB_PREFIX") or _DEFAULT_WEB_PREFIX
    network = _nonempty(env, "BETA_DOCKER_NETWORK") or _NETWORK[name]
    default_web = f"{web_prefix}{suffix}"
    web_in = _nonempty(env, "BETA_WEB_CONTAINER")
    web_container = web_in if web_in is not None else default_web

    default_mcp_url = f"http://localhost:{mcp_port}"
    default_gui_url = f"http://localhost:{gui_port}"
    mcp_url_in = _nonempty(env, "BETA_MCP_URL")
    gui_base_in = _nonempty(env, "BETA_GUI_BASE")
    gui_url_in = _nonempty(env, "BETA_GUI_URL")
    mcp_url = mcp_url_in if mcp_url_in is not None else default_mcp_url
    if gui_base_in is not None:
        gui_base = gui_base_in
    elif gui_url_in is not None:
        gui_base = gui_url_in
    else:
        gui_base = default_gui_url
    mcp_base_in = _nonempty(env, "BETA_MCP_BASE")
    mcp_base = mcp_base_in if mcp_base_in is not None else _DEFAULT_MCP_BASE

    # Same "differs from the value this target would have used" rule as target.sh.
    overrides: list[str] = []
    if name == "isolated":
        overrides.append("BETA_TARGET")
    if mcp_base_in not in (None, _DEFAULT_MCP_BASE):
        overrides.append("BETA_MCP_BASE")
    if gui_base_in not in (None, default_gui_url):
        overrides.append("BETA_GUI_BASE")
    if gui_base_in is None and gui_url_in not in (None, default_gui_url):
        overrides.append("BETA_GUI_URL")
    if mcp_url_in not in (None, default_mcp_url):
        overrides.append("BETA_MCP_URL")
    if _nonempty(env, "BETA_CONTAINER_PREFIX") not in (None, _DEFAULT_PREFIX):
        overrides.append("BETA_CONTAINER_PREFIX")
    if _nonempty(env, "BETA_WEB_PREFIX") not in (None, _DEFAULT_WEB_PREFIX):
        overrides.append("BETA_WEB_PREFIX")
    if web_in not in (None, default_web):
        overrides.append("BETA_WEB_CONTAINER")
    if _nonempty(env, "BETA_DOCKER_NETWORK") not in (None, _NETWORK[name]):
        overrides.append("BETA_DOCKER_NETWORK")
    for service, key in _PORT_ENV.items():
        raw = _nonempty(env, key)
        if raw is not None and int(raw) != _PORT_DEFAULTS[name][service]:
            overrides.append(key)

    target = BetaTarget(
        name=name,
        container_suffix=suffix,
        container_prefix=prefix,
        web_prefix=web_prefix,
        docker_network=network,
        compose_project=_compose_project(env, name),
        mcp_port=mcp_port,
        gui_port=gui_port,
        neo4j_port=neo4j_port,
        chroma_port=chroma_port,
        redis_port=redis_port,
        mcp_base=mcp_base,
        mcp_url=mcp_url,
        gui_base=gui_base,
        web_container=web_container,
        on_live_stack=not overrides,
    )
    if overrides:
        _refuse_live_reach(target)
    return target


def _compose_project(env: Mapping[str, str], name: str) -> str | None:
    if name != "isolated":
        return None
    return env.get("COMPOSE_PROJECT_NAME") or env.get("CERID_SANDBOX_PROJECT") or "cerid-sandbox"


def _refuse_live_reach(target: BetaTarget) -> None:
    """Name every resolved value that would still reach the personal stack."""
    hits: list[str] = []
    resolved = {
        "BETA_MCP_URL": target.mcp_url,
        "BETA_GUI_BASE": target.gui_base,
        "BETA_GUI_URL": target.gui_url,
        "BETA_CHROMA_URL": target.chroma_url,
        "BETA_NEO4J_URL": target.neo4j_url,
        "BETA_MCP_CONTAINER": target.mcp_container,
        "BETA_NEO4J_CONTAINER": target.neo4j_container,
        "BETA_CHROMA_CONTAINER": target.chroma_container,
        "BETA_REDIS_CONTAINER": target.redis_container,
        "BETA_WEB_CONTAINER": target.web_container,
    }
    for key in ("BETA_MCP_URL", "BETA_GUI_BASE", "BETA_GUI_URL", "BETA_CHROMA_URL", "BETA_NEO4J_URL"):
        if _is_live_host_url(resolved[key]):
            hits.append(f"{key}={resolved[key]}")
    for key, live_name in _LIVE_CONTAINERS:
        if resolved[key] == live_name:
            hits.append(f"{key}={resolved[key]}")
    if target.docker_network.lower() == "llm-network":
        hits.append(f"BETA_DOCKER_NETWORK={target.docker_network}")
        # The alias is every stack's in-network MCP name. On llm-network that
        # name is the personal stack's MCP; on any other bridge it is not.
        if _is_live_alias(target.mcp_base):
            hits.append(f"BETA_MCP_BASE={target.mcp_base}")
    if hits:
        raise ValueError(_FAIL + ", ".join(hits))
