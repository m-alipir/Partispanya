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

<p align="center"><sub><strong>Real-world telemetry</strong> across 1,610 live MCP calls &amp; 4,805 hook events (Antigravity + Codex)</sub></p>

<table>
  <tr>
    <td align="center" width="25%">
      <h1>59.5%</h1>
      <sub><strong>Live Net Savings</strong><br />25.1M → 10.2M chars (~3.74M est. tokens) · 422 chars refetched</sub>
    </td>
    <td align="center" width="25%">
      <h1>65.5%</h1>
      <sub><strong><code>hub_exec</code> Live Savings</strong><br />944 calls · 4.92M → 1.72M chars · <code>hub_search</code> 83.3%</sub>
    </td>
    <td align="center" width="25%">
      <h1>172 Blocked</h1>
      <sub><strong>Hook Guardrails</strong><br />4,805 events · 5.0 ms p50 · +12 capped, 2 bounced</sub>
    </td>
    <td align="center" width="25%">
      <h1>5 Tools</h1>
      <sub><strong>Fixed MCP Surface</strong><br />Prompt-cache safe · 1.15 ms <code>signal_native</code> routing</sub>
    </td>
  </tr>
</table>

<p align="center">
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

`hub setup` guides you through 4 quick choices—where to enable Partispanya, which agents to configure, sync profile (`safe` recommended), and optional skill/dashboard launch—while backing up existing configs as `.bak`. Use `hub setup --yes` for non-interactive defaults, then open a new agent session so the MCP tools load.

### Everyday Commands

| Command | What it does |
| --- | --- |
| `hub ui --open --background` | Open the local savings & health dashboard without blocking your terminal |
| `hub report --project .` | Print Net ROI, MCP usage, hooks, and Graphify summary for this repo |
| `hub upgrade --project .` | Non-destructively upgrade legacy `.agent-hub/manifest.json` files |
| `hub update [--check\|--dry-run]` | Check GitHub releases and self-update Partispanya (syncs agents, skill & manifest) |
| `hub --version` | Print installed Partispanya version (`-V`) |
| `hub doctor --json` | Check detected agents, hooks, and adapter health |

<details>
<summary>Manual / Advanced CLI</summary>

```bash
# Initialize this repo (private on your machine by default, or shared with your team)
hub init --local-only
hub init --shared

# Inspect or switch global install mode, role presets, or ignored repos
hub mode
hub presets
hub ignore .

# Preview and apply agent config changes manually (safe profile is default)
hub sync --preview --agents codex
hub sync --apply --profile safe --agents codex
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
- `hub upgrade --project .` performs a backward-compatible, non-destructive manifest upgrade (adds missing fields without overwriting existing roles/settings).
- `hub ignore <path>` (or `--remove`) silences the `SessionStart` prompt for a specific uninitialized repo.

---

## Architecture

```mermaid
flowchart LR
    U["User / Orchestrator"] --> M["5 Fixed MCP Tools<br/>hub_read · hub_exec · hub_search<br/>hub_project · hub_raw"]
    U --> H["PreToolUse / SessionStart<br/>signal_native (&lt;2 ms)"]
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
> Each role accepts either a single model string (`"gpt-6-luna"`) or a multi-model list (`["model-a", "model-b"]`).  
> **Session start default:** `session_start_mode: "passive_brief"` (injects a concise summary without auto-executing); `"auto_continue"` is opt-in.

### Deterministic `signal_native` Routing

Instead of downloading a heavy local embedding model, `hub route` emits real engineering signals + a compact `decision_policy` card for the LLM you already have open:

- `retry_count >= 2` / `>= 5` → mandatory `Expert` escalation stage
- `read_only_constraint` (`"do not edit"`, `"report only"`, `"fixleme"`, `git status`) → forced `operational` / `light`
- `active_task_inherited` → short continuation prompts (`"continue"`, `"devam"`, `"ok"`) inherit the active `.agent-hub/STATE.md` task
- `blast_radius` → 1-hop `graphify-out/graph.json` impact count (or `null` when no graph exists)

*(Optional legacy semantic router: install `pip install -e ".[semantic]"` and set `"routing_mode": "semantic_optional"` in `~/.agent-hub/models/router_config.json`.)*

### Guardrails & P2 Features

- **`hub_raw` FTS5 BM25 + `context_lines`:** Search stored raw tool outputs via SQLite FTS5 BM25 ranking with configurable surrounding `context_lines`.
- **`.claude/settings.json` adapter:** `hub sync` wires Claude Code hook/MCP configuration alongside Codex, Antigravity, and OpenCode.
- **Shell unwrapper + Self-Modification Lock:** Unwraps nested shell wrappers before hook checks and blocks agents from silently modifying protected harness/config files.
- **Single-Bounce Evidence Gate:** Requires concrete verification evidence before advancing/closing a task after a failed attempt, avoiding blind retry loops.
- **Risk Map:** Flags high-impact files and blast-radius hotspots before edits land.
- **Solo-first Team Mode:** Defaults to a single worker, with opt-in multi-agent coordination metadata when scaling to parallel branches.

---

## Parallel Workers with `hub worktree`

Skip worktrees for a single `Worker`. When **2+ Workers** edit code in parallel, isolate each branch:

```bash
hub worktree create t1-api           # creates .worktrees/t1-api on branch wt/t1-api (+ deterministic port offset)
hub worktree list                    # shows active worktrees, branches, port offsets & dirty status
hub worktree merge t1-api --delete   # clean --no-ff merge (aborts safely on conflict)
hub worktree clean t1-api            # remove worktree and branch
```

> **Universal orchestration skill:** The repo ships a platform-agnostic [`skills/multi-agent-orchestration/SKILL.md`](skills/multi-agent-orchestration/SKILL.md) you can load directly into Antigravity, Claude Code, Codex, or OpenCode. It enforces the single-worker default, fan-out guardrail, stateless briefs, and reactive worktree isolation to prevent unnecessary parallel agent waste.

---

## Local Dashboard (`hub ui`)

Run `hub ui` to open the lightweight local Starlette panel (no background daemon after exit):

- Token savings (including live-session Net ROI) & hook telemetry analytics
- Project tier, 5 presets & 3-role matrix (+ optional `Researcher`) editor (`codex` / `antigravity` / `qwen` / `claude`)
- `.agent-hub/STATE.md` task queue, handoff seal & **Inbox** (pending escalations, gates, and notices)
- Session & Quota X-Ray (flags marathon sessions exceeding tier thresholds)
- Live `signal_native` router simulator & adapter sync status

---

## Reproduce Benchmarks & Tests

Headline metrics above come from **real-world multi-project telemetry** (1,610 live MCP calls and 4,805 hook events across active Antigravity + Codex sessions). Live **Net ROI** is computed via `compute_net_roi`, which subtracts any `hub_raw` refetch characters from gross filter/cache savings.

### Real-World Telemetry Breakdown

| Tool | Calls | Raw | After | Net Saved |
| :--- | ---: | ---: | ---: | ---: |
| `hub_read` | 488 | 19.38M chars | 8.31M chars | **57.1%** |
| `hub_exec` | 944 | 4.92M chars | 1.72M chars | **65.5%** |
| `hub_search` | 129 | 694K chars | 120K chars | **83.3%** |
| `hub_project` | 46 | 80K chars | 51K chars | **36.2%** |
| `hub_raw` | 3 | — | 422 chars refetched | *refetch* |
| **Total Net ROI** | **1,610** | **25.14M chars** | **10.20M chars** | **59.5% net** (~3.74M est. tokens at 4 chars/tok) |

> **Hook Guardrails:** 4,805 events (176 `SessionStart`, 504 `Stop`, 1,438 `PreToolUse`) · 172 blocked (`unbounded-rg` 82, `chained-file-read` 64, `orchestrator-lock` 15, etc.) · 5.0 ms p50 latency.

```bash
# Re-run synthetic micro-benchmarks on your machine
python scripts/benchmark.py
python scripts/benchmark.py --json

# Full end-to-end test suite (real MCP stdio, hooks, worktrees, live hub ui)
pytest tests/test_e2e.py -q
```

<details>
<summary>Reproducible Synthetic Micro-Benchmarks (<code>scripts/benchmark.py --json</code>)</summary>

| Benchmark | Raw | After | Saved |
| :--- | ---: | ---: | ---: |
| `hub_read` unchanged re-read | 6,482 chars (~1,620 tok) | 59 chars (~15 tok) | **99.1%** |
| `hub_exec` (`pip install` log) | 2,937 chars | 101 chars | **96.6%** |
| `hub_exec` (`dotnet build` warnings) | 2,842 chars | 182 chars | **93.6%** |
| `hub_exec` (80-item JSON dump) | 6,159 chars | 887 chars | **85.6%** |
| `hub_exec` total | 11,938 chars | 1,170 chars | **90.2%** |
| `signal_native` routing (100 runs) | — | **1.15 ms avg** (min 0.756 ms) | **deterministic** |

</details>

Licensed under the [MIT License](LICENSE).
