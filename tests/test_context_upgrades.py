"""Tests for P0/P1 context upgrades: chunking, dual FTS5+RRF, throttling/batch, JSON summary, and PostToolUse spill."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_hub import cache_read, cli, config, exec_filter, handoff, raw_store, server, sync_manager, telemetry


@pytest.fixture()
def isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(raw_store, "get_raw_dir", lambda: raw_dir)
    monkeypatch.setattr(config, "get_raw_dir", lambda: raw_dir)
    monkeypatch.setattr(server, "_safe_touch_activity", lambda *_, **__: None)
    monkeypatch.setattr(server, "log_telemetry", lambda **_: None)
    raw_store._INITIALIZED_INDEX_DBS.clear()
    raw_store._INDEX_DB_CAPS.clear()
    raw_store._LAST_PRUNE_AT.clear()
    raw_store.reset_raw_throttle()
    return tmp_path


def test_chunking_line_aware_and_fence_safe(isolated_hub: Path) -> None:
    # Build ~3.5 KB prose, then a ~2 KB fenced code block, then ~4.5 KB trailing prose.
    prose_before = [f"prose before line {i:03d} " + ("x" * 60) for i in range(1, 45)]
    fence_open_line = len(prose_before) + 1
    fence_block = [
        "```python",
        *[f"def fn_{i}(): return {i}  # " + ("y" * 50) for i in range(1, 28)],
        "```",
    ]
    fence_close_line = fence_open_line + len(fence_block) - 1
    prose_after = [f"prose after line {i:03d} " + ("z" * 60) for i in range(1, 60)]

    all_lines = prose_before + fence_block + prose_after
    ref_id = raw_store.save_raw("\n".join(all_lines), prefix="chunk")

    conn, _ = raw_store._open_index_db()
    try:
        rows = conn.execute(
            """
            SELECT chunk_idx, start_line, end_line, content
            FROM raw_chunks
            WHERE ref_id = ?
            ORDER BY chunk_idx ASC
            """,
            (ref_id,),
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) >= 3
    # Contiguous 1-indexed coverage without gaps or overlaps.
    expected_start = 1
    fence_chunks: list[tuple[int, int, str]] = []
    for _idx, s_line, e_line, text in rows:
        assert s_line == expected_start
        assert e_line >= s_line
        assert text == "\n".join(all_lines[s_line - 1 : e_line])
        expected_start = e_line + 1
        if s_line <= fence_open_line <= e_line or s_line <= fence_close_line <= e_line:
            fence_chunks.append((s_line, e_line, text))
    assert expected_start == len(all_lines) + 1

    # Opening and closing fence must stay together in the exact same chunk.
    assert len(fence_chunks) == 1
    s_f, e_f, _ = fence_chunks[0]
    assert s_f <= fence_open_line and fence_close_line <= e_f


def test_dual_fts5_porter_trigram_rrf_and_start_end_lines(isolated_hub: Path) -> None:
    # Chunk 1 (~4KB) has camelCase identifier + stemmed word; Chunk 2 has only stemmed word.
    chunk1_lines = [f"filler alpha {i:03d} " + ("a" * 60) for i in range(1, 55)]
    chunk1_lines[10] = "def handleAuthError(): connecting to auth_service failed"
    chunk2_lines = [f"filler beta {i:03d} " + ("b" * 60) for i in range(1, 55)]
    chunk2_lines[10] = "connecting to cache_service timed out"

    ref_both = raw_store.save_raw("\n".join(chunk1_lines + chunk2_lines), prefix="dual")

    # Trigram finds camelCase substring "AuthErr" that Porter unicode61 cannot tokenize.
    tri_res = raw_store.search_raw_bm25("AuthErr", limit=5)
    assert tri_res["found"] is True
    assert tri_res["engine"] == "fts5"
    first = tri_res["results"][0]
    assert first["ref_id"] == ref_both
    assert first["start_line"] == 1
    assert first["end_line"] >= 11

    # Porter finds stemmed "connection" against "connecting"; RRF ranks chunk1 (also matches if query includes AuthErr)
    porter_res = raw_store.search_raw_bm25("connection", limit=5)
    assert porter_res["found"] is True
    assert porter_res["match_count"] >= 2
    for item in porter_res["results"]:
        assert {"ref_id", "score", "snippet", "session_id", "start_line", "end_line"} <= set(item)
        assert item["start_line"] >= 1
        assert item["end_line"] >= item["start_line"]

    # RRF check: chunk matching BOTH Porter ("connection") and Trigram ("AuthErr") outranks single-list match.
    ref_single = raw_store.save_raw("AuthErr only in isolated trace", prefix="single")
    ref_dual = raw_store.save_raw("connection failed inside handleAuthError handler", prefix="rrf")
    rrf_res = raw_store.search_raw_bm25("connection AuthErr", limit=5)
    assert rrf_res["found"] is True
    assert rrf_res["results"][0]["ref_id"] == ref_dual
    assert any(r["ref_id"] == ref_single for r in rrf_res["results"])


def test_linear_fallback_preserves_line_ranges_and_scoping(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_a = isolated_hub / "proj_a"
    proj_b = isolated_hub / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    ref_a = raw_store.save_raw(
        "line 1\nfatal_panic in subsystem A",
        prefix="lin",
        session_id="s1",
        project_root=proj_a,
    )
    raw_store.save_raw(
        "line 1\nfatal_panic in subsystem B",
        prefix="lin",
        session_id="s2",
        project_root=proj_b,
    )

    orig_open = raw_store._open_index_db
    monkeypatch.setattr(raw_store, "_open_index_db", lambda: (orig_open()[0], False))

    res = raw_store.search_raw_bm25("fatal_panic", session_id="s1", project_root=proj_a)
    assert res["engine"] == "linear"
    assert res["match_count"] == 1
    hit = res["results"][0]
    assert hit["ref_id"] == ref_a
    assert hit["start_line"] == 1
    assert hit["end_line"] == 2
    assert hit["session_id"] == "s1"


def test_server_exec_search_raw_scoping(isolated_hub: Path) -> None:
    proj_a = isolated_hub / "proj_a"
    proj_b = isolated_hub / "proj_b"
    (proj_a / ".agent-hub").mkdir(parents=True)
    (proj_b / ".agent-hub").mkdir(parents=True)
    # Moderate exec_max_chars / search_max_chars to force raw_store spill with full notice.
    (proj_a / ".agent-hub" / "manifest.json").write_text(
        '{"tier": "small", "limits": {"exec_max_chars": 350, "search_max_chars": 350}}',
        encoding="utf-8",
    )
    (proj_b / ".agent-hub" / "manifest.json").write_text(
        '{"tier": "small", "limits": {"exec_max_chars": 350, "search_max_chars": 350}}',
        encoding="utf-8",
    )

    # Create searchable source files in both projects.
    (proj_a / "mod_a.py").write_text(
        "\n".join(f"needle_token_alpha_{i} = {i}" for i in range(40)),
        encoding="utf-8",
    )
    (proj_b / "mod_b.py").write_text(
        "\n".join(f"needle_token_alpha_{i} = {i}" for i in range(40)),
        encoding="utf-8",
    )

    # 1. hub_exec spills with session_id + project_root.
    exec_out_a = server.hub_exec(
        command='python -c "print(\'exec_marker_one_payload_line\\n\' * 30)"',
        cwd=str(proj_a),
        bypass_filter=False,
        session_id="sess-A",
        project_root=str(proj_a),
    )
    exec_out_b = server.hub_exec(
        command='python -c "print(\'exec_marker_one_payload_line\\n\' * 30)"',
        cwd=str(proj_b),
        bypass_filter=False,
        session_id="sess-B",
        project_root=str(proj_b),
    )
    assert "§ref:" in exec_out_a and "§ref:" in exec_out_b

    # 2. hub_search spills with session_id + project_root.
    search_out_a = server.hub_search(
        pattern="needle_token_alpha",
        path=".",
        session_id="sess-A",
        project_root=str(proj_a),
    )
    assert "[TRUNCATED:" in search_out_a and 'ref_id="search_' in search_out_a

    # 3. Scoped hub_raw(ref_id='*', ...) isolates sess-A / proj_a from sess-B / proj_b.
    raw_a = server.hub_raw(
        ref_id="*",
        query="exec_marker_one_payload_line",
        session_id="sess-A",
        project_root=str(proj_a),
    )
    assert "results: 1]" in raw_a

    raw_cross = server.hub_raw(
        ref_id="*",
        query="exec_marker_one_payload_line",
        session_id="sess-A",
        project_root=str(proj_b),
    )
    assert "results: 0]" in raw_cross

    raw_search_a = server.hub_raw(
        ref_id="*",
        query="needle_token_alpha",
        session_id="sess-A",
        project_root=str(proj_a),
    )
    assert "results: 1]" in raw_search_a

    # Fixed 5-tool MCP surface intact.
    tool_names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert tool_names == {"hub_read", "hub_exec", "hub_search", "hub_project", "hub_raw"}


def test_prune_raw_store_and_lazy_throttled_gc(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_dir = isolated_hub / "raw"

    ref_old = raw_store.save_raw("expired old log payload\nunique_old_marker", prefix="old")
    # Force throttle reset and age old entry by 8 days.
    raw_store._LAST_PRUNE_AT.clear()
    old_ts = time.time() - (8 * 86400)
    old_txt = raw_dir / f"{ref_old}.txt"
    os.utime(old_txt, (old_ts, old_ts))
    conn = sqlite3.connect(str(raw_dir / "raw_index.db"))
    with conn:
        conn.execute("UPDATE raw_docs SET created_at = ? WHERE ref_id = ?", (old_ts, ref_old))
        conn.execute("UPDATE raw_chunks SET created_at = ? WHERE ref_id = ?", (old_ts, ref_old))
    conn.close()

    # Track calls to prune_raw_store triggered lazily on save_raw.
    prune_calls = 0
    orig_prune = raw_store.prune_raw_store

    def _counting_prune(max_age_days: float = 7) -> dict[str, int]:
        nonlocal prune_calls
        prune_calls += 1
        return orig_prune(max_age_days=max_age_days)

    monkeypatch.setattr(raw_store, "prune_raw_store", _counting_prune)

    # First save_raw triggers lazy GC and removes expired .txt + SQLite rows.
    ref_fresh1 = raw_store.save_raw("fresh payload one\nunique_fresh_marker", prefix="new1")
    assert prune_calls == 1
    assert not old_txt.exists()
    assert (raw_dir / f"{ref_fresh1}.txt").is_file()

    # Second rapid save_raw is throttled (does NOT re-run prune_raw_store).
    ref_fresh2 = raw_store.save_raw("fresh payload two\nunique_fresh_marker", prefix="new2")
    assert prune_calls == 1
    assert (raw_dir / f"{ref_fresh2}.txt").is_file()

    # Verify old rows were deleted from raw_docs, raw_chunks, and both FTS5 tables, while fresh remain.
    assert raw_store.search_raw_bm25("unique_old_marker")["found"] is False
    fresh_res = raw_store.search_raw_bm25("unique_fresh_marker")
    assert fresh_res["match_count"] == 2


def test_raw_progressive_throttling_bands_and_reset(isolated_hub: Path) -> None:
    for idx in range(5):
        raw_store.save_raw(
            f"doc {idx} shared_throttle_token " + ("x" * 160),
            prefix=f"thr{idx}",
            session_id="sess-thr",
        )
    ref_direct = raw_store.save_raw(
        "line 1 alpha\nline 2 shared_throttle_token\nline 3 omega",
        prefix="direct",
        session_id="sess-thr",
    )

    # Calls 1-3: normal band
    for _ in range(3):
        res = raw_store.search_raw_bm25("shared_throttle_token", limit=8, session_id="sess-thr")
        assert res["throttle_band"] == "normal"
        assert res["throttled"] is False
        assert res["match_count"] == 6
        assert "RAW_THROTTLE" not in res["text"]

    # Calls 4-6: reduced limit (<= 3) + batch warning
    for _ in range(3):
        res = raw_store.search_raw_bm25("shared_throttle_token", limit=8, session_id="sess-thr")
        assert res["throttle_band"] == "reduced"
        assert res["throttled"] is False
        assert res["match_count"] <= 3
        assert "RAW_THROTTLE" in res["text"]
        assert "queries=[...]" in res["text"]

    # Call 7+: throttled nudge
    res7 = raw_store.search_raw_bm25("shared_throttle_token", limit=8, session_id="sess-thr")
    assert res7["throttle_band"] == "throttled"
    assert res7["throttled"] is True
    assert res7["engine"] == "throttled"
    assert res7["match_count"] == 0
    assert "queries=[...]" in res7["text"]
    assert "start_line/end_line" in res7["text"]

    # Explicit line slice still works even when single-query is throttled
    slice_res = raw_store.read_raw(ref_direct, start_line=1, end_line=2)
    assert slice_res["found"] is True
    assert "line 1 alpha" in slice_res["text"]

    # Resetting throttle restores normal behavior
    raw_store.reset_raw_throttle("sess-thr")
    res_after_reset = raw_store.search_raw_bm25("shared_throttle_token", limit=8, session_id="sess-thr")
    assert res_after_reset["throttle_band"] == "normal"
    assert res_after_reset["match_count"] == 6


def test_hub_raw_batch_queries_and_spam_bypass(isolated_hub: Path) -> None:
    ref_a = raw_store.save_raw(
        "alpha_err_one at step 1\nmiddle line\nbeta_warn_two at step 3",
        prefix="batch",
        session_id="sess-b",
    )
    raw_store.save_raw("gamma_ok_three clean run", prefix="batch2", session_id="sess-b")

    # Exhaust 7 calls so single-query spam lock is active
    for _ in range(7):
        raw_store.search_raw_bm25("alpha_err_one", session_id="sess-b")
    throttled_out = server.hub_raw(ref_id="*", query="alpha_err_one", session_id="sess-b")
    assert "single-query search throttled" in throttled_out

    # Batch queries on ref_id="*" counts as 1 call (call #9) and bypasses single-query spam lock
    batch_star = server.hub_raw(
        ref_id="*",
        queries=["alpha_err_one", "gamma_ok_three"],
        session_id="sess-b",
    )
    assert "[RAW_BATCH:" in batch_star
    assert "throttle_call=9" in batch_star
    assert ref_a in batch_star
    assert "gamma_ok_three" in batch_star

    # Batch queries on specific ref_id also works in a single round-trip while throttled (call #10)
    batch_ref = server.hub_raw(
        ref_id=ref_a,
        queries=["alpha_err_one", "beta_warn_two"],
        session_id="sess-b",
    )
    assert "[RAW_BATCH:" in batch_ref
    assert "throttle_call=10" in batch_ref
    assert "L1: alpha_err_one" in batch_ref
    assert "L3: beta_warn_two" in batch_ref


def test_exec_filter_structural_json_summary() -> None:
    # 1. Single-line minified JSON > 2500 chars triggers structural summary
    minified = json.dumps(
        {"records": [{"id": i, "label": f"rec-{i}", "ok": True} for i in range(90)]},
        separators=(",", ":"),
    )
    assert len(minified) > 2500 and len(minified.splitlines()) == 1
    out_obj = exec_filter.compress_output("cat data.json", minified)
    assert "[JSON_SUMMARY: root=object | keys=1 | total_items=90]" in out_obj
    assert "schema:" in out_obj
    assert '"id"' in out_obj and '"int"' in out_obj or "int" in out_obj
    assert "samples (records, first 3):" in out_obj
    assert "+87 more items; use hub_raw" in out_obj
    assert len(out_obj) < len(minified)

    # 2. Root array > 40 lines triggers array summary with 3 samples
    arr_pretty = json.dumps([{"idx": i, "name": f"n-{i}"} for i in range(30)], indent=2)
    out_arr = exec_filter.compress_output("curl https://api.local/items", arr_pretty)
    assert "[JSON_SUMMARY: root=array | items=30]" in out_arr
    assert "samples (first 3):" in out_arr
    assert "+27 more items; use hub_raw" in out_arr
    assert len(out_arr) < len(arr_pretty)


def test_post_tool_spill_cli_and_claude_sync(
    isolated_hub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_dir = isolated_hub / "raw"

    # 1. Fail-open on invalid JSON / empty stdin
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not-json"))
    assert cli.main(["post-tool-spill"]) == 0
    assert json.loads(capsys.readouterr().out) == {}

    # 2. Small payload <= 4096 bytes -> no spill ({})
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"tool_name": "Bash", "tool_response": "ok\n" * 10})),
    )
    assert cli.main(["post-tool-spill"]) == 0
    assert json.loads(capsys.readouterr().out) == {}

    # 3. Payload already containing §ref: -> no spill ({})
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({"tool_name": "Bash", "tool_response": ("x" * 4500) + "\n§ref:exec_1234§"})
        ),
    )
    assert cli.main(["post-tool-spill"]) == 0
    assert json.loads(capsys.readouterr().out) == {}

    # 4. >4KB payload -> redacts secrets, saves to raw_store, emits head/tail + hub_raw pointer
    proj = isolated_hub / "claude_proj"
    (proj / ".agent-hub").mkdir(parents=True)
    big_lines = [f"line {i:03d}: normal tool output " + ("a" * 80) for i in range(1, 61)]
    big_lines[5] = "Authorization: Bearer super_secret_token_value_123456"
    payload = {
        "tool_name": "Bash",
        "tool_response": "\n".join(big_lines),
        "session_id": "claude-s1",
        "cwd": str(proj),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert cli.main(["post-tool-spill"]) == 0
    parsed_out = json.loads(capsys.readouterr().out)
    ctx = parsed_out["hookSpecificOutput"]["additionalContext"]
    assert parsed_out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "§ref:post_bash_" in ctx
    assert "hub_raw(" in ctx
    assert "super_secret_token_value_123456" not in ctx

    saved_files = list(raw_dir.glob("post_bash_*.txt"))
    assert len(saved_files) == 1
    saved_text = saved_files[0].read_text(encoding="utf-8")
    assert "[REDACTED]" in saved_text
    assert "super_secret_token_value_123456" not in saved_text

    # 5. Claude sync registers PostToolUse (Bash|WebFetch) and leaves Antigravity hooks untouched
    claude_dir = isolated_hub / "claude_cfg"
    ag_dir = isolated_hub / "ag_cfg"
    claude_dir.mkdir()
    ag_dir.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(isolated_hub / "hub_home"))
    targets = sync_manager.SyncTargets(
        codex_dir=isolated_hub / "codex_cfg",
        antigravity_dir=ag_dir,
        opencode_dir=isolated_hub / "oc_cfg",
        claude_dir=claude_dir,
    )
    sync_manager.apply_sync(targets=targets, include_agents=["claude"])
    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    post_hooks = settings["hooks"]["PostToolUse"]
    assert len(post_hooks) == 1
    assert post_hooks[0]["matcher"] == "Bash|WebFetch"
    assert "post-tool-spill" in post_hooks[0]["hooks"][0]["command"]
    assert not (ag_dir / "hooks.json").exists()


def test_build_compaction_recall_and_handoff_packet(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = isolated_hub / "hub_home_recall"
    hub_home.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    proj = isolated_hub / "recall_proj"
    proj.mkdir()
    subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
    (proj / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.py"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj, check=True, capture_output=True)

    # Dirty + untracked files
    (proj / "tracked.py").write_text("x = 2\n", encoding="utf-8")
    (proj / "untracked_new.py").write_text("y = 3\n", encoding="utf-8")

    # Existing hooks.jsonl + telemetry.jsonl
    telemetry.log_hook_event(
        adapter="codex",
        tool="edit_file",
        decision="allow",
        raw_command="src/mod_hook.py",
    )
    telemetry.log_telemetry(
        tool="hub_exec",
        raw_chars=500,
        returned_chars=100,
        project_root=proj,
        session_id="s-rec",
        exit_code=1,
        cmd="pytest tests/test_broken.py -q",
    )

    # 7 raw docs -> capped at 5 recent §ref:...§ handles
    for i in range(7):
        raw_store.save_raw(
            f"raw log entry {i}",
            prefix=f"r{i}",
            session_id="s-rec",
            project_root=proj,
        )

    recall = handoff.build_compaction_recall(proj, session_id="s-rec", max_chars=1200)
    assert len(recall["text"]) <= 1200
    assert "[COMPACTION_RECALL]" in recall["text"]
    assert "tracked.py" in recall["touched_files"]
    assert "untracked_new.py" in recall["touched_files"]
    assert recall["last_failure"] is not None
    assert recall["last_failure"]["exit_code"] == 1
    assert "pytest tests/test_broken.py -q" in recall["last_failure"]["cmd"]
    assert len(recall["recent_refs"]) == 5
    assert all(r.startswith("§ref:") and r.endswith("§") for r in recall["recent_refs"])

    # Tight budget bound strictly respected
    tight = handoff.build_compaction_recall(proj, session_id="s-rec", max_chars=180)
    assert len(tight["text"]) <= 180

    # Included in build_handoff_packet
    packet = handoff.build_handoff_packet(proj)
    assert "compaction_recall" in packet
    assert "[COMPACTION_RECALL]" in packet["compaction_recall"]["text"]


def test_pre_compact_and_handoff_invalidate_cache_and_sync_command(
    isolated_hub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub_home = isolated_hub / "hub_home_pc"
    hub_home.mkdir()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    cache_db = isolated_hub / "cache_pc.db"
    monkeypatch.setattr(cache_read, "get_cache_db_path", lambda: cache_db)

    proj = isolated_hub / "pc_proj"
    (proj / ".agent-hub").mkdir(parents=True)
    (proj / ".agent-hub" / "manifest.json").write_text('{"tier": "small"}', encoding="utf-8")
    (proj / ".agent-hub" / "STATE.md").write_text("# STATE\n- Branch: main\n", encoding="utf-8")
    sample = proj / "app.py"
    sample.write_text("def run():\n    return 42\n", encoding="utf-8")

    # Populate read cache for s-pc and s-other
    cache_read.hub_read_file(sample, session_id="s-pc", project_root=proj, agent_id="a1")
    cache_read.hub_read_file(sample, session_id="s-other", project_root=proj, agent_id="a1")
    assert cache_read.hub_read_file(sample, session_id="s-pc", project_root=proj, agent_id="a1")["cache_hit"] is True

    # Run `hub pre-compact` with stdin JSON
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"session_id": "s-pc", "cwd": str(proj)})),
    )
    assert cli.main(["pre-compact"]) == 0
    out_text = capsys.readouterr().out
    assert len(out_text.encode("utf-8")) <= 2048
    assert "[COMPACTION_RECALL]" in out_text

    # s-pc cache invalidated; s-other untouched
    assert cache_read.hub_read_file(sample, session_id="s-pc", project_root=proj, agent_id="a1")["cache_hit"] is False
    assert cache_read.hub_read_file(sample, session_id="s-other", project_root=proj, agent_id="a1")["cache_hit"] is True

    # Fail-open even when stdin is malformed and invalidate_on_compact raises
    monkeypatch.setattr(sys, "stdin", io.StringIO("{broken"))
    monkeypatch.setattr(
        cache_read,
        "invalidate_on_compact",
        lambda **_: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert cli.main(["pre-compact", "--root", str(proj)]) == 0
    capsys.readouterr()

    # Restore invalidate_on_compact and verify `hub handoff` also clears read cache
    monkeypatch.undo()
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    monkeypatch.setattr(cache_read, "get_cache_db_path", lambda: cache_db)
    cache_read.hub_read_file(sample, session_id="s-other", project_root=proj, agent_id="a1")
    assert cli.main(["handoff", "--root", str(proj), "--json"]) == 0
    handoff_out = json.loads(capsys.readouterr().out)
    assert handoff_out["cache_invalidated"] >= 1
    assert cache_read.hub_read_file(sample, session_id="s-other", project_root=proj, agent_id="a1")["cache_hit"] is False

    # Claude sync PreCompact hook points to `pre-compact`
    claude_dir = isolated_hub / "claude_pc"
    claude_dir.mkdir()
    targets = sync_manager.SyncTargets(
        codex_dir=isolated_hub / "codex_pc",
        antigravity_dir=isolated_hub / "ag_pc",
        opencode_dir=isolated_hub / "oc_pc",
        claude_dir=claude_dir,
    )
    sync_manager.apply_sync(targets=targets, include_agents=["claude"])
    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    pre_compact_cmd = settings["hooks"]["PreCompact"][0]["hooks"][0]["command"]
    assert "pre-compact" in pre_compact_cmd
    assert "state show" not in pre_compact_cmd
