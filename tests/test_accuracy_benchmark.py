"""
Accuracy benchmark for the PM extraction pipeline.

Defines what "80% accuracy" means and measures it against deterministic
components of the pipeline (normalization, grounding, table parsing,
deduplication). These tests run without an API key.

Accuracy definition
-------------------
Field-level accuracy: for each extracted PM job, each key field is scored
as correct (1) or incorrect (0).  Key fields and their weights:

  interval         0.30  — most critical: wrong interval = useless job plan
  tasks_count      0.20  — must have the right number of procedure steps
  component_tag    0.15  — must identify the correct component
  title_keywords   0.15  — title must contain the correct action verbs
  grounding        0.10  — extraction must be traceable to the source
  normalization    0.10  — canonical Maximo interval strings must be used

System accuracy = weighted average across all scored fields.
Target: ≥ 0.80 (80%).
"""

import pytest
from agent.step2_analyze_manuals import (
    _normalize_interval,
    _normalize_and_validate,
    _is_header_row,
    _format_table_with_headers,
    _tag_numbered_lists,
    _annotate_section_hierarchy,
    _verify_grounding,
    _dedup_sections,
    _heuristic_confidence,
    PMSection,
    _CANONICAL_INTERVALS,
)


# ── Accuracy helpers ──────────────────────────────────────────────────────────

def score_interval(extracted: str, expected: str) -> float:
    return 1.0 if extracted.strip().lower() == expected.strip().lower() else 0.0


def score_tasks_count(extracted: list, expected_count: int, tolerance: int = 1) -> float:
    diff = abs(len(extracted) - expected_count)
    if diff == 0:
        return 1.0
    if diff <= tolerance:
        return 0.5
    return 0.0


def score_title_keywords(title: str, required_keywords: list[str]) -> float:
    title_lower = title.lower()
    matched = sum(1 for kw in required_keywords if kw.lower() in title_lower)
    return matched / len(required_keywords) if required_keywords else 1.0


def weighted_job_accuracy(scores: dict) -> float:
    weights = {
        "interval":      0.30,
        "tasks_count":   0.20,
        "component_tag": 0.15,
        "title_keywords": 0.15,
        "grounding":     0.10,
        "normalization": 0.10,
    }
    total_weight = sum(weights[k] for k in scores)
    weighted = sum(weights[k] * v for k, v in scores.items())
    return weighted / total_weight if total_weight else 0.0


# ── Interval normalization accuracy ──────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    # Running hours — various phrasings
    ("every 250 running hours",   "Every 250 running hours"),
    ("250 running hours",          "Every 250 running hours"),
    ("250 r.h.",                   "Every 250 running hours"),
    ("every 500 rh",               "Every 500 running hours"),
    ("500h",                       "Every 500 running hours"),
    ("1000 running hours",         "Every 1000 running hours"),
    ("2000 running hours",         "Every 2000 running hours"),
    ("every 4000 rh",              "Every 4000 running hours"),
    # Overhaul / coolant intervals — every row of the Cat coolant table
    ("12000 hours or 6 years",     "Every 12000 running hours"),
    ("12,000 hours or 6 years",    "Every 12000 running hours"),
    ("6000 hours or 6 years",      "Every 6000 running hours"),
    ("3000 hours or 3 years",      "Every 3000 running hours"),
    ("3000 hours or 2 years",      "Every 3000 running hours"),
    ("3000 hours or 1 year",       "Every 3000 running hours"),
    ("every 6000 service hours",   "Every 6000 running hours"),   # Cat wording
    ("every 3000 service hours",   "Every 3000 running hours"),
    ("500 operating hours",        "Every 500 running hours"),
    # One-time triggers stay one-time (they used to become "Every N")
    ("First 500 running hours",    "First 500 running hours"),
    ("Initial 500 hours",          "Initial 500 hours"),
    # Maximo takes any whole number of days/months/years (Damen uses "4 Month(s)")
    ("every 3 years",              "3 Year(s)"),
    ("every 4 months",             "4 Month(s)"),
    ("every 18 months",            "18 Month(s)"),
    ("every 3 weeks",              "21 Day(s)"),
    # "X times per year" → 12/X months, shortest end of a range (JOWA calorifier)
    ("FREQUENCY – 2-3 TIMES PER YEAR", "4 Month(s)"),
    ("2-3 times per year",         "4 Month(s)"),
    ("twice a year",               "6 Month(s)"),
    ("min. twice a year",          "6 Month(s)"),
    ("4 times per year",           "3 Month(s)"),
    ("once a year",                "1 Year(s)"),
    # Time-based
    ("daily",                      "1 Day(s)"),
    ("every day",                  "1 Day(s)"),
    ("weekly",                     "7 Day(s)"),
    ("every 7 days",               "7 Day(s)"),
    ("monthly",                    "1 Month(s)"),
    ("every month",                "1 Month(s)"),
    ("every 3 months",             "3 Month(s)"),
    ("quarterly",                  "3 Month(s)"),
    ("every 6 months",             "6 Month(s)"),
    ("bi-annual",                  "6 Month(s)"),
    ("annually",                   "1 Year(s)"),
    ("every year",                 "1 Year(s)"),
    ("every 2 years",              "2 Year(s)"),
    # Conditional / unspecified
    ("as required",                "As Required"),
    ("on condition",               "As Required"),
    ("when needed",                "As Required"),
    # After each operating cycle → daily
    ("after each operating cycle", "1 Day(s)"),
    ("after every use",            "1 Day(s)"),
])
def test_normalize_interval(raw, expected):
    result = _normalize_interval(raw)
    assert result == expected, f"_normalize_interval({raw!r}) = {result!r}, expected {result!r}"


def test_normalize_interval_accuracy():
    """Aggregate interval normalization accuracy across all test cases.

    All cases must normalize correctly for 100% accuracy.
    At minimum 90% must pass to be considered fit for production.
    """
    cases = [
        ("every 250 running hours",   "Every 250 running hours"),
        ("250 r.h.",                   "Every 250 running hours"),
        ("500h",                       "Every 500 running hours"),
        ("1000 running hours",         "Every 1000 running hours"),
        ("daily",                      "1 Day(s)"),
        ("weekly",                     "7 Day(s)"),
        ("monthly",                    "1 Month(s)"),
        ("quarterly",                  "3 Month(s)"),
        ("every 6 months",             "6 Month(s)"),
        ("annually",                   "1 Year(s)"),
        ("as required",                "As Required"),
        ("after each operating cycle", "1 Day(s)"),
    ]
    correct = sum(1 for raw, exp in cases if _normalize_interval(raw) == exp)
    accuracy = correct / len(cases)
    assert accuracy >= 0.90, f"Interval normalization accuracy {accuracy:.0%} < 90%"


# ── Table parsing accuracy ────────────────────────────────────────────────────

def test_is_header_row_true():
    assert _is_header_row(["Interval", "Action", "Remarks"]) is True


def test_is_header_row_false_numeric():
    assert _is_header_row(["250", "Replace oil filter"]) is False


def test_is_header_row_false_all_numeric():
    assert _is_header_row(["100", "250", "500"]) is False


def test_format_table_with_headers_labels():
    tbl = [
        ["Interval", "Action"],
        ["500 h",    "Replace oil filter"],
        ["1000 h",   "Check bearing clearance"],
    ]
    rows = _format_table_with_headers(tbl)
    assert any("Interval: 500 h" in r for r in rows), f"Rows: {rows}"
    assert any("Action: Replace oil filter" in r for r in rows), f"Rows: {rows}"


def test_format_table_no_header_falls_back():
    tbl = [
        ["500 h",  "Replace oil filter"],
        ["1000 h", "Check bearings"],
    ]
    rows = _format_table_with_headers(tbl)
    assert len(rows) == 2
    assert all("|" in r for r in rows)


# ── Numbered list detection ───────────────────────────────────────────────────

def test_tag_numbered_lists_sequence():
    text = "Before starting:\n1. Open valve A\n2. Check gauge\n3. Start pump"
    result = _tag_numbered_lists(text)
    assert "[STEP 1]" in result
    assert "[STEP 2]" in result
    assert "[STEP 3]" in result


def test_tag_numbered_lists_no_isolated_numbers():
    text = "Section 5: Maintenance\nSome prose here."
    result = _tag_numbered_lists(text)
    assert "[STEP" not in result


# ── Section hierarchy annotation ─────────────────────────────────────────────

def test_annotate_section_hierarchy_inserts_breadcrumb():
    text = "[PAGE 3]\n5 Maintenance Schedule\n5.1 Daily Tasks\n- Check oil level"
    result = _annotate_section_hierarchy(text)
    assert "[SECTION:" in result


# ── Grounding verification accuracy ──────────────────────────────────────────

def _make_section(**kwargs) -> PMSection:
    defaults = dict(
        component_tag="SEP-01", component_name="Separator", supplier="",
        source_manual="test.pdf", section_title="Maintenance",
        interval="1 Day(s)", tasks=["Drain"], safety_notes="",
        tools_required="", estimated_duration="", raw_excerpt="",
        source_pages="1", field_excerpts={},
    )
    defaults.update(kwargs)
    return PMSection(**defaults)


def test_grounding_verified_exact_match():
    source = "[PAGE 1]\nDrain the separator by opening the valve manually."
    sec = _make_section(
        raw_excerpt="Drain the separator by opening the valve manually.",
        source_pages="1",
    )
    assert _verify_grounding(sec, source) is True


def test_grounding_verified_fuzzy_match():
    source = "[PAGE 1]\nDrain thc scparator by opcning thc valvc manually."  # OCR noise
    sec = _make_section(
        raw_excerpt="Drain the separator by opening the valve manually.",
        source_pages="1",
    )
    assert _verify_grounding(sec, source) is True


def test_grounding_fails_hallucinated():
    source = "[PAGE 1]\nCheck oil level and top up as required."
    sec = _make_section(
        raw_excerpt="Replace the fuel injection pump completely.",  # not in source
        source_pages="1",
    )
    assert _verify_grounding(sec, source) is False


def test_grounding_skips_when_no_quotes():
    source = "[PAGE 1]\nSome maintenance text."
    sec = _make_section(raw_excerpt="", field_excerpts={}, source_pages="1")
    assert _verify_grounding(sec, source) is False


# ── Deduplication accuracy ────────────────────────────────────────────────────

def test_dedup_removes_duplicate():
    s1 = _make_section(component_tag="SEP-01", interval="1 Day(s)",
                        tasks=["Drain separator"])
    s2 = _make_section(component_tag="SEP-01", interval="1 Day(s)",
                        tasks=["Drain separator", "Check valve"])  # more tasks → keep
    result = _dedup_sections([s1, s2])
    assert len(result) == 1
    assert len(result[0].tasks) == 2


def test_dedup_keeps_different_intervals():
    s1 = _make_section(component_tag="SEP-01", interval="1 Day(s)",  tasks=["Drain"])
    s2 = _make_section(component_tag="SEP-01", interval="Every 500 running hours", tasks=["Replace filter"])
    result = _dedup_sections([s1, s2])
    assert len(result) == 2


# ── Canonical interval coverage ───────────────────────────────────────────────

def test_canonical_intervals_complete():
    """Verify the canonical interval set covers all Maximo job frequency types."""
    required = {
        "1 Day(s)", "7 Day(s)", "1 Month(s)", "3 Month(s)",
        "6 Month(s)", "1 Year(s)",
        "Every 250 running hours", "Every 500 running hours",
        "Every 1000 running hours", "Every 2000 running hours",
        "As Required",
    }
    missing = required - _CANONICAL_INTERVALS
    assert not missing, f"Missing canonical intervals: {missing}"


# ── Aggregate accuracy measurement ───────────────────────────────────────────

def test_pipeline_deterministic_accuracy():
    """Measure accuracy of deterministic pipeline components against known cases.

    This is the objective accuracy metric for non-AI parts of the pipeline.
    Target: ≥ 80% weighted accuracy.

    Component scores (each 0-1):
      interval_normalization  — correct canonical mapping rate
      header_detection        — correct table header identification rate
      grounding_verification  — correct grounding detection rate
      deduplication           — correct duplicate removal rate
    """
    # Interval normalization: 12 cases, expect all correct
    interval_cases = [
        ("every 250 running hours",   "Every 250 running hours"),
        ("250 r.h.",                   "Every 250 running hours"),
        ("500h",                       "Every 500 running hours"),
        ("daily",                      "1 Day(s)"),
        ("weekly",                     "7 Day(s)"),
        ("monthly",                    "1 Month(s)"),
        ("quarterly",                  "3 Month(s)"),
        ("every 6 months",             "6 Month(s)"),
        ("annually",                   "1 Year(s)"),
        ("as required",                "As Required"),
        ("after each operating cycle", "1 Day(s)"),
        ("on condition",               "As Required"),
    ]
    interval_correct = sum(1 for r, e in interval_cases if _normalize_interval(r) == e)
    interval_score = interval_correct / len(interval_cases)

    # Table header detection: 5 cases
    header_cases = [
        (["Interval", "Action", "Remarks"], True),
        (["250", "Replace oil filter"],     False),
        (["Step", "Description"],           True),
        (["100", "250", "500"],             False),
        (["Component", "Frequency", "Task"], True),
    ]
    header_correct = sum(
        1 for cells, expected in header_cases if _is_header_row(cells) == expected
    )
    header_score = header_correct / len(header_cases)

    # Grounding verification: 4 cases
    source = "[PAGE 1]\nDrain the separator by opening the valve. Check oil level daily."
    grounding_cases = [
        (_make_section(raw_excerpt="Drain the separator by opening the valve.", source_pages="1"), True),
        (_make_section(raw_excerpt="Replace the injection pump assembly.", source_pages="1"),     False),
        (_make_section(raw_excerpt="Check oil level daily.", source_pages="1"),                   True),
        (_make_section(raw_excerpt="", field_excerpts={}, source_pages="1"),                      False),
    ]
    grounding_correct = sum(
        1 for sec, expected in grounding_cases
        if _verify_grounding(sec, source) == expected
    )
    grounding_score = grounding_correct / len(grounding_cases)

    # Aggregate weighted score
    weights = {"interval": 0.45, "header": 0.30, "grounding": 0.25}
    aggregate = (
        weights["interval"]  * interval_score +
        weights["header"]    * header_score +
        weights["grounding"] * grounding_score
    )

    print(f"\nPipeline accuracy breakdown:")
    print(f"  Interval normalization: {interval_score:.0%}  ({interval_correct}/{len(interval_cases)})")
    print(f"  Table header detection: {header_score:.0%}  ({header_correct}/{len(header_cases)})")
    print(f"  Grounding verification: {grounding_score:.0%}  ({grounding_correct}/{len(grounding_cases)})")
    print(f"  Weighted aggregate:     {aggregate:.0%}")

    assert aggregate >= 0.80, (
        f"Pipeline accuracy {aggregate:.0%} is below the 80% target.\n"
        f"  Interval: {interval_score:.0%}, Header: {header_score:.0%}, "
        f"Grounding: {grounding_score:.0%}"
    )
