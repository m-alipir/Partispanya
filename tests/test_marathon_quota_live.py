"""Unit & E2E tests for live transcript/rollout marathon-quota-guard and Antigravity orchestrator-lock."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
AG_HOOK = ROOT / "adapters" / "antigravity" / "token_guard.py"
CODEX_PRE_CMD = ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"
CODEX_STOP = ROOT / "adapters" / "codex" / "codex-stop.mjs"


def _make_managed_project(proj: Path, tier: str = "medium", extra_manifest: dict | None = None) -> Path:
    hub = proj / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"schema_version": 2, "tier": tier}
    if extra_manifest:
        manifest.update(extra_manifest)
    (hub / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return proj


def _write_ag_transcript(brain_dir: Path, conv_id: str, records: list[dict], pad_bytes: int = 0) -> Path:
    log_path = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if pad_bytes > 0:
        filler = json.dumps({"type": "GENERIC", "content": "x" * 2000})
        while sum(len(x) + 1 for x in lines) < pad_bytes:
            lines.append(filler)
    lines.extend(json.dumps(r) for r in records)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log_path


def _run_ag_hook(payload: dict, fake_home: Path, env_extra: dict[str, str] | None = None) -> dict:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["ANTIGRAVITY_BRAIN_DIR"] = str(fake_home / ".gemini" / "antigravity" / "brain")
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    env.pop("AGENT_HUB_SESSION_TOKENS", None)
    env.pop("AGENT_HUB_SOFT_QUOTA_TOKENS", None)
    env.pop("AGENT_HUB_HARD_QUOTA_TOKENS", None)
    env.pop("PARTISPANYA_DISABLED", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(AG_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, f"Hook failed: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def _write_codex_rollout(
    sessions_dir: Path,
    rel_name: str,
    cwd: Path,
    session_id: str,
    input_tokens: int,
    pad_bytes: int = 0,
) -> Path:
    rollout = sessions_dir / rel_name
    rollout.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "timestamp": "2026-12-28T00:00:00Z",
                "type": "session_meta",
                "payload": {"session_id": session_id, "id": session_id, "cwd": str(cwd)},
            }
        )
    ]
    if pad_bytes > 0:
        filler = json.dumps({"type": "event_msg", "payload": {"type": "log", "text": "y" * 2000}})
        while sum(len(x) + 1 for x in lines) < pad_bytes:
            lines.append(filler)
    lines.append(
        json.dumps(
            {
                "timestamp": "2026-12-28T00:05:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": input_tokens,
                            "cached_input_tokens": max(0, input_tokens - 1000),
                            "output_tokens": 250,
                            "total_tokens": input_tokens + 250,
                        }
                    },
                },
            }
        )
    )
    rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rollout


def _run_codex_hook(
    script: Path, payload: dict, fake_home: Path, sessions_dir: Path, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["CODEX_SESSIONS_DIR"] = str(sessions_dir)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    env.pop("AGENT_HUB_SESSION_TOKENS", None)
    env.pop("AGENT_HUB_SOFT_QUOTA_TOKENS", None)
    env.pop("AGENT_HUB_HARD_QUOTA_TOKENS", None)
    env.pop("CODEX_SESSION_ID", None)
    env.pop("PARTISPANYA_DISABLED", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["node", str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


def test_antigravity_transcript_model_and_orchestrator_lock(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(tmp_path / "proj", tier="medium")
    conv_id = "conv-orch-1"
    _write_ag_transcript(
        fake_home / ".gemini" / "antigravity" / "brain",
        conv_id,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-medium",
                "input_tokens": 12000,
                "cache_read_tokens": 8000,
            }
        ],
        pad_bytes=80_000,
    )

    # Without model in payload, tail-reader detects gemini-4-neon-medium -> orchestrator-lock blocks write_file
    res = _run_ag_hook(
        {
            "conversationId": conv_id,
            "cwd": str(proj),
            "toolCall": {"name": "write_file", "args": {"Path": str(proj / "src" / "app.py")}},
        },
        fake_home,
    )
    assert res["decision"] == "deny"
    assert "orchestrator-lock" in res["reason"]

    # Writing .agent-hub/STATE.md is allowed even for orchestrator
    state_res = _run_ag_hook(
        {
            "conversationId": conv_id,
            "cwd": str(proj),
            "toolCall": {"name": "write_file", "args": {"Path": str(proj / ".agent-hub" / "STATE.md")}},
        },
        fake_home,
    )
    assert state_res["decision"] == "allow"

    # Log entry must contain real model and context_tokens (not null)
    log_path = fake_home / ".agent-hub" / "logs" / "hooks.jsonl"
    entries = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert entries[-1]["model"] == "gemini-4-neon-medium"
    assert entries[-1]["context_tokens"] == 20000


def test_antigravity_marathon_quota_soft_warn_and_hard_block_with_handoff(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(
        tmp_path / "proj",
        tier="medium",
        extra_manifest={"compaction_mode": "legacy_hard_block"},
    )
    brain_dir = fake_home / ".gemini" / "antigravity" / "brain"

    # 65k tokens -> heavy (gemini-4-neon-medium) soft warning (allow + WARNING)
    _write_ag_transcript(
        brain_dir,
        "conv-soft",
        [{"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 5000, "cache_read_tokens": 60000}],
    )
    soft_res = _run_ag_hook(
        {"cwd": str(proj), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
        fake_home,
        env_extra={"ANTIGRAVITY_CONVERSATION_ID": "conv-soft"},
    )
    assert soft_res["decision"] == "allow"
    assert "WARNING [marathon-quota-guard]" in soft_res.get("reason", "")

    # 125k tokens (>120k heavy hard limit) -> blocks normal command & non-STATE edits, allows STATE.md & recovery
    _write_ag_transcript(
        brain_dir,
        "conv-hard",
        [{"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 25000, "cache_read_tokens": 100000}],
        pad_bytes=80_000,
    )
    hard_cmd = _run_ag_hook(
        {"cwd": str(proj), "toolCall": {"name": "run_command", "args": {"CommandLine": "echo work"}}},
        fake_home,
        env_extra={"ANTIGRAVITY_CONVERSATION_ID": "conv-hard"},
    )
    assert hard_cmd["decision"] == "deny"
    assert "marathon-quota-guard" in hard_cmd["reason"]
    assert "STATE.md" in hard_cmd["reason"]

    hard_edit = _run_ag_hook(
        {"cwd": str(proj), "toolCall": {"name": "edit_file", "args": {"Path": str(proj / "src" / "main.py")}}},
        fake_home,
        env_extra={"ANTIGRAVITY_CONVERSATION_ID": "conv-hard"},
    )
    assert hard_edit["decision"] == "deny"
    assert "marathon-quota-guard" in hard_edit["reason"]

    handoff_edit = _run_ag_hook(
        {"cwd": str(proj), "toolCall": {"name": "write_file", "args": {"Path": str(proj / ".agent-hub" / "STATE.md")}}},
        fake_home,
        env_extra={"ANTIGRAVITY_CONVERSATION_ID": "conv-hard"},
    )
    assert handoff_edit["decision"] == "allow"

    # Env override raises hard limit -> allows command at 112k
    override_res = _run_ag_hook(
        {"cwd": str(proj), "toolCall": {"name": "run_command", "args": {"CommandLine": "echo work"}}},
        fake_home,
        env_extra={"ANTIGRAVITY_CONVERSATION_ID": "conv-hard", "AGENT_HUB_HARD_QUOTA_TOKENS": "150000"},
    )
    assert override_res["decision"] == "allow"


@pytest.mark.parametrize("tier,tokens", [("small", 46000), ("medium", 61000), ("large", 81000)])
def test_codex_rollout_soft_warning_by_tier(tmp_path: Path, tier: str, tokens: int) -> None:
    fake_home = tmp_path / "home"
    sessions_dir = fake_home / ".codex" / "sessions"
    proj = _make_managed_project(
        tmp_path / f"proj-{tier}",
        tier=tier,
        extra_manifest={"compaction_mode": "legacy_hard_block"},
    )
    _write_codex_rollout(
        sessions_dir,
        f"2026/12/28/rollout-{tier}.jsonl",
        proj,
        f"sess-{tier}",
        input_tokens=tokens,
        pad_bytes=70_000,
    )

    proc = _run_codex_hook(
        CODEX_PRE_CMD,
        {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj)},
        fake_home,
        sessions_dir,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout.strip())
    assert "hookSpecificOutput" not in out
    assert "WARNING [marathon-quota-guard]" in out["systemMessage"]


def test_codex_rollout_hard_block_and_state_md_handoff_and_stop(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    sessions_dir = fake_home / ".codex" / "sessions"
    proj = _make_managed_project(
        tmp_path / "proj-hard",
        tier="medium",
        extra_manifest={"compaction_mode": "legacy_hard_block"},
    )
    _write_codex_rollout(
        sessions_dir,
        "2026/12/28/rollout-hard.jsonl",
        proj,
        "sess-hard-100k",
        input_tokens=110704,
        pad_bytes=90_000,
    )

    # Regular command blocked via rollout lookup (no payload.session_tokens, no env var)
    blocked = _run_codex_hook(
        CODEX_PRE_CMD,
        {"tool_name": "shell", "tool_input": {"command": "echo build"}, "cwd": str(proj), "session_id": "sess-hard-100k"},
        fake_home,
        sessions_dir,
    )
    assert blocked.returncode == 0
    out = json.loads(blocked.stdout.strip())
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "marathon-quota-guard" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "STATE.md" in out["hookSpecificOutput"]["permissionDecisionReason"]

    # Direct edit to .agent-hub/STATE.md is allowed at >=100k
    handoff = _run_codex_hook(
        CODEX_PRE_CMD,
        {
            "tool_name": "write_file",
            "tool_input": {"file_path": str(proj / ".agent-hub" / "STATE.md")},
            "cwd": str(proj),
            "session_id": "sess-hard-100k",
        },
        fake_home,
        sessions_dir,
    )
    assert handoff.returncode == 0
    out_h = json.loads(handoff.stdout.strip())
    assert "hookSpecificOutput" not in out_h
    assert "STATE.md" in out_h["systemMessage"]

    # codex-stop records session_tokens and session_warning in state.json
    stop_proc = _run_codex_hook(
        CODEX_STOP,
        {"cwd": str(proj), "session_id": "sess-hard-100k"},
        fake_home,
        sessions_dir,
    )
    assert stop_proc.returncode == 0
    state_data = json.loads((proj / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    assert state_data["auto_checkpoint"]["session_tokens"] == 110704
    assert "marathon-quota-guard" in state_data["auto_checkpoint"]["session_warning"]
