# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Static guard: .env.example and start-cerid.sh name models the MLX host serves.

The live vector-space check stays in core/utils/embeddings.py; this only reads
the example file, the launcher script and the catalogs.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from core.utils.embeddings import _normalise_model_id, _same_vector_space

REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_EXAMPLE = REPO_ROOT / ".env.example"
START_SCRIPT = REPO_ROOT / "scripts" / "start-cerid.sh"
CATALOGS = sorted((REPO_ROOT / "stacks" / "mlx-inference" / "catalogs").glob("*.json"))


def _env_example() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    return values


def _script_default_model() -> str:
    match = re.search(r'^OLLAMA_DEFAULT_MODEL="([^"]+)"', START_SCRIPT.read_text(encoding="utf-8"), re.M)
    assert match, "start-cerid.sh no longer assigns OLLAMA_DEFAULT_MODEL"
    return match.group(1)


def _serves(catalog: dict, name: str) -> bool:
    return name in catalog.get("models", {}) or name in catalog.get("aliases", {})


def test_catalogs_found():
    assert {p.stem for p in CATALOGS} >= {"compact", "standard", "heavy"}


def test_example_embedder_settings_agree():
    env = _env_example()
    assert env.get("EMBEDDINGS_PROVIDER") == "quenchforge"
    forge = env.get("QUENCHFORGE_EMBED_MODEL", "")
    assert forge, "QUENCHFORGE_EMBED_MODEL must name the embedder the MLX host serves"
    assert _same_vector_space(env.get("EMBEDDING_MODEL", ""), forge), (
        f"EMBEDDING_MODEL={env.get('EMBEDDING_MODEL')!r} is a different vector space "
        f"from QUENCHFORGE_EMBED_MODEL={forge!r}"
    )


@pytest.mark.parametrize("path", CATALOGS, ids=lambda p: p.stem)
def test_example_embedder_is_served_by_every_catalog(path):
    forge = _env_example()["QUENCHFORGE_EMBED_MODEL"]
    catalog = json.loads(path.read_text(encoding="utf-8"))
    served = {_normalise_model_id(n) for n in catalog.get("models", {})}
    # heavy.json is an add-on merged into a profile; it carries no embed row.
    if path.stem == "heavy":
        pytest.skip("heavy.json merges into a base profile that serves the embedder")
    assert _normalise_model_id(forge) in served


@pytest.mark.parametrize("path", CATALOGS, ids=lambda p: p.stem)
def test_default_chat_model_resolves_in_every_catalog(path):
    catalog = json.loads(path.read_text(encoding="utf-8"))
    example = _env_example()["OLLAMA_DEFAULT_MODEL"]
    script = _script_default_model()
    assert _serves(catalog, example), f"{example} not in {path.name} models/aliases"
    assert _serves(catalog, script), f"{script} (start-cerid.sh) not in {path.name} models/aliases"


def test_script_and_example_default_model_agree():
    assert _script_default_model() == _env_example()["OLLAMA_DEFAULT_MODEL"]
