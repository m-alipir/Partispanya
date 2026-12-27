"""Tests for P0.5 fixes: R08, R09, R10-py, R13-dict, R16, E02, E03, E05, E06, E07."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from agent_hub import skill_loader, state_manager, sync_manager, ui_server, worktree_manager


# ---------------------------------------------------------------------------
# R16 / E07: _atomic_write_text & _safe_read_json
# ---------------------------------------------------------------------------

def test_atomic_write_text_retries_on_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "data.json"
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("simulated Windows lock")
        real_replace(src, dst)

    monkeypatch.setattr(state_manager.os, "replace", flaky_replace)

    state_manager._atomic_write_text(target, '{"ok": true}\n', retry_delay=0.001)
    assert attempts["count"] == 3
    assert target.read_text(encoding="utf-8") == '{"ok": true}\n'
    assert not list(tmp_path.glob("*.tmp"))


def test_safe_read_json_backs_up_corrupt_file(tmp_path: Path) -> None:
    corrupt = tmp_path / "state.json"
    corrupt.write_text("{not valid json", encoding="utf-8")

    result = state_manager._safe_read_json(corrupt, {"fallback": True})
    assert result == {"fallback": True}

    backups = list(tmp_path.glob("state.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not valid json"


def test_load_state_backs_up_corrupt_state_json(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".agent-hub"
    hub_dir.mkdir()
    state_json = hub_dir / "state.json"
    state_json.write_text("{bad json", encoding="utf-8")

    loaded = state_manager.load_state(tmp_path)
    assert loaded == state_manager.default_state()
    assert len(list(hub_dir.glob("state.json.corrupt.*"))) == 1


# ---------------------------------------------------------------------------
# R10-py: build_session_start_briefing skips Resume for non-resumable statuses
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["done", "completed", "cancelled", "blocked", "paused"])
def test_session_start_briefing_skips_resume_for_terminal_status(
    tmp_path: Path, status: str
) -> None:
    state_manager.save_state(
        tmp_path,
        {
            "active_task": {
                "id": "T7",
                "title": "Finished task",
                "status": status,
                "retry_count": 0,
            }
        },
    )
    briefing = state_manager.build_session_start_briefing(tmp_path)
    assert "Resume active task" not in briefing


def test_session_start_briefing_resumes_in_progress_task(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".agent-hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps({"name": "test-proj", "tier": "small", "session_start_mode": "auto_continue"}),
        encoding="utf-8",
    )
    state_manager.save_state(
        tmp_path,
        {
            "active_task": {
                "id": "T8",
                "title": "Ongoing task",
                "status": "in_progress",
                "retry_count": 1,
            }
        },
    )
    briefing = state_manager.build_session_start_briefing(tmp_path)
    assert "Start immediately on active task `T8`" in briefing


# ---------------------------------------------------------------------------
# R08: create_worktree returns base_head_sha, dirty_main_tree, warning
# ---------------------------------------------------------------------------

def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def test_create_worktree_reports_clean_and_dirty_main_tree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    expected_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    clean_res = worktree_manager.create_worktree("t-clean", root=repo)
    assert clean_res["ok"] is True
    assert clean_res["base_head_sha"] == expected_sha
    assert clean_res["dirty_main_tree"] is False
    assert "warning" not in clean_res

    # Dirty the main working tree
    (repo / "README.md").write_text("modified\n", encoding="utf-8")
    dirty_res = worktree_manager.create_worktree("t-dirty", root=repo)
    assert dirty_res["ok"] is True
    assert dirty_res["base_head_sha"] == expected_sha
    assert dirty_res["dirty_main_tree"] is True
    assert dirty_res.get("warning")


# ---------------------------------------------------------------------------
# R09, R13-dict, E03: sync_manager quoting, dict payloads, managed-key rollback
# ---------------------------------------------------------------------------

def _make_fake_adapters(base: Path) -> Path:
    adapters_dir = base / "adapters"
    codex_dir = adapters_dir / "codex"
    codex_dir.mkdir(parents=True)
    for fname in sync_manager.CODEX_HOOK_FILES:
        (codex_dir / fname).write_text("// hook\n", encoding="utf-8")
    return adapters_dir


def test_sync_quotes_codex_node_hook_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    adapters_dir = _make_fake_adapters(tmp_path)
    targets = sync_manager.SyncTargets(
        codex_dir=tmp_path / "codex dir with spaces",
        antigravity_dir=tmp_path / "ag",
        opencode_dir=tmp_path / "oc",
        adapters_dir=adapters_dir,
        python_executable="python",
    )

    sync_manager.apply_sync(profile="standard", targets=targets, include_agents=["codex"])
    hooks_data = json.loads(targets.codex_hooks_json_path.read_text(encoding="utf-8"))
    pre_cmd = hooks_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    expected_script = targets.codex_hooks_dir / "codex-pre-cmd.mjs"
    assert pre_cmd == f'node "{expected_script}"'


def test_sync_accepts_dict_payloads_without_attribute_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    adapters_dir = _make_fake_adapters(tmp_path)
    target_dict = {
        "codex_dir": str(tmp_path / "codex"),
        "antigravity_dir": str(tmp_path / "ag"),
        "opencode_dir": str(tmp_path / "oc"),
        "adapters_dir": str(adapters_dir),
        "python_executable": "python",
    }

    preview = sync_manager.preview_sync(
        {"profile": "standard", "targets": target_dict, "agents": ["opencode"]}
    )
    assert preview["agents"] == ["opencode"]
    assert preview["has_changes"] is True

    applied = sync_manager.apply_sync(
        {"profile": "standard", "targets": target_dict, "agents": ["opencode"]}
    )
    assert applied["sync_id"]

    rolled = sync_manager.rollback_sync({"sync_id": applied["sync_id"]})
    assert rolled["sync_id"] == applied["sync_id"]
    assert not (tmp_path / "oc" / "opencode.json").exists()


def test_rollback_preserves_post_sync_user_added_json_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    adapters_dir = _make_fake_adapters(tmp_path)
    oc_dir = tmp_path / "oc"
    oc_dir.mkdir()
    oc_cfg = oc_dir / "opencode.json"
    oc_cfg.write_text(json.dumps({"theme": "dark", "mcp": {"existing": {"enabled": True}}}), encoding="utf-8")

    ag_dir = tmp_path / "ag"
    ag_dir.mkdir()
    targets = sync_manager.SyncTargets(
        codex_dir=tmp_path / "codex",
        antigravity_dir=ag_dir,
        opencode_dir=oc_dir,
        adapters_dir=adapters_dir,
        python_executable="python",
    )

    applied = sync_manager.apply_sync(
        profile="standard", targets=targets, include_agents=["opencode", "antigravity"]
    )
    # Check manifest records managed_keys
    manifest = json.loads((Path(applied["backup_dir"]) / "manifest.json").read_text(encoding="utf-8"))
    by_path = {e["target_path"]: e for e in manifest["entries"]}
    assert by_path[str(oc_cfg)]["managed_keys"] == [["mcp", "agent-hub"]]
    assert by_path[str(targets.antigravity_mcp_config_path)]["managed_keys"] == [["mcpServers", "agent-hub"]]

    # Simulate user adding new keys AFTER sync
    post_oc = json.loads(oc_cfg.read_text(encoding="utf-8"))
    post_oc["user_added"] = "keep-me"
    post_oc["mcp"]["user-server"] = {"type": "local", "command": ["echo"]}
    oc_cfg.write_text(json.dumps(post_oc, indent=2), encoding="utf-8")

    post_ag = json.loads(targets.antigravity_mcp_config_path.read_text(encoding="utf-8"))
    post_ag["mcpServers"]["custom"] = {"command": "node"}
    targets.antigravity_mcp_config_path.write_text(json.dumps(post_ag, indent=2), encoding="utf-8")

    sync_manager.rollback_sync(applied["sync_id"])

    restored_oc = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert "agent-hub" not in restored_oc["mcp"]
    assert restored_oc["mcp"]["existing"] == {"enabled": True}
    assert restored_oc["mcp"]["user-server"] == {"type": "local", "command": ["echo"]}
    assert restored_oc["user_added"] == "keep-me"
    assert restored_oc["theme"] == "dark"

    restored_ag = json.loads(targets.antigravity_mcp_config_path.read_text(encoding="utf-8"))
    assert "agent-hub" not in restored_ag["mcpServers"]
    assert restored_ag["mcpServers"]["custom"] == {"command": "node"}


# ---------------------------------------------------------------------------
# E02, E06: ui_server security guards & _call_sync_fn no silent TypeError retry
# ---------------------------------------------------------------------------

def test_ui_mutating_endpoints_enforce_localhost_and_json_content_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    proj_dir = tmp_path / "proj"
    (proj_dir / ".agent-hub").mkdir(parents=True)
    app = ui_server.create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # Non-localhost Host -> 403
    r_host = client.post(
        "/api/projects/tier",
        json={"root": str(proj_dir), "tier": "medium"},
        headers={"host": "evil.example.com"},
    )
    assert r_host.status_code == 403

    # Non-localhost Origin -> 403
    r_origin = client.post(
        "/api/projects/tier",
        json={"root": str(proj_dir), "tier": "medium"},
        headers={"origin": "https://evil.example.com"},
    )
    assert r_origin.status_code == 403

    # Missing/non-JSON Content-Type -> 415
    r_ct = client.post(
        "/api/projects/tier",
        content="tier=medium",
        headers={"content-type": "text/plain"},
    )
    assert r_ct.status_code == 415

    # Valid localhost + Origin + application/json -> 200
    r_ok = client.post(
        "/api/projects/tier",
        json={"root": str(proj_dir), "tier": "medium"},
        headers={"origin": "http://127.0.0.1:8765"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True


def test_ui_project_state_and_roles_validate_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    uninit = tmp_path / "uninitialized"
    uninit.mkdir()

    initialized = tmp_path / "initialized"
    (initialized / ".agent-hub").mkdir(parents=True)

    app = ui_server.create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    assert client.get(f"/api/projects/state?root={uninit}").status_code == 403
    assert client.get(f"/api/projects/roles?root={uninit}").status_code == 403
    assert client.post("/api/projects/state", json={"root": str(uninit)}).status_code == 403
    assert (
        client.post("/api/projects/roles", json={"root": str(uninit), "roles": {}}).status_code
        == 403
    )

    assert client.get(f"/api/projects/state?root={initialized}").status_code == 200
    assert client.get(f"/api/projects/roles?root={initialized}").status_code == 200
    assert client.post("/api/projects/state", json={"root": str(initialized)}).status_code == 200


def test_call_sync_fn_does_not_swallow_type_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise TypeError("real bug inside sync function")

    monkeypatch.setattr(sync_manager, "preview_sync", boom)
    with pytest.raises(TypeError, match="real bug inside sync function"):
        ui_server._call_sync_fn(("preview_sync",), {"profile": "standard"})


# ---------------------------------------------------------------------------
# E05: skill_loader._resolve_skill_roots catches OSError on is_dir()
# ---------------------------------------------------------------------------

def test_resolve_skill_roots_ignores_oserror_from_is_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_dir = tmp_path / "bad_skills"
    good_dir = tmp_path / "good_skills"
    good_dir.mkdir()

    real_is_dir = Path.is_dir

    def flaky_is_dir(self: Path) -> bool:
        if self == bad_dir.resolve():
            raise OSError("permission denied")
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", flaky_is_dir)
    monkeypatch.setenv(skill_loader.SKILLS_DIRS_ENV, f"{bad_dir};{good_dir}")

    roots = skill_loader._resolve_skill_roots()
    assert good_dir.resolve() in roots
    assert bad_dir.resolve() not in roots
