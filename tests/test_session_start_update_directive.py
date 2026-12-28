"""Unit tests for SessionStart auto-update directive in Antigravity and Codex."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ANTIGRAVITY_HOOK = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"
CODEX_SESSION_START = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"


def _init_project(project_dir: Path) -> None:
    hub_dir = project_dir / ".agent-hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "preset": "balanced",
                "session_start_mode": "passive_brief",
                "role_policies": {"researcher": "default"},
            }
        ),
        encoding="utf-8",
    )
    (hub_dir / "STATE.md").write_text("# State\n- Working on demo", encoding="utf-8")


def _run_antigravity(hub_home: Path, cwd: Path) -> tuple[dict, list[dict]]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    proc = subprocess.run(
        [sys.executable, str(ANTIGRAVITY_HOOK), "--session-start"],
        input=json.dumps({"cwd": str(cwd), "hook_event_name": "SessionStart"}),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    out = json.loads(proc.stdout) if proc.stdout.strip() else {}
    log_path = hub_home / "logs" / "hooks.jsonl"
    logs = []
    if log_path.is_file():
        logs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return out, logs


def _run_codex(hub_home: Path, cwd: Path) -> tuple[dict, list[dict]]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    proc = subprocess.run(
        ["node", str(CODEX_SESSION_START)],
        input=json.dumps({"cwd": str(cwd), "hook_event_name": "SessionStart"}),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    out = json.loads(proc.stdout) if proc.stdout.strip() else {}
    log_path = hub_home / "logs" / "hooks.jsonl"
    logs = []
    if log_path.is_file():
        logs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return out, logs


def test_antigravity_emits_top_priority_update_directive_in_project(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    hub_home.mkdir()
    (hub_home / "update_check.json").write_text(
        json.dumps(
            {
                "current_version": "0.2.3",
                "latest_version": "0.3.0",
                "update_available": True,
                "update_command": "hub update",
            }
        ),
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    _init_project(project)

    out, logs = _run_antigravity(hub_home, project)
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg.startswith("## Update Available (ACTION REQUIRED FIRST)")
    assert "TOP PRIORITY" in msg
    assert "v0.2.3 -> v0.3.0" in msg
    assert "`hub update`" in msg
    assert msg.index("Update Available") < msg.index("# State")
    assert logs[-1]["update_available"] is True
    assert logs[-1]["latest_version"] == "0.3.0"


def test_codex_emits_top_priority_update_directive_in_project(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    hub_home.mkdir()
    (hub_home / "update_check.json").write_text(
        json.dumps(
            {
                "current_version": "0.2.3",
                "latest_version": "0.3.0",
                "update_available": True,
                "update_command": "hub update",
            }
        ),
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    _init_project(project)

    out, logs = _run_codex(hub_home, project)
    msg = out["hookSpecificOutput"]["additionalContext"]
    assert msg.startswith("## Update Available (ACTION REQUIRED FIRST)")
    assert "TOP PRIORITY" in msg
    assert "v0.2.3 -> v0.3.0" in msg
    assert "`hub update`" in msg
    assert msg.index("Update Available") < msg.index("# State")
    assert logs[-1]["update_available"] is True
    assert logs[-1]["latest_version"] == "0.3.0"


def test_both_detect_newer_semver_without_boolean_flag(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    hub_home.mkdir()
    (hub_home / "update_check.json").write_text(
        json.dumps(
            {
                "current_version": "0.2.3",
                "latest_version": "0.2.10",
            }
        ),
        encoding="utf-8",
    )
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()

    agy_out, agy_logs = _run_antigravity(hub_home, plain_dir)
    agy_msg = agy_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "v0.2.3 -> v0.2.10" in agy_msg
    assert "hub update" in agy_msg
    assert agy_logs[-1]["update_available"] is True

    codex_out, codex_logs = _run_codex(hub_home, plain_dir)
    codex_msg = codex_out["hookSpecificOutput"]["additionalContext"]
    assert "v0.2.3 -> v0.2.10" in codex_msg
    assert "hub update" in codex_msg
    assert codex_logs[-1]["update_available"] is True


def test_both_omit_update_directive_when_up_to_date(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    hub_home.mkdir()
    (hub_home / "update_check.json").write_text(
        json.dumps(
            {
                "current_version": "0.2.3",
                "latest_version": "0.2.3",
                "update_available": False,
                "update_command": "hub update",
            }
        ),
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    _init_project(project)

    agy_out, agy_logs = _run_antigravity(hub_home, project)
    assert "Update Available" not in agy_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert agy_logs[-1]["update_available"] is False

    codex_out, codex_logs = _run_codex(hub_home, project)
    assert "Update Available" not in codex_out["hookSpecificOutput"]["additionalContext"]
    assert codex_logs[-1]["update_available"] is False
