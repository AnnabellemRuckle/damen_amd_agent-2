"""
Damen AMD — AI Maintenance Agent package.

Turns supplier equipment manuals into Damen Maximo preventive-maintenance job
plans. This module re-exports the stable public API so callers can simply do:

    from agent import extract_pm_sections_auto, bundle_job_plans, Config, USAGE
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
