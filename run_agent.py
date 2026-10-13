"""
run_agent.py
============
Command-line entry point for the Damen AMD Preventive Maintenance Agent.

This CLI now shares the SAME pipeline as the web app (server.py + web/index.html):
supplier manuals are analysed with Azure OpenAI (auto equipment discovery),
and one Damen-template job plan (.docx + Maximo HTML long-description) is
produced per maintenance job, bundled into a ZIP + HTML index.

Usage:
    python run_agent.py [OPTIONS]

    --excel     PATH     Optional vessel components Excel file. When supplied,
                         extraction is scoped to those components. When omitted,
                         the agent auto-discovers equipment from the manuals
                         (same behaviour as the web app).
    --manuals   DIR      Directory containing supplier PDF/TXT manuals
                         (default: input/manuals/)
    --output    DIR      Output directory for generated files (default: output/)
    --vessel    NAME     Vessel name for the job plan documents
    --preparer  NAME     Name of the person running the agent
    --docnum    PREFIX   Document reference prefix (default: AMD-JP-YYYYMMDD)
    --api-key   KEY      Azure OpenAI API key (or set AZURE_OPENAI_API_KEY)
    --batch     DIR      Batch mode: treat each SUBDIRECTORY of DIR as one vessel
                         (its manuals are processed into a per-vessel output
                         folder). --manuals/--excel/--vessel are ignored.
    --dry-run            Parse inputs and generate sample plans; skip the API call
    --help               Show this help message

Examples:
    # Auto-discovery from manuals (uses AZURE_OPENAI_API_KEY env var):
    python run_agent.py --manuals input/manuals/ --vessel "MV Damen AHT 2024"

    # Batch: process every vessel folder under input/fleet/:
    python run_agent.py --batch input/fleet/ --output output/fleet/

How it differs from the web app (server.py):
    - No review step: every extracted job becomes a job plan straight away
      (agent.jobplans.bundle_job_plans), so check the output before using it.
    - With --excel it calls agent.step2.extract_pm_sections() (component-list
      mode); without it, extract_pm_sections_auto() — the same function the
      web app uses.
    - Only .pdf and .txt manuals are picked up from --manuals (the web app
      also accepts .docx).
    - If no API key is found anywhere, it silently switches to dry-run.

Credentials come from .env: importing agent.config (via the agent imports
below) calls python-dotenv's load_dotenv(), which finds the project's .env.

Outputs (in --output): the .docx / .html job plans, index.html,
job_plans.zip, agent_run_report.json, and logs/agent_run_<timestamp>.log.
"""

import os
import sys
import time
import json
import logging
import argparse
from datetime import datetime, date

# ── Ensure agent package is importable ───────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.step1_parse_excel     import parse_excel, summarise as summarise_components
from agent.step2_analyze_manuals import (
    extract_pm_sections, extract_pm_sections_auto, PMSection, USAGE,
    set_cost_budget, CostLimitExceeded,
)
from agent.jobplans              import bundle_job_plans


# ── Logging setup ─────────────────────────────────────────────────────────────

def _setup_logging(log_dir: str) -> str:
    """Send log output to both the console and a new timestamped file in
    `log_dir`. Returns the log file path."""
    os.makedirs(log_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file  = os.path.join(log_dir, f"agent_run_{timestamp}.log")

    fmt = "%(asctime)s  %(levelname)-8s  %(message)s"
    datefmt = "%H:%M:%S"

    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        datefmt=datefmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ]
    )
    return log_file


logger = logging.getLogger(__name__)


# ── CLI arguments ─────────────────────────────────────────────────────────────

def _parse_args():
    """Define and parse the command-line options (see the module docstring)."""
    parser =argparse.ArgumentParser(
        description="Damen AMD Preventive Maintenance Agent",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--excel",    default=None,
                        help="Optional vessel components Excel file (scopes extraction)")
    parser.add_argument("--manuals",  default="input/manuals/",
                        help="Directory containing supplier manuals (PDF/TXT)")
    parser.add_argument("--output",   default="output/",
                        help="Output directory")
    parser.add_argument("--vessel",   default="[Vessel Name]",
                        help="Vessel name for job plan documents")
    parser.add_argument("--preparer", default="AMD AI Agent",
                        help="Preparer name for job plan documents")
    parser.add_argument("--docnum",   default=None,
                        help="Document reference prefix (default: AMD-JP-YYYYMMDD)")
    parser.add_argument("--api-key",  default=None,
                        help="Azure OpenAI API key (or set AZURE_OPENAI_API_KEY env var)")
    parser.add_argument("--batch",    default=None,
                        help="Batch mode: process each subdirectory of DIR as a vessel")
    parser.add_argument("--max-cost", type=float, default=None, dest="max_cost",
                        help="Abort the run before estimated spend exceeds this many USD "
                             "(0 = no limit; also settable via AMD_MAX_COST_USD)")
    parser.add_argument("--dry-run",  action="store_true",
                        help="Parse inputs only; skip the Azure OpenAI call")
    return parser.parse_args()


# ── Banner ────────────────────────────────────────────────────────────────────

BANNER = """
╔══════════════════════════════════════════════════════════════════╗
║          DAMEN SHIPYARDS — AMD AI MAINTENANCE AGENT              ║
║          Preventive Maintenance Job Plan Generator               ║
╚══════════════════════════════════════════════════════════════════╝
"""


def _step_banner(n: int, title: str):
    """Log a boxed 'STEP n: title' heading."""
    bar ="─" * 60
    logger.info(f"\n┌{bar}┐")
    logger.info(f"│  STEP {n}: {title:<52} │")
    logger.info(f"└{bar}┘")


def _elapsed(start: float) -> str:
    """Seconds since `start`, formatted like '12.3s'."""
    secs =time.time() - start
    return f"{secs:.1f}s"


def _progress(msg: str):
    """Progress callback passed into the extractor for live telemetry."""
    logger.info(f"  … {msg}")


# ── Validation helpers ────────────────────────────────────────────────────────

def _check_api_key(api_key: str | None) -> str | None:
    """Return the API key from --api-key or the environment, or None.
    run() treats None as 'force dry-run'."""
    key =api_key or os.environ.get("AZURE_OPENAI_API_KEY")
    if not key:
        logger.warning(
            "No Azure OpenAI API key found. Set AZURE_OPENAI_API_KEY env var "
            "or pass --api-key. Running in DRY-RUN mode."
        )
    return key


def _find_manuals(manual_dir: str) -> list[str]:
    """Sorted list of .pdf / .txt files directly inside `manual_dir`
    (sub-folders are not searched)."""
    supported =(".pdf", ".txt")
    if not os.path.isdir(manual_dir):
        raise FileNotFoundError(f"Manuals directory not found: {manual_dir}")
    paths = [
        os.path.join(manual_dir, f)
        for f in sorted(os.listdir(manual_dir))
        if os.path.splitext(f)[1].lower() in supported
    ]
    return paths


# ── Dry-run fallback: synthesise job-level PM sections ────────────────────────

def _dry_run_pm_sections(manual_paths, components=None):
    """
    Create representative job-level PM sections without calling the API.
    Mirrors the job-per-frequency shape the live pipeline produces so the
    docx/html bundling can be exercised end-to-end.
    """
    manual = os.path.basename(manual_paths[0]) if manual_paths else "sample_manual.pdf"
    jobs = [
        dict(title="Drain Separator Manually", proc="Drain Condensate from Separator",
             interval="1 Day(s)", labor="OLM - DECK", criteria="Sailing", duration="0.1 hours",
             steps=["Drain the separator manually by unscrewing the valve.",
                    "Allow condensate to fully discharge.",
                    "Re-tighten the valve."], safety=""),
        dict(title="Inspect Separator Seals", proc="Inspect Separator Seals",
             interval="Every 250 running hours", labor="OLM - CHIEF", criteria="Sailing",
             duration="0.5 hours",
             steps=["Stop and isolate the separator.",
                    "Inspect the seals for wear and leakage.",
                    "Replace seals if damaged.",
                    "Record findings in the maintenance log."],
             safety="Isolate the equipment before opening."),
        dict(title="Annual Separator Overhaul", proc="Annual Overhaul", interval="1 Year(s)",
             labor="OLM - CHIEF", criteria="In port", duration="3 hours",
             steps=["Open the separator housing.",
                    "Clean all internal components.",
                    "Replace wear parts as per the spare-parts list.",
                    "Reassemble and function-test the separator."],
             safety="Hot-work permit required if applicable."),
    ]
    tag  = components[0].tag_number     if components else "SEP-01"
    name = components[0].component_name if components else "Static Separator"
    supp = components[0].supplier       if components else "Sample Supplier"
    return [PMSection(
        component_tag=tag, component_name=name, supplier=supp,
        source_manual=manual, section_title=j["proc"], interval=j["interval"],
        tasks=j["steps"], safety_notes=j["safety"], tools_required="",
        estimated_duration=j["duration"], raw_excerpt="[DRY RUN]",
        title=j["title"], procedure_title=j["proc"],
        labor=j["labor"], criteria=j["criteria"]) for j in jobs]


# ── Result saver ──────────────────────────────────────────────────────────────

def _save_json_report(run_data: dict, output_dir: str):
    """Write the run summary (stats, errors, token usage, output paths) to
    <output_dir>/agent_run_report.json."""
    path =os.path.join(output_dir, "agent_run_report.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(run_data, f, indent=2, default=str)
    logger.info(f"Run report saved: {path}")
    return path


# ── Single-vessel pipeline (shared with the web app) ──────────────────────────

def _process_vessel(*, manual_dir, output_dir, vessel, preparer, doc_prefix,
                    excel_path, api_key, dry_run) -> dict:
    """
    Run the unified pipeline for one vessel: analyse manuals → per-job job plans.

    Returns a per-vessel run_data dict with stats, telemetry and output paths.
    """
    os.makedirs(output_dir, exist_ok=True)
    doc_prefix = doc_prefix or f"AMD-JP-{date.today().strftime('%Y%m%d')}"

    run_data = {
        "vessel_name": vessel,
        "preparer":    preparer,
        "doc_prefix":  doc_prefix,
        "run_date":    date.today().isoformat(),
        "dry_run":     dry_run,
        "manual_dir":  manual_dir,
        "outputs":     {},
        "stats":       {},
        "telemetry":   {},
        "errors":      [],
    }

    v_start = time.time()
    USAGE.reset()   # per-vessel token accounting

    # ── STEP 1 (optional): parse component register ──────────────────────────
    components = None
    if excel_path and os.path.isfile(excel_path):
        _step_banner(1, "Parse Vessel Components Excel")
        t1 = time.time()
        try:
            components = parse_excel(excel_path)
            summary = summarise_components(components)
            logger.info(f"  ✓ {summary['total_components']} components parsed in {_elapsed(t1)}")
            run_data["stats"]["components"] = summary
        except Exception as e:
            logger.error(f"  ✗ Excel parse failed: {e} — falling back to auto-discovery")
            run_data["errors"].append({"step": 1, "error": str(e)})
            components = None
    else:
        logger.info("  No Excel supplied — using auto-discovery from manuals")

    # ── STEP 2: analyse manuals (AI extraction) ──────────────────────────────
    _step_banner(2, "Analyse Supplier Manuals (AI Extraction)")
    t2 = time.time()
    try:
        manual_paths = _find_manuals(manual_dir)
        logger.info(f"  Found {len(manual_paths)} manual(s):")
        for p in manual_paths:
            logger.info(f"    • {os.path.basename(p)}")
        if not manual_paths:
            raise FileNotFoundError(f"No PDF/TXT manuals in {manual_dir}")

        if dry_run:
            logger.info("  DRY RUN — skipping Azure OpenAI, generating sample job plans")
            pm_sections = _dry_run_pm_sections(manual_paths, components)
        elif components:
            pm_sections = extract_pm_sections(
                manual_paths, components, api_key=api_key)
        else:
            pm_sections = extract_pm_sections_auto(
                manual_paths, api_key=api_key, progress_callback=_progress)

        logger.info(f"  ✓ {len(pm_sections)} PM job(s) extracted in {_elapsed(t2)}")
        run_data["stats"]["pm_sections"] = len(pm_sections)
        run_data["stats"]["intervals"]   = sorted({s.interval for s in pm_sections})
        run_data["stats"]["equipment"]   = sorted({s.component_tag for s in pm_sections})
    except CostLimitExceeded as e:
        logger.error(f"  ✗ COST LIMIT REACHED: {e}")
        run_data["errors"].append({"step": 2, "error": str(e), "cost_limit": True})
        run_data["telemetry"] = USAGE.snapshot()
        return run_data
    except Exception as e:
        logger.error(f"  ✗ STEP 2 FAILED: {e}")
        run_data["errors"].append({"step": 2, "error": str(e)})
        run_data["telemetry"] = USAGE.snapshot()
        return run_data

    if not pm_sections:
        logger.error("  No PM jobs found — nothing to generate.")
        run_data["errors"].append({"step": 2, "error": "no PM sections"})
        run_data["telemetry"] = USAGE.snapshot()
        return run_data

    # ── STEP 3: bundle job plans (docx + Maximo HTML + ZIP + index) ──────────
    _step_banner(3, "Generate Job Plans (.docx + Maximo HTML)")
    t3 = time.time()
    try:
        result = bundle_job_plans(
            pm_sections, output_dir=output_dir,
            vessel_name=vessel, prepared_by=preparer, doc_prefix=doc_prefix)
        n_steps = sum(p["n_steps"] for p in result["plans"])
        logger.info(f"  ✓ {len(result['plans'])} job plan(s) generated in {_elapsed(t3)}")
        run_data["outputs"] = {
            "zip":   result["zip_path"],
            "index": result["index_path"],
            "docx":  result["docx_paths"],
            "html":  result["html_paths"],
        }
        run_data["stats"]["job_plans"]   = len(result["plans"])
        run_data["stats"]["total_steps"] = n_steps
    except Exception as e:
        logger.error(f"  ✗ STEP 3 FAILED: {e}")
        import traceback; traceback.print_exc()
        run_data["errors"].append({"step": 3, "error": str(e)})

    # ── Telemetry ────────────────────────────────────────────────────────────
    run_data["telemetry"] = USAGE.snapshot()
    run_data["stats"]["run_time_seconds"] = round(time.time() - v_start, 1)

    tel = run_data["telemetry"]
    logger.info(
        f"  Telemetry — {tel['api_calls']} call(s), {tel['total_tokens']:,} tokens, "
        f"~${tel['estimated_cost_usd']:.4f} USD")

    return run_data


# ── Summary banner ────────────────────────────────────────────────────────────

def _summary_banner(run_data: dict, log_file: str):
    """Log the boxed 'PIPELINE COMPLETE' summary at the end of a single-vessel run."""
    sep ="═" * 60
    tel = run_data.get("telemetry", {})
    outs = run_data.get("outputs", {})
    logger.info(f"\n╔{sep}╗")
    logger.info(f"║  PIPELINE COMPLETE{'':41s} ║")
    logger.info(f"╠{sep}╣")
    logger.info(f"║  Vessel        : {run_data.get('vessel_name',''):<42.42s} ║")
    logger.info(f"║  Job plans     : {run_data['stats'].get('job_plans', 0):<42d} ║")
    logger.info(f"║  Total steps   : {run_data['stats'].get('total_steps', 0):<42d} ║")
    logger.info(f"║  API calls     : {tel.get('api_calls', 0):<42d} ║")
    logger.info(f"║  Tokens used   : {tel.get('total_tokens', 0):<42,d} ║")
    logger.info(f"║  Est. cost USD : {tel.get('estimated_cost_usd', 0.0):<42.4f} ║")
    logger.info(f"║  Run time (s)  : {run_data['stats'].get('run_time_seconds', 0):<42} ║")
    logger.info(f"╠{sep}╣")
    if outs.get("zip"):
        logger.info(f"║  ZIP   → {outs['zip']:<51.51s} ║")
    if outs.get("index"):
        logger.info(f"║  Index → {outs['index']:<51.51s} ║")
    logger.info(f"║  Log   → {log_file:<51.51s} ║")
    logger.info(f"╚{sep}╝\n")


# ── Main entry ────────────────────────────────────────────────────────────────

def run(args=None):
    """CLI main: set up logging and cost limits, then process either one vessel
    or (with --batch) every sub-folder as its own vessel. Exits with code 1 if
    a single-vessel run recorded any errors. Also exposed as the `damen-amd`
    console command via pyproject.toml."""
    if args is None:
        args = _parse_args()

    print(BANNER)
    run_start = time.time()

    os.makedirs(args.output, exist_ok=True)
    log_file = _setup_logging(os.path.join(args.output, "logs"))
    logger.info(f"Run started: {datetime.now().isoformat()}")
    logger.info(f"Log file: {log_file}")

    api_key = _check_api_key(args.api_key)
    dry_run = args.dry_run or not api_key

    # Cost guardrail: CLI flag overrides the AMD_MAX_COST_USD env default.
    if args.max_cost is not None:
        set_cost_budget(args.max_cost)
    if USAGE.max_cost_usd:
        logger.info(f"Cost guardrail active: run aborts near ${USAGE.max_cost_usd:.2f} USD")

    doc_prefix = args.docnum or f"AMD-JP-{date.today().strftime('%Y%m%d')}"

    # ── Batch mode: each subfolder is a vessel ───────────────────────────────
    if args.batch:
        if not os.path.isdir(args.batch):
            logger.error(f"Batch directory not found: {args.batch}")
            sys.exit(1)
        vessel_dirs = [
            os.path.join(args.batch, d) for d in sorted(os.listdir(args.batch))
            if os.path.isdir(os.path.join(args.batch, d))
        ]
        if not vessel_dirs:
            logger.error(f"No vessel subfolders found in {args.batch}")
            sys.exit(1)

        logger.info(f"BATCH MODE — {len(vessel_dirs)} vessel folder(s) detected")
        batch_report = {
            "batch_dir": args.batch,
            "run_date":  date.today().isoformat(),
            "dry_run":   dry_run,
            "vessels":   [],
            "totals":    {},
        }
        agg = {"job_plans": 0, "total_steps": 0, "total_tokens": 0,
               "estimated_cost_usd": 0.0, "failed": 0}

        for vdir in vessel_dirs:
            vessel_name = os.path.basename(vdir.rstrip(os.sep))
            v_out = os.path.join(args.output, vessel_name)
            logger.info(f"\n{'#'*66}\n# VESSEL: {vessel_name}\n{'#'*66}")
            vdata = _process_vessel(
                manual_dir=vdir, output_dir=v_out, vessel=vessel_name,
                preparer=args.preparer, doc_prefix=doc_prefix,
                excel_path=None, api_key=api_key, dry_run=dry_run)
            _save_json_report(vdata, v_out)
            batch_report["vessels"].append(vdata)

            agg["job_plans"]   += vdata["stats"].get("job_plans", 0)
            agg["total_steps"] += vdata["stats"].get("total_steps", 0)
            agg["total_tokens"] += vdata["telemetry"].get("total_tokens", 0)
            agg["estimated_cost_usd"] += vdata["telemetry"].get("estimated_cost_usd", 0.0)
            if vdata.get("errors"):
                agg["failed"] += 1

        agg["estimated_cost_usd"] = round(agg["estimated_cost_usd"], 4)
        agg["run_time_seconds"]   = round(time.time() - run_start, 1)
        batch_report["totals"] = agg
        _save_json_report(batch_report, args.output)

        sep = "═" * 60
        logger.info(f"\n╔{sep}╗")
        logger.info(f"║  BATCH COMPLETE — {len(vessel_dirs)} vessel(s){'':29s} ║")
        logger.info(f"╠{sep}╣")
        logger.info(f"║  Job plans total : {agg['job_plans']:<40d} ║")
        logger.info(f"║  Steps total     : {agg['total_steps']:<40d} ║")
        logger.info(f"║  Tokens total    : {agg['total_tokens']:<40,d} ║")
        logger.info(f"║  Est. cost USD   : {agg['estimated_cost_usd']:<40.4f} ║")
        logger.info(f"║  Vessels failed  : {agg['failed']:<40d} ║")
        logger.info(f"║  Run time (s)    : {agg['run_time_seconds']:<40} ║")
        logger.info(f"╚{sep}╝\n")
        return batch_report

    # ── Single-vessel mode ───────────────────────────────────────────────────
    run_data = _process_vessel(
        manual_dir=args.manuals, output_dir=args.output, vessel=args.vessel,
        preparer=args.preparer, doc_prefix=doc_prefix,
        excel_path=args.excel, api_key=api_key, dry_run=dry_run)
    run_data["stats"]["run_time_seconds"] = round(time.time() - run_start, 1)
    _save_json_report(run_data, args.output)
    _summary_banner(run_data, log_file)

    if run_data.get("errors"):
        sys.exit(1)
    return run_data


if __name__ == "__main__":
    run()
