"""Experimental SQLite WAL Task Board for `large` / `massive` projects (opt-in SMAT pilot).

Provides:
- Atomic task claiming (`BEGIN IMMEDIATE`) so two workers never claim the same task.
- Timed leases + monotonic `lease_epoch` fencing tokens so a crashed/delayed worker cannot
  overwrite a newer owner's result.
- Structured `blocking_finding` vs `suggestion` reporting so discovered required gaps are
  never dropped, while out-of-scope ideas do not keep the team running.
- Atomic concurrency & turn-budget reservation.
- One-way `.agent-hub/TASKS.md` rendering (single source of truth).
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from agent_hub.config import MANIFEST_FILENAME, PROJECT_HUB_DIR, load_project_config
from agent_hub.state_manager import _atomic_write_text, _resolve_root, _safe_read_json

TASK_BOARD_DB_FILENAME = "task_board.db"
EXPERIMENTAL_ALLOWED_TIERS = frozenset({"large", "massive"})
DEFAULT_LEASE_SECONDS = 300
DEFAULT_MAX_WORKERS = 10
DEFAULT_MAX_TURNS = 100


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_ts() -> float:
    return time.time()


def get_task_board_db_path(root: str | Path | None = None) -> Path:
    return _resolve_root(root) / PROJECT_HUB_DIR / TASK_BOARD_DB_FILENAME


def is_experimental_board_enabled(root: str | Path | None = None) -> dict[str, Any]:
    """Check whether the experimental autonomous task board is enabled in manifest.json."""
    root_path = _resolve_root(root)
    cfg = load_project_config(root_path)
    manifest = _safe_read_json(root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME, default={}) or {}
    exp = manifest.get("experimental") if isinstance(manifest.get("experimental"), dict) else {}
    enabled = bool(exp.get("autonomous_task_board", False))
    eligible = cfg.tier in EXPERIMENTAL_ALLOWED_TIERS
    return {
        "enabled": enabled and eligible,
        "flag_set": enabled,
        "eligible_tier": eligible,
        "tier": cfg.tier,
        "allowed_tiers": sorted(EXPERIMENTAL_ALLOWED_TIERS),
    }


def set_experimental_board_enabled(
    root: str | Path,
    enabled: bool,
    *,
    max_workers: int | None = None,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Enable/disable experimental autonomous task board (allowed only on large/massive tiers)."""
    root_path = _resolve_root(root)
    cfg = load_project_config(root_path)
    if enabled and cfg.tier not in EXPERIMENTAL_ALLOWED_TIERS:
        raise ValueError(
            f"Experimental autonomous task board is only supported on {sorted(EXPERIMENTAL_ALLOWED_TIERS)} "
            f"projects (current tier='{cfg.tier}'). Run `hub tier massive` or `hub tier large` first."
        )

    manifest_path = root_path / PROJECT_HUB_DIR / MANIFEST_FILENAME
    manifest = _safe_read_json(manifest_path, default=None)
    if not isinstance(manifest, dict):
        manifest = cfg.to_manifest_dict()

    exp = dict(manifest.get("experimental") or {}) if isinstance(manifest.get("experimental"), dict) else {}
    exp["autonomous_task_board"] = bool(enabled)
    manifest["experimental"] = exp
    manifest["task_board_mode"] = "experimental_sqlite" if enabled else "legacy"
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")

    if enabled:
        init_task_board(
            root_path,
            max_workers=max_workers if max_workers is not None else cfg.limits.max_parallel_workers_cap,
            max_turns=max_turns if max_turns is not None else DEFAULT_MAX_TURNS,
        )

    return is_experimental_board_enabled(root_path)


def _connect(root: str | Path | None = None) -> sqlite3.Connection:
    db_path = get_task_board_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_task_board(
    root: str | Path | None = None,
    *,
    max_workers: int = DEFAULT_MAX_WORKERS,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> dict[str, Any]:
    """Initialize SQLite WAL schema and budget row."""
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ready',
                priority INTEGER NOT NULL DEFAULT 1,
                acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
                depends_on_json TEXT NOT NULL DEFAULT '[]',
                target_files_json TEXT NOT NULL DEFAULT '[]',
                exclude_paths_json TEXT NOT NULL DEFAULT '[]',
                lease_owner TEXT,
                lease_epoch INTEGER NOT NULL DEFAULT 0,
                lease_expires_at REAL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                handoff_note TEXT NOT NULL DEFAULT '',
                result_summary TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        existing_cols = {
            str(r[1]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if "exclude_paths_json" not in existing_cols:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN exclude_paths_json TEXT NOT NULL DEFAULT '[]'"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS findings (
                id TEXT PRIMARY KEY,
                task_id TEXT,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                evidence TEXT NOT NULL,
                acceptance_ref TEXT NOT NULL DEFAULT '',
                promoted_task_id TEXT,
                created_by TEXT NOT NULL DEFAULT 'worker',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS budget (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                max_workers INTEGER NOT NULL,
                max_turns INTEGER NOT NULL,
                used_turns INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO budget (id, max_workers, max_turns, used_turns, updated_at)
            VALUES (1, ?, ?, 0, ?)
            ON CONFLICT(id) DO UPDATE SET
                max_workers = excluded.max_workers,
                max_turns = excluded.max_turns,
                updated_at = excluded.updated_at
            """,
            (max(1, int(max_workers)), max(1, int(max_turns)), _utc_iso()),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {
        "ok": True,
        "db_path": str(get_task_board_db_path(root)),
        "max_workers": max(1, int(max_workers)),
        "max_turns": max(1, int(max_turns)),
    }


def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    raw_exclude = row["exclude_paths_json"] if "exclude_paths_json" in keys else "[]"
    return {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "priority": row["priority"],
        "acceptance_criteria": json.loads(row["acceptance_criteria_json"] or "[]"),
        "depends_on": json.loads(row["depends_on_json"] or "[]"),
        "target_files": json.loads(row["target_files_json"] or "[]"),
        "exclude_paths": json.loads(raw_exclude or "[]"),
        "lease_owner": row["lease_owner"],
        "lease_epoch": row["lease_epoch"],
        "lease_expires_at": row["lease_expires_at"],
        "retry_count": row["retry_count"],
        "handoff_note": row["handoff_note"],
        "result_summary": row["result_summary"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_task(
    root: str | Path | None = None,
    *,
    title: str,
    task_id: str | None = None,
    priority: int = 1,
    acceptance_criteria: Iterable[str] | None = None,
    depends_on: Iterable[str] | None = None,
    target_files: Iterable[str] | None = None,
    exclude_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Insert a new ready task into the SQLite board."""
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Task title must not be empty.")
    tid = (task_id or "").strip() or f"T-{uuid.uuid4().hex[:6].upper()}"
    now = _utc_iso()

    init_task_board(root)
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO tasks (
                id, title, status, priority,
                acceptance_criteria_json, depends_on_json, target_files_json, exclude_paths_json,
                created_at, updated_at
            ) VALUES (?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                clean_title,
                int(priority),
                json.dumps([str(x).strip() for x in (acceptance_criteria or []) if str(x).strip()]),
                json.dumps([str(x).strip() for x in (depends_on or []) if str(x).strip()]),
                json.dumps([str(x).strip() for x in (target_files or []) if str(x).strip()]),
                json.dumps([str(x).strip() for x in (exclude_paths or []) if str(x).strip()]),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        conn.execute("COMMIT")
        return {"ok": True, "task": _row_to_task(row)}
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _reclaim_expired_leases(conn: sqlite3.Connection, now_ts: float) -> int:
    cur = conn.execute(
        """
        UPDATE tasks
        SET status = 'ready', lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
        WHERE status = 'in_progress' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
        """,
        (_utc_iso(), now_ts),
    )
    return cur.rowcount


def claim_next_task(
    root: str | Path | None = None,
    *,
    worker_id: str,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Atomically claim the highest-priority ready task whose dependencies are all done."""
    wid = str(worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id must not be empty.")
    ts = float(now_ts) if now_ts is not None else _now_ts()

    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        reclaimed = _reclaim_expired_leases(conn, ts)

        budget_row = conn.execute("SELECT * FROM budget WHERE id = 1").fetchone()
        if budget_row is None:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "board_not_initialized"}

        active_count = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = 'in_progress'"
        ).fetchone()[0]
        if active_count >= int(budget_row["max_workers"]):
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "reason": "max_workers_reached",
                "active_workers": active_count,
                "max_workers": int(budget_row["max_workers"]),
            }

        if int(budget_row["used_turns"]) >= int(budget_row["max_turns"]):
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "reason": "budget_exhausted",
                "used_turns": int(budget_row["used_turns"]),
                "max_turns": int(budget_row["max_turns"]),
            }

        done_ids = {
            r[0] for r in conn.execute("SELECT id FROM tasks WHERE status = 'done'").fetchall()
        }
        ready_rows = conn.execute(
            "SELECT * FROM tasks WHERE status = 'ready' ORDER BY priority DESC, created_at ASC"
        ).fetchall()

        chosen: sqlite3.Row | None = None
        for row in ready_rows:
            deps = json.loads(row["depends_on_json"] or "[]")
            if all(dep in done_ids for dep in deps):
                chosen = row
                break

        if chosen is None:
            conn.execute("COMMIT")
            return {"ok": False, "reason": "no_ready_tasks", "reclaimed_leases": reclaimed}

        new_epoch = int(chosen["lease_epoch"]) + 1
        expires_at = ts + max(0.01, float(lease_seconds))
        now_iso = _utc_iso()
        conn.execute(
            """
            UPDATE tasks
            SET status = 'in_progress',
                lease_owner = ?,
                lease_epoch = ?,
                lease_expires_at = ?,
                updated_at = ?
            WHERE id = ? AND status = 'ready'
            """,
            (wid, new_epoch, expires_at, now_iso, chosen["id"]),
        )
        conn.execute(
            "UPDATE budget SET used_turns = used_turns + 1, updated_at = ? WHERE id = 1",
            (now_iso,),
        )
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (chosen["id"],)).fetchone()
        conn.execute("COMMIT")
        return {
            "ok": True,
            "task": _row_to_task(updated),
            "lease_epoch": new_epoch,
            "reclaimed_leases": reclaimed,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def complete_task(
    root: str | Path | None = None,
    *,
    task_id: str,
    worker_id: str,
    lease_epoch: int,
    result_summary: str,
    handoff_note: str = "",
) -> dict[str, Any]:
    """Complete a claimed task ONLY if `(worker_id, lease_epoch)` still owns the lease."""
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "task_not_found"}

        if (
            row["status"] != "in_progress"
            or row["lease_owner"] != worker_id
            or int(row["lease_epoch"]) != int(lease_epoch)
        ):
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "reason": "stale_lease_rejected",
                "current_owner": row["lease_owner"],
                "current_epoch": row["lease_epoch"],
                "current_status": row["status"],
            }

        now_iso = _utc_iso()
        conn.execute(
            """
            UPDATE tasks
            SET status = 'done',
                lease_owner = NULL,
                lease_expires_at = NULL,
                result_summary = ?,
                handoff_note = ?,
                updated_at = ?
            WHERE id = ? AND lease_epoch = ?
            """,
            (str(result_summary).strip(), str(handoff_note).strip(), now_iso, task_id, lease_epoch),
        )
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        conn.execute("COMMIT")
        return {"ok": True, "task": _row_to_task(updated)}
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def report_finding(
    root: str | Path | None = None,
    *,
    task_id: str | None,
    kind: str,
    title: str,
    evidence: str,
    acceptance_ref: str = "",
    created_by: str = "worker",
    auto_enqueue: bool = True,
) -> dict[str, Any]:
    """Record a discovered gap (`blocking_finding` -> auto-enqueued) or `suggestion` (non-blocking)."""
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in {"blocking_finding", "suggestion"}:
        raise ValueError("kind must be 'blocking_finding' or 'suggestion'.")
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Finding title must not be empty.")

    fid = f"F-{uuid.uuid4().hex[:6].upper()}"
    now_iso = _utc_iso()
    promoted_task_id: str | None = None

    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if norm_kind == "blocking_finding" and auto_enqueue:
            existing = conn.execute(
                "SELECT id FROM tasks WHERE lower(title) = lower(?) AND status != 'done'",
                (clean_title,),
            ).fetchone()
            if existing:
                promoted_task_id = str(existing["id"])
            else:
                promoted_task_id = f"T-{uuid.uuid4().hex[:6].upper()}"
                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, title, status, priority,
                        acceptance_criteria_json, depends_on_json, target_files_json,
                        handoff_note, created_at, updated_at
                    ) VALUES (?, ?, 'ready', 5, ?, '[]', '[]', ?, ?, ?)
                    """,
                    (
                        promoted_task_id,
                        clean_title,
                        json.dumps([acceptance_ref] if acceptance_ref else [f"Resolve finding {fid}"]),
                        f"Discovered by {created_by} during {task_id or 'run'}: {evidence}",
                        now_iso,
                        now_iso,
                    ),
                )

        conn.execute(
            """
            INSERT INTO findings (
                id, task_id, kind, title, evidence, acceptance_ref,
                promoted_task_id, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fid,
                task_id,
                norm_kind,
                clean_title,
                str(evidence or "").strip(),
                str(acceptance_ref or "").strip(),
                promoted_task_id,
                str(created_by or "worker").strip(),
                now_iso,
            ),
        )
        conn.execute("COMMIT")
        return {
            "ok": True,
            "finding_id": fid,
            "kind": norm_kind,
            "promoted_task_id": promoted_task_id,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_board_status(root: str | Path | None = None) -> dict[str, Any]:
    """Return current counts, tasks, findings, and budget."""
    db_path = get_task_board_db_path(root)
    if not db_path.is_file():
        return {"ok": True, "initialized": False, "tasks": [], "findings": [], "counts": {}}
    conn = _connect(root)
    try:
        tasks = [_row_to_task(r) for r in conn.execute("SELECT * FROM tasks ORDER BY priority DESC, created_at ASC").fetchall()]
        findings = [dict(r) for r in conn.execute("SELECT * FROM findings ORDER BY created_at ASC").fetchall()]
        b = conn.execute("SELECT * FROM budget WHERE id = 1").fetchone()
        counts = {
            "ready": sum(1 for t in tasks if t["status"] == "ready"),
            "in_progress": sum(1 for t in tasks if t["status"] == "in_progress"),
            "done": sum(1 for t in tasks if t["status"] == "done"),
            "blocking_findings": sum(1 for f in findings if f["kind"] == "blocking_finding"),
            "suggestions": sum(1 for f in findings if f["kind"] == "suggestion"),
        }
        return {
            "ok": True,
            "initialized": True,
            "counts": counts,
            "budget": dict(b) if b else {},
            "tasks": tasks,
            "findings": findings,
        }
    finally:
        conn.close()


def render_tasks_md_from_board(root: str | Path | None = None) -> Path:
    """Render `.agent-hub/TASKS.md` strictly as a one-way view of SQLite task_board.db."""
    root_path = _resolve_root(root)
    status = get_board_status(root_path)
    tasks = status.get("tasks") or []
    findings = status.get("findings") or []

    lines: list[str] = [
        "# Tasks (Auto-rendered from `.agent-hub/task_board.db`)",
        "",
        "## In Progress",
    ]
    in_prog = [t for t in tasks if t["status"] == "in_progress"]
    lines.extend(
        [f"- [ ] `{t['id']}` {t['title']} (owner={t['lease_owner']}, epoch={t['lease_epoch']})" for t in in_prog]
        or ["- (none)"]
    )
    lines.append("\n## Ready")
    ready = [t for t in tasks if t["status"] == "ready"]
    ready_lines: list[str] = []
    for t in ready:
        skip = t.get("exclude_paths") or []
        skip_suffix = f" | skip={', '.join(skip[:3])}" if skip else ""
        ready_lines.append(f"- [ ] `{t['id']}` {t['title']} (p={t['priority']}{skip_suffix})")
    lines.extend(ready_lines or ["- (none)"])
    lines.append("\n## Completed")
    done = [t for t in tasks if t["status"] == "done"]
    lines.extend(
        [f"- [x] `{t['id']}` {t['title']} — {t['result_summary']}" for t in done] or ["- (none)"]
    )
    suggestions = [f for f in findings if f["kind"] == "suggestion"]
    lines.append("\n## Suggestions (Non-blocking)")
    lines.extend(
        [f"- `{f['id']}` {f['title']} ({f['created_by']})" for f in suggestions] or ["- (none)"]
    )

    out_path = root_path / PROJECT_HUB_DIR / "TASKS.md"
    return _atomic_write_text(out_path, "\n".join(lines) + "\n")
