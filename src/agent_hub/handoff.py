"""Context-window threshold evaluation and non-blocking handoff packet builder (ADR-1)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub.state_manager import get_state_md_path, load_state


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
    }
