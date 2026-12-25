"""Partispanya (agent-hub) — Fixed 5-tool MCP stdio server."""

from __future__ import annotations

import json
import os
from typing import Literal

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - mcp v1 fallback
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from agent_hub.cache_read import hub_read_file
from agent_hub.config import load_project_config
from agent_hub.decision_router import classify_task
from agent_hub.exec_filter import run_exec, run_search
from agent_hub.project_graph import hub_project_action, touch_activity
from agent_hub.raw_store import read_raw
from agent_hub.telemetry import log_telemetry

mcp = _MCPServer(
    name="agent-hub",
    instructions=(
        "Partispanya (agent-hub) local MCP server: deterministic read/diff caching, "
        "filtered command execution, grouped search, project/graph context, and raw recovery."
    ),
)


def _model_hint() -> str:
    return os.environ.get("AGENT_HUB_MODEL_HINT", "unknown")


def _safe_touch_activity() -> None:
    try:
        touch_activity()
    except Exception:
        pass


@mcp.tool()
def hub_read(
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    session_id: str = "default",
    force_full: bool = False,
) -> str:
    """Read a file with Windows path normalization, SHA-256 session cache, unified diff on change, and tier ceiling."""
    result = hub_read_file(
        path=path,
        start_line=start_line,
        end_line=end_line,
        session_id=session_id,
        force_full=force_full,
    )
    log_telemetry(
        tool="hub_read",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=bool(result.get("cache_hit", False)),
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_exec(
    command: str,
    cwd: str | None = None,
    bypass_filter: bool = False,
) -> str:
    """Execute a shell command through rtk (if available) or deterministic output compression with raw_store safety valve."""
    result = run_exec(
        command=command,
        cwd=cwd,
        bypass_filter=bypass_filter,
    )
    log_telemetry(
        tool="hub_exec",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_search(
    pattern: str,
    path: str = ".",
    max_matches: int = 60,
) -> str:
    """Search code with rg (or stdlib fallback), grouped by file and bounded by project tier limits."""
    result = run_search(
        pattern=pattern,
        path=path,
        max_matches=max_matches,
    )
    log_telemetry(
        tool="hub_search",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_project(
    action: Literal["status", "arch", "query", "tasks", "skills", "route", "state"],
    query: str | None = None,
    task_update: str | None = None,
) -> str:
    """Inspect/update project context (status, TTL, arch/GRAPH_REPORT, graphify query, tasks, lazy skills, local <30ms routing, or hybrid STATE.md ledger)."""
    if action == "route":
        cfg = load_project_config()
        retry_count = 0
        platform = "codex"
        is_critical_review = False
        if task_update and task_update.strip():
            raw_meta = task_update.strip()
            if raw_meta.isdigit():
                retry_count = int(raw_meta)
            elif raw_meta.startswith("{"):
                try:
                    meta = json.loads(raw_meta)
                    if isinstance(meta, dict):
                        retry_count = int(meta.get("retry_count", 0) or 0)
                        platform = str(meta.get("platform", "codex") or "codex")
                        is_critical_review = bool(meta.get("is_critical_review", False))
                except (ValueError, TypeError):
                    pass
        decision = classify_task(
            prompt=query or "",
            file_count=cfg.source_file_count,
            retry_count=retry_count,
            platform=platform,
            project_roles=cfg.resolved_roles(),
            is_critical_review=is_critical_review,
            project_root=cfg.root,
        )
        text = json.dumps(decision, ensure_ascii=False)
        log_telemetry(
            tool="hub_project",
            raw_chars=len(query or ""),
            returned_chars=len(text),
            project_tier=cfg.tier,
            model_hint=_model_hint(),
            cache_hit=False,
        )
        _safe_touch_activity()
        return text

    result = hub_project_action(
        action=action,
        query=query,
        task_update=task_update,
    )
    log_telemetry(
        tool="hub_project",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_raw(
    ref_id: str,
    start_line: int = 1,
    end_line: int = 120,
) -> str:
    """Retrieve exact line ranges from a truncated output stored in raw_store by ref_id."""
    cfg = load_project_config()
    result = read_raw(ref_id=ref_id, start_line=start_line, end_line=end_line)
    log_telemetry(
        tool="hub_raw",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=cfg.tier,
        model_hint=_model_hint(),
        cache_hit=bool(result.get("found", False)),
    )
    _safe_touch_activity()
    return str(result["text"])


def main() -> None:
    """Run the agent-hub MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
