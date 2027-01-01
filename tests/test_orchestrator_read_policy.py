"""Tests for orchestrator-read-policy across Antigravity (token_guard.py) and Codex (guard-rules.mjs)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_GUARD = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"
CODEX_GUARD_RULES = REPO_ROOT / "adapters" / "codex" / "guard-rules.mjs"


def _init_managed_project(tmp_path: Path, *, strict_lock: bool = True) -> Path:
    hub_dir = tmp_path / ".agent-hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 2,
        "tier": "medium",
        "preset": "balanced",
        "role_policies": {
            "orchestrator": {
                "strict_orchestrator_lock": strict_lock,
            }
        },
    }
    (hub_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _run_agy_guard(payload: dict, tmp_home: Path) -> dict:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(tmp_home)
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    proc = subprocess.run(
        [sys.executable, str(AGY_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=True,
    )
    return json.loads(proc.stdout)


def _run_codex_eval(js_expr: str) -> dict:
    guard_url = CODEX_GUARD_RULES.as_uri()
    script = (
        f"import {{ evaluateToolCall, evaluateShellCommand }} from '{guard_url}';\n"
        f"const res = {js_expr};\n"
        "console.log(JSON.stringify(res));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return json.loads(proc.stdout.strip())


@pytest.fixture
def sample_files(tmp_path: Path) -> dict[str, Path]:
    proj = _init_managed_project(tmp_path / "proj", strict_lock=True)
    docs = proj / "docs"
    docs.mkdir()

    # 1. Normal architectural Markdown (~22 KB, > 16 KB read cap but <= 48 KB limit)
    normal_md = docs / "architecture_report.md"
    normal_md.write_text(
        "# Architecture Report\n\n"
        + "\n".join(
            f"## Section {i}\nThis section explains module {i} design decisions, trade-offs, and invariants.\n"
            for i in range(220)
        ),
        encoding="utf-8",
    )

    # 2. Oversized Markdown (> 48 KB)
    huge_md = docs / "huge_spec.md"
    huge_md.write_text(
        "# Huge Spec\n\n" + ("Detailed specification paragraph for testing size cap.\n" * 1200),
        encoding="utf-8",
    )

    # 3. Too many lines Markdown (< 48 KB but > 1000 lines)
    long_lines_md = docs / "many_lines.md"
    long_lines_md.write_text(
        "# Many Lines\n" + ("- bullet item\n" * 1050),
        encoding="utf-8",
    )

    # 4. Log-like disguised .md (small file, timestamp + [INFO]/[ERROR] lines)
    fake_log_md = docs / "notes.md"
    fake_log_md.write_text(
        "# Notes\n"
        + "\n".join(
            f"2027-01-01T12:00:{i:02d}Z [INFO] worker-{i} processed batch ok"
            for i in range(25)
        ),
        encoding="utf-8",
    )

    # 5. JSONL dump disguised as .md
    fake_jsonl_md = docs / "events.md"
    fake_jsonl_md.write_text(
        "\n".join(
            json.dumps({"ts": f"2027-01-01T12:00:{i:02d}Z", "level": "info", "msg": "tick"})
            for i in range(20)
        ),
        encoding="utf-8",
    )

    # 6. Log filename disguised as .md
    named_log_md = docs / "server.log.md"
    named_log_md.write_text("# Small header\nJust a couple lines.\n", encoding="utf-8")

    # 7. Legitimate CHANGELOG.md (must NOT false-positive on dates)
    changelog_md = proj / "CHANGELOG.md"
    changelog_md.write_text(
        "# Changelog\n\n"
        "## [0.4.0] - 2027-01-01\n"
        "- Added orchestrator read policy.\n"
        "- Fixed Windows temp filtering.\n\n"
        "## [0.3.9] - 2026-12-20\n"
        "- Improved drift detection.\n",
        encoding="utf-8",
    )

    # 8. Core STATE.md
    state_md = proj / ".agent-hub" / "STATE.md"
    state_md.write_text("# STATE\n- Active: test\n", encoding="utf-8")

    # 9. Denied formats (.pdf, .txt, .log, .csv)
    pdf_file = docs / "design_deck.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fake pdf bytes")
    txt_file = docs / "raw_notes.txt"
    txt_file.write_text("Plain text report content\n" * 10, encoding="utf-8")
    log_file = docs / "app.log"
    log_file.write_text("2027-01-01T12:00:00Z INFO started\n", encoding="utf-8")
    csv_file = docs / "metrics.csv"
    csv_file.write_text("a,b,c\n1,2,3\n", encoding="utf-8")

    # 10. Small vs Large JSON
    small_json = proj / "package.json"
    small_json.write_text(json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8")
    large_json = docs / "lock_dump.json"
    large_json.write_text(json.dumps({"items": ["x" * 100 for _ in range(300)]}), encoding="utf-8")

    # 11. Images
    png_file = docs / "screen.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    jpg_file = docs / "frame.jpg"
    jpg_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)

    return {
        "proj": proj,
        "home": tmp_path / "hub_home",
        "normal_md": normal_md,
        "huge_md": huge_md,
        "long_lines_md": long_lines_md,
        "fake_log_md": fake_log_md,
        "fake_jsonl_md": fake_jsonl_md,
        "named_log_md": named_log_md,
        "changelog_md": changelog_md,
        "state_md": state_md,
        "pdf": pdf_file,
        "txt": txt_file,
        "log": log_file,
        "csv": csv_file,
        "small_json": small_json,
        "large_json": large_json,
        "png": png_file,
        "jpg": jpg_file,
    }


def test_antigravity_orchestrator_read_policy(sample_files: dict[str, Path]) -> None:
    proj = sample_files["proj"]
    home = sample_files["home"]

    def read_call(path: Path, model: str = "gpt-6.3-astra") -> dict:
        return _run_agy_guard(
            {
                "cwd": str(proj),
                "model": model,
                "toolCall": {"name": "read_file", "args": {"Path": str(path)}},
            },
            home,
        )

    # Allowed for Astra: normal .md (full read, no 120-line overwrite), CHANGELOG, STATE.md, images, small json
    res_normal_md = read_call(sample_files["normal_md"])
    assert res_normal_md["decision"] == "allow"
    assert "overwrite" not in res_normal_md

    assert read_call(sample_files["changelog_md"])["decision"] == "allow"
    assert read_call(sample_files["state_md"])["decision"] == "allow"
    assert read_call(sample_files["png"])["decision"] == "allow"
    assert read_call(sample_files["jpg"])["decision"] == "allow"
    assert read_call(sample_files["small_json"])["decision"] == "allow"

    # Denied for Astra: .pdf, .txt, .log, .csv, large .json, oversized/long/log-like .md
    for key in ("pdf", "txt", "log", "csv", "large_json", "huge_md", "long_lines_md", "fake_log_md", "fake_jsonl_md", "named_log_md"):
        res = read_call(sample_files[key])
        assert res["decision"] == "deny", f"Expected deny for {key}, got {res}"
        assert "orchestrator-read-policy" in res.get("reason", "")

    # Shell bypass attempt (bounded Get-Content on .txt and fake_log_md) must also be denied for Astra
    for key in ("txt", "fake_log_md", "huge_md"):
        res = _run_agy_guard(
            {
                "cwd": str(proj),
                "model": "gpt-6.3-astra",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f'Get-Content "{sample_files[key]}" -TotalCount 20'},
                },
            },
            home,
        )
        assert res["decision"] == "deny", f"Expected shell bypass deny for {key}, got {res}"
        assert "orchestrator-read-policy" in res.get("reason", "")

    # Worker / Luna model must be allowed to read .pdf, .txt, huge_md, fake_log_md
    for key in ("pdf", "txt", "huge_md", "fake_log_md"):
        res = read_call(sample_files[key], model="gpt-6-luna")
        assert res["decision"] == "allow", f"Worker should be allowed for {key}, got {res}"


def test_antigravity_orchestrator_read_policy_respects_unlock(tmp_path: Path) -> None:
    proj = _init_managed_project(tmp_path / "unlocked_proj", strict_lock=False)
    pdf_file = proj / "spec.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")
    res = _run_agy_guard(
        {
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "toolCall": {"name": "read_file", "args": {"Path": str(pdf_file)}},
        },
        tmp_path / "home",
    )
    assert res["decision"] == "allow"


def test_codex_guard_rules_orchestrator_read_policy(sample_files: dict[str, Path]) -> None:
    proj = sample_files["proj"]

    def codex_read(path: Path, model: str = "gpt-6.3-astra", is_subagent: bool = False) -> dict:
        args = json.dumps(
            {
                "toolName": "read_file",
                "targetPath": str(path),
                "cwd": str(proj),
                "model": model,
                "isSubagent": is_subagent,
            }
        )
        return _run_codex_eval(f"evaluateToolCall({args})")

    # Allowed for Astra
    for key in ("normal_md", "changelog_md", "state_md", "png", "jpg", "small_json"):
        res = codex_read(sample_files[key])
        assert res["blocked"] is False, f"Expected Codex allow for {key}, got {res}"

    # Denied for Astra
    for key in ("pdf", "txt", "log", "csv", "large_json", "huge_md", "long_lines_md", "fake_log_md", "fake_jsonl_md", "named_log_md"):
        res = codex_read(sample_files[key])
        assert res["blocked"] is True, f"Expected Codex deny for {key}, got {res}"
        assert res.get("rule") == "orchestrator-read-policy"

    # Shell bypass denied for Astra
    for key in ("txt", "fake_log_md", "huge_md"):
        args = json.dumps(
            {
                "toolName": "shell",
                "command": f'Get-Content "{sample_files[key]}" -TotalCount 20',
                "cwd": str(proj),
                "model": "gpt-6.3-astra",
                "isSubagent": False,
            }
        )
        res = _run_codex_eval(f"evaluateToolCall({args})")
        assert res["blocked"] is True, f"Expected Codex shell deny for {key}, got {res}"
        assert res.get("rule") == "orchestrator-read-policy"

    # Allowed for Luna / subagent
    for key in ("pdf", "txt", "huge_md", "fake_log_md"):
        assert codex_read(sample_files[key], model="gpt-6-luna")["blocked"] is False
        assert codex_read(sample_files[key], model="gpt-6.3-astra", is_subagent=True)["blocked"] is False
