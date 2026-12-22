"""Hybrid vault RAG: SQLite FTS5 + local embeddings (sentence-transformers / oMLX).

Corpus (allowlist): family folders + Wiki/ + Raw/_machine/distilled/.
Excludes: Raw/_machine state/logs, flat chat dumps, Экспорты чатов, _* files.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from . import config

log = logging.getLogger(__name__)

def _rag_families() -> tuple[str, ...]:
    return tuple(config.vault_families())


# Backward-compatible snapshot; prefer _rag_families() at call sites.
FAMILIES = tuple(config.DEFAULT_VAULT_FAMILIES)

SCHEMA_VERSION = 1
DEFAULT_CHUNK_CHARS = 3200
DEFAULT_OVERLAP_CHARS = 400
DEFAULT_K = 8
EMBED_DIM_MINILM = 384

_ST_MODEL = None
_ST_NAME: str | None = None


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def db_path() -> Path:
    raw = _env("VAULT_RAG_DB")
    if raw:
        return Path(raw).expanduser().resolve()
    return (config.REPO_ROOT / "data" / "vault-rag.db").resolve()


def embed_url() -> str:
    # Used only when VAULT_RAG_EMBED_BACKEND=omlx|auto hits remote /embeddings.
    # Default backend is local sentence-transformers on Mac (no MainW chat weights).
    base = _env("VAULT_RAG_EMBED_URL") or _env("OMLX_LOCAL_URL") or config.api_base() or "http://127.0.0.1:8000/v1"
    base = base.rstrip("/")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


def embed_model_name() -> str:
    return config.embeddings_model()


def embed_backend() -> str:
    """st | omlx | openai | auto (try remote then st)."""
    raw = _env("VAULT_RAG_EMBED_BACKEND")
    if raw:
        return raw.lower()
    return config.embeddings_backend() or "st"


def _mac_omlx_key() -> str:
    key = _env("VAULT_RAG_EMBED_API_KEY") or _env("OMLX_LOCAL_API_KEY")
    if key:
        return key
    settings = Path.home() / ".omlx" / "settings.json"
    if settings.exists():
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            return str((data.get("auth") or {}).get("api_key") or "").strip()
        except Exception:  # noqa: BLE001
            pass
    return ""


def connect(path: Path | None = None) -> sqlite3.Connection:
    db = path or db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS documents (
          path TEXT PRIMARY KEY,
          sha1 TEXT NOT NULL,
          mtime REAL NOT NULL,
          updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chunks (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          path TEXT NOT NULL,
          chunk_index INTEGER NOT NULL,
          heading TEXT NOT NULL DEFAULT '',
          text TEXT NOT NULL,
          sha1 TEXT NOT NULL,
          UNIQUE(path, chunk_index)
        );
        CREATE TABLE IF NOT EXISTS embeddings (
          chunk_id INTEGER PRIMARY KEY,
          dim INTEGER NOT NULL,
          vector BLOB NOT NULL,
          model TEXT NOT NULL,
          FOREIGN KEY(chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
          text,
          path UNINDEXED,
          heading UNINDEXED,
          content='chunks',
          content_rowid='id'
        );
        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
          INSERT INTO chunks_fts(rowid, text, path, heading)
          VALUES (new.id, new.text, new.path, new.heading);
        END;
        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
          INSERT INTO chunks_fts(chunks_fts, rowid, text, path, heading)
          VALUES ('delete', old.id, old.text, old.path, old.heading);
        END;
        CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
          INSERT INTO chunks_fts(chunks_fts, rowid, text, path, heading)
          VALUES ('delete', old.id, old.text, old.path, old.heading);
          INSERT INTO chunks_fts(rowid, text, path, heading)
          VALUES (new.id, new.text, new.path, new.heading);
        END;
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def iter_corpus(vault: Path) -> Iterable[Path]:
    vault = vault.resolve()
    families = _rag_families()
    # Family notes (dynamic Russian+tech folders included via vault_families())
    for fam in families:
        root = vault / fam
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            if path.name.startswith("_") and path.name not in {"_HOME.md"}:
                # keep _HOME; skip other underscore service files
                if path.name != "_HOME.md":
                    continue
            if path.name.startswith(".") or "/." in path.as_posix():
                continue
            yield path
    # Wiki (skip _machine)
    wiki = vault / "Wiki"
    if wiki.is_dir():
        for path in wiki.rglob("*.md"):
            rel = path.relative_to(vault).as_posix()
            if "/_machine/" in f"/{rel}/" or path.name.startswith("_"):
                continue
            yield path
    library = vault / "Library"
    if library.is_dir():
        for path in library.rglob("*.md"):
            if path.name.startswith("_") or "/." in path.as_posix():
                continue
            yield path
    # Flat Raw chats + compact raw-index for cross-file grouping in curate-decide
    raw_dir = vault / "Raw"
    if raw_dir.is_dir():
        for path in raw_dir.glob("*.md"):
            if path.name.startswith("_"):
                continue
            yield path
        index_md = raw_dir / "_machine" / "raw-index.md"
        if index_md.is_file():
            yield index_md
    # Distilled knowledge cards
    distilled = vault / "Raw" / "_machine" / "distilled"
    if distilled.is_dir():
        for path in distilled.rglob("*.md"):
            if path.name.startswith("_"):
                continue
            yield path


def _sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def chunk_markdown(text: str, *, chunk_chars: int = DEFAULT_CHUNK_CHARS, overlap: int = DEFAULT_OVERLAP_CHARS) -> list[dict[str, str]]:
    text = text.replace("\r\n", "\n")
    if not text.strip():
        return []
    # Split by headings while keeping heading context
    parts = re.split(r"(?m)^(#{1,6}\s+.+)$", text)
    sections: list[tuple[str, str]] = []
    heading = ""
    buf: list[str] = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            if buf:
                sections.append((heading, "\n".join(buf).strip()))
                buf = []
            heading = part.strip().lstrip("#").strip()
        else:
            if part.strip():
                buf.append(part.strip())
    if buf:
        sections.append((heading, "\n".join(buf).strip()))
    if not sections:
        sections = [("", text.strip())]

    out: list[dict[str, str]] = []
    for heading, body in sections:
        if not body:
            continue
        if len(body) <= chunk_chars:
            out.append({"heading": heading, "text": body})
            continue
        start = 0
        while start < len(body):
            end = min(len(body), start + chunk_chars)
            # prefer break on paragraph
            if end < len(body):
                cut = body.rfind("\n\n", start, end)
                if cut > start + chunk_chars // 3:
                    end = cut
            piece = body[start:end].strip()
            if piece:
                out.append({"heading": heading, "text": piece})
            if end >= len(body):
                break
            start = max(end - overlap, start + 1)
    return out


def _pack_vector(vec: list[float] | Any) -> bytes:
    vals = [float(x) for x in vec]
    return struct.pack(f"<{len(vals)}f", *vals)


def _unpack_vector(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _load_st(model_name: str):
    global _ST_MODEL, _ST_NAME
    if _ST_MODEL is not None and _ST_NAME == model_name:
        return _ST_MODEL
    from sentence_transformers import SentenceTransformer

    _ST_MODEL = SentenceTransformer(model_name)
    _ST_NAME = model_name
    return _ST_MODEL


def _embed_st(texts: list[str], model_name: str) -> list[list[float]]:
    model = _load_st(model_name)
    vecs = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
    return [[float(x) for x in row] for row in vecs]


def _embed_omlx(texts: list[str], model_name: str) -> list[list[float]]:
    url = f"{embed_url()}/embeddings"
    key = _mac_omlx_key()
    body = json.dumps({"model": model_name, "input": texts if len(texts) > 1 else texts[0]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {key}"} if key else {}),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    data = payload.get("data") or []
    data = sorted(data, key=lambda row: int(row.get("index") or 0))
    out = [[float(x) for x in (row.get("embedding") or [])] for row in data]
    if len(out) != len(texts):
        raise RuntimeError(f"embed count mismatch: got {len(out)} want {len(texts)}")
    return out


def embed_texts(texts: list[str], *, model_name: str | None = None) -> tuple[list[list[float]], str]:
    if not texts:
        return [], model_name or embed_model_name()
    name = model_name or embed_model_name()
    backend = embed_backend()
    errors: list[str] = []
    if backend in ("omlx", "auto"):
        try:
            return _embed_omlx(texts, name), f"omlx:{name}"
        except Exception as exc:  # noqa: BLE001
            errors.append(f"omlx:{exc}")
            if backend == "omlx":
                raise
    # sentence-transformers path (default / fallback)
    st_name = name
    if "/" not in st_name and "MiniLM" not in st_name:
        st_name = "sentence-transformers/all-MiniLM-L6-v2"
    try:
        return _embed_st(texts, st_name), f"st:{st_name}"
    except Exception as exc:  # noqa: BLE001
        errors.append(f"st:{exc}")
        raise RuntimeError("embed failed: " + " | ".join(errors)) from exc


def _delete_path_chunks(conn: sqlite3.Connection, path: str) -> None:
    rows = conn.execute("SELECT id FROM chunks WHERE path = ?", (path,)).fetchall()
    ids = [int(r["id"]) for r in rows]
    if ids:
        conn.executemany("DELETE FROM embeddings WHERE chunk_id = ?", [(i,) for i in ids])
        conn.execute("DELETE FROM chunks WHERE path = ?", (path,))


def drop_path(rel: str) -> None:
    rel = rel.replace("\\", "/").strip().lstrip("/")
    if not rel:
        return
    conn = connect()
    try:
        _delete_path_chunks(conn, rel)
        conn.execute("DELETE FROM documents WHERE path = ?", (rel,))
        conn.commit()
    finally:
        conn.close()


def upsert_path(vault: Path, path: Path, *, force: bool = False, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    vault = vault.resolve()
    path = path.resolve()
    rel = path.relative_to(vault).as_posix()
    text = path.read_text(encoding="utf-8", errors="replace")
    sha = _sha1_text(text)
    mtime = path.stat().st_mtime
    own = conn is None
    conn = conn or connect()
    try:
        prev = conn.execute("SELECT sha1 FROM documents WHERE path = ?", (rel,)).fetchone()
        if prev and prev["sha1"] == sha and not force:
            return {"path": rel, "status": "skipped", "chunks": 0}
        chunks = chunk_markdown(text)
        _delete_path_chunks(conn, rel)
        if not chunks:
            conn.execute(
                "INSERT OR REPLACE INTO documents(path, sha1, mtime, updated_at) VALUES (?,?,?,?)",
                (rel, sha, mtime, time.time()),
            )
            conn.commit()
            return {"path": rel, "status": "empty", "chunks": 0}
        texts = [c["text"] for c in chunks]
        vectors, model_used = embed_texts(texts)
        chunk_ids: list[int] = []
        for i, ch in enumerate(chunks):
            cur = conn.execute(
                "INSERT INTO chunks(path, chunk_index, heading, text, sha1) VALUES (?,?,?,?,?)",
                (rel, i, ch.get("heading") or "", ch["text"], _sha1_text(ch["text"])),
            )
            chunk_ids.append(int(cur.lastrowid))
        for cid, vec in zip(chunk_ids, vectors):
            conn.execute(
                "INSERT OR REPLACE INTO embeddings(chunk_id, dim, vector, model) VALUES (?,?,?,?)",
                (cid, len(vec), _pack_vector(vec), model_used),
            )
        conn.execute(
            "INSERT OR REPLACE INTO documents(path, sha1, mtime, updated_at) VALUES (?,?,?,?)",
            (rel, sha, mtime, time.time()),
        )
        conn.commit()
        return {"path": rel, "status": "indexed", "chunks": len(chunks), "model": model_used}
    finally:
        if own:
            conn.close()


def rebuild_vec_index(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Rebuild optional FAISS IVF (e-means) from SQLite embeddings."""
    from . import vault_rag_faiss

    if config.vault_rag_vec_index() != "faiss_ivf":
        return {"ok": False, "reason": "vec_index_not_faiss_ivf", "vec_index": config.vault_rag_vec_index()}
    own = conn is None
    conn = conn or connect()
    try:
        rows = conn.execute("SELECT chunk_id, vector FROM embeddings").fetchall()
        packed = [(int(r["chunk_id"]), r["vector"]) for r in rows]
        _index, stats = vault_rag_faiss.rebuild_from_sqlite_rows(
            packed,
            unpack_vector=_unpack_vector,
            nlist=config.vault_rag_faiss_nlist(),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('faiss_rebuilt_at', ?)",
            (str(time.time()),),
        )
        conn.commit()
        return stats
    finally:
        if own:
            conn.close()


def reindex(vault: Path, *, force: bool = False, limit: int = 0) -> dict[str, Any]:
    vault = vault.resolve()
    conn = connect()
    stats = {"indexed": 0, "skipped": 0, "empty": 0, "failed": 0, "dropped": 0, "files": 0, "errors": []}
    try:
        seen: set[str] = set()
        for i, path in enumerate(iter_corpus(vault)):
            if limit and i >= limit:
                break
            rel = path.relative_to(vault).as_posix()
            seen.add(rel)
            stats["files"] += 1
            try:
                res = upsert_path(vault, path, force=force, conn=conn)
                st = res.get("status")
                if st == "indexed":
                    stats["indexed"] += 1
                elif st == "skipped":
                    stats["skipped"] += 1
                elif st == "empty":
                    stats["empty"] += 1
                if stats["files"] % 25 == 0:
                    log.info("vault-rag progress files=%s indexed=%s skipped=%s", stats["files"], stats["indexed"], stats["skipped"])
            except Exception as exc:  # noqa: BLE001
                stats["failed"] += 1
                stats["errors"].append(f"{rel}: {exc}")
                log.exception("vault-rag upsert failed %s", rel)
        # drop deleted docs
        rows = conn.execute("SELECT path FROM documents").fetchall()
        for row in rows:
            p = row["path"]
            if p not in seen and not (limit and (vault / p).is_file()):
                _delete_path_chunks(conn, p)
                conn.execute("DELETE FROM documents WHERE path = ?", (p,))
                stats["dropped"] += 1
        conn.commit()
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_reindex_at', ?)",
            (str(time.time()),),
        )
        conn.commit()
        changed = stats["indexed"] or stats["empty"] or stats["dropped"]
        if config.vault_rag_vec_index() == "faiss_ivf" and changed:
            stats["faiss"] = rebuild_vec_index(conn)
    finally:
        conn.close()
    return stats


def _vec_search_bruteforce(conn: sqlite3.Connection, q_vec: list[float], limit: int) -> list[int]:
    emb_rows = conn.execute("SELECT chunk_id, vector FROM embeddings").fetchall()
    scored: list[tuple[float, int]] = []
    for row in emb_rows:
        vec = _unpack_vector(row["vector"])
        scored.append((_cosine(q_vec, vec), int(row["chunk_id"])))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [cid for score, cid in scored[:limit] if score > 0.15]


def _vec_search_ids(conn: sqlite3.Connection, q_vec: list[float], limit: int) -> list[int]:
    if config.vault_rag_vec_index() != "faiss_ivf":
        return _vec_search_bruteforce(conn, q_vec, limit)
    from . import vault_rag_faiss

    if not vault_rag_faiss.faiss_available():
        log.warning("vault-rag faiss_ivf requested but faiss missing: %s", vault_rag_faiss.faiss_import_error())
        return _vec_search_bruteforce(conn, q_vec, limit)
    faiss_path, _meta = vault_rag_faiss.index_paths()
    index = vault_rag_faiss.load_index(faiss_path)
    if index is None or int(getattr(index, "ntotal", 0) or 0) <= 0:
        # lazy rebuild if enough vectors
        emb_n = conn.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"]
        if int(emb_n) >= config.vault_rag_faiss_min_vectors():
            stats = rebuild_vec_index(conn)
            if stats.get("ok"):
                index = vault_rag_faiss.load_index(faiss_path)
        if index is None or int(getattr(index, "ntotal", 0) or 0) <= 0:
            return _vec_search_bruteforce(conn, q_vec, limit)
    try:
        import numpy as np

        hits = vault_rag_faiss.search_index(index, np.asarray(q_vec, dtype=np.float32), limit)
        return [cid for score, cid in hits if score > 0.15]
    except Exception as exc:  # noqa: BLE001
        log.warning("vault-rag faiss search failed, brute-force fallback: %s", exc)
        return _vec_search_bruteforce(conn, q_vec, limit)


_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")


def _ru_stem(token: str) -> str:
    # Russian inflection lives in the last 1-2 chars; exact-form FTS misses ~2/3 of matches.
    if len(token) < 5 or not _CYRILLIC_RE.search(token):
        return ""
    return token[:-2] if len(token) >= 7 else token[:-1]


def _fts_query(query: str) -> str:
    tokens = re.findall(r"[\w\u0400-\u04FF]+", query, flags=re.UNICODE)
    tokens = [t for t in tokens if len(t) > 1][:12]
    if not tokens:
        return '""'
    terms: list[str] = []
    for t in tokens:
        stem = _ru_stem(t.lower())
        terms.append(f'"{stem}"*' if stem else f'"{t}"')
    return " OR ".join(dict.fromkeys(terms))


def _rrf(rank_lists: list[list[int]], k: int = 60) -> dict[int, float]:
    scores: dict[int, float] = {}
    for ranks in rank_lists:
        for i, cid in enumerate(ranks):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + i + 1)
    return scores


def decisions_rerank_rag_hits(
    query: str,
    hits: list[dict[str, Any]],
    *,
    keep: int | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Rerank hybrid hits with Decisions scores (0..3). Drops score==0 unless all zero."""
    if not hits:
        return []
    if not force:
        if not config.decisions_rerank_enabled():
            return hits
        from . import decisions_client

        if not decisions_client.decisions_enabled():
            return hits
        if not decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=False):
            # Avoid unloading Qwen/Inkling mid-ReAct; caller can force in a Decisions phase.
            return hits

    from . import decisions_client

    q = (query or "").strip()
    keep_n = max(1, int(keep or len(hits)))
    lines = [f"Query: {q}", "Candidate chunks:"]
    for i, h in enumerate(hits[:16]):
        snip = re.sub(r"\s+", " ", str(h.get("snippet") or ""))[:280]
        lines.append(f"[{i}] path={h.get('path')} heading={h.get('heading')}\n{snip}")
    state = "\n".join(lines)
    questions: dict[str, Any] = {}
    for i, _h in enumerate(hits[:16]):
        questions[f"h{i}"] = {
            "type": "score",
            "instructions": (
                f"How relevant is candidate [{i}] to answering the Query? "
                "0=irrelevant, 1=tangential, 2=useful context, 3=direct answer."
            ),
            "criteria": [
                "Irrelevant / wrong topic",
                "Tangential mention only",
                "Useful supporting context",
                "Directly answers the query",
            ],
        }
    try:
        resp = decisions_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        log.warning("decisions_rerank_rag_hits failed: %s", exc)
        return hits[:keep_n]
    if resp.get("disabled"):
        return hits[:keep_n]
    answers = resp.get("answers") or {}
    scored: list[tuple[float, dict[str, Any]]] = []
    for i, h in enumerate(hits[:16]):
        ans = answers.get(f"h{i}") or {}
        try:
            jscore = float(ans.get("score")) if ans.get("score") is not None else 1.0
        except (TypeError, ValueError):
            jscore = 1.0
        row = dict(h)
        row["decision_score"] = jscore
        row["score"] = round(float(h.get("score") or 0.0) + (jscore * 0.5), 6)
        scored.append((jscore, row))
    for h in hits[16:]:
        scored.append((1.0, dict(h)))
    non_zero = [row for jscore, row in scored if jscore > 0]
    pool = non_zero if non_zero else [row for _, row in scored]
    pool.sort(key=lambda r: (float(r.get("decision_score") or 0.0), float(r.get("score") or 0.0)), reverse=True)
    return pool[:keep_n]


def search(
    vault: Path | None,
    query: str,
    *,
    k: int = DEFAULT_K,
    rerank: bool | None = None,
) -> list[dict[str, Any]]:
    q = (query or "").strip()
    if not q:
        return []
    k = max(1, min(int(k or DEFAULT_K), 20))
    fetch_n = k * 2 if (rerank is not False and config.decisions_rerank_enabled()) else k
    root = Path(vault) if vault is not None else config.vault_root()
    conn = connect()
    try:
        fts_ids: list[int] = []
        try:
            rows = conn.execute(
                """
                SELECT rowid AS id FROM chunks_fts
                WHERE chunks_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (_fts_query(q), fetch_n * 3),
            ).fetchall()
            fts_ids = [int(r["id"]) for r in rows]
        except sqlite3.OperationalError:
            fts_ids = []

        vec_ids: list[int] = []
        q_vec: list[float] | None = None
        try:
            q_vecs, _model = embed_texts([q])
            q_vec = q_vecs[0]
        except Exception as exc:  # noqa: BLE001
            log.warning("vault-rag query embed failed: %s", exc)

        if q_vec is not None:
            vec_ids = _vec_search_ids(conn, q_vec, fetch_n * 3)

        fused = _rrf([fts_ids, vec_ids])
        # if only one channel populated, keep its order
        if not fused:
            ordered_ids = fts_ids or vec_ids
        else:
            ordered_ids = [cid for cid, _ in sorted(fused.items(), key=lambda kv: kv[1], reverse=True)]

        results: list[dict[str, Any]] = []
        for cid in ordered_ids:
            if len(results) >= fetch_n:
                break
            row = conn.execute(
                "SELECT c.id, c.path, c.heading, c.text, c.chunk_index FROM chunks c WHERE c.id = ?",
                (cid,),
            ).fetchone()
            if not row or not (root / row["path"]).is_file():
                continue
            src = []
            if cid in fts_ids:
                src.append("fts")
            if cid in vec_ids:
                src.append("vec")
            snippet = row["text"]
            if len(snippet) > 500:
                snippet = snippet[:500].rstrip() + "…"
            results.append(
                {
                    "path": row["path"],
                    "heading": row["heading"] or "",
                    "chunk_index": int(row["chunk_index"]),
                    "snippet": snippet,
                    "score": round(float(fused.get(cid, 0.0)), 6),
                    "source": "+".join(src) if src else "unknown",
                }
            )
        do_rerank = config.decisions_rerank_enabled() if rerank is None else bool(rerank)
        if do_rerank and results:
            return decisions_rerank_rag_hits(q, results, keep=k, force=False)
        return results[:k]
    finally:
        conn.close()


def status() -> dict[str, Any]:
    from . import vault_rag_faiss

    path = db_path()
    faiss_path, _meta = vault_rag_faiss.index_paths(path)
    out: dict[str, Any] = {
        "db": str(path),
        "exists": path.exists(),
        "embed_backend": embed_backend(),
        "embed_model": embed_model_name(),
        "embed_url": embed_url(),
        "vec_index": config.vault_rag_vec_index(),
        "faiss_available": vault_rag_faiss.faiss_available(),
        "faiss_import_error": vault_rag_faiss.faiss_import_error(),
        "faiss_index_path": str(faiss_path),
        "faiss_index_exists": faiss_path.is_file(),
    }
    if not path.exists():
        return out
    conn = connect(path)
    try:
        docs = conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"]
        chunks = conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
        emb = conn.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"]
        last = conn.execute("SELECT value FROM meta WHERE key='last_reindex_at'").fetchone()
        out.update(
            {
                "documents": int(docs),
                "chunks": int(chunks),
                "embeddings": int(emb),
                "last_reindex_at": float(last["value"]) if last else None,
            }
        )
        if faiss_path.is_file() and vault_rag_faiss.faiss_available():
            try:
                idx = vault_rag_faiss.load_index(faiss_path)
                out["faiss_ntotal"] = int(getattr(idx, "ntotal", 0) or 0) if idx is not None else 0
            except Exception as exc:  # noqa: BLE001
                out["faiss_ntotal_error"] = str(exc)
    finally:
        conn.close()
    return out


def format_hits(hits: list[dict[str, Any]]) -> str:
    if not hits:
        return "(vault_rag: no hits)"
    lines = [f"vault_rag hits={len(hits)}"]
    for i, h in enumerate(hits, 1):
        heading = f" · {h['heading']}" if h.get("heading") else ""
        lines.append(
            f"{i}. `{h['path']}`{heading} [{h.get('source')}|score={h.get('score')}]\n{h.get('snippet','')}"
        )
    return "\n\n".join(lines)


def format_hits_compact(hits: list[dict[str, Any]], *, snippet_chars: int = 120) -> str:
    if not hits:
        return "(vault_rag: no hits)"
    lines = [f"vault_rag hits={len(hits)} compact"]
    for i, h in enumerate(hits, 1):
        heading = f" · {h['heading']}" if h.get("heading") else ""
        snip = " ".join(str(h.get("snippet") or "").split())[: max(0, int(snippet_chars))]
        lines.append(f"{i}. `{h['path']}`{heading} {snip}".rstrip())
    return "\n".join(lines)
