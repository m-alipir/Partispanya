"""P0.1 regression tests for R01 (content-aware binary detection) and R02 (cache correctness & isolation)."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from agent_hub.cache_read import ReadCache, hub_read_file
from agent_hub.config import BINARY_EXTENSIONS, is_binary_file
from agent_hub.raw_store import read_raw


@pytest.fixture()
def isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hub_home = tmp_path / ".agent-hub-home"
    hub_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    return tmp_path


def test_r01_ts_removed_from_binary_extensions() -> None:
    assert ".ts" not in BINARY_EXTENSIONS


def test_r01_typescript_and_tsx_are_text(isolated_hub: Path) -> None:
    ts_file = isolated_hub / "app.ts"
    tsx_file = isolated_hub / "App.tsx"
    ts_content = "export const greet = (name: string): string => `hi ${name}`;\n"
    tsx_content = "export function App() { return <div>Merhaba</div>; }\n"
    ts_file.write_text(ts_content, encoding="utf-8")
    tsx_file.write_text(tsx_content, encoding="utf-8")

    assert is_binary_file(ts_file) is False
    assert is_binary_file(tsx_file) is False

    res_ts = hub_read_file(ts_file, session_id="s-r01", project_root=isolated_hub)
    res_tsx = hub_read_file(tsx_file, session_id="s-r01", project_root=isolated_hub)
    assert "[BINARY_FILE:" not in res_ts["text"]
    assert "export const greet" in res_ts["text"]
    assert "[BINARY_FILE:" not in res_tsx["text"]
    assert "export function App" in res_tsx["text"]


def test_r01_mpeg_ts_is_binary(isolated_hub: Path) -> None:
    mpeg_ts = isolated_hub / "stream.ts"
    packet = bytes([0x47]) + (b"A" * 187)
    mpeg_ts.write_bytes(packet * 3)  # len = 564 >= 377, sync byte 0x47 at 0, 188, 376

    assert is_binary_file(mpeg_ts) is True
    res = hub_read_file(mpeg_ts, session_id="s-r01", project_root=isolated_hub)
    assert res["text"].startswith("[BINARY_FILE: stream.ts")


def test_r01_nul_and_control_bytes_are_binary(isolated_hub: Path) -> None:
    nul_file = isolated_hub / "blob.txt"
    nul_file.write_bytes(b"hello\x00world")
    assert is_binary_file(nul_file) is True
    res = hub_read_file(nul_file, session_id="s-r01", project_root=isolated_hub)
    assert res["text"].startswith("[BINARY_FILE: blob.txt")

    ctrl_file = isolated_hub / "ctrl.dat.txt"
    ctrl_file.write_bytes((b"\x01\x02\x03\x04" * 20) + b"abcd")
    assert is_binary_file(ctrl_file) is True


def test_r02_truncated_read_does_not_cache_hit(isolated_hub: Path) -> None:
    big_file = isolated_hub / "big.py"
    lines = [f"line_{i} = {i}" for i in range(1, 501)]
    big_file.write_text("\n".join(lines), encoding="utf-8")

    first = hub_read_file(big_file, session_id="s-trunc", project_root=isolated_hub)
    assert first["cache_hit"] is False
    assert first["ref_id"] is not None
    assert "[TRUNCATED:" in first["text"]

    second = hub_read_file(big_file, session_id="s-trunc", project_root=isolated_hub)
    assert second["cache_hit"] is False
    assert "[CACHE_HIT" not in second["text"]
    assert "[TRUNCATED:" in second["text"]


def test_r02_cache_hit_guarantees_valid_raw_ref(isolated_hub: Path) -> None:
    small_file = isolated_hub / "small.py"
    content = "def hello():\n    return 'world'\n"
    small_file.write_text(content, encoding="utf-8")

    first = hub_read_file(small_file, session_id="s-hit", project_root=isolated_hub)
    assert first["cache_hit"] is False

    second = hub_read_file(small_file, session_id="s-hit", project_root=isolated_hub)
    assert second["cache_hit"] is True
    ref_id = second["ref_id"]
    assert ref_id is not None

    m = re.search(r"§ref:([^§]+)§", second["text"])
    assert m is not None
    assert m.group(1) == ref_id

    raw = read_raw(ref_id, start_line=1, end_line=10)
    assert raw["found"] is True
    assert "def hello():" in raw["text"]


def test_r02_cache_hit_recovers_missing_raw_file(isolated_hub: Path) -> None:
    small_file = isolated_hub / "recover.py"
    small_file.write_text("x = 42\n", encoding="utf-8")

    hub_read_file(small_file, session_id="s-rec", project_root=isolated_hub)
    hit1 = hub_read_file(small_file, session_id="s-rec", project_root=isolated_hub)
    assert hit1["cache_hit"] is True

    # Simulate evicted raw_store file.
    raw_dir = isolated_hub / ".agent-hub-home" / "raw"
    for f in raw_dir.glob("*.txt"):
        f.unlink()

    hit2 = hub_read_file(small_file, session_id="s-rec", project_root=isolated_hub)
    assert hit2["cache_hit"] is True
    raw = read_raw(hit2["ref_id"], start_line=1, end_line=5)
    assert raw["found"] is True
    assert "x = 42" in raw["text"]


def test_r02_session_agent_generation_isolation(isolated_hub: Path) -> None:
    target = isolated_hub / "shared.ts"
    target.write_text("export const v = 1;\n", encoding="utf-8")

    # Baseline read for s1 / agentA / gen 0
    r1 = hub_read_file(
        target,
        session_id="s1",
        agent_id="agentA",
        context_generation=0,
        project_root=isolated_hub,
    )
    assert r1["cache_hit"] is False

    # Same composite key -> CACHE_HIT
    r2 = hub_read_file(
        target,
        session_id="s1",
        agent_id="agentA",
        context_generation=0,
        project_root=isolated_hub,
    )
    assert r2["cache_hit"] is True

    # Different session -> miss
    r_diff_session = hub_read_file(
        target,
        session_id="s2",
        agent_id="agentA",
        context_generation=0,
        project_root=isolated_hub,
    )
    assert r_diff_session["cache_hit"] is False

    # Different agent_id -> miss
    r_diff_agent = hub_read_file(
        target,
        session_id="s1",
        agent_id="agentB",
        context_generation=0,
        project_root=isolated_hub,
    )
    assert r_diff_agent["cache_hit"] is False

    # Different context_generation -> miss
    r_diff_gen = hub_read_file(
        target,
        session_id="s1",
        agent_id="agentA",
        context_generation=1,
        project_root=isolated_hub,
    )
    assert r_diff_gen["cache_hit"] is False


def test_r02_legacy_schema_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_cache.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session_meta (
            session_id   TEXT PRIMARY KEY,
            step_counter INTEGER NOT NULL DEFAULT 0,
            updated_at   REAL NOT NULL
        );
        CREATE TABLE read_cache (
            session_id TEXT NOT NULL,
            norm_path  TEXT NOT NULL,
            sha256     TEXT NOT NULL,
            content    TEXT NOT NULL,
            step_num   INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (session_id, norm_path)
        );
        """
    )
    conn.close()

    with ReadCache(db_path=db_path) as cache:
        cache.upsert_entry("s", "p", "abc", "hello", 1, full_seen=0, raw_ref="read_deadbeef")
        entry = cache.get_entry("s", "p")
        assert entry is not None
        assert entry.full_seen == 0
        assert entry.raw_ref == "read_deadbeef"


def test_r01_python_search_includes_ts_skips_mpeg_ts(isolated_hub: Path) -> None:
    from agent_hub.exec_filter import _python_search

    ts_file = isolated_hub / "hello.ts"
    ts_file.write_text("export const needleToken = 42;\n", encoding="utf-8")

    mpeg_ts = isolated_hub / "video.ts"
    payload = bytearray(b"needleToken" + b"\x20" * 400)
    payload[0] = 0x47
    payload[188] = 0x47
    payload[376] = 0x47
    mpeg_ts.write_bytes(bytes(payload))

    matches, count = _python_search("needleToken", target=isolated_hub, base_dir=isolated_hub, max_matches=20)
    assert count >= 1
    assert any("hello.ts" in m for m in matches)
    assert not any("video.ts" in m for m in matches)


def test_r03_nonzero_exit_without_output_is_not_empty(isolated_hub: Path) -> None:
    import sys
    from agent_hub.exec_filter import run_exec
    from agent_hub.server import hub_exec

    cmd = f'"{sys.executable}" -c "import sys; sys.exit(7)"'
    res = run_exec(cmd, cwd=isolated_hub, project_root=isolated_hub)
    assert res["exit_code"] == 7
    assert res["status"] == "failed"
    assert "EXIT_CODE: 7" in res["text"]
    assert "failed" in res["text"]

    mcp_out = hub_exec(cmd, cwd=str(isolated_hub))
    assert "EXIT_CODE: 7" in mcp_out
    assert "failed" in mcp_out


def test_r04_unfiltered_raw_preservation_and_secret_redaction(isolated_hub: Path) -> None:
    import json
    import sys
    from agent_hub.exec_filter import redact_secrets, run_exec
    from agent_hub.raw_store import read_raw

    # Secret redaction direct check
    masked = redact_secrets("Authorization: Bearer secret_token_123 api_key=sk-1234567890abcdef1234")
    assert "secret_token_123" not in masked
    assert "sk-1234567890abcdef1234" not in masked
    assert "[REDACTED]" in masked

    # 80-item JSON output with a secret inside item 79
    script = (
        "import json; "
        "items = [{'id': i, 'msg': 'item-' + str(i)} for i in range(80)]; "
        "items[79]['auth'] = 'Bearer secret_token_123'; "
        "print(json.dumps(items))"
    )
    cmd = f'"{sys.executable}" -c "{script}"'
    res = run_exec(cmd, cwd=isolated_hub, project_root=isolated_hub)
    ref_id = res["ref_id"]
    assert ref_id is not None
    assert f"§ref:{ref_id}§" in res["text"]

    raw_res = read_raw(ref_id)
    raw_text = raw_res["text"] if isinstance(raw_res, dict) else str(raw_res)
    assert "[RAW_NOT_FOUND" not in raw_text
    assert "secret_token_123" not in raw_text
    assert "[REDACTED]" in raw_text
    parsed = json.loads(raw_text)
    assert len(parsed) == 80
    assert parsed[79]["msg"] == "item-79"


def test_r14_exec_timeout_and_kill_switch(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from agent_hub.exec_filter import run_exec

    sleep_cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    res = run_exec(sleep_cmd, cwd=isolated_hub, project_root=isolated_hub, timeout_sec=1)
    assert res["timed_out"] is True
    assert res["status"] == "timeout"
    assert res["exit_code"] == -1
    assert "timeout" in res["text"].lower()

    # Kill-switch bypasses filtering while keeping exit code
    monkeypatch.setenv("PARTISPANYA_DISABLED", "1")
    ok_cmd = f'"{sys.executable}" -c "print(\'raw_ok\')"'
    res2 = run_exec(ok_cmd, cwd=isolated_hub, project_root=isolated_hub)
    assert res2["exit_code"] == 0
    assert res2["status"] == "ok"
    assert "raw_ok" in res2["text"]


def test_hub_project_explicit_project_root_from_other_cwd(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from agent_hub.project_graph import init_project
    from agent_hub.server import hub_project

    proj_dir = isolated_hub / "target_repo"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "main.py").write_text("def anchor():\n    return 1\n", encoding="utf-8")
    init_project(proj_dir)

    graph_dir = proj_dir / "graphify-out"
    graph_dir.mkdir(parents=True, exist_ok=True)
    (graph_dir / "graph.json").write_text(
        json.dumps(
            {
                "directed": False,
                "multigraph": False,
                "graph": {},
                "nodes": [
                    {
                        "id": "node_unique_1",
                        "label": "UniqueTargetSymbol",
                        "source_file": "main.py",
                    }
                ],
                "links": [],
            }
        ),
        encoding="utf-8",
    )

    other_cwd = isolated_hub / "other_cwd"
    other_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(other_cwd)

    default_status = hub_project(action="status")
    assert "Project: other_cwd" in default_status

    status_out = hub_project(action="status", project_root=str(proj_dir))
    assert "Project: target_repo" in status_out
    assert "Graph: 1 nodes, 0 edges" in status_out

    query_out = hub_project(
        action="query",
        query="UniqueTargetSymbol",
        project_root=str(proj_dir),
    )
    assert "UniqueTargetSymbol" in query_out
    assert "main.py" in query_out


