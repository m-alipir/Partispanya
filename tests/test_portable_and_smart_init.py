from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_PRE_CMD = REPO_ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"
AG_TOKEN_GUARD = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"


def _make_env(fake_home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PARTISPANYA_DISABLED", None)
    env.pop("AGENT_HUB_ACTIVE_MODEL", None)
    env.pop("CODEX_MODEL", None)
    env.pop("AGENT_HUB_SESSION_TOKENS", None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    if extra:
        env.update(extra)
    return env


def _write_global_config(fake_home: Path, cfg: dict) -> None:
    hub = fake_home / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "global.json").write_text(json.dumps(cfg), encoding="utf-8")


def _run_codex(payload: dict, fake_home: Path, extra_env: dict[str, str] | None = None) -> dict:
    proc = subprocess.run(
        ["node", str(CODEX_PRE_CMD)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=_make_env(fake_home, extra_env),
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def _run_ag(payload: dict, fake_home: Path, extra_env: dict[str, str] | None = None) -> dict:
    proc = subprocess.run(
        [sys.executable, str(AG_TOKEN_GUARD)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=_make_env(fake_home, extra_env),
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def _codex_denied(out: dict) -> tuple[bool, str]:
    hso = out.get("hookSpecificOutput") or {}
    if hso.get("permissionDecision") == "deny":
        return True, str(hso.get("permissionDecisionReason") or "")
    return False, ""


# ---------------------------------------------------------------------------
# 1. Portable / projectless fallback mode (Codex)
# ---------------------------------------------------------------------------


def test_codex_portable_mode_universal_guards_and_no_strict_locks(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = tmp_path / "unmanaged-codex"
    proj.mkdir()

    # Universal guards active: unbounded rg, sleep, self-modification-lock
    for cmd in (
        "rg foo .",
        "Start-Sleep -Seconds 2",
        "echo bad > .agent-hub/manifest.json",
    ):
        out = _run_codex(
            {"tool_name": "shell", "tool_input": {"command": cmd}, "cwd": str(proj)},
            fake_home,
        )
        denied, _ = _codex_denied(out)
        assert denied, f"Expected deny for portable cmd: {cmd}, got {out}"

    # Unbounded large file read (>16KB) denied
    big_file = proj / "big.txt"
    big_file.write_text("x" * 20000, encoding="utf-8")
    out_read = _run_codex(
        {"tool_name": "shell", "tool_input": {"command": f'Get-Content "{big_file}"'}, "cwd": str(proj)},
        fake_home,
    )
    assert _codex_denied(out_read)[0]

    # Binary media download to stdout denied
    out_dl = _run_codex(
        {
            "tool_name": "shell",
            "tool_input": {"command": "curl https://example.com/video.mp4"},
            "cwd": str(proj),
        },
        fake_home,
    )
    assert _codex_denied(out_dl)[0]

    # spawn_agent-guard warns in portable mode (when fork guard is satisfied)
    out_spawn = _run_codex(
        {
            "tool_name": "spawn_agent",
            "tool_input": {"agent_type": "worker", "fork_turns": "none"},
            "cwd": str(proj),
            "session_id": "s-spawn",
        },
        fake_home,
    )
    assert not _codex_denied(out_spawn)[0]
    assert "spawn-agent-guard" in out_spawn.get("systemMessage", "")

    # Orchestrator lock is SKIPPED in portable mode
    out_edit = _run_codex(
        {
            "tool_name": "apply_patch",
            "tool_input": {"file_path": str(proj / "app.py")},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_id": "s-orch",
        },
        fake_home,
    )
    assert not _codex_denied(out_edit)[0]

    # Marathon quota hard limit is warn-only (NOT blocked) in portable mode
    out_quota = _run_codex(
        {
            "tool_name": "shell",
            "tool_input": {"command": "git status"},
            "cwd": str(proj),
            "model": "gpt-6.3-astra",
            "session_tokens": 500000,
            "session_id": "s-quota",
        },
        fake_home,
    )
    assert not _codex_denied(out_quota)[0]
    assert "marathon-quota-guard" in out_quota.get("systemMessage", "")

    # project_only disables portable guards completely
    _write_global_config(fake_home, {"install_mode": "project_only"})
    out_off = _run_codex(
        {"tool_name": "shell", "tool_input": {"command": "rg foo ."}, "cwd": str(proj)},
        fake_home,
    )
    assert out_off == {}


# ---------------------------------------------------------------------------
# 2. Portable / projectless fallback mode (Antigravity)
# ---------------------------------------------------------------------------


def test_ag_portable_mode_universal_guards_and_no_orchestrator_lock(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = tmp_path / "unmanaged-ag"
    proj.mkdir()

    # Universal guards active: unbounded rg, sleep, self-modification-lock
    for cmd in (
        "rg foo .",
        "Start-Sleep -Seconds 2",
        "echo bad > AGENTS.md",
    ):
        out = _run_ag(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "cwd": str(proj),
                "model": "helium",
            },
            fake_home,
        )
        assert out["decision"] == "deny", f"Expected deny for AG cmd: {cmd}, got {out}"

    # Large read_file gets overwrite cap in portable mode
    big_file = proj / "big.txt"
    big_file.write_text("line\n" * 5000, encoding="utf-8")
    out_read = _run_ag(
        {
            "toolCall": {"name": "read_file", "args": {"Path": str(big_file)}},
            "cwd": str(proj),
            "model": "helium",
        },
        fake_home,
    )
    assert out_read["decision"] == "allow"
    assert "overwrite" in out_read

    # Orchestrator lock is OFF in unmanaged dirs
    out_edit = _run_ag(
        {
            "toolCall": {"name": "write_file", "args": {"Path": str(proj / "app.py")}},
            "cwd": str(proj),
            "model": "carbon",
            "session_id": "ag-orch",
        },
        fake_home,
    )
    assert out_edit["decision"] == "allow"

    # Marathon quota hard limit is warn-only in portable mode
    out_quota = _run_ag(
        {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            "cwd": str(proj),
            "model": "carbon",
            "session_tokens": 500000,
        },
        fake_home,
    )
    assert out_quota["decision"] == "allow"
    assert "marathon-quota-guard" in out_quota.get("reason", "")

    # project_only skips guards in unmanaged dirs
    _write_global_config(fake_home, {"install_mode": "project_only"})
    out_off = _run_ag(
        {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rg foo ."}},
            "cwd": str(proj),
            "model": "helium",
        },
        fake_home,
    )
    assert out_off == {"decision": "allow"}


# ---------------------------------------------------------------------------
# 3. Smart coding-start init nudge (Codex & Antigravity)
# ---------------------------------------------------------------------------


def test_codex_smart_init_nudge_once_and_exclusions(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = tmp_path / "new-app"
    proj.mkdir()
    (proj / "main.py").write_text("print('hi')\n", encoding="utf-8")

    # First edit emits nudge once, never creates .agent-hub/
    first = _run_codex(
        {
            "tool_name": "write_file",
            "tool_input": {"file_path": str(proj / "main.py")},
            "cwd": str(proj),
            "session_id": "sess-1",
        },
        fake_home,
    )
    assert not _codex_denied(first)[0]
    msg = first.get("systemMessage", "")
    assert "hub init --local-only --preset economy" in msg
    assert "hub ignore" in msg
    assert not (proj / ".agent-hub").exists()

    # Second edit in same folder/session does NOT re-emit
    second = _run_codex(
        {
            "tool_name": "edit_file",
            "tool_input": {"file_path": str(proj / "main.py")},
            "cwd": str(proj),
            "session_id": "sess-1",
        },
        fake_home,
    )
    assert "hub init" not in second.get("systemMessage", "")

    # Exclusions: Home, Desktop, Downloads, Documents root, Temp, ignored_projects, prompt_uninitialized=false
    desktop = fake_home / "Desktop"
    downloads = fake_home / "Downloads"
    documents = fake_home / "Documents"
    for d in (fake_home, desktop, downloads, documents, Path(tempfile.gettempdir())):
        d.mkdir(parents=True, exist_ok=True)
        out = _run_codex(
            {
                "tool_name": "apply_patch",
                "tool_input": {"file_path": str(d / "x.txt")},
                "cwd": str(d),
                "session_id": "sess-excl",
            },
            fake_home,
        )
        assert "hub init" not in out.get("systemMessage", ""), f"Should skip {d}"

    ignored = tmp_path / "ignored-proj"
    ignored.mkdir()
    _write_global_config(
        fake_home,
        {"install_mode": "global_prompt", "prompt_uninitialized": True, "ignored_projects": [str(ignored)]},
    )
    out_ign = _run_codex(
        {
            "tool_name": "write_file",
            "tool_input": {"file_path": str(ignored / "a.py")},
            "cwd": str(ignored),
            "session_id": "sess-ign",
        },
        fake_home,
    )
    assert "hub init" not in out_ign.get("systemMessage", "")

    other = tmp_path / "other-proj"
    other.mkdir()
    _write_global_config(fake_home, {"install_mode": "global_prompt", "prompt_uninitialized": False})
    out_no_prompt = _run_codex(
        {
            "tool_name": "write_file",
            "tool_input": {"file_path": str(other / "a.py")},
            "cwd": str(other),
            "session_id": "sess-np",
        },
        fake_home,
    )
    assert "hub init" not in out_no_prompt.get("systemMessage", "")


def test_ag_smart_init_nudge_once_and_exclusions(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    proj = tmp_path / "ag-new-app"
    proj.mkdir()

    first = _run_ag(
        {
            "toolCall": {"name": "write_file", "args": {"Path": str(proj / "app.py")}},
            "cwd": str(proj),
            "model": "helium",
            "session_id": "ag-s1",
        },
        fake_home,
    )
    assert first["decision"] == "allow"
    assert "hub init --local-only --preset economy" in first.get("reason", "")
    assert "hub ignore" in first.get("reason", "")
    assert not (proj / ".agent-hub").exists()

    second = _run_ag(
        {
            "toolCall": {"name": "edit_file", "args": {"Path": str(proj / "app.py")}},
            "cwd": str(proj),
            "model": "helium",
            "session_id": "ag-s1",
        },
        fake_home,
    )
    assert "hub init" not in second.get("reason", "")

    # Ignored project skips nudge
    ignored = tmp_path / "ag-ignored"
    ignored.mkdir()
    _write_global_config(
        fake_home,
        {"install_mode": "global_prompt", "prompt_uninitialized": True, "ignored_projects": [str(ignored)]},
    )
    out_ign = _run_ag(
        {
            "toolCall": {"name": "write_file", "args": {"Path": str(ignored / "a.py")}},
            "cwd": str(ignored),
            "model": "helium",
            "session_id": "ag-ign",
        },
        fake_home,
    )
    assert "hub init" not in out_ign.get("reason", "")
