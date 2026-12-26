"""Lightweight Git worktree manager for parallel Worker isolation (`hub worktree`).

Creates isolated worktrees under `.worktrees/<task-id>` on branch `wt/<task-id>`,
lists active worktrees with dirty status, safely merges (`--no-ff`, aborting on
conflict), and cleans up temporary worktrees/branches.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

WORKTREES_DIR_NAME = ".worktrees"
PORT_MAP_FILENAME = ".port-map.json"
PORT_OFFSET_STEP = 10
ENV_FILES_TO_COPY: tuple[str, ...] = (".env.local", ".env")
BRANCH_PREFIX = "wt/"
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _run_git(cwd: Path, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _sanitize_task_id(task_id: str) -> str:
    cleaned = (task_id or "").strip()
    if not _SAFE_TASK_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(
            f"Invalid task_id {task_id!r}: use 1-64 chars from [A-Za-z0-9._-] without '..'."
        )
    return cleaned


def _resolve_repo_root(root: str | Path = ".") -> Path:
    start = Path(root).expanduser().resolve()
    proc = _run_git(start, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0 or not proc.stdout.strip():
        err = (proc.stderr or proc.stdout).strip() or "not a git repository"
        raise RuntimeError(f"Unable to locate git repository root from {start}: {err}")
    return Path(proc.stdout.strip()).resolve()


def _branch_exists(repo_root: Path, branch: str) -> bool:
    proc = _run_git(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    return proc.returncode == 0


def _current_branch(repo_root: Path) -> str:
    proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    return proc.stdout.strip() if proc.returncode == 0 else "HEAD"


def _status_lines(path: Path) -> list[str]:
    if not path.is_dir():
        return []
    proc = _run_git(path, ["status", "--short"])
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _port_map_path(repo_root: Path) -> Path:
    return repo_root / WORKTREES_DIR_NAME / PORT_MAP_FILENAME


def _load_port_map(repo_root: Path) -> dict[str, int]:
    path = _port_map_path(repo_root)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0:
            result[k] = v
    return result


def _save_port_map_atomic(repo_root: Path, port_map: dict[str, int]) -> None:
    path = _port_map_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(port_map, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".port-map-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _allocate_port_offset(port_map: dict[str, int], task_id: str) -> int:
    existing = port_map.get(task_id)
    if isinstance(existing, int) and existing > 0:
        return existing
    used = set(port_map.values())
    offset = PORT_OFFSET_STEP
    while offset in used:
        offset += PORT_OFFSET_STEP
    return offset


def _release_port_offset(repo_root: Path, task_id: str) -> int | None:
    path = _port_map_path(repo_root)
    if not path.is_file():
        return None
    port_map = _load_port_map(repo_root)
    if task_id not in port_map:
        return None
    released = port_map.pop(task_id)
    _save_port_map_atomic(repo_root, port_map)
    return released


def _copy_env_files(repo_root: Path, wt_path: Path) -> list[str]:
    copied: list[str] = []
    for fname in ENV_FILES_TO_COPY:
        src = repo_root / fname
        if src.is_file():
            dst = wt_path / fname
            shutil.copy2(src, dst)
            copied.append(fname)
    return copied


def create_worktree(
    task_id: str,
    root: str | Path = ".",
    base_branch: str | None = None,
    copy_env: bool = False,
) -> dict[str, Any]:
    """Create `.worktrees/<task-id>` on a new branch `wt/<task-id>`."""
    tid = _sanitize_task_id(task_id)
    repo_root = _resolve_repo_root(root)
    wt_root = repo_root / WORKTREES_DIR_NAME
    wt_path = wt_root / tid
    branch = f"{BRANCH_PREFIX}{tid}"

    if wt_path.exists():
        raise ValueError(f"Worktree path already exists: {wt_path}")
    if _branch_exists(repo_root, branch):
        raise ValueError(f"Branch already exists: {branch}")

    wt_root.mkdir(parents=True, exist_ok=True)
    base = (base_branch or "").strip() or _current_branch(repo_root)
    head_proc = _run_git(repo_root, ["rev-parse", base])
    base_head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
    main_changes = _status_lines(repo_root)
    dirty_main_tree = len(main_changes) > 0
    warning = (
        f"Main working tree has {len(main_changes)} uncommitted change(s); "
        "worktree is created from committed HEAD and will not include them."
        if dirty_main_tree
        else None
    )

    proc = _run_git(repo_root, ["worktree", "add", "-b", branch, str(wt_path), base])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or "git worktree add failed"
        raise RuntimeError(err)

    port_map = _load_port_map(repo_root)
    hub_port_offset = _allocate_port_offset(port_map, tid)
    port_map[tid] = hub_port_offset
    _save_port_map_atomic(repo_root, port_map)

    copied_env_files = _copy_env_files(repo_root, wt_path) if copy_env else []

    result: dict[str, Any] = {
        "ok": True,
        "task_id": tid,
        "branch": branch,
        "path": str(wt_path),
        "base": base,
        "base_head_sha": base_head_sha,
        "dirty_main_tree": dirty_main_tree,
        "hub_port_offset": hub_port_offset,
        "copied_env_files": copied_env_files,
    }
    if warning:
        result["warning"] = warning
    return result


def list_worktrees(root: str | Path = ".") -> dict[str, Any]:
    """List active git worktrees with branch names and dirty status."""
    repo_root = _resolve_repo_root(root)
    proc = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or "git worktree list failed"
        raise RuntimeError(err)

    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line == "detached":
            current["branch"] = "(detached)"
        elif line == "bare":
            current["bare"] = True
    if current:
        entries.append(current)

    for item in entries:
        wt_path = Path(str(item.get("path") or ""))
        changes = _status_lines(wt_path)
        item["dirty"] = len(changes) > 0
        item["changes_count"] = len(changes)
        branch = str(item.get("branch") or "")
        item["is_task_worktree"] = branch.startswith(BRANCH_PREFIX)
        item["task_id"] = branch.removeprefix(BRANCH_PREFIX) if branch.startswith(BRANCH_PREFIX) else None

    return {
        "ok": True,
        "repo_root": str(repo_root),
        "count": len(entries),
        "worktrees": entries,
    }


def clean_worktree(
    task_id: str,
    root: str | Path = ".",
    force: bool = False,
) -> dict[str, Any]:
    """Safely remove `.worktrees/<task-id>` and delete branch `wt/<task-id>`."""
    tid = _sanitize_task_id(task_id)
    repo_root = _resolve_repo_root(root)
    wt_path = repo_root / WORKTREES_DIR_NAME / tid
    branch = f"{BRANCH_PREFIX}{tid}"

    removed_worktree = False
    deleted_branch = False
    errors: list[str] = []

    if wt_path.exists():
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(wt_path))
        proc = _run_git(repo_root, args)
        if proc.returncode == 0:
            removed_worktree = True
        else:
            errors.append((proc.stderr or proc.stdout).strip() or "git worktree remove failed")

    _run_git(repo_root, ["worktree", "prune"])

    if _branch_exists(repo_root, branch):
        del_flag = "-D" if force else "-d"
        proc = _run_git(repo_root, ["branch", del_flag, branch])
        if proc.returncode == 0:
            deleted_branch = True
        else:
            errors.append((proc.stderr or proc.stdout).strip() or f"git branch {del_flag} failed")

    released_port_offset: int | None = None
    if removed_worktree or deleted_branch or not wt_path.exists():
        released_port_offset = _release_port_offset(repo_root, tid)

    return {
        "ok": len(errors) == 0,
        "task_id": tid,
        "branch": branch,
        "removed_worktree": removed_worktree,
        "deleted_branch": deleted_branch,
        "released_port_offset": released_port_offset,
        "errors": errors,
    }


def merge_worktree(
    task_id: str,
    root: str | Path = ".",
    delete: bool = False,
    target_branch: str | None = None,
) -> dict[str, Any]:
    """Merge `wt/<task-id>` into the current/target branch with `--no-ff`.

    Aborts safely on merge conflict and refuses to merge a dirty worktree.
    """
    tid = _sanitize_task_id(task_id)
    repo_root = _resolve_repo_root(root)
    wt_path = repo_root / WORKTREES_DIR_NAME / tid
    branch = f"{BRANCH_PREFIX}{tid}"

    if not _branch_exists(repo_root, branch):
        return {
            "ok": False,
            "task_id": tid,
            "branch": branch,
            "error": "branch_not_found",
            "details": f"Branch {branch} does not exist.",
        }

    wt_changes = _status_lines(wt_path)
    if wt_changes:
        return {
            "ok": False,
            "task_id": tid,
            "branch": branch,
            "error": "worktree_dirty",
            "details": f"Worktree {wt_path} has {len(wt_changes)} uncommitted change(s).",
        }

    curr_branch = _current_branch(repo_root)
    if target_branch and target_branch.strip() and target_branch.strip() != curr_branch:
        co = _run_git(repo_root, ["checkout", target_branch.strip()])
        if co.returncode != 0:
            return {
                "ok": False,
                "task_id": tid,
                "branch": branch,
                "error": "checkout_failed",
                "details": (co.stderr or co.stdout).strip(),
            }
        curr_branch = target_branch.strip()

    merge_proc = _run_git(repo_root, ["merge", "--no-ff", "--no-edit", branch])
    if merge_proc.returncode != 0:
        _run_git(repo_root, ["merge", "--abort"])
        return {
            "ok": False,
            "task_id": tid,
            "branch": branch,
            "target_branch": curr_branch,
            "error": "merge_conflict",
            "aborted": True,
            "details": (merge_proc.stderr or merge_proc.stdout).strip(),
        }

    rev_proc = _run_git(repo_root, ["rev-parse", "--short", "HEAD"])
    merge_commit = rev_proc.stdout.strip() if rev_proc.returncode == 0 else ""

    cleaned: dict[str, Any] | None = None
    if delete:
        cleaned = clean_worktree(tid, root=repo_root, force=False)

    return {
        "ok": True,
        "task_id": tid,
        "branch": branch,
        "target_branch": curr_branch,
        "merged": True,
        "merge_commit": merge_commit,
        "deleted": bool(cleaned and cleaned.get("ok")),
        "cleanup": cleaned,
    }
