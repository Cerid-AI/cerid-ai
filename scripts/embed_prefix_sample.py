#!/usr/bin/env python3
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""KB.2 prefix sample — does nomic-embed-text-v1.5's trained prefix pair beat bare text?

Reads a seeded random sample of chunk texts already stored in the local Chroma
(every collection, stamped or not), embeds each bare and with ``search_document: ``,
embeds one fixed question bare and with ``search_query: ``, and scores:

* PP — prefixed question vs prefixed passage
* BB — bare question vs bare passage
* PB — prefixed question vs bare passage

Verdict, in code only: WIN iff mean PP > mean BB AND mean PB < mean PP AND the
fraction of chunks with PP > BB is at least 0.5; anything else is LOSE. A wrong
vector width or a server not reporting nomic-embed-text-v1.5 gives ok=false,
verdict "invalid".

Read-only: it never writes Chroma, never re-embeds, never sets a flag. The status
file carries counts, statistics and chunk ids, never chunk or question text.

Endpoints (loopback only; any other host is refused):
    Chroma     CHROMA_URL (default http://127.0.0.1:$CERID_PORT_CHROMA or 8001), read via chromadb.HttpClient
    Embeddings POST {QUENCHFORGE_URL or OLLAMA_URL or http://127.0.0.1:11434}/v1/embeddings
               payload {"model": QUENCHFORGE_EMBED_MODEL or nomic-embed-text-v1.5, "input": [...]}

Usage:
    .venv/bin/python scripts/embed_prefix_sample.py --status /path/status.json
    (or set EMBED_PREFIX_SAMPLE_STATUS)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
import sys
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlparse

EXPECTED_MODEL = "nomic-embed-text-v1.5"
EXPECTED_DIM = 768
DOC_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "
DEFAULT_QUESTION = "What are the main points described in this document?"
DEFAULT_SAMPLE = 200
DEFAULT_SEED = 20261211
DEFAULT_CHROMA_PORT = "8001"  # docker-compose publishes 127.0.0.1:${CERID_PORT_CHROMA:-8001}
DEFAULT_EMBED_URL = "http://127.0.0.1:11434"
STATUS_ENV = "EMBED_PREFIX_SAMPLE_STATUS"
WIN_FRACTION = 0.5
_BATCH = 16
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_TIMEOUT_S = 120.0


class InvalidRun(Exception):
    """The measurement itself cannot be trusted (wrong model or width)."""


# ---------------------------------------------------------------------------
# Pure scoring
# ---------------------------------------------------------------------------


def normalise_model(name: str) -> str:
    return str(name).strip().rsplit("/", 1)[-1].lower().removesuffix(":latest")


def validate(model: str, vectors: Sequence[Sequence[float]]) -> str | None:
    """``None`` when the run is valid, else the reason it is invalid."""
    if normalise_model(model) != EXPECTED_MODEL:
        return "model"
    if not vectors or any(len(v) != EXPECTED_DIM for v in vectors):
        return "dimension"
    return None


def default_chroma_url() -> str:
    """Host-side URL of Cerid's Chroma (compose publishes it on loopback)."""
    port = os.environ.get("CERID_PORT_CHROMA") or DEFAULT_CHROMA_PORT
    return f"http://127.0.0.1:{port}"


def observed_dimension(vectors: Sequence[Sequence[float]]) -> int | None:
    """The vector width when every vector agrees, else ``None``."""
    widths = {len(v) for v in vectors}
    return widths.pop() if len(widths) == 1 else None


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def score_chunks(
    q_bare: Sequence[float],
    q_prefixed: Sequence[float],
    d_bare: Sequence[Sequence[float]],
    d_prefixed: Sequence[Sequence[float]],
) -> dict[str, list[float]]:
    return {
        "pp": [cosine(q_prefixed, d) for d in d_prefixed],
        "bb": [cosine(q_bare, d) for d in d_bare],
        "pb": [cosine(q_prefixed, d) for d in d_bare],
    }


def summarise(scores: dict[str, list[float]]) -> dict[str, Any]:
    pp, bb, pb = scores["pp"], scores["bb"], scores["pb"]
    n = len(pp)
    return {
        "mean": {k: statistics.fmean(v) for k, v in scores.items()},
        "median": {k: statistics.median(v) for k, v in scores.items()},
        "fraction_pp_gt_bb": sum(p > b for p, b in zip(pp, bb, strict=True)) / n,
        "fraction_pb_lt_pp": sum(x < p for x, p in zip(pb, pp, strict=True)) / n,
    }


def verdict(summary: dict[str, Any]) -> str:
    mean = summary["mean"]
    win = (
        mean["pp"] > mean["bb"]
        and mean["pb"] < mean["pp"]
        and summary["fraction_pp_gt_bb"] >= WIN_FRACTION
    )
    return "WIN" if win else "LOSE"


def evaluate(
    model: str,
    q_bare: Sequence[float],
    q_prefixed: Sequence[float],
    d_bare: Sequence[Sequence[float]],
    d_prefixed: Sequence[Sequence[float]],
) -> dict[str, Any]:
    """Validate, score and judge. Always returns a status-shaped dict."""
    all_vectors = [q_bare, q_prefixed, *d_bare, *d_prefixed]
    bad = validate(model, all_vectors)
    if bad is not None or len(d_bare) != len(d_prefixed) or not d_bare:
        return {"ok": False, "verdict": "invalid", "invalid_reason": bad or "count"}
    summary = summarise(score_chunks(q_bare, q_prefixed, d_bare, d_prefixed))
    return {"ok": True, "verdict": verdict(summary), **summary}


# ---------------------------------------------------------------------------
# I/O (loopback only)
# ---------------------------------------------------------------------------


def _require_loopback(url: str) -> str:
    host = urlparse(url if "://" in url else f"http://{url}").hostname or ""
    if host not in _LOOPBACK:
        raise InvalidRun(f"refusing non-loopback host {host!r}")
    return url.rstrip("/")


def embed(base_url: str, model: str, texts: list[str]) -> tuple[str, list[list[float]]]:
    """POST /v1/embeddings; return (model the server reports, vectors in order)."""
    req = urllib.request.Request(  # noqa: S310 — loopback checked by caller
        f"{base_url}/v1/embeddings",
        data=json.dumps({"model": model, "input": texts}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:  # noqa: S310
        body = json.loads(resp.read())
    items = sorted(body.get("data") or [], key=lambda x: x.get("index", 0))
    return str(body.get("model", "")), [list(i.get("embedding", [])) for i in items]


def sample_chunks(chroma: Any, n: int, seed: int) -> list[tuple[str, str, str]]:
    """Seeded sample of ``(collection, id, text)``; no metadata filter at all."""
    pool: list[tuple[str, str]] = []
    for col in chroma.list_collections():
        name = getattr(col, "name", str(col))
        coll = chroma.get_collection(name=name)
        offset = 0
        while True:
            page = coll.get(limit=5000, offset=offset, include=[])
            ids = page.get("ids") or []
            if not ids:
                break
            pool.extend((name, i) for i in ids)
            offset += len(ids)
    pool.sort()
    picked = random.Random(seed).sample(pool, min(n, len(pool)))
    by_col: dict[str, list[str]] = {}
    for name, cid in picked:
        by_col.setdefault(name, []).append(cid)
    text: dict[tuple[str, str], str] = {}
    for name, ids in by_col.items():
        coll = chroma.get_collection(name=name)
        got = coll.get(ids=ids, include=["documents"])
        for cid, doc in zip(got.get("ids") or [], got.get("documents") or [], strict=False):
            if isinstance(doc, str) and doc.strip():
                text[(name, cid)] = doc
    return [(n_, i_, text[(n_, i_)]) for n_, i_ in picked if (n_, i_) in text]


def _embed_all(
    embedder: Callable[[list[str]], tuple[str, list[list[float]]]], texts: list[str],
) -> tuple[set[str], list[list[float]]]:
    models: set[str] = set()
    out: list[list[float]] = []
    for i in range(0, len(texts), _BATCH):
        model, vecs = embedder(texts[i : i + _BATCH])
        models.add(model)
        out.extend(vecs)
    return models, out


def run(
    chunks: list[tuple[str, str, str]],
    question: str,
    embedder: Callable[[list[str]], tuple[str, list[list[float]]]],
) -> dict[str, Any]:
    texts = [t for _, _, t in chunks]
    m1, d_bare = _embed_all(embedder, texts)
    m2, d_pref = _embed_all(embedder, [DOC_PREFIX + t for t in texts])
    m3, q = _embed_all(embedder, [question, QUERY_PREFIX + question])
    models = m1 | m2 | m3
    model = next(iter(models)) if len(models) == 1 else "|".join(sorted(models))
    dimension = observed_dimension([*q, *d_bare, *d_pref])
    if len(q) != 2:
        return {
            "ok": False, "verdict": "invalid", "invalid_reason": "count",
            "model": model, "dimension": dimension,
        }
    result = evaluate(model, q[0], q[1], d_bare, d_pref)
    result["model"] = model
    result["dimension"] = dimension
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", default=os.environ.get(STATUS_ENV, ""))
    ap.add_argument("--sample", type=int, default=DEFAULT_SAMPLE)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--question", default=DEFAULT_QUESTION)
    args = ap.parse_args(argv)
    if not args.status:
        ap.error(f"--status or {STATUS_ENV} is required")

    chroma_url = _require_loopback(os.environ.get("CHROMA_URL") or default_chroma_url())
    embed_url = _require_loopback(
        os.environ.get("QUENCHFORGE_URL") or os.environ.get("OLLAMA_URL") or DEFAULT_EMBED_URL,
    )
    served = os.environ.get("QUENCHFORGE_EMBED_MODEL") or EXPECTED_MODEL

    import chromadb
    from chromadb.config import Settings as ChromaSettings

    parsed = urlparse(chroma_url if "://" in chroma_url else f"http://{chroma_url}")
    chroma = chromadb.HttpClient(
        host=parsed.hostname or "127.0.0.1", port=parsed.port or 8000,
        settings=ChromaSettings(anonymized_telemetry=False),
    )
    chunks = sample_chunks(chroma, args.sample, args.seed)
    result = run(chunks, args.question, lambda t: embed(embed_url, served, t))
    status = {
        **result,
        "count": len(chunks),
        "requested": args.sample,
        "expected_dimension": EXPECTED_DIM,
        "expected_model": EXPECTED_MODEL,
        "seed": args.seed,
        "chunk_ids": [f"{c}:{i}" for c, i, _ in chunks],
    }
    with open(args.status, "w", encoding="utf-8") as fh:
        json.dump(status, fh, indent=2, sort_keys=True)
    print(f"verdict={status['verdict']} ok={status['ok']} count={status['count']}")
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
