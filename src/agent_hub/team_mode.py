"""Optional team coordination mode (`.agent-hub/team-claims.json`).

Defaults to Solo Mode (`enabled=False`, zero network/subprocess calls).
When `enabled=True`, optionally mirrors read-only claims from `gh` if available;
offline or failed `gh` calls degrade gracefully with `stale=True`.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from agent_hub.config import MANIFEST_FILENAME, PROJECT_HUB_DIR
from agent_hub.exec_filter import redact_secrets
from agent_hub.state_manager import _atomic_write_text, _resolve_root, _safe_read_json

SCHEMA_VERSION = 1
TEAM_CLAIMS_FILENAME = "team-claims.json"
CLAIM_LABEL_PREFIX = "agent-hub-claim:"

# Extra secret patterns beyond exec_filter.redact_secrets
_EXTRA_SECRET_RE = re.compile(
    r"(?:"
    r"\bgh[opsu]_[A-Za-z0-9]{20,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    r"|\bAIza[0-9A-Za-z_-]{20,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r")"
)

# Absolute home directory path patterns (Windows, macOS, Linux)
_WIN_HOME_RE = re.compile(r"(?i)\b[A-Z]:\\Users\\[^\\/\s\"']+")
_WIN_HOME_POSIX_RE = re.compile(r"(?i)\b[A-Z]:/Users/[^\\/\s\"']+")
_MAC_HOME_RE = re.compile(r"/Users/[^/\s\"']+")
_LINUX_HOME_RE = re.compile(r"/home/[^/\s\"']+")
_ROOT_HOME_RE = re.compile(r"(?<![A-Za-z0-9._-])/root(?=/|$|\s|\"|')")

_SENSITIVE_KEY_NAMES = frozenset(
    {
        "transcript",
        "transcripts",
        "raw_transcript",
        "conversation_history",
        "chat_history",
        "messages",
        "prompt_raw",
        "stdout_raw",
        "stderr_raw",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "token",
        "tokens",
        "secret",
        "secrets",
        "client_secret",
        "password",
        "passwd",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "private_key",
        "ssh_key",
        "env",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_path(path: str | Path) -> str:
    raw = str(path).replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.lstrip("/")
    raw = re.sub(r"/{2,}", "/", raw)
    return raw


def _claims_file_path(root: str | Path | None = None) -> Path:
    return _resolve_root(root) / PROJECT_HUB_DIR / TEAM_CLAIMS_FILENAME


def _is_team_enabled(root: Path, claims_doc: dict[str, Any] | None = None) -> bool:
    """Solo Mode is default (`False`). Enabled only via explicit config/doc flag."""
    manifest_path = root / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest = _safe_read_json(manifest_path, default=None)
    if isinstance(manifest, dict):
        tm = manifest.get("team_mode")
        if isinstance(tm, dict) and "enabled" in tm:
            return bool(tm["enabled"])
        if isinstance(tm, bool):
            return tm
    if isinstance(claims_doc, dict) and "enabled" in claims_doc:
        return bool(claims_doc["enabled"])
    return False


def _default_claims_doc() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "enabled": False,
        "updated_at": _utc_now(),
        "claims": {},
    }


def _load_claims_doc(root: Path) -> dict[str, Any]:
    data = _safe_read_json(_claims_file_path(root), default=None)
    if not isinstance(data, dict):
        return _default_claims_doc()
    claims = data.get("claims")
    if not isinstance(claims, dict):
        claims = {}
    return {
        "schema_version": SCHEMA_VERSION,
        "enabled": bool(data.get("enabled", False)),
        "updated_at": str(data.get("updated_at") or _utc_now()),
        "claims": claims,
    }


def _save_claims_doc(root: Path, doc: dict[str, Any]) -> Path:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "enabled": bool(doc.get("enabled", False)),
        "updated_at": _utc_now(),
        "claims": doc.get("claims") if isinstance(doc.get("claims"), dict) else {},
    }
    return _atomic_write_text(
        _claims_file_path(root),
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
    )


def _fetch_gh_mirror_claims(root: Path) -> tuple[list[dict[str, Any]], bool, bool]:
    """Read-only `gh` issue mirror lookup. Returns (claims, gh_available, stale)."""
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return [], False, True
    try:
        proc = subprocess.run(
            [
                gh_bin,
                "issue",
                "list",
                "--state",
                "open",
                "--limit",
                "50",
                "--json",
                "number,title,labels,assignees,body",
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return [], True, True

    if proc.returncode != 0 or not proc.stdout.strip():
        return [], True, True

    try:
        issues = json.loads(proc.stdout)
    except ValueError:
        return [], True, True

    if not isinstance(issues, list):
        return [], True, True

    mirrored: list[dict[str, Any]] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        labels = [
            str(lbl.get("name") or "")
            for lbl in (issue.get("labels") or [])
            if isinstance(lbl, dict)
        ]
        claim_labels = [lbl for lbl in labels if lbl.startswith(CLAIM_LABEL_PREFIX)]
        if not claim_labels:
            continue
        task_id = claim_labels[0][len(CLAIM_LABEL_PREFIX) :].strip() or f"gh-{issue.get('number')}"
        assignees = [
            str(a.get("login") or "")
            for a in (issue.get("assignees") or [])
            if isinstance(a, dict) and a.get("login")
        ]
        owner = assignees[0] if assignees else "github"
        paths: list[str] = []
        body = str(issue.get("body") or "")
        for match in re.findall(r"(?m)^\s*[-*]\s*`([^`\n]+)`", body):
            norm = _normalize_path(match)
            if norm:
                paths.append(norm)
        mirrored.append(
            {
                "task_id": task_id,
                "owner": owner,
                "paths": paths,
                "source": "gh_mirror",
                "issue_number": issue.get("number"),
            }
        )
    return mirrored, True, False


def get_team_status(root: str | Path) -> dict[str, Any]:
    """Return current team-mode status. Solo Mode performs zero network/subprocess calls."""
    resolved_root = _resolve_root(root)
    doc = _load_claims_doc(resolved_root)
    enabled = _is_team_enabled(resolved_root, doc)
    claims = doc["claims"]

    if not enabled:
        return {
            "schema_version": SCHEMA_VERSION,
            "enabled": False,
            "mode": "solo",
            "claims_path": str(_claims_file_path(resolved_root)),
            "claim_count": len(claims),
            "claims": dict(claims),
            "gh_available": False,
            "gh_mirror": [],
            "stale": False,
        }

    mirrored, gh_available, stale = _fetch_gh_mirror_claims(resolved_root)
    return {
        "schema_version": SCHEMA_VERSION,
        "enabled": True,
        "mode": "team",
        "claims_path": str(_claims_file_path(resolved_root)),
        "claim_count": len(claims),
        "claims": dict(claims),
        "gh_available": gh_available,
        "gh_mirror": mirrored,
        "stale": stale,
    }


def _paths_overlap(path_a: str, path_b: str) -> bool:
    if path_a == path_b:
        return True
    if path_a.endswith("/") and path_b.startswith(path_a):
        return True
    if path_b.endswith("/") and path_a.startswith(path_b):
        return True
    return False


def _detect_collisions(
    task_id: str,
    target_paths: list[str],
    local_claims: dict[str, Any],
    mirror_claims: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    collisions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for other_task_id, info in local_claims.items():
        if str(other_task_id) == task_id or not isinstance(info, dict):
            continue
        other_owner = str(info.get("owner") or "")
        other_paths = [_normalize_path(p) for p in (info.get("paths") or []) if _normalize_path(p)]
        for target in target_paths:
            for other in other_paths:
                if _paths_overlap(target, other):
                    key = (target, str(other_task_id), "local")
                    if key not in seen_keys:
                        seen_keys.add(key)
                        collisions.append(
                            {
                                "path": target,
                                "conflicting_task_id": str(other_task_id),
                                "conflicting_path": other,
                                "owner": other_owner,
                                "source": "local",
                            }
                        )

    for mirror in mirror_claims or []:
        other_task_id = str(mirror.get("task_id") or "")
        if other_task_id == task_id:
            continue
        other_owner = str(mirror.get("owner") or "github")
        other_paths = [_normalize_path(p) for p in (mirror.get("paths") or []) if _normalize_path(p)]
        for target in target_paths:
            for other in other_paths:
                if _paths_overlap(target, other):
                    key = (target, other_task_id, "gh_mirror")
                    if key not in seen_keys:
                        seen_keys.add(key)
                        collisions.append(
                            {
                                "path": target,
                                "conflicting_task_id": other_task_id,
                                "conflicting_path": other,
                                "owner": other_owner,
                                "source": "gh_mirror",
                            }
                        )

    return collisions


def claim_task_paths(
    root: str | Path,
    task_id: str,
    owner: str,
    paths: Iterable[str | Path],
) -> dict[str, Any]:
    """Claim `paths` for `task_id`/`owner` in `.agent-hub/team-claims.json`."""
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id must not be empty")
    owner_clean = str(owner or "").strip()
    if not owner_clean:
        raise ValueError("owner must not be empty")

    norm_paths: list[str] = []
    seen: set[str] = set()
    for p in paths:
        norm = _normalize_path(p)
        if norm and norm not in seen:
            seen.add(norm)
            norm_paths.append(norm)

    resolved_root = _resolve_root(root)
    doc = _load_claims_doc(resolved_root)
    claims: dict[str, Any] = doc["claims"]

    collisions = _detect_collisions(tid, norm_paths, claims)
    claim_entry = {
        "task_id": tid,
        "owner": owner_clean,
        "paths": norm_paths,
        "claimed_at": _utc_now(),
    }
    claims[tid] = claim_entry
    _save_claims_doc(resolved_root, doc)

    return {
        "ok": True,
        "task_id": tid,
        "owner": owner_clean,
        "paths": norm_paths,
        "has_collisions": len(collisions) > 0,
        "collisions": collisions,
        "claims_path": str(_claims_file_path(resolved_root)),
    }


def check_path_collisions(
    root: str | Path,
    task_id: str,
    target_files: Iterable[str | Path],
) -> dict[str, Any]:
    """Check whether `target_files` collide with claims owned by other tasks."""
    tid = str(task_id or "").strip()
    norm_targets: list[str] = []
    seen: set[str] = set()
    for p in target_files:
        norm = _normalize_path(p)
        if norm and norm not in seen:
            seen.add(norm)
            norm_targets.append(norm)

    resolved_root = _resolve_root(root)
    doc = _load_claims_doc(resolved_root)
    enabled = _is_team_enabled(resolved_root, doc)

    mirror_claims: list[dict[str, Any]] = []
    stale = False
    if enabled:
        mirror_claims, _, stale = _fetch_gh_mirror_claims(resolved_root)

    collisions = _detect_collisions(tid, norm_targets, doc["claims"], mirror_claims)
    return {
        "ok": True,
        "task_id": tid,
        "enabled": enabled,
        "stale": stale,
        "has_collisions": len(collisions) > 0,
        "collisions": collisions,
    }


def _sanitize_string(value: str) -> str:
    if not value:
        return value
    cleaned = redact_secrets(value)
    cleaned = _EXTRA_SECRET_RE.sub("[REDACTED]", cleaned)
    try:
        home_str = str(Path.home())
        if home_str and len(home_str) > 2:
            cleaned = cleaned.replace(home_str, "<HOME>")
            cleaned = cleaned.replace(home_str.replace("\\", "/"), "<HOME>")
    except (OSError, RuntimeError):
        pass
    cleaned = _WIN_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _WIN_HOME_POSIX_RE.sub("<HOME>", cleaned)
    cleaned = _MAC_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _LINUX_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _ROOT_HOME_RE.sub("<HOME>", cleaned)
    return cleaned


def _is_sensitive_key(key: str) -> bool:
    norm = re.sub(r"[^a-z0-9_]", "_", key.strip().lower())
    if norm in _SENSITIVE_KEY_NAMES:
        return True
    parts = [p for p in norm.split("_") if p]
    return any(
        p in ("transcript", "secret", "password", "passwd", "credential", "credentials")
        for p in parts
    )


def sanitize_shared_payload(payload: Any) -> Any:
    """Return a sanitized copy of `payload` with secrets, transcripts, and home paths stripped."""
    if isinstance(payload, dict):
        result: dict[Any, Any] = {}
        for k, v in payload.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                continue
            result[_sanitize_string(key_str) if isinstance(k, str) else k] = (
                sanitize_shared_payload(v)
            )
        return result
    if isinstance(payload, list):
        return [sanitize_shared_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return [sanitize_shared_payload(item) for item in payload]
    if isinstance(payload, str):
        return _sanitize_string(payload)
    return payload


__all__ = [
    "SCHEMA_VERSION",
    "TEAM_CLAIMS_FILENAME",
    "check_path_collisions",
    "claim_task_paths",
    "get_team_status",
    "sanitize_shared_payload",
]
