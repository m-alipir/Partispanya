"""Tests for tier-aware sub-agent concurrency caps and project .codex/config.toml sync."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agent_hub.config import (
    TIER_PRESETS,
    detect_project_tier,
    load_project_config,
    set_project_max_workers,
    set_project_tier,
)
from agent_hub.presets import DEFAULT_USER_HARD_LIMITS, apply_agent_tuning
from agent_hub.project_graph import init_project
from agent_hub.sync_manager import sync_project_codex_concurrency
from agent_hub.ui_server import create_app


def _run_hub(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_hub.cli", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )


def test_tier_preset_caps_and_default_user_hard_limits(tmp_path: Path) -> None:
    assert TIER_PRESETS["small"].max_parallel_workers_cap == 3
    assert TIER_PRESETS["medium"].max_parallel_workers_cap == 6
    assert TIER_PRESETS["large"].max_parallel_workers_cap == 10
    assert DEFAULT_USER_HARD_LIMITS["max_parallel_workers_cap"] == 4

    game_dir = tmp_path / "my_game"
    (game_dir / "Assets").mkdir(parents=True)
    (game_dir / "ProjectSettings").mkdir(parents=True)
    cfg = detect_project_tier(game_dir)
    assert cfg.is_game_project is True
    assert cfg.tier == "large"
    assert cfg.limits.max_parallel_workers_cap == 10


def test_sync_project_codex_concurrency_preserves_toml_and_validates(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".codex" / "config.toml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        'model = "gpt-5"\n'
        "\n"
        "[features]\n"
        "shell_tool = true\n"
        "\n"
        "[agents]\n"
        'default_mode = "worker"\n'
        "max_concurrent_threads_per_session = 2  # existing comment\n"
        "\n"
        "[mcp_servers.custom]\n"
        'command = "echo"\n',
        encoding="utf-8",
    )

    res = sync_project_codex_concurrency(tmp_path, 7)
    assert res["ok"] is True
    assert res["created"] is False
    assert res["changed"] is True
    assert res["max_concurrent_threads_per_session"] == 7

    text = cfg_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed["model"] == "gpt-5"
    assert parsed["features"]["shell_tool"] is True
    assert parsed["agents"]["default_mode"] == "worker"
    assert parsed["agents"]["max_concurrent_threads_per_session"] == 7
    assert parsed["mcp_servers"]["custom"]["command"] == "echo"
    assert "# existing comment" in text


def test_sync_project_codex_concurrency_local_only_git_exclude(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True)

    res = sync_project_codex_concurrency(tmp_path, 5, local_only=True)
    assert res["ok"] is True
    assert res["created"] is True
    assert res["git_excluded"] is True

    exclude_file = tmp_path / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    assert ".codex/config.toml" in exclude_file.read_text(encoding="utf-8")

    # If file is tracked in git, local_only must not claim/add exclusion for it.
    tracked_dir = tmp_path / "tracked_repo"
    tracked_dir.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(tracked_dir), check=True)
    cfg_file = tracked_dir / ".codex" / "config.toml"
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text("[agents]\nmax_concurrent_threads_per_session = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", ".codex/config.toml"], cwd=str(tracked_dir), check=True)

    res2 = sync_project_codex_concurrency(tracked_dir, 8, local_only=True)
    assert res2["ok"] is True
    assert res2["git_excluded"] is False
    parsed = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
    assert parsed["agents"]["max_concurrent_threads_per_session"] == 8


def test_set_project_max_workers_and_tier_preserve_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    init_project(tmp_path, local_only=False, sync_codex=False)
    manifest_path = tmp_path / ".agent-hub" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["preset"] = "economy"
    manifest["roles"] = {"codex": {"orchestrator": "custom-orch", "expert": "custom-exp", "worker": "custom-wrk"}}
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    updated = set_project_max_workers(tmp_path, 9, sync_codex=True)
    assert updated.limits.max_parallel_workers_cap == 9

    after = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after["preset"] == "economy"
    assert after["roles"]["codex"]["orchestrator"] == "custom-orch"
    assert after["limits"]["max_parallel_workers_cap"] == 9
    assert after["user_hard_limits"]["max_parallel_workers_cap"] == 9

    codex_cfg = tmp_path / ".codex" / "config.toml"
    assert codex_cfg.is_file()
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 9

    # set_project_tier updates cap and auto-syncs existing .codex/config.toml
    tiered = set_project_tier(tmp_path, "medium")
    assert tiered.tier == "medium"
    assert tiered.limits.max_parallel_workers_cap == 6
    after_tier = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after_tier["preset"] == "economy"
    assert after_tier["roles"]["codex"]["orchestrator"] == "custom-orch"
    assert after_tier["user_hard_limits"]["max_parallel_workers_cap"] == 6
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 6

    with pytest.raises(ValueError):
        set_project_max_workers(tmp_path, 0)
    with pytest.raises(ValueError):
        set_project_max_workers(tmp_path, 17)
    with pytest.raises(ValueError):
        set_project_max_workers(tmp_path, True)  # type: ignore[arg-type]


def test_agent_tuning_still_blocked_from_raising_user_hard_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    init_project(tmp_path, local_only=False, max_workers=3, sync_codex=False)
    manifest_path = tmp_path / ".agent-hub" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    updated, rejected = apply_agent_tuning(
        manifest,
        {
            "max_parallel_workers_cap": 10,
            "user_hard_limits": {"max_parallel_workers_cap": 8},
            "max_parallel_workers": 5,
        },
    )
    rejected_fields = {item["field"] for item in rejected}
    assert "max_parallel_workers_cap" in rejected_fields
    assert "user_hard_limits.max_parallel_workers_cap" in rejected_fields
    assert "max_parallel_workers" in rejected_fields
    assert updated["user_hard_limits"]["max_parallel_workers_cap"] == 3


def test_cli_init_and_limits_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    project = tmp_path / "proj"
    project.mkdir()

    r_init = _run_hub("init", "--root", str(project), "--yes", "--max-workers", "5", "--json")
    assert r_init.returncode == 0, r_init.stderr
    init_data = json.loads(r_init.stdout)
    assert init_data["max_parallel_workers_cap"] == 5

    codex_cfg = project / ".codex" / "config.toml"
    assert codex_cfg.is_file()
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 5

    r_limits = _run_hub("limits", "--project", str(project), "--max-workers", "8", "--json")
    assert r_limits.returncode == 0, r_limits.stderr
    lim_data = json.loads(r_limits.stdout)
    assert lim_data["max_parallel_workers_cap"] == 8
    assert lim_data["codex_synced"] is True
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 8

    r_tier = _run_hub("limits", "--project", str(project), "--tier", "small", "--no-codex-sync", "--json")
    assert r_tier.returncode == 0, r_tier.stderr
    tier_data = json.loads(r_tier.stdout)
    assert tier_data["tier"] == "small"
    assert tier_data["max_parallel_workers_cap"] == 3
    assert tier_data["codex_synced"] is False
    # --no-codex-sync kept previous .codex/config.toml untouched
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 8

    r_bad = _run_hub("limits", "--project", str(project), "--max-workers", "99", "--json")
    assert r_bad.returncode == 2


def test_ui_api_projects_limits_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.testclient import TestClient

    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    project = tmp_path / "ui_proj"
    project.mkdir()
    init_project(project, local_only=False, sync_codex=False)

    app = create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    hdrs = {"Origin": "http://127.0.0.1:8765"}

    r_get = client.get("/api/projects")
    assert r_get.status_code == 200
    projects = r_get.json()["projects"]
    entry = next(p for p in projects if Path(p["root"]).resolve() == project.resolve())
    assert entry["max_parallel_workers_cap"] == 3

    r_post = client.post(
        "/api/projects/limits",
        json={"root": str(project), "max_workers": 7},
        headers=hdrs,
    )
    assert r_post.status_code == 200
    data = r_post.json()
    assert data["ok"] is True
    assert data["max_parallel_workers_cap"] == 7
    assert load_project_config(project).limits.max_parallel_workers_cap == 7

    codex_cfg = project / ".codex" / "config.toml"
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 7

    r_tier = client.post(
        "/api/projects/tier",
        json={"root": str(project), "tier": "large"},
        headers=hdrs,
    )
    assert r_tier.status_code == 200
    assert r_tier.json()["max_parallel_workers_cap"] == 10
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["agents"]["max_concurrent_threads_per_session"] == 10

    r_bad = client.post(
        "/api/projects/limits",
        json={"root": str(project), "max_workers": 20},
        headers=hdrs,
    )
    assert r_bad.status_code == 400
