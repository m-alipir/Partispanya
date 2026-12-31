"""Unit and subprocess E2E tests for project-level Orchestrator Lock toggle."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from agent_hub import config, ui_server

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_PRE_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"
CODEX_SESSION_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"
AG_TOKEN_GUARD = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"


def _init_project(
    root: Path,
    *,
    strict_orchestrator_lock: bool | None = None,
    extra_manifest: dict[str, Any] | None = None,
) -> Path:
    hub = root / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema_version": 2,
        "name": root.name,
        "tier": "medium",
        "preset": "balanced",
        "session_start_mode": "passive_brief",
        "role_policies": {
            "researcher": {"read_only": True},
        },
    }
    if strict_orchestrator_lock is not None:
        manifest["role_policies"]["orchestrator"] = {
            "strict_orchestrator_lock": strict_orchestrator_lock
        }
    if extra_manifest:
        manifest.update(extra_manifest)
    (hub / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


def _clean_env(fake_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "PARTISPANYA_DISABLED",
        "AGENT_HUB_SESSION_TOKENS",
        "AGENT_HUB_SESSION_STARTED_AT",
        "AGENT_HUB_SESSION_TTL_MINUTES",
        "AGENT_HUB_SOFT_QUOTA_TOKENS",
        "AGENT_HUB_HARD_QUOTA_TOKENS",
        "AGENT_HUB_ACTIVE_MODEL",
        "CODEX_MODEL",
        "AGENT_HUB_WARN_COOLDOWN_SEC",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        env.pop(key, None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    return env


def _run_codex_hook(script: Path, payload: dict[str, Any], fake_home: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["node", str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=_clean_env(fake_home),
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout.strip():
        return {}
    return json.loads(proc.stdout)


def _run_ag_hook(
    payload: dict[str, Any],
    fake_home: Path,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    cmd = [sys.executable, str(AG_TOKEN_GUARD), *(extra_args or [])]
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=_clean_env(fake_home),
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout.strip():
        return {}
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# 1. Config helpers
# ---------------------------------------------------------------------------


def test_config_get_and_set_orchestrator_lock_preserves_manifest(tmp_path: Path) -> None:
    proj = _init_project(tmp_path / "proj", extra_manifest={"custom_key": "keep-me"})
    assert config.get_orchestrator_lock(proj) is True

    assert config.set_orchestrator_lock(proj, False) is False
    assert config.get_orchestrator_lock(proj) is False

    manifest = json.loads((proj / ".agent-hub" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["custom_key"] == "keep-me"
    assert manifest["preset"] == "balanced"
    assert manifest["role_policies"]["researcher"] == {"read_only": True}
    assert manifest["role_policies"]["orchestrator"]["strict_orchestrator_lock"] is False

    # Saving 3-role matrix must preserve role_policies.orchestrator.strict_orchestrator_lock
    config.set_project_roles(proj, {"codex": {"orchestrator": "gpt-6.3-astra"}})
    assert config.get_orchestrator_lock(proj) is False

    assert config.set_orchestrator_lock(proj, True) is True
    assert config.get_orchestrator_lock(proj) is True

    with pytest.raises(ValueError):
        config.set_orchestrator_lock(proj, "false")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. UI Server API & HTML
# ---------------------------------------------------------------------------


def test_ui_api_orchestrator_lock_endpoints_and_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(fake_home / ".agent-hub"))

    proj = _init_project(tmp_path / "proj-ui")
    uninit = tmp_path / "uninit"
    uninit.mkdir()

    # Register project in AGENT_HUB_HOME/projects.json
    registry = fake_home / ".agent-hub" / "projects.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps([{"root": str(proj), "name": "proj-ui"}]), encoding="utf-8")

    client = TestClient(ui_server.create_app(), base_url="http://127.0.0.1:8765")

    # Initial state: locked (True)
    r_roles = client.get(f"/api/projects/roles?root={proj}")
    assert r_roles.status_code == 200
    assert r_roles.json()["strict_orchestrator_lock"] is True

    r_list = client.get("/api/projects")
    assert r_list.status_code == 200
    matched = [p for p in r_list.json()["projects"] if Path(p["root"]).resolve() == proj.resolve()]
    assert len(matched) == 1
    assert matched[0]["strict_orchestrator_lock"] is True

    # Validation errors
    assert client.post("/api/projects/orchestrator-lock", json={"root": str(proj), "locked": "no"}).status_code == 400
    assert client.post("/api/projects/orchestrator-lock", json={"root": str(proj)}).status_code == 400
    assert client.post("/api/projects/orchestrator-lock", json={"root": str(uninit), "locked": False}).status_code == 403

    # Unlock
    r_unlock = client.post(
        "/api/projects/orchestrator-lock",
        json={"root": str(proj), "locked": False},
    )
    assert r_unlock.status_code == 200
    assert r_unlock.json()["strict_orchestrator_lock"] is False

    assert client.get(f"/api/projects/roles?root={proj}").json()["strict_orchestrator_lock"] is False
    matched_after = [
        p for p in client.get("/api/projects").json()["projects"] if Path(p["root"]).resolve() == proj.resolve()
    ]
    assert matched_after[0]["strict_orchestrator_lock"] is False

    # Re-lock
    r_lock = client.post(
        "/api/projects/orchestrator-lock",
        json={"root": str(proj), "locked": True},
    )
    assert r_lock.status_code == 200
    assert r_lock.json()["strict_orchestrator_lock"] is True
    assert client.get(f"/api/projects/roles?root={proj}").json()["strict_orchestrator_lock"] is True

    # UI HTML includes toggle button, badge, and endpoint wiring
    html = client.get("/").text
    assert "toggle-orchestrator-lock-btn" in html
    assert "orchestrator-lock-badge" in html
    assert "Orchestrator Kilidini Aç" in html
    assert "Orchestrator Kilidini Kapat" in html
    assert "/api/projects/orchestrator-lock" in html
    assert "Serbest" in html


# ---------------------------------------------------------------------------
# 3. Codex PreToolUse & SessionStart E2E (Node subprocess)
# ---------------------------------------------------------------------------


def test_codex_e2e_orchestrator_lock_toggle_and_session_start(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj_locked = _init_project(tmp_path / "codex-locked", strict_orchestrator_lock=True)
    proj_free = _init_project(tmp_path / "codex-free", strict_orchestrator_lock=False)

    # Locked: orchestrator blocked for edit tool and heavy test cmd
    res_patch_locked = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "apply_patch", "tool_input": {"input": "*** Begin Patch"}, "model": "gpt-6.3-astra", "cwd": str(proj_locked)},
        fake_home,
    )
    assert res_patch_locked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "orchestrator-lock" in res_patch_locked["hookSpecificOutput"]["permissionDecisionReason"]

    res_cmd_locked = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "exec_command", "tool_input": {"cmd": "pytest -q"}, "model": "gpt-6.3-astra", "cwd": str(proj_locked)},
        fake_home,
    )
    assert res_cmd_locked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "orchestrator-lock" in res_cmd_locked["hookSpecificOutput"]["permissionDecisionReason"]

    ss_locked = _run_codex_hook(CODEX_SESSION_HOOK, {"cwd": str(proj_locked)}, fake_home)
    assert "Orchestrator Lock Bypass Active (INFORM USER)" not in ss_locked["hookSpecificOutput"]["additionalContext"]

    # Unlocked: orchestrator allowed for direct edit & heavy test commands
    res_patch_free = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "apply_patch", "tool_input": {"input": "*** Begin Patch"}, "model": "gpt-6.3-astra", "cwd": str(proj_free)},
        fake_home,
    )
    assert "hookSpecificOutput" not in res_patch_free

    res_cmd_free = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "exec_command", "tool_input": {"cmd": "pytest -q"}, "model": "gpt-6.3-astra", "cwd": str(proj_free)},
        fake_home,
    )
    assert "hookSpecificOutput" not in res_cmd_free

    # Other guards MUST stay active when orchestrator lock is unlocked
    res_rg = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "exec_command", "tool_input": {"cmd": "rg needle src/"}, "model": "gpt-6.3-astra", "cwd": str(proj_free)},
        fake_home,
    )
    assert res_rg["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "hub_search" in res_rg["hookSpecificOutput"]["permissionDecisionReason"]

    res_sleep = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "exec_command", "tool_input": {"cmd": "Start-Sleep -Seconds 5"}, "model": "gpt-6.3-astra", "cwd": str(proj_free)},
        fake_home,
    )
    assert res_sleep["hookSpecificOutput"]["permissionDecision"] == "deny"

    res_self_mod = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "exec_command", "tool_input": {"cmd": "echo x > .agent-hub/manifest.json"}, "model": "gpt-6.3-astra", "cwd": str(proj_free)},
        fake_home,
    )
    assert res_self_mod["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "self-modification-lock" in res_self_mod["hookSpecificOutput"]["permissionDecisionReason"]

    res_quota = _run_codex_hook(
        CODEX_PRE_HOOK,
        {"tool_name": "exec_command", "tool_input": {"cmd": "echo hi"}, "model": "gpt-6.3-astra", "session_tokens": 150000, "cwd": str(proj_free)},
        fake_home,
    )
    assert "hookSpecificOutput" not in res_quota
    assert "marathon-quota-guard" in res_quota.get("systemMessage", "")

    # SessionStart prepends bypass warning instructing to inform user
    ss_free = _run_codex_hook(CODEX_SESSION_HOOK, {"cwd": str(proj_free)}, fake_home)
    ctx_free = ss_free["hookSpecificOutput"]["additionalContext"]
    assert ctx_free.startswith("## Orchestrator Lock Bypass Active (INFORM USER)")
    assert "MUST inform the user" in ctx_free
    assert "Hub UI" in ctx_free


# ---------------------------------------------------------------------------
# 4. Antigravity PreToolUse & SessionStart E2E (Python subprocess)
# ---------------------------------------------------------------------------


def test_antigravity_e2e_orchestrator_lock_toggle_and_session_start(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj_locked = _init_project(tmp_path / "ag-locked", strict_orchestrator_lock=True)
    proj_free = _init_project(tmp_path / "ag-free", strict_orchestrator_lock=False)

    # Locked: orchestrator blocked for write_file and heavy test/edit commands
    ag_edit_locked = _run_ag_hook(
        {"cwd": str(proj_locked), "model": "gemini-4-neon", "toolCall": {"name": "write_file", "args": {"Path": "src/app.py"}}},
        fake_home,
    )
    assert ag_edit_locked["decision"] == "deny"
    assert "orchestrator-lock" in ag_edit_locked["reason"]

    ag_cmd_locked = _run_ag_hook(
        {"cwd": str(proj_locked), "model": "gemini-4-neon", "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}},
        fake_home,
    )
    assert ag_cmd_locked["decision"] == "deny"
    assert "orchestrator-lock" in ag_cmd_locked["reason"]

    ag_ss_locked = _run_ag_hook({"cwd": str(proj_locked)}, fake_home, ["--session-start"])
    msg_locked = ag_ss_locked["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Orchestrator Lock Bypass Active (INFORM USER)" not in msg_locked

    # Unlocked: orchestrator allowed for write_file and heavy test/edit commands
    ag_edit_free = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "toolCall": {"name": "write_file", "args": {"Path": "src/app.py"}}},
        fake_home,
    )
    assert ag_edit_free["decision"] == "allow"

    ag_cmd_free = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}},
        fake_home,
    )
    assert ag_cmd_free["decision"] == "allow"

    ag_redir_free = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok > notes.txt"}}},
        fake_home,
    )
    assert ag_redir_free["decision"] == "allow"

    # Other guards MUST stay active when orchestrator lock is unlocked
    ag_rg = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "toolCall": {"name": "run_command", "args": {"CommandLine": "rg needle src/"}}},
        fake_home,
    )
    assert ag_rg["decision"] == "deny"
    assert "unbounded rg" in ag_rg["reason"].lower()

    ag_sleep = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "toolCall": {"name": "run_command", "args": {"CommandLine": "Start-Sleep 5"}}},
        fake_home,
    )
    assert ag_sleep["decision"] == "deny"

    ag_self_mod = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "toolCall": {"name": "run_command", "args": {"CommandLine": "echo x > .agent-hub/manifest.json"}}},
        fake_home,
    )
    assert ag_self_mod["decision"] == "deny"
    assert "self-modification-lock" in ag_self_mod["reason"]

    ag_quota = _run_ag_hook(
        {"cwd": str(proj_free), "model": "gemini-4-neon", "session_tokens": 150000, "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}}},
        fake_home,
    )
    assert ag_quota["decision"] == "allow"
    assert "marathon-quota-guard" in ag_quota.get("reason", "")

    # SessionStart prepends bypass warning instructing to inform user
    ag_ss_free = _run_ag_hook({"cwd": str(proj_free)}, fake_home, ["--session-start"])
    msg_free = ag_ss_free["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg_free.startswith("## Orchestrator Lock Bypass Active (INFORM USER)")
    assert "MUST inform the user" in msg_free
    assert "Hub UI" in msg_free
