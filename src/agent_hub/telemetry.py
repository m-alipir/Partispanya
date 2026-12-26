"""Append-only JSONL telemetry and hook event logging for agent-hub."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub.config import get_hooks_log_path, get_outcomes_log_path, get_telemetry_log_path


def _norm_project_root(project_root: str | Path | None) -> str:
    if not project_root:
        return ""
    try:
        resolved = str(Path(project_root).resolve())
    except OSError:
        resolved = str(project_root)
    return os.path.normcase(resolved).rstrip("\\/")


def _matches_project_root(entry: dict[str, Any], target_norm: str, require_present: bool = True) -> bool:
    raw = entry.get("project_root")
    if not raw:
        return not require_present
    return _norm_project_root(str(raw)) == target_norm


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _iter_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    return records


def log_telemetry(
    tool: str,
    raw_chars: int,
    returned_chars: int,
    project_tier: str = "small",
    model_hint: str = "unknown",
    cache_hit: bool = False,
    project_root: str | Path | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    commit: str | None = None,
    exit_code: int | None = None,
    cmd: str | None = None,
    is_refetch: bool = False,
) -> dict[str, Any]:
    """Append a single telemetry entry to telemetry.jsonl and return it."""
    raw = max(0, int(raw_chars))
    returned = max(0, int(returned_chars))
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "project_tier": project_tier,
        "tool": tool,
        "raw_chars": raw,
        "returned_chars": returned,
        "saved_chars": max(0, raw - returned),
        "model_hint": model_hint,
        "cache_hit": bool(cache_hit),
        "is_refetch": bool(is_refetch),
    }
    if project_root is not None and str(project_root).strip():
        try:
            record["project_root"] = str(Path(project_root).resolve())
        except OSError:
            record["project_root"] = str(project_root)
    if session_id is not None and str(session_id).strip():
        record["session_id"] = str(session_id)
    if task_id is not None and str(task_id).strip():
        record["task_id"] = str(task_id)
    if commit is not None and str(commit).strip():
        record["commit"] = str(commit).strip()
    if exit_code is not None:
        record["exit_code"] = int(exit_code)
    if cmd is not None and str(cmd).strip():
        record["cmd"] = str(cmd)[:240]
    _append_jsonl(get_telemetry_log_path(), record)
    return record


def compute_net_roi(
    project_root: str | Path | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compute gross saved chars, refetch chars, and net ROI from telemetry entries."""
    path = Path(log_path) if log_path is not None else get_telemetry_log_path()
    entries = _iter_jsonl(path)
    if project_root is not None and str(project_root).strip():
        target_norm = _norm_project_root(project_root)
        entries = [e for e in entries if _matches_project_root(e, target_norm, require_present=True)]

    gross_saved_chars = 0
    refetch_chars = 0
    for entry in entries:
        raw = int(entry.get("raw_chars", 0) or 0)
        returned = int(entry.get("returned_chars", 0) or 0)
        saved = int(entry.get("saved_chars", max(0, raw - returned)) or 0)
        gross_saved_chars += saved
        if bool(entry.get("is_refetch")) or str(entry.get("tool", "")) == "hub_raw":
            refetch_chars += max(0, returned)

    net_saved_chars = gross_saved_chars - refetch_chars
    if gross_saved_chars > 0:
        refetch_ratio = round(refetch_chars / gross_saved_chars, 4)
    elif refetch_chars > 0:
        refetch_ratio = 1.0
    else:
        refetch_ratio = 0.0

    if not entries or (gross_saved_chars == 0 and refetch_chars == 0):
        status = "no_data"
    elif net_saved_chars < 0:
        status = "negative"
    else:
        status = "positive"

    return {
        "gross_saved_chars": gross_saved_chars,
        "refetch_chars": refetch_chars,
        "net_saved_chars": net_saved_chars,
        "refetch_ratio": refetch_ratio,
        "status": status,
    }


def _commits_match(recorded: str, current_head: str) -> bool:
    rec = recorded.strip().lower()
    head = current_head.strip().lower()
    if not rec or not head:
        return True
    return rec == head or rec.startswith(head) or head.startswith(rec)


def get_latest_test_status(
    project_root: str | Path,
    current_head_sha: str | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return latest test/exec status for project_root: PASS, FAIL, STALE, or UNKNOWN."""
    target_norm = _norm_project_root(project_root)
    if log_path is not None:
        candidates = [(Path(log_path), False)]
    else:
        candidates = [
            (Path(project_root) / ".agent-hub" / "telemetry.jsonl", False),
            (get_telemetry_log_path(), True),
        ]

    for path, require_root in candidates:
        entries = _iter_jsonl(path)
        for entry in reversed(entries):
            if target_norm and not _matches_project_root(entry, target_norm, require_present=require_root):
                continue
            tool = str(entry.get("tool") or entry.get("type") or entry.get("event") or "").lower()
            cmd = str(entry.get("cmd") or entry.get("command") or "")
            is_exec = (
                "test" in tool
                or "exec" in tool
                or any(k in cmd.lower() for k in ("pytest", "test", "cargo", "npm", "vitest", "jest"))
            )
            if not is_exec:
                continue

            raw_exit = entry.get("exit_code")
            exit_code: int | None = int(raw_exit) if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) else None
            rec_commit = str(entry.get("commit") or "").strip()

            if current_head_sha and rec_commit and not _commits_match(rec_commit, current_head_sha):
                status = "STALE"
            elif exit_code == 0:
                status = "PASS"
            elif exit_code is not None:
                status = "FAIL"
            else:
                raw_status = str(entry.get("status") or "").strip().upper()
                if raw_status in ("PASS", "PASSED"):
                    status = "PASS"
                elif raw_status.startswith("FAIL"):
                    status = "FAIL"
                else:
                    status = "UNKNOWN"

            return {
                "status": status,
                "exit_code": exit_code,
                "cmd": cmd[:240],
                "commit": rec_commit or None,
                "ts": entry.get("ts"),
            }

    return {
        "status": "UNKNOWN",
        "exit_code": None,
        "cmd": "",
        "commit": None,
        "ts": None,
    }


def log_hook_event(
    adapter: str,
    tool: str,
    decision: str,
    reason: str = "",
    raw_command: str = "",
) -> dict[str, Any]:
    """Append a single hook interception event to hooks.jsonl and return it."""
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "adapter": adapter,
        "tool": tool,
        "decision": decision,
        "reason": reason,
        "raw_command": raw_command,
    }
    _append_jsonl(get_hooks_log_path(), record)
    return record


def derive_outcome_labels(
    predicted_category: str | None,
    chosen_role: str | None,
    retry_count: int = 0,
    test_status: str = "UNKNOWN",
    resolved_category: str | None = None,
    resolved_delegate: bool | None = None,
) -> tuple[str | None, bool | None]:
    """Derive RouteLLM-style corrected (category, should_delegate) labels from real execution outcomes."""
    valid_cats = ("operational", "standard", "architectural")
    pred = str(predicted_category or "").strip().lower()
    role = str(chosen_role or "").strip().lower()
    status = str(test_status or "UNKNOWN").strip().upper()
    retries = max(0, int(retry_count or 0))

    explicit_cat = str(resolved_category or "").strip().lower()
    if explicit_cat in valid_cats:
        return explicit_cat, resolved_delegate

    if resolved_delegate is not None:
        derived_cat = pred if pred in valid_cats else ("architectural" if resolved_delegate else "standard")
        return derived_cat, bool(resolved_delegate)

    # Over-routed correction: Worker solved an 'architectural' task cleanly on first try
    if role == "worker" and retries == 0 and status == "PASS" and pred == "architectural":
        return "standard", False

    # Hard-task escalation: Expert was needed or Worker hit >=2 retries
    if role == "expert" or (role == "worker" and retries >= 2):
        return "architectural", True

    # Clean pass confirmation
    if status == "PASS" and retries == 0 and pred in valid_cats:
        return pred, None

    return None, None


def log_routing_outcome(
    prompt: str,
    chosen_role: str = "worker",
    test_status: str = "UNKNOWN",
    predicted_category: str = "",
    retry_count: int = 0,
    file_count: int = 0,
    tier: str = "medium",
    resolved_category: str | None = None,
    resolved_delegate: bool | None = None,
    model_used: str = "",
    tokens_used: int = 0,
    source: str = "manual",
) -> dict[str, Any]:
    """Append a routing outcome record (RouteLLM closed-loop feedback) to outcomes.jsonl."""
    clean_prompt = " ".join((prompt or "").strip().split())
    derived_cat, derived_del = derive_outcome_labels(
        predicted_category=predicted_category,
        chosen_role=chosen_role,
        retry_count=retry_count,
        test_status=test_status,
        resolved_category=resolved_category,
        resolved_delegate=resolved_delegate,
    )
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "prompt": clean_prompt,
        "predicted_category": str(predicted_category or "").strip().lower(),
        "chosen_role": str(chosen_role or "").strip().lower(),
        "model_used": str(model_used or "").strip(),
        "retry_count": max(0, int(retry_count or 0)),
        "file_count": max(0, int(file_count or 0)),
        "tier": str(tier or "medium").strip().lower(),
        "test_status": str(test_status or "UNKNOWN").strip().upper(),
        "tokens_used": max(0, int(tokens_used or 0)),
        "resolved_category": derived_cat,
        "resolved_delegate": derived_del,
        "explicit": bool(resolved_category or resolved_delegate is not None),
        "source": str(source or "manual").strip(),
    }
    _append_jsonl(get_outcomes_log_path(), record)
    return record


def load_routing_outcomes(limit: int = 500) -> list[dict[str, Any]]:
    """Load recent routing outcome records from outcomes.jsonl."""
    records = _iter_jsonl(get_outcomes_log_path())
    if limit > 0 and len(records) > limit:
        return records[-limit:]
    return records


def summarize_telemetry() -> dict[str, Any]:
    """Aggregate telemetry.jsonl and hooks.jsonl for `hub stats`."""
    entries = _iter_jsonl(get_telemetry_log_path())
    hooks = _iter_jsonl(get_hooks_log_path())

    total_raw = 0
    total_returned = 0
    total_saved = 0
    cache_hits = 0
    by_tool: dict[str, dict[str, int]] = {}
    by_tier: dict[str, int] = {}

    for entry in entries:
        raw = int(entry.get("raw_chars", 0) or 0)
        returned = int(entry.get("returned_chars", 0) or 0)
        saved = int(entry.get("saved_chars", max(0, raw - returned)) or 0)
        total_raw += raw
        total_returned += returned
        total_saved += saved
        if entry.get("cache_hit"):
            cache_hits += 1

        tool_name = str(entry.get("tool", "unknown"))
        bucket = by_tool.setdefault(tool_name, {"calls": 0, "saved_chars": 0})
        bucket["calls"] += 1
        bucket["saved_chars"] += saved

        tier = str(entry.get("project_tier", "unknown"))
        by_tier[tier] = by_tier.get(tier, 0) + 1

    total_calls = len(entries)
    cache_hit_rate = round(cache_hits / total_calls, 4) if total_calls else 0.0
    hook_decisions: dict[str, int] = {}
    for hook in hooks:
        dec = str(hook.get("decision", "unknown"))
        hook_decisions[dec] = hook_decisions.get(dec, 0) + 1

    return {
        "total_calls": total_calls,
        "total_raw_chars": total_raw,
        "total_returned_chars": total_returned,
        "total_saved_chars": total_saved,
        "estimated_tokens_saved": total_saved // 4,
        "cache_hits": cache_hits,
        "cache_hit_rate": cache_hit_rate,
        "hook_events": len(hooks),
        "hook_decisions": hook_decisions,
        "by_tool": by_tool,
        "by_tier": by_tier,
    }
