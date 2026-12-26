"""Tests for C1 (raw_store FTS5 BM25 + context_lines) and C2 (cache_read invalidate_on_compact)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_hub import cache_read, raw_store, server


@pytest.fixture()
def isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    cache_db = tmp_path / "cache.db"
    monkeypatch.setattr(raw_store, "get_raw_dir", lambda: raw_dir)
    monkeypatch.setattr(cache_read, "get_cache_db_path", lambda: cache_db)
    monkeypatch.setattr(server, "_safe_touch_activity", lambda: None)
    monkeypatch.setattr(server, "log_telemetry", lambda **_: None)
    return tmp_path


def test_read_raw_context_lines_merge_and_separator(isolated_hub: Path) -> None:
    lines = [f"line {i}" for i in range(1, 26)]
    lines[4] = "ERROR alpha"    # L5
    lines[7] = "ERROR beta"     # L8 (overlaps L5±3 [2..8] with L8±3 [5..11] -> [2..11])
    lines[20] = "ERROR gamma"   # L21 (L21±3 [18..24], non-adjacent -> separated by --)
    ref_id = raw_store.save_raw("\n".join(lines), prefix="ctx")

    res = raw_store.read_raw(ref_id, query="ERROR", context_lines=3)
    assert res["found"] is True
    assert res["match_count"] == 3
    text = res["text"]

    assert "[QUERY: ERROR | matches: 3 | shown: 3]" in text
    assert "L2: line 2" in text
    assert "L5: ERROR alpha" in text
    assert "L8: ERROR beta" in text
    assert "L11: line 11" in text
    assert "L12:" not in text
    assert "\n--\n" in text
    assert "L18: line 18" in text
    assert "L21: ERROR gamma" in text
    assert "L24: line 24" in text
    assert "L25:" not in text
    # Overlapping matches around L5 and L8 must produce only one separator (between L11 and L18).
    assert text.count("\n--\n") == 1


def test_read_raw_query_context_zero(isolated_hub: Path) -> None:
    lines = ["ok 1", "FAIL first", "ok 2", "ok 3", "ok 4", "FAIL second"]
    ref_id = raw_store.save_raw("\n".join(lines), prefix="ctx0")
    res = raw_store.read_raw(ref_id, query="FAIL", context_lines=0)
    assert "L2: FAIL first" in res["text"]
    assert "L6: FAIL second" in res["text"]
    assert "L1:" not in res["text"]
    assert "L3:" not in res["text"]
    assert "\n--\n" in res["text"]


def test_save_raw_populates_fts5_and_bm25_search(isolated_hub: Path) -> None:
    ref_best = raw_store.save_raw(
        "timeout waiting for database connection\nconnection timeout retry\ntimeout exceeded",
        prefix="db",
        session_id="s1",
    )
    ref_other = raw_store.save_raw(
        "unrelated build log\nminor timeout once\nfinished cleanly",
        prefix="build",
        session_id="s2",
    )
    assert (isolated_hub / "raw" / "raw_index.db").is_file()

    # Direct BM25 search
    res = raw_store.search_raw_bm25("connection timeout", limit=5)
    assert res["found"] is True
    assert res["match_count"] == 2
    assert res["results"][0]["ref_id"] == ref_best
    assert isinstance(res["results"][0]["score"], float)
    assert res["results"][0]["score"] > 0

    # Session filter
    s2_res = raw_store.search_raw_bm25("timeout", limit=5, session_id="s2")
    assert [r["ref_id"] for r in s2_res["results"]] == [ref_other]

    # MCP hub_raw wildcard & empty ref_id dispatch
    out_star = server.hub_raw(ref_id="*", query="connection timeout")
    assert ref_best in out_star
    assert "score=" in out_star

    out_empty = server.hub_raw(ref_id="", query="unrelated build")
    assert ref_other in out_empty


def test_search_raw_linear_fallback_when_fts5_missing(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_a = raw_store.save_raw(
        "fatal segfault in worker thread\nsegfault core dumped",
        prefix="crash",
    )
    raw_store.save_raw("all tests passed happily", prefix="ok")

    orig_open = raw_store._open_index_db

    def _no_fts() -> tuple[sqlite3.Connection, bool]:
        conn, _ = orig_open()
        return conn, False

    monkeypatch.setattr(raw_store, "_open_index_db", _no_fts)
    res = raw_store.search_raw_bm25("segfault", limit=5)
    assert res["engine"] == "linear"
    assert res["found"] is True
    assert res["results"][0]["ref_id"] == ref_a
    assert res["results"][0]["score"] > 0


def test_invalidate_on_compact_resets_full_seen(isolated_hub: Path) -> None:
    proj = isolated_hub / "proj"
    proj.mkdir()
    sample = proj / "alpha.py"
    sample.write_text("x = 1\ny = 2\n", encoding="utf-8")

    # First read populates cache for session s1 and s2.
    r1 = cache_read.hub_read_file(sample, session_id="s1", project_root=proj, agent_id="a1")
    r2 = cache_read.hub_read_file(sample, session_id="s2", project_root=proj, agent_id="a1")
    assert r1["cache_hit"] is False
    assert r2["cache_hit"] is False

    # Before compact: both hit cache.
    hit1 = cache_read.hub_read_file(sample, session_id="s1", project_root=proj, agent_id="a1")
    hit2 = cache_read.hub_read_file(sample, session_id="s2", project_root=proj, agent_id="a1")
    assert hit1["cache_hit"] is True and "CACHE_HIT" in hit1["text"]
    assert hit2["cache_hit"] is True and "CACHE_HIT" in hit2["text"]

    # Invalidate only s1 (with project_root and agent_id).
    changed = cache_read.invalidate_on_compact("s1", project_root=proj, agent_id="a1")
    assert changed == 1

    # Post-compact read for s1 must NOT return blind CACHE_HIT.
    after1 = cache_read.hub_read_file(sample, session_id="s1", project_root=proj, agent_id="a1")
    assert after1["cache_hit"] is False
    assert "x = 1" in after1["text"]

    # Unrelated session s2 still gets CACHE_HIT.
    after2 = cache_read.hub_read_file(sample, session_id="s2", project_root=proj, agent_id="a1")
    assert after2["cache_hit"] is True


def test_server_keeps_fixed_five_tools() -> None:
    tool_mgr = getattr(server.mcp, "_tool_manager", None)
    assert tool_mgr is not None
    names = sorted(tool_mgr._tools.keys())
    assert names == ["hub_exec", "hub_project", "hub_raw", "hub_read", "hub_search"]
