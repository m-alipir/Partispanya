"""Tests for upstream-inspired optimizations: bounded large-file reads, incremental JSONL cache, and doctor timings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_hub import cache_read, doctor, skill_loader, telemetry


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


def test_bounded_tail_read_constant_memory_on_long_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tracemalloc

    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))

    peaks: dict[tuple[int, str], int] = {}
    for mb in (8, 16):
        size = mb * 1024 * 1024
        long_then_last = tmp_path / f"long_last_{mb}.log"
        long_then_last.write_bytes(b"a" * size + b"\nshort-tail\n")
        single_line = tmp_path / f"single_{mb}.log"
        single_line.write_bytes(b"a" * size + b"\n")

        tracemalloc.start()
        res = cache_read.hub_read_file(long_then_last, start_line=-1, project_root=tmp_path)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peaks[(mb, "long_last")] = peak
        assert res["cache_hit"] is False
        assert f"[TAIL_READ: showing last 1 lines of {size + 12} bytes]" in res["text"]
        assert res["text"].endswith("\nshort-tail")

        tracemalloc.start()
        res_single = cache_read.hub_read_file(single_line, start_line=-1, project_root=tmp_path)
        _, peak_single = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peaks[(mb, "single")] = peak_single
        assert res_single["cache_hit"] is False
        assert f"[TAIL_READ: showing last 1 lines of {size + 1} bytes]" in res_single["text"]
        assert len(res_single["text"].splitlines()[1]) == cache_read._TAIL_MAX_SCAN_BYTES - 1

    assert peaks[(8, "long_last")] < 512 * 1024
    assert peaks[(16, "long_last")] < 512 * 1024
    assert peaks[(16, "long_last")] < peaks[(8, "long_last")] * 2
    assert peaks[(16, "single")] < 10 * 1024 * 1024
    assert peaks[(16, "single")] < peaks[(8, "single")] * 1.5


def test_bounded_tail_read_edge_cases(tmp_path: Path) -> None:
    cases = [
        ("empty.log", b"", 3, ([], 0, False)),
        ("single_nl.log", b"\n", 1, ([""], 1, False)),
        ("two_nl_one.log", b"\n\n", 1, ([""], 2, True)),
        ("two_nl_two.log", b"\n\n", 2, (["", ""], 2, False)),
        ("exact_two.log", b"a\nb\n", 2, (["a", "b"], 4, False)),
        ("blank_mid.log", b"a\n\nb\n", 2, (["", "b"], 5, True)),
        ("no_eol.log", b"a\nb\nc", 1, (["c"], 5, True)),
        ("crlf_one.log", b"a\r\nb\r\n", 1, (["b"], 6, True)),
        ("crlf_exact.log", b"a\r\nb\r\n", 2, (["a", "b"], 6, False)),
        ("leading_blank.log", b"\nlast\n", 1, (["last"], 6, True)),
    ]
    for name, payload, tail_count, expected in cases:
        fp = tmp_path / name
        fp.write_bytes(payload)
        assert cache_read._read_tail_lines_bounded(fp, tail_count) == expected

    # Hitting max_scan_bytes mid-file drops the partial huge line when a full short line follows.
    big_plus_short = tmp_path / "big_plus_short.log"
    big_plus_short.write_bytes(b"z" * (3 * 1024 * 1024) + b"\nkeep-me\n")
    lines, size, truncated = cache_read._read_tail_lines_bounded(
        big_plus_short, 5, max_scan_bytes=512 * 1024
    )
    assert lines == ["keep-me"]
    assert size == 3 * 1024 * 1024 + 9
    assert truncated is True


def test_skill_header_constant_memory_on_long_body_and_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tracemalloc

    monkeypatch.setattr(skill_loader, "DEFAULT_SKILL_ROOTS", ())
    monkeypatch.setattr(skill_loader, "_bundled_skills_root", lambda: None)

    for mb in (4, 8):
        size = mb * 1024 * 1024
        cases = [
            ("fm_long", "---\nname: demo\ndescription: Demo skill\n---\n" + ("a" * size) + "\n", "Demo skill"),
            ("nodesc_long", "---\nname: demo\n---\n" + ("a" * size) + "\n", "a" * skill_loader._HEADER_LINE_MAX_CHARS),
            ("big_desc", "---\nname: demo\ndescription: " + ("d" * size) + "\n---\nbody\n", "d" * (skill_loader._HEADER_LINE_MAX_CHARS - len("description: "))),
            ("nofm_long", ("b" * size) + "\n", "b" * skill_loader._HEADER_LINE_MAX_CHARS),
        ]
        for label, content, expected_desc in cases:
            skill_dir = tmp_path / f"{mb}_{label}" / "demo"
            skill_dir.mkdir(parents=True)
            skill_md = skill_dir / "SKILL.md"
            skill_md.write_text(content, encoding="utf-8")

            tracemalloc.start()
            entries = skill_loader.list_skills_index(extra_dirs=[skill_dir.parent])
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            assert len(entries) == 1
            assert entries[0]["name"] == "demo"
            assert entries[0]["description"] == expected_desc
            assert entries[0]["path"] == str(skill_md.resolve())
            assert peak < 256 * 1024, f"{mb}MiB {label} peak={peak}"

    # Oversized unclosed frontmatter line and leading blank whitespace line edge cases.
    unclosed = tmp_path / "unclosed" / "u"
    unclosed.mkdir(parents=True)
    (unclosed / "SKILL.md").write_text("---\nname: u\n" + ("x" * 20_000) + "\n", encoding="utf-8")
    assert skill_loader._parse_skill_header(unclosed / "SKILL.md") == ("u", "---")

    ws_lead = tmp_path / "ws_lead" / "w"
    ws_lead.mkdir(parents=True)
    (ws_lead / "SKILL.md").write_text((" " * 10_000) + "ignored\n# Real Heading\n", encoding="utf-8")
    assert skill_loader._parse_skill_header(ws_lead / "SKILL.md") == ("w", "Real Heading")
