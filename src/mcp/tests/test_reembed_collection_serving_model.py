# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""scripts/reembed_collection.py --execute must follow the model that serves.

With EMBEDDINGS_PROVIDER=quenchforge the daemon's QUENCHFORGE_EMBED_MODEL
produces the vectors, so EMBEDDING_MODEL matching --target-model is not enough
(fnd-656781bb). No network: Chroma is a fake.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import reembed_collection as rec  # noqa: E402

import config  # noqa: E402

_HF = "nomic-ai/nomic-embed-text-v1.5"
_QF = "nomic-embed-text-v1.5"


class _Source:
    def count(self) -> int:
        return 1

    def get(self, **_kw: Any) -> dict[str, Any]:
        return {"ids": [], "documents": [], "metadatas": []}


class _Target:
    def count(self) -> int:
        return 1

    def get(self, **_kw: Any) -> dict[str, Any]:
        return {"ids": []}


class _FakeChroma:
    def __init__(self) -> None:
        self.create_kwargs: dict[str, Any] | None = None

    def get_collection(self, name: str) -> _Source:
        return _Source()

    def get_or_create_collection(self, **kwargs: Any) -> _Target:
        self.create_kwargs = kwargs
        return _Target()


@pytest.fixture
def chroma(monkeypatch: pytest.MonkeyPatch) -> _FakeChroma:
    fake = _FakeChroma()
    monkeypatch.setattr(rec, "_connect_chroma", lambda: fake)
    monkeypatch.setattr(config, "EMBEDDING_MODEL", _HF)
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    return fake


def _run() -> int:
    return rec.reembed(
        domain="code", target_model=_HF, target_version="v1", batch_size=8, execute=True,
    )


def test_refuses_when_daemon_serves_another_model(chroma, monkeypatch):
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "mxbai-embed-large")
    assert _run() == 4
    assert chroma.create_kwargs is None  # no target collection was created


def test_matching_configuration_proceeds_and_binds_embedder(chroma, monkeypatch):
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", _QF)
    sentinel = object()
    monkeypatch.setattr("core.utils.embeddings.get_embedding_function", lambda: sentinel)
    assert _run() == 0
    assert chroma.create_kwargs == {
        "name": rec._target_collection_name("code", "v1"),
        "embedding_function": sentinel,
    }
