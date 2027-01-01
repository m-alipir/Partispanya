---
name: nano-coding
description: On-demand lean engineering discipline for feature edits, refactoring, and greenfield modules. Prevents code and context bloat before the first line while preserving Partispanya E2E verification and Evidence Gate standards.
---

# Nano Coding (Partispanya Edition)

Adapted from NVIDIA/NVlabs Nanolize `nano-skill` (Apache 2.0) for Partispanya's tool surface and Evidence Gate. Load on demand via `hub_project(action="skills", query="load:nano-coding")`.

## 1. Before You Write
- **Map blast radius, skip the tour:** Use `hub_project(action="query", query="...")` and `hub_search` to identify touched files, callers, tests, and configs. Honor `exclude_paths` (Do NOT Load) and stop exploring once affected sites are known.
- **Match mode to context:** On edits or bugfixes in an existing repo, preserve its interfaces and conventions so diffs stay tight; fix root causes once in shared code. On greenfield modules, start flat (depth <= 1).
- **Build only requested scope:** Skip speculative flags, unused options, and premature abstractions. A narrow request gets the smallest complete working core.

## 2. Reuse Ladder & Zero Single-Caller Ceremony
Take the first level that works:
1. Omit unrequested scope.
2. Reuse existing repository helpers/patterns.
3. Use stdlib or platform built-ins (`itertools`, `collections`, `dataclasses`, slices).
4. Use already-installed packages instead of adding new dependencies or vendoring code.
5. Write minimal direct code passing only non-default arguments.

Prefer plain functions and native data structures (`dict`, `tuple`, `@dataclass(slots=True)`) over single-caller wrapper classes, factories, registries, or DTO adapters until a second real caller appears.

## 3. Flat Structure, Tables & Break-Even Extraction
- **Break-even helper rule:** Extract a helper only when `def + calls + imports < repeated code` (typically `N >= 2-3` call sites) or at a genuine state/IO boundary.
- **One greppable table:** For 3+ variants differing only in data, drive dispatch, validation, and help from one literal table rather than parallel `if/elif` trees.
- **Single-action branches:** Let branches pick values or callables; write the single call, raise, write, or return once after the branch.
- **Hot inner loops:** Hoist loop-invariant lookups and regex/path normalization outside tight loops.

## 4. Precision, Trust Boundaries & Clean Craft
- **Exact semantics:** Check `x is None` when `0`, `0.0`, `""`, `False`, or `[]` are valid; fail loudly on unknown variants; update shared caches only after fallible operations succeed.
- **Trust boundaries:** Convert malformed untrusted inputs (files, CLI args, JSON, network) into clean errors rather than silent corruption. Swap persisted files atomically via temp file + `os.replace`.
- **Clean craft:** Keep static types, runtime-read docstrings (`--help`), and short 1-line why/invariant comments; avoid redundant narrative comments.

## 5. Verification & Close-Out (Partispanya Override)
- **Never skip real verification or weaken tests:** Always verify non-trivial behavior with real integration/E2E checks (`hub_exec`) matching Partispanya's Evidence Gate. Do **not** modify or soften existing test files outside task scope to force a green run.
- **One pass, then stop:** Update all affected sites together, run verification once, and stop when green. Close out with changed files, concrete verification evidence, and explicit **Unknowns** (any unverified paths or assumptions).
