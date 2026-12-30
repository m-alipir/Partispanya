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
    is_binary_file,
    load_project_config,
    normalize_path,
    resolve_project_root,
)
from agent_hub.raw_store import read_raw, save_raw

_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA temp_store = MEMORY;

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
    full_seen  INTEGER NOT NULL DEFAULT 1,
    raw_ref    TEXT,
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
    full_seen: int = 1
    raw_ref: str | None = None


_INITIALIZED_CACHE_DBS: set[str] = set()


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

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(read_cache)").fetchall()
        }
        if "full_seen" not in cols:
            conn.execute(
                "ALTER TABLE read_cache ADD COLUMN full_seen INTEGER NOT NULL DEFAULT 1"
            )
        if "raw_ref" not in cols:
            conn.execute("ALTER TABLE read_cache ADD COLUMN raw_ref TEXT")
        conn.commit()

    def _apply_fast_pragmas(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")

    def _open_and_init(self) -> sqlite3.Connection:
        db_key = str(self.db_path)
        if db_key in _INITIALIZED_CACHE_DBS and self.db_path.is_file():
            try:
                conn = sqlite3.connect(db_key, timeout=5.0)
                self._apply_fast_pragmas(conn)
                return conn
            except sqlite3.DatabaseError:
                _INITIALIZED_CACHE_DBS.discard(db_key)

        try:
            conn = sqlite3.connect(db_key, timeout=5.0)
            conn.executescript(_SCHEMA)
            self._migrate_schema(conn)
            _INITIALIZED_CACHE_DBS.add(db_key)
            return conn
        except sqlite3.DatabaseError:
            # Self-heal corrupt SQLite file instead of failing tool calls.
            _INITIALIZED_CACHE_DBS.discard(db_key)
            try:
                self.db_path.unlink(missing_ok=True)
            except OSError:
                pass
            conn = sqlite3.connect(db_key, timeout=5.0)
            conn.executescript(_SCHEMA)
            self._migrate_schema(conn)
            _INITIALIZED_CACHE_DBS.add(db_key)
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
            SELECT session_id, norm_path, sha256, content, step_num, updated_at, full_seen, raw_ref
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
            full_seen=int(row[6]) if row[6] is not None else 1,
            raw_ref=str(row[7]) if row[7] is not None else None,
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
        full_seen: int = 1,
        raw_ref: str | None = None,
    ) -> None:
        now = time.time()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO read_cache (
                    session_id, norm_path, sha256, content, step_num, updated_at, full_seen, raw_ref
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, norm_path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    content = excluded.content,
                    step_num = excluded.step_num,
                    updated_at = excluded.updated_at,
                    full_seen = excluded.full_seen,
                    raw_ref = excluded.raw_ref
                """,
                (session_id, norm_path, sha256, content, step_num, now, int(full_seen), raw_ref),
            )

    def record_read(
        self,
        session_id: str,
        norm_path: str,
        sha256: str,
        content: str,
        full_seen: int = 1,
        raw_ref: str | None = None,
    ) -> int:
        """Increment session step and upsert read_cache in a single SQLite transaction."""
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
            self._conn.execute(
                """
                INSERT INTO read_cache (
                    session_id, norm_path, sha256, content, step_num, updated_at, full_seen, raw_ref
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, norm_path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    content = excluded.content,
                    step_num = excluded.step_num,
                    updated_at = excluded.updated_at,
                    full_seen = excluded.full_seen,
                    raw_ref = excluded.raw_ref
                """,
                (session_id, norm_path, sha256, content, step, now, int(full_seen), raw_ref),
            )
        return step

    def update_raw_ref(self, session_id: str, norm_path: str, raw_ref: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE read_cache
                SET raw_ref = ?
                WHERE session_id = ? AND norm_path = ?
                """,
                (raw_ref, session_id, norm_path),
            )

    def invalidate_on_compact(
        self,
        session_id: str,
        project_root: str | Path | None = None,
        agent_id: str | None = None,
    ) -> int:
        """Reset ``full_seen=0`` on matching rows so post-compact reads never return blind CACHE_HIT."""
        if project_root is not None:
            project_key = normalize_path(load_project_config(project_root).root)
            if agent_id is not None:
                pattern = f"{project_key}::{session_id}::{agent_id}::%"
            else:
                pattern = f"{project_key}::{session_id}::%"
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE read_cache
                    SET full_seen = 0
                    WHERE full_seen != 0 AND session_id LIKE ?
                    """,
                    (pattern,),
                )
        elif agent_id is not None:
            pattern = f"%::{session_id}::{agent_id}::%"
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE read_cache
                    SET full_seen = 0
                    WHERE full_seen != 0 AND session_id LIKE ?
                    """,
                    (pattern,),
                )
        else:
            pattern = f"%::{session_id}::%"
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE read_cache
                    SET full_seen = 0
                    WHERE full_seen != 0 AND (session_id = ? OR session_id LIKE ?)
                    """,
                    (session_id, pattern),
                )
        return max(0, int(cur.rowcount))


def invalidate_on_compact(
    session_id: str,
    project_root: str | Path | None = None,
    agent_id: str | None = None,
) -> int:
    """Reset ``full_seen=0`` for matching session rows after a ``/compact`` event."""
    with ReadCache() as cache:
        return cache.invalidate_on_compact(
            session_id=session_id,
            project_root=project_root,
            agent_id=agent_id,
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


def _build_cache_hit_result(
    cache: ReadCache,
    cache_key: str,
    entry_key: str,
    existing: CacheEntry,
    raw_content: str,
    raw_chars: int,
    tier: str,
) -> dict[str, Any]:
    """Return a CACHE_HIT payload while ensuring ``raw_ref`` resolves in ``raw_store``."""
    valid_ref = existing.raw_ref
    if not valid_ref or not read_raw(valid_ref, start_line=1, end_line=1).get("found", False):
        valid_ref = save_raw(raw_content, prefix="read")
        cache.update_raw_ref(cache_key, entry_key, valid_ref)
    tag = (
        f"[CACHE_HIT §ref:{valid_ref}§ — "
        f"unchanged since step {existing.step_num}]"
    )
    return {
        "text": tag,
        "raw_chars": raw_chars,
        "returned_chars": len(tag),
        "cache_hit": True,
        "ref_id": valid_ref,
        "tier": tier,
    }


def hub_read_file(
    path: str | Path,
    start_line: int | None = None,
    end_line: int | None = None,
    session_id: str = "default",
    force_full: bool = False,
    project_root: str | Path | None = None,
    agent_id: str = "default",
    context_generation: int = 0,
) -> dict[str, Any]:
    """Read a file with session dedup, unified diff on change, and tier-capped truncation."""
    effective_root = project_root if project_root is not None else resolve_project_root(path)
    cfg = load_project_config(effective_root)
    tier = cfg.tier
    max_lines = cfg.limits.read_max_lines
    project_key = normalize_path(cfg.root)
    cache_key = f"{project_key}::{session_id}::{agent_id}::{context_generation}"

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

    if is_binary_file(file_path):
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

    # Ranged read: range-aware dedup cache (never CACHE_HIT on truncated reads).
    if start_line is not None or end_line is not None:
        eff_start = max(1, int(start_line) if start_line is not None else 1)
        eff_end = int(end_line) if end_line is not None else total_lines
        eff_end = max(eff_start, eff_end)
        requested_count = min(eff_end, total_lines) - eff_start + 1 if eff_start <= total_lines else 0
        is_truncated = not force_full and requested_count > max_lines
        range_key = f"{norm_path}#L{eff_start}-{eff_end}"
        range_text = "\n".join(lines[eff_start - 1 : eff_end]) if eff_start <= total_lines else ""

        with ReadCache() as cache:
            existing = None if force_full else cache.get_entry(cache_key, range_key)
            if (
                not is_truncated
                and existing is not None
                and existing.sha256 == sha256
                and existing.full_seen == 1
            ):
                return _build_cache_hit_result(
                    cache,
                    cache_key,
                    range_key,
                    existing,
                    raw_content=range_text,
                    raw_chars=raw_chars,
                    tier=tier,
                )

            if is_truncated:
                text, ref_id = _apply_line_cap(
                    content, lines, max_lines=max_lines, prefix="read", start_line=eff_start
                )
                cache.record_read(
                    cache_key, range_key, sha256, text,
                    full_seen=0, raw_ref=ref_id,
                )
            else:
                text, ref_id = range_text, None
                cache.record_read(
                    cache_key, range_key, sha256, range_text,
                    full_seen=1, raw_ref=None,
                )

        return {
            "text": text,
            "raw_chars": raw_chars,
            "returned_chars": len(text),
            "cache_hit": False,
            "ref_id": ref_id,
            "tier": tier,
        }

    # Full read: check session cache for dedup hit or unified diff.
    is_truncated = not force_full and total_lines > max_lines
    with ReadCache() as cache:
        existing = None if force_full else cache.get_entry(cache_key, norm_path)

        if existing is not None:
            if existing.sha256 == sha256 and existing.full_seen == 1:
                return _build_cache_hit_result(
                    cache,
                    cache_key,
                    norm_path,
                    existing,
                    raw_content=content,
                    raw_chars=raw_chars,
                    tier=tier,
                )

            if existing.sha256 != sha256:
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
                if diff_text and len(diff_text) < raw_chars:
                    if len(diff_lines) > max_lines:
                        text, ref_id = _apply_line_cap(
                            diff_text, diff_lines, max_lines=max_lines, prefix="diff"
                        )
                        cache.record_read(
                            cache_key, norm_path, sha256, content,
                            full_seen=0, raw_ref=ref_id,
                        )
                    else:
                        text, ref_id = diff_text, None
                        cache.record_read(
                            cache_key, norm_path, sha256, content,
                            full_seen=1, raw_ref=None,
                        )
                    return {
                        "text": text,
                        "raw_chars": raw_chars,
                        "returned_chars": len(text),
                        "cache_hit": False,
                        "ref_id": ref_id,
                        "tier": tier,
                    }

        if is_truncated:
            text, ref_id = _apply_line_cap(
                content, lines, max_lines=max_lines, prefix="read"
            )
            cache.record_read(
                cache_key, norm_path, sha256, content,
                full_seen=0, raw_ref=ref_id,
            )
        else:
            text, ref_id = content, None
            cache.record_read(
                cache_key, norm_path, sha256, content,
                full_seen=1, raw_ref=None,
            )

    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": len(text),
        "cache_hit": False,
        "ref_id": ref_id,
        "tier": tier,
    }
