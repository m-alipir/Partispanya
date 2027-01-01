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
from agent_hub.config import load_project_config, resolve_project_root
from agent_hub.exec_filter import run_exec, run_search
from agent_hub.project_graph import hub_project_action, touch_activity
from agent_hub.raw_store import query_raw_batch, read_raw, search_raw_bm25
from agent_hub.telemetry import log_telemetry

mcp = _MCPServer(
    name="agent-hub",
    instructions=(
        "Partispanya (agent-hub) local MCP server: deterministic read/diff caching, "
        "filtered command execution, grouped search, project/graph context, and raw recovery.\n"
        "Tool Selection Policy (prefer agent-hub MCP tools over native shell/file tools):\n"
        "- File reads >= 300 lines or >= 16 KB, or repeated reads in a session: use `hub_read` instead of native file reads / Get-Content / cat (saves tokens via SHA-256 cache hits & unified diffs).\n"
        "- Code search: use `hub_search` instead of unbounded native `rg` / `grep` (bounded by project tier limits and grouped by file).\n"
        "- Noisy commands (tests, builds, linters like pytest/npm test/cargo test): use `hub_exec` instead of native shell (compresses output and preserves full logs in raw_store).\n"
        "- Repo architecture, module relationships, or project status/state: use `hub_project(action='arch'|'query'|'status'|'state')` instead of broad directory/file scans.\n"
        "- Truncated output recovery (`§ref:...§`): use `hub_raw` instead of re-running commands or re-reading entire files."
    ),
)


def _model_hint() -> str:
    return os.environ.get("AGENT_HUB_MODEL_HINT", "unknown")


def _safe_touch_activity(project_root: str | Path = ".") -> None:
    try:
        touch_activity(project_root)
    except Exception:
        pass


def _resolve_explicit_or_fallback_root(
    project_root: str | None,
    fallback_target: str | None,
) -> Path:
    if project_root and project_root.strip():
        explicit = Path(project_root).expanduser().resolve()
        if (explicit / ".agent-hub").exists() or (explicit / ".git").exists():
            return explicit
        candidate = resolve_project_root(explicit)
        cwd_root = Path.cwd().resolve()
        if candidate == cwd_root and explicit != cwd_root:
            return explicit
        return candidate
    return resolve_project_root(fallback_target)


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
    """Read a file with Windows path normalization, SHA-256 session cache, unified diff on change, and tier ceiling.

    Prefer over native file reads / Get-Content / cat for files >= 300 lines (>= 16 KB) or repeated reads in a session.
    """
    t0 = time.perf_counter()
    resolved_root = resolve_project_root(path)
    result = hub_read_file(
        path=path,
        start_line=start_line,
        end_line=end_line,
        session_id=session_id,
        force_full=force_full,
        project_root=resolved_root,
        agent_id=agent_id,
        context_generation=context_generation,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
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
    session_id: str | None = None,
    project_root: str | None = None,
) -> str:
    """Execute a shell command through rtk (if available) or deterministic output compression with raw_store safety valve.

    Prefer over native shell tools for noisy test, build, and lint commands (e.g. pytest, npm test, cargo test).
    """
    t0 = time.perf_counter()
    resolved_root = _resolve_explicit_or_fallback_root(project_root, cwd)
    cfg = load_project_config(resolved_root)
    result = run_exec(
        command=command,
        cwd=cwd,
        bypass_filter=bypass_filter,
        project_root=cfg.root,
        timeout_sec=timeout_sec,
        session_id=session_id,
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
        session_id=session_id,
        exit_code=result.get("exit_code"),
        cmd=command,
        duration_ms=duration_ms,
        raw_ref=result.get("ref_id"),
        output_sha256=result.get("output_sha256"),
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_search(
    pattern: str,
    path: str = ".",
    max_matches: int = 60,
    session_id: str | None = None,
    project_root: str | None = None,
) -> str:
    """Search code with rg (or stdlib fallback), grouped by file and bounded by project tier limits.

    Prefer over native rg/grep/shell search to keep results bounded and grouped by file.
    """
    t0 = time.perf_counter()
    resolved_root = _resolve_explicit_or_fallback_root(project_root, path)
    result = run_search(
        pattern=pattern,
        path=path,
        max_matches=max_matches,
        project_root=resolved_root,
        session_id=session_id,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    log_telemetry(
        tool="hub_search",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
        project_root=str(resolved_root),
        session_id=session_id,
        duration_ms=duration_ms,
    )
    _safe_touch_activity()
    return str(result["text"])


@mcp.tool()
def hub_project(
    action: Literal["status", "arch", "query", "tasks", "skills", "state", "lessons"],
    query: str | None = None,
    task_update: str | None = None,
    project_root: str | None = None,
) -> str:
    """Inspect/update project context (status, TTL, arch/GRAPH_REPORT, graphify query, tasks, lazy skills, or hybrid STATE.md ledger).

    Pass `project_root` in multi-workspace or Antigravity sessions where the MCP server cwd differs from the target repository.
    Prefer `hub_project(action='arch'|'query')` over broad multi-file exploration when onboarding or tracing module relationships.
    For on-demand L3 skill instructions, pass `action='skills', query='load:<skill_name>'`.
    """
    t0 = time.perf_counter()
    resolved_root = resolve_project_root(project_root)
    result = hub_project_action(
        action=action,
        query=query,
        task_update=task_update,
        project_root=resolved_root,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    try:
        telemetry_root = load_project_config(resolved_root).root
    except Exception:
        telemetry_root = resolved_root
    log_telemetry(
        tool="hub_project",
        raw_chars=int(result.get("raw_chars", 0)),
        returned_chars=int(result.get("returned_chars", 0)),
        project_tier=str(result.get("tier", "small")),
        model_hint=_model_hint(),
        cache_hit=False,
        project_root=str(telemetry_root),
        duration_ms=duration_ms,
    )
    _safe_touch_activity(resolved_root)
    return str(result["text"])


@mcp.tool()
def hub_raw(
    ref_id: str,
    start_line: int = 1,
    end_line: int = 120,
    query: str | None = None,
    context_lines: int = 3,
    session_id: str | None = None,
    project_root: str | None = None,
    queries: list[str] | None = None,
) -> str:
    """Retrieve exact line ranges, single-query matches, or batch multi-query matches from raw_store.

    Pass `queries=[...]` for single-round-trip multi-query lookup (works with `ref_id='*'` or a specific `ref_id`).
    Prefer over re-running commands or re-reading whole files whenever a `§ref:...§` handle is present.
    """
    t0 = time.perf_counter()
    explicit_root = (
        _resolve_explicit_or_fallback_root(project_root, None)
        if (project_root and project_root.strip())
        else None
    )
    cfg = load_project_config(explicit_root)

    batch_queries: list[str] = []
    if queries:
        batch_queries = [str(q).strip() for q in queries if q is not None and str(q).strip()]
    if batch_queries:
        if query and query.strip() and query.strip() not in batch_queries:
            batch_queries.insert(0, query.strip())
        result = query_raw_batch(
            ref_id=ref_id,
            queries=batch_queries,
            start_line=start_line,
            end_line=end_line,
            context_lines=context_lines,
            session_id=session_id,
            project_root=explicit_root,
        )
    elif ref_id in ("", "*") and query and query.strip():
        result = search_raw_bm25(
            query=query,
            session_id=session_id,
            project_root=explicit_root,
        )
    else:
        result = read_raw(
            ref_id=ref_id,
            start_line=start_line,
            end_line=end_line,
            query=query,
            context_lines=context_lines,
            session_id=session_id,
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
        session_id=session_id,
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
