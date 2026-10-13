"""
agent/step3_generate_jobplan.py

[LEGACY] Produces a single monolithic multi-job Word (.docx) document.

The current pipeline (CLI + server.py web app) instead generates ONE job plan
per job via ``agent.jobplans.bundle_job_plans``. This module is retained only
because ``agent.jobplans`` still imports the ``_set_cell_bg`` cell-shading
helper from it. Prefer ``agent.jobplans`` for new code.

What it would produce if called (generate_job_plan): ONE Word file covering
all components — cover page, component register, PM tasks grouped by
interval, a coverage summary and a sign-off page. It needs the component list
from step 1, so it only works in component-list mode. Nothing in server.py or
run_agent.py calls generate_job_plan() any more; only this file's own
__main__ smoke-test does.

Safe-to-delete note: before removing this file, move _set_cell_bg into
agent/jobplans.py (and update the import there).
"""

import os
import json
import logging
from datetime import date
from typing import Optional
from docx import Document
from docx.shared import Inches, Pt, RGBColor, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_ALIGN_VERTICAL
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

logger = logging.getLogger(__name__)

# ── Damen brand colours ──────────────────────────────────────────────────────
DAMEN_BLUE       = RGBColor(0x00, 0x35, 0x80)   # #003580
DAMEN_LIGHT_BLUE = RGBColor(0x00, 0x99, 0xCC)   # #0099CC
TABLE_HEADER_BG  = "003580"
TABLE_ALT_ROW    = "E6F1FB"
WHITE            = "FFFFFF"
LIGHT_GREY       = "F5F5F5"

# ── Criticality colour mapping ───────────────────────────────────────────────
CRIT_COLOR = {
    "Critical": "C00000",
    "High":     "E36C09",
    "Medium":   "7F7F00",
    "Low":      "375623",
}

# ── Maintenance interval ordering ────────────────────────────────────────────
INTERVAL_ORDER = [
    "daily", "every day",
    "weekly", "every week",
    "monthly", "every month",
    "every 50", "50 running hours", "50h",
    "every 250", "250 running hours", "250h",
    "every 500", "500 running hours", "500h",
    "every 1,000", "every 1000", "1000 running hours", "1000h", "1,000h",
    "every 2,000", "every 2000", "2000 running hours", "2000h",
    "every 3,000", "every 3000", "3000 running hours", "3000h",
    "every 5,000", "every 5000", "5000 running hours", "5000h",
    "every 6 months", "biannually", "semi-annually",
    "annually", "yearly", "every year", "every 12 months",
    "every 2 years", "every 3 years",
    "major overhaul", "full overhaul",
]


def _interval_sort_key(interval: str) -> int:
    """Sort position of an interval string (daily first, overhaul last), based
    on the first INTERVAL_ORDER keyword it contains; unknown intervals go last."""
    il = interval.lower()
    for i, kw in enumerate(INTERVAL_ORDER):
        if kw in il:
            return i
    return len(INTERVAL_ORDER)


# ── XML helpers ──────────────────────────────────────────────────────────────

def _set_cell_bg(cell, hex_color: str):
    """Set solid background fill on a table cell.

    STILL IN USE: agent/jobplans.py imports this for the grey header bars and
    striped spare-parts rows. python-docx has no API for cell shading, so it
    writes the <w:shd> XML element directly.
    """
    tc   = cell._tc
    tcPr = tc.get_or_add_tcPr()
    shd  = OxmlElement("w:shd")
    shd.set(qn("w:val"),   "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"),  hex_color)
    tcPr.append(shd)


def _add_bottom_border(paragraph, color_hex: str = "003580", size: int = 12):
    """Add a bottom border to a paragraph (used as a visual rule)."""
    pPr  = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bot  = OxmlElement("w:bottom")
    bot.set(qn("w:val"),   "single")
    bot.set(qn("w:sz"),    str(size))
    bot.set(qn("w:space"), "1")
    bot.set(qn("w:color"), color_hex)
    pBdr.append(bot)
    pPr.append(pBdr)


def _set_col_width(table, col_idx: int, width_cm: float):
    """Set one column's width (Word needs it set on every cell in the column)."""
    for row in table.rows:
        cell = row.cells[col_idx]
        cell.width = Cm(width_cm)


# ── Document building ────────────────────────────────────────────────────────

def _add_cover_page(doc: Document, vessel_name: str, prep_by: str, doc_number: str):
    """Insert a styled cover page as the first section."""
    # Main title
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run("DAMEN SHIPYARDS")
    run.font.size = Pt(22)
    run.font.bold = True
    run.font.color.rgb = DAMEN_BLUE

    p2 = doc.add_paragraph()
    p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run2 = p2.add_run("Asset Management Division (AMD)")
    run2.font.size = Pt(13)
    run2.font.color.rgb = DAMEN_LIGHT_BLUE

    doc.add_paragraph()

    p3 = doc.add_paragraph()
    p3.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run3 = p3.add_run("PREVENTIVE MAINTENANCE JOB PLAN")
    run3.font.size = Pt(18)
    run3.font.bold = True
    run3.font.color.rgb = DAMEN_BLUE
    _add_bottom_border(p3, "003580", 24)

    doc.add_paragraph()

    # Metadata table
    meta = doc.add_table(rows=6, cols=2)
    meta.style = "Table Grid"
    meta.alignment = WD_TABLE_ALIGNMENT.CENTER

    fields = [
        ("Vessel Name:",   vessel_name),
        ("Document No.:",  doc_number),
        ("Date Prepared:", date.today().strftime("%d %B %Y")),
        ("Prepared By:",   prep_by),
        ("Status:",        "DRAFT — For Human Review"),
        ("Classification:","Damen Internal"),
    ]
    for i, (label, value) in enumerate(fields):
        row = meta.rows[i]
        lc  = row.cells[0]
        vc  = row.cells[1]
        lc.paragraphs[0].add_run(label).font.bold = True
        vc.paragraphs[0].add_run(value)
        _set_cell_bg(lc, TABLE_ALT_ROW)
        lc.width = Cm(5)
        vc.width = Cm(10)

    doc.add_paragraph()
    p_warn = doc.add_paragraph()
    p_warn.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p_warn.add_run(
        "⚠  This document has been automatically generated by the AMD AI Agent. "
        "All tasks must be reviewed and approved by a qualified marine engineer before execution."
    )
    r.font.size   = Pt(9)
    r.font.italic = True
    r.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)

    doc.add_page_break()


def _add_section_header(doc: Document, title: str, level: int = 1):
    """Add a Word heading at `level`, coloured Damen blue."""
    style =f"Heading {level}"
    p = doc.add_heading(title, level=level)
    run = p.runs[0] if p.runs else p.add_run(title)
    run.font.color.rgb = DAMEN_BLUE
    return p


def _add_component_register(doc: Document, components: list):
    """Table listing all vessel components."""
    _add_section_header(doc, "1. Vessel Component Register", 1)

    intro = doc.add_paragraph(
        f"The following {len(components)} components are covered by this job plan. "
        "Maintenance intervals and tasks have been extracted from the corresponding "
        "supplier manuals and consolidated per Damen AMD guidelines."
    )
    intro.runs[0].font.size = Pt(10)

    doc.add_paragraph()

    cols = ["Tag", "Component Name", "Supplier / Manufacturer", "System", "Criticality", "Location"]
    table = doc.add_table(rows=1, cols=len(cols))
    table.style = "Table Grid"

    # Header row
    hdr_row = table.rows[0]
    for i, col_name in enumerate(cols):
        cell = hdr_row.cells[i]
        cell.paragraphs[0].clear()
        run = cell.paragraphs[0].add_run(col_name)
        run.font.bold  = True
        run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        run.font.size  = Pt(9)
        cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_cell_bg(cell, TABLE_HEADER_BG)

    # Data rows
    for idx, comp in enumerate(components):
        row = table.add_row()
        bg  = TABLE_ALT_ROW if idx % 2 == 0 else WHITE
        vals = [
            comp.tag_number, comp.component_name, comp.supplier,
            comp.system_type, comp.criticality, comp.location,
        ]
        for i, val in enumerate(vals):
            cell = row.cells[i]
            cell.paragraphs[0].clear()
            run  = cell.paragraphs[0].add_run(str(val))
            run.font.size = Pt(9)
            _set_cell_bg(cell, bg)
            # Colour criticality text
            if i == 4:
                hex_c = CRIT_COLOR.get(val, "000000")
                run.font.color.rgb = RGBColor(
                    int(hex_c[0:2], 16), int(hex_c[2:4], 16), int(hex_c[4:6], 16)
                )
                run.font.bold = True

    # Column widths
    widths = [1.8, 5.0, 4.5, 3.0, 2.2, 3.5]
    for i, w in enumerate(widths):
        _set_col_width(table, i, w)


def _add_pm_tasks_by_interval(doc: Document, pm_sections: list, components: list):
    """Main job plan section: tasks grouped by interval, then by component."""
    _add_section_header(doc, "2. Preventive Maintenance Tasks", 1)

    intro = doc.add_paragraph(
        "Maintenance tasks are grouped by interval. Each task is referenced to its source "
        "supplier manual. All tasks must be signed off in the vessel's Planned Maintenance "
        "System (PMS) upon completion."
    )
    intro.runs[0].font.size = Pt(10)
    doc.add_paragraph()

    # Build a lookup for component criticality
    crit_map = {c.tag_number: c.criticality for c in components}

    # Group PM sections by interval
    interval_groups: dict[str, list] = {}
    for sec in pm_sections:
        key = sec.interval.strip() or "Unspecified"
        interval_groups.setdefault(key, []).append(sec)

    # Sort intervals by logical order
    sorted_intervals = sorted(interval_groups.keys(), key=_interval_sort_key)

    task_number = 1
    for interval in sorted_intervals:
        sections_in_interval = interval_groups[interval]

        # Interval heading
        p_int = doc.add_heading(f"  {interval.title()}", level=2)
        for run in p_int.runs:
            run.font.color.rgb = DAMEN_LIGHT_BLUE
            run.font.size = Pt(12)

        for sec in sections_in_interval:
            # Component sub-heading
            crit = crit_map.get(sec.component_tag, "")
            crit_color = CRIT_COLOR.get(crit, "000000")

            p_comp = doc.add_paragraph()
            r_tag  = p_comp.add_run(f"[{sec.component_tag}]  ")
            r_tag.font.bold = True
            r_tag.font.color.rgb = DAMEN_BLUE
            r_tag.font.size = Pt(10)

            r_name = p_comp.add_run(sec.component_name)
            r_name.font.bold = True
            r_name.font.size = Pt(10)

            if crit:
                r_crit = p_comp.add_run(f"  [{crit}]")
                r_crit.font.size = Pt(9)
                r_crit.font.bold = True
                r_crit.font.color.rgb = RGBColor(
                    int(crit_color[0:2], 16), int(crit_color[2:4], 16), int(crit_color[4:6], 16)
                )

            r_src = p_comp.add_run(f"\n   Source: {sec.source_manual} — {sec.section_title}")
            r_src.font.size   = Pt(8)
            r_src.font.italic = True
            r_src.font.color.rgb = RGBColor(0x80, 0x80, 0x80)

            # Task table
            task_cols = ["#", "Task Description", "Est. Duration", "Sign-off"]
            t = doc.add_table(rows=1, cols=len(task_cols))
            t.style = "Table Grid"

            # Header
            hr = t.rows[0]
            for i, ch in enumerate(task_cols):
                cell = hr.cells[i]
                cell.paragraphs[0].clear()
                run  = cell.paragraphs[0].add_run(ch)
                run.font.bold = True
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                run.font.size = Pt(9)
                cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
                _set_cell_bg(cell, TABLE_HEADER_BG)

            # Duration for the whole block (will be per-task if parseable)
            block_duration = sec.estimated_duration or "See manual"

            for task_idx, task_text in enumerate(sec.tasks):
                if not task_text.strip():
                    continue
                dr = t.add_row()
                bg = TABLE_ALT_ROW if task_idx % 2 == 0 else WHITE

                # # column
                c0 = dr.cells[0]
                c0.paragraphs[0].clear()
                c0.paragraphs[0].add_run(str(task_number)).font.size = Pt(9)
                c0.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
                _set_cell_bg(c0, bg)

                # Task description
                c1 = dr.cells[1]
                c1.paragraphs[0].clear()
                run_t = c1.paragraphs[0].add_run(task_text.lstrip("- "))
                run_t.font.size = Pt(9)
                _set_cell_bg(c1, bg)

                # Duration
                c2 = dr.cells[2]
                c2.paragraphs[0].clear()
                c2.paragraphs[0].add_run(block_duration).font.size = Pt(9)
                c2.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
                _set_cell_bg(c2, bg)

                # Sign-off (empty checkbox area)
                c3 = dr.cells[3]
                c3.paragraphs[0].clear()
                _set_cell_bg(c3, bg)

                task_number += 1

            # Column widths: #, Description, Duration, Sign-off
            widths = [1.0, 10.5, 3.0, 2.5]
            for i, w in enumerate(widths):
                _set_col_width(t, i, w)

            # Safety notes
            if sec.safety_notes:
                p_safe = doc.add_paragraph()
                r_s = p_safe.add_run("⚠  Safety Note: ")
                r_s.font.bold = True
                r_s.font.size = Pt(9)
                r_s.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
                p_safe.add_run(sec.safety_notes).font.size = Pt(9)

            # Tools/materials
            if sec.tools_required:
                p_tools = doc.add_paragraph()
                r_t = p_tools.add_run("Tools / Materials: ")
                r_t.font.bold = True
                r_t.font.size = Pt(9)
                r_t.font.color.rgb = DAMEN_BLUE
                p_tools.add_run(sec.tools_required).font.size = Pt(9)

            doc.add_paragraph()  # spacing

    return task_number - 1  # total tasks written


def _add_summary_section(doc: Document, components: list, pm_sections: list,
                          total_tasks: int):
    """Summary statistics table at the end of the document."""
    _add_section_header(doc, "3. Summary & Coverage Matrix", 1)

    # Coverage matrix: component vs intervals found
    comp_intervals: dict[str, set] = {}
    for sec in pm_sections:
        comp_intervals.setdefault(sec.component_tag, set()).add(sec.interval)

    cols = ["Tag", "Component", "Supplier", "Intervals Found", "Tasks", "Manual"]
    table = doc.add_table(rows=1, cols=len(cols))
    table.style = "Table Grid"

    hr = table.rows[0]
    for i, ch in enumerate(cols):
        cell = hr.cells[i]
        cell.paragraphs[0].clear()
        r = cell.paragraphs[0].add_run(ch)
        r.font.bold  = True
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        r.font.size  = Pt(9)
        _set_cell_bg(cell, TABLE_HEADER_BG)

    tag_tasks    = {s.component_tag: 0 for s in pm_sections}
    tag_manuals  = {s.component_tag: set() for s in pm_sections}
    for s in pm_sections:
        tag_tasks[s.component_tag]  += len(s.tasks)
        tag_manuals[s.component_tag].add(s.source_manual)

    for idx, comp in enumerate(components):
        row  = table.add_row()
        bg   = TABLE_ALT_ROW if idx % 2 == 0 else WHITE
        ints = comp_intervals.get(comp.tag_number, set())
        vals = [
            comp.tag_number,
            comp.component_name,
            comp.supplier,
            str(len(ints)) + (" interval(s)" if ints else " — NOT FOUND"),
            str(tag_tasks.get(comp.tag_number, 0)),
            ", ".join(tag_manuals.get(comp.tag_number, set())) or "N/A",
        ]
        for i, val in enumerate(vals):
            cell = row.cells[i]
            cell.paragraphs[0].clear()
            run  = cell.paragraphs[0].add_run(str(val))
            run.font.size = Pt(9)
            _set_cell_bg(cell, bg)
            if i == 3 and "NOT FOUND" in val:
                run.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
                run.font.bold = True

    widths = [1.8, 4.5, 4.0, 3.2, 1.5, 5.0]
    for i, w in enumerate(widths):
        _set_col_width(table, i, w)

    doc.add_paragraph()

    # Stats paragraph
    covered = len({s.component_tag for s in pm_sections})
    p_stats = doc.add_paragraph()
    p_stats.add_run(
        f"Coverage: {covered}/{len(components)} components have PM tasks extracted.  "
        f"Total job tasks: {total_tasks}.  "
        f"Total PM sections: {len(pm_sections)}."
    ).font.size = Pt(10)


def _add_sign_off_page(doc: Document):
    """Blank sign-off / approval page."""
    doc.add_page_break()
    _add_section_header(doc, "4. Document Approval & Sign-off", 1)

    doc.add_paragraph(
        "This job plan must be reviewed and approved by the Chief Engineer and the "
        "AMD Maintenance Planner before tasks are entered into the vessel PMS."
    ).runs[0].font.size = Pt(10)
    doc.add_paragraph()

    roles = [
        ("Prepared By (AMD Agent):", "Automated — AI Generated", ""),
        ("Reviewed By (Engineer):", "", ""),
        ("Approved By (Chief Engineer):", "", ""),
        ("PMS Entry Confirmed:", "", ""),
    ]
    table = doc.add_table(rows=len(roles)+1, cols=4)
    table.style = "Table Grid"

    hrow = table.rows[0]
    for i, h in enumerate(["Role", "Name", "Date", "Signature"]):
        c = hrow.cells[i]
        c.paragraphs[0].clear()
        r = c.paragraphs[0].add_run(h)
        r.font.bold = True
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        r.font.size = Pt(9)
        _set_cell_bg(c, TABLE_HEADER_BG)

    for i, (role, name, date_val) in enumerate(roles):
        row = table.rows[i+1]
        bg  = TABLE_ALT_ROW if i % 2 == 0 else WHITE
        for j, val in enumerate([role, name, date_val, ""]):
            c = row.cells[j]
            c.paragraphs[0].clear()
            r = c.paragraphs[0].add_run(val)
            r.font.size = Pt(9)
            if j == 0:
                r.font.bold = True
            _set_cell_bg(c, bg)
        # Taller row for signatures
        row.cells[3]._tc.get_or_add_tcPr()


# ── Public entrypoint ────────────────────────────────────────────────────────

def generate_job_plan(
    components: list,
    pm_sections: list,
    output_path: str,
    vessel_name: str = "[Vessel Name]",
    prepared_by: str = "AMD AI Agent",
    doc_number: Optional[str] = None,
) -> str:
    """
    Generate a Word .docx job plan from components and extracted PM sections.

    Args:
        components:   VesselComponent list from step 1.
        pm_sections:  PMSection list from step 2.
        output_path:  Where to write the .docx file.
        vessel_name:  Name of the vessel (fills into cover page).
        prepared_by:  Name of preparer.
        doc_number:   Document reference number; auto-generated if None.

    Returns:
        Absolute path to the generated .docx file.
    """
    if not pm_sections:
        raise ValueError("No PM sections provided — nothing to write to job plan.")

    if doc_number is None:
        doc_number = f"AMD-JP-{date.today().strftime('%Y%m%d')}-001"

    logger.info(f"Generating job plan: {output_path}")
    logger.info(f"  Components: {len(components)} | PM sections: {len(pm_sections)}")

    doc = Document()

    # ── Page setup ────────────────────────────────────────────────────────────
    section = doc.sections[0]
    section.page_width    = Cm(21.0)   # A4
    section.page_height   = Cm(29.7)
    section.left_margin   = Cm(2.5)
    section.right_margin  = Cm(2.5)
    section.top_margin    = Cm(2.0)
    section.bottom_margin = Cm(2.0)

    # ── Default body font ────────────────────────────────────────────────────
    doc.styles["Normal"].font.name = "Arial"
    doc.styles["Normal"].font.size = Pt(10)

    # ── Heading styles ────────────────────────────────────────────────────────
    for level in (1, 2, 3):
        style = doc.styles[f"Heading {level}"]
        style.font.name  = "Arial"
        style.font.bold  = True
        style.font.color.rgb = DAMEN_BLUE
        style.font.size  = Pt(14 - (level - 1) * 2)

    # ── Build document ────────────────────────────────────────────────────────
    _add_cover_page(doc, vessel_name, prepared_by, doc_number)
    _add_component_register(doc, components)
    doc.add_page_break()
    total_tasks = _add_pm_tasks_by_interval(doc, pm_sections, components)
    doc.add_page_break()
    _add_summary_section(doc, components, pm_sections, total_tasks)
    _add_sign_off_page(doc)

    # ── Save ──────────────────────────────────────────────────────────────────
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    doc.save(output_path)
    size_kb = os.path.getsize(output_path) // 1024
    logger.info(f"  Saved: {output_path} ({size_kb} KB, {total_tasks} tasks)")
    return os.path.abspath(output_path)


# ── Quick smoke-test ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from agent.step1_parse_excel import parse_excel, VesselComponent
    from agent.step2_analyze_manuals import PMSection

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    comps = parse_excel("input/vessel_components.xlsx")
    # Minimal stub PM sections for testing
    stub_sections = [
        PMSection("ME-01", "Main Engine", "MAN Energy Solutions",
                  "MAN_manual.pdf", "7.3 Preventive Maintenance", "Every 250 running hours",
                  ["Replace lube oil filters", "Change HFO service filters", "Test safety trips"],
                  "Hot work permit required if near fuel lines.", "Filter elements, torque wrench",
                  "3 hours", "7.3 Preventive Maintenance..."),
        PMSection("GEN-01", "Auxiliary Generator #1", "Caterpillar Marine",
                  "CAT_manual.pdf", "4.1 250h Maintenance", "Every 250 running hours",
                  ["Change engine oil", "Replace oil filters", "Inspect for leaks"],
                  "", "Cat oil filter kit, drain pan", "2 hours", "4.1 ..."),
    ]
    path = generate_job_plan(comps, stub_sections, "output/test_job_plan.docx",
                             vessel_name="MV Test Vessel")
    print(f"\nGenerated: {path}")
