"""Redacted diagnostic support bundle (.zip) generator for Discord / GitHub Issue triage.

Produces a self-contained, local-only zip archive with:
- `doctor.json`: read-only environment/binary/agent diagnostics
- `report.json`: ROI, saved_chars, and telemetry summary
- `manifest_sanitized.json`: project tier/preset/config with paths masked
- `state_summary.json`: task status/retry/test metadata without source code or diffs
- `logs/*_tail.jsonl`: sanitized tail of hooks, telemetry, and outcomes logs
- `BUNDLE_MANIFEST.txt`: human-readable summary of included files & privacy guarantees
"""

from __future__ import annotations

import json
import platform
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub import __version__
from agent_hub.config import (
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    get_hooks_log_path,
    get_outcomes_log_path,
    get_telemetry_log_path,
)
from agent_hub.doctor import run_doctor
from agent_hub.state_manager import _resolve_root, _safe_read_json, load_state
from agent_hub.team_mode import sanitize_shared_payload
from agent_hub.telemetry import compute_net_roi, summarize_telemetry

DEFAULT_TAIL_LINES = 200


def _mask_project_root(payload: Any, root_path: Path) -> Any:
    """Recursively sanitize secrets/home paths AND mask absolute project_root paths."""
    cleaned = sanitize_shared_payload(payload)
    root_variants = {
        str(root_path),
        str(root_path).replace("\\", "/"),
        root_path.name,
    }
    abs_variants = [v for v in (str(root_path), str(root_path).replace("\\", "/")) if len(v) > 3]

    def _replace_str(text: str) -> str:
        out = text
        for variant in abs_variants:
            if variant in out:
                out = out.replace(variant, "<PROJECT_ROOT>")
        return out

    def _walk(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                (_replace_str(k) if isinstance(k, str) else k): _walk(v)
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, str):
            return _replace_str(obj)
        return obj

    _ = root_variants
    return _walk(cleaned)


def _read_jsonl_tail(path: Path, max_lines: int = DEFAULT_TAIL_LINES) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for raw in lines[-max(1, int(max_lines)) :]:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _build_state_summary(root_path: Path) -> dict[str, Any]:
    state = load_state(root_path)
    at = state.get("active_task") if isinstance(state.get("active_task"), dict) else {}
    cp = state.get("auto_checkpoint") if isinstance(state.get("auto_checkpoint"), dict) else {}
    return {
        "active_task": {
            "id": str(at.get("id") or ""),
            "status": str(at.get("status") or "idle"),
            "retry_count": int(at.get("retry_count") or 0),
            "target_file_count": len(at.get("target_files") or []),
            "acceptance_criteria_count": len(at.get("acceptance_criteria") or []),
        },
        "next_queue_count": len(state.get("next_queue") or []),
        "locked_decisions_count": len(state.get("locked_decisions") or []),
        "checkpoint": {
            "ts": str(cp.get("ts") or ""),
            "is_dirty": bool(cp.get("is_dirty", False)),
            "last_test_status": str(cp.get("last_test_status") or "UNKNOWN"),
            "session_warning": str(cp.get("session_warning") or ""),
        },
    }


def create_support_bundle(
    project_root: str | Path = ".",
    output_path: str | Path | None = None,
    *,
    max_log_lines: int = DEFAULT_TAIL_LINES,
) -> dict[str, Any]:
    """Create a redacted diagnostic `.zip` bundle safe for Discord or GitHub Issues."""
    root_path = _resolve_root(project_root)
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    if output_path is not None and str(output_path).strip():
        zip_path = Path(output_path).expanduser().resolve()
        if zip_path.is_dir():
            zip_path = zip_path / f"partispanya-support-{ts_slug}.zip"
    else:
        zip_path = root_path / PROJECT_HUB_DIR / "bundles" / f"partispanya-support-{ts_slug}.zip"

    zip_path.parent.mkdir(parents=True, exist_ok=True)

    doctor_data = _mask_project_root(
        run_doctor(project_root=root_path), root_path
    )
    report_data = _mask_project_root(
        {
            "partispanya_version": __version__,
            "os": platform.system(),
            "python_version": platform.python_version(),
            "telemetry_summary": summarize_telemetry(),
            "net_roi": compute_net_roi(project_root=root_path),
        },
        root_path,
    )

    manifest_raw = _safe_read_json(root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME, default={})
    manifest_sanitized = _mask_project_root(manifest_raw or {}, root_path)
    state_summary = _mask_project_root(_build_state_summary(root_path), root_path)

    log_sources = {
        "logs/hooks_tail.jsonl": get_hooks_log_path(),
        "logs/telemetry_tail.jsonl": get_telemetry_log_path(),
        "logs/outcomes_tail.jsonl": get_outcomes_log_path(),
    }

    included_files: list[str] = [
        "BUNDLE_MANIFEST.txt",
        "doctor.json",
        "report.json",
        "manifest_sanitized.json",
        "state_summary.json",
    ]
    log_payloads: dict[str, str] = {}
    for arcname, log_path in log_sources.items():
        tail = _read_jsonl_tail(log_path, max_lines=max_log_lines)
        sanitized_lines = [
            json.dumps(_mask_project_root(entry, root_path), ensure_ascii=False)
            for entry in tail
        ]
        log_payloads[arcname] = ("\n".join(sanitized_lines) + "\n") if sanitized_lines else ""
        included_files.append(arcname)

    readme_text = (
        f"Partispanya Diagnostic Support Bundle (v{__version__})\n"
        f"Generated: {datetime.now(timezone.utc).isoformat()}\n"
        f"OS: {platform.system()} | Python: {platform.python_version()}\n\n"
        "Included files:\n"
        + "\n".join(f"  - {name}" for name in included_files)
        + "\n\nPrivacy & Redaction:\n"
        "  - Secrets (API keys, tokens, JWTs, private keys) are redacted.\n"
        "  - Home directory paths are replaced with <HOME>.\n"
        "  - Project absolute root paths are replaced with <PROJECT_ROOT>.\n"
        "  - Source code, git diffs, prompts, and raw transcripts are NOT included.\n"
        "  - Safe to attach to a GitHub Issue or Discord support thread.\n"
    )

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("BUNDLE_MANIFEST.txt", readme_text)
        zf.writestr("doctor.json", json.dumps(doctor_data, ensure_ascii=False, indent=2) + "\n")
        zf.writestr("report.json", json.dumps(report_data, ensure_ascii=False, indent=2) + "\n")
        zf.writestr(
            "manifest_sanitized.json",
            json.dumps(manifest_sanitized, ensure_ascii=False, indent=2) + "\n",
        )
        zf.writestr(
            "state_summary.json",
            json.dumps(state_summary, ensure_ascii=False, indent=2) + "\n",
        )
        for arcname, content in log_payloads.items():
            zf.writestr(arcname, content)

    return {
        "ok": True,
        "bundle_path": str(zip_path),
        "size_bytes": zip_path.stat().st_size,
        "included_files": included_files,
        "redacted": True,
    }
