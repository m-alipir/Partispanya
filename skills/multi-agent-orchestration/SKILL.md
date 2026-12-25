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
Follow the project's `.agent-hub/manifest.json` role matrix:
- **Orchestrator:** Owns planning, decisions, and `.agent-hub/STATE.md`; delegates code edits and heavy test loops to Workers instead of running them directly.
- **Worker:** Executes scoped implementation and verification directly without spawning nested sub-agents for routine work.
- **Expert:** Invoked only on stuck retries—`retry >= 2` for read-only root-cause diagnosis, `retry >= 5` for a single-point surgical fix.

## Stateless Brief & Result-Only Output
- Never paste raw chat history or full logs into a sub-agent prompt. Send a stateless brief of **at most 15 lines** with: goal, target files/paths, constraints, and acceptance criteria.
- Expect **result-only output**: short summary, changed file paths, and verification result (no raw log dumps or full file reprints).

## Parallel Isolation & Reactive Wait
- For 2+ parallel editing Workers, isolate each task via `hub worktree create <task-id>` (or an isolated branch). Skip worktrees for a single Worker.
- After launching parallel Workers, **wait reactively** without polling loops. When each finishes, review its result, verify, and integrate cleanly with `hub worktree merge <task-id> --delete`.

## Explicit Override & Close-Out
- If the user explicitly names a model or role override, honor it without silently substituting another model.
- Close out in one concise summary containing: role/model used, changed files, and concrete verification evidence.
