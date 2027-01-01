---
name: multi-agent-orchestration
description: Platform-agnostic 3-role multi-agent orchestration rules with single-worker default, fan-out guardrail, stateless briefs, and worktree isolation.
---

# Multi-Agent Orchestration

Use these rules in any coding agent runtime (Antigravity, Claude Code, Codex, OpenCode) to keep context lean and prevent wasted parallel agent fan-out.

## Single-Worker Default & Fan-Out Guardrail
- **Default is always 1 Worker.** Never split small docs, config, README, or git-push tasks—or work touching `< 3` independent modules—across multiple Workers; batch them into one Worker.
- Spawn **parallel Workers (2–4)** only for genuinely independent, heavy tasks (code + tests) that touch disjoint file sets.
- If a task fits cleanly in a single edit-and-verify pass, avoid spawning unnecessary coordinators or extra sub-agents.

## 3-Role Dispatch Gate
Follow the project's `.agent-hub/manifest.json` role matrix (repos without `.agent-hub/manifest.json` are unmanaged and pass through hooks):
- **Orchestrator:** Owns planning, decisions, and `.agent-hub/STATE.md`; delegates code edits and heavy test loops to Workers instead of running them directly.
- **Orchestrator Primary-Source Reading (`orchestrator-read-policy`):** Orchestrator may directly read normal Markdown docs (`.md` <= 48 KB and <= 1000 lines, non-log/non-dump) and images (`.png`, `.jpg`, `.webp`, etc.) for architectural/UX reasoning. Always delegate `.pdf`, `.txt`, `.log`/`.jsonl`/`.csv`/`.xml`/`.sql`, large `.json`/`.yaml` (> 24 KB), oversized or log-like `.md`, and bulk multi-file comparisons to a Worker (Luna/Flash) for mechanical indexing and structured summaries.
- **Worker:** Executes scoped implementation and verification directly without spawning nested sub-agents for routine work.
- **Expert:** Invoked only on stuck retries—`retry >= 2` for read-only root-cause diagnosis, `retry >= 5` for a single-point surgical fix. An explicit `read-only` request always overrides `retry >= 5` `surgical_edit`.
- **Researcher (optional 4th role):** Proactive read-only role that stays project-aware via `ARCH.md`, `STATE.md`, and `graphify` passport; inherits the `worker` model if unbound.
- **Presets & Guardrails:** 5 configurable presets (`economy` / `balanced` / `performance` / `long_context` / `custom`) with editable role flags and a `user_hard_limits` guardrail.
- **Routing:** `hub_project route` evaluates the scoped task file count, not total repository size.
- **Guards & Auto-Resume:** `SessionStart` defaults to `passive_brief` mode (follow the user prompt first; resume only on explicit request or `auto_continue`). Completed/blocked tasks are never auto-resumed. `hub handoff` and diagnostics (`hub doctor --json`) are never blocked by the quota guard.

## Stateless Brief & Result-Only Output
- Never paste raw chat history or full logs into a sub-agent prompt. Send a stateless brief of **at most 15 lines** with: goal, target files/paths, **Do NOT Load** (`exclude_paths` to skip unrelated dirs/files), constraints, and acceptance criteria.
- **Docs Over Outputs (L3 vs L4):** Treat `.agent-hub/docs/`, `.agent-hub/lessons.md`, and `locked_decisions` as authoritative rules; never copy patterns from older worker outputs or transcripts.
- **On-Demand L3 Skills:** Load specialized skills lazily only when needed via `hub_project(action="skills", query="load:<name>")` (e.g. `load:nano-coding` for lean implementation/refactoring).
- Expect **result-only output**: short summary, changed file paths, verification evidence, and explicit **Unknowns** (unverified assumptions or coverage gaps listed openly instead of guessed; no raw log dumps or full file reprints).

## Parallel Isolation & Reactive Wait
- For 2+ parallel editing Workers, isolate each task via `hub worktree create <task-id>` (or an isolated branch). Skip worktrees for a single Worker. Worker worktrees isolate state in `.agent-hub/workers/<task_id>.json` and report `dirty_main_tree` and `base_head_sha`.
- After launching parallel Workers, **wait reactively** without polling loops. When each finishes, review its result, verify, and integrate cleanly with `hub worktree merge <task-id> --delete`.

## MCP Tool Contracts (`hub_read` / `hub_exec`)
- `hub_read`: supports `.ts`/`.tsx` text (binary sniff for MPEG-TS), isolates cache by `agent_id` and `context_generation`, never returns `CACHE_HIT` on truncated reads, and guarantees `CACHE_HIT` refs remain valid for `hub_raw`.
- `hub_exec`: always returns structured `[EXIT_CODE: ...]` on non-zero exit or timeout (`timeout_sec`, `AGENT_HUB_EXEC_TIMEOUT_SEC`), preserves unfiltered redacted output in `hub_raw`, and honors `PARTISPANYA_DISABLED=1` kill-switch.
- `hub_raw` & Diagnostics: use `hub_raw(ref_id="*", query=...)` for FTS5 BM25 retrieval across preserved outputs (`context_lines=3`), `invalidate_on_compact` to clear stale read caches after compaction, and `hub doctor --json` for machine-readable health checks.

## Governance, Risk & Evidence Gate
- **Single-Bounce Evidence Gate:** Close tasks with a compact verification bundle at `.agent-hub/evidence/<task-id>.json` (command, exit code, summary) instead of re-pasting full logs.
- **Risk Map:** Respect `.agent-hub/risk-map.json` — agents cannot downgrade human-marked `high` or `critical` risk paths.
- **Self-Modification Lock:** Never alter guard hooks, policy rules, or `AGENTS.md` without explicit user approval.
- **Global Install Modes & Lifecycle:** Configure global behavior via `hub mode` (`global_prompt` [default], `project_only`, `global_local_only`, `global_shared`); uninitialized git repos get a zero-write `SessionStart` prompt when enabled. Use `hub init --local-only` to isolate `.agent-hub/` via `.git/info/exclude`, `hub upgrade` for non-destructive manifest updates, and `hub report --project .` for ROI/X-Ray/health summaries.

## Explicit Override & Close-Out
- If the user explicitly names a model or role override, honor it without silently substituting another model.
- Close out in one concise summary containing: role/model used, changed files, and concrete verification evidence.
