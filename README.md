<p align="center">
  <strong>English</strong> | <a href="README.tr.md">Türkçe</a>
</p>

<p align="center">
  <img src="docs/assets/hero-banner.svg" alt="Partispanya (agent-hub) banner" width="100%" />
</p>

<p align="center">
  A local MCP server, CLI, and hook bridge that stops token bleed and keeps AI coding agents disciplined.<br />
  <strong>5 fixed tools</strong> · <strong>Prompt-cache safe</strong> · <strong>3-role orchestration (+ optional <code>Researcher</code>).</strong>
</p>

<br />

<p align="center"><sub><strong>Real-world telemetry</strong> across 2,700+ live MCP calls &amp; 10,500+ hook checks (Antigravity + Codex)</sub></p>

<table>
  <tr>
    <td align="center" width="25%">
      <h1>~75%</h1>
      <sub><strong>Live Context Reduction</strong><br />~55M → ~14M chars (~41M chars / ~10M est. tokens saved)</sub>
    </td>
    <td align="center" width="25%">
      <h1>~41M</h1>
      <sub><strong>Chars Saved by Tool</strong><br /><code>hub_read</code> ~22.7M · <code>hub_search</code> ~13.8M · <code>hub_exec</code> ~3.8M</sub>
    </td>
    <td align="center" width="25%">
      <h1>10,500+</h1>
      <sub><strong>Hook Guardrail Checks</strong><br />2,700+ MCP calls · <code>PreToolUse</code>, <code>SessionStart</code> &amp; <code>Stop</code></sub>
    </td>
    <td align="center" width="25%">
      <h1>5 Tools</h1>
      <sub><strong>Fixed MCP Surface</strong><br />Prompt-cache safe · deterministic <code>signal_native</code> routing</sub>
    </td>
  </tr>
</table>

<p align="center">
  <img src="https://img.shields.io/badge/Version-0.4.3-ea580c" alt="Version 0.4.3" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Platform-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-2ea44f" alt="Platforms" />
  <img src="https://img.shields.io/badge/Protocol-MCP-f97316" alt="MCP" />
  <img src="https://img.shields.io/badge/Tools-5%20Fixed-1f6feb" alt="5 Fixed Tools" />
  <img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT" />
</p>

---

## Install with Your AI Agent

Paste this prompt into **Codex, Claude Code, Antigravity, or OpenCode**:

```text
Install Partispanya (agent-hub) on this machine (requires Python 3.11+ and Git):
1. Run `python -m pip install git+https://github.com/m-alipir/Partispanya.git`
2. Run `hub setup --yes` (backs up existing agent configs as `.bak`, enables detected agents with the safe profile)
3. Verify with `hub doctor --json` and report the summary
```

### Quick Start

```bash
pip install git+https://github.com/m-alipir/Partispanya.git   # or: uv tool install git+https://github.com/m-alipir/Partispanya.git
hub setup
```

`hub setup` guides you through 4 quick choices—where to enable Partispanya, which agents to configure (`codex`, `claude`, `antigravity`, `opencode`), sync profile (`safe` recommended; `standard` and `optimized` also available), and optional skill/dashboard launch—while backing up existing configs as `.bak`. Use `hub setup --yes` for non-interactive defaults, then open a new agent session so the MCP tools load.

### Everyday Commands

| Command | What it does |
| --- | --- |
| `hub ui --open --background` | Open the local Live Pulse, savings & health dashboard without blocking your terminal |
| `hub report --project .` | Print Net ROI, MCP usage, Session X-Ray, hooks, and Graphify summary for this repo |
| `hub limits --max-workers 2` | Inspect or set project tier & parallel worker cap (syncs `.codex/config.toml`) |
| `hub upgrade [--all]` | Non-destructively upgrade `.agent-hub/manifest.json` for this repo or all registered repos |
| `hub update [--check\|--dry-run]` | Check GitHub releases and self-update Partispanya (syncs agents, skill & manifest) |
| `hub state --seal` / `hub handoff` | Git-seal `.agent-hub/STATE.md` and prepare a clean handoff for the next session |
| `hub doctor --json` | Check detected agents, hooks, and adapter health (`hub --version` / `-V` for version) |

<details>
<summary>Manual / Advanced CLI</summary>

```bash
# Initialize this repo (private on your machine by default, or shared with your team)
hub init --local-only
hub init --shared

# Inspect stats, global install mode, role presets, or ignored repos
hub stats
hub mode
hub presets
hub ignore .

# Preview, apply, or rollback agent config changes manually (profiles: safe | standard | optimized)
hub sync --preview --agents codex,claude
hub sync --apply --profile safe --agents codex,claude
hub sync --rollback
```

</details>

> [!TIP]
> When starting a new project, use a **strong `Orchestrator` model** for initial architecture planning and creating the `.agent-hub/STATE.md` task queue. Once planning is locked, `orchestrator-lock` automatically routes execution and tests to low-cost `Worker` sub-agents.

> [!IMPORTANT]
> **100% local & prompt-cache safe:** No external telemetry, no required model server, and all hooks/logs stay on your machine under `~/.agent-hub/`. Exactly **5 fixed MCP tools** (`hub_read`, `hub_exec`, `hub_search`, `hub_project`, `hub_raw`) keep the top prefix stable so API prompt caching (up to **90% input discount**) stays intact.

### Global Install Modes (`~/.agent-hub/global.json`)

| Mode (`hub mode <name>`) | Behavior on uninitialized Git repos | Default `hub init` scope |
| :--- | :--- | :--- |
| **`global_prompt`** *(default)* | Zero-write `SessionStart` prompt suggesting `hub init --local-only`, `--shared`, or `hub ignore` | `local_only` (`.git/info/exclude`) |
| **`project_only`** | No prompt; only initialized repos are managed | `local_only` (`.git/info/exclude`) |
| **`global_local_only`** | No prompt; defaults new inits to local-only isolation | `local_only` (`.git/info/exclude`) |
| **`global_shared`** | No prompt; defaults new inits to shared repo tracking | `shared` |

- `hub init --local-only` excludes `.agent-hub/` via `.git/info/exclude` (never touches `.gitignore`); `hub init --shared` skips local exclusion.
- `hub upgrade` (or `hub upgrade --all`) performs a backward-compatible, non-destructive manifest upgrade (adds missing fields without overwriting existing roles/settings).
- `hub ignore <path>` (or `--remove`) silences the `SessionStart` prompt for a specific uninitialized repo.

---

## Architecture

```mermaid
flowchart LR
    U["User / Orchestrator"] --> M["5 Fixed MCP Tools<br/>hub_read · hub_exec · hub_search<br/>hub_project · hub_raw"]
    U --> H["PreToolUse / SessionStart<br/>signal_native guards (&lt;2 ms)"]
    M --> W["Single or Parallel Workers"]
    H --> W
    W --> WT["hub worktree<br/>.worktrees/&lt;task-id&gt; (wt/*)"]
    WT --> S["Stop Hook Seal<br/>.agent-hub/STATE.md"]
    S -->|"retry &gt;= 2 / &gt;= 5"| E["Expert Escalation<br/>Diagnose → Surgical Edit"]
```

---

## 3-Role Matrix, Presets & Escalation

Configured per project and platform in `.agent-hub/manifest.json` (editable in `hub ui`):

| Role | Responsibility | Guardrail |
| :--- | :--- | :--- |
| **`Orchestrator`** | Planning, architecture decisions, `.agent-hub/STATE.md` queue | `orchestrator-lock` blocks direct edits & heavy loops; delegates with `fork_context: false` |
| **`Worker`** | Direct coding, tests, and operational commands | Fast & low-cost execution on scoped tasks |
| **`Expert`** | Unblocking stuck tasks | `retry >= 2`: **read-only diagnosis** · `retry >= 5`: **single-point surgical edit** |
| **`Researcher`** *(optional)* | Broad repo/doc scouting and read-only evidence gathering | Read-only constraint; keeps raw exploration out of main context |

> Run `hub init --configure`, `hub presets`, or open `hub ui` to customize roles per platform (`codex` / `antigravity` / `qwen` / `claude`).  
> **5 built-in presets:** `economy`, `balanced` *(default)*, `performance`, `long_context`, `custom`.  
> Each role accepts either a single model string or a multi-model list (`["model-a", "model-b"]`).  
> **Session start default:** `session_start_mode: "passive_brief"` (injects a concise summary without auto-executing); `"auto_continue"` is opt-in.

### Deterministic `signal_native` Routing

Instead of downloading a heavy local embedding model (0 MB required), Partispanya defaults to `signal_native` routing inside the hook and policy layer—evaluating real engineering signals deterministically before tool execution:

- `retry_count >= 2` / `>= 5` → mandatory `Expert` escalation stage (diagnose first, then surgical edit)
- `read_only_constraint` (`"do not edit"`, `"report only"`, `"fixleme"`, `git status`) → forced read-only / operational path
- `active_task_inherited` → short continuation prompts (`"continue"`, `"devam"`, `"ok"`) inherit the active `.agent-hub/STATE.md` task
- `blast_radius` → 1-hop `graphify-out/graph.json` impact count (or `null` when no graph exists)

*(Optional legacy semantic router: install `pip install -e ".[semantic]"` and set `"routing_mode": "semantic_optional"` in `~/.agent-hub/models/router_config.json`.)*

### Guardrails & Core Capabilities

- **`hub_raw` FTS5 BM25 + `context_lines`:** Search stored raw tool outputs via SQLite FTS5 BM25 ranking (`ref_id="*"` with `query`) or fetch exact line windows with surrounding `context_lines`.
- **Multi-agent & multi-profile sync:** `hub sync` wires Codex, Claude Code (`.claude/settings.json`), Antigravity, and OpenCode with `safe`, `standard`, and `optimized` profiles plus byte-for-byte `.bak` rollback.
- **Shell unwrapper + Self-Modification Lock:** Unwraps nested shell wrappers before hook checks and blocks agents from silently modifying protected harness/config files.
- **Tier-aware worker caps & drift checks:** `hub limits` caps parallel sub-agents per project tier (`small` / `medium` / `large`) and syncs `.codex/config.toml`; lightweight drift checks and marathon-quota cooldowns prevent runaway loops.
- **Single-Bounce Evidence Gate & Risk Map:** Requires concrete verification evidence after a failed attempt and flags high-impact blast-radius hotspots before edits land.
- **Solo-first Team Mode:** Defaults to a single worker, with opt-in multi-agent coordination metadata when scaling to parallel branches.

---

## Parallel Workers with `hub worktree`

Skip worktrees for a single `Worker`. When **2+ Workers** edit code in parallel, isolate each branch:

```bash
hub worktree create t1-api           # creates .worktrees/t1-api on branch wt/t1-api (+ deterministic port offset & .env copy)
hub worktree list                    # shows active worktrees, branches, port offsets & dirty status
hub worktree merge t1-api --delete   # clean --no-ff merge (aborts safely on conflict)
hub worktree clean t1-api            # remove worktree and branch (use --force if dirty/unmerged)
```

> **Universal orchestration skill:** The repo ships a platform-agnostic [`skills/multi-agent-orchestration/SKILL.md`](skills/multi-agent-orchestration/SKILL.md) you can load directly into Antigravity, Claude Code, Codex, or OpenCode. It enforces the single-worker default, fan-out guardrail, stateless briefs, and reactive worktree isolation to prevent unnecessary parallel agent waste.

---

## Local Dashboard (`hub ui`)

Run `hub ui` (or `hub ui --open --background`) to open the lightweight local Starlette panel at `http://127.0.0.1:8765` (localhost-only mutation guard, no orphan background daemon on foreground exit):

- **Live Pulse & Savings:** Real-time activity summary, Net ROI token savings, per-tool breakdown, and hook guardrail telemetry
- **Projects & Health:** Project tier & parallel worker limits (`hub limits`), 5 presets & 3-role matrix (+ optional `Researcher`), `.agent-hub/STATE.md` task queue & handoff seal, **Project Health & Intervention Inbox** (pending escalations, drift alerts, gates, and notices), and Graphify refresh
- **Agent Sync:** Live adapter status, unified diff preview, one-click apply (with `.bak` backups), and rollback across `codex`, `claude`, `antigravity`, and `opencode`
- **Session & Quota X-Ray:** Flags marathon sessions exceeding tier thresholds and prepares clean handoffs

---

## Real-World Telemetry & Benchmarks

Headline metrics above come from **real-world multi-project telemetry** (2,700+ live MCP calls and 10,500+ hook checks across active Antigravity + Codex sessions). Live **Net ROI** is computed via `compute_net_roi`, subtracting any `hub_raw` refetch characters from gross filter/cache savings.

### Real-World Telemetry Summary

| Metric / Tool | Real-World Telemetry |
| :--- | :--- |
| **Overall Context Reduction** | **~55M → ~14M chars** (**~75% reduction** · **~41M chars** / **~10M est. tokens** saved) |
| **Activity Volume** | **2,700+** live MCP tool calls · **10,500+** hook guardrail checks |
| `hub_read` savings | **~22.7M chars saved** (SHA-256 session cache hits & unified diffs) |
| `hub_search` savings | **~13.8M chars saved** (tier-bounded, file-grouped `rg` output) |
| `hub_exec` savings | **~3.8M chars saved** (deterministic test/build/lint output compression) |

```bash
# Re-run synthetic micro-benchmarks on your machine
python scripts/benchmark.py
python scripts/benchmark.py --json

# Full end-to-end test suite (real MCP stdio, hooks, worktrees, live hub ui)
pytest tests/test_e2e.py -q
```

<details>
<summary>Reproducible Synthetic Micro-Benchmarks (<code>scripts/benchmark.py --json</code>)</summary>

| Benchmark | Raw | After | Saved / Latency |
| :--- | ---: | ---: | ---: |
| `hub_read` unchanged re-read | 3,282 chars (~820 tok) | 60 chars (~15 tok) | **98.2%** (~5.7 ms hit) |
| `hub_exec` (`pip install` log) | 2,937 chars | 101 chars | **96.6%** |
| `hub_exec` (`dotnet build` warnings) | 2,842 chars | 182 chars | **93.6%** |
| `hub_exec` (80-item JSON dump) | 6,159 chars | 887 chars | **85.6%** |
| `hub_exec` total | 11,938 chars | 1,170 chars | **90.2%** |
| `raw_store` FTS5 BM25 search (20 docs) | — | **~9.3 ms** | **0 MB required model** |

</details>

## Lessons Loop, Experimental Massive Board, Support Bundle & Privacy

- **Bounded Lessons Loop (`hub lessons`):** Record concrete mistakes/fixes via `hub lessons add` (or `hub_project(action="lessons")`). Weekly or threshold compaction (`hub lessons compact`) deduplicates and optimizes lessons under a strict **5,000-character hard budget**, stages a unified diff for your review, and backs up previous versions to `.agent-hub/lessons-history/` before `hub lessons apply`.
- **Redacted Support Bundle (`hub bundle` / `GET /api/bundle`):** Generates a local `.zip` containing `doctor.json`, `report.json`, sanitized config, and redacted log tails (secrets, `<HOME>`, `<PROJECT_ROOT>`, and raw transcripts/code stripped) ready to attach to Discord or GitHub Issues.
- **Experimental Autonomous Task Board (`massive` & `large` tiers):** Opt-in SQLite WAL task board (`hub task enable`) with atomic claims, timed leases + fencing epochs, and structured `blocking_finding` vs `suggestion` separation. Disabled by default (`task_board_mode: legacy`).
- **Transparent Opt-In Telemetry (`hub telemetry`):** **Disabled by default** and runs in local `dry_run` mode until an endpoint is configured (free-tier Cloudflare Worker + D1 template included under `deploy/telemetry-worker/`). Always honors `DO_NOT_TRACK=1` and `PARTISPANYA_NO_TELEMETRY=1`. Inspect exact payloads anytime with `hub telemetry preview`. No code, paths, repo names, prompts, or PII are ever collected.

Licensed under the [MIT License](LICENSE).
