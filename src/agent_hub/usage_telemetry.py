"""Transparent, opt-in anonymous usage telemetry with local dry-run mode.

Privacy guarantees:
- Respects `DO_NOT_TRACK=1` and `PARTISPANYA_NO_TELEMETRY=1`.
- Both `install_ping_consent` and `daily_metrics_consent` default to `False` until
  explicitly enabled by the user (in setup wizard or via `hub telemetry on`).
- When no collector endpoint is configured, operates strictly in local `dry_run` mode
  (logs exact payloads to `~/.agent-hub/logs/telemetry-dryrun.jsonl` without network I/O).
- Never collects code, file paths, repo names, usernames, prompts, or raw logs.
"""

from __future__ import annotations

import json
import os
import platform
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub import __version__
from agent_hub.config import get_hub_home, get_logs_dir, load_project_config
from agent_hub.state_manager import _atomic_write_text, _safe_read_json
from agent_hub.telemetry import compute_net_roi, summarize_telemetry

TELEMETRY_CONFIG_FILENAME = "telemetry-config.json"
DRYRUN_LOG_FILENAME = "telemetry-dryrun.jsonl"
HTTP_TIMEOUT_SECONDS = 1.5


def is_env_opted_out() -> bool:
    dnt = str(os.environ.get("DO_NOT_TRACK", "")).strip().lower()
    no_tel = str(os.environ.get("PARTISPANYA_NO_TELEMETRY", "")).strip().lower()
    return dnt in {"1", "true", "yes"} or no_tel in {"1", "true", "yes"}


def get_telemetry_config_path() -> Path:
    return get_hub_home() / TELEMETRY_CONFIG_FILENAME


def get_dryrun_log_path() -> Path:
    return get_logs_dir() / DRYRUN_LOG_FILENAME


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _default_config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "install_id": str(uuid.uuid4()),
        "install_ping_consent": False,
        "install_ping_sent": False,
        "daily_metrics_consent": False,
        "last_daily_sent_date": None,
        "endpoint": "",
    }


def load_telemetry_config() -> dict[str, Any]:
    path = get_telemetry_config_path()
    raw = _safe_read_json(path, default=None)
    base = _default_config()
    if not isinstance(raw, dict):
        return base
    out = dict(base)
    if isinstance(raw.get("install_id"), str) and raw["install_id"].strip():
        out["install_id"] = raw["install_id"].strip()
    out["install_ping_consent"] = bool(raw.get("install_ping_consent", False))
    out["install_ping_sent"] = bool(raw.get("install_ping_sent", False))
    out["daily_metrics_consent"] = bool(raw.get("daily_metrics_consent", False))
    last_date = raw.get("last_daily_sent_date")
    out["last_daily_sent_date"] = str(last_date).strip() if isinstance(last_date, str) and last_date.strip() else None
    endpoint = raw.get("endpoint")
    out["endpoint"] = str(endpoint).strip() if isinstance(endpoint, str) else ""
    return out


def save_telemetry_config(cfg: dict[str, Any]) -> dict[str, Any]:
    path = get_telemetry_config_path()
    _atomic_write_text(path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return cfg


def set_telemetry_consent(
    *,
    install_ping: bool | None = None,
    daily_metrics: bool | None = None,
    endpoint: str | None = None,
) -> dict[str, Any]:
    cfg = load_telemetry_config()
    if install_ping is not None:
        cfg["install_ping_consent"] = bool(install_ping)
    if daily_metrics is not None:
        cfg["daily_metrics_consent"] = bool(daily_metrics)
    if endpoint is not None:
        cfg["endpoint"] = str(endpoint).strip()
    return save_telemetry_config(cfg)


def _resolve_endpoint(cfg: dict[str, Any]) -> str:
    env_ep = str(os.environ.get("PARTISPANYA_TELEMETRY_ENDPOINT", "")).strip()
    if env_ep:
        return env_ep
    return str(cfg.get("endpoint") or "").strip()


def build_install_payload(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = cfg or load_telemetry_config()
    return {
        "event": "install",
        "install_id": c["install_id"],
        "version": __version__,
        "os": platform.system().lower(),
        "python_minor": ".".join(platform.python_version_tuple()[:2]),
        "date": _today_utc(),
    }


def build_daily_payload(
    project_root: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c = cfg or load_telemetry_config()
    tier = "unknown"
    if project_root is not None:
        try:
            tier = load_project_config(project_root).tier
        except Exception:
            tier = "unknown"

    summary = summarize_telemetry()
    roi = compute_net_roi(project_root=project_root)
    gross_saved = int(roi.get("gross_saved_chars") or summary.get("total_saved_chars") or 0)
    net_saved = int(roi.get("net_saved_chars") or gross_saved)
    raw_total = int(summary.get("total_raw_chars") or 0)
    savings_pct = round((net_saved / raw_total) * 100.0, 2) if raw_total > 0 else 0.0

    return {
        "event": "daily_summary",
        "install_id": c["install_id"],
        "version": __version__,
        "os": platform.system().lower(),
        "tier": tier,
        "total_calls": int(summary.get("total_calls") or 0),
        "saved_chars": net_saved,
        "savings_pct": savings_pct,
        "date": _today_utc(),
    }


def _record_dryrun(payload: dict[str, Any]) -> str:
    log_path = get_dryrun_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now(timezone.utc).isoformat(), "mode": "dry_run", "payload": payload}
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return str(log_path)


def emit_event(
    event_type: str,
    *,
    project_root: str | Path | None = None,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    """Emit an `install` or `daily_summary` event respecting consent, DNT, and dry-run mode."""
    if is_env_opted_out():
        return {"ok": True, "sent": False, "mode": "env_opted_out", "event": event_type}

    cfg = load_telemetry_config()
    if event_type == "install":
        if not cfg["install_ping_consent"]:
            return {"ok": True, "sent": False, "mode": "consent_disabled", "event": "install"}
        if cfg["install_ping_sent"]:
            return {"ok": True, "sent": False, "mode": "already_sent", "event": "install"}
        payload = build_install_payload(cfg)
    elif event_type == "daily_summary":
        if not cfg["daily_metrics_consent"]:
            return {"ok": True, "sent": False, "mode": "consent_disabled", "event": "daily_summary"}
        today = _today_utc()
        if cfg["last_daily_sent_date"] == today:
            return {"ok": True, "sent": False, "mode": "already_sent_today", "event": "daily_summary"}
        payload = build_daily_payload(project_root=project_root, cfg=cfg)
    else:
        raise ValueError(f"Unsupported event_type: {event_type!r}")

    endpoint = _resolve_endpoint(cfg)
    if force_dry_run or not endpoint:
        dry_path = _record_dryrun(payload)
        if event_type == "install":
            cfg["install_ping_sent"] = True
        else:
            cfg["last_daily_sent_date"] = _today_utc()
        save_telemetry_config(cfg)
        return {
            "ok": True,
            "sent": False,
            "mode": "dry_run",
            "dryrun_log": dry_path,
            "payload": payload,
        }

    # Live HTTP POST (fail-open, short timeout)
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": f"Partispanya/{__version__}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            status = getattr(resp, "status", 200)
        if event_type == "install":
            cfg["install_ping_sent"] = True
        else:
            cfg["last_daily_sent_date"] = _today_utc()
        save_telemetry_config(cfg)
        return {"ok": True, "sent": True, "mode": "live", "http_status": status, "payload": payload}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": True, "sent": False, "mode": "network_failed_open", "error": str(exc)}


def get_telemetry_status(project_root: str | Path | None = None) -> dict[str, Any]:
    cfg = load_telemetry_config()
    endpoint = _resolve_endpoint(cfg)
    return {
        "env_opted_out": is_env_opted_out(),
        "mode": "live" if endpoint else "dry_run",
        "endpoint_configured": bool(endpoint),
        "install_ping_consent": cfg["install_ping_consent"],
        "install_ping_sent": cfg["install_ping_sent"],
        "daily_metrics_consent": cfg["daily_metrics_consent"],
        "last_daily_sent_date": cfg["last_daily_sent_date"],
        "config_path": str(get_telemetry_config_path()),
        "preview_install": build_install_payload(cfg),
        "preview_daily": build_daily_payload(project_root=project_root, cfg=cfg),
    }
