"""Tests for Codex exec/JS wrapper bypass closure, model-tier quota, spawn_agent guard, compaction hint, and MCP routing."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from agent_hub import server, sync_manager

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER_DIR = REPO_ROOT / "adapters" / "codex"
PRE_CMD_HOOK = ADAPTER_DIR / "codex-pre-cmd.mjs"
STOP_HOOK = ADAPTER_DIR / "codex-stop.mjs"
SESSION_START_HOOK = ADAPTER_DIR / "codex-session-start.mjs"


def _make_project(root: Path, *, tier: str = "medium", manifest_extra: dict | None = None) -> Path:
    hub = root / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"schema_version": 2, "name": "test-proj", "tier": tier}
    if manifest_extra:
        manifest.update(manifest_extra)
    (hub / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def _run_hook(
    script: Path,
    payload: dict,
    *,
    fake_home: Path,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PARTISPANYA_DISABLED", None)
    env.pop("AGENT_HUB_SESSION_TOKENS", None)
    env.pop("AGENT_HUB_SESSION_STARTED_AT", None)
    env.pop("AGENT_HUB_SESSION_TTL_MINUTES", None)
    env.pop("AGENT_HUB_SOFT_QUOTA_TOKENS", None)
    env.pop("AGENT_HUB_HARD_QUOTA_TOKENS", None)
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    env.pop("AGENT_HUB_WARN_COOLDOWN_SEC", None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["node", str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )


def _parse_pre_decision(proc: subprocess.CompletedProcess[str]) -> tuple[str, str]:
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout.strip():
        return "allow", ""
    data = json.loads(proc.stdout)
    if "hookSpecificOutput" in data:
        hso = data["hookSpecificOutput"]
        return str(hso.get("permissionDecision", "allow")), str(hso.get("permissionDecisionReason", ""))
    return "allow", str(data.get("systemMessage", ""))


# ---------------------------------------------------------------------------
# 1. Codex exec / JS wrapper bypass closure + matcher sync
# ---------------------------------------------------------------------------


def test_sync_matcher_covers_exec_js_repl_and_spawn_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    targets = sync_manager.SyncTargets(
        codex_dir=tmp_path / "codex",
        antigravity_dir=tmp_path / "ag",
        opencode_dir=tmp_path / "oc",
        adapters_dir=REPO_ROOT / "adapters",
        python_executable="python",
    )
    sync_manager.apply_sync(profile="standard", targets=targets, include_agents=["codex"])
    hooks_data = json.loads(targets.codex_hooks_json_path.read_text(encoding="utf-8"))
    matcher = hooks_data["hooks"]["PreToolUse"][0]["matcher"]
    for token in ("exec", "js_repl", "node_repl", "mcp__node_repl", "spawn_agent", "wait"):
        assert token in matcher.split("|"), f"Missing {token!r} in PreToolUse matcher: {matcher}"


@pytest.mark.parametrize("field", ["code", "source", "expression", "js"])
def test_js_wrapper_inner_exec_and_apply_patch_blocked_for_orchestrator(
    tmp_path: Path, field: str
) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")

    # Orchestrator using js_repl -> tools.exec_command({ cmd: "pytest -q" })
    p_exec = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "js_repl",
            "tool_input": {field: 'await tools.exec_command({ cmd: "pytest -q" });'},
            "model": "gpt-6.3-astra",
            "cwd": str(proj),
        },
        fake_home=fake_home,
    )
    dec, reason = _parse_pre_decision(p_exec)
    assert dec == "deny"
    assert "orchestrator-lock" in reason

    # Orchestrator using node_repl -> tools.apply_patch(...)
    p_patch = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "mcp__node_repl",
            "tool_input": {
                field: 'await tools.apply_patch({ input: "*** Begin Patch\\n*** Update File: src/app.py\\n@@\\n-a\\n+b\\n*** End Patch" });'
            },
            "model": "gpt-6.2-sol",
            "cwd": str(proj),
        },
        fake_home=fake_home,
    )
    dec2, reason2 = _parse_pre_decision(p_patch)
    assert dec2 == "deny"
    assert "orchestrator-lock" in reason2


def test_js_wrapper_shell_rules_and_benign_js_allowed(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")

    # Worker running unbounded rg via node_repl
    p_rg = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "node_repl",
            "tool_input": {"code": 'await tools.exec_command("rg needle src/");'},
            "model": "gpt-6-luna",
            "cwd": str(proj),
        },
        fake_home=fake_home,
    )
    dec, reason = _parse_pre_decision(p_rg)
    assert dec == "deny"
    assert "hub_search" in reason

    # Worker running self-modification via js_repl
    p_self = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "js_repl",
            "tool_input": {"source": 'tools.exec_command({ command: "echo x > AGENTS.md" })'},
            "model": "gpt-6-luna",
            "cwd": str(proj),
        },
        fake_home=fake_home,
    )
    dec_self, reason_self = _parse_pre_decision(p_self)
    assert dec_self == "deny"
    assert "self-modification-lock" in reason_self

    # Direct `exec` tool running unbounded rg
    p_direct_exec = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "exec",
            "tool_input": {"command": "rg needle"},
            "model": "gpt-6-luna",
            "cwd": str(proj),
        },
        fake_home=fake_home,
    )
    dec_ex, _ = _parse_pre_decision(p_direct_exec)
    assert dec_ex == "deny"

    # Pure JS calculation without tools.* is allowed
    p_ok = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "js_repl",
            "tool_input": {"code": "console.log(2 + 2);"},
            "model": "gpt-6.3-astra",
            "cwd": str(proj),
        },
        fake_home=fake_home,
    )
    dec_ok, _ = _parse_pre_decision(p_ok)
    assert dec_ok == "allow"


# ---------------------------------------------------------------------------
# 2. Model-tier marathon quota, manifest overrides, preset & allowlist
# ---------------------------------------------------------------------------


def test_marathon_quota_model_tiers_and_backward_compat(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(
        tmp_path / "proj",
        tier="medium",
        manifest_extra={"compaction_mode": "legacy_hard_block"},
    )

    # Heavy model (gpt-6.3-astra): 65k soft / 120k hard
    d_heavy_ok, r_heavy_ok = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": "gpt-6.3-astra", "session_tokens": 50000},
            fake_home=fake_home,
        )
    )
    assert d_heavy_ok == "allow" and r_heavy_ok == ""

    d_heavy_warn, r_heavy_warn = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": "gpt-6.3-astra", "session_tokens": 70000},
            fake_home=fake_home,
        )
    )
    assert d_heavy_warn == "allow" and "WARNING [marathon-quota-guard]" in r_heavy_warn

    d_heavy_hard, r_heavy_hard = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": "gpt-6.3-astra", "session_tokens": 125000},
            fake_home=fake_home,
        )
    )
    assert d_heavy_hard == "deny" and "marathon-quota-guard" in r_heavy_hard

    # Medium model (gpt-6-medium): 120k soft / 220k hard
    d_med_ok, r_med_ok = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": "gpt-6-medium", "session_tokens": 110000},
            fake_home=fake_home,
        )
    )
    assert d_med_ok == "allow" and r_med_ok == ""

    d_med_warn, r_med_warn = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": "gpt-6-medium", "session_tokens": 130000},
            fake_home=fake_home,
        )
    )
    assert d_med_warn == "allow" and "WARNING [marathon-quota-guard]" in r_med_warn

    d_med_hard, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": "gpt-6-medium", "session_tokens": 225000},
            fake_home=fake_home,
        )
    )
    assert d_med_hard == "deny"

    # Worker / luna / flash / low: NO hard block even at 500k
    for w_model in ("gpt-6-luna", "gemini-2.5-flash", "worker", "low"):
        d_w, _ = _parse_pre_decision(
            _run_hook(
                PRE_CMD_HOOK,
                {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "model": w_model, "session_tokens": 500000},
                fake_home=fake_home,
            )
        )
        assert d_w == "allow", f"Worker model {w_model} must not hard-block"

    # Unknown model + env override backward compatibility
    d_unk_block, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "session_tokens": 105000},
            fake_home=fake_home,
        )
    )
    assert d_unk_block == "deny"

    d_env_allow, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj), "session_tokens": 105000},
            fake_home=fake_home,
            env_extra={"AGENT_HUB_HARD_QUOTA_TOKENS": "150000"},
        )
    )
    assert d_env_allow == "allow"


def test_marathon_quota_manifest_limit_long_context_and_allowlist(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"

    # quota_hard_limit in manifest overrides heavy 120k limit
    proj_limit = _make_project(
        tmp_path / "proj-limit",
        manifest_extra={"compaction_mode": "legacy_hard_block", "quota_hard_limit": 180000},
    )
    d1, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj_limit), "model": "gpt-6.3-astra", "session_tokens": 150000},
            fake_home=fake_home,
        )
    )
    assert d1 == "allow"
    d2, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj_limit), "model": "gpt-6.3-astra", "session_tokens": 185000},
            fake_home=fake_home,
        )
    )
    assert d2 == "deny"

    # preset: "long_context" doubles heavy limits (120k -> 240k)
    proj_lc = _make_project(
        tmp_path / "proj-lc",
        manifest_extra={"compaction_mode": "legacy_hard_block", "preset": "long_context"},
    )
    d_lc_allow, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj_lc), "model": "gpt-6.3-astra", "session_tokens": 150000},
            fake_home=fake_home,
        )
    )
    assert d_lc_allow == "allow"
    d_lc_block, _ = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "echo ok"}, "cwd": str(proj_lc), "model": "gpt-6.3-astra", "session_tokens": 245000},
            fake_home=fake_home,
        )
    )
    assert d_lc_block == "deny"

    # Recovery allowlist at hard limit
    allowed_payloads = [
        {"tool_name": "send_message", "tool_input": {"recipient": "worker-1", "message": "wrap up"}},
        {"tool_name": "read_file", "tool_input": {"file_path": str(proj_limit / "README.md")}},
        {"tool_name": "mcp__agent_hub__hub_raw", "tool_input": {"ref_id": "abc"}},
        {"tool_name": "mcp__agent_hub__hub_project", "tool_input": {"action": "status"}},
        {"tool_name": "write_file", "tool_input": {"file_path": str(proj_limit / ".agent-hub" / "STATE.md")}},
        {"tool_name": "write_file", "tool_input": {"file_path": str(proj_limit / "HANDOFF.md")}},
        {"tool_name": "shell", "tool_input": {"command": "hub handoff"}},
        {"tool_name": "shell", "tool_input": {"command": "hub doctor"}},
    ]
    for payload in allowed_payloads:
        payload["cwd"] = str(proj_limit)
        payload["session_tokens"] = 999999
        dec, _ = _parse_pre_decision(_run_hook(PRE_CMD_HOOK, payload, fake_home=fake_home))
        assert dec == "allow", f"Expected allowlist pass for {payload}"


# ---------------------------------------------------------------------------
# 3. Block messages suggest hub_read / hub_search / hub_exec + spawn_agent guard
# ---------------------------------------------------------------------------


def test_block_messages_suggest_hub_mcp_tools(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")
    big = proj / "big.txt"
    big.write_text("line\n" * 5000, encoding="utf-8")

    _, r_unbounded = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": f'Get-Content "{big}"'}, "cwd": str(proj)},
            fake_home=fake_home,
        )
    )
    assert "hub_read" in r_unbounded

    _, r_chained = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "cat a.py; cat b.py"}, "cwd": str(proj)},
            fake_home=fake_home,
        )
    )
    assert "hub_read" in r_chained and "hub_search" in r_chained

    _, r_rg = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {"tool_name": "shell", "tool_input": {"command": "rg foo ."}, "cwd": str(proj)},
            fake_home=fake_home,
        )
    )
    assert "hub_search" in r_rg and "hub_exec" in r_rg


def test_spawn_agent_guard_warns_on_missing_or_heavy_worker_model(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")

    dec_missing, reason_missing = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "spawn_agent",
                "tool_input": {"agent_type": "worker", "prompt": "do work", "fork_turns": "none"},
                "model": "gpt-6.3-astra",
                "cwd": str(proj),
            },
            fake_home=fake_home,
        )
    )
    assert dec_missing == "allow"
    assert "lazycodex-worker-medium" in reason_missing
    assert "gpt-6-luna" in reason_missing

    dec_heavy, reason_heavy = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "spawn_agent",
                "tool_input": {"agent_type": "worker", "model": "gpt-6.3-astra", "fork_context": False},
                "cwd": str(proj),
            },
            fake_home=fake_home,
        )
    )
    assert dec_heavy == "allow"
    assert "gpt-6-luna" in reason_heavy

    dec_ok, reason_ok = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "spawn_agent",
                "tool_input": {"agent_type": "worker", "model": "gpt-6-luna", "fork_turns": "none"},
                "cwd": str(proj),
            },
            fake_home=fake_home,
        )
    )
    assert dec_ok == "allow"
    assert "spawn-agent-guard" not in reason_ok


def test_subagent_fork_guard_blocks_default_and_explicit_fork(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")
    expected_msg = (
        'Blocked by subagent-fork-guard: spawn_agent must pass fork_turns="none" '
        "(or fork_context: false) to avoid copying full parent context."
    )

    blocked_cases = [
        ("spawn_agent", {"agent_type": "lazycodex-worker-medium", "prompt": "do work"}),
        ("codex:spawn_agent", {"prompt": "do work", "fork_turns": "all"}),
        ("functions.spawn_agent", {"prompt": "do work", "fork_turns": "3"}),
        ("spawn_agent", {"prompt": "do work", "fork_context": True}),
        ("spawn_agent", {"prompt": "do work", "fork_turns": "none", "fork_context": True}),
        ("spawn_agent", None),
    ]
    for tool_name, tool_input in blocked_cases:
        dec, reason = _parse_pre_decision(
            _run_hook(
                PRE_CMD_HOOK,
                {
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                    "model": "gpt-6.3-astra",
                    "cwd": str(proj),
                },
                fake_home=fake_home,
            )
        )
        assert dec == "deny", f"Expected deny for {tool_name} {tool_input}"
        assert reason == expected_msg

    allowed_cases = [
        ("spawn_agent", {"agent_type": "lazycodex-worker-medium", "fork_turns": "none"}),
        ("codex:spawn_agent", {"agent_type": "lazycodex-worker-medium", "fork_context": False}),
        ("functions.spawn_agent", {"agent_type": "lazycodex-worker-medium", "fork_turns": "none", "fork_context": False}),
    ]
    for tool_name, tool_input in allowed_cases:
        dec, reason = _parse_pre_decision(
            _run_hook(
                PRE_CMD_HOOK,
                {
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                    "model": "gpt-6.3-astra",
                    "cwd": str(proj),
                },
                fake_home=fake_home,
            )
        )
        assert dec == "allow", f"Expected allow for {tool_name} {tool_input}, got {reason}"
        assert "subagent-fork-guard" not in reason


def test_micro_polling_guard_blocks_sub_5000ms_and_allows_safe_waits(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")
    expected_msg = (
        "Blocked by micro-polling-guard: wait/yield_time_ms (<5000ms) burns full context per poll. "
        "Use >= 5000ms (preferably 10000ms+) or wait for completion."
    )

    blocked_payloads = [
        {"tool_name": "write_stdin", "tool_input": {"session_id": 1, "yield_time_ms": 1000}},
        {"tool_name": "exec", "tool_input": {"command": "echo hi", "yield_time_ms": 2500}},
        {"tool_name": "exec_command", "tool_input": {"cmd": "echo hi", "yield_time_ms": 4999}},
        {"tool_name": "js_repl", "tool_input": {"code": "await tools.exec_command({ cmd: 'echo hi', yield_time_ms: 1500 });"}},
        {"tool_name": "node_repl", "tool_input": {"source": 'await tools.write_stdin({ yield_time_ms: 500 });'}},
        {"tool_name": "wait", "tool_input": {"timeout_ms": 2000}},
        {"tool_name": "wait", "tool_input": {"duration_ms": 1000}},
        {"tool_name": "functions.wait", "tool_input": {"yield_time_ms": 3000}},
    ]
    for payload in blocked_payloads:
        dec, reason = _parse_pre_decision(
            _run_hook(
                PRE_CMD_HOOK,
                {**payload, "cwd": str(proj), "model": "gpt-6-luna"},
                fake_home=fake_home,
            )
        )
        assert dec == "deny", f"Expected deny for {payload}"
        assert reason == expected_msg

    allowed_payloads = [
        {"tool_name": "write_stdin", "tool_input": {"session_id": 1, "yield_time_ms": 5000}},
        {"tool_name": "write_stdin", "tool_input": {"session_id": 1, "yield_time_ms": 0}},
        {"tool_name": "exec", "tool_input": {"command": "echo hi", "yield_time_ms": 10000}},
        {"tool_name": "js_repl", "tool_input": {"code": "await tools.exec_command({ cmd: 'echo hi', yield_time_ms: 5000 });"}},
        {"tool_name": "wait", "tool_input": {"timeout_ms": 5000}},
        {"tool_name": "wait", "tool_input": {"duration_ms": 10000}},
        {"tool_name": "wait", "tool_input": {"timeout_ms": 0}},
    ]
    for payload in allowed_payloads:
        dec, reason = _parse_pre_decision(
            _run_hook(
                PRE_CMD_HOOK,
                {**payload, "cwd": str(proj), "model": "gpt-6-luna"},
                fake_home=fake_home,
            )
        )
        assert dec == "allow", f"Expected allow for {payload}, got {reason}"
        assert "micro-polling-guard" not in reason


def test_cold_cache_idle_warn_rollout_and_cooldown(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(
        tmp_path / "proj",
        manifest_extra={"compaction_mode": "native_first", "context_profile": "balanced"},
    )
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    now_sec = time.time()
    stale_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_sec - 45 * 60))
    fresh_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_sec - 10 * 60))

    def _write_rollout(name: str, *, thread_id: str, tokens: int, event_ts: str, is_subagent: bool = False) -> Path:
        meta_payload: dict = {"id": thread_id, "session_id": thread_id, "cwd": str(proj)}
        if is_subagent:
            meta_payload["parent_thread_id"] = "parent-1"
            meta_payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": "parent-1"}}}
        lines = [
            json.dumps({"timestamp": event_ts, "type": "session_meta", "payload": meta_payload}),
            json.dumps(
                {
                    "timestamp": event_ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"last_token_usage": {"input_tokens": tokens}},
                    },
                }
            ),
        ]
        p = sessions_dir / name
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    stale_rollout = _write_rollout("rollout-stale.jsonl", thread_id="thr-stale", tokens=72000, event_ts=stale_iso)
    low_tok_rollout = _write_rollout("rollout-low.jsonl", thread_id="thr-low", tokens=59000, event_ts=stale_iso)
    fresh_rollout = _write_rollout("rollout-fresh.jsonl", thread_id="thr-fresh", tokens=72000, event_ts=fresh_iso)
    sub_rollout = _write_rollout("rollout-sub.jsonl", thread_id="thr-sub", tokens=72000, event_ts=stale_iso, is_subagent=True)

    # Verify readCodexRolloutMeta extracts lastEventTsMs
    guard_url = (ADAPTER_DIR / "guard-rules.mjs").as_uri()
    meta_proc = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            f'import {{ readCodexRolloutMeta }} from {json.dumps(guard_url)};'
            f'console.log(JSON.stringify(readCodexRolloutMeta({{ transcriptPath: {json.dumps(str(stale_rollout))} }})));',
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    meta = json.loads(meta_proc.stdout.strip())
    assert meta["sessionTokens"] == 72000
    assert isinstance(meta["lastEventTsMs"], (int, float)) and meta["lastEventTsMs"] > 0

    # 1. Idle >= 30m AND tokens >= 60000 AND !isSubagent -> non-blocking cold-cache warning
    p_stale = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "shell",
            "tool_input": {"command": "echo hi"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_id": "sess-idle-1",
            "transcript_path": str(stale_rollout),
        },
        fake_home=fake_home,
        env_extra={"CODEX_SESSIONS_DIR": str(sessions_dir)},
    )
    assert p_stale.returncode == 0, p_stale.stderr
    d_stale = json.loads(p_stale.stdout.strip())
    assert "hookSpecificOutput" not in d_stale
    msg = d_stale["systemMessage"]
    assert "WARNING [cold-cache-idle-warn]: session was idle for " in msg
    assert "(prompt cache expired) at 72000 tokens. Update .agent-hub/STATE.md before heavy work and ask the user to switch to a fresh chat or run /compact." in msg

    # 2. Second call within cooldown (and no token jump) is suppressed -> no spam
    p_suppressed = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "shell",
            "tool_input": {"command": "echo hi2"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_id": "sess-idle-1",
            "transcript_path": str(stale_rollout),
        },
        fake_home=fake_home,
        env_extra={"CODEX_SESSIONS_DIR": str(sessions_dir)},
    )
    assert p_suppressed.returncode == 0, p_suppressed.stderr
    assert p_suppressed.stdout.strip() == ""

    # 3. With cooldown=0 it emits again
    p_reemit = _run_hook(
        PRE_CMD_HOOK,
        {
            "tool_name": "shell",
            "tool_input": {"command": "echo hi3"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_id": "sess-idle-1",
            "transcript_path": str(stale_rollout),
        },
        fake_home=fake_home,
        env_extra={"CODEX_SESSIONS_DIR": str(sessions_dir), "AGENT_HUB_WARN_COOLDOWN_SEC": "0"},
    )
    assert p_reemit.returncode == 0, p_reemit.stderr
    assert "WARNING [cold-cache-idle-warn]" in json.loads(p_reemit.stdout.strip())["systemMessage"]

    # 4. Tokens < 60000 -> no warning
    dec_low, reason_low = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "shell",
                "tool_input": {"command": "echo low"},
                "cwd": str(proj),
                "model": "gpt-6.3-astra",
                "session_id": "sess-idle-low",
                "transcript_path": str(low_tok_rollout),
            },
            fake_home=fake_home,
            env_extra={"CODEX_SESSIONS_DIR": str(sessions_dir)},
        )
    )
    assert dec_low == "allow" and reason_low == ""

    # 5. Idle < 30m -> no warning
    dec_fresh, reason_fresh = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "shell",
                "tool_input": {"command": "echo fresh"},
                "cwd": str(proj),
                "model": "gpt-6.3-astra",
                "session_id": "sess-idle-fresh",
                "transcript_path": str(fresh_rollout),
            },
            fake_home=fake_home,
            env_extra={"CODEX_SESSIONS_DIR": str(sessions_dir)},
        )
    )
    assert dec_fresh == "allow" and reason_fresh == ""

    # 6. Subagent -> no cold-cache warning
    dec_sub, reason_sub = _parse_pre_decision(
        _run_hook(
            PRE_CMD_HOOK,
            {
                "tool_name": "shell",
                "tool_input": {"command": "echo sub"},
                "cwd": str(proj),
                "model": "gpt-6.3-astra",
                "session_id": "sess-idle-sub",
                "transcript_path": str(sub_rollout),
            },
            fake_home=fake_home,
            env_extra={"CODEX_SESSIONS_DIR": str(sessions_dir)},
        )
    )
    assert dec_sub == "allow" and reason_sub == ""


# ---------------------------------------------------------------------------
# 4. codex-stop heavy model task-boundary compaction + SessionStart + MCP docs
# ---------------------------------------------------------------------------


def test_codex_stop_heavy_model_compaction_suggestion(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(tmp_path / "proj")
    (proj / ".agent-hub" / "state.json").write_text(
        json.dumps({"active_task": {"id": "T10", "title": "Done task", "status": "completed"}}),
        encoding="utf-8",
    )

    p_heavy = _run_hook(
        STOP_HOOK,
        {"cwd": str(proj), "model": "gpt-6.3-astra"},
        fake_home=fake_home,
    )
    assert p_heavy.returncode == 0, p_heavy.stderr
    out = json.loads(p_heavy.stdout.strip())
    assert "decision" not in out
    assert "STATE.md" in out["systemMessage"]
    assert "/compact" in out["systemMessage"]

    # Worker model does not emit heavy compaction suggestion
    p_worker = _run_hook(
        STOP_HOOK,
        {"cwd": str(proj), "model": "gpt-6-luna"},
        fake_home=fake_home,
    )
    assert p_worker.returncode == 0
    assert p_worker.stdout.strip() == ""


def test_mcp_instructions_docstrings_sync_snippet_and_session_start(tmp_path: Path) -> None:
    assert "hub_read_file" not in sync_manager._DEFAULT_AGENTS_MD_SNIPPET
    assert "hub_read" in sync_manager._DEFAULT_AGENTS_MD_SNIPPET

    instructions = server.mcp.instructions or ""
    for required in ("hub_read", "hub_search", "hub_exec", "hub_project", "hub_raw"):
        assert required in instructions
    for fn in (server.hub_read, server.hub_exec, server.hub_search, server.hub_project, server.hub_raw):
        doc = fn.__doc__ or ""
        assert "Prefer" in doc

    fake_home = tmp_path / "home"
    proj = _make_project(
        tmp_path / "proj",
        manifest_extra={
            "schema_version": 2,
            "preset": "balanced",
            "session_start_mode": "passive_brief",
            "role_policies": {"researcher": "default"},
        },
    )
    p_start = _run_hook(SESSION_START_HOOK, {"cwd": str(proj)}, fake_home=fake_home)
    assert p_start.returncode == 0, p_start.stderr
    ctx = json.loads(p_start.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "hub_read" in ctx
    assert "hub_search" in ctx
    assert "hub_exec" in ctx
    assert 'hub_project(action="arch"|"query")' in ctx


def test_codex_pre_cmd_warning_schema_and_marathon_cooldown(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = _make_project(
        tmp_path / "proj",
        tier="medium",
        manifest_extra={"compaction_mode": "legacy_hard_block"},
    )
    base_payload = {
        "tool_name": "shell",
        "tool_input": {"command": "echo ok"},
        "cwd": str(proj),
        "model": "gpt-6.3-astra",
        "session_id": "sess-cooldown-1",
    }

    # 1st warning emits top-level {"systemMessage": ...} without hookSpecificOutput
    p1 = _run_hook(
        PRE_CMD_HOOK,
        {**base_payload, "session_tokens": 70000},
        fake_home=fake_home,
    )
    assert p1.returncode == 0, p1.stderr
    d1 = json.loads(p1.stdout.strip())
    assert "hookSpecificOutput" not in d1
    assert "WARNING [marathon-quota-guard]" in d1["systemMessage"]
    assert (fake_home / ".agent-hub" / "logs" / "codex-warn-state.json").exists()

    # 2nd warning within cooldown and < +15,000 token jump is suppressed (empty stdout, allow)
    p2 = _run_hook(
        PRE_CMD_HOOK,
        {**base_payload, "session_tokens": 75000},
        fake_home=fake_home,
    )
    assert p2.returncode == 0, p2.stderr
    assert p2.stdout.strip() == ""

    # 3rd warning with >= +15,000 token jump re-emits
    p3 = _run_hook(
        PRE_CMD_HOOK,
        {**base_payload, "session_tokens": 85000},
        fake_home=fake_home,
    )
    assert p3.returncode == 0, p3.stderr
    d3 = json.loads(p3.stdout.strip())
    assert "hookSpecificOutput" not in d3
    assert "WARNING [marathon-quota-guard]" in d3["systemMessage"]

    # 4th warning immediately after re-emission is suppressed again
    p4 = _run_hook(
        PRE_CMD_HOOK,
        {**base_payload, "session_tokens": 86000},
        fake_home=fake_home,
    )
    assert p4.returncode == 0, p4.stderr
    assert p4.stdout.strip() == ""

    # Cooldown expiry (AGENT_HUB_WARN_COOLDOWN_SEC=1) re-emits after 1s
    time.sleep(1.1)
    p5 = _run_hook(
        PRE_CMD_HOOK,
        {**base_payload, "session_tokens": 86000},
        fake_home=fake_home,
        env_extra={"AGENT_HUB_WARN_COOLDOWN_SEC": "1"},
    )
    assert p5.returncode == 0, p5.stderr
    d5 = json.loads(p5.stdout.strip())
    assert "hookSpecificOutput" not in d5
    assert "WARNING [marathon-quota-guard]" in d5["systemMessage"]

    # AGENT_HUB_WARN_COOLDOWN_SEC=0 disables cooldown completely
    p6 = _run_hook(
        PRE_CMD_HOOK,
        {**base_payload, "session_tokens": 86000},
        fake_home=fake_home,
        env_extra={"AGENT_HUB_WARN_COOLDOWN_SEC": "0"},
    )
    assert p6.returncode == 0, p6.stderr
    d6 = json.loads(p6.stdout.strip())
    assert "hookSpecificOutput" not in d6
    assert "WARNING [marathon-quota-guard]" in d6["systemMessage"]
