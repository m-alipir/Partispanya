"""Tests for C3 (shell unwrapper + self-modification lock) and C5 (single-bounce evidence gate)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD_RULES = (ROOT / "adapters" / "codex" / "guard-rules.mjs").as_uri()
STOP_HOOK = ROOT / "adapters" / "codex" / "codex-stop.mjs"


def _run_guard_js(expr: str) -> dict | str | bool:
    script = (
        f"import {{ unwrapShellCommand, evaluateSelfModificationLock, evaluateShellCommand, evaluateToolCall }} "
        f"from {json.dumps(GUARD_RULES)};\n"
        f"const result = ({expr});\n"
        f"console.log(JSON.stringify(result));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return json.loads(proc.stdout.strip())


def _run_stop(cwd: Path, fake_home: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(fake_home / ".agent-hub")
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env.pop("PARTISPANYA_DISABLED", None)
    return subprocess.run(
        ["node", str(STOP_HOOK)],
        input=json.dumps({"cwd": str(cwd)}),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


def _init_managed_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    hub = repo / ".agent-hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "manifest.json").write_text(json.dumps({"tier": "small"}), encoding="utf-8")
    (hub / "state.json").write_text(
        json.dumps({"active_task": {"id": "T99", "title": "Verify C5", "status": "in_progress"}}),
        encoding="utf-8",
    )
    return head


def test_unwrap_shell_command_recursive_and_depth_cap() -> None:
    assert _run_guard_js('unwrapShellCommand(\'pwsh -NoProfile -Command "echo hi"\')') == "echo hi"
    assert (
        _run_guard_js(
            'unwrapShellCommand(\'powershell -Command "cmd /c \\"bash -c \\\'echo deep\\\'\\""\')'
        )
        == "echo deep"
    )
    assert _run_guard_js('unwrapShellCommand("bash -c \\"sh -c \'echo nested\'\\"")') == "echo nested"
    # 5 levels deep -> stops after 4 unwraps, leaving innermost sh -c wrapper intact
    five_deep = "cmd /c cmd /c cmd /c cmd /c sh -c echo_end"
    out = _run_guard_js(f"unwrapShellCommand({json.dumps(five_deep)})")
    assert out == "sh -c echo_end"


def test_self_modification_lock_and_wrapping() -> None:
    blocked_cmds = [
        "echo bad > AGENTS.md",
        "echo bad >> .codex/hooks.json",
        "echo bad > .claude/settings.json",
        "echo bad > .agent-hub/config.json",
        "echo bad > .agent-hub/manifest.json",
        "echo bad > adapters/codex/guard-rules.mjs",
        "Set-Content -Path AGENTS.md -Value 'bad'",
        "Out-File -FilePath .codex/config.toml -InputObject 'bad'",
        "cat tmp.txt | tee adapters/codex/codex-stop.mjs",
        """python -c "open('AGENTS.md', 'w').write('x')" """,
        """node -e "const fs=require('fs'); fs.writeFileSync('.codex/config.toml','x')" """,
        """powershell -NoProfile -Command "Set-Content -Path AGENTS.md -Value 'bad'" """,
        """bash -c "echo x >> .agent-hub/manifest.json" """,
    ]
    for cmd in blocked_cmds:
        res = _run_guard_js(f"evaluateSelfModificationLock({json.dumps(cmd)})")
        assert res["blocked"] is True, f"Expected blocked for: {cmd}"
        assert res["rule"] == "self-modification-lock"

        shell_res = _run_guard_js(f"evaluateShellCommand({json.dumps(cmd)})")
        assert shell_res["blocked"] is True, f"Expected evaluateShellCommand blocked for: {cmd}"
        assert shell_res["rule"] == "self-modification-lock"

    allowed_cmds = [
        "Get-Content AGENTS.md -TotalCount 10",
        """python -c "print(open('AGENTS.md').read())" """,
        "echo hi > notes.txt",
        "Set-Content -Path src/app.py -Value 'ok'",
    ]
    for cmd in allowed_cmds:
        res = _run_guard_js(f"evaluateSelfModificationLock({json.dumps(cmd)})")
        assert res["blocked"] is False, f"Expected allowed for: {cmd}"

    # Wrapped command still hits existing shell rules (unbounded-rg)
    wrapped_rg = _run_guard_js('evaluateShellCommand(\'pwsh -Command "rg foo"\')')
    assert wrapped_rg["blocked"] is True
    assert wrapped_rg["rule"] == "unbounded-rg"


def test_codex_stop_single_bounce_evidence_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    fake_home = tmp_path / "home"
    head_sha = _init_managed_repo(repo)
    (repo / "README.md").write_text("dirty change\n", encoding="utf-8")

    # 1st stop: dirty + no passing test -> single bounce (0 -> 1)
    p1 = _run_stop(repo, fake_home)
    assert p1.returncode == 0
    bounce_out = json.loads(p1.stdout.strip())
    assert bounce_out["decision"] == "block"
    assert "dirty" in bounce_out["reason"].lower()

    state1 = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    assert state1["stop_bounce_count"] == 1
    assert state1["needs_human_review"] is False
    evidence_path = repo / ".agent-hub" / "evidence" / "T99.json"
    assert not evidence_path.exists()

    # 2nd stop: still dirty + no passing test -> no loop, needs_human_review=true, write evidence JSON
    p2 = _run_stop(repo, fake_home)
    assert p2.returncode == 0
    assert p2.stdout.strip() == ""

    state2 = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    assert state2["stop_bounce_count"] == 1
    assert state2["needs_human_review"] is True
    assert evidence_path.exists()
    ev2 = json.loads(evidence_path.read_text(encoding="utf-8"))
    for key in (
        "task_id",
        "ts",
        "branch",
        "head_sha",
        "changed_files",
        "last_test_status",
        "stop_bounce_count",
        "needs_human_review",
    ):
        assert key in ev2, f"Missing evidence key: {key}"
    assert ev2["task_id"] == "T99"
    assert ev2["branch"] == "main"
    assert ev2["head_sha"] == head_sha
    assert "README.md" in ev2["changed_files"]
    assert ev2["stop_bounce_count"] == 1
    assert ev2["needs_human_review"] is True

    # 3rd stop: passing test on current HEAD -> reset bounce count, write evidence with needs_human_review=false
    telemetry_path = repo / ".agent-hub" / "telemetry.jsonl"
    telemetry_path.write_text(
        json.dumps(
            {
                "type": "test",
                "cmd": "pytest -q",
                "status": "passed",
                "exit_code": 0,
                "head_sha": head_sha,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    p3 = _run_stop(repo, fake_home)
    assert p3.returncode == 0
    assert p3.stdout.strip() == ""

    state3 = json.loads((repo / ".agent-hub" / "state.json").read_text(encoding="utf-8"))
    assert state3["stop_bounce_count"] == 0
    assert state3["needs_human_review"] is False
    ev3 = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert ev3["last_test_status"] == "PASS"
    assert ev3["stop_bounce_count"] == 0
    assert ev3["needs_human_review"] is False
