"""Session X-Ray: scan Codex session JSONL logs and telemetry for token/marathon warnings."""

from __future__ import annotations

import functools
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agent_hub.config import (
    CACHE_TTL_SECONDS,
    get_model_token_thresholds,
    get_session_token_threshold,
    get_telemetry_log_path,
    load_project_config,
)

IDLE_ACTIVE_MINUTES = 15.0
IDLE_MARATHON_MINUTES = CACHE_TTL_SECONDS / 60.0  # 45 minutes

_CACHE_LOCK = threading.Lock()
_SESSION_RAW_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_SESSION_HEADER_CACHE: dict[tuple[str, int, int], tuple[str | None, str | None]] = {}
_MAX_SESSION_CACHE_ENTRIES = 2048


def _file_stat_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
        return (_normalize_path_str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _peek_session_header(path: Path, max_lines: int = 20) -> tuple[str | None, str | None]:
    """Quickly read only the first few lines to extract (project_root, profile) without parsing multi-MB logs."""
    stat_key = _file_stat_key(path)
    if stat_key is not None:
        with _CACHE_LOCK:
            cached = _SESSION_HEADER_CACHE.get(stat_key)
            if cached is not None:
                return cached
            raw_cached = _SESSION_RAW_CACHE.get(stat_key)
            if raw_cached is not None:
                pair = (raw_cached.get("project_root"), raw_cached.get("profile"))
                _SESSION_HEADER_CACHE[stat_key] = pair
                return pair

    project_root: str | None = None
    profile: str | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= max_lines:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if project_root is None:
                    pr = _extract_project_root(rec)
                    if pr:
                        project_root = pr
                if profile is None:
                    prof = _extract_profile(rec)
                    if prof:
                        profile = prof
                if project_root is not None and profile is not None:
                    break
    except OSError:
        pass

    if stat_key is not None:
        with _CACHE_LOCK:
            if len(_SESSION_HEADER_CACHE) >= _MAX_SESSION_CACHE_ENTRIES:
                _SESSION_HEADER_CACHE.clear()
            _SESSION_HEADER_CACHE[stat_key] = (project_root, profile)
    return (project_root, profile)


def _normalize_path_str(value: str | Path) -> str:
    try:
        resolved = str(Path(value).expanduser().resolve())
    except OSError:
        resolved = str(value)
    return resolved.replace("\\", "/").rstrip("/").lower()


def _extract_project_root(record: dict[str, Any]) -> str | None:
    for key in ("project_root", "cwd", "workspace"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    payload = record.get("payload")
    if isinstance(payload, dict):
        for key in ("project_root", "cwd", "workspace"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            for key in ("project_root", "cwd", "workspace"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def _extract_profile(record: dict[str, Any]) -> str | None:
    for key in ("profile", "agent_profile"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    payload = record.get("payload")
    if isinstance(payload, dict):
        for key in ("profile", "agent_profile"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            for key in ("profile", "agent_profile"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def _extract_active_context_tokens(record: dict[str, Any]) -> int | None:
    """Extract explicit active context window tokens if present; never estimate."""
    for key in ("active_context_tokens", "context_tokens", "current_context_tokens"):
        val = record.get(key)
        if isinstance(val, (int, float)) and val >= 0:
            return int(val)
    payload = record.get("payload")
    if isinstance(payload, dict):
        for key in ("active_context_tokens", "context_tokens", "current_context_tokens"):
            val = payload.get(key)
            if isinstance(val, (int, float)) and val >= 0:
                return int(val)
        info = payload.get("info")
        if isinstance(info, dict):
            last_usage = info.get("last_token_usage")
            if isinstance(last_usage, dict):
                total = last_usage.get("total_tokens")
                if isinstance(total, (int, float)) and total > 0:
                    return int(total)
                in_tok = last_usage.get("input_tokens")
                if isinstance(in_tok, (int, float)) and in_tok > 0:
                    return int(in_tok)
    return None


def _extract_provider_quota(record: dict[str, Any]) -> dict[str, Any] | None:
    """Extract real provider quota payload if present; never estimate."""
    for container in (record, record.get("payload") if isinstance(record.get("payload"), dict) else None):
        if not isinstance(container, dict):
            continue
        q = container.get("provider_quota")
        if isinstance(q, dict) and q:
            return dict(q)
    return None


def _compute_activity_status(idle_minutes: float) -> str:
    if idle_minutes > IDLE_MARATHON_MINUTES:
        return "expired"
    if idle_minutes > IDLE_ACTIVE_MINUTES:
        return "idle"
    return "active"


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


def _parse_session_file_raw(path: Path) -> dict[str, Any]:
    """Parse a session JSONL file into time-independent raw stats, cached by (path, mtime_ns, size)."""
    stat_key = _file_stat_key(path)
    if stat_key is not None:
        with _CACHE_LOCK:
            cached = _SESSION_RAW_CACHE.get(stat_key)
            if cached is not None:
                return cached

    total_chars = 0
    explicit_tokens_sum = 0
    max_explicit_tokens = 0
    active_context_tokens: int | None = None
    provider_quota: dict[str, Any] | None = None
    session_project_root: str | None = None
    session_profile: str | None = None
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

                ctx_tok = _extract_active_context_tokens(rec)
                if ctx_tok is not None:
                    active_context_tokens = ctx_tok

                quota = _extract_provider_quota(rec)
                if quota is not None:
                    provider_quota = quota

                if session_project_root is None:
                    pr = _extract_project_root(rec)
                    if pr:
                        session_project_root = pr

                if session_profile is None:
                    prof = _extract_profile(rec)
                    if prof:
                        session_profile = prof
    except OSError:
        pass

    if last_ts is None:
        try:
            last_ts = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            last_ts = None

    raw = {
        "total_chars": total_chars,
        "explicit_tokens_sum": explicit_tokens_sum,
        "max_explicit_tokens": max_explicit_tokens,
        "active_context_tokens": active_context_tokens,
        "provider_quota": provider_quota,
        "project_root": session_project_root,
        "profile": session_profile,
        "model_counts": model_counts,
        "event_count": event_count,
        "first_ts": first_ts,
        "last_ts": last_ts,
    }
    if stat_key is not None:
        with _CACHE_LOCK:
            if len(_SESSION_RAW_CACHE) >= _MAX_SESSION_CACHE_ENTRIES:
                _SESSION_RAW_CACHE.clear()
            _SESSION_RAW_CACHE[stat_key] = raw
            _SESSION_HEADER_CACHE[stat_key] = (session_project_root, session_profile)
    return raw


def _scan_session_file(path: Path, threshold: int, now: datetime) -> dict[str, Any]:
    raw = _parse_session_file_raw(path)
    total_chars = int(raw["total_chars"])
    explicit_tokens_sum = int(raw["explicit_tokens_sum"])
    max_explicit_tokens = int(raw["max_explicit_tokens"])
    active_context_tokens = raw["active_context_tokens"]
    provider_quota = raw["provider_quota"]
    session_project_root = raw["project_root"]
    session_profile = raw["profile"]
    model_counts = dict(raw["model_counts"])
    event_count = int(raw["event_count"])
    first_ts = raw["first_ts"]
    last_ts = raw["last_ts"]

    estimated_from_chars = total_chars // 4
    # Prefer explicit token counts (Codex logs include large base_instructions/tool JSONL boilerplate
    # that inflates raw char-count estimates). Fall back to char-based estimate only if absent.
    if max_explicit_tokens > 0:
        lifetime_tokens = int(max_explicit_tokens)
    elif explicit_tokens_sum > 0:
        lifetime_tokens = int(explicit_tokens_sum)
    else:
        lifetime_tokens = int(estimated_from_chars)
    estimated_tokens = (
        int(active_context_tokens)
        if active_context_tokens is not None and active_context_tokens > 0
        else lifetime_tokens
    )

    active_context_status = "available" if active_context_tokens is not None else "unavailable"
    resolved_provider_quota = (
        provider_quota
        if provider_quota is not None
        else {"status": "unavailable", "note": "Never estimated"}
    )

    idle_minutes = round(max(0.0, (now - last_ts).total_seconds() / 60.0), 1) if last_ts else 0.0
    activity_status = _compute_activity_status(idle_minutes)
    dominant_model = max(model_counts.items(), key=lambda kv: kv[1])[0] if model_counts else "unknown"
    model_limits = get_model_token_thresholds(dominant_model)
    warn_threshold = int(model_limits["warn"])
    critical_threshold = model_limits["critical"]
    hard_block = bool(model_limits["hard_block"])
    effective_threshold = (
        int(critical_threshold)
        if (hard_block and critical_threshold is not None)
        else warn_threshold
    )
    threshold_pct = (
        round((estimated_tokens / effective_threshold) * 100.0, 1)
        if effective_threshold > 0
        else 0.0
    )

    if critical_threshold is not None and estimated_tokens >= int(critical_threshold):
        warning_severity = "critical"
    elif estimated_tokens >= warn_threshold:
        warning_severity = "warn" if hard_block else "info"
    else:
        warning_severity = "ok"

    # R06: idle/expired low-token sessions must NOT be flagged as marathons.
    is_marathon = bool(warning_severity in ("warn", "critical", "info"))
    uses_astra = any("astra" in m.lower() for m in model_counts)
    astra_marathon_warning = bool(is_marathon and uses_astra and warning_severity in ("warn", "critical"))

    project_name = Path(session_project_root).name if session_project_root else None
    codex_profile = _infer_codex_profile(path)

    return {
        "session_id": path.stem,
        "path": str(path),
        "events": event_count,
        "chars": total_chars,
        "estimated_tokens": estimated_tokens,
        "active_context_tokens": active_context_tokens,
        "active_context_status": active_context_status,
        "lifetime_tokens": lifetime_tokens,
        "provider_quota": resolved_provider_quota,
        "activity_status": activity_status,
        "project_root": session_project_root,
        "project_name": project_name,
        "codex_profile": codex_profile,
        "profile": session_profile,
        "idle_minutes": idle_minutes,
        "last_ts": last_ts.isoformat() if last_ts else "",
        "first_ts": first_ts.isoformat() if first_ts else "",
        "dominant_model": dominant_model,
        "model_counts": model_counts,
        "model_tier": model_limits["tier"],
        "warn_threshold": warn_threshold,
        "critical_threshold": critical_threshold,
        "hard_block": hard_block,
        "effective_threshold": effective_threshold,
        "threshold_pct": threshold_pct,
        "warning_severity": warning_severity,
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
                if model and model.lower() != "unknown":
                    model_counts[model] = model_counts.get(model, 0) + 1
    except OSError:
        pass

    return (model_counts, total_events, total_returned_chars)


@functools.lru_cache(maxsize=256)
def _cached_git_common_dir(path_str: str) -> str | None:
    """Resolve and cache a directory's git common dir for worktree sibling matching."""
    if not path_str or not path_str.strip():
        return None
    try:
        p = Path(path_str).expanduser()
        if not p.is_dir():
            return None
        from agent_hub.project_graph import _resolve_git_common_dir

        common = _resolve_git_common_dir(p.resolve())
        return _normalize_path_str(common) if common is not None else None
    except Exception:
        return None


def _infer_codex_profile(session_path: Path) -> str:
    """Infer Codex profile dir name (e.g. `.codex-plus2`, `.codex`) from a session file path."""
    parts = session_path.parts
    for idx in range(len(parts) - 1, 0, -1):
        if parts[idx].lower() == "sessions":
            return parts[idx - 1]
    for part in reversed(parts[:-1]):
        if part.lower().startswith(".codex"):
            return part
    return session_path.parent.name


def _discover_session_dirs(sessions_dir: str | Path | None) -> list[Path]:
    """Return deduplicated existing Codex session directories to scan."""
    if sessions_dir is not None:
        return [Path(sessions_dir).expanduser().resolve()]

    candidates: list[Path] = []
    env_home = os.environ.get("CODEX_HOME", "").strip()
    if env_home:
        candidates.append(Path(env_home).expanduser() / "sessions")

    home = Path.home()
    candidates.append(home / ".codex" / "sessions")
    try:
        for entry in sorted(home.glob(".codex*/sessions")):
            candidates.append(entry)
    except OSError:
        pass

    seen: set[str] = set()
    result: list[Path] = []
    for cand in candidates:
        try:
            if not cand.is_dir():
                continue
            resolved = cand.resolve()
        except OSError:
            continue
        key = _normalize_path_str(resolved)
        if key not in seen:
            seen.add(key)
            result.append(resolved)
    return result


def scan_sessions(
    root: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    limit: int = 25,
    project_root: str | Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Scan Codex session JSONL files across profiles and telemetry.jsonl for marathon/model diagnostics."""
    cfg = load_project_config(root)
    tier = cfg.tier
    threshold = get_session_token_threshold(tier)
    now = datetime.now(timezone.utc)

    dirs = _discover_session_dirs(sessions_dir)
    seen_files: set[str] = set()
    file_entries: list[tuple[float, Path]] = []
    for base_dir in dirs:
        if not base_dir.is_dir():
            continue
        try:
            for p in base_dir.rglob("*.jsonl"):
                if not p.is_file():
                    continue
                try:
                    key = _normalize_path_str(p.resolve())
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                file_entries.append((mtime, p))
        except OSError:
            continue

    file_entries.sort(key=lambda item: item[0], reverse=True)
    all_files = [p for _, p in file_entries]

    total_scanned = len(all_files)
    target_root = _normalize_path_str(project_root) if project_root else None
    target_common = _cached_git_common_dir(str(project_root)) if project_root else None
    target_profile = profile.strip().lower() if isinstance(profile, str) and profile.strip() else None

    sessions: list[dict[str, Any]] = []
    model_distribution: dict[str, int] = {}
    warnings: list[str] = []
    max_items = max(0, int(limit))

    for path in all_files:
        if len(sessions) >= max_items:
            break

        # Fast pre-filter: peek only the first ~20 lines before parsing multi-MB JSONL files.
        if target_root is not None or target_profile is not None:
            peek_pr, peek_prof = _peek_session_header(path)
            if target_root is not None and peek_pr is not None:
                cand = _normalize_path_str(peek_pr)
                direct_match = cand == target_root or cand.startswith(target_root + "/")
                worktree_match = (
                    target_common is not None
                    and _cached_git_common_dir(peek_pr) == target_common
                )
                if not direct_match and not worktree_match:
                    continue
            if target_profile is not None and peek_prof is not None:
                if peek_prof.strip().lower() != target_profile:
                    continue

        info = _scan_session_file(path, threshold=threshold, now=now)

        if target_root is not None:
            session_pr = info.get("project_root")
            if not session_pr:
                continue
            cand = _normalize_path_str(session_pr)
            direct_match = cand == target_root or cand.startswith(target_root + "/")
            worktree_match = (
                target_common is not None
                and _cached_git_common_dir(session_pr) == target_common
            )
            if not direct_match and not worktree_match:
                continue

        if target_profile is not None:
            session_prof = info.get("profile")
            if not session_prof or session_prof.strip().lower() != target_profile:
                continue

        sessions.append(info)
        for model, count in info["model_counts"].items():
            model_distribution[model] = model_distribution.get(model, 0) + count

        if info["warning_severity"] == "critical":
            warnings.append(
                f"CRITICAL ({info['model_tier']}) marathon warning: session `{info['session_id']}` "
                f"({info['estimated_tokens']} est. tokens, {info['threshold_pct']}% of {info['effective_threshold']}, "
                f"idle={info['idle_minutes']}m, model={info['dominant_model']})"
            )
        elif info["warning_severity"] == "warn":
            warnings.append(
                f"Marathon warning ({info['model_tier']}): session `{info['session_id']}` "
                f"({info['estimated_tokens']} est. tokens, {info['threshold_pct']}% of {info['effective_threshold']}, "
                f"idle={info['idle_minutes']}m, model={info['dominant_model']})"
            )
        elif info["warning_severity"] == "info":
            warnings.append(
                f"Soft info ({info['model_tier']}): session `{info['session_id']}` "
                f"({info['estimated_tokens']} est. tokens, {info['threshold_pct']}% of {info['effective_threshold']}, "
                f"idle={info['idle_minutes']}m, model={info['dominant_model']})"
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
        "matched_count": len(sessions),
    }


def _event_tool_name(event: dict[str, Any]) -> str:
    for key in ("tool", "tool_name", "name", "event"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _event_command(event: dict[str, Any]) -> str:
    for key in ("command", "cmd"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    args = event.get("args")
    if isinstance(args, dict):
        for key in ("command", "cmd"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _is_filtered_hub_exec(event: dict[str, Any]) -> bool:
    if _event_tool_name(event) != "hub_exec":
        return False
    for flag in ("filtered", "truncated", "compressed", "filter_applied"):
        if flag in event:
            return bool(event[flag])
    omitted = event.get("omitted_lines")
    if isinstance(omitted, (int, float)) and omitted > 0:
        return True
    total = event.get("total_lines")
    returned = event.get("returned_lines")
    if isinstance(total, (int, float)) and isinstance(returned, (int, float)) and total > returned:
        return True
    return False


def _is_full_raw_dump(event: dict[str, Any]) -> bool:
    if _event_tool_name(event) != "hub_raw":
        return False
    if event.get("full_dump") is True or event.get("full") is True:
        return True
    if str(event.get("mode", "")).strip().lower() == "full":
        return True
    args = event.get("args") if isinstance(event.get("args"), dict) else {}
    start = event.get("start_line", args.get("start_line"))
    end = event.get("end_line", args.get("end_line"))
    max_lines = event.get("max_lines", args.get("max_lines"))
    return start is None and end is None and max_lines is None


def detect_compression_misses(events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Detect filtered `hub_exec` calls followed within 2 steps by same command or full `hub_raw` dump."""
    event_list = [e for e in events if isinstance(e, dict)]
    filtered_exec_count = 0
    misses: list[dict[str, Any]] = []

    for i, ev in enumerate(event_list):
        if not _is_filtered_hub_exec(ev):
            continue
        filtered_exec_count += 1
        cmd = _event_command(ev)
        upper = min(i + 3, len(event_list))
        for j in range(i + 1, upper):
            followup = event_list[j]
            f_tool = _event_tool_name(followup)
            f_cmd = _event_command(followup)
            reason: str | None = None
            if cmd and f_cmd == cmd and f_tool in ("hub_exec", "bash", "shell", "exec_command", "run_command"):
                reason = "repeated_command"
            elif _is_full_raw_dump(followup):
                reason = "full_raw_dump"
            if reason is not None:
                misses.append(
                    {
                        "index": i,
                        "followup_index": j,
                        "step_gap": j - i,
                        "command": cmd,
                        "reason": reason,
                        "followup_tool": f_tool,
                    }
                )
                break

    miss_count = len(misses)
    miss_rate = round(miss_count / filtered_exec_count, 4) if filtered_exec_count > 0 else 0.0
    return {
        "miss_count": miss_count,
        "filtered_exec_count": filtered_exec_count,
        "miss_rate": miss_rate,
        "misses": misses,
    }


def evaluate_burn_rate(
    step_tokens: Sequence[int | float],
    threshold_per_step: float = 12000,
    repeated_errors: int = 0,
) -> dict[str, Any]:
    """Evaluate token burn rate over the last 5 steps and detect repeated error loops."""
    numeric_tokens = [
        float(v)
        for v in step_tokens
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
    ]
    window = numeric_tokens[-5:]
    last_5_avg = round(sum(window) / len(window), 2) if window else 0.0
    burn_exceeded = bool(window) and last_5_avg > threshold_per_step
    rep_errors = int(repeated_errors)
    error_loop = rep_errors >= 3
    runaway_alert = burn_exceeded or error_loop

    reasons: list[str] = []
    if burn_exceeded:
        reasons.append("high_burn_rate")
    if error_loop:
        reasons.append("repeated_errors")

    return {
        "runaway_alert": runaway_alert,
        "last_5_avg": last_5_avg,
        "window_size": len(window),
        "threshold_per_step": threshold_per_step,
        "repeated_errors": rep_errors,
        "burn_exceeded": burn_exceeded,
        "error_loop": error_loop,
        "reasons": reasons,
    }


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    except OSError:
        return []
    return records


def build_project_report(project_root: str | Path = ".") -> dict[str, Any]:
    """Aggregate manifest, Net ROI, MCP tool usage, X-Ray, hooks, and graphify health for a project."""
    from collections import Counter

    from agent_hub.config import MANIFEST_FILENAME, PROJECT_HUB_DIR, get_hooks_log_path
    from agent_hub.project_graph import check_graphify_health
    from agent_hub.telemetry import compute_net_roi, entry_matches_project

    root_path = Path(project_root).expanduser().resolve()
    root_name = root_path.name.lower()

    manifest: dict[str, Any] = {}
    manifest_path = root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, json.JSONDecodeError):
            manifest = {}
    role_policies = manifest.get("role_policies") if isinstance(manifest.get("role_policies"), dict) else {}
    researcher_pol = role_policies.get("researcher") if isinstance(role_policies.get("researcher"), dict) else {}

    # Telemetry sources: project-local first (if present), plus global telemetry log filtered to this project.
    project_tel = root_path / ".agent-hub" / "telemetry.jsonl"
    global_tel = get_telemetry_log_path()
    telemetry_sources: list[str] = []
    tel_entries: list[dict[str, Any]] = []
    if project_tel.is_file():
        telemetry_sources.append(str(project_tel))
        tel_entries.extend(_read_jsonl_records(project_tel))
    if global_tel.is_file() and global_tel.resolve() != project_tel.resolve():
        telemetry_sources.append(str(global_tel))
        tel_entries.extend(
            entry
            for entry in _read_jsonl_records(global_tel)
            if entry_matches_project(entry, str(root_path))
        )

    roi_path = project_tel if project_tel.is_file() else global_tel
    net_roi = (
        compute_net_roi(project_root=root_path, log_path=roi_path)
        if roi_path.is_file()
        else {
            "gross_saved_chars": 0,
            "refetch_chars": 0,
            "net_saved_chars": 0,
            "refetch_ratio": 0.0,
            "status": "no_data",
        }
    )

    tool_counts: Counter[str] = Counter()
    cache_hits = 0
    step_tokens: list[float] = []
    for entry in tel_entries:
        tool_name = str(entry.get("tool") or entry.get("tool_name") or "").strip()
        if tool_name:
            tool_counts[tool_name] += 1
        if entry.get("cache_hit") is True:
            cache_hits += 1
        tok_out: int | float | None = None
        for tok_key in ("est_tokens_out", "out_tokens"):
            val = entry.get(tok_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                tok_out = val
                break
        if tok_out is None:
            ret_chars = entry.get("returned_chars")
            if isinstance(ret_chars, (int, float)) and not isinstance(ret_chars, bool) and ret_chars >= 0:
                tok_out = int(ret_chars) // 4
        if tok_out is not None:
            step_tokens.append(float(tok_out))

    total_calls = len(tel_entries)
    cache_hit_rate = round(cache_hits / total_calls, 4) if total_calls > 0 else 0.0

    xray = {
        "compression_misses": detect_compression_misses(tel_entries),
        "burn_rate": evaluate_burn_rate(step_tokens),
    }

    # Hooks summary (match via entry_matches_project with worktree rollup, or legacy basename fallback)
    hooks_path = get_hooks_log_path()
    hook_records = _read_jsonl_records(hooks_path)
    matched_hooks: list[dict[str, Any]] = []
    for rec in hook_records:
        rec_root = rec.get("project_root") or rec.get("cwd") or rec.get("project") or rec.get("root") or ""
        if isinstance(rec_root, str) and rec_root.strip():
            if entry_matches_project(rec, str(root_path)):
                matched_hooks.append(rec)
            continue
        cmd_text = str(rec.get("cmd") or rec.get("command") or "").lower()
        reason_text = str(rec.get("reason") or "").lower()
        if root_name and (root_name in cmd_text or root_name in reason_text):
            matched_hooks.append(rec)

    decisions: Counter[str] = Counter()
    rules: Counter[str] = Counter()
    session_start_chars: list[int] = []
    durations: list[float] = []
    latest_stop_test_status: str | None = None

    for rec in matched_hooks:
        dec = str(rec.get("decision") or "unknown")
        decisions[dec] += 1
        rule = rec.get("rule")
        if isinstance(rule, str) and rule.strip():
            rules[rule.strip()] += 1
        if rec.get("hook") == "SessionStart":
            cchars = rec.get("context_chars")
            if isinstance(cchars, (int, float)) and not isinstance(cchars, bool):
                session_start_chars.append(int(cchars))
        dur = rec.get("duration_ms")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
            durations.append(float(dur))
        if rec.get("hook") == "Stop":
            lts = rec.get("last_test_status")
            if isinstance(lts, str) and lts.strip():
                latest_stop_test_status = lts.strip()

    durations_sorted = sorted(durations)
    dur_p50 = durations_sorted[len(durations_sorted) // 2] if durations_sorted else None
    dur_max = durations_sorted[-1] if durations_sorted else None
    avg_ss_chars = round(sum(session_start_chars) / len(session_start_chars), 1) if session_start_chars else None

    graphify = check_graphify_health(root_path)

    return {
        "project": {
            "root": str(root_path),
            "tier": manifest.get("tier"),
            "preset": manifest.get("preset"),
            "session_start_mode": manifest.get("session_start_mode"),
            "researcher": {
                "defined": bool(researcher_pol),
                "read_only": researcher_pol.get("read_only") if researcher_pol else None,
                "optional": researcher_pol.get("optional") if researcher_pol else None,
            },
        },
        "telemetry": {
            "sources": telemetry_sources,
            "total_calls": total_calls,
            "net_roi": net_roi,
            "tool_counts": {
                "hub_read": tool_counts.get("hub_read", 0),
                "hub_exec": tool_counts.get("hub_exec", 0),
                "hub_search": tool_counts.get("hub_search", 0),
                "hub_project": tool_counts.get("hub_project", 0),
                "hub_raw": tool_counts.get("hub_raw", 0),
                **{k: v for k, v in tool_counts.items() if k not in {"hub_read", "hub_exec", "hub_search", "hub_project", "hub_raw"}},
            },
            "cache_hits": cache_hits,
            "cache_hit_rate": cache_hit_rate,
        },
        "xray": xray,
        "hooks": {
            "log_path": str(hooks_path),
            "total_events_global": len(hook_records),
            "matched_events": len(matched_hooks),
            "decisions": dict(decisions),
            "top_rules": [{"rule": k, "count": v} for k, v in rules.most_common(5)],
            "session_start_avg_context_chars": avg_ss_chars,
            "duration_ms_p50": dur_p50,
            "duration_ms_max": dur_max,
            "latest_stop_test_status": latest_stop_test_status,
        },
        "graphify": graphify,
    }
