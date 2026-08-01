"""Tests for jsonl_qc. Run with:  python -m pytest tests/ -q

No network, no fixtures outside this directory, no temp files outside pytest's tmp_path.
"""
import io
import json
import os
import re
import sys
import tracemalloc

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from jsonl_qc import (  # noqa: E402
    BUILTIN_FORMATS,
    CRITICAL_CHECKS,
    DEFAULT_SCHEMA,
    FORMAT_PRIORITY,
    TYPE_MAP,
    __version__,
    build_parser,
    build_summary,
    check_schema,
    collect_stats,
    compute_drift,
    compute_record_drop,
    dedupe_key,
    detect_empty_value,
    expand_inputs,
    infer_schema,
    is_empty,
    is_isbn,
    load_baseline,
    load_schema,
    main,
    validate,
    write_report,
)

REPO = os.path.join(os.path.dirname(__file__), "..")
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
INFER_FIXTURE = os.path.join(FIXTURES, "infer_sample.jsonl")

BASE_SCHEMA = {
    "fields": ["title", "url", "flag"],
    "enforce_order": True,
    "allow_extra_fields": False,
    "empty_value": "0",
    "types": {"title": "str", "url": "str", "flag": "int"},
    "allowed_values": {"flag": [0, 1]},
    "formats": {"url": "url"},
    "unique": ["url"],
    "uniform_warn": ["flag"],
    "uniform_min_records": 2,
}


def write_jsonl(path, records):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for r in records:
            fh.write(r if isinstance(r, str) else json.dumps(r))
            fh.write("\n")
    return str(path)


def write(tmp_path, records, schema=None, name="data.jsonl"):
    data = write_jsonl(tmp_path / name, records)
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(schema or BASE_SCHEMA, fh)
    return data, load_schema(str(schema_path))


def rec(**kw):
    base = {"title": "T", "url": "https://a.example/1", "flag": 0}
    base.update(kw)
    return base


# ======================================================================================
# structure and types
# ======================================================================================
def test_clean_file_passes(tmp_path):
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1", flag=0),
        rec(url="https://a.example/2", flag=1),
    ])
    total, rep, *_ = validate(data, schema)
    assert total == 2
    assert not rep.failed


def test_invalid_json_is_critical(tmp_path):
    data, schema = write(tmp_path, ["{not json", json.dumps(rec())])
    total, rep, *_ = validate(data, schema)
    assert total == 1
    assert rep.counts["invalid_json"] == 1
    assert rep.failed


def test_json_scalar_line_is_not_a_record(tmp_path):
    data, schema = write(tmp_path, ["[1, 2, 3]", "42", json.dumps(rec())])
    total, rep, *_ = validate(data, schema)
    assert total == 1
    assert rep.counts["invalid_json"] == 2


def test_blank_lines_are_skipped(tmp_path):
    data, schema = write(tmp_path, [json.dumps(rec()), "", "   "])
    total, rep, *_ = validate(data, schema)
    assert total == 1
    assert rep.counts["invalid_json"] == 0


def test_undecodable_byte_does_not_kill_the_run(tmp_path):
    """One bad byte three million lines in must not abort the whole validation."""
    data = tmp_path / "data.jsonl"
    with open(data, "wb") as fh:
        fh.write(json.dumps(rec(url="https://a.example/1")).encode("utf-8") + b"\n")
        fh.write(b'{"title": "\xff\xfe bad", "url": "https://a.example/2", "flag": 0}\n')
        fh.write(json.dumps(rec(url="https://a.example/3")).encode("utf-8") + b"\n")
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    total, rep, *_ = validate(str(data), load_schema(str(schema_path)))
    assert total == 2
    assert rep.counts["bad_encoding"] == 1
    assert rep.failed


def test_utf8_bom_is_tolerated(tmp_path):
    data = tmp_path / "data.jsonl"
    with open(data, "wb") as fh:
        fh.write(b"\xef\xbb\xbf" + json.dumps(rec()).encode("utf-8") + b"\n")
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    total, rep, *_ = validate(str(data), load_schema(str(schema_path)))
    assert total == 1
    assert rep.counts["invalid_json"] == 0


def test_missing_and_extra_fields(tmp_path):
    data, schema = write(tmp_path, [{"title": "T", "url": "https://a.example/1", "oops": 1}])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["field_missing:flag"] == 1
    assert rep.counts["field_extra:oops"] == 1
    assert rep.failed


def test_field_order_is_enforced(tmp_path):
    data, schema = write(tmp_path, [{"url": "https://a.example/1", "title": "T", "flag": 0}])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["field_order"] == 1
    assert rep.failed


def test_bool_is_not_accepted_as_int(tmp_path):
    """bool subclasses int in Python - the validator must still reject it."""
    data, schema = write(tmp_path, [rec(flag=True)])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["type_mismatch:flag"] == 1


def test_string_zero_is_not_an_int(tmp_path):
    data, schema = write(tmp_path, [rec(flag="1")])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["type_mismatch:flag"] == 1


def test_value_not_allowed(tmp_path):
    data, schema = write(tmp_path, [rec(flag=7)])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["value_not_allowed:flag"] == 1
    assert rep.failed


def test_duplicate_detection(tmp_path):
    data, schema = write(tmp_path, [rec(), rec()])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["duplicate:url"] == 1
    assert rep.failed


def test_duplicate_detection_handles_unhashable_values(tmp_path):
    """A list-valued field marked unique must not raise; it compares structurally."""
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["fields"] = ["title", "url", "tags", "flag"]
    schema_dict["types"] = {"title": "str", "url": "str", "tags": "list", "flag": "int"}
    schema_dict["unique"] = ["tags"]
    data, schema = write(tmp_path, [
        {"title": "T", "url": "https://a.example/1", "tags": ["a", "b"], "flag": 0},
        {"title": "T", "url": "https://a.example/2", "tags": ["a", "b"], "flag": 0},
        {"title": "T", "url": "https://a.example/3", "tags": ["c"], "flag": 0},
    ], schema_dict)
    _, rep, *_ = validate(data, schema)
    assert rep.counts["duplicate:tags"] == 1


def test_dedupe_key_keeps_scalars_intact():
    assert dedupe_key("x") == "x"
    assert dedupe_key(7) == 7
    assert dedupe_key(None) is None
    assert dedupe_key({"b": 1, "a": 2}) == dedupe_key({"a": 2, "b": 1})


def test_must_differ(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["fields"] = ["title", "url", "mirror", "flag"]
    schema_dict["types"] = {"title": "str", "url": "str", "mirror": "str", "flag": "int"}
    schema_dict["must_differ"] = [["url", "mirror"]]
    data, schema = write(
        tmp_path,
        [{"title": "T", "url": "https://a.example/1", "mirror": "https://a.example/1", "flag": 0}],
        schema_dict,
    )
    _, rep, *_ = validate(data, schema)
    assert rep.counts["fields_identical:url=mirror"] == 1
    assert rep.failed


# ======================================================================================
# quality checks
# ======================================================================================
def test_format_and_html_are_warnings(tmp_path):
    data, schema = write(tmp_path, [rec(url="ftp://a.example/1", title="A <b>bold</b> title")])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["format_invalid:url"] == 1
    assert rep.counts["html_tag:title"] == 1
    assert not rep.failed  # quality issues warn, they do not fail the run


def test_html_entity_is_flagged(tmp_path):
    data, schema = write(tmp_path, [rec(title="Steel &amp; Alloys")])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["html_entity:title"] == 1


def test_trailing_punctuation(tmp_path):
    data, schema = write(tmp_path, [rec(title="Smith, John .")])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["trailing_punctuation:title"] == 1


def test_attached_punctuation_is_kept(tmp_path):
    """'Smith.' is deliberate; only ' .' after whitespace is a parser artefact."""
    data, schema = write(tmp_path, [rec(title="Smith, John.")])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["trailing_punctuation:title"] == 0


def test_double_space_is_opt_in(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["double_space"] = True
    data, schema = write(tmp_path, [rec(title="Applied  Optics")], schema_dict)
    _, rep, *_ = validate(data, schema)
    assert rep.counts["double_space:title"] == 1
    assert not rep.failed


def test_custom_pattern_mismatch(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["patterns"] = {"title": r"^[A-Z]"}
    data, schema = write(tmp_path, [rec(title="lowercase start")], schema_dict)
    _, rep, *_ = validate(data, schema)
    assert rep.counts["pattern_mismatch:title"] == 1


def test_unknown_format_is_rejected_when_the_schema_loads(tmp_path):
    """A misspelled format must not silently disable the check it was supposed to run."""
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["title"], "formats": {"title": "not_a_format"}}, fh)
    with pytest.raises(ValueError) as exc:
        load_schema(str(schema_path))
    assert "not_a_format" in str(exc.value)
    assert "isbn" in str(exc.value)          # the message lists the valid names


def test_unknown_format_still_reported_per_record_for_hand_built_schemas(tmp_path):
    """load_schema is the gate, but the runtime guard stays for direct API callers."""
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["title"], "formats": {}}, fh)
    schema = load_schema(str(schema_path))
    schema["formats"] = {"title": "not_a_format"}   # bypasses validation on purpose
    data = write_jsonl(tmp_path / "d.jsonl", [{"title": "T"}])
    _, rep, *_ = validate(data, schema)
    assert rep.counts["unknown_format:title"] == 1


def test_unknown_type_name_is_rejected(tmp_path):
    """'integer' is not a type name here; accepting it would turn the check into a no-op."""
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["flag"], "types": {"flag": "integer"}}, fh)
    with pytest.raises(ValueError) as exc:
        load_schema(str(schema_path))
    assert "integer" in str(exc.value)


def test_invalid_regex_raises_a_readable_error_not_a_traceback(tmp_path):
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["title"], "patterns": {"title": "([unclosed"}}, fh)
    with pytest.raises(ValueError) as exc:
        load_schema(str(schema_path))
    assert "title" in str(exc.value)


def test_malformed_must_differ_pair_is_rejected(tmp_path):
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["a", "b"], "must_differ": [["a"]]}, fh)
    with pytest.raises(ValueError):
        load_schema(str(schema_path))


def test_check_schema_accepts_the_shipped_example():
    with open(os.path.join(REPO, "schema.example.json"), encoding="utf-8") as fh:
        check_schema(json.load(fh))


def test_load_schema_does_not_share_state_with_the_defaults(tmp_path):
    """A shallow copy of DEFAULT_SCHEMA would hand every run the same nested dicts."""
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["a"]}, fh)
    schema = load_schema(str(schema_path))
    assert schema["types"] is not DEFAULT_SCHEMA["types"]
    schema["types"]["a"] = "str"
    schema["min_fill"]["a"] = 50.0
    assert DEFAULT_SCHEMA["types"] == {}
    assert DEFAULT_SCHEMA["min_fill"] == {}


def test_a_missing_field_produces_exactly_one_finding(tmp_path):
    """One gap in the data is one problem, not three findings that eat the error budget."""
    schema_dict = {
        "fields": ["a", "b"],
        "types": {"b": "int"},
        "allowed_values": {"b": [0, 1]},
        "formats": {},
    }
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(schema_dict, fh)
    data = write_jsonl(tmp_path / "d.jsonl", [{"a": "x"}])
    _, rep, *_ = validate(data, load_schema(str(schema_path)))
    assert rep.counts["field_missing:b"] == 1
    assert rep.counts["type_mismatch:b"] == 0
    assert rep.counts["value_not_allowed:b"] == 0
    assert rep.total == 1


def test_a_present_null_is_still_type_checked(tmp_path):
    """Skipping absent fields must not also skip fields that are there and hold null."""
    schema_dict = {"fields": ["a", "b"], "types": {"b": "int"}}
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(schema_dict, fh)
    data = write_jsonl(tmp_path / "d.jsonl", [{"a": "x", "b": None}])
    _, rep, *_ = validate(data, load_schema(str(schema_path)))
    assert rep.counts["field_missing:b"] == 0
    assert rep.counts["type_mismatch:b"] == 1


def test_uniform_field_warning(tmp_path):
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1", flag=0),
        rec(url="https://a.example/2", flag=0),
        rec(url="https://a.example/3", flag=0),
    ])
    *_, uniform = validate(data, schema)
    assert "flag" in uniform
    assert uniform["flag"][0] == "0"


def test_uniform_warning_absent_when_values_vary(tmp_path):
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1", flag=0),
        rec(url="https://a.example/2", flag=1),
    ])
    *_, uniform = validate(data, schema)
    assert uniform == {}


def test_empty_value_is_not_counted_as_filled(tmp_path):
    data, schema = write(tmp_path, [rec(title="0")])
    _, _, fill, fill_pct, _ = validate(data, schema)
    assert fill["title"] == 0
    assert fill_pct["title"] == 0.0


def test_min_fill_threshold(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["min_fill"] = {"title": 100.0}
    data, schema = write(
        tmp_path,
        [rec(url="https://a.example/1"), rec(url="https://a.example/2", title="0")],
        schema_dict,
    )
    _, rep, *_ = validate(data, schema)
    assert rep.counts["fill_below_minimum:title"] == 1
    assert rep.failed


# ======================================================================================
# built-in formats
# ======================================================================================
@pytest.mark.parametrize("value", [
    "0306406152",          # ISBN-10, numeric check digit
    "155860832X",          # ISBN-10, X check digit
    "0-306-40615-2",       # hyphens are grouping only
    "0 306 40615 2",
    "9780306406157",       # ISBN-13
    "978-3-16-148410-0",
])
def test_isbn_accepts_valid_numbers(value):
    assert is_isbn(value)


@pytest.mark.parametrize("value", [
    "0306406153",          # ISBN-10 with a broken check digit
    "155860832A",          # only X is allowed as the tenth character
    "030640615X",          # X in the right place, wrong value
    "9780306406158",       # ISBN-13 with a broken check digit
    "978030640615",        # 12 digits
    "97803064061570",      # 14 digits
    "030640615",           # 9 digits
    "",
    "not-an-isbn",
    "X306406152",          # X may only appear as the check digit
])
def test_isbn_rejects_invalid_numbers(value):
    assert not is_isbn(value)


def test_isbn10_checksum_is_modulo_eleven():
    """Every valid ISBN-10 has weighted sum divisible by 11 - verify one by hand."""
    digits = "0306406152"
    total = sum((10 - i) * int(c) for i, c in enumerate(digits))
    assert total % 11 == 0
    assert is_isbn(digits)


def test_isbn13_checksum_is_modulo_ten():
    digits = "9780306406157"
    total = sum((3 if i % 2 else 1) * int(c) for i, c in enumerate(digits))
    assert total % 10 == 0
    assert is_isbn(digits)


@pytest.mark.parametrize("fmt,value", [
    ("issn", "0317-8471"),
    ("issn", "1050-124X"),
    ("uuid", "3f2504e0-4f89-41d3-9a0c-0305e82c3301"),
    ("iso_datetime", "2024-01-04T09:15:00Z"),
    ("iso_datetime", "2024-01-04 09:15:00"),
    ("iso_datetime", "2024-01-04T09:15:00+03:00"),
    ("iso_datetime", "2024-01-04T09:15:00.123456Z"),
    ("lang_code", "en"),
    ("lang_code", "tur"),
    ("non_negative_int_string", "0"),
    ("non_negative_int_string", "4210"),
    ("year", "2021"),
    ("doi", "10.1234/abcd.2021.001"),
])
def test_builtin_formats_accept(fmt, value):
    assert BUILTIN_FORMATS[fmt](value)


@pytest.mark.parametrize("fmt,value", [
    ("issn", "0317-847"),
    ("issn", "0317-847Y"),
    ("issn", "03178471"),
    ("uuid", "3f2504e0-4f89-41d3-9a0c-0305e82c330"),
    ("uuid", "3f2504e04f8941d39a0c0305e82c3301"),
    ("iso_datetime", "2024-01-04"),
    ("iso_datetime", "04/01/2024 09:15"),
    ("lang_code", "e"),
    ("lang_code", "engl"),
    ("lang_code", "e2"),
    ("non_negative_int_string", "-1"),
    ("non_negative_int_string", "007"),   # zero-padded ids belong to `digits`
    ("non_negative_int_string", "3.5"),
    ("non_negative_int_string", " 12"),
])
def test_builtin_formats_reject(fmt, value):
    assert not BUILTIN_FORMATS[fmt](value)


def test_zero_padded_id_passes_digits_but_not_non_negative_int_string():
    assert BUILTIN_FORMATS["digits"]("007")
    assert not BUILTIN_FORMATS["non_negative_int_string"]("007")


def test_isbn_format_through_the_validator(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["fields"] = ["title", "url", "isbn", "flag"]
    schema_dict["types"] = {"title": "str", "url": "str", "isbn": "str", "flag": "int"}
    schema_dict["formats"] = {"url": "url", "isbn": "isbn"}
    data, schema = write(tmp_path, [
        {"title": "T", "url": "https://a.example/1", "isbn": "9780306406157", "flag": 0},
        {"title": "T", "url": "https://a.example/2", "isbn": "9780306406158", "flag": 0},
    ], schema_dict)
    _, rep, *_ = validate(data, schema)
    assert rep.counts["format_invalid:isbn"] == 1


# ======================================================================================
# multiple inputs
# ======================================================================================
def test_duplicates_are_found_across_files(tmp_path):
    """Sharded harvests are where duplicates actually hide."""
    a = write_jsonl(tmp_path / "part-1.jsonl", [rec(url="https://a.example/1")])
    b = write_jsonl(tmp_path / "part-2.jsonl", [rec(url="https://a.example/1")])
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    schema = load_schema(str(schema_path))

    result = validate([a, b], schema)
    assert result.total == 2
    assert result.report.counts["duplicate:url"] == 1
    assert result.report.failed


def test_per_file_record_counts(tmp_path):
    a = write_jsonl(tmp_path / "part-1.jsonl", [rec(url="https://a.example/1")])
    b = write_jsonl(tmp_path / "part-2.jsonl", [
        rec(url="https://a.example/2"), rec(url="https://a.example/3")])
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    result = validate([a, b], load_schema(str(schema_path)))
    assert [count for _path, count in result.per_file] == [1, 2]
    assert result.label == "2 files"


def test_locations_are_labelled_per_file(tmp_path):
    a = write_jsonl(tmp_path / "part-1.jsonl", [rec(url="https://a.example/1")])
    b = write_jsonl(tmp_path / "part-2.jsonl", ["{broken"])
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    result = validate([a, b], load_schema(str(schema_path)))
    assert result.report.samples["invalid_json"] == ["part-2.jsonl:1"]


def test_expand_inputs_handles_globs_and_deduplicates(tmp_path):
    write_jsonl(tmp_path / "part-1.jsonl", [rec()])
    write_jsonl(tmp_path / "part-2.jsonl", [rec()])
    pattern = os.path.join(str(tmp_path), "part-*.jsonl")
    literal = os.path.join(str(tmp_path), "part-1.jsonl")
    paths = expand_inputs([pattern, literal])
    assert len(paths) == 2
    assert all(p.endswith(".jsonl") for p in paths)


def test_expand_inputs_keeps_literal_paths():
    assert expand_inputs("data.jsonl") == ["data.jsonl"]


# ======================================================================================
# robustness / UX
# ======================================================================================
def test_strict_promotes_warnings_to_critical(tmp_path):
    data, schema = write(tmp_path, [rec(title="A <b>bold</b> title")])
    _, rep, *_ = validate(data, schema)
    assert not rep.failed
    _, strict_rep, *_ = validate(data, schema, strict=True)
    assert strict_rep.counts["html_tag:title"] == 1
    assert strict_rep.failed


def test_max_errors_stops_early(tmp_path):
    data, schema = write(tmp_path, ["{broken"] * 10)
    result = validate(data, schema, max_errors=3)
    assert result.truncated
    assert result.report.total == 3


def test_run_is_not_truncated_when_under_the_limit(tmp_path):
    data, schema = write(tmp_path, [rec(url="https://a.example/%d" % i) for i in range(5)])
    result = validate(data, schema, max_errors=100)
    assert not result.truncated
    assert result.total == 5


def test_progress_lines_are_written_to_the_given_stream(tmp_path):
    data, schema = write(tmp_path, [rec(url="https://a.example/%d" % i) for i in range(6)])
    stream = io.StringIO()
    validate(data, schema, progress=True, progress_every=2, progress_stream=stream)
    lines = [ln for ln in stream.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 3
    assert "rec/s" in lines[0]


# ======================================================================================
# baseline / drift
# ======================================================================================
def test_drift_flags_a_dropped_fill_rate():
    drift = compute_drift({"abstract": 98.0}, {"abstract": 61.0}, 5.0)
    assert drift == [{"field": "abstract", "baseline_pct": 98.0,
                      "current_pct": 61.0, "drop_pct": 37.0}]


def test_drift_ignores_small_movement():
    assert compute_drift({"abstract": 98.0}, {"abstract": 95.0}, 5.0) == []


def test_drift_ignores_improvements():
    assert compute_drift({"abstract": 40.0}, {"abstract": 90.0}, 5.0) == []


def test_drift_treats_a_vanished_field_as_zero():
    drift = compute_drift({"abstract": 90.0}, {}, 5.0)
    assert drift[0]["current_pct"] == 0.0
    assert drift[0]["drop_pct"] == 90.0


def test_drift_fails_the_run(tmp_path):
    """The dangerous case: the parser stops finding a field and everything else still passes."""
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1", title="0"),
        rec(url="https://a.example/2", title="0"),
        rec(url="https://a.example/3", title="Real title"),
        rec(url="https://a.example/4", title="Another title"),
    ], schema_dict)
    result = validate(data, schema, baseline={"fill_rate_pct": {"title": 100.0}},
                      drift_threshold=5.0)
    assert result.fill_pct["title"] == 50.0
    assert result.report.counts["fill_rate_drop:title"] == 1
    assert result.report.failed
    assert result.drift[0]["drop_pct"] == 50.0


def test_baseline_round_trips_through_the_json_summary(tmp_path):
    data, schema = write(tmp_path, [rec(url="https://a.example/1")])
    result = validate(data, schema)
    summary_path = tmp_path / "summary.json"
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(build_summary(result), fh)
    baseline = load_baseline(str(summary_path))
    assert baseline["fill_rate_pct"]["title"] == 100.0
    assert baseline["records"] == 1


def test_baseline_rejects_a_file_without_fill_rates(tmp_path):
    bad = tmp_path / "bad.json"
    with open(bad, "w", encoding="utf-8") as fh:
        json.dump({"records": 5}, fh)
    with pytest.raises(ValueError):
        load_baseline(str(bad))


# ======================================================================================
# record counts - the check for the failure that is invisible per record
# ======================================================================================
def test_record_drop_flags_a_shrinking_dataset():
    drop = compute_record_drop(100000, 73000, 5.0)
    assert drop["drop_pct"] == 27.0
    assert drop["baseline_records"] == 100000
    assert drop["current_records"] == 73000


def test_record_drop_ignores_small_movement_and_growth():
    assert compute_record_drop(100000, 98000, 5.0) is None
    assert compute_record_drop(100000, 140000, 5.0) is None


def test_record_drop_without_a_baseline_is_silent():
    assert compute_record_drop(None, 10, 5.0) is None
    assert compute_record_drop(0, 10, 5.0) is None


def test_a_shrunken_run_fails_even_though_every_record_is_valid(tmp_path):
    """Every surviving record passes every check. Only the count knows something went wrong."""
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    data, schema = write(
        tmp_path, [rec(url="https://a.example/%d" % i) for i in range(6)], schema_dict)
    result = validate(data, schema, baseline={"fill_rate_pct": {}, "records": 10})
    assert not result.report.counts["fill_rate_drop"]
    assert result.report.counts["record_count_drop"] == 1
    assert result.record_drop["drop_pct"] == 40.0
    assert result.report.failed


def test_an_empty_result_set_fails(tmp_path):
    """A file with no records passes every per-record check by construction. It must not PASS."""
    data, schema = write(tmp_path, [])
    result = validate(data, schema)
    assert result.total == 0
    assert result.report.counts["no_records"] == 1
    assert result.verdict == "FAIL"


def test_min_records_floor_from_the_schema(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["min_records"] = 5
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1"), rec(url="https://a.example/2")], schema_dict)
    result = validate(data, schema)
    assert result.report.counts["too_few_records"] == 1
    assert result.report.failed


def test_min_records_argument_overrides_the_schema(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["min_records"] = 500
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1"), rec(url="https://a.example/2")], schema_dict)
    assert validate(data, schema, min_records=2).report.counts["too_few_records"] == 0
    assert validate(data, schema, min_records=3).report.counts["too_few_records"] == 1


def test_a_truncated_run_does_not_invent_dataset_wide_findings(tmp_path):
    """--max-errors reads a prefix. Fill rates, drift and record counts are meaningless on it."""
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["min_fill"] = {"title": 99.0}
    schema_dict["min_records"] = 1000
    data, schema = write(tmp_path, ["{broken"] * 5 + [json.dumps(rec())], schema_dict)
    result = validate(data, schema, max_errors=2,
                      baseline={"fill_rate_pct": {"title": 100.0}, "records": 500})
    assert result.truncated
    assert result.report.counts["fill_rate_drop:title"] == 0
    assert result.report.counts["fill_below_minimum:title"] == 0
    assert result.report.counts["record_count_drop"] == 0
    assert result.report.counts["no_records"] == 0
    assert result.report.counts["too_few_records"] == 0
    assert result.report.total == 2          # only the two invalid_json findings it actually saw


# ======================================================================================
# schema inference
# ======================================================================================
def test_infer_schema_keeps_field_order():
    schema = infer_schema([INFER_FIXTURE])
    assert schema["fields"] == [
        "record_id", "title", "language", "year", "isbn", "issn",
        "pages", "open_access", "source_url", "updated_at",
    ]


def test_infer_schema_detects_the_empty_value_convention():
    schema = infer_schema([INFER_FIXTURE])
    assert schema["empty_value"] == "0"


def test_detect_empty_value_prefers_the_widest_convention(tmp_path):
    data = write_jsonl(tmp_path / "d.jsonl", [
        {"a": "N/A", "b": "N/A", "c": "0"},
        {"a": "N/A", "b": "N/A", "c": "x"},
    ])
    schema = infer_schema([data])
    assert schema["empty_value"] == "N/A"


def test_infer_schema_falls_back_to_empty_string(tmp_path):
    data = write_jsonl(tmp_path / "d.jsonl", [{"a": "x"}, {"a": "y"}])
    schema = infer_schema([data])
    assert schema["empty_value"] == ""


def test_infer_schema_detects_formats():
    formats = infer_schema([INFER_FIXTURE])["formats"]
    assert formats["record_id"] == "uuid"
    assert formats["isbn"] == "isbn"
    assert formats["issn"] == "issn"
    assert formats["source_url"] == "url"
    assert formats["updated_at"] == "iso_datetime"
    assert formats["language"] == "lang_code"
    assert formats["year"] == "year"          # more specific than digits
    assert formats["pages"] == "non_negative_int_string"
    assert "title" not in formats


def test_infer_schema_types_skip_mixed_fields(tmp_path):
    data = write_jsonl(tmp_path / "d.jsonl", [
        {"clean": "a", "mixed": 1},
        {"clean": "b", "mixed": "two"},
    ])
    schema = infer_schema([data])
    assert schema["types"]["clean"] == "str"
    assert "mixed" not in schema["types"]
    assert any("Mixed types" in note for note in schema["_notes"])


def test_infer_schema_proposes_unique_and_uniform_candidates():
    schema = infer_schema([INFER_FIXTURE])
    assert "record_id" in schema["unique"]
    assert "source_url" in schema["unique"]
    assert "language" not in schema["unique"]
    assert "language" in schema["uniform_warn"]
    assert "open_access" in schema["uniform_warn"]
    assert "title" not in schema["uniform_warn"]


def test_infer_schema_respects_the_sample_size(tmp_path):
    data = write_jsonl(tmp_path / "d.jsonl", [{"a": i} for i in range(50)])
    schema = infer_schema([data], sample=10)
    assert any("Sampled 10 record(s)" in note for note in schema["_notes"])


def test_infer_schema_samples_across_multiple_files(tmp_path):
    a = write_jsonl(tmp_path / "p1.jsonl", [{"a": "1"}])
    b = write_jsonl(tmp_path / "p2.jsonl", [{"a": "2", "b": "x"}])
    schema = infer_schema([a, b])
    assert schema["fields"] == ["a", "b"]
    assert any("2 file(s)" in note for note in schema["_notes"])


def test_infer_schema_output_is_a_usable_schema(tmp_path):
    """The point of the feature: infer, save, validate - with no hand editing in between."""
    inferred = infer_schema([INFER_FIXTURE])
    schema_path = tmp_path / "inferred.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(inferred, fh)
    schema = load_schema(str(schema_path))
    result = validate([INFER_FIXTURE], schema)
    assert result.total == 12
    assert not result.report.failed


def test_infer_schema_ignores_broken_lines(tmp_path):
    data = write_jsonl(tmp_path / "d.jsonl", ["{broken", json.dumps({"a": "x"})])
    schema = infer_schema([data])
    assert schema["fields"] == ["a"]
    assert any("unparseable" in note for note in schema["_notes"])


def test_detect_empty_value_does_not_confuse_zero_and_false(tmp_path):
    """0, False and "0" are three different things; a Counter keyed on value alone merges them."""
    data = write_jsonl(tmp_path / "d.jsonl", [
        {"n": 0, "b": False, "s": "0"},
        {"n": 1, "b": True, "s": "x"},
    ])
    _order, stats, _records, _flags = collect_stats([data])
    assert stats["n"].values[("int", 0)] == 1
    assert stats["b"].values[("bool", False)] == 1
    assert stats["s"].values[("str", "0")] == 1
    marker, cells, fields = detect_empty_value(stats)
    assert marker == "0"
    assert (cells, fields) == (1, 1)


# ======================================================================================
# report and CLI
# ======================================================================================
def test_report_contains_findings_and_fill_rates(tmp_path):
    data, schema = write(tmp_path, [rec(), rec()])
    result = validate(data, schema)
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    text = report_path.read_text(encoding="utf-8")
    assert "**FAIL**" in text
    assert "duplicate:url" in text
    assert "## Fill rates" in text


def test_report_lists_every_input_file(tmp_path):
    a = write_jsonl(tmp_path / "part-1.jsonl", [rec(url="https://a.example/1")])
    b = write_jsonl(tmp_path / "part-2.jsonl", [rec(url="https://a.example/2")])
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    schema = load_schema(str(schema_path))
    result = validate([a, b], schema)
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    text = report_path.read_text(encoding="utf-8")
    assert "## Files" in text
    assert "part-1.jsonl" in text and "part-2.jsonl" in text


def test_report_shows_the_drift_table(tmp_path):
    data, schema = write(tmp_path, [rec(title="0"), rec(url="https://a.example/2")])
    result = validate(data, schema, baseline={"fill_rate_pct": {"title": 100.0}})
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    assert "Fill-rate drift vs baseline" in report_path.read_text(encoding="utf-8")


def test_report_shows_the_record_count_table(tmp_path):
    data, schema = write(tmp_path, [rec(url="https://a.example/%d" % i) for i in range(4)])
    result = validate(data, schema, baseline={"fill_rate_pct": {}, "records": 10})
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    text = report_path.read_text(encoding="utf-8")
    assert "## Record count vs baseline" in text
    assert "| 10 | 4 | -60.0% |" in text


def test_report_shows_the_uniform_warning_section(tmp_path):
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1"), rec(url="https://a.example/2")])
    result = validate(data, schema)
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    text = report_path.read_text(encoding="utf-8")
    assert "Uniform field warning" in text
    assert "**flag**" in text
    assert "passing, but review them manually" in text


def test_report_says_so_when_nothing_is_wrong(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    data, schema = write(tmp_path, [
        rec(url="https://a.example/1", flag=0), rec(url="https://a.example/2", flag=1)],
        schema_dict)
    result = validate(data, schema)
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    text = report_path.read_text(encoding="utf-8")
    assert "No issues found." in text
    assert "## Result: PASS" in text


def test_report_marks_a_partial_run(tmp_path):
    data, schema = write(tmp_path, ["{broken"] * 10)
    result = validate(data, schema, max_errors=3)
    report_path = tmp_path / "QC_REPORT.md"
    write_report(str(report_path), result, schema)
    assert "Partial run" in report_path.read_text(encoding="utf-8")


def test_main_returns_zero_on_a_clean_file(tmp_path):
    data, _ = write(tmp_path, [rec(url="https://a.example/1"), rec(url="https://a.example/2")])
    code = main(["--input", data,
                 "--schema", str(tmp_path / "schema.json"),
                 "--report", str(tmp_path / "r.md"),
                 "--json-out", str(tmp_path / "s.json"),
                 "--quiet"])
    assert code == 0
    summary = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert summary["records"] == 2
    assert summary["verdict"] == "PASS"


def test_main_returns_one_on_failure(tmp_path):
    data, _ = write(tmp_path, [rec(), rec()])
    code = main(["--input", data,
                 "--schema", str(tmp_path / "schema.json"),
                 "--report", str(tmp_path / "r.md"),
                 "--quiet"])
    assert code == 1


def test_main_returns_two_when_the_input_is_missing(tmp_path):
    code = main(["--input", str(tmp_path / "nope.jsonl"),
                 "--report", str(tmp_path / "r.md")])
    assert code == 2


def test_main_returns_two_when_a_glob_matches_nothing(tmp_path):
    code = main(["--input", str(tmp_path / "*.jsonl"),
                 "--report", str(tmp_path / "r.md")])
    assert code == 2


def test_main_writes_an_inferred_schema_file(tmp_path):
    out = tmp_path / "schema.json"
    code = main(["--infer-schema", "--input", INFER_FIXTURE, "--schema-out", str(out)])
    assert code == 0
    schema = json.loads(out.read_text(encoding="utf-8"))
    assert schema["fields"][0] == "record_id"
    assert schema["_notes"]


def test_main_accepts_repeated_input_flags(tmp_path):
    a = write_jsonl(tmp_path / "part-1.jsonl", [rec(url="https://a.example/1")])
    b = write_jsonl(tmp_path / "part-2.jsonl", [rec(url="https://a.example/1")])
    with open(tmp_path / "schema.json", "w", encoding="utf-8") as fh:
        json.dump(BASE_SCHEMA, fh)
    code = main(["--input", a, "--input", b,
                 "--schema", str(tmp_path / "schema.json"),
                 "--report", str(tmp_path / "r.md"),
                 "--json-out", str(tmp_path / "s.json"),
                 "--quiet"])
    assert code == 1  # the duplicate lives across the two files
    summary = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert summary["records"] == 2
    assert summary["findings"]["duplicate:url"] == 1


def test_main_reports_drift_against_a_previous_summary(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    with open(tmp_path / "schema.json", "w", encoding="utf-8") as fh:
        json.dump(schema_dict, fh)
    schema_arg = str(tmp_path / "schema.json")

    first = write_jsonl(tmp_path / "run1.jsonl", [
        rec(url="https://a.example/1"), rec(url="https://a.example/2")])
    assert main(["--input", first, "--schema", schema_arg,
                 "--report", str(tmp_path / "r1.md"),
                 "--json-out", str(tmp_path / "s1.json"), "--quiet"]) == 0

    second = write_jsonl(tmp_path / "run2.jsonl", [
        rec(url="https://a.example/1", title="0"), rec(url="https://a.example/2", title="0")])
    code = main(["--input", second, "--schema", schema_arg,
                 "--report", str(tmp_path / "r2.md"),
                 "--json-out", str(tmp_path / "s2.json"),
                 "--baseline", str(tmp_path / "s1.json"), "--quiet"])
    assert code == 1
    summary = json.loads((tmp_path / "s2.json").read_text(encoding="utf-8"))
    assert summary["drift"][0]["field"] == "title"
    assert summary["findings"]["fill_rate_drop:title"] == 1


def test_main_returns_two_on_an_unreadable_baseline(tmp_path):
    data, _ = write(tmp_path, [rec()])
    code = main(["--input", data,
                 "--schema", str(tmp_path / "schema.json"),
                 "--report", str(tmp_path / "r.md"),
                 "--baseline", str(tmp_path / "missing.json"), "--quiet"])
    assert code == 2


def test_summary_records_the_files_that_were_read(tmp_path):
    data, schema = write(tmp_path, [rec()])
    summary = build_summary(validate(data, schema))
    assert summary["files"] == [data]
    assert summary["per_file_records"][data] == 1
    assert summary["truncated"] is False


def test_summary_is_json_serialisable(tmp_path):
    data, schema = write(tmp_path, [rec(url="https://a.example/1")])
    result = validate(data, schema, baseline={"fill_rate_pct": {"title": 100.0}, "records": 99})
    text = json.dumps(build_summary(result))
    assert json.loads(text)["record_drop"]["baseline_records"] == 99


def test_main_returns_two_on_an_unreadable_schema(tmp_path):
    data = write_jsonl(tmp_path / "d.jsonl", [rec()])
    bad = tmp_path / "bad_schema.json"
    with open(bad, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["title"], "formats": {"title": "nope"}}, fh)
    code = main(["--input", data, "--schema", str(bad),
                 "--report", str(tmp_path / "r.md"), "--quiet"])
    assert code == 2


def test_main_runs_without_a_schema(tmp_path):
    """No --schema means JSON-level and quality checks only, and it must not crash."""
    data = write_jsonl(tmp_path / "d.jsonl", [{"title": "A <b>bold</b> title"}])
    code = main(["--input", data, "--report", str(tmp_path / "r.md"),
                 "--json-out", str(tmp_path / "s.json"), "--quiet"])
    assert code == 0
    summary = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert summary["findings"]["html_tag:title"] == 1


def test_main_strict_turns_a_warning_into_a_failure(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    data, _ = write(tmp_path, [
        rec(url="https://a.example/1", title="A <b>bold</b> title"),
        rec(url="https://a.example/2", flag=1)], schema_dict)
    args = ["--input", data, "--schema", str(tmp_path / "schema.json"),
            "--report", str(tmp_path / "r.md"), "--quiet"]
    assert main(args) == 0
    assert main(args + ["--strict"]) == 1


def test_main_min_records_flag(tmp_path):
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    data, _ = write(tmp_path, [
        rec(url="https://a.example/1", flag=0), rec(url="https://a.example/2", flag=1)],
        schema_dict)
    args = ["--input", data, "--schema", str(tmp_path / "schema.json"),
            "--report", str(tmp_path / "r.md"), "--quiet"]
    assert main(args) == 0
    assert main(args + ["--min-records", "3"]) == 1


def test_main_max_errors_reports_a_partial_run(tmp_path, capsys):
    data, _ = write(tmp_path, ["{broken"] * 20)
    code = main(["--input", data, "--schema", str(tmp_path / "schema.json"),
                 "--report", str(tmp_path / "r.md"),
                 "--json-out", str(tmp_path / "s.json"), "--max-errors", "4"])
    assert code == 1
    assert "partial" in capsys.readouterr().out
    summary = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert summary["truncated"] is True


def test_main_writes_the_inferred_schema_to_stdout(tmp_path, capsys):
    code = main(["--infer-schema", "--input", INFER_FIXTURE])
    assert code == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["fields"][0] == "record_id"
    assert schema["_generated_by"].startswith("jsonl-qc")


def test_main_version_flag_prints_the_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_main_quiet_leaves_exactly_one_parseable_line_on_stdout(tmp_path, capsys):
    """--quiet piped into another tool must not have progress or findings mixed in."""
    schema_dict = dict(BASE_SCHEMA)
    schema_dict["uniform_warn"] = []
    data, _ = write(tmp_path, [
        rec(url="https://a.example/%d" % i, flag=i % 2) for i in range(4)], schema_dict)
    main(["--input", data, "--schema", str(tmp_path / "schema.json"),
          "--report", str(tmp_path / "r.md"), "--progress", "--quiet"])
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert out[0].startswith("[PASS]")
    assert "rec/s" not in out[0]


def test_progress_output_never_reaches_stdout(tmp_path, capsys):
    """The progress stream defaults to stderr; validate() must not print to stdout."""
    data, schema = write(tmp_path, [rec(url="https://a.example/%d" % i) for i in range(6)])
    validate(data, schema, progress=True, progress_every=2)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("rec/s") == 3


def test_main_sample_errors_limits_the_recorded_examples(tmp_path):
    data, _ = write(tmp_path, ["{broken"] * 10)
    main(["--input", data, "--schema", str(tmp_path / "schema.json"),
          "--report", str(tmp_path / "r.md"),
          "--json-out", str(tmp_path / "s.json"),
          "--sample-errors", "1", "--quiet"])
    text = (tmp_path / "r.md").read_text(encoding="utf-8")
    assert "| CRITICAL | `invalid_json` | 10 | 1 |" in text


# ======================================================================================
# the documentation is part of the deliverable, so it is tested like one
# ======================================================================================
def read_doc(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md"])
def test_every_documented_cli_flag_exists(doc):
    text = read_doc(doc)
    real = {action.option_strings[0] for action in build_parser()._actions
            if action.option_strings}
    documented = set(re.findall(r"`(--[a-z-]+)[ `]", text))
    assert documented, "no flags found in " + doc
    assert documented <= real, "documented but missing: {}".format(sorted(documented - real))


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md"])
def test_every_cli_flag_is_documented(doc):
    text = read_doc(doc)
    real = {action.option_strings[0] for action in build_parser()._actions
            if action.option_strings and action.option_strings[0] != "-h"}
    missing = [flag for flag in real if "`{}".format(flag) not in text]
    assert not missing, "undocumented flags in {}: {}".format(doc, sorted(missing))


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md"])
def test_every_builtin_format_is_documented(doc):
    text = read_doc(doc)
    missing = [name for name in BUILTIN_FORMATS if "`{}`".format(name) not in text]
    assert not missing, "undocumented formats in {}: {}".format(doc, sorted(missing))


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md"])
def test_the_critical_check_list_matches_the_code(doc):
    text = read_doc(doc)
    missing = [name for name in CRITICAL_CHECKS if "`{}`".format(name) not in text]
    assert not missing, "critical checks missing from {}: {}".format(doc, sorted(missing))


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md"])
def test_every_documented_schema_key_exists(doc):
    text = read_doc(doc)
    known = set(DEFAULT_SCHEMA) | {"_notes", "_generated_by"}
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", text, re.MULTILINE))
    unknown = documented - known - set(BUILTIN_FORMATS)
    assert not unknown, "documented but not a real schema key: {}".format(sorted(unknown))


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md"])
def test_readmes_cross_link_each_other(doc):
    text = read_doc(doc)
    other = "README.md" if doc.endswith(".tr.md") else "README.tr.md"
    assert "({})".format(other) in text


@pytest.mark.parametrize("doc", ["README.md", "README.tr.md", "CONTRIBUTING.md"])
def test_internal_links_resolve(doc):
    text = read_doc(doc)
    for target in re.findall(r"\]\((?!https?://)([^)#]+)\)", text):
        assert os.path.exists(os.path.join(REPO, target)), \
            "{} links to missing file {}".format(doc, target)


def test_format_priority_covers_every_builtin_format():
    """A format missing from FORMAT_PRIORITY can never be inferred, silently."""
    assert set(FORMAT_PRIORITY) == set(BUILTIN_FORMATS)


def test_type_map_covers_every_documented_type():
    assert set(TYPE_MAP) == {"str", "int", "float", "bool", "list", "dict"}


# ======================================================================================
# the property the README claims: peak memory does not track file size
# ======================================================================================
def _write_bulk(path, count):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for i in range(count):
            fh.write(json.dumps({"id": "id-%08d" % i,
                                 "title": "Record number %d" % i,
                                 "lang": "eng"}))
            fh.write("\n")
    return str(path)


def test_peak_memory_does_not_grow_with_record_count(tmp_path):
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["id", "title", "lang"],
                   "types": {"id": "str", "title": "str", "lang": "str"},
                   "formats": {"lang": "lang_code"},
                   "uniform_warn": ["lang"]}, fh)

    def peak_for(count):
        path = _write_bulk(tmp_path / ("bulk-%d.jsonl" % count), count)
        schema = load_schema(str(schema_path))
        tracemalloc.start()
        try:
            result = validate(path, schema)
            assert result.total == count
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small = peak_for(2000)
    large = peak_for(20000)
    # Ten times the records must not cost meaningfully more memory. The bound is deliberately
    # loose - the point is that peak does not scale with input size, not an exact byte count.
    assert large < small * 2, "peak grew from {} to {} bytes".format(small, large)


def test_unique_is_the_one_check_that_is_allowed_to_grow(tmp_path):
    """The documented exception: `unique` keeps a set, so it is opt-in per field."""
    schema_path = tmp_path / "schema.json"
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump({"fields": ["id", "title", "lang"], "unique": ["id"]}, fh)
    path = _write_bulk(tmp_path / "bulk.jsonl", 5000)
    tracemalloc.start()
    try:
        validate(path, load_schema(str(schema_path)))
        with_unique = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert with_unique > 5000 * 8      # the set really is holding one entry per record


# ======================================================================================
# small helpers
# ======================================================================================
@pytest.mark.parametrize("value,marker,expected", [
    (None, "0", True),
    ("", "0", True),
    ("0", "0", True),
    ("N/A", "N/A", True),
    ("0", "N/A", False),
    (0, "0", False),          # an integer zero is a real value, not a missing marker
    (False, "0", False),
    ("text", "0", False),
    ([], "0", False),
])
def test_is_empty(value, marker, expected):
    assert is_empty(value, marker) is expected


def test_result_unpacks_as_the_five_tuple_and_exposes_the_extras(tmp_path):
    data, schema = write(tmp_path, [rec(url="https://a.example/1")])
    result = validate(data, schema)
    total, report, fill, fill_pct, uniform = result
    assert total == 1
    assert report is result.report
    assert fill is result.fill and fill_pct is result.fill_pct and uniform is result.uniform
    assert result.verdict == "PASS"
    assert result.label == data
    assert result.elapsed >= 0
    assert result.records_per_sec >= 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
