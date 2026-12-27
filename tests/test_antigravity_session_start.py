from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN_GUARD = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"


def _run_hook(flag: str, payload: dict, fake_home: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    return subprocess.run(
        [sys.executable, str(TOKEN_GUARD), flag],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )


def _read_logs(fake_home: Path) -> list[dict]:
    log_path = fake_home / ".agent-hub" / "logs" / "hooks.jsonl"
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_home_dir_with_agent_hub_is_ignored(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    hub_dir = fake_home / ".agent-hub"
    hub_dir.mkdir(parents=True)
    (hub_dir / "STATE.md").write_text("# Stray Home State\n", encoding="utf-8")
    (hub_dir / "state.json").write_text(json.dumps({"active_task": "should-not-inject"}), encoding="utf-8")
    (hub_dir / "manifest.json").write_text(json.dumps({"session_start_mode": "auto_continue"}), encoding="utf-8")

    proc = _run_hook("--session-start", {"cwd": str(fake_home)}, fake_home)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {}

    logs = _read_logs(fake_home)
    assert len(logs) == 1
    assert logs[0]["project_root"] is None
    assert logs[0]["session_start_mode"] == "none"
    assert isinstance(logs[0]["duration_ms"], (int, float))

    stop_proc = _run_hook("--stop", {"cwd": str(fake_home)}, fake_home)
    assert stop_proc.returncode == 0
    assert json.loads(stop_proc.stdout) == {"decision": "allow"}
    assert _read_logs(fake_home)[-1]["state_md"] is False


def test_dir_with_agent_hub_but_no_manifest_returns_empty(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    proj = tmp_path / "no-manifest-proj"
    hub_dir = proj / ".agent-hub"
    hub_dir.mkdir(parents=True)
    (hub_dir / "STATE.md").write_text("# No Manifest\n", encoding="utf-8")

    proc = _run_hook("--session-start", {"cwd": str(proj)}, fake_home)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {}

    logs = _read_logs(fake_home)
    assert logs[-1]["project_root"] is None
    assert logs[-1]["context_chars"] == 0


def test_real_project_defaults_to_passive_brief(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    proj = tmp_path / "real-proj"
    hub_dir = proj / ".agent-hub"
    hub_dir.mkdir(parents=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps({"schema_version": 2, "preset": "standard", "role_policies": {"researcher": {}}}),
        encoding="utf-8",
    )
    (hub_dir / "STATE.md").write_text("# STATE\n- Active: Demo\n", encoding="utf-8")
    (hub_dir / "state.json").write_text(json.dumps({"active_task": {"title": "Demo"}}), encoding="utf-8")

    proc = _run_hook("--session-start", {"cwd": str(proj)}, fake_home)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Passive Brief" in msg
    assert "Smart Auto-Continue" not in msg

    logs = _read_logs(fake_home)
    entry = logs[-1]
    assert Path(entry["project_root"]).resolve() == proj.resolve()
    assert entry["session_start_mode"] == "passive_brief"
    assert isinstance(entry["duration_ms"], (int, float))


def test_explicit_auto_continue_still_works(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    proj = tmp_path / "auto-proj"
    hub_dir = proj / ".agent-hub"
    hub_dir.mkdir(parents=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps({
            "schema_version": 2,
            "preset": "standard",
            "session_start_mode": "auto_continue",
            "role_policies": {"researcher": {}},
        }),
        encoding="utf-8",
    )
    (hub_dir / "state.json").write_text(json.dumps({"active_task": "Resume T1"}), encoding="utf-8")

    proc = _run_hook("--session-start", {"cwd": str(proj)}, fake_home)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Smart Auto-Continue" in msg
    assert "Resume T1" in msg

    logs = _read_logs(fake_home)
    entry = logs[-1]
    assert Path(entry["project_root"]).resolve() == proj.resolve()
    assert entry["session_start_mode"] == "auto_continue"
    assert isinstance(entry["duration_ms"], (int, float))
