"""
Tests for the review screen's "Combine jobs" feature (agent/combine.py and the
/api/combine-preview + /api/generate-docs combined_jobs path in server.py).

Which jobs to combine is the engineer's decision, so nothing here judges a
combination. The tests check the result stays a valid Damen Maximo job plan:
one interval (the engineer's pick when they differ), a title with one approved
job-class verb (Examine + Clean → Examine-Clean, as in the AMD engineer's
Caterpillar C7.1 feedback), and nothing from the original jobs lost.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent import step2_analyze_manuals as s2
from agent.combine import (combine_sections, combined_job_class, interval_options,
                           split_title, suggest_title)


def _job(title, interval="1000 running hours", tag="ME-01", tasks=None, **kw):
    fields = dict(
        component_tag=tag, component_name="Main Engine", supplier="Caterpillar",
        source_manual="C7.1.pdf", section_title="Maintenance Interval Schedule",
        interval=interval, tasks=tasks or [f"{title} step 1", f"{title} step 2"],
        safety_notes="", tools_required="", estimated_duration="", raw_excerpt="",
        title=title, procedure_title=title, labor="OLM - CHIEF", criteria="Sailing",
        source_pages="80", confidence=0.9, grounding_verified=True,
    )
    fields.update(kw)
    return s2.PMSection(**fields)


# ── Job class (title verb) rules ──────────────────────────────────────────────

@pytest.mark.parametrize("verbs,expected", [
    (["Examine", "Examine"], "Examine"),
    (["Examine", "Clean"], "Examine-Clean"),
    (["Examine", "Examine-Clean"], "Examine-Clean"),
    (["Examine", "Replace"], "Examine-Replace"),
    (["Examine", "Examine-Clean", "Examine-Replace"], "Examine-Replace"),
    (["Grease", "Drain"], ""),            # no approved combined class
    (["Examine", ""], ""),                # a title without an approved verb
])
def test_combined_job_class(verbs, expected):
    assert combined_job_class(verbs) == expected


def test_split_title_matches_longest_verb_first():
    assert split_title("Examine-Clean Air Filter") == ("Examine-Clean", "Air Filter")
    assert split_title("Obtain sample Engine Oil") == ("Obtain sample", "Engine Oil")
    assert split_title("Inspect belts") == ("", "Inspect belts")


def test_suggested_title_follows_guidelines():
    title = suggest_title([_job("Examine Engine Mounts"), _job("Examine-Clean Crankcase Breather")])
    assert title == "Examine-Clean Engine Mounts and Crankcase Breather"
    assert len(title) <= 60


def test_long_suggested_title_falls_back_to_component():
    jobs = [_job("Examine Alternator Belt Tension And Condition Thoroughly"),
            _job("Examine Fan Drive Bearing And Pulley Alignment Carefully")]
    assert suggest_title(jobs) == "Examine Main Engine"


# ── Interval: one per job plan, the engineer's pick ───────────────────────────

def test_interval_options_lists_each_distinct_interval_once():
    jobs = [_job("Examine Belts", interval="1 Month(s)"),
            _job("Examine Fan", interval="1 Year(s)"),
            _job("Examine Hoses", interval="1 Month(s)")]
    assert interval_options(jobs) == ["1 Month(s)", "1 Year(s)"]


def test_engineer_chosen_interval_is_used():
    merged = combine_sections([_job("Examine Battery Electrolyte", interval="1 Month(s)"),
                               _job("Examine Battery Charger", interval="1 Year(s)")],
                              interval="1 Month(s)")
    assert merged.interval == "1 Month(s)"


def test_interval_defaults_to_the_first_job():
    merged = combine_sections([_job("Examine Belts", interval="7 Day(s)"),
                               _job("Examine Fan", interval="1 Year(s)")])
    assert merged.interval == "7 Day(s)"


# ── The merged job ────────────────────────────────────────────────────────────

def test_merged_job_keeps_every_step_once_in_order():
    a = _job("Examine Belts", tasks=["Stop the engine.", "Check belt tension."],
             step_types=["SAFETY_PREREQUISITE", "PROCEDURE_STEP"])
    b = _job("Examine-Clean Breather", tasks=["Stop the engine.", "Clean the breather."],
             step_types=["SAFETY_PREREQUISITE", "PROCEDURE_STEP"])
    merged = combine_sections([a, b])
    assert merged.tasks == ["Stop the engine.", "Check belt tension.", "Clean the breather."]
    assert merged.step_types == ["SAFETY_PREREQUISITE", "PROCEDURE_STEP", "PROCEDURE_STEP"]
    assert merged.title == "Examine-Clean Belts and Breather"
    assert merged.interval == "1000 running hours"
    assert merged.combined_from == ["Examine Belts", "Examine-Clean Breather"]


def test_merged_job_keeps_all_parts_warnings_and_traceability():
    a = _job("Examine Belts", safety_notes="Hot surfaces.", source_pages="80",
             spare_parts=[{"description": "V-belt", "quantity": "0"}])
    b = _job("Examine Fan", safety_notes="Rotating parts.", source_pages="81",
             spare_parts=[{"description": "V-belt", "quantity": "0"},
                          {"description": "Fan guard", "quantity": "1"}],
             confidence=0.5, grounding_verified=False)
    merged = combine_sections([a, b])
    assert merged.safety_notes == "Hot surfaces.\nRotating parts."
    assert [p["description"] for p in merged.spare_parts] == ["V-belt", "Fan guard"]
    assert merged.source_pages == "80, 81"
    assert merged.confidence == 0.5 and merged.grounding_verified is False


def test_merged_job_uses_the_most_demanding_level_and_condition():
    merged = combine_sections([_job("Examine Belts"),
                               _job("Examine Turbo", labor="ILM - SHORE", criteria="Sailing")])
    assert merged.labor == "ILM - SHORE"
    # Guidelines: "Sailing" is for OLM jobs only.
    assert merged.criteria == "In port"


def test_different_durations_move_to_notes():
    merged = combine_sections([_job("Examine Belts", estimated_duration="0.5 hours"),
                               _job("Examine Fan", estimated_duration="1 hour")])
    assert merged.estimated_duration == ""
    assert "Durations of the combined jobs" in merged.notes


def test_combining_does_not_change_the_original_jobs():
    a, b = _job("Examine Belts"), _job("Examine Fan")
    before = list(a.tasks)
    combine_sections([a, b])
    assert a.tasks == before and a.title == "Examine Belts"


# ── Through the server: preview, then one job plan per combined group ─────────

@pytest.fixture
def session(tmp_path):
    import server
    sid = "combine-test"
    server.SESSIONS[sid] = {
        "sections": [_job("Examine Engine Mounts"),
                     _job("Examine-Clean Crankcase Breather"),
                     _job("Examine Battery Charger", interval="1 Year(s)"),
                     _job("Examine-Replace Fan Drive Belt")],
        "out_dir": str(tmp_path), "vessel": "Test Vessel", "preparer": "Tester",
        "prefix": "TST", "mode": "dry", "n_manuals": 1,
    }
    yield sid
    server.SESSIONS.pop(sid, None)


def _client():
    from fastapi.testclient import TestClient
    import server
    return TestClient(server.app)


def test_preview_returns_merged_job(session):
    resp = _client().post("/api/combine-preview", json={
        "session": session, "indices": [0, 1, 3],
        "edits": {"0": {"title": "Examine Engine Mounting Bolts"}}})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["preview"]["title"].startswith("Examine-Replace ")
    # The reviewer's unsaved edit is used, not the AI original.
    assert data["preview"]["combined_from"][0] == "Examine Engine Mounting Bolts"
    assert data["preview"]["n_steps"] == 6
    assert data["intervals"] == ["1000 running hours"]


def test_preview_offers_each_interval_when_they_differ(session):
    data = _client().post("/api/combine-preview", json={
        "session": session, "indices": [0, 2]}).json()
    assert data["intervals"] == ["1000 running hours", "1 Year(s)"]


def test_preview_needs_two_jobs(session):
    resp = _client().post("/api/combine-preview", json={"session": session, "indices": [0]})
    assert resp.status_code == 400


def test_generate_docs_makes_one_job_plan_per_combined_group(session):
    resp = _client().post("/api/generate-docs", json={
        "session": session, "approved_indices": [0, 1, 2, 3], "edits": {},
        "combined_jobs": [{"indices": [0, 1, 3],
                           "title": "Examine-Replace Engine Mounts Breather and Belt"}]})
    assert resp.status_code == 200, resp.text
    docs = resp.json()["docs"]
    # 3 jobs became 1, plus the battery charger job on its own.
    assert [d["title"] for d in docs] == [
        "Examine-Replace Engine Mounts Breather and Belt", "Examine Battery Charger"]
    assert docs[0]["n_steps"] == 6
    assert docs[0]["job_index"] == -1


def test_generate_docs_uses_the_engineers_interval(session):
    """Jobs with different intervals can be combined; the engineer's pick wins."""
    resp = _client().post("/api/generate-docs", json={
        "session": session, "approved_indices": [], "edits": {},
        "combined_jobs": [{"indices": [0, 2], "title": "Examine Engine Mounts and Charger",
                           "interval": "1 Year(s)"}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["docs"][0]["interval"] == "1 Year(s)"


def test_page_links_app_files_with_a_version_stamp():
    """A stale cached app.js / app.css next to a new index.html showed a
    half-built combine dialog; the stamp makes the browser fetch new copies."""
    html = _client().get("/").text
    assert '/web/app.js?v=' in html and '/web/app.css?v=' in html


def test_combined_steps_edited_by_the_engineer_are_used(session):
    resp = _client().post("/api/generate-docs", json={
        "session": session, "approved_indices": [], "edits": {},
        "combined_jobs": [{"indices": [0, 1], "title": "Examine-Clean Engine",
                           "steps": "First step\nSecond step\nThird step"}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["docs"][0]["n_steps"] == 3
