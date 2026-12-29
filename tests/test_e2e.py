"""Real E2E acceptance tests for Partispanya (agent-hub) — zero mocks, real stdio & subprocesses."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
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
    env["AGENT_HUB_DISABLE_ONNX"] = "1"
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
    project_dir = tmp_path / "project"
    (project_dir / ".agent-hub").mkdir(parents=True)
    (project_dir / ".agent-hub" / "manifest.json").write_text("{}\n", encoding="utf-8")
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
            "cwd": str(project_dir),
        }
    )
    codex_proc = subprocess.run(
        ["node", str(CODEX_HOOK)],
        input=codex_payload,
        text=True,
        capture_output=True,
        env=env,
        cwd=project_dir,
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
    env["AGENT_HUB_DISABLE_ONNX"] = "1"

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


def test_e2e_5_route_action_removed_from_hub_project_schema(tmp_path: Path) -> None:
    """Verify 'route' is removed from hub_project's Literal/schema and rejected by MCP."""
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "proj"
    proj.mkdir()

    async def _run_mcp_check() -> tuple[list[str], bool]:
        params = _mcp_server_params(proj, hub_home)
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                hp = next(t for t in tools_resp.tools if t.name == "hub_project")
                schema = getattr(hp, "input_schema", None) or getattr(hp, "inputSchema", {})
                actions = list(schema.get("properties", {}).get("action", {}).get("enum", []))
                res = await session.call_tool("hub_project", {"action": "route", "query": "dosyayı bul"})
                return actions, bool(getattr(res, "is_error", False) or getattr(res, "isError", False))

    actions, is_error = asyncio.run(_run_mcp_check())
    assert "route" not in actions
    assert is_error is True


def test_e2e_6_project_graphify_ttl_and_lazy_skills(tmp_path: Path) -> None:
    """BLUEPRINT Section 4 Scenario 3:
    Real `hub init` + `refresh_graphify` + >45min TTL expiry detection + lazy skills index.
    """
    from agent_hub.project_graph import init_project, list_registered_projects, refresh_graphify

    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "demo_proj"
    proj.mkdir()
    (proj / "core.py").write_text("def compute(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    (proj / "api.py").write_text("from core import compute\n\ndef handle(v: int) -> int:\n    return compute(v) + 1\n", encoding="utf-8")

    # Custom skill root for deterministic lazy skill test
    skills_dir = tmp_path / "skills"
    (skills_dir / "deploy-helper").mkdir(parents=True)
    (skills_dir / "deploy-helper" / "SKILL.md").write_text(
        "---\nname: deploy-helper\ndescription: Deploy services safely to staging and production\n---\n# Deploy Steps\n1. Check health\n",
        encoding="utf-8",
    )

    old_home = os.environ.get("AGENT_HUB_HOME")
    old_skills = os.environ.get("AGENT_HUB_SKILLS_DIRS")
    os.environ["AGENT_HUB_HOME"] = str(hub_home)
    os.environ["AGENT_HUB_SKILLS_DIRS"] = str(skills_dir)
    try:
        init_res = init_project(root=proj)
        assert init_res["tier"] == "small"
        assert (proj / ".agent-hub" / "manifest.json").is_file()
        assert len(list_registered_projects()) >= 1

        graph_res = refresh_graphify(root=proj)
        assert (proj / ".agent-hub" / "arch.md").is_file()
        arch_content = (proj / ".agent-hub" / "arch.md").read_text(encoding="utf-8")
        assert "graphify-summary:start" in arch_content or graph_res.get("synced") is True

        # Backdate last_activity_ts by 60 minutes (>45 min TTL)
        manifest_path = proj / ".agent-hub" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["last_activity_ts"] = time.time() - 3600
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        async def _run() -> tuple[str, str]:
            params = _mcp_server_params(proj, hub_home)
            params.env["AGENT_HUB_SKILLS_DIRS"] = str(skills_dir)
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    status_res = await session.call_tool("hub_project", {"action": "status"})
                    skills_res = await session.call_tool("hub_project", {"action": "skills", "query": "deploy"})
                    return _extract_text(status_res), _extract_text(skills_res)

        status_text, skills_text = asyncio.run(_run())
        assert "CACHE_TTL_EXPIRED: Resume yerine .agent-hub/tasks.md üzerinden temiz oturum öner" in status_text
        assert "deploy-helper" in skills_text
    finally:
        if old_home is None:
            os.environ.pop("AGENT_HUB_HOME", None)
        else:
            os.environ["AGENT_HUB_HOME"] = old_home
        if old_skills is None:
            os.environ.pop("AGENT_HUB_SKILLS_DIRS", None)
        else:
            os.environ["AGENT_HUB_SKILLS_DIRS"] = old_skills


def test_e2e_7_isolated_sync_backup_rollback_and_applied_hook(tmp_path: Path) -> None:
    """BLUEPRINT Section 4 Scenario 4:
    Isolated temp config dirs -> preview -> apply (with .bak snapshot & optimized Codex profile)
    -> run installed hook subprocess -> verify hooks.jsonl -> rollback -> verify byte-for-byte restore.
    """
    from agent_hub.sync_manager import (
        SyncTargets,
        apply_sync,
        get_sync_status,
        preview_agents_md_diff,
        preview_sync,
        rollback_sync,
    )

    hub_home = tmp_path / "hub_home"
    project_dir = tmp_path / "project"
    (project_dir / ".agent-hub").mkdir(parents=True)
    (project_dir / ".agent-hub" / "manifest.json").write_text("{}\n", encoding="utf-8")
    codex_dir = tmp_path / "fake_codex"
    gemini_dir = tmp_path / "fake_gemini"
    opencode_dir = tmp_path / "fake_opencode"
    codex_dir.mkdir()
    gemini_dir.mkdir()
    opencode_dir.mkdir()

    orig_toml = 'model = "gpt-5.4"\n[features]\nfoo = true\n'
    orig_mcp = json.dumps({"mcpServers": {"existing": {"command": "echo"}}}, indent=2) + "\n"
    (codex_dir / "config.toml").write_text(orig_toml, encoding="utf-8")
    (gemini_dir / "mcp_config.json").write_text(orig_mcp, encoding="utf-8")

    agents_md = tmp_path / "AGENTS.md"
    orig_agents = "# Original Agents\nDo not overwrite automatically.\n"
    agents_md.write_text(orig_agents, encoding="utf-8")

    targets = SyncTargets(codex_dir=codex_dir, antigravity_dir=gemini_dir, opencode_dir=opencode_dir)

    old_home = os.environ.get("AGENT_HUB_HOME")
    os.environ["AGENT_HUB_HOME"] = str(hub_home)
    try:
        # Read-only preview must not modify anything
        prev = preview_sync(profile="optimized", targets=targets)
        assert sum(1 for f in prev["files"] if f.get("changed", True)) >= 3
        assert (codex_dir / "config.toml").read_text(encoding="utf-8") == orig_toml

        # Apply with optimized profile
        applied = apply_sync(profile="optimized", targets=targets)
        sync_id = applied["sync_id"]
        backup_dir = Path(applied["backup_dir"])
        assert backup_dir.is_dir()
        assert (backup_dir / "manifest.json").is_file()

        new_toml = (codex_dir / "config.toml").read_text(encoding="utf-8")
        assert "[mcp_servers.agent_hub]" in new_toml
        assert "pdf" in new_toml  # optimized profile disables bloat plugins
        assert "agent-hub" in (gemini_dir / "mcp_config.json").read_text(encoding="utf-8")
        ag_hooks_path = gemini_dir / "hooks.json"
        assert ag_hooks_path.is_file()
        ag_hooks = json.loads(ag_hooks_path.read_text(encoding="utf-8"))
        assert ag_hooks["token-guard"]["enabled"] is True
        pre_matchers = {g["matcher"] for g in ag_hooks["token-guard"]["PreToolUse"]}
        assert "read_file" in pre_matchers
        assert "run_command" in pre_matchers
        assert "send_message" in pre_matchers
        ss_list = ag_hooks["token-guard"]["SessionStart"]
        assert isinstance(ss_list, list) and ss_list
        assert "matcher" not in ss_list[0]
        assert "--session-start" in ss_list[0]["command"]
        stop_list = ag_hooks["token-guard"]["Stop"]
        assert isinstance(stop_list, list) and stop_list
        assert "matcher" not in stop_list[0]
        assert "--stop" in stop_list[0]["command"]
        assert (opencode_dir / "opencode.json").is_file()

        # Run the synced Codex hook as a real node subprocess and verify hooks.jsonl logging
        synced_hook = codex_dir / "hooks" / "codex-pre-cmd.mjs"
        synced_stop = codex_dir / "hooks" / "codex-stop.mjs"
        synced_start = codex_dir / "hooks" / "codex-session-start.mjs"
        assert synced_hook.is_file()
        assert synced_stop.is_file()
        assert synced_start.is_file()
        hooks_json = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
        assert "PreToolUse" in hooks_json["hooks"]
        assert "SessionStart" in hooks_json["hooks"]
        assert "Stop" in hooks_json["hooks"]
        env = os.environ.copy()
        env["AGENT_HUB_HOME"] = str(hub_home)
        hook_proc = subprocess.run(
            ["node", str(synced_hook)],
            input=json.dumps(
                {
                    "tool_name": "exec_command",
                    "tool_input": {"command": "rg foo ."},
                    "cwd": str(project_dir),
                }
            ),
            text=True,
            capture_output=True,
            env=env,
            cwd=project_dir,
            timeout=10,
            check=False,
        )
        assert hook_proc.returncode == 0
        hooks_log = hub_home / "logs" / "hooks.jsonl"
        assert hooks_log.is_file()
        assert "unbounded-rg" in hooks_log.read_text(encoding="utf-8")

        # AGENTS.md read-only diff never touches file
        diff_str = preview_agents_md_diff(agents_md)
        assert isinstance(diff_str, str)
        assert agents_md.read_text(encoding="utf-8") == orig_agents

        # Rollback restores originals byte-for-byte and removes newly created files
        rb = rollback_sync(sync_id=sync_id)
        assert rb["sync_id"] == sync_id
        assert (codex_dir / "config.toml").read_text(encoding="utf-8") == orig_toml
        assert (gemini_dir / "mcp_config.json").read_text(encoding="utf-8") == orig_mcp
        assert not (gemini_dir / "hooks.json").exists()
        assert not (opencode_dir / "opencode.json").exists()
        assert not synced_hook.exists()

        status = get_sync_status(targets=targets)
        assert "agents" in status
    finally:
        if old_home is None:
            os.environ.pop("AGENT_HUB_HOME", None)
        else:
            os.environ["AGENT_HUB_HOME"] = old_home


def test_e2e_8_live_hub_ui_server_and_endpoints(tmp_path: Path) -> None:
    """BLUEPRINT Section 4 Scenario 5:
    Spawn real `hub ui` server process, verify live HTTP dashboard and API endpoints
    (health, stats, projects, router config/simulate/train, sync status), then shut down cleanly.
    """
    hub_home = tmp_path / "hub_home"

    # Find an ephemeral free TCP port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["AGENT_HUB_DISABLE_ONNX"] = "1"

    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_hub.cli", "ui", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"

    def _http_get(path: str) -> tuple[int, str]:
        with urllib.request.urlopen(f"{base_url}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def _http_post(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    try:
        # Poll until server is ready (up to 10s)
        ready = False
        for _ in range(40):
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                raise AssertionError(f"hub ui exited prematurely ({proc.returncode}): {err}")
            try:
                status, body = _http_get("/api/health")
                if status == 200 and json.loads(body).get("status") == "ok":
                    ready = True
                    break
            except Exception:
                time.sleep(0.25)
        assert ready, "hub ui server did not become ready within 10s"

        # 1) HTML dashboard loads with all 4 sections
        st_html, html = _http_get("/")
        assert st_html == 200
        assert "<html" in html.lower()
        assert "AgentLens" in html or "Tasarruf" in html
        assert "Graphify" in html
        assert "Sync" in html

        # 2) Live API endpoints
        st_stats, stats_body = _http_get("/api/stats")
        assert st_stats == 200
        assert "total_calls" in json.loads(stats_body)

        st_proj, proj_body = _http_get("/api/projects")
        assert st_proj == 200
        assert "projects" in json.loads(proj_body)

        st_sync, sync_body = _http_get("/api/sync/status")
        assert st_sync == 200
        assert "agents" in json.loads(sync_body)

        # 3) Phase 4 bidirectional endpoints: roles, state, xray, handoff
        proj_root = tmp_path / "ui_demo_proj"
        proj_root.mkdir()
        (proj_root / "app.py").write_text("print('hi')\n", encoding="utf-8")
        (proj_root / ".agent-hub").mkdir()
        (proj_root / ".agent-hub" / "manifest.json").write_text(
            json.dumps({"name": "ui_demo_proj", "tier": "small"}),
            encoding="utf-8",
        )
        from urllib.parse import quote
        enc_root = quote(str(proj_root), safe="")

        st_r_get, r_get = _http_get(f"/api/projects/roles?root={enc_root}")
        assert st_r_get == 200
        r_data = json.loads(r_get)
        assert r_data["ok"] is True
        assert "codex" in r_data["roles"]

        st_r_post, r_post = _http_post(
            "/api/projects/roles",
            {
                "root": str(proj_root),
                "roles": {
                    "codex": {
                        "orchestrator": "gpt-6.2-sol",
                        "expert": "gpt-6.1-terra",
                        "worker": "gpt-6-luna",
                    }
                },
            },
        )
        assert st_r_post == 200
        assert r_post["roles"]["codex"]["orchestrator"] == "gpt-6.2-sol"
        manifest_saved = json.loads((proj_root / ".agent-hub" / "manifest.json").read_text(encoding="utf-8"))
        assert manifest_saved["roles"]["codex"]["orchestrator"] == "gpt-6.2-sol"

        st_s_post, s_post = _http_post(
            "/api/projects/state",
            {
                "root": str(proj_root),
                "locked_decisions": ["Keep MCP server fixed at 5 tools"],
                "active_task": {"id": "T-1", "title": "Wire Phase 4", "retry_count": 2, "status": "in_progress"},
                "next_queue": ["Run final push"],
                "seal": True,
            },
        )
        assert st_s_post == 200
        assert s_post["ok"] is True
        assert len(s_post["state_md"].splitlines()) < 45
        assert (proj_root / ".agent-hub" / "STATE.md").is_file()

        st_xray, xray_body = _http_get(f"/api/sessions/xray?root={enc_root}")
        assert st_xray == 200
        xray_json = json.loads(xray_body)
        assert xray_json["ok"] is True
        assert xray_json["token_threshold"] in (45000, 60000, 80000)

        st_ho, ho_json = _http_post("/api/sessions/handoff", {"root": str(proj_root), "platform": "codex"})
        assert st_ho == 200
        assert ho_json["ok"] is True
        assert "handoff_prompt" in ho_json
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_e2e_9_stop_and_session_start_hooks_and_state_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4 E2E: Real git repo + Stop hook zero-token git seal + SessionStart briefing."""
    from agent_hub.project_graph import hub_project_action, init_project

    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    repo = tmp_path / "git_proj"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
    tracked = repo / "main.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "main.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    init_project(repo)
    hub_project_action(
        action="state",
        task_update=json.dumps(
            {
                "locked_decisions": ["Never mutate prompt cache history"],
                "active_task": {"id": "P4-1", "title": "Implement hooks", "retry_count": 1, "status": "in_progress"},
                "next_queue": ["Deploy live sync"],
            }
        ),
        project_root=repo,
    )

    # Make working tree dirty
    tracked.write_text("x = 2\ny = 3\n", encoding="utf-8")

    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)

    stop_hook = REPO_ROOT / "adapters" / "codex" / "codex-stop.mjs"
    stop_proc = subprocess.run(
        ["node", str(stop_hook)],
        input=json.dumps({"cwd": str(repo), "session_id": "s-test"}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert stop_proc.returncode == 0, stop_proc.stderr

    state_json = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    assert state_json["auto_checkpoint"]["is_dirty"] is True
    assert "main.py" in state_json["auto_checkpoint"]["git_status_short"]

    state_md = (repo / ".agent-hub" / "STATE.md").read_text(encoding="utf-8")
    assert len(state_md.splitlines()) < 45
    assert "Implement hooks" in state_md

    start_hook = REPO_ROOT / "adapters" / "codex" / "codex-session-start.mjs"
    start_proc = subprocess.run(
        ["node", str(start_hook)],
        input=json.dumps({"cwd": str(repo), "session_id": "s-test-2"}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert start_proc.returncode == 0, start_proc.stderr
    start_out = json.loads(start_proc.stdout.strip())
    ctx = start_out["hookSpecificOutput"]["additionalContext"]
    assert start_out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "Implement hooks" in ctx
    assert "dirty" in ctx.lower() or "onar" in ctx.lower() or "tamamla" in ctx.lower()

    hooks_log = (hub_home / "logs" / "hooks.jsonl").read_text(encoding="utf-8")
    assert '"Stop"' in hooks_log
    assert '"SessionStart"' in hooks_log


def test_e2e_10_orchestrator_lock_worker_freedom_and_expert_escalation(tmp_path: Path) -> None:
    """Phase 4 E2E: Strict Orchestrator Lock, Worker freedom, and Marathon guard."""
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "lock_proj"
    proj.mkdir()
    (proj / "app.py").write_text("print(1)\n", encoding="utf-8")
    (proj / ".agent-hub").mkdir()
    (proj / ".agent-hub" / "manifest.json").write_text(
        json.dumps({"name": "lock_proj", "tier": "small"}),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    pre_hook = REPO_ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"

    def _run_hook(payload: dict[str, Any]) -> dict[str, Any] | None:
        proc = subprocess.run(
            ["node", str(pre_hook)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = proc.stdout.strip()
        return json.loads(out) if out else None

    # 1) Orchestrator (gpt-6.3-astra) blocked on direct edit & pytest, allowed on read-only git status
    deny_edit = _run_hook({"cwd": str(proj), "model": "gpt-6.3-astra", "tool_name": "apply_patch", "tool_input": {}})
    assert deny_edit is not None
    assert deny_edit["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "fork_context: false" in deny_edit["hookSpecificOutput"]["permissionDecisionReason"]

    deny_pytest = _run_hook(
        {"cwd": str(proj), "model": "gpt-6.3-astra", "tool_name": "exec_command", "tool_input": {"command": "pytest -q"}}
    )
    assert deny_pytest is not None
    assert deny_pytest["hookSpecificOutput"]["permissionDecision"] == "deny"

    allow_ro = _run_hook(
        {"cwd": str(proj), "model": "gpt-6.3-astra", "tool_name": "exec_command", "tool_input": {"command": "git status --short"}}
    )
    assert allow_ro is None

    # 2) Worker (gpt-6-luna) allowed on edit & pytest, still blocked on unbounded rg
    allow_worker_edit = _run_hook({"cwd": str(proj), "model": "gpt-6-luna", "tool_name": "apply_patch", "tool_input": {}})
    assert allow_worker_edit is None

    allow_worker_pytest = _run_hook(
        {"cwd": str(proj), "model": "gpt-6-luna", "tool_name": "exec_command", "tool_input": {"command": "pytest -q"}}
    )
    if allow_worker_pytest is not None:
        assert allow_worker_pytest["hookSpecificOutput"]["permissionDecision"] == "allow"
        assert "hub_exec" in allow_worker_pytest["hookSpecificOutput"]["permissionDecisionReason"]

    deny_worker_rg = _run_hook(
        {"cwd": str(proj), "model": "gpt-6-luna", "tool_name": "exec_command", "tool_input": {"command": "rg foo ."}}
    )
    assert deny_worker_rg is not None
    assert deny_worker_rg["hookSpecificOutput"]["permissionDecision"] == "deny"

    # 3) Marathon session quota guard:
    #    - Unspecified/unknown model falls back to small tier (soft=45K, hard=100K)
    #    - Worker model (gpt-6-luna) has soft=250K and no hard block
    warn_marathon = _run_hook(
        {
            "cwd": str(proj),
            "session_tokens": 90000,
            "tool_name": "exec_command",
            "tool_input": {"command": "pytest -q"},
        }
    )
    assert warn_marathon is not None
    assert warn_marathon["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "WARNING [marathon-quota-guard]" in warn_marathon["hookSpecificOutput"]["permissionDecisionReason"]

    deny_marathon = _run_hook(
        {
            "cwd": str(proj),
            "session_tokens": 105000,
            "tool_name": "exec_command",
            "tool_input": {"command": "pytest -q"},
        }
    )
    assert deny_marathon is not None
    assert deny_marathon["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "state.md" in deny_marathon["hookSpecificOutput"]["permissionDecisionReason"].lower()

    worker_high_tokens = _run_hook(
        {
            "cwd": str(proj),
            "model": "gpt-6-luna",
            "session_tokens": 260000,
            "tool_name": "exec_command",
            "tool_input": {"command": "pytest -q"},
        }
    )
    assert worker_high_tokens is not None
    assert worker_high_tokens["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "WARNING [marathon-quota-guard]" in worker_high_tokens["hookSpecificOutput"]["permissionDecisionReason"]


def test_e2e_11_quoted_orchestrator_lock_and_antigravity_lifecycle_hooks(tmp_path: Path) -> None:
    """T1 E2E: Quoted PowerShell orchestrator-lock bypass closed + Antigravity Stop/SessionStart hooks."""
    hub_home = tmp_path / "hub_home"
    proj = tmp_path / "t1_proj"
    proj.mkdir()
    (proj / "app.py").write_text("print(1)\n", encoding="utf-8")
    (proj / ".agent-hub").mkdir()
    (proj / ".agent-hub" / "manifest.json").write_text(
        json.dumps({"name": "t1_proj", "tier": "small"}),
        encoding="utf-8",
    )

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)

    def _run_codex(payload: dict[str, Any]) -> dict[str, Any] | None:
        proc = subprocess.run(
            ["node", str(CODEX_HOOK)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = proc.stdout.strip()
        return json.loads(out) if out else None

    def _run_ag(payload: dict[str, Any], *extra_args: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(ANTIGRAVITY_HOOK), *extra_args],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.strip())

    quoted_heavy_cmds = [
        r'& ".venv\Scripts\pytest.exe" -q',
        r"& '.venv\Scripts\python.exe' -m pytest",
        r'".venv\Scripts\pytest.exe" tests/',
    ]
    for cmd in quoted_heavy_cmds:
        # Codex orchestrator must deny
        c_res = _run_codex(
            {"cwd": str(proj), "model": "gpt-6.3-astra", "tool_name": "exec_command", "tool_input": {"command": cmd}}
        )
        assert c_res is not None, f"Expected Codex deny for {cmd}"
        assert c_res["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "orchestrator-lock" in c_res["hookSpecificOutput"]["permissionDecisionReason"]

        # Antigravity orchestrator must deny
        a_res = _run_ag(
            {"cwd": str(proj), "modelName": "Gemini Carbon (High)", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            "--pre-cmd",
        )
        assert a_res.get("decision") == "deny", f"Expected Antigravity deny for {cmd}, got {a_res}"
        assert "orchestrator-lock" in a_res.get("reason", "")

    # False-positive checks for orchestrator
    for safe_cmd in ['echo "& \'pytest.exe\'"', "git status --short"]:
        c_safe = _run_codex(
            {"cwd": str(proj), "model": "gpt-6.3-astra", "tool_name": "exec_command", "tool_input": {"command": safe_cmd}}
        )
        assert c_safe is None, f"Unexpected Codex deny for {safe_cmd}: {c_safe}"

        a_safe = _run_ag(
            {"cwd": str(proj), "modelName": "Gemini Carbon (High)", "toolCall": {"name": "run_command", "args": {"CommandLine": safe_cmd}}},
            "--pre-cmd",
        )
        assert a_safe.get("decision") == "allow", f"Unexpected Antigravity deny for {safe_cmd}: {a_safe}"

    # Worker freedom on quoted heavy command
    worker_cmd = r'& ".venv\Scripts\pytest.exe" -q'
    c_worker = _run_codex(
        {"cwd": str(proj), "model": "gpt-6-luna", "tool_name": "exec_command", "tool_input": {"command": worker_cmd}}
    )
    assert c_worker is None
    a_worker = _run_ag(
        {"cwd": str(proj), "modelName": "Gemini Hydrogen (Medium)", "toolCall": {"name": "run_command", "args": {"CommandLine": worker_cmd}}},
        "--pre-cmd",
    )
    assert a_worker.get("decision") == "allow"

    # Antigravity Stop & SessionStart lifecycle hooks E2E on a real git repo
    repo = tmp_path / "ag_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "main.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    hub_dir = repo / ".agent-hub"
    hub_dir.mkdir()
    (hub_dir / "manifest.json").write_text(
        json.dumps(
            {
                "name": "ag_repo",
                "tier": "small",
                "session_start_mode": "auto_continue",
            }
        ),
        encoding="utf-8",
    )
    (hub_dir / "state.json").write_text(
        json.dumps(
            {
                "locked_decisions": ["Keep strict protojson"],
                "active_task": {"id": "T1", "title": "AG lifecycle test", "status": "in_progress", "retry_count": 0},
                "next_queue": ["T2 next"],
                "auto_checkpoint": {},
            }
        ),
        encoding="utf-8",
    )
    (hub_dir / "STATE.md").write_text("# STATE\n- Initial\n", encoding="utf-8")
    (hub_dir / "arch.md").write_text("# Arch\n- Tier: small\n", encoding="utf-8")

    # Dirty working tree
    (repo / "main.py").write_text("x = 2\n", encoding="utf-8")

    stop_out = _run_ag(
        {"cwd": str(repo), "workspacePaths": [str(repo)], "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"},
        "--stop",
    )
    assert stop_out == {"decision": "allow"}

    state_json = json.loads((hub_dir / "state.json").read_text(encoding="utf-8"))
    assert state_json["auto_checkpoint"]["is_dirty"] is True
    assert state_json["auto_checkpoint"]["source"] == "antigravity-stop"
    assert "main.py" in state_json["auto_checkpoint"]["git_status_short"]

    state_md = (hub_dir / "STATE.md").read_text(encoding="utf-8")
    assert len(state_md.splitlines()) < 45
    assert "AG lifecycle test" in state_md

    start_out = _run_ag(
        {"cwd": str(repo), "workspacePaths": [str(repo)], "hookEventName": "SessionStart"},
        "--session-start",
    )
    assert "injectSteps" in start_out
    msg = start_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "AG lifecycle test" in msg
    assert "dirty" in msg.lower()

    hook_lines = [
        json.loads(ln)
        for ln in (hub_home / "logs" / "hooks.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(r.get("agent") == "antigravity" and r.get("hook") == "Stop" for r in hook_lines)
    assert any(r.get("agent") == "antigravity" and r.get("hook") == "SessionStart" for r in hook_lines)


def test_e2e_12_rtk_exec_filters(tmp_path: Path) -> None:
    """Deterministic rtk-style exec filters."""
    from agent_hub.exec_filter import compress_output

    pip_raw = "\n".join(
        [f"Requirement already satisfied: pkg{i} in .venv/lib/site-packages (1.0.{i})" for i in range(25)]
        + ["Successfully installed newpkg-2.0.0"]
    )
    pip_out = compress_output("pip install -r requirements.txt", pip_raw)
    assert "collapsed 25" in pip_out
    assert "Successfully installed newpkg-2.0.0" in pip_out
    assert len(pip_out) < len(pip_raw)

    msb_raw = "\n".join(
        [f"src/File{i}.cs({i},1): warning CS0168: Variable 'x' is declared but never used" for i in range(20)]
        + ["src/Bad.cs(5,2): error CS0103: The name 'foo' does not exist", "    20 Warning(s)", "    1 Error(s)"]
    )
    msb_out = compress_output("dotnet build", msb_raw)
    assert "CS0168 x20" in msb_out
    assert "CS0103" in msb_out
    assert len(msb_out) < len(msb_raw)

    json_raw = json.dumps({"items": [{"id": i, "name": f"item-{i}"} for i in range(60)]}, indent=2)
    json_out = compress_output("cat dump.json", json_raw)
    assert "+40 more items; use hub_raw" in json_out
    assert len(json_out) < len(json_raw)


def test_e2e_14_worktree_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """T7: Real `hub worktree` create -> edit/commit -> list -> merge --delete lifecycle."""
    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    repo = tmp_path / "wt_repo"
    repo.mkdir()

    def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["AGENT_HUB_HOME"] = str(hub_home)

    def _hub(*args: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, "-m", "agent_hub.cli", "worktree", *args, "--root", str(repo), "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, f"hub worktree {args} failed: {proc.stderr or proc.stdout}"
        return json.loads(proc.stdout)

    # 1) Create isolated worktree
    created = _hub("create", "t7-demo")
    assert created["ok"] is True
    assert created["branch"] == "wt/t7-demo"
    wt_path = Path(created["path"])
    assert wt_path.is_dir()

    # 2) Isolated edit -> shows dirty in list -> commit -> clean in list
    (wt_path / "feature.txt").write_text("parallel worker output\n", encoding="utf-8")
    listed_dirty = _hub("list")
    wt_entry = next(w for w in listed_dirty["worktrees"] if w["task_id"] == "t7-demo")
    assert wt_entry["dirty"] is True

    _git(wt_path, "add", "feature.txt")
    _git(wt_path, "commit", "-m", "feat: add feature.txt")

    listed_clean = _hub("list")
    wt_entry_clean = next(w for w in listed_clean["worktrees"] if w["task_id"] == "t7-demo")
    assert wt_entry_clean["dirty"] is False

    # 3) Merge --delete back into main
    merged = _hub("merge", "t7-demo", "--delete")
    assert merged["ok"] is True
    assert merged["merged"] is True
    assert merged["deleted"] is True
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "parallel worker output\n"
    assert not wt_path.exists()


def test_e2e_15_role_presets_wizard_and_multimodel(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify updated 4-platform presets, multi-model normalization, non-TTY safety, and wizard."""
    from agent_hub.cli import main as hub_main
    from agent_hub.config import (
        DEFAULT_ROLE_MATRIX,
        format_role_value,
        normalize_role_matrix,
        normalize_role_value,
        update_platform_roles,
    )
    from agent_hub.state_manager import evaluate_expert_escalation

    # 1) Exact 4-platform default matrix, no legacy qwen-coder leftover
    assert set(DEFAULT_ROLE_MATRIX.keys()) == {"codex", "antigravity", "qwen", "claude"}
    assert DEFAULT_ROLE_MATRIX["codex"] == {
        "orchestrator": "gpt-6.3-astra",
        "expert": "gpt-6.2-sol",
        "worker": "gpt-6-luna",
    }
    assert DEFAULT_ROLE_MATRIX["antigravity"] == {
        "orchestrator": "neon",
        "expert": "carbon",
        "worker": "helium",
    }
    assert DEFAULT_ROLE_MATRIX["qwen"] == {
        "orchestrator": "qwen4-max",
        "expert": "deepseek-v4-pro",
        "worker": "qwen3.8-flash",
    }
    assert DEFAULT_ROLE_MATRIX["claude"] == {
        "orchestrator": "opus-5.6",
        "expert": "opus-5.6",
        "worker": "sonnet-5.6",
    }
    assert "qwen-coder" not in json.dumps(DEFAULT_ROLE_MATRIX)

    # 2) Multi-model normalizer & formatter
    assert normalize_role_value("gpt-6-luna") == "gpt-6-luna"
    assert normalize_role_value("gpt-6-luna, qwen3.8-flash, gpt-6-luna") == [
        "gpt-6-luna",
        "qwen3.8-flash",
    ]
    assert normalize_role_value(["sonnet-5.6"]) == "sonnet-5.6"
    assert normalize_role_value(["a", "b, c"]) == ["a", "b", "c"]
    assert format_role_value(["gpt-6-luna", "qwen3.8-flash"]) == "gpt-6-luna, qwen3.8-flash"

    # 3) Non-TTY subprocess with --yes and CLI role flags never hangs
    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))
    proj = tmp_path / "wizard_proj"
    proj.mkdir()
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_hub.cli",
            "init",
            "--root",
            str(proj),
            "--yes",
            "--platform",
            "qwen",
            "--worker",
            "qwen3.8-flash, gpt-6-luna",
            "--json",
        ],
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"hub init --yes failed: {proc.stderr or proc.stdout}"
    init_out = json.loads(proc.stdout)
    assert init_out["configured_platform"] == "qwen"
    assert init_out["configured_roles"]["worker"] == ["qwen3.8-flash", "gpt-6-luna"]

    manifest_path = proj / ".agent-hub" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["roles"]["qwen"]["worker"] == ["qwen3.8-flash", "gpt-6-luna"]
    assert manifest["roles"]["claude"]["orchestrator"] == "opus-5.6"

    # 4) Existing manifest preservation: updating one platform keeps custom fields & other blocks
    manifest["custom_flag"] = "keep-me"
    manifest["roles"]["codex"]["worker"] = "custom-codex-worker"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    update_platform_roles(proj, "claude", {"worker": ["sonnet-5.6", "haiku-4.5"]})
    after = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after["custom_flag"] == "keep-me"
    assert after["roles"]["codex"]["worker"] == "custom-codex-worker"
    assert after["roles"]["qwen"]["worker"] == ["qwen3.8-flash", "gpt-6-luna"]
    assert after["roles"]["claude"]["worker"] == ["sonnet-5.6", "haiku-4.5"]

    # 5) Interactive wizard: Default (Enter), Custom single, Custom comma-separated multi-model
    class _FakeTTY:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _FakeTTY())

    # 5a) Antigravity + Default (Enter) + skip skill (n)
    inputs = iter(["2", "", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))
    assert hub_main(["init", "--root", str(proj), "--configure"]) == 0
    m_def = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert m_def["roles"]["antigravity"] == DEFAULT_ROLE_MATRIX["antigravity"]
    assert m_def["roles"]["codex"]["worker"] == "custom-codex-worker"

    # 5b) Claude + Custom (single + multi-model + Enter default) + skip skill (n)
    inputs_custom = iter(["4", "2", "opus-5.6-fast", "", "sonnet-5.6, gpt-6-luna", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs_custom))
    assert hub_main(["init", "--root", str(proj), "--configure"]) == 0
    m_cust = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert m_cust["roles"]["claude"] == {
        "orchestrator": "opus-5.6-fast",
        "expert": "opus-5.6",
        "worker": ["sonnet-5.6", "gpt-6-luna"],
    }
    assert m_cust["custom_flag"] == "keep-me"
    assert m_cust["roles"]["codex"]["worker"] == "custom-codex-worker"

    # 6) Multi-model consumer compatibility: state_manager, guard-rules.mjs
    roles_mm = normalize_role_matrix(
        {
            "codex": {
                "orchestrator": ["gpt-6.3-astra", "gpt-6.2-sol"],
                "worker": "gpt-6-luna, qwen3.8-flash",
            }
        }
    )
    esc = evaluate_expert_escalation(retry_count=0, roles=roles_mm, platform="codex")
    assert esc["model"] == ["gpt-6-luna", "qwen3.8-flash"]

    import shutil

    node_bin = shutil.which("node")
    if node_bin:
        guard_url = (REPO_ROOT / "adapters" / "codex" / "guard-rules.mjs").as_uri()
        js_check = (
            f'import("{guard_url}").then(m => {{'
            'const r = m.resolveCodexRoles({roles:{codex:{orchestrator:["gpt-6.3-astra","gpt-6.2-sol"],worker:"gpt-6-luna, qwen3.8-flash"}}});'
            'console.log(JSON.stringify(r));'
            '});'
        )
        node_proc = subprocess.run([node_bin, "--input-type=module", "-e", js_check], capture_output=True, text=True, check=True)
        parsed = json.loads(node_proc.stdout)
        assert parsed["orchestrators"] == ["gpt-6.3-astra", "gpt-6.2-sol"]
        assert parsed["workers"] == ["gpt-6-luna", "qwen3.8-flash"]


def test_universal_multi_agent_skill_and_fanout_guardrail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure universal orchestration skill is portable and contains no personal paths."""
    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    skill_path = REPO_ROOT / "skills" / "multi-agent-orchestration" / "SKILL.md"
    assert skill_path.is_file(), f"Missing skill file: {skill_path}"
    content = skill_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    assert len(lines) <= 65, f"Skill file too long: {len(lines)} lines"

    # Valid YAML frontmatter check
    assert lines[0].strip() == "---"
    end_idx = lines.index("---", 1)
    frontmatter = "\n".join(lines[1:end_idx])
    assert "name: multi-agent-orchestration" in frontmatter
    assert "description:" in frontmatter

    # No personal or local-only terms
    for forbidden in ("Mali", "qwen_acp", "PlanB", "C:\\Users"):
        assert forbidden.lower() not in content.lower(), f"Forbidden term {forbidden!r} found in SKILL.md"


def test_hub_init_skill_install_all_platforms_and_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify optional multi-agent-orchestration skill installation during hub init."""
    from agent_hub.cli import main as hub_main
    from agent_hub.skill_loader import (
        get_bundled_skill_path,
        install_orchestration_skill,
    )

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    hub_home = tmp_path / "hub_home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    bundled_content = get_bundled_skill_path().read_text(encoding="utf-8")

    # 1) All 4 platforms write to the exact expected target path and leave existing skills untouched
    expected = {
        "antigravity": fake_home / ".gemini" / "config" / "skills" / "multi-agent-orchestration" / "SKILL.md",
        "codex": fake_home / ".codex" / "skills" / "multi-agent-orchestration" / "SKILL.md",
        "claude": fake_home / ".claude" / "skills" / "multi-agent-orchestration" / "SKILL.md",
        "qwen": fake_home / ".agents" / "skills" / "multi-agent-orchestration" / "SKILL.md",
    }
    sentinel_files: dict[Path, str] = {}
    for plat, target in expected.items():
        other = target.parent.parent / "keep-existing-skill" / "SKILL.md"
        other.parent.mkdir(parents=True, exist_ok=True)
        other_text = f"sentinel-{plat}"
        other.write_text(other_text, encoding="utf-8")
        sentinel_files[other] = other_text

        installed = install_orchestration_skill(plat, home_dir=fake_home)
        assert installed == target
        assert target.is_file()
        assert target.read_text(encoding="utf-8") == bundled_content

    for other, other_text in sentinel_files.items():
        assert other.read_text(encoding="utf-8") == other_text

    codex_target = expected["codex"]
    codex_target.write_text("user-customized-skill\n", encoding="utf-8")
    replaced = install_orchestration_skill("codex", home_dir=fake_home)
    backups = sorted(codex_target.parent.glob("SKILL.md.*.bak"))
    assert replaced == codex_target
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "user-customized-skill\n"
    assert codex_target.read_text(encoding="utf-8") == bundled_content

    codex_target.write_text("second-customization\n", encoding="utf-8")
    install_orchestration_skill("codex", home_dir=fake_home)
    backups_after_second_replace = sorted(codex_target.parent.glob("SKILL.md.*.bak"))
    assert len(backups_after_second_replace) == 2
    assert len({backup.name for backup in backups_after_second_replace}) == 2
    assert {backup.read_text(encoding="utf-8") for backup in backups_after_second_replace} == {
        "user-customized-skill\n",
        "second-customization\n",
    }

    install_orchestration_skill("codex", home_dir=fake_home)
    assert len(list(codex_target.parent.glob("SKILL.md.*.bak"))) == 2

    # 2) Clean fake home for CLI flag and wizard tests
    clean_home = tmp_path / "clean_home"
    clean_home.mkdir()
    monkeypatch.setenv("HOME", str(clean_home))
    monkeypatch.setenv("USERPROFILE", str(clean_home))
    proj = tmp_path / "proj"
    proj.mkdir()

    # 2a) Bare `hub init --yes` without --platform must NOT write to home dir
    assert hub_main(["init", "--root", str(proj), "--yes", "--json"]) == 0
    bare_out = json.loads(capsys.readouterr().out)
    assert "installed_skill" not in bare_out
    assert list(clean_home.rglob("SKILL.md")) == []

    # 2b) `--yes --platform codex --no-skill` skips installation
    assert hub_main(["init", "--root", str(proj), "--yes", "--platform", "codex", "--no-skill", "--json"]) == 0
    noskill_out = json.loads(capsys.readouterr().out)
    assert "installed_skill" not in noskill_out
    assert not (clean_home / ".codex" / "skills" / "multi-agent-orchestration" / "SKILL.md").exists()

    # 2c) `--yes --platform codex` installs by default
    assert hub_main(["init", "--root", str(proj), "--yes", "--platform", "codex", "--json"]) == 0
    yes_out = json.loads(capsys.readouterr().out)
    codex_target = clean_home / ".codex" / "skills" / "multi-agent-orchestration" / "SKILL.md"
    assert yes_out["installed_skill"] == str(codex_target)
    assert codex_target.is_file()

    # 3) Interactive wizard: Enter (Yes) installs, 'n' (No) skips
    class _FakeTTY:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _FakeTTY())

    # 3a) Antigravity + Default + Enter (Yes)
    inputs_yes = iter(["2", "", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs_yes))
    assert hub_main(["init", "--root", str(proj), "--configure"]) == 0
    stdout_yes = capsys.readouterr().out
    agy_target = clean_home / ".gemini" / "config" / "skills" / "multi-agent-orchestration" / "SKILL.md"
    assert agy_target.is_file()
    assert str(agy_target) in stdout_yes

    # 3b) Claude + Default + 'n' (No)
    inputs_no = iter(["4", "", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs_no))
    assert hub_main(["init", "--root", str(proj), "--configure"]) == 0
    capsys.readouterr()
    claude_target = clean_home / ".claude" / "skills" / "multi-agent-orchestration" / "SKILL.md"
    assert not claude_target.exists()
