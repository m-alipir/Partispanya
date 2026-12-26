"""P1.2 tests: doctor probes, ccusage read-only fetch, sync safe defaults, graphify health, CLI presets."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_hub import doctor, project_graph, sync_manager


# ---------------------------------------------------------------------------
# doctor.py
# ---------------------------------------------------------------------------

def test_run_doctor_probes_all_binaries_and_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-6-luna"\n', encoding="utf-8")

    claude_dir = tmp_path / "claude_cfg"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text("{}", encoding="utf-8")

    opencode_dir = tmp_path / "opencode_cfg"
    opencode_dir.mkdir()

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(opencode_dir))
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))

    fake_paths = {
        "rg": "/usr/bin/rg",
        "rtk": "/usr/bin/rtk",
        "graphify": None,
        "npx": "/usr/bin/npx",
        "ccusage": None,
        "gh": "/usr/bin/gh",
        "node": "/usr/bin/node",
        "git": "/usr/bin/git",
    }
    monkeypatch.setattr(doctor.shutil, "which", lambda name: fake_paths.get(name))

    def fake_run(cmd, **_kwargs):
        exe = Path(cmd[0]).name
        if exe == "rtk" and "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="rtk 0.9.1 (oss)\n", stderr="")
        if exe == "rtk" and "--help" in cmd:
            return SimpleNamespace(returncode=0, stdout="rtk token killer CLI\n", stderr="")
        if exe == "gh":
            return SimpleNamespace(returncode=1, stdout="", stderr="error")
        return SimpleNamespace(returncode=0, stdout=f"{exe} 1.2.3\n", stderr="")

    monkeypatch.setattr(doctor.subprocess, "run", fake_run)

    report = doctor.run_doctor(project_root=tmp_path)

    for bname in ("rg", "rtk", "graphify", "npx", "ccusage", "gh", "node", "git"):
        entry = report["binaries"][bname]
        assert entry["status"] in {"AVAILABLE", "DEGRADED", "UNAVAILABLE"}
        assert {"status", "path", "version", "hint"} <= set(entry.keys())

    assert report["binaries"]["rg"]["status"] == "AVAILABLE"
    assert report["binaries"]["rtk"]["status"] == "AVAILABLE"
    assert report["binaries"]["rtk"]["variant"] == "oss"
    assert report["binaries"]["gh"]["status"] == "DEGRADED"
    assert report["binaries"]["graphify"]["status"] == "UNAVAILABLE"
    assert report["binaries"]["ccusage"]["status"] == "UNAVAILABLE"

    assert report["agents"]["codex"]["status"] == "AVAILABLE"
    assert report["agents"]["codex"]["path"] == str(codex_home)
    assert report["agents"]["codex"]["env_override"] is True
    assert report["agents"]["claude"]["status"] == "AVAILABLE"
    assert report["agents"]["claude"]["path"] == str(claude_dir)
    assert report["agents"]["claude"]["env_override"] is True
    assert report["agents"]["opencode"]["status"] == "DEGRADED"
    assert "antigravity" in report["agents"]
    assert report["summary"]["available"] >= 1


def test_doctor_rtk_proxy_detected_as_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/rtk" if name == "rtk" else None)
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda cmd, **_kw: SimpleNamespace(returncode=0, stdout="rtk-proxy 2.0.0\n", stderr=""),
    )
    info = doctor._probe_binary("rtk")
    assert info["variant"] == "proxy"
    assert info["status"] == "DEGRADED"
    assert "proxy" in info["hint"].lower()


def test_fetch_ccusage_daily_unavailable_and_available(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def should_not_run(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("subprocess should not run when ccusage is missing")

    monkeypatch.setattr(doctor.shutil, "which", lambda _name: None)
    monkeypatch.setattr(doctor.subprocess, "run", should_not_run)
    missing = doctor.fetch_ccusage_daily(timeout_sec=5)
    assert missing["status"] == "UNAVAILABLE"
    assert missing["data"] is None
    assert called is False

    sample = {"daily": [{"date": "2026-12-26", "totalTokens": 1234}]}
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: "/usr/bin/ccusage")
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda cmd, **_kw: SimpleNamespace(returncode=0, stdout=json.dumps(sample), stderr=""),
    )
    ok = doctor.fetch_ccusage_daily(timeout_sec=15)
    assert ok["status"] == "AVAILABLE"
    assert ok["data"] == sample
    assert ok["source"] == "ccusage_daily_readonly"

    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda cmd, **_kw: SimpleNamespace(returncode=0, stdout="not-json", stderr=""),
    )
    bad = doctor.fetch_ccusage_daily(timeout_sec=15)
    assert bad["status"] == "DEGRADED"
    assert bad["data"] is None


# ---------------------------------------------------------------------------
# sync_manager.py
# ---------------------------------------------------------------------------

def test_sync_targets_default_honors_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / "custom_codex"
    claude_dir = tmp_path / "custom_claude"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    targets = sync_manager.SyncTargets.default()
    assert targets.codex_dir == codex_home
    assert targets.claude_dir == claude_dir


def test_sync_safe_default_and_optimized_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub_home = tmp_path / "hub_home"
    codex_dir = tmp_path / "codex"
    ag_dir = tmp_path / "ag"
    oc_dir = tmp_path / "oc"
    for d in (codex_dir, ag_dir, oc_dir):
        d.mkdir()

    orig_toml = 'model = "gpt-6.3-astra"\n\n[plugins."pdf"]\nenabled = true\n'
    (codex_dir / "config.toml").write_text(orig_toml, encoding="utf-8")
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    targets = sync_manager.SyncTargets(codex_dir=codex_dir, antigravity_dir=ag_dir, opencode_dir=oc_dir)

    # Default profile must be "safe": no model downgrade, no plugin disabling
    prev = sync_manager.preview_sync(targets=targets, include_agents=["codex"])
    assert prev["profile"] == "safe"
    toml_entry = next(f for f in prev["files"] if f["path"].endswith("config.toml"))
    assert "gpt-6.3-astra" in toml_entry["diff"] or "gpt-6-luna" not in toml_entry["diff"]
    assert "enabled = false" not in toml_entry["diff"]

    # Explicit optimized with gates off keeps model and plugins intact
    off_toml = sync_manager._update_codex_toml(
        orig_toml,
        profile="optimized",
        python_executable=sys.executable,
        allow_model_downgrade=False,
        allow_plugin_disable=False,
    )
    assert 'model = "gpt-6.3-astra"' in off_toml
    assert "enabled = true" in off_toml
    assert "agent-hub optimized plugins" not in off_toml

    # Explicit optimized with gates on applies model downgrade and disables plugins
    on_toml = sync_manager._update_codex_toml(
        orig_toml,
        profile="optimized",
        python_executable=sys.executable,
        allow_model_downgrade=True,
        allow_plugin_disable=True,
    )
    assert 'model = "gpt-6-luna"' in on_toml
    assert "enabled = false" in on_toml


# ---------------------------------------------------------------------------
# project_graph.py
# ---------------------------------------------------------------------------

def test_check_graphify_health_states_and_stderr_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Missing graph.json
    missing = project_graph.check_graphify_health(tmp_path)
    assert missing["status"] == "UNAVAILABLE"
    assert missing["has_graph"] is False
    assert missing["stale"] is True

    # 2) Valid fresh graph.json using "edges"
    g_dir = tmp_path / "graphify-out"
    g_dir.mkdir()
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src_file = src_dir / "mod.py"
    src_file.write_text("x = 1\n", encoding="utf-8")
    old_ts = time.time() - 120
    os.utime(src_file, (old_ts, old_ts))

    graph_path = g_dir / "graph.json"
    graph_path.write_text(
        json.dumps({"nodes": [{"id": "a"}, {"id": "b"}], "edges": [{"source": "a", "target": "b"}]}),
        encoding="utf-8",
    )
    fresh = project_graph.check_graphify_health(tmp_path)
    assert fresh["status"] == "AVAILABLE"
    assert fresh["node_count"] == 2
    assert fresh["edge_count"] == 1
    assert fresh["stale"] is False

    # 3) Newer src/ file marks graph stale
    new_ts = time.time() + 120
    os.utime(src_file, (new_ts, new_ts))
    stale = project_graph.check_graphify_health(tmp_path)
    assert stale["status"] == "DEGRADED"
    assert stale["stale"] is True
    assert stale["newest_src_file"] is not None

    # 4) Unreadable graph.json -> DEGRADED
    graph_path.write_text("{corrupt", encoding="utf-8")
    bad = project_graph.check_graphify_health(tmp_path)
    assert bad["status"] == "DEGRADED"
    assert bad["error"] == "unreadable graph.json"

    # 5) Benign stderr warning filtered out
    assert project_graph._filter_graphify_stderr("Warning: skill dir exists but SKILL.md is missing\n") == ""
    monkeypatch.setattr(project_graph.shutil, "which", lambda name: "/usr/bin/graphify" if name == "graphify" else None)
    monkeypatch.setattr(
        project_graph.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Warning: skill dir exists but SKILL.md is missing\n",
        ),
    )
    res = project_graph.refresh_graphify(tmp_path)
    assert "SKILL.md is missing" not in (res["error"] or "")


# ---------------------------------------------------------------------------
# cli.py
# ---------------------------------------------------------------------------

def test_cli_doctor_and_presets(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["AGENT_HUB_HOME"] = str(tmp_path / "hub_home")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["AGENT_HUB_DISABLE_ONNX"] = "1"

    doc_proc = subprocess.run(
        [sys.executable, "-m", "agent_hub.cli", "doctor", "--root", str(tmp_path), "--json"],
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert doc_proc.returncode == 0, doc_proc.stderr
    doc = json.loads(doc_proc.stdout)
    assert "binaries" in doc and "agents" in doc and "graphify_health" in doc
    for bname in ("rg", "rtk", "graphify", "npx", "ccusage", "gh", "node", "git"):
        assert bname in doc["binaries"]

    presets_proc = subprocess.run(
        [sys.executable, "-m", "agent_hub.cli", "presets", "--json"],
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert presets_proc.returncode == 0, presets_proc.stderr
    presets = json.loads(presets_proc.stdout)
    assert presets["sync_profiles"]["default"] == "safe"
    assert "small" in presets["tiers"]
    assert "codex" in presets["roles"]


def test_check_graphify_health_ignores_pycache_and_doctor_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: IGNORED_DIRS must be imported so subdirs like __pycache__ are skipped."""
    g_dir = tmp_path / "graphify-out"
    g_dir.mkdir()
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    pycache_dir = src_dir / "__pycache__"
    pycache_dir.mkdir()

    now = time.time()
    src_file = src_dir / "mod.py"
    src_file.write_text("x = 1\n", encoding="utf-8")
    os.utime(src_file, (now - 120, now - 120))

    graph_path = g_dir / "graph.json"
    graph_path.write_text(
        json.dumps({"nodes": [{"id": "a"}], "edges": []}),
        encoding="utf-8",
    )
    os.utime(graph_path, (now, now))

    pyc_file = pycache_dir / "ignored.pyc"
    pyc_file.write_bytes(b"bytecode")
    os.utime(pyc_file, (now + 120, now + 120))

    health = project_graph.check_graphify_health(tmp_path)
    assert health["status"] == "AVAILABLE"
    assert health["stale"] is False
    assert "__pycache__" not in (health["newest_src_file"] or "")

    monkeypatch.setattr(doctor.shutil, "which", lambda _name: None)
    report = doctor.run_doctor(project_root=tmp_path)
    assert report["graphify_health"]["status"] == "AVAILABLE"
    assert report["graphify_health"]["stale"] is False
