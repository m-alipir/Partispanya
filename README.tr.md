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

<p align="center"><sub><strong>Gerçek dünya telemetrisi</strong> — 1,610 canlı MCP çağrısı ve 4,805 hook olayı (Antigravity + Codex)</sub></p>

<table>
  <tr>
    <td align="center" width="25%">
      <h1>%59.5</h1>
      <sub><strong>Canlı Net Tasarruf</strong><br />25.1M → 10.2M kr (~3.74M tahm. token) · 422 kr tekrar çekim</sub>
    </td>
    <td align="center" width="25%">
      <h1>%65.5</h1>
      <sub><strong><code>hub_exec</code> Canlı Tasarrufu</strong><br />944 çağrı · 4.92M → 1.72M kr · <code>hub_search</code> %83.3</sub>
    </td>
    <td align="center" width="25%">
      <h1>172 Engel</h1>
      <sub><strong>Hook Koruma Kalkanı</strong><br />4,805 olay · 5.0 ms p50 · +12 tavan, 2 sekme</sub>
    </td>
    <td align="center" width="25%">
      <h1>5 Araç</h1>
      <sub><strong>Sabit MCP Yüzeyi</strong><br />Prompt-cache dostu · 1.15 ms <code>signal_native</code> yönlendirme</sub>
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

`hub setup` 4 kısa adımda kurulum yerini, ajanları, profili (`safe` önerilen) ve opsiyonel skill/panel açılışını ayarlar; mevcut yapılandırmaları `.bak` olarak yedekler. Etkileşimsiz varsayılan kurulum için `hub setup --yes` kullanın ve ardından MCP araçlarının yüklenmesi için yeni bir ajan oturumu açın.

### Günlük Komutlar

| Komut | Ne yapar |
| --- | --- |
| `hub ui --open --background` | Yerel tasarruf ve sağlık panelini terminali kilitlemeden açar |
| `hub report --project .` | Bu repo için Net ROI, MCP kullanımı, hook ve Graphify özetini yazar |
| `hub upgrade --project .` | Eski `.agent-hub/manifest.json` dosyalarını tahribatsız yükseltir |
| `hub update [--check\|--dry-run]` | GitHub sürümlerini kontrol eder ve Partispanya'yı günceller (ajan, skill ve manifest eşitler) |
| `hub --version` | Kurulu Partispanya sürümünü gösterir (`-V`) |
| `hub doctor --json` | Tespit edilen ajanları, hook'ları ve adaptör sağlığını kontrol eder |

<details>
<summary>Manuel / İleri Seviye CLI</summary>

```bash
# Bu repoyu başlat (varsayılan: yalnızca senin makinende gizli; veya ekiple paylaşımlı)
hub init --local-only
hub init --shared

# Global modu, rol şablonlarını veya yoksayılan repoları görüntüle/değiştir
hub mode
hub presets
hub ignore .

# Ajan yapılandırmasını manuel önizle ve uygula (varsayılan profil: safe)
hub sync --preview --agents codex
hub sync --apply --profile safe --agents codex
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
- `hub upgrade --project .`, geriye uyumlu ve tahribatsız manifest yükseltmesi yapar (mevcut rol/ayarları ezmeden eksik alanları ekler).
- `hub ignore <yol>` (veya `--remove`), belirli bir başlatılmamış repo için `SessionStart` uyarısını kapatır.

---

## Mimari

```mermaid
flowchart LR
    U["Kullanıcı / Orchestrator"] --> M["5 Sabit MCP Aracı<br/>hub_read · hub_exec · hub_search<br/>hub_project · hub_raw"]
    U --> H["PreToolUse / SessionStart<br/>signal_native (&lt;2 ms)"]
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
> Her rol tek bir model (`"gpt-6-luna"`) veya birden fazla model listesi (`["model-a", "model-b"]`) kabul eder.  
> **Oturum başlangıcı varsayılanı:** `session_start_mode: "passive_brief"` (otomatik yürütme yapmadan kısa özet verir); `"auto_continue"` opt-in'dir.

### Deterministik `signal_native` Yönlendirme

Ağır bir lokal embedding modeli indirmek yerine `hub route`, zaten açık olan ana LLM'iniz için gerçek mühendislik sinyallerini ve kısa `decision_policy` kartını üretir:

- `retry_count >= 2` / `>= 5` → zorunlu `Expert` eskalasyon kademesi
- `read_only_constraint` (`"fixleme"`, `"değiştirme"`, `"sadece rapor"`, `"do not edit"`, `git status`) → zorunlu `operational` / `light`
- `active_task_inherited` → kısa devam/onay mesajları (`"devam"`, `"tamam"`, `"ok"`) aktif `.agent-hub/STATE.md` görevini devralır
- `blast_radius` → `graphify-out/graph.json` varsa 1-adım etki yarıçapı (yoksa güvenli biçimde `null`)

*(Opsiyonel eski semantic router: `pip install -e ".[semantic]"` kurup `~/.agent-hub/models/router_config.json` içinde `"routing_mode": "semantic_optional"` ayarlayabilirsiniz.)*

### Koruma Kalkanları ve P2 Özellikleri

- **`hub_raw` FTS5 BM25 + `context_lines`:** Saklanan ham araç çıktılarını SQLite FTS5 BM25 sıralaması ve ayarlanabilir çevre satırlarıyla (`context_lines`) arar.
- **`.claude/settings.json` adaptörü:** `hub sync`, Codex, Antigravity ve OpenCode yanında Claude Code hook/MCP ayarlarını da bağlar.
- **Shell unwrapper + Self-Modification Lock:** Hook denetimlerinden önce sarmalanmış shell komutlarını çözer ve ajanların korumalı harness/config dosyalarını sessizce değiştirmesini engeller.
- **Single-Bounce Evidence Gate:** Başarısız deneme sonrası görev ilerletmeden/kapatmadan önce somut doğrulama kanıtı zorunlu kılarak kör tekrar döngülerini keser.
- **Risk Map:** Düzenleme öncesi yüksek etkili dosyaları ve blast-radius sıcak noktalarını işaretler.
- **Solo-first Team Mode:** Tek worker varsayılanıdır; paralel dallara çıkıldığında opt-in ekip koordinasyon metaverisi sunar.

---

## `hub worktree` ile Paralel Worker İzolasyonu

Tek `Worker` varsa worktree açılmaz. **2+ paralel Worker** aynı anda kod yazıyorsa her biri kendi dalında izole edilir:

```bash
hub worktree create t1-api           # .worktrees/t1-api altında wt/t1-api dalı açar (+ deterministik port offset)
hub worktree list                    # aktif worktree'leri, dallarını, port offset'lerini ve dirty durumunu listeler
hub worktree merge t1-api --delete   # temizse --no-ff ile birleştirir (çakışmada abort eder)
hub worktree clean t1-api            # worktree ve geçici dalı siler
```

> **Evrensel orkestrasyon skill'i:** Repoda platform-bağımsız [`skills/multi-agent-orchestration/SKILL.md`](skills/multi-agent-orchestration/SKILL.md) dosyası yerleşiktir; Antigravity, Claude Code, Codex veya OpenCode içine doğrudan yüklenebilir. Tek Worker varsayılanı, fan-out freni, durumsuz brief ve worktree izolasyonunu zorunlu tutarak gereksiz paralel ajan israfını önler.

---

## Yerel Kontrol Paneli (`hub ui`)

`hub ui` komutu, kapattığınızda arka planda daemon bırakmayan hafif Starlette panelini açar:

- Token tasarrufu (canlı oturum Net ROI dahil) ve hook telemetri özetleri
- Proje vitesi, 5 preset ve 3-rol matrisi (+ opsiyonel `Researcher`) düzenleyici (`codex` / `antigravity` / `qwen` / `claude`)
- `.agent-hub/STATE.md` görev kuyruğu, devir mührü ve **Inbox** (bekleyen eskalasyon, gate ve bildirimler)
- Oturum ve Kota X-Ray (vites eşiğini aşan maraton sohbetleri işaretler)
- Canlı `signal_native` yönlendirme simülatörü ve adaptör eşitleme durumu

---

## Benchmark ve Testleri Yeniden Çalıştırma

Yukarıdaki ana metrikler, aktif Antigravity + Codex oturumlarından elde edilen **gerçek dünya çoklu-proje telemetrisine** (1,610 canlı MCP çağrısı ve 4,805 hook olayı) dayanmaktadır. Canlı **Net ROI**, `compute_net_roi` ile hesaplanır ve brüt filtre/cache tasarrufundan `hub_raw` tekrar-çekim karakterleri düşülür.

### Gerçek Dünya Telemetri Kırılımı

| Araç | Çağrı | Ham | Sonrası | Net Tasarruf |
| :--- | ---: | ---: | ---: | ---: |
| `hub_read` | 488 | 19.38M kr | 8.31M kr | **%57.1** |
| `hub_exec` | 944 | 4.92M kr | 1.72M kr | **%65.5** |
| `hub_search` | 129 | 694K kr | 120K kr | **%83.3** |
| `hub_project` | 46 | 80K kr | 51K kr | **%36.2** |
| `hub_raw` | 3 | — | 422 kr tekrar çekim | *tekrar çekim* |
| **Toplam Net ROI** | **1,610** | **25.14M kr** | **10.20M kr** | **%59.5 net** (~3.74M tahm. token, 4 kr/tok) |

> **Hook Koruma Kalkanı:** 4,805 olay (176 `SessionStart`, 504 `Stop`, 1,438 `PreToolUse`) · 172 engelleme (`unbounded-rg` 82, `chained-file-read` 64, `orchestrator-lock` 15 vb.) · 5.0 ms p50 gecikme.

```bash
# Sentetik mikro-benchmark'ları kendi makinenizde yeniden ölçün
python scripts/benchmark.py
python scripts/benchmark.py --json

# Tam E2E test paketi (gerçek MCP stdio, hook'lar, worktree, canlı hub ui)
pytest tests/test_e2e.py -q
```

<details>
<summary>Yeniden Üretilebilir Sentetik Mikro-Benchmarklar (<code>scripts/benchmark.py --json</code>)</summary>

| Benchmark | Ham | Filtrelenmiş | Tasarruf |
| :--- | ---: | ---: | ---: |
| `hub_read` değişmeyen tekrar okuma | 6,482 kr (~1,620 tok) | 59 kr (~15 tok) | **%99.1** |
| `hub_exec` (`pip install` çıktısı) | 2,937 kr | 101 kr | **%96.6** |
| `hub_exec` (`dotnet build` uyarıları) | 2,842 kr | 182 kr | **%93.6** |
| `hub_exec` (80 öğeli JSON çıktısı) | 6,159 kr | 887 kr | **%85.6** |
| `hub_exec` toplam | 11,938 kr | 1,170 kr | **%90.2** |
| `signal_native` yönlendirme (100 tur) | — | **1.15 ms ort.** (min 0.756 ms) | **deterministik** |

</details>

[MIT Lisansı](LICENSE) ile sunulur.
