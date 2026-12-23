"""Real E2E acceptance tests for Partispanya (agent-hub) — zero mocks, real stdio & subprocesses."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"
ANTIGRAVITY_HOOK = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"


def _extract_text(tool_result: Any) -> str:
    parts: list[str] = []
    for item in getattr(tool_result, "content", []) or []:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(text)
    return "\n".join(parts)


def _mcp_server_params(cwd: Path, hub_home: Path) -> StdioServerParameters:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "agent_hub.server"],
        env=env,
        cwd=str(cwd),
    )


def test_e2e_1_and_2_mcp_stdio_cache_hit_and_unified_diff(tmp_path: Path) -> None:
    """Acceptance Tests 1 & 2:
    1. Read sub\\sample.py then sub/sample.py over real MCP stdio -> 2nd call <120 chars CACHE_HIT.
    2. Edit 1 line and call hub_read again -> returns unified diff instead of full file.
    """
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "proj"
    sub = proj / "sub"
    sub.mkdir(parents=True)
    sample = sub / "sample.py"

    original_lines = [f"def func_{i:02d}(x: int) -> int:\n    return x + {i}\n" for i in range(1, 31)]
    sample.write_text("".join(original_lines), encoding="utf-8")

    async def _run() -> dict[str, Any]:
        params = _mcp_server_params(proj, hub_home)
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                tools_resp = await session.list_tools()
                tool_names = {t.name for t in tools_resp.tools}

                res1 = await session.call_tool(
                    "hub_read",
                    {"path": r"sub\sample.py", "session_id": "e2e-session-1"},
                )
                text1 = _extract_text(res1)

                res2 = await session.call_tool(
                    "hub_read",
                    {"path": "sub/sample.py", "session_id": "e2e-session-1"},
                )
                text2 = _extract_text(res2)

                # Modify exactly 1 line
                modified_lines = list(original_lines)
                modified_lines[14] = "def func_15(x: int) -> int:\n    return x * 999\n"
                sample.write_text("".join(modified_lines), encoding="utf-8")

                res3 = await session.call_tool(
                    "hub_read",
                    {"path": "sub/sample.py", "session_id": "e2e-session-1"},
                )
                text3 = _extract_text(res3)

                return {
                    "tool_names": tool_names,
                    "text1": text1,
                    "text2": text2,
                    "text3": text3,
                }

    out = asyncio.run(_run())

    # Fixed 5-tool MCP contract
    assert out["tool_names"] == {
        "hub_read",
        "hub_exec",
        "hub_search",
        "hub_project",
        "hub_raw",
    }

    # Test 1: first read has full content; second read with alternate slash is <120 char CACHE_HIT
    assert "def func_01" in out["text1"]
    assert "CACHE_HIT" in out["text2"]
    assert len(out["text2"]) < 120, f"Expected <120 chars for CACHE_HIT, got {len(out['text2'])}: {out['text2']!r}"

    # Test 2: after 1-line edit, returns unified diff rather than full file
    assert "@@" in out["text3"]
    assert "-    return x + 15" in out["text3"]
    assert "+    return x * 999" in out["text3"]
    assert "def func_01" not in out["text3"]

    # Telemetry logged
    telemetry_path = hub_home / "logs" / "telemetry.jsonl"
    assert telemetry_path.is_file()
    entries = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) >= 3
    assert entries[1]["cache_hit"] is True


def test_e2e_3_mcp_stdio_exec_truncation_and_hub_raw_recovery(tmp_path: Path) -> None:
    """Acceptance Test 3:
    Pass a 1,500-line output through hub_exec over real MCP stdio;
    verify truncation at tier ceiling and exact line recovery via hub_raw(ref_id=...).
    """
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)

    # Generate 1,500 distinct lines (unique tokens so log dedup won't collapse them)
    gen_script = proj / "emit_1500.py"
    gen_script.write_text(
        "for i in range(1, 1501):\n"
        "    print(f'ITEM_{i:04d} alpha={i*3} beta=tok_{i:04x} payload=partispanya_row_{i:04d}')\n",
        encoding="utf-8",
    )

    cmd = f'"{sys.executable}" "{gen_script}"'

    async def _run() -> dict[str, Any]:
        params = _mcp_server_params(proj, hub_home)
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                exec_res = await session.call_tool("hub_exec", {"command": cmd, "cwd": str(proj)})
                exec_text = _extract_text(exec_res)

                match = re.search(r'hub_raw\(ref_id="([^"]+)"', exec_text)
                assert match, f"Expected truncation notice with ref_id, got:\n{exec_text[-400:]}"
                ref_id = match.group(1)

                raw_res = await session.call_tool(
                    "hub_raw",
                    {"ref_id": ref_id, "start_line": 1490, "end_line": 1500},
                )
                raw_text = _extract_text(raw_res)

                return {"exec_text": exec_text, "ref_id": ref_id, "raw_text": raw_text}

    out = asyncio.run(_run())

    # Small tier ceiling is 4,000 chars (+ truncation footer)
    assert "[TRUNCATED:" in out["exec_text"]
    assert len(out["exec_text"]) <= 4_300
    assert "ITEM_1500" not in out["exec_text"]

    # Raw recovery returns exact target lines 1490..1500
    assert "ITEM_1490" in out["raw_text"]
    assert "ITEM_1500" in out["raw_text"]
    assert "ITEM_1489" not in out["raw_text"]


def test_e2e_4_real_hook_subprocesses_codex_and_antigravity(tmp_path: Path) -> None:
    """Acceptance Test 4:
    Send real stdin JSON to adapters/codex/codex-pre-cmd.mjs and adapters/antigravity/token_guard.py;
    verify hooks.jsonl logging, Codex deny on unbounded >16KB read, and Antigravity protojson overwrite.
    """
    hub_home = tmp_path / "hub_home"
    large_file = tmp_path / "large_data.py"
    large_file.write_text(
        "".join(f"# line {i:04d} " + ("x" * 60) + "\n" for i in range(1, 400)),
        encoding="utf-8",
    )
    assert large_file.stat().st_size > 16 * 1024

    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)

    # 1) Codex hook: unbounded Get-Content on >16KB file -> deny
    codex_payload = json.dumps(
        {
            "tool_name": "exec_command",
            "tool_input": {"command": f'Get-Content "{large_file}"'},
        }
    )
    codex_proc = subprocess.run(
        ["node", str(CODEX_HOOK)],
        input=codex_payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert codex_proc.returncode == 0, f"Codex hook failed: {codex_proc.stderr}"
    codex_out = json.loads(codex_proc.stdout.strip())
    assert codex_out.get("decision") == "deny" or codex_out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", (
        f"Expected Codex deny decision, got: {codex_out}"
    )

    # 2) Antigravity hook: unbounded read_file on >16KB file -> valid protojson overwrite
    ag_payload = json.dumps(
        {
            "toolCall": {
                "name": "read_file",
                "args": {
                    "Path": str(large_file),
                },
            }
        }
    )
    ag_proc = subprocess.run(
        [sys.executable, str(ANTIGRAVITY_HOOK)],
        input=ag_payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert ag_proc.returncode == 0, f"Antigravity hook failed: {ag_proc.stderr}"
    ag_out = json.loads(ag_proc.stdout.strip())
    # Strict protojson: no foreign keys
    assert set(ag_out.keys()).issubset({"decision", "reason", "overwrite"}), f"Foreign keys in protojson: {ag_out}"
    assert ag_out.get("decision") == "allow"
    assert isinstance(ag_out.get("overwrite"), dict)
    assert ag_out["overwrite"].get("StartLine") == 1
    assert int(ag_out["overwrite"].get("EndLine", 0)) == 120

    # 3) Verify hooks.jsonl received entries from both adapters
    hooks_log = hub_home / "logs" / "hooks.jsonl"
    assert hooks_log.is_file(), f"Expected hooks.jsonl at {hooks_log}"
    hook_records = [json.loads(line) for line in hooks_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(hook_records) >= 2
    assert any(r.get("decision") == "deny" for r in hook_records)
    assert any(r.get("decision") == "overwrite" for r in hook_records)


def test_e2e_cli_init_stats_doctor(tmp_path: Path) -> None:
    """Verify `hub init`, `hub stats`, and `hub doctor` work cleanly as real CLI subprocesses."""
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")

    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")

    for cli_args in [
        ["init", "--root", str(proj), "--json"],
        ["stats", "--json"],
        ["doctor", "--root", str(proj), "--json"],
    ]:
        proc = subprocess.run(
            [sys.executable, "-m", "agent_hub.cli", *cli_args],
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"CLI {cli_args} failed: {proc.stderr}"
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, dict)

    assert (proj / ".agent-hub" / "manifest.json").is_file()
    assert (proj / ".agent-hub" / "arch.md").is_file()
    assert (proj / ".agent-hub" / "tasks.md").is_file()
