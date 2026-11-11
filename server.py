"""
server.py
=========
FastAPI backend for the Damen AMD Job Plan Agent web app.

Human-in-the-loop flow (3 steps):

  POST /api/extract        (multipart: files, vessel, preparer, docnum, dry_run, api_key)
                           → extract PM jobs from manuals, return job list for user review.

  POST /api/generate-docs  (JSON: {session, approved_indices})
                           → generate Word .docx for approved jobs only, return doc list.

  POST /api/generate-html  (JSON: {session})
                           → generate Maximo HTML + ZIP after user approves the docs.

  GET  /api/file/{sid}/{name}  → download a generated file (zip / docx / html).

Run:
    pip install -r requirements.txt
    python server.py            # → http://127.0.0.1:7860

────────────────────────────────────────────────────────────────────────────
HOW A RUN FLOWS THROUGH THIS FILE
────────────────────────────────────────────────────────────────────────────
  Browser (web/index.html + web/app.js)            server.py
  ─────────────────────────────────────            ─────────
  1. Upload manuals, click Extract  ──POST /api/extract──►  save uploads to a temp
                                                            dir, start a background
                                                            thread (_bg) that calls
                                                            agent.step2 ...auto(),
                                                            return {session} at once
  2. Poll every ~2 s               ──GET /api/status/{sid}─► _PROGRESS[sid]
     (optional Stop button)        ──POST /api/cancel/{sid}► sets a threading.Event
     When status == "done", the response holds the job list for review.
  3. Review / edit / approve jobs  ──POST /api/generate-docs► apply edits, then
                                                            agent.jobplans.bundle_docx_only()
     Edits are also sent to        ──POST /api/feedback────► logs/feedback.jsonl +
                                                            agent.feedback_patch store
  4. Approve the Word docs         ──POST /api/generate-html► agent.jobplans.finalize_html()
                                                            → HTML + index + ZIP,
                                                            appended to history.jsonl
  5. Download                      ──GET /api/file/{sid}/{name}

  Other endpoints:
    GET /                         serves web/index.html
    GET /api/health               runtime report (which optional parts are active)
    GET /api/history              past exports (from <output_dir>/history.jsonl)
    GET /api/manual/{sid}/{name}  re-serves an uploaded PDF for side-by-side viewing
    GET /api/feedback/summary     aggregate stats over logs/feedback.jsonl
    /web/*, /assets/*             static files (JS, CSS, logo)

STATE (all in memory — this is why the app must run as ONE worker process)
    _PROGRESS[sid]  progress/status of an extraction, polled by the browser.
                    Keys starting with "_" are internal and never sent out.
    SESSIONS[sid]   created when an extraction finishes; holds the PMSection
                    list, approved jobs and output folder for steps 3–5.
    Both are dropped after 24 h by _session_cleanup_loop(). A server restart
    loses in-flight sessions, but generated files survive on disk.

FILES ON DISK
    <temp>/damen_<sid>_*/manuals/   uploaded manuals (deleted with the session)
    output/sessions/<date>_<vessel>_<sid>/  generated .docx / .html / ZIP (durable;
                                    location set by AMD_OUTPUT_DIR, pruned to
                                    AMD_OUTPUT_KEEP_RUNS folders)
    output/sessions/history.jsonl  one line per completed export
    logs/server_err.log            rotating server log
    logs/feedback.jsonl            reviewer edits / rejections

DEMO vs LIVE
    The UI's Demo mode (dry_run=true) skips Azure entirely and returns three
    hard-coded separator jobs from _dry_run_sections() — useful for trying the
    workflow without an API key or cost.
"""

import os
import sys
import uuid
import json
import copy
import shutil
import tempfile
import threading
import time
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Optional

# Load .env BEFORE importing the agent package, because agent.config reads the
# environment once at import time.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.step2_analyze_manuals import (
    extract_pm_sections_auto, PMSection, USAGE, set_cost_budget, CostLimitExceeded,
    ExtractionCancelled, _system_prompt_tokens, _find_tesseract, steps_from_text,
)
from agent.config               import CONFIG
from agent.jobplans              import bundle_docx_only, finalize_html
from agent.combine               import combine_sections, interval_options
from agent.feedback_patch        import get_patch_store

def _resolve_log_dir() -> str:
    """Return a writable directory for logs, preferring the project folder.

    On Azure App Service the site root can be mounted read-only (this is what
    WEBSITE_RUN_FROM_PACKAGE=1 does, and several deployment paths set it for
    you). Creating the log directory unconditionally at import time therefore
    crashed the app before it could serve a single request. Fall back to the
    system temp directory instead of refusing to start.
    """
    preferred = os.environ.get("AMD_LOG_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "logs")
    for candidate in (preferred, os.path.join(tempfile.gettempdir(), "damen_amd_logs")):
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, ".write_test")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.unlink(probe)
            return candidate
        # Deliberately broad: a read-only mount raises OSError, but a malformed
        # AMD_LOG_DIR raises ValueError. Neither is a reason to refuse to start.
        except Exception:
            continue
    return ""      # no writable location — console logging only


_log_dir = _resolve_log_dir()
_log_file = os.path.join(_log_dir, "server_err.log") if _log_dir else ""
_FEEDBACK_PATH = os.path.join(_log_dir, "feedback.jsonl") if _log_dir else ""

_log_fmt = logging.Formatter("%(levelname)s %(message)s")
logging.root.setLevel(logging.INFO)

# The pipeline logs plenty of non-ASCII (arrows, check marks, accented supplier
# names). A Windows console defaults to cp1252 and raises UnicodeEncodeError on
# them — from inside the startup hook, which stops uvicorn serving at all.
# Degrade unencodable characters instead of failing.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:       # not all streams support reconfigure
    pass

# Console handler FIRST and unconditionally. Managed hosts (Azure App Service
# Log Stream, container platforms) capture stdout — logging only to a file
# inside the site root made the app look completely silent to them, which is
# exactly the situation where you most need the logs.
_sh = logging.StreamHandler(sys.stdout)
_sh.setLevel(logging.INFO)
_sh.setFormatter(_log_fmt)
logging.root.addHandler(_sh)

if _log_file:
    try:
        # Rotate: an unbounded log fills the disk on a long-running host and
        # makes the file useless to read.
        from logging.handlers import RotatingFileHandler
        _fh = RotatingFileHandler(_log_file, maxBytes=5_000_000, backupCount=3,
                                  encoding="utf-8")
        _fh.setLevel(logging.INFO)
        _fh.setFormatter(_log_fmt)
        logging.root.addHandler(_fh)
    except OSError:
        _log_file = ""

# Now that INFO goes to stdout, the HTTP client libraries would log a line per
# API call into the host's log stream. Keep them at WARNING so the stream stays
# readable — and so request URLs are not echoed into shared platform logs.
for _noisy in ("httpx", "httpcore", "openai", "urllib3", "docling", "PIL"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

logger = logging.getLogger("server")
if not _log_dir:
    logger.warning("No writable log directory — logging to console only. "
                   "Feedback capture is disabled.")

HERE        = os.path.dirname(os.path.abspath(__file__))
WEB_DIR     = os.path.join(HERE, "web")
MANUAL_EXTS = (".pdf", ".txt", ".docx")   # .doc is rejected with advice
EXCEL_EXTS  = (".xlsx", ".xlsm", ".xls", ".csv")

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Log which optional components are active, once, at startup.

    Uses the lifespan API rather than the deprecated @app.on_event("startup").
    """
    _log_runtime()
    yield


app = FastAPI(title="Damen AMD Job Plan Agent", lifespan=_lifespan)

# session_id → {out_dir, workdir, sections, approved_sections, plans_meta,
#               vessel, preparer, prefix, mode, n_manuals, _created_at}
SESSIONS: dict[str, dict] = {}

# session_id → {status: "running"|"done"|"error", msg: str, result: dict|None}
_PROGRESS: dict[str, dict] = {}

_SESSION_TTL_SECONDS = 86400  # 24 hours

# USAGE is a process-wide tracker. Resetting it unconditionally at the start of
# every extraction meant a second run wiped the first run's token counts and
# budget progress mid-flight. Only reset when nothing else is in flight, and
# always report each run's own delta.
_USAGE_GUARD = threading.Lock()
_ACTIVE_EXTRACTIONS = 0


def _begin_usage_window(budget: float) -> dict:
    """Start a run's cost window and return its baseline usage snapshot."""
    global _ACTIVE_EXTRACTIONS
    with _USAGE_GUARD:
        if _ACTIVE_EXTRACTIONS == 0:
            USAGE.reset()
        _ACTIVE_EXTRACTIONS += 1
        set_cost_budget(budget)
        return USAGE.snapshot()


def _end_usage_window() -> None:
    """Mark a run's cost window as finished (pairs with _begin_usage_window)."""
    global _ACTIVE_EXTRACTIONS
    with _USAGE_GUARD:
        _ACTIVE_EXTRACTIONS = max(0, _ACTIVE_EXTRACTIONS - 1)


def _usage_delta(baseline: Optional[dict]) -> dict:
    """Usage attributable to this run (total minus the baseline it started from)."""
    now = USAGE.snapshot()
    if not baseline:
        return now
    for key in ("api_calls", "prompt_tokens", "completion_tokens", "total_tokens"):
        now[key] = max(0, now[key] - baseline.get(key, 0))
    now["estimated_cost_usd"] = round(
        max(0.0, now["estimated_cost_usd"] - baseline.get("estimated_cost_usd", 0.0)), 4)
    return now


def _set_progress(sid: str, **fields) -> None:
    """Replace a session's public progress fields, preserving internal bookkeeping.

    Keys starting with '_' (workdir, created_at) are owned by the cleanup thread
    and must survive every status transition.
    """
    prev = _PROGRESS.get(sid, {})
    internal = {k: v for k, v in prev.items() if k.startswith("_")}
    _PROGRESS[sid] = {**internal, **fields}


_HISTORY_PATH = os.path.join(CONFIG.output_dir, "history.jsonl")
_HISTORY_LOCK = threading.Lock()


def _slug(text: str, maxlen: int = 40) -> str:
    """Filesystem-safe fragment of a vessel name for the output folder name."""
    import re as _re
    s = _re.sub(r"[^A-Za-z0-9._-]+", "-", (text or "").strip()).strip("-")
    return (s[:maxlen] or "vessel")


def _durable_out_dir(sid: str, vessel: str) -> str:
    """Directory that keeps a run's generated job plans after the session ends.

    Output previously lived in a temp directory with a 24-hour TTL, so download
    links broke on restart and there was no record of what had been produced.
    The folder name carries date and vessel so it is readable on disk.
    """
    name = f"{date.today().strftime('%Y%m%d')}_{_slug(vessel)}_{sid}"
    path = os.path.join(CONFIG.output_dir, name)
    os.makedirs(path, exist_ok=True)
    return path


def _find_out_dir(sid: str) -> Optional[str]:
    """Locate a past run's output folder by session id, without a live session."""
    try:
        for entry in os.listdir(CONFIG.output_dir):
            if entry.endswith("_" + sid):
                full = os.path.join(CONFIG.output_dir, entry)
                if os.path.isdir(full):
                    return full
    except OSError:
        pass
    return None


def _record_history(entry: dict) -> None:
    """Append one completed export to the durable history log."""
    try:
        os.makedirs(CONFIG.output_dir, exist_ok=True)
        with _HISTORY_LOCK:
            with open(_HISTORY_PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("Could not record run history: %s", exc)


def _read_history(limit: int = 100) -> list[dict]:
    """Most recent completed exports, newest first."""
    if not os.path.isfile(_HISTORY_PATH):
        return []
    rows: list[dict] = []
    try:
        with open(_HISTORY_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return list(reversed(rows))[:limit]


def _prune_old_runs() -> None:
    """Keep the output directory bounded (oldest folders removed first)."""
    keep = CONFIG.output_keep_runs
    if not keep:
        return
    try:
        dirs = [os.path.join(CONFIG.output_dir, d)
                for d in os.listdir(CONFIG.output_dir)]
        dirs = [d for d in dirs if os.path.isdir(d)]
    except OSError:
        return
    if len(dirs) <= keep:
        return
    for path in sorted(dirs, key=lambda p: os.path.getmtime(p))[:len(dirs) - keep]:
        shutil.rmtree(path, ignore_errors=True)
        logger.info("Pruned old run output: %s", os.path.basename(path))


def _save_upload(upload, dest: str) -> Optional[int]:
    """Stream an upload to disk, aborting if it exceeds the configured limit.

    Returns the byte count, or None when the limit was exceeded (the partial
    file is removed). Checked while streaming rather than after, so an oversized
    upload cannot fill the disk before being rejected.
    """
    limit = CONFIG.max_upload_mb * 1024 * 1024 if CONFIG.max_upload_mb else 0
    written = 0
    try:
        with open(dest, "wb") as fh:
            while True:
                chunk = upload.file.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if limit and written > limit:
                    fh.close()
                    try:
                        os.unlink(dest)
                    except OSError:
                        pass
                    return None
                fh.write(chunk)
    except Exception:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise
    return written


def _discard_workdir(workdir: str) -> None:
    """Best-effort removal of a session's temp directory."""
    if workdir and os.path.isdir(workdir):
        try:
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass


def _session_cleanup_loop():
    """Background thread: evict sessions older than TTL and clean their temp dirs."""
    while True:
        time.sleep(3600)  # check every hour
        cutoff = time.time() - _SESSION_TTL_SECONDS
        expired = [
            sid for sid, s in list(SESSIONS.items())
            if s.get("_created_at", 0) < cutoff
        ]
        for sid in expired:
            sess = SESSIONS.pop(sid, None)
            _PROGRESS.pop(sid, None)
            if sess:
                # Only the temp workdir (uploaded manuals) is reclaimed here.
                # Generated job plans live in the durable output directory and
                # are pruned by count, not by session TTL.
                _discard_workdir(sess.get("workdir", ""))
            logger.info("Session %s expired and cleaned up.", sid)

        # Failed / abandoned extractions never create a SESSIONS entry, so their
        # progress record and temp dir would otherwise be retained forever.
        for sid, state in list(_PROGRESS.items()):
            if sid in SESSIONS:
                continue
            if state.get("_created_at", 0) >= cutoff:
                continue
            _PROGRESS.pop(sid, None)
            _discard_workdir(state.get("_workdir", ""))
            logger.info("Orphaned extraction %s cleaned up.", sid)


# Started at import time; daemon=True means it dies with the server process.
threading.Thread(target=_session_cleanup_loop, daemon=True).start()


# ── Request models ────────────────────────────────────────────────────────────
# Pydantic models describing the JSON bodies the browser sends. FastAPI
# validates incoming requests against them and returns 422 on a mismatch.

class ApproveJobsBody(BaseModel):
    """Body of POST /api/generate-docs: which extracted jobs to keep, the
    reviewer's edits to them, and any jobs the reviewer typed in by hand."""
    session: str
    approved_indices: list[int]
    edits: dict = {}          # {str(original_index): {title, interval, labor, criteria, steps}}
    manual_jobs: list[dict] = []  # jobs added manually by the engineer in the UI
    combined_jobs: list["CombinedJob"] = []  # "Combine jobs" groups from the review screen

class CombinedJob(BaseModel):
    """One group from the review screen's "Combine jobs": the extracted jobs
    to merge into a single Maximo job plan (see agent/combine.py)."""
    indices: list[int]
    title: str = ""            # engineer-confirmed title; blank = suggested one
    procedure_title: str = ""
    interval: str = ""         # engineer's pick when the jobs differ; blank = first job's
    steps: str = ""            # engineer-edited merged steps, one per line; blank = as merged

class CombinePreviewBody(BaseModel):
    """Body of POST /api/combine-preview."""
    session: str
    indices: list[int]
    edits: dict = {}           # the review screen's unsaved-to-server edits

ApproveJobsBody.model_rebuild()

class FinalizeBody(BaseModel):
    """Body of POST /api/generate-html: just the session id."""
    session: str

class FeedbackEvent(BaseModel):
    """Body of POST /api/feedback: one reviewer edit or rejection of a job,
    sent by web/app.js. Feeds both logs/feedback.jsonl and the correction
    store that is replayed into future AI prompts."""
    session_id: str
    job_index: int
    component_tag: str
    source_manual: str
    interval_before: str = ""
    interval_after: str = ""
    confidence_before: float = 0.0
    grounding_verified: Optional[bool] = None
    judge_flags: list[str] = []
    fields_changed: list[str] = []
    was_rejected: bool = False
    # Why a job was rejected — the strongest correction signal available, and
    # previously discarded entirely because rejections were never reported.
    rejection_reason: str = ""
    job_title: str = ""
    # before/after for every corrected field, not only the interval, so title,
    # step and safety corrections can be replayed into future extractions too.
    corrections: dict = {}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _inner_html(path: str) -> str:
    """Return just the Maximo-pasteable part of a generated .html file (between
    the 'COPY FROM HERE' / 'COPY TO HERE' comments) for the in-page preview."""
    try:
        txt = open(path, encoding="utf-8").read()
    except Exception:
        return "<p>Preview unavailable.</p>"
    i = txt.find("COPY FROM HERE")
    j = txt.find("-->", i) + 3 if i != -1 else 0
    k = txt.find("<!-- ", j)
    return txt[j:k].strip() if (i != -1 and k != -1) else txt


def _dry_run_sections(manual_name: str) -> list[PMSection]:
    """Three fixed example jobs used by Demo mode — no AI call, no cost.
    Whatever manual was uploaded, these same separator jobs are returned."""
    jobs = [
        dict(title="Drain Separator Manually", proc="Drain Condensate from Separator",
             interval="1 Day(s)", labor="OLM - CHIEF", criteria="Sailing", duration="0.1 hours",
             source_pages="12",
             steps=["Drain centrifugal separator manually by unscrewing the valve. In case of "
                    "an auto drain system see the respective manual.",
                    "Allow condensate to fully discharge.", "Re-tighten the valve."],
             safety="", work_type="PM"),
        dict(title="Inspect Separator Seals", proc="Inspect Separator Seals",
             interval="Every 250 running hours", labor="OLM - CHIEF", criteria="Sailing",
             duration="0.5 hours", source_pages="23-25",
             steps=["Stop and isolate the separator.", "Inspect the seals for wear and leakage.",
                    "Replace seals if damaged.", "Record findings in the maintenance log."],
             safety="Isolate the equipment before opening.", work_type="PM"),
        dict(title="Annual Separator Overhaul", proc="Annual Overhaul", interval="Annually",
             labor="OLM - CHIEF", criteria="In port", duration="3 hours", source_pages="47",
             steps=["Open the separator housing.", "Clean all internal components.",
                    "Replace wear parts as per the spare-parts list.",
                    "Reassemble and function-test the separator."],
             safety="Hot-work permit required if applicable.", work_type="PM"),
    ]
    return [PMSection(
        component_tag="SEP-01", component_name="Static Separator", supplier="Hypersep",
        source_manual=manual_name, section_title=j["proc"], interval=j["interval"],
        tasks=j["steps"], safety_notes=j["safety"], tools_required="",
        estimated_duration=j["duration"], raw_excerpt="[DRY RUN]", title=j["title"],
        procedure_title=j["proc"], labor=j["labor"], criteria=j["criteria"],
        work_type=j["work_type"], source_pages=j.get("source_pages", "")) for j in jobs]


def _low_confidence_fields(sec: PMSection) -> list[str]:
    """Fields the engineer should verify against the manual before approving.

    Every entry corresponds to a concrete weakness in the extraction, so the
    'Verify' filter in the review UI only surfaces jobs that genuinely need a
    second look:
      interval  — no verbatim interval quote, or the value is unschedulable
      tasks     — one-step procedure, or the quotes could not be grounded
      duration  — guidelines say only fill when explicitly stated; the model
                  sometimes estimates it anyway
      source    — no traceable page reference back into the manual
    """
    flags: list[str] = []
    excerpts = getattr(sec, "field_excerpts", {}) or {}

    if not excerpts.get("interval") or sec.interval in ("As Required", "", "Unspecified"):
        flags.append("interval")
    if len(sec.tasks) <= 1 or getattr(sec, "grounding_verified", None) is False:
        flags.append("tasks")
    if sec.estimated_duration:
        flags.append("duration")
    if not (getattr(sec, "source_pages", "") or ""):
        flags.append("source")
    # An interval outside the Maximo value list (e.g. a manual that says
    # "every 3000 hours") is kept rather than mangled, but Maximo will not
    # accept it as-is, so the engineer has to map it before import.
    from agent.step2_analyze_manuals import is_maximo_interval
    if sec.interval and not is_maximo_interval(sec.interval) and "interval" not in flags:
        flags.append("interval_not_maximo")
    return flags


def _section_to_job_summary(i: int, sec: PMSection) -> dict:
    """Compact dict shown to the user for review.

    This is the JSON shape web/app.js renders in the review table. `index` is
    the job's position in SESSIONS[sid]["sections"]; the browser sends it back
    in approved_indices / edits so the server knows which job is meant.
    """
    spare = getattr(sec, "spare_parts", []) or []
    return {
        "index": i,
        "tag": sec.component_tag,
        "component": sec.component_name,
        "title": sec.title or sec.section_title,
        "interval": sec.interval,
        "labor": sec.labor,
        "criteria": sec.criteria,
        "work_type": getattr(sec, "work_type", "PM"),
        "n_steps": len(sec.tasks),
        "tasks": list(sec.tasks),
        # ── detailed fields ──────────────────────────────────
        "safety_notes":  sec.safety_notes or "",
        "cautions":      getattr(sec, "cautions", "") or "",
        "notes":         getattr(sec, "notes", "") or "",
        "tools_required": sec.tools_required or "",
        "spare_parts":   spare,
        "source_pages":   getattr(sec, "source_pages", "") or "",
        "field_pages":    getattr(sec, "field_pages", {}) or {},
        "field_excerpts": getattr(sec, "field_excerpts", {}) or {},
        "raw_excerpt":    getattr(sec, "raw_excerpt", "") or "",
        # ── flags (keep for backward compat) ────────────────
        "has_warning":     bool(sec.safety_notes),
        "has_cautions":    bool(getattr(sec, "cautions", "")),
        "has_spare_parts": bool(spare),
        "source_manual":   sec.source_manual,
        "low_confidence":  _low_confidence_fields(sec),
        "grounding_verified": getattr(sec, "grounding_verified", None),
        "judge_flags":       getattr(sec, "judge_flags", []) or [],
        # ── extraction confidence (computed in step2, previously never sent) ──
        "confidence":        round(float(getattr(sec, "confidence", 0.0) or 0.0), 2),
        "confidence_reason": getattr(sec, "confidence_reason", "") or "",
        "needs_review":      bool(getattr(sec, "needs_review", False)),
        # ── Round 6 fields ───────────────────────────────────
        "step_types":        getattr(sec, "step_types", []) or [],
        # Hidden unless AMD_INCLUDE_LOTO: LOTO is covered by the Damen safety
        # guidelines, so the review screen does not tag jobs with it.
        "requires_isolation": bool(CONFIG.include_loto
                                   and getattr(sec, "requires_isolation", False)),
        "isolation_type":    getattr(sec, "isolation_type", "") or "",
        "phase_1_interval":  getattr(sec, "phase_1_interval", "") or "",
        "interval_conjunction": getattr(sec, "interval_conjunction", "") or "",
        "source_language":   getattr(sec, "source_language", "") or "",
        # Tables / drawings the procedure refers to (shown under ▾ Details).
        "tables":            list(getattr(sec, "tables", []) or []),
        "drawings":          [{"page": f.get("page"), "caption": f.get("caption", ""),
                               "after_step": f.get("after_step", 0)}
                              for f in (getattr(sec, "figure_b64", []) or []) if "caption" in f],
        # Titles of the jobs merged into this one ("Combine jobs"); [] otherwise.
        "combined_from":     list(getattr(sec, "combined_from", []) or []),
    }


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def index():
    """Serve the single-page web UI.

    app.js / app.css links get a ?v=<last-modified> stamp so a browser never
    pairs a new index.html with stale cached copies of them after an update
    (which showed half-built UI until the user hard-refreshed).
    """
    with open(os.path.join(WEB_DIR, "index.html"), encoding="utf-8") as f:
        html = f.read()
    for name in ("app.js", "app.css"):
        try:
            stamp = int(os.path.getmtime(os.path.join(WEB_DIR, name)))
        except OSError:
            continue
        html = html.replace(f'"/web/{name}"', f'"/web/{name}?v={stamp}"')
    return html


@app.post("/api/extract")
async def extract(
    files:            list[UploadFile] = File(default=[]),
    vessel:           str = Form(""),
    preparer:         str = Form(""),
    docnum:           str = Form(""),
    dry_run:          str = Form("true"),
    api_key:          str = Form(""),
    azure_endpoint:   str = Form(""),
    azure_deployment: str = Form(""),
    max_cost:         str = Form("0"),
):
    """Step 1: extract PM jobs from uploaded manuals and return them for user review.

    Returns immediately with {"session": sid, "status": "running"}. The real
    work runs in a background thread (_bg below) because extraction can take
    minutes; the browser polls GET /api/status/{sid} for progress and, at the
    end, the job list. Form fields left blank fall back to the .env values.
    An Excel register, if uploaded, is only used afterwards to report which
    listed components got no jobs ("not_covered") — extraction itself always
    runs in auto-discovery mode here.
    """
    sid     = uuid.uuid4().hex[:12]
    vessel_hint = (vessel or "").strip() or "vessel"
    workdir = tempfile.mkdtemp(prefix=f"damen_{sid}_")
    man_dir = os.path.join(workdir, "manuals"); os.makedirs(man_dir, exist_ok=True)
    # Generated job plans go to a durable folder, not the temp workdir: the
    # session's TTL and a server restart must not take the output with them.
    out_dir = _durable_out_dir(sid, vessel_hint)

    manuals: list[str] = []
    rejected: list[str] = []
    excel_path: str | None = None
    for up in files:
        name = os.path.basename(up.filename or "file")
        ext  = os.path.splitext(name)[1].lower()
        if ext in MANUAL_EXTS:
            path = os.path.join(man_dir, name)
            written = _save_upload(up, path)
            if written is None:
                _discard_workdir(workdir)
                raise HTTPException(
                    413,
                    f"{name} exceeds the {CONFIG.max_upload_mb} MB upload limit. "
                    "Split the manual or raise AMD_MAX_UPLOAD_MB on the server.")
            manuals.append(path)
        elif ext in EXCEL_EXTS:
            path = os.path.join(workdir, name)
            if _save_upload(up, path) is None:
                _discard_workdir(workdir)
                raise HTTPException(
                    413, f"{name} exceeds the {CONFIG.max_upload_mb} MB upload limit.")
            excel_path = path
        else:
            # Consume the body so FastAPI doesn't error, but remember the name:
            # silently discarding an upload leaves the user staring at
            # "please upload a manual" with a manual clearly attached.
            await up.read()
            rejected.append(name)

    if not manuals:
        detail = "Please upload at least one manual (PDF, DOCX or TXT)."
        if rejected:
            detail += (" These file(s) are not a supported manual format: "
                       + ", ".join(rejected) + ".")
            if any(r.lower().endswith(".doc") for r in rejected):
                detail += (" Legacy .doc files must be saved as .docx or PDF first.")
        raise HTTPException(400, detail)

    key      = (api_key or "").strip()          or os.environ.get("AZURE_OPENAI_API_KEY", "")
    endpoint = (azure_endpoint or "").strip()   or os.environ.get("AZURE_OPENAI_ENDPOINT", "")
    deploy   = (azure_deployment or "").strip() or os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1")

    asked_for_dry = str(dry_run).lower() in ("1", "true", "yes", "on")
    # Never silently downgrade an explicit Live request to demo data. Demo mode
    # returns three hardcoded separator jobs; served in response to "Live AI" on
    # a deployment with a missing credential, they look like genuine extraction
    # results and can be turned into job plans. Fail loudly instead.
    if not asked_for_dry and not (key and endpoint):
        missing = [n for n, v in (("AZURE_OPENAI_API_KEY", key),
                                  ("AZURE_OPENAI_ENDPOINT", endpoint)) if not v]
        raise HTTPException(
            400,
            "Live AI mode was requested but the Azure OpenAI credentials are not "
            f"configured on the server (missing: {', '.join(missing)}). Set them as "
            "application settings and restart, or switch to Demo mode. "
            "Check /api/health to see what the server has."
        )
    use_dry = asked_for_dry
    vessel   = vessel.strip()   or "[Vessel Name]"
    preparer = preparer.strip() or "AMD AI Agent"
    prefix   = docnum.strip()   or f"AMD-JP-{date.today().strftime('%Y%m%d')}"

    # _workdir / _created_at let the cleanup thread reclaim the temp directory
    # even when extraction fails before a SESSIONS entry is created.
    # _cancel lets POST /api/cancel/{sid} stop a run that is still going.
    cancel_event = threading.Event()
    _PROGRESS[sid] = {
        "status": "running", "msg": "Starting extraction…",
        "_workdir": workdir, "_created_at": time.time(),
        "_cancel": cancel_event,
    }

    # Capture all locals the thread needs before returning
    _sid, _manuals, _excel = sid, list(manuals), excel_path
    _key, _ep, _dep = key, endpoint, deploy
    _dry, _vessel, _prep, _pfx = use_dry, vessel, preparer, prefix
    _out, _wdir, _n = out_dir, workdir, len(manuals)
    try:
        _budget = float(str(max_cost).strip()) if str(max_cost or "").strip() else 0.0
        if _budget < 0:
            _budget = 0.0
    except ValueError:
        _budget = 0.0

    def _bg():
        """Background worker: run extraction, then publish the result (or the
        error) into _PROGRESS[_sid] and, on success, create SESSIONS[_sid]."""
        baseline: Optional[dict] = None
        try:
            manual_warnings: list[str] = []
            not_covered: list[dict] = []
            # Files that could not be read at all, with an actionable reason
            # (password-protected, damaged, not really a PDF, …).
            read_errors: list[dict] = []

            if _dry:
                _PROGRESS[_sid]["msg"] = "Generating sample data…"
                sections = _dry_run_sections(os.path.basename(_manuals[0]))
            else:
                baseline = _begin_usage_window(_budget)

                def _cb(msg, **kw):
                    """Progress callback handed to step 2: store the latest
                    status message where /api/status can return it."""
                    state = _PROGRESS.get(_sid)
                    if state is not None:
                        state.update({"msg": msg, **kw})

                sections = extract_pm_sections_auto(
                    _manuals, api_key=_key,
                    azure_endpoint=_ep, azure_deployment=_dep,
                    progress_callback=_cb,
                    cancel_event=cancel_event,
                    read_errors=read_errors,
                )
                # extract_manual_text memoises per file, so this reads the parse
                # results already produced during extraction rather than
                # re-running pdfplumber/Docling/OCR over every manual again.
                from agent.step2_analyze_manuals import extract_manual_text
                for mp in _manuals:
                    try:
                        if "likely_scanned" in extract_manual_text(mp).warnings:
                            manual_warnings.append(
                                f"{os.path.basename(mp)} appears to be a scanned PDF — "
                                "OCR is recommended for best results."
                            )
                    except Exception:
                        pass

            # A file that could not be opened is not "a manual with no PM
            # content" — say what actually went wrong and how to fix it.
            for err in read_errors:
                manual_warnings.append(err["advice"])

            if not sections:
                if read_errors and len(read_errors) >= _n:
                    # Nothing was readable: report the concrete reasons only.
                    reason = " ".join(e["advice"] for e in read_errors)
                    _set_progress(_sid, status="error",
                                  msg=f"Could not read the uploaded file(s). {reason}",
                                  read_errors=read_errors)
                    return
                scan_hint = any("scanned" in w for w in manual_warnings)
                if scan_hint:
                    reason = "The PDF appears to be a scanned document with no text layer — OCR is required."
                else:
                    reason = (
                        "The AI found no preventive-maintenance procedures in any of the uploaded files. "
                        "This usually means: (1) the document is a product specification sheet rather than "
                        "a maintenance/service manual — try uploading the service manual instead, "
                        "(2) the PDF is scanned and needs OCR, or "
                        "(3) the deployment name is wrong — check that the Deployment field matches "
                        "your Azure resource (e.g. 'gpt-4.1'). "
                        "If you uploaded multiple files, check the progress log — it shows which specific "
                        "file had no PM content."
                    )
                if read_errors:
                    reason += (" Some files could not be read at all: "
                               + " ".join(e["advice"] for e in read_errors))
                _set_progress(_sid, status="error",
                              msg=f"No preventive-maintenance content found. {reason}",
                              read_errors=read_errors)
                return

            # Compare against Excel component list to find not-covered tags
            if _excel and not _dry:
                try:
                    from agent.step1_parse_excel import parse_excel
                    components = parse_excel(_excel)
                    covered = {s.component_tag.upper() for s in sections}
                    not_covered = [
                        {"tag": c.tag_number, "name": c.component_name, "supplier": c.supplier}
                        for c in components
                        if c.tag_number.upper() not in covered
                    ]
                except Exception as exc:
                    logger.warning("Could not parse Excel for coverage check: %s", exc)

            SESSIONS[_sid] = {
                "out_dir": _out, "workdir": _wdir,
                "sections": sections, "approved_sections": [], "plans_meta": [],
                "vessel": _vessel, "preparer": _prep, "prefix": _pfx,
                "mode": "dry" if _dry else "live",
                "n_manuals": _n,
                "azure_key": _key, "azure_endpoint": _ep, "azure_deployment": _dep,
                "_created_at": time.time(),
            }
            _set_progress(
                _sid,
                status="done",
                msg=f"Found {len(sections)} job(s) — ready to review",
                result={
                    "session":     _sid,
                    "mode":        "dry" if _dry else "live",
                    "vessel":      _vessel,
                    "warnings":    manual_warnings,
                    "not_covered": not_covered,
                    "jobs":        [_section_to_job_summary(i, s) for i, s in enumerate(sections)],
                    "telemetry":   None if _dry else _usage_delta(baseline),
                },
            )
        except ExtractionCancelled:
            logger.info("Extraction %s cancelled by the user.", _sid)
            _set_progress(_sid, status="error", msg="Extraction cancelled.",
                          cancelled=True, telemetry=_usage_delta(baseline))
            _discard_workdir(_wdir)
        except CostLimitExceeded as exc:
            logger.warning("Cost limit hit during extraction: %s", exc)
            _set_progress(_sid, status="error", msg=f"Cost limit reached: {exc}",
                          telemetry=_usage_delta(baseline))
        except Exception as exc:
            logger.exception("Background extraction failed")
            _set_progress(_sid, status="error", msg=str(exc))
        finally:
            if not _dry:
                _end_usage_window()

    threading.Thread(target=_bg, daemon=True).start()
    return JSONResponse({"session": sid, "status": "running"})


@app.get("/api/status/{sid}")
async def extraction_status(sid: str):
    """Poll this endpoint every 2 s after POSTing to /api/extract."""
    state = _PROGRESS.get(sid)
    if not state:
        raise HTTPException(404, "Session not found.")
    # Strip internal bookkeeping keys (workdir path, created_at) from the response.
    return JSONResponse({k: v for k, v in state.items() if not k.startswith("_")})


@app.post("/api/cancel/{sid}")
async def cancel_extraction(sid: str):
    """Ask an in-flight extraction to stop.

    Cancellation is cooperative — the worker checks the flag at stage boundaries
    and between pages — so a run typically stops within a few seconds rather
    than instantly. Without this the only way to stop a long run was to restart
    the whole app, and closing the browser tab left it burning CPU and API spend.
    """
    state = _PROGRESS.get(sid)
    if not state:
        raise HTTPException(404, "Session not found.")
    if state.get("status") != "running":
        return JSONResponse({"ok": True, "note": "not running",
                             "status": state.get("status")})
    event = state.get("_cancel")
    if event is None:
        raise HTTPException(409, "This extraction cannot be cancelled.")
    event.set()
    state["msg"] = "Cancelling…"
    logger.info("Cancellation requested for extraction %s", sid)
    return JSONResponse({"ok": True, "status": "cancelling"})


def _apply_edit(sec: PMSection, edit: dict) -> None:
    """Apply one job's review-screen edits (from web/app.js EDITS) to `sec`."""
    if edit.get("title"):
        new_title = edit["title"].strip()
        sec.title = new_title
        # Keep procedure_title in sync so the HTML heading reflects the edit.
        if not edit.get("procedure_title"):
            sec.procedure_title = new_title
    if edit.get("procedure_title"):
        sec.procedure_title = edit["procedure_title"].strip()
    if edit.get("interval") is not None and edit["interval"].strip():
        sec.interval = edit["interval"].strip()
    if edit.get("labor") is not None:
        sec.labor = edit["labor"].strip()
    if edit.get("criteria") is not None:
        sec.criteria = edit["criteria"].strip()
    if "steps" in edit:
        new_tasks = steps_from_text(edit["steps"])
        # step_types run parallel to tasks; letting them fall out of step
        # mislabels every later step in the Maximo HTML.
        if new_tasks != sec.tasks:
            old_types = list(getattr(sec, "step_types", []) or [])
            sec.step_types = [
                old_types[k] if k < len(old_types) else "PROCEDURE_STEP"
                for k in range(len(new_tasks))
            ]
        sec.tasks = new_tasks
    # Free-text fields the engineer can now correct in the review UI. Empty
    # is a legitimate value ("the manual does not state a duration"), so
    # these are applied whenever the key is present, not when it is truthy.
    for field in ("safety_notes", "cautions", "notes", "tools_required",
                  "estimated_duration"):
        if edit.get(field) is not None:
            setattr(sec, field, str(edit[field]).strip())
    if edit.get("work_type"):
        wt = str(edit["work_type"]).strip().upper()
        if wt in ("PM", "IN", "CERT"):
            sec.work_type = wt
    if isinstance(edit.get("spare_parts"), list):
        sec.spare_parts = [
            {"description": str(p.get("description", "")).strip(),
             "quantity": str(p.get("quantity", "")).strip()}
            for p in edit["spare_parts"]
            if isinstance(p, dict) and str(p.get("description", "")).strip()
        ]
    if edit.get("user_images"):
        existing = list(getattr(sec, "figure_b64", None) or [])
        for img in edit["user_images"]:
            if img.get("b64") and img.get("ext"):
                existing.append({"b64": img["b64"], "ext": img["ext"]})
        sec.figure_b64 = existing


def _edited_copy(all_sections: list, i: int, edits: dict) -> PMSection:
    """A copy of job `i` with the reviewer's edits applied.

    Deep copy so edits to mutable fields (spare_parts, tasks, figure_b64)
    never bleed back into the session's original sections list.
    """
    sec = copy.deepcopy(all_sections[i])
    _apply_edit(sec, edits.get(str(i), {}))
    return sec


def _combine_members(all_sections: list, indices: list[int], edits: dict) -> list:
    """Edited copies of the jobs in one combine group, in review-list order."""
    valid = sorted({i for i in indices if 0 <= i < len(all_sections)})
    return [_edited_copy(all_sections, i, edits) for i in valid]


@app.post("/api/combine-preview")
async def combine_preview(body: CombinePreviewBody):
    """Review screen "Combine jobs": show what the engineer's chosen jobs look
    like as one job — suggested title, merged steps, and the intervals to
    choose from when they differ. The choice of jobs is the engineer's; this
    does not judge it.

    Nothing is stored — the browser keeps the group and sends it with
    /api/generate-docs, where the same combine_sections() builds the real job.
    """
    sess = SESSIONS.get(body.session)
    if not sess:
        raise HTTPException(404, "Session not found or expired.")
    members = _combine_members(sess["sections"], body.indices, body.edits)
    if len(members) < 2:
        raise HTTPException(400, "Select at least two jobs to combine.")
    merged = combine_sections(members)
    preview = _section_to_job_summary(-1, merged)
    preview["procedure_title"] = merged.procedure_title
    return JSONResponse({
        "preview": preview,
        "intervals": interval_options(members),
    })


@app.post("/api/generate-docs")
async def generate_docs(body: ApproveJobsBody):
    """Step 2: generate Word .docx for the user-approved jobs only.

    Takes copies of the approved PMSections, applies the reviewer's edits from
    the UI, appends any hand-entered jobs, then calls
    agent.jobplans.bundle_docx_only(). The edited copies are stored in
    SESSIONS[sid]["approved_sections"] for the HTML step.
    """
    sess = SESSIONS.get(body.session)
    if not sess:
        raise HTTPException(404, "Session not found or expired.")

    all_sections = sess["sections"]
    # (position in the review list, job) — combined jobs are slotted in where
    # their first member was, so document numbering follows the review order.
    ordered: list[tuple[int, PMSection]] = []

    # Members of a combined job are only generated as part of that job, even
    # if the browser also sent them as individually approved.
    combined_members = {i for g in body.combined_jobs for i in g.indices}
    for i in body.approved_indices:
        if not (0 <= i < len(all_sections)) or i in combined_members:
            continue
        sec = _edited_copy(all_sections, i, body.edits)
        # Remember the source job index for the "fix this job" round trip.
        setattr(sec, "_source_job_index", i)
        ordered.append((i, sec))

    for group in body.combined_jobs:
        members = _combine_members(all_sections, group.indices, body.edits)
        if len(members) < 2:
            continue
        sec = combine_sections(members, title=group.title,
                               procedure_title=group.procedure_title,
                               interval=group.interval)
        if group.steps.strip():
            _apply_edit(sec, {"steps": group.steps})
        # -1: a combined job has no single extracted job to jump back to.
        setattr(sec, "_source_job_index", -1)
        ordered.append((min(group.indices), sec))

    approved = [sec for _, sec in sorted(ordered, key=lambda t: t[0])]

    # Append manually-added jobs
    for mj in body.manual_jobs:
        steps = steps_from_text(mj.get("steps", ""))
        if not steps:
            continue
        sec = PMSection(
            component_tag   = mj.get("tag", "MANUAL").strip() or "MANUAL",
            component_name  = mj.get("component", "Manual Entry").strip(),
            supplier        = "",
            source_manual   = "Manually added",
            section_title   = mj.get("title", ""),
            interval        = mj.get("interval", "As Required").strip() or "As Required",
            tasks           = steps,
            safety_notes    = "",
            tools_required  = "",
            estimated_duration = "",
            raw_excerpt     = "",
            title           = mj.get("title", "").strip(),
            procedure_title = mj.get("title", "").strip(),
            labor           = mj.get("labor", "").strip(),
            criteria        = mj.get("criteria", "").strip(),
            work_type       = mj.get("work_type", "PM").strip() or "PM",
        )
        if mj.get("user_images"):
            sec.figure_b64 = [
                {"b64": img["b64"], "ext": img["ext"]}
                for img in mj["user_images"] if img.get("b64")
            ]
        approved.append(sec)

    if not approved:
        raise HTTPException(400, "No jobs selected — please approve at least one.")

    try:
        result = bundle_docx_only(
            approved,
            output_dir=sess["out_dir"],
            vessel_name=sess["vessel"],
            prepared_by=sess["preparer"],
            doc_prefix=sess["prefix"],
        )
    except Exception as e:
        logger.exception("docx generation failed")
        raise HTTPException(500, f"Document generation failed: {e}")

    sess["approved_sections"] = approved
    sess["plans_meta"]        = result["plans"]

    return JSONResponse({
        "session": body.session,
        "docs": [
            {
                "doc_number": p["doc_number"],
                "title":      p["title"],
                "tag":        p["tag"],
                "equipment":  p["equipment"],
                "interval":   p["interval"],
                "n_steps":    p["n_steps"],
                "docx":       p["filename"],
                # -1 for a manually added job: it has no extracted counterpart.
                "job_index":  getattr(sec, "_source_job_index", -1),
            }
            for p, sec in zip(result["plans"], approved)
        ],
    })


@app.post("/api/generate-html")
async def generate_html(body: FinalizeBody):
    """Step 3: generate Maximo HTML + ZIP after user approves the Word documents."""
    sess = SESSIONS.get(body.session)
    if not sess:
        raise HTTPException(404, "Session not found or expired.")
    if not sess.get("plans_meta"):
        raise HTTPException(400, "No documents found — run generate-docs first.")

    try:
        result = finalize_html(
            sess["approved_sections"],
            sess["plans_meta"],
            output_dir=sess["out_dir"],
            vessel_name=sess["vessel"],
            prepared_by=sess["preparer"],
        )
    except Exception as e:
        logger.exception("HTML generation failed")
        raise HTTPException(500, f"HTML generation failed: {e}")

    plans = []
    for p, sec in zip(result["plans"], sess["approved_sections"]):
        plans.append({
            "doc_number":    p["doc_number"], "title": p["title"],
            "equipment":     p["equipment"],  "tag":   p["tag"],
            "interval":      p["interval"],   "n_steps": p["n_steps"],
            "manual":        p["manual"],     "docx": p["filename"],
            "html_file":     p["html_filename"],
            "html":          _inner_html(p["html_path"]),
            "source_pages":  getattr(sec, "source_pages", "") or "",
            "source_manual": getattr(sec, "source_manual", "") or "",
            "raw_excerpt":   getattr(sec, "raw_excerpt", "") or "",
        })

    n_manuals = sess["n_manuals"]

    # Record the completed export so there is a durable answer to "which job
    # plans did we produce for this vessel, when, and from which manual?".
    _record_history({
        "session":     body.session,
        "completed_at": datetime.now().isoformat(timespec="seconds"),
        "vessel":      sess["vessel"],
        "preparer":    sess["preparer"],
        "doc_prefix":  sess["prefix"],
        "mode":        sess["mode"],
        "manuals":     sorted({p.get("manual", "") for p in plans if p.get("manual")}),
        "n_manuals":   n_manuals,
        "n_jobs":      len(plans),
        "n_steps":     sum(p["n_steps"] for p in plans),
        "out_dir":     sess["out_dir"],
        "doc_numbers": [p["doc_number"] for p in plans],
    })
    _prune_old_runs()

    return JSONResponse({
        "session":  body.session,
        "mode":     sess["mode"],
        "vessel":   sess["vessel"],
        "preparer": sess["preparer"],
        "metrics": {
            "manuals":     n_manuals,
            "jobs":        len(plans),
            "steps":       sum(p["n_steps"] for p in plans),
        },
        "plans": plans,
        "zip":   "job_plans.zip",
        "index": "index.html",
    })


@app.get("/api/history")
def get_history(limit: int = 50):
    """Past exports, newest first — vessel, date, job count and download links.

    Backed by a file on disk rather than the in-memory session table, so it
    survives restarts and answers what was generated for which vessel.
    """
    runs = _read_history(limit=max(1, min(limit, 500)))
    for run in runs:
        out_dir = run.get("out_dir") or ""
        run["available"] = bool(out_dir and os.path.isdir(out_dir))
    return JSONResponse({"runs": runs, "output_dir": CONFIG.output_dir})


@app.post("/api/feedback")
async def record_feedback(event: FeedbackEvent):
    """Record an engineer edit or rejection event to the persistent feedback log.

    Each event is appended as a JSON line to logs/feedback.jsonl so patterns can
    be analysed over time (which jobs are routinely edited, which confidence levels
    correlate with edits, which manual types need better examples).
    """
    # Only record feedback for sessions we recognise to avoid polluting the log
    # with stale or replayed events from expired sessions.
    if event.session_id and event.session_id not in SESSIONS:
        logger.debug("Feedback ignored for unknown session %s", event.session_id)
        return {"ok": True, "note": "session_unknown"}

    record = {
        "timestamp": datetime.now().isoformat(),
        **event.model_dump(),
    }
    if _FEEDBACK_PATH:
        try:
            with open(_FEEDBACK_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning("Could not write feedback: %s", e)

    # Replay corrections into FeedbackPatchStore so future extractions of similar
    # equipment do not repeat the same mistake. Every corrected field counts —
    # only the interval used to be fed back, so title, step and safety
    # corrections were logged and then ignored.
    try:
        sess = SESSIONS.get(event.session_id, {})
        sections = sess.get("sections", [])
        section = next(
            (s for s in sections
             if (s.component_tag if hasattr(s, "component_tag")
                 else s.get("component_tag")) == event.component_tag),
            None,
        )
        equipment_class = ""
        if section:
            equipment_class = (
                section.component_name if hasattr(section, "component_name")
                else section.get("component_name", "")
            ) or ""

        corrections = dict(event.corrections or {})
        # Backwards compatible: older clients only sent the interval pair.
        if ("interval" in (event.fields_changed or [])
                and "interval" not in corrections
                and event.interval_before != event.interval_after):
            corrections["interval"] = {"before": event.interval_before,
                                       "after": event.interval_after}

        store = get_patch_store()
        for field, pair in corrections.items():
            if not isinstance(pair, dict):
                continue
            before = str(pair.get("before", "") or "")
            after = str(pair.get("after", "") or "")
            if not after or before == after:
                continue
            store.record_correction(
                equipment_class=equipment_class,
                component_tag=event.component_tag,
                field=field,
                wrong_value=before[:400],
                correct_value=after[:400],
                manual_sid=event.session_id,
            )

        # A rejection is the strongest signal there is: the engineer is saying
        # this job should not exist. Record it as a correction of the title so it
        # is surfaced to later extractions of the same equipment.
        if event.was_rejected:
            store.record_correction(
                equipment_class=equipment_class,
                component_tag=event.component_tag,
                field="rejected_job",
                wrong_value=(event.job_title or event.component_tag)[:200],
                correct_value=f"DO NOT EXTRACT — {event.rejection_reason or 'rejected by engineer'}",
                manual_sid=event.session_id,
            )
    except Exception as exc:
        logger.debug("Could not record correction: %s", exc)

    return {"ok": True}


@app.get("/api/feedback/summary")
async def feedback_summary():
    """Return aggregate patterns from the feedback log for tooling/analysis."""
    if not _FEEDBACK_PATH or not os.path.isfile(_FEEDBACK_PATH):
        return {"total_events": 0, "patterns": []}
    events = []
    with open(_FEEDBACK_PATH, encoding="utf-8") as f:
        for line in f:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    # Aggregate: which fields are most commonly edited, grouped by confidence band
    from collections import defaultdict, Counter
    field_counts: Counter = Counter()
    conf_bands: dict = defaultdict(int)
    unverified_edits = 0
    rejections: Counter = Counter()
    n_rejected = 0
    for ev in events:
        for field in ev.get("fields_changed", []):
            field_counts[field] += 1
        conf = ev.get("confidence_before", 0)
        band = f"{int(conf * 10) * 10}-{int(conf * 10) * 10 + 10}%"
        conf_bands[band] += 1
        if ev.get("grounding_verified") is False:
            unverified_edits += 1
        if ev.get("was_rejected"):
            n_rejected += 1
            rejections[ev.get("rejection_reason") or "unspecified"] += 1
    return {
        "total_events": len(events),
        "most_edited_fields": field_counts.most_common(10),
        "edits_by_confidence_band": dict(conf_bands),
        "unverified_jobs_edited": unverified_edits,
        # Rejections say "this job should not exist" — the most useful signal
        # for improving extraction, and previously not captured at all.
        "rejected_jobs": n_rejected,
        "rejection_reasons": rejections.most_common(10),
    }


@app.get("/api/file/{sid}/{name}")
def get_file(sid: str, name: str):
    """Download one generated file (.docx, .html, index.html or job_plans.zip).
    os.path.basename() strips any path parts so a request cannot reach files
    outside the run's own output folder."""
    sess = SESSIONS.get(sid)
    # Output is durable, so a download link keeps working after the session has
    # expired or the server has restarted — previously both returned 404.
    out_dir = sess["out_dir"] if sess else _find_out_dir(sid)
    if not out_dir:
        raise HTTPException(404, "Not found — this run's output is no longer on disk.")
    safe = os.path.basename(name)
    path = os.path.join(out_dir, safe)
    if not os.path.isfile(path):
        raise HTTPException(404, "File not found.")
    return FileResponse(path, filename=safe)


@app.get("/api/manual/{sid}/{name}")
def get_manual(sid: str, name: str):
    """Serve an uploaded source PDF so the frontend can open it for reference."""
    sess = SESSIONS.get(sid)
    if not sess:
        raise HTTPException(404, "Session expired.")
    safe = os.path.basename(name)
    path = os.path.join(sess["workdir"], "manuals", safe)
    if not os.path.isfile(path):
        raise HTTPException(404, "Manual not found.")
    def _iter():
        """Yield the file in 64 KB pieces so large PDFs are not held in memory."""
        with open(path, "rb") as f:
            while chunk := f.read(65536):
                yield chunk
    return StreamingResponse(
        _iter(),
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=\"{safe}\""},
    )


def _runtime_report() -> dict:
    """Which optional components are actually active in this deployment.

    Every optional component degrades silently, which makes a slow or
    low-quality run hard to diagnose remotely — you cannot tell from the outside
    whether Docling is installed, whether OCR is possible, or whether the real
    Damen guidelines were loaded. This reports it explicitly.
    """
    def _installed(module: str) -> bool:
        """True if `module` can be imported (checked without importing it)."""
        import importlib.util
        try:
            return importlib.util.find_spec(module) is not None
        except Exception:
            return False

    docling_installed = _installed("docling")
    return {
        "azure_configured": bool(os.environ.get("AZURE_OPENAI_API_KEY")
                                 and os.environ.get("AZURE_OPENAI_ENDPOINT")),
        "azure_deployment": os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1"),
        "docling_installed": docling_installed,
        "docling_enabled": bool(docling_installed and CONFIG.enable_docling),
        "pymupdf_installed": _installed("fitz"),
        # OCR now runs Tesseract directly (no ocrmypdf/Ghostscript needed), so
        # report what actually decides whether a scanned manual can be read.
        "ocr_available": bool(_find_tesseract()),
        "ocr_engine": _find_tesseract() or "",
        "ocr_installed": _installed("ocrmypdf"),
        "translator_configured": bool(os.environ.get("AZURE_TRANSLATOR_KEY")),
        # Only checks the default guidelines/ folder. A file supplied via
        # DAMEN_GUIDELINES_PATH is still used by agent/guidelines.py, but shows
        # as False here — check the startup log line instead in that case.
        "guidelines_docx_loaded": os.path.isfile(os.path.join(
            HERE, "guidelines", "Create maintenance tasks Guidelines_Maximo 2.0.docx")),
        "ai_cache_enabled": CONFIG.cache_enabled,
        "max_workers": CONFIG.max_workers,
        "max_cost_usd": CONFIG.max_cost_usd,
        # Everything the browser needs to estimate a run's cost from local page
        # counts, without uploading the manual first.
        # (max_completion_tokens below is capped at 4000 for this ESTIMATE only;
        # real calls use the full CONFIG.max_completion_tokens.)
        "estimate": {
            "price_input_per_1k": CONFIG.price_input_per_1k,
            "price_output_per_1k": CONFIG.price_output_per_1k,
            "system_prompt_tokens": _system_prompt_tokens(),
            "max_extraction_chunks": CONFIG.max_extraction_chunks,
            "max_triage_chunks": CONFIG.max_triage_chunks,
            "chars_per_page": 1800,
            "chars_per_pass": 100_000,
            "chars_per_token": 4,
            "max_completion_tokens": min(CONFIG.max_completion_tokens, 4000),
        },
        "output_dir": CONFIG.output_dir,
    }


@app.get("/api/health")
def health():
    """Liveness plus the active optional-component report (see _runtime_report)."""
    return JSONResponse({"status": "ok", "runtime": _runtime_report()})


def _log_runtime():
    """Print the runtime report at startup (the 'Damen AMD agent runtime' block)."""
    rep = _runtime_report()
    logger.info("-- Damen AMD agent runtime --")
    for key, val in rep.items():
        logger.info("   %-24s %s", key, val)
    if not rep["azure_configured"]:
        logger.warning("   Azure OpenAI is NOT configured — only Demo mode will work.")
    if rep["docling_enabled"]:
        logger.warning(
            "   Docling is ACTIVE. It loads a PyTorch model (~20s+ on a fast machine, "
            "far longer on a constrained host) and downloads ~500MB of weights on "
            "first use. Set AMD_ENABLE_DOCLING=false if extraction is slow.")
    logger.info("-" * 29)


# Static files: web/app.js and web/app.css are loaded by index.html from
# /web/..., and the Damen logo from /assets/...
if os.path.isdir(WEB_DIR):
    app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")

_ASSETS_DIR = os.path.join(HERE, "assets")
if os.path.isdir(_ASSETS_DIR):
    app.mount("/assets", StaticFiles(directory=_ASSETS_DIR), name="assets")


if __name__ == "__main__":
    import uvicorn

    # Hosts such as Azure App Service assign the port via $PORT and expect the
    # app to bind it; hardcoding 7860 makes the site unreachable there.
    port = int(os.environ.get("PORT") or os.environ.get("WEBSITES_PORT") or 7860)

    # Bind loopback by default so a laptop does not expose uploaded supplier
    # manuals and generated job plans to the whole network. Managed hosts need
    # 0.0.0.0 to receive traffic from their front end, so bind it automatically
    # when running on one, or set AMD_HOST explicitly.
    on_managed_host = bool(os.environ.get("WEBSITE_SITE_NAME"))  # set by App Service
    host = os.environ.get("AMD_HOST") or ("0.0.0.0" if on_managed_host else "127.0.0.1")

    logger.info("Starting Damen AMD agent on http://%s:%d", host, port)
    if host == "127.0.0.1":
        logger.info("Bound to loopback only. Set AMD_HOST=0.0.0.0 to expose on the network.")

    # NOTE: sessions and extraction progress are held in memory, so this app must
    # run as a SINGLE worker process. With more than one worker, status polls
    # land on a process that has never heard of the session and return 404.
    uvicorn.run(app, host=host, port=port, log_level="warning")
