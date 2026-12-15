# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""validate-env.sh --quick checks the sidecar, the rerank provider, and the
embedding pair.

Each case runs the real script against a temp .env (CERID_ENV_FILE) with
docker and curl stubbed on PATH. Nothing here contacts a daemon or the network.
"""
from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

# Generated at import so this file contains no credential literal.
_NEO4J_FIXTURE_VALUE = uuid.uuid4().hex

SCRIPT = Path(__file__).resolve().parents[1] / "validate-env.sh"

DOCKER_STUB = """#!/bin/bash
if [ "$1" = "inspect" ]; then
    fmt_next=0
    fmt=""
    target=""
    for a in "$@"; do
        if [ "$fmt_next" -eq 1 ]; then
            fmt="$a"
            fmt_next=0
            continue
        fi
        case "$a" in
            --format) fmt_next=1 ;;
            -*) ;;
            inspect) ;;
            *) target="$a" ;;
        esac
    done
    if [ "$target" = "cerid-ollama" ] && [ "${OLLAMA_NATIVE:-}" = "1" ]; then
        exit 1
    fi
    case "$fmt" in
        *State.Health*) echo healthy ;;
        *State.Status*) echo running ;;
        *Name*) echo "/stub" ;;
        *) echo running ;;
    esac
    exit 0
fi
if [ "$1" = "exec" ] && [[ "$*" == *redis-cli* ]]; then
    echo PONG
fi
exit 0
"""

CURL_STUB = """#!/bin/bash
url=""
for a in "$@"; do
    case "$a" in
        http://*|https://*) url="$a" ;;
    esac
done
if [ -n "${CURL_LOG:-}" ]; then
    printf '%s\\n' "$url" >> "$CURL_LOG"
fi
if [ -n "${CURL_FAIL_MATCH:-}" ] && [[ "$url" == *"$CURL_FAIL_MATCH"* ]]; then
    exit 7
fi
if [ -n "${CURL_FAIL_UNLESS:-}" ] && [[ "$url" != *"$CURL_FAIL_UNLESS"* ]]; then
    exit 7
fi
exit 0
"""


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body)
    path.chmod(0o755)


def _env(**overrides: str | None) -> str:
    values: dict[str, str] = {
        "NEO4J_USER": "neo4j",
        "NEO4J_PASSWORD": _NEO4J_FIXTURE_VALUE,
        "EMBEDDINGS_PROVIDER": "in-process",
        "EMBEDDING_MODEL": "Snowflake/snowflake-arctic-embed-m-v1.5",
        "RERANK_PROVIDER": "in-process",
        "RERANK_CROSS_ENCODER_MODEL": "cross-encoder/ms-marco-MiniLM-L-6-v2",
        "RERANK_MODE": "cross_encoder",
    }
    for key, value in overrides.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    return "".join(f"{key}={value}\n" for key, value in values.items())


def _run(tmp_path: Path, env_body: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "fixture.env"
    env_file.write_text(env_body)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "docker", DOCKER_STUB)
    _stub(bin_dir, "curl", CURL_STUB)
    curl_log = tmp_path / "curl.log"
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--quick"],
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(home),
            "CERID_ENV_FILE": str(env_file),
            "CURL_LOG": str(curl_log),
            "CURL_FAIL_MATCH": extra.pop("CURL_FAIL_MATCH", ""),
            "CURL_FAIL_UNLESS": extra.pop("CURL_FAIL_UNLESS", ""),
            "OLLAMA_NATIVE": extra.pop("OLLAMA_NATIVE", ""),
            **extra,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    proc.curl_log = curl_log.read_text() if curl_log.exists() else ""  # type: ignore[attr-defined]
    return proc


def _out(proc: subprocess.CompletedProcess[str]) -> str:
    return proc.stdout + proc.stderr


def test_no_reranker_answering_fails_and_names_rerank_provider(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            RERANK_PROVIDER="quenchforge",
            QUENCHFORGE_RERANK_MODEL="bge-reranker-v2-m3",
            QUENCHFORGE_URL="http://127.0.0.1:11434",
        ),
        CURL_FAIL_MATCH=":11434",
    )
    assert proc.returncode != 0, _out(proc)
    assert "RERANK_PROVIDER" in proc.stdout
    assert "QUENCHFORGE_URL" in proc.stdout


def test_mismatched_embedding_model_and_provider_fails(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            EMBEDDINGS_PROVIDER="quenchforge",
            EMBEDDING_MODEL="Snowflake/snowflake-arctic-embed-m-v1.5",
            QUENCHFORGE_EMBED_MODEL="nomic-embed-text-v1.5",
        ),
    )
    assert proc.returncode != 0, _out(proc)
    assert "EMBEDDING_MODEL" in proc.stdout
    assert "EMBEDDINGS_PROVIDER" in proc.stdout
    assert "QUENCHFORGE_EMBED_MODEL" in proc.stdout
    assert "Snowflake/snowflake-arctic-embed-m-v1.5" in proc.stdout
    assert "nomic-embed-text-v1.5" in proc.stdout


def test_quenchforge_embeddings_without_a_model_fail(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            EMBEDDINGS_PROVIDER="quenchforge",
            EMBEDDING_MODEL="nomic-ai/nomic-embed-text-v1.5",
            QUENCHFORGE_EMBED_MODEL="",
        ),
    )
    assert proc.returncode != 0, _out(proc)
    assert "EMBEDDING_MODEL" in proc.stdout
    assert "EMBEDDINGS_PROVIDER" in proc.stdout
    assert "QUENCHFORGE_EMBED_MODEL" in proc.stdout


def test_in_process_provider_rejects_a_model_it_cannot_load(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            EMBEDDINGS_PROVIDER="in-process",
            EMBEDDING_MODEL="nomic-embed-text-v1.5",
        ),
    )
    assert proc.returncode != 0, _out(proc)
    assert "EMBEDDING_MODEL" in proc.stdout
    assert "EMBEDDINGS_PROVIDER" in proc.stdout
    assert "nomic-embed-text-v1.5" in proc.stdout


def test_correctly_configured_environment_exits_zero(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            EMBEDDINGS_PROVIDER="quenchforge",
            EMBEDDING_MODEL="nomic-ai/nomic-embed-text-v1.5",
            QUENCHFORGE_EMBED_MODEL="nomic-embed-text-v1.5",
            RERANK_PROVIDER="quenchforge",
            QUENCHFORGE_RERANK_MODEL="bge-reranker-v2-m3",
            QUENCHFORGE_URL="http://host.docker.internal:11434",
            CERID_SIDECAR_URL="http://host.docker.internal:8889",
        ),
    )
    assert proc.returncode == 0, _out(proc)
    assert "All checks passed" in proc.stdout
    assert "http://127.0.0.1:11434/health" in proc.curl_log  # type: ignore[attr-defined]
    assert "http://127.0.0.1:8889/health" in proc.curl_log  # type: ignore[attr-defined]
    assert "host.docker.internal" not in proc.curl_log  # type: ignore[attr-defined]


def test_sidecar_configured_but_down_fails(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            RERANK_PROVIDER="sidecar",
            CERID_SIDECAR_URL="http://127.0.0.1:8889",
        ),
        CURL_FAIL_MATCH=":8889",
    )
    assert proc.returncode != 0, _out(proc)
    assert "CERID_SIDECAR_URL" in proc.stdout
    assert "RERANK_PROVIDER" in proc.stdout
    assert "/health" in proc.stdout


def test_unconfigured_sidecar_is_not_a_failure(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            EMBEDDINGS_PROVIDER=None,
            EMBEDDING_MODEL=None,
            RERANK_PROVIDER=None,
            RERANK_CROSS_ENCODER_MODEL=None,
            RERANK_MODE=None,
        ),
        CURL_FAIL_MATCH="http",
    )
    assert proc.returncode == 0, _out(proc)
    assert "did not answer" not in proc.stdout


def test_ollama_tags_probe_names_exactly_what_it_checked(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            OLLAMA_ENABLED="true",
            OLLAMA_URL="http://host.docker.internal:11434",
        ),
        OLLAMA_NATIVE="1",
    )
    assert proc.returncode == 0, _out(proc)
    assert (
        "OLLAMA_URL answers /api/tags at http://127.0.0.1:11434 "
        "(Ollama-compatible API only; does not check sidecar, reranker or embeddings)"
    ) in proc.stdout


def test_quenchforge_rerank_without_a_model_names_the_setting(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        _env(
            RERANK_PROVIDER="quenchforge",
            QUENCHFORGE_RERANK_MODEL="",
            QUENCHFORGE_URL="http://127.0.0.1:11434",
        ),
    )
    assert proc.returncode != 0, _out(proc)
    assert "RERANK_PROVIDER" in proc.stdout
    assert "QUENCHFORGE_RERANK_MODEL" in proc.stdout
