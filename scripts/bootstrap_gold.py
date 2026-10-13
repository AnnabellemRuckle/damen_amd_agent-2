"""
scripts/bootstrap_gold.py
LLM-ensemble gold label bootstrapper (Feature 6).

Runs 3 independent extraction passes (different temperature / model variants)
on one or more PDF manuals and uses majority-vote to auto-accept records where
all passes agree. Disagreements are routed to a human review queue.

HOW TO RUN
----------
  python scripts/bootstrap_gold.py input/manuals/Grundfos_NB_Series_Maintenance_Manual.pdf

  Outputs:
    tests/gold/<stem>.auto_gold.json      — auto-accepted records (all 3 passes agree)
    tests/gold/<stem>.review_queue.json   — records needing human review

  After human review of review_queue.json, move verified records into
  tests/gold/<stem>.gold.json for inclusion in the evaluation benchmark.

REQUIREMENTS
  AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT env vars must be set.

  The script does not add the project root to sys.path, so the plain command
  above fails with "No module named 'agent'". Run it from the project root
  with PYTHONPATH set (PowerShell):
      $env:PYTHONPATH = "."; python scripts/bootstrap_gold.py <manual.pdf>

WHERE IT FITS
  Builds "gold" (known-correct) answer files in tests/gold/ that the accuracy
  tests (tests/test_gold_evaluation.py, tests/test_accuracy_benchmark.py,
  tests/test_pipeline_accuracy_objective.py) compare live extraction
  against. It reuses step 2's prompt-building helpers but calls the API
  directly (no cache, no cost guardrail).

COST ESTIMATE
  ~3 extraction calls per PDF (~$0.006–0.015 per manual depending on length).
"""

import os
import sys
import json
import difflib
import logging

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

GOLD_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tests", "gold")
os.makedirs(GOLD_DIR, exist_ok=True)

# How "the same value" is judged per field when comparing passes: interval must
# match exactly; component names and titles only need to be similar enough.
FIELD_COMPARATORS = {
    "interval":  lambda a, b: a.strip().lower() == b.strip().lower(),
    "component": lambda a, b: (
        difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.75
    ),
    "title":     lambda a, b: (
        difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.60
    ),
}

# The three independent passes. Only temperature differs; a reasoning
# deployment that rejects `temperature` will make these calls fail.
EXTRACTION_CONFIGS = [
    {"temperature": 0.0, "label": "pass-deterministic"},
    {"temperature": 0.3, "label": "pass-creative"},
    {"temperature": 0.1, "label": "pass-balanced"},
]


def _extract_pass(manual_path: str, config: dict) -> list[dict]:
    """Run one extraction pass and return raw job dicts."""
    from agent.step2_analyze_manuals import (
        extract_manual_text,
        _smart_select_text,
        _tag_numbered_lists,
        _annotate_section_hierarchy,
        _build_appendix_index,
        _resolve_cross_references,
        _extract_keyterms,
        _parse_claude_response,
        _make_client,
        _get_system_prompt_auto,
        AZURE_DEPLOYMENT,
    )
    from agent.guidelines import get_guidelines_prompt

    key = os.environ.get("AZURE_OPENAI_API_KEY", "")
    endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "")
    deploy = os.environ.get("AZURE_OPENAI_DEPLOYMENT", AZURE_DEPLOYMENT)

    if not key or not endpoint:
        raise EnvironmentError(
            "AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT must be set"
        )

    client = _make_client(key, endpoint)
    manual = extract_manual_text(manual_path)
    selected = _smart_select_text(manual.full_text)
    text = _tag_numbered_lists(selected)
    text = _annotate_section_hierarchy(text)
    appendix_index = _build_appendix_index(manual.full_text)
    if appendix_index:
        text = _resolve_cross_references(text, appendix_index)
    keyterms = _extract_keyterms(text)
    keyterm_header = f"[KEYTERMS: {', '.join(keyterms)}]\n\n" if keyterms else ""

    prompt = (
        f"SUPPLIER MANUAL: {manual.filename}\n"
        f"{'-'*60}\n"
        f"{keyterm_header}{text}\n"
        f"{'-'*60}\n"
        "Extract ALL preventive maintenance jobs. Return JSON as specified."
    )
    system = _get_system_prompt_auto() + "\n\n" + get_guidelines_prompt()
    system += (
        "\n\nRESPONSE FORMAT OVERRIDE: Respond with a SINGLE valid JSON object with "
        '"pre_analysis" (string) and "jobs" (array). No markdown. '
        'If no PM content: {"pre_analysis": "No PM content.", "jobs": []}.'
    )

    logger.info("  Pass [%s] temperature=%.1f…", config["label"], config["temperature"])
    resp = client.chat.completions.create(
        model=deploy,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": prompt},
        ],
        response_format={"type": "json_object"},
        max_completion_tokens=4096,
        temperature=config["temperature"],
    )
    raw = resp.choices[0].message.content or ""
    jobs = _parse_claude_response(raw, manual.filename)
    logger.info("  Pass [%s]: %d job(s) extracted", config["label"], len(jobs))
    return jobs


def _field_match(val_a, val_b, field: str) -> bool:
    """True if two passes agree on `field` (see FIELD_COMPARATORS; other
    fields compare as case-insensitive strings)."""
    cmp =FIELD_COMPARATORS.get(field)
    if cmp is None:
        return str(val_a).strip().lower() == str(val_b).strip().lower()
    try:
        return cmp(str(val_a), str(val_b))
    except Exception:
        return False


def _majority_vote(passes: list[list[dict]]) -> tuple[list[dict], list[dict]]:
    """Match jobs across 3 passes by component_tag+interval, then vote per field.

    Returns (auto_gold, review_queue).
    auto_gold:    records where >= 2/3 passes agree on interval + component + title
    review_queue: records with disagreement on any critical field
    """
    auto_gold: list[dict] = []
    review_queue: list[dict] = []

    p0, p1, p2 = passes

    def _find_match(job: dict, candidates: list[dict]) -> dict | None:
        """The job in `candidates` with the same component tag and interval."""
        tag =(job.get("component_tag") or "").lower()
        interval = (job.get("interval") or "").lower()
        for c in candidates:
            if ((c.get("component_tag") or "").lower() == tag and
                    (c.get("interval") or "").lower() == interval):
                return c
        return None

    for job in p0:
        match1 = _find_match(job, p1)
        match2 = _find_match(job, p2)

        if match1 is None and match2 is None:
            review_queue.append({"source": "pass-0-only", "job": job})
            continue

        agreed = True
        field_review = []
        for field in ("interval", "component_name", "title", "tasks"):
            v0 = job.get(field) or ""
            v1 = (match1 or {}).get(field) or ""
            v2 = (match2 or {}).get(field) or ""
            votes = [v0, v1, v2]
            majority = sum(
                1 for a, b in [(v0, v1), (v0, v2), (v1, v2)]
                if _field_match(a, b, field)
            )
            if majority == 0:
                agreed = False
                field_review.append({"field": field, "values": votes})

        if agreed:
            # Use the deterministic pass (p0) as the canonical version
            auto_gold.append({
                "component_tag": job.get("component_tag", ""),
                "component":     job.get("component_name", ""),
                "title":         job.get("title", ""),
                "interval":      job.get("interval", ""),
                "tasks":         job.get("tasks", []),
            })
        else:
            review_queue.append({
                "source": "disagreement",
                "fields_to_review": field_review,
                "pass_0": {k: job.get(k) for k in ("component_tag", "component_name", "title", "interval", "tasks")},
                "pass_1": {k: (match1 or {}).get(k) for k in ("component_tag", "component_name", "title", "interval", "tasks")},
                "pass_2": {k: (match2 or {}).get(k) for k in ("component_tag", "component_name", "title", "interval", "tasks")},
            })

    return auto_gold, review_queue


def bootstrap(manual_path: str) -> None:
    """Run the three passes on one manual, vote, and write the auto_gold and
    review_queue JSON files into tests/gold/."""
    stem =os.path.splitext(os.path.basename(manual_path))[0]
    logger.info("=== Bootstrapping gold records for: %s ===", stem)

    passes = []
    for config in EXTRACTION_CONFIGS:
        try:
            jobs = _extract_pass(manual_path, config)
            passes.append(jobs)
        except Exception as exc:
            logger.error("Extraction pass [%s] failed: %s", config["label"], exc)
            raise

    auto_gold, review_queue = _majority_vote(passes)

    auto_path   = os.path.join(GOLD_DIR, f"{stem}.auto_gold.json")
    review_path = os.path.join(GOLD_DIR, f"{stem}.review_queue.json")

    with open(auto_path, "w", encoding="utf-8") as f:
        json.dump(auto_gold, f, indent=2, ensure_ascii=False)
    with open(review_path, "w", encoding="utf-8") as f:
        json.dump(review_queue, f, indent=2, ensure_ascii=False)

    logger.info(
        "Done: %d auto-accepted, %d need review",
        len(auto_gold), len(review_queue),
    )
    logger.info("Auto-gold: %s", auto_path)
    logger.info("Review queue: %s", review_path)
    logger.info(
        "To promote to gold: copy relevant records from %s.review_queue.json to %s.gold.json",
        stem, stem,
    )


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: python {sys.argv[0]} <path/to/manual.pdf> [<manual2.pdf> ...]")
        sys.exit(1)
    for path in sys.argv[1:]:
        bootstrap(path)
