"""P1.0 + S1 presets, role definitions, model freedom, and bounded agent tuning."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from agent_hub.config import MANIFEST_FILENAME, PROJECT_HUB_DIR

DEFAULT_PRESET = "balanced"
DEFAULT_CONTEXT_PROFILE = "balanced"
DEFAULT_COMPACTION_MODE = "native_first"
VALID_AUTO_HANDOFF_POLICIES = frozenset({"off", "warn_only", "opt_in_auto"})
VALID_SESSION_START_MODES = frozenset({"passive_brief", "auto_continue"})
VALID_SELECTION_MODES = frozenset({"manual", "agent_decides"})
VALID_COMPACTION_MODES = frozenset({"native_first", "legacy_hard_block"})
RESUMABLE_TASK_STATUSES = frozenset({"in_progress", "pending", "ready"})

CONTEXT_PROFILES: dict[str, dict[str, Any]] = {
    "economy": {
        "target_tokens": 64_000,
        "description": "Low quota usage for smaller tasks (earlier auto-compaction).",
    },
    "balanced": {
        "target_tokens": 120_000,
        "description": "Default target threshold for daily coding and project development.",
    },
    "extended": {
        "target_tokens": 240_000,
        "description": "Larger auto-compaction window for big refactors and architecture work.",
    },
    "custom": {
        "target_tokens": 120_000,
        "description": "User-defined auto-compaction target threshold.",
    },
}

CLAUDE_MIN_AUTO_COMPACT_TOKENS = 100_000
CODEX_MIN_AUTO_COMPACT_TOKENS = 16_000


def resolve_context_profile(
    profile: str | None = None,
    *,
    custom_tokens: int | None = None,
    agent: str = "codex",
) -> dict[str, Any]:
    """Resolve target auto-compaction threshold and native config mapping for an agent."""
    raw = str(profile or DEFAULT_CONTEXT_PROFILE).strip().lower()
    if raw == "long_context":
        raw = "extended"
    if raw not in CONTEXT_PROFILES:
        raw = DEFAULT_CONTEXT_PROFILE

    base_target = CONTEXT_PROFILES[raw]["target_tokens"]
    if custom_tokens is not None and int(custom_tokens) > 0:
        requested = int(custom_tokens)
    else:
        requested = base_target

    agent_key = str(agent or "codex").strip().lower()
    if agent_key == "codex":
        effective = max(CODEX_MIN_AUTO_COMPACT_TOKENS, requested)
        return {
            "profile": raw,
            "agent": "codex",
            "requested_tokens": requested,
            "effective_tokens": effective,
            "clamped": effective != requested,
            "native_supported": True,
            "config_key": "model_auto_compact_token_limit",
            "cli_flag": f"-c model_auto_compact_token_limit={effective}",
        }
    if agent_key == "claude":
        effective = max(CLAUDE_MIN_AUTO_COMPACT_TOKENS, requested)
        k_val = max(100, round(effective / 1000))
        return {
            "profile": raw,
            "agent": "claude",
            "requested_tokens": requested,
            "effective_tokens": effective,
            "clamped": effective != requested,
            "native_supported": True,
            "env_var": "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
            "cli_flag": f"--autocompact {k_val}k",
        }
    if agent_key == "antigravity":
        return {
            "profile": raw,
            "agent": "antigravity",
            "requested_tokens": requested,
            "effective_tokens": requested,
            "clamped": False,
            "native_supported": False,
            "cli_env_var": "AGY_CLI_AUTO_COMPACT_OVERRIDE",
            "desktop_fallback": "Update .agent-hub/STATE.md and run /compact at task boundaries.",
        }
    return {
        "profile": raw,
        "agent": agent_key,
        "requested_tokens": requested,
        "effective_tokens": requested,
        "clamped": False,
        "native_supported": False,
        "fallback": "state_checkpoint_warning",
    }

PASSIVE_BRIEF_INSTRUCTION = (
    "Follow the user's current prompt first. Only resume the active task if the user asks to continue."
)

DEFAULT_USER_HARD_LIMITS: dict[str, Any] = {
    "hard_budget_usd": None,
    "max_parallel_workers_cap": 4,
    "read_only_override_always_wins": True,
    "allow_agent_tuning": True,
}

PRESETS: dict[str, dict[str, Any]] = {
    "economy": {
        "description": "Minimum token usage; tighter read/exec caps and earlier handoff checkpoints.",
        "soft_context_pct": {
            "warn": 40,
            "checkpoint": 55,
            "handoff_prepare": 65,
            "handoff_ready": 75,
        },
        "max_parallel_workers": 1,
        "read_max_lines": 80,
        "exec_max_chars": 2500,
        "auto_handoff_policy": "warn_only",
        "refetch_budget_ratio": 0.25,
        "session_start_mode": "passive_brief",
    },
    "balanced": {
        "description": "Default balance between context hygiene, throughput, and cost.",
        "soft_context_pct": {
            "warn": 50,
            "checkpoint": 65,
            "handoff_prepare": 75,
            "handoff_ready": 85,
        },
        "max_parallel_workers": 2,
        "read_max_lines": 120,
        "exec_max_chars": 4000,
        "auto_handoff_policy": "warn_only",
        "refetch_budget_ratio": 0.25,
        "session_start_mode": "passive_brief",
    },
    "performance": {
        "description": "Higher parallelism and larger read/exec windows for fast iteration.",
        "soft_context_pct": {
            "warn": 60,
            "checkpoint": 72,
            "handoff_prepare": 82,
            "handoff_ready": 90,
        },
        "max_parallel_workers": 4,
        "read_max_lines": 200,
        "exec_max_chars": 8000,
        "auto_handoff_policy": "opt_in_auto",
        "refetch_budget_ratio": 0.25,
        "session_start_mode": "passive_brief",
    },
    "long_context": {
        "description": "Optimized for extended-context sessions with higher soft thresholds.",
        "soft_context_pct": {
            "warn": 65,
            "checkpoint": 78,
            "handoff_prepare": 86,
            "handoff_ready": 93,
        },
        "max_parallel_workers": 2,
        "read_max_lines": 300,
        "exec_max_chars": 12000,
        "auto_handoff_policy": "off",
        "refetch_budget_ratio": 0.25,
        "session_start_mode": "passive_brief",
    },
    "custom": {
        "description": "User-defined preset; starts from balanced defaults and applies manifest overrides.",
        "soft_context_pct": {
            "warn": 50,
            "checkpoint": 65,
            "handoff_prepare": 75,
            "handoff_ready": 85,
        },
        "max_parallel_workers": 2,
        "read_max_lines": 120,
        "exec_max_chars": 4000,
        "auto_handoff_policy": "warn_only",
        "refetch_budget_ratio": 0.25,
        "session_start_mode": "passive_brief",
    },
}

DEFAULT_ROLES: dict[str, dict[str, Any]] = {
    "orchestrator": {
        "can_edit_code": False,
        "can_run_tests": False,
        "can_analyze_code": True,
        "can_spawn_subagents": True,
        "can_web_search": False,
        "strict_orchestrator_lock": True,
        "read_only": False,
        "locked": True,
        "model": None,
    },
    "worker": {
        "can_edit_code": True,
        "can_run_tests": True,
        "can_analyze_code": True,
        "can_spawn_subagents": False,
        "can_web_search": False,
        "read_only": False,
        "locked": False,
        "model": None,
    },
    "expert": {
        "can_edit_code": True,
        "can_run_tests": False,
        "can_analyze_code": True,
        "can_spawn_subagents": False,
        "can_web_search": False,
        "read_only": False,
        "locked": False,
        "diagnosis_retry_threshold": 2,
        "surgical_edit_retry_threshold": 5,
        "model": None,
    },
    "researcher": {
        "optional": True,
        "can_edit_code": False,
        "can_run_tests": False,
        "can_analyze_code": True,
        "can_spawn_subagents": False,
        "can_web_search": True,
        "read_only": True,
        "locked": False,
        "auto_context": ["ARCH.md", "STATE.md", "graphify_summary"],
        "inherits_model_from": "worker",
        "model": None,
    },
}

_SOFT_SCALAR_FIELDS = frozenset(
    {
        "preset",
        "max_parallel_workers",
        "read_max_lines",
        "exec_max_chars",
        "auto_handoff_policy",
        "refetch_budget_ratio",
        "session_start_mode",
        "selection_mode",
    }
)


def _merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_manifest_raw(root: str | Path) -> dict[str, Any]:
    """Read raw `.agent-hub/manifest.json` safely, returning {} on failure."""
    path = Path(root) / PROJECT_HUB_DIR / MANIFEST_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_session_start_mode(root: str | Path) -> str:
    """Return session_start_mode from manifest.json (default 'passive_brief')."""
    manifest = load_manifest_raw(root)
    raw = str(manifest.get("session_start_mode", "")).strip().lower()
    if raw in VALID_SESSION_START_MODES:
        return raw
    policy = manifest.get("policy")
    if isinstance(policy, dict):
        pol_raw = str(policy.get("session_start_mode", "")).strip().lower()
        if pol_raw in VALID_SESSION_START_MODES:
            return pol_raw
    return "passive_brief"


def evaluate_expert_mode(
    retry_count: int,
    role_config: dict[str, Any] | None = None,
    *,
    read_only_override_always_wins: bool = True,
) -> str:
    """Determine expert operating mode for a given retry count."""
    cfg = role_config or DEFAULT_ROLES["expert"]
    diag_thr = int(cfg.get("diagnosis_retry_threshold", 2))
    edit_thr = int(cfg.get("surgical_edit_retry_threshold", 5))
    is_read_only = bool(cfg.get("read_only", False))
    if retry_count >= edit_thr and not (read_only_override_always_wins and is_read_only):
        return "surgical_edit" if cfg.get("can_edit_code", True) else "read_only_diagnosis"
    if retry_count >= diag_thr:
        return "read_only_diagnosis"
    return "inactive"


def resolve_project_policy(manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve effective preset, roles, model freedom (S1), and user_hard_limits."""
    raw = manifest if isinstance(manifest, dict) else {}
    preset_name = str(raw.get("preset", DEFAULT_PRESET)).strip().lower()
    if preset_name == "extended":
        preset_name = "long_context"
    if preset_name not in PRESETS:
        preset_name = DEFAULT_PRESET
    preset = copy.deepcopy(PRESETS[preset_name])

    # Merge explicit top-level or nested overrides onto preset
    overrides = raw.get("policy") if isinstance(raw.get("policy"), dict) else {}
    for key in (
        "description",
        "max_parallel_workers",
        "read_max_lines",
        "exec_max_chars",
        "auto_handoff_policy",
        "refetch_budget_ratio",
        "session_start_mode",
    ):
        if key in overrides:
            preset[key] = copy.deepcopy(overrides[key])
        if key in raw:
            preset[key] = copy.deepcopy(raw[key])

    soft_pct = copy.deepcopy(preset["soft_context_pct"])
    if isinstance(overrides.get("soft_context_pct"), dict):
        soft_pct.update(overrides["soft_context_pct"])
    if isinstance(raw.get("soft_context_pct"), dict):
        soft_pct.update(raw["soft_context_pct"])

    # Normalize hard limits
    raw_limits = raw.get("user_hard_limits") if isinstance(raw.get("user_hard_limits"), dict) else {}
    hard_limits = _merge_dict(DEFAULT_USER_HARD_LIMITS, raw_limits)
    ro_wins = bool(hard_limits.get("read_only_override_always_wins", True))

    # Clamp max_parallel_workers against cap
    cap = hard_limits.get("max_parallel_workers_cap")
    max_workers = int(preset.get("max_parallel_workers", 2))
    if isinstance(cap, int) and cap >= 1 and max_workers > cap:
        max_workers = cap

    # Validate enums
    handoff_policy = str(preset.get("auto_handoff_policy", "warn_only")).strip().lower()
    if handoff_policy not in VALID_AUTO_HANDOFF_POLICIES:
        handoff_policy = "warn_only"

    session_start_mode = str(preset.get("session_start_mode", "passive_brief")).strip().lower()
    if session_start_mode not in VALID_SESSION_START_MODES:
        session_start_mode = "passive_brief"

    # S1 model freedom
    raw_model_policy = raw.get("model_policy") if isinstance(raw.get("model_policy"), dict) else {}
    raw_allowed = raw.get("allowed_models", raw_model_policy.get("allowed_models", []))
    allowed_models = [str(m) for m in raw_allowed if str(m).strip()] if isinstance(raw_allowed, list) else []
    selection_mode = str(
        raw.get("selection_mode", raw_model_policy.get("selection_mode", "manual"))
    ).strip().lower()
    if selection_mode not in VALID_SELECTION_MODES:
        selection_mode = "manual"

    # Roles
    raw_roles = raw.get("role_policies") if isinstance(raw.get("role_policies"), dict) else {}
    if not raw_roles and isinstance(raw.get("roles_config"), dict):
        raw_roles = raw["roles_config"]
    roles = copy.deepcopy(DEFAULT_ROLES)
    for role_name, role_override in raw_roles.items():
        if not isinstance(role_override, dict):
            continue
        if role_name in roles:
            roles[role_name] = _merge_dict(roles[role_name], role_override)
        else:
            roles[role_name] = copy.deepcopy(role_override)

    # Inherit worker model for researcher if unbound
    worker_model = roles.get("worker", {}).get("model")
    for role_cfg in roles.values():
        inherit_from = role_cfg.get("inherits_model_from")
        if inherit_from and not role_cfg.get("model"):
            parent_model = roles.get(inherit_from, {}).get("model") or worker_model
            if parent_model:
                role_cfg["model"] = parent_model

    # Enforce read_only_override_always_wins
    if ro_wins:
        for role_cfg in roles.values():
            if role_cfg.get("read_only"):
                role_cfg["can_edit_code"] = False

    return {
        "preset": preset_name,
        "description": preset["description"],
        "soft_context_pct": soft_pct,
        "max_parallel_workers": max_workers,
        "read_max_lines": int(preset.get("read_max_lines", 120)),
        "exec_max_chars": int(preset.get("exec_max_chars", 4000)),
        "auto_handoff_policy": handoff_policy,
        "refetch_budget_ratio": float(preset.get("refetch_budget_ratio", 0.25)),
        "session_start_mode": session_start_mode,
        "roles": roles,
        "allowed_models": allowed_models,
        "selection_mode": selection_mode,
        "user_hard_limits": hard_limits,
    }


def apply_agent_tuning(
    manifest: dict[str, Any],
    patch: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Apply soft agent tuning within `user_hard_limits`.

    Returns `(updated_manifest, rejected)` where each rejected entry has
    `{"field": str, "reason": str, "value": Any}`.
    """
    updated = copy.deepcopy(manifest if isinstance(manifest, dict) else {})
    rejected: list[dict[str, Any]] = []
    if not isinstance(patch, dict):
        return updated, [{"field": "<patch>", "reason": "patch must be a dict", "value": patch}]

    policy = resolve_project_policy(updated)
    hard_limits = policy["user_hard_limits"]
    ro_wins = bool(hard_limits.get("read_only_override_always_wins", True))
    allowed_models = policy["allowed_models"]
    cap = hard_limits.get("max_parallel_workers_cap")
    current_budget = hard_limits.get("hard_budget_usd")

    if not hard_limits.get("allow_agent_tuning", True):
        for k, v in patch.items():
            rejected.append({"field": k, "reason": "allow_agent_tuning is False", "value": v})
        return updated, rejected

    for key, value in patch.items():
        if key == "user_hard_limits":
            if isinstance(value, dict):
                for lk, lv in value.items():
                    if lk == "hard_budget_usd":
                        rejected.append(
                            {
                                "field": "user_hard_limits.hard_budget_usd",
                                "reason": "agent cannot modify hard_budget_usd",
                                "value": lv,
                            }
                        )
                    elif lk == "max_parallel_workers_cap":
                        if isinstance(cap, int) and (not isinstance(lv, int) or lv > cap):
                            rejected.append(
                                {
                                    "field": "user_hard_limits.max_parallel_workers_cap",
                                    "reason": f"cannot raise max_parallel_workers_cap above {cap}",
                                    "value": lv,
                                }
                            )
                        else:
                            rejected.append(
                                {
                                    "field": "user_hard_limits.max_parallel_workers_cap",
                                    "reason": "agent cannot modify user_hard_limits",
                                    "value": lv,
                                }
                            )
                    elif lk == "read_only_override_always_wins":
                        rejected.append(
                            {
                                "field": "user_hard_limits.read_only_override_always_wins",
                                "reason": "cannot relax read_only_override_always_wins",
                                "value": lv,
                            }
                        )
                    else:
                        rejected.append(
                            {
                                "field": f"user_hard_limits.{lk}",
                                "reason": "agent cannot modify user_hard_limits",
                                "value": lv,
                            }
                        )
            else:
                rejected.append({"field": key, "reason": "agent cannot modify user_hard_limits", "value": value})
            continue

        if key == "hard_budget_usd":
            if current_budget is None or not isinstance(value, (int, float)) or value > current_budget:
                rejected.append(
                    {
                        "field": key,
                        "reason": f"cannot raise hard_budget_usd (limit={current_budget})",
                        "value": value,
                    }
                )
            else:
                rejected.append(
                    {
                        "field": key,
                        "reason": "hard_budget_usd is controlled by user_hard_limits",
                        "value": value,
                    }
                )
            continue

        if key == "max_parallel_workers_cap":
            rejected.append(
                {
                    "field": key,
                    "reason": "cannot raise max_parallel_workers_cap",
                    "value": value,
                }
            )
            continue

        if key == "read_only_override_always_wins":
            rejected.append(
                {
                    "field": key,
                    "reason": "cannot relax read_only_override_always_wins",
                    "value": value,
                }
            )
            continue

        if key == "max_parallel_workers":
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                rejected.append({"field": key, "reason": "must be a positive int", "value": value})
            elif isinstance(cap, int) and value > cap:
                rejected.append(
                    {
                        "field": key,
                        "reason": f"exceeds user_hard_limits.max_parallel_workers_cap ({cap})",
                        "value": value,
                    }
                )
            else:
                updated[key] = value
            continue

        if key == "preset":
            norm = str(value).strip().lower()
            if norm not in PRESETS:
                rejected.append({"field": key, "reason": f"unknown preset '{value}'", "value": value})
            else:
                updated[key] = norm
            continue

        if key == "auto_handoff_policy":
            norm = str(value).strip().lower()
            if norm not in VALID_AUTO_HANDOFF_POLICIES:
                rejected.append({"field": key, "reason": "invalid auto_handoff_policy", "value": value})
            else:
                updated[key] = norm
            continue

        if key == "session_start_mode":
            norm = str(value).strip().lower()
            if norm not in VALID_SESSION_START_MODES:
                rejected.append({"field": key, "reason": "invalid session_start_mode", "value": value})
            else:
                updated[key] = norm
            continue

        if key == "selection_mode":
            norm = str(value).strip().lower()
            if norm not in VALID_SELECTION_MODES:
                rejected.append({"field": key, "reason": "invalid selection_mode", "value": value})
            else:
                updated[key] = norm
            continue

        if key == "refetch_budget_ratio":
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not (0.0 <= float(value) <= 1.0):
                rejected.append({"field": key, "reason": "must be between 0.0 and 1.0", "value": value})
            else:
                updated[key] = float(value)
            continue

        if key in ("read_max_lines", "exec_max_chars"):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                rejected.append({"field": key, "reason": "must be a positive int", "value": value})
            else:
                updated[key] = value
            continue

        if key == "soft_context_pct":
            if not isinstance(value, dict):
                rejected.append({"field": key, "reason": "must be a dict", "value": value})
            else:
                valid_pct = copy.deepcopy(updated.get("soft_context_pct", policy["soft_context_pct"]))
                for pk, pv in value.items():
                    if pk not in ("warn", "checkpoint", "handoff_prepare", "handoff_ready"):
                        rejected.append({"field": f"soft_context_pct.{pk}", "reason": "unknown threshold", "value": pv})
                    elif not isinstance(pv, (int, float)) or isinstance(pv, bool) or not (1 <= pv <= 100):
                        rejected.append({"field": f"soft_context_pct.{pk}", "reason": "must be 1..100", "value": pv})
                    else:
                        valid_pct[pk] = pv
                updated["soft_context_pct"] = valid_pct
            continue

        if key in ("roles", "role_policies"):
            if not isinstance(value, dict):
                rejected.append({"field": key, "reason": "must be a dict", "value": value})
                continue
            target_roles = updated.setdefault("role_policies", {})
            if not isinstance(target_roles, dict):
                target_roles = {}
                updated["role_policies"] = target_roles

            for role_name, role_patch in value.items():
                if not isinstance(role_patch, dict):
                    rejected.append({"field": f"roles.{role_name}", "reason": "must be a dict", "value": role_patch})
                    continue
                current_role = policy["roles"].get(role_name, {})
                if current_role.get("locked"):
                    rejected.append(
                        {
                            "field": f"roles.{role_name}",
                            "reason": f"role '{role_name}' is locked",
                            "value": role_patch,
                        }
                    )
                    continue

                applied_role = copy.deepcopy(target_roles.get(role_name, {}))
                for rk, rv in role_patch.items():
                    if rk == "locked" and rv is False and current_role.get("locked"):
                        rejected.append(
                            {
                                "field": f"roles.{role_name}.locked",
                                "reason": "cannot unlock a locked role",
                                "value": rv,
                            }
                        )
                        continue
                    if ro_wins and current_role.get("read_only") and rk == "read_only" and rv is False:
                        rejected.append(
                            {
                                "field": f"roles.{role_name}.read_only",
                                "reason": "read_only_override_always_wins prevents disabling read_only",
                                "value": rv,
                            }
                        )
                        continue
                    if ro_wins and current_role.get("read_only") and rk == "can_edit_code" and rv is True:
                        rejected.append(
                            {
                                "field": f"roles.{role_name}.can_edit_code",
                                "reason": "read_only_override_always_wins blocks code edits on read_only role",
                                "value": rv,
                            }
                        )
                        continue
                    if rk == "model" and rv is not None and allowed_models and str(rv) not in allowed_models:
                        rejected.append(
                            {
                                "field": f"roles.{role_name}.model",
                                "reason": f"model '{rv}' is not in allowed_models",
                                "value": rv,
                            }
                        )
                        continue
                    applied_role[rk] = copy.deepcopy(rv)
                if applied_role:
                    target_roles[role_name] = applied_role
            continue

        rejected.append({"field": key, "reason": "unknown or non-tunable field", "value": value})

    return updated, rejected
