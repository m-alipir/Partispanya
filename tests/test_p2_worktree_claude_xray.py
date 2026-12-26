"""Tests for C4 (worktree port/env), C6 (Claude sync adapter), and C7 (session X-Ray analytics)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agent_hub import session_xray, sync_manager, worktree_manager


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".worktrees/\n.env\n.env.local\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def test_c4_worktree_port_offsets_and_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    r1 = worktree_manager.create_worktree("wt-a", root=repo)
    r2 = worktree_manager.create_worktree("wt-b", root=repo)
    r3 = worktree_manager.create_worktree("wt-c", root=repo)

    assert r1["hub_port_offset"] == 10
    assert r2["hub_port_offset"] == 20
    assert r3["hub_port_offset"] == 30
    assert r1["copied_env_files"] == []

    port_map_file = repo / ".worktrees" / ".port-map.json"
    assert port_map_file.is_file()
    port_map = json.loads(port_map_file.read_text(encoding="utf-8"))
    assert port_map == {"wt-a": 10, "wt-b": 20, "wt-c": 30}

    cleaned = worktree_manager.clean_worktree("wt-b", root=repo, force=True)
    assert cleaned["ok"] is True
    assert cleaned["released_port_offset"] == 20

    port_map_after = json.loads(port_map_file.read_text(encoding="utf-8"))
    assert port_map_after == {"wt-a": 10, "wt-c": 30}

    # Next allocation reuses 20 without colliding with 10 or 30
    r4 = worktree_manager.create_worktree("wt-d", root=repo)
    assert r4["hub_port_offset"] == 20

    for tid in ("wt-a", "wt-c", "wt-d"):
        res = worktree_manager.clean_worktree(tid, root=repo, force=True)
        assert res["ok"] is True

    assert json.loads(port_map_file.read_text(encoding="utf-8")) == {}


def test_c4_worktree_copy_env_without_staging(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".env.local").write_text("LOCAL_KEY=1\n", encoding="utf-8")
    (repo / ".env").write_text("BASE_KEY=2\n", encoding="utf-8")

    res = worktree_manager.create_worktree("wt-env", root=repo, copy_env=True)
    assert res["ok"] is True
    assert res["copied_env_files"] == [".env.local", ".env"]
    wt_path = Path(res["path"])
    assert (wt_path / ".env.local").read_text(encoding="utf-8") == "LOCAL_KEY=1\n"
    assert (wt_path / ".env").read_text(encoding="utf-8") == "BASE_KEY=2\n"

    # Must not be staged
    diff_cached = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=str(wt_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert diff_cached.stdout.strip() == ""

    cleaned = worktree_manager.clean_worktree("wt-env", root=repo, force=True)
    assert cleaned["ok"] is True


def test_c6_claude_sync_managed_hooks_and_rollback(tmp_path: Path, monkeypatch) -> None:
    assert "claude" in sync_manager.SUPPORTED_AGENTS

    hub_home = tmp_path / "hub_home"
    claude_dir = tmp_path / "fake_claude"
    claude_dir.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    default_targets = sync_manager.SyncTargets.default()
    assert default_targets.claude_dir == claude_dir

    settings_path = claude_dir / "settings.json"
    orig_settings = {
        "model": "claude-sonnet-4-5",
        "permissions": {"allow": ["Bash(git status)"]},
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [{"type": "command", "command": "echo user-hook"}],
                }
            ]
        },
    }
    settings_path.write_text(json.dumps(orig_settings, indent=2) + "\n", encoding="utf-8")

    targets = sync_manager.SyncTargets(
        codex_dir=tmp_path / "codex",
        antigravity_dir=tmp_path / "ag",
        opencode_dir=tmp_path / "oc",
        claude_dir=claude_dir,
    )

    prev = sync_manager.preview_sync(targets=targets, include_agents=["claude"])
    assert prev["agents"] == ["claude"]
    assert settings_path.read_text(encoding="utf-8") == json.dumps(orig_settings, indent=2) + "\n"

    applied = sync_manager.apply_sync(targets=targets, include_agents=["claude"])
    sync_id = applied["sync_id"]
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after["model"] == "claude-sonnet-4-5"
    assert after["permissions"] == {"allow": ["Bash(git status)"]}
    assert set(sync_manager.CLAUDE_HOOK_EVENTS).issubset(after["hooks"].keys())
    # User hook in PreToolUse survived
    assert any(
        "echo user-hook" in str(h.get("command", ""))
        for entry in after["hooks"]["PreToolUse"]
        for h in entry.get("hooks", [])
    )

    # Idempotent second apply
    sync_manager.apply_sync(targets=targets, include_agents=["claude"])
    after2 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(after2["hooks"]["SessionStart"]) == 1
    assert len(after2["hooks"]["PreToolUse"]) == 2  # user hook + 1 managed hook

    # Post-sync user key added outside managed_keys must survive rollback
    after2["env"] = {"KEEP_ME": "yes"}
    settings_path.write_text(json.dumps(after2, indent=2) + "\n", encoding="utf-8")

    rb = sync_manager.rollback_sync(sync_id=sync_id)
    assert rb["sync_id"] == sync_id
    restored = json.loads(settings_path.read_text(encoding="utf-8"))
    assert restored["model"] == "claude-sonnet-4-5"
    assert restored["env"] == {"KEEP_ME": "yes"}
    assert restored["hooks"]["PreToolUse"] == orig_settings["hooks"]["PreToolUse"]
    assert "SessionStart" not in restored["hooks"]
    assert "Stop" not in restored["hooks"]
    assert "PreCompact" not in restored["hooks"]


def test_c6_claude_skipped_when_claude_dir_none(tmp_path: Path, monkeypatch) -> None:
    hub_home = tmp_path / "hub_home"
    real_claude = tmp_path / "should_not_exist_claude"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(real_claude))

    targets = sync_manager.SyncTargets(
        codex_dir=tmp_path / "codex",
        antigravity_dir=tmp_path / "ag",
        opencode_dir=tmp_path / "oc",
    )
    assert targets.claude_dir is None
    status = sync_manager.get_sync_status(targets=targets)
    assert "claude" in status["agents"]
    assert status["agents"]["claude"]["config_path"] is None
    assert not real_claude.exists()


def test_c7_detect_compression_misses() -> None:
    events = [
        {"tool": "hub_exec", "command": "pytest tests/", "filtered": True},
        {"tool": "hub_exec", "command": "pytest tests/", "filtered": False},
        {"tool": "hub_exec", "command": "npm run build", "truncated": True},
        {"tool": "read_file", "path": "a.py"},
        {"tool": "hub_raw", "full_dump": True},
        {"tool": "hub_exec", "command": "cargo check", "omitted_lines": 40},
        {"tool": "hub_raw", "start_line": 1, "end_line": 20},
        {"tool": "read_file", "path": "b.py"},
        {"tool": "read_file", "path": "c.py"},
        {"tool": "hub_exec", "command": "cargo check"},
    ]
    res = session_xray.detect_compression_misses(events)
    assert res["filtered_exec_count"] == 3
    assert res["miss_count"] == 2
    assert res["miss_rate"] == round(2 / 3, 4)
    assert [m["reason"] for m in res["misses"]] == ["repeated_command", "full_raw_dump"]
    assert res["misses"][0]["step_gap"] == 1
    assert res["misses"][1]["step_gap"] == 2


def test_c7_evaluate_burn_rate() -> None:
    empty = session_xray.evaluate_burn_rate([])
    assert empty["runaway_alert"] is False
    assert empty["last_5_avg"] == 0.0

    ok = session_xray.evaluate_burn_rate([8000, 9000, 10000, 11000, 12000], threshold_per_step=12000, repeated_errors=2)
    assert ok["runaway_alert"] is False
    assert ok["burn_exceeded"] is False
    assert ok["error_loop"] is False

    high = session_xray.evaluate_burn_rate([1000, 1000, 15000, 15000, 15000, 15000, 15000], threshold_per_step=12000)
    assert high["runaway_alert"] is True
    assert high["burn_exceeded"] is True
    assert high["last_5_avg"] == 15000.0
    assert "high_burn_rate" in high["reasons"]

    err_loop = session_xray.evaluate_burn_rate([1000, 2000], threshold_per_step=12000, repeated_errors=3)
    assert err_loop["runaway_alert"] is True
    assert err_loop["error_loop"] is True
    assert "repeated_errors" in err_loop["reasons"]
