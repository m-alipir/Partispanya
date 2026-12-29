"""Tests for `agent_hub.updater`, `hub update`, `hub --version`, and `/api/version`."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from agent_hub import __version__, cli, ui_server, updater


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, object], status: int = 200) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
        self.status = status

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def test_semver_compare() -> None:
    assert updater.is_newer_version("v0.2.1", "0.2.0") is True
    assert updater.is_newer_version("0.3.0", "0.2.0") is True
    assert updater.is_newer_version("1.0.0", "0.9.9") is True
    assert updater.is_newer_version("v0.2.0", "0.2.0") is False
    assert updater.is_newer_version("0.1.9", "0.2.0") is False
    assert updater.is_newer_version(None, "0.2.0") is False
    assert updater.is_newer_version("invalid", "0.2.0") is False


def test_check_for_updates_caches_24h(tmp_path: Path) -> None:
    cache_file = tmp_path / "update_check.json"
    calls = 0

    def _fake_open(_req: object, timeout: float = 2.5) -> _FakeHTTPResponse:
        nonlocal calls
        calls += 1
        assert timeout == 2.5
        return _FakeHTTPResponse(
            {
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/m-alipir/Partispanya/releases/tag/v9.9.9",
                "body": "Big release",
            }
        )

    first = updater.check_for_updates(cache_path=cache_file, opener=_fake_open)
    assert calls == 1
    assert first["current_version"] == __version__
    assert first["latest_version"] == "9.9.9"
    assert first["update_available"] is True
    assert first["status"] == "ok"
    assert first["update_command"] == "hub update"
    assert cache_file.is_file()

    # Fresh cache: no network call
    second = updater.check_for_updates(cache_path=cache_file, opener=_fake_open)
    assert calls == 1
    assert second["latest_version"] == "9.9.9"

    # force=True bypasses cache
    third = updater.check_for_updates(force=True, cache_path=cache_file, opener=_fake_open)
    assert calls == 2
    assert third["status"] == "ok"

    # Expired cache triggers network call
    stale = json.loads(cache_file.read_text(encoding="utf-8"))
    stale["checked_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    cache_file.write_text(json.dumps(stale), encoding="utf-8")
    updater.check_for_updates(cache_path=cache_file, opener=_fake_open)
    assert calls == 3


def test_check_for_updates_offline_fallback(tmp_path: Path) -> None:
    cache_file = tmp_path / "update_check.json"

    def _fail_404(_req: object, timeout: float = 2.5) -> _FakeHTTPResponse:
        raise urllib.error.HTTPError(updater.RELEASES_API_URL, 404, "Not Found", None, None)

    res = updater.check_for_updates(cache_path=cache_file, opener=_fail_404)
    assert res["status"] == "unavailable"
    assert res["update_available"] is False
    assert res["latest_version"] is None
    assert res["current_version"] == __version__
    assert res["update_command"] == "hub update"


def test_run_self_update_dry_run_git_checkout(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / ".git").mkdir(parents=True)
    (fake_repo / "pyproject.toml").write_text("[project]\nname='agent-hub'\n", encoding="utf-8")

    with patch.object(
        updater, "detect_install_mode", return_value=("git_checkout", fake_repo)
    ), patch.object(
        updater,
        "check_for_updates",
        return_value={"current_version": __version__, "latest_version": "99.0.0", "update_available": True, "status": "ok"},
    ), patch.object(updater.subprocess, "run") as mock_run:
        res = updater.run_self_update(dry_run=True, project_root=tmp_path)

    mock_run.assert_not_called()
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["install_mode"] == "git_checkout"
    assert ["git", "pull", "--ff-only"] in res["commands"]
    assert any("pip" in cmd and "-e" in cmd for cmd in res["commands"])


def test_run_self_update_dry_run_pip_install(tmp_path: Path) -> None:
    with patch.object(
        updater, "detect_install_mode", return_value=("pip", None)
    ), patch.object(
        updater,
        "check_for_updates",
        return_value={"current_version": __version__, "latest_version": "99.0.0", "update_available": True, "status": "ok"},
    ), patch.object(updater.subprocess, "run") as mock_run:
        res = updater.run_self_update(dry_run=True, no_sync=True, project_root=tmp_path)

    mock_run.assert_not_called()
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["install_mode"] == "pip"
    assert res["planned_sync"] == []
    assert any(updater.GIT_INSTALL_SPEC in cmd for cmd in res["commands"])


def test_cli_version_and_update_dry_run_json(capsys) -> None:
    try:
        cli.main(["--version"])
        raise AssertionError("--version should exit with code 0")
    except SystemExit as exc:
        assert exc.code == 0
    assert __version__ in capsys.readouterr().out

    with patch.object(
        cli,
        "run_self_update",
        return_value={
            "ok": True,
            "action": "dry_run",
            "dry_run": True,
            "install_mode": "git_checkout",
            "commands": [["git", "pull", "--ff-only"]],
            "planned_sync": [],
            "check": {"current_version": __version__, "status": "unavailable"},
        },
    ):
        rc = cli.main(["update", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True


def test_doctor_install_delegates_to_sync_manager_and_shows_cached_update(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    hub_home = tmp_path / "hub-home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    hub_home.mkdir(parents=True)
    (hub_home / "update_check.json").write_text(
        json.dumps(
            {
                "current_version": __version__,
                "latest_version": "9.0.0",
                "update_available": True,
                "release_url": "https://example.com/release",
                "release_notes": "notes",
                "status": "ok",
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "update_command": "hub update",
            }
        ),
        encoding="utf-8",
    )

    mock_sync = MagicMock(return_value={"sync_id": "doc-sync-1", "agents": ["codex"]})
    mock_doctor = MagicMock(
        return_value={
            "python": "3.11",
            "hub_home": str(hub_home),
            "project_tier": "small",
            "project_manifest": None,
            "graphify_health": {"status": "missing", "node_count": 0, "edge_count": 0, "stale": False},
            "binaries": {},
            "agents": {},
        }
    )

    with patch.object(cli, "apply_sync", mock_sync), patch.object(cli, "run_doctor", mock_doctor):
        rc = cli.main(["doctor", "--install"])

    assert rc == 0
    mock_sync.assert_called_once_with(include_agents=["codex"])
    out = capsys.readouterr().out
    assert "sync_manager" in out
    assert "Update available:" in out
    assert "9.0.0" in out


def test_ui_health_and_version_endpoints() -> None:
    client = TestClient(ui_server.create_app())
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["version"] == __version__

    with patch.object(
        ui_server,
        "check_for_updates",
        return_value={
            "current_version": __version__,
            "latest_version": "0.3.0",
            "update_available": True,
            "release_url": None,
            "release_notes": "",
            "status": "ok",
            "checked_at": "2026-12-27T00:00:00+00:00",
            "update_command": "hub update",
        },
    ) as mock_check:
        resp = client.get("/api/version?force=1")
    assert resp.status_code == 200
    mock_check.assert_called_once_with(force=True)
    assert resp.json()["latest_version"] == "0.3.0"


def test_detect_project_tier_skips_home_dir_walk() -> None:
    from agent_hub import config

    with patch.object(config.os, "walk") as mock_walk:
        cfg = config.detect_project_tier(Path.home())

    mock_walk.assert_not_called()
    assert cfg.tier == "small"
    assert cfg.source_file_count == 0
    assert cfg.is_game_project is False


def test_run_self_update_emits_progress_and_commits_without_run_doctor(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from agent_hub import doctor, project_graph, skill_loader, sync_manager

    fake_repo = tmp_path / "repo"
    (fake_repo / ".git").mkdir(parents=True)
    (fake_repo / "pyproject.toml").write_text("[project]\nname='agent-hub'\n", encoding="utf-8")

    project_dir = tmp_path / "proj"
    manifest_dir = project_dir / ".agent-hub"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(json.dumps({"tier": "small"}), encoding="utf-8")

    rev_parse_outputs = iter(["abc1234\n", "def5678\n"])

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        assert kwargs.get("timeout") == 120
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["git", "rev-parse", "--short"]:
            return SimpleNamespace(returncode=0, stdout=next(rev_parse_outputs), stderr="")
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

    progress_events: list[str] = []

    with patch.object(
        updater, "detect_install_mode", return_value=("git_checkout", fake_repo)
    ), patch.object(
        updater,
        "check_for_updates",
        return_value={"current_version": __version__, "latest_version": "99.0.0", "update_available": True, "status": "ok"},
    ), patch.object(
        updater.subprocess, "run", side_effect=_fake_run
    ), patch.object(
        doctor, "run_doctor", side_effect=AssertionError("run_doctor must not be called")
    ), patch.object(
        doctor,
        "probe_agent_configs",
        return_value={"codex": {"status": "AVAILABLE"}, "claude": {"status": "UNAVAILABLE"}},
    ), patch.object(
        sync_manager, "apply_sync", return_value={"agents": ["codex"]}
    ), patch.object(
        skill_loader, "install_orchestration_skill", return_value=tmp_path / "SKILL.md"
    ), patch.object(
        project_graph, "init_project", return_value={"upgraded": False}
    ):
        res = updater.run_self_update(
            project_root=project_dir,
            on_progress=progress_events.append,
        )

    assert res["ok"] is True
    assert res["updated"] is True
    assert res["commit_before"] == "abc1234"
    assert res["commit_after"] == "def5678"
    assert progress_events == [
        "Checking for updates...",
        "Updating package...",
        "Syncing agents & skills...",
        "Upgrading project manifest...",
    ]
    assert res["post_sync"]["installed_agents"] == ["codex"]


def test_run_self_update_skips_when_ahead_or_equal(tmp_path: Path, capsys) -> None:
    with patch.object(
        updater, "detect_install_mode", return_value=("pip", None)
    ), patch.object(
        updater,
        "check_for_updates",
        return_value={
            "current_version": "0.2.2",
            "latest_version": "v0.2.0",
            "update_available": False,
            "status": "ok",
        },
    ), patch.object(updater.subprocess, "run") as mock_run:
        res = updater.run_self_update(project_root=tmp_path)

    mock_run.assert_not_called()
    assert res["ok"] is True
    assert res["action"] == "up_to_date"
    assert res["updated"] is False

    # Verify CLI prints clear message and exits 0 without running pip install
    with patch.object(
        updater, "detect_install_mode", return_value=("pip", None)
    ), patch.object(
        updater,
        "check_for_updates",
        return_value={
            "current_version": "0.2.2",
            "latest_version": "v0.2.0",
            "update_available": False,
            "status": "ok",
        },
    ), patch.object(updater.subprocess, "run") as mock_run_cli:
        rc = cli.main(["update", "--no-sync"])

    mock_run_cli.assert_not_called()
    assert rc == 0
    out = capsys.readouterr().out
    assert "Already up to date (installed: 0.2.2, latest release: v0.2.0)." in out
