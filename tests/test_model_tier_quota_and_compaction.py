"""Tests for model-tier quota limits, Catch-22 allowlist, and task-boundary compaction nudges."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_hub.config import MODEL_TOKEN_THRESHOLDS, get_model_token_thresholds

ROOT = Path(__file__).resolve().parent.parent
AG_HOOK = ROOT / "adapters" / "antigravity" / "token_guard.py"

EXPECTED_NUDGE = (
    "Task boundary / context budget: update .agent-hub/STATE.md & docs, "
    "then run /compact or start a new chat before the next task."
)


def _load_token_guard():
    spec = importlib.util.spec_from_file_location("token_guard_tier_test", AG_HOOK)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_managed_project(
    proj: Path,
    tier: str = "medium",
    extra_manifest: dict | None = None,
    state_data: dict | None = None,
) -> Path:
    hub = proj / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"schema_version": 2, "tier": tier}
    if extra_manifest:
        manifest.update(extra_manifest)
    (hub / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if state_data is not None:
        (hub / "state.json").write_text(json.dumps(state_data), encoding="utf-8")
    return proj


def _run_ag_hook(
    payload: dict,
    fake_home: Path,
    *,
    flag: str | None = None,
    env_extra: dict[str, str] | None = None,
) -> dict:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["ANTIGRAVITY_BRAIN_DIR"] = str(fake_home / ".gemini" / "antigravity" / "brain")
    for key in (
        "AGENT_HUB_ACTIVE_MODEL",
        "CODEX_MODEL",
        "AGENT_HUB_SESSION_TOKENS",
        "AGENT_HUB_SOFT_QUOTA_TOKENS",
        "AGENT_HUB_HARD_QUOTA_TOKENS",
        "PARTISPANYA_DISABLED",
    ):
        env.pop(key, None)
    if env_extra:
        env.update(env_extra)
    cmd = [sys.executable, str(AG_HOOK)]
    if flag:
        cmd.append(flag)
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, f"Hook failed: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_config_model_token_thresholds_and_word_boundaries() -> None:
    assert MODEL_TOKEN_THRESHOLDS["heavy"]["warn"] == 65_000
    assert MODEL_TOKEN_THRESHOLDS["heavy"]["critical"] == 120_000
    assert MODEL_TOKEN_THRESHOLDS["heavy"]["hard_block"] is True

    assert MODEL_TOKEN_THRESHOLDS["medium"]["warn"] == 120_000
    assert MODEL_TOKEN_THRESHOLDS["medium"]["critical"] == 220_000
    assert MODEL_TOKEN_THRESHOLDS["medium"]["hard_block"] is True

    assert MODEL_TOKEN_THRESHOLDS["worker"]["warn"] == 250_000
    assert MODEL_TOKEN_THRESHOLDS["worker"]["critical"] is None
    assert MODEL_TOKEN_THRESHOLDS["worker"]["hard_block"] is False

    assert MODEL_TOKEN_THRESHOLDS["local"]["warn"] == 250_000
    assert MODEL_TOKEN_THRESHOLDS["local"]["critical"] is None
    assert MODEL_TOKEN_THRESHOLDS["local"]["hard_block"] is False

    # Critical: 'mini' must NOT match inside 'gemini'
    assert get_model_token_thresholds("gemini-2.5-pro")["tier"] == "heavy"
    assert get_model_token_thresholds("gemini-4-neon-medium")["tier"] == "heavy"
    assert get_model_token_thresholds("qwen4-max")["tier"] == "heavy"

    assert get_model_token_thresholds("claude-sonnet-5.6")["tier"] == "medium"
    assert get_model_token_thresholds("gpt-4o-mini")["tier"] == "worker"
    assert get_model_token_thresholds("gemini-4-hydrogen-medium")["tier"] == "worker"
    assert get_model_token_thresholds("ollama/llama3")["tier"] == "local"


def test_resolve_quota_limits_tiers_presets_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tg = _load_token_guard()
    for key in ("AGENT_HUB_SOFT_QUOTA_TOKENS", "AGENT_HUB_HARD_QUOTA_TOKENS"):
        monkeypatch.delenv(key, raising=False)

    # Model-tier defaults
    assert tg._resolve_quota_limits({"tier": "medium"}, active_model="gemini-4-neon-medium") == (65_000, 120_000)
    assert tg._resolve_quota_limits({"tier": "medium"}, active_model="gemini-2.5-pro") == (65_000, 120_000)
    assert tg._resolve_quota_limits({"tier": "medium"}, active_model="claude-sonnet-5.6") == (120_000, 220_000)
    assert tg._resolve_quota_limits({"tier": "medium"}, active_model="gpt-4o-mini") == (250_000, None)
    assert tg._resolve_quota_limits({"tier": "medium"}, active_model="ollama-local") == (250_000, None)

    # Backwards compatible empty/unknown model -> tier soft + 100k hard
    assert tg._resolve_quota_limits({"tier": "small"}, active_model="") == (45_000, 100_000)
    assert tg._resolve_quota_limits({"tier": "large"}, active_model="unknown-x") == (80_000, 100_000)

    # Manifest overrides: quota_hard_limit, session_token_threshold, presets
    assert tg._resolve_quota_limits(
        {"tier": "medium", "quota_hard_limit": 180_000},
        active_model="gemini-4-neon-medium",
    ) == (65_000, 180_000)

    assert tg._resolve_quota_limits(
        {"tier": "medium", "session_token_threshold": 90_000},
        active_model="",
    ) == (90_000, 100_000)

    # Default hub init session_token_threshold == tier_soft must not clobber worker soft limit
    assert tg._resolve_quota_limits(
        {"tier": "medium", "session_token_threshold": 60_000},
        active_model="gemini-2.5-flash",
    ) == (250_000, None)

    # long_context preset -> max(hard, 350k) or manifest quota_hard_limit
    assert tg._resolve_quota_limits(
        {"tier": "medium", "preset": "long_context"},
        active_model="gemini-4-neon-medium",
    ) == (65_000, 350_000)
    assert tg._resolve_quota_limits(
        {"tier": "medium", "preset": "long_context", "quota_hard_limit": 420_000},
        active_model="gemini-4-neon-medium",
    ) == (65_000, 420_000)

    # economy preset -> soft*0.75, hard*0.75
    assert tg._resolve_quota_limits(
        {"tier": "medium", "preset": "economy"},
        active_model="gemini-4-neon-medium",
    ) == (48_750, 90_000)

    # Env overrides sit at the very top
    monkeypatch.setenv("AGENT_HUB_SOFT_QUOTA_TOKENS", "77000")
    monkeypatch.setenv("AGENT_HUB_HARD_QUOTA_TOKENS", "500000")
    assert tg._resolve_quota_limits(
        {"tier": "medium", "preset": "economy", "quota_hard_limit": 180_000},
        active_model="gemini-4-neon-medium",
    ) == (77_000, 500_000)


def test_worker_tier_never_hard_blocks_and_medium_tier_respects_220k(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(
        tmp_path / "proj",
        tier="medium",
        extra_manifest={"compaction_mode": "legacy_hard_block"},
    )

    # Worker/low tier at 300k tokens -> soft warning only, NEVER denied
    worker_res = _run_ag_hook(
        {
            "cwd": str(proj),
            "model": "gpt-4o-mini",
            "session_tokens": 300_000,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo work"}},
        },
        fake_home,
    )
    assert worker_res["decision"] == "allow"
    assert "WARNING [marathon-quota-guard]" in worker_res["reason"]

    # Medium tier at 150k -> soft warning (>=120k, <220k)
    med_warn = _run_ag_hook(
        {
            "cwd": str(proj),
            "model": "claude-sonnet-5.6",
            "session_tokens": 150_000,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo work"}},
        },
        fake_home,
    )
    assert med_warn["decision"] == "allow"
    assert "WARNING [marathon-quota-guard]" in med_warn["reason"]

    # Medium tier at 225k -> hard block (>=220k)
    med_block = _run_ag_hook(
        {
            "cwd": str(proj),
            "model": "claude-sonnet-5.6",
            "session_tokens": 225_000,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo work"}},
        },
        fake_home,
    )
    assert med_block["decision"] == "deny"
    assert "marathon-quota-guard" in med_block["reason"]


def test_catch22_allowlist_at_hard_quota(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(
        tmp_path / "proj",
        tier="medium",
        extra_manifest={"compaction_mode": "legacy_hard_block"},
    )
    readme = proj / "README.md"
    readme.write_text("hello\n", encoding="utf-8")

    allowed_calls = [
        {"name": "send_message", "args": {"Recipient": "worker-1", "Message": "wrap up"}},
        {"name": "read_file", "args": {"Path": str(readme)}},
        {"name": "hub_raw", "args": {"ref_id": "raw-1"}},
        {"name": "hub_project", "args": {"action": "status"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "agent-hub", "ToolName": "hub_raw", "Arguments": {}}},
        {"name": "call_mcp_tool", "args": {"ServerName": "agent-hub", "ToolName": "hub_project", "Arguments": {}}},
        {"name": "write_file", "args": {"Path": str(proj / ".agent-hub" / "STATE.md")}},
        {"name": "write_file", "args": {"Path": str(proj / "HANDOFF.md")}},
        {"name": "edit_file", "args": {"Path": str(proj / ".agent-hub" / "HANDOFF.md")}},
        {"name": "run_command", "args": {"CommandLine": "hub handoff"}},
        {"name": "run_command", "args": {"CommandLine": "hub state"}},
        {"name": "run_command", "args": {"CommandLine": "hub doctor"}},
        {"name": "run_command", "args": {"CommandLine": "hub pause"}},
        {"name": "run_command", "args": {"CommandLine": "git status"}},
        {"name": "run_command", "args": {"CommandLine": "git diff --stat"}},
    ]

    for call in allowed_calls:
        res = _run_ag_hook(
            {
                "cwd": str(proj),
                "model": "gemini-4-neon-medium",
                "session_tokens": 999_999,
                "toolCall": call,
            },
            fake_home,
        )
        assert res["decision"] == "allow", f"Catch-22 tool should be allowed: {call}"
        assert "WARNING [marathon-quota-guard]" in res.get("reason", "")

    # Non-allowlisted work remains denied at hard limit
    blocked = _run_ag_hook(
        {
            "cwd": str(proj),
            "model": "gemini-4-neon-medium",
            "session_tokens": 999_999,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo normal work"}},
        },
        fake_home,
    )
    assert blocked["decision"] == "deny"


def test_task_boundary_compaction_nudge_on_stop_and_pretooluse(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj_done = _make_managed_project(
        tmp_path / "proj-done",
        tier="medium",
        state_data={"active_task": {"id": "T1", "title": "Finish feature", "status": "completed"}},
    )

    # Stop hook when state.json has completed task
    stop_done = _run_ag_hook(
        {"cwd": str(proj_done), "hookEventName": "Stop"},
        fake_home,
        flag="--stop",
    )
    assert stop_done["decision"] == "allow"
    assert EXPECTED_NUDGE in stop_done.get("reason", "")

    # PreToolUse on heavy/medium when state.json has completed task (even below soft limit)
    pre_heavy = _run_ag_hook(
        {
            "cwd": str(proj_done),
            "model": "gemini-4-neon-medium",
            "session_tokens": 10_000,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        },
        fake_home,
    )
    assert pre_heavy["decision"] == "allow"
    assert EXPECTED_NUDGE in pre_heavy.get("reason", "")

    # Worker model below soft limit should NOT receive heavy/medium task-boundary nudge
    pre_worker = _run_ag_hook(
        {
            "cwd": str(proj_done),
            "model": "gemini-2.5-flash",
            "session_tokens": 10_000,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        },
        fake_home,
    )
    assert pre_worker == {"decision": "allow"}

    # Stop hook when soft threshold exceeded (even with in_progress task)
    proj_soft = _make_managed_project(
        tmp_path / "proj-soft",
        tier="medium",
        state_data={"active_task": {"id": "T2", "title": "Ongoing", "status": "in_progress"}},
    )
    stop_soft = _run_ag_hook(
        {"cwd": str(proj_soft), "hookEventName": "Stop", "model": "gemini-4-neon-medium", "session_tokens": 70_000},
        fake_home,
        flag="--stop",
    )
    assert stop_soft["decision"] == "allow"
    assert EXPECTED_NUDGE in stop_soft.get("reason", "")
