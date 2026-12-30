"""Persistent raw output store backing hub_raw recovery slices."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from agent_hub.config import get_raw_dir

_SAFE_PREFIX_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_REF_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

_RAW_INDEX_NAME = "raw_index.db"

_INDEX_META_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA temp_store = MEMORY;

CREATE TABLE IF NOT EXISTS raw_docs (
    ref_id     TEXT PRIMARY KEY,
    prefix     TEXT NOT NULL,
    session_id TEXT,
    content    TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_docs_session
    ON raw_docs(session_id);
"""

_INDEX_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS raw_fts USING fts5(
    ref_id UNINDEXED,
    session_id UNINDEXED,
    content,
    tokenize='porter unicode61'
);
"""


def _sanitize_prefix(prefix: str) -> str:
    cleaned = _SAFE_PREFIX_RE.sub("_", prefix.strip()).strip("_-")
    return cleaned or "raw"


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

    fts_ok = True
    try:
        conn.execute(_INDEX_FTS_SCHEMA)
        conn.commit()
    except sqlite3.OperationalError:
        fts_ok = False
    _INITIALIZED_INDEX_DBS[db_key] = fts_ok
    return conn, fts_ok


def _index_raw_document(
    ref_id: str,
    prefix: str,
    content: str,
    session_id: str | None = None,
) -> None:
    try:
        conn, fts_ok = _open_index_db()
    except sqlite3.Error:
        return
    try:
        with conn:
            exists = conn.execute(
                "SELECT 1 FROM raw_docs WHERE ref_id = ?",
                (ref_id,),
            ).fetchone()
            if exists is not None:
                return
            conn.execute(
                """
                INSERT INTO raw_docs (ref_id, prefix, session_id, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ref_id, prefix, session_id, content, time.time()),
            )
            if fts_ok:
                conn.execute(
                    """
                    INSERT INTO raw_fts (ref_id, session_id, content)
                    VALUES (?, ?, ?)
                    """,
                    (ref_id, session_id or "", content),
                )
    except sqlite3.Error:
        pass
    finally:
        conn.close()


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
            unique.append(f'"{tok}"')
    return " OR ".join(unique)


def _linear_snippet(content: str, tokens: list[str], max_chars: int = 200) -> str:
    lines = content.splitlines()
    if not lines:
        return ""
    low_tokens = [t.lower() for t in tokens]
    for idx, line in enumerate(lines, start=1):
        low = line.lower()
        if any(tok in low for tok in low_tokens):
            snippet = f"L{idx}: {line.strip()}"
            return snippet[:max_chars]
    snippet = f"L1: {lines[0].strip()}"
    return snippet[:max_chars]


def _search_linear_fallback(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    session_id: str | None,
) -> tuple[list[dict[str, Any]], int]:
    if session_id is not None:
        rows = conn.execute(
            "SELECT ref_id, session_id, content FROM raw_docs WHERE session_id = ?",
            (session_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT ref_id, session_id, content FROM raw_docs"
        ).fetchall()

    tokens = [t.lower() for t in _TOKEN_RE.findall(query)]
    needle = query.strip().lower()
    total_chars = 0
    scored: list[dict[str, Any]] = []

    for r_id, r_sid, content in rows:
        text = str(content)
        total_chars += len(text)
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
                    "snippet": _linear_snippet(text, tokens or [query.strip()]),
                    "session_id": str(r_sid) if r_sid is not None else None,
                }
            )

    scored.sort(key=lambda item: (-item["score"], item["ref_id"]))
    return scored[:limit], total_chars


def search_raw_bm25(
    query: str,
    limit: int = 8,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Search indexed raw outputs with SQLite FTS5 BM25 (or linear fallback if FTS5 unavailable)."""
    needle = (query or "").strip()
    bound = max(1, int(limit))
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
            fts_query = _make_fts_query(needle)
            if fts_query:
                try:
                    if session_id is not None:
                        rows = conn.execute(
                            """
                            SELECT ref_id, session_id,
                                   snippet(raw_fts, 2, '[', ']', '...', 18),
                                   bm25(raw_fts)
                            FROM raw_fts
                            WHERE raw_fts MATCH ? AND session_id = ?
                            ORDER BY bm25(raw_fts) ASC
                            LIMIT ?
                            """,
                            (fts_query, session_id, bound),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT ref_id, session_id,
                                   snippet(raw_fts, 2, '[', ']', '...', 18),
                                   bm25(raw_fts)
                            FROM raw_fts
                            WHERE raw_fts MATCH ?
                            ORDER BY bm25(raw_fts) ASC
                            LIMIT ?
                            """,
                            (fts_query, bound),
                        ).fetchall()

                    for r_id, r_sid, snip, raw_score in rows:
                        # SQLite bm25() returns negative scores (more negative = better).
                        score = round(-float(raw_score), 6) if raw_score is not None else 0.0
                        clean_snip = " ".join(str(snip).splitlines()).strip()
                        results.append(
                            {
                                "ref_id": str(r_id),
                                "score": score,
                                "snippet": clean_snip,
                                "session_id": str(r_sid) if r_sid else None,
                            }
                        )
                except sqlite3.OperationalError:
                    engine = "linear"
                    results, total_chars = _search_linear_fallback(
                        conn, needle, bound, session_id
                    )
            else:
                engine = "linear"
                results, total_chars = _search_linear_fallback(
                    conn, needle, bound, session_id
                )
        else:
            results, total_chars = _search_linear_fallback(
                conn, needle, bound, session_id
            )
    finally:
        conn.close()

    if not results:
        text = f"[RAW_SEARCH: {needle} | engine: {engine} | results: 0]"
    else:
        lines = [f"[RAW_SEARCH: {needle} | engine: {engine} | results: {len(results)}]"]
        for item in results:
            lines.append(
                f"- ref_id={item['ref_id']} score={item['score']:.4f}: {item['snippet']}"
            )
        text = "\n".join(lines)

    return {
        "text": text,
        "results": results,
        "engine": engine,
        "raw_chars": total_chars,
        "returned_chars": len(text),
        "found": bool(results),
        "match_count": len(results),
    }


def save_raw(
    content: str,
    prefix: str = "raw",
    session_id: str | None = None,
) -> str:
    """Persist full raw text to ``get_raw_dir() / f'{ref_id}.txt'``, index it, and return ``ref_id``."""
    safe_prefix = _sanitize_prefix(prefix)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:12]
    ref_id = f"{safe_prefix}_{digest}"

    raw_dir = get_raw_dir()
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / f"{ref_id}.txt"
    if not target.exists():
        target.write_text(normalized, encoding="utf-8", errors="replace", newline="\n")
    _index_raw_document(ref_id=ref_id, prefix=safe_prefix, content=normalized, session_id=session_id)
    return ref_id


def read_raw(
    ref_id: str,
    start_line: int = 1,
    end_line: int = 120,
    query: str | None = None,
    max_lines: int | None = None,
    context_lines: int = 3,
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
        bound = max(1, int(max_lines)) if max_lines is not None else max(1, end - start + 1)
        ctx = max(0, int(context_lines))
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
        return {
            "text": sliced,
            "raw_chars": len(content),
            "returned_chars": len(sliced),
            "total_lines": total_lines,
            "found": True,
            "match_count": total_matches,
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
