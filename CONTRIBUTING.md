# Contributing

Thanks for taking the time. This is a small, deliberately dependency-free tool, so the bar for
new code is mostly about keeping it that way.

## Running it locally

```bash
git clone https://github.com/farukbagci/jsonl-qc
cd jsonl-qc
pip install -r requirements-dev.txt

python -m pytest tests/ -q
python jsonl_qc.py --input sample.jsonl --schema schema.example.json
```

The sample dataset is deliberately dirty, so that last command exits 1. That is the expected
result and CI asserts it.

## Ground rules

- **Standard library only.** The runtime has no dependencies and should keep none. `pytest` is
  the only dev dependency.
- **Python 3.9+.** No `match`, no `X | None` in annotations unless the module already has
  `from __future__ import annotations`.
- **Memory stays flat.** Anything that accumulates per record needs a bound. The uniform-field
  check stops collecting distinct values at two for exactly this reason; the duplicate set is the
  one deliberate exception and it is opt-in per field.
- **No network in tests.** Ever. Tests build their input with `tmp_path` or read the committed
  fixture under `tests/fixtures/`.
- **No real data in the repo.** No hostnames of real targets, no proxies, no credentials, no
  cookies. Test data uses `example.com` and obviously fake values.

## Adding a built-in format

1. Add the validator to `BUILTIN_FORMATS`. It takes a non-empty `str` and returns `bool`. Keep it
   pure — regex or arithmetic, no lookups.
2. Insert the name into `FORMAT_PRIORITY` at the right position. The list runs from most specific
   to least specific, and schema inference takes the first format that every sampled value
   satisfies. A format placed after `digits` will never be inferred.
3. Add accept and reject cases to the parametrised tests in `tests/test_jsonl_qc.py`. Reject
   cases matter more than accept cases: a format that accepts everything is worse than no format.
4. Document it in the format list in both `README.md` and `README.tr.md`. This is not optional —
   `test_every_builtin_format_is_documented` fails until you do.

## Adding a check

Decide whether it is critical or a warning, and be conservative:

- **Critical** means the file is not deliverable — structure, types, duplicates, a fill rate below
  the agreed floor, a count or fill rate that dropped against the baseline. These go in
  `CRITICAL_CHECKS`, and `test_the_critical_check_list_matches_the_code` will fail until both
  READMEs list the new name.
- **Warning** means a human should look — formatting residue, suspicious uniformity, punctuation
  artefacts.

A check that produces false positives on real data will be turned off by everyone who runs it,
which is worse than not having it. If in doubt, ship it as a warning.

Two rules that come out of how this tool fails badly:

- **A check must never silently do nothing.** A misspelled format name, an unknown type, a regex
  that does not compile: these are rejected by `check_schema` before any data is read. If your
  check can be misconfigured, make the misconfiguration loud at load time, not a warning on
  record 2,900,000.
- **Dataset-wide checks are skipped on a truncated run.** `--max-errors` stops at an arbitrary
  prefix, so fill rates, drift and record counts computed from it are fiction. If you add a check
  that reasons about the whole file, put it inside the `if not truncated:` block in `validate`.

## The docs are tested

The README is the deliverable as much as the code is, so a set of tests reads both READMEs and
asserts that every documented CLI flag exists, every real flag is documented, every schema key is
real, every built-in format and every critical check appears in both languages, and every relative
link resolves to a file that exists. If you change the interface, the docs fail first.

## Pull requests

- One change per PR, with a test.
- Run `python -m pytest tests/ -q` before pushing. CI runs the same suite on 3.9, 3.11 and 3.12.
- Describe the failure the change catches. "Caught a parser that wrote the publisher name into
  the author field on 3% of records" is a better PR description than "add author check".

## Reporting a bug

Include the schema you used and a minimal `.jsonl` snippet that reproduces it — three lines are
usually enough. Strip anything you are not free to share; if the field names are sensitive, rename
them, the tool does not care what they are called.
