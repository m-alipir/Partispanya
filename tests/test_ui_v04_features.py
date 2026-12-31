"""Tests for v0.4 Hub UI endpoints: massive tier, support bundle, lessons, task board, telemetry."""

from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path

from starlette.testclient import TestClient

from agent_hub.lessons import add_lesson_candidate
from agent_hub.project_graph import init_project
from agent_hub.ui_server import create_app


_LOCAL_HEADERS = {
    "host": "127.0.0.1:8765",
    "origin": "http://127.0.0.1:8765",
    "content-type": "application/json",
}


def test_ui_v04_endpoints_end_to_end(tmp_path: Path, monkeypatch) -> None:
    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("PARTISPANYA_NO_TELEMETRY", raising=False)

    project = tmp_path / "demo_proj"
    project.mkdir()
    init_project(project)

    app = create_app()
    client = TestClient(app)

    # 1. Index HTML contains v0.4 UI controls
    idx = client.get("/")
    assert idx.status_code == 200
    assert "massive" in idx.text
    assert "download-bundle-btn" in idx.text
    assert "lessons-compact-btn" in idx.text
    assert "taskboard-toggle-btn" in idx.text
    assert "save-telemetry-btn" in idx.text

    # 2. Switch tier to massive via UI API
    r_tier = client.post(
        "/api/projects/tier",
        headers=_LOCAL_HEADERS,
        json={"root": str(project), "tier": "massive"},
    )
    assert r_tier.status_code == 200
    assert r_tier.json()["tier"] == "massive"
    assert r_tier.json()["max_parallel_workers_cap"] == 10

    # 3. Lessons GET -> compact -> apply -> rollback
    add_lesson_candidate(
        project,
        lesson="Always run targeted pytest after editing ui_server routes.",
        outcome="worked",
        evidence="test_ui_v04_endpoints_end_to_end",
        tags=["ui", "tests"],
        priority=2,
    )
    r_les = client.get(f"/api/projects/lessons?root={project}")
    assert r_les.status_code == 200
    assert r_les.json()["inbox_count"] == 1
    assert r_les.json()["max_chars"] == 5000

    r_comp = client.post(
        "/api/projects/lessons/compact",
        headers=_LOCAL_HEADERS,
        json={"root": str(project), "scope": "project"},
    )
    assert r_comp.status_code == 200
    assert r_comp.json()["ok"] is True

    r_app = client.post(
        "/api/projects/lessons/apply",
        headers=_LOCAL_HEADERS,
        json={"root": str(project), "scope": "project"},
    )
    assert r_app.status_code == 200
    assert r_app.json()["applied"] is True

    # 4. Experimental SQLite Task Board toggle on massive tier
    r_tb_get = client.get(f"/api/projects/task-board?root={project}")
    assert r_tb_get.status_code == 200
    assert r_tb_get.json()["experimental"]["eligible_tier"] is True
    assert r_tb_get.json()["experimental"]["enabled"] is False

    r_tb_on = client.post(
        "/api/projects/task-board/toggle",
        headers=_LOCAL_HEADERS,
        json={"root": str(project), "enabled": True},
    )
    assert r_tb_on.status_code == 200
    assert r_tb_on.json()["experimental"]["enabled"] is True
    assert r_tb_on.json()["board"]["initialized"] is True

    # 5. Telemetry opt-in config GET & POST (dry-run mode)
    r_tel = client.get(f"/api/telemetry/config?root={project}")
    assert r_tel.status_code == 200
    assert r_tel.json()["mode"] == "dry_run"
    assert r_tel.json()["daily_metrics_consent"] is False

    r_tel_post = client.post(
        "/api/telemetry/config",
        headers=_LOCAL_HEADERS,
        json={"install_ping": True, "daily_metrics": True, "root": str(project)},
    )
    assert r_tel_post.status_code == 200
    assert r_tel_post.json()["install_ping_consent"] is True
    assert r_tel_post.json()["daily_metrics_consent"] is True

    # 6. Support bundle .zip download
    r_zip = client.get(f"/api/bundle?project={project}")
    assert r_zip.status_code == 200
    assert r_zip.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(BytesIO(r_zip.content), "r") as zf:
        names = zf.namelist()
        assert "BUNDLE_MANIFEST.txt" in names
        assert "manifest_sanitized.json" in names
