"""Safe live config sync, unified diff preview, timestamped backups, and rollback (`hub sync`).

Design guarantees:
- All target paths are injectable via `SyncTargets` (or dict) so tests/E2E runs
  never touch the user's real `~/.codex`, `~/.gemini`, or `~/.config/opencode`.
- `preview_sync` and `preview_agents_md_diff` are strictly read-only (zero disk writes).
- `apply_sync` writes `.bak` copies + `manifest.json` under `get_backups_dir() / <sync_id>/`
  BEFORE modifying any target file.
- `rollback_sync` restores backed-up files byte-for-byte and removes files that did
  not exist prior to the sync.
- Antigravity's `token_guard.py` is system-protected and is NEVER overwritten; a manual
  snippet with the bundled template path and `hooks.json` fragment is returned instead.
- `AGENTS.md` is NEVER modified; only read-only unified diff preview is provided.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import sys
import tomllib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from agent_hub.config import get_backups_dir, get_hub_home
from agent_hub.presets import CONTEXT_PROFILES, resolve_context_profile
from agent_hub.state_manager import _atomic_write_text, _safe_read_json

SUPPORTED_AGENTS: tuple[str, ...] = ("codex", "antigravity", "opencode", "claude")
CLAUDE_HOOK_EVENTS: tuple[str, ...] = ("SessionStart", "PreToolUse", "PostToolUse", "Stop", "PreCompact")
_CLAUDE_PRE_TOOL_MATCHER = "Read|Bash|Grep|Write|Edit"
_CLAUDE_POST_TOOL_MATCHER = "Bash|WebFetch"
SUPPORTED_PROFILES: tuple[str, ...] = ("safe", "standard", "optimized")
DEFAULT_PROFILE: str = "safe"
OPTIMIZED_DISABLED_PLUGINS: tuple[str, ...] = (
    "pdf",
    "spreadsheets",
    "presentations",
    "documents",
    "template-creator",
)
_CODEX_HEAVY_MODEL_RE = re.compile(
    r'(?m)^(model\s*=\s*")([^"]*(?:terra|sol|astra|opus)[^"]*)(")'
)
_CODEX_HOOK_MATCHER = (
    "Bash|shell|exec|exec_command|powershell|shell_command|write_stdin"
    "|js|js_repl|node_repl|mcp__node_repl|spawn_agent|send_message|wait|wait_agent"
    "|apply_patch|write_file|edit_file"
)
CODEX_HOOK_FILES: tuple[str, ...] = (
    "codex-pre-cmd.mjs",
    "guard-rules.mjs",
    "codex-session-start.mjs",
    "codex-stop.mjs",
)
_CODEX_PROFILE_MARKER_FILES: tuple[str, ...] = ("config.toml", "auth.json", "hooks.json")

_CODEX_OPT_BEGIN = "# >>> agent-hub optimized plugins >>>"
_CODEX_OPT_END = "# <<< agent-hub optimized plugins <<<"
_CODEX_MCP_HEADER_RE = re.compile(r"(?m)^\[mcp_servers\.agent_hub\]\s*$")
_TOML_SECTION_HEADER_RE = re.compile(r"(?m)^\[[^\r\n]+\]\s*$")
_CODEX_OPT_BLOCK_RE = re.compile(
    rf"(?ms)\n?{re.escape(_CODEX_OPT_BEGIN)}.*?{re.escape(_CODEX_OPT_END)}\n?"
)

_DEFAULT_AGENTS_MD_SNIPPET = """## Partispanya (agent-hub) Kuralları
- Büyük dosya okumalarında (`>=300` satır) tam okuma yerine `hub_read` veya satır aralıklı okuma kullan.
- Uzun derleme/test çıktılarında `hub_exec` / `hub_search` kullan; eksik satır gerekirse `hub_raw` ile al.
- Global `AGENTS.md` değişikliklerini kullanıcı onayı olmadan uygulama.
"""


def discover_codex_profiles(
    home: Path | str | None = None,
    codex_home: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
) -> list[Path]:
    """Discover Codex profile dirs across extra_dirs, env vars, home/.codex, and home/.codex-*."""
    resolved_home = Path(home).expanduser() if home is not None else Path.home()
    seen: set[str] = set()
    profiles: list[Path] = []

    def _add(raw_dir: Path | str | None) -> None:
        if raw_dir is None:
            return
        raw_str = str(raw_dir).strip()
        if not raw_str:
            return
        p = Path(raw_str).expanduser()
        try:
            norm = os.path.normcase(str(p.resolve()))
        except OSError:
            norm = os.path.normcase(os.path.abspath(str(p)))
        if norm in seen:
            return
        seen.add(norm)
        profiles.append(p)

    if extra_dirs:
        for entry in extra_dirs:
            _add(entry)

    env_homes = os.environ.get("PARTISPANYA_CODEX_HOMES", "").strip()
    if env_homes:
        for part in env_homes.split(os.pathsep):
            _add(part)

    effective_codex_home = (
        str(codex_home).strip()
        if codex_home is not None
        else os.environ.get("CODEX_HOME", "").strip()
    )
    if effective_codex_home:
        _add(effective_codex_home)

    default_codex = resolved_home / ".codex"
    if default_codex.is_dir():
        _add(default_codex)

    try:
        siblings = sorted(resolved_home.glob(".codex-*"), key=lambda p: p.name.lower())
    except OSError:
        siblings = []
    for candidate in siblings:
        if not candidate.is_dir():
            continue
        has_marker = any((candidate / fname).is_file() for fname in _CODEX_PROFILE_MARKER_FILES) or (
            (candidate / "sessions").is_dir()
        )
        if has_marker:
            _add(candidate)

    return profiles


@dataclass(frozen=True)
class SyncTargets:
    """Injectable target directories for sync operations."""

    codex_dir: Path
    antigravity_dir: Path
    opencode_dir: Path
    adapters_dir: Path | None = None
    python_executable: str | None = None
    claude_dir: Path | None = None
    codex_dirs: tuple[Path, ...] = ()

    @classmethod
    def default(cls) -> "SyncTargets":
        home = Path.home()
        codex_env = os.environ.get("CODEX_HOME", "").strip()
        codex_dir = Path(codex_env).expanduser() if codex_env else (home / ".codex")
        discovered_codex = tuple(discover_codex_profiles(home=home, codex_home=codex_env or None))
        claude_env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        claude_dir = Path(claude_env).expanduser() if claude_env else (home / ".claude")
        ag_config_dir = home / ".gemini" / "config"
        ag_dir = ag_config_dir if ag_config_dir.is_dir() else (home / ".gemini")
        return cls(
            codex_dir=codex_dir,
            antigravity_dir=ag_dir,
            opencode_dir=home / ".config" / "opencode",
            adapters_dir=_default_adapters_dir(),
            python_executable=sys.executable,
            claude_dir=claude_dir,
            codex_dirs=discovered_codex,
        )

    @property
    def all_codex_dirs(self) -> tuple[Path, ...]:
        return self.codex_dirs if self.codex_dirs else (self.codex_dir,)

    @property
    def resolved_adapters_dir(self) -> Path:
        return self.adapters_dir if self.adapters_dir is not None else _default_adapters_dir()

    @property
    def resolved_python(self) -> str:
        return self.python_executable or sys.executable

    @property
    def codex_config_path(self) -> Path:
        return self.codex_dir / "config.toml"

    @property
    def codex_hooks_dir(self) -> Path:
        return self.codex_dir / "hooks"

    @property
    def codex_hooks_json_path(self) -> Path:
        return self.codex_dir / "hooks.json"

    @property
    def antigravity_mcp_config_path(self) -> Path:
        return self.antigravity_dir / "mcp_config.json"

    @property
    def antigravity_hooks_dir(self) -> Path:
        return self.antigravity_dir / "hooks"

    @property
    def antigravity_hooks_json_path(self) -> Path:
        return self.antigravity_dir / "hooks.json"

    @property
    def antigravity_installed_guard_path(self) -> Path:
        return self.antigravity_hooks_dir / "token_guard.py"

    @property
    def antigravity_template_path(self) -> Path:
        return self.resolved_adapters_dir / "antigravity" / "token_guard.py"

    @property
    def opencode_config_path(self) -> Path:
        return self.opencode_dir / "opencode.json"

    @property
    def claude_settings_path(self) -> Path:
        if self.claude_dir is None:
            raise ValueError("claude_dir is not configured on SyncTargets")
        return self.claude_dir / "settings.json"


@dataclass(frozen=True)
class _PlannedWrite:
    agent: str
    target_path: Path
    new_bytes: bytes
    is_binary: bool = False
    managed_keys: tuple[tuple[str, ...], ...] = ()
    profile_name: str | None = None


def _default_adapters_dir() -> Path:
    """Locate bundled adapters in an installed package or source checkout."""
    package_dir = Path(__file__).resolve().parent
    installed_candidate = package_dir / "adapters"
    if installed_candidate.is_dir():
        return installed_candidate
    source_candidate = package_dir.parents[1] / "adapters"
    if source_candidate.is_dir():
        return source_candidate
    return Path.cwd() / "adapters"


def _coerce_targets(targets: SyncTargets | Mapping[str, Any] | None) -> SyncTargets:
    if targets is None:
        return SyncTargets.default()
    if isinstance(targets, SyncTargets):
        return targets
    defaults = SyncTargets.default()
    if "codex_dirs" in targets and targets["codex_dirs"] is not None:
        codex_dirs = tuple(Path(p) for p in targets["codex_dirs"])
    elif "codex_dir" in targets:
        codex_dirs = ()
    else:
        codex_dirs = defaults.codex_dirs
    return SyncTargets(
        codex_dir=Path(targets["codex_dir"]) if "codex_dir" in targets else defaults.codex_dir,
        antigravity_dir=(
            Path(targets["antigravity_dir"])
            if "antigravity_dir" in targets
            else defaults.antigravity_dir
        ),
        opencode_dir=(
            Path(targets["opencode_dir"]) if "opencode_dir" in targets else defaults.opencode_dir
        ),
        adapters_dir=(
            Path(targets["adapters_dir"])
            if targets.get("adapters_dir") is not None
            else defaults.adapters_dir
        ),
        python_executable=targets.get("python_executable") or defaults.python_executable,
        claude_dir=(
            Path(targets["claude_dir"])
            if targets.get("claude_dir") is not None
            else defaults.claude_dir
        ),
        codex_dirs=codex_dirs,
    )


def _normalize_agents(include_agents: Sequence[str] | None) -> list[str]:
    if include_agents is None:
        return list(SUPPORTED_AGENTS)
    selected: list[str] = []
    for raw in include_agents:
        name = raw.strip().lower()
        if name not in SUPPORTED_AGENTS:
            raise ValueError(
                f"Unsupported agent: {raw!r}. Expected one of {list(SUPPORTED_AGENTS)}."
            )
        if name not in selected:
            selected.append(name)
    return selected


def _normalize_profile(profile: str) -> str:
    norm = profile.strip().lower()
    if norm not in SUPPORTED_PROFILES:
        raise ValueError(
            f"Unsupported profile: {profile!r}. Expected one of {list(SUPPORTED_PROFILES)}."
        )
    return norm


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _format_antigravity_guard_command(guard_path: Path, flag: str) -> str:
    path_str = guard_path.as_posix()
    if " " in path_str:
        path_str = f'"{path_str}"'
    return f"python {path_str} {flag}"


def _build_antigravity_token_guard_block(guard_path: Path) -> dict[str, Any]:
    return {
        "enabled": True,
        "PreToolUse": [
            {
                "matcher": "read_file",
                "hooks": [
                    {
                        "type": "command",
                        "command": _format_antigravity_guard_command(guard_path, "--pre-read"),
                        "timeout": 5,
                    }
                ],
            },
            {
                "matcher": "run_command",
                "hooks": [
                    {
                        "type": "command",
                        "command": _format_antigravity_guard_command(guard_path, "--pre-cmd"),
                        "timeout": 5,
                    }
                ],
            },
            {
                "matcher": "send_message",
                "hooks": [
                    {
                        "type": "command",
                        "command": _format_antigravity_guard_command(guard_path, "--pre-cmd"),
                        "timeout": 5,
                    }
                ],
            },
        ],
        "SessionStart": [
            {
                "type": "command",
                "command": _format_antigravity_guard_command(guard_path, "--session-start"),
                "timeout": 5,
            }
        ],
        "Stop": [
            {
                "type": "command",
                "command": _format_antigravity_guard_command(guard_path, "--stop"),
                "timeout": 5,
            }
        ],
    }


def _build_antigravity_manual_snippet(targets: SyncTargets) -> dict[str, Any]:
    template_path = targets.antigravity_template_path
    installed_path = targets.antigravity_installed_guard_path
    hooks_fragment = {
        "token-guard": _build_antigravity_token_guard_block(installed_path),
    }
    return {
        "protected": True,
        "reason": (
            "Antigravity token_guard.py is system-protected and will not be overwritten "
            "automatically. Copy the template manually and merge the hooks.json fragment."
        ),
        "template_path": str(template_path),
        "copy_command": f'Copy-Item "{template_path}" "{installed_path}" -Force',
        "hooks_json": hooks_fragment,
    }


def _render_codex_mcp_section(python_executable: str) -> str:
    return (
        "[mcp_servers.agent_hub]\n"
        f"command = {_toml_str(python_executable)}\n"
        'args = ["-m", "agent_hub.server"]\n'
    )


def _disable_existing_codex_plugins(text: str) -> tuple[str, list[str]]:
    """Flip enabled = true -> false in-place for existing bloat plugin sections; return remaining missing names."""
    handled: set[str] = set()
    for plugin in OPTIMIZED_DISABLED_PLUGINS:
        # Match [plugins."pdf"] or [plugins."pdf@openai-primary-runtime"]
        pattern = re.compile(
            rf'(?m)^(\[plugins\."{re.escape(plugin)}(?:@[^"]+)?"\]\s*\n(?:[^\[]*?))enabled\s*=\s*true\b'
        )
        new_text, count = pattern.subn(r"\1enabled = false", text)
        if count > 0:
            text = new_text
            handled.add(plugin)
        else:
            # Already disabled in-place?
            existing_re = re.compile(rf'(?m)^\[plugins\."{re.escape(plugin)}(?:@[^"]+)?"\]\s*$')
            if existing_re.search(text):
                handled.add(plugin)
    remaining = [p for p in OPTIMIZED_DISABLED_PLUGINS if p not in handled]
    return text, remaining


def _render_codex_optimized_block(plugins: Sequence[str] = OPTIMIZED_DISABLED_PLUGINS) -> str:
    if not plugins:
        return ""
    lines = [_CODEX_OPT_BEGIN]
    for plugin in plugins:
        lines.append(f'[plugins.{_toml_str(plugin)}]')
        lines.append("enabled = false")
        lines.append("")
    lines.append(_CODEX_OPT_END)
    return "\n".join(lines) + "\n"


def _upsert_codex_top_level_int(text: str, key: str, value: int) -> str:
    """Insert or update a top-level integer key in Codex config.toml (before any [section])."""
    section_match = _TOML_SECTION_HEADER_RE.search(text)
    head = text[: section_match.start()] if section_match else text
    tail = text[section_match.start() :] if section_match else ""

    key_re = re.compile(rf"(?m)^(\s*{re.escape(key)}\s*=\s*)([^\r\n#]+)(.*)$")
    if key_re.search(head):
        head = key_re.sub(rf"\g<1>{int(value)}\g<3>", head, count=1)
    else:
        head_stripped = head.rstrip("\n")
        if head_stripped:
            head = f"{head_stripped}\n{key} = {int(value)}\n\n"
        else:
            head = f"{key} = {int(value)}\n\n"
    return head + tail


def _build_context_compaction_plan(
    context_profile: str | None,
    auto_compact_token_limit: int | None,
    agents: Sequence[str],
) -> dict[str, Any] | None:
    if not context_profile and not auto_compact_token_limit:
        return None
    per_agent = {
        agent: resolve_context_profile(
            context_profile or "custom",
            custom_tokens=auto_compact_token_limit,
            agent=agent,
        )
        for agent in agents
    }
    return {
        "profile": context_profile or "custom",
        "custom_tokens": auto_compact_token_limit,
        "agents": per_agent,
    }


def _update_codex_toml(
    existing: str,
    profile: str,
    python_executable: str,
    allow_model_downgrade: bool = False,
    allow_plugin_disable: bool | None = None,
    auto_compact_token_limit: int | None = None,
) -> str:
    mcp_section = _render_codex_mcp_section(python_executable)
    text = existing.replace("\r\n", "\n")

    if auto_compact_token_limit is not None and int(auto_compact_token_limit) > 0:
        text = _upsert_codex_top_level_int(
            text, "model_auto_compact_token_limit", int(auto_compact_token_limit)
        )

    # Strip any existing managed optimized-plugins block first so section slicing
    # for [mcp_servers.agent_hub] never splits its begin/end markers.
    text = _CODEX_OPT_BLOCK_RE.sub("\n", text)

    match = _CODEX_MCP_HEADER_RE.search(text)
    if match:
        start = match.start()
        next_header = _TOML_SECTION_HEADER_RE.search(text, pos=match.end())
        end = next_header.start() if next_header else len(text)
        prefix = text[:start]
        suffix = text[end:]
        sep = "\n" if suffix and not suffix.startswith("\n") else ""
        text = f"{prefix}{mcp_section}{sep}{suffix}"
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        if text and not text.endswith("\n\n"):
            text += "\n"
        text += mcp_section

    if profile == "optimized":
        if allow_model_downgrade:
            # Downgrade heavy default model (e.g. gpt-6.1-terra) to gpt-6-luna
            text = _CODEX_HEAVY_MODEL_RE.sub(r'\1gpt-6-luna\3', text, count=1)
        disable_plugins = True if allow_plugin_disable is None else bool(allow_plugin_disable)
        if disable_plugins:
            text, remaining = _disable_existing_codex_plugins(text)
            opt_block = _render_codex_optimized_block(remaining)
            if opt_block:
                text = text.rstrip("\n") + "\n\n" + opt_block

    text = text.rstrip("\n") + "\n"
    # Validate TOML syntax before ever returning/writing.
    tomllib.loads(text)
    return text


_CODEX_AGENTS_HEADER_RE = re.compile(r"(?m)^\[agents\]\s*(?:#.*)?$")
_CODEX_MAX_THREADS_RE = re.compile(
    r"(?m)^(\s*max_concurrent_threads_per_session\s*=\s*)([^\r\n#]+)(.*)$"
)


def _ensure_codex_config_git_exclude(project_root: Path) -> bool:
    """Add `.codex/config.toml` to `.git/info/exclude` if it is not git-tracked."""
    import subprocess

    from agent_hub.project_graph import _resolve_git_common_dir

    git_dir = _resolve_git_common_dir(project_root)
    if git_dir is None:
        return False

    try:
        proc = subprocess.run(
            ["git", "ls-files", "--error-unmatch", ".codex/config.toml"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            # Already tracked in git; never add to info/exclude.
            return False
    except (OSError, subprocess.SubprocessError):
        pass

    exclude_path = git_dir / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8", errors="replace") if exclude_path.is_file() else ""
    lines = {ln.strip() for ln in existing.splitlines() if ln.strip()}
    entry = ".codex/config.toml"
    if entry in lines:
        return True

    prefix = ""
    if existing:
        prefix = existing if existing.endswith("\n") else existing + "\n"
    exclude_path.write_text(f"{prefix}{entry}\n", encoding="utf-8", newline="\n")
    return True


def sync_project_codex_concurrency(
    project_root: str | Path,
    max_threads: int,
    local_only: bool = False,
) -> dict[str, Any]:
    """Safely create or update `<project_root>/.codex/config.toml` with `[agents]` concurrency cap.

    Preserves all other TOML keys, tables, and comments, and validates syntax via `tomllib.loads`
    before writing. When `local_only=True` and the file is not git-tracked, appends
    `.codex/config.toml` to `.git/info/exclude`.
    """
    from agent_hub.config import validate_max_workers

    threads = validate_max_workers(max_threads)
    root_path = Path(project_root).expanduser().resolve()
    config_path = root_path / ".codex" / "config.toml"
    existed = config_path.is_file()
    existing_text = config_path.read_text(encoding="utf-8") if existed else ""
    text = existing_text.replace("\r\n", "\n")

    match = _CODEX_AGENTS_HEADER_RE.search(text)
    if match:
        next_header = _TOML_SECTION_HEADER_RE.search(text, pos=match.end())
        section_end = next_header.start() if next_header else len(text)
        body = text[match.end() : section_end]
        key_match = _CODEX_MAX_THREADS_RE.search(body)
        if key_match:
            new_body = (
                body[: key_match.start()]
                + f"{key_match.group(1)}{threads}{key_match.group(3)}"
                + body[key_match.end() :]
            )
        else:
            prefix_body = body if body.startswith("\n") else "\n" + body
            # Place key right after the [agents] header line.
            new_body = f"\nmax_concurrent_threads_per_session = {threads}" + prefix_body
        new_text = text[: match.end()] + new_body + text[section_end:]
    else:
        if not text.strip():
            new_text = f"[agents]\nmax_concurrent_threads_per_session = {threads}\n"
        else:
            base = text.rstrip("\n")
            new_text = f"{base}\n\n[agents]\nmax_concurrent_threads_per_session = {threads}\n"

    new_text = new_text.rstrip("\n") + "\n"
    # Validate TOML before ever writing to disk.
    tomllib.loads(new_text)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    changed = (not existed) or (new_text != existing_text)
    if changed:
        config_path.write_text(new_text, encoding="utf-8", newline="\n")

    git_excluded = _ensure_codex_config_git_exclude(root_path) if local_only else False
    return {
        "ok": True,
        "path": str(config_path),
        "max_concurrent_threads_per_session": threads,
        "created": not existed,
        "changed": changed,
        "git_excluded": git_excluded,
    }


def _upsert_codex_hook_event(
    hooks_root: dict[str, Any],
    event_name: str,
    script_name: str,
    codex_hooks_dir: Path,
    matcher: str | None = None,
) -> None:
    event_list = hooks_root.get(event_name)
    if not isinstance(event_list, list):
        event_list = []

    cmd_str = f'node "{codex_hooks_dir / script_name}"'
    updated_existing = False
    for entry in event_list:
        if not isinstance(entry, dict):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list) and any(
            isinstance(h, dict) and script_name in str(h.get("command", ""))
            for h in inner
        ):
            if matcher is not None:
                entry["matcher"] = matcher
            for h in inner:
                if isinstance(h, dict) and script_name in str(h.get("command", "")):
                    h["command"] = cmd_str
                    h.setdefault("type", "command")
                    h.setdefault("timeout", 10)
            updated_existing = True
            break

    if not updated_existing:
        new_entry: dict[str, Any] = {
            "hooks": [
                {
                    "type": "command",
                    "command": cmd_str,
                    "timeout": 10,
                }
            ]
        }
        if matcher is not None:
            new_entry["matcher"] = matcher
        event_list.append(new_entry)

    hooks_root[event_name] = event_list


def _update_codex_hooks_json(existing_path: Path, codex_hooks_dir: Path) -> str:
    """Ensure Codex hooks.json registers PreToolUse, SessionStart, and Stop hooks."""
    data = _load_json_object(existing_path)
    hooks_root = data.get("hooks")
    if not isinstance(hooks_root, dict):
        hooks_root = {}

    _upsert_codex_hook_event(
        hooks_root,
        "PreToolUse",
        "codex-pre-cmd.mjs",
        codex_hooks_dir,
        matcher=_CODEX_HOOK_MATCHER,
    )
    _upsert_codex_hook_event(
        hooks_root,
        "SessionStart",
        "codex-session-start.mjs",
        codex_hooks_dir,
    )
    _upsert_codex_hook_event(
        hooks_root,
        "Stop",
        "codex-stop.mjs",
        codex_hooks_dir,
    )

    data["hooks"] = hooks_root
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _load_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = _safe_read_json(path, {})
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}.")
    return data


def _upsert_antigravity_pre_tool_group(
    groups: list[Any],
    matcher: str,
    cmd_str: str,
) -> list[Any]:
    handler = {"type": "command", "command": cmd_str, "timeout": 5}
    for group in groups:
        if isinstance(group, dict) and group.get("matcher") == matcher:
            inner = group.get("hooks")
            if not isinstance(inner, list):
                inner = []
            replaced = False
            for idx, item in enumerate(inner):
                if isinstance(item, dict) and "token_guard.py" in str(item.get("command", "")):
                    inner[idx] = handler
                    replaced = True
                    break
            if not replaced:
                inner.append(handler)
            group["hooks"] = inner
            return groups
    groups.append({"matcher": matcher, "hooks": [handler]})
    return groups


def _upsert_antigravity_flat_handler(
    handlers: list[Any],
    cmd_str: str,
    flag: str,
) -> list[Any]:
    handler = {"type": "command", "command": cmd_str, "timeout": 5}
    for idx, item in enumerate(handlers):
        if isinstance(item, dict):
            existing_cmd = str(item.get("command", ""))
            if "token_guard.py" in existing_cmd and flag in existing_cmd:
                handlers[idx] = handler
                return handlers
    handlers.append(handler)
    return handlers


def _update_antigravity_hooks_json(existing_path: Path, guard_path: Path) -> str:
    data = _load_json_object(existing_path)
    tg = data.get("token-guard")
    if not isinstance(tg, dict):
        tg = {}
    tg["enabled"] = True

    pre_tool = tg.get("PreToolUse")
    if not isinstance(pre_tool, list):
        pre_tool = []
    pre_tool = _upsert_antigravity_pre_tool_group(
        pre_tool,
        "read_file",
        _format_antigravity_guard_command(guard_path, "--pre-read"),
    )
    pre_tool = _upsert_antigravity_pre_tool_group(
        pre_tool,
        "run_command",
        _format_antigravity_guard_command(guard_path, "--pre-cmd"),
    )
    pre_tool = _upsert_antigravity_pre_tool_group(
        pre_tool,
        "send_message",
        _format_antigravity_guard_command(guard_path, "--pre-cmd"),
    )
    tg["PreToolUse"] = pre_tool

    session_start = tg.get("SessionStart")
    if not isinstance(session_start, list):
        session_start = []
    tg["SessionStart"] = _upsert_antigravity_flat_handler(
        session_start,
        _format_antigravity_guard_command(guard_path, "--session-start"),
        "--session-start",
    )

    stop_handlers = tg.get("Stop")
    if not isinstance(stop_handlers, list):
        stop_handlers = []
    tg["Stop"] = _upsert_antigravity_flat_handler(
        stop_handlers,
        _format_antigravity_guard_command(guard_path, "--stop"),
        "--stop",
    )

    data["token-guard"] = tg
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _update_antigravity_mcp_json(existing_path: Path, python_executable: str) -> str:
    data = _load_json_object(existing_path)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(
            f"Expected 'mcpServers' to be an object in {existing_path}, got {type(servers).__name__}."
        )
    servers["agent-hub"] = {
        "command": python_executable,
        "args": ["-m", "agent_hub.server"],
    }
    data["mcpServers"] = servers
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _update_opencode_json(existing_path: Path, python_executable: str) -> str:
    data = _load_json_object(existing_path)
    mcp_cfg = data.get("mcp")
    if mcp_cfg is None:
        mcp_cfg = {}
    elif not isinstance(mcp_cfg, dict):
        raise ValueError(
            f"Expected 'mcp' to be an object in {existing_path}, got {type(mcp_cfg).__name__}."
        )
    mcp_cfg["agent-hub"] = {
        "type": "local",
        "command": [python_executable, "-m", "agent_hub.server"],
        "enabled": True,
    }
    data["mcp"] = mcp_cfg
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _upsert_claude_hook_event(
    hooks_root: dict[str, Any],
    event_name: str,
    command: str,
    matcher: str | None = None,
) -> None:
    event_list = hooks_root.get(event_name)
    if not isinstance(event_list, list):
        event_list = []

    def _is_managed(entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        inner = entry.get("hooks")
        if not isinstance(inner, list):
            return False
        return any(
            isinstance(h, dict)
            and (
                "agent_hub" in str(h.get("command", ""))
                or "token_guard.py" in str(h.get("command", ""))
            )
            for h in inner
        )

    updated_existing = False
    for entry in event_list:
        if _is_managed(entry):
            if matcher is not None:
                entry["matcher"] = matcher
            else:
                entry.pop("matcher", None)
            for h in entry["hooks"]:
                if isinstance(h, dict) and (
                    "agent_hub" in str(h.get("command", ""))
                    or "token_guard.py" in str(h.get("command", ""))
                ):
                    h["command"] = command
                    h.setdefault("type", "command")
                    h.setdefault("timeout", 10)
            updated_existing = True
            break

    if not updated_existing:
        new_entry: dict[str, Any] = {
            "hooks": [
                {
                    "type": "command",
                    "command": command,
                    "timeout": 10,
                }
            ]
        }
        if matcher is not None:
            new_entry["matcher"] = matcher
        event_list.append(new_entry)

    hooks_root[event_name] = event_list


def _update_claude_settings_json(
    existing_path: Path,
    python_executable: str,
    guard_path: Path,
) -> str:
    """Ensure Claude settings.json registers SessionStart, PreToolUse, PostToolUse, Stop, PreCompact hooks."""
    data = _load_json_object(existing_path)
    hooks_root = data.get("hooks")
    if hooks_root is None:
        hooks_root = {}
    elif not isinstance(hooks_root, dict):
        raise ValueError(
            f"Expected 'hooks' to be an object in {existing_path}, got {type(hooks_root).__name__}."
        )

    _upsert_claude_hook_event(
        hooks_root,
        "SessionStart",
        f'"{python_executable}" -m agent_hub.cli state show --compact',
    )
    _upsert_claude_hook_event(
        hooks_root,
        "PreToolUse",
        f'"{python_executable}" "{guard_path}"',
        matcher=_CLAUDE_PRE_TOOL_MATCHER,
    )
    _upsert_claude_hook_event(
        hooks_root,
        "PostToolUse",
        f'"{python_executable}" -m agent_hub.cli post-tool-spill',
        matcher=_CLAUDE_POST_TOOL_MATCHER,
    )
    _upsert_claude_hook_event(
        hooks_root,
        "Stop",
        f'"{python_executable}" "{guard_path}" --stop',
    )
    _upsert_claude_hook_event(
        hooks_root,
        "PreCompact",
        f'"{python_executable}" -m agent_hub.cli pre-compact',
    )

    data["hooks"] = hooks_root
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _plan_writes(
    targets: SyncTargets,
    profile: str,
    agents: Sequence[str],
    allow_model_downgrade: bool = False,
    allow_plugin_disable: bool | None = None,
    context_profile: str | None = None,
    auto_compact_token_limit: int | None = None,
) -> list[_PlannedWrite]:
    planned: list[_PlannedWrite] = []
    py_exe = targets.resolved_python

    codex_compact_limit: int | None = None
    if context_profile or (auto_compact_token_limit is not None and int(auto_compact_token_limit) > 0):
        codex_compact_limit = int(
            resolve_context_profile(
                context_profile or "custom",
                custom_tokens=auto_compact_token_limit,
                agent="codex",
            )["effective_tokens"]
        )

    if "codex" in agents:
        adapters_codex = targets.resolved_adapters_dir / "codex"
        template_bytes: dict[str, bytes] = {}
        for filename in CODEX_HOOK_FILES:
            src = adapters_codex / filename
            if not src.is_file():
                raise FileNotFoundError(f"Missing Codex adapter template: {src}")
            template_bytes[filename] = src.read_bytes()

        codex_targets = targets.all_codex_dirs
        multi_codex = len(codex_targets) > 1
        for cdir in codex_targets:
            profile_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", cdir.name).strip("_") or "codex"
            p_name = profile_tag if multi_codex else None
            cfg_path = cdir / "config.toml"
            hooks_dir = cdir / "hooks"
            hooks_json_path = cdir / "hooks.json"

            existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            updated = _update_codex_toml(
                existing,
                profile=profile,
                python_executable=py_exe,
                allow_model_downgrade=allow_model_downgrade,
                allow_plugin_disable=allow_plugin_disable,
                auto_compact_token_limit=codex_compact_limit,
            )
            planned.append(
                _PlannedWrite(
                    agent="codex",
                    target_path=cfg_path,
                    new_bytes=updated.encode("utf-8"),
                    profile_name=p_name,
                )
            )
            for filename in CODEX_HOOK_FILES:
                planned.append(
                    _PlannedWrite(
                        agent="codex",
                        target_path=hooks_dir / filename,
                        new_bytes=template_bytes[filename],
                        profile_name=p_name,
                    )
                )
            hooks_json_updated = _update_codex_hooks_json(hooks_json_path, hooks_dir)
            planned.append(
                _PlannedWrite(
                    agent="codex",
                    target_path=hooks_json_path,
                    new_bytes=hooks_json_updated.encode("utf-8"),
                    managed_keys=(
                        ("hooks", "PreToolUse"),
                        ("hooks", "SessionStart"),
                        ("hooks", "Stop"),
                    ),
                    profile_name=p_name,
                )
            )

    if "antigravity" in agents:
        ag_path = targets.antigravity_mcp_config_path
        updated = _update_antigravity_mcp_json(ag_path, python_executable=py_exe)
        planned.append(
            _PlannedWrite(
                agent="antigravity",
                target_path=ag_path,
                new_bytes=updated.encode("utf-8"),
                managed_keys=(("mcpServers", "agent-hub"),),
            )
        )
        ag_hooks_path = targets.antigravity_hooks_json_path
        ag_hooks_updated = _update_antigravity_hooks_json(
            ag_hooks_path, targets.antigravity_installed_guard_path
        )
        planned.append(
            _PlannedWrite(
                agent="antigravity",
                target_path=ag_hooks_path,
                new_bytes=ag_hooks_updated.encode("utf-8"),
                managed_keys=(("token-guard",),),
            )
        )

    if "opencode" in agents:
        oc_path = targets.opencode_config_path
        updated = _update_opencode_json(oc_path, python_executable=py_exe)
        planned.append(
            _PlannedWrite(
                agent="opencode",
                target_path=oc_path,
                new_bytes=updated.encode("utf-8"),
                managed_keys=(("mcp", "agent-hub"),),
            )
        )

    if "claude" in agents and targets.claude_dir is not None:
        cl_path = targets.claude_settings_path
        cl_updated = _update_claude_settings_json(
            cl_path,
            python_executable=py_exe,
            guard_path=targets.antigravity_template_path,
        )
        planned.append(
            _PlannedWrite(
                agent="claude",
                target_path=cl_path,
                new_bytes=cl_updated.encode("utf-8"),
                managed_keys=(
                    ("hooks", "SessionStart"),
                    ("hooks", "PreToolUse"),
                    ("hooks", "Stop"),
                    ("hooks", "PreCompact"),
                ),
            )
        )

    return planned


def _unified_diff(target_path: Path, old_bytes: bytes | None, new_bytes: bytes) -> str:
    old_text = (
        old_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
        if old_bytes is not None
        else []
    )
    new_text = new_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_text,
        new_text,
        fromfile=f"{target_path} (before)" if old_bytes is not None else f"{target_path} (new)",
        tofile=f"{target_path} (after)",
        n=3,
    )
    return "".join(diff)


def _generate_sync_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def list_backups() -> list[dict[str, Any]]:
    """Return metadata for all available sync backups, newest first."""
    backups_dir = get_backups_dir()
    if not backups_dir.is_dir():
        return []

    results: list[dict[str, Any]] = []
    for entry in backups_dir.iterdir():
        if not entry.is_dir():
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        data = _safe_read_json(manifest_path, None)
        if not isinstance(data, dict):
            continue
        entries = data.get("entries") or []
        results.append(
            {
                "sync_id": data.get("sync_id", entry.name),
                "created_at": data.get("created_at"),
                "profile": data.get("profile"),
                "agents": data.get("agents", []),
                "file_count": len(entries),
                "backup_dir": str(entry),
            }
        )

    results.sort(key=lambda item: (item.get("created_at") or "", item["sync_id"]), reverse=True)
    return results


def _agent_status(agent: str, targets: SyncTargets, profile: str) -> dict[str, Any]:
    planned = _plan_writes(targets, profile=profile, agents=[agent])
    any_installed = False
    all_match = True
    file_states: list[dict[str, Any]] = []

    for write in planned:
        exists = write.target_path.is_file()
        if exists:
            any_installed = True
            current = write.target_path.read_bytes()
            matches = current == write.new_bytes
        else:
            matches = False
        if not matches:
            all_match = False
        file_states.append(
            {
                "path": str(write.target_path),
                "exists": exists,
                "status": "active" if matches else ("differs" if exists else "not_installed"),
            }
        )

    if all_match and planned:
        overall = "active"
    elif not any_installed:
        overall = "not_installed"
    else:
        overall = "differs"

    info: dict[str, Any] = {
        "status": overall,
        "files": file_states,
    }
    if agent == "codex":
        info["config_path"] = str(targets.codex_config_path)
        info["hooks_dir"] = str(targets.codex_hooks_dir)
        info["profiles"] = [str(p) for p in targets.all_codex_dirs]
    elif agent == "antigravity":
        info["config_path"] = str(targets.antigravity_mcp_config_path)
        info["hooks_json_path"] = str(targets.antigravity_hooks_json_path)
        info["token_guard_protected"] = True
        info["manual_snippet"] = _build_antigravity_manual_snippet(targets)
    elif agent == "opencode":
        info["config_path"] = str(targets.opencode_config_path)
    elif agent == "claude":
        info["config_path"] = (
            str(targets.claude_settings_path) if targets.claude_dir is not None else None
        )
    return info


def get_sync_status(
    targets: SyncTargets | Mapping[str, Any] | None = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """Inspect live sync status for codex, antigravity, and opencode without writing."""
    resolved = _coerce_targets(targets)
    norm_profile = _normalize_profile(profile)
    agents_status: dict[str, Any] = {}
    for agent in SUPPORTED_AGENTS:
        agents_status[agent] = _agent_status(agent, resolved, norm_profile)

    return {
        "hub_home": str(get_hub_home()),
        "profile": norm_profile,
        "agents": agents_status,
        "antigravity_template_path": str(resolved.antigravity_template_path),
        "antigravity_manual_snippet": _build_antigravity_manual_snippet(resolved),
        "backups": list_backups(),
    }


_MISSING = object()


def _get_nested(data: Mapping[str, Any], key_path: Sequence[str]) -> Any:
    cur: Any = data
    for key in key_path:
        if not isinstance(cur, Mapping) or key not in cur:
            return _MISSING
        cur = cur[key]
    return cur


def _set_nested(data: dict[str, Any], key_path: Sequence[str], value: Any) -> None:
    cur = data
    for key in key_path[:-1]:
        nxt = cur.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[key] = nxt
        cur = nxt
    cur[key_path[-1]] = value


def _delete_nested_and_prune(
    current: dict[str, Any],
    before: Mapping[str, Any],
    key_path: Sequence[str],
) -> None:
    if not key_path:
        return
    parents: list[tuple[dict[str, Any], str]] = []
    cur: Any = current
    for key in key_path[:-1]:
        if not isinstance(cur, dict) or key not in cur:
            return
        parents.append((cur, key))
        cur = cur[key]
    if isinstance(cur, dict):
        cur.pop(key_path[-1], None)
    for idx in range(len(parents) - 1, -1, -1):
        parent_dict, key = parents[idx]
        child = parent_dict.get(key)
        if isinstance(child, dict) and not child:
            ancestor_path = key_path[: idx + 1]
            if _get_nested(before, ancestor_path) is _MISSING:
                parent_dict.pop(key, None)
            else:
                break
        else:
            break


def _unpack_sync_args(
    profile: str | Mapping[str, Any] = DEFAULT_PROFILE,
    targets: SyncTargets | Mapping[str, Any] | None = None,
    include_agents: Sequence[str] | None = None,
) -> tuple[str, SyncTargets, list[str]]:
    if isinstance(profile, Mapping):
        raw_profile = str(profile.get("profile") or DEFAULT_PROFILE)
        raw_targets = profile.get("targets", targets)
        raw_agents = profile.get("include_agents")
        if raw_agents is None:
            raw_agents = profile.get("agents", include_agents)
    else:
        raw_profile = profile
        raw_targets = targets
        raw_agents = include_agents
    return (
        _normalize_profile(raw_profile),
        _coerce_targets(raw_targets),
        _normalize_agents(raw_agents),
    )


def preview_sync(
    profile: str | Mapping[str, Any] = DEFAULT_PROFILE,
    targets: SyncTargets | Mapping[str, Any] | None = None,
    include_agents: Sequence[str] | None = None,
    allow_model_downgrade: bool = False,
    allow_plugin_disable: bool | None = None,
    context_profile: str | None = None,
    auto_compact_token_limit: int | None = None,
) -> dict[str, Any]:
    """Generate unified diff previews for all target files without writing to disk."""
    norm_profile, resolved, agents = _unpack_sync_args(profile, targets, include_agents)
    planned = _plan_writes(
        resolved,
        profile=norm_profile,
        agents=agents,
        allow_model_downgrade=allow_model_downgrade,
        allow_plugin_disable=allow_plugin_disable,
        context_profile=context_profile,
        auto_compact_token_limit=auto_compact_token_limit,
    )

    files: list[dict[str, Any]] = []
    for write in planned:
        existed = write.target_path.is_file()
        old_bytes = write.target_path.read_bytes() if existed else None
        changed = old_bytes != write.new_bytes
        diff_text = _unified_diff(write.target_path, old_bytes, write.new_bytes) if changed else ""
        files.append(
            {
                "agent": write.agent,
                "path": str(write.target_path),
                "action": "unchanged" if not changed else ("update" if existed else "create"),
                "changed": changed,
                "diff": diff_text,
            }
        )

    return {
        "profile": norm_profile,
        "agents": agents,
        "has_changes": any(item["changed"] for item in files),
        "files": files,
        "context_compaction": _build_context_compaction_plan(
            context_profile, auto_compact_token_limit, agents
        ),
        "antigravity_manual_snippet": (
            _build_antigravity_manual_snippet(resolved) if "antigravity" in agents else None
        ),
    }


def apply_sync(
    profile: str | Mapping[str, Any] = DEFAULT_PROFILE,
    targets: SyncTargets | Mapping[str, Any] | None = None,
    include_agents: Sequence[str] | None = None,
    allow_model_downgrade: bool = False,
    allow_plugin_disable: bool | None = None,
    context_profile: str | None = None,
    auto_compact_token_limit: int | None = None,
) -> dict[str, Any]:
    """Backup target files FIRST, then apply planned sync updates."""
    norm_profile, resolved, agents = _unpack_sync_args(profile, targets, include_agents)
    planned = _plan_writes(
        resolved,
        profile=norm_profile,
        agents=agents,
        allow_model_downgrade=allow_model_downgrade,
        allow_plugin_disable=allow_plugin_disable,
        context_profile=context_profile,
        auto_compact_token_limit=auto_compact_token_limit,
    )

    sync_id = _generate_sync_id()
    backup_dir = get_backups_dir() / sync_id
    backup_dir.mkdir(parents=True, exist_ok=True)

    # Phase 1: Write all .bak snapshots and manifest.json BEFORE any target write.
    manifest_entries: list[dict[str, Any]] = []
    for idx, write in enumerate(planned):
        existed = write.target_path.is_file()
        if existed:
            old_bytes = write.target_path.read_bytes()
            if write.profile_name:
                backup_relpath: str | None = f"{idx:03d}_{write.profile_name}_{write.target_path.name}.bak"
            else:
                backup_relpath = f"{idx:03d}_{write.target_path.name}.bak"
            (backup_dir / backup_relpath).write_bytes(old_bytes)
            sha_before: str | None = _sha256_bytes(old_bytes)
        else:
            backup_relpath = None
            sha_before = None

        entry: dict[str, Any] = {
            "agent": write.agent,
            "target_path": str(write.target_path),
            "existed": existed,
            "backup_relpath": backup_relpath,
            "sha256_before": sha_before,
            "sha256_after": _sha256_bytes(write.new_bytes),
        }
        if write.managed_keys:
            entry["managed_keys"] = [list(kp) for kp in write.managed_keys]
        manifest_entries.append(entry)

    manifest = {
        "sync_id": sync_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "profile": norm_profile,
        "agents": agents,
        "entries": manifest_entries,
    }
    _atomic_write_text(
        backup_dir / "manifest.json",
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
    )

    # Phase 2: Apply writes to target paths.
    applied_files: list[str] = []
    for write in planned:
        if write.is_binary:
            write.target_path.parent.mkdir(parents=True, exist_ok=True)
            write.target_path.write_bytes(write.new_bytes)
        else:
            _atomic_write_text(write.target_path, write.new_bytes.decode("utf-8"))
        applied_files.append(str(write.target_path))

    return {
        "sync_id": sync_id,
        "profile": norm_profile,
        "agents": agents,
        "backup_dir": str(backup_dir),
        "applied_files": applied_files,
        "context_compaction": _build_context_compaction_plan(
            context_profile, auto_compact_token_limit, agents
        ),
        "antigravity_manual_snippet": (
            _build_antigravity_manual_snippet(resolved) if "antigravity" in agents else None
        ),
    }


def _restore_json_managed_keys(
    target: Path,
    bak_path: Path | None,
    existed: bool,
    managed_keys: Sequence[Sequence[str]],
) -> str | None:
    """Restore ONLY `managed_keys` in a JSON config so post-sync user keys survive.

    Returns `"restored"`, `"removed"`, or `None` (caller should fall back to raw restore).
    """
    current_data: dict[str, Any]
    if target.is_file():
        try:
            parsed_current = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(parsed_current, dict):
            return None
        current_data = parsed_current
    else:
        current_data = {}

    before_data: dict[str, Any] = {}
    if existed and bak_path is not None:
        try:
            parsed_before = json.loads(bak_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(parsed_before, dict):
            return None
        before_data = parsed_before

    for raw_kp in managed_keys:
        if not isinstance(raw_kp, (list, tuple)) or not raw_kp:
            continue
        kp = [str(k) for k in raw_kp]
        before_val = _get_nested(before_data, kp)
        if before_val is _MISSING:
            _delete_nested_and_prune(current_data, before_data, kp)
        else:
            _set_nested(current_data, kp, copy.deepcopy(before_val))

    if not existed and not current_data:
        if target.exists():
            target.unlink()
            return "removed"
        return None

    _atomic_write_text(target, json.dumps(current_data, indent=2, ensure_ascii=False) + "\n")
    return "restored"


def rollback_sync(sync_id: str | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Restore files from the latest or specified sync backup.

    For JSON config entries with recorded `managed_keys`, restores ONLY those keys
    so user-added keys written after the sync are preserved.
    """
    if isinstance(sync_id, Mapping):
        raw_id = sync_id.get("sync_id")
        sync_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None
    elif sync_id is not None:
        sync_id = str(sync_id).strip() or None

    backups = list_backups()
    if not backups:
        raise FileNotFoundError("No sync backups found to roll back.")

    if sync_id is None:
        chosen = backups[0]
    else:
        matches = [b for b in backups if b["sync_id"] == sync_id]
        if not matches:
            raise FileNotFoundError(f"Backup sync_id not found: {sync_id!r}")
        chosen = matches[0]

    backup_dir = Path(chosen["backup_dir"])
    manifest_path = backup_dir / "manifest.json"
    manifest = _safe_read_json(manifest_path, None)
    if not isinstance(manifest, dict):
        raise ValueError(f"Corrupt or missing backup manifest: {manifest_path}")

    restored_files: list[str] = []
    removed_files: list[str] = []
    for entry in manifest.get("entries") or []:
        target = Path(entry["target_path"])
        existed = bool(entry.get("existed"))
        bak_path: Path | None = None
        if existed:
            rel = entry.get("backup_relpath")
            if not rel:
                raise ValueError(f"Corrupt manifest entry missing backup_relpath: {entry}")
            bak_path = backup_dir / rel
            if not bak_path.is_file():
                raise FileNotFoundError(f"Missing backup snapshot file: {bak_path}")

        managed_keys = entry.get("managed_keys")
        if isinstance(managed_keys, list) and managed_keys:
            outcome = _restore_json_managed_keys(target, bak_path, existed, managed_keys)
            if outcome == "restored":
                restored_files.append(str(target))
                continue
            if outcome == "removed":
                removed_files.append(str(target))
                continue

        if existed and bak_path is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(bak_path.read_bytes())
            restored_files.append(str(target))
        else:
            if target.exists():
                target.unlink()
                removed_files.append(str(target))

    return {
        "sync_id": manifest.get("sync_id", chosen["sync_id"]),
        "backup_dir": str(backup_dir),
        "restored_files": restored_files,
        "removed_files": removed_files,
    }


def preview_agents_md_diff(
    agents_md_path: str | Path,
    proposed_snippet: str | None = None,
) -> str:
    """Return a read-only unified diff preview for AGENTS.md without ever writing to it."""
    path = Path(agents_md_path)
    snippet = (proposed_snippet if proposed_snippet is not None else _DEFAULT_AGENTS_MD_SNIPPET).strip(
        "\n"
    )
    old_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if snippet in old_text:
        return "[UP TO DATE]"

    new_text = old_text.replace("\r\n", "\n")
    if new_text and not new_text.endswith("\n"):
        new_text += "\n"
    if new_text:
        new_text += "\n"
    new_text += snippet + "\n"

    diff = difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=str(path),
        tofile=f"{path} (proposed)",
        n=3,
    )
    return "".join(diff)
