#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
jsonl-qc - schema and quality validator for large JSONL datasets.

Streaming: memory stays flat regardless of file size. The only state that grows is the set used
for duplicate detection, and only for the fields you explicitly ask to be unique.

Usage:
    python jsonl_qc.py --infer-schema --input data.jsonl > schema.json
    python jsonl_qc.py --input data.jsonl --schema schema.json --report QC_REPORT.md
    python jsonl_qc.py --input "shard-*.jsonl" --schema schema.json --baseline last_summary.json

Exit codes: 0 = PASS, 1 = FAIL, 2 = bad usage or unreadable input. It drops straight into CI
or a pipeline gate.

License: MIT
"""
from __future__ import annotations

import argparse
import codecs
import copy
import glob
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

__version__ = "0.3.0"

# --------------------------------------------------------------------------------------
# built-in format validators
#
# Every validator takes a non-empty string and returns a bool. They are pure and offline:
# no lookups, no network, no locale dependency.
# --------------------------------------------------------------------------------------
YEAR_RE = re.compile(r"^\d{4}$")
URL_RE = re.compile(r"^https?://")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:?\d{2})?$"
)
DIGITS_RE = re.compile(r"^\d+$")
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
ISSN_RE = re.compile(r"^\d{4}-\d{3}[\dX]$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
LANG_CODE_RE = re.compile(r"^[A-Za-z]{2,3}$")
NON_NEGATIVE_INT_RE = re.compile(r"^(?:0|[1-9]\d*)$")

ISBN10_SHAPE_RE = re.compile(r"^\d{9}[\dX]$")
ISBN13_SHAPE_RE = re.compile(r"^\d{13}$")


def _regex_validator(compiled):
    def check(value: str) -> bool:
        return compiled.match(value) is not None
    return check


def is_isbn(value: str) -> bool:
    """ISBN-10 or ISBN-13 including the check digit.

    Hyphens and spaces are grouping characters and are ignored. The check digit is the point of
    the format: a typo'd ISBN still looks like an ISBN, and only the checksum catches it.
    """
    s = value.replace("-", "").replace(" ", "").upper()
    if len(s) == 10:
        if not ISBN10_SHAPE_RE.match(s):
            return False
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
        return total % 11 == 0
    if len(s) == 13:
        if not ISBN13_SHAPE_RE.match(s):
            return False
        total = sum((3 if i % 2 else 1) * int(c) for i, c in enumerate(s))
        return total % 10 == 0
    return False


BUILTIN_FORMATS = {
    "year": _regex_validator(YEAR_RE),
    "url": _regex_validator(URL_RE),
    "email": _regex_validator(EMAIL_RE),
    "iso_date": _regex_validator(ISO_DATE_RE),
    "iso_datetime": _regex_validator(ISO_DATETIME_RE),
    "digits": _regex_validator(DIGITS_RE),
    "doi": _regex_validator(DOI_RE),
    "issn": _regex_validator(ISSN_RE),
    "uuid": _regex_validator(UUID_RE),
    "lang_code": _regex_validator(LANG_CODE_RE),
    "non_negative_int_string": _regex_validator(NON_NEGATIVE_INT_RE),
    "isbn": is_isbn,
}

# Most specific first. Schema inference walks this list and takes the first format that every
# sampled value of a field satisfies, so `year` wins over `digits` for a column of 4-digit years.
FORMAT_PRIORITY = [
    "uuid",
    "doi",
    "isbn",
    "issn",
    "iso_datetime",
    "iso_date",
    "email",
    "url",
    "year",
    "lang_code",
    "non_negative_int_string",
    "digits",
]

# --------------------------------------------------------------------------------------
# quality patterns
# --------------------------------------------------------------------------------------
HTML_TAG_RE = re.compile(r"<[a-zA-Z/][^>]*>")
HTML_ENTITY_RE = re.compile(r"&(nbsp|amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);")
TRAILING_PUNCT_RE = re.compile(r"\s+[.,:;]+\s*$")
DOUBLE_SPACE_RE = re.compile(r"  +")

TYPE_MAP = {"str": str, "int": int, "float": float, "bool": bool, "list": list, "dict": dict}

# Checks that fail the run. Everything else is a warning (unless --strict is given).
CRITICAL_CHECKS = {
    "invalid_json",
    "bad_encoding",
    "field_missing",
    "field_extra",
    "field_order",
    "type_mismatch",
    "value_not_allowed",
    "duplicate",
    "fields_identical",
    "fill_below_minimum",
    "fill_rate_drop",
    "no_records",
    "too_few_records",
    "record_count_drop",
}

DEFAULT_SCHEMA = {
    "fields": [],
    "enforce_order": False,
    "allow_extra_fields": True,
    "empty_value": "0",
    "types": {},
    "allowed_values": {},
    "formats": {},
    "patterns": {},
    "unique": [],
    "must_differ": [],
    "uniform_warn": [],
    "uniform_min_records": 50,
    "no_html": True,
    "trailing_punctuation": True,
    "double_space": False,
    "min_fill": {},
    "min_records": 0,
}

PROGRESS_EVERY = 100_000


# --------------------------------------------------------------------------------------
# reporting primitives
# --------------------------------------------------------------------------------------
class Report:
    """Collects counts plus the first few offending locations per check.

    A location is a line number for a single-file run and ``file.jsonl:123`` for a multi-file
    run, so the example column stays useful when a harvest is sharded.
    """

    def __init__(self, sample_size: int = 3, strict: bool = False):
        self.counts: Counter = Counter()
        self.samples: dict = defaultdict(list)
        self.sample_size = sample_size
        self.strict = strict
        self.total = 0

    def add(self, check: str, field, location) -> None:
        key = "{}:{}".format(check, field) if field else check
        self.counts[key] += 1
        self.total += 1
        if len(self.samples[key]) < self.sample_size:
            self.samples[key].append(location)

    def is_critical(self, key: str) -> bool:
        if self.strict:
            return True
        return key.split(":", 1)[0] in CRITICAL_CHECKS

    @property
    def failed(self) -> bool:
        return any(v > 0 and self.is_critical(k) for k, v in self.counts.items())


class Result:
    """Outcome of one validation run over one or more files.

    Unpacks as ``total, report, fill, fill_pct, uniform`` so older call sites keep working.
    """

    def __init__(self, files, total, report, fill, fill_pct, uniform,
                 per_file, drift, truncated, elapsed, record_drop=None):
        self.files = files
        self.total = total
        self.report = report
        self.fill = fill
        self.fill_pct = fill_pct
        self.uniform = uniform
        self.per_file = per_file
        self.drift = drift
        self.truncated = truncated
        self.elapsed = elapsed
        self.record_drop = record_drop

    def __iter__(self):
        return iter((self.total, self.report, self.fill, self.fill_pct, self.uniform))

    @property
    def verdict(self) -> str:
        return "FAIL" if self.report.failed else "PASS"

    @property
    def label(self) -> str:
        if len(self.files) == 1:
            return self.files[0]
        return "{} files".format(len(self.files))

    @property
    def records_per_sec(self) -> float:
        return self.total / self.elapsed if self.elapsed > 0 else 0.0


# --------------------------------------------------------------------------------------
# input handling
# --------------------------------------------------------------------------------------
def expand_inputs(patterns) -> list:
    """Turn --input values into a de-duplicated, ordered list of paths.

    A value containing a glob metacharacter is expanded (the shell does not do it on Windows);
    anything else is taken literally so that a filename with a bracket in it still works.
    """
    if isinstance(patterns, str):
        patterns = [patterns]
    paths = []
    for pattern in patterns:
        if any(ch in pattern for ch in "*?["):
            paths.extend(sorted(glob.glob(pattern, recursive=True)))
        else:
            paths.append(pattern)
    ordered, seen = [], set()
    for path in paths:
        key = os.path.abspath(path)
        if key not in seen:
            seen.add(key)
            ordered.append(path)
    return ordered


def _iter_json_lines(path):
    """Yield ``(lineno, record, error)`` for every non-blank line of a JSONL file.

    Read as bytes and decoded line by line on purpose: one undecodable byte three million lines
    into a harvest reports itself as a single bad line instead of killing the whole run.
    """
    with open(path, "rb") as fh:
        for lineno, raw in enumerate(fh, 1):
            if lineno == 1:
                raw = raw[len(codecs.BOM_UTF8):] if raw.startswith(codecs.BOM_UTF8) else raw
            raw = raw.strip()
            if not raw:
                continue
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                yield lineno, None, "bad_encoding"
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                yield lineno, None, "invalid_json"
                continue
            if not isinstance(record, dict):
                yield lineno, None, "invalid_json"
                continue
            yield lineno, record, None


def check_schema(schema: dict) -> dict:
    """Reject a schema that would silently do nothing, and compile its regexes.

    A misspelled format or type name is the worst possible bug in a validator: the check quietly
    stops running and the file passes. These are caught here, before a single record is read,
    instead of surfacing as a per-record warning after a 40-minute pass.

    Returns the compiled ``patterns`` mapping. Raises ``ValueError`` with a usable message.
    """
    unknown_formats = sorted(set(schema.get("formats", {}).values()) - set(BUILTIN_FORMATS))
    if unknown_formats:
        raise ValueError("unknown format name(s) {} - valid names: {}".format(
            ", ".join(repr(f) for f in unknown_formats), ", ".join(sorted(BUILTIN_FORMATS))))

    unknown_types = sorted(set(schema.get("types", {}).values()) - set(TYPE_MAP))
    if unknown_types:
        raise ValueError("unknown type name(s) {} - valid names: {}".format(
            ", ".join(repr(t) for t in unknown_types), ", ".join(sorted(TYPE_MAP))))

    for pair in schema.get("must_differ", []):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(
                "must_differ entries must be two-field pairs, got {!r}".format(pair))

    compiled = {}
    for field, pattern in schema.get("patterns", {}).items():
        try:
            compiled[field] = re.compile(pattern)
        except re.error as exc:
            raise ValueError("patterns[{!r}] is not a valid regular expression: {}".format(
                field, exc))
    return compiled


def load_schema(path) -> dict:
    # deepcopy, not dict(): a shallow copy would hand every caller the same nested `types`,
    # `formats` and `min_fill` objects that DEFAULT_SCHEMA holds.
    schema = copy.deepcopy(DEFAULT_SCHEMA)
    if path:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError("schema file must contain a JSON object")
        schema.update(loaded)
    schema["_compiled_patterns"] = check_schema(schema)
    return schema


def is_empty(value, empty_value) -> bool:
    return value is None or value == "" or value == empty_value


def dedupe_key(value):
    """A hashable stand-in for a value, so `unique` also works on list and dict fields.

    Scalars are used as they are. Anything else is serialised with sorted keys, which makes two
    structurally equal objects compare equal without holding a second copy of the record.
    """
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


# --------------------------------------------------------------------------------------
# per-record checks
# --------------------------------------------------------------------------------------
def check_record(record: dict, location, schema: dict, rep: Report, fill: Counter) -> None:
    fields = schema["fields"]
    empty_value = schema["empty_value"]

    # ---- structure -------------------------------------------------------------------
    if fields:
        keys = list(record.keys())
        expected = set(fields)
        actual = set(keys)

        for missing in expected - actual:
            rep.add("field_missing", missing, location)
        if not schema["allow_extra_fields"]:
            for extra in actual - expected:
                rep.add("field_extra", extra, location)
        if schema["enforce_order"] and keys != fields:
            rep.add("field_order", None, location)

    # ---- per field -------------------------------------------------------------------
    for field in fields or record.keys():
        if field not in record:
            # Already reported as field_missing just above. Running the type and allowed-value
            # checks against the implicit None as well would turn one gap into three findings,
            # inflate every count in the report and eat the --max-errors budget.
            continue
        value = record[field]

        # type
        expected_type = schema["types"].get(field)
        if expected_type:
            py_type = TYPE_MAP.get(expected_type)
            # bool is a subclass of int in Python - reject it explicitly when int is required
            bad_bool = expected_type == "int" and isinstance(value, bool)
            if py_type and (not isinstance(value, py_type) or bad_bool):
                rep.add("type_mismatch", field, location)
                continue

        # allowed values
        allowed = schema["allowed_values"].get(field)
        if allowed is not None and value not in allowed:
            rep.add("value_not_allowed", field, location)

        empty = is_empty(value, empty_value)
        if not empty:
            fill[field] += 1

        if not isinstance(value, str) or empty:
            continue

        # format
        fmt = schema["formats"].get(field)
        if fmt:
            validator = BUILTIN_FORMATS.get(fmt)
            if validator is None:
                rep.add("unknown_format", field, location)
            elif not validator(value):
                rep.add("format_invalid", field, location)

        # custom pattern
        rx = schema["_compiled_patterns"].get(field)
        if rx and not rx.match(value):
            rep.add("pattern_mismatch", field, location)

        # quality
        if schema["no_html"]:
            if HTML_TAG_RE.search(value):
                rep.add("html_tag", field, location)
            if HTML_ENTITY_RE.search(value):
                rep.add("html_entity", field, location)
        if schema["trailing_punctuation"] and TRAILING_PUNCT_RE.search(value):
            rep.add("trailing_punctuation", field, location)
        if schema["double_space"] and DOUBLE_SPACE_RE.search(value):
            rep.add("double_space", field, location)

    # ---- cross field -----------------------------------------------------------------
    for pair in schema["must_differ"]:
        a, b = pair[0], pair[1]
        va, vb = record.get(a), record.get(b)
        if not is_empty(va, empty_value) and va == vb:
            rep.add("fields_identical", "{}={}".format(a, b), location)


# --------------------------------------------------------------------------------------
# baseline / drift
# --------------------------------------------------------------------------------------
def load_baseline(path) -> dict:
    """Read a previous ``--json-out`` summary into the shape ``validate(baseline=...)`` wants.

    Returns ``{"fill_rate_pct": {field: pct}, "records": int or None}``.
    """
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not isinstance(data.get("fill_rate_pct"), dict):
        raise ValueError("baseline file has no 'fill_rate_pct' object - "
                         "pass a summary written by --json-out")
    records = data.get("records")
    return {
        "fill_rate_pct": {k: float(v) for k, v in data["fill_rate_pct"].items()},
        "records": int(records) if isinstance(records, int) else None,
    }


def _baseline_parts(baseline):
    if not baseline:
        return {}, None
    pct = baseline.get("fill_rate_pct") or {}
    records = baseline.get("records")
    return ({k: float(v) for k, v in pct.items()},
            records if isinstance(records, int) and records > 0 else None)


def compute_drift(baseline_pct: dict, current_pct: dict, threshold: float) -> list:
    """Fields whose fill rate dropped by more than ``threshold`` percentage points.

    A field that disappeared entirely counts as 0% now, which is exactly the case worth catching:
    the markup changed, the selector stopped matching, and the file still validates.
    """
    rows = []
    for field in sorted(baseline_pct):
        before = baseline_pct[field]
        after = float(current_pct.get(field, 0.0))
        drop = before - after
        if drop > threshold:
            rows.append({
                "field": field,
                "baseline_pct": round(before, 2),
                "current_pct": round(after, 2),
                "drop_pct": round(drop, 2),
            })
    return rows


def compute_record_drop(baseline_records, current_records: int, threshold: float):
    """The record count itself, compared against the previous run.

    This is the check for the failure that started this tool: a transient empty page was read as
    "end of results", the crawler exited cleanly, and a quarter of the dataset was missing. Every
    per-record check passes on what did get written. Only the count knows.

    Returns a dict when the count fell by more than ``threshold`` percent, otherwise None.
    """
    if not baseline_records:
        return None
    drop = (baseline_records - current_records) / float(baseline_records) * 100.0
    if drop > threshold:
        return {
            "baseline_records": baseline_records,
            "current_records": current_records,
            "drop_pct": round(drop, 2),
        }
    return None


# --------------------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------------------
def validate(paths, schema: dict, sample_size: int = 3, max_errors=None, strict: bool = False,
             progress: bool = False, progress_every: int = PROGRESS_EVERY,
             progress_stream=None, baseline=None, drift_threshold: float = 5.0,
             min_records=None) -> Result:
    """Validate one or more JSONL files as a single logical dataset.

    Duplicate detection spans every file in the run - that is where real duplicates hide when a
    harvest is written in shards.

    ``baseline`` is a mapping in the shape ``load_baseline`` returns:
    ``{"fill_rate_pct": {field: pct}, "records": int}``.
    """
    if isinstance(paths, str):
        paths = [paths]
    paths = list(paths)
    multi = len(paths) > 1
    stream = progress_stream if progress_stream is not None else sys.stderr

    rep = Report(sample_size, strict=strict)
    fill: Counter = Counter()
    seen: dict = {f: set() for f in schema["unique"]}
    # For the uniform-field warning we only need to know whether more than one distinct value
    # exists, so we stop collecting at 2 - this keeps memory flat.
    distinct: dict = {f: set() for f in schema["uniform_warn"]}
    empty_value = schema["empty_value"]

    total = 0
    per_file = []
    truncated = False
    start = time.monotonic()

    for path in paths:
        file_total = 0
        basename = os.path.basename(path)
        for lineno, record, error in _iter_json_lines(path):
            location = "{}:{}".format(basename, lineno) if multi else lineno

            if error:
                rep.add(error, None, location)
                if max_errors and rep.total >= max_errors:
                    truncated = True
                    break
                continue

            total += 1
            file_total += 1
            check_record(record, location, schema, rep, fill)

            for field in schema["unique"]:
                value = record.get(field)
                if is_empty(value, empty_value):
                    continue
                key = dedupe_key(value)
                if key in seen[field]:
                    rep.add("duplicate", field, location)
                else:
                    seen[field].add(key)

            for field in schema["uniform_warn"]:
                value = record.get(field)
                if not is_empty(value, empty_value) and len(distinct[field]) < 2:
                    distinct[field].add(str(value))

            if progress and total % progress_every == 0:
                elapsed = time.monotonic() - start
                rate = total / elapsed if elapsed > 0 else 0.0
                print("  {:,} records  {:,.0f} rec/s".format(total, rate), file=stream)
                stream.flush()

            if max_errors and rep.total >= max_errors:
                truncated = True
                break

        per_file.append((path, file_total))
        if truncated:
            break

    elapsed = time.monotonic() - start

    fill_pct = {f: (fill[f] / total * 100 if total else 0.0) for f in (schema["fields"] or fill)}
    drift = []
    record_drop = None
    uniform = {}

    # Every check below reasons about the dataset as a whole. A run that stopped at --max-errors
    # read an arbitrary prefix of it, so none of them mean anything and all of them would produce
    # false criticals. Skip them and let the "partial run" note in the report say why.
    if not truncated:
        # ---- record count -------------------------------------------------------------
        floor = schema.get("min_records") if min_records is None else min_records
        floor = int(floor or 0)
        if total == 0:
            # An empty result set passes every per-record check there is, because there are no
            # records to fail one.
            rep.add("no_records", None, 0)
        elif floor and total < floor:
            rep.add("too_few_records", None, 0)

        # ---- fill-rate thresholds -----------------------------------------------------
        for field, minimum in schema["min_fill"].items():
            if total and fill_pct.get(field, 0.0) < minimum:
                rep.add("fill_below_minimum", field, 0)

        # ---- uniform-field warning ----------------------------------------------------
        # If a field carries exactly one distinct value across a large file, it is often a parser
        # writing a hardcoded default rather than data the source actually provided. Real sources
        # vary. This check has caught more silent bugs than any other in this file.
        uniform = {
            field: (next(iter(values)), fill[field])
            for field, values in distinct.items()
            if len(values) == 1 and fill[field] >= schema["uniform_min_records"]
        }
        for field in uniform:
            rep.add("uniform_field", field, 0)

        # ---- drift against a previous run ---------------------------------------------
        baseline_pct, baseline_records = _baseline_parts(baseline)
        drift = compute_drift(baseline_pct, fill_pct, drift_threshold)
        for row in drift:
            rep.add("fill_rate_drop", row["field"], 0)
        record_drop = compute_record_drop(baseline_records, total, drift_threshold)
        if record_drop:
            rep.add("record_count_drop", None, 0)

    return Result(paths, total, rep, fill, fill_pct, uniform, per_file, drift, truncated,
                  elapsed, record_drop)


# --------------------------------------------------------------------------------------
# schema inference
# --------------------------------------------------------------------------------------
INFER_VALUE_CAP = 5000            # distinct values retained per field while sampling
INFER_MIN_FOR_FORMAT = 3          # non-empty values needed before proposing a format
INFER_MIN_FOR_UNIQUE = 10         # non-empty values needed before proposing `unique`
INFER_MIN_FOR_UNIFORM = 5         # non-empty values needed before proposing `uniform_warn`
INFER_MAX_CARDINALITY_UNIFORM = 8
INFER_UNIFORM_RATIO = 0.5

# Candidate missing-data markers, most common first. Only string and null cells are considered:
# an integer 0 is usually a real value.
EMPTY_CANDIDATES = ["0", "", None, "N/A", "n/a", "NA", "-", "null", "NULL", "None", "nan"]


class _FieldStats:
    """Bounded per-field statistics collected during a sampling pass."""

    def __init__(self):
        self.present = 0
        self.types: Counter = Counter()
        self.values: Counter = Counter()   # keyed by (type_name, value) so 0/False never collide
        self.unhashable = 0
        self.capped = False

    def observe(self, value) -> None:
        self.present += 1
        type_name = type(value).__name__
        self.types[type_name] += 1
        if isinstance(value, (str, int, float, bool)) or value is None:
            key = (type_name, value)
            if key in self.values or len(self.values) < INFER_VALUE_CAP:
                self.values[key] += 1
            else:
                self.capped = True
        else:
            self.unhashable += 1

    def empty_count(self, empty_value) -> int:
        return sum(n for (_t, v), n in self.values.items() if is_empty(v, empty_value))

    def non_empty_types(self, empty_value) -> Counter:
        counts = Counter(self.types)
        for (type_name, value), n in self.values.items():
            if is_empty(value, empty_value):
                counts[type_name] -= n
        return Counter({k: v for k, v in counts.items() if v > 0})

    def non_empty_values(self, empty_value) -> list:
        return [(v, n) for (_t, v), n in self.values.items() if not is_empty(v, empty_value)]


def _infer_format(values) -> str:
    """First format in FORMAT_PRIORITY that every sampled string value satisfies."""
    strings = [v for v, _n in values if isinstance(v, str)]
    if len(strings) < INFER_MIN_FOR_FORMAT or len(strings) != len(values):
        return ""
    for name in FORMAT_PRIORITY:
        validator = BUILTIN_FORMATS[name]
        if all(validator(v) for v in strings):
            return name
    return ""


def collect_stats(paths, sample: int = 1000):
    """Single bounded pass over the head of the dataset. Returns (order, stats, records, flags)."""
    stats = {}
    order = []
    records = 0
    first_key_order = None
    consistent_order = True
    broken_lines = 0

    for path in paths:
        for _lineno, record, error in _iter_json_lines(path):
            if error:
                broken_lines += 1
                continue
            keys = list(record.keys())
            if first_key_order is None:
                first_key_order = keys
            elif keys != first_key_order:
                consistent_order = False
            for key in keys:
                st = stats.get(key)
                if st is None:
                    st = stats[key] = _FieldStats()
                    order.append(key)
                st.observe(record[key])
            records += 1
            if records >= sample:
                break
        if records >= sample:
            break

    return order, stats, records, {"consistent_order": consistent_order,
                                   "broken_lines": broken_lines}


def detect_empty_value(stats: dict):
    """Guess the missing-data convention used by the file.

    Scores each candidate marker by how many cells hold it, tie-broken by how many distinct
    fields use it. A convention that appears in one field only is a value, not a convention.
    """
    best, best_score = "", (0, 0)
    for candidate in EMPTY_CANDIDATES:
        cells = 0
        fields = 0
        for st in stats.values():
            hits = 0
            for (type_name, value), n in st.values.items():
                if value == candidate and (type_name == "str" or value is None):
                    hits += n
            if hits:
                cells += hits
                fields += 1
        if cells and (cells, fields) > best_score:
            best, best_score = candidate, (cells, fields)
    return best, best_score[0], best_score[1]


def infer_schema(paths, sample: int = 1000) -> dict:
    """Read the head of a dataset and produce a starter schema.

    The output is valid JSON that ``--schema`` accepts as is. Guidance lives in ``_notes``
    rather than in comments, because a schema you have to strip comments out of before use is
    not a starter schema.
    """
    if isinstance(paths, str):
        paths = [paths]
    paths = list(paths)
    order, stats, records, flags = collect_stats(paths, sample)

    empty_value, empty_cells, empty_fields = detect_empty_value(stats)
    if not empty_cells:
        empty_value = ""

    types = {}
    formats = {}
    unique = []
    uniform_warn = []
    mixed_type_fields = []
    fill_observed = {}
    cardinality = {}
    low_cardinality_values = {}

    for field in order:
        st = stats[field]
        non_empty = st.present - st.empty_count(empty_value)
        fill_observed[field] = round(non_empty / records * 100, 1) if records else 0.0

        type_counts = st.non_empty_types(empty_value)
        if len(type_counts) == 1:
            name = next(iter(type_counts))
            if name in TYPE_MAP:
                types[field] = name
        elif len(type_counts) > 1:
            mixed_type_fields.append("{} ({})".format(
                field, ", ".join("{} x{}".format(k, v) for k, v in type_counts.most_common())))

        values = st.non_empty_values(empty_value)
        distinct = len(values)
        cardinality[field] = distinct if not st.capped else -1

        fmt = _infer_format(values)
        if fmt:
            formats[field] = fmt

        if non_empty >= INFER_MIN_FOR_UNIQUE and all(n == 1 for _v, n in values):
            unique.append(field)

        if (not st.capped and non_empty >= INFER_MIN_FOR_UNIFORM
                and 0 < distinct <= INFER_MAX_CARDINALITY_UNIFORM
                and distinct <= non_empty * INFER_UNIFORM_RATIO):
            uniform_warn.append(field)
            low_cardinality_values[field] = sorted(
                (str(v) for v, _n in values), key=str)[:INFER_MAX_CARDINALITY_UNIFORM]

    notes = [
        "Generated by jsonl-qc --infer-schema. Review it before you rely on it: inference is a "
        "starting point, not a specification.",
        "Sampled {:,} record(s) from {} file(s).".format(records, len(paths)),
    ]
    if flags["broken_lines"]:
        notes.append("Skipped {:,} unparseable line(s) while sampling - run a normal validation "
                     "to see them.".format(flags["broken_lines"]))
    if empty_cells:
        notes.append("empty_value detected as {}: {:,} cell(s) across {} field(s) hold it."
                     .format(json.dumps(empty_value), empty_cells, empty_fields))
    else:
        notes.append("No missing-data marker found in the sample; empty_value left as \"\".")
    if flags["consistent_order"] and len(order) > 1:
        notes.append("Every sampled record used the same key order. Set enforce_order to true if "
                     "your consumer depends on it.")
    else:
        notes.append("Key order varied between sampled records, so enforce_order is false.")
    if mixed_type_fields:
        notes.append("Mixed types (left out of \"types\" on purpose): "
                     + "; ".join(mixed_type_fields))

    notes.append("Observed fill rate and distinct values per field in the sample:")
    for field in order:
        card = cardinality[field]
        card_text = ">{:,}".format(INFER_VALUE_CAP) if card < 0 else "{:,}".format(card)
        notes.append("  {:<24} {:>6.1f}% fill, {} distinct".format(
            field, fill_observed[field], card_text))

    if unique:
        notes.append("unique candidates ({}) had no repeated value in the sample. Confirm they "
                     "are real identifiers before enforcing - a small sample rarely repeats."
                     .format(", ".join(unique)))
    if uniform_warn:
        notes.append("uniform_warn candidates are low-cardinality fields. The check only fires "
                     "when a field collapses to a single value across the whole file:")
        for field in uniform_warn:
            notes.append("  {:<24} {}".format(
                field, ", ".join(low_cardinality_values[field])))
        notes.append("Low-cardinality fields are also good candidates for allowed_values once "
                     "you have confirmed the full value list.")
    notes.append("min_fill is left empty. Pick thresholds from the fill rates above, a few "
                 "points below what you actually observed.")

    return {
        "_generated_by": "jsonl-qc {} --infer-schema".format(__version__),
        "_notes": notes,
        "fields": order,
        "enforce_order": False,
        "allow_extra_fields": True,
        "empty_value": empty_value,
        "types": types,
        "allowed_values": {},
        "formats": formats,
        "patterns": {},
        "unique": unique,
        "must_differ": [],
        "uniform_warn": uniform_warn,
        "uniform_min_records": 50,
        "no_html": True,
        "trailing_punctuation": True,
        "double_space": False,
        "min_fill": {},
    }


# --------------------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------------------
def build_summary(result: Result) -> dict:
    return {
        "input": result.label,
        "files": list(result.files),
        "per_file_records": {path: count for path, count in result.per_file},
        "records": result.total,
        "verdict": result.verdict,
        "truncated": result.truncated,
        "elapsed_sec": round(result.elapsed, 3),
        "records_per_sec": round(result.records_per_sec, 1),
        "findings": dict(result.report.counts),
        "fill_rate_pct": {k: round(v, 2) for k, v in result.fill_pct.items()},
        "uniform_fields": {k: v[0] for k, v in result.uniform.items()},
        "drift": result.drift,
        "record_drop": result.record_drop,
    }


def write_report(path, result: Result, schema: dict) -> None:
    lines = []
    add = lines.append
    rep = result.report
    verdict = result.verdict

    add("# QC Report\n")
    add("- **File:** `{}`".format(result.label))
    add("- **Records:** {:,}".format(result.total))
    add("- **Result:** **{}**\n".format(verdict))

    if result.truncated:
        add("> Partial run: stopped early at the `--max-errors` limit. Counts and fill rates "
            "cover only the records read so far.\n")

    if len(result.files) > 1:
        add("## Files\n")
        add("| File | Records |")
        add("|---|---:|")
        for file_path, count in result.per_file:
            add("| `{}` | {:,} |".format(file_path, count))
        add("")

    if result.record_drop:
        add("## Record count vs baseline\n")
        add("| Baseline | Now | Change |")
        add("|---:|---:|---:|")
        add("| {:,} | {:,} | -{:.1f}% |".format(
            result.record_drop["baseline_records"],
            result.record_drop["current_records"],
            result.record_drop["drop_pct"]))
        add("\nA run that finishes cleanly with fewer records than the last one is the failure")
        add("mode that per-record checks cannot see: everything that was written is valid.\n")

    if result.drift:
        add("## Fill-rate drift vs baseline\n")
        add("These fields are filled less often than in the baseline run. A drop here usually")
        add("means the source markup changed and one selector stopped matching, while every")
        add("other check still passes.\n")
        add("| Field | Baseline | Now | Change |")
        add("|---|---:|---:|---:|")
        for row in result.drift:
            add("| {} | {:.1f}% | {:.1f}% | -{:.1f} pp |".format(
                row["field"], row["baseline_pct"], row["current_pct"], row["drop_pct"]))
        add("")

    if result.uniform:
        add("## ⚠️ Uniform field warning\n")
        add("These fields carry exactly one distinct value across the whole file. Real sources")
        add("usually vary — check whether the parser is writing a hardcoded default instead of")
        add("the value the source actually provided.\n")
        for field, (value, count) in result.uniform.items():
            add("- **{}** — all {:,} non-empty records have `{}`".format(field, count, value))
        add("")

    add("## Findings\n")
    if not rep.counts:
        add("No issues found.\n")
    else:
        add("| Severity | Check | Count | Example lines |")
        add("|---|---|---:|---|")
        for key, count in sorted(rep.counts.items(), key=lambda kv: -kv[1]):
            if count == 0:
                continue
            severity = "CRITICAL" if rep.is_critical(key) else "warning"
            examples = ", ".join(str(n) for n in rep.samples[key] if n) or "-"
            add("| {} | `{}` | {:,} | {} |".format(severity, key, count, examples))
        add("")

    fields = schema["fields"] or sorted(result.fill)
    if fields:
        add("## Fill rates\n")
        add("| Field | Non-empty | % |")
        add("|---|---:|---:|")
        for field in fields:
            add("| {} | {:,} | {:.1f}% |".format(
                field, result.fill[field], result.fill_pct.get(field, 0.0)))
        add("")

    add("## Result: {}".format(verdict))
    if result.uniform and verdict == "PASS":
        add("\n> Uniform field warnings present — passing, but review them manually.")

    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Schema and quality validator for large JSONL datasets."
    )
    ap.add_argument("--input", action="append", required=True, metavar="PATH",
                    help="path or glob of a .jsonl file; repeat for several inputs. "
                         "All inputs are validated as one dataset, so duplicate detection "
                         "works across files")
    ap.add_argument("--schema", help="path to a schema JSON file (see schema.example.json)")
    ap.add_argument("--report", default="QC_REPORT.md", help="markdown report output path")
    ap.add_argument("--json-out", help="also write a machine-readable summary here")
    ap.add_argument("--sample-errors", type=int, default=3,
                    help="how many example line numbers to record per check (default 3)")
    ap.add_argument("--max-errors", type=int, default=None, metavar="N",
                    help="stop reading once N findings of any severity have accumulated. "
                         "The limit is checked once per record, so the final count can overshoot "
                         "by the findings of the last record")
    ap.add_argument("--strict", action="store_true",
                    help="treat every warning as critical")
    ap.add_argument("--progress", action="store_true",
                    help="print a progress line to stderr every {:,} records".format(
                        PROGRESS_EVERY))
    ap.add_argument("--baseline", metavar="SUMMARY.json",
                    help="a previous --json-out summary; flags fields whose fill rate dropped")
    ap.add_argument("--drift-threshold", type=float, default=5.0, metavar="PP",
                    help="drift sensitivity (default 5): percentage points of fill-rate drop, "
                         "and percent of record-count drop, against --baseline")
    ap.add_argument("--min-records", type=int, default=None, metavar="N",
                    help="fail if the run yields fewer than N records; overrides the schema's "
                         "min_records. An empty result set always fails")
    ap.add_argument("--infer-schema", action="store_true",
                    help="write a starter schema built from the head of the file and exit")
    ap.add_argument("--infer-sample", type=int, default=1000, metavar="N",
                    help="records to sample for --infer-schema (default 1000)")
    ap.add_argument("--schema-out", metavar="PATH",
                    help="where --infer-schema writes; defaults to stdout")
    ap.add_argument("--quiet", action="store_true", help="only print the final verdict line")
    ap.add_argument("--version", action="version", version="jsonl-qc {}".format(__version__))
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    paths = expand_inputs(args.input)
    if not paths:
        print("error: no input files matched {}".format(args.input), file=sys.stderr)
        return 2
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        print("error: input not found: {}".format(", ".join(missing)), file=sys.stderr)
        return 2

    # ---- inference mode ---------------------------------------------------------------
    if args.infer_schema:
        schema = infer_schema(paths, args.infer_sample)
        text = json.dumps(schema, ensure_ascii=False, indent=2) + "\n"
        if args.schema_out:
            with open(args.schema_out, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            print("[schema] {} field(s) -> {}".format(len(schema["fields"]), args.schema_out),
                  file=sys.stderr)
        else:
            sys.stdout.write(text)
        return 0

    # ---- validation mode --------------------------------------------------------------
    try:
        schema = load_schema(args.schema)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("error: cannot read schema: {}".format(exc), file=sys.stderr)
        return 2

    baseline = None
    if args.baseline:
        try:
            baseline = load_baseline(args.baseline)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print("error: cannot read baseline: {}".format(exc), file=sys.stderr)
            return 2

    result = validate(
        paths, schema,
        sample_size=args.sample_errors,
        max_errors=args.max_errors,
        strict=args.strict,
        progress=args.progress,
        baseline=baseline,
        drift_threshold=args.drift_threshold,
        min_records=args.min_records,
    )
    write_report(args.report, result, schema)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(build_summary(result), fh, ensure_ascii=False, indent=2)

    rep = result.report
    if not args.quiet:
        for key, count in sorted(rep.counts.items(), key=lambda kv: -kv[1]):
            if count:
                mark = "CRITICAL" if rep.is_critical(key) else "warning "
                print("  [{}] {}: {:,}".format(mark, key, count))
    if result.truncated:
        print("  [partial ] stopped at --max-errors {} with {:,} findings".format(
            args.max_errors, rep.total))
    print("[{}] {} -> {}  ({:,} records)".format(
        result.verdict, result.label, args.report, result.total))

    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
