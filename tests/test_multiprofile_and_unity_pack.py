"""Tests for Partispanya v0.3.0: universal multi-profile Codex support, Unity/Game-Dev pack, and release workflow."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import agent_hub
from agent_hub import config, doctor, exec_filter, raw_store, sync_manager

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_RULES = REPO_ROOT / "adapters" / "codex" / "guard-rules.mjs"
SESSION_START_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"


def _run_node_eval(js_code: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> dict:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_code],
        cwd=str(cwd) if cwd else str(REPO_ROOT),
        env=full_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}\nstdout: {proc.stdout}"
    return json.loads(proc.stdout)


def _run_session_start(cwd: Path, env: dict[str, str] | None = None) -> dict:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["node", str(SESSION_START_HOOK)],
        input=json.dumps({"cwd": str(cwd)}),
        cwd=str(cwd),
        env=full_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"session-start failed: {proc.stderr}"
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# 1. Universal Multi-Profile Codex Support (Python)
# ---------------------------------------------------------------------------


def test_discover_codex_profiles_sources_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".codex").mkdir()
    (fake_home / ".codex-plus2").mkdir()
    (fake_home / ".codex-plus2" / "auth.json").write_text("{}", encoding="utf-8")
    (fake_home / ".codex-3" / "sessions").mkdir(parents=True)
    # Empty .codex-empty without marker files or sessions/ must be ignored
    (fake_home / ".codex-empty").mkdir()

    extra_a = tmp_path / "extra_a"
    extra_a.mkdir()
    env_b = tmp_path / "env_b"
    env_b.mkdir()
    codex_home_dir = tmp_path / "codex_home_dir"
    codex_home_dir.mkdir()

    monkeypatch.setenv("PARTISPANYA_CODEX_HOMES", f"{env_b}{os.pathsep}{extra_a}")
    monkeypatch.setenv("CODEX_HOME", str(codex_home_dir))

    # Include duplicate via case variation on Windows
    dup_extra = Path(str(extra_a).upper()) if os.name == "nt" else extra_a
    found = sync_manager.discover_codex_profiles(
        home=fake_home,
        extra_dirs=[extra_a, dup_extra],
    )
    found_norm = [os.path.normcase(str(p.resolve())) for p in found]

    assert len(found_norm) == len(set(found_norm))
    for expected in (extra_a, env_b, codex_home_dir, fake_home / ".codex", fake_home / ".codex-plus2", fake_home / ".codex-3"):
        assert os.path.normcase(str(expected.resolve())) in found_norm
    assert os.path.normcase(str((fake_home / ".codex-empty").resolve())) not in found_norm


def test_sync_targets_isolation_and_multi_profile_apply_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    assert "send_message" in sync_manager._CODEX_HOOK_MATCHER
    assert "wait_agent" in sync_manager._CODEX_HOOK_MATCHER

    # Single-profile SyncTargets preserves fallback isolation
    single = sync_manager.SyncTargets(
        codex_dir=tmp_path / "single_codex",
        antigravity_dir=tmp_path / "ag",
        opencode_dir=tmp_path / "oc",
    )
    assert single.all_codex_dirs == (tmp_path / "single_codex",)

    # Multi-profile preview, apply, non-colliding backups, and rollback
    p1 = tmp_path / ".codex"
    p2 = tmp_path / ".codex-plus2"
    p1.mkdir()
    p2.mkdir()
    (p1 / "config.toml").write_text('model = "gpt-6-luna"\n', encoding="utf-8")
    (p2 / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

    multi = sync_manager.SyncTargets(
        codex_dir=p1,
        codex_dirs=(p1, p2),
        antigravity_dir=tmp_path / "ag2",
        opencode_dir=tmp_path / "oc2",
    )
    prev = sync_manager.preview_sync(targets=multi, include_agents=["codex"])
    prev_paths = {Path(item["path"]) for item in prev["files"]}
    assert p1 / "config.toml" in prev_paths
    assert p2 / "config.toml" in prev_paths
    assert p1 / "hooks.json" in prev_paths
    assert p2 / "hooks.json" in prev_paths

    applied = sync_manager.apply_sync(targets=multi, include_agents=["codex"])
    backup_dir = Path(applied["backup_dir"])
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    bak_rels = [e["backup_relpath"] for e in manifest["entries"] if e["backup_relpath"]]
    assert len(bak_rels) == 2
    assert len(set(bak_rels)) == 2
    assert any(".codex_" in rel for rel in bak_rels)
    assert any(".codex-plus2_" in rel for rel in bak_rels)

    for pdir in (p1, p2):
        assert "[mcp_servers.agent_hub]" in (pdir / "config.toml").read_text(encoding="utf-8")
        hooks_data = json.loads((pdir / "hooks.json").read_text(encoding="utf-8"))
        pre_matcher = hooks_data["hooks"]["PreToolUse"][0]["matcher"]
        assert "send_message" in pre_matcher and "wait_agent" in pre_matcher
        assert (pdir / "hooks" / "guard-rules.mjs").is_file()

    sync_manager.rollback_sync(applied["sync_id"])
    assert (p1 / "config.toml").read_text(encoding="utf-8") == 'model = "gpt-6-luna"\n'
    assert (p2 / "config.toml").read_text(encoding="utf-8") == 'model = "gpt-6.3-astra"\n'
    assert not (p1 / "hooks.json").exists()
    assert not (p2 / "hooks.json").exists()


def test_doctor_probe_agent_configs_includes_codex_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".codex" / "config.toml").write_text('model = "gpt-6-luna"\n', encoding="utf-8")
    (fake_home / ".codex-plus2").mkdir()
    (fake_home / ".codex-plus2" / "auth.json").write_text("{}", encoding="utf-8")

    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("PARTISPANYA_CODEX_HOMES", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    agents = doctor.probe_agent_configs()
    codex = agents["codex"]
    assert codex["status"] == "AVAILABLE"
    assert "profiles" in codex
    paths = {Path(p["path"]).name: p for p in codex["profiles"]}
    assert ".codex" in paths
    assert ".codex-plus2" in paths
    assert paths[".codex-plus2"]["status"] == "AVAILABLE"
    assert "auth.json" in paths[".codex-plus2"]["files"]


# ---------------------------------------------------------------------------
# 2. Universal Multi-Profile Codex Support (Node ESM)
# ---------------------------------------------------------------------------


def test_guard_rules_resolve_sessions_dir_priority_and_large_tail_retry(tmp_path: Path) -> None:
    profile = tmp_path / ".codex-plus2"
    hooks_dir = profile / "hooks"
    sessions_dir = profile / "sessions"
    hooks_dir.mkdir(parents=True)
    sessions_dir.mkdir(parents=True)
    shutil.copy2(GUARD_RULES, hooks_dir / "guard-rules.mjs")
    copied_url = (hooks_dir / "guard-rules.mjs").as_uri()

    # Priority 3: hook-relative ../sessions when CODEX_SESSIONS_DIR and CODEX_HOME are unset
    res_rel = _run_node_eval(
        f'import {{ resolveCodexSessionsDir }} from "{copied_url}";'
        'console.log(JSON.stringify({ dir: resolveCodexSessionsDir() }));',
        env={"CODEX_SESSIONS_DIR": "", "CODEX_HOME": ""},
    )
    assert Path(res_rel["dir"]).resolve() == sessions_dir.resolve()

    # Priority 2: CODEX_HOME/sessions
    custom_home = tmp_path / "custom_home"
    res_home = _run_node_eval(
        f'import {{ resolveCodexSessionsDir }} from "{copied_url}";'
        'console.log(JSON.stringify({ dir: resolveCodexSessionsDir() }));',
        env={"CODEX_SESSIONS_DIR": "", "CODEX_HOME": str(custom_home)},
    )
    assert Path(res_home["dir"]).resolve() == (custom_home / "sessions").resolve()

    # Priority 1: CODEX_SESSIONS_DIR
    explicit_sess = tmp_path / "explicit_sessions"
    res_exp = _run_node_eval(
        f'import {{ resolveCodexSessionsDir }} from "{copied_url}";'
        'console.log(JSON.stringify({ dir: resolveCodexSessionsDir() }));',
        env={"CODEX_SESSIONS_DIR": str(explicit_sess), "CODEX_HOME": str(custom_home)},
    )
    assert Path(res_exp["dir"]).resolve() == explicit_sess.resolve()

    # Large rollout file (> 64 KiB tail noise, < 4 MiB) still finds token_count via tail retry
    proj = tmp_path / "my_proj"
    proj.mkdir()
    rollout_file = sessions_dir / "rollout-large.jsonl"
    head_rec = json.dumps({"type": "session_meta", "payload": {"id": "sess-1", "cwd": str(proj)}})
    tok_rec = json.dumps(
        {
            "type": "event_msg",
            "model": "gpt-6.3-astra",
            "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 77123}}},
        }
    )
    # 180 KiB trailing base64 blob after token_count so 64 KiB initial slice misses it
    big_blob = json.dumps({"type": "response_item", "payload": {"data": "A" * (180 * 1024)}})
    rollout_file.write_text(f"{head_rec}\n{tok_rec}\n{big_blob}\n", encoding="utf-8")

    meta = _run_node_eval(
        f'import {{ readCodexRolloutMeta }} from "{copied_url}";'
        f'console.log(JSON.stringify(readCodexRolloutMeta({{ cwd: {json.dumps(str(proj))} }})));',
        env={"CODEX_SESSIONS_DIR": "", "CODEX_HOME": ""},
    )
    assert meta["sessionTokens"] == 77123
    assert meta["model"] == "gpt-6.3-astra"


def test_codex_session_start_permission_warning_and_unity_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "unity_game"
    (proj / ".agent-hub").mkdir(parents=True)
    (proj / ".agent-hub" / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "preset": "standard",
                "session_start_mode": "passive_brief",
                "role_policies": {"researcher": {"model": "gpt-6-luna"}},
                "is_game_project": True,
            }
        ),
        encoding="utf-8",
    )
    (proj / ".codex").mkdir(parents=True)
    (proj / ".codex" / "config.toml").write_text(
        'approval_policy = "on-request"\n', encoding="utf-8"
    )

    out1 = _run_session_start(proj, env={"AGENT_HUB_HOME": str(hub_home)})
    ctx1 = out1["hookSpecificOutput"]["additionalContext"]
    assert "## Unity Guardrails" in ctx1
    assert "Library/DataStore" in ctx1
    assert "## Permission Warning" in ctx1
    assert "codex-auto-review" in ctx1

    # Adding approvals_reviewer = "user" clears the Permission Warning
    (proj / ".codex" / "config.toml").write_text(
        'approval_policy = "on-request"\napprovals_reviewer = "user"\n',
        encoding="utf-8",
    )
    out2 = _run_session_start(proj, env={"AGENT_HUB_HOME": str(hub_home)})
    ctx2 = out2["hookSpecificOutput"]["additionalContext"]
    assert "## Permission Warning" not in ctx2
    assert "## Unity Guardrails" in ctx2


# ---------------------------------------------------------------------------
# 3. Unity / Game-Dev Pack (Python)
# ---------------------------------------------------------------------------


def test_config_unity_yaml_extensions_and_game_worker_cap(tmp_path: Path) -> None:
    assert {".unity", ".prefab", ".asset", ".mat", ".meta", ".controller", ".anim"} <= set(
        config.UNITY_YAML_EXTENSIONS
    )

    game_dir = tmp_path / "unity_proj"
    (game_dir / "Assets").mkdir(parents=True)
    (game_dir / "ProjectSettings").mkdir(parents=True)
    detected = config.detect_project_tier(game_dir)
    assert detected.is_game_project is True
    assert detected.tier == "large"
    assert detected.limits.max_parallel_workers_cap == 3

    # Existing manifest without user_hard_limits caps to 3 for game project
    (game_dir / ".agent-hub").mkdir()
    manifest_path = game_dir / ".agent-hub" / "manifest.json"
    manifest_path.write_text(
        json.dumps({"tier": "large", "is_game_project": True, "limits": {"read_max_lines": 260}}),
        encoding="utf-8",
    )
    loaded_default = config.load_project_config(game_dir)
    assert loaded_default.limits.max_parallel_workers_cap == 3

    # Explicit user_hard_limits override in existing manifest is respected
    manifest_path.write_text(
        json.dumps(
            {
                "tier": "large",
                "is_game_project": True,
                "limits": {"max_parallel_workers_cap": 7},
                "user_hard_limits": {"max_parallel_workers_cap": 7},
            }
        ),
        encoding="utf-8",
    )
    loaded_override = config.load_project_config(game_dir)
    assert loaded_override.limits.max_parallel_workers_cap == 7


def test_exec_filter_unity_log_compression_and_raw_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    exec_filter._get_rtk_bin.cache_clear()
    monkeypatch.setattr(exec_filter, "_get_rtk_bin", lambda: None)

    noise_lines = [
        line
        for i in range(30)
        for line in (
            f"AssetDatabase: Refreshing asset #{i}",
            f"DisplayProgressbar: Compiling shaders {i}/200",
            f"RefreshInfo: ShaderCompiler tick {i}",
        )
    ]
    unity_log = "\n".join(
        noise_lines
        + [
            "Assets/Scripts/Player.cs(12,5): error CS1002: ; expected",
            "NullReferenceException: Object reference not set to an instance of an object",
            "PASS: SmokeTest passed",
            "TAMAM: Unity batchmode verified",
            "Build succeeded",
        ]
    )

    compressed = exec_filter.compress_output("Unity.exe -batchmode -quit", unity_log)
    assert len(compressed.splitlines()) <= 40
    assert len(compressed) < len(unity_log)
    assert "error CS1002" in compressed
    assert "NullReferenceException" in compressed
    assert "PASS: SmokeTest passed" in compressed
    assert "TAMAM: Unity batchmode verified" in compressed
    assert "Build succeeded" in compressed
    assert "AssetDatabase: Refreshing" not in compressed

    # run_exec preserves full raw output in hub_raw
    res = exec_filter.run_exec(
        f'"{sys.executable}" -c "[print(f\'AssetDatabase: Refresh {{i}}\') for i in range(25)]; print(\'error CS0246: missing\'); print(\'Build failed\')"',
        cwd=tmp_path,
    )
    assert res["ref_id"] is not None
    raw_content = raw_store.read_raw(res["ref_id"], start_line=1, end_line=20)
    assert "AssetDatabase: Refresh" in raw_content["text"]


# ---------------------------------------------------------------------------
# 4. Unity / Game-Dev Pack (Node guard-rules.mjs)
# ---------------------------------------------------------------------------


def test_guard_rules_unity_pack_rules(tmp_path: Path) -> None:
    guard_url = GUARD_RULES.as_uri()
    scene_file = tmp_path / "Main.unity"
    scene_file.write_text("%YAML 1.1\n" + ("x: 1\n" * 1500), encoding="utf-8")
    small_meta = tmp_path / "Small.meta"
    small_meta.write_text("fileFormatVersion: 2\nguid: 1234\n", encoding="utf-8")

    commands = {
        "copy_datastore": 'Copy-Item -Recurse "Library\\DataStore" "tmp\\ds"',
        "copy_uds": "robocopy Library/PackageCache out UDSData_1",
        "copy_normal": "Copy-Item Assets/Foo.cs Assets/FooBackup.cs",
        "poll_unity": "while ($true) { Get-Process Unity; Start-Sleep 2 }",
        "poll_sleep_unity": "Start-Sleep 5; Unity.exe -batchmode",
        "poll_editor_log": "Get-Content Editor.log -Wait",
        "unity_sync": "Unity.exe -batchmode -quit -logFile -",
        "editor_tail": "Get-Content Editor.log -Tail 20",
        "read_big_unity": f'Get-Content "{scene_file}"',
        "read_bounded_unity": f'Get-Content "{scene_file}" -TotalCount 25',
        "read_small_meta": f'Get-Content "{small_meta}"',
        "b64_png_stdout": 'python -c "import base64; print(base64.b64encode(open(\'shot.png\',\'rb\').read()))"',
        "b64_wav_ps": "[Convert]::ToBase64String([IO.File]::ReadAllBytes('sfx.wav'))",
        "b64_to_tmp": 'python -c "import base64; open(\'.omo/tmp/shot.b64\',\'wb\').write(base64.b64encode(open(\'shot.png\',\'rb\').read()))"',
    }

    js = (
        f'import {{ evaluateShellCommand }} from "{guard_url}";\n'
        f"const cmds = {json.dumps(commands)};\n"
        f"const cwd = {json.dumps(str(tmp_path))};\n"
        "const out = {};\n"
        "for (const [k, cmd] of Object.entries(cmds)) out[k] = evaluateShellCommand(cmd, { cwd });\n"
        "console.log(JSON.stringify(out));\n"
    )
    res = _run_node_eval(js, cwd=tmp_path)

    assert res["copy_datastore"]["blocked"] is True
    assert res["copy_datastore"]["rule"] == "unity-library-copy"
    assert res["copy_uds"]["blocked"] is True
    assert res["copy_uds"]["rule"] == "unity-library-copy"
    assert res["copy_normal"]["blocked"] is False

    assert res["poll_unity"]["blocked"] is True
    assert res["poll_unity"]["rule"] == "unity-polling-loop"
    assert res["poll_sleep_unity"]["blocked"] is True
    assert res["poll_sleep_unity"]["rule"] == "unity-polling-loop"
    assert res["poll_editor_log"]["blocked"] is True
    assert res["poll_editor_log"]["rule"] == "unity-polling-loop"
    assert res["unity_sync"]["blocked"] is False
    assert res["editor_tail"]["blocked"] is False

    assert res["read_big_unity"]["blocked"] is True
    assert res["read_big_unity"]["rule"] == "unity-large-yaml-read"
    assert res["read_bounded_unity"]["blocked"] is False
    assert res["read_small_meta"]["blocked"] is False

    assert res["b64_png_stdout"]["blocked"] is True
    assert res["b64_png_stdout"]["rule"] == "base64-media-stdout"
    assert res["b64_wav_ps"]["blocked"] is True
    assert res["b64_wav_ps"]["rule"] == "base64-media-stdout"
    assert res["b64_to_tmp"]["blocked"] is False


# ---------------------------------------------------------------------------
# 5. Version Bump & Release Workflow
# ---------------------------------------------------------------------------


def test_version_0_3_0_and_release_workflow() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == agent_hub.__version__
    assert agent_hub.__version__ == "0.4.1"
    session_start_src = (
        REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"
    ).read_text(encoding="utf-8")
    assert f'const PARTISPANYA_VERSION = "{agent_hub.__version__}";' in session_start_src

    wf_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    assert wf_path.is_file()
    wf_text = wf_path.read_text(encoding="utf-8")
    assert "contents: write" in wf_text
    assert "workflow_dispatch" in wf_text
    assert "pyproject.toml" in wf_text
    assert "gh release create" in wf_text
