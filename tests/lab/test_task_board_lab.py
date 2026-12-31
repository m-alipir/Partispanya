"""Laboratory concurrency & SMAT-pilot tests for the experimental SQLite Task Board."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_hub.config import set_project_tier
from agent_hub.task_board import (
    claim_next_task,
    complete_task,
    create_task,
    get_board_status,
    init_task_board,
    is_experimental_board_enabled,
    render_tasks_md_from_board,
    report_finding,
    set_experimental_board_enabled,
)


def test_experimental_flag_gated_to_large_and_massive_tiers(tmp_path: Path) -> None:
    set_project_tier(tmp_path, "small")
    with pytest.raises(ValueError, match="only supported on"):
        set_experimental_board_enabled(tmp_path, True)

    set_project_tier(tmp_path, "massive")
    res = set_experimental_board_enabled(tmp_path, True, max_workers=10, max_turns=50)
    assert res["enabled"] is True
    assert res["tier"] == "massive"

    # Rollback to legacy via single flag
    off = set_experimental_board_enabled(tmp_path, False)
    assert off["enabled"] is False
    assert is_experimental_board_enabled(tmp_path)["enabled"] is False


def test_task_board_10_concurrent_workers_zero_double_claims(tmp_path: Path) -> None:
    """10 threads racing for 6 tasks must produce exactly 6 unique claims and 0 double-claims."""
    init_task_board(tmp_path, max_workers=10, max_turns=40)
    for i in range(6):
        create_task(tmp_path, task_id=f"T{i+1}", title=f"Parallel module {i+1}", priority=6 - i)

    def _worker(idx: int) -> dict:
        return claim_next_task(tmp_path, worker_id=f"worker-{idx}")

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_worker, range(10)))

    claimed = [r["task"]["id"] for r in results if r.get("ok")]
    assert len(claimed) == 6
    assert len(set(claimed)) == 6, f"Double claim detected: {claimed}"


def test_task_board_lease_expiry_fencing_and_blocking_finding_promotion(tmp_path: Path) -> None:
    """Crashed worker's expired lease is reclaimed; stale worker's late commit is rejected."""
    init_task_board(tmp_path, max_workers=4, max_turns=20)
    create_task(tmp_path, task_id="T1", title="Implement token budget lock", priority=3)
    create_task(tmp_path, task_id="T2", title="Integration test budget lock", depends_on=["T1"], priority=2)

    # T2 cannot be claimed while T1 is not done
    c1 = claim_next_task(tmp_path, worker_id="worker-A", lease_seconds=5.0, now_ts=1000.0)
    assert c1["ok"] is True
    assert c1["task"]["id"] == "T1"
    epoch_a = c1["lease_epoch"]

    c_blocked = claim_next_task(tmp_path, worker_id="worker-B", lease_seconds=5.0, now_ts=1001.0)
    assert c_blocked["ok"] is False
    assert c_blocked["reason"] == "no_ready_tasks"

    # Simulate worker-A crash -> lease expires at t=1010.0 -> worker-B reclaims T1 with new epoch
    c2 = claim_next_task(tmp_path, worker_id="worker-B", lease_seconds=30.0, now_ts=1010.0)
    assert c2["ok"] is True
    assert c2["task"]["id"] == "T1"
    assert c2["reclaimed_leases"] == 1
    epoch_b = c2["lease_epoch"]
    assert epoch_b > epoch_a

    # Late write from crashed worker-A MUST be rejected by fencing epoch
    late = complete_task(
        tmp_path,
        task_id="T1",
        worker_id="worker-A",
        lease_epoch=epoch_a,
        result_summary="stale result",
    )
    assert late["ok"] is False
    assert late["reason"] == "stale_lease_rejected"

    # Worker-B reports 1 blocking finding (auto-enqueued) + 1 suggestion (non-blocking)
    f_block = report_finding(
        tmp_path,
        task_id="T1",
        kind="blocking_finding",
        title="Add parallel budget race test",
        evidence="Two threads read same remaining budget",
        acceptance_ref="AC-1",
        created_by="worker-B",
    )
    assert f_block["promoted_task_id"] is not None

    f_sugg = report_finding(
        tmp_path,
        task_id="T1",
        kind="suggestion",
        title="Add pretty dashboard chart",
        evidence="Nice to have",
        created_by="worker-B",
    )
    assert f_sugg["promoted_task_id"] is None

    # Worker-B completes T1 -> now both T2 and the promoted finding task are claimable
    done_b = complete_task(
        tmp_path,
        task_id="T1",
        worker_id="worker-B",
        lease_epoch=epoch_b,
        result_summary="Atomic lock merged, pytest pass",
    )
    assert done_b["ok"] is True

    status = get_board_status(tmp_path)
    assert status["counts"]["done"] == 1
    assert status["counts"]["ready"] == 2  # T2 + promoted blocking finding
    assert status["counts"]["suggestions"] == 1

    md_path = render_tasks_md_from_board(tmp_path)
    md_text = md_path.read_text(encoding="utf-8")
    assert "Add parallel budget race test" in md_text
    assert "## Suggestions (Non-blocking)" in md_text
    assert "Add pretty dashboard chart" in md_text
