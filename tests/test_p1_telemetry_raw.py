"""Tests for P1.1 (R15) telemetry ROI/status, raw_store query filtering, and S2 Stop hook isolation."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_hub.raw_store import read_raw, save_raw
from agent_hub.server import hub_exec, hub_raw, mcp
from agent_hub.telemetry import compute_net_roi, get_latest_test_status, log_telemetry


@pytest.fixture
def isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    return hub_home


def test_log_telemetry_contextual_fields(isolated_hub: Path, tmp_path: Path) -> None:
    proj = tmp_path / "proj_a"
    proj.mkdir()
    rec = log_telemetry(
        tool="hub_exec",
        raw_chars=1000,
        returned_chars=200,
        project_root=proj,
        session_id="sess-1",
        task_id="T1",
        commit="abc1234",
        exit_code=0,
        cmd="pytest tests/",
        is_refetch=False,
    )
    assert rec["project_root"] == str(proj.resolve())
    assert rec["session_id"] == "sess-1"
    assert rec["task_id"] == "T1"
    assert rec["commit"] == "abc1234"
    assert rec["exit_code"] == 0
    assert rec["cmd"] == "pytest tests/"
    assert rec["is_refetch"] is False
    assert rec["saved_chars"] == 800


def test_compute_net_roi_states(isolated_hub: Path, tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    assert compute_net_roi(project_root=proj_a)["status"] == "no_data"

    # Project A: gross saved 500, refetch 200 -> positive (net 300)
    log_telemetry(tool="hub_exec", raw_chars=700, returned_chars=200, project_root=proj_a)
    log_telemetry(tool="hub_raw", raw_chars=700, returned_chars=200, project_root=proj_a, is_refetch=True)
    roi_a = compute_net_roi(project_root=proj_a)
    assert roi_a["gross_saved_chars"] == 500 + 500
    assert roi_a["refetch_chars"] == 200
    assert roi_a["net_saved_chars"] == 800
    assert roi_a["refetch_ratio"] == 0.2
    assert roi_a["status"] == "positive"

    # Project B: gross saved 100, refetch 400 -> negative (net -300)
    log_telemetry(tool="hub_exec", raw_chars=200, returned_chars=100, project_root=proj_b)
    log_telemetry(tool="hub_read", raw_chars=400, returned_chars=400, project_root=proj_b, is_refetch=True)
    roi_b = compute_net_roi(project_root=proj_b)
    assert roi_b["gross_saved_chars"] == 100
    assert roi_b["refetch_chars"] == 400
    assert roi_b["net_saved_chars"] == -300
    assert roi_b["refetch_ratio"] == 4.0
    assert roi_b["status"] == "negative"


def test_get_latest_test_status_all_states(isolated_hub: Path, tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    # Empty -> UNKNOWN
    assert get_latest_test_status(proj_a)["status"] == "UNKNOWN"

    # Another project's PASS must not bleed into proj_a
    log_telemetry(
        tool="hub_exec",
        raw_chars=100,
        returned_chars=50,
        project_root=proj_b,
        commit="deadbeef",
        exit_code=0,
        cmd="pytest -q",
    )
    assert get_latest_test_status(proj_a)["status"] == "UNKNOWN"

    # FAIL for proj_a
    log_telemetry(
        tool="hub_exec",
        raw_chars=100,
        returned_chars=50,
        project_root=proj_a,
        commit="aaa1111",
        exit_code=1,
        cmd="pytest tests/",
    )
    st = get_latest_test_status(proj_a, current_head_sha="aaa1111")
    assert st["status"] == "FAIL"
    assert st["exit_code"] == 1

    # Different HEAD -> STALE
    st_stale = get_latest_test_status(proj_a, current_head_sha="bbb2222")
    assert st_stale["status"] == "STALE"

    # Latest PASS for proj_a with matching HEAD (prefix match supported)
    log_telemetry(
        tool="hub_exec",
        raw_chars=100,
        returned_chars=50,
        project_root=proj_a,
        commit="bbb2222deadbeef",
        exit_code=0,
        cmd="pytest tests/",
    )
    st_pass = get_latest_test_status(proj_a, current_head_sha="bbb2222")
    assert st_pass["status"] == "PASS"


def test_raw_store_and_hub_raw_query_filtering(isolated_hub: Path) -> None:
    lines = [f"line {i}" for i in range(1, 50)]
    lines[41] = "ERROR: Connection timeout on port 5432"  # 1-based line 42
    lines[44] = "error: Retry limit exceeded [unclosed"
    ref_id = save_raw("\n".join(lines), prefix="test")

    # Case-insensitive regex query
    res = read_raw(ref_id, start_line=1, end_line=10, query=r"error:\s+")
    assert res["found"] is True
    assert res["match_count"] == 2
    assert "matches: 2 | shown: 2" in res["text"]
    assert "L42: ERROR: Connection timeout on port 5432" in res["text"]
    assert "L45: error: Retry limit exceeded [unclosed" in res["text"]

    # Bounded by max_lines
    res_bounded = read_raw(ref_id, start_line=1, end_line=1, query="error:", context_lines=0)
    assert res_bounded["match_count"] == 2
    assert "shown: 1" in res_bounded["text"]
    assert "L42:" in res_bounded["text"]
    assert "L45:" not in res_bounded["text"]

    # Invalid regex falls back to case-insensitive substring match
    res_sub = read_raw(ref_id, query="[UNCLOSED")
    assert res_sub["match_count"] == 1
    assert "L45: error: Retry limit exceeded [unclosed" in res_sub["text"]

    # hub_raw logs is_refetch=True and keeps 5 fixed MCP tools
    out = hub_raw(ref_id=ref_id, query="timeout")
    assert "L42: ERROR: Connection timeout on port 5432" in out

    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert tool_names == {"hub_read", "hub_exec", "hub_search", "hub_project", "hub_raw"}

    log_file = isolated_hub / "logs" / "telemetry.jsonl"
    records = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    raw_records = [r for r in records if r.get("tool") == "hub_raw"]
    assert raw_records and raw_records[-1]["is_refetch"] is True


def test_hub_exec_logs_contextual_fields(isolated_hub: Path, tmp_path: Path) -> None:
    proj = tmp_path / "exec_proj"
    (proj / ".agent-hub").mkdir(parents=True)
    (proj / ".agent-hub" / "manifest.json").write_text("{}", encoding="utf-8")

    hub_exec(command="python -c \"print('ok')\"", cwd=str(proj), bypass_filter=True)

    log_file = isolated_hub / "logs" / "telemetry.jsonl"
    records = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    exec_records = [r for r in records if r.get("tool") == "hub_exec"]
    assert exec_records
    last = exec_records[-1]
    assert last["exit_code"] == 0
    assert "print('ok')" in last["cmd"]
    assert Path(last["project_root"]).resolve() == proj.resolve()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_codex_stop_telemetry_isolation(isolated_hub: Path, tmp_path: Path) -> None:
    stop_script = Path(__file__).resolve().parents[1] / "adapters" / "codex" / "codex-stop.mjs"
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    (proj_a / ".agent-hub").mkdir(parents=True)
    (proj_b / ".agent-hub").mkdir(parents=True)
    (proj_a / ".agent-hub" / "manifest.json").write_text("{}", encoding="utf-8")
    (proj_b / ".agent-hub" / "manifest.json").write_text("{}", encoding="utf-8")

    # Global telemetry has proj_b PASS + unattributed PASS -> must NOT bleed into proj_a
    global_log = isolated_hub / "logs" / "telemetry.jsonl"
    global_log.parent.mkdir(parents=True, exist_ok=True)
    global_log.write_text(
        "\n".join([
            json.dumps({"tool": "hub_exec", "cmd": "pytest", "exit_code": 0, "project_root": str(proj_b)}),
            json.dumps({"tool": "hub_exec", "cmd": "pytest", "exit_code": 0}),
        ])
        + "\n",
        encoding="utf-8",
    )

    env = {"AGENT_HUB_HOME": str(isolated_hub), "PATH": __import__("os").environ.get("PATH", "")}
    subprocess.run(
        ["node", str(stop_script)],
        input=json.dumps({"cwd": str(proj_a)}),
        text=True,
        check=True,
        env=env,
    )
    state_md = (proj_a / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
    assert "Last Test/Exec: UNKNOWN" in state_md

    # Matching project_root in global telemetry IS picked up
    with global_log.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"tool": "hub_exec", "cmd": "pytest", "exit_code": 1, "project_root": str(proj_a)}) + "\n"
        )
    subprocess.run(
        ["node", str(stop_script)],
        input=json.dumps({"cwd": str(proj_a)}),
        text=True,
        check=True,
        env=env,
    )
    state_md = (proj_a / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
    assert "Last Test/Exec: FAIL" in state_md

    # Local .agent-hub/telemetry.jsonl takes precedence
    local_log = proj_a / ".agent-hub" / "telemetry.jsonl"
    local_log.write_text(json.dumps({"tool": "hub_exec", "cmd": "pytest", "exit_code": 0}) + "\n", encoding="utf-8")
    subprocess.run(
        ["node", str(stop_script)],
        input=json.dumps({"cwd": str(proj_a)}),
        text=True,
        check=True,
        env=env,
    )
    state_md = (proj_a / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
    assert "Last Test/Exec: PASS" in state_md
