"""Session X-Ray: scan Codex session JSONL logs and telemetry for token/marathon warnings."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub.config import (
    CACHE_TTL_SECONDS,
    get_session_token_threshold,
    get_telemetry_log_path,
    load_project_config,
)

IDLE_MARATHON_MINUTES = CACHE_TTL_SECONDS / 60.0  # 45 minutes


def _parse_iso_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _extract_model(record: dict[str, Any]) -> str | None:
    for key in ("model", "model_hint", "model_name"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    payload = record.get("payload")
    if isinstance(payload, dict):
        for key in ("model", "model_name"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            val = meta.get("model")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_tokens(record: dict[str, Any]) -> int:
    """Extract explicit token count from a JSONL record, or return 0 if absent."""
    # Direct numeric fields
    for key in ("total_tokens", "token_count"):
        val = record.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)

    usage = record.get("usage")
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, (int, float)) and total > 0:
            return int(total)
        in_tok = usage.get("input_tokens", 0) or 0
        out_tok = usage.get("output_tokens", 0) or 0
        if isinstance(in_tok, (int, float)) and isinstance(out_tok, (int, float)) and (in_tok + out_tok) > 0:
            return int(in_tok + out_tok)

    payload = record.get("payload")
    if isinstance(payload, dict):
        info = payload.get("info")
        if isinstance(info, dict):
            for usage_key in ("total_token_usage", "last_token_usage"):
                u = info.get(usage_key)
                if isinstance(u, dict):
                    total = u.get("total_tokens")
                    if isinstance(total, (int, float)) and total > 0:
                        return int(total)
                    in_tok = u.get("input_tokens", 0) or 0
                    out_tok = u.get("output_tokens", 0) or 0
                    if (
                        isinstance(in_tok, (int, float))
                        and isinstance(out_tok, (int, float))
                        and (in_tok + out_tok) > 0
                    ):
                        return int(in_tok + out_tok)
        p_usage = payload.get("usage")
        if isinstance(p_usage, dict):
            total = p_usage.get("total_tokens")
            if isinstance(total, (int, float)) and total > 0:
                return int(total)
    return 0


def _scan_session_file(path: Path, threshold: int, now: datetime) -> dict[str, Any]:
    total_chars = 0
    explicit_tokens_sum = 0
    max_explicit_tokens = 0
    model_counts: dict[str, int] = {}
    event_count = 0
    first_ts: datetime | None = None
    last_ts: datetime | None = None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                total_chars += len(line)
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                event_count += 1

                ts = _parse_iso_ts(rec.get("timestamp") or rec.get("ts"))
                if ts is not None:
                    if first_ts is None or ts < first_ts:
                        first_ts = ts
                    if last_ts is None or ts > last_ts:
                        last_ts = ts

                model = _extract_model(rec)
                if model:
                    model_counts[model] = model_counts.get(model, 0) + 1

                tok = _extract_tokens(rec)
                if tok > 0:
                    explicit_tokens_sum += tok
                    if tok > max_explicit_tokens:
                        max_explicit_tokens = tok
    except OSError:
        pass

    if last_ts is None:
        try:
            last_ts = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            last_ts = None

    estimated_from_chars = total_chars // 4
    # Prefer cumulative max_explicit_tokens when present (Codex logs report running totals),
    # otherwise fall back to explicit sum or char-based estimate.
    estimated_tokens = max(estimated_from_chars, max_explicit_tokens) if max_explicit_tokens > 0 else max(
        estimated_from_chars, explicit_tokens_sum
    )

    idle_minutes = round(max(0.0, (now - last_ts).total_seconds() / 60.0), 1) if last_ts else 0.0
    is_marathon = bool(estimated_tokens >= threshold or idle_minutes > IDLE_MARATHON_MINUTES)

    dominant_model = max(model_counts.items(), key=lambda kv: kv[1])[0] if model_counts else "unknown"
    uses_astra = any("astra" in m.lower() for m in model_counts)
    astra_marathon_warning = bool(is_marathon and uses_astra)

    return {
        "session_id": path.stem,
        "path": str(path),
        "events": event_count,
        "chars": total_chars,
        "estimated_tokens": estimated_tokens,
        "idle_minutes": idle_minutes,
        "last_ts": last_ts.isoformat() if last_ts else "",
        "first_ts": first_ts.isoformat() if first_ts else "",
        "dominant_model": dominant_model,
        "model_counts": model_counts,
        "is_marathon": is_marathon,
        "astra_marathon_warning": astra_marathon_warning,
    }


def _scan_telemetry_models() -> tuple[dict[str, int], int, int]:
    """Read telemetry.jsonl and return (model_counts, total_events, total_returned_chars)."""
    tel_path = get_telemetry_log_path()
    model_counts: dict[str, int] = {}
    total_events = 0
    total_returned_chars = 0

    if not tel_path.is_file():
        return (model_counts, total_events, total_returned_chars)

    try:
        with tel_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                total_events += 1
                total_returned_chars += int(rec.get("returned_chars", 0) or 0)
                model = str(rec.get("model_hint", "") or "").strip()
                if model:
                    model_counts[model] = model_counts.get(model, 0) + 1
    except OSError:
        pass

    return (model_counts, total_events, total_returned_chars)


def scan_sessions(
    root: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Scan Codex session JSONL files and telemetry.jsonl for marathon/model diagnostics."""
    cfg = load_project_config(root)
    tier = cfg.tier
    threshold = get_session_token_threshold(tier)
    now = datetime.now(timezone.utc)

    base_dir = Path(sessions_dir).expanduser().resolve() if sessions_dir else (Path.home() / ".codex" / "sessions")
    all_files: list[Path] = []
    if base_dir.is_dir():
        try:
            all_files = sorted(
                (p for p in base_dir.rglob("*.jsonl") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            all_files = []

    total_scanned = len(all_files)
    selected_files = all_files[: max(0, int(limit))]

    sessions: list[dict[str, Any]] = []
    model_distribution: dict[str, int] = {}
    warnings: list[str] = []

    for path in selected_files:
        info = _scan_session_file(path, threshold=threshold, now=now)
        sessions.append(info)
        for model, count in info["model_counts"].items():
            model_distribution[model] = model_distribution.get(model, 0) + count

        if info["astra_marathon_warning"]:
            warnings.append(
                f"ASTRA marathon warning: session `{info['session_id']}` "
                f"({info['estimated_tokens']} est. tokens, idle={info['idle_minutes']}m, "
                f"threshold={threshold})"
            )
        elif info["is_marathon"]:
            warnings.append(
                f"Marathon session: `{info['session_id']}` "
                f"({info['estimated_tokens']} est. tokens, idle={info['idle_minutes']}m, "
                f"threshold={threshold})"
            )

    tel_models, _tel_events, _tel_chars = _scan_telemetry_models()
    for model, count in tel_models.items():
        model_distribution[model] = model_distribution.get(model, 0) + count

    return {
        "tier": tier,
        "token_threshold": threshold,
        "sessions": sessions,
        "model_distribution": model_distribution,
        "warnings": warnings,
        "total_scanned": total_scanned,
    }
