"""Lightweight ONNX multilingual embedding wrapper (fastembed + numpy, zero PyTorch).

Provides:
- Process-level singleton `TextEmbedding` session (warm inference <30ms on CPU).
- Optional SQLite disk cache for training/seed texts so repeated `hub train` runs stay fast.
- Graceful fallback (`None`) when `fastembed` or the ONNX model is unavailable.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Sequence

from agent_hub.config import get_models_dir

PRIMARY_EMBEDDING_MODEL = "Qwen/Qwen3-Embedding-0.6B-Q"
FAST_EMBEDDING_MODEL = "minishlab/potion-multilingual-128M"
LEGACY_EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_EMBEDDING_MODEL = FAST_EMBEDDING_MODEL
EMBEDDING_PRESETS: dict[str, str] = {
    "qwen3-q": PRIMARY_EMBEDDING_MODEL,
    "potion-multi": FAST_EMBEDDING_MODEL,
    "minilm": LEGACY_EMBEDDING_MODEL,
}
EMBED_CACHE_FILENAME = "embed_cache.sqlite3"


def resolve_embedding_model_name(name: str | None) -> str:
    """Resolve short preset aliases to full fastembed model identifiers."""
    if not name or not str(name).strip():
        return DEFAULT_EMBEDDING_MODEL
    cleaned = str(name).strip()
    return EMBEDDING_PRESETS.get(cleaned.lower(), cleaned)

_LOCK = threading.Lock()
_EMBEDDER_CACHE: dict[str, Any] = {}
_EMBEDDER_FAILED: set[str] = set()


def _format_e5_text(text: str, model_name: str) -> str:
    cleaned = " ".join((text or "").split())
    if "e5" in model_name.lower() and not cleaned.lower().startswith(("query:", "passage:")):
        return f"query: {cleaned}"
    return cleaned


def is_fastembed_available() -> bool:
    """Return True if fastembed + numpy are importable in this environment."""
    if os.environ.get("AGENT_HUB_DISABLE_ONNX", "").strip().lower() in ("1", "true", "yes"):
        return False
    try:
        import fastembed  # noqa: F401
        import numpy  # noqa: F401
        return True
    except Exception:
        return False


def get_embedder(model_name: str = DEFAULT_EMBEDDING_MODEL) -> Any | None:
    """Load and cache the ONNX TextEmbedding model in-process, or return None on failure."""
    model_name = resolve_embedding_model_name(model_name)
    if not is_fastembed_available():
        return None
    if model_name in _EMBEDDER_FAILED:
        return None
    cached = _EMBEDDER_CACHE.get(model_name)
    if cached is not None:
        return cached

    with _LOCK:
        if model_name in _EMBEDDER_FAILED:
            return None
        cached = _EMBEDDER_CACHE.get(model_name)
        if cached is not None:
            return cached
        try:
            from fastembed import TextEmbedding

            env_cache = os.environ.get("FASTEMBED_CACHE_PATH")
            cache_dir = (
                Path(env_cache).expanduser()
                if env_cache
                else Path.home() / ".agent-hub" / "models" / "fastembed_cache"
            )
            cache_dir.mkdir(parents=True, exist_ok=True)
            embedder = TextEmbedding(
                model_name=model_name,
                cache_dir=str(cache_dir),
            )
            _EMBEDDER_CACHE[model_name] = embedder
            return embedder
        except Exception:
            _EMBEDDER_FAILED.add(model_name)
            return None


def _cache_db_path() -> Path:
    path = get_models_dir() / EMBED_CACHE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _open_cache_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_cache_db_path()), timeout=5.0)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS embeddings (
            model_name TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL,
            PRIMARY KEY (model_name, text_hash)
        )
        """
    )
    return conn


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _l2_normalize(arr: Any) -> Any:
    import numpy as np

    mat = np.asarray(arr, dtype=np.float32)
    if mat.ndim == 1:
        norm = float(np.linalg.norm(mat))
        return mat / norm if norm > 1e-12 else mat
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    return mat / norms


def embed_texts(
    texts: Sequence[str],
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    use_cache: bool = True,
) -> Any | None:
    """Return L2-normalized float32 numpy array of shape (N, D), or None if unavailable."""
    model_name = resolve_embedding_model_name(model_name)
    if not texts:
        return None
    try:
        import numpy as np
    except Exception:
        return None

    formatted = [_format_e5_text(t, model_name) for t in texts]
    results: list[Any | None] = [None] * len(formatted)
    missing_indices: list[int] = []

    conn: sqlite3.Connection | None = None
    if use_cache:
        try:
            conn = _open_cache_db()
            hashes = [_hash_text(t) for t in formatted]
            for idx, h in enumerate(hashes):
                row = conn.execute(
                    "SELECT dim, vec FROM embeddings WHERE model_name = ? AND text_hash = ?",
                    (model_name, h),
                ).fetchone()
                if row is not None:
                    dim, blob = int(row[0]), row[1]
                    vec = np.frombuffer(blob, dtype=np.float32).copy()
                    if vec.size == dim:
                        results[idx] = vec
                        continue
                missing_indices.append(idx)
        except Exception:
            missing_indices = list(range(len(formatted)))
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
    else:
        missing_indices = list(range(len(formatted)))

    if missing_indices:
        embedder = get_embedder(model_name)
        if embedder is None:
            if conn is not None:
                conn.close()
            return None
        to_embed = [formatted[i] for i in missing_indices]
        try:
            raw_vecs = list(embedder.embed(to_embed))
        except Exception:
            if conn is not None:
                conn.close()
            return None

        norm_vecs = _l2_normalize(np.vstack([np.asarray(v, dtype=np.float32) for v in raw_vecs]))
        to_insert: list[tuple[str, str, int, bytes]] = []
        for pos, idx in enumerate(missing_indices):
            vec = norm_vecs[pos]
            results[idx] = vec
            if conn is not None:
                to_insert.append((model_name, _hash_text(formatted[idx]), int(vec.size), vec.tobytes()))

        if conn is not None and to_insert:
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO embeddings (model_name, text_hash, dim, vec) VALUES (?, ?, ?, ?)",
                    to_insert,
                )
                conn.commit()
            except Exception:
                pass

    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass

    if any(r is None for r in results):
        return None
    return _l2_normalize(np.vstack(results))


def embed_query(
    text: str,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    use_cache: bool = False,
) -> Any | None:
    """Embed a single query string into an L2-normalized 1D float32 numpy vector."""
    model_name = resolve_embedding_model_name(model_name)
    mat = embed_texts([text], model_name=model_name, use_cache=use_cache)
    if mat is None or mat.shape[0] == 0:
        return None
    return mat[0]


def encode_matrix_b64(mat: Any) -> dict[str, Any]:
    """Encode a float32 numpy array compactly as base64 for JSON storage."""
    import numpy as np

    arr = np.asarray(mat, dtype=np.float32)
    return {
        "shape": list(arr.shape),
        "dtype": "float32",
        "data": base64.b64encode(arr.tobytes()).decode("ascii"),
    }


def decode_matrix_b64(blob: dict[str, Any]) -> Any:
    """Decode a base64-encoded float32 numpy array."""
    import numpy as np

    raw = base64.b64decode(str(blob["data"]).encode("ascii"))
    shape = tuple(int(x) for x in blob["shape"])
    return np.frombuffer(raw, dtype=np.float32).reshape(shape).copy()
