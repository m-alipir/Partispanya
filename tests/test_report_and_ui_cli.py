"""Tests for Unity Graphify stale detection, `hub report`, `hub ui --background`, and Codex hook metadata."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_hub import cli
from agent_hub.project_graph import check_graphify_health


def test_check_graphify_health_detects_unity_assets_cs_stale(tmp_path: Path) -> None:
    graph_dir = tmp_path / "graphify-out"
    graph_dir.mkdir()
    graph_path = graph_dir / "graph.json"
    graph_path.write_text(json.dumps({"nodes": [{"id": "n1"}], "links": []}), encoding="utf-8")

    scripts_dir = tmp_path / "Assets" / "Scripts"
    scripts_dir.mkdir(parents=True)
    cs_file = scripts_dir / "Player.cs"
    cs_file.write_text("public class Player {}", encoding="utf-8")

    now = time.time()
    os.utime(graph_path, (now - 60, now - 60))
    os.utime(cs_file, (now, now))

    health = check_graphify_health(tmp_path)
    assert health["has_graph"] is True
    assert health["stale"] is True
    assert health["status"] == "DEGRADED"
    assert health["newest_src_file"] is not None
    assert health["newest_src_file"].replace("\\", "/").endswith("Assets/Scripts/Player.cs")


def test_hub_report_json_and_text(tmp_path: Path, monkeypatch, capsys) -> None:
    hub_home = tmp_path / "hub-home"
    logs_dir = hub_home / "logs"
    logs_dir.mkdir(parents=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    project_dir = tmp_path / "SampleUnityGame"
    (project_dir / ".agent-hub").mkdir(parents=True)
    (project_dir / ".agent-hub" / "manifest.json").write_text(
        json.dumps(
            {
                "tier": "large",
                "preset": "balanced",
                "session_start_mode": "passive_brief",
                "role_policies": {"researcher": {"read_only": True, "optional": True}},
            }
        ),
        encoding="utf-8",
    )

    (logs_dir / "telemetry.jsonl").write_text(
        json.dumps(
            {
                "tool": "hub_read",
                "project_root": str(project_dir),
                "raw_chars": 1000,
                "returned_chars": 100,
                "saved_chars": 900,
                "cache_hit": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (logs_dir / "hooks.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "agent": "codex",
                        "hook": "SessionStart",
                        "project_root": str(project_dir),
                        "model": "gpt-6-luna",
                        "decision": "allow",
                        "context_chars": 420,
                        "duration_ms": 12,
                    }
                ),
                json.dumps(
                    {
                        "agent": "codex",
                        "hook": "PreToolUse",
                        "project_root": str(project_dir),
                        "decision": "deny",
                        "rule": "unbounded-rg",
                        "duration_ms": 6,
                    }
                ),
                json.dumps(
                    {
                        "agent": "codex",
                        "hook": "Stop",
                        "project_root": str(project_dir),
                        "decision": "allow",
                        "last_test_status": "passed",
                        "duration_ms": 18,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rc = cli.main(["report", "--project", str(project_dir), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project"]["preset"] == "balanced"
    assert payload["project"]["session_start_mode"] == "passive_brief"
    assert payload["project"]["researcher"]["defined"] is True
    assert payload["telemetry"]["tool_counts"]["hub_read"] == 1
    assert payload["telemetry"]["cache_hits"] == 1
    assert payload["hooks"]["matched_events"] == 3
    assert payload["hooks"]["decisions"]["deny"] == 1
    assert payload["hooks"]["latest_stop_test_status"] == "passed"
    assert payload["hooks"]["duration_ms_p50"] == 12.0

    rc_text = cli.main(["report", "--project", str(project_dir)])
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "Net ROI:" in out_text
    assert "MCP Tools" in out_text
    assert "unbounded-rg(1)" in out_text


def test_hub_ui_background_spawns_detached(capsys) -> None:
    fake_proc = SimpleNamespace(pid=42424)
    with patch("agent_hub.cli.subprocess.Popen", return_value=fake_proc) as mock_popen, patch(
        "agent_hub.cli.webbrowser.open"
    ) as mock_open:
        rc = cli.main(["ui", "--host", "127.0.0.1", "--port", "9876", "--open", "--background"])

    assert rc == 0
    mock_popen.assert_called_once()
    cmd = mock_popen.call_args[0][0]
    assert "agent_hub.cli" in cmd
    assert "9876" in cmd
    mock_open.assert_called_once_with("http://127.0.0.1:9876/")
    out = capsys.readouterr().out
    assert "http://127.0.0.1:9876/" in out
    assert "42424" in out


def test_codex_session_start_hook_emits_project_root_model_and_duration(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    proj = tmp_path / "proj"
    (proj / ".agent-hub").mkdir(parents=True)
    (proj / ".agent-hub" / "manifest.json").write_text(
        json.dumps({"session_start_mode": "passive_brief"}),
        encoding="utf-8",
    )
    (proj / ".agent-hub" / "STATE.md").write_text("# State\n- Active\n", encoding="utf-8")

    hook_script = Path(__file__).resolve().parent.parent / "adapters" / "codex" / "codex-session-start.mjs"
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["AGENT_HUB_ACTIVE_MODEL"] = "gpt-6-luna"

    res = subprocess.run(
        ["node", str(hook_script)],
        input=json.dumps({"cwd": str(proj)}),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    assert res.returncode == 0
    hooks_log = hub_home / "logs" / "hooks.jsonl"
    assert hooks_log.is_file()
    entry = json.loads(hooks_log.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert entry["hook"] == "SessionStart"
    assert Path(entry["project_root"]).resolve() == proj.resolve()
    assert entry["model"] == "gpt-6-luna"
    assert isinstance(entry["duration_ms"], (int, float)) and entry["duration_ms"] >= 0


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def test_build_project_report_filters_project_worktree_net_roi_and_burn_rate(tmp_path: Path, monkeypatch) -> None:
    from agent_hub import session_xray, sync_manager

    assert "|js|js_repl|" in sync_manager._CODEX_HOOK_MATCHER

    hub_home = tmp_path / "hub-home"
    logs_dir = hub_home / "logs"
    logs_dir.mkdir(parents=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    main_repo = tmp_path / "MainProj"
    main_repo.mkdir()
    _init_git_repo(main_repo)
    (main_repo / ".agent-hub").mkdir()
    (main_repo / ".agent-hub" / "manifest.json").write_text(
        json.dumps({"tier": "medium", "preset": "balanced"}),
        encoding="utf-8",
    )

    wt_repo = tmp_path / "MainProj-wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feat-wt", str(wt_repo)],
        cwd=str(main_repo),
        check=True,
        capture_output=True,
    )

    other_repo = tmp_path / "OtherProj"
    other_repo.mkdir()

    (logs_dir / "telemetry.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "tool": "hub_read",
                        "project_root": str(main_repo),
                        "raw_chars": 2000,
                        "returned_chars": 400,
                        "saved_chars": 1600,
                        "cache_hit": False,
                    }
                ),
                json.dumps(
                    {
                        "tool": "hub_exec",
                        "project_root": str(wt_repo),
                        "raw_chars": 1000,
                        "returned_chars": 200,
                        "saved_chars": 800,
                        "est_tokens_out": 60,
                        "cache_hit": True,
                    }
                ),
                json.dumps(
                    {
                        "tool": "hub_read",
                        "project_root": str(other_repo),
                        "raw_chars": 99999,
                        "returned_chars": 50000,
                        "saved_chars": 49999,
                        "cache_hit": False,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (logs_dir / "hooks.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"agent": "codex", "hook": "PreToolUse", "project_root": str(main_repo), "decision": "allow"}),
                json.dumps({"agent": "codex", "hook": "PreToolUse", "project_root": str(wt_repo), "decision": "deny", "rule": "wt-rule"}),
                json.dumps({"agent": "codex", "hook": "PreToolUse", "cmd": "cat MainProj/README.md", "decision": "deny", "rule": "legacy-rule"}),
                json.dumps({"agent": "codex", "hook": "PreToolUse", "project_root": str(other_repo), "decision": "deny", "rule": "other-rule"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = session_xray.build_project_report(main_repo)
    assert report["telemetry"]["total_calls"] == 2
    assert report["telemetry"]["tool_counts"]["hub_read"] == 1
    assert report["telemetry"]["tool_counts"]["hub_exec"] == 1
    assert report["telemetry"]["net_roi"]["status"] == "positive"
    assert report["telemetry"]["net_roi"]["gross_saved_chars"] == 2400
    assert report["telemetry"]["net_roi"]["net_saved_chars"] == 2400

    # step_tokens should be [100.0 (400 // 4), 60.0 (est_tokens_out)], never 1600 (saved_chars)
    burn = report["xray"]["burn_rate"]
    assert burn["last_5_avg"] == 80.0

    # hooks: main_repo + wt_repo + legacy basename match = 3 (other_repo excluded)
    assert report["hooks"]["matched_events"] == 3
    assert report["hooks"]["decisions"]["deny"] == 2
    assert report["hooks"]["decisions"]["allow"] == 1


def test_guard_rules_find_project_manifest_from_worktree(tmp_path: Path) -> None:
    main_repo = tmp_path / "MainRepo"
    main_repo.mkdir()
    _init_git_repo(main_repo)
    (main_repo / ".agent-hub").mkdir()
    manifest_path = main_repo / ".agent-hub" / "manifest.json"
    manifest_path.write_text(json.dumps({"tier": "medium", "preset": "balanced"}), encoding="utf-8")

    wt_repo = tmp_path / "MainRepo-worktree"
    subprocess.run(
        ["git", "worktree", "add", "-b", "wt-manifest", str(wt_repo)],
        cwd=str(main_repo),
        check=True,
        capture_output=True,
    )
    wt_nested = wt_repo / "sub" / "dir"
    wt_nested.mkdir(parents=True)

    guard_rules = (Path(__file__).resolve().parent.parent / "adapters" / "codex" / "guard-rules.mjs").resolve().as_uri()
    script = (
        f"import {{ findProjectManifest }} from {json.dumps(guard_rules)}; "
        f"const res = findProjectManifest({json.dumps(str(wt_nested))}); "
        "console.log(JSON.stringify(res));"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout.strip())
    assert parsed is not None
    assert Path(parsed["projectRoot"]).resolve() == main_repo.resolve()
    assert Path(parsed["manifestPath"]).resolve() == manifest_path.resolve()
    assert parsed["data"]["preset"] == "balanced"
