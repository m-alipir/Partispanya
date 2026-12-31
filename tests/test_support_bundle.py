"""Security and functional tests for `create_support_bundle()` (redacted .zip)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from agent_hub.support_bundle import create_support_bundle


def test_support_bundle_redacts_secrets_paths_and_transcripts(
    tmp_path: Path, monkeypatch
) -> None:
    hub_home = tmp_path / "hub_home"
    logs_dir = hub_home / "logs"
    logs_dir.mkdir(parents=True)
    monkeypatch.setenv("AGENT_HUB_HOME", str(hub_home))

    project = tmp_path / "secret_project"
    hub_dir = project / ".agent-hub"
    hub_dir.mkdir(parents=True)
    (hub_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 2,
                "root": str(project),
                "tier": "small",
                "api_key": "sk-super-secret-value-123456",
            }
        ),
        encoding="utf-8",
    )

    secret_token = "ghp_1234567890abcdefghijklmno"
    (logs_dir / "hooks.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-12-31T00:00:00Z",
                "project_root": str(project),
                "cmd": f"curl -H 'Authorization: Bearer {secret_token}' C:\\Users\\SecretUser\\file.txt",
                "transcript": "SENSITIVE_CHAT_TRANSCRIPT_MUST_NOT_LEAK",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    out_zip = tmp_path / "support.zip"
    res = create_support_bundle(project_root=project, output_path=out_zip)
    assert res["ok"] is True
    assert out_zip.is_file()
    assert res["size_bytes"] > 0

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        assert "BUNDLE_MANIFEST.txt" in names
        assert "doctor.json" in names
        assert "report.json" in names
        assert "manifest_sanitized.json" in names
        assert "state_summary.json" in names
        assert "logs/hooks_tail.jsonl" in names

        all_text = "\n".join(zf.read(n).decode("utf-8", errors="replace") for n in names)
        assert secret_token not in all_text
        assert "sk-super-secret-value-123456" not in all_text
        assert "SENSITIVE_CHAT_TRANSCRIPT_MUST_NOT_LEAK" not in all_text
        assert "C:\\Users\\SecretUser" not in all_text
        assert str(project) not in all_text
        assert "<PROJECT_ROOT>" in all_text
