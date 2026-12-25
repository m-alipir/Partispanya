# Partispanya (`agent-hub`) — Master Devir ve Süreklilik Dosyası (`HANDOFF.md`)

> **Yeni Oturum Talimatı:** Bu dosya, sistemi sıfır bağlam kaybıyla yeni sohbetlerden sonsuz şekilde sürdürmek için tek gerçek kaynaktır. Kodu baştan tarama; önce bu dosyayı, [`.agent-hub/STATE.md`](.agent-hub/STATE.md) durum defterini ve [`.agent-hub/arch.md`](.agent-hub/arch.md) (`Graphify` özeti) dosyasını oku.

---

## 1. Çalışma ve İletişim Kuralları (Kullanıcı Kalibrasyonu)
- **2-Pencere "Mimar Masası" Rolü (VARSAYILAN):** Kullanıcı inşaatı ayrı bir penceredeki başka bir ajana (Neon / Codex / Qwen) kendi eliyle prompt taşıyarak yaptırır. Bu yüzden **açıkça "bunu sen yap / sen denetle" denmedikçe kendi başına (veya kendi içinde gizlice sub-agent açarak) kod yazma, görevleri (`T1`, `T2` vb.) kendin uygulayıp bitirme!** Senin işin:
  1. Kullanıcının fikrini veya diğer ajandan getirdiği çıktıyı tarafsızca değerlendirmek,
  2. Kararları `BLUEPRINT.md` / `HANDOFF.md` dokümanına işlemek,
  3. Kodlama ve uygulama işini kullanıcının diğer penceredeki ajana yapıştırması için **net, kendi kendine yeten kopyala-yapıştır prompt** olarak hazırlamaktır.
- **Peer Engineer Modu:** Boş övgü (`"harika fikir"`, `"süper"` vb.) kullanma. Her öneriyi tarafsızca artı/eksi (**trade-off**) tartısına koy; aşırı karmaşıksa (**overkill**) itiraz edip daha basit alternatifi öner.
- **Dil & Biçim:** Türkçe yanıt ver, teknik terimleri İngilizce koru. Tek parça uzun paragraflar yerine gözü yormayan, konu konu ayrılmış net bloklar kullan.
- **Kilitler:** Hiçbir `AGENTS.md` (proje veya global) açık kullanıcı onayı olmadan değiştirilmez. `>=300` satırlık dosyalarda tam okuma yasaktır (`Graphify` + maks `120` satır aralıklı okuma kullan).

---

## 2. Kilitli Mimari Kararlar (Değişmeyen Anayasa)

1. **Tek Çatı Veri Gümrüğü & Prompt Cache Koruması:**
   - Dışarıya yalnızca sabit 5 MCP aracı açılır: `hub_read`, `hub_exec`, `hub_search`, `hub_project`, `hub_raw`.
   - API Prompt Cache (%90 indirim) hit oranını bozmamak için geçmiş sohbet mesajlarına ve üst sistem prompt'una dokunulmaz; budama yalnızca **yeni araç çıktılarında** yapılır (Windows `\` vs `/` tekilleştirme, değişmeyen dosyada ~15 token hash-ref, değişende unified `diff`, büyük loglarda kırpma + `hub_raw` kaçış kapısı).
2. **Proje & Platform Bazlı 3-Rol Matrisi (`.agent-hub/manifest.json` <-> `hub ui`):**
   - Her projede `codex`, `antigravity` ve `qwen` platformları için değiştirilebilir 3 rol bulunur:
     - **`Orchestrator`** (örn. `gpt-6.3-astra`, `gpt-6.2-sol`, `carbon/neon`): **Sert Orkestratör Kilidi!** Ana pencerede doğrudan dosya düzenleyemez ve ağır terminal/test döngüsü koşturamaz (`orchestrator-lock` engeller). Yalnızca plan/durum yönetir ve işleri `fork_context: false` ile `Worker` alt ajanlarına dağıtır.
     - **`Worker`** (örn. `gpt-6-luna`, `hydrogen/flash`, `qwen3.8-flash`): Görev bazlı doğrudan kodlama/test işçisi (ana pencerede doğrudan `Worker` seçiliyse küçük işleri alt ajansız yapabilir).
     - **`Expert` (Bilirkişi)** (örn. `gpt-6.2-sol`, `gpt-6.1-terra`, `helium`): Her işte çağrılmaz. `retry_count >= 2` olduğunda **salt-okunur teşhis ve nokta atışı reçete danışmanı**; `retry_count >= 5` ağır tıkanmada yalnız kilitlenen tek noktayı açan **dar kapsamlı cerrah**.
3. **Hibrit Durum Defteri & `"Devam"` Garantisi (`SessionStart` + `Stop`):**
   - Görev takibi serbest metinle değil `.agent-hub/state.json` -> `<45` satırlık `.agent-hub/STATE.md` üzerinden yürür.
   - Ajan güncellemeyi unutsa bile her tur sonunda `Stop` hook sıfır token ile gerçek `git status --short`, `git diff --stat` ve son test sonucunu mühürler.
   - Yeni sohbette `"devam"` / `"Sıradaki görevden devam ettir"` yazıldığında `SessionStart` hook 1 kez brifing kartını yükler: yarım kalan `dirty git` veya kırık test varsa önce onu tamamlar/onarır; temizse sormadan sıradaki göreve girer.
4. **Maraton Sohbet Koruması (`%91 Ana Sohbet` Kota Kanaması Çözümü):**
   - Analiz verisinde haftalık Codex kotasının `%78`'ini sadece 3 maraton `Astra` sohbetinin yediği (sub-agent'ların sadece `%7,5` yaktığı) doğrulandı.
   - Proje vitesine göre aktif oturum eşiği (`small: 45K`, `medium: 60K`, `large/game: 80K` veya `>45 dk` TTL boşluğu) aşıldığında `STATE.md` mühürlenip taze sohbete (veya diğer platforma: Codex <-> Antigravity <-> Qwen) geçiş önerilir.
5. **Sinyal-Öncelikli & Native LLM Yönlendirme (Sıfır Zorunlu Lokal Model):**
   - Lokal ONNX/GGUF embedding veya LLM sınıflandırıcı **zorunlu değildir**; kurulum boyutu hafif ve her kullanıcıda kutudan çıktığı gibi çalışır.
   - Kritik kararlar deterministik kurallar ve gerçek mühendislik sinyalleriyle (`<1 ms`, `%99+` güvenilir) yürür: `orchestrator-lock`, `retry_count >= 2` (`Expert` eskalasyonu), `STATE.md` aktif görev mirası (devam mesajları), `graphify` etki yarıçapı (etkilenen modül/düğüm sayısı) ve salt-okunur/kısıt kuralları.
   - Yeni görevlerin zorluk/rol sınıflandırmasını ayrı zayıf bir lokal model yerine, kullanıcının zaten açık olan ana modeli (ChatGPT/Codex, Claude, Neon/Antigravity, Qwen) sistemin sunduğu net karar kural kartı + sinyallere bakarak kendisi yapar. Proje başlangıcında güçlü bir `Orchestrator` modeliyle `.agent-hub/STATE.md` görev kuyruğunun planlanması tavsiye edilir.
   - *(Opsiyonel)* Eski ONNX/fastembed desteği sadece isteyenler için isteğe bağlı ek olarak kalabilir; varsayılan akışta hiçbir büyük model indirilmez ve hiçbir harici model sunucusu gerekmez.

---

## 3. Şu Anki Canlı Kurulum ve Sistem Durumu (Nerede Ne Var?)

- **Repo & Son Commit:** `C:\Users\Mali\Documents\Agy Projects\Partispanya` (push yapılmadı; `tests/test_e2e.py` **13/13 PASS**).
- **Varsayılan Router (`signal_native`):**
  - Sıfır zorunlu lokal model indirme (`fastembed` `pyproject.toml` içinde opsiyonel `[semantic]` extra'ya alındı).
  - Deterministik sinyaller: `retry_count >= 2` -> `expert` (`>= 5` dar cerrah), salt-okunur / negatif kısıt -> `operational/light`, `STATE.md` / `state.json` aktif görev mirası (`active_task_inherited`), `graphify-out/graph.json` etki yarıçapı (`blast_radius`).
  - Eski ONNX/semantic router desteği yalnızca `routing_mode: "semantic_optional"` modunda opsiyonel ve geriye uyumlu olarak korunur.
  - Son optimize canlı eşitleme: `20261225T162624Z-099afe`; Codex, Antigravity ve OpenCode active. `token_guard.py` korumalı hedef olduğu için yazılmadı ve şablon dosyası değişmedi.
  - Loglar: `logs\hooks.jsonl` (canlı Codex + Antigravity hook kayıtları aktif akıyor) ve `logs\telemetry.jsonl`.
  - Tam Yedek: `backups\20261225T162624Z-099afe` (önceki: `20261223T185627Z-5d75b1`).
- **Canlı Bağlı İstemciler:**
  - **Codex:** `C:\Users\Mali\.codex\config.toml` (`model = "gpt-6-luna"`, kodlama dışı şişkin `pdf/spreadsheets/presentations/documents` pluginleri kapalı, `mcp_servers.agent_hub` bağlı) + `C:\Users\Mali\.codex\hooks.json` (`PreToolUse`, `SessionStart`, `Stop` aktif).
  - **Antigravity:** `C:\Users\Mali\.gemini\config\mcp_config.json` (`agent-hub` bağlı) + `C:\Users\Mali\.gemini\config\hooks\token_guard.py` (`orchestrator-lock` aktif; sistem korumalı olduğu için değişiklikte kullanıcı terminalden `Copy-Item` ile kopyalar).
  - **OpenCode / Qwen:** `C:\Users\Mali\.config\opencode\opencode.json` (`agent-hub` bağlı).
  - **Görsel Panel:** `Partispanya` kökünde `.venv\Scripts\hub.exe ui` komutuyla açılır (Tasarruf analizörü, Proje vites & 3-Rol editörü, `STATE.md` kuyruk editörü, Sohbet & Kota Röntgeni).

---

## 4. Tamamlananlar ve Sıradaki Adım

- [x] **T1 — Hook güvenliği:** iki orchestrator-lock mesajı `lazycodex-worker-medium (gpt-6-luna)`, `fork_turns="none"` ve `fork_context: false` ile güncellendi. Tam optimize sync `20261225T151807Z-786a12` ile eşitledi.
- [x] **T2 — Proje saha kurulumu:** önceki görevdeki kurulum ve bağlantı çalışmaları tamamlandı.
- [x] **T3b — Karar modeli:** gürültülü/kırpık satırlar ayıklandı, sınıf/delegasyon kontrolleri yapıldı, holdout gerçek kaynaklardan sabitlendi; 240 doğal Türkçe ağırlıklı eğitim promptu ve iki model karşılaştırması tamamlandı. Qwen3-q güvenilirlik nedeniyle canlı model olarak seçildi.
- [x] **T5 — Sinyal-Öncelikli & Native LLM Yönlendirme + T3c UI Doğrulaması + Quickstart:**
  - Varsayılan `routing_mode: "signal_native"` (`<1 ms` küçük grafikte; gerçek 476 düğümlü `Partispanya` grafiğinde ort. `1.17 ms`, `retry2` simülasyon `0.41 ms`, sıfır ONNX/fastembed yüklemesi).
  - Deterministik `signals` (`retry_count`, `expert_required`, `read_only_constraint`, `active_task_inherited`, `blast_radius`) ve token-ekonomik `decision_policy` kartı eklendi.
  - `fastembed` `pyproject.toml` içinde opsiyonel `[semantic]` extra'ya taşındı.
  - `README.md` Quickstart ve `hub init` tavsiyesi (ilk planlama için güçlü `Orchestrator`) eklendi.
  - `T3c`: Canlı `hub ui` sunucusundaki 11 ana HTTP endpoint (`/` + API) `200 OK` olarak doğrulandı (`.omo/evidence/t5_ui_verification.json`).
  - Optimize sync uygulandı (`20261225T162624Z-099afe`).
- [x] **E2E:** `.venv\Scripts\python.exe -m pytest tests/test_e2e.py -q` — `13 passed`.
- **Kanıt:** `.omo/evidence/t5_summary.json`, `.omo/evidence/t5_ui_verification.json` (önceki: `t3b_final_metrics.json`, `t3b_pytest_e2e.txt`, `t3b_sync_status.json`).
