"""Tests for global install modes, local-only git exclude, and non-destructive upgrade."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_hub.cli import main as cli_main
from agent_hub.config import (
    GLOBAL_CONFIG_FILENAME,
    INSTALL_MODES,
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    get_global_config_path,
    ignore_project,
    load_global_config,
    save_global_config,
    set_install_mode,
    unignore_project,
)
from agent_hub.project_graph import (
    LOCAL_GIT_EXCLUDE_ENTRIES,
    ensure_local_git_exclude,
    init_project,
)


@pytest.fixture
def isolated_hub_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    return hub_home


def test_missing_global_json_defaults_to_global_prompt(isolated_hub_home: Path) -> None:
    cfg_path = get_global_config_path()
    assert cfg_path == isolated_hub_home / GLOBAL_CONFIG_FILENAME
    assert not cfg_path.exists()

    cfg = load_global_config()
    assert cfg["install_mode"] == "global_prompt"
    assert cfg["prompt_uninitialized"] is True
    assert cfg["default_scope"] == "local_only"
    assert cfg["ignored_projects"] == []


def test_corrupted_global_json_falls_back_safely(isolated_hub_home: Path) -> None:
    cfg_path = get_global_config_path()
    cfg_path.write_text("{not valid json", encoding="utf-8")

    cfg = load_global_config()
    assert cfg["install_mode"] == "global_prompt"
    assert cfg["prompt_uninitialized"] is True
    assert cfg["default_scope"] == "local_only"


@pytest.mark.parametrize(
    ("mode", "expected_prompt", "expected_scope"),
    [
        ("global_prompt", True, "local_only"),
        ("project_only", False, "local_only"),
        ("global_local_only", False, "local_only"),
        ("global_shared", False, "shared"),
    ],
)
def test_all_four_install_modes(
    isolated_hub_home: Path,
    mode: str,
    expected_prompt: bool,
    expected_scope: str,
) -> None:
    assert mode in INSTALL_MODES
    updated = set_install_mode(mode)
    assert updated["install_mode"] == mode
    assert updated["prompt_uninitialized"] is expected_prompt
    assert updated["default_scope"] == expected_scope

    reloaded = load_global_config()
    assert reloaded["install_mode"] == mode
    assert reloaded["prompt_uninitialized"] is expected_prompt
    assert reloaded["default_scope"] == expected_scope


def test_invalid_install_mode_raises(isolated_hub_home: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported install mode"):
        set_install_mode("bogus_mode")


def test_ensure_local_git_exclude_idempotent_and_never_touches_gitignore(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)
    gitignore = repo / ".gitignore"
    gitignore.write_text("*.pyc\n", encoding="utf-8")
    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_file.write_text("# existing comment\n", encoding="utf-8")

    first = ensure_local_git_exclude(repo)
    assert first["is_git_repo"] is True
    assert first["updated"] is True
    assert set(first["added"]) == set(LOCAL_GIT_EXCLUDE_ENTRIES)
    content_1 = exclude_file.read_text(encoding="utf-8")
    for entry in LOCAL_GIT_EXCLUDE_ENTRIES:
        assert entry in content_1.splitlines()
    assert gitignore.read_text(encoding="utf-8") == "*.pyc\n"

    second = ensure_local_git_exclude(repo)
    assert second["updated"] is False
    assert second["added"] == []
    assert exclude_file.read_text(encoding="utf-8") == content_1


def test_ensure_local_git_exclude_supports_worktree_git_file(tmp_path: Path) -> None:
    common_git = tmp_path / "main_repo" / ".git"
    (common_git / "info").mkdir(parents=True)
    worktree_gitdir = common_git / "worktrees" / "wt1"
    worktree_gitdir.mkdir(parents=True)
    (worktree_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {worktree_gitdir}\n", encoding="utf-8")

    res = ensure_local_git_exclude(wt)
    assert res["is_git_repo"] is True
    assert res["updated"] is True
    exclude_path = Path(res["exclude_path"])
    assert exclude_path.resolve() == (common_git / "info" / "exclude").resolve()
    lines = exclude_path.read_text(encoding="utf-8").splitlines()
    for entry in LOCAL_GIT_EXCLUDE_ENTRIES:
        assert entry in lines


def test_init_project_inherits_scope_from_global_config(
    isolated_hub_home: Path,
    tmp_path: Path,
) -> None:
    # global_shared -> default_scope=shared -> does not write .git/info/exclude
    set_install_mode("global_shared")
    shared_repo = tmp_path / "shared_repo"
    (shared_repo / ".git" / "info").mkdir(parents=True)
    res_shared = init_project(shared_repo)
    assert res_shared["local_only"] is False
    assert res_shared["local_excluded"] is False
    assert not (shared_repo / ".git" / "info" / "exclude").exists()

    # global_local_only -> default_scope=local_only -> writes .git/info/exclude
    set_install_mode("global_local_only")
    local_repo = tmp_path / "local_repo"
    (local_repo / ".git" / "info").mkdir(parents=True)
    res_local = init_project(local_repo)
    assert res_local["local_only"] is True
    assert res_local["local_excluded"] is True
    assert (local_repo / ".git" / "info" / "exclude").is_file()


def test_legacy_v1_v2_non_destructive_upgrade(
    isolated_hub_home: Path,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "legacy_repo"
    (repo / ".git" / "info").mkdir(parents=True)
    hub_dir = repo / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True)

    custom_state = "# STATE\n- custom state entry\n"
    custom_arch = "# ARCH\n- custom arch entry\n"
    (hub_dir / "STATE.md").write_text(custom_state, encoding="utf-8")
    (hub_dir / "arch.md").write_text(custom_arch, encoding="utf-8")

    legacy_manifest = {
        "version": 1,
        "tier": "large",
        "preset": "economy",
        "role_matrix": {"codex": {"worker": "custom-worker"}},
        "platform_roles": {"antigravity": {"orchestrator": "custom-orch"}},
        "role_policies": {"worker": {"can_edit_code": True, "custom_flag": "keep-me"}},
    }
    manifest_path = hub_dir / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(legacy_manifest, indent=2), encoding="utf-8")

    res = init_project(repo, local_only=True, upgrade=True)
    assert res["upgraded"] is True
    assert res["local_excluded"] is True
    assert "schema_version" in res["added_fields"]
    assert "session_start_mode" in res["added_fields"]
    assert "role_policies.researcher" in res["added_fields"]
    assert "preset" not in res["added_fields"]

    upgraded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert upgraded_manifest["tier"] == "large"
    assert upgraded_manifest["preset"] == "economy"
    assert upgraded_manifest["role_matrix"] == {"codex": {"worker": "custom-worker"}}
    assert upgraded_manifest["platform_roles"] == {"antigravity": {"orchestrator": "custom-orch"}}
    assert upgraded_manifest["role_policies"]["worker"]["custom_flag"] == "keep-me"
    assert upgraded_manifest["role_policies"]["researcher"]["read_only"] is True
    assert upgraded_manifest["schema_version"] == 2
    assert upgraded_manifest["session_start_mode"] == "passive_brief"
    assert (hub_dir / "STATE.md").read_text(encoding="utf-8") == custom_state
    assert (hub_dir / "arch.md").read_text(encoding="utf-8") == custom_arch

    # Second upgrade is a no-op
    res2 = init_project(repo, local_only=True, upgrade=True)
    assert res2["upgraded"] is False
    assert res2["added_fields"] == []


def test_ignore_and_unignore_project(isolated_hub_home: Path, tmp_path: Path) -> None:
    proj = tmp_path / "proj_ignore"
    proj.mkdir()

    cfg1 = ignore_project(proj)
    assert str(proj.resolve()) in cfg1["ignored_projects"]

    # Idempotent
    cfg2 = ignore_project(proj)
    assert len(cfg2["ignored_projects"]) == 1

    cfg3 = unignore_project(proj)
    assert cfg3["ignored_projects"] == []


def test_cli_mode_init_upgrade_ignore(
    isolated_hub_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # hub mode
    assert cli_main(["mode", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["install_mode"] == "global_prompt"

    assert cli_main(["mode", "global_shared", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["install_mode"] == "global_shared"
    assert out["default_scope"] == "shared"

    # hub init --local-only overrides global_shared
    repo = tmp_path / "cli_repo"
    (repo / ".git" / "info").mkdir(parents=True)
    assert cli_main(["init", "--root", str(repo), "--yes", "--no-skill", "--local-only", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["local_only"] is True
    assert out["local_excluded"] is True
    assert (repo / ".git" / "info" / "exclude").is_file()

    # hub upgrade on legacy manifest
    manifest_path = repo / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data.pop("session_start_mode", None)
    manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")

    assert cli_main(["upgrade", str(repo), "--local-only", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["upgraded"] is True
    assert "session_start_mode" in out["added_fields"]

    # hub ignore / --remove
    assert cli_main(["ignore", str(repo), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "ignored"
    assert str(repo.resolve()) in out["ignored_projects"]

    assert cli_main(["ignore", str(repo), "--remove", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "unignored"
    assert out["ignored_projects"] == []

    # save_global_config round-trip sanity check
    saved = save_global_config({"install_mode": "project_only"})
    assert saved["prompt_uninitialized"] is False
    assert saved["default_scope"] == "local_only"
