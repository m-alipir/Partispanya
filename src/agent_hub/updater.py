"""Unified version check and self-update support for Partispanya (`hub update`)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agent_hub import __version__
from agent_hub.config import MANIFEST_FILENAME, PROJECT_HUB_DIR, get_hub_home

GITHUB_REPO = "m-alipir/Partispanya"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GIT_INSTALL_SPEC = f"git+https://github.com/{GITHUB_REPO}.git"
UPDATE_COMMAND = "hub update"
DEFAULT_CACHE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_TIMEOUT_SECONDS = 2.5

_SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def get_update_cache_path(cache_path: str | Path | None = None) -> Path:
    """Return path to the 24h update check cache file."""
    if cache_path is not None:
        return Path(cache_path).expanduser()
    return get_hub_home() / "update_check.json"


def _parse_semver(version: str | None) -> tuple[int, int, int] | None:
    """Parse major.minor.patch from a version or tag string like 'v0.2.0'."""
    if not version or not isinstance(version, str):
        return None
    match = _SEMVER_RE.match(version)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    return (major, minor, patch)


def is_newer_version(latest: str | None, current: str = __version__) -> bool:
    """Return True if `latest` represents a strictly higher SemVer than `current`."""
    latest_tuple = _parse_semver(latest)
    current_tuple = _parse_semver(current)
    if latest_tuple is None or current_tuple is None:
        return False
    return latest_tuple > current_tuple


def _normalize_result(
    raw: dict[str, Any] | None = None,
    *,
    current_version: str = __version__,
    checked_at: str | None = None,
) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    latest = data.get("latest_version")
    latest_str = str(latest).lstrip("vV") if latest else None
    status = str(data.get("status") or "unavailable")
    update_available = bool(latest_str and is_newer_version(latest_str, current_version))
    return {
        "current_version": current_version,
        "latest_version": latest_str,
        "update_available": update_available,
        "release_url": data.get("release_url") or None,
        "release_notes": str(data.get("release_notes") or ""),
        "status": status,
        "checked_at": checked_at or str(data.get("checked_at") or datetime.now(timezone.utc).isoformat()),
        "update_command": UPDATE_COMMAND,
    }


def _read_cache_raw(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None


def _write_cache_atomic(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        # Update cache writes are strictly best-effort and must never fail CLI commands.
        pass


def _is_cache_fresh(cached: dict[str, Any], ttl_seconds: int) -> bool:
    checked_raw = cached.get("checked_at")
    if not checked_raw or not isinstance(checked_raw, str):
        return False
    try:
        checked_dt = datetime.fromisoformat(checked_raw.replace("Z", "+00:00"))
        if checked_dt.tzinfo is None:
            checked_dt = checked_dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - checked_dt).total_seconds()
        return 0 <= age < ttl_seconds
    except ValueError:
        return False


def read_cached_update(cache_path: str | Path | None = None) -> dict[str, Any] | None:
    """Read cached update check without performing any network request."""
    path = get_update_cache_path(cache_path)
    cached = _read_cache_raw(path)
    if cached is None:
        return None
    return _normalize_result(cached, current_version=__version__)


def check_for_updates(
    force: bool = False,
    cache_path: str | Path | None = None,
    ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Check GitHub latest release with 24h cache and silent offline fallback."""
    path = get_update_cache_path(cache_path)
    if not force:
        cached = _read_cache_raw(path)
        if cached is not None and _is_cache_fresh(cached, ttl_seconds):
            return _normalize_result(cached, current_version=__version__)

    checked_at = datetime.now(timezone.utc).isoformat()
    req = urllib.request.Request(
        RELEASES_API_URL,
        headers={
            "User-Agent": f"Partispanya/{__version__}",
            "Accept": "application/vnd.github+json",
        },
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen

    try:
        with open_fn(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code != 200:
                raise urllib.error.HTTPError(RELEASES_API_URL, status_code, "non-200 response", None, None)
            body_bytes = resp.read()
        release = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(release, dict):
            raise ValueError("Unexpected release payload")
        tag = str(release.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV") if tag else None
        notes = str(release.get("body") or "").strip()
        if len(notes) > 500:
            notes = notes[:497] + "..."
        result = _normalize_result(
            {
                "latest_version": latest_ver,
                "release_url": release.get("html_url") or None,
                "release_notes": notes,
                "status": "ok" if latest_ver else "unavailable",
            },
            current_version=__version__,
            checked_at=checked_at,
        )
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        result = _normalize_result(
            {
                "latest_version": None,
                "release_url": None,
                "release_notes": "",
                "status": "unavailable",
            },
            current_version=__version__,
            checked_at=checked_at,
        )

    _write_cache_atomic(path, result)
    return result


def detect_install_mode(package_root: Path | None = None) -> tuple[str, Path | None]:
    """Detect whether agent-hub is running from a git checkout or a pip install."""
    root = package_root or Path(__file__).resolve().parents[2]
    if (root / ".git").exists() and (root / "pyproject.toml").is_file():
        return ("git_checkout", root)
    return ("pip", None)


def _git_is_clean(repo_root: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if proc.returncode != 0:
        return (False, (proc.stderr or proc.stdout).strip() or "git status failed")
    output = proc.stdout.strip()
    return (output == "", output)


def _git_short_head(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    commit = (proc.stdout or "").strip()
    return commit or None


def _emit_progress(on_progress: Callable[[str], None] | None, message: str) -> None:
    if on_progress is not None:
        on_progress(message)


def detect_installed_agents() -> list[str]:
    """Detect installed agent configs without running full binary diagnostics."""
    from agent_hub.doctor import probe_agent_configs

    agent_probes = probe_agent_configs()
    return [
        name
        for name in ("codex", "claude", "antigravity", "opencode")
        if str(agent_probes.get(name, {}).get("status", "")).upper() == "AVAILABLE"
    ]


def _post_update_sync(
    project_root: Path | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    from agent_hub.project_graph import init_project
    from agent_hub.skill_loader import PLATFORM_SKILL_RELATIVE_DIRS, install_orchestration_skill
    from agent_hub.sync_manager import apply_sync

    _emit_progress(on_progress, "Syncing agents & skills...")
    installed_agents = detect_installed_agents()

    sync_result: dict[str, Any] | None = None
    if installed_agents:
        sync_result = apply_sync(include_agents=installed_agents)

    synced_skills: dict[str, str] = {}
    for agent_name in installed_agents:
        if agent_name in PLATFORM_SKILL_RELATIVE_DIRS:
            synced_skills[agent_name] = str(install_orchestration_skill(agent_name))

    manifest_upgrade: dict[str, Any] | None = None
    if project_root is not None:
        manifest_path = Path(project_root).expanduser().resolve() / PROJECT_HUB_DIR / MANIFEST_FILENAME
        if manifest_path.is_file():
            _emit_progress(on_progress, "Upgrading project manifest...")
            manifest_upgrade = init_project(root=project_root, upgrade=True)

    return {
        "installed_agents": installed_agents,
        "sync": sync_result,
        "skills": synced_skills,
        "manifest_upgrade": manifest_upgrade,
    }


def run_self_update(
    check_only: bool = False,
    dry_run: bool = False,
    no_sync: bool = False,
    force: bool = False,
    project_root: str | Path | None = None,
    cache_path: str | Path | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Check and optionally apply a self-update plus post-update sync."""
    _emit_progress(on_progress, "Checking for updates...")
    check = check_for_updates(force=True, cache_path=cache_path)
    if check_only:
        return {
            "ok": True,
            "action": "check_only",
            "updated": False,
            "check": check,
        }

    install_mode, git_root = detect_install_mode()
    current = check.get("current_version", __version__)
    latest = check.get("latest_version")
    status = check.get("status", "unavailable")
    if (
        not force
        and not dry_run
        and status == "ok"
        and latest
        and not is_newer_version(latest, current)
    ):
        return {
            "ok": True,
            "action": "up_to_date",
            "updated": False,
            "install_mode": install_mode,
            "check": check,
        }

    if install_mode == "git_checkout" and git_root is not None:
        commands = [
            ["git", "pull", "--ff-only"],
            [sys.executable, "-m", "pip", "install", "-e", ".", "--no-deps"],
        ]
        cmd_cwd: str | None = str(git_root)
    else:
        commands = [
            [sys.executable, "-m", "pip", "install", "--upgrade", GIT_INSTALL_SPEC],
        ]
        cmd_cwd = None

    resolved_project = Path(project_root or ".").expanduser().resolve()
    planned_sync = [] if no_sync else [
        "sync installed agents via sync_manager.apply_sync",
        "sync multi-agent-orchestration skill via skill_loader",
        "upgrade .agent-hub/manifest.json if present",
    ]

    if dry_run:
        return {
            "ok": True,
            "action": "dry_run",
            "dry_run": True,
            "updated": False,
            "install_mode": install_mode,
            "repo_root": str(git_root) if git_root else None,
            "commands": commands,
            "planned_sync": planned_sync,
            "check": check,
        }

    commit_before: str | None = None
    commit_after: str | None = None
    if install_mode == "git_checkout" and git_root is not None:
        clean, detail = _git_is_clean(git_root)
        if not clean:
            return {
                "ok": False,
                "action": "update",
                "updated": False,
                "install_mode": install_mode,
                "repo_root": str(git_root),
                "error": f"Git checkout is not clean; commit or stash changes before updating. ({detail})",
                "check": check,
            }
        commit_before = _git_short_head(git_root)

    _emit_progress(on_progress, "Updating package...")
    executed: list[dict[str, Any]] = []
    for cmd in commands:
        proc = subprocess.run(
            cmd,
            cwd=cmd_cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        executed.append(
            {
                "command": cmd,
                "returncode": proc.returncode,
                "stdout": (proc.stdout or "").strip()[-1000:],
                "stderr": (proc.stderr or "").strip()[-1000:],
            }
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "action": "update",
                "updated": False,
                "install_mode": install_mode,
                "commands": executed,
                "error": (proc.stderr or proc.stdout or f"Command failed with exit code {proc.returncode}").strip(),
                "check": check,
            }

    if install_mode == "git_checkout" and git_root is not None:
        commit_after = _git_short_head(git_root)

    post_sync: dict[str, Any] | None = None
    if not no_sync:
        post_sync = _post_update_sync(project_root=resolved_project, on_progress=on_progress)

    result: dict[str, Any] = {
        "ok": True,
        "action": "update",
        "updated": True,
        "install_mode": install_mode,
        "repo_root": str(git_root) if git_root else None,
        "commands": executed,
        "post_sync": post_sync,
        "check": check,
    }
    if install_mode == "git_checkout":
        result["commit_before"] = commit_before
        result["commit_after"] = commit_after
    return result
