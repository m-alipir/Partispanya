from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER_DIR = REPO_ROOT / "adapters" / "codex"
PRE_CMD_HOOK = ADAPTER_DIR / "codex-pre-cmd.mjs"
STOP_HOOK = ADAPTER_DIR / "codex-stop.mjs"
SESSION_START_HOOK = ADAPTER_DIR / "codex-session-start.mjs"


def _run_hook(
    script: Path,
    payload: dict,
    env_overrides: dict[str, str] | None = None,
    fake_home: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PARTISPANYA_DISABLED", None)
    env.pop("AGENT_HUB_SESSION_TOKENS", None)
    env.pop("AGENT_HUB_SESSION_STARTED_AT", None)
    env.pop("AGENT_HUB_SESSION_TTL_MINUTES", None)
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    if fake_home is not None:
        env["HOME"] = str(fake_home)
        env["USERPROFILE"] = str(fake_home)
        env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        ["node", str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )


def _make_managed_project(root: Path, tier: str = "small", extra_manifest: dict | None = None) -> Path:
    hub = root / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"name": "test-proj", "tier": tier}
    if extra_manifest:
        manifest.update(extra_manifest)
    (hub / "manifest.json").write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )
    return root


def _is_denied(proc: subprocess.CompletedProcess[str]) -> tuple[bool, str]:
    if not proc.stdout.strip():
        return False, ""
    data = json.loads(proc.stdout)
    hso = data.get("hookSpecificOutput", {})
    if hso.get("permissionDecision") == "deny":
        return True, str(hso.get("permissionDecisionReason", ""))
    return False, ""


def test_unmanaged_and_bare_hub_and_home_skip(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    _make_managed_project(fake_home)

    # Child under fake_home with NO manifest of its own should NOT inherit ~/.agent-hub/manifest.json
    unmanaged_under_home = fake_home / "scratch"
    unmanaged_under_home.mkdir(parents=True)

    # Dir with bare .agent-hub directory (no manifest.json)
    bare_hub = tmp_path / "bare"
    (bare_hub / ".agent-hub").mkdir(parents=True)

    for cwd in (unmanaged_under_home, bare_hub):
        # Portable mode (default): universal guards like unbounded-rg stay active,
        # but ~/.agent-hub/manifest.json is NOT inherited for Stop/SessionStart/orchestrator-lock.
        pre_rg = _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "rg --files"}, "cwd": str(cwd)},
            fake_home=fake_home,
        )
        assert pre_rg.returncode == 0
        denied_rg, reason_rg = _is_denied(pre_rg)
        assert denied_rg and "rg" in reason_rg.lower()

        # In project_only mode, unmanaged dirs skip PreToolUse completely.
        (fake_home / ".agent-hub" / "global.json").write_text(
            json.dumps({"install_mode": "project_only"}), encoding="utf-8"
        )
        pre = _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "rg --files"}, "cwd": str(cwd)},
            fake_home=fake_home,
        )
        assert pre.returncode == 0
        denied, _ = _is_denied(pre)
        assert not denied
        (fake_home / ".agent-hub" / "global.json").unlink()

        stop = _run_hook(STOP_HOOK, {"cwd": str(cwd)}, fake_home=fake_home)
        assert stop.returncode == 0
        assert not (cwd / ".agent-hub" / "state.json").exists()
        assert not (cwd / ".agent-hub" / "STATE.md").exists()

        start = _run_hook(SESSION_START_HOOK, {"cwd": str(cwd)}, fake_home=fake_home)
        assert start.returncode == 0
        assert start.stdout.strip() == ""


def test_partispanya_disabled_pass_through(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(tmp_path / "proj")
    (proj / ".agent-hub" / "state.json").write_text(
        json.dumps({"active_task": {"id": "T1", "title": "Do work", "status": "in_progress"}}),
        encoding="utf-8",
    )
    before = (proj / ".agent-hub" / "state.json").read_text(encoding="utf-8")
    env = {"PARTISPANYA_DISABLED": "1"}

    pre = _run_hook(
        PRE_CMD_HOOK,
        {"tool_name": "shell", "tool_input": {"command": "rg --files"}, "cwd": str(proj)},
        env_overrides=env,
        fake_home=fake_home,
    )
    assert pre.returncode == 0
    assert pre.stdout.strip() == ""

    stop = _run_hook(STOP_HOOK, {"cwd": str(proj)}, env_overrides=env, fake_home=fake_home)
    assert stop.returncode == 0
    assert (proj / ".agent-hub" / "state.json").read_text(encoding="utf-8") == before
    assert not (proj / ".agent-hub" / "STATE.md").exists()

    start = _run_hook(SESSION_START_HOOK, {"cwd": str(proj)}, env_overrides=env, fake_home=fake_home)
    assert start.returncode == 0
    assert start.stdout.strip() == ""


def test_r05_quota_guard_missing_null_zero_and_recovery_allowlist(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(
        tmp_path / "proj",
        tier="small",
        extra_manifest={"compaction_mode": "legacy_hard_block"},
    )

    # Missing, null, and 0 session_tokens must never hard-block (even with --loop and high TTL)
    for token_val in ("__omit__", None, 0):
        payload: dict = {
            "tool_name": "shell",
            "tool_input": {"command": "omo --loop"},
            "cwd": str(proj),
            "session_ttl_minutes": 999,
        }
        if token_val != "__omit__":
            payload["session_tokens"] = token_val
        proc = _run_hook(PRE_CMD_HOOK, payload, fake_home=fake_home)
        assert proc.returncode == 0
        denied, _ = _is_denied(proc)
        assert not denied

    # Over quota: regular command is blocked by marathon-quota-guard
    blocked_proc = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "shell",
            "tool_input": {"command": "echo hello"},
            "cwd": str(proj),
            "session_tokens": 999999,
        },
        fake_home=fake_home,
    )
    assert blocked_proc.returncode == 0
    denied, reason = _is_denied(blocked_proc)
    assert denied
    assert "marathon-quota-guard" in reason

    # Over quota: recovery/diagnostic commands are always allowed
    for cmd in ("hub handoff", "hub state", "hub doctor", "hub pause", "git status", "git diff"):
        proc = _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "shell",
                "tool_input": {"command": cmd},
                "cwd": str(proj),
                "session_tokens": 999999,
            },
            fake_home=fake_home,
        )
        assert proc.returncode == 0
        denied, _ = _is_denied(proc)
        assert not denied, f"Expected allow for recovery command: {cmd}"


@pytest.mark.parametrize("status", ["done", "completed", "cancelled", "blocked", "paused"])
def test_r10_session_start_no_auto_continue_on_terminal_or_paused(tmp_path: Path, status: str) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(tmp_path / "proj")
    (proj / ".agent-hub" / "state.json").write_text(
        json.dumps(
            {
                "active_task": {"id": "T1", "title": "Sample task", "status": status},
                "auto_checkpoint": {"is_dirty": False, "last_test_status": "PASS"},
            }
        ),
        encoding="utf-8",
    )

    proc = _run_hook(SESSION_START_HOOK, {"cwd": str(proj)}, fake_home=fake_home)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    ctx = data["hookSpecificOutput"]["additionalContext"]
    assert "Start immediately" not in ctx


def test_r10_session_start_auto_continues_when_active(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_managed_project(tmp_path / "proj")
    (proj / ".agent-hub" / "manifest.json").write_text(
        json.dumps({"name": "test-proj", "tier": "small", "session_start_mode": "auto_continue"}),
        encoding="utf-8",
    )
    (proj / ".agent-hub" / "state.json").write_text(
        json.dumps(
            {
                "active_task": {"id": "T2", "title": "Active task", "status": "in_progress"},
                "auto_checkpoint": {"is_dirty": False, "last_test_status": "PASS"},
            }
        ),
        encoding="utf-8",
    )

    proc = _run_hook(SESSION_START_HOOK, {"cwd": str(proj)}, fake_home=fake_home)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    ctx = data["hookSpecificOutput"]["additionalContext"]
    assert "Start immediately" in ctx


def test_r08_codex_stop_worktree_writes_worker_file_only(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    main_root = _make_managed_project(tmp_path / "repo")
    main_state = main_root / ".agent-hub" / "state.json"
    original_state = json.dumps({"active_task": {"id": "MAIN", "title": "Main task", "status": "in_progress"}})
    main_state.write_text(original_state, encoding="utf-8")

    wt_dir = main_root / ".worktrees" / "task-42"
    wt_dir.mkdir(parents=True)

    proc = _run_hook(STOP_HOOK, {"cwd": str(wt_dir)}, fake_home=fake_home)
    assert proc.returncode == 0

    worker_file = main_root / ".agent-hub" / "workers" / "task-42.json"
    assert worker_file.exists()
    worker_data = json.loads(worker_file.read_text(encoding="utf-8"))
    assert worker_data["task_id"] == "task-42"
    assert "auto_checkpoint" in worker_data

    # Main repo state.json and STATE.md must remain untouched
    assert main_state.read_text(encoding="utf-8") == original_state
    assert not (main_root / ".agent-hub" / "STATE.md").exists()
