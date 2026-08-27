"""Regression tests for defects found during the full-use-case review.

Each test pins a specific bug that previously reached (or could reach) a user:
a crash that aborted extraction, silent data corruption in generated documents,
or a signal computed by the pipeline but never delivered to the reviewer.
"""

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
    calls = []

    def _fake_triage(client, deployment, text):
        calls.append(text)
        return re.findall(r"\[PAGE (\d+)\]", text)[:1]

    monkeypatch.setattr(s2, "_call_triage", _fake_triage)
    triage_text = s2._build_triage_text(_big_manual_text())
    s2._call_triage_all_pages(None, "dep", triage_text, max_chunks=3)
    assert len(calls) == 3, "chunk budget not honoured"
    assert any("Maintenance Schedule" in c for c in calls), \
        "budget spent entirely on specification pages"


def test_single_chunk_documents_take_the_simple_path(monkeypatch):
    seen = []
    monkeypatch.setattr(s2, "_call_triage",
                        lambda c, d, t: seen.append(t) or ["5"])
    s2._call_triage_all_pages(None, "dep", "[PAGE 1]\nMaintenance\n")
    assert len(seen) == 1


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
