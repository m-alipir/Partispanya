# Partispanya (`agent-hub`) — Tam Kapsamlı Sistem Mimari ve Uygulama Dokümanı

> **Vizyon:** Codex, Antigravity ve Qwen/OpenCode gibi tüm kodlama ajanlarını **tek bir çatı altında** toplayan; gereksiz token kanamalarını kesen, görevleri doğru boyuttaki modele/alt ajana yönlendiren, her projede mimari/görev düzenini otomatik kuran ve görsel bir kontrol panelinden yönetilen **uçtan uca yerel sistem**.

---

## 0. Mevcut Durum ve Çalışma Prensibi (Yarım Bırakma Yasağı)

- **Şu an repoda ne var:** Faz 1 veri gümrüğü çekirdeği (`src/agent_hub/` altındaki temel 5 MCP aracı, path-normalized read/diff cache, çıktı kırpıcı, `raw_store` ve `adapters/` şablonları) zaten yazıldı ve ilk testleri geçti. **Çalışan çekirdeği silip baştan yazma; doğrudan üstüne inşa et.**
- **Teslim Kriteri:** Sadece bir alt modül yazıp durmak yok. Aşağıdaki **5 katmanın tamamı** (Veri Gümrüğü + Eğitilebilir Karar/Yönlendirme Motoru + Proje/Graphify/Skill Hafızası + Güvenli Canlı Kurulum/Sync + Görsel Kontrol Paneli) çalışır halde birleşmeden ve uçtan uca gerçek testlerle doğrulanmadan sistem bitmiş sayılmaz.
- **Paralel Çalışma:** Birbirinden bağımsız katmanları paralel sub-agent'lara bölerek geliştir; dosya çakışmasını önlemek için her alt ajana net modül sorumluluğu ver.

---

## 1. Açık Kaynak ve Dış Sistemlerden Alınacaklar (Tekerleği Yeniden İcat Etme)

`_references/` klasöründeki (ve gerektiğinde eklenecek) açık kaynak projelerin çalışan mantığını kullanmak zorunludur; sıfırdan zayıf kopyalar uydurma:

- **Çıktı Sıkıştırma (`rtk-ai/rtk`):** Küçük çıktılara dokunma; dev `git`, test, build ve `rg` çıktılarını sıkıştır. Ajan eksik detay ararsa ham veriye (`hub_raw` / bypass) ulaşabilsin, kör kalmasın.
- **Tekrar Okuma & Diff (`ooples/token-optimizer-mcp` & `ojuschugh1/sqz`):** Windows yol farklarını (`\` vs `/`) tekilleştir. Değişmeyen dosyayı tekrar yükleme (~15 token referans dön); değişen dosyada tüm metin yerine sadece `diff` ver.
- **Kod Bağlantı Haritası (`Graphify-Labs/graphify`):** Sıfırdan AST parser yazma; yerel `graphify` (`graph.json` ve `GRAPH_REPORT.md`) çıktısını bağla ki ajanlar sebep-sonuç ve bağımlılık bulmak için tüm projeyi baştan okumasın.
- **Gizli Menü / Lazy Loading (`CefBoud/dynamiccontextloading`):** Ajana baştan onlarca araç ve skill şeması yükleyip daha ilk mesajda 30K–50K token yakma. Çekirdek menüyü dar ve sabit tut; detay araçları ve yerel skill'leri (`C:\Users\Mali\Documents\agent-skills\skills` vb.) yalnızca görev gerektirdiğinde çağır.
- **Gürültü Budama & Karar Sınıflandırma (`riceharvest/ctxprune` & `RouteLLM` mantığı):** Deterministik kuralların yetmediği dev yapılandırılmamış çıktılarda ve model/görev yönlendirmesinde hafif yerel sınıflandırma/budama mantığını kullan.

---

## 2. Tamamlanacak Sistem Katmanları (Nasıl Çalışmalı?)

### Katman A — Eğitilebilir Karar Modeli (Decision Model) ve Model/Sub-Agent Yönlendirici
Kullanıcının en büyük 3 operasyonel sorununu (*"ben demedim diye ana model işe kendi dalıyor"*, *"basit araştırmaya bile en pahalı modeli verip token yakıyor"*, *"sistem tutarsız davranıyor"*) çözen yerel karar katmanı:
1. **Nasıl Çalışacak:** Görev metnine, hedef dosya/klasör kapsamına ve geçmiş metriklere bakıp **milisaniyeler içinde yüzdelik olasılık (`0–100%`)** üreten yerel bir karar motoru kur:
   - **Alt Ajan (Delegasyon) Skoru:** Görev çok adımlı veya geniş tarama gerektiriyorsa (`%75+`), kullanıcı prompt'ta açıkça "sub-agent kullan" yazmayı unutsa bile ana modelin tek başına dalmasını engelleyip otomatik temiz zarflı (stateless handoff) alt görev planına yönlendir.
   - **Model Seviyesi (Tier) Kilidi:** Görev tipine göre model tavanını kilitle:
     - *Operasyonel / Angarya* (sunucu başlatma, log bakma, meta restore, dosya arama, handoff özeti yazma) -> Ağır/pahalı modelleri (`sol`, `terra`, `astra` vb.) **kesin engelle**; shell, yerel LLM veya en hafif `flash`/`luna` katmanına zorla.
     - *Standart Geliştirme* -> Orta seviye kodlama modeli.
     - *Kritik Mimari / Karmaşık Hata* -> Yalnızca yüksek zorluk yüzdesinde veya açık kullanıcı onayında büyük modele izin ver.
2. **Eğitilebilir Yapı (`hub train`):**
   - İlk günden çalışması için hafif özellik tabanlı / hazır yerel sınıflandırıcıyla başla (soğuk başlangıçta çökmesin).
   - Yanına **gerçek eğitim hattı (`hub train`)** kur: Makinedeki geçmiş oturum kayıtlarını (`~/.codex/sessions`, `telemetry.jsonl` vb. gerçek tüketim izlerini) okuyup görev-model-token verisi çıkarsın ve kullanıcının kendi çalışma huyuna göre bu küçük karar modelini yerelde dakikalar içinde eğitebilsin / güncelleyebilsin.
3. **Dikkat Edilecekler:** Karar motoru **sıfır API token'ı** harcamalı ve `<30ms` altında yerelde çalışmalı; hangi modeli seçeceğine karar vermek için gidip buluttaki büyük LLM'e soru sorma.

### Katman B — Esnek Proje Vitesi ve Sıfır Tekrarlı Proje/Görev Hafızası
Kullanıcının *"her projede mimariyi, görev takibini ve belgelerin nereye konacağını baştan anlatmak zorunda kalıyorum"* ve *"katı limit yüzünden zırt pırt yeni sohbete geç diyor"* sorunlarının çözümü:
1. **Otomatik Proje Vitesi:** Küçük bir Python betiğinde kemeri sıkı tutarken, büyük bir oyun/motor projesinde (örn. Unity/C# projeleri) okuma ve çıktı limitlerini otomatik genişlet. Ajanı kör edip aynı hatada 5 tur döndürme; sadece kaba patlamaları (100K görsel/binary dump, 60KB `rg`, tam dosya okuma tekrarı) kes.
2. **Standart `.agent-hub/` İskeleti:** Bağlanan her projede mimari özet (`arch.md` — `Graphify` ile beslenen), aktif görev/adım takibi (`tasks.md`), kararlar ve doküman klasörü (`docs/`) tek standart yerde dursun. Ajan her projede nereye bakacağını ve belgeyi nereye kaydedeceğini sormadan bilsin.
3. **Kural Diyeti & Akıllı Oturum Sürekliliği (TTL Koruması):**
   - 40–50KB'lık dev `CLAUDE.md` gibi dosyaları her alt ajana tekrar tekrar okutma; detayları `.agent-hub/docs/` altına arşivleyip kökte <80 satırlık sabit indeks bırak.
   - Sabit adım sayısında (örn. 25. adımda) zorla "yeni sohbete geç" diyerek kullanıcıyı bölme ve 900K token'lık handoff vergisi çıkarma! İçeri çöp girmediği için tek sohbet zaten çok daha uzun dayanacak; yeni oturumu **yalnızca önbellek süresi (cache TTL, örn. >45–60 dk beklemiş oturum)** dolmuşsa öner ki bayat oturumu `resume` edip her adımda 100K+ `cache write` cezası yazmasın.

### Katman C — Güvenli Canlı Bağlantı ve Tek Merkezden Senkronizasyon (`hub sync`)
Sistemin "garajda yatan kod" olarak kalmaması için tüm ajanlara bağlayan kurulum/yönetim katmanı:
1. **Nasıl Çalışacak:** Codex (`~/.codex/config.toml` ve `hooks`), Antigravity (`~/.gemini/config/mcp_config.json` ve `hooks.json`) ve Qwen/OpenCode ayarlarını tek merkezden bağlayan, durumunu kontrol eden ve istendiğinde tek komutla/tuşla eski haline döndüren (`backup` + `apply` + `rollback`) güvenli senkronizasyon motoru kur.
2. **Config Hijyeni:** Codex tarafında 1. adımda 180K+ token yükleyen gereksiz açık pluginleri (kodlama dışı `pdf`, `spreadsheets`, `presentations` vb.) ve varsayılan ağır model seçimini temizleyen "Optimize Kodlama Profili" sun.
3. **Dikkat Edilecekler:**
   - **Asla yedek (`.bak`) almadan** kullanıcının global config dosyalarının üstüne yazma.
   - Mevcut `AGENTS.md` dosyalarında değişiklik gerekiyorsa otomatik ezme; önce kullanıcıya diff/özet gösterip onaylı uygulama akışı sun.
   - Antigravity `hooks/token_guard.py` sistem korumalıysa zorla bypass etmeye çalışma; arayüzden/CLI'dan tek tıkla kopyalanacak hazır çıktıyı ve canlı doğrulama testini ver.

### Katman D — Görsel Kontrol Merkezi (`hub ui` — Tek Çatı Uygulama Ekranı)
Kullanıcının klasör klasör gezip JSON/TOML/hook kurcalamak yerine bütün sistemi tek yerden göreceği ve yöneteceği temiz, hızlı yerel arayüz:
1. **Nasıl Çalışacak:** Ağır ve hantal 500MB Electron paketlerine girmeden, yerel çalışan hafif ve modern bir web/uygulama arayüzü (`hub ui` komutuyla açılan yerel sunucu + temiz modern dashboard) kur.
2. **Ekranda Olması Gereken 4 Ana Bölüm:**
   - **Tasarruf & Kara Delik Analizi (AgentLens Görünümü):** Toplam harcanan vs kurtarılan token, en çok şişen komutlar/dosyalar, hangi hook'un neyi yakaladığı (`hooks.jsonl` canlı akışı) ve yanlış/pahalı model uyarıları.
   - **Projeler & Graphify Haritası:** Kayıtlı projeler, her projenin aktif vitesi (`small` / `medium` / `large` — ekrandan değiştirilebilir), `Graphify` durum/yenileme butonu ve aktif `tasks.md` özeti.
   - **Karar Modeli & Routing Ayarları:** Hangi iş tipine hangi model katmanının gideceği, yüzdelik eşik (threshold) ayarları, karar simülatörü (*"şu prompt'u yazsam hangi modele/alt ajana gider?"* testi) ve tek tuşla **"Geçmiş Verilerle Modeli Eğit"** butonu + eğitim metrikleri.
   - **Ajan Bağlantıları (`Sync & Rollback`):** Codex, Antigravity ve OpenCode bağlantılarının canlı sağlık durumu (aktif/pasif), tek tuşla kurulum/güncelleme, diff önizleme ve tek tuşla yedeğe geri dönme.
3. **Dikkat Edilecekler:** Arayüz kapalıyken arka planda RAM/CPU tüketen hantal servis bırakma. Ajanların hızını düşürmemek için ajanlar doğrudan hızlı MCP/hook katmanıyla konuşsun; arayüz aynı yerel SQLite/`jsonl` veritabanını okuyup ayarları güncellesin.

---

## 3. Kesinlikle Yapılmaması Gerekenler (Kritik Tuzaklar)

1. **API Prompt Cache'i Bozma:** Büyük modellerde (OpenAI, Anthropic, Gemini) sohbetin başındaki sabit kısım %90 indirimli okunur. Her turda sistem kurallarını, araç isimlerini veya eski sohbet mesajlarını dinamik olarak değiştirip bu önbelleği patlatma! Üst kısım çivi gibi sabit kalsın; tüm budama **yeni gelen araç çıktılarında** yapılsın.
2. **Güncellemelerde Patlayacak İç Hacks'lerden Kaçın:** Sohbet geçmişini (encrypted compaction bloklarını vb.) dışarıdan kesip biçmeye kalkma; standart **MCP + resmi Hook kontratları** üzerinden çalış ki araçlara güncelleme geldiğinde sistem çökmesin.
3. **Ajanları Kör Etme:** Her kırpılan çıktıda mutlaka `ref_id` ile tam/hedef satırlara ulaşma kapısı bırak. Çok sıkıp ajanı hatada kısır döngüye sokmak tasarruf değil, iki kat zarardır.

---

## 4. Doğrulama ve Bitirme Ölçütleri (E2E Kanıt Zorunluluğu)

Sadece izole mock testleriyle "bitti" demek yasaktır. Teslimden önce şu 5 gerçek senaryoyu uçtan uca çalıştırıp doğrula:
1. **Veri Gümrüğü:** Gerçek MCP çağrılarıyla Windows ters/düz slash tekrar okumalarının tekilleştiği, diff modunun çalıştığı ve büyük komut çıktılarının kırpılıp `hub_raw` ile geri çekilebildiği.
2. **Karar Modeli & Eğitim:** `hub train` komutunun gerçek örnek/geçmiş oturum verisiyle modeli eğittiği ve karar motorunun basit operasyonel isteklerle ("sunucuyu başlat", "dosyayı bul") ağır mimari istekleri `<30ms` altında doğru yüzdeliklerle ayırdığı.
3. **Proje & Graphify Akışı:** Bir test projesinde `hub init` + `graphify` entegrasyonunun `.agent-hub/` yapısını ve mimari özeti sorunsuz ürettiği, TTL aşımını yakaladığı.
4. **Sync & Backup Güvenliği:** İzole/geçici config dizinleri üzerinde `apply` ve `rollback` işleminin yedek alarak hatasız çalıştığı ve hook'ların gerçekten `hooks.jsonl`'e kayıt düşürdüğü.
5. **Görsel Arayüz (`hub ui`):** Sunucunun gerçekten ayağa kalktığı, API uçlarının ve arayüz ekranlarının canlı telemetri/ayar verisiyle hatasız açıldığı.

---

## 5. Faz 3 (Son Düzlük): Teacher-Student Eğitim Hattı, Kalibrasyon ve Canlıya Alma

Bağımsız E2E denetiminde (`17bd80f` üzerinde) tespit edilen son eksikler giderilecek, **Codex `gpt-6.3-astra` Öğretmen-Öğrenci (Knowledge Distillation) eğitim hattı** hazırlanacak ve sistem yedekli olarak canlıya bağlanacaktır:

1. **Karar Modeli Kalibrasyonu + Teacher-Student Veri Hattı (`decision_router.py`, `trainer.py`, `cli.py`):**
   - *Bulgu:* Seed veriyle 5-fold CV doğruluğu `%68.4`'te kalıyor ve 18 dosyalı çoklu modül mimari görevde `delegation_score = %52` çıktığı için (`%75` eşiği altında) otomatik sub-agent bölme tetiklenmiyor.
   - *Yapılacak A (Model & Skor Geliştirmesi):* Unigram + bigram (iki kelimelik Türkçe/İngilizce kalıplar: `"sunucuyu başlat"`, `"baştan kur"`, `"tüm modüller"`, vb.) özelliklerini destekle. Çok dosyalı/çok adımlı/mimari görevlerde `delegation_score >= %78` üretecek, tekil basit işlerde `< %45` tutacak şekilde hem kural ağırlıklarını hem de öğrenilebilir `should_delegate` sınıflandırıcısını kalibre et.
   - *Yapılacak B (`hub export-prompts` — Sıfır Token'lı Süzücü):* Bir sonraki adımda Codex `gpt-6.3-astra`'nın (ham GB'larca log okuyup kota yakmadan) altın etiketleme yapabilmesi için `C:\Users\Mali\.codex\sessions` altındaki gerçek oturumlardan sistem/kural şablonlarını temizleyip yalnızca benzersiz kullanıcı isteklerini (`max 200` satır, her biri `<=500` kr, toplam `<80 KB`) süzen `hub export-prompts` komutunu ekle ve çalıştırarak `C:\Users\Mali\.agent-hub\models\unlabeled_prompts.jsonl` dosyasını üret. Satır şeması:
     `{"id": "p_001", "prompt": "...", "observed_steps": 12, "observed_files_touched": 3, "project_hint": "..."}`
   - *Yapılacak C (`hub train --gold-file` Desteği + Başlangıç Eğitimi):* `hub train` komutuna `C:\Users\Mali\.agent-hub\models\gold_training.jsonl` (`{"prompt": "...", "category": "operational|standard|architectural", "should_delegate": true|false, "delegation_target_score": 0-100, "weight": 3.0}`) dosyasını yüksek ağırlıkla okuyup eğitme desteği ekle (`hub ui` eğitim butonu da bu dosya varsa otomatik kullansın). Şimdilik başlangıç modelini de eğitip `C:\Users\Mali\.agent-hub\models\decision_model.json` olarak diske kaydet.
2. **Eksik Sync ve TTL Detayları (`sync_manager.py`, `project_graph.py`, `server.py`):**
   - `sync_manager.py` içine `C:\Users\Mali\.codex\hooks.json` matcher kontrolü ve `.bak` yedekli güncellemesini ekle (`write_stdin` ve shell araçlarını kapsayacak şekilde, `rollback` listesine dahil).
   - Her `hub_*` MCP aracı çağrısında ilgili projenin `touch_activity` zaman damgasını otomatik güncelle ki aktif çalışılan oturumda yanlış TTL uyarısı çıkmasın.
3. **Proje Öz-Haritalaması (`hub init` + `graphify`):**
   - `Partispanya` kökünde `hub init` ve `C:\Users\Mali\.local\bin\graphify.exe` çalıştırarak `graphify-out/GRAPH_REPORT.md` ve `.agent-hub/arch.md` çıktılarının gerçekten oluşmasını sağla (`graphify-out/` `.gitignore`'da kalsın, `.agent-hub/` mimari özeti doğrulansın).
4. **Güvenli Canlıya Bağlama (`hub sync` — Gerçek Ortam Aktivasyonu):**
   - **Kesin Kural:** Hiçbir global veya yerel `AGENTS.md` dosyasını otomatik değiştirme! Değiştirilecek her global config dosyasının (`~/.codex/config.toml`, `~/.codex/hooks/*`, `~/.codex/hooks.json`, `~/.gemini/config/mcp_config.json`, varsa `~/.config/opencode/opencode.json`) önce `~/.agent-hub/backups/` altına tam `.bak` yedeğini al ve doğrula.
   - `agent-hub` MCP sunucusunu `Partispanya\.venv\Scripts\python.exe` tam yoluyla Codex, Antigravity ve OpenCode'a bağla; Codex `optimized` profilinde kodlama dışı şişkin pluginleri (`pdf`, `spreadsheets`, `presentations` vb.) kapatıp varsayılan ağır `gpt-6.1-terra` modelini `gpt-6-luna` yap.
   - `C:\Users\Mali\.gemini\config\hooks\token_guard.py` sistem korumalı olduğu için zorla yazma; kullanıcının kendi terminalinde tek satırda çalıştıracağı `Copy-Item` komutunu raporun sonunda hazır ver.
5. **Düşük Token'lı Canlı Doğrulama:**
   - Canlıya aldıktan sonra tek geçişte: (a) `unlabeled_prompts.jsonl` dosyasının kaç gerçek prompt ile üretildiğini ve boyutunu (<80KB), (b) canlı `~/.codex/hooks/codex-pre-cmd.mjs`'ye örnek JSON gönderip `~/.agent-hub/logs/hooks.jsonl` içine gerçek kayıt düştüğünü, (c) kalibre edilmiş modelin 3 farklı görevde (`operasyonel`, `tek dosya`, `çoklu modül mimari`) hem pahalı model kilidini hem `delegation_score >= %75` tetikleyicisini çalıştırdığını, (d) `pytest -q` testlerinin geçtiğini doğrula ve `origin/main`'e push et.

---

## 6. Faz 4 (`/grill-me` Onaylı): 3-Rol Orkestrasyon Kilidi, Git-Mühürlü `STATE.md` ve Sohbet Kota Koruması

Kullanıcıyla yapılan tasarım mülakatında (`/grill-me`) kesinleşen aşağıdaki kurallar sistemin kalıcı çalışma anayasası olarak uygulanacaktır:

### 6.1 Hibrit Durum Defteri (`.agent-hub/state.json` -> `.agent-hub/STATE.md` + `Stop` Hook Git Mührü)
- Serbest metin görev takibi yerine `.agent-hub/state.json` (ve bundan otomatik üretilen <45 satırlık `.agent-hub/STATE.md`) 4 sabit bölümden oluşur:
  1. `locked_decisions`: Projenin bozulmayacak mimari kararları (maks 10 madde).
  2. `active_task`: Şu an işlenen tek görev, hedef dosyalar ve kabul kriteri (artı `retry_count` / tıkanma sayacı).
  3. `next_queue`: Sıradaki net görev listesi.
  4. `auto_checkpoint` (**Sıfır Token `Stop` Hook Mührü**): Ajan güncellemeyi unutsa bile her tur sonunda `Stop` hook otomatik olarak gerçek `git status --short`, `git diff --stat` (son değişen/yarım kalan dosyalar) ve `telemetry.jsonl` içindeki son test/komut sonucunu (`PASS`/`FAIL` + hata özeti) `state.json` ve `STATE.md` içine mühürler.

### 6.2 `SessionStart` Otomatik İlk Saniye Brifingi ve "Akıllı Otomatik Devam"
- Kullanıcı yeni bir sohbet açıp (Codex, Antigravity veya Qwen/OpenCode üzerinde fark etmeksizin) sadece `"Sıradaki görevden devam ettir"` veya `"devam"` yazdığında:
  - `SessionStart` hook'u **yalnızca oturum başında 1 kez** (Prompt Cache bütünlüğünü %100 koruyarak) `.agent-hub/STATE.md` + `.agent-hub/arch.md` kısa özetini enjekte eder.
  - **Akıllı Başlangıç Davranışı:** Önceki oturumdan yarım kalmış değişiklik (`dirty git`) veya kırık son test varsa ajan önce onu tamamlar/onarır; çalışma ağacı temizse onay sormadan doğrudan `active_task` / `next_queue[0]` görevine girer (yalnızca gerçek bir mimari belirsizlik varsa durup tek soru sorar).

### 6.3 Proje ve Platform Bazlı 3-Rol Matrisi (`Orchestrator` / `Expert` / `Worker`)
- Sabit model isimleri yerine her projenin `.agent-hub/manifest.json` dosyasında platform bazlı (`codex`, `antigravity`, `qwen`) değiştirilebilir 3 rol tanımlanır:
  - Varsayılan örnekler -> **Codex:** `orchestrator="gpt-6.3-astra"` (veya proje seçimine göre `"gpt-6.2-sol"`), `expert="gpt-6.2-sol"` / `"gpt-6.1-terra"`, `worker="gpt-6-luna"` | **Antigravity:** `orchestrator="carbon/neon"`, `expert="helium"`, `worker="hydrogen/flash"` | **Qwen:** `orchestrator="qwen-max/plus"`, `expert="qwen-coder"`, `worker="qwen3.8-flash"`.
- **Sert Orkestratör Kilidi (`PreToolUse` Hook & MCP Kuralı):**
  - Ana pencerede `Orchestrator` rolündeki büyük model (`Astra`, `Sol` vb.) çalışırken **doğrudan dosya düzenleme ve ağır terminal/test döngüsü çalıştırması engellenir (`deny`)**! Orkestratör yalnızca `hub_project` / `STATE.md` / `arch.md` okuyup plan kurar, görevleri `state.json` kuyruğuna yazar ve tüm uygulamayı görev bazlı olarak **`Worker` (`Luna` vb.) alt ajanlarına (`fork_context: false`)** yaptırır.
  - Ana pencerede doğrudan `Worker` modeli (`Luna` vb.) seçiliyse, küçük/rutin görevleri alt ajan açmadan doğrudan kendisi yapabilir.
- **Bilirkişi (`Expert`) 2 Kademeli Eskalasyon Kuralı:**
  - `Expert` model her görevde çağrılmaz ve tüm projeyi baştan sona düzenlemez.
  - *Kademe 1 (`retry_count >= 2` veya kritik tekil algoritma/review):* **Salt-okunur teşhis ve nokta atışı danışman** olarak çağrılır; kök nedeni ve çözüm reçetesini çıkarıp `Worker`'a teslim eder.
  - *Kademe 2 (`retry_count >= 5` ağır tıkanma / stall):* Tekrar çağrılabilir ve bu aşamada yalnızca o kilitlenen tek noktayı açacak **dar kapsamlı cerrah müdahalesi** yetkisi alır.

### 6.4 Dinamik Sohbet Yenileme Eşiği ve Çift Taraflı `hub ui` Yönetimi
- **Maraton Sohbet Koruması:** Proje vitesine göre aktif oturum boyutu eşiği (`small: ~45K`, `medium: ~60K`, `large/game: ~80K` token karşılığı oturum boyutu veya `>45 dk` TTL boşluğu) aşıldığında sistem `STATE.md`'yi mühürler ve maraton döngüsünü durdurup yeni sohbete (veya kota dolduysa diğer platforma: Codex <-> Antigravity <-> Qwen) geçmeyi önerir.
- **Çift Taraflı `hub ui` Geliştirmesi:**
  1. **Proje Rol & Görev Editörü:** Her proje için platform bazlı (`Codex` / `Antigravity` / `Qwen`) `Orchestrator`, `Expert`, `Worker` modellerini ve aktif `state.json` görev kuyruğunu görsel olarak düzenleme (değişiklikler anında `.agent-hub/manifest.json` ve `state.json` ile çift yönlü senkronize olur).
  2. **Sohbet & Kota Röntgeni Sekmesi (`hub handoff` dahil):** `~/.codex/sessions` (ve yerel telemetri) üzerinden aktif/son sohbetlerin şişme durumunu, model dağılımını (`Astra` maraton uyarısı dahil) gösterme ve tek tıkla **"Durumu Mühürle (`STATE.md`) & Yeni Sohbete Hazırla"** aksiyonu sunma.
  3. **Canlı Hook Senkronu (`hub sync`):** Yeni `SessionStart` ve `Stop` hook adaptörlerini de yedekli (`.bak` + `rollback`) kurulum kapsamına dahil et ve gerçek subprocess/HTTP E2E testleriyle doğrula.


