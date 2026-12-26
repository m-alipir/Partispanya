"""Lightweight Starlette ASGI control center for agent-hub (`hub ui`).

Serves the single-file local dashboard and JSON API backed by the same
JSONL/JSON stores used by the MCP server and hooks. No background daemon
is left running when the server exits.
"""

from __future__ import annotations

import json
import threading
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from agent_hub.config import (
    PROJECT_HUB_DIR,
    MANIFEST_FILENAME,
    TIER_PRESETS,
    get_backups_dir,
    get_hooks_log_path,
    get_models_dir,
    get_project_roles,
    get_registry_path,
    get_telemetry_log_path,
    load_project_config,
    set_project_roles,
    set_project_tier,
)
from agent_hub.session_xray import scan_sessions
from agent_hub.state_manager import (
    _atomic_write_text,
    _safe_read_json,
    load_state,
    prepare_handoff,
    render_state_md,
    seal_checkpoint,
    update_state_fields,
)
from agent_hub.telemetry import _iter_jsonl, compute_net_roi, summarize_telemetry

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

_DEFAULT_ROUTER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "routing_mode": "signal_native",
    "confidence_threshold": 0.65,
    "small_file_limit": 3,
    "large_file_limit": 15,
    "tier_models": {
        "small": "flash",
        "medium": "default",
        "large": "pro",
    },
    "weights": {
        "code_edit": 1.0,
        "multi_file": 1.2,
        "architecture": 1.5,
        "debug": 1.1,
    },
}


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

    if "tier" not in out:
        try:
            cfg = load_project_config(root)
            out["tier"] = cfg.tier
            out.setdefault("source_file_count", cfg.source_file_count)
        except Exception:
            out["tier"] = "small"

    if "tasks_summary" not in out:
        tasks_path = root / PROJECT_HUB_DIR / "tasks.md"
        if tasks_path.is_file():
            try:
                lines = [
                    ln.strip()
                    for ln in tasks_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip() and not ln.strip().startswith("#")
                ]
                out["tasks_summary"] = lines[:5]
            except OSError:
                out["tasks_summary"] = []
        else:
            out["tasks_summary"] = []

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


def _router_config_path() -> Path:
    return get_models_dir() / "router_config.json"


def _safe_load_router_config() -> dict[str, Any]:
    try:
        from agent_hub.decision_router import load_router_config  # type: ignore[import-not-found]

        cfg = load_router_config()
        if isinstance(cfg, dict):
            return cfg
    except Exception:
        pass

    cfg_path = _router_config_path()
    if cfg_path.is_file():
        raw = _safe_read_json(cfg_path, None)
        if isinstance(raw, dict):
            merged = dict(_DEFAULT_ROUTER_CONFIG)
            merged.update(raw)
            return merged
    return dict(_DEFAULT_ROUTER_CONFIG)


def _safe_save_router_config(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        from agent_hub.decision_router import save_router_config  # type: ignore[import-not-found]

        res = save_router_config(payload)
        if isinstance(res, dict):
            return {"ok": True, "config": res}
        return {"ok": True, "config": payload}
    except Exception:
        pass

    cfg_path = _router_config_path()
    merged = _safe_load_router_config()
    merged.update(payload)
    _atomic_write_text(
        cfg_path,
        json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
    )
    return {"ok": True, "config": merged, "fallback": True}


def _safe_classify_task(
    prompt: str,
    file_count: int,
    retry_count: int = 0,
    platform: str = "codex",
    project_root: str | None = None,
) -> dict[str, Any]:
    try:
        from agent_hub.decision_router import classify_task  # type: ignore[import-not-found]

        res = classify_task(
            prompt=prompt,
            file_count=file_count,
            retry_count=retry_count,
            platform=platform,
            project_root=project_root,
        )
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True, "decision": str(res)}
    except Exception:
        pass

    cfg = _safe_load_router_config()
    text = (prompt or "").lower()
    small_lim = int(cfg.get("small_file_limit", 3) or 3)
    large_lim = int(cfg.get("large_file_limit", 15) or 15)
    tier_models = cfg.get("tier_models", _DEFAULT_ROUTER_CONFIG["tier_models"])

    arch_kw = ("mimari", "architect", "refactor", "migration", "security", "güvenlik", "redesign", "sistem")
    debug_kw = ("bug", "hata", "fix", "error", "crash", "debug", "test", "fail")

    if file_count >= large_lim or any(k in text for k in arch_kw):
        tier = "large"
        confidence = 0.82
        reason = "Çoklu dosya veya mimari/kritik anahtar kelime tespit edildi (fallback)."
    elif file_count > small_lim or any(k in text for k in debug_kw):
        tier = "medium"
        confidence = 0.71
        reason = "Orta ölçekli görev veya hata ayıklama sinyali (fallback)."
    else:
        tier = "small"
        confidence = 0.88
        reason = "Dar kapsamlı görev / düşük dosya sayısı (fallback)."

    return {
        "ok": True,
        "fallback": True,
        "tier": tier,
        "model": tier_models.get(tier, "default"),
        "confidence": confidence,
        "reason": reason,
        "file_count": file_count,
    }


def _safe_train_model(embedding_model: str | None = None) -> dict[str, Any]:
    try:
        from agent_hub.trainer import train_decision_model  # type: ignore[import-not-found]

        kwargs: dict[str, Any] = {}
        if embedding_model:
            kwargs["embedding_model"] = embedding_model
        res = train_decision_model(**kwargs)
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True, "result": res}
    except ImportError:
        entries = _iter_jsonl(get_telemetry_log_path())
        return {
            "ok": False,
            "available": False,
            "samples": len(entries),
            "message": "trainer.train_decision_model() modülü henüz kurulmadı.",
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

def _build_stats_payload() -> dict[str, Any]:
    summary = summarize_telemetry()
    hooks = _iter_jsonl(get_hooks_log_path())
    recent_hooks = list(reversed(hooks[-50:]))

    telemetry_entries = _iter_jsonl(get_telemetry_log_path())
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

    return {
        **summary,
        "savings_ratio_pct": savings_ratio,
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
    return JSONResponse({"status": "ok", "service": "agent-hub-ui"})


async def handle_stats(_request: Request) -> JSONResponse:
    return JSONResponse(_build_stats_payload())


async def handle_list_projects(_request: Request) -> JSONResponse:
    return JSONResponse({"projects": _safe_list_registered_projects(), "tiers": list(TIER_PRESETS.keys())})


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
                "source_file_count": updated.source_file_count,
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
        return JSONResponse({"ok": True, "root": str(root_path), "roles": roles})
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
        result = scan_sessions(root=raw_root)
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


async def handle_get_router_config(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "config": _safe_load_router_config()})


async def handle_post_router_config(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    if not body:
        return JSONResponse({"ok": False, "error": "Boş konfigürasyon gönderildi."}, status_code=400)
    return JSONResponse(_safe_save_router_config(body))


async def handle_router_simulate(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    prompt = str(body.get("prompt") or "")
    try:
        file_count = max(0, int(body.get("file_count", 0) or 0))
    except (TypeError, ValueError):
        file_count = 0
    try:
        retry_count = max(0, int(body.get("retry_count", 0) or 0))
    except (TypeError, ValueError):
        retry_count = 0
    platform = str(body.get("platform") or "codex").strip() or "codex"
    project_root = str(body.get("project_root") or "").strip() or None
    return JSONResponse(
        _safe_classify_task(
            prompt,
            file_count,
            retry_count=retry_count,
            platform=platform,
            project_root=project_root,
        )
    )


async def handle_router_train(request: Request) -> JSONResponse:
    body = await _read_json_body(request)
    emb_model = str(body.get("embedding_model") or "").strip() or None
    return JSONResponse(_safe_train_model(embedding_model=emb_model))


async def handle_router_get_outcomes(request: Request) -> JSONResponse:
    from agent_hub.telemetry import load_routing_outcomes

    try:
        limit = max(1, min(1000, int(request.query_params.get("limit", "100"))))
    except (TypeError, ValueError):
        limit = 100
    items = load_routing_outcomes(limit=limit)
    return JSONResponse({"ok": True, "count": len(items), "outcomes": items})


async def handle_router_post_outcome(request: Request) -> JSONResponse:
    from agent_hub.telemetry import log_routing_outcome

    body = await _read_json_body(request)
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        return JSONResponse({"ok": False, "error": "prompt alanı gerekli."}, status_code=400)
    resolved_delegate_raw = body.get("resolved_delegate")
    resolved_delegate = bool(resolved_delegate_raw) if isinstance(resolved_delegate_raw, bool) else None
    record = log_routing_outcome(
        prompt=prompt,
        chosen_role=str(body.get("chosen_role") or body.get("role") or "worker"),
        test_status=str(body.get("test_status") or "UNKNOWN"),
        predicted_category=str(body.get("predicted_category") or ""),
        retry_count=int(body.get("retry_count", 0) or 0),
        file_count=int(body.get("file_count", 0) or 0),
        tier=str(body.get("tier") or "medium"),
        resolved_category=body.get("resolved_category"),
        resolved_delegate=resolved_delegate,
        model_used=str(body.get("model_used") or ""),
        tokens_used=int(body.get("tokens_used", 0) or 0),
        source="ui",
    )
    return JSONResponse({"ok": True, "outcome": record})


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


def create_app() -> Starlette:
    """Create and configure the Starlette ASGI application for agent-hub UI."""
    routes = [
        Route("/", handle_index, methods=["GET"]),
        Route("/api/health", handle_health, methods=["GET"]),
        Route("/api/stats", handle_stats, methods=["GET"]),
        Route("/api/projects", handle_list_projects, methods=["GET"]),
        Route("/api/projects/tier", handle_set_project_tier, methods=["POST"]),
        Route("/api/projects/graphify", handle_refresh_graphify, methods=["POST"]),
        Route("/api/projects/roles", handle_get_project_roles, methods=["GET"]),
        Route("/api/projects/roles", handle_post_project_roles, methods=["POST"]),
        Route("/api/projects/state", handle_get_project_state, methods=["GET"]),
        Route("/api/projects/state", handle_post_project_state, methods=["POST"]),
        Route("/api/projects/inbox", handle_get_project_inbox, methods=["GET"]),
        Route("/api/sessions/xray", handle_sessions_xray, methods=["GET"]),
        Route("/api/sessions/handoff", handle_sessions_handoff, methods=["POST"]),
        Route("/api/router/config", handle_get_router_config, methods=["GET"]),
        Route("/api/router/config", handle_post_router_config, methods=["POST"]),
        Route("/api/router/simulate", handle_router_simulate, methods=["POST"]),
        Route("/api/router/train", handle_router_train, methods=["POST"]),
        Route("/api/router/outcomes", handle_router_get_outcomes, methods=["GET"]),
        Route("/api/router/outcome", handle_router_post_outcome, methods=["POST"]),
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
