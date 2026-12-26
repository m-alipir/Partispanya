"""Tests for P1.0 + S1 presets, roles, model freedom, bounded tuning, and session_start_mode."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agent_hub import presets, state_manager

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_START_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"


def _run_node_hook(cwd: Path, fake_home: Path) -> str:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    proc = subprocess.run(
        ["node", str(SESSION_START_HOOK)],
        input=json.dumps({"cwd": str(cwd)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=True,
    )
    data = json.loads(proc.stdout)
    return data["hookSpecificOutput"]["additionalContext"]


def _write_project(
    root: Path,
    *,
    manifest: dict | None = None,
    state: dict | None = None,
) -> Path:
    hub = root / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "manifest.json").write_text(json.dumps(manifest or {}), encoding="utf-8")
    if state is not None:
        (hub / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------


def test_all_presets_exist_with_required_fields() -> None:
    expected = {"economy", "balanced", "performance", "long_context", "custom"}
    assert set(presets.PRESETS.keys()) == expected
    assert presets.DEFAULT_PRESET == "balanced"

    for name, cfg in presets.PRESETS.items():
        assert isinstance(cfg["description"], str) and cfg["description"]
        pct = cfg["soft_context_pct"]
        assert set(pct.keys()) == {"warn", "checkpoint", "handoff_prepare", "handoff_ready"}
        assert pct["warn"] < pct["checkpoint"] < pct["handoff_prepare"] < pct["handoff_ready"]
        assert isinstance(cfg["max_parallel_workers"], int) and cfg["max_parallel_workers"] >= 1
        assert isinstance(cfg["read_max_lines"], int) and cfg["read_max_lines"] >= 1
        assert isinstance(cfg["exec_max_chars"], int) and cfg["exec_max_chars"] >= 1
        assert cfg["auto_handoff_policy"] in {"off", "warn_only", "opt_in_auto"}
        assert cfg["refetch_budget_ratio"] == 0.25
        assert cfg["session_start_mode"] == "passive_brief", f"{name} must default to passive_brief"


def test_resolve_project_policy_defaults_to_balanced() -> None:
    pol = presets.resolve_project_policy({})
    assert pol["preset"] == "balanced"
    assert pol["session_start_mode"] == "passive_brief"
    assert pol["refetch_budget_ratio"] == 0.25
    assert pol["selection_mode"] == "manual"
    assert pol["allowed_models"] == []


# ---------------------------------------------------------------------------
# 4 Roles & Inheritance & Read-Only
# ---------------------------------------------------------------------------


def test_default_roles_contract() -> None:
    roles = presets.DEFAULT_ROLES
    assert set(roles.keys()) == {"orchestrator", "worker", "expert", "researcher"}

    orch = roles["orchestrator"]
    assert orch["can_edit_code"] is False
    assert orch["can_run_tests"] is False
    assert orch["can_analyze_code"] is True
    assert orch["strict_orchestrator_lock"] is True
    assert orch["locked"] is True

    worker = roles["worker"]
    assert worker["can_edit_code"] is True
    assert worker["can_run_tests"] is True
    assert worker["can_spawn_subagents"] is False

    expert = roles["expert"]
    assert presets.evaluate_expert_mode(1, expert) == "inactive"
    assert presets.evaluate_expert_mode(2, expert) == "read_only_diagnosis"
    assert presets.evaluate_expert_mode(4, expert) == "read_only_diagnosis"
    assert presets.evaluate_expert_mode(5, expert) == "surgical_edit"
    ro_expert = {**expert, "read_only": True}
    assert presets.evaluate_expert_mode(5, ro_expert) == "read_only_diagnosis"

    res = roles["researcher"]
    assert res["optional"] is True
    assert res["can_edit_code"] is False
    assert res["can_web_search"] is True
    assert res["read_only"] is True
    assert res["auto_context"] == ["ARCH.md", "STATE.md", "graphify_summary"]


def test_researcher_inherits_worker_model_when_unbound() -> None:
    pol = presets.resolve_project_policy(
        {
            "role_policies": {
                "worker": {"model": "gemini-flash"},
            }
        }
    )
    assert pol["roles"]["worker"]["model"] == "gemini-flash"
    assert pol["roles"]["researcher"]["model"] == "gemini-flash"

    pol_explicit = presets.resolve_project_policy(
        {
            "role_policies": {
                "worker": {"model": "gemini-flash"},
                "researcher": {"model": "gemini-pro"},
            }
        }
    )
    assert pol_explicit["roles"]["researcher"]["model"] == "gemini-pro"


def test_editable_role_flags_and_read_only_override() -> None:
    pol = presets.resolve_project_policy(
        {
            "role_policies": {
                "worker": {"can_spawn_subagents": True},
                "researcher": {"can_edit_code": True},  # must be overridden by read_only=True
            }
        }
    )
    assert pol["roles"]["worker"]["can_spawn_subagents"] is True
    assert pol["roles"]["researcher"]["can_edit_code"] is False


# ---------------------------------------------------------------------------
# S1 Model Freedom & Bounded Agent Tuning
# ---------------------------------------------------------------------------


def test_s1_model_freedom_fields() -> None:
    manifest = {
        "allowed_models": ["gpt-6-luna", "gemini-flash"],
        "selection_mode": "agent_decides",
        "role_policies": {"worker": {"model": "gpt-6-luna"}},
    }
    pol = presets.resolve_project_policy(manifest)
    assert pol["allowed_models"] == ["gpt-6-luna", "gemini-flash"]
    assert pol["selection_mode"] == "agent_decides"
    assert pol["roles"]["worker"]["model"] == "gpt-6-luna"


def test_apply_agent_tuning_allows_soft_and_rejects_hard_limit_violations() -> None:
    manifest = {
        "preset": "balanced",
        "allowed_models": ["m-fast", "m-strong"],
        "user_hard_limits": {
            "hard_budget_usd": 5.0,
            "max_parallel_workers_cap": 3,
            "read_only_override_always_wins": True,
            "allow_agent_tuning": True,
        },
    }
    patch = {
        # Allowed soft updates
        "read_max_lines": 160,
        "max_parallel_workers": 3,
        "auto_handoff_policy": "off",
        "selection_mode": "agent_decides",
        "role_policies": {
            "worker": {"model": "m-fast", "can_spawn_subagents": True},
            # Rejected role edits
            "orchestrator": {"locked": False, "can_edit_code": True},
            "researcher": {"can_edit_code": True},
        },
        # Rejected hard-limit escalations
        "hard_budget_usd": 100.0,
        "max_parallel_workers_cap": 10,
        "read_only_override_always_wins": False,
        "user_hard_limits": {
            "hard_budget_usd": 99.0,
            "max_parallel_workers_cap": 8,
            "read_only_override_always_wins": False,
        },
    }
    updated, rejected = presets.apply_agent_tuning(manifest, patch)
    rejected_fields = {item["field"] for item in rejected}

    assert updated["read_max_lines"] == 160
    assert updated["max_parallel_workers"] == 3
    assert updated["auto_handoff_policy"] == "off"
    assert updated["selection_mode"] == "agent_decides"
    assert updated["role_policies"]["worker"]["model"] == "m-fast"
    assert updated["role_policies"]["worker"]["can_spawn_subagents"] is True

    assert "hard_budget_usd" in rejected_fields
    assert "max_parallel_workers_cap" in rejected_fields
    assert "read_only_override_always_wins" in rejected_fields
    assert "user_hard_limits.hard_budget_usd" in rejected_fields
    assert "user_hard_limits.max_parallel_workers_cap" in rejected_fields
    assert "user_hard_limits.read_only_override_always_wins" in rejected_fields
    assert "roles.orchestrator" in rejected_fields
    assert "roles.researcher.can_edit_code" in rejected_fields

    # Hard limits untouched in manifest
    assert updated["user_hard_limits"]["hard_budget_usd"] == 5.0
    assert updated["user_hard_limits"]["max_parallel_workers_cap"] == 3
    assert updated["user_hard_limits"]["read_only_override_always_wins"] is True


def test_apply_agent_tuning_rejects_workers_above_cap_and_disallowed_model() -> None:
    manifest = {
        "allowed_models": ["m-fast"],
        "user_hard_limits": {"max_parallel_workers_cap": 2},
    }
    updated, rejected = presets.apply_agent_tuning(
        manifest,
        {
            "max_parallel_workers": 5,
            "role_policies": {"worker": {"model": "m-forbidden"}},
        },
    )
    fields = {r["field"] for r in rejected}
    assert "max_parallel_workers" in fields
    assert "roles.worker.model" in fields
    assert "max_parallel_workers" not in updated


# ---------------------------------------------------------------------------
# passive_brief vs auto_continue (Python + Node)
# ---------------------------------------------------------------------------


def test_python_session_start_defaults_to_passive_brief(tmp_path: Path) -> None:
    proj = _write_project(tmp_path / "proj", manifest={})
    state_manager.save_state(
        proj,
        {"active_task": {"id": "T1", "title": "Work", "status": "in_progress", "retry_count": 0}},
    )
    brief = state_manager.build_session_start_briefing(proj)
    assert presets.PASSIVE_BRIEF_INSTRUCTION in brief
    assert "Start immediately" not in brief


@pytest.mark.parametrize("status", ["in_progress", "pending", "ready"])
def test_python_auto_continue_emits_start_immediately_for_resumable(tmp_path: Path, status: str) -> None:
    proj = _write_project(tmp_path / "proj", manifest={"session_start_mode": "auto_continue"})
    state_manager.save_state(
        proj,
        {"active_task": {"id": "T2", "title": "Active", "status": status, "retry_count": 0}},
    )
    brief = state_manager.build_session_start_briefing(proj)
    assert "Start immediately" in brief


@pytest.mark.parametrize("status", ["done", "completed", "cancelled", "blocked", "paused"])
def test_python_auto_continue_skips_non_resumable(tmp_path: Path, status: str) -> None:
    proj = _write_project(tmp_path / "proj", manifest={"session_start_mode": "auto_continue"})
    state_manager.save_state(
        proj,
        {"active_task": {"id": "T3", "title": "Closed", "status": status, "retry_count": 0}},
    )
    brief = state_manager.build_session_start_briefing(proj)
    assert "Start immediately" not in brief


def test_node_session_start_defaults_to_passive_brief(tmp_path: Path) -> None:
    proj = _write_project(
        tmp_path / "proj",
        manifest={},
        state={
            "active_task": {"id": "T1", "title": "Work", "status": "in_progress"},
            "auto_checkpoint": {"is_dirty": False, "last_test_status": "PASS"},
        },
    )
    ctx = _run_node_hook(proj, tmp_path / "home")
    assert presets.PASSIVE_BRIEF_INSTRUCTION in ctx
    assert "Start immediately" not in ctx


@pytest.mark.parametrize("status", ["in_progress", "pending", "ready"])
def test_node_auto_continue_emits_start_immediately_for_resumable(tmp_path: Path, status: str) -> None:
    proj = _write_project(
        tmp_path / "proj",
        manifest={"session_start_mode": "auto_continue"},
        state={
            "active_task": {"id": "T2", "title": "Active", "status": status},
            "auto_checkpoint": {"is_dirty": False, "last_test_status": "PASS"},
        },
    )
    ctx = _run_node_hook(proj, tmp_path / "home")
    assert "Start immediately" in ctx


@pytest.mark.parametrize("status", ["done", "completed", "cancelled", "blocked", "paused"])
def test_node_auto_continue_skips_non_resumable(tmp_path: Path, status: str) -> None:
    proj = _write_project(
        tmp_path / "proj",
        manifest={"session_start_mode": "auto_continue"},
        state={
            "active_task": {"id": "T3", "title": "Closed", "status": status},
            "auto_checkpoint": {"is_dirty": False, "last_test_status": "PASS"},
        },
    )
    ctx = _run_node_hook(proj, tmp_path / "home")
    assert "Start immediately" not in ctx
