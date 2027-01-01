"""Tests for the interactive and non-interactive `hub setup` wizard."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_hub import cli
from agent_hub.config import load_global_config


@pytest.fixture(autouse=True)
def _force_english_for_legacy_assertions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARTISPANYA_LANG", "en")


def _fake_doctor_report(
    available_agents: tuple[str, ...] = ("codex", "claude"),
) -> dict[str, object]:
    agents: dict[str, dict[str, object]] = {}
    for name in ("codex", "claude", "antigravity", "opencode"):
        agents[name] = {
            "status": "AVAILABLE" if name in available_agents else "UNAVAILABLE",
            "path": f"/fake/{name}",
        }
    return {
        "agents": agents,
        "summary": {
            "available": len(available_agents),
            "degraded": 0,
            "unavailable": 4 - len(available_agents),
        },
    }


def test_hub_setup_interactive_declines_ui(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    inputs = iter(["2", "", "", "", "N"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    mock_sync = MagicMock(return_value={"sync_id": "s1", "profile": "safe", "agents": ["codex", "claude"]})
    mock_doctor = MagicMock(return_value=_fake_doctor_report(("codex", "claude")))
    mock_skill = MagicMock(side_effect=lambda plat: tmp_path / "skills" / plat / "SKILL.md")

    with patch.object(cli, "apply_sync", mock_sync), patch.object(
        cli, "run_doctor", mock_doctor
    ), patch("agent_hub.skill_loader.install_orchestration_skill", mock_skill), patch.object(
        cli.subprocess, "Popen"
    ) as mock_popen, patch.object(cli.webbrowser, "open") as mock_open:
        rc = cli.main(["setup"])

    assert rc == 0
    assert load_global_config()["install_mode"] == "project_only"
    mock_sync.assert_called_once_with(profile="safe", include_agents=["codex", "claude"])
    assert mock_skill.call_count == 2
    mock_popen.assert_not_called()
    mock_open.assert_not_called()

    out = capsys.readouterr().out
    assert "[1/4]" in out
    assert "[2/4]" in out
    assert "[3/4]" in out
    assert "[4/4]" in out
    assert "Setup complete:" in out
    assert "available=2, degraded=0, unavailable=2" in out
    assert "Next steps:" in out
    assert "new agent session" in out


def test_hub_setup_interactive_launches_ui_on_yes(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    inputs = iter(["4", "codex,opencode", "2", "y", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    mock_sync = MagicMock(return_value={"sync_id": "s2", "profile": "optimized", "agents": ["codex", "opencode"]})
    mock_doctor = MagicMock(return_value=_fake_doctor_report(("codex", "opencode")))
    mock_skill = MagicMock(side_effect=lambda plat: tmp_path / "skills" / plat / "SKILL.md")
    fake_proc = SimpleNamespace(pid=54321)

    with patch.object(cli, "apply_sync", mock_sync), patch.object(
        cli, "run_doctor", mock_doctor
    ), patch("agent_hub.skill_loader.install_orchestration_skill", mock_skill), patch.object(
        cli.subprocess, "Popen", return_value=fake_proc
    ) as mock_popen, patch.object(cli.webbrowser, "open") as mock_open:
        rc = cli.main(["setup"])

    assert rc == 0
    assert load_global_config()["install_mode"] == "global_shared"
    mock_sync.assert_called_once_with(profile="optimized", include_agents=["codex", "opencode"])
    # opencode is not in PLATFORM_SKILL_RELATIVE_DIRS, so only codex gets installed
    mock_skill.assert_called_once_with("codex")
    mock_popen.assert_called_once()
    mock_open.assert_called_once_with("http://127.0.0.1:8765/")

    out = capsys.readouterr().out
    assert "54321" in out
    assert "Skills skipped (unsupported target): opencode" in out
    assert "Next steps:" in out


def test_hub_setup_yes_json_non_interactive(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))

    def _boom(_prompt: str = "") -> str:
        raise AssertionError("input() must not be called in --yes / --json mode")

    monkeypatch.setattr("builtins.input", _boom)

    mock_sync = MagicMock(return_value={"sync_id": "s3", "profile": "safe", "agents": ["antigravity"]})
    mock_doctor = MagicMock(return_value=_fake_doctor_report(("antigravity",)))
    mock_skill = MagicMock(side_effect=lambda plat: tmp_path / "skills" / plat / "SKILL.md")

    with patch.object(cli, "apply_sync", mock_sync), patch.object(
        cli, "run_doctor", mock_doctor
    ), patch("agent_hub.skill_loader.install_orchestration_skill", mock_skill), patch.object(
        cli.subprocess, "Popen"
    ) as mock_popen:
        rc = cli.main(["setup", "--yes", "--json", "--no-skill"])

    assert rc == 0
    assert load_global_config()["install_mode"] == "global_prompt"
    mock_sync.assert_called_once_with(profile="safe", include_agents=["antigravity"])
    mock_skill.assert_not_called()
    mock_popen.assert_not_called()

    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "global_prompt"
    assert payload["selected_agents"] == ["antigravity"]
    assert payload["profile"] == "safe"
    assert payload["installed_skills"] == {}
    assert payload["health"] == {"available": 1, "degraded": 0, "unavailable": 3}
    assert payload["ui"] == {"started": False}
    assert isinstance(payload["next_steps"], list)
    assert len(payload["next_steps"]) == 2
    assert "new agent session" in payload["next_steps"][0]


def test_hub_setup_keyboard_interrupt_cancels_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))

    def _interrupt(_prompt: str = "") -> str:
        raise KeyboardInterrupt()

    monkeypatch.setattr("builtins.input", _interrupt)
    mock_sync = MagicMock()

    with patch.object(cli, "apply_sync", mock_sync):
        rc = cli.main(["setup"])

    assert rc == 130
    mock_sync.assert_not_called()
    captured = capsys.readouterr()
    assert "Setup cancelled." in captured.out
    assert "Traceback" not in captured.err


def test_hub_setup_eof_cancels_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))

    def _eof(_prompt: str = "") -> str:
        raise EOFError()

    monkeypatch.setattr("builtins.input", _eof)
    mock_sync = MagicMock()

    with patch.object(cli, "apply_sync", mock_sync):
        rc = cli.main(["setup"])

    assert rc == 130
    mock_sync.assert_not_called()
    assert "Setup cancelled." in capsys.readouterr().out


def test_hub_setup_no_agents_detected_prompts_manual_list(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    prompts: list[str] = []
    inputs = iter(["", "codex", "", "n", "n"])

    def _fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(inputs)

    monkeypatch.setattr("builtins.input", _fake_input)
    mock_sync = MagicMock(return_value={"sync_id": "s4", "profile": "safe", "agents": ["codex"]})
    mock_doctor = MagicMock(return_value=_fake_doctor_report(()))

    with patch.object(cli, "apply_sync", mock_sync), patch.object(cli, "run_doctor", mock_doctor):
        rc = cli.main(["setup"])

    assert rc == 0
    assert any("No agents detected automatically" in p for p in prompts)
    mock_sync.assert_called_once_with(profile="safe", include_agents=["codex"])


def test_hub_setup_cancel_at_step2_does_not_mutate_global_json(tmp_path: Path, monkeypatch, capsys) -> None:
    hub_home = tmp_path / "hub-home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    hub_home.mkdir(parents=True)
    global_json = hub_home / "global.json"
    original_bytes = json.dumps({"install_mode": "project_only", "ignored_projects": []}, indent=2).encode("utf-8")
    global_json.write_bytes(original_bytes)

    step_calls = 0

    def _cancel_on_step2(_prompt: str = "") -> str:
        nonlocal step_calls
        step_calls += 1
        if step_calls == 1:
            return "4"  # select global_shared in Step 1
        raise KeyboardInterrupt()  # cancel in Step 2

    monkeypatch.setattr("builtins.input", _cancel_on_step2)
    mock_sync = MagicMock()
    mock_doctor = MagicMock(return_value=_fake_doctor_report(("codex",)))

    with patch.object(cli, "apply_sync", mock_sync), patch.object(cli, "run_doctor", mock_doctor):
        rc = cli.main(["setup"])

    assert rc == 130
    assert global_json.read_bytes() == original_bytes
    mock_sync.assert_not_called()
    assert "Setup cancelled." in capsys.readouterr().out


def test_hub_setup_cancel_at_ui_prompt_reports_applied_mode(tmp_path: Path, monkeypatch, capsys) -> None:
    hub_home = tmp_path / "hub-home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    hub_home.mkdir(parents=True)
    global_json = hub_home / "global.json"
    global_json.write_text(
        json.dumps({"install_mode": "project_only", "ignored_projects": []}, indent=2),
        encoding="utf-8",
    )

    responses = iter(["4", "codex", "1", "n"])

    def _cancel_on_ui_prompt(_prompt: str = "") -> str:
        try:
            return next(responses)
        except StopIteration as exc:
            raise KeyboardInterrupt() from exc

    monkeypatch.setattr("builtins.input", _cancel_on_ui_prompt)
    mock_sync = MagicMock(return_value={"sync_id": "s5", "profile": "safe", "agents": ["codex"]})
    mock_doctor = MagicMock(return_value=_fake_doctor_report(("codex",)))
    mock_launch_ui = MagicMock()

    with (
        patch.object(cli, "apply_sync", mock_sync),
        patch.object(cli, "run_doctor", mock_doctor),
        patch.object(cli, "_launch_ui_background", mock_launch_ui),
    ):
        rc = cli.main(["setup"])

    assert rc == 130
    saved = json.loads(global_json.read_text(encoding="utf-8"))
    assert saved["install_mode"] == "global_shared"
    mock_sync.assert_called_once_with(profile="safe", include_agents=["codex"])
    mock_launch_ui.assert_not_called()
    out = capsys.readouterr().out
    assert "Setup changes were already applied" in out
    assert "mode: global_shared" in out
    assert "Setup cancelled." not in out
