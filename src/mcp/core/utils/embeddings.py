# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Client-side ONNX embedding function for ChromaDB.

When ``EMBEDDING_MODEL`` differs from the ChromaDB server default
(``all-MiniLM-L6-v2``), this module provides a drop-in replacement that
runs inference locally via ONNX Runtime.  All dependencies (onnxruntime,
tokenizers, numpy, huggingface-hub) are already present via chromadb.

The ``deps.py`` ``_EmbeddingAwareClient`` wrapper automatically injects
the embedding function into every ``get_or_create_collection`` and
``get_collection`` call — no changes needed at call sites.
"""

import hashlib
import logging
import os
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

import config
from core.utils.cpu import onnx_intra_op_threads
from core.utils.embedding_cache import get_embedding_cache
from core.utils.hf_cache import resolve_hf_file
from core.utils.onnx_providers import session_providers

logger = logging.getLogger("ai-companion.embeddings")


# ---------------------------------------------------------------------------
# Distance → relevance conversion
# ---------------------------------------------------------------------------


def l2_distance_to_relevance(distance: float) -> float:
    """Convert ChromaDB L2 distance to a [0, 1] relevance score.

    ChromaDB defaults to L2 (Euclidean) distance.  For unit-norm embeddings
    (which Snowflake arctic-embed and most modern models produce), the
    relationship is:

        L2² = 2 · (1 − cosine_similarity)

    So: ``cosine_sim = 1 − distance² / 2``.

    The naive ``1 − distance`` formula clips to 0 whenever distance > 1
    (cosine_sim < 0.5), silently dropping moderately relevant results.
    """
    return max(0.0, min(1.0, 1.0 - distance * distance / 2.0))

# ChromaDB's built-in default — when this is the configured model we skip
# client-side embedding and let the server handle it (zero-migration path).
_SERVER_DEFAULT_MODEL = "all-MiniLM-L6-v2"

# Sentinel used by sentence-transformers models (Snowflake Arctic, etc.).
# Keys include both the canonical ONNX-loadable id used as `self._model_id`
# AND any Quenchforge-served model name an operator may set via
# `QUENCHFORGE_EMBED_MODEL`. The active-prefix lookup checks the actual
# routing target so a query sent to nomic-embed never picks up Snowflake's
# prefix (verified 2026-05-17: cross-model prefix routing collapses
# LongMemEval gpu-embed-only recall to 0/60 — doc embeds skip prefix,
# query embeds prepend Snowflake's, vector spaces diverge).
_QUERY_PREFIX_MAP: dict[str, str] = {
    "Snowflake/snowflake-arctic-embed-m-v1.5": "Represent this sentence for searching relevant passages: ",
    # Nomic stays out of this map. Its pair is search_document: on a passage
    # and search_query: on a question, and a query prefix alone splits the
    # store. Both sides are gated by NOMIC_EMBED_PREFIX, default off.
}

# Nomic-embed-text-v1.5's trained pair. The trailing space is part of the prefix.
_NOMIC_DOC_PREFIX = "search_document: "
_NOMIC_QUERY_PREFIX = "search_query: "
_NOMIC_MODEL = "nomic-embed-text-v1.5"


def nomic_embed_prefix_enabled() -> bool:
    """True only when the operator has turned the pair on.

    Read live, not from the settings snapshot, so a test and a process that
    loads ``.env`` before import agree. Default off: one side on and the
    other off is a different vector space.
    """
    return os.environ.get("NOMIC_EMBED_PREFIX", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


# Pinned artifact revisions — HuggingFace commit SHAs, not branch names.
# ``main`` moves, and these weights decide every vector in the index: a repo
# owner retagging silently changes retrieval semantics on the next cold start.
# The SHA below pins what the in-process ONNX leg loads and is what
# ``serving_embedding_version`` stamps for that leg; bump it deliberately, and
# re-embed when you do. It says nothing about an index built through the local
# server (EMBEDDINGS_PROVIDER=quenchforge serves QUENCHFORGE_EMBED_MODEL
# instead — a different, orthogonal vector space at the same width). What
# verifies that queries and stored chunks share one space is the boot-time
# probe in app/startup/invariants.py, not this pin.
_PINNED_REVISIONS: dict[str, str] = {
    "Snowflake/snowflake-arctic-embed-m-v1.5":
        "e58a8f756156a1293d763f17e3aae643474e9b8a",  # pragma: allowlist secret
    "nomic-ai/nomic-embed-text-v1.5":
        "e9b6763023c676ca8431644204f50c2b100d9aab",  # pragma: allowlist secret
}

# Where the in-process leg must pool and truncate differently from the default
# (mean pooling, 512 tokens) to land on the vectors an index already holds.
# nomic-embed-text-v1.5 indexes are built by the local model server, which pools
# on CLS and reads up to 2048 tokens (stacks/mlx-inference/nomic_bert.py, after
# quenchforge's ``--pooling cls``). Against those vectors the fp32 ONNX export
# scores 0.999 cosine with CLS pooling and 0.80-0.94 with mean pooling; the
# int8 export scores 0.91-0.94 either way, so EMBEDDING_ONNX_FILENAME must stay
# on onnx/model.onnx for it to stand in.
_CLS_POOLED: frozenset[str] = frozenset({"nomic-ai/nomic-embed-text-v1.5"})
_MAX_TOKENS: dict[str, int] = {"nomic-ai/nomic-embed-text-v1.5": 2048}


# ---------------------------------------------------------------------------
# ONNX Embedding Function (implements chromadb.EmbeddingFunction protocol)
# ---------------------------------------------------------------------------

class OnnxEmbeddingFunction:
    """Compute embeddings locally via ONNX Runtime.

    Thread-safe lazy loading — the model is downloaded and loaded on the
    first ``__call__``.
    """

    def __init__(
        self,
        model_id: str,
        onnx_filename: str = "onnx/model.onnx",
        cache_dir: str | None = None,
        dimensions: int | None = None,
    ) -> None:
        self._model_id = model_id
        self._onnx_filename = onnx_filename
        self._cache_dir = cache_dir
        self._dimensions = dimensions  # Matryoshka: truncate to this dim
        self._revision = _PINNED_REVISIONS.get(model_id)
        self._session: ort.InferenceSession | None = None
        self._tokenizer: Tokenizer | None = None
        self._lock = threading.Lock()
        self._query_prefix = _QUERY_PREFIX_MAP.get(model_id, "")
        self._cls_pooled = model_id in _CLS_POOLED
        self._max_tokens = _MAX_TOKENS.get(model_id, 512)

    # -- lazy loading -------------------------------------------------------

    def _load(self) -> tuple[ort.InferenceSession, Tokenizer]:
        if self._session is not None and self._tokenizer is not None:
            return self._session, self._tokenizer

        with self._lock:
            if self._session is not None and self._tokenizer is not None:
                return self._session, self._tokenizer

            if self._revision is None:
                logger.warning(
                    "Embedding model %s is not revision-pinned — whatever the "
                    "repo serves now decides every vector in the index. Add its "
                    "commit SHA to _PINNED_REVISIONS.",
                    self._model_id,
                )
            model_path = resolve_hf_file(
                self._model_id, self._onnx_filename, self._cache_dir,
                logger=logger, revision=self._revision,
            )
            tok_path = resolve_hf_file(
                self._model_id, "tokenizer.json", self._cache_dir,
                logger=logger, revision=self._revision,
            )

            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = onnx_intra_op_threads()

            self._session = ort.InferenceSession(
                model_path,
                sess_options=opts,
                providers=session_providers(config.ONNX_EXECUTION_PROVIDERS),
            )
            self._tokenizer = Tokenizer.from_file(tok_path)
            self._tokenizer.enable_truncation(max_length=self._max_tokens)
            self._tokenizer.enable_padding()

            logger.info("Embedding model ready: %s (%d dims)", self._model_id, self._output_dim())
            return self._session, self._tokenizer

    def _output_dim(self) -> int:
        """Infer output dimension from the model."""
        assert self._session is not None
        out_shape = self._session.get_outputs()[0].shape
        # Shape is typically [batch, seq_len, hidden_dim]
        return out_shape[-1] if isinstance(out_shape[-1], int) else 0

    # -- embedding ----------------------------------------------------------

    def __call__(self, input: list[str]) -> list[list[float]]:  # noqa: A002
        """Embed a batch of texts.  ChromaDB ``EmbeddingFunction`` protocol.

        Workstream E Phase E.6.4: when the inference auto-detector says
        ``provider == "fastembed-sidecar"`` and the sidecar is reachable,
        route through it for GPU acceleration. On any sidecar failure
        (timeout, bad response, dim mismatch) silently fall through to
        the local ONNX path so the call still produces an embedding —
        operators don't lose ingest because the GPU sidecar restarted.

        v0.96.1: a process-wide LRU cache wraps the routing chain so
        identical texts within a session don't re-embed across the
        network. Namespaced by the active provider+model so a config
        flip cannot silently mix vector spaces.
        """
        if not input:
            return []
        # Prefix before the cache lookup, so a bare vector and a prefixed one
        # cannot share a key. A string that already wears either prefix is a
        # query (or a second pass) and must not gain search_document: as well.
        input = self._document_texts(input)

        namespace = self._active_namespace()
        cache = get_embedding_cache()
        cached: list[np.ndarray | None] = [cache.get(namespace, t) for t in input]
        miss_indices = [i for i, v in enumerate(cached) if v is None]
        if not miss_indices:
            return [c for c in cached if c is not None]  # type: ignore[misc]

        miss_texts = [input[i] for i in miss_indices]
        # The namespace the batch is WRITTEN under is the one that actually
        # served, not the one the operator configured. A quenchforge blip drops
        # the chain onto a different model; caching those vectors under the
        # quenchforge key mixes vector spaces inside one namespace — and with
        # CERID_EMBED_CACHE_PATH set the poisoned rows outlive the process.
        miss_vectors, served_namespace = self._embed_uncached(miss_texts)
        if len(miss_vectors) != len(miss_indices):
            # Backend returned wrong cardinality — refuse to cache and
            # fall through to its result so ChromaDB sees a clean error
            # if the dim is also wrong.
            return miss_vectors if not cached or all(c is None for c in cached) else \
                self._stitch_uncached_only(input, cached, miss_indices, miss_vectors)  # type: ignore[return-value]

        result: list[np.ndarray] = []
        miss_iter = iter(zip(miss_indices, miss_vectors, strict=True))
        next_miss = next(miss_iter, None)
        for i, v in enumerate(cached):
            if v is not None:
                result.append(v)
                continue
            assert next_miss is not None and next_miss[0] == i
            vec = np.asarray(next_miss[1], dtype=np.float32)
            cache.put(served_namespace, input[i], vec)
            result.append(vec)
            next_miss = next(miss_iter, None)
        return result  # type: ignore[return-value]

    def _serving_model_name(self) -> str:
        """The model that will embed this call, else the wrapper's own id."""
        try:
            from utils.quenchforge_client import is_embeddings_provider_quenchforge
            if is_embeddings_provider_quenchforge():
                qf_model = _quenchforge_embed_model()
                if qf_model:
                    return qf_model
        except Exception as exc:  # noqa: BLE001 — prefix probe is best-effort
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error(
                "core.utils.embeddings.serving_model_name", exc,
            )
        return self._model_id

    def _nomic_pair_active(self) -> bool:
        """The flag is on and this call is served by nomic-embed-text-v1.5."""
        if not nomic_embed_prefix_enabled():
            return False
        return _normalise_model_id(self._serving_model_name()) == _NOMIC_MODEL

    def _document_texts(self, texts: list[str]) -> list[str]:
        """Passages as nomic expects them. Bare when the pair is off."""
        if not self._nomic_pair_active():
            return list(texts)
        out: list[str] = []
        for text in texts:
            if text.startswith(_NOMIC_QUERY_PREFIX) or text.startswith(_NOMIC_DOC_PREFIX):
                out.append(text)
            else:
                out.append(_NOMIC_DOC_PREFIX + text)
        return out

    def _tag_prefix_mode(self, namespace: str) -> str:
        """Keep a prefixed vector out of the bare cache, and the reverse."""
        if self._nomic_pair_active():
            return namespace + "|nomic-prefix"
        return namespace

    def _local_namespace(self) -> str:
        """Cache key for the sidecar / in-process ONNX legs.

        Both run the same model identity, so they share one vector space.
        """
        return self._tag_prefix_mode(f"onnx:{self._model_id}")

    def _quenchforge_namespace(self) -> str | None:
        """``qf:<model>`` when Quenchforge is the selected embedder, else ``None``."""
        try:
            from utils.quenchforge_client import is_embeddings_provider_quenchforge
            if is_embeddings_provider_quenchforge():
                qf_model = _quenchforge_embed_model()
                if qf_model:
                    return self._tag_prefix_mode(f"qf:{qf_model}")
        except Exception as exc:  # noqa: BLE001 — namespace probe is best-effort
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error(
                "core.utils.embeddings.namespace_probe", exc,
            )
        return None

    def _active_namespace(self) -> str:
        """The namespace a cache LOOKUP should use — the configured intent.

        Writes use the namespace returned by :meth:`_embed_uncached`, which
        names the leg that actually produced the vectors.
        """
        return self._quenchforge_namespace() or self._local_namespace()

    @staticmethod
    def _stitch_uncached_only(
        input_texts: list[str],
        cached: list[np.ndarray | None],
        miss_indices: list[int],
        miss_vectors: list[np.ndarray],
    ) -> list[np.ndarray]:
        # Degraded path: backend returned fewer vectors than expected.
        # Don't cache, don't assert — return what we have so the caller
        # surfaces the dim-mismatch / count-mismatch downstream.
        _ = input_texts, cached, miss_indices
        return [np.asarray(v, dtype=np.float32) for v in miss_vectors]

    def _embed_uncached(  # noqa: A002
        self, input: list[str],
    ) -> tuple[list[np.ndarray], str]:
        """Run the existing backend chain on a cache-miss subset.

        Returns ``(vectors, namespace)`` where ``namespace`` names the leg that
        actually produced the vectors — the caller keys the cache on it so a
        silent fallback cannot write into another provider's vector space.
        """
        # Quenchforge GPU fast-path (v0.93.8) — opt-in via
        # EMBEDDINGS_PROVIDER=quenchforge.  Targets Intel Mac + AMD
        # where ONNX runtime has no GPU provider and the sidecar path
        # is CPU-only.  Falls through to the sidecar / local-ONNX
        # chain on any failure.
        quenchforge_result = self._maybe_embed_via_quenchforge(input)
        if quenchforge_result is not None:
            # ChromaDB's convert_np_embeddings_to_list calls .tolist() on
            # each row, so the row MUST be a numpy ndarray, not a plain
            # Python list. The local-ONNX path below already returns
            # ndarray rows (line ~207); match that shape here so the
            # fast-paths are drop-in replacements.  The declared return
            # type predates this fix; chromadb's EmbeddingFunction.__call__
            # actually expects List[ndarray], which is what the local-ONNX
            # path silently delivers (mypy couldn't catch it because
            # ndarray indexing returns Any).
            qf_ns = self._quenchforge_namespace() or self._local_namespace()
            return (
                [np.asarray(row, dtype=np.float32) for row in quenchforge_result],
                qf_ns,
            )

        # Sidecar fast-path — only when explicitly preferred by inference
        # detection AND reachable. Sync-bridge to async via the proven
        # ThreadPoolExecutor pattern (mirrors core.utils.contextual;
        # chromadb's EmbeddingFunction.__call__ is sync).
        sidecar_result = self._maybe_embed_via_sidecar(input)
        if sidecar_result is not None:
            # Same ndarray-row requirement as the Quenchforge branch above.
            return (
                [np.asarray(row, dtype=np.float32) for row in sidecar_result],
                self._local_namespace(),
            )

        session, tokenizer = self._load()
        encodings = tokenizer.encode_batch(input)

        input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)
        token_type_ids = np.array([e.type_ids for e in encodings], dtype=np.int64)

        expected = {inp.name for inp in session.get_inputs()}
        feeds: dict[str, np.ndarray] = {}
        if "input_ids" in expected:
            feeds["input_ids"] = input_ids
        if "attention_mask" in expected:
            feeds["attention_mask"] = attention_mask
        if "token_type_ids" in expected:
            feeds["token_type_ids"] = token_type_ids

        outputs = session.run(None, feeds)
        hidden = outputs[0]  # (batch, seq_len, hidden_dim)

        if hidden.ndim == 3:
            if self._cls_pooled:
                embeddings = hidden[:, 0]
            else:
                # Mean pooling over sequence length, weighted by attention mask
                mask_expanded = attention_mask[:, :, np.newaxis].astype(np.float32)
                summed = (hidden * mask_expanded).sum(axis=1)
                counts = mask_expanded.sum(axis=1).clip(min=1e-9)
                embeddings = summed / counts
        else:
            # Some models output (batch, hidden_dim) directly
            embeddings = hidden

        # L2 normalize
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True).clip(min=1e-12)
        embeddings = embeddings / norms

        # Matryoshka: truncate to requested dimensions
        if self._dimensions and embeddings.shape[1] > self._dimensions:
            embeddings = embeddings[:, : self._dimensions]
            # Re-normalize after truncation
            norms = np.linalg.norm(embeddings, axis=1, keepdims=True).clip(min=1e-12)
            embeddings = embeddings / norms

        return (
            [embeddings[i] for i in range(embeddings.shape[0])],
            self._local_namespace(),
        )

    def embed_query(self, input):  # noqa: A002 — chromadb protocol forces this kwarg name
        """Embed query text(s), applying the query prefix if configured.

        Polymorphic on the input shape because the OnnxEmbeddingFunction
        instance is shared across two consumer protocols that disagree
        on the embed_query signature:

          - chromadb 1.x's ``EmbeddingFunction.embed_query(input: list[str])
            -> list[list[float]]`` — batch, used internally when
            ``Collection.query(query_texts=...)`` is called.
          - neo4j-graphrag's ``Embedder.embed_query(text: str) -> list[float]``
            — single, used by ``ChromaNeo4jRetriever`` when callers pass
            ``query_text`` instead of ``query_vector``.

        The single-vs-batch decision is made on the runtime input type;
        callers in either protocol get back the shape they expect.

        The query prefix is derived from the **active routing target**, not
        the wrapper's static ``_model_id``. When the operator flips
        ``EMBEDDINGS_PROVIDER=quenchforge`` and the daemon serves a
        different model than the wrapper was configured for (e.g. nomic
        on the GPU side vs Snowflake-Arctic on the local-ONNX fallback),
        the prefix has to match the model that will actually compute the
        embedding — otherwise queries land in a different vector space
        than documents and retrieval collapses (verified 2026-05-17:
        LongMemEval gpu-embed-only went from recall=0/60 with the wrong
        prefix to a measurable number once the prefix tracked routing).
        When ``NOMIC_EMBED_PREFIX`` is on and the serving model is nomic,
        ``__call__`` adds ``search_document: `` and this method adds
        ``search_query: `` first, so the document prefix is not applied again.
        Snowflake keeps its query prefix and a bare passage. The flag off
        leaves nomic bare on both sides.
        """
        prefix = self._active_query_prefix()
        if isinstance(input, str):
            text = prefix + input if prefix else input
            return self.__call__([text])[0]
        if not input:
            return []
        prefixed = (
            [prefix + t for t in input]
            if prefix else list(input)
        )
        return self.__call__(prefixed)

    def _active_query_prefix(self) -> str:
        """Return the query prefix for the model that will serve.

        Nomic's query prefix fires only with the document prefix, and only
        for nomic. A serving model that is not this wrapper's model does not
        inherit the wrapper's prefix: that is the snowflake-prefix-on-nomic
        failure this map exists to prevent.
        """
        model = self._serving_model_name()
        if (
            nomic_embed_prefix_enabled()
            and _normalise_model_id(model) == _NOMIC_MODEL
        ):
            return _NOMIC_QUERY_PREFIX
        if model in _QUERY_PREFIX_MAP:
            return _QUERY_PREFIX_MAP[model]
        if model == self._model_id:
            return self._query_prefix
        return ""

    # -- chromadb 1.x EmbeddingFunction contract (forward-compat) -----------
    #
    # chromadb 1.1.13+ persists the embedding function alongside the
    # collection so subsequent `get_collection` calls auto-resolve it.
    # Persistence relies on three methods declared by the chromadb
    # `EmbeddingFunction` Protocol: `name()`, `get_config()`, and
    # `build_from_config()`. They are no-ops on chromadb 0.5.x (which
    # only consults `__call__`) and become live the moment the client
    # pin lifts to >=1,<2 — added now so the actual bump becomes a
    # one-line requirements-and-lock change.

    @staticmethod
    def name() -> str:
        """Stable identifier persisted with the collection on chromadb 1.x."""
        return "cerid-onnx"

    def get_config(self) -> dict[str, Any]:
        """Return the constructor args needed to rebuild this EF.

        Mirrors the chromadb 1.x Python `EmbeddingFunction` contract; the
        returned dict round-trips through `build_from_config()`.
        """
        return {
            "model_id": self._model_id,
            "onnx_filename": self._onnx_filename,
            "cache_dir": self._cache_dir,
            "dimensions": self._dimensions,
        }

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> "OnnxEmbeddingFunction":
        """Reconstruct an OnnxEmbeddingFunction from a `get_config()` dict.

        Tolerant of missing keys so a future config-schema evolution does
        not break collection load — unknown keys are silently ignored, the
        defaults from `__init__` apply when fields are absent.
        """
        return PinnedWidthEmbeddingFunction(
            model_id=config["model_id"],
            onnx_filename=config.get("onnx_filename", "onnx/model.onnx"),
            cache_dir=config.get("cache_dir"),
            dimensions=config.get("dimensions"),
        )

    # -- Quenchforge GPU fast-path (v0.93.8) -------------------------------

    def _maybe_embed_via_quenchforge(
        self, texts: list[str],
    ) -> list[list[float]] | None:
        """Route the embedder through Quenchforge when EMBEDDINGS_PROVIDER
        is set and the daemon is configured.

        Targets Intel Mac + AMD discrete GPU — the only hardware where
        ONNX runtime can't reach the GPU (no AMD-Mac execution provider;
        ROCm is Linux-only).  Returns ``None`` to signal "fall through
        to the next provider in the chain" on any failure; never raises
        because chromadb's EmbeddingFunction contract is sync + must
        always make progress.

        The operator opts in by setting EMBEDDINGS_PROVIDER=quenchforge
        AND QUENCHFORGE_EMBED_MODEL (the loaded model name).  Dimension
        is validated on the response so a misconfigured model can't
        silently corrupt ChromaDB.
        """
        try:
            from utils.quenchforge_client import (
                is_embeddings_provider_quenchforge,
            )
        except Exception as exc:  # noqa: BLE001 — module load failure
            # Without the client we cannot tell whether the operator chose the
            # daemon; the environment can. Falling through on a daemon
            # deployment would embed with whatever the in-process leg holds.
            if os.environ.get("EMBEDDINGS_PROVIDER", "").strip().lower() == "quenchforge":
                self._refuse_fallback(
                    _quenchforge_embed_model(), f"the Quenchforge client could not load ({exc})",
                )
            return None
        if not is_embeddings_provider_quenchforge():
            return None
        qf_model = _quenchforge_embed_model()

        # Sync-bridge via the persistent event-loop thread so the
        # cached httpx.AsyncClient inside quenchforge_client survives
        # across calls. Previously each call spawned a fresh loop, which
        # voided the client cache and added ~1s of TCP-rebuild overhead
        # per call — verified by the 14h vs 75min projected runtime
        # delta on the v0.96.0 LongMemEval canonical baseline.
        from core.utils import inference_health
        try:
            from core.utils.async_bridge import run_async
            from utils.quenchforge_client import quenchforge_embed
            result = run_async(quenchforge_embed(texts), timeout=60.0)
            inference_health.record_success("embed", provider="quenchforge")
            return result
        except Exception as exc:  # noqa: BLE001 — observability boundary
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error(
                "core.utils.embeddings.quenchforge_fallthrough", exc,
            )
            inference_health.record_fallback(
                "embed", configured="quenchforge", served_by="onnx",
                # httpx timeouts stringify to "" — keep the type so the reason is never blank.
                detail=f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
            )
            # Falling through means the sidecar / local ONNX leg serves this
            # batch. Only namespaces are per-provider, and the ONLY namespaced
            # store is the in-process LRU — nothing namespaces the ChromaDB
            # collection, and both nomic and arctic are 768-dim so the dimension
            # guard cannot tell them apart. Serving a different vector space into
            # the same collection is silent corruption, not degradation, so fall
            # through ONLY when the fallback leg runs the same model identity.
            # The in-process leg loads ``self._model_id`` and the sidecar serves
            # ``config.EMBEDDING_MODEL``; both have to agree with the daemon.
            self._refuse_fallback(
                qf_model, f"Quenchforge embed failed ({type(exc).__name__}: {exc})", cause=exc,
            )
            return None

    def _refuse_fallback(
        self, served_model: str, why: str, cause: BaseException | None = None,
    ) -> None:
        """Raise unless every fallback leg runs the model the daemon serves.

        The ERROR names both models so the refusal is findable in the log, not
        only in whichever caller swallows the exception.
        """
        legs = {self._model_id, config.EMBEDDING_MODEL}
        other = sorted(m for m in legs if not _same_vector_space(served_model, m))
        if not other:
            return
        message = (
            f"{why} and the fallback leg runs {', '.join(repr(m) for m in other)}, "
            f"a different vector space from the served model {served_model!r}. "
            f"Refusing to embed — same dimensionality is not the same space, and "
            f"nothing namespaces the collection. Restore the daemon, or set "
            f"EMBEDDING_MODEL to the model QUENCHFORGE_EMBED_MODEL names so the "
            f"legs agree."
        )
        logger.error("embed_fallback_refused: %s", message)
        raise RuntimeError(message) from cause

    # -- sidecar fast-path (Workstream E Phase E.6.4) ----------------------

    def _maybe_embed_via_sidecar(self, texts: list[str]) -> list[list[float]] | None:
        """If the auto-detected provider is the sidecar AND it's reachable,
        embed via HTTP and return the result. Returns ``None`` to signal
        "fall through to local ONNX" — never raises.
        """
        try:
            from utils.inference_config import get_inference_config
        except Exception:  # noqa: BLE001 — module load failure → local ONNX
            return None
        try:
            cfg = get_inference_config()
        except Exception:  # noqa: BLE001
            return None
        if cfg.provider != "fastembed-sidecar" or not cfg.sidecar_available:
            return None

        # Sync-bridge via the persistent event-loop thread so the
        # cached sidecar HTTP client survives across calls. Same
        # perf-critical fix as the quenchforge branch above.
        try:
            from core.utils.async_bridge import run_async
            from utils.inference_sidecar_client import sidecar_embed
            return run_async(sidecar_embed(texts), timeout=60.0)
        except Exception as exc:  # noqa: BLE001 — observability boundary
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error(
                "core.utils.embeddings.sidecar_fallthrough", exc,
            )
            return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_embedding_fn: OnnxEmbeddingFunction | None = None
_ef_lock = threading.Lock()


def is_loading() -> bool:
    """True when the embedder model is currently downloading on another thread.

    Workstream E Phase E.6.6 — pairs with :func:`reranker.is_loading` so
    the GUI's "first-query model download in progress" notification can
    distinguish in-flight downloads from "not yet cached, idle" states.
    Returns False when the singleton hasn't been instantiated yet (no
    download has started); True when the singleton's per-instance lock
    is held with the session not yet ready (worker is inside the
    hf_hub_download + ONNX init block).
    """
    if _embedding_fn is None:
        return False
    return _embedding_fn._lock.locked() and _embedding_fn._session is None

# Server default output dim (all-MiniLM-L6-v2 → 384). Used by get_embedding_dim()
# when EMBEDDING_MODEL == _SERVER_DEFAULT_MODEL (server-side embedding path).
_SERVER_DEFAULT_DIM = 384

# The shared httpx client gives a read 30s (quenchforge_client._get_client).
# The host embed server accepts /v1/embeddings and does not answer until the
# model has loaded, which on a fresh boot is longer than that. One long read
# covers that load. Connection refusal and a 503 return immediately, so they
# get a few fast retries instead of another long read. Probes stay under the
# quenchforge-embed breaker's threshold by not going through it at all.
_BOOT_READY_ATTEMPTS = 4
_BOOT_READY_BACKOFF_S = 1.0
_BOOT_READY_READ_S = 90.0
_BOOT_READY_CONNECT_S = 5.0


def _primary_not_ready(exc: BaseException) -> bool:
    """True when the embed server has not answered yet.

    A cold load holds the socket open until the read times out. A host
    that is not listening yet refuses the connection. A 503 with no
    Retry-After fails the single POST inside the client. None of these
    is a vector the ONNX leg has served.
    """
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, httpx.ConnectError, httpx.RemoteProtocolError)):
        return True
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) == HTTPStatus.SERVICE_UNAVAILABLE


def _cold_load_wait_spent(exc: BaseException, read_s: float) -> bool:
    """A long read that already timed out will not finish on another try.

    ConnectTimeout is the host not accepting yet (the connect budget is
    5s), so it stays retryable. ReadTimeout on the 90s probe means the
    process already waited out a cold load.
    """
    if read_s < _BOOT_READY_READ_S or isinstance(exc, httpx.ConnectTimeout):
        return False
    return isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, TimeoutError))


def warm_primary_embedder(embed: Any) -> None:
    """Embed ``["warmup"]`` after a bounded wait for a cold primary.

    Boot calls this before the vector-space probes. The wait's own
    attempts are not fallbacks: ONNX has not served them. The ``embed``
    call afterwards is the one that counts, so a primary that answers
    inside the wait leaves ``fallback_count`` at 0, and a primary that
    never answers still records the ONNX fallback exactly once for this
    warm-up. A user request does not come through here and still records
    on its first failure.
    """
    try:
        from core.utils.async_bridge import run_async
        from utils.quenchforge_client import (
            is_embeddings_provider_quenchforge,
            quenchforge_embed,
        )
    except Exception:  # noqa: BLE001 — a missing client still warms whatever leg we have
        embed(["warmup"])
        return
    if is_embeddings_provider_quenchforge():
        timeout = httpx.Timeout(_BOOT_READY_READ_S, connect=_BOOT_READY_CONNECT_S)
        for attempt in range(_BOOT_READY_ATTEMPTS):
            try:
                run_async(
                    quenchforge_embed(["warmup"], through_breaker=False, timeout=timeout),
                    timeout=_BOOT_READY_READ_S + 5.0,
                )
                break
            except Exception as exc:  # noqa: BLE001 — not-ready is retried; anything else stops
                if (
                    not _primary_not_ready(exc)
                    or _cold_load_wait_spent(exc, _BOOT_READY_READ_S)
                    or attempt == _BOOT_READY_ATTEMPTS - 1
                ):
                    break
                logger.info(
                    "Embed warm-up: primary not ready (%s); retrying",
                    type(exc).__name__,
                )
                time.sleep(_BOOT_READY_BACKOFF_S)
    embed(["warmup"])


class PinnedWidthEmbeddingFunction(OnnxEmbeddingFunction):
    """The embedder the process hands out: the same ONNX function, but it
    refuses any vector that is not ``PINNED_EMBED_DIM`` wide at the point it
    returns them, so a collection that embeds text through it (Chroma on
    ingest, the re-embed job) writes nothing from a foreign-width model."""

    def __call__(self, input: list[str]) -> list[list[float]]:  # noqa: A002
        vectors = super().__call__(input)
        _assert_vector_width(vectors)
        return vectors


def get_embedding_function() -> Any | None:
    """Return the configured embedding function, or ``None`` for server default.

    When ``EMBEDDING_MODEL`` matches the ChromaDB server default
    (``all-MiniLM-L6-v2``), returns ``None`` — the server handles embedding
    transparently.  Otherwise, returns an ``OnnxEmbeddingFunction`` instance.

    This is the ONLY legitimate way to obtain an embedder instance anywhere
    in the codebase.  It is keyed on the ``EMBEDDING_MODEL`` env var and
    guarantees a single shared instance per process.  Do NOT instantiate
    ``OnnxEmbeddingFunction`` directly — collections get dim-locked on
    first use, and diverging entry points cause the dim-mismatch bug that
    crashes first-ingest on fresh installs.
    """
    model = config.EMBEDDING_MODEL
    if model == _SERVER_DEFAULT_MODEL and not _quenchforge_selected():
        # Server-side embedding is ChromaDB's own model. With the daemon
        # selected that would bypass it and write vectors from another space.
        return None

    global _embedding_fn
    if _embedding_fn is not None:
        return _embedding_fn

    with _ef_lock:
        if _embedding_fn is not None:
            return _embedding_fn

        onnx_file = config.EMBEDDING_ONNX_FILENAME
        dims = config.EMBEDDING_DIMENSIONS if config.EMBEDDING_DIMENSIONS > 0 else None
        cache = config.EMBEDDING_MODEL_CACHE_DIR or None

        _embedding_fn = PinnedWidthEmbeddingFunction(
            model_id=model,
            onnx_filename=onnx_file,
            cache_dir=cache,
            dimensions=dims,
        )
        return _embedding_fn


def _quenchforge_selected() -> bool:
    try:
        from utils.quenchforge_client import is_embeddings_provider_quenchforge
        return is_embeddings_provider_quenchforge()
    except Exception:  # noqa: BLE001 — same environment test the client applies
        return os.environ.get("EMBEDDINGS_PROVIDER", "").strip().lower() == "quenchforge"


# Canonical alias — new code should call get_embedder() for clarity.
def get_embedder() -> Any | None:
    """Alias for :func:`get_embedding_function` — the singleton embedder accessor.

    Returns ``None`` when the ChromaDB server default model is configured
    (server-side embedding), otherwise an ``OnnxEmbeddingFunction`` singleton.
    """
    return get_embedding_function()


PINNED_EMBED_MODEL = "nomic-embed-text-v1.5"
PINNED_EMBED_DIM = 768


def _normalise_model_id(name: str) -> str:
    """Bare, comparable model identity — drops the HF org prefix, case and a
    ``:latest`` tag, so ``nomic-ai/nomic-embed-text-v1.5`` and
    ``nomic-embed-text-v1.5`` are one model."""
    bare = name.strip().rsplit("/", 1)[-1].lower()
    return bare.removesuffix(":latest")


def _same_vector_space(a: str, b: str) -> bool:
    """True when two model names denote the same embedding vector space."""
    return bool(a) and bool(b) and _normalise_model_id(a) == _normalise_model_id(b)


def _quenchforge_embed_model() -> str:
    """The model the daemon is asked for: the environment, else settings.

    The same two sources, in the same order, as ``quenchforge_embed`` reads, so
    the model named on the wire and the model every provenance, prefix, cache
    and fallback decision reasons about cannot differ.
    """
    model = os.environ.get("QUENCHFORGE_EMBED_MODEL", "")
    if model:
        return model
    from config import settings as _cfg

    return getattr(_cfg, "QUENCHFORGE_EMBED_MODEL", "") or ""


_recorded_models_lock = threading.Lock()
_recorded_models: tuple[str, ...] = ()


def set_recorded_embedding_models(models: list[str]) -> None:
    """Remember which embedding model(s) the stored collections record.

    Written by the startup vector-space check; read by
    :func:`embed_config_mismatch`. Empty means the collection metadata does not
    say, which is the common case — the check then compares against the served
    model alone.
    """
    global _recorded_models
    with _recorded_models_lock:
        _recorded_models = tuple(sorted({m for m in models if m}))


def embed_config_mismatch() -> dict[str, Any] | None:
    """``None`` when EMBEDDING_MODEL, the served model and the stored vector
    space name one model; otherwise the values that conflict.

    The effective embed model is :func:`serving_embedding_model`: with
    ``EMBEDDINGS_PROVIDER=quenchforge`` the daemon's ``QUENCHFORGE_EMBED_MODEL``,
    else ``EMBEDDING_MODEL``. This reports every other value that disagrees
    with it. Models are compared by normalised identity, so an HF org prefix
    does not trip it.

    The stored side is what the collections record (``embedding_model`` in
    their metadata). When none do, ``compared_against`` says the served model
    stood in for it.
    """
    configured = config.EMBEDDING_MODEL
    effective = serving_embedding_model()
    with _recorded_models_lock:
        recorded = list(_recorded_models)

    conflicts: list[str] = []
    if not _same_vector_space(configured, effective):
        conflicts.append(
            f"EMBEDDING_MODEL {configured!r} is not the served embed model {effective!r}",
        )
    for model in recorded:
        if not _same_vector_space(model, effective):
            conflicts.append(
                f"stored collections record {model!r}, not the served embed model {effective!r}",
            )
        elif not _same_vector_space(model, configured):
            conflicts.append(
                f"stored collections record {model!r}, not EMBEDDING_MODEL {configured!r}",
            )
    if not conflicts:
        return None
    return {
        "embedding_model": configured,
        "served_model": effective,
        "stored_models": recorded,
        "compared_against": "stored_collections" if recorded else "served_model",
        "conflicts": conflicts,
    }


def _serving_identity() -> tuple[str, str, str]:
    """``(leg, model, locator)`` — the inputs that decide which artifact serves.

    ``leg`` is ``"server"`` when the local model server (EMBEDDINGS_PROVIDER=
    quenchforge, whichever binary answers on that port) produces the vectors,
    ``"store"`` when the ChromaDB server embeds with its own default model, and
    ``"onnx"`` for the in-process ONNX pin and the sidecar, which load the
    same model identity. ``locator`` is the server URL or the HF cache dir —
    the place the artifact is read from. This tuple is the cache key for
    :func:`serving_embedding_version`, so a change in any of the three is
    what invalidates a remembered version.
    """
    try:
        from utils.quenchforge_client import (
            _get_quenchforge_url,
            is_embeddings_provider_quenchforge,
        )
        if is_embeddings_provider_quenchforge():
            qf_model = _quenchforge_embed_model()
            if qf_model:
                return "server", qf_model, _get_quenchforge_url()
    except Exception as exc:  # noqa: BLE001 — provenance probe is best-effort
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("core.utils.embeddings.serving_model_probe", exc)
    model = config.EMBEDDING_MODEL
    if model == _SERVER_DEFAULT_MODEL:
        return "store", model, ""
    return "onnx", model, config.EMBEDDING_MODEL_CACHE_DIR or ""


def serving_embedding_model() -> str:
    """The model identity that will actually produce vectors right now.

    ``config.EMBEDDING_MODEL`` names the in-process ONNX pin, which is NOT the
    producer when ``EMBEDDINGS_PROVIDER=quenchforge`` — the daemon's
    ``QUENCHFORGE_EMBED_MODEL`` is. Every provenance surface must read this
    rather than the local pin.
    """
    return _serving_identity()[1]


_UNKNOWN_ARTIFACT = "unknown"
_VERSION_PROBE_TIMEOUT_S = 1.0
_serving_version_cache: dict[tuple[str, str, str], str] = {}
_serving_version_lock = threading.Lock()
_weights_sha256_cached: str | None = None


def _served_model_digest(base_url: str, model: str) -> str | None:
    """The digest the Ollama-API server reports for *model* in ``/api/tags``."""
    resp = httpx.get(f"{base_url}/api/tags", timeout=_VERSION_PROBE_TIMEOUT_S)
    if resp.status_code != HTTPStatus.OK:
        return None
    for entry in resp.json().get("models", []):
        name = str(entry.get("name", ""))
        if name == model or name.split(":", 1)[0] == model:
            digest = entry.get("digest")
            return digest if isinstance(digest, str) and digest else None
    return None


def _weights_sha256() -> str | None:
    """sha256 of the pinned weight file, computed once per process and cached.
    ``None`` (not cached) when the file cannot be read."""
    global _weights_sha256_cached
    with _serving_version_lock:
        if _weights_sha256_cached is not None:
            return _weights_sha256_cached
    path = Path(getattr(config, "EMBEDDING_WEIGHTS_PATH", "") or "")
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
    except OSError as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("core.utils.embeddings.weights_sha256", exc)
        return None
    digest = h.hexdigest()
    with _serving_version_lock:
        _weights_sha256_cached = digest
    return digest


def _server_artifact(base_url: str, model: str) -> str | None:
    """What the local model server says it is: ``cerid-mlx-<rev>`` for the
    MLX server, the model digest (else ``quenchforge-<version>``) for
    Quenchforge, the reported version for anything else. ``None`` when the
    server cannot be reached or reports nothing."""
    from utils.local_model_server import identify_local_server

    try:
        name, version = identify_local_server(base_url)
        pinned = _same_vector_space(model, PINNED_EMBED_MODEL)
        if name == "Quenchforge" or pinned:
            try:
                digest = _served_model_digest(base_url, model)
            except Exception:  # noqa: BLE001 — a server without /api/tags exposes no digest
                digest = None
            if digest:
                return digest
            if pinned:
                # No digest from the server: the artifact is the weight file.
                return _weights_sha256()
        if name == "Quenchforge":
            return f"quenchforge-{version}" if version else None
        return version or None
    except Exception as exc:  # noqa: BLE001 — a down server is "unknown", not a crash
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("core.utils.embeddings.serving_version_probe", exc)
        return None


def _onnx_artifact(model: str, cache_dir: str | None) -> str | None:
    """The HF revision the in-process leg loads: the pin when there is one,
    else the snapshot commit already in the local cache. Never downloads."""
    pinned = _PINNED_REVISIONS.get(model)
    if pinned:
        return pinned
    from huggingface_hub import try_to_load_from_cache

    path = try_to_load_from_cache(model, config.EMBEDDING_ONNX_FILENAME, cache_dir=cache_dir)
    if not isinstance(path, str):
        return None
    parts = Path(path).parts
    if "snapshots" not in parts:
        return None
    return parts[parts.index("snapshots") + 1]


def serving_embedding_version() -> str:
    """The serving ARTIFACT behind every vector written right now.

    Contract for the ``embedding_model_version`` chunk stamp (ruling D13-A):
    it names what produced the vector precisely enough that a different
    artifact gets a different value, so a re-embed can key on it. It is never
    a config string — ``EMBEDDING_MODEL_VERSION`` defaulted to the ONNX model
    name whatever leg served, which is how ~700 nomic-produced chunks on the
    personal stack came to say Snowflake.

    * local model server (``EMBEDDINGS_PROVIDER=quenchforge``) —
      ``<served model>@<server artifact>``: the MLX server's ``/api/version``
      (``cerid-mlx-<rev>``); for Quenchforge the model's digest from
      ``/api/tags`` when exposed, else ``quenchforge-<version>``.
    * in-process ONNX and the sidecar (same model identity) —
      ``<model>@<HF revision>``: the pinned commit, else the cached snapshot's.
    * store-side embedding (ChromaDB's default model) — the model id alone;
      the store's artifact is opaque from here.

    ``<model>@unknown`` means the artifact could not be read (server down,
    model not yet downloaded); that answer is NOT cached, so the next call
    probes again. Known answers are cached per process, keyed by the same
    serving identity :func:`serving_embedding_model` resolves, so a provider,
    model, or URL change invalidates on the next call.
    """
    leg, model, locator = _serving_identity()
    if leg == "store":
        return model
    key = (leg, model, locator)
    with _serving_version_lock:
        cached = _serving_version_cache.get(key)
    if cached is not None:
        return cached
    if leg == "server":
        artifact = _server_artifact(locator, model)
    else:
        artifact = _onnx_artifact(model, locator or None)
    if artifact is None:
        return f"{model}@{_UNKNOWN_ARTIFACT}"
    version = f"{model}@{artifact}"
    with _serving_version_lock:
        _serving_version_cache[key] = version
    return version


def _reset_serving_version_cache_for_testing() -> None:
    global _weights_sha256_cached
    with _serving_version_lock:
        _serving_version_cache.clear()
        _weights_sha256_cached = None


_REV_ARTIFACT_PREFIX = "cerid-mlx-"


def embedding_version_is_current(stored: str | None, target: str) -> bool:
    """True when a chunk stamped *stored* needs no re-embed under *target*.

    Equal versions are current. A ``cerid-mlx-<rev>`` artifact names the server
    build, not the weights, so a difference confined to that half (same model,
    one or both sides a server revision) does not select the row; a different
    weight digest does.
    """
    if not stored:
        return False
    if stored == target:
        return True
    s_model, _, s_art = stored.partition("@")
    t_model, _, t_art = target.partition("@")
    if not _same_vector_space(s_model, t_model):
        return False
    return s_art.startswith(_REV_ARTIFACT_PREFIX) or t_art.startswith(_REV_ARTIFACT_PREFIX)


class EmbedderRefused(RuntimeError):
    """A chunk write was refused: the serving embedder is not the pinned one."""


def _assert_vector_width(vectors: Any = None) -> None:
    """Raise ``EmbedderRefused`` unless every vector is ``PINNED_EMBED_DIM`` wide."""
    for i, vec in enumerate(vectors if vectors is not None else ()):
        if len(vec) != PINNED_EMBED_DIM:
            raise EmbedderRefused(
                f"chunk write refused: vector {i} is {len(vec)} wide, not {PINNED_EMBED_DIM}",
            )


def assert_chunk_write_allowed(vectors: Any = None) -> None:
    """Refuse a chunk write unless the serving model is the pinned embedder and
    every supplied vector is ``PINNED_EMBED_DIM`` wide. Raises before anything
    is written. The model id is checked, not just the width: Snowflake arctic is
    768 wide too and a different space."""
    served = serving_embedding_model()
    if not _same_vector_space(served, PINNED_EMBED_MODEL):
        raise EmbedderRefused(
            f"chunk write refused: serving embedder {served!r} is not {PINNED_EMBED_MODEL!r}",
        )
    _assert_vector_width(vectors)


def embedding_stamp(domain: str) -> dict[str, str]:
    """Return the ``{embedding_model, embedding_model_version}`` stamp for
    a chunk about to be written to ``domain``.

    Single source of truth for chunk-metadata version stamping (Phase 4.4)
    — every chunk-write path (ingest, re-embed) merges this into its
    per-chunk metadata so a future embedding-model swap can identify which
    chunks were computed under which model without inferring it from
    vector geometry. ``embedding_model`` is the model that will actually
    serve (:func:`serving_embedding_model`) and ``embedding_model_version``
    the artifact serving it (:func:`serving_embedding_version`); both
    describe what is about to happen, not what a config string claims.

    Chunks written before this stamp existed simply lack these two keys —
    that is treated as "unversioned legacy data" everywhere it's read, not
    filtered out or specially privileged. Absence is expected, not an error.
    """
    return {
        "embedding_model": serving_embedding_model(),
        "embedding_model_version": serving_embedding_version(),
    }


def get_embedding_dim() -> int:
    """Return the output dimensionality of the configured embedder.

    - Matryoshka models with ``EMBEDDING_DIMENSIONS > 0`` return that value.
    - Server-default model returns 384 (all-MiniLM-L6-v2).
    - Client-side ONNX models return the loaded model's output dim (forces
      a model load on first call if it has not happened yet).

    Raises ``RuntimeError`` if the dim cannot be inferred (e.g. the ONNX
    output shape has a symbolic last dimension).
    """
    # Matryoshka truncation wins — it's the final dim ChromaDB will see.
    if config.EMBEDDING_DIMENSIONS and config.EMBEDDING_DIMENSIONS > 0:
        return int(config.EMBEDDING_DIMENSIONS)

    if config.EMBEDDING_MODEL == _SERVER_DEFAULT_MODEL:
        return _SERVER_DEFAULT_DIM

    ef = get_embedding_function()
    if ef is None:
        return _SERVER_DEFAULT_DIM

    # Force model load so _output_dim() has a session to inspect.
    ef._load()
    dim = ef._output_dim()
    if not isinstance(dim, int) or dim <= 0:
        raise RuntimeError(
            f"Could not infer embedding dim for model {config.EMBEDDING_MODEL!r} "
            f"(got: {dim!r}). Set EMBEDDING_DIMENSIONS explicitly."
        )
    return dim


def _reset_singleton_for_testing() -> None:
    """Reset the module-level singleton. Tests only — never call in production."""
    global _embedding_fn
    with _ef_lock:
        _embedding_fn = None
