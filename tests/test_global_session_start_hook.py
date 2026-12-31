from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_START_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"


def _run_session_start(
    payload: dict,
    fake_home: Path,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PARTISPANYA_DISABLED", None)
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        ["node", str(SESSION_START_HOOK)],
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


def _write_global_config(fake_home: Path, data: dict) -> None:
    hub_home = fake_home / ".agent-hub"
    hub_home.mkdir(parents=True, exist_ok=True)
    (hub_home / "global.json").write_text(json.dumps(data), encoding="utf-8")


def _snapshot_tree(root: Path) -> set[str]:
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*")
    )


def test_default_git_repo_prompts_and_writes_zero_files(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    repo = tmp_path / "my-app"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "src" / "index.js").write_text("console.log('hi');\n", encoding="utf-8")
    before_tree = _snapshot_tree(repo)

    proc = _run_session_start({"cwd": str(repo), "model": "gpt-6-luna"}, fake_home)
    assert proc.returncode == 0
    assert _snapshot_tree(repo) == before_tree
    assert not (repo / ".agent-hub").exists()

    data = json.loads(proc.stdout)
    hso = data["hookSpecificOutput"]
    assert hso["hookEventName"] == "SessionStart"
    ctx = hso["additionalContext"]
    lines = ctx.splitlines()
    assert len(lines) == 2
    assert "small" in ctx
    assert "hub init --local-only" in ctx
    assert "hub init --shared" in ctx
    assert "hub ignore" in ctx

    logs = _read_logs(fake_home)
    assert len(logs) == 1
    entry = logs[0]
    assert entry["agent"] == "codex"
    assert entry["hook"] == "SessionStart"
    assert Path(entry["project_root"]).resolve() == repo.resolve()
    assert entry["model"] == "gpt-6-luna"
    assert entry["decision"] == "prompt_init"
    assert entry["estimated_tier"] == "small"
    assert entry["install_mode"] == "global_prompt"
    assert entry["default_scope"] == "local_only"
    assert isinstance(entry["duration_ms"], (int, float))

    # Unity Assets/ directory is estimated as large
    unity_repo = tmp_path / "unity-game"
    (unity_repo / ".git").mkdir(parents=True)
    (unity_repo / "Assets").mkdir()
    unity_proc = _run_session_start({"cwd": str(unity_repo)}, fake_home)
    assert unity_proc.returncode == 0
    unity_ctx = json.loads(unity_proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "large" in unity_ctx
    assert _read_logs(fake_home)[-1]["estimated_tier"] == "large"


def test_project_only_and_prompt_disabled_are_silent(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    _write_global_config(fake_home, {"install_mode": "project_only"})
    proc = _run_session_start({"cwd": str(repo)}, fake_home)
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""
    assert not (repo / ".agent-hub").exists()
    assert _read_logs(fake_home) == []

    _write_global_config(
        fake_home, {"install_mode": "global_prompt", "prompt_uninitialized": False}
    )
    proc2 = _run_session_start({"cwd": str(repo)}, fake_home)
    assert proc2.returncode == 0
    assert proc2.stdout.strip() == ""
    assert _read_logs(fake_home) == []


def test_ignored_projects_is_silent(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    repo = tmp_path / "ignored-repo"
    sub = repo / "nested" / "dir"
    sub.mkdir(parents=True)
    # Also verify .git as a file (worktree/submodule style)
    (repo / ".git").write_text("gitdir: ../.git/worktrees/ignored-repo\n", encoding="utf-8")

    # Use forward slashes + trailing slash to verify path normalization
    ignored_entry = str(repo).replace("\\", "/") + "/"
    _write_global_config(
        fake_home,
        {
            "install_mode": "global_prompt",
            "prompt_uninitialized": True,
            "default_scope": "local_only",
            "ignored_projects": [ignored_entry],
        },
    )

    proc = _run_session_start({"cwd": str(sub)}, fake_home)
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""
    assert not (repo / ".agent-hub").exists()
    assert _read_logs(fake_home) == []


def test_non_git_dir_is_silent(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir(parents=True)
    (plain_dir / "notes.txt").write_text("hello\n", encoding="utf-8")

    proc = _run_session_start({"cwd": str(plain_dir)}, fake_home)
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""
    assert not (plain_dir / ".agent-hub").exists()
    assert _read_logs(fake_home) == []


def test_existing_manifest_behavior_unchanged(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    _write_global_config(fake_home, {"install_mode": "project_only"})

    repo = tmp_path / "managed-repo"
    hub = repo / ".agent-hub"
    hub.mkdir(parents=True)
    (repo / ".git").mkdir()
    (hub / "manifest.json").write_text(
        json.dumps({"name": "managed-repo", "tier": "small"}),
        encoding="utf-8",
    )
    (hub / "STATE.md").write_text("# STATE\n- Ready\n", encoding="utf-8")
    (hub / "state.json").write_text(
        json.dumps({"active_task": {"id": "T1", "title": "Existing", "status": "in_progress"}}),
        encoding="utf-8",
    )

    proc = _run_session_start({"cwd": str(repo)}, fake_home)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    ctx = data["hookSpecificOutput"]["additionalContext"]
    assert "# STATE" in ctx
    assert "passive_brief" in ctx
    assert "hub init --local-only" not in ctx

    logs = _read_logs(fake_home)
    assert len(logs) == 1
    assert logs[0]["decision"] == "allow"
    assert logs[0]["session_start_mode"] == "passive_brief"


def test_legacy_manifest_emits_upgrade_notice_and_writes_zero_files(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    _write_global_config(fake_home, {"install_mode": "project_only"})

    repo = tmp_path / "legacy-repo"
    hub = repo / ".agent-hub"
    hub.mkdir(parents=True)
    (repo / ".git").mkdir()
    (hub / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "name": "legacy-repo", "tier": "small"}),
        encoding="utf-8",
    )
    (hub / "STATE.md").write_text("# STATE\n- Ready\n", encoding="utf-8")
    before_tree = _snapshot_tree(repo)

    proc = _run_session_start({"cwd": str(repo)}, fake_home)
    assert proc.returncode == 0
    assert _snapshot_tree(repo) == before_tree

    data = json.loads(proc.stdout)
    ctx = data["hookSpecificOutput"]["additionalContext"]
    notice_lines = [line for line in ctx.splitlines() if line.startswith("Upgrade Notice:")]
    assert len(notice_lines) == 1
    notice = notice_lines[0]
    assert "`hub upgrade`" in notice
    assert "non-destructive" in notice
    for field in ("schema_version", "preset", "session_start_mode", "role_policies.researcher"):
        assert field in notice

    logs = _read_logs(fake_home)
    assert len(logs) == 1
    assert logs[0]["decision"] == "allow"
    assert logs[0]["needs_upgrade"] is True
    assert logs[0]["missing_manifest_fields"] == [
        "schema_version",
        "preset",
        "session_start_mode",
        "role_policies.researcher",
    ]


def test_v2_manifest_does_not_emit_upgrade_notice(tmp_path: Path) -> None:
    from agent_hub import __version__

    fake_home = tmp_path / "home"
    _write_global_config(fake_home, {"install_mode": "project_only"})

    repo = tmp_path / "modern-repo"
    hub = repo / ".agent-hub"
    hub.mkdir(parents=True)
    (repo / ".git").mkdir()
    (hub / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "partispanya_version": __version__,
                "name": "modern-repo",
                "tier": "small",
                "preset": "solo",
                "session_start_mode": "passive_brief",
                "compaction_mode": "native_first",
                "context_profile": "balanced",
                "role_policies": {"researcher": {"model": "fast"}},
            }
        ),
        encoding="utf-8",
    )
    (hub / "STATE.md").write_text("# STATE\n- Ready\n", encoding="utf-8")
    graph_dir = repo / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
    before_tree = _snapshot_tree(repo)

    proc = _run_session_start({"cwd": str(repo)}, fake_home)
    assert proc.returncode == 0
    assert _snapshot_tree(repo) == before_tree

    data = json.loads(proc.stdout)
    ctx = data["hookSpecificOutput"]["additionalContext"]
    assert "Upgrade Notice:" not in ctx
    assert "hub upgrade" not in ctx

    logs = _read_logs(fake_home)
    assert len(logs) == 1
    assert logs[0]["decision"] == "allow"
    assert logs[0]["needs_upgrade"] is False
    assert logs[0]["missing_manifest_fields"] == []
