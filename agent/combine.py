"""
agent/combine.py — merge several reviewed jobs into ONE Maximo job plan.

Used by the review screen's "Combine jobs" feature (server.py):
  - suggest_title()      — a guideline-compliant title for the combined job
  - combine_sections()   — the merged PMSection that jobplans.py renders

WHICH jobs to combine is the maintenance engineer's decision, so nothing here
judges a combination. What this module does is keep the result a valid Damen
Maximo job plan:
  - one interval (Maximo schedules a job plan on exactly one) — the engineer
    picks it when the jobs differ;
  - a title starting with ONE approved job-class verb; the combined classes
    "Examine-Clean" and "Examine-Replace" exist for exactly this case;
  - every step, warning, caution, note, tool and spare part is kept.
"""

import copy
import re

from agent.step2_analyze_manuals import SUB_STEP_RE, PMSection, main_step_indices

# Approved job-class verbs (guidelines TITLE rule). Longest first so
# "Examine-Clean" is matched before "Examine".
_JOB_CLASSES = sorted([
    "Adjust", "Clean", "Drain", "Examine", "Examine-Clean", "Examine-Replace",
    "Grease", "Lubricate", "Measure", "Megger test", "Obtain sample", "Overhaul",
    "Paint", "Replace", "Service", "Sound", "Survey", "Test", "Wash",
    "Calibrate", "Prime",
], key=len, reverse=True)

# Maintenance level and operating condition, least to most demanding. A
# combined job needs whatever its most demanding part needs.
_LABOR_RANK = {"OLM - CHIEF": 1, "OLM - DECK": 1, "ILM - SHORE": 2, "DLM - EXTERNAL": 3}
_CRITERIA_RANK = {"Sailing": 1, "In port": 2, "Docking": 3}

_TITLE_MAX = 60                     # guidelines: keep the title under 60 characters
_FORBIDDEN_TITLE_CHARS = re.compile(r"[/\\()\"'&]")   # Maximo chokes on these


def _norm(text: str) -> str:
    """Lower-case, whitespace-collapsed text for duplicate detection."""
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _distinct(values) -> list[str]:
    """Non-empty values in first-seen order, duplicates (by _norm) removed."""
    seen, out = set(), []
    for v in values:
        v = (v or "").strip()
        if v and _norm(v) not in seen:
            seen.add(_norm(v))
            out.append(v)
    return out


def _title_of(sec: PMSection) -> str:
    return (sec.title or sec.section_title or "").strip()


def split_title(title: str) -> tuple[str, str]:
    """('Examine-Clean', 'Air Filter') from 'Examine-Clean Air Filter'.

    Returns ('', title) when the title does not start with an approved verb.
    """
    t = (title or "").strip()
    for verb in _JOB_CLASSES:
        if t.lower().startswith(verb.lower()) and (len(t) == len(verb) or t[len(verb)] in " -:"):
            return verb, t[len(verb):].strip(" -:")
    return "", t


def combined_job_class(verbs: list[str]) -> str:
    """The single approved job class covering all of `verbs`, or '' if none does.

    Examine + Clean → Examine-Clean; Examine + Replace → Examine-Replace;
    identical verbs → that verb. Replace is the stronger action, so
    Examine + Clean + Replace → Examine-Replace.
    """
    parts: set[str] = set()
    for v in verbs:
        if not v:
            return ""
        parts |= set(v.split("-")) if v.startswith("Examine-") else {v}
    if len(parts) == 1:
        return next(iter(parts))
    if parts <= {"Examine", "Clean"}:
        return "Examine-Clean"
    if parts <= {"Examine", "Clean", "Replace"} and "Examine" in parts:
        return "Examine-Replace"
    return ""


def suggest_title(sections: list[PMSection]) -> str:
    """A guideline-compliant title for the combined job (the engineer can edit it)."""
    verbs, objects = [], []
    for sec in sections:
        verb, obj = split_title(_title_of(sec))
        verbs.append(verb)
        objects.append(obj)
    verb = combined_job_class(verbs) or next((v for v in verbs if v), "")
    objs = _distinct(objects)
    title = f"{verb} {' and '.join(objs)}".strip()
    if len(title) > _TITLE_MAX or not objs:
        title = f"{verb} {sections[0].component_name}".strip()
    return _FORBIDDEN_TITLE_CHARS.sub(" ", re.sub(r"\s+", " ", title)).strip()


def interval_options(sections: list[PMSection]) -> list[str]:
    """The distinct intervals of the jobs, for the engineer to pick one from."""
    return _distinct(s.interval for s in sections)


def _strictest(values: list[str], rank: dict) -> str:
    """The highest-ranked value, or the first non-empty one if none are ranked."""
    vals = _distinct(values)
    ranked = [v for v in vals if v in rank]
    if ranked:
        return max(ranked, key=lambda v: rank[v])
    return vals[0] if vals else ""


def combine_sections(sections: list[PMSection], title: str = "",
                     procedure_title: str = "", interval: str = "") -> PMSection:
    """Merge `sections` (already edited by the reviewer) into one job.

    Starts from a copy of the first job so every attribute is carried over,
    then merges the rest in order. Steps that appear in more than one job
    (e.g. "Stop the engine") are kept once. `interval` is the engineer's
    choice when the jobs' intervals differ; blank keeps the first job's.
    """
    first = sections[0]
    merged = copy.deepcopy(first)
    if interval.strip():
        merged.interval = interval.strip()

    # ── Procedure: steps in order, duplicates dropped, step types kept parallel ──
    tasks, types, seen = [], [], {}
    positions: list[list[int]] = []          # per job: old step index → merged index
    for sec in sections:
        sec_types = list(getattr(sec, "step_types", []) or [])
        pos = []
        for k, step in enumerate(sec.tasks):
            key = _norm(step)
            if not key:                       # blank line: belongs to the previous step
                pos.append(max(len(tasks) - 1, 0))
                continue
            # Sub-steps ("a. …") are only meaningful under their own main
            # step, so they are never dropped as duplicates of another job's.
            if key in seen and not SUB_STEP_RE.match(step):
                pos.append(seen[key])
                continue
            pos.append(len(tasks))
            if not SUB_STEP_RE.match(step):
                seen[key] = len(tasks)
            tasks.append(step)
            types.append(sec_types[k] if k < len(sec_types) else "PROCEDURE_STEP")
        positions.append(pos)
    merged.tasks = tasks
    merged.step_types = types

    # Tables and drawings follow their step: "after main step N" of a job is
    # renumbered to that step's main-step number in the combined procedure.
    merged_main = main_step_indices(tasks)

    def _renumber(sec_i: int, after_step: int) -> int:
        old_main = main_step_indices(sections[sec_i].tasks)
        if not 1 <= after_step <= len(old_main):
            return 0
        new_idx = positions[sec_i][old_main[after_step - 1]]
        return merged_main.index(new_idx) + 1 if new_idx in merged_main else 0

    merged.tables = [dict(t, after_step=_renumber(i, t.get("after_step", 0)))
                     for i, s in enumerate(sections) for t in (getattr(s, "tables", []) or [])]

    # ── Identity ──
    merged.title = title.strip() or suggest_title(sections)
    merged.procedure_title = procedure_title.strip() or merged.title
    merged.section_title = "; ".join(_distinct(s.section_title for s in sections))
    merged.source_manual = ", ".join(_distinct(s.source_manual for s in sections))
    merged.supplier = next((s.supplier for s in sections if s.supplier), "")

    # ── Scheduling: one interval; the most demanding level and condition ──
    merged.labor = _strictest([s.labor for s in sections], _LABOR_RANK)
    merged.criteria = _strictest([s.criteria for s in sections], _CRITERIA_RANK)
    # Guidelines: "Sailing" is for OLM jobs only — never ILM or DLM.
    if merged.criteria == "Sailing" and _LABOR_RANK.get(merged.labor, 0) >= 2:
        merged.criteria = "In port"
    merged.phase_1_interval = next(
        (s.phase_1_interval for s in sections if getattr(s, "phase_1_interval", "")), "")
    merged.interval_conjunction = next(
        (s.interval_conjunction for s in sections if getattr(s, "interval_conjunction", "")), "")

    # ── Free text: every distinct warning / caution / note is kept ──
    for name in ("safety_notes", "cautions", "notes",
                 "damen_recommendation", "damen_clarification"):
        setattr(merged, name, "\n".join(_distinct(getattr(s, name, "") for s in sections)))
    merged.tools_required = "; ".join(_distinct(s.tools_required for s in sections))

    # Duration: guidelines say only fill it when the manual states it. Durations
    # of separate jobs cannot simply be added up, so a single shared value is
    # kept and anything else is handed to the engineer in the notes.
    durations = _distinct(s.estimated_duration for s in sections)
    if len(durations) == 1 and all(s.estimated_duration for s in sections):
        merged.estimated_duration = durations[0]
    else:
        merged.estimated_duration = ""
        if durations:
            per_job = "; ".join(f"{_title_of(s)}: {s.estimated_duration}"
                                for s in sections if s.estimated_duration)
            merged.notes = "\n".join(_distinct(
                [merged.notes, f"Durations of the combined jobs: {per_job}"]))

    parts, seen_parts = [], set()
    for sec in sections:
        for p in getattr(sec, "spare_parts", []) or []:
            key = _norm(p.get("description", ""))
            if key and key not in seen_parts:
                seen_parts.add(key)
                parts.append(dict(p))
    merged.spare_parts = parts

    # ── Traceability back into the manual ──
    merged.source_pages = ", ".join(_distinct(
        getattr(s, "source_pages", "") for s in sections))
    merged.field_pages, merged.field_excerpts = {}, {}
    for sec in sections:
        for k, v in (getattr(sec, "field_pages", {}) or {}).items():
            merged.field_pages.setdefault(k, v)
        for k, v in (getattr(sec, "field_excerpts", {}) or {}).items():
            merged.field_excerpts.setdefault(k, v)
    merged.raw_excerpt = "\n\n".join(_distinct(s.raw_excerpt for s in sections))
    merged.figure_b64 = [
        (dict(f, after_step=_renumber(i, f.get("after_step", 0))) if "caption" in f else f)
        for i, s in enumerate(sections) for f in (getattr(s, "figure_b64", []) or [])]

    # ── Quality signals: the combined job is only as sure as its weakest part ──
    merged.confidence = min(float(getattr(s, "confidence", 0.0) or 0.0) for s in sections)
    merged.confidence_reason = "Combined job — lowest confidence of its parts"
    grounding = [getattr(s, "grounding_verified", None) for s in sections]
    merged.grounding_verified = (False if False in grounding
                                 else True if all(g is True for g in grounding) else None)
    merged.judge_flags = _distinct(f for s in sections
                                   for f in (getattr(s, "judge_flags", []) or []))
    merged.requires_isolation = any(getattr(s, "requires_isolation", False) for s in sections)
    merged.isolation_type = next(
        (s.isolation_type for s in sections if getattr(s, "isolation_type", "")), "")

    # Not a dataclass field: lets the UI and logs show what was merged.
    merged.combined_from = [_title_of(s) for s in sections]
    return merged
