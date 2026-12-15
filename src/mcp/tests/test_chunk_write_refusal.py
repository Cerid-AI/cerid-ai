# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A chunk write is refused unless nomic-embed-text-v1.5 serves at 768 wide,
and a server-revision change alone never selects rows for re-embed."""

from __future__ import annotations

import asyncio

import pytest

import config as cfg
from app.processor.jobs.reembed_chunks import ReembedChunksJob
from core.utils import embeddings as emb
from tests.helpers.fake_chroma import FakeChromaClient, FakeChromaCollection

NOMIC = "nomic-ai/nomic-embed-text-v1.5"
ARCTIC = "Snowflake/snowflake-arctic-embed-m-v1.5"
SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture(autouse=True)
def _cold_cache():
    emb._reset_serving_version_cache_for_testing()
    yield
    emb._reset_serving_version_cache_for_testing()


class TestRefusal:
    def test_the_pin_is_one_constant(self):
        assert emb.PINNED_EMBED_MODEL == "nomic-embed-text-v1.5"
        assert emb.PINNED_EMBED_DIM == 768

    def test_wrong_model_is_refused_even_at_768(self, monkeypatch):
        monkeypatch.setattr(cfg, "EMBEDDING_MODEL", ARCTIC)
        with pytest.raises(emb.EmbedderRefused, match="not 'nomic-embed-text-v1.5'"):
            emb.assert_chunk_write_allowed([[0.0] * 768])

    def test_wrong_width_is_refused(self, monkeypatch):
        monkeypatch.setattr(cfg, "EMBEDDING_MODEL", NOMIC)
        with pytest.raises(emb.EmbedderRefused, match="384 wide"):
            emb.assert_chunk_write_allowed([[0.0] * 768, [0.0] * 384])

    def test_correct_write_passes(self, monkeypatch):
        monkeypatch.setattr(cfg, "EMBEDDING_MODEL", NOMIC)
        emb.assert_chunk_write_allowed([[0.0] * 768])
        emb.assert_chunk_write_allowed()

    def test_reembed_job_writes_nothing_under_a_foreign_model(self, monkeypatch):
        monkeypatch.setattr(cfg, "EMBEDDING_MODEL", ARCTIC)
        coll = FakeChromaCollection(cfg.collection_name("coding"), embedding_function=lambda t: [[0.0] * 4 for _ in t])
        coll.upsert(ids=["c1"], documents=["d"], embeddings=[[0.0] * 4], metadatas=[{}])
        job = ReembedChunksJob(domain="coding")

        with pytest.raises(emb.EmbedderRefused):
            asyncio.run(job._reembed_domain(FakeChromaClient([coll]), "coding"))

        assert coll.metadata_of("c1") == {}


class TestEmbeddingFunctionWidth:
    def test_384_wide_vectors_from_the_function_are_refused_and_nothing_is_written(self, monkeypatch):
        import numpy as np

        fn = emb.PinnedWidthEmbeddingFunction(model_id="nomic-ai/nomic-embed-text-v1.5")
        monkeypatch.setattr(fn, "_active_namespace", lambda: "test:width")
        monkeypatch.setattr(
            fn, "_embed_uncached",
            lambda texts: ([np.zeros(384, dtype=np.float32) for _ in texts], "test:width"),
        )
        coll = FakeChromaCollection(cfg.collection_name("coding"), embedding_function=fn)

        with pytest.raises(emb.EmbedderRefused, match="384 wide"):
            coll.upsert(ids=["c1"], documents=["some text"], metadatas=[{}])

        assert coll.count() == 0


class TestSelectionRule:
    def test_a_server_revision_alone_does_not_select(self):
        target = f"nomic-embed-text-v1.5@{SHA_A}"
        assert emb.embedding_version_is_current("nomic-embed-text-v1.5@cerid-mlx-6", target)
        assert emb.embedding_version_is_current(
            "nomic-embed-text-v1.5@cerid-mlx-6", "nomic-embed-text-v1.5@cerid-mlx-7",
        )

    def test_a_different_sha256_selects(self):
        assert not emb.embedding_version_is_current(
            f"nomic-embed-text-v1.5@{SHA_A}", f"nomic-embed-text-v1.5@{SHA_B}",
        )

    def test_same_stamp_is_current_and_unstamped_or_other_model_is_not(self):
        v = f"nomic-embed-text-v1.5@{SHA_A}"
        assert emb.embedding_version_is_current(v, v)
        assert not emb.embedding_version_is_current(None, v)
        assert not emb.embedding_version_is_current(f"{ARCTIC}@cerid-mlx-7", v)

    def test_job_selects_by_sha_not_by_revision(self, monkeypatch):
        monkeypatch.setattr(cfg, "EMBEDDING_MODEL", NOMIC)
        monkeypatch.setattr(emb, "serving_embedding_version", lambda: f"nomic-embed-text-v1.5@{SHA_A}")
        monkeypatch.setattr(
            "app.processor.jobs.reembed_chunks.serving_embedding_version",
            lambda: f"nomic-embed-text-v1.5@{SHA_A}",
        )
        coll = FakeChromaCollection(cfg.collection_name("coding"), embedding_function=lambda t: [[0.0] * 4 for _ in t])
        coll.upsert(
            ids=["rev", "sha", "same"],
            documents=["d1", "d2", "d3"],
            embeddings=[[0.0] * 4] * 3,
            metadatas=[
                {"embedding_model_version": "nomic-embed-text-v1.5@cerid-mlx-3"},
                {"embedding_model_version": f"nomic-embed-text-v1.5@{SHA_B}"},
                {"embedding_model_version": f"nomic-embed-text-v1.5@{SHA_A}"},
            ],
        )

        out = asyncio.run(ReembedChunksJob(domain="coding")._reembed_domain(FakeChromaClient([coll]), "coding"))

        assert (out.processed, out.skipped, out.reembedded) == (3, 2, 1)
        assert coll.metadata_of("sha")["embedding_model_version"] == f"nomic-embed-text-v1.5@{SHA_A}"
        assert coll.metadata_of("rev")["embedding_model_version"] == "nomic-embed-text-v1.5@cerid-mlx-3"
