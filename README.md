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

<p align="center"><sub><strong>Synthetic micro-benchmarks</strong> (<code>scripts/benchmark.py</code> — see live-session Net ROI below)</sub></p>

<table>
  <tr>
    <td align="center" width="25%">
      <h1>99.1%</h1>
      <sub><strong><code>hub_read</code> Cache Savings</strong><br />6,482 → 59 chars (1,620 → 15 est. tokens)</sub>
    </td>
    <td align="center" width="25%">
      <h1>90.2%</h1>
      <sub><strong><code>hub_exec</code> Filter Savings</strong><br />11,938 → 1,170 chars across pip, build &amp; JSON</sub>
    </td>
    <td align="center" width="25%">
      <h1>1.15 ms</h1>
      <sub><strong><code>signal_native</code> Routing</strong><br />avg over 100 runs · min 0.756 ms</sub>
    </td>
    <td align="center" width="25%">
      <h1>5 Tools</h1>
      <sub><strong>Fixed MCP Surface</strong><br />Prompt-cache safe · zero tool bloat</sub>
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

Copy this prompt into **Codex, Claude Code, Antigravity, or OpenCode** and let your agent set everything up in one shot:

```text
Install Partispanya (agent-hub) for this repo:
Prerequisites: Python 3.11+ and Git.
1. Install the published Git candidate with `python -m pip install git+https://github.com/m-alipir/Partispanya.git` (a regular, non-editable install).
2. Change to the project you want to configure, then run `hub init` to create `.agent-hub/` and detect the project tier (optionally pick a role preset with `hub presets`; ask whether to keep default model roles or customize them — single model or comma-separated list).
3. During setup, ask the user whether to install the `multi-agent-orchestration` skill for their selected platform (default: Yes; skipped with `--no-skill`). If a different version already exists, setup saves it beside the skill as a unique `.bak` file before replacing it; identical content needs no backup.
4. Preview the supported Codex, Antigravity, OpenCode, or Claude Code targets before writing config: `hub sync --preview --agents codex` (use a comma-separated `--agents` list for multiple targets). Preview makes no changes.
5. After reviewing the preview, apply it with `hub sync --apply --profile safe --agents codex`. Apply creates `.bak` backups before changing agent configuration; `safe` is the default profile.
6. Verify with `hub doctor --json` and `hub route "check git status only, do not edit" --json`.
```

### 2-Step Quick Start

```bash
# Prerequisites: Python 3.11+ and Git
pip install git+https://github.com/m-alipir/Partispanya.git
hub setup
```

For non-interactive / CI setup using defaults:

```bash
hub setup --yes
```

`hub setup` walks you through install mode (`global_prompt` default), detected agents (`codex`, `claude`, `antigravity`, `opencode`), sync profile (`safe` default vs `optimized`), optional `multi-agent-orchestration` skill install (`--no-skill` to skip), `hub sync --apply` + `hub doctor` health summary, and an optional background UI launch (`--no-ui` to skip).

### Classic CLI Quickstart

```bash
# Prerequisites: Python 3.11+ and Git
# 1. Install from GitHub (regular, non-editable install)
python -m pip install git+https://github.com/m-alipir/Partispanya.git

# 2. Change to the target project directory, then initialize its ledger and detect tier
hub init
# Optional: keep .agent-hub/ local-only via .git/info/exclude (never touches .gitignore), or opt into shared repo tracking
hub init --local-only
hub init --shared

# Optional: inspect or switch global install mode (global_prompt [default] / project_only / global_local_only / global_shared)
hub mode

# Optional: non-destructive manifest upgrade or ignore an uninitialized repo
hub upgrade --project .
hub ignore .

# Optional: inspect or switch role presets (economy / balanced [default] / performance / long_context / custom)
hub presets

# 3. Preview supported targets: codex, antigravity, opencode, claude
hub sync --preview --agents codex

# 4. After reviewing the read-only preview, apply it; .bak backups are created first
#    `safe` is default; `optimized` is opt-in because it tweaks model/plugin settings
hub sync --apply --profile safe --agents codex

# 5. Verify installation and hook/adapter health
hub doctor --json

# 6. Print a project-level Net ROI / X-Ray / hooks / Graphify summary in the terminal
hub report --project .

# 7. Launch the local control panel (add --open --background to keep your terminal free)
hub ui --open --background
```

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

All headline metrics above are **synthetic micro-benchmarks** generated directly by [`scripts/benchmark.py`](scripts/benchmark.py) on real code paths with zero network calls. For real-world accounting, live-session **Net ROI** is computed via `compute_net_roi`, which subtracts any `hub_raw` refetch characters from gross filter/cache savings.

```bash
# Re-run synthetic micro-benchmarks on your machine
python scripts/benchmark.py
python scripts/benchmark.py --json

# Full end-to-end test suite (real MCP stdio, hooks, worktrees, live hub ui)
pytest tests/test_e2e.py -q
```

Measured synthetic micro-benchmark breakdown from `scripts/benchmark.py --json`:

| Benchmark | Raw | After | Saved |
| :--- | ---: | ---: | ---: |
| `hub_read` unchanged re-read | 6,482 chars (~1,620 tok) | 59 chars (~15 tok) | **99.1%** |
| `hub_exec` (`pip install` log) | 2,937 chars | 101 chars | **96.6%** |
| `hub_exec` (`dotnet build` warnings) | 2,842 chars | 182 chars | **93.6%** |
| `hub_exec` (80-item JSON dump) | 6,159 chars | 887 chars | **85.6%** |
| `hub_exec` total | 11,938 chars | 1,170 chars | **90.2%** |
| `signal_native` routing (100 runs) | — | **1.15 ms avg** (min 0.756 ms) | **deterministic** |

Licensed under the [MIT License](LICENSE).
