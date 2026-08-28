# Damen AI Maintenance Agent - Use Case and Usability Guide

## Purpose
This project converts supplier maintenance manuals into Damen/Maximo-ready preventive maintenance job plans.

Primary outcomes:
- Extract PM jobs from one or more manuals.
- Let engineers review and edit extracted jobs.
- Generate one Word job plan per job.
- Generate Maximo-ready HTML long descriptions.
- Export a complete ZIP package.

## Primary User Journey
The standard user flow is the Damen-logo web app served by `server.py` at `http://127.0.0.1:7860`.

### Step 1 - Extract
User actions:
- Upload one or more manuals (`.pdf`, `.docx` or `.txt`).
- Set vessel and preparer fields.
- Live AI is the default; Demo is a small opt-in toggle that returns fixed
  sample data and does not read the uploaded manual.
- Optionally set max cost guardrail (USD) in Live mode.
- Start extraction.

System behavior:
- Reads manual text and table content.
- Calls AI extraction pipeline.
- Returns structured jobs with confidence metadata.
- Displays top-bar cost badge and progress.

### Step 2 - Review Jobs
User actions:
- Review extracted jobs.
- Edit title, interval, labor, criteria, and steps.
- Filter/search jobs and inspect warnings.
- Select jobs to include.

System behavior:
- Preserves edits in session state.
- Keeps source references for auditability.
- Supports going back and forth between steps.
- Shows an extraction-confidence badge per job (High / Medium / Review), blended
  from the model's self-rating and evidence signals (verbatim source quotes,
  page traceability, canonical interval, output-token entropy).
- Marks individually weak fields with a `verify` pill; the **✎ Verify** filter
  narrows the list to jobs carrying at least one such marker.
- Leaves Labor and Criteria blank by design — both dropdowns default to
  "— assign in Maximo —" so saving an edit never invents a value the manual
  did not state.
- Intervals the value+unit editor cannot represent exactly (for example
  "First 50 running hours") offer a **Keep: <original>** option instead of being
  silently rewritten.
- Edits are posted to `/api/feedback`; interval corrections are replayed into
  future extraction prompts for similar equipment.

### Step 3 - Review Docs
User actions:
- Generate Word docs for selected jobs.
- Preview each generated document.
- Return to Step 2 if changes are needed.

System behavior:
- Produces one `.docx` per approved job.
- Stores generated metadata for final export.

### Step 4 - Export
User actions:
- Approve and export final package.
- Download ZIP and open generated index.

System behavior:
- Generates Maximo HTML outputs.
- Builds `index.html` and ZIP bundle.

## Architecture Overview
Main execution pipeline:
1. Optional Excel parsing (`agent/step1_parse_excel.py`)
2. Manual analysis and AI extraction (`agent/step2_analyze_manuals.py`)
3. Job plan document generation (`agent/jobplans.py`)
4. Optional legacy HTML conversion (`agent/step4_convert_html.py`)

Primary runtime entry points:
- Web UI host/API: `server.py`
- CLI/batch runner: `run_agent.py`

## Where Everything Is Located

### Root Files
- `server.py`: FastAPI app that serves `web/index.html` and API endpoints.
- `run_agent.py`: CLI and batch runner using the same extraction/generation pipeline.
- `requirements.txt`: Runtime dependencies.
- `pyproject.toml`: Package metadata and test config.
- `README.md`: Project overview and quick start.
- `USE_CASE_AND_USABILITY_GUIDE.md`: This detailed functional guide.

### Core Logic (`agent/`)
- `agent/config.py`: Central config loading (`.env` + `AMD_` and `AZURE_` variables).
- `agent/guidelines.py`: Prompt and extraction guidelines integration.
- `agent/step1_parse_excel.py`: Vessel/component register parsing.
- `agent/step2_analyze_manuals.py`: Text extraction, AI calls, cache, confidence, telemetry/cost.
- `agent/jobplans.py`: Word/HTML generation and bundle/index creation.
- `agent/step3_generate_jobplan.py`: Legacy helper retained for compatibility.
- `agent/step4_convert_html.py`: Legacy conversion path.
- `agent/__init__.py`: Public exports for package-level imports.

### Frontend (`web/`)
- `web/index.html`: Main Damen-logo UI (all four steps).

### Assets and Templates
- `assets/`: Brand assets (for example Damen logo).
- `templates/`: Word template base (`.dotx`) used for generated job plans.

### Inputs and Outputs
- `input/manuals/`: Manuals used by extraction.
- `input/` root: optional Excel component list and test assets.
- `output/`: Generated docs, HTML, ZIP, and index files.
- `logs/`: Runtime logs and diagnostics.

### Utility and Tests
- `scripts/`: Helper scripts for sample input generation.
- `tests/`: Unit tests (interval parsing and extraction helpers).

## API Surface (Server)
Key endpoints in `server.py`:
- `POST /api/extract`: Upload and extract jobs.
- `GET /api/status/{sid}`: Poll extraction status.
- `POST /api/generate-docs`: Generate Word docs for approved jobs.
- `POST /api/generate-html`: Finalize HTML and ZIP.
- `GET /api/file/{sid}/{name}`: Download generated files.
- `GET /api/manual/{sid}/{name}`: Stream source manual for reference.
- `POST /api/feedback`: Record an engineer edit or rejection (`logs/feedback.jsonl`).
- `GET /api/feedback/summary`: Aggregate edit patterns by field and confidence band.

## Large Manuals
A manual too large for one model call is extracted in several passes rather than
having its later chapters silently discarded. Triage reads page headings across
the **whole** document to locate the maintenance pages first.

Every stage is capped so spend cannot run away, and anything the caps leave out
is reported explicitly in the log and progress line. See `docs/COST_CONTROLS.md`
for the measured figures and how to tune them.

## Figures in Generated Job Plans
Genuine diagrams and photos found on a job's source pages are embedded in the
Word and Maximo HTML output. A render of the **whole manual page** is not
embedded by default — that reproduces a supplier page inside a Damen document.
Set `AMD_EMBED_PAGE_RENDERS=true` to restore it, or `AMD_EMBED_FIGURES=false`
to omit figures entirely.

## Cost and Reliability Controls
Implemented controls include:
- Cost budget guardrail (`--max-cost` in CLI, `AMD_MAX_COST_USD` in `.env`).
- Usage telemetry and estimated cost tracking, including the auxiliary
  judge and coherence passes.
- Retry logic around AI calls, plus one validation-driven correction retry.
- On-disk cache of AI results per (file content, deployment, prompt).
- In-process memoisation of parsed manuals and Docling table structures, so a
  manual is parsed once per run no matter how many stages ask for it.
- Thread-safe usage tracker and multi-manual concurrency.

Known limitation: `USAGE` is a single process-wide tracker. Concurrent
extractions each report their own token delta correctly, but the budget
guardrail applies to their combined spend, not per-run.

## Optional Components
These degrade gracefully when absent; install them for best results:
- `docling` — merged-cell / spanning-header table extraction. Without it the
  pipeline falls back to pdfplumber tables, which linearise complex
  maintenance-schedule tables poorly. Install with `pip install docling`.
- `ocrmypdf` + Tesseract — automatic OCR for scanned PDFs.
- `pymupdf` — figure extraction, flowchart linearisation, table-vision renders.
- The Damen guidelines `.docx` (set `DAMEN_GUIDELINES_PATH`) — without it the
  built-in rule summary is used.

## Operational Notes
- Recommended web entry point: `py server.py`.
- URL: `http://127.0.0.1:7860`.
- CLI remains available for automation and batch jobs.
- Gradio entrypoint was removed to avoid UI confusion and ensure one canonical web experience.

## Quick Start
1. Install dependencies:
   - `py -m pip install -r requirements.txt`
2. Start web app:
   - `py server.py`
3. Open:
   - `http://127.0.0.1:7860`
4. Upload manual(s) and run through Steps 1-4.

## Scanned Manuals
Scanned PDFs with no text layer are read with OCR: pages are rendered and passed
to Tesseract directly, so neither ocrmypdf nor Ghostscript is required. The
engine is found automatically even when it is not on PATH. `GET /api/health`
reports `ocr_available`.

## Past Runs
Generated job plans are written to a durable output folder rather than a temp
directory, so download links survive session expiry and server restarts. The
**🕘 History** button lists past exports with vessel, date, job count and links.

## Correcting Extractions
Every extracted field is editable in Step 2: title, procedure heading, interval,
labor, criteria, work type, steps, safety warning, cautions, notes, tools,
duration and spare parts. **↺ Revert to AI original** discards edits for a job.
Unticking a job asks why, and that reason is fed back into future extractions.
