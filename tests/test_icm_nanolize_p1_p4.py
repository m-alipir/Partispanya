"""Integration & E2E tests for P1 (lazy skill load), P2 (ICM disciplines & hygiene),
P3 (nano-coding skill), and P4 (Evidence Gate verifier integrity + output_sha256).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_hub.doctor import check_context_hygiene, run_doctor
from agent_hub.exec_filter import run_exec
from agent_hub.project_graph import hub_project_action, init_project
from agent_hub.skill_loader import list_skills_index, load_skill_body
from agent_hub.state_manager import MAX_STATE_MD_LINES, load_state, render_state_md, save_state
from agent_hub.task_board import (
    create_task,
    get_board_status,
    get_task_board_db_path,
    init_task_board,
    render_tasks_md_from_board,
)
from agent_hub.telemetry import log_telemetry

ROOT = Path(__file__).resolve().parent.parent
STOP_HOOK = ROOT / "adapters" / "codex" / "codex-stop.mjs"


@pytest.fixture(autouse=True)
def _isolate_agent_hub_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub_home = tmp_path / "isolated_hub_home"
    hub_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))


def _extract_mcp_text(res: object) -> str:
    content = getattr(res, "content", None) or []
    return "\n".join(str(getattr(item, "text", "")) for item in content)


def _run_stop(cwd: Path, fake_home: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env.pop("PARTISPANYA_DISABLED", None)
    return subprocess.run(
        ["node", str(STOP_HOOK)],
        input=json.dumps({"cwd": str(cwd)}),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


def _init_git_repo_with_test(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    hub = repo / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "manifest.json").write_text(json.dumps({"tier": "small"}), encoding="utf-8")
    return head


def test_p1_p3_lazy_skill_loading_and_nano_coding_mcp_e2e(tmp_path: Path) -> None:
    """P1 + P3: Bundled nano-coding skill is discoverable and loadable via real MCP stdio."""
    skills = list_skills_index()
    names = {item["name"] for item in skills}
    assert "nano-coding" in names
    assert "multi-agent-orchestration" in names

    loaded = load_skill_body("nano-coding", max_lines=20)
    assert loaded["found"] is True
    assert loaded["returned_lines"] == 20
    assert loaded["truncated"] is True
    assert "Nano Coding (Partispanya Edition)" in loaded["body"]

    # Direct hub_project action checks (list + load + line cap + missing skill)
    proj = tmp_path / "proj"
    proj.mkdir()
    init_project(proj, local_only=True)

    list_res = hub_project_action("skills", project_root=proj)
    assert "nano-coding" in list_res["text"]
    assert "load:<name>" in list_res["text"]

    load_res = hub_project_action("skills", query="load:nano-coding", project_root=proj)
    assert "Skill `nano-coding`" in load_res["text"]
    assert "Never skip real verification or weaken tests" in load_res["text"]

    cap_res = hub_project_action("skills", query="load:nano-coding:12", project_root=proj)
    assert "(12/" in cap_res["text"]
    assert "truncated" in cap_res["text"]

    miss_res = hub_project_action("skills", query="load:does-not-exist-xyz", project_root=proj)
    assert "Skill not found" in miss_res["text"]

    # Real MCP stdio round-trip
    hub_home = tmp_path / "hub_home"
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["AGENT_HUB_NO_AUTO_UI"] = "1"
    env["PYTHONPATH"] = str(ROOT / "src")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agent_hub.server"],
        cwd=str(proj),
        env=env,
    )

    async def _call_mcp() -> str:
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                res = await session.call_tool(
                    "hub_project",
                    {"action": "skills", "query": "load:nano-coding", "project_root": str(proj)},
                )
                return _extract_mcp_text(res)

    mcp_text = asyncio.run(_call_mcp())
    assert "Skill `nano-coding`" in mcp_text
    assert "Evidence Gate" in mcp_text


def test_p2_negative_scope_and_context_hygiene(tmp_path: Path) -> None:
    """P2: exclude_paths persists in state_manager & task_board (with DB migration) and doctor checks doc hygiene."""
    proj = tmp_path / "icm_proj"
    proj.mkdir()
    init_project(proj, local_only=True)

    # 1. state_manager exclude_paths + <=44 line cap
    state = load_state(proj)
    state["active_task"] = {
        "id": "T10",
        "title": "Refactor cache",
        "target_files": ["src/cache.py"],
        "exclude_paths": ["_references/", "docs/legacy/"],
        "acceptance_criteria": ["pytest passes"],
        "status": "in_progress",
    }
    saved = save_state(proj, state)
    assert saved["active_task"]["exclude_paths"] == ["_references/", "docs/legacy/"]
    md = render_state_md(saved)
    assert "- Skip: _references/, docs/legacy/" in md
    assert len(md.splitlines()) <= MAX_STATE_MD_LINES

    # 2. task_board legacy DB migration + exclude_paths persistence & rendering
    db_path = get_task_board_db_path(proj)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ready',
            priority INTEGER NOT NULL DEFAULT 1,
            acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            target_files_json TEXT NOT NULL DEFAULT '[]',
            lease_owner TEXT,
            lease_epoch INTEGER NOT NULL DEFAULT 0,
            lease_expires_at REAL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            handoff_note TEXT NOT NULL DEFAULT '',
            result_summary TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    init_task_board(proj)
    created = create_task(
        proj,
        task_id="T-SKIP",
        title="Scoped worker task",
        target_files=["src/app.py"],
        exclude_paths=["vendor/", "dist/"],
    )
    assert created["task"]["exclude_paths"] == ["vendor/", "dist/"]
    board = get_board_status(proj)
    assert board["tasks"][0]["exclude_paths"] == ["vendor/", "dist/"]
    tasks_md = render_tasks_md_from_board(proj).read_text(encoding="utf-8")
    assert "skip=vendor/, dist/" in tasks_md

    # 3. Context hygiene check in doctor
    clean = check_context_hygiene(proj)
    assert clean["status"] == "OK"
    assert clean["warnings"] == []

    # Bloated CLAUDE.md (>80 lines) + bloated ref doc (>200 lines) + ignored legacy-instructions.md
    (proj / "CLAUDE.md").write_text("\n".join(f"line {i}" for i in range(95)) + "\n", encoding="utf-8")
    docs_dir = proj / ".agent-hub" / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "guide.md").write_text("\n".join(f"doc {i}" for i in range(220)) + "\n", encoding="utf-8")
    (docs_dir / "legacy-instructions.md").write_text("\n".join(f"old {i}" for i in range(400)) + "\n", encoding="utf-8")

    warn = check_context_hygiene(proj)
    assert warn["status"] == "WARN"
    warned_paths = {w["path"] for w in warn["warnings"]}
    assert "CLAUDE.md" in warned_paths
    assert ".agent-hub/docs/guide.md" in warned_paths
    assert ".agent-hub/docs/legacy-instructions.md" not in warned_paths

    doc_report = run_doctor(project_root=proj)
    assert doc_report["context_hygiene"]["status"] == "WARN"


def test_p4_verifier_integrity_hash_and_test_tamper_e2e(tmp_path: Path) -> None:
    """P4: run_exec emits output_sha256, telemetry records it, and codex-stop detects out-of-scope test edits."""
    fake_home = tmp_path / "home"
    repo = tmp_path / "repo"
    head = _init_git_repo_with_test(repo)

    # 1. Verify run_exec output_sha256 + log_telemetry persistence
    old_home = os.environ.get("AGENT_HUB_HOME")
    os.environ["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    try:
        exec_res = run_exec(
            command=f'"{sys.executable}" -c "print(\'verifier-ok-123\')"',
            cwd=str(repo),
            project_root=repo,
        )
        assert exec_res["exit_code"] == 0
        expected_hash = hashlib.sha256("verifier-ok-123\n".encode("utf-8")).hexdigest()
        # Normalize CRLF vs LF across platforms
        actual_hash = exec_res["output_sha256"]
        assert isinstance(actual_hash, str) and len(actual_hash) == 64
        crlf_hash = hashlib.sha256("verifier-ok-123\r\n".encode("utf-8")).hexdigest()
        assert actual_hash in {expected_hash, crlf_hash}

        rec = log_telemetry(
            tool="hub_exec",
            raw_chars=exec_res["raw_chars"],
            returned_chars=exec_res["returned_chars"],
            project_root=repo,
            exit_code=0,
            cmd="pytest -q",
            commit=head,
            raw_ref="exec_testref123",
            output_sha256=actual_hash,
        )
        assert rec["raw_ref"] == "exec_testref123"
        assert rec["output_sha256"] == actual_hash
    finally:
        if old_home is None:
            os.environ.pop("AGENT_HUB_HOME", None)
        else:
            os.environ["AGENT_HUB_HOME"] = old_home

    # 2. Case A: Clean scoped edit (only src/app.py changed) -> no tamper, hash & ref bound in evidence
    (repo / ".agent-hub" / "state.json").write_text(
        json.dumps(
            {
                "active_task": {
                    "id": "T42",
                    "title": "Fix add",
                    "target_files": ["src/app.py"],
                    "status": "in_progress",
                }
            }
        ),
        encoding="utf-8",
    )
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")

    proc_clean = _run_stop(repo, fake_home)
    assert proc_clean.returncode == 0
    ev_path = repo / ".agent-hub" / "evidence" / "T42.json"
    assert ev_path.is_file()
    ev_clean = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev_clean["raw_ref"] == "exec_testref123"
    assert ev_clean["output_sha256"] == actual_hash
    assert ev_clean["test_files_modified"] is False
    assert ev_clean["test_tamper_risk"] is False
    assert ev_clean["needs_human_review"] is False

    # 3. Case B: Adding a NEW untracked test file does NOT falsely trigger test_tamper_risk
    (repo / "tests" / "test_new_case.py").write_text("def test_new():\n    assert True\n", encoding="utf-8")
    proc_new_test = _run_stop(repo, fake_home)
    assert proc_new_test.returncode == 0
    ev_new = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev_new["test_files_modified"] is True
    assert "tests/test_new_case.py" in ev_new["modified_test_files"]
    assert ev_new["test_tamper_risk"] is False
    assert ev_new["needs_human_review"] is False

    # 4. Case C: Modifying an EXISTING tracked test file outside target_files triggers test_tamper_risk
    (repo / "tests" / "test_app.py").write_text("def test_add():\n    assert True  # weakened\n", encoding="utf-8")
    proc_tamper = _run_stop(repo, fake_home)
    assert proc_tamper.returncode == 0
    ev_tamper = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev_tamper["test_tamper_risk"] is True
    assert ev_tamper["needs_human_review"] is True
    assert "tests/test_app.py" in ev_tamper["unexpected_test_files"]
    state_md = (repo / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
    assert "Verifier integrity notice" in state_md

    # 5. Case D: When tests/test_app.py IS explicitly in active_task.target_files, no tamper risk
    state_after = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    state_after["active_task"]["target_files"] = ["src/app.py", "tests/test_app.py"]
    (repo / ".agent-hub" / "state.json").write_text(json.dumps(state_after), encoding="utf-8")
    proc_scoped_test = _run_stop(repo, fake_home)
    assert proc_scoped_test.returncode == 0
    ev_scoped = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev_scoped["test_tamper_risk"] is False
    assert ev_scoped["needs_human_review"] is False
