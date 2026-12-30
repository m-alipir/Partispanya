"""Persistent raw output store backing hub_raw recovery slices and dual-FTS5 search."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Sequence

from agent_hub.config import get_raw_dir

_SAFE_PREFIX_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_REF_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")

_RAW_INDEX_NAME = "raw_index.db"
_CHUNK_TARGET_BYTES = 4096
_CHUNK_MAX_BYTES = _CHUNK_TARGET_BYTES * 4
_RRF_K = 60
_DEFAULT_MAX_AGE_DAYS = 7
_PRUNE_THROTTLE_SECONDS = 3600.0

_INDEX_META_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA temp_store = MEMORY;

CREATE TABLE IF NOT EXISTS raw_docs (
    ref_id       TEXT PRIMARY KEY,
    prefix       TEXT NOT NULL,
    session_id   TEXT,
    project_root TEXT,
    content      TEXT NOT NULL,
    created_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_chunks (
    chunk_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_id       TEXT NOT NULL,
    chunk_idx    INTEGER NOT NULL,
    start_line   INTEGER NOT NULL,
    end_line     INTEGER NOT NULL,
    session_id   TEXT,
    project_root TEXT,
    content      TEXT NOT NULL,
    created_at   REAL NOT NULL,
    UNIQUE(ref_id, chunk_idx)
);
"""

_INDEX_INDEXES_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_raw_docs_session
    ON raw_docs(session_id);
CREATE INDEX IF NOT EXISTS idx_raw_docs_project
    ON raw_docs(project_root);
CREATE INDEX IF NOT EXISTS idx_raw_docs_created
    ON raw_docs(created_at);

CREATE INDEX IF NOT EXISTS idx_raw_chunks_ref
    ON raw_chunks(ref_id);
CREATE INDEX IF NOT EXISTS idx_raw_chunks_session
    ON raw_chunks(session_id);
CREATE INDEX IF NOT EXISTS idx_raw_chunks_project
    ON raw_chunks(project_root);
CREATE INDEX IF NOT EXISTS idx_raw_chunks_created
    ON raw_chunks(created_at);
"""

_INDEX_FTS_PORTER_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS raw_fts_porter USING fts5(
    ref_id UNINDEXED,
    chunk_idx UNINDEXED,
    start_line UNINDEXED,
    end_line UNINDEXED,
    session_id UNINDEXED,
    project_root UNINDEXED,
    content,
    tokenize='porter unicode61'
);
"""

_INDEX_FTS_TRIGRAM_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS raw_fts_trigram USING fts5(
    ref_id UNINDEXED,
    chunk_idx UNINDEXED,
    start_line UNINDEXED,
    end_line UNINDEXED,
    session_id UNINDEXED,
    project_root UNINDEXED,
    content,
    tokenize='trigram'
);
"""


def _sanitize_prefix(prefix: str) -> str:
    cleaned = _SAFE_PREFIX_RE.sub("_", prefix.strip()).strip("_-")
    return cleaned or "raw"


def _normalize_session_id(session_id: str | None) -> str | None:
    if session_id is None:
        return None
    cleaned = str(session_id).strip()
    return cleaned or None


def _normalize_project_root(project_root: str | Path | None) -> str | None:
    if project_root is None:
        return None
    raw = str(project_root).strip()
    if not raw:
        return None
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return raw


def _resolve_raw_path(ref_id: str) -> Path | None:
    if not ref_id or not _SAFE_REF_ID_RE.match(ref_id):
        return None
    raw_dir = get_raw_dir().resolve()
    candidate = (raw_dir / f"{ref_id}.txt").resolve()
    if candidate.parent != raw_dir:
        return None
    return candidate


def _get_index_db_path() -> Path:
    return get_raw_dir() / _RAW_INDEX_NAME


_INITIALIZED_INDEX_DBS: dict[str, bool] = {}
_INDEX_DB_CAPS: dict[str, tuple[bool, bool]] = {}
_LAST_PRUNE_AT: dict[str, float] = {}
_RAW_THROTTLE_COUNTS: dict[tuple[str, str], int] = {}

_THROTTLE_NORMAL_MAX = 3
_THROTTLE_REDUCED_MAX = 6


def _throttle_key(session_id: str | None) -> tuple[str, str]:
    raw_dir = get_raw_dir()
    try:
        dir_key = str(raw_dir.resolve())
    except OSError:
        dir_key = str(raw_dir)
    sid_key = _normalize_session_id(session_id) or "default"
    return (dir_key, sid_key)


def reset_raw_throttle(session_id: str | None = None) -> None:
    """Reset progressive query throttling counters (all sessions or a specific session)."""
    if session_id is None:
        _RAW_THROTTLE_COUNTS.clear()
        return
    key = _throttle_key(session_id)
    _RAW_THROTTLE_COUNTS.pop(key, None)


def _advance_raw_throttle(
    session_id: str | None = None,
    bypass: bool = False,
) -> tuple[int, str]:
    key = _throttle_key(session_id)
    count = _RAW_THROTTLE_COUNTS.get(key, 0) + 1
    _RAW_THROTTLE_COUNTS[key] = count
    if bypass:
        return count, "normal"
    if count <= _THROTTLE_NORMAL_MAX:
        return count, "normal"
    if count <= _THROTTLE_REDUCED_MAX:
        return count, "reduced"
    return count, "throttled"


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl_type: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def _open_index_db() -> tuple[sqlite3.Connection, bool]:
    """Open raw_index.db in WAL mode and return ``(conn, fts5_available)``."""
    db_path = _get_index_db_path()
    db_key = str(db_path)
    if db_key in _INITIALIZED_INDEX_DBS and db_path.is_file():
        try:
            conn = sqlite3.connect(db_key, timeout=5.0)
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA temp_store = MEMORY")
            return conn, _INITIALIZED_INDEX_DBS[db_key]
        except sqlite3.DatabaseError:
            _INITIALIZED_INDEX_DBS.pop(db_key, None)
            _INDEX_DB_CAPS.pop(db_key, None)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(db_key, timeout=5.0)
        conn.executescript(_INDEX_META_SCHEMA)
    except sqlite3.DatabaseError:
        try:
            db_path.unlink(missing_ok=True)
        except OSError:
            pass
        conn = sqlite3.connect(db_key, timeout=5.0)
        conn.executescript(_INDEX_META_SCHEMA)

    _ensure_column(conn, "raw_docs", "project_root", "TEXT")
    _ensure_column(conn, "raw_chunks", "project_root", "TEXT")
    conn.executescript(_INDEX_INDEXES_SCHEMA)

    porter_ok = True
    try:
        conn.execute(_INDEX_FTS_PORTER_SCHEMA)
    except sqlite3.OperationalError:
        porter_ok = False

    trigram_ok = True
    try:
        conn.execute(_INDEX_FTS_TRIGRAM_SCHEMA)
    except sqlite3.OperationalError:
        trigram_ok = False

    conn.commit()
    fts_ok = porter_ok or trigram_ok
    _INITIALIZED_INDEX_DBS[db_key] = fts_ok
    _INDEX_DB_CAPS[db_key] = (porter_ok, trigram_ok)
    return conn, fts_ok


def _update_fence_state(
    line: str,
    in_fence: tuple[str, int] | None,
) -> tuple[tuple[str, int] | None, bool]:
    """Track markdown code fence boundaries; return ``(next_state, opened_here)``."""
    match = _FENCE_RE.match(line)
    if not match:
        return in_fence, False

    marker = match.group(1)
    rest = match.group(2)
    fence_char = marker[0]
    fence_len = len(marker)

    if in_fence is None:
        # In CommonMark, backtick fence info strings cannot contain backticks (inline span).
        if fence_char == "`" and "`" in rest:
            return None, False
        return (fence_char, fence_len), True

    open_char, open_len = in_fence
    if fence_char == open_char and fence_len >= open_len and not rest.strip():
        return None, False
    return in_fence, False


def _chunk_lines_fence_safe(
    content: str,
    target_bytes: int = _CHUNK_TARGET_BYTES,
    max_bytes: int = _CHUNK_MAX_BYTES,
) -> list[tuple[int, int, str]]:
    """Split normalized text into ~4 KB line-aware chunks without splitting inside code fences."""
    lines = content.splitlines()
    if not lines:
        return []

    target = max(256, int(target_bytes))
    hard_cap = max(target, int(max_bytes))
    chunks: list[tuple[int, int, str]] = []

    buf: list[str] = []
    buf_bytes = 0
    start_line = 1
    in_fence: tuple[str, int] | None = None

    for line_no, line in enumerate(lines, start=1):
        line_bytes = len(line.encode("utf-8", errors="replace")) + 1
        next_fence, opened_here = _update_fence_state(line, in_fence)

        # Flush before starting a new block/fence when budget would be exceeded.
        if buf:
            exceeds_target = buf_bytes + line_bytes > target
            exceeds_hard = buf_bytes + line_bytes > hard_cap
            near_target_for_fence = opened_here and buf_bytes >= int(target * 0.75)
            if exceeds_hard or (in_fence is None and (exceeds_target or near_target_for_fence)):
                chunks.append((start_line, line_no - 1, "\n".join(buf)))
                buf = []
                buf_bytes = 0
                start_line = line_no

        buf.append(line)
        buf_bytes += line_bytes
        closed_here = in_fence is not None and next_fence is None
        in_fence = next_fence

        # Flush right after closing a fence if the chunk already reached target size.
        if closed_here and buf_bytes >= target:
            chunks.append((start_line, line_no, "\n".join(buf)))
            buf = []
            buf_bytes = 0
            start_line = line_no + 1

    if buf:
        chunks.append((start_line, len(lines), "\n".join(buf)))

    return chunks


def _insert_chunks_for_doc(
    conn: sqlite3.Connection,
    ref_id: str,
    content: str,
    session_id: str | None,
    project_root: str | None,
    created_at: float,
    fts_ok: bool,
    porter_ok: bool,
    trigram_ok: bool,
) -> None:
    chunks = _chunk_lines_fence_safe(content)
    sid_fts = session_id or ""
    proj_fts = project_root or ""
    for chunk_idx, (start_line, end_line, chunk_text) in enumerate(chunks):
        conn.execute(
            """
            INSERT INTO raw_chunks (
                ref_id, chunk_idx, start_line, end_line,
                session_id, project_root, content, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ref_id, chunk_idx, start_line, end_line, session_id, project_root, chunk_text, created_at),
        )
        if fts_ok and porter_ok:
            conn.execute(
                """
                INSERT INTO raw_fts_porter (
                    ref_id, chunk_idx, start_line, end_line,
                    session_id, project_root, content
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ref_id, chunk_idx, start_line, end_line, sid_fts, proj_fts, chunk_text),
            )
        if fts_ok and trigram_ok:
            conn.execute(
                """
                INSERT INTO raw_fts_trigram (
                    ref_id, chunk_idx, start_line, end_line,
                    session_id, project_root, content
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ref_id, chunk_idx, start_line, end_line, sid_fts, proj_fts, chunk_text),
            )


def _index_raw_document(
    ref_id: str,
    prefix: str,
    content: str,
    session_id: str | None = None,
    project_root: str | None = None,
) -> None:
    norm_sid = _normalize_session_id(session_id)
    norm_proj = _normalize_project_root(project_root)
    try:
        conn, fts_ok = _open_index_db()
    except sqlite3.Error:
        return
    db_key = str(_get_index_db_path())
    porter_ok, trigram_ok = _INDEX_DB_CAPS.get(db_key, (fts_ok, fts_ok))
    now = time.time()
    try:
        with conn:
            row = conn.execute(
                "SELECT created_at FROM raw_docs WHERE ref_id = ?",
                (ref_id,),
            ).fetchone()
            if row is not None:
                has_chunks = conn.execute(
                    "SELECT 1 FROM raw_chunks WHERE ref_id = ? LIMIT 1",
                    (ref_id,),
                ).fetchone()
                if has_chunks is not None:
                    return
                _insert_chunks_for_doc(
                    conn=conn,
                    ref_id=ref_id,
                    content=content,
                    session_id=norm_sid,
                    project_root=norm_proj,
                    created_at=float(row[0]),
                    fts_ok=fts_ok,
                    porter_ok=porter_ok,
                    trigram_ok=trigram_ok,
                )
                return

            conn.execute(
                """
                INSERT INTO raw_docs (ref_id, prefix, session_id, project_root, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ref_id, prefix, norm_sid, norm_proj, content, now),
            )
            _insert_chunks_for_doc(
                conn=conn,
                ref_id=ref_id,
                content=content,
                session_id=norm_sid,
                project_root=norm_proj,
                created_at=now,
                fts_ok=fts_ok,
                porter_ok=porter_ok,
                trigram_ok=trigram_ok,
            )
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def _escape_fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _make_fts_query(query: str) -> str:
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return ""
    unique: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            unique.append(_escape_fts_phrase(tok))
    return " OR ".join(unique)


def _make_trigram_query(query: str) -> str:
    needle = query.strip()
    if len(needle) < 3:
        return ""
    candidates: list[str] = [needle]
    for part in needle.split():
        if len(part) >= 3:
            candidates.append(part)
    for tok in _TOKEN_RE.findall(needle):
        if len(tok) >= 3:
            candidates.append(tok)
    unique: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        low = cand.lower()
        if low not in seen:
            seen.add(low)
            unique.append(_escape_fts_phrase(cand))
    return " OR ".join(unique)


def _linear_snippet(
    content: str,
    tokens: list[str],
    base_line: int = 1,
    max_chars: int = 200,
) -> str:
    lines = content.splitlines()
    if not lines:
        return ""
    low_tokens = [t.lower() for t in tokens if t]
    for offset, line in enumerate(lines):
        low = line.lower()
        if any(tok in low for tok in low_tokens):
            snippet = f"L{base_line + offset}: {line.strip()}"
            return snippet[:max_chars]
    snippet = f"L{base_line}: {lines[0].strip()}"
    return snippet[:max_chars]


def _build_scope_clauses(
    session_id: str | None,
    project_root: str | None,
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if session_id is not None:
        clauses.append("session_id = ?")
        params.append(session_id)
    if project_root is not None:
        clauses.append("project_root = ?")
        params.append(project_root)
    return clauses, params


def _search_linear_fallback(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    session_id: str | None,
    project_root: str | None = None,
    snippet_max_chars: int = 200,
) -> tuple[list[dict[str, Any]], int]:
    total_row = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(content)), 0) FROM raw_docs"
    ).fetchone()
    total_chars = int(total_row[0]) if total_row and total_row[0] is not None else 0

    clauses, params = _build_scope_clauses(session_id, project_root)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    has_chunks = conn.execute("SELECT 1 FROM raw_chunks LIMIT 1").fetchone() is not None
    if has_chunks:
        rows = conn.execute(
            f"""
            SELECT ref_id, start_line, end_line, session_id, project_root, content
            FROM raw_chunks
            {where_sql}
            """,
            params,
        ).fetchall()
    else:
        doc_rows = conn.execute(
            f"""
            SELECT ref_id, session_id, project_root, content
            FROM raw_docs
            {where_sql}
            """,
            params,
        ).fetchall()
        rows = [
            (r_id, 1, max(1, len(str(content).splitlines())), r_sid, r_proj, content)
            for r_id, r_sid, r_proj, content in doc_rows
        ]

    tokens = [t.lower() for t in _TOKEN_RE.findall(query)]
    needle = query.strip().lower()
    scored: list[dict[str, Any]] = []

    for r_id, s_line, e_line, r_sid, r_proj, content in rows:
        text = str(content)
        low = text.lower()
        score = 0.0
        if needle and needle in low:
            score += 2.0
        for tok in tokens:
            cnt = low.count(tok)
            if cnt > 0:
                score += 1.0 + min(cnt, 20) * 0.1
        if score > 0:
            scored.append(
                {
                    "ref_id": str(r_id),
                    "score": round(score, 6),
                    "snippet": _linear_snippet(
                        text,
                        tokens or [query.strip()],
                        base_line=int(s_line),
                        max_chars=snippet_max_chars,
                    ),
                    "session_id": str(r_sid) if r_sid else None,
                    "project_root": str(r_proj) if r_proj else None,
                    "start_line": int(s_line),
                    "end_line": int(e_line),
                }
            )

    scored.sort(key=lambda item: (-item["score"], item["ref_id"], item["start_line"]))
    return scored[:limit], total_chars


def _query_fts_table(
    conn: sqlite3.Connection,
    table_name: str,
    fts_query: str,
    session_id: str | None,
    project_root: str | None,
    fetch_limit: int,
    snippet_tokens: int = 18,
) -> list[tuple[Any, ...]]:
    clauses = [f"{table_name} MATCH ?"]
    params: list[Any] = [fts_query]
    scope_clauses, scope_params = _build_scope_clauses(session_id, project_root)
    clauses.extend(scope_clauses)
    params.extend(scope_params)
    params.append(fetch_limit)

    where_sql = " AND ".join(clauses)
    return conn.execute(
        f"""
        SELECT ref_id, chunk_idx, start_line, end_line, session_id, project_root,
               snippet({table_name}, 6, '[', ']', '...', {int(snippet_tokens)}),
               bm25({table_name})
        FROM {table_name}
        WHERE {where_sql}
        ORDER BY bm25({table_name}) ASC
        LIMIT ?
        """,
        params,
    ).fetchall()


def _merge_rrf_rankings(
    ranked_lists: list[list[tuple[Any, ...]]],
    limit: int,
    snippet_max_chars: int = 200,
) -> list[dict[str, Any]]:
    """Fuse ranked FTS5 result lists using Reciprocal Rank Fusion: sum 1 / (60 + rank)."""
    merged: dict[tuple[str, int], dict[str, Any]] = {}
    for rows in ranked_lists:
        for rank, row in enumerate(rows, start=1):
            r_id, c_idx, s_line, e_line, r_sid, r_proj, snip, _raw_bm25 = row
            key = (str(r_id), int(c_idx))
            entry = merged.get(key)
            clean_snip = " ".join(str(snip).splitlines()).strip()
            if len(clean_snip) > snippet_max_chars:
                clean_snip = clean_snip[: max(0, snippet_max_chars - 3)] + "..."
            if entry is None:
                entry = {
                    "ref_id": str(r_id),
                    "score": 0.0,
                    "snippet": clean_snip,
                    "session_id": str(r_sid) if r_sid else None,
                    "project_root": str(r_proj) if r_proj else None,
                    "start_line": int(s_line),
                    "end_line": int(e_line),
                }
                merged[key] = entry
            entry["score"] += 1.0 / (_RRF_K + rank)

    ordered = sorted(
        merged.values(),
        key=lambda item: (-item["score"], item["ref_id"], item["start_line"]),
    )[:limit]
    for item in ordered:
        item["score"] = round(float(item["score"]), 6)
    return ordered


def search_raw_bm25(
    query: str,
    limit: int = 8,
    session_id: str | None = None,
    project_root: str | Path | None = None,
    _throttle_bypass: bool = False,
) -> dict[str, Any]:
    """Search indexed raw chunks with dual FTS5 (Porter + Trigram) RRF or linear fallback."""
    needle = (query or "").strip()
    bound = max(1, int(limit))
    norm_sid = _normalize_session_id(session_id)
    norm_proj = _normalize_project_root(project_root)

    if not needle:
        msg = "[RAW_SEARCH: (empty) | results: 0]"
        return {
            "text": msg,
            "results": [],
            "engine": "none",
            "raw_chars": 0,
            "returned_chars": len(msg),
            "found": False,
            "match_count": 0,
        }

    db_path = _get_index_db_path()
    if not db_path.is_file():
        msg = f"[RAW_SEARCH: {needle} | engine: none | results: 0]"
        return {
            "text": msg,
            "results": [],
            "engine": "none",
            "raw_chars": 0,
            "returned_chars": len(msg),
            "found": False,
            "match_count": 0,
        }

    if _throttle_bypass:
        throttle_count = _RAW_THROTTLE_COUNTS.get(_throttle_key(norm_sid), 0)
        throttle_band = "normal"
    else:
        throttle_count, throttle_band = _advance_raw_throttle(norm_sid, bypass=False)

    if throttle_band == "throttled":
        nudge = (
            f"[RAW_THROTTLE: query #{throttle_count} in session '{norm_sid or 'default'}' — "
            "single-query search throttled. Use hub_raw(..., queries=[...]) for batch lookup "
            "or pass explicit start_line/end_line slice.]"
        )
        return {
            "text": nudge,
            "results": [],
            "engine": "throttled",
            "raw_chars": 0,
            "returned_chars": len(nudge),
            "found": False,
            "match_count": 0,
            "throttled": True,
            "throttle_band": "throttled",
            "throttle_count": throttle_count,
        }

    effective_bound = min(bound, 3) if throttle_band == "reduced" else bound
    snippet_tokens = 10 if throttle_band == "reduced" else 18
    snippet_chars = 100 if throttle_band == "reduced" else 200

    conn, fts_ok = _open_index_db()
    results: list[dict[str, Any]] = []
    engine = "fts5" if fts_ok else "linear"
    total_chars = 0

    try:
        total_row = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(content)), 0) FROM raw_docs"
        ).fetchone()
        total_chars = int(total_row[0]) if total_row and total_row[0] is not None else 0

        if fts_ok:
            db_key = str(db_path)
            porter_ok, trigram_ok = _INDEX_DB_CAPS.get(db_key, (True, True))
            porter_query = _make_fts_query(needle) if porter_ok else ""
            trigram_query = _make_trigram_query(needle) if trigram_ok else ""

            if not porter_query and not trigram_query:
                engine = "linear"
                results, total_chars = _search_linear_fallback(
                    conn,
                    needle,
                    effective_bound,
                    norm_sid,
                    norm_proj,
                    snippet_max_chars=snippet_chars,
                )
            else:
                fetch_limit = max(effective_bound * 4, 32)
                ranked_lists: list[list[tuple[Any, ...]]] = []
                any_fts_ran = False

                if porter_query:
                    try:
                        ranked_lists.append(
                            _query_fts_table(
                                conn,
                                "raw_fts_porter",
                                porter_query,
                                norm_sid,
                                norm_proj,
                                fetch_limit,
                                snippet_tokens=snippet_tokens,
                            )
                        )
                        any_fts_ran = True
                    except sqlite3.OperationalError:
                        pass

                if trigram_query:
                    try:
                        ranked_lists.append(
                            _query_fts_table(
                                conn,
                                "raw_fts_trigram",
                                trigram_query,
                                norm_sid,
                                norm_proj,
                                fetch_limit,
                                snippet_tokens=snippet_tokens,
                            )
                        )
                        any_fts_ran = True
                    except sqlite3.OperationalError:
                        pass

                if any_fts_ran:
                    results = _merge_rrf_rankings(
                        ranked_lists,
                        effective_bound,
                        snippet_max_chars=snippet_chars,
                    )
                else:
                    engine = "linear"
                    results, total_chars = _search_linear_fallback(
                        conn,
                        needle,
                        effective_bound,
                        norm_sid,
                        norm_proj,
                        snippet_max_chars=snippet_chars,
                    )
        else:
            results, total_chars = _search_linear_fallback(
                conn,
                needle,
                effective_bound,
                norm_sid,
                norm_proj,
                snippet_max_chars=snippet_chars,
            )
    finally:
        conn.close()

    if not results:
        text = f"[RAW_SEARCH: {needle} | engine: {engine} | results: 0]"
    else:
        lines = [f"[RAW_SEARCH: {needle} | engine: {engine} | results: {len(results)}]"]
        for item in results:
            lines.append(
                f"- ref_id={item['ref_id']} lines={item['start_line']}-{item['end_line']} "
                f"score={item['score']:.4f}: {item['snippet']}"
            )
        text = "\n".join(lines)

    if throttle_band == "reduced":
        warn = (
            f"[RAW_THROTTLE: call #{throttle_count} in session — reduced limit/snippet; "
            "prefer hub_raw(..., queries=[...]) to batch queries.]"
        )
        text = f"{warn}\n{text}"

    return {
        "text": text,
        "results": results,
        "engine": engine,
        "raw_chars": total_chars,
        "returned_chars": len(text),
        "found": bool(results),
        "match_count": len(results),
        "throttled": False,
        "throttle_band": throttle_band,
        "throttle_count": throttle_count,
    }


def prune_raw_store(max_age_days: float = _DEFAULT_MAX_AGE_DAYS) -> dict[str, int]:
    """Delete expired raw `.txt` files and SQLite rows older than ``max_age_days``."""
    age_days = max(0.0, float(max_age_days))
    cutoff = time.time() - (age_days * 86400.0)
    raw_dir = get_raw_dir()
    db_path = _get_index_db_path()

    deleted_files = 0
    deleted_docs = 0
    deleted_chunks = 0
    expired_refs: set[str] = set()

    if raw_dir.is_dir():
        for txt_path in raw_dir.glob("*.txt"):
            try:
                if txt_path.stat().st_mtime < cutoff:
                    expired_refs.add(txt_path.stem)
                    txt_path.unlink(missing_ok=True)
                    deleted_files += 1
            except OSError:
                pass

    if db_path.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn, fts_ok = _open_index_db()
            db_key = str(db_path)
            porter_ok, trigram_ok = _INDEX_DB_CAPS.get(db_key, (fts_ok, fts_ok))
            with conn:
                rows = conn.execute(
                    "SELECT ref_id FROM raw_docs WHERE created_at < ?",
                    (cutoff,),
                ).fetchall()
                for (r_id,) in rows:
                    expired_refs.add(str(r_id))

                if expired_refs:
                    placeholders = ",".join("?" for _ in expired_refs)
                    ref_list = sorted(expired_refs)

                    if fts_ok and porter_ok:
                        conn.execute(
                            f"DELETE FROM raw_fts_porter WHERE ref_id IN ({placeholders})",
                            ref_list,
                        )
                    if fts_ok and trigram_ok:
                        conn.execute(
                            f"DELETE FROM raw_fts_trigram WHERE ref_id IN ({placeholders})",
                            ref_list,
                        )
                    # Clean legacy v1 table if present.
                    has_legacy_fts = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_fts'"
                    ).fetchone()
                    if has_legacy_fts is not None:
                        conn.execute(
                            f"DELETE FROM raw_fts WHERE ref_id IN ({placeholders})",
                            ref_list,
                        )

                    cur_chunks = conn.execute(
                        f"DELETE FROM raw_chunks WHERE ref_id IN ({placeholders}) OR created_at < ?",
                        [*ref_list, cutoff],
                    )
                    deleted_chunks += max(0, cur_chunks.rowcount)

                    cur_docs = conn.execute(
                        f"DELETE FROM raw_docs WHERE ref_id IN ({placeholders})",
                        ref_list,
                    )
                    deleted_docs += max(0, cur_docs.rowcount)
                else:
                    cur_chunks = conn.execute(
                        "DELETE FROM raw_chunks WHERE created_at < ?",
                        (cutoff,),
                    )
                    deleted_chunks += max(0, cur_chunks.rowcount)
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()

    for ref_id in expired_refs:
        target = _resolve_raw_path(ref_id)
        if target is not None and target.is_file():
            try:
                target.unlink(missing_ok=True)
                deleted_files += 1
            except OSError:
                pass

    return {
        "deleted_files": deleted_files,
        "deleted_docs": deleted_docs,
        "deleted_chunks": deleted_chunks,
    }


def _maybe_prune_raw_store(max_age_days: float = _DEFAULT_MAX_AGE_DAYS) -> None:
    raw_dir = get_raw_dir()
    try:
        key = str(raw_dir.resolve())
    except OSError:
        key = str(raw_dir)
    now = time.time()
    last = _LAST_PRUNE_AT.get(key)
    if last is not None and (now - last) < _PRUNE_THROTTLE_SECONDS:
        return
    _LAST_PRUNE_AT[key] = now
    prune_raw_store(max_age_days=max_age_days)


def save_raw(
    content: str,
    prefix: str = "raw",
    session_id: str | None = None,
    project_root: str | Path | None = None,
) -> str:
    """Persist full raw text to ``get_raw_dir() / f'{ref_id}.txt'``, index chunks, and return ``ref_id``."""
    safe_prefix = _sanitize_prefix(prefix)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:12]
    ref_id = f"{safe_prefix}_{digest}"

    raw_dir = get_raw_dir()
    raw_dir.mkdir(parents=True, exist_ok=True)
    _maybe_prune_raw_store(max_age_days=_DEFAULT_MAX_AGE_DAYS)

    target = raw_dir / f"{ref_id}.txt"
    if not target.exists():
        target.write_text(normalized, encoding="utf-8", errors="replace", newline="\n")
    else:
        try:
            os.utime(target, None)
        except OSError:
            pass
    _index_raw_document(
        ref_id=ref_id,
        prefix=safe_prefix,
        content=normalized,
        session_id=session_id,
        project_root=project_root,
    )
    return ref_id


def read_raw(
    ref_id: str,
    start_line: int = 1,
    end_line: int = 120,
    query: str | None = None,
    max_lines: int | None = None,
    context_lines: int = 3,
    session_id: str | None = None,
    _throttle_bypass: bool = False,
) -> dict[str, Any]:
    """Read a 1-indexed inclusive line slice (or regex/substring query matches with context) from saved raw output."""
    target = _resolve_raw_path(ref_id)
    if target is None or not target.is_file():
        msg = f"[RAW_NOT_FOUND: {ref_id}]"
        return {
            "text": msg,
            "raw_chars": 0,
            "returned_chars": len(msg),
            "total_lines": 0,
            "found": False,
        }

    content = target.read_text(encoding="utf-8", errors="replace")
    lines = content.splitlines()
    total_lines = len(lines)

    start = max(1, int(start_line))
    end = max(start, int(end_line))

    if query is not None and query.strip():
        needle = query.strip()
        norm_sid = _normalize_session_id(session_id)
        if _throttle_bypass:
            throttle_count = _RAW_THROTTLE_COUNTS.get(_throttle_key(norm_sid), 0)
            throttle_band = "normal"
        else:
            throttle_count, throttle_band = _advance_raw_throttle(norm_sid, bypass=False)

        if throttle_band == "throttled":
            nudge = (
                f"[RAW_THROTTLE: query #{throttle_count} in session '{norm_sid or 'default'}' — "
                "single-query lookup throttled. Use hub_raw(..., queries=[...]) for batch lookup "
                "or pass explicit start_line/end_line slice.]"
            )
            return {
                "text": nudge,
                "raw_chars": len(content),
                "returned_chars": len(nudge),
                "total_lines": total_lines,
                "found": True,
                "match_count": 0,
                "throttled": True,
                "throttle_band": "throttled",
                "throttle_count": throttle_count,
            }

        bound = max(1, int(max_lines)) if max_lines is not None else max(1, end - start + 1)
        ctx = max(0, int(context_lines))
        if throttle_band == "reduced":
            bound = min(bound, 3)
            ctx = min(ctx, 1)

        try:
            pattern = re.compile(needle, re.IGNORECASE)
            matches = [
                (idx, line)
                for idx, line in enumerate(lines, start=1)
                if pattern.search(line)
            ]
        except re.error:
            low_needle = needle.lower()
            matches = [
                (idx, line)
                for idx, line in enumerate(lines, start=1)
                if low_needle in line.lower()
            ]
        total_matches = len(matches)
        shown = matches[:bound]
        if total_matches == 0:
            sliced = f"[QUERY: {needle} | matches: 0]"
        else:
            hunks: list[tuple[int, int]] = []
            for idx, _ in shown:
                h_start = max(1, idx - ctx)
                h_end = min(total_lines, idx + ctx)
                if hunks and h_start <= hunks[-1][1] + 1:
                    hunks[-1] = (hunks[-1][0], max(hunks[-1][1], h_end))
                else:
                    hunks.append((h_start, h_end))

            header = f"[QUERY: {needle} | matches: {total_matches} | shown: {len(shown)}]"
            body_lines: list[str] = []
            for hunk_idx, (h_start, h_end) in enumerate(hunks):
                if hunk_idx > 0:
                    body_lines.append("--")
                for line_no in range(h_start, h_end + 1):
                    body_lines.append(f"L{line_no}: {lines[line_no - 1]}")
            sliced = f"{header}\n" + "\n".join(body_lines)

        if throttle_band == "reduced":
            warn = (
                f"[RAW_THROTTLE: call #{throttle_count} in session — reduced matches/context; "
                "prefer hub_raw(..., queries=[...]) to batch queries.]"
            )
            sliced = f"{warn}\n{sliced}"

        return {
            "text": sliced,
            "raw_chars": len(content),
            "returned_chars": len(sliced),
            "total_lines": total_lines,
            "found": True,
            "match_count": total_matches,
            "throttled": False,
            "throttle_band": throttle_band,
            "throttle_count": throttle_count,
        }

    if total_lines == 0 or start > total_lines:
        sliced = ""
    else:
        sliced = "\n".join(lines[start - 1 : end])

    return {
        "text": sliced,
        "raw_chars": len(content),
        "returned_chars": len(sliced),
        "total_lines": total_lines,
        "found": True,
    }


def query_raw_batch(
    ref_id: str,
    queries: Sequence[str],
    start_line: int = 1,
    end_line: int = 120,
    context_lines: int = 3,
    limit: int = 8,
    session_id: str | None = None,
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Execute multiple queries in one call (counts as 1 throttle call, bypasses spam lock)."""
    clean_queries: list[str] = []
    seen: set[str] = set()
    for q in queries:
        if q is None:
            continue
        stripped = str(q).strip()
        if stripped and stripped not in seen:
            seen.add(stripped)
            clean_queries.append(stripped)

    if not clean_queries:
        msg = "[RAW_BATCH: (empty) | queries: 0]"
        return {
            "text": msg,
            "results": [],
            "raw_chars": 0,
            "returned_chars": len(msg),
            "found": False,
            "match_count": 0,
            "query_count": 0,
        }

    count, _ = _advance_raw_throttle(session_id=session_id, bypass=True)
    is_search = ref_id in ("", "*")
    sections: list[str] = [
        f"[RAW_BATCH: ref_id={ref_id or '*'} | queries={len(clean_queries)} | throttle_call={count}]"
    ]
    per_query: list[dict[str, Any]] = []
    max_raw_chars = 0
    total_matches = 0
    any_found = False

    for idx, q in enumerate(clean_queries, start=1):
        if is_search:
            sub = search_raw_bm25(
                query=q,
                limit=limit,
                session_id=session_id,
                project_root=project_root,
                _throttle_bypass=True,
            )
        else:
            sub = read_raw(
                ref_id=ref_id,
                start_line=start_line,
                end_line=end_line,
                query=q,
                context_lines=context_lines,
                session_id=session_id,
                _throttle_bypass=True,
            )
        per_query.append({"query": q, **sub})
        max_raw_chars = max(max_raw_chars, int(sub.get("raw_chars", 0)))
        total_matches += int(sub.get("match_count", 0))
        any_found = any_found or bool(sub.get("found", False))
        sections.append(f"## Query {idx}: {q}\n{sub['text']}")

    combined = "\n\n".join(sections)
    return {
        "text": combined,
        "results": per_query,
        "raw_chars": max_raw_chars,
        "returned_chars": len(combined),
        "found": any_found,
        "match_count": total_matches,
        "query_count": len(clean_queries),
        "throttle_count": count,
        "throttled": False,
    }
