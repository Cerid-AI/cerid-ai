#!/usr/bin/env python3
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Rewrite every Chroma collection with nomic's document prefix.

Each stored chunk is embedded from ``search_document: `` plus the text the
vector-space probe uses (the space-check candidate, not the source header).
The vectors are written explicitly. Chroma does not re-embed the stored
document, and this does not re-chunk. ``NOMIC_EMBED_PREFIX`` stays off; turn
it on only after Anneal's indexes are rewritten too.

Loopback only. The status file holds counts and widths, never chunk text or ids.

    .venv/bin/python scripts/reembed_nomic_prefix.py --status backups/reembed-nomic-prefix.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src" / "mcp"))

os.environ.setdefault("EMBEDDINGS_PROVIDER", "quenchforge")
os.environ.setdefault("QUENCHFORGE_EMBED_MODEL", "nomic-embed-text-v1.5")

from app.startup.invariants import texts_for_space_check  # noqa: E402
from core.utils.embeddings import (  # noqa: E402
    PINNED_EMBED_DIM,
    PINNED_EMBED_MODEL,
    assert_chunk_write_allowed,
)

DOC_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_PAGE = 256
_BATCH = 64
_TIMEOUT_S = 120.0


def _loopback(url: str) -> str:
    host = urlparse(url if "://" in url else f"http://{url}").hostname or ""
    if host not in _LOOPBACK:
        raise SystemExit(f"refusing non-loopback host {host!r}")
    return url.rstrip("/")


def _passage(document: Any, metadata: Any) -> str | None:
    if not isinstance(document, str) or not document.strip():
        return None
    candidate = texts_for_space_check(document, metadata).candidates[0]
    if not isinstance(candidate, str) or not candidate.strip():
        return None
    if candidate.startswith(QUERY_PREFIX) or candidate.startswith(DOC_PREFIX):
        return candidate
    return DOC_PREFIX + candidate


def _embed_once(url: str, model: str, texts: list[str]) -> list[list[float]]:
    req = urllib.request.Request(  # noqa: S310 — loopback checked by caller
        f"{url}/v1/embeddings",
        data=json.dumps({"model": model, "input": texts}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:  # noqa: S310
        body = json.loads(resp.read())
    reported = str(body.get("model", model))
    bare = reported.strip().rsplit("/", 1)[-1].lower().removesuffix(":latest")
    if bare != PINNED_EMBED_MODEL:
        raise SystemExit(f"embedder reported {reported!r}, not {PINNED_EMBED_MODEL}")
    items = sorted(body.get("data") or [], key=lambda row: row.get("index", 0))
    vectors = [list(item.get("embedding") or []) for item in items]
    if len(vectors) != len(texts):
        raise SystemExit(f"embedder returned {len(vectors)} vectors for {len(texts)} texts")
    assert_chunk_write_allowed(vectors)
    return vectors


def _embed(url: str, model: str, texts: list[str]) -> list[list[float]]:
    """Retry a busy or briefly unreachable embedder. A wrong model or width is not retried."""
    delay = 2.0
    last = "unavailable"
    for _attempt in range(6):
        try:
            return _embed_once(url, model, texts)
        except urllib.error.HTTPError as exc:
            if exc.code not in {429, 503}:
                raise SystemExit(f"embedder HTTP {exc.code}") from None
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            last = "unreachable"
        time.sleep(delay)
        delay = min(delay * 2, 30.0)
    raise SystemExit(f"embedder {last} after retries")


def _rewrite(chroma: Any, embed_url: str, model: str) -> dict[str, Any]:
    collections: dict[str, dict[str, int]] = {}
    for col in chroma.list_collections():
        name = getattr(col, "name", str(col))
        coll = chroma.get_collection(name=name)
        updated = skipped = 0
        offset = 0
        while True:
            page = coll.get(limit=_PAGE, offset=offset, include=["documents", "metadatas"])
            ids = list(page.get("ids") or [])
            if not ids:
                break
            docs = list(page.get("documents") or [])
            metas = list(page.get("metadatas") or [])
            todo_ids: list[str] = []
            todo_texts: list[str] = []
            for i, cid in enumerate(ids):
                doc = docs[i] if i < len(docs) else None
                meta = metas[i] if i < len(metas) else None
                try:
                    text = _passage(doc, meta)
                except Exception as exc:  # noqa: BLE001 — abort without the chunk text
                    raise SystemExit(f"{name}: passage selection failed ({type(exc).__name__})") from None
                if text is None:
                    skipped += 1
                    continue
                todo_ids.append(cid)
                todo_texts.append(text)
            for start in range(0, len(todo_ids), _BATCH):
                batch_ids = todo_ids[start : start + _BATCH]
                vectors = _embed(embed_url, model, todo_texts[start : start + _BATCH])
                coll.update(ids=batch_ids, embeddings=vectors)
                updated += len(batch_ids)
            offset += len(ids)
            print(f"{name}: updated {updated} skipped {skipped}", flush=True)
        collections[name] = {"updated": updated, "skipped": skipped}
    return {
        "ok": True,
        "model": model,
        "dimension": PINNED_EMBED_DIM,
        "collections": collections,
        "updated": sum(row["updated"] for row in collections.values()),
        "skipped": sum(row["skipped"] for row in collections.values()),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", required=True)
    args = ap.parse_args(argv)
    if os.environ.get("NOMIC_EMBED_PREFIX", "").strip().lower() in {"1", "true", "yes", "on"}:
        raise SystemExit("NOMIC_EMBED_PREFIX is already on; leave it off until both stores are rewritten")

    chroma_url = _loopback(f"http://127.0.0.1:{os.environ.get('CERID_PORT_CHROMA') or '8001'}")
    embed_url = _loopback("http://127.0.0.1:11434")
    model = os.environ.get("QUENCHFORGE_EMBED_MODEL") or PINNED_EMBED_MODEL

    import chromadb
    from chromadb.config import Settings as ChromaSettings

    parsed = urlparse(chroma_url)
    chroma = chromadb.HttpClient(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 8001,
        settings=ChromaSettings(anonymized_telemetry=False),
    )
    status = _rewrite(chroma, embed_url, model)
    Path(args.status).parent.mkdir(parents=True, exist_ok=True)
    Path(args.status).write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
    print(f"ok=True updated={status['updated']} skipped={status['skipped']} collections={len(status['collections'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
