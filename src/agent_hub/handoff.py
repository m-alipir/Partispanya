"""Context-window threshold evaluation and non-blocking handoff packet builder (ADR-1)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub import config as _config
from agent_hub import raw_store as _raw_store
from agent_hub.state_manager import get_state_md_path, load_state
from agent_hub.telemetry import entry_matches_project


def evaluate_context_thresholds(
    active_context_tokens: int | None,
    usable_window_tokens: int | None,
    soft_target_tokens: int | None = None,
    preset: str = "balanced",
) -> dict[str, Any]:
    """Evaluate active context usage against real usable window or soft target.

    Threshold bands:
    - < 60%   : normal
    - 60-74%  : normal_watch
    - 75-84%  : checkpoint
    - 85-89%  : handoff_prepare
    - >= 90%  : handoff_ready

    Never emits ``hard_block=True``.
    """
    window_tokens: int | None = None
    window_source = "unavailable"

    if isinstance(usable_window_tokens, (int, float)) and not isinstance(usable_window_tokens, bool) and usable_window_tokens > 0:
        window_tokens = int(usable_window_tokens)
        window_source = "usable_window"
    elif isinstance(soft_target_tokens, (int, float)) and not isinstance(soft_target_tokens, bool) and soft_target_tokens > 0:
        window_tokens = int(soft_target_tokens)
        window_source = "soft_target"

    valid_active = (
        isinstance(active_context_tokens, (int, float))
        and not isinstance(active_context_tokens, bool)
        and active_context_tokens >= 0
    )

    if window_tokens is None or not valid_active:
        return {
            "stage": "unknown",
            "action": "none",
            "hard_block": False,
            "preset": preset,
            "active_context_tokens": int(active_context_tokens) if valid_active else None,
            "window_tokens": window_tokens,
            "window_source": window_source,
            "utilization_pct": None,
        }

    active_int = int(active_context_tokens)
    pct = (active_int / window_tokens) * 100.0

    if pct >= 90.0:
        stage = "handoff_ready"
        action = "handoff"
    elif pct >= 85.0:
        stage = "handoff_prepare"
        action = "prepare_handoff"
    elif pct >= 75.0:
        stage = "checkpoint"
        action = "checkpoint"
    elif pct >= 60.0:
        stage = "normal_watch"
        action = "monitor"
    else:
        stage = "normal"
        action = "none"

    return {
        "stage": stage,
        "action": action,
        "hard_block": False,
        "preset": preset,
        "active_context_tokens": active_int,
        "window_tokens": window_tokens,
        "window_source": window_source,
        "utilization_pct": round(pct, 2),
    }


def _read_git_ref(root_path: Path, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root_path), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _read_active_workers(root_path: Path) -> list[dict[str, Any]]:
    """Read `.agent-hub/workers/*.json` strictly read-only without mutating files."""
    workers_dir = root_path / ".agent-hub" / "workers"
    if not workers_dir.is_dir():
        return []

    workers: list[dict[str, Any]] = []
    try:
        worker_files = sorted(p for p in workers_dir.glob("*.json") if p.is_file())
    except OSError:
        return []

    for wf in worker_files:
        try:
            raw = json.loads(wf.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            workers.append(raw)
    return workers


def _read_jsonl_tail(path: Path, max_lines: int = 250) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in lines[-max_lines:]:
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _collect_git_dirty_files(root_path: Path, limit: int = 10) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root_path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []

    files: list[str] = []
    for raw in proc.stdout.splitlines():
        if len(raw) < 4:
            continue
        path_part = raw[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if path_part and path_part not in files:
            files.append(path_part)
            if len(files) >= limit:
                break
    return files


def _collect_recent_hook_files(root_path: Path, limit: int = 8) -> list[str]:
    entries = _read_jsonl_tail(_config.get_hooks_log_path(), max_lines=200)
    files: list[str] = []
    edit_tools = {"edit_file", "write_file", "write", "edit", "apply_patch", "hub_read"}
    root_str = str(root_path)
    for entry in reversed(entries):
        if entry.get("project_root") and not entry_matches_project(entry, root_str):
            continue
        tool = str(entry.get("tool") or "").strip().lower()
        if tool not in edit_tools:
            continue
        candidate = str(entry.get("path") or entry.get("file") or entry.get("raw_command") or "").strip()
        if not candidate or len(candidate) > 160 or "\n" in candidate:
            continue
        if candidate not in files:
            files.append(candidate)
            if len(files) >= limit:
                break
    return files


def _collect_last_failure(
    root_path: Path,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    norm_sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
    candidates = [
        root_path / ".agent-hub" / "telemetry.jsonl",
        _config.get_telemetry_log_path(),
    ]
    root_str = str(root_path)
    for path in candidates:
        entries = _read_jsonl_tail(path, max_lines=300)
        for entry in reversed(entries):
            if entry.get("project_root") and not entry_matches_project(entry, root_str):
                continue
            if norm_sid and entry.get("session_id") and str(entry.get("session_id")).strip() != norm_sid:
                continue
            exit_code = entry.get("exit_code")
            if exit_code is None:
                continue
            try:
                code_int = int(exit_code)
            except (TypeError, ValueError):
                continue
            if code_int != 0:
                cmd = str(entry.get("cmd") or entry.get("tool") or "exec").strip()
                return {
                    "cmd": " ".join(cmd.split())[:120],
                    "exit_code": code_int,
                    "ts": str(entry.get("ts") or ""),
                }
    return None


def _collect_recent_raw_refs(
    root_path: Path,
    session_id: str | None = None,
    limit: int = 5,
) -> list[str]:
    db_path = _raw_store._get_index_db_path()
    if not db_path.is_file():
        return []

    norm_root = str(root_path)
    norm_sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
    conn: sqlite3.Connection | None = None
    try:
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_path), timeout=2.0)

        cols = {row[1] for row in conn.execute("PRAGMA table_info(raw_docs)").fetchall()}
        has_proj = "project_root" in cols
        rows: list[tuple[Any, ...]] = []

        if has_proj and norm_sid:
            rows = conn.execute(
                """
                SELECT ref_id FROM raw_docs
                WHERE session_id = ? AND (project_root = ? OR project_root IS NULL)
                ORDER BY created_at DESC LIMIT ?
                """,
                (norm_sid, norm_root, limit),
            ).fetchall()
        if not rows and has_proj:
            rows = conn.execute(
                """
                SELECT ref_id FROM raw_docs
                WHERE project_root = ? OR project_root IS NULL
                ORDER BY created_at DESC LIMIT ?
                """,
                (norm_root, limit),
            ).fetchall()
        if not rows and not has_proj:
            if norm_sid:
                rows = conn.execute(
                    "SELECT ref_id FROM raw_docs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                    (norm_sid, limit),
                ).fetchall()
            if not rows:
                rows = conn.execute(
                    "SELECT ref_id FROM raw_docs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        refs: list[str] = []
        for (ref_id,) in rows:
            if ref_id:
                refs.append(f"§ref:{ref_id}§")
        return refs[:limit]
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def build_compaction_recall(
    project_root: str | Path,
    session_id: str | None = None,
    max_chars: int = 1200,
) -> dict[str, Any]:
    """Synthesize a read-only <=1.2KB recall block from hooks, telemetry, raw_index.db, and git status."""
    root_path = Path(project_root).expanduser().resolve()
    budget = max(64, int(max_chars))
    norm_sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None

    dirty = _collect_git_dirty_files(root_path, limit=10)
    hook_files = _collect_recent_hook_files(root_path, limit=8)
    touched_files: list[str] = []
    for f in [*dirty, *hook_files]:
        if f not in touched_files:
            touched_files.append(f)
        if len(touched_files) >= 10:
            break

    last_failure = _collect_last_failure(root_path, session_id=norm_sid)
    recent_refs = _collect_recent_raw_refs(root_path, session_id=norm_sid, limit=5)

    files_txt = ", ".join(touched_files) if touched_files else "none"
    if last_failure is not None:
        fail_txt = f"exit={last_failure['exit_code']} | cmd={last_failure['cmd']}"
    else:
        fail_txt = "none"
    refs_txt = ", ".join(recent_refs) if recent_refs else "none"

    lines = [
        "[COMPACTION_RECALL]",
        f"Dirty/Touched: {files_txt}",
        f"Last Failure: {fail_txt}",
        f"Recent Refs: {refs_txt}",
    ]
    text = "\n".join(lines)
    if len(text) > budget:
        # Trim touched files list first before hard truncation so failure & refs remain visible.
        trimmed_files = list(touched_files)
        while trimmed_files and len(text) > budget:
            trimmed_files.pop()
            files_txt = (", ".join(trimmed_files) + ", ...") if trimmed_files else "..."
            text = "\n".join(
                [
                    "[COMPACTION_RECALL]",
                    f"Dirty/Touched: {files_txt}",
                    f"Last Failure: {fail_txt}",
                    f"Recent Refs: {refs_txt}",
                ]
            )
    if len(text) > budget:
        text = text[: max(0, budget - 3)] + "..." if budget >= 3 else text[:budget]

    return {
        "text": text,
        "touched_files": touched_files,
        "last_failure": last_failure,
        "recent_refs": recent_refs,
        "session_id": norm_sid,
        "project_root": str(root_path),
    }


def build_handoff_packet(
    project_root: str | Path,
    current_context_generation: int = 0,
) -> dict[str, Any]:
    """Build a structured handoff packet without mutating worker records."""
    root_path = Path(project_root).expanduser().resolve()
    state = load_state(root_path)

    active_task = state.get("active_task")
    next_queue = state.get("next_queue") or []
    active_tasks: list[Any] = []
    if isinstance(active_task, dict) and (active_task.get("id") or active_task.get("title")):
        active_tasks.append(active_task)
    for item in next_queue:
        active_tasks.append(item)

    locked_decisions = list(state.get("locked_decisions") or [])

    cp = state.get("auto_checkpoint") or {}
    git_branch = _read_git_ref(root_path, ["rev-parse", "--abbrev-ref", "HEAD"]) or str(
        cp.get("git_branch", "") or ""
    )
    head_sha = _read_git_ref(root_path, ["rev-parse", "HEAD"])

    active_workers = _read_active_workers(root_path)
    curr_gen = int(current_context_generation)
    compaction_recall = build_compaction_recall(root_path)

    return {
        "project_root": str(root_path),
        "state_md_path": str(get_state_md_path(root_path)),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "current_context_generation": curr_gen,
        "next_context_generation": curr_gen + 1,
        "active_tasks": active_tasks,
        "locked_decisions": locked_decisions,
        "git_branch": git_branch,
        "head_sha": head_sha,
        "active_workers": active_workers,
        "compaction_recall": compaction_recall,
    }
