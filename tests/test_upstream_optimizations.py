"""Tests for upstream-inspired optimizations: bounded large-file reads, incremental JSONL cache, and doctor timings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_hub import cache_read, doctor, telemetry


def test_bounded_tail_read_and_crlf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    log_file = tmp_path / "sample.log"
    lines = [f"line-{i:04d} payload" for i in range(1, 301)]
    log_file.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))

    res = cache_read.hub_read_file(log_file, start_line=-5, project_root=tmp_path)
    assert res["cache_hit"] is False
    assert "[TAIL_READ: showing last 5 lines" in res["text"]
    assert "line-0296 payload" in res["text"]
    assert "line-0300 payload" in res["text"]
    assert "line-0295 payload" not in res["text"]


def test_large_file_streamed_read_skips_full_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    # Lower threshold to test streaming path cleanly without writing 100MB to disk.
    monkeypatch.setattr(cache_read, "LARGE_FILE_STREAM_THRESHOLD_BYTES", 4096)

    big_file = tmp_path / "huge.log"
    lines = [f"row-{i:05d} " + ("x" * 60) for i in range(1, 501)]
    big_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert big_file.stat().st_size > 4096

    # First window
    res1 = cache_read.hub_read_file(big_file, project_root=tmp_path)
    assert "[LARGE_FILE_STREAMED:" in res1["text"]
    assert "row-00001 " in res1["text"]
    assert "row-00500 " not in res1["text"]
    assert res1["ref_id"] is None

    # Explicit middle window
    res2 = cache_read.hub_read_file(big_file, start_line=250, end_line=255, project_root=tmp_path)
    assert "row-00250 " in res2["text"]
    assert "row-00255 " in res2["text"]
    assert "row-00249 " not in res2["text"]

    # Tail window
    res3 = cache_read.hub_read_file(big_file, start_line=-3, project_root=tmp_path)
    assert "row-00498 " in res3["text"]
    assert "row-00500 " in res3["text"]
    assert "row-00497 " not in res3["text"]


def test_incremental_jsonl_cache_handles_append_and_rewrite(tmp_path: Path) -> None:
    telemetry.clear_jsonl_cache()
    log_path = tmp_path / "events.jsonl"

    def _write_rows(rows: list[dict[str, object]], mode: str = "w") -> None:
        with log_path.open(mode, encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")

    _write_rows([{"id": 1, "tool": "hub_read"}, {"id": 2, "tool": "hub_exec"}])
    first = telemetry._iter_jsonl(log_path)
    assert [r["id"] for r in first] == [1, 2]

    # Unchanged read hits cache
    second = telemetry._iter_jsonl(log_path)
    assert [r["id"] for r in second] == [1, 2]

    # Append-only delta parse
    _write_rows([{"id": 3, "tool": "hub_search"}], mode="a")
    third = telemetry._iter_jsonl(log_path)
    assert [r["id"] for r in third] == [1, 2, 3]

    # Full rewrite with different content (same or smaller size) invalidates safely
    _write_rows([{"id": 99, "tool": "hub_raw"}], mode="w")
    fourth = telemetry._iter_jsonl(log_path)
    assert [r["id"] for r in fourth] == [99]


def test_reverse_jsonl_latest_test_status_and_outcomes_across_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    telemetry.clear_jsonl_cache()
    log_path = tmp_path / "telemetry.jsonl"

    # Build >150KB JSONL spanning multiple 64KB reverse chunks
    with log_path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"tool": "hub_exec", "cmd": "pytest old", "exit_code": 1, "project_root": str(tmp_path)}) + "\n")
        for i in range(600):
            fh.write(json.dumps({"tool": "hub_read", "raw_chars": 500, "returned_chars": 50, "pad": "a" * 200, "i": i}) + "\n")
        fh.write(json.dumps({"tool": "hub_exec", "cmd": "pytest fresh", "exit_code": 0, "project_root": str(tmp_path)}) + "\n")

    latest = telemetry.get_latest_test_status(tmp_path, log_path=log_path)
    assert latest["status"] == "PASS"
    assert latest["cmd"] == "pytest fresh"
    assert latest["exit_code"] == 0

    for i in range(12):
        telemetry.log_routing_outcome(prompt=f"task {i}", chosen_role="worker", test_status="PASS")
    recent = telemetry.load_routing_outcomes(limit=4)
    assert [r["prompt"] for r in recent] == ["task 8", "task 9", "task 10", "task 11"]


def test_doctor_reports_timings_and_slowest_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    report = doctor.run_doctor(project_root=tmp_path)
    assert "timings_ms" in report
    timings = report["timings_ms"]
    assert isinstance(timings["total"], float)
    assert timings["total"] >= 0.0
    assert isinstance(timings["agents"], float)
    assert isinstance(timings["graphify_health"], float)
    assert set(timings["binaries"].keys()) == set(doctor.DOCTOR_BINARIES)
    slowest = report["slowest_step"]
    assert slowest["name"]
    assert isinstance(slowest["duration_ms"], float)
    assert slowest["duration_ms"] >= 0.0
