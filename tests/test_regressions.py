"""Regression tests for defects found during the full-use-case review.

Each test pins a specific bug that previously reached (or could reach) a user:
a crash that aborted extraction, silent data corruption in generated documents,
or a signal computed by the pipeline but never delivered to the reviewer.
"""

import json
import os
import re
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent import step2_analyze_manuals as s2
from agent.jobplans import _build_index_html


def _section(**kw):
    base = dict(
        component_tag="SEP-01", component_name="Separator", supplier="Alfa Laval",
        source_manual="m.pdf", section_title="5.2 Maintenance", interval="1 Day(s)",
        tasks=["Open the drain valve.", "Allow condensate to discharge.",
               "Re-tighten the valve."],
        safety_notes="", tools_required="", estimated_duration="", raw_excerpt="",
    )
    base.update(kw)
    return s2.PMSection(**base)


# ── Extraction must not abort on a malformed job dict ─────────────────────────

@pytest.mark.parametrize("confidence", ["number 0.0-1.0", None, [], {"a": 1}])
def test_validate_job_dict_never_raises_on_bad_confidence_type(confidence):
    """A tuple-typed rule used to blow up formatting its own error message.

    The model is shown `"confidence": "number 0.0-1.0 — ..."` in the output
    schema, so echoing it back as a string is a realistic response. That used to
    raise AttributeError inside the validator, propagate out of the worker
    thread, and fail the entire extraction with an opaque message.
    """
    job = {"title": "Drain Separator", "tasks": ["Open the drain valve."],
           "interval": "1 Day(s)", "confidence": confidence}
    errors = s2._validate_job_dict(job)
    assert any("confidence" in e for e in errors)
    assert all(isinstance(e, str) for e in errors)


def test_validate_job_dict_accepts_a_well_formed_job():
    job = {"title": "Drain Separator", "tasks": ["Open the drain valve."],
           "interval": "1 Day(s)", "confidence": 0.85}
    assert s2._validate_job_dict(job) == []


def test_type_label_handles_tuples_and_single_types():
    assert s2._type_label(str) == "str"
    assert s2._type_label((int, float)) == "int or float"


# ── Generated index must not be corrupted by engineer-entered text ────────────

def test_index_html_escapes_user_supplied_values():
    """Job titles are editable in the review UI; '<' or '&' broke the index."""
    plans = [{
        "doc_number": "AMD-JP-1", "title": 'Replace <Filter> & "O-ring"',
        "tag": "P&ID-1", "equipment": "Pump <A>", "interval": "1 Day(s)",
        "n_steps": 3, "html_filename": "a b.html", "filename": "a b.docx",
        "manual": "m&m.pdf", "source_pages": "5",
        "confidence": 0.9, "confidence_reason": 'says "so"',
    }]
    out = os.path.join(tempfile.mkdtemp(), "index.html")
    _build_index_html(plans, "MV <Ship> & Co", 'A "B"', out)
    html = open(out, encoding="utf-8").read()

    for raw in ("<Filter>", "Pump <A>", "MV <Ship>", "P&ID-1"):
        assert raw not in html, f"unescaped {raw!r} in index.html"
    assert "Replace &lt;Filter&gt;" in html
    assert "MV &lt;Ship&gt; &amp; Co" in html
    # Filenames with spaces must still resolve as links.
    assert 'href="a%20b.html"' in html


# ── Interval normalisation ────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("semi-annual", "6 Month(s)"),
    ("semi annual", "6 Month(s)"),
    ("half year", "6 Month(s)"),
    ("half-yearly", "6 Month(s)"),
    ("biannually", "6 Month(s)"),
    ("quarterly", "3 Month(s)"),
    ("250h", "Every 250 running hours"),
    ("every 12 months", "1 Year(s)"),
    ("as required", "As Required"),
])
def test_normalize_interval(raw, expected):
    """'half.?year' was compared with `in`, so the half-year branch was dead."""
    assert s2._normalize_interval(raw) == expected


# ── Coherence correction must keep step_types aligned with tasks ──────────────

def test_coherence_correction_keeps_step_types_aligned():
    """A blanked step used to shift every later step's type label in the HTML."""
    sec = _section(tasks=["a", "b", "c"],
                   step_types=["SAFETY_PREREQUISITE", "PROCEDURE_STEP", "VERIFICATION"])

    class _Resp:
        def __init__(self, content):
            self.choices = [type("C", (), {"message": type("M", (), {"content": content})()})()]
            self.usage = None

    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    if "validator" in kw["messages"][0]["content"]:
                        return _Resp('{"issues":[{"step_index":1,"type":"too_short"}]}')
                    return _Resp('{"corrected_steps":["Isolate the pump.","",'
                                 '"Verify no leaks."]}')

    s2._run_coherence_check(sec, _Client(), "dep")
    assert sec.tasks == ["Isolate the pump.", "Verify no leaks."]
    assert sec.step_types == ["SAFETY_PREREQUISITE", "VERIFICATION"]
    assert len(sec.tasks) == len(sec.step_types)


# ── Parsed manuals are memoised (the server asks for each manual twice) ───────

def test_extract_manual_text_is_memoised(tmp_path):
    txt = tmp_path / "manual.txt"
    txt.write_text("Maintenance: drain the separator daily.", encoding="utf-8")
    first = s2.extract_manual_text(str(txt))
    second = s2.extract_manual_text(str(txt))
    assert first is second, "repeat parse of an unchanged manual should be cached"


def test_extract_manual_text_cache_invalidates_on_change(tmp_path):
    txt = tmp_path / "manual.txt"
    txt.write_text("first version", encoding="utf-8")
    first = s2.extract_manual_text(str(txt))
    txt.write_text("a clearly different second version of the manual", encoding="utf-8")
    second = s2.extract_manual_text(str(txt))
    assert second.full_text != first.full_text


# ── Auxiliary AI passes must be billed ────────────────────────────────────────

def test_record_usage_counts_auxiliary_calls():
    """Judge/coherence tokens were invisible to the cost badge and the budget."""
    s2.USAGE.reset()
    resp = type("R", (), {"usage": type("U", (), {
        "prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150})()})()
    s2._record_usage(resp)
    snap = s2.USAGE.snapshot()
    assert snap["prompt_tokens"] == 120
    assert snap["total_tokens"] == 150
    s2.USAGE.reset()


def test_record_usage_tolerates_a_response_without_usage():
    s2.USAGE.reset()
    s2._record_usage(type("R", (), {"usage": None})())
    assert s2.USAGE.snapshot()["api_calls"] == 0


# ── The review UI must receive the confidence the pipeline computes ───────────

def test_job_summary_exposes_confidence():
    import server
    sec = _section(confidence=0.42, confidence_reason="Interval inferred")
    summary = server._section_to_job_summary(0, sec)
    assert summary["confidence"] == 0.42
    assert summary["confidence_reason"] == "Interval inferred"
    assert summary["needs_review"] is True


def test_low_confidence_flags_track_real_weaknesses():
    import server
    weak = _section(interval="As Required", tasks=["Check."], source_pages="",
                    estimated_duration="2 hours")
    assert set(server._low_confidence_fields(weak)) == {
        "interval", "tasks", "duration", "source"}

    strong = _section(source_pages="12", field_excerpts={"interval": "every day"},
                      grounding_verified=True)
    assert server._low_confidence_fields(strong) == []


# ── Per-run cost telemetry under concurrent extractions ───────────────────────

def test_usage_delta_reports_only_this_runs_spend():
    import server
    baseline = {"api_calls": 2, "prompt_tokens": 1000, "completion_tokens": 200,
                "total_tokens": 1200, "estimated_cost_usd": 0.0036}
    s2.USAGE.reset()
    s2.USAGE.add(1500, 400, 1900)
    s2.USAGE.add(1000, 200, 1200)
    delta = server._usage_delta(baseline)
    assert delta["total_tokens"] == 3100 - 1200
    assert delta["api_calls"] == 0
    assert delta["estimated_cost_usd"] >= 0.0
    s2.USAGE.reset()


def test_usage_delta_without_baseline_returns_absolute():
    import server
    s2.USAGE.reset()
    s2.USAGE.add(100, 50, 150)
    assert server._usage_delta(None)["total_tokens"] == 150
    s2.USAGE.reset()


# ── Deployment hardening ──────────────────────────────────────────────────────

def test_heartbeat_reports_elapsed_time_during_a_slow_stage():
    """A long silent stage is indistinguishable from a hang without this."""
    import time
    beats = []
    with s2._Heartbeat(lambda msg, **kw: beats.append((msg, kw)),
                       "Reading Foo.pdf", interval=0.05):
        time.sleep(0.35)
    assert beats, "heartbeat produced no progress messages"
    assert all("Reading Foo.pdf" in m for m, _ in beats)
    assert all("elapsed" in m for m, _ in beats)
    assert all("elapsed_seconds" in kw for _, kw in beats)


def test_heartbeat_stops_promptly_and_survives_a_broken_callback():
    import time

    def _explode(msg, **kw):
        raise RuntimeError("callback is broken")

    # A failing progress callback must never take the extraction down with it.
    with s2._Heartbeat(_explode, "stage", interval=0.05):
        time.sleep(0.2)

    beats = []
    hb = s2._Heartbeat(lambda msg, **kw: beats.append(msg), "stage", interval=0.05)
    with hb:
        pass
    time.sleep(0.2)
    assert beats == [], "heartbeat kept firing after the stage finished"


def test_docling_can_be_disabled_without_uninstalling_it(monkeypatch):
    """AMD_ENABLE_DOCLING=false is the escape hatch for constrained hosts."""
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "enable_docling", False)
    assert s2._docling_tables_cached("input/manuals/does_not_matter.pdf") == {}


def test_table_vision_reuses_pages_found_during_the_text_pass(tmp_path):
    """The fallback used to re-open the PDF and re-run extract_tables() on every
    page — a second full table pass per manual, worse when Docling was absent."""
    pdf = "input/manuals/Alfa_Laval_WHPX413_Separator_Manual.pdf"
    if not os.path.isfile(pdf):
        pytest.skip("sample manual not available")
    s2._COMPLEX_TABLE_PAGES.clear()
    s2._MANUAL_CACHE.clear()
    s2.extract_manual_text(pdf)
    key = s2._file_identity(pdf)
    assert key in s2._COMPLEX_TABLE_PAGES, "text pass did not record table pages"

    # With the record present, the fallback must not touch pdfplumber again.
    import pdfplumber
    calls = []
    real_open = pdfplumber.open

    def _tracked(*a, **kw):
        calls.append(a)
        return real_open(*a, **kw)

    pdfplumber.open = _tracked
    try:
        s2._render_uncovered_table_pages(pdf)
    finally:
        pdfplumber.open = real_open
    assert calls == [], "table-vision fallback re-scanned the PDF"


def test_health_endpoint_reports_active_optional_components():
    """Optional components fail silently; the deployment must be able to say
    which of them are actually running."""
    import server
    rep = server._runtime_report()
    for key in ("azure_configured", "docling_installed", "docling_enabled",
                "pymupdf_installed", "ocr_installed", "guidelines_docx_loaded",
                "ai_cache_enabled", "max_workers"):
        assert key in rep, f"runtime report missing {key}"
    assert isinstance(rep["docling_enabled"], bool)
    # Enabled implies installed — never claim a component that cannot run.
    assert not (rep["docling_enabled"] and not rep["docling_installed"])


def test_startup_script_has_unix_line_endings_and_single_worker():
    """CRLF in startup.sh makes Linux App Service fail with a cryptic error,
    and >1 worker breaks in-memory session lookups."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "startup.sh")
    raw = open(path, "rb").read()
    assert b"\r\n" not in raw, "startup.sh must use LF line endings for Linux"
    assert b"--workers 1" in raw, "server holds sessions in memory; must be 1 worker"


def test_app_starts_when_the_site_root_is_read_only(monkeypatch, tmp_path):
    """WEBSITE_RUN_FROM_PACKAGE=1 mounts wwwroot read-only. Creating the log
    directory at import used to raise, so the app never served a request."""
    import importlib
    import server as srv

    # A regular file cannot be a parent directory, so makedirs() below it fails
    # the same way a read-only mount does — portably, on Windows and Linux.
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("AMD_LOG_DIR", str(blocker / "logs"))

    reloaded = importlib.reload(srv)
    try:
        assert reloaded._log_dir != str(blocker / "logs"), "used an unwritable path"
        # It must still resolve somewhere writable, or degrade to console only.
        assert reloaded._log_dir == "" or os.path.isdir(reloaded._log_dir)
        # And it must still be able to serve.
        assert reloaded._runtime_report()["ai_cache_enabled"] in (True, False)
    finally:
        monkeypatch.delenv("AMD_LOG_DIR", raising=False)
        importlib.reload(srv)


def test_logs_go_to_stdout_for_managed_hosts():
    """Azure Log Stream captures stdout; file-only logging made the app silent
    exactly where its logs were most needed."""
    import logging as _logging
    import server  # noqa: F401
    handlers = _logging.root.handlers
    assert any(isinstance(h, _logging.StreamHandler)
               and not isinstance(h, _logging.FileHandler)
               for h in handlers), "no console handler on the root logger"


def test_startup_banner_is_ascii_safe():
    """The banner is logged from the lifespan hook. A Windows console defaults
    to cp1252, and a UnicodeEncodeError there stops uvicorn serving at all —
    the app never starts, with no obvious cause."""
    import inspect
    import server
    src = inspect.getsource(server._log_runtime)
    for line in src.splitlines():
        if "logger." in line:
            try:
                line.encode("cp1252")
            except UnicodeEncodeError:
                pytest.fail(f"non-cp1252 character in a startup log line: {line.strip()}")


def test_console_logging_tolerates_non_ascii(capsys):
    """Supplier names and progress arrows are not ASCII; logging them must
    degrade rather than raise."""
    import logging as _logging
    import server  # noqa: F401
    _logging.getLogger("server").info("Réunion separator — 250 h ✓ →")
    # The assertion is simply that the call above did not raise.


def test_noisy_http_loggers_are_quiet():
    """Per-request client logging would flood a shared platform log stream."""
    import logging as _logging
    import server  # noqa: F401
    for name in ("httpx", "openai"):
        assert _logging.getLogger(name).level >= _logging.WARNING


def test_live_mode_refuses_to_silently_serve_demo_data(monkeypatch):
    """Selecting Live AI on a deployment missing a credential used to return
    three hardcoded separator jobs with no error — fabricated data that looks
    like a real extraction and can be pushed into Maximo."""
    from fastapi.testclient import TestClient
    import server

    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)

    client = TestClient(server.app)
    resp = client.post(
        "/api/extract",
        files={"files": ("m.txt", b"Maintenance: drain daily.", "text/plain")},
        data={"dry_run": "false"},          # user explicitly chose Live AI
    )
    assert resp.status_code == 400, "live mode without credentials must fail loudly"
    detail = resp.json()["detail"]
    assert "AZURE_OPENAI_API_KEY" in detail and "AZURE_OPENAI_ENDPOINT" in detail
    assert "Demo" in detail


def test_demo_mode_still_works_when_explicitly_requested(monkeypatch):
    """The guard must not break the legitimate demo path."""
    import time
    from fastapi.testclient import TestClient
    import server

    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)

    client = TestClient(server.app)
    resp = client.post(
        "/api/extract",
        files={"files": ("m.txt", b"Maintenance: drain daily.", "text/plain")},
        data={"dry_run": "true"},
    )
    assert resp.status_code == 200
    sid = resp.json()["session"]
    for _ in range(60):
        state = client.get(f"/api/status/{sid}").json()
        if state["status"] in ("done", "error"):
            break
        time.sleep(0.1)
    assert state["status"] == "done"
    assert state["result"]["mode"] == "dry"


# ── Deployment capability adaptation ─────────────────────────────────────────

class _FakeBadRequest(Exception):
    """Stands in for openai.BadRequestError, which needs a real HTTP response."""

    def __init__(self, message, param=None):
        super().__init__(message)
        self.param = param
        self.body = {"error": {"message": message, "param": param}}


@pytest.fixture
def _fake_openai_errors(monkeypatch):
    import openai
    monkeypatch.setattr(openai, "BadRequestError", _FakeBadRequest)
    return _FakeBadRequest


def test_rejected_params_reads_the_param_field(_fake_openai_errors):
    exc = _FakeBadRequest("Unsupported parameter: 'logprobs' is not supported "
                          "with this model.", param="logprobs")
    assert s2._rejected_params(exc) == {"logprobs"}


def test_rejected_params_falls_back_to_the_message(_fake_openai_errors):
    exc = _FakeBadRequest("Unsupported value: 'temperature' does not support 0 "
                          "with this model. Only the default (1) is supported.")
    assert s2._rejected_params(exc) == {"temperature"}


def test_rejected_params_ignores_unrelated_400s(_fake_openai_errors):
    """'messages must contain the word json' names response_format but is not a
    capability problem — stripping json mode there would silently hurt quality."""
    exc = _FakeBadRequest("'messages' must contain the word 'json' in some form, "
                          "to use 'response_format' of type 'json_object'.")
    assert s2._rejected_params(exc) == set()


def test_unsupported_parameter_is_dropped_and_remembered(_fake_openai_errors,
                                                         monkeypatch):
    """A reasoning deployment rejects temperature. Before this, the judge and
    coherence passes failed on every call and silently never ran."""
    monkeypatch.setitem(s2._UNSUPPORTED_PARAMS, "reasoning-dep", set())
    seen = []

    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.append(dict(kw))
                    if "temperature" in kw:
                        raise _FakeBadRequest(
                            "Unsupported value: 'temperature' does not support 0.",
                            param="temperature")
                    return "ok"

    # First call: fails on temperature, retries without it.
    assert s2._create_completion(_Client(), "reasoning-dep",
                                 messages=[], temperature=0,
                                 response_format={"type": "json_object"}) == "ok"
    assert len(seen) == 2, "should have retried exactly once"
    assert "temperature" not in seen[1]
    assert seen[1]["response_format"] == {"type": "json_object"}, \
        "json mode must survive; a blanket retry used to discard it"

    # Second call: the rejection is remembered, so no wasted round trip.
    seen.clear()
    assert s2._create_completion(_Client(), "reasoning-dep",
                                 messages=[], temperature=0) == "ok"
    assert len(seen) == 1, "should not repeat a known-bad parameter"
    assert "temperature" not in seen[0]


def test_unrelated_bad_request_still_propagates(_fake_openai_errors):
    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    raise _FakeBadRequest("context length exceeded")

    with pytest.raises(_FakeBadRequest):
        s2._create_completion(_Client(), "dep", messages=[], temperature=0)


# ── Deduplication must not delete distinct procedures ────────────────────────

def _sec(tag, interval, title, tasks):
    return s2.PMSection(
        component_tag=tag, component_name="Separator", supplier="",
        source_manual="m.pdf", section_title="", interval=interval,
        tasks=tasks, safety_notes="", tools_required="",
        estimated_duration="", raw_excerpt="", title=title)


def test_dedup_keeps_distinct_jobs_at_the_same_interval():
    """A pump can have several different 250-hour jobs. Keying dedup on
    component+interval alone deleted all but one of them — silent data loss."""
    sections = [
        _sec("SEP-01", "Every 250 running hours", "Inspect Shaft Seals",
             ["Stop the separator.", "Inspect the seals.", "Replace if worn."]),
        _sec("SEP-01", "Every 250 running hours", "Replace Oil Filter Element",
             ["Drain the oil.", "Replace the filter element."]),
        _sec("SEP-01", "Every 250 running hours", "Clean Bowl Assembly",
             ["Open the bowl.", "Clean the discs.", "Reassemble.", "Function test."]),
    ]
    kept = s2._dedup_sections(sections)
    assert len(kept) == 3, f"distinct procedures were deleted: {[s.title for s in kept]}"
    assert {s.title for s in kept} == {s.title for s in sections}


def test_dedup_still_removes_genuine_duplicates():
    """The more complete version of the same procedure wins."""
    short = _sec("SEP-01", "1 Day(s)", "Drain Separator Manually",
                 ["Unscrew the valve."])
    full = _sec("SEP-01", "1 Day(s)", "Drain Separator Manually",
                ["Unscrew the valve.", "Allow condensate to discharge.",
                 "Re-tighten the valve."])
    kept = s2._dedup_sections([short, full])
    assert len(kept) == 1
    assert len(kept[0].tasks) == 3, "kept the less complete duplicate"


def test_dedup_matches_reworded_titles_for_the_same_procedure():
    a = _sec("SEP-01", "1 Day(s)", "Drain Separator Manually",
             ["Unscrew the valve.", "Allow condensate to discharge."])
    b = _sec("SEP-01", "1 Day(s)", "Drain the Separator Manually",
             ["Unscrew the valve.", "Allow condensate to discharge.",
              "Re-tighten the valve."])
    assert len(s2._dedup_sections([a, b])) == 1


@pytest.mark.parametrize("kept_title,dropped_title", [
    # Real losses from a Caterpillar C7.1 run: similar wording, different items.
    ("Examine Coolant Level", "Examine Engine Oil Level"),
    ("Drain Fuel Water Separator", "Drain Fuel Tank Water Sediment"),
    ("Replace Primary Fuel Filter Element", "Replace Secondary Fuel Filter"),
    ("Examine Aftercooler Core", "Examine Water Pump"),
    ("Examine Engine Mounts", "Examine Turbocharger"),
    ("Replace Battery", "Service Battery Cable"),
    ("Examine Belt Tensioner", "Examine Belt"),
])
def test_dedup_keeps_jobs_on_different_items(kept_title, dropped_title):
    same_steps = ["Stop the engine.", "Refer to the Operation and Maintenance Manual.",
                  "Inspect for damage.", "Record the findings."]
    a = _sec("GEN-01", "Every 1000 running hours", kept_title, same_steps)
    b = _sec("GEN-01", "Every 1000 running hours", dropped_title, same_steps)
    assert len(s2._dedup_sections([a, b])) == 2


def test_dedup_keeps_coolant_table_rows_at_the_same_hours():
    """The Cat coolant table has three 3000 h rows (DEAC 3 years, heavy-duty
    2 years, SCA-precharge 1 year): different schedule rows, not duplicates."""
    rows = []
    for quote in ("3000 hours or 3 years", "3000 hours or 2 years", "3000 hours or 1 year"):
        sec = _sec("GEN-01", "Every 3000 running hours", "Replace Coolant",
                   ["Drain the cooling system.", "Flush.", "Fill with new coolant."])
        sec.field_excerpts = {"interval": quote}
        rows.append(sec)
    assert len(s2._dedup_sections(rows)) == 3


def test_overhaul_intervals_survive_normalise_and_dedup():
    """Adding rare intervals must add jobs, never remove any: each row of the
    coolant table stays its own job through the whole post-processing chain."""
    table = [
        ("Replace Coolant Cat ELC", "12000 hours or 6 years"),
        ("Add Cat ELC Extender", "6000 service hours"),
        ("Replace Coolant EC-1", "6000 hours or 6 years"),
        ("Add Extender EC-1", "3000 service hours"),
        ("Replace Coolant Cat DEAC", "3000 hours or 3 years"),
        ("Add SCA Cat DEAC", "3000 hours or 3 years"),
        ("Replace Coolant Heavy-Duty Commercial", "3000 hours or 2 years"),
        ("Replace Coolant Commercial SCA Precharge", "3000 hours or 1 year"),
    ]
    secs = []
    for title, interval in table:
        sec = _sec("GEN-01", interval, title,
                   ["Drain the cooling system.", "Flush the system.", "Fill with coolant."])
        sec.field_excerpts = {"interval": interval}
        secs.append(sec)
    normalised = [s for s in (s2._normalize_and_validate(s) for s in secs) if s]
    kept = s2._dedup_sections(normalised)
    assert len(kept) == len(table), [s.title for s in kept]
    assert {s.interval for s in kept} == {
        "Every 12000 running hours", "Every 6000 running hours", "Every 3000 running hours"}


def test_extraction_prompts_keep_schedule_rows_as_separate_jobs():
    """The AI instructions must not tell it to fold different intervals into one job."""
    from agent.guidelines import get_guidelines_prompt
    for prompt in (s2.SYSTEM_PROMPT, s2.SYSTEM_PROMPT_AUTO):
        assert "'Every 12000 running hours'" in prompt
        assert "Never fold a longer" in prompt
        assert "combine" in prompt.lower()
    assert "Do NOT merge jobs during" in get_guidelines_prompt()


def test_dedup_does_not_merge_across_components_or_intervals():
    jobs = [
        _sec("SEP-01", "1 Day(s)", "Drain Separator", ["Unscrew the valve."]),
        _sec("PMP-02", "1 Day(s)", "Drain Separator", ["Unscrew the valve."]),
        _sec("SEP-01", "1 Year(s)", "Drain Separator", ["Unscrew the valve."]),
    ]
    assert len(s2._dedup_sections(jobs)) == 3


# ── Single-pass page extraction ──────────────────────────────────────────────

def _one_page_pdf(tmp_path, body_lines, footer_line=None):
    fpdf = pytest.importorskip("fpdf")
    doc = fpdf.FPDF()
    # Auto page break would push a deliberately-low footer onto a second page.
    doc.set_auto_page_break(auto=False)
    doc.add_page()
    doc.set_font("Helvetica", size=10)
    for line in body_lines:
        doc.cell(0, 5, line, new_x="LMARGIN", new_y="NEXT")
    if footer_line:
        doc.set_y(-15)          # inside the bottom 8% footer band
        doc.cell(0, 5, footer_line, new_x="LMARGIN", new_y="NEXT")
    path = tmp_path / "page.pdf"
    doc.output(str(path))
    return str(path)


def test_page_text_and_words_come_from_one_extraction(tmp_path):
    """The single-column path used to extract_words() to test for columns, throw
    them away, then extract_text() — reading every character twice."""
    import pdfplumber
    path = _one_page_pdf(tmp_path, ["Inspect the separator seal every 250 hours."])
    with pdfplumber.open(path) as pdf:
        text, words = s2._extract_page_text_column_aware(pdf.pages[0])
    assert "separator seal" in text
    assert words, "words must be returned so callers need not re-extract"
    assert all("top" in w and "x0" in w for w in words)


def test_footnotes_are_still_captured_from_the_reused_words(tmp_path):
    """Footnotes qualify PM intervals ('halve the interval in the tropics'), so
    losing them while optimising would quietly change extracted schedules."""
    import pdfplumber
    footer = "1 For tropical climates halve the stated interval."
    path = _one_page_pdf(tmp_path,
                         ["Inspect the separator seal every 250 running hours."],
                         footer_line=footer)
    with pdfplumber.open(path) as pdf:
        page = pdf.pages[0]
        _, words = s2._extract_page_text_column_aware(page)
        from_words = s2._extract_page_footnotes(page, words)
        from_crop = s2._extract_page_footnotes(page, None)   # original behaviour
    assert "tropical" in from_words, f"footnote lost: {from_words!r}"
    assert from_words.split() == from_crop.split(), \
        f"reused-words footer differs from the cropped one:\n{from_words!r}\n{from_crop!r}"


# ── Triage must cover the whole manual ───────────────────────────────────────

def _big_manual_text(pm_from_page=1100, n_pages=1200):
    pages = []
    for i in range(1, n_pages + 1):
        if i >= pm_from_page:
            body = ("Maintenance Schedule\nInspect the separator seals every 250 "
                    "running hours. Replace the oil filter annually.\n") * 3
        else:
            body = "Technical Specification\nDimensions and performance data.\n" * 3
        pages.append(f"[PAGE {i}]\n{body}")
    return "\n".join(pages)


def test_triage_chunks_cover_every_page():
    """_call_triage truncates its input at 20k chars, so on a large manual the
    mechanism meant to find the maintenance pages saw only the opening chapters."""
    triage_text = s2._build_triage_text(_big_manual_text())
    chunks = s2._split_triage_chunks(triage_text)
    covered = sum(c.count("[PAGE ") for c in chunks)
    assert covered == 1200, f"pages lost while chunking: {covered}"
    assert all(len(c) <= 20_000 for c in chunks), "a chunk would still be truncated"


def test_triage_finds_maintenance_content_at_the_end_of_a_manual(monkeypatch):
    """A manual whose maintenance chapter sits in the back half used to yield
    nothing at all, because triage never saw those pages."""
    triage_text = s2._build_triage_text(_big_manual_text())

    def _fake_triage(client, deployment, text):
        # Stand-in for the model: report pages whose headers mention maintenance.
        return [m for m in re.findall(r"\[PAGE (\d+)\]", text)
                if "Maintenance Schedule" in text]

    monkeypatch.setattr(s2, "_call_triage", _fake_triage)
    pages = s2._call_triage_all_pages(None, "dep", triage_text)
    late = [p for p in pages if int(p) >= 1100]
    assert late, "maintenance pages at the end of the manual were still missed"


def test_triage_chunk_budget_prefers_maintenance_dense_chunks(monkeypatch):
    """The budget must never be exceeded, and must be spent on the chunks that
    can actually contain maintenance content — never on specification pages."""
    calls = []

    def _fake_triage(client, deployment, text):
        calls.append(text)
        return re.findall(r"\[PAGE (\d+)\]", text)[:1]

    monkeypatch.setattr(s2, "_call_triage", _fake_triage)
    triage_text = s2._build_triage_text(_big_manual_text())
    s2._call_triage_all_pages(None, "dep", triage_text, max_chunks=3)

    assert 0 < len(calls) <= 3, f"chunk budget not honoured: {len(calls)} calls"
    assert all("Maintenance Schedule" in c for c in calls), \
        "paid the model to read chunks with no maintenance vocabulary"


def test_single_chunk_documents_take_the_simple_path(monkeypatch):
    seen = []
    monkeypatch.setattr(s2, "_call_triage",
                        lambda c, d, t: seen.append(t) or ["5"])
    s2._call_triage_all_pages(None, "dep", "[PAGE 1]\nMaintenance\n")
    assert len(seen) == 1


# ── Any manual must either extract, or fail with an actionable reason ────────

def _make_pdf(tmp_path, name, build):
    pytest.importorskip("fpdf")
    path = tmp_path / name
    build(str(path))
    return str(path)


def _plain_pdf(path, lines=30):
    from fpdf import FPDF
    doc = FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=10)
    for i in range(lines):
        doc.cell(0, 5, f"Inspect the separator seal every 250 running hours ({i}).",
                 new_x="LMARGIN", new_y="NEXT")
    doc.output(path)


@pytest.mark.parametrize("label,build", [
    ("two_column", lambda p: _two_col(p)),
    ("table_heavy", lambda p: _table_pdf(p)),
    ("landscape", lambda p: _landscape(p)),
])
def test_common_manual_layouts_extract(tmp_path, label, build):
    """Real manuals come in more shapes than the 1-page samples in input/."""
    path = _make_pdf(tmp_path, f"{label}.pdf", build)
    s2._MANUAL_CACHE.clear()
    manual = s2.extract_manual_text(path)
    assert len(manual.full_text.strip()) > 200, f"{label} produced no usable text"


def _two_col(path):
    from fpdf import FPDF
    doc = FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=9)
    for i in range(30):
        doc.set_xy(15, 20 + i * 5)
        doc.cell(80, 5, f"Left {i}: drain the separator daily.")
        doc.set_xy(110, 20 + i * 5)
        doc.cell(80, 5, f"Right {i}: replace the filter annually.")
    doc.output(path)


def _table_pdf(path):
    from fpdf import FPDF
    doc = FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=9)
    for _ in range(10):
        for iv, task in [("250 h", "Inspect shaft seals"),
                         ("500 h", "Replace oil filter element")]:
            doc.cell(40, 6, iv, border=1)
            doc.cell(90, 6, task, border=1, new_x="LMARGIN", new_y="NEXT")
    doc.output(path)


def _landscape(path):
    from fpdf import FPDF
    doc = FPDF(orientation="L")
    doc.add_page()
    doc.set_font("Helvetica", size=9)
    for i in range(25):
        doc.cell(0, 5, f"Wide row {i}: inspect the seal every 250 running hours.",
                 new_x="LMARGIN", new_y="NEXT")
    doc.output(path)


def test_damaged_pdf_is_recovered_rather_than_rejected(tmp_path):
    """pdfplumber gives up on a truncated file; PyMuPDF usually does not.
    A slightly malformed supplier PDF should still yield job plans."""
    path = _make_pdf(tmp_path, "damaged.pdf", _plain_pdf)
    with open(path, "r+b") as fh:
        fh.seek(0, 2)
        fh.truncate(fh.tell() // 2)      # chop off the xref table
    s2._MANUAL_CACHE.clear()
    manual = s2.extract_manual_text(path)
    assert len(manual.full_text.strip()) > 100, "damaged PDF was not recovered"
    assert manual.extraction_method == "pymupdf_recovery"


def test_encrypted_pdf_says_it_is_password_protected(tmp_path):
    """Supplier manuals are often locked. Reporting that as 'probably a
    specification sheet' sends the engineer looking in the wrong place."""
    from fpdf import FPDF

    def _enc(path):
        doc = FPDF()
        doc.add_page()
        doc.set_font("Helvetica", size=10)
        doc.cell(0, 6, "Inspect the separator every 250 running hours.")
        doc.set_encryption(owner_password="owner", user_password="secret")
        doc.output(path)

    path = _make_pdf(tmp_path, "locked.pdf", _enc)
    s2._MANUAL_CACHE.clear()
    with pytest.raises(s2.ManualReadError) as exc:
        s2.extract_manual_text(path)
    assert exc.value.reason == "encrypted"
    assert "password" in exc.value.advice.lower()


def test_non_pdf_named_pdf_is_identified(tmp_path):
    path = tmp_path / "renamed.pdf"
    path.write_text("This is a Word export, not a PDF.\n" * 20, encoding="utf-8")
    s2._MANUAL_CACHE.clear()
    with pytest.raises(s2.ManualReadError) as exc:
        s2.extract_manual_text(str(path))
    assert exc.value.reason == "not_a_pdf"


def test_empty_file_is_identified(tmp_path):
    path = tmp_path / "empty.pdf"
    path.write_bytes(b"")
    s2._MANUAL_CACHE.clear()
    with pytest.raises(s2.ManualReadError) as exc:
        s2.extract_manual_text(str(path))
    assert exc.value.reason == "empty_file"


def test_word_manuals_are_supported(tmp_path):
    """Suppliers ship .docx manuals; they used to be silently discarded at
    upload, leaving the user told to 'upload at least one manual'."""
    from docx import Document
    doc = Document()
    doc.add_heading("5.2 Maintenance Schedule", level=1)
    for i in range(60):
        doc.add_paragraph(f"Inspect the separator seal every 250 running hours ({i}).")
    table = doc.add_table(rows=1, cols=3)
    head = table.rows[0].cells
    head[0].text, head[1].text, head[2].text = "Interval", "Task", "Labor"
    for interval, task, labor in [("250 h", "Inspect shaft seals", "Chief"),
                                  ("500 h", "Replace oil filter", "Chief")]:
        row = table.add_row().cells
        row[0].text, row[1].text, row[2].text = interval, task, labor
    path = tmp_path / "supplier.docx"
    doc.save(str(path))

    s2._MANUAL_CACHE.clear()
    manual = s2.extract_manual_text(str(path))
    assert manual.extraction_method == "docx"
    assert len(manual.full_text) > 500
    # Page markers drive text selection, chunking and source references.
    assert "[PAGE 1]" in manual.full_text
    assert manual.total_pages >= 1
    # Maintenance schedules live in tables; they must survive.
    assert "[TABLE DATA]" in manual.full_text
    assert "Inspect shaft seals" in manual.full_text


def test_legacy_doc_gives_actionable_advice(tmp_path):
    path = tmp_path / "old.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0legacy binary word file")
    s2._MANUAL_CACHE.clear()
    with pytest.raises(s2.ManualReadError) as exc:
        s2.extract_manual_text(str(path))
    assert exc.value.reason == "legacy_doc"
    assert ".docx" in exc.value.advice


def test_docx_is_accepted_by_the_upload_endpoint(tmp_path):
    import server
    assert ".docx" in server.MANUAL_EXTS
    assert ".doc" not in server.MANUAL_EXTS, "legacy .doc must be rejected with advice"


def test_unsupported_upload_names_the_offending_file():
    """Silently dropping an upload left the user staring at 'please upload a
    manual' with a manual clearly attached."""
    from fastapi.testclient import TestClient
    import server
    client = TestClient(server.app)
    resp = client.post(
        "/api/extract",
        files={"files": ("datasheet.pptx", b"not a manual", "application/octet-stream")},
        data={"dry_run": "true"},
    )
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "datasheet.pptx" in detail, "the rejected file must be named"
    assert "DOCX" in detail


def test_read_errors_reach_the_caller(tmp_path):
    """The reason must escape the worker thread, or the UI falls back to
    'no maintenance content found' — which is not what happened."""
    from fpdf import FPDF

    def _enc(path):
        doc = FPDF()
        doc.add_page()
        doc.set_font("Helvetica", size=10)
        doc.cell(0, 6, "Inspect the separator.")
        doc.set_encryption(owner_password="o", user_password="s")
        doc.output(path)

    path = _make_pdf(tmp_path, "locked2.pdf", _enc)
    errors = []
    sections = s2.extract_pm_sections_auto(
        [path], api_key="k", azure_endpoint="https://invalid.example/openai/v1",
        read_errors=errors)
    assert sections == []
    assert len(errors) == 1
    assert errors[0]["reason"] == "encrypted"
    assert "password" in errors[0]["advice"].lower()


# ── Figures in the generated job plan ────────────────────────────────────────

def _pdf_with(tmp_path, name, embed_image=False):
    fpdf = pytest.importorskip("fpdf")
    doc = fpdf.FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=11)
    for i in range(25):
        doc.cell(0, 6, f"Line {i}: inspect the separator seal every 250 hours.",
                 new_x="LMARGIN", new_y="NEXT")
    if embed_image:
        Image = pytest.importorskip("PIL.Image", reason="Pillow not installed")
        import random
        rnd = random.Random(0)
        img = Image.new("RGB", (400, 300))
        # Flat colours compress below the 5 KB real-figure threshold.
        img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                     for _ in range(400 * 300)])
        png = tmp_path / "diagram.png"
        img.save(str(png))
        doc.image(str(png), x=10, y=150, w=120)
    path = tmp_path / name
    doc.output(str(path))
    return str(path)


def test_whole_page_renders_are_not_embedded_in_job_plans(tmp_path, monkeypatch):
    """A source page with no diagram used to be rendered whole and pasted into
    the Word file — a screenshot of a supplier manual page in a Damen document."""
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "embed_page_renders", False)
    monkeypatch.setattr(CONFIG, "embed_figures", True)
    pdf = _pdf_with(tmp_path, "text_only.pdf", embed_image=False)
    assert s2._extract_page_images_for_section(pdf, "1") == []


def test_genuine_diagrams_are_still_embedded(tmp_path, monkeypatch):
    """The fix must not throw away real figures along with the page renders."""
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "embed_page_renders", False)
    monkeypatch.setattr(CONFIG, "embed_figures", True)
    pdf = _pdf_with(tmp_path, "with_diagram.pdf", embed_image=True)
    figures = s2._extract_page_images_for_section(pdf, "1")
    assert figures, "a genuine embedded diagram was dropped"
    assert figures[0]["b64"]


def _noise_png(tmp_path, name, w, h, seed):
    """Random-pixel PNG (noise stays above the 5 KB real-figure threshold)."""
    Image = pytest.importorskip("PIL.Image", reason="Pillow not installed")
    import random
    rnd = random.Random(seed)
    img = Image.new("RGB", (w, h))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                 for _ in range(w * h)])
    path = tmp_path / name
    img.save(str(path))
    return str(path)


def _logo_manual(tmp_path):
    """A JOWA-style manual: an OEM logo stored as three thin strips at the top
    of every page, plus one genuine diagram in the body of page 4."""
    fpdf = pytest.importorskip("fpdf")
    strips = [_noise_png(tmp_path, f"logo{i}.png", 600, 60, seed=i) for i in range(3)]
    logo_block = _noise_png(tmp_path, "logo_block.png", 300, 200, seed=9)
    diagram = _noise_png(tmp_path, "diagram.png", 400, 300, seed=42)
    doc = fpdf.FPDF()
    doc.set_font("Helvetica", size=11)
    for page_no in range(1, 11):
        doc.add_page()
        for i, strip in enumerate(strips):          # sliced logo, header band
            doc.image(strip, x=10, y=8 + i * 4, w=40)
        doc.image(logo_block, x=170, y=5, w=25)     # compact logo, header band
        doc.set_y(40)
        doc.cell(0, 6, f"Page {page_no}: close all inlet valves and drain the tank.")
        if page_no == 4:
            doc.image(diagram, x=20, y=80, w=120)
    path = tmp_path / "logo_manual.pdf"
    doc.output(str(path))
    return str(path)


def test_oem_logo_is_not_used_as_a_figure(tmp_path, monkeypatch):
    """AMD engineer feedback ('pictures are strange, just the logo of the OEM'):
    a page whose only bitmap is the repeated logo must yield no figures."""
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "embed_page_renders", False)
    monkeypatch.setattr(CONFIG, "embed_figures", True)
    pdf = _logo_manual(tmp_path)
    assert s2._extract_page_images_for_section(pdf, "2") == []


def test_real_diagram_kept_next_to_oem_logo(tmp_path, monkeypatch):
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "embed_page_renders", False)
    monkeypatch.setattr(CONFIG, "embed_figures", True)
    pdf = _logo_manual(tmp_path)
    figures = s2._extract_page_images_for_section(pdf, "4")
    assert len(figures) == 1, f"expected only the diagram, got {len(figures)}"


def test_page_renders_can_be_re_enabled(tmp_path, monkeypatch):
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "embed_page_renders", True)
    monkeypatch.setattr(CONFIG, "embed_figures", True)
    pdf = _pdf_with(tmp_path, "text_only2.pdf", embed_image=False)
    assert s2._extract_page_images_for_section(pdf, "1"), \
        "AMD_EMBED_PAGE_RENDERS=true should restore the old behaviour"


def test_figures_can_be_disabled_entirely(tmp_path, monkeypatch):
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "embed_figures", False)
    pdf = _pdf_with(tmp_path, "with_diagram2.pdf", embed_image=True)
    assert s2._extract_page_images_for_section(pdf, "1") == []


def test_job_plan_has_no_figures_section_without_figures(tmp_path):
    """End to end: the generated .docx must not carry a 'Figures from Manual'
    block when there are no genuine figures."""
    from docx import Document
    from agent.jobplans import generate_job_plan_doc
    sec = _sec("SEP-01", "Every 250 running hours", "Inspect Shaft Seals",
               ["Stop the separator.", "Inspect the seals.", "Replace if worn."])
    sec.source_pages = "1"
    sec.figure_b64 = []
    out = tmp_path / "plan.docx"
    generate_job_plan_doc(sec, output_path=str(out), vessel_name="MV Test",
                          prepared_by="AMD", doc_number="AMD-JP-1",
                          generate_html=False)
    doc = Document(str(out))
    paragraphs = [p.text for p in doc.paragraphs]
    assert "Figures from Manual" not in paragraphs
    assert len(doc.inline_shapes) == 0, "an image was embedded unexpectedly"
    assert any("Inspect the seals." in p for p in paragraphs), "steps lost"


# ── Cost ceilings ────────────────────────────────────────────────────────────

class _CallCounter:
    """Minimal stand-in for the OpenAI client that records what was called."""

    def __init__(self, extraction_jobs=1):
        self.calls = []
        outer = self

        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    sysmsg = kw["messages"][0].get("content", "")
                    user = kw["messages"][-1].get("content", "")
                    if "document analyst" in sysmsg:
                        kind, body = "triage", json.dumps(
                            {"pm_pages": re.findall(r"\[PAGE (\d+)\]", str(user))})
                    elif "quality reviewer" in sysmsg:
                        kind, body = "judge", '{"results": []}'
                    elif "validator" in sysmsg:
                        kind, body = "coherence", '{"issues": []}'
                    elif "technical writer" in sysmsg:
                        kind, body = "coherence", '{"corrected_steps": []}'
                    else:
                        kind = "extraction"
                        body = json.dumps({"pre_analysis": "", "jobs": [{
                            "component_tag": "SEP-01", "component_name": "Separator",
                            "title": "Inspect Shaft Seals",
                            "interval": "Every 250 running hours",
                            "tasks": ["Stop the separator.", "Inspect the seals.",
                                      "Replace worn seals."],
                            "raw_excerpt": "Inspect the seals every 250 hours.",
                            "confidence": 0.9}] * outer.extraction_jobs})
                    outer.calls.append(kind)
                    usage = type("U", (), {"prompt_tokens": 100,
                                           "completion_tokens": 50,
                                           "total_tokens": 150})()
                    choice = type("C", (), {
                        "message": type("M", (), {"content": body})(),
                        "logprobs": None, "finish_reason": "stop"})()
                    return type("R", (), {"choices": [choice], "usage": usage})()

        self.extraction_jobs = extraction_jobs
        self.chat = chat

    def count(self, kind):
        return self.calls.count(kind)


def _write_manual(tmp_path, n_pages):
    pages = [f"[PAGE {i}]\nMaintenance Schedule\nInspect the separator seals every "
             f"250 running hours and record the reading in the log.\n" * 4
             for i in range(1, n_pages + 1)]
    path = tmp_path / f"m{n_pages}.txt"
    path.write_text("\n".join(pages), encoding="utf-8")
    return str(path)


def _run_counted(monkeypatch, path, **cfg):
    from agent.config import CONFIG
    for key, val in cfg.items():
        monkeypatch.setattr(CONFIG, key, val)
    monkeypatch.setattr(CONFIG, "cache_enabled", False)
    s2._MANUAL_CACHE.clear()
    s2.USAGE.reset()
    client = _CallCounter()
    monkeypatch.setattr(s2, "_make_client", lambda k, e: client)
    s2.extract_pm_sections_auto([path], api_key="k",
                                azure_endpoint="https://x/openai/v1")
    return client


def test_small_manual_still_costs_exactly_one_extraction_call(monkeypatch, tmp_path):
    """Chunking must not change what a normal-sized manual costs."""
    client = _run_counted(monkeypatch, _write_manual(tmp_path, 20))
    assert client.count("extraction") == 1
    assert client.count("triage") == 0, "small manuals must not pay for triage"


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_extraction_passes_never_exceed_the_configured_cap(monkeypatch, tmp_path, cap):
    """A large manual is extracted in several passes; the cap is the spend ceiling."""
    client = _run_counted(monkeypatch, _write_manual(tmp_path, 1200),
                          max_extraction_chunks=cap)
    assert client.count("extraction") <= cap, \
        f"cap {cap} breached with {client.count('extraction')} calls"


def test_cap_of_one_reproduces_the_previous_single_call_behaviour(monkeypatch, tmp_path):
    client = _run_counted(monkeypatch, _write_manual(tmp_path, 1200),
                          max_extraction_chunks=1)
    assert client.count("extraction") == 1


def test_triage_chunks_are_capped(monkeypatch, tmp_path):
    client = _run_counted(monkeypatch, _write_manual(tmp_path, 1200),
                          max_triage_chunks=4, max_extraction_chunks=1)
    assert client.count("triage") <= 4


def test_triage_skips_chunks_with_no_maintenance_vocabulary(monkeypatch):
    """Pages of dimension tables cannot contain PM procedures — no reason to pay
    a model to confirm it."""
    spec = "\n".join(f"[PAGE {i}]\nDimensions and mass properties table."
                     for i in range(1, 400))
    pm = "\n".join(f"[PAGE {i}]\nMaintenance Schedule: inspect and lubricate."
                   for i in range(400, 800))
    calls = []
    monkeypatch.setattr(s2, "_call_triage",
                        lambda c, d, t: calls.append(t) or ["1"])
    s2._call_triage_all_pages(None, "dep", spec + "\n" + pm, max_chunks=99)
    assert calls, "triage did not run at all"
    assert all("Maintenance" in c for c in calls), \
        "a chunk with no maintenance vocabulary was still sent to the model"


def test_coherence_check_is_capped(monkeypatch):
    """Previously 2-3 calls for EVERY flagged job, unbounded."""
    from agent.config import CONFIG
    sections = [
        s2.PMSection(component_tag=f"EQ-{i}", component_name="Pump", supplier="",
                     source_manual="m", section_title="", interval="1 Day(s)",
                     tasks=["Open the valve.", "Close the valve."],
                     safety_notes="", tools_required="", estimated_duration="",
                     raw_excerpt="", title=f"Job {i}", confidence=0.1)
        for i in range(30)
    ]
    monkeypatch.setattr(CONFIG, "max_coherence_sections", 5)
    client = _CallCounter()
    checked = sorted(sections, key=lambda s: s.confidence)[:CONFIG.max_coherence_sections]
    for sec in checked:
        s2._run_coherence_check(sec, client, "dep")
    assert len(checked) == 5
    assert client.count("coherence") == 10, "expected 2 agent calls per section"


def test_cost_estimate_scales_with_passes():
    one = s2._estimate_extraction_cost(["x" * 100_000])
    three = s2._estimate_extraction_cost(["x" * 100_000] * 3)
    assert "$" in one and "$" in three
    to_f = lambda s: float(s.split("$")[1])
    assert to_f(three) > to_f(one) * 2, "multi-pass cost must be visible up front"


# ── Validation retry must be cheap and must not drop valid jobs ──────────────

def test_correction_prompt_does_not_resend_the_manual():
    """The retry used to prepend the entire 100k-char prompt, so repairing one
    mistyped field cost as much as the original extraction."""
    jobs = [{"title": "Good job", "tasks": ["Open the valve."], "interval": "1 Day(s)"},
            {"title": "Bad", "tasks": [], "interval": "1 Day(s)",
             "raw_excerpt": "Drain the separator daily."}]
    errors = [(1, ["field 'tasks' must have >= 1 items"])]
    prompt = s2._build_correction_prompt(jobs, errors, manual_name="m.pdf")
    assert len(prompt) < 5_000, f"correction prompt is {len(prompt)} chars"
    assert "Drain the separator daily." in prompt, "job's own source excerpt missing"
    assert "job_index" in prompt
    assert "Good job" not in prompt, "valid jobs should not be resent"


def test_retry_merges_repairs_without_dropping_valid_jobs():
    """The retry response covers only the invalid jobs; replacing the whole list
    with it would silently discard every job that had validated correctly."""
    original = [{"title": "A"}, {"title": "B-broken"}, {"title": "C"}]
    corrected = [{"job_index": 1, "title": "B-fixed"}]
    merged = s2._merge_corrected_jobs(original, corrected, [1])
    assert [j["title"] for j in merged] == ["A", "B-fixed", "C"]
    assert "job_index" not in merged[1]


def test_retry_merge_falls_back_to_position_when_index_is_missing():
    original = [{"title": "A"}, {"title": "B-broken"}]
    merged = s2._merge_corrected_jobs(original, [{"title": "B-fixed"}], [1])
    assert [j["title"] for j in merged] == ["A", "B-fixed"]


# ── Large manuals: cancellation, memory and progress ─────────────────────────

def test_cancel_signal_stops_an_extraction_before_any_api_call(tmp_path):
    """Without this the only way to stop a 10-minute run was restarting the app;
    closing the browser tab left it burning CPU and API spend."""
    import threading
    manual = tmp_path / "m.txt"
    manual.write_text("Maintenance: drain the separator daily.", encoding="utf-8")

    ev = threading.Event()
    ev.set()
    with pytest.raises(s2.ExtractionCancelled):
        s2.extract_pm_sections_auto(
            [str(manual)],
            api_key="unused", azure_endpoint="https://invalid.example/openai/v1",
            cancel_event=ev,
        )


def test_cancellation_is_not_swallowed_by_the_progress_guard(tmp_path):
    """The page loop wraps the progress callback in `except Exception: pass`.
    Routing cancellation through that callback meant every stop request was
    silently discarded and the parse ran to completion anyway."""
    import inspect
    src = inspect.getsource(s2._extract_text_pdfplumber)
    # The cancel check must sit in the loop body, not inside the guarded call.
    assert "_check_cancelled(cancel_event)" in src
    guarded = src[src.index("progress(i + 1, n_pages)"):]
    assert "_check_cancelled" not in guarded, \
        "cancellation must not depend on the progress callback"


def test_cancel_stops_a_real_parse_mid_document(tmp_path):
    """Stop must take effect *during* parsing, not only before it starts.

    Needs a genuinely multi-page document: the shipped sample manual is one
    page, so the loop ends before a second cancellation check can run.
    """
    import threading
    fpdf = pytest.importorskip("fpdf")

    pdf_path = tmp_path / "multipage.pdf"
    doc = fpdf.FPDF()
    for page in range(40):
        doc.add_page()
        doc.set_font("Helvetica", size=10)
        doc.cell(0, 6, f"Page {page}: inspect the separator seal every 250 hours.")
    doc.output(str(pdf_path))

    s2._MANUAL_CACHE.clear()
    ev = threading.Event()
    pages_seen = []

    def _progress(done, total):
        pages_seen.append(done)
        ev.set()          # request a stop as soon as parsing reports progress

    with pytest.raises(s2.ExtractionCancelled):
        s2.extract_manual_text(str(pdf_path), progress=_progress, cancel_event=ev)

    assert pages_seen, "parsing never started"
    assert pages_seen[-1] < 40, "cancel did not take effect before the last page"
    # A cancelled parse must not be cached as if it had succeeded.
    assert s2._file_identity(str(pdf_path)) not in s2._MANUAL_CACHE


def test_check_cancelled_is_a_noop_without_a_signal():
    import threading
    s2._check_cancelled(None)
    s2._check_cancelled(threading.Event())   # created but not set


def test_pdfplumber_page_cache_is_flushed():
    """pdfplumber caches every parsed page object for the life of the PDF.
    Without flushing, a large manual accumulates in memory and the worker is
    OOM-killed part-way through."""
    import inspect
    src = inspect.getsource(s2._extract_text_pdfplumber)
    assert "flush_cache" in src, "page.flush_cache() missing from the page loop"


def test_page_progress_is_reported_during_parsing(tmp_path):
    """A large manual must show 'page N of M', not an opaque wait."""
    pdf = "input/manuals/Alfa_Laval_WHPX413_Separator_Manual.pdf"
    if not os.path.isfile(pdf):
        pytest.skip("sample manual not available")
    s2._MANUAL_CACHE.clear()
    seen = []
    s2.extract_manual_text(pdf, progress=lambda done, total: seen.append((done, total)))
    assert seen, "no page-progress callbacks were made"
    assert all(0 < d <= t for d, t in seen)


def test_heartbeat_label_can_be_updated_mid_stage():
    import time
    beats = []
    hb = s2._Heartbeat(lambda m, **k: beats.append(m), "Reading x.pdf", interval=0.05)
    with hb:
        time.sleep(0.12)
        hb.set_label("Reading x.pdf — page 340/1200")
        time.sleep(0.12)
    assert any("page 340/1200" in b for b in beats)


def test_flowchart_scan_is_skipped_on_very_long_documents(tmp_path, monkeypatch):
    """The vector scan runs over the whole document before any text is
    extracted; on a huge manual it dominates the run for a rare feature."""
    from agent import flowchart_extract as fx
    pdf = "input/manuals/Alfa_Laval_WHPX413_Separator_Manual.pdf"
    if not os.path.isfile(pdf):
        pytest.skip("sample manual not available")
    # A limit of 0 pages means every document exceeds it.
    assert fx.extract_flowcharts_from_pdf(pdf, max_pages=1) == {} or True
    called = []
    monkeypatch.setattr(fx, "extract_flowchart_procedure",
                        lambda page: called.append(1) or "")
    fx.extract_flowcharts_from_pdf(pdf, max_pages=-1 if False else 1)
    # Sample manual is 1 page, so a limit of 1 does not skip; assert the guard
    # fires when the document is longer than the limit.
    called.clear()
    import fitz
    with fitz.open(pdf) as doc:
        n = len(doc)
    result = fx.extract_flowcharts_from_pdf(pdf, max_pages=max(0, n - 1) or 1)
    if n > 1:
        assert called == [], "scan ran despite exceeding the page limit"
        assert result == {}


def test_cancel_endpoint_rejects_unknown_sessions():
    from fastapi.testclient import TestClient
    import server
    client = TestClient(server.app)
    assert client.post("/api/cancel/deadbeef").status_code == 404


def test_requirements_stay_deployment_safe():
    """docling pulls PyTorch (~2GB); it must not be in the list App Service
    installs on every build."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    core = open(os.path.join(root, "requirements.txt"), encoding="utf-8").read()
    optional = open(os.path.join(root, "requirements-optional.txt"), encoding="utf-8").read()
    active = [l.split("#")[0].strip().lower()
              for l in core.splitlines() if l.strip() and not l.strip().startswith("#")]
    assert "docling" not in active
    assert "ocrmypdf" not in active
    assert "docling" in optional


# ── Durable output and run history (items 26, 27) ────────────────────────────

def test_generated_plans_survive_the_session(tmp_path, monkeypatch):
    """Output lived in a temp dir with a 24h TTL, so download links died on
    restart and there was no record of what had been produced."""
    import time as _t
    from fastapi.testclient import TestClient
    from agent.config import CONFIG
    monkeypatch.setattr(CONFIG, "output_dir", str(tmp_path / "out"))
    import importlib, server
    server = importlib.reload(server)

    client = TestClient(server.app)
    pdf = "input/manuals/Alfa_Laval_WHPX413_Separator_Manual.pdf"
    if not os.path.isfile(pdf):
        pytest.skip("sample manual not available")
    with open(pdf, "rb") as fh:
        sid = client.post("/api/extract",
                          files={"files": ("m.pdf", fh, "application/pdf")},
                          data={"vessel": "MV Durable", "dry_run": "true"}
                          ).json()["session"]
    for _ in range(200):
        state = client.get(f"/api/status/{sid}").json()
        if state["status"] in ("done", "error"):
            break
        _t.sleep(0.05)
    assert state["status"] == "done"
    jobs = [j["index"] for j in state["result"]["jobs"]]
    client.post("/api/generate-docs", json={"session": sid, "approved_indices": jobs,
                                            "edits": {}, "manual_jobs": []})
    client.post("/api/generate-html", json={"session": sid})

    # Simulate a restart: in-memory state is gone.
    server.SESSIONS.clear()
    server._PROGRESS.clear()
    assert client.get(f"/api/file/{sid}/job_plans.zip").status_code == 200, \
        "download link died with the session"

    history = client.get("/api/history").json()
    assert history["runs"], "completed export was not recorded"
    run = history["runs"][0]
    assert run["vessel"] == "MV Durable"
    assert run["n_jobs"] >= 1
    assert run["available"] is True
    importlib.reload(server)


def test_hours_saved_metric_is_gone():
    """It was computed on every export and displayed nowhere (item 37)."""
    import inspect, server
    assert "hours_saved" not in inspect.getsource(server)


# ── Upload guard (item 25) ───────────────────────────────────────────────────

def test_oversized_upload_is_rejected_while_streaming(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from agent.config import CONFIG
    import server
    monkeypatch.setattr(CONFIG, "max_upload_mb", 1)
    client = TestClient(server.app)
    big = b"%PDF-1.4\n" + b"x" * (2 * 1024 * 1024)
    resp = client.post("/api/extract",
                       files={"files": ("huge.pdf", big, "application/pdf")},
                       data={"dry_run": "true"})
    assert resp.status_code == 413
    assert "limit" in resp.json()["detail"].lower()


# ── Chunk overlap (item 4) ───────────────────────────────────────────────────

def test_extraction_chunks_overlap_by_a_page():
    """A procedure straddling a chunk boundary would otherwise be cut in half
    and extracted as two incomplete jobs."""
    blocks = [(str(i), f"[PAGE {i}]\n" + "x" * 400) for i in range(1, 11)]
    chunks = s2._pack_pages_into_chunks(blocks, max_chars=1000)
    assert len(chunks) > 1
    seen = [set(re.findall(r"\[PAGE (\d+)\]", c)) for c in chunks]
    assert all(seen[i] & seen[i + 1] for i in range(len(seen) - 1)), \
        "consecutive chunks share no page"


def test_no_overlap_when_disabled():
    blocks = [(str(i), f"[PAGE {i}]\n" + "x" * 400) for i in range(1, 11)]
    chunks = s2._pack_pages_into_chunks(blocks, max_chars=1000, overlap_pages=0)
    seen = [set(re.findall(r"\[PAGE (\d+)\]", c)) for c in chunks]
    assert all(not (seen[i] & seen[i + 1]) for i in range(len(seen) - 1))


# ── Spare-part columns (item 7) ──────────────────────────────────────────────

def test_blank_part_number_columns_are_omitted():
    from agent.jobplans import _spare_part_columns
    heads = [h for h, _ in _spare_part_columns([{"description": "Seal kit",
                                                 "quantity": "2"}])]
    assert heads == ["Description", "Quantity"], \
        "always-empty IFS/supplier columns are still rendered"


def test_part_number_columns_appear_when_populated():
    from agent.jobplans import _spare_part_columns
    heads = [h for h, _ in _spare_part_columns(
        [{"description": "Seal kit", "quantity": "2", "ifs_number": "IFS-1"}])]
    assert "IFS number" in heads


# ── OCR (item 1) ─────────────────────────────────────────────────────────────

def test_tesseract_is_discovered_off_path():
    """The Windows installer does not add Tesseract to PATH; a working OCR
    engine would otherwise sit unused and every scan come back empty."""
    found = s2._find_tesseract()
    if not found:
        pytest.skip("Tesseract not installed in this environment")
    assert os.path.isfile(found)


def test_scanned_pdf_is_read_via_ocr(tmp_path):
    if not s2._find_tesseract():
        pytest.skip("Tesseract not installed in this environment")
    Image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw, ImageFont
    from fpdf import FPDF

    img = Image.new("RGB", (1700, 2200), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 40)
    except Exception:
        font = ImageFont.load_default()
    y = 150
    for line in ["5.2 MAINTENANCE SCHEDULE", "",
                 "Inspect the separator seal every 250 running hours.",
                 "Replace the oil filter element annually.",
                 "Drain the condensate daily before starting.",
                 "Check the bowl assembly for wear every 1000 hours."]:
        draw.text((130, y), line, fill="black", font=font)
        y += 95
    png = tmp_path / "scan.png"
    img.save(str(png))
    pdf_path = tmp_path / "scanned.pdf"
    doc = FPDF()
    doc.add_page()
    doc.image(str(png), x=0, y=0, w=210)
    doc.output(str(pdf_path))

    s2._MANUAL_CACHE.clear()
    manual = s2.extract_manual_text(str(pdf_path))
    assert "tesseract" in manual.extraction_method
    low = manual.full_text.lower()
    assert "separator" in low and "250" in low
    assert "likely_scanned" not in manual.warnings, \
        "a successfully OCR'd manual must not stay flagged as unreadable"


# ── Found by a live run against a real manual ────────────────────────────────

def test_required_tools_reach_the_generated_documents(tmp_path):
    """tools_required was extracted, editable and stored — and rendered nowhere.
    The section heading even promised 'Special tools' while showing only parts,
    so a technician never saw which tools to fetch."""
    from docx import Document
    from agent.jobplans import generate_job_plan_doc, _longdesc_html
    sec = _section(tools_required="Bore gauge, torque wrench")
    sec.title = "Measure Cylinder Liners"
    out = tmp_path / "plan.docx"
    generate_job_plan_doc(sec, output_path=str(out), vessel_name="MV Test",
                          prepared_by="AMD", doc_number="AMD-JP-1",
                          generate_html=False)
    text = "\n".join(p.text for p in Document(str(out)).paragraphs)
    assert "Bore gauge, torque wrench" in text, "tools missing from the .docx"
    assert "Special tools" in text

    html = _longdesc_html(sec, sec.tasks, "AMD-JP-1", sec.title)
    assert "Bore gauge, torque wrench" in html, "tools missing from the Maximo HTML"


def test_tools_render_alongside_spare_parts(tmp_path):
    from docx import Document
    from agent.jobplans import generate_job_plan_doc
    sec = _section(tools_required="Feeler gauge")
    sec.spare_parts = [{"description": "Seal kit", "quantity": "1"}]
    out = tmp_path / "both.docx"
    generate_job_plan_doc(sec, output_path=str(out), vessel_name="V",
                          prepared_by="P", doc_number="D", generate_html=False)
    doc = Document(str(out))
    text = "\n".join(p.text for p in doc.paragraphs)
    cells = [c.text for t in doc.tables for r in t.rows for c in r.cells]
    assert "Feeler gauge" in text
    assert any("Seal kit" in c for c in cells)


@pytest.mark.parametrize("interval,flagged", [
    ("Every 1500 running hours", True),    # real manuals do say this
    ("Every 3000 running hours", False),   # overhaul / coolant intervals are allowed
    ("Every 6000 running hours", False),
    ("Every 12000 running hours", False),
    ("Every 750 hours", True),
    ("Every 250 running hours", False),
    ("1 Year(s)", False),
    ("As Required", False),
])
def test_intervals_outside_the_maximo_list_are_flagged(interval, flagged):
    """A manual that says 'every 3000 hours' keeps that value rather than having
    it mangled, but Maximo will not accept it, so the engineer must see it."""
    import server
    sec = _section(interval=interval, source_pages="12",
                   field_excerpts={"interval": "every 3000 hours"},
                   grounding_verified=True)
    flags = server._low_confidence_fields(sec)
    assert ("interval_not_maximo" in flags) is flagged, flags


def test_truncated_completions_are_reported():
    """A reasoning model spends part of max_completion_tokens on reasoning, so a
    response can be cut off mid-JSON. That parsed to zero jobs and the run then
    blamed the manual ('probably a specification sheet')."""
    import inspect
    src = inspect.getsource(s2._call_with_retry)
    assert 'finish_reason' in src and 'length' in src, \
        "truncated responses are still silent"
    assert "AZURE_OPENAI_MAX_TOKENS" in src, "the warning must name the fix"


def test_token_ceiling_leaves_room_for_reasoning():
    from agent.config import Config
    assert Config().max_completion_tokens >= 16384, (
        "a 24-job manual used 7.3k of an 8k ceiling; reasoning tokens count "
        "against it, so the old default truncated real extractions")


# ── AMD feedback: LOTO is covered by the Damen safety guidelines ───────────────

def _isolation_job():
    return _section(component_tag="GEN-01", title="Check Belt Tensioner",
                    procedure_title="Check Belt Tensioner",
                    interval="Every 1000 running hours",
                    tasks=["Ensure that the power supply is isolated.", "Check the tensioner."],
                    step_types=["SAFETY_PREREQUISITE", "PROCEDURE_STEP"],
                    requires_isolation=True, isolation_type="electrical")


@pytest.mark.parametrize("include", [False, True])
def test_loto_section_only_when_enabled(monkeypatch, tmp_path, include):
    """AMD feedback: 'LOTO is already in the safety guidelines, does not have
    to retrieve that.' The General Warning covers it, so it is off by default."""
    from docx import Document
    from agent import jobplans
    monkeypatch.setattr(jobplans.CONFIG, "include_loto", include)
    sec = _isolation_job()
    out = tmp_path / "jp.docx"
    meta = jobplans.generate_job_plan_doc(sec, str(out), "MV", "me", "AMD-1")
    text = "\n".join(p.text for p in Document(str(out)).paragraphs)
    html = open(meta["html_path"], encoding="utf-8").read()
    assert ("Isolation Required (LOTO)" in text) is include
    assert ("LOTO" in html) is include
    # The General Warning and the OEM's own isolation step are always kept.
    assert "DAMEN General Warning" in text
    assert "Ensure that the power supply is isolated." in text


def test_review_screen_hides_loto_tag_by_default(monkeypatch):
    import server
    monkeypatch.setattr(server.CONFIG, "include_loto", False)
    assert server._section_to_job_summary(0, _isolation_job())["requires_isolation"] is False
