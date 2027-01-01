"""Regression & E2E tests for:
1. Windows backslash temp/pytest path filtering (`_is_temp_or_pytest_path` & `list_registered_projects`)
2. Tier-based, user-confirmed Graphify advisory (`small` silent, `medium` conditional, `large` strong, `graphify_opt_out`)
3. EN/TR OS locale auto-detection, `/api/preferences` API, and Hub UI language switcher
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agent_hub.config import (
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    detect_system_language,
    get_effective_language,
    set_language,
)
from agent_hub.project_graph import (
    DRIFT_CHECK_FILENAME,
    _is_temp_or_pytest_path,
    build_graphify_advisory,
    check_project_drift,
    init_project,
    list_registered_projects,
    register_project,
)
from agent_hub.state_manager import build_session_start_briefing
from agent_hub.ui_server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_SESSION_START = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"


def test_windows_backslash_temp_path_is_filtered_and_not_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate non-temp AGENT_HUB_HOME (like C:\Users\Mali\.agent-hub)
    fake_hub_home = tmp_path / "real_hub_home"
    fake_hub_home.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(fake_hub_home))

    assert _is_temp_or_pytest_path(Path(r"C:\Users\Mali\AppData\Local\Temp\pytest-of-Mali\pytest-217\proj")) is True
    assert _is_temp_or_pytest_path(tmp_path / "pytest-999" / "icm_proj") is True

    # Force _is_temp_or_pytest_path to treat fake_hub_home as non-temp while pytest temp dir is temp
    orig_fn = _is_temp_or_pytest_path

    def _fake_is_temp(p: Path) -> bool:
        norm = str(p).replace("\\", "/").lower()
        if norm.startswith(str(fake_hub_home).replace("\\", "/").lower()):
            return False
        return orig_fn(p)

    monkeypatch.setattr("agent_hub.project_graph._is_temp_or_pytest_path", _fake_is_temp)

    temp_proj = tmp_path / "pytest-123" / "icm_proj"
    temp_proj.mkdir(parents=True)
    register_project(temp_proj)

    # Must not be registered in projects.json or returned by list_registered_projects()
    assert list_registered_projects() == []


def test_tier_based_graphify_advisory_and_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    proj = tmp_path / "tiered_proj"
    proj.mkdir()
    init_project(proj, local_only=True, sync_codex=False)
    manifest_path = proj / PROJECT_HUB_DIR / MANIFEST_FILENAME

    # 1. Small tier -> no graphify missing drift, no advisory
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["tier"] = "small"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    assert build_graphify_advisory(proj) == ""
    drift_small = check_project_drift(proj, force=True, codex_hooks_paths=[])
    assert "graphify missing" not in drift_small["issues"]

    # 2. Medium tier -> conditional advisory asking user first
    manifest["tier"] = "medium"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    adv_med = build_graphify_advisory(proj)
    assert "Graphify Advisory (medium project)" in adv_med
    assert "Ask the user" in adv_med
    drift_med = check_project_drift(proj, force=True, codex_hooks_paths=[])
    assert "graphify missing" in drift_med["issues"]
    assert "hub upgrade --all" not in drift_med["nudge"]

    # 3. Large tier -> strong advisory asking user first (Python + Node codex-session-start.mjs)
    manifest["tier"] = "large"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    adv_large = build_graphify_advisory(proj)
    assert "Graphify Advisory (large project — strongly recommended)" in adv_large
    assert "Ask the user first" in adv_large
    brief_large = build_session_start_briefing(proj)
    assert "Graphify Advisory (large project" in brief_large

    fake_home = tmp_path / "fake_home"
    env = os.environ.copy()
    env.pop("PARTISPANYA_DISABLED", None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["CODEX_HOME"] = str(fake_home / ".codex")
    env["AGENT_HUB_HOME"] = str(hub_home)
    proc = subprocess.run(
        ["node", str(CODEX_SESSION_START)],
        input=json.dumps({"cwd": str(proj)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=True,
    )
    ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Graphify Advisory (large project" in ctx

    # 4. Opt-out silences both drift and advisory
    manifest["graphify_opt_out"] = True
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if (hub_home / DRIFT_CHECK_FILENAME).is_file():
        (hub_home / DRIFT_CHECK_FILENAME).unlink()
    assert build_graphify_advisory(proj) == ""
    drift_opt_out = check_project_drift(proj, force=True, codex_hooks_paths=[])
    assert "graphify missing" not in drift_opt_out["issues"]


def test_en_tr_locale_detection_and_preferences_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    # Non-Turkish locale -> English; Turkish locale -> Turkish
    monkeypatch.delenv("PARTISPANYA_LANG", raising=False)
    monkeypatch.delenv("AGENT_HUB_LANG", raising=False)
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert detect_system_language() == "en"
    assert get_effective_language() == "en"

    monkeypatch.setenv("LC_ALL", "tr_TR.UTF-8")
    assert detect_system_language() == "tr"
    assert get_effective_language() == "tr"

    # Explicit user preference overrides OS locale
    set_language("en")
    assert get_effective_language() == "en"

    # Hub UI /api/preferences round-trip + HTML contains language switcher
    client = TestClient(create_app(), base_url="http://127.0.0.1:8765")
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert 'id="lang-select"' in r_index.text

    r_get = client.get("/api/preferences")
    assert r_get.status_code == 200
    data = r_get.json()
    assert data["ok"] is True
    assert data["language"] == "en"
    assert data["effective_language"] == "en"
    assert data["detected_language"] == "tr"

    r_post = client.post(
        "/api/preferences",
        json={"language": "tr"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_post.status_code == 200
    assert r_post.json()["effective_language"] == "tr"

    r_bad = client.post(
        "/api/preferences",
        json={"language": "fr"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_bad.status_code == 400
