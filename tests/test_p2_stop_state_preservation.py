"""Unit + E2E tests for P2 Stop hook STATE.md preservation and stale-ledger warning."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGY_HOOK = ROOT / "adapters" / "antigravity" / "token_guard.py"
CODEX_STOP_HOOK = ROOT / "adapters" / "codex" / "codex-stop.mjs"


def _load_token_guard():
    spec = importlib.util.spec_from_file_location("token_guard_p2_test", AGY_HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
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


def _run_agy_stop(cwd: Path, fake_home: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    return subprocess.run(
        [sys.executable, str(AGY_HOOK), "--stop"],
        input=json.dumps({"cwd": str(cwd), "hookEventName": "Stop"}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )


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


def test_parse_state_md_sections_both_formats() -> None:
    tg = _load_token_guard()

    md_sm = """# STATE
## Locked Decisions
- Keep hooks zero-dep
- Preserve manual edits
## Active Task
- Task: `P2-1` Fix Stop hooks [in_progress] (retry=1)
- Target: token_guard.py, codex-stop.mjs
- Accept: tests pass; SHA synced
## Next Queue
- Add E2E tests
- Sync installed hooks
## Auto Checkpoint
- TS: 2026-12-28
"""
    parsed = tg._parse_state_md_sections(md_sm)
    assert parsed["locked_decisions"] == ["Keep hooks zero-dep", "Preserve manual edits"]
    assert parsed["active_task"]["id"] == "P2-1"
    assert parsed["active_task"]["title"] == "Fix Stop hooks"
    assert parsed["active_task"]["status"] == "in_progress"
    assert parsed["active_task"]["retry_count"] == 1
    assert parsed["active_task"]["target_files"] == ["token_guard.py", "codex-stop.mjs"]
    assert parsed["active_task"]["acceptance_criteria"] == ["tests pass", "SHA synced"]
    assert parsed["next_queue"] == ["Add E2E tests", "Sync installed hooks"]

    md_adapter = """# STATE (auto-generated)
## Locked Decisions
- (none)
## Active Task
- [P2-2] Verify Codex stop hook (retry=0, status=in_progress)
## Next Queue
- (empty)
"""
    parsed2 = tg._parse_state_md_sections(md_adapter)
    assert "locked_decisions" not in parsed2
    assert "next_queue" not in parsed2
    assert parsed2["active_task"]["id"] == "P2-2"
    assert parsed2["active_task"]["title"] == "Verify Codex stop hook"


def test_agy_stop_preserves_newer_manual_state_md(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    _init_repo(repo)
    hub_dir = repo / ".agent-hub"
    state_json = hub_dir / "state.json"
    state_md = hub_dir / "STATE.md"

    state_json.write_text(
        json.dumps(
            {
                "locked_decisions": ["Old decision"],
                "active_task": {"id": "", "title": "", "retry_count": 0, "status": "idle"},
                "next_queue": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    state_md.write_text(
        "# STATE\n"
        "## Locked Decisions\n"
        "- Never wipe manual STATE.md edits\n"
        "## Active Task\n"
        "- [P2] Preserve manual edits (retry=0, status=in_progress)\n"
        "## Next Queue\n"
        "1. Sync hooks\n"
        "2. Run pytest\n",
        encoding="utf-8",
    )

    proc = _run_agy_stop(repo, fake_home)
    assert proc.returncode == 0
    out = json.loads(proc.stdout.strip())
    assert out["decision"] == "allow"
    assert "reason" not in out  # active_task is non-idle, clean repo

    saved = json.loads(state_json.read_text(encoding="utf-8"))
    assert saved["locked_decisions"] == ["Never wipe manual STATE.md edits"]
    assert saved["active_task"]["id"] == "P2"
    assert saved["active_task"]["title"] == "Preserve manual edits"
    assert saved["next_queue"] == ["Sync hooks", "Run pytest"]
    assert saved["auto_checkpoint"]["stale_ledger_warning"] == ""

    rendered = state_md.read_text(encoding="utf-8")
    assert "Never wipe manual STATE.md edits" in rendered
    assert "Preserve manual edits" in rendered
    assert "Sync hooks" in rendered


def test_agy_stop_backfills_idle_state_json_even_when_md_older(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    _init_repo(repo)
    hub_dir = repo / ".agent-hub"
    state_json = hub_dir / "state.json"
    state_md = hub_dir / "STATE.md"

    state_md.write_text(
        "# STATE\n"
        "## Locked Decisions\n"
        "- Backfilled decision\n"
        "## Active Task\n"
        "- Manual active task\n"
        "## Next Queue\n"
        "- Follow up item\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    state_json.write_text(
        json.dumps(
            {
                "locked_decisions": [],
                "active_task": {"id": "", "title": "", "retry_count": 0, "status": "idle"},
                "next_queue": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    proc = _run_agy_stop(repo, fake_home)
    assert proc.returncode == 0
    saved = json.loads(state_json.read_text(encoding="utf-8"))
    assert saved["locked_decisions"] == ["Backfilled decision"]
    assert saved["active_task"]["title"] == "Manual active task"
    assert saved["next_queue"] == ["Follow up item"]


def test_agy_stop_warns_on_dirty_repo_and_idle_task(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    _init_repo(repo)
    (repo / "README.md").write_text("untracked change\n", encoding="utf-8")
    (repo / ".agent-hub" / "state.json").write_text(
        json.dumps(
            {
                "locked_decisions": [],
                "active_task": {"id": "", "title": "", "retry_count": 0, "status": "idle"},
                "next_queue": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    proc = _run_agy_stop(repo, fake_home)
    assert proc.returncode == 0
    out = json.loads(proc.stdout.strip())
    assert out["decision"] == "allow"
    assert "STATE.md" in out["reason"]

    saved = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    warning = saved["auto_checkpoint"]["stale_ledger_warning"]
    assert warning
    assert "STATE.md" in warning
    assert warning in (repo / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")


def test_codex_stop_preserves_manual_state_md(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    _init_repo(repo)
    hub_dir = repo / ".agent-hub"
    state_json = hub_dir / "state.json"
    state_md = hub_dir / "STATE.md"

    state_json.write_text(
        json.dumps(
            {
                "locked_decisions": ["Stale decision"],
                "active_task": {"id": "", "title": "", "retry_count": 0, "status": "idle"},
                "next_queue": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    state_md.write_text(
        "# STATE\n"
        "## Locked Decisions\n"
        "- Codex manual decision\n"
        "## Active Task\n"
        "- [C2] Keep Codex edits (retry=0, status=in_progress)\n"
        "## Next Queue\n"
        "1. Verify output\n",
        encoding="utf-8",
    )

    proc = _run_codex_stop(repo, fake_home)
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""  # clean repo, non-idle task

    saved = json.loads(state_json.read_text(encoding="utf-8"))
    assert saved["locked_decisions"] == ["Codex manual decision"]
    assert saved["active_task"]["id"] == "C2"
    assert saved["active_task"]["title"] == "Keep Codex edits"
    assert saved["next_queue"] == ["Verify output"]
    assert saved["auto_checkpoint"]["stale_ledger_warning"] == ""

    rendered = state_md.read_text(encoding="utf-8")
    assert "Codex manual decision" in rendered
    assert "Keep Codex edits" in rendered


def test_codex_stop_warns_on_dirty_repo_and_idle_task(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    _init_repo(repo)
    (repo / "README.md").write_text("dirty edit\n", encoding="utf-8")
    (repo / ".agent-hub" / "state.json").write_text(
        json.dumps(
            {
                "locked_decisions": [],
                "active_task": {"id": "", "title": "(none)", "retry_count": 0, "status": "idle"},
                "next_queue": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 1st stop bounces AND includes stale ledger warning
    p1 = _run_codex_stop(repo, fake_home)
    assert p1.returncode == 0
    out1 = json.loads(p1.stdout.strip())
    assert out1["decision"] == "block"
    assert "STATE.md" in out1["reason"]

    saved1 = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    assert "STATE.md" in saved1["auto_checkpoint"]["stale_ledger_warning"]

    # 2nd stop allows AND still emits concise stale ledger warning systemMessage
    p2 = _run_codex_stop(repo, fake_home)
    assert p2.returncode == 0
    out2 = json.loads(p2.stdout.strip())
    assert out2["decision"] == "allow"
    assert "STATE.md" in out2["systemMessage"]
    assert "STATE.md" in (repo / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
