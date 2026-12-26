"""Sidecar risk-map registry (`.agent-hub/risk-map.json`) with Graphify read-only overlay.

Never modifies `graphify-out/`. Enforces the invariant that automated agents
(`source="agent"`) cannot downgrade human-declared `high`/`critical` entries.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from agent_hub.config import PROJECT_HUB_DIR
from agent_hub.state_manager import _atomic_write_text, _resolve_root, _safe_read_json

SCHEMA_VERSION = 1
RISK_MAP_FILENAME = "risk-map.json"
VALID_RISK_LEVELS = ("normal", "high", "critical")
_LEVEL_RANK: dict[str, int] = {
    "normal": 0,
    "high": 1,
    "critical": 2,
}
VALID_SOURCES = ("agent", "human", "baseline")

# Ordered rules: first matching tier wins.
_CRITICAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:^|/)(?:payment|payments|billing|invoice|stripe|paypal|checkout|refund|charge|payout)s?(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "payment/billing path",
    ),
    (
        re.compile(
            r"(?:^|/)(?:crypto|cryptography|encrypt|encryption|decrypt|cipher|kms|vault|keystore|signing|hmac|tls|ssl)(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "cryptography/signing path",
    ),
    (
        re.compile(
            r"(?:^|/)(?:migrations?|alembic|flyway|liquibase|prisma/migrations|db/migrate|schema_migration)(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "database migration path",
    ),
    (
        re.compile(
            r"(?:^|/)(?:\.env(?:\.[^/]+)?|secrets?|credentials?|id_rsa|id_ed25519)(?:/|$|[._-])|\.(?:pem|key|p12|pfx|jks)$",
            re.IGNORECASE,
        ),
        "secrets/credentials path",
    ),
)

_HIGH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:^|/)(?:auth|authn|authz|oauth|oidc|jwt|saml|sso|login|logout|session|sessions|rbac|acl|permission|permissions|csrf|password)(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "authentication/authorization path",
    ),
    (
        re.compile(
            r"(?:^|/)(?:\.github/workflows|\.gitlab-ci|\.circleci|azure-pipelines|buildkite|jenkinsfile|\.travis\.yml|ci)(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "CI/CD pipeline path",
    ),
    (
        re.compile(
            r"(?:^|/)(?:\.githooks|hooks|pre-commit|pre-push|pre-cmd|codex-pre-cmd|guard-rules|token_guard)(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "hook/guard path",
    ),
    (
        re.compile(
            r"(?:^|/)(?:database|db|schema|models/user)(?:/|$|[._-])",
            re.IGNORECASE,
        ),
        "database/schema path",
    ),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_rel_path(rel_path: str | Path) -> str:
    """Normalize a file path to a lowercase-preserving POSIX relative path."""
    raw = str(rel_path).replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.lstrip("/")
    # Collapse duplicate slashes without touching filesystem.
    raw = re.sub(r"/{2,}", "/", raw)
    return raw


def _risk_map_path(root: str | Path | None = None) -> Path:
    return _resolve_root(root) / PROJECT_HUB_DIR / RISK_MAP_FILENAME


def _default_document() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _utc_now(),
        "entries": {},
    }


def _load_risk_map(root: str | Path | None = None) -> dict[str, Any]:
    path = _risk_map_path(root)
    data = _safe_read_json(path, default=None)
    if not isinstance(data, dict):
        return _default_document()
    entries = data.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": str(data.get("updated_at") or _utc_now()),
        "entries": entries,
    }


def _save_risk_map(root: str | Path | None, doc: dict[str, Any]) -> Path:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _utc_now(),
        "entries": doc.get("entries") if isinstance(doc.get("entries"), dict) else {},
    }
    return _atomic_write_text(
        _risk_map_path(root),
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
    )


def infer_baseline_risk(rel_path: str | Path) -> str:
    """Infer baseline risk level (`critical`, `high`, or `normal`) from path heuristics."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return "normal"
    for pattern, _ in _CRITICAL_PATTERNS:
        if pattern.search(norm):
            return "critical"
    for pattern, _ in _HIGH_PATTERNS:
        if pattern.search(norm):
            return "high"
    return "normal"


def _infer_baseline_with_reason(rel_path: str | Path) -> tuple[str, str]:
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return "normal", "default baseline"
    for pattern, reason in _CRITICAL_PATTERNS:
        if pattern.search(norm):
            return "critical", reason
    for pattern, reason in _HIGH_PATTERNS:
        if pattern.search(norm):
            return "high", reason
    return "normal", "default baseline"


def upsert_risk_entry(
    root: str | Path,
    rel_path: str | Path,
    level: str,
    reason: str,
    source: str = "agent",
    commit: str | None = None,
) -> dict[str, Any]:
    """Insert or update a risk entry in `.agent-hub/risk-map.json`.

    Hard rule: `source == "agent"` can NEVER downgrade an existing
    `source == "human"` entry whose level is `high` or `critical`.
    Returns `{ok, rejected, path, entry, reason, ...}`.
    """
    norm_path = _normalize_rel_path(rel_path)
    if not norm_path:
        raise ValueError("rel_path must not be empty")

    lvl = str(level).strip().lower()
    if lvl not in _LEVEL_RANK:
        raise ValueError(f"Invalid risk level {level!r}; expected one of {VALID_RISK_LEVELS}")

    src = str(source).strip().lower()
    if src not in VALID_SOURCES:
        raise ValueError(f"Invalid source {source!r}; expected one of {VALID_SOURCES}")

    doc = _load_risk_map(root)
    entries: dict[str, Any] = doc["entries"]
    existing = entries.get(norm_path) if isinstance(entries.get(norm_path), dict) else None

    if existing is not None:
        existing_source = str(existing.get("source") or "").strip().lower()
        existing_level = str(existing.get("level") or "normal").strip().lower()
        existing_rank = _LEVEL_RANK.get(existing_level, 0)
        new_rank = _LEVEL_RANK[lvl]

        if (
            src == "agent"
            and existing_source == "human"
            and existing_level in ("high", "critical")
            and new_rank < existing_rank
        ):
            return {
                "ok": False,
                "rejected": True,
                "path": norm_path,
                "entry": dict(existing),
                "reason": (
                    f"Agent cannot downgrade human-declared {existing_level!r} "
                    f"risk entry to {lvl!r}."
                ),
            }

        # Preserve human provenance when an agent re-records the same level.
        if (
            src == "agent"
            and existing_source == "human"
            and existing_level in ("high", "critical")
            and new_rank == existing_rank
        ):
            src = "human"

    entry: dict[str, Any] = {
        "level": lvl,
        "reason": str(reason or "").strip(),
        "source": src,
        "commit": str(commit).strip() if commit else None,
        "updated_at": _utc_now(),
    }
    entries[norm_path] = entry
    _save_risk_map(root, doc)

    return {
        "ok": True,
        "rejected": False,
        "path": norm_path,
        "entry": dict(entry),
        "reason": entry["reason"],
    }


def _load_graphify_nodes(root: Path) -> list[dict[str, Any]] | None:
    """Read-only load of `graphify-out/graph.json` nodes; never writes to graphify-out/."""
    graph_path = root / "graphify-out" / "graph.json"
    if not graph_path.is_file():
        return None
    try:
        raw = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    nodes = raw.get("nodes")
    if not isinstance(nodes, list):
        return None
    return [n for n in nodes if isinstance(n, dict)]


def _match_graphify_overlay(
    rel_path: str,
    nodes: list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    """Return compact Graphify node matches associated with `rel_path`."""
    if not nodes:
        return []
    norm = rel_path.lower()
    stem = Path(norm).name
    matches: list[dict[str, str]] = []
    for node in nodes:
        source_file = _normalize_rel_path(
            node.get("source_file") or node.get("file") or node.get("path") or ""
        ).lower()
        node_id = str(node.get("id") or "")
        label = str(node.get("label") or "")

        matched = False
        if source_file and (source_file == norm or source_file.endswith("/" + norm) or norm.endswith("/" + source_file)):
            matched = True
        elif stem and source_file and Path(source_file).name == stem and norm == stem:
            matched = True
        elif not source_file and norm and norm in node_id.replace("\\", "/").lower():
            matched = True

        if matched:
            matches.append(
                {
                    "id": node_id,
                    "label": label,
                    "source_file": source_file,
                }
            )
            if len(matches) >= 10:
                break
    return matches


def _is_entry_stale(entry: dict[str, Any] | None, current_head_sha: str | None) -> bool:
    if not entry or not current_head_sha:
        return False
    entry_commit = str(entry.get("commit") or "").strip()
    head = str(current_head_sha).strip()
    if not entry_commit or not head:
        return False
    # Allow short-SHA prefix matching.
    if entry_commit == head:
        return False
    if head.startswith(entry_commit) or entry_commit.startswith(head):
        return False
    return True


def evaluate_scope_risk(
    root: str | Path,
    target_files: Iterable[str | Path],
    current_head_sha: str | None = None,
) -> dict[str, Any]:
    """Evaluate effective risk across `target_files` using sidecar + baseline + Graphify overlay."""
    resolved_root = _resolve_root(root)
    doc = _load_risk_map(resolved_root)
    entries: dict[str, Any] = doc["entries"]
    graph_nodes = _load_graphify_nodes(resolved_root)

    files_report: list[dict[str, Any]] = []
    stale_files: list[str] = []
    elevated_files: list[str] = []
    max_rank = 0
    max_level = "normal"

    seen: set[str] = set()
    for raw_path in target_files:
        norm = _normalize_rel_path(raw_path)
        if not norm or norm in seen:
            continue
        seen.add(norm)

        baseline_level, baseline_reason = _infer_baseline_with_reason(norm)
        entry = entries.get(norm) if isinstance(entries.get(norm), dict) else None

        if entry is not None:
            entry_level = str(entry.get("level") or "normal").strip().lower()
            if entry_level not in _LEVEL_RANK:
                entry_level = "normal"
            entry_source = str(entry.get("source") or "agent").strip().lower()
            entry_reason = str(entry.get("reason") or "")
            entry_commit = entry.get("commit")
            # Effective level respects explicit human entry; otherwise takes max with baseline
            # so newly recognized critical paths aren't masked by stale normal agent notes.
            if entry_source == "human":
                effective_level = entry_level
                effective_reason = entry_reason or baseline_reason
                effective_source = "human"
            elif _LEVEL_RANK[baseline_level] > _LEVEL_RANK[entry_level]:
                effective_level = baseline_level
                effective_reason = baseline_reason
                effective_source = "baseline"
            else:
                effective_level = entry_level
                effective_reason = entry_reason or baseline_reason
                effective_source = entry_source
            stale = _is_entry_stale(entry, current_head_sha)
        else:
            effective_level = baseline_level
            effective_reason = baseline_reason
            effective_source = "baseline"
            entry_commit = None
            stale = False

        rank = _LEVEL_RANK[effective_level]
        if rank > max_rank:
            max_rank = rank
            max_level = effective_level

        if stale:
            stale_files.append(norm)
        if rank >= _LEVEL_RANK["high"]:
            elevated_files.append(norm)

        overlay = _match_graphify_overlay(norm, graph_nodes)
        files_report.append(
            {
                "path": norm,
                "level": effective_level,
                "baseline_level": baseline_level,
                "source": effective_source,
                "reason": effective_reason,
                "commit": entry_commit,
                "stale": stale,
                "graphify_matches": overlay,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "max_level": max_level,
        "graphify_loaded": graph_nodes is not None,
        "files": files_report,
        "stale_files": stale_files,
        "elevated_files": elevated_files,
    }


__all__ = [
    "RISK_MAP_FILENAME",
    "SCHEMA_VERSION",
    "VALID_RISK_LEVELS",
    "VALID_SOURCES",
    "evaluate_scope_risk",
    "infer_baseline_risk",
    "upsert_risk_entry",
]
