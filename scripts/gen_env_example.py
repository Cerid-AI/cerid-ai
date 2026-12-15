#!/usr/bin/env python3
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Generate .env.example from the os.getenv calls across src/mcp.

Walks the AST and emits a sorted .env.example with each discovered env var.

Two corrections, both made 2026-08-10 after `--check` reported "in sync"
while the entire Pro connector stack was undocumented:

1. It scanned ONLY settings.py, so anything read elsewhere was invisible —
   CERID_TIER (config/features.py), USER_GOOGLE_EMAIL (routers/connectors.py),
   CERID_TRIAL_DAYS and CERID_LICENSE_* (routers/license.py, utils/license.py),
   HF_TOKEN, and the connector-stack ports. The gate passed because it was
   comparing the file against a question it had narrowed to nothing.

2. A var whose default is COMPUTED rather than a literal was rendered
   `NAME=`, which is not "unset" — it sets the empty string, so the computed
   default in code never runs. `cp .env.example .env` produced an empty
   CERID_MACHINE_ID and a broken CERID_SIDECAR_URL. Those are now emitted
   commented out, so copying the file leaves the code's default intact.

Usage:
    python scripts/gen_env_example.py                 # regenerate, write to .env.example
    python scripts/gen_env_example.py --check         # exit 1 if the file is out of sync (CI mode)
"""
from __future__ import annotations

import argparse
import ast
import difflib
import sys
from pathlib import Path

# Sentinel: os.getenv had a default, but it is computed rather than literal.
COMPUTED_DEFAULT = "<computed>"

REPO_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_FILE = REPO_ROOT / "src" / "mcp" / "config" / "settings.py"
ENV_EXAMPLE_FILE = REPO_ROOT / ".env.example"
SCAN_ROOT = REPO_ROOT / "src" / "mcp"

# settings.py is the canonical config module: everything it reads is
# documented, whatever the name. For the OTHER modules now scanned, filter by
# RULE rather than a list nobody maintains — our own namespace plus the
# third-party credentials an operator genuinely has to supply — so widening the
# walk cannot sweep in one-off reads from unrelated code.
_PROJECT_PREFIX = "CERID_"
_THIRD_PARTY_ALLOWLIST = frozenset({
    # The two variables that ACTUALLY gate error reporting. Neither starts with
    # the project prefix, so both were invisible to this generator — meanwhile
    # ENABLE_SENTRY, which is in the internal-flag allowlist below, was the one
    # Sentry name an operator could find in .env.example, and it was inert.
    # A knob that does nothing, documented; three that do, hidden.
    "SENTRY_DSN_MCP",
    "SENTRY_DSN",
    "HF_TOKEN",
    # Selects the embedder; read by core/utils/embeddings.py without a default.
    "EMBEDDINGS_PROVIDER",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "NEO4J_PASSWORD",
    "NEO4J_USER",
    "NEO4J_URI",
    "USER_GOOGLE_EMAIL",
    "GOOGLE_OAUTH_CLIENT_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "MS365_MCP_TENANT_ID",
})
# Retrieval feature flags read directly at each call site (hype_indexer.py,
# query_agent.py, core/retrieval/sparse.py) rather than centralized as
# settings.py attributes — settings.py:168 documents this as an intentional
# mirror of the parent-child pattern. AF-046: they were getenv-only and
# invisible to the AST walk, so list them explicitly like the third-party
# credentials above.
_INTERNAL_FLAG_ALLOWLIST = frozenset({
    "RETRIEVAL_HYPE_ENABLED",
    "RETRIEVAL_SPARSE_ENABLED",
})


def _is_documented_var(name: str) -> bool:
    return (
        name.startswith(_PROJECT_PREFIX)
        or name in _THIRD_PARTY_ALLOWLIST
        or name in _INTERNAL_FLAG_ALLOWLIST
    )


def _iter_sources():
    """Every non-test module under src/mcp, plus settings.py first."""
    yield SETTINGS_FILE
    for path in sorted(SCAN_ROOT.rglob("*.py")):
        if path == SETTINGS_FILE:
            continue
        parts = set(path.parts)
        if "tests" in parts or path.name.startswith("test_"):
            continue
        yield path


class GetenvVisitor(ast.NodeVisitor):
    """Collect (name, default) pairs from os.getenv(...) calls."""

    def __init__(self, *, filtered: bool = True) -> None:
        self.entries: list[tuple[str, str | None]] = []
        # settings.py is unfiltered; every other module is filtered by rule.
        self.filtered = filtered

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        # Match os.getenv("NAME", [default]) or os.environ.get("NAME", [default])
        if self._is_getenv_call(node) and node.args:
            name_node = node.args[0]
            if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
                default = self._extract_default(node.args[1]) if len(node.args) > 1 else None
                if not self.filtered or _is_documented_var(name_node.value):
                    self.entries.append((name_node.value, default))
        self.generic_visit(node)

    @staticmethod
    def _is_getenv_call(node: ast.Call) -> bool:
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr == "getenv" and isinstance(func.value, ast.Name) and func.value.id == "os":
                return True
            # os.environ.get(...)
            if (
                func.attr == "get"
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "environ"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "os"
            ):
                return True
        return False

    @staticmethod
    def _extract_default(node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant):
            return str(node.value) if node.value is not None else None
        # A computed default (f-string, variable, call). Distinct from "no
        # default at all" — see COMPUTED_DEFAULT.
        return COMPUTED_DEFAULT


def extract_env_vars(sources: "list[tuple[str, str]] | str") -> list[tuple[str, str | None]]:
    """Accepts a single source string (legacy) or (label, source) pairs."""
    if isinstance(sources, str):
        sources = [("<source>", sources)]
    entries: list[tuple[str, str | None]] = []
    for label, src in sources:
        visitor = GetenvVisitor(filtered=(label != str(SETTINGS_FILE)))
        try:
            visitor.visit(ast.parse(src))
        except SyntaxError:
            continue
        entries.extend(visitor.entries)
    # Dedup: FIRST seen wins, and settings.py is yielded first, so the
    # canonical config module always decides. Preferring a literal from
    # elsewhere looked helpful but is wrong — CERID_SIDECAR_URL is computed
    # from CERID_SIDECAR_PORT in settings.py while inference_routing.py
    # hardcodes 8889 in three places, so the "helpful" literal would document a
    # value that goes stale the moment the port is changed.
    seen: dict[str, str | None] = {}
    for name, default in entries:
        if name not in seen:
            seen[name] = default
    return sorted(seen.items())


# Read through a registry rather than a literal: utils/pro_automations.py
# does ``os.getenv(spec["env_enabled"])``, so the walk above sees the call
# and not the name. The SCHEDULE_* cron for each automation was generated
# while the switch that lets it fire was not. Keep in sync with
# utils.pro_automations.AUTOMATIONS; scripts/tests/test_gen_env_example_indirect_reads.py
# checks that every registered switch is here. A Redis override set from
# Settings > Automations (PUT /settings/pro-automations/{name}) wins over
# the env value.
INDIRECT_READ_VARS: list[tuple[str, str]] = [
    ("CERID_DAILY_DIGEST_ENABLED", "false"),
    ("CERID_INBOX_TRIAGE_ENABLED", "false"),
]


# Values the EXAMPLE file shows that differ from the runtime default. Runtime
# defaults stay as settings.py declares them (changing EMBEDDING_MODEL for an
# install with no .env would silently switch vector space and corrupt an
# existing corpus); this table only changes what `cp .env.example .env` gives a
# new install: the embedder the MLX host actually serves. The live mismatch
# check is core/utils/embeddings.py _same_vector_space; the static guard over
# this file is src/mcp/tests/test_env_example_inference_models.py.
EXAMPLE_OVERRIDES: dict[str, str] = {
    "EMBEDDINGS_PROVIDER": "quenchforge",
    "QUENCHFORGE_EMBED_MODEL": "nomic-embed-text-v1.5",
    # Same vector space as QUENCHFORGE_EMBED_MODEL, so the in-process ONNX
    # fallback is allowed to serve if the model server stalls.
    "EMBEDDING_MODEL": "nomic-ai/nomic-embed-text-v1.5",
}


def collect_env_vars(sources: "list[tuple[str, str]]") -> list[tuple[str, str | None]]:
    """The AST-discovered entries plus the registry-read switches, sorted.

    A literal read found by the walk wins over the entry here, so the list
    above can never shadow a default that settings.py comes to declare.
    """
    merged: dict[str, str | None] = dict(INDIRECT_READ_VARS)
    merged.update(extract_env_vars(sources))
    merged.update(EXAMPLE_OVERRIDES)
    return sorted(merged.items())


# Compose-interpolation vars: consumed by docker-compose.yml port/bind
# stanzas, never read by settings.py, so the AST walk cannot discover
# them. Registered explicitly (V1 Task 4.3 — INSTALL.md points operators
# here for port collisions). Keep in sync with docker-compose.yml.
COMPOSE_VARS: list[tuple[str, str]] = [
    # Connector stack (stacks/connectors/docker-compose.yml, --profile pro).
    # Absent until 2026-08-10: the whole Pro connector stack was undocumented
    # while the drift gate reported the file in sync.
    ("CERID_PORT_GOOGLE_MCP", "8810"),
    ("CERID_PORT_MS365_MCP", "8811"),
    # Read by the cerid-sso container and by start-cerid.sh, never by Python
    # under src/mcp.
    ("CERID_PORTAL_PASSWORD", ""),
    ("CERID_PORTAL_TITLE", ""),
    ("CERID_BIND_ADDR", "127.0.0.1"),
    ("MS365_MCP_TENANT_ID", "common"),
    ("CERID_PORT_MCP", "8888"),
    ("CERID_PORT_GUI", "3000"),
    ("CERID_PORT_NEO4J", "7474"),
    ("CERID_PORT_NEO4J_BOLT", "7687"),
    ("CERID_PORT_CHROMA", "8001"),
    ("CERID_PORT_REDIS", "6379"),
    ("CERID_PORT_REDIS_EXPORTER", "9121"),
    # rspamd controller /metrics. The scan port 11333 is not published.
    ("CERID_PORT_RSPAMD_CONTROLLER", "11334"),
    ("CERID_RSPAMD_CONTROLLER_PASSWORD", ""),
    # SearXNG /metrics. Empty leaves the endpoint off.
    ("SEARXNG_OPEN_METRICS", ""),
    # Read by docker-compose.yml into the cerid-web container, never by
    # Python, so the AST walk cannot see it — yet RUNBOOK_PRODUCTION.md tells
    # operators to set it in THIS file. Absent until 2026-09-01.
    ("VITE_SENTRY_DSN_WEB", ""),
    # The API container's CPU cap. It runs three ONNX models at up to four
    # threads each; a cap of 2 took a retrieval from about 1 s to about 2 s.
    ("CERID_MCP_CPUS", "4.0"),
]


# Per-variable explanatory comments, emitted above the assignment. Reserved
# for knobs whose VALUE SET is not self-evident from the name and default —
# an operator reading .env.example cannot otherwise know that
# CERID_ENVIRONMENT_PROFILE takes exactly three words.
VAR_COMMENTS: dict[str, tuple[str, ...]] = {
    "EMBEDDINGS_PROVIDER": (
        "quenchforge = embed on the MLX/Quenchforge host (QUENCHFORGE_EMBED_MODEL).",
        "Unset keeps the runtime default embedder.",
    ),
    "EMBEDDING_MODEL": (
        "Fallback-only ONNX model when EMBEDDINGS_PROVIDER=quenchforge: it must be",
        "the same vector space as QUENCHFORGE_EMBED_MODEL (nomic-embed-text-v1.5).",
        "Any other value is refused as a fallback, and switching embedder on an",
        "existing corpus means re-embedding it. With no .env the runtime default is",
        "Snowflake/snowflake-arctic-embed-m-v1.5.",
    ),
    "QUENCHFORGE_EMBED_MODEL": (
        "The embedder the MLX host serves (stacks/mlx-inference/catalogs, embed tier).",
    ),
    "OLLAMA_DEFAULT_MODEL": (
        "Default chat model. Every MLX catalog aliases it onto its small tier.",
    ),
    "CERID_PORTAL_PASSWORD": (
        "Sign-in password for the web port (3000) and the gateway. Empty on a",
        "loopback install: the GUI at http://localhost:3000 still works, because",
        "it is given a session cookie. A bare request to :3000/api/mcp/* gets 401;",
        "scripts must send X-API-Key. Another machine needs this password.",
        "start-cerid.sh refuses to bind off loopback without it.",
        "Generate one with: openssl rand -hex 24",
    ),
    "CERID_PORTAL_TITLE": (
        "Name shown on the sign-in page. Empty = Cerid.",
    ),
    "VITE_SENTRY_DSN_WEB": (
        "Browser Sentry DSN for the cerid-ai-web project. Placeholder only.",
        "docker-compose passes this into cerid-web, and docker-entrypoint.sh",
        "writes it to window.__ENV__ at container start. Restart cerid-web",
        "after a change; no image rebuild. When this is empty, a production",
        "build posts browser errors to POST /api/mcp/client-errors (message,",
        "name, truncated stack, url path, release, timestamp). The API logs",
        "that record at warning. nginx injects the API key on that proxy path.",
    ),
    "CERID_RSPAMD_URL": (
        "Inbox spam scan (Pro triage). Empty = off. In the stack the scanner is",
        "the rspamd service in docker-compose.yml: http://rspamd:11333",
        "A loopback URL is accepted for a host-run process; any other host is",
        "ignored, so the scan never leaves the machine.",
    ),
    "CERID_INBOX_ACTIONS_ENABLED": (
        "Mailbox writes for inbox triage: Cerid labels and flags, moves to Archive",
        "or Cerid/<Category>, mark read, reply drafts. false = pkb_inbox_apply",
        "reports disabled and writes nothing. true or 1 = on. Turning it on is a",
        "recreate (not a restart) of the connector siblings and mcp-server plus a",
        "new consent: google-mcp moves to --permissions gmail:drafts and ms365-mcp",
        "drops --read-only (Mail.ReadWrite). Send is never requested.",
    ),
    "CERID_INBOX_TRIAGE_ENABLED": (
        "Operator opt-in for the scheduled inbox triage pass, the second gate",
        "after the inbox_triage Pro flag. The Redis key",
        "cerid:automations:inbox_triage:enabled (Settings -> System -> Pro",
        "Automations) overrides it at runtime.",
    ),
    "CERID_DAILY_DIGEST_ENABLED": (
        "Operator opt-in for the daily digest job. The Redis key",
        "cerid:automations:daily_digest:enabled overrides it at runtime.",
    ),
    "SCHEDULE_INBOX_TRIAGE": (
        "Cron for the inbox triage pass. Empty = no job is scheduled. The Redis",
        "key cerid:automations:inbox_triage:schedule overrides it at runtime.",
    ),
    "CERID_RSPAMD_PASSWORD": (
        "Sent as the Password header on the rspamd /checkv2 scan when the local",
        "scanner's controller has one set. Empty = no header. Only used while",
        "CERID_RSPAMD_URL names the loopback scanner. Not",
        "CERID_RSPAMD_CONTROLLER_PASSWORD: the scan worker does not read it.",
    ),
    "CERID_PORT_RSPAMD_CONTROLLER": (
        "Host loopback port for the rspamd controller /metrics endpoint.",
        "The scan port 11333 stays unpublished.",
    ),
    "CERID_RSPAMD_CONTROLLER_PASSWORD": (
        "Password header for the rspamd controller on 11334. One password",
        "covers /metrics and privileged controller commands. Empty leaves",
        "the image placeholder, which is refused for a host scrape of the",
        "published port. Generate with: openssl rand -hex 32",
    ),
    "SEARXNG_OPEN_METRICS": (
        "Password for SearXNG /metrics. HTTP basic auth; the username is ignored.",
        "Empty or unset leaves open_metrics empty, so /metrics stays off.",
        "Applied to a copy of settings.yml inside the container, never to the",
        "bind mount. Generate with: openssl rand -hex 32",
    ),
    "CERID_INBOX_REVIEW_REDACT": (
        "Comma-separated, case-insensitive substrings. scripts/inbox_review.py",
        "leaves out any message whose From, To, or Subject contains one.",
        "Empty = nothing is left out.",
    ),
    "CERID_ENVIRONMENT_PROFILE": (
        "Environment profile: a named bundle of the knobs below, applied as",
        "DEFAULTS only where you have not set a value yourself (your pins win).",
        "Empty = no preset. One of:",
        "  cloud-first  interactive and background stages off-box on the cheap tier",
        "  hybrid       interactive stages off-box on the cheap tier; the background",
        "               tail stays local on INTERNAL_LLM_MODEL_BACKGROUND",
        "  local-only   everything local, lower concurrency and refresh caps",
        "hybrid and local-only default INTERNAL_LLM_PROVIDER to the detected local",
        "backend (HOST_RECOMMENDED_LOCAL_BACKEND), since the shipped default is",
        "openrouter. No profile re-points an eval stage or a HARD/FRONTIER stage to",
        "the cheap tier — those keep the model the tier registry assigns them.",
        "cloud-first and hybrid degrade to local-only when OPENROUTER_API_KEY is",
        "unset or Private Mode is L1+ — read from CERID_PRIVATE_MODE at BOOT, since",
        "the live level lives in Redis; a runtime change is reported by",
        "/setup/system-check.active_profile but does not re-apply the preset.",
        "Table: src/mcp/config/environment_profiles.py",
    ),
}


def render_env_example(entries: list[tuple[str, str | None]]) -> str:
    lines = [
        "# .env.example — auto-generated from src/mcp/config/settings.py",
        "# Generated by scripts/gen_env_example.py — do not edit by hand.",
        "# Regenerate with: python scripts/gen_env_example.py",
        "",
    ]
    for name, default in entries:
        lines.extend(f"# {c}" for c in VAR_COMMENTS.get(name, ()))
        if default is COMPUTED_DEFAULT:
            # Commented ON PURPOSE. `NAME=` would set the empty string and
            # defeat the default computed in code.
            lines.append(f"# {name}=   # default is computed at runtime")
        elif default is not None:
            lines.append(f"{name}={default}")
        else:
            lines.append(f"{name}=")
    lines += [
        "",
        "# Host port overrides — consumed by docker-compose.yml, not the app.",
        "# Change these when a default port collides with another service.",
    ]
    for name, default in sorted(COMPOSE_VARS):
        lines.extend(f"# {c}" for c in VAR_COMMENTS.get(name, ()))
        lines.append(f"{name}={default}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 if the tracked .env.example is out of sync with settings.py (CI mode)",
    )
    args = parser.parse_args(argv)

    sources = [(str(p), p.read_text(encoding="utf-8")) for p in _iter_sources()]
    entries = collect_env_vars(sources)
    expected = render_env_example(entries)

    if args.check:
        if not ENV_EXAMPLE_FILE.exists():
            print(".env.example missing — run: python scripts/gen_env_example.py", file=sys.stderr)
            return 1
        actual = ENV_EXAMPLE_FILE.read_text(encoding="utf-8")
        if actual != expected:
            print(
                ".env.example is out of sync with settings.py. "
                "Regenerate with: python scripts/gen_env_example.py",
                file=sys.stderr,
            )
            diff = list(
                difflib.unified_diff(
                    actual.splitlines(),
                    expected.splitlines(),
                    fromfile=".env.example (tracked)",
                    tofile=".env.example (generated)",
                    lineterm="",
                )
            )
            for line in diff[:40]:
                print(line, file=sys.stderr)
            return 1
        print(f".env.example is in sync ({len(entries)} env vars).")
        return 0

    ENV_EXAMPLE_FILE.write_text(expected)
    print(f"Wrote {len(entries)} env vars to {ENV_EXAMPLE_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
