# jsonl-qc

**Büyük JSONL veri setleri için şema ve kalite doğrulayıcı. Streaming, sabit bellek, CI dostu.**

[![CI](https://github.com/farukbagci/jsonl-qc/actions/workflows/ci.yml/badge.svg)](https://github.com/farukbagci/jsonl-qc/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![License MIT](https://img.shields.io/badge/license-MIT-green)

🇬🇧 [English README](README.md)

Gigabaytlarca `.jsonl` dosyasını ve bir şema tanımını ver. Verinin teslim edilebilir olup
olmadığını söyler — değilse sıfırdan farklı kodla çıkar, yani doğrudan bir pipeline kapısı olarak
kullanılabilir.

100K–3M kayıt aralığındaki hasatları doğrularken yazıldı. O ölçekte pahalı hatalar çökme değil,
**sessiz** olanlar: hep aynı değeri taşıyan bir alan, anlaşılan boş işareti yerine `"N/A"` yazan
bir parser, kimsenin saymadığı 400 tekrarlı kayıt.

---

## İlk çalıştırma: 30 saniye, konfigürasyon yok

Başlamak için şema yazmak zorunda değilsin. `--infer-schema` ile dosyayı göster; ilk 1.000 kaydı
okuyup şemayı senin yerine yazar:

```bash
python jsonl_qc.py --infer-schema --input veri.jsonl --schema-out schema.json
```

Alan listesini ve sırasını, tipleri, dosyanın hangi boş-veri konvansiyonunu kullandığını
(`"0"` / `""` / `null` / `"N/A"` …), tüm değerleri tek bir formata uyan alanların formatını, hangi
alanların identifier göründüğünü ve hangilerinin şüpheli derecede az çeşitlilik taşıdığını çıkarır.

Çıktı, `--schema`'nın olduğu gibi kabul ettiği geçerli bir JSON. Açıklamalar comment olarak değil
`_notes` dizisinde duruyor; çünkü kullanmadan önce comment'lerini temizlemen gereken bir şema,
başlangıç şeması sayılmaz. Depodaki fixture üzerinde çalıştırıp gerçek çıktıyı görebilirsin:

```bash
python jsonl_qc.py --infer-schema --input tests/fixtures/infer_sample.jsonl
```

`_notes` neye nasıl karar verdiğini anlatıyor (uzun satırlar burada genişliğe göre sarıldı):

```text
Sampled 12 record(s) from 1 file(s).
empty_value detected as "0": 10 cell(s) across 3 field(s) hold it.
Every sampled record used the same key order. Set enforce_order to true if your consumer depends on it.
Observed fill rate and distinct values per field in the sample:
  record_id                 100.0% fill, 12 distinct
  title                     100.0% fill, 12 distinct
  language                  100.0% fill, 3 distinct
  year                      100.0% fill, 5 distinct
  isbn                       75.0% fill, 9 distinct
  issn                       66.7% fill, 3 distinct
  pages                      75.0% fill, 8 distinct
  open_access               100.0% fill, 2 distinct
  source_url                100.0% fill, 12 distinct
  updated_at                100.0% fill, 12 distinct
unique candidates (record_id, title, source_url, updated_at) had no repeated value in the sample.
  Confirm they are real identifiers before enforcing - a small sample rarely repeats.
uniform_warn candidates are low-cardinality fields. The check only fires when a field collapses
  to a single value across the whole file:
  language                 deu, eng, tur
  year                     2018, 2019, 2020, 2021, 2022
  issn                     0317-8471, 1050-124X, 2049-3630
  open_access              0, 1
min_fill is left empty. Pick thresholds from the fill rates above, a few points below what you
  actually observed.
```

dosyanın geri kalanı da şemanın kendisi:

```json
{
  "fields": ["record_id", "title", "language", "year", "isbn", "issn",
             "pages", "open_access", "source_url", "updated_at"],
  "enforce_order": false,
  "allow_extra_fields": true,
  "empty_value": "0",
  "types": {
    "record_id": "str", "title": "str", "language": "str", "year": "str",
    "isbn": "str", "issn": "str", "pages": "str", "open_access": "int",
    "source_url": "str", "updated_at": "str"
  },
  "formats": {
    "record_id": "uuid",
    "language": "lang_code",
    "year": "year",
    "isbn": "isbn",
    "issn": "issn",
    "pages": "non_negative_int_string",
    "source_url": "url",
    "updated_at": "iso_datetime"
  },
  "unique": ["record_id", "title", "source_url", "updated_at"],
  "uniform_warn": ["language", "year", "issn", "open_access"],
  "min_fill": {}
}
```

Çıkarım bir öneridir, şartname değil; çıktı bunu üç ayrı yerde söylüyor. On iki kayıtta hiçbir
değer tekrar etmediği için `title` ve `updated_at` alanlarını da `unique` adayı olarak sundu —
identifier'ları doğrulamanı isteyen not tam olarak bunun için var. Notları oku, katılmadığın
satırları sil, sonra asıl işi çalıştır:

```bash
python jsonl_qc.py --input sample.jsonl --schema schema.example.json --report QC_REPORT.md
```

```
  [warning ] html_tag:title: 1
  [warning ] format_invalid:year: 1
  [CRITICAL] fields_identical:source_url=pdf_url: 1
  [CRITICAL] type_mismatch:open_access: 1
  [CRITICAL] duplicate:source_url: 1
[FAIL] sample.jsonl -> QC_REPORT.md  (5 records)
```

İstediğin işi yapmayacak bir şema, tek bir kayıt okunmadan reddedilir: yanlış yazılmış bir format
veya tip adı, `patterns` içinde derlenmeyen bir regex ve bozuk bir `must_differ` çifti, geçerli
adların listesiyle birlikte 2 koduyla çıkar. Kontrolleri sessizce çalışmayı bırakan bir
doğrulayıcı, hiç doğrulayıcı olmamasından kötüdür.

---

## Bu araç neden var

Sadece tip ve format kontrol eden bir doğrulayıcı, gürültülü hataları yakalar. Gürültülü hata
ucuzdur: bir şey çöker, düzeltirsin, bir saat kaybedersin. Pahalı olanlar **dosyanın sağlam
göründüğü** hatalar. Hiçbir şey çökmez, bütün tipler doğrudur, kayıt sayısı makul görünür, veri
yanlıştır. Aşağı akışta hiçbir şey bunu işaretlemez, çünkü işaretlenecek bir şey yoktur.

Bunlardan üçü ve her birinin karşılığı olan kontrol:

**1. Parser, veriyi değil varsayılanı yazdı.** Bir alan 800.000 kayıt boyunca tek bir farklı değer
taşıyor. Gerçek kaynaklar çeşitlilik gösterir; göstermeyen alan genelde aradığını hiç bulamamış ve
fallback yazmış bir extractor'dır. → `uniform_warn`

**2. Site değişti, bir selector eşleşmeyi bıraktı.** Dün `authors` %98 doluydu, bugün %11. Diğer
bütün kontroller hâlâ geçiyor. Dosya doğrulanıyor. Teslim ediliyor. → `--baseline`

**3. Geçici bir sayfa, verinin sonu sanıldı.** Bu varsayımsal değil: geçici olarak boş dönen bir
yanıtı crawler "sonuç kalmadı" diye yorumladı, çalışma temiz bitti ve o veri setinin %27'si sessizce
eksik kaldı. Yazılabilen her kayıt geçerliydi, yani kayıt bazlı bütün kontroller geçti. Kayıt sayısı
kimseye yanlış görünmedi, çünkü kaç olması gerektiğini kimse bilmiyordu. → `--baseline` kayıt
sayısını bir önceki çalıştırmayla karşılaştırır, `min_records` mutlak bir taban koyar ve boş bir
sonuç kümesi her zaman FAIL'dir

Bu araçtaki her şey "dosya parse ediliyor" ile "dosya doğru" arasındaki boşluğa nişan alıyor.

---

## Ekmeğini veren kontrol

> **Uniform field uyarısı** — bir alan tüm dosyada tek bir farklı değer taşıyorsa, bu genelde
> parser'ın sabit bir varsayılan yazdığı anlamına gelir, kaynağın gerçekten verdiği veri değil.

```markdown
## ⚠️ Uniform field warning

These fields carry exactly one distinct value across the whole file. Real sources
usually vary — check whether the parser is writing a hardcoded default instead of
the value the source actually provided.

- **language** — all 812,443 non-empty records have `en`
- **doc_type** — all 812,443 non-empty records have `Article`
```

Kontrol bellek açısından sabit: farklı değer toplamayı ikide durduruyor.

---

## Regresyon tespiti: `--baseline`

Her çalıştırmadan bir summary kaydet, sonraki çalıştırmayı ona karşı karşılaştır:

```bash
python jsonl_qc.py --input veri.jsonl --schema schema.json --json-out summary.json
# ... sonraki hasat ...
python jsonl_qc.py --input veri.jsonl --schema schema.json \
  --json-out summary.json --baseline previous_summary.json
```

İki şey karşılaştırılır, ikisi de `--drift-threshold` (varsayılan 5) ile yönetilir.

**Doluluk oranları.** Baseline'a göre beş puandan fazla seyrek dolan her alan raporlanır ve
çalışmayı FAIL yapar:

```markdown
## Fill-rate drift vs baseline

| Field | Baseline | Now | Change |
|---|---:|---:|---:|
| authors | 100.0% | 10.0% | -90.0 pp |
```

Tamamen kaybolan bir alan %0 sayılır — zaten yakalanması gereken durum tam olarak budur.

**Kayıt sayısı.** Bir öncekinden yüzde beşten fazla küçük dönen her çalışma raporlanır ve FAIL
olur:

```markdown
## Record count vs baseline

| Baseline | Now | Change |
|---:|---:|---:|
| 812,443 | 593,083 | -27.0% |
```

Yukarıdaki 3 numaralı hata tam olarak budur ve kayıt bazlı hiçbir kontrol onu göremez, çünkü
yazılan her şey geçerlidir. Karşılaştıracak önceki bir çalıştırman yoksa şemadaki `min_records`
(veya `--min-records N`) mutlak bir taban koyar. Sıfır kayıt üreten bir çalışma, ikisi de olmasa
bile her zaman FAIL'dir.

Bir dosyanın düzgün olup olmadığını söyleyen **doğrulayıcı** ile ayağının altındaki zeminin değişip
değişmediğini söyleyen **monitor** arasındaki fark bu.

---

## Rapor

Markdown raporu bulguları **örnek satır numaralarıyla** veriyor — grep'lemek yerine doğrudan
sorunlu kayda gidiyorsun:

```markdown
# QC Report

- **File:** `sample.jsonl`
- **Records:** 5
- **Result:** **FAIL**

## Findings

| Severity | Check | Count | Example lines |
|---|---|---:|---|
| warning | `html_tag:title` | 1 | 3 |
| warning | `format_invalid:year` | 1 | 4 |
| CRITICAL | `fields_identical:source_url=pdf_url` | 1 | 4 |
| CRITICAL | `type_mismatch:open_access` | 1 | 5 |
| CRITICAL | `duplicate:source_url` | 1 | 5 |

## Fill rates

| Field | Non-empty | % |
|---|---:|---:|
| title | 5 | 100.0% |
| authors | 4 | 80.0% |
| doi | 1 | 20.0% |
```

Makine tarafından okunabilir sürüm için `--json-out summary.json` ekle — bir sonraki çalıştırmada
`--baseline`'ın okuduğu dosya da bu.

---

## Parçalı (sharded) hasatlar

Büyük bir hasat genelde parça parça yazılır. Hepsini birden ver; tek bir veri seti gibi doğrulanır.
Tekrar tespitinin anlamlı olmasının tek yolu da bu: tekrar eden kayıt genelde tek bir shard'ın
içinde değildir, shard 7'nin yazdığı ve restart sonrası shard 12'nin bir daha yazdığı kayıttır.

```bash
python jsonl_qc.py --input "output/shard-*.jsonl" --schema schema.json
python jsonl_qc.py --input part-a.jsonl --input part-b.jsonl --schema schema.json
```

Örnek satır numaraları `dosya:satır` biçimine döner ve rapora dosya bazlı bir döküm eklenir:

```markdown
## Files

| File | Records |
|---|---:|
| `sample.jsonl` | 5 |
| `sample.shard2.jsonl` | 3 |

## Findings

| Severity | Check | Count | Example lines |
|---|---|---:|---|
| CRITICAL | `duplicate:source_url` | 2 | sample.jsonl:5, sample.shard2.jsonl:1 |
| warning | `html_entity:title` | 1 | sample.shard2.jsonl:2 |
```

---

## Şema

Tek bir JSON dosyası. Her şey isteğe bağlı — `--infer-schema`'nın verdiğiyle başla, ihtiyaç
oldukça kontrol ekle.

```json
{
  "fields": ["title", "year", "open_access", "source_url", "pdf_url"],
  "enforce_order": true,
  "allow_extra_fields": false,
  "empty_value": "0",

  "types":          { "open_access": "int", "title": "str" },
  "allowed_values": { "open_access": [0, 1] },
  "formats":        { "year": "year", "source_url": "url", "isbn": "isbn" },
  "patterns":       { "internal_id": "^ID-[0-9]{8}$" },

  "unique":       ["source_url"],
  "must_differ":  [["source_url", "pdf_url"]],
  "uniform_warn": ["language", "doc_type", "publisher"],

  "no_html": true,
  "trailing_punctuation": true,

  "min_fill": { "title": 99.0, "source_url": 100.0 },
  "min_records": 50000
}
```

| Anahtar | Ne kontrol eder |
|---|---|
| `fields` | zorunlu alan kümesi |
| `enforce_order` | anahtar sırası şemayla aynı mı (bazı tüketiciler buna bakıyor) |
| `allow_extra_fields` | beklenmeyen anahtarları reddet |
| `empty_value` | eksik veri konvansiyonun (`"0"`, `""`, `null` …) — doluluk oranı buna göre |
| `types` | `str` / `int` / `float` / `bool` / `list` / `dict`. `int`, `True`'yu reddeder — Python'da `bool`, `int`'ten türüyor ve bu hata çok kolay üretime kaçıyor |
| `allowed_values` | kapalı değer listeleri |
| `formats` | hazır format doğrulayıcıları, aşağıda listeli |
| `patterns` | alan başına kendi regex'in |
| `unique` | tekrar tespiti, çalışmadaki bütün dosyalar boyunca |
| `must_differ` | asla birbirine eşit olmaması gereken iki alan (klasik scraper hatası: `pdf_url` yanlışlıkla `source_url`'e eşit) |
| `uniform_warn` | yukarıdaki tek-değer uyarısı |
| `uniform_min_records` | uniform uyarısının tetiklenmesi için gereken minimum dolu kayıt sayısı (varsayılan 50) |
| `no_html` | string alanlarda kalan HTML tag ve entity'ler |
| `trailing_punctuation` | `"Smith, John ."` → işaretlenir. `"Smith, John."` → korunur: bitişik noktalama bilinçli, boşluklu noktalama katalog artığı |
| `double_space` | çökmüş boşluk artıkları (varsayılan kapalı) |
| `min_fill` | alan başına minimum doluluk yüzdesi; altına düşerse çalışma FAIL |
| `min_records` | bütün çalışma için mutlak kayıt sayısı tabanı (varsayılan 0 — kapalı). Sıfır kayıt bundan bağımsız olarak her zaman FAIL |

`formats` veya `types` içinde yanlış yazılmış bir ad, derlenmeyen bir `patterns` regex'i veya çift
olmayan bir `must_differ` girdisi; hepsi yükleme anında, geçerli adları listeleyen bir mesajla ve 2
koduyla düşer. Hiçbiri bir kontrolü sessizce devre dışı bırakamaz.

### Hazır formatlar

| Ad | Kabul ettiği |
|---|---|
| `year` | dört rakam |
| `url` | `http://` veya `https://` |
| `email` | `local@domain.tld` |
| `iso_date` | `2024-01-04` |
| `iso_datetime` | `2024-01-04T09:15:00Z`, `2024-01-04 09:15`, `…+03:00`, opsiyonel salise |
| `digits` | sadece rakam, baştaki sıfırlar serbest — sıfır dolgulu katalog id'leri |
| `non_negative_int_string` | işaretsiz ve baştan sıfırsız, 0 veya pozitif tam sayı (`"0"`, `"412"`; `"007"` ve `"-1"` değil) |
| `doi` | `10.` + registrant + `/` + suffix |
| `isbn` | ISBN-10 veya ISBN-13, **kontrol hanesi dahil**; tire ve boşluk sadece gruplama sayılır |
| `issn` | `1050-124X` |
| `uuid` | 8-4-4-4-12 hex |
| `lang_code` | iki veya üç harf (`en`, `eng`, `tur`) |

ISBN'de kontrol hanesi işin bütün özü: yanlış yazılmış bir ISBN de tıpatıp ISBN gibi görünür,
onu yalnızca checksum yakalar. `9780306406157` geçer, `9780306406158` geçmez.

---

## Komut satırı

| Flag | Etkisi |
|---|---|
| `--input PATH` | girdi `.jsonl`. Tekrarlanabilir ve glob kabul eder (`"shard-*.jsonl"`). Bütün girdiler tek bir veri seti gibi doğrulanır |
| `--schema PATH` | şema JSON. Verilmezse yalnızca yapısal ve JSON düzeyi kontroller çalışır |
| `--report PATH` | Markdown rapor (varsayılan `QC_REPORT.md`) |
| `--json-out PATH` | makine tarafından okunabilir summary; bir sonraki çalıştırmanın `--baseline` girdisi de bu |
| `--infer-schema` | dosyanın başından bir başlangıç şeması yazıp çıkar |
| `--infer-sample N` | çıkarım için örneklenecek kayıt sayısı (varsayılan 1000) |
| `--schema-out PATH` | `--infer-schema` çıktısının yazılacağı yer; varsayılan stdout |
| `--baseline SUMMARY.json` | önceki bir `--json-out` summary'si; doluluk oranı ve kayıt sayısı düşüşlerini işaretler |
| `--drift-threshold PP` | drift hassasiyeti (varsayılan 5): doluluk oranında puan, kayıt sayısında yüzde |
| `--min-records N` | çalışma N kayıttan az üretirse FAIL; şemadaki `min_records` değerini ezer |
| `--max-errors N` | N bulguya ulaşınca okumayı bırak. Kontrol kayıt başına yapıldığı için son sayı, o kaydın bulguları kadar aşabilir |
| `--strict` | bütün uyarıları critical say |
| `--progress` | her 100.000 kayıtta stderr'e kayıt/sn ile bir ilerleme satırı yaz |
| `--sample-errors N` | kontrol başına tutulacak örnek satır numarası sayısı (varsayılan 3) |
| `--quiet` | sadece son verdict satırını yaz |
| `--version` | sürümü yazıp çık |

Çıkış kodları: **0** geçti, **1** kaldı, **2** hatalı kullanım, okunamayan girdi veya geçersiz şema.

Bulgular stdout'a, ilerleme stderr'e gider; yani `--progress` pipe'lanan verdict'i hiç kirletmez.

---

## Önem derecesi

**CRITICAL** çalışmayı düşürür: `invalid_json`, `bad_encoding`, `field_missing`, `field_extra`,
`field_order`, `type_mismatch`, `value_not_allowed`, `duplicate`, `fields_identical`,
`fill_below_minimum`, `fill_rate_drop`, `no_records`, `too_few_records`, `record_count_drop`.

**Uyarılar** raporlanır ama düşürmez: format ve pattern uyumsuzlukları, HTML kalıntısı, sondaki
noktalama, çift boşluk, uniform alanlar.

Ayrım bilinçli: yapısal sorunlar dosyanın teslim edilemez olduğu anlamına gelir, kalite sorunları
bir insanın bakması gerektiği anlamına gelir. Sert bir kapı istediğinde `--strict` bu ayrımı
kaldırır.

---

## Büyük dosyalar

Kayıtlar satır satır stream ediliyor ve kayıt başına hiçbir şey birikmiyor; yani tepe bellek
kullanımı dosya boyutuna bağlı değil. `test_peak_memory_does_not_grow_with_record_count` bu
özelliği doğrudan `tracemalloc` ile doğruluyor: on katı kayıt, tepe belleğin iki katına mal
olmamalı. Tek istisna bilinçli — `unique` listesindeki her alan gördüğü değerlerin bir set'ini
tutuyor, kesin tekrar tespitinin bedeli bu, ve onu da
`test_unique_is_the_one_check_that_is_allowed_to_grow` sabitliyor. İhtiyacın yoksa alanı listeye
koyma.

Milyonlarca kayıt ölçeğinde önemli üç şey daha:

- Satırlar byte olarak okunup tek tek decode ediliyor. Üç milyonuncu satırdaki decode edilemeyen
  tek bir byte, bütün çalışmayı iptal etmek yerine o satır için tek bir `bad_encoding` bulgusu
  olarak raporlanıyor.
- `--max-errors 50`, umutsuz bir dosyadan aynı sonuca varmak için 40 GB okumak yerine saniyeler
  içinde çıkmanı sağlıyor. Rapor çalışmanın kısmi olduğunu yazıyor ve veri seti geneline bakan
  kontroller (doluluk oranları, drift, kayıt sayısı) bir önekten hesaplanmak yerine atlanıyor —
  kısmi bir okuma, uydurma bir drift alarmı üretmemeli.
- Şema, ilk satır okunmadan önce doğrulanıyor; yani bir yazım hatası tam bir geçiş yerine bir
  saniyeye mal oluyor.

---

## Kurulum

Standart kütüphane dışında bağımlılık yok. Python 3.9+.

```bash
git clone https://github.com/farukbagci/jsonl-qc
cd jsonl-qc
python jsonl_qc.py --input sample.jsonl --schema schema.example.json
```

Depodaki `sample.jsonl` bilerek kirli; o komut 1 ile çıkar ve başarısız bir raporun neye
benzediğini gösterir.

Testler:

```bash
python -m pytest tests/ -q     # 173 passed
```

## CI'da kullanım

```yaml
- name: Validate dataset
  run: |
    python jsonl_qc.py \
      --input "output/shard-*.jsonl" \
      --schema schema.json \
      --json-out summary.json \
      --baseline baselines/last_good.json \
      --quiet
```

Sıfırdan farklı çıkış kodu işi düşürür. `summary.json`'ı artifact olarak sakla; bir çalışma kabul
edildiğinde onu `baselines/last_good.json` yap — bütün regresyon kurulumu bundan ibaret.

Bu deponun kendi CI'ı testleri Python 3.9, 3.11 ve 3.12 üzerinde çalıştırıyor, ardından bilerek
kirli bırakılan `sample.jsonl`'in hâlâ FAIL verdiğini doğruluyor. Bir hatayı hâlâ yakalayabildiğini
kontrol etmeyen bir QC aracının CI'ı, yanlış şeyi kontrol ediyordur.

---

## Kapsam ve amaç

Bu araç, zaten elinde olan ve toplamaya hakkın olan veriyi doğrulamak için. Yerel dosya okur.
Hiçbir network isteği yapmaz, credential veya cookie işlemez, veriyi elde etme işiyle ilgisi
yoktur — o kısım robots.txt, site şartları, lisanslar ve ilgili mevzuat dahil senin sorumluluğun.

---

## İlgili araçlar

Tek bir pipeline için yazılmış beş repo, hâlâ da öyle okunuyor. `anti-bot-field-guide` neyle karşı
karşıya olduğunu söyler, `cloudflare-bypass-toolkit` en sık çıkan cevabı halleder,
`scraper-skeleton` işi yürütür, `proxy-pool` ona adres besler, bu doğrulayıcı da sonucun teslim
edilebilir olup olmadığına karar verir.

| Repo | Ne yapıyor |
|---|---|
| [scraper-skeleton](https://github.com/farukbagci/scraper-skeleton) | Buranın okuduğu JSONL'i üreten orkestrasyon katmanı: sınırlı eşzamanlılık, retry, çökme sonrası resume, sayım mutabakatı |
| [proxy-pool](https://github.com/farukbagci/proxy-pool) | O runner'a adres besler, banlananı hata türüne göre cooldown ile kenara alır |
| [anti-bot-field-guide](https://github.com/farukbagci/anti-bot-field-guide) | Tek satır bypass kodu yazmadan önce seni hangi anti-bot ürününün engellediğini teşhis et |
| [cloudflare-bypass-toolkit](https://github.com/farukbagci/cloudflare-bypass-toolkit) | Cevap Cloudflare çıktıysa: challenge'ı gerçek bir tarayıcıyla bir kere geç, sonra tarayıcısız devam et |

---

## Katkı

Katkılar açık, [CONTRIBUTING.md](CONTRIBUTING.md).

## Lisans

MIT — [LICENSE](LICENSE) dosyasına bak.
