"""
Drawings without a text layer (agent/drawings.py).

Modelled on the JOWA calorifier manual: its P&ID (PDF page 10) is drawn
sideways and every letter is converted to lines, so the PDF has NO text for
it. The job plan still needs the diagram (Figure 1) and its valve/item list
as a copyable table (Table 2), after the step that sets the valves.
"""
import json
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

fitz = pytest.importorskip("fitz")

from agent import drawings as D
from agent import step2_analyze_manuals as s2


def _outlined_drawing_page(doc, sideways=True):
    """A drawing page with no text layer: a frame, a 'diagram' and lettering
    drawn as small boxes (outlined text), running up the page when sideways."""
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(20, 20, 575, 822))                       # sheet frame
    page.draw_rect(fitz.Rect(250, 100, 400, 450))                     # the tank
    for col in range(40):                                             # "letters"
        for k in range(10):
            x, y = 100 + col * 11, 500 + k * 6
            r = fitz.Rect(x, y, x + 4, y + 5) if sideways else fitz.Rect(y - 400, x, y - 395, x + 4)
            page.draw_rect(r)
    return page


def _pdf(tmp_path, pages):
    doc = fitz.open()
    for kind in pages:
        if kind == "text":
            doc.new_page().insert_text((72, 72), "Section 2.4 Process and instrument diagram")
        else:
            _outlined_drawing_page(doc, sideways=(kind == "sideways"))
    path = tmp_path / "manual.pdf"
    doc.save(str(path))
    doc.close()
    return str(path)


# ── Finding and orienting drawing pages ───────────────────────────────────────

def test_textless_drawing_pages_are_found_and_text_pages_are_not(tmp_path):
    with fitz.open(_pdf(tmp_path, ["text", "sideways", "text"])) as doc:
        assert D.find_textless_drawings(doc) == [2]


def test_sideways_outlined_lettering_is_detected(tmp_path):
    with fitz.open(_pdf(tmp_path, ["sideways", "upright"])) as doc:
        assert D.glyph_orientation(doc[0]) == "vertical"
        assert D.candidate_rotations(doc[0]) == [90, -90]
        assert D.glyph_orientation(doc[1]) == "horizontal"
        assert D.candidate_rotations(doc[1]) == [0]


def test_grid_cells_map_back_to_the_page(tmp_path):
    with fitz.open(_pdf(tmp_path, ["upright"])) as doc:
        page = doc[0]
        r = D.cells_to_rect(page, 0, {"from": "A1", "to": "E5"}, pad=0)
        assert r == fitz.Rect(0, 0, page.rect.width / 2, page.rect.height / 2)
        # Turned -90: the upright image's top-left quarter is the page's
        # top-right quarter.
        r = D.cells_to_rect(page, -90, {"from": "A1", "to": "E5"}, pad=0)
        assert abs(r.x0 - page.rect.width / 2) < 1 and abs(r.y1 - page.rect.height / 2) < 1
        assert D.cells_to_rect(page, 0, {"from": "Z9", "to": "A1"}) is None


def test_figure_crop_keeps_the_diagram_and_drops_frame_and_far_pieces(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(20, 20, 575, 822))           # frame: never part of the figure
    page.draw_rect(fitz.Rect(100, 100, 300, 300))         # diagram
    page.draw_rect(fitz.Rect(310, 150, 330, 160))         # its label, close by
    page.draw_rect(fitz.Rect(420, 380, 440, 390))         # piece of a table, far away
    clip, blanks = D.figure_crop(page, fitz.Rect(30, 30, 450, 400),
                                 core=fitz.Rect(30, 30, 450, 400))
    assert clip.x0 < 100 and clip.y0 < 100 and clip.x1 > 330
    assert clip.x1 < 420                                   # the table piece is left out
    assert not clip.contains(fitz.Rect(20, 20, 575, 822))
    png = D.render_figure(page, 0, clip, blanks)
    assert png[:4] == b"\x89PNG"
    doc.close()


# ── Reading with the vision model (stubbed) and attaching to jobs ─────────────

LOCATE = {"upright": "B", "is_diagram": True, "caption": "Instrument diagram",
          "diagram_cells": {"from": "B2", "to": "F6"}, "list_cells": [{"from": "G6", "to": "J8"}]}
READ = {"tags": ["V01", "V05", "LS01"],
        "headers": ["Valve/item no.", "Description", "Thread", "DN"],
        "rows": [["V01", "Drain", "Female", "25"], ["V05", "Cold water inlet", "Female", "40"],
                 ["LS01", "Level switch", "-", "25"]]}


class _StubClient:
    def __init__(self):
        self.calls = []
        self.chat = types.SimpleNamespace(completions=self)

    def create(self, model, messages, **kw):
        system = messages[0]["content"]
        images = [p for p in messages[1]["content"] if p.get("type") == "image_url"]
        self.calls.append((system[:20], len(images)))
        out = LOCATE if system.startswith("You look at one drawing") else READ
        return types.SimpleNamespace(
            usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=json.dumps(out)),
                                           finish_reason="stop")])


def _job(tasks, tables=()):
    return s2.PMSection(
        component_tag="CAL-01", component_name="Calorifier", supplier="JOWA",
        source_manual="manual.pdf", section_title="", interval="4 Month(s)", tasks=list(tasks),
        safety_notes="", tools_required="", estimated_duration="", raw_excerpt="",
        title="Examine-Clean Water Heater", tables=list(tables))


WATER_HEATER_STEPS = [
    "Close all inlet/outlet valves.",
    "Drain the tanks completely.",
    "Set all valves according to – Valve settings during normal operation.",
    "Start the system.",
]
VALVE_SETTINGS = {"caption": "Valve settings during normal operation",
                  "headers": ["Valve no.", "Open", "Closed"],
                  "rows": [["V01", "", "CLOSED"], ["V05", "OPEN", ""]], "after_step": 3}


def test_drawing_is_read_and_attached_after_the_step_that_sets_the_valves(tmp_path, monkeypatch):
    monkeypatch.setattr(s2.CONFIG, "cache_enabled", False)
    client = _StubClient()
    path = _pdf(tmp_path, ["text", "sideways"])
    with fitz.open(path) as doc:
        read = D.read_textless_drawings(doc, path, client, "gpt-test")
    # Overview call shows both rotations; the read call gets diagram + list close-ups.
    assert client.calls == [("You look at one draw", 2), ("You copy information", 2)]
    assert read[0]["page"] == 2 and read[0]["caption"] == "Instrument diagram"
    assert read[0]["table"]["caption"] == "Description per valve/item"

    heater = _job(WATER_HEATER_STEPS, [dict(VALVE_SETTINGS)])
    relief = _job(["Turn the lifting handle until you hear a click."])
    assert D.attach_drawings([heater, relief], read) == 1
    assert relief.tables == [] and relief.figure_b64 == []
    # Table 1 (valve settings), the diagram and Table 2 all after step 3.
    assert [t["caption"] for t in heater.tables] == [
        "Valve settings during normal operation", "Description per valve/item"]
    assert {t["after_step"] for t in heater.tables} == {3}
    fig = [f for f in heater.figure_b64 if "caption" in f]
    assert fig and fig[0]["after_step"] == 3 and fig[0]["page"] == 2


def test_attaching_twice_does_not_duplicate(tmp_path):
    drawing = {"page": 10, "caption": "Instrument diagram", "tags": ["V01", "V05"],
               "figure": {"b64": "", "ext": "png", "page": 10},
               "table": {"caption": "Description per valve/item",
                         "headers": READ["headers"], "rows": READ["rows"][:2]}}
    job = _job(WATER_HEATER_STEPS, [dict(VALVE_SETTINGS)])
    D.attach_drawings([job], [drawing])
    D.attach_drawings([job], [drawing])
    assert len(job.tables) == 2
    assert len([f for f in job.figure_b64 if "caption" in f]) == 1


def test_model_figure_of_the_same_page_gets_the_cropped_upright_drawing():
    """The model may point at the P&ID page itself ("figures": page 10); that
    raw page render is sideways and includes the title block, so the drawing
    reader's cropped image replaces it while caption and placement are kept."""
    drawing = {"page": 10, "caption": "Piping diagram", "tags": ["V01", "V05"],
               "figure": {"b64": "CROPPED", "ext": "png", "page": 10}, "table": None}
    job = _job(WATER_HEATER_STEPS, [dict(VALVE_SETTINGS)])
    job.figure_b64 = [{"b64": "RAW", "ext": "png", "page": 10,
                       "caption": "Instrument diagram", "after_step": 3}]
    D.attach_drawings([job], [drawing])
    assert job.figure_b64 == [{"b64": "CROPPED", "ext": "png", "page": 10,
                               "caption": "Instrument diagram", "after_step": 3}]


def test_job_that_only_names_the_pid_gets_the_diagram():
    drawing = {"page": 10, "caption": "Piping & instrument diagram", "tags": ["V01"],
               "figure": {"b64": "", "ext": "png", "page": 10}, "table": None}
    job = _job(["Close the valves.", "Check the system against the P&ID.", "Start up."])
    D.attach_drawings([job], [drawing])
    assert job.figure_b64[0]["after_step"] == 2


def test_not_a_diagram_gives_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(s2.CONFIG, "cache_enabled", False)
    client = _StubClient()
    monkeypatch.setattr(D, "LOCATE_SYSTEM", "You look at one drawing page.")
    client.create = lambda model, messages, **kw: types.SimpleNamespace(
        usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        choices=[types.SimpleNamespace(message=types.SimpleNamespace(
            content='{"is_diagram": false}'), finish_reason="stop")])
    path = _pdf(tmp_path, ["sideways"])
    with fitz.open(path) as doc:
        assert D.read_textless_drawings(doc, path, client, "gpt-test") == []


# ── Tables follow the step that names them, not the AI's step count ───────────

def test_tables_are_anchored_to_the_step_that_names_them():
    steps = ["Close all valves.", "Allow condensate to discharge.", "Re-tighten the valves.",
             "Set all valves according to – Valve settings during normal operation.",
             "Start the system."]
    tables = s2._anchor_to_steps(steps, [dict(VALVE_SETTINGS, after_step=2),
                                         {"caption": "Torque values", "rows": [["M8", "25"]],
                                          "after_step": 5}])
    assert tables[0]["after_step"] == 4      # named by step 4 — the AI said 2
    assert tables[1]["after_step"] == 5      # named by no step — the AI's number stays


def test_word_table_columns_fit_their_content(tmp_path):
    from docx import Document
    from agent.jobplans import generate_job_plan_doc
    job = _job(WATER_HEATER_STEPS, [dict(VALVE_SETTINGS),
                                    {"caption": "Description per valve/item",
                                     "headers": READ["headers"], "rows": READ["rows"],
                                     "after_step": 3}])
    path = str(tmp_path / "jp.docx")
    generate_job_plan_doc(job, path, "Vessel", "Tester", "341", generate_html=False)
    items = [t for t in Document(path).tables if t.rows[0].cells[0].text == "Valve/item no."][0]
    widths = [c.width for c in items.columns]
    assert widths[1] > widths[2] and widths[1] > widths[3]   # Description is the wide one
