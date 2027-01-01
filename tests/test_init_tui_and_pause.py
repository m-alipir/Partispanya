"""Unit tests for `hub init` / `hub setup` TUI wizard, validation, and `hub pause`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_hub import cli, state_manager
from agent_hub.config import DEFAULT_ROLE_MATRIX, load_global_config
from agent_hub.project_graph import init_project


@pytest.fixture(autouse=True)
def _force_english_for_legacy_assertions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARTISPANYA_LANG", "en")


class _FakeTTY:
    def isatty(self) -> bool:
        return True


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def test_hub_init_cancel_at_step2_leaves_zero_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_before = exclude_file.read_bytes() if exclude_file.is_file() else b""
    monkeypatch.setattr(sys, "stdin", _FakeTTY())

    calls = 0

    def _cancel_step2(_prompt: str = "") -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "1"
        raise KeyboardInterrupt()

    monkeypatch.setattr("builtins.input", _cancel_step2)

    rc = cli.main(["init", "--root", str(repo), "--no-clear"])
    assert rc == 130
    out = capsys.readouterr().out
    assert "Init cancelled." in out
    assert not (repo / ".agent-hub").exists()
    assert not (repo / ".codex").exists()
    exclude_after = exclude_file.read_bytes() if exclude_file.is_file() else b""
    assert exclude_after == exclude_before
    assert ".agent-hub/" not in exclude_after.decode("utf-8", errors="replace")


def test_hub_init_eof_at_step1_leaves_zero_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setattr(sys, "stdin", _FakeTTY())
    monkeypatch.setattr("builtins.input", MagicMock(side_effect=EOFError()))

    rc = cli.main(["init", "--root", str(repo), "--no-clear"])
    assert rc == 130
    assert "Init cancelled." in capsys.readouterr().out
    assert not (repo / ".agent-hub").exists()


def test_hub_init_existing_installation_preserves_custom_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    init_project(repo, sync_codex=False)

    manifest_path = repo / ".agent-hub" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["roles"]["codex"]["orchestrator"] = "custom-orch-model"
    manifest["roles"]["codex"]["worker"] = "custom-worker-model"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    monkeypatch.setattr(sys, "stdin", _FakeTTY())
    inputs = iter(["1", "", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    rc = cli.main(["init", "--root", str(repo), "--no-clear"])
    assert rc == 0

    out = capsys.readouterr().out
    assert "Existing Partispanya installation detected" in out
    assert "Keep current" in out
    assert "custom-worker-model" in out

    after = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after["roles"]["codex"]["orchestrator"] == "custom-orch-model"
    assert after["roles"]["codex"]["worker"] == "custom-worker-model"
    assert after["roles"]["codex"]["expert"] == DEFAULT_ROLE_MATRIX["codex"]["expert"]


def test_hub_init_dynamic_step_headers_and_clear_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    class _FakeTTYOut:
        def __init__(self) -> None:
            self.chunks: list[str] = []

        def isatty(self) -> bool:
            return True

        def write(self, data: str) -> int:
            self.chunks.append(data)
            return len(data)

        def flush(self) -> None:
            return None

    monkeypatch.setattr(sys, "stdin", _FakeTTY())

    # 3-step standard flow (no --configure)
    inputs_3 = iter(["1", "1", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs_3))
    assert cli.main(["init", "--root", str(repo), "--no-clear"]) == 0
    out_3 = capsys.readouterr().out
    assert "Partispanya Init  [1/3]" in out_3
    assert "Partispanya Init  [2/3]" in out_3
    assert "Partispanya Init  [3/3]" in out_3
    assert "[4/4]" not in out_3

    # 4-step --configure flow
    inputs_4 = iter(["1", "1", "n", "5"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs_4))
    assert cli.main(["init", "--root", str(repo), "--configure", "--no-clear"]) == 0
    out_4 = capsys.readouterr().out
    assert "Partispanya Init  [1/4]" in out_4
    assert "Partispanya Init  [2/4]" in out_4
    assert "Partispanya Init  [3/4]" in out_4
    assert "Partispanya Init  [4/4]" in out_4

    # Verify _clear_screen emits ANSI sequence only when TTY + enabled
    fake_out = _FakeTTYOut()
    monkeypatch.setattr(sys, "stdout", fake_out)
    cli._clear_screen(enabled=False)
    assert fake_out.chunks == []
    cli._clear_screen(enabled=True)
    assert "\033[2J\033[H" in "".join(fake_out.chunks)


def test_hub_init_invalid_inputs_warn_and_retry_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setattr(sys, "stdin", _FakeTTY())

    # Invalid inputs followed by valid choices
    inputs = iter(["99", "abc", "1", "maybe", "1", "maybe", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    rc = cli.main(["init", "--root", str(repo), "--no-clear"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Warning: Unrecognized platform '99'" in out
    assert "Warning: Unrecognized platform 'abc'" in out
    assert "Warning: Unrecognized choice 'maybe'" in out

    # Exhausting max 3 attempts falls back safely to default
    repo2 = tmp_path / "repo2"
    _init_git_repo(repo2)
    inputs_fallback = iter(["99", "88", "77", "1", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs_fallback))
    rc2 = cli.main(["init", "--root", str(repo2), "--no-clear"])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "Using default: Codex." in out2


def test_hub_setup_invalid_inputs_warn_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    monkeypatch.setattr(sys, "stdin", _FakeTTY())

    inputs = iter(["99", "2", "bogus", "codex", "maybe", "1", "maybe", "n", "maybe", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    mock_sync = MagicMock(return_value={"sync_id": "s1", "profile": "safe", "agents": ["codex"]})
    mock_doctor = MagicMock(
        return_value={
            "agents": {
                "codex": {"status": "AVAILABLE", "path": "/fake/codex"},
                "claude": {"status": "UNAVAILABLE", "path": "/fake/claude"},
                "antigravity": {"status": "UNAVAILABLE", "path": "/fake/ag"},
                "opencode": {"status": "UNAVAILABLE", "path": "/fake/oc"},
            },
            "summary": {"available": 1, "degraded": 0, "unavailable": 3},
        }
    )

    with patch.object(cli, "apply_sync", mock_sync), patch.object(cli, "run_doctor", mock_doctor):
        rc = cli.main(["setup", "--no-clear"])

    assert rc == 0
    assert load_global_config()["install_mode"] == "project_only"
    mock_sync.assert_called_once_with(profile="safe", include_agents=["codex"])
    out = capsys.readouterr().out
    assert "Partispanya Setup  [1/4]" in out
    assert "Warning:" in out


def test_hub_pause_requires_initialized_hub(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_dir = tmp_path / "uninit"
    empty_dir.mkdir()

    rc_text = cli.main(["pause", "--root", str(empty_dir)])
    assert rc_text == 1
    err = capsys.readouterr().err
    assert ".agent-hub" in err

    rc_json = cli.main(["pause", "--root", str(empty_dir), "--json"])
    assert rc_json == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert ".agent-hub" in payload["error"]


def test_hub_pause_updates_state_and_renders_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    init_project(repo, sync_codex=False)

    state_manager.update_state_fields(
        repo,
        active_task={
            "id": "T9",
            "title": "Implement hub pause",
            "status": "in_progress",
            "retry_count": 1,
        },
    )
    (repo / "dirty.txt").write_text("wip\n", encoding="utf-8")

    rc = cli.main(["pause", "--root", str(repo), "--note", "oyuna giriyorum"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Branch : main" in out
    assert "Dirty  : 1 file(s)" in out
    assert "Status : paused" in out
    assert "Note   : oyuna giriyorum" in out
    assert "STATE.md updated — safe to switch to a new chat." in out

    saved = state_manager.load_state(repo)
    assert saved["active_task"]["status"] == "paused"
    assert saved["active_task"]["pause_note"] == "oyuna giriyorum"
    assert saved["active_task"].get("paused_at")
    assert saved["auto_checkpoint"]["git_branch"] == "main"
    assert saved["auto_checkpoint"]["is_dirty"] is True

    state_md = (repo / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
    assert "[paused]" in state_md
    assert "Pause Note: oyuna giriyorum" in state_md
    assert len(state_md.splitlines()) <= state_manager.MAX_STATE_MD_LINES


def test_hub_pause_json_on_idle_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub-home"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    init_project(repo, sync_codex=False)

    rc = cli.main(["pause", "--root", str(repo), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["status"] == "paused"
    assert payload["paused_at"]
    assert payload["git_branch"] == "main"
    assert payload["dirty_files_count"] == 0
