from __future__ import annotations

import pytest


def test_faiss_available_or_soft_fail() -> None:
    from second_brain import vault_rag_faiss

    ok = vault_rag_faiss.faiss_available()
    if not ok:
        assert vault_rag_faiss.faiss_import_error()
    else:
        assert vault_rag_faiss.faiss_import_error() is None


def test_auto_nlist_bounds() -> None:
    from second_brain.vault_rag_faiss import auto_nlist, auto_nprobe

    assert auto_nlist(10, explicit=32) == 32
    assert 16 <= auto_nlist(10_000) <= 256
    assert auto_nprobe(64, explicit=8) == 8
    assert 1 <= auto_nprobe(64) <= 32


def test_vec_index_config(monkeypatch) -> None:
    from second_brain import config

    monkeypatch.setenv("VAULT_RAG_VEC_INDEX", "faiss_ivf")
    assert config.vault_rag_vec_index() == "faiss_ivf"
    monkeypatch.setenv("VAULT_RAG_VEC_INDEX", "bruteforce")
    assert config.vault_rag_vec_index() == "bruteforce"


@pytest.mark.skipif(
    __import__("importlib").util.find_spec("faiss") is None,
    reason="faiss-cpu not installed",
)
def test_emeans_ivf_search_roundtrip() -> None:
    import numpy as np

    from second_brain.vault_rag_faiss import build_ivf_index, search_index

    rng = np.random.default_rng(0)
    n, d, nlist = 600, 32, 16
    x = rng.normal(size=(n, d)).astype("float32")
    norms = np.linalg.norm(x, axis=1, keepdims=True)
    x = x / np.maximum(norms, 1e-12)
    ids = np.arange(n, dtype=np.int64)
    index = build_ivf_index(x, ids, nlist=nlist, nepochs=2.0)
    assert index.ntotal == n
    hits = search_index(index, x[7], k=5)
    assert hits
    assert hits[0][1] == 7


def test_rebuild_below_min_vectors(monkeypatch) -> None:
    from second_brain import vault_rag_faiss

    monkeypatch.setattr(vault_rag_faiss.config, "vault_rag_faiss_min_vectors", lambda: 512)
    index, stats = vault_rag_faiss.rebuild_from_sqlite_rows(
        [(1, b"\x00\x00\x80?\x00\x00\x00\x00")],
        unpack_vector=lambda b: [1.0, 0.0],
    )
    assert index is None
    assert stats["ok"] is False
    assert "below_min_vectors" in stats["reason"]
