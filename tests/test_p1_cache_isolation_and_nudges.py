"""P1 tests: hub_read cross-project cache isolation + MCP/anti-bloat soft nudges."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from agent_hub import cache_read, config, server

REPO_ROOT = Path(__file__).resolve().parent.parent
ANTIGRAVITY_HOOK = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"
CODEX_HOOK = REPO_ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"


def _make_manifest(root: Path, tier: str = "small") -> Path:
    hub_dir = root / ".agent-hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    manifest = hub_dir / "manifest.json"
    manifest.write_text(json.dumps({"tier": tier}), encoding="utf-8")
    return manifest


def _run_ag_hook(payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [sys.executable, str(ANTIGRAVITY_HOOK)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=True,
    )
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def _run_codex_hook(payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        ["node", str(CODEX_HOOK)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=True,
    )
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def test_resolve_project_root_markers(tmp_path: Path, monkeypatch) -> None:
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.chdir(host)

    # Repo with .agent-hub/manifest.json
    proj_hub = tmp_path / "proj-hub"
    _make_manifest(proj_hub)
    nested_hub = proj_hub / "src" / "pkg"
    nested_hub.mkdir(parents=True)
    f_hub = nested_hub / "a.py"
    f_hub.write_text("print(1)\n", encoding="utf-8")
    assert config.resolve_project_root(f_hub) == proj_hub.resolve()

    # Repo with .git only
    proj_git = tmp_path / "proj-git"
    (proj_git / ".git").mkdir(parents=True)
    nested_git = proj_git / "crates" / "app"
    nested_git.mkdir(parents=True)
    f_git = nested_git / "lib.rs"
    f_git.write_text("fn main() {}\n", encoding="utf-8")
    assert config.resolve_project_root(f_git) == proj_git.resolve()

    # Directory without markers falls back to cwd
    bare = tmp_path / "bare"
    bare.mkdir()
    f_bare = bare / "note.txt"
    f_bare.write_text("hello\n", encoding="utf-8")
    assert config.resolve_project_root(f_bare) == host.resolve()


def test_hub_read_isolates_read_cache_across_projects(tmp_path: Path, monkeypatch) -> None:
    hub_home = tmp_path / "hub-home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    host_dir = tmp_path / "planb-aziz"
    _make_manifest(host_dir)
    monkeypatch.chdir(host_dir)

    proj_a = tmp_path / "repo-alpha"
    _make_manifest(proj_a)
    file_a = proj_a / "src" / "main.py"
    file_a.parent.mkdir(parents=True)
    file_a.write_text("alpha = 1\n", encoding="utf-8")

    proj_b = tmp_path / "repo-beta"
    (proj_b / ".git").mkdir(parents=True)
    file_b = proj_b / "src" / "main.py"
    file_b.parent.mkdir(parents=True)
    file_b.write_text("beta = 2\n", encoding="utf-8")

    out_a = server.hub_read(str(file_a), session_id="s1", agent_id="a1", context_generation=0)
    out_b = server.hub_read(str(file_b), session_id="s1", agent_id="a1", context_generation=0)
    assert "alpha = 1" in out_a
    assert "beta = 2" in out_b

    db_path = config.get_cache_db_path()
    assert db_path.is_file()
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT session_id, norm_path FROM read_cache ORDER BY session_id").fetchall()
    finally:
        conn.close()

    assert len(rows) == 2
    key_a = config.normalize_path(proj_a) + "::s1::a1::0"
    key_b = config.normalize_path(proj_b) + "::s1::a1::0"
    host_key = config.normalize_path(host_dir) + "::s1::a1::0"
    keys = {row[0] for row in rows}
    assert keys == {key_a, key_b}
    assert host_key not in keys

    # Second read on file_a hits cache without colliding with file_b
    hit_a = server.hub_read(str(file_a), session_id="s1", agent_id="a1", context_generation=0)
    assert "[CACHE_HIT" in hit_a

    # Direct hub_read_file with project_root=None also isolates by target path
    out_a2 = cache_read.hub_read_file(file_a, session_id="s2")
    out_b2 = cache_read.hub_read_file(file_b, session_id="s2")
    assert "alpha = 1" in out_a2["text"]
    assert "beta = 2" in out_b2["text"]

    conn = sqlite3.connect(str(db_path))
    try:
        s2_keys = {
            row[0]
            for row in conn.execute(
                "SELECT session_id FROM read_cache WHERE session_id LIKE '%::s2::%'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert s2_keys == {
        config.normalize_path(proj_a) + "::s2::default::0",
        config.normalize_path(proj_b) + "::s2::default::0",
    }


def test_hub_search_and_exec_use_resolved_project_root(tmp_path: Path, monkeypatch) -> None:
    hub_home = tmp_path / "hub-home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    host_dir = tmp_path / "host"
    _make_manifest(host_dir)
    monkeypatch.chdir(host_dir)

    proj = tmp_path / "other-proj"
    _make_manifest(proj)
    src = proj / "src" / "hello.py"
    src.parent.mkdir(parents=True)
    src.write_text("NEEDLE_TOKEN = 42\n", encoding="utf-8")

    search_out = server.hub_search("NEEDLE_TOKEN", path=str(proj))
    assert "NEEDLE_TOKEN" in search_out

    exec_out = server.hub_exec(f'"{sys.executable}" -c "print(123)"', cwd=str(proj))
    assert "123" in exec_out

    telemetry_path = hub_home / "logs" / "telemetry.jsonl"
    if telemetry_path.is_file():
        lines = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        roots = {line.get("tool"): line.get("project_root") for line in lines}
        assert Path(roots["hub_search"]).resolve() == proj.resolve()
        assert Path(roots["hub_exec"]).resolve() == proj.resolve()


def test_antigravity_prefer_hub_exec_soft_nudge(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    env = dict(os.environ)
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["ANTIGRAVITY_BRAIN_DIR"] = str(tmp_path / "empty-brain")
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
    env.pop("PARTISPANYA_DISABLED", None)

    managed = tmp_path / "managed"
    _make_manifest(managed)

    for cmd in ("cargo test", "pytest tests/", "python -m unittest", "npm test"):
        res = _run_ag_hook(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "cwd": str(managed),
                "model": "helium",
            },
            env,
        )
        assert res["decision"] == "allow"
        assert "hub_exec" in res.get("reason", "")

    # Non-noisy command has no nudge
    clean = _run_ag_hook(
        {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            "cwd": str(managed),
            "model": "helium",
        },
        env,
    )
    assert clean == {"decision": "allow"}

    # Outside Partispanya-managed repo -> no nudge
    unmanaged = tmp_path / "unmanaged"
    unmanaged.mkdir()
    outside = _run_ag_hook(
        {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest tests/"}},
            "cwd": str(unmanaged),
            "model": "helium",
        },
        env,
    )
    assert outside == {"decision": "allow"}


def test_codex_prefer_hub_exec_and_subagent_anti_bloat_nudges(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    env = dict(os.environ)
    env["AGENT_HUB_HOME"] = str(hub_home)
    env.pop("PARTISPANYA_DISABLED", None)

    managed = tmp_path / "managed-codex"
    _make_manifest(managed)

    # 1. Noisy test command -> non-blocking allow + hub_exec reason
    for cmd in ("cargo test", "pytest -q", "python -m unittest", "npm test"):
        res = _run_codex_hook(
            {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "cwd": str(managed),
                "model": "gpt-6-luna",
                "session_id": "sess-nudge",
            },
            env,
        )
        hso = res["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "hub_exec" in hso["permissionDecisionReason"]

    # 2. wait_agent polling spam: 1st call silent, 2nd call soft warning
    w1 = _run_codex_hook(
        {
            "tool_name": "wait_agent",
            "tool_input": {"ids": ["w1"]},
            "cwd": str(managed),
            "session_id": "sess-wait",
        },
        env,
    )
    assert w1 == {}

    w2 = _run_codex_hook(
        {
            "tool_name": "wait_agent",
            "tool_input": {"ids": ["w1"]},
            "cwd": str(managed),
            "session_id": "sess-wait",
        },
        env,
    )
    assert w2["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "wait_agent" in w2["hookSpecificOutput"]["permissionDecisionReason"]

    # 3. send_message reuse >2x on same subagent -> soft warning on 3rd call
    for _ in range(2):
        sm = _run_codex_hook(
            {
                "tool_name": "send_message",
                "tool_input": {"recipient": "worker-alpha", "message": "continue"},
                "cwd": str(managed),
                "session_id": "sess-reuse",
            },
            env,
        )
        assert sm == {}

    sm3 = _run_codex_hook(
        {
            "tool_name": "send_message",
            "tool_input": {"recipient": "worker-alpha", "message": "one more"},
            "cwd": str(managed),
            "session_id": "sess-reuse",
        },
        env,
    )
    assert sm3["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "worker-alpha" in sm3["hookSpecificOutput"]["permissionDecisionReason"]
    assert "3x > 2" in sm3["hookSpecificOutput"]["permissionDecisionReason"]
    assert "stateless worker" in sm3["hookSpecificOutput"]["permissionDecisionReason"]

    # Different recipient in same session does NOT trigger warning
    sm_other = _run_codex_hook(
        {
            "tool_name": "send_message",
            "tool_input": {"recipient": "worker-beta", "message": "hi"},
            "cwd": str(managed),
            "session_id": "sess-reuse",
        },
        env,
    )
    assert sm_other == {}


def test_antigravity_send_message_reuse_soft_warning(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub-home"
    env = dict(os.environ)
    env["AGENT_HUB_HOME"] = str(hub_home)
    env["ANTIGRAVITY_BRAIN_DIR"] = str(tmp_path / "empty-brain")
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
    env.pop("PARTISPANYA_DISABLED", None)

    managed = tmp_path / "managed-ag"
    _make_manifest(managed)

    # First 2 calls to the same recipient are silent allow
    for _ in range(2):
        res = _run_ag_hook(
            {
                "toolCall": {
                    "name": "send_message",
                    "args": {"Recipient": "worker-alpha", "Message": "continue"},
                },
                "cwd": str(managed),
                "conversationId": "conv-1",
            },
            env,
        )
        assert res == {"decision": "allow"}

    # 3rd call triggers soft warning (allow + reason)
    res3 = _run_ag_hook(
        {
            "toolCall": {
                "name": "send_message",
                "args": {"Recipient": "worker-alpha", "Message": "one more"},
            },
            "cwd": str(managed),
            "conversationId": "conv-1",
        },
        env,
    )
    assert res3["decision"] == "allow"
    assert "worker-alpha" in res3.get("reason", "")
    assert "3x > 2" in res3.get("reason", "")
    assert "stateless worker" in res3.get("reason", "")

    # Different recipient in same session does not warn
    res_other = _run_ag_hook(
        {
            "toolCall": {
                "name": "send_message",
                "args": {"Recipient": "worker-beta", "Message": "hi"},
            },
            "cwd": str(managed),
            "conversationId": "conv-1",
        },
        env,
    )
    assert res_other == {"decision": "allow"}

    # Same recipient in a different session does not warn
    res_new_sess = _run_ag_hook(
        {
            "toolCall": {
                "name": "send_message",
                "args": {"Recipient": "worker-alpha", "Message": "fresh"},
            },
            "cwd": str(managed),
            "conversationId": "conv-2",
        },
        env,
    )
    assert res_new_sess == {"decision": "allow"}

    state_file = hub_home / "logs" / "antigravity-subagent-guard.json"
    assert state_file.is_file()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["conv-1"]["send_counts"] == {"worker-alpha": 3, "worker-beta": 1}
    assert state["conv-2"]["send_counts"] == {"worker-alpha": 1}


def test_hub_read_ranged_cache_hit_isolation_and_truncation(tmp_path: Path, monkeypatch) -> None:
    from agent_hub.raw_store import read_raw

    hub_home = tmp_path / "hub-home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    proj = tmp_path / "ranged-proj"
    _make_manifest(proj, tier="small")  # read_max_lines = 120
    target = proj / "big.py"
    target.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 201)), encoding="utf-8")

    # 1. Same file + same (start_line, end_line) read 2x -> 2nd returns CACHE_HIT with valid ref_id
    r1 = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert r1["cache_hit"] is False
    assert "line_1 = 1" in r1["text"]
    assert "line_20 = 20" in r1["text"]
    assert "line_21" not in r1["text"]

    r2 = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert r2["cache_hit"] is True
    assert "[CACHE_HIT" in r2["text"]
    assert r2["ref_id"] is not None
    raw = read_raw(r2["ref_id"], start_line=1, end_line=30)
    assert raw["found"] is True
    assert "line_1 = 1" in raw["text"]

    # 2. Different range (21..40) and full read do NOT collide with 1..20
    r_other = cache_read.hub_read_file(
        target, start_line=21, end_line=40, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert r_other["cache_hit"] is False
    assert "line_21 = 21" in r_other["text"]
    assert "line_40 = 40" in r_other["text"]

    r_other_hit = cache_read.hub_read_file(
        target, start_line=21, end_line=40, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert r_other_hit["cache_hit"] is True

    # 3. agent_id and context_generation isolation on ranged reads
    r_diff_agent = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", project_root=proj, agent_id="a2", context_generation=0
    )
    assert r_diff_agent["cache_hit"] is False

    r_diff_gen = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=1
    )
    assert r_diff_gen["cache_hit"] is False

    # 4. force_full=True bypasses CACHE_HIT even when unchanged
    r_forced = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", force_full=True, project_root=proj, agent_id="a1", context_generation=0
    )
    assert r_forced["cache_hit"] is False
    assert "line_1 = 1" in r_forced["text"]

    # 5. Truncated ranged read (> max_lines) must NEVER return CACHE_HIT
    t1 = cache_read.hub_read_file(
        target, start_line=1, end_line=150, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert t1["cache_hit"] is False
    assert "[TRUNCATED:" in t1["text"]

    t2 = cache_read.hub_read_file(
        target, start_line=1, end_line=150, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert t2["cache_hit"] is False
    assert "[CACHE_HIT" not in t2["text"]
    assert "[TRUNCATED:" in t2["text"]

    # A forced full range read must not turn the next capped read into a CACHE_HIT.
    forced_long = cache_read.hub_read_file(
        target, start_line=1, end_line=150, session_id="s-force-long", force_full=True,
        project_root=proj, agent_id="a1", context_generation=0,
    )
    assert forced_long["cache_hit"] is False
    assert "line_150 = 150" in forced_long["text"]

    capped_after_force = cache_read.hub_read_file(
        target, start_line=1, end_line=150, session_id="s-force-long",
        project_root=proj, agent_id="a1", context_generation=0,
    )
    assert capped_after_force["cache_hit"] is False
    assert capped_after_force["text"].count("\n") == 120
    assert "[CACHE_HIT" not in capped_after_force["text"]
    assert "[TRUNCATED:" in capped_after_force["text"]

    # 6. File change invalidates ranged cache and returns fresh content
    target.write_text(
        "\n".join(f"updated_{i} = {i}" for i in range(1, 201)),
        encoding="utf-8",
    )
    r_changed = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert r_changed["cache_hit"] is False
    assert "updated_1 = 1" in r_changed["text"]
    assert "updated_20 = 20" in r_changed["text"]

    r_changed_hit = cache_read.hub_read_file(
        target, start_line=1, end_line=20, session_id="s-rng", project_root=proj, agent_id="a1", context_generation=0
    )
    assert r_changed_hit["cache_hit"] is True

