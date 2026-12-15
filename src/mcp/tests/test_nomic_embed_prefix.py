# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""NOMIC_EMBED_PREFIX adds nomic's pair on both sides, or on neither."""
from __future__ import annotations

import numpy as np
import pytest

NOMIC = "nomic-ai/nomic-embed-text-v1.5"
SNOW = "Snowflake/snowflake-arctic-embed-m-v1.5"
SNOW_QUERY = "Represent this sentence for searching relevant passages: "


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from core.utils.embedding_cache import _reset_singleton_for_testing

    for var in ("NOMIC_EMBED_PREFIX", "EMBEDDINGS_PROVIDER", "QUENCHFORGE_EMBED_MODEL"):
        monkeypatch.delenv(var, raising=False)
    _reset_singleton_for_testing()
    yield
    _reset_singleton_for_testing()


def _fn(model_id: str, monkeypatch):
    from core.utils.embeddings import OnnxEmbeddingFunction

    seen: list[list[str]] = []
    fn = OnnxEmbeddingFunction(model_id=model_id)

    def fake(_self, texts):
        seen.append(list(texts))
        return [np.ones(4, dtype=np.float32) for _ in texts], "test-ns"

    monkeypatch.setattr(OnnxEmbeddingFunction, "_embed_uncached", fake)
    return fn, seen


def _route_nomic(monkeypatch):
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "nomic-embed-text-v1.5")


def test_flag_off_leaves_a_passage_and_a_question_bare(monkeypatch):
    _route_nomic(monkeypatch)
    fn, seen = _fn(NOMIC, monkeypatch)

    fn(["a passage"])
    fn.embed_query(["a question"])

    assert seen == [["a passage"], ["a question"]]


def test_flag_on_prefixes_a_passage_and_a_question_once(monkeypatch):
    _route_nomic(monkeypatch)
    monkeypatch.setenv("NOMIC_EMBED_PREFIX", "true")
    fn, seen = _fn(NOMIC, monkeypatch)

    fn(["a passage"])
    fn.embed_query(["a question"])
    fn(["search_query: already"])
    fn(["search_document: already"])

    assert seen == [
        ["search_document: a passage"],
        ["search_query: a question"],
        ["search_query: already"],
        ["search_document: already"],
    ]


def test_flag_on_does_not_prefix_a_snowflake_passage(monkeypatch):
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", SNOW)
    monkeypatch.setenv("NOMIC_EMBED_PREFIX", "true")
    fn, seen = _fn(SNOW, monkeypatch)

    fn(["a passage"])
    fn.embed_query(["a question"])

    assert seen == [["a passage"], [SNOW_QUERY + "a question"]]


def test_flag_on_uses_a_different_cache_namespace(monkeypatch):
    _route_nomic(monkeypatch)
    fn, _seen = _fn(NOMIC, monkeypatch)

    bare = fn._active_namespace()
    monkeypatch.setenv("NOMIC_EMBED_PREFIX", "true")
    prefixed = fn._active_namespace()

    assert bare == "qf:nomic-embed-text-v1.5"
    assert prefixed == "qf:nomic-embed-text-v1.5|nomic-prefix"
