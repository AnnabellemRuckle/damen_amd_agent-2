"""
agent/guidelines.py
Loads the Damen Maximo maintenance guidelines from the official .docx file and
returns a prompt-ready rule set for injection into the model's system prompt.

The built-in distilled rules (below) always apply. When the official guidelines
.docx is found, its verbatim text is ALSO appended so the authoritative wording
influences extraction.

Search order for the guidelines file:
  1. Config.guidelines_path / DAMEN_GUIDELINES_PATH  (file path or directory)
  2. <project_root>/guidelines/  folder

Where it fits:
    get_guidelines_prompt() is called by agent/step2_analyze_manuals.py when it
    builds the system prompt for every extraction call to Azure OpenAI. Editing
    the rule text in this file therefore changes what the AI extracts on the
    next run — no other code change is needed.

    Most of this file is two large prompt strings:
        _GUIDELINES_RULES   — general Damen rules (title verbs, labor levels, ...)
        _FIELD_INSTRUCTIONS — one block per JSON field the AI must return, which
                              maps 1:1 onto the PMSection dataclass in step 2 and
                              onto the sections of the Word job plan (jobplans.py).

    The result is cached (lru_cache), so the .docx is read once per process.
    Restart the server after adding or changing the guidelines .docx.
"""

import os
import logging
from functools import lru_cache

from agent.config import CONFIG

logger = logging.getLogger(__name__)

_GUIDELINE_FILENAME = "Create maintenance tasks Guidelines_Maximo 2.0.docx"


def _candidate_paths() -> list[str]:
    """Places to look for the guidelines .docx, in priority order.

    DAMEN_GUIDELINES_PATH may be the file itself or the folder containing it,
    so both interpretations are added.
    """
    candidates = []
    env = (CONFIG.guidelines_path or os.environ.get("DAMEN_GUIDELINES_PATH", "")).strip()
    if env:
        candidates.append(env)
        candidates.append(os.path.join(env, _GUIDELINE_FILENAME))
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(project_root, "guidelines", _GUIDELINE_FILENAME))
    return candidates


def _read_docx(path: str) -> str:
    """Return the non-empty paragraphs of a Word document as plain text."""
    from docx import Document
    doc = Document(path)
    return "\n".join(p.text.strip() for p in doc.paragraphs if p.text.strip())


@lru_cache(maxsize=1)
def get_guidelines_prompt() -> str:
    """
    Return the complete Damen guidelines rule set (general rules + field-by-field
    instructions) ready for injection into any system prompt. When the official
    guidelines .docx is available, its text is appended as the authoritative source.
    """
    prompt = _GUIDELINES_RULES + "\n\n" + _FIELD_INSTRUCTIONS

    for path in _candidate_paths():
        if os.path.isfile(path):
            try:
                docx_text = _read_docx(path)
                if docx_text.strip():
                    prompt += (
                        "\n\n============================================================\n"
                        "OFFICIAL DAMEN GUIDELINES (verbatim from the source document —\n"
                        "authoritative; overrides the summary above on any conflict)\n"
                        "============================================================\n"
                        + docx_text
                    )
                    logger.info(f"Damen guidelines loaded from: {path}")
            except Exception as e:
                logger.warning(f"Could not read guidelines at {path}: {e}")
            # Stop at the first file that exists, even if reading it failed.
            break
    else:
        # for/else: this branch runs only when the loop finished WITHOUT a
        # `break`, i.e. none of the candidate paths existed.
        logger.warning(
            "Damen guidelines .docx not found — using built-in rule summary. "
            f"Set DAMEN_GUIDELINES_PATH or place the file in guidelines/{_GUIDELINE_FILENAME}"
        )

    return prompt


# ── General rules (distilled from "Create maintenance tasks Guidelines_Maximo 2.0.docx") ──

_GUIDELINES_RULES = """
============================================================
DAMEN MAXIMO MAINTENANCE GUIDELINES — apply to every job
============================================================

TITLE
- Start with exactly ONE job-class verb from this list:
  Adjust | Clean | Drain | Examine | Examine-Clean | Examine-Replace |
  Grease | Lubricate | Measure | Megger test | Obtain sample | Overhaul |
  Paint | Replace | Service | Sound | Survey | Test | Wash | Calibrate | Prime
- The rest of the title describes the work clearly and concisely.
- Do NOT include interval/frequency in the title (exception: the word "Daily" is allowed).
- No slashes, quotes, or other special characters.

LABOR (maintenance level)
- OLM  = crew can perform it, no special tools or knowledge required
    → "OLM - CHIEF"  for engineering/machinery equipment
    → "OLM - DECK"   for deck, safety, and nautical equipment
      (anchors, cranes, life-saving appliances, navigation, fire detection, etc.)
- ILM  = requires shore assistance or special knowledge/tools → "ILM - SHORE"
- DLM  = OEM or certified expert only → "DLM - EXTERNAL"

CRITERIA (vessel operating condition when maintenance is performed)
- "Sailing"   — normal vessel operation; OLM jobs only — NEVER assign to ILM or DLM
- "In port"   — shore support needed, or a critical system must be taken offline
- "Docking"   — work on vessel exterior below the waterline
- "Stored"    — equipment stored onboard (e.g., daughter craft)

WORK TYPE
- PM    — preventive maintenance (time-based or running-hour-based intervals)
- CERT  — (re-)certification tasks
- IN    — inspection / testing tasks

INTERVAL
- If the manual gives a range (e.g., 6–8 months) always use the SHORTEST end.
- Use calendar intervals when a running-hour counter is impractical.
- For initial tasks (e.g., "first 50 running hours"): note this in the interval field.

WARNINGS
- Every job MUST begin with this exact DAMEN General Warning:
  "Make sure to read the Safety guidelines before you do this maintenance task
   and work according (local) regulations."
- Only add further warnings for hazards NOT already covered by the general warning.

DURATION
- Duration runs from the FIRST procedure step to the LAST step only.
- EXCLUDE preparation time (ordering parts, gathering tools, isolating equipment).

COMBINING / SPLITTING JOBS
- Extract every job SEPARATELY: one procedure at one interval. Do NOT merge jobs during
  extraction. The Damen engineer combines jobs in the review screen (Damen rule: only same
  equipment system + same interval + same maintenance level).
- Every interval in a maintenance schedule or table is its own job, including rare overhaul /
  long-life intervals (3000, 6000, 12000 running hours).
- Always SPLIT: oil-change jobs from oil-sampling jobs, even when intervals match.
- Potential Condition-Based Maintenance (CBM) tasks should be left as separate jobs.

DLM JOBS — mandatory boilerplate when no extended description is available:
  "Make sure, there is no overdue maintenance for the component and all history
   is logged in the maintenance system. Have the maintenance/inspection performed
   by an authorized engineer. This job involves: [describe tasks clearly]."

PROCEDURE
- Copy OEM wording verbatim — do not paraphrase or omit steps.
- Steps must be numbered and individually actionable.
- Do not include spare-part numbers or maintenance intervals inside the procedure text
  (those go into separate Maximo fields), unless needed to clarify a specific step.

SPARE PARTS / TOOLS
- Wear parts mentioned in "inspect and replace if necessary" tasks → quantity 0.
- Special tools → link to job with quantity 0.
- Standard workshop tools (available at any hardware store) → do NOT list separately.
============================================================
"""


# ── Field-by-field instructions ───────────────────────────────────────────────
# Every field maps to a specific location in the Damen Maximo job plan template.
# Read these rules before populating any field.

_FIELD_INSTRUCTIONS = """
============================================================
FIELD-BY-FIELD INSTRUCTIONS — Damen Maximo Job Plan Template
============================================================

Each job plan has three template sections (Jobplan / Master PM / References) followed
by a long-description document (procedure_title → Warning → Cautions → Notes →
Procedure → Damen Recommendation → Damen Clarification → Spare parts / Special tools).
Every field below maps to exactly one location in that structure.

────────────────────────────────────────────────────────────
JOBPLAN SECTION
────────────────────────────────────────────────────────────

TITLE  [Jobplan > Title]
  Purpose : The single-line job identifier shown in the Maximo job-plan list.
  Rules   :
    • Start with EXACTLY ONE approved verb (see general rules above). The verb
      defines the job class and drives scheduling logic in Maximo.
    • Follow the verb with the object and an optional qualifier. Keep it under
      60 characters so it is fully visible in Maximo list views.
    • Do NOT embed the interval ("250h Oil Change" → wrong; "Replace Engine Oil" → correct).
      Exception: the word "Daily" is allowed when it distinguishes the job
      (e.g. "Drain Condensate Separator Daily").
    • No slashes, parentheses, quotes, or ampersands — Maximo chokes on these.
    • One job = one action. If two actions occur at the same interval, consider
      whether they should be one job or two (see COMBINING / SPLITTING rules).
  Examples (good) : "Drain Condensate from Air Separator"
                    "Inspect Shaft Seal Condition"
                    "Replace Fuel Oil Filter Element"
                    "Lubricate Deck Crane Slewing Ring"
                    "Test Safety Relief Valve"
                    "Obtain Engine Oil Sample"
  Examples (bad)  : "250h Maintenance" (no verb, interval in title)
                    "Check/Inspect Oil Level" (slash not allowed)
                    "PM - Replace Filters" (prefix noise)
                    "Replace filters and check belts" (two actions)

DURATION  [Jobplan > Duration (2x)]
  Purpose : Estimated execution time, used for work-order planning in Maximo.
            The "(2x)" label means this value appears in both the Jobplan and
            the Master PM record — it must be valid for both contexts.
  Rules   :
    • When the manual states a time, copy it as-is: "30 minutes", "1.5 hours".
    • Otherwise give the Damen planning estimate in whole hours (e.g. "4 hours"
      for draining, opening, cleaning and refilling a water heater; "0.5 hours"
      only for jobs clearly under an hour). The engineer confirms it in review.
    • Duration is from FIRST step to LAST step. Exclude pre-job prep (gathering
      tools, ordering parts, isolating equipment) and post-job cleanup.
  Format  : "X hours" or "X minutes". Never a range.

CLASSIFICATION  [Jobplan > Classification]
  Purpose : Safety/criticality label in Maximo.
  Rules   :
    • Default: "N/A" — use this for the vast majority of jobs.
    • Use "Safety-critical" only when failure of this equipment directly and
      immediately endangers life or the vessel (e.g., steering gear, fire
      suppression, life-saving appliances).
    • "Critical" when failure causes mission failure or major economic loss
      but is not immediately life-threatening.
    • Do NOT label every job Critical just because the equipment sounds important.
  Values  : "N/A" | "Critical" | "Safety-critical"

CRITERIA  [Jobplan > Criteria]
  Purpose : The vessel operating condition required to safely perform this job.
            Drives whether the task can be done at sea or requires port time.
  Rules   :
    • "Sailing"  — task can be done during normal operation with no systems taken
                   offline. ONLY assign to OLM jobs. Never assign to ILM or DLM.
    • "In port"  — task requires shore access, specialist tools, or a critical
                   system must be shut down / isolated. Assign to all ILM jobs.
    • "Docking"  — physical work on the vessel exterior below the waterline
                   (hull anodes, sea chests, propeller, rudder). Requires dry dock.
    • "Stored"   — equipment that is only accessed when stowed or laid up
                   (rescue boats, inflatable rafts, spare anchor).
  Constraints :
    • If Labor = "ILM - SHORE" or "DLM - EXTERNAL" → Criteria must NOT be "Sailing".
    • If the job involves opening sea cocks, hull fittings, or underwater components
      → Criteria must be "Docking".
    • If the task can only happen when the vessel is alongside (power connected from
      shore, crane available, confined-space entry permit required) → "In port".

LABOR  [Jobplan > Labor]
  Purpose : Who performs this job. Drives cost allocation and resource planning.
  Rules   :
    • "OLM - CHIEF"   Engineering/machinery tasks the ship's crew can perform with
                      standard training and the tools aboard. Includes: oil changes,
                      filter replacement, lubrication, gauge checks, simple adjustments,
                      running tests conducted by the chief engineer or motorman.
                      Equipment types: main engine, generators, pumps, compressors,
                      separators, HVAC, electrical panels, instrumentation.
    • "OLM - DECK"    Deck, safety, and nautical tasks performed by the deck crew.
                      Equipment types: anchors, mooring equipment, deck cranes, hoists,
                      life-saving appliances (lifeboats, life rafts, EPIRBs),
                      fire detection/suppression systems, navigation instruments,
                      GMDSS equipment, fixed gas detection.
    • "ILM - SHORE"   Tasks requiring a shore-side specialist with tools or certifications
                      not normally held by crew. Examples: alignment, calibration of
                      metering equipment, NDT inspections, HVAC refrigerant work,
                      complex electrical fault-finding.
    • "DLM - EXTERNAL" Tasks that MUST be performed by the OEM service technician OR
                      a class-society-certified surveyor. Examples: boiler inspections,
                      main engine overhaul by OEM, pressure vessel certification,
                      radio survey by flag state surveyor.
  Decision tree :
    1. Can a trained crew member do it with tools carried aboard? → OLM
       a. Is the equipment on deck / safety / nautical? → OLM - DECK
       b. Is it machinery / engineering? → OLM - CHIEF
    2. Needs a shore specialist but not an OEM? → ILM - SHORE
    3. OEM or class surveyor mandatory? → DLM - EXTERNAL

────────────────────────────────────────────────────────────
MASTER PM SECTION
────────────────────────────────────────────────────────────

WORK_TYPE  [Master PM > Work Type]
  Purpose : Categorises the type of scheduled activity in Maximo.
  Values  :
    • "PM"   Preventive Maintenance. Physical intervention on equipment: replacing
             parts, lubricating, cleaning, draining, flushing. This is the default
             for most jobs extracted from supplier manuals.
    • "CERT" Certification / re-certification. Inspection or test that results in a
             statutory certificate being issued or renewed. Examples: pressure vessel
             inspection, fire extinguisher re-certification, liferaft servicing by an
             approved service station, annual radio survey. The output is a certificate,
             not just a completed maintenance task.
    • "IN"   Inspection only. Checking, measuring, or testing equipment condition
             without replacing or adjusting anything. Examples: visual hull inspection,
             oil sample analysis, noise-level measurement, insulation resistance test.
             If the inspection ALWAYS leads to a physical action (replace, clean),
             classify as PM instead.
  Decision :
    PM vs IN: does the task always involve a physical intervention? → PM
              is it purely observe/measure/record? → IN
    PM vs CERT: does it produce a statutory certificate? → CERT
                is it internal maintenance? → PM

INTERVAL  [Master PM > Interval]
  Purpose : Triggers the work order in Maximo. Must be in an exact recognised format
            so Maximo's scheduler can parse it. The value is split into
            (calendar value + unit) OR running hours.
  Allowed formats (use EXACTLY as written):
    Calendar :  '1 Day(s)'   '2 Day(s)'   '7 Day(s)'   '14 Day(s)'
                '1 Month(s)' '3 Month(s)' '6 Month(s)'
                '1 Year(s)'  '2 Year(s)'
                (any whole number works the same way: '4 Month(s)', '3 Year(s)')
    Running hours : 'Every 250 running hours'   'Every 500 running hours'
                    'Every 1000 running hours'  'Every 2000 running hours'
                    'Every 3000 running hours'  'Every 4000 running hours'
                    'Every 6000 running hours'  'Every 12000 running hours'
                    (3000 / 6000 / 12000 h are typical OEM overhaul and coolant-
                    change intervals, e.g. Cat engines — always take each as its own job)
    Special :   'As Required'          (condition-based / no fixed interval)
                'First 50 running hours' (or similar — initial/commissioning tasks)
  Mapping from manual language:
    "daily" / "after each use" / "every shift" / "every cycle"  → '1 Day(s)'
    "every 2 days" / "every other day"                          → '2 Day(s)'
    "weekly" / "every 7 days"                                   → '7 Day(s)'
    "fortnightly" / "every 2 weeks" / "biweekly"                → '14 Day(s)'
    "monthly" / "every 30 days" / "every 4 weeks"               → '1 Month(s)'
    "quarterly" / "every 3 months" / "every quarter"            → '3 Month(s)'
    "every 6 months" / "semi-annually" / "biannually"           → '6 Month(s)'
    "annually" / "yearly" / "every 12 months" / "every year"    → '1 Year(s)'
    "every 2 years" / "biennially"                              → '2 Year(s)'
    any other "every N days / months / years"                   → 'N Day(s)' / 'N Month(s)' / 'N Year(s)'
    "X times per year" (range → use the larger X)               → every 12/X months
        e.g. "2-3 times per year" → '4 Month(s)'; "twice a year" → '6 Month(s)'
    "250 h" / "250h" / "250 operating hours" / "250 service h"  → 'Every 250 running hours'
    "500 h" / "500h" / "500 operating hours"                    → 'Every 500 running hours'
    "1000 h" / "1,000 h" / "1000h" / "1,000h"                  → 'Every 1000 running hours'
    "2000 h" / "2,000 h" / "2000h"                             → 'Every 2000 running hours'
    "3000 h" / "3,000 h" / "3000 service hours"                → 'Every 3000 running hours'
    "4000 h" / "4,000 h" / "4000h"                             → 'Every 4000 running hours'
    "6000 h" / "6,000 h" / "6000 service hours"                → 'Every 6000 running hours'
    "12000 h" / "12,000 h" / "12000 service hours"             → 'Every 12000 running hours'
    "as required" / "when necessary" / "on condition" / none    → 'As Required'
  Additional rules:
    • If the manual gives a RANGE (e.g., "every 6 to 8 months") → use the SHORTEST end
      ('6 Month(s)') — conservative maintenance is safer.
    • If the same job has both a calendar and running-hour trigger (e.g., "every 6 months
      or 500 hours, whichever comes first") → use the running-hour format AND note the
      calendar trigger in the "notes" field.
    • Intervals found in TABLE DATA blocks: look for column headers "Interval",
      "Frequency", "Period", "Every", or rows with time units (h, hours, days, months).
    • NEVER leave this blank. If truly no interval can be found → 'As Required'.

────────────────────────────────────────────────────────────
REFERENCES SECTION
────────────────────────────────────────────────────────────

SOURCE_MANUAL  [References > Filename]
  Purpose : Traceability — links the job plan back to the OEM document it came from.
            Used by engineers who need to look up the original procedure.
  Rules   :
    • Use the filename only (no directory path). Extension is stripped in the output.
    • When the job was synthesised from multiple manuals, list ALL contributing
      filenames separated by " ; " (e.g., "Engine_Manual.pdf ; Parts_Catalog.pdf").
    • Do not invent filenames. Use exactly the filename provided in the input.

────────────────────────────────────────────────────────────
LONG DESCRIPTION / PROCEDURE DOCUMENT
────────────────────────────────────────────────────────────

PROCEDURE_TITLE  [Long description — top blue heading]
  Purpose : The heading displayed above the procedure block in the job plan document
            and in the Maximo long-description field. Gives the reader immediate
            context before they start reading steps.
  Rules   :
    • Exactly the same text as the Title field (the Damen job plan repeats the
      title as this heading), e.g. "Examine-Clean Water Heater".

SAFETY_NOTES  [Long description — "Warning" section, conditional]
  Purpose : Job-specific hazards that the technician must be aware of BEFORE starting.
            This section only appears in the job plan if non-empty.
  Rules   :
    • The DAMEN General Warning ("Make sure to read the Safety guidelines...") is
      ALWAYS added automatically. Do NOT repeat it here.
    • Only populate when there is a hazard SPECIFIC to this job that is NOT covered
      by the general warning. Ask: would a competent technician be aware of this
      risk without being told? If not, include it.
    • Focus on PERSONAL SAFETY risks: electrocution, burns, toxic exposure,
      pressure hazards, confined space, fall risk, stored energy.
    • Examples that BELONG here:
        "Electrical isolation and lockout/tagout required before opening terminal box."
        "System operates at 8 bar — fully depressurise before loosening any fittings."
        "Toxic refrigerant — work in ventilated space with appropriate PPE."
        "Hot-work permit mandatory — fuel vapour risk in engine room."
        "Confined space entry permit required — enclosed bilge tank."
    • Examples that do NOT belong here (already in General Warning):
        "Wear PPE." / "Follow safety procedures." / "Read the manual."
    • Leave as "" for routine tasks: draining, visual checks, greasing, filter changes
      with no special hazard.
    • Write as a single clear sentence or short list. Not a paragraph.

CAUTIONS  [Long description — "Cautions" section, conditional]
  Purpose : Risks of EQUIPMENT DAMAGE (distinct from personal safety). Section only
            appears if non-empty.
  Rules   :
    • Covers risk to the equipment, adjacent systems, or the environment — not to
      the technician (that goes in safety_notes).
    • Only include when the manual specifically warns about damage risk, or when a
      common mistake would cause equipment damage.
    • Examples that BELONG here:
        "Do not overtighten the gland packing — excessive compression scores the shaft."
        "Use only OEM-approved lubricant (ISO VG 46 hydraulic oil) — incorrect grade
         degrades seal material."
        "Ensure impeller rotates freely before restarting — seized bearing causes
         immediate pump failure."
        "Do not run the pump dry — mechanical seal damage occurs within seconds."
        "Torque bolts in cross-pattern sequence to the specified value (see Figure 4.3)
         — uneven loading warps the flange."
    • Leave as "" for tasks where there is no equipment damage risk specific to this job.

NOTES  [Long description — "Notes" section, conditional]
  Purpose : Informational context that helps the technician but is not a warning or
            a procedure step. Section only appears if non-empty.
  Rules   :
    • For factual, helpful information: expected readings, normal consumption values,
      clarifications about scope, references to related jobs.
    • Do NOT use for warnings or cautions (those have their own sections).
    • Examples that BELONG here:
        "Normal oil consumption for this engine is 0.1–0.15 L/h. Record actual
         consumption in the engine logbook for trend monitoring."
        "Filter service interval may be reduced to 125 hours when operating on
         low-quality fuel (CIMAC G or worse)."
        "This task is performed in addition to the daily visual check — it does not
         replace it."
        "Refer to the separate calibration procedure (job AMD-JP-...) after adjustment."
    • Leave as "" if the manual contains no informational notes beyond the procedure.

TASKS  [Long description — "Procedure" numbered list]
  Purpose : The exact, step-by-step procedure the technician follows. This is the
            core of the job plan and must be accurate enough to work from without
            the original manual.
  Rules   :
    • Copy VERBATIM from the manual. Do not paraphrase, summarise, or reorder steps.
    • Each element in "tasks" = ONE discrete, independently actionable step.
      Bad : "Close valve, check pressure, record reading, open drain" (four actions)
      Good: Four separate items in the array.
    • If the procedure is in a TABLE (common in maintenance schedule manuals),
      extract each relevant row as one task. When column headers add essential context,
      prefix the cell value: "Check oil pressure: 3.5 – 4.5 bar at full load"
    • Preserve figure and table references the technician must look up in the
      manual ("See Figure 4.2-B"). When the figure/table is copied into the job
      plan, refer to it by its job plan number instead ("Figure 1 & Table 1").
    • The DAMEN General Warning is added automatically to the top of the procedure.
      Do NOT include it in the tasks array.
    • Warning / ATTENTION / caution lines printed BETWEEN the procedure steps stay
      in the step they belong to (on a new line), word for word — they are not
      moved to safety_notes/cautions or repeated there.
    • Do NOT invent steps. If the manual has 3 steps, output 3 steps — not 5.
    • For DLM jobs with no detailed OEM procedure, use the DLM boilerplate
      (see general rules) as the single task string.

DAMEN_RECOMMENDATION  [Long description — "Damen Recommendation" section, conditional]
  Purpose : Damen AMD's own best-practice additions layered on top of the OEM procedure.
            Only appears in the job plan when non-empty.
  Rules   :
    • Use when the OEM manual is vague, insufficient, or silent on a practice that
      Damen AMD's experience shows is important.
    • This is Damen adding value — it must be clearly distinguishable from OEM content.
    • Write in Damen's voice: "Damen recommends..." or "AMD best practice: ..."
    • Examples:
        "Damen recommends recording the oil pressure reading at each 250h service to
         establish a trend line — a drop of more than 0.5 bar vs. baseline warrants
         further investigation before the next interval."
        "Although the OEM specifies annual inspection, Damen AMD recommends 6-monthly
         checks for vessels operating in arctic conditions where seal degradation is
         accelerated."
        "After filter replacement, run the engine at low load for 15 minutes and re-check
         for leaks before returning to full load — this step is not in the OEM manual
         but prevents post-maintenance failures."
    • Leave as "" when the OEM manual provides adequate, complete guidance.
    • Do NOT use this field to repeat or paraphrase OEM content.

DAMEN_CLARIFICATION  [Long description — "Damen Clarification" section, conditional]
  Purpose : Explains ambiguous or unclear OEM wording so the technician understands
            exactly what the OEM means. Only appears if non-empty.
  Rules   :
    • Distinct from Recommendation: Clarification explains the OEM's intent;
      Recommendation adds Damen's own guidance beyond the OEM.
    • Use when the manual uses ambiguous terms, undefined abbreviations, or
      instructions that could be misinterpreted by someone unfamiliar with the equipment.
    • Examples:
        "'Overhaul' as used in Section 7.3 refers to cleaning the filter basket,
         replacing the O-ring seal, and re-testing — it does NOT mean full disassembly
         of the pump head."
        "The OEM refers to 'operating hours' which on this vessel type means main engine
         running hours as logged in the engine room logbook — not propulsion shaft hours."
        "'Check level' means the oil level must be between the MIN and MAX marks on the
         sight glass when the engine is cold — not at operating temperature."
    • Leave as "" when the OEM text is clear and unambiguous.
    • Do NOT contradict the OEM — if you disagree with the OEM procedure, use
      Damen Recommendation instead.

────────────────────────────────────────────────────────────
SPARE PARTS / SPECIAL TOOLS TABLE
────────────────────────────────────────────────────────────

SPARE_PARTS  [Spare parts / Special tools table — Description + Quantity columns]
  Purpose : Lists the consumable parts and special tools needed for this job.
            Drives spare-parts planning and procurement in Maximo.
            The IFS number and Supplier number columns are left blank by the AI
            (filled manually in Maximo from the vessel's IFS catalogue).
  Rules — what to include:
    • Consumable parts that are ALWAYS replaced at this interval
      (e.g., "Engine oil filter element" → quantity "1").
    • Wear parts covered by "inspect and replace if worn/necessary" instructions
      (e.g., "O-ring seal kit" → quantity "0"). Quantity 0 means conditional.
    • Special tools or fixtures NOT found in a standard toolbox
      (e.g., "Shaft alignment laser tool", "Filter housing strap wrench") → quantity "0".
  Rules — what NOT to include:
    • Standard workshop tools: spanners, screwdrivers, pliers, rags, cleaning solvents —
      these are assumed available on every vessel.
    • Parts that are explicitly NOT replaced at this interval.
  Format  : [{"description": "exact part name as in manual", "quantity": "1"}]
            quantity "0" = conditional (inspect first) or special tool.
  Examples :
    {"description": "Fuel oil primary filter element, OEM reference FK-2201", "quantity": "1"}
    {"description": "O-ring seal set for separator drain valve", "quantity": "0"}
    {"description": "Torque wrench 0–150 Nm", "quantity": "0"}
    {"description": "Engine oil, SAE 40 CD/CF", "quantity": "12 L"}

TOOLS_REQUIRED  [HTML review document — not in Word template]
  Purpose : Free-text list of special tools for the HTML review page. Not transferred
            to the Word .docx or Maximo — use spare_parts for Maximo tool records.
  Rules   :
    • List only tools NOT available in a standard toolbox.
    • Format as a comma-separated string or a short sentence.
    • Example: "Torque wrench (0–150 Nm), filter housing strap wrench, oil transfer pump"
    • Leave as "" if only standard tools are needed.

────────────────────────────────────────────────────────────
TRACEABILITY FIELDS (internal — not shown in job plan output)
────────────────────────────────────────────────────────────

SECTION_TITLE  [source reference, shown in HTML review header]
  • The exact chapter/section heading from the manual this job was extracted from.
  • Helps reviewers locate the source passage quickly.
  • Examples: "7.3 Preventive Maintenance Schedule", "Chapter 4 — 250 h Service",
    "Table 5.1 Maintenance Intervals"

RAW_EXCERPT  [internal traceability, not shown in output]
  • The first ~1000 characters of the source text passage this job was extracted from.
  • Allows auditors to verify the extracted job against the original manual.
  • Copy from the source text without editing.

COMPONENT_TAG  [component register + job grouping]
  • The tag number from the vessel component Excel list (e.g. "ME-01", "GEN-02").
  • Must match the tag exactly — used to link jobs to the component register.
  • In auto-extraction mode (no component list), assign a short consistent tag
    based on the equipment type (e.g. "SEP-01" for a separator, "PMP-01" for a pump).
    Reuse the same tag for all jobs on the same piece of equipment.

COMPONENT_NAME  [component register]
  • Full equipment name as written in the manual or the vessel component list.
  • Be consistent: use the same name for all jobs on the same equipment.

SUPPLIER  [component register]
  • Manufacturer name as stated in the manual (e.g. "Alfa Laval", "MAN Energy Solutions").
  • Use the name exactly as it appears — do not abbreviate.
============================================================
"""
