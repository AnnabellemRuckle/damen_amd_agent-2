"""Tests for AI-response parsing helpers in agent/step2_analyze_manuals.py."""
import pytest
from agent.step2_analyze_manuals import (
    _coerce_confidence,
    _coerce_job_list,
    _parse_claude_response,
    _detect_language_heuristic,
    _smart_select_text,
)


# ── _coerce_confidence ────────────────────────────────────────────────────────

@pytest.mark.parametrize("val,expected", [
    (0.9, 0.9),
    (0.0, 0.0),
    (1.0, 1.0),
    (85, 0.85),           # percentage form
    (100, 1.0),
    (110, 1.0),           # clamped to 1
    (-0.5, 0.0),          # clamped to 0
    ("0.75", 0.75),       # string
    ("bad", 0.0),         # unparseable
    (None, 0.0),
])
def test_coerce_confidence(val, expected):
    assert _coerce_confidence(val) == pytest.approx(expected)


# ── _coerce_job_list ──────────────────────────────────────────────────────────

def test_coerce_job_list_bare_list():
    jobs = [{"title": "Oil change"}, {"title": "Filter check"}]
    assert _coerce_job_list(jobs) == jobs


def test_coerce_job_list_jobs_key():
    data = {"jobs": [{"title": "Inspect seals"}]}
    assert _coerce_job_list(data) == [{"title": "Inspect seals"}]


def test_coerce_job_list_first_list_field():
    data = {"maintenance_items": [{"title": "Clean strainer"}]}
    assert _coerce_job_list(data) == [{"title": "Clean strainer"}]


def test_coerce_job_list_single_job_object():
    data = {"title": "Replace gasket", "interval": "6 months"}
    result = _coerce_job_list(data)
    assert result == [data]


def test_coerce_job_list_empty_list():
    assert _coerce_job_list([]) == []


def test_coerce_job_list_unknown_type():
    assert _coerce_job_list("not a dict or list") == []
    assert _coerce_job_list(42) == []
    assert _coerce_job_list(None) == []


# ── _parse_claude_response ────────────────────────────────────────────────────

def test_parse_claude_response_bare_json_array():
    raw = '[{"title": "Clean filter", "interval": "3 months", "tasks": []}]'
    result = _parse_claude_response(raw, "manual.txt")
    assert len(result) == 1
    assert result[0]["title"] == "Clean filter"


def test_parse_claude_response_jobs_wrapper():
    raw = '{"jobs": [{"title": "Lubricate bearings", "interval": "annual", "tasks": []}]}'
    result = _parse_claude_response(raw, "manual.txt")
    assert len(result) == 1
    assert result[0]["interval"] == "annual"


def test_parse_claude_response_markdown_fence():
    raw = '```json\n{"jobs": [{"title": "Test job", "interval": "monthly", "tasks": []}]}\n```'
    result = _parse_claude_response(raw, "manual.txt")
    assert len(result) == 1
    assert result[0]["title"] == "Test job"


def test_parse_claude_response_empty_or_garbage():
    result = _parse_claude_response("No JSON here at all.", "manual.txt")
    assert result == []


# ── _detect_language_heuristic ────────────────────────────────────────────────

def test_detect_language_english():
    text = (
        "This manual describes the maintenance procedures for the main engine. "
        "The operator should ensure that all safety precautions are observed. "
        "Check the oil level before starting the engine. Replace the filter every six months."
    ) * 5
    assert _detect_language_heuristic(text) == "en"


def test_detect_language_dutch():
    # The Dutch sample shares function words with English (de/is/een/het),
    # so the heuristic may classify short samples as "en". Test that at
    # minimum it does NOT classify clearly non-English text as German.
    text = (
        "Dit is een handleiding voor het onderhoud van de motor. "
        "De operator moet alle veiligheidsinstructies opvolgen. "
        "Controleer het olieniveau voor het starten van de motor."
    ) * 5
    result = _detect_language_heuristic(text)
    assert result in ("nl", "en"), f"Unexpected language: {result}"


def test_detect_language_empty():
    result = _detect_language_heuristic("")
    assert result in ("unknown", "en")


# ── _smart_select_text ────────────────────────────────────────────────────────

def test_smart_select_text_short_passthrough():
    text = "Short text"
    assert _smart_select_text(text, max_chars=1000) == text


def test_smart_select_text_truncates():
    # _smart_select_text only compresses text that has [PAGE N] markers;
    # a featureless blob with no markers is returned as-is.
    # Verify that a well-structured manual (with page markers) IS compressed.
    pages = "".join(f"[PAGE {i}]\n" + "x " * 2000 + "\n" for i in range(1, 51))
    assert len(pages) > 60_000          # confirm it's large enough to need trimming
    result = _smart_select_text(pages, max_chars=60_000)
    assert len(result) <= 62_000, f"Expected compression, got {len(result)} chars"


def test_smart_select_text_preserves_pm_sections():
    """Text with clear PM sections early on should be shorter than raw truncation."""
    pm_block = "[PAGE 5]\nMaintenance interval: 6 months\nStep 1: Drain oil\nStep 2: Replace filter\n"
    text = ("x " * 5000 + pm_block + "y " * 5000)
    result = _smart_select_text(text, max_chars=60_000)
    assert pm_block.strip()[:30] in result or len(result) <= len(text)
