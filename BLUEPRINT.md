# Partispanya (`agent-hub`) — Mimari ve Uygulama Blueprint'i

> **Hedef:** Codex, Antigravity ve Qwen/OpenCode ajanlarının önüne geçen; kaba token kanamalarını deterministik olarak kesen, proje/görev yapısını standartlaştıran ve prompt cache bütünlüğünü bozmayan **tekil yerel MCP Sunucusu + CLI + Hook Köprüsü**.

---

## 1. Kapsam ve Kesin Sınırlar (Anti-Goals)

**Yapılacaklar (MVP Çekirdeği):**
1. **Sabit 5 Araçlı MCP Sunucusu:** `hub_read`, `hub_exec`, `hub_search`, `hub_project`, `hub_raw`.
2. **Proje Ölçeği & Otomatik Vites (`hub init`):** Proje büyüklüğüne göre (`small` / `medium` / `large`) okuma ve çıktı tavanlarını otomatik ayarlayan `.agent-hub/` iskeleti.
3. **Path-Normalized Read/Diff Cache:** Aynı oturumda değişmeyen dosyaya ~15 token referans, değişen dosyaya yalnızca unified `diff` dönen katman.
4. **Deterministik Çıktı Kırpıcı + `rtk` Köprüsü:** Terminal, test, `git` ve `rg` çıktılarını sıkıştıran, ham veriyi diskte `ref_id` ile saklayan katman.
5. **Graphify Entegrasyonu:** Körlemesine kod taraması yerine yerel `graphify` (`graph.json` / `GRAPH_REPORT.md`) sorgusuyla yapısal bağlam getiren köprü.
6. **Hook & Config Onarıcı (`hub doctor`):** Codex ve Antigravity hook şemalarını düzelten, gerçek `hooks.jsonl` logu üreten ve ileride eğitilecek **Decision Model** için `telemetry.jsonl` biriktiren adaptörler.

**Kesin Yasaklar (Over-Engineering Koruması):**
- **Sohbet geçmişine (history) müdahale YASAK:** API prompt cache indirimini (%90) bozmamak için sistem prompt'u, araç şemaları ve geçmiş turlar değiştirilmez; yalnızca **yeni araç çıktıları** içeri girmeden budanır.
- **Faz 1'de ML/ONNX model (`ctxprune`, `headroom`, custom classifier) kurulumu YASAK:** Önce deterministik kurallar + telemetri kaydı kurulacak; ML sınıflandırıcı yalnızca biriken `telemetry.jsonl` verisiyle Faz 2'de eğitilecek.
- **Web/Electron arayüzü YASAK:** Görünürlük yalnızca `hub stats` ve `hub doctor` CLI komutlarıyla sağlanacak.
- **Erken adım sayısında (örn. 25. adım) zorunlu oturum kesme YASAK:** Yeni oturum uyarısı yalnızca **cache TTL dolduğunda** (son işlemden >45 dk geçtiğinde) verilecek.

---

## 2. Zorunlu Açık Kaynak Referans Kuralı (Sıfırdan Uydurma Yasağı)

Geliştirmeye başlamadan önce kök dizinde `.gitignore` içine `_references/` eklenmeli ve aşağıdaki repolar `_references/` altına `--depth 1` ile çekilerek ilgili mekanizmalar **birebir incelenip uyarlanmalıdır** (sıfırdan rastgele regex/mimari uydurmak yasaktır):

| Referans Repo (Tam URL) | Alınacak / Sarmalanacak Tam Mekanizma |
| :--- | :--- |
| `https://github.com/rtk-ai/rtk` | Sistemde `rtk` binary varsa `hub_exec` komutları doğrudan `rtk` üzerinden geçirilir. Yoksa `rtk`'nın `git diff/status`, test runner ve build log gruplama/ANSI temizleme kuralları port edilir; `bypass` kaçış bayrağı korunur. |
| `https://github.com/ooples/token-optimizer-mcp` | SQLite/bellek tabanlı oturum önbelleği, dosya değişikliklerinde tam metin yerine `diff` dönme mantığı ve ~150 token'lık mikro proje özeti yapısı birebir temel alınır. |
| `https://github.com/ojuschugh1/sqz` | Değişmeyen dosya okumalarında gövde yerine kısa referans etiketi (`[CACHE_HIT §ref:<hash>§ — unchanged since step <n>]`) dönme kontratı alınır. |
| `https://github.com/Graphify-Labs/graphify` (`graphifyy`) | Sıfırdan AST parser yazılmaz. `graphify` CLI (`graphify-out/graph.json` ve `GRAPH_REPORT.md`) doğrudan çağrılır ve `hub_project(action="arch" \| "query")` içinden sunulur. |
| `https://github.com/CefBoud/dynamiccontextloading` | MCP şema şişkinliğini önlemek için dışarıya yalnızca sabit 5 çekirdek araç açılır; alt aksiyonlar parametreyle yönlendirilir. |

---

## 3. Teknik Yığın ve Dizin Mimarisi

- **Dil & Çalışma Zamanı:** Python 3.11+ (`uv` veya `pip`, resmi `mcp` SDK / FastMCP, standart kütüphane `sqlite3`, `hashlib`, `difflib`, `pathlib`). Hook adaptörleri `<20ms` açılış süresi için sıfır bağımlılıklı (`codex-pre-cmd.mjs` saf Node ESM, `token_guard.py` saf Python stdlib) kalır.

```text
Partispanya/
├── pyproject.toml
├── BLUEPRINT.md
├── _references/                 # git-ignored; klonlanan açık kaynak referanslar
├── src/agent_hub/
│   ├── server.py                # Sabit 5 araçlı MCP stdio sunucusu
│   ├── cli.py                   # `hub init`, `hub stats`, `hub doctor` komutları
│   ├── config.py                # Proje ölçeği algılama ve otomatik vites limitleri
│   ├── cache_read.py            # Windows path normalizasyonu + SHA-256 hash/diff cache
│   ├── exec_filter.py           # `rtk` köprüsü + deterministik satır/byte kırpma + binary guard
│   ├── project_graph.py         # `.agent-hub/` yönetimi + Graphify sorgu sarmalayıcısı + TTL kontrolü
│   ├── raw_store.py             # Kırpılan ham çıktıların diskteki geçici deposu (`hub_raw`)
│   └── telemetry.py             # `hooks.jsonl` ve Decision Model eğitim verisi (`telemetry.jsonl`)
├── adapters/
│   ├── codex/                   # `codex-pre-cmd.mjs` ve `guard-rules.mjs` şablonları
│   └── antigravity/             # Protojson `overwrite` destekli `token_guard.py` şablonu
└── tests/
    └── test_e2e.py              # Gerçek stdio MCP ve hook stdin/stdout entegrasyon testleri
```

---

## 4. Çekirdek Mekanik Kontratlar

### 4.0 Sabit 5 MCP Araç İmzası (`server.py`)
- `hub_read(path: str, start_line: int | None = None, end_line: int | None = None, session_id: str = "default", force_full: bool = False)`
- `hub_exec(command: str, cwd: str | None = None, bypass_filter: bool = False)`
- `hub_search(pattern: str, path: str = ".", max_matches: int = 60)`
- `hub_project(action: Literal["status", "arch", "query", "tasks"], query: str | None = None, task_update: str | None = None)`
- `hub_raw(ref_id: str, start_line: int = 1, end_line: int = 120)`

### 4.1 Otomatik Proje Vitesi (`.agent-hub/manifest.json`)
`hub init` kaynak dosya sayısına ve proje işaretçilerine (`.csproj`/`Assets`/`ProjectSettings` -> oyun/büyük motor) bakarak profili seçer:
- **`small`** (<50 kaynak dosya): `hub_read` tavanı `120` satır | `hub_exec` & `hub_search` tavanı `4.000` kr.
- **`medium`** (50–500 dosya): `hub_read` tavanı `180` satır | `hub_exec` & `hub_search` tavanı `8.000` kr.
- **`large`** (>500 dosya veya Oyun projesi): `hub_read` tavanı `260` satır | `hub_exec` & `hub_search` tavanı `14.000` kr.
- **Emniyet Sübabı:** Tavanı aşan her çıktı kırpılır, tam metin `~/.agent-hub/raw/<ref_id>.txt` altına yazılır ve çıktının sonuna `[TRUNCATED: <shown>/<total> lines. Need exact missing lines? Call hub_raw(ref_id="<ref_id>", start_line=..., end_line=...)]` eklenir.

### 4.2 Path-Normalized Read & Diff (`hub_read`)
- Windows yol farklarını (`core\multitask.py` vs `core/multitask.py`) tekilleştirmek için her yol `os.path.normcase(os.path.realpath(path))` ile kanonikleştirilir.
- Aynı `session_id` içinde dosya SHA-256 özeti değişmediyse içerik basılmaz, ~15 token referans döner (`force_full=True` verilmedikçe). Dosya değiştiyse önceki okunan kopyaya göre sadece unified `diff` döner.
- Binary/görsel uzantılar (`.png`, `.jpg`, `.ogg`, `.mp4`, `.ts`, `.dll`, `.pdf`) metin olarak okunamaz; boyut + metadata özeti döner.

### 4.3 Standart Proje & Görev İskeleti (`hub init` & `hub_project`)
Her projede mimariyi, görev takibini ve belge yerini tekrar anlatma sorununu bitirmek için `hub init`:
1. `.agent-hub/` altında `manifest.json`, `arch.md`, `tasks.md` ve `docs/` klasörünü oluşturur.
2. Kök dizinde `>200` satırlık şişkin `CLAUDE.md` gibi dosyalar varsa (kullanıcı onayıyla / `--archive-bloat` bayrağıyla) `.agent-hub/docs/legacy-instructions.md` altına taşır ve yerine **<80 satırlık sabit indeks şablonu** üretir *(Not: Mevcut `AGENTS.md` dosyalarına kullanıcıdan açık onay alınmadan dokunulmaz)*.
3. **Cache TTL Koruması:** Son komuttan bu yana `>45 dakika` geçmişse `hub_project(action="status")` ajana `"CACHE_TTL_EXPIRED: Resume yerine .agent-hub/tasks.md üzerinden temiz oturum öner"` sinyali döner.

### 4.4 Hook Adaptörleri (`adapters/`) — Audit Bulgularının Mekanik Çözümü
1. **Codex (`codex-pre-cmd.mjs` + `guard-rules.mjs`):**
   - Mevcut yerel dosyaları (`C:\Users\Mali\.codex\hooks\codex-pre-cmd.mjs` ve `C:\Users\Mali\.codex\hooks\guard-rules.mjs`) salt-okunur inceleyip kurallarını koruyarak `adapters/codex/` altında genişletir.
   - Her çağrıyı (`allow` ve `deny` dahil) `~/.agent-hub/logs/hooks.jsonl` dosyasına yazar (`0 kayıt` sorunu çözülür).
   - `extractCommand` hem `tool_input.command`/`cmd` hem de `unified_exec` interaktif `write_stdin` (`chars`) alanını okur.
   - Yeni engeller: (a) Satır sınırı (`Select-Object -First` / `-TotalCount` / `-Tail`) olmayan tekil `Get-Content`/`cat`/`type` (>16KB dosyalarda), (b) `-m` veya `Select-Object -First` sınırı olmayan ham `rg`, (c) `curl`/`Invoke-WebRequest` ile medya/stream (`.ts`, `.mp4`, `.ogg`, `.png`) çıktısını doğrudan stdout'a basmak.
2. **Antigravity (`token_guard.py` şablonu):**
   - Resmi şema referansı: `C:\Users\Mali\.gemini\antigravity\builtin\skills\agy-customizations\docs\hooks.md` *(Not: `C:\Users\Mali\.gemini\config\hooks\token_guard.py` sistem koruması nedeniyle ajan okumasına kapalıdır; okumayı denemeden doğrudan resmi kontrata göre `adapters/antigravity/token_guard.py` içinde üret)*.
   - Antigravity'nin katı **protojson camelCase** şemasına uyar: `stdin`'den `toolCall.name` ve `toolCall.args` (`CommandLine`, `Path`, `StartLine`, `EndLine`) okur.
   - `stdout`'a yabancı key basmaz (`fail-open` hatasını önler). Satır aralığı verilmeyen büyük `read_file` çağrılarında `deny` verip retry yakmak yerine `{"decision": "allow", "overwrite": {"StartLine": 1, "EndLine": <vites_tavanı>}}` döner.

### 4.5 Gelecekteki Decision Model İçin Veri Kaydı (`telemetry.jsonl`)
Her `hub_*` ve hook çağrısı `~/.agent-hub/logs/telemetry.jsonl` içine şu şemayla satır ekler:
`{"ts", "project_tier", "tool", "raw_chars", "returned_chars", "saved_chars", "model_hint", "cache_hit"}`. Bu veri Faz 2'de küçük karar/routing modelini eğitmek için kullanılacaktır.

---

## 5. Neon İçin Paralel Sub-Agent İş Paketleri (Çakışmasız Uygulama Sırası)

1. **Faz 0 — Ana Ajan (Neon, Sıralı):**
   - `.gitignore` ve `pyproject.toml` oluştur; `_references/` içine `rtk-ai/rtk`, `ooples/token-optimizer-mcp`, `ojuschugh1/sqz`, `Graphify-Labs/graphify` repolarını `--depth 1` ile çek.
   - Ortak veri tiplerini `src/agent_hub/config.py` içinde sabitle.
2. **Faz 1 — 4 Paralel Sub-Agent (İzole Dosya Sahipliği):**
   - **Worker 1 (`cache_read.py` + `raw_store.py`):** `_references/token-optimizer-mcp` ve `_references/sqz` incelenerek Windows path-normalized SHA-256 cache, diff üretimi, vites tavanı kırpma ve `hub_raw` geri okuma modülü.
   - **Worker 2 (`exec_filter.py`):** `_references/rtk` incelenerek `rtk` binary köprüsü + fallback deterministik log/`rg` sıkıştırıcı + binary stdout engeli.
   - **Worker 3 (`project_graph.py` + `telemetry.py`):** `.agent-hub/` iskelet kurucu (`hub init`), `_references/graphify` CLI sorgu sarmalayıcısı, 45 dk TTL kontrolü ve `hooks.jsonl` / `telemetry.jsonl` yazıcısı.
   - **Worker 4 (`adapters/codex/*` + `adapters/antigravity/*`):** Mevcut `~/.codex/hooks/` kurallarını bozmadan genişleten yeni `codex-pre-cmd.mjs`/`guard-rules.mjs` ve Antigravity protojson `overwrite` uyumlu `token_guard.py` şablonları *(global dizinlere doğrudan yazma; `adapters/` altında üret ve `hub doctor` ile kurulum/diff komutu sun)*.
3. **Faz 2 — Ana Ajan (Entegrasyon + Gerçek E2E Doğrulama):**
   - `server.py` (5 sabit MCP aracı) ve `cli.py` (`hub init`, `hub stats`, `hub doctor`) birleştirmesini yap.
   - **Zorunlu E2E Kabul Testleri (`tests/test_e2e.py` — sadece mock ile teslim yasak):**
     1. Gerçek MCP stdio üzerinden bir dosyayı önce `sub\sample.py`, sonra `sub/sample.py` yoluyla oku; 2. çağrının `<120` karakterlik `CACHE_HIT` döndüğünü doğrula.
     2. Dosyada 1 satır değiştirip tekrar `hub_read` çağır; tüm dosya yerine yalnızca unified `diff` döndüğünü doğrula.
     3. 1.500 satırlık test çıktısını `hub_exec` üzerinden geçir; vites tavanında kırpıldığını ve dönen `ref_id` ile `hub_raw` çağrıldığında hedef satırların eksiksiz geldiğini doğrula.
     4. `adapters/codex/codex-pre-cmd.mjs` ve `adapters/antigravity/token_guard.py` dosyalarına gerçek subprocess `stdin` JSON'ları gönder; `hooks.jsonl` kaydının oluştuğunu, Codex'te limitsiz büyük okumanın `deny` döndüğünü, Antigravity'de limitsiz `read_file`'ın geçerli protojson `overwrite` döndüğünü doğrula.
