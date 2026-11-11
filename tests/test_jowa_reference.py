"""
The engineer-approved reference job plan "341 Examine-Clean Water Heater"
(JOWA calorifier) — the generator must be able to produce exactly that:

  - the OEM's numbered steps unchanged (no drain steps added after step 2);
  - warnings printed inside a step ("!ATTENTION: Hot water may remain in the
    unit!") stay on their own line in that step, in Word, Maximo HTML and the
    review screen's one-step-per-line editor;
  - Labor / Criteria / Duration filled in (OLM - CHIEF, Sailing, 4 hours);
  - captions "Table 1 Reference figure 1" / "Figure 1 Instrument diagram",
    no page suffix, no step labels in the text pasted into Maximo;
  - the reference itself is a gold example the model sees on every run.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent import step2_analyze_manuals as s2
from agent.jobplans import generate_job_plan_doc

GOLD = os.path.join(os.path.dirname(__file__), "..", "input", "examples", "001_jowa_water_heater")


def _gold_job() -> s2.PMSection:
    item = json.load(open(os.path.join(GOLD, "output.json"), encoding="utf-8"))[0]
    return s2.PMSection(
        component_tag=item["component_tag"], component_name=item["component_name"],
        supplier=item["supplier"], source_manual="JOWA Manual Cal 2996 , 242602 .pdf",
        section_title=item["section_title"], interval=item["interval"], tasks=item["tasks"],
        safety_notes="", tools_required="", estimated_duration=item["estimated_duration"],
        raw_excerpt="", title=item["title"], procedure_title=item["procedure_title"],
        labor=item["labor"], criteria=item["criteria"], step_types=item["step_types"],
        tables=item["tables"], confidence=item["confidence"])


# ── Gold example ──────────────────────────────────────────────────────────────

def test_gold_example_is_valid_and_loaded_from_its_excerpt():
    job = json.load(open(os.path.join(GOLD, "output.json"), encoding="utf-8"))[0]
    assert len(job["step_types"]) == len(job["tasks"])
    assert len(s2.main_step_indices(job["tasks"])) == 12        # the OEM's 12 steps
    assert "Allow condensate" not in json.dumps(job)
    block = s2._load_gold_examples()
    assert "5.1 Inspection and cleaning procedure" in block      # from excerpt.txt
    assert "Examine-Clean Water Heater" in block


def test_prompt_no_longer_blanks_labor_or_adds_drain_steps_to_numbered_procedures():
    p = s2.SYSTEM_PROMPT_AUTO
    assert "IMPORTANT OVERRIDE" not in p
    assert "NEVER apply this to a numbered procedure" in p
    assert "as stated below" in p and "Figure 1 & Table 1" in p


def test_normalize_keeps_labor_and_criteria_but_fixes_sailing_for_shore_work():
    job = _gold_job()
    assert s2._normalize_and_validate(job).labor == "OLM - CHIEF"
    assert job.criteria == "Sailing"
    job.labor = "ILM - SHORE"
    assert s2._normalize_and_validate(job).criteria == "In port"


# ── Review-screen editing keeps a step's own lines with it ────────────────────

def test_indented_lines_stay_with_their_step():
    text = ("Check and clean the heating elements.\n"
            "a. Switch off the current.\n"
            "b. Switch off the water and empty the unit.\n"
            "    !ATTENTION: Hot water may remain in the unit!\n"
            "  c. Disconnect the heating element.\n"
            "\n"
            "Fill the tanks.")
    assert s2.steps_from_text(text) == [
        "Check and clean the heating elements.",
        "a. Switch off the current.",
        "b. Switch off the water and empty the unit.\n!ATTENTION: Hot water may remain in the unit!",
        "c. Disconnect the heating element.",
        "Fill the tanks.",
    ]


# ── Rendered output ───────────────────────────────────────────────────────────

def test_word_job_plan_matches_the_reference(tmp_path):
    docx = pytest.importorskip("docx")
    meta = generate_job_plan_doc(_gold_job(), str(tmp_path / "341.docx"), "V", "AMD", "341")
    d = docx.Document(meta["path"])
    cells = [[c.text for c in r.cells] for r in d.tables[0].rows]
    assert ["Duration (2x)", "4", "Hours"] in cells
    assert any(r[0] == "Criteria" and r[1] == "Sailing" for r in cells)
    assert any(r[0] == "Labor" and r[1] == "OLM - CHIEF" for r in cells)

    paras = [p.text for p in d.paragraphs if p.text.strip()]
    assert paras[0] == "Examine-Clean Water Heater"
    assert "Warning" not in paras and "Cautions" not in paras
    assert "2. Drain the tanks completely, open the drain and air inlet valves." in paras
    assert "3. Remove the manhole covers." in paras
    assert "b. Switch off the water and empty the unit.\n!ATTENTION: Hot water may remain in the unit!" in paras
    assert "11. Set all valves according to Figure 1 & Table 1." in paras
    assert "Table 1 Reference figure 1" in paras
    assert "12. Start the system." in paras
    assert not any("manual p." in p for p in paras)


def test_maximo_html_has_line_breaks_and_no_labels_or_badge_inside_the_copy_block(tmp_path):
    generate_job_plan_doc(_gold_job(), str(tmp_path / "341.docx"), "V", "AMD", "341")
    html = (tmp_path / "341.html").read_text(encoding="utf-8")
    copied = html.split("COPY FROM HERE", 1)[1].split("COPY TO HERE", 1)[0]
    assert "empty the unit.<br>!ATTENTION: Hot water may remain in the unit!" in copied
    assert "Prepare]" not in copied and "Verify]" not in copied
    assert "confidence" not in copied.lower()
    assert "confidence" in html.split("COPY FROM HERE", 1)[0].lower()   # still shown above it


# ── Text extraction: full-width text is not split into two columns ────────────

def test_full_width_text_is_not_split_into_columns(tmp_path):
    fpdf = pytest.importorskip("fpdf")
    import pdfplumber
    doc = fpdf.FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=10)
    for i in range(1, 13):
        doc.cell(0, 5, f"{i}. Drain the tanks completely, open the drain and air inlet valves on side {i}.",
                 new_x="LMARGIN", new_y="NEXT")
    path = tmp_path / "one_col.pdf"
    doc.output(str(path))
    with pdfplumber.open(str(path)) as pdf:
        text, _ = s2._extract_page_text_column_aware(pdf.pages[0])
    assert "[COLUMN BREAK]" not in text
    assert "2. Drain the tanks completely, open the drain and air inlet valves on side 2." in text


def test_real_two_column_page_is_still_split(tmp_path):
    fpdf = pytest.importorskip("fpdf")
    import pdfplumber
    doc = fpdf.FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=10)
    for i in range(20):
        y = 20 + i * 6
        doc.set_xy(10, y)
        doc.cell(85, 5, f"Left column line {i} about the pump")
        doc.set_xy(115, y)
        doc.cell(85, 5, f"Right column line {i} about the valve")
    path = tmp_path / "two_col.pdf"
    doc.output(str(path))
    with pdfplumber.open(str(path)) as pdf:
        text, _ = s2._extract_page_text_column_aware(pdf.pages[0])
    left, right = text.split("[COLUMN BREAK]")
    assert "Left column line 5" in left and "Right column" not in left
