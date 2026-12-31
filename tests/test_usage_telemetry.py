"""Unit tests for opt-in usage telemetry, DNT compliance, and local dry-run mode."""

from __future__ import annotations

import json
from pathlib import Path

from agent_hub.usage_telemetry import (
    emit_event,
    get_dryrun_log_path,
    get_telemetry_status,
    set_telemetry_consent,
)


def test_telemetry_defaults_off_and_dryrun_when_consented(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("PARTISPANYA_NO_TELEMETRY", raising=False)
    monkeypatch.delenv("PARTISPANYA_TELEMETRY_ENDPOINT", raising=False)

    # Default: consent is OFF -> nothing sent
    res0 = emit_event("install")
    assert res0["sent"] is False
    assert res0["mode"] == "consent_disabled"

    # Opt-in install ping -> runs in local dry_run mode without network
    set_telemetry_consent(install_ping=True, daily_metrics=True)
    res1 = emit_event("install")
    assert res1["ok"] is True
    assert res1["mode"] == "dry_run"
    assert res1["payload"]["event"] == "install"
    assert get_dryrun_log_path().is_file()

    # Second install ping is deduplicated
    res2 = emit_event("install")
    assert res2["mode"] == "already_sent"

    # Daily summary emits once per day and contains zero paths/PII
    res_daily = emit_event("daily_summary", project_root=tmp_path)
    assert res_daily["mode"] == "dry_run"
    payload_str = json.dumps(res_daily["payload"])
    assert str(tmp_path) not in payload_str
    assert res_daily["payload"]["event"] == "daily_summary"

    res_daily2 = emit_event("daily_summary", project_root=tmp_path)
    assert res_daily2["mode"] == "already_sent_today"


def test_telemetry_respects_do_not_track(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path / "hub_home"))
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    set_telemetry_consent(install_ping=True, daily_metrics=True)

    status = get_telemetry_status(project_root=tmp_path)
    assert status["env_opted_out"] is True

    res = emit_event("install")
    assert res["mode"] == "env_opted_out"
    assert not get_dryrun_log_path().exists()
