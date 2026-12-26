"""Tests for P1.3: session_xray (R06, 4 metrics, filtering) and handoff (ADR-1)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_hub.handoff import build_handoff_packet, evaluate_context_thresholds
from agent_hub.session_xray import scan_sessions
from agent_hub.state_manager import save_state


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_r06_low_token_idle_session_not_marathon(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=120)).isoformat()
    _write_jsonl(
        sessions_dir / "old_tiny.jsonl",
        [
            {"timestamp": old_ts, "model": "gpt-6-astra", "total_tokens": 10},
        ],
    )

    result = scan_sessions(root=tmp_path, sessions_dir=sessions_dir)
    assert len(result["sessions"]) == 1
    s = result["sessions"][0]

    assert s["activity_status"] in ("expired", "idle")
    assert s["activity_status"] == "expired"
    assert s["is_marathon"] is False
    assert s["astra_marathon_warning"] is False
    assert result["warnings"] == []


def test_four_separated_metrics_unavailable_defaults(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    now_ts = datetime.now(timezone.utc).isoformat()
    _write_jsonl(
        sessions_dir / "no_ctx.jsonl",
        [
            {"timestamp": now_ts, "model": "gpt-6-luna", "total_tokens": 1200},
        ],
    )

    result = scan_sessions(root=tmp_path, sessions_dir=sessions_dir)
    s = result["sessions"][0]

    assert s["active_context_tokens"] is None
    assert s["active_context_status"] == "unavailable"
    assert isinstance(s["lifetime_tokens"], int) and s["lifetime_tokens"] >= 1200
    assert s["estimated_tokens"] == s["lifetime_tokens"]
    assert s["provider_quota"] == {"status": "unavailable", "note": "Never estimated"}
    assert s["activity_status"] == "active"


def test_four_separated_metrics_with_real_data(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    idle_ts = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()
    _write_jsonl(
        sessions_dir / "with_ctx.jsonl",
        [
            {
                "timestamp": idle_ts,
                "model": "gpt-6-luna",
                "total_tokens": 50000,
                "active_context_tokens": 12000,
                "provider_quota": {"status": "available", "remaining": 80, "limit": 100},
            },
        ],
    )

    result = scan_sessions(root=tmp_path, sessions_dir=sessions_dir)
    s = result["sessions"][0]

    assert s["active_context_tokens"] == 12000
    assert s["active_context_status"] == "available"
    assert s["lifetime_tokens"] == 50000
    assert s["provider_quota"] == {"status": "available", "remaining": 80, "limit": 100}
    assert s["activity_status"] == "idle"


def test_scan_sessions_filter_by_project_root_and_profile(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    now_ts = datetime.now(timezone.utc).isoformat()

    _write_jsonl(
        sessions_dir / "s_a_work.jsonl",
        [{"timestamp": now_ts, "cwd": str(proj_a), "profile": "work", "total_tokens": 100}],
    )
    _write_jsonl(
        sessions_dir / "s_a_personal.jsonl",
        [{"timestamp": now_ts, "cwd": str(proj_a / "sub"), "profile": "personal", "total_tokens": 100}],
    )
    _write_jsonl(
        sessions_dir / "s_b_work.jsonl",
        [{"timestamp": now_ts, "cwd": str(proj_b), "profile": "work", "total_tokens": 100}],
    )
    _write_jsonl(
        sessions_dir / "s_none.jsonl",
        [{"timestamp": now_ts, "total_tokens": 100}],
    )

    by_root = scan_sessions(root=tmp_path, sessions_dir=sessions_dir, project_root=proj_a)
    assert sorted(s["session_id"] for s in by_root["sessions"]) == ["s_a_personal", "s_a_work"]

    by_profile = scan_sessions(root=tmp_path, sessions_dir=sessions_dir, profile="work")
    assert sorted(s["session_id"] for s in by_profile["sessions"]) == ["s_a_work", "s_b_work"]

    by_both = scan_sessions(
        root=tmp_path, sessions_dir=sessions_dir, project_root=proj_a, profile="work"
    )
    assert [s["session_id"] for s in by_both["sessions"]] == ["s_a_work"]


def test_evaluate_context_thresholds_bands_and_never_hard_blocks() -> None:
    cases = [
        (0, "normal"),
        (59, "normal"),
        (60, "normal_watch"),
        (74, "normal_watch"),
        (75, "checkpoint"),
        (84, "checkpoint"),
        (85, "handoff_prepare"),
        (89, "handoff_prepare"),
        (90, "handoff_ready"),
        (120, "handoff_ready"),
    ]
    for tokens, expected_stage in cases:
        res = evaluate_context_thresholds(tokens, usable_window_tokens=100, preset="balanced")
        assert res["stage"] == expected_stage, f"tokens={tokens}: got {res['stage']}"
        assert res["hard_block"] is False
        assert res["window_source"] == "usable_window"

    soft = evaluate_context_thresholds(80, usable_window_tokens=None, soft_target_tokens=100)
    assert soft["stage"] == "checkpoint"
    assert soft["window_source"] == "soft_target"
    assert soft["hard_block"] is False

    unknown_win = evaluate_context_thresholds(50, usable_window_tokens=None, soft_target_tokens=None)
    assert unknown_win["stage"] == "unknown"
    assert unknown_win["action"] == "none"
    assert unknown_win["hard_block"] is False

    unknown_tok = evaluate_context_thresholds(None, usable_window_tokens=100)
    assert unknown_tok["stage"] == "unknown"
    assert unknown_tok["action"] == "none"
    assert unknown_tok["hard_block"] is False


def test_build_handoff_packet_collects_state_git_and_workers_untouched(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    save_state(
        tmp_path,
        {
            "locked_decisions": ["Keep 5 fixed MCP tools", "Never hard block"],
            "active_task": {
                "id": "P1.3",
                "title": "Xray and handoff",
                "status": "in_progress",
                "retry_count": 0,
                "target_files": ["src/agent_hub/handoff.py"],
            },
            "next_queue": [{"id": "P1.4", "title": "Follow-up"}],
        },
    )

    workers_dir = tmp_path / ".agent-hub" / "workers"
    workers_dir.mkdir(parents=True, exist_ok=True)
    worker_file = workers_dir / "worker-1.json"
    worker_payload = {"worker_id": "worker-1", "status": "running", "task": "P1.3"}
    original_text = json.dumps(worker_payload)
    worker_file.write_text(original_text, encoding="utf-8")

    packet = build_handoff_packet(tmp_path, current_context_generation=2)

    assert packet["current_context_generation"] == 2
    assert packet["next_context_generation"] == 3
    assert packet["locked_decisions"] == ["Keep 5 fixed MCP tools", "Never hard block"]
    assert len(packet["active_tasks"]) == 2
    assert packet["active_tasks"][0]["id"] == "P1.3"
    assert packet["git_branch"] != ""
    assert len(packet["head_sha"]) >= 7
    assert packet["active_workers"] == [worker_payload]
    # Worker file must remain strictly untouched
    assert worker_file.read_text(encoding="utf-8") == original_text
