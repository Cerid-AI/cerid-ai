# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""One effective embed model (finding fnd-656781bb).

Live: ``EMBEDDING_MODEL`` names Snowflake arctic, the daemon serves
nomic-embed-text-v1.5, and every collection was indexed with nomic. Both are
768-dim, so no dimension guard sees a fallback onto the other model. The rule:
with ``EMBEDDINGS_PROVIDER=quenchforge`` the effective model is
``QUENCHFORGE_EMBED_MODEL``; a fallback leg may embed only if it runs that
model, otherwise it refuses and logs an ERROR naming both; and a configuration
that disagrees is flagged at startup and on ``/health``.
"""
from __future__ import annotations

import logging

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.utils import embedding_cache as ec
from core.utils import embeddings as emb

SNOWFLAKE = "Snowflake/snowflake-arctic-embed-m-v1.5"
NOMIC_HF = "nomic-ai/nomic-embed-text-v1.5"
NOMIC_SERVED = "nomic-embed-text-v1.5"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    import app.startup.invariants as inv

    for var in ("EMBEDDINGS_PROVIDER", "QUENCHFORGE_EMBED_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ec, "_singleton", None, raising=False)
    monkeypatch.setattr(inv, "_warned_embed_conflicts", None)
    emb.set_recorded_embedding_models([])
    emb._reset_singleton_for_testing()
    yield
    emb.set_recorded_embedding_models([])
    emb._reset_singleton_for_testing()


def _configure(monkeypatch, *, embedding_model: str, served: str) -> None:
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", served)
    monkeypatch.setattr(emb.config, "EMBEDDING_MODEL", embedding_model)


def _daemon_down(monkeypatch) -> None:
    def down(coro, timeout=None):
        coro.close()
        raise TimeoutError("quenchforge down")

    monkeypatch.setattr("core.utils.async_bridge.run_async", down)


class TestFallbackNeverWritesVectorsFromAnotherSpace:
    def test_mismatched_config_and_failed_primary_writes_nothing_and_logs_error(
        self, monkeypatch, caplog,
    ):
        _configure(monkeypatch, embedding_model=SNOWFLAKE, served=NOMIC_SERVED)
        _daemon_down(monkeypatch)
        reached: list[str] = []
        monkeypatch.setattr(
            emb.OnnxEmbeddingFunction, "_maybe_embed_via_sidecar",
            lambda self, texts: reached.append("sidecar") or [np.ones(768) for _ in texts],
        )
        monkeypatch.setattr(
            emb.OnnxEmbeddingFunction, "_load",
            lambda self: reached.append("onnx") or (_ for _ in ()).throw(AssertionError("loaded")),
        )
        fn = emb.OnnxEmbeddingFunction(model_id=SNOWFLAKE)

        with caplog.at_level(logging.ERROR, logger="ai-companion.embeddings"):
            with pytest.raises(RuntimeError, match="vector space"):
                fn(["a document"])
            with pytest.raises(RuntimeError, match="vector space"):
                fn.embed_query("a query")

        assert reached == [], "a fallback leg ran against another vector space"
        cache = ec.get_embedding_cache()
        assert cache.get(f"onnx:{SNOWFLAKE}", "a document") is None
        assert cache.get(f"qf:{NOMIC_SERVED}", "a document") is None
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors, "the refusal was not logged at ERROR"
        assert SNOWFLAKE in errors[0] and NOMIC_SERVED in errors[0]

    def test_the_leg_that_loads_is_checked_not_only_the_config_string(self, monkeypatch, caplog):
        """Config says nomic, but this instance would load arctic."""
        _configure(monkeypatch, embedding_model=NOMIC_HF, served=NOMIC_SERVED)
        _daemon_down(monkeypatch)
        monkeypatch.setattr(
            emb.OnnxEmbeddingFunction, "_maybe_embed_via_sidecar",
            lambda self, texts: [np.ones(768) for _ in texts],
        )
        with caplog.at_level(logging.ERROR, logger="ai-companion.embeddings"):
            with pytest.raises(RuntimeError, match="vector space"):
                emb.OnnxEmbeddingFunction(model_id=SNOWFLAKE)(["x"])
        assert any(SNOWFLAKE in r.getMessage() for r in caplog.records)

    def test_no_served_model_refuses_rather_than_using_embedding_model(self, monkeypatch):
        _configure(monkeypatch, embedding_model=SNOWFLAKE, served="")
        monkeypatch.setattr(emb.config, "EMBEDDING_MODEL", SNOWFLAKE)
        monkeypatch.setattr("config.settings.QUENCHFORGE_EMBED_MODEL", "", raising=False)
        _daemon_down(monkeypatch)
        monkeypatch.setattr(
            emb.OnnxEmbeddingFunction, "_maybe_embed_via_sidecar",
            lambda self, texts: [np.ones(768) for _ in texts],
        )
        with pytest.raises(RuntimeError, match="vector space"):
            emb.OnnxEmbeddingFunction(model_id=SNOWFLAKE)(["x"])

    def test_a_matching_org_prefix_is_the_same_model_and_may_fall_back(self, monkeypatch):
        _configure(monkeypatch, embedding_model=NOMIC_HF, served=NOMIC_SERVED)
        _daemon_down(monkeypatch)
        monkeypatch.setattr(
            emb.OnnxEmbeddingFunction, "_maybe_embed_via_sidecar",
            lambda self, texts: [np.ones(768, dtype=np.float32) for _ in texts],
        )
        assert len(emb.OnnxEmbeddingFunction(model_id=NOMIC_HF)(["x"])) == 1

    def test_the_server_default_model_does_not_bypass_the_daemon(self, monkeypatch):
        """EMBEDDING_MODEL=all-MiniLM would hand embedding to ChromaDB's own model."""
        _configure(monkeypatch, embedding_model="all-MiniLM-L6-v2", served=NOMIC_SERVED)
        assert emb.get_embedding_function() is not None
        monkeypatch.delenv("EMBEDDINGS_PROVIDER")
        emb._reset_singleton_for_testing()
        assert emb.get_embedding_function() is None


class TestHealthFlagsAConfigMismatch:
    @staticmethod
    def _health(monkeypatch):
        import app.routers.health as h
        from core.utils.inference_routing import get_routing_snapshot

        payload = {
            "status": "degraded",  # already degraded for an unrelated reason
            "services": {"chromadb": "connected", "redis": "connected", "neo4j": "connected"},
            "invariants": {"healthy_invariants": True, "embedding_vector_space": {"status": "ok"}},
            "inference_routing": get_routing_snapshot(),
        }
        h._health_payload_cache.value = {}
        h._health_payload_cache.updated_at = 0.0
        app = FastAPI()
        app.include_router(h.router)
        try:
            with monkeypatch.context() as m:
                m.setattr(h._health_payload_cache, "_build", lambda: payload)
                return TestClient(app).get("/health").json()
        finally:
            h._health_payload_cache.value = {}
            h._health_payload_cache.updated_at = 0.0

    def test_mismatched_configuration_is_flagged_on_its_own(self, monkeypatch):
        _configure(monkeypatch, embedding_model=SNOWFLAKE, served=NOMIC_SERVED)
        body = self._health(monkeypatch)

        mismatch = body["inference_routing"]["embed"]["config_mismatch"]
        assert mismatch["embedding_model"] == SNOWFLAKE
        assert mismatch["served_model"] == NOMIC_SERVED
        assert mismatch["compared_against"] == "served_model"
        assert len(mismatch["conflicts"]) == 1
        assert [w["code"] for w in body["warnings"]] == ["embed_config_mismatch"]
        assert body["status"] == "degraded"  # untouched: the flag is not the status

    def test_stored_collection_models_are_compared_when_they_are_recorded(self, monkeypatch):
        _configure(monkeypatch, embedding_model=NOMIC_HF, served=NOMIC_SERVED)
        emb.set_recorded_embedding_models([SNOWFLAKE])
        mismatch = emb.embed_config_mismatch()
        assert mismatch["compared_against"] == "stored_collections"
        assert mismatch["stored_models"] == [SNOWFLAKE]
        assert SNOWFLAKE in mismatch["conflicts"][0]

    def test_matching_configuration_is_not_flagged(self, monkeypatch):
        """The org-prefixed HF id and the daemon's bare name are one model."""
        _configure(monkeypatch, embedding_model=NOMIC_HF, served=NOMIC_SERVED)
        emb.set_recorded_embedding_models([NOMIC_SERVED])
        body = self._health(monkeypatch)

        assert body["inference_routing"]["embed"]["config_mismatch"] is None
        assert "warnings" not in body

    def test_the_default_without_the_daemon_is_not_flagged(self):
        assert emb.embed_config_mismatch() is None


class TestStartupWarnsOnAConfigMismatch:
    def test_warning_is_logged_once_per_distinct_mismatch(self, monkeypatch, caplog):
        from app.startup.invariants import warn_embed_config_mismatch

        _configure(monkeypatch, embedding_model=SNOWFLAKE, served=NOMIC_SERVED)
        with caplog.at_level(logging.WARNING, logger="ai-companion.startup"):
            assert warn_embed_config_mismatch() is not None
            warn_embed_config_mismatch()
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert SNOWFLAKE in warnings[0].getMessage() and NOMIC_SERVED in warnings[0].getMessage()

    def test_matching_configuration_logs_nothing(self, monkeypatch, caplog):
        from app.startup.invariants import warn_embed_config_mismatch

        _configure(monkeypatch, embedding_model=NOMIC_HF, served=NOMIC_SERVED)
        with caplog.at_level(logging.WARNING, logger="ai-companion.startup"):
            assert warn_embed_config_mismatch() is None
        assert not caplog.records

    def test_collection_metadata_is_read_for_the_recorded_model(self):
        from app.startup.invariants import _record_stored_models

        class _Client:
            def list_collections(self):
                return [
                    type("C", (), {"name": "a", "metadata": {"embedding_model": SNOWFLAKE}})(),
                    type("C", (), {"name": "b", "metadata": None})(),
                ]

        assert _record_stored_models(_Client()) == [SNOWFLAKE]
