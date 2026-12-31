"""Bounded Lessons Loop: append-only inbox + <=5000-char diff-approved consolidation.

Workflow:
1. Any agent/sub-agent records a raw candidate via `add_lesson_candidate()` when a concrete
   signal occurs (retry >= 1, user correction, FAIL -> PASS test fix, environment gotcha).
2. On a weekly schedule or lazy threshold (>=10 inbox items or >=7 days), `prepare_compaction()`
   deduplicates, scores, merges/evicts under the strict 5000-char ceiling, and stages a diff.
3. The user reviews the short diff and approves via `apply_staged_compaction()`, which backs up
   the previous `lessons.md` to `lessons-history/` before atomically replacing it.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from agent_hub.config import PROJECT_HUB_DIR, get_hub_home
from agent_hub.exec_filter import redact_secrets
from agent_hub.state_manager import _atomic_write_text, _resolve_root, _safe_read_json
from agent_hub.team_mode import sanitize_shared_payload

MAX_LESSONS_CHARS = 5000
CORE_INJECT_MAX_CHARS = 1500
DEFAULT_CONSOLIDATION_DAYS = 7
DEFAULT_INBOX_TRIGGER_COUNT = 10
MIN_LESSON_LEN = 12
MAX_SINGLE_LESSON_LEN = 260

LESSONS_MD_FILENAME = "lessons.md"
LESSONS_INBOX_FILENAME = "lessons-inbox.jsonl"
LESSONS_ARCHIVE_FILENAME = "lessons-inbox.archived.jsonl"
LESSONS_STAGED_FILENAME = "lessons-staged.json"
LESSONS_META_FILENAME = "lessons-meta.json"
LESSONS_HISTORY_DIRNAME = "lessons-history"

VALID_OUTCOMES = frozenset({"worked", "failed", "partial"})
VALID_SCOPES = frozenset({"project", "global"})

_BULLET_RE = re.compile(r"^\s*-\s+(?:\[([^\]]+)\]\s*)?(.*)$")
_META_TAG_RE = re.compile(r"\s*\((?:hits=(\d+)(?:,\s*)?)?(?:paths=([^)]+))?\)\s*$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9ğüşöçı]+", re.IGNORECASE)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _scope_dir(root: str | Path | None = None, scope: str = "project") -> Path:
    norm_scope = str(scope or "project").strip().lower()
    if norm_scope == "global":
        return get_hub_home()
    return _resolve_root(root) / PROJECT_HUB_DIR


def get_lessons_md_path(root: str | Path | None = None, scope: str = "project") -> Path:
    return _scope_dir(root, scope) / LESSONS_MD_FILENAME


def get_lessons_inbox_path(root: str | Path | None = None, scope: str = "project") -> Path:
    return _scope_dir(root, scope) / LESSONS_INBOX_FILENAME


def get_lessons_staged_path(root: str | Path | None = None, scope: str = "project") -> Path:
    return _scope_dir(root, scope) / LESSONS_STAGED_FILENAME


def get_lessons_meta_path(root: str | Path | None = None, scope: str = "project") -> Path:
    return _scope_dir(root, scope) / LESSONS_META_FILENAME


def get_lessons_history_dir(root: str | Path | None = None, scope: str = "project") -> Path:
    return _scope_dir(root, scope) / LESSONS_HISTORY_DIRNAME


def _clean_text(value: str, max_len: int = MAX_SINGLE_LESSON_LEN) -> str:
    sanitized = str(sanitize_shared_payload(redact_secrets(str(value or ""))))
    single = " ".join(sanitized.splitlines()).strip()
    if len(single) > max_len:
        single = single[: max_len - 3].rstrip() + "..."
    return single


def _normalize_fingerprint(text: str) -> str:
    tokens = [t for t in _NON_ALNUM_RE.split(text.lower()) if len(t) > 1]
    canonical = " ".join(tokens[:16])
    return hashlib.sha1(canonical.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _normalize_str_list(items: Iterable[str] | str | None, *, limit: int = 8) -> list[str]:
    if items is None:
        return []
    raw_items = [items] if isinstance(items, str) else list(items)
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        for part in str(raw).split(","):
            val = _clean_text(part, max_len=96).replace("\\", "/")
            if val and val.lower() not in seen:
                seen.add(val.lower())
                out.append(val)
                if len(out) >= limit:
                    return out
    return out


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    except OSError:
        return []
    return records


def _write_jsonl_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    _atomic_write_text(path, payload)


def add_lesson_candidate(
    root: str | Path | None = None,
    *,
    lesson: str,
    action: str = "",
    outcome: str = "worked",
    agent: str = "worker",
    model: str = "",
    scope: str = "project",
    paths: Iterable[str] | str | None = None,
    tags: Iterable[str] | str | None = None,
    evidence: str = "",
    priority: int = 1,
) -> dict[str, Any]:
    """Append a validated, sanitized lesson candidate to the inbox JSONL."""
    norm_scope = str(scope or "project").strip().lower()
    if norm_scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope {scope!r}; expected 'project' or 'global'.")

    cleaned_lesson = _clean_text(lesson, max_len=MAX_SINGLE_LESSON_LEN)
    if len(cleaned_lesson) < MIN_LESSON_LEN:
        raise ValueError(
            f"Lesson too short ({len(cleaned_lesson)} chars); provide at least {MIN_LESSON_LEN} concrete chars."
        )

    norm_outcome = str(outcome or "worked").strip().lower()
    if norm_outcome not in VALID_OUTCOMES:
        norm_outcome = "partial"

    norm_priority = max(1, min(5, int(priority)))
    record: dict[str, Any] = {
        "id": f"lsn_{uuid.uuid4().hex[:10]}",
        "ts": _utc_now_iso(),
        "agent": _clean_text(agent or "worker", max_len=40),
        "model": _clean_text(model or "", max_len=64),
        "scope": norm_scope,
        "paths": _normalize_str_list(paths, limit=6),
        "tags": _normalize_str_list(tags, limit=6),
        "action": _clean_text(action, max_len=160),
        "outcome": norm_outcome,
        "lesson": cleaned_lesson,
        "evidence": _clean_text(evidence, max_len=160),
        "priority": norm_priority,
        "fingerprint": _normalize_fingerprint(cleaned_lesson),
    }

    inbox_path = get_lessons_inbox_path(root, norm_scope)
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    with inbox_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    return {
        "ok": True,
        "record": record,
        "inbox_path": str(inbox_path),
    }


def list_lessons_inbox(
    root: str | Path | None = None,
    *,
    scope: str = "project",
) -> list[dict[str, Any]]:
    return _read_jsonl(get_lessons_inbox_path(root, scope))


def parse_lessons_md(text: str) -> list[dict[str, Any]]:
    """Parse structured `## Core` and `## Scoped` bullet items from `lessons.md`."""
    entries: list[dict[str, Any]] = []
    section = "core"
    for raw_line in (text or "").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith("## core"):
            section = "core"
            continue
        if low.startswith("## scoped"):
            section = "scoped"
            continue
        if stripped.startswith("#") or stripped.startswith(">"):
            continue
        m = _BULLET_RE.match(stripped)
        if not m:
            continue
        tag_raw = (m.group(1) or "").strip()
        body = (m.group(2) or "").strip()
        if not body or body.lower() in {"(none)", "none"}:
            continue
        hits = 1
        paths: list[str] = []
        meta_m = _META_TAG_RE.search(body)
        if meta_m:
            if meta_m.group(1):
                hits = max(1, int(meta_m.group(1)))
            if meta_m.group(2):
                paths = _normalize_str_list(meta_m.group(2), limit=6)
            body = body[: meta_m.start()].strip()
        tags = _normalize_str_list(tag_raw, limit=4) if tag_raw else []
        entries.append(
            {
                "section": section,
                "tags": tags,
                "paths": paths,
                "lesson": body,
                "hits": hits,
                "priority": 3 if section == "core" else 2,
                "evidence": "",
                "outcome": "worked",
                "fingerprint": _normalize_fingerprint(body),
                "source": "existing",
            }
        )
    return entries


def read_lessons_md(root: str | Path | None = None, *, scope: str = "project") -> dict[str, Any]:
    path = get_lessons_md_path(root, scope)
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    entries = parse_lessons_md(text)
    return {
        "path": str(path),
        "exists": path.is_file(),
        "chars": len(text),
        "max_chars": MAX_LESSONS_CHARS,
        "entries": entries,
        "text": text,
    }


def _score_entry(entry: dict[str, Any]) -> float:
    priority = float(entry.get("priority", 1) or 1)
    hits = float(entry.get("hits", 1) or 1)
    evidence_bonus = 2.0 if str(entry.get("evidence") or "").strip() else 0.0
    outcome = str(entry.get("outcome") or "worked").lower()
    outcome_bonus = 1.5 if outcome == "worked" else (1.0 if outcome == "failed" else 0.5)
    core_bonus = 3.0 if entry.get("section") == "core" else 0.0
    return priority * 10.0 + hits * 5.0 + evidence_bonus + outcome_bonus + core_bonus


def _format_entry_line(entry: dict[str, Any]) -> str:
    tags = entry.get("tags") or []
    tag_prefix = f"[{','.join(tags[:2])}] " if tags else ""
    lesson = _clean_text(str(entry.get("lesson") or ""), max_len=210)
    meta_parts: list[str] = []
    hits = int(entry.get("hits", 1) or 1)
    if hits > 1:
        meta_parts.append(f"hits={hits}")
    paths = entry.get("paths") or []
    if paths:
        meta_parts.append(f"paths={','.join(paths[:2])}")
    suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
    return f"- {tag_prefix}{lesson}{suffix}"


def _render_lessons_markdown(
    core_entries: list[dict[str, Any]],
    scoped_entries: list[dict[str, Any]],
    *,
    max_chars: int = MAX_LESSONS_CHARS,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Render `lessons.md` strictly within `max_chars`, returning (text, kept, evicted)."""
    header = (
        "# Lessons Learned\n"
        f"> Hard budget: {max_chars} chars. Auto-compacted from `.agent-hub/lessons-inbox.jsonl`.\n\n"
        "## Core\n"
    )
    scoped_header = "\n## Scoped\n"

    kept_core: list[dict[str, Any]] = []
    kept_scoped: list[dict[str, Any]] = []
    evicted: list[dict[str, Any]] = []

    core_lines: list[str] = []
    scoped_lines: list[str] = []

    # Reserve enough space for header + scoped_header
    def _current_text(c_lines: list[str], s_lines: list[str]) -> str:
        c_block = "\n".join(c_lines) if c_lines else "- (none)"
        s_block = "\n".join(s_lines) if s_lines else "- (none)"
        return f"{header}{c_block}\n{scoped_header}{s_block}\n"

    # Pack Core first (up to ~40% of budget or CORE_INJECT_MAX_CHARS)
    core_cap = min(max_chars - 200, max(CORE_INJECT_MAX_CHARS, int(max_chars * 0.45)))
    for entry in core_entries:
        line = _format_entry_line(entry)
        candidate_core = [*core_lines, line]
        candidate_text = _current_text(candidate_core, scoped_lines)
        if len(candidate_text) <= max_chars and len("\n".join(candidate_core)) <= core_cap:
            core_lines.append(line)
            kept_core.append(entry)
        else:
            # Demote overflow core items to scoped candidates before evicting
            scoped_entries = [entry, *scoped_entries]

    for entry in scoped_entries:
        line = _format_entry_line(entry)
        candidate_scoped = [*scoped_lines, line]
        candidate_text = _current_text(core_lines, candidate_scoped)
        if len(candidate_text) <= max_chars:
            scoped_lines.append(line)
            kept_scoped.append(entry)
        else:
            evicted.append(entry)

    final_text = _current_text(core_lines, scoped_lines)
    if len(final_text) > max_chars:
        final_text = final_text[:max_chars]
    return final_text, [*kept_core, *kept_scoped], evicted


def check_consolidation_due(
    root: str | Path | None = None,
    *,
    scope: str = "project",
    days_threshold: int = DEFAULT_CONSOLIDATION_DAYS,
    inbox_threshold: int = DEFAULT_INBOX_TRIGGER_COUNT,
) -> dict[str, Any]:
    """Check whether weekly/threshold compaction is due (lazy fallback trigger)."""
    inbox = list_lessons_inbox(root, scope=scope)
    meta = _safe_read_json(get_lessons_meta_path(root, scope), default={}) or {}
    last_ts_raw = str(meta.get("last_compacted_at") or "").strip()
    days_elapsed: float | None = None
    if last_ts_raw:
        try:
            dt = datetime.fromisoformat(last_ts_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            days_elapsed = max(0.0, (_utc_now() - dt).total_seconds() / 86400.0)
        except ValueError:
            days_elapsed = None

    inbox_count = len(inbox)
    due_by_count = inbox_count >= max(1, int(inbox_threshold))
    due_by_time = (
        inbox_count > 0
        and days_elapsed is not None
        and days_elapsed >= float(days_threshold)
    )
    due = due_by_count or due_by_time
    reason = ""
    if due_by_count:
        reason = f"{inbox_count} lesson candidate(s) queued (threshold={inbox_threshold})."
    elif due_by_time and days_elapsed is not None:
        reason = f"{days_elapsed:.1f} days since last compaction with {inbox_count} pending item(s)."

    return {
        "due": due,
        "inbox_count": inbox_count,
        "days_since_last_compact": round(days_elapsed, 2) if days_elapsed is not None else None,
        "last_compacted_at": last_ts_raw or None,
        "reason": reason,
    }


def prepare_compaction(
    root: str | Path | None = None,
    *,
    scope: str = "project",
    max_chars: int = MAX_LESSONS_CHARS,
    custom_content: str | None = None,
) -> dict[str, Any]:
    """Consolidate inbox + existing lessons under `max_chars` and stage a diff for approval."""
    budget = max(300, int(max_chars))
    current = read_lessons_md(root, scope=scope)
    current_text = str(current["text"])
    existing_entries = list(current["entries"])
    inbox_records = list_lessons_inbox(root, scope=scope)
    inbox_ids = [str(r.get("id") or "") for r in inbox_records if r.get("id")]

    added: list[str] = []
    merged: list[str] = []
    evicted_lessons: list[str] = []

    if custom_content is not None:
        proposed_text = str(sanitize_shared_payload(redact_secrets(custom_content))).strip() + "\n"
        if len(proposed_text) > budget:
            raise ValueError(
                f"Consolidated lessons exceed hard limit: {len(proposed_text)} > {budget} chars."
            )
    else:
        by_fp: dict[str, dict[str, Any]] = {}
        for item in existing_entries:
            fp = str(item.get("fingerprint") or _normalize_fingerprint(item["lesson"]))
            by_fp[fp] = dict(item)

        for rec in inbox_records:
            lesson_txt = _clean_text(str(rec.get("lesson") or ""))
            if len(lesson_txt) < MIN_LESSON_LEN:
                continue
            fp = str(rec.get("fingerprint") or _normalize_fingerprint(lesson_txt))
            if fp in by_fp:
                existing = by_fp[fp]
                existing["hits"] = int(existing.get("hits", 1) or 1) + 1
                existing["priority"] = max(
                    int(existing.get("priority", 1) or 1),
                    int(rec.get("priority", 1) or 1),
                )
                existing["tags"] = _normalize_str_list(
                    [*(existing.get("tags") or []), *(rec.get("tags") or [])], limit=4
                )
                existing["paths"] = _normalize_str_list(
                    [*(existing.get("paths") or []), *(rec.get("paths") or [])], limit=4
                )
                if rec.get("evidence") and not existing.get("evidence"):
                    existing["evidence"] = str(rec.get("evidence"))
                merged.append(lesson_txt)
            else:
                has_paths = bool(rec.get("paths"))
                is_core = (not has_paths) and int(rec.get("priority", 1) or 1) >= 2
                by_fp[fp] = {
                    "section": "core" if is_core else "scoped",
                    "tags": _normalize_str_list(rec.get("tags"), limit=4),
                    "paths": _normalize_str_list(rec.get("paths"), limit=4),
                    "lesson": lesson_txt,
                    "hits": 1,
                    "priority": int(rec.get("priority", 1) or 1),
                    "evidence": str(rec.get("evidence") or ""),
                    "outcome": str(rec.get("outcome") or "worked"),
                    "fingerprint": fp,
                    "source": "inbox",
                }
                added.append(lesson_txt)

        ranked = sorted(by_fp.values(), key=_score_entry, reverse=True)
        core_list = [e for e in ranked if e.get("section") == "core"]
        scoped_list = [e for e in ranked if e.get("section") != "core"]

        proposed_text, _kept, evicted = _render_lessons_markdown(
            core_list, scoped_list, max_chars=budget
        )
        evicted_lessons = [str(e.get("lesson") or "") for e in evicted]

    diff_lines = list(
        difflib.unified_diff(
            current_text.splitlines(),
            proposed_text.splitlines(),
            fromfile="lessons.md (current)",
            tofile="lessons.md (proposed)",
            lineterm="",
        )
    )
    diff_text = "\n".join(diff_lines) if diff_lines else "(no changes)"

    staged_payload = {
        "created_at": _utc_now_iso(),
        "scope": scope,
        "max_chars": budget,
        "current_chars": len(current_text),
        "proposed_chars": len(proposed_text),
        "added": added,
        "merged": merged,
        "evicted": evicted_lessons,
        "inbox_ids_consumed": inbox_ids,
        "diff": diff_text,
        "proposed_text": proposed_text,
    }
    staged_path = get_lessons_staged_path(root, scope)
    _atomic_write_text(staged_path, json.dumps(staged_payload, ensure_ascii=False, indent=2) + "\n")

    return {
        "ok": True,
        "staged_path": str(staged_path),
        "requires_approval": True,
        **staged_payload,
    }


def apply_staged_compaction(
    root: str | Path | None = None,
    *,
    scope: str = "project",
    approve: bool = True,
) -> dict[str, Any]:
    """Approve (or reject) a staged compaction, saving a snapshot backup before writing."""
    staged_path = get_lessons_staged_path(root, scope)
    staged = _safe_read_json(staged_path, default=None)
    if not isinstance(staged, dict) or "proposed_text" not in staged:
        return {
            "ok": False,
            "error": "No staged compaction found. Run `hub lessons compact` first.",
        }

    if not approve:
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": True, "applied": False, "discarded": True}

    proposed_text = str(staged["proposed_text"])
    max_chars = int(staged.get("max_chars") or MAX_LESSONS_CHARS)
    if len(proposed_text) > max_chars:
        raise ValueError(
            f"Staged compaction exceeds hard limit: {len(proposed_text)} > {max_chars} chars."
        )

    lessons_path = get_lessons_md_path(root, scope)
    backup_path: Path | None = None
    if lessons_path.is_file():
        history_dir = get_lessons_history_dir(root, scope)
        history_dir.mkdir(parents=True, exist_ok=True)
        ts_slug = _utc_now().strftime("%Y%m%dT%H%M%SZ")
        backup_path = history_dir / f"lessons_{ts_slug}.md"
        counter = 1
        while backup_path.exists():
            backup_path = history_dir / f"lessons_{ts_slug}_{counter}.md"
            counter += 1
        _atomic_write_text(
            backup_path, lessons_path.read_text(encoding="utf-8", errors="replace")
        )

    _atomic_write_text(lessons_path, proposed_text)

    # Archive consumed inbox entries so they aren't re-processed
    consumed_ids = set(staged.get("inbox_ids_consumed") or [])
    inbox_path = get_lessons_inbox_path(root, scope)
    if inbox_path.is_file() and consumed_ids:
        existing_inbox = _read_jsonl(inbox_path)
        remaining: list[dict[str, Any]] = []
        archived: list[dict[str, Any]] = []
        for rec in existing_inbox:
            if str(rec.get("id") or "") in consumed_ids:
                archived.append(rec)
            else:
                remaining.append(rec)
        if archived:
            archive_path = _scope_dir(root, scope) / LESSONS_ARCHIVE_FILENAME
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            with archive_path.open("a", encoding="utf-8") as fh:
                for rec in archived:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _write_jsonl_atomic(inbox_path, remaining)

    meta_path = get_lessons_meta_path(root, scope)
    meta = _safe_read_json(meta_path, default={}) or {}
    meta["last_compacted_at"] = _utc_now_iso()
    meta["chars"] = len(proposed_text)
    meta["max_chars"] = max_chars
    if backup_path is not None:
        meta["last_backup"] = str(backup_path)
    _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    try:
        staged_path.unlink(missing_ok=True)
    except OSError:
        pass

    return {
        "ok": True,
        "applied": True,
        "lessons_path": str(lessons_path),
        "chars": len(proposed_text),
        "max_chars": max_chars,
        "backup_path": str(backup_path) if backup_path else None,
        "consumed_inbox_count": len(consumed_ids),
    }


def rollback_lessons(
    root: str | Path | None = None,
    *,
    scope: str = "project",
    snapshot: str | None = None,
) -> dict[str, Any]:
    """Restore the latest (or named) snapshot from `lessons-history/`."""
    history_dir = get_lessons_history_dir(root, scope)
    if not history_dir.is_dir():
        return {"ok": False, "error": "No lessons history directory found."}

    if snapshot:
        target = history_dir / Path(snapshot).name
        if not target.is_file():
            return {"ok": False, "error": f"Snapshot not found: {snapshot}"}
    else:
        snapshots = sorted(history_dir.glob("lessons_*.md"))
        if not snapshots:
            return {"ok": False, "error": "No snapshots available in lessons-history."}
        target = snapshots[-1]

    restored_text = target.read_text(encoding="utf-8", errors="replace")
    lessons_path = get_lessons_md_path(root, scope)
    _atomic_write_text(lessons_path, restored_text)
    return {
        "ok": True,
        "restored_from": str(target),
        "lessons_path": str(lessons_path),
        "chars": len(restored_text),
    }


def get_lessons_context(
    root: str | Path | None = None,
    *,
    query: str | None = None,
    paths: Iterable[str] | str | None = None,
    max_chars: int = CORE_INJECT_MAX_CHARS,
    scope: str = "project",
) -> dict[str, Any]:
    """Return bounded `## Core` lessons plus query/path-matched `## Scoped` lessons."""
    data = read_lessons_md(root, scope=scope)
    entries = list(data["entries"])
    due_info = check_consolidation_due(root, scope=scope)

    core = [e for e in entries if e.get("section") == "core"]
    scoped = [e for e in entries if e.get("section") != "core"]

    norm_paths = [p.lower() for p in _normalize_str_list(paths, limit=10)]
    query_terms = [t for t in _NON_ALNUM_RE.split((query or "").lower()) if len(t) > 1]

    matched_scoped: list[dict[str, Any]] = []
    if norm_paths or query_terms:
        for entry in scoped:
            entry_paths = [str(p).lower() for p in (entry.get("paths") or [])]
            haystack = " ".join(
                [
                    str(entry.get("lesson") or "").lower(),
                    " ".join(str(t).lower() for t in (entry.get("tags") or [])),
                    " ".join(entry_paths),
                ]
            )
            path_hit = any(
                (np in ep or ep in np) for np in norm_paths for ep in entry_paths
            )
            term_hit = any(term in haystack for term in query_terms)
            if path_hit or term_hit:
                matched_scoped.append(entry)

    lines: list[str] = []
    if core:
        lines.append("## Core Lessons")
        for e in core:
            lines.append(_format_entry_line(e))
    if matched_scoped:
        lines.append("## Matched Scoped Lessons")
        for e in matched_scoped:
            lines.append(_format_entry_line(e))
    if due_info["due"]:
        lines.append(
            f"[LESSONS_COMPACT_DUE] {due_info['reason']} Run `hub lessons compact` to review diff."
        )

    raw_text = "\n".join(lines).strip()
    budget = max(120, int(max_chars))
    if len(raw_text) > budget:
        text = raw_text[: budget - 3].rstrip() + "..."
    else:
        text = raw_text

    return {
        "text": text,
        "raw_chars": len(raw_text),
        "returned_chars": len(text),
        "core_count": len(core),
        "matched_scoped_count": len(matched_scoped),
        "total_lessons": len(entries),
        "consolidation_due": due_info,
    }


def build_consolidation_prompt(
    root: str | Path | None = None,
    *,
    scope: str = "project",
    max_chars: int = MAX_LESSONS_CHARS,
) -> str:
    """Build a compact prompt packet for a weekly LLM consolidation agent."""
    current = read_lessons_md(root, scope=scope)
    inbox = list_lessons_inbox(root, scope=scope)
    inbox_lines = [
        f"- [{r.get('outcome','?')}|p={r.get('priority',1)}|tags={','.join(r.get('tags') or [])}] "
        f"{r.get('lesson','')} (evidence: {r.get('evidence','') or 'none'})"
        for r in inbox
    ]
    return (
        f"You are the weekly Lessons Consolidation Agent for scope='{scope}'.\n"
        f"HARD CONSTRAINT: The final markdown MUST be <= {max_chars} characters.\n"
        "Rules:\n"
        "1. Keep two sections: `## Core` (<= 1500 chars, universal rules) and `## Scoped` (path/tag specific).\n"
        "2. Merge duplicates and combine overlapping rules into sharper, shorter bullets.\n"
        "3. When near 5000 chars, evict low-value or obsolete lessons to make room for stronger, evidence-backed ones.\n"
        "4. Never invent unverified rules or include secrets/absolute home paths.\n\n"
        f"### Current lessons.md ({current['chars']}/{max_chars} chars)\n"
        f"{current['text'] or '(empty)'}\n\n"
        f"### New inbox candidates ({len(inbox_lines)})\n"
        + ("\n".join(inbox_lines) if inbox_lines else "(empty)")
        + "\n"
    )


def get_schedule_commands(
    root: str | Path | None = None,
    *,
    day: str = "SUN",
    time_hhmm: str = "21:00",
) -> dict[str, str]:
    """Return copy-pasteable Windows Task Scheduler and POSIX cron commands."""
    resolved = _resolve_root(root)
    win_cmd = (
        f'schtasks /Create /TN "Partispanya-Lessons-Weekly" /SC WEEKLY /D {day.upper()} '
        f'/ST {time_hhmm} /TR "cmd /c cd /d \\"{resolved}\\" && hub lessons compact" /F'
    )
    hh, mm = (time_hhmm.split(":") + ["00"])[:2]
    cron_cmd = f'{int(mm)} {int(hh)} * * 0 cd "{resolved}" && hub lessons compact'
    return {
        "windows_schtasks": win_cmd,
        "posix_cron": cron_cmd,
        "note": "Compaction always stages a diff first; review and run `hub lessons apply` to commit.",
    }
