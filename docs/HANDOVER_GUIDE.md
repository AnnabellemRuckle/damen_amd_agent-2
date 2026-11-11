# Damen AI Maintenance Agent (AMD PoC) — Technical Handover Guide

## 1. The system at a glance

The whole product is **one Python web application**. A FastAPI server serves a
plain HTML/JavaScript front end. It also runs the extraction pipeline and calls
**one external AI service**, an Azure OpenAI model deployment. There is no
database, no message queue and no separate front-end build. All state is either
in memory (running sessions) or in files (generated job plans, logs, AI cache).

```
 ┌──────────────── Engineer's browser ────────────────┐
 │  web/index.html + app.js + app.css                 │
 │  Step 1 Extract → 2 Review jobs → 3 Review docs → 4 Export
 │  (pdf.js shows the manual side by side,            │
 │   mammoth.js previews the Word files)              │
 └──────────────┬─────────────────────────────────────┘
                │ HTTPS  (JSON + multipart uploads, polling every ~2 s)
                ▼
 ┌──────────── Azure App Service "AMD" (Linux, Python) ───────────────┐
 │  startup.sh → uvicorn (1 worker) → server.py  (FastAPI)            │
 │     │                                                              │
 │     ├─ agent/step2_analyze_manuals.py   read PDF → select pages →  │
 │     │      agent/drawings.py            prompt → AI → validate →   │
 │     │      agent/guidelines.py          clean → dedup              │
 │     │      agent/table_extract.py, flowchart_extract.py            │
 │     │      agent/feedback_patch.py      (past reviewer corrections)│
 │     ├─ agent/combine.py                 engineer-chosen job merges │
 │     └─ agent/jobplans.py                Word .docx + Maximo HTML   │
 │                                                                    │
 │  Files: output/sessions/ (job plans, history) · logs/ · .cache/amd │
 └──────────────┬──────────────────────────────┬─────────────────────┘
                │ HTTPS, API key               │ HTTPS, key (optional)
                ▼                              ▼
   Azure OpenAI deployment              Azure Translator
   (Azure AI Foundry, /openai/v1)       (only for non-English manuals)
```

---

## 2. Technology stack

| Layer | Technology | Used for | Where |
|---|---|---|---|
| Language | Python ≥ 3.10 (developed on 3.14) | Everything server-side | whole repo |
| Web server | **FastAPI** + **Uvicorn**, `python-multipart` | REST API, file uploads, static files | `server.py`, `startup.sh` |
| Front end | Plain HTML / CSS / JavaScript (no framework, no build step) | 4-step review UI, dark mode | `web/` |
| Front-end libraries (CDN) | pdf.js 3.11.174, mammoth 1.8.0, Google Fonts (Inter) | Manual viewer, Word preview, font | `web/index.html` |
| AI | **Azure OpenAI** through the `openai` Python SDK (OpenAI-compatible `/openai/v1` route) | Extraction, triage, repair, judging, drawing reading, synthesis | `agent/step2_analyze_manuals.py`, `agent/drawings.py` |
| PDF reading | **pdfplumber** (text + tables), **PyMuPDF** (`fitz`: images, drawings, rendering) | Text layer, tables, figures, P&IDs | `step2_analyze_manuals.py`, `drawings.py`, `flowchart_extract.py` |
| Images | Pillow | Grid overlay for the drawing-reading vision call | `agent/drawings.py` |
| Word output | **python-docx** + Damen template `.dotx` | Per-job Word job plans | `agent/jobplans.py`, `templates/` |
| Excel input | openpyxl, pandas | Optional vessel component register | `agent/step1_parse_excel.py` |
| Config | python-dotenv + `agent/config.py` | `.env` locally, App Settings on Azure | `agent/config.py`, `.env.example` |
| Optional quality extras | Docling (TableFormer, pulls PyTorch), ocrmypdf, Tesseract OCR | Merged-cell tables, scanned manuals | `requirements-optional.txt`, `agent/table_extract.py` |
| Tests | pytest (+ httpx for the API client) | 335 automated tests | `tests/` |
| Hosting | Azure App Service (Linux, Python stack), deployed with the VS Code Azure App Service extension | Production PoC | `.vscode/settings.json`, `startup.sh`, `.deployment` |
| Source control | Git / GitHub (GitHub Desktop is used locally) | Code history | repo root |

Optional components switch themselves off when they are missing. The app still
runs, it just extracts less well. `GET /api/health` reports which components
are active.

---

## 3. Azure resources and how they connect

| Resource | What it is | How the app reaches it | Configured by |
|---|---|---|---|
| **App Service "AMD"** in `rg-amd-agent-poc` | Hosts the web app (Linux, Python) | It *is* the app | Portal → Configuration (App Settings, Startup Command) |
| **Azure OpenAI deployment** (Azure AI Foundry resource) | The language/vision model | HTTPS, API key, `https://<resource>.services.ai.azure.com/openai/v1` | `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_DEPLOYMENT` |
| **Azure Translator** (optional) | Translates non-English manuals before extraction | REST call (`urllib`) | `AZURE_TRANSLATOR_KEY`, `AZURE_TRANSLATOR_ENDPOINT` |

Things the PoC does **not** use yet: no database, no Blob Storage, no Key
Vault, no Entra ID login, no Application Insights. Secrets live in App
Settings, files live on the App Service file system. Each of these is a
natural next step for production (see §11).

**The model.** The code default is `gpt-4.1`, but whatever deployment name is
set in `AZURE_OPENAI_DEPLOYMENT` is used. The local `.env` currently points at
a newer reasoning-model deployment, so check the App Service setting to see
what production runs. The deployment must accept **images**, because figures
and drawings are sent to it, and **JSON mode** (`response_format: json_object`).

---

## 4. Repository map — the main scripts

```
server.py                    FastAPI app: every HTTP endpoint, sessions, background
                             extraction thread, progress polling, history. START HERE.
run_agent.py                 Command-line version of the same pipeline (batch runs).
startup.sh                   Azure startup command (uvicorn, 1 worker). Keep LF endings.

agent/
  config.py                  All settings, read once from env/.env into CONFIG.
  step2_analyze_manuals.py   THE PIPELINE (~4,700 lines): text extraction, OCR, page
                             selection, prompts, Azure calls, caching, validation,
                             confidence, normalisation (Maximo intervals), dedup,
                             judge/coherence passes, cross-manual synthesis.
                             Read its module docstring first — it is the map.
  guidelines.py              Damen Maximo authoring rules as prompt text. Editing it
                             changes what the AI extracts; no other code change needed.
  drawings.py                Reads drawings with no text layer (outlined-text P&IDs)
                             with vision; attaches figure + valve/item table to jobs.
  table_extract.py           Optional Docling table reconstruction.
  flowchart_extract.py       Turns vector flowcharts into ordered step text.
  feedback_patch.py          Stores reviewer corrections, feeds similar ones back
                             into future prompts.
  combine.py                 "Combine jobs" feature: merges engineer-selected jobs
                             into one guideline-valid job plan.
  jobplans.py                OUTPUT: Word .docx + Maximo HTML per job, index, ZIP.
                             No AI here.
  step1_parse_excel.py       Optional component register (Excel) → component list.
  step3_generate_jobplan.py  LEGACY. Only kept for one helper (_set_cell_bg).
  step4_convert_html.py      LEGACY. Not imported anywhere.

web/index.html, app.js, app.css   The UI. app.js holds all behaviour as globals.
templates/                   "Maximo Job description Template v0.3.dotx" (style base).
guidelines/                  Put the official guidelines .docx here (see §6, step 5).
input/examples/              Gold-standard few-shot examples (FORMAT.txt explains).
input/component_ontology.json  Canonical equipment names used during clean-up.
input/manuals/               Local test manuals (never deployed).
scripts/                     Sample data generators, gold-set bootstrapper,
                             live end-to-end smoke test (costs money).
tests/                       pytest suite (offline; no Azure calls).
docs/                        AZURE_APP_SERVICE.md, COST_CONTROLS.md,
                             USE_CASE_AND_USABILITY_GUIDE.md, this guide.
```

Runtime folders, created automatically and never committed or deployed:
`output/sessions/` (generated job plans + `history.jsonl`), `logs/` (server
log, `feedback.jsonl`, `confidence_features.jsonl`) and `.cache/amd/` (cached
AI responses).

---

## 5. How one run flows end to end

| # | UI step | HTTP call | What the server does | Code |
|---|---|---|---|---|
| 1 | Engineer uploads PDFs, chooses **Demo** or **Live**, clicks Extract | `POST /api/extract` | Saves uploads to a temp folder, pre-checks they are readable, starts a background thread, returns a session id at once | `server.py` → `extract()`, `_bg` |
| 2 | Spinner with progress messages, Stop button | `GET /api/status/{sid}` every ~2 s, `POST /api/cancel/{sid}` | Thread runs `extract_pm_sections_auto()`; heartbeats and cost estimates go into `_PROGRESS[sid]` | `step2_analyze_manuals.py` |
| 3 | **Review jobs**: edit fields, reject, combine jobs | `POST /api/combine-preview`, `POST /api/feedback` | Builds combined-job previews; logs edits to `logs/feedback.jsonl` and the correction store | `combine.py`, `feedback_patch.py` |
| 4 | Generate Word docs | `POST /api/generate-docs` | Applies edits and combinations, writes one `.docx` per approved job | `jobplans.bundle_docx_only()` |
| 5 | **Review docs**, then Export | `POST /api/generate-html` | Writes Maximo HTML per job, `index.html`, ZIP; appends to history | `jobplans.finalize_html()` |
| 6 | Download / History | `GET /api/file/{sid}/{name}`, `GET /api/history`, `GET /api/manual/{sid}/{name}` | Serves generated files, past runs, and the uploaded manual for side-by-side view | `server.py` |

Inside step 2, for each manual (in parallel up to `AMD_MAX_WORKERS`):

1. **Read** the PDF page by page into `[PAGE n]` text with `[TABLE DATA]`,
   `[FLOWCHART …]` and footnote blocks. Fallbacks: `.txt` sidecar → PyMuPDF →
   Tesseract OCR → ocrmypdf.
2. **Translate**, if the manual is not English and Translator is configured.
3. **Select pages.** Small manuals keep their most maintenance-heavy pages.
   Large ones (>100k characters) get a cheap AI *triage* call to locate the
   maintenance chapters, then are split into ≤ `AMD_MAX_EXTRACTION_CHUNKS`
   passes.
4. **Build the prompt.** System prompt + gold examples + Damen guidelines. The
   user prompt holds the selected text, resolved "see Table X" references and
   similar past corrections. Figures and complex table pages are attached as
   images.
5. **Call the AI** (cached), **validate** each job (one targeted repair call
   if invalid), build `PMSection` objects with source pages, figures, tables
   and a confidence score.
6. **Read text-less drawings** (P&IDs drawn as lines) with vision and attach
   them to the jobs that use their valve numbers.
7. **Clean up.** Maximo interval format, canonical names, dedup. Then the
   **quality passes**: an LLM-as-judge review, and a coherence check on the
   least-confident jobs.
8. After all manuals: **cross-manual synthesis** merges the same equipment
   found in several manuals.

`PMSection` (a dataclass in `step2_analyze_manuals.py`) is the contract
between extraction, the review UI (`_section_to_job_summary` in `server.py`)
and the document generator. Add a field there first when you extend the data.

---

## 6. How the app calls Azure

**Client.** `_make_client()` creates a plain `openai.OpenAI` client with
`base_url = AZURE_OPENAI_ENDPOINT` and `api_key = AZURE_OPENAI_API_KEY`. The
endpoint must be the OpenAI-compatible route ending in **`/openai/v1`**.
Every request is a Chat Completions call with `model = AZURE_OPENAI_DEPLOYMENT`.

**One gateway function.** All calls go through `_create_completion()`. If a
deployment rejects a parameter (reasoning models reject some), it learns that
once and drops the parameter from later calls. `_call_with_retry()` around it
retries rate limits (5 s / 10 s / 20 s back-off) and transient API errors, adds
the images, logs token use and warns when a response hit the token ceiling.

**Calls made during a Live run:**

| Call | When | Volume | Function |
|---|---|---|---|
| Triage | Manual > 100k characters | ≤ `AMD_MAX_TRIAGE_CHUNKS` small calls | `_call_triage` |
| **Extraction** | Every manual | 1 per pass, ≤ `AMD_MAX_EXTRACTION_CHUNKS` | `_cached_ai_call` |
| Repair | A returned job fails validation | 1 per invalid job | `_build_correction_prompt` |
| Judge | After extraction | Batched over all jobs | `_run_judge_pass` |
| Coherence | Least-confident jobs | 2 per job, ≤ `AMD_MAX_COHERENCE_SECTIONS` jobs | `_run_coherence_check` |
| Drawing read (vision) | Manual has drawings with no text layer and a job mentions valves/drawings | 2 per drawing page, ≤ 3 pages | `drawings.read_textless_drawings` |
| Synthesis | Same equipment in several manuals | 1 per shared component | `_cross_manual_synthesis` |
| Translator | Non-English manual and Translator key set | Per text chunk | `_azure_translate_chunks` |

**Cost and safety rails:**

- **Cache.** Responses are stored in `.cache/amd/<key>.json`. The key is a hash
  of the cache version, deployment, PDF bytes and full prompt. Re-running the
  same manual with the same prompts is free. Changing a prompt or the
  guidelines text automatically makes fresh calls. Delete `.cache/amd/` or set
  `AMD_CACHE_ENABLED=false` to force fresh calls.
- **Budget.** `UsageTracker` (`USAGE`) counts tokens on every call. With
  `AMD_MAX_COST_USD` set, a run stops *before* a call that would exceed it.
  Prices come from `AZURE_OPENAI_PRICE_INPUT/OUTPUT`. The UI shows a pre-run
  estimate. Details are in `docs/COST_CONTROLS.md`.
- **Demo mode.** The UI's Demo toggle (`dry_run=true`) never contacts Azure. It
  returns three hard-coded jobs, which is useful for UI work and demos without
  a key or cost.
- **Tests never call Azure.** They use stub clients or cached responses.

---

## 7. Set it up on your own device (Windows)

1. **Install:**
   - Python 3.10+ (3.12 or later recommended)
   - Git (or GitHub Desktop)
   - VS Code with the *Python* and *Azure App Service* extensions
2. **Get the code and access:**
   ```powershell
   git clone https://github.com/AnnabellemRuckle/damen_amd_agent-2.git
   cd damen_amd_agent-2
   ```
   You need repo access and Azure access to resource group
   `rg-amd-agent-poc`: the App Service plus the Azure OpenAI resource's keys.
3. **Create the virtual environment and install packages:**
   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   pip install pytest httpx                      # for the test suite
   # optional, best quality locally, NOT on a small App Service plan:
   # pip install -r requirements-optional.txt
   ```
   VS Code picks up `.venv` automatically (see `.vscode/settings.json`).
4. **Configure secrets.** Copy `.env.example` to `.env` and fill in:
   - `AZURE_OPENAI_API_KEY`
   - `AZURE_OPENAI_ENDPOINT` (the `…/openai/v1` URL from the Azure AI Foundry
     deployment page)
   - `AZURE_OPENAI_DEPLOYMENT`

   Set `AMD_MAX_COST_USD` to a small number while you learn. `.env` is git-ignored and must never be committed or deployed.
5. **Add the official guidelines.** Place *Create maintenance tasks
   Guidelines_Maximo 2.0.docx* in `guidelines/`, or point
   `DAMEN_GUIDELINES_PATH` at it. Without it the app uses the built-in rule
   summary in `agent/guidelines.py`. `/api/health` shows
   `guidelines_docx_loaded`.
6. **Optional, for scanned manuals:** `winget install UB-Mannheim.TesseractOCR`.
   It is found automatically.
7. **Run:**
   ```powershell
   .venv\Scripts\python.exe server.py
   ```
   Open <http://127.0.0.1:7860>. Try **Demo** first (free), then **Live** with
   a small manual. Stop with **Ctrl + C**. Restart after changing Python code or
   `.env`. Front-end changes only need a browser refresh, because file links
   are version-stamped.
8. **Test:**
   ```powershell
   .venv\Scripts\python.exe -m pytest tests -q
   ```
   All tests should pass offline. `scripts/test_live_extract.py` is a manual
   end-to-end smoke test against a running server; it makes real (paid) calls.
9. **Command line, without the UI:**
   ```powershell
   python run_agent.py --manuals input/manuals/ --vessel "Test vessel" --preparer "Name"
   python run_agent.py --dry-run --vessel "Test vessel"   # no Azure
   ```

---

## 8. Configuration that matters

The full list, with comments, is in `.env.example`. All settings are read
once at start-up by `agent/config.py`, so restart after changing them. These
are the ones a maintainer touches:

| Setting | Local | Azure | Purpose |
|---|---|---|---|
| `AZURE_OPENAI_API_KEY` / `_ENDPOINT` / `_DEPLOYMENT` | `.env` | App Settings | The model connection |
| `AZURE_OPENAI_MAX_TOKENS` | 16384 | 16384 | Output ceiling. Too low silently loses jobs |
| `AMD_MAX_COST_USD` | small | set | Hard spend cap per run |
| `AMD_MAX_WORKERS` | 4 | 1–2 | Manuals processed in parallel |
| `AMD_ENABLE_DOCLING` | true (if installed) | **false** | Heavy table model |
| `AMD_CACHE_ENABLED` | true | true | Reuse AI answers |
| `AMD_OUTPUT_DIR` | default `output/sessions` | recommend a folder under `/home` *outside* `wwwroot` | Where job plans and history persist |
| `DAMEN_GUIDELINES_PATH` | `guidelines/` | path to the uploaded `.docx` | Official rule text |
| `AMD_INCLUDE_LOTO`, `AMD_EMBED_FIGURES`, `AMD_EMBED_PAGE_RENDERS` | defaults | defaults | Content switches for the job plans |

---

## 9. Run, monitor and debug

- **Health:** `GET /api/health`, locally or at
  `https://<app>.azurewebsites.net/api/health`. It shows whether Azure is
  configured, the deployment name, which optional parts are active, the cache
  and the worker count. The same block is logged at every start-up.
- **Logs:**
  - `logs/server_err.log` (rotating). On Azure, use App Service → *Log stream*.
  - Reviewer edits go to `logs/feedback.jsonl`, which also feeds
    `GET /api/feedback/summary`.
- **Slow or "frozen" extraction:** the progress text names the stage. The table
  in `docs/AZURE_APP_SERVICE.md` maps each message to its cause (Docling,
  pdfplumber, image rendering, waiting on Azure).
- **Wrong output:** first look in `.cache/amd/` for the raw AI answer, the
  newest file at that time. It shows whether the AI or the post-processing
  produced the error. Replaying a cached answer offline is free, so most fixes
  can be developed and tested without new AI spend.

---

## 10. Deploying to Azure

Deployment uses the **VS Code Azure App Service extension**; the az CLI is
not required. The target app and the upload exclusions are already in
`.vscode/settings.json` (`appService.defaultWebAppToDeploy`,
`appService.zipIgnorePattern`).

**One-time App Service configuration** (Portal → the *AMD* web app):

- **Startup Command:** `bash /home/site/wwwroot/startup.sh`. This runs one
  worker; more breaks session polling (see §11).
- **App Settings:**
  - the three `AZURE_OPENAI_*` values
  - `SCM_DO_BUILD_DURING_DEPLOYMENT=true` (installs `requirements.txt`)
  - `AMD_ENABLE_DOCLING=false`
  - `AMD_MAX_WORKERS=1` or `2`
  - `WEBSITES_CONTAINER_START_TIME_LIMIT=600`
  - optionally `AMD_OUTPUT_DIR`, `AMD_MAX_COST_USD`, `DAMEN_GUIDELINES_PATH`
- **Always On** must be on, otherwise idle unloading kills running extractions.
- **Plan:** B1 is the minimum, and only without Docling.

**Every deployment:**

1. Run the tests locally; all must pass.
2. **Move `.env` out of the project folder.** The ignore list excludes it, but
   on 14 Oct 2026 an earlier version of the extension uploaded it anyway. Then
   review what will be uploaded: no `.env`, `output/`, `logs/`, `.cache/`,
   `input/manuals/` (licensed supplier documents), `tests/` or `scripts/`.
3. In VS Code: Azure panel → App Service → **AMD** → *Deploy to Web App…* →
   select the project folder. App Service (Oryx) installs `requirements.txt`
   during the build.
4. Move `.env` back. Open `/api/health` and confirm `azure_configured: true`
   and the expected deployment name. Then run one Demo extraction and, if
   needed, one small Live extraction.

Note: `docs/AZURE_APP_SERVICE.md` still shows az-CLI commands and describes
generated output as temporary. Output is now durable (`AMD_OUTPUT_DIR`), and
the extension route above is the one in use.

---

