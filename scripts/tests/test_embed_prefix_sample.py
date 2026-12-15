# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""scripts/embed_prefix_sample.py — pure scoring and verdict, fixed vectors."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "embed_prefix_sample.py"
_SPEC = importlib.util.spec_from_file_location("embed_prefix_sample", _PATH)
assert _SPEC and _SPEC.loader
eps = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(eps)

D = eps.EXPECTED_DIM
MODEL = eps.EXPECTED_MODEL


def vec(x: float, y: float) -> list[float]:
    v = [0.0] * D
    v[0], v[1] = x, y
    return v


Q_BARE = vec(1.0, 0.0)
Q_PREF = vec(1.0, 0.0)


def test_cosine_basics():
    assert eps.cosine(vec(1, 0), vec(1, 0)) == pytest.approx(1.0)
    assert eps.cosine(vec(1, 0), vec(0, 1)) == pytest.approx(0.0)
    assert eps.cosine(vec(0, 0), vec(1, 0)) == 0.0


def test_invalid_model():
    r = eps.evaluate("some-other-model", Q_BARE, Q_PREF, [vec(1, 0)], [vec(1, 0)])
    assert r["ok"] is False and r["verdict"] == "invalid"


def test_invalid_dimension():
    r = eps.evaluate(MODEL, Q_BARE, Q_PREF, [[1.0, 0.0]], [vec(1, 0)])
    assert r["ok"] is False and r["verdict"] == "invalid"


def test_model_id_normalised():
    assert eps.validate("nomic-ai/Nomic-Embed-Text-v1.5:latest", [vec(1, 0)]) is None


def test_win():
    # prefixed passages sit on the prefixed question; bare passages are off-axis.
    d_bare = [vec(1, 1), vec(1, 2)]
    d_pref = [vec(1, 0.1), vec(1, 0.2)]
    r = eps.evaluate(MODEL, Q_BARE, Q_PREF, d_bare, d_pref)
    assert r["ok"] is True and r["verdict"] == "WIN"
    assert r["fraction_pp_gt_bb"] == 1.0
    assert r["mean"]["pp"] > r["mean"]["bb"]


def test_lose():
    d_bare = [vec(1, 0.1), vec(1, 0.2)]
    d_pref = [vec(1, 1), vec(1, 2)]
    r = eps.evaluate(MODEL, Q_BARE, Q_PREF, d_bare, d_pref)
    assert r["ok"] is True and r["verdict"] == "LOSE"


def test_tie_is_lose():
    d = [vec(1, 1), vec(1, 2)]
    r = eps.evaluate(MODEL, Q_BARE, Q_PREF, d, d)
    assert r["ok"] is True and r["verdict"] == "LOSE"
    assert r["fraction_pp_gt_bb"] == 0.0


def test_verdict_needs_all_three_conditions():
    base = {"mean": {"pp": 0.6, "bb": 0.5, "pb": 0.4}, "fraction_pp_gt_bb": 0.5}
    assert eps.verdict(base) == "WIN"
    assert eps.verdict({**base, "fraction_pp_gt_bb": 0.49}) == "LOSE"
    assert eps.verdict({**base, "mean": {"pp": 0.6, "bb": 0.5, "pb": 0.6}}) == "LOSE"
    assert eps.verdict({**base, "mean": {"pp": 0.5, "bb": 0.5, "pb": 0.4}}) == "LOSE"


def test_run_flags_mixed_models_invalid():
    calls = iter([MODEL, "other"])

    def embedder(texts):
        return next(calls, MODEL), [vec(1, 0) for _ in texts]

    r = eps.run([("c", "1", "t")], "q", embedder)
    assert r["ok"] is False and r["verdict"] == "invalid"


def test_status_has_no_text(tmp_path, monkeypatch):
    class Coll:
        def __init__(self):
            self.docs = {"a": "SECRET passage one", "b": "SECRET passage two"}

        def get(self, ids=None, limit=None, offset=0, include=None):
            keys = list(self.docs) if ids is None else ids
            if ids is None:
                keys = keys[offset : offset + (limit or 10)]
            return {"ids": keys, "documents": [self.docs[k] for k in keys]}

    class Client:
        def list_collections(self):
            return [type("C", (), {"name": "col"})()]

        def get_collection(self, name):
            return Coll()

    class FakeChroma:
        @staticmethod
        def HttpClient(**kw):  # noqa: N802
            return Client()

    import sys
    import types

    mod = types.ModuleType("chromadb")
    mod.HttpClient = FakeChroma.HttpClient
    cfg = types.ModuleType("chromadb.config")
    cfg.Settings = lambda **kw: None
    monkeypatch.setitem(sys.modules, "chromadb", mod)
    monkeypatch.setitem(sys.modules, "chromadb.config", cfg)
    monkeypatch.setattr(
        eps, "embed",
        lambda url, model, texts: (MODEL, [vec(1, 0.1) if t.startswith("search_") else vec(1, 1) for t in texts]),
    )
    out = tmp_path / "s.json"
    rc = eps.main(["--status", str(out), "--sample", "5", "--question", "SECRET question"])
    raw = out.read_text()
    assert "SECRET" not in raw
    data = json.loads(raw)
    assert rc == 0 and data["count"] == 2 and data["verdict"] == "WIN"
    assert data["chunk_ids"] == ["col:a", "col:b"] or sorted(data["chunk_ids"]) == ["col:a", "col:b"]


def test_default_chroma_url_honours_port_env(monkeypatch):
    monkeypatch.setenv("CERID_PORT_CHROMA", "18001")
    assert eps.default_chroma_url() == "http://127.0.0.1:18001"


def test_default_chroma_url_falls_back_to_8001(monkeypatch):
    monkeypatch.delenv("CERID_PORT_CHROMA", raising=False)
    assert eps.default_chroma_url() == "http://127.0.0.1:8001"
    monkeypatch.setenv("CERID_PORT_CHROMA", "")
    assert eps.default_chroma_url() == "http://127.0.0.1:8001"


def _run_main(tmp_path, monkeypatch, width):
    import sys
    import types

    class Coll:
        def get(self, ids=None, limit=None, offset=0, include=None):
            keys = ["a", "b"][offset:] if ids is None else ids
            return {"ids": keys, "documents": ["passage " + k for k in keys]}

    class Client:
        def list_collections(self):
            return [type("C", (), {"name": "col"})()]

        def get_collection(self, name):
            return Coll()

    mod = types.ModuleType("chromadb")
    mod.HttpClient = lambda **kw: Client()
    cfg = types.ModuleType("chromadb.config")
    cfg.Settings = lambda **kw: None
    monkeypatch.setitem(sys.modules, "chromadb", mod)
    monkeypatch.setitem(sys.modules, "chromadb.config", cfg)

    def fake_embed(url, model, texts):
        out = []
        for t in texts:
            v = [0.0] * width
            v[0], v[1] = (1.0, 0.1) if t.startswith("search_") else (1.0, 1.0)
            out.append(v)
        return MODEL, out

    monkeypatch.setattr(eps, "embed", fake_embed)
    out = tmp_path / "s.json"
    rc = eps.main(["--status", str(out), "--sample", "5"])
    return rc, json.loads(out.read_text())


def test_status_dimension_invalid_run_records_observed_width(tmp_path, monkeypatch):
    rc, data = _run_main(tmp_path, monkeypatch, 384)
    assert rc == 1 and data["verdict"] == "invalid"
    assert data["dimension"] == 384
    assert data["expected_dimension"] == 768


def test_status_dimension_valid_run_records_768(tmp_path, monkeypatch):
    rc, data = _run_main(tmp_path, monkeypatch, 768)
    assert rc == 0 and data["verdict"] == "WIN"
    assert data["dimension"] == 768
    assert data["expected_dimension"] == 768


def test_observed_dimension_mixed_is_none():
    assert eps.observed_dimension([[1.0, 2.0], [1.0]]) is None


def test_non_loopback_refused():
    with pytest.raises(eps.InvalidRun):
        eps._require_loopback("http://example.com:8000")
