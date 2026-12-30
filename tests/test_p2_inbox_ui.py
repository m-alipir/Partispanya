"""Tests for P2.2 Intervention & Evidence Inbox API in ui_server."""

from __future__ import annotations

import json
from pathlib import Path

from starlette.testclient import TestClient

from agent_hub import ui_server


def test_inbox_rejects_uninitialized_root(tmp_path: Path) -> None:
    uninit = tmp_path / "uninit"
    uninit.mkdir()
    client = TestClient(ui_server.create_app(), base_url="http://127.0.0.1:8765")
    resp = client.get(f"/api/projects/inbox?root={uninit}")
    assert resp.status_code == 403
    assert resp.json()["ok"] is False


def test_inbox_minimal_initialized_root(tmp_path: Path) -> None:
    project = tmp_path / "minimal"
    (project / ".agent-hub").mkdir(parents=True)
    client = TestClient(ui_server.create_app(), base_url="http://127.0.0.1:8765")

    resp = client.get(f"/api/projects/inbox?root={project}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["needs_human_review"] is False
    assert body["evidence_bundles"] == []
    assert body["risk_summary"] == {"high": [], "critical": [], "total_flagged": 0}
    assert body["path_collisions"] == []
    assert set(body["net_roi"].keys()) >= {
        "gross_saved_chars",
        "refetch_chars",
        "net_saved_chars",
        "refetch_ratio",
        "status",
    }


def test_inbox_aggregates_evidence_risk_and_collisions(tmp_path: Path) -> None:
    project = tmp_path / "full"
    hub = project / ".agent-hub"
    evidence_dir = hub / "evidence"
    evidence_dir.mkdir(parents=True)

    (hub / "state.json").write_text(
        json.dumps(
            {
                "active_task": {
                    "id": "T1",
                    "title": "Wire inbox API",
                    "status": "in_progress",
                    "retry": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    (evidence_dir / "T1.json").write_text(
        json.dumps({"task_id": "T1", "status": "passed", "summary": "pytest ok"}),
        encoding="utf-8",
    )
    (hub / "risk-map.json").write_text(
        json.dumps(
            {
                "paths": {
                    "src/agent_hub/ui_server.py": {"level": "high", "source": "human"},
                    "src/agent_hub/auth.py": "critical",
                    "docs/readme.md": "low",
                }
            }
        ),
        encoding="utf-8",
    )
    (hub / "team-claims.json").write_text(
        json.dumps(
            {
                "claims": {
                    "worker-a": ["src/agent_hub/ui_server.py"],
                    "worker-b": ["src/agent_hub/ui_server.py", "src/agent_hub/cli.py"],
                }
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(ui_server.create_app(), base_url="http://127.0.0.1:8765")
    resp = client.get(f"/api/projects/inbox?root={project}")
    assert resp.status_code == 200
    body = resp.json()

    assert body["ok"] is True
    assert body["needs_human_review"] is True
    assert body["active_task"]["id"] == "T1"
    assert len(body["evidence_bundles"]) == 1
    assert body["evidence_bundles"][0]["task_id"] == "T1"
    assert body["risk_summary"]["total_flagged"] == 2
    assert len(body["risk_summary"]["high"]) == 1
    assert len(body["risk_summary"]["critical"]) == 1
    assert body["path_collisions"] == [
        {"path": "src/agent_hub/ui_server.py", "owners": ["worker-a", "worker-b"]}
    ]


def test_stats_payload_includes_pulse_read_savings_and_activity(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    from agent_hub.telemetry import log_hook_event, log_telemetry

    log_telemetry(
        tool="hub_read",
        raw_chars=10_000,
        returned_chars=2_500,
        cache_hit=False,
        project_root=tmp_path,
        duration_ms=12.5,
    )
    log_telemetry(
        tool="hub_read",
        raw_chars=10_000,
        returned_chars=80,
        cache_hit=True,
        project_root=tmp_path,
        duration_ms=2.0,
    )
    log_hook_event("codex", "shell", "deny", reason="blocked test")
    log_hook_event("antigravity", "read_file", "overwrite", reason="line cap")

    client = TestClient(ui_server.create_app(), base_url="http://127.0.0.1:8765")
    resp = client.get("/api/stats")
    assert resp.status_code == 200
    body = resp.json()

    assert body["cache_hits"] == 1
    assert body["cacheable_calls"] == 2
    assert body["effective_reads"] == 2
    assert body["read_saved_calls"] == 2
    assert body["read_savings_pct"] == 87.1
    assert body["net_roi"]["status"] == "positive"
    assert body["pulse"]["mood"] in {"active", "healthy"}
    assert body["pulse"]["denied_count"] == 1
    assert body["pulse"]["overwritten_count"] == 1
    assert body["pulse"]["interventions_count"] == 2
    assert len(body["recent_activity"]) == 2

    html_resp = client.get("/")
    assert html_resp.status_code == 200
    html = html_resp.text
    assert 'id="pulse-card"' in html
    assert 'data-filter="interventions"' in html
    assert 'data-filter="deny"' in html
    assert 'data-filter="overwrite"' in html
    assert 'id="project-inbox-panel"' in html
