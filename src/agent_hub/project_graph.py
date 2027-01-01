"""Project graph, .agent-hub/ workspace state, and cache-TTL helpers.

Integrates with Graphify's existing CLI and `graphify-out/` artifacts
(`graph.json` and `GRAPH_REPORT.md`) without implementing a custom AST parser.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from agent_hub import __version__
from agent_hub.config import (
    CACHE_TTL_SECONDS,
    IGNORED_DIRS,
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    STATE_JSON_FILENAME,
    STATE_MD_FILENAME,
    TIER_PRESETS,
    detect_project_tier,
    get_hub_home,
    get_registry_path,
    load_global_config,
    load_project_config,
    normalize_path,
    normalize_role_matrix,
    validate_max_workers,
)
from agent_hub.presets import (
    CONTEXT_PROFILES,
    DEFAULT_COMPACTION_MODE,
    DEFAULT_CONTEXT_PROFILE,
    DEFAULT_PRESET,
    DEFAULT_ROLES,
)
from agent_hub.skill_loader import list_skills_index, load_skill_body, match_skills
from agent_hub.state_manager import (
    _atomic_write_text,
    _safe_read_json,
    load_state,
    render_state_md,
    save_state,
    seal_checkpoint,
    update_state_fields,
)

CACHE_TTL_EXPIRED_MESSAGE = (
    "CACHE_TTL_EXPIRED: Resume yerine .agent-hub/tasks.md üzerinden temiz oturum öner"
)

CLAUDE_BLOAT_LINE_THRESHOLD = 200
CLAUDE_INDEX_MAX_LINES = 80
DEFAULT_ARCH_MAX_CHARS = 4_000
DEFAULT_QUERY_MAX_CHARS = 3_500
DEFAULT_TASKS_MAX_CHARS = 3_000
DEFAULT_SKILLS_MAX_CHARS = 3_500
DEFAULT_SKILL_BODY_MAX_CHARS = 6_000

GRAPHIFY_BLOCK_START = "<!-- graphify-summary:start -->"
GRAPHIFY_BLOCK_END = "<!-- graphify-summary:end -->"
GRAPHIFY_UPDATE_TIMEOUT_SECONDS = 60


def _graphify_out_dir(root: Path) -> Path:
    """Resolve graphify output directory, honoring GRAPHIFY_OUT env override."""
    override = (os.environ.get("GRAPHIFY_OUT") or "").strip()
    if override:
        out = Path(override)
        return out if out.is_absolute() else root / out
    return root / "graphify-out"


def _manifest_path(root: Path) -> Path:
    return root / PROJECT_HUB_DIR / MANIFEST_FILENAME


def _default_arch_md(root: Path, tier: str, source_count: int, is_game: bool) -> str:
    kind = "game project" if is_game else "software project"
    return (
        f"# Architecture — {root.name}\n\n"
        f"- Tier: `{tier}` ({source_count} source files, {kind})\n"
        "- Graph: run `graphify` to populate `graphify-out/GRAPH_REPORT.md`.\n"
        "- Keep this file concise (<80 lines); put deep docs in `.agent-hub/docs/`.\n"
    )


def _default_tasks_md() -> str:
    return (
        "# Tasks\n\n"
        "## Active\n"
        "- [ ] Populate architecture summary in `.agent-hub/arch.md`.\n\n"
        "## Completed\n"
    )


def _build_claude_index(
    root: Path,
    legacy_rel_path: str,
    original_lines: list[str],
) -> str:
    """Build a compact (<80 line) CLAUDE.md index pointing to archived docs."""
    headings: list[str] = []
    for line in original_lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            headings.append(stripped.lstrip("#").strip())
        if len(headings) >= 20:
            break

    lines = [
        f"# {root.name} — Project Index",
        "",
        "Full legacy instructions were archived to keep context lean:",
        f"- Legacy instructions: `{legacy_rel_path}` ({len(original_lines)} lines)",
        "- Architecture summary: `.agent-hub/arch.md`",
        "- Active task state: `.agent-hub/tasks.md`",
        "- Knowledge graph report: `graphify-out/GRAPH_REPORT.md` (if generated)",
        "",
        "## Workflow",
        "- Start with `hub_project(action=\"status\")` for compact project state.",
        "- Query code structure via `hub_project(action=\"query\", query=\"...\")`.",
        "- Read targeted line ranges instead of dumping whole large files.",
    ]
    if headings:
        lines.append("")
        lines.append("## Archived Sections")
        for heading in headings:
            if heading:
                lines.append(f"- {heading}")

    return "\n".join(lines[: CLAUDE_INDEX_MAX_LINES - 1]) + "\n"


def _archive_claude_bloat(root: Path, docs_dir: Path) -> bool:
    """Archive CLAUDE.md if it exceeds 200 lines. Never touches AGENTS.md."""
    claude_path = root / "CLAUDE.md"
    if not claude_path.is_file():
        return False

    content = claude_path.read_text(encoding="utf-8", errors="replace")
    original_lines = content.splitlines()
    if len(original_lines) <= CLAUDE_BLOAT_LINE_THRESHOLD:
        return False

    legacy_path = docs_dir / "legacy-instructions.md"
    docs_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(legacy_path, content)

    index_text = _build_claude_index(
        root=root,
        legacy_rel_path=f"{PROJECT_HUB_DIR}/docs/legacy-instructions.md",
        original_lines=original_lines,
    )
    _atomic_write_text(claude_path, index_text)
    return True


LOCAL_GIT_EXCLUDE_ENTRIES: tuple[str, ...] = (
    ".agent-hub/",
    "graphify-out/",
    ".codex/",
    ".worktrees/",
)

MANIFEST_SCHEMA_VERSION = 2
DRIFT_CHECK_FILENAME = "drift_check.json"
DRIFT_CHECK_TTL_SECONDS = 24 * 60 * 60
REQUIRED_MANIFEST_FIELDS: tuple[str, ...] = (
    "schema_version",
    "partispanya_version",
    "preset",
    "session_start_mode",
    "compaction_mode",
    "context_profile",
    "role_policies",
)


def _resolve_git_common_dir(root_path: Path) -> Path | None:
    """Resolve the git common directory for a repo or linked worktree."""
    dot_git = root_path / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        match = re.match(r"^gitdir:\s*(.+)$", text, flags=re.IGNORECASE)
        if not match:
            return None
        raw_gitdir = match.group(1).strip()
        gitdir = Path(raw_gitdir)
        if not gitdir.is_absolute():
            gitdir = (root_path / gitdir).resolve()
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            try:
                common_rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                if common_rel:
                    common = Path(common_rel)
                    return common.resolve() if common.is_absolute() else (gitdir / common).resolve()
            except OSError:
                pass
        return gitdir
    return None


def ensure_local_git_exclude(root: str | Path = ".") -> dict[str, Any]:
    """Append agent-hub local paths to `.git/info/exclude` without touching `.gitignore`."""
    root_path = Path(root).expanduser().resolve()
    git_dir = _resolve_git_common_dir(root_path)
    if git_dir is None:
        return {
            "is_git_repo": False,
            "updated": False,
            "exclude_path": None,
            "added": [],
            "entries": list(LOCAL_GIT_EXCLUDE_ENTRIES),
        }

    exclude_path = git_dir / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing_text = ""
    if exclude_path.is_file():
        existing_text = exclude_path.read_text(encoding="utf-8", errors="replace")

    existing_lines = {ln.strip() for ln in existing_text.splitlines() if ln.strip()}
    added = [entry for entry in LOCAL_GIT_EXCLUDE_ENTRIES if entry not in existing_lines]

    if added:
        prefix = ""
        if existing_text:
            prefix = existing_text if existing_text.endswith("\n") else existing_text + "\n"
        new_text = prefix + "\n".join(added) + "\n"
        _atomic_write_text(exclude_path, new_text)

    return {
        "is_git_repo": True,
        "updated": bool(added),
        "exclude_path": str(exclude_path),
        "added": added,
        "entries": list(LOCAL_GIT_EXCLUDE_ENTRIES),
    }


def _apply_additive_manifest_defaults(manifest_data: dict[str, Any]) -> list[str]:
    """Fill missing newer manifest keys without overwriting existing user values."""
    added_fields: list[str] = []

    if "schema_version" not in manifest_data:
        manifest_data["schema_version"] = MANIFEST_SCHEMA_VERSION
        added_fields.append("schema_version")

    if "partispanya_version" not in manifest_data or not manifest_data.get("partispanya_version"):
        manifest_data["partispanya_version"] = __version__
        added_fields.append("partispanya_version")

    if "preset" not in manifest_data or not manifest_data.get("preset"):
        manifest_data["preset"] = DEFAULT_PRESET
        added_fields.append("preset")

    if "session_start_mode" not in manifest_data or not manifest_data.get("session_start_mode"):
        manifest_data["session_start_mode"] = "passive_brief"
        added_fields.append("session_start_mode")

    if "compaction_mode" not in manifest_data or not manifest_data.get("compaction_mode"):
        manifest_data["compaction_mode"] = DEFAULT_COMPACTION_MODE
        added_fields.append("compaction_mode")

    if "context_profile" not in manifest_data or not manifest_data.get("context_profile"):
        preset_candidate = str(manifest_data.get("preset") or "").strip().lower()
        manifest_data["context_profile"] = (
            preset_candidate if preset_candidate in CONTEXT_PROFILES else DEFAULT_CONTEXT_PROFILE
        )
        added_fields.append("context_profile")

    tier_val = str(manifest_data.get("tier") or "small")
    is_game = bool(manifest_data.get("is_game_project", False))
    from agent_hub.config import resolve_default_workers_cap

    default_cap = resolve_default_workers_cap(tier_val, is_game)
    raw_limits = manifest_data.get("limits")
    if isinstance(raw_limits, dict) and "max_parallel_workers_cap" not in raw_limits:
        updated_limits = dict(raw_limits)
        updated_limits["max_parallel_workers_cap"] = default_cap
        manifest_data["limits"] = updated_limits
        added_fields.append("limits.max_parallel_workers_cap")

    raw_hard = manifest_data.get("user_hard_limits")
    if not isinstance(raw_hard, dict):
        manifest_data["user_hard_limits"] = {
            "max_parallel_workers_cap": default_cap,
        }
        added_fields.append("user_hard_limits.max_parallel_workers_cap")
    elif "max_parallel_workers_cap" not in raw_hard:
        updated_hard = dict(raw_hard)
        updated_hard["max_parallel_workers_cap"] = default_cap
        manifest_data["user_hard_limits"] = updated_hard
        added_fields.append("user_hard_limits.max_parallel_workers_cap")

    raw_policies = manifest_data.get("role_policies")
    if not isinstance(raw_policies, dict):
        manifest_data["role_policies"] = {"researcher": copy.deepcopy(DEFAULT_ROLES["researcher"])}
        added_fields.append("role_policies.researcher")
    elif "researcher" not in raw_policies or not isinstance(raw_policies.get("researcher"), dict):
        updated_policies = dict(raw_policies)
        updated_policies["researcher"] = copy.deepcopy(DEFAULT_ROLES["researcher"])
        manifest_data["role_policies"] = updated_policies
        added_fields.append("role_policies.researcher")

    return added_fields


def init_project(
    root: str | Path = ".",
    archive_bloat: bool = False,
    local_only: bool | None = None,
    upgrade: bool = False,
    max_workers: int | None = None,
    sync_codex: bool | None = None,
) -> dict[str, Any]:
    """Initialize `.agent-hub/` directory and optional CLAUDE.md bloat archiving.

    When `local_only` is None, inherits from `~/.agent-hub/global.json` (`default_scope`).
    When `.agent-hub/manifest.json` already exists, performs a non-destructive additive
    upgrade without overwriting existing `tier`, `role_matrix`, `platform_roles`, `preset`,
    custom `role_policies`, `STATE.md`, or `arch.md`.

    Never reads, modifies, or deletes `AGENTS.md`.
    """
    root_path = Path(root).expanduser().resolve()
    global_cfg = load_global_config()
    effective_local_only = (
        str(global_cfg.get("default_scope", "local_only")).lower() == "local_only"
        if local_only is None
        else bool(local_only)
    )

    hub_dir = root_path / PROJECT_HUB_DIR
    docs_dir = hub_dir / "docs"
    hub_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    manifest_file = _manifest_path(root_path)
    created: list[str] = []
    added_fields: list[str] = []
    upgraded = False

    detected = None
    existing: dict[str, Any] | None = None
    if manifest_file.is_file():
        maybe_existing = _safe_read_json(manifest_file, None)
        if isinstance(maybe_existing, dict):
            existing = maybe_existing

    if upgrade and existing is not None:
        manifest_data = copy.deepcopy(existing)
        added_fields = _apply_additive_manifest_defaults(manifest_data)
        upgraded = bool(added_fields)
        if "roles" not in manifest_data and "role_matrix" not in manifest_data and "platform_roles" not in manifest_data:
            manifest_data["roles"] = normalize_role_matrix(None)
            added_fields.append("roles")
            upgraded = True
    else:
        detected = detect_project_tier(root_path)
        manifest_data = detected.to_manifest_dict()
        if existing is not None:
            manifest_data = copy.deepcopy(existing)
            added_fields = _apply_additive_manifest_defaults(manifest_data)
            upgraded = bool(added_fields)
            if "roles" not in manifest_data and "role_matrix" not in manifest_data and "platform_roles" not in manifest_data:
                manifest_data["roles"] = normalize_role_matrix(None)
                added_fields.append("roles")
                upgraded = True
        else:
            _apply_additive_manifest_defaults(manifest_data)
            created.append(f"{PROJECT_HUB_DIR}/{MANIFEST_FILENAME}")

    if manifest_data.get("partispanya_version") != __version__:
        manifest_data["partispanya_version"] = __version__
        if existing is not None:
            if "partispanya_version" not in added_fields:
                added_fields.append("partispanya_version")
            upgraded = True

    if manifest_data.get("last_activity_ts") is None:
        manifest_data["last_activity_ts"] = time.time()

    if max_workers is not None:
        cap_val = validate_max_workers(max_workers)
        limits_dict = dict(manifest_data.get("limits") or {})
        limits_dict["max_parallel_workers_cap"] = cap_val
        manifest_data["limits"] = limits_dict
        hard_dict = dict(manifest_data.get("user_hard_limits") or {})
        hard_dict["max_parallel_workers_cap"] = cap_val
        manifest_data["user_hard_limits"] = hard_dict

    _atomic_write_text(
        manifest_file,
        json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n",
    )

    arch_file = hub_dir / "arch.md"
    if not arch_file.is_file():
        _atomic_write_text(
            arch_file,
            _default_arch_md(
                root=root_path,
                tier=str(manifest_data.get("tier") or (detected.tier if detected else "small")),
                source_count=int(manifest_data.get("source_file_count", detected.source_file_count if detected else 0)),
                is_game=bool(manifest_data.get("is_game_project", detected.is_game_project if detected else False)),
            ),
        )
        created.append(f"{PROJECT_HUB_DIR}/arch.md")

    tasks_file = hub_dir / "tasks.md"
    if not tasks_file.is_file():
        _atomic_write_text(tasks_file, _default_tasks_md())
        created.append(f"{PROJECT_HUB_DIR}/tasks.md")

    state_json_file = hub_dir / STATE_JSON_FILENAME
    state_md_file = hub_dir / STATE_MD_FILENAME
    if not state_json_file.is_file() and not state_md_file.is_file():
        current_state = load_state(root_path)
        save_state(root_path, current_state)
        created.append(f"{PROJECT_HUB_DIR}/{STATE_JSON_FILENAME}")
        created.append(f"{PROJECT_HUB_DIR}/{STATE_MD_FILENAME}")
    elif not state_json_file.is_file():
        current_state = load_state(root_path)
        _atomic_write_text(
            state_json_file,
            json.dumps(current_state, indent=2, ensure_ascii=False) + "\n",
        )
        created.append(f"{PROJECT_HUB_DIR}/{STATE_JSON_FILENAME}")
    elif not state_md_file.is_file():
        current_state = load_state(root_path)
        _atomic_write_text(state_md_file, render_state_md(current_state))
        created.append(f"{PROJECT_HUB_DIR}/{STATE_MD_FILENAME}")

    archived_claude_md = False
    if archive_bloat:
        archived_claude_md = _archive_claude_bloat(root_path, docs_dir)

    local_excluded = False
    exclude_result: dict[str, Any] | None = None
    if effective_local_only:
        exclude_result = ensure_local_git_exclude(root_path)
        local_excluded = bool(exclude_result.get("exclude_path"))

    register_project(root_path)

    from agent_hub.config import resolve_default_workers_cap

    resolved_tier = str(manifest_data.get("tier") or (detected.tier if detected else "small"))
    resolved_game = bool(manifest_data.get("is_game_project", detected.is_game_project if detected else False))
    default_cap = resolve_default_workers_cap(resolved_tier, resolved_game)
    raw_hard = manifest_data.get("user_hard_limits") if isinstance(manifest_data.get("user_hard_limits"), dict) else {}
    raw_limits = manifest_data.get("limits") if isinstance(manifest_data.get("limits"), dict) else {}
    effective_cap = int(
        raw_hard.get(
            "max_parallel_workers_cap",
            raw_limits.get("max_parallel_workers_cap", default_cap),
        )
    )

    codex_installed = shutil.which("codex") is not None or (Path.home() / ".codex").is_dir()
    should_sync_codex = (
        bool(sync_codex)
        if sync_codex is not None
        else (max_workers is not None or codex_installed)
    )
    codex_sync_result: dict[str, Any] | None = None
    if should_sync_codex:
        from agent_hub.sync_manager import sync_project_codex_concurrency

        codex_sync_result = sync_project_codex_concurrency(
            root_path,
            effective_cap,
            local_only=effective_local_only,
        )

    return {
        "root": str(root_path),
        "hub_dir": str(hub_dir),
        "tier": resolved_tier,
        "partispanya_version": str(manifest_data.get("partispanya_version") or __version__),
        "max_parallel_workers_cap": effective_cap,
        "source_file_count": int(manifest_data.get("source_file_count", detected.source_file_count if detected else 0)),
        "is_game_project": bool(manifest_data.get("is_game_project", detected.is_game_project if detected else False)),
        "created": created,
        "archived_claude_md": archived_claude_md,
        "upgraded": upgraded,
        "upgrade_requested": bool(upgrade),
        "added_fields": added_fields,
        "local_only": effective_local_only,
        "local_excluded": local_excluded,
        "git_exclude_path": exclude_result.get("exclude_path") if exclude_result else None,
        "codex_sync": codex_sync_result,
    }


def _load_registry_entries() -> list[dict[str, Any]]:
    registry_path = get_registry_path()
    if not registry_path.is_file():
        return []
    raw = _safe_read_json(registry_path, None)
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        items = raw.get("projects")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _save_registry_entries(entries: list[dict[str, Any]]) -> None:
    registry_path = get_registry_path()
    payload = {"version": 1, "projects": entries}
    _atomic_write_text(
        registry_path,
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
    )


def _is_temp_or_pytest_path(path: Path) -> bool:
    norm = normalize_path(path).replace("\\", "/").lower()
    temp_root = normalize_path(Path(tempfile.gettempdir())).replace("\\", "/").lower().rstrip("/")
    if norm == temp_root or norm.startswith(temp_root + "/"):
        return True
    if "/pytest-" in norm or "/appdata/local/temp/" in norm or "/tmp/" in norm:
        return True
    return False


def register_project(root: str | Path = ".") -> dict[str, Any]:
    """Register or update a project entry in the global `projects.json` registry."""
    root_path = Path(root).expanduser().resolve()
    cfg = load_project_config(root_path)
    out_dir = _graphify_out_dir(root_path)
    tasks_path = root_path / PROJECT_HUB_DIR / "tasks.md"

    entry: dict[str, Any] = {
        "root": str(root_path),
        "name": root_path.name,
        "tier": cfg.tier,
        "limits": asdict(cfg.limits),
        "has_graphify": (out_dir / "graph.json").is_file(),
        "tasks_preview": _active_tasks_preview(tasks_path),
        "last_activity_ts": cfg.last_activity_ts if cfg.last_activity_ts is not None else time.time(),
    }

    if _is_temp_or_pytest_path(root_path) and not _is_temp_or_pytest_path(get_hub_home()):
        return entry

    target_key = normalize_path(root_path)
    entries = _load_registry_entries()
    replaced = False
    for idx, existing in enumerate(entries):
        existing_root = existing.get("root")
        if isinstance(existing_root, str) and normalize_path(existing_root) == target_key:
            entries[idx] = entry
            replaced = True
            break
    if not replaced:
        entries.append(entry)

    _save_registry_entries(entries)
    return entry


def list_registered_projects() -> list[dict[str, Any]]:
    """Return registered projects that exist on disk, sorted by most recent activity first."""
    hub_in_temp = _is_temp_or_pytest_path(get_hub_home())
    entries = []
    for item in _load_registry_entries():
        raw_root = item.get("root")
        if not isinstance(raw_root, str):
            continue
        p = Path(raw_root)
        if not p.is_dir():
            continue
        if not hub_in_temp and _is_temp_or_pytest_path(p):
            continue
        entries.append(item)
    entries.sort(
        key=lambda item: float(item.get("last_activity_ts") or 0.0),
        reverse=True,
    )
    return entries


def upgrade_all_projects(local_only: bool | None = None) -> dict[str, Any]:
    """Upgrade all existing projects in `~/.agent-hub/projects.json` and prune missing/temp paths."""
    raw_entries = _load_registry_entries()
    hub_in_temp = _is_temp_or_pytest_path(get_hub_home())

    kept_entries: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    pruned: list[str] = []

    for item in raw_entries:
        raw_root = item.get("root")
        if not isinstance(raw_root, str) or not raw_root.strip():
            pruned.append(str(raw_root))
            continue
        p = Path(raw_root).expanduser()
        if not p.is_dir():
            pruned.append(raw_root)
            continue
        if _is_temp_or_pytest_path(p) and not hub_in_temp:
            pruned.append(raw_root)
            continue
        key = normalize_path(p)
        if key in seen_keys:
            pruned.append(raw_root)
            continue
        seen_keys.add(key)
        kept_entries.append(item)

    if pruned:
        _save_registry_entries(kept_entries)

    results: list[dict[str, Any]] = []
    all_ok = True
    upgraded_count = 0

    for item in kept_entries:
        proj_root = str(item["root"])
        try:
            res = init_project(root=proj_root, local_only=local_only, upgrade=True)
            was_upgraded = bool(res.get("upgraded"))
            if was_upgraded:
                upgraded_count += 1
            results.append(
                {
                    "root": res["root"],
                    "ok": True,
                    "upgraded": was_upgraded,
                    "added_fields": list(res.get("added_fields") or []),
                    "partispanya_version": res.get("partispanya_version", __version__),
                    "tier": res.get("tier"),
                }
            )
        except Exception as exc:
            all_ok = False
            results.append(
                {
                    "root": proj_root,
                    "ok": False,
                    "upgraded": False,
                    "added_fields": [],
                    "error": str(exc),
                }
            )

    return {
        "ok": all_ok,
        "partispanya_version": __version__,
        "total_checked": len(results),
        "total_upgraded": upgraded_count,
        "pruned_count": len(pruned),
        "pruned": pruned,
        "projects": results,
    }


def _get_drift_check_path() -> Path:
    return get_hub_home() / DRIFT_CHECK_FILENAME


def _missing_drift_manifest_fields(manifest: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    sv = manifest.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, (int, float)) or sv < MANIFEST_SCHEMA_VERSION:
        missing.append("schema_version")
    pv = manifest.get("partispanya_version")
    if not isinstance(pv, str) or not pv.strip():
        missing.append("partispanya_version")
    preset = manifest.get("preset")
    if not isinstance(preset, str) or not preset.strip():
        missing.append("preset")
    ssm = manifest.get("session_start_mode")
    if not isinstance(ssm, str) or not ssm.strip():
        missing.append("session_start_mode")
    cm = manifest.get("compaction_mode")
    if not isinstance(cm, str) or not cm.strip():
        missing.append("compaction_mode")
    cp = manifest.get("context_profile")
    if not isinstance(cp, str) or not cp.strip():
        missing.append("context_profile")
    rp = manifest.get("role_policies")
    if not isinstance(rp, dict) or not rp:
        missing.append("role_policies")
    return missing


def _check_codex_hooks_js_matcher(
    codex_hooks_paths: Sequence[str | Path] | None = None,
) -> list[str]:
    if codex_hooks_paths is None:
        from agent_hub.sync_manager import discover_codex_profiles

        paths = [p / "hooks.json" for p in discover_codex_profiles() if (p / "hooks.json").is_file()]
    else:
        paths = [Path(p) for p in codex_hooks_paths if Path(p).is_file()]

    for hooks_path in paths:
        data = _safe_read_json(hooks_path, None)
        if not isinstance(data, dict):
            return ["codex hooks.json missing js matcher"]
        hooks_obj = data.get("hooks")
        pre_tool = hooks_obj.get("PreToolUse") if isinstance(hooks_obj, dict) else None
        has_js = False
        if isinstance(pre_tool, list):
            for entry in pre_tool:
                if not isinstance(entry, dict):
                    continue
                matcher = entry.get("matcher")
                if isinstance(matcher, str) and re.search(r"\bjs\b", matcher):
                    has_js = True
                    break
        if not has_js:
            return ["codex hooks.json missing js matcher"]
    return []


def build_graphify_advisory(
    root: str | Path,
    manifest: dict[str, Any] | None = None,
    *,
    has_graph: bool | None = None,
) -> str:
    """Return a tier-aware, user-confirmed Graphify recommendation (empty for small or opt-out)."""
    root_path = Path(root).expanduser().resolve()
    if manifest is None:
        loaded = _safe_read_json(_manifest_path(root_path), None)
        manifest = loaded if isinstance(loaded, dict) else {}
    if bool(manifest.get("graphify_opt_out", False)):
        return ""
    tier = str(manifest.get("tier") or "small").strip().lower()
    if tier not in {"medium", "large"}:
        return ""
    if has_graph is None:
        has_graph = bool(check_graphify_health(root_path).get("has_graph"))
    if has_graph:
        return ""
    if tier == "large":
        return (
            "## Graphify Advisory (large project — strongly recommended)\n"
            "- `graphify-out/graph.json` is missing in this large project. Graphify is strongly recommended for low-token architecture navigation.\n"
            '- Ask the user first before installing or indexing: "This is a large project without Graphify — should I install/build Graphify (`graphify-out/graph.json`) now, or set `graphify_opt_out: true` in `.agent-hub/manifest.json`?"'
        )
    return (
        "## Graphify Advisory (medium project)\n"
        "- `graphify-out/graph.json` is not set up yet. If this codebase has multiple interconnected modules, Graphify can reduce exploration tokens.\n"
        '- Ask the user before installing or indexing: "Would you like me to set up Graphify for this project, or skip it (`graphify_opt_out: true`)?"'
    )


def check_project_drift(
    root: str | Path = ".",
    *,
    force: bool = False,
    now: float | None = None,
    codex_hooks_paths: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Lightweight drift check with <5ms fast path using `~/.agent-hub/drift_check.json`.

    Skips full inspection when `manifest.partispanya_version == __version__` AND
    the last check for this project was <24h ago (unless `force=True`).
    Never writes inside the project directory.
    """
    root_path = Path(root).expanduser().resolve()
    now_ts = time.time() if now is None else float(now)

    manifest_file = _manifest_path(root_path)
    manifest = _safe_read_json(manifest_file, None) if manifest_file.is_file() else None
    manifest_version = (
        str(manifest.get("partispanya_version") or "").strip()
        if isinstance(manifest, dict)
        else ""
    )

    drift_file = _get_drift_check_path()
    drift_store = _safe_read_json(drift_file, None) if drift_file.is_file() else None
    projects_map: dict[str, Any] = (
        dict(drift_store["projects"])
        if isinstance(drift_store, dict) and isinstance(drift_store.get("projects"), dict)
        else {}
    )

    project_key = normalize_path(root_path)
    prev_entry = projects_map.get(project_key)
    last_checked_ts: float | None = None
    if isinstance(prev_entry, dict) and prev_entry.get("last_checked_ts") is not None:
        try:
            last_checked_ts = float(prev_entry["last_checked_ts"])
        except (TypeError, ValueError):
            last_checked_ts = None

    version_matches = bool(manifest_version and manifest_version == __version__)
    within_ttl = (
        last_checked_ts is not None
        and 0.0 <= (now_ts - last_checked_ts) < DRIFT_CHECK_TTL_SECONDS
    )

    if not force and version_matches and within_ttl:
        return {
            "checked": False,
            "skipped": True,
            "reason": "ttl_valid",
            "root": str(root_path),
            "partispanya_version": __version__,
            "manifest_version": manifest_version,
            "issues": [],
            "nudge": "",
        }

    issues: list[str] = []

    # (a) Manifest fields & version
    if not isinstance(manifest, dict):
        issues.append("manifest.json missing")
    else:
        missing = _missing_drift_manifest_fields(manifest)
        if missing:
            issues.append(f"manifest missing {', '.join(missing)}")
        if manifest_version and manifest_version != __version__:
            issues.append(f"manifest version {manifest_version} != {__version__}")

    # (b) graphify-out/graph.json missing (medium/large unless opted out) or stale
    gh = check_graphify_health(root_path)
    tier = str(manifest.get("tier") or "small").strip().lower() if isinstance(manifest, dict) else "small"
    graphify_opt_out = bool(manifest.get("graphify_opt_out", False)) if isinstance(manifest, dict) else False
    has_graph = bool(gh.get("has_graph"))
    if not has_graph:
        if tier in {"medium", "large"} and not graphify_opt_out:
            issues.append("graphify missing")
    elif gh.get("stale"):
        issues.append("graphify stale")
    graphify_advisory = build_graphify_advisory(root_path, manifest if isinstance(manifest, dict) else {}, has_graph=has_graph)

    # (c) STATE.md missing
    if not (root_path / PROJECT_HUB_DIR / STATE_MD_FILENAME).is_file():
        issues.append("STATE.md missing")

    # (d) Codex hooks.json missing js matcher
    issues.extend(_check_codex_hooks_js_matcher(codex_hooks_paths))

    projects_map[project_key] = {
        "last_checked_ts": now_ts,
        "partispanya_version": __version__,
        "manifest_version": manifest_version or None,
        "issues": issues,
    }
    try:
        _atomic_write_text(
            drift_file,
            json.dumps({"version": 1, "projects": projects_map}, indent=2, ensure_ascii=False) + "\n",
        )
    except OSError:
        pass

    if not issues:
        nudge = ""
    elif issues == ["graphify missing"]:
        nudge = "⚠️ Partispanya drift: graphify missing — ask the user before setting up Graphify"
    else:
        nudge = f"⚠️ Partispanya drift: {', '.join(issues)} — run 'hub upgrade --all'"
    reason = "force" if force else ("version_mismatch" if not version_matches else "ttl_expired")
    return {
        "checked": True,
        "skipped": False,
        "reason": reason,
        "root": str(root_path),
        "partispanya_version": __version__,
        "manifest_version": manifest_version or None,
        "issues": issues,
        "nudge": nudge,
        "graphify_advisory": graphify_advisory,
    }


def _build_graphify_summary_block(
    out_dir: Path,
    node_count: int,
    edge_count: int,
    report_text: str,
) -> str:
    lines = [
        GRAPHIFY_BLOCK_START,
        "## Graphify Summary",
        f"- Nodes: {node_count} | Edges: {edge_count}",
        f"- Output: `{out_dir.name}/graph.json`",
    ]
    if report_text.strip():
        report_lines = [ln.rstrip() for ln in report_text.strip().splitlines()]
        excerpt = "\n".join(report_lines[:45]).strip()
        excerpt, _, _ = _cap_text(excerpt, 2_000)
        lines.append("")
        lines.append(excerpt)
    lines.append(GRAPHIFY_BLOCK_END)
    return "\n".join(lines)


def _sync_arch_md_with_block(arch_path: Path, root: Path, block: str) -> None:
    arch_path.parent.mkdir(parents=True, exist_ok=True)
    if arch_path.is_file():
        existing = arch_path.read_text(encoding="utf-8", errors="replace")
        pattern = re.compile(
            re.escape(GRAPHIFY_BLOCK_START) + r".*?" + re.escape(GRAPHIFY_BLOCK_END),
            re.DOTALL,
        )
        if pattern.search(existing):
            updated = pattern.sub(lambda _m: block, existing)
        else:
            updated = existing.rstrip() + "\n\n" + block + "\n"
    else:
        cfg = load_project_config(root)
        base = _default_arch_md(root, cfg.tier, cfg.source_file_count, cfg.is_game_project)
        updated = base.rstrip() + "\n\n" + block + "\n"
    _atomic_write_text(arch_path, updated)


_BENIGN_GRAPHIFY_WARNINGS: tuple[str, ...] = (
    "skill dir exists but skill.md is missing",
)


def _filter_graphify_stderr(raw: str) -> str:
    """Drop known benign stderr warnings from graphify CLI output."""
    kept: list[str] = []
    for line in (raw or "").splitlines():
        lowered = line.strip().lower()
        if not lowered:
            continue
        if any(marker in lowered for marker in _BENIGN_GRAPHIFY_WARNINGS):
            continue
        kept.append(line.strip())
    return "\n".join(kept)


def check_graphify_health(root: str | Path = ".") -> dict[str, Any]:
    """Check `graphify-out/graph.json` integrity and staleness vs `src/` mtimes."""
    root_path = Path(root).expanduser().resolve()
    out_dir = _graphify_out_dir(root_path)
    graph_path = out_dir / "graph.json"
    cli = shutil.which("graphify")

    if not graph_path.is_file():
        return {
            "status": "UNAVAILABLE",
            "graph_path": str(graph_path),
            "has_graph": False,
            "node_count": 0,
            "edge_count": 0,
            "stale": True,
            "graph_mtime": None,
            "newest_src_file": None,
            "newest_src_mtime": None,
            "graphify_cli": cli,
            "error": "graphify-out/graph.json missing",
        }

    try:
        graph_mtime = graph_path.stat().st_mtime
    except OSError as exc:
        return {
            "status": "DEGRADED",
            "graph_path": str(graph_path),
            "has_graph": True,
            "node_count": 0,
            "edge_count": 0,
            "stale": True,
            "graph_mtime": None,
            "newest_src_file": None,
            "newest_src_mtime": None,
            "graphify_cli": cli,
            "error": f"stat failed: {exc}",
        }

    data = _safe_read_json(graph_path, None)
    if not isinstance(data, dict):
        return {
            "status": "DEGRADED",
            "graph_path": str(graph_path),
            "has_graph": True,
            "node_count": 0,
            "edge_count": 0,
            "stale": True,
            "graph_mtime": graph_mtime,
            "newest_src_file": None,
            "newest_src_mtime": None,
            "graphify_cli": cli,
            "error": "unreadable graph.json",
        }

    node_count = len(data.get("nodes") or [])
    edge_count = len(data.get("links") or data.get("edges") or [])

    candidate_source_dirs = ("src", "Assets", "app", "lib", "packages", "Scripts", "Source")
    source_extensions = frozenset(
        {
            ".py",
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
            ".mjs",
            ".cjs",
            ".cs",
            ".cpp",
            ".c",
            ".h",
            ".hpp",
            ".go",
            ".rs",
            ".java",
            ".kt",
            ".gd",
            ".shader",
            ".hlsl",
        }
    )
    skip_dirs = set(IGNORED_DIRS) | {"graphify-out", ".agent-hub", ".git", ".venv"}

    def _scan_dir(target_dir: Path, *, filter_ext: bool) -> None:
        nonlocal newest_src_file, newest_src_mtime
        for dirpath, dirnames, filenames in os.walk(target_dir):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for fname in filenames:
                fpath = Path(dirpath) / fname
                if filter_ext and fpath.suffix.lower() not in source_extensions:
                    continue
                try:
                    mtime = fpath.stat().st_mtime
                except OSError:
                    continue
                if newest_src_mtime is None or mtime > newest_src_mtime:
                    newest_src_mtime = mtime
                    newest_src_file = str(fpath.relative_to(root_path))

    newest_src_file: str | None = None
    newest_src_mtime: float | None = None
    existing_candidates = [root_path / name for name in candidate_source_dirs if (root_path / name).is_dir()]
    if existing_candidates:
        for cand_dir in existing_candidates:
            _scan_dir(cand_dir, filter_ext=cand_dir.name != "src")
    else:
        _scan_dir(root_path, filter_ext=True)

    stale = bool(newest_src_mtime is not None and newest_src_mtime > graph_mtime)
    return {
        "status": "DEGRADED" if stale else "AVAILABLE",
        "graph_path": str(graph_path),
        "has_graph": True,
        "node_count": node_count,
        "edge_count": edge_count,
        "stale": stale,
        "graph_mtime": graph_mtime,
        "newest_src_file": newest_src_file,
        "newest_src_mtime": newest_src_mtime,
        "graphify_cli": cli,
        "error": None,
    }


def refresh_graphify(root: str | Path = ".") -> dict[str, Any]:
    """Run installed `graphify update` safely (if available) and sync `.agent-hub/arch.md`."""
    root_path = Path(root).expanduser().resolve()
    out_dir = _graphify_out_dir(root_path)
    graph_path = out_dir / "graph.json"
    report_path = out_dir / "GRAPH_REPORT.md"
    arch_path = root_path / PROJECT_HUB_DIR / "arch.md"

    cli = shutil.which("graphify")
    cli_ran = False
    cli_returncode: int | None = None
    error: str | None = None

    if cli:
        try:
            proc = subprocess.run(
                [cli, "update", str(root_path)],
                cwd=str(root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=GRAPHIFY_UPDATE_TIMEOUT_SECONDS,
                check=False,
            )
            cli_ran = True
            cli_returncode = proc.returncode
            if proc.returncode != 0:
                filtered_stderr = _filter_graphify_stderr(proc.stderr or "")
                stderr = (filtered_stderr or (proc.stdout or "")).strip()
                error = stderr[:300] if stderr else f"graphify exited with code {proc.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            error = f"graphify invocation failed: {exc}"

    has_graph = graph_path.is_file()
    has_report = report_path.is_file()
    node_count = 0
    edge_count = 0
    report_text = ""

    if has_graph:
        data = _safe_read_json(graph_path, None)
        if isinstance(data, dict):
            node_count = len(data.get("nodes") or [])
            edge_count = len(data.get("links") or data.get("edges") or [])
        else:
            error = error or "unreadable graph.json"

    if has_report:
        try:
            report_text = report_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            report_text = ""

    arch_updated = False
    if has_graph or has_report:
        block = _build_graphify_summary_block(
            out_dir=out_dir,
            node_count=node_count,
            edge_count=edge_count,
            report_text=report_text,
        )
        _sync_arch_md_with_block(arch_path, root_path, block)
        arch_updated = True
        touch_activity(root_path)

    return {
        "root": str(root_path),
        "graphify_cli": cli,
        "cli_ran": cli_ran,
        "cli_returncode": cli_returncode,
        "has_graph": has_graph,
        "has_report": has_report,
        "node_count": node_count,
        "edge_count": edge_count,
        "arch_updated": arch_updated,
        "arch_path": str(arch_path),
        "error": error,
    }


def touch_activity(root: str | Path = ".") -> None:
    """Record current timestamp as last_activity_ts in `.agent-hub/manifest.json`."""
    root_path = Path(root).expanduser().resolve()
    manifest_file = _manifest_path(root_path)
    if not manifest_file.is_file():
        return
    data = _safe_read_json(manifest_file, None)
    if not isinstance(data, dict):
        return
    data["last_activity_ts"] = time.time()
    try:
        _atomic_write_text(
            manifest_file,
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        )
    except OSError:
        return


def check_cache_ttl(root: str | Path = ".") -> tuple[bool, float | None]:
    """Check whether project inactivity exceeds CACHE_TTL_SECONDS (45 min).

    Returns `(is_expired, elapsed_seconds)`.
    """
    cfg = load_project_config(root)
    if cfg.last_activity_ts is None:
        return (False, None)
    try:
        elapsed = max(0.0, time.time() - float(cfg.last_activity_ts))
    except (TypeError, ValueError):
        return (False, None)
    return (elapsed > CACHE_TTL_SECONDS, elapsed)


def _cap_text(text: str, max_chars: int) -> tuple[str, int, int]:
    raw_chars = len(text)
    if raw_chars <= max_chars:
        return text, raw_chars, raw_chars
    clipped = text[:max_chars].rstrip()
    notice = f"\n...[truncated {raw_chars - len(clipped)} chars]"
    out = clipped + notice
    return out, raw_chars, len(out)


def _active_tasks_preview(tasks_path: Path, limit: int = 3) -> list[str]:
    if not tasks_path.is_file():
        return []
    items: list[str] = []
    for line in tasks_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("- [ ]"):
            items.append(stripped)
            if len(items) >= limit:
                break
    return items


def _graph_stats_line(out_dir: Path) -> str:
    graph_path = out_dir / "graph.json"
    if not graph_path.is_file():
        return "Graph: not built (`graphify-out/graph.json` missing)"
    data = _safe_read_json(graph_path, None)
    if not isinstance(data, dict):
        return "Graph: unreadable `graphify-out/graph.json`"
    nodes = data.get("nodes") or []
    edges = data.get("links") or data.get("edges") or []
    report_flag = "yes" if (out_dir / "GRAPH_REPORT.md").is_file() else "no"
    return f"Graph: {len(nodes)} nodes, {len(edges)} edges (report: {report_flag})"


def _run_graphify_cli_query(graph_path: Path, query: str) -> str | None:
    """Delegate query to the installed `graphify` CLI when available."""
    cli = shutil.which("graphify")
    if not cli:
        return None
    try:
        proc = subprocess.run(
            [cli, "query", query, "--graph", str(graph_path), "--budget", "400"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    output = (proc.stdout or "").strip()
    return output or None


def _query_graph_json_fallback(graph_path: Path, query: str, max_matches: int = 15) -> str:
    """Lightweight label/source/relation scan over graphify's `graph.json`."""
    try:
        data = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"Failed to read `{graph_path}`: {exc}"

    nodes = data.get("nodes") or []
    edges = data.get("links") or data.get("edges") or []

    terms = [t for t in re.split(r"\W+", query.lower()) if len(t) >= 2]
    if not terms:
        terms = [query.lower().strip()]

    node_by_id: dict[str, dict[str, Any]] = {}
    scored: list[tuple[int, dict[str, Any]]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id", ""))
        if nid:
            node_by_id[nid] = node
        label = str(node.get("label", "")).lower()
        src = str(node.get("source_file", "")).lower()
        hay = f"{label} {src} {nid.lower()}"
        score = sum(3 if t in label else (1 if t in hay else 0) for t in terms if t)
        if score > 0:
            scored.append((score, node))

    if not scored:
        return f"No graph matches for: {query}"

    scored.sort(key=lambda item: (-item[0], str(item[1].get("label", ""))))
    top_nodes = [n for _, n in scored[:max_matches]]
    top_ids = {str(n.get("id", "")) for n in top_nodes}

    lines = [f"Graph matches for `{query}` ({len(scored)} total, showing {len(top_nodes)}):"]
    for node in top_nodes:
        label = node.get("label") or node.get("id") or "unknown"
        src = node.get("source_file") or ""
        loc = node.get("source_location") or ""
        where = f"{src}:{loc}" if (src and loc) else src
        suffix = f" ({where})" if where else ""
        lines.append(f"- `{label}`{suffix}")

    rel_lines: list[str] = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        s_id = str(edge.get("source", ""))
        t_id = str(edge.get("target", ""))
        if s_id in top_ids or t_id in top_ids:
            s_lbl = node_by_id.get(s_id, {}).get("label", s_id)
            t_lbl = node_by_id.get(t_id, {}).get("label", t_id)
            rel = edge.get("relation", "related")
            rel_lines.append(f"- `{s_lbl}` --{rel}--> `{t_lbl}`")
            if len(rel_lines) >= 12:
                break

    if rel_lines:
        lines.append("")
        lines.append("Relations:")
        lines.extend(rel_lines)

    return "\n".join(lines)


def _handle_status(root: Path, tier: str, source_count: int, limits: Any) -> dict[str, Any]:
    expired, elapsed = check_cache_ttl(root)
    hub_dir = root / PROJECT_HUB_DIR
    out_dir = _graphify_out_dir(root)
    tasks_preview = _active_tasks_preview(hub_dir / "tasks.md")

    lines = [
        f"Project: {root.name} | tier={tier} | files={source_count}",
        f"Limits: read={limits.read_max_lines}L, exec={limits.exec_max_chars}c, search={limits.search_max_chars}c",
        _graph_stats_line(out_dir),
    ]
    if elapsed is not None:
        lines.append(f"Idle: {int(elapsed // 60)}m (TTL={CACHE_TTL_SECONDS // 60}m)")
    if tasks_preview:
        lines.append("Active tasks:")
        lines.extend(f"  {t}" for t in tasks_preview)
    if expired:
        lines.append(CACHE_TTL_EXPIRED_MESSAGE)

    text = "\n".join(lines)
    return {
        "text": text,
        "raw_chars": len(text),
        "returned_chars": len(text),
        "tier": tier,
    }


def _handle_arch(root: Path, tier: str) -> dict[str, Any]:
    arch_path = root / PROJECT_HUB_DIR / "arch.md"
    report_path = _graphify_out_dir(root) / "GRAPH_REPORT.md"

    parts: list[str] = []
    if arch_path.is_file():
        parts.append(arch_path.read_text(encoding="utf-8", errors="replace").strip())
    if report_path.is_file():
        parts.append(report_path.read_text(encoding="utf-8", errors="replace").strip())

    if not parts:
        msg = "No `.agent-hub/arch.md` or `graphify-out/GRAPH_REPORT.md` found."
        return {
            "text": msg,
            "raw_chars": len(msg),
            "returned_chars": len(msg),
            "tier": tier,
        }

    combined = "\n\n---\n\n".join(parts)
    text, raw_chars, returned_chars = _cap_text(combined, DEFAULT_ARCH_MAX_CHARS)
    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": returned_chars,
        "tier": tier,
    }


def _handle_query(root: Path, tier: str, query: str | None) -> dict[str, Any]:
    if not query or not query.strip():
        msg = "Missing `query` parameter for action='query'."
        return {
            "text": msg,
            "raw_chars": len(msg),
            "returned_chars": len(msg),
            "tier": tier,
        }

    graph_path = _graphify_out_dir(root) / "graph.json"
    if not graph_path.is_file():
        msg = (
            f"No `graphify-out/graph.json` found under `{root}`. "
            "Run `graphify` to build the project knowledge graph first."
        )
        return {
            "text": msg,
            "raw_chars": len(msg),
            "returned_chars": len(msg),
            "tier": tier,
        }

    cli_result = _run_graphify_cli_query(graph_path, query.strip())
    raw_text = (
        cli_result
        if cli_result is not None
        else _query_graph_json_fallback(graph_path, query.strip())
    )
    text, raw_chars, returned_chars = _cap_text(raw_text, DEFAULT_QUERY_MAX_CHARS)
    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": returned_chars,
        "tier": tier,
    }


def _handle_tasks(root: Path, tier: str, task_update: str | None) -> dict[str, Any]:
    hub_dir = root / PROJECT_HUB_DIR
    tasks_path = hub_dir / "tasks.md"

    if task_update is not None and task_update.strip():
        hub_dir.mkdir(parents=True, exist_ok=True)
        update = task_update.strip()
        if not tasks_path.is_file():
            _atomic_write_text(tasks_path, _default_tasks_md() + f"\n- {update}\n")
        else:
            existing = tasks_path.read_text(encoding="utf-8", errors="replace").rstrip()
            _atomic_write_text(tasks_path, f"{existing}\n{update}\n")
        touch_activity(root)

    if not tasks_path.is_file():
        msg = "No `.agent-hub/tasks.md` found. Run `hub init` to initialize."
        return {
            "text": msg,
            "raw_chars": len(msg),
            "returned_chars": len(msg),
            "tier": tier,
        }

    raw_text = tasks_path.read_text(encoding="utf-8", errors="replace")
    text, raw_chars, returned_chars = _cap_text(raw_text, DEFAULT_TASKS_MAX_CHARS)
    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": returned_chars,
        "tier": tier,
    }


def _parse_skill_load_request(raw_query: str) -> tuple[str, int] | None:
    """Parse `load:<skill_name>` or `load:<skill_name>:<max_lines>` directives."""
    stripped = raw_query.strip()
    if not stripped.lower().startswith("load:"):
        return None
    rest = stripped[5:].strip()
    if not rest:
        return ("", 120)
    if ":" in rest:
        name_part, maybe_lines = rest.rsplit(":", 1)
        if maybe_lines.strip().isdigit():
            return (name_part.strip(), max(1, min(400, int(maybe_lines.strip()))))
    return (rest, 120)


def _handle_skills(tier: str, query: str | None) -> dict[str, Any]:
    cleaned_query = (query or "").strip()
    if cleaned_query:
        load_req = _parse_skill_load_request(cleaned_query)
        if load_req is not None:
            skill_name, max_lines = load_req
            loaded = load_skill_body(skill_name, max_lines=max_lines)
            if not loaded.get("found"):
                msg = str(loaded.get("error") or f"Skill not found: {skill_name}")
                return {
                    "text": f"{msg}\nTip: run `hub_project(action='skills')` to list available skills.",
                    "raw_chars": len(msg),
                    "returned_chars": len(msg),
                    "tier": tier,
                }
            header = (
                f"Skill `{loaded['name']}` "
                f"({loaded['returned_lines']}/{loaded['total_lines']} lines) | "
                f"path: {loaded['path']}"
            )
            raw_text = f"{header}\n\n{loaded['body']}"
            text, raw_chars, returned_chars = _cap_text(raw_text, DEFAULT_SKILL_BODY_MAX_CHARS)
            return {
                "text": text,
                "raw_chars": raw_chars,
                "returned_chars": returned_chars,
                "tier": tier,
            }

        matches = match_skills(cleaned_query, limit=5)
        if not matches:
            msg = f"No skills matched query: {cleaned_query}"
            return {
                "text": msg,
                "raw_chars": len(msg),
                "returned_chars": len(msg),
                "tier": tier,
            }
        lines = [f"Matched skills for `{cleaned_query}` ({len(matches)}):"]
        for item in matches:
            desc = (item.get("description") or "").strip()
            short_desc = desc[:140] + ("..." if len(desc) > 140 else "")
            lines.append(
                f"- `{item['name']}` (score={item['score']}): {short_desc} [{item['path']}]"
            )
        lines.append('Tip: load full skill instructions via `hub_project(action="skills", query="load:<name>")`.')
        raw_text = "\n".join(lines)
    else:
        skills = list_skills_index()
        if not skills:
            msg = "No skills found in configured skill directories."
            return {
                "text": msg,
                "raw_chars": len(msg),
                "returned_chars": len(msg),
                "tier": tier,
            }
        lines = [
            f"Available skills ({len(skills)}):",
            'Tip: load a skill on demand via `hub_project(action="skills", query="load:<name>")`.',
        ]
        for item in skills:
            desc = (item.get("description") or "").strip()
            short_desc = desc[:72] + ("..." if len(desc) > 72 else "")
            lines.append(f"- `{item['name']}`: {short_desc}")
        raw_text = "\n".join(lines)

    text, raw_chars, returned_chars = _cap_text(raw_text, DEFAULT_SKILLS_MAX_CHARS)
    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": returned_chars,
        "tier": tier,
    }


def _handle_state(
    root: Path,
    tier: str,
    query: str | None,
    task_update: str | None,
) -> dict[str, Any]:
    state = load_state(root)
    if task_update and task_update.strip():
        raw_update = task_update.strip()
        parsed: dict[str, Any] | None = None
        if raw_update.startswith("{"):
            try:
                candidate = json.loads(raw_update)
                if isinstance(candidate, dict):
                    parsed = candidate
            except ValueError:
                parsed = None
        if parsed is not None:
            state = update_state_fields(
                root,
                locked_decisions=parsed.get("locked_decisions"),
                active_task=parsed.get("active_task"),
                next_queue=parsed.get("next_queue"),
                increment_retry=bool(parsed.get("increment_retry", False)),
                reset_retry=bool(parsed.get("reset_retry", False)),
            )
            if parsed.get("seal"):
                state = seal_checkpoint(root)
        else:
            queue = list(state.get("next_queue") or [])
            queue.append(raw_update)
            state = update_state_fields(root, next_queue=queue)
        touch_activity(root)

    if query and query.strip().lower() == "seal":
        state = seal_checkpoint(root)
        touch_activity(root)

    rendered = render_state_md(state)
    text, raw_chars, returned_chars = _cap_text(rendered, DEFAULT_TASKS_MAX_CHARS)
    return {
        "text": text,
        "raw_chars": raw_chars,
        "returned_chars": returned_chars,
        "tier": tier,
    }


def _handle_lessons(
    root: Path,
    tier: str,
    query: str | None,
    task_update: str | None,
) -> dict[str, Any]:
    from agent_hub.lessons import (
        CORE_INJECT_MAX_CHARS,
        add_lesson_candidate,
        get_lessons_context,
    )

    if task_update and task_update.strip():
        raw_update = task_update.strip()
        if raw_update.startswith("{"):
            try:
                parsed = json.loads(raw_update)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("lesson"):
                add_lesson_candidate(
                    root,
                    lesson=str(parsed["lesson"]),
                    action=str(parsed.get("action") or ""),
                    outcome=str(parsed.get("outcome") or "worked"),
                    agent=str(parsed.get("agent") or "worker"),
                    model=str(parsed.get("model") or ""),
                    scope=str(parsed.get("scope") or "project"),
                    paths=parsed.get("paths"),
                    tags=parsed.get("tags"),
                    evidence=str(parsed.get("evidence") or ""),
                    priority=int(parsed.get("priority") or 1),
                )
        else:
            add_lesson_candidate(root, lesson=raw_update)
        touch_activity(root)

    ctx = get_lessons_context(root, query=query, max_chars=CORE_INJECT_MAX_CHARS)
    text = ctx["text"] or "No lessons recorded yet. Add one via `hub lessons add`."
    return {
        "text": text,
        "raw_chars": int(ctx["raw_chars"]),
        "returned_chars": len(text),
        "tier": tier,
    }


def hub_project_action(
    action: str,
    query: str | None = None,
    task_update: str | None = None,
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Dispatch `hub_project` actions: status, arch, query, tasks, skills, state, lessons."""
    root = Path(project_root).expanduser().resolve() if project_root else Path.cwd().resolve()
    cfg = load_project_config(root)

    normalized = (action or "").strip().lower()
    if normalized == "status":
        return _handle_status(root, cfg.tier, cfg.source_file_count, cfg.limits)
    if normalized == "arch":
        return _handle_arch(root, cfg.tier)
    if normalized == "query":
        return _handle_query(root, cfg.tier, query)
    if normalized == "tasks":
        return _handle_tasks(root, cfg.tier, task_update)
    if normalized == "skills":
        return _handle_skills(cfg.tier, query)
    if normalized == "state":
        return _handle_state(root, cfg.tier, query, task_update)
    if normalized == "lessons":
        return _handle_lessons(root, cfg.tier, query, task_update)

    msg = f"Unknown action '{action}'. Expected one of: status, arch, query, tasks, skills, state, lessons."
    return {
        "text": msg,
        "raw_chars": len(msg),
        "returned_chars": len(msg),
        "tier": cfg.tier,
    }
