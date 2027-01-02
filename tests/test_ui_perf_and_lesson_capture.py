"""Focused tests for telemetry caching/Windows matching, single-pass stats payload, and codex-stop lesson capture."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agent_hub import lessons, telemetry, ui_server

ROOT = Path(__file__).resolve().parents[1]
CODEX_STOP_HOOK = ROOT / "adapters" / "codex" / "codex-stop.mjs"


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".agent-hub/\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    hub_dir = repo / ".agent-hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps({"schema_version": 2, "preset": "balanced", "session_start_mode": "passive"}, indent=2) + "\n",
        encoding="utf-8",
    )
    return head


def _run_codex_stop(cwd: Path, fake_home: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    return subprocess.run(
        ["node", str(CODEX_STOP_HOOK)],
        input=json.dumps({"cwd": str(cwd)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )


def test_norm_project_root_caching_and_clear() -> None:
    telemetry.clear_jsonl_cache()
    before = telemetry._norm_project_root_cached.cache_info()
    assert before.currsize == 0

    first = telemetry._norm_project_root("C:\\Users\\Mali\\Projects\\DemoProj\\")
    second = telemetry._norm_project_root("C:\\Users\\Mali\\Projects\\DemoProj\\")
    assert first == second

    after = telemetry._norm_project_root_cached.cache_info()
    assert after.misses >= 1
    assert after.hits >= 1

    telemetry.clear_jsonl_cache()
    cleared = telemetry._norm_project_root_cached.cache_info()
    assert cleared.currsize == 0


def test_entry_matches_project_windows_backslashes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Ensure git common dir lookup returns None so pure string/path matching is exercised.
    monkeypatch.setattr(telemetry, "_cached_git_common_dir", lambda _p: None)

    proj = tmp_path / "Partispanya"
    sub = proj / ".worktrees" / "t1"
    proj.mkdir()
    sub.mkdir(parents=True)

    win_proj = str(proj).replace("/", "\\")
    win_sub = str(sub).replace("/", "\\")

    assert telemetry.entry_matches_project({"project_root": win_proj}, "Partispanya") is True
    assert telemetry.entry_matches_project({"project_root": win_proj}, "partispanya") is True
    assert telemetry.entry_matches_project({"project_root": win_sub}, win_proj) is True
    assert telemetry.entry_matches_project({"cwd": r"C:\Work\AlphaRepo"}, "alpharepo") is True
    assert telemetry.entry_matches_project({"project_root": r"C:\Work\AlphaRepo\sub"}, r"C:\Work\AlphaRepo") is True
    assert telemetry.entry_matches_project({"project_root": r"C:\Work\OtherRepo"}, win_proj) is False


def test_build_stats_payload_single_pass_and_ui_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    telemetry.clear_jsonl_cache()

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    telemetry.log_telemetry(tool="hub_read", raw_chars=10_000, returned_chars=2_000, project_root=proj_a, duration_ms=10.0)
    telemetry.log_telemetry(tool="hub_raw", raw_chars=10_000, returned_chars=500, project_root=proj_a, is_refetch=True, duration_ms=5.0)
    telemetry.log_telemetry(tool="hub_read", raw_chars=8_000, returned_chars=1_000, project_root=proj_b, duration_ms=8.0)
    telemetry.log_hook_event("codex", "Stop", "allow", reason="")

    read_calls: list[Path] = []
    orig_iter = ui_server._iter_jsonl

    def counting_iter(path: Path):
        read_calls.append(Path(path))
        return orig_iter(path)

    monkeypatch.setattr(ui_server, "_iter_jsonl", counting_iter)
    # Also ensure telemetry.py functions don't re-read logs when _entries/_hooks are passed.
    monkeypatch.setattr(
        telemetry,
        "_iter_jsonl",
        lambda path: (_ for _ in ()).throw(AssertionError(f"Unexpected re-read of {path}")),
    )

    payload = ui_server._build_stats_payload(project=str(proj_a))
    assert len(read_calls) == 2  # once for hooks.jsonl, once for telemetry.jsonl
    assert payload["total_calls"] == 2
    assert payload["total_saved_chars"] == 17_500
    assert payload["net_roi"]["net_saved_chars"] == 17_000
    assert payload["net_roi"]["status"] == "positive"

    client = TestClient(ui_server.create_app(), base_url="http://127.0.0.1:8765")
    html = client.get("/").text
    assert "AbortController" in html
    assert "AbortError" in html
    assert "statsInFlight" in html
    assert "h.tool || h.rule || h.hook" in html
    assert "last_test_status" in html


def test_codex_stop_captures_lesson_on_fail_to_pass_and_deduplicates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    head = _init_repo(repo)
    hub_dir = repo / ".agent-hub"

    # Previous Stop saw FAIL; active_task has a title.
    (hub_dir / "state.json").write_text(
        json.dumps(
            {
                "active_task": {
                    "id": "L1",
                    "title": "Fix telemetry cache matching",
                    "status": "in_progress",
                    "retry_count": 0,
                    "target_files": ["src/agent_hub/telemetry.py"],
                },
                "auto_checkpoint": {
                    "last_test_status": "FAIL",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # Latest telemetry on HEAD is a passing pytest run.
    (hub_dir / "telemetry.jsonl").write_text(
        json.dumps(
            {
                "ts": "2027-01-02T12:00:00Z",
                "tool": "hub_exec",
                "cmd": "pytest -q tests/test_p1_telemetry_raw.py",
                "exit_code": 0,
                "commit": head,
                "project_root": str(repo),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    p1 = _run_codex_stop(repo, fake_home)
    assert p1.returncode == 0

    inbox = lessons.list_lessons_inbox(repo, scope="project")
    assert len(inbox) == 1
    rec = inbox[0]
    assert rec["agent"] == "codex-stop"
    assert rec["scope"] == "project"
    assert rec["outcome"] == "worked"
    assert "fail-to-pass" in rec["tags"]
    assert rec["paths"] == ["src/agent_hub/telemetry.py"]
    assert rec["fingerprint"] == lessons._normalize_fingerprint(rec["lesson"])
    assert rec["id"].startswith("lsn_")

    saved_state = json.loads((hub_dir / "state.json").read_text(encoding="utf-8"))
    assert saved_state["auto_checkpoint"]["last_lesson_sig"]

    # Repeating Stop without new signals must not duplicate the lesson.
    p2 = _run_codex_stop(repo, fake_home)
    assert p2.returncode == 0
    assert len(lessons.list_lessons_inbox(repo, scope="project")) == 1

    # Verify lessons.prepare_compaction can consume the captured record cleanly.
    staged = lessons.prepare_compaction(repo, scope="project")
    assert staged["ok"] is True
    assert len(staged["added"]) == 1


def test_codex_stop_captures_lesson_on_retry_and_bounce_with_dedup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    head = _init_repo(repo)
    hub_dir = repo / ".agent-hub"

    # Case 1: retry_count >= 1 with completed PASS -> captures once, deduplicates on second Stop.
    (hub_dir / "state.json").write_text(
        json.dumps(
            {
                "active_task": {
                    "id": "L2",
                    "title": "Resolve Windows backslash path bug",
                    "status": "done",
                    "retry_count": 1,
                },
                "stop_bounce_count": 1,
                "auto_checkpoint": {
                    "last_test_status": "PASS",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (hub_dir / "telemetry.jsonl").write_text(
        json.dumps(
            {
                "ts": "2027-01-02T12:05:00Z",
                "tool": "hub_exec",
                "cmd": "pytest -q",
                "exit_code": 0,
                "commit": head,
                "project_root": str(repo),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert _run_codex_stop(repo, fake_home).returncode == 0
    inbox = lessons.list_lessons_inbox(repo, scope="project")
    assert len(inbox) == 1
    assert "retry" in inbox[0]["tags"]
    assert "bounce-fix" in inbox[0]["tags"]

    # Second run with identical retry_count=1, status="done" must deduplicate via last_lesson_sig.
    assert _run_codex_stop(repo, fake_home).returncode == 0
    assert len(lessons.list_lessons_inbox(repo, scope="project")) == 1
