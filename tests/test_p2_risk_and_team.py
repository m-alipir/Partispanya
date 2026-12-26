"""Unit tests for P2.1 (risk_map.py) and P2.3 (team_mode.py)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_hub.risk_map import (
    RISK_MAP_FILENAME,
    SCHEMA_VERSION as RISK_SCHEMA_VERSION,
    evaluate_scope_risk,
    infer_baseline_risk,
    upsert_risk_entry,
)
from agent_hub.team_mode import (
    TEAM_CLAIMS_FILENAME,
    check_path_collisions,
    claim_task_paths,
    get_team_status,
    sanitize_shared_payload,
)


# ---------------------------------------------------------------------------
# P2.1: risk_map.py
# ---------------------------------------------------------------------------


def test_infer_baseline_risk_levels() -> None:
    assert infer_baseline_risk("src/payments/stripe_webhook.py") == "critical"
    assert infer_baseline_risk("src/crypto/signing.py") == "critical"
    assert infer_baseline_risk("db/migrations/0001_init.sql") == "critical"
    assert infer_baseline_risk("config/.env.production") == "critical"
    assert infer_baseline_risk("certs/server.pem") == "critical"

    assert infer_baseline_risk("src/auth/jwt_handler.py") == "high"
    assert infer_baseline_risk(".github/workflows/ci.yml") == "high"
    assert infer_baseline_risk("adapters/codex/codex-pre-cmd.mjs") == "high"
    assert infer_baseline_risk(".githooks/pre-commit") == "high"

    assert infer_baseline_risk("src/utils/formatters.py") == "normal"
    assert infer_baseline_risk("README.md") == "normal"


def test_upsert_risk_entry_persists_schema_v1(tmp_path: Path) -> None:
    res = upsert_risk_entry(
        tmp_path,
        "./src\\auth\\login.py",
        "high",
        "Handles session creation",
        source="human",
        commit="abc1234",
    )
    assert res["ok"] is True
    assert res["rejected"] is False
    assert res["path"] == "src/auth/login.py"

    sidecar = tmp_path / ".agent-hub" / RISK_MAP_FILENAME
    assert sidecar.is_file()
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert data["schema_version"] == RISK_SCHEMA_VERSION
    assert data["entries"]["src/auth/login.py"]["level"] == "high"
    assert data["entries"]["src/auth/login.py"]["source"] == "human"
    assert data["entries"]["src/auth/login.py"]["commit"] == "abc1234"
    assert not (tmp_path / "graphify-out").exists()


def test_agent_cannot_downgrade_human_high_or_critical(tmp_path: Path) -> None:
    for human_level, attempted in [("critical", "high"), ("critical", "normal"), ("high", "normal")]:
        rel = f"src/protected_{human_level}_{attempted}.py"
        upsert_risk_entry(tmp_path, rel, human_level, "Owner lock", source="human", commit="111aaa")

        downgrade = upsert_risk_entry(tmp_path, rel, attempted, "Looks safe", source="agent", commit="222bbb")
        assert downgrade["ok"] is False
        assert downgrade["rejected"] is True
        assert downgrade["entry"]["level"] == human_level
        assert downgrade["entry"]["source"] == "human"

    # Agent keeping the same level must preserve human provenance so a 2-step downgrade fails.
    rel = "src/protected_same.py"
    upsert_risk_entry(tmp_path, rel, "high", "Owner lock", source="human", commit="111aaa")
    same = upsert_risk_entry(tmp_path, rel, "high", "Agent note", source="agent", commit="222bbb")
    assert same["ok"] is True
    assert same["entry"]["source"] == "human"
    second_try = upsert_risk_entry(tmp_path, rel, "normal", "Now downgrade", source="agent")
    assert second_try["rejected"] is True

    # Agent IS allowed to upgrade human high -> critical.
    upgrade = upsert_risk_entry(tmp_path, rel, "critical", "Found payment call", source="agent")
    assert upgrade["ok"] is True
    assert upgrade["rejected"] is False
    assert upgrade["entry"]["level"] == "critical"

    # Human IS allowed to downgrade human entry.
    human_down = upsert_risk_entry(tmp_path, rel, "normal", "Refactored away", source="human")
    assert human_down["ok"] is True
    assert human_down["entry"]["level"] == "normal"


def test_upsert_risk_entry_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        upsert_risk_entry(tmp_path, "a.py", "extreme", "bad level")
    with pytest.raises(ValueError):
        upsert_risk_entry(tmp_path, "a.py", "high", "bad source", source="bot")
    with pytest.raises(ValueError):
        upsert_risk_entry(tmp_path, "", "high", "empty path")


def test_evaluate_scope_risk_staleness_and_graphify_overlay(tmp_path: Path) -> None:
    upsert_risk_entry(
        tmp_path,
        "src/core/service.py",
        "high",
        "Reviewed at old commit",
        source="human",
        commit="deadbeef0001",
    )

    graph_dir = tmp_path / "graphify-out"
    graph_dir.mkdir()
    graph_file = graph_dir / "graph.json"
    original_graph = json.dumps(
        {
            "nodes": [
                {
                    "id": "mod_service",
                    "label": "Service",
                    "source_file": "src/core/service.py",
                },
                {
                    "id": "mod_other",
                    "label": "Other",
                    "source_file": "src/other.py",
                },
            ]
        }
    )
    graph_file.write_text(original_graph, encoding="utf-8")

    result = evaluate_scope_risk(
        tmp_path,
        ["src/core/service.py", "src/payments/charge.py", "README.md"],
        current_head_sha="cafebabe9999",
    )
    assert result["max_level"] == "critical"
    assert result["graphify_loaded"] is True
    assert result["stale_files"] == ["src/core/service.py"]
    assert "src/core/service.py" in result["elevated_files"]
    assert "src/payments/charge.py" in result["elevated_files"]

    by_path = {item["path"]: item for item in result["files"]}
    assert by_path["src/core/service.py"]["stale"] is True
    assert len(by_path["src/core/service.py"]["graphify_matches"]) == 1
    assert by_path["src/core/service.py"]["graphify_matches"][0]["id"] == "mod_service"
    assert by_path["src/payments/charge.py"]["level"] == "critical"
    assert by_path["src/payments/charge.py"]["stale"] is False
    assert by_path["README.md"]["level"] == "normal"

    # Graphify file must remain untouched.
    assert graph_file.read_text(encoding="utf-8") == original_graph


def test_evaluate_scope_risk_not_stale_on_matching_sha_prefix(tmp_path: Path) -> None:
    upsert_risk_entry(
        tmp_path,
        "src/auth/tokens.py",
        "high",
        "Fresh",
        source="human",
        commit="abcdef1",
    )
    result = evaluate_scope_risk(
        tmp_path,
        ["src/auth/tokens.py"],
        current_head_sha="abcdef1234567890",
    )
    assert result["stale_files"] == []
    assert result["files"][0]["stale"] is False


# ---------------------------------------------------------------------------
# P2.3: team_mode.py
# ---------------------------------------------------------------------------


def test_solo_mode_default_zero_network(tmp_path: Path) -> None:
    with patch("agent_hub.team_mode.subprocess.run") as mock_run, patch(
        "agent_hub.team_mode.shutil.which"
    ) as mock_which:
        status = get_team_status(tmp_path)
        assert status["enabled"] is False
        assert status["mode"] == "solo"
        assert status["stale"] is False
        assert status["claim_count"] == 0
        mock_run.assert_not_called()
        mock_which.assert_not_called()


def test_claim_and_check_path_collisions_local(tmp_path: Path) -> None:
    c1 = claim_task_paths(
        tmp_path,
        "T1",
        "alice",
        ["src/agent_hub/risk_map.py", "tests/"],
    )
    assert c1["ok"] is True
    assert c1["has_collisions"] is False
    assert (tmp_path / ".agent-hub" / TEAM_CLAIMS_FILENAME).is_file()

    # Same task re-checking its own paths has no collision.
    self_check = check_path_collisions(tmp_path, "T1", ["src/agent_hub/risk_map.py"])
    assert self_check["has_collisions"] is False

    # Other task hits both exact file and directory prefix collision.
    other_check = check_path_collisions(
        tmp_path,
        "T2",
        ["./src\\agent_hub\\risk_map.py", "tests/test_new.py", "README.md"],
    )
    assert other_check["has_collisions"] is True
    hit_paths = {c["path"] for c in other_check["collisions"]}
    assert hit_paths == {"src/agent_hub/risk_map.py", "tests/test_new.py"}
    assert all(c["conflicting_task_id"] == "T1" and c["owner"] == "alice" for c in other_check["collisions"])


def test_team_mode_gh_mirror_online_and_offline_stale(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".agent-hub"
    hub_dir.mkdir(parents=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps({"team_mode": {"enabled": True}}),
        encoding="utf-8",
    )

    # Offline / gh missing -> stale=True, no exception.
    with patch("agent_hub.team_mode.shutil.which", return_value=None):
        status = get_team_status(tmp_path)
        assert status["enabled"] is True
        assert status["gh_available"] is False
        assert status["stale"] is True

    # Online gh mirror -> returns mirrored claim and collision detection works.
    fake_issues = json.dumps(
        [
            {
                "number": 42,
                "title": "Refactor router",
                "labels": [{"name": "agent-hub-claim:T99"}],
                "assignees": [{"login": "bob"}],
                "body": "Claimed files:\n- `src/agent_hub/decision_router.py`\n",
            }
        ]
    )
    fake_proc = subprocess.CompletedProcess(
        args=["gh"],
        returncode=0,
        stdout=fake_issues,
        stderr="",
    )
    with patch("agent_hub.team_mode.shutil.which", return_value="/usr/bin/gh"), patch(
        "agent_hub.team_mode.subprocess.run", return_value=fake_proc
    ):
        status = get_team_status(tmp_path)
        assert status["stale"] is False
        assert len(status["gh_mirror"]) == 1
        assert status["gh_mirror"][0]["owner"] == "bob"

        col = check_path_collisions(tmp_path, "T2", ["src/agent_hub/decision_router.py"])
        assert col["stale"] is False
        assert col["has_collisions"] is True
        assert col["collisions"][0]["source"] == "gh_mirror"
        assert col["collisions"][0]["conflicting_task_id"] == "T99"


def test_sanitize_shared_payload_strips_secrets_transcripts_and_homes() -> None:
    raw = {
        "task_id": "T1",
        "owner": "dev",
        "transcript": "secret conversation content",
        "messages": [{"role": "user", "content": "hi"}],
        "api_key": "sk-1234567890abcdef1234567890",
        "authorization": "Bearer supersecrettoken",
        "nested": {
            "note": (
                "Found key sk-1234567890abcdefghijklmnop and "
                "ghp_1234567890abcdefghijklmno and "
                "token=mysecretvalue at C:\\Users\\Alice\\repo\\file.py "
                "and /home/alice/project and /Users/bob/app"
            ),
            "raw_transcript": "drop me",
            "files": ["/home/charlie/work/a.py", "src/ok.py"],
        },
    }

    clean = sanitize_shared_payload(raw)

    # Sensitive keys stripped completely.
    assert "transcript" not in clean
    assert "messages" not in clean
    assert "api_key" not in clean
    assert "authorization" not in clean
    assert "raw_transcript" not in clean["nested"]

    # Secrets and home paths scrubbed from strings.
    note = clean["nested"]["note"]
    assert "sk-1234567890" not in note
    assert "ghp_1234567890" not in note
    assert "mysecretvalue" not in note
    assert "Alice" not in note
    assert "/home/alice" not in note
    assert "/Users/bob" not in note
    assert "<HOME>" in note
    assert "[REDACTED]" in note
    assert clean["nested"]["files"] == ["<HOME>/work/a.py", "src/ok.py"]

    # Input dict must not be mutated.
    assert "transcript" in raw
