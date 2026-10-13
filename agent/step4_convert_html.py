"""
agent/step4_convert_html.py

[LEGACY] Converts the monolithic step3 Word job plan into a single self-contained
HTML review document. The current pipeline produces per-job Maximo HTML via
``agent.jobplans`` (see ``finalize_html`` / ``bundle_job_plans``) and no longer
uses this module. Retained for backward compatibility only.

Nothing in server.py, run_agent.py or the rest of agent/ imports this file.
Its public function is convert_to_html(components, pm_sections, ...), which
builds one long HTML page (cover, component register, tasks grouped by
interval with a side nav, coverage matrix, sign-off table) using the CSS and
JavaScript in HTML_HEAD / HTML_FOOT below, with the Damen logo embedded as
base64 so the file works offline.

Note: unlike agent/jobplans.py, the builders here insert text into the HTML
WITHOUT escaping it. Escape values (html.escape) before reviving this module.
"""

import os
import re
import base64
import logging
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

# ── Logo loader ───────────────────────────────────────────────────────────────

_ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")
_LOGO_PATH  = os.path.join(_ASSETS_DIR, "damen_logo.png")


def _logo_img_tag(height: int = 38, style: str = "") -> str:
    """
    Return an <img> tag with the Damen logo embedded as a base64 data URI.
    Falls back to styled text if the logo file is not found.
    """
    if os.path.isfile(_LOGO_PATH):
        with open(_LOGO_PATH, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        return (f'<img src="data:image/png;base64,{b64}" '
                f'height="{height}" style="display:block;{style}" alt="Damen">')
    # fallback: text logo
    return f'<span style="font-size:20px;font-weight:700;letter-spacing:1px;{style}">DAMEN</span>'

# ── Colour constants (mirrors the Word template) ─────────────────────────────
DAMEN_BLUE  = "#003580"
ACCENT_BLUE = "#0099CC"
CRIT_COLORS = {
    "Critical": ("#C00000", "#FFE5E5"),
    "High":     ("#E36C09", "#FFF0E0"),
    "Medium":   ("#7F7F00", "#FFFFF0"),
    "Low":      ("#375623", "#F0FFF0"),
}

INTERVAL_ORDER = [
    "daily","weekly","monthly","50 ","250 ","500 ",
    "1,000","1000","2,000","2000","3,000","3000","5,000","5000",
    "6 month","annual","yearly","2 year","3 year","overhaul",
]


def _interval_key(interval: str) -> int:
    """Sort position of an interval (daily first ... overhaul last); unknown → last."""
    il = interval.lower()
    for i, kw in enumerate(INTERVAL_ORDER):
        if kw in il:
            return i
    return len(INTERVAL_ORDER)


def _crit_style(criticality: str) -> str:
    """Inline CSS for a coloured criticality pill (Critical/High/Medium/Low)."""
    color, bg = CRIT_COLORS.get(criticality, ("#333", "#f5f5f5"))
    return f"color:{color};background:{bg};padding:2px 8px;border-radius:3px;font-size:11px;font-weight:600"


# ── HTML templates ────────────────────────────────────────────────────────────

HTML_HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Damen AMD — Preventive Maintenance Job Plan</title>
<style>
  :root {{
    --blue: {blue};
    --accent: {accent};
    --border: #d0d7e3;
    --bg: #f4f6fa;
    --card: #ffffff;
    --text: #1a1a2e;
    --muted: #6c757d;
    --warning: #C00000;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: Arial, Helvetica, sans-serif;
    font-size: 13px;
    background: var(--bg);
    color: var(--text);
    line-height: 1.6;
  }}

  /* ── Header bar ───────────────────────────────────────────────── */
  .topbar {{
    background: var(--blue);
    color: white;
    padding: 14px 32px;
    display: flex;
    align-items: center;
    gap: 20px;
    position: sticky;
    top: 0;
    z-index: 100;
    box-shadow: 0 2px 8px rgba(0,0,0,.25);
  }}
  .topbar .logo {{
    display: flex;
    align-items: center;
    border-right: 1px solid rgba(255,255,255,.3);
    padding-right: 20px;
    min-width: 120px;
  }}
  .topbar .subtitle {{ font-size: 13px; opacity: .8; }}
  .topbar .doc-meta {{ margin-left: auto; font-size: 11px; opacity: .7; text-align: right; line-height: 1.8; }}

  /* ── Layout ───────────────────────────────────────────────────── */
  .layout {{ display: flex; min-height: calc(100vh - 54px); }}
  nav {{
    width: 240px;
    min-width: 240px;
    background: var(--blue);
    padding: 20px 0;
    position: sticky;
    top: 54px;
    height: calc(100vh - 54px);
    overflow-y: auto;
  }}
  nav a {{
    display: block;
    padding: 8px 20px;
    color: rgba(255,255,255,.75);
    text-decoration: none;
    font-size: 12px;
    border-left: 3px solid transparent;
    transition: all .15s;
    word-break: break-word;
  }}
  nav a:hover, nav a.active {{
    color: white;
    border-left-color: var(--accent);
    background: rgba(255,255,255,.08);
  }}
  nav .nav-section {{
    padding: 14px 20px 4px;
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: rgba(255,255,255,.4);
  }}
  main {{
    flex: 1;
    padding: 28px 36px;
    max-width: 1200px;
  }}

  /* ── Cards and sections ───────────────────────────────────────── */
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 22px 26px;
    margin-bottom: 28px;
  }}
  .card-title {{
    font-size: 16px;
    font-weight: 700;
    color: var(--blue);
    margin-bottom: 16px;
    padding-bottom: 10px;
    border-bottom: 2px solid var(--accent);
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .section-number {{
    background: var(--blue);
    color: white;
    width: 26px; height: 26px;
    border-radius: 50%;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 12px;
    font-weight: 700;
    flex-shrink: 0;
  }}

  /* ── Alert banner ─────────────────────────────────────────────── */
  .alert {{
    background: #fff3f3;
    border-left: 4px solid var(--warning);
    padding: 10px 16px;
    border-radius: 0 4px 4px 0;
    font-size: 12px;
    color: var(--warning);
    margin-bottom: 20px;
    font-weight: 600;
  }}

  /* ── Meta info grid ───────────────────────────────────────────── */
  .meta-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
    margin-bottom: 20px;
  }}
  .meta-item {{
    background: #f0f4fb;
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 10px 14px;
  }}
  .meta-label {{ font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: .5px; }}
  .meta-value {{ font-size: 13px; font-weight: 600; color: var(--blue); margin-top: 2px; }}

  /* ── Stats row ────────────────────────────────────────────────── */
  .stats-row {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
    gap: 12px;
    margin-bottom: 24px;
  }}
  .stat {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 14px;
    text-align: center;
  }}
  .stat-val {{ font-size: 28px; font-weight: 700; color: var(--blue); }}
  .stat-lbl {{ font-size: 11px; color: var(--muted); margin-top: 2px; }}

  /* ── Tables ───────────────────────────────────────────────────── */
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12px;
    margin-bottom: 16px;
  }}
  th {{
    background: var(--blue);
    color: white;
    padding: 8px 10px;
    text-align: left;
    font-weight: 600;
    font-size: 11px;
  }}
  td {{
    padding: 7px 10px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }}
  tr:nth-child(even) td {{ background: #f0f4fb; }}
  tr:hover td {{ background: #e6f1fb; }}
  .signoff-cell {{ min-height: 32px; min-width: 100px; }}

  /* ── Interval group ───────────────────────────────────────────── */
  .interval-group {{ margin-bottom: 28px; }}
  .interval-header {{
    background: linear-gradient(90deg, var(--accent), #0077aa);
    color: white;
    padding: 8px 16px;
    border-radius: 4px;
    font-size: 13px;
    font-weight: 700;
    margin-bottom: 12px;
    display: flex;
    align-items: center;
    gap: 8px;
  }}
  .interval-badge {{
    background: rgba(255,255,255,.25);
    padding: 1px 8px;
    border-radius: 10px;
    font-size: 11px;
  }}

  /* ── Component block ──────────────────────────────────────────── */
  .comp-block {{
    border: 1px solid var(--border);
    border-radius: 6px;
    margin-bottom: 14px;
    overflow: hidden;
  }}
  .comp-head {{
    background: #f0f4fb;
    padding: 9px 14px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }}
  .comp-tag {{
    background: var(--blue);
    color: white;
    padding: 2px 9px;
    border-radius: 3px;
    font-size: 11px;
    font-weight: 700;
    font-family: monospace;
  }}
  .comp-name {{ font-weight: 600; font-size: 13px; }}
  .comp-source {{ font-size: 11px; color: var(--muted); margin-left: auto; font-style: italic; }}

  .task-note {{
    padding: 7px 14px;
    font-size: 11px;
    border-top: 1px dashed var(--border);
  }}
  .task-note.safety {{ background: #fff3f3; color: #C00000; }}
  .task-note.tools  {{ background: #f0f4fb; color: var(--blue); }}

  /* ── Coverage matrix ──────────────────────────────────────────── */
  .not-found {{ color: #C00000; font-weight: 600; }}
  .found     {{ color: #375623; font-weight: 600; }}

  /* ── Print ────────────────────────────────────────────────────── */
  @media print {{
    .topbar, nav {{ display: none; }}
    main {{ padding: 10px; max-width: 100%; }}
    .card {{ break-inside: avoid; }}
  }}
</style>
</head>
<body>
"""

HTML_FOOT = """
<script>
// Highlight active nav link on scroll
const sections = document.querySelectorAll('[data-section]');
const navLinks = document.querySelectorAll('nav a');
window.addEventListener('scroll', () => {{
  let current = '';
  sections.forEach(s => {{
    if (window.scrollY >= s.offsetTop - 100) current = s.dataset.section;
  }});
  navLinks.forEach(a => {{
    a.classList.toggle('active', a.getAttribute('href') === '#' + current);
  }});
}}, {{ passive: true }});
</script>
</body></html>
"""


# ── Builder functions ─────────────────────────────────────────────────────────

def _meta_item(label: str, value: str) -> str:
    """One label/value box in the cover page's metadata grid."""
    return (f'<div class="meta-item">'
            f'<div class="meta-label">{label}</div>'
            f'<div class="meta-value">{value}</div>'
            f'</div>')


def _build_nav(intervals: list[str]) -> str:
    """Left-hand navigation: fixed section links plus one link per interval group.
    The #interval-<slug> anchors must match the ids made in _build_pm_tasks."""
    links = []
    links.append('<div class="nav-section">Sections</div>')
    links.append('<a href="#cover">Cover Page</a>')
    links.append('<a href="#components">Component Register</a>')
    links.append('<a href="#tasks">PM Tasks</a>')
    for intv in intervals:
        slug = re.sub(r"[^a-z0-9]", "-", intv.lower())
        links.append(f'<a href="#interval-{slug}" style="padding-left:32px;font-size:11px">{intv}</a>')
    links.append('<a href="#summary">Coverage Matrix</a>')
    links.append('<a href="#signoff">Sign-off</a>')
    return "<nav>" + "\n".join(links) + "</nav>"


def _build_cover(vessel_name: str, doc_number: str, prep_by: str,
                 n_components: int, n_tasks: int) -> str:
    """Cover card: draft warning, logo, document metadata and headline counts.
    The '—' stats (stat-sections / stat-intervals) are filled in by a small
    <script> that convert_to_html() appends at the end of the page."""
    cover_logo = _logo_img_tag(height=56, style="margin:0 auto 8px;max-width:220px;object-fit:contain;")
    return f"""
<div class="card" id="cover" data-section="cover">
  <div class="alert">
    ⚠&nbsp; This document was automatically generated by the Damen AMD AI Agent.
    All tasks must be reviewed and approved by a qualified marine engineer before execution.
  </div>
  <div style="text-align:center;padding:10px 0 20px">
    {cover_logo}
    <div style="font-size:14px;color:{ACCENT_BLUE};margin:4px 0 12px">Asset Management Division (AMD)</div>
    <div style="font-size:19px;font-weight:700;color:{DAMEN_BLUE};border-bottom:3px solid {ACCENT_BLUE};display:inline-block;padding-bottom:6px">
      PREVENTIVE MAINTENANCE JOB PLAN
    </div>
  </div>
  <div class="meta-grid">
    {_meta_item('Vessel Name', vessel_name)}
    {_meta_item('Document No.', doc_number)}
    {_meta_item('Date Prepared', date.today().strftime('%d %B %Y'))}
    {_meta_item('Prepared By', prep_by)}
    {_meta_item('Status', 'DRAFT — For Human Review')}
    {_meta_item('Classification', 'Damen Internal')}
  </div>
  <div class="stats-row">
    <div class="stat"><div class="stat-val">{n_components}</div><div class="stat-lbl">Components</div></div>
    <div class="stat"><div class="stat-val" id="stat-sections">—</div><div class="stat-lbl">PM Sections</div></div>
    <div class="stat"><div class="stat-val">{n_tasks}</div><div class="stat-lbl">Total Tasks</div></div>
    <div class="stat"><div class="stat-val" id="stat-intervals">—</div><div class="stat-lbl">Intervals</div></div>
  </div>
</div>
"""


def _build_component_register(components: list) -> str:
    """Section 1: table of every VesselComponent from the Excel register."""
    rows = ""
    for c in components:
        crit = c.criticality
        crit_html = f'<span style="{_crit_style(crit)}">{crit}</span>'
        rows += f"""<tr>
          <td><code style="background:#e6f1fb;padding:1px 6px;border-radius:3px">{c.tag_number}</code></td>
          <td><strong>{c.component_name}</strong></td>
          <td>{c.supplier}</td>
          <td>{c.system_type}</td>
          <td>{crit_html}</td>
          <td>{c.location}</td>
        </tr>"""
    return f"""
<div class="card" id="components" data-section="components">
  <div class="card-title"><span class="section-number">1</span> Vessel Component Register</div>
  <p style="margin-bottom:14px;color:var(--muted)">
    {len(components)} components covered by this job plan. PM tasks have been extracted from
    supplier manuals and consolidated per Damen AMD guidelines.
  </p>
  <table>
    <thead><tr>
      <th>Tag</th><th>Component Name</th><th>Supplier / Manufacturer</th>
      <th>System</th><th>Criticality</th><th>Location</th>
    </tr></thead>
    <tbody>{rows}</tbody>
  </table>
</div>
"""


def _build_pm_tasks(pm_sections: list, components: list) -> tuple[str, list[str]]:
    """Returns (HTML string, sorted interval list)."""
    crit_map = {c.tag_number: c.criticality for c in components}

    # Group by interval
    groups: dict[str, list] = {}
    for sec in pm_sections:
        groups.setdefault(sec.interval or "Unspecified", []).append(sec)

    sorted_intervals = sorted(groups.keys(), key=_interval_key)
    task_counter = [1]  # mutable int

    intervals_html = ""
    for intv in sorted_intervals:
        slug = re.sub(r"[^a-z0-9]", "-", intv.lower())
        sections_html = ""

        for sec in groups[intv]:
            crit      = crit_map.get(sec.component_tag, "")
            crit_html = (f'<span style="{_crit_style(crit)}">{crit}</span>' if crit else "")

            # Task rows
            task_rows = ""
            for task in sec.tasks:
                if not task.strip():
                    continue
                n = task_counter[0]
                task_rows += f"""<tr>
                  <td style="text-align:center;color:{DAMEN_BLUE};font-weight:600;white-space:nowrap">{n}</td>
                  <td>{task.lstrip('- ')}</td>
                  <td style="color:var(--muted);font-size:11px;white-space:nowrap">{sec.estimated_duration or '—'}</td>
                  <td class="signoff-cell"></td>
                </tr>"""
                task_counter[0] += 1

            safety_block = (
                f'<div class="task-note safety">⚠&nbsp; <strong>Safety:</strong> {sec.safety_notes}</div>'
                if sec.safety_notes else ""
            )
            tools_block = (
                f'<div class="task-note tools">🔧&nbsp; <strong>Tools / Materials:</strong> {sec.tools_required}</div>'
                if sec.tools_required else ""
            )

            sections_html += f"""
<div class="comp-block">
  <div class="comp-head">
    <span class="comp-tag">{sec.component_tag}</span>
    <span class="comp-name">{sec.component_name}</span>
    {crit_html}
    <span class="comp-source">{sec.source_manual} — {sec.section_title}</span>
  </div>
  <table>
    <thead><tr>
      <th style="width:40px">#</th>
      <th>Task Description</th>
      <th style="width:120px">Est. Duration</th>
      <th style="width:120px">Sign-off</th>
    </tr></thead>
    <tbody>{task_rows}</tbody>
  </table>
  {safety_block}
  {tools_block}
</div>"""

        interval_count = sum(len(s.tasks) for s in groups[intv])
        intervals_html += f"""
<div class="interval-group" id="interval-{slug}" data-section="interval-{slug}">
  <div class="interval-header">
    {intv.title()}
    <span class="interval-badge">{interval_count} task(s)</span>
  </div>
  {sections_html}
</div>"""

    html = f"""
<div class="card" id="tasks" data-section="tasks">
  <div class="card-title"><span class="section-number">2</span> Preventive Maintenance Tasks</div>
  <p style="margin-bottom:18px;color:var(--muted)">
    Tasks are grouped by maintenance interval. All tasks must be signed off in the vessel
    Planned Maintenance System (PMS) upon completion.
  </p>
  {intervals_html}
</div>
"""
    return html, sorted_intervals


def _build_summary(components: list, pm_sections: list) -> str:
    """Section 3: coverage matrix — for each component, how many intervals and
    tasks were found, highlighting components with NO maintenance extracted."""
    comp_intervals: dict[str, set] = {}
    comp_tasks:     dict[str, int] = {}
    comp_manuals:   dict[str, set] = {}
    for sec in pm_sections:
        comp_intervals.setdefault(sec.component_tag, set()).add(sec.interval)
        comp_tasks[sec.component_tag] = comp_tasks.get(sec.component_tag, 0) + len(sec.tasks)
        comp_manuals.setdefault(sec.component_tag, set()).add(sec.source_manual)

    rows = ""
    for idx, c in enumerate(components):
        ints    = comp_intervals.get(c.tag_number, set())
        tasks_n = comp_tasks.get(c.tag_number, 0)
        manuals = ", ".join(comp_manuals.get(c.tag_number, set())) or "N/A"
        found   = len(ints) > 0
        int_str = (
            f'<span class="found">{len(ints)} interval(s)</span>'
            if found else
            '<span class="not-found">NOT FOUND IN MANUALS</span>'
        )
        rows += f"""<tr>
          <td><code style="background:#e6f1fb;padding:1px 6px;border-radius:3px">{c.tag_number}</code></td>
          <td>{c.component_name}</td>
          <td>{c.supplier}</td>
          <td>{int_str}</td>
          <td style="text-align:center;font-weight:600">{tasks_n}</td>
          <td style="font-size:11px;color:var(--muted)">{manuals}</td>
        </tr>"""

    covered = sum(1 for c in components if comp_intervals.get(c.tag_number))
    return f"""
<div class="card" id="summary" data-section="summary">
  <div class="card-title"><span class="section-number">3</span> Coverage Matrix</div>
  <p style="margin-bottom:14px;color:var(--muted)">
    {covered}/{len(components)} components have PM tasks extracted from supplier manuals.
  </p>
  <table>
    <thead><tr>
      <th>Tag</th><th>Component</th><th>Supplier</th>
      <th>Intervals Found</th><th style="text-align:center">Tasks</th><th>Source Manual</th>
    </tr></thead>
    <tbody>{rows}</tbody>
  </table>
</div>
"""


def _build_signoff() -> str:
    """Section 4: blank approval table (preparer, reviewer, chief engineer, PMS entry)."""
    rows = ""
    roles = [
        ("Prepared By (AMD Agent)", "Automated — AI Generated", ""),
        ("Reviewed By (Marine Engineer)", "", ""),
        ("Approved By (Chief Engineer)", "", ""),
        ("PMS Entry Confirmed", "", ""),
    ]
    for i, (role, name, dt) in enumerate(roles):
        rows += f"""<tr>
          <td><strong>{role}</strong></td>
          <td>{name}</td>
          <td>{dt}</td>
          <td class="signoff-cell"></td>
        </tr>"""

    return f"""
<div class="card" id="signoff" data-section="signoff">
  <div class="card-title"><span class="section-number">4</span> Document Approval &amp; Sign-off</div>
  <p style="margin-bottom:14px;color:var(--muted)">
    This job plan must be reviewed and approved by the Chief Engineer and the AMD Maintenance
    Planner before tasks are entered into the vessel PMS.
  </p>
  <table>
    <thead><tr>
      <th>Role</th><th>Name</th><th>Date</th><th>Signature</th>
    </tr></thead>
    <tbody>{rows}</tbody>
  </table>
</div>
"""


# ── Public entrypoint ─────────────────────────────────────────────────────────

def convert_to_html(
    components: list,
    pm_sections: list,
    output_path: str,
    vessel_name: str = "[Vessel Name]",
    prepared_by: str = "AMD AI Agent",
    doc_number:  Optional[str] = None,
) -> str:
    """
    Generate a self-contained HTML review document from components and PM sections.

    Args:
        components:   VesselComponent list from step 1.
        pm_sections:  PMSection list from step 2.
        output_path:  Where to write the .html file.
        vessel_name:  Vessel name.
        prepared_by:  Preparer name.
        doc_number:   Document number; auto-generated if None.

    Returns:
        Absolute path to the generated .html file.
    """
    if doc_number is None:
        doc_number = f"AMD-JP-{date.today().strftime('%Y%m%d')}-001"

    logger.info(f"Generating HTML: {output_path}")

    total_tasks = sum(len(s.tasks) for s in pm_sections)
    n_intervals = len({s.interval for s in pm_sections})

    # Build sections
    tasks_html, sorted_intervals = _build_pm_tasks(pm_sections, components)

    # Recalculate total tasks after build (task_counter updates in-place there)
    real_total_tasks = sum(len(s.tasks) for s in pm_sections)

    nav_html    = _build_nav(sorted_intervals)
    cover_html  = _build_cover(vessel_name, doc_number, prepared_by,
                                len(components), real_total_tasks)
    comps_html  = _build_component_register(components)
    summary_html= _build_summary(components, pm_sections)
    signoff_html= _build_signoff()

    # Assemble full page
    logo_tag = _logo_img_tag(height=34, style="max-width:140px;object-fit:contain;")
    full_html = (
        HTML_HEAD.format(blue=DAMEN_BLUE, accent=ACCENT_BLUE)
        + f'<div class="topbar">'
        + f'  <div class="logo">{logo_tag}</div>'
        + f'  <div class="subtitle">Asset Management Division — Job Plan</div>'
        + f'  <div class="doc-meta">{doc_number}<br>{date.today().strftime("%d %b %Y")}</div>'
        + f'</div>'
        + f'<div class="layout">'
        + nav_html
        + f'<main>'
        + cover_html
        + comps_html
        + tasks_html
        + summary_html
        + signoff_html
        + "</main></div>"
        + HTML_FOOT.format()
    )

    # Inject stats into cover page via inline script
    stats_script = f"""<script>
      document.getElementById('stat-sections').textContent = '{len(pm_sections)}';
      document.getElementById('stat-intervals').textContent = '{n_intervals}';
    </script>"""
    full_html = full_html.replace("</body>", stats_script + "\n</body>")

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(full_html)

    size_kb = os.path.getsize(output_path) // 1024
    logger.info(f"  Saved: {output_path} ({size_kb} KB)")
    return os.path.abspath(output_path)
