"""Partispanya (agent-hub) CLI: `hub init`, `hub stats`, `hub doctor`, `hub train`, `hub route`, `hub sync`, `hub ui`."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any, Callable, Sequence

from agent_hub import __version__
from agent_hub.config import (
    DEFAULT_ROLE_MATRIX,
    INSTALL_MODES,
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    TIER_PRESETS,
    VALID_LANGUAGE_SETTINGS,
    RoleValue,
    detect_project_tier,
    format_role_value,
    get_effective_language,
    get_hooks_log_path,
    get_hub_home,
    get_project_roles,
    get_raw_dir,
    get_telemetry_log_path,
    ignore_project,
    load_global_config,
    load_project_config,
    normalize_role_value,
    set_install_mode,
    set_language,
    set_project_max_workers,
    set_project_tier,
    unignore_project,
    update_platform_roles,
    validate_max_workers,
)
from agent_hub.doctor import run_doctor
from agent_hub.project_graph import init_project, upgrade_all_projects
from agent_hub.state_manager import (
    load_state,
    pause_session,
    prepare_handoff,
    render_state_md,
    seal_checkpoint,
)
from agent_hub.updater import read_cached_update, run_self_update
from agent_hub.sync_manager import (
    DEFAULT_PROFILE,
    SUPPORTED_AGENTS,
    SUPPORTED_PROFILES,
    apply_sync,
    get_sync_status,
    preview_sync,
    rollback_sync,
)
from agent_hub.telemetry import summarize_telemetry
from agent_hub.worktree_manager import (
    clean_worktree,
    create_worktree,
    list_worktrees,
    merge_worktree,
)


def _repo_adapters_dir() -> Path:
    """Locate the bundled adapters/ directory relative to this package or CWD."""
    pkg_root = Path(__file__).resolve().parents[2]
    candidate = pkg_root / "adapters"
    if candidate.is_dir():
        return candidate
    return Path.cwd() / "adapters"


_PLATFORM_CHOICES: list[tuple[str, str]] = [
    ("codex", "Codex"),
    ("antigravity", "Antigravity"),
    ("qwen", "Qwen Cloud"),
    ("claude", "Claude Code"),
]
_PLATFORM_MAP: dict[str, str] = {
    **{str(idx): key for idx, (key, _) in enumerate(_PLATFORM_CHOICES, start=1)},
    **{key: key for key, _ in _PLATFORM_CHOICES},
    **{label.lower(): key for key, label in _PLATFORM_CHOICES},
}


def _parse_yes_no_strict(raw: str, default: bool = True) -> bool | None:
    val = raw.strip().lower()
    if not val:
        return default
    if val in {"y", "yes", "e", "evet"}:
        return True
    if val in {"n", "no", "h", "hayir", "hayır"}:
        return False
    return None


def _parse_yes_no(raw: str, default: bool = True) -> bool:
    parsed = _parse_yes_no_strict(raw, default=default)
    return default if parsed is None else parsed


def _clear_screen(enabled: bool = True) -> None:
    """Clear interactive TTY screen (enabling Windows VT100 processing when available)."""
    if not enabled:
        return
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()
    except Exception:
        pass


def _prompt_choice(
    prompt: str,
    validator: Callable[[str], tuple[bool, Any, str]],
    *,
    max_attempts: int = 3,
    default_value: Any = None,
    fallback_label: str = "",
    allow_stop_iteration: bool = False,
) -> tuple[bool, Any]:
    """Prompt user with validation; retry up to `max_attempts` on TTY or fall back safely."""
    is_tty = bool(sys.stdin.isatty())
    attempts = max_attempts if is_tty else 1
    for attempt in range(attempts):
        try:
            raw = input(prompt)
        except StopIteration:
            if allow_stop_iteration or attempt > 0:
                if attempt > 0 and fallback_label:
                    print(f"  Using default: {fallback_label}.")
                return True, default_value
            return False, None
        except (EOFError, KeyboardInterrupt):
            return False, None

        ok, value, warn_msg = validator(raw)
        if ok:
            return True, value

        print(f"\n  Warning: {warn_msg}")
        if not is_tty or attempt + 1 >= attempts:
            if fallback_label:
                print(f"  Using default: {fallback_label}.")
            return True, default_value
    return True, default_value


def _msg(lang: str, en: str, tr: str) -> str:
    return tr if lang == "tr" else en


def _run_role_wizard(
    default_platform: str | None = None,
    ask_skill: bool = True,
    ask_max_workers: bool = False,
    default_max_workers: int = 3,
    existing_roles: dict[str, dict[str, RoleValue]] | None = None,
    existing_installation: bool = False,
    clear_screen: bool = True,
) -> tuple[str, dict[str, RoleValue], bool, int | None, bool] | None:
    """Interactive role, skill & worker wizard for `hub init` / `hub init --configure`."""
    lang = get_effective_language()
    total_steps = 2 + (1 if ask_skill else 0) + (1 if ask_max_workers else 0)
    step_num = 0
    default_plat = default_platform if default_platform in DEFAULT_ROLE_MATRIX else "codex"
    default_plat_label = dict(_PLATFORM_CHOICES).get(default_plat, default_plat)

    # Step 1: Platform
    step_num += 1
    _clear_screen(clear_screen)
    print(f"\nPartispanya Init  [{step_num}/{total_steps}]\n")
    if existing_installation:
        print(
            _msg(
                lang,
                "  Existing Partispanya installation detected (.agent-hub/manifest.json).\n",
                "  Mevcut Partispanya kurulumu algılandı (.agent-hub/manifest.json).\n",
            )
        )
    print(_msg(lang, "Select target platform:\n", "Hedef platformu seçin:\n"))
    for idx, (_key, label) in enumerate(_PLATFORM_CHOICES, start=1):
        print(f"  {idx}. {label}")

    def _validate_platform(raw: str) -> tuple[bool, Any, str]:
        val = raw.strip().lower()
        if not val:
            return True, default_plat, ""
        mapped = _PLATFORM_MAP.get(val)
        if mapped in DEFAULT_ROLE_MATRIX:
            return True, mapped, ""
        return (
            False,
            None,
            _msg(
                lang,
                f"Unrecognized platform {raw.strip()!r}; enter 1-{len(_PLATFORM_CHOICES)} or a platform name.",
                f"Geçersiz platform {raw.strip()!r}; 1-{len(_PLATFORM_CHOICES)} arası bir sayı veya platform adı girin.",
            ),
        )

    ok, plat_key = _prompt_choice(
        _msg(lang, "\nChoice [1-4, Enter=1] > ", "\nSeçim [1-4, Enter=1] > "),
        _validate_platform,
        default_value=default_plat,
        fallback_label=default_plat_label,
    )
    if not ok:
        return None

    # Step 2: Role matrix
    step_num += 1
    _clear_screen(clear_screen)
    plat_label = dict(_PLATFORM_CHOICES).get(plat_key, plat_key)
    role_source = existing_roles if (existing_installation and existing_roles) else DEFAULT_ROLE_MATRIX
    defaults = dict(role_source.get(plat_key) or DEFAULT_ROLE_MATRIX[plat_key])

    print(f"\nPartispanya Init  [{step_num}/{total_steps}]\n")
    if existing_installation:
        print(
            _msg(
                lang,
                "  Existing Partispanya installation detected (.agent-hub/manifest.json).",
                "  Mevcut Partispanya kurulumu algılandı (.agent-hub/manifest.json).",
            )
        )
        print(
            _msg(
                lang,
                f"  Current roles for {plat_label}:\n",
                f"  {plat_label} için mevcut roller:\n",
            )
        )
    else:
        print(
            _msg(
                lang,
                f"Default roles for {plat_label}:\n",
                f"{plat_label} için varsayılan roller:\n",
            )
        )
    print(f"  Orchestrator : {format_role_value(defaults['orchestrator'])}")
    print(f"  Expert       : {format_role_value(defaults['expert'])}")
    print(f"  Worker       : {format_role_value(defaults['worker'])}")
    print()
    keep_label = (
        _msg(lang, "Keep current", "Mevcut ayarları koru")
        if existing_installation
        else _msg(lang, "Default", "Varsayılan")
    )
    custom_label = _msg(lang, "Custom", "Özel")
    print(f"  1. {keep_label} (Enter)")
    print(f"  2. {custom_label}")

    def _validate_role_mode(raw: str) -> tuple[bool, Any, str]:
        val = raw.strip().lower()
        if val in {"", "1", "default", "d", "keep", "k"}:
            return True, "default", ""
        if val in {"2", "custom", "c"}:
            return True, "custom", ""
        return (
            False,
            None,
            _msg(
                lang,
                f"Unrecognized choice {raw.strip()!r}; enter 1 ({keep_label}) or 2 (Custom).",
                f"Geçersiz seçim {raw.strip()!r}; 1 ({keep_label}) veya 2 ({custom_label}) girin.",
            ),
        )

    ok, mode_choice = _prompt_choice(
        _msg(lang, "\nChoice [1-2, Enter=1] > ", "\nSeçim [1-2, Enter=1] > "),
        _validate_role_mode,
        default_value="default",
        fallback_label=keep_label,
    )
    if not ok:
        return None

    selected: dict[str, RoleValue] = dict(defaults)
    kept_existing = mode_choice == "default"
    if mode_choice == "custom":
        print(
            _msg(
                lang,
                "\nEnter model name(s) (comma-separated for multi-model) or press Enter to keep current:\n",
                "\nModel adlarını girin (çoklu model için virgülle ayırın) veya korumak için Enter'a basın:\n",
            )
        )
        for role_key, label in (
            ("orchestrator", "Orchestrator"),
            ("expert", "Expert"),
            ("worker", "Worker"),
        ):
            default_display = format_role_value(defaults[role_key])
            try:
                raw_val = input(f"  {label} [{default_display}] > ").strip()
            except (EOFError, KeyboardInterrupt):
                return None
            if raw_val:
                norm = normalize_role_value(raw_val)
                if norm is not None:
                    selected[role_key] = norm

    # Step 3: Skill installation
    install_skill = False
    if ask_skill:
        step_num += 1
        _clear_screen(clear_screen)
        print(f"\nPartispanya Init  [{step_num}/{total_steps}]\n")
        print(
            _msg(
                lang,
                f"Install multi-agent-orchestration skill for {plat_label}?\n",
                f"{plat_label} için multi-agent-orchestration skill'i kurulsun mu?\n",
            )
        )
        print(_msg(lang, "  1. Yes (Enter)", "  1. Evet (Enter)"))
        print(_msg(lang, "  2. No", "  2. Hayır"))

        def _validate_skill_choice(raw: str) -> tuple[bool, Any, str]:
            val = raw.strip().lower()
            if val in {"", "1", "y", "yes", "e", "evet"}:
                return True, True, ""
            if val in {"2", "n", "no", "h", "hayir", "hayır"}:
                return True, False, ""
            return (
                False,
                None,
                _msg(
                    lang,
                    f"Unrecognized choice {raw.strip()!r}; enter 1/Y (Yes) or 2/N (No).",
                    f"Geçersiz seçim {raw.strip()!r}; 1/E (Evet) veya 2/H (Hayır) girin.",
                ),
            )

        ok, install_skill = _prompt_choice(
            _msg(lang, "\nChoice [1-2, Y/n, Enter=Yes] > ", "\nSeçim [1-2, E/h, Enter=Evet] > "),
            _validate_skill_choice,
            default_value=True,
            fallback_label=_msg(lang, "Yes", "Evet"),
        )
        if not ok:
            return None

    # Step 4 (--configure only): Max parallel workers
    chosen_max_workers: int | None = None
    if ask_max_workers:
        step_num += 1
        _clear_screen(clear_screen)
        print(f"\nPartispanya Init  [{step_num}/{total_steps}]\n")
        print(
            _msg(
                lang,
                f"Max parallel sub-agent workers [1-16] (default: {default_max_workers}):",
                f"Maksimum paralel sub-agent worker sayısı [1-16] (varsayılan: {default_max_workers}):",
            )
        )

        def _validate_workers(raw: str) -> tuple[bool, Any, str]:
            val = raw.strip()
            if not val:
                return True, None, ""
            try:
                return True, validate_max_workers(int(val)), ""
            except ValueError as exc:
                return (
                    False,
                    None,
                    _msg(
                        lang,
                        f"Invalid max workers ({exc}); enter an integer between 1 and 16.",
                        f"Geçersiz worker sayısı ({exc}); 1 ile 16 arasında bir tam sayı girin.",
                    ),
                )

        ok, chosen_max_workers = _prompt_choice(
            _msg(
                lang,
                f"\nChoice [1-16, Enter={default_max_workers}] > ",
                f"\nSeçim [1-16, Enter={default_max_workers}] > ",
            ),
            _validate_workers,
            default_value=None,
            fallback_label=str(default_max_workers),
            allow_stop_iteration=True,
        )
        if not ok:
            return None

    return plat_key, selected, bool(install_skill), chosen_max_workers, kept_existing


def _cmd_init(args: argparse.Namespace) -> int:
    from agent_hub.skill_loader import install_orchestration_skill

    local_only_opt: bool | None = None
    if getattr(args, "local_only", False):
        local_only_opt = True
    elif getattr(args, "shared", False):
        local_only_opt = False

    cli_max_workers = getattr(args, "max_workers", None)
    if cli_max_workers is not None:
        try:
            cli_max_workers = validate_max_workers(cli_max_workers)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    cli_platform = getattr(args, "platform", None)
    flag_install_skill = bool(getattr(args, "install_skill", False))
    flag_no_skill = bool(getattr(args, "no_skill", False))
    cli_overrides: dict[str, RoleValue] = {}
    for role_key in ("orchestrator", "expert", "worker"):
        raw_val = getattr(args, role_key, None)
        if raw_val is not None:
            norm = normalize_role_value(raw_val)
            if norm is not None:
                cli_overrides[role_key] = norm

    has_cli_role_flags = cli_platform is not None or bool(cli_overrides)
    should_run_wizard = (
        sys.stdin.isatty()
        and not getattr(args, "yes", False)
        and not getattr(args, "json", False)
        and (getattr(args, "configure", False) or not has_cli_role_flags)
    )

    root_path = Path(args.root).expanduser().resolve()
    manifest_exists = (root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME).is_file()

    configured_platform: str | None = None
    configured_roles: dict[str, RoleValue] | None = None
    wizard_install_skill: bool | None = None
    wizard_max_workers: int | None = None
    kept_existing_roles = False
    existing_roles: dict[str, dict[str, RoleValue]] | None = None

    if should_run_wizard:
        ask_skill = not (flag_install_skill or flag_no_skill)
        ask_max_workers = cli_max_workers is None and bool(getattr(args, "configure", False))
        if manifest_exists:
            existing_cfg = load_project_config(root_path)
            existing_roles = existing_cfg.resolved_roles()
            default_cap = existing_cfg.limits.max_parallel_workers_cap
        else:
            default_cap = detect_project_tier(root_path).limits.max_parallel_workers_cap
        clear_enabled = not bool(getattr(args, "no_clear", False))

        wizard_res = _run_role_wizard(
            ask_skill=ask_skill,
            ask_max_workers=ask_max_workers,
            default_max_workers=default_cap,
            existing_roles=existing_roles,
            existing_installation=manifest_exists,
            clear_screen=clear_enabled,
        )
        if wizard_res is None:
            print("\nInit cancelled.")
            return 130
        (
            configured_platform,
            configured_roles,
            wizard_install_skill,
            wizard_max_workers,
            kept_existing_roles,
        ) = wizard_res

    effective_max_workers = cli_max_workers if cli_max_workers is not None else wizard_max_workers
    result = init_project(
        root=args.root,
        archive_bloat=args.archive_bloat,
        local_only=local_only_opt,
        upgrade=bool(getattr(args, "upgrade", False)),
        max_workers=effective_max_workers,
    )

    if has_cli_role_flags:
        target_plat = (cli_platform or "codex").strip().lower()
        configured_platform = target_plat
        configured_roles = update_platform_roles(args.root, target_plat, cli_overrides)
    elif configured_platform is not None and configured_roles is not None:
        if manifest_exists and kept_existing_roles:
            configured_roles = get_project_roles(args.root).get(configured_platform, configured_roles)
        else:
            configured_roles = update_platform_roles(args.root, configured_platform, configured_roles)

    if configured_platform is not None and configured_roles is not None:
        result["configured_platform"] = configured_platform
        result["configured_roles"] = configured_roles

    should_install_skill = False
    if flag_no_skill:
        should_install_skill = False
    elif flag_install_skill:
        should_install_skill = True
    elif cli_platform is not None:
        should_install_skill = True
    elif wizard_install_skill is not None:
        should_install_skill = wizard_install_skill

    installed_skill_path: str | None = None
    if should_install_skill:
        skill_plat = configured_platform or cli_platform or "codex"
        installed_skill_path = str(install_orchestration_skill(skill_plat))
        result["installed_skill"] = installed_skill_path

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    print(f"Initialized agent-hub in: {result['root']}")
    print(f"  Tier: {result['tier']} (source files: {result['source_file_count']}, game: {result['is_game_project']})")
    limits = result.get("limits")
    if not isinstance(limits, dict):
        cfg_limits = load_project_config(args.root).limits
        limits = {
            "read_max_lines": cfg_limits.read_max_lines,
            "exec_max_chars": cfg_limits.exec_max_chars,
            "search_max_chars": cfg_limits.search_max_chars,
        }
    print(
        f"  Limits: read={limits['read_max_lines']} lines | "
        f"exec={limits['exec_max_chars']} chars | search={limits['search_max_chars']} chars | "
        f"max_workers={result.get('max_parallel_workers_cap', load_project_config(args.root).limits.max_parallel_workers_cap)}"
    )
    if configured_platform is not None and configured_roles is not None:
        print(
            f"  Roles ({configured_platform}): "
            f"orchestrator={format_role_value(configured_roles['orchestrator'])}, "
            f"expert={format_role_value(configured_roles['expert'])}, "
            f"worker={format_role_value(configured_roles['worker'])}"
        )
    if installed_skill_path is not None:
        print(f"  Installed skill: {installed_skill_path}")
    if result.get("created"):
        print(f"  Created: {', '.join(result['created'])}")
    if result.get("upgraded"):
        print(f"  Upgraded manifest (added: {', '.join(result.get('added_fields') or [])})")
    if result.get("local_excluded"):
        print(f"  Local git exclude updated: {result.get('git_exclude_path')}")
    if result.get("archived_bloat"):
        print(f"  Archived bloat: {', '.join(result['archived_bloat'])}")
    print(
        "  Tip: İlk planlama ve .agent-hub/STATE.md görev kuyruğu için güçlü bir Orchestrator model kullanın; "
        "orchestrator-lock uygulama işlerini ucuz Worker'lara yönlendirir (sıfır lokal model indirmesi)."
    )
    return 0


def _cmd_limits(args: argparse.Namespace) -> int:
    project_root = Path(args.project).expanduser().resolve()
    sync_codex = not bool(getattr(args, "no_codex_sync", False))
    local_only = bool(getattr(args, "local_only", False))
    tier_arg = getattr(args, "tier", None)
    max_workers_arg = getattr(args, "max_workers", None)

    try:
        if tier_arg is not None:
            set_project_tier(
                project_root,
                tier_arg,
                sync_codex=(sync_codex if max_workers_arg is None else False),
                local_only=local_only,
            )
        if max_workers_arg is not None:
            set_project_max_workers(
                project_root,
                max_workers_arg,
                sync_codex=sync_codex,
                local_only=local_only,
            )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cfg = load_project_config(project_root)
    codex_cfg_path = project_root / ".codex" / "config.toml"
    payload = {
        "ok": True,
        "root": str(project_root),
        "tier": cfg.tier,
        "max_parallel_workers_cap": cfg.limits.max_parallel_workers_cap,
        "limits": {
            "read_max_lines": cfg.limits.read_max_lines,
            "exec_max_chars": cfg.limits.exec_max_chars,
            "search_max_chars": cfg.limits.search_max_chars,
            "max_parallel_workers_cap": cfg.limits.max_parallel_workers_cap,
        },
        "codex_config_path": str(codex_cfg_path),
        "codex_config_exists": codex_cfg_path.is_file(),
        "codex_synced": bool(sync_codex and (tier_arg is not None or max_workers_arg is not None)),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"Project: {project_root}")
    print(f"  Tier: {cfg.tier}")
    print(f"  Max parallel workers cap: {cfg.limits.max_parallel_workers_cap}")
    print(
        f"  Limits: read={cfg.limits.read_max_lines} lines | "
        f"exec={cfg.limits.exec_max_chars} chars | search={cfg.limits.search_max_chars} chars"
    )
    if payload["codex_synced"]:
        print(f"  Codex config synced: {codex_cfg_path}")
    return 0


def _cmd_mode(args: argparse.Namespace) -> int:
    if args.mode:
        cfg = set_install_mode(args.mode)
    else:
        cfg = load_global_config()
    if args.json:
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
        return 0
    print(f"Install mode         : {cfg['install_mode']}")
    print(f"Prompt uninitialized : {cfg['prompt_uninitialized']}")
    print(f"Default scope        : {cfg['default_scope']}")
    print(f"Ignored projects     : {len(cfg.get('ignored_projects') or [])}")
    return 0


def _cmd_upgrade(args: argparse.Namespace) -> int:
    local_only_opt: bool | None = True if args.local_only else None
    if getattr(args, "all", False):
        summary = upgrade_all_projects(local_only=local_only_opt)
        if args.json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return 0 if summary.get("ok", True) else 1
        print(
            f"Upgraded {summary['total_checked']} project(s) "
            f"({summary['total_upgraded']} updated, {summary['pruned_count']} pruned)"
        )
        for item in summary.get("projects") or []:
            if not item.get("ok", True):
                print(f"  - {item['root']}: ERROR ({item.get('error', 'unknown')})")
            elif item.get("upgraded"):
                added = ", ".join(item.get("added_fields") or []) or "version"
                print(f"  - {item['root']}: upgraded (added: {added})")
            else:
                print(f"  - {item['root']}: up to date")
        if summary.get("pruned"):
            print(f"  Pruned {summary['pruned_count']} missing/temp path(s).")
        return 0 if summary.get("ok", True) else 1

    result = init_project(root=args.project, local_only=local_only_opt, upgrade=True)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    print(f"Upgraded project: {result['root']}")
    if result.get("upgraded"):
        print(f"  Added fields: {', '.join(result.get('added_fields') or [])}")
    else:
        print("  Added fields: none (already up to date)")
    if result.get("local_excluded"):
        print(f"  Local git exclude: {result.get('git_exclude_path')}")
    return 0


def _cmd_ignore(args: argparse.Namespace) -> int:
    if args.remove:
        cfg = unignore_project(args.project)
        action = "unignored"
    else:
        cfg = ignore_project(args.project)
        action = "ignored"
    target = str(Path(args.project).expanduser().resolve())
    payload = {
        "action": action,
        "project": target,
        "ignored_projects": cfg.get("ignored_projects") or [],
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(f"{action.capitalize()} project: {target}")
    print(f"Total ignored: {len(payload['ignored_projects'])}")
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    summary = summarize_telemetry()
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    print("agent-hub Telemetry & Hook Stats")
    print("-" * 40)
    print(f"Total MCP calls   : {summary.get('total_calls', 0)}")
    print(f"Raw chars         : {summary.get('total_raw_chars', 0):,}")
    print(f"Returned chars    : {summary.get('total_returned_chars', 0):,}")
    print(f"Saved chars       : {summary.get('total_saved_chars', 0):,} (~{summary.get('estimated_saved_tokens', 0):,} tokens)")
    rate = float(summary.get("cache_hit_rate", 0.0)) * 100.0
    print(f"Cache hit rate    : {rate:.1f}%")
    print(f"Hook events       : {summary.get('hook_events', 0)} ({summary.get('hook_decisions', {})})")
    by_tool = summary.get("by_tool") or {}
    if by_tool:
        print("\nBy tool:")
        for tool_name, stats in sorted(by_tool.items()):
            print(
                f"  - {tool_name}: calls={stats.get('calls', 0)}, "
                f"saved={stats.get('saved_chars', 0):,} chars"
            )
    return 0


def _diff_files(src: Path, dst: Path) -> str:
    if not src.is_file():
        return f"[MISSING TEMPLATE] {src}"
    if not dst.is_file():
        return f"[NOT INSTALLED] {dst} (template available at {src})"
    src_lines = src.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    dst_lines = dst.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            dst_lines,
            src_lines,
            fromfile=str(dst),
            tofile=str(src),
            n=2,
        )
    )
    return "".join(diff) if diff else "[UP TO DATE]"


def _cmd_update(args: argparse.Namespace) -> int:
    progress_cb = None if args.json else (lambda msg: print(msg, flush=True))
    result = run_self_update(
        check_only=bool(args.check),
        dry_run=bool(args.dry_run),
        no_sync=bool(args.no_sync),
        force=bool(getattr(args, "force", False)),
        project_root=args.root,
        on_progress=progress_cb,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    check = result.get("check") or {}
    current = check.get("current_version", __version__)
    latest = check.get("latest_version")
    status = check.get("status", "unavailable")

    if args.check:
        print(f"Current version: {current}")
        if status != "ok":
            print("Update check unavailable (offline or no published release).")
            return 0
        print(f"Latest version : {latest}")
        if check.get("update_available"):
            print(f"Update available! Run `{check.get('update_command', 'hub update')}`.")
            if check.get("release_url"):
                print(f"Release notes  : {check['release_url']}")
        else:
            print("You are up to date.")
        return 0

    if args.dry_run:
        print(f"Dry run ({result.get('install_mode')}):")
        for cmd in result.get("commands") or []:
            print(f"  would run: {' '.join(cmd)}")
        for step in result.get("planned_sync") or []:
            print(f"  would sync: {step}")
        return 0

    if not result.get("ok"):
        print(f"Update failed: {result.get('error', 'unknown error')}", file=sys.stderr)
        return 1

    if result.get("action") == "up_to_date":
        latest_display = f"v{str(latest).lstrip('vV')}" if latest else "unknown"
        print(f"Already up to date (installed: {current}, latest release: {latest_display}).")
        return 0

    print(f"Updated Partispanya ({result.get('install_mode')}).")
    if latest:
        print(f"  Version: {current} -> {latest}")
    commit_before = result.get("commit_before")
    commit_after = result.get("commit_after")
    if commit_before or commit_after:
        print(f"  Commit: {commit_before or 'unknown'} -> {commit_after or 'unknown'}")
    post_sync = result.get("post_sync")
    if isinstance(post_sync, dict):
        agents = post_sync.get("installed_agents") or []
        print(f"  Synced agents: {', '.join(agents) if agents else 'none'}")
        skills = sorted((post_sync.get("skills") or {}).keys())
        if skills:
            print(f"  Synced skills: {', '.join(skills)}")
        if post_sync.get("manifest_upgrade"):
            print("  Project manifest upgraded.")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    adapters_dir = _repo_adapters_dir()
    codex_dir = Path.home() / ".codex" / "hooks"
    codex_files = ["codex-pre-cmd.mjs", "guard-rules.mjs"]
    ag_template = adapters_dir / "antigravity" / "token_guard.py"

    report = run_doctor(project_root=root)
    report["adapters_dir"] = str(adapters_dir)
    report["antigravity_template_ready"] = ag_template.is_file()
    cached_update = read_cached_update()
    if cached_update is not None:
        report["update"] = cached_update

    if args.install:
        sync_result = apply_sync(include_agents=["codex"])
        report["doctor_install_sync"] = sync_result
        if not args.json:
            print(f"Synced Codex configuration via sync_manager (sync_id={sync_result.get('sync_id')})")
            print(f"Antigravity template ready at: {ag_template} (apply manually per hooks.md)")

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    print("agent-hub Doctor")
    print("-" * 56)
    print(f"  {'python':20s}: {report['python']}")
    print(f"  {'hub_home':20s}: {report['hub_home']}")
    print(f"  {'project_tier':20s}: {report['project_tier']}")
    print(f"  {'project_manifest':20s}: {report['project_manifest'] or 'not initialized (run `hub init`)'}")
    gh = report["graphify_health"]
    print(
        f"  {'graphify_health':20s}: {gh['status']} "
        f"(nodes={gh['node_count']}, edges={gh['edge_count']}, stale={gh['stale']})"
    )
    ch = report.get("context_hygiene") or {}
    if ch:
        warn_count = len(ch.get("warnings") or [])
        print(
            f"  {'context_hygiene':20s}: {ch.get('status', 'OK')} "
            f"(checked={ch.get('checked_files', 0)}, warnings={warn_count})"
        )
        for item in ch.get("warnings") or []:
            print(f"    - {item['path']}: {item['lines']}/{item['limit']} lines — {item['hint']}")
    timings = report.get("timings_ms") or {}
    slowest = report.get("slowest_step") or {}
    if timings:
        print(
            f"  {'diagnostics_time':20s}: {timings.get('total', 0.0)} ms "
            f"(slowest: {slowest.get('name', 'none')} {slowest.get('duration_ms', 0.0)} ms)"
        )

    print("\nBinaries:")
    for name, info in report["binaries"].items():
        extra = f" [{info['variant']}]" if "variant" in info else ""
        ver = f" {info['version']}" if info.get("version") else ""
        hint = f" — {info['hint']}" if info.get("hint") else ""
        print(f"  {name:12s}: {info['status']:11s}{extra}{ver}{hint}")

    print("\nAgent Configs:")
    for name, info in report["agents"].items():
        hint = f" — {info['hint']}" if info.get("hint") else ""
        print(f"  {name:12s}: {info['status']:11s} {info['path']}{hint}")

    print("\nCodex hook template status (read-only):")
    for fname in codex_files:
        src = adapters_dir / "codex" / fname
        dst = codex_dir / fname
        if args.diff:
            print(f"--- {fname} ---")
            print(_diff_files(src, dst))
        else:
            status = "UP TO DATE" if _diff_files(src, dst) == "[UP TO DATE]" else "DIFFERS / NOT INSTALLED"
            print(f"  {fname:28s}: {status}")

    print(f"\nAntigravity hook template: {ag_template} ({'OK' if ag_template.is_file() else 'MISSING'})")
    if cached_update and cached_update.get("update_available"):
        print(
            f"\nUpdate available: {cached_update['current_version']} -> {cached_update['latest_version']} "
            f"(run `{cached_update.get('update_command', 'hub update')}`)"
        )
    print("Note: Global ~/.codex, ~/.gemini, and AGENTS.md are never modified unless explicitly requested.")
    return 0


def _cmd_presets(args: argparse.Namespace) -> int:
    payload = {
        "tiers": {
            name: {
                "read_max_lines": preset.read_max_lines,
                "exec_max_chars": preset.exec_max_chars,
                "search_max_chars": preset.search_max_chars,
            }
            for name, preset in TIER_PRESETS.items()
        },
        "roles": DEFAULT_ROLE_MATRIX,
        "sync_profiles": {
            "default": DEFAULT_PROFILE,
            "supported": list(SUPPORTED_PROFILES),
        },
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print("agent-hub Presets")
    print("-" * 56)
    print("Tier Limits:")
    for name, preset in payload["tiers"].items():
        print(
            f"  {name:8s}: read={preset['read_max_lines']} lines, "
            f"exec={preset['exec_max_chars']} chars, search={preset['search_max_chars']} chars"
        )
    print("\nDefault Role Matrix:")
    for platform, roles in payload["roles"].items():
        parts = ", ".join(f"{role}={format_role_value(val)}" for role, val in roles.items())
        print(f"  {platform:12s}: {parts}")
    print(f"\nSync Profiles: {', '.join(SUPPORTED_PROFILES)} (default: {DEFAULT_PROFILE})")
    return 0


def _cmd_state(args: argparse.Namespace) -> int:
    state = seal_checkpoint(args.root) if args.seal else load_state(args.root)
    if args.json:
        print(json.dumps({"state": state, "state_md": render_state_md(state)}, indent=2, ensure_ascii=False))
        return 0
    print(render_state_md(state))
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    result = prepare_handoff(root=args.root, platform=args.platform)
    try:
        from agent_hub.cache_read import invalidate_on_compact

        result["cache_invalidated"] = invalidate_on_compact(
            session_id="%",
            project_root=args.root,
        )
    except Exception:
        pass
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    print(f"STATE.md sealed : {result.get('state_md_path')}")
    print(f"Platform        : {result.get('platform')}")
    print("--- Handoff Prompt ---")
    print(result.get("handoff_prompt", ""))
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    try:
        result = pause_session(root=args.root, note=getattr(args, "note", None))
    except FileNotFoundError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    print("Session paused.")
    print(f"  Branch : {result.get('git_branch') or '-'}")
    print(f"  Dirty  : {result.get('dirty_files_count', 0)} file(s)")
    print(f"  Status : {result.get('status', 'paused')}")
    if result.get("pause_note"):
        print(f"  Note   : {result['pause_note']}")
    print("STATE.md updated — safe to switch to a new chat.")
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    include_agents = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else None

    if args.rollback is not None:
        sync_id = args.rollback if args.rollback != "__LATEST__" else None
        result = rollback_sync(sync_id=sync_id)
    elif args.apply:
        result = apply_sync(
            profile=args.profile,
            include_agents=include_agents,
            context_profile=getattr(args, "context_profile", None),
            auto_compact_token_limit=getattr(args, "auto_compact_tokens", None),
        )
    elif args.preview:
        result = preview_sync(
            profile=args.profile,
            include_agents=include_agents,
            context_profile=getattr(args, "context_profile", None),
            auto_compact_token_limit=getattr(args, "auto_compact_tokens", None),
        )
    else:
        result = get_sync_status(profile=args.profile)

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    from agent_hub.session_xray import build_project_report

    report = build_project_report(args.project)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    proj = report["project"]
    tel = report["telemetry"]
    roi = tel["net_roi"]
    tc = tel["tool_counts"]
    xr = report["xray"]
    hooks = report["hooks"]
    gf = report["graphify"]

    print(f"Project: {proj['root']}")
    print(
        f"  tier={proj.get('tier') or 'unknown'} | preset={proj.get('preset') or 'unknown'} "
        f"| session_start_mode={proj.get('session_start_mode') or 'unknown'} "
        f"| researcher={'yes' if proj['researcher']['defined'] else 'no'}"
    )
    print(
        f"Net ROI: status={roi.get('status')} | gross={roi.get('gross_saved_chars', 0)} "
        f"| refetch={roi.get('refetch_chars', 0)} | net={roi.get('net_saved_chars', 0)}"
    )
    print(
        f"MCP Tools ({tel['total_calls']} calls, cache_hit={tel['cache_hits']} [{tel['cache_hit_rate'] * 100:.1f}%]): "
        f"read={tc.get('hub_read', 0)} exec={tc.get('hub_exec', 0)} search={tc.get('hub_search', 0)} "
        f"project={tc.get('hub_project', 0)} raw={tc.get('hub_raw', 0)}"
    )
    cm = xr["compression_misses"]
    br = xr["burn_rate"]
    print(
        f"X-Ray: compression_misses={cm['miss_count']}/{cm['filtered_exec_count']} "
        f"| runaway_alert={br['runaway_alert']} | last_5_avg={br['last_5_avg']}"
    )
    dec = hooks["decisions"]
    top_rules = ", ".join(f"{r['rule']}({r['count']})" for r in hooks["top_rules"]) or "none"
    dur_str = (
        f"p50={hooks['duration_ms_p50']}ms max={hooks['duration_ms_max']}ms"
        if hooks["duration_ms_p50"] is not None
        else "n/a"
    )
    print(
        f"Hooks ({hooks['matched_events']}/{hooks['total_events_global']} matched): "
        f"allow={dec.get('allow', 0)} deny={dec.get('deny', 0)} overwrite={dec.get('overwrite', 0)} "
        f"| dur={dur_str} | last_stop_test={hooks['latest_stop_test_status'] or 'unknown'}"
    )
    print(f"  top_rules: {top_rules}")
    print(
        f"Graphify: {gf.get('status')} | nodes={gf.get('node_count', 0)} edges={gf.get('edge_count', 0)} "
        f"| stale={gf.get('stale')} | newest_src_file={gf.get('newest_src_file') or 'none'}"
    )
    return 0


def _launch_ui_background(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> tuple[int, str, str]:
    """Spawn `hub ui` detached in the background and optionally open the browser."""
    url = f"http://{host}:{port}/"
    cmd = [
        sys.executable,
        "-m",
        "agent_hub.cli",
        "ui",
        "--host",
        host,
        "--port",
        str(port),
    ]
    popen_kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
    if open_browser:
        webbrowser.open(url)
    stop_cmd = f"Stop-Process -Id {proc.pid}" if os.name == "nt" else f"kill {proc.pid}"
    return proc.pid, url, stop_cmd


def _parse_agent_list(raw: str) -> list[str]:
    selected: list[str] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in SUPPORTED_AGENTS:
            valid = ", ".join(SUPPORTED_AGENTS)
            raise ValueError(f"Unsupported agent {name!r}; expected one of: {valid}")
        if name not in selected:
            selected.append(name)
    return selected


def _cmd_setup(args: argparse.Namespace) -> int:
    from agent_hub.skill_loader import (
        PLATFORM_SKILL_RELATIVE_DIRS,
        install_orchestration_skill,
    )

    as_json = bool(getattr(args, "json", False))
    non_interactive = bool(getattr(args, "yes", False)) or as_json
    interactive = not non_interactive
    clear_enabled = interactive and not bool(getattr(args, "no_clear", False))
    no_skill = bool(getattr(args, "no_skill", False))
    no_ui = bool(getattr(args, "no_ui", False))
    cli_lang = getattr(args, "lang", None)
    if cli_lang:
        set_language(cli_lang)
    lang = get_effective_language()

    # Step 1: Install mode
    mode_choices = list(INSTALL_MODES)
    mode_descriptions: dict[str, str] = {
        "global_prompt": _msg(
            lang,
            "ask once before enabling in a new repo [Recommended]",
            "yeni bir repoda etkinleştirmeden önce bir kez sor [Önerilen]",
        ),
        "project_only": _msg(
            lang,
            "only active in repos where you run `hub init`",
            "yalnızca `hub init` çalıştırılan repolarda aktif",
        ),
        "global_local_only": _msg(
            lang,
            "private on your machine — never pushed to teammates",
            "yalnızca senin makinende özel — ekip arkadaşlarına push edilmez",
        ),
        "global_shared": _msg(
            lang,
            "shared with your team via tracked `.agent-hub/` files",
            "izlenen `.agent-hub/` dosyaları ile ekiple paylaşılır",
        ),
    }
    mode_map = {str(idx): name for idx, name in enumerate(mode_choices, start=1)}
    mode_map.update({name: name for name in mode_choices})

    selected_mode: str = args.mode or mode_choices[0]
    if interactive and not args.mode:
        _clear_screen(clear_enabled)
        print("\nPartispanya Setup  [1/4]\n")
        print(
            _msg(
                lang,
                "Where should Partispanya be enabled?\n",
                "Partispanya nerede etkinleştirilsin?\n",
            )
        )
        for idx, name in enumerate(mode_choices, start=1):
            desc = mode_descriptions.get(name, "")
            print(f"  {idx}. {name} — {desc}")

        def _validate_mode(raw: str) -> tuple[bool, Any, str]:
            val = raw.strip().lower()
            if not val:
                return True, mode_choices[0], ""
            if val in mode_map:
                return True, mode_map[val], ""
            return (
                False,
                None,
                _msg(
                    lang,
                    f"Unrecognized choice {raw.strip()!r}; enter 1-{len(mode_choices)} or a mode name.",
                    f"Geçersiz seçim {raw.strip()!r}; 1-{len(mode_choices)} veya bir mod adı girin.",
                ),
            )

        ok, selected_mode = _prompt_choice(
            _msg(
                lang,
                f"\nChoice [1-{len(mode_choices)}, Enter=1] > ",
                f"\nSeçim [1-{len(mode_choices)}, Enter=1] > ",
            ),
            _validate_mode,
            default_value=mode_choices[0],
            fallback_label=mode_choices[0],
        )
        if not ok:
            print(_msg(lang, "\nSetup cancelled.", "\nKurulum iptal edildi."))
            return 130

    # Step 2: Detect available agents
    initial_doctor = run_doctor()
    agent_order = ("codex", "claude", "antigravity", "opencode")
    agent_index_map = {str(idx): name for idx, name in enumerate(agent_order, start=1)}
    agent_probes = initial_doctor.get("agents", {}) if isinstance(initial_doctor, dict) else {}
    detected_agents = [
        name for name in agent_order if str(agent_probes.get(name, {}).get("status", "")).upper() == "AVAILABLE"
    ]

    selected_agents: list[str]
    if args.agents is not None:
        try:
            selected_agents = _parse_agent_list(args.agents)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    else:
        selected_agents = list(detected_agents)
        if interactive:
            _clear_screen(clear_enabled)
            print("\nPartispanya Setup  [2/4]\n")
            print(
                _msg(
                    lang,
                    "Which AI coding agents should be configured?\n",
                    "Hangi AI coding ajanları yapılandırılsın?\n",
                )
            )
            for idx, name in enumerate(agent_order, start=1):
                st = str(agent_probes.get(name, {}).get("status", "UNAVAILABLE")).upper()
                label = (
                    _msg(lang, "detected", "algılandı")
                    if st == "AVAILABLE"
                    else _msg(lang, "not found", "bulunamadı")
                )
                print(f"  {idx}. {name} ({label})")
            if detected_agents:
                prompt_text = _msg(
                    lang,
                    f"\nChoice [comma-separated, Enter={','.join(detected_agents)}] > ",
                    f"\nSeçim [virgülle ayrılmış, Enter={','.join(detected_agents)}] > ",
                )
            else:
                prompt_text = _msg(
                    lang,
                    "\nNo agents detected automatically — Choice (comma-separated e.g. codex,claude or Enter for none) > ",
                    "\nOtomatik ajan algılanmadı — Seçim (virgülle örn. codex,claude veya boş bırakmak için Enter) > ",
                )

            def _validate_agents(raw: str) -> tuple[bool, Any, str]:
                val = raw.strip()
                if not val:
                    return True, list(detected_agents), ""
                mapped_parts = [agent_index_map.get(p.strip(), p.strip()) for p in val.split(",")]
                try:
                    return True, _parse_agent_list(",".join(mapped_parts)), ""
                except ValueError as exc:
                    return False, None, str(exc)

            ok, selected_agents = _prompt_choice(
                prompt_text,
                _validate_agents,
                default_value=list(detected_agents),
                fallback_label=",".join(detected_agents) if detected_agents else "none",
            )
            if not ok:
                print(_msg(lang, "\nSetup cancelled.", "\nKurulum iptal edildi."))
                return 130

    # Step 3: Sync profile & orchestration skill
    selected_profile: str = args.profile or DEFAULT_PROFILE
    if interactive and args.profile is None:
        _clear_screen(clear_enabled)
        print("\nPartispanya Setup  [3/4]\n")
        print(_msg(lang, "Choose sync profile:\n", "Sync profilini seçin:\n"))
        print(
            _msg(
                lang,
                "  1. safe [Recommended] — MCP tools & hooks only; leaves model/plugin settings untouched",
                "  1. safe [Önerilen] — yalnızca MCP araçları ve hook'lar; model/plugin ayarlarına dokunmaz",
            )
        )
        print(
            _msg(
                lang,
                "  2. optimized — also tunes model/plugin settings for extra token savings",
                "  2. optimized — ek token tasarrufu için model/plugin ayarlarını da optimize eder",
            )
        )

        def _validate_profile(raw: str) -> tuple[bool, Any, str]:
            val = raw.strip().lower()
            if val in {"", "1", "safe"}:
                return True, "safe", ""
            if val in {"2", "optimized"}:
                return True, "optimized", ""
            return (
                False,
                None,
                _msg(
                    lang,
                    f"Unrecognized choice {raw.strip()!r}; enter 1 (safe) or 2 (optimized).",
                    f"Geçersiz seçim {raw.strip()!r}; 1 (safe) veya 2 (optimized) girin.",
                ),
            )

        ok, selected_profile = _prompt_choice(
            _msg(
                lang,
                f"\nChoice [1-2, Enter={DEFAULT_PROFILE}] > ",
                f"\nSeçim [1-2, Enter={DEFAULT_PROFILE}] > ",
            ),
            _validate_profile,
            default_value=DEFAULT_PROFILE,
            fallback_label=DEFAULT_PROFILE,
        )
        if not ok:
            print(_msg(lang, "\nSetup cancelled.", "\nKurulum iptal edildi."))
            return 130

    should_install_skill = not no_skill
    if interactive and not no_skill:
        print(
            _msg(
                lang,
                "\nInstall multi-agent-orchestration skill for selected agents?\n",
                "\nSeçilen ajanlar için multi-agent-orchestration skill'i kurulsun mu?\n",
            )
        )
        print(_msg(lang, "  1. Yes (Enter)", "  1. Evet (Enter)"))
        print(_msg(lang, "  2. No", "  2. Hayır"))

        def _validate_setup_skill(raw: str) -> tuple[bool, Any, str]:
            val = raw.strip().lower()
            if val in {"", "1", "y", "yes", "e", "evet"}:
                return True, True, ""
            if val in {"2", "n", "no", "h", "hayir", "hayır"}:
                return True, False, ""
            return (
                False,
                None,
                _msg(
                    lang,
                    f"Unrecognized choice {raw.strip()!r}; enter 1/Y (Yes) or 2/N (No).",
                    f"Geçersiz seçim {raw.strip()!r}; 1/E (Evet) veya 2/H (Hayır) girin.",
                ),
            )

        ok, should_install_skill = _prompt_choice(
            _msg(lang, "\nChoice [1-2, Y/n, Enter=Yes] > ", "\nSeçim [1-2, E/h, Enter=Evet] > "),
            _validate_setup_skill,
            default_value=True,
            fallback_label=_msg(lang, "Yes", "Evet"),
        )
        if not ok:
            print(_msg(lang, "\nSetup cancelled.", "\nKurulum iptal edildi."))
            return 130

    # Persist global install mode only after all wizard selection prompts succeed.
    try:
        mode_cfg = set_install_mode(selected_mode)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    installed_skills: dict[str, str] = {}
    skipped_skills: list[str] = []
    if should_install_skill:
        for agent_name in selected_agents:
            if agent_name in PLATFORM_SKILL_RELATIVE_DIRS:
                installed_skills[agent_name] = str(install_orchestration_skill(agent_name))
            else:
                skipped_skills.append(agent_name)

    # Step 4: Apply sync (with .bak safety) & compact doctor summary
    if interactive:
        _clear_screen(clear_enabled)
        print("\nPartispanya Setup  [4/4]\n")
        print(
            _msg(
                lang,
                "Applying config (existing files are backed up as .bak) and checking health...\n",
                "Yapılandırma uygulanıyor (mevcut dosyalar .bak olarak yedeklenir) ve sağlık kontrolü yapılıyor...\n",
            )
        )
    sync_result = apply_sync(profile=selected_profile, include_agents=selected_agents)
    upgrade_summary = upgrade_all_projects()
    final_doctor = run_doctor()
    summary = final_doctor.get("summary", {}) if isinstance(final_doctor, dict) else {}
    health_summary = {
        "available": int(summary.get("available", 0)),
        "degraded": int(summary.get("degraded", 0)),
        "unavailable": int(summary.get("unavailable", 0)),
    }

    # Optional background UI launch (interactive only)
    ui_info: dict[str, object] | None = None
    if interactive and not no_ui:
        print("Launch Agent Hub UI in the background now?\n")
        print("  1. No (Enter)")
        print("  2. Yes")

        def _validate_ui(raw: str) -> tuple[bool, Any, str]:
            val = raw.strip().lower()
            if val in {"", "1", "n", "no", "h", "hayir", "hayır"}:
                return True, False, ""
            if val in {"2", "y", "yes", "e", "evet"}:
                return True, True, ""
            return False, None, f"Unrecognized choice {raw.strip()!r}; enter 1/N (No) or 2/Y (Yes)."

        ok, launch_ui = _prompt_choice(
            "\nChoice [1-2, y/N, Enter=No] > ",
            _validate_ui,
            default_value=False,
            fallback_label="No",
        )
        if not ok:
            applied_mode = mode_cfg.get("install_mode", selected_mode)
            agents_text = ", ".join(selected_agents) if selected_agents else "none"
            print(
                "\nUI launch skipped (interrupted). Setup changes were already applied "
                f"(mode: {applied_mode}, agents: {agents_text}, profile: {selected_profile})."
            )
            return 130
        if launch_ui:
            pid, url, stop_cmd = _launch_ui_background(host="127.0.0.1", port=8765, open_browser=True)
            ui_info = {"started": True, "pid": pid, "url": url, "stop_command": stop_cmd}
            print(f"Agent Hub UI started in background: {url} (PID: {pid})")
            print(f"Stop command: {stop_cmd}")

    telemetry_note = (
        "Telemetry: OFF by default (local dry-run). "
        "Run `hub telemetry preview` to inspect payloads or `hub telemetry on` to opt in."
    )
    if bool(getattr(args, "telemetry_opt_in", False)):
        from agent_hub.usage_telemetry import emit_event, set_telemetry_consent

        set_telemetry_consent(install_ping=True, daily_metrics=True)
        tel_res = emit_event("install")
        telemetry_note = f"Telemetry: opted in (mode={tel_res.get('mode', 'dry_run')}). Disable anytime with `hub telemetry off`."

    next_steps = [
        "Open a new agent session so your editor/CLI loads the updated MCP tools.",
        (
            f"Dashboard running at {ui_info['url']} (stop: {ui_info['stop_command']})."
            if ui_info
            else "Run `hub ui --open --background` anytime to view savings and health."
        ),
    ]

    payload: dict[str, object] = {
        "mode": mode_cfg.get("install_mode", selected_mode),
        "detected_agents": detected_agents,
        "selected_agents": selected_agents,
        "profile": selected_profile,
        "installed_skills": installed_skills,
        "skipped_skills": skipped_skills,
        "sync": sync_result,
        "upgraded_projects": upgrade_summary,
        "health": health_summary,
        "ui": ui_info or {"started": False},
        "telemetry": telemetry_note,
        "next_steps": next_steps,
    }

    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print("\nSetup complete:")
    print(f"  Mode: {payload['mode']}")
    print(f"  Agents: {', '.join(selected_agents) if selected_agents else 'none'}")
    print(f"  Profile: {selected_profile}")
    print(f"  {telemetry_note}")
    if installed_skills:
        print(f"  Skills installed: {', '.join(sorted(installed_skills))}")
    elif should_install_skill:
        print("  Skills installed: none")
    else:
        print("  Skills installed: skipped (--no-skill or declined)")
    if skipped_skills:
        print(f"  Skills skipped (unsupported target): {', '.join(skipped_skills)}")
    print(
        "  Doctor health: "
        f"available={health_summary['available']}, "
        f"degraded={health_summary['degraded']}, "
        f"unavailable={health_summary['unavailable']}"
    )
    print("\nNext steps:")
    for step in next_steps:
        print(f"  - {step}")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    url = f"http://{args.host}:{args.port}/"
    open_browser = bool(args.open and not getattr(args, "no_open", False))
    if args.background:
        pid, url, stop_cmd = _launch_ui_background(
            host=args.host,
            port=args.port,
            open_browser=open_browser,
        )
        print(f"Agent Hub UI started in background: {url} (PID: {pid})")
        print(f"Stop command: {stop_cmd}")
        return 0

    from agent_hub.ui_server import start_ui_server

    print(f"Starting Agent Hub UI at {url} (Ctrl+C to stop)")
    start_ui_server(host=args.host, port=args.port, open_browser=open_browser)
    return 0


def _cmd_worktree(args: argparse.Namespace) -> int:
    action = args.wt_action
    try:
        if action == "create":
            res = create_worktree(args.task_id, root=args.root, base_branch=args.base)
        elif action == "list":
            res = list_worktrees(root=args.root)
        elif action == "merge":
            res = merge_worktree(
                args.task_id,
                root=args.root,
                delete=bool(args.delete),
                target_branch=args.target,
            )
        elif action == "clean":
            res = clean_worktree(args.task_id, root=args.root, force=bool(args.force))
        else:
            print(f"Unknown worktree action: {action}", file=sys.stderr)
            return 2
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err, indent=2, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok", True) else 1

    if action == "create":
        print(f"Created worktree: {res['path']} (branch={res['branch']}, base={res['base']})")
    elif action == "list":
        print(f"Worktrees ({res['count']}) in {res['repo_root']}:")
        for wt in res["worktrees"]:
            dirty_txt = f"dirty({wt['changes_count']})" if wt.get("dirty") else "clean"
            print(f"  - {wt.get('branch', '?'):<24} [{dirty_txt}] {wt.get('path', '')}")
    elif action == "merge":
        if res.get("ok"):
            print(
                f"Merged {res['branch']} -> {res['target_branch']} "
                f"(commit={res.get('merge_commit', '')}, deleted={res.get('deleted', False)})"
            )
        else:
            print(f"Merge failed ({res.get('error')}): {res.get('details', '')}", file=sys.stderr)
    elif action == "clean":
        print(
            f"Clean {res['task_id']}: removed_worktree={res['removed_worktree']}, "
            f"deleted_branch={res['deleted_branch']}"
        )
        for msg in res.get("errors") or []:
            print(f"  Warning: {msg}", file=sys.stderr)
    return 0 if res.get("ok", True) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hub",
        description="Partispanya (agent-hub) CLI — token-bleed control, decision router, sync, and UI.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .agent-hub/ scaffold and auto-detect project tier.")
    p_init.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_init.add_argument(
        "--archive-bloat",
        action="store_true",
        help="Archive >200-line CLAUDE.md into .agent-hub/docs/legacy-instructions.md (never touches AGENTS.md).",
    )
    p_init.add_argument(
        "--configure",
        action="store_true",
        help="Launch the interactive 2-step platform role wizard (TTY only, skipped with --yes).",
    )
    p_init.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Non-interactive mode: skip prompts and use defaults or explicit CLI role flags.",
    )
    p_init.add_argument(
        "--platform",
        choices=["codex", "antigravity", "qwen", "claude"],
        default=None,
        help="Target platform block to update in .agent-hub/manifest.json.",
    )
    p_init.add_argument("--orchestrator", default=None, help="Orchestrator model(s), comma-separated for multi-model.")
    p_init.add_argument("--expert", default=None, help="Expert model(s), comma-separated for multi-model.")
    p_init.add_argument("--worker", default=None, help="Worker model(s), comma-separated for multi-model.")
    skill_group = p_init.add_mutually_exclusive_group()
    skill_group.add_argument(
        "--install-skill",
        action="store_true",
        help="Install bundled multi-agent-orchestration skill for the target platform.",
    )
    skill_group.add_argument(
        "--no-skill",
        action="store_true",
        help="Skip installing bundled multi-agent-orchestration skill.",
    )
    scope_group = p_init.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--local-only",
        action="store_true",
        help="Keep .agent-hub/ and related dirs local-only via .git/info/exclude (never touches .gitignore).",
    )
    scope_group.add_argument(
        "--shared",
        action="store_true",
        help="Do not add .agent-hub/ to .git/info/exclude (share config in repository).",
    )
    p_init.add_argument(
        "--upgrade",
        action="store_true",
        help="Non-destructively upgrade an existing .agent-hub/manifest.json with missing newer fields.",
    )
    p_init.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Set max parallel sub-agent workers cap (1-16) and sync .codex/config.toml.",
    )
    p_init.add_argument(
        "--no-clear",
        action="store_true",
        help="Do not clear the terminal screen between wizard steps.",
    )
    p_init.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_init.set_defaults(func=_cmd_init)

    p_limits = sub.add_parser(
        "limits",
        help="Inspect or update project tier and max parallel worker cap, syncing .codex/config.toml.",
    )
    p_limits.add_argument("--project", default=".", help="Project root directory (default: current directory).")
    p_limits.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Set user hard limit for parallel sub-agent workers (1-16).",
    )
    p_limits.add_argument(
        "--tier",
        choices=list(TIER_PRESETS.keys()),
        default=None,
        help="Set project tier override (small, medium, large).",
    )
    p_limits.add_argument(
        "--no-codex-sync",
        action="store_true",
        help="Do not create or update <project>/.codex/config.toml.",
    )
    p_limits.add_argument(
        "--local-only",
        action="store_true",
        help="Exclude .codex/config.toml via .git/info/exclude if not git-tracked.",
    )
    p_limits.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_limits.set_defaults(func=_cmd_limits)

    p_mode = sub.add_parser("mode", help="Get or set the global install mode (~/.agent-hub/global.json).")
    p_mode.add_argument(
        "mode",
        nargs="?",
        choices=list(INSTALL_MODES),
        default=None,
        help="Install mode to persist (omit to inspect current mode).",
    )
    p_mode.add_argument("--json", action="store_true", help="Output config as JSON.")
    p_mode.set_defaults(func=_cmd_mode)

    p_upgrade = sub.add_parser("upgrade", help="Non-destructively upgrade legacy .agent-hub/manifest.json files.")
    p_upgrade.add_argument("project", nargs="?", default=".", help="Project root directory (default: current directory).")
    p_upgrade.add_argument(
        "--all",
        action="store_true",
        help="Upgrade all existing projects in ~/.agent-hub/projects.json and prune deleted/temp paths.",
    )
    p_upgrade.add_argument(
        "--local-only",
        action="store_true",
        help="Ensure local-only entries exist in .git/info/exclude (never touches .gitignore).",
    )
    p_upgrade.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_upgrade.set_defaults(func=_cmd_upgrade)

    p_update = sub.add_parser("update", help="Check for updates and self-update Partispanya (git checkout or pip).")
    p_update.add_argument("--check", action="store_true", help="Only check for newer releases without updating.")
    p_update.add_argument("--dry-run", action="store_true", help="Show planned update commands without executing them.")
    p_update.add_argument("--no-sync", action="store_true", help="Skip post-update agent config, skill, and manifest sync.")
    p_update.add_argument("--force", action="store_true", help="Force update even if installed version is equal to or newer than the latest release.")
    p_update.add_argument("--root", default=".", help="Project root for optional manifest upgrade (default: current directory).")
    p_update.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_update.set_defaults(func=_cmd_update)

    p_ignore = sub.add_parser("ignore", help="Add or remove a project from global ignored_projects.")
    p_ignore.add_argument("project", nargs="?", default=".", help="Project root directory (default: current directory).")
    p_ignore.add_argument("--remove", action="store_true", help="Remove project from ignored_projects.")
    p_ignore.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_ignore.set_defaults(func=_cmd_ignore)

    p_stats = sub.add_parser("stats", help="Show token savings and hook telemetry summary.")
    p_stats.add_argument("--json", action="store_true", help="Output summary as JSON.")
    p_stats.set_defaults(func=_cmd_stats)

    p_report = sub.add_parser("report", help="Show project-level Net ROI, MCP usage, X-Ray, hooks, and Graphify report.")
    p_report.add_argument("-p", "--project", default=".", help="Target project root directory (default: current directory).")
    p_report.add_argument("--json", action="store_true", help="Output report as JSON.")
    p_report.set_defaults(func=_cmd_report)

    p_doc = sub.add_parser("doctor", help="Diagnose binaries, telemetry logs, and hook adapter templates.")
    p_doc.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_doc.add_argument("--diff", action="store_true", help="Show unified diff between adapter templates and ~/.codex/hooks/.")
    p_doc.add_argument("--install", action="store_true", help="Explicitly copy Codex hook templates into ~/.codex/hooks/.")
    p_doc.add_argument("--json", action="store_true", help="Output diagnostics as JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    p_presets = sub.add_parser("presets", help="Show tier limits, role matrix presets, and sync profiles.")
    p_presets.add_argument("--json", action="store_true", help="Output presets as JSON.")
    p_presets.set_defaults(func=_cmd_presets)

    p_state = sub.add_parser("state", help="Show or git-seal the hybrid .agent-hub/STATE.md ledger.")
    p_state.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_state.add_argument("--seal", action="store_true", help="Run zero-token git/telemetry checkpoint seal before printing.")
    p_state.add_argument("--json", action="store_true", help="Output state JSON and rendered markdown.")
    p_state.set_defaults(func=_cmd_state)

    p_handoff = sub.add_parser("handoff", help="Seal STATE.md with git status/diff and prepare clean handoff for next chat.")
    p_handoff.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_handoff.add_argument("--platform", choices=["codex", "antigravity", "qwen"], default="codex", help="Target platform.")
    p_handoff.add_argument("--json", action="store_true", help="Output handoff payload as JSON.")
    p_handoff.set_defaults(func=_cmd_handoff)

    p_pause = sub.add_parser("pause", help="Mark active task as paused, optionally save a note, and seal STATE.md.")
    p_pause.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_pause.add_argument("--note", default=None, help="Optional pause note to persist in state.json and STATE.md.")
    p_pause.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_pause.set_defaults(func=_cmd_pause)

    p_sync = sub.add_parser("sync", help="Safely preview, apply (with .bak backups), or rollback agent configs.")
    sync_mode = p_sync.add_mutually_exclusive_group()
    sync_mode.add_argument("--status", action="store_true", help="Show live sync health (default, read-only).")
    sync_mode.add_argument("--preview", action="store_true", help="Show unified diffs without modifying files.")
    sync_mode.add_argument("--apply", action="store_true", help="Create .bak snapshot and apply agent configs.")
    sync_mode.add_argument(
        "--rollback",
        nargs="?",
        const="__LATEST__",
        default=None,
        help="Restore latest or specified sync_id backup byte-for-byte.",
    )
    p_sync.add_argument("--profile", choices=list(SUPPORTED_PROFILES), default=DEFAULT_PROFILE, help="Config profile.")
    p_sync.add_argument(
        "--context-profile",
        choices=["economy", "balanced", "extended", "custom"],
        default=None,
        help="Native auto-compaction profile (economy=64K, balanced=120K, extended=240K, custom).",
    )
    p_sync.add_argument(
        "--auto-compact-tokens",
        type=int,
        default=None,
        help="Custom native auto-compaction token limit (overrides --context-profile target).",
    )
    p_sync.add_argument("--agents", default=None, help="Comma-separated agent list (codex,antigravity,opencode).")
    p_sync.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_sync.set_defaults(func=_cmd_sync)

    p_ui = sub.add_parser("ui", help="Start the local lightweight Agent Hub dashboard server.")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_ui.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    p_ui.add_argument("--open", action="store_true", help="Open browser automatically.")
    p_ui.add_argument("--no-open", action="store_true", help="Do not open browser automatically.")
    p_ui.add_argument("-b", "--background", action="store_true", help="Run detached in the background and print PID/stop command.")
    p_ui.set_defaults(func=_cmd_ui)

    p_setup = sub.add_parser("setup", help="Interactive setup wizard for global mode, agents, sync, skill, and UI.")
    p_setup.add_argument("-y", "--yes", action="store_true", help="Run non-interactively using defaults or provided flags.")
    p_setup.add_argument("--mode", choices=list(INSTALL_MODES), default=None, help="Global install mode.")
    p_setup.add_argument("--agents", default=None, help="Comma-separated target agents (codex,claude,antigravity,opencode).")
    p_setup.add_argument("--profile", choices=list(SUPPORTED_PROFILES), default=None, help="Sync profile (safe or optimized).")
    p_setup.add_argument("--no-skill", action="store_true", help="Skip installing the multi-agent-orchestration skill.")
    p_setup.add_argument("--no-ui", action="store_true", help="Skip the prompt to launch Agent Hub UI in background.")
    p_setup.add_argument("--no-clear", action="store_true", help="Do not clear the terminal screen between wizard steps.")
    p_setup.add_argument("--lang", choices=list(VALID_LANGUAGE_SETTINGS), default=None, help="Set UI/CLI language preference (auto, en, or tr).")
    p_setup.add_argument("--telemetry-opt-in", action="store_true", help="Opt in to anonymous install/daily usage stats (dry-run until endpoint is configured).")
    p_setup.add_argument("--json", action="store_true", help="Output result as JSON (implies non-interactive).")
    p_setup.set_defaults(func=_cmd_setup)

    p_wt = sub.add_parser("worktree", help="Manage isolated git worktrees for parallel Workers.")
    wt_sub = p_wt.add_subparsers(dest="wt_action", required=True)

    p_wt_create = wt_sub.add_parser("create", help="Create .worktrees/<task-id> on branch wt/<task-id>.")
    p_wt_create.add_argument("task_id", help="Short task identifier (e.g. t7-api).")
    p_wt_create.add_argument("--base", default=None, help="Base branch or commit (default: current branch).")
    p_wt_create.add_argument("--root", default=".", help="Repository root (default: current directory).")
    p_wt_create.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_wt_create.set_defaults(func=_cmd_worktree)

    p_wt_list = wt_sub.add_parser("list", help="List active worktrees, branches, and dirty status.")
    p_wt_list.add_argument("--root", default=".", help="Repository root (default: current directory).")
    p_wt_list.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_wt_list.set_defaults(func=_cmd_worktree)

    p_wt_merge = wt_sub.add_parser("merge", help="Merge wt/<task-id> into target branch with --no-ff.")
    p_wt_merge.add_argument("task_id", help="Task identifier to merge.")
    p_wt_merge.add_argument("--delete", action="store_true", help="Remove worktree and branch after clean merge.")
    p_wt_merge.add_argument("--target", default=None, help="Target branch (default: current branch).")
    p_wt_merge.add_argument("--root", default=".", help="Repository root (default: current directory).")
    p_wt_merge.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_wt_merge.set_defaults(func=_cmd_worktree)

    p_wt_clean = wt_sub.add_parser("clean", help="Safely remove .worktrees/<task-id> and branch wt/<task-id>.")
    p_wt_clean.add_argument("task_id", help="Task identifier to clean.")
    p_wt_clean.add_argument("--force", action="store_true", help="Force removal even if dirty or unmerged.")
    p_wt_clean.add_argument("--root", default=".", help="Repository root (default: current directory).")
    p_wt_clean.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_wt_clean.set_defaults(func=_cmd_worktree)

    p_spill = sub.add_parser(
        "post-tool-spill",
        help="Claude PostToolUse hook: spill >4KB tool output into raw_store (fail-open).",
    )
    p_spill.set_defaults(func=_cmd_post_tool_spill)

    p_pre_compact = sub.add_parser(
        "pre-compact",
        help="PreCompact hook: invalidate read cache and emit compact STATE + recall (fail-open).",
    )
    p_pre_compact.add_argument("--root", default=None, help="Project root directory.")
    p_pre_compact.add_argument("--session-id", default=None, help="Session ID to invalidate.")
    p_pre_compact.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_pre_compact.set_defaults(func=_cmd_pre_compact)

    # --- Lessons Loop ---
    p_lessons = sub.add_parser(
        "lessons",
        help="Manage bounded Lessons Loop (inbox, <=5000-char diff-approved compaction, rollback).",
    )
    lsn_sub = p_lessons.add_subparsers(dest="lessons_action", required=True)

    p_lsn_add = lsn_sub.add_parser("add", help="Record a raw lesson candidate into lessons-inbox.jsonl.")
    p_lsn_add.add_argument("lesson", help="Concrete lesson learned (>=12 chars).")
    p_lsn_add.add_argument("--action", dest="taken_action", default="", help="What was done.")
    p_lsn_add.add_argument("--outcome", choices=["worked", "failed", "partial"], default="worked")
    p_lsn_add.add_argument("--agent", default="worker")
    p_lsn_add.add_argument("--model", default="")
    p_lsn_add.add_argument("--scope", choices=["project", "global"], default="project")
    p_lsn_add.add_argument("--paths", default=None, help="Comma-separated related file paths.")
    p_lsn_add.add_argument("--tags", default=None, help="Comma-separated tags.")
    p_lsn_add.add_argument("--evidence", default="", help="Short test/command evidence.")
    p_lsn_add.add_argument("--priority", type=int, default=2, help="Priority 1..5.")
    p_lsn_add.add_argument("--root", default=".")
    p_lsn_add.add_argument("--json", action="store_true")
    p_lsn_add.set_defaults(func=_cmd_lessons)

    p_lsn_list = lsn_sub.add_parser("list", help="Show current lessons.md and queued inbox candidates.")
    p_lsn_list.add_argument("--scope", choices=["project", "global"], default="project")
    p_lsn_list.add_argument("--root", default=".")
    p_lsn_list.add_argument("--json", action="store_true")
    p_lsn_list.set_defaults(func=_cmd_lessons)

    p_lsn_compact = lsn_sub.add_parser(
        "compact",
        help="Consolidate inbox into <=5000-char lessons.md and stage a diff for approval.",
    )
    p_lsn_compact.add_argument("--scope", choices=["project", "global"], default="project")
    p_lsn_compact.add_argument("--max-chars", type=int, default=5000)
    p_lsn_compact.add_argument("--from-file", default=None, help="Optional custom markdown file from a consolidation agent.")
    p_lsn_compact.add_argument("--root", default=".")
    p_lsn_compact.add_argument("--json", action="store_true")
    p_lsn_compact.set_defaults(func=_cmd_lessons)

    p_lsn_apply = lsn_sub.add_parser("apply", help="Approve and write the staged lessons diff (backs up previous).")
    p_lsn_apply.add_argument("--scope", choices=["project", "global"], default="project")
    p_lsn_apply.add_argument("--discard", action="store_true", help="Discard staged diff without applying.")
    p_lsn_apply.add_argument("--root", default=".")
    p_lsn_apply.add_argument("--json", action="store_true")
    p_lsn_apply.set_defaults(func=_cmd_lessons)

    p_lsn_rb = lsn_sub.add_parser("rollback", help="Restore latest snapshot from lessons-history/.")
    p_lsn_rb.add_argument("--snapshot", default=None)
    p_lsn_rb.add_argument("--scope", choices=["project", "global"], default="project")
    p_lsn_rb.add_argument("--root", default=".")
    p_lsn_rb.add_argument("--json", action="store_true")
    p_lsn_rb.set_defaults(func=_cmd_lessons)

    p_lsn_prompt = lsn_sub.add_parser("prompt", help="Print a ready-to-run prompt for a weekly consolidation agent.")
    p_lsn_prompt.add_argument("--scope", choices=["project", "global"], default="project")
    p_lsn_prompt.add_argument("--root", default=".")
    p_lsn_prompt.set_defaults(func=_cmd_lessons)

    p_lsn_sched = lsn_sub.add_parser("schedule", help="Print weekly Task Scheduler / cron commands.")
    p_lsn_sched.add_argument("--day", default="SUN")
    p_lsn_sched.add_argument("--time", default="21:00")
    p_lsn_sched.add_argument("--root", default=".")
    p_lsn_sched.add_argument("--json", action="store_true")
    p_lsn_sched.set_defaults(func=_cmd_lessons)

    # --- Diagnostic Support Bundle (.zip) ---
    p_bundle = sub.add_parser(
        "bundle",
        help="Create a redacted diagnostic .zip bundle safe for Discord or GitHub Issues.",
    )
    p_bundle.add_argument("--root", default=".", help="Project root directory.")
    p_bundle.add_argument("-o", "--output", default=None, help="Output .zip path or directory.")
    p_bundle.add_argument("--max-lines", type=int, default=200, help="Max tail lines per log file.")
    p_bundle.add_argument("--json", action="store_true")
    p_bundle.set_defaults(func=_cmd_bundle)

    # --- Experimental SQLite Task Board (large / massive tiers) ---
    p_task = sub.add_parser(
        "task",
        help="Experimental SQLite WAL Task Board for large/massive projects (opt-in SMAT pilot).",
    )
    task_sub = p_task.add_subparsers(dest="task_action", required=True)

    p_t_en = task_sub.add_parser("enable", help="Enable experimental task board (large/massive tiers only).")
    p_t_en.add_argument("--max-workers", type=int, default=None)
    p_t_en.add_argument("--max-turns", type=int, default=100)
    p_t_en.add_argument("--root", default=".")
    p_t_en.add_argument("--json", action="store_true")
    p_t_en.set_defaults(func=_cmd_task)

    p_t_dis = task_sub.add_parser("disable", help="Disable experimental task board and revert to legacy mode.")
    p_t_dis.add_argument("--root", default=".")
    p_t_dis.add_argument("--json", action="store_true")
    p_t_dis.set_defaults(func=_cmd_task)

    p_t_st = task_sub.add_parser("status", help="Show experimental task board status and render TASKS.md.")
    p_t_st.add_argument("--render", action="store_true", help="Also re-render .agent-hub/TASKS.md.")
    p_t_st.add_argument("--root", default=".")
    p_t_st.add_argument("--json", action="store_true")
    p_t_st.set_defaults(func=_cmd_task)

    p_t_add = task_sub.add_parser("add", help="Add a ready task to the SQLite board.")
    p_t_add.add_argument("title", help="Task title.")
    p_t_add.add_argument("--id", dest="task_id", default=None)
    p_t_add.add_argument("--priority", type=int, default=2)
    p_t_add.add_argument("--depends-on", default=None, help="Comma-separated dependency task IDs.")
    p_t_add.add_argument("--root", default=".")
    p_t_add.add_argument("--json", action="store_true")
    p_t_add.set_defaults(func=_cmd_task)

    p_t_claim = task_sub.add_parser("claim", help="Atomically claim the next ready task.")
    p_t_claim.add_argument("--worker", required=True, help="Worker identifier.")
    p_t_claim.add_argument("--lease", type=float, default=300.0, help="Lease TTL in seconds.")
    p_t_claim.add_argument("--root", default=".")
    p_t_claim.add_argument("--json", action="store_true")
    p_t_claim.set_defaults(func=_cmd_task)

    p_t_done = task_sub.add_parser("complete", help="Complete a claimed task using its fencing lease_epoch.")
    p_t_done.add_argument("task_id")
    p_t_done.add_argument("--worker", required=True)
    p_t_done.add_argument("--epoch", type=int, required=True)
    p_t_done.add_argument("--summary", required=True)
    p_t_done.add_argument("--handoff", default="")
    p_t_done.add_argument("--root", default=".")
    p_t_done.add_argument("--json", action="store_true")
    p_t_done.set_defaults(func=_cmd_task)

    p_t_find = task_sub.add_parser("finding", help="Report a blocking_finding (auto-enqueued) or suggestion.")
    p_t_find.add_argument("title")
    p_t_find.add_argument("--kind", choices=["blocking_finding", "suggestion"], default="blocking_finding")
    p_t_find.add_argument("--task-id", default=None)
    p_t_find.add_argument("--evidence", required=True)
    p_t_find.add_argument("--by", default="worker")
    p_t_find.add_argument("--root", default=".")
    p_t_find.add_argument("--json", action="store_true")
    p_t_find.set_defaults(func=_cmd_task)

    # --- Opt-in Anonymous Telemetry (local dry-run by default) ---
    p_tel = sub.add_parser(
        "telemetry",
        help="Inspect or configure transparent opt-in telemetry (local dry-run until endpoint set).",
    )
    p_tel.add_argument(
        "tel_action",
        nargs="?",
        choices=["status", "on", "off", "preview", "emit"],
        default="status",
    )
    p_tel.add_argument("--install-only", action="store_true", help="With `on`, enable only install count ping.")
    p_tel.add_argument("--event", choices=["install", "daily_summary"], default="daily_summary")
    p_tel.add_argument("--endpoint", default=None, help="Optional collector URL override.")
    p_tel.add_argument("--root", default=".")
    p_tel.add_argument("--json", action="store_true")
    p_tel.set_defaults(func=_cmd_telemetry)

    return parser


def _format_spill_head_tail(text: str, ref_id: str, total_bytes: int) -> str:
    lines = text.splitlines()
    total_lines = len(lines)
    if total_lines >= 20:
        head = "\n".join(lines[:10])
        tail = "\n".join(lines[-10:])
        omitted = max(0, total_lines - 20)
        summary = (
            f"{head}\n"
            f"... ({omitted} lines / {total_bytes} bytes omitted; §ref:{ref_id}§) ...\n"
            f"{tail}"
        )
        if len(summary) <= 2200:
            return (
                f"{summary}\n"
                f"Use hub_raw(ref_id=\"{ref_id}\", start_line=11, end_line={max(11, total_lines - 10)}) "
                "or query=... to inspect omitted output."
            )

    head_chars = text[:600]
    tail_chars = text[-600:] if len(text) > 1200 else ""
    return (
        f"{head_chars}\n"
        f"... ({total_bytes} bytes omitted; §ref:{ref_id}§) ...\n"
        f"{tail_chars}\n"
        f"Use hub_raw(ref_id=\"{ref_id}\", start_line=1, end_line={max(1, total_lines)}) "
        "or query=... to inspect full output."
    )


def _cmd_post_tool_spill(_args: argparse.Namespace) -> int:
    """Fail-open Claude PostToolUse hook spilling >4KB payloads to raw_store."""
    try:
        raw_stdin = sys.stdin.read()
        if not raw_stdin or not raw_stdin.strip():
            print("{}")
            return 0
        payload = json.loads(raw_stdin)
        if not isinstance(payload, dict):
            print("{}")
            return 0

        raw_val = payload.get("tool_response")
        if raw_val is None:
            raw_val = payload.get("tool_output")
        if raw_val is None:
            print("{}")
            return 0

        if isinstance(raw_val, str):
            text = raw_val
        elif isinstance(raw_val, (dict, list)):
            text = json.dumps(raw_val, ensure_ascii=False, indent=2)
        else:
            text = str(raw_val)

        byte_len = len(text.encode("utf-8", errors="replace"))
        if byte_len <= 4096 or "§ref:" in text:
            print("{}")
            return 0

        from agent_hub.config import resolve_project_root
        from agent_hub.exec_filter import redact_secrets
        from agent_hub.raw_store import save_raw

        tool_name = str(payload.get("tool_name") or "post_tool").strip() or "post_tool"
        session_id = payload.get("session_id")
        cwd_val = payload.get("cwd")
        proj_root: Path | None = None
        if isinstance(cwd_val, str) and cwd_val.strip():
            explicit = Path(cwd_val).expanduser().resolve()
            resolved = resolve_project_root(explicit)
            cwd_now = Path.cwd().resolve()
            proj_root = explicit if resolved == cwd_now and explicit != cwd_now else resolved

        redacted = redact_secrets(text)
        ref_id = save_raw(
            redacted,
            prefix=f"post_{tool_name.lower()}",
            session_id=str(session_id) if session_id is not None else None,
            project_root=proj_root,
        )
        compact = _format_spill_head_tail(redacted, ref_id=ref_id, total_bytes=byte_len)
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": compact,
            }
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


def _bound_utf8_text(text: str, max_bytes: int = 2048) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    trimmed = encoded[: max_bytes - 3].decode("utf-8", errors="ignore")
    return trimmed + "..."


def _cmd_pre_compact(args: argparse.Namespace) -> int:
    """Fail-open PreCompact hook: invalidate session read cache and print <=2KB STATE + recall."""
    try:
        stdin_payload: dict[str, object] = {}
        try:
            if not sys.stdin.isatty():
                raw_in = sys.stdin.read()
                if raw_in and raw_in.strip():
                    parsed = json.loads(raw_in)
                    if isinstance(parsed, dict):
                        stdin_payload = parsed
        except Exception:
            stdin_payload = {}

        cli_root = getattr(args, "root", None)
        cli_sid = getattr(args, "session_id", None)

        raw_cwd = cli_root or stdin_payload.get("cwd")
        raw_sid = cli_sid if cli_sid is not None else stdin_payload.get("session_id")
        session_id = str(raw_sid).strip() if raw_sid is not None and str(raw_sid).strip() else None

        from agent_hub.config import resolve_project_root
        from agent_hub.cache_read import invalidate_on_compact
        from agent_hub.handoff import build_compaction_recall
        from agent_hub.state_manager import get_state_md_path

        if isinstance(raw_cwd, str) and raw_cwd.strip():
            explicit = Path(raw_cwd).expanduser().resolve()
            resolved = resolve_project_root(explicit)
            cwd_now = Path.cwd().resolve()
            proj_root = explicit if resolved == cwd_now and explicit != cwd_now else resolved
        else:
            proj_root = resolve_project_root(None)

        invalidated = 0
        try:
            invalidated = invalidate_on_compact(
                session_id=(session_id or "%"),
                project_root=proj_root,
            )
        except Exception:
            invalidated = 0

        recall = build_compaction_recall(proj_root, session_id=session_id, max_chars=1200)
        recall_text = str(recall.get("text") or "")

        state_path = get_state_md_path(proj_root)
        if state_path.is_file():
            state_raw = state_path.read_text(encoding="utf-8", errors="replace").strip()
        else:
            state_raw = render_state_md(load_state(proj_root)).strip()

        if getattr(args, "json", False):
            out = {
                "ok": True,
                "project_root": str(proj_root),
                "session_id": session_id,
                "invalidated": invalidated,
                "compaction_recall": recall,
                "state_excerpt": _bound_utf8_text(state_raw, max_bytes=500),
            }
            serialized = json.dumps(out, ensure_ascii=False)
            if len(serialized.encode("utf-8", errors="replace")) > 2048:
                out["state_excerpt"] = ""
                serialized = json.dumps(out, ensure_ascii=False)
            print(_bound_utf8_text(serialized, max_bytes=2048))
            return 0

        recall_bytes = len(recall_text.encode("utf-8", errors="replace"))
        state_budget = max(0, 2048 - recall_bytes - 2)
        state_part = _bound_utf8_text(state_raw, max_bytes=state_budget) if state_budget > 32 else ""
        combined = f"{state_part}\n{recall_text}".strip() if state_part else recall_text
        print(_bound_utf8_text(combined, max_bytes=2048))
        return 0
    except Exception:
        if getattr(args, "json", False):
            print("{}")
        return 0


def _cmd_lessons(args: argparse.Namespace) -> int:
    from agent_hub.lessons import (
        add_lesson_candidate,
        apply_staged_compaction,
        build_consolidation_prompt,
        check_consolidation_due,
        get_schedule_commands,
        list_lessons_inbox,
        prepare_compaction,
        read_lessons_md,
        rollback_lessons,
    )

    action = args.lessons_action
    root = getattr(args, "root", ".")
    scope = getattr(args, "scope", "project")
    as_json = bool(getattr(args, "json", False))

    if action == "add":
        res = add_lesson_candidate(
            root,
            lesson=args.lesson,
            action=args.taken_action,
            outcome=args.outcome,
            agent=args.agent,
            model=args.model,
            scope=scope,
            paths=args.paths,
            tags=args.tags,
            evidence=args.evidence,
            priority=args.priority,
        )
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Queued lesson {res['record']['id']} in {res['inbox_path']}")
        return 0

    if action == "list":
        md = read_lessons_md(root, scope=scope)
        inbox = list_lessons_inbox(root, scope=scope)
        due = check_consolidation_due(root, scope=scope)
        payload = {"lessons": md, "inbox_count": len(inbox), "inbox": inbox, "consolidation_due": due}
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"lessons.md: {md['chars']}/{md['max_chars']} chars ({len(md['entries'])} entries)")
            print(f"inbox pending: {len(inbox)} | consolidation_due: {due['due']}")
            if md["text"]:
                print("\n" + md["text"])
        return 0

    if action == "compact":
        custom = None
        if args.from_file:
            custom = Path(args.from_file).read_text(encoding="utf-8", errors="replace")
        res = prepare_compaction(root, scope=scope, max_chars=args.max_chars, custom_content=custom)
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(
                f"Staged compaction: {res['current_chars']} -> {res['proposed_chars']}/{res['max_chars']} chars "
                f"(+{len(res['added'])} added, ~{len(res['merged'])} merged, -{len(res['evicted'])} evicted)"
            )
            print("\n" + res["diff"])
            print("\nReview diff above, then run `hub lessons apply` to commit (or `hub lessons apply --discard`).")
        return 0

    if action == "apply":
        res = apply_staged_compaction(root, scope=scope, approve=not bool(args.discard))
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif not res.get("ok"):
            print(f"Error: {res.get('error')}", file=sys.stderr)
            return 1
        elif res.get("discarded"):
            print("Discarded staged lessons compaction.")
        else:
            print(f"Applied lessons.md ({res['chars']}/{res['max_chars']} chars). Backup: {res['backup_path']}")
        return 0

    if action == "rollback":
        res = rollback_lessons(root, scope=scope, snapshot=args.snapshot)
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif not res.get("ok"):
            print(f"Error: {res.get('error')}", file=sys.stderr)
            return 1
        else:
            print(f"Restored lessons.md from {res['restored_from']}")
        return 0

    if action == "prompt":
        print(build_consolidation_prompt(root, scope=scope))
        return 0

    if action == "schedule":
        cmds = get_schedule_commands(root, day=args.day, time_hhmm=args.time)
        if as_json:
            print(json.dumps(cmds, indent=2, ensure_ascii=False))
        else:
            print("Windows Task Scheduler:\n  " + cmds["windows_schtasks"])
            print("\nLinux/macOS cron:\n  " + cmds["posix_cron"])
            print("\nNote: " + cmds["note"])
        return 0

    return 2


def _cmd_bundle(args: argparse.Namespace) -> int:
    from agent_hub.support_bundle import create_support_bundle

    res = create_support_bundle(
        project_root=args.root,
        output_path=args.output,
        max_log_lines=args.max_lines,
    )
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(f"Created redacted support bundle: {res['bundle_path']} ({res['size_bytes']} bytes)")
        print("Safe to share on Discord or GitHub Issues (secrets, home paths, and raw code/transcripts stripped).")
    return 0


def _cmd_task(args: argparse.Namespace) -> int:
    from agent_hub.task_board import (
        claim_next_task,
        complete_task,
        create_task,
        get_board_status,
        render_tasks_md_from_board,
        report_finding,
        set_experimental_board_enabled,
    )

    action = args.task_action
    root = args.root
    as_json = bool(getattr(args, "json", False))

    try:
        if action == "enable":
            res = set_experimental_board_enabled(
                root, True, max_workers=args.max_workers, max_turns=args.max_turns
            )
        elif action == "disable":
            res = set_experimental_board_enabled(root, False)
        elif action == "status":
            res = get_board_status(root)
            if args.render and res.get("initialized"):
                res["tasks_md"] = str(render_tasks_md_from_board(root))
        elif action == "add":
            deps = [d.strip() for d in (args.depends_on or "").split(",") if d.strip()]
            res = create_task(root, title=args.title, task_id=args.task_id, priority=args.priority, depends_on=deps)
        elif action == "claim":
            res = claim_next_task(root, worker_id=args.worker, lease_seconds=args.lease)
        elif action == "complete":
            res = complete_task(
                root,
                task_id=args.task_id,
                worker_id=args.worker,
                lease_epoch=args.epoch,
                result_summary=args.summary,
                handoff_note=args.handoff,
            )
        elif action == "finding":
            res = report_finding(
                root,
                task_id=args.task_id,
                kind=args.kind,
                title=args.title,
                evidence=args.evidence,
                created_by=args.by,
            )
        else:
            return 2
    except ValueError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    if as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_telemetry(args: argparse.Namespace) -> int:
    from agent_hub.usage_telemetry import (
        emit_event,
        get_telemetry_status,
        set_telemetry_consent,
    )

    action = args.tel_action
    as_json = bool(getattr(args, "json", False))

    if action == "on":
        cfg = set_telemetry_consent(
            install_ping=True,
            daily_metrics=not bool(args.install_only),
            endpoint=args.endpoint,
        )
        res: dict[str, Any] = {"ok": True, "config": cfg, "mode": "live" if cfg.get("endpoint") else "dry_run"}
    elif action == "off":
        cfg = set_telemetry_consent(install_ping=False, daily_metrics=False)
        res = {"ok": True, "config": cfg, "mode": "disabled"}
    elif action == "emit":
        res = emit_event(args.event, project_root=args.root)
    elif action == "preview":
        st = get_telemetry_status(project_root=args.root)
        res = {
            "mode": st["mode"],
            "env_opted_out": st["env_opted_out"],
            "preview_install": st["preview_install"],
            "preview_daily": st["preview_daily"],
        }
    else:
        res = get_telemetry_status(project_root=args.root)

    if as_json or action in {"preview", "emit"}:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
