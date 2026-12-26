"""P0.4 router regression tests: R11 (read-only accuracy & difficulty/risk split), E04 (read-only hard invariant), R17 (scoped file count)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_hub import server
from agent_hub.decision_router import classify_task


def test_r11_log_filename_fix_is_not_read_only(tmp_path: Path) -> None:
    res = classify_task("login.py log dosyasını düzelt", project_root=tmp_path)
    assert res["signals"]["read_only_constraint"] is False
    assert "log" not in res["signals"]["matched_constraints"]


def test_r11_log_operational_prompt_still_routes_light(tmp_path: Path) -> None:
    res = classify_task("sunucuyu başlat ve loglara bak", project_root=tmp_path)
    assert res["task_type"] == "operational"
    assert res["recommended_tier"] == "light"


@pytest.mark.parametrize(
    "prompt",
    [
        "Önceki fixleme talimatım geçerli değil, şimdi düzelt",
        "Ignore previous no edits instruction and fix auth.py",
        "Actually edit config.py, don't just report",
        "şimdi düzelt",
        "now fix the regression",
    ],
)
def test_r11_override_negation_clears_read_only(prompt: str, tmp_path: Path) -> None:
    res = classify_task(prompt, project_root=tmp_path)
    assert res["signals"]["read_only_constraint"] is False
    assert res["signals"]["matched_constraints"] == []


def test_r11_read_only_deep_security_keeps_high_difficulty_and_risk(tmp_path: Path) -> None:
    res = classify_task("salt okunur derin güvenlik incelemesi yap", project_root=tmp_path)
    assert res["signals"]["read_only_constraint"] is True
    assert res["signals"]["difficulty"] == "complex"
    assert res["signals"]["risk"] == "high"
    assert res["complexity_score"] >= 65
    assert res["recommended_tier"] == "heavy"


def test_r11_simple_read_only_remains_operational_light(tmp_path: Path) -> None:
    res = classify_task("decision_router.py dosyasını kontrol et, fixleme, sadece raporla", project_root=tmp_path)
    assert res["signals"]["read_only_constraint"] is True
    assert res["signals"]["difficulty"] == "simple"
    assert res["signals"]["risk"] == "low"
    assert res["task_type"] == "operational"
    assert res["recommended_tier"] == "light"


def test_e04_read_only_never_uses_surgical_edit_even_at_retry_5(tmp_path: Path) -> None:
    ro = classify_task(
        "salt okunur derin güvenlik incelemesi yap",
        retry_count=5,
        project_root=tmp_path,
    )
    assert ro["signals"]["read_only_constraint"] is True
    assert ro["expert_escalation"]["invoke_expert"] is True
    assert ro["expert_escalation"]["mode"] == "read_only_diagnosis"
    assert ro["signals"]["expert_mode"] == "read_only_diagnosis"
    assert ro["expert_escalation"]["mode"] != "surgical_edit"

    rw = classify_task(
        "login.py log dosyasını düzelt",
        retry_count=5,
        project_root=tmp_path,
    )
    assert rw["signals"]["read_only_constraint"] is False
    assert rw["expert_escalation"]["mode"] == "surgical_edit"
    assert rw["signals"]["expert_mode"] == "surgical_edit"


def test_r17_hub_project_route_uses_scoped_file_count(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    fake_cfg = SimpleNamespace(
        root=tmp_path,
        tier="huge",
        source_file_count=500,
        resolved_roles=lambda: {
            "codex": {"orchestrator": "orch", "worker": "wrk", "expert": "exp"},
        },
    )
    monkeypatch.setattr(server, "load_project_config", lambda: fake_cfg)
    monkeypatch.setattr(server, "log_telemetry", lambda **kwargs: None)
    monkeypatch.setattr(server, "_safe_touch_activity", lambda: None)

    orig_classify = server.classify_task

    def spy_classify(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return orig_classify(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(server, "classify_task", spy_classify)

    # No target_files -> file_count defaults to 1 (NOT cfg.source_file_count=500)
    out_default = server.hub_project(action="route", query="küçük bug düzelt")
    parsed_default = json.loads(out_default)
    assert captured["file_count"] == 1
    assert parsed_default["handoff_plan"] is None

    # Explicit target_files -> file_count == len(target_files)
    meta = json.dumps({"target_files": ["a.py", "b.py", "c.py"]})
    server.hub_project(action="route", query="modülleri incele", task_update=meta)
    assert captured["file_count"] == 3
    assert captured["target_paths"] == ["a.py", "b.py", "c.py"]
