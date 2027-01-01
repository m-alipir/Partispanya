# Third-Party Notices

Partispanya (`agent-hub`) itself is licensed under the MIT License (see [`LICENSE`](LICENSE)).
This project incorporates concepts, adapted code portions, and optional integrations from the following third-party open-source projects:

## Adapted / Referenced Components

### RTK (`rtk-ai/rtk`)
- **Repository:** https://github.com/rtk-ai/rtk
- **License:** Apache License 2.0 (OSS portions)
- **Usage in Partispanya:** Execution and search output filtering heuristics adapted from RTK OSS components into `src/agent_hub/exec_filter.py` (including ANSI/OSC stripping inspired by `text/src/lib.rs`, log deduplication/aggregation inspired by `src/cmds/system/log_cmd.rs`, and command output filtering patterns).

### Graphify (`Graphify-Labs/graphify`)
- **Repository:** https://github.com/Graphify-Labs/graphify
- **License:** Apache License 2.0 (with prior MIT License NOTICE)
- **Usage in Partispanya:** Integrated as an external local CLI tool for code dependency mapping (`graphify-out/graph.json` and `graphify-out/GRAPH_REPORT.md`) consumed by `src/agent_hub/project_graph.py` and `src/agent_hub/decision_router.py` (`blast_radius`). Prior MIT copyright and permission notices are preserved per the upstream NOTICE.

### Nanolize (`NVlabs/nanolize`)
- **Repository:** https://github.com/NVlabs/nanolize
- **License:** Apache License 2.0
- **Usage in Partispanya:** Lean engineering principles in `skills/nano-coding/SKILL.md` are adapted from `nano-skill/SKILL.md` (with Partispanya E2E/Evidence Gate verification overrides), and verifier-integrity patterns (`output_sha256` evidence binding and out-of-scope test modification signals) are inspired by Nanolize's verification workflows.

### Interpretable Context Methodology (`RinDig/Interpretable-Context-Methodology`)
- **Repository:** https://github.com/RinDig/Interpretable-Context-Methodology
- **License:** MIT License
- **Usage in Partispanya:** Context discipline concepts (negative scope `exclude_paths`, `Docs Over Outputs` L3/L4 separation, and compact doc line-budget hygiene checks in `src/agent_hub/doctor.py`) are adapted as lightweight conventions without runtime dependencies.

## Optional Integrations

The following projects are referenced or supported as optional external integrations and remain governed by their respective MIT licenses:

### `ccusage`
- **License:** MIT License
- **Notes:** Optional token usage reporting integration for cost and usage analysis.

### `CCManager`
- **License:** MIT License
- **Notes:** Optional multi-session / agent workspace management integration pattern.

### `CCPM`
- **License:** MIT License
- **Notes:** Optional project/task workflow management integration pattern.
