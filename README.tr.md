<p align="center">
  <a href="README.md">English</a> | <strong>Türkçe</strong>
</p>

<p align="center">
  <img src="docs/assets/hero-banner.svg" alt="Partispanya (agent-hub) banner" width="100%" />
</p>

<p align="center">
  Token kanamasını durduran ve AI kodlama ajanlarını disiplinli tutan yerel MCP sunucusu, CLI ve hook köprüsü.<br />
  <strong>5 sabit araç</strong> · <strong>Prompt cache dostu</strong> · <strong>3-rol orkestrasyon (+ opsiyonel <code>Researcher</code>).</strong>
</p>

<br />

<p align="center"><sub><strong>Gerçek dünya telemetrisi</strong> — 2,700+ canlı MCP çağrısı ve 10,500+ hook kontrolü (Antigravity + Codex)</sub></p>

<table>
  <tr>
    <td align="center" width="25%">
      <h1>~%75</h1>
      <sub><strong>Canlı Bağlam Tasarrufu</strong><br />~55M → ~14M kr (~41M kr / ~10M tahm. token tasarrufu)</sub>
    </td>
    <td align="center" width="25%">
      <h1>~41M</h1>
      <sub><strong>Araç Bazlı Karakter Tasarrufu</strong><br /><code>hub_read</code> ~22.7M · <code>hub_search</code> ~13.8M · <code>hub_exec</code> ~3.8M</sub>
    </td>
    <td align="center" width="25%">
      <h1>10,500+</h1>
      <sub><strong>Hook Koruma Kontrolü</strong><br />2,700+ MCP çağrısı · <code>PreToolUse</code>, <code>SessionStart</code> &amp; <code>Stop</code></sub>
    </td>
    <td align="center" width="25%">
      <h1>5 Araç</h1>
      <sub><strong>Sabit MCP Yüzeyi</strong><br />Prompt-cache dostu · deterministik <code>signal_native</code> yönlendirme</sub>
    </td>
  </tr>
</table>

<p align="center">
  <img src="https://img.shields.io/badge/Version-0.3.2-ea580c" alt="Version 0.3.2" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Platform-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-2ea44f" alt="Platforms" />
  <img src="https://img.shields.io/badge/Protocol-MCP-f97316" alt="MCP" />
  <img src="https://img.shields.io/badge/Tools-5%20Fixed-1f6feb" alt="5 Fixed Tools" />
  <img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT" />
</p>

---

## AI Ajanınla Tek Seferde Kur (Install with Your AI Agent)

Aşağıdaki metni **Codex, Claude Code, Antigravity veya OpenCode** ajanına yapıştırın:

```text
Bu makinede Partispanya (agent-hub) kur (Python 3.11+ ve Git gerekir):
1. `python -m pip install git+https://github.com/m-alipir/Partispanya.git` çalıştır
2. `hub setup --yes` çalıştır (mevcut ayarları `.bak` olarak yedekler, tespit edilen ajanları safe profiliyle etkinleştirir)
3. `hub doctor --json` ile doğrula ve özeti paylaş
```

### Hızlı Başlangıç

```bash
pip install git+https://github.com/m-alipir/Partispanya.git   # veya: uv tool install git+https://github.com/m-alipir/Partispanya.git
hub setup
```

`hub setup` 4 kısa adımda kurulum yerini, yapılandırılacak ajanları (`codex`, `claude`, `antigravity`, `opencode`), eşitleme profilini (`safe` önerilen; `standard` ve `optimized` da desteklenir) ve opsiyonel skill/panel açılışını ayarlar; mevcut yapılandırmaları `.bak` olarak yedekler. Etkileşimsiz varsayılan kurulum için `hub setup --yes` kullanın ve ardından MCP araçlarının yüklenmesi için yeni bir ajan oturumu açın.

### Günlük Komutlar

| Komut | Ne yapar |
| --- | --- |
| `hub ui --open --background` | Yerel Canlı Nabız, tasarruf ve sağlık panelini terminali kilitlemeden açar |
| `hub report --project .` | Bu repo için Net ROI, MCP kullanımı, Sohbet Röntgeni, hook ve Graphify özetini yazar |
| `hub limits --max-workers 2` | Proje vitesini ve paralel worker sınırını görüntüler/ayarlar (`.codex/config.toml` eşitler) |
| `hub upgrade [--all]` | Bu repo veya kayıtlı tüm repolar için `.agent-hub/manifest.json` dosyalarını tahribatsız yükseltir |
| `hub update [--check\|--dry-run]` | GitHub sürümlerini kontrol eder ve Partispanya'yı günceller (ajan, skill ve manifest eşitler) |
| `hub state --seal` / `hub handoff` | `.agent-hub/STATE.md` dosyasını git ile mühürler ve sonraki sohbet için temiz devir hazırlar |
| `hub doctor --json` | Tespit edilen ajanları, hook'ları ve adaptör sağlığını kontrol eder (sürüm için `hub --version` / `-V`) |

<details>
<summary>Manuel / İleri Seviye CLI</summary>

```bash
# Bu repoyu başlat (varsayılan: yalnızca senin makinende gizli; veya ekiple paylaşımlı)
hub init --local-only
hub init --shared

# İstatistikleri, global modu, rol şablonlarını veya yoksayılan repoları görüntüle/değiştir
hub stats
hub mode
hub presets
hub ignore .

# Ajan yapılandırmasını manuel önizle, uygula veya geri al (profiller: safe | standard | optimized)
hub sync --preview --agents codex,claude
hub sync --apply --profile safe --agents codex,claude
hub sync --rollback
```

</details>

> [!TIP]
> Yeni bir projeye başlarken ilk mimari planlama ve `.agent-hub/STATE.md` görev kuyruğunu oluşturmak için **güçlü bir `Orchestrator` model** kullanmanız tavsiye edilir. Plan kilitlendikten sonra `orchestrator-lock` uygulama ve test adımlarını otomatik olarak ucuz `Worker` alt ajanlarına yönlendirir.

> [!IMPORTANT]
> **%100 yerel ve prompt-cache dostu:** Harici telemetri veya zorunlu model sunucusu yoktur; tüm hook ve loglar `~/.agent-hub/` altında cihazınızda kalır. Yalnızca **5 sabit MCP aracı** (`hub_read`, `hub_exec`, `hub_search`, `hub_project`, `hub_raw`) üst prefix'i sabit tutarak API prompt cache (**%90'a varan indirim**) oranını korur.

### Global Kurulum Modları (`~/.agent-hub/global.json`)

| Mod (`hub mode <ad>`) | Başlatılmamış Git repolarındaki davranış | Varsayılan `hub init` kapsamı |
| :--- | :--- | :--- |
| **`global_prompt`** *(varsayılan)* | Dosya yazmayan (zero-write) `SessionStart` uyarısı (`--local-only`, `--shared` veya `hub ignore` önerir) | `local_only` (`.git/info/exclude`) |
| **`project_only`** | Uyarı vermez; yalnızca başlatılmış repolar yönetilir | `local_only` (`.git/info/exclude`) |
| **`global_local_only`** | Uyarı vermez; yeni kurulumları varsayılan olarak yerel izolasyona alır | `local_only` (`.git/info/exclude`) |
| **`global_shared`** | Uyarı vermez; yeni kurulumları varsayılan olarak paylaşımlı takibe alır | `shared` |

- `hub init --local-only`, `.agent-hub/` klasörünü `.git/info/exclude` ile yerel tutar (`.gitignore`'a dokunmaz); `hub init --shared` yerel hariç tutmayı atlar.
- `hub upgrade` (veya `hub upgrade --all`), geriye uyumlu ve tahribatsız manifest yükseltmesi yapar (mevcut rol/ayarları ezmeden eksik alanları ekler).
- `hub ignore <yol>` (veya `--remove`), belirli bir başlatılmamış repo için `SessionStart` uyarısını kapatır.

---

## Mimari

```mermaid
flowchart LR
    U["Kullanıcı / Orchestrator"] --> M["5 Sabit MCP Aracı<br/>hub_read · hub_exec · hub_search<br/>hub_project · hub_raw"]
    U --> H["PreToolUse / SessionStart<br/>signal_native kalkanları (&lt;2 ms)"]
    M --> W["Tekil veya Paralel Worker"]
    H --> W
    W --> WT["hub worktree<br/>.worktrees/&lt;task-id&gt; (wt/*)"]
    WT --> S["Stop Hook Mührü<br/>.agent-hub/STATE.md"]
    S -->|"retry &gt;= 2 / &gt;= 5"| E["Expert Eskalasyonu<br/>Teşhis → Cerrahi Müdahale"]
```

---

## 3-Rol Matrisi, Preset'ler ve Eskalasyon

Her proje ve platform için `.agent-hub/manifest.json` içinde tanımlanır (`hub ui` üzerinden değiştirilebilir):

| Rol | Sorumluluk | Koruma Kuralı |
| :--- | :--- | :--- |
| **`Orchestrator`** | Planlama, mimari kararlar, `.agent-hub/STATE.md` kuyruğu | `orchestrator-lock` doğrudan düzenlemeyi ve ağır döngüleri engeller; `fork_context: false` ile delege eder |
| **`Worker`** | Doğrudan kodlama, test ve operasyonel komutlar | Dar kapsamlı işlerde hızlı ve düşük maliyetli uygulama |
| **`Expert`** | Tıkanan görevleri açma | `retry >= 2`: **salt-okunur teşhis** · `retry >= 5`: **tek noktalı cerrahi müdahale** |
| **`Researcher`** *(opsiyonel)* | Geniş repo/doküman taraması ve salt-okunur kanıt toplama | Salt-okunur kısıt; ham keşif çıktısını ana context dışına izole eder |

> Platform rollerini (`codex` / `antigravity` / `qwen` / `claude`) özelleştirmek için `hub init --configure`, `hub presets` çalıştırın veya `hub ui` panelini kullanın.  
> **5 yerleşik preset:** `economy`, `balanced` *(varsayılan)*, `performance`, `long_context`, `custom`.  
> Her rol tek bir model adı veya birden fazla model listesi (`["model-a", "model-b"]`) kabul eder.  
> **Oturum başlangıcı varsayılanı:** `session_start_mode: "passive_brief"` (otomatik yürütme yapmadan kısa özet verir); `"auto_continue"` opt-in'dir.

### Deterministik `signal_native` Yönlendirme

Ağır bir lokal embedding modeli indirmek yerine (0 MB zorunlu model) Partispanya varsayılan olarak hook ve politika katmanında `signal_native` yönlendirmeyi kullanır—araç çağrıları öncesinde gerçek mühendislik sinyallerini deterministik olarak değerlendirir:

- `retry_count >= 2` / `>= 5` → zorunlu `Expert` eskalasyon kademesi (önce teşhis, sonra cerrahi müdahale)
- `read_only_constraint` (`"fixleme"`, `"değiştirme"`, `"sadece rapor"`, `"do not edit"`, `git status`) → zorunlu salt-okunur / operasyonel akış
- `active_task_inherited` → kısa devam/onay mesajları (`"devam"`, `"tamam"`, `"ok"`) aktif `.agent-hub/STATE.md` görevini devralır
- `blast_radius` → `graphify-out/graph.json` varsa 1-adım etki yarıçapı (yoksa güvenli biçimde `null`)

*(Opsiyonel eski semantic router: `pip install -e ".[semantic]"` kurup `~/.agent-hub/models/router_config.json` içinde `"routing_mode": "semantic_optional"` ayarlayabilirsiniz.)*

### Koruma Kalkanları ve Temel Yetenekler

- **`hub_raw` FTS5 BM25 + `context_lines`:** Saklanan ham araç çıktılarını SQLite FTS5 BM25 sıralamasıyla (`ref_id="*"` ve `query`) arar veya çevre satırlarıyla (`context_lines`) kesin satır aralıklarını çeker.
- **Çoklu ajan ve çoklu profil eşitleme:** `hub sync`, Codex, Claude Code (`.claude/settings.json`), Antigravity ve OpenCode için `safe`, `standard` ve `optimized` profillerini `.bak` geri alma güvencesiyle bağlar.
- **Shell unwrapper + Self-Modification Lock:** Hook denetimlerinden önce sarmalanmış shell komutlarını çözer ve ajanların korumalı harness/config dosyalarını sessizce değiştirmesini engeller.
- **Vitese duyarlı worker sınırları ve drift kontrolü:** `hub limits` proje vitesine (`small` / `medium` / `large`) göre paralel alt ajan tavanını ayarlar ve `.codex/config.toml` eşitler; hafif proje drift denetimi ve maraton-kota soğuma mekanizmaları sonsuz döngüleri önler.
- **Single-Bounce Evidence Gate & Risk Map:** Başarısız deneme sonrası somut doğrulama kanıtı zorunlu kılar ve düzenleme öncesi yüksek etkili blast-radius sıcak noktalarını işaretler.
- **Solo-first Team Mode:** Tek worker varsayılanıdır; paralel dallara çıkıldığında opt-in ekip koordinasyon metaverisi sunar.

---

## `hub worktree` ile Paralel Worker İzolasyonu

Tek `Worker` varsa worktree açılmaz. **2+ paralel Worker** aynı anda kod yazıyorsa her biri kendi dalında izole edilir:

```bash
hub worktree create t1-api           # .worktrees/t1-api altında wt/t1-api dalı açar (+ deterministik port offset ve .env kopyası)
hub worktree list                    # aktif worktree'leri, dallarını, port offset'lerini ve dirty durumunu listeler
hub worktree merge t1-api --delete   # temizse --no-ff ile birleştirir (çakışmada güvenle abort eder)
hub worktree clean t1-api            # worktree ve geçici dalı siler (dirty/unmerged ise --force)
```

> **Evrensel orkestrasyon skill'i:** Repoda platform-bağımsız [`skills/multi-agent-orchestration/SKILL.md`](skills/multi-agent-orchestration/SKILL.md) dosyası yerleşiktir; Antigravity, Claude Code, Codex veya OpenCode içine doğrudan yüklenebilir. Tek Worker varsayılanı, fan-out freni, durumsuz brief ve worktree izolasyonunu zorunlu tutarak gereksiz paralel ajan israfını önler.

---

## Yerel Kontrol Paneli (`hub ui`)

`hub ui` (veya `hub ui --open --background`) komutu, `http://127.0.0.1:8765` adresinde hafif Starlette panelini açar (yalnızca localhost mutasyon koruması; ön planda kapatıldığında arka planda daemon bırakmaz):

- **Canlı Nabız & Tasarruf:** Gerçek zamanlı aktivite özeti, Net ROI token tasarrufu, araç bazlı kırılım ve hook koruma telemetrisi
- **Projeler & Sağlık:** Proje vitesi ve paralel worker sınırları (`hub limits`), 5 preset ve 3-rol matrisi (+ opsiyonel `Researcher`), `.agent-hub/STATE.md` görev kuyruğu ve devir mührü, **Proje Sağlık & Müdahale Kutusu (Inbox)** (bekleyen eskalasyonlar, drift uyarıları, gate'ler ve bildirimler) ve Graphify yenileme
- **Ajan Bağlantıları (Sync):** Canlı adaptör durumu, unified diff önizleme, `.bak` yedekli tek tıkla uygulama ve `codex`, `claude`, `antigravity`, `opencode` için geri alma
- **Sohbet & Kota Röntgeni (X-Ray):** Vites eşiğini aşan maraton oturumları işaretler ve temiz devir (handoff) hazırlar

---

## Gerçek Dünya Telemetrisi ve Benchmarklar

Yukarıdaki ana metrikler, aktif Antigravity + Codex oturumlarından elde edilen **gerçek dünya çoklu-proje telemetrisine** (2,700+ canlı MCP çağrısı ve 10,500+ hook kontrolü) dayanmaktadır. Canlı **Net ROI**, `compute_net_roi` ile hesaplanır ve brüt filtre/cache tasarrufundan `hub_raw` tekrar-çekim karakterleri düşülür.

### Gerçek Dünya Telemetri Özeti

| Metrik / Araç | Gerçek Dünya Telemetrisi |
| :--- | :--- |
| **Genel Bağlam Azaltımı** | **~55M → ~14M kr** (**~%75 tasarruf** · **~41M kr** / **~10M tahm. token** tasarrufu) |
| **Aktivite Hacmi** | **2,700+** canlı MCP araç çağrısı · **10,500+** hook koruma kontrolü |
| `hub_read` tasarrufu | **~22.7M kr tasarruf** (SHA-256 oturum önbelleği ve unified diff) |
| `hub_search` tasarrufu | **~13.8M kr tasarruf** (proje vitesine göre sınırlı, dosya bazlı `rg` çıktısı) |
| `hub_exec` tasarrufu | **~3.8M kr tasarruf** (deterministik test/derleme/lint çıktı sıkıştırması) |

```bash
# Sentetik mikro-benchmark'ları kendi makinenizde yeniden ölçün
python scripts/benchmark.py
python scripts/benchmark.py --json

# Tam E2E test paketi (gerçek MCP stdio, hook'lar, worktree, canlı hub ui)
pytest tests/test_e2e.py -q
```

<details>
<summary>Yeniden Üretilebilir Sentetik Mikro-Benchmarklar (<code>scripts/benchmark.py --json</code>)</summary>

| Benchmark | Ham | Filtrelenmiş | Tasarruf / Gecikme |
| :--- | ---: | ---: | ---: |
| `hub_read` değişmeyen tekrar okuma | 3,282 kr (~820 tok) | 60 kr (~15 tok) | **%98.2** (~5.7 ms isabet) |
| `hub_exec` (`pip install` çıktısı) | 2,937 kr | 101 kr | **%96.6** |
| `hub_exec` (`dotnet build` uyarıları) | 2,842 kr | 182 kr | **%93.6** |
| `hub_exec` (80 öğeli JSON çıktısı) | 6,159 kr | 887 kr | **%85.6** |
| `hub_exec` toplam | 11,938 kr | 1,170 kr | **%90.2** |
| `raw_store` FTS5 BM25 arama (20 doküman) | — | **~9.3 ms** | **0 MB zorunlu model** |

</details>

## Ders Çıkarma Sistemi, Deneysel Devasa Pano, Destek Paketi ve Gizlilik

- **5000 Karakter Kotalı Ders Sistemi (`hub lessons`):** Ajanlar somut hata/düzeltme sinyallerini `hub lessons add` (veya `hub_project(action="lessons")`) ile aday havuzuna yazar. Haftalık veya eşik dolunca `hub lessons compact` tüm adayları **5000 karakter sert tavanı** içinde optimize eder, kısa diff üretir ve onayınızla (`hub lessons apply`) önceki sürümü `.agent-hub/lessons-history/` altına yedekleyerek uygular.
- **Tek Komutluk Destek Paketi (`hub bundle` / `GET /api/bundle`):** `doctor.json`, `report.json`, maskelenmiş manifest ve son log satırlarını tek `.zip` dosyasında toplar; API anahtarları, `<HOME>`/`<PROJECT_ROOT>` yolları, kaynak kodu ve ham sohbetler tamamen temizlenir — Discord veya GitHub Issue’da güvenle paylaşılabilir.
- **Deneysel Otonom Görev Panosu (`large` ve `massive` projeler):** Varsayılan kapalı, tek bayrakla açılıp kapanabilen SQLite WAL görev panosu (`hub task enable`). Atomik görev sahiplenme, süreli lease + fencing epoch ve `blocking_finding` / `suggestion` ayrımı sunar.
- **Şeffaf ve Onaylı Telemetri (`hub telemetry`):** **Varsayılan olarak kapalıdır** ve collector endpoint tanımlanmadıkça lokal `dry_run` modunda çalışır (ücretsiz katman **Cloudflare Worker + D1** şablonu `deploy/telemetry-worker/` içindedir). `DO_NOT_TRACK=1` ve `PARTISPANYA_NO_TELEMETRY=1` değişkenlerine her zaman uyar. `hub telemetry preview` ile dışarı gidecek tam JSON’ı görebilirsiniz; kod, dosya yolu, repo adı, prompt veya kişisel veri asla toplanmaz.

[MIT Lisansı](LICENSE) ile sunulur.
