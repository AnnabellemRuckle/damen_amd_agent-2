"""
Job plan layout for procedures that refer to other content — modelled on the
Damen reference job plan "341 Examine-Clean Water Heater" (JOWA calorifier):

  - steps that point to another procedure get its steps as lettered sub-steps
    (5 a-g: the heating-element cleaning sheet; 12 a-d: the control cabinet);
  - tables the steps refer to are REAL tables (copyable / translatable), placed
    straight after the step: valve settings, then the instrument diagram, then
    the description per valve/item;
  - the drawing is rendered upright, cropped, and captioned "Figure 1 …".
"""
import base64
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent import step2_analyze_manuals as s2
from agent.combine import combine_sections

STEPS = [
    "Close all inlet/outlet valves.",
    "Drain the tanks completely, open the drain and air inlet valves.",
    "Remove the manhole covers.",
    "Check for foreign objects in the tanks, use a flashlight and inspection mirror.",
    "Check and clean the heating elements according to the heating elements manufacturer's procedure.",
    "a. Switch off the current to the unit, both to heating and control.",
    "b. Switch off the water and empty the unit.",
    "c. Disconnect the heating element.",
    "d. Put the heating element in a bucket with a detergent / de-calcifier e.g. acetic acid.",
    "e. Wait for the effect of the detergent / de-calcifier.",
    "f. Rinse the heating element with clean water.",
    "g. Connect the heating element and the water and finally switch on the current.",
    "Fill the tanks with 50ppm chlorinated water for 60minutes.",
    "Close the drain valves, leave air inlet valves open.",
    'Open "COLD WATER INLET" valve, fill the system with fresh water.',
    "Close the air inlet valves when the water is in the same level.",
    'Open "COLD WATER INLET" and "HOT WATER TO CONSUMERS" valves.',
    "Set all valves according to Figure 1 & Table 1.",
    "Start the system.",
    "a. Turn on the main switch S01 at the side of the control cabinet.",
    'b. If the alarm is activated at power-up; Press SH07 "Alarm/reset".',
]
VALVE_SETTINGS = {"caption": "Valve settings during normal operation",
                  "headers": ["Valve no.", "Open", "Closed"],
                  "rows": [["V01", "", "CLOSED"], ["V02", "OPEN", ""], ["V03", "OPEN", ""],
                           ["V04", "", "CLOSED"], ["V05", "OPEN", ""]],
                  "after_step": 11}
ITEM_LIST = {"caption": "Description per valve/item",
             "headers": ["Valve/item no.", "Description", "Thread", "DN"],
             "rows": [["V01", "Drain", "Female", "25"], ["V05", "Cold water inlet", "Female", "40"],
                      ["LS01", "Level switch", "-", "25"]],
             "after_step": 11}


def _sideways_drawing_pdf(tmp_path):
    """A P&ID-style page drawn sideways on a portrait page, like JOWA p. 10."""
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(150, 200, 400, 600))                  # the tank
    for i, label in enumerate(["CALORIFIER", "V01 DRAIN", "V05 COLD WATER INLET",
                               "HOT WATER TO CONSUMERS", "PIPING & INSTRUMENT DIAGRAM"]):
        page.insert_text((470 - i * 22, 700), label, fontsize=11, rotate=90)
    path = tmp_path / "pid.pdf"
    doc.save(str(path))
    doc.close()
    return str(path)


def _water_heater_job(figures=()):
    return s2.PMSection(
        component_tag="CAL-01", component_name="Calorifier", supplier="JOWA",
        source_manual="JOWA Manual Cal 2996.pdf", section_title="5.1 Inspection and cleaning procedure",
        interval="4 Month(s)", tasks=list(STEPS), safety_notes="", tools_required="",
        estimated_duration="", raw_excerpt="", title="Examine-Clean Water Heater",
        tables=[dict(VALVE_SETTINGS), dict(ITEM_LIST)], figure_b64=list(figures))


def _drawing(tmp_path):
    fitz = pytest.importorskip("fitz")
    with fitz.open(_sideways_drawing_pdf(tmp_path)) as doc:
        fig = s2._render_drawing_figure(doc, 1)
    fig.update(caption="Instrument diagram", after_step=11)
    return fig


# ── Drawing rendering ─────────────────────────────────────────────────────────

def test_sideways_drawing_is_rendered_upright_and_cropped(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    fig = _drawing(tmp_path)
    img = Image.open(io.BytesIO(base64.b64decode(fig["b64"])))
    # The drawing's text ran up the portrait page: upright, it is landscape.
    assert img.width > img.height
    assert fig["page"] == 1 and fig["ext"] == "png"


def test_page_outside_the_manual_gives_no_figure(tmp_path):
    fitz = pytest.importorskip("fitz")
    with fitz.open(_sideways_drawing_pdf(tmp_path)) as doc:
        assert s2._render_drawing_figure(doc, 9) is None


def test_ai_tables_and_figure_refs_are_cleaned():
    tables = s2._clean_tables([
        {"caption": "Settings", "headers": ["A", "B", "C"], "rows": [["1"], ["2", "x", None]],
         "after_step": "11"},
        {"caption": "empty", "rows": []},
        "not a table",
    ])
    assert tables == [{"caption": "Settings", "headers": ["A", "B", "C"],
                       "rows": [["1", "", ""], ["2", "x", ""]], "after_step": 11}]
    refs = s2._clean_figure_refs([{"page": "10", "caption": "P&ID", "after_step": 11},
                                  {"caption": "no page"}])
    assert refs == [{"page": 10, "caption": "P&ID", "after_step": 11}]


def test_main_steps_skip_sub_steps():
    assert len(s2.main_step_indices(STEPS)) == 12


# ── Word document ─────────────────────────────────────────────────────────────

def _docx_body(path):
    """Paragraph texts and table markers in document order."""
    from docx import Document
    doc = Document(path)
    body = []
    for el in doc.element.body.iterchildren():
        tag = el.tag.split("}")[-1]
        if tag == "p":
            text = "".join(t.text or "" for t in el.iter() if t.tag.endswith("}t"))
            has_pic = any(x.tag.endswith("}drawing") for x in el.iter())
            body.append("[PICTURE]" if has_pic else text)
        elif tag == "tbl":
            first_cells = [("".join(t.text or "" for t in tc.iter() if t.tag.endswith("}t")))
                           for tc in el.iter() if tc.tag.endswith("}tc")]
            body.append("[TABLE] " + " | ".join(first_cells[:6]))
    return body


def test_docx_places_sub_steps_tables_and_drawing_like_the_damen_job_plan(tmp_path):
    from agent.jobplans import generate_job_plan_doc
    path = str(tmp_path / "jp.docx")
    generate_job_plan_doc(_water_heater_job([_drawing(tmp_path)]), path, "Vessel", "Tester",
                          "341", generate_html=False)
    body = _docx_body(path)
    i11 = next(i for i, t in enumerate(body) if t.startswith("11. Set all valves"))
    block = body[i11 + 1:i11 + 7]
    assert block[0].startswith("[TABLE] Valve no. | Open | Closed")
    assert block[1] == "Table 1 Valve settings during normal operation"
    assert block[2] == "[PICTURE]"
    assert block[3].startswith("Figure 1 Instrument diagram")
    assert block[4].startswith("[TABLE] Valve/item no. | Description")
    assert block[5] == "Table 2 Description per valve/item"
    assert body[i11 + 7] == "12. Start the system."
    # Lettered sub-steps, and main steps numbered 1-12 without gaps.
    assert "a. Switch off the current to the unit, both to heating and control." in body
    assert "g. Connect the heating element and the water and finally switch on the current." in body
    assert "6. Fill the tanks with 50ppm chlorinated water for 60minutes." in body
    assert not any(t.startswith("13. ") for t in body)


def test_docx_tables_are_real_editable_word_tables(tmp_path):
    from docx import Document
    from agent.jobplans import generate_job_plan_doc
    path = str(tmp_path / "jp.docx")
    generate_job_plan_doc(_water_heater_job(), path, "Vessel", "Tester", "341",
                          generate_html=False)
    cells = [[c.text for c in r.cells] for t in Document(path).tables for r in t.rows]
    assert ["V05", "Cold water inlet", "Female", "40"] in cells
    assert ["V01", "", "CLOSED"] in cells


def test_job_without_tables_or_sub_steps_keeps_simple_numbering(tmp_path):
    from agent.jobplans import generate_job_plan_doc
    sec = _water_heater_job()
    sec.tables, sec.tasks = [], ["Unscrew the valve.", "Allow condensate to discharge."]
    path = str(tmp_path / "simple.docx")
    generate_job_plan_doc(sec, path, "Vessel", "Tester", "1", generate_html=False)
    body = _docx_body(path)
    assert "1. Unscrew the valve." in body and "2. Allow condensate to discharge." in body
    assert not any(t.startswith("[TABLE] Valve") for t in body)


# ── Maximo HTML ───────────────────────────────────────────────────────────────

def test_html_has_real_tables_sub_steps_and_numbering_continues(tmp_path):
    from agent.jobplans import _longdesc_html
    sec = _water_heater_job([_drawing(tmp_path)])
    html = _longdesc_html(sec, [t for t in sec.tasks if t.strip()], "341", sec.title)
    assert '<ol type="a"' in html
    assert "<th" in html and "Valve/item no." in html and ">Cold water inlet<" in html
    assert "Table 1 Valve settings during normal operation" in html
    assert "Figure 1 Instrument diagram" in html and "data:image/png;base64," in html
    # The list is closed for the tables/figure and resumes at step 12.
    assert '<ol start="12"' in html
    assert html.index("Table 1 Valve") < html.index("Figure 1 Instrument") \
        < html.index("Table 2 Description") < html.index("Start the system.")


# ── Combine jobs keeps tables with their step ─────────────────────────────────

def test_combining_moves_tables_with_their_step():
    other = s2.PMSection(
        component_tag="CAL-01", component_name="Calorifier", supplier="JOWA",
        source_manual="JOWA Manual Cal 2996.pdf", section_title="", interval="4 Month(s)",
        tasks=["Vent the unit.", "Check the pressure relief valve."], safety_notes="",
        tools_required="", estimated_duration="", raw_excerpt="", title="Examine Relief Valve")
    merged = combine_sections([other, _water_heater_job()])
    # 2 main steps come first, so "after step 11" becomes "after step 13".
    assert {t["after_step"] for t in merged.tables} == {13}
    assert len(s2.main_step_indices(merged.tasks)) == 14
