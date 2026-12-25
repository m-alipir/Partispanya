# STATE
## Locked Decisions
- 5 sabit MCP aracı (hub_read, hub_exec, hub_search, hub_project, hub_raw) ve sabit üst prefix korunur; API prompt cache bozulmaz.
- Orchestrator lock kalır; yönlendirme mesajları lazycodex-worker-medium (gpt-6-luna), fork_turns="none" ve fork_context: false içerir.
- Expert escalation iki kademelidir: retry>=2 salt-okunur teşhis, retry>=5 dar cerrahi düzeltme.
- AGENTS.md dosyaları ve global Antigravity token_guard.py kullanıcı talimatı olmadan değiştirilmez.
- Varsayılan routing_mode signal_native (<1 ms, sıfır ONNX/fastembed yüklemesi); eski semantic router yalnızca semantic_optional modda opsi...
## Active Task
- Task: `T5` Signal-native routing, T3c live hub ui verification, and GitHub-ready README Quickstart [completed] (retry=0)
- Target: src/agent_hub/decision_router.py, src/agent_hub/cli.py, src/agent_hub/server.py, src/agent_hub/ui_server.py, pyproject.toml, README.md, +1 more
- Accept: Default routing_mode is signal_native with zero ONNX/fastembed import or down...; Deterministic signals emitted: retry_count>=2 expert escalation, read_only_co...; Compact decision_policy 3-role rule card included in routing JSON; fastembed moved to optional [semantic] extra in pyproject.toml
## Next Queue
- (empty)
## Auto Checkpoint
- TS: 2026-12-25T16:18:38.054136+00:00 | Branch: `main` | Dirty: True
- Git Status: M .agent-hub/STATE.md  M .agent-hub/state.json  M HANDOFF.md ?? .omo/evidence/t4a_baseline_v2.json ?? .omo/evidence/t4b_benchmark.json ??...
- Diff Stat: .agent-hub/STATE.md   | 40 +++++++++++++++++-----------------------  .agent-hub/state.json | 14 +++++++-------  HANDOFF.md            | 1...
- Last Test: UNKNOWN (-)
