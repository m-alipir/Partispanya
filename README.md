# Partispanya (`agent-hub`)

Token kanamasını ve maraton sohbet maliyetini deterministik olarak frenleyen yerel MCP sunucusu, CLI ve hook köprüsü.

- **Sıfır zorunlu lokal model indirmesi:** Varsayılan yönlendirme modu `signal_native` (`<1 ms`, sıfır ONNX/fastembed yüklemesi).
- **5 sabit MCP aracı (Prompt Cache dostu):** `hub_read`, `hub_exec`, `hub_search`, `hub_project`, `hub_raw`.
- **3-Rol Matrisi (`Orchestrator` / `Worker` / `Expert`):** `orchestrator-lock`, iki kademeli `Expert` eskalasyonu (`retry >= 2` salt-okunur teşhis, `retry >= 5` dar cerrah) ve `.agent-hub/STATE.md` süreklilik defteri.

---

## Quickstart

Yeni bir projeye başlarken ilk planlamayı ve `.agent-hub/STATE.md` görev kuyruğunu oluşturmak için **güçlü bir `Orchestrator` model** kullanmanız tavsiye edilir. Uygulama adımlarını `orchestrator-lock` otomatik olarak ucuz `Worker` alt ajanlarına yönlendirir.

```bash
# 1. Kurulum (sıfır lokal model indirmesi)
pip install -e .

# 2. Proje iskeletini oluştur (.agent-hub/ ve tier algılama)
hub init

# 3. İstemci adaptörlerini ve hook'ları eşitle
hub sync --apply --profile optimized

# 4. Yerel kontrol panelini aç (projeler, 3-rol matrisi, STATE.md, Kota X-Ray, router sinyalleri)
hub ui
```

> **Opsiyonel Semantic Router:** Varsayılan akışta hiçbir büyük model indirilmez. Eski ONNX/fastembed sınıflandırıcısını denemek isteyenler `pip install -e ".[semantic]"` kurup `~/.agent-hub/models/router_config.json` içinde `"routing_mode": "semantic_optional"` ayarlayabilir.

---

## Temel Komutlar

- `hub route "görev metni" --json` — Deterministik sinyaller (`retry_count`, `read_only_constraint`, `active_task_inherited`, `blast_radius`) ve ana LLM için kısa `decision_policy` kartını `<1 ms`'de döndürür.
- `hub state --seal` — `.agent-hub/state.json` ve `.agent-hub/STATE.md` defterini `git status` / `git diff --stat` ile mühürler.
- `hub stats` — Token tasarruf ve hook telemetri özetini gösterir.
- `hub doctor` — Kurulum, MCP bağlantıları ve hook şablonlarını doğrular.
- `hub sync --rollback <backup-id>` — Son `hub sync --apply` yedeğine geri döner.

## Test

```bash
pytest tests/test_e2e.py -q
```

Daha fazla mimari detay için [`BLUEPRINT.md`](BLUEPRINT.md) ve [`HANDOFF.md`](HANDOFF.md) dosyalarına bakın.
