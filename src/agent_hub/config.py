"""Shared configuration, project-tier detection, and path contracts for agent-hub."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

TierName = Literal["small", "medium", "large"]

PROJECT_HUB_DIR = ".agent-hub"
MANIFEST_FILENAME = "manifest.json"
CACHE_TTL_SECONDS = 45 * 60  # 45 minutes

BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".tiff",
        ".ogg",
        ".mp3",
        ".wav",
        ".flac",
        ".aac",
        ".m4a",
        ".mp4",
        ".mkv",
        ".avi",
        ".mov",
        ".webm",
        ".ts",
        ".dll",
        ".exe",
        ".so",
        ".dylib",
        ".pyd",
        ".lib",
        ".a",
        ".o",
        ".obj",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".wasm",
        ".bin",
        ".dat",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".sqlite",
        ".sqlite3",
        ".db",
    }
)

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        "dist",
        "build",
        "target",
        "_references",
        ".agent-hub",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".next",
        ".nuxt",
        "Library",
        "Temp",
        "Obj",
        "obj",
        "bin",
        "graphify-out",
    }
)

SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".tsx",
        ".mts",
        ".cts",
        ".rs",
        ".go",
        ".cs",
        ".cpp",
        ".cc",
        ".cxx",
        ".c",
        ".h",
        ".hpp",
        ".java",
        ".kt",
        ".kts",
        ".swift",
        ".rb",
        ".php",
        ".lua",
        ".gd",
        ".sh",
        ".ps1",
        ".sql",
        ".html",
        ".css",
        ".scss",
        ".vue",
        ".svelte",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".xml",
        ".md",
    }
)


@dataclass(frozen=True)
class TierLimits:
    """Deterministic truncation ceilings per project tier."""

    tier: TierName
    read_max_lines: int
    exec_max_chars: int
    search_max_chars: int


TIER_PRESETS: dict[TierName, TierLimits] = {
    "small": TierLimits(
        tier="small",
        read_max_lines=120,
        exec_max_chars=4_000,
        search_max_chars=4_000,
    ),
    "medium": TierLimits(
        tier="medium",
        read_max_lines=180,
        exec_max_chars=8_000,
        search_max_chars=8_000,
    ),
    "large": TierLimits(
        tier="large",
        read_max_lines=260,
        exec_max_chars=14_000,
        search_max_chars=14_000,
    ),
}


@dataclass(frozen=True)
class ProjectConfig:
    """Resolved project tier, limits, and metadata."""

    root: Path
    tier: TierName
    limits: TierLimits
    source_file_count: int
    is_game_project: bool
    created_at: str | None = None
    last_activity_ts: float | None = None

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "root": str(self.root),
            "tier": self.tier,
            "limits": asdict(self.limits),
            "source_file_count": self.source_file_count,
            "is_game_project": self.is_game_project,
            "created_at": self.created_at or datetime.now(timezone.utc).isoformat(),
            "last_activity_ts": self.last_activity_ts,
        }


def get_hub_home() -> Path:
    """Return global agent-hub home (~/.agent-hub or AGENT_HUB_HOME override)."""
    override = os.environ.get("AGENT_HUB_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".agent-hub"


def get_raw_dir() -> Path:
    """Directory storing truncated raw outputs for hub_raw."""
    return get_hub_home() / "raw"


def get_logs_dir() -> Path:
    """Directory storing hooks.jsonl and telemetry.jsonl."""
    return get_hub_home() / "logs"


def get_hooks_log_path() -> Path:
    return get_logs_dir() / "hooks.jsonl"


def get_telemetry_log_path() -> Path:
    return get_logs_dir() / "telemetry.jsonl"


def get_cache_db_path() -> Path:
    return get_hub_home() / "cache.sqlite3"


def get_models_dir() -> Path:
    """Directory storing trained decision model weights and router config."""
    return get_hub_home() / "models"


def get_backups_dir() -> Path:
    """Directory storing timestamped .bak snapshots for hub sync / rollback."""
    return get_hub_home() / "backups"


def get_registry_path() -> Path:
    """Path to the registered projects index JSON."""
    return get_hub_home() / "projects.json"


def set_project_tier(root: str | Path, tier: TierName) -> ProjectConfig:
    """Persist an explicit project tier override into .agent-hub/manifest.json."""
    if tier not in TIER_PRESETS:
        raise ValueError(f"Unsupported tier: {tier!r}. Expected one of {list(TIER_PRESETS)}.")
    root_path = Path(root).expanduser().resolve()
    current = load_project_config(root_path)
    updated = ProjectConfig(
        root=root_path,
        tier=tier,
        limits=TIER_PRESETS[tier],
        source_file_count=current.source_file_count,
        is_game_project=current.is_game_project,
        created_at=current.created_at or datetime.now(timezone.utc).isoformat(),
        last_activity_ts=current.last_activity_ts,
    )
    hub_dir = root_path / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = hub_dir / MANIFEST_FILENAME
    manifest_path.write_text(
        json.dumps(updated.to_manifest_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return updated


def normalize_path(path: str | Path) -> str:
    """Canonicalize Windows/POSIX paths for deduplicated session caching."""
    return os.path.normcase(os.path.realpath(str(path)))


def is_binary_extension(path: str | Path) -> bool:
    """Check whether a file path has a known binary/media extension."""
    return Path(path).suffix.lower() in BINARY_EXTENSIONS


def format_truncation_notice(
    ref_id: str,
    shown: int,
    total: int,
    next_start: int | None = None,
    next_end: int | None = None,
) -> str:
    """Format the standard safety-valve truncation footer pointing to hub_raw."""
    start = next_start if next_start is not None else min(shown + 1, max(total, 1))
    end = next_end if next_end is not None else min(start + 119, max(total, start))
    return (
        f"[TRUNCATED: {shown}/{total} lines. Need exact missing lines? "
        f'Call hub_raw(ref_id="{ref_id}", start_line={start}, end_line={end})]'
    )


def detect_project_tier(root: str | Path) -> ProjectConfig:
    """Inspect a project root and select small/medium/large tier limits."""
    root_path = Path(root).expanduser().resolve()
    source_count = 0
    is_game_project = False

    if (root_path / "Assets").is_dir() and (root_path / "ProjectSettings").is_dir():
        is_game_project = True

    if root_path.exists():
        for dirpath, dirnames, filenames in os.walk(root_path):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
            for filename in filenames:
                lower = filename.lower()
                if lower.endswith((".csproj", ".uproject")) or lower == "project.godot":
                    is_game_project = True
                ext = Path(filename).suffix.lower()
                if ext in SOURCE_EXTENSIONS:
                    source_count += 1
                    if source_count > 500 and is_game_project:
                        break

    if is_game_project or source_count > 500:
        tier: TierName = "large"
    elif source_count >= 50:
        tier = "medium"
    else:
        tier = "small"

    return ProjectConfig(
        root=root_path,
        tier=tier,
        limits=TIER_PRESETS[tier],
        source_file_count=source_count,
        is_game_project=is_game_project,
    )


def load_project_config(root: str | Path | None = None) -> ProjectConfig:
    """Load .agent-hub/manifest.json if present; otherwise auto-detect tier."""
    root_path = Path(root).expanduser().resolve() if root else Path.cwd().resolve()
    manifest_path = root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME

    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            tier_val = data.get("tier", "small")
            if tier_val not in TIER_PRESETS:
                tier_val = "small"
            tier: TierName = tier_val
            raw_limits = data.get("limits") or {}
            preset = TIER_PRESETS[tier]
            limits = TierLimits(
                tier=tier,
                read_max_lines=int(raw_limits.get("read_max_lines", preset.read_max_lines)),
                exec_max_chars=int(raw_limits.get("exec_max_chars", preset.exec_max_chars)),
                search_max_chars=int(raw_limits.get("search_max_chars", preset.search_max_chars)),
            )
            return ProjectConfig(
                root=root_path,
                tier=tier,
                limits=limits,
                source_file_count=int(data.get("source_file_count", 0)),
                is_game_project=bool(data.get("is_game_project", False)),
                created_at=data.get("created_at"),
                last_activity_ts=data.get("last_activity_ts"),
            )
        except (OSError, ValueError, TypeError):
            pass

    return detect_project_tier(root_path)
