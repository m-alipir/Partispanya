"""Persistent raw output store backing hub_raw recovery slices."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from agent_hub.config import get_raw_dir

_SAFE_PREFIX_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_REF_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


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


def save_raw(content: str, prefix: str = "raw") -> str:
    """Persist full raw text to ``get_raw_dir() / f'{ref_id}.txt'`` and return ``ref_id``."""
    safe_prefix = _sanitize_prefix(prefix)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:12]
    ref_id = f"{safe_prefix}_{digest}"

    raw_dir = get_raw_dir()
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / f"{ref_id}.txt"
    if not target.exists():
        target.write_text(normalized, encoding="utf-8", errors="replace", newline="\n")
    return ref_id


def read_raw(ref_id: str, start_line: int = 1, end_line: int = 120) -> dict[str, Any]:
    """Read a 1-indexed inclusive line slice from a saved raw output."""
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
