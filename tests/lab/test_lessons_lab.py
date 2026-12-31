"""Laboratory tests for the 5000-char Lessons Loop (dedup, eviction, diff-approval, rollback)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_hub.lessons import (
    MAX_LESSONS_CHARS,
    add_lesson_candidate,
    apply_staged_compaction,
    build_consolidation_prompt,
    check_consolidation_due,
    get_lessons_context,
    get_lessons_inbox_path,
    get_lessons_md_path,
    get_lessons_meta_path,
    list_lessons_inbox,
    prepare_compaction,
    read_lessons_md,
    rollback_lessons,
)


def test_lessons_lab_50_candidates_hard_cap_eviction_and_diff_approval(tmp_path: Path) -> None:
    """Inject 50 diverse + duplicate candidates, verify <=5000 char hard cap, eviction, and diff-first approval."""
    # 1. Inject 45 unique lessons + 5 exact duplicates of a high-value rule
    high_val = "Always run pytest with -q on Windows PowerShell without && chaining."
    for _ in range(5):
        add_lesson_candidate(
            tmp_path,
            lesson=high_val,
            tags=["windows", "pytest"],
            outcome="worked",
            evidence="exit=0",
            priority=4,
        )

    for i in range(45):
        add_lesson_candidate(
            tmp_path,
            lesson=(
                f"Module rule #{i:02d}: validate input schema before writing state file "
                f"in subsystem component_{i:02d} to avoid silent corruption on Windows."
            ),
            paths=[f"src/agent_hub/mod_{i:02d}.py"],
            tags=[f"mod{i:02d}", "safety"],
            outcome="worked" if i % 2 == 0 else "failed",
            evidence=f"test_mod_{i:02d} pass" if i % 3 == 0 else "",
            priority=1 if i < 30 else 3,
        )

    assert len(list_lessons_inbox(tmp_path)) == 50

    # Lazy consolidation trigger must fire (>= 10 items)
    due = check_consolidation_due(tmp_path)
    assert due["due"] is True
    assert due["inbox_count"] == 50

    # 2. Prepare compaction -> MUST stage diff without mutating lessons.md yet
    staged = prepare_compaction(tmp_path, max_chars=MAX_LESSONS_CHARS)
    assert staged["ok"] is True
    assert staged["requires_approval"] is True
    assert staged["proposed_chars"] <= MAX_LESSONS_CHARS
    assert len(staged["evicted"]) > 0, "Expected overflow lessons to be evicted under 5000-char cap"
    assert len(staged["merged"]) >= 4, "Expected duplicate high-value rule to be merged"
    assert "lessons.md (proposed)" in staged["diff"]
    assert not get_lessons_md_path(tmp_path).exists(), "lessons.md must not be written before user approval"

    # High-value repeated rule must survive in Core with boosted hits
    assert high_val in staged["proposed_text"]
    assert "hits=5" in staged["proposed_text"]

    # 3. User approves -> writes lessons.md and clears consumed inbox
    applied = apply_staged_compaction(tmp_path, approve=True)
    assert applied["ok"] is True
    assert applied["applied"] is True
    assert applied["chars"] <= MAX_LESSONS_CHARS
    assert get_lessons_md_path(tmp_path).is_file()
    assert len(list_lessons_inbox(tmp_path)) == 0

    # 4. Second compaction with a new top-priority lesson -> creates backup & supports rollback
    top_rule = "Never bypass single-bounce verification gate when working tree is dirty."
    add_lesson_candidate(
        tmp_path,
        lesson=top_rule,
        tags=["guards"],
        outcome="worked",
        evidence="test_p2_guards_evidence.py",
        priority=5,
    )
    staged2 = prepare_compaction(tmp_path, max_chars=MAX_LESSONS_CHARS)
    assert staged2["proposed_chars"] <= MAX_LESSONS_CHARS
    assert top_rule in staged2["proposed_text"]

    applied2 = apply_staged_compaction(tmp_path, approve=True)
    assert applied2["backup_path"] is not None
    assert Path(applied2["backup_path"]).is_file()

    # Rollback restores previous version
    rb = rollback_lessons(tmp_path)
    assert rb["ok"] is True
    after_rb = read_lessons_md(tmp_path)["text"]
    assert top_rule not in after_rb
    assert high_val in after_rb


def test_lessons_rejects_oversized_custom_and_short_poison_and_redacts_secrets(tmp_path: Path) -> None:
    """Guardrails: reject trivial/short poison, reject >5000 char custom LLM output, and redact secrets/paths."""
    with pytest.raises(ValueError, match="too short"):
        add_lesson_candidate(tmp_path, lesson="ok fix")

    rec = add_lesson_candidate(
        tmp_path,
        lesson="Never hardcode token ghp_1234567890abcdefghijklmno in C:\\Users\\Alice\\repo\\cfg.py",
        tags=["security"],
        priority=4,
    )["record"]
    assert "ghp_1234567890abcdefghijklmno" not in rec["lesson"]
    assert "C:\\Users\\Alice" not in rec["lesson"]

    with pytest.raises(ValueError, match="exceed hard limit"):
        prepare_compaction(tmp_path, max_chars=5000, custom_content="x" * 5001)


def test_lessons_selective_context_and_weekly_time_trigger(tmp_path: Path) -> None:
    """Verify Core-only + path-matched Scoped injection and 7-day lazy trigger."""
    add_lesson_candidate(
        tmp_path,
        lesson="Core rule: always inspect STATE.md before starting a new task.",
        tags=["workflow"],
        priority=4,
    )
    add_lesson_candidate(
        tmp_path,
        lesson="Scoped rule: use BEGIN IMMEDIATE for SQLite task claims in task_board.",
        paths=["src/agent_hub/task_board.py"],
        tags=["sqlite"],
        priority=2,
    )
    prepare_compaction(tmp_path)
    apply_staged_compaction(tmp_path, approve=True)

    # Without query/path -> only Core injected, not Scoped
    ctx_core = get_lessons_context(tmp_path)
    assert "Core rule:" in ctx_core["text"]
    assert "Scoped rule:" not in ctx_core["text"]

    # With matching path -> both Core and Scoped injected
    ctx_scoped = get_lessons_context(tmp_path, paths=["src/agent_hub/task_board.py"])
    assert "Core rule:" in ctx_scoped["text"]
    assert "Scoped rule:" in ctx_scoped["text"]

    # Simulate 8 days elapsed + 1 new inbox item -> weekly trigger fires
    meta_path = get_lessons_meta_path(tmp_path)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["last_compacted_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    add_lesson_candidate(
        tmp_path,
        lesson="Weekly pending lesson waiting for consolidation review.",
        tags=["weekly"],
        priority=2,
    )
    due = check_consolidation_due(tmp_path)
    assert due["due"] is True
    assert due["days_since_last_compact"] >= 7.9

    prompt = build_consolidation_prompt(tmp_path)
    assert "HARD CONSTRAINT: The final markdown MUST be <= 5000 characters." in prompt
    assert "Weekly pending lesson" in prompt
