# jsonl-qc

**Schema and quality validator for large JSONL datasets. Streaming, constant memory, CI-friendly.**

[![CI](https://github.com/farukbagci/jsonl-qc/actions/workflows/ci.yml/badge.svg)](https://github.com/farukbagci/jsonl-qc/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![License MIT](https://img.shields.io/badge/license-MIT-green)

🇹🇷 [Türkçe README](README.tr.md)

Point it at a multi-gigabyte `.jsonl` file and a schema definition. It tells you whether the data
is deliverable — and exits non-zero if it is not, so it drops straight into a pipeline gate.

Built while validating harvests in the 100K–3M record range, where the expensive failures are
never crashes. They are the quiet ones: a field that is silently always the same value, a parser
that wrote `"N/A"` instead of the agreed empty marker, 400 duplicated records nobody counted.

---

## First run: 30 seconds, no configuration

You do not have to write a schema to start. Point `--infer-schema` at the file and it reads the
first 1,000 records and writes one for you:

```bash
python jsonl_qc.py --infer-schema --input data.jsonl --schema-out schema.json
```

It works out the field list and order, the types, which missing-data convention the file uses
(`"0"` / `""` / `null` / `"N/A"` …), a format for every field whose values all match one, which
fields look like identifiers, and which look suspiciously low-cardinality.

The output is valid JSON that `--schema` accepts as is — the guidance lives in a `_notes` array
rather than in comments, because a schema you have to strip comments out of before you can use it
is not a starter schema. Run it against the fixture in this repo to see the real thing:

```bash
python jsonl_qc.py --infer-schema --input tests/fixtures/infer_sample.jsonl
```

`_notes` explains what it concluded and why (long lines wrapped here for width):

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

and the rest of the file is the schema:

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

Inference is a proposal, not a specification, and the output says so in three places. It offered
`title` and `updated_at` as `unique` candidates because nothing repeated in twelve records — that
is what the note about confirming identifiers is for. Read the notes, delete what you disagree
with, then run the real thing:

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

A schema that would not do what you meant is rejected before a single record is read: a
misspelled format or type name, an unparseable regex in `patterns` and a malformed `must_differ`
pair all exit 2 with the list of valid names. A validator whose checks silently stop running is
worse than no validator.

---

## Why this exists

A validator that only checks types and formats catches loud bugs. Loud bugs are cheap: something
crashes, you fix it, you lose an hour. The expensive bugs are the ones where **the file looks
fine**. Nothing crashes, every type is correct, the record count is plausible, and the data is
wrong. Nothing downstream will ever flag it, because there is nothing to flag.

Three of those, and the check for each:

**1. The parser wrote a default instead of the data.** A field carries exactly one distinct value
across 800,000 records. Real sources vary; a field that does not is usually an extractor that
never found what it was looking for and filled in a fallback. → `uniform_warn`

**2. The site changed and one selector stopped matching.** Yesterday `authors` was 98% filled,
today it is 11%. Every other check still passes. The file validates. It ships. → `--baseline`

**3. A transient page was read as the end of the data.** This one is not hypothetical: a temporarily
empty response was interpreted by a crawler as "no more results", the run finished cleanly, and
27% of that dataset was silently missing. Every record that did get written was valid, so every
per-record check passed. The count looked wrong to nobody, because nobody knew what it was
supposed to be. → `--baseline` compares the record count against the last run, `min_records` sets
an absolute floor, and an empty result set is always a failure

Everything in this tool is aimed at the gap between "the file parses" and "the file is right".

---

## The check that earns its keep

> **Uniform field warning** — if a field holds exactly one distinct value across the entire file,
> that is usually a parser writing a hardcoded default, not data the source actually provided.

```markdown
## ⚠️ Uniform field warning

These fields carry exactly one distinct value across the whole file. Real sources
usually vary — check whether the parser is writing a hardcoded default instead of
the value the source actually provided.

- **language** — all 812,443 non-empty records have `en`
- **doc_type** — all 812,443 non-empty records have `Article`
```

The check is memory-flat: it stops collecting distinct values at two.

---

## Regression detection: `--baseline`

Save a summary from every run, then compare the next run against it:

```bash
python jsonl_qc.py --input data.jsonl --schema schema.json --json-out summary.json
# ... next harvest ...
python jsonl_qc.py --input data.jsonl --schema schema.json \
  --json-out summary.json --baseline previous_summary.json
```

Two things are compared, both governed by `--drift-threshold` (default 5).

**Fill rates.** Any field filled more than five percentage points less often than in the baseline
is reported and fails the run:

```markdown
## Fill-rate drift vs baseline

| Field | Baseline | Now | Change |
|---|---:|---:|---:|
| authors | 100.0% | 10.0% | -90.0 pp |
```

A field that disappeared entirely counts as 0% now, which is exactly the case worth catching.

**The record count.** Any run that came back more than five percent smaller than the last one is
reported and fails:

```markdown
## Record count vs baseline

| Baseline | Now | Change |
|---:|---:|---:|
| 812,443 | 593,083 | -27.0% |
```

That is failure 3 above, and it is invisible to every per-record check, because everything that
was written is valid. If you have no previous run to compare against, `min_records` in the schema
(or `--min-records N`) sets an absolute floor instead. A run that produces zero records always
fails, with or without either.

This is the difference between a validator, which tells you whether one file is well-formed, and a
monitor, which tells you whether something changed underneath you.

---

## Report

The Markdown report includes findings with **example line numbers**, so you go straight to the
offending record instead of grepping:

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

Add `--json-out summary.json` for a machine-readable version — that same file is what `--baseline`
reads on the next run.

---

## Sharded harvests

A big harvest is usually written in shards. Pass them all and they are validated as one dataset,
which is the only way duplicate detection is meaningful: the duplicate is rarely inside one shard,
it is the record that shard 7 wrote and shard 12 wrote again after a restart.

```bash
python jsonl_qc.py --input "output/shard-*.jsonl" --schema schema.json
python jsonl_qc.py --input part-a.jsonl --input part-b.jsonl --schema schema.json
```

Example line numbers become `file:line`, and the report gains a per-file breakdown:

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

## Schema

A single JSON file. Everything is optional — start with what `--infer-schema` gave you and add
checks as you need them.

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

| Key | Checks |
|---|---|
| `fields` | required field set |
| `enforce_order` | key order matches the schema (some consumers care) |
| `allow_extra_fields` | reject unexpected keys |
| `empty_value` | your missing-data convention (`"0"`, `""`, `null` …) — used for fill rates |
| `types` | `str` / `int` / `float` / `bool` / `list` / `dict`. `int` rejects `True` — `bool` subclasses `int` in Python and that bug is easy to ship |
| `allowed_values` | closed value lists |
| `formats` | built-in format validators, listed below |
| `patterns` | your own regex per field |
| `unique` | duplicate detection, across every input file in the run |
| `must_differ` | two fields that must never be identical (a classic scraper bug: `pdf_url` accidentally equal to `source_url`) |
| `uniform_warn` | the single-distinct-value warning above |
| `uniform_min_records` | how many non-empty records a field needs before the uniform warning fires (default 50) |
| `no_html` | leftover HTML tags and entities in string fields |
| `trailing_punctuation` | `"Smith, John ."` → flagged. `"Smith, John."` → kept: attached punctuation is deliberate, space-separated punctuation is a catalogue artefact |
| `double_space` | collapsed-whitespace artefacts (off by default) |
| `min_fill` | minimum fill percentage per field; below it, the run fails |
| `min_records` | absolute floor on the record count for the whole run (default 0 — off). Zero records always fails regardless |

A misspelled key in `formats` or `types`, a regex in `patterns` that does not compile, or a
`must_differ` entry that is not a pair, all fail at load time with exit code 2 and a message
listing the valid names. None of them can quietly turn a check into a no-op.

### Built-in formats

| Name | Accepts |
|---|---|
| `year` | four digits |
| `url` | `http://` or `https://` |
| `email` | `local@domain.tld` |
| `iso_date` | `2024-01-04` |
| `iso_datetime` | `2024-01-04T09:15:00Z`, `2024-01-04 09:15`, `…+03:00`, optional fractional seconds |
| `digits` | digits only, leading zeros allowed — zero-padded catalogue ids |
| `non_negative_int_string` | a decimal integer ≥ 0 with no sign and no leading zeros (`"0"`, `"412"`; not `"007"`, not `"-1"`) |
| `doi` | `10.` + registrant + `/` + suffix |
| `isbn` | ISBN-10 or ISBN-13 **including the check digit**; hyphens and spaces are grouping only |
| `issn` | `1050-124X` |
| `uuid` | 8-4-4-4-12 hex |
| `lang_code` | two or three letters (`en`, `eng`, `tur`) |

The ISBN check digit is the point of that format: a typo'd ISBN still looks exactly like an ISBN,
and only the checksum catches it. `9780306406157` passes, `9780306406158` does not.

---

## Command line

| Flag | Effect |
|---|---|
| `--input PATH` | input `.jsonl`. Repeatable, and accepts a glob (`"shard-*.jsonl"`). All inputs are validated as one dataset |
| `--schema PATH` | schema JSON. Without it, only structural and JSON-level checks run |
| `--report PATH` | Markdown report (default `QC_REPORT.md`) |
| `--json-out PATH` | machine-readable summary; also the input for the next run's `--baseline` |
| `--infer-schema` | write a starter schema from the head of the file and exit |
| `--infer-sample N` | records to sample for inference (default 1000) |
| `--schema-out PATH` | where `--infer-schema` writes; defaults to stdout |
| `--baseline SUMMARY.json` | a previous `--json-out` summary; flags fill rates and a record count that dropped |
| `--drift-threshold PP` | drift sensitivity (default 5): percentage points of fill-rate drop, percent of record-count drop |
| `--min-records N` | fail if the run yields fewer than N records; overrides the schema's `min_records` |
| `--max-errors N` | stop reading once N findings have accumulated. Checked once per record, so the final count can overshoot by that record's findings |
| `--strict` | treat every warning as critical |
| `--progress` | print a progress line to stderr every 100,000 records, with records/sec |
| `--sample-errors N` | example line numbers recorded per check (default 3) |
| `--quiet` | print only the final verdict line |
| `--version` | print the version and exit |

Exit codes: **0** pass, **1** fail, **2** bad usage, unreadable input or an invalid schema.

Findings go to stdout, progress to stderr, so `--progress` never contaminates a piped verdict.

---

## Severity

**CRITICAL** fails the run: `invalid_json`, `bad_encoding`, `field_missing`, `field_extra`,
`field_order`, `type_mismatch`, `value_not_allowed`, `duplicate`, `fields_identical`,
`fill_below_minimum`, `fill_rate_drop`, `no_records`, `too_few_records`, `record_count_drop`.

**Warnings** are reported but do not fail: format and pattern mismatches, HTML residue, trailing
punctuation, double spaces, uniform fields.

The split is deliberate: structural problems mean the file is not deliverable, quality problems
mean a human should look. `--strict` collapses the distinction when you want a hard gate.

---

## Large files

Records are streamed one line at a time and nothing accumulates per record, so peak memory does
not depend on file size. `test_peak_memory_does_not_grow_with_record_count` asserts that property
directly with `tracemalloc`: ten times the records must not cost twice the peak. The one exception
is deliberate — each field listed in `unique` keeps a set of the values it has seen, which is the
price of exact duplicate detection, and `test_unique_is_the_one_check_that_is_allowed_to_grow`
pins that down too. If you do not need it, do not list the field.

Three more things that matter at multi-million-record scale:

- Lines are read as bytes and decoded individually. One undecodable byte three million lines into
  a harvest is reported as a single `bad_encoding` finding on that line instead of aborting the
  whole run.
- `--max-errors 50` gets you out of a hopeless file in seconds instead of reading 40 GB to
  reach the same conclusion. The report says the run was partial, and the dataset-wide checks
  (fill rates, drift, record counts) are skipped rather than computed from a prefix — a partial
  read must not manufacture a drift alert.
- The schema is validated before the first line is read, so a typo costs you a second rather than
  a full pass.

---

## Install

No dependencies beyond the standard library. Python 3.9+.

```bash
git clone https://github.com/farukbagci/jsonl-qc
cd jsonl-qc
python jsonl_qc.py --input sample.jsonl --schema schema.example.json
```

The bundled `sample.jsonl` is deliberately dirty, so that command exits 1 and shows you what a
failing report looks like.

Tests:

```bash
python -m pytest tests/ -q     # 173 passed
```

## Use in CI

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

Non-zero exit fails the job. Keep `summary.json` as an artifact and promote it to
`baselines/last_good.json` when a run is accepted — that is the whole regression setup.

This repo's own CI runs the test suite on Python 3.9, 3.11 and 3.12, then asserts that the
deliberately dirty `sample.jsonl` still fails validation. A QC tool whose CI does not check that
it can still detect a fault is checking the wrong thing.

---

## Scope and intent

This is a validator for data you already have and are permitted to have. It reads local files.
It makes no network requests, handles no credentials or cookies, and has nothing to do with
acquiring data — that part is your responsibility, including robots.txt, site terms, licensing and
applicable law.

---

## Related tools

Five repos built for one pipeline, and they still read as one. `anti-bot-field-guide` tells you
what you are up against, `cloudflare-bypass-toolkit` handles the most common answer,
`scraper-skeleton` runs the job, `proxy-pool` feeds it addresses, and this validator decides
whether the result is deliverable.

| Repo | What it does |
|---|---|
| [scraper-skeleton](https://github.com/farukbagci/scraper-skeleton) | The orchestration layer that produces the JSONL this reads: bounded concurrency, retries, resume after a crash, count reconciliation |
| [proxy-pool](https://github.com/farukbagci/proxy-pool) | Feeds that runner addresses and benches the ones that got banned, with per-failure cooldowns |
| [anti-bot-field-guide](https://github.com/farukbagci/anti-bot-field-guide) | Identify which anti-bot product is blocking you, before writing a line of bypass code |
| [cloudflare-bypass-toolkit](https://github.com/farukbagci/cloudflare-bypass-toolkit) | Once the answer is Cloudflare: pass the challenge once with a real browser, then replay without one |

---

## Contributing

Contributions welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).
