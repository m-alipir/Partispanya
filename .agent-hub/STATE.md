# STATE (auto-generated)
- Updated: 2026-12-25T15:23:40+00:00 | Branch: main | Dirty: no
- Last Test/Exec: `.venv\\Scripts\\python.exe -m pytest tests/test_e2e.py -q` — 12/12 PASS
## Locked Decisions
- 5 sabit MCP aracı (hub_read, hub_exec, hub_search, hub_project, hub_raw) ve sabit üst prefix korunur; API prompt cache bozulmaz.
- Proje/platform bazlı 3-Rol (Orchestrator/Expert/Worker): Orchestrator ana pencerede doğrudan kod/ağır test koşturamaz (orchestrator-lock), `lazycodex-worker-medium` (`gpt-6-luna`, `fork_turns="none"`) görevlendirilir (`fork_context: false`).
- Expert (Bilirkişi) 2 kademelidir: retry>=2 salt-okunur nokta atışı teşhis/reçete, retry>=5 yalnız kilitli noktaya dar cerrah müdahalesi.
- Hibrit STATE.md: Stop hook sıfır token ile git status/diff ve son testi mühürler; SessionStart oturum başında 1 kez brifing yükler.
- Maraton sohbet eşiği (45K/60K/80K veya 45dk TTL) dolunca STATE.md mühürlenip taze sohbete geçiş önerilir.
- Karar motoru ONNX semantic router olarak `Qwen/Qwen3-Embedding-0.6B-Q` ile canlı; 240 eğitim kaydı (80/sınıf), 30 gerçek kaynaklı holdout ayrı ve overlap yok. OOF 5-fold: 208/240 (86.67%); holdout: 16/30 (53.33%).
- Antigravity kurulumundaki `token_guard.py` korumalıdır; sync yalnız kanca yapılandırmasını eşitler.
## Completed Tasks
- [x] T1 — Codex orchestrator-lock metinleri ve optimize canlı sync.
- [x] T2 — Proje kurulum/bağlantı görevleri.
- [x] T3b — Temizlenmiş gold, sabit holdout, iki model CV/holdout ve canlı model seçimi.
## Next Queue
1. T3c — `hub ui` gerçek oturumla kullanım ve görsel kabul (bu çevrimde çalıştırılmadı).
## Auto Checkpoint
- `M adapters/antigravity/token_guard.py`
- ` M adapters/codex/codex-stop.mjs`
- ` M adapters/codex/guard-rules.mjs`
- ` M src/agent_hub/cli.py`
- ` M src/agent_hub/config.py`
- ` M src/agent_hub/decision_router.py`
- adapters/antigravity/token_guard.py | 428 ++++++++++++++++++++++++++++++++++--
-  adapters/codex/codex-stop.mjs       |  37 ++++
-  adapters/codex/guard-rules.mjs      |  82 ++++++-
-  src/agent_hub/cli.py                |  60 ++++-
