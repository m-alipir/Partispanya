"""Shared configuration, project-tier detection, and path contracts for agent-hub."""

from __future__ import annotations

import ctypes
import json
import locale
import os
import sys
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

TierName = Literal["small", "medium", "large", "massive"]

PROJECT_HUB_DIR = ".agent-hub"
MANIFEST_FILENAME = "manifest.json"
GLOBAL_CONFIG_FILENAME = "global.json"
STATE_JSON_FILENAME = "state.json"
STATE_MD_FILENAME = "STATE.md"
CACHE_TTL_SECONDS = 45 * 60  # 45 minutes

INSTALL_MODES: tuple[str, ...] = (
    "global_prompt",
    "project_only",
    "global_local_only",
    "global_shared",
)

INSTALL_MODE_DEFAULTS: dict[str, dict[str, Any]] = {
    "global_prompt": {"prompt_uninitialized": True, "default_scope": "local_only"},
    "project_only": {"prompt_uninitialized": False, "default_scope": "local_only"},
    "global_local_only": {"prompt_uninitialized": False, "default_scope": "local_only"},
    "global_shared": {"prompt_uninitialized": False, "default_scope": "shared"},
}

RoleValue = str | list[str]

DEFAULT_ROLE_MATRIX: dict[str, dict[str, RoleValue]] = {
    "codex": {
        "orchestrator": "gpt-6.3-astra",
        "expert": "gpt-6.2-sol",
        "worker": "gpt-6-luna",
    },
    "antigravity": {
        "orchestrator": "neon",
        "expert": "carbon",
        "worker": "helium",
    },
    "qwen": {
        "orchestrator": "qwen4-max",
        "expert": "deepseek-v4-pro",
        "worker": "qwen3.8-flash",
    },
    "claude": {
        "orchestrator": "opus-5.6",
        "expert": "opus-5.6",
        "worker": "sonnet-5.6",
    },
}

SESSION_TOKEN_THRESHOLDS: dict[TierName, int] = {
    "small": 45_000,
    "medium": 60_000,
    "large": 80_000,
    "massive": 100_000,
}

MODEL_TOKEN_THRESHOLDS: dict[str, dict[str, Any]] = {
    "heavy": {
        "keywords": ("astra", "carbon", "neon", "opus", "qwen4-max", "qwen-max", "pro"),
        "warn": 65_000,
        "critical": 120_000,
        "hard_block": True,
    },
    "medium": {
        "keywords": ("sol", "helium", "sonnet", "qwen-coder", "qwen-plus"),
        "warn": 120_000,
        "critical": 220_000,
        "hard_block": True,
    },
    "worker": {
        "keywords": ("luna", "hydrogen", "flash", "haiku", "mini", "qwen3.8-flash"),
        "warn": 250_000,
        "critical": None,
        "hard_block": False,
    },
    "local": {
        "keywords": ("llama", "ollama", "local", "opencoder"),
        "warn": 250_000,
        "critical": None,
        "hard_block": False,
    },
}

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

UNITY_YAML_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".unity",
        ".prefab",
        ".asset",
        ".mat",
        ".meta",
        ".controller",
        ".anim",
    }
)

GAME_PROJECT_MAX_WORKERS_CAP = 3


def resolve_default_workers_cap(tier: str, is_game_project: bool = False) -> int:
    """Return default parallel worker cap, capped to 3 for Unity/game projects."""
    preset = TIER_PRESETS.get(tier, TIER_PRESETS["small"])  # type: ignore[arg-type]
    if is_game_project:
        return min(preset.max_parallel_workers_cap, GAME_PROJECT_MAX_WORKERS_CAP)
    return preset.max_parallel_workers_cap


@dataclass(frozen=True)
class TierLimits:
    """Deterministic truncation ceilings per project tier."""

    tier: TierName
    read_max_lines: int
    exec_max_chars: int
    search_max_chars: int
    max_parallel_workers_cap: int = 3


TIER_PRESETS: dict[TierName, TierLimits] = {
    "small": TierLimits(
        tier="small",
        read_max_lines=120,
        exec_max_chars=4_000,
        search_max_chars=4_000,
        max_parallel_workers_cap=3,
    ),
    "medium": TierLimits(
        tier="medium",
        read_max_lines=180,
        exec_max_chars=8_000,
        search_max_chars=8_000,
        max_parallel_workers_cap=6,
    ),
    "large": TierLimits(
        tier="large",
        read_max_lines=260,
        exec_max_chars=14_000,
        search_max_chars=14_000,
        max_parallel_workers_cap=10,
    ),
    "massive": TierLimits(
        tier="massive",
        read_max_lines=320,
        exec_max_chars=18_000,
        search_max_chars=18_000,
        max_parallel_workers_cap=10,
    ),
}


@dataclass(frozen=True)
class ProjectConfig:
    """Resolved project tier, limits, role matrix, and metadata."""

    root: Path
    tier: TierName
    limits: TierLimits
    source_file_count: int
    is_game_project: bool
    created_at: str | None = None
    last_activity_ts: float | None = None
    roles: dict[str, dict[str, RoleValue]] | None = None

    def resolved_roles(self) -> dict[str, dict[str, RoleValue]]:
        return normalize_role_matrix(self.roles)

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "version": 2,
            "root": str(self.root),
            "tier": self.tier,
            "limits": asdict(self.limits),
            "user_hard_limits": {
                "max_parallel_workers_cap": self.limits.max_parallel_workers_cap,
            },
            "source_file_count": self.source_file_count,
            "is_game_project": self.is_game_project,
            "created_at": self.created_at or datetime.now(timezone.utc).isoformat(),
            "last_activity_ts": self.last_activity_ts,
            "roles": self.resolved_roles(),
            "session_token_threshold": get_session_token_threshold(self.tier),
        }


def normalize_role_value(val: Any) -> RoleValue | None:
    """Normalize a single role value into a string or deduplicated list[str].

    Accepts a single string, a comma-separated string, or a list/tuple of strings.
    Single-item results are stored as ``str``; multi-item results as ``list[str]``.
    """
    if isinstance(val, str):
        parts = [p.strip() for p in val.split(",") if p.strip()]
    elif isinstance(val, (list, tuple)):
        parts = []
        for item in val:
            if isinstance(item, str):
                parts.extend(p.strip() for p in item.split(",") if p.strip())
    else:
        return None
    if not parts:
        return None
    deduped = list(dict.fromkeys(parts))
    return deduped[0] if len(deduped) == 1 else deduped


def format_role_value(val: Any) -> str:
    """Render a role value (str or list[str]) as a compact comma-separated string."""
    norm = normalize_role_value(val)
    if norm is None:
        return ""
    if isinstance(norm, list):
        return ", ".join(norm)
    return norm


def get_default_role_matrix() -> dict[str, dict[str, RoleValue]]:
    """Return a mutable deep copy of the default 3-role platform matrix."""
    return {plat: dict(mapping) for plat, mapping in DEFAULT_ROLE_MATRIX.items()}


def normalize_role_matrix(raw_roles: dict[str, Any] | None) -> dict[str, dict[str, RoleValue]]:
    """Merge partial/custom role definitions onto DEFAULT_ROLE_MATRIX."""
    merged = get_default_role_matrix()
    if not isinstance(raw_roles, dict):
        return merged
    for platform, mapping in raw_roles.items():
        if not isinstance(mapping, dict):
            continue
        plat_key = str(platform).strip().lower()
        base = merged.setdefault(plat_key, {"orchestrator": "", "expert": "", "worker": ""})
        for role_key in ("orchestrator", "expert", "worker"):
            norm = normalize_role_value(mapping.get(role_key))
            if norm is not None:
                base[role_key] = norm
    return merged


def get_session_token_threshold(tier: str) -> int:
    """Return marathon session token ceiling for the given project tier."""
    return SESSION_TOKEN_THRESHOLDS.get(tier, SESSION_TOKEN_THRESHOLDS["medium"])  # type: ignore[arg-type]


def get_model_token_thresholds(model_name: str | None) -> dict[str, Any]:
    """Return warn/critical/hard_block token thresholds for a given model name."""
    low = str(model_name or "").strip().lower()
    for tier_key in ("local", "worker", "heavy", "medium"):
        spec = MODEL_TOKEN_THRESHOLDS[tier_key]
        if any(re.search(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])", low) for kw in spec["keywords"]):
            return {
                "tier": tier_key,
                "warn": spec["warn"],
                "critical": spec["critical"],
                "hard_block": spec["hard_block"],
            }
    return {
        "tier": "medium",
        "warn": MODEL_TOKEN_THRESHOLDS["medium"]["warn"],
        "critical": MODEL_TOKEN_THRESHOLDS["medium"]["critical"],
        "hard_block": MODEL_TOKEN_THRESHOLDS["medium"]["hard_block"],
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


def get_outcomes_log_path() -> Path:
    return get_logs_dir() / "outcomes.jsonl"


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


def get_global_config_path() -> Path:
    """Path to the global agent-hub settings JSON (`~/.agent-hub/global.json`)."""
    return get_hub_home() / GLOBAL_CONFIG_FILENAME


SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "tr")
VALID_LANGUAGE_SETTINGS: tuple[str, ...] = ("auto", "en", "tr")


def _is_turkish_locale_tag(value: str | None) -> bool:
    if not value:
        return False
    norm = str(value).strip().lower().replace("-", "_")
    return norm == "tr" or norm.startswith("tr_") or "turkish" in norm or "türkçe" in norm


def detect_system_language() -> str:
    """Detect OS UI language: returns 'tr' if Turkish, otherwise 'en'."""
    for env_key in ("PARTISPANYA_LANG", "AGENT_HUB_LANG"):
        override = (os.environ.get(env_key) or "").strip().lower()
        if override in SUPPORTED_LANGUAGES:
            return override

    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        env_val = os.environ.get(env_key)
        if env_val:
            return "tr" if _is_turkish_locale_tag(env_val) else "en"

    if sys.platform == "win32":
        try:
            lcid = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
            # Primary language ID for Turkish is 0x1F (31)
            if (lcid & 0x3FF) == 0x1F:
                return "tr"
            if lcid > 0:
                return "en"
        except Exception:
            pass

    try:
        loc, _enc = locale.getlocale()
        if _is_turkish_locale_tag(loc):
            return "tr"
    except Exception:
        pass
    return "en"


def _default_global_config() -> dict[str, Any]:
    mode = "global_prompt"
    meta = INSTALL_MODE_DEFAULTS[mode]
    return {
        "schema_version": 1,
        "install_mode": mode,
        "prompt_uninitialized": bool(meta["prompt_uninitialized"]),
        "default_scope": str(meta["default_scope"]),
        "language": "auto",
        "ignored_projects": [],
    }


def _normalize_global_config(raw: Any) -> dict[str, Any]:
    base = _default_global_config()
    if not isinstance(raw, dict):
        return base
    mode = str(raw.get("install_mode", base["install_mode"])).strip().lower()
    if mode not in INSTALL_MODE_DEFAULTS:
        mode = "global_prompt"
    meta = INSTALL_MODE_DEFAULTS[mode]

    default_scope = str(raw.get("default_scope", meta["default_scope"])).strip().lower()
    if default_scope not in {"local_only", "shared"}:
        default_scope = str(meta["default_scope"])

    language = str(raw.get("language", base["language"])).strip().lower()
    if language not in VALID_LANGUAGE_SETTINGS:
        language = "auto"

    raw_ignored = raw.get("ignored_projects")
    ignored: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_ignored, list):
        for item in raw_ignored:
            if not isinstance(item, str) or not item.strip():
                continue
            norm = normalize_path(item.strip())
            if norm not in seen:
                seen.add(norm)
                ignored.append(str(Path(item.strip()).expanduser().resolve()))

    out: dict[str, Any] = {
        "schema_version": int(raw.get("schema_version", 1)) if isinstance(raw.get("schema_version"), int) else 1,
        "install_mode": mode,
        "prompt_uninitialized": bool(raw.get("prompt_uninitialized", meta["prompt_uninitialized"])),
        "default_scope": default_scope,
        "language": language,
        "ignored_projects": ignored,
    }
    if isinstance(raw.get("updated_at"), str):
        out["updated_at"] = raw["updated_at"]
    return out


def load_global_config() -> dict[str, Any]:
    """Load `~/.agent-hub/global.json`, defaulting safely to `global_prompt` when missing."""
    path = get_global_config_path()
    if not path.is_file():
        return _default_global_config()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return _default_global_config()
    return _normalize_global_config(parsed)


def save_global_config(config: dict[str, Any]) -> dict[str, Any]:
    """Atomically persist normalized global config to `~/.agent-hub/global.json`."""
    normalized = _normalize_global_config(config)
    normalized["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = get_global_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
    payload = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp_path.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return normalized


def set_install_mode(mode: str) -> dict[str, Any]:
    """Set global install mode and persist its `prompt_uninitialized` and `default_scope` defaults."""
    mode_key = str(mode).strip().lower()
    if mode_key not in INSTALL_MODE_DEFAULTS:
        raise ValueError(f"Unsupported install mode: {mode!r}. Expected one of {list(INSTALL_MODES)}.")
    cfg = load_global_config()
    meta = INSTALL_MODE_DEFAULTS[mode_key]
    cfg["install_mode"] = mode_key
    cfg["prompt_uninitialized"] = bool(meta["prompt_uninitialized"])
    cfg["default_scope"] = str(meta["default_scope"])
    return save_global_config(cfg)


def set_language(language: str) -> dict[str, Any]:
    """Persist UI/CLI language preference ('auto', 'en', or 'tr') in global.json."""
    lang_key = str(language).strip().lower()
    if lang_key not in VALID_LANGUAGE_SETTINGS:
        raise ValueError(
            f"Unsupported language: {language!r}. Expected one of {list(VALID_LANGUAGE_SETTINGS)}."
        )
    cfg = load_global_config()
    cfg["language"] = lang_key
    return save_global_config(cfg)


def get_effective_language(cfg: dict[str, Any] | None = None) -> str:
    """Resolve effective language ('en' or 'tr') from global config or system locale."""
    loaded = cfg if isinstance(cfg, dict) else load_global_config()
    pref = str(loaded.get("language", "auto")).strip().lower()
    if pref in SUPPORTED_LANGUAGES:
        return pref
    return detect_system_language()


def ignore_project(root: str | Path) -> dict[str, Any]:
    """Add a project root to `ignored_projects` in `~/.agent-hub/global.json`."""
    root_path = Path(root).expanduser().resolve()
    target_key = normalize_path(root_path)
    cfg = load_global_config()
    ignored: list[str] = list(cfg.get("ignored_projects") or [])
    if not any(normalize_path(p) == target_key for p in ignored):
        ignored.append(str(root_path))
    cfg["ignored_projects"] = ignored
    return save_global_config(cfg)


def unignore_project(root: str | Path) -> dict[str, Any]:
    """Remove a project root from `ignored_projects` in `~/.agent-hub/global.json`."""
    root_path = Path(root).expanduser().resolve()
    target_key = normalize_path(root_path)
    cfg = load_global_config()
    ignored: list[str] = [
        p for p in (cfg.get("ignored_projects") or []) if normalize_path(p) != target_key
    ]
    cfg["ignored_projects"] = ignored
    return save_global_config(cfg)


def validate_max_workers(max_workers: int) -> int:
    """Validate parallel sub-agent worker cap (1..16)."""
    if isinstance(max_workers, bool):
        raise ValueError("max_workers must be an integer between 1 and 16.")
    try:
        value = int(max_workers)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_workers must be an integer between 1 and 16.") from exc
    if value < 1 or value > 16:
        raise ValueError(f"max_workers must be between 1 and 16 (got {value}).")
    return value


def set_project_tier(
    root: str | Path,
    tier: TierName,
    sync_codex: bool | None = None,
    local_only: bool = False,
) -> ProjectConfig:
    """Persist an explicit project tier override into .agent-hub/manifest.json."""
    if tier not in TIER_PRESETS:
        raise ValueError(f"Unsupported tier: {tier!r}. Expected one of {list(TIER_PRESETS)}.")
    root_path = Path(root).expanduser().resolve()
    current = load_project_config(root_path)
    new_limits = TIER_PRESETS[tier]
    hub_dir = root_path / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = hub_dir / MANIFEST_FILENAME

    manifest_data: dict[str, Any]
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError, TypeError):
            manifest_data = {}
    else:
        manifest_data = current.to_manifest_dict()

    manifest_data.setdefault("version", 2)
    manifest_data["root"] = str(root_path)
    manifest_data["tier"] = tier
    manifest_data["limits"] = asdict(new_limits)
    manifest_data["source_file_count"] = current.source_file_count
    manifest_data["is_game_project"] = current.is_game_project
    manifest_data.setdefault("created_at", current.created_at or datetime.now(timezone.utc).isoformat())
    if current.last_activity_ts is not None:
        manifest_data["last_activity_ts"] = current.last_activity_ts
    if "roles" not in manifest_data:
        manifest_data["roles"] = current.resolved_roles()
    manifest_data["session_token_threshold"] = get_session_token_threshold(tier)

    raw_hard = manifest_data.get("user_hard_limits")
    hard_limits = dict(raw_hard) if isinstance(raw_hard, dict) else {}
    hard_limits["max_parallel_workers_cap"] = new_limits.max_parallel_workers_cap
    manifest_data["user_hard_limits"] = hard_limits

    manifest_path.write_text(
        json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    should_sync = (
        bool(sync_codex)
        if sync_codex is not None
        else (root_path / ".codex" / "config.toml").is_file()
    )
    if should_sync:
        from agent_hub.sync_manager import sync_project_codex_concurrency

        sync_project_codex_concurrency(
            root_path,
            new_limits.max_parallel_workers_cap,
            local_only=local_only,
        )

    return load_project_config(root_path)


def set_project_max_workers(
    project_root: str | Path,
    max_workers: int,
    sync_codex: bool = True,
    local_only: bool = False,
) -> ProjectConfig:
    """Persist user-controlled `max_parallel_workers_cap` (1..16) into manifest.json.

    Preserves existing `roles`, `preset`, and all other manifest fields.
    Optionally syncs `<project_root>/.codex/config.toml` with
    `[agents]\\nmax_concurrent_threads_per_session = <max_workers>`.
    """
    value = validate_max_workers(max_workers)
    root_path = Path(project_root).expanduser().resolve()
    current = load_project_config(root_path)
    hub_dir = root_path / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = hub_dir / MANIFEST_FILENAME

    manifest_data: dict[str, Any]
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError, TypeError):
            manifest_data = {}
    else:
        manifest_data = current.to_manifest_dict()

    manifest_data.setdefault("version", 2)
    manifest_data.setdefault("root", str(root_path))
    manifest_data.setdefault("tier", current.tier)
    raw_limits = manifest_data.get("limits")
    limits_dict = dict(raw_limits) if isinstance(raw_limits, dict) else asdict(current.limits)
    limits_dict["max_parallel_workers_cap"] = value
    manifest_data["limits"] = limits_dict

    raw_hard = manifest_data.get("user_hard_limits")
    hard_limits = dict(raw_hard) if isinstance(raw_hard, dict) else {}
    hard_limits["max_parallel_workers_cap"] = value
    manifest_data["user_hard_limits"] = hard_limits

    if "roles" not in manifest_data:
        manifest_data["roles"] = current.resolved_roles()
    manifest_data.setdefault("source_file_count", current.source_file_count)
    manifest_data.setdefault("is_game_project", current.is_game_project)
    manifest_data.setdefault("created_at", current.created_at or datetime.now(timezone.utc).isoformat())
    manifest_data.setdefault("session_token_threshold", get_session_token_threshold(current.tier))

    manifest_path.write_text(
        json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    if sync_codex:
        from agent_hub.sync_manager import sync_project_codex_concurrency

        sync_project_codex_concurrency(root_path, value, local_only=local_only)

    return load_project_config(root_path)


def get_project_roles(root: str | Path | None = None) -> dict[str, dict[str, RoleValue]]:
    """Return normalized platform->role->model(s) matrix for a project."""
    return load_project_config(root).resolved_roles()


def set_project_roles(
    root: str | Path,
    roles: dict[str, dict[str, Any]],
) -> ProjectConfig:
    """Persist updated platform 3-role matrix into .agent-hub/manifest.json."""
    root_path = Path(root).expanduser().resolve()
    current = load_project_config(root_path)
    merged_roles = normalize_role_matrix(roles)
    updated = ProjectConfig(
        root=root_path,
        tier=current.tier,
        limits=current.limits,
        source_file_count=current.source_file_count,
        is_game_project=current.is_game_project,
        created_at=current.created_at or datetime.now(timezone.utc).isoformat(),
        last_activity_ts=current.last_activity_ts,
        roles=merged_roles,
    )
    hub_dir = root_path / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = hub_dir / MANIFEST_FILENAME

    manifest_data: dict[str, Any]
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_data = loaded if isinstance(loaded, dict) else updated.to_manifest_dict()
        except (OSError, ValueError, TypeError):
            manifest_data = updated.to_manifest_dict()
    else:
        manifest_data = updated.to_manifest_dict()

    manifest_data.setdefault("version", 2)
    manifest_data.setdefault("root", str(root_path))
    manifest_data["roles"] = merged_roles

    manifest_path.write_text(
        json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return updated


def get_orchestrator_lock(root: str | Path | None = None) -> bool:
    """Return whether `role_policies.orchestrator.strict_orchestrator_lock` is enabled (default True)."""
    root_path = Path(root).expanduser().resolve() if root else Path.cwd().resolve()
    manifest_path = root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return True
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return True
    if not isinstance(data, dict):
        return True
    role_policies = data.get("role_policies")
    if not isinstance(role_policies, dict):
        return True
    orchestrator = role_policies.get("orchestrator")
    if not isinstance(orchestrator, dict):
        return True
    if orchestrator.get("strict_orchestrator_lock") is False:
        return False
    return True


def set_orchestrator_lock(root: str | Path, locked: bool) -> bool:
    """Persist `role_policies.orchestrator.strict_orchestrator_lock` while preserving other manifest fields."""
    if not isinstance(locked, bool):
        raise ValueError("locked must be a boolean.")
    root_path = Path(root).expanduser().resolve()
    hub_dir = root_path / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = hub_dir / MANIFEST_FILENAME

    manifest_data: dict[str, Any]
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_data = loaded if isinstance(loaded, dict) else load_project_config(root_path).to_manifest_dict()
        except (OSError, ValueError, TypeError):
            manifest_data = load_project_config(root_path).to_manifest_dict()
    else:
        manifest_data = load_project_config(root_path).to_manifest_dict()

    raw_policies = manifest_data.get("role_policies")
    policies = dict(raw_policies) if isinstance(raw_policies, dict) else {}
    raw_orch = policies.get("orchestrator")
    orch = dict(raw_orch) if isinstance(raw_orch, dict) else {}
    orch["strict_orchestrator_lock"] = locked
    policies["orchestrator"] = orch
    manifest_data["role_policies"] = policies

    tmp_path = manifest_path.with_suffix(f"{manifest_path.suffix}.{os.getpid()}.tmp")
    payload = json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp_path.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(tmp_path, manifest_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return locked


def update_platform_roles(
    root: str | Path,
    platform: str,
    overrides: dict[str, Any] | None = None,
) -> dict[str, RoleValue]:
    """Update only ``roles.<platform>`` in ``.agent-hub/manifest.json``.

    Preserves all existing top-level manifest fields and all other platform blocks.
    """
    plat_key = str(platform).strip().lower()
    if plat_key not in DEFAULT_ROLE_MATRIX:
        raise ValueError(
            f"Unsupported platform: {platform!r}. Expected one of {list(DEFAULT_ROLE_MATRIX)}."
        )
    root_path = Path(root).expanduser().resolve()
    hub_dir = root_path / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = hub_dir / MANIFEST_FILENAME

    manifest_data: dict[str, Any]
    if manifest_path.is_file():
        try:
            parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_data = parsed if isinstance(parsed, dict) else load_project_config(root_path).to_manifest_dict()
        except (OSError, ValueError, TypeError):
            manifest_data = load_project_config(root_path).to_manifest_dict()
    else:
        manifest_data = load_project_config(root_path).to_manifest_dict()

    existing_roles = manifest_data.get("roles")
    roles_dict: dict[str, Any] = dict(existing_roles) if isinstance(existing_roles, dict) else get_default_role_matrix()

    existing_plat = roles_dict.get(plat_key)
    plat_roles: dict[str, RoleValue] = dict(DEFAULT_ROLE_MATRIX[plat_key])
    if isinstance(existing_plat, dict):
        for role_key in ("orchestrator", "expert", "worker"):
            norm = normalize_role_value(existing_plat.get(role_key))
            if norm is not None:
                plat_roles[role_key] = norm

    if isinstance(overrides, dict):
        for role_key in ("orchestrator", "expert", "worker"):
            if role_key in overrides and overrides[role_key] is not None:
                norm = normalize_role_value(overrides[role_key])
                if norm is not None:
                    plat_roles[role_key] = norm

    roles_dict[plat_key] = plat_roles
    manifest_data["roles"] = roles_dict

    manifest_path.write_text(
        json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return plat_roles


def normalize_path(path: str | Path) -> str:
    """Canonicalize Windows/POSIX paths for deduplicated session caching."""
    return os.path.normcase(os.path.realpath(str(path)))


def is_binary_extension(path: str | Path) -> bool:
    """Check whether a file path has a known binary/media extension."""
    return Path(path).suffix.lower() in BINARY_EXTENSIONS


_TEXT_ALLOWED_CTRL = frozenset(b"\t\n\r\f\b")


def is_binary_file(path: str | Path) -> bool:
    """Content-aware binary check supporting TypeScript vs MPEG-TS disambiguation."""
    if is_binary_extension(path):
        return True
    p = Path(path)
    try:
        with p.open("rb") as fh:
            chunk = fh.read(8192)
    except OSError:
        return False
    if not chunk:
        return False
    if b"\x00" in chunk:
        return True
    if (
        p.suffix.lower() == ".ts"
        and len(chunk) >= 377
        and chunk[0] == 0x47
        and chunk[188] == 0x47
        and chunk[376] == 0x47
    ):
        return True
    non_text = sum(1 for b in chunk if (b < 0x20 and b not in _TEXT_ALLOWED_CTRL) or b == 0x7F)
    return (non_text / len(chunk)) > 0.30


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
    home_path = Path.home().resolve()
    if root_path == root_path.parent or root_path == home_path:
        return ProjectConfig(
            root=root_path,
            tier="small",
            limits=TIER_PRESETS["small"],
            source_file_count=0,
            is_game_project=False,
        )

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
                    if source_count > 1500:
                        massive_preset = TIER_PRESETS["massive"]
                        massive_limits = (
                            TierLimits(
                                tier="massive",
                                read_max_lines=massive_preset.read_max_lines,
                                exec_max_chars=massive_preset.exec_max_chars,
                                search_max_chars=massive_preset.search_max_chars,
                                max_parallel_workers_cap=resolve_default_workers_cap("massive", is_game_project),
                            )
                            if is_game_project
                            else massive_preset
                        )
                        return ProjectConfig(
                            root=root_path,
                            tier="massive",
                            limits=massive_limits,
                            source_file_count=source_count,
                            is_game_project=is_game_project,
                        )

    if source_count > 1500:
        tier: TierName = "massive"
    elif is_game_project or source_count > 500:
        tier = "large"
    elif source_count >= 50:
        tier = "medium"
    else:
        tier = "small"

    preset = TIER_PRESETS[tier]
    limits = (
        TierLimits(
            tier=tier,
            read_max_lines=preset.read_max_lines,
            exec_max_chars=preset.exec_max_chars,
            search_max_chars=preset.search_max_chars,
            max_parallel_workers_cap=resolve_default_workers_cap(tier, is_game_project),
        )
        if is_game_project
        else preset
    )
    return ProjectConfig(
        root=root_path,
        tier=tier,
        limits=limits,
        source_file_count=source_count,
        is_game_project=is_game_project,
    )


def resolve_project_root(target: str | Path | None = None) -> Path:
    """Walk up from a file or directory to the nearest `.agent-hub` or `.git` root.

    Falls back to the current working directory if no project marker is found.
    """
    fallback = Path.cwd().resolve()
    if target is None or str(target).strip() == "":
        start = fallback
    else:
        try:
            start = Path(target).expanduser().resolve()
        except OSError:
            start = Path(target).expanduser()
        if start.is_file():
            start = start.parent

    skip_roots: set[Path] = set()
    try:
        skip_roots.add(Path.home().resolve())
    except OSError:
        pass

    current = start
    for _ in range(25):
        if current not in skip_roots:
            if (current / PROJECT_HUB_DIR / MANIFEST_FILENAME).is_file():
                return current
            if (current / PROJECT_HUB_DIR).is_dir():
                return current
            if (current / ".git").exists():
                return current
        parent = current.parent
        if parent == current:
            break
        current = parent
    return fallback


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
            is_game = bool(data.get("is_game_project", False))
            raw_limits = data.get("limits") or {}
            raw_hard = data.get("user_hard_limits") if isinstance(data.get("user_hard_limits"), dict) else {}
            preset = TIER_PRESETS[tier]
            default_cap = resolve_default_workers_cap(tier, is_game)
            if "max_parallel_workers_cap" in raw_hard:
                raw_cap = raw_hard["max_parallel_workers_cap"]
            elif is_game:
                raw_cap = default_cap
            else:
                raw_cap = raw_limits.get("max_parallel_workers_cap", default_cap)
            try:
                cap_val = max(1, min(16, int(raw_cap)))
            except (TypeError, ValueError):
                cap_val = default_cap
            limits = TierLimits(
                tier=tier,
                read_max_lines=int(raw_limits.get("read_max_lines", preset.read_max_lines)),
                exec_max_chars=int(raw_limits.get("exec_max_chars", preset.exec_max_chars)),
                search_max_chars=int(raw_limits.get("search_max_chars", preset.search_max_chars)),
                max_parallel_workers_cap=cap_val,
            )
            return ProjectConfig(
                root=root_path,
                tier=tier,
                limits=limits,
                source_file_count=int(data.get("source_file_count", 0)),
                is_game_project=bool(data.get("is_game_project", False)),
                created_at=data.get("created_at"),
                last_activity_ts=data.get("last_activity_ts"),
                roles=normalize_role_matrix(data.get("roles")),
            )
        except (OSError, ValueError, TypeError):
            pass

    return detect_project_tier(root_path)
