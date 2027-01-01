"""Hybrid state ledger (.agent-hub/state.json -> .agent-hub/STATE.md <= 44 lines)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub.config import (
    DEFAULT_ROLE_MATRIX,
    RoleValue,
    PROJECT_HUB_DIR,
    STATE_JSON_FILENAME,
    STATE_MD_FILENAME,
    get_project_roles,
    get_telemetry_log_path,
    load_project_config,
)
from agent_hub.presets import (
    PASSIVE_BRIEF_INSTRUCTION,
    RESUMABLE_TASK_STATUSES,
    get_session_start_mode,
)

MAX_LOCKED_DECISIONS = 10
MAX_STATE_MD_LINES = 44
VALID_TEST_STATUSES = ("PASS", "FAIL", "UNKNOWN")
_NON_RESUMABLE_STATUSES = frozenset({"done", "completed", "cancelled", "blocked", "paused"})


def _atomic_write_text(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str = "\n",
    retries: int = 5,
    retry_delay: float = 0.05,
) -> Path:
    """Write text atomically via a same-directory temp file + os.replace with Windows retry."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp_path, target)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(retry_delay * (attempt + 1))
            except OSError as exc:
                if getattr(exc, "winerror", None) in (5, 32, 33) and attempt + 1 < retries:
                    last_err = exc
                    time.sleep(retry_delay * (attempt + 1))
                else:
                    raise
        if last_err is not None:
            raise last_err
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def _safe_read_json(path: str | Path, default: Any = None) -> Any:
    """Read JSON from `path`; back up corrupt JSON to `<path>.corrupt.<ts>` and return `default`."""
    target = Path(path)
    if not target.is_file():
        return default
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return default
    if not raw.strip():
        return default
    try:
        return json.loads(raw)
    except ValueError:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = target.with_name(f"{target.name}.corrupt.{ts}")
        counter = 1
        while backup.exists():
            backup = target.with_name(f"{target.name}.corrupt.{ts}_{counter}")
            counter += 1
        try:
            shutil.copy2(target, backup)
        except OSError:
            pass
        return default


def _resolve_root(root: str | Path | None = None) -> Path:
    return Path(root).expanduser().resolve() if root else Path.cwd().resolve()


def _hub_dir(root: str | Path | None = None) -> Path:
    return _resolve_root(root) / PROJECT_HUB_DIR


def get_state_json_path(root: str | Path | None = None) -> Path:
    return _hub_dir(root) / STATE_JSON_FILENAME


def get_state_md_path(root: str | Path | None = None) -> Path:
    return _hub_dir(root) / STATE_MD_FILENAME


def _default_active_task() -> dict[str, Any]:
    return {
        "id": "",
        "title": "",
        "target_files": [],
        "exclude_paths": [],
        "acceptance_criteria": [],
        "retry_count": 0,
        "status": "idle",
    }


def _default_auto_checkpoint() -> dict[str, Any]:
    return {
        "ts": "",
        "git_branch": "",
        "git_status_short": "",
        "git_diff_stat": "",
        "is_dirty": False,
        "last_test_status": "UNKNOWN",
        "last_test_summary": "",
        "session_warning": "",
    }


def default_state() -> dict[str, Any]:
    """Return a fresh state dictionary with the 4 fixed ledger sections."""
    return {
        "locked_decisions": [],
        "active_task": _default_active_task(),
        "next_queue": [],
        "auto_checkpoint": _default_auto_checkpoint(),
    }


def _normalize_str_list(items: Any, limit: int | None = None) -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text:
            result.append(text)
    if limit is not None:
        return result[:limit]
    return result


def _normalize_active_task(raw: Any) -> dict[str, Any]:
    base = _default_active_task()
    if not isinstance(raw, dict):
        return base
    base["id"] = str(raw.get("id", "") or "").strip()
    base["title"] = str(raw.get("title", "") or "").strip()
    target_files = raw.get("target_files", [])
    base["target_files"] = _normalize_str_list(target_files) if isinstance(target_files, list) else []
    exclude_paths = raw.get("exclude_paths", [])
    if isinstance(exclude_paths, str):
        base["exclude_paths"] = [p.strip() for p in exclude_paths.split(",") if p.strip()]
    else:
        base["exclude_paths"] = _normalize_str_list(exclude_paths) if isinstance(exclude_paths, list) else []
    criteria = raw.get("acceptance_criteria", [])
    if isinstance(criteria, str):
        base["acceptance_criteria"] = [criteria.strip()] if criteria.strip() else []
    else:
        base["acceptance_criteria"] = _normalize_str_list(criteria)
    try:
        base["retry_count"] = max(0, int(raw.get("retry_count", 0) or 0))
    except (TypeError, ValueError):
        base["retry_count"] = 0
    base["status"] = str(raw.get("status", "idle") or "idle").strip()
    paused_at = str(raw.get("paused_at", "") or "").strip()
    if paused_at:
        base["paused_at"] = paused_at
    pause_note = str(raw.get("pause_note", "") or "").strip()
    if pause_note:
        base["pause_note"] = pause_note
    return base


def _normalize_next_queue(raw: Any) -> list[dict[str, Any] | str]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any] | str] = []
    for item in raw:
        if isinstance(item, dict):
            result.append(dict(item))
        else:
            text = str(item).strip()
            if text:
                result.append(text)
    return result


def _normalize_auto_checkpoint(raw: Any) -> dict[str, Any]:
    base = _default_auto_checkpoint()
    if not isinstance(raw, dict):
        return base
    base["ts"] = str(raw.get("ts", "") or "").strip()
    base["git_branch"] = str(raw.get("git_branch", "") or "").strip()
    base["git_status_short"] = str(raw.get("git_status_short", "") or "").strip()
    base["git_diff_stat"] = str(raw.get("git_diff_stat", "") or "").strip()
    base["is_dirty"] = bool(raw.get("is_dirty", False))
    status = str(raw.get("last_test_status", "UNKNOWN") or "UNKNOWN").upper().strip()
    base["last_test_status"] = status if status in VALID_TEST_STATUSES else "UNKNOWN"
    base["last_test_summary"] = str(raw.get("last_test_summary", "") or "").strip()
    base["session_warning"] = str(raw.get("session_warning", "") or "").strip()
    return base


def _normalize_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return default_state()
    return {
        "locked_decisions": _normalize_str_list(raw.get("locked_decisions"), limit=MAX_LOCKED_DECISIONS),
        "active_task": _normalize_active_task(raw.get("active_task")),
        "next_queue": _normalize_next_queue(raw.get("next_queue")),
        "auto_checkpoint": _normalize_auto_checkpoint(raw.get("auto_checkpoint")),
    }


def load_state(root: str | Path | None = None) -> dict[str, Any]:
    """Load `.agent-hub/state.json` or return the default 4-section ledger."""
    state_path = get_state_json_path(root)
    if not state_path.is_file():
        return default_state()
    raw = _safe_read_json(state_path, None)
    if raw is None:
        return default_state()
    return _normalize_state(raw)


def _compact_line(text: str, max_len: int = 160) -> str:
    single = " ".join(str(text).splitlines()).strip()
    if len(single) <= max_len:
        return single
    return single[: max_len - 3].rstrip() + "..."


def _format_queue_item(item: dict[str, Any] | str) -> str:
    if isinstance(item, dict):
        item_id = str(item.get("id", "") or "").strip()
        title = str(item.get("title") or item.get("task") or item.get("name") or "").strip()
        status = str(item.get("status", "") or "").strip()
        label = f"{item_id}: {title}" if item_id and title else (title or item_id or json.dumps(item, ensure_ascii=False))
        if status:
            label = f"{label} [{status}]"
        return _compact_line(label, 140)
    return _compact_line(str(item), 140)


def render_state_md(state: dict[str, Any]) -> str:
    """Render `.agent-hub/STATE.md` strictly within 44 lines."""
    norm = _normalize_state(state)
    decisions: list[str] = norm["locked_decisions"][:MAX_LOCKED_DECISIONS]
    task: dict[str, Any] = norm["active_task"]
    queue: list[dict[str, Any] | str] = norm["next_queue"][:8]
    cp: dict[str, Any] = norm["auto_checkpoint"]

    lines: list[str] = ["# STATE"]

    lines.append("## Locked Decisions")
    if decisions:
        for dec in decisions:
            lines.append(f"- {_compact_line(dec, 140)}")
    else:
        lines.append("- (none)")

    lines.append("## Active Task")
    task_id = task["id"] or "-"
    task_title = _compact_line(task["title"] or "(idle)", 100)
    lines.append(f"- Task: `{task_id}` {task_title} [{task['status']}] (retry={task['retry_count']})")
    if task.get("pause_note"):
        lines.append(f"- Pause Note: {_compact_line(str(task['pause_note']), 120)}")
    if task.get("paused_at"):
        lines.append(f"- Paused At: {_compact_line(str(task['paused_at']), 60)}")
    if task["target_files"]:
        files_text = ", ".join(_compact_line(f, 60) for f in task["target_files"][:6])
        if len(task["target_files"]) > 6:
            files_text += f", +{len(task['target_files']) - 6} more"
        lines.append(f"- Target: {files_text}")
    else:
        lines.append("- Target: (none)")
    if task.get("exclude_paths"):
        skip_text = ", ".join(_compact_line(p, 50) for p in task["exclude_paths"][:5])
        if len(task["exclude_paths"]) > 5:
            skip_text += f", +{len(task['exclude_paths']) - 5} more"
        lines.append(f"- Skip: {skip_text}")
    if task["acceptance_criteria"]:
        crit_text = "; ".join(_compact_line(c, 80) for c in task["acceptance_criteria"][:4])
        lines.append(f"- Accept: {crit_text}")
    else:
        lines.append("- Accept: (none)")

    lines.append("## Next Queue")
    if queue:
        for item in queue:
            lines.append(f"- {_format_queue_item(item)}")
        extra_q = len(norm["next_queue"]) - len(queue)
        if extra_q > 0:
            lines.append(f"- ... (+{extra_q} more)")
    else:
        lines.append("- (empty)")

    lines.append("## Auto Checkpoint")
    lines.append(f"- TS: {cp['ts'] or '-'} | Branch: `{cp['git_branch'] or '-'}` | Dirty: {cp['is_dirty']}")
    lines.append(f"- Git Status: {_compact_line(cp['git_status_short'] or 'clean', 140)}")
    lines.append(f"- Diff Stat: {_compact_line(cp['git_diff_stat'] or 'none', 140)}")
    test_summary = _compact_line(cp["last_test_summary"] or "-", 110)
    lines.append(f"- Last Test: {cp['last_test_status']} ({test_summary})")
    if cp["session_warning"]:
        lines.append(f"- Warning: {_compact_line(cp['session_warning'], 140)}")

    if len(lines) > MAX_STATE_MD_LINES:
        lines = lines[: MAX_STATE_MD_LINES - 1] + ["- ...(truncated to 44 lines)"]

    return "\n".join(lines) + "\n"


def save_state(root: str | Path | None, state: dict[str, Any]) -> dict[str, Any]:
    """Persist normalized state to `.agent-hub/state.json` and render `.agent-hub/STATE.md`."""
    norm = _normalize_state(state)
    hub_dir = _hub_dir(root)
    hub_dir.mkdir(parents=True, exist_ok=True)

    json_path = hub_dir / STATE_JSON_FILENAME
    md_path = hub_dir / STATE_MD_FILENAME

    _atomic_write_text(
        json_path,
        json.dumps(norm, indent=2, ensure_ascii=False) + "\n",
    )
    _atomic_write_text(md_path, render_state_md(norm))
    return norm


def _run_git(root_path: Path, args: list[str], timeout: int = 5) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _read_last_exec_telemetry() -> tuple[str, str]:
    """Infer last test/exec status and summary from telemetry.jsonl when available."""
    telemetry_path = get_telemetry_log_path()
    if not telemetry_path.is_file():
        return ("UNKNOWN", "")
    try:
        lines = telemetry_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ("UNKNOWN", "")

    for line in reversed(lines[-200:]):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        tool = str(rec.get("tool", "")).lower()
        if "exec" in tool or "test" in tool:
            raw_status = str(rec.get("status", "")).upper().strip()
            if raw_status in VALID_TEST_STATUSES:
                status = raw_status
            else:
                status = "UNKNOWN"
            saved = rec.get("saved_chars", 0)
            ts = str(rec.get("ts", ""))
            summary = f"{tool} saved={saved} chars" + (f" at {ts[:19]}" if ts else "")
            return (status, summary)
    return ("UNKNOWN", "")


def seal_checkpoint(
    root: str | Path | None = None,
    last_test_status: str | None = None,
    last_test_summary: str | None = None,
) -> dict[str, Any]:
    """Capture real git status/diff/branch + last test info and save state ledger."""
    root_path = _resolve_root(root)
    state = load_state(root_path)

    branch = _run_git(root_path, ["branch", "--show-current"])
    status_short_raw = _run_git(root_path, ["status", "--short"])
    diff_stat_raw = _run_git(root_path, ["diff", "--stat"])

    status_lines = [ln.strip() for ln in status_short_raw.splitlines() if ln.strip()]
    status_summary = "; ".join(status_lines[:6])
    if len(status_lines) > 6:
        status_summary += f"; +{len(status_lines) - 6} more"

    diff_lines = [ln.strip() for ln in diff_stat_raw.splitlines() if ln.strip()]
    diff_summary = diff_lines[-1] if diff_lines else ""

    existing_cp = state["auto_checkpoint"]
    if last_test_status is not None:
        norm_status = str(last_test_status).upper().strip()
        final_status = norm_status if norm_status in VALID_TEST_STATUSES else "UNKNOWN"
        final_summary = str(last_test_summary or "").strip()
    else:
        tel_status, tel_summary = _read_last_exec_telemetry()
        if existing_cp.get("last_test_status") in ("PASS", "FAIL") and tel_status == "UNKNOWN":
            final_status = existing_cp["last_test_status"]
            final_summary = last_test_summary if last_test_summary is not None else existing_cp.get("last_test_summary", "")
        else:
            final_status = tel_status
            final_summary = last_test_summary if last_test_summary is not None else tel_summary

    state["auto_checkpoint"] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "git_branch": branch,
        "git_status_short": status_summary,
        "git_diff_stat": diff_summary,
        "is_dirty": bool(status_lines),
        "last_test_status": final_status,
        "last_test_summary": final_summary,
        "session_warning": existing_cp.get("session_warning", ""),
    }

    return save_state(root_path, state)


def update_state_fields(
    root: str | Path | None,
    *,
    locked_decisions: list[str] | None = None,
    active_task: dict[str, Any] | None = None,
    next_queue: list[dict[str, Any] | str] | None = None,
    increment_retry: bool = False,
    reset_retry: bool = False,
) -> dict[str, Any]:
    """Update selected state ledger fields and rewrite state.json + STATE.md."""
    state = load_state(root)

    if locked_decisions is not None:
        state["locked_decisions"] = _normalize_str_list(locked_decisions, limit=MAX_LOCKED_DECISIONS)

    if active_task is not None:
        merged = dict(state["active_task"])
        merged.update(active_task)
        state["active_task"] = _normalize_active_task(merged)

    if next_queue is not None:
        state["next_queue"] = _normalize_next_queue(next_queue)

    if reset_retry:
        state["active_task"]["retry_count"] = 0
    elif increment_retry:
        state["active_task"]["retry_count"] = int(state["active_task"].get("retry_count", 0) or 0) + 1

    return save_state(root, state)


def pause_session(
    root: str | Path | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Mark active_task as paused, record optional note, and seal STATE.md + state.json."""
    root_path = _resolve_root(root)
    hub_dir = _hub_dir(root_path)
    if not hub_dir.is_dir():
        raise FileNotFoundError(
            f"No {PROJECT_HUB_DIR} directory found in {root_path}. Run `hub init` first."
        )

    state = load_state(root_path)
    task = dict(state.get("active_task") or _default_active_task())
    now_iso = datetime.now(timezone.utc).isoformat()
    task["status"] = "paused"
    task["paused_at"] = now_iso
    if not str(task.get("id") or "").strip() and not str(task.get("title") or "").strip():
        task["title"] = "Session paused"

    clean_note = str(note).strip() if note is not None else ""
    if clean_note:
        task["pause_note"] = clean_note
    elif note is not None:
        task.pop("pause_note", None)

    state["active_task"] = _normalize_active_task(task)
    save_state(root_path, state)
    sealed = seal_checkpoint(root_path)

    status_raw = _run_git(root_path, ["status", "--short"])
    dirty_files_count = len([ln for ln in status_raw.splitlines() if ln.strip()])
    cp = sealed.get("auto_checkpoint") or {}
    sealed_task = sealed.get("active_task") or {}

    return {
        "ok": True,
        "root": str(root_path),
        "status": str(sealed_task.get("status", "paused")),
        "paused_at": str(sealed_task.get("paused_at", now_iso)),
        "pause_note": str(sealed_task.get("pause_note", "")),
        "git_branch": str(cp.get("git_branch") or "-"),
        "is_dirty": bool(cp.get("is_dirty", False)),
        "dirty_files_count": dirty_files_count,
        "state_json_path": str(get_state_json_path(root_path)),
        "state_md_path": str(get_state_md_path(root_path)),
        "state": sealed,
    }


def evaluate_expert_escalation(
    retry_count: int,
    is_critical_review: bool = False,
    roles: dict[str, dict[str, RoleValue]] | None = None,
    platform: str = "codex",
) -> dict[str, Any]:
    """Determine escalation stage and recommended role/model from retry count.

    - stage 0: worker (retry < 2 and not critical review)
    - stage 1: read_only_diagnosis (retry >= 2 or is_critical_review)
    - stage 2: surgical_edit single_blocking_point (retry >= 5)
    """
    retries = max(0, int(retry_count or 0))
    plat = (platform or "codex").lower().strip()
    role_matrix = roles if isinstance(roles, dict) else DEFAULT_ROLE_MATRIX
    plat_roles = role_matrix.get(plat) or DEFAULT_ROLE_MATRIX.get("codex", {})
    worker_model = plat_roles.get("worker", "gpt-6-luna")
    expert_model = plat_roles.get("expert", "gpt-6.2-sol")

    if retries >= 5:
        return {
            "stage": 2,
            "role": "expert",
            "model": expert_model,
            "platform": plat,
            "mode": "surgical_edit",
            "scope": "single_blocking_point",
            "retry_count": retries,
            "is_critical_review": bool(is_critical_review),
            "reason": f"retry_count={retries} >= 5: escalate to surgical_edit on single_blocking_point",
        }
    if retries >= 2 or is_critical_review:
        reason = (
            f"is_critical_review=True (retry_count={retries})"
            if is_critical_review
            else f"retry_count={retries} >= 2"
        )
        return {
            "stage": 1,
            "role": "expert",
            "model": expert_model,
            "platform": plat,
            "mode": "read_only_diagnosis",
            "scope": "diagnosis_only",
            "retry_count": retries,
            "is_critical_review": bool(is_critical_review),
            "reason": f"{reason}: escalate to read_only_diagnosis",
        }
    return {
        "stage": 0,
        "role": "worker",
        "model": worker_model,
        "platform": plat,
        "mode": "normal",
        "scope": "assigned_task",
        "retry_count": retries,
        "is_critical_review": False,
        "reason": f"retry_count={retries} < 2: continue with worker",
    }


def _read_arch_snippet(root_path: Path, max_lines: int = 18) -> str:
    candidates = [
        root_path / PROJECT_HUB_DIR / "arch.md",
        root_path / "arch.md",
    ]
    for path in candidates:
        if path.is_file():
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                return "\n".join(lines[:max_lines]).strip()
            except OSError:
                return ""
    return ""


def build_session_start_briefing(root: str | Path | None = None) -> str:
    """Build session-start briefing respecting manifest `session_start_mode` (default 'passive_brief')."""
    root_path = _resolve_root(root)
    state_md_path = get_state_md_path(root_path)

    if state_md_path.is_file():
        try:
            state_md = state_md_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            state_md = render_state_md(load_state(root_path)).strip()
    else:
        state_md = render_state_md(load_state(root_path)).strip()

    arch_snippet = _read_arch_snippet(root_path, max_lines=18)
    state = load_state(root_path)
    task = state.get("active_task", {})
    status = str(task.get("status", "idle"))
    title = str(task.get("title", "")).strip()
    task_id = str(task.get("id", "")).strip()
    status_norm = status.lower().strip()
    session_start_mode = get_session_start_mode(root_path)

    if session_start_mode == "auto_continue":
        directive_parts = [
            "## Smart Auto-Continue Directive",
            "- Trust `.agent-hub/STATE.md` as the current ledger; do not re-read unchanged files.",
        ]
        if (title or task_id) and status_norm in RESUMABLE_TASK_STATUSES:
            directive_parts.append(
                f"- Start immediately on active task `{task_id or '-'}` ({title or 'untitled'}, status={status}, retry={task.get('retry_count', 0)})."
            )
        elif (title or task_id) and status_norm in _NON_RESUMABLE_STATUSES:
            directive_parts.append(
                f"- Active task `{task_id or '-'}` is `{status}`; do not auto-resume. Await user instruction or next milestone."
            )
        elif state.get("next_queue"):
            directive_parts.append(
                f"- No resumable active task; next queued item: {_format_queue_item(state['next_queue'][0])}."
            )
        else:
            directive_parts.append("- No active task queued; await user instruction or confirm next milestone.")
    else:
        active_summary = (
            f"`{task_id or '-'}` ({title or 'untitled'}, status={status})"
            if (title or task_id)
            else f"none (status={status})"
        )
        directive_parts = [
            "## Session Start Brief (passive_brief)",
            f"- Active task: {active_summary}.",
            f"- {PASSIVE_BRIEF_INSTRUCTION}",
        ]

    sections = [state_md]
    if arch_snippet:
        sections.append("## Architecture Digest (arch.md, first 18 lines)\n" + arch_snippet)
    sections.append("\n".join(directive_parts))
    try:
        from agent_hub.project_graph import build_graphify_advisory, check_project_drift

        drift = check_project_drift(root_path)
        nudge = str(drift.get("nudge") or "").strip()
        if nudge:
            sections.append(nudge)
        advisory = str(drift.get("graphify_advisory") or "").strip() or build_graphify_advisory(root_path)
        if advisory:
            sections.append(advisory)
    except Exception:
        pass
    return "\n\n".join(s for s in sections if s.strip()) + "\n"


def prepare_handoff(root: str | Path | None = None, platform: str = "codex") -> dict[str, Any]:
    """Seal checkpoint and generate a concise handoff prompt + metadata."""
    root_path = _resolve_root(root)
    state = seal_checkpoint(root_path)
    state_md_path = get_state_md_path(root_path)
    cfg = load_project_config(root_path)
    roles = get_project_roles(root_path)
    task = state["active_task"]
    cp = state["auto_checkpoint"]
    escalation = evaluate_expert_escalation(
        retry_count=task.get("retry_count", 0),
        roles=roles,
        platform=platform,
    )

    summary = (
        f"tier={cfg.tier} | branch={cp['git_branch'] or '-'} | dirty={cp['is_dirty']} | "
        f"test={cp['last_test_status']} | task={task['id'] or '-'} ({task['status']}) | "
        f"retry={task['retry_count']} -> stage={escalation['stage']} ({escalation['role']}:{escalation['model']})"
    )

    handoff_prompt = "\n".join(
        [
            f"Resume work in `{root_path}` on platform `{platform}`.",
            f"Read `{state_md_path}` first (strict <=44-line state ledger).",
            f"Summary: {summary}",
            (
                f"Active task: `{task['id'] or '-'}` {task['title'] or '(idle)'} "
                f"| targets={', '.join(task['target_files']) or 'none'}"
            ),
            (
                f"Recommended role: `{escalation['role']}` (`{escalation['model']}`), "
                f"mode=`{escalation['mode']}`, scope=`{escalation['scope']}`."
            ),
        ]
    )

    return {
        "platform": platform,
        "state_md_path": str(state_md_path),
        "state_json_path": str(get_state_json_path(root_path)),
        "summary": summary,
        "handoff_prompt": handoff_prompt,
        "escalation": escalation,
        "state": state,
    }
