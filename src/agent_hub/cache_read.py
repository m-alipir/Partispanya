"""Session-aware SQLite file read cache with dedup hits, unified diffs, and tier caps."""

from __future__ import annotations

import difflib
import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_hub.config import (
    CACHE_TTL_SECONDS,
    format_truncation_notice,
    get_cache_db_path,
    is_binary_extension,
    load_project_config,
    normalize_path,
)
from agent_hub.raw_store import save_raw

_SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS session_meta (
    session_id   TEXT PRIMARY KEY,
    step_counter INTEGER NOT NULL DEFAULT 0,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS read_cache (
    session_id TEXT NOT NULL,
    norm_path  TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    content    TEXT NOT NULL,
    step_num   INTEGER NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, norm_path)
);

CREATE INDEX IF NOT EXISTS idx_read_cache_updated
    ON read_cache(updated_at);
"""


@dataclass(frozen=True)
class CacheEntry:
    """Cached snapshot of a file read within a session."""

    session_id: str
    norm_path: str
    sha256: str
    content: str
    step_num: int
    updated_at: float


class ReadCache:
    """SQLite-backed per-session file read cache (WAL mode, TTL expiry)."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        ttl_seconds: int = CACHE_TTL_SECONDS,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_cache_db_path()
        self.ttl_seconds = ttl_seconds
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_and_init()

    def _open_and_init(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.executescript(_SCHEMA)
            return conn
        except sqlite3.DatabaseError:
            # Self-heal corrupt SQLite file instead of failing tool calls.
            try:
                self.db_path.unlink(missing_ok=True)
            except OSError:
                pass
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.executescript(_SCHEMA)
            return conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ReadCache:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def next_step(self, session_id: str) -> int:
        now = time.time()
        with self._conn:
            row = self._conn.execute(
                "SELECT step_counter FROM session_meta WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            step = (int(row[0]) + 1) if row else 1
            self._conn.execute(
                """
                INSERT INTO session_meta (session_id, step_counter, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    step_counter = excluded.step_counter,
                    updated_at = excluded.updated_at
                """,
                (session_id, step, now),
            )
        return step

    def get_entry(self, session_id: str, norm_path: str) -> CacheEntry | None:
        row = self._conn.execute(
            """
            SELECT session_id, norm_path, sha256, content, step_num, updated_at
            FROM read_cache
            WHERE session_id = ? AND norm_path = ?
            """,
            (session_id, norm_path),
        ).fetchone()
        if not row:
            return None

        entry = CacheEntry(
            session_id=str(row[0]),
            norm_path=str(row[1]),
            sha256=str(row[2]),
            content=str(row[3]),
            step_num=int(row[4]),
            updated_at=float(row[5]),
        )
        if self.ttl_seconds > 0 and (time.time() - entry.updated_at) > self.ttl_seconds:
            return None
        return entry

    def upsert_entry(
        self,
        session_id: str,
        norm_path: str,
        sha256: str,
        content: str,
        step_num: int,
    ) -> None:
        now = time.time()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO read_cache (session_id, norm_path, sha256, content, step_num, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, norm_path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    content = excluded.content,
                    step_num = excluded.step_num,
                    updated_at = excluded.updated_at
                """,
                (session_id, norm_path, sha256, content, step_num, now),
            )


def _format_binary_summary(file_path: Path) -> tuple[str, int]:
    stat = file_path.stat()
    size = stat.st_size
    ext = file_path.suffix.lower() or "(none)"
    digest_obj = hashlib.sha256()
    with file_path.open("rb") as fh:
        # Hash first 64 KiB for cheap identification on large media/binaries.
        digest_obj.update(fh.read(65_536))
    short_hash = digest_obj.hexdigest()[:12]
    summary = (
        f"[BINARY_FILE: {file_path.name} | ext={ext} | "
        f"size={size} bytes | sha256={short_hash}]"
    )
    return summary, size


def _apply_line_cap(
    content: str,
    lines: list[str],
    max_lines: int,
    prefix: str,
    start_line: int = 1,
) -> tuple[str, str | None]:
    total_lines = len(lines)
    end_idx = start_line - 1 + max_lines
    shown_lines = lines[start_line - 1 : end_idx]
    shown = len(shown_lines)
    ref_id = save_raw(content, prefix=prefix)
    next_start = min(start_line + shown, max(total_lines, 1))
    next_end = min(next_start + max_lines - 1, max(total_lines, next_start))
    notice = format_truncation_notice(
        ref_id,
        shown=shown,
        total=total_lines,
        next_start=next_start,
        next_end=next_end,
    )
    body = "\n".join(shown_lines)
    text = f"{body}\n{notice}" if body else notice
    return text, ref_id


def hub_read_file(
    path: str | Path,
    start_line: int | None = None,
    end_line: int | None = None,
    session_id: str = "default",
    force_full: bool = False,
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Read a file with session dedup, unified diff on change, and tier-capped truncation."""
    cfg = load_project_config(project_root)
    tier = cfg.tier
    max_lines = cfg.limits.read_max_lines

    norm_path = normalize_path(path)
    file_path = Path(norm_path)

    if not file_path.is_file():
        msg = f"[FILE_NOT_FOUND: {path}]"
        return {
            "text": msg,
            "raw_chars": 0,
            "returned_chars": len(msg),
            "cache_hit": False,
            "ref_id": None,
            "tier": tier,
        }

    if is_binary_extension(norm_path):
        summary, raw_size = _format_binary_summary(file_path)
        return {
            "text": summary,
            "raw_chars": raw_size,
            "returned_chars": len(summary),
            "cache_hit": False,
            "ref_id": None,
            "tier": tier,
        }

    content = file_path.read_text(encoding="utf-8", errors="replace")
    raw_chars = len(content)
    lines = content.splitlines()
    total_lines = len(lines)
    sha256 = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
    hash_prefix = sha256[:16]

    # Ranged read: bypass full-file dedup, enforce tier line cap unless force_full.
    if start_line is not None or end_line is not None:
        s = max(1, int(start_line) if start_line is not None else 1)
        e = int(end_line) if end_line is not None else total_lines
        e = max(s, e)
        requested_count = min(e, total_lines) - s + 1 if s <= total_lines else 0

        if not force_full and requested_count > max_lines:
            text, ref_id = _apply_line_cap(
                content, lines, max_lines=max_lines, prefix="read", start_line=s
            )
        else:
            ref_id = None
            text = "\n".join(lines[s - 1 : e]) if s <= total_lines else ""

        return {
            "text": text,
            "raw_chars": raw_chars,
            "returned_chars": len(text),
            "cache_hit": False,
            "ref_id": ref_id,
            "tier": tier,
        }

    # Full read: check session cache for dedup hit or unified diff.
    with ReadCache() as cache:
        existing = None if force_full else cache.get_entry(session_id, norm_path)

        if existing is not None:
            if existing.sha256 == sha256:
                tag = (
                    f"[CACHE_HIT §ref:{hash_prefix}§ — "
                    f"unchanged since step {existing.step_num}]"
                )
                return {
                    "text": tag,
                    "raw_chars": raw_chars,
                    "returned_chars": len(tag),
                    "cache_hit": True,
                    "ref_id": hash_prefix,
                    "tier": tier,
                }

            old_lines = existing.content.splitlines()
            diff_lines = list(
                difflib.unified_diff(
                    old_lines,
                    lines,
                    fromfile=f"a/{file_path.name}",
                    tofile=f"b/{file_path.name}",
                    lineterm="",
                )
            )
            diff_text = "\n".join(diff_lines)
            step = cache.next_step(session_id)
            cache.upsert_entry(session_id, norm_path, sha256, content, step)

            if diff_text and len(diff_text) < raw_chars:
                if len(diff_lines) > max_lines:
                    text, ref_id = _apply_line_cap(
                        diff_text, diff_lines, max_lines=max_lines, prefix="diff"
                    )
                else:
                    text, ref_id = diff_text, None
                return {
                    "text": text,
                    "raw_chars": raw_chars,
                    "returned_chars": len(text),
                    "cache_hit": False,
                    "ref_id": ref_id,
                    "tier": tier,
                }
        else:
            step = cache.next_step(session_id)
            cache.upsert_entry(session_id, norm_path, sha256, content, step)

    if not force_full and total_lines > max_lines:
        text, ref_id = _apply_line_cap(
            content, lines, max_lines=max_lines, prefix="read"
        )
    else:
        text, ref_id = content, None

    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": len(text),
        "cache_hit": False,
        "ref_id": ref_id,
        "tier": tier,
    }
