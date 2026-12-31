"""Tests for Astra/Sol orchestrator lock + subagent exemption, Unity batchmode lock,
context compaction profiles, native_first compaction mode, and Codex TOML sync."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agent_hub.presets import CONTEXT_PROFILES, resolve_context_profile
from agent_hub.sync_manager import SyncTargets, apply_sync, preview_sync, rollback_sync

ROOT = Path(__file__).resolve().parent.parent
CODEX_PRE_CMD = ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"
AG_HOOK = ROOT / "adapters" / "antigravity" / "token_guard.py"


def _make_project(proj: Path, manifest: dict) -> Path:
    hub = proj / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return proj


def _run_codex_hook(
    payload: dict,
    *,
    fake_home: Path,
    sessions_dir: Path | None = None,
    env_extra: dict[str, str] | None = None,
) -> dict:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    for k in (
        "AGENT_HUB_ACTIVE_MODEL",
        "CODEX_MODEL",
        "AGENT_HUB_SESSION_TOKENS",
        "AGENT_HUB_COMPACTION_MODE",
        "CODEX_SESSIONS_DIR",
        "CODEX_HOME",
        "CODEX_THREAD_ID",
        "CODEX_IS_SUBAGENT",
        "PARTISPANYA_DISABLED",
    ):
        env.pop(k, None)
    if sessions_dir is not None:
        env["CODEX_SESSIONS_DIR"] = str(sessions_dir)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["node", str(CODEX_PRE_CMD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, f"Hook failed: {proc.stderr}"
    raw = proc.stdout.strip()
    return json.loads(raw) if raw else {}


def _write_rollout(
    sessions_dir: Path,
    filename: str,
    *,
    thread_id: str,
    session_id: str,
    cwd: Path,
    model: str,
    tokens: int = 12000,
    parent_thread_id: str | None = None,
    source: object = "vscode",
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    meta_payload: dict = {
        "id": thread_id,
        "session_id": session_id,
        "cwd": str(cwd),
        "source": source,
    }
    if parent_thread_id:
        meta_payload["parent_thread_id"] = parent_thread_id
        meta_payload["forked_from_id"] = parent_thread_id
    lines = [
        json.dumps({"type": "session_meta", "payload": meta_payload}),
        json.dumps({"type": "turn_context", "payload": {"model": model}}),
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": tokens}},
                },
            }
        ),
    ]
    out = sessions_dir / filename
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def test_astra_and_sol_locked_in_main_session_but_subagent_sol_allowed(tmp_path: Path) -> None:
    proj = _make_project(
        tmp_path / "PlanB",
        {
            "schema_version": 2,
            "tier": "large",
            "roles": {
                "codex": {
                    "orchestrator": "gpt-6.3-astra",
                    "expert": "gpt-6.2-sol",
                    "worker": "gpt-6-luna",
                }
            },
        },
    )
    sessions_dir = tmp_path / "sessions"
    fake_home = tmp_path / "home"

    main_rollout = _write_rollout(
        sessions_dir,
        "rollout-main-01a2c49c.jsonl",
        thread_id="01a2c49c",
        session_id="01a2c49c",
        cwd=proj,
        model="gpt-6.2-sol",
        tokens=20_000,
        source="vscode",
    )
    sub_rollout = _write_rollout(
        sessions_dir,
        "rollout-sub-01a2c49e.jsonl",
        thread_id="01a2c49e",
        session_id="01a2c49c",
        cwd=proj,
        model="gpt-6.2-sol",
        tokens=15_000,
        parent_thread_id="01a2c49c",
        source={"subagent": {"thread_spawn": {"parent_thread_id": "01a2c49c"}}},
    )

    # 1. Main session gpt-6.2-sol trying apply_patch -> BLOCKED by orchestrator-lock
    res_main_patch = _run_codex_hook(
        {
            "tool_name": "apply_patch",
            "tool_input": "*** Begin Patch\n*** Update File: Assets/Test.cs\n*** End Patch",
            "cwd": str(proj),
            "transcript_path": str(main_rollout),
        },
        fake_home=fake_home,
        sessions_dir=sessions_dir,
    )
    assert res_main_patch["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "orchestrator-lock" in res_main_patch["hookSpecificOutput"]["permissionDecisionReason"]

    # 2. Main session gpt-6.2-sol trying Unity.exe -batchmode -> BLOCKED by orchestrator-lock
    res_main_unity = _run_codex_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": '"C:/Program Files/Unity/Editor/Unity.exe" -batchmode -nographics -projectPath "."'
            },
            "cwd": str(proj),
            "transcript_path": str(main_rollout),
        },
        fake_home=fake_home,
        sessions_dir=sessions_dir,
    )
    assert res_main_unity["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "orchestrator-lock" in res_main_unity["hookSpecificOutput"]["permissionDecisionReason"]

    # 3. Sub-agent gpt-6.2-sol (spawned by orchestrator) trying apply_patch -> ALLOWED
    res_sub_patch = _run_codex_hook(
        {
            "tool_name": "apply_patch",
            "tool_input": "*** Begin Patch\n*** Update File: Assets/Test.cs\n*** End Patch",
            "cwd": str(proj),
            "transcript_path": str(sub_rollout),
        },
        fake_home=fake_home,
        sessions_dir=sessions_dir,
    )
    assert res_sub_patch == {}

    # 4. Sub-agent gpt-6.2-sol matched via thread_id even when session_id matches parent -> ALLOWED
    res_sub_unity = _run_codex_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": '"C:/Program Files/Unity/Editor/Unity.exe" -batchmode -nographics -projectPath "."'
            },
            "cwd": str(proj),
            "session_id": "01a2c49c",
            "thread_id": "01a2c49e",
        },
        fake_home=fake_home,
        sessions_dir=sessions_dir,
    )
    assert res_sub_unity == {}


def test_native_first_compaction_mode_codex_and_antigravity(tmp_path: Path) -> None:
    proj = _make_project(
        tmp_path / "NativeCompProj",
        {
            "schema_version": 2,
            "tier": "medium",
            "compaction_mode": "native_first",
            "context_profile": "balanced",
        },
    )
    fake_home = tmp_path / "home"

    # Codex: 150k tokens (>120k balanced target) -> warn only, NO hard block in native_first
    res_codex = _run_codex_hook(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_tokens": 150_000,
        },
        fake_home=fake_home,
    )
    assert "hookSpecificOutput" not in res_codex
    assert "native auto-compaction target (120000" in res_codex.get("systemMessage", "")

    # Antigravity repo token_guard: 150k tokens -> allow + checkpoint warning in native_first
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["ANTIGRAVITY_BRAIN_DIR"] = str(fake_home / ".gemini" / "antigravity" / "brain")
    proc = subprocess.run(
        [sys.executable, str(AG_HOOK)],
        input=json.dumps(
            {
                "cwd": str(proj),
                "model": "gemini-4-neon-medium",
                "session_tokens": 150_000,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}},
            }
        ),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    ag_res = json.loads(proc.stdout.strip())
    assert ag_res["decision"] == "allow"
    assert "120000" in ag_res["reason"]


def test_context_profiles_and_claude_100k_clamp() -> None:
    assert CONTEXT_PROFILES["economy"]["target_tokens"] == 64_000
    assert CONTEXT_PROFILES["balanced"]["target_tokens"] == 120_000
    assert CONTEXT_PROFILES["extended"]["target_tokens"] == 240_000

    codex_eco = resolve_context_profile("economy", agent="codex")
    assert codex_eco["effective_tokens"] == 64_000
    assert codex_eco["native_supported"] is True
    assert codex_eco["config_key"] == "model_auto_compact_token_limit"

    claude_eco = resolve_context_profile("economy", agent="claude")
    assert claude_eco["effective_tokens"] == 100_000
    assert claude_eco["clamped"] is True
    assert claude_eco["cli_flag"] == "--autocompact 100k"

    ag_ext = resolve_context_profile("long_context", agent="antigravity")
    assert ag_ext["profile"] == "extended"
    assert ag_ext["effective_tokens"] == 240_000
    assert ag_ext["native_supported"] is False
    assert ag_ext["cli_env_var"] == "AGY_CLI_AUTO_COMPACT_OVERRIDE"


def test_sync_codex_top_level_auto_compact_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / ".agent-hub"))
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True)
    cfg = codex_dir / "config.toml"
    original = 'model = "gpt-6.3-astra"\n\n[tui]\nresume_cwd = "session"\n'
    cfg.write_text(original, encoding="utf-8")

    targets = SyncTargets(
        codex_dir=codex_dir,
        antigravity_dir=tmp_path / ".gemini",
        opencode_dir=tmp_path / ".config" / "opencode",
        codex_dirs=(codex_dir,),
    )

    prev = preview_sync(
        profile="safe",
        targets=targets,
        include_agents=["codex"],
        context_profile="balanced",
    )
    assert prev["has_changes"] is True
    assert prev["context_compaction"]["agents"]["codex"]["effective_tokens"] == 120_000

    res = apply_sync(
        profile="safe",
        targets=targets,
        include_agents=["codex"],
        context_profile="balanced",
    )
    updated_text = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(updated_text)
    assert parsed["model_auto_compact_token_limit"] == 120_000
    # Must be top-level (before first [section])
    assert updated_text.index("model_auto_compact_token_limit") < updated_text.index("[tui]")

    # Rollback restores exact original bytes
    rollback_sync(res["sync_id"])
    assert cfg.read_text(encoding="utf-8") == original


def test_legacy_031_manifest_defaults_to_native_first_without_upgrade(tmp_path: Path) -> None:
    """Old 0.3.1 manifests lacking compaction_mode default to native_first (no legacy hard-block)."""
    proj = _make_project(
        tmp_path / "Legacy031Proj",
        {
            "schema_version": 2,
            "partispanya_version": "0.3.1",
            "tier": "small",
            "preset": "balanced",
        },
    )
    fake_home = tmp_path / "home"

    # Codex at 106,215 tokens (repro of omralog legacy warning): native_first checkpoint warn, NOT legacy soft threshold
    res_codex = _run_codex_hook(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_tokens": 106_215,
        },
        fake_home=fake_home,
    )
    assert "hookSpecificOutput" not in res_codex
    msg = res_codex.get("systemMessage", "")
    assert "approaching native auto-compaction target (120000" in msg
    assert "switch to a new chat" not in msg

    # Codex at 150k tokens: still warn-only (no legacy 120k hard block)
    res_codex_150k = _run_codex_hook(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_tokens": 150_000,
        },
        fake_home=fake_home,
    )
    assert "hookSpecificOutput" not in res_codex_150k

    # Antigravity at 150k tokens: allow + native_first checkpoint warning
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["ANTIGRAVITY_BRAIN_DIR"] = str(fake_home / ".gemini" / "antigravity" / "brain")
    proc = subprocess.run(
        [sys.executable, str(AG_HOOK)],
        input=json.dumps(
            {
                "cwd": str(proj),
                "model": "gemini-4-neon-medium",
                "session_tokens": 150_000,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}},
            }
        ),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    ag_res = json.loads(proc.stdout.strip())
    assert ag_res["decision"] == "allow"
    assert "120000" in ag_res["reason"]

