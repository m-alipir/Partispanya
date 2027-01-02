"""Lightweight Starlette ASGI control center for agent-hub (`hub ui`).

Serves the single-file local dashboard and JSON API backed by the same
JSONL/JSON stores used by the MCP server and hooks. No background daemon
is left running when the server exits.
"""

from __future__ import annotations

import json
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Route

from agent_hub import __version__
from agent_hub.config import (
    PROJECT_HUB_DIR,
    MANIFEST_FILENAME,
    TIER_PRESETS,
    get_backups_dir,
    get_hooks_log_path,
    get_models_dir,
    get_orchestrator_lock,
    get_project_roles,
    get_registry_path,
    get_telemetry_log_path,
    load_project_config,
    set_orchestrator_lock,
    set_project_roles,
    set_project_max_workers,
    set_project_tier,
    validate_max_workers,
)
from agent_hub.session_xray import scan_sessions
from agent_hub.updater import check_for_updates
from agent_hub.state_manager import (
    _atomic_write_text,
    _safe_read_json,
    load_state,
    prepare_handoff,
    render_state_md,
    seal_checkpoint,
    update_state_fields,
)
from agent_hub.telemetry import _iter_jsonl, compute_net_roi, entry_matches_project, summarize_telemetry

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})


def _extract_hostname(host_header: str) -> str:
    raw = (host_header or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(f"//{raw}")
        return (parsed.hostname or "").lower()
    except ValueError:
        return ""


class _LocalMutationGuardMiddleware(BaseHTTPMiddleware):
    """Enforce localhost Host/Origin and JSON Content-Type on mutating requests."""

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if request.method.upper() in _MUTATING_METHODS:
            host = _extract_hostname(request.headers.get("host", ""))
            if host not in _LOCALHOST_HOSTS:
                return JSONResponse(
                    {"ok": False, "error": "Forbidden: non-localhost Host header."},
                    status_code=403,
                )
            origin = request.headers.get("origin")
            if origin is not None and origin.strip():
                try:
                    parsed_origin = urlparse(origin.strip())
                    origin_host = (parsed_origin.hostname or "").lower()
                    origin_scheme = (parsed_origin.scheme or "").lower()
                except ValueError:
                    origin_host = ""
                    origin_scheme = ""
                if origin_scheme not in ("http", "https") or origin_host not in _LOCALHOST_HOSTS:
                    return JSONResponse(
                        {"ok": False, "error": "Forbidden: non-localhost Origin header."},
                        status_code=403,
                    )
            content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return JSONResponse(
                    {"ok": False, "error": "Unsupported Media Type: expected application/json."},
                    status_code=415,
                )
        return await call_next(request)

UI_ASSETS_DIR = Path(__file__).resolve().parent / "ui_assets"
INDEX_HTML_PATH = UI_ASSETS_DIR / "index.html"


# ---------------------------------------------------------------------------
# Safe dynamic bridges for modules developed in parallel
# ---------------------------------------------------------------------------

def _safe_list_registered_projects() -> list[dict[str, Any]]:
    try:
        from agent_hub.project_graph import list_registered_projects  # type: ignore[attr-defined]

        result = list_registered_projects()
        if isinstance(result, list):
            return [_enrich_project_entry(item) for item in result if isinstance(item, dict)]
    except Exception:
        pass

    registry_path = get_registry_path()
    if not registry_path.is_file():
        return []
    raw = _safe_read_json(registry_path, None)
    if raw is None:
        return []

    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        items = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        if isinstance(raw.get("projects"), list):
            items = [x for x in raw["projects"] if isinstance(x, dict)]
        else:
            for root_str, meta in raw.items():
                if isinstance(meta, dict):
                    entry = dict(meta)
                    entry.setdefault("root", root_str)
                    items.append(entry)
    return [_enrich_project_entry(item) for item in items]


def _enrich_project_entry(entry: dict[str, Any]) -> dict[str, Any]:
    out = dict(entry)
    root_str = str(out.get("root") or out.get("path") or "")
    out.setdefault("root", root_str)
    if not root_str:
        return out

    root = Path(root_str)
    out.setdefault("name", root.name or root_str)
    manifest_path = root / PROJECT_HUB_DIR / MANIFEST_FILENAME
    if manifest_path.is_file():
        manifest = _safe_read_json(manifest_path, None)
        if isinstance(manifest, dict):
            out.setdefault("tier", manifest.get("tier", "small"))
            out.setdefault("source_file_count", manifest.get("source_file_count", 0))
            out.setdefault("last_activity_ts", manifest.get("last_activity_ts"))
            tier_name = str(out.get("tier") or "small")
            default_cap = TIER_PRESETS.get(tier_name, TIER_PRESETS["small"]).max_parallel_workers_cap  # type: ignore[arg-type]
            raw_hard = manifest.get("user_hard_limits") if isinstance(manifest.get("user_hard_limits"), dict) else {}
            raw_limits = manifest.get("limits") if isinstance(manifest.get("limits"), dict) else {}
            out.setdefault(
                "max_parallel_workers_cap",
                raw_hard.get("max_parallel_workers_cap", raw_limits.get("max_parallel_workers_cap", default_cap)),
            )

    if "tier" not in out:
        try:
            cfg = load_project_config(root)
            out["tier"] = cfg.tier
            out.setdefault("max_parallel_workers_cap", cfg.limits.max_parallel_workers_cap)
            out.setdefault("source_file_count", cfg.source_file_count)
        except Exception:
            out["tier"] = "small"
    if "max_parallel_workers_cap" not in out:
        tier_name = str(out.get("tier") or "small")
        out["max_parallel_workers_cap"] = TIER_PRESETS.get(
            tier_name, TIER_PRESETS["small"]  # type: ignore[arg-type]
        ).max_parallel_workers_cap
    if "strict_orchestrator_lock" not in out:
        out["strict_orchestrator_lock"] = get_orchestrator_lock(root)

    if "tasks_summary" not in out:
        tasks_path = root / PROJECT_HUB_DIR / "tasks.md"
        filtered_lines: list[str] = []
        if tasks_path.is_file():
            try:
                for ln in tasks_path.read_text(encoding="utf-8").splitlines():
                    s = ln.strip()
                    if not s or s.startswith("#"):
                        continue
                    if "populate architecture summary" in s.lower() and "arch.md" in s.lower():
                        continue
                    filtered_lines.append(s)
            except OSError:
                filtered_lines = []
        if filtered_lines:
            out["tasks_summary"] = filtered_lines[:5]
        else:
            fallback: list[str] = []
            state_path = root / PROJECT_HUB_DIR / "state.json"
            if state_path.is_file():
                state_data = _safe_read_json(state_path, None)
                if isinstance(state_data, dict):
                    active_task = state_data.get("active_task")
                    if isinstance(active_task, dict):
                        title = str(active_task.get("title") or "").strip()
                        if title:
                            fallback.append(title)
                    if not fallback:
                        next_q = state_data.get("next_queue")
                        if isinstance(next_q, list) and next_q:
                            first_item = next_q[0]
                            if isinstance(first_item, dict):
                                first_txt = str(first_item.get("title") or first_item.get("id") or "").strip()
                            else:
                                first_txt = str(first_item).strip()
                            if first_txt:
                                fallback.append(first_txt)
            out["tasks_summary"] = fallback or ["Henüz görev kaydı yok"]

    if "graph_ready" not in out:
        graph_candidates = [
            root / "graphify-out" / "graph.json",
            root / PROJECT_HUB_DIR / "graphify-out" / "graph.json",
        ]
        found = next((p for p in graph_candidates if p.is_file()), None)
        out["graph_ready"] = found is not None
        out["graph_path"] = str(found) if found else None

    return out


def _safe_register_project(root: str | Path) -> dict[str, Any] | None:
    try:
        from agent_hub.project_graph import register_project  # type: ignore[attr-defined]

        res = register_project(root)
        return res if isinstance(res, dict) else {"root": str(root)}
    except Exception:
        # Fallback: update local projects.json registry directly.
        root_path = Path(root).expanduser().resolve()
        cfg = load_project_config(root_path)
        registry_path = get_registry_path()
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = []
        if registry_path.is_file():
            raw = _safe_read_json(registry_path, None)
            if isinstance(raw, list):
                entries = [x for x in raw if isinstance(x, dict)]
            elif isinstance(raw, dict) and isinstance(raw.get("projects"), list):
                entries = [x for x in raw["projects"] if isinstance(x, dict)]
        new_entry = {
            "root": str(root_path),
            "name": root_path.name or str(root_path),
            "tier": cfg.tier,
            "source_file_count": cfg.source_file_count,
        }
        updated = [e for e in entries if str(e.get("root", "")).lower() != str(root_path).lower()]
        updated.append(new_entry)
        _atomic_write_text(
            registry_path,
            json.dumps(updated, indent=2, ensure_ascii=False) + "\n",
        )
        return new_entry


def _safe_refresh_graphify(root: str | Path) -> dict[str, Any]:
    try:
        from agent_hub.project_graph import refresh_graphify  # type: ignore[attr-defined]

        res = refresh_graphify(root)
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True, "result": res}
    except ImportError:
        return {
            "ok": False,
            "available": False,
            "message": "project_graph.refresh_graphify() henüz mevcut değil.",
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _call_sync_fn(candidates: tuple[str, ...], *args: Any, **kwargs: Any) -> tuple[bool, Any]:
    try:
        import agent_hub.sync_manager as sync_manager  # type: ignore[import-not-found]
    except ImportError:
        return False, None

    for name in candidates:
        fn = getattr(sync_manager, name, None)
        if callable(fn):
            return True, fn(*args, **kwargs)
    return False, None


def _default_sync_status() -> dict[str, Any]:
    backups_dir = get_backups_dir()
    backup_count = 0
    if backups_dir.is_dir():
        backup_count = sum(1 for p in backups_dir.iterdir() if p.is_file() or p.is_dir())

    return {
        "available": False,
        "backups_dir": str(backups_dir),
        "backup_count": backup_count,
        "adapters": [
            {"name": "Codex", "status": "unknown", "connected": False, "note": "sync_manager bekleniyor"},
            {"name": "Antigravity", "status": "unknown", "connected": False, "note": "sync_manager bekleniyor"},
            {"name": "OpenCode", "status": "unknown", "connected": False, "note": "sync_manager bekleniyor"},
        ],
    }


# ---------------------------------------------------------------------------
# Telemetry / stats helpers
# ---------------------------------------------------------------------------

def _parse_iso_ts(raw_ts: Any) -> datetime | None:
    if not raw_ts:
        return None
    text = str(raw_ts).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _build_pulse_summary(
    summary: dict[str, Any],
    telemetry_entries: list[dict[str, Any]],
    hooks: list[dict[str, Any]],
    net_roi: dict[str, Any],
    warnings: list[dict[str, str]],
    savings_ratio: float,
) -> dict[str, Any]:
    """Build a human-friendly status / mood snapshot answering 'What is Partispanya doing right now?'."""
    now = datetime.now(timezone.utc)
    recent_1h_calls = 0
    recent_1h_saved_chars = 0
    last_dt: datetime | None = None
    last_ts_str: str | None = None
    last_project = ""
    last_tool = ""

    for entry in telemetry_entries:
        dt = _parse_iso_ts(entry.get("ts"))
        if dt is not None:
            if last_dt is None or dt > last_dt:
                last_dt = dt
                last_ts_str = str(entry.get("ts"))
                last_project = Path(str(entry.get("project_root") or "")).name if entry.get("project_root") else ""
                last_tool = str(entry.get("tool") or "")
            if (now - dt).total_seconds() <= 3600:
                recent_1h_calls += 1
                raw = int(entry.get("raw_chars", 0) or 0)
                ret = int(entry.get("returned_chars", 0) or 0)
                recent_1h_saved_chars += int(entry.get("saved_chars", max(0, raw - ret)) or 0)

    for hook in hooks[-100:]:
        dt = _parse_iso_ts(hook.get("ts"))
        if dt is not None and (last_dt is None or dt > last_dt):
            last_dt = dt
            last_ts_str = str(hook.get("ts"))

    hook_decisions = summary.get("hook_decisions") or {}
    denied_count = int(hook_decisions.get("deny", 0) or 0) + int(hook_decisions.get("block", 0) or 0)
    overwritten_count = (
        int(hook_decisions.get("overwrite", 0) or 0)
        + int(hook_decisions.get("rewrite", 0) or 0)
        + int(hook_decisions.get("modify", 0) or 0)
    )
    bounced_count = int(hook_decisions.get("bounce", 0) or 0)
    interventions_count = denied_count + overwritten_count + bounced_count

    total_calls = int(summary.get("total_calls", 0) or 0)
    refetch_ratio_pct = round(float(net_roi.get("refetch_ratio", 0.0) or 0.0) * 100, 1)
    roi_status = str(net_roi.get("status") or "no_data")
    high_warnings = sum(1 for w in warnings if w.get("severity") == "high")
    idle_minutes = round((now - last_dt).total_seconds() / 60.0, 1) if last_dt is not None else None

    if total_calls == 0 and len(hooks) == 0:
        mood = "idle"
        label = "Beklemede"
        headline = "Henüz aktif ajan trafiği kaydedilmedi."
        summary_text = "Bir projede MCP araçları veya hook kalkanı çalıştığında canlı nabız burada görünecek."
    elif roi_status == "negative":
        mood = "alert"
        label = "Verimlilik Uyarısı"
        headline = "Geri okuma (refetch) maliyeti tasarrufu aştı."
        summary_text = (
            f"Refetch oranı %{refetch_ratio_pct}. Bazı büyük çıktılar kırpıldıktan sonra tekrar tam çekiliyor; "
            "proje vitesini (tier) veya okuma limitini gözden geçirin."
        )
    elif high_warnings > 0:
        mood = "watch"
        label = "Dikkat Gerekiyor"
        headline = f"{high_warnings} yüksek maliyetli çağrı tespit edildi, ancak genel tasarruf %{savings_ratio}."
        summary_text = (
            f"Toplam {total_calls:,} çağrıda ~{int(summary.get('estimated_tokens_saved', 0) or 0):,} token kurtarıldı "
            f"ve {interventions_count:,} kalkan müdahalesi yapıldı."
        )
    elif idle_minutes is not None and idle_minutes <= 15:
        mood = "active"
        label = "Aktif Koruma"
        headline = f"Partispanya şu an çalışıyor — %{savings_ratio} bağlam tasarrufu sağlanıyor."
        summary_text = (
            f"Son 1 saatte {recent_1h_calls:,} araç çağrısı işlendi (~{recent_1h_saved_chars // 4:,} token kurtarıldı). "
            f"Toplam {denied_count:,} engelleme ve {overwritten_count + bounced_count:,} yönlendirme/kırpma kaydedildi."
        )
    else:
        mood = "healthy"
        label = "Sakin & Verimli"
        headline = f"Sistem dengeli — genel tasarruf oranı %{savings_ratio}."
        summary_text = (
            f"Toplam {total_calls:,} araç çağrısında ~{int(summary.get('estimated_tokens_saved', 0) or 0):,} token kurtarıldı; "
            f"refetch oranı yalnızca %{refetch_ratio_pct}."
        )

    return {
        "mood": mood,
        "label": label,
        "headline": headline,
        "summary": summary_text,
        "last_activity_ts": last_ts_str,
        "idle_minutes": idle_minutes,
        "last_project": last_project,
        "last_tool": last_tool,
        "recent_1h_calls": recent_1h_calls,
        "recent_1h_saved_tokens": recent_1h_saved_chars // 4,
        "denied_count": denied_count,
        "overwritten_count": overwritten_count,
        "bounced_count": bounced_count,
        "interventions_count": interventions_count,
        "refetch_ratio_pct": refetch_ratio_pct,
        "net_roi_status": roi_status,
    }


def _build_recent_activity(telemetry_entries: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in reversed(telemetry_entries[-limit:]):
        raw = int(entry.get("raw_chars", 0) or 0)
        returned = int(entry.get("returned_chars", 0) or 0)
        saved = int(entry.get("saved_chars", max(0, raw - returned)) or 0)
        pct = round((saved / raw) * 100, 1) if raw > 0 else 0.0
        proj_root = str(entry.get("project_root") or "")
        proj_name = Path(proj_root).name if proj_root else ""
        items.append(
            {
                "ts": entry.get("ts"),
                "project_root": proj_root,
                "project_name": proj_name,
                "tool": str(entry.get("tool") or "unknown"),
                "raw_chars": raw,
                "returned_chars": returned,
                "saved_chars": saved,
                "savings_pct": pct,
                "cache_hit": bool(entry.get("cache_hit")),
                "is_refetch": bool(entry.get("is_refetch")),
                "duration_ms": entry.get("duration_ms"),
                "exit_code": entry.get("exit_code"),
                "cmd": entry.get("cmd"),
            }
        )
    return items


def _build_stats_payload(project: str | None = None) -> dict[str, Any]:
    active_project = project.strip() if isinstance(project, str) and project.strip().lower() not in ("", "all") else None
    hooks = _iter_jsonl(get_hooks_log_path())
    if active_project:
        hooks = [h for h in hooks if entry_matches_project(h, active_project)]
    recent_hooks = list(reversed(hooks[-50:]))

    telemetry_entries = _iter_jsonl(get_telemetry_log_path())
    if active_project:
        telemetry_entries = [e for e in telemetry_entries if entry_matches_project(e, active_project)]
    summary = summarize_telemetry(
        project=active_project,
        _entries=telemetry_entries,
        _hooks=hooks,
    )
    sorted_by_cost = sorted(
        telemetry_entries,
        key=lambda e: int(e.get("raw_chars", 0) or 0),
        reverse=True,
    )
    top_costly = sorted_by_cost[:10]

    warnings: list[dict[str, str]] = []
    for entry in top_costly[:5]:
        raw = int(entry.get("raw_chars", 0) or 0)
        returned = int(entry.get("returned_chars", 0) or 0)
        tool = str(entry.get("tool", "unknown"))
        model_hint = str(entry.get("model_hint", "unknown"))
        if raw >= 20_000 and returned >= raw * 0.6:
            warnings.append(
                {
                    "severity": "high",
                    "tool": tool,
                    "message": f"{tool} yüksek ham çıktı ({raw:,} karakter) ve düşük budama oranıyla döndü (model: {model_hint}).",
                }
            )
        elif raw >= 50_000:
            warnings.append(
                {
                    "severity": "medium",
                    "tool": tool,
                    "message": f"{tool} tek çağrıda {raw:,} ham karakter üretti (dönen: {returned:,}).",
                }
            )

    total_raw = int(summary.get("total_raw_chars", 0) or 0)
    total_saved = int(summary.get("total_saved_chars", 0) or 0)
    savings_ratio = round((total_saved / total_raw) * 100, 1) if total_raw > 0 else 0.0
    net_roi = compute_net_roi(project_root=active_project, _entries=telemetry_entries)
    pulse = _build_pulse_summary(
        summary=summary,
        telemetry_entries=telemetry_entries,
        hooks=hooks,
        net_roi=net_roi,
        warnings=warnings,
        savings_ratio=savings_ratio,
    )
    recent_activity = _build_recent_activity(telemetry_entries, limit=12)

    return {
        **summary,
        "savings_ratio_pct": savings_ratio,
        "net_roi": net_roi,
        "pulse": pulse,
        "recent_activity": recent_activity,
        "recent_hooks": recent_hooks,
        "top_costly": top_costly,
        "warnings": warnings,
    }


async def _read_json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------

async def handle_index(_request: Request) -> HTMLResponse:
    if INDEX_HTML_PATH.is_file():
        return HTMLResponse(INDEX_HTML_PATH.read_text(encoding="utf-8"))
    return HTMLResponse(
        "<h1>agent-hub UI asset missing</h1><p>Expected ui_assets/index.html</p>",
        status_code=500,
    )


async def handle_health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "agent-hub-ui", "version": __version__})


async def handle_version(request: Request) -> JSONResponse:
    force_raw = (request.query_params.get("force") or "").strip().lower()
    force = force_raw in {"1", "true", "yes"}
    return JSONResponse(check_for_updates(force=force))


async def handle_stats(request: Request) -> JSONResponse:
    project = (request.query_params.get("project") or "").strip() or None
    payload = await run_in_threadpool(_build_stats_payload, project)
    return JSONResponse(payload)


async def handle_list_projects(_request: Request) -> JSONResponse:
    projects = await run_in_threadpool(_safe_list_registered_projects)
    return JSONResponse({"projects": projects, "tiers": list(TIER_PRESETS.keys())})


async def handle_set_project_tier(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    tier = str(body.get("tier") or "").strip()
    if not root or tier not in TIER_PRESETS:
        return JSONResponse(
            {"ok": False, "error": f"Geçersiz istek. 'root' ve geçerli 'tier' ({list(TIER_PRESETS.keys())}) gerekli."},
            status_code=400,
        )
    try:
        updated = set_project_tier(root, tier)  # type: ignore[arg-type]
        _safe_register_project(updated.root)
        return JSONResponse(
            {
                "ok": True,
                "root": str(updated.root),
                "tier": updated.tier,
                "max_parallel_workers_cap": updated.limits.max_parallel_workers_cap,
                "source_file_count": updated.source_file_count,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_set_project_limits(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    if not root or "max_workers" not in body:
        return JSONResponse(
            {"ok": False, "error": "Geçersiz istek. 'root' ve 'max_workers' (1-16) gerekli."},
            status_code=400,
        )
    try:
        max_workers = validate_max_workers(body.get("max_workers"))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    try:
        updated = set_project_max_workers(root, max_workers, sync_codex=True)
        _safe_register_project(updated.root)
        return JSONResponse(
            {
                "ok": True,
                "root": str(updated.root),
                "tier": updated.tier,
                "max_parallel_workers_cap": updated.limits.max_parallel_workers_cap,
                "codex_config_path": str(updated.root / ".codex" / "config.toml"),
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_refresh_graphify(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    if not root:
        return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
    result = _safe_refresh_graphify(root)
    status = 200 if result.get("ok") or result.get("available") is False else 500
    return JSONResponse(result, status_code=status)


def _is_allowed_project_root(root_path: Path) -> bool:
    """Return True if `root_path` is registered or initialized with `.agent-hub/`."""
    try:
        resolved = root_path.expanduser().resolve()
    except OSError:
        return False
    if (resolved / PROJECT_HUB_DIR).is_dir():
        return True
    target_norm = str(resolved).lower()
    for entry in _safe_list_registered_projects():
        entry_root = entry.get("root")
        if not entry_root:
            continue
        try:
            if str(Path(str(entry_root)).expanduser().resolve()).lower() == target_norm:
                return True
        except OSError:
            continue
    return False


async def handle_get_project_roles(request: Request) -> JSONResponse:
    raw_root = (request.query_params.get("root") or "").strip()
    root_path = Path(raw_root).expanduser().resolve() if raw_root else Path.cwd().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        roles = get_project_roles(root_path)
        strict_lock = get_orchestrator_lock(root_path)
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "roles": roles,
                "strict_orchestrator_lock": strict_lock,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_orchestrator_lock(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    locked = body.get("locked")
    if not root or not isinstance(locked, bool):
        return JSONResponse(
            {"ok": False, "error": "'root' ve boolean 'locked' alanı gerekli."},
            status_code=400,
        )
    root_path = Path(root).expanduser().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        updated_locked = set_orchestrator_lock(root_path, locked)
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "strict_orchestrator_lock": updated_locked,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_roles(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    roles = body.get("roles")
    if not root or not isinstance(roles, dict):
        return JSONResponse(
            {"ok": False, "error": "'root' ve dict formatında 'roles' alanı gerekli."},
            status_code=400,
        )
    root_path = Path(root).expanduser().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        updated = set_project_roles(root_path, roles)
        return JSONResponse(
            {
                "ok": True,
                "root": str(updated.root),
                "roles": updated.resolved_roles(),
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


def _load_evidence_bundles(hub_dir: Path, limit: int = 10) -> list[dict[str, Any]]:
    evidence_dir = hub_dir / "evidence"
    if not evidence_dir.is_dir():
        return []
    files = sorted(
        (p for p in evidence_dir.glob("*.json") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:limit]
    bundles: list[dict[str, Any]] = []
    for path in files:
        data = _safe_read_json(path)
        if not isinstance(data, dict):
            continue
        item = dict(data)
        item.setdefault("file", path.name)
        bundles.append(item)
    return bundles


def _summarize_risk_map(hub_dir: Path) -> dict[str, Any]:
    risk_path = hub_dir / "risk-map.json"
    if not risk_path.is_file():
        return {"high": [], "critical": [], "total_flagged": 0}
    data = _safe_read_json(risk_path)
    high_items: list[dict[str, Any]] = []
    critical_items: list[dict[str, Any]] = []

    def _record(target: str, meta: Any) -> None:
        if isinstance(meta, str):
            level = meta.strip().lower()
            source = ""
        elif isinstance(meta, dict):
            level = str(meta.get("risk") or meta.get("level") or meta.get("severity") or "").strip().lower()
            source = str(meta.get("source") or "")
        else:
            return
        if level not in {"high", "critical"}:
            return
        entry: dict[str, Any] = {"path": target, "level": level}
        if source:
            entry["source"] = source
        if level == "critical":
            critical_items.append(entry)
        else:
            high_items.append(entry)

    if isinstance(data, dict):
        container = data.get("paths") or data.get("entries") or data.get("rules")
        if isinstance(container, dict):
            for k, v in container.items():
                _record(str(k), v)
        elif isinstance(container, list):
            for row in container:
                if isinstance(row, dict) and row.get("path"):
                    _record(str(row["path"]), row)
        else:
            for k, v in data.items():
                if isinstance(v, (str, dict)):
                    _record(str(k), v)
    elif isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and row.get("path"):
                _record(str(row["path"]), row)

    return {
        "high": high_items,
        "critical": critical_items,
        "total_flagged": len(high_items) + len(critical_items),
    }


def _summarize_path_collisions(hub_dir: Path) -> list[dict[str, Any]]:
    claims_path = hub_dir / "team-claims.json"
    if not claims_path.is_file():
        return []
    data = _safe_read_json(claims_path)
    if isinstance(data, dict) and isinstance(data.get("collisions"), list):
        return [c for c in data["collisions"] if isinstance(c, dict)]

    path_owners: dict[str, set[str]] = {}

    def _add(owner: str, paths: Any) -> None:
        if not owner:
            return
        if isinstance(paths, str):
            items = [paths]
        elif isinstance(paths, list):
            items = [str(p) for p in paths if p]
        else:
            return
        for p in items:
            norm = p.replace("\\", "/").strip()
            if norm:
                path_owners.setdefault(norm, set()).add(owner)

    if isinstance(data, dict):
        claims = data.get("claims")
        if isinstance(claims, dict):
            for owner, info in claims.items():
                if isinstance(info, dict):
                    _add(str(owner), info.get("paths") or info.get("files"))
                else:
                    _add(str(owner), info)
        elif isinstance(claims, list):
            for row in claims:
                if isinstance(row, dict):
                    owner = str(row.get("owner") or row.get("agent") or row.get("task_id") or "")
                    _add(owner, row.get("paths") or row.get("files") or row.get("path"))
    elif isinstance(data, list):
        for row in data:
            if isinstance(row, dict):
                owner = str(row.get("owner") or row.get("agent") or row.get("task_id") or "")
                _add(owner, row.get("paths") or row.get("files") or row.get("path"))

    return [
        {"path": p, "owners": sorted(owners)}
        for p, owners in sorted(path_owners.items())
        if len(owners) > 1
    ]


async def handle_get_project_inbox(request: Request) -> JSONResponse:
    raw_root = (request.query_params.get("root") or "").strip()
    root_path = Path(raw_root).expanduser().resolve() if raw_root else Path.cwd().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        hub_dir = root_path / PROJECT_HUB_DIR
        state = load_state(root_path)
        active_task = state.get("active_task") if isinstance(state.get("active_task"), dict) else {}
        evidence_bundles = _load_evidence_bundles(hub_dir)
        risk_summary = _summarize_risk_map(hub_dir)
        path_collisions = _summarize_path_collisions(hub_dir)
        net_roi = compute_net_roi(project_root=root_path)

        active_status = str(active_task.get("status") or "").strip().lower()
        needs_human_review = bool(
            state.get("needs_human_review")
            or active_task.get("needs_human_review")
            or active_status in {"blocked", "needs_human_review"}
            or risk_summary["total_flagged"] > 0
            or bool(path_collisions)
            or any(
                bool(b.get("needs_human_review"))
                or bool(b.get("test_tamper_risk"))
                or str(b.get("status") or "").strip().lower()
                in {"needs_review", "needs_human_review", "failed", "blocked"}
                for b in evidence_bundles
            )
        )
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "needs_human_review": needs_human_review,
                "active_task": {
                    "id": active_task.get("id", ""),
                    "title": active_task.get("title", ""),
                    "status": active_task.get("status", ""),
                    "retry": active_task.get("retry", 0),
                }
                if active_task
                else {},
                "evidence_bundles": evidence_bundles,
                "net_roi": net_roi,
                "risk_summary": risk_summary,
                "path_collisions": path_collisions,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_get_project_state(request: Request) -> JSONResponse:
    raw_root = (request.query_params.get("root") or "").strip()
    root_path = Path(raw_root).expanduser().resolve() if raw_root else Path.cwd().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        state = load_state(root_path)
        state_md = render_state_md(state)
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "state": state,
                "state_md": state_md,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_state(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    if not root:
        return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
    root_path = Path(root).expanduser().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        kwargs: dict[str, Any] = {}
        if "locked_decisions" in body and isinstance(body["locked_decisions"], list):
            kwargs["locked_decisions"] = body["locked_decisions"]
        if "active_task" in body and isinstance(body["active_task"], dict):
            kwargs["active_task"] = body["active_task"]
        if "next_queue" in body and isinstance(body["next_queue"], list):
            kwargs["next_queue"] = body["next_queue"]
        if kwargs:
            state = update_state_fields(root_path, **kwargs)
        else:
            state = load_state(root_path)
        if bool(body.get("seal")):
            state = seal_checkpoint(root_path)
        state_md = render_state_md(state)
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "state": state,
                "state_md": state_md,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_sessions_xray(request: Request) -> JSONResponse:
    raw_root = (request.query_params.get("root") or "").strip() or None
    try:
        if raw_root and raw_root.lower() != "all":
            result = await run_in_threadpool(scan_sessions, raw_root, None, 25, raw_root)
        else:
            result = await run_in_threadpool(scan_sessions, None, None, 25, None)
        return JSONResponse({"ok": True, **result})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_sessions_handoff(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    raw_root = str(body.get("root") or "").strip() or None
    platform = str(body.get("platform") or "codex").strip() or "codex"
    try:
        result = prepare_handoff(root=raw_root, platform=platform)
        state_md = render_state_md(result["state"]) if isinstance(result.get("state"), dict) else ""
        return JSONResponse({"ok": True, **result, "state_md": state_md})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_sync_status(_request: Request) -> JSONResponse:
    ok, res = _call_sync_fn(("get_sync_status", "sync_status", "status"))
    if ok and isinstance(res, dict):
        payload = {"ok": True, "available": True, **res}
        if "backup_count" not in payload and isinstance(payload.get("backups"), list):
            payload["backup_count"] = len(payload["backups"])
        return JSONResponse(payload)
    return JSONResponse({"ok": True, **_default_sync_status()})


async def handle_sync_preview(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    dry_run_arg = body if body else None
    ok, res = _call_sync_fn(
        ("preview_sync", "sync_preview", "preview_changes", "preview"),
        dry_run_arg,
    ) if dry_run_arg else _call_sync_fn(("preview_sync", "sync_preview", "preview_changes", "preview"))
    if ok:
        if isinstance(res, dict):
            return JSONResponse({"ok": True, **res})
        return JSONResponse({"ok": True, "diff": str(res)})
    return JSONResponse(
        {
            "ok": False,
            "available": False,
            "diff": "",
            "message": "sync_manager önizleme fonksiyonu henüz mevcut değil.",
        }
    )


async def handle_sync_apply(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    ok, res = _call_sync_fn(
        ("apply_sync", "sync_apply", "apply_changes", "apply"),
        body,
    ) if body else _call_sync_fn(("apply_sync", "sync_apply", "apply_changes", "apply"))
    if ok:
        if isinstance(res, dict):
            return JSONResponse({"ok": True, **res})
        return JSONResponse({"ok": True, "result": res})
    return JSONResponse(
        {
            "ok": False,
            "available": False,
            "message": "sync_manager apply fonksiyonu henüz mevcut değil.",
        }
    )


async def handle_sync_rollback(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    ok, res = _call_sync_fn(
        ("rollback_sync", "sync_rollback", "rollback_last", "rollback"),
        body,
    ) if body else _call_sync_fn(("rollback_sync", "sync_rollback", "rollback_last", "rollback"))
    if ok:
        if isinstance(res, dict):
            return JSONResponse({"ok": True, **res})
        return JSONResponse({"ok": True, "result": res})
    return JSONResponse(
        {
            "ok": False,
            "available": False,
            "message": "sync_manager rollback fonksiyonu henüz mevcut değil.",
        }
    )


async def handle_support_bundle(request: Request) -> FileResponse | JSONResponse:
    """Create a redacted diagnostic .zip bundle and serve it for download."""
    from agent_hub.support_bundle import create_support_bundle

    project_param = (request.query_params.get("project") or ".").strip() or "."
    try:
        res = await run_in_threadpool(create_support_bundle, project_param)
        bundle_path = Path(res["bundle_path"])
        if request.query_params.get("meta") == "1":
            return JSONResponse(res)
        return FileResponse(
            path=str(bundle_path),
            filename=bundle_path.name,
            media_type="application/zip",
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


async def handle_get_project_lessons(request: Request) -> JSONResponse:
    """Return lessons.md status, inbox count, consolidation due state, and any staged diff."""
    from agent_hub.lessons import (
        MAX_LESSONS_CHARS,
        check_consolidation_due,
        get_lessons_staged_path,
        list_lessons_inbox,
        read_lessons_md,
    )

    root = (request.query_params.get("root") or "").strip()
    scope = (request.query_params.get("scope") or "project").strip().lower()
    if scope not in ("project", "global"):
        scope = "project"
    root_path: Path | None = None
    if scope == "project":
        if not root:
            return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
        root_path = Path(root).expanduser().resolve()
        if not _is_allowed_project_root(root_path):
            return JSONResponse(
                {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
                status_code=403,
            )
    try:
        current = await run_in_threadpool(read_lessons_md, root_path, scope=scope)
        inbox = await run_in_threadpool(list_lessons_inbox, root_path, scope=scope)
        due = await run_in_threadpool(check_consolidation_due, root_path, scope=scope)
        staged_path = get_lessons_staged_path(root_path, scope=scope)
        staged = _safe_read_json(staged_path, None) if staged_path.is_file() else None
        return JSONResponse(
            {
                "ok": True,
                "scope": scope,
                "root": str(root_path) if root_path else "",
                "max_chars": MAX_LESSONS_CHARS,
                "chars": current.get("chars", 0),
                "text": current.get("text", ""),
                "entries_count": len(current.get("entries") or []),
                "inbox_count": len(inbox),
                "inbox_preview": inbox[-10:],
                "consolidation_due": due,
                "staged": {
                    "has_staged": isinstance(staged, dict) and bool(staged.get("proposed_text")),
                    "diff": (staged.get("diff") or "") if isinstance(staged, dict) else "",
                    "proposed_chars": (staged.get("proposed_chars") or 0) if isinstance(staged, dict) else 0,
                    "created_at": (staged.get("created_at") or "") if isinstance(staged, dict) else "",
                },
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_lessons_compact(request: Request) -> JSONResponse:
    """Stage a <=5000-char compaction diff for user review without overwriting lessons.md."""
    from agent_hub.lessons import prepare_compaction

    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    scope = str(body.get("scope") or "project").strip().lower()
    if scope not in ("project", "global"):
        scope = "project"
    root_path: Path | None = None
    if scope == "project":
        if not root:
            return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
        root_path = Path(root).expanduser().resolve()
        if not _is_allowed_project_root(root_path):
            return JSONResponse(
                {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
                status_code=403,
            )
    try:
        res = await run_in_threadpool(prepare_compaction, root_path, scope=scope)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_lessons_apply(request: Request) -> JSONResponse:
    """Apply previously staged compaction diff with automatic lessons-history backup."""
    from agent_hub.lessons import apply_staged_compaction

    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    scope = str(body.get("scope") or "project").strip().lower()
    if scope not in ("project", "global"):
        scope = "project"
    root_path: Path | None = None
    if scope == "project":
        if not root:
            return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
        root_path = Path(root).expanduser().resolve()
        if not _is_allowed_project_root(root_path):
            return JSONResponse(
                {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
                status_code=403,
            )
    try:
        res = await run_in_threadpool(apply_staged_compaction, root_path, scope=scope)
        status = 200 if res.get("ok") else 400
        return JSONResponse(res, status_code=status)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_lessons_rollback(request: Request) -> JSONResponse:
    """Restore the most recent lessons-history snapshot."""
    from agent_hub.lessons import rollback_lessons

    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    scope = str(body.get("scope") or "project").strip().lower()
    if scope not in ("project", "global"):
        scope = "project"
    root_path: Path | None = None
    if scope == "project":
        if not root:
            return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
        root_path = Path(root).expanduser().resolve()
        if not _is_allowed_project_root(root_path):
            return JSONResponse(
                {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
                status_code=403,
            )
    try:
        res = await run_in_threadpool(rollback_lessons, root_path, scope=scope)
        status = 200 if res.get("ok") else 400
        return JSONResponse(res, status_code=status)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_get_project_task_board(request: Request) -> JSONResponse:
    """Return experimental SQLite Task Board flag state and current board summary."""
    from agent_hub.task_board import get_board_status, is_experimental_board_enabled

    root = (request.query_params.get("root") or "").strip()
    if not root:
        return JSONResponse({"ok": False, "error": "'root' alanı gerekli."}, status_code=400)
    root_path = Path(root).expanduser().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        flag_info = await run_in_threadpool(is_experimental_board_enabled, root_path)
        board = await run_in_threadpool(get_board_status, root_path)
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "experimental": flag_info,
                "board": board,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_project_task_board_toggle(request: Request) -> JSONResponse:
    """Enable or disable experimental SQLite Task Board (large/massive tiers only)."""
    from agent_hub.task_board import get_board_status, set_experimental_board_enabled

    body = await _read_json_body(request)
    root = str(body.get("root") or "").strip()
    if not root or "enabled" not in body:
        return JSONResponse({"ok": False, "error": "'root' ve 'enabled' gerekli."}, status_code=400)
    root_path = Path(root).expanduser().resolve()
    if not _is_allowed_project_root(root_path):
        return JSONResponse(
            {"ok": False, "error": "Root is not registered or initialized with .agent-hub."},
            status_code=403,
        )
    try:
        flag_info = await run_in_threadpool(set_experimental_board_enabled, root_path, bool(body["enabled"]))
        board = await run_in_threadpool(get_board_status, root_path)
        return JSONResponse(
            {
                "ok": True,
                "root": str(root_path),
                "experimental": flag_info,
                "board": board,
            }
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_get_telemetry_config(request: Request) -> JSONResponse:
    """Return transparent opt-in usage telemetry status and local dry-run payload preview."""
    from agent_hub.usage_telemetry import get_telemetry_status

    raw_root = (request.query_params.get("root") or "").strip() or None
    try:
        status = await run_in_threadpool(get_telemetry_status, raw_root)
        return JSONResponse({"ok": True, **status})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_post_telemetry_config(request: Request) -> JSONResponse:
    """Update opt-in usage telemetry consent flags."""
    from agent_hub.usage_telemetry import get_telemetry_status, set_telemetry_consent

    body = await _read_json_body(request)
    install_ping = bool(body["install_ping"]) if "install_ping" in body else None
    daily_metrics = bool(body["daily_metrics"]) if "daily_metrics" in body else None
    raw_root = str(body.get("root") or "").strip() or None
    try:
        await run_in_threadpool(
            set_telemetry_consent,
            install_ping=install_ping,
            daily_metrics=daily_metrics,
        )
        status = await run_in_threadpool(get_telemetry_status, raw_root)
        return JSONResponse({"ok": True, **status})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def handle_get_preferences(_request: Request) -> JSONResponse:
    """Return global UI/CLI language preference and detected OS language."""
    from agent_hub.config import (
        SUPPORTED_LANGUAGES,
        detect_system_language,
        get_effective_language,
        load_global_config,
    )

    cfg = await run_in_threadpool(load_global_config)
    detected = await run_in_threadpool(detect_system_language)
    effective = get_effective_language(cfg)
    return JSONResponse(
        {
            "ok": True,
            "language": cfg.get("language", "auto"),
            "effective_language": effective,
            "detected_language": detected,
            "supported_languages": list(SUPPORTED_LANGUAGES),
        }
    )


async def handle_post_preferences(request: Request) -> JSONResponse:
    """Update global UI/CLI language preference ('auto', 'en', or 'tr')."""
    from agent_hub.config import (
        SUPPORTED_LANGUAGES,
        detect_system_language,
        get_effective_language,
        set_language,
    )

    body = await _read_json_body(request)
    lang = str(body.get("language") or "").strip().lower()
    try:
        cfg = await run_in_threadpool(set_language, lang)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    detected = await run_in_threadpool(detect_system_language)
    return JSONResponse(
        {
            "ok": True,
            "language": cfg.get("language", "auto"),
            "effective_language": get_effective_language(cfg),
            "detected_language": detected,
            "supported_languages": list(SUPPORTED_LANGUAGES),
        }
    )


def create_app() -> Starlette:
    """Create and configure the Starlette ASGI application for agent-hub UI."""
    routes = [
        Route("/", handle_index, methods=["GET"]),
        Route("/api/health", handle_health, methods=["GET"]),
        Route("/api/version", handle_version, methods=["GET"]),
        Route("/api/preferences", handle_get_preferences, methods=["GET"]),
        Route("/api/preferences", handle_post_preferences, methods=["POST"]),
        Route("/api/stats", handle_stats, methods=["GET"]),
        Route("/api/bundle", handle_support_bundle, methods=["GET"]),
        Route("/api/telemetry/config", handle_get_telemetry_config, methods=["GET"]),
        Route("/api/telemetry/config", handle_post_telemetry_config, methods=["POST"]),
        Route("/api/projects", handle_list_projects, methods=["GET"]),
        Route("/api/projects/tier", handle_set_project_tier, methods=["POST"]),
        Route("/api/projects/limits", handle_set_project_limits, methods=["POST"]),
        Route("/api/projects/graphify", handle_refresh_graphify, methods=["POST"]),
        Route("/api/projects/roles", handle_get_project_roles, methods=["GET"]),
        Route("/api/projects/roles", handle_post_project_roles, methods=["POST"]),
        Route("/api/projects/orchestrator-lock", handle_post_project_orchestrator_lock, methods=["POST"]),
        Route("/api/projects/state", handle_get_project_state, methods=["GET"]),
        Route("/api/projects/state", handle_post_project_state, methods=["POST"]),
        Route("/api/projects/inbox", handle_get_project_inbox, methods=["GET"]),
        Route("/api/projects/lessons", handle_get_project_lessons, methods=["GET"]),
        Route("/api/projects/lessons/compact", handle_post_project_lessons_compact, methods=["POST"]),
        Route("/api/projects/lessons/apply", handle_post_project_lessons_apply, methods=["POST"]),
        Route("/api/projects/lessons/rollback", handle_post_project_lessons_rollback, methods=["POST"]),
        Route("/api/projects/task-board", handle_get_project_task_board, methods=["GET"]),
        Route("/api/projects/task-board/toggle", handle_post_project_task_board_toggle, methods=["POST"]),
        Route("/api/sessions/xray", handle_sessions_xray, methods=["GET"]),
        Route("/api/sessions/handoff", handle_sessions_handoff, methods=["POST"]),
        Route("/api/sync/status", handle_sync_status, methods=["GET"]),
        Route("/api/sync/preview", handle_sync_preview, methods=["POST"]),
        Route("/api/sync/apply", handle_sync_apply, methods=["POST"]),
        Route("/api/sync/rollback", handle_sync_rollback, methods=["POST"]),
    ]
    return Starlette(
        debug=False,
        routes=routes,
        middleware=[Middleware(_LocalMutationGuardMiddleware)],
    )


def start_ui_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> None:
    """Run the local UI server in the foreground; exits cleanly without background daemons."""
    import uvicorn

    url = f"http://{host}:{port}/"
    if open_browser:
        timer = threading.Timer(0.6, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()

    app = create_app()
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    start_ui_server()
