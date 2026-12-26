<p align="center">
  <a href="README.md">English</a> | <strong>Türkçe</strong>
</p>

<p align="center">
  <img src="docs/assets/hero-banner.svg" alt="Partispanya (agent-hub) banner" width="100%" />
</p>

<p align="center">
  Token kanamasını durduran ve AI kodlama ajanlarını disiplinli tutan yerel MCP sunucusu, CLI ve hook köprüsü.<br />
  <strong>5 sabit araç</strong> · <strong>Prompt cache dostu</strong> · <strong>3-rol orkestrasyon.</strong>
</p>

<br />

<table>
  <tr>
    <td align="center" width="25%">
      <h1>99.1%</h1>
      <sub><strong><code>hub_read</code> Önbellek Tasarrufu</strong><br />6,482 → 59 kr (1,620 → 15 tahm. token)</sub>
    </td>
    <td align="center" width="25%">
      <h1>90.2%</h1>
      <sub><strong><code>hub_exec</code> Filtre Tasarrufu</strong><br />11,938 → 1,170 kr (pip, build &amp; JSON)</sub>
    </td>
    <td align="center" width="25%">
      <h1>1.15 ms</h1>
      <sub><strong><code>signal_native</code> Yönlendirme</strong><br />100 çalıştırma ort. · min 0.756 ms</sub>
    </td>
    <td align="center" width="25%">
      <h1>5 Araç</h1>
      <sub><strong>Sabit MCP Yüzeyi</strong><br />Prompt-cache dostu · sıfır araç şişmesi</sub>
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

Aşağıdaki metni **Codex, Claude Code, Antigravity veya OpenCode** ajanına yapıştırıp kurulumu tek hamlede yaptırabilirsiniz:

```text
Bu repoda Partispanya (agent-hub) kur:
1. `pip install -e .` çalıştır.
2. `.agent-hub/` iskeletini ve proje vitesini oluşturmak için `hub init` çalıştır (kullanıcıya varsayılan model rollerini koruyup korumayacağını veya kendi platform/aboneliğine göre tek ya da virgülle birden fazla modelle özelleştirmek isteyip istemediğini sor).
3. Kurulum sırasında kullanıcıya `multi-agent-orchestration` skill'ini seçtiği platforma kurmak isteyip istemediğini sor (varsayılan: Evet; `--no-skill` ile atlanabilir).
4. `hub sync --apply --profile optimized` ile MCP ve hook adaptörlerini yedekli olarak eşitle (korumalı global dosyalara sormadan yazma).
5. `pytest tests/test_e2e.py -q` ve `hub route "sadece kontrol et, fixleme" --json` ile doğrula.
```

### Klasik CLI Quickstart

```bash
# 1. Kurulum
pip install -e .

# 2. Proje defterini (.agent-hub/) ve proje vitesini oluştur
hub init

# 3. MCP sunucusu ve hook adaptörlerini eşitle (otomatik .bak yedeği alır)
hub sync --apply --profile optimized

# 4. Yerel kontrol panelini aç (projeler, 3-rol matrisi, STATE.md, Kota X-Ray, router sinyalleri)
hub ui
```

> [!TIP]
> Yeni bir projeye başlarken ilk mimari planlama ve `.agent-hub/STATE.md` görev kuyruğunu oluşturmak için **güçlü bir `Orchestrator` model** kullanmanız tavsiye edilir. Plan kilitlendikten sonra `orchestrator-lock` uygulama ve test adımlarını otomatik olarak ucuz `Worker` alt ajanlarına yönlendirir.

> [!IMPORTANT]
> **%100 yerel ve prompt-cache dostu:** Harici telemetri veya zorunlu model sunucusu yoktur; tüm hook ve loglar `~/.agent-hub/` altında cihazınızda kalır. Yalnızca **5 sabit MCP aracı** (`hub_read`, `hub_exec`, `hub_search`, `hub_project`, `hub_raw`) üst prefix'i sabit tutarak API prompt cache (**%90'a varan indirim**) oranını korur.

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

## 3-Rol Matrisi ve Eskalasyon

Her proje ve platform için `.agent-hub/manifest.json` içinde tanımlanır (`hub ui` üzerinden değiştirilebilir):

| Rol | Sorumluluk | Koruma Kuralı |
| :--- | :--- | :--- |
| **`Orchestrator`** | Planlama, mimari kararlar, `.agent-hub/STATE.md` kuyruğu | `orchestrator-lock` doğrudan düzenlemeyi ve ağır döngüleri engeller; `fork_context: false` ile delege eder |
| **`Worker`** | Doğrudan kodlama, test ve operasyonel komutlar | Dar kapsamlı işlerde hızlı ve düşük maliyetli uygulama |
| **`Expert`** | Tıkanan görevleri açma | `retry >= 2`: **salt-okunur teşhis** · `retry >= 5`: **tek noktalı cerrahi müdahale** |

> Platform rollerini (`codex` / `antigravity` / `qwen` / `claude`) özelleştirmek için `hub init --configure` çalıştırın veya `hub ui` panelini kullanın.  
> Her rol tek bir model (`"gpt-6-luna"`) veya birden fazla model listesi (`["model-a", "model-b"]`) kabul eder.

### Deterministik `signal_native` Yönlendirme

Ağır bir lokal embedding modeli indirmek yerine `hub route`, zaten açık olan ana LLM'iniz için gerçek mühendislik sinyallerini ve kısa `decision_policy` kartını üretir:

- `retry_count >= 2` / `>= 5` → zorunlu `Expert` eskalasyon kademesi
- `read_only_constraint` (`"fixleme"`, `"değiştirme"`, `"sadece rapor"`, `"do not edit"`, `git status`, `log`) → zorunlu `operational` / `light`
- `active_task_inherited` → kısa devam/onay mesajları (`"devam"`, `"tamam"`, `"ok"`) aktif `.agent-hub/STATE.md` görevini devralır
- `blast_radius` → `graphify-out/graph.json` varsa 1-adım etki yarıçapı (yoksa güvenli biçimde `null`)

*(Opsiyonel eski semantic router: `pip install -e ".[semantic]"` kurup `~/.agent-hub/models/router_config.json` içinde `"routing_mode": "semantic_optional"` ayarlayabilirsiniz.)*

---

## `hub worktree` ile Paralel Worker İzolasyonu

Tek `Worker` varsa worktree açılmaz. **2+ paralel Worker** aynı anda kod yazıyorsa her biri kendi dalında izole edilir:

```bash
hub worktree create t1-api           # .worktrees/t1-api altında wt/t1-api dalı açar
hub worktree list                    # aktif worktree'leri, dallarını ve dirty durumunu listeler
hub worktree merge t1-api --delete   # temizse --no-ff ile birleştirir (çakışmada abort eder)
hub worktree clean t1-api            # worktree ve geçici dalı siler
```

> **Evrensel orkestrasyon skill'i:** Repoda platform-bağımsız [`skills/multi-agent-orchestration/SKILL.md`](skills/multi-agent-orchestration/SKILL.md) dosyası yerleşiktir; Antigravity, Claude Code, Codex veya OpenCode içine doğrudan yüklenebilir. Tek Worker varsayılanı, fan-out freni, durumsuz brief ve worktree izolasyonunu zorunlu tutarak gereksiz paralel ajan israfını önler.

---

## Yerel Kontrol Paneli (`hub ui`)

`hub ui` komutu, kapattığınızda arka planda daemon bırakmayan hafif Starlette panelini açar:

- Token tasarrufu ve hook telemetri özetleri
- Proje vitesi ve 3-rol matrisi düzenleyici (`codex` / `antigravity` / `qwen` / `claude`)
- `.agent-hub/STATE.md` görev kuyruğu ve devir mührü
- Oturum ve Kota X-Ray (vites eşiğini aşan maraton sohbetleri işaretler)
- Canlı `signal_native` yönlendirme simülatörü ve adaptör eşitleme durumu

---

## Benchmark ve Testleri Yeniden Çalıştırma

Yukarıdaki tüm rakamlar [`scripts/benchmark.py`](scripts/benchmark.py) ile sıfır ağ çağrısıyla doğrudan bu repodan ölçülmüştür:

```bash
# Kendi makinenizde yeniden ölçün
python scripts/benchmark.py
python scripts/benchmark.py --json

# Tam E2E test paketi (gerçek MCP stdio, hook'lar, worktree, canlı hub ui)
pytest tests/test_e2e.py -q
```

`scripts/benchmark.py --json` ölçüm kırılımı:

| Benchmark | Ham | Filtrelenmiş | Tasarruf |
| :--- | ---: | ---: | ---: |
| `hub_read` değişmeyen tekrar okuma | 6,482 kr (~1,620 tok) | 59 kr (~15 tok) | **%99.1** |
| `hub_exec` (`pip install` çıktısı) | 2,937 kr | 101 kr | **%96.6** |
| `hub_exec` (`dotnet build` uyarıları) | 2,842 kr | 182 kr | **%93.6** |
| `hub_exec` (80 öğeli JSON çıktısı) | 6,159 kr | 887 kr | **%85.6** |
| `hub_exec` toplam | 11,938 kr | 1,170 kr | **%90.2** |
| `signal_native` yönlendirme (100 tur) | — | **1.15 ms ort.** (min 0.756 ms) | **deterministik** |

Mimari ayrıntılar için [`BLUEPRINT.md`](BLUEPRINT.md) dosyasına bakın. [MIT](LICENSE) lisansı ile sunulur.
