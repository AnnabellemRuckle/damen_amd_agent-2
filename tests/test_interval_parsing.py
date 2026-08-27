"""Tests for _parse_interval in agent/jobplans.py."""
import pytest
from agent.jobplans import _parse_interval


@pytest.mark.parametrize("raw,expected", [
    # Calendar-only
    ("6 months",                       ("6", "Month(s)", "")),
    ("12 months",                      ("12", "Month(s)", "")),
    ("1 year",                         ("1", "Year(s)", "")),
    ("annual",                         ("1", "Year(s)", "")),
    ("2 years",                        ("2", "Year(s)", "")),
    ("daily",                          ("1", "Day(s)", "")),
    ("every day",                      ("1", "Day(s)", "")),
    ("weekly",                         ("1", "Week(s)", "")),  # bare "week"
    ("quarterly",                      ("3", "Month(s)", "")),
    ("semi-annual",                    ("6", "Month(s)", "")),
    ("biannual",                       ("6", "Month(s)", "")),
    ("fortnightly",                    ("14", "Day(s)", "")),
    # Running-hours only
    ("500 running hours",              ("", "", "500")),
    ("1000 rh",                        ("", "", "1000")),
    # Dual-trigger
    ("6 months or 500 running hours, whichever comes first",
                                       ("6", "Month(s)", "500")),
    ("3 months or 250 running hours",  ("3", "Month(s)", "250")),
    ("1 year or 2000 rh",              ("1", "Year(s)", "2000")),
    # Empty / unknown
    ("",                               ("", "", "")),
])
def test_parse_interval(raw, expected):
    assert _parse_interval(raw) == expected
