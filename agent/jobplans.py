"""
agent/jobplans.py
Generates one Damen Maximo job plan per maintenance JOB, in the official Damen
job-plan template, then bundles them into a ZIP with a clickable HTML index.

Per job it produces:
  • a Word .docx  — the FULL job plan (Jobplan + Master PM + References field tables,
                     then the blue Procedure section) matching the Damen template.
  • a Maximo .html — JUST the long-description section (procedure title + DAMEN General
                     Warning + numbered Procedure), inline-styled and copy-paste-ready
                     for the Maximo "long description" field.

Consumes the PMSection objects from step2 (each PMSection == one job).

Where it fits:
    This is the OUTPUT stage. No AI calls happen here — it only formats data.

    Web UI (server.py) uses the two-step, human-in-the-loop entry points:
        bundle_docx_only()  → called by POST /api/generate-docs  (Word files only)
        finalize_html()     → called by POST /api/generate-html  (HTML + index + ZIP,
                                                                 after the user approves)
    CLI (run_agent.py) uses the one-shot entry point:
        bundle_job_plans()  → .docx + .html + index.html + job_plans.zip in one go

    All three call generate_job_plan_doc() once per job.

Template:
    templates/Maximo Job description Template v0.3.dotx is loaded as the style
    base for every .docx. If it is missing, a blank Word document is used and a
    warning is logged — output still works but loses the Damen styling.

Document numbers:
    Files are numbered <prefix>-001, -002, ... where the prefix defaults to
    AMD-JP-<YYYYMMDD> (e.g. AMD-JP-20260529-001_Replace-Fuel-Filter.docx).
"""

import os
import re
import io
import base64
import html as _html
import zipfile
import logging
import threading
from datetime import date
from typing import Optional
from urllib.parse import quote as _quote

from docx import Document
from docx.shared import Pt, RGBColor, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH

from agent.config import CONFIG
from agent.step2_analyze_manuals import SUB_STEP_RE
from agent.step3_generate_jobplan import _set_cell_bg  # cell-shading helper

logger = logging.getLogger(__name__)

# ── Damen template ─────────────────────────────────────────────────────────────
_TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "templates", "Maximo Job description Template v0.3.dotx",
)

# ── Damen styling ─────────────────────────────────────────────────────────────
DAMEN_BLUE   = RGBColor(0x00, 0x35, 0x80)
HEADING_BLUE = RGBColor(0x2E, 0x74, 0xB5)   # the blue used for the procedure headings
HEADER_BG    = "D9D9D9"                       # grey header bar (Jobplan / Master PM / References)
LABEL_BG     = "F2F2F2"

GENERAL_WARNING = ("Make sure to read the Safety guidelines before you do this maintenance "
                   "task and work according (local) regulations.")


# ── Helpers ──────────────────────────────────────────────────────────────────

# The .dotx→.docx content-type patch is identical for every job plan, so the
# rewritten package is built once and kept in memory. Previously this unzipped
# and rewrote the template through a temp file for each of the N job plans.
_TEMPLATE_BYTES: Optional[bytes] = None
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_FAILED = False


def _template_bytes() -> Optional[bytes]:
    """Return the Damen template as .docx bytes, or None when unavailable."""
    global _TEMPLATE_BYTES, _TEMPLATE_FAILED
    with _TEMPLATE_LOCK:
        if _TEMPLATE_BYTES is not None or _TEMPLATE_FAILED:
            return _TEMPLATE_BYTES
        if not os.path.isfile(_TEMPLATE_PATH):
            _TEMPLATE_FAILED = True
            logger.warning("Damen template not found at %s — using blank documents.",
                           _TEMPLATE_PATH)
            return None
        try:
            # A .dotx (template) is a ZIP just like a .docx; the only difference
            # is one content-type string. python-docx refuses to open a .dotx,
            # so copy the ZIP in memory and swap that string.
            buf = io.BytesIO()
            with zipfile.ZipFile(_TEMPLATE_PATH, "r") as zin, \
                 zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename == "[Content_Types].xml":
                        data = data.replace(
                            b"wordprocessingml.template.main+xml",
                            b"wordprocessingml.document.main+xml",
                        )
                    zout.writestr(item, data)
            _TEMPLATE_BYTES = buf.getvalue()
        except Exception as exc:
            _TEMPLATE_FAILED = True
            logger.warning("Could not load Damen template (%s), using blank doc.", exc)
        return _TEMPLATE_BYTES


def _new_doc() -> Document:
    """Return a Document pre-loaded with the official Damen template styles."""
    data = _template_bytes()
    if data:
        try:
            doc = Document(io.BytesIO(data))
            # Clear placeholder body content; keep styles, page layout, fonts.
            # w:sectPr is the last body child and holds page margins/size — preserve it.
            from docx.oxml.ns import qn as _qn
            _sectPr = _qn("w:sectPr")
            for el in list(doc.element.body):
                if el.tag != _sectPr:
                    doc.element.body.remove(el)
            return doc
        except Exception as exc:
            logger.warning("Could not open Damen template (%s), using blank doc.", exc)
    return Document()


def _spare_part_columns(spare_parts: list) -> list[tuple[str, str]]:
    """Return the (heading, key) columns worth rendering for a parts table.

    Description and quantity always appear. IFS and supplier numbers appear only
    when at least one part actually has them — previously both were rendered
    empty in every job plan, which reads as missing data rather than data the
    supplier manual never provided.
    """
    cols: list[tuple[str, str]] = []
    for heading, key in (("IFS number", "ifs_number"),
                         ("Supplier number", "supplier_number")):
        if any(str(p.get(key, "") or "").strip() for p in spare_parts):
            cols.append((heading, key))
    cols.append(("Description", "description"))
    cols.append(("Quantity", "quantity"))
    return cols


def _safe_filename(text: str, maxlen: int = 50) -> str:
    """Turn a job title into a filename-safe slug, e.g. 'Replace Oil (Main)' →
    'Replace-Oil-Main'. Falls back to 'job' when nothing usable is left."""
    s = re.sub(r"[^A-Za-z0-9 _-]", "", text or "").strip()
    s = re.sub(r"\s+", "-", s)
    return (s[:maxlen] or "job").strip("-")


def _parse_interval(interval: str) -> tuple[str, str, str]:
    """Return (calendar_value, calendar_unit, running_hours) for the Master PM interval row.

    Handles dual-trigger intervals like "6 months or 500 running hours, whichever comes first"
    by extracting both the calendar part and the running-hours part independently.

    The three values fill the Master PM "Interval" row of the Word template:
        [value] [unit]  and/or  [running hours]  Running hours
    e.g. "Every 250 running hours" → ("", "", "250"); "3 Month(s)" → ("3", "Month(s)", "").
    Covered by tests/test_interval_parsing.py.
    """
    s   = (interval or "").strip()
    low = s.lower()

    # ── Running hours (extract before stripping, so "500 rh" doesn't confuse calendar) ──
    rh = ""
    rh_m = re.search(r"(\d[\d,\.]*)\s*(?:running[- ]hours?|running[- ]hrs?|\brh\b)", low)
    if rh_m:
        rh = rh_m.group(1).replace(",", "")

    # ── Calendar part: remove the running-hours clause then parse what remains ──
    cal = re.sub(r"\d[\d,.]*\s*(?:running[- ]hours?|running[- ]hrs?|\brh\b)", "", low)
    cal = re.sub(r"\b(?:or|and|whichever|comes|first|earlier|elapse[sd]?)\b", " ", cal)
    cal = re.sub(r"\s{2,}", " ", cal).strip()

    m_num   = re.search(r"(\d+)", cal)
    num     = m_num.group(1) if m_num else "1"

    if "daily" in cal or "every day" in cal or "each day" in cal:
        return "1", "Day(s)", rh
    if "fortnight" in cal:
        return "14", "Day(s)", rh
    if "week" in cal:
        return num, "Week(s)", rh
    if "quarter" in cal:
        return "3", "Month(s)", rh
    if "biannual" in cal or "semi-annual" in cal or "half-year" in cal:
        return "6", "Month(s)", rh
    if "month" in cal:
        return num, "Month(s)", rh
    if "annual" in cal or "year" in cal:
        return (num if m_num else "1"), "Year(s)", rh
    if "day" in cal:
        return num, "Day(s)", rh

    # No calendar component — running-hours only
    if rh:
        return "", "", rh

    # Fallback: bare number with no unit
    return (num if m_num else ""), "", ""


def _procedure_groups(sec, steps: list) -> tuple[list, list]:
    """Lay out the procedure the way a Damen job plan does.

    Returns (groups, tail). Each group is one numbered main step:
        {"n", "text", "stype", "subs": [(letter, text, stype)], "after": [(kind, obj)]}
    "subs" are the "a. …" sub-steps under it; "after" are the tables and
    drawings placed right after it ("Set all valves according to Figure 1 &
    Table 1" is followed by those). Items with no valid step go in `tail`,
    shown at the end of the procedure.

    Within one step a settings table comes first, then the drawing, then the
    drawing's item list — the order of a Damen job plan (valve settings,
    instrument diagram, description per valve/item).
    """
    types = list(getattr(sec, "step_types", []) or [])
    types += ["PROCEDURE_STEP"] * (len(steps) - len(types))
    groups: list[dict] = []
    for text, stype in zip(steps, types):
        m = SUB_STEP_RE.match(text)
        if m and groups:
            groups[-1]["subs"].append((m.group(1), text[m.end():].strip(), stype))
        else:
            groups.append({"n": len(groups) + 1, "text": text.lstrip("- ").strip(),
                           "stype": stype, "subs": [], "after": []})

    tables = [t for t in (getattr(sec, "tables", []) or []) if t.get("rows")]
    drawings = [f for f in (getattr(sec, "figure_b64", []) or []) if "caption" in f]
    tail: list = []
    by_step: dict[int, dict] = {}
    for t in tables:
        by_step.setdefault(t.get("after_step") or 0, {"t": [], "f": []})["t"].append(t)
    for f in drawings:
        by_step.setdefault(f.get("after_step") or 0, {"t": [], "f": []})["f"].append(f)
    for step_no, items in sorted(by_step.items()):
        ts, fs = items["t"], items["f"]
        ordered = ([("table", t) for t in ts[:1]] + [("figure", f) for f in fs]
                   + [("table", t) for t in ts[1:]])
        if 1 <= step_no <= len(groups):
            groups[step_no - 1]["after"].extend(ordered)
        else:
            tail.extend(ordered)
    return groups, tail


def _caption_par(doc, text: str) -> None:
    """Word-style caption under a table or figure ("Table 1 Valve settings")."""
    cap = doc.add_paragraph(text)
    cap.paragraph_format.space_after = Pt(8)
    for r in cap.runs:
        r.font.size = Pt(8)
        r.font.italic = True
        r.font.color.rgb = RGBColor(0x44, 0x54, 0x6A)


def _fit_table(table, cells: list, total_cm: float = 16.0) -> None:
    """Column widths by content (a "Description" column gets the room, short
    codes stay narrow) and the table kept on one page with its caption."""
    from docx.oxml import OxmlElement
    width = len(table.columns)
    longest = [max([len(str(r[c])) for r in cells if c < len(r)] + [3]) for c in range(width)]
    weights = [min(max(n, 4), 40) for n in longest]
    total = sum(weights) or 1
    table.autofit = False
    for c, col in enumerate(table.columns):
        w = Cm(total_cm * weights[c] / total)
        col.width = w
        for cell in col.cells:
            cell.width = w
    for row in table.rows:
        tr_pr = row._tr.get_or_add_trPr()
        cant = OxmlElement("w:cantSplit")
        tr_pr.append(cant)
        for cell in row.cells:
            for p in cell.paragraphs:
                p.paragraph_format.keep_with_next = True


def _docx_attachment(doc, kind: str, obj: dict, counters: dict) -> None:
    """Insert one table (as a real, editable Word table) or drawing + caption."""
    counters[kind] += 1
    num = counters[kind]
    caption = obj.get("caption", "")
    if kind == "table":
        headers, rows = obj.get("headers") or [], obj.get("rows") or []
        width = max([len(headers)] + [len(r) for r in rows])
        t = doc.add_table(rows=0, cols=width)
        t.style = "Table Grid"
        if headers:
            hr = t.add_row()
            for c, h in enumerate(headers):
                _put(hr.cells[c], h, bold=True)
        for row in rows:
            rr = t.add_row()
            for c, val in enumerate(row):
                _put(rr.cells[c], val)
        _fit_table(t, [headers] + rows if headers else rows)
        _caption_par(doc, f"Table {num} {caption}".strip())
        return
    try:
        img = base64.b64decode(obj.get("b64", ""))
        doc.add_picture(io.BytesIO(img), width=Cm(13))
        _caption_par(doc, f"Figure {num} {caption}".strip())
    except Exception as fig_e:
        logger.debug("Could not embed figure %d in docx: %s", num, fig_e)


def _html_attachment(kind: str, obj: dict, counters: dict) -> str:
    """One table (real HTML table, copyable/translatable) or drawing + caption.

    Inline styles only — Maximo strips <style> blocks.
    """
    e = _html.escape
    counters[kind] += 1
    num = counters[kind]
    caption_style = 'style="font-size:11px;font-style:italic;color:#44546A;margin:3px 0 10px;"'
    if kind == "table":
        cell = 'style="border:1px solid #999;padding:3px 7px;font-size:12px;text-align:left;"'
        head = "".join(f"<th {cell}>{e(h)}</th>" for h in obj.get("headers") or [])
        body = "".join("<tr>" + "".join(f"<td {cell}>{e(v)}</td>" for v in row) + "</tr>"
                       for row in obj.get("rows") or [])
        caption = f"Table {num} {obj.get('caption', '')}".strip()
        return (f'  <table style="border-collapse:collapse;margin:8px 0 0;">'
                + (f"<tr>{head}</tr>" if head else "") + body + "</table>"
                + f"\n  <p {caption_style}>{e(caption)}</p>")
    mime = "image/png" if obj.get("ext") == "png" else "image/jpeg"
    caption = f"Figure {num} {obj.get('caption', '')}".strip()
    return (f'  <figure style="margin:8px 0;">'
            f'<img src="data:{mime};base64,{obj.get("b64", "")}" '
            f'style="max-width:100%;border:1px solid #ddd;" alt="Figure {num}"/>'
            f'<figcaption {caption_style}>{e(caption)}</figcaption></figure>')


def _parse_duration(duration: str) -> tuple[str, str]:
    """Return (value, unit) for the Duration row, e.g. ('0.1', 'Hours')."""
    s = (duration or "").strip()
    if not s:
        return "", "Hours"
    m = re.search(r"([\d][\d\.,\s–\-to]*)", s)
    val = (m.group(1).strip() if m else s).rstrip("-– ")
    unit = "Hours" if "hour" in s.lower() or re.search(r"\bh\b|hrs", s.lower()) else "Minutes"
    return val or s, unit


def _merge(row, start, end):
    """Merge table cells start..end (inclusive) in one row; return the merged cell."""
    cell = row.cells[start]
    for i in range(start + 1, end + 1):
        cell = cell.merge(row.cells[i])
    return cell


def _put(cell, text, *, bold=False, align=None, color=None, size=10, bg=None):
    """Replace a table cell's text with one Arial run, optionally styled and shaded."""
    cell.paragraphs[0].clear()
    run = cell.paragraphs[0].add_run("" if text is None else str(text))
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.name = "Arial"
    if color:
        run.font.color.rgb = color
    if align:
        cell.paragraphs[0].alignment = align
    if bg:
        _set_cell_bg(cell, bg)


def _blue_heading(doc, text, size=12):
    """Add a bold Damen-blue section heading (Procedure, Warning, Notes, ...)."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(2)
    r = p.add_run(text)
    r.font.bold = True
    r.font.size = Pt(size)
    r.font.name = "Arial"
    r.font.color.rgb = HEADING_BLUE
    return p


def _body(doc, text, size=10):
    """Add a normal Arial body paragraph."""
    p = doc.add_paragraph(text)
    for r in p.runs:
        r.font.size = Pt(size)
        r.font.name = "Arial"
    return p


# ── Single job plan (.docx) in the Damen template ────────────────────────────

def _bar_row(table, text):
    """Add a full-width bold-centered header bar row (e.g. 'Jobplan')."""
    row = table.add_row()
    cell = _merge(row, 0, len(row.cells) - 1)
    _put(cell, text, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
    return row


def _kv_row(table, label, value, *, ncols):
    """Label in col 0 (bold), value merged across the remaining columns."""
    row = table.add_row()
    _put(row.cells[0], label, bold=True)
    _put(_merge(row, 1, ncols - 1), value)
    return row


def generate_job_plan_doc(sec, output_path: str, vessel_name: str,
                          prepared_by: str, doc_number: str,
                          generate_html: bool = True) -> dict:
    """Render one job plan .docx in the Damen template. Returns metadata.

    `sec` is a PMSection (step 2). The document is built top-to-bottom in the
    same order as the Damen template:
        Jobplan table → Master PM table → References table →
        procedure title → DAMEN General Warning → [LOTO, only if AMD_INCLUDE_LOTO] → [Warning] →
        [Cautions] → [Notes] → Procedure (numbered) → [Figures] →
        [Damen Recommendation] → [Damen Clarification] → [Special tools] →
        [Spare parts table] → provenance footer.
    Sections in [brackets] only appear when the job has content for them.

    The returned metadata dict feeds the HTML index and is what server.py sends
    back to the browser for the "Step 3" list. When generate_html is True the
    matching Maximo .html file is written next to the .docx as well.
    """
    title    = sec.title or sec.section_title or f"{sec.component_name} maintenance"
    proc_ttl = sec.procedure_title or sec.section_title or title
    dur_v, dur_u = _parse_duration(sec.estimated_duration)
    iv_v, iv_u, iv_rh = _parse_interval(sec.interval)

    doc = _new_doc()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21.0), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2.0)
    section.top_margin = section.bottom_margin = Cm(1.8)
    doc.styles["Normal"].font.name = "Arial"
    doc.styles["Normal"].font.size = Pt(10)

    # ── Jobplan field table (3 cols so Duration can be value | unit) ──────────
    jp = doc.add_table(rows=0, cols=3)
    jp.style = "Table Grid"
    _bar_row(jp, "Jobplan")
    _kv_row(jp, "Title", title, ncols=3)
    drow = jp.add_row()
    _put(drow.cells[0], "Duration (2x)", bold=True)
    _put(drow.cells[1], dur_v)
    _put(drow.cells[2], dur_u)
    _kv_row(jp, "Classification", sec.classification or "N/A", ncols=3)
    _kv_row(jp, "Criteria", sec.criteria or "N/A", ncols=3)
    _kv_row(jp, "Labor", sec.labor or "—", ncols=3)

    doc.add_paragraph()

    # ── Master PM table (6 cols so the Interval row matches the template) ─────
    mp = doc.add_table(rows=0, cols=6)
    mp.style = "Table Grid"
    _bar_row(mp, "Master PM")
    _WORK_TYPE_LABEL = {"PM": "Preventive Maintenance", "CERT": "Certificate Renewal", "IN": "Inspection"}
    _kv_row(mp, "Work Type", _WORK_TYPE_LABEL.get(getattr(sec, "work_type", "PM"), "Preventive Maintenance"), ncols=6)
    _kv_row(mp, "Job Type", "OEM Frequency", ncols=6)
    irow = mp.add_row()
    _put(irow.cells[0], "Interval", bold=True)
    _put(irow.cells[1], iv_v, align=WD_ALIGN_PARAGRAPH.CENTER)
    _put(irow.cells[2], iv_u)
    _put(irow.cells[3], "and/or", align=WD_ALIGN_PARAGRAPH.CENTER)
    _put(irow.cells[4], iv_rh, align=WD_ALIGN_PARAGRAPH.CENTER)
    _put(irow.cells[5], "Running hours")
    phase_1 = getattr(sec, "phase_1_interval", "") or ""
    conj    = getattr(sec, "interval_conjunction", "") or ""
    initial_val = "No"
    if phase_1:
        conj_label = {"then": "then", "or_whichever_first": "or whichever comes first",
                      "and": "and"}.get(conj, conj)
        initial_val = f"Yes — {phase_1}" + (f" {conj_label} recurring" if conj_label else "")
    _kv_row(mp, "Initial", initial_val, ncols=6)

    doc.add_paragraph()

    # ── References table ──────────────────────────────────────────────────────
    refs = [sec.source_manual] if sec.source_manual else []
    source_pages = getattr(sec, "source_pages", "") or ""
    rt = doc.add_table(rows=0, cols=3)
    rt.style = "Table Grid"
    _bar_row(rt, "References")
    hdr = rt.add_row()
    _put(hdr.cells[0], "Nr.", bold=True)
    _put(hdr.cells[1], "Filename", bold=True)
    _put(hdr.cells[2], "Pages", bold=True)
    for i, ref in enumerate(refs, start=1):
        rr = rt.add_row()
        _put(rr.cells[0], i)
        _put(rr.cells[1], os.path.splitext(ref)[0])
        _put(rr.cells[2], f"p. {source_pages}" if source_pages else "—")
    rt.columns[0].width = Cm(1.5)
    rt.columns[2].width = Cm(2.5)

    # ── Long-description section (template order) ─────────────────────────────
    doc.add_paragraph()
    _blue_heading(doc, proc_ttl)

    # DAMEN General Warning — always present
    _blue_heading(doc, "DAMEN General Warning")
    _body(doc, GENERAL_WARNING)

    # LOTO / Isolation notice — off by default: LOTO is covered by the Damen
    # safety guidelines the General Warning refers to (AMD_INCLUDE_LOTO).
    if CONFIG.include_loto and getattr(sec, "requires_isolation", False):
        iso_type = getattr(sec, "isolation_type", "") or "mechanical"
        _blue_heading(doc, "Isolation Required (LOTO)")
        _body(doc, f"This task requires {iso_type} isolation before work begins. "
              "Apply lockout/tagout procedure and verify zero energy state before proceeding.")

    # Warning — only when job has additional safety warnings
    if getattr(sec, "safety_notes", ""):
        _blue_heading(doc, "Warning")
        _body(doc, sec.safety_notes)

    # Cautions — only when risk of equipment damage exists
    if getattr(sec, "cautions", ""):
        _blue_heading(doc, "Cautions")
        _body(doc, sec.cautions)

    # Notes — only when informational notes are present
    if getattr(sec, "notes", ""):
        _blue_heading(doc, "Notes")
        _body(doc, sec.notes)

    # Procedure — always present. Numbered main steps, lettered sub-steps, and
    # the tables / drawings each step refers to placed straight after it.
    steps = [t for t in sec.tasks if t.strip()]
    _blue_heading(doc, "Procedure")
    groups, tail = _procedure_groups(sec, steps)
    counters = {"table": 0, "figure": 0}

    def _step_par(label: str, text: str, indent_cm: float) -> None:
        p = doc.add_paragraph(f"{label} {text}")
        p.paragraph_format.left_indent = Cm(indent_cm)
        p.paragraph_format.first_line_indent = Cm(-0.6)
        p.paragraph_format.space_after = Pt(2)
        for r in p.runs:
            r.font.size = Pt(10)

    for g in groups:
        _step_par(f"{g['n']}.", g["text"], 0.6)
        for letter, text, _ in g["subs"]:
            _step_par(f"{letter}.", text, 1.4)
        for kind, obj in g["after"]:
            _docx_attachment(doc, kind, obj, counters)
    for kind, obj in tail:
        _docx_attachment(doc, kind, obj, counters)

    # Other pictures found on the job's source pages (not referenced by a step)
    figures = [f for f in (getattr(sec, "figure_b64", []) or []) if "caption" not in f]
    if figures:
        _blue_heading(doc, "Figures from Manual")
        for fig in figures:
            counters["figure"] += 1
            fig_i = counters["figure"]
            try:
                img_bytes = base64.b64decode(fig.get("b64", ""))
                doc.add_picture(io.BytesIO(img_bytes), width=Cm(14))
                cap = doc.add_paragraph(
                    f"Figure {fig_i} — extracted from {sec.source_manual}"
                    + (f", p. {source_pages}" if source_pages else ""))
                for r in cap.runs:
                    r.font.size = Pt(8)
                    r.font.italic = True
                    r.font.name = "Arial"
            except Exception as fig_e:
                logger.debug("Could not embed figure %d in docx: %s", fig_i, fig_e)

    # Damen Recommendation — only when present
    if getattr(sec, "damen_recommendation", ""):
        _blue_heading(doc, "Damen Recommendation")
        _body(doc, sec.damen_recommendation)

    # Damen Clarification — only when present
    if getattr(sec, "damen_clarification", ""):
        _blue_heading(doc, "Damen Clarification")
        _body(doc, sec.damen_clarification)

    # Special tools — extracted, editable, and previously dropped on the floor:
    # the section heading promised "Special tools" but only parts were rendered.
    tools = getattr(sec, "tools_required", "") or ""
    spare_parts = getattr(sec, "spare_parts", []) or []
    if tools and not spare_parts:
        _blue_heading(doc, "Special tools")
        _body(doc, tools)
    elif tools:
        _blue_heading(doc, "Special tools required")
        _body(doc, tools)

    # Spare parts / Special tools — only when parts are listed
    if spare_parts:
        _blue_heading(doc, "Spare parts / Special tools")
        # IFS and supplier numbers are only shown when something actually
        # supplies them. Rendering two permanently blank columns in every job
        # plan looked like missing data rather than data we never had.
        cols = _spare_part_columns(spare_parts)
        spt = doc.add_table(rows=1, cols=len(cols))
        spt.style = "Table Grid"
        hdr = spt.rows[0]
        for i, (heading, _key) in enumerate(cols):
            _put(hdr.cells[i], heading, bold=True, bg=HEADER_BG,
                 color=RGBColor(0xFF, 0xFF, 0xFF))
        for idx, part in enumerate(spare_parts):
            dr = spt.add_row()
            bg = "F2F2F2" if idx % 2 == 0 else None
            for i, (_heading, key) in enumerate(cols):
                _put(dr.cells[i], str(part.get(key, "") or ""), bg=bg)

    # Document provenance footer. The vessel name and preparer are collected in
    # the UI/CLI and shown in the index, but until now never reached the .docx
    # itself, leaving generated job plans unattributable once downloaded.
    prov = doc.add_paragraph()
    prov.paragraph_format.space_before = Pt(14)
    prov_run = prov.add_run(
        f"{doc_number}  ·  Vessel: {vessel_name}  ·  Prepared by: {prepared_by}"
        f"  ·  {date.today().strftime('%d %B %Y')}"
    )
    prov_run.font.size = Pt(8)
    prov_run.font.name = "Arial"
    prov_run.font.italic = True
    prov_run.font.color.rgb = RGBColor(0x80, 0x80, 0x80)

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    doc.save(output_path)

    meta = {
        "doc_number": doc_number,
        "title": title,
        "equipment": sec.component_name,
        "tag": sec.component_tag,
        "interval": sec.interval,
        "n_steps": len(steps),
        "manual": sec.source_manual,
        "source_pages": source_pages,
        "confidence": round(float(getattr(sec, "confidence", 0.0) or 0.0), 2),
        "confidence_reason": getattr(sec, "confidence_reason", "") or "",
        "needs_review": bool(getattr(sec, "needs_review", False)),
        "filename": os.path.basename(output_path),
        "path": os.path.abspath(output_path),
    }

    if generate_html:
        html_path = os.path.splitext(output_path)[0] + ".html"
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(_longdesc_html(sec, steps, doc_number, title))
        meta["html_filename"] = os.path.basename(html_path)
        meta["html_path"] = os.path.abspath(html_path)

    return meta


# ── Maximo long-description HTML (the part pasted into Maximo) ────────────────

def _confidence_badge_html(sec) -> str:
    """A small coloured badge summarising the AI's extraction confidence."""
    conf = float(getattr(sec, "confidence", 0.0) or 0.0)
    if conf <= 0.0:
        return ""  # unknown — don't imply a false rating
    reason = _html.escape(getattr(sec, "confidence_reason", "") or "")
    if conf >= 0.8:
        colour, label = "#137333", "High confidence"
    elif conf >= 0.6:
        colour, label = "#9a6700", "Medium confidence"
    else:
        colour, label = "#b3261e", "Low confidence — needs review"
    pct = int(round(conf * 100))
    tip = f' title="{reason}"' if reason else ""
    return (
        f'  <p style="margin:2px 0 8px;"{tip}>'
        f'<span style="display:inline-block;font-size:11px;font-weight:bold;color:#fff;'
        f'background:{colour};border-radius:10px;padding:2px 9px;">'
        f'{label} · {pct}%</span></p>'
    )


def _longdesc_html(sec, steps, doc_number, title) -> str:
    """Build the Maximo long-description HTML page for one job.

    Mirrors the long-description part of the .docx (same section order), but
    with inline styles only, because Maximo strips <style> blocks. The engineer
    copies everything between the COPY FROM / COPY TO comments into Maximo.
    Every piece of user/AI text goes through html.escape (`e`).
    """
    # Tiny helpers: `e` escapes text, `h3` / `p` emit styled heading/paragraph.
    e = _html.escape
    h3 = lambda t: f'  <h3 style="color:#2E74B5;margin:10px 0 2px;">{e(t)}</h3>'
    p  = lambda t: f'  <p style="font-size:13px;margin:2px 0;">{e(t)}</p>'

    proc_title = getattr(sec, "procedure_title", "") or title

    # A step's own warning / explanation lines ("\n" in the text) stay on
    # separate lines, as in the Word document.
    step_text = lambda t: e(t).replace("\n", "<br>")

    parts = [
        '<div style="font-family:Arial,sans-serif;color:#222;max-width:820px;">',
        f'  <h3 style="color:#2E74B5;margin:0 0 6px;">{e(proc_title)}</h3>',
        h3("DAMEN General Warning"),
        p(GENERAL_WARNING),
    ]

    if CONFIG.include_loto and getattr(sec, "requires_isolation", False):
        iso_type = getattr(sec, "isolation_type", "") or "mechanical"
        parts += [
            h3("Isolation Required (LOTO)"),
            f'  <p style="font-size:13px;margin:2px 0;color:#b3261e;font-weight:bold;">'
            f'⚡ This task requires <b>{e(iso_type)}</b> isolation before work begins. '
            f'Apply lockout/tagout procedure and verify zero energy state before proceeding.</p>',
        ]

    if getattr(sec, "safety_notes", ""):
        parts += [h3("Warning"), p(sec.safety_notes)]

    if getattr(sec, "cautions", ""):
        parts += [h3("Cautions"), p(sec.cautions)]

    if getattr(sec, "notes", ""):
        parts += [h3("Notes"), p(sec.notes)]

    step_types = list(getattr(sec, "step_types", []) or [])
    # Pad to match steps length
    while len(step_types) < len(steps):
        step_types.append("PROCEDURE_STEP")
    # No step labels in the text that is pasted into Maximo — the Damen job
    # plan is the plain OEM procedure. Isolation steps only get a LOTO label
    # when AMD_INCLUDE_LOTO is on.
    _type_colors = {
        "SAFETY_PREREQUISITE": (("#b3261e", "⚡ Isolation / LOTO") if CONFIG.include_loto
                                else (None, None)),
    }
    def badge(stype: str) -> str:
        colour, label = _type_colors.get(stype, (None, None))
        return (f'<span style="font-size:10px;font-weight:bold;color:{colour};'
                f'margin-right:5px;white-space:nowrap;">[{label}]</span>' if colour else "")

    # Numbered main steps with lettered sub-steps; the list is closed and
    # reopened (start=N) around the tables / drawings placed after a step.
    groups, tail = _procedure_groups(sec, steps)
    counters = {"table": 0, "figure": 0}
    ol_open = '  <ol start="{n}" style="font-size:13px;padding-left:22px;margin:2px 0;">'
    proc = [h3("Procedure")]
    is_open = False
    for g in groups:
        if not is_open:
            proc.append(ol_open.format(n=g["n"]))
            is_open = True
        subs = ""
        if g["subs"]:
            subs = ('\n      <ol type="a" style="padding-left:20px;margin:2px 0;">'
                    + "".join(f'\n        <li style="margin:2px 0;">{badge(st)}{step_text(t)}</li>'
                              for _, t, st in g["subs"])
                    + "\n      </ol>")
        proc.append(f'    <li style="margin:3px 0;">{badge(g["stype"])}{step_text(g["text"])}{subs}</li>')
        if g["after"]:
            proc.append("  </ol>")
            is_open = False
            proc += [_html_attachment(kind, obj, counters) for kind, obj in g["after"]]
    if is_open:
        proc.append("  </ol>")
    proc += [_html_attachment(kind, obj, counters) for kind, obj in tail]
    parts += proc

    if getattr(sec, "damen_recommendation", ""):
        parts += [h3("Damen Recommendation"), p(sec.damen_recommendation)]

    if getattr(sec, "damen_clarification", ""):
        parts += [h3("Damen Clarification"), p(sec.damen_clarification)]

    # Other pictures found on the job's source pages (not referenced by a step)
    figures = [f for f in (getattr(sec, "figure_b64", []) or []) if "caption" not in f]
    if figures:
        parts.append(h3("Figures from Manual"))
        src_pg = getattr(sec, "source_pages", "") or ""
        for fig_i, fig in enumerate(figures, counters["figure"] + 1):
            b64 = fig.get("b64", "")
            ext = fig.get("ext", "jpeg")
            mime = "image/png" if ext == "png" else "image/jpeg"
            caption_text = (f"Figure {fig_i} — {e(sec.source_manual)}"
                            + (f", p. {e(src_pg)}" if src_pg else ""))
            parts.append(
                f'  <figure style="margin:10px 0;">'
                f'<img src="data:{mime};base64,{b64}" '
                f'style="max-width:100%;border:1px solid #ddd;border-radius:3px;" '
                f'alt="Figure {fig_i}"/>'
                f'<figcaption style="font-size:11px;color:#666;margin-top:3px;">'
                f'{caption_text}</figcaption></figure>'
            )

    spare_parts = getattr(sec, "spare_parts", []) or []
    # Special tools — same omission as the .docx: extracted and editable, but
    # never shown to the technician who has to fetch them.
    tools = getattr(sec, "tools_required", "") or ""
    if tools:
        parts += [h3("Special tools required"), p(tools)]

    if spare_parts:
        # Only render part-number columns that actually carry values (see
        # _spare_part_columns) so the table does not advertise missing data.
        cols = _spare_part_columns(spare_parts)
        header_cells = "".join(
            f'<th style="border:1px solid #ccc;padding:4px 8px;">{e(head)}</th>'
            for head, _key in cols)
        rows = "\n".join(
            "    <tr>" + "".join(
                f'<td style="border:1px solid #ccc;padding:4px 8px;">'
                f'{e(str(pt.get(key, "") or ""))}</td>' for _head, key in cols
            ) + "</tr>"
            for pt in spare_parts)
        parts += [
            h3("Spare parts / Special tools"),
            '  <table style="font-size:13px;border-collapse:collapse;width:100%;">',
            f'    <tr style="background:#D9D9D9;font-weight:bold;">{header_cells}</tr>',
            rows,
            '  </table>',
        ]

    # Source reference footer
    src_manual = getattr(sec, "source_manual", "")
    src_pg = getattr(sec, "source_pages", "") or ""
    if src_manual:
        ref_text = f"Source: {src_manual}" + (f", p. {src_pg}" if src_pg else "")
        parts.append(
            f'  <p style="font-size:11px;color:#888;margin-top:14px;border-top:1px solid #eee;'
            f'padding-top:6px;">{e(ref_text)}</p>'
        )

    parts.append("</div>")
    inner = "\n".join(parts)

    return (f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>{e(doc_number)} — {e(title)}</title></head>
<body style="margin:1.5rem;">
{_confidence_badge_html(sec)}
<!-- ▼▼▼  COPY FROM HERE INTO THE MAXIMO LONG-DESCRIPTION FIELD  ▼▼▼ -->
{inner}
<!-- ▲▲▲  COPY TO HERE  ▲▲▲ -->
</body></html>""")


# ── HTML index ───────────────────────────────────────────────────────────────

def _url_quote(name: str) -> str:
    """Percent-encode a generated filename for use in an href."""
    return _quote(str(name or ""), safe="")


def _build_index_html(plans, vessel_name, prepared_by, output_path) -> str:
    """Write index.html — a table listing every job plan with links to its
    .docx and .html — and return its absolute path. `plans` is the list of
    metadata dicts returned by generate_job_plan_doc()."""
    def _pages_cell(p: dict) -> str:
        """'p. 12-14' for the Pages column, or an em dash when unknown."""
        pg = _html.escape(str(p.get("source_pages", "")))
        return f"p.&nbsp;{pg}" if pg else "—"

    def _conf_cell(p: dict) -> str:
        """Coloured High / Medium / Review badge for the Confidence column."""
        conf = float(p.get("confidence", 0.0) or 0.0)
        if conf <= 0.0:
            return '<span style="color:#888">—</span>'
        pct = int(round(conf * 100))
        if conf >= 0.8:
            colour, label = "#137333", "High"
        elif conf >= 0.6:
            colour, label = "#9a6700", "Medium"
        else:
            colour, label = "#b3261e", "Review"
        reason = _html.escape(p.get("confidence_reason", "") or "")
        tip = f' title="{reason}"' if reason else ""
        return (f'<span{tip} style="display:inline-block;font-size:11px;font-weight:bold;'
                f'color:#fff;background:{colour};border-radius:9px;padding:1px 8px;">'
                f'{label} {pct}%</span>')

    e = _html.escape
    # Every value below can contain characters the engineer typed in the review
    # UI (job titles, equipment names, vessel name). Without escaping, a single
    # '<' or '&' silently corrupts the index page.
    rows = "\n".join(
        f"""<tr>
          <td><code>{e(str(p['doc_number']))}</code></td>
          <td>{e(str(p['title']))}</td>
          <td>{e(str(p['tag']))} — {e(str(p['equipment']))}</td>
          <td>{e(str(p['interval']))}</td>
          <td style="text-align:center">{p['n_steps']}</td>
          <td style="text-align:center">{_conf_cell(p)}</td>
          <td><a href="{_url_quote(p['html_filename'])}">HTML&nbsp;(Maximo)</a> &nbsp;·&nbsp;
              <a href="{_url_quote(p['filename'])}">Word</a></td>
          <td>{e(str(p['manual']))}</td>
          <td style="white-space:nowrap">{_pages_cell(p)}</td>
        </tr>""" for p in plans
    )
    vessel_name = e(str(vessel_name))
    prepared_by = e(str(prepared_by))
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Damen AMD — Job Plans Index</title>
<style>
  body {{ font-family: Arial, sans-serif; margin: 2rem; color:#222; }}
  h1 {{ color:#003580; }} .sub {{ color:#0099CC; margin-top:-0.6rem; }}
  table {{ border-collapse: collapse; width:100%; margin-top:1rem; }}
  th, td {{ border:1px solid #ccc; padding:6px 10px; font-size:14px; text-align:left; }}
  th {{ background:#003580; color:#fff; }}
  tr:nth-child(even) td {{ background:#E6F1FB; }}
  code {{ background:#eef; padding:1px 5px; border-radius:3px; }}
  .meta {{ font-size:13px; color:#555; }} .warn {{ color:#C00000; font-style:italic; font-size:13px; }}
</style></head><body>
<h1>⚓ Damen AMD — Preventive Maintenance Job Plans</h1>
<p class="sub">Asset Management Division</p>
<p class="meta"><b>Vessel:</b> {vessel_name} &nbsp;|&nbsp; <b>Prepared by:</b> {prepared_by}
 &nbsp;|&nbsp; <b>Date:</b> {date.today().strftime('%d %B %Y')} &nbsp;|&nbsp;
 <b>{len(plans)}</b> job plan(s)</p>
<p class="warn">⚠ Draft — review and approve before activating in Maximo. Fields marked —/blank
 (Labor, Criteria, Duration) are completed manually in Maximo.</p>
<table>
  <tr><th>Doc No.</th><th>Job Title</th><th>Equipment</th><th>Interval</th>
      <th>Steps</th><th>Confidence</th><th>Job plan</th><th>Source manual</th><th>Pages</th></tr>
  {rows}
</table>
</body></html>"""
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    return os.path.abspath(output_path)


# ── Human-in-the-loop two-step entrypoints ───────────────────────────────────

def bundle_docx_only(
    pm_sections: list,
    output_dir: str,
    vessel_name: str = "[Vessel Name]",
    prepared_by: str = "AMD AI Agent",
    doc_prefix: Optional[str] = None,
) -> dict:
    """
    Step 1 of the human-in-the-loop flow: generate only the Word .docx files.
    HTML files and the ZIP are NOT created yet — call finalize_html() after user approval.

    Returns dict: {"plans": [...], "docx_paths": [...]}
    """
    if not pm_sections:
        raise ValueError("No PM sections provided — nothing to generate.")
    if doc_prefix is None:
        doc_prefix = f"AMD-JP-{date.today().strftime('%Y%m%d')}"

    os.makedirs(output_dir, exist_ok=True)
    logger.info(f"Generating {len(pm_sections)} docx job plan(s) (no HTML yet)")

    plans, docx_paths = [], []
    for i, sec in enumerate(pm_sections, start=1):
        doc_number = f"{doc_prefix}-{i:03d}"
        title = sec.title or sec.section_title or sec.component_name
        fname = f"{doc_number}_{_safe_filename(title)}.docx"
        meta = generate_job_plan_doc(
            sec, output_path=os.path.join(output_dir, fname),
            vessel_name=vessel_name, prepared_by=prepared_by,
            doc_number=doc_number, generate_html=False)
        plans.append(meta)
        docx_paths.append(meta["path"])
        logger.info(f"  ✓ {doc_number}  {meta['title']}  ({meta['interval']}, {meta['n_steps']} steps)")

    return {"plans": plans, "docx_paths": docx_paths}


def finalize_html(
    pm_sections: list,
    plans_meta: list,
    output_dir: str,
    vessel_name: str = "[Vessel Name]",
    prepared_by: str = "AMD AI Agent",
) -> dict:
    """
    Step 2 of the human-in-the-loop flow: generate Maximo HTML for each approved
    docx, build the clickable HTML index, and bundle everything into a ZIP.

    Returns dict: {"plans", "html_paths", "index_path", "zip_path"}
    """
    html_paths = []
    for sec, plan in zip(pm_sections, plans_meta):
        steps = [t for t in sec.tasks if t.strip()]
        html_path = os.path.splitext(plan["path"])[0] + ".html"
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(_longdesc_html(sec, steps, plan["doc_number"], plan["title"]))
        plan["html_filename"] = os.path.basename(html_path)
        plan["html_path"] = os.path.abspath(html_path)
        html_paths.append(html_path)
        logger.info(f"  ✓ HTML: {plan['doc_number']}")

    index_path = _build_index_html(
        plans_meta, vessel_name, prepared_by,
        os.path.join(output_dir, "index.html"))

    zip_path = os.path.join(output_dir, "job_plans.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(index_path, "index.html")
        for plan in plans_meta:
            zf.write(plan["path"], os.path.basename(plan["path"]))
            zf.write(plan["html_path"], os.path.basename(plan["html_path"]))
    logger.info(f"  Bundled {len(plans_meta)} job plan(s) → {zip_path}")

    return {
        "plans": plans_meta,
        "html_paths": html_paths,
        "index_path": index_path,
        "zip_path": os.path.abspath(zip_path),
    }


# ── Legacy single-shot entrypoint (dry-run / backward compat) ────────────────

def bundle_job_plans(
    pm_sections: list,
    output_dir: str,
    vessel_name: str = "[Vessel Name]",
    prepared_by: str = "AMD AI Agent",
    doc_prefix: Optional[str] = None,
) -> dict:
    """
    Generate one Damen-template job plan (.docx + Maximo .html) per job, plus an
    HTML index and a ZIP bundle.

    Returns dict: {"plans", "docx_paths", "html_paths", "index_path", "zip_path"}
    """
    if not pm_sections:
        raise ValueError("No PM sections provided — nothing to generate.")
    if doc_prefix is None:
        doc_prefix = f"AMD-JP-{date.today().strftime('%Y%m%d')}"

    os.makedirs(output_dir, exist_ok=True)
    logger.info(f"Generating {len(pm_sections)} job plan(s) into {output_dir}")

    plans, docx_paths, html_paths = [], [], []
    for i, sec in enumerate(pm_sections, start=1):
        doc_number = f"{doc_prefix}-{i:03d}"
        title = sec.title or sec.section_title or sec.component_name
        fname = f"{doc_number}_{_safe_filename(title)}.docx"
        meta  = generate_job_plan_doc(
            sec, output_path=os.path.join(output_dir, fname),
            vessel_name=vessel_name, prepared_by=prepared_by, doc_number=doc_number)
        plans.append(meta)
        docx_paths.append(meta["path"])
        html_paths.append(meta["html_path"])
        logger.info(f"  ✓ {doc_number}  {meta['title']}  "
                    f"({meta['interval']}, {meta['n_steps']} steps)")

    index_path = _build_index_html(
        plans, vessel_name, prepared_by, os.path.join(output_dir, "index.html"))

    zip_path = os.path.join(output_dir, "job_plans.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(index_path, "index.html")
        for p in docx_paths + html_paths:
            zf.write(p, os.path.basename(p))
    logger.info(f"  Bundled {len(plans)} job plan(s) → {zip_path}")

    return {
        "plans": plans,
        "docx_paths": docx_paths,
        "html_paths": html_paths,
        "index_path": index_path,
        "zip_path": os.path.abspath(zip_path),
    }
