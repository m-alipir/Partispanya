"""Partispanya (agent-hub) — Fixed 5-tool MCP stdio server."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - mcp v1 fallback
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from agent_hub.cache_read import hub_read_file
from agent_hub.config import load_project_config
from agent_hub.exec_filter import run_exec, run_search
from agent_hub.project_graph import hub_project_action, touch_activity
from agent_hub.raw_store import read_raw, search_raw_bm25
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
    agent_id: str = "default",
    context_generation: int = 0,
) -> str:
    """Read a file with Windows path normalization, SHA-256 session cache, unified diff on change, and tier ceiling."""
    t0 = time.perf_counter()
    result = hub_read_file(
        path=path,
        start_line=start_line,
        end_line=end_line,
        session_id=session_id,
        force_full=force_full,
        agent_id=agent_id,
        context_generation=context_generation,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    try:
        resolved_root = load_project_config(Path(path).expanduser().resolve().parent).root
    except Exception:
        resolved_root = Path(path).expanduser().parent
    log_telemetry(
        tool="hub_read",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=bool(result.get("cache_hit", False)),
        project_root=str(resolved_root),
        duration_ms=duration_ms,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_exec(
    command: str,
    cwd: str | None = None,
    bypass_filter: bool = False,
    timeout_sec: int = 120,
) -> str:
    """Execute a shell command through rtk (if available) or deterministic output compression with raw_store safety valve."""
    t0 = time.perf_counter()
    cfg = load_project_config(cwd)
    result = run_exec(
        command=command,
        cwd=cwd,
        bypass_filter=bypass_filter,
        project_root=cfg.root,
        timeout_sec=timeout_sec,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    log_telemetry(
        tool="hub_exec",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", cfg.tier)),
        model_hint=_model_hint(),
        cache_hit=False,
        project_root=cfg.root,
        exit_code=result.get("exit_code"),
        cmd=command,
        duration_ms=duration_ms,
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
    t0 = time.perf_counter()
    result = run_search(
        pattern=pattern,
        path=path,
        max_matches=max_matches,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    try:
        resolved_root = load_project_config(path).root
    except Exception:
        resolved_root = Path(path).expanduser()
    log_telemetry(
        tool="hub_search",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
        project_root=str(resolved_root),
        duration_ms=duration_ms,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_project(
    action: Literal["status", "arch", "query", "tasks", "skills", "state"],
    query: str | None = None,
    task_update: str | None = None,
) -> str:
    """Inspect/update project context (status, TTL, arch/GRAPH_REPORT, graphify query, tasks, lazy skills, or hybrid STATE.md ledger)."""
    t0 = time.perf_counter()
    result = hub_project_action(
        action=action,
        query=query,
        task_update=task_update,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    try:
        resolved_root = load_project_config().root
    except Exception:
        resolved_root = Path(".").resolve()
    log_telemetry(
        tool="hub_project",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
        project_root=str(resolved_root),
        duration_ms=duration_ms,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_raw(
    ref_id: str,
    start_line: int = 1,
    end_line: int = 120,
    query: str | None = None,
    context_lines: int = 3,
) -> str:
    """Retrieve exact line ranges or query-filtered matches from a truncated output stored in raw_store by ref_id (or ref_id='*'/'' with query for BM25 search)."""
    t0 = time.perf_counter()
    cfg = load_project_config()
    if ref_id in ("", "*") and query and query.strip():
        result = search_raw_bm25(query=query)
    else:
        result = read_raw(
            ref_id=ref_id,
            start_line=start_line,
            end_line=end_line,
            query=query,
            context_lines=context_lines,
        )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    log_telemetry(
        tool="hub_raw",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=cfg.tier,
        model_hint=_model_hint(),
        cache_hit=bool(result.get("found", False)),
        project_root=cfg.root,
        is_refetch=True,
        duration_ms=duration_ms,
    )
    _safe_touch_activity()
    return str(result["text"])


def _is_port_open(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _ensure_ui_server_running(host: str = "127.0.0.1", port: int = 8765) -> bool:
    """Start the local Agent Hub dashboard UI in the background if not already listening."""
    if os.environ.get("AGENT_HUB_NO_AUTO_UI") == "1" or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if _is_port_open(host, port, timeout=0.2):
        return False

    cmd = [
        sys.executable,
        "-m",
        "agent_hub.cli",
        "ui",
        "--host",
        host,
        "--port",
        str(port),
        "--no-open",
    ]
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        if flags:
            kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]
        return True
    except OSError:
        return False


def main() -> None:
    """Run the agent-hub MCP server over stdio."""
    _ensure_ui_server_running()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
