# STATE
## Locked Decisions
- 5 sabit MCP aracı (hub_read, hub_exec, hub_search, hub_project, hub_raw) ve sabit üst prefix korunur; API prompt cache bozulmaz.
- Orchestrator lock kalır; yönlendirme mesajları lazycodex-worker-medium (gpt-6-luna), fork_turns="none" ve fork_context: false içerir.
- Expert escalation iki kademelidir: retry>=2 salt-okunur teşhis, retry>=5 dar cerrahi düzeltme.
- AGENTS.md dosyaları ve global Antigravity token_guard.py kullanıcı talimatı olmadan değiştirilmez.
- Varsayılan routing_mode signal_native (<1 ms, sıfır ONNX/fastembed yüklemesi); eski semantic router yalnızca semantic_optional modda opsi...
## Active Task
- Task: `T7` Git worktree isolation (hub worktree) and public push privacy cleanup [completed] (retry=0)
- Target: .gitignore, BLUEPRINT.md, HANDOFF.md, src/agent_hub/skill_loader.py, src/agent_hub/worktree_manager.py, src/agent_hub/cli.py, +2 more
- Accept: .omo/ and .worktrees/ added to .gitignore and .omo/ untracked from git index; Zero personal C:\Users\Mali paths remaining in tracked code/docs; hub worktree create|list|merge|clean implemented and wired into decision_policy; tests/test_e2e.py passes 14/14 including real worktree lifecycle test
## Next Queue
- (empty)
## Auto Checkpoint
- TS: 2026-12-25T16:46:15.290643+00:00 | Branch: `main` | Dirty: True
- Git Status: M .agent-hub/STATE.md  M .agent-hub/state.json  M .gitignore  M BLUEPRINT.md  M HANDOFF.md  M src/agent_hub/decision_router.py  M src/age...
- Diff Stat: .agent-hub/STATE.md              | 23 ++++++++++++++---------  .agent-hub/state.json            | 10 ++++++----  .gitignore...
- Last Test: UNKNOWN (-)
