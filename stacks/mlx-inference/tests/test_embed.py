# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""nomic_bert in micro-batches gives the vectors one evaluation gave, to the byte.

A tiny randomly initialised nomic-bert runs everywhere MLX does. On a host with
the real GGUF, the same comparison runs on it and against the reference
vectors check.py uses.
"""

from __future__ import annotations

import json
import math
import random
import struct
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("mlx")

STACK = Path(__file__).resolve().parent.parent
LETTERS = "abcdefghijklmnopqrstuvwxyz"
PUNCT = ".,!?"


def tiny_embedder(max_tokens=48, seed=3):
    import mlx.core as mx
    from nomic_bert import NomicBertEmbedder

    specials = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]"]
    tokens = [*specials, *("▁" + c for c in LETTERS + PUNCT), *LETTERS, "▁the", "▁cat", "at", "he"]
    n_embd, n_head, n_ff, n_layer = 64, 4, 128, 2
    mx.random.seed(seed)

    def quantized(name, rows, cols):
        q, scales, biases = mx.quantize(mx.random.normal((rows, cols)) * 0.05, group_size=32, bits=8)
        return {f"{name}.weight": q, f"{name}.scales": scales, f"{name}.biases": biases}

    def norm(name):
        return {f"{name}.weight": 1 + 0.1 * mx.random.normal((n_embd,)), f"{name}.bias": 0.1 * mx.random.normal((n_embd,))}

    w = {**quantized("token_embd", len(tokens), n_embd), "token_types.weight": 0.05 * mx.random.normal((2, n_embd)), **norm("token_embd_norm")}
    for i in range(n_layer):
        p = f"blk.{i}"
        w |= quantized(f"{p}.attn_qkv", 3 * n_embd, n_embd) | quantized(f"{p}.attn_output", n_embd, n_embd)
        w |= quantized(f"{p}.ffn_up", n_ff, n_embd) | quantized(f"{p}.ffn_gate", n_ff, n_embd)
        w |= quantized(f"{p}.ffn_down", n_embd, n_ff) | norm(f"{p}.attn_output_norm") | norm(f"{p}.layer_output_norm")
    mx.eval(w)

    e = NomicBertEmbedder.__new__(NomicBertEmbedder)
    e.w, e.pooling, e.max_tokens = w, "cls", max_tokens
    e.n_layer, e.n_head, e.n_embd, e.eps, e.rope_base = n_layer, n_head, n_embd, 1e-12, 1000.0
    e.vocab = {t.encode(): i for i, t in enumerate(tokens)}
    e.max_len = max(len(t.encode()) for t in tokens)
    e.special = {t: i for i, t in enumerate(specials)}
    e.cls, e.sep, e.unk = 2, 3, 1
    e.head_dim = n_embd // n_head
    return e


def texts(n=40, seed=11):
    rng = random.Random(seed)
    words = ["the", "cat", "sat", "on", "a", "mat", "zq", "hat", "Été", "!", "?", "[MASK]", "x" * 30]
    # Lengths from one word to past the context, so some are truncated.
    return [" ".join(rng.choice(words) for _ in range(rng.randint(1, 60))) for _ in range(n)]


def unbatched(e, items, truncate=True):
    """The embed loop before micro-batching: every text built lazily, one evaluation."""
    import mlx.core as mx

    vectors, total = [], 0
    for text in items:
        ids = e.tokenize(text)
        if len(ids) > e.max_tokens:
            if not truncate:
                raise ValueError("over the context")
            ids = ids[: e.max_tokens - 1] + [e.sep]
        total += len(ids)
        vectors.append(e._forward(ids))
    mx.eval(vectors)
    return [v.tolist() for v in vectors], total


def as_bytes(vectors):
    return b"".join(struct.pack(f"<{len(v)}f", *v) for v in vectors)


@pytest.mark.parametrize("batch", [1, 3, 16, 64])
def test_micro_batches_give_the_unbatched_vectors_byte_for_byte(batch):
    e = tiny_embedder()
    items = texts()
    assert max(len(e.tokenize(t)) for t in items) > e.max_tokens  # some are truncated
    want, want_tokens = unbatched(e, items)
    assert len({tuple(v) for v in want}) > 30
    got, got_tokens = e.embed(items, batch=batch)
    assert got_tokens == want_tokens
    assert as_bytes(got) == as_bytes(want)


def test_ids_and_embed_ids_are_the_pieces_embed_uses():
    e = tiny_embedder()
    items = texts(5)
    ids = [e.ids(t) for t in items]
    assert all(len(i) <= e.max_tokens and i[0] == e.cls and i[-1] == e.sep for i in ids)
    assert as_bytes(e.embed_ids(ids)) == as_bytes(e.embed(items)[0])


def test_truncate_false_still_refuses_a_long_text():
    e = tiny_embedder(max_tokens=8)
    with pytest.raises(ValueError, match="over the 8-token context"):
        e.ids("the cat sat on the mat and the hat", truncate=False)


def _gguf() -> Path | None:
    models = STACK / "models.json"
    if not models.exists():  # this host's catalog; the public tree has none
        return None
    catalog = json.loads(models.read_text())
    row = catalog["models"].get("nomic-embed-text-v1.5")
    path = Path(row["path"]).expanduser() if row else None
    return path if path and path.is_file() else None


@pytest.mark.skipif(_gguf() is None, reason="needs this host's nomic-embed-text-v1.5 GGUF")
def test_real_gguf_matches_the_unbatched_path_and_the_reference():
    from nomic_bert import NomicBertEmbedder

    e = NomicBertEmbedder(_gguf())
    reference = json.loads((STACK / "reference" / "nomic-embed-text-v1.5-cls.json").read_text())["items"]
    source = (STACK / "serve.py").read_text()
    items = [r["text"] for r in reference] + [source[i * 997 : (i + 1) * 997 + 13 * i] for i in range(30)]
    want, _ = unbatched(e, items)
    got, _ = e.embed(items, batch=16)
    assert as_bytes(got) == as_bytes(want)

    def cos(a, b):
        return sum(x * y for x, y in zip(a, b)) / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))

    assert min(cos(r["embedding"], v) for r, v in zip(reference, got)) >= 0.999
