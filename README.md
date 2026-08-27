# Damen AMD — Preventive Maintenance Job Plan Agent

Reads supplier PDF manuals, uses Azure OpenAI (GPT-4.1) to extract every
preventive maintenance job, and generates per-job Damen Maximo job plans —
one Word `.docx` + one Maximo HTML long-description — in seconds.

Detailed functional documentation is available in `USE_CASE_AND_USABILITY_GUIDE.md`.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│  INPUTS                                                             │
│  ┌─────────────────────────┐   ┌──────────────────────────────┐    │
│  │ vessel_components.xlsx  │   │  Supplier PDFs / TXT manuals │    │
│  │ (optional, component    │   │  (one or many — complementary│    │
│  │  register with tags)    │   │   manuals are synthesised)   │    │
│  └────────────┬────────────┘   └──────────────┬───────────────┘    │
└───────────────┼──────────────────────────────┼────────────────────┘
                │                              │
                ▼                              ▼
         ┌─────────────┐              ┌──────────────────────────┐
         │  STEP 1     │              │  STEP 2                  │
         │  Parse      │─────────────▶│  Analyse Manuals (AI)    │
         │  Excel      │  component   │                          │
         │             │  context     │  • pdfplumber extraction │
         └─────────────┘              │  • Table detection       │
                                      │  • Smart page selection  │
                                      │  • GPT-4.1 PM extraction │
                                      │  • Cross-manual synthesis│
                                      └─────────────┬────────────┘
                                                     │  PMSection[]
                                                     ▼
                                      ┌──────────────────────────┐
                                      │  jobplans.py             │
                                      │                          │
                                      │  Per job:                │
                                      │  • Word .docx            │
                                      │    (Damen template)      │
                                      │  • Maximo HTML           │
                                      │    (long-description)    │
                                      └─────────────┬────────────┘
                                                     │
                                                     ▼
                                      ┌──────────────────────────┐
                                      │  STEP 4                  │
                                      │  Full HTML review doc    │
                                      │  (cover + all jobs +     │
                                      │   side nav, self-        │
                                      │   contained)             │
                                      └──────────────────────────┘
```

---

## Key Capabilities

- **Per-job granularity** — each maintenance interval becomes its own job plan (not a per-equipment bundle)
- **Table-aware extraction** — maintenance schedules stored in PDF tables are read via `extract_tables()` and appended as pipe-delimited `[TABLE DATA]` blocks before being sent to the AI
- **Smart page selection** — pages are scored by PM-keyword density and English-language presence; non-English duplicates and irrelevant pages are dropped to stay within the 60 k-character context window
- **Cross-manual synthesis** — when multiple manuals are uploaded, components appearing in more than one manual get a dedicated AI merge call that reconciles conflicting information and combines procedures from complementary documents
- **Damen Maximo template compliance** — every output field matches the official Damen job-plan template: Jobplan section (Title, Duration, Classification, Criteria, Labor), Master PM section (Work Type, Job Type, Interval, Running hours, Initial), References, and the Long Description block (Warning → Cautions → Notes → Procedure → Damen Recommendation → Damen Clarification → Spare parts)
- **Two run modes** — component-list mode (Excel provided: AI is constrained to listed components) and auto-discovery mode (no Excel: AI identifies every piece of equipment in the manuals)
- **Human-in-the-loop** — extracted jobs are shown in a review/edit table before documents are finalised; any cell can be edited and job plans rebuilt without re-running the AI
- **Self-contained outputs** — every HTML file embeds the Damen logo and all assets as base64; no server or CDN needed

---

## Project Structure

```
damen_amd_agent 2/
├── run_agent.py                  ← CLI entry point (batch / scripting)
├── server.py                     ← FastAPI backend + web UI host (primary entry point)
├── requirements.txt
├── .gitignore
│
├── agent/
│   ├── __init__.py
│   ├── guidelines.py             ← Field-by-field extraction rules for the AI
│   ├── jobplans.py               ← Per-job .docx + Maximo HTML generation
│   ├── step1_parse_excel.py      ← Reads vessel component register (Excel)
│   ├── step2_analyze_manuals.py  ← AI extraction + cross-manual synthesis
│   ├── step3_generate_jobplan.py ← Legacy full-manual .docx (used by step4)
│   └── step4_convert_html.py     ← Full self-contained HTML review document
│
├── assets/
│   └── damen_logo.png            ← Damen logo (embedded base64 in all outputs)
│
├── templates/
│   └── Maximo Job description Template v0.3.dotx   ← Official Damen Word template
│                                                       (loaded as style base for .docx output)
│
├── input/
│   ├── vessel_components.xlsx    ← Your component register (optional)
│   └── manuals/                  ← Supplier PDFs go here
│
├── output/                       ← All generated files (auto-created)
│
├── scripts/
│   ├── create_sample_excel.py    ← Generate a demo vessel_components.xlsx
│   └── create_sample_manuals.py  ← Generate demo supplier PDFs for testing
│
├── logs/                         ← Server and debug logs
│
└── web/
    └── index.html                ← Frontend for the FastAPI server (server.py)
```

---

## Entry Points

### 1. Web UI (Damen logo) — `server.py` + `web/index.html` (recommended)

```bash
pip install -r requirements.txt
python server.py
# → http://127.0.0.1:7860
```

**Workflow:**
1. Upload one or more supplier manuals (PDF/TXT)
2. Fill in **Vessel name** and **Prepared by**
3. Click **Extract Jobs from Manual**
4. Review/edit jobs in **Step 2**
5. Generate Word docs in **Step 3**
6. Approve and export Maximo HTML/ZIP in **Step 4**

### 2. CLI — `run_agent.py`

```bash
# Full run against real manuals
python run_agent.py \
    --vessel "MV Anchor Handler 2024" \
    --preparer "F. Bonet Pinheiro, AMD" \
    --manuals input/manuals/ \
    --output output/

# Dry run (no API key needed)
python run_agent.py --dry-run --vessel "MV Test Vessel"
```

### 3. FastAPI REST API — `server.py`

Three-step human-in-the-loop flow:

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/extract` | POST | Upload manuals → returns extracted job list for user review |
| `/api/generate-docs` | POST | Approve selected jobs → generates Word `.docx` files |
| `/api/generate-html` | POST | Confirm docs → generates Maximo HTML + ZIP bundle |
| `/api/file/{sid}/{name}` | GET | Download a generated file |

```bash
python server.py
# → http://127.0.0.1:7860
```

---

## Configuration

Set these environment variables (or provide the Azure key directly in the web UI):

| Variable | Description |
|----------|-------------|
| `AZURE_OPENAI_API_KEY` | Azure OpenAI API key |
| `AZURE_OPENAI_ENDPOINT` | Azure OpenAI endpoint URL |
| `AZURE_OPENAI_DEPLOYMENT` | Deployment name (default: `gpt-4.1`) |

---

## Input Formats

### Vessel Components Excel (optional)

When provided, the AI is constrained to the listed components — reducing hallucination risk. Flexible column name matching:

| Field | Accepted column names |
|-------|-----------------------|
| Tag number | Tag Number, Tag, Asset Tag, ID |
| Component name | Component Name, Name, Description |
| Supplier | Supplier, Manufacturer, Vendor |
| System type | System Type, System, Category |
| Model | Model, Part No., Model Number |

### Supplier Manuals

Place PDFs in `input/manuals/` (or drag them into the web UI). The agent:

1. Extracts full text via `pdfplumber` — respects column layout, handles multi-column pages
2. Extracts tables via `extract_tables()` — appended as pipe-delimited `[TABLE DATA]` blocks (critical for interval schedules)
3. Falls back to a `.txt` sidecar file if the PDF has no text layer
4. Scores each page by PM-keyword density + English-language markers; greedily fills the 60 k-character context budget with the highest-scoring pages (always keeping the first 3 pages for TOC/intro)
5. Sends the selected text to GPT-4.1 with detailed field-by-field extraction rules

**Multiple manuals for the same component:** upload them all together — the cross-manual synthesis pass detects overlapping equipment and merges the procedures, filling gaps in one document with content from another.

**Scanned PDFs (no text layer):** run through OCR first:
```bash
pip install ocrmypdf
ocrmypdf scanned.pdf output_with_text.pdf
```

---

## Output Files

### Per-job `.docx` — Damen Maximo job plan

Fully formatted Word document matching the official Damen template:

- **Jobplan section** — Title, Duration (2×), Classification, Criteria, Labor
- **Master PM section** — Work Type, Job Type, Interval (calendar + running hours), Initial
- **References section** — source manual filename(s)
- **Long description** — blue-headed sections: Procedure title → DAMEN General Warning → Warning → Cautions → Notes → Procedure (numbered) → Damen Recommendation → Damen Clarification → Spare parts / Special tools table

The `.docx` is generated from `templates/Maximo Job description Template v0.3.dotx` as a style base so Damen Word styles carry through.

### Per-job Maximo `.html` — long-description paste

The long-description block only, inline-styled for direct copy-paste into the Maximo job plan "long description" field. Self-contained — no external CSS.

### `index.html` — clickable job plan index

Lists all generated job plans with document number, title, equipment tag, interval, step count, and links to the `.docx` and `.html` for each.

### `job_plans.zip` — download bundle

ZIP containing every `.docx`, every Maximo `.html`, and `index.html`.

---

## How the AI Extraction Works (Step 2)

```
For each manual:
  1. Extract text + tables with pdfplumber
  2. Score pages → select highest-PM-density English pages (≤ 60 k chars)
  3. Call GPT-4.1 with field-by-field extraction rules (guidelines.py)
     → Returns one JSON object per maintenance job
  4. Parse and validate JSON → PMSection dataclass per job

If multiple manuals uploaded:
  5. Group PMSections by component (tag in component-list mode, name in auto mode)
  6. For each component appearing in > 1 manual:
     → Call GPT-4.1 with all sections as input
     → Synthesise into a single merged set (best procedure + all intervals)
```

**Extraction rules enforced by `agent/guidelines.py`:**

| Field | Rule |
|-------|------|
| Title | Action verb + object (≤ 60 chars), no interval in title |
| Duration | Only when explicitly stated in the manual; `""` otherwise — never estimated from step count |
| Interval | Full mapping: Daily/Weekly/Monthly/Annually/Quarterly/Biannually, plus running-hour variants; `"As Required"` when not specified |
| Tasks | Verbatim from manual; table rows are valid steps; figure references preserved |
| Labor | OLM-CHIEF (engineering), OLM-DECK (deck/safety), ILM-SHORE, DLM-EXTERNAL |
| Criteria | Sailing / In port / Docking / Stored |
| Work Type | PM (physical), CERT (certificate produced), IN (observe/measure only) |
| Safety notes | Job-specific hazards only; `""` for routine tasks |
| Spare parts | Description + quantity; quantity 0 = conditional or special tool |

---

## Customisation

### Change the AI model / deployment
Set `AZURE_OPENAI_DEPLOYMENT` environment variable, or edit the default in
`agent/step2_analyze_manuals.py`:
```python
AZURE_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1")
```

### Modify extraction rules
Edit `agent/guidelines.py` — field-by-field instructions are clearly separated and
commented. Changes take effect immediately on the next run.

### Word template styling
All explicit styling is in `agent/jobplans.py`:
```python
DAMEN_BLUE   = RGBColor(0x00, 0x35, 0x80)
HEADING_BLUE = RGBColor(0x2E, 0x74, 0xB5)
HEADER_BG    = "D9D9D9"
```
The official Damen `.dotx` template is loaded as a style base — update
`templates/Maximo Job description Template v0.3.dotx` to propagate template-level changes.

---

## Troubleshooting

| Problem | Fix |
|---------|-----|
| `No text extracted from PDF` | Add a `.txt` sidecar file alongside the PDF, or pre-process with `ocrmypdf` |
| No PM jobs found | The manual may be non-English or purely image-based; check `logs/` for page selection details |
| Interval left blank | Ensure the manual's maintenance schedule is in a table — the agent will detect `[TABLE DATA]` blocks |
| Duration wrong | Duration is only filled when explicitly stated in the manual; estimate it manually in Maximo |
| Azure auth error | Check `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_ENDPOINT` environment variables |
| `docx` style error | Ensure `python-docx ≥ 0.8.11` and the `.dotx` template file is present in `templates/` |

---

## Human-in-the-Loop Review

All outputs are **drafts** — review before activating in Maximo.

Recommended workflow:
1. Run the agent → review the **Review & Edit** tab for obvious errors (wrong title, missing steps)
2. Open `index.html` in the ZIP for a quick side-by-side overview of all jobs
3. Open each `.docx` in Word — add comments, track changes, verify source manual references
4. Enter approved job plans into Maximo (copy the `.html` content into the long-description field)
5. Get sign-off from the Chief Engineer / Superintendent before activating
