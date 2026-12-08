"""Optional FAISS IVF vec index trained with e-means (faiss.contrib.e_means).

Soft-depends on faiss-cpu. Without it, callers fall back to brute-force cosine.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

import numpy as np

from . import config

log = logging.getLogger(__name__)

_FAISS = None
_FAISS_ERR: str | None = None


def faiss_available() -> bool:
    global _FAISS, _FAISS_ERR
    if _FAISS is not None:
        return True
    if _FAISS_ERR is not None:
        return False
    try:
        import faiss

        _FAISS = faiss
        _FAISS_ERR = None
        return True
    except Exception as exc:  # noqa: BLE001
        _FAISS_ERR = str(exc)
        _FAISS = None
        return False


def faiss_import_error() -> str | None:
    faiss_available()
    return _FAISS_ERR


def index_paths(db: Path | None = None) -> tuple[Path, Path]:
    from . import vault_rag

    root = (db or vault_rag.db_path()).resolve()
    return root.with_suffix(".faiss"), root.with_suffix(".faiss.meta.json")


def auto_nlist(n: int, explicit: int = 0) -> int:
    if explicit > 0:
        return max(2, min(256, explicit))
    if n < 2:
        return 1
    guess = int(round(math.sqrt(n)))
    return max(16, min(256, guess, max(2, n // 2)))


def auto_nprobe(nlist: int, explicit: int = 0) -> int:
    if explicit > 0:
        return max(1, min(nlist, explicit))
    return max(1, min(32, nlist))


def _l2_normalize(x: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(x, axis=1, keepdims=True)
    norms = np.maximum(norms, 1e-12)
    return (x / norms).astype(np.float32, copy=False)


def build_ivf_index(
    vectors: np.ndarray,
    chunk_ids: np.ndarray,
    *,
    nlist: int = 0,
    nepochs: float = 5.0,
) -> Any:
    if not faiss_available():
        raise RuntimeError(f"faiss not available: {_FAISS_ERR}")
    import faiss
    from faiss.contrib.e_means import NumpyEmeans

    x = np.ascontiguousarray(vectors, dtype=np.float32)
    if x.ndim != 2 or x.shape[0] == 0:
        raise ValueError("vectors must be 2-D with rows")
    ids = np.ascontiguousarray(chunk_ids, dtype=np.int64)
    if ids.shape[0] != x.shape[0]:
        raise ValueError("chunk_ids length mismatch")
    x = _l2_normalize(x)
    n, d = x.shape
    nlist_u = auto_nlist(n, nlist)
    if nlist_u > n:
        nlist_u = max(2, n // 2) if n >= 4 else max(1, n)

    em = NumpyEmeans(d, nlist_u, spherical=True, nepochs=nepochs, verbose=False)
    centroids, _labels = em.train(x)
    centroids = _l2_normalize(np.ascontiguousarray(centroids, dtype=np.float32))

    quantizer = faiss.IndexFlatIP(d)
    quantizer.add(centroids)
    index = faiss.IndexIVFFlat(quantizer, d, nlist_u, faiss.METRIC_INNER_PRODUCT)
    # Centroids already set on quantizer; mark trained without Lloyd retrain.
    index.is_trained = True
    index.nprobe = auto_nprobe(nlist_u, config.vault_rag_faiss_nprobe())
    index.add_with_ids(x, ids)
    log.info(
        "vault-rag faiss IVF built n=%s d=%s nlist=%s nprobe=%s e-means nepochs=%s",
        n,
        d,
        nlist_u,
        index.nprobe,
        nepochs,
    )
    return index


def save_index(index: Any, faiss_path: Path, meta_path: Path, *, meta: dict[str, Any] | None = None) -> None:
    if not faiss_available():
        raise RuntimeError(f"faiss not available: {_FAISS_ERR}")
    import json

    import faiss

    faiss_path.parent.mkdir(parents=True, exist_ok=True)
    faiss.write_index(index, str(faiss_path))
    payload = {
        "ntotal": int(index.ntotal),
        "nlist": int(getattr(index, "nlist", 0) or 0),
        "nprobe": int(getattr(index, "nprobe", 0) or 0),
        "d": int(index.d),
        **(meta or {}),
    }
    meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_index(faiss_path: Path, *, nprobe: int = 0) -> Any | None:
    if not faiss_path.is_file():
        return None
    if not faiss_available():
        return None
    import faiss

    index = faiss.read_index(str(faiss_path))
    nlist = int(getattr(index, "nlist", 0) or 0) or 1
    index.nprobe = auto_nprobe(nlist, nprobe or config.vault_rag_faiss_nprobe())
    return index


def search_index(index: Any, query: np.ndarray, k: int) -> list[tuple[float, int]]:
    q = np.ascontiguousarray(query, dtype=np.float32).reshape(1, -1)
    q = _l2_normalize(q)
    scores, ids = index.search(q, max(1, int(k)))
    out: list[tuple[float, int]] = []
    for score, cid in zip(scores[0].tolist(), ids[0].tolist()):
        if cid < 0:
            continue
        out.append((float(score), int(cid)))
    return out


def rebuild_from_sqlite_rows(
    rows: list[tuple[int, bytes]],
    *,
    unpack_vector,
    nlist: int = 0,
) -> tuple[Any | None, dict[str, Any]]:
    """rows: (chunk_id, vector_blob). Returns (index_or_None, stats)."""
    stats: dict[str, Any] = {"ok": False, "n": 0, "reason": ""}
    min_n = config.vault_rag_faiss_min_vectors()
    if len(rows) < min_n:
        stats["reason"] = f"below_min_vectors:{len(rows)}<{min_n}"
        stats["n"] = len(rows)
        return None, stats
    if not faiss_available():
        stats["reason"] = f"faiss_missing:{_FAISS_ERR}"
        return None, stats
    vecs: list[list[float]] = []
    ids: list[int] = []
    dim = 0
    for cid, blob in rows:
        v = unpack_vector(blob)
        if not v:
            continue
        if dim and len(v) != dim:
            continue
        dim = len(v)
        vecs.append(v)
        ids.append(int(cid))
    if len(vecs) < min_n:
        stats["reason"] = f"below_min_vectors:{len(vecs)}<{min_n}"
        stats["n"] = len(vecs)
        return None, stats
    x = np.asarray(vecs, dtype=np.float32)
    id_arr = np.asarray(ids, dtype=np.int64)
    index = build_ivf_index(x, id_arr, nlist=nlist or config.vault_rag_faiss_nlist())
    faiss_path, meta_path = index_paths()
    save_index(
        index,
        faiss_path,
        meta_path,
        meta={"trainer": "e-means", "spherical": True, "metric": "ip"},
    )
    stats.update({"ok": True, "n": int(x.shape[0]), "path": str(faiss_path), "nlist": int(index.nlist)})
    return index, stats
