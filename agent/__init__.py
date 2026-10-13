"""
Damen AMD — AI Maintenance Agent package.

Turns supplier equipment manuals into Damen Maximo preventive-maintenance job
plans. This module re-exports the stable public API so callers can simply do:

    from agent import extract_pm_sections_auto, bundle_job_plans, Config, USAGE

How the package fits together (pipeline order):

    config.py                 ← reads .env / environment into one CONFIG object
    step1_parse_excel.py      ← (optional) vessel component register → VesselComponent[]
    step2_analyze_manuals.py  ← PDF/TXT manuals → text → Azure OpenAI → PMSection[]
        ├── guidelines.py         Damen rules injected into the AI system prompt
        ├── table_extract.py      optional Docling table reconstruction
        ├── flowchart_extract.py  vector-drawn flowcharts → numbered steps
        └── feedback_patch.py     reviewer corrections fed back into prompts
    jobplans.py               ← PMSection[] → per-job Word .docx + Maximo HTML + ZIP
        └── step3_generate_jobplan.py  LEGACY; only its _set_cell_bg helper is still used
    step4_convert_html.py     ← LEGACY single-file HTML review document (not called
                                by server.py or run_agent.py any more)

The two entry points that drive this pipeline live outside the package:
    server.py     — FastAPI web app (the main way users run the agent)
    run_agent.py  — command-line batch runner
"""

from agent.config import Config, CONFIG
from agent.step2_analyze_manuals import (
    PMSection,
    ManualText,
    UsageTracker,
    USAGE,
    CostLimitExceeded,
    set_cost_budget,
    extract_pm_sections,
    extract_pm_sections_auto,
    extract_manual_text,
)
from agent.jobplans import (
    bundle_job_plans,
    bundle_docx_only,
    finalize_html,
    generate_job_plan_doc,
)
from agent.guidelines import get_guidelines_prompt

__all__ = [
    "Config",
    "CONFIG",
    "PMSection",
    "ManualText",
    "UsageTracker",
    "USAGE",
    "CostLimitExceeded",
    "set_cost_budget",
    "extract_pm_sections",
    "extract_pm_sections_auto",
    "extract_manual_text",
    "bundle_job_plans",
    "bundle_docx_only",
    "finalize_html",
    "generate_job_plan_doc",
    "get_guidelines_prompt",
]

__version__ = "0.2.0"
