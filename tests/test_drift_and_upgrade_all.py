"""Unit tests for manifest version stamp, lightweight project drift check, and `hub upgrade --all`."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from agent_hub import __version__
from agent_hub.cli import main as cli_main
from agent_hub.config import (
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    STATE_MD_FILENAME,
    get_registry_path,
)
from agent_hub.project_graph import (
    DRIFT_CHECK_FILENAME,
    DRIFT_CHECK_TTL_SECONDS,
    check_project_drift,
    init_project,
    upgrade_all_projects,
)
from agent_hub.state_manager import build_session_start_briefing

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_SESSION_START = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"


@pytest.fixture
def isolated_hub_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    return hub_home


def _make_healthy_project(proj: Path, *, with_graphify: bool = True) -> Path:
    init_project(proj, local_only=False, sync_codex=False)
    if with_graphify:
        out_dir = proj / "graphify-out"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "graph.json").write_text(
            json.dumps({"nodes": [{"id": "n1", "label": "app"}], "links": []}),
            encoding="utf-8",
        )
    return proj


def _write_codex_hooks(path: Path, matcher: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": matcher,
                            "hooks": [{"type": "command", "command": "node codex-pre-cmd.mjs"}],
                        }
                    ]
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def test_init_and_upgrade_stamp_partispanya_version(
    isolated_hub_home: Path,
    tmp_path: Path,
) -> None:
    proj = tmp_path / "fresh_proj"
    proj.mkdir()
    res = init_project(proj, local_only=False, sync_codex=False)
    assert res["partispanya_version"] == __version__

    manifest_path = proj / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["partispanya_version"] == __version__

    # Simulate an older version stamp and verify upgrade=True updates it
    manifest["partispanya_version"] = "0.2.0"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    up_res = init_project(proj, local_only=False, upgrade=True, sync_codex=False)
    assert up_res["upgraded"] is True
    assert "partispanya_version" in up_res["added_fields"]
    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert updated["partispanya_version"] == __version__


def test_drift_check_ttl_skip_expired_and_version_mismatch(
    isolated_hub_home: Path,
    tmp_path: Path,
) -> None:
    proj = _make_healthy_project(tmp_path / "healthy_proj")
    hooks_ok = _write_codex_hooks(tmp_path / "codex_ok" / "hooks.json", "Bash|shell|js|js_repl")

    t0 = 1_700_000_000.0
    first = check_project_drift(proj, now=t0, codex_hooks_paths=[hooks_ok])
    assert first["checked"] is True
    assert first["skipped"] is False
    assert first["issues"] == []
    assert first["nudge"] == ""
    assert (isolated_hub_home / DRIFT_CHECK_FILENAME).is_file()

    # Within 24h TTL and matching version -> fast-path skip
    second = check_project_drift(proj, now=t0 + 60.0, codex_hooks_paths=[hooks_ok])
    assert second["checked"] is False
    assert second["skipped"] is True
    assert second["reason"] == "ttl_valid"
    assert second["issues"] == []
    assert second["nudge"] == ""

    # Force bypasses TTL
    forced = check_project_drift(proj, force=True, now=t0 + 60.0, codex_hooks_paths=[hooks_ok])
    assert forced["checked"] is True
    assert forced["reason"] == "force"

    # Expired TTL (>=24h after last check at t0 + 60) triggers check again
    expired = check_project_drift(
        proj,
        now=t0 + 60.0 + DRIFT_CHECK_TTL_SECONDS + 5.0,
        codex_hooks_paths=[hooks_ok],
    )
    assert expired["checked"] is True
    assert expired["reason"] == "ttl_expired"
    assert expired["issues"] == []

    # Version mismatch triggers immediately even within TTL
    manifest_path = proj / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["partispanya_version"] = "0.2.9"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    mismatch = check_project_drift(
        proj,
        now=t0 + 60.0 + DRIFT_CHECK_TTL_SECONDS + 10.0,
        codex_hooks_paths=[hooks_ok],
    )
    assert mismatch["checked"] is True
    assert mismatch["reason"] == "version_mismatch"
    assert any("manifest version 0.2.9" in item for item in mismatch["issues"])
    assert mismatch["nudge"].startswith("⚠️ Partispanya drift:")
    assert "hub upgrade --all" in mismatch["nudge"]


def test_drift_check_detects_all_issue_types(
    isolated_hub_home: Path,
    tmp_path: Path,
) -> None:
    proj = tmp_path / "drifted_proj"
    hub_dir = proj / PROJECT_HUB_DIR
    hub_dir.mkdir(parents=True)
    # Missing required fields (partispanya_version, preset, session_start_mode, role_policies)
    (hub_dir / MANIFEST_FILENAME).write_text(json.dumps({"schema_version": 1, "tier": "large"}), encoding="utf-8")
    # Missing STATE.md and missing graphify-out/graph.json
    hooks_bad = _write_codex_hooks(tmp_path / "codex_bad" / "hooks.json", "Bash|shell|exec")

    res = check_project_drift(proj, codex_hooks_paths=[hooks_bad])
    assert res["checked"] is True
    joined = " | ".join(res["issues"])
    assert "manifest missing" in joined
    assert "schema_version" in joined
    assert "partispanya_version" in joined
    assert "preset" in joined
    assert "session_start_mode" in joined
    assert "role_policies" in joined
    assert "graphify missing" in joined
    assert "STATE.md missing" in joined
    assert "codex hooks.json missing js matcher" in joined
    assert res["nudge"].startswith("⚠️ Partispanya drift:")
    assert "run 'hub upgrade --all'" in res["nudge"]

    # Stale graphify detection
    out_dir = proj / "graphify-out"
    out_dir.mkdir(parents=True)
    graph_file = out_dir / "graph.json"
    graph_file.write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
    old_ts = time.time() - 3600
    os.utime(graph_file, (old_ts, old_ts))
    src_dir = proj / "src"
    src_dir.mkdir()
    (src_dir / "app.py").write_text("print('newer')\n", encoding="utf-8")

    stale_res = check_project_drift(proj, force=True, codex_hooks_paths=[hooks_bad])
    assert "graphify stale" in stale_res["issues"]


def test_session_start_briefing_and_codex_hook_emit_drift_nudge(
    isolated_hub_home: Path,
    tmp_path: Path,
) -> None:
    proj = _make_healthy_project(tmp_path / "ss_proj", with_graphify=False)
    # Small tier should NOT emit graphify missing drift or advisory
    small_brief = build_session_start_briefing(proj)
    assert "graphify missing" not in small_brief
    assert "Graphify Advisory" not in small_brief

    # Promote to large tier -> emits Graphify Advisory + user-confirmation prompt
    manifest_path = proj / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["tier"] = "large"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    # Clear drift cache so tier change is evaluated fresh
    drift_cache = isolated_hub_home / DRIFT_CHECK_FILENAME
    if drift_cache.is_file():
        drift_cache.unlink()

    brief = build_session_start_briefing(proj)
    assert "⚠️ Partispanya drift:" in brief
    assert "graphify missing" in brief
    assert "Graphify Advisory (large project" in brief
    assert "Ask the user first" in brief

    # Make healthy and verify Node codex-session-start.mjs emits nothing when healthy
    out_dir = proj / "graphify-out"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")

    fake_home = tmp_path / "fake_home"
    fake_codex = fake_home / ".codex"
    _write_codex_hooks(fake_codex / "hooks.json", "Bash|shell|js|js_repl")

    env = os.environ.copy()
    env.pop("PARTISPANYA_DISABLED", None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["CODEX_HOME"] = str(fake_codex)
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")

    proc_ok = subprocess.run(
        ["node", str(CODEX_SESSION_START)],
        input=json.dumps({"cwd": str(proj)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=True,
    )
    ctx_ok = json.loads(proc_ok.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "⚠️ Partispanya drift:" not in ctx_ok

    # Remove js matcher and bump manifest version to trigger drift in codex-session-start.mjs
    _write_codex_hooks(fake_codex / "hooks.json", "Bash|shell")
    manifest_path = proj / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["partispanya_version"] = "0.2.0"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    proc_drift = subprocess.run(
        ["node", str(CODEX_SESSION_START)],
        input=json.dumps({"cwd": str(proj)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=True,
    )
    ctx_drift = json.loads(proc_drift.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "⚠️ Partispanya drift:" in ctx_drift
    assert "codex hooks.json missing js matcher" in ctx_drift
    assert "hub upgrade --all" in ctx_drift


def test_hub_upgrade_all_upgrades_existing_and_prunes_missing(
    isolated_hub_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj_legacy = tmp_path / "legacy_p"
    hub_legacy = proj_legacy / PROJECT_HUB_DIR
    hub_legacy.mkdir(parents=True)
    (hub_legacy / MANIFEST_FILENAME).write_text(
        json.dumps({"tier": "medium", "preset": "economy"}),
        encoding="utf-8",
    )

    proj_fresh = tmp_path / "fresh_p"
    init_project(proj_fresh, local_only=False, sync_codex=False)

    deleted_path = tmp_path / "does_not_exist_anymore"

    # Seed ~/.agent-hub/projects.json with 2 real + 1 deleted path
    registry_path = get_registry_path()
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text(
        json.dumps(
            {
                "version": 1,
                "projects": [
                    {"root": str(proj_legacy), "name": "legacy_p"},
                    {"root": str(proj_fresh), "name": "fresh_p"},
                    {"root": str(deleted_path), "name": "gone"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    rc = cli_main(["upgrade", "--all", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["partispanya_version"] == __version__
    assert out["total_checked"] == 2
    assert out["total_upgraded"] == 1
    assert out["pruned_count"] == 1
    assert str(deleted_path) in out["pruned"]

    # Legacy manifest now has partispanya_version, compaction_mode, context_profile and preserves tier/preset
    upgraded_legacy = json.loads((hub_legacy / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert upgraded_legacy["partispanya_version"] == __version__
    assert upgraded_legacy["tier"] == "medium"
    assert upgraded_legacy["preset"] == "economy"
    assert upgraded_legacy["compaction_mode"] == "native_first"
    assert upgraded_legacy["context_profile"] == "economy"
    assert upgraded_legacy["schema_version"] == 2

    # Explicit user compaction_mode="legacy_hard_block" is preserved across upgrade
    (hub_legacy / MANIFEST_FILENAME).write_text(
        json.dumps({**upgraded_legacy, "compaction_mode": "legacy_hard_block", "partispanya_version": "0.3.1"}),
        encoding="utf-8",
    )
    up_preserve = init_project(proj_legacy, local_only=False, upgrade=True, sync_codex=False)
    assert up_preserve["upgraded"] is True
    preserved = json.loads((hub_legacy / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert preserved["compaction_mode"] == "legacy_hard_block"
    assert preserved["partispanya_version"] == __version__

    # Deleted path was pruned from projects.json
    saved_reg = json.loads(registry_path.read_text(encoding="utf-8"))
    saved_roots = {Path(item["root"]).resolve() for item in saved_reg["projects"]}
    assert proj_legacy.resolve() in saved_roots
    assert proj_fresh.resolve() in saved_roots
    assert len(saved_roots) == 2

    # Running upgrade_all_projects a second time is a no-op
    second = upgrade_all_projects()
    assert second["total_upgraded"] == 0
    assert second["pruned_count"] == 0
