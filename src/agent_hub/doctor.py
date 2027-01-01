"""Read-only environment diagnostics for agent-hub (`hub doctor`).

Probes external CLI binaries (`rg`, `rtk`, `graphify`, `npx`, `ccusage`, `gh`,
`node`, `git`), agent configuration directories (`codex` + `CODEX_HOME`,
`claude` + `CLAUDE_CONFIG_DIR`, `opencode`, `antigravity`), and optional
read-only `ccusage daily --json` reporting (never mixed into active context or
`saved_chars`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Literal, Sequence

from agent_hub.config import (
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    get_hooks_log_path,
    get_hub_home,
    get_raw_dir,
    get_telemetry_log_path,
    load_project_config,
)
from agent_hub.project_graph import check_graphify_health

ProbeStatus = Literal["AVAILABLE", "DEGRADED", "UNAVAILABLE"]

DOCTOR_BINARIES: tuple[str, ...] = (
    "rg",
    "rtk",
    "graphify",
    "npx",
    "ccusage",
    "gh",
    "node",
    "git",
)

_BINARY_HINTS: dict[str, str] = {
    "rg": "Install ripgrep for fast search (stdlib fallback active).",
    "rtk": "Install OSS rtk (rust-token-killer) for CLI output compression.",
    "graphify": "Install graphify CLI to build/update graphify-out/graph.json.",
    "npx": "Install Node.js/npm to run npx-based MCP servers or tools.",
    "ccusage": "Install ccusage to enable read-only daily usage reporting.",
    "gh": "Install GitHub CLI (gh) for PR/issue automation.",
    "node": "Install Node.js to execute Codex JS hook adapters.",
    "git": "Install git for worktree isolation and handoff checkpoints.",
}


def _first_line(text: str, max_len: int = 120) -> str | None:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:max_len]
    return None


def _run_probe_cmd(cmd: Sequence[str], timeout_sec: int = 5) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _detect_rtk_variant(rtk_path: str, version_text: str | None) -> str:
    combined = (version_text or "").lower()
    if "proxy" in combined:
        return "proxy"
    if "rtk" in combined or "token killer" in combined or "oss" in combined:
        # Check help output to distinguish proxy builds that still print "rtk"
        help_proc = _run_probe_cmd([rtk_path, "--help"], timeout_sec=5)
        if help_proc is not None:
            help_text = ((help_proc.stdout or "") + "\n" + (help_proc.stderr or "")).lower()
            if "proxy" in help_text and ("--listen" in help_text or "reverse proxy" in help_text):
                return "proxy"
        return "oss"
    return "unknown"


def _probe_binary(name: str, timeout_sec: int = 5) -> dict[str, Any]:
    path = shutil.which(name)
    if not path:
        return {
            "status": "UNAVAILABLE",
            "path": None,
            "version": None,
            "hint": _BINARY_HINTS.get(name, f"{name} not found on PATH."),
        }

    proc = _run_probe_cmd([path, "--version"], timeout_sec=timeout_sec)
    if proc is None:
        return {
            "status": "DEGRADED",
            "path": path,
            "version": None,
            "hint": f"{name} found on PATH but `--version` failed to execute.",
        }

    version = _first_line(proc.stdout or "") or _first_line(proc.stderr or "")
    status: ProbeStatus = "AVAILABLE" if proc.returncode == 0 else "DEGRADED"
    hint = "" if proc.returncode == 0 else f"`{name} --version` exited with code {proc.returncode}."

    result: dict[str, Any] = {
        "status": status,
        "path": path,
        "version": version,
        "hint": hint,
    }

    if name == "rtk":
        variant = _detect_rtk_variant(path, version)
        result["variant"] = variant
        if variant == "proxy":
            result["status"] = "DEGRADED"
            result["hint"] = "Proxy rtk variant detected; OSS rtk is recommended for local compression."
        elif variant == "unknown" and status == "AVAILABLE":
            result["hint"] = "Could not confirm OSS vs proxy rtk variant."

    return result


def _resolve_codex_dir() -> tuple[Path, bool]:
    raw = os.environ.get("CODEX_HOME", "").strip()
    if raw:
        return Path(raw).expanduser(), True
    return Path.home() / ".codex", False


def _resolve_claude_dir() -> tuple[Path, bool]:
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser(), True
    return Path.home() / ".claude", False


def _resolve_opencode_dir() -> tuple[Path, bool]:
    raw = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser(), True
    return Path.home() / ".config" / "opencode", False


def _resolve_antigravity_dir() -> tuple[Path, bool]:
    home = Path.home()
    cfg_dir = home / ".gemini" / "config"
    if cfg_dir.is_dir():
        return cfg_dir, False
    return home / ".gemini", False


def _probe_agent_config(
    name: str,
    config_dir: Path,
    marker_files: Sequence[str],
    env_var: str | None = None,
    env_override: bool = False,
) -> dict[str, Any]:
    if not config_dir.is_dir():
        hint = f"Config directory not found: {config_dir}"
        if env_var:
            hint += f" (override with {env_var})."
        return {
            "status": "UNAVAILABLE",
            "path": str(config_dir),
            "version": None,
            "hint": hint,
            "env_var": env_var,
            "env_override": env_override,
            "files": [],
        }

    found_files = [f for f in marker_files if (config_dir / f).is_file()]
    if found_files:
        return {
            "status": "AVAILABLE",
            "path": str(config_dir),
            "version": ",".join(found_files),
            "hint": "",
            "env_var": env_var,
            "env_override": env_override,
            "files": found_files,
        }

    expected = ", ".join(marker_files)
    return {
        "status": "DEGRADED",
        "path": str(config_dir),
        "version": None,
        "hint": f"{name} dir exists but expected config file(s) missing: {expected}.",
        "env_var": env_var,
        "env_override": env_override,
        "files": [],
    }


def probe_agent_configs() -> dict[str, dict[str, Any]]:
    """Discover and inspect Codex, Claude, OpenCode, and Antigravity config dirs."""
    from agent_hub.sync_manager import discover_codex_profiles

    codex_dir, codex_env = _resolve_codex_dir()
    claude_dir, claude_env = _resolve_claude_dir()
    opencode_dir, opencode_env = _resolve_opencode_dir()
    ag_dir, ag_env = _resolve_antigravity_dir()

    codex_entry = _probe_agent_config(
        "codex", codex_dir, ("config.toml", "hooks.json"), "CODEX_HOME", codex_env
    )
    codex_norm = os.path.normcase(str(codex_dir.expanduser()))
    profiles: list[dict[str, Any]] = []
    for pdir in discover_codex_profiles():
        is_env_primary = codex_env and os.path.normcase(str(pdir.expanduser())) == codex_norm
        p_probe = _probe_agent_config(
            "codex",
            pdir,
            ("config.toml", "hooks.json", "auth.json"),
            "CODEX_HOME" if is_env_primary else None,
            is_env_primary,
        )
        profiles.append(
            {
                "path": p_probe["path"],
                "status": p_probe["status"],
                "files": p_probe["files"],
                "version": p_probe["version"],
                "hint": p_probe["hint"],
            }
        )
    codex_entry["profiles"] = profiles

    return {
        "codex": codex_entry,
        "claude": _probe_agent_config(
            "claude", claude_dir, ("settings.json", "CLAUDE.md"), "CLAUDE_CONFIG_DIR", claude_env
        ),
        "opencode": _probe_agent_config(
            "opencode", opencode_dir, ("opencode.json",), "OPENCODE_CONFIG_DIR", opencode_env
        ),
        "antigravity": _probe_agent_config(
            "antigravity", ag_dir, ("mcp_config.json", "hooks.json"), None, ag_env
        ),
    }


def fetch_ccusage_daily(timeout_sec: int = 15) -> dict[str, Any]:
    """Run read-only `ccusage daily --json` if `ccusage` is on PATH.

    Output is kept strictly separate from active context and `saved_chars`.
    """
    ccusage_path = shutil.which("ccusage")
    if not ccusage_path:
        return {
            "status": "UNAVAILABLE",
            "path": None,
            "data": None,
            "error": "ccusage not found on PATH",
            "source": "ccusage_daily_readonly",
        }

    proc = _run_probe_cmd([ccusage_path, "daily", "--json"], timeout_sec=timeout_sec)
    if proc is None:
        return {
            "status": "DEGRADED",
            "path": ccusage_path,
            "data": None,
            "error": "ccusage invocation failed or timed out",
            "source": "ccusage_daily_readonly",
        }

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        return {
            "status": "DEGRADED",
            "path": ccusage_path,
            "data": None,
            "error": err or f"ccusage exited with code {proc.returncode}",
            "source": "ccusage_daily_readonly",
        }

    try:
        parsed = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        return {
            "status": "DEGRADED",
            "path": ccusage_path,
            "data": None,
            "error": f"invalid JSON from ccusage: {exc}",
            "source": "ccusage_daily_readonly",
        }

    return {
        "status": "AVAILABLE",
        "path": ccusage_path,
        "data": parsed,
        "error": None,
        "source": "ccusage_daily_readonly",
    }


CONTEXT_HYGIENE_LIMITS: dict[str, int] = {
    "CLAUDE.md": 80,
    f"{PROJECT_HUB_DIR}/arch.md": 80,
    f"{PROJECT_HUB_DIR}/STATE.md": 44,
}
CONTEXT_REF_DOC_MAX_LINES = 200
_HYGIENE_IGNORED_DOCS = frozenset({"legacy-instructions.md"})


def _count_file_lines(path: Path) -> int | None:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return None


def check_context_hygiene(root: str | Path) -> dict[str, Any]:
    """Check routing/reference context docs against compact line budgets (read-only)."""
    root_path = Path(root).expanduser().resolve()
    warnings: list[dict[str, Any]] = []
    checked = 0

    for rel_path, max_lines in CONTEXT_HYGIENE_LIMITS.items():
        candidate = root_path / rel_path
        if not candidate.is_file():
            continue
        line_count = _count_file_lines(candidate)
        if line_count is None:
            continue
        checked += 1
        if line_count > max_lines:
            warnings.append(
                {
                    "path": rel_path,
                    "lines": line_count,
                    "limit": max_lines,
                    "hint": f"Keep `{rel_path}` <= {max_lines} lines; move detail to `{PROJECT_HUB_DIR}/docs/`.",
                }
            )

    docs_dir = root_path / PROJECT_HUB_DIR / "docs"
    if docs_dir.is_dir():
        for doc_path in sorted(docs_dir.glob("*.md")):
            if not doc_path.is_file() or doc_path.name in _HYGIENE_IGNORED_DOCS:
                continue
            line_count = _count_file_lines(doc_path)
            if line_count is None:
                continue
            checked += 1
            if line_count > CONTEXT_REF_DOC_MAX_LINES:
                rel = f"{PROJECT_HUB_DIR}/docs/{doc_path.name}"
                warnings.append(
                    {
                        "path": rel,
                        "lines": line_count,
                        "limit": CONTEXT_REF_DOC_MAX_LINES,
                        "hint": f"Split `{rel}` into focused files <= {CONTEXT_REF_DOC_MAX_LINES} lines each.",
                    }
                )

    return {
        "status": "WARN" if warnings else "OK",
        "checked_files": checked,
        "warnings": warnings,
    }


def run_doctor(project_root: str | Path | None = None) -> dict[str, Any]:
    """Run full read-only diagnostics across binaries, agent configs, and project state."""
    t_total_start = time.perf_counter()
    root = Path(project_root or ".").expanduser().resolve()
    hub_home = get_hub_home()
    hooks_log = get_hooks_log_path()
    telemetry_log = get_telemetry_log_path()
    manifest_path = root / PROJECT_HUB_DIR / MANIFEST_FILENAME
    project_tier = load_project_config(root).tier if manifest_path.is_file() else "uninitialized"

    step_timings: dict[str, float] = {}
    binary_timings: dict[str, float] = {}
    binaries: dict[str, dict[str, Any]] = {}
    for name in DOCTOR_BINARIES:
        t0 = time.perf_counter()
        binaries[name] = _probe_binary(name)
        dur = round((time.perf_counter() - t0) * 1000.0, 2)
        binary_timings[name] = dur
        step_timings[f"binary:{name}"] = dur

    t0 = time.perf_counter()
    agents = probe_agent_configs()
    agents_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    step_timings["agents"] = agents_ms

    t0 = time.perf_counter()
    graphify_health = check_graphify_health(root)
    graphify_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    step_timings["graphify_health"] = graphify_ms

    t0 = time.perf_counter()
    context_hygiene = check_context_hygiene(root)
    hygiene_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    step_timings["context_hygiene"] = hygiene_ms

    total_ms = round((time.perf_counter() - t_total_start) * 1000.0, 2)
    slowest_name, slowest_ms = max(step_timings.items(), key=lambda kv: kv[1]) if step_timings else ("none", 0.0)

    all_entries = list(binaries.values()) + list(agents.values())
    summary = {
        "available": sum(1 for item in all_entries if item["status"] == "AVAILABLE"),
        "degraded": sum(1 for item in all_entries if item["status"] == "DEGRADED"),
        "unavailable": sum(1 for item in all_entries if item["status"] == "UNAVAILABLE"),
    }

    return {
        "python": sys.version.split()[0],
        "root": str(root),
        "hub_home": str(hub_home),
        "raw_dir_exists": get_raw_dir().is_dir(),
        "hooks_log_exists": hooks_log.is_file(),
        "telemetry_log_exists": telemetry_log.is_file(),
        "project_manifest": str(manifest_path) if manifest_path.is_file() else None,
        "project_tier": project_tier,
        "binaries": binaries,
        "agents": agents,
        "graphify_health": graphify_health,
        "context_hygiene": context_hygiene,
        "timings_ms": {
            "binaries": binary_timings,
            "agents": agents_ms,
            "graphify_health": graphify_ms,
            "context_hygiene": hygiene_ms,
            "total": total_ms,
        },
        "slowest_step": {
            "name": slowest_name,
            "duration_ms": slowest_ms,
        },
        "summary": summary,
    }
